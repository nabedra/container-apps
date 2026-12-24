//! Client of the admin API for in-process test clusters.
//!
//! - [`ApiClient`] is a client of ONE node: over its TLS listener with an optional bearer
//!   ([`ApiClient::tls`]) or over its Unix socket ([`ApiClient::local`]). [`ApiClient::with_bearer`] gives the same
//!   endpoint with another credential.
//! - [`ApiClient::raw`] sends exactly what it is given (no version header, no idempotency key);
//!   [`ApiClient::call`] starts a [`Call`] with the version header and, for `POST`/`PUT`/`DELETE`, a
//!   fresh `Idempotency-Key`.
//! - Every call answers a [`Resp`]: status, headers, raw bytes and parsed JSON. It never
//!   panics on an error status; [`Resp::ok`] and [`Resp::expect_error`] are the two usual ways
//!   to consume it.
//! - [`admin_credential`] is the credential `nca setup` returned.

use super::api::tls;
use super::cluster::Cluster;
use bytes::Bytes;
use http_body_util::{BodyExt, Full};
use hyper::header::{HeaderMap, HeaderName, HeaderValue};
use hyper_util::rt::TokioIo;
use serde_json::Value;
use std::net::SocketAddr;
use std::path::PathBuf;
use std::time::Duration;
use tokio::io::{AsyncRead, AsyncWrite};

/// The request and response header naming the API version (v3.md §2).
pub const VERSION_HEADER: &str = "X-NCA-API-Version";
/// The idempotency header (v3.md §6).
pub const KEY_HEADER: &str = "Idempotency-Key";

/// Longest a single non-streaming request may take in a test.
const REQUEST_LIMIT: Duration = Duration::from_secs(60);

// ───────────────────────────── client ─────────────────────────────

#[derive(Clone, Debug)]
enum Via {
    Tls(SocketAddr),
    Local(PathBuf),
}

/// A client of one node's `/v3` API. Cheap to clone; holds no connection (one per request).
#[derive(Clone)]
pub struct ApiClient {
    via: Via,
    bearer: Option<String>,
}

impl std::fmt::Debug for ApiClient {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        // The bearer is a credential: never printed.
        f.debug_struct("ApiClient")
            .field("via", &self.via)
            .field("bearer", &self.bearer.as_ref().map(|_| "<redacted>"))
            .finish()
    }
}

impl ApiClient {
    /// Over the node's TLS listener (server certificate not verified, as in `Admin::tls`),
    /// presenting `bearer` as `Authorization: Bearer ...` when given.
    pub fn tls(addr: SocketAddr, bearer: Option<&str>) -> ApiClient {
        ApiClient {
            via: Via::Tls(addr),
            bearer: bearer.map(str::to_string),
        }
    }

    /// Over the Unix socket of a node (`Principal::Local`, treated as admin). No bearer.
    pub fn local(socket: PathBuf) -> ApiClient {
        ApiClient {
            via: Via::Local(socket),
            bearer: None,
        }
    }

    /// TLS client of node `idx` of `cluster`.
    pub fn node_tls(cluster: &Cluster, idx: usize, bearer: Option<&str>) -> ApiClient {
        ApiClient::tls(cluster.nodes[idx].listen(), bearer)
    }

    /// Socket client of node `idx` of `cluster`.
    pub fn node_local(cluster: &Cluster, idx: usize) -> ApiClient {
        ApiClient::local(cluster.nodes[idx].cfg.socket_path.clone())
    }

    /// Same endpoint, another credential (`None`: unauthenticated).
    pub fn with_bearer(&self, bearer: Option<&str>) -> ApiClient {
        ApiClient {
            via: self.via.clone(),
            bearer: bearer.map(str::to_string),
        }
    }

    /// Sends exactly this request: no `X-NCA-API-Version`, no `Idempotency-Key`. `headers`
    /// replace any default of the same name (so `("authorization", "...")` overrides the
    /// bearer). `body` is sent as JSON. `query` values are percent-encoded.
    pub async fn raw(
        &self,
        method: &str,
        path: &str,
        query: &[(&str, &str)],
        body: Option<&Value>,
        headers: &[(&str, &str)],
    ) -> Resp {
        self.exchange(method, path, query, body, headers, Collect::All)
            .await
    }

