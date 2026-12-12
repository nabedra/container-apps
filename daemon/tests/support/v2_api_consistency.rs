//! Helpers of `v2_api_consistency.rs` (the retest of the fixes to the leave and drain refusal,
//! writes during a leader leave, the local status, machine reads and labels, and how streams
//! end). Included by that file with `#[path = "support/v2_api_consistency.rs"] mod ac;` next to
//! `mod mach;` (`support/v2_machines.rs`: `Fleet`, lanes), `mod mem;` (`support/v2_membership.rs`:
//! leave, leadership samples, the counter stream) and `mod gap;` (`support/gap_validation.rs`:
//! connections and streams that can be read raw).
//!
//! # Test ids
//!
//! The eight lanes of [`mach::lane`] are the test ids 24..=31 (loopback range `127.<id>.x.y`;
//! picked free: no other test file uses them).
//!
//! # Writers
//!
//! A [`Writer`] sends one kind of write ([`Kind`]) in a loop through one controller. Every call
//! runs in a task of its own under a 10 s limit, so a node that stopped (connection refused: the
//! shared client panics) reads as status `0` and a call that never returns as status `599`; the
//! test then judges what each answer was, how long it took and what is in the cluster afterwards.

#![allow(dead_code)]

use crate::gap::Conn;
use crate::mach::{self, Fleet, Spec};
use crate::mem;
use crate::support::v2::*;
use nabedra_container_apps::types::ReserveRequest;
use serde_json::{Value, json};
use std::collections::BTreeSet;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

/// The id of lane 0.
pub const FIRST_ID: u8 = 24;

/// `controllers` controllers and `workers` workers in lane `lane_no` with this file's ids; the
/// nodes of `ingress` are started with the ingress flag. Everything is enrolled when it returns.
pub async fn fleet(lane_no: usize, controllers: usize, workers: usize, ingress: &[usize]) -> Fleet {
    mach::set_first_id(FIRST_ID);
    let mut f = Fleet::empty(lane_no, controllers + workers, false).await;
    for i in ingress {
        f.c.nodes[*i].cfg.ingress = true;
    }
    f.init0(ReserveRequest::default()).await;
    for i in 1..controllers {
        f.join_controller(i, ReserveRequest::default()).await;
    }
    if controllers >= 3 {
        f.c.wait_voters(3).await;
    }
    for i in controllers..controllers + workers {
        f.join_worker(i, ReserveRequest::default()).await;
    }
    f
}

/// A fleet of `specs` (exact sizes) in lane `lane_no` with this file's ids; the first
/// `controllers` are controllers.
pub async fn sized(lane_no: usize, specs: Vec<Spec>, controllers: usize) -> Fleet {
    mach::set_first_id(FIRST_ID);
    Fleet::exact(lane_no, specs, controllers).await
}

/// The lower-cased message of an error answer.
pub fn message(r: &Resp) -> String {
    r.json["error"]["message"]
        .as_str()
        .unwrap_or("")
        .to_ascii_lowercase()
}

/// `GET /v2/local/status` on node `i`'s own socket, with the time it took. Panics when nothing
/// answers within 10 s.
pub async fn status(f: &Fleet, i: usize) -> (Value, Duration) {
    let t = Instant::now();
    let r = tokio::time::timeout(
        Duration::from_secs(10),
        V2::node_local(&f.c, i).get("/v2/local/status"),
    )
    .await
    .unwrap_or_else(|_| panic!("node {i}: /v2/local/status gave no answer in 10 s"));
    assert_eq!(r.status, 200, "node {i}: {}", r.summary());
    (r.json, t.elapsed())
}

// ───────────────────────────── writers ─────────────────────────────

/// What a [`Writer`] sends.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Kind {
    /// `POST /v2/secrets/{name}:rotate`: the secret's version counts the writes that took effect.
    Secret,
    /// `POST /v2/machines/{target}:label` with one new key `{name}-{n}` per write.
    Label,
    /// `PUT /v2/apps/{name}` changing the app label `seq` to `n`: one more revision per write.
    Deploy,
}

/// One write of a [`Writer`].
#[derive(Clone, Debug)]
pub struct Done {
    pub n: u64,
    pub started: Instant,
    pub finished: Instant,
    /// `0`: the connection failed (nothing listens), `599`: no answer within 10 s.
    pub status: u16,
    pub code: String,
    /// The secret version of a `200` rotate.
    pub version: Option<u64>,
}

impl Done {
    pub fn took(&self) -> Duration {
        self.finished.duration_since(self.started)
    }
}

/// A loop of writes of one kind through one controller.
pub struct Writer {
    pub kind: Kind,
    pub name: String,
    stop: Arc<AtomicBool>,
    task: tokio::task::JoinHandle<Vec<Done>>,
}

