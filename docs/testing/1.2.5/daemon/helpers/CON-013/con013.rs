//! CON-013, "Only the current generation starts at its digest": the record's simulated cluster.
//! `run.sh` copies this file into `daemon/tests` of a scratch copy of the tree and runs it once;
//! it is not a repository test. What it expects is in `EXPECTED.md` beside it, and `analyze.py`
//! judges what it records.
//!
//! 3 voters and 3 members: six real `Node`s in this process (the repository's harness,
//! `daemon/tests/support`: real Raft, SWIM, SQLite, admin API, scheduler and reconcilers; Docker,
//! host network and Caddy are fakes). A wrapper around each machine's fake runtime fails the first
//! two start attempts of every allocation and moves the tag before each failure.
//!
//! Environment: `OUT` (directory), `SEEDS` ("1-50"), `ROLLBACK_SEEDS` ("101-110" or empty).

#![allow(clippy::all)]

mod support;

use async_trait::async_trait;
use nabedra_container_apps::cluster::{InitOptions, init};
use nabedra_container_apps::types::*;
use nabedra_container_apps::{ContainerRuntime, Error, Node, Result};
use serde_json::{Value, json};
use std::collections::{BTreeMap, HashMap, HashSet};
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use support::v3::{invite_v3, wait_serving_v3};
use support::{Admin, Cluster, FakeRuntime, FakeWorld, LONG, NodeOpts, Rng, digest_of, wait_until};

const REPLICAS: usize = 6;
const PARALLEL: usize = 5;
const SEED_BASE: u64 = 13000;
const WAIT: Duration = Duration::from_secs(120);

fn now() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_secs_f64()
}

fn mname(machine: usize) -> String {
    format!("m{}", machine + 1)
}

struct Lines(Mutex<std::fs::File>);

impl Lines {
    fn create(path: &Path) -> Lines {
        Lines(Mutex::new(std::fs::File::create(path).unwrap()))
    }
    fn write(&self, row: Value) {
        let mut f = self.0.lock().unwrap();
        writeln!(f, "{row}").unwrap();
    }
}

type Key = (String, u64, u64);

#[derive(Default)]
struct Faults {
    failures: HashMap<(usize, String, u64, u64), u32>,
    pull_failed: HashSet<(usize, String)>,
    /// Container id -> its allocation and the digest pinned for its image.
    containers: HashMap<String, (Key, Option<String>)>,
    moves: HashMap<String, u32>,
    /// (when, "pull" or "create" or "start", app, generation) of every injected failure.
    injected: Vec<(f64, &'static str, String, u64)>,
}

struct Shared {
    world: Arc<FakeWorld>,
    attempts: Lines,
    driver: Lines,
    /// `repository:tag` -> the digest the tag holds before the first move (what a deploy pins).
    pins: Mutex<HashMap<String, String>>,
    /// Pinned digest -> `repository:tag`.
    owned: Mutex<HashMap<String, String>>,
    faults: Mutex<Faults>,
    dbs: Mutex<Vec<PathBuf>>,
}

impl Shared {
    /// The pinned digest of the image a runtime call names, by digest or by tag.
    fn ident(&self, image: &str) -> Option<String> {
        match image.split_once('@') {
            Some((_, d)) => self
                .owned
                .lock()
                .unwrap()
                .contains_key(d)
                .then(|| d.to_string()),
            None => self.pins.lock().unwrap().get(image).cloned(),
        }
    }

    /// Points the tag of the image with pinned digest `digest` at a digest nobody pinned.
    fn move_tag(&self, digest: &str) -> Value {
        let reference = self.owned.lock().unwrap()[digest].clone();
        let n = {
            let mut f = self.faults.lock().unwrap();
            let n = f.moves.entry(reference.clone()).or_insert(0);
            *n += 1;
            *n
        };
        let from = if n == 1 {
            digest.to_string()
        } else {
            digest_of(&format!("{reference} move {}", n - 1))
        };
        let to = digest_of(&format!("{reference} move {n}"));
        self.world.set_tag(&reference, &to);
        let (repo, tag) = reference.rsplit_once(':').unwrap();
        json!({"repo": repo, "tag": tag, "n": n, "from": from, "to": to})
    }