    /// Like [`ApiClient::raw`] for a stream (v3.md §13): reads NDJSON until `lines` non-empty lines
    /// arrived, `within` elapsed, or the stream ended. Read them with [`Resp::lines`].
    pub async fn raw_stream(
        &self,
        path: &str,
        query: &[(&str, &str)],
        lines: usize,
        within: Duration,
    ) -> Resp {
        self.exchange("GET", path, query, None, &[], Collect::Lines(lines, within))
            .await
    }

    /// A request with the automatic headers (see the module docs); send it with [`Call::send`].
    pub fn call(&self, method: &str, path: &str) -> Call<'_> {
        Call {
            http_client: self,
            method: method.to_ascii_uppercase(),
            path: path.to_string(),
            query: Vec::new(),
            body: None,
            key: KeyMode::Auto,
            if_match: None,
            headers: Vec::new(),
            version: Some("3".to_string()),
        }
    }

    async fn exchange(
        &self,
        method: &str,
        path: &str,
        query: &[(&str, &str)],
        body: Option<&Value>,
        headers: &[(&str, &str)],
        collect: Collect,
    ) -> Resp {
        let mut uri = path.to_string();
        for (i, (k, v)) in query.iter().enumerate() {
            uri.push(if i == 0 && !path.contains('?') {
                '?'
            } else {
                '&'
            });
            uri.push_str(&format!("{}={}", enc(k), enc(v)));
        }
        let payload = match body {
            Some(v) => Bytes::from(serde_json::to_vec(v).expect("json body")),
            None => Bytes::new(),
        };
        let mut req = hyper::Request::builder()
            .method(method)
            .uri(&uri)
            .body(Full::new(payload))
            .unwrap_or_else(|e| panic!("bad request {method} {uri}: {e}"));
        let h = req.headers_mut();
        let mut put = |k: &str, v: &str| {
            h.insert(
                HeaderName::from_bytes(k.as_bytes()).unwrap_or_else(|e| panic!("header {k}: {e}")),
                HeaderValue::from_str(v).unwrap_or_else(|e| panic!("header {k} value: {e}")),
            );
        };
        put("host", "localhost");
        put("accept", "application/json");
        put("user-agent", "nca-test");
        if let Some(b) = &self.bearer {
            put("authorization", &format!("Bearer {b}"));
        }
        if body.is_some() {
            put("content-type", "application/json");
        }
        for (k, v) in headers {
            put(k, v);
        }

        let work = async {
            match &self.via {
                Via::Local(sock) => {
                    let io = tokio::net::UnixStream::connect(sock)
                        .await
                        .unwrap_or_else(|e| panic!("connect {}: {e}", sock.display()));
                    send_on(io, req, collect).await
                }
                Via::Tls(addr) => {
                    let tcp = tokio::net::TcpStream::connect(addr)
                        .await
                        .unwrap_or_else(|e| panic!("connect {addr}: {e}"));
                    let name = rustls::pki_types::ServerName::try_from("localhost".to_string())
                        .expect("server name");
                    let io = tokio_rustls::TlsConnector::from(tls::client_config(None))
                        .connect(name, tcp)
                        .await
                        .unwrap_or_else(|e| panic!("TLS handshake with {addr}: {e}"));
                    send_on(io, req, collect).await
                }
            }
        };
        let limit = match collect {
            Collect::All => REQUEST_LIMIT,
            Collect::Lines(_, within) => within + REQUEST_LIMIT,
        };
        let (status, headers, bytes) = tokio::time::timeout(limit, work)
            .await
            .unwrap_or_else(|_| panic!("{method} {uri}: no answer within {limit:?}"));
        let json = serde_json::from_slice(&bytes).unwrap_or(Value::Null);
        Resp {
            method: method.to_string(),
            path: uri,
            status,
            headers,
            body: bytes.to_vec(),
            json,
        }
    }
}

#[derive(Clone, Copy)]
enum Collect {
    All,
    Lines(usize, Duration),
}

