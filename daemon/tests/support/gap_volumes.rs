//! Helpers of `gap_volumes.rs` (gap tests of the volumes, usage, costs, handlers and machine
//! autoscaling launch blockers, slice u4). Included by that file with
//! `#[path = "support/gap_volumes.rs"] mod gv;` next to the support modules it builds on
//! (`mach`, `vol`, `uh`, `cap`, `hh`, `cw`).
//!
//! Test ids: this file owns ids 240-247 (lane `n` is `240 + n`). The fleets of the existing
//! helpers (`vol::vfleet`, `uh::fleet`, `hh::fleet`) set their own first id (110, 126, 118) before
//! they take a lane; the copies here set 240, so a gap test never shares an address range with a
//! test file that runs at the same time. Every fleet of this file goes through [`first`].

#![allow(dead_code, unused_imports)]

use crate::cap::{self, Timing};
use crate::mach::{self, Fleet, Spec};
use crate::support::cluster::LONG;
use crate::support::v2::*;
use crate::support::wait_until;
use crate::uh;
use crate::vol::{self, V, W};
use nabedra_container_apps::NodeConfig;
use nabedra_container_apps::types::ReserveRequest;
use serde_json::{Value, json};
use std::time::Duration;

/// Test id of lane 0 (lane `n` is `GAP_FIRST + n`, `n < LANES`).
pub const GAP_FIRST: u8 = 240;
pub const LANES: usize = 8;

/// Makes the lanes of the next fleet 240..=247.
pub fn first() {
    mach::set_first_id(GAP_FIRST);
}

/// Whether the final campaign's counts are asked for (`NCA_FULL=1`, decision 58c). Every seeded or
/// repeated test of this file runs the count of its record when this is true and a smaller one
/// otherwise.
pub fn full() -> bool {
    std::env::var("NCA_FULL").is_ok_and(|v| v == "1")
}

/// `default` normally, `full_n` under `NCA_FULL=1`.
pub fn count(default: usize, full_n: usize) -> usize {
    if full() { full_n } else { default }
}

pub fn secs(n: u64) -> Duration {
    Duration::from_secs(n)
}

pub async fn nap(ms: u64) {
    tokio::time::sleep(Duration::from_millis(ms)).await;
}

// ───────────────────────────── volume fleets ─────────────────────────────

/// The daemon timings a volume gap test sets. `None` leaves the product's own default (5 minutes
/// for `idle_detach` and `force_detach`, 10 minutes for `repeat`, 30 s for `grace`, ...).
#[derive(Clone, Copy, Debug, Default)]
pub struct GTune {
    pub repeat: Option<Duration>,
    pub idle_detach: Option<Duration>,
    pub force_detach: Option<Duration>,
    pub grace: Option<Duration>,
    pub idle_after: Option<Duration>,
    pub capacity_repeat: Option<Duration>,
    /// `usage_settle` of every node (1 s when `None`; 5 minutes in production).
    pub settle: Option<Duration>,
    /// `reschedule_delay` of every node (the harness's 2 s when `None`; 60 s in production).
    pub reschedule: Option<Duration>,
}

impl GTune {
    /// A usage settle of `ms` milliseconds on every node.
    pub fn settle_ms(mut self, ms: u64) -> GTune {
        self.settle = Some(Duration::from_millis(ms));
        self
    }
    /// A reschedule delay of `ms` milliseconds on every node.
    pub fn reschedule_ms(mut self, ms: u64) -> GTune {
        self.reschedule = Some(Duration::from_millis(ms));
        self
    }

