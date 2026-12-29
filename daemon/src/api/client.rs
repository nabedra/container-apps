//! Owner: F (1.1.0: P11). Plan: CLI reference ("The first group ... talk to the local daemon
//! over the Unix socket; everything else uses the admin API, locally or through a context").
//!
//! The one HTTP client of the admin API (CLI, tests) and of the peer API (view sync, status,
//! Raft RPC and forwarding, join). `hyper` HTTP/1.1 over a Unix socket or over
//! `tokio-rustls`; errors decode [`crate::error::ErrorBody`] back into [`crate::Error`].
//!
//! Every request names `X-NCA-API-Version: 3`. A remote
//! context holds one endpoint and one `nca_v1` API key; [`ApiKey`] is this client's own
//! parser of that key, and the TLS of a context trusts only the CA the key carries.
//!
//! One connection per request for the CLI, contexts and joins. A daemon's own peer API
//! client (view polls, status reports) reuses the keep-alive connections of that daemon's
//! [`crate::raft::net::Pool`], a few per voter, so 200 members do not each pay a TLS
//! handshake per poll on the voters. Every call has a connect timeout and a response-head timeout; a write whose
//! outcome the client cannot know (sent, then no answer) is reported as `unknown_outcome`.

use crate::auth::provider;
use crate::error::{ErrorBody, ErrorCode};
use crate::types::LogStream;
#[cfg(feature = "daemon")]
use crate::types::ViewDelta;
use crate::{Error, Result};
use bytes::Bytes;
use futures_util::TryStreamExt;
use http_body_util::{BodyExt, Full, Limited, StreamBody, combinators::UnsyncBoxBody};
use hyper::body::Incoming;
use hyper_util::rt::TokioIo;
use rustls::pki_types::CertificateDer;
use std::net::SocketAddr;
#[cfg(feature = "daemon")]
use std::path::Path;
use std::path::PathBuf;
use std::sync::Arc;
use std::time::Duration;
use tokio::io::{AsyncRead, AsyncWrite};

/// Dialing a socket or a TCP peer, including the TLS handshake.
pub const CONNECT_TIMEOUT: Duration = Duration::from_secs(10);
/// From sending the request to the response head and, for [`Client::request`], the whole
/// body. Longer than the view long-poll hold time (30 s) and the propose timeout (10 s).
pub const REQUEST_TIMEOUT: Duration = Duration::from_secs(120);
/// Largest JSON body [`Client::request`] accepts.
pub const MAX_BODY: usize = 64 * 1024 * 1024;
/// Largest single line [`ndjson`] buffers before it gives up on the stream.
pub const MAX_LINE: usize = 4 * 1024 * 1024;
/// Larger peer views are decoded on the blocking pool.
#[cfg(feature = "daemon")]
const INLINE_VIEW_BYTES: usize = 64 * 1024;
#[cfg(feature = "daemon")]
static VIEW_DECODERS: tokio::sync::Semaphore = tokio::sync::Semaphore::const_new(2);

/// The local daemon's socket.
pub const LOCAL_SOCKET: &str = "/run/nca/nca.sock";
/// The default admin API port.
pub const DEFAULT_PORT: u16 = 7400;

#[derive(Clone, Debug)]
pub enum Endpoint {
    #[cfg(feature = "daemon")]
    Unix(PathBuf),
    /// TLS; the CA is pinned through [`Client::tls`] (contexts, peers) or, when that is
    /// `None`, the native roots are used.
    Tls {
        addr: SocketAddr,
        server_name: String,
    },
}

#[derive(Clone)]
pub struct Client {
    pub endpoint: Endpoint,
    /// `Authorization: Bearer ...` for the admin API.
    pub token: Option<String>,
    /// Client config with the machine certificate for the peer API, or CA-pinned for contexts.
    pub tls: Option<Arc<rustls::ClientConfig>>,
    /// Source IP of outgoing TCP connections: the IP of `cfg.listen` when it is a specific
    /// address (peer calls of a daemon), `None` for the OS's choice (CLI, tests).
    pub bind: Option<std::net::IpAddr>,
}

/// The source IP a daemon's outgoing peer sockets use: `listen`'s IP when it is specific.
pub fn listen_bind(listen: SocketAddr) -> Option<std::net::IpAddr> {
    (!listen.ip().is_unspecified()).then(|| listen.ip())
}

/// `TcpStream::connect`, from `bind` when given (same address family only).
pub async fn connect_tcp(
    bind: Option<std::net::IpAddr>,
    addr: SocketAddr,
) -> std::io::Result<tokio::net::TcpStream> {
    match bind {
        Some(ip) if ip.is_ipv4() == addr.is_ipv4() => {
            let sock = if addr.is_ipv4() {
                tokio::net::TcpSocket::new_v4()?
            } else {
                tokio::net::TcpSocket::new_v6()?
            };
            sock.bind(SocketAddr::new(ip, 0))?;
            sock.connect(addr).await
        }
        _ => tokio::net::TcpStream::connect(addr).await,
    }
}

