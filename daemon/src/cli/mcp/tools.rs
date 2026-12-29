use super::Server;
use crate::cli::{Client, encode, parse_duration_ms, parse_size, sandbox, write};
use crate::{Error, Result};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use futures_util::StreamExt;
use serde_json::{Value, json};

fn property(field: &str) -> Value {
    match field {
        "port" => json!({"type":"integer","minimum":1,"maximum":65535}),
        "cpu" | "up" | "down" => json!({"type":"integer","minimum":1}),
        "x" | "y" => json!({"type":"integer","minimum":0}),
        "public" | "background" => json!({"type":"boolean","default":false}),
        "labels" | "files" | "env" => {
            json!({"type":"object","additionalProperties":{"type":"string"}})
        }
        "connects_to" => json!({"type":"array","items":{"type":"string"}}),
        "internet" => json!({"type":"boolean","default":true}),
        "action" => {
            json!({"type":"string","enum":["screenshot","click","type","key","scroll"],"default":"screenshot"})
        }
        "memory" | "disk" => json!({"type":"string","description":"Size such as 4Gi"}),
        "sleep_after" | "remove_after" => {
            json!({"type":"string","description":"Duration such as 10m, 1d or never"})
        }
        "timeout" => json!({"type":"string","description":"Maximum runtime, e.g. 30s or 10m"}),
        "path" | "cwd" => json!({"type":"string","description":"Absolute path in the sandbox"}),
        _ => json!({"type":"string"}),
    }
}

pub(super) fn catalog(bound: Option<&str>) -> Vec<Value> {
    let mut tools = Vec::new();
    let mut add = |name: &str, description: &str, required: &[&str], optional: &[&str]| {
        let mut properties = json!({});
        for field in required.iter().chain(optional) {
            properties[*field] = property(field);
        }
        let mut required = required.to_vec();
        if let Some(selected) = bound {
            properties["name"] = json!({"type":"string","enum":[selected],"default":selected});
        } else {
            properties["name"] = property("name");
            if name != "create" {
                required.push("name");
            }
        }
        tools.push(json!({"name":name,"description":description,
            "inputSchema":{"type":"object","properties":properties,"required":required,"additionalProperties":false}}));
    };
    if bound.is_none() {
        add(
            "create",
            "Start a Linux sandbox. Use setup to clone a repository and prepare dependencies. An unnamed sandbox expires after a day of inactivity.",
            &[],
            &[
                "setup",
                "image",
                "snapshot",
                "cpu",
                "memory",
                "disk",
                "labels",
                "env",
                "files",
                "internet",
                "connects_to",
                "sleep_after",
                "remove_after",
            ],
        );
        add(
            "fork",
            "Copy a sandbox and its running programs to a new name (target), generated if omitted.",
            &[],
            &["target"],
        );
    }
    add(
        "remove",
        "Permanently delete the sandbox and its disk.",
        &[],
        &[],
    );
    add(
        "run",
        "Run a command and return exit_code and combined output. Reuse a shell ID for persistent state, or set background to start a server and get its command ID.",
        &["command"],
        &["cwd", "timeout", "shell", "background"],
    );
    add(
        "python",
        "Execute code in the persistent Python interpreter and return output, last value, charts and any traceback.",
        &["code"],
        &["timeout"],
    );
    add("read", "Read a UTF-8 file.", &["path"], &[]);
    add(
        "write",
        "Create or overwrite a UTF-8 file.",
        &["path", "content"],
        &[],
    );
    add(
        "edit",
        "Replace exactly one match of old with new in a file.",
        &["path", "old", "new"],
        &[],
    );
    add(
        "screen",
        "Capture a PNG or control the desktop. Click at x,y, type text, press a key, or scroll at x,y by up or down steps.",
        &[],
        &["action", "x", "y", "text", "key", "up", "down"],
    );
    add(
        "url",
        "Get an HTTPS link to a service. Anyone with the link can open it. Set public only to allow access without the link key.",
        &["port"],
        &["public"],
    );
    tools
}

