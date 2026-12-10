//! Helpers of the volumes tests (`v2_volumes.rs`, `v2_volume_provisioning.rs`): test ids
//! 110-117 (DECISIONS 19). Included by each test file with
//! `#[path = "support/v2_volumes.rs"] mod vol;` next to `#[path = "support/v2_machines.rs"]
//! mod mach;`, whose `Fleet` it reuses (machines of set sizes and zones).
//!
//! # What is in here
//!
//! - [`vfleet`]: a cluster of tiny controllers (they never take a test pod) and workers with
//!   an exact size, a zone and a cloud instance id. Every node gets the shortened volume
//!   timings of a [`Tune`] and ONE shared directory standing in for the cloud's block
//!   devices (`NodeConfig::fake_block_devices`): a disk that moves between machines keeps its
//!   bytes, and each node's own `<data>/volumes/_mounts/<volume_id>.mounted` marker says that
//!   THIS node has the disk mounted.
//! - [`Log`]: the `volume.*` events a test reads (the test plays the handler by hand).
//! - [`Cloud`]: a handler that answers every `volume.*` event by itself against a fake cloud
//!   (disks, the instance each is attached to) and records every violation of the cloud's own
//!   rules: a disk attached to two instances, an attach in the wrong zone, a create without
//!   an instance. A test can [`Cloud::hold`] or [`Cloud::mute`] one verb.
//! - [`Sampler`]: every 40 ms looks for two running containers of one slot, two running
//!   containers on one bind source, one disk mounted by two nodes, and fewer running slots
//!   than a rollout may leave.
//! - small builders: [`vapp`], [`Vol::vol`], [`handler_app`].
//!
//! The daemon runs on the real clock (a test shortens the timings through `NodeConfig`).

#![allow(dead_code)]

use crate::mach::{self, Fleet, GIB, Spec};
use crate::support::cluster::{LONG, SHORT};
use crate::support::fakes::FakeContainer;
use crate::support::v2::*;
use crate::support::wait_until;
use nabedra_container_apps::cluster::keys;
use nabedra_container_apps::types::{FactsReport, ReserveRequest};
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

/// Test id of lane 0 (DECISIONS 19: volumes 110-117).
pub const FIRST_ID: u8 = 110;
pub const LANES: usize = 8;

// ───────────────────────────── timings and fleets ─────────────────────────────

/// The daemon timings a volumes test shortens.
#[derive(Clone, Copy, Debug)]
pub struct Tune {
    /// An unanswered `volume.*` request is sent again this often (plan: 10 minutes).
    pub repeat: Duration,
    /// A slot with no pod this long has its disk detached (plan: 5 minutes).
    pub idle_detach: Duration,
    /// A machine unreachable this long has its disks force-detached (plan: 5 minutes).
    pub force_detach: Duration,
    /// `capacity_grace` (plan: 30 s).
    pub grace: Duration,
}

impl Tune {
    /// Nothing fires inside a test: every timer is ten minutes.
    pub fn quiet() -> Tune {
        let t = Duration::from_secs(600);
        Tune {
            repeat: t,
            idle_detach: t,
            force_detach: t,
            grace: t,
        }
    }
    pub fn repeat(mut self, s: u64) -> Tune {
        self.repeat = Duration::from_secs(s);
        self
    }
    pub fn idle(mut self, s: u64) -> Tune {
        self.idle_detach = Duration::from_secs(s);
        self
    }
    pub fn force(mut self, s: u64) -> Tune {
        self.force_detach = Duration::from_secs(s);
        self
    }
    pub fn grace(mut self, s: u64) -> Tune {
        self.grace = Duration::from_secs(s);
        self
    }
}

/// A controller: too small for any pod of these tests, so it never takes one.
pub fn ctl() -> Spec {
    Spec::exact(0.25, 256, 10)
}

/// A worker of these tests: 4 cores, 8 GiB, `disk_gib` of disk, in `zone`, instance `id`.
#[derive(Clone, Debug)]
pub struct W {
    pub spec: Spec,
    pub instance: String,
}

pub fn w(zone: &str, instance: &str) -> W {
    w_disk(zone, instance, 100)
}

pub fn w_disk(zone: &str, instance: &str, disk_gib: u64) -> W {
    W {
        spec: Spec::exact(4.0, 8192, disk_gib).zone(zone),
        instance: instance.to_string(),
    }
}

/// A worker without a zone (and without an instance id).
pub fn w_plain(disk_gib: u64) -> W {
    W {
        spec: Spec::exact(4.0, 8192, disk_gib),
        instance: String::new(),
    }
}

/// One node that is a controller and takes pods (8 cores, 16 GiB, 200 GiB): for the tests of
/// what a declaration is accepted or refused for.
pub async fn solo(lane_no: usize) -> Fleet {
    mach::set_first_id(FIRST_ID);
    Fleet::exact(lane_no, vec![Spec::roomy()], 1).await
}

/// A client of any controller that is up (after a test stopped some).
pub fn up_api(f: &Fleet) -> V2 {
    for i in 0..f.controllers {
        if f.c.nodes[i].up() {
            return f.v2(i);
        }
    }
    panic!("no controller is up");
}

/// A fleet plus what the volumes tests keep next to it.
pub struct V {
    pub f: Fleet,
    /// The directory standing in for the cloud's block devices and NFS exports.
    pub fake: PathBuf,
    /// An `infrastructure` key (what a volume handler's run holds).
    pub infra: String,
    /// Node indexes of the workers.
    pub workers: Vec<usize>,
    pub controllers: usize,
}

