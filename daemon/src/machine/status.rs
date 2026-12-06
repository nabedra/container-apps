//! Owner: D. Plan: Architecture ("Observed state"), Protocol rules ("Status reports"),
//! Contracts (`POST /peer/v1/status`).
//!
//! Machine side: [`StatusSender`] queues instance reports (persisted in `local.db`
//! `pending_report`) and posts them to a voter until acknowledged, plus the jittered full
//! resync. Voter side: [`ingest`] turns a report into `RecordStatus` / `Release { confirmed }`
//! commands (a non-leader voter forwards through `RaftHandle::propose`) and hands usage to
//! the leader's metrics.
//!
//! The queue holds at most one report per instance (the latest wins), so it is bounded by
//! the number of instances on the machine.

use crate::types::*;
use crate::{Error, ErrorCode, Result};
use std::collections::BTreeMap;
use std::sync::{Arc, Mutex};
use std::time::Duration;
use tokio::sync::Notify;

/// Reports per request.
const BATCH: usize = 500;

#[derive(Default)]
struct Pending {
    /// Not yet acknowledged by a voter.
    queue: BTreeMap<InstanceId, InstanceReport>,
    /// The last status reported per instance, resent on the resync.
    latest: BTreeMap<InstanceId, InstanceReport>,
    resync: bool,
}

#[derive(Clone)]
pub struct StatusSender {
    inner: Arc<Mutex<Pending>>,
    notify: Arc<Notify>,
}

impl StatusSender {
    /// The queue starts with the reports `local.db` still holds unacknowledged.
    pub fn new(local: crate::local::LocalHandle) -> StatusSender {
        let mut pending = Pending::default();
        if let Ok(conn) = local.conn.lock() {
            let rows: Vec<String> = conn
                .prepare("SELECT body FROM pending_report")
                .and_then(|mut s| {
                    s.query_map([], |r| r.get::<_, String>(0))
                        .and_then(|it| it.collect())
                })
                .unwrap_or_default();
            for body in rows {
                if let Ok(r) = serde_json::from_str::<InstanceReport>(&body) {
                    pending.latest.insert(r.instance.clone(), r.clone());
                    pending.queue.insert(r.instance.clone(), r);
                }
            }
        }
        StatusSender {
            inner: Arc::new(Mutex::new(pending)),
            notify: Arc::new(Notify::new()),
        }
    }

    /// Queues a report; the send loop delivers it.
    pub fn report(&self, report: InstanceReport) {
        if let Ok(mut p) = self.inner.lock() {
            if p.latest.get(&report.instance) == Some(&report)
                && !p.queue.contains_key(&report.instance)
            {
                return;
            }
            p.latest.insert(report.instance.clone(), report.clone());
            p.queue.insert(report.instance.clone(), report);
        }
        self.notify.notify_one();
    }

    /// The last status reported for an instance.
    pub fn last(&self, instance: &InstanceId) -> Option<InstanceReport> {
        self.inner
            .lock()
            .ok()
            .and_then(|p| p.latest.get(instance).cloned())
    }

    /// Forgets instances that are neither listed in `keep` nor waiting for an ack.
    pub fn retain(&self, keep: &dyn Fn(&InstanceId) -> bool) {
        if let Ok(mut p) = self.inner.lock() {
            let Pending { queue, latest, .. } = &mut *p;
            latest.retain(|i, _| keep(i) || queue.contains_key(i));
        }
    }

    fn persist(&self, local: &crate::local::LocalHandle) {
        let rows: Vec<(String, u64, String)> = match self.inner.lock() {
            Ok(p) => p
                .queue
                .values()
                .filter_map(|r| {
                    serde_json::to_string(r)
                        .ok()
                        .map(|b| (r.instance.to_string(), r.generation, b))
                })
                .collect(),
            Err(_) => return,
        };
        let Ok(mut conn) = local.conn.lock() else {
            return;
        };
        let res = (|| -> rusqlite::Result<()> {
            let tx = conn.transaction()?;
            tx.execute("DELETE FROM pending_report", [])?;
            for (i, g, b) in &rows {
                tx.execute(
                    "INSERT INTO pending_report (instance, generation, body) VALUES (?1, ?2, ?3)",
                    rusqlite::params![i, *g as i64, b],
                )?;
            }
            tx.commit()
        })();
        if let Err(e) = res {
            tracing::warn!("persisting status reports failed: {e}");
        }
    }
}

/// `resync_interval` +-10 %.
fn jittered(base: Duration) -> Duration {
    let ms = base.as_millis() as u64;
    let span = (ms / 5).max(1);
    let r = (uuid::Uuid::new_v4().as_u128() as u64) % span;
    Duration::from_millis(ms - ms / 10 + r)
}