fn validate(schema: &Value, args: &Value) -> Result<()> {
    for key in schema["required"].as_array().unwrap() {
        let key = key.as_str().unwrap();
        if args.get(key).is_none() {
            return Err(Error::invalid(format!("supply {key}")));
        }
    }
    for (key, value) in args.as_object().unwrap() {
        let def = &schema["properties"][key];
        let valid = match def["type"].as_str() {
            Some("string") => value.is_string(),
            Some("integer") => value.as_u64().is_some_and(|n| {
                n >= def["minimum"].as_u64().unwrap_or(0)
                    && n <= def["maximum"].as_u64().unwrap_or(u32::MAX as u64)
            }),
            Some("boolean") => value.is_boolean(),
            Some("object") => value
                .as_object()
                .is_some_and(|m| m.values().all(Value::is_string)),
            Some("array") => value
                .as_array()
                .is_some_and(|a| a.iter().all(Value::is_string)),
            _ => return Err(Error::invalid("unexpected tool argument")),
        };
        if !valid
            || def["enum"]
                .as_array()
                .is_some_and(|allowed| !allowed.contains(value))
        {
            return Err(Error::invalid(format!("invalid {key} for this tool")));
        }
    }
    Ok(())
}

fn text(value: Value) -> Value {
    let mut result = json!({"content":[{"type":"text","text":value.to_string()}]});
    result["structuredContent"] = value;
    result
}

pub(super) async fn call(server: &Server, tool: &Value, mut args: Value) -> Result<Value> {
    validate(&tool["inputSchema"], &args)?;
    let c = &server.client;
    let action = tool["name"].as_str().unwrap();
    let name = args["name"].as_str();
    let selector = if let Some(bound) = server.bound.as_deref() {
        if matches!(action, "create" | "fork")
            || name.is_some_and(|n| Some(n) != bound.split_once('@').map(|s| s.0))
        {
            return Err(Error::forbidden("session restricted to one sandbox"));
        }
        bound
    } else if action == "create" {
        for key in ["memory", "disk"] {
            if let Some(size) = args[key].as_str() {
                args[key] = json!(parse_size(size)?);
            }
        }
        for key in ["sleep_after", "remove_after"] {
            if let Some(value) = args[key].as_str() {
                args[key] = if value == "never" {
                    Value::Null
                } else {
                    json!(parse_duration_ms(value)?)
                };
            }
        }
        return write(c, "POST", sandbox::BOXES, Some(&args), &[])
            .await
            .map(text);
    } else {
        name.ok_or_else(|| Error::invalid("supply a sandbox name"))?
    };
    let path = sandbox::target(selector)?;
    match action {
        "fork" => write(
            c,
            "POST",
            &format!("{path}:fork"),
            Some(&json!({"name":args["target"]})),
            &[],
        )
        .await
        .map(text),
        "remove" => write(c, "DELETE", &path, None, &[]).await.map(text),
        "run" | "python" => command(c, selector, &args, action == "python").await,
        "screen" => screen(c, selector, &args).await,
        "url" => {
            let body = json!({"port":args["port"],"public":args["public"]==true});
            let value: Value = c
                .request("POST", &format!("{path}/urls"), Some(&body), &[])
                .await?;
            if !value["url"]
                .as_str()
                .is_some_and(|v| v.starts_with("https://") && !v.contains(char::is_control))
            {
                return Err(Error::unavailable("missing HTTPS link"));
            }
            Ok(text(value))
        }
        "read" | "write" | "edit" => {
            let url = file(&path, args["path"].as_str().unwrap());
            match action {
                "read" => {
                    let mut stream = c.stream(&format!("{url}&tar=false")).await?;
                    let mut data = Vec::new();
                    while let Some(chunk) = stream.next().await {
                        append(&mut data, &chunk?)?;
                    }
                    let data = String::from_utf8(data)
                        .map_err(|_| Error::invalid("read requires UTF-8 text"))?;
                    Ok(text(json!({"content":data})))
                }
                "write" => {
                    upload(c, &url, args["content"].as_str().unwrap()).await?;
                    Ok(text(json!({"written":true})))
                }
                _ => {
                    let edit = json!({"old":args["old"],"new":args["new"]});
                    c.request::<()>("PATCH", &url, Some(&edit), &[]).await?;
                    Ok(text(json!({"edited":true})))
                }
            }
        }
        _ => Err(Error::invalid("unknown tool")),
    }
}

fn file(base: &str, path: &str) -> String {
    format!("{base}/files?path={}", encode(path))
}

async fn upload(c: &Client, url: &str, content: &str) -> Result<()> {
    let bytes = bytes::Bytes::copy_from_slice(content.as_bytes());
    c.upload(
        "PUT",
        url,
        Box::pin(futures_util::stream::once(async move { Ok(bytes) })),
    )
    .await
}

fn append(out: &mut Vec<u8>, data: &[u8]) -> Result<()> {
    if out.len() + data.len() > 16 << 20 {
        return Err(Error::invalid(
            "tool output exceeds 16 MiB. Read a smaller range with run",
        ));
    }
    out.extend_from_slice(data);
    Ok(())
}