impl std::fmt::Debug for Client {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        // The token is a credential: never printed.
        f.debug_struct("Client")
            .field("endpoint", &self.endpoint)
            .field("token", &self.token.as_ref().map(|_| "<redacted>"))
            .finish()
    }
}

impl Client {
    /// The local daemon over `/run/nca/nca.sock`.
    #[cfg(feature = "daemon")]
    pub fn local(socket: PathBuf) -> Client {
        Client {
            endpoint: Endpoint::Unix(socket),
            token: None,
            tls: None,
            bind: None,
        }
    }

    /// A remote context: TLS to `ctx.endpoint` trusting only the CA inside the
    /// context's `nca_v1` key, with that key as the bearer.
    pub async fn from_context(name: &str, ctx: &Context) -> Result<Client> {
        let key = ApiKey::parse(&ctx.api_key)
            .map_err(|e| Error::invalid(format!("context {name:?}: {}", e.message)))?;
        Client::with_key(&ctx.endpoint, &key).await
    }

    /// `endpoint` over TLS trusting only `key`'s CA, `key` as bearer.
    pub async fn with_key(endpoint: &str, key: &ApiKey) -> Result<Client> {
        let (host, port) = split_endpoint(endpoint)?;
        let addr = tokio::time::timeout(CONNECT_TIMEOUT, tokio::net::lookup_host((&*host, port)))
            .await
            .map_err(|_| Error::unavailable(format!("resolving {host}: timed out")))?
            .map_err(|e| Error::unavailable(format!("resolving {host}: {e}")))?
            .next()
            .ok_or_else(|| Error::unavailable(format!("resolving {host}: no address")))?;
        Ok(Client {
            endpoint: Endpoint::Tls {
                addr,
                server_name: host,
            },
            token: Some(key.raw.clone()),
            tls: Some(key.tls()?),
            bind: None,
        })
    }

    /// JSON request; `body` `None` sends no body. Extra headers: `If-Match`, `Idempotency-Key`.
    /// An empty success body decodes as JSON `null` (so `T = ()` and `Option<_>` work).
    pub async fn request<T: serde::de::DeserializeOwned>(
        &self,
        method: &str,
        path: &str,
        body: Option<&serde_json::Value>,
        headers: &[(&str, &str)],
    ) -> Result<T> {
        self.request_decoded(method, path, body, headers, |bytes| async move {
            decode_response(method, path, &bytes)
        })
        .await
    }

    #[cfg(feature = "daemon")]
    pub(crate) async fn request_view(&self, path: &str) -> Result<ViewDelta> {
        // A process may host several nodes. Limit concurrent decoding work while its
        // runtime continues driving peer I/O. A timed-out job keeps its permit until it ends.
        self.request_decoded("GET", path, None, &[], |bytes| async move {
            if bytes.len() <= INLINE_VIEW_BYTES {
                return decode_response("GET", path, &bytes);
            }
            let permit = VIEW_DECODERS.acquire().await.map_err(Error::internal)?;
            let path = path.to_owned();
            crate::probe::blocking(move || {
                let _permit = permit;
                decode_response("GET", &path, &bytes)
            })
            .await
            .map_err(Error::internal)?
        })
        .await
    }

    async fn request_decoded<T, F: Future<Output = Result<T>>>(
        &self,
        method: &str,
        path: &str,
        body: Option<&serde_json::Value>,
        headers: &[(&str, &str)],
        decode: impl FnOnce(Bytes) -> F,
    ) -> Result<T> {
        let is_read = method.eq_ignore_ascii_case("GET") || method.eq_ignore_ascii_case("HEAD");
        let work = async {
            #[cfg(feature = "daemon")]
            if let Some((pool, addr)) = self.pool() {
                let bytes = self
                    .pooled(&pool, addr, method, path, body, headers, is_read)
                    .await?;
                return decode(bytes).await;
            }
            let bytes = {
                let resp = self.send(method, path, body, headers).await?;
                let status = resp.status();
                let bytes = read_limited(resp.into_body(), MAX_BODY).await?;
                if !status.is_success() {
                    return Err(decode_error(status.as_u16(), &bytes));
                }
                bytes
            };
            decode(bytes).await
        };
        match tokio::time::timeout(REQUEST_TIMEOUT, work).await {
            Ok(r) => r,
            Err(_) if is_read => Err(Error::unavailable(format!("{method} {path}: timed out"))),
            Err(_) => Err(Error::unknown_outcome(format!(
                "{method} {path}: no answer within {}s; the write may or may not have happened",
                REQUEST_TIMEOUT.as_secs()
            ))),
        }
    }

    /// Streaming response (logs, `events?follow=1`), one chunk at a time.
    pub async fn stream(&self, path: &str) -> Result<LogStream> {
        self.stream_request("GET", path, None, &[]).await
    }

