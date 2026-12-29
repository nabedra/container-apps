//! noVNC is reachable only through authenticated sandbox connections. The
//! browser's random URL prefix is checked on every asset and WebSocket. The
//! guest sees neither the prefix nor the browser's local cookies or referrer.
use super::{Client, Global, done, get, path};
use crate::{Error, Result};
use bytes::Bytes;
use http_body_util::{BodyExt, Empty, combinators::UnsyncBoxBody};
use hyper::{Request, Response, StatusCode, body::Incoming, header};
use hyper_util::rt::TokioIo;
use serde_json::json;
use std::process::{Command, Stdio};
use std::sync::Arc;
use std::time::Duration;
use tokio::net::TcpListener;
use tokio::time::timeout;

struct Screen {
    client: Client,
    target: String,
    host: String,
    prefix: String,
}

pub(super) async fn open(g: &Global, client: Client, name: &str) -> Result<()> {
    let endpoint = path(name)?;
    get(&client, &endpoint).await?;
    let socket = TcpListener::bind((std::net::Ipv4Addr::LOCALHOST, 0)).await?;
    let host = socket.local_addr()?.to_string();
    let key = uuid::Uuid::new_v4().simple();
    // noVNC resolves this path next to vnc.html, under the same prefix.
    let url = format!("http://{host}/{key}/vnc.html?autoconnect=1&path=websockify");
    let screen = Arc::new(Screen {
        client,
        target: format!("{endpoint}/connect?port=6080"),
        host,
        prefix: format!("/{key}/"),
    });
    done(g, url.clone(), &json!({"url":url}));
    #[cfg(target_os = "macos")]
    let mut launch = Command::new("open");
    #[cfg(windows)]
    let mut launch = {
        let mut launch = Command::new("rundll32.exe");
        launch.arg("url.dll,FileProtocolHandler");
        launch
    };
    #[cfg(not(any(windows, target_os = "macos")))]
    let mut launch = Command::new("xdg-open");
    match launch
        .arg(url)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
    {
        Ok(mut process) => {
            std::thread::spawn(move || {
                let _ = process.wait();
            });
        }
        Err(_) => eprintln!("Open the printed screen address in your browser."),
    }
    loop {
        let (browser, _) = socket.accept().await?;
        let screen = screen.clone();
        tokio::spawn(async move {
            let service = hyper::service::service_fn(move |request| {
                let screen = screen.clone();
                async move {
                    Ok::<_, std::convert::Infallible>(screen.serve(request).await.unwrap_or_else(
                        |e| {
                            eprintln!("screen: {e}");
                            empty(StatusCode::BAD_GATEWAY)
                        },
                    ))
                }
            });
            let mut http = hyper::server::conn::http1::Builder::new();
            http.timer(hyper_util::rt::TokioTimer::new())
                .header_read_timeout(Duration::from_secs(10));
            let _ = http
                .serve_connection(TokioIo::new(browser), service)
                .with_upgrades()
                .await;
        });
    }
}

type Body = UnsyncBoxBody<Bytes, hyper::Error>;

fn empty(status: StatusCode) -> Response<Body> {
    let mut response = Response::new(
        Empty::<Bytes>::new()
            .map_err(|never| match never {})
            .boxed_unsync(),
    );
    *response.status_mut() = status;
    response
}