async fn command(c: &Client, selector: &str, args: &Value, python: bool) -> Result<Value> {
    let timeout = args["timeout"]
        .as_str()
        .map(parse_duration_ms)
        .transpose()?;
    let code = if python {
        &args["code"]
    } else {
        &args["command"]
    };
    let body = json!({"command":code,"python":python,"cwd":args["cwd"],"timeout":timeout,
        "shell":args["shell"],"background":args["background"]==true});
    if body["background"] == true {
        let path = format!("{}/commands", sandbox::target(selector)?);
        return c.request("POST", &path, Some(&body), &[]).await.map(text);
    }
    let mut output = Vec::new();
    let mut end = sandbox::execute(c, selector, &body, |_, data| append(&mut output, data)).await?;
    let mut result = json!({"id":end["id"],"exit_code":end["exit_code"],"timed_out":end["timed_out"],
        "output":String::from_utf8_lossy(&output)});
    let mut images = Vec::new();
    if python && let Some(data) = end.get_mut("python") {
        if data.get("value").is_none() || !(data["error"].is_null() || data["error"].is_string()) {
            return Err(Error::unavailable("invalid sandbox Python result"));
        }
        result["value"] = data["value"].take();
        result["error"] = data["error"].take();
        let charts = data["images"].as_array_mut().ok_or_else(bad_png)?;
        for item in charts.drain(..) {
            let Value::String(png) = item else {
                return Err(bad_png());
            };
            check_png(&STANDARD.decode(&png).map_err(|_| bad_png())?)?;
            images.push(image(png));
        }
    }
    let failed = !result["error"].is_null() || end["timed_out"] == true || end["exit_code"] != 0;
    let mut response = text(result);
    response["isError"] = json!(failed);
    response["content"].as_array_mut().unwrap().extend(images);
    Ok(response)
}

fn bad_png() -> Error {
    Error::unavailable("expected a PNG from the sandbox")
}

fn check_png(data: &[u8]) -> Result<()> {
    if !data.starts_with(b"\x89PNG\r\n\x1a\n") {
        return Err(bad_png());
    }
    Ok(())
}

fn image(data: String) -> Value {
    json!({"type":"image","mimeType":"image/png","data":data})
}

async fn screen(c: &Client, selector: &str, args: &Value) -> Result<Value> {
    let action = args["action"].as_str().unwrap_or("screenshot");
    let position = || -> Result<String> {
        let (Some(x), Some(y)) = (args["x"].as_u64(), args["y"].as_u64()) else {
            return Err(Error::invalid("supply x and y"));
        };
        Ok(format!("xdotool mousemove {x} {y} click"))
    };
    let script = match action {
        "screenshot" => "import -window root png:-".into(),
        "click" => format!("{} 1", position()?),
        "scroll" => {
            let (steps, button) = match (args["up"].as_u64(), args["down"].as_u64()) {
                (Some(n), None) => (n, 4),
                (None, Some(n)) => (n, 5),
                _ => return Err(Error::invalid("supply a step count for either up or down")),
            };
            format!("{} --repeat {steps} {button}", position()?)
        }
        "key" => {
            let key = args["key"]
                .as_str()
                .filter(|v| !v.is_empty() && !v.starts_with('-'))
                .ok_or_else(|| Error::invalid("supply a key name"))?;
            let key = if key == "Enter" { "Return" } else { key };
            format!(
                "xdotool key --clearmodifiers '{}'",
                key.replace('\'', "'\\''")
            )
        }
        "type" => {
            // Keep user text out of shell syntax and command history.
            let value = args["text"]
                .as_str()
                .ok_or_else(|| Error::invalid("supply text"))?;
            let path = format!("/tmp/.nca-type-{}", uuid::Uuid::new_v4().simple());
            upload(c, &file(&sandbox::target(selector)?, &path), value).await?;
            format!("trap 'rm -f -- {path}' EXIT; xdotool type --clearmodifiers --file {path}")
        }
        _ => return Err(Error::invalid("unknown desktop action")),
    };
    let body = json!({"command":format!("export DISPLAY=:0; {script}")});
    let mut png = Vec::new();
    let end = sandbox::execute(c, selector, &body, |frame, data| {
        if action == "screenshot" && frame["stream"] == "stdout" {
            append(&mut png, data)?;
        }
        Ok(())
    })
    .await?;
    if end["exit_code"] != 0 {
        return Err(Error::unavailable(
            "desktop command failed. Check display :0, import and xdotool in the sandbox",
        ));
    }
    if action == "screenshot" {
        check_png(&png)?;
        return Ok(json!({"content":[image(STANDARD.encode(png))]}));
    }
    Ok(text(json!({"ok":true})))
}
