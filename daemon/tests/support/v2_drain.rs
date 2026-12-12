//! Helpers of the machine-drain tests (`v2_drain.rs`): a drain is surge-then-retire (decision
//! 24, rubric COR-016), so what these tests look at is the app, sampled fast, through the whole
//! drain. Included by the test file with `#[path = "support/v2_drain.rs"] mod dr;` next to
//! `#[path = "support/v2_machines.rs"] mod mach;` (whose `Fleet` it reuses).
//!
//! # What is in here
//!
//! - fleets: [`fleet`] (one tiny controller that takes no pod, then workers) and [`fleet3`]
//!   (three tiny controllers, voters, then workers); [`app`] builds a pod-sized app.
//! - [`Watch`]: a task that, every 30 ms, reads `AppStatus`, `apps.pods`, the fake Docker's
//!   running containers (each one asked its ready probe, so the container side is judged
//!   without the status endpoint), `<app>.internal` in every node's resolver table and the
//!   upstreams of the routes an ingress node loaded. [`judge`] turns the samples into a
//!   [`Report`] of violations.
//! - [`lives`] / [`moves`]: the `pod.*` events of an app as one timeline per pod, and the pairs
//!   (draining copy, replacement) of a drain.
//! - [`note`]: appends a measured line to `drain-timelines.log` (and prints it).
//!
//! Test ids 200..=207 give the loopback range `127.<id>.x.y` (picked free: 1-7, 40-137, 160-173
//! and 197 are taken by other files; see the report).

#![allow(dead_code)]

use crate::mach::{self, Fleet, Spec};
use crate::support::fakes::{FakeWorld, Op};
use crate::support::v2::*;
use crate::support::wait_until;
use nabedra_container_apps::ContainerRuntime;
use nabedra_container_apps::types::{ContainerId, HealthCheck, Probe, now_ms};
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};
use std::net::Ipv4Addr;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

pub const FIRST_ID: u8 = 200;
pub const MIB: u64 = 1 << 20;
pub const GIB: u64 = 1 << 30;
/// The hold a replacement stays healthy before its draining copy goes (v2.md 11.4: 10 s).
pub const HOLD_MS: i64 = 10_000;

pub fn secs(n: u64) -> Duration {
    Duration::from_secs(n)
}

// ───────────────────────────── fleets and apps ─────────────────────────────

/// A controller that takes no pod of these tests.
pub fn tiny() -> Spec {
    Spec::exact(0.1, 64, 10)
}

/// A worker: 2 cores, 4 GiB, 50 GiB.
pub fn worker() -> Spec {
    Spec::exact(2.0, 4096, 50)
}

/// Lane `lane_no` (0..8): one tiny controller (node 0) and `workers` workers (nodes 1..).
pub async fn fleet(lane_no: usize, workers: usize) -> Fleet {
    mach::set_first_id(FIRST_ID);
    let mut specs = vec![tiny()];
    specs.extend((0..workers).map(|_| worker()));
    Fleet::exact(lane_no, specs, 1).await
}

/// Like [`fleet`], with `tweak` applied to every node's configuration before it starts (a
/// slower scheduler interval, for instance).
pub async fn fleet_tuned(
    lane_no: usize,
    workers: usize,
    tweak: fn(&mut nabedra_container_apps::NodeConfig),
) -> Fleet {
    mach::set_first_id(FIRST_ID);
    let mut specs = vec![tiny()];
    specs.extend((0..workers).map(|_| worker()));
    let mut f = Fleet::empty(lane_no, specs.len(), true).await;
    for n in &mut f.c.nodes {
        tweak(&mut n.cfg);
    }
    f.init0(nabedra_container_apps::types::ReserveRequest::default())
        .await;
    for i in 1..specs.len() {
        f.join_worker(i, nabedra_container_apps::types::ReserveRequest::default())
            .await;
    }
    f.inject_all(&specs, 0).await;
    f
}

/// Lane `lane_no`: three tiny controllers (voters, nodes 0..3) and `workers` workers.
pub async fn fleet3(lane_no: usize, workers: usize) -> Fleet {
    mach::set_first_id(FIRST_ID);
    let mut specs = vec![tiny(); 3];
    specs.extend((0..workers).map(|_| worker()));
    Fleet::exact(lane_no, specs, 3).await
}

