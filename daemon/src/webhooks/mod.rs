//! Owner: F. Plan: Protocol rules ("Events and webhooks"), Scope (should-ship: cluster
//! webhooks), Tests T6 (signed, retried with backoff, at least once across a leader kill).
//! Spec: `archive/design-review-2026-12-07:specs/webhook/` (W01–W06).
//!
//! Cluster webhooks: one committed cursor each (`AckWebhook`), delivered by the leader's
//! [`DeliveryTask`]. Daemon webhooks: cursor in `local.db`, delivered by their own daemon.
//! Requests are signed `X-NCA-Signature: t=<ts>,v1=<hex HMAC-SHA256(secret, "<ts>.<body>")>`
//! with `ring::hmac`. HTTPS through `tokio-rustls` with the native roots.
//!
//! Delivery is stop-and-wait per webhook: the worker sends the event after the committed
//! cursor, and sends the next one only after the `AckWebhook` covering it committed. A
//! failed send is retried with exponential backoff; after [`MAX_ATTEMPTS`] the event is
//! dead-lettered, and the dead letter is committed in the same `AckWebhook` entry as the
//! cursor that passes it (`CursorNeverSkips`, `DeadLetterRecorded`). The event id sent is
//! its sequence number, the same on every attempt (`StableEventId`). Acks go through
//! `LeaderContext::propose`, which fails once the term is over, and `apply` keeps the
//! larger cursor, so a deposed leader cannot move a cursor back (`CursorMonotonic`).

use crate::Result;
use crate::error::Error;
use crate::types::*;
use axum::body::Bytes;
use std::collections::HashMap;
use std::sync::{Arc, OnceLock};
use std::time::{Duration, Instant};

mod cluster;
pub(crate) mod target;

/// Attempts per event before it is dead-lettered (W05: one poison event never blocks the
/// webhook).
pub const MAX_ATTEMPTS: u32 = 10;
/// Events one webhook may advance per tick (keeps one busy webhook from starving others).
const EVENTS_PER_TICK: usize = 64;

/// The signature header value.
pub fn sign(secret: &[u8], ts: Millis, body: &[u8]) -> String {
    let key = ring::hmac::Key::new(ring::hmac::HMAC_SHA256, secret);
    let mut ctx = ring::hmac::Context::with_key(&key);
    ctx.update(ts.to_string().as_bytes());
    ctx.update(b".");
    ctx.update(body);
    format!("t={ts},v1={}", hex::encode(ctx.sign().as_ref()))
}

fn native_tls() -> Result<Arc<rustls::ClientConfig>> {
    static CFG: OnceLock<std::result::Result<Arc<rustls::ClientConfig>, String>> = OnceLock::new();
    CFG.get_or_init(|| {
        let mut roots = rustls::RootCertStore::empty();
        for cert in rustls_native_certs::load_native_certs().certs {
            let _ = roots.add(cert);
        }
        rustls::ClientConfig::builder_with_provider(Arc::new(
            rustls::crypto::ring::default_provider(),
        ))
        .with_safe_default_protocol_versions()
        .map(|b| Arc::new(b.with_root_certificates(roots).with_no_client_auth()))
        .map_err(|e| e.to_string())
    })
    .clone()
    .map_err(Error::internal)
}

/// The wire form of an event in a delivery.
pub fn event_json(e: &Event) -> serde_json::Value {
    serde_json::json!({
        "id": e.seq, "seq": e.seq, "cursor": e.seq, "type": e.event_type,
        "ts": e.ts, "timestamp": e.ts, "data": e.data,
    })
}

/// One delivery attempt: POSTs `events` (JSON array) to `url`. Returns the HTTP status.
pub async fn deliver(
    url: &str,
    secret: Option<&[u8]>,
    events: &[Event],
    timeout: Duration,
) -> Result<u16> {
    let response = delivery_response(url, secret, events, timeout, None).await?;
    let (status, _) = crate::api::http::collect(response, timeout).await?;
    Ok(status.as_u16())
}

/// [`deliver`] for a daemon-local webhook: the address the host resolves to must pass
/// `targets` ([`target::local_policy`]), and the request goes to that very address.
async fn deliver_local(
    url: &str,
    secret: Option<&[u8]>,
    events: &[Event],
    timeout: Duration,
    targets: &crate::v2::validate::webhook::TargetPolicy,
) -> Result<u16> {
    let response = delivery_response(url, secret, events, timeout, Some(targets)).await?;
    let (status, _) = crate::api::http::collect(response, timeout).await?;
    Ok(status.as_u16())
}

/// [`deliver_test`] for a daemon-local webhook (`POST /v2/local/webhooks/{name}:test`).
pub(crate) async fn deliver_local_test(
    url: &str,
    secret: Option<&[u8]>,
    event: &Event,
    timeout: Duration,
    targets: &crate::v2::validate::webhook::TargetPolicy,
) -> Result<u16> {
    let response = delivery_response(
        url,
        secret,
        std::slice::from_ref(event),
        timeout,
        Some(targets),
    )
    .await?;
    Ok(response.status().as_u16())
}

