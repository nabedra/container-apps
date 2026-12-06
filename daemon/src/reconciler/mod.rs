//! Owner: C. Plan: Architecture ("Failure handling", "Instances"), Protocol rules
//! ("Unreachable", "Release", "Secrets", "Rollback"), Tests T3, T4.
//!
//! The cluster reconciler: I/O-free, from a [`ClusterSnapshot`] and a clock to the commands
//! that move committed allocations toward the desired state. Scale down and rolling update
//! (stateful pods update in place one at a time, others surge by one, gated by readiness and
//! `depends_on`), drain, release (stop intent first), reallocation of stateless instances
//! on machines committed unreachable, `Unknown` for stateful ones.
//!
//! Also the unreachable timers: [`Unreachable`] is leader memory, reset at every term.

use crate::leader::{ContactTracker, LeaderContext, LeaderTask};
use crate::state::ClusterSnapshot;
use crate::types::*;

/// Commands for one pass: `Release`, `SetMachineState { state: Drained.. }`, events.
pub fn reconcile(snap: &ClusterSnapshot, now: Millis) -> Vec<Command> {
    todo!("C")
}

/// Rule "Unreachable": per-machine timers measured within the current term.
#[derive(Debug, Default)]
pub struct Unreachable {
    /// Term start (every timer starts here at the latest).
    pub term_start: Millis,
}

impl Unreachable {
    pub fn start_term(&mut self, now: Millis) {
        todo!("C")
    }
    /// `SetMachineState { reachable: Some(false) }` for every reachable machine with no
    /// contact for `delay` since max(term start, last contact), and `reachable: Some(true)`
    /// for every unreachable machine contacted since.
    pub fn due(
        &self,
        snap: &ClusterSnapshot,
        last_contact: &dyn Fn(MachineId) -> Option<Millis>,
        delay_ms: i64,
        now: Millis,
    ) -> Vec<Command> {
        todo!("C")
    }
}

pub struct ReconcilerTask;
pub struct UnreachableTask {
    pub timers: Unreachable,
}