impl V {
    pub fn api(&self) -> V2 {
        self.f.api()
    }
    pub fn infra_client(&self, node: usize) -> V2 {
        V2::node_tls(&self.f.c, node, Some(&self.infra))
    }
    /// The `_mounts` directory of every node.
    pub fn mount_dirs(&self) -> Vec<(usize, PathBuf)> {
        (0..self.f.c.nodes.len())
            .map(|i| (i, self.f.c.nodes[i].cfg.volumes_dir().join("_mounts")))
            .collect()
    }
    /// The nodes that have `volume_id` mounted now (a marker in their `_mounts`).
    pub fn mounted_on(&self, volume_id: &str) -> Vec<usize> {
        self.mount_dirs()
            .into_iter()
            .filter(|(_, d)| d.join(format!("{volume_id}.mounted")).exists())
            .map(|(i, _)| i)
            .collect()
    }
    /// The journal of the fake devices (`format`, `mount`, `unmount`, `grow`).
    pub fn journal(&self) -> Vec<String> {
        std::fs::read_to_string(self.fake.join("journal"))
            .unwrap_or_default()
            .lines()
            .map(str::to_string)
            .collect()
    }
    /// The directory a fake disk `ext` stands for.
    pub fn disk_dir(&self, ext: &str) -> PathBuf {
        self.fake.join(ext)
    }
    /// Deploys a handler app for `volume.*` and makes its runs end at once.
    pub async fn with_handler(&self) {
        self.f
            .c
            .world
            .exit_after("fixture/vh", 0, Duration::from_millis(300));
        self.f.api().deploy(handler_app("vh")).await.ok();
    }
    /// The handler's answers, played against a fake cloud from the first event on.
    pub fn cloud(&self) -> Cloud {
        let admin: Vec<V2> = (0..self.controllers).map(|i| self.f.v2(i)).collect();
        let infra: Vec<V2> = (0..self.controllers)
            .map(|i| self.infra_client(i))
            .collect();
        Cloud::start(admin, infra)
    }
    /// A sampler over this fleet.
    pub fn sampler(&self, opts: SampleOpts) -> Sampler {
        Sampler::start(self.f.c.world.clone(), self.mount_dirs(), opts)
    }
    pub fn node(&self, machine_id: &str) -> usize {
        self.f
            .idx_of(machine_id)
            .unwrap_or_else(|| panic!("no node has machine id {machine_id}"))
    }
    /// Allocated disk of node `i` (bytes).
    pub async fn disk_allocated(&self, i: usize) -> i64 {
        self.f.res(i).await[2].2
    }
    pub async fn shutdown(self) {
        self.f.shutdown().await;
    }
}

/// A cluster of `controllers` controllers (voters up to three) and the given workers, every
/// node exactly its [`Spec`]; the workers carry their zone and cloud instance id.
pub async fn vfleet(lane_no: usize, controllers: usize, workers: Vec<W>, tune: Tune) -> V {
    assert!(lane_no < LANES, "lane {lane_no}: volumes have ids 110-117");
    mach::set_first_id(FIRST_ID);
    let mut specs = vec![ctl(); controllers];
    specs.extend(workers.iter().map(|w| w.spec.clone()));
    let mut f = Fleet::empty(lane_no, specs.len(), true).await;
    let fake = f.c.tmp.path().join("fake-disks");
    for n in f.c.nodes.iter_mut() {
        n.cfg.fake_block_devices = Some(fake.clone());
        n.cfg.volume_repeat = tune.repeat;
        n.cfg.volume_idle_detach = tune.idle_detach;
        n.cfg.volume_force_detach = tune.force_detach;
        n.cfg.capacity_grace = tune.grace;
    }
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
    for (i, s) in specs.iter().enumerate() {
        if i < controllers {
            f.inject(i, s).await;
        } else {
            inject_instance(&f, i, s, &workers[i - controllers].instance).await;
        }
    }
    for (i, s) in specs.iter().enumerate() {
        f.wait_applied(i, s).await;
    }
    let api = f.api();
    for (k, w) in workers.iter().enumerate() {
        if w.instance.is_empty() {
            continue;
        }
        let id = f.id(controllers + k);
        wait_until(LONG, &format!("machine {id} shows its instance id"), || {
            let (api, id, want) = (api.clone(), id.clone(), w.instance.clone());
            async move {
                let r = api.get(&format!("/v2/machines/{id}")).await;
                (r.status == 200 && r.json["instance_id"] == json!(want)).then_some(())
            }
        })
        .await;
    }
    let infra = api.create_token("infrastructure", None, None).await.value;
    V {
        f,
        fake,
        infra,
        workers: (controllers..specs.len()).collect(),
        controllers,
    }
}

/// Makes node `i` report `spec` with this cloud instance id (empty: none).
pub async fn inject_instance(f: &Fleet, i: usize, spec: &Spec, instance: &str) {
    f.wait_measured(i).await;
    let mut report: FactsReport = spec.report();
    if !instance.is_empty() {
        report.facts.instance_id = Some(instance.to_string());
        report.facts.cloud = Some("aws".into());
    }
    f.c.nodes[i]
        .node
        .as_ref()
        .expect("node is up")
        .local
        .put(keys::FACTS, &serde_json::to_vec(&report).unwrap())
        .expect("write facts");
}