/// Send loop: batches, posts to a voter, resends until acked, full resync every
/// `cfg.resync_interval` +-10 %.
pub async fn send_loop(
    ctx: super::MachineContext,
    mut shutdown: tokio::sync::watch::Receiver<bool>,
) {
    let sender = ctx.status.clone();
    let mut next_voter = 0usize;
    let mut resync_at = tokio::time::Instant::now() + jittered(ctx.cfg.resync_interval);
    loop {
        if *shutdown.borrow() || *ctx.gone.borrow() {
            return;
        }
        let has_pending = sender
            .inner
            .lock()
            .map(|p| !p.queue.is_empty())
            .unwrap_or(false);
        let wait = if has_pending {
            ctx.cfg.status_retry
        } else {
            resync_at.saturating_duration_since(tokio::time::Instant::now())
        };
        tokio::select! {
            _ = sender.notify.notified() => {
                // Let a burst of changes collect into one request.
                tokio::time::sleep(Duration::from_millis(20)).await;
            }
            _ = tokio::time::sleep(wait) => {}
            _ = shutdown.changed() => return,
        }

        if tokio::time::Instant::now() >= resync_at {
            resync_at = tokio::time::Instant::now() + jittered(ctx.cfg.resync_interval);
            let listed: Vec<InstanceId> = ctx
                .view
                .current()
                .map(|v| {
                    v.allocations
                        .iter()
                        .map(|a| a.record.instance.clone())
                        .collect()
                })
                .unwrap_or_default();
            sender.retain(&|i| listed.contains(i));
            let usage: BTreeMap<InstanceId, Usage> = super::metrics(&ctx)
                .await
                .unwrap_or_default()
                .into_iter()
                .collect();
            if let Ok(mut p) = sender.inner.lock() {
                let all: Vec<InstanceReport> = p.latest.values().cloned().collect();
                for mut r in all {
                    r.usage = usage.get(&r.instance).copied();
                    p.queue.insert(r.instance.clone(), r);
                }
                p.resync = true;
            }
        }

        sender.persist(&ctx.local);
        let (batch, resync): (Vec<InstanceReport>, bool) = match sender.inner.lock() {
            Ok(p) => (p.queue.values().take(BATCH).cloned().collect(), p.resync),
            Err(_) => return,
        };
        if batch.is_empty() {
            continue;
        }
        let voters = super::voters(&ctx);
        if voters.is_empty() {
            continue;
        }
        let addr = voters[next_voter % voters.len()];
        let body = StatusReport {
            machine: ctx.me,
            resync,
            instances: batch.clone(),
            machine_usage: None,
        };
        let Ok(body) = serde_json::to_value(&body) else {
            continue;
        };
        let client = super::peer_client(&ctx, addr);
        let call = client.request::<StatusAck>("POST", "/peer/v1/status", Some(&body), &[]);
        match tokio::time::timeout(ctx.cfg.propose_timeout + Duration::from_secs(5), call).await {
            Ok(Ok(ack)) => {
                if let Ok(mut p) = sender.inner.lock() {
                    for (instance, generation) in ack.committed {
                        let Some(sent) = batch.iter().find(|r| r.instance == instance) else {
                            continue;
                        };
                        if sent.generation != generation {
                            continue;
                        }
                        // Only drop what was sent: a newer report queued meanwhile stays.
                        let same = p.queue.get(&instance).is_some_and(|q| {
                            q.status == sent.status
                                && q.removed == sent.removed
                                && q.generation == sent.generation
                        });
                        if same {
                            p.queue.remove(&instance);
                        }
                        if sent.removed {
                            p.latest.remove(&instance);
                        }
                    }
                    if p.queue.is_empty() {
                        p.resync = false;
                    }
                }
                sender.persist(&ctx.local);
            }
            Ok(Err(e)) => {
                next_voter += 1;
                if e.code != ErrorCode::Gone {
                    tracing::debug!(voter = %addr, "status report failed: {e}");
                }
            }
            Err(_) => {
                next_voter += 1;
                tracing::debug!(voter = %addr, "status report timed out");
            }
        }
    }
}

/// Statuses that `apply` may commit (`scheduled`, `ready`, `failed`); the rest are
/// machine-local and acknowledged without a proposal.
fn committable(status: InstanceStatus) -> bool {
    matches!(
        status,
        InstanceStatus::Scheduled
            | InstanceStatus::PullingImage
            | InstanceStatus::Starting
            | InstanceStatus::Ready
            | InstanceStatus::Running
            | InstanceStatus::Failed
    )
}

/// Voter side of `POST /peer/v1/status`. `apply` ignores stale generations and repeats.
/// The caller (the peer API) has checked that `report.machine` is the machine on the
/// client certificate.
pub async fn ingest(
    raft: &crate::raft::RaftHandle,
    metrics: &std::sync::Mutex<crate::scaling::Metrics>,
    report: StatusReport,
) -> Result<StatusAck> {
    let mut ack = StatusAck::default();
    for r in report.instances {
        if let Some(u) = r.usage {
            if let Ok(mut m) = metrics.lock() {
                m.usage.insert(r.instance.clone(), u);
            }
        }
        let command = if r.removed {
            Command::Release {
                instance: r.instance.clone(),
                generation: r.generation,
                confirmed: true,
            }
        } else if committable(r.status) {
            Command::RecordStatus {
                instance: r.instance.clone(),
                generation: r.generation,
                machine: report.machine,
                status: r.status,
            }
        } else {
            ack.committed.push((r.instance, r.generation));
            continue;
        };
        match raft.propose(command, None).await {
            // Committed, or rejected by apply (stale or repeated): either way final.
            Ok(_) => ack.committed.push((r.instance, r.generation)),
            Err(e) => {
                if ack.committed.is_empty() {
                    return Err(e);
                }
                // The machine resends what is not acknowledged.
                tracing::debug!("status ingest stopped early: {e}");
                break;
            }
        }
    }
    Ok(ack)
}
