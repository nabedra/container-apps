//! Support for the tests of the usage webhook (records VUSE-001, VUSE-002 and VUSE-003 of
//! docs/testing/1.2.3/daemon/rubrics/usage_webhook.csv). Included by a test file with
//! `#[path = "support/usage_receiver.rs"] mod ur;` next to `mod support;`.
//!
//! What is here, in the order of the file:
//!
//! - [`UsageReceiver`]: an HTTPS receiver in the test process. The answer to each request is
//!   chosen by a script the test can replace while the cluster runs ([`Reply`]: a status, or the
//!   request is read and the connection is closed without an answer, each optionally delayed).
//!   It keeps every request in arrival order ([`Received`]: arrival number, time, headers, exact
//!   body bytes, what it answered) whatever it answered.
//! - Signatures: [`verify_signature`] recomputes `X-NCA-Signature` in Rust with `ring`
//!   (`t=<unix ms>,v1=<hex HMAC-SHA256(secret, "<t>.<raw body>")>`), independently of the daemon.
//! - Parsing and arithmetic over what arrived: [`Batch`] and [`Record`] ([`Batch::parse`]),
//!   [`unique_batches`] (deduplicated on batch `id`), [`id_body_conflicts`], [`sums_of`],
//!   [`sums_by_labels`], [`continuity_problems`], [`zero_usage_problems`]. A record series is keyed
//!   by `kind`, `resource_id` and `machine_labels` ([`Series`]): an app whose pods sit on
//!   machines with different machine labels gets parallel records by design, and a relabel of the
//!   workload (`labels`) stays inside one series.
//! - The oracle of VUSE-001: [`pod_lives`] reads the placement and stop of each pod from the
//!   event log (`pod.scheduled` to `pod.stopped`), [`expected`] turns them into the
//!   `pod_ms`, `cpu_reserved_core_ms` and `memory_reserved_mib_ms` of an app, [`check_sums`]
//!   compares them with what arrived within [`TOLERANCE_MS`] per pod interval.
//!
//! The daemons deliver to this receiver only when the test cluster trusts its certificate and may
//! send to loopback: build the receiver with `cw::trusted_acceptor()` and give the cluster the
//! `cw::hooks` tweak (both in `support/v2_connections_webhooks.rs`, included as `cw`).

#![allow(dead_code)]

use crate::support::Admin;
use bytes::Bytes;
use http_body_util::{BodyExt, Full};
use hyper_util::rt::TokioIo;
use nabedra_container_apps::types::now_ms;
use serde_json::Value;
use std::collections::{BTreeMap, BTreeSet};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

/// The tolerance of the record: milliseconds per pod interval.
pub const TOLERANCE_MS: i64 = 25;
pub const MIB: u64 = 1 << 20;

// ───────────────────────────── the receiver ─────────────────────────────

/// What the receiver did with a request.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Answered {
    /// It answered with this status.
    Status(u16),
    /// It read the request and closed the connection without an answer.
    Closed,
}

/// One request the receiver got, in arrival order.
#[derive(Clone, Debug)]
pub struct Received {
    /// Position among the receiver's requests (1-based).
    pub n: usize,
    /// How many requests, this one included, so far carried the same batch `id` (1 = first).
    pub attempt: usize,
    pub at: Instant,
    /// Wall clock at arrival, Unix ms.
    pub at_ms: i64,
    pub method: String,
    pub path: String,
    /// Lower-case header names.
    pub headers: Vec<(String, String)>,
    /// The exact body bytes.
    pub body: Vec<u8>,
    /// What it answered (set once the script has decided).
    pub answered: Option<Answered>,
}

impl Received {
    /// One header, by case-insensitive name.
    pub fn header(&self, name: &str) -> Option<&str> {
        let n = name.to_ascii_lowercase();
        self.headers
            .iter()
            .find(|(k, _)| *k == n)
            .map(|(_, v)| v.as_str())
    }