    /// Nothing fires inside a test: the volume and shortage timers are ten minutes.
    pub fn quiet() -> GTune {
        let t = Some(Duration::from_secs(600));
        GTune {
            repeat: t,
            idle_detach: t,
            force_detach: t,
            grace: t,
            idle_after: None,
            capacity_repeat: None,
            settle: None,
            reschedule: None,
        }
    }
    pub fn grace(mut self, s: u64) -> GTune {
        self.grace = Some(secs(s));
        self
    }
    pub fn idle(mut self, s: u64) -> GTune {
        self.idle_detach = Some(secs(s));
        self
    }
    pub fn idle_after(mut self, s: u64) -> GTune {
        self.idle_after = Some(secs(s));
        self
    }
    pub fn repeat(mut self, s: u64) -> GTune {
        self.repeat = Some(secs(s));
        self
    }
    pub fn capacity_repeat(mut self, s: u64) -> GTune {
        self.capacity_repeat = Some(secs(s));
        self
    }
    /// Every timer at the product's default.
    pub fn product_defaults() -> GTune {
        GTune::default()
    }
}

/// A worker with an exact size, in `zone`, with cloud instance id `instance`.
pub fn wz(zone: &str, instance: &str, cpu: f64, mem_mib: u64, disk_gib: u64) -> W {
    W {
        spec: Spec::exact(cpu, mem_mib, disk_gib).zone(zone),
        instance: instance.to_string(),
    }
}

/// `vol::vfleet` with ids 240-247 and optional timings (a copy: the original sets its own ids).
pub async fn gvfleet(lane_no: usize, controllers: usize, workers: Vec<W>, t: GTune) -> V {
    gvfleet_with(lane_no, controllers, workers, t, None).await
}

