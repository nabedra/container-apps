//! COR-210, the in-process parts (EXPECTED.md). The record's check, not a repository test: run.sh
//! copies this file into `daemon/tests/` of the checkout it runs in and removes it afterwards.
//!
//! Three real `Node`s in one process (real Raft, SWIM, SQLite and API) on the repository's own
//! harness (`daemon/tests/support`). Its fake Docker is wrapped here so that every container's
//! creation (with its mounts), start, SIGTERM, end, removal and first passed readiness probe is
//! recorded with the time; its fake proxy is replaced by one that records every route load; and
//! SQLite triggers (audit.sql) on each node record every committed change of the pods. This file
//! drives and records. analyze.py judges.
//!
//! COR210_OUT       where to write (one directory per cluster)
//! COR210_HELPERS   where audit.sql is
//! COR210_PARTS     comma list of p1 p2 p3 p4e p4s four room s5 s6
//! COR210_SEEDS     the seeds of s5 and s6 (default 1..50)
//! COR210_PARALLEL  clusters at once for the seeds (default 4)

#![cfg(feature = "integration-faults")]

#[path = "support/v2_machines.rs"]
mod mach;
mod support;

use async_trait::async_trait;
use futures_util::{FutureExt, StreamExt};
use nabedra_container_apps::cluster::{InitOptions, init, keys};
use nabedra_container_apps::proxy::LoadedCertificate;
use nabedra_container_apps::types::*;
use nabedra_container_apps::{ContainerRuntime, Node, Proxy, Result};
use serde_json::{Value, json};
use std::collections::{BTreeMap, HashMap};
use std::net::{IpAddr, Ipv4Addr, SocketAddr};
use std::panic::AssertUnwindSafe;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use support::v3::{invite_v3, wait_serving_v3};
use support::{Admin, Cluster, FakeRuntime, FakeWorld, LONG, NodeOpts, digest_of, wait_until};

/// `health` passes this long after the container started (record: "5 s after start").
const HEALTH_AFTER: Duration = Duration::from_secs(5);
const REPO: &str = "registry.test/cor210/app";
const HANDLER_IMAGE: &str = "registry.test/cor210/handler:v1";

fn now() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_secs_f64()
}

fn mix(mut x: u64) -> u64 {
    x = x.wrapping_add(0x9e37_79b9_7f4a_7c15);
    x = (x ^ (x >> 30)).wrapping_mul(0xbf58_476d_1ce4_e5b9);
    x = (x ^ (x >> 27)).wrapping_mul(0x94d0_49bb_1331_11eb);
    x ^ (x >> 31)
}

// ───────────────────────────── recorders ─────────────────────────────

struct Con {
    base: Value,
    started: Option<Instant>,
    ready: bool,
    sigterm: bool,
    died: bool,
    exit_after: Duration,
}

#[derive(Default)]
struct Log {
    events: Vec<Value>,
    loads: Vec<Value>,
    cons: HashMap<String, Con>,
    created: u64,
}

impl Log {
    fn emit(&mut self, cid: &str, action: &str, t: f64, extra: Value) {
        let Some(c) = self.cons.get(cid) else { return };
        let mut e = c.base.clone();
        e["a"] = json!(action);
        e["t"] = json!(t);
        if let Some(extra) = extra.as_object() {
            for (k, v) in extra {
                e[k] = v.clone();
            }
        }
        self.events.push(e);
    }

    fn sigterm(&mut self, cid: &str, extra: Value) {
        if self.cons.get(cid).is_some_and(|c| !c.sigterm) {
            self.cons.get_mut(cid).unwrap().sigterm = true;
            self.emit(cid, "kill", now(), extra);
        }
    }

    fn died(&mut self, cid: &str) {
        if self.cons.get(cid).is_some_and(|c| !c.died) {
            self.cons.get_mut(cid).unwrap().died = true;
            self.emit(cid, "die", now(), json!({}));
        }
    }
}

type Shared = Arc<Mutex<Log>>;

/// The fake Docker of one machine, recorded.
struct Rec {
    inner: Arc<FakeRuntime>,
    machine: usize,
    log: Shared,
    seed: u64,
}

#[async_trait]
impl ContainerRuntime for Rec {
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
    async fn image_present(&self, image: &ImageRef) -> Result<bool> {
        self.inner.image_present(image).await
    }
    async fn pull(&self, image: &ImageRef, auth: Option<&RegistryAuth>) -> Result<ImageDigest> {
        self.inner.pull(image, auth).await
    }

