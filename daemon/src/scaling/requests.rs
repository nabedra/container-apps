//! Public HTTP demand. Each machine replaces its entire snapshot, so neither
//! a retransmission nor several routes to the same app can increase its count.

use super::{Metrics, sleep::ACTIVITY_MAX_AGE_MS};
use crate::proxy::is_ingress;
use crate::state::ClusterSnapshot;
pub use crate::types::RequestCounts as Sample;
use crate::types::{MachineId, Millis};

impl Metrics {
    pub(crate) fn record_requests(
        &mut self,
        machine: MachineId,
        sample: Option<Sample>,
        now: Millis,
    ) {
        let Some(sample) = sample else {
            // An older daemon reported only sleep times.
            self.requests.remove(&machine);
            return;
        };
        if sample.at > now.saturating_add(ACTIVITY_MAX_AGE_MS) {
            self.requests.remove(&machine);
            return;
        }
        if self.requests.get(&machine).is_none_or(|s| sample.at > s.at) {
            self.requests.insert(machine, sample);
        }
    }
}

/// A partial count can raise the recommendation, but cannot justify a decrease.
/// A joined ingress can still be serving while draining or cut off from voters.
pub(super) fn demand(
    snap: &ClusterSnapshot,
    metrics: &Metrics,
    app: &str,
    now: Millis,
) -> Option<(u64, bool)> {
    let mut total = 0u64;
    let mut any = false;
    let mut complete = true;
    for machine in snap.machines.iter().filter(|m| m.joined && is_ingress(m)) {
        match metrics
            .requests
            .get(&machine.id)
            .filter(|s| now.saturating_sub(s.at) <= ACTIVITY_MAX_AGE_MS)
            .and_then(|s| s.open.get(app))
        {
            Some(&open) => {
                any = true;
                total = total.saturating_add(open);
            }
            None => complete = false,
        }
    }
    any.then_some((total, complete))
}