    /// The batch `id` in the body (`None` when the body is not a JSON object with a string `id`).
    pub fn batch_id(&self) -> Option<String> {
        batch_id_of(&self.body)
    }

    /// The `t` of `X-NCA-Signature`.
    pub fn signed_at(&self) -> Option<i64> {
        parse_signature(self.header("x-nca-signature")?)
            .ok()
            .map(|(t, _)| t)
    }

    /// Whether the signature verifies under `secret` now, with `max_skew_ms` of clock skew.
    pub fn verifies(&self, secret: &str, max_skew_ms: i64) -> Result<(), String> {
        verify_signature(
            &self.body,
            self.header("x-nca-signature"),
            secret,
            now_ms(),
            max_skew_ms,
        )
        .map(|_| ())
    }
}

fn batch_id_of(body: &[u8]) -> Option<String> {
    serde_json::from_slice::<Value>(body)
        .ok()?
        .get("id")?
        .as_str()
        .map(str::to_string)
}

/// What to do with a request.
#[derive(Clone, Debug)]
pub enum Action {
    /// Answer with this status (`200`, `500`, `503`, ...), no body.
    Status(u16),
    /// Read the request and close the connection without answering.
    Close,
}

/// The receiver's decision for one request, optionally after a delay.
#[derive(Clone, Debug)]
pub struct Reply {
    pub action: Action,
    pub delay: Duration,
}

impl Reply {
    pub fn status(status: u16) -> Reply {
        Reply {
            action: Action::Status(status),
            delay: Duration::ZERO,
        }
    }
    /// Reads the request and closes the connection without answering.
    pub fn close() -> Reply {
        Reply {
            action: Action::Close,
            delay: Duration::ZERO,
        }
    }
    /// The same decision taken `delay` after the request was read.
    pub fn after(mut self, delay: Duration) -> Reply {
        self.delay = delay;
        self
    }
}

/// The receiver's script: the request (its `n` and `attempt` are set) and the decision. It runs
/// once per request, outside any lock, and may read state the test changes.
pub type Script = Arc<dyn Fn(&Received) -> Reply + Send + Sync>;

struct St {
    reqs: Mutex<Vec<Received>>,
    script: Mutex<Script>,
    tls_errors: std::sync::atomic::AtomicUsize,
}

/// An HTTPS receiver on `127.0.0.1` in this process. Answers `200` until told otherwise.
pub struct UsageReceiver {
    /// `https://127.0.0.1:<port>/nca/usage`.
    pub url: String,
    pub port: u16,
    st: Arc<St>,
    task: tokio::task::JoinHandle<()>,
}

impl Drop for UsageReceiver {
    fn drop(&mut self) {
        self.task.abort();
    }
}

impl UsageReceiver {
    /// Starts the receiver with a certificate the daemons trust (`acceptor` is
    /// `cw::trusted_acceptor()`).
    pub async fn start(acceptor: tokio_rustls::TlsAcceptor) -> UsageReceiver {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind the usage receiver");
        let port = listener.local_addr().expect("receiver address").port();
        let st = Arc::new(St {
            reqs: Mutex::new(Vec::new()),
            script: Mutex::new(Arc::new(|_| Reply::status(200))),
            tls_errors: std::sync::atomic::AtomicUsize::new(0),
        });
        let shared = st.clone();
        let task = tokio::spawn(async move {
            let mut conns = tokio::task::JoinSet::new();
            loop {
                let Ok((tcp, _)) = listener.accept().await else {
                    continue;
                };
                conns.spawn(serve_connection(tcp, acceptor.clone(), shared.clone()));
                while conns.try_join_next().is_some() {}
            }
        });
        UsageReceiver {
            url: format!("https://127.0.0.1:{port}/nca/usage"),
            port,
            st,
            task,
        }
    }

    /// Replaces the script (takes effect for the next request).
    pub fn script(&self, f: impl Fn(&Received) -> Reply + Send + Sync + 'static) {
        *self.st.script.lock().unwrap() = Arc::new(f);
    }

