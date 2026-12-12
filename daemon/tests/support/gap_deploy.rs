//! Helpers of `gap_deploy.rs`: the gap tests of the deploy and status records COR-201 to
//! COR-218 and CON-201 (map: `notes/coverage/u1-deploy.md`). Included by that file with
//! `#[path = "support/gap_deploy.rs"] mod gd;`.
//!
//! # Concurrency
//!
//! Every test takes [`gate`] first: at most three of these clusters live at a time (DECISIONS 23:
//! a quiet machine), whichever harness (`Rt`, `Fleet`, `Env`, or a cluster of its own) the test
//! then starts. A cluster of its own takes a [`slot`] (test ids 200 to 209, so its loopback range
//! `127.<id>.x.y` never meets another test of this file).
//!
//! # What is in here
//!
//! - [`Hook`]: an HTTPS webhook receiver that can also drop the connection or stall, on a
//!   certificate the daemons trust ([`crate::cw::trusted_acceptor`]), for COR-218.
//! - [`set_size`]: makes a node a machine of exactly a size (the in-process nodes measure the
//!   real host), for tests that need room or a retained disk of a known size.
//! - [`StopWatch`]: samples DNS answers and pod statuses and the runtime's `stop` calls, for the
//!   order "traffic first, then SIGTERM" of COR-213.

#![allow(dead_code)]

use crate::support::cluster::{Cluster, LONG, SHORT};
use crate::support::fakes::{FakeWorld, Op};
use crate::support::v2::*;
use crate::support::wait_until;
use bytes::Bytes;
use http_body_util::{BodyExt, Full};
use hyper_util::rt::TokioIo;
use nabedra_container_apps::cluster::keys;
use nabedra_container_apps::types::{FactsReport, MachineFacts, Reserve};
use serde_json::{Value, json};
use std::collections::BTreeSet;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

// ───────────────────────────── NCA_FULL (decision 58c) ─────────────────────────────

/// Whether `NCA_FULL=1`: every seeded or repeated test then runs the count its record states.
pub fn full() -> bool {
    std::env::var("NCA_FULL").is_ok_and(|v| v == "1")
}

/// `default` normally, `full` under `NCA_FULL=1`.
pub fn count(default: usize, full_count: usize) -> usize {
    if full() { full_count } else { default }
}

/// The seeds of part `part` (0-based) of `parts`: seeds `0..count(default, full_count)`
/// dealt round-robin, so every part sees a mix and the parts together are exactly the seeds.
pub fn seeds(part: usize, parts: usize, default: usize, full_count: usize) -> Vec<u64> {
    (0..count(default, full_count))
        .filter(|s| s % parts == part)
        .map(|s| s as u64)
        .collect()
}

// ───────────────────────────── gate and slots ─────────────────────────────

static GATE: tokio::sync::Semaphore = tokio::sync::Semaphore::const_new(3);
static USED: Mutex<[bool; 10]> = Mutex::new([false; 10]);
const FIRST_ID: u8 = 200;

/// The right to run one test's clusters; at most three at a time.
pub async fn gate() -> tokio::sync::SemaphorePermit<'static> {
    GATE.acquire().await.expect("semaphore")
}

/// One address range (a test id of 200 to 209) for the life of the guard.
pub struct Slot {
    index: usize,
}

impl Slot {
    pub fn id(&self) -> u8 {
        FIRST_ID + self.index as u8
    }
}

impl Drop for Slot {
    fn drop(&mut self) {
        USED.lock().unwrap()[self.index] = false;
    }
}

/// A free address range. The caller holds a [`gate`] permit, so one is always free.
pub fn slot() -> Slot {
    let mut used = USED.lock().unwrap();
    let index = used.iter().position(|u| !u).expect("a free slot");
    used[index] = true;
    Slot { index }
}

// ───────────────────────────── sizes ─────────────────────────────

/// Makes node `i` of `c` a machine of exactly `cpu_milli`, `memory` and `disk` with no
/// reservation. Waits until the committed record shows the size. Call it before deploying.
pub async fn set_size(c: &Cluster, admin: &V2, i: usize, cpu_milli: u64, memory: u64, disk: u64) {
    let node = c.nodes[i].node.as_ref().expect("node is up");
    wait_until(
        SHORT,
        &format!("node {i} measured its facts"),
        || async move {
            let raw = node.local.get(keys::FACTS).ok()??;
            serde_json::from_slice::<FactsReport>(&raw).ok().map(|_| ())
        },
    )
    .await;
    let report = FactsReport {
        facts: MachineFacts {
            cpu_milli: Some(cpu_milli),
            memory_bytes: Some(memory),
            disk_bytes: Some(disk),
            arch: Some("amd64".into()),
            cloud: None,
            zone: None,
            instance_id: None,
            instance_type: None,
        },
        reserve: Reserve {
            cpu_milli: Some(0),
            memory_bytes: Some(0),
            disk_bytes: Some(0),
        },
    };
    node.local
        .put(keys::FACTS, &serde_json::to_vec(&report).unwrap())
        .expect("write facts");
    let want = cpu_milli as f64 / 1000.0;
    let id = c.nodes[i].id().to_string();
    wait_until(
        LONG,
        &format!("node {i}'s record shows its size"),
        || async {
            let m = admin.get(&format!("/v2/machines/{id}")).await;
            if m.status != 200 {
                return None;
            }
            let res = &m.json["resources"];
            (res["capacity"]["cpu"].as_f64() == Some(want)
                && res["allocatable"]["cpu"].as_f64() == Some(want))
            .then_some(())
        },
    )
    .await;
}