    /// [`Client::stream`] plus the response headers (`X-NCA-Event-Cursor` names the cursor an
    /// event stream starts after).
    pub async fn stream_with_headers(&self, path: &str) -> Result<(hyper::HeaderMap, LogStream)> {
        self.stream_request_with_headers("GET", path, None, &[])
            .await
    }

    /// Like [`Client::stream`] for any method; an error status is decoded before returning.
    /// Only the response head is under [`REQUEST_TIMEOUT`]; the body may stay open.
    pub async fn stream_request(
        &self,
        method: &str,
        path: &str,
        body: Option<&serde_json::Value>,
        headers: &[(&str, &str)],
    ) -> Result<LogStream> {
        self.stream_request_with_headers(method, path, body, headers)
            .await
            .map(|(_, s)| s)
    }

    /// [`Client::stream_request`] plus the response headers.
    pub async fn stream_request_with_headers(
        &self,
        method: &str,
        path: &str,
        body: Option<&serde_json::Value>,
        headers: &[(&str, &str)],
    ) -> Result<(hyper::HeaderMap, LogStream)> {
        let resp = tokio::time::timeout(REQUEST_TIMEOUT, self.send(method, path, body, headers))
            .await
            .map_err(|_| Error::unavailable(format!("{method} {path}: timed out")))??;
        let status = resp.status();
        if !status.is_success() {
            let bytes =
                tokio::time::timeout(REQUEST_TIMEOUT, read_limited(resp.into_body(), 1 << 20))
                    .await
                    .map_err(|_| Error::unavailable(format!("{method} {path}: timed out")))??;
            return Err(decode_error(status.as_u16(), &bytes));
        }
        let (head, body) = resp.into_parts();
        let s = futures_util::stream::unfold(Some(body), |state| async move {
            let mut body = state?;
            loop {
                match body.frame().await {
                    None => return None,
                    Some(Err(e)) => {
                        return Some((Err(Error::unavailable(format!("stream: {e}"))), None));
                    }
                    Some(Ok(frame)) => {
                        if let Ok(data) = frame.into_data() {
                            if !data.is_empty() {
                                return Some((Ok(data), Some(body)));
                            }
                        }
                    }
                }
            }
        });
        Ok((head.headers, Box::pin(s)))
    }

    /// The keep-alive pool of the daemon this client speaks for, when it is a peer API client
    /// of a running daemon (its TLS config is that daemon's machine certificate config).
    /// The CLI, contexts, joins and tests use one connection per request as before.
    #[cfg(feature = "daemon")]
    fn pool(&self) -> Option<(Arc<crate::raft::net::Pool>, SocketAddr)> {
        let Endpoint::Tls { addr, .. } = &self.endpoint else {
            return None;
        };
        if self.token.is_some() {
            return None;
        }
        let pool = crate::raft::net::pool_for(self.tls.as_ref()?, self.bind)?;
        Some((pool, *addr))
    }

    /// [`Client::request`] over a pooled connection: the answer's bytes on success.
    #[allow(clippy::too_many_arguments)]
    #[cfg(feature = "daemon")]
    async fn pooled(
        &self,
        pool: &Arc<crate::raft::net::Pool>,
        addr: SocketAddr,
        method: &str,
        path: &str,
        body: Option<&serde_json::Value>,
        headers: &[(&str, &str)],
        is_read: bool,
    ) -> Result<Bytes> {
        use crate::raft::net::CallError;
        let m = hyper::Method::from_bytes(method.as_bytes())
            .map_err(|_| Error::invalid(format!("bad method {method:?}")))?;
        let mut hs: Vec<(&str, &str)> = headers.to_vec();
        let payload = match body {
            Some(v) => {
                hs.push(("content-type", "application/json"));
                Bytes::from(serde_json::to_vec(v)?)
            }
            None => Bytes::new(),
        };
        let ua = concat!("nca/", env!("CARGO_PKG_VERSION"));
        hs.push(("user-agent", ua));
        match pool.request(addr, m, path, &hs, payload).await {
            Ok(bytes) => Ok(bytes),
            Err(CallError::NotSent(e) | CallError::Answered(e)) => Err(e),
            Err(CallError::Lost(e)) if is_read => Err(e),
            Err(CallError::Lost(e)) => Err(Error::unknown_outcome(format!(
                "{method} {path}: {}; the write may or may not have happened",
                e.message
            ))),
        }
    }

    pub(super) async fn send(
        &self,
        method: &str,
        path: &str,
        body: Option<&serde_json::Value>,
        headers: &[(&str, &str)],
    ) -> Result<hyper::Response<Incoming>> {
        let mut extra = headers.to_vec();
        let data = if let Some(value) = body {
            extra.push(("content-type", "application/json"));
            Bytes::from(serde_json::to_vec(value)?)
        } else {
            Bytes::new()
        };
        let payload = Full::new(data)
            .map_err(|never| match never {})
            .boxed_unsync();
        self.send_body(method, path, &extra, payload).await
    }

