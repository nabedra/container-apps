use super::{
    Body, CHUNK, Error, Output, Reply, Response, Result, STANDARD, Session, TEXT, UnixStream,
    Value, command_id, http, invalid_reply, json, receive, timeout,
};
use axum::http::header;
use base64::Engine as _;
use bytes::Bytes;
use futures_util::{StreamExt, stream};

pub(super) enum Stream {
    Commands,
    Entries,
    File(bool),
    Output {
        id: String,
        follow: bool,
        offset: Option<u64>,
        result_bytes: usize,
        finished: bool,
    },
}

fn decode(data: &str) -> Result<Vec<u8>> {
    STANDARD
        .decode(data)
        .ok()
        .filter(|bytes| (1..=CHUNK).contains(&bytes.len()))
        .ok_or_else(invalid_reply)
}

fn line(value: Value) -> Result<Option<Bytes>> {
    let mut bytes = serde_json::to_vec(&value)?;
    bytes.push(b'\n');
    Ok(Some(Bytes::from(bytes)))
}

impl Stream {
    pub(super) fn command(id: String, query: Output) -> Self {
        Self::Output {
            id,
            follow: query.follow,
            offset: if query.tail.is_some() {
                None
            } else {
                Some(query.from.unwrap_or(0))
            },
            result_bytes: 0,
            finished: false,
        }
    }

    fn next(&mut self, frame: Reply) -> Result<Option<Bytes>> {
        match (self, frame) {
            (Self::Commands | Self::Entries | Self::File(_), Reply::Done { v: 1 }) => Ok(None),
            (
                Self::Commands,
                Reply::Command {
                    v: 1,
                    id,
                    command,
                    background,
                    at,
                    first,
                    next,
                    exit_code,
                    timed_out,
                },
            ) if command_id(&id)
                && command.len() <= 4096
                && first <= next
                && next - first <= TEXT as u64
                && (!timed_out || exit_code.is_some()) =>
            {
                line(
                    json!({"id":id,"command":command,"background":background,"at":at,
                    "first":first,"next":next,"exit_code":exit_code,"timed_out":timed_out}),
                )
            }
            (
                Self::Entries,
                Reply::Entry {
                    v: 1,
                    name,
                    directory,
                    size,
                },
            ) if !matches!(name.as_str(), "" | "." | "..") && !name.contains(['/', '\0']) => {
                line(json!({"name":name,"directory":directory,"size":size}))
            }
            (Self::File(_), Reply::Data { v: 1, data }) => Ok(Some(decode(&data)?.into())),
            (
                Self::Output {
                    id,
                    offset,
                    result_bytes: 0,
                    ..
                },
                Reply::Chunk {
                    v: 1,
                    stream,
                    data,
                    offset: pos,
                    at,
                },
            ) if matches!(stream.as_str(), "stdout" | "stderr")
                && offset.is_none_or(|before| pos >= before) =>
            {
                let bytes = decode(&data)?;
                // A slow reader can fall behind the retained prefix. Never
                // renumber the guest's bytes or hide the gap from a client.
                *offset = Some(
                    pos.checked_add(bytes.len() as u64)
                        .ok_or_else(invalid_reply)?,
                );
                line(
                    json!({"v":1,"op":"chunk","id":id,"stream":stream,"data":data,
                    "offset":pos,"at":at,"text":String::from_utf8_lossy(&bytes)}),
                )
            }
            (
                Self::Output {
                    id, result_bytes, ..
                },
                Reply::Result { v: 1, data },
            ) => {
                *result_bytes += decode(&data)?.len();
                if *result_bytes > TEXT {
                    return Err(invalid_reply());
                }
                line(json!({"v":1,"op":"result","id":id,"data":data}))
            }
            (
                Self::Output {
                    id,
                    offset,
                    follow,
                    result_bytes,
                    finished,
                },
                Reply::End {
                    v: 1,
                    next,
                    exit_code,
                    timed_out,
                },
            ) if offset.is_none_or(|pos| pos == next)
                && (exit_code.is_some() || !*follow && !timed_out && *result_bytes == 0) =>
            {
                *finished = true;
                line(
                    json!({"v":1,"op":"end","id":id,"next":next,"exit_code":exit_code,"timed_out":timed_out}),
                )
            }
            _ => Err(invalid_reply()),
        }
    }

    pub(super) async fn response(
        self,
        socket: UnixStream,
        session: Session,
        request_id: String,
    ) -> Result<Response<Body>> {
        let follow = matches!(self, Self::Output { follow: true, .. });
        let file = matches!(self, Self::File(_));
        let mut response = Response::builder();
        if let Self::Output { id, .. } = &self {
            response = response.header("x-nca-command-id", id);
        }
        let content = match self {
            Self::File(true) => "application/x-tar",
            Self::File(false) => "application/octet-stream",
            _ => "application/x-ndjson",
        };
        // One frame at a time, with the session dropped on EOF, error or
        // cancellation. A keepalive may interrupt next(), never read_exact().
        let mut frames = stream::try_unfold(
            (self, socket, session),
            move |(mut stream, mut socket, session)| async move {
                if matches!(stream, Self::Output { finished: true, .. }) {
                    return Ok::<_, Error>(None);
                }
                let frame = receive(&mut socket, follow, false).await?;
                Ok(stream
                    .next(frame)?
                    .map(|bytes| (bytes, (stream, socket, session))))
            },
        )
        .fuse()
        .boxed();
        // Preserve HTTP errors for nonexistent directories and commands.
        // Following a quiet command must return its headers immediately.
        let first = if !follow && !file {
            frames.next().await.transpose()?
        } else {
            None
        };
        let body = stream::unfold((first, frames), move |(first, mut frames)| {
            let request_id = request_id.clone();
            async move {
                let bytes = if let Some(first) = first {
                    Ok(first)
                } else {
                    let frame = if follow {
                        match timeout(http::STREAM_KEEPALIVE, frames.next()).await {
                            Ok(frame) => frame,
                            Err(_) => Some(Ok(Bytes::from_static(b"\n"))),
                        }
                    } else {
                        frames.next().await
                    };
                    match frame? {
                        Err(e) if !file => Ok(crate::api::admin::runs::error_line(e, &request_id)),
                        other => other,
                    }
                };
                Some((bytes, (None, frames)))
            }
        });
        response
            .header(header::CONTENT_TYPE, content)
            .body(Body::from_stream(body))
            .map_err(Error::internal)
    }
}
