//! Helpers of the app-runtime tests (`v2_runtime.rs`, `v2_rollouts.rs`): test ids 74-83.
//! Included by those two files with `#[path = "support/v2_runtime.rs"] mod rt;` (so
//! `support/mod.rs` stays untouched).
//!
//! # What these tests drive
//!
//! In-process clusters of real nodes over the fake Docker (`support/fakes.rs`). The daemon's
//! health timings are the production ones (readiness every 5 s and 3 failures, liveness every
//! 10 s and 3 failures, 2 s start-up probes, a 10 s healthy hold in a rollout, a 5 s rollout task
//! tick); nothing shortens them, so a test that waits for a probe verdict waits real seconds.
//! The 10-minute no-progress deadline and the 5-minute start-up window are constants too, so
//! those two time paths are NOT covered; the crash-loop path ("exited 3 times") is.
//!
//! The fake answers a health probe from `FakeWorld::set_health(pattern, ..)`. The pattern is a
//! substring of the container's pinned image or of its `nca.alloc` label (`<app>/main/<slot>`),
//! and the latest matching setting wins. The helpers below use the image digest for "this
//! version" and the alloc label for "this slot"; do not mix both on one pod in one test.
//!
//! # Test ids
//!
//! Ids 74..=83 give the loopback range `127.<id>.x.y`. A test file has more tests than ids, so
//! a test takes a [`lane`] (a mutex per id): at most ten clusters live at a time and two never
//! share an address range, and at most four run at a time (DECISIONS 23: a quiet machine).

#![allow(dead_code)]

use crate::support::cluster::{Cluster, LONG, NodeOpts, SHORT};
use crate::support::fakes::{FakeHealth, Op};
use crate::support::v2::*;
use crate::support::{wait_for, wait_until};
use nabedra_container_apps::cluster::{JoinOptions, keys};
use nabedra_container_apps::types::{FactsReport, MachineFacts, Reserve, ReserveRequest};
use serde_json::{Value, json};
use std::collections::BTreeMap;
use std::time::{Duration, Instant};

pub const MIB: u64 = 1 << 20;

// ───────────────────────────── lanes ─────────────────────────────

static LANES: [tokio::sync::Mutex<()>; 10] = [const { tokio::sync::Mutex::const_new(()) }; 10];
static RUNNING: tokio::sync::Semaphore = tokio::sync::Semaphore::const_new(4);
const FIRST_ID: u8 = 74;

/// The right to run one cluster in one lane.
pub struct LaneGuard {
    _lane: tokio::sync::MutexGuard<'static, ()>,
    _slot: tokio::sync::SemaphorePermit<'static>,
}