    /// The client never retries a write to a guest. Read each chunk only as
    /// HTTP drains the preceding ones. No overall timeout on large transfers.
    pub async fn upload(&self, method: &str, path: &str, data: LogStream) -> Result<()> {
        let body = StreamBody::new(data.map_ok(hyper::body::Frame::data)).boxed_unsync();
        let resp = self
            .send_body(
                method,
                path,
                &[("content-type", "application/octet-stream")],
                body,
            )
            .await?;
        let status = resp.status();
        let answer = read_limited(resp.into_body(), 1 << 20).await?;
        if !status.is_success() {
            return Err(decode_error(status.as_u16(), &answer));
        }
        Ok(())
    }

    /// One authenticated, full-duplex connection, preserving any bytes read
    /// with the upgrade. Neither direction carries HTTP after the handshake.
    pub async fn tunnel(
        &self,
        path: &str,
        headers: &[(&str, &str)],
    ) -> Result<(hyper::HeaderMap, TokioIo<hyper::upgrade::Upgraded>)> {
        let mut extra = headers.to_vec();
        extra.extend([("connection", "Upgrade"), ("upgrade", "tcp")]);
        let open = async {
            let mut response = self.send("GET", path, None, &extra).await?;
            let status = response.status();
            if status != hyper::StatusCode::SWITCHING_PROTOCOLS {
                let answer = read_limited(response.into_body(), 1 << 20).await?;
                return Err(decode_error(status.as_u16(), &answer));
            }
            if !response
                .headers()
                .get("upgrade")
                .is_some_and(|v| v.as_bytes().eq_ignore_ascii_case(b"tcp"))
                || !response.headers().get_all("connection").iter().any(|v| {
                    v.as_bytes()
                        .split(|b| *b == b',')
                        .any(|p| p.trim_ascii().eq_ignore_ascii_case(b"upgrade"))
                })
            {
                return Err(Error::unavailable("invalid sandbox tunnel upgrade"));
            }
            let socket = hyper::upgrade::on(&mut response).await?;
            Ok((response.into_parts().0.headers, TokioIo::new(socket)))
        };
        tokio::time::timeout(REQUEST_TIMEOUT, open)
            .await
            .map_err(|_| Error::unavailable("opening sandbox tunnel timed out"))?
    }

    async fn send_body(
        &self,
        method: &str,
        path: &str,
        headers: &[(&str, &str)],
        payload: UnsyncBoxBody<Bytes, Error>,
    ) -> Result<hyper::Response<Incoming>> {
        let m = hyper::Method::from_bytes(method.as_bytes())
            .map_err(|_| Error::invalid(format!("bad method {method:?}")))?;
        let host = match &self.endpoint {
            #[cfg(feature = "daemon")]
            Endpoint::Unix(_) => "localhost".to_string(),
            Endpoint::Tls { addr, server_name } if server_name.contains(':') => {
                format!("[{server_name}]:{}", addr.port())
            }
            Endpoint::Tls { addr, server_name } => format!("{server_name}:{}", addr.port()),
        };
        let mut b = hyper::Request::builder()
            .method(m)
            .uri(path)
            .header(hyper::header::HOST, host)
            .header(hyper::header::ACCEPT, "application/json")
            .header(
                hyper::header::USER_AGENT,
                concat!("nca/", env!("CARGO_PKG_VERSION")),
            )
            // (1.1.0) Peer calls and `/v3/join` check it.
            .header(crate::contract::DAEMON_VERSION_HEADER, crate::VERSION)
            // (1.1.0) The admin API version this client speaks.
            .header(
                crate::contract::API_VERSION_HEADER,
                crate::contract::API_VERSION_STR,
            );
        if let Some(t) = &self.token {
            b = b.header(hyper::header::AUTHORIZATION, format!("Bearer {t}"));
        }
        for (k, v) in headers {
            b = b.header(*k, *v);
        }
        let req = b
            .body(payload)
            .map_err(|e| Error::invalid(format!("bad request {method} {path}: {e}")))?;
        let is_read = req.method() == hyper::Method::GET || req.method() == hyper::Method::HEAD;

        match &self.endpoint {
            #[cfg(feature = "daemon")]
            Endpoint::Unix(sock) => {
                let io =
                    tokio::time::timeout(CONNECT_TIMEOUT, tokio::net::UnixStream::connect(sock))
                        .await
                        .map_err(|_| unreachable_local(sock, "timed out"))?
                        .map_err(|e| unreachable_local(sock, &e.to_string()))?;
                exchange(io, req, is_read).await
            }
            Endpoint::Tls { addr, server_name } => {
                let cfg = match &self.tls {
                    Some(c) => c.clone(),
                    None => native_tls()?,
                };
                let name = rustls::pki_types::ServerName::try_from(server_name.clone())
                    .map_err(|_| Error::invalid(format!("bad server name {server_name:?}")))?;
                let connect = async {
                    let tcp = connect_tcp(self.bind, *addr).await?;
                    let _ = tcp.set_nodelay(true);
                    tokio_rustls::TlsConnector::from(cfg)
                        .connect(name, tcp)
                        .await
                };
                let io = tokio::time::timeout(CONNECT_TIMEOUT, connect)
                    .await
                    .map_err(|_| Error::unavailable(format!("connecting to {addr}: timed out")))?
                    .map_err(|e| Error::unavailable(format!("connecting to {addr}: {e}")))?;
                // Without a configuration of its own the call goes to a host outside the cluster.
                if self.tls.is_some() {
                    crate::auth::check_exchange(io.get_ref().1)?;
                }
                exchange(io, req, is_read).await
            }
        }
    }
}