/// A new worker joins the running cluster with this size, zone and instance id.
pub async fn add_worker(v: &mut V, w: W) -> usize {
    let idx =
        v.f.c
            .add_node(crate::support::cluster::NodeOpts::default())
            .await;
    let fake = v.fake.clone();
    {
        let cfg = &mut v.f.c.nodes[idx].cfg;
        cfg.reserve = mach::hidden();
        cfg.fake_block_devices = Some(fake);
        // The same timings as the others: copy from node 0.
    }
    let (r, i, f, g) = {
        let c0 = &v.f.c.nodes[0].cfg;
        (
            c0.volume_repeat,
            c0.volume_idle_detach,
            c0.volume_force_detach,
            c0.capacity_grace,
        )
    };
    {
        let cfg = &mut v.f.c.nodes[idx].cfg;
        cfg.volume_repeat = r;
        cfg.volume_idle_detach = i;
        cfg.volume_force_detach = f;
        cfg.capacity_grace = g;
    }
    v.f.join_worker(idx, ReserveRequest::default()).await;
    inject_instance(&v.f, idx, &w.spec, &w.instance).await;
    v.f.wait_applied(idx, &w.spec).await;
    v.workers.push(idx);
    idx
}

// ───────────────────────────── declarations ─────────────────────────────

/// An app whose pod (no port, so `ready` on the fake runtime) is too big for a controller:
/// 0.5 cores, 512 MiB, image `fixture/<id>:1`, scale 1.
pub fn vapp(id: &str) -> AppJson {
    mach::svc(id, 0.5, 512).image(&format!("fixture/{id}:1"))
}

/// Volume declarations on an [`AppJson`].
pub trait Vol: Sized {
    /// `volumes[path] = {name, type, size, retain: true}`.
    fn vol(self, path: &str, name: &str, kind: &str, size: Option<u64>) -> Self;
    /// The same with an explicit `retain`.
    fn vol_retain(
        self,
        path: &str,
        name: &str,
        kind: &str,
        size: Option<u64>,
        retain: bool,
    ) -> Self;
}

impl Vol for AppJson {
    fn vol(self, path: &str, name: &str, kind: &str, size: Option<u64>) -> Self {
        self.vol_retain(path, name, kind, size, true)
    }
    fn vol_retain(
        mut self,
        path: &str,
        name: &str,
        kind: &str,
        size: Option<u64>,
        retain: bool,
    ) -> Self {
        self.0["volumes"][path] =
            json!({"name": name, "type": kind, "size": size, "retain": retain});
        self
    }
}

/// An app with one handler for `volume.*` (and nothing else).
pub fn handler_app(id: &str) -> Value {
    json!({"id": id, "handlers": [{"event": "volume.*",
        "pod_spec": {"image": format!("fixture/{id}:1"), "port": 8080, "cpu": 0.05,
                     "memory": 16 * 1024 * 1024}}]})
}

/// An app with one handler for `event`.
pub fn handler_app_for(id: &str, event: &str) -> Value {
    let mut a = handler_app(id);
    a["handlers"][0]["event"] = json!(event);
    a
}

// ───────────────────────────── reading ─────────────────────────────

/// `GET /v2/apps/{app}/volumes/{name}/status` items.
pub async fn status(api: &V2, app: &str, name: &str) -> Vec<Value> {
    api.get(&format!("/v2/apps/{app}/volumes/{name}/status"))
        .await
        .ok()["items"]
        .as_array()
        .cloned()
        .unwrap_or_default()
}

/// The status entry of `slot` (`None`: the shared entry).
pub async fn slot_status(api: &V2, app: &str, name: &str, slot: Option<u32>) -> Option<Value> {
    status(api, app, name)
        .await
        .into_iter()
        .find(|s| s["slot"] == json!(slot))
}

pub async fn wait_state(
    api: &V2,
    app: &str,
    name: &str,
    slot: Option<u32>,
    state: &str,
    secs: u64,
) -> Value {
    wait_until(
        Duration::from_secs(secs),
        &format!("{app}/{name} slot {slot:?} is {state}"),
        || {
            let api = api.clone();
            async move {
                slot_status(&api, app, name, slot)
                    .await
                    .filter(|s| s["state"] == json!(state))
            }
        },
    )
    .await
}

/// Running containers of `app`'s pods.
pub fn running(f: &Fleet, app: &str) -> Vec<FakeContainer> {
    f.c.world.running_of(&format!("{app}/"))
}

/// The running container of slot `slot` of `app`.
pub fn slot_container(f: &Fleet, app: &str, slot: u32) -> Option<FakeContainer> {
    f.c.world
        .running_of(&format!("{app}/main/{slot}"))
        .into_iter()
        .next()
}

pub async fn wait_slot_running(f: &Fleet, app: &str, slot: u32, secs: u64) -> FakeContainer {
    wait_until(
        Duration::from_secs(secs),
        &format!("{app} slot {slot} runs"),
        || {
            let c = slot_container(f, app, slot);
            async move { c }
        },
    )
    .await
}

/// Waits until `n` containers of `app` run.
pub async fn wait_running(f: &Fleet, app: &str, n: usize, secs: u64) {
    wait_until(
        Duration::from_secs(secs),
        &format!("{app} runs {n} containers"),
        || {
            let k = running(f, app).len();
            async move { (k == n).then_some(()) }
        },
    )
    .await;
}