/// A pod-sized app (0.2 cores, 128 MiB, no port so a pod is ready on the fake runtime) of its
/// own image `fixture/<id>:1`, `scale` pods.
pub fn app(id: &str, scale: u32) -> AppJson {
    mach::svc(id, 0.2, 128)
        .image(&format!("fixture/{id}:1"))
        .scale(scale)
}

// ───────────────────────────── reading ─────────────────────────────

/// The slot number in a pod id `<app>:<slot>:<allocated_at>`.
pub fn slot_of(pod_id: &str) -> u32 {
    pod_id
        .split(':')
        .nth(1)
        .and_then(|s| s.parse().ok())
        .unwrap_or_else(|| panic!("not an app pod id: {pod_id}"))
}

/// `id status ready machine gen` of every pod, for messages.
pub fn show(pods: &[Value]) -> String {
    pods.iter()
        .map(|p| {
            format!(
                "[{} {} ready={} m={} g={}]",
                p["id"],
                p["status"],
                p["ready"],
                p["machine_id"].as_str().map(|m| &m[12..]).unwrap_or("-"),
                p["generation"]
            )
        })
        .collect::<Vec<_>>()
        .join(" ")
}

/// `apps.pods` in one request (a page of up to 1000), `None` when the node did not answer.
pub async fn pods_now(api: &V2, app: &str) -> Vec<Value> {
    api.get(&format!("/v2/apps/{}/pods?limit=1000", enc(app)))
        .await
        .items()
}

/// Pods of `app` placed on `machine_id`.
pub async fn pods_of_on(api: &V2, app: &str, machine_id: &str) -> Vec<Value> {
    pods_now(api, app)
        .await
        .into_iter()
        .filter(|p| p["machine_id"] == json!(machine_id))
        .collect()
}

/// Waits until every `(app, n)`: `n` ready pods, none pending, state `ready`; the pods listed
/// are exactly `n`, all ready and placed. A drain starts only after this.
pub async fn wait_serving(api: &V2, apps: &[(&str, u32)], secs_: u64) {
    for (app, n) in apps {
        let (api, app, n) = (api.clone(), app.to_string(), *n);
        wait_until(
            secs(secs_),
            &format!("{app}: {n} ready pods, state ready"),
            || {
                let (api, app) = (api.clone(), app.clone());
                async move {
                    let s = api.app_status(&app).await;
                    if s.status != 200 {
                        return None;
                    }
                    let j = &s.json;
                    let pods = pods_now(&api, &app).await;
                    (j["ready_pods"] == json!(n)
                        && j["running_pods"] == json!(n)
                        && j["pending_pods"] == json!(0)
                        && j["state"] == json!("ready")
                        && pods.len() == n as usize
                        && pods.iter().all(|p| p["ready"] == json!(true)))
                    .then_some(())
                }
            },
        )
        .await;
    }
}

/// Waits until the machine at node `i` holds a pod of `app` and returns its node index
/// (the first one listed).
pub async fn host_of(f: &Fleet, app: &str) -> usize {
    let pods = pods_now(&f.api(), app).await;
    let m = pods[0]["machine_id"].as_str().expect("placed");
    f.idx_of(m).expect("a node of the fleet")
}

/// The id of the newest event (0 when none).
pub async fn cursor(api: &V2) -> u64 {
    api.list_all("/v2/events", &[])
        .await
        .last()
        .and_then(|e| e["id"].as_u64())
        .unwrap_or(0)
}

/// Appends one line to `drain-timelines.log` (in this tester's scripts folder) and prints it.
pub fn note(line: &str) {
    use std::io::Write;
    eprintln!("{line}");
    if let Ok(mut f) = std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open("/home/dev/nca110/q2-scripts/drain-timelines.log")
    {
        let _ = writeln!(f, "{line}");
    }
}

// ───────────────────────────── sampling ─────────────────────────────