const UNREACHABLE_LOCAL: &str = "cannot reach the local daemon at ";

#[cfg(feature = "daemon")]
fn unreachable_local(sock: &Path, why: &str) -> Error {
    Error::unavailable(format!(
        "{UNREACHABLE_LOCAL}{} ({why}); is it installed and running, and are you root?",
        sock.display()
    ))
}

/// Whether `e` says the local daemon's socket could not be reached (nothing was sent).
pub fn is_unreachable_local(e: &Error) -> bool {
    e.code == ErrorCode::Unavailable && e.message.starts_with(UNREACHABLE_LOCAL)
}

const CUT: &str = "the connection ended before the answer: ";

/// Whether `e` says a read got no whole answer because its connection ended.
pub fn is_cut(e: &Error) -> bool {
    e.code == ErrorCode::Unavailable && e.message.contains(CUT)
}

async fn exchange<S>(
    io: S,
    req: hyper::Request<UnsyncBoxBody<Bytes, Error>>,
    is_read: bool,
) -> Result<hyper::Response<Incoming>>
where
    S: AsyncRead + AsyncWrite + Unpin + Send + 'static,
{
    let (mut sender, conn) = hyper::client::conn::http1::handshake(TokioIo::new(io))
        .await
        .map_err(|e| Error::unavailable(format!("http handshake: {e}")))?;
    tokio::spawn(async move {
        if let Err(e) = conn.with_upgrades().await {
            tracing::debug!(error = %e, "client connection closed");
        }
    });
    let what = format!("{} {}", req.method(), req.uri());
    sender.send_request(req).await.map_err(|e| {
        if is_read {
            Error::unavailable(format!("{what}: {CUT}{e}"))
        } else {
            Error::unknown_outcome(format!(
                "{what}: {e}; the write may or may not have happened"
            ))
        }
    })
}

async fn read_limited(body: Incoming, limit: usize) -> Result<Bytes> {
    Limited::new(body, limit)
        .collect()
        .await
        .map(|c| c.to_bytes())
        .map_err(|e| Error::unavailable(format!("reading response: {CUT}{e}")))
}

fn decode_response<T: serde::de::DeserializeOwned>(
    method: &str,
    path: &str,
    bytes: &[u8],
) -> Result<T> {
    let text = if bytes.iter().all(|b| b.is_ascii_whitespace()) {
        b"null"
    } else {
        bytes
    };
    #[cfg(feature = "daemon")]
    let parsing = std::time::Instant::now();
    let decoded = serde_json::from_slice(text)
        .map_err(|e| Error::unavailable(format!("{method} {path}: undecodable response: {e}")));
    #[cfg(feature = "daemon")]
    if text.len() > INLINE_VIEW_BYTES {
        crate::probe::VIEW_PARSE.since(parsing);
        crate::probe::VIEW_WIRE_BYTES.add(text.len() as u64);
    }
    decoded
}

/// Decodes `{"error": {...}}`; anything else is mapped from the HTTP status.
/// Displayed as `code: message (request req_...)`; the declaration `path` is kept. A message
/// that already names a request keeps that one: the daemon passed on what another one answered
/// (a refused `nca join`), and the ID that finds it in a log is the one of the daemon that
/// refused.
pub fn decode_error(status: u16, body: &[u8]) -> Error {
    if let Ok(b) = serde_json::from_slice::<ErrorBody>(body) {
        let mut msg = b.error.message;
        if !b.error.request_id.is_empty() && !msg.contains("(request req_") {
            msg = format!("{msg} (request {})", b.error.request_id);
        }
        let mut e = Error::new(b.error.code, msg);
        e.path = b.error.path;
        return e;
    }
    let code = match status {
        400 | 422 => ErrorCode::Invalid,
        401 => ErrorCode::Unauthenticated,
        403 => ErrorCode::Forbidden,
        404 | 405 => ErrorCode::NotFound,
        409 | 412 => ErrorCode::Conflict,
        410 => ErrorCode::Gone,
        504 => ErrorCode::UnknownOutcome,
        _ => ErrorCode::Unavailable,
    };
    let text = String::from_utf8_lossy(&body[..body.len().min(512)]);
    Error::new(code, format!("HTTP {status}: {}", text.trim()))
}

