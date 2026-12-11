//! Helpers of `v2_secrets_events.rs`: secrets (v2.md §11.7), registry logins (§11.8) and the
//! event stream (§12, §13.1) on the in-process clusters of [`super::cluster`].
//!
//! - [`group`]: this file's tests share six address ranges (test ids 60-65, DECISIONS.md point
//!   19), so tests that use the same id take one lock and run one after the other.
//! - [`capture_logs`] / [`captured_logs`]: the daemon's `tracing` output at DEBUG level, kept in
//!   memory for the whole test process from the moment a test switches it on (the process's one
//!   subscriber, installed by `init_tracing`, carries the capture layer for every test).
//! - [`canary`], [`forms`], [`find_leaks`], [`Seen`]: planting a unique value and looking for
//!   it, in every encoding SEC-204 names, in captured answers, logs and files.
//! - `impl V2`: one-line calls for secrets, registries, `images:resolve` and events.
//! - [`inject`], [`trim_events`], [`follow`]: committing events through Raft, trimming the log
//!   and holding a follow-mode stream open in a task.
//! - Container helpers over the fake runtime: which environment a container was started with.

use super::cluster::{Cluster, LONG};
use super::fakes::FakeContainer;
use super::v2::*;
use nabedra_container_apps::types::{Command, Outcome, WebhookCommand};
use serde_json::{Value, json};
use std::io::Write;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::{Duration, Instant};

// ───────────────────────────── address ranges ─────────────────────────────

/// The first of the six test ids of this file (DECISIONS.md point 19: 60-65).
pub const FIRST_ID: u8 = 60;
const GROUPS: usize = 6;

static LOCKS: OnceLock<Vec<tokio::sync::Mutex<()>>> = OnceLock::new();

/// Enters address group `g` (0-5): returns the guard to hold for the whole test and the test
/// id to give `Cluster::new`. Tests of one group never run at the same time. Also starts the
/// log capture, so it must be the first thing a test does.
pub async fn group(g: usize) -> (tokio::sync::MutexGuard<'static, ()>, u8) {
    capture_logs();
    let locks = LOCKS.get_or_init(|| (0..GROUPS).map(|_| tokio::sync::Mutex::new(())).collect());
    (locks[g].lock().await, FIRST_ID + g as u8)
}

/// `nodes` enrolled nodes: node 0 inits, the others join; with three or more, waits for three
/// voters. Node `i` of the cluster is `V2::node_tls(&c, i, ..)`.
pub async fn cluster_of(id: u8, nodes: usize) -> Cluster {
    let mut c = Cluster::new(id).await;
    for _ in 0..nodes {
        c.add_node(Default::default()).await;
    }
    c.init(0).await;
    for i in 1..nodes {
        c.join(i).await;
    }
    if nodes >= 3 {
        c.wait_voters(3).await;
    }
    c
}

/// An admin client of node `idx`.
pub fn admin_of(c: &Cluster, idx: usize) -> V2 {
    V2::node_tls(c, idx, Some(&admin_credential(c)))
}

// ───────────────────────────── daemon logs ─────────────────────────────

static LOGS: OnceLock<Arc<Mutex<Vec<u8>>>> = OnceLock::new();

/// Whether the capture layer keeps events. Switched on by [`capture_logs`], never off.
static CAPTURING: AtomicBool = AtomicBool::new(false);

struct LogWriter(Arc<Mutex<Vec<u8>>>);

impl Write for LogWriter {
    fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
        self.0.lock().unwrap().extend_from_slice(buf);
        Ok(buf.len())
    }
    fn flush(&mut self) -> std::io::Result<()> {
        Ok(())
    }
}

fn log_buffer() -> &'static Arc<Mutex<Vec<u8>>> {
    LOGS.get_or_init(|| Arc::new(Mutex::new(Vec::new())))
}

