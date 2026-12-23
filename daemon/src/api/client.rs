//! Owner: F (1.1.0: P11). Plan: CLI reference ("The first group ... talk to the local daemon
//! over the Unix socket; everything else uses the admin API, locally or through a context").
//!
//! The one HTTP client of the admin API (CLI, tests) and of the peer API (view sync, status,
//! Raft RPC and forwarding, join). `hyper` HTTP/1.1 over a Unix socket or over
//! `tokio-rustls`; errors decode [`crate::error::ErrorBody`] back into [`crate::Error`].
//!
//! (1.1.0, `docs/api/v2.md`) Every request names `X-NCA-API-Version: 2` (§2). A remote
//! context holds one endpoint and one `nca_v1` API key (§3); [`ApiKey`] is this client's own
//! parser of that key, and the TLS of a context trusts only the CA the key carries (§3.3).
//!
//! One connection per request for the CLI, contexts and joins. A daemon's own peer API
//! client (view polls, status reports) reuses the keep-alive connections of that daemon's
//! [`crate::raft::net::Pool`], a few per voter, so 200 members do not each pay a TLS
//! handshake per poll on the voters. Every call has a connect timeout and a response-head timeout; a write whose
//! outcome the client cannot know (sent, then no answer) is reported as `unknown_outcome`.

use crate::error::{ErrorBody, ErrorCode};
use crate::types::{LogStream, Page, ViewDelta};
use crate::{Error, Result};
use bytes::Bytes;
use http_body_util::{BodyExt, Full, Limited};
use hyper::body::Incoming;
use hyper_util::rt::TokioIo;
use rustls::pki_types::CertificateDer;
use std::net::SocketAddr;
use std::path::{Path, PathBuf};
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
const INLINE_VIEW_BYTES: usize = 64 * 1024;
static VIEW_DECODERS: tokio::sync::Semaphore = tokio::sync::Semaphore::const_new(2);

/// The local daemon's socket.
pub const LOCAL_SOCKET: &str = "/run/nca/nca.sock";
/// The default admin API port.
pub const DEFAULT_PORT: u16 = 7400;

#[derive(Clone, Debug)]
pub enum Endpoint {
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
    pub fn local(socket: PathBuf) -> Client {
        Client {
            endpoint: Endpoint::Unix(socket),
            token: None,
            tls: None,
            bind: None,
        }
    }

    /// A remote context (v2.md §17): TLS to `ctx.endpoint` trusting only the CA inside the
    /// context's `nca_v1` key, with that key as the bearer. A context written by nca 1.0.0
    /// (a `token`, no `api_key`) is refused with a message to add it again.
    pub async fn from_context(name: &str, ctx: &Context) -> Result<Client> {
        let raw = ctx.api_key.as_deref().ok_or_else(|| {
            Error::invalid(format!(
                "context {name:?} was written by nca 1.0.0 and holds no API key; add it again with \
                 `nca context add {name} --endpoint <url> --api-key-stdin`"
            ))
        })?;
        let key = ApiKey::parse(raw)
            .map_err(|e| Error::invalid(format!("context {name:?}: {}", e.message)))?;
        Client::with_key(&ctx.endpoint, &key).await
    }