    async fn create(&self, spec: &ContainerSpec) -> Result<ContainerId> {
        // The time of the call, the earliest the replacement can exist.
        let t = now();
        let id = self.inner.create(spec).await?;
        let mut log = self.log.lock().unwrap();
        log.created += 1;
        let spread = mix(self.seed.wrapping_mul(1009).wrapping_add(log.created)) % 1801;
        let mounts: Vec<Value> = spec
            .binds
            .iter()
            .map(|b| json!({"destination": b.target, "source": b.source}))
            .collect();
        let label = |k: &str| spec.labels.get(k).cloned().unwrap_or_default();
        let base = json!({
            "m": format!("m{}", self.machine + 1), "c": id.0, "alloc": label("nca.alloc"),
            "gen": label("nca.generation").parse::<u64>().unwrap_or(0),
            "at": label("nca.allocated_at").parse::<u64>().unwrap_or(0),
            "ip": spec.ip.map(|ip| ip.to_string()), "mounts": mounts, "image": spec.image.0,
        });
        log.cons.insert(
            id.0.clone(),
            Con {
                base,
                started: None,
                ready: false,
                sigterm: false,
                died: false,
                // Record: processes exit within 2 s of SIGTERM.
                exit_after: Duration::from_millis(100 + spread),
            },
        );
        log.emit(&id.0, "create", t, json!({}));
        Ok(id)
    }

    async fn start(&self, id: &ContainerId) -> Result<()> {
        self.inner.start(id).await?;
        let mut log = self.log.lock().unwrap();
        if let Some(c) = log.cons.get_mut(&id.0) {
            c.started = Some(Instant::now());
        }
        log.emit(&id.0, "start", now(), json!({}));
        Ok(())
    }

    async fn container_started(&self, c: &ContainerStatus) -> Result<bool> {
        self.inner.container_started(c).await
    }
    async fn last_start_identity(&self, id: &ContainerId) -> Result<Option<i64>> {
        self.inner.last_start_identity(id).await
    }

    async fn stop(&self, id: &ContainerId, grace: Duration) -> Result<()> {
        let delay = {
            let mut log = self.log.lock().unwrap();
            log.sigterm(&id.0, json!({"signal": "15"}));
            log.cons
                .get(&id.0)
                .filter(|c| !c.died)
                .map(|c| c.exit_after)
        };
        if let Some(delay) = delay {
            tokio::time::sleep(delay).await;
        }
        self.inner.stop(id, grace).await?;
        self.log.lock().unwrap().died(&id.0);
        Ok(())
    }

    async fn remove(&self, id: &ContainerId) -> Result<()> {
        self.inner.remove(id).await?;
        let mut log = self.log.lock().unwrap();
        log.sigterm(&id.0, json!({"signal": "15", "no_stop": true}));
        log.died(&id.0);
        log.emit(&id.0, "destroy", now(), json!({}));
        Ok(())
    }

    async fn list(&self) -> Result<Vec<ContainerStatus>> {
        self.inner.list().await
    }
    async fn exec(&self, id: &ContainerId, cmd: &[String]) -> Result<ExecOutput> {
        self.inner.exec(id, cmd).await
    }

    async fn probe(&self, id: &ContainerId, ip: Ipv4Addr, check: &HealthCheck) -> bool {
        let young = self
            .log
            .lock()
            .unwrap()
            .cons
            .get(&id.0)
            .and_then(|c| c.started)
            .is_some_and(|s| s.elapsed() < HEALTH_AFTER);
        if young {
            return false;
        }
        let ok = self.inner.probe(id, ip, check).await;
        if ok && matches!(&check.probe, Probe::Http { path, .. } if path.contains("probe=ready")) {
            let mut log = self.log.lock().unwrap();
            if log.cons.get(&id.0).is_some_and(|c| !c.ready) {
                log.cons.get_mut(&id.0).unwrap().ready = true;
                log.emit(&id.0, "ready", now(), json!({}));
            }
        }
        ok
    }

    async fn scrape_metrics(&self, id: &ContainerId, ip: Ipv4Addr, port: u16) -> Option<String> {
        self.inner.scrape_metrics(id, ip, port).await
    }
    async fn logs(&self, id: &ContainerId, query: &LogQuery) -> Result<LogLines> {
        self.inner.logs(id, query).await
    }
    async fn stats(&self, id: &ContainerId) -> Result<Usage> {
        self.inner.stats(id).await
    }
}

/// The ingress proxy of one machine: what it was last loaded with is where requests go.
struct Px {
    machine: usize,
    log: Shared,
}

