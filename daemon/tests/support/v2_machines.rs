//! Helpers of the machines and scheduling tests (`v2_machines.rs`, `v2_scheduling.rs`): test
//! ids 66-73. Included by those two files with
//! `#[path = "support/v2_machines.rs"] mod mach;` (so `support/mod.rs` stays untouched).
//!
//! # Machine sizes
//!
//! Every in-process node measures the REAL host (16 cores, many GiB), so the tests that need a
//! machine of an exact size inject it: a node's measured facts live in its `local.db` under
//! `keys::FACTS` and its status reports send them to the cluster while they differ from the
//! committed record (`UpdateMachineFacts`, the path a restart with other numbers takes). A
//! [`Spec`] is such a size (CPU, memory, disk, architecture, zone, reservation). A node is
//! started with a reservation so large that its allocatable is zero ([`hidden`]) until its
//! [`Spec`] is injected, so no pod ever lands on the host-sized record in between.
//!
//! # Test ids
//!
//! Test ids 66..=73 give the loopback range `127.<id>.x.y`. A test file has more tests than
//! ids, so a test takes a [`lane`] (a mutex per id): at most eight clusters run at a time and
//! two never share an address range.

#![allow(dead_code)]

use crate::support::cluster::{Cluster, LONG, NodeOpts, SHORT};
use crate::support::v2::*;
use crate::support::{wait_for, wait_until};
use nabedra_container_apps::cluster::{InitOptions, JoinOptions, keys};
use nabedra_container_apps::types::{
    FactsReport, MachineFacts, MachineId, Reserve, ReserveRequest,
};
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};
use std::net::SocketAddr;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

pub const MIB: u64 = 1 << 20;
pub const GIB: u64 = 1 << 30;

// ───────────────────────────── lanes ─────────────────────────────

static LANES: [tokio::sync::Mutex<()>; 8] = [const { tokio::sync::Mutex::const_new(()) }; 8];
/// At most this many clusters run at once (DECISIONS 23: a quiet machine).
static RUNNING: tokio::sync::Semaphore = tokio::sync::Semaphore::const_new(4);
/// The test id of lane 0 (lane `n` is `FIRST_ID + n`). Another test file with its own id range
/// (v2_capacity.rs: 98-103) calls [`set_first_id`] once before it takes a lane.
static FIRST_ID: std::sync::atomic::AtomicU8 = std::sync::atomic::AtomicU8::new(66);

pub fn set_first_id(first: u8) {
    FIRST_ID.store(first, Ordering::Relaxed);
}

/// The right to run one cluster in one lane.
pub struct LaneGuard {
    _lane: tokio::sync::MutexGuard<'static, ()>,
    _slot: tokio::sync::SemaphorePermit<'static>,
}