    /// Answers every request with `status` from now on.
    pub fn answer(&self, status: u16) {
        self.script(move |_| Reply::status(status));
    }

    /// Reads every request and closes the connection without answering, from now on.
    pub fn close_without_answer(&self) {
        self.script(|_| Reply::close());
    }

    /// Replies by request number: `replies[n - 1]` for the n-th request from now on counted
    /// from the first request this call sees, then `then` for every later one.
    pub fn answer_sequence(&self, replies: Vec<Reply>, then: Reply) {
        let first = self.count() + 1;
        self.script(move |r| {
            r.n.checked_sub(first)
                .and_then(|i| replies.get(i).cloned())
                .unwrap_or_else(|| then.clone())
        });
    }

    /// Every request received so far, in arrival order.
    pub fn requests(&self) -> Vec<Received> {
        self.st.reqs.lock().unwrap().clone()
    }

    pub fn count(&self) -> usize {
        self.st.reqs.lock().unwrap().len()
    }

    /// Requests for the batch `id`, in arrival order.
    pub fn requests_of(&self, id: &str) -> Vec<Received> {
        self.requests()
            .into_iter()
            .filter(|r| r.batch_id().as_deref() == Some(id))
            .collect()
    }

    /// TLS handshakes that failed (a client that does not trust the certificate).
    pub fn tls_errors(&self) -> usize {
        self.st.tls_errors.load(std::sync::atomic::Ordering::SeqCst)
    }
}

async fn serve_connection(
    tcp: tokio::net::TcpStream,
    acceptor: tokio_rustls::TlsAcceptor,
    st: Arc<St>,
) {
    let tls = match acceptor.accept(tcp).await {
        Ok(t) => t,
        Err(_) => {
            st.tls_errors
                .fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            return;
        }
    };
    let cancel = Arc::new(tokio::sync::Notify::new());
    let on_cancel = cancel.clone();
    let svc = hyper::service::service_fn(move |req| {
        let st = st.clone();
        let cancel = cancel.clone();
        async move { Ok::<_, std::convert::Infallible>(serve(st, cancel, req).await) }
    });
    let conn = hyper::server::conn::http1::Builder::new().serve_connection(TokioIo::new(tls), svc);
    tokio::pin!(conn);
    tokio::select! {
        _ = &mut conn => {}
        // The script said close: dropping the connection closes the socket unanswered.
        _ = on_cancel.notified() => {}
    }
}

async fn serve(
    st: Arc<St>,
    cancel: Arc<tokio::sync::Notify>,
    req: hyper::Request<hyper::body::Incoming>,
) -> hyper::Response<Full<Bytes>> {
    let (parts, body) = req.into_parts();
    let body = body
        .collect()
        .await
        .map(|b| b.to_bytes().to_vec())
        .unwrap_or_default();
    let headers: Vec<(String, String)> = parts
        .headers
        .iter()
        .map(|(k, v)| {
            (
                k.as_str().to_ascii_lowercase(),
                v.to_str().unwrap_or("").to_string(),
            )
        })
        .collect();
    let id = batch_id_of(&body);
    let request = {
        let mut g = st.reqs.lock().unwrap();
        let attempt = match &id {
            Some(id) => {
                g.iter()
                    .filter(|r| r.batch_id().as_deref() == Some(id.as_str()))
                    .count()
                    + 1
            }
            None => 1,
        };
        let request = Received {
            n: g.len() + 1,
            attempt,
            at: Instant::now(),
            at_ms: now_ms(),
            method: parts.method.to_string(),
            path: parts.uri.path().to_string(),
            headers,
            body,
            answered: None,
        };
        g.push(request.clone());
        request
    };
    let script = st.script.lock().unwrap().clone();
    let reply = script(&request);
    if !reply.delay.is_zero() {
        tokio::time::sleep(reply.delay).await;
    }
    let answered = match reply.action {
        Action::Status(s) => Answered::Status(s),
        Action::Close => Answered::Closed,
    };
    if let Some(r) = st.reqs.lock().unwrap().get_mut(request.n - 1) {
        r.answered = Some(answered.clone());
    }
    match answered {
        Answered::Status(status) => hyper::Response::builder()
            .status(status)
            .body(Full::new(Bytes::new()))
            .expect("response"),
        Answered::Closed => {
            cancel.notify_one();
            std::future::pending().await
        }
    }
}