/// One look at one app.
#[derive(Clone, Debug, Default)]
pub struct AppSample {
    /// `AppStatus` (`Null`: no node answered).
    pub status: Value,
    pub pods: Vec<Value>,
    /// Alloc label `<app>/main/<slot>` -> running containers that answer their ready probe.
    pub ctr_ready: BTreeMap<String, usize>,
    /// Alloc label -> running containers (probe or not).
    pub ctr_running: BTreeMap<String, usize>,
    /// (node, addresses of `<app>.internal` in its resolver table) for the nodes that have the name.
    pub dns: Vec<(usize, usize)>,
    /// (node, upstreams of the app's routes) for the nodes that loaded some.
    pub routes: Vec<(usize, usize)>,
}

impl AppSample {
    pub fn readable(&self) -> bool {
        self.status.is_object()
    }
    pub fn desired(&self) -> u64 {
        self.status["desired_pods"].as_u64().unwrap_or(0)
    }
    pub fn ready(&self) -> u64 {
        self.status["ready_pods"].as_u64().unwrap_or(0)
    }
    /// Placed pods that are not being retired or stopped.
    pub fn serving_pods(&self) -> Vec<&Value> {
        self.pods
            .iter()
            .filter(|p| !p["machine_id"].is_null())
            .filter(|p| !matches!(p["status"].as_str(), Some("draining" | "stopped")))
            .collect()
    }
}

#[derive(Clone, Debug)]
pub struct Sample {
    /// When the sample began (its first read).
    pub at_ms: i64,
    /// When its last read ended: a sample that ended before an event saw nothing of it.
    pub end_ms: i64,
    pub apps: BTreeMap<String, AppSample>,
}

#[derive(Clone, Copy, Debug)]
pub struct WatchOpts {
    pub every_ms: u64,
    pub dns: bool,
    pub routes: bool,
}

impl Default for WatchOpts {
    fn default() -> Self {
        WatchOpts {
            every_ms: 30,
            dns: false,
            routes: false,
        }
    }
}

/// Reads `path` from the first controller that answers 200. A node that is down panics inside
/// the client, so each request runs in its own task.
async fn get_ok(clients: &[V2], start: usize, path: &str) -> Option<Value> {
    for k in 0..clients.len() {
        let c = clients[(start + k) % clients.len()].clone();
        let p = path.to_string();
        if let Ok(r) = tokio::spawn(async move { c.get(&p).await }).await
            && r.status == 200
        {
            return Some(r.json);
        }
    }
    None
}

/// A running sampler. [`Watch::finish`] stops it and returns the samples.
pub struct Watch {
    stop: Arc<AtomicBool>,
    task: tokio::task::JoinHandle<Vec<Sample>>,
}