async fn delivery_response(
    url: &str,
    secret: Option<&[u8]>,
    events: &[Event],
    timeout: Duration,
    targets: Option<&crate::v2::validate::webhook::TargetPolicy>,
) -> Result<axum::http::Response<hyper::body::Incoming>> {
    let uri: axum::http::Uri = url
        .parse()
        .map_err(|_| Error::invalid("webhook url is not a URL"))?;
    let https = match uri.scheme_str() {
        Some("https") => true,
        Some("http") => false,
        _ => return Err(Error::invalid("webhook url must be http or https")),
    };
    let host = uri
        .host()
        .ok_or_else(|| Error::invalid("webhook url has no host"))?
        .trim_start_matches('[')
        .trim_end_matches(']')
        .to_string();
    let port = uri.port_u16().unwrap_or(if https { 443 } else { 80 });
    let path = uri
        .path_and_query()
        .map(|p| p.as_str().to_string())
        .unwrap_or_else(|| "/".into());
    let mut resolved =
        tokio::time::timeout(timeout, tokio::net::lookup_host((host.as_str(), port)))
            .await
            .map_err(|_| Error::unavailable("webhook host lookup timed out"))?
            .map_err(|e| Error::unavailable(format!("webhook host lookup: {e}")))?;
    let addr = match targets {
        Some(targets) => target::pick(targets, Receiver::Webhook, &host, resolved)?,
        None => resolved
            .next()
            .ok_or_else(|| Error::unavailable("webhook host has no address"))?,
    };
    let body = serde_json::to_vec(&events.iter().map(event_json).collect::<Vec<_>>())
        .map_err(Error::internal)?;
    let ts = now_ms();
    let ids = events
        .iter()
        .map(|e| e.seq.to_string())
        .collect::<Vec<_>>()
        .join(",");
    let host_header = match uri.port_u16() {
        Some(p) => format!("{host}:{p}"),
        None => host.clone(),
    };
    let mut b = axum::http::Request::builder()
        .method("POST")
        .uri(path)
        .header("host", host_header)
        .header("content-type", "application/json")
        .header("user-agent", format!("nca/{}", crate::VERSION))
        .header("x-nca-event-id", ids);
    if let Some(s) = secret {
        b = b.header("x-nca-signature", sign(s, ts, &body));
    }
    let req = b
        .body(http_body_util::Full::new(Bytes::from(body)))
        .map_err(|e| Error::invalid(format!("webhook request: {e}")))?;
    let tls = if https {
        let name = rustls::pki_types::ServerName::try_from(host.clone())
            .map_err(|_| Error::invalid("webhook host is not a valid TLS name"))?;
        Some((native_tls()?, name))
    } else {
        None
    };
    crate::api::http::send(addr, tls, req, timeout).await
}

// ───────────────────────────── 1.1.0 cluster delivery (v2.md §14) ─────────────────────────────

/// TLS for cluster webhooks: the system roots plus `NodeConfig.extra_webhook_roots` (PEM
/// files), built once per distinct root list. A root file that cannot be read fails the
/// attempt (and is read again on the next one); it is never skipped silently.
pub(crate) fn cluster_tls(extra: &[std::path::PathBuf]) -> Result<Arc<rustls::ClientConfig>> {
    use rustls::pki_types::{CertificateDer, pem::PemObject};
    type Cache = std::sync::Mutex<HashMap<Vec<std::path::PathBuf>, Arc<rustls::ClientConfig>>>;
    static CACHE: OnceLock<Cache> = OnceLock::new();
    let cache = CACHE.get_or_init(Default::default);
    if let Some(cfg) = cache.lock().ok().and_then(|c| c.get(extra).cloned()) {
        return Ok(cfg);
    }
    let mut roots = rustls::RootCertStore::empty();
    for cert in rustls_native_certs::load_native_certs().certs {
        let _ = roots.add(cert);
    }
    for path in extra {
        let certs = CertificateDer::pem_file_iter(path)
            .and_then(|it| it.collect::<std::result::Result<Vec<_>, _>>())
            .map_err(|e| {
                Error::unavailable(format!(
                    "extra webhook root {} cannot be read: {e}",
                    path.display()
                ))
            })?;
        if certs.is_empty() {
            return Err(Error::unavailable(format!(
                "extra webhook root {} holds no certificate",
                path.display()
            )));
        }
        for cert in certs {
            roots.add(cert).map_err(|e| {
                Error::unavailable(format!(
                    "extra webhook root {} is not a usable CA certificate: {e}",
                    path.display()
                ))
            })?;
        }
    }
    let cfg = rustls::ClientConfig::builder_with_provider(Arc::new(
        rustls::crypto::ring::default_provider(),
    ))
    .with_safe_default_protocol_versions()
    .map(|b| Arc::new(b.with_root_certificates(roots).with_no_client_auth()))
    .map_err(|e| Error::internal(e.to_string()))?;
    if let Ok(mut c) = cache.lock() {
        c.insert(extra.to_vec(), cfg.clone());
    }
    Ok(cfg)
}

/// One HTTPS `POST` of one event to a cluster webhook (v2.md §14): the §12.1 envelope as the
/// body, `X-NCA-Event-Id`, `X-NCA-Delivery-Id` and, with a secret, `X-NCA-Signature:
/// t=<ms>,v1=<hex HMAC-SHA256(secret, "<t>.<body>")>`. Answers the status of the final
/// response head, which must arrive within `cfg.webhook_timeout`; redirects are not followed
/// (a 3xx is just a status). Plain `http://` is refused: cluster webhooks are HTTPS only
/// (DECISIONS 7). The host is resolved and the request goes to the first resolved address
/// `targets` allows (`target::pick`); when it allows none, nothing is sent and the attempt
/// fails saying why (SEC-040). Errors name the address, never the URL path or query (they can
/// carry a receiver's token) and never the secret.
pub(crate) async fn deliver_event(
    cfg: &crate::NodeConfig,
    targets: &crate::v2::validate::webhook::TargetPolicy,
    url: &str,
    secret: Option<&[u8]>,
    event: &crate::v2::wire::Event,
    delivery_id: &str,
) -> Result<u16> {
    let body = serde_json::to_vec(event).map_err(Error::internal)?;
    let event_id = event.id.to_string();
    post_signed(
        cfg,
        targets,
        url,
        secret,
        body,
        &[
            ("x-nca-event-id", event_id.as_str()),
            ("x-nca-delivery-id", delivery_id),
        ],
    )
    .await
}