impl Screen {
    async fn serve(&self, mut req: Request<Incoming>) -> Result<Response<Body>> {
        let h = req.headers();
        let origin = format!("http://{}", self.host);
        let Some(asset) = req.uri().path().strip_prefix(&self.prefix) else {
            return Ok(empty(StatusCode::NOT_FOUND));
        };
        let ws = asset == "websockify";
        if req.method() != hyper::Method::GET
            || req.uri().authority().is_some()
            || !h.get(header::HOST).is_some_and(|v| v == self.host.as_str())
            || h.get(header::ORIGIN).is_some_and(|v| v != origin.as_str())
            || h.contains_key(header::TRANSFER_ENCODING)
            || h.get(header::CONTENT_LENGTH).is_some_and(|v| v != "0")
            || asset.split('/').any(|p| matches!(p, "" | "." | ".."))
            || !asset
                .bytes()
                .all(|c| c.is_ascii_alphanumeric() || b"/._-".contains(&c))
            || ws
                && (!h.contains_key(header::ORIGIN)
                    || !h
                        .get(header::UPGRADE)
                        .is_some_and(|v| v.as_bytes().eq_ignore_ascii_case(b"websocket")))
        {
            return Ok(empty(StatusCode::FORBIDDEN));
        }
        let mut request = Request::get(format!("/{asset}")).header(header::HOST, "127.0.0.1:6080");
        if ws {
            request = request
                .header(header::CONNECTION, "Upgrade")
                .header(header::UPGRADE, "websocket");
            for k in [
                header::SEC_WEBSOCKET_KEY,
                header::SEC_WEBSOCKET_VERSION,
                header::SEC_WEBSOCKET_PROTOCOL,
            ] {
                if let Some(v) = h.get(&k) {
                    request = request.header(k, v);
                }
            }
        }
        let request = request
            .body(Empty::<Bytes>::new())
            .map_err(Error::internal)?;
        let (_, tunnel) = self.client.tunnel(&self.target, &[]).await?;
        let (mut sender, connection) =
            hyper::client::conn::http1::handshake(TokioIo::new(tunnel)).await?;
        tokio::spawn(async move {
            let _ = connection.with_upgrades().await;
        });
        let mut answer = timeout(Duration::from_secs(20), sender.send_request(request))
            .await
            .map_err(|_| Error::unavailable("desktop did not answer"))??;
        if ws {
            if answer.status() != StatusCode::SWITCHING_PROTOCOLS
                || !answer
                    .headers()
                    .get(header::UPGRADE)
                    .is_some_and(|v| v.as_bytes().eq_ignore_ascii_case(b"websocket"))
            {
                return Err(Error::unavailable("desktop did not accept WebSocket"));
            }
            let mut response = empty(StatusCode::SWITCHING_PROTOCOLS);
            let h = response.headers_mut();
            h.insert(
                header::CONNECTION,
                header::HeaderValue::from_static("Upgrade"),
            );
            h.insert(
                header::UPGRADE,
                header::HeaderValue::from_static("websocket"),
            );
            for k in [header::SEC_WEBSOCKET_ACCEPT, header::SEC_WEBSOCKET_PROTOCOL] {
                if let Some(v) = answer.headers().get(&k) {
                    h.insert(k, v.clone());
                }
            }
            let pending = hyper::upgrade::on(&mut req);
            let mut server = TokioIo::new(hyper::upgrade::on(&mut answer).await?);
            tokio::spawn(async move {
                if let Ok(Ok(socket)) = timeout(Duration::from_secs(10), pending).await {
                    let _ =
                        tokio::io::copy_bidirectional(&mut TokioIo::new(socket), &mut server).await;
                }
            });
            return Ok(response);
        }
        if !answer.status().is_success() {
            return Ok(empty(StatusCode::NOT_FOUND));
        }
        let mut response=Response::builder()
            .header(header::CACHE_CONTROL,"no-store")
            .header(header::REFERRER_POLICY,"no-referrer")
            .header(header::CONTENT_SECURITY_POLICY,format!("default-src 'self' blob: data: 'unsafe-inline' 'wasm-unsafe-eval'; connect-src 'self' ws://{}; frame-ancestors 'none'; base-uri 'none'; form-action 'none'; worker-src blob:", self.host));
        if let Some(v) = answer.headers().get(header::CONTENT_TYPE) {
            response = response.header(header::CONTENT_TYPE, v);
        }
        response
            .body(answer.into_body().boxed_unsync())
            .map_err(Error::internal)
    }
}