/// Waits until `AppStatus.ready_pods` of `app` is `n`.
pub async fn wait_ready_pods(api: &V2, app: &str, n: u64, secs: u64) {
    wait_until(
        Duration::from_secs(secs),
        &format!("{app}: {n} ready pods"),
        || {
            let api = api.clone();
            async move {
                let r = api.app_status(app).await;
                (r.status == 200 && r.json["ready_pods"] == json!(n)).then_some(())
            }
        },
    )
    .await;
}

/// The host path a container mounts at `target`.
pub fn bind_of(c: &FakeContainer, target: &str) -> PathBuf {
    c.spec
        .binds
        .iter()
        .find(|b| b.target == target)
        .map(|b| PathBuf::from(&b.source))
        .unwrap_or_else(|| panic!("no bind at {target}: {:?}", c.spec.binds))
}

/// Writes `bytes` to `dir/name`.
pub fn put_file(dir: &Path, name: &str, bytes: &[u8]) {
    std::fs::create_dir_all(dir).expect("create dir");
    std::fs::write(dir.join(name), bytes).unwrap_or_else(|e| panic!("write {dir:?}/{name}: {e}"));
}

pub fn read_file(dir: &Path, name: &str) -> Option<Vec<u8>> {
    std::fs::read(dir.join(name)).ok()
}

/// Deterministic pseudo-random bytes (a stand-in for "a known file").
pub fn blob(seed: u64, len: usize) -> Vec<u8> {
    let mut x = seed.wrapping_mul(0x9E37_79B9_7F4A_7C15) | 1;
    (0..len)
        .map(|_| {
            x ^= x << 13;
            x ^= x >> 7;
            x ^= x << 17;
            (x >> 24) as u8
        })
        .collect()
}

/// `POST /v2/volumes/{id}:{verb}`.
pub async fn answer(api: &V2, volume_id: &str, verb: &str, body: Value) -> Resp {
    api.post(&format!("/v2/volumes/{volume_id}:{verb}"), body)
        .await
}

/// `volumes.ready(volume_id, external_id=...)`; the `applied` flag.
pub async fn ready(api: &V2, volume_id: &str, ext: &str) -> bool {
    answer(api, volume_id, "ready", json!({"external_id": ext}))
        .await
        .ok()["applied"]
        .as_bool()
        .expect("applied")
}

/// `volumes.<verb>(volume_id)` with an empty body; the `applied` flag.
pub async fn verb(api: &V2, volume_id: &str, verb: &str) -> bool {
    answer(api, volume_id, verb, json!({})).await.ok()["applied"]
        .as_bool()
        .expect("applied")
}

pub fn now_ms() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .expect("clock")
        .as_millis() as i64
}

pub fn eid(e: &Value) -> u64 {
    e["id"].as_u64().expect("event id")
}

pub fn ts(e: &Value) -> i64 {
    e["timestamp"].as_i64().expect("event timestamp")
}

/// `data` keys of an event, sorted.
pub fn keys_of(v: &Value) -> Vec<String> {
    v.as_object()
        .map(|o| o.keys().cloned().collect())
        .unwrap_or_default()
}

/// The documented `data` keys of each `volume.*` type (v2.md §12.2), sorted.
pub fn data_keys(ty: &str) -> Vec<String> {
    let common = ["volume_id", "app_id", "name", "slot", "type", "labels"];
    let extra: &[&str] = match ty {
        "volume.create" => &["size", "zone", "machine_id", "instance_id"],
        "volume.attach" => &["external_id", "zone", "machine_id", "instance_id"],
        "volume.detach" => &["external_id", "machine_id", "instance_id", "force"],
        "volume.resize" => &["external_id", "size"],
        "volume.delete" => &["external_id"],
        other => panic!("not a volume request: {other}"),
    };
    let mut k: Vec<String> = common.iter().chain(extra).map(|s| s.to_string()).collect();
    k.sort();
    k
}

/// `v-` + 16 lowercase hex digits (v2.md §11.5).
pub fn is_volume_id(s: &str) -> bool {
    s.strip_prefix("v-").is_some_and(|h| {
        h.len() == 16
            && h.bytes()
                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
    })
}

// ───────────────────────────── the events a test reads ─────────────────────────────

/// The `volume.*` events of the cluster, read by hand (the test plays the handler).
pub struct Log {
    api: V2,
    cursor: u64,
    pub events: Vec<Value>,
}