/// One HTTPS `POST` of `body` (JSON) to `url` under the cluster webhooks' rules: the target
/// policy (`target::pick`), the trust roots (`cluster_tls`), `webhook_timeout`, and
/// `X-NCA-Signature` over the body at the time of the attempt when `secret` is given.
/// Answers the response status. Shared by event delivery and (1.2.3) usage delivery
/// (`usage::deliver`).
pub(crate) async fn post_signed(
    cfg: &crate::NodeConfig,
    targets: &crate::v2::validate::webhook::TargetPolicy,
    url: &str,
    secret: Option<&[u8]>,
    body: Vec<u8>,
    headers: &[(&str, &str)],
) -> Result<u16> {
    let request = Post {
        to: Receiver::Webhook,
        url,
        secret,
        body,
        headers,
        timeout: cfg.webhook_timeout,
    };
    Ok(post(cfg, targets, request).await?.status().as_u16())
}

/// `"503 Service Unavailable"`.
pub(crate) fn status_text(status: u16) -> String {
    let reason = axum::http::StatusCode::from_u16(status)
        .ok()
        .and_then(|s| s.canonical_reason());
    match reason {
        Some(r) => format!("{status} {r}"),
        None => status.to_string(),
    }
}

/// The largest answer [`post_json`] reads.
const JSON_ANSWER_LIMIT: usize = 8 << 20;

/// What [`post_json`] got back.
pub(crate) struct JsonAnswer {
    pub status: u16,
    pub body: Bytes,
    /// When the head of the answer arrived (`link::clock::boot_ms`).
    pub at: Millis,
}

/// (1.2.5) One HTTPS `POST` of `body` (JSON) to the website of a cluster link, under the same
/// target policy, trust roots and connector as [`post_signed`]: the answer, its body at most
/// 8 MiB. `bearer` is the link's key; without one no `Authorization` is sent.
/// `timeout` bounds the whole exchange, so it includes the time the website holds the call.
/// Redirects are not followed: a 3xx is just a status, and the key goes to no other host.
/// Errors name the host or the address, never the path, the query, the key or the body.
pub(crate) async fn post_json(
    cfg: &crate::NodeConfig,
    targets: &crate::v2::validate::webhook::TargetPolicy,
    url: &str,
    bearer: Option<&str>,
    body: Vec<u8>,
    timeout: Duration,
) -> Result<JsonAnswer> {
    use http_body_util::{BodyExt, Limited};
    let started = Instant::now();
    let authorization = bearer.map(|key| format!("Bearer {key}"));
    let headers: Vec<(&str, &str)> = authorization
        .iter()
        .map(|value| ("authorization", value.as_str()))
        .collect();
    let request = Post {
        to: Receiver::Website,
        url,
        secret: None,
        body,
        headers: &headers,
        timeout,
    };
    let response = post(cfg, targets, request).await?;
    let at = crate::link::clock::boot_ms();
    let status = response.status().as_u16();
    let answer = tokio::time::timeout(
        timeout.saturating_sub(started.elapsed()),
        Limited::new(response.into_body(), JSON_ANSWER_LIMIT).collect(),
    )
    .await
    .map_err(|_| Error::unavailable(format!("the answer did not end within {timeout:?}")))?
    .map_err(|e| {
        Error::unavailable(if e.is::<http_body_util::LengthLimitError>() {
            format!("its answer is larger than {} MiB", JSON_ANSWER_LIMIT >> 20)
        } else {
            format!("the answer could not be read: {e}")
        })
    })?;
    Ok(JsonAnswer {
        status,
        body: answer.to_bytes(),
        at,
    })
}

/// Who a request goes to, as its errors name it.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Receiver {
    Webhook,
    /// (1.2.5) The website of a cluster link.
    Website,
}

impl std::fmt::Display for Receiver {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(match self {
            Receiver::Webhook => "webhook",
            Receiver::Website => "website",
        })
    }
}

/// The request of [`post_signed`] and [`post_json`].
struct Post<'a> {
    to: Receiver,
    url: &'a str,
    secret: Option<&'a [u8]>,
    body: Vec<u8>,
    headers: &'a [(&'a str, &'a str)],
    timeout: Duration,
}