/// Installs the process's one `tracing` subscriber (called once, by `super::init_tracing`, which
/// every `Cluster::new` runs): a WARN-only layer to the test output, and the capture layer, which
/// keeps every event at DEBUG and up from every crate in memory once [`capture_logs`] has
/// switched it on. A process can set its global subscriber only once, whichever test gets there
/// first; the capture layer is therefore part of that one subscriber for every test, and the
/// decision to keep events is a flag, so a test that starts after another test's cluster still
/// captures.
pub(super) fn install_subscriber() {
    use tracing_subscriber::Layer;
    use tracing_subscriber::filter::{LevelFilter, filter_fn};
    use tracing_subscriber::layer::SubscriberExt;
    use tracing_subscriber::util::SubscriberInitExt;
    let sink = log_buffer().clone();
    let capture = tracing_subscriber::fmt::layer()
        .with_ansi(false)
        .with_writer(move || LogWriter(sink.clone()))
        .with_filter(filter_fn(|meta| {
            CAPTURING.load(Ordering::Relaxed) && *meta.level() <= tracing::Level::DEBUG
        }));
    let shown = tracing_subscriber::fmt::layer()
        .with_test_writer()
        .with_filter(LevelFilter::WARN);
    let _ = tracing_subscriber::registry()
        .with(shown)
        .with(capture)
        .try_init();
}

/// Starts keeping the daemon's `tracing` output at DEBUG and up, from every crate, in memory
/// (everything logged from now on by every test of the process). Idempotent, and independent of
/// which test of the process started a cluster first: the subscriber is installed here if no
/// test has installed it yet (see [`install_subscriber`]). Panics if another subscriber was set
/// as the process default (the capture would be empty).
pub fn capture_logs() {
    super::init_tracing();
    CAPTURING.store(true, Ordering::SeqCst);
    // a lookup that cannot work must say so now, not at the end of a ten-minute scenario
    let marker = format!("capture-logs-marker-{}", uuid::Uuid::new_v4().simple());
    tracing::debug!("{marker}");
    assert!(
        captured_logs().contains(&marker),
        "the process's tracing subscriber is not the harness's: nothing is captured"
    );
}

/// Everything the daemons of this test process logged since [`capture_logs`].
pub fn captured_logs() -> String {
    assert!(
        CAPTURING.load(Ordering::SeqCst),
        "capture_logs() has not run"
    );
    String::from_utf8_lossy(&log_buffer().lock().unwrap()).into_owned()
}

// ───────────────────────────── canaries ─────────────────────────────

/// A unique value to plant: it contains `+`, `/` and `=` so that its URL and base64 forms
/// differ from the raw one.
pub fn canary(tag: &str) -> String {
    let u = uuid::Uuid::new_v4().simple().to_string();
    format!("cn-{tag}+{}/{}=", &u[..16], &u[16..])
}

/// The encodings SEC-204 names, as needles: raw, hex (both cases), base64 and base64url (with
/// and without padding, at the three alignments a value can have inside a larger text), URL
/// percent-encoding and the JSON-escaped string.
pub fn forms(v: &str) -> Vec<(String, String)> {
    use base64::Engine;
    use base64::engine::general_purpose::{STANDARD, STANDARD_NO_PAD, URL_SAFE, URL_SAFE_NO_PAD};
    let mut out: Vec<(String, String)> = vec![
        ("raw".into(), v.to_string()),
        ("hex".into(), hex::encode(v)),
        ("HEX".into(), hex::encode_upper(v)),
        ("base64".into(), STANDARD.encode(v)),
        ("base64-padded-url".into(), URL_SAFE.encode(v)),
        ("urlencoded".into(), enc(v)),
        (
            "json-escaped".into(),
            serde_json::to_string(v)
                .unwrap()
                .trim_matches('"')
                .to_string(),
        ),
    ];
    // Base64 of the value as it would sit after 0, 1 or 2 other bytes: only the characters
    // that lie wholly inside the value are comparable.
    for (name, engine) in [
        ("base64", &STANDARD_NO_PAD),
        ("base64url", &URL_SAFE_NO_PAD),
    ] {
        for k in 0..3usize {
            let mut bytes = vec![b'x'; k];
            bytes.extend_from_slice(v.as_bytes());
            let s = engine.encode(&bytes);
            let from = (k * 8).div_ceil(6);
            let to = (bytes.len() * 8) / 6;
            if to > from {
                out.push((format!("{name}-shift{k}"), s[from..to].to_string()));
            }
        }
    }
    out
}