impl Log {
    pub fn new(api: V2) -> Log {
        Log {
            api,
            cursor: 0,
            events: Vec::new(),
        }
    }
    /// Reads what was committed since the last call.
    pub async fn refresh(&mut self) {
        let new = self.api.events_after(self.cursor, &["volume.*"]).await;
        if let Some(last) = new.last() {
            self.cursor = eid(last);
        }
        self.events.extend(new);
    }
    /// Events of `ty` for `app` read so far (call [`Log::refresh`] first).
    pub fn of(&self, ty: &str, app: &str) -> Vec<Value> {
        self.events
            .iter()
            .filter(|e| e["type"] == json!(ty) && e["data"]["app_id"] == json!(app))
            .cloned()
            .collect()
    }
    pub async fn count(&mut self, ty: &str, app: &str) -> usize {
        self.refresh().await;
        self.of(ty, app).len()
    }
    /// Waits for at least `n` events of `ty` for `app` and returns them all.
    pub async fn wait(&mut self, ty: &str, app: &str, n: usize, secs: u64) -> Vec<Value> {
        let start = Instant::now();
        loop {
            self.refresh().await;
            let got = self.of(ty, app);
            if got.len() >= n {
                return got;
            }
            if start.elapsed() > Duration::from_secs(secs) {
                panic!(
                    "waited {secs} s for {n} {ty} events of {app}; got {}: all volume events {:#?}",
                    got.len(),
                    self.events.iter().map(brief).collect::<Vec<_>>()
                );
            }
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
    }
    /// Asserts that no further event of `ty` for `app` arrives within `hold` (beyond `n`).
    pub async fn stays(&mut self, ty: &str, app: &str, n: usize, hold: Duration) {
        let start = Instant::now();
        loop {
            self.refresh().await;
            let got = self.of(ty, app).len();
            assert_eq!(got, n, "{ty} events of {app} after {:?}", start.elapsed());
            if start.elapsed() >= hold {
                return;
            }
            tokio::time::sleep(Duration::from_millis(200)).await;
        }
    }
}

/// `type app/name slot id` for messages.
pub fn brief(e: &Value) -> String {
    let d = &e["data"];
    format!(
        "#{} {} {}/{} slot {} vol {} ext {} force {}",
        e["id"],
        e["type"].as_str().unwrap_or("?"),
        d["app_id"].as_str().unwrap_or("?"),
        d["name"].as_str().unwrap_or("?"),
        d["slot"],
        d["volume_id"].as_str().unwrap_or("?"),
        d["external_id"],
        d["force"]
    )
}

// ───────────────────────────── the fake cloud ─────────────────────────────

/// One disk of the fake cloud.
#[derive(Clone, Debug, Default)]
pub struct Disk {
    pub ext: String,
    pub volume_id: String,
    pub zone: Option<String>,
    pub size: Option<String>,
    /// The instance it is attached to now.
    pub instance: Option<String>,
    pub deleted: bool,
    /// How often it was created (more than once: a duplicate create).
    pub creates: u32,
}

#[derive(Default)]
pub struct CloudState {
    pub disks: BTreeMap<String, Disk>,
    by_volume: BTreeMap<String, String>,
    /// Every event seen, by id.
    pub events: Vec<Value>,
    /// Breaches of the cloud's own rules.
    pub violations: Vec<String>,
    /// (verb, volume_id, applied) in the order answered.
    pub answers: Vec<(String, String, bool)>,
    /// (volume_id, instance) of every forced detach.
    pub forced: Vec<(String, String)>,
    /// Instances fenced by a forced detach.
    pub fenced: BTreeSet<String>,
    /// Attachments in order: (volume_id, instance) for every attach and create.
    pub attachments: Vec<(String, String)>,
    hold: BTreeSet<String>,
    mute: BTreeSet<String>,
    fail: BTreeMap<String, String>,
    handled: BTreeSet<u64>,
    next: u32,
}

/// The handler of the plan, played by the test against a fake cloud.
pub struct Cloud {
    pub st: Arc<Mutex<CloudState>>,
    stop: Arc<AtomicBool>,
    task: tokio::task::JoinHandle<()>,
}

fn op_of(ty: &str) -> &str {
    ty.strip_prefix("volume.").unwrap_or(ty)
}

impl Cloud {
    /// `admin` clients read the events, `infra` clients answer (each list is tried in order, so
    /// a stopped controller does not stop the handler).
    pub fn start(admin: Vec<V2>, infra: Vec<V2>) -> Cloud {
        let st: Arc<Mutex<CloudState>> = Arc::default();
        let stop = Arc::new(AtomicBool::new(false));
        let (s2, stop2) = (st.clone(), stop.clone());
        let task = tokio::spawn(async move {
            let mut cursor = 0u64;
            // Events held back (or whose answer no controller took): tried again each round.
            let mut backlog: Vec<Value> = Vec::new();
            while !stop2.load(Ordering::Relaxed) {
                // A request to a controller that is down panics inside the helper client: run
                // it in a task of its own and try the next controller.
                let mut got: Option<Vec<Value>> = None;
                for a in &admin {
                    let a = a.clone();
                    let c = cursor;
                    let r = tokio::spawn(async move {
                        let q = c.to_string();
                        let r = a
                            .call("GET", "/v2/events")
                            .queries(&[("cursor", &q), ("types", "volume.*"), ("limit", "1000")])
                            .send()
                            .await;
                        (r.status == 200).then(|| r.items())
                    })
                    .await;
                    if let Ok(Some(items)) = r {
                        got = Some(items);
                        break;
                    }
                }
                let items = got.unwrap_or_default();
                if let Some(last) = items.last() {
                    cursor = cursor.max(eid(last));
                }
                backlog.extend(items);
                for e in std::mem::take(&mut backlog) {
                    if handle(&s2, &infra, e.clone()).await {
                        backlog.push(e);
                    }
                }
                tokio::time::sleep(Duration::from_millis(100)).await;
            }
        });
        Cloud { st, stop, task }
    }