impl Watch {
    /// Samples `apps` every `opts.every_ms` through the controllers of `f` (the first one is
    /// asked first; a controller that is down is skipped).
    /// With `dns`/`routes`, the node views and proxies of the nodes that are up are read too
    /// (a node restarted later keeps its old view cache clone: do not ask for them in a test
    /// that restarts nodes).
    pub fn start(f: &Fleet, apps: &[&str], opts: WatchOpts) -> Watch {
        let clients: Vec<V2> = (0..f.controllers.max(1)).map(|i| f.v2(i)).collect();
        let world: Arc<FakeWorld> = f.c.world.clone();
        let views: Vec<_> =
            f.c.nodes
                .iter()
                .map(|n| {
                    n.node
                        .as_ref()
                        .and_then(|n| n.cluster.as_ref())
                        .map(|c| c.view.clone())
                })
                .collect();
        let proxies: Vec<_> = f.c.nodes.iter().map(|n| n.proxy.clone()).collect();
        let apps: Vec<String> = apps.iter().map(|a| a.to_string()).collect();
        let stop = Arc::new(AtomicBool::new(false));
        let flag = stop.clone();
        let task = tokio::spawn(async move {
            let check = HealthCheck {
                probe: Probe::Http {
                    path: "/h?probe=ready".into(),
                    port: None,
                },
                interval: "1s".into(),
                timeout: "1s".into(),
                retries: 1,
            };
            let mut out = Vec::new();
            let mut turn = 0usize;
            while !flag.load(Ordering::Relaxed) {
                turn += 1;
                let at_ms = now_ms();
                let mut sample = Sample {
                    at_ms,
                    end_ms: at_ms,
                    apps: BTreeMap::new(),
                };
                for app in &apps {
                    let mut s = AppSample::default();
                    if let Some(j) =
                        get_ok(&clients, turn, &format!("/v2/apps/{}/status", enc(app))).await
                    {
                        s.status = j;
                    }
                    if let Some(j) = get_ok(
                        &clients,
                        turn,
                        &format!("/v2/apps/{}/pods?limit=1000", enc(app)),
                    )
                    .await
                    {
                        s.pods = j["items"].as_array().cloned().unwrap_or_default();
                    }
                    for c in world.running_of(&format!("{app}/main/")) {
                        let alloc = c.alloc().unwrap_or_default();
                        *s.ctr_running.entry(alloc.clone()).or_default() += 1;
                        if world
                            .runtime(c.machine)
                            .probe(&ContainerId(c.id.clone()), Ipv4Addr::UNSPECIFIED, &check)
                            .await
                        {
                            *s.ctr_ready.entry(alloc).or_default() += 1;
                        }
                    }
                    if opts.dns {
                        for (i, v) in views.iter().enumerate() {
                            let Some(view) = v.as_ref().and_then(|v| v.current()) else {
                                continue;
                            };
                            let table = nabedra_container_apps::net::dns::table_from_view(&view);
                            if let Some(ips) = table.records.get(&format!("{app}.internal")) {
                                s.dns.push((i, ips.len()));
                            }
                        }
                    }
                    if opts.routes {
                        for (i, p) in proxies.iter().enumerate() {
                            let n: usize = p
                                .last_routes()
                                .iter()
                                .filter(|r| &r.app == app)
                                .map(|r| r.upstreams.len())
                                .sum();
                            if n > 0 {
                                s.routes.push((i, n));
                            }
                        }
                    }
                    sample.apps.insert(app.clone(), s);
                }
                sample.end_ms = now_ms();
                out.push(sample);
                tokio::time::sleep(Duration::from_millis(opts.every_ms)).await;
            }
            out
        });
        Watch { stop, task }
    }

    pub async fn finish(self) -> Vec<Sample> {
        self.stop.store(true, Ordering::Relaxed);
        self.task.await.expect("sampler task")
    }
}

// ───────────────────────────── judging ─────────────────────────────

/// What a sampled app must satisfy.
pub struct Judge {
    /// The ready count the app must have at a sample: (time, desired in the status) -> floor.
    pub floor: Box<dyn Fn(i64, u64) -> u64 + Send + Sync>,
    /// Every slot below the floor has a ready pod (status side) and a probe-ready container
    /// (container side) at every sample.
    pub slots: bool,
    /// `<app>.internal` and the routes list at least the floor at every sample that has them.
    pub endpoints: bool,
    /// A rollout surge pod may share a machine with the copy it replaces.
    pub colocate_ok: bool,
    /// From this time (Unix ms) on, the app may read `degraded` (decision 47: fewer ready pods on
    /// reachable machines than desired, for instance after a machine died). Before it, and for
    /// the whole run by default, `degraded` is a violation: a drain move and a scale-up never
    /// make an app `degraded` (decisions 47 and 61).
    pub degraded_from: i64,
}

impl Judge {
    /// The floor is the app's desired count.
    pub fn desired() -> Judge {
        Judge {
            floor: Box::new(|_, d| d),
            slots: true,
            endpoints: true,
            colocate_ok: false,
            degraded_from: i64::MAX,
        }
    }
    pub fn colocate(mut self) -> Judge {
        self.colocate_ok = true;
        self
    }
    pub fn fixed(n: u64) -> Judge {
        Judge {
            floor: Box::new(move |_, _| n),
            slots: true,
            endpoints: true,
            colocate_ok: false,
            degraded_from: i64::MAX,
        }
    }
    pub fn floor(f: impl Fn(i64, u64) -> u64 + Send + Sync + 'static) -> Judge {
        Judge {
            floor: Box::new(f),
            slots: true,
            endpoints: true,
            colocate_ok: false,
            degraded_from: i64::MAX,
        }
    }
}