/// What in `haystack` (any bytes, read as text) contains one of `canaries` (label, value) in
/// any [`forms`]: `"label as form"` for each hit.
pub fn find_leaks(haystack: &[u8], canaries: &[(&str, &str)]) -> Vec<String> {
    let text = String::from_utf8_lossy(haystack);
    let mut hits = Vec::new();
    for (label, value) in canaries {
        for (form, needle) in forms(value) {
            if !needle.is_empty() && text.contains(needle.as_str()) {
                hits.push(format!("{label} as {form}"));
            }
        }
    }
    hits
}

/// Every answer a test saw (method, path, status, headers, body), to be searched later.
#[derive(Clone, Default)]
pub struct Seen(Arc<Mutex<Vec<String>>>);

impl Seen {
    /// Records `r` and hands it back.
    pub fn keep(&self, r: Resp) -> Resp {
        self.0.lock().unwrap().push(format!(
            "{} {} -> {}\n{:?}\n{}",
            r.method,
            r.path,
            r.status,
            r.headers,
            r.text()
        ));
        r
    }
    pub fn count(&self) -> usize {
        self.0.lock().unwrap().len()
    }
    pub fn text(&self) -> String {
        self.0.lock().unwrap().join("\n")
    }
}

/// Every regular file under `dir`, read whole (state files are a few MiB here).
pub fn files_under(dir: &std::path::Path) -> Vec<(std::path::PathBuf, Vec<u8>)> {
    let mut out = Vec::new();
    let mut stack = vec![dir.to_path_buf()];
    while let Some(d) = stack.pop() {
        let Ok(rd) = std::fs::read_dir(&d) else {
            continue;
        };
        for e in rd.flatten() {
            let p = e.path();
            match e.file_type() {
                Ok(t) if t.is_dir() => stack.push(p),
                Ok(t) if t.is_file() => {
                    if let Ok(bytes) = std::fs::read(&p) {
                        out.push((p, bytes));
                    }
                }
                _ => {}
            }
        }
    }
    out
}

// ───────────────────────────── calls ─────────────────────────────

impl V2 {
    /// `PUT /v2/secrets/{name}`.
    pub async fn secret_put(&self, name: &str, value: &str) -> Resp {
        self.put(
            &format!("/v2/secrets/{}", enc(name)),
            json!({ "value": value }),
        )
        .await
    }
    /// `POST /v2/secrets/{name}:rotate`.
    pub async fn secret_rotate(&self, name: &str, value: &str) -> Resp {
        self.post(
            &format!("/v2/secrets/{}:rotate", enc(name)),
            json!({ "value": value }),
        )
        .await
    }
    /// `GET /v2/secrets/{name}`.
    pub async fn secret_get(&self, name: &str) -> Resp {
        self.get(&format!("/v2/secrets/{}", enc(name))).await
    }
    /// `DELETE /v2/secrets/{name}`.
    pub async fn secret_remove(&self, name: &str) -> Resp {
        self.delete(&format!("/v2/secrets/{}", enc(name))).await
    }
    /// Every `SecretInfo`.
    pub async fn secrets_list(&self) -> Vec<Value> {
        self.list_all("/v2/secrets", &[]).await
    }

    /// `PUT /v2/registries/{host}`.
    pub async fn registry_put(&self, host: &str, username: &str, password: &str) -> Resp {
        self.put(
            &format!("/v2/registries/{}", enc(host)),
            json!({"username": username, "password": password}),
        )
        .await
    }
    /// `GET /v2/registries/{host}`.
    pub async fn registry_get(&self, host: &str) -> Resp {
        self.get(&format!("/v2/registries/{}", enc(host))).await
    }
    /// `DELETE /v2/registries/{host}`.
    pub async fn registry_remove(&self, host: &str) -> Resp {
        self.delete(&format!("/v2/registries/{}", enc(host))).await
    }
    /// `POST /v2/registries/{host}:test`.
    pub async fn registry_test(&self, host: &str) -> Resp {
        self.post(&format!("/v2/registries/{}:test", enc(host)), json!({}))
            .await
    }
    /// Every `RegistryInfo`.
    pub async fn registries_list(&self) -> Vec<Value> {
        self.list_all("/v2/registries", &[]).await
    }