    /// Stops answering `op` (`detach`, `create`, ...) until [`Cloud::release`]: its events are
    /// kept and answered then.
    pub fn hold(&self, op: &str) {
        self.st.lock().unwrap().hold.insert(op.to_string());
    }
    pub fn release(&self, op: &str) {
        self.st.lock().unwrap().hold.remove(op);
    }
    /// Never answers `op` (events of it are recorded, nothing is done).
    pub fn mute(&self, op: &str) {
        self.st.lock().unwrap().mute.insert(op.to_string());
    }
    pub fn unmute(&self, op: &str) {
        self.st.lock().unwrap().mute.remove(op);
    }
    /// The next event of `op` is answered `failed(message)`.
    pub fn fail_next(&self, op: &str, message: &str) {
        self.st
            .lock()
            .unwrap()
            .fail
            .insert(op.to_string(), message.to_string());
    }

    pub fn events(&self, ty: &str, app: &str) -> Vec<Value> {
        self.st
            .lock()
            .unwrap()
            .events
            .iter()
            .filter(|e| e["type"] == json!(ty) && e["data"]["app_id"] == json!(app))
            .cloned()
            .collect()
    }
    pub fn all_events(&self) -> Vec<Value> {
        self.st.lock().unwrap().events.clone()
    }
    pub fn disks(&self) -> Vec<Disk> {
        self.st.lock().unwrap().disks.values().cloned().collect()
    }
    pub fn disk_of(&self, volume_id: &str) -> Option<Disk> {
        let s = self.st.lock().unwrap();
        s.by_volume
            .get(volume_id)
            .and_then(|e| s.disks.get(e))
            .cloned()
    }
    pub fn violations(&self) -> Vec<String> {
        self.st.lock().unwrap().violations.clone()
    }
    pub fn answers(&self) -> Vec<(String, String, bool)> {
        self.st.lock().unwrap().answers.clone()
    }
    pub fn forced(&self) -> Vec<(String, String)> {
        self.st.lock().unwrap().forced.clone()
    }
    pub fn fenced(&self) -> BTreeSet<String> {
        self.st.lock().unwrap().fenced.clone()
    }
    pub fn attachments(&self) -> Vec<(String, String)> {
        self.st.lock().unwrap().attachments.clone()
    }

    /// Waits for `n` events of `ty` for `app` seen by the cloud.
    pub async fn wait(&self, ty: &str, app: &str, n: usize, secs: u64) -> Vec<Value> {
        wait_until(
            Duration::from_secs(secs),
            &format!("the cloud sees {n} {ty} of {app}"),
            || {
                let got = self.events(ty, app);
                async move { (got.len() >= n).then_some(got) }
            },
        )
        .await
    }
    /// Waits until `f` holds for the disk of `volume_id`.
    pub async fn wait_disk(
        &self,
        volume_id: &str,
        what: &str,
        secs: u64,
        f: impl Fn(&Disk) -> bool,
    ) -> Disk {
        wait_until(Duration::from_secs(secs), what, || {
            let d = self.disk_of(volume_id).filter(|d| f(d));
            async move { d }
        })
        .await
    }

