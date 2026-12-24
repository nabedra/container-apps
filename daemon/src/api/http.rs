//! Owner: F. Shared HTTP plumbing of the admin and peer APIs: the error shape with its
//! request id, request parsing helpers (body limits, pagination, `If-Match`,
//! `Idempotency-Key`), the listeners, and the small outbound HTTP/1.1 client used to forward
//! to voters, to reach the machine hosting an instance, and to deliver webhooks.

use crate::error::Error;
use crate::types::*;
use axum::body::{Body, Bytes};
use axum::extract::FromRequestParts;
use axum::http::{HeaderMap, HeaderValue, Method, Request, Response, StatusCode, header};
use axum::middleware::Next;
use axum::response::IntoResponse;
use http_body_util::{BodyExt, Full, Limited};
use std::collections::HashMap;
use std::net::SocketAddr;
use std::sync::Arc;
use std::time::Duration;
use tokio::io::{AsyncRead, AsyncWrite};
use tokio::sync::mpsc;

/// Admin request bodies (blueprints included).
pub const ADMIN_BODY_LIMIT: usize = 4 << 20;
/// Raft RPC bodies (snapshots travel here).
pub const RAFT_BODY_LIMIT: usize = 256 << 20;
/// Bodies read back from a peer or a webhook receiver.
pub const RESPONSE_LIMIT: usize = 16 << 20;
const HANDSHAKE_TIMEOUT: Duration = Duration::from_secs(10);
const MAX_PENDING_HANDSHAKES: usize = 1024;
pub const CONNECT_TIMEOUT: Duration = Duration::from_secs(5);
/// The queues mirror the separate SQLite read connections. Membership lookups must
/// make progress when member views fill their queue. Both queues bound the number of
/// synchronous operations sent to the blocking pool.
pub(crate) static PEER_MEMBERSHIP_READS: tokio::sync::Semaphore =
    tokio::sync::Semaphore::const_new(1);
pub(crate) static PEER_VIEW_READS: tokio::sync::Semaphore = tokio::sync::Semaphore::const_new(4);

/// Run a synchronous state read off the runtime workers that also handle Raft heartbeats.
pub(crate) async fn blocking_read<T: Send + 'static>(
    permits: &'static tokio::sync::Semaphore,
    f: impl FnOnce() -> crate::Result<T> + Send + 'static,
) -> crate::Result<T> {
    let waited = std::time::Instant::now();
    let permit = permits
        .acquire()
        .await
        .map_err(|_| Error::internal("state read permits closed"))?;
    crate::probe::READ_PERMIT.since(waited);
    // The permit goes with the read: a caller that gives up does not free it early.
    crate::probe::blocking(move || {
        let _permit = permit;
        f()
    })
    .await
    .map_err(|e| Error::internal(format!("state read task: {e}")))?
}

// ───────────────────────────── errors ─────────────────────────────

/// A handler error; rendered with the request id by [`request_id`].
#[derive(Debug)]
pub struct ApiError(pub Error);

impl From<Error> for ApiError {
    fn from(e: Error) -> Self {
        ApiError(e)
    }
}

impl From<serde_json::Error> for ApiError {
    fn from(e: serde_json::Error) -> Self {
        ApiError(Error::invalid(format!("json: {e}")))
    }
}

impl IntoResponse for ApiError {
    fn into_response(self) -> Response<Body> {
        let status = StatusCode::from_u16(self.0.code.http_status())
            .unwrap_or(StatusCode::SERVICE_UNAVAILABLE);
        let mut r = Response::new(Body::empty());
        *r.status_mut() = status;
        r.extensions_mut().insert(self.0);
        r
    }
}

pub type ApiResult<T = Response<Body>> = std::result::Result<T, ApiError>;

/// The id of one admin or peer request, echoed in errors and `X-Request-Id`.
#[derive(Clone, Debug)]
pub struct RequestId(pub String);

/// Marks a response relayed from another daemon: it already carries its own error body.
#[derive(Clone, Copy, Debug)]
pub struct Relayed;

/// The header that carries a request id: on every response, and on a request one daemon
/// relays to another (`relay::forward_to`).
pub(crate) const REQUEST_ID_HEADER: &str = "x-request-id";

/// `req_<32 lowercase hex>` (v2.md §1).
fn well_formed_request_id(id: &str) -> bool {
    id.len() == 36
        && id.starts_with("req_")
        && id.as_bytes()[4..]
            .iter()
            .all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
}

/// A pod's log read for another daemon's request: `/peer/v1/instances/{app}/{pod}/{n}/logs`
/// or `/peer/v1/jobs/{app}/{pod}/{n}/logs`.
fn is_peer_log_path(path: &str) -> bool {
    let Some(rest) = path
        .strip_prefix("/peer/v1/instances/")
        .or_else(|| path.strip_prefix("/peer/v1/jobs/"))
    else {
        return false;
    };
    let parts: Vec<&str> = rest.split('/').collect();
    parts.len() == 4 && parts[3] == "logs" && parts[..3].iter().all(|p| !p.is_empty())
}