async fn send_on<I>(
    io: I,
    req: hyper::Request<Full<Bytes>>,
    collect: Collect,
) -> (u16, HeaderMap, Bytes)
where
    I: AsyncRead + AsyncWrite + Unpin + Send + 'static,
{
    let (mut sender, conn) = hyper::client::conn::http1::handshake(TokioIo::new(io))
        .await
        .expect("HTTP/1 handshake");
    tokio::spawn(async move {
        let _ = conn.await;
    });
    let resp = sender.send_request(req).await.expect("send request");
    let (parts, mut body) = resp.into_parts();
    let bytes = match collect {
        Collect::All => body.collect().await.expect("read body").to_bytes(),
        Collect::Lines(n, within) => {
            let deadline = tokio::time::Instant::now() + within;
            let mut buf: Vec<u8> = Vec::new();
            loop {
                let lines = buf.split(|b| *b == b'\n').filter(|l| !l.is_empty()).count();
                if lines >= n {
                    break;
                }
                match tokio::time::timeout_at(deadline, body.frame()).await {
                    Err(_) | Ok(None) => break,
                    Ok(Some(Err(_))) => break,
                    Ok(Some(Ok(frame))) => {
                        if let Ok(data) = frame.into_data() {
                            buf.extend_from_slice(&data);
                        }
                    }
                }
            }
            Bytes::from(buf)
        }
    };
    (parts.status.as_u16(), parts.headers, bytes)
}

// ───────────────────────────── request builder ─────────────────────────────

enum KeyMode {
    Auto,
    Explicit(String),
    Off,
}

/// A request under construction: [`ApiClient::call`]. Defaults: `X-NCA-API-Version: 3`, and for
/// `POST`/`PUT`/`DELETE` a fresh `Idempotency-Key` (32 lowercase hex chars, as the SDK sends).
pub struct Call<'a> {
    http_client: &'a ApiClient,
    method: String,
    path: String,
    query: Vec<(String, String)>,
    body: Option<Value>,
    key: KeyMode,
    if_match: Option<String>,
    headers: Vec<(String, String)>,
    version: Option<String>,
}

impl Call<'_> {
    /// JSON body.
    pub fn json(mut self, body: Value) -> Self {
        self.body = Some(body);
        self
    }
    /// One query parameter (repeatable, e.g. `label`).
    pub fn query(mut self, k: &str, v: &str) -> Self {
        self.query.push((k.to_string(), v.to_string()));
        self
    }
    /// Several query parameters.
    pub fn queries(mut self, q: &[(&str, &str)]) -> Self {
        self.query
            .extend(q.iter().map(|(k, v)| (k.to_string(), v.to_string())));
        self
    }
    /// A different `X-NCA-API-Version` value.
    pub fn version(mut self, v: &str) -> Self {
        self.version = Some(v.to_string());
        self
    }

    /// Sends it.
    pub async fn send(self) -> Resp {
        let mut headers: Vec<(String, String)> = Vec::new();
        if let Some(v) = &self.version {
            headers.push((VERSION_HEADER.into(), v.clone()));
        }
        if matches!(self.method.as_str(), "POST" | "PUT" | "DELETE") {
            match &self.key {
                KeyMode::Auto => headers.push((KEY_HEADER.into(), fresh_key())),
                KeyMode::Explicit(k) => headers.push((KEY_HEADER.into(), k.clone())),
                KeyMode::Off => {}
            }
        }
        if let Some(m) = &self.if_match {
            headers.push(("If-Match".into(), m.clone()));
        }
        headers.extend(self.headers.iter().cloned());
        let h: Vec<(&str, &str)> = headers
            .iter()
            .map(|(k, v)| (k.as_str(), v.as_str()))
            .collect();
        let q: Vec<(&str, &str)> = self
            .query
            .iter()
            .map(|(k, v)| (k.as_str(), v.as_str()))
            .collect();
        self.http_client
            .raw(&self.method, &self.path, &q, self.body.as_ref(), &h)
            .await
    }
}

/// A fresh idempotency key: 32 lowercase hex characters.
pub fn fresh_key() -> String {
    uuid::Uuid::new_v4().simple().to_string()
}

/// Percent-encodes per RFC 3986: only unreserved characters stay literal. Use it for every ID
/// put into a path (a connection ID `api->db/tcp` is `api-%3Edb%2Ftcp`, v3.md §1).
pub fn enc(s: &str) -> String {
    let mut out = String::new();
    for b in s.bytes() {
        if b.is_ascii_alphanumeric() || matches!(b, b'-' | b'.' | b'_' | b'~') {
            out.push(b as char);
        } else {
            out.push_str(&format!("%{b:02X}"));
        }
    }
    out
}

