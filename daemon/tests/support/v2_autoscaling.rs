//! Helpers of the autoscaling and metrics tests (`v2_autoscaling.rs`, `t5_load_and_churn.rs`):
//! test ids 104-109. Included with `#[path = "support/v2_autoscaling.rs"] mod asc;` (so
//! `support/mod.rs` stays untouched).
//!
//! # What a test sees
//!
//! - [`Lab`]: N in-process nodes (the first `controllers` are controllers, up to three voters,
//!   the rest workers) with an admin credential, living in one of six lanes (test ids 104-109)
//!   and at most three clusters at a time (DECISIONS 23: a quiet machine).
//! - The autoscaled count is read as `AppStatus.desired_pods` ([`Lab::desired`]); the declaration
//!   (`GET /v2/apps/{id}`) never shows it. The harness evaluates every 250 ms
//!   (`NodeConfig.autoscale_interval`), and an autoscaled pod's usage is sampled at the same pace;
//!   a fixed-scale pod is sampled every 30 s.
//! - Load is scripted on the fake Docker: `world.set_cpu("app/main/<slot>", milli)`,
//!   `world.set_memory(...)` (added with this package), `world.set_stats_failing(...)`. [`Lab::cpu`]
//!   and [`Lab::mem`] set every slot of an app at once.
//! - [`ceil_div`] and [`clamp`] are the plan's formula in integers: the oracle of the tables.
//!
//! # Staging a decision
//!
//! The fake's usage does not depend on the pod count, so a CPU rule that sees a mean above its
//! target keeps growing the count at every cooldown. A test that wants exactly ONE decision
//! gives the policy a long cooldown (the first change of an app is never delayed), or changes the
//! load as soon as it saw the change.

#![allow(dead_code)]

use crate::support::cluster::{Cluster, LONG, NodeOpts, SHORT};
use crate::support::v2::*;
use crate::support::wait_until;
use nabedra_container_apps::cluster::keys;
use nabedra_container_apps::types::{FactsReport, MachineFacts, MachineId, Reserve};
use serde_json::{Value, json};
use std::collections::BTreeMap;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

pub const MIB: u64 = 1 << 20;
pub const GIB: u64 = 1 << 30;
/// Highest slot number a load helper scripts (counts above it are never asked for).
pub const SLOTS: u32 = 40;

// ───────────────────────────── lanes ─────────────────────────────

static LANES: [tokio::sync::Mutex<()>; 6] = [const { tokio::sync::Mutex::const_new(()) }; 6];
/// At most this many clusters run at once.
static RUNNING: tokio::sync::Semaphore = tokio::sync::Semaphore::const_new(3);
const FIRST_ID: u8 = 104;

/// The right to run one cluster in one lane.
pub struct LaneGuard {
    _lane: tokio::sync::MutexGuard<'static, ()>,
    _slot: tokio::sync::SemaphorePermit<'static>,
}

/// Takes lane `n` (0..6) for the life of the guard; the test id is `104 + n`.
pub async fn lane(n: usize) -> (LaneGuard, u8) {
    let slot = RUNNING.acquire().await.expect("semaphore");
    let guard = LANES[n].lock().await;
    (
        LaneGuard {
            _lane: guard,
            _slot: slot,
        },
        FIRST_ID + n as u8,
    )
}

// ───────────────────────────── the plan's arithmetic ─────────────────────────────

/// `ceil(a / b)` for positive integers.
pub fn ceil_div(a: u64, b: u64) -> u64 {
    assert!(b > 0);
    a.div_ceil(b)
}

/// The count a CPU or memory rule recommends (plan `scaling.md`): `ceil(n * observed_mean /
/// target)`, with the mean and the target in percent of the request. `used` and `request` are
/// the mean usage and the request of one pod in the same unit (millicores or bytes), `target`
/// an integer percent.
pub fn rec_usage(n: u64, used: u64, request: u64, target: u64) -> u64 {
    ceil_div(n * used * 100, request * target)
}

