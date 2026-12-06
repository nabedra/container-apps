//! Owner: D. Plan: Architecture ("long-polls any voter for its view"), Contracts
//! (`GET /peer/v1/view?machine=&cursor=`), Protocol rules ("Boot fencing").
//!
//! Both sides of the view: [`build_delta`] runs on a voter (the API mounts it), and
//! [`ViewCache`] / [`sync`] run on every machine, caching the view in `local.db` so
//! workloads keep running while voters are unreachable.

use crate::Result;
use crate::types::*;
use std::sync::Arc;
use tokio::sync::watch;

/// Voter side: the delta for `machine` from `cursor` (0 or too old: a full view). Waits up
/// to `timeout` for `state.changes()` to pass `cursor` before answering with an empty delta.
/// A removed machine gets `gone`.
pub async fn build_delta(
    state: &crate::state::StateReader,
    machine: MachineId,
    cursor: LogIndex,
    timeout: std::time::Duration,
) -> Result<ViewDelta> {
    todo!("D")
}

/// The full view for `machine` (also used by tests).
pub fn build_view(state: &crate::state::StateReader, machine: MachineId) -> Result<View> {
    todo!("D")
}

/// Applies a delta to a cached view.
pub fn merge(view: &mut View, delta: ViewDelta) {
    todo!("D")
}

/// The current view, shared by the machine reconciler, DNS, policy and proxy feeders.
#[derive(Clone)]
pub struct ViewCache {
    rx: watch::Receiver<Option<Arc<View>>>,
    tx: Arc<watch::Sender<Option<Arc<View>>>>,
}

impl ViewCache {
    /// Loads the cached view from `local.db` (may be `None` on first boot).
    pub fn load(local: &crate::local::LocalHandle) -> Result<ViewCache> {
        todo!("D")
    }
    pub fn current(&self) -> Option<Arc<View>> {
        self.rx.borrow().clone()
    }
    pub fn subscribe(&self) -> watch::Receiver<Option<Arc<View>>> {
        self.rx.clone()
    }
    /// True once a voter answered since this boot (stateful starts wait for it).
    pub fn confirmed(&self) -> bool {
        todo!("D")
    }
}

/// Long-poll loop against the voters listed in `local.db` (any voter, rotating on error).
/// Persists each merged view, then publishes it. On `gone`: removes every `nca` container
/// and stops the daemon (rule "Boot fencing").
pub async fn sync(ctx: super::MachineContext, shutdown: watch::Receiver<bool>) {
    todo!("D")
}