/// Takes lane `n % 10` for the life of the returned guard; the test id is `74 + n % 10`.
pub async fn lane(n: usize) -> (LaneGuard, u8) {
    let n = n % 10;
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

// ───────────────────────────── app declarations ─────────────────────────────

/// An app of `image` (`repo/name:tag`, two path segments so the pinned name is predictable)
/// with a `health` path `/h` (so a probe answers per `probe=ready|live`), a small pod and
/// `scale` pods.
pub fn svc(id: &str, image: &str, scale: u32) -> AppJson {
    app_json(id)
        .image(image)
        .scale(scale)
        .cpu(0.05)
        .memory(32 * MIB)
        .health("/h")
}

/// [`svc`] without a `health` path: the check is a TCP connect to `port`.
pub fn svc_tcp(id: &str, image: &str, scale: u32) -> AppJson {
    let mut a = svc(id, image, scale);
    a.0["pod_spec"]
        .as_object_mut()
        .expect("pod_spec")
        .remove("health");
    a
}

// ───────────────────────────── the fleet ─────────────────────────────

/// A cluster of in-process nodes with an admin credential, living in one lane.
pub struct Rt {
    pub c: Cluster,
    pub admin: String,
    /// Nodes `0..controllers` are controllers (voters when there are three).
    pub controllers: usize,
    _lane: LaneGuard,
}

impl Rt {
    /// `controllers` controller nodes (1 to 3; three make three voters) and `workers` workers,
    /// enrolled and serving.
    pub async fn start(lane_no: usize, controllers: usize, workers: usize) -> Rt {
        let (guard, id) = lane(lane_no).await;
        let mut c = Cluster::new(id).await;
        for _ in 0..controllers + workers {
            c.add_node(NodeOpts::default()).await;
        }
        c.init(0).await;
        for i in 1..controllers {
            c.join(i).await;
        }
        if controllers >= 3 {
            c.wait_voters(3).await;
        }
        let admin = admin_credential(&c);
        let mut rt = Rt {
            c,
            admin,
            controllers,
            _lane: guard,
        };
        for i in controllers..controllers + workers {
            rt.join_worker(i).await;
        }
        rt
    }

    async fn join_worker(&mut self, idx: usize) {
        let token = self
            .c
            .admin()
            .await
            .create_token("join", Some("10m"), Some(1))
            .await
            .expect("create join token")
            .1;
        let peer = self.c.any_up_except(idx);
        self.c.start(idx).await;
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
    }

    /// Adds one more worker node to a running cluster; returns its index.
    pub async fn add_worker(&mut self) -> usize {
        let idx = self.c.add_node(NodeOpts::default()).await;
        self.join_worker(idx).await;
        idx
    }

    /// Makes node `i` a machine of exactly `cpu_milli`, `memory` and `disk` with no reservation
    /// (every in-process node measures the real host, which is far larger than any test pod).
    /// Waits until the committed record shows that size. Call it before deploying anything.
    pub async fn set_size(&self, i: usize, cpu_milli: u64, memory: u64, disk: u64) {
        let node = self.c.nodes[i].node.as_ref().expect("node is up");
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
        let r = &self;
        wait_until(
            LONG,
            &format!("node {i}'s record shows its size"),
            || async move {
                let m = r.api().get(&format!("/v2/machines/{}", r.id(i))).await;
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

    /// Stops node `i` and starts it again from its data dir; waits until it serves. Its
    /// containers keep running in the fake Docker, as they do when the real daemon restarts.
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

    /// The machine id (the wire string) of node `i`.
    pub fn id(&self, i: usize) -> String {
        self.c.nodes[i].id().to_string()
    }

    /// The node index of the machine with this wire id.
    pub fn idx_of(&self, id: &str) -> usize {
        (0..self.c.nodes.len())
            .find(|i| self.c.nodes[*i].machine.is_some() && self.id(*i) == id)
            .unwrap_or_else(|| panic!("no node has machine id {id}"))
    }

    /// The node index of the leader, as `GET /v2/cluster/status` names it.
    pub async fn leader_idx(&self) -> usize {
        let r = &self;
        wait_until(
            LONG,
            "a leader is named by the cluster status",
            || async move {
                let s = r.api().cluster_status().await;
                if s.status != 200 {
                    return None;
                }
                let id = s.json["leader_id"].as_str()?.to_string();
                let idx = r.idx_of(&id);
                r.c.nodes[idx].up().then_some(idx)
            },
        )
        .await
    }

    // ── what the API says ──

    pub async fn deploy(&self, app: impl Into<Value>) -> Value {
        self.api().deploy(app).await.ok()
    }

    pub async fn wait_ready(&self, dep: &Value, secs: u64) -> Value {
        self.api()
            .wait_ready(dep["id"].as_str().expect("deployment id"), secs_(secs))
            .await
    }

    pub async fn status(&self, app: &str) -> Value {
        self.api().app_status(app).await.ok()
    }

    pub async fn pods(&self, app: &str) -> Vec<Value> {
        self.api().pods(app).await
    }

    pub async fn dep(&self, dep: &Value) -> Value {
        self.api()
            .deployment_status(dep["id"].as_str().expect("deployment id"))
            .await
            .ok()
    }

    /// Waits until the app has exactly `n` ready pods by `apps.status` and returns the status.
    pub async fn wait_ready_pods(&self, app: &str, n: u64, secs: u64) -> Value {
        let start = Instant::now();
        loop {
            let s = self.api().app_status(app).await;
            if s.status == 200 && s.json["ready_pods"] == json!(n) {
                return s.json;
            }
            if start.elapsed() > secs_(secs) {
                panic!(
                    "app {app}: {n} ready pods by apps.status not reached in {secs}s; status {} \
                     pods {} containers {:?}",
                    s.json,
                    summary(&self.pods(app).await),
                    self.ctrs(app)
                );
            }
            tokio::time::sleep(Duration::from_millis(200)).await;
        }
    }

    /// The pods of `app` that are ready, by id.
    pub async fn ready_ids(&self, app: &str) -> Vec<String> {
        ready_ids(&self.pods(app).await)
    }

    /// Cluster revision now.
    pub async fn revision(&self) -> u64 {
        self.api().revision().await
    }

    /// The id of the newest event (0 when none): a cursor for [`V2::events_after`].
    pub async fn cursor(&self) -> u64 {
        self.api()
            .list_all("/v2/events", &[])
            .await
            .last()
            .and_then(|e| e["id"].as_u64())
            .unwrap_or(0)
    }

    // ── what the fake Docker says ──

    /// The digest the registry gives `image` (`repo/name:tag`) once normalized: set health or
    /// failures against it BEFORE deploying that image.
    pub fn digest(&self, image: &str) -> String {
        self.c.world.resolve(&format!("docker.io/{image}"))
    }

    /// Running containers of `app` in the fake Docker.
    pub fn ctrs(&self, app: &str) -> Vec<Ctr> {
        self.c
            .world
            .running_of(&format!("{app}/"))
            .into_iter()
            .map(|c| Ctr {
                id: c.id.clone(),
                alloc: c.alloc().unwrap_or_default(),
                generation: c.generation().unwrap_or(0),
                machine: c.machine,
                ip: c.spec.ip.map(|ip| ip.to_string()),
                started_at: c.started_at,
            })
            .collect()
    }

    /// The running container of one slot (`<app>/main/<slot>`), when exactly one runs.
    pub fn ctr_of(&self, alloc: &str) -> Option<Ctr> {
        let app = alloc.split('/').next().unwrap_or("");
        let mut v: Vec<Ctr> = self
            .ctrs(app)
            .into_iter()
            .filter(|c| c.alloc == alloc)
            .collect();
        (v.len() == 1).then(|| v.remove(0))
    }

    /// Container ids by slot label for a stateless app with one container per slot.
    pub fn ids_by_slot(&self, app: &str) -> BTreeMap<String, String> {
        self.ctrs(app)
            .into_iter()
            .map(|c| (c.alloc, c.id))
            .collect()
    }

    /// How many times a container of `alloc` was started (every `Start` the runtime saw).
    pub fn starts_of(&self, alloc: &str) -> usize {
        self.c
            .world
            .calls()
            .iter()
            .filter(|c| c.op == Op::Start && c.alloc.as_deref() == Some(alloc))
            .count()
    }

    /// How many times the runtime was asked to stop a container of `alloc`.
    pub fn stops_of(&self, alloc: &str) -> usize {
        self.c
            .world
            .calls()
            .iter()
            .filter(|c| c.op == Op::Stop && c.alloc.as_deref() == Some(alloc))
            .count()
    }

    /// Stop calls the runtime saw for containers of `app` (any generation).
    pub fn stops_of_app(&self, app: &str) -> usize {
        let prefix = format!("{app}/");
        self.c
            .world
            .calls()
            .iter()
            .filter(|c| {
                c.op == Op::Stop && c.alloc.as_deref().is_some_and(|a| a.starts_with(&prefix))
            })
            .count()
    }

    /// Makes the probes of every container whose image or alloc label contains `pattern`
    /// answer `ready` and `live` as given.
    pub fn health(&self, pattern: &str, ready: bool, live: bool) {
        self.c.world.set_health(pattern, FakeHealth { ready, live });
    }

    // ── what the resolver says ──

    /// The sorted addresses `<app>.internal` has in node `i`'s resolver table (`None`: no such
    /// name).
    pub fn dns(&self, i: usize, app: &str) -> Option<Vec<String>> {
        let view = self.c.nodes[i].cluster().view.current()?;
        let table = nabedra_container_apps::net::dns::table_from_view(&view);
        table.records.get(&format!("{app}.internal")).map(|v| {
            let mut ips: Vec<String> = v.iter().map(|ip| ip.to_string()).collect();
            ips.sort();
            ips
        })
    }

    /// Every name node `i`'s resolver table holds.
    pub fn dns_names(&self, i: usize) -> Vec<String> {
        let Some(view) = self.c.nodes[i].cluster().view.current() else {
            return Vec::new();
        };
        nabedra_container_apps::net::dns::table_from_view(&view)
            .records
            .keys()
            .cloned()
            .collect()
    }

    /// Waits until `<app>.internal` holds exactly `want` on every controller that is up and
    /// hosts a pod of the app (a machine's view lists the apps it runs or is connected to, so a
    /// controller with no pod of the app has no such name; with no pod at all, every controller
    /// is checked).
    pub async fn wait_dns(&self, app: &str, want: &[String], secs: u64) {
        let mut want = want.to_vec();
        want.sort();
        let r = &self;
        wait_for(
            secs_(secs),
            &format!("{app}.internal holds exactly {want:?} on every controller"),
            || {
                let want = want.clone();
                async move {
                    let hosts: Vec<String> = r
                        .pods(app)
                        .await
                        .iter()
                        .filter_map(|p| p["machine_id"].as_str().map(str::to_string))
                        .collect();
                    (0..r.controllers)
                        .filter(|i| r.c.nodes[*i].up())
                        .filter(|i| hosts.is_empty() || hosts.contains(&r.id(*i)))
                        .all(|i| r.dns(i, app).unwrap_or_default() == want)
                }
            },
        )
        .await;
    }
}

/// One running container of the fake Docker.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Ctr {
    pub id: String,
    /// `<app>/main/<slot>`.
    pub alloc: String,
    pub generation: u64,
    pub machine: usize,
    pub ip: Option<String>,
    /// When the process last started (the fake keeps the container id across a restart).
    pub started_at: Option<i64>,
}

pub fn secs_(n: u64) -> Duration {
    Duration::from_secs(n)
}

// ───────────────────────────── pods and statuses ─────────────────────────────

/// Ids of the ready pods in a pod list, sorted.
pub fn ready_ids(pods: &[Value]) -> Vec<String> {
    let mut v: Vec<String> = pods
        .iter()
        .filter(|p| p["ready"] == json!(true))
        .map(|p| p["id"].as_str().unwrap_or("").to_string())
        .collect();
    v.sort();
    v
}

/// Ids of every pod in a list, sorted.
pub fn ids(pods: &[Value]) -> Vec<String> {
    let mut v: Vec<String> = pods
        .iter()
        .map(|p| p["id"].as_str().unwrap_or("").to_string())
        .collect();
    v.sort();
    v
}

/// Addresses of the ready pods in a list, sorted.
pub fn ready_addrs(pods: &[Value]) -> Vec<String> {
    let mut v: Vec<String> = pods
        .iter()
        .filter(|p| p["ready"] == json!(true))
        .flat_map(|p| {
            p["addresses"]
                .as_array()
                .cloned()
                .unwrap_or_default()
                .into_iter()
                .filter_map(|a| a.as_str().map(str::to_string))
        })
        .collect();
    v.sort();
    v
}

/// The pod of `app` running in `slot` (`:<slot>:` in its id).
pub fn pod_of_slot(pods: &[Value], slot: u32) -> Option<&Value> {
    let needle = format!(":{slot}:");
    pods.iter()
        .find(|p| p["id"].as_str().is_some_and(|i| i.contains(&needle)))
}

const POD_KEYS: [&str; 13] = [
    "id",
    "app_id",
    "kind",
    "machine_id",
    "generation",
    "image",
    "status",
    "ready",
    "addresses",
    "created_at",
    "message",
    "cpu_usage",
    "memory_usage",
];

const STATUS_KEYS: [&str; 10] = [
    "app_id",
    "revision",
    "generation",
    "desired_pods",
    "ready_pods",
    "running_pods",
    "pending_pods",
    "stopped",
    "state",
    "message",
];

pub const POD_STATES: [&str; 9] = [
    "pending", "pulling", "starting", "running", "ready", "draining", "stopped", "failed",
    "unknown",
];

fn keys_of(v: &Value) -> Vec<String> {
    let mut k: Vec<String> = v
        .as_object()
        .unwrap_or_else(|| panic!("not an object: {v}"))
        .keys()
        .cloned()
        .collect();
    k.sort();
    k
}

fn sorted(keys: &[&str]) -> Vec<String> {
    let mut k: Vec<String> = keys.iter().map(|s| s.to_string()).collect();
    k.sort();
    k
}

/// Asserts the §9 `Pod` shape: exactly the documented fields, each of its type, the status one
/// of the enumeration, `ready` consistent with `status`, the image digest-pinned.
#[track_caller]
pub fn assert_pod_shape(p: &Value) {
    assert_eq!(keys_of(p), sorted(&POD_KEYS), "Pod fields: {p}");
    assert!(
        p["id"].as_str().is_some_and(|s| !s.is_empty()),
        "Pod.id: {p}"
    );
    assert!(p["app_id"].is_string(), "Pod.app_id: {p}");
    assert!(
        matches!(p["kind"].as_str(), Some("app" | "handler")),
        "Pod.kind: {p}"
    );
    assert!(
        p["machine_id"].as_str().is_some_and(|m| m.len() == 16
            && m.bytes()
                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))),
        "Pod.machine_id: {p}"
    );
    assert!(p["generation"].as_u64().is_some(), "Pod.generation: {p}");
    let image = p["image"].as_str().unwrap_or("");
    let digest = image.rsplit_once("@sha256:").map(|(_, d)| d).unwrap_or("");
    assert!(
        digest.len() == 64 && digest.bytes().all(|b| b.is_ascii_hexdigit()),
        "Pod.image is not digest-pinned: {p}"
    );
    let status = p["status"].as_str().unwrap_or("");
    assert!(POD_STATES.contains(&status), "Pod.status {status:?}: {p}");
    assert!(p["ready"].is_boolean(), "Pod.ready: {p}");
    assert_eq!(
        p["ready"],
        json!(status == "ready"),
        "Pod.ready and Pod.status disagree: {p}"
    );
    let addrs = p["addresses"].as_array().expect("Pod.addresses is a list");
    assert!(
        !addrs.is_empty()
            && addrs.iter().all(|a| a
                .as_str()
                .is_some_and(|s| s.parse::<std::net::Ipv4Addr>().is_ok())),
        "Pod.addresses: {p}"
    );
    assert!(
        p["created_at"]
            .as_i64()
            .is_some_and(|t| t > 1_600_000_000_000),
        "Pod.created_at is not Unix milliseconds: {p}"
    );
    assert!(
        p["message"].is_null() || p["message"].is_string(),
        "Pod.message: {p}"
    );
    assert!(
        p["cpu_usage"].is_null() || p["cpu_usage"].is_number(),
        "Pod.cpu_usage: {p}"
    );
    assert!(
        p["memory_usage"].is_null() || p["memory_usage"].is_u64() || p["memory_usage"].is_i64(),
        "Pod.memory_usage: {p}"
    );
}

/// Asserts the §9 `AppStatus` shape and the arithmetic every status obeys.
#[track_caller]
pub fn assert_status_shape(s: &Value) {
    assert_eq!(keys_of(s), sorted(&STATUS_KEYS), "AppStatus fields: {s}");
    for k in [
        "revision",
        "generation",
        "desired_pods",
        "ready_pods",
        "running_pods",
        "pending_pods",
    ] {
        assert!(s[k].is_u64(), "AppStatus.{k}: {s}");
    }
    assert!(s["stopped"].is_boolean(), "AppStatus.stopped: {s}");
    assert!(
        matches!(
            s["state"].as_str(),
            Some("pending" | "rolling_out" | "ready" | "failed" | "stopped" | "degraded")
        ),
        "AppStatus.state: {s}"
    );
    assert!(
        s["message"].is_null() || s["message"].is_string(),
        "AppStatus.message: {s}"
    );
}

// ───────────────────────────── sampling ─────────────────────────────

/// One look at an app during a rollout: the deployment first, then the status, then the pods,
/// then the fake Docker (so a state read as `ready` is judged against pods read after it).
#[derive(Clone, Debug)]
pub struct Snap {
    pub at: Instant,
    pub dep_state: String,
    pub dep_message: Option<String>,
    pub status: Value,
    pub pods: Vec<Value>,
    pub containers: Vec<Ctr>,
}

impl Snap {
    /// Pods that count as present: placed (a pod that waits for a machine is listed with
    /// `machine_id: null`, decision 31, and is not present anywhere) and not draining or
    /// stopped.
    pub fn active(&self) -> Vec<&Value> {
        self.pods
            .iter()
            .filter(|p| !p["machine_id"].is_null())
            .filter(|p| !matches!(p["status"].as_str(), Some("draining" | "stopped")))
            .collect()
    }
    /// Pods listed with no machine (decision 31).
    pub fn unplaced(&self) -> Vec<&Value> {
        self.pods
            .iter()
            .filter(|p| p["machine_id"].is_null())
            .collect()
    }
    pub fn ready(&self) -> usize {
        self.pods
            .iter()
            .filter(|p| p["ready"] == json!(true))
            .count()
    }
    pub fn of_generation(&self, g: u64) -> Vec<&Value> {
        self.active()
            .into_iter()
            .filter(|p| p["generation"] == json!(g))
            .collect()
    }
}

impl Rt {
    pub async fn snap(&self, app: &str, dep: &Value) -> Snap {
        let api = self.api();
        let d = api
            .deployment_status(dep["id"].as_str().expect("deployment id"))
            .await;
        let (dep_state, dep_message) = if d.status == 200 {
            (
                d.json["state"].as_str().unwrap_or("?").to_string(),
                d.json["message"].as_str().map(str::to_string),
            )
        } else {
            (format!("http-{}", d.status), None)
        };
        let status = api.app_status(app).await.json;
        let pods = api.pods(app).await;
        Snap {
            at: Instant::now(),
            dep_state,
            dep_message,
            status,
            pods,
            containers: self.ctrs(app),
        }
    }

    /// Samples `app` every 100 ms until `done` holds for a sample (that sample is included) or
    /// `limit` passes (panics with the last sample).
    pub async fn sample_until(
        &self,
        app: &str,
        dep: &Value,
        limit: Duration,
        done: impl Fn(&Snap) -> bool,
    ) -> Vec<Snap> {
        let start = Instant::now();
        let mut out = Vec::new();
        loop {
            let s = self.snap(app, dep).await;
            let stop = done(&s);
            out.push(s);
            if stop {
                return out;
            }
            if start.elapsed() > limit {
                let last = out.last().expect("a sample");
                panic!(
                    "{app}: condition not reached within {limit:?}; last sample: deployment {} \
                     {:?}, status {}, pods {}",
                    last.dep_state,
                    last.dep_message,
                    last.status,
                    summary(&last.pods)
                );
            }
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
    }
}

/// `id status ready gen` of every pod, for messages.
pub fn summary(pods: &[Value]) -> String {
    pods.iter()
        .map(|p| {
            format!(
                "[{} {} ready={} gen={} msg={}]",
                p["id"], p["status"], p["ready"], p["generation"], p["message"]
            )
        })
        .collect::<Vec<_>>()
        .join(" ")
}

/// The slot number in a pod id `<app>:<slot>:<allocated_at>`.
pub fn slot_of(pod_id: &str) -> u32 {
    pod_id
        .split(':')
        .nth(1)
        .and_then(|s| s.parse().ok())
        .unwrap_or_else(|| panic!("not an app pod id: {pod_id}"))
}

/// `data` keys of an event, sorted.
pub fn data_keys(e: &Value) -> Vec<String> {
    keys_of(&e["data"])
}

pub fn keys(list: &[&str]) -> Vec<String> {
    sorted(list)
}