#[derive(Debug, Default)]
pub struct Report {
    pub app: String,
    pub samples: usize,
    pub readable: usize,
    pub min_ready: Option<u64>,
    pub max_ready: u64,
    pub max_desired: u64,
    pub states: BTreeSet<String>,
    /// Most copies of one slot listed at once (placed pods, any status).
    pub max_copies: usize,
    /// Most slots with two listed copies at once.
    pub max_moving: usize,
    pub dns_samples: usize,
    pub route_samples: usize,
    pub violations: Vec<String>,
}

impl Report {
    #[track_caller]
    pub fn assert_ok(&self) {
        assert!(
            self.violations.is_empty(),
            "{}: {} violation(s) in {} samples; first: {:#?}\nreport: {:?}",
            self.app,
            self.violations.len(),
            self.samples,
            &self.violations[..self.violations.len().min(8)],
            Report {
                violations: Vec::new(),
                ..self.clone_light()
            }
        );
    }

    fn clone_light(&self) -> Report {
        Report {
            app: self.app.clone(),
            samples: self.samples,
            readable: self.readable,
            min_ready: self.min_ready,
            max_ready: self.max_ready,
            max_desired: self.max_desired,
            states: self.states.clone(),
            max_copies: self.max_copies,
            max_moving: self.max_moving,
            dns_samples: self.dns_samples,
            route_samples: self.route_samples,
            violations: Vec::new(),
        }
    }

    /// One summary line.
    pub fn line(&self) -> String {
        format!(
            "{}: {} samples ({} readable), ready_pods min {:?} max {} (desired max {}), states {:?}, \
             most copies of a slot {}, most slots moving at once {}, dns samples {}, route samples {}",
            self.app,
            self.samples,
            self.readable,
            self.min_ready,
            self.max_ready,
            self.max_desired,
            self.states,
            self.max_copies,
            self.max_moving,
            self.dns_samples,
            self.route_samples
        )
    }
}

/// Judges the samples of `app`.
pub fn judge(samples: &[Sample], app: &str, j: &Judge) -> Report {
    let mut r = Report {
        app: app.to_string(),
        samples: samples.len(),
        ..Default::default()
    };
    let mut out: Vec<(i64, String)> = Vec::new();
    for s in samples {
        let Some(a) = s.apps.get(app) else { continue };
        if !a.readable() {
            continue;
        }
        r.readable += 1;
        let (ready, desired) = (a.ready(), a.desired());
        // A sample reads the status, the pods and the containers one after the other: the floor of
        // a time applies to a sample that ended before it (one that began before an event and
        // read after it saw the world after the event).
        let floor = (j.floor)(s.end_ms, desired);
        r.min_ready = Some(r.min_ready.map_or(ready, |m| m.min(ready)));
        r.max_ready = r.max_ready.max(ready);
        r.max_desired = r.max_desired.max(desired);
        let state = a.status["state"].as_str().unwrap_or("?").to_string();
        r.states.insert(state.clone());
        if ready < floor {
            out.push((
                s.at_ms,
                format!(
                    "ready_pods {ready} < {floor} (desired {desired}, state {state}) pods {}",
                    show(&a.pods)
                ),
            ));
        }
        if matches!(state.as_str(), "failed" | "stopped")
            || (state == "degraded" && s.at_ms < j.degraded_from)
        {
            out.push((s.at_ms, format!("app state is {state}")));
        }
        // Copies of a slot: at most two, never on one machine, ids unique.
        let mut by_slot: BTreeMap<u32, Vec<&Value>> = BTreeMap::new();
        let mut ids = BTreeSet::new();
        for p in &a.pods {
            let id = p["id"].as_str().unwrap_or("");
            if !ids.insert(id.to_string()) {
                out.push((s.at_ms, format!("Pod.id {id} listed twice")));
            }
            if !p["machine_id"].is_null() {
                by_slot.entry(slot_of(id)).or_default().push(p);
            }
        }
        let mut moving = 0;
        for (slot, ps) in &by_slot {
            r.max_copies = r.max_copies.max(ps.len());
            if ps.len() > 2 {
                out.push((s.at_ms, format!("slot {slot} has {} copies", ps.len())));
            }
            if ps.len() > 1 {
                moving += 1;
            }
            let machines: BTreeSet<&str> = ps
                .iter()
                .map(|p| p["machine_id"].as_str().unwrap_or(""))
                .collect();
            if machines.len() < ps.len() && !j.colocate_ok {
                out.push((
                    s.at_ms,
                    format!(
                        "slot {slot} has two copies on one machine: {}",
                        show(&a.pods)
                    ),
                ));
            }
        }
        r.max_moving = r.max_moving.max(moving);
        if moving > 1 {
            out.push((
                s.at_ms,
                format!(
                    "{moving} slots have two listed copies at once (one per app at a time): {}",
                    show(&a.pods)
                ),
            ));
        }
        if j.slots {
            for slot in 0..floor as u32 {
                let ready_pod = a.pods.iter().any(|p| {
                    !p["machine_id"].is_null()
                        && p["ready"] == json!(true)
                        && slot_of(p["id"].as_str().unwrap_or("")) == slot
                });
                if !ready_pod {
                    out.push((
                        s.at_ms,
                        format!("slot {slot} has no ready pod: {}", show(&a.pods)),
                    ));
                }
                let alloc = format!("{app}/main/{slot}");
                if a.ctr_ready.get(&alloc).copied().unwrap_or(0) == 0 {
                    out.push((
                        s.at_ms,
                        format!(
                            "slot {slot} has no running container that passes its ready probe \
                             (running per slot {:?})",
                            a.ctr_running
                        ),
                    ));
                }
            }
        }
        if j.endpoints {
            if !a.dns.is_empty() {
                r.dns_samples += 1;
            }
            if !a.routes.is_empty() {
                r.route_samples += 1;
            }
            for (node, n) in &a.dns {
                if (*n as u64) < floor {
                    out.push((
                        s.at_ms,
                        format!("{app}.internal on node {node} lists {n} < {floor} addresses"),
                    ));
                }
            }
            for (node, n) in &a.routes {
                if (*n as u64) < floor {
                    out.push((
                        s.at_ms,
                        format!("routes of {app} on node {node} list {n} < {floor} upstreams"),
                    ));
                }
            }
        }
    }
    for (at, what) in out {
        r.violations.push(format!("@{at}: {what}"));
    }
    r
}