// ───────────────────────────── signatures ─────────────────────────────

/// Parses `t=<ms>,v1=<hex>[,v1=<hex>...]`: the time and the `v1` signatures.
pub fn parse_signature(header: &str) -> Result<(i64, Vec<String>), String> {
    let mut t: Option<i64> = None;
    let mut sigs = Vec::new();
    for part in header.split(',') {
        let part = part.trim();
        if part.is_empty() {
            continue;
        }
        let Some((name, value)) = part.split_once('=') else {
            return Err("the header is malformed".into());
        };
        let (name, value) = (name.trim(), value.trim());
        match name {
            "t" => {
                if t.is_some() || value.is_empty() || !value.bytes().all(|b| b.is_ascii_digit()) {
                    return Err("the timestamp is malformed".into());
                }
                t = Some(value.parse().map_err(|_| "the timestamp is malformed")?);
            }
            "v1" => {
                let v = value.to_ascii_lowercase();
                if v.len() != 64 || !v.bytes().all(|b| b.is_ascii_hexdigit()) {
                    return Err("a v1 signature is malformed".into());
                }
                sigs.push(v);
            }
            _ => {}
        }
    }
    match (t, sigs.is_empty()) {
        (Some(t), false) => Ok((t, sigs)),
        (None, _) => Err("no timestamp".into()),
        (_, true) => Err("no v1 signature".into()),
    }
}

/// `lowercase hex(HMAC-SHA256(secret, "<t>." + body))`.
pub fn sign(secret: &str, t: i64, body: &[u8]) -> String {
    let key = ring::hmac::Key::new(ring::hmac::HMAC_SHA256, secret.as_bytes());
    let mut msg = format!("{t}.").into_bytes();
    msg.extend_from_slice(body);
    hex::encode(ring::hmac::sign(&key, &msg).as_ref())
}

/// The header exists and parses, `|now - t| <= max_skew_ms`, and some `v1` equals the HMAC of
/// `"<t>." + body` under `secret`. Returns `t`.
pub fn verify_signature(
    body: &[u8],
    header: Option<&str>,
    secret: &str,
    now_ms: i64,
    max_skew_ms: i64,
) -> Result<i64, String> {
    let header = header.ok_or("no X-NCA-Signature header")?;
    let (t, sigs) = parse_signature(header)?;
    if (now_ms - t).abs() > max_skew_ms {
        return Err(format!("timestamp {t} is outside the allowed skew"));
    }
    let expected = sign(secret, t, body);
    if sigs.iter().any(|s| *s == expected) {
        Ok(t)
    } else {
        Err("the signature does not match".into())
    }
}

// ───────────────────────────── batches and records ─────────────────────────────

/// What a resource holds at the `end` of a record.
#[derive(Clone, Debug, PartialEq)]
pub struct Held {
    pub pods: u64,
    pub reserved_cpu: f64,
    pub max_cpu: f64,
    pub reserved_memory: u64,
    pub max_memory: u64,
    pub disk: u64,
}

pub type Labels = BTreeMap<String, String>;

/// One usage record of a batch.
#[derive(Clone, Debug)]
pub struct Record {
    pub id: String,
    pub kind: String,
    pub resource_id: String,
    pub labels: Labels,
    pub machine_labels: Labels,
    pub start: i64,
    pub end: i64,
    /// Every key of `usage` as sent (a zero is kept, so a test can see it).
    pub usage: BTreeMap<String, i64>,
    pub held: Held,
    /// The batch it came in, and that batch's first arrival number and wall time.
    pub batch: String,
    pub arrival: usize,
    pub arrival_ms: i64,
}