    /// The active allocations with `digest` in the view the machine holds in its `local.db`.
    fn active_of_digest(&self, machine: usize, digest: &str) -> Vec<Key> {
        let path = self.dbs.lock().unwrap()[machine].clone();
        let conn = support::db::open(&path).unwrap();
        let body: String = conn
            .query_row("SELECT json(body) FROM view WHERE id = 1", [], |r| r.get(0))
            .unwrap();
        let view: Value = serde_json::from_str(&body).unwrap();
        view["allocations"]
            .as_array()
            .into_iter()
            .flatten()
            .filter(|a| a["record"]["digest"] == digest && a["record"]["state"] == "active")
            .map(|a| {
                (
                    a["record"]["instance"].as_str().unwrap().to_string(),
                    a["record"]["generation"].as_u64().unwrap(),
                    a["record"]["allocated_at"].as_u64().unwrap(),
                )
            })
            .collect()
    }

    /// The seeded time the runtime takes to answer a failed attempt: 0 to 1.5 s.
    async fn slow_failure(&self, machine: usize, text: &str) {
        let mut h = 0xcbf2_9ce4_8422_2325u64;
        for b in format!("{machine} {text}").bytes() {
            h = (h ^ b as u64).wrapping_mul(0x100_0000_01b3);
        }
        tokio::time::sleep(Duration::from_millis(Rng::new(h).below(1500))).await;
    }
}

/// One machine's fake runtime with the record's faults in front of it.
struct Gate {
    inner: Arc<FakeRuntime>,
    machine: usize,
    sh: Arc<Shared>,
}

#[async_trait]
impl ContainerRuntime for Gate {
    async fn image_present(&self, image: &ImageRef) -> Result<bool> {
        self.inner.image_present(image).await
    }
    async fn resolve_image(
        &self,
        image: &ImageRef,
        auth: Option<&RegistryAuth>,
    ) -> Result<ImageDigest> {
        self.inner.resolve_image(image, auth).await
    }
    async fn inspect_image(
        &self,
        image: &ImageRef,
        auth: Option<&RegistryAuth>,
    ) -> Result<ResolvedImage> {
        self.inner.inspect_image(image, auth).await
    }

    async fn pull(&self, image: &ImageRef, auth: Option<&RegistryAuth>) -> Result<ImageDigest> {
        let t = now();
        let (named, by) = match image.0.split_once('@') {
            Some((named, d)) => (named.to_string(), d.to_string()),
            None => (image.0.clone(), String::new()),
        };
        let repo = nabedra_container_apps::docker::repository(&named);
        let mut row =
            json!({"t": t, "m": mname(self.machine), "op": "pull", "image": repo, "digest": by});
        if let Some(digest) = self.sh.ident(&image.0) {
            let first = self
                .sh
                .faults
                .lock()
                .unwrap()
                .pull_failed
                .insert((self.machine, digest.clone()));
            if first {
                let keys = self.sh.active_of_digest(self.machine, &digest);
                {
                    let mut f = self.sh.faults.lock().unwrap();
                    for k in &keys {
                        *f.failures
                            .entry((self.machine, k.0.clone(), k.1, k.2))
                            .or_insert(0) += 1;
                        let app = k.0.split('/').next().unwrap().to_string();
                        f.injected.push((t, "pull", app, k.1));
                    }
                }
                row["injected"] = json!("pull");
                row["waiting"] = json!(keys);
                row["move"] = self.sh.move_tag(&digest);
                self.sh.slow_failure(self.machine, &image.0).await;
                row["answered"] = json!(now());
                self.sh.attempts.write(row);
                return Err(Error::unavailable("c013 injected failure at pull"));
            }
        }
        self.sh.attempts.write(row);
        self.inner.pull(image, auth).await
    }