/// `clamp(x, min, max)` as the policy applies it.
pub fn clamp(x: u64, min: u64, max: u64) -> u64 {
    x.max(min).min(max)
}

// ───────────────────────────── declarations ─────────────────────────────

/// A pod of `cpu` cores and `memory_mib` MiB (the default image, port 8080 so the harness's
/// TCP readiness probe answers).
pub fn asvc(id: &str, cpu: f64, memory_mib: u64) -> AppJson {
    app_json(id).cpu(cpu).memory(memory_mib * MIB)
}

/// `{"type":"cpu","target":t}`.
pub fn r_cpu(target: f64) -> Value {
    json!({"type": "cpu", "target": target})
}
/// `{"type":"memory","target":t}`.
pub fn r_mem(target: f64) -> Value {
    json!({"type": "memory", "target": target})
}
/// A custom rule of `source` (`external` or `app`) with `aggregation` (`total` or `mean`) and
/// `max_age` in milliseconds.
pub fn r_custom(name: &str, target: f64, aggregation: &str, source: &str, max_age: u64) -> Value {
    json!({"type": "custom", "name": name, "target": target, "aggregation": aggregation,
           "source": source, "max_age": max_age})
}
/// An external total rule (the one that works at zero pods).
pub fn r_ext(name: &str, target: f64, max_age: u64) -> Value {
    r_custom(name, target, "total", "external", max_age)
}

/// An `Autoscale` object with every field given (cooldowns in milliseconds).
pub fn policy(min: u32, max: u32, rules: Vec<Value>, up_ms: u64, down_ms: u64) -> Value {
    json!({"min": min, "max": max, "rules": rules,
           "scale_up_cooldown": up_ms, "scale_down_cooldown": down_ms})
}

/// `app` with this `scale` (an integer or a [`policy`]).
pub fn with_scale(app: AppJson, scale: Value) -> AppJson {
    app.set("scale", scale)
}

// ───────────────────────────── machine sizes ─────────────────────────────

/// A reservation so large that a machine holding it has no allocatable room.
pub fn hidden() -> Reserve {
    Reserve {
        cpu_milli: Some(1 << 40),
        memory_bytes: Some(1 << 60),
        disk_bytes: Some(1 << 60),
    }
}

/// An exact machine size (zero reservation): `cpu` cores, `memory_mib` MiB, `disk_gib` GiB,
/// amd64, no zone.
#[derive(Clone, Debug)]
pub struct Size {
    pub cpu_milli: u64,
    pub memory: u64,
    pub disk: u64,
}

impl Size {
    pub fn exact(cpu: f64, memory_mib: u64, disk_gib: u64) -> Size {
        Size {
            cpu_milli: (cpu * 1000.0).round() as u64,
            memory: memory_mib * MIB,
            disk: disk_gib * GIB,
        }
    }
    /// A machine that holds everything a table test asks for.
    pub fn big() -> Size {
        Size::exact(64.0, 128 * 1024, 500)
    }
    fn report(&self) -> FactsReport {
        FactsReport {
            facts: MachineFacts {
                cpu_milli: Some(self.cpu_milli),
                memory_bytes: Some(self.memory),
                disk_bytes: Some(self.disk),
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
        }
    }
}

// ───────────────────────────── the lab ─────────────────────────────

/// A cluster of in-process nodes with an admin credential, living in one lane.
pub struct Lab {
    pub c: Cluster,
    pub admin: String,
    /// Nodes `0..controllers` are controllers.
    pub controllers: usize,
    _lane: LaneGuard,
}

impl Lab {
    /// `nodes` nodes: node 0 inits, the next `controllers - 1` join as controllers (three
    /// voters from `controllers >= 3`), the rest as workers. Every node measures the real host.
    pub async fn new(lane_no: usize, nodes: usize, controllers: usize) -> Lab {
        let (guard, id) = lane(lane_no).await;
        let mut c = Cluster::new(id).await;
        for _ in 0..nodes {
            c.add_node(NodeOpts::default()).await;
        }
        c.init(0).await;
        let admin = admin_credential(&c);
        let mut lab = Lab {
            c,
            admin,
            controllers: 1,
            _lane: guard,
        };
        for i in 1..controllers {
            lab.join(i, true).await;
            lab.controllers = i + 1;
        }
        if controllers >= 3 {
            lab.c.wait_voters(3).await;
        }
        for i in controllers..nodes {
            lab.join(i, false).await;
        }
        lab
    }