impl Record {
    /// The value of one usage key (0 when absent).
    pub fn get(&self, key: &str) -> i64 {
        self.usage.get(key).copied().unwrap_or(0)
    }
    pub fn series(&self) -> Series {
        (
            self.kind.clone(),
            self.resource_id.clone(),
            self.machine_labels.clone(),
        )
    }
}

/// A record series: `kind`, `resource_id` and `machine_labels`. Within it every record starts
/// where the one before it ended, whatever its `labels` (a relabel cuts a record, it does not
/// start another series).
pub type Series = (String, String, Labels);

/// One delivered batch (parsed from the body of its first arrival).
#[derive(Clone, Debug)]
pub struct Batch {
    pub id: String,
    pub cluster_id: String,
    pub split: Option<String>,
    pub records: Vec<Record>,
    /// Arrival number and wall time of the first request that carried it.
    pub first_n: usize,
    pub first_at_ms: i64,
    /// How many requests carried this `id`.
    pub attempts: usize,
}

fn string_map(v: &Value, what: &str) -> Result<Labels, String> {
    let obj = v.as_object().ok_or(format!("{what} is not an object"))?;
    obj.iter()
        .map(|(k, v)| {
            v.as_str()
                .map(|s| (k.clone(), s.to_string()))
                .ok_or(format!("{what}.{k} is not a string"))
        })
        .collect()
}

fn int(v: &Value, what: &str) -> Result<i64, String> {
    v.as_i64().ok_or(format!("{what} is not an integer: {v}"))
}

impl Batch {
    /// Parses a delivery body (CONTRACT.md "A delivery"). `first_n` and `first_at_ms` are left
    /// 0; [`unique_batches`] sets them.
    pub fn parse(body: &[u8]) -> Result<Batch, String> {
        let v: Value = serde_json::from_slice(body).map_err(|e| format!("not JSON: {e}"))?;
        let id = v["id"].as_str().ok_or("no batch id")?.to_string();
        let cluster_id = v["cluster_id"].as_str().ok_or("no cluster_id")?.to_string();
        let split = match v.get("split") {
            Some(Value::Null) => None,
            Some(Value::String(s)) => Some(s.clone()),
            other => return Err(format!("split is neither null nor a string: {other:?}")),
        };
        let mut records = Vec::new();
        for (i, r) in v["records"]
            .as_array()
            .ok_or("records is not an array")?
            .iter()
            .enumerate()
        {
            let at = |what: &str| format!("records[{i}].{what}");
            let usage = r["usage"]
                .as_object()
                .ok_or(at("usage") + " is not an object")?
                .iter()
                .map(|(k, v)| int(v, &at(&format!("usage.{k}"))).map(|n| (k.clone(), n)))
                .collect::<Result<BTreeMap<_, _>, _>>()?;
            let h = &r["held"];
            let held = Held {
                pods: h["pods"].as_u64().ok_or(at("held.pods"))?,
                reserved_cpu: h["reserved_cpu"].as_f64().ok_or(at("held.reserved_cpu"))?,
                max_cpu: h["max_cpu"].as_f64().ok_or(at("held.max_cpu"))?,
                reserved_memory: h["reserved_memory"]
                    .as_u64()
                    .ok_or(at("held.reserved_memory"))?,
                max_memory: h["max_memory"].as_u64().ok_or(at("held.max_memory"))?,
                disk: h["disk"].as_u64().ok_or(at("held.disk"))?,
            };
            records.push(Record {
                id: r["id"].as_str().ok_or(at("id"))?.to_string(),
                kind: r["kind"].as_str().ok_or(at("kind"))?.to_string(),
                resource_id: r["resource_id"]
                    .as_str()
                    .ok_or(at("resource_id"))?
                    .to_string(),
                labels: string_map(&r["labels"], &at("labels"))?,
                machine_labels: string_map(&r["machine_labels"], &at("machine_labels"))?,
                start: int(&r["start"], &at("start"))?,
                end: int(&r["end"], &at("end"))?,
                usage,
                held,
                batch: id.clone(),
                arrival: 0,
                arrival_ms: 0,
            });
        }
        Ok(Batch {
            id,
            cluster_id,
            split,
            records,
            first_n: 0,
            first_at_ms: 0,
            attempts: 1,
        })
    }
}

