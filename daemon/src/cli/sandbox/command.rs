use super::{Client, Global};
use crate::api::client::ndjson;
use crate::{Error, ErrorCode, Result};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use futures_util::StreamExt;
use serde_json::Value;
use std::io::Write;
use std::time::Duration;

/// One script is passed through. With multiple arguments, preserve the
/// caller's argument boundaries even for spaces, quotes or shell operators.
pub(super) fn script(mut args: Vec<String>) -> String {
    if args.len() == 1 {
        return args.remove(0);
    }
    args.into_iter()
        .map(|s| format!("'{}'", s.replace('\'', "'\\''")))
        .collect::<Vec<_>>()
        .join(" ")
}

pub(super) fn print_chunk(g: &Global, frame: &Value, data: &[u8]) -> Result<()> {
    if g.json {
        writeln!(std::io::stdout(), "{frame}")?;
    } else if frame["stream"] == "stderr" {
        std::io::stderr().write_all(data)?;
    } else {
        let mut out = std::io::stdout().lock();
        out.write_all(data)?;
        out.flush()?;
    }
    Ok(())
}

fn invalid() -> Error {
    Error::unavailable("invalid sandbox command response")
}

/// The first response names the command even if it stays quiet. After a
/// disconnect only resume that ID. A Python result replays in full and
/// does not count towards the byte offset of stdout and stderr.
pub(crate) async fn execute(
    client: &Client,
    name: &str,
    body: &Value,
    mut output: impl FnMut(&Value, &[u8]) -> Result<()>,
) -> Result<Value> {
    let commands = format!("{}/commands", super::target(name)?);
    let (headers, mut stream) = client
        .stream_request_with_headers("POST", &format!("{commands}?follow=true"), Some(body), &[])
        .await?;
    let id = headers
        .get("x-nca-command-id")
        .and_then(|v| v.to_str().ok())
        .filter(|s| {
            s.strip_prefix("cmd_")
                .is_some_and(|s| s.len() == 32 && s.bytes().all(|b| b.is_ascii_hexdigit()))
        })
        .ok_or_else(invalid)?;
    let mut next = 0u64;
    let mut delay = Duration::from_millis(150);
    loop {
        let mut python = Vec::new();
        let mut lines = Box::pin(ndjson(stream));
        while let Some(line) = lines.next().await {
            let mut frame = match line {
                Err(e) if e.code == ErrorCode::Unavailable => break,
                other => other?,
            };
            super::super::stream_error(&frame)?;
            if frame["id"] != id || frame["v"] != 1 {
                return Err(invalid());
            }
            let op = frame["op"].as_str().ok_or_else(invalid)?;
            if op == "end" {
                if frame["next"].as_u64() != Some(next)
                    || !frame["timed_out"].is_boolean()
                    || frame["exit_code"]
                        .as_i64()
                        .and_then(|n| i32::try_from(n).ok())
                        .is_none()
                {
                    return Err(invalid());
                }
                if !python.is_empty() {
                    frame["python"] = serde_json::from_slice(&python).map_err(|_| invalid())?;
                }
                return Ok(frame);
            }
            let bytes = STANDARD
                .decode(frame["data"].as_str().ok_or_else(invalid)?)
                .map_err(|_| invalid())?;
            if bytes.is_empty() {
                return Err(invalid());
            }
            if op == "result" {
                if python.len() + bytes.len() > 16 << 20 || body["python"] != true {
                    return Err(invalid());
                }
                python.extend_from_slice(&bytes);
                continue;
            }
            if op != "chunk"
                || !python.is_empty()
                || !matches!(frame["stream"].as_str(), Some("stdout" | "stderr"))
            {
                return Err(invalid());
            }
            if frame["offset"].as_u64() != Some(next) {
                return Err(Error::conflict(format!(
                    "command {id} no longer has contiguous output at byte {next}"
                )));
            }
            output(&frame, &bytes)?;
            next = next.checked_add(bytes.len() as u64).ok_or_else(invalid)?;
            delay = Duration::from_millis(150);
        }
        drop(lines);
        let resume = format!("{commands}/{id}/output?from={next}&follow=true");
        stream = loop {
            if delay > Duration::from_secs(10) {
                return Err(Error::unavailable(format!(
                    "command {id} lost contact at byte {next}. Reconnect to its output"
                )));
            }
            tokio::time::sleep(delay).await;
            delay *= 2;
            match client.stream(&resume).await {
                Err(e) if e.code == ErrorCode::Unavailable => continue,
                other => break other?,
            }
        };
    }
}