    /// `controllers` controllers and `workers` workers on one multi-use join token (T5's
    /// fleet). `tweak` slows the per-node loops to a pace many daemons in one process sustain.
    /// Returns when every machine shows `active`.
    pub async fn big(
        lane_no: usize,
        controllers: usize,
        workers: usize,
        tweak: fn(&mut nabedra_container_apps::NodeConfig),
    ) -> Lab {
        let (guard, id) = lane(lane_no).await;
        let mut c = Cluster::new(id).await;
        c.tweak = Some(tweak);
        for _ in 0..controllers + workers {
            c.add_node(NodeOpts::default()).await;
        }
        c.init(0).await;
        let admin = admin_credential(&c);
        let mut lab = Lab {
            c,
            admin,
            controllers: 1,
            _lane: guard,
        };
        for i in 1..controllers {
            lab.join(i, true).await;
            lab.controllers = i + 1;
        }
        if controllers >= 3 {
            lab.c.wait_voters(3).await;
        }
        let token = lab.c.join_token(Some("1h"), Some(workers as u32)).await;
        for i in controllers..controllers + workers {
            lab.c
                .try_join(i, i % controllers, &token)
                .await
                .unwrap_or_else(|e| panic!("join node {i}: {e}"));
            lab.bounce(i).await;
        }
        let want = controllers + workers;
        let api = lab.api();
        wait_until(
            Duration::from_secs(300),
            &format!("{want} machines active"),
            || {
                let api = api.clone();
                async move {
                    let r = api.get("/v2/machines?limit=1000&status=active").await;
                    (r.status == 200 && r.items().len() == want).then_some(())
                }
            },
        )
        .await;
        lab
    }

    /// One controller that runs everything.
    pub async fn one(lane_no: usize) -> Lab {
        Lab::new(lane_no, 1, 1).await
    }

    /// One controller whose size is exactly `size`.
    pub async fn one_sized(lane_no: usize, size: &Size) -> Lab {
        let lab = Lab::new(lane_no, 1, 1).await;
        lab.inject(0, size).await;
        lab
    }

    /// Three controllers (three voters).
    pub async fn three(lane_no: usize) -> Lab {
        Lab::new(lane_no, 3, 3).await
    }

    async fn join(&mut self, idx: usize, controller: bool) -> MachineId {
        let scope = if controller {
            "join-control-plane"
        } else {
            "join"
        };
        let token = self
            .c
            .admin()
            .await
            .create_token(scope, Some("10m"), Some(1))
            .await
            .expect("create join token")
            .1;
        let peer = self.c.any_up_except(idx);
        let id = self
            .c
            .try_join(idx, peer, &token)
            .await
            .unwrap_or_else(|e| panic!("join node {idx}: {e}"));
        self.bounce(idx).await;
        self.c.wait_joined(id).await;
        id
    }

    /// Adds a worker of exactly `size` to the running cluster; returns its node index.
    pub async fn add_worker(&mut self, size: &Size) -> usize {
        let idx = self.c.add_node(NodeOpts::default()).await;
        self.c.nodes[idx].cfg.reserve = hidden();
        self.join(idx, false).await;
        self.inject(idx, size).await;
        idx
    }

    /// Stops node `i` and starts it again from its data dir; waits until it serves.
    pub async fn bounce(&mut self, i: usize) {
        self.c.kill(i).await;
        self.c.start(i).await;
        if self.c.nodes[i].machine.is_some() {
            self.wait_local(i).await;
        }
    }