/// The batches in `reqs`, deduplicated on batch `id` (the first arrival of each, in arrival
/// order), with the arrival of each record set. `Err` names a body that does not parse.
pub fn unique_batches(reqs: &[Received]) -> Result<Vec<Batch>, String> {
    let mut out: Vec<Batch> = Vec::new();
    let mut seen: BTreeMap<String, usize> = BTreeMap::new();
    for r in reqs {
        let mut b = Batch::parse(&r.body).map_err(|e| format!("request {}: {e}", r.n))?;
        if let Some(&i) = seen.get(&b.id) {
            out[i].attempts += 1;
            continue;
        }
        b.first_n = r.n;
        b.first_at_ms = r.at_ms;
        for rec in &mut b.records {
            rec.arrival = r.n;
            rec.arrival_ms = r.at_ms;
        }
        seen.insert(b.id.clone(), out.len());
        out.push(b);
    }
    Ok(out)
}

/// The batch `id`s of which two bodies differ (a retry must carry the same bytes).
pub fn id_body_conflicts(reqs: &[Received]) -> Vec<String> {
    let mut first: BTreeMap<String, &[u8]> = BTreeMap::new();
    let mut bad = BTreeSet::new();
    for r in reqs {
        let Some(id) = r.batch_id() else { continue };
        match first.get(&id) {
            Some(b) if *b != r.body.as_slice() => {
                bad.insert(id);
            }
            Some(_) => {}
            None => {
                first.insert(id, &r.body);
            }
        }
    }
    bad.into_iter().collect()
}

/// Every record in arrival order (batch by first arrival, then its index).
pub fn records_in_order(batches: &[Batch]) -> Vec<&Record> {
    let mut b: Vec<&Batch> = batches.iter().collect();
    b.sort_by_key(|b| b.first_n);
    b.into_iter().flat_map(|b| b.records.iter()).collect()
}

/// For each [`Series`], in order of arrival, each record's `start` must equal the `end` of the one
/// before. One line per violation.
pub fn continuity_problems(batches: &[Batch]) -> Vec<String> {
    let mut last: BTreeMap<Series, &Record> = BTreeMap::new();
    let mut out = Vec::new();
    for r in records_in_order(batches) {
        if let Some(prev) = last.get(&r.series())
            && prev.end != r.start
        {
            out.push(format!(
                "{} {} {:?}: record {} starts {} but the one before ({}) ended {} (gap {} ms)",
                r.kind,
                r.resource_id,
                r.machine_labels,
                r.id,
                r.start,
                prev.id,
                prev.end,
                r.start - prev.end
            ));
        }
        last.insert(r.series(), r);
    }
    out
}

/// For each [`Series`], in order of time (by `start`, whatever the order of arrival), each
/// record's `start` must equal the `end` of the one before. One line per violation. (With
/// `split_by`, two records of one series that meet at a relabel carry different `split` values,
/// travel in different batches and may arrive in either order: [`continuity_problems`] sees
/// that, this does not.)
pub fn continuity_problems_by_time(batches: &[Batch]) -> Vec<String> {
    let mut by: BTreeMap<Series, Vec<&Record>> = BTreeMap::new();
    for r in records_in_order(batches) {
        by.entry(r.series()).or_default().push(r);
    }
    let mut out = Vec::new();
    for (series, mut rs) in by {
        rs.sort_by_key(|r| (r.start, r.end));
        for w in rs.windows(2) {
            if w[0].end != w[1].start {
                out.push(format!(
                    "{} {} {:?}: record {} starts {} but the one before in time ({}) ended {} (gap {} ms)",
                    series.0,
                    series.1,
                    series.2,
                    w[1].id,
                    w[1].start,
                    w[0].id,
                    w[0].end,
                    w[1].start - w[0].end
                ));
            }
        }
    }
    out
}