    pub async fn stop(self) -> CloudState {
        self.stop.store(true, Ordering::Relaxed);
        let _ = self.task.await;
        std::mem::take(&mut *self.st.lock().unwrap())
    }
}

/// Answers through the first controller that takes the call.
async fn post_answer(infra: &[V2], volume_id: &str, verb: &str, body: Value) -> Option<bool> {
    for c in infra {
        let (c, path, b) = (
            c.clone(),
            format!("/v2/volumes/{volume_id}:{verb}"),
            body.clone(),
        );
        let r = tokio::spawn(async move { c.post(&path, b).await }).await;
        if let Ok(r) = r {
            if r.status == 200 {
                return r.json["applied"].as_bool();
            }
            if r.status == 404 {
                return Some(false);
            }
        }
    }
    None
}

/// Handles one event; `true` keeps it for the next round (held, or nobody took the answer).
async fn handle(st: &Arc<Mutex<CloudState>>, infra: &[V2], e: Value) -> bool {
    let id = eid(&e);
    let ty = e["type"].as_str().unwrap_or("").to_string();
    let op = op_of(&ty).to_string();
    let d = e["data"].clone();
    let vid = d["volume_id"].as_str().unwrap_or("").to_string();
    // Decide under the lock; answer outside it.
    let (verb, body): (&str, Value) = {
        let mut s = st.lock().unwrap();
        if s.handled.contains(&id) {
            return false;
        }
        if s.hold.contains(&op) {
            return true; // kept for later
        }
        s.handled.insert(id);
        s.events.push(e.clone());
        if s.mute.contains(&op) {
            return false;
        }
        if let Some(msg) = s.fail.remove(&op) {
            ("failed", json!({ "message": msg }))
        } else {
            match ty.as_str() {
                "volume.create" => {
                    let shared = d["type"] == json!("shared");
                    let ext = match s.by_volume.get(&vid).cloned() {
                        Some(x) => x,
                        None => {
                            s.next += 1;
                            let x = if shared {
                                format!("fs-{:04}", s.next)
                            } else {
                                format!("vol-{:04}", s.next)
                            };
                            s.by_volume.insert(vid.clone(), x.clone());
                            x
                        }
                    };
                    if shared {
                        let nfs = format!(
                            "{ext}.efs.example.com:/{}/{}",
                            d["app_id"].as_str().unwrap_or(""),
                            d["name"].as_str().unwrap_or("")
                        );
                        s.disks.entry(ext.clone()).or_insert_with(|| Disk {
                            ext: ext.clone(),
                            volume_id: vid.clone(),
                            ..Default::default()
                        });
                        ("ready", json!({"external_id": ext, "nfs": nfs}))
                    } else {
                        let inst = d["instance_id"].as_str().map(str::to_string);
                        if inst.is_none() {
                            s.violations
                                .push(format!("#{id} create without an instance id: {d}"));
                        }
                        let zone = d["zone"].as_str().map(str::to_string);
                        let disk = s.disks.entry(ext.clone()).or_insert_with(|| Disk {
                            ext: ext.clone(),
                            volume_id: vid.clone(),
                            zone: zone.clone(),
                            size: d["size"].as_str().map(str::to_string),
                            ..Default::default()
                        });
                        disk.creates += 1;
                        if disk.creates > 1 && disk.instance.is_none() && disk.deleted {
                            disk.deleted = false;
                        }
                        let prior = disk.instance.clone();
                        disk.instance = inst.clone();
                        if let (Some(p), Some(i)) = (&prior, &inst) {
                            if p != i {
                                s.violations.push(format!(
                                    "#{id} create of {vid} attaches to {i} while attached to {p}"
                                ));
                            }
                        }
                        if let Some(i) = inst {
                            s.attachments.push((vid.clone(), i));
                        }
                        ("ready", json!({ "external_id": ext }))
                    }
                }
                "volume.attach" => {
                    let ext = d["external_id"].as_str().unwrap_or("").to_string();
                    let inst = d["instance_id"].as_str().map(str::to_string);
                    let zone = d["zone"].as_str().map(str::to_string);
                    let mut bad = Vec::new();
                    match s.disks.get_mut(&ext) {
                        None => bad.push(format!("#{id} attach of unknown disk {ext}")),
                        Some(disk) => {
                            if disk.deleted {
                                bad.push(format!("#{id} attach of deleted disk {ext}"));
                            }
                            if let (Some(p), Some(i)) = (&disk.instance, &inst) {
                                if p != i {
                                    bad.push(format!(
                                        "#{id} attach of {ext} to {i} while attached to {p}"
                                    ));
                                }
                            }
                            if disk.zone.is_some() && zone.is_some() && disk.zone != zone {
                                bad.push(format!(
                                    "#{id} attach of {ext} (zone {:?}) to a machine in zone {zone:?}",
                                    disk.zone
                                ));
                            }
                            if inst.is_none() {
                                bad.push(format!("#{id} attach without an instance id"));
                            }
                            disk.instance = inst.clone();
                        }
                    }
                    s.violations.extend(bad);
                    if let Some(i) = inst {
                        s.attachments.push((vid.clone(), i));
                    }
                    ("ready", json!({ "external_id": ext }))
                }
                "volume.detach" => {
                    let ext = d["external_id"].as_str().unwrap_or("").to_string();
                    let force = d["force"] == json!(true);
                    let inst = d["instance_id"].as_str().unwrap_or("").to_string();
                    if let Some(disk) = s.disks.get_mut(&ext) {
                        disk.instance = None;
                    }
                    if force {
                        s.forced.push((vid.clone(), inst.clone()));
                        s.fenced.insert(inst);
                    }
                    ("detached", json!({}))
                }
                "volume.resize" => {
                    let ext = d["external_id"].as_str().unwrap_or("").to_string();
                    if let Some(disk) = s.disks.get_mut(&ext) {
                        disk.size = d["size"].as_str().map(str::to_string);
                    }
                    ("resized", json!({}))
                }
                "volume.delete" => {
                    let ext = d["external_id"].as_str().unwrap_or("").to_string();
                    let attached = s.disks.get(&ext).is_some_and(|d| d.instance.is_some());
                    if attached {
                        s.violations
                            .push(format!("#{id} delete of {ext} while attached"));
                    }
                    if let Some(disk) = s.disks.get_mut(&ext) {
                        disk.deleted = true;
                    }
                    ("deleted", json!({}))
                }
                _ => return false,
            }
        }
    };
    let applied = post_answer(infra, &vid, verb, body).await;
    let mut s = st.lock().unwrap();
    match applied {
        Some(a) => {
            s.answers.push((verb.to_string(), vid, a));
            false
        }
        None => {
            // No controller took the answer: try the event again next round.
            s.handled.remove(&id);
            s.events.retain(|x| eid(x) != id);
            true
        }
    }
}

// ───────────────────────────── sampling ─────────────────────────────

/// What a [`Sampler`] checks besides the always-on rules.
#[derive(Clone, Default)]
pub struct SampleOpts {
    /// Apps whose `main` pods may run twice at once (a surge): their slots are not counted.
    pub surge_ok: BTreeSet<String>,
    /// Nodes whose mount markers are not checked (a partitioned machine).
    pub ignore_mounts_on: BTreeSet<usize>,
    /// `(app, min)`: fewer running containers of `app` than `min` is a violation.
    pub min_running: Vec<(String, usize)>,
    /// Containers whose id is listed are not checked (a stale container behind a partition).
    pub ignore_containers: BTreeSet<String>,
}

pub struct Sampler {
    stop: Arc<AtomicBool>,
    task: tokio::task::JoinHandle<(Vec<String>, u64)>,
}

impl Sampler {
    pub fn start(
        world: Arc<crate::support::fakes::FakeWorld>,
        mounts: Vec<(usize, PathBuf)>,
        opts: SampleOpts,
    ) -> Sampler {
        let stop = Arc::new(AtomicBool::new(false));
        let flag = stop.clone();
        let task = tokio::spawn(async move {
            let mut violations: BTreeSet<String> = BTreeSet::new();
            let mut samples = 0u64;
            while !flag.load(Ordering::Relaxed) {
                let run: Vec<FakeContainer> = world
                    .running()
                    .into_iter()
                    .filter(|c| !opts.ignore_containers.contains(&c.id))
                    .collect();
                // 1. two running containers of one slot.
                let mut by_alloc: BTreeMap<String, Vec<String>> = BTreeMap::new();
                // 2. two running containers on one bind source.
                let mut by_bind: BTreeMap<String, Vec<String>> = BTreeMap::new();
                for c in &run {
                    let alloc = c.alloc().unwrap_or_default();
                    let app = alloc.split('/').next().unwrap_or("").to_string();
                    if !opts.surge_ok.contains(&app) {
                        by_alloc
                            .entry(alloc.clone())
                            .or_default()
                            .push(format!("{} on node {}", c.id, c.machine));
                    }
                    for b in &c.spec.binds {
                        // Only volume directories matter (the bind is the whole point).
                        if !opts.surge_ok.contains(&app) && b.source.contains("/volumes/") {
                            by_bind
                                .entry(b.source.clone())
                                .or_default()
                                .push(format!("{} ({alloc}) on node {}", c.id, c.machine));
                        }
                    }
                }
                for (alloc, v) in by_alloc {
                    if v.len() > 1 && !alloc.is_empty() {
                        violations.insert(format!(
                            "slot {alloc} has {} running containers: {v:?}",
                            v.len()
                        ));
                    }
                }
                for (src, v) in by_bind {
                    if v.len() > 1 {
                        violations.insert(format!(
                            "{src} is mounted by {} running containers: {v:?}",
                            v.len()
                        ));
                    }
                }
                // 3. one disk mounted by two nodes.
                let mut by_vol: BTreeMap<String, Vec<usize>> = BTreeMap::new();
                for (node, dir) in &mounts {
                    if opts.ignore_mounts_on.contains(node) {
                        continue;
                    }
                    if let Ok(rd) = std::fs::read_dir(dir) {
                        for e in rd.flatten() {
                            let n = e.file_name().to_string_lossy().into_owned();
                            if let Some(v) = n.strip_suffix(".mounted") {
                                by_vol.entry(v.to_string()).or_default().push(*node);
                            }
                        }
                    }
                }
                for (v, nodes) in by_vol {
                    if nodes.len() > 1 {
                        violations.insert(format!("disk {v} is mounted by nodes {nodes:?}"));
                    }
                }
                // 4. a rollout leaves at most one slot down.
                for (app, min) in &opts.min_running {
                    let n = run
                        .iter()
                        .filter(|c| c.alloc().is_some_and(|a| a.starts_with(&format!("{app}/"))))
                        .count();
                    if n < *min {
                        violations.insert(format!(
                            "{app}: only {n} containers run, at least {min} must"
                        ));
                    }
                }
                samples += 1;
                tokio::time::sleep(Duration::from_millis(40)).await;
            }
            (violations.into_iter().collect(), samples)
        });
        Sampler { stop, task }
    }