/// The id a relaying daemon already gave this request: one request has one id end to end
/// (v2.md §1, §5). Kept only from a machine whose certificate was verified: an admin request
/// relayed over `/peer/v1/admin` by a control-plane identity, and a pod's log read for an
/// admin request (instance and job logs, [`is_peer_log_path`]) by a control-plane or machine
/// identity; always well formed. A client never chooses its request id.
fn relayed_request_id(req: &Request<Body>) -> Option<String> {
    let path = req.uri().path();
    let admin = path.starts_with("/peer/v1/admin/");
    if !admin && !is_peer_log_path(path) {
        return None;
    }
    let peer = req
        .extensions()
        .get::<axum::extract::ConnectInfo<ConnInfo>>()
        .and_then(|c| c.0.peer.as_ref());
    let trusted = match peer {
        Some((_, control, _)) => !admin || *control,
        None => false,
    };
    if !trusted {
        return None;
    }
    let id = req.headers().get(REQUEST_ID_HEADER)?.to_str().ok()?;
    well_formed_request_id(id).then(|| id.to_string())
}

/// Outermost middleware: assigns the request id (or keeps the one a relaying controller
/// assigned, [`relayed_request_id`]) and renders every error, including axum's own
/// rejections (bad path, wrong method, body too large), as
/// `{"error": {"code", "message", "request_id"}}`.
pub async fn request_id(mut req: Request<Body>, next: Next) -> Response<Body> {
    let id = relayed_request_id(&req)
        .unwrap_or_else(|| format!("req_{}", uuid::Uuid::new_v4().simple()));
    req.extensions_mut().insert(RequestId(id.clone()));
    let method = req.method().clone();
    let path = req.uri().path().to_string();
    let mut resp = next.run(req).await;
    let relayed = resp.extensions().get::<Relayed>().is_some();
    let err = match resp.extensions_mut().remove::<Error>() {
        Some(e) => Some(e),
        None if !relayed
            && (resp.status().is_client_error() || resp.status().is_server_error()) =>
        {
            let status = resp.status();
            let body = std::mem::replace(resp.body_mut(), Body::empty());
            let text = axum::body::to_bytes(body, 4096).await.unwrap_or_default();
            let text = String::from_utf8_lossy(&text).trim().to_string();
            Some(from_status(status, text))
        }
        None => None,
    };
    if let Some(e) = err {
        tracing::debug!(%method, %path, code = e.code.as_str(), request_id = %id, "request failed");
        let status = resp.status();
        let body = serde_json::to_vec(&e.body(&id)).unwrap_or_default();
        let mut r = Response::new(Body::from(body));
        *r.status_mut() = status;
        r.headers_mut().insert(
            header::CONTENT_TYPE,
            HeaderValue::from_static("application/json"),
        );
        // (1.1.0) Keep the `X-NCA-*` headers inner layers set (API version, cluster id).
        for (name, value) in resp.headers() {
            if name.as_str().starts_with("x-nca-") {
                r.headers_mut().insert(name.clone(), value.clone());
            }
        }
        resp = r;
    }
    // A relayed answer carries the id this daemon sent with it, so the header and the body
    // of a relayed error agree.
    if let Ok(v) = HeaderValue::from_str(&id) {
        resp.headers_mut().insert(REQUEST_ID_HEADER, v);
    }
    resp
}

fn from_status(status: StatusCode, text: String) -> Error {
    let msg = if text.is_empty() {
        status.canonical_reason().unwrap_or("error").to_string()
    } else {
        text
    };
    match status.as_u16() {
        401 => Error::unauthenticated(msg),
        403 => Error::forbidden(msg),
        404 => Error::not_found(msg),
        405 => Error::invalid(format!("method not allowed: {msg}")),
        409 => Error::conflict(msg),
        410 => Error::gone(msg),
        413 => Error::invalid(format!("request body too large: {msg}")),
        504 => Error::unknown_outcome(msg),
        400..=499 => Error::invalid(msg),
        _ => Error::unavailable(msg),
    }
}

pub async fn fallback() -> ApiError {
    ApiError(Error::not_found("no such route"))
}

// ───────────────────────────── request helpers ─────────────────────────────

pub fn json_response<T: serde::Serialize>(status: StatusCode, body: &T) -> Response<Body> {
    match serde_json::to_vec(body) {
        Ok(b) => {
            let mut r = Response::new(Body::from(b));
            *r.status_mut() = status;
            r.headers_mut().insert(
                header::CONTENT_TYPE,
                HeaderValue::from_static("application/json"),
            );
            r
        }
        Err(e) => ApiError(Error::internal(format!("encode: {e}"))).into_response(),
    }
}

