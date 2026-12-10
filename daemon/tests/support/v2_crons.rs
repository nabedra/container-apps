//! Helpers of `v2_crons.rs`: crons, their runs, logs and events through `/v2` (v2.md §7.3,
//! §9 `CronRun`, §11.10, §12, §13.2; plan `cluster/crons.md`). Included by that file with
//! `#[path = "support/v2_crons.rs"] mod crons;` so `support/mod.rs` stays untouched.
//!
//! # Test ids
//!
//! Ids 84..=89 give the loopback range `127.<id>.x.y` (DECISIONS 19). A test file has far more
//! tests than ids and two clusters of one id must never run together, so a test takes a
//! [`Lane`]: at most six clusters run at a time and no two share an address range.
//!
//! # The clock
//!
//! The daemon reads the wall clock and the cron expression of the public API has five fields,
//! so a scheduled run can only be seen at a real minute boundary. The tests that wait for one
//! ([`wait_second`], [`next_minute`]) start together and are bounded to a few minutes. Decisions
//! that depend on a date (a daylight-saving day) are read with a simulated leader clock, as
//! `review_job_clock.rs` does: the committed snapshot of a real cluster is given to the
//! daemon's own decision functions ([`simulated_occurrences`]).
//!
//! # Containers of the fake Docker
//!
//! A cron `<id>` runs the image `fixture/<id>:1`; the daemon pins it to `docker.io/fixture/<id>@sha256:..`.
//! [`exit_when`] makes every container of that image exit with a code after a time. A run's
//! containers are found by its ID in the container name ([`run_containers`]).

#![allow(dead_code)]

use crate::support::cluster::{Cluster, LONG, NodeOpts, SHORT};
use crate::support::fakes::{FakeContainer, FakeWorld, Op};
use crate::support::v2::*;
use crate::support::wait_until;
use nabedra_container_apps::cluster::{InitOptions, JoinOptions, keys};
use nabedra_container_apps::types::{
    FactsReport, MachineFacts, MachineId, Reserve, ReserveRequest, now_ms,
};
use serde_json::{Value, json};
use std::collections::BTreeSet;
use std::sync::Arc;
use std::sync::Mutex as StdMutex;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

pub const MIB: u64 = 1 << 20;
pub const GIB: u64 = 1 << 30;

// ───────────────────────────── lanes ─────────────────────────────

static SLOTS: tokio::sync::Semaphore = tokio::sync::Semaphore::const_new(6);
static USED: StdMutex<[bool; 6]> = StdMutex::new([false; 6]);
const FIRST_ID: u8 = 84;

/// The right to run one cluster on one address range for the life of the guard.
pub struct Lane {
    index: usize,
    _slot: tokio::sync::SemaphorePermit<'static>,
}

impl Lane {
    /// The test id (`84..=89`) of this lane.
    pub fn id(&self) -> u8 {
        FIRST_ID + self.index as u8
    }
}

impl Drop for Lane {
    fn drop(&mut self) {
        USED.lock().unwrap()[self.index] = false;
    }
}