/// Records whose `usage` is empty or holds a zero, or whose `end` is not after its `start`.
pub fn zero_usage_problems(batches: &[Batch]) -> Vec<String> {
    let mut out = Vec::new();
    for r in records_in_order(batches) {
        if r.usage.is_empty() {
            out.push(format!("{}: empty usage", r.id));
        }
        for (k, v) in &r.usage {
            if *v == 0 {
                out.push(format!("{}: usage {k} is zero", r.id));
            }
        }
        if r.end <= r.start {
            out.push(format!(
                "{}: end {} is not after start {}",
                r.id, r.end, r.start
            ));
        }
    }
    out
}

/// The sum of every usage key over `records`.
pub fn sums<'a>(records: impl IntoIterator<Item = &'a Record>) -> BTreeMap<String, i64> {
    let mut out: BTreeMap<String, i64> = BTreeMap::new();
    for r in records {
        for (k, v) in &r.usage {
            *out.entry(k.clone()).or_default() += v;
        }
    }
    out
}

/// The sum of every usage key over the records of one resource, all label sets together.
pub fn sums_of(batches: &[Batch], kind: &str, resource_id: &str) -> BTreeMap<String, i64> {
    sums(
        batches
            .iter()
            .flat_map(|b| &b.records)
            .filter(|r| r.kind == kind && r.resource_id == resource_id),
    )
}

/// The same per set of `labels`.
pub fn sums_by_labels(
    batches: &[Batch],
    kind: &str,
    resource_id: &str,
) -> BTreeMap<Labels, BTreeMap<String, i64>> {
    let mut sets: BTreeMap<Labels, Vec<&Record>> = BTreeMap::new();
    for r in batches
        .iter()
        .flat_map(|b| &b.records)
        .filter(|r| r.kind == kind && r.resource_id == resource_id)
    {
        sets.entry(r.labels.clone()).or_default().push(r);
    }
    sets.into_iter().map(|(l, rs)| (l, sums(rs))).collect()
}

/// The records of one resource, in arrival order.
pub fn records_of<'a>(batches: &'a [Batch], kind: &str, resource_id: &str) -> Vec<&'a Record> {
    records_in_order(batches)
        .into_iter()
        .filter(|r| r.kind == kind && r.resource_id == resource_id)
        .collect()
}

// ───────────────────────────── the oracle (VUSE-001) ─────────────────────────────

/// One pod's life in the event log: `pod.scheduled` (its placement) to `pod.stopped`.
#[derive(Clone, Debug)]
pub struct PodLife {
    pub pod: String,
    pub app: String,
    pub machine: String,
    pub placed: i64,
    pub stopped: Option<i64>,
}

/// Every `pod.scheduled` and `pod.stopped` event of the cluster, oldest first
/// (`GET /v3/events`).
pub async fn pod_events(admin: &Admin) -> Vec<Value> {
    admin
        .list_all("/v3/events?types=pod.scheduled,pod.stopped")
        .await
        .unwrap_or_else(|e| panic!("GET /v3/events: {e}"))
}

/// The pod lives in `events` (from [`pod_events`]), in placement order.
pub fn pod_lives(events: &[Value]) -> Vec<PodLife> {
    let mut by: BTreeMap<String, PodLife> = BTreeMap::new();
    let mut order: Vec<String> = Vec::new();
    for e in events {
        let (Some(t), Some(pod), Some(ts)) = (
            e["type"].as_str(),
            e["data"]["pod_id"].as_str(),
            e["timestamp"].as_i64(),
        ) else {
            continue;
        };
        match t {
            "pod.scheduled" => {
                order.push(pod.to_string());
                by.insert(
                    pod.to_string(),
                    PodLife {
                        pod: pod.to_string(),
                        app: e["data"]["app_id"].as_str().unwrap_or("").to_string(),
                        machine: e["data"]["machine_id"].as_str().unwrap_or("").to_string(),
                        placed: ts,
                        stopped: None,
                    },
                );
            }
            "pod.stopped" => {
                if let Some(l) = by.get_mut(pod) {
                    l.stopped.get_or_insert(ts);
                }
            }
            _ => {}
        }
    }
    order.iter().filter_map(|p| by.remove(p)).collect()
}