pub fn ok<T: serde::Serialize>(body: &T) -> ApiResult {
    Ok(json_response(StatusCode::OK, body))
}

/// Parses a JSON body; an empty or malformed body is `invalid`, naming the field path where
/// the body fails inside an object (a number out of range, a wrong type).
pub fn parse_body<T: serde::de::DeserializeOwned>(body: &[u8]) -> crate::Result<T> {
    if body.iter().all(|b| b.is_ascii_whitespace()) {
        return Err(Error::invalid("a JSON body is required"));
    }
    let mut de = serde_json::Deserializer::from_slice(body);
    let value = serde_path_to_error::deserialize(&mut de).map_err(|e| {
        let path = e.path().to_string();
        let inner = e.into_inner();
        if path == "." || path.is_empty() {
            Error::invalid(format!("json: {inner}"))
        } else {
            Error::invalid(format!("json: {path}: {inner}"))
        }
    })?;
    de.end().map_err(|e| Error::invalid(format!("json: {e}")))?;
    Ok(value)
}

/// Query string as a map (`axum::extract::Query` with our error shape). A repeated name keeps
/// its last value; [`query_pairs`] keeps every one.
pub fn query_map(query: Option<&str>) -> HashMap<String, String> {
    query_pairs(query).into_iter().collect()
}

/// Every `name=value` pair of a query string, decoded, in request order (v2.md §1: `label`
/// may be repeated, `label=a=b&label=c=d`).
pub fn query_pairs(query: Option<&str>) -> Vec<(String, String)> {
    let mut out = Vec::new();
    for pair in query.unwrap_or("").split('&') {
        if pair.is_empty() {
            continue;
        }
        let (k, v) = pair.split_once('=').unwrap_or((pair, ""));
        out.push((percent_decode(k), percent_decode(v)));
    }
    out
}