// ───────────────────────────── timelines ─────────────────────────────

/// One pod's life as its `pod.*` events tell it (Unix ms).
#[derive(Clone, Debug, Default)]
pub struct Life {
    pub pod_id: String,
    pub machine: String,
    pub scheduled: Option<i64>,
    pub started: Option<i64>,
    pub ready: Option<i64>,
    pub draining: Option<i64>,
    pub stopped: Option<i64>,
}

impl Life {
    pub fn slot(&self) -> u32 {
        slot_of(&self.pod_id)
    }
}

/// Every pod of `app` that has a `pod.*` event after `after`, by pod id.
pub async fn lives(api: &V2, after: u64, app: &str) -> BTreeMap<String, Life> {
    let mut out: BTreeMap<String, Life> = BTreeMap::new();
    for e in api.events_after(after, &["pod.*"]).await {
        if e["app_id"] != json!(app) {
            continue;
        }
        let Some(id) = e["data"]["pod_id"].as_str() else {
            continue;
        };
        let l = out.entry(id.to_string()).or_insert_with(|| Life {
            pod_id: id.to_string(),
            ..Default::default()
        });
        l.machine = e["data"]["machine_id"].as_str().unwrap_or("").to_string();
        let t = e["timestamp"].as_i64();
        match e["type"].as_str() {
            Some("pod.scheduled") => l.scheduled = l.scheduled.or(t),
            Some("pod.started") => l.started = l.started.or(t),
            Some("pod.ready") => l.ready = l.ready.or(t),
            Some("pod.draining") => l.draining = l.draining.or(t),
            Some("pod.stopped") => l.stopped = l.stopped.or(t),
            _ => {}
        }
    }
    out
}

/// One moved slot: the copy that was on the drained machine and its replacement.
#[derive(Clone, Debug)]
pub struct Move {
    pub slot: u32,
    pub old: Life,
    pub new: Life,
}