#[async_trait]
impl Proxy for Px {
    async fn load(&self, routes: &[ResolvedRoute], _: &[LoadedCertificate]) -> Result<()> {
        if self.machine > 1 {
            return Ok(());
        }
        let mut table: BTreeMap<String, Vec<String>> = BTreeMap::new();
        for r in routes {
            let ips = table.entry(r.app.clone()).or_default();
            ips.extend(r.upstreams.iter().map(|u| u.ip().to_string()));
            ips.sort();
            ips.dedup();
        }
        self.log
            .lock()
            .unwrap()
            .loads
            .push(json!({"t": now(), "m": format!("m{}", self.machine + 1), "table": table}));
        Ok(())
    }
}

// ───────────────────────────── the cluster ─────────────────────────────

/// The harness's shortened timers, with calmer membership and election timers so that four
/// clusters on four CPUs do not lose a machine or a leader by load. Nothing shortens the 10 s
/// hold: no setting exists.
fn timers(cfg: &mut nabedra_container_apps::NodeConfig) {
    let ms = Duration::from_millis;
    cfg.reserve = mach::hidden();
    cfg.swim_period = ms(200);
    cfg.swim_probe_timeout = ms(100);
    cfg.swim_suspicion_periods = 10;
    cfg.raft_heartbeat = ms(100);
    cfg.election_timeout_min = ms(600);
    cfg.election_timeout_max = ms(1_200);
    cfg.reschedule_delay = ms(10_000);
    // No snapshot is installed over a database the recorder's triggers are on.
    cfg.snapshot_logs_since_last = 1_000_000;
}

struct Fx {
    c: Cluster,
    log: Shared,
    seed: u64,
}

async fn free_port(ip: Ipv4Addr) -> u16 {
    tokio::net::TcpListener::bind((ip, 0))
        .await
        .unwrap()
        .local_addr()
        .unwrap()
        .port()
}

impl Fx {
    async fn start_node(&mut self, i: usize) {
        let n = &mut self.c.nodes[i];
        assert!(n.node.is_none(), "node {i} already running");
        let rt = Arc::new(Rec {
            inner: n.rt.clone(),
            machine: i,
            log: self.log.clone(),
            seed: self.seed.wrapping_mul(31).wrapping_add(i as u64),
        });
        let px = Arc::new(Px {
            machine: i,
            log: self.log.clone(),
        });
        let node = Node::start(n.cfg.clone(), rt, n.net.clone(), px)
            .await
            .unwrap_or_else(|e| panic!("Node::start {i}: {e}"));
        n.node = Some(node);
    }

    /// Three controllers that hold pods, `cpu[i]` cores each; machines 1 and 2 are ingress.
    async fn start(test_id: u8, seed: u64, cpu: [f64; 3]) -> Fx {
        let mut c = Cluster::new(test_id).await;
        c.tweak = Some(timers);
        let disks = c.tmp.path().join("fake-disks");
        for i in 0..3usize {
            c.add_node(NodeOpts {
                ingress: i < 2,
                ..Default::default()
            })
            .await;
            c.nodes[i].cfg.fake_block_devices = Some(disks.clone());
            if i < 2 {
                let ip = Ipv4Addr::new(127, test_id, 4, i as u8 + 1);
                c.nodes[i].cfg.wake_listen = SocketAddr::new(IpAddr::V4(ip), free_port(ip).await);
            }
        }
        let mut fx = Fx {
            c,
            log: Shared::default(),
            seed,
        };
        fx.start_node(0).await;
        let initialised = init(
            fx.c.nodes[0].node.as_ref().unwrap(),
            InitOptions {
                name: format!("cor210-{test_id}"),
                advertise: fx.c.nodes[0].advertise(),
                pod_cidr: "100.64.0.0/10".parse().unwrap(),
                machine_prefix: 24,
                restore: None,
                restore_authority: None,
                admin_sans: Vec::new(),
                reserve: Default::default(),
            },
        )
        .await
        .expect("init node 0");
        fx.c.nodes[0].machine = Some(initialised.machine);
        fx.c.admin_token = Some(initialised.api_key.clone());
        fx.c.init_result = Some(initialised);
        fx.c.kill(0).await;
        fx.start_node(0).await;
        wait_serving_v3(&fx.c, 0, true).await;
        for i in 1..3 {
            let token = invite_v3(&fx.c, 0, "controller").await;
            fx.start_node(i).await;
            fx.c.try_join(i, 0, &token)
                .await
                .unwrap_or_else(|e| panic!("join node {i}: {e}"));
            fx.c.kill(i).await;
            fx.start_node(i).await;
            wait_serving_v3(&fx.c, i, true).await;
        }
        wait_until(LONG, "three voting controllers", || async {
            let leader = fx.c.nodes.iter().find_map(|node| {
                let raft = node.node.as_ref()?.cluster.as_ref()?.raft.as_ref()?;
                raft.leader()?.is_self.then_some(raft)
            })?;
            (leader.membership().voters.len() == 3).then_some(())
        })
        .await;
        for (i, cores) in cpu.iter().enumerate() {
            fx.size(i, mach::Spec::exact(*cores, 16 * 1024, 200)).await;
        }
        fx
    }