/// Sends `request`: the response once its head arrived, within its timeout.
async fn post(
    cfg: &crate::NodeConfig,
    targets: &crate::v2::validate::webhook::TargetPolicy,
    request: Post<'_>,
) -> Result<axum::http::Response<hyper::body::Incoming>> {
    let Post {
        to,
        url,
        secret,
        body,
        headers,
        timeout,
    } = request;
    let uri: axum::http::Uri = url
        .parse()
        .map_err(|_| Error::invalid(format!("{to} url is not a URL")))?;
    if uri.scheme_str() != Some("https") {
        return Err(Error::invalid(format!(
            "a cluster {to} is HTTPS only; the url must start with https://"
        )));
    }
    let host = uri
        .host()
        .ok_or_else(|| Error::invalid(format!("{to} url has no host")))?
        .trim_start_matches('[')
        .trim_end_matches(']')
        .to_string();
    let port = uri.port_u16().unwrap_or(443);
    let path = uri
        .path_and_query()
        .map(|p| p.as_str().to_string())
        .unwrap_or_else(|| "/".into());
    let host_header = match uri.port_u16() {
        Some(p) if host.contains(':') => format!("[{host}]:{p}"),
        Some(p) => format!("{host}:{p}"),
        None if host.contains(':') => format!("[{host}]"),
        None => host.clone(),
    };
    let name = rustls::pki_types::ServerName::try_from(host.clone())
        .map_err(|_| Error::invalid(format!("{to} host is not a valid TLS name")))?;
    let tls = cluster_tls(&cfg.extra_webhook_roots)?;
    let started = Instant::now();
    let resolved = tokio::time::timeout(timeout, tokio::net::lookup_host((host.as_str(), port)))
        .await
        .map_err(|_| Error::unavailable(format!("{to} host lookup timed out")))?
        .map_err(|e| Error::unavailable(format!("{to} host lookup failed: {e}")))?;
    let addr = target::pick(targets, to, &host, resolved)?;
    let mut b = axum::http::Request::builder()
        .method("POST")
        .uri(path)
        .header("host", host_header)
        .header("content-type", "application/json")
        .header("user-agent", format!("nca/{}", crate::VERSION));
    for (k, v) in headers {
        b = b.header(*k, *v);
    }
    if let Some(s) = secret {
        b = b.header("x-nca-signature", sign(s, now_ms(), &body));
    }
    let req = b
        .body(http_body_util::Full::new(Bytes::from(body)))
        .map_err(|e| Error::invalid(format!("{to} request: {e}")))?;
    let left = timeout.saturating_sub(started.elapsed());
    tokio::time::timeout(
        left,
        crate::api::http::send(addr, Some((tls, name)), req, left),
    )
    .await
    .map_err(|_| Error::unavailable(format!("{addr} did not answer within {timeout:?}")))?
}

/// The `webhook.test` event of `:test` (v2.md §12.2): never committed, so its `id` and
/// `cursor` are 0.
pub(crate) fn test_event(cluster_id: &str, webhook: &str) -> crate::v2::wire::Event {
    crate::v2::wire::Event {
        id: 0,
        cursor: 0,
        event_type: event_type::WEBHOOK_TEST.to_string(),
        timestamp: now_ms(),
        cluster_id: cluster_id.to_string(),
        app_id: None,
        machine_id: None,
        data: serde_json::json!({ "webhook": webhook }),
    }
}

/// The delivery ID of `(webhook, event)` (v2.md §9: `"<webhook>:<event_id>"`).
pub(crate) fn delivery_id(webhook: &str, event: u64) -> String {
    format!("{webhook}:{event}")
}

fn backoff(cfg: &crate::NodeConfig, attempts: u32) -> Duration {
    let base = cfg.webhook_backoff_min.max(Duration::from_millis(1));
    let exp = base.saturating_mul(1u32 << attempts.saturating_sub(1).min(20));
    let d = exp.min(cfg.webhook_backoff_max.max(base));
    // +-10 % jitter from a random uuid.
    let r = (uuid::Uuid::new_v4().as_u128() % 201) as i64 - 100; // -100..=100
    let ms = d.as_millis() as i64;
    Duration::from_millis((ms + ms * r / 1000).max(1) as u64)
}

/// The cluster data key from the leader's `local.db` (`identity.data_key`: 32 raw bytes,
/// or their base64).
pub fn local_data_key(local: &crate::local::LocalHandle) -> Result<crate::auth::DataKey> {
    use base64::Engine;
    let raw = local
        .get("data_key")?
        .ok_or_else(|| Error::unavailable("no data key in local.db"))?;
    let bytes = if raw.len() == 32 {
        raw
    } else {
        base64::engine::general_purpose::STANDARD
            .decode(String::from_utf8_lossy(&raw).trim())
            .map_err(|_| Error::internal("data key in local.db is malformed"))?
    };
    let key: [u8; 32] = bytes
        .try_into()
        .map_err(|_| Error::internal("data key in local.db is not 32 bytes"))?;
    Ok(crate::auth::DataKey(key))
}

/// The opened signing secret of a cluster webhook (a cluster secret named by the spec).
pub fn cluster_secret(
    state: &crate::state::StateReader,
    key: &crate::auth::DataKey,
    w: &Webhook,
) -> Result<Option<Vec<u8>>> {
    let Some(r) = &w.secret else {
        return Ok(None);
    };
    let s = state
        .secret(&r.secret)?
        .ok_or_else(|| Error::not_found(format!("webhook secret {:?} not found", r.secret)))?;
    Ok(Some(key.open(&s.ciphertext)?))
}

/// A daemon webhook's secret is kept in `local.db` (root only) as the literal value.
pub fn daemon_secret(w: &Webhook) -> Option<Vec<u8>> {
    w.secret.as_ref().map(|s| s.secret.as_bytes().to_vec())
}

/// A webhook without its secret, for API answers.
pub fn public_json(w: &Webhook) -> serde_json::Value {
    let secret = match (&w.scope, &w.secret) {
        (_, None) => serde_json::Value::Null,
        (WebhookScope::Daemon, Some(_)) => serde_json::json!("(set)"),
        (WebhookScope::Cluster, Some(s)) => serde_json::json!({"secret": s.secret}),
    };
    serde_json::json!({
        "name": w.name, "url": w.url, "events": w.events, "scope": w.scope, "secret": secret,
    })
}

/// Event types a webhook is never sent (its own bookkeeping).
fn deliverable(types: &[String]) -> Vec<String> {
    types.to_vec()
}

// ───────────────────────────── delivery records ─────────────────────────────

const TEST_OUTCOME_UNKNOWN: &str = "test delivery outcome unknown";