fn percent_decode(s: &str) -> String {
    let b = s.as_bytes();
    let mut out = Vec::with_capacity(b.len());
    let mut i = 0;
    while i < b.len() {
        match b[i] {
            b'+' => out.push(b' '),
            b'%' if i + 2 < b.len() => {
                let hex = b
                    .get(i + 1..i + 3)
                    .and_then(|h| std::str::from_utf8(h).ok());
                match hex.and_then(|h| u8::from_str_radix(h, 16).ok()) {
                    Some(v) => {
                        out.push(v);
                        i += 3;
                        continue;
                    }
                    None => out.push(b'%'),
                }
            }
            c => out.push(c),
        }
        i += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}

pub fn flag(q: &HashMap<String, String>, name: &str) -> bool {
    matches!(
        q.get(name).map(String::as_str),
        Some("1") | Some("true") | Some("yes") | Some("")
    )
}

/// `limit` and `page_token`, clamped to the configured maximum.
pub fn page_request(
    cfg: &crate::NodeConfig,
    q: &HashMap<String, String>,
) -> crate::Result<PageRequest> {
    let limit = match q.get("limit") {
        Some(s) if !s.is_empty() && s.bytes().all(|byte| byte.is_ascii_digit()) => {
            let limit = s.parse::<u32>().unwrap_or(u32::MAX);
            if limit == 0 {
                return Err(Error::invalid("limit must be a positive integer"));
            }
            limit
        }
        Some(_) => return Err(Error::invalid("limit must be a positive integer")),
        None => cfg.page_limit_default,
    };
    let limit = limit.clamp(1, cfg.page_limit_max.clamp(1, 1000));
    let page_token = q.get("page_token").cloned();
    if let Some(t) = &page_token {
        if t.is_empty() {
            return Err(Error::invalid("page_token must not be empty"));
        }
        if t.len() > 1024 {
            return Err(Error::invalid("page_token too long"));
        }
    }
    Ok(PageRequest {
        limit: Some(limit),
        page_token,
    })
}

/// `If-Match: <n>` (quotes and `W/` tolerated).
pub fn if_match(headers: &HeaderMap) -> crate::Result<Option<u64>> {
    let Some(v) = headers.get(header::IF_MATCH) else {
        return Ok(None);
    };
    let s = v
        .to_str()
        .map_err(|_| Error::invalid("If-Match is not text"))?
        .trim()
        .trim_start_matches("W/")
        .trim_matches('"');
    s.parse::<u64>()
        .map(Some)
        .map_err(|_| Error::invalid("If-Match must be a revision number"))
}

pub fn bearer(headers: &HeaderMap) -> crate::Result<Option<String>> {
    let Some(v) = headers.get(header::AUTHORIZATION) else {
        return Ok(None);
    };
    let s = v
        .to_str()
        .map_err(|_| Error::unauthenticated("malformed Authorization header"))?;
    let token = s
        .strip_prefix("Bearer ")
        .or_else(|| s.strip_prefix("bearer "))
        .ok_or_else(|| Error::unauthenticated("Authorization must be a Bearer token"))?
        .trim();
    // (1.1.0) An `nca_v1` key carries the cluster CA certificate in its metadata (v2.md §3.1).
    if token.is_empty() || token.len() > 16 * 1024 {
        return Err(Error::unauthenticated("malformed bearer token"));
    }
    Ok(Some(token.to_string()))
}

/// `Idempotency-Key` as replicated in the entry: key, the caller's token id, and SHA-256 of
/// method, path and body.
pub fn idempotency_key(
    headers: &HeaderMap,
    token: &TokenId,
    method: &Method,
    path: &str,
    body: &[u8],
) -> crate::Result<Option<IdempotencyKey>> {
    let Some(v) = headers.get("idempotency-key") else {
        return Ok(None);
    };
    let key = v
        .to_str()
        .map_err(|_| Error::invalid("Idempotency-Key is not text"))?
        .trim();
    if key.is_empty() || key.len() > 256 || key.chars().any(|c| c.is_control()) {
        return Err(Error::invalid(
            "Idempotency-Key must be 1 to 256 printable characters",
        ));
    }
    let mut ctx = aws_lc_rs::digest::Context::new(&aws_lc_rs::digest::SHA256);
    ctx.update(method.as_str().as_bytes());
    ctx.update(b"\n");
    ctx.update(path.as_bytes());
    ctx.update(b"\n");
    ctx.update(body);
    Ok(Some(IdempotencyKey {
        key: key.to_string(),
        token: token.clone(),
        request_hash: ctx.finish().as_ref().to_vec(),
    }))
}

/// Body of a request, read with a limit.
pub async fn read_body(body: Body, limit: usize) -> crate::Result<Bytes> {
    match Limited::new(body, limit).collect().await {
        Ok(c) => Ok(c.to_bytes()),
        Err(e) => Err(Error::invalid(format!(
            "request body unreadable or too large: {e}"
        ))),
    }
}

/// Waits until the shutdown flag is set (or its sender is gone).
pub async fn wait_shutdown(mut rx: tokio::sync::watch::Receiver<bool>) {
    loop {
        if *rx.borrow() {
            return;
        }
        if rx.changed().await.is_err() {
            return;
        }
    }
}

// ───────────────────────────── listeners ─────────────────────────────

/// What the API knows about the connection a request arrived on.
#[derive(Clone, Debug)]
pub struct ConnInfo {
    /// `None` on the Unix socket.
    pub remote: Option<SocketAddr>,
    /// Machine ID, control-plane authority, and public-key fingerprint from the verified leaf.
    pub peer: Option<(MachineId, bool, String)>,
}

impl ConnInfo {
    pub fn is_local_socket(&self) -> bool {
        self.remote.is_none()
    }
}

impl<'a> axum::extract::connect_info::Connected<axum::serve::IncomingStream<'a, UnixSocketListener>>
    for ConnInfo
{
    fn connect_info(stream: axum::serve::IncomingStream<'a, UnixSocketListener>) -> Self {
        stream.remote_addr().clone()
    }
}

impl<'a> axum::extract::connect_info::Connected<axum::serve::IncomingStream<'a, TlsListener>>
    for ConnInfo
{
    fn connect_info(stream: axum::serve::IncomingStream<'a, TlsListener>) -> Self {
        stream.remote_addr().clone()
    }
}

/// `/run/nca/nca.sock`, mode `0600`.
pub struct UnixSocketListener {
    inner: tokio::net::UnixListener,
}

impl UnixSocketListener {
    /// The file is created at mode `0600` whatever the umask, with no other mode before: the
    /// mode is set on the socket before `bind`, and Linux creates the file with the socket's
    /// mode minus the umask. A directory that does not exist is created at `0700`; the mode of
    /// one that exists (systemd's `RuntimeDirectory`) is left alone.
    pub fn bind(path: &std::path::Path) -> crate::Result<UnixSocketListener> {
        use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
        use std::os::unix::ffi::OsStrExt;
        use std::os::unix::fs::{DirBuilderExt, PermissionsExt};
        if let Some(dir) = path.parent() {
            std::fs::DirBuilder::new()
                .recursive(true)
                .mode(0o700)
                .create(dir)?;
        }
        match std::fs::remove_file(path) {
            Ok(()) => {}
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
            Err(e) => return Err(e.into()),
        }
        // SAFETY: a zeroed `sockaddr_un` is valid (an empty path).
        let mut addr: libc::sockaddr_un = unsafe { std::mem::zeroed() };
        addr.sun_family = libc::AF_UNIX as libc::sa_family_t;
        let bytes = path.as_os_str().as_bytes();
        if bytes.is_empty() || bytes.len() >= addr.sun_path.len() || bytes.contains(&0) {
            return Err(Error::invalid(format!(
                "socket path {} is empty or too long",
                path.display()
            )));
        }
        for (to, from) in addr.sun_path.iter_mut().zip(bytes) {
            *to = *from as libc::c_char;
        }
        let len = std::mem::offset_of!(libc::sockaddr_un, sun_path) + bytes.len() + 1;
        let os = |r: libc::c_int| {
            if r < 0 {
                Err(std::io::Error::last_os_error())
            } else {
                Ok(r)
            }
        };
        // SAFETY: system calls on a descriptor this function owns, with a valid address.
        let fd = unsafe {
            let flags = libc::SOCK_STREAM | libc::SOCK_CLOEXEC | libc::SOCK_NONBLOCK;
            let fd = OwnedFd::from_raw_fd(os(libc::socket(libc::AF_UNIX, flags, 0))?);
            os(libc::fchmod(fd.as_raw_fd(), 0o600))?;
            os(libc::bind(
                fd.as_raw_fd(),
                (&raw const addr).cast(),
                len as libc::socklen_t,
            ))?;
            // The standard library's and tokio's backlog: the system's maximum.
            os(libc::listen(fd.as_raw_fd(), -1))?;
            fd
        };
        let inner = tokio::net::UnixListener::from_std(std::os::unix::net::UnixListener::from(fd))?;
        // Only a umask that clears owner bits leaves the file below 0600.
        std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o600))?;
        Ok(UnixSocketListener { inner })
    }
}