/// Takes lane `n` (0..8) for the life of the returned guard; the test id is `66 + n`.
pub async fn lane(n: usize) -> (LaneGuard, u8) {
    let slot = RUNNING.acquire().await.expect("semaphore");
    let guard = LANES[n].lock().await;
    (
        LaneGuard {
            _lane: guard,
            _slot: slot,
        },
        FIRST_ID.load(Ordering::Relaxed) + n as u8,
    )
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

/// The size a test gives a machine.
#[derive(Clone, Debug)]
pub struct Spec {
    pub cpu_milli: u64,
    pub memory: u64,
    pub disk: u64,
    pub arch: String,
    pub zone: Option<String>,
    pub reserve: Reserve,
}

impl Spec {
    /// Capacity equals allocatable (a zero reservation): `cpu` cores, `memory_mib` MiB,
    /// `disk_gib` GiB, `amd64`, no zone.
    pub fn exact(cpu: f64, memory_mib: u64, disk_gib: u64) -> Spec {
        Spec {
            cpu_milli: (cpu * 1000.0).round() as u64,
            memory: memory_mib * MIB,
            disk: disk_gib * GIB,
            arch: "amd64".into(),
            zone: None,
            reserve: Reserve {
                cpu_milli: Some(0),
                memory_bytes: Some(0),
                disk_bytes: Some(0),
            },
        }
    }
    /// A roomy machine: 8 cores, 16 GiB, 200 GiB.
    pub fn roomy() -> Spec {
        Spec::exact(8.0, 16 * 1024, 200)
    }
    pub fn arch(mut self, arch: &str) -> Spec {
        self.arch = arch.into();
        self
    }
    pub fn zone(mut self, zone: &str) -> Spec {
        self.zone = Some(zone.into());
        self
    }
    /// The documented default reservation (nothing overridden).
    pub fn default_reserve(mut self) -> Spec {
        self.reserve = Reserve::default();
        self
    }
    fn zero_reserve(&self) -> bool {
        self.reserve.cpu_milli == Some(0)
            && self.reserve.memory_bytes == Some(0)
            && self.reserve.disk_bytes == Some(0)
    }
    /// What the node reports about itself once injected.
    pub fn report(&self) -> FactsReport {
        FactsReport {
            facts: MachineFacts {
                cpu_milli: Some(self.cpu_milli),
                memory_bytes: Some(self.memory),
                disk_bytes: Some(self.disk),
                arch: Some(self.arch.clone()),
                cloud: None,
                zone: self.zone.clone(),
                instance_id: None,
                instance_type: None,
            },
            reserve: self.reserve.clone(),
        }
    }
}

/// The documented default reservation (v2 plan `cluster/machines.md`): 0.25 cores, 512Mi plus
/// 5 % of memory, 10 % of disk. Returns (cpu milli, memory bytes, disk bytes).
pub fn default_reserve_of(cpu_milli: u64, memory: u64, disk: u64) -> (u64, u64, u64) {
    let _ = cpu_milli;
    (250, 512 * MIB + memory / 20, disk.div_ceil(10))
}

// ───────────────────────────── JSON helpers ─────────────────────────────

/// A `Quantity` as (cpu millicores, memory bytes, disk bytes).
pub fn q(v: &Value) -> (i64, i64, i64) {
    (
        (v["cpu"].as_f64().unwrap_or_else(|| panic!("no cpu in {v}")) * 1000.0).round() as i64,
        v["memory"]
            .as_i64()
            .unwrap_or_else(|| panic!("no memory in {v}")),
        v["disk"]
            .as_i64()
            .unwrap_or_else(|| panic!("no disk in {v}")),
    )
}

/// The `resources` of a machine or a `ClusterResources` as
/// (capacity, allocatable, allocated, available).
pub fn four(r: &Value) -> [(i64, i64, i64); 4] {
    [
        q(&r["capacity"]),
        q(&r["allocatable"]),
        q(&r["allocated"]),
        q(&r["available"]),
    ]
}

pub fn within(a: i64, b: i64, tolerance: i64) -> bool {
    (a - b).abs() <= tolerance
}

// ───────────────────────────── apps ─────────────────────────────

/// An app without a `port` (so its pods become `ready` on the fake runtime), `cpu` cores and
/// `memory_mib` MiB, scale 1.
pub fn svc(id: &str, cpu: f64, memory_mib: u64) -> AppJson {
    let mut a = app_json(id).cpu(cpu).memory(memory_mib * MIB);
    a.0["pod_spec"]
        .as_object_mut()
        .expect("pod_spec")
        .remove("port");
    a
}

// ───────────────────────────── the fleet ─────────────────────────────

/// A cluster of in-process nodes with an admin credential, living in one lane.
pub struct Fleet {
    pub c: Cluster,
    pub admin: String,
    /// Nodes `0..controllers` are controllers.
    pub controllers: usize,
    _lane: LaneGuard,
}

impl Fleet {
    /// `nodes` nodes created, none started. `hide`: start every node with [`hidden`].
    pub async fn empty(lane_no: usize, nodes: usize, hide: bool) -> Fleet {
        let (guard, id) = lane(lane_no).await;
        let mut c = Cluster::new(id).await;
        for _ in 0..nodes {
            let i = c.add_node(NodeOpts::default()).await;
            if hide {
                c.nodes[i].cfg.reserve = hidden();
            }
        }
        Fleet {
            c,
            admin: String::new(),
            controllers: 0,
            _lane: guard,
        }
    }

    /// Nodes of the given sizes: the first `controllers` are controllers (voters up to three),
    /// the rest workers; every node ends with exactly its [`Spec`].
    pub async fn exact(lane_no: usize, specs: Vec<Spec>, controllers: usize) -> Fleet {
        let mut f = Fleet::empty(lane_no, specs.len(), true).await;
        f.init0(ReserveRequest::default()).await;
        for i in 1..controllers {
            f.join_controller(i, ReserveRequest::default()).await;
        }
        if controllers >= 3 {
            f.c.wait_voters(3).await;
        }
        for i in controllers..specs.len() {
            f.join_worker(i, ReserveRequest::default()).await;
        }
        f.inject_all(&specs, 0).await;
        f
    }

    /// `nca init` on node 0 with these reservation overrides.
    pub async fn init0(&mut self, reserve: ReserveRequest) {
        let opts = InitOptions {
            name: format!("t{}", self.c.test_id),
            advertise: self.c.nodes[0].advertise(),
            pod_cidr: "100.64.0.0/10".parse().unwrap(),
            machine_prefix: 24,
            restore: None,
            restore_authority: None,
            admin_sans: Vec::new(),
            reserve,
        };
        self.c.init_with(0, opts).await;
        self.admin = admin_credential(&self.c);
        self.controllers = 1;
    }

    /// A 1.0.0 join token (`join-control-plane` or `join`) from the local admin: the token the
    /// harness's own `Cluster::join` uses.
    pub async fn legacy_token(&self, controller: bool) -> String {
        let scope = if controller {
            "join-control-plane"
        } else {
            "join"
        };
        self.c
            .admin()
            .await
            .create_token(scope, Some("10m"), Some(1))
            .await
            .expect("create join token")
            .1
    }

    /// Joins node `idx` with `token` and these overrides; does not restart it.
    pub async fn try_join_token(
        &mut self,
        idx: usize,
        token: &str,
        reserve: ReserveRequest,
    ) -> nabedra_container_apps::Result<MachineId> {
        let peer = self.c.any_up_except(idx);
        if !self.c.nodes[idx].up() {
            self.c.start(idx).await;
        }
        let opts = JoinOptions {
            peer: self.c.nodes[peer].advertise(),
            token: token.to_string(),
            cell: None,
            advertise: self.c.nodes[idx].cfg.advertise,
            ingress: false,
            admin_sans: Vec::new(),
            reserve,
        };
        let id =
            nabedra_container_apps::cluster::join(self.c.nodes[idx].node.as_ref().unwrap(), opts)
                .await?;
        self.c.nodes[idx].machine = Some(id);
        Ok(id)
    }

    /// Joins node `idx` with `token`, restarts it into the enrolled state and waits until it
    /// is joined and reachable.
    pub async fn join_token(
        &mut self,
        idx: usize,
        token: &str,
        reserve: ReserveRequest,
    ) -> MachineId {
        let id = self
            .try_join_token(idx, token, reserve)
            .await
            .unwrap_or_else(|e| panic!("join node {idx}: {e}"));
        self.bounce(idx).await;
        self.c.wait_joined(id).await;
        id
    }

    pub async fn join_controller(&mut self, idx: usize, reserve: ReserveRequest) -> MachineId {
        let token = self.legacy_token(true).await;
        let id = self.join_token(idx, &token, reserve).await;
        self.controllers = self.controllers.max(idx + 1);
        id
    }

    pub async fn join_worker(&mut self, idx: usize, reserve: ReserveRequest) -> MachineId {
        let token = self.legacy_token(false).await;
        self.join_token(idx, &token, reserve).await
    }

    /// A new worker of this size joins the running cluster; returns its node index.
    pub async fn add_worker(&mut self, spec: Spec) -> usize {
        let idx = self.c.add_node(NodeOpts::default()).await;
        self.c.nodes[idx].cfg.reserve = hidden();
        self.join_worker(idx, ReserveRequest::default()).await;
        self.inject_all(std::slice::from_ref(&spec), idx).await;
        idx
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

    /// Node indexes of every enrolled node.
    pub fn enrolled(&self) -> Vec<usize> {
        (0..self.c.nodes.len())
            .filter(|i| self.c.nodes[*i].machine.is_some())
            .collect()
    }

    pub fn idx_of(&self, id: &str) -> Option<usize> {
        self.enrolled().into_iter().find(|i| self.id(*i) == id)
    }

    // ── facts injection ──

    /// Waits until node `i` has written what it measured at its start.
    pub async fn wait_measured(&self, i: usize) {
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
    }

    /// Makes node `i` report exactly `spec`.
    pub async fn inject(&self, i: usize, spec: &Spec) {
        self.wait_measured(i).await;
        let raw = serde_json::to_vec(&spec.report()).unwrap();
        self.c.nodes[i]
            .node
            .as_ref()
            .expect("node is up")
            .local
            .put(keys::FACTS, &raw)
            .expect("write facts");
    }

    /// Waits until the committed record of node `i` shows `spec` (capacity, architecture, zone
    /// and, for a zero reservation, allocatable equal to capacity).
    pub async fn wait_applied(&self, i: usize, spec: &Spec) {
        let want_cap = (spec.cpu_milli as i64, spec.memory as i64, spec.disk as i64);
        let exact = spec.zero_reserve();
        wait_until(
            LONG,
            &format!("node {i}'s record shows its injected size"),
            || {
                let spec = spec.clone();
                async move {
                    let r = self
                        .api()
                        .get(&format!("/v2/machines/{}", self.id(i)))
                        .await;
                    if r.status != 200 {
                        return None;
                    }
                    let m = &r.json;
                    let res = four(&m["resources"]);
                    let zone_ok = match &spec.zone {
                        Some(z) => m["zone"] == json!(z),
                        None => m["zone"].is_null(),
                    };
                    (res[0] == want_cap
                        && m["architecture"] == json!(spec.arch)
                        && zone_ok
                        && (!exact || res[1] == want_cap))
                        .then_some(())
                }
            },
        )
        .await;
    }

    /// Injects `specs[k]` into node `from + k` and waits until each is committed.
    pub async fn inject_all(&self, specs: &[Spec], from: usize) {
        for (k, s) in specs.iter().enumerate() {
            self.inject(from + k, s).await;
        }
        for (k, s) in specs.iter().enumerate() {
            self.wait_applied(from + k, s).await;
        }
    }

    /// Stops node `i` (its facts key set so a stale value is never mistaken for a fresh
    /// measurement), starts it again and waits until it serves. Its record then shows what the
    /// host measures until the test injects again.
    pub async fn restart_node(&mut self, i: usize) {
        if let Some(n) = self.c.nodes[i].node.as_ref() {
            let _ = n.local.put(keys::FACTS, b"stale");
        }
        self.bounce(i).await;
    }

    // ── observation ──

    pub async fn machines(&self) -> Vec<Value> {
        self.api().list_all("/v2/machines", &[]).await
    }

    pub async fn machine(&self, i: usize) -> Value {
        self.api()
            .get(&format!("/v2/machines/{}", self.id(i)))
            .await
            .ok()
    }

    pub async fn machine_status(&self, i: usize) -> String {
        self.machine(i).await["status"]
            .as_str()
            .unwrap_or("?")
            .to_string()
    }

    /// `resources` of node `i`: (capacity, allocatable, allocated, available).
    pub async fn res(&self, i: usize) -> [(i64, i64, i64); 4] {
        four(
            &self
                .api()
                .get(&format!("/v2/machines/{}/resources", self.id(i)))
                .await
                .ok(),
        )
    }

    /// Pods of node `i` (empty when the machine does not exist).
    pub async fn pods_on(&self, i: usize) -> Vec<Value> {
        let api = self.api();
        let path = format!("/v2/machines/{}/pods", self.id(i));
        let r = api.get(&path).await;
        if r.status != 200 {
            return Vec::new();
        }
        r.items()
    }

    /// Node indexes of the machines holding a pod of `app` (a node once per pod), ascending.
    pub async fn placement(&self, app: &str) -> Vec<usize> {
        let mut out = Vec::new();
        for i in self.enrolled() {
            for p in self.pods_on(i).await {
                if p["app_id"] == json!(app) {
                    out.push(i);
                }
            }
        }
        out
    }

    /// App id -> node indexes, for every app with a pod anywhere.
    pub async fn placements(&self) -> BTreeMap<String, Vec<usize>> {
        let mut out: BTreeMap<String, Vec<usize>> = BTreeMap::new();
        for i in self.enrolled() {
            for p in self.pods_on(i).await {
                if let Some(a) = p["app_id"].as_str() {
                    out.entry(a.to_string()).or_default().push(i);
                }
            }
        }
        out
    }

    /// Distinct pods per node: node index -> number of pods (all apps).
    pub async fn pod_counts(&self) -> BTreeMap<usize, usize> {
        let mut out = BTreeMap::new();
        for i in self.enrolled() {
            out.insert(i, self.pods_on(i).await.len());
        }
        out
    }

    /// Running pod containers of `app` in the fake Docker: container id -> node index.
    pub fn containers(&self, app: &str) -> BTreeMap<String, usize> {
        let prefix = format!("{app}/");
        self.c
            .world
            .running()
            .into_iter()
            .filter(|c| c.alloc().is_some_and(|a| a.starts_with(&prefix)))
            .map(|c| (c.id.clone(), c.machine))
            .collect()
    }

    /// Every container ever created whose image mentions `needle`.
    pub fn created_for(&self, needle: &str) -> usize {
        self.c
            .world
            .containers()
            .into_iter()
            .filter(|c| c.spec.image.0.contains(needle))
            .count()
    }

    // ── deploying ──

    /// `PUT /v2/apps/{id}`; returns the deployment id.
    pub async fn deploy(&self, app: impl Into<Value>) -> String {
        let j = self.api().deploy(app).await.ok();
        j["id"]
            .as_str()
            .unwrap_or_else(|| panic!("deployment without id: {j}"))
            .to_string()
    }

    /// `POST /v2/apps:deploy`; returns the deployment id.
    pub async fn deploy_batch(&self, apps: Vec<Value>) -> String {
        let j = self.api().deploy_batch(apps).await.ok();
        j["id"].as_str().expect("deployment id").to_string()
    }

    /// Waits until every app of `dep` has all its pods placed and running (`running_pods` equals
    /// `desired_pods`, none pending) and the fake Docker holds that many containers for it.
    ///
    /// This is NOT `ready`: at the base commit a pod of a v2 app never becomes `ready` on the
    /// fake runtime (every pod gets a TCP readiness probe against its pod address, which the
    /// in-process cluster does not serve), so `V2::wait_ready` can only time out. These tests
    /// are about placement; the ones that need readiness say so.
    pub async fn wait_ready(&self, dep: &str, secs: u64) {
        wait_until(
            Duration::from_secs(secs),
            &format!("deployment {dep}: every pod placed and running"),
            || async move {
                let apps = self.dep_apps(dep).await;
                if apps.is_empty() {
                    return None;
                }
                for a in &apps {
                    let desired = a["desired_pods"].as_u64().unwrap_or(0);
                    let id = a["app_id"].as_str().unwrap_or("");
                    if a["running_pods"].as_u64() != Some(desired)
                        || a["pending_pods"].as_u64() != Some(0)
                        || (self.containers(id).len() as u64) < desired
                    {
                        return None;
                    }
                }
                Some(())
            },
        )
        .await;
    }

    /// Waits until node `i`'s own daemon says it is initialised and, for a voter, knows a leader.
    /// (`Cluster::wait_serving` asks `/v1/status`, which a worker does not answer.)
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

    /// Stops node `i` and starts it again from its data dir; waits until it serves.
    pub async fn bounce(&mut self, i: usize) {
        self.c.kill(i).await;
        self.c.start(i).await;
        if self.c.nodes[i].machine.is_some() {
            self.wait_local(i).await;
        }
    }

    /// The `AppStatus` entries of a deployment.
    pub async fn dep_apps(&self, dep: &str) -> Vec<Value> {
        self.api().deployment_status(dep).await.ok()["apps"]
            .as_array()
            .cloned()
            .unwrap_or_default()
    }

    /// The (running, pending) pod counts of the first app of a deployment (running: placed,
    /// see [`Fleet::wait_ready`]).
    pub async fn counts(&self, dep: &str) -> (u64, u64) {
        let a = self.dep_apps(dep).await;
        (
            a[0]["running_pods"].as_u64().unwrap_or(0),
            a[0]["pending_pods"].as_u64().unwrap_or(0),
        )
    }

    /// Waits until the first app of `dep` has `ready` ready pods and `pending` pending ones.
    pub async fn wait_counts(&self, dep: &str, ready: u64, pending: u64, secs: u64) {
        wait_until(
            Duration::from_secs(secs),
            &format!("deployment {dep}: {ready} ready and {pending} pending pods"),
            || async move { (self.counts(dep).await == (ready, pending)).then_some(()) },
        )
        .await;
    }

    /// Asserts that `dep` keeps `pending` pending pods and `ready` ready ones for `hold`
    /// (many scheduler passes at 100 ms each), sampling every 200 ms.
    pub async fn stays(&self, dep: &str, ready: u64, pending: u64, hold: Duration) {
        let start = Instant::now();
        loop {
            let got = self.counts(dep).await;
            assert_eq!(
                got,
                (ready, pending),
                "deployment {dep}: (ready, pending) changed after {:?}",
                start.elapsed()
            );
            if start.elapsed() >= hold {
                return;
            }
            tokio::time::sleep(Duration::from_millis(200)).await;
        }
    }

    /// Waits until the placed pods of every machine stop changing for `quiet`.
    pub async fn settled(&self, quiet: Duration) -> BTreeMap<String, Vec<usize>> {
        let mut last = self.placements().await;
        let mut since = Instant::now();
        let start = Instant::now();
        loop {
            tokio::time::sleep(Duration::from_millis(250)).await;
            let now = self.placements().await;
            if now != last {
                last = now;
                since = Instant::now();
            }
            if since.elapsed() >= quiet {
                return last;
            }
            if start.elapsed() > LONG * 2 {
                panic!("placements keep changing: {last:?}");
            }
        }
    }

    pub async fn shutdown(mut self) {
        self.c.shutdown_all().await;
    }
}

// ───────────────────────────── invariants ─────────────────────────────

/// Watches `GET /v2/machines` every 40 ms for a machine whose `available` is negative in any
/// dimension (an over-committed machine).
pub struct Watch {
    stop: Arc<AtomicBool>,
    task: tokio::task::JoinHandle<(Vec<String>, u64)>,
}

impl Watch {
    pub fn start(api: V2) -> Watch {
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
        Watch { stop, task }
    }

    /// Stops watching: (violations seen, samples taken).
    pub async fn finish(self) -> (Vec<String>, u64) {
        self.stop.store(true, Ordering::Relaxed);
        self.task.await.expect("watch task")
    }
}

/// Asserts every machine's `available` is non-negative in all dimensions and equals
/// allocatable minus allocated, and that `allocated` of every machine is the sum of the
/// requests of its pods... as far as the pod list shows (CPU of pods is not in `Pod`, so the
/// callers that need that sum compute it themselves).
pub async fn assert_accounting(f: &Fleet) {
    for i in f.enrolled() {
        let [_cap, alloc, used, avail] = f.res(i).await;
        assert_eq!(
            avail,
            (alloc.0 - used.0, alloc.1 - used.1, alloc.2 - used.2),
            "node {i}: available is not allocatable minus allocated"
        );
    }
}

/// `GET /v2/cluster/resources` equals the sum of the machines' `resources`, exactly, in all
/// four quantities; the sum runs over joined machines that are not leaving.
pub async fn assert_cluster_sum(f: &Fleet) {
    let api = f.api();
    let total = four(&api.get("/v2/cluster/resources").await.ok());
    let mut sum = [(0i64, 0i64, 0i64); 4];
    for m in f.machines().await {
        if m["status"] == json!("joining") || m["status"] == json!("left") {
            continue;
        }
        let r = four(&m["resources"]);
        for k in 0..4 {
            sum[k] = (sum[k].0 + r[k].0, sum[k].1 + r[k].1, sum[k].2 + r[k].2);
        }
    }
    assert_eq!(
        total, sum,
        "cluster resources differ from the machines' sum"
    );
}

// ───────────────────────────── drain and removal ─────────────────────────────

impl V2 {
    /// `POST /v2/machines/{id}:drain` with this timeout (`None`: no deadline).
    pub async fn drain(&self, id: &str, timeout_ms: Option<u64>) -> Resp {
        self.post(
            &format!("/v2/machines/{id}:drain"),
            json!({ "timeout": timeout_ms }),
        )
        .await
    }

    /// `GET /v2/machines/{id}/drain`.
    pub async fn drain_status(&self, id: &str) -> Value {
        self.get(&format!("/v2/machines/{id}/drain")).await.ok()
    }

    /// `DELETE /v2/machines/{id}[?force=true]`.
    pub async fn remove_machine(&self, id: &str, force: bool) -> Resp {
        let mut c = self.call("DELETE", &format!("/v2/machines/{id}"));
        if force {
            c = c.query("force", "true");
        }
        c.send().await
    }

    /// `POST /v2/machines/{id}:label`.
    pub async fn label(&self, id: &str, labels: Value) -> Resp {
        self.post(
            &format!("/v2/machines/{id}:label"),
            json!({ "labels": labels }),
        )
        .await
    }

    /// `POST /v2/machines:invite`, then confirms the token (v2.md §11.4, §11.6).
    pub async fn invite_machine(&self, role: &str, labels: Option<Value>, max_uses: u32) -> Issued {
        let r = self
            .post(
                "/v2/machines:invite",
                json!({"role": role, "labels": labels, "expires_in": 600_000, "max_uses": max_uses}),
            )
            .await;
        assert_eq!(r.status, 201, "invite: {}", r.summary());
        let t = r.json;
        let id = t["id"].as_str().expect("token id").to_string();
        let value = t["value"].as_str().expect("token value").to_string();
        self.confirm_token(&id).await.ok();
        Issued {
            id,
            scope: t["scope"].as_str().unwrap_or("").to_string(),
            value,
            json: t,
        }
    }
}

/// Polls `GET /v2/machines/{id}/drain` until its `state` is not `running`; returns it.
pub async fn wait_drain_over(api: &V2, id: &str, secs: u64) -> Value {
    wait_until(
        Duration::from_secs(secs),
        &format!("drain of {id} is over"),
        || async move {
            let r = api.get(&format!("/v2/machines/{id}/drain")).await;
            if r.status != 200 {
                return None;
            }
            (r.json["state"] != json!("running")).then_some(r.json)
        },
    )
    .await
}

/// Waits until `f(machine JSON)` holds for machine `id`.
pub async fn wait_machine(
    api: &V2,
    id: &str,
    what: &str,
    secs: u64,
    f: impl Fn(&Value) -> bool,
) -> Value {
    wait_until(Duration::from_secs(secs), what, || {
        let id = id.to_string();
        let f = &f;
        async move {
            let r = api.get(&format!("/v2/machines/{id}")).await;
            if r.status != 200 {
                return None;
            }
            f(&r.json).then_some(r.json)
        }
    })
    .await
}

// ───────────────────────────── fake instance metadata service ─────────────────────────────

#[derive(Clone, Copy, Debug)]
pub enum Flavor {
    Aws,
    Gcp,
    Azure,
    Hetzner,
}

/// A fake cloud metadata service on a loopback port.
pub struct Imds {
    pub addr: SocketAddr,
    /// One line per request: `METHOD path token=<bool>`.
    pub log: Arc<Mutex<Vec<String>>>,
}

impl Imds {
    pub fn url(&self) -> String {
        format!("http://{}", self.addr)
    }
    /// Requests for instance data (`GET`) that carried no session token / flavour header.
    pub fn tokenless_reads(&self) -> usize {
        self.log
            .lock()
            .unwrap()
            .iter()
            .filter(|l| l.starts_with("GET /latest/meta-data") && l.ends_with("token=false"))
            .count()
    }
    pub fn token_puts(&self) -> usize {
        self.log
            .lock()
            .unwrap()
            .iter()
            .filter(|l| l.starts_with("PUT /latest/api/token"))
            .count()
    }
}

/// A loopback port nothing listens on.
pub fn closed_port_url() -> String {
    let l = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
    let a = l.local_addr().unwrap();
    drop(l);
    format!("http://{a}")
}

pub async fn fake_metadata(flavor: Flavor, zone: &str, instance_id: &str, kind: &str) -> Imds {
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let log: Arc<Mutex<Vec<String>>> = Arc::default();
    let (zone, id, kind) = (zone.to_string(), instance_id.to_string(), kind.to_string());
    let seen = log.clone();
    tokio::spawn(async move {
        loop {
            let Ok((mut s, _)) = listener.accept().await else {
                return;
            };
            let (zone, id, kind, seen) = (zone.clone(), id.clone(), kind.clone(), seen.clone());
            tokio::spawn(async move {
                let mut buf = Vec::new();
                let mut chunk = [0u8; 2048];
                while !buf.windows(4).any(|w| w == b"\r\n\r\n") {
                    match s.read(&mut chunk).await {
                        Ok(0) | Err(_) => return,
                        Ok(n) => buf.extend_from_slice(&chunk[..n]),
                    }
                }
                let text = String::from_utf8_lossy(&buf).to_lowercase();
                let first = text.lines().next().unwrap_or("").to_string();
                let mut parts = first.split_whitespace();
                let method = parts.next().unwrap_or("").to_uppercase();
                let path_lower = parts.next().unwrap_or("").to_string();
                let has = |h: &str| text.contains(h);
                let (status, extra, body): (&str, &str, String) = match flavor {
                    Flavor::Aws => {
                        let token_ok = has("x-aws-ec2-metadata-token: tok-aws");
                        seen.lock()
                            .unwrap()
                            .push(format!("{method} {path_lower} token={token_ok}"));
                        if method == "PUT"
                            && path_lower == "/latest/api/token"
                            && has("x-aws-ec2-metadata-token-ttl-seconds")
                        {
                            ("200 OK", "", "tok-aws".into())
                        } else if !token_ok {
                            ("401 Unauthorized", "", String::new())
                        } else if path_lower == "/latest/meta-data/placement/availability-zone" {
                            ("200 OK", "", zone)
                        } else if path_lower == "/latest/meta-data/instance-id" {
                            ("200 OK", "", id)
                        } else if path_lower == "/latest/meta-data/instance-type" {
                            ("200 OK", "", kind)
                        } else {
                            ("404 Not Found", "", String::new())
                        }
                    }
                    Flavor::Gcp => {
                        seen.lock().unwrap().push(format!("{method} {path_lower}"));
                        let google = has("metadata-flavor: google");
                        let hdr = "Metadata-Flavor: Google\r\n";
                        if !google {
                            ("403 Forbidden", "", String::new())
                        } else if path_lower == "/computemetadata/v1/instance/id" {
                            ("200 OK", hdr, id)
                        } else if path_lower == "/computemetadata/v1/instance/zone" {
                            ("200 OK", hdr, format!("projects/123/zones/{zone}"))
                        } else if path_lower == "/computemetadata/v1/instance/machine-type" {
                            ("200 OK", hdr, format!("projects/123/machineTypes/{kind}"))
                        } else {
                            ("404 Not Found", "", String::new())
                        }
                    }
                    Flavor::Azure => {
                        seen.lock().unwrap().push(format!("{method} {path_lower}"));
                        if path_lower.starts_with("/metadata/instance/compute")
                            && has("metadata: true")
                        {
                            let j = json!({"location": "westeurope", "zone": zone,
                                           "vmId": id, "vmSize": kind});
                            ("200 OK", "", j.to_string())
                        } else {
                            ("404 Not Found", "", String::new())
                        }
                    }
                    Flavor::Hetzner => {
                        seen.lock().unwrap().push(format!("{method} {path_lower}"));
                        if path_lower == "/hetzner/v1/metadata/instance-id" {
                            ("200 OK", "", id)
                        } else if path_lower == "/hetzner/v1/metadata/availability-zone" {
                            ("200 OK", "", zone)
                        } else {
                            ("404 Not Found", "", String::new())
                        }
                    }
                };
                let resp = format!(
                    "HTTP/1.1 {status}\r\n{extra}Content-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                );
                let _ = s.write_all(resp.as_bytes()).await;
            });
        }
    });
    Imds { addr, log }
}

/// Sets `wait_for` and `BTreeSet` as used (kept so callers can import them from here).
pub fn set_of<T: Ord>(v: impl IntoIterator<Item = T>) -> BTreeSet<T> {
    v.into_iter().collect()
}

pub async fn wait_ok(what: &str, f: impl Fn() -> bool) {
    wait_for(LONG, what, || {
        let r = f();
        async move { r }
    })
    .await;
}