    async fn create(&self, spec: &ContainerSpec) -> Result<ContainerId> {
        let t = now();
        let label = |k: &str| spec.labels.get(k).cloned();
        let Some(alloc) = label(labels::ALLOC) else {
            return self.inner.create(spec).await;
        };
        let generation: u64 = label(labels::GENERATION).unwrap().parse().unwrap();
        let at: u64 = label(labels::ALLOCATED_AT).unwrap().parse().unwrap();
        let by = spec.image.0.split_once('@').map(|(_, d)| d.to_string());
        let pinned = self.sh.ident(&spec.image.0);
        let mut row = json!({"t": t, "m": mname(self.machine), "op": "create", "alloc": alloc,
            "gen": generation, "at": at, "image": spec.image.0, "digest": by.unwrap_or_default(),
            "name": spec.name});
        if let Some(digest) = &pinned {
            let fail = {
                let mut f = self.sh.faults.lock().unwrap();
                let n = f
                    .failures
                    .entry((self.machine, alloc.clone(), generation, at))
                    .or_insert(0);
                let fail = *n == 0;
                if fail {
                    *n = 1;
                    let app = alloc.split('/').next().unwrap().to_string();
                    f.injected.push((t, "create", app, generation));
                }
                fail
            };
            if fail {
                row["injected"] = json!("create");
                row["move"] = self.sh.move_tag(digest);
                self.sh
                    .slow_failure(self.machine, &format!("{alloc} {generation} {at} create"))
                    .await;
                row["answered"] = json!(now());
                self.sh.attempts.write(row);
                return Err(Error::unavailable("c013 injected failure at create"));
            }
        }
        let made = self.inner.create(spec).await;
        match &made {
            Ok(id) => {
                let container = self
                    .sh
                    .world
                    .containers()
                    .into_iter()
                    .find(|c| c.id == id.0)
                    .unwrap();
                row["status"] = json!(201);
                row["cid"] = json!(id.0);
                row["image_id"] = json!(container.digest.map(|d| d.0));
                row["config_image"] = json!(container.spec.image.0);
                row["label_gen"] = json!(container.spec.labels.get(labels::GENERATION));
                self.sh
                    .faults
                    .lock()
                    .unwrap()
                    .containers
                    .insert(id.0.clone(), ((alloc.clone(), generation, at), pinned));
            }
            Err(e) => {
                row["status"] = json!(500);
                row["error"] = json!(e.message);
            }
        }
        row["answered"] = json!(now());
        self.sh.attempts.write(row);
        made
    }

    async fn start(&self, id: &ContainerId) -> Result<()> {
        let t = now();
        let known = self.sh.faults.lock().unwrap().containers.get(&id.0).cloned();
        let Some(((alloc, generation, at), pinned)) = known else {
            return self.inner.start(id).await;
        };
        let mut row = json!({"t": t, "m": mname(self.machine), "op": "start", "alloc": alloc,
            "gen": generation, "at": at, "cid": id.0, "digest": pinned});
        if let Some(digest) = &pinned {
            let fail = {
                let mut f = self.sh.faults.lock().unwrap();
                let n = f
                    .failures
                    .entry((self.machine, alloc.clone(), generation, at))
                    .or_insert(0);
                let fail = *n < 2;
                if fail {
                    *n += 1;
                    let app = alloc.split('/').next().unwrap().to_string();
                    f.injected.push((t, "start", app, generation));
                }
                fail
            };
            if fail {
                row["injected"] = json!("start");
                row["move"] = self.sh.move_tag(digest);
                self.sh
                    .slow_failure(self.machine, &format!("{alloc} {generation} {at} start"))
                    .await;
                row["answered"] = json!(now());
                self.sh.attempts.write(row);
                return Err(Error::unavailable("c013 injected failure at start"));
            }
        }
        let started = self.inner.start(id).await;
        row["status"] = json!(if started.is_ok() { 204 } else { 500 });
        row["answered"] = json!(now());
        self.sh.attempts.write(row);
        started
    }