    /// `POST /v2/images:resolve`.
    pub async fn images_resolve(&self, image: &str) -> Resp {
        self.post("/v2/images:resolve", json!({ "image": image }))
            .await
    }

    /// `GET /v2/events` (page mode) with these query parameters.
    pub async fn events_page(&self, query: &[(&str, &str)]) -> Resp {
        self.call("GET", "/v2/events").queries(query).send().await
    }

    /// Every event of a page-mode walk of `query` at page size `limit`: the same query is sent
    /// with each `page_token` (tokens are bound to the query, v2.md §1).
    pub async fn events_walk(&self, query: &[(&str, &str)], limit: u32) -> Vec<Value> {
        let lim = limit.to_string();
        let mut out = Vec::new();
        let mut token: Option<String> = None;
        for _ in 0..100_000 {
            let mut q: Vec<(&str, &str)> = query.to_vec();
            q.push(("limit", &lim));
            if let Some(t) = &token {
                q.push(("page_token", t));
            }
            let page = self.events_page(&q).await.ok();
            out.extend(page["items"].as_array().cloned().unwrap_or_default());
            match page["next_page_token"].as_str() {
                Some(t) if !t.is_empty() => token = Some(t.to_string()),
                _ => return out,
            }
        }
        panic!("events walk: more than 100000 pages");
    }

    /// Every retained event, optionally only `types`, from the oldest retained one.
    pub async fn events_all(&self, types: &[&str]) -> Vec<Value> {
        let joined = types.join(",");
        let q: Vec<(&str, &str)> = if types.is_empty() {
            Vec::new()
        } else {
            vec![("types", joined.as_str())]
        };
        self.events_walk(&q, 1000).await
    }

    /// The id of the newest event a page walk shows (0 when there is none).
    pub async fn event_head(&self) -> u64 {
        self.events_all(&[])
            .await
            .last()
            .and_then(|e| e["id"].as_u64())
            .unwrap_or(0)
    }

    /// Waits until no new event has been committed for `quiet`, and returns the head then.
    pub async fn settle_events(&self, quiet: Duration) -> u64 {
        let mut head = self.event_head().await;
        let mut since = Instant::now();
        loop {
            tokio::time::sleep(Duration::from_millis(100)).await;
            let now = self.event_head().await;
            if now != head {
                head = now;
                since = Instant::now();
            } else if since.elapsed() >= quiet {
                return head;
            }
        }
    }
}

/// The `id`s of events (or of NDJSON lines that are events), in order.
pub fn ids(items: &[Value]) -> Vec<u64> {
    items
        .iter()
        .map(|e| e["id"].as_u64().expect("event has a numeric id"))
        .collect()
}

/// Why `ids` is not a strictly increasing sequence (a repeat, or a step back), if it is not.
pub fn order_problem(ids: &[u64]) -> Option<String> {
    ids.windows(2)
        .find(|w| w[1] <= w[0])
        .map(|w| format!("{} follows {}", w[1], w[0]))
}

// ───────────────────────────── events ─────────────────────────────

/// Commits one event of `kind` through the Raft leader and returns its id. `kind` must be a
/// v2.md §12 type for a v2 reader to see it.
pub async fn inject(c: &Cluster, kind: &str, data: Value) -> u64 {
    let leader = c.leader().await;
    inject_on(c, leader, kind, data).await
}

/// [`inject`] through node `idx`'s Raft handle (which must be the leader).
pub async fn inject_on(c: &Cluster, idx: usize, kind: &str, data: Value) -> u64 {
    let raft = c.nodes[idx]
        .cluster()
        .raft
        .as_ref()
        .expect("node is a voter");
    let outcome = raft
        .propose(
            Command::AppendEvent {
                event_type: kind.to_string(),
                data,
            },
            None,
        )
        .await
        .unwrap_or_else(|e| panic!("propose event {kind}: {e}"))
        .unwrap_or_else(|e| panic!("apply event {kind}: {e}"));
    match outcome {
        Outcome::Event { seq } => seq,
        other => panic!("an event commit answered {other:?}"),
    }
}