/// Waits for a free lane.
pub async fn lane() -> Lane {
    let slot = SLOTS.acquire().await.expect("semaphore");
    let mut used = USED.lock().unwrap();
    let index = used
        .iter()
        .position(|u| !u)
        .expect("a free lane for every slot");
    used[index] = true;
    Lane { index, _slot: slot }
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

/// The size a test gives a machine (capacity equals allocatable: a zero reservation).
#[derive(Clone, Debug)]
pub struct Spec {
    pub cpu_milli: u64,
    pub memory: u64,
    pub disk: u64,
    pub arch: String,
}

impl Spec {
    pub fn exact(cpu: f64, memory_mib: u64, disk_gib: u64) -> Spec {
        Spec {
            cpu_milli: (cpu * 1000.0).round() as u64,
            memory: memory_mib * MIB,
            disk: disk_gib * GIB,
            arch: "amd64".into(),
        }
    }
    pub fn arch(mut self, arch: &str) -> Spec {
        self.arch = arch.into();
        self
    }
    fn report(&self) -> FactsReport {
        FactsReport {
            facts: MachineFacts {
                cpu_milli: Some(self.cpu_milli),
                memory_bytes: Some(self.memory),
                disk_bytes: Some(self.disk),
                arch: Some(self.arch.clone()),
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

fn quantity(v: &Value) -> (i64, i64, i64) {
    (
        (v["cpu"].as_f64().unwrap_or(0.0) * 1000.0).round() as i64,
        v["memory"].as_i64().unwrap_or(0),
        v["disk"].as_i64().unwrap_or(0),
    )
}

// ───────────────────────────── the fleet ─────────────────────────────

/// A cluster of in-process nodes with an admin credential, living in one lane. Nodes
/// `0..controllers` are controllers (voters up to three), the rest workers.
pub struct Fleet {
    pub c: Cluster,
    pub admin: String,
    pub controllers: usize,
    lane: Lane,
}

impl Fleet {
    /// `nodes` nodes, the first `controllers` of them controllers, every node with the real
    /// host's size.
    pub async fn new(nodes: usize, controllers: usize) -> Fleet {
        let mut f = Fleet::empty(nodes, false, None).await;
        f.init0().await;
        for i in 1..controllers {
            f.join_node(i, true).await;
        }
        if controllers >= 3 {
            f.c.wait_voters(3).await;
        }
        for i in controllers..nodes {
            f.join_node(i, false).await;
        }
        f
    }

    /// One node of the real host's size.
    pub async fn single() -> Fleet {
        Fleet::new(1, 1).await
    }

    /// Nodes of exactly these sizes (capacity equals allocatable); the first `controllers` are
    /// controllers.
    pub async fn exact(specs: Vec<Spec>, controllers: usize) -> Fleet {
        Fleet::exact_settling(specs, controllers, None).await
    }

    /// [`Fleet::exact`] whose machines settle their usage meters every `settle` (5 minutes in
    /// production; `None` keeps that), so a finished run's usage reaches the leader in seconds.
    pub async fn exact_settling(
        specs: Vec<Spec>,
        controllers: usize,
        settle: Option<Duration>,
    ) -> Fleet {
        let mut f = Fleet::empty(specs.len(), true, settle).await;
        f.init0().await;
        for i in 1..controllers {
            f.join_node(i, true).await;
        }
        if controllers >= 3 {
            f.c.wait_voters(3).await;
        }
        for i in controllers..specs.len() {
            f.join_node(i, false).await;
        }
        f.inject_all(&specs, 0).await;
        f
    }

    async fn empty(nodes: usize, hide: bool, settle: Option<Duration>) -> Fleet {
        let lane = lane().await;
        let mut c = Cluster::new(lane.id()).await;
        for _ in 0..nodes {
            let i = c.add_node(NodeOpts::default()).await;
            if hide {
                c.nodes[i].cfg.reserve = hidden();
            }
            if let Some(s) = settle {
                c.nodes[i].cfg.usage_settle = s;
            }
        }
        Fleet {
            c,
            admin: String::new(),
            controllers: 0,
            lane,
        }
    }

    async fn init0(&mut self) {
        let opts = InitOptions {
            name: format!("t{}", self.c.test_id),
            advertise: self.c.nodes[0].advertise(),
            pod_cidr: "100.64.0.0/10".parse().unwrap(),
            machine_prefix: 24,
            restore: None,
            restore_authority: None,
            admin_sans: Vec::new(),
            reserve: ReserveRequest::default(),
        };
        self.c.init_with(0, opts).await;
        self.admin = admin_credential(&self.c);
        self.controllers = 1;
    }

    /// Joins node `idx` as a controller or a worker, restarts it into the enrolled state and
    /// waits until it is joined.
    pub async fn join_node(&mut self, idx: usize, controller: bool) -> MachineId {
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
        if !self.c.nodes[idx].up() {
            self.c.start(idx).await;
        }
        let opts = JoinOptions {
            peer: self.c.nodes[peer].advertise(),
            token,
            cell: None,
            advertise: self.c.nodes[idx].cfg.advertise,
            ingress: false,
            admin_sans: Vec::new(),
            reserve: ReserveRequest::default(),
        };
        let id =
            nabedra_container_apps::cluster::join(self.c.nodes[idx].node.as_ref().unwrap(), opts)
                .await
                .unwrap_or_else(|e| panic!("join node {idx}: {e}"));
        self.c.nodes[idx].machine = Some(id);
        self.bounce(idx).await;
        self.c.wait_joined(id).await;
        if controller {
            self.controllers = self.controllers.max(idx + 1);
        }
        id
    }

    /// A new worker of this size joins the running cluster; returns its node index.
    pub async fn add_worker(&mut self, spec: Spec) -> usize {
        let idx = self.c.add_node(NodeOpts::default()).await;
        self.c.nodes[idx].cfg.reserve = hidden();
        self.join_node(idx, false).await;
        self.inject_all(std::slice::from_ref(&spec), idx).await;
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

    /// Waits until node `i`'s daemon says it is initialised and, for a voter, knows a leader.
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

    // ── clients ──

    /// Client of controller `i` with the admin credential.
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

    pub fn world(&self) -> Arc<FakeWorld> {
        self.c.world.clone()
    }

    pub fn id(&self, i: usize) -> String {
        self.c.nodes[i].id().to_string()
    }

    /// The node index of machine `id`.
    pub fn idx_of(&self, id: &str) -> Option<usize> {
        (0..self.c.nodes.len()).find(|i| self.c.nodes[*i].machine.is_some() && self.id(*i) == id)
    }

    // ── facts injection (as `support/v2_machines.rs`) ──

    async fn wait_measured(&self, i: usize) {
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

    async fn inject(&self, i: usize, spec: &Spec) {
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

    async fn wait_applied(&self, i: usize, spec: &Spec) {
        let want = (spec.cpu_milli as i64, spec.memory as i64, spec.disk as i64);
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
                    (quantity(&m["resources"]["capacity"]) == want
                        && quantity(&m["resources"]["allocatable"]) == want
                        && m["architecture"] == json!(spec.arch))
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

    pub async fn shutdown(mut self) {
        self.c.shutdown_all().await;
    }

    /// Stops the daemon of every controller and workers (the containers keep running).
    pub async fn kill_all(&mut self) {
        for i in 0..self.c.nodes.len() {
            self.c.kill(i).await;
        }
    }

    /// Starts every node again, controllers first, and waits until each serves.
    pub async fn start_all(&mut self) {
        for i in 0..self.c.nodes.len() {
            self.c.start(i).await;
        }
        for i in 0..self.c.nodes.len() {
            self.wait_local(i).await;
        }
    }

    /// The index of the node that leads.
    pub async fn leader(&self) -> usize {
        self.c.leader().await
    }
}

// ───────────────────────────── cron declarations ─────────────────────────────

/// The image of cron `id`: `fixture/<id>:1`.
pub fn image_of(id: &str) -> String {
    format!("fixture/{id}:1")
}

/// A substring of the digest-pinned image a run of cron `id` has (`docker.io/fixture/<id>@sha256:...`).
pub fn pinned(id: &str) -> String {
    format!("fixture/{id}@")
}

/// A `Cron` declaration (v2.md §7.3): manual only, image `fixture/<id>:1`, 0.05 cores, 16 MiB,
/// no `port`. Build with the methods below or pass anywhere an `impl Into<Value>` is taken.
pub fn cron_json(id: &str) -> CronJson {
    CronJson(json!({
        "cron_id": id,
        "pod_spec": {"image": image_of(id), "cpu": 0.05, "memory": 16 * MIB},
        "schedule": null,
    }))
}

#[derive(Clone, Debug)]
pub struct CronJson(pub Value);

impl CronJson {
    fn spec(&mut self) -> &mut Value {
        &mut self.0["pod_spec"]
    }
    /// `schedule`: an interval (`"2m"`) or a five-field expression.
    pub fn schedule(mut self, s: &str) -> Self {
        self.0["schedule"] = json!(s);
        self
    }
    pub fn manual(mut self) -> Self {
        self.0["schedule"] = Value::Null;
        self
    }
    pub fn timezone(mut self, tz: &str) -> Self {
        self.0["timezone"] = json!(tz);
        self
    }
    pub fn app(mut self, app: &str) -> Self {
        self.0["app_id"] = json!(app);
        self
    }
    pub fn retries(mut self, n: u32) -> Self {
        self.0["retries"] = json!(n);
        self
    }
    /// `timeout` in milliseconds.
    pub fn timeout_ms(mut self, ms: u64) -> Self {
        self.0["timeout"] = json!(ms);
        self
    }
    pub fn image(mut self, image: &str) -> Self {
        self.spec()["image"] = json!(image);
        self
    }
    pub fn cpu(mut self, cores: f64) -> Self {
        self.spec()["cpu"] = json!(cores);
        self
    }
    pub fn memory(mut self, bytes: u64) -> Self {
        self.spec()["memory"] = json!(bytes);
        self
    }
    pub fn command(mut self, argv: &[&str]) -> Self {
        self.spec()["command"] = json!(argv);
        self
    }
    pub fn env(mut self, name: &str, value: &str) -> Self {
        self.spec()["env"][name] = json!(value);
        self
    }
    pub fn env_secret(mut self, name: &str, secret: &str) -> Self {
        self.spec()["env"][name] = json!({ "secret": secret });
        self
    }
    pub fn label(mut self, k: &str, v: &str) -> Self {
        self.0["labels"][k] = json!(v);
        self
    }
    /// Any top-level field.
    pub fn set(mut self, key: &str, value: Value) -> Self {
        self.0[key] = value;
        self
    }
    /// Any `pod_spec` field.
    pub fn pod(mut self, key: &str, value: Value) -> Self {
        self.spec()[key] = value;
        self
    }
    pub fn id(&self) -> String {
        self.0["cron_id"].as_str().expect("cron_id").to_string()
    }
    pub fn build(self) -> Value {
        self.0
    }
}

impl From<CronJson> for Value {
    fn from(c: CronJson) -> Value {
        c.0
    }
}

// ───────────────────────────── calls ─────────────────────────────

impl V2 {
    /// `PUT /v2/crons/{id}` (the id is read from the declaration).
    pub async fn cron_put(&self, cron: impl Into<Value>) -> Resp {
        let cron: Value = cron.into();
        let id = cron["cron_id"].as_str().expect("cron_id").to_string();
        self.put(&format!("/v2/crons/{}", enc(&id)), cron).await
    }

    /// `PUT /v2/crons/{id}` that must succeed: the Deployment.
    pub async fn cron_deploy(&self, cron: impl Into<Value>) -> Value {
        self.cron_put(cron).await.ok()
    }

    /// `PUT /v2/crons/{id}?refresh_images=true`.
    pub async fn cron_refresh(&self, cron: impl Into<Value>) -> Resp {
        let cron: Value = cron.into();
        let id = cron["cron_id"].as_str().expect("cron_id").to_string();
        self.call("PUT", &format!("/v2/crons/{}", enc(&id)))
            .json(cron)
            .query("refresh_images", "true")
            .send()
            .await
    }

    pub async fn cron_get(&self, id: &str) -> Resp {
        self.get(&format!("/v2/crons/{}", enc(id))).await
    }

    pub async fn crons_list(&self) -> Vec<Value> {
        self.list_all("/v2/crons", &[]).await
    }

    pub async fn cron_delete(&self, id: &str) -> Resp {
        self.delete(&format!("/v2/crons/{}", enc(id))).await
    }

    /// `POST /v2/crons/{id}:pause|resume`.
    pub async fn cron_action(&self, id: &str, verb: &str) -> Resp {
        self.post(&format!("/v2/crons/{}:{verb}", enc(id)), json!({}))
            .await
    }

    /// `POST /v2/crons/{id}/runs` (a fresh idempotency key).
    pub async fn trigger(&self, id: &str) -> Resp {
        self.post(&format!("/v2/crons/{}/runs", enc(id)), json!({}))
            .await
    }

    /// `POST /v2/crons/{id}/runs` that must answer `201`: the CronRun.
    pub async fn trigger_ok(&self, id: &str) -> Value {
        let r = self.trigger(id).await;
        assert_eq!(r.status, 201, "trigger {id}: {}", r.summary());
        r.json
    }

    pub async fn run_get(&self, run: &str) -> Resp {
        self.get(&format!("/v2/runs/{}", enc(run))).await
    }

    /// `POST /v2/runs/{id}:cancel`.
    pub async fn run_cancel(&self, run: &str) -> Resp {
        self.post(&format!("/v2/runs/{}:cancel", enc(run)), json!({}))
            .await
    }

    /// Every run of a cron (newest first), `query` adds filters.
    pub async fn runs_of(&self, cron: &str) -> Vec<Value> {
        self.list_all("/v2/runs", &[("cron_id", cron)]).await
    }

    /// The state of a run now.
    pub async fn run_state(&self, run: &str) -> String {
        self.run_get(run).await.json["state"]
            .as_str()
            .unwrap_or("?")
            .to_string()
    }

    /// Polls the run until its `state` is `state`; panics after `secs`.
    pub async fn wait_run(&self, run: &str, state: &str, secs: u64) -> Value {
        wait_until(
            Duration::from_secs(secs),
            &format!("run {run} reaches {state}"),
            || async move {
                let r = self.run_get(run).await;
                (r.json["state"] == json!(state)).then_some(r.json)
            },
        )
        .await
    }

    /// Polls the run until it is `succeeded`, `failed` or `cancelled`.
    pub async fn wait_terminal(&self, run: &str, secs: u64) -> Value {
        wait_until(
            Duration::from_secs(secs),
            &format!("run {run} ends"),
            || async move {
                let r = self.run_get(run).await;
                matches!(
                    r.json["state"].as_str(),
                    Some("succeeded" | "failed" | "cancelled")
                )
                .then_some(r.json)
            },
        )
        .await
    }

    /// The lines of a run's log (stops at the end of the stream, or `within`).
    pub async fn run_log(&self, run: &str, query: &[(&str, &str)], within: Duration) -> Resp {
        self.raw_stream(
            &format!("/v2/runs/{}/logs", enc(run)),
            query,
            10_000,
            within,
        )
        .await
    }

    /// Events (every page) of these types.
    pub async fn events_of(&self, types: &[&str]) -> Vec<Value> {
        self.events_after(0, types).await
    }
}

/// Asserts the §9 `CronRun` shape: every field present, `usage` included.
#[track_caller]
pub fn assert_run_shape(run: &Value) {
    for k in [
        "id",
        "cron_id",
        "revision",
        "attempt",
        "state",
        "created_at",
        "started_at",
        "finished_at",
        "exit_code",
        "message",
        "usage",
    ] {
        assert!(run.get(k).is_some(), "CronRun has no {k:?}: {run}");
    }
    assert!(
        run["id"].as_str().is_some_and(|s| !s.is_empty()),
        "run id: {run}"
    );
    assert!(run["attempt"].as_u64().is_some_and(|a| a >= 1), "{run}");
    assert!(run["created_at"].as_i64().is_some(), "{run}");
}

/// Whether a run is terminal.
pub fn is_terminal(run: &Value) -> bool {
    matches!(
        run["state"].as_str(),
        Some("succeeded" | "failed" | "cancelled")
    )
}

// ───────────────────────────── the fake Docker ─────────────────────────────

/// Containers of image `fixture/<cron_id>` exit with `code` `after` they started.
pub fn exit_when(world: &FakeWorld, cron_id: &str, code: i64, after: Duration) {
    world.exit_after(&pinned(cron_id), code, after);
}

/// Every container (running or not, removed or not) created for `run`, oldest first.
pub fn run_containers(world: &FakeWorld, run: &str) -> Vec<FakeContainer> {
    let mut v: Vec<FakeContainer> = world
        .containers()
        .into_iter()
        .filter(|c| c.spec.name.contains(run))
        .collect();
    let attempt = |c: &FakeContainer| -> u32 {
        c.alloc()
            .and_then(|a| a.rsplit('/').next().and_then(|n| n.parse().ok()))
            .unwrap_or(0)
    };
    v.sort_by_key(|c| (attempt(c), c.id.clone()));
    v
}

/// How many runtime calls of kind `op` named a container of `run`.
pub fn run_calls(world: &FakeWorld, run: &str, op: Op) -> usize {
    world
        .calls()
        .iter()
        .filter(|c| c.op == op && c.container.as_ref().is_some_and(|n| n.contains(run)))
        .count()
}

/// The attempt number (the last segment of the `nca.alloc` label) of a run container.
pub fn attempt_of(c: &FakeContainer) -> u32 {
    c.alloc()
        .and_then(|a| a.rsplit('/').next().map(str::to_string))
        .and_then(|n| n.parse().ok())
        .unwrap_or_else(|| panic!("no attempt in the alloc label of {}", c.spec.name))
}

/// Waits until `run` has `n` containers.
pub async fn wait_containers(world: &FakeWorld, run: &str, n: usize, secs: u64) {
    wait_until(
        Duration::from_secs(secs),
        &format!("{n} container(s) for run {run}"),
        || async move { (run_containers(world, run).len() >= n).then_some(()) },
    )
    .await;
}

// ───────────────────────────── the wall clock ─────────────────────────────

pub const MINUTE: i64 = 60_000;

pub fn now() -> i64 {
    now_ms()
}

/// The second of the current minute (0..60).
pub fn second_of_minute() -> i64 {
    (now() % MINUTE) / 1000
}

/// The first minute boundary strictly after `t`.
pub fn next_minute(t: i64) -> i64 {
    (t / MINUTE + 1) * MINUTE
}

/// Sleeps until the second of the minute is within `lo..=hi`.
pub async fn wait_second(lo: i64, hi: i64) {
    while !(lo..=hi).contains(&second_of_minute()) {
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
}

/// Sleeps until the wall clock reads `t` (ms).
pub async fn sleep_until(t: i64) {
    let d = t - now();
    if d > 0 {
        tokio::time::sleep(Duration::from_millis(d as u64)).await;
    }
}

/// `created_at` of every run in `runs`, ascending.
pub fn created_times(runs: &[Value]) -> Vec<i64> {
    let mut v: Vec<i64> = runs
        .iter()
        .map(|r| r["created_at"].as_i64().expect("created_at"))
        .collect();
    v.sort_unstable();
    v
}

/// The minute boundary at or before `t`.
pub fn minute_of(t: i64) -> i64 {
    t / MINUTE * MINUTE
}

// ───────────────────────────── a simulated leader clock ─────────────────────────────

/// The scheduled times (Unix ms) the daemon's own cron pass chooses for the crons committed in
/// the cluster, when the leader's clock reads each `step` from `from` to `to` in turn. The
/// committed state is the real cluster's; only the clock is simulated (as in
/// `review_job_clock.rs`). Returns `(cron key, scheduled_at)` pairs.
pub fn simulated_occurrences(
    c: &Cluster,
    node: usize,
    from: i64,
    to: i64,
    step: i64,
) -> BTreeSet<(String, i64)> {
    use nabedra_container_apps::jobs::cron_pass;
    use nabedra_container_apps::types::Command;
    let snap = c.nodes[node]
        .cluster()
        .group_state()
        .expect("a voter has state")
        .snapshot()
        .expect("snapshot");
    let mut out = BTreeSet::new();
    let mut t = from;
    while t <= to {
        for cmd in cron_pass(&snap, t) {
            if let Command::RecordCronOccurrence {
                cron,
                scheduled_at,
                skipped,
            } = cmd
            {
                assert!(!skipped);
                // The snapshot has no cursor, so the first pass names the latest occurrence
                // before the window: that one was the leader's before `from`, not in it.
                if scheduled_at > from {
                    out.insert((cron, scheduled_at));
                }
            }
        }
        t += step;
    }
    out
}

/// Unix ms of a UTC date and time.
pub fn utc_ms(y: i32, mo: u32, d: u32, h: u32, mi: u32) -> i64 {
    use chrono::TimeZone;
    chrono::Utc
        .with_ymd_and_hms(y, mo, d, h, mi, 0)
        .single()
        .expect("a valid UTC time")
        .timestamp_millis()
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

/// Polls the fake Docker every 20 ms until dropped or `finish`ed, recording the highest number
/// of run containers (`nca.alloc` label with a dot in its pod part) running at once.
pub struct RunningPeak {
    stop: Arc<AtomicBool>,
    task: tokio::task::JoinHandle<usize>,
}

impl RunningPeak {
    pub fn start(world: Arc<FakeWorld>) -> RunningPeak {
        let stop = Arc::new(AtomicBool::new(false));
        let flag = stop.clone();
        let task = tokio::spawn(async move {
            let mut peak = 0;
            while !flag.load(Ordering::Relaxed) {
                let n = world
                    .running()
                    .iter()
                    .filter(|c| {
                        c.alloc()
                            .and_then(|a| a.split('/').nth(1).map(|p| p.contains('.')))
                            .unwrap_or(false)
                    })
                    .count();
                peak = peak.max(n);
                tokio::time::sleep(Duration::from_millis(20)).await;
            }
            peak
        });
        RunningPeak { stop, task }
    }

    pub async fn finish(self) -> usize {
        self.stop.store(true, Ordering::Relaxed);
        self.task.await.expect("peak task")
    }
}

/// What a [`RunSampler`] saw of the runs of one cron.
#[derive(Clone, Debug, Default)]
pub struct RunSamples {
    /// The most runs `running` at once in a sample taken at or after `since`.
    pub peak_running: usize,
    /// Every state each run was ever seen in, by run id.
    pub states: std::collections::BTreeMap<String, BTreeSet<String>>,
    /// The most runs the list held at once.
    pub peak_listed: usize,
    /// Samples taken.
    pub samples: u64,
}

/// Lists the runs of a cron every 500 ms until [`RunSampler::finish`]ed (COR-098: "status
/// sampled every 500 ms"), recording how many ran at once from `since` on and every state seen.
pub struct RunSampler {
    stop: Arc<AtomicBool>,
    task: tokio::task::JoinHandle<RunSamples>,
}

impl RunSampler {
    pub fn start(api: V2, cron: &str, since: i64) -> RunSampler {
        let stop = Arc::new(AtomicBool::new(false));
        let flag = stop.clone();
        let cron = cron.to_string();
        let task = tokio::spawn(async move {
            let mut out = RunSamples::default();
            while !flag.load(Ordering::Relaxed) {
                let r = api
                    .get(&format!("/v2/runs?cron_id={}&limit=200", enc(&cron)))
                    .await;
                if r.status == 200 {
                    let runs = r.items();
                    out.samples += 1;
                    out.peak_listed = out.peak_listed.max(runs.len());
                    let mut running = 0;
                    for run in &runs {
                        let id = run["id"].as_str().unwrap_or("?").to_string();
                        let state = run["state"].as_str().unwrap_or("?").to_string();
                        if state == "running" {
                            running += 1;
                        }
                        out.states.entry(id).or_default().insert(state);
                    }
                    if now() >= since {
                        out.peak_running = out.peak_running.max(running);
                    }
                }
                tokio::time::sleep(Duration::from_millis(500)).await;
            }
            out
        });
        RunSampler { stop, task }
    }

    pub async fn finish(self) -> RunSamples {
        self.stop.store(true, Ordering::Relaxed);
        self.task.await.expect("sampler task")
    }
}

/// Concurrent run helper: `n` futures started together.
pub async fn together<F, T>(futs: Vec<F>) -> Vec<T>
where
    F: std::future::Future<Output = T> + Send + 'static,
    T: Send + 'static,
{
    let handles: Vec<_> = futs.into_iter().map(tokio::spawn).collect();
    let mut out = Vec::new();
    for h in handles {
        out.push(h.await.expect("task"));
    }
    out
}

/// Instants of the `Start` calls of the containers of `run`, in order (monotonic clock).
pub fn start_instants(world: &FakeWorld, run: &str) -> Vec<Instant> {
    world
        .calls()
        .iter()
        .filter(|c| c.op == Op::Start && c.container.as_ref().is_some_and(|n| n.contains(run)))
        .map(|c| c.at)
        .collect()
}

/// For each attempt of `run` (a container of its own, oldest first): the instant of its
/// runtime `Start` call and the instant of the first `Stop` or `Remove` call after it, if any.
pub fn attempt_spans(world: &FakeWorld, run: &str) -> Vec<(Instant, Option<Instant>)> {
    let calls = world.calls();
    run_containers(world, run)
        .iter()
        .map(|c| {
            let name = Some(c.spec.name.as_str());
            let start = calls
                .iter()
                .find(|k| k.op == Op::Start && k.container.as_deref() == name)
                .map(|k| k.at)
                .unwrap_or_else(|| panic!("container {} was never started", c.spec.name));
            let end = calls
                .iter()
                .filter(|k| matches!(k.op, Op::Stop | Op::Remove))
                .filter(|k| k.container.as_deref() == name && k.at >= start)
                .map(|k| k.at)
                .min();
            (start, end)
        })
        .collect()
}

/// Waits until attempt `attempt` (1-based) of `run` has a running container, then makes that
/// container exit with `code` by itself (a program that ended).
pub async fn end_attempt(world: &FakeWorld, run: &str, attempt: usize, code: i64) {
    wait_until(
        Duration::from_secs(40),
        &format!("attempt {attempt} of run {run} runs and can be ended with {code}"),
        || async move {
            let alloc = run_containers(world, run).get(attempt - 1)?.alloc()?;
            (world.exit_with(&alloc, code) > 0).then_some(())
        },
    )
    .await;
}

/// Instants of the `Stop` calls of the containers of `run`.
pub fn stop_instants(world: &FakeWorld, run: &str) -> Vec<Instant> {
    world
        .calls()
        .iter()
        .filter(|c| c.op == Op::Stop && c.container.as_ref().is_some_and(|n| n.contains(run)))
        .map(|c| c.at)
        .collect()
}