    async fn container_started(&self, container: &ContainerStatus) -> Result<bool> {
        self.inner.container_started(container).await
    }
    async fn last_start_identity(&self, id: &ContainerId) -> Result<Option<i64>> {
        self.inner.last_start_identity(id).await
    }
    async fn stop(&self, id: &ContainerId, grace: Duration) -> Result<()> {
        self.inner.stop(id, grace).await
    }
    async fn remove(&self, id: &ContainerId) -> Result<()> {
        self.inner.remove(id).await
    }
    async fn list(&self) -> Result<Vec<ContainerStatus>> {
        self.inner.list().await
    }
    async fn exec(&self, id: &ContainerId, cmd: &[String]) -> Result<ExecOutput> {
        self.inner.exec(id, cmd).await
    }
    async fn probe(&self, id: &ContainerId, ip: std::net::Ipv4Addr, check: &HealthCheck) -> bool {
        self.inner.probe(id, ip, check).await
    }
    async fn scrape_metrics(
        &self,
        id: &ContainerId,
        ip: std::net::Ipv4Addr,
        port: u16,
    ) -> Option<String> {
        self.inner.scrape_metrics(id, ip, port).await
    }
    async fn logs(&self, id: &ContainerId, query: &LogQuery) -> Result<LogLines> {
        self.inner.logs(id, query).await
    }
    async fn stats(&self, id: &ContainerId) -> Result<Usage> {
        self.inner.stats(id).await
    }
}

/// Starts node `idx` (again) with the faults in front of its runtime.
async fn boot(c: &mut Cluster, idx: usize, sh: &Arc<Shared>) {
    c.kill(idx).await;
    let n = &mut c.nodes[idx];
    let runtime = Arc::new(Gate {
        inner: n.rt.clone(),
        machine: idx,
        sh: sh.clone(),
    });
    let node = Node::start(n.cfg.clone(), runtime, n.net.clone(), n.proxy.clone())
        .await
        .unwrap_or_else(|e| panic!("Node::start {idx}: {e}"));
    n.node = Some(node);
}

fn leader(c: &Cluster) -> Option<usize> {
    c.nodes.iter().find_map(|n| {
        let raft = n.node.as_ref()?.cluster.as_ref()?.raft.as_ref()?;
        raft.leader()?.is_self.then_some(n.idx)
    })
}

/// The record's views: every change of the view in one machine's `local.db`.
fn watch_view(path: PathBuf, out: PathBuf, stop: Arc<AtomicBool>) {
    let lines = Lines::create(&out);
    let conn = support::db::open(&path).unwrap();
    let mut held: BTreeMap<String, Value> = BTreeMap::new();
    let (mut version, mut last, mut polls, mut gap, mut errors) = (-1i64, 0.0f64, 0u64, 0.0f64, 0);
    let mut first_error: Option<String> = None;
    while !stop.load(Ordering::Relaxed) {
        let seen = now();
        let data_version: std::result::Result<i64, _> =
            conn.query_row("PRAGMA data_version", [], |r| r.get(0));
        let Ok(data_version) = data_version else {
            errors += 1;
            std::thread::sleep(Duration::from_millis(20));
            continue;
        };
        polls += 1;
        if last > 0.0 {
            gap = f64::max(gap, seen - last);
        }
        if data_version != version {
            let body: std::result::Result<String, _> =
                conn.query_row("SELECT json(body) FROM view WHERE id = 1", [], |r| r.get(0));
            let read_at = now();
            match body {
                Ok(body) => {
                    version = data_version;
                    let view: Value = serde_json::from_str(&body).unwrap();
                    let mut set_now = BTreeMap::new();
                    for a in view["allocations"].as_array().into_iter().flatten() {
                        let r = &a["record"];
                        set_now.insert(
                            format!(
                                "{}|{}|{}",
                                r["instance"].as_str().unwrap(),
                                r["generation"],
                                r["allocated_at"]
                            ),
                            json!([r["state"], r["digest"]]),
                        );
                    }
                    if set_now != held {
                        let set: BTreeMap<String, Value> = set_now
                            .iter()
                            .filter(|(k, v)| held.get(*k) != Some(*v))
                            .map(|(k, v)| (k.clone(), v.clone()))
                            .collect();
                        let del: Vec<String> = held
                            .keys()
                            .filter(|k| !set_now.contains_key(*k))
                            .cloned()
                            .collect();
                        lines.write(json!({"lo": last, "hi": read_at, "c": view["cursor"],
                            "set": set, "del": del}));
                        held = set_now;
                    }
                }
                Err(e) => {
                    // Nothing was seen: the next change is bounded by the last poll that did read.
                    errors += 1;
                    first_error.get_or_insert_with(|| format!("{e}, after {polls} polls"));
                    std::thread::sleep(Duration::from_millis(3));
                    continue;
                }
            }
        }
        last = seen;
        std::thread::sleep(Duration::from_millis(3));
    }
    lines.write(json!({"end": last, "polls": polls, "max_gap": gap, "errors": errors,
        "first_error": first_error}));
}

/// `docker inspect` of every pod container, over and over.
fn sample(world: Arc<FakeWorld>, out: PathBuf, stop: Arc<AtomicBool>) {
    let mut seen: Vec<BTreeMap<String, Value>> = vec![BTreeMap::new(); 6];
    let (mut sweeps, mut rows, mut longest, mut last) = (0u64, [0u64; 6], 0.0f64, 0.0f64);
    while !stop.load(Ordering::Relaxed) {
        let began = now();
        if last > 0.0 {
            longest = f64::max(longest, began - last);
        }
        last = began;
        sweeps += 1;
        for c in world.live_containers() {
            let Some(alloc) = c.alloc() else { continue };
            rows[c.machine] += 1;
            let state = if c.running() { "running" } else { "not running" };
            let entry = seen[c.machine].entry(c.id.clone()).or_insert_with(|| {
                json!({"cid": c.id, "image_id": c.digest.as_ref().map(|d| d.0.clone()),
                    "config_image": c.spec.image.0, "alloc": alloc,
                    "gen": c.spec.labels.get(labels::GENERATION),
                    "at": c.spec.labels.get(labels::ALLOCATED_AT),
                    "first": began, "last": began, "n": 0, "states": []})
            });
            entry["last"] = json!(began);
            entry["n"] = json!(entry["n"].as_u64().unwrap() + 1);
            let states = entry["states"].as_array_mut().unwrap();
            if !states.iter().any(|s| s == state) {
                states.push(json!(state));
            }
        }
        std::thread::sleep(Duration::from_millis(100));
    }
    let all: Vec<Value> = seen
        .into_iter()
        .enumerate()
        .map(|(m, containers)| {
            json!({"machine": mname(m), "sweeps": sweeps, "rows": rows[m],
                "longest_interval": longest,
                "containers": containers.into_values().collect::<Vec<_>>()})
        })
        .collect();
    std::fs::write(out, serde_json::to_vec(&all).unwrap()).unwrap();
}

async fn read(admin: &Admin, path: &str) -> std::result::Result<Value, String> {
    let began = Instant::now();
    loop {
        match admin.get(path).await {
            Ok(v) => return Ok(v),
            Err(e) if began.elapsed() < Duration::from_secs(30) => {
                let _ = e;
                tokio::time::sleep(Duration::from_millis(200)).await;
            }
            Err(e) => return Err(format!("GET {path}: {e}")),
        }
    }
}

async fn pods(admin: &Admin, app: &str) -> std::result::Result<Vec<Value>, String> {
    Ok(support::items(read(admin, &format!("/v3/apps/{app}/pods")).await?).0)
}

fn ready_at(pods: &[Value], generation: u64) -> usize {
    pods.iter()
        .filter(|p| p["ready"] == true && p["generation"] == generation)
        .count()
}

struct Seed {
    sh: Arc<Shared>,
    admins: Vec<Admin>,
    seed: u64,
    app: String,
    repo: String,
    revision_of_a: u64,
}

impl Seed {
    /// Deploys `tag` (`"r"`: rolls back to the revision of `a`) through controller `ctl`.
    async fn deploy(&mut self, tag: &'static str, ctl: usize) -> std::result::Result<(), String> {
        let sent = now();
        let admin = &self.admins[ctl];
        let answer = if tag == "r" {
            admin
                .post(
                    &format!("/v3/apps/{}:rollback", self.app),
                    json!({"revision": self.revision_of_a}),
                )
                .await
        } else {
            let spec = json!({"id": self.app, "image": format!("{}:{tag}", self.repo),
                "command": ["sleep", "infinity"], "port": null, "scale": REPLICAS,
                "reserved_cpu": 0.01, "reserved_memory": 16 * 1024 * 1024, "stop_timeout": 2000});
            admin
                .post("/v3/deploy", json!({"resources": [{"kind": "app", "spec": spec}]}))
                .await
        }
        .map_err(|e| format!("deploy {tag}: {e}"))?;
        let answered = now();
        let history = read(&self.admins[0], &format!("/v3/apps/{}/history", self.app)).await?;
        let entry = support::items(history).0.remove(0);
        let resolved = entry["resolved_images"].clone();
        let pin = resolved
            .as_object()
            .and_then(|m| m.values().next())
            .and_then(|v| v.as_str())
            .and_then(|r| r.split_once('@'))
            .map(|(_, d)| d.to_string())
            .ok_or_else(|| format!("no pinned image in {entry}"))?;
        let revision = entry["id"].as_u64().ok_or("history entry without id")?;
        if tag == "a" {
            self.revision_of_a = revision;
        }
        self.sh.driver.write(json!({"seed": self.seed, "app": self.app,
            "step": format!("deploy {tag}"), "t": sent, "answered": answered,
            "controller": mname(ctl), "revision": revision, "answer": answer, "pin": pin,
            "resolved_images": resolved}));
        Ok(())
    }