/// Admits one synthetic attempt before contacting the receiver. Its zero event sequence
/// never belongs to either event log. No delivery worker picks up this history row.
pub(crate) fn admit_test(
    local: &crate::local::LocalHandle,
    webhook: &str,
    daemon_scope: bool,
) -> Result<i64> {
    let c = local
        .conn
        .lock()
        .map_err(|_| Error::internal("local.db lock poisoned"))?;
    let scope = if daemon_scope { "daemon" } else { "cluster" };
    let id = c.query_row(
        "INSERT INTO delivery (webhook, scope, event_seq, attempt, status, error, at)
         VALUES (?1, ?2, 0, 1, NULL, ?3, ?4) RETURNING id",
        rusqlite::params![webhook, scope, TEST_OUTCOME_UNKNOWN, now_ms()],
        |r| r.get(0),
    )?;
    trim_attempts(&c, webhook);
    Ok(id)
}

/// Finalizes the admitted row. If the process stops first, the history retains the
/// unknown outcome and neither the normal worker nor startup sends it again.
pub(crate) fn finish_test(
    local: &crate::local::LocalHandle,
    id: i64,
    result: &Result<u16>,
) -> Result<()> {
    let c = local
        .conn
        .lock()
        .map_err(|_| Error::internal("local.db lock poisoned"))?;
    let (status, error) = match result {
        Ok(code) => (Some(*code), None),
        Err(e) => (None, Some(e.message.as_str())),
    };
    c.execute(
        "UPDATE delivery SET status = ?2, error = ?3
         WHERE id = ?1 AND event_seq = 0 AND error = ?4",
        rusqlite::params![id, status, error, TEST_OUTCOME_UNKNOWN],
    )?;
    Ok(())
}

fn trim_attempts(c: &rusqlite::Connection, webhook: &str) {
    // Keep the attempt log bounded per webhook.
    let _ = c.execute(
        "DELETE FROM delivery WHERE webhook = ?1 AND id <= (
            SELECT id FROM delivery WHERE webhook = ?1 ORDER BY id DESC LIMIT 1 OFFSET 1000)",
        [webhook],
    );
}

fn record_attempt(
    local: &crate::local::LocalHandle,
    webhook: &str,
    scope: &str,
    seq: u64,
    attempt: u32,
    status: Option<u16>,
    error: Option<&str>,
) {
    let res = local.conn.lock().map_err(|_| ()).and_then(|c| {
        c.execute(
            "INSERT INTO delivery (webhook, scope, event_seq, attempt, status, error, at)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7)",
            rusqlite::params![webhook, scope, seq as i64, attempt, status, error, now_ms()],
        )
        .map_err(|_| ())
    });
    if res.is_err() {
        tracing::warn!(webhook, "could not record a delivery attempt");
    }
    if let Ok(c) = local.conn.lock() {
        trim_attempts(&c, webhook);
    }
}

/// Recent delivery attempts of a webhook, newest first (this daemon's records).
pub fn deliveries(
    local: &crate::local::LocalHandle,
    webhook: &str,
    limit: u32,
) -> Result<Vec<serde_json::Value>> {
    read_deliveries(local, webhook, None, limit, None)
}

/// The delivery attempts of the daemon-local webhook `webhook` (`scope = daemon`), newest
/// first: a cluster webhook of the same name, whose attempts this machine recorded while it
/// led, is not mixed in.
pub(crate) fn daemon_delivery_page(
    local: &crate::local::LocalHandle,
    webhook: &str,
    request: &PageRequest,
) -> Result<Page<serde_json::Value>> {
    scoped_delivery_page(local, webhook, Some("daemon"), request)
}

fn scoped_delivery_page(
    local: &crate::local::LocalHandle,
    webhook: &str,
    scope: Option<&str>,
    request: &PageRequest,
) -> Result<Page<serde_json::Value>> {
    let limit = request.limit.unwrap_or(100).clamp(1, 1000);
    let before = request
        .page_token
        .as_ref()
        .map(|cursor| {
            cursor
                .parse::<i64>()
                .map_err(|_| Error::invalid("bad delivery page_token"))
        })
        .transpose()?;
    let mut items = read_deliveries(local, webhook, scope, limit + 1, before)?;
    let next_page_token = if items.len() > limit as usize {
        items.truncate(limit as usize);
        items
            .last()
            .and_then(|row| row["id"].as_i64())
            .map(|id| id.to_string())
    } else {
        None
    };
    Ok(Page {
        items,
        next_page_token,
    })
}

fn read_deliveries(
    local: &crate::local::LocalHandle,
    webhook: &str,
    scope: Option<&str>,
    limit: u32,
    before: Option<i64>,
) -> Result<Vec<serde_json::Value>> {
    let c = local
        .conn
        .lock()
        .map_err(|_| Error::internal("local.db lock poisoned"))?;
    let mut stmt = c.prepare_cached(
        "SELECT id, scope, event_seq, attempt, status, error, at FROM delivery
         WHERE webhook = ?1 AND (?2 IS NULL OR id < ?2) AND (?4 IS NULL OR scope = ?4)
         ORDER BY id DESC LIMIT ?3",
    )?;
    let params = rusqlite::params![webhook, before, limit.max(1) as i64, scope];
    let rows = stmt.query_map(params, |r| {
        Ok(serde_json::json!({
            "id": r.get::<_, i64>(0)?,
            "scope": r.get::<_, String>(1)?,
            "event": r.get::<_, i64>(2)?,
            "attempt": r.get::<_, i64>(3)?,
            "status": r.get::<_, Option<i64>>(4)?,
            "error": r.get::<_, Option<String>>(5)?,
            "at": r.get::<_, i64>(6)?,
            "dead_letter": r.get::<_, Option<String>>(5)?.is_some_and(|e| e.starts_with("dead letter")),
        }))
    })?;
    let mut out = Vec::new();
    for r in rows {
        out.push(r?);
    }
    Ok(out)
}