    /// `endpoint` (any form of v2.md §1) over TLS trusting only `key`'s CA, `key` as bearer.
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
            let bytes = match self.pool() {
                Some((pool, addr)) => {
                    self.pooled(&pool, addr, method, path, body, headers, is_read)
                        .await?
                }
                None => {
                    let resp = self.send(method, path, body, headers).await?;
                    let status = resp.status();
                    let bytes = read_limited(resp.into_body(), MAX_BODY).await?;
                    if !status.is_success() {
                        return Err(decode_error(status.as_u16(), &bytes));
                    }
                    bytes
                }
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
    /// event stream starts after, v2.md §13.1).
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

    /// One page of a list: `GET path?limit=&page_token=`.
    pub async fn page<T: serde::de::DeserializeOwned>(
        &self,
        path: &str,
        limit: Option<u32>,
        page_token: Option<&str>,
    ) -> Result<Page<T>> {
        let mut q = Vec::new();
        if let Some(l) = limit {
            q.push(format!("limit={l}"));
        }
        if let Some(t) = page_token {
            q.push(format!("page_token={}", encode(t)));
        }
        let full = with_query(path, &q);
        self.request("GET", &full, None, &[]).await
    }

    /// Every item of a list, following `next_page_token` until it is absent.
    pub async fn list_all<T: serde::de::DeserializeOwned>(&self, path: &str) -> Result<Vec<T>> {
        let mut out = Vec::new();
        let mut token: Option<String> = None;
        loop {
            let page: Page<T> = self.page(path, None, token.as_deref()).await?;
            out.extend(page.items);
            match page.next_page_token {
                Some(next) if !next.is_empty() => {
                    if token.as_deref() == Some(next.as_str()) {
                        return Err(Error::unavailable(format!(
                            "GET {path}: the server repeated a page token"
                        )));
                    }
                    token = Some(next);
                }
                _ => return Ok(out),
            }
        }
    }

    /// The keep-alive pool of the daemon this client speaks for, when it is a peer API client
    /// of a running daemon (its TLS config is that daemon's machine certificate config).
    /// The CLI, contexts, joins and tests use one connection per request as before.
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

    async fn send(
        &self,
        method: &str,
        path: &str,
        body: Option<&serde_json::Value>,
        headers: &[(&str, &str)],
    ) -> Result<hyper::Response<Incoming>> {
        let m = hyper::Method::from_bytes(method.as_bytes())
            .map_err(|_| Error::invalid(format!("bad method {method:?}")))?;
        let host = match &self.endpoint {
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
            // (1.1.0) Peer calls and `/v2/join` check it (v2.md §16).
            .header(crate::v2::DAEMON_VERSION_HEADER, crate::VERSION)
            // (1.1.0) The admin API version this client speaks (v2.md §2).
            .header(crate::v2::API_VERSION_HEADER, crate::v2::API_VERSION_STR);
        if let Some(t) = &self.token {
            b = b.header(hyper::header::AUTHORIZATION, format!("Bearer {t}"));
        }
        for (k, v) in headers {
            b = b.header(*k, *v);
        }
        let payload = match body {
            Some(v) => {
                b = b.header(hyper::header::CONTENT_TYPE, "application/json");
                Bytes::from(serde_json::to_vec(v)?)
            }
            None => Bytes::new(),
        };
        let req = b
            .body(Full::new(payload))
            .map_err(|e| Error::invalid(format!("bad request {method} {path}: {e}")))?;
        let is_read = req.method() == hyper::Method::GET || req.method() == hyper::Method::HEAD;

        match &self.endpoint {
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
                exchange(io, req, is_read).await
            }
        }
    }
}

const UNREACHABLE_LOCAL: &str = "cannot reach the local daemon at ";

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
    req: hyper::Request<Full<Bytes>>,
    is_read: bool,
) -> Result<hyper::Response<Incoming>>
where
    S: AsyncRead + AsyncWrite + Unpin + Send + 'static,
{
    let (mut sender, conn) = hyper::client::conn::http1::handshake(TokioIo::new(io))
        .await
        .map_err(|e| Error::unavailable(format!("http handshake: {e}")))?;
    tokio::spawn(async move {
        if let Err(e) = conn.await {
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
    let parsing = std::time::Instant::now();
    let decoded = serde_json::from_slice(text)
        .map_err(|e| Error::unavailable(format!("{method} {path}: undecodable response: {e}")));
    if text.len() > INLINE_VIEW_BYTES {
        crate::probe::VIEW_PARSE.since(parsing);
        crate::probe::VIEW_WIRE_BYTES.add(text.len() as u64);
    }
    decoded
}

/// Decodes `{"error": {...}}` (v2.md §5); anything else is mapped from the HTTP status.
/// Displayed as `code: message (request req_...)`; the declaration `path` is kept.
pub fn decode_error(status: u16, body: &[u8]) -> Error {
    if let Ok(b) = serde_json::from_slice::<ErrorBody>(body) {
        let mut msg = b.error.message;
        if !b.error.request_id.is_empty() {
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

fn provider() -> Arc<rustls::crypto::CryptoProvider> {
    Arc::new(rustls::crypto::ring::default_provider())
}

/// TLS that trusts only the PEM certificates given (the cluster CA).
pub fn pinned_tls(ca_pem: &[u8]) -> Result<Arc<rustls::ClientConfig>> {
    use rustls::pki_types::CertificateDer;
    use rustls::pki_types::pem::PemObject;
    let mut roots = rustls::RootCertStore::empty();
    for cert in CertificateDer::pem_slice_iter(ca_pem) {
        let cert = cert.map_err(|e| Error::invalid(format!("CA certificate: {e}")))?;
        roots
            .add(cert)
            .map_err(|e| Error::invalid(format!("CA certificate: {e}")))?;
    }
    if roots.is_empty() {
        return Err(Error::invalid("CA certificate: no certificate in PEM"));
    }
    let cfg = rustls::ClientConfig::builder_with_provider(provider())
        .with_safe_default_protocol_versions()
        .map_err(|e| Error::internal(format!("tls: {e}")))?
        .with_root_certificates(roots)
        .with_no_client_auth();
    Ok(Arc::new(cfg))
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

/// TLS 1.2+ that trusts only `certs` (DER): no fallback to other roots (v2.md §3.3).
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

// ───────────────────────────── endpoints (v2.md §1) ─────────────────────────────

/// The endpoint forms of v2.md §1 to `(host, port)`: `https://host`, `https://host:port`,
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

/// The normalized origin `https://host:port` a context stores (v2.md §1).
pub fn normalize_endpoint(endpoint: &str) -> Result<String> {
    let (host, port) = split_endpoint(endpoint)?;
    Ok(if host.contains(':') {
        format!("https://[{host}]:{port}")
    } else {
        format!("https://{host}:{port}")
    })
}

// ───────────────────────────── API key (v2.md §3) ─────────────────────────────

/// The prefix of every API key.
pub const API_KEY_PREFIX: &str = "nca_v1";

/// A parsed `nca_v1.<base64url(metadata)>.<base64url(secret)>` key: the CLI's own reader of
/// the key layout of v2.md §3.1. The secret is never shown: `Debug` and [`ApiKey::redacted`]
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

// ───────────────────────────── contexts (v2.md §17) ─────────────────────────────

/// `~/.config/nca/contexts.json`: `{"current", "contexts": {name: {"endpoint", "api_key"}}}`.
#[derive(Clone, Debug, Default, serde::Serialize, serde::Deserialize)]
pub struct Contexts {
    #[serde(default)]
    pub current: Option<String>,
    #[serde(default)]
    pub contexts: std::collections::BTreeMap<String, Context>,
}

/// One remote cluster: its endpoint (`https://host:port`) and one `nca_v1` key. Fields of a
/// context written by nca 1.0.0 (`token`, `ca_pem`, `endpoints`) are kept in `other`, so the
/// file round-trips, and such a context is refused when used.
#[derive(Clone, serde::Serialize, serde::Deserialize)]
pub struct Context {
    #[serde(default)]
    pub endpoint: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub api_key: Option<String>,
    #[serde(flatten)]
    pub other: serde_json::Map<String, serde_json::Value>,
}

impl Context {
    pub fn new(endpoint: String, api_key: String) -> Context {
        Context {
            endpoint,
            api_key: Some(api_key),
            other: serde_json::Map::new(),
        }
    }

    /// Written by nca 1.0.0: no API key.
    pub fn is_legacy(&self) -> bool {
        self.api_key.is_none()
    }
}

impl std::fmt::Debug for Context {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("Context")
            .field("endpoint", &self.endpoint)
            .field("api_key", &self.api_key.as_ref().map(|_| "<redacted>"))
            .field("legacy", &self.is_legacy())
            .finish()
    }
}

impl Contexts {
    /// `$XDG_CONFIG_HOME/nca/contexts.json`, else `$HOME/.config/nca/contexts.json`.
    pub fn path() -> Result<PathBuf> {
        if let Some(x) = std::env::var_os("XDG_CONFIG_HOME").filter(|v| !v.is_empty()) {
            return Ok(PathBuf::from(x).join("nca").join("contexts.json"));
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
                .map_err(|e| Error::invalid(format!("{}: {e}", path.display()))),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(Contexts::default()),
            Err(e) => Err(Error::internal(format!("{}: {e}", path.display()))),
        }
    }

    /// Writes the file `0600` (it holds API keys), atomically.
    pub fn save(&self) -> Result<()> {
        use std::io::Write;
        use std::os::unix::fs::OpenOptionsExt;
        let path = Self::path()?;
        let dir = path
            .parent()
            .ok_or_else(|| Error::internal("contexts path has no parent"))?;
        std::fs::create_dir_all(dir)?;
        let tmp = dir.join(".contexts.json.tmp");
        let _ = std::fs::remove_file(&tmp);
        let mut f = std::fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&tmp)?;
        f.write_all(&serde_json::to_vec_pretty(self)?)?;
        f.sync_all()?;
        drop(f);
        std::fs::rename(&tmp, &path)?;
        Ok(())
    }
}