/// The moves of a drain of `drained` (a machine id): per slot, the pod that lived on it
/// (scheduled before `t0`) and the pod placed elsewhere after `t0`. Slots that were not moved
/// are not listed. A slot moved twice (the first target died) lists its last replacement.
pub fn moves(lives: &BTreeMap<String, Life>, drained: &str, t0: i64) -> Vec<Move> {
    let mut out = Vec::new();
    let slots: BTreeSet<u32> = lives.values().map(Life::slot).collect();
    for slot in slots {
        let of_slot: Vec<&Life> = lives.values().filter(|l| l.slot() == slot).collect();
        let Some(old) = of_slot
            .iter()
            .find(|l| l.machine == drained && l.scheduled.is_none_or(|t| t < t0))
        else {
            continue;
        };
        let mut news: Vec<&&Life> = of_slot
            .iter()
            .filter(|l| l.machine != drained && l.scheduled.is_some_and(|t| t >= t0))
            .collect();
        news.sort_by_key(|l| l.scheduled);
        if let Some(new) = news.last() {
            out.push(Move {
                slot,
                old: (**old).clone(),
                new: (***new).clone(),
            });
        }
    }
    out
}

/// A wall-clock reading and the `Instant` it was taken at, to place fake Docker calls on the
/// event clock.
#[derive(Clone, Copy)]
pub struct Clock {
    pub instant: Instant,
    pub ms: i64,
}

impl Clock {
    pub fn now() -> Clock {
        Clock {
            instant: Instant::now(),
            ms: now_ms(),
        }
    }
    pub fn wall(&self, at: Instant) -> i64 {
        if at >= self.instant {
            self.ms + (at - self.instant).as_millis() as i64
        } else {
            self.ms - (self.instant - at).as_millis() as i64
        }
    }
}

/// (start of a replacement container, stop of the draining copy's container) in wall ms for a
/// slot of `app` moved off node `drained`, from the fake Docker's call log after `since`.
pub fn container_times(
    world: &FakeWorld,
    clock: Clock,
    app: &str,
    slot: u32,
    drained: usize,
) -> (Option<i64>, Option<i64>) {
    let alloc = format!("{app}/main/{slot}");
    let calls = world.calls();
    let start = calls
        .iter()
        .filter(|c| {
            c.op == Op::Start && c.alloc.as_deref() == Some(alloc.as_str()) && c.machine != drained
        })
        .map(|c| clock.wall(c.at))
        .max();
    let stop = calls
        .iter()
        .filter(|c| {
            c.op == Op::Stop && c.alloc.as_deref() == Some(alloc.as_str()) && c.machine == drained
        })
        .map(|c| clock.wall(c.at))
        .min();
    (start, stop)
}

/// Creates of containers on node `i` after `since_ms` (the drained machine must take none).
pub fn creates_on(world: &FakeWorld, clock: Clock, i: usize, since_ms: i64) -> Vec<String> {
    world
        .calls()
        .into_iter()
        .filter(|c| c.op == Op::Create && c.machine == i && clock.wall(c.at) >= since_ms)
        .map(|c| c.container.unwrap_or_default())
        .collect()
}

// ───────────────────────────── drain helpers ─────────────────────────────

/// Starts a drain and returns (the wall time before the call, the answer).
pub async fn start_drain(api: &V2, id: &str, timeout_ms: Option<u64>) -> (i64, Resp) {
    let t0 = now_ms();
    let r = api.drain(id, timeout_ms).await;
    (t0, r)
}

/// Waits until every pod of every `(app, n)` has exactly one placed copy of each slot, none of
/// them on `machine_id`, all ready (a settled app after a drain); returns once true.
pub async fn wait_settled_off(api: &V2, apps: &[(&str, u32)], machine_id: &str, secs_: u64) {
    for (app, n) in apps {
        let (api, app, n, machine_id) = (api.clone(), app.to_string(), *n, machine_id.to_string());
        wait_until(
            secs(secs_),
            &format!("{app}: {n} single ready copies, none on {machine_id}"),
            || {
                let (api, app, machine_id) = (api.clone(), app.clone(), machine_id.clone());
                async move {
                    let pods = pods_now(&api, &app).await;
                    let ok = pods.len() == n as usize
                        && pods.iter().all(|p| {
                            p["ready"] == json!(true) && p["machine_id"] != json!(machine_id)
                        })
                        && (0..n).all(|s| {
                            pods.iter()
                                .filter(|p| slot_of(p["id"].as_str().unwrap_or("")) == s)
                                .count()
                                == 1
                        });
                    ok.then_some(())
                }
            },
        )
        .await;
    }
}

