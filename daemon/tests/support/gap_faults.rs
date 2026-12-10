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
