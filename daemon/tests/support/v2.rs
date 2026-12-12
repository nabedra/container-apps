//! Client of the 1.1.0 admin API (`/v2`, `docs/api/v2.md`) for the in-process test clusters of
//! [`super::cluster`]. Shared by every 1.1.0 integration test; read it once, then use it.
//!
//! # Shape
//!
//! - [`V2`] is a client of ONE node: over its TLS listener with an optional bearer
//!   ([`V2::tls`]) or over its Unix socket ([`V2::local`], `Principal::Local`, scope admin).
//!   [`V2::with_bearer`] gives the same endpoint with another credential.
//! - [`V2::raw`] sends exactly what it is given (no version header, no idempotency key). It
//!   is what the handshake and gate tests use.
//! - [`V2::call`] starts a [`Call`]: the same request with `X-NCA-API-Version: 2` and, for
//!   `POST`/`PUT`/`DELETE`, a fresh `Idempotency-Key`; override with [`Call::key`],
//!   [`Call::no_key`], [`Call::if_match`], [`Call::version`], [`Call::header`].
//!   [`V2::get`], [`V2::post`], [`V2::put`], [`V2::delete`] are one-liners over it.
//! - Every call answers a [`Resp`]: status, headers, raw bytes and parsed JSON. It never
//!   panics on an error status; [`Resp::ok`] (panic unless 2xx, return the JSON) and
//!   [`Resp::expect_error`] (panic unless this status and `code`, return the [`ApiErr`]) are
//!   the two usual ways to consume it.
//! - Helpers for the work all testers do (`deploy`, `wait_ready`, `pods`, `events_after`, ...)
//!   are written against v2.md; at a base commit where an endpoint is still a stub they answer
//!   `503 unavailable` and say so in the panic message of `ok()`.
//! - [`app_json`] builds an `App` declaration with defaults, so a test stays one line long.
//!
//! # Credentials
//!
//! [`admin_credential`] is the credential `nca init` returned: `api_key` (`nca_v1...`) when the
//! init result has one, else the 1.0.0 `admin_token`. [`V2::create_token`] issues a token of a
//! scope through `POST /v2/tokens` and confirms it. [`scoped_credential`] is the dependable way
//! to get a credential of any scope: `/v2/tokens` when it works, else (only while that endpoint
//! is still a stub) a 1.0.0 token written straight into the replicated state.
//!
//! # Cluster addresses
//!
//! `Cluster::new(test_id)` keeps address ranges apart per test (127.<test_id>.x.y). Tests of
//! one file run in parallel, so give each test its own id. Taken so far (add yours here):
//!
//! | ids | owner |
//! |---|---|
//! | 1-7 | the T1-T7 files |
//! | 40-43 | `v2_foundation.rs` |
//! | 44-49 | `v2_auth.rs` (helpers in `support/v2_auth.rs`) |
//! | 50-59 | `v2_deploy.rs`, `v2_deploy_history.rs`, `v2_deploy_validation.rs` (shared: see `support/v2_deploy.rs`) |
//!
//! # Adding helpers
//!
//! Each later tester adds its own area helpers in a delimited section at the END of this file
//! (`// --- <area> ---`, as `impl V2 { ... }` or free functions). Do not edit the shared part
//! above the sections; if it is wrong or missing something, say so in your report.

use super::api::tls;
use super::cluster::Cluster;
use bytes::Bytes;
use http_body_util::{BodyExt, Full};
use hyper::header::{HeaderMap, HeaderName, HeaderValue};
use hyper_util::rt::TokioIo;
use serde_json::{Value, json};
use std::net::SocketAddr;
use std::path::PathBuf;
use std::time::{Duration, Instant};
use tokio::io::{AsyncRead, AsyncWrite};

/// The request and response header naming the API version (v2.md §2).
pub const VERSION_HEADER: &str = "X-NCA-API-Version";
/// The response header naming the cluster (v2.md §2).
pub const CLUSTER_ID_HEADER: &str = "X-NCA-Cluster-Id";
/// The idempotency header (v2.md §6).
pub const KEY_HEADER: &str = "Idempotency-Key";

/// Longest a single non-streaming request may take in a test.
const REQUEST_LIMIT: Duration = Duration::from_secs(60);

