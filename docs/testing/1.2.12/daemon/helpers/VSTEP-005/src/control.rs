//! The rule of 1.2.6 with a simulated clock. `build.rs` takes its text from the daemon's source.
//! Here is only what that text names: the same fields, a clock that is set, and nobody to tell.

use std::sync::atomic::{AtomicBool, AtomicU64, Ordering::Relaxed};
use std::sync::{Mutex, MutexGuard};

pub const TEXT: &str = include_str!(concat!(env!("OUT_DIR"), "/rule_of_1_2_6.rs"));
include!(concat!(env!("OUT_DIR"), "/rule_of_1_2_6.rs"));

mod clock {
    use std::cell::Cell;
    thread_local!(static NOW: Cell<u64> = const { Cell::new(0) });

    pub fn now() -> u64 {
        NOW.get()
    }

    pub fn set(now: u64) {
        NOW.set(now);
    }
}

/// How a request broke. The rule does not look at it.
struct Broke;

#[derive(Default)]
struct News;

impl News {
    fn notify_one(&self) {}
}

#[derive(Default)]
struct Tally {
    asked: u64,
    broken: u64,
    skipped: (u64, u64),
    before: (u64, u64),
    old_skipped: (u64, u64),
    slots: [(u64, u64, u64); (CAREFUL / SLOT) as usize],
}

impl Tally {
    fn broke(&mut self, _: Broke) {}
}

#[derive(Default)]
pub struct Trial {
    answered: AtomicBool,
    failed: AtomicBool,
    old_asked: AtomicU64,
    old_broken: AtomicU64,
    tally: Mutex<Tally>,
    news: News,
}

impl Trial {
    /// `before`: asked and broken at the version before, in the minute before the rollout.
    pub fn new(before: (u64, u64)) -> Self {
        let trial = Trial::default();
        lock(&trial.tally).before = before;
        trial
    }

    fn fail(&self, _: &Tally) {
        self.failed.store(true, Relaxed);
    }

    /// As `Asked::count` in the daemon. Whether the new version has to go.
    pub fn count(&self, new: bool, broke: bool, now: u64) -> bool {
        if new {
            clock::set(now);
            self.counted(broke.then_some(Broke));
        } else {
            self.old_asked.fetch_add(1, Relaxed);
            self.old_broken.fetch_add(u64::from(broke), Relaxed);
        }
        self.failed.load(Relaxed)
    }

    pub fn counts(&self) -> [u64; 4] {
        let tally = lock(&self.tally);
        let old = self.old();
        [tally.asked, tally.broken, old.0, old.1]
    }
}