    /// Stops sampling: (violations seen, samples taken).
    pub async fn finish(self) -> (Vec<String>, u64) {
        self.stop.store(true, Ordering::Relaxed);
        self.task.await.expect("sampler task")
    }
}

// ───────────────────────────── runtime call order ─────────────────────────────

/// How many times the runtime was asked to start a container of `alloc`.
pub fn starts_of(world: &crate::support::fakes::FakeWorld, alloc: &str) -> usize {
    use crate::support::fakes::Op;
    world
        .calls()
        .iter()
        .filter(|c| c.op == Op::Start && c.alloc.as_deref() == Some(alloc))
        .count()
}

/// Checks the recorded runtime calls of `app`'s slots: a container of a slot is started only
/// while no other container of the same slot is started and not yet stopped or removed.
/// Returns the breaches (stop-then-start: "the old pod is stopped before the replacement is
/// created").
pub fn start_before_stop(world: &crate::support::fakes::FakeWorld, app: &str) -> Vec<String> {
    use crate::support::fakes::Op;
    let prefix = format!("{app}/main/");
    let mut live: BTreeMap<String, BTreeSet<String>> = BTreeMap::new();
    let mut out = Vec::new();
    for c in world.calls() {
        let (Some(alloc), Some(name)) = (c.alloc.clone(), c.container.clone()) else {
            continue;
        };
        if !alloc.starts_with(&prefix) {
            continue;
        }
        let set = live.entry(alloc.clone()).or_default();
        match c.op {
            Op::Create | Op::Start => {
                if !set.contains(&name) && !set.is_empty() {
                    out.push(format!(
                        "{alloc}: {name} {:?} while {:?} is not stopped",
                        c.op, set
                    ));
                }
                set.insert(name);
            }
            Op::Stop | Op::Remove => {
                set.remove(&name);
            }
            _ => {}
        }
    }
    out
}

/// Whole GiB as bytes.
pub fn gib(n: u64) -> u64 {
    n * GIB
}

/// Sleeps `ms`.
pub async fn nap(ms: u64) {
    tokio::time::sleep(Duration::from_millis(ms)).await;
}

/// `SHORT` for waits that should be quick.
pub const QUICK: Duration = SHORT;
