//! Owner: D. Plan: Architecture ("Observed state"), Protocol rules ("Status reports"),
//! Contracts (`POST /peer/v1/status`).
//!
//! Machine side: [`StatusSender`] queues instance reports (persisted in `local.db`
//! `pending_report`) and posts them to a voter until acknowledged, plus the jittered full
//! resync. Voter side: [`ingest`] turns a report into `RecordStatus` / `Release { confirmed }`
//! commands (a non-leader voter forwards through `RaftHandle::propose`) and hands usage to
//! the leader's metrics.

use crate::Result;
use crate::types::*;
use tokio::sync::mpsc;

#[derive(Clone)]
pub struct StatusSender {
    tx: mpsc::UnboundedSender<InstanceReport>,
}

impl StatusSender {
    pub fn new(
        local: crate::local::LocalHandle,
    ) -> (StatusSender, mpsc::UnboundedReceiver<InstanceReport>) {
        let (tx, rx) = mpsc::unbounded_channel();
        (StatusSender { tx }, rx)
    }
    /// Queues a report; the send loop delivers it.
    pub fn report(&self, report: InstanceReport) {
        let _ = self.tx.send(report);
    }
}

/// Send loop: batches, posts to a voter, resends until acked, full resync every
/// `cfg.resync_interval` +-10 %.
pub async fn send_loop(
    ctx: super::MachineContext,
    rx: mpsc::UnboundedReceiver<InstanceReport>,
    shutdown: tokio::sync::watch::Receiver<bool>,
) {
    todo!("D")
}

/// Voter side of `POST /peer/v1/status`. `apply` ignores stale generations and repeats.
pub async fn ingest(
    raft: &crate::raft::RaftHandle,
    metrics: &std::sync::Mutex<crate::scaling::Metrics>,
    report: StatusReport,
) -> Result<StatusAck> {
    todo!("D")
}