// ───────────────────────────── the webhook receiver ─────────────────────────────

/// What the receiver does with one request.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Do {
    /// Answers with this status.
    Status(u16),
    /// Closes the connection without an answer.
    Drop,
    /// Holds the request for longer than the daemon's request timeout, then answers 200.
    Stall,
}

/// One request the receiver got.
#[derive(Clone, Debug)]
pub struct Got {
    pub n: usize,
    pub path: String,
    pub event_id: Option<u64>,
    /// The attempt number of this event at this path (1-based).
    pub attempt: usize,
    pub body: Vec<u8>,
    pub did: Do,
}

type Script = Arc<dyn Fn(&str, u64, usize) -> Do + Send + Sync>;

struct HookSt {
    got: Mutex<Vec<Got>>,
    script: Mutex<Script>,
}

/// An HTTPS receiver on `127.0.0.1` whose answer for each request is decided by a script of
/// `(path, event id, attempt) -> Do`.
pub struct Hook {
    pub port: u16,
    st: Arc<HookSt>,
    task: tokio::task::JoinHandle<()>,
}

impl Drop for Hook {
    fn drop(&mut self) {
        self.task.abort();
    }
}

impl Hook {
    pub async fn start(script: impl Fn(&str, u64, usize) -> Do + Send + Sync + 'static) -> Hook {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind receiver");
        let port = listener.local_addr().expect("addr").port();
        let acceptor = crate::cw::trusted_acceptor();
        let st = Arc::new(HookSt {
            got: Mutex::new(Vec::new()),
            script: Mutex::new(Arc::new(script)),
        });
        let st2 = st.clone();
        let task = tokio::spawn(async move {
            let mut conns = tokio::task::JoinSet::new();
            loop {
                let Ok((tcp, _)) = listener.accept().await else {
                    continue;
                };
                let acceptor = acceptor.clone();
                let st = st2.clone();
                conns.spawn(async move {
                    let Ok(tls) = acceptor.accept(tcp).await else {
                        return;
                    };
                    let svc = hyper::service::service_fn(move |req| {
                        let st = st.clone();
                        async move { serve(st, req).await }
                    });
                    let _ = hyper::server::conn::http1::Builder::new()
                        .serve_connection(TokioIo::new(tls), svc)
                        .await;
                });
                while conns.try_join_next().is_some() {}
            }
        });
        Hook { port, st, task }
    }

    pub fn url_at(&self, path: &str) -> String {
        format!("https://127.0.0.1:{}{path}", self.port)
    }

    pub fn got(&self) -> Vec<Got> {
        self.st.got.lock().unwrap().clone()
    }

    /// From now on every request is answered with `status`.
    pub fn answer(&self, status: u16) {
        *self.st.script.lock().unwrap() = Arc::new(move |_, _, _| Do::Status(status));
    }
}

async fn serve(
    st: Arc<HookSt>,
    req: hyper::Request<hyper::body::Incoming>,
) -> Result<hyper::Response<Full<Bytes>>, std::io::Error> {
    let (parts, body) = req.into_parts();
    let body = body
        .collect()
        .await
        .map(|b| b.to_bytes().to_vec())
        .unwrap_or_default();
    let event_id = parts
        .headers
        .get("x-nca-event-id")
        .and_then(|v| v.to_str().ok())
        .and_then(|v| v.parse::<u64>().ok());
    let path = parts.uri.path().to_string();
    let (did, _) = {
        let script = st.script.lock().unwrap().clone();
        let mut g = st.got.lock().unwrap();
        let attempt = g
            .iter()
            .filter(|r| r.event_id == event_id && r.path == path)
            .count()
            + 1;
        let did = script(&path, event_id.unwrap_or(0), attempt);
        let n = g.len() + 1;
        g.push(Got {
            n,
            path: path.clone(),
            event_id,
            attempt,
            body,
            did,
        });
        (did, attempt)
    };
    match did {
        Do::Drop => Err(std::io::Error::new(
            std::io::ErrorKind::ConnectionAborted,
            "the receiver drops the connection",
        )),
        Do::Stall => {
            tokio::time::sleep(Duration::from_secs(8)).await;
            Ok(hyper::Response::new(Full::new(Bytes::new())))
        }
        Do::Status(s) => Ok(hyper::Response::builder()
            .status(s)
            .body(Full::new(Bytes::new()))
            .expect("response")),
    }
}