/// What an app's pods reserved, from the event log.
#[derive(Clone, Debug)]
pub struct Expected {
    /// Pod intervals counted.
    pub intervals: usize,
    pub pod_ms: i64,
    pub cpu_reserved_core_ms: f64,
    pub memory_reserved_mib_ms: f64,
}

/// The `pod_ms`, `cpu_reserved_core_ms` and `memory_reserved_mib_ms` of the pods of `app`, each
/// reserving `cpu_milli` and `memory_bytes`, from placement to stop. `from` clips each interval's
/// start (metering for delivery starts at the deploy of the `UsageWebhook`); `until` is the end
/// of a pod that has not stopped. A pod whose interval is empty after the clip is not counted.
pub fn expected(
    lives: &[PodLife],
    app: &str,
    cpu_milli: u64,
    memory_bytes: u64,
    from: Option<i64>,
    until: Option<i64>,
) -> Expected {
    let mut e = Expected {
        intervals: 0,
        pod_ms: 0,
        cpu_reserved_core_ms: 0.0,
        memory_reserved_mib_ms: 0.0,
    };
    for l in lives.iter().filter(|l| l.app == app) {
        let start = from.map_or(l.placed, |f| f.max(l.placed));
        let Some(end) = l.stopped.or(until) else {
            continue;
        };
        if end <= start {
            continue;
        }
        let ms = end - start;
        e.intervals += 1;
        e.pod_ms += ms;
        e.cpu_reserved_core_ms += ms as f64 * cpu_milli as f64 / 1000.0;
        e.memory_reserved_mib_ms += ms as f64 * memory_bytes as f64 / MIB as f64;
    }
    e
}

/// One comparison of a sum with the oracle.
#[derive(Clone, Debug)]
pub struct Line {
    pub key: &'static str,
    pub got: i64,
    pub want: f64,
    /// `intervals x 25 ms` of that quantity.
    pub allowed: f64,
    pub ok: bool,
}

impl std::fmt::Display for Line {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(
            f,
            "{}: got {}, oracle {:.1}, diff {:+.1}, allowed +-{:.1} -> {}",
            self.key,
            self.got,
            self.want,
            self.got as f64 - self.want,
            self.allowed,
            if self.ok { "ok" } else { "OUTSIDE" }
        )
    }
}

/// Compares `got` (the sums of an app's records) with `exp` within 25 ms per pod interval of
/// each quantity (`pod_ms`: 25 ms; `cpu_reserved_core_ms`: 25 ms of the reserved cores;
/// `memory_reserved_mib_ms`: 25 ms of the reserved MiB).
pub fn check_sums(
    got: &BTreeMap<String, i64>,
    exp: &Expected,
    cpu_milli: u64,
    memory_bytes: u64,
) -> Vec<Line> {
    let per = exp.intervals as f64 * TOLERANCE_MS as f64;
    let mk = |key: &'static str, want: f64, allowed: f64| {
        let g = got.get(key).copied().unwrap_or(0);
        Line {
            key,
            got: g,
            want,
            allowed,
            ok: (g as f64 - want).abs() <= allowed,
        }
    };
    vec![
        mk("pod_ms", exp.pod_ms as f64, per),
        mk(
            "cpu_reserved_core_ms",
            exp.cpu_reserved_core_ms,
            per * cpu_milli as f64 / 1000.0,
        ),
        mk(
            "memory_reserved_mib_ms",
            exp.memory_reserved_mib_ms,
            per * memory_bytes as f64 / MIB as f64,
        ),
    ]
}
