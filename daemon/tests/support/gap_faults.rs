//! Helpers of `gap_faults.rs`: tests that close the gaps between the pass criteria of the
//! fault-tolerance, idempotency, recovery, resource-management and security launch-blocker
//! records and the tests that already exist (DECISIONS 51: gap tests live in new files).
//!
//! Included by `gap_faults.rs` with `#[path = "support/gap_faults.rs"] mod gf;` next to the
//! modules whose fleets the tests reuse (`cap`, `mach`, `vol`, `uh`, `asc`, `hh`).

#![allow(dead_code)]

use crate::support::rng::Rng;
use std::sync::OnceLock;
use std::time::Duration;
use tokio::sync::{Semaphore, SemaphorePermit};

/// Timing tests are sensitive to load: at most this many of this file's clusters run at once.
const PERMITS: usize = 2;

static SEM: OnceLock<Semaphore> = OnceLock::new();

/// The right to run one of this file's clusters.
pub async fn serial() -> SemaphorePermit<'static> {
    SEM.get_or_init(|| Semaphore::new(PERMITS))
        .acquire()
        .await
        .expect("the semaphore is never closed")
}

pub fn secs(n: u64) -> Duration {
    Duration::from_secs(n)
}

pub fn ms(n: u64) -> Duration {
    Duration::from_millis(n)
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

/// The runs (1-based) of part `k` of `parts` of a repeated test that makes `default_total` runs
/// normally and `full_total` under `NCA_FULL=1`. Normally everything runs in part 0 and the other
/// parts are empty; under `NCA_FULL=1` the runs are shared out evenly, so the parts can run as
/// parallel jobs.
pub fn part_runs(default_total: usize, full_total: usize, parts: usize, k: usize) -> Vec<usize> {
    if !full() {
        return if k == 0 {
            (1..=default_total).collect()
        } else {
            Vec::new()
        };
    }
    let (lo, hi) = (full_total * k / parts, full_total * (k + 1) / parts);
    (lo + 1..=hi).collect()
}

/// [`crate::vol::vfleet`] whose daemons also trust the test CA of the webhook receivers and may
/// deliver to their loopback ports (`cw::hooks`): a fleet with fake block devices (so a volume
/// can attach and detach) and a webhook receiver in one test (SEC-301). Log capture is on.
pub async fn hook_vfleet(
    lane_no: usize,
    controllers: usize,
    workers: Vec<crate::vol::W>,
    tune: crate::vol::Tune,
) -> crate::vol::V {
    tweaked_vfleet(lane_no, controllers, workers, tune, |cfg| {
        crate::cw::hooks(cfg)
    })
    .await
}

/// [`hook_vfleet`] with `tweak` in place of the webhook hooks: `tweak` is applied to the
/// configuration of every node before it starts (FT-304 sets `reschedule_delay` through it).
pub async fn tweaked_vfleet(
    lane_no: usize,
    controllers: usize,
    workers: Vec<crate::vol::W>,
    tune: crate::vol::Tune,
    tweak: impl Fn(&mut nabedra_container_apps::NodeConfig),
) -> crate::vol::V {
    use crate::mach::{Fleet, set_first_id};
    use crate::vol::{FIRST_ID, LANES, V, ctl, inject_instance};
    use nabedra_container_apps::types::ReserveRequest;
    assert!(lane_no < LANES, "lane {lane_no}: volumes have ids 110-117");
    crate::hh::capture_logs();
    set_first_id(FIRST_ID);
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
        tweak(&mut n.cfg);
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
        crate::support::wait_until(
            crate::support::cluster::LONG,
            &format!("machine {id} shows its instance id"),
            || {
                let (api, id, want) = (api.clone(), id.clone(), w.instance.clone());
                async move {
                    let r = api.get(&format!("/v2/machines/{id}")).await;
                    (r.status == 200 && r.json["instance_id"] == serde_json::json!(want))
                        .then_some(())
                }
            },
        )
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

/// The seeds a seeded test runs, logged so a failure names the one to repeat.
pub fn seeds(base: u64, n: usize) -> Vec<u64> {
    let v: Vec<u64> = (0..n as u64).map(|i| base + i * 7919).collect();
    eprintln!("seeds {v:?}");
    v
}

/// A random duration in `[lo, hi)` milliseconds.
pub fn jitter(rng: &mut Rng, lo: u64, hi: u64) -> Duration {
    Duration::from_millis(lo + rng.below(hi - lo))
}

// ───────────────────────────── count watchers (FT-301) ─────────────────────────────

use crate::support::v2::V2;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Instant;

/// The values `desired_pods` of one app took, with the instant each was first seen.
pub type Changes = Arc<Mutex<Vec<(Instant, u64)>>>;

/// Polls `desired_pods` of `app` every 50 ms through the first node of `apis` that is not
/// flagged down (a flag is set before a node is cut and cleared when it is whole again) and
/// records every change.
pub struct Poller {
    pub changes: Changes,
    stop: Arc<AtomicBool>,
    task: tokio::task::JoinHandle<()>,
}

impl Poller {
    pub fn start(apis: Vec<V2>, down: Arc<Vec<AtomicBool>>, app: &str) -> Poller {
        let changes: Changes = Arc::new(Mutex::new(Vec::new()));
        let stop = Arc::new(AtomicBool::new(false));
        let (c, s, app) = (changes.clone(), stop.clone(), app.to_string());
        let task = tokio::spawn(async move {
            while !s.load(Ordering::SeqCst) {
                for (i, api) in apis.iter().enumerate() {
                    if down[i].load(Ordering::SeqCst) {
                        continue;
                    }
                    let r = api.app_status(&app).await;
                    if r.status != 200 {
                        continue;
                    }
                    if let Some(n) = r.json["desired_pods"].as_u64() {
                        let mut g = c.lock().unwrap();
                        if g.last().map(|p| p.1) != Some(n) {
                            g.push((Instant::now(), n));
                        }
                    }
                    break;
                }
                tokio::time::sleep(Duration::from_millis(50)).await;
            }
        });
        Poller {
            changes,
            stop,
            task,
        }
    }

    pub fn seen(&self) -> Vec<(Instant, u64)> {
        self.changes.lock().unwrap().clone()
    }

    pub async fn finish(self) -> Vec<(Instant, u64)> {
        self.stop.store(true, Ordering::SeqCst);
        let _ = self.task.await;
        let v = self.changes.lock().unwrap().clone();
        v
    }
}

/// Every change after the first that came sooner than its direction's cooldown after the one
/// before it (less `slack`): up = `up_ms`, down = `down_ms`.
pub fn cooldown_violations(
    changes: &[(Instant, u64)],
    up_ms: u64,
    down_ms: u64,
    slack: Duration,
) -> Vec<String> {
    let mut out = Vec::new();
    // The first value seen is the count the app started with, not a change of the autoscaler:
    // the first change of an app is never delayed.
    for w in changes.windows(2).skip(1) {
        let gap = w[1].0.duration_since(w[0].0);
        let need = Duration::from_millis(if w[1].1 > w[0].1 { up_ms } else { down_ms });
        if gap + slack < need {
            out.push(format!(
                "{} -> {} after {:?}, the cooldown is {:?}",
                w[0].1, w[1].1, gap, need
            ));
        }
    }
    out
}

/// (ups, downs) among the changes.
pub fn directions(changes: &[(Instant, u64)]) -> (usize, usize) {
    let mut ups = 0;
    let mut downs = 0;
    for w in changes.windows(2) {
        if w[1].1 > w[0].1 {
            ups += 1;
        } else {
            downs += 1;
        }
    }
    (ups, downs)
}

// ───────────────────────────── usage history oracle (FT-306, FT-307) ─────────────────────────────

use crate::uh::{Life, TOL_MS, qty};
use serde_json::Value;

/// The row of one app against its placement history: `pod_ms` within `TOL_MS + slack_ms` per pod
/// of the sum of the time from placement to stop, reserved CPU and memory the pod's request times
/// the metered milliseconds. Returns the row's quantities.
#[track_caller]
pub fn check_history(
    row: Option<&Value>,
    ls: &[&Life],
    cpu: f64,
    mib: u64,
    slack_ms: i64,
    what: &str,
) -> [u64; 8] {
    let row = row.unwrap_or_else(|| panic!("{what}: no usage row (lives: {ls:?})"));
    let q = qty(row);
    let span: i64 = ls
        .iter()
        .map(|l| l.stopped.expect("stopped") - l.placed)
        .sum();
    let n = ls.len() as i64;
    let tol = n * (TOL_MS + slack_ms);
    let got = q[0] as i64;
    assert!(
        (got - span).abs() <= tol,
        "{what}: pod_ms {got} against {span} ms of placement history (tolerance {tol}); lives {ls:?}; row {row}"
    );
    let cpu_exact = (got as f64 * cpu).round() as i64;
    assert!(
        (q[1] as i64 - cpu_exact).abs() <= 2 * n + 2,
        "{what}: reserved CPU {} is not {cpu} x {got} ms = {cpu_exact} core-ms; row {row}",
        q[1]
    );
    let mem_exact = got * mib as i64;
    assert!(
        (q[4] as i64 - mem_exact).abs() <= 3 * n + 3,
        "{what}: reserved memory {} is not {mib} MiB x {got} ms = {mem_exact} MiB-ms; row {row}",
        q[4]
    );
    q
}