impl axum::serve::Listener for UnixSocketListener {
    type Io = tokio::net::UnixStream;
    type Addr = ConnInfo;

    async fn accept(&mut self) -> (Self::Io, Self::Addr) {
        loop {
            match self.inner.accept().await {
                Ok((s, _)) => {
                    return (
                        s,
                        ConnInfo {
                            remote: None,
                            peer: None,
                        },
                    );
                }
                Err(e) => {
                    tracing::warn!(error = %e, "unix socket accept failed");
                    tokio::time::sleep(Duration::from_millis(100)).await;
                }
            }
        }
    }

    fn local_addr(&self) -> std::io::Result<Self::Addr> {
        Ok(ConnInfo {
            remote: None,
            peer: None,
        })
    }
}

/// TLS 7400/tcp. Handshakes run in their own tasks (bounded), so a slow client never holds
/// up the accept loop; the verified client certificate names the peer machine.
pub struct TlsListener {
    rx: mpsc::Receiver<(
        tokio_rustls::server::TlsStream<tokio::net::TcpStream>,
        ConnInfo,
    )>,
    local: SocketAddr,
}

impl TlsListener {
    pub async fn bind(
        addr: SocketAddr,
        tls: crate::auth::PeerTls,
        shutdown: tokio::sync::watch::Receiver<bool>,
    ) -> crate::Result<TlsListener> {
        let tcp = tokio::net::TcpListener::bind(addr).await?;
        let local = tcp.local_addr()?;
        let (tx, rx) = mpsc::channel(256);
        let tls = Arc::new(tls);
        let permits = Arc::new(tokio::sync::Semaphore::new(MAX_PENDING_HANDSHAKES));
        tokio::spawn(async move {
            let stop = wait_shutdown(shutdown);
            tokio::pin!(stop);
            loop {
                let accepted = tokio::select! {
                    _ = &mut stop => return,
                    a = tcp.accept() => a,
                };
                let (sock, remote) = match accepted {
                    Ok(x) => x,
                    Err(e) => {
                        tracing::warn!(error = %e, "tcp accept failed");
                        tokio::time::sleep(Duration::from_millis(100)).await;
                        continue;
                    }
                };
                let Ok(permit) = permits.clone().try_acquire_owned() else {
                    continue; // too many handshakes in flight: drop the connection
                };
                let _ = sock.set_nodelay(true);
                bound_silent_peer(
                    &sock,
                    KEEPALIVE_IDLE,
                    KEEPALIVE_INTERVAL,
                    SILENT_PEER_TIMEOUT,
                );
                let tls = tls.clone();
                let tx = tx.clone();
                tokio::spawn(async move {
                    let _permit = permit;
                    let accepted =
                        tokio::time::timeout(HANDSHAKE_TIMEOUT, handshake(&tls, sock, remote));
                    let Ok(Some(stream)) = accepted.await else {
                        return;
                    };
                    let connection = stream.get_ref().1;
                    let peer = connection
                        .peer_certificates()
                        .and_then(|c| c.first())
                        .and_then(|der| tls.peer_identity(der.as_ref()).ok());
                    if peer.is_some() && crate::auth::check_exchange(connection).is_err() {
                        return;
                    }
                    let info = ConnInfo {
                        remote: Some(remote),
                        peer,
                    };
                    let _ = tx.send((stream, info)).await;
                });
            }
        });
        Ok(TlsListener { rx, local })
    }
}