    /// Waits until node `i`'s own daemon says it is initialised and, for a voter, knows a leader.
    pub async fn wait_local(&self, i: usize) {
        let local = V2::node_local(&self.c, i);
        wait_until(LONG, &format!("node {i} serves /v2/local/status"), || {
            let local = local.clone();
            async move {
                let r = local.get("/v2/local/status").await;
                if r.status != 200 {
                    return None;
                }
                let s = r.json;
                (s["initialised"] == json!(true)
                    && (s["voter"] != json!(true) || !s["leader"].is_null()))
                .then_some(())
            }
        })
        .await;
    }

    /// Every controller stops and starts again from its data dir (containers keep running in
    /// the fake Docker, as when daemons die). Returns how long the cluster was down.
    pub async fn restart_controllers(&mut self) -> Duration {
        let t = Instant::now();
        for i in 0..self.controllers {
            self.c.kill(i).await;
        }
        for i in 0..self.controllers {
            self.c.start(i).await;
        }
        for i in 0..self.controllers {
            self.wait_local(i).await;
        }
        t.elapsed()
    }

    // ── machine sizes ──

    /// Makes node `i` report exactly `size` and waits until the cluster shows it.
    pub async fn inject(&self, i: usize, size: &Size) {
        wait_until(
            SHORT,
            &format!("node {i} measured its facts"),
            || async move {
                let raw = self.c.nodes[i]
                    .node
                    .as_ref()?
                    .local
                    .get(keys::FACTS)
                    .ok()??;
                serde_json::from_slice::<FactsReport>(&raw).ok().map(|_| ())
            },
        )
        .await;
        let raw = serde_json::to_vec(&size.report()).unwrap();
        self.c.nodes[i]
            .node
            .as_ref()
            .expect("node is up")
            .local
            .put(keys::FACTS, &raw)
            .expect("write facts");
        let want_cpu = size.cpu_milli as f64 / 1000.0;
        let id = self.c.nodes[i].id().to_string();
        wait_until(
            LONG,
            &format!("node {i}'s record shows its injected size"),
            || {
                let id = id.clone();
                async move {
                    let r = self.api().get(&format!("/v2/machines/{id}")).await;
                    if r.status != 200 {
                        return None;
                    }
                    let a = &r.json["resources"]["allocatable"];
                    ((a["cpu"].as_f64()? - want_cpu).abs() < 0.0005
                        && a["memory"].as_u64() == Some(size.memory))
                    .then_some(())
                }
            },
        )
        .await;
    }

    // ── clients ──

    pub fn v2(&self, i: usize) -> V2 {
        V2::node_tls(&self.c, i, Some(&self.admin))
    }

    /// Client of the first controller that is up.
    pub fn api(&self) -> V2 {
        for i in 0..self.controllers.max(1) {
            if self.c.nodes[i].up() {
                return self.v2(i);
            }
        }
        panic!("no controller is up");
    }

    pub fn id(&self, i: usize) -> String {
        self.c.nodes[i].id().to_string()
    }

    /// Index of the node that leads now.
    pub async fn leader(&self) -> usize {
        self.c.leader().await
    }

    /// A node index that is up and is not `not`.
    pub fn other_than(&self, not: usize) -> usize {
        (0..self.controllers)
            .find(|i| *i != not && self.c.nodes[*i].up())
            .expect("another controller is up")
    }

    // ── declarations ──

    /// `PUT /v2/apps/{id}`: the answer (panics unless 2xx).
    pub async fn put(&self, app: impl Into<Value>) -> Value {
        self.api().deploy(app).await.ok()
    }

    /// `PUT /v2/apps/{id}` and wait until `desired_pods` pods run.
    pub async fn put_running(&self, app: impl Into<Value>, secs: u64) -> Value {
        let app: Value = app.into();
        let id = app["id"].as_str().expect("id").to_string();
        let d = self.put(app).await;
        let want = self.desired(&id).await;
        self.wait_running(&id, want, secs).await;
        d
    }

