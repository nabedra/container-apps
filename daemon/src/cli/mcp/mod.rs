//! MCP over stdio. One writer, one JSON-RPC message per line. A blocked
//! guest cannot prevent ping, cancellation, or another independent call.
mod tools;

use super::{Client, Global, admin_client, get, sandbox};
use crate::{Error, Result};
use futures_util::future::{AbortHandle, Abortable};
use futures_util::stream::{FuturesUnordered, StreamExt};
use serde_json::{Value, json};
use std::collections::HashMap;
use tokio::io::{AsyncBufRead, AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};

const MODERN: &str = "2026-07-28";
const LEGACY: &[&str] = &["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"];
const VERSION: &str = "io.modelcontextprotocol/protocolVersion";

struct Server {
    client: Client,
    bound: Option<String>,
    tools: Vec<Value>,
}

pub(super) async fn run(g: &Global, name: Option<String>) -> Result<()> {
    let client = admin_client(g).await?;
    let bound = if let Some(name) = name.as_deref() {
        let info = get(&client, &sandbox::path(name)?).await?;
        let id = info["id"]
            .as_str()
            .filter(|_| info["name"] == name)
            .ok_or_else(|| Error::unavailable("invalid sandbox identity"))?;
        let selector = format!("{name}@{id}");
        sandbox::target(&selector)?;
        Some(selector)
    } else {
        None
    };
    let server = Server {
        client,
        bound,
        tools: tools::catalog(name.as_deref()),
    };
    serve(&server).await
}

fn error(id: &Value, code: i32, message: &str) -> Value {
    json!({"jsonrpc":"2.0","id":id,"error":{"code":code,"message":message}})
}

fn answer(id: &Value, mut result: Value, modern: bool) -> Value {
    if modern {
        result["resultType"] = json!("complete");
    }
    let mut response = json!({"jsonrpc":"2.0","id":id});
    response["result"] = result;
    response
}

async fn send(response: Value) -> Result<()> {
    let mut bytes = serde_json::to_vec(&response)?;
    bytes.push(b'\n');
    let mut stdout = tokio::io::stdout();
    stdout.write_all(&bytes).await?;
    stdout.flush().await?;
    Ok(())
}

async fn read(input: &mut (impl AsyncBufRead + Unpin)) -> Result<Option<Vec<u8>>> {
    let mut bytes = Vec::new();
    let limit = crate::api::client::MAX_BODY as u64;
    let n = (&mut *input)
        .take(limit)
        .read_until(b'\n', &mut bytes)
        .await?;
    if n == 0 {
        return Ok(None);
    }
    if n as u64 == limit && !bytes.ends_with(b"\n") {
        // Drain the oversized message in bounded pieces so its suffix
        // can never be interpreted as a second request.
        while !bytes.ends_with(b"\n") {
            bytes.clear();
            if (&mut *input)
                .take(limit)
                .read_until(b'\n', &mut bytes)
                .await?
                == 0
            {
                break;
            }
        }
        bytes.clear();
    }
    Ok(Some(bytes))
}

#[derive(PartialEq)]
enum Handshake {
    New,
    Initializing,
    Ready,
}