/// The caller's first message decides how the handshake goes on ([`PeerTls::server_for`]).
///
/// [`PeerTls::server_for`]: crate::auth::PeerTls::server_for
async fn handshake(
    tls: &crate::auth::PeerTls,
    sock: tokio::net::TcpStream,
    remote: SocketAddr,
) -> Option<tokio_rustls::server::TlsStream<tokio::net::TcpStream>> {
    let started = tokio_rustls::LazyConfigAcceptor::new(Default::default(), sock)
        .await
        .ok()?;
    let Some(config) = tls.server_for(&started.client_hello()).cloned() else {
        old_machine(remote);
        return None;
    };
    match started.into_stream(config).await {
        Ok(stream) => Some(stream),
        Err(e) => {
            if crate::auth::refused_machine(&e) {
                old_machine(remote);
            }
            None
        }
    }
}

/// At most once an hour: such a machine calls again and again.
fn old_machine(remote: SocketAddr) {
    static SAID: std::sync::Mutex<Option<std::time::Instant>> = std::sync::Mutex::new(None);
    let mut said = SAID
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner);
    if said.is_none_or(|at| at.elapsed() >= Duration::from_secs(3600)) {
        *said = Some(std::time::Instant::now());
        tracing::warn!(
            "a machine at {} offers only an old key exchange: it runs nca older than {}",
            remote.ip(),
            crate::state::SINCE_126
        );
    }
}

/// Every long-lived response (event watch, log follow) writes at least this often: an empty
/// line after this much silence (v2.md §13).
pub const STREAM_KEEPALIVE: Duration = Duration::from_secs(5);

/// How long data this daemon sent may stay unacknowledged before the kernel drops an
/// accepted connection (`TCP_USER_TIMEOUT`), and how long a silent one idles before
/// keepalive probes start (FT-205). A client whose host or network vanished without a FIN or
/// an RST is otherwise held for about 15 minutes of retransmissions. A stream writes within
/// [`STREAM_KEEPALIVE`] (5 s) of the client's disappearance and is dropped 20 s after that
/// write: 5 s + 20 s = 25 s at most. An idle connection (no data in flight) is probed after
/// 10 s of silence and dropped 20 s after the last segment it received. A live client keeps
/// its connection as long as its kernel acknowledges within 20 s, which asks nothing of the
/// application unless it stops reading until its receive window stays closed for 20 s.
const SILENT_PEER_TIMEOUT: Duration = Duration::from_secs(20);
const KEEPALIVE_IDLE: Duration = Duration::from_secs(10);
const KEEPALIVE_INTERVAL: Duration = Duration::from_secs(5);
// A vanished client's streams are released within 25 s, 5 s inside the 30 s of FT-205.
const _: () = assert!(STREAM_KEEPALIVE.as_secs() + SILENT_PEER_TIMEOUT.as_secs() <= 25);

/// Bounds how long a connection outlives a peer that went silent: TCP keepalive probes every
/// `interval` after `idle` without a segment, and `silent` for unacknowledged data (which
/// also bounds the probes). Best effort: a socket option that fails leaves the default.
pub(crate) fn bound_silent_peer(
    sock: &tokio::net::TcpStream,
    idle: Duration,
    interval: Duration,
    silent: Duration,
) {
    keepalive(sock, idle, interval);
    #[cfg(target_os = "linux")]
    set_socket_option(
        sock,
        libc::IPPROTO_TCP,
        libc::TCP_USER_TIMEOUT,
        silent.as_millis() as libc::c_int,
    );
    #[cfg(not(target_os = "linux"))]
    let _ = silent;
}

/// Ends a connection whose other side vanished: probes every `interval` after `idle` without
/// traffic, given up after three without an answer.
fn keepalive(sock: &tokio::net::TcpStream, idle: Duration, interval: Duration) {
    #[cfg(target_os = "linux")]
    {
        let set = |level, name, value| set_socket_option(sock, level, name, value);
        let secs = |d: Duration| d.as_secs() as libc::c_int;
        set(libc::SOL_SOCKET, libc::SO_KEEPALIVE, 1);
        set(libc::IPPROTO_TCP, libc::TCP_KEEPIDLE, secs(idle));
        set(libc::IPPROTO_TCP, libc::TCP_KEEPINTVL, secs(interval));
        set(libc::IPPROTO_TCP, libc::TCP_KEEPCNT, 3);
    }
    #[cfg(not(target_os = "linux"))]
    let _ = (sock, idle, interval);
}

#[cfg(target_os = "linux")]
fn set_socket_option(
    sock: &tokio::net::TcpStream,
    level: libc::c_int,
    name: libc::c_int,
    value: libc::c_int,
) {
    use std::os::fd::AsRawFd;
    // SAFETY: the descriptor is an open socket owned by `sock` for this call; the value is a
    // plain int of the size passed.
    unsafe {
        libc::setsockopt(
            sock.as_raw_fd(),
            level,
            name,
            (&value as *const libc::c_int).cast(),
            std::mem::size_of::<libc::c_int>() as libc::socklen_t,
        );
    }
}