impl Writer {
    /// `target` is the machine id a [`Kind::Label`] write labels (else unused).
    pub fn start(kind: Kind, api: V2, name: &str, target: &str, pace: Duration) -> Writer {
        let stop = Arc::new(AtomicBool::new(false));
        let flag = stop.clone();
        let (nm, target) = (name.to_string(), target.to_string());
        let task = tokio::spawn(async move {
            let mut out = Vec::new();
            let mut n = 0u64;
            while !flag.load(Ordering::Relaxed) {
                n += 1;
                let started = Instant::now();
                let (a, nm2, t2) = (api.clone(), nm.clone(), target.clone());
                let call = tokio::spawn(async move { send(kind, &a, &nm2, &t2, n).await });
                let (status, code, version) =
                    match tokio::time::timeout(Duration::from_secs(10), call).await {
                        Err(_) => (599, "no answer".to_string(), None),
                        Ok(Err(_)) => (0, "connection".to_string(), None),
                        Ok(Ok(r)) => (
                            r.status,
                            r.json["error"]["code"].as_str().unwrap_or("").to_string(),
                            r.json["version"].as_u64().filter(|_| r.status == 200),
                        ),
                    };
                out.push(Done {
                    n,
                    started,
                    finished: Instant::now(),
                    status,
                    code,
                    version,
                });
                tokio::time::sleep(pace).await;
            }
            out
        });
        Writer {
            kind,
            name: name.to_string(),
            stop,
            task,
        }
    }

    pub async fn finish(self) -> Vec<Done> {
        self.stop.store(true, Ordering::Relaxed);
        self.task.await.expect("writer task")
    }
}

/// One write of `kind` number `n`.
pub async fn send(kind: Kind, api: &V2, name: &str, target: &str, n: u64) -> Resp {
    match kind {
        Kind::Secret => {
            api.post(
                &format!("/v2/secrets/{name}:rotate"),
                json!({"value": format!("{name}-{n}")}),
            )
            .await
        }
        Kind::Label => {
            api.label(target, json!({ format!("{name}-{n}"): "1" }))
                .await
        }
        Kind::Deploy => {
            api.deploy(mach::svc(name, 0.1, 64).label("seq", &n.to_string()))
                .await
        }
    }
}

/// What is wrong with the answers of one writer, whatever it wrote: only `200` and `503`
/// (`unavailable`: nothing was done) are answers; a failure is a `503` with the code
/// `unavailable`; every answer comes within `bound`. `gone_ok`: this controller left, so a
/// connection that finds nobody listening (`0`) is no answer to judge once it stopped.
pub fn judge_answers(who: &str, ds: &[Done], bound: Duration, gone_ok: bool) -> Vec<String> {
    let mut bad = Vec::new();
    for d in ds {
        match d.status {
            200 => {}
            503 if d.code == "unavailable" => {}
            0 if gone_ok => continue,
            s => bad.push(format!(
                "{who}: write {} was answered {s} {:?} after {:?}",
                d.n,
                d.code,
                d.took()
            )),
        }
        if d.took() > bound {
            bad.push(format!(
                "{who}: write {} ({} {}) took {:?}, longer than {bound:?}",
                d.n,
                d.status,
                d.code,
                d.took()
            ));
        }
    }
    bad
}

/// A rotated secret ended at `final_version` (it was 1 before the first write): every `200`
/// carried a version above the one before it and at most the final one, and the final version is
/// exactly one more than the number of `200`s: a refused write (`503`) changed nothing, an
/// acknowledged one took effect once.
pub fn judge_versions(who: &str, ds: &[Done], final_version: u64) -> Vec<String> {
    let mut bad = Vec::new();
    let mut last = 1u64;
    let mut acked = 0u64;
    for d in ds.iter().filter(|d| d.status == 200) {
        acked += 1;
        match d.version {
            Some(v) if v > last && v <= final_version => last = v,
            other => bad.push(format!(
                "{who}: write {} carries version {other:?} after {last} (final {final_version})",
                d.n
            )),
        }
    }
    if final_version != 1 + acked {
        bad.push(format!(
            "{who}: {acked} writes were acknowledged and the secret is at version {final_version}, not {}",
            1 + acked
        ));
    }
    bad
}

/// The label keys `{name}-*` of a machine are exactly the writes that were acknowledged.
pub fn judge_labels(who: &str, name: &str, ds: &[Done], labels: &Value) -> Vec<String> {
    let acked: BTreeSet<String> = ds
        .iter()
        .filter(|d| d.status == 200)
        .map(|d| format!("{name}-{}", d.n))
        .collect();
    let present: BTreeSet<String> = labels
        .as_object()
        .map(|o| {
            o.keys()
                .filter(|k| k.starts_with(&format!("{name}-")))
                .cloned()
                .collect()
        })
        .unwrap_or_default();
    let mut bad = Vec::new();
    for k in acked.difference(&present) {
        bad.push(format!("{who}: the acknowledged label {k} is missing"));
    }
    for k in present.difference(&acked) {
        bad.push(format!(
            "{who}: the label {k} is present but its write was not acknowledged"
        ));
    }
    bad
}