// ───────────────────────────── stop order (COR-213) ─────────────────────────────

/// What a [`StopWatch`] saw of the pods of one app.
#[derive(Clone, Debug, Default)]
pub struct Stops {
    /// Addresses of containers the runtime was asked to stop, with whether `<app>.internal`
    /// still held that address on a controller the moment the stop call was seen.
    pub stopped: Vec<(String, bool)>,
    /// Statuses of the pods whose container the runtime had been asked to stop, seen while the
    /// container still ran: `(address, status)`.
    pub while_stopping: BTreeSet<(String, String)>,
    pub samples: usize,
    /// For each stop seen while a resolver still held the address: which controller, whether it
    /// is the machine that was asked to stop the container, and how long after the call.
    pub held_detail: Vec<String>,
    /// The subset of `held_detail` on the very machine that stopped the container.
    pub held_on_stopping_machine: Vec<String>,
}

/// Samples, for the given apps: the runtime's new `stop` calls, whether the resolver of every
/// controller still holds the stopped container's address, and the status `apps.pods` gives that
/// pod while its container still runs. The test calls [`StopSampler::sample`] in a loop next to
/// the operations it watches.
pub struct StopSampler {
    apps: Vec<String>,
    seen_seq: u64,
    stopped_ips: std::collections::BTreeMap<String, BTreeSet<String>>,
    pub out: std::collections::BTreeMap<String, Stops>,
}

impl StopSampler {
    pub fn new(world: &FakeWorld, apps: &[&str]) -> StopSampler {
        StopSampler {
            apps: apps.iter().map(|a| a.to_string()).collect(),
            seen_seq: world.last_seq(),
            stopped_ips: apps
                .iter()
                .map(|a| (a.to_string(), BTreeSet::new()))
                .collect(),
            out: apps
                .iter()
                .map(|a| (a.to_string(), Stops::default()))
                .collect(),
        }
    }

    pub async fn sample(&mut self, f: &crate::rt::Rt) {
        let world = f.c.world.clone();
        let calls = world.calls_since(self.seen_seq);
        if let Some(last) = calls.last() {
            self.seen_seq = last.seq;
        }
        let all = world.containers();
        for call in calls.iter().filter(|c| c.op == Op::Stop) {
            let Some(alloc) = call.alloc.as_deref() else {
                continue;
            };
            let app = alloc.split('/').next().unwrap_or("").to_string();
            if !self.out.contains_key(&app) {
                continue;
            }
            let cont = all.iter().find(|c| {
                Some(&c.id) == call.container.as_ref()
                    || Some(&c.spec.name) == call.container.as_ref()
            });
            let Some(ip) = cont.and_then(|c| c.spec.ip).map(|ip| ip.to_string()) else {
                continue;
            };
            let mut held = false;
            let age = call.at.elapsed().as_millis();
            for i in 0..f.c.nodes.len() {
                if f.c.nodes[i].up()
                    && f.c.nodes[i].machine.is_some()
                    && f.dns(i, &app).unwrap_or_default().contains(&ip)
                {
                    held = true;
                    let what = format!(
                        "{ip} still answered by controller {i} {age} ms after the stop call on machine {}",
                        call.machine
                    );
                    let entry = self.out.get_mut(&app).unwrap();
                    if i == call.machine {
                        entry.held_on_stopping_machine.push(what.clone());
                    }
                    entry.held_detail.push(what);
                }
            }
            self.out
                .get_mut(&app)
                .unwrap()
                .stopped
                .push((ip.clone(), held));
            self.stopped_ips.get_mut(&app).unwrap().insert(ip);
        }
        for app in self.apps.clone() {
            let r = f.api().get(&format!("/v2/apps/{}/pods", enc(&app))).await;
            if r.status != 200 {
                continue;
            }
            let entry = self.out.get_mut(&app).unwrap();
            entry.samples += 1;
            for p in r.items() {
                let ip = p["addresses"][0].as_str().unwrap_or("").to_string();
                if self.stopped_ips[&app].contains(&ip) {
                    entry
                        .while_stopping
                        .insert((ip, p["status"].as_str().unwrap_or("").to_string()));
                }
            }
        }
    }
}

/// `value` as a JSON string for messages, shortened.
pub fn short(v: &Value) -> String {
    let s = v.to_string();
    if s.len() > 400 {
        format!("{}...", &s[..400])
    } else {
        s
    }
}

/// How long a test waits for a cluster-wide rollout of several apps.
pub const ROLLOUT: Duration = Duration::from_secs(180);

/// The elapsed time since `t0` in seconds, for messages.
pub fn since(t0: Instant) -> f64 {
    t0.elapsed().as_secs_f64()
}

/// A JSON object with `k: v` pairs; shorthand for the assertions on small answers.
pub fn obj(pairs: &[(&str, Value)]) -> Value {
    let mut m = serde_json::Map::new();
    for (k, v) in pairs {
        m.insert((*k).to_string(), v.clone());
    }
    Value::Object(m)
}

pub fn unused() -> Value {
    json!(null)
}