    // ── what the cluster says ──

    /// `AppStatus` of `app` (panics unless 200).
    pub async fn status(&self, app: &str) -> Value {
        self.api().app_status(app).await.ok()
    }

    /// The current pod count (`desired_pods`: the autoscaled count, 0 for a stopped app).
    pub async fn desired(&self, app: &str) -> u64 {
        self.status(app).await["desired_pods"]
            .as_u64()
            .expect("desired_pods")
    }

    /// `desired_pods` read through node `i`, or `None` when that node cannot answer now.
    pub async fn desired_via(&self, i: usize, app: &str) -> Option<u64> {
        let r = self.v2(i).app_status(app).await;
        if r.status != 200 {
            return None;
        }
        r.json["desired_pods"].as_u64()
    }

    /// Like [`Lab::desired`] but `None` when no controller can answer now.
    pub async fn try_desired(&self, app: &str) -> Option<u64> {
        for i in 0..self.controllers.max(1) {
            if self.c.nodes[i].up() {
                if let Some(n) = self.desired_via(i, app).await {
                    return Some(n);
                }
            }
        }
        None
    }

    /// The cluster revision.
    pub async fn revision(&self) -> u64 {
        self.api().revision().await
    }

    /// Running containers of `app` in the fake Docker: slot -> container ids (more than one
    /// only during a surge).
    pub fn slots(&self, app: &str) -> BTreeMap<u32, Vec<String>> {
        let mut out: BTreeMap<u32, Vec<String>> = BTreeMap::new();
        for c in self.c.world.running_of(&format!("{app}/main/")) {
            let slot: u32 = c
                .alloc()
                .and_then(|a| a.rsplit('/').next().map(str::to_string))
                .and_then(|s| s.parse().ok())
                .expect("alloc label ends in the slot");
            out.entry(slot).or_default().push(c.id.clone());
        }
        out
    }

    /// The slot -> container id map of `app` when no slot has two containers.
    pub fn slot_ids(&self, app: &str) -> BTreeMap<u32, String> {
        self.slots(app)
            .into_iter()
            .map(|(s, mut v)| {
                assert_eq!(v.len(), 1, "{app} slot {s} has {} containers", v.len());
                (s, v.remove(0))
            })
            .collect()
    }

    /// Waits until `app` shows `want` pods placed, none pending, and the fake Docker runs exactly
    /// those slots `0..want`.
    pub async fn wait_running(&self, app: &str, want: u64, secs: u64) {
        wait_until(
            Duration::from_secs(secs),
            &format!("{app}: {want} pods running"),
            || async move {
                let r = self.api().app_status(app).await;
                if r.status != 200 {
                    return None;
                }
                let s = &r.json;
                let slots = self.slots(app);
                (s["running_pods"].as_u64() == Some(want)
                    && s["pending_pods"].as_u64() == Some(0)
                    && slots.len() as u64 == want
                    && slots.keys().copied().eq(0..want as u32)
                    && slots.values().all(|v| v.len() == 1))
                .then_some(())
            },
        )
        .await;
    }