// ───────────────────────────── client ─────────────────────────────

#[derive(Clone, Debug)]
enum Via {
    Tls(SocketAddr),
    Local(PathBuf),
}

/// A client of one node's `/v2` API. Cheap to clone; holds no connection (one per request).
#[derive(Clone)]
pub struct V2 {
    via: Via,
    bearer: Option<String>,
}

impl std::fmt::Debug for V2 {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        // The bearer is a credential: never printed.
        f.debug_struct("V2")
            .field("via", &self.via)
            .field("bearer", &self.bearer.as_ref().map(|_| "<redacted>"))
            .finish()
    }
}

impl V2 {
    /// Over the node's TLS listener (server certificate not verified, as in `Admin::tls`),
    /// presenting `bearer` as `Authorization: Bearer ...` when given.
    pub fn tls(addr: SocketAddr, bearer: Option<&str>) -> V2 {
        V2 {
            via: Via::Tls(addr),
            bearer: bearer.map(str::to_string),
        }
    }

    /// Over the Unix socket of a node (`Principal::Local`, treated as admin). No bearer.
    pub fn local(socket: PathBuf) -> V2 {
        V2 {
            via: Via::Local(socket),
            bearer: None,
        }
    }

    /// TLS client of node `idx` of `cluster`.
    pub fn node_tls(cluster: &Cluster, idx: usize, bearer: Option<&str>) -> V2 {
        V2::tls(cluster.nodes[idx].listen(), bearer)
    }

    /// Socket client of node `idx` of `cluster`.
    pub fn node_local(cluster: &Cluster, idx: usize) -> V2 {
        V2::local(cluster.nodes[idx].cfg.socket_path.clone())
    }

    /// Same endpoint, another credential (`None`: unauthenticated).
    pub fn with_bearer(&self, bearer: Option<&str>) -> V2 {
        V2 {
            via: self.via.clone(),
            bearer: bearer.map(str::to_string),
        }
    }

    /// Whether this client speaks over the Unix socket.
    pub fn is_local(&self) -> bool {
        matches!(self.via, Via::Local(_))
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

    /// Like [`V2::raw`] for a stream (v2.md §13): reads NDJSON until `lines` non-empty lines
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
            v2: self,
            method: method.to_ascii_uppercase(),
            path: path.to_string(),
            query: Vec::new(),
            body: None,
            key: KeyMode::Auto,
            if_match: None,
            headers: Vec::new(),
            version: Some("2".to_string()),
        }
    }

    /// `GET path`.
    pub async fn get(&self, path: &str) -> Resp {
        self.call("GET", path).send().await
    }
    /// `POST path` with a JSON body.
    pub async fn post(&self, path: &str, body: Value) -> Resp {
        self.call("POST", path).json(body).send().await
    }
    /// `PUT path` with a JSON body.
    pub async fn put(&self, path: &str, body: Value) -> Resp {
        self.call("PUT", path).json(body).send().await
    }
    /// `DELETE path`.
    pub async fn delete(&self, path: &str) -> Resp {
        self.call("DELETE", path).send().await
    }

    /// Every item of a list endpoint (v2.md §1 pagination), following `next_page_token`.
    /// Panics (with the answer) on a non-2xx page.
    pub async fn list_all(&self, path: &str, query: &[(&str, &str)]) -> Vec<Value> {
        let mut out = Vec::new();
        let mut token: Option<String> = None;
        for _ in 0..10_000 {
            let mut q: Vec<(&str, &str)> = query.to_vec();
            q.push(("limit", "1000"));
            if let Some(t) = &token {
                q.push(("page_token", t));
            }
            let page = self.call("GET", path).queries(&q).send().await.ok();
            out.extend(page["items"].as_array().cloned().unwrap_or_default());
            match page["next_page_token"].as_str() {
                Some(t) if !t.is_empty() => token = Some(t.to_string()),
                _ => return out,
            }
        }
        panic!("GET {path}: more than 10000 pages");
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

/// A request under construction: [`V2::call`]. Defaults: `X-NCA-API-Version: 2`, and for
/// `POST`/`PUT`/`DELETE` a fresh `Idempotency-Key` (32 lowercase hex chars, as the SDK sends).
pub struct Call<'a> {
    v2: &'a V2,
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
    /// An explicit `Idempotency-Key` (to test replays).
    pub fn key(mut self, key: &str) -> Self {
        self.key = KeyMode::Explicit(key.to_string());
        self
    }
    /// No `Idempotency-Key` at all (the write is accepted and not deduplicated, v2.md §6.1).
    pub fn no_key(mut self) -> Self {
        self.key = KeyMode::Off;
        self
    }
    /// `If-Match: <cluster revision>` (the SDK's `expected_revision`, v2.md §1 CAS).
    pub fn if_match(mut self, revision: u64) -> Self {
        self.if_match = Some(revision.to_string());
        self
    }
    /// `If-Match` with a literal value (quotes, `W/`, garbage).
    pub fn if_match_raw(mut self, value: &str) -> Self {
        self.if_match = Some(value.to_string());
        self
    }
    /// An extra header (replaces a default of the same name).
    pub fn header(mut self, k: &str, v: &str) -> Self {
        self.headers.push((k.to_string(), v.to_string()));
        self
    }
    /// A different `X-NCA-API-Version` value.
    pub fn version(mut self, v: &str) -> Self {
        self.version = Some(v.to_string());
        self
    }
    /// No `X-NCA-API-Version` header (curl-friendly, v2.md §2).
    pub fn no_version(mut self) -> Self {
        self.version = None;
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
        self.v2
            .raw(&self.method, &self.path, &q, self.body.as_ref(), &h)
            .await
    }
}

