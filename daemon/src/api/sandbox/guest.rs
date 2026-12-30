//! Worker-side translation. Control messages and individual frames are
//! bounded. File transfers and followed output never accumulate in memory.
mod output;

use super::{Lifetime, http, relay};
use crate::machine::sandboxes::Session;
use crate::sandbox::{
    Vm,
    guest::{self, CHUNK},
};
use crate::{Error, Result};
use axum::body::Body;
use axum::extract::Query;
use axum::http::{Method, Request, Response, StatusCode};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use futures_util::StreamExt;
use serde::Deserialize;
use serde_json::{Value, json};
use std::time::Duration;
use tokio::net::UnixStream;
use tokio::time::timeout;

const CONTROL: Duration = Duration::from_secs(30);
const TEXT: usize = 16 << 20;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Start {
    command: String,
    cwd: Option<String>,
    timeout: Option<u64>,
    #[serde(default)]
    background: bool,
    shell: Option<String>,
    #[serde(default)]
    python: bool,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Edit {
    old: String,
    #[serde(rename = "new")]
    _new: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Files {
    path: String,
    tar: Option<bool>,
    #[serde(default)]
    list: bool,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Port {
    port: std::num::NonZeroU16,
    #[serde(default)]
    ssh: bool,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Follow {
    #[serde(default)]
    follow: bool,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Output {
    from: Option<u64>,
    tail: Option<u64>,
    #[serde(default)]
    follow: bool,
}

#[derive(Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
enum Reply {
    Started {
        v: u8,
        id: String,
    },
    Ready {
        v: u8,
    },
    Done {
        v: u8,
    },
    File {
        v: u8,
        tar: bool,
    },
    Data {
        v: u8,
        data: String,
    },
    Command {
        v: u8,
        id: String,
        command: String,
        background: bool,
        at: u64,
        first: u64,
        next: u64,
        #[serde(deserialize_with = "Option::deserialize")]
        exit_code: Option<i32>,
        timed_out: bool,
    },
    Entry {
        v: u8,
        name: String,
        directory: bool,
        size: u64,
    },
    Chunk {
        v: u8,
        stream: String,
        data: String,
        offset: u64,
        at: u64,
    },
    Result {
        v: u8,
        data: String,
    },
    End {
        v: u8,
        next: u64,
        #[serde(deserialize_with = "Option::deserialize")]
        exit_code: Option<i32>,
        timed_out: bool,
    },
    Error {
        v: u8,
        message: String,
    },
}

fn invalid_reply() -> Error {
    Error::unavailable("invalid sandbox guest response")
}

fn lost() -> Error {
    Error::unknown_outcome(
        "the sandbox did not confirm the write. Inspect its state before trying again",
    )
}

fn refused(message: &str) -> Error {
    // Match known failure codes only. No untrusted diagnostics in logs or HTTP errors.
    match message {
        "python3 unavailable" => {
            Error::invalid("install python3 in the sandbox image before running Python")
        }
        "unknown command" => Error::not_found("sandbox command"),
        "command input closed" => Error::conflict("the command is not accepting input"),
        "offset beyond command output" => Error::invalid("offset beyond command output"),
        "output expired during read" => Error::conflict("output expired during read"),
        "command capture failed" => {
            Error::unavailable("the guest could not capture command output")
        }
        "edit text missing" => Error::conflict("old text not found"),
        "ambiguous edit" => Error::conflict("old text occurs more than once"),
        "incorrect file type" => Error::invalid("the guest path is not of the requested type"),
        "No such file or directory (os error 2)" => Error::not_found("sandbox path or program"),
        _ => Error::invalid(
            "guest refused the operation. Check the path, arguments and available guest resources",
        ),
    }
}

fn command_id(id: &str) -> bool {
    id.strip_prefix("cmd_")
        .is_some_and(|s| s.len() == 32 && s.bytes().all(|b| b.is_ascii_hexdigit()))
}

fn check_path(path: &str) -> Result<()> {
    if !path.starts_with('/') || path.contains('\0') || path.split('/').any(|p| p == "..") {
        return Err(Error::invalid(
            "use an absolute guest path without parent components",
        ));
    }
    Ok(())
}

fn query<T: serde::de::DeserializeOwned>(req: &Request<Body>) -> Result<T> {
    Query::try_from_uri(req.uri())
        .map(|Query(v)| v)
        .map_err(|_| Error::invalid("invalid sandbox query parameters"))
}

async fn open(vm: &Vm, frame: Value) -> Result<UnixStream> {
    if serde_json::to_vec(&frame)?.len() > guest::FRAME {
        return Err(Error::invalid("sandbox request metadata exceeds 64 KiB"));
    }
    let mut socket = timeout(CONTROL, guest::connect(vm))
        .await
        .ok()
        .and_then(|s| s.ok())
        .ok_or_else(|| Error::unavailable("cannot reach sandbox guest"))?;
    send(&mut socket, frame).await?;
    Ok(socket)
}

async fn send(socket: &mut UnixStream, frame: Value) -> Result<()> {
    timeout(CONTROL, guest::send(socket, frame))
        .await
        .map_err(|_| lost())?
        .map_err(|_| lost())
}

async fn data(socket: &mut UnixStream, bytes: &[u8]) -> Result<()> {
    for chunk in bytes.chunks(CHUNK) {
        timeout(CONTROL, guest::data(socket, chunk))
            .await
            .map_err(|_| lost())?
            .map_err(|_| lost())?;
    }
    Ok(())
}

async fn receive(socket: &mut UnixStream, follow: bool, write: bool) -> Result<Reply> {
    let get = guest::frame::<Reply>(socket);
    let fail = || if write { lost() } else { invalid_reply() };
    let reply = if follow {
        get.await
    } else {
        timeout(CONTROL, get).await.map_err(|_| fail())?
    };
    match reply.map_err(|_| fail())? {
        Reply::Error { v: 1, message } => Err(refused(&message)),
        other => Ok(other),
    }
}

async fn done(socket: &mut UnixStream) -> Result<Response<Body>> {
    match receive(socket, false, true).await? {
        Reply::Done { v: 1 } => Response::builder()
            .status(StatusCode::NO_CONTENT)
            .body(Body::empty())
            .map_err(Error::internal),
        _ => Err(lost()),
    }
}

async fn start(vm: &Vm, body: Body) -> Result<String> {
    let body = http::read_body(body, TEXT).await?;
    let s: Start = serde_json::from_slice(&body)
        .map_err(|_| Error::invalid("expected a command and valid command options"))?;
    drop(body);
    if s.command.is_empty()
        || s.command.contains('\0')
        || s.timeout == Some(0)
        || s.shell
            .as_ref()
            .is_some_and(|v| v.is_empty() || v.contains('\0'))
        || s.background as u8 + s.python as u8 + s.shell.is_some() as u8 > 1
    {
        return Err(Error::invalid(
            "supply a command, a positive timeout and at most one of shell, python and background",
        ));
    }
    if let Some(cwd) = &s.cwd {
        check_path(cwd)?;
    }
    let mut socket = open(
        vm,
        json!({"v":1,"op":"start","cwd":s.cwd,"timeout":s.timeout,
        "background":s.background,"python":s.python,"shell":s.shell}),
    )
    .await?;
    data(&mut socket, s.command.as_bytes()).await?;
    send(&mut socket, json!({"v":1,"op":"done"})).await?;
    match receive(&mut socket, false, true).await? {
        Reply::Started { v: 1, id } if command_id(&id) => Ok(id),
        _ => Err(lost()),
    }
}

pub(super) async fn serve(
    vm: Vm,
    session: Session,
    action: &str,
    mut req: Request<Body>,
    lifetime: Lifetime,
) -> Result<Response<Body>> {
    let id = req
        .extensions()
        .get::<http::RequestId>()
        .map(|r| r.0.clone())
        .unwrap_or_default();
    let parts: Vec<_> = action.split('/').collect();
    use output::Stream;
    match (req.method().clone(), parts.as_slice()) {
        (Method::POST, ["commands"]) => {
            let Follow { follow } = query(&req)?;
            let cmd = start(&vm, req.into_body()).await?;
            if !follow {
                return Ok(http::json_response(StatusCode::OK, &json!({"id":cmd})));
            }
            let socket = open(&vm, json!({"v":1,"op":"output","id":cmd,"follow":true}))
                .await
                .map_err(|_| {
                    Error::unknown_outcome(format!(
                        "command {cmd} started, reconnect to its output"
                    ))
                })?;
            Stream::command(
                cmd,
                Output {
                    from: None,
                    tail: None,
                    follow: true,
                },
            )
            .response(socket, session, id)
            .await
        }
        (Method::GET, ["commands"]) => {
            let socket = open(&vm, json!({"v":1,"op":"commands"})).await?;
            Stream::Commands.response(socket, session, id).await
        }
        (Method::GET, ["commands", cmd, "output"]) if command_id(cmd) => {
            let q: Output = query(&req)?;
            if q.from.is_some() && q.tail.is_some() {
                return Err(Error::invalid("use either from or tail for output"));
            }
            let socket = open(
                &vm,
                json!({"v":1,"op":"output","id":cmd,"follow":q.follow,"from":q.from,"tail":q.tail}),
            )
            .await?;
            Stream::command(cmd.to_string(), q)
                .response(socket, session, id)
                .await
        }
        (Method::POST, ["commands", cmd, "input"]) if command_id(cmd) => {
            let bytes = http::read_body(req.into_body(), CHUNK).await?;
            if bytes.is_empty() {
                return Err(Error::invalid("command input must not be empty"));
            }
            let mut socket = open(
                &vm,
                json!({"v":1,"op":"input","id":cmd,"data":STANDARD.encode(bytes)}),
            )
            .await?;
            done(&mut socket).await
        }
        (Method::DELETE, ["commands", cmd]) if command_id(cmd) => {
            let mut socket = open(&vm, json!({"v":1,"op":"stop","id":cmd})).await?;
            done(&mut socket).await
        }
        (Method::GET, ["files"]) => {
            let Files { path, tar, list } = query(&req)?;
            check_path(&path)?;
            if list {
                if tar.is_some() {
                    return Err(Error::invalid("use list without tar"));
                }
                let socket = open(&vm, json!({"v":1,"op":"files","path":path})).await?;
                return Stream::Entries.response(socket, session, id).await;
            }
            let mut socket = open(&vm, json!({"v":1,"op":"get","path":path,"tar":tar})).await?;
            match receive(&mut socket, false, false).await? {
                Reply::File { v: 1, tar: actual } if tar.is_none_or(|v| v == actual) => {
                    Stream::File(actual).response(socket, session, id).await
                }
                _ => Err(invalid_reply()),
            }
        }
        (Method::PUT, ["files"]) => {
            let Files {
                path,
                tar,
                list: false,
            } = query(&req)?
            else {
                return Err(Error::invalid("cannot PUT a listing"));
            };
            check_path(&path)?;
            let mut socket = open(
                &vm,
                json!({"v":1,"op":"put","path":path,"tar":tar.unwrap_or(false)}),
            )
            .await?;
            let mut body = req.into_body().into_data_stream();
            while let Some(bytes) = body.next().await {
                data(
                    &mut socket,
                    &bytes.map_err(|_| Error::invalid("interrupted file upload"))?,
                )
                .await?;
            }
            send(&mut socket, json!({"v":1,"op":"done"})).await?;
            done(&mut socket).await
        }
        (Method::PATCH, ["files"]) => {
            let Files {
                path,
                tar: None,
                list: false,
            } = query(&req)?
            else {
                return Err(Error::invalid("edit one file at a time"));
            };
            check_path(&path)?;
            let body = http::read_body(req.into_body(), TEXT).await?;
            let edit: Edit = serde_json::from_slice(&body)
                .map_err(|_| Error::invalid("supply old and new as strings"))?;
            if edit.old.is_empty() {
                return Err(Error::invalid("old must not be empty"));
            }
            drop(edit);
            let mut socket = open(&vm, json!({"v":1,"op":"edit","path":path})).await?;
            data(&mut socket, &body).await?;
            send(&mut socket, json!({"v":1,"op":"done"})).await?;
            done(&mut socket).await
        }
        (Method::GET, ["connect"]) => {
            let Port { port, ssh } = query(&req)?;
            let request = match (ssh, port.get()) {
                (true, 22) => json!({"v":1,"op":"ssh"}),
                (true, _) => return Err(Error::invalid("the built-in SSH service uses port 22")),
                (false, _) => json!({"v":1,"op":"connect","port":port}),
            };
            let upgrade = relay::upgrade(&mut req)?;
            let mut socket = open(&vm, request).await?;
            match receive(&mut socket, false, false).await? {
                Reply::Ready { v: 1 } => relay::bridge(upgrade, socket, Some(session), lifetime),
                _ => Err(invalid_reply()),
            }
        }
        _ => Err(Error::not_found("sandbox command or operation")),
    }
}