impl axum::serve::Listener for TlsListener {
    type Io = tokio_rustls::server::TlsStream<tokio::net::TcpStream>;
    type Addr = ConnInfo;

    async fn accept(&mut self) -> (Self::Io, Self::Addr) {
        match self.rx.recv().await {
            Some(x) => x,
            // The accept loop stopped (shutdown): never yield another connection.
            None => std::future::pending().await,
        }
    }

    fn local_addr(&self) -> std::io::Result<Self::Addr> {
        Ok(ConnInfo {
            remote: Some(self.local),
            peer: None,
        })
    }
}

// ───────────────────────────── outbound HTTP/1.1 ─────────────────────────────

/// TLS for an outbound call: the config and the name to verify.
pub type ClientTls = (
    Arc<rustls::ClientConfig>,
    rustls::pki_types::ServerName<'static>,
);

/// Why a TLS handshake failed, in words: a certificate that is not accepted is something a
/// person can put right.
pub(crate) fn tls_failure(e: &std::io::Error) -> String {
    use rustls::CertificateError as C;
    let inner = e.get_ref().and_then(|e| e.downcast_ref::<rustls::Error>());
    let Some(rustls::Error::InvalidCertificate(why)) = inner else {
        return e.to_string();
    };
    match why {
        C::NotValidForName | C::NotValidForNameContext { .. } => {
            "its certificate is for another host".into()
        }
        C::Expired | C::ExpiredContext { .. } => "its certificate has expired".into(),
        C::NotValidYet | C::NotValidYetContext { .. } => {
            "its certificate is not valid yet by this machine's clock".into()
        }
        C::UnknownIssuer => {
            "its certificate is not signed by an authority this machine trusts".into()
        }
        C::Revoked => "its certificate was revoked".into(),
        _ => format!("its certificate is not accepted ({e})"),
    }
}

/// How long a call out of the cluster stays silent before the other side is probed.
const SEND_KEEPALIVE_IDLE: Duration = Duration::from_secs(10);

/// One HTTP/1.1 request on a fresh connection to a host outside the cluster; returns once the
/// response head arrived. `timeout` bounds connect, handshake and the wait for the head; the body
/// is the caller's. A host that vanishes while it holds the call ends it within about 25 s.
pub async fn send(
    addr: SocketAddr,
    tls: Option<ClientTls>,
    req: Request<Full<Bytes>>,
    timeout: Duration,
) -> crate::Result<Response<hyper::body::Incoming>> {
    connect_and_send(None, addr, tls, req, timeout, true).await
}

/// [`send`] with the source IP of the socket fixed (`cfg.listen`'s IP for peer calls).
pub async fn send_from(
    bind: Option<std::net::IpAddr>,
    addr: SocketAddr,
    tls: Option<ClientTls>,
    req: Request<Full<Bytes>>,
    timeout: Duration,
) -> crate::Result<Response<hyper::body::Incoming>> {
    connect_and_send(bind, addr, tls, req, timeout, false).await
}

async fn connect_and_send(
    bind: Option<std::net::IpAddr>,
    addr: SocketAddr,
    tls: Option<ClientTls>,
    mut req: Request<Full<Bytes>>,
    timeout: Duration,
    outside: bool,
) -> crate::Result<Response<hyper::body::Incoming>> {
    // (1.1.0) Every daemon-to-daemon call names this daemon's version (v2.md §16).
    req.headers_mut()
        .entry(crate::v2::DAEMON_VERSION_HEADER)
        .or_insert(HeaderValue::from_static(crate::VERSION));
    let fut = async move {
        let mut sender = connect(bind, addr, tls, timeout, outside).await?;
        sender.send_request(req).await.map_err(no_answer)
    };
    tokio::time::timeout(timeout, fut)
        .await
        .map_err(|_| Error::unavailable(format!("request to {addr} timed out")))?
}

/// A fresh HTTP/1.1 connection to `addr` that takes requests one after another.
/// `timeout` bounds the connect; the caller bounds the handshakes. `outside`: the host is not one
/// of the cluster: it may use any key exchange, and one that vanishes while it holds a call ends
/// it within about 25 s.
pub async fn connect(
    bind: Option<std::net::IpAddr>,
    addr: SocketAddr,
    tls: Option<ClientTls>,
    timeout: Duration,
    outside: bool,
) -> crate::Result<hyper::client::conn::http1::SendRequest<Full<Bytes>>> {
    let tcp = tokio::time::timeout(
        CONNECT_TIMEOUT.min(timeout),
        crate::api::client::connect_tcp(bind, addr),
    )
    .await
    .map_err(|_| Error::unavailable(format!("connect to {addr} timed out")))?
    .map_err(|e| Error::unavailable(format!("connect to {addr}: {e}")))?;
    let _ = tcp.set_nodelay(true);
    if outside {
        keepalive(&tcp, SEND_KEEPALIVE_IDLE, KEEPALIVE_INTERVAL);
    }
    match tls {
        Some((cfg, name)) => {
            let s = tokio_rustls::TlsConnector::from(cfg)
                .connect(name, tcp)
                .await
                .map_err(|e| Error::unavailable(format!("tls to {addr}: {}", tls_failure(&e))))?;
            if !outside {
                crate::auth::check_exchange(s.get_ref().1)?;
            }
            over(s).await
        }
        None => over(tcp).await,
    }
}