/// Splits a byte stream into newline-delimited JSON values. A line longer than [`MAX_LINE`]
/// ends the stream with `invalid`.
pub fn ndjson(stream: LogStream) -> impl futures_util::Stream<Item = Result<serde_json::Value>> {
    struct St {
        inner: LogStream,
        buf: Vec<u8>,
        done: bool,
    }
    futures_util::stream::unfold(
        St {
            inner: stream,
            buf: Vec::new(),
            done: false,
        },
        |mut st| async move {
            use futures_util::StreamExt;
            loop {
                if let Some(pos) = st.buf.iter().position(|b| *b == b'\n') {
                    let line: Vec<u8> = st.buf.drain(..=pos).collect();
                    let trimmed = line.trim_ascii();
                    if trimmed.is_empty() {
                        continue;
                    }
                    let v = serde_json::from_slice(trimmed).map_err(Error::from);
                    return Some((v, st));
                }
                if st.done {
                    let rest = std::mem::take(&mut st.buf);
                    let trimmed = rest.trim_ascii();
                    if trimmed.is_empty() {
                        return None;
                    }
                    let v = serde_json::from_slice(trimmed).map_err(Error::from);
                    return Some((v, st));
                }
                if st.buf.len() > MAX_LINE {
                    st.buf.clear();
                    st.done = true;
                    return Some((Err(Error::invalid("stream line too long")), st));
                }
                match st.inner.next().await {
                    Some(Ok(chunk)) => st.buf.extend_from_slice(&chunk),
                    Some(Err(e)) => {
                        st.done = true;
                        st.buf.clear();
                        return Some((Err(e), st));
                    }
                    None => st.done = true,
                }
            }
        },
    )
}

/// Percent-encodes one path segment or query value (RFC 3986 unreserved pass through).
pub fn encode(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for b in s.bytes() {
        if b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.' | b'~') {
            out.push(b as char);
        } else {
            out.push_str(&format!("%{b:02X}"));
        }
    }
    out
}

/// `path` plus `?a&b`, or `path` when `q` is empty.
pub fn with_query(path: &str, q: &[String]) -> String {
    if q.is_empty() {
        path.to_string()
    } else {
        let sep = if path.contains('?') { '&' } else { '?' };
        format!("{path}{sep}{}", q.join("&"))
    }
}

/// TLS that trusts the operating system's roots.
pub fn native_tls() -> Result<Arc<rustls::ClientConfig>> {
    let mut roots = rustls::RootCertStore::empty();
    let found = rustls_native_certs::load_native_certs();
    roots.add_parsable_certificates(found.certs);
    let cfg = rustls::ClientConfig::builder_with_provider(provider())
        .with_safe_default_protocol_versions()
        .map_err(|e| Error::internal(format!("tls: {e}")))?
        .with_root_certificates(roots)
        .with_no_client_auth();
    Ok(Arc::new(cfg))
}

/// TLS 1.2+ that trusts only `certs` (DER): no fallback to other roots.
fn tls_trusting(certs: &[CertificateDer<'static>]) -> Result<Arc<rustls::ClientConfig>> {
    let mut roots = rustls::RootCertStore::empty();
    for cert in certs {
        roots
            .add(cert.clone())
            .map_err(|e| Error::invalid(format!("CA certificate: {e}")))?;
    }
    if roots.is_empty() {
        return Err(Error::invalid("CA certificate: none given"));
    }
    let cfg = rustls::ClientConfig::builder_with_provider(provider())
        .with_safe_default_protocol_versions()
        .map_err(|e| Error::internal(format!("tls: {e}")))?
        .with_root_certificates(roots)
        .with_no_client_auth();
    Ok(Arc::new(cfg))
}

// ───────────────────────────── endpoints ─────────────────────────────

/// The endpoint forms to `(host, port)`: `https://host`, `https://host:port`,
/// `host:port` and `host`, IPv6 literals in brackets. A bare host or IP means port 7400; an
/// `https://` URL without a port means 443. `http://`, user information, a query, a fragment
/// and any path other than `/` are refused. The host comes back lowercase, IPv6 unbracketed.
pub fn split_endpoint(endpoint: &str) -> Result<(String, u16)> {
    let bad = |why: &str| Error::invalid(format!("bad endpoint {endpoint:?}: {why}"));
    let s = endpoint.trim();
    if s.is_empty() {
        return Err(Error::invalid("empty endpoint"));
    }
    let lower = s.to_ascii_lowercase();
    if lower.starts_with("http://") {
        return Err(Error::invalid(
            "the admin API is HTTPS only: use https://host[:port] or host[:port]",
        ));
    }
    let url = lower.starts_with("https://");
    let rest = if url { &s["https://".len()..] } else { s };
    if !url && rest.contains("://") {
        return Err(bad("only https:// URLs are accepted"));
    }
    if rest.contains('?') {
        return Err(bad("a query is not allowed"));
    }
    if rest.contains('#') {
        return Err(bad("a fragment is not allowed"));
    }
    let (authority, path) = match rest.find('/') {
        Some(i) => (&rest[..i], &rest[i..]),
        None => (rest, ""),
    };
    if !path.is_empty() && path != "/" {
        return Err(bad("a path is not allowed"));
    }
    if authority.contains('@') {
        return Err(bad("user information is not allowed"));
    }
    if authority.is_empty() {
        return Err(bad("no host"));
    }
    let default_port = if url { 443 } else { DEFAULT_PORT };
    if let Some(inner) = authority.strip_prefix('[') {
        let (ip, after) = inner.split_once(']').ok_or_else(|| bad("unclosed '['"))?;
        let ip: std::net::Ipv6Addr = ip.parse().map_err(|_| bad("not an IPv6 address"))?;
        let port = match after {
            "" => default_port,
            p => p
                .strip_prefix(':')
                .and_then(parse_port)
                .ok_or_else(|| bad("bad port"))?,
        };
        return Ok((ip.to_string(), port));
    }
    if authority.parse::<std::net::Ipv6Addr>().is_ok() {
        return Err(bad("write an IPv6 address in brackets"));
    }
    let (host, port) = match authority.rsplit_once(':') {
        Some((h, p)) => (h, parse_port(p).ok_or_else(|| bad("bad port"))?),
        None => (authority, default_port),
    };
    let host_ok = !host.is_empty()
        && host
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'-' | b'_'));
    if !host_ok {
        return Err(bad("bad host"));
    }
    Ok((host.to_ascii_lowercase(), port))
}

