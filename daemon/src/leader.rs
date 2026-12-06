//! Owner: C (the runner); each task is owned by the module that defines it.
//! Plan: Architecture ("Scheduling runs on the leader"), Protocol rules ("Unreachable",
//! "Cron pass", "Events and webhooks", "Idempotency keys").
//!
//! THE LEADER TASKS SEAM. Every leader-only loop is a [`LeaderTask`] in [`leader_tasks`].
//! The runner starts them when this node becomes leader of a term and stops them when the
//! term ends, so each task starts every timer from zero in a new term (rule "Unreachable").
//! Tasks decide with I/O-free cores (snapshot + clock in, commands out) and propose through
//! [`LeaderContext::propose`], which stamps `Entry.at` and fails if the term moved on.

use crate::Result;
use crate::types::*;
use async_trait::async_trait;
use std::sync::Arc;
use std::time::Duration;

/// Shared by every leader task during one term.
#[derive(Clone)]
pub struct LeaderContext {
    pub cfg: Arc<crate::NodeConfig>,
    pub term: u64,
    pub me: MachineId,
    pub raft: crate::raft::RaftHandle,
    pub state: crate::state::StateReader,
    pub swim: crate::swim::SwimHandle,
    pub events: crate::events::EventLog,
    /// The leader's own `local.db` (webhook delivery records).
    pub local: crate::local::LocalHandle,
    /// Last contact per machine, fed by SWIM and peer calls (status, view polls).
    pub contact: Arc<ContactTracker>,
    /// Usage and custom metrics fed by status reports and `metrics_push` (autoscaler input).
    pub metrics: Arc<std::sync::Mutex<crate::scaling::Metrics>>,
}

impl LeaderContext {
    /// Stamps `at = now_ms()` and proposes as leader of `self.term`.
    pub async fn propose(&self, command: Command) -> Result<Response> {
        todo!("C")
    }
    pub async fn propose_all(&self, commands: Vec<Command>) -> Result<Vec<Response>> {
        todo!("C")
    }
}

/// In-memory last-contact times (leader memory only, never replicated). The peer API records
/// every authenticated call here; SWIM `alive` hints too.
#[derive(Default)]
pub struct ContactTracker {
    pub(crate) inner: std::sync::Mutex<std::collections::HashMap<MachineId, Millis>>,
}

impl ContactTracker {
    pub fn touch(&self, machine: MachineId, now: Millis) {
        todo!("C")
    }
    pub fn last(&self, machine: MachineId) -> Option<Millis> {
        todo!("C")
    }
    pub fn clear(&self) {
        todo!("C")
    }
}

/// One leader-only loop.
#[async_trait]
pub trait LeaderTask: Send {
    fn name(&self) -> &'static str;
    /// Tick period.
    fn interval(&self, cfg: &crate::NodeConfig) -> Duration;
    /// Called once when a term starts, before the first tick. Reset in-memory timers here.
    async fn start_term(&mut self, ctx: &LeaderContext) -> Result<()> {
        Ok(())
    }
    /// One pass. An error is logged and the task ticks again next period.
    async fn tick(&mut self, ctx: &LeaderContext) -> Result<()>;
}

/// Every leader task. Owners add theirs inside their region.
pub fn leader_tasks(cfg: &crate::NodeConfig) -> Vec<Box<dyn LeaderTask>> {
    let mut tasks: Vec<Box<dyn LeaderTask>> = Vec::new();
    // A: extend here (voter management: crate::cluster::VoterTask)
    // C: extend here (scheduler::SchedulerTask, reconciler::ReconcilerTask,
    //    reconciler::UnreachableTask, jobs::CronTask, jobs::JobTask,
    //    scaling::AutoscaleTask, scaling::CapacityTask)
    // C (c2): jobs and scaling
    tasks.push(Box::new(crate::jobs::CronTask));
    tasks.push(Box::new(crate::jobs::JobTask));
    tasks.push(Box::new(crate::scaling::AutoscaleTask::default()));
    tasks.push(Box::new(crate::scaling::CapacityTask::default()));
    // F: extend here (webhooks::DeliveryTask, events::HousekeepingTask)
    tasks
}

/// Watches `raft.leader_watch()`; for each term this node leads, builds a [`LeaderContext`],
/// calls `start_term` on every task and ticks each on its interval until the term ends.
pub async fn run(
    cfg: Arc<crate::NodeConfig>,
    raft: crate::raft::RaftHandle,
    state: crate::state::StateReader,
    swim: crate::swim::SwimHandle,
    events: crate::events::EventLog,
    local: crate::local::LocalHandle,
    contact: Arc<ContactTracker>,
    metrics: Arc<std::sync::Mutex<crate::scaling::Metrics>>,
    shutdown: tokio::sync::watch::Receiver<bool>,
) {
    todo!("C")
}