// ───────────────────────────── cluster delivery (leader) ─────────────────────────────

/// Retry state of the event a webhook is stuck on (leader memory, reset every term).
struct Pending {
    seq: u64,
    attempts: u32,
    next_at: Instant,
    last_error: String,
}

/// Leader task delivering cluster webhooks.
#[derive(Default)]
pub struct DeliveryTask {
    pending: HashMap<String, Pending>,
    cluster: cluster::ClusterDelivery,
}

impl DeliveryTask {
    pub fn new() -> DeliveryTask {
        DeliveryTask::default()
    }
}

fn cluster_webhooks(state: &crate::state::StateReader) -> Result<Vec<Webhook>> {
    let mut out = Vec::new();
    let mut page = PageRequest {
        limit: Some(1_000),
        page_token: None,
    };
    loop {
        let p = state.resources(Kind::Webhook, None, &page)?;
        for row in p.items {
            match serde_json::from_value::<Webhook>(row.spec) {
                Ok(w) if w.scope == WebhookScope::Cluster => out.push(w),
                Ok(_) => {}
                Err(e) => tracing::warn!(webhook = %row.name, error = %e, "bad stored webhook"),
            }
        }
        match p.next_page_token {
            Some(t) => page.page_token = Some(t),
            None => break,
        }
    }
    Ok(out)
}

#[async_trait::async_trait]
impl crate::leader::LeaderTask for DeliveryTask {
    fn name(&self) -> &'static str {
        "webhook-delivery"
    }

    fn interval(&self, cfg: &crate::NodeConfig) -> Duration {
        cfg.webhook_backoff_min
            .clamp(Duration::from_millis(50), Duration::from_millis(100))
    }

    async fn start_term(&mut self, _ctx: &crate::leader::LeaderContext) -> Result<()> {
        self.pending.clear();
        Ok(())
    }

    async fn tick(&mut self, ctx: &crate::leader::LeaderContext) -> Result<()> {
        if ctx.state.webhook_protocol_active()? {
            return self.cluster.tick(ctx).await;
        }
        let hooks = cluster_webhooks(&ctx.state)?;
        if hooks.is_empty() {
            self.pending.clear();
            return Ok(());
        }
        self.pending
            .retain(|n, _| hooks.iter().any(|w| &w.name == n));
        let key = local_data_key(&ctx.local);
        for w in hooks {
            if let Err(e) = self.deliver_one(ctx, &w, key.as_ref().ok()).await {
                tracing::warn!(webhook = %w.name, error = %e, "webhook delivery pass failed");
            }
        }
        Ok(())
    }
}

impl DeliveryTask {
    async fn deliver_one(
        &mut self,
        ctx: &crate::leader::LeaderContext,
        w: &Webhook,
        key: Option<&crate::auth::DataKey>,
    ) -> Result<()> {
        let log = &ctx.events;
        let types = deliverable(&w.events);
        let cursors = ctx.state.webhook_cursors()?;
        let Some(&cursor) = cursors.get(&w.name) else {
            // First sight: commit a cursor at the start of the kept log, so trimming
            // accounts for this webhook from now on and every kept event is delivered.
            let oldest = log.scan(0, &[], 1)?.0.first().map(|e| e.seq).unwrap_or(1);
            ack(ctx, &w.name, oldest.saturating_sub(1), None).await?;
            return Ok(());
        };
        let secret = match (&w.secret, key) {
            (None, _) => None,
            (Some(_), Some(k)) => cluster_secret(&ctx.state, k, w)?,
            (Some(_), None) => {
                return Err(Error::unavailable("no data key to open the webhook secret"));
            }
        };
        let mut cursor = cursor;
        for _ in 0..EVENTS_PER_TICK {
            let (events, scanned) = log.scan(cursor, &types, 1)?;
            let Some(e) = events.into_iter().next() else {
                // Only unsubscribed events after the cursor: pass them.
                if scanned > cursor {
                    ack(ctx, &w.name, scanned, None).await?;
                }
                return Ok(());
            };
            let p = self.pending.entry(w.name.clone()).or_insert(Pending {
                seq: e.seq,
                attempts: 0,
                next_at: Instant::now(),
                last_error: String::new(),
            });
            if p.seq != e.seq {
                *p = Pending {
                    seq: e.seq,
                    attempts: 0,
                    next_at: Instant::now(),
                    last_error: String::new(),
                };
            }
            if Instant::now() < p.next_at {
                return Ok(());
            }
            p.attempts += 1;
            let attempt = p.attempts;
            let result = deliver(
                &w.url,
                secret.as_deref(),
                std::slice::from_ref(&e),
                ctx.cfg.webhook_timeout,
            )
            .await;
            let failure = match &result {
                Ok(s) if (200..300).contains(s) => None,
                Ok(s) => Some(format!("receiver answered {s}")),
                Err(err) => Some(err.message.clone()),
            };
            record_attempt(
                &ctx.local,
                &w.name,
                "cluster",
                e.seq,
                attempt,
                result.as_ref().ok().copied(),
                failure.as_deref(),
            );
            match failure {
                None => {
                    // Stop-and-wait: the next event goes out only once this ack committed.
                    ack(ctx, &w.name, e.seq, None).await?;
                    self.pending.remove(&w.name);
                    cursor = e.seq;
                }
                Some(err) if attempt >= MAX_ATTEMPTS => {
                    tracing::warn!(webhook = %w.name, seq = e.seq, attempts = attempt, "webhook event dead-lettered");
                    let dl = DeadLetter {
                        seq: e.seq,
                        attempts: attempt,
                        error: err.chars().take(512).collect(),
                    };
                    ack(ctx, &w.name, e.seq, Some(dl)).await?;
                    record_attempt(
                        &ctx.local,
                        &w.name,
                        "cluster",
                        e.seq,
                        attempt,
                        None,
                        Some("dead letter"),
                    );
                    self.pending.remove(&w.name);
                    cursor = e.seq;
                }
                Some(err) => {
                    let p = self.pending.get_mut(&w.name);
                    if let Some(p) = p {
                        p.next_at = Instant::now() + backoff(&ctx.cfg, attempt);
                        p.last_error = err;
                    }
                    return Ok(());
                }
            }
        }
        Ok(())
    }
}