    async fn wait_all(&self, generation: u64) -> std::result::Result<Vec<Value>, String> {
        let began = Instant::now();
        loop {
            let got = pods(&self.admins[0], &self.app).await?;
            if got.len() == REPLICAS && ready_at(&got, generation) == REPLICAS {
                return Ok(got);
            }
            if began.elapsed() > WAIT {
                return Err(format!(
                    "6 ready at generation {generation} and no other pod: not within {WAIT:?}: {got:?}"
                ));
            }
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
    }

    /// Deploys `tag` once `need` replicas are ready at generation `previous`.
    async fn supersede(
        &mut self,
        tag: &'static str,
        need: usize,
        previous: u64,
        mode: &str,
        now_ms: u64,
        retry_ms: u64,
        ctl: usize,
    ) -> std::result::Result<(), String> {
        let began = Instant::now();
        let ready = loop {
            let got = pods(&self.admins[0], &self.app).await?;
            let ready = ready_at(&got, previous);
            if ready >= need {
                break ready;
            }
            if began.elapsed() > WAIT {
                return Err(format!("{need} ready at {previous}: not within {WAIT:?}"));
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        };
        let held = now();
        let mut trigger = None;
        if mode == "retry" {
            let began = Instant::now();
            while trigger.is_none() && began.elapsed() < Duration::from_secs(3) {
                trigger = self
                    .sh
                    .faults
                    .lock()
                    .unwrap()
                    .injected
                    .iter()
                    .find(|(t, _, app, g)| *t > held && app == &self.app && *g == previous)
                    .map(|(t, ..)| *t);
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
        }
        let delay = if trigger.is_some() { retry_ms } else { now_ms };
        tokio::time::sleep(Duration::from_millis(delay)).await;
        let at_send: Vec<Value> = pods(&self.admins[0], &self.app)
            .await?
            .iter()
            .map(|p| json!([p["id"], p["generation"], p["ready"], p["state"]]))
            .collect();
        self.sh.driver.write(json!({"seed": self.seed, "app": self.app,
            "step": format!("condition {tag}"), "t": held, "need": need,
            "ready_at_previous": ready, "previous_generation": previous, "mode": mode,
            "trigger": trigger, "delay": delay, "pods_at_deploy": at_send}));
        self.deploy(tag, ctl).await
    }

    async fn sequence(
        &mut self,
        rollback: bool,
        tags: &[&'static str],
        ctls: &[usize],
        b_delay: u64,
        choice: &[(&'static str, u64, u64)],
    ) -> std::result::Result<(), String> {
        self.deploy("a", ctls[0]).await?;
        self.wait_all(1).await?;
        tokio::time::sleep(Duration::from_millis(b_delay)).await;
        self.deploy("b", ctls[1]).await?;
        let (mode, n, r) = choice[0];
        if rollback {
            self.supersede("r", 2, 2, mode, n, r, ctls[2]).await?;
        } else {
            self.supersede("c", 2, 2, mode, n, r, ctls[2]).await?;
            let (mode, n, r) = choice[1];
            self.supersede("d", 1, 3, mode, n, r, ctls[3]).await?;
        }
        let last = tags.len() as u64;
        let got = self.wait_all(last).await?;
        let began = Instant::now();
        loop {
            let status = read(&self.admins[0], &format!("/v3/apps/{}/status", self.app)).await?;
            if status["state"] == "ready" {
                break;
            }
            if began.elapsed() > WAIT {
                return Err(format!("app not ready: {status}"));
            }
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
        tokio::time::sleep(Duration::from_secs(1)).await;
        let prefix = format!("{}/", self.app);
        let containers: Vec<Value> = self
            .sh
            .world
            .live_containers()
            .into_iter()
            .filter(|c| c.alloc().is_some_and(|a| a.starts_with(&prefix)))
            .map(|c| {
                json!([mname(c.machine), c.id, c.digest.as_ref().map(|d| d.0.clone()),
                    c.spec.image.0, c.alloc(), c.spec.labels.get(labels::GENERATION),
                    c.spec.labels.get(labels::ALLOCATED_AT),
                    if c.running() { "running" } else { "not running" }])
            })
            .collect();
        let final_pods: Vec<Value> = got
            .iter()
            .map(|p| json!([p["id"], p["generation"], p["ready"], p["image"], p["machine_id"]]))
            .collect();
        println!("seed {} done: {} containers", self.seed, containers.len());
        self.sh.driver.write(json!({"seed": self.seed, "app": self.app, "step": "final",
            "t": now(), "state": "ready", "pods": final_pods, "containers": containers}));
        Ok(())
    }

    async fn run(mut self, rollback: bool) {
        let mut rng = Rng::new(SEED_BASE + self.seed);
        let tags: Vec<&'static str> = if rollback {
            vec!["a", "b", "r"]
        } else {
            vec!["a", "b", "c", "d"]
        };
        let ctls: Vec<usize> = (0..4).map(|_| rng.below(3) as usize).collect();
        let b_delay = rng.below(1000);
        let choice: Vec<(&'static str, u64, u64)> = (0..2)
            .map(|_| {
                let mode = if rng.below(3) == 0 { "now" } else { "retry" };
                (mode, rng.below(500), rng.below(1500))
            })
            .collect();
        let mut pushed = serde_json::Map::new();
        for tag in ["a", "b", "c", "d"] {
            let reference = format!("{}:{tag}", self.repo);
            let digest = digest_of(&format!("{reference} pinned"));
            self.sh.world.set_tag(&reference, &digest);
            self.sh.pins.lock().unwrap().insert(reference.clone(), digest.clone());
            self.sh.owned.lock().unwrap().insert(digest.clone(), reference);
            pushed.insert(tag.into(), json!({"digest": digest, "config": digest}));
        }
        if rollback {
            let a = pushed["a"].clone();
            pushed.insert("r".into(), a);
        }
        self.sh.driver.write(json!({"seed": self.seed, "app": self.app, "step": "plan",
            "rng": SEED_BASE + self.seed, "tags": tags,
            "plan": {"controllers": ctls, "b_delay_ms": b_delay, "choice": choice},
            "pushed": pushed, "t": now()}));
        let done = self.sequence(rollback, &tags, &ctls, b_delay, &choice).await;
        if let Err(error) = done {
            println!("PROBLEM seed {}: {error}", self.seed);
            self.sh.driver.write(json!({"seed": self.seed, "app": self.app, "step": "failed",
                "t": now(), "error": error}));
        }
        if let Err(e) = self.admins[0].delete(&format!("/v3/apps/{}", self.app)).await {
            println!("seed {}: removal: {e}", self.seed);
        }
    }
}

fn seed_range(text: &str) -> Vec<u64> {
    if text.is_empty() {
        return Vec::new();
    }
    let (lo, hi) = text.split_once('-').unwrap_or((text, text));
    (lo.parse().unwrap()..=hi.parse().unwrap()).collect()
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn con013() {
    let out = PathBuf::from(std::env::var("OUT").expect("OUT"));
    let seeds = seed_range(&std::env::var("SEEDS").unwrap_or_else(|_| "1-50".into()));
    let rollback = seed_range(&std::env::var("ROLLBACK_SEEDS").unwrap_or_default());
    let mut c = Cluster::new(5).await;
    let sh = Arc::new(Shared {
        world: c.world.clone(),
        attempts: Lines::create(&out.join("attempts.jsonl")),
        driver: Lines::create(&out.join("driver.jsonl")),
        pins: Default::default(),
        owned: Default::default(),
        faults: Default::default(),
        dbs: Default::default(),
    });
    for _ in 0..6 {
        let idx = c.add_node(NodeOpts::default()).await;
        sh.dbs.lock().unwrap().push(c.nodes[idx].cfg.local_db());
    }
    boot(&mut c, 0, &sh).await;
    let initialised = init(
        c.nodes[0].node.as_ref().unwrap(),
        InitOptions {
            name: "con013".into(),
            advertise: c.nodes[0].advertise(),
            pod_cidr: "100.64.0.0/10".parse().unwrap(),
            machine_prefix: 24,
            restore: None,
            restore_authority: None,
            admin_sans: Vec::new(),
            reserve: ReserveRequest::default(),
        },
    )
    .await
    .unwrap();
    c.nodes[0].machine = Some(initialised.machine);
    boot(&mut c, 0, &sh).await;
    wait_serving_v3(&c, 0, true).await;
    for n in 1..6 {
        let role = if n < 3 { "controller" } else { "worker" };
        let token = invite_v3(&c, 0, role).await;
        boot(&mut c, n, &sh).await;
        let peer = wait_until(LONG, "a leader", || async { leader(&c) }).await;
        c.try_join(n, peer, &token).await.unwrap();
        boot(&mut c, n, &sh).await;
        wait_serving_v3(&c, n, false).await;
        wait_serving_v3(&c, n, n < 3).await;
    }
    let admins: Vec<Admin> = (0..3).map(|i| c.admin_of(i)).collect();
    wait_until(LONG, "six active machines and three voters", || async {
        let machines = support::items(admins[0].get("/v3/machines").await.ok()?).0;
        let status = admins[0].get("/v3/cluster/status").await.ok()?;
        (machines.len() == 6
            && machines.iter().all(|m| m["state"] == "active")
            && status["voter_ids"].as_array().map(Vec::len) == Some(3))
        .then_some(())
    })
    .await;
    let status = admins[0].get("/v3/cluster/status").await.unwrap();
    let machines = support::items(admins[0].get("/v3/machines").await.unwrap()).0;
    println!("cluster: leader {}, voters {}", status["leader_id"], status["voter_ids"]);
    sh.driver.write(json!({"step": "cluster", "part": "sim", "leader": status["leader_id"],
        "voters": status["voter_ids"], "t": now(),
        "machines": machines.iter().map(|m| json!([m["id"], m["role"]])).collect::<Vec<_>>()}));

    let stop = Arc::new(AtomicBool::new(false));
    let mut observers: Vec<std::thread::JoinHandle<()>> = (0..6)
        .map(|i| {
            let path = c.nodes[i].cfg.local_db();
            let file = out.join(format!("views-{}.jsonl", mname(i)));
            let stop = stop.clone();
            std::thread::spawn(move || watch_view(path, file, stop))
        })
        .collect();
    {
        let (world, file, stop) = (sh.world.clone(), out.join("samples.json"), stop.clone());
        observers.push(std::thread::spawn(move || sample(world, file, stop)));
    }

    let began = Instant::now();
    let gate = Arc::new(tokio::sync::Semaphore::new(PARALLEL));
    let mut tasks = tokio::task::JoinSet::new();
    let work = seeds
        .iter()
        .map(|s| (*s, false))
        .chain(rollback.iter().map(|s| (*s, true)));
    for (seed, is_rollback) in work {
        let permit = gate.clone().acquire_owned().await.unwrap();
        let app = format!("{}{seed}", if is_rollback { "r" } else { "s" });
        let one = Seed {
            sh: sh.clone(),
            admins: admins.clone(),
            seed,
            repo: format!("docker.io/c013/{app}"),
            app,
            revision_of_a: 0,
        };
        tasks.spawn(async move {
            one.run(is_rollback).await;
            drop(permit);
        });
    }
    while let Some(done) = tasks.join_next().await {
        if let Err(e) = done {
            println!("PROBLEM a seed task ended: {e}");
        }
    }
    println!("seeds done in {} s", began.elapsed().as_secs());
    tokio::time::sleep(Duration::from_secs(5)).await;
    stop.store(true, Ordering::Relaxed);
    for o in observers {
        o.join().unwrap();
    }

    // Every container there ever was, as Docker's `create` events name them.
    let events: Vec<Lines> = (0..6)
        .map(|i| Lines::create(&out.join(format!("docker-events-{}.jsonl", mname(i)))))
        .collect();
    for container in sh.world.containers() {
        let Some(alloc) = container.alloc() else { continue };
        events[container.machine].write(json!({"e": "create", "id": container.id, "alloc": alloc,
            "gen": container.spec.labels.get(labels::GENERATION),
            "at": container.spec.labels.get(labels::ALLOCATED_AT),
            "image": container.spec.image.0}));
    }
    let committed = Lines::create(&out.join("events.jsonl"));
    let mut count = 0;
    for e in admins[0].list_all("/v3/events?cursor=0").await.unwrap() {
        let kind = e["type"].as_str().unwrap_or_default();
        if kind.starts_with("pod.") || kind.starts_with("app.") {
            committed.write(json!({"id": e["id"], "type": kind, "timestamp": e["timestamp"],
                "app_id": e["app_id"], "data": e["data"]}));
            count += 1;
        }
    }
    let end = admins[0].get("/v3/cluster/status").await.unwrap();
    println!("{count} app and pod events");
    sh.driver.write(json!({"step": "end", "t": now(), "retries": [], "problems": [],
        "leader": end["leader_id"]}));
    c.shutdown_all().await;
}