/// The revisions of an app (`GET /v2/apps/{id}/history`, newest first) carry the `seq` label of
/// the first deploy followed by exactly the acknowledged writes, once each and in order.
pub fn judge_revisions(who: &str, ds: &[Done], history: &[Value]) -> Vec<String> {
    let mut seen: Vec<String> = history
        .iter()
        .filter_map(|r| r["spec"]["labels"]["seq"].as_str().map(str::to_string))
        .collect();
    seen.reverse();
    let mut want: Vec<String> = vec!["0".to_string()];
    want.extend(
        ds.iter()
            .filter(|d| d.status == 200)
            .map(|d| d.n.to_string()),
    );
    // The history keeps the newest revisions only (about a hundred): what it shows must be the
    // end of the acknowledged writes, whole (no acknowledged write missing from it, none that
    // was refused in it); with fewer writes than the cap it shows all of them.
    let whole = seen.len() == want.len() || seen.len() >= 50;
    if !seen.is_empty() && want.ends_with(&seen) && whole {
        Vec::new()
    } else {
        vec![format!(
            "{who}: the revisions carry seq {seen:?}, the acknowledged writes were {want:?}"
        )]
    }
}

/// The instant the cluster first showed a leader other than `old` in `samples`, if it did.
pub fn new_leader_since(samples: &[mem::Sample], old: &str) -> Option<Instant> {
    samples
        .iter()
        .find(|s| s.leader.as_deref().is_some_and(|l| l != old))
        .map(|s| s.at)
}

// ───────────────────────────── a client that retries a 503 ─────────────────────────────

/// One logical write of a [`RetryWriter`]: the answers of its attempts (the same idempotency key
/// and body each time) and the last status.
#[derive(Clone, Debug)]
pub struct Logical {
    pub n: u64,
    pub attempts: Vec<(Instant, u16)>,
    pub done: Instant,
    pub status: u16,
    pub version: Option<u64>,
}

/// Rotates one secret through one controller; on `503` it waits 100 ms and sends the very same
/// request again, up to 40 times (the SDK's rule, v2.md §6.2, without its back-off).
pub struct RetryWriter {
    stop: Arc<AtomicBool>,
    task: tokio::task::JoinHandle<Vec<Logical>>,
}

impl RetryWriter {
    pub fn start(api: V2, name: &str, pace: Duration) -> RetryWriter {
        let stop = Arc::new(AtomicBool::new(false));
        let flag = stop.clone();
        let path = format!("/v2/secrets/{name}:rotate");
        let task = tokio::spawn(async move {
            let mut out = Vec::new();
            let mut n = 0u64;
            while !flag.load(Ordering::Relaxed) {
                n += 1;
                let key = fresh_key();
                let mut attempts = Vec::new();
                let (mut status, mut version) = (0, None);
                for _ in 0..40 {
                    let (a, p, k) = (api.clone(), path.clone(), key.clone());
                    let call = tokio::spawn(async move {
                        a.call("POST", &p)
                            .json(json!({"value": format!("retry-{n}")}))
                            .key(&k)
                            .send()
                            .await
                    });
                    match tokio::time::timeout(Duration::from_secs(10), call).await {
                        Ok(Ok(r)) => {
                            status = r.status;
                            version = r.json["version"].as_u64().filter(|_| r.status == 200);
                        }
                        Ok(Err(_)) => {
                            status = 0;
                        }
                        Err(_) => {
                            status = 599;
                        }
                    }
                    attempts.push((Instant::now(), status));
                    if status != 503 {
                        break;
                    }
                    tokio::time::sleep(Duration::from_millis(100)).await;
                }
                out.push(Logical {
                    n,
                    attempts,
                    done: Instant::now(),
                    status,
                    version,
                });
                tokio::time::sleep(pace).await;
            }
            out
        });
        RetryWriter { stop, task }
    }

    pub async fn finish(self) -> Vec<Logical> {
        self.stop.store(true, Ordering::Relaxed);
        self.task.await.expect("retry writer task")
    }
}

// ───────────────────────────── streams ─────────────────────────────

/// A TLS connection of node `i`'s listener that has sent `GET path` and read the head of the
/// answer: the stream, readable line by line with the instant of each ([`gap::Stream`]).
pub async fn open_stream(f: &Fleet, i: usize, path: &str, reset: bool) -> crate::gap::Stream {
    let conn = Conn::open(f.c.nodes[i].listen(), reset)
        .await
        .unwrap_or_else(|e| panic!("open a stream on node {i}: {e}"));
    let s = conn
        .stream(&f.admin, path, Duration::from_secs(10))
        .await
        .unwrap_or_else(|e| panic!("stream {path} on node {i}: {e}"));
    assert_eq!(s.status, 200, "stream {path} on node {i}");
    s
}
