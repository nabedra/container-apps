//! Helpers of the stop-gate tests (`v2_stop_gate.rs`; decision 55, rubric COR-213): what each
//! machine's resolver and proxy list, when each container is sent SIGTERM, and what the pod's
//! status reads in between. Included with `#[path = "support/v2_stop_gate.rs"] mod sg;` next to
//! `#[path = "support/v2_machines.rs"] mod mach;` (whose `Fleet` it reuses).
//!
//! # How a withdrawal is observed
//!
//! An [`Observer`] task looks at every node every millisecond and logs each change of
//!
//! - the **resolver**: the addresses `net::dns::table_from_view` makes of the node's current view
//!   (`NodeCluster.view`; the test nodes run `dns_port: 0`, so the table the daemon feeds its DNS
//!   server is read from the view it is built from). The view is published slightly BEFORE the
//!   machine's feed task updates the real table, so the observed withdrawal is a little earlier
//!   than the real one: an order check can miss a violation by that gap, it cannot report one that
//!   is not there;
//! - the **proxy**: the upstream addresses of every full route set the node's `FakeProxy` was
//!   given (every node is labelled `ingress=true`, so every node loads routes). The time is that of
//!   the 1 ms look after the fake proxy recorded the set (a thread of its own).
//!
//! SIGTERM is the `Stop` call of the fake runtime's call log (`FakeWorld::calls`, `Instant`
//! stamped in the call). A [`PodWatch`] reads `GET /v2/machines/{id}/pods` of the pods' hosts every
//! 40 ms for the status in between.
//!
//! # Test ids
//!
//! Ids 230..=237 give the loopback range `127.<id>.x.y` (taken by no other file; see the report).

#![allow(dead_code)]

use crate::mach::{self, Fleet, Spec};
use crate::support::fakes::{FakeProxy, FakeRuntime, FakeWorld, Op};
use crate::support::v2::*;
use crate::support::wait_until;
use async_trait::async_trait;
use nabedra_container_apps::net::dns::table_from_view;
use nabedra_container_apps::types::*;
use nabedra_container_apps::{ContainerRuntime, Node, Result};
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};
use std::net::{IpAddr, Ipv4Addr};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

pub const FIRST_ID: u8 = 230;

pub fn secs(n: u64) -> Duration {
    Duration::from_secs(n)
}

/// Signed milliseconds from `base` to `t`.
pub fn rel(base: Instant, t: Instant) -> i64 {
    if t >= base {
        t.duration_since(base).as_millis() as i64
    } else {
        -(base.duration_since(t).as_millis() as i64)
    }
}

// ───────────────────────────── fleets ─────────────────────────────

/// A machine with no room for a pod of these tests.
pub fn tiny() -> Spec {
    Spec::exact(0.1, 64, 10)
}

/// A machine that takes pods: 4 cores, 8 GiB, 100 GiB.
pub fn big() -> Spec {
    Spec::exact(4.0, 8192, 100)
}

/// A fleet of these `specs` in lane `lane_no`: the first `controllers` nodes are controllers
/// (three make three voters), the others workers; every node ends with exactly its spec.
/// `reschedule` sets `reschedule_delay` (how long the leader waits before it commits a silent
/// machine unreachable; the in-process default is 2 s).
pub async fn build(
    lane_no: usize,
    specs: Vec<Spec>,
    controllers: usize,
    reschedule: Option<Duration>,
) -> Fleet {
    mach::set_first_id(FIRST_ID);
    let mut f = Fleet::empty(lane_no, specs.len(), true).await;
    if let Some(d) = reschedule {
        for n in f.c.nodes.iter_mut() {
            n.cfg.reschedule_delay = d;
        }
    }
    let reserve = || ReserveRequest::default();
    f.init0(reserve()).await;
    for i in 1..controllers {
        f.join_controller(i, reserve()).await;
    }
    if controllers >= 3 {
        f.c.wait_voters(3).await;
    }
    for i in controllers..specs.len() {
        f.join_worker(i, reserve()).await;
    }
    f.inject_all(&specs, 0).await;
    ingress_everywhere(&f).await;
    f
}

/// `n` machines that all take pods: up to three of them controllers (voters).
pub async fn fleet(lane_no: usize, n: usize) -> Fleet {
    build(lane_no, vec![big(); n], n.min(3), None).await
}

/// Three tiny voters and `workers` machines that take pods (nodes 3..).
pub async fn fleet_tiny_voters(lane_no: usize, workers: usize) -> Fleet {
    let mut specs = vec![tiny(); 3];
    specs.extend((0..workers).map(|_| big()));
    build(lane_no, specs, 3, None).await
}