    async fn size(&self, i: usize, spec: mach::Spec) {
        wait_until(LONG, &format!("node {i} measured its facts"), || async {
            let local = &self.c.nodes[i].node.as_ref()?.local;
            let raw = local.get(keys::FACTS).ok()??;
            serde_json::from_slice::<FactsReport>(&raw).ok().map(|_| ())
        })
        .await;
        let raw = serde_json::to_vec(&spec.report()).unwrap();
        self.c.nodes[i]
            .node
            .as_ref()
            .unwrap()
            .local
            .put(keys::FACTS, &raw)
            .expect("write facts");
        let path = format!("/v3/machines/{}", self.c.nodes[i].id());
        let want = (spec.cpu_milli as i64, spec.memory as i64, spec.disk as i64);
        wait_until(LONG, &format!("node {i} shows its size"), || async {
            let m = self.api().await.get(&path).await.ok()?;
            let r = mach::four(&m["resources"]);
            (r[0] == want && r[1] == want).then_some(())
        })
        .await;
    }

    fn leader_index(&self) -> Option<usize> {
        self.c.nodes.iter().find_map(|node| {
            let raft = node.node.as_ref()?.cluster.as_ref()?.raft.as_ref()?;
            raft.leader()?.is_self.then_some(node.idx)
        })
    }

    async fn leader(&self) -> usize {
        wait_until(LONG, "a leader", || async { self.leader_index() }).await
    }

    async fn api(&self) -> Admin {
        self.c.admin_of(self.leader().await)
    }

    fn audit(&self, i: usize) -> rusqlite::Connection {
        let db = rusqlite::Connection::open(self.c.nodes[i].cfg.state_db()).expect("open state.db");
        db.busy_timeout(Duration::from_secs(10)).unwrap();
        db
    }

    fn audit_seq(&self, i: usize) -> i64 {
        self.audit(i)
            .query_row("SELECT coalesce(max(seq),0) FROM cor210_audit", [], |r| {
                r.get(0)
            })
            .expect("audit seq")
    }

    /// The recorded changes as `sqlite3 -separator '|'` would print them.
    fn audit_dump(&self, i: usize) -> String {
        let db = self.audit(i);
        let mut q = db
            .prepare(
                "SELECT seq,t,tbl,op,instance,generation,allocated_at,state,status,machine,num \
                 FROM cor210_audit ORDER BY seq",
            )
            .unwrap();
        let mut rows = q.query([]).unwrap();
        let mut out = String::new();
        while let Some(r) = rows.next().unwrap() {
            let cols: Vec<String> = (0..11)
                .map(|n| match r.get_ref(n).unwrap() {
                    rusqlite::types::ValueRef::Null => String::new(),
                    rusqlite::types::ValueRef::Integer(v) => v.to_string(),
                    rusqlite::types::ValueRef::Real(v) => v.to_string(),
                    rusqlite::types::ValueRef::Text(v) => String::from_utf8_lossy(v).into_owned(),
                    rusqlite::types::ValueRef::Blob(v) => format!("{} bytes", v.len()),
                })
                .collect();
            out.push_str(&cols.join("|"));
            out.push('\n');
        }
        out
    }
}

// ───────────────────────────── the workloads ─────────────────────────────

#[derive(Clone)]
struct Work {
    name: String,
    app: String,
    scale: u32,
    routed: bool,
    volume: Option<&'static str>,
    cpu: f64,
    nodes: [f64; 3],
    through: [usize; 2],
    pause: f64,
    seed: u64,
    test_id: u8,
}

impl Work {
    fn new(name: &str, app: &str, scale: u32, test_id: u8) -> Work {
        Work {
            name: name.into(),
            app: app.into(),
            scale,
            routed: true,
            volume: None,
            cpu: 0.1,
            nodes: [8.0; 3],
            through: [0, 1],
            pause: 0.0,
            seed: u64::from(test_id),
            test_id,
        }
    }

    fn image(tag: &str) -> String {
        format!("{REPO}:{tag}")
    }