/// Trims the replicated event log: every event stamped before `cutoff` (Unix ms) goes, as the
/// leader's housekeeping would after the retention period.
pub async fn trim_events(c: &Cluster, cutoff: i64) {
    let leader = c.leader().await;
    let raft = c.nodes[leader]
        .cluster()
        .raft
        .as_ref()
        .expect("leader is a voter");
    raft.propose(
        Command::WebhookProtocol {
            action: WebhookCommand::Trim { cutoff },
        },
        None,
    )
    .await
    .unwrap_or_else(|e| panic!("propose trim: {e}"))
    .unwrap_or_else(|e| panic!("apply trim: {e}"));
}

/// Opens `GET /v2/events?follow=true&<query>` on `v2` in a task, reading until `lines` events
/// arrived or `within` elapsed.
pub fn follow(
    v2: &V2,
    query: &[(&str, &str)],
    lines: usize,
    within: Duration,
) -> tokio::task::JoinHandle<Resp> {
    let v2 = v2.clone();
    let owned: Vec<(String, String)> = query
        .iter()
        .map(|(k, v)| (k.to_string(), v.to_string()))
        .collect();
    tokio::spawn(async move {
        let mut q: Vec<(&str, &str)> = vec![("follow", "true")];
        q.extend(owned.iter().map(|(k, v)| (k.as_str(), v.as_str())));
        v2.raw_stream("/v2/events", &q, lines, within).await
    })
}

// ───────────────────────────── the fake runtime ─────────────────────────────

/// Every container the fake runtime ever created for app `app` (any state, removed ones too).
pub fn containers_of(c: &Cluster, app: &str) -> Vec<FakeContainer> {
    let prefix = format!("{app}/");
    c.world
        .containers()
        .into_iter()
        .filter(|k| k.alloc().is_some_and(|a| a.starts_with(&prefix)))
        .collect()
}

/// The containers of `app` that run now.
pub fn running_of(c: &Cluster, app: &str) -> Vec<FakeContainer> {
    containers_of(c, app)
        .into_iter()
        .filter(FakeContainer::running)
        .collect()
}

/// The highest `nca.generation` any container of `app` carries (0: none yet).
pub fn newest_generation(c: &Cluster, app: &str) -> u64 {
    containers_of(c, app)
        .iter()
        .filter_map(FakeContainer::generation)
        .max()
        .unwrap_or(0)
}

/// Waits until every `(app, n)` has `n` running containers.
pub async fn wait_running(c: &Cluster, apps: &[(&str, usize)]) {
    let what = format!("running containers {apps:?}");
    super::wait_until(LONG, &what, || async move {
        apps.iter()
            .all(|(app, n)| running_of(c, app).len() >= *n)
            .then_some(())
    })
    .await;
}

/// Waits for a running container of `app` of generation `generation` or later and returns it.
pub async fn wait_generation(c: &Cluster, app: &str, generation: u64) -> FakeContainer {
    let what = format!("a running container of {app} at generation >= {generation}");
    super::wait_until(LONG, &what, || async move {
        running_of(c, app)
            .into_iter()
            .find(|k| k.generation().is_some_and(|g| g >= generation))
    })
    .await
}

/// How many containers of `app` the fake runtime created after call number `seq`.
pub fn created_since(c: &Cluster, seq: u64, app: &str) -> usize {
    let prefix = format!("{app}/");
    c.world
        .calls_since(seq)
        .into_iter()
        .filter(|k| {
            k.op == super::fakes::Op::Create
                && k.alloc.as_deref().is_some_and(|a| a.starts_with(&prefix))
        })
        .count()
}

/// How many runtime calls that end or replace a container (`Create`, `Stop`, `Remove`)
/// touched a container of `app` after call number `seq`.
pub fn disturbed_since(c: &Cluster, seq: u64, app: &str) -> usize {
    use super::fakes::Op;
    let prefix = format!("{app}/");
    c.world
        .calls_since(seq)
        .into_iter()
        .filter(|k| matches!(k.op, Op::Create | Op::Stop | Op::Remove))
        .filter(|k| k.alloc.as_deref().is_some_and(|a| a.starts_with(&prefix)))
        .count()
}