async fn over<I>(io: I) -> crate::Result<hyper::client::conn::http1::SendRequest<Full<Bytes>>>
where
    I: AsyncRead + AsyncWrite + Unpin + Send + 'static,
{
    let (sender, conn) =
        hyper::client::conn::http1::handshake(hyper_util::rt::TokioIo::new(io)).await?;
    tokio::spawn(async move {
        let _ = conn.await;
    });
    Ok(sender)
}

/// The error of a request whose connection ended before the head of its answer.
pub(crate) fn no_answer(e: hyper::Error) -> Error {
    if e.is_parse() {
        return e.into();
    }
    // The text of the error alone is "connection error".
    Error::internal(format!("the connection ended before an answer came ({e})"))
}

/// Reads a whole response body with a limit and a timeout.
pub async fn collect(
    resp: Response<hyper::body::Incoming>,
    timeout: Duration,
) -> crate::Result<(StatusCode, Bytes)> {
    let status = resp.status();
    let body = tokio::time::timeout(
        timeout,
        Limited::new(resp.into_body(), RESPONSE_LIMIT).collect(),
    )
    .await
    .map_err(|_| Error::unavailable("response body timed out"))?
    .map_err(|e| Error::unavailable(format!("response body: {e}")))?;
    Ok((status, body.to_bytes()))
}

/// Decodes a peer's JSON answer, turning its error body back into an [`Error`].
pub fn decode_peer<T: serde::de::DeserializeOwned>(
    status: StatusCode,
    body: &[u8],
) -> crate::Result<T> {
    if status.is_success() {
        return serde_json::from_slice(body)
            .map_err(|e| Error::unavailable(format!("peer answer: {e}")));
    }
    match serde_json::from_slice::<crate::error::ErrorBody>(body) {
        Ok(b) => {
            let mut e = Error::new(b.error.code, b.error.message);
            e.path = b.error.path;
            Err(e)
        }
        Err(_) => Err(from_status(status, String::new())),
    }
}

/// Client TLS to a peer machine: its certificate names its advertise IP.
pub fn peer_tls(cluster: &crate::NodeCluster, addr: SocketAddr) -> crate::Result<ClientTls> {
    let tls = crate::auth::PeerTls::new(&cluster.identity)?;
    Ok((
        tls.client,
        rustls::pki_types::ServerName::IpAddress(addr.ip().into()),
    ))
}

pub(crate) fn member_tls(
    cluster: &crate::NodeCluster,
    machine: MachineId,
) -> crate::Result<ClientTls> {
    let tls = crate::auth::PeerTls::new(&cluster.identity)?;
    let server = rustls::pki_types::ServerName::try_from(format!("m{machine}.nca"))
        .map_err(Error::internal)?;
    Ok((tls.member_client, server))
}

/// Relays a peer's response (status, headers that matter, streaming body).
pub fn relay(resp: Response<hyper::body::Incoming>) -> Response<Body> {
    let (parts, body) = resp.into_parts();
    let mut r = Response::new(Body::new(body));
    *r.status_mut() = parts.status;
    // (1.1.0, P5) A relayed `GET /v3/events?follow=true` keeps the cursor it starts after.
    let event_cursor = header::HeaderName::from_static(crate::v2::EVENT_CURSOR_HEADER);
    for name in [header::CONTENT_TYPE, header::ETAG, event_cursor] {
        if let Some(v) = parts.headers.get(&name) {
            r.headers_mut().insert(name, v.clone());
        }
    }
    r.extensions_mut().insert(Relayed);
    r
}

/// Who is calling, set by the admin middleware.
#[derive(Clone, Debug)]
pub struct Caller(pub crate::auth::Principal);

impl Caller {
    /// The token id recorded with idempotency keys (`local` for the Unix socket).
    pub fn token_id(&self) -> TokenId {
        match &self.0 {
            crate::auth::Principal::Token { id, .. } => id.clone(),
            crate::auth::Principal::Local => TokenId("local".into()),
        }
    }
}

impl<S: Send + Sync> FromRequestParts<S> for Caller {
    type Rejection = ApiError;
    async fn from_request_parts(
        parts: &mut axum::http::request::Parts,
        _state: &S,
    ) -> Result<Self, Self::Rejection> {
        parts
            .extensions
            .get::<Caller>()
            .cloned()
            .ok_or_else(|| ApiError(Error::unauthenticated("no caller")))
    }
}
