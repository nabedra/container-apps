//! (1.2.12) What the two versions of a rollout with steps were asked, for its status and for what is
//! committed when it is over. No decision comes from it.
//!
//! Each controller adds up what the ingress machines have told it. A machine that lost power counts
//! from zero again, and a daemon that has just started has not heard of every machine yet.

use super::Metrics;
use crate::types::*;
use std::sync::{Mutex, MutexGuard};
use std::time::{Duration, Instant};

/// A machine gives up a report after this long (ms), so none arrives later (`propose_timeout`).
const LATE_MS: Millis = 10_000;
/// How long the statuses of a daemon wait for the first reports to it, all together.
const PATIENCE: Duration = Duration::from_secs(1);

/// What one ingress machine counted in one rollout.
#[derive(Debug, Default)]
pub(super) struct Count {
    /// Until it began at zero again.
    before: RolloutRequests,
    last: RolloutRequests,
    /// When it last said as much as `last`.
    pub at: Millis,
}

impl Count {
    pub fn heard(&mut self, said: RolloutRequests, at: Millis) {
        if said.new + said.old >= self.last.new + self.last.old {
            self.last = each(self.last, said, u64::max);
        } else if at.saturating_sub(self.at) > LATE_MS {
            self.before = each(self.before, self.last, u64::saturating_add);
            self.last = said;
        } else {
            // It may be an earlier report that the last one has overtaken.
            return;
        }
        self.at = at;
    }
}

fn each(a: RolloutRequests, b: RolloutRequests, f: fn(u64, u64) -> u64) -> RolloutRequests {
    RolloutRequests {
        new: f(a.new, b.new),
        new_broken: f(a.new_broken, b.new_broken),
        old: f(a.old, b.old),
        old_broken: f(a.old_broken, b.old_broken),
    }
}

impl Metrics {
    /// What both versions of the rollout `id` were asked.
    pub(crate) fn asked(&self, id: &str) -> Option<RolloutRequests> {
        let all = self
            .asked
            .get(id)?
            .values()
            .flat_map(|c| [c.before, c.last]);
        all.reduce(|a, b| each(a, b, u64::saturating_add))
    }

    /// Whether each of `ingress` has said since the start of this daemon what it counts, or the
    /// first status that asked for it has waited long enough. From then on none waits again.
    fn all_told(&mut self, ingress: &[MachineId]) -> bool {
        let first = *self.first_asked.get_or_insert_with(Instant::now);
        self.all_told |=
            first.elapsed() >= PATIENCE || ingress.iter().all(|m| self.trials.contains_key(m));
        self.all_told
    }
}

fn lock(metrics: &Mutex<Metrics>) -> MutexGuard<'_, Metrics> {
    metrics.lock().unwrap_or_else(|e| e.into_inner())
}

/// [`Metrics::asked`], on a daemon that has just started not before each of `ingress`, the
/// machines that count and are not down, has told it once. They do so each second.
pub(crate) async fn told(
    metrics: &Mutex<Metrics>,
    id: &str,
    ingress: &[MachineId],
) -> Option<RolloutRequests> {
    while !ingress.is_empty() && !lock(metrics).all_told(ingress) {
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
    lock(metrics).asked(id)
}