    fn resource(&self, tag: &str) -> Value {
        let mut spec = json!({
            "id": self.app, "image": Work::image(tag), "port": 8080, "health": "/health",
            "scale": self.scale, "reserved_cpu": self.cpu, "reserved_memory": 64 * 1024 * 1024,
        });
        if self.routed {
            spec["routes"] =
                json!([{"domain": format!("{}.test", self.app), "path": "/", "https": false}]);
        }
        let volume = match self.volume {
            Some("local") => Some(
                json!({"name": "data", "type": "local", "size": 16 * 1024 * 1024, "retain": false}),
            ),
            Some("ephemeral") => Some(json!({"name": "data", "type": "ephemeral"})),
            Some("shared") => Some(
                json!({"name": "data", "type": "shared", "size": 64 * 1024 * 1024, "retain": false}),
            ),
            _ => None,
        };
        if let Some(volume) = volume {
            spec["volumes"] = json!({"/data": volume});
        }
        json!({"kind": "app", "spec": spec})
    }
}

fn pod_row(p: &Value) -> Value {
    json!({"id": p["id"], "slot": p["slot"], "gen": p["generation"], "state": p["state"],
           "ready": p["ready"], "m": p["machine_id"], "addr": p["addresses"], "image": p["image"]})
}

async fn pods(admin: &Admin, app: &str) -> Result<Vec<Value>> {
    Ok(admin
        .list_all(&format!("/v3/apps/{app}/pods"))
        .await?
        .iter()
        .map(pod_row)
        .collect())
}

async fn revisions(admin: &Admin, app: &str) -> Vec<Value> {
    admin
        .list_all(&format!("/v3/apps/{app}/history"))
        .await
        .unwrap_or_default()
        .iter()
        .map(|r| r["id"].clone())
        .collect()
}

async fn volume_rows(admin: &Admin, app: &str) -> Vec<Value> {
    admin
        .list_all(&format!("/v3/volumes?app_id={app}"))
        .await
        .unwrap_or_default()
        .iter()
        .map(|v| {
            json!({"slot": v["slot"], "machine": v["machine_id"], "id": v["volume_id"],
                   "state": v["state"], "type": v["type"]})
        })
        .collect()
}

/// Running or not, every container of the app Docker still has, as (generation, id).
fn containers_of(world: &FakeWorld, app: &str) -> Vec<(u64, String)> {
    world
        .live_containers()
        .iter()
        .filter(|c| c.alloc().is_some_and(|a| a.starts_with(&format!("{app}/"))))
        .map(|c| (c.generation().unwrap_or(0), c.id.clone()))
        .collect()
}

fn upstreams(log: &Shared, machine: &str, app: &str) -> Vec<String> {
    let log = log.lock().unwrap();
    log.loads
        .iter()
        .rev()
        .find(|l| l["m"] == machine)
        .and_then(|l| l["table"][app].as_array())
        .map(|a| {
            a.iter()
                .filter_map(|v| v.as_str().map(str::to_string))
                .collect()
        })
        .unwrap_or_default()
}

/// `scale` pods, all ready and newer than `above`, only their containers, and (routed) each
/// ingress loaded with exactly their addresses.
async fn settled(fx: &Fx, w: &Work, above: u64) -> Option<Vec<Value>> {
    let list = pods(&fx.api().await, &w.app).await.ok()?;
    let cons = containers_of(&fx.c.world, &w.app);
    let n = w.scale as usize;
    if list.len() != n
        || cons.len() != n
        || !list
            .iter()
            .all(|p| p["ready"] == true && p["gen"].as_u64() > Some(above))
        || cons.iter().any(|(g, _)| *g <= above)
    {
        return None;
    }
    if w.routed {
        let mut want: Vec<String> = list
            .iter()
            .flat_map(|p| p["addr"].as_array().cloned().unwrap_or_default())
            .filter_map(|a| a.as_str().map(str::to_string))
            .collect();
        want.sort();
        if ["m1", "m2"]
            .iter()
            .any(|m| upstreams(&fx.log, m, &w.app) != want)
        {
            return None;
        }
    }
    Some(list)
}