fn parse_port(p: &str) -> Option<u16> {
    p.parse::<u16>().ok().filter(|p| *p != 0)
}

/// The normalized origin `https://host:port` a context stores.
pub fn normalize_endpoint(endpoint: &str) -> Result<String> {
    let (host, port) = split_endpoint(endpoint)?;
    Ok(if host.contains(':') {
        format!("https://[{host}]:{port}")
    } else {
        format!("https://{host}:{port}")
    })
}

// ───────────────────────────── API key ─────────────────────────────

/// The prefix of every API key.
pub const API_KEY_PREFIX: &str = "nca_v1";

/// A parsed `nca_v1.<base64url(metadata)>.<base64url(secret)>` key: the CLI's own reader of
/// the key layout. The secret is never shown: `Debug` and [`ApiKey::redacted`]
/// print at most `nca_v1.<metadata>.***`, and parse errors never quote the key.
#[derive(Clone)]
pub struct ApiKey {
    /// The whole key, sent as the bearer.
    pub raw: String,
    pub cluster_id: String,
    pub token_id: String,
    ca: Vec<CertificateDer<'static>>,
}

impl std::fmt::Debug for ApiKey {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("ApiKey")
            .field("key", &self.redacted())
            .field("cluster_id", &self.cluster_id)
            .field("token_id", &self.token_id)
            .finish()
    }
}

impl ApiKey {
    /// Three `.`-separated parts with the prefix `nca_v1`; base64url with or without padding;
    /// metadata `{"version": 1, "cluster_id", "token_id", "ca_certificate"}` (PEM, or standard
    /// base64 of DER); a non-empty secret.
    pub fn parse(s: &str) -> Result<ApiKey> {
        let bad = |why: &str| Error::invalid(format!("malformed API key: {why}"));
        let raw = s.trim();
        let mut parts = raw.split('.');
        let (Some(prefix), Some(meta), Some(secret), None) =
            (parts.next(), parts.next(), parts.next(), parts.next())
        else {
            return Err(bad("expected nca_v1.<metadata>.<secret>"));
        };
        if prefix != API_KEY_PREFIX {
            return Err(bad("it does not start with nca_v1."));
        }
        let meta = b64url(meta).ok_or_else(|| bad("the metadata is not base64url"))?;
        if b64url(secret).is_none_or(|s| s.is_empty()) {
            return Err(bad("the secret is not base64url"));
        }
        #[derive(serde::Deserialize)]
        struct Meta {
            version: u64,
            cluster_id: String,
            token_id: String,
            ca_certificate: String,
        }
        let m: Meta = serde_json::from_slice(&meta)
            .map_err(|_| bad("the metadata is not the expected JSON object"))?;
        if m.version != 1 {
            return Err(bad(&format!(
                "metadata version {} is not supported by this nca",
                m.version
            )));
        }
        let ca = decode_ca(&m.ca_certificate)
            .ok_or_else(|| bad("the CA certificate in the metadata does not decode"))?;
        Ok(ApiKey {
            raw: raw.to_string(),
            cluster_id: m.cluster_id,
            token_id: m.token_id,
            ca,
        })
    }