/// Commits a webhook's cursor (and the dead letter it passes) as leader of this term.
async fn ack(
    ctx: &crate::leader::LeaderContext,
    webhook: &str,
    cursor: u64,
    dead_letter: Option<DeadLetter>,
) -> Result<()> {
    ctx.propose(Command::AckWebhook {
        webhook: webhook.to_string(),
        cursor,
        dead_letter,
    })
    .await??;
    Ok(())
}

// ───────────────────────────── daemon webhooks ─────────────────────────────

pub fn daemon_list(local: &crate::local::LocalHandle) -> Result<Vec<Webhook>> {
    let c = local
        .conn
        .lock()
        .map_err(|_| Error::internal("local.db lock poisoned"))?;
    let mut stmt = c.prepare_cached("SELECT spec FROM daemon_webhook ORDER BY name")?;
    let rows = stmt.query_map([], |r| r.get::<_, String>(0))?;
    let mut out = Vec::new();
    for r in rows {
        if let Ok(w) = serde_json::from_str::<Webhook>(&r?) {
            out.push(w);
        }
    }
    Ok(out)
}

pub fn daemon_get(local: &crate::local::LocalHandle, name: &str) -> Result<Option<Webhook>> {
    let c = local
        .conn
        .lock()
        .map_err(|_| Error::internal("local.db lock poisoned"))?;
    let spec: Option<String> = c
        .query_row(
            "SELECT spec FROM daemon_webhook WHERE name = ?1",
            [name],
            |r| r.get(0),
        )
        .map(Some)
        .or_else(|e| match e {
            rusqlite::Error::QueryReturnedNoRows => Ok(None),
            e => Err(e),
        })?;
    Ok(spec.and_then(|s| serde_json::from_str(&s).ok()))
}

/// Creates or replaces a daemon webhook. A new one starts after the newest local event.
pub fn daemon_put(local: &crate::local::LocalHandle, w: &Webhook) -> Result<()> {
    let spec = serde_json::to_string(w).map_err(Error::internal)?;
    let c = local
        .conn
        .lock()
        .map_err(|_| Error::internal("local.db lock poisoned"))?;
    c.execute(
        "INSERT INTO daemon_webhook (name, spec, cursor)
         VALUES (?1, ?2, (SELECT COALESCE(MAX(seq), 0) FROM local_event))
         ON CONFLICT (name) DO UPDATE SET spec = excluded.spec",
        rusqlite::params![w.name, spec],
    )?;
    Ok(())
}

pub fn daemon_delete(local: &crate::local::LocalHandle, name: &str) -> Result<()> {
    let c = local
        .conn
        .lock()
        .map_err(|_| Error::internal("local.db lock poisoned"))?;
    let n = c.execute("DELETE FROM daemon_webhook WHERE name = ?1", [name])?;
    if n == 0 {
        return Err(Error::not_found(format!("webhook {name:?} not found")));
    }
    Ok(())
}

fn daemon_cursor(local: &crate::local::LocalHandle, name: &str) -> Result<Option<u64>> {
    let c = local
        .conn
        .lock()
        .map_err(|_| Error::internal("local.db lock poisoned"))?;
    let v: Option<i64> = c
        .query_row(
            "SELECT cursor FROM daemon_webhook WHERE name = ?1",
            [name],
            |r| r.get(0),
        )
        .map(Some)
        .or_else(|e| match e {
            rusqlite::Error::QueryReturnedNoRows => Ok(None),
            e => Err(e),
        })?;
    Ok(v.map(|v| v as u64))
}

/// Moves a daemon webhook's cursor forward only; a dead letter is recorded in the same
/// transaction.
fn daemon_ack(
    local: &crate::local::LocalHandle,
    name: &str,
    cursor: u64,
    dead: Option<&DeadLetter>,
) -> Result<()> {
    let mut c = local
        .conn
        .lock()
        .map_err(|_| Error::internal("local.db lock poisoned"))?;
    let tx = c.transaction()?;
    tx.execute(
        "UPDATE daemon_webhook SET cursor = MAX(cursor, ?2) WHERE name = ?1",
        rusqlite::params![name, cursor as i64],
    )?;
    if let Some(d) = dead {
        tx.execute(
            "INSERT INTO delivery (webhook, scope, event_seq, attempt, status, error, at)
             VALUES (?1, 'daemon', ?2, ?3, NULL, ?4, ?5)",
            rusqlite::params![
                name,
                d.seq as i64,
                d.attempts,
                format!("dead letter: {}", d.error),
                now_ms()
            ],
        )?;
    }
    tx.commit()?;
    Ok(())
}