async fn wait_settled(fx: &Fx, w: &Work, above: u64, limit: Duration) -> Option<Vec<Value>> {
    let start = Instant::now();
    loop {
        if let Some(p) = settled(fx, w, above).await {
            return Some(p);
        }
        if start.elapsed() > limit {
            return None;
        }
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
}

/// Answers the volume requests of a shared volume, as the owner's handler job would.
async fn handler(admin: Admin, app: String, stop: Arc<AtomicBool>) -> Vec<Value> {
    let mut answered = std::collections::BTreeSet::new();
    let mut log = Vec::new();
    while !stop.load(Ordering::Relaxed) {
        for row in admin.list_all("/v3/volumes").await.unwrap_or_default() {
            let (Some(request), Some(id), Some(state)) = (
                row["request_id"].as_str(),
                row["volume_id"].as_str(),
                row["state"].as_str(),
            ) else {
                continue;
            };
            if row["app_id"] != app.as_str()
                || answered.contains(&format!("{request} {state}"))
                || !["creating", "attaching", "detaching", "deleting", "resizing"].contains(&state)
            {
                continue;
            }
            let body = if state == "creating" || state == "attaching" {
                json!({"external_id": format!("c210-{id}"), "nfs": format!("192.0.2.1:/{id}")})
            } else {
                json!({})
            };
            match admin
                .post(&format!("/v3/volumes/{request}:done"), body)
                .await
            {
                Ok(_) => {
                    answered.insert(format!("{request} {state}"));
                    log.push(json!({"t": now(), "op": state, "volume": id}));
                }
                Err(e) => log.push(json!({"t": now(), "op": state, "error": e.to_string()})),
            }
        }
        tokio::time::sleep(Duration::from_millis(200)).await;
    }
    log
}

fn write(dir: &Path, name: &str, value: &impl serde::Serialize) {
    std::fs::write(dir.join(name), serde_json::to_vec(value).unwrap()).unwrap();
}

/// One fresh cluster, v1 then v2, every recorder on.
async fn rollout(w: Work, out: PathBuf, helpers: PathBuf) -> Value {
    let dir = out.join(&w.name);
    std::fs::create_dir_all(&dir).unwrap();
    let began = now();
    let mut fx = Fx::start(w.test_id, w.seed, w.nodes).await;
    let audit_sql = std::fs::read_to_string(helpers.join("audit.sql")).expect("audit.sql");
    for i in 0..3 {
        fx.audit(i).execute_batch(&audit_sql).expect("triggers");
    }
    let stop = Arc::new(AtomicBool::new(false));
    let handling = if w.volume == Some("shared") {
        fx.c.world
            .exit_after("cor210/handler", 0, Duration::from_millis(300));
        let job = json!({"kind": "job", "spec": {
            "id": "c210-vh", "image": HANDLER_IMAGE, "command": ["true"],
            "on": ["volume.create", "volume.resize", "volume.detach", "volume.attach",
                   "volume.delete"],
            "infrastructure": true, "reserved_cpu": 0.05, "reserved_memory": 32 * 1024 * 1024,
            "timeout": 30_000}});
        fx.api()
            .await
            .post("/v3/deploy", json!({"resources": [job]}))
            .await
            .expect("deploy the volume handler job");
        Some(tokio::spawn(handler(
            fx.api().await,
            w.app.clone(),
            stop.clone(),
        )))
    } else {
        None
    };
    let mut res = json!({
        "part": w.name, "app": w.app, "scale": w.scale, "seed": w.seed, "nodes": w.nodes,
        "domain": if w.routed { Some(format!("{}.test", w.app)) } else { None },
        "v1_through": w.through[0] + 1, "v2_through": w.through[1] + 1, "pause": w.pause,
        "digest_v1": digest_of(&Work::image("v1")), "digest_v2": digest_of(&Work::image("v2")),
    });
    if w.volume == Some("local") && w.name == "p3" {
        let persistent = json!({"kind": "app", "spec": {
            "id": "c210pp", "image": Work::image("v1"), "scale": 3,
            "volumes": {"/data": {"name": "data", "type": "persistent", "size": 1024 * 1024 * 1024u64}}}});
        res["persistent_without_handler"] = match fx
            .api()
            .await
            .post(
                "/v3/deploy",
                json!({"resources": [persistent], "dry_run": true}),
            )
            .await
        {
            Ok(_) => json!("accepted by the preview"),
            Err(e) => json!(e.to_string()),
        };
    }

    let body = json!({"resources": [w.resource("v1")]});
    fx.c.admin_of(w.through[0])
        .post("/v3/deploy", body)
        .await
        .unwrap_or_else(|e| panic!("deploy v1 of {}: {e}", w.app));
    let Some(first) = wait_settled(&fx, &w, 0, Duration::from_secs(120)).await else {
        res["error"] = json!(format!(
            "v1 did not settle: {:?}",
            pods(&fx.api().await, &w.app).await
        ));
        write(&dir, "part.json", &res);
        stop.store(true, Ordering::Relaxed);
        fx.c.shutdown_all().await;
        return res;
    };
    tokio::time::sleep(Duration::from_secs_f64(1.0 + w.pause)).await;
    res["before"] = json!(first);
    res["history_before"] = json!(revisions(&fx.api().await, &w.app).await);
    if w.volume.is_some() {
        res["volumes_before"] = json!(volume_rows(&fx.api().await, &w.app).await);
    }

    // The samplers: apps.pods every 100 ms, each machine's containers every second.
    let sampling = Arc::new(AtomicBool::new(true));
    let sampler = {
        let (admin, app, on) = (fx.api().await, w.app.clone(), sampling.clone());
        tokio::spawn(async move {
            let (mut samples, mut errors) = (Vec::new(), Vec::new());
            let mut tick = tokio::time::interval(Duration::from_millis(100));
            tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
            while on.load(Ordering::Relaxed) {
                tick.tick().await;
                let t = now();
                match pods(&admin, &app).await {
                    Ok(p) => samples.push(json!({"t": t, "pods": p, "t_end": now()})),
                    Err(e) => errors.push(json!({"t": t, "error": e.to_string()})),
                }
            }
            (samples, errors)
        })
    };
    let lister = {
        let (world, on) = (fx.c.world.clone(), sampling.clone());
        tokio::spawn(async move {
            let mut listings = Vec::new();
            let mut tick = tokio::time::interval(Duration::from_secs(1));
            while on.load(Ordering::Relaxed) {
                tick.tick().await;
                let all = world.live_containers();
                for m in 0..3usize {
                    let rows: Vec<Value> = all
                        .iter()
                        .filter(|c| c.machine == m)
                        .filter_map(|c| {
                            Some(json!([
                                c.id,
                                c.alloc()?,
                                c.generation()?,
                                format!("{:?}", c.state)
                            ]))
                        })
                        .collect();
                    listings.push(json!([now(), format!("m{}", m + 1), rows]));
                }
            }
            listings
        })
    };
    tokio::time::sleep(Duration::from_millis(500)).await;
    let leader = fx.leader().await;
    res["audit_machine"] = json!(format!("m{}", leader + 1));
    res["leader_start"] = json!(leader + 1);
    res["seq_start"] = json!(fx.audit_seq(leader));
    res["t_window_start"] = json!(now());
    res["t_deploy"] = json!(now());
    let answer =
        fx.c.admin_of(w.through[1])
            .post("/v3/deploy", json!({"resources": [w.resource("v2")]}))
            .await;
    res["t_deploy_answered"] = json!(now());
    let old = first
        .iter()
        .filter_map(|p| p["gen"].as_u64())
        .max()
        .unwrap();
    match answer {
        Err(e) => res["error"] = json!(format!("deploy v2: {e}")),
        Ok(answer) => {
            match wait_settled(&fx, &w, old, Duration::from_secs(240)).await {
                Some(after) => {
                    res["t_done_seen"] = json!(now());
                    res["after"] = json!(after);
                }
                None => {
                    res["error"] = json!(format!(
                        "v2 did not settle in 240 s: {:?}",
                        pods(&fx.api().await, &w.app).await
                    ));
                }
            }
            if let Some(id) = answer["id"].as_str() {
                let path = format!("/v3/deployments/{id}");
                let start = Instant::now();
                loop {
                    let state = fx.api().await.get(&path).await.ok();
                    let state = state.as_ref().and_then(|d| d["state"].as_str());
                    res["deployment_state"] = json!(state);
                    if state == Some("ready") || start.elapsed() > Duration::from_secs(20) {
                        break;
                    }
                    tokio::time::sleep(Duration::from_millis(100)).await;
                }
            }
        }
    }
    tokio::time::sleep(Duration::from_secs(2)).await;
    res["t_window_end"] = json!(now());
    res["seq_end"] = json!(fx.audit_seq(leader));
    res["leader_end"] = json!(fx.leader().await + 1);
    sampling.store(false, Ordering::Relaxed);
    let (samples, errors) = sampler.await.unwrap();
    let listings = lister.await.unwrap();
    res["samples"] = json!(samples);
    res["sample_errors"] = json!(errors);
    res["history_after"] = json!(revisions(&fx.api().await, &w.app).await);
    if w.volume.is_some() {
        res["volumes_after"] = json!(volume_rows(&fx.api().await, &w.app).await);
    }
    let left: BTreeMap<String, Vec<String>> = (0..3usize)
        .map(|m| {
            let lines: Vec<String> =
                fx.c.world
                    .live_containers()
                    .iter()
                    .filter(|c| c.machine == m && c.alloc().is_some())
                    .map(|c| {
                        format!(
                            "{} {} {} {:?}",
                            c.id,
                            c.alloc().unwrap(),
                            c.generation().unwrap_or(0),
                            c.state
                        )
                    })
                    .collect();
            (format!("m{}", m + 1), lines)
        })
        .collect();
    res["containers_after"] = json!(left);
    for i in 0..3 {
        std::fs::write(dir.join(format!("audit-m{}.txt", i + 1)), fx.audit_dump(i)).unwrap();
    }
    stop.store(true, Ordering::Relaxed);
    if let Some(h) = handling {
        res["handler"] = json!(h.await.unwrap());
    }
    {
        let log = fx.log.lock().unwrap();
        write(&dir, "events.json", &log.events);
        write(&dir, "hosts.json", &log.loads);
    }
    write(&dir, "listings.json", &listings);
    res["seconds"] = json!(now() - began);
    write(&dir, "part.json", &res);
    fx.c.shutdown_all().await;
    res
}

async fn guarded(w: Work, out: PathBuf, helpers: PathBuf) {
    let name = w.name.clone();
    let dir = out.join(&name);
    let run = AssertUnwindSafe(rollout(w, out, helpers))
        .catch_unwind()
        .await;
    match run {
        Ok(res) => println!(
            "PART {name}: {} in {:.0} s",
            if res.get("error").is_some() {
                "did not finish"
            } else {
                "ran"
            },
            res["seconds"].as_f64().unwrap_or(0.0)
        ),
        Err(panic) => {
            let text = panic
                .downcast_ref::<String>()
                .cloned()
                .or_else(|| panic.downcast_ref::<&str>().map(|s| s.to_string()))
                .unwrap_or_default();
            std::fs::create_dir_all(&dir).unwrap();
            write(&dir, "part.json", &json!({"part": name, "crash": text}));
            println!("PART {name}: crashed: {text}");
        }
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 8)]
async fn cor210() {
    let var = |k: &str, d: &str| std::env::var(k).unwrap_or_else(|_| d.to_string());
    let out = PathBuf::from(var("COR210_OUT", "cor210-out"));
    let helpers = PathBuf::from(var("COR210_HELPERS", "."));
    std::fs::create_dir_all(&out).unwrap();
    let parts: Vec<String> = var("COR210_PARTS", "p1,p2,p3,p4e,p4s,four,room,s5,s6")
        .split(',')
        .map(str::to_string)
        .collect();
    let seeds: Vec<u64> = var(
        "COR210_SEEDS",
        &(1..=50)
            .map(|n| n.to_string())
            .collect::<Vec<_>>()
            .join(","),
    )
    .split(',')
    .map(|s| s.parse().unwrap())
    .collect();
    let parallel: usize = var("COR210_PARALLEL", "4").parse().unwrap();
    for part in &parts {
        println!("part {part} starts at {:.0}", now());
        let single = match part.as_str() {
            "p1" => Some(Work::new("p1", "c210p3", 3, 11)),
            "p2" => Some(Work::new("p2", "c210p1", 1, 12)),
            "p3" => Some(Work {
                volume: Some("local"),
                ..Work::new("p3", "c210v", 3, 13)
            }),
            "p4e" => Some(Work {
                volume: Some("ephemeral"),
                ..Work::new("p4e", "c210e", 3, 14)
            }),
            "p4s" => Some(Work {
                volume: Some("shared"),
                ..Work::new("p4s", "c210sh", 3, 15)
            }),
            "four" => Some(Work {
                routed: false,
                ..Work::new("four", "c210l", 4, 16)
            }),
            // Room for exactly one pod more than the app holds: 2 + 2 + 1 cores, 1 core a pod.
            "room" => Some(Work {
                routed: false,
                cpu: 1.0,
                nodes: [2.0, 2.0, 1.0],
                ..Work::new("room", "c210r", 4, 17)
            }),
            _ => None,
        };
        if let Some(w) = single {
            guarded(w, out.clone(), helpers.clone()).await;
            continue;
        }
        let works: Vec<Work> = seeds
            .iter()
            .map(|&seed| {
                let r = |n: u64| mix(seed.wrapping_mul(1_000).wrapping_add(n));
                let through = [(r(1) % 3) as usize, (r(2) % 3) as usize];
                let pause = (r(3) % 1_000) as f64 / 1_000.0;
                match part.as_str() {
                    "s5" => Work {
                        routed: r(4) % 2 == 0,
                        cpu: 0.05,
                        through,
                        pause,
                        seed,
                        ..Work::new(
                            &format!("s5-{seed:02}"),
                            &format!("c210s5x{seed:02}"),
                            ((seed - 1) % 6 + 1) as u32,
                            100 + seed as u8,
                        )
                    },
                    "s6" => Work {
                        routed: false,
                        volume: Some("local"),
                        cpu: 0.05,
                        through,
                        pause,
                        seed,
                        ..Work::new(
                            &format!("s6-{seed:02}"),
                            &format!("c210s6x{seed:02}"),
                            3,
                            160 + seed as u8,
                        )
                    },
                    other => panic!("unknown part {other}"),
                }
            })
            .collect();
        futures_util::stream::iter(works)
            .map(|w| guarded(w, out.clone(), helpers.clone()))
            .buffer_unordered(parallel)
            .collect::<Vec<()>>()
            .await;
    }
}