    /// `nca_v1.<metadata>.***`.
    pub fn redacted(&self) -> String {
        match self.raw.rsplit_once('.') {
            Some((head, _)) => format!("{head}.***"),
            None => "***".into(),
        }
    }

    /// Client TLS trusting only this key's CA.
    pub fn tls(&self) -> Result<Arc<rustls::ClientConfig>> {
        tls_trusting(&self.ca)
    }
}

/// base64url, padding optional.
fn b64url(s: &str) -> Option<Vec<u8>> {
    use base64::Engine;
    base64::engine::general_purpose::URL_SAFE_NO_PAD
        .decode(s.trim_end_matches('='))
        .ok()
}

/// PEM (one or more certificates), or standard base64 of one DER certificate.
fn decode_ca(s: &str) -> Option<Vec<CertificateDer<'static>>> {
    use base64::Engine;
    use rustls::pki_types::pem::PemObject;
    let t = s.trim();
    let certs: Vec<CertificateDer<'static>> = if t.starts_with("-----BEGIN") {
        CertificateDer::pem_slice_iter(t.as_bytes())
            .collect::<std::result::Result<Vec<_>, _>>()
            .ok()?
    } else {
        let compact: String = t.chars().filter(|c| !c.is_whitespace()).collect();
        let der = base64::engine::general_purpose::STANDARD_NO_PAD
            .decode(compact.trim_end_matches('='))
            .ok()?;
        vec![CertificateDer::from(der)]
    };
    (!certs.is_empty()).then_some(certs)
}

// ───────────────────────────── contexts ─────────────────────────────

/// `~/.config/nca/contexts.json`: `{"current", "contexts": {name: {"endpoint", "api_key"}}}`.
#[derive(Clone, Debug, Default, serde::Serialize, serde::Deserialize)]
pub struct Contexts {
    #[serde(default)]
    pub current: Option<String>,
    #[serde(default)]
    pub contexts: std::collections::BTreeMap<String, Context>,
}

/// One remote cluster and its API key.
#[derive(Clone, serde::Serialize, serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Context {
    pub endpoint: String,
    pub api_key: String,
}

impl Context {
    pub fn new(endpoint: String, api_key: String) -> Context {
        Context { endpoint, api_key }
    }
}

impl std::fmt::Debug for Context {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("Context")
            .field("endpoint", &self.endpoint)
            .field("api_key", &"<redacted>")
            .finish()
    }
}

impl Contexts {
    /// `nca/contexts.json` below `$XDG_CONFIG_HOME`, else `%LOCALAPPDATA%`
    /// on Windows or `$HOME/.config` elsewhere.
    pub fn path() -> Result<PathBuf> {
        if let Some(x) = std::env::var_os("XDG_CONFIG_HOME").filter(|v| !v.is_empty()) {
            return Ok(PathBuf::from(x).join("nca").join("contexts.json"));
        }
        #[cfg(windows)]
        if let Some(dir) = std::env::var_os("LOCALAPPDATA").filter(|v| !v.is_empty()) {
            return Ok(PathBuf::from(dir).join("nca").join("contexts.json"));
        }
        let home = std::env::var_os("HOME")
            .filter(|v| !v.is_empty())
            .ok_or_else(|| Error::invalid("HOME is not set; cannot find contexts.json"))?;
        Ok(PathBuf::from(home)
            .join(".config")
            .join("nca")
            .join("contexts.json"))
    }

    /// Missing file: no contexts.
    pub fn load() -> Result<Contexts> {
        let path = Self::path()?;
        match std::fs::read(&path) {
            Ok(b) => serde_json::from_slice(&b)
                .map_err(|_| Error::invalid(format!("{}: invalid contexts file", path.display()))),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(Contexts::default()),
            Err(e) => Err(Error::internal(format!("{}: {e}", path.display()))),
        }
    }

    /// Replace atomically. Use 0600 on Unix and inherit the profile's ACL on Windows.
    pub fn save(&self) -> Result<()> {
        use std::io::Write;
        #[cfg(unix)]
        use std::os::unix::fs::OpenOptionsExt;
        let path = Self::path()?;
        let dir = path
            .parent()
            .ok_or_else(|| Error::internal("contexts path has no parent"))?;
        std::fs::create_dir_all(dir)?;
        let tmp = dir.join(format!(".contexts.{}.tmp", uuid::Uuid::new_v4()));
        let mut options = std::fs::OpenOptions::new();
        #[cfg(unix)]
        options.mode(0o600);
        let mut f = options.write(true).create_new(true).open(&tmp)?;
        let save = || -> Result<()> {
            f.write_all(&serde_json::to_vec_pretty(self)?)?;
            f.sync_all()?;
            drop(f);
            std::fs::rename(&tmp, &path)?;
            #[cfg(unix)]
            std::fs::File::open(dir)?.sync_all()?;
            Ok(())
        };
        if let Err(e) = save() {
            let _ = std::fs::remove_file(tmp);
            return Err(e);
        }
        Ok(())
    }
}