/// Labels every machine `ingress=true` so that each one loads the routes of the apps (the proxy
/// side of the withdrawal is then observable on every machine).
pub async fn ingress_everywhere(f: &Fleet) {
    let api = f.api();
    for i in 0..f.c.nodes.len() {
        api.label(&f.id(i), json!({"ingress": "true"})).await.ok();
    }
}

/// An app of its own image `fixture/<id>:1` with a route, `scale` pods of 0.2 cores.
pub fn web(id: &str, scale: u32) -> AppJson {
    mach::svc(id, 0.2, 128)
        .image(&format!("fixture/{id}:1"))
        .scale(scale)
        .route(&format!("{id}.example.com"), "/")
}

/// The same app at another version (`fixture/<id>:<v>`).
pub fn web_v(id: &str, scale: u32, v: u32) -> AppJson {
    web(id, scale).image(&format!("fixture/{id}:{v}"))
}

// ───────────────────────────── reading the cluster ─────────────────────────────

/// `apps.pods` in one request.
pub async fn pods_now(api: &V2, app: &str) -> Vec<Value> {
    api.get(&format!("/v2/apps/{}/pods?limit=1000", enc(app)))
        .await
        .items()
}

/// The slot number in a pod id `<app>:<slot>:<allocated_at>`.
pub fn slot_of(pod_id: &str) -> u32 {
    pod_id
        .split(':')
        .nth(1)
        .and_then(|s| s.parse().ok())
        .unwrap_or_else(|| panic!("not an app pod id: {pod_id}"))
}