/// Polls the pod list of `app` for `for_secs` and returns the violations of "exactly one
/// serving copy of each of `0..n` slots, none listed twice, none on two machines": used after a
/// failed or cancelled drain, where no slot may keep two copies for good or none.
pub async fn poll_one_copy_each(api: &V2, app: &str, n: u32, for_secs: u64) -> Vec<String> {
    let mut bad = Vec::new();
    let start = Instant::now();
    while start.elapsed() < secs(for_secs) {
        let pods = pods_now(api, app).await;
        let at = start.elapsed();
        for slot in 0..n {
            let live: Vec<&Value> = pods
                .iter()
                .filter(|p| slot_of(p["id"].as_str().unwrap_or("")) == slot)
                .filter(|p| !p["machine_id"].is_null())
                .filter(|p| !matches!(p["status"].as_str(), Some("draining" | "stopped")))
                .collect();
            if live.is_empty() {
                bad.push(format!(
                    "t+{}ms slot {slot} has no serving copy: {}",
                    at.as_millis(),
                    show(&pods)
                ));
            }
            // Two serving copies are the retirement of the extra one in flight: it must be
            // over within 15 s of the start of the window (a stop and its confirmation).
            if live.len() > 1 && at > secs(15) {
                bad.push(format!(
                    "t+{}ms slot {slot} still has {} serving copies: {}",
                    at.as_millis(),
                    live.len(),
                    show(&pods)
                ));
            }
        }
        tokio::time::sleep(Duration::from_millis(250)).await;
    }
    bad
}

/// `GET /v2/machines/{id}/pods` ids of the pods placed there (an empty list when it is gone).
pub async fn machine_pod_ids(api: &V2, machine_id: &str) -> Vec<String> {
    let r = api
        .get(&format!("/v2/machines/{machine_id}/pods?limit=1000"))
        .await;
    if r.status != 200 {
        return Vec::new();
    }
    r.items()
        .iter()
        .filter_map(|p| p["id"].as_str().map(str::to_string))
        .collect()
}

/// The 1.0.0 `uncordon` (the harness's own admin client, `legacy-v1`): the only way in a test
/// cluster to put a `draining` machine back to `active`, there being no `/v2` call for it.
pub async fn uncordon(f: &Fleet, node: usize) {
    f.c.admin()
        .await
        .machine_action(f.c.nodes[node].id(), "uncordon", json!({}))
        .await
        .unwrap_or_else(|e| panic!("uncordon node {node}: {e}"));
}

/// Waits until every node's resolver table lists at least `n` addresses for each `(app, n)`
/// (the views reach the nodes a moment after the pods are ready); returns whether they do.
pub async fn wait_dns(f: &Fleet, apps: &[(&str, u32)], secs_: u64) -> bool {
    let start = Instant::now();
    loop {
        let mut lacking = Vec::new();
        for (i, n) in f.c.nodes.iter().enumerate() {
            let Some(view) = n
                .node
                .as_ref()
                .and_then(|n| n.cluster.as_ref())
                .and_then(|c| c.view.current())
            else {
                continue;
            };
            let table = nabedra_container_apps::net::dns::table_from_view(&view);
            for (app, want) in apps {
                let have = table
                    .records
                    .get(&format!("{app}.internal"))
                    .map(|v| v.len());
                // A node that hosts none of the app and reaches it by no connection has no name.
                let have = match have {
                    Some(h) => h,
                    None if f.pods_on(i).await.iter().any(|p| p["app_id"] == json!(app)) => 0,
                    None => continue,
                };
                if have < *want as usize {
                    lacking.push(format!("node {i}: {app} {have}/{want}"));
                }
            }
        }
        if lacking.is_empty() {
            return true;
        }
        if start.elapsed() > secs(secs_) {
            note(&format!(
                "SETUP resolver tables never converged: {lacking:?}"
            ));
            return false;
        }
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
}