/// A fresh idempotency key: 32 lowercase hex characters.
pub fn fresh_key() -> String {
    uuid::Uuid::new_v4().simple().to_string()
}

/// Percent-encodes per RFC 3986: only unreserved characters stay literal. Use it for every ID
/// put into a path (a connection ID `api->db/tcp` is `api-%3Edb%2Ftcp`, v2.md §1).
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

/// The error envelope of v2.md §5.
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
    /// `request_id` is the `X-Request-Id` header (v2.md §1, §5). Returns the error.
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

    /// Asserts the headers every `/v2` answer carries (v2.md §1, §2): `X-NCA-API-Version: 2`,
    /// a well-formed `X-Request-Id`, and, when `cluster_id` is given, `X-NCA-Cluster-Id`
    /// equal to it.
    #[track_caller]
    pub fn assert_v2_headers(&self, cluster_id: Option<&str>) {
        assert_eq!(
            self.header(VERSION_HEADER),
            Some("2"),
            "missing or wrong {VERSION_HEADER}: {}",
            self.summary()
        );
        let rid = self.header("x-request-id");
        assert!(
            rid.is_some_and(is_request_id),
            "missing or malformed X-Request-Id ({rid:?}): {}",
            self.summary()
        );
        if let Some(id) = cluster_id {
            assert_eq!(
                self.header(CLUSTER_ID_HEADER),
                Some(id),
                "missing or wrong {CLUSTER_ID_HEADER}: {}",
                self.summary()
            );
        }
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

/// `req_` + 32 lowercase hex characters (v2.md §1).
pub fn is_request_id(s: &str) -> bool {
    s.strip_prefix("req_").is_some_and(|h| {
        h.len() == 32
            && h.bytes()
                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
    })
}

// ───────────────────────────── credentials ─────────────────────────────

/// A cluster of one initialised node (`Cluster::init(0)`), ready for `/v2` calls.
pub async fn single_node(test_id: u8) -> Cluster {
    let mut c = Cluster::new(test_id).await;
    c.add_node(Default::default()).await;
    c.init(0).await;
    c
}

/// The credential `nca init` returned: `api_key` (`nca_v1...`) when the init result has one,
/// else the 1.0.0 `admin_token`. Read through serde so this compiles before and after the
/// credentials package renamed the field.
pub fn admin_credential(cluster: &Cluster) -> String {
    let init = cluster
        .init_result
        .as_ref()
        .expect("cluster is initialised");
    let v = serde_json::to_value(init).expect("init result is JSON");
    v.get("api_key")
        .and_then(|k| k.as_str())
        .or_else(|| v.get("admin_token").and_then(|k| k.as_str()))
        .expect("init result has neither api_key nor admin_token")
        .to_string()
}

/// A token as `POST /v2/tokens` issues it (v2.md §9 `Token`).
#[derive(Clone, Debug)]
pub struct Issued {
    pub id: String,
    pub scope: String,
    /// The credential: an `nca_v1...` key for `admin`/`read`/`infrastructure`, a join token
    /// for the join scopes.
    pub value: String,
    /// The whole issuance answer (also `bootstrap`, `expires_at`, `uses_left`).
    pub json: Value,
}

impl V2 {
    /// `POST /v2/tokens` with the given body, no confirm (for validation tests).
    pub async fn create_token_resp(&self, body: Value) -> Resp {
        self.post("/v2/tokens", body).await
    }

    /// `POST /v2/tokens/{id}:confirm` (v2.md §11.6).
    pub async fn confirm_token(&self, id: &str) -> Resp {
        self.post(&format!("/v2/tokens/{}:confirm", enc(id)), json!({}))
            .await
    }

    /// Issues a token of `scope` through `POST /v2/tokens`, then confirms it (v2.md §11.6
    /// two-step issuance). `expires_in_ms` and `max_uses` are sent as given (`null` when
    /// `None`). Panics unless both steps succeed. This client must be admin.
    pub async fn create_token(
        &self,
        scope: &str,
        expires_in_ms: Option<u64>,
        max_uses: Option<u32>,
    ) -> Issued {
        let body = json!({"scope": scope, "expires_in": expires_in_ms, "max_uses": max_uses,
                          "labels": null});
        let t = self.create_token_resp(body).await.ok();
        let id = t["id"].as_str().expect("token id").to_string();
        let value = t["value"].as_str().expect("token value").to_string();
        self.confirm_token(&id).await.ok();
        Issued {
            id,
            scope: scope.to_string(),
            value,
            json: t,
        }
    }
}

/// A usable credential of `scope` (`admin`, `read`, `infrastructure`, `join-as-worker`,
/// `join-as-controller`) for node `idx`: `admin` is [`admin_credential`]; others come from
/// `POST /v2/tokens` + confirm; while that endpoint still answers `503 unavailable` (stub), a
/// 1.0.0 `admin`, `read` or `join` token is written straight into the replicated state, so a
/// test can run before the credentials package lands. Once `/v2/tokens` works the fallback is
/// never reached.
pub async fn scoped_credential(cluster: &Cluster, idx: usize, scope: &str) -> String {
    let admin = admin_credential(cluster);
    if scope == "admin" {
        return admin;
    }
    let v2 = V2::node_tls(cluster, idx, Some(&admin));
    let r = v2
        .create_token_resp(json!({"scope": scope, "expires_in": null, "max_uses": null,
                                  "labels": null}))
        .await;
    if r.status == 503 && r.error().is_some_and(|e| e.code == "unavailable") {
        return mint_pre_v2_token(cluster, idx, scope).await;
    }
    let t = r.ok();
    let id = t["id"].as_str().expect("token id").to_string();
    v2.confirm_token(&id).await.ok();
    t["value"].as_str().expect("token value").to_string()
}

/// Writes a 1.0.0 token row (`put_token` command) through Raft and returns its bearer.
/// Only for the window before `/v2/tokens` exists; see [`scoped_credential`].
async fn mint_pre_v2_token(cluster: &Cluster, idx: usize, scope: &str) -> String {
    let role = match scope {
        "read" => "read",
        "join-as-worker" => "join",
        "join-as-controller" => "join-control-plane",
        other => panic!("no pre-v2 token role for scope {other:?}: /v2/tokens is not available"),
    };
    let t = nabedra_container_apps::auth::generate_token();
    let command: nabedra_container_apps::types::Command = serde_json::from_value(json!({
        "type": "put_token",
        "id": serde_json::to_value(&t.id).expect("token id"),
        "hash": t.hash,
        "role": role,
        "expires_at": null,
        "uses_left": null,
    }))
    .expect("put_token command");
    let raft = cluster.nodes[idx]
        .cluster()
        .raft
        .as_ref()
        .expect("node is a voter");
    raft.propose(command, None)
        .await
        .unwrap_or_else(|e| panic!("propose put_token: {e}"))
        .unwrap_or_else(|e| panic!("apply put_token: {e}"));
    t.bearer
}

// ───────────────────────────── App declarations ─────────────────────────────

/// An `App` declaration (v2.md §7.1) with defaults: image `fixture/web:1`, port 8080,
/// cpu 0.1, memory 128 MiB, `scale` 1, no env, routes, volumes, labels or handlers.
/// Build with the methods below, pass anywhere an `impl Into<Value>` is taken
/// (`v2.deploy(app_json("web").scale(2))`), or call [`AppJson::build`].
pub fn app_json(id: &str) -> AppJson {
    AppJson(json!({
        "id": id,
        "pod_spec": {"image": "fixture/web:1", "port": 8080, "cpu": 0.1, "memory": 134_217_728u64},
        "scale": 1,
    }))
}

/// See [`app_json`].
#[derive(Clone, Debug)]
pub struct AppJson(pub Value);

impl AppJson {
    fn spec(&mut self) -> &mut Value {
        &mut self.0["pod_spec"]
    }
    /// `pod_spec.image`.
    pub fn image(mut self, image: &str) -> Self {
        self.spec()["image"] = json!(image);
        self
    }
    /// `pod_spec.cpu` (cores).
    pub fn cpu(mut self, cores: f64) -> Self {
        self.spec()["cpu"] = json!(cores);
        self
    }
    /// `pod_spec.memory` in bytes.
    pub fn memory(mut self, bytes: u64) -> Self {
        self.spec()["memory"] = json!(bytes);
        self
    }
    /// `pod_spec.port`.
    pub fn port(mut self, port: u16) -> Self {
        self.spec()["port"] = json!(port);
        self
    }
    /// `pod_spec.health` path.
    pub fn health(mut self, path: &str) -> Self {
        self.spec()["health"] = json!(path);
        self
    }
    /// One `pod_spec.env` entry with a plain value.
    pub fn env(mut self, name: &str, value: &str) -> Self {
        self.spec()["env"][name] = json!(value);
        self
    }
    /// One `pod_spec.env` entry referencing a secret (`{"secret": name}`).
    pub fn env_secret(mut self, name: &str, secret: &str) -> Self {
        self.spec()["env"][name] = json!({ "secret": secret });
        self
    }
    /// `scale` as a fixed count.
    pub fn scale(mut self, count: u32) -> Self {
        self.0["scale"] = json!(count);
        self
    }
    /// `scale` as an Autoscale object (v2.md §7.1; default rules and cooldowns).
    pub fn autoscale(mut self, min: u32, max: u32) -> Self {
        self.0["scale"] = json!({"min": min, "max": max});
        self
    }
    /// One label.
    pub fn label(mut self, key: &str, value: &str) -> Self {
        self.0["labels"][key] = json!(value);
        self
    }
    /// One route (`https: true`).
    pub fn route(mut self, domain: &str, path: &str) -> Self {
        if !self.0["routes"].is_array() {
            self.0["routes"] = json!([]);
        }
        self.0["routes"]
            .as_array_mut()
            .expect("routes")
            .push(json!({"domain": domain, "path": path, "https": true}));
        self
    }
    /// One volume: `type` is `ephemeral`, `persistent` or `shared`; `size` in bytes.
    pub fn volume(mut self, path: &str, name: &str, kind: &str, size: Option<u64>) -> Self {
        self.0["volumes"][path] = json!({"name": name, "type": kind, "size": size});
        self
    }
    /// Sets any field by top-level key (`set("handlers", json!([...]))`).
    pub fn set(mut self, key: &str, value: Value) -> Self {
        self.0[key] = value;
        self
    }
    /// The JSON.
    pub fn build(self) -> Value {
        self.0
    }
}

impl From<AppJson> for Value {
    fn from(a: AppJson) -> Value {
        a.0
    }
}

// ───────────────────────────── shared helpers (v2.md §10, §11) ─────────────────────────────

impl V2 {
    /// `PUT /v2/apps/{id}`: deploys one app (the `id` is read from the declaration).
    pub async fn deploy(&self, app: impl Into<Value>) -> Resp {
        let app: Value = app.into();
        let id = app["id"]
            .as_str()
            .expect("app declaration has an id")
            .to_string();
        self.put(&format!("/v2/apps/{}", enc(&id)), app).await
    }

    /// `POST /v2/apps:deploy`: one batch, one Raft entry.
    pub async fn deploy_batch(&self, apps: Vec<Value>) -> Resp {
        self.post("/v2/apps:deploy", json!({ "apps": apps })).await
    }

    /// `DELETE /v2/apps/{id}`.
    pub async fn remove_app(&self, id: &str) -> Resp {
        self.delete(&format!("/v2/apps/{}", enc(id))).await
    }

    /// `POST /v2/apps/{id}:{verb}` with `{}` (`start`, `stop`, `restart`).
    pub async fn app_action(&self, id: &str, verb: &str) -> Resp {
        self.post(&format!("/v2/apps/{}:{verb}", enc(id)), json!({}))
            .await
    }

    /// `GET /v2/apps/{id}`.
    pub async fn get_app(&self, id: &str) -> Resp {
        self.get(&format!("/v2/apps/{}", enc(id))).await
    }

    /// Every app of `GET /v2/apps` (panics on a non-2xx page).
    pub async fn list_apps(&self) -> Vec<Value> {
        self.list_all("/v2/apps", &[]).await
    }

    /// `GET /v2/deployments/{id}` (v2.md §10.2).
    pub async fn deployment_status(&self, deployment_id: &str) -> Resp {
        self.get(&format!("/v2/deployments/{}", enc(deployment_id)))
            .await
    }

    /// Polls the deployment status until `state` is `ready` and returns it. Fails (panics)
    /// with the last status when `timeout` passes, at once when the state is `failed`,
    /// `superseded` or `stopped` (use [`V2::deployment_status`] to look at those), and on any
    /// answer other than 200 or 503 (a 503 is retried: no quorum yet, or a stub).
    pub async fn wait_ready(&self, deployment_id: &str, timeout: Duration) -> Value {
        let start = Instant::now();
        loop {
            let r = self.deployment_status(deployment_id).await;
            match (r.status, r.json["state"].as_str()) {
                (200, Some("ready")) => return r.json,
                (200, Some(s @ ("failed" | "superseded" | "stopped"))) => {
                    panic!("deployment {deployment_id} is {s}: {}", r.summary())
                }
                (200 | 503, _) => {}
                _ => panic!("waiting for deployment {deployment_id}: {}", r.summary()),
            }
            if start.elapsed() > timeout {
                panic!(
                    "deployment {deployment_id} not ready after {timeout:?}; last status: {}",
                    r.summary()
                );
            }
            tokio::time::sleep(Duration::from_millis(200)).await;
        }
    }

    /// `GET /v2/apps/{id}/status` (v2.md §9 `AppStatus`).
    pub async fn app_status(&self, app_id: &str) -> Resp {
        self.get(&format!("/v2/apps/{}/status", enc(app_id))).await
    }

    /// Every pod of `GET /v2/apps/{id}/pods` (panics on a non-2xx page).
    pub async fn pods(&self, app_id: &str) -> Vec<Value> {
        self.list_all(&format!("/v2/apps/{}/pods", enc(app_id)), &[])
            .await
    }

    /// `GET /v2/cluster/status` (v2.md §9 `ClusterStatus`; `revision` is the cluster revision).
    pub async fn cluster_status(&self) -> Resp {
        self.get("/v2/cluster/status").await
    }

    /// The cluster revision now (panics unless `cluster_status` answers).
    pub async fn revision(&self) -> u64 {
        self.cluster_status().await.ok()["revision"]
            .as_u64()
            .expect("cluster status has a numeric revision")
    }

    /// Events with `id > cursor` (page mode, every page), optionally only `types` (exact types
    /// or `prefix.*`). Ascending `id` (v2.md §12, §13.1). Panics on a non-2xx page.
    pub async fn events_after(&self, cursor: u64, types: &[&str]) -> Vec<Value> {
        let cursor = cursor.to_string();
        let types = types.join(",");
        let mut q: Vec<(&str, &str)> = vec![("cursor", &cursor)];
        if !types.is_empty() {
            q.push(("types", &types));
        }
        self.list_all("/v2/events", &q).await
    }
}

// ───────────────────────────── per-area helpers ─────────────────────────────
//
// Each later tester adds its own area helpers BELOW, in a section opened by
// `// --- <area> ---` (secrets, crons, volumes, machines, ...), as `impl V2 { ... }` or free
// functions. Leave everything above as it is.