/// Waits until `app` has `n` pods, all ready, none pending, state `ready`.
pub async fn wait_serving(api: &V2, app: &str, n: u32, secs_: u64) {
    let begun = Instant::now();
    loop {
        let s = api.app_status(app).await;
        let pods = pods_now(api, app).await;
        let j = &s.json;
        if s.status == 200
            && j["ready_pods"] == json!(n)
            && j["running_pods"] == json!(n)
            && j["pending_pods"] == json!(0)
            && j["state"] == json!("ready")
            && pods.len() == n as usize
            && pods.iter().all(|p| p["ready"] == json!(true))
        {
            return;
        }
        assert!(
            begun.elapsed() < secs(secs_),
            "{app}: {n} ready pods not reached in {secs_} s; status {}; pods {:?}",
            s.json,
            pods.iter()
                .map(|p| (
                    p["id"].clone(),
                    p["machine_id"].clone(),
                    p["status"].clone(),
                    p["message"].clone()
                ))
                .collect::<Vec<_>>()
        );
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
}

/// Reads `path` from the first client that answers 200 (a node that is down panics inside its
/// client, so each request runs in its own task).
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

// ───────────────────────────── what the resolvers and proxies list ─────────────────────────────

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub enum Plane {
    Resolver,
    Proxy,
}

/// One address entering or leaving what a machine's resolver or proxy lists.
#[derive(Clone, Debug)]
pub struct Change {
    pub at: Instant,
    pub machine: usize,
    pub plane: Plane,
    pub ip: Ipv4Addr,
    pub listed: bool,
}

/// The current view of one node.
pub type Source = Arc<dyn Fn() -> Option<Arc<View>> + Send + Sync>;

/// The view source of node `i` (`None`: the node is down).
pub fn source_of(f: &Fleet, i: usize) -> Option<Source> {
    let view = f.c.nodes[i].node.as_ref()?.cluster.as_ref()?.view.clone();
    Some(Arc::new(move || view.current()))
}

struct Slot {
    source: Option<Source>,
    proxy: Arc<FakeProxy>,
    seen: Option<Arc<View>>,
    dns: BTreeSet<Ipv4Addr>,
    loads: usize,
    routed: BTreeSet<Ipv4Addr>,
}

fn diff(
    machine: usize,
    plane: Plane,
    old: &mut BTreeSet<Ipv4Addr>,
    new: BTreeSet<Ipv4Addr>,
    at: Instant,
    log: &mut Vec<Change>,
) {
    for ip in old.difference(&new) {
        log.push(Change {
            at,
            machine,
            plane,
            ip: *ip,
            listed: false,
        });
    }
    for ip in new.difference(old) {
        log.push(Change {
            at,
            machine,
            plane,
            ip: *ip,
            listed: true,
        });
    }
    *old = new;
}

fn tick(slots: &mut [Slot], log: &mut Vec<Change>) {
    let now = Instant::now();
    for (i, s) in slots.iter_mut().enumerate() {
        if let Some(src) = &s.source {
            let v = src();
            let same = match (&v, &s.seen) {
                (Some(a), Some(b)) => Arc::ptr_eq(a, b),
                (None, None) => true,
                _ => false,
            };
            if !same {
                let set: BTreeSet<Ipv4Addr> = v
                    .as_ref()
                    .map(|v| {
                        table_from_view(v)
                            .records
                            .values()
                            .flatten()
                            .copied()
                            .collect()
                    })
                    .unwrap_or_default();
                diff(i, Plane::Resolver, &mut s.dns, set, now, log);
                s.seen = v;
            }
        }
        let n = s.proxy.loads.lock().unwrap().len();
        if n > s.loads {
            let new: Vec<Vec<ResolvedRoute>> = s.proxy.loads.lock().unwrap()[s.loads..n].to_vec();
            s.loads = n;
            for load in new {
                let set: BTreeSet<Ipv4Addr> = load
                    .iter()
                    .flat_map(|r| r.upstreams.iter())
                    .filter_map(|u| match u.ip() {
                        IpAddr::V4(a) => Some(a),
                        _ => None,
                    })
                    .collect();
                diff(i, Plane::Proxy, &mut s.routed, set, now, log);
            }
        }
    }
}

/// A running look at every node's resolver and proxy. [`Observer::finish`] stops it and returns
/// the log of changes.
pub struct Observer {
    slots: Arc<Mutex<Vec<Slot>>>,
    stop: Arc<AtomicBool>,
    log: Arc<Mutex<Vec<Change>>>,
    /// A thread of its own, not a task: a busy async runtime would delay the looks.
    thread: std::thread::JoinHandle<()>,
}

impl Observer {
    pub fn start(f: &Fleet) -> Observer {
        let slots: Vec<Slot> = (0..f.c.nodes.len())
            .map(|i| Slot {
                source: source_of(f, i),
                proxy: f.c.nodes[i].proxy.clone(),
                seen: None,
                dns: BTreeSet::new(),
                loads: 0,
                routed: BTreeSet::new(),
            })
            .collect();
        let slots = Arc::new(Mutex::new(slots));
        let stop = Arc::new(AtomicBool::new(false));
        let log = Arc::new(Mutex::new(Vec::new()));
        let (s, st, l) = (slots.clone(), stop.clone(), log.clone());
        let thread = std::thread::spawn(move || {
            while !st.load(Ordering::Relaxed) {
                {
                    let mut slots = s.lock().unwrap();
                    let mut out = Vec::new();
                    tick(&mut slots, &mut out);
                    if !out.is_empty() {
                        l.lock().unwrap().extend(out);
                    }
                }
                std::thread::sleep(Duration::from_millis(1));
            }
        });
        Observer {
            slots,
            stop,
            log,
            thread,
        }
    }

    /// The changes logged so far.
    pub fn snapshot(&self) -> Vec<Change> {
        self.log.lock().unwrap().clone()
    }

    /// Node `i` is down: its resolver and proxy are not looked at until [`Observer::attach`].
    pub fn detach(&self, i: usize) {
        let mut s = self.slots.lock().unwrap();
        s[i].source = None;
    }

    /// Node `i` is up again (its daemon restarted: a new view cache).
    pub fn attach(&self, f: &Fleet, i: usize) {
        let mut s = self.slots.lock().unwrap();
        s[i].source = source_of(f, i);
    }

    pub async fn finish(self) -> Vec<Change> {
        self.stop.store(true, Ordering::Relaxed);
        let _ = self.thread.join();
        let log = self.log.lock().unwrap().clone();
        log
    }
}

/// One stretch during which a machine's resolver or proxy listed an address.
#[derive(Clone, Debug)]
pub struct Listing {
    pub machine: usize,
    pub plane: Plane,
    pub on: Instant,
    pub off: Option<Instant>,
}

pub fn listings(changes: &[Change], ip: Ipv4Addr) -> Vec<Listing> {
    let mut open: BTreeMap<(usize, Plane), usize> = BTreeMap::new();
    let mut out: Vec<Listing> = Vec::new();
    for c in changes.iter().filter(|c| c.ip == ip) {
        let key = (c.machine, c.plane);
        if c.listed {
            if !open.contains_key(&key) {
                open.insert(key, out.len());
                out.push(Listing {
                    machine: c.machine,
                    plane: c.plane,
                    on: c.at,
                    off: None,
                });
            }
        } else if let Some(i) = open.remove(&key) {
            out[i].off = Some(c.at);
        }
    }
    out
}

/// How late a withdrawal may be observed after SIGTERM and still count as before it: the observer
/// looks every millisecond and a loaded runtime may run it a few ms late, so a withdrawal that really
/// came first can be logged just after the SIGTERM call (a one-machine cluster passes its gate at
/// once, so there the two are within a millisecond of each other).
pub const LAG: Duration = Duration::from_millis(10);

/// What is wrong with SIGTERM at `sigterm` for the address whose listings these are: every
/// stretch that began by then must have ended by then.
pub fn order_violations(listings: &[Listing], sigterm: Instant) -> Vec<String> {
    let mut v = Vec::new();
    for l in listings.iter().filter(|l| l.on <= sigterm) {
        match l.off {
            None => v.push(format!(
                "machine {} {:?} still lists the address at SIGTERM",
                l.machine, l.plane
            )),
            Some(off) if off > sigterm + LAG => v.push(format!(
                "machine {} {:?} stopped listing the address {} ms AFTER SIGTERM",
                l.machine,
                l.plane,
                rel(sigterm, off)
            )),
            Some(_) => {}
        }
    }
    v
}

// ───────────────────────────── pod statuses ─────────────────────────────

#[derive(Clone, Debug)]
pub struct PodSample {
    /// When the reads began and ended: the status holds for some moment between the two.
    pub start: Instant,
    pub at: Instant,
    /// Pod id -> status, over the machines asked.
    pub status: BTreeMap<String, String>,
}

/// Reads the pods of some machines every 40 ms.
pub struct PodWatch {
    stop: Arc<AtomicBool>,
    task: tokio::task::JoinHandle<Vec<PodSample>>,
}

impl PodWatch {
    /// `clients` are asked in turn (the first that answers 200 wins); `machines` are wire ids.
    pub fn start(clients: Vec<V2>, machines: Vec<String>) -> PodWatch {
        let stop = Arc::new(AtomicBool::new(false));
        let flag = stop.clone();
        let task = tokio::spawn(async move {
            let mut out = Vec::new();
            let mut turn = 0usize;
            while !flag.load(Ordering::Relaxed) {
                turn += 1;
                let start = Instant::now();
                let mut status = BTreeMap::new();
                for m in &machines {
                    if let Some(j) =
                        get_ok(&clients, turn, &format!("/v2/machines/{m}/pods?limit=1000")).await
                    {
                        for p in j["items"].as_array().cloned().unwrap_or_default() {
                            if let (Some(id), Some(s)) = (p["id"].as_str(), p["status"].as_str()) {
                                status.insert(id.to_string(), s.to_string());
                            }
                        }
                    }
                }
                out.push(PodSample {
                    start,
                    at: Instant::now(),
                    status,
                });
                tokio::time::sleep(Duration::from_millis(40)).await;
            }
            out
        });
        PodWatch { stop, task }
    }

    pub async fn finish(self) -> Vec<PodSample> {
        self.stop.store(true, Ordering::Relaxed);
        self.task.await.expect("pod watch task")
    }
}

// ───────────────────────────── SIGTERM ─────────────────────────────

/// One `Stop` call of the fake runtime: SIGTERM of a container.
#[derive(Clone, Debug)]
pub struct Sigterm {
    pub at: Instant,
    pub machine: usize,
    pub name: String,
    pub alloc: String,
    pub generation: u64,
    pub ip: Option<Ipv4Addr>,
}

/// The `Stop` calls after call number `seq`.
pub fn sigterms(world: &FakeWorld, seq: u64) -> Vec<Sigterm> {
    // Container names repeat (`nca-<app>-main-<slot>-g<generation>` is the name of every pod of a
    // slot at a generation, on any machine, one after the other): the container a `Stop` call
    // names is the latest one of that name on that machine created before the call. Ids are
    // `fake-<machine>-<n>` with `n` rising, and `Create` calls are logged in the same order.
    let all = world.calls();
    let mut by_name: BTreeMap<(usize, String), Vec<(u64, Option<Ipv4Addr>)>> = BTreeMap::new();
    for c in world.containers() {
        let n =
            c.id.rsplit('-')
                .next()
                .and_then(|n| n.parse().ok())
                .unwrap_or(0);
        by_name
            .entry((c.machine, c.spec.name.clone()))
            .or_default()
            .push((n, c.spec.ip));
    }
    for v in by_name.values_mut() {
        v.sort();
    }
    all.iter()
        .filter(|c| c.seq > seq && c.op == Op::Stop)
        .map(|c| {
            let name = c.container.clone().unwrap_or_default();
            let created = all
                .iter()
                .filter(|x| {
                    x.op == Op::Create
                        && x.machine == c.machine
                        && x.container.as_deref() == Some(name.as_str())
                        && x.seq < c.seq
                })
                .count();
            let ip = by_name
                .get(&(c.machine, name.clone()))
                .and_then(|v| v.get(created.saturating_sub(1)))
                .and_then(|(_, ip)| *ip);
            Sigterm {
                at: c.at,
                machine: c.machine,
                ip,
                name,
                alloc: c.alloc.clone().unwrap_or_default(),
                generation: c.generation.unwrap_or(0),
            }
        })
        .collect()
}

// ───────────────────────────── one capture ─────────────────────────────

/// A pod before the command.
#[derive(Clone, Debug)]
pub struct PodRef {
    pub id: String,
    pub machine: usize,
    pub ip: Ipv4Addr,
    pub generation: u64,
    pub slot: u32,
}

/// The pods of `app` now.
pub async fn pod_refs(f: &Fleet, app: &str) -> Vec<PodRef> {
    pods_now(&f.api(), app)
        .await
        .into_iter()
        .filter_map(|p| {
            Some(PodRef {
                id: p["id"].as_str()?.to_string(),
                machine: f.idx_of(p["machine_id"].as_str()?)?,
                ip: p["addresses"][0].as_str()?.parse().ok()?,
                generation: p["generation"].as_u64()?,
                slot: slot_of(p["id"].as_str()?),
            })
        })
        .collect()
}

/// Everything observed from before a command until its pods are stopped.
pub struct Capture {
    obs: Observer,
    watch: PodWatch,
    world: Arc<FakeWorld>,
    pub before: Vec<PodRef>,
    pub seq0: u64,
    pub cmd: Instant,
    machines: Vec<usize>,
}

impl Capture {
    /// Starts the observers; `watch_clients` are the controllers the pod statuses are read from.
    pub async fn begin(f: &Fleet, app: &str, watch_clients: Vec<V2>) -> Capture {
        let before = pod_refs(f, app).await;
        let hosts: BTreeSet<usize> = before.iter().map(|p| p.machine).collect();
        let watch = PodWatch::start(watch_clients, hosts.iter().map(|i| f.id(*i)).collect());
        let obs = Observer::start(f);
        // Let the observer log what is listed now.
        tokio::time::sleep(Duration::from_millis(300)).await;
        let machines: Vec<usize> = (0..f.c.nodes.len())
            .filter(|i| f.c.nodes[*i].up())
            .collect();
        Capture {
            obs,
            watch,
            world: f.c.world.clone(),
            before,
            seq0: f.c.world.last_seq(),
            cmd: Instant::now(),
            machines,
        }
    }

    /// Call right before the command: the call log and the clock start here.
    pub fn mark(&mut self) {
        self.seq0 = self.world.last_seq();
        self.cmd = Instant::now();
    }

    /// Restricts the machines that must have been seen listing the address (a machine that is
    /// cut off is not one).
    pub fn restrict(&mut self, machines: Vec<usize>) {
        self.machines = machines;
    }

    pub fn observer(&self) -> &Observer {
        &self.obs
    }

    /// Waits until every machine of the capture lists every pod's address in its proxy (a pod
    /// the API reads as ready may not be in a machine's view yet: a machine that never listed an
    /// address has nothing to withdraw, and the order check would be vacuous for it).
    pub async fn settle(&self) {
        let (before, machines) = (self.before.clone(), self.machines.clone());
        let obs = &self.obs;
        wait_until(
            secs(30),
            "every machine's proxy lists every pod of the app",
            || async {
                let log = obs.snapshot();
                before
                    .iter()
                    .all(|p| {
                        machines.iter().all(|m| {
                            log.iter().any(|c| {
                                c.listed
                                    && c.ip == p.ip
                                    && c.machine == *m
                                    && c.plane == Plane::Proxy
                            })
                        })
                    })
                    .then_some(())
            },
        )
        .await;
    }

    /// The pods retired so far: `Stop` calls after the mark for containers of `before` pods.
    pub fn retired(&self) -> Vec<Sigterm> {
        sigterms(&self.world, self.seq0)
            .into_iter()
            .filter(|s| {
                s.ip.is_some_and(|ip| self.before.iter().any(|p| p.ip == ip))
            })
            .collect()
    }

    /// Waits until `n` pods of `before` were sent SIGTERM, then a little longer (a second SIGTERM
    /// or a late listing would show), and returns the run.
    pub async fn finish(self, n: usize, within: Duration) -> Run {
        let begun = Instant::now();
        while self.retired().len() < n {
            assert!(
                begun.elapsed() < within,
                "{n} pods of the capture were not sent SIGTERM within {within:?}: retired {:?}; every SIGTERM since the mark {:?}; pods before {:?}",
                self.retired()
                    .iter()
                    .map(|s| (s.name.clone(), s.ip))
                    .collect::<Vec<_>>(),
                sigterms(&self.world, self.seq0)
                    .iter()
                    .map(|s| (s.name.clone(), s.ip, s.machine))
                    .collect::<Vec<_>>(),
                self.before
                    .iter()
                    .map(|p| (p.id.clone(), p.ip, p.machine))
                    .collect::<Vec<_>>()
            );
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
        tokio::time::sleep(Duration::from_millis(900)).await;
        let stops = self.retired();
        let all_stops = sigterms(&self.world, self.seq0);
        let samples = self.watch.finish().await;
        let changes = self.obs.finish().await;
        Run {
            changes,
            samples,
            stops,
            all_stops,
            before: self.before,
            cmd: self.cmd,
            machines: self.machines,
        }
    }
}

pub struct Run {
    pub changes: Vec<Change>,
    pub samples: Vec<PodSample>,
    /// SIGTERM of the containers of the pods that were there before.
    pub stops: Vec<Sigterm>,
    /// Every SIGTERM after the mark.
    pub all_stops: Vec<Sigterm>,
    pub before: Vec<PodRef>,
    pub cmd: Instant,
    pub machines: Vec<usize>,
}

/// The gate of one retired pod, as it was observed.
#[derive(Clone, Debug)]
pub struct Gate {
    pub pod: String,
    pub host: usize,
    pub ip: Ipv4Addr,
    pub cmd: Instant,
    pub sigterm: Instant,
    /// Machine -> when its resolver and proxy had both dropped the address.
    pub off: BTreeMap<usize, Instant>,
    pub first_off: Option<Instant>,
    pub last_off: Option<Instant>,
    /// The first sample that read the pod as no longer ready or running.
    pub commit: Option<Instant>,
    pub violations: Vec<String>,
    /// The status of the pod in each sample between the first withdrawal and SIGTERM.
    pub between: Vec<String>,
    pub listings: Vec<Listing>,
    /// How many SIGTERMs this container got.
    pub sigterms: usize,
}

impl Gate {
    /// From the last machine's withdrawal to SIGTERM.
    pub fn wait(&self) -> Duration {
        match self.last_off {
            Some(l) if self.sigterm >= l => self.sigterm - l,
            _ => Duration::ZERO,
        }
    }

    /// From the first withdrawal to SIGTERM.
    pub fn span(&self) -> Duration {
        match self.first_off {
            Some(l) if self.sigterm >= l => self.sigterm - l,
            _ => Duration::ZERO,
        }
    }

    /// The order violations of this gate if SIGTERM had come at `t`.
    pub fn violations_at(&self, t: Instant) -> Vec<String> {
        order_violations(&self.listings, t)
    }

    pub fn line(&self, cause: &str) -> String {
        let offs: Vec<String> = self
            .off
            .iter()
            .map(|(m, t)| format!("n{m}:{:+}", rel(self.cmd, *t)))
            .collect();
        let mut by: BTreeMap<&str, usize> = BTreeMap::new();
        for s in &self.between {
            *by.entry(s.as_str()).or_default() += 1;
        }
        format!(
            "GATE cause={cause} pod={} host=n{} ip={} withdrawn_ms=[{}] sigterm_ms={:+} \
             wait_after_last_ms={} between={by:?} sigterms={} commit_read_ms={}",
            self.pod,
            self.host,
            self.ip,
            offs.join(" "),
            rel(self.cmd, self.sigterm),
            self.last_off
                .map(|l| rel(l, self.sigterm).to_string())
                .unwrap_or_else(|| "-".into()),
            self.sigterms,
            self.commit
                .map(|c| format!("{:+}", rel(self.cmd, c)))
                .unwrap_or_else(|| "-".into()),
        )
    }
}

impl Run {
    /// The run as seen without these machines (cut off from the cluster: they cannot withdraw
    /// anything and are not waited for).
    pub fn without(mut self, machines: &[usize]) -> Run {
        self.changes.retain(|c| !machines.contains(&c.machine));
        self.machines.retain(|m| !machines.contains(m));
        self
    }

    /// The first time an address that no pod of `before` has was listed by a resolver or proxy.
    pub fn first_new_listing(&self) -> Option<Instant> {
        self.changes
            .iter()
            .find(|c| c.listed && c.at > self.cmd && !self.before.iter().any(|p| p.ip == c.ip))
            .map(|c| c.at)
    }

    pub fn gates(&self) -> Vec<Gate> {
        let mut seen: BTreeMap<(usize, String), usize> = BTreeMap::new();
        for s in &self.stops {
            *seen.entry((s.machine, s.name.clone())).or_default() += 1;
        }
        let mut out = Vec::new();
        let mut done = BTreeSet::new();
        for st in &self.stops {
            if !done.insert((st.machine, st.name.clone())) {
                continue;
            }
            let ip = st.ip.expect("a retired pod has an address");
            let pod = self.before.iter().find(|p| p.ip == ip).expect("a pod");
            let ls = listings(&self.changes, ip);
            let mut off: BTreeMap<usize, Instant> = BTreeMap::new();
            for l in &ls {
                if let Some(t) = l.off {
                    let e = off.entry(l.machine).or_insert(t);
                    if t > *e {
                        *e = t;
                    }
                }
            }
            let mut violations = order_violations(&ls, st.at);
            for m in &self.machines {
                if !ls.iter().any(|l| l.machine == *m) {
                    violations.push(format!(
                        "machine {m} was never seen listing the address (no vantage)"
                    ));
                }
            }
            let first_off = off.values().min().copied();
            let last_off = off.values().max().copied();
            let commit = self
                .samples
                .iter()
                .find(|s| {
                    s.status
                        .get(&pod.id)
                        .is_some_and(|x| x != "ready" && x != "running")
                })
                .map(|s| s.at);
            let between: Vec<String> = match first_off {
                Some(fo) => self
                    .samples
                    .iter()
                    .filter(|s| {
                        s.start > fo + Duration::from_millis(60)
                            && s.at + Duration::from_millis(20) < st.at
                    })
                    .map(|s| {
                        s.status
                            .get(&pod.id)
                            .cloned()
                            .unwrap_or_else(|| "absent".into())
                    })
                    .collect(),
                None => Vec::new(),
            };
            out.push(Gate {
                pod: pod.id.clone(),
                host: pod.machine,
                ip,
                cmd: self.cmd,
                sigterm: st.at,
                off,
                first_off,
                last_off,
                commit,
                violations,
                between,
                listings: ls,
                sigterms: seen[&(st.machine, st.name.clone())],
            });
        }
        out
    }

    /// Asserts the order and the statuses of every gate of the run, prints one `GATE` line each
    /// and returns them. `statuses`: what the pod may read between the first withdrawal and
    /// SIGTERM (`draining`, or `stopped` for `apps.stop`). The negative control runs on the same
    /// recorded history: SIGTERM moved to 11 ms before the last withdrawal ([`LAG`] + 1 ms) must be refused.
    #[track_caller]
    pub fn check(&self, cause: &str, expect: usize, statuses: &[&str]) -> Vec<Gate> {
        let gates = self.gates();
        let mut covered = 0usize;
        assert_eq!(
            gates.len(),
            expect,
            "{cause}: {} pods were sent SIGTERM, expected {expect}: {:?}",
            gates.len(),
            self.all_stops
        );
        for g in &gates {
            eprintln!("{}", g.line(cause));
            assert!(
                g.violations.is_empty(),
                "{cause}: pod {} (SIGTERM {:+} ms after the command): {:?}; addresses seen by the observer: {:?}; pods before: {:?}",
                g.pod,
                rel(g.cmd, g.sigterm),
                g.violations,
                self.changes.iter().map(|c| c.ip).collect::<BTreeSet<_>>(),
                self.before
                    .iter()
                    .map(|p| (p.id.clone(), p.ip))
                    .collect::<Vec<_>>()
            );
            assert_eq!(g.sigterms, 1, "{cause}: pod {} got a second SIGTERM", g.pod);
            let last = g.last_off.expect("a withdrawal was observed");
            assert!(
                g.sigterm + LAG >= last,
                "{cause}: SIGTERM of {} is {} ms before the last machine dropped it",
                g.pod,
                rel(g.sigterm, last)
            );
            let bad: Vec<&String> = g
                .between
                .iter()
                .filter(|s| !statuses.contains(&s.as_str()))
                .collect();
            assert!(
                bad.is_empty(),
                "{cause}: pod {} read {:?} between its withdrawal and SIGTERM (want {statuses:?}); all: {:?}",
                g.pod,
                bad,
                g.between
            );
            covered += g.between.len();
            // Negative control.
            let swapped = last - LAG - Duration::from_millis(1);
            assert!(
                !g.violations_at(swapped).is_empty(),
                "{cause}: the order check accepted SIGTERM before the last withdrawal ({})",
                g.pod
            );
        }
        eprintln!("STATUS_SAMPLES cause={cause} samples_between_withdrawal_and_sigterm={covered}");
        gates
    }

    /// [`Run::check`], and at least one status sample was taken between a withdrawal and its
    /// SIGTERM (the statuses are then those asked for).
    #[track_caller]
    pub fn check_sampled(&self, cause: &str, expect: usize, statuses: &[&str]) -> Vec<Gate> {
        let gates = self.check(cause, expect, statuses);
        assert!(
            gates.iter().map(|g| g.between.len()).sum::<usize>() > 0,
            "{cause}: no status sample at all between a withdrawal and its SIGTERM"
        );
        gates
    }
}

// ───────────────────────────── statistics ─────────────────────────────

/// `(median, max)` of the waits.
pub fn median_max(waits: &mut [Duration]) -> (Duration, Duration) {
    waits.sort();
    if waits.is_empty() {
        return (Duration::ZERO, Duration::ZERO);
    }
    (waits[waits.len() / 2], waits[waits.len() - 1])
}

// ───────────────────────────── a runtime that records the grace ─────────────────────────────

/// What a [`Wrapped`] runtime saw: every `stop` with its grace, and the containers whose image
/// contains one of `ignore` take the whole grace to stop (a process that ignores SIGTERM).
pub struct Recording {
    pub stops: Mutex<Vec<(String, Duration, Instant)>>,
    pub ignore: Mutex<Vec<String>>,
}

impl Recording {
    pub fn new(ignore: &[&str]) -> Arc<Recording> {
        Arc::new(Recording {
            stops: Mutex::new(Vec::new()),
            ignore: Mutex::new(ignore.iter().map(|s| s.to_string()).collect()),
        })
    }

    /// `(container id, grace, time)` of every `stop` seen.
    pub fn calls(&self) -> Vec<(String, Duration, Instant)> {
        self.stops.lock().unwrap().clone()
    }
}

/// One node's runtime: the fake Docker of that node under the state shared by the nodes of a
/// test.
pub struct Wrapped {
    pub inner: Arc<FakeRuntime>,
    pub shared: Arc<Recording>,
}

#[async_trait]
impl ContainerRuntime for Wrapped {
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
        self.inner.pull(image, auth).await
    }
    async fn create(&self, spec: &ContainerSpec) -> Result<ContainerId> {
        self.inner.create(spec).await
    }
    async fn start(&self, id: &ContainerId) -> Result<()> {
        self.inner.start(id).await
    }
    async fn stop(&self, id: &ContainerId, grace: Duration) -> Result<()> {
        self.shared
            .stops
            .lock()
            .unwrap()
            .push((id.0.clone(), grace, Instant::now()));
        let ignores = {
            let ignore = self.shared.ignore.lock().unwrap().clone();
            self.inner
                .world
                .containers()
                .into_iter()
                .find(|c| c.id == id.0)
                .is_some_and(|c| ignore.iter().any(|p| c.spec.image.0.contains(p.as_str())))
        };
        if ignores {
            tokio::time::sleep(grace).await;
        }
        self.inner.stop(id, grace).await
    }
    async fn remove(&self, id: &ContainerId) -> Result<()> {
        self.inner.remove(id).await
    }
    async fn list(&self) -> Result<Vec<ContainerStatus>> {
        self.inner.list().await
    }
    async fn container_started(&self, container: &ContainerStatus) -> Result<bool> {
        self.inner.container_started(container).await
    }
    async fn last_start_identity(&self, container: &ContainerId) -> Result<Option<i64>> {
        self.inner.last_start_identity(container).await
    }
    async fn exec(&self, id: &ContainerId, cmd: &[String]) -> Result<ExecOutput> {
        self.inner.exec(id, cmd).await
    }
    async fn logs(&self, id: &ContainerId, query: &LogQuery) -> Result<LogLines> {
        self.inner.logs(id, query).await
    }
    async fn stats(&self, id: &ContainerId) -> Result<Usage> {
        self.inner.stats(id).await
    }
    async fn usage_counters(&self, id: &ContainerId) -> Result<Option<(u64, u64)>> {
        self.inner.usage_counters(id).await
    }
    async fn probe(&self, id: &ContainerId, ip: Ipv4Addr, check: &HealthCheck) -> bool {
        self.inner.probe(id, ip, check).await
    }
    async fn scrape_metrics(&self, id: &ContainerId, ip: Ipv4Addr, port: u16) -> Option<String> {
        self.inner.scrape_metrics(id, ip, port).await
    }
}

/// (Re)starts node `i` with its runtime wrapped in `rec` (the same fake Docker underneath); the
/// node must be down or up (it is stopped first).
pub async fn start_wrapped(f: &mut Fleet, i: usize, rec: &Arc<Recording>) {
    f.c.kill(i).await;
    let n = &f.c.nodes[i];
    let runtime = Arc::new(Wrapped {
        inner: n.rt.clone(),
        shared: rec.clone(),
    });
    let node = Node::start(n.cfg.clone(), runtime, n.net.clone(), n.proxy.clone())
        .await
        .expect("Node::start");
    f.c.nodes[i].node = Some(node);
    f.wait_local(i).await;
}