// ───────────────────────────── responses and errors ─────────────────────────────

/// One answer: status, headers, raw body, parsed JSON (`Null` when the body is empty or not a
/// single JSON value, as for NDJSON streams: use [`Resp::lines`]).
#[derive(Clone, Debug)]
pub struct Resp {
    pub method: String,
    /// Path and query as sent.
    pub path: String,
    pub status: u16,
    pub headers: HeaderMap,
    pub body: Vec<u8>,
    pub json: Value,
}

/// The error envelope of v3.md §5.
#[derive(Clone, Debug, PartialEq)]
pub struct ApiErr {
    pub status: u16,
    pub code: String,
    pub message: String,
    pub path: Option<String>,
    pub request_id: String,
}

impl Resp {
    /// A header value by case-insensitive name.
    pub fn header(&self, name: &str) -> Option<&str> {
        self.headers.get(name).and_then(|v| v.to_str().ok())
    }

    /// The body as text.
    pub fn text(&self) -> String {
        String::from_utf8_lossy(&self.body).into_owned()
    }

    /// Whether the status is 2xx.
    pub fn is_success(&self) -> bool {
        (200..300).contains(&self.status)
    }

    /// `METHOD path -> status body`, for assertion messages.
    pub fn summary(&self) -> String {
        let mut body = self.text();
        if body.len() > 600 {
            body.truncate(600);
            body.push_str("...");
        }
        format!("{} {} -> {} {}", self.method, self.path, self.status, body)
    }

    /// The JSON of a 2xx answer; panics with the whole answer otherwise.
    #[track_caller]
    pub fn ok(self) -> Value {
        assert!(self.is_success(), "expected success: {}", self.summary());
        self.json
    }

    /// The error envelope, when the body has one.
    pub fn error(&self) -> Option<ApiErr> {
        let e = self.json.get("error")?;
        Some(ApiErr {
            status: self.status,
            code: e.get("code")?.as_str()?.to_string(),
            message: e.get("message")?.as_str()?.to_string(),
            path: e.get("path").and_then(|p| p.as_str()).map(str::to_string),
            request_id: e.get("request_id")?.as_str()?.to_string(),
        })
    }

    /// Asserts this status and error `code`, a well-formed envelope, and that the envelope's
    /// `request_id` is the `X-Request-Id` header (v3.md §1, §5). Returns the error.
    #[track_caller]
    pub fn expect_error(&self, status: u16, code: &str) -> ApiErr {
        let Some(e) = self.error() else {
            panic!(
                "expected error {status} {code}, got no error envelope: {}",
                self.summary()
            );
        };
        assert_eq!(
            (self.status, e.code.as_str()),
            (status, code),
            "wrong error: {}",
            self.summary()
        );
        assert!(
            is_request_id(&e.request_id),
            "malformed request_id in envelope: {}",
            self.summary()
        );
        assert_eq!(
            self.header("x-request-id"),
            Some(e.request_id.as_str()),
            "envelope request_id differs from X-Request-Id: {}",
            self.summary()
        );
        e
    }

    /// `items` of a list answer.
    pub fn items(&self) -> Vec<Value> {
        self.json["items"].as_array().cloned().unwrap_or_default()
    }

    /// The NDJSON lines of a stream answer (empty keepalive lines skipped). A line that is
    /// not JSON panics.
    #[track_caller]
    pub fn lines(&self) -> Vec<Value> {
        self.text()
            .lines()
            .filter(|l| !l.trim().is_empty())
            .map(|l| serde_json::from_str(l).unwrap_or_else(|e| panic!("NDJSON line {l:?}: {e}")))
            .collect()
    }
}

/// `req_` + 32 lowercase hex characters (v3.md §1).
pub fn is_request_id(s: &str) -> bool {
    s.strip_prefix("req_").is_some_and(|h| {
        h.len() == 32
            && h.bytes()
                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
    })
}

// ───────────────────────────── credentials ─────────────────────────────

/// The credential `nca setup` returned.
pub fn admin_credential(cluster: &Cluster) -> String {
    cluster
        .init_result
        .as_ref()
        .expect("cluster is initialised")
        .api_key
        .clone()
}