/// Trims daemon events past the retention, never past the lowest daemon webhook cursor and
/// never the newest event.
fn trim_local(local: &crate::local::LocalHandle, retention: Duration) -> Result<()> {
    let c = local
        .conn
        .lock()
        .map_err(|_| Error::internal("local.db lock poisoned"))?;
    let cutoff = now_ms().saturating_sub(i64::try_from(retention.as_millis()).unwrap_or(i64::MAX));
    c.execute(
        "DELETE FROM local_event WHERE ts < ?1
           AND seq < (SELECT MAX(seq) FROM local_event)
           AND seq <= COALESCE((SELECT MIN(cursor) FROM daemon_webhook), seq)",
        [cutoff],
    )?;
    Ok(())
}

/// Daemon-scope delivery loop (every daemon).
pub async fn run_daemon_webhooks(
    local: crate::local::LocalHandle,
    cfg: std::sync::Arc<crate::NodeConfig>,
    shutdown: tokio::sync::watch::Receiver<bool>,
) {
    let log = crate::events::EventLog {
        raft: None,
        state: None,
        local: local.clone(),
    };
    let mut pending: HashMap<String, Pending> = HashMap::new();
    let period = cfg
        .webhook_backoff_min
        .clamp(Duration::from_millis(50), Duration::from_secs(1));
    let mut last_trim = Instant::now();
    let stop = crate::api::http::wait_shutdown(shutdown);
    tokio::pin!(stop);
    loop {
        tokio::select! {
            _ = &mut stop => return,
            _ = tokio::time::sleep(period) => {}
        }
        if last_trim.elapsed() >= cfg.housekeeping_interval {
            last_trim = Instant::now();
            if let Err(e) = trim_local(&local, cfg.event_retention) {
                tracing::warn!(error = %e, "trimming daemon events failed");
            }
        }
        let hooks = match daemon_list(&local) {
            Ok(h) => h,
            Err(e) => {
                tracing::warn!(error = %e, "reading daemon webhooks failed");
                continue;
            }
        };
        pending.retain(|n, _| hooks.iter().any(|w| &w.name == n));
        for w in hooks {
            if let Err(e) = daemon_deliver_one(&local, &log, &cfg, &mut pending, &w).await {
                tracing::warn!(webhook = %w.name, error = %e, "daemon webhook delivery failed");
            }
        }
    }
}

async fn daemon_deliver_one(
    local: &crate::local::LocalHandle,
    log: &crate::events::EventLog,
    cfg: &crate::NodeConfig,
    pending: &mut HashMap<String, Pending>,
    w: &Webhook,
) -> Result<()> {
    let Some(mut cursor) = daemon_cursor(local, &w.name)? else {
        return Ok(());
    };
    let secret = daemon_secret(w);
    let types = deliverable(&w.events);
    let targets = target::local_policy(cfg);
    for _ in 0..EVENTS_PER_TICK {
        let (events, scanned) = match log.scan_local(cursor, &types, 1) {
            Ok(x) => x,
            Err(e) if e.code == crate::ErrorCode::NotFound => {
                // Trimmed past (cannot happen while trims respect cursors): resume at the
                // oldest kept event rather than stall forever, and say so.
                tracing::warn!(webhook = %w.name, "daemon webhook cursor older than the kept log");
                let oldest = log
                    .scan_local(0, &[], 1)?
                    .0
                    .first()
                    .map(|e| e.seq)
                    .unwrap_or(1);
                daemon_ack(local, &w.name, oldest.saturating_sub(1), None)?;
                return Ok(());
            }
            Err(e) => return Err(e),
        };
        let Some(e) = events.into_iter().next() else {
            if scanned > cursor {
                daemon_ack(local, &w.name, scanned, None)?;
            }
            return Ok(());
        };
        let p = pending.entry(w.name.clone()).or_insert(Pending {
            seq: e.seq,
            attempts: 0,
            next_at: Instant::now(),
            last_error: String::new(),
        });
        if p.seq != e.seq {
            *p = Pending {
                seq: e.seq,
                attempts: 0,
                next_at: Instant::now(),
                last_error: String::new(),
            };
        }
        if Instant::now() < p.next_at {
            return Ok(());
        }
        p.attempts += 1;
        let attempt = p.attempts;
        let result = deliver_local(
            &w.url,
            secret.as_deref(),
            std::slice::from_ref(&e),
            cfg.webhook_timeout,
            &targets,
        )
        .await;
        let failure = match &result {
            Ok(s) if (200..300).contains(s) => None,
            Ok(s) => Some(format!("receiver answered {s}")),
            Err(err) => Some(err.message.clone()),
        };
        record_attempt(
            local,
            &w.name,
            "daemon",
            e.seq,
            attempt,
            result.as_ref().ok().copied(),
            failure.as_deref(),
        );
        match failure {
            None => {
                daemon_ack(local, &w.name, e.seq, None)?;
                pending.remove(&w.name);
                cursor = e.seq;
            }
            Some(err) if attempt >= MAX_ATTEMPTS => {
                let dl = DeadLetter {
                    seq: e.seq,
                    attempts: attempt,
                    error: err.chars().take(512).collect(),
                };
                daemon_ack(local, &w.name, e.seq, Some(&dl))?;
                pending.remove(&w.name);
                cursor = e.seq;
            }
            Some(err) => {
                if let Some(p) = pending.get_mut(&w.name) {
                    p.next_at = Instant::now() + backoff(cfg, attempt);
                    p.last_error = err;
                }
                return Ok(());
            }
        }
    }
    Ok(())
}