/// [`gvfleet`] with a node configuration hook applied to every node before it starts (for
/// example `cw::hooks`, so the daemon trusts the test's webhook receiver).
pub async fn gvfleet_with(
    lane_no: usize,
    controllers: usize,
    workers: Vec<W>,
    t: GTune,
    tweak: Option<fn(&mut NodeConfig)>,
) -> V {
    assert!(
        lane_no < LANES,
        "lane {lane_no}: the gap tests have ids 240-247"
    );
    first();
    let mut specs = vec![vol::ctl(); controllers];
    specs.extend(workers.iter().map(|w| w.spec.clone()));
    let mut f = Fleet::empty(lane_no, specs.len(), true).await;
    let fake = f.c.tmp.path().join("fake-disks");
    for n in f.c.nodes.iter_mut() {
        n.cfg.fake_block_devices = Some(fake.clone());
        if let Some(d) = t.repeat {
            n.cfg.volume_repeat = d;
        }
        if let Some(d) = t.idle_detach {
            n.cfg.volume_idle_detach = d;
        }
        if let Some(d) = t.force_detach {
            n.cfg.volume_force_detach = d;
        }
        if let Some(d) = t.grace {
            n.cfg.capacity_grace = d;
        }
        if let Some(d) = t.idle_after {
            n.cfg.idle_after = d;
        }
        if let Some(d) = t.capacity_repeat {
            n.cfg.capacity_repeat = d;
        }
        // A worker reports its usage every second (5 minutes in production).
        n.cfg.usage_settle = t.settle.unwrap_or(Duration::from_secs(1));
        if let Some(d) = t.reschedule {
            n.cfg.reschedule_delay = d;
        }
        if let Some(tw) = tweak {
            tw(&mut n.cfg);
        }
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
            vol::inject_instance(&f, i, s, &workers[i - controllers].instance).await;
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
    // The shortage and idle clocks are committed cluster settings after the first leader's term;
    // commit the ones this test shortened so a new leader keeps them.
    if let Some(d) = t.idle_after {
        cap::set_config(&f, "idle_after", d.as_millis() as u64).await;
    }
    if let Some(d) = t.grace {
        cap::set_config(&f, "capacity_grace", d.as_millis() as u64).await;
    }
    if let Some(d) = t.capacity_repeat {
        cap::set_config(&f, "capacity_repeat", d.as_millis() as u64).await;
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

// ───────────────────────────── usage fleets ─────────────────────────────

/// `uh::fleet` with ids 240-247 (a copy: the original sets 126 and takes lanes 0..=5).
pub async fn ufleet(lane_no: usize, specs: Vec<Spec>, controllers: usize, cfg: uh::Cfg) -> Fleet {
    assert!(
        lane_no < LANES,
        "lane {lane_no}: the gap tests have ids 240-247"
    );
    first();
    let n = specs.len();
    let mut f = Fleet::empty(lane_no, n, true).await;
    let fake = f.c.tmp.path().join("fake-disks");
    for i in 0..n {
        let c = &mut f.c.nodes[i].cfg;
        if cfg.fake_disks {
            c.fake_block_devices = Some(fake.clone());
        }
        if let Some(s) = cfg.idle_detach_s {
            c.volume_idle_detach = Duration::from_secs(s);
        }
        c.usage_settle = Duration::from_millis(cfg.settle_ms.unwrap_or(1_000));
        if let Some(r) = cfg.retention {
            c.usage_retention_days = r;
        }
        if let Some(o) = cfg.offset_ms {
            c.usage_clock_offset_ms = o;
        }
        if let Some((_, ms)) = cfg.node_settle_ms.iter().find(|(k, _)| *k == i) {
            c.usage_settle = Duration::from_millis(*ms);
        }
        if let Some(s) = cfg.snapshot {
            c.snapshot_logs_since_last = s;
        }
    }
    f.init0(ReserveRequest::default()).await;
    for i in 1..controllers {
        if !cfg.late.contains(&i) {
            f.join_controller(i, ReserveRequest::default()).await;
        }
    }
    if controllers >= 3 && cfg.late.is_empty() {
        f.c.wait_voters(3).await;
    }
    for i in controllers..n {
        if !cfg.late.contains(&i) {
            f.join_worker(i, ReserveRequest::default()).await;
        }
    }
    for (i, s) in specs.iter().enumerate() {
        if !cfg.late.contains(&i) {
            f.inject(i, s).await;
        }
    }
    for (i, s) in specs.iter().enumerate() {
        if !cfg.late.contains(&i) {
            f.wait_applied(i, s).await;
        }
    }
    f
}

// ───────────────────────────── handler fleets ─────────────────────────────

/// `hh::fleet_with_spare` with ids 240-247 and a node configuration hook: three controllers of
/// `ctl`, then `workers`, then `spare` nodes that exist but have not joined. `tweak` is applied
/// to every node's configuration before it starts (for example `cw::hooks`).
pub async fn hfleet(
    lane_no: usize,
    ctl: Spec,
    workers: Vec<Spec>,
    spare: usize,
    t: Timing,
    tweak: Option<fn(&mut NodeConfig)>,
) -> Fleet {
    assert!(
        lane_no < LANES,
        "lane {lane_no}: the gap tests have ids 240-247"
    );
    crate::hh::capture_logs();
    first();
    let mut specs = vec![ctl; 3];
    specs.extend(workers);
    let mut f = Fleet::empty(lane_no, specs.len() + spare, true).await;
    for n in f.c.nodes.iter_mut() {
        n.cfg.capacity_grace = t.grace;
        n.cfg.capacity_repeat = t.repeat;
        n.cfg.idle_after = t.idle;
        if let Some(tw) = tweak {
            tw(&mut n.cfg);
        }
    }
    f.init0(ReserveRequest::default()).await;
    f.join_controller(1, ReserveRequest::default()).await;
    f.join_controller(2, ReserveRequest::default()).await;
    f.c.wait_voters(3).await;
    cap::set_config(&f, "idle_after", 600_000).await;
    for i in 3..specs.len() {
        f.join_worker(i, ReserveRequest::default()).await;
    }
    f.inject_all(&specs, 0).await;
    cap::apply_timing(&f, t).await;
    f
}

// ───────────────────────────── small readers ─────────────────────────────

/// The sorted addresses `<app>.internal` has in node `i`'s resolver table (`None`: no name).
pub fn dns(f: &Fleet, i: usize, app: &str) -> Option<Vec<String>> {
    let view = f.c.nodes[i].cluster().view.current()?;
    let table = nabedra_container_apps::net::dns::table_from_view(&view);
    table.records.get(&format!("{app}.internal")).map(|v| {
        let mut ips: Vec<String> = v.iter().map(|ip| ip.to_string()).collect();
        ips.sort();
        ips
    })
}

/// The resolver table of every node that has a view: (node index, the sorted addresses
/// `<app>.internal` has there, `None` when the table has no such name).
pub fn dns_views(f: &Fleet, app: &str) -> Vec<(usize, Option<Vec<String>>)> {
    (0..f.c.nodes.len())
        .filter(|i| f.c.nodes[*i].up())
        .filter_map(|i| {
            dns(f, i, app)
                .map(|d| (i, Some(d)))
                .or_else(|| f.c.nodes[i].cluster().view.current().map(|_| (i, None)))
        })
        .collect()
}

/// The commit timestamp (ms) of an event.
pub fn ts(e: &Value) -> i64 {
    e["timestamp"].as_i64().expect("event timestamp")
}

/// The id of an event.
pub fn eid(e: &Value) -> u64 {
    e["id"].as_u64().expect("event id")
}

/// The id of the first event of `ty` whose `data.pod_id` is `pod` (if it happened).
pub async fn pod_event_id(api: &V2, ty: &str, pod: &str) -> Option<u64> {
    api.events_after(0, &[ty])
        .await
        .iter()
        .find(|e| e["data"]["pod_id"] == json!(pod))
        .map(eid)
}

/// The id of the newest event of any type (0 when there is none).
pub async fn last_event_id(api: &V2) -> u64 {
    api.events_after(0, &[]).await.last().map(eid).unwrap_or(0)
}

/// Every file under `dir` as (relative path, bytes), sorted: what "unchanged" is compared on.
pub fn dir_digest(dir: &std::path::Path) -> Vec<(String, Vec<u8>)> {
    fn walk(root: &std::path::Path, at: &std::path::Path, out: &mut Vec<(String, Vec<u8>)>) {
        let Ok(rd) = std::fs::read_dir(at) else {
            return;
        };
        for e in rd.flatten() {
            let p = e.path();
            if p.is_dir() {
                walk(root, &p, out);
            } else if let Ok(b) = std::fs::read(&p) {
                out.push((p.strip_prefix(root).unwrap_or(&p).display().to_string(), b));
            }
        }
    }
    let mut out = Vec::new();
    walk(dir, dir, &mut out);
    out.sort();
    out
}

/// `disk_mib_ms` of every volume now (group `volume`), with the wall time of the read.
pub async fn volume_totals(api: &V2) -> (i64, std::collections::BTreeMap<String, u64>) {
    let rows = uh::usage(api, "volume", &[]).await;
    let totals = rows
        .iter()
        .filter_map(|r| {
            r["group"]["volume"]
                .as_str()
                .map(|v| (v.to_string(), uh::qty(r)[7]))
        })
        .collect();
    (vol::now_ms(), totals)
}

/// Two reads of the volume totals `window_ms` apart.
pub struct VWindow {
    pub t0: i64,
    pub m0: std::collections::BTreeMap<String, u64>,
    pub t1: i64,
    pub m1: std::collections::BTreeMap<String, u64>,
}

pub async fn volume_window(api: &V2, window_ms: u64) -> VWindow {
    let (t0, m0) = volume_totals(api).await;
    nap(window_ms).await;
    let (t1, m1) = volume_totals(api).await;
    VWindow { t0, m0, t1, m1 }
}

impl VWindow {
    pub fn delta(&self, name: &str) -> u64 {
        let a = self.m0.get(name).copied().unwrap_or(0);
        let b = self.m1.get(name).copied().unwrap_or(0);
        b.saturating_sub(a)
    }
    /// MiB per millisecond `name` accrued over the window.
    pub fn rate(&self, name: &str) -> f64 {
        self.delta(name) as f64 / (self.t1 - self.t0).max(1) as f64
    }
}

/// A deterministic pseudo-random generator (a seed in, the same stream out).
pub struct Seeded(pub u64);

impl Seeded {
    pub fn next(&mut self) -> u64 {
        self.0 = self
            .0
            .wrapping_mul(6_364_136_223_846_793_005)
            .wrapping_add(1_442_695_040_888_963_407);
        self.0 >> 33
    }
    /// A value in `lo..=hi`.
    pub fn between(&mut self, lo: u64, hi: u64) -> u64 {
        lo + self.next() % (hi - lo + 1)
    }
}

// ───────────────────────────── the charge as a time series (COR-321) ─────────────────────────────

/// `disk_mib_ms` of one volume, read every 200 ms through `api` (a controller that stays up) by a
/// background task: (wall ms, MiB-ms).
pub struct Series {
    pub points: std::sync::Arc<std::sync::Mutex<Vec<(i64, u64)>>>,
    stop: std::sync::Arc<std::sync::atomic::AtomicBool>,
    task: tokio::task::JoinHandle<()>,
}

impl Series {
    pub fn start(api: V2, volume: &str) -> Series {
        let points = std::sync::Arc::new(std::sync::Mutex::new(Vec::new()));
        let stop = std::sync::Arc::new(std::sync::atomic::AtomicBool::new(false));
        let (p, s, name) = (points.clone(), stop.clone(), volume.to_string());
        let task = tokio::spawn(async move {
            while !s.load(std::sync::atomic::Ordering::SeqCst) {
                let (t, m) = volume_totals(&api).await;
                if let Some(v) = m.get(&name) {
                    p.lock().unwrap().push((t, *v));
                }
                tokio::time::sleep(Duration::from_millis(200)).await;
            }
        });
        Series { points, stop, task }
    }

    pub fn now(&self) -> Vec<(i64, u64)> {
        self.points.lock().unwrap().clone()
    }

    /// The total at or just after wall time `t` (the last point when `t` is later).
    pub fn at(&self, t: i64) -> Option<u64> {
        let p = self.now();
        p.iter()
            .find(|(pt, _)| *pt >= t)
            .or(p.last())
            .map(|(_, v)| *v)
    }

    pub async fn finish(self) -> Vec<(i64, u64)> {
        self.stop.store(true, std::sync::atomic::Ordering::SeqCst);
        let _ = self.task.await;
        let v = self.points.lock().unwrap().clone();
        v
    }
}

/// MiB per millisecond the series accrued between wall times `a` and `b`.
pub fn series_rate(p: &[(i64, u64)], a: i64, b: i64) -> Option<f64> {
    let first = p.iter().find(|(t, _)| *t >= a)?;
    let last = p.iter().rev().find(|(t, _)| *t <= b)?;
    (last.0 > first.0).then(|| (last.1 as f64 - first.1 as f64) / (last.0 - first.0) as f64)
}

/// Whether `rate` is `mib` MiB per ms within 25 % and half a MiB (a measured volume is counted in
/// 4 KiB blocks, and each read sees the commit of the last settle).
pub fn near_rate(rate: f64, mib: f64) -> bool {
    rate >= mib * 0.75 - 0.5 && rate <= mib * 1.25 + 0.5
}

/// Waits until `name` accrues `mib` MiB per ms over a 3 s window (reads every 250 ms); returns the
/// wall time at which the window ended. Panics with the last rates when `limit_s` passes.
pub async fn wait_rate(api: &V2, name: &str, mib: f64, limit_s: u64) -> i64 {
    let start = std::time::Instant::now();
    let mut reads: Vec<(i64, u64)> = Vec::new();
    let mut last = Vec::new();
    while start.elapsed() < secs(limit_s) {
        let (t, m) = volume_totals(api).await;
        if let Some(v) = m.get(name) {
            reads.push((t, *v));
            if let Some(old) = reads.iter().rev().find(|(pt, _)| t - *pt >= 3_000) {
                let rate = (*v as f64 - old.1 as f64) / (t - old.0) as f64;
                last.push(rate);
                if near_rate(rate, mib) {
                    return t;
                }
            }
        }
        nap(250).await;
    }
    let tail: Vec<f64> = last.iter().rev().take(6).rev().copied().collect();
    panic!("{name} never accrued {mib} MiB per ms within {limit_s} s; last windows: {tail:?}");
}