async fn serve(server: &Server) -> Result<()> {
    let mut input = BufReader::new(tokio::io::stdin());
    let mut calls = FuturesUnordered::new();
    let mut pending = HashMap::<Value, AbortHandle>::new();
    let mut handshake = Handshake::New;
    let info = json!({"name":"nca","version":crate::VERSION});
    loop {
        // Keep the partially read line across completions. EOF drops all
        // readers, as with a CLI disconnect. Guest jobs have their own lifetime.
        let mut line = std::pin::pin!(read(&mut input));
        let bytes = loop {
            tokio::select! {
                msg = &mut line => match msg? {
                    Some(msg) => break msg,
                    None => return Ok(()),
                },
                Some((id, reply)) = calls.next(), if !calls.is_empty() => {
                    pending.remove(&id);
                    if let Ok(response) = reply {
                        send(response).await?;
                    }
                }
            }
        };
        let Ok(mut request) = serde_json::from_slice::<Value>(&bytes) else {
            send(error(&Value::Null, -32700, "Parse error")).await?;
            continue;
        };
        let id = &request["id"];
        let method = request["method"].as_str().unwrap_or("");
        let params = &request["params"];
        if request["jsonrpc"] != "2.0"
            || method.is_empty()
            || request.get("id").is_some() && !(id.is_string() || id.is_i64() || id.is_u64())
        {
            send(error(&Value::Null, -32600, "Invalid request")).await?;
            continue;
        }
        if request.get("id").is_none() {
            match method {
                "notifications/initialized" if handshake == Handshake::Initializing => {
                    handshake = Handshake::Ready;
                }
                "notifications/cancelled" => {
                    if let Some(handle) = pending.get(&params["requestId"]) {
                        handle.abort();
                    }
                }
                _ => {}
            }
            continue;
        }
        let version = params["_meta"].get(VERSION);
        let modern = version.is_some();
        let reply = if pending.contains_key(id) {
            error(id, -32600, "Request ID already in use")
        } else if request.get("params").is_some() && !params.is_object() {
            error(id, -32602, "Expected a params object")
        } else if let Some(v) = version
            && v != MODERN
        {
            let mut reply = error(id, -32022, "Unsupported protocol version");
            reply["error"]["data"] = json!({"supported":[MODERN],"requested":v});
            reply
        } else {
            match method {
                "initialize" if !modern && handshake == Handshake::New => {
                    let Some(v) = params["protocolVersion"].as_str() else {
                        send(error(id, -32602, "Missing protocolVersion")).await?;
                        continue;
                    };
                    handshake = Handshake::Initializing;
                    let supported = if LEGACY.contains(&v) { v } else { LEGACY[0] };
                    answer(
                        id,
                        json!({"protocolVersion":supported,"capabilities":{"tools":{}},"serverInfo":info}),
                        false,
                    )
                }
                "server/discover" if modern => answer(
                    id,
                    json!({"supportedVersions":[MODERN],
                    "capabilities":{"tools":{}},"_meta":{"io.modelcontextprotocol/serverInfo":info}}),
                    true,
                ),
                "ping" => answer(id, json!({}), modern),
                _ if !modern && handshake != Handshake::Ready => {
                    error(id, -32600, "Initialize the MCP client first")
                }
                "tools/list" => answer(id, json!({"tools":server.tools}), modern),
                "tools/call" => {
                    let Some(tool) = server.tools.iter().find(|t| t["name"] == params["name"])
                    else {
                        send(error(id, -32602, "Unknown or unavailable tool")).await?;
                        continue;
                    };
                    if params.get("arguments").is_some_and(|v| !v.is_object()) {
                        send(error(id, -32602, "Expected an arguments object")).await?;
                        continue;
                    }
                    if pending.len() >= 128 {
                        send(error(
                            id,
                            -32603,
                            "Too many concurrent tool calls. Retry later",
                        ))
                        .await?;
                        continue;
                    }
                    let (handle, registration) = AbortHandle::new_pair();
                    let id = id.clone();
                    pending.insert(id.clone(), handle);
                    let args = request["params"]
                        .as_object_mut()
                        .and_then(|p| p.remove("arguments"))
                        .unwrap_or_else(|| json!({}));
                    calls.push(async move {
                        let call = tools::call(server, tool, args);
                        let reply = Abortable::new(call, registration).await.map(|result| {
                            let body = result.unwrap_or_else(|e| {
                                json!({"isError":true,"content":[{"type":"text","text":e.to_string()}]})
                            });
                            answer(&id, body, modern)
                        });
                        (id, reply)
                    });
                    continue;
                }
                _ => error(id, -32601, "Method not found"),
            }
        };
        send(reply).await?;
    }
}