    /// Waits until `desired_pods` of `app` is `want`.
    pub async fn wait_desired(&self, app: &str, want: u64, secs: u64) {
        let start = Instant::now();
        let mut last = None;
        loop {
            last = self.try_desired(app).await.or(last);
            if last == Some(want) {
                return;
            }
            if start.elapsed() > Duration::from_secs(secs) {
                panic!("{app}: desired_pods is {last:?} after {secs} s, wanted {want}");
            }
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
    }

    /// Asserts `desired_pods` of `app` stays `want` for `hold`, sampled every 50 ms. Returns the
    /// number of samples taken (a sampler that took none proved nothing).
    pub async fn stays_at(&self, app: &str, want: u64, hold: Duration) -> usize {
        let start = Instant::now();
        let mut n = 0;
        while start.elapsed() < hold {
            if let Some(got) = self.try_desired(app).await {
                n += 1;
                assert_eq!(
                    got,
                    want,
                    "{app}: desired_pods left {want} after {:?}",
                    start.elapsed()
                );
            }
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
        assert!(n >= 5, "{app}: only {n} samples in {hold:?}");
        n
    }

    /// Polls `desired_pods` of `app` every 50 ms until `stop` says so or `limit` passed; the
    /// result lists each distinct value with the time it was first seen.
    pub async fn watch(
        &self,
        app: &str,
        limit: Duration,
        stop: impl Fn(&Timeline) -> bool,
    ) -> Timeline {
        let mut t = Timeline {
            start: Instant::now(),
            points: Vec::new(),
        };
        while t.start.elapsed() < limit {
            if let Some(n) = self.try_desired(app).await {
                if t.points.last().map(|p| p.1) != Some(n) {
                    t.points.push((t.start.elapsed(), n));
                }
            }
            if stop(&t) {
                break;
            }
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
        t
    }

    // ── scripted load ──

    /// Every slot of `app` uses `milli` millicores of CPU from now on.
    pub fn cpu(&self, app: &str, milli: u64) {
        for i in 0..SLOTS {
            self.c.world.set_cpu(&format!("{app}/main/{i}"), milli);
        }
    }

    /// One slot of `app` uses `milli` millicores of CPU.
    pub fn cpu_of(&self, app: &str, slot: u32, milli: u64) {
        self.c.world.set_cpu(&format!("{app}/main/{slot}"), milli);
    }

    /// Every slot of `app` uses `bytes` of memory.
    pub fn mem(&self, app: &str, bytes: u64) {
        for i in 0..SLOTS {
            self.c.world.set_memory(&format!("{app}/main/{i}"), bytes);
        }
    }

    /// One slot of `app` uses `bytes` of memory.
    pub fn mem_of(&self, app: &str, slot: u32, bytes: u64) {
        self.c
            .world
            .set_memory(&format!("{app}/main/{slot}"), bytes);
    }

    /// No pod of `app` reports usage while `failing`.
    pub fn silence(&self, app: &str, failing: bool) {
        self.c
            .world
            .set_stats_failing(&format!("{app}/main/"), failing);
    }

    // ── metrics ──

    /// `POST /v2/apps/{app}/metrics` as admin through node `i`.
    pub async fn push_via(
        &self,
        i: usize,
        app: &str,
        name: &str,
        value: f64,
        pod_id: Option<&str>,
        timestamp: Option<i64>,
    ) -> Resp {
        self.v2(i)
            .post(
                &format!("/v2/apps/{}/metrics", enc(app)),
                json!({"name": name, "value": value, "pod_id": pod_id, "timestamp": timestamp}),
            )
            .await
    }

    /// An app-wide sample of `name` now (panics unless accepted).
    pub async fn push(&self, app: &str, name: &str, value: f64) {
        self.push_via(self.controllers.max(1) - 1, app, name, value, None, None)
            .await
            .ok();
    }

    /// A sample of `name` for one pod, at `timestamp` (milliseconds) when given.
    pub async fn push_pod(
        &self,
        app: &str,
        name: &str,
        value: f64,
        pod_id: &str,
        timestamp: Option<i64>,
    ) {
        self.push_via(0, app, name, value, Some(pod_id), timestamp)
            .await
            .ok();
    }

    /// `GET /v2/apps/{app}/metrics`.
    pub async fn app_metrics(&self, app: &str) -> Value {
        self.api()
            .get(&format!("/v2/apps/{}/metrics", enc(app)))
            .await
            .ok()
    }

    /// The PLACED pods of `app` (`GET /v2/apps/{id}/pods` without the pending entries the list
    /// also holds while the app lacks room or is scaling up, decision 31), ordered by slot.
    pub async fn pods(&self, app: &str) -> Vec<Value> {
        let mut p = self.all_pods(app).await;
        p.retain(|x| !x["machine_id"].is_null());
        p
    }

    /// Every entry of `GET /v2/apps/{id}/pods`, placed or pending, ordered by slot.
    pub async fn all_pods(&self, app: &str) -> Vec<Value> {
        let mut p = self.api().pods(app).await;
        p.sort_by_key(|x| slot_of(x["id"].as_str().unwrap_or("")));
        p
    }

    /// Pod ids of `app` ordered by slot.
    pub async fn pod_ids(&self, app: &str) -> Vec<String> {
        self.pods(app)
            .await
            .iter()
            .map(|p| p["id"].as_str().expect("pod id").to_string())
            .collect()
    }

    // ── capacity watch ──

    /// Watches `GET /v2/machines` for a machine whose `available` is negative in any dimension.
    pub fn watch_capacity(&self) -> CapWatch {
        CapWatch::start(self.api())
    }

    pub async fn shutdown(mut self) {
        self.c.shutdown_all().await;
    }
}

/// The slot of a pod id `app:slot:allocated_at`.
pub fn slot_of(pod_id: &str) -> u32 {
    pod_id
        .split(':')
        .nth(1)
        .and_then(|s| s.parse().ok())
        .unwrap_or(u32::MAX)
}

/// The values `desired_pods` took and when each was first seen.
#[derive(Clone, Debug)]
pub struct Timeline {
    pub start: Instant,
    /// (time since the start, count).
    pub points: Vec<(Duration, u64)>,
}

impl Timeline {
    pub fn last(&self) -> Option<u64> {
        self.points.last().map(|p| p.1)
    }
    pub fn counts(&self) -> Vec<u64> {
        self.points.iter().map(|p| p.1).collect()
    }
    /// The time `count` was first seen.
    pub fn first_at(&self, count: u64) -> Option<Duration> {
        self.points.iter().find(|p| p.1 == count).map(|p| p.0)
    }
    /// Seconds between consecutive changes.
    pub fn gaps(&self) -> Vec<f64> {
        self.points
            .windows(2)
            .map(|w| (w[1].0 - w[0].0).as_secs_f64())
            .collect()
    }
}

/// Watches the machines of a cluster for an over-committed one.
pub struct CapWatch {
    stop: Arc<AtomicBool>,
    task: tokio::task::JoinHandle<(Vec<String>, u64)>,
}

impl CapWatch {
    fn start(api: V2) -> CapWatch {
        let stop = Arc::new(AtomicBool::new(false));
        let flag = stop.clone();
        let task = tokio::spawn(async move {
            let mut violations = Vec::new();
            let mut samples = 0u64;
            while !flag.load(Ordering::Relaxed) {
                let r = api.get("/v2/machines?limit=1000").await;
                if r.status == 200 {
                    samples += 1;
                    for m in r.items() {
                        let a = &m["resources"]["available"];
                        if a["cpu"].as_f64().unwrap_or(0.0) < 0.0
                            || a["memory"].as_i64().unwrap_or(0) < 0
                            || a["disk"].as_i64().unwrap_or(0) < 0
                        {
                            violations.push(format!("machine {} available {a}", m["id"]));
                        }
                    }
                }
                tokio::time::sleep(Duration::from_millis(40)).await;
            }
            (violations, samples)
        });
        CapWatch { stop, task }
    }

    /// Stops watching: (violations seen, samples taken).
    pub async fn finish(self) -> (Vec<String>, u64) {
        self.stop.store(true, Ordering::Relaxed);
        self.task.await.expect("watch task")
    }
}

/// `cpu` of a `Quantity` JSON in millicores.
pub fn milli_of(q: &Value) -> i64 {
    (q["cpu"].as_f64().expect("cpu") * 1000.0).round() as i64
}

/// Approximate equality of two floats.
pub fn near(a: f64, b: f64, tol: f64) -> bool {
    (a - b).abs() <= tol
}
