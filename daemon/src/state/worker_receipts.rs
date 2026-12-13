//! Committed facts from the enrolled worker that owns a precise allocation.

use super::{apply::Ctx, db};
use crate::error::{Error, ErrorCode, Result};
use crate::leader::{LeaderContext, LeaderTask};
use crate::types::*;
use rusqlite::{Connection, params};
use std::time::Duration;

pub(super) fn active(c: &Connection) -> Result<bool> {
    match db::meta_get(c, "worker_receipts")? {
        0 => Ok(false),
        1 => Ok(true),
        _ => Err(Error::unavailable("unsupported worker receipt protocol")),
    }
}

pub(super) fn validate_snapshot(c: &Connection) -> Result<()> {
    let version = c.query_row(
        "SELECT COALESCE((SELECT value FROM snap.state_meta WHERE key = 'worker_receipts'), 0)",
        [],
        |r| r.get::<_, i64>(0),
    )?;
    if !matches!(version, 0 | 1) || version == 0 && active(c)? {
        return Err(Error::unavailable(
            "incompatible snapshot worker receipt protocol",
        ));
    }
    if version == 1
        && !c.query_row(
            "SELECT EXISTS(SELECT 1 FROM snap.sqlite_master
             WHERE type = 'table' AND name = 'pod_start_receipt')",
            [],
            |r| r.get::<_, bool>(0),
        )?
    {
        return Err(Error::unavailable("snapshot lacks worker receipts"));
    }
    Ok(())
}

pub(super) fn activate(ctx: &Ctx<'_>, membership_idx: LogIndex) -> Response {
    if active(ctx.c)? {
        return Ok(Outcome::Ignored);
    }
    if ctx.membership_idx != Some(membership_idx) {
        return Err(Error::conflict("Raft membership changed before activation"));
    }
    db::meta_set(ctx.c, "worker_receipts", 1)?;
    Ok(Outcome::Done)
}

pub(super) fn record_pod_start(
    ctx: &Ctx<'_>,
    machine: MachineId,
    start: &PodStartReceipt,
    started_at: Option<Millis>,
) -> Response {
    if !active(ctx.c)? {
        return Err(Error::unavailable("worker receipts are inactive"));
    }
    let (Ok(generation), Ok(allocated_at)) = (
        i64::try_from(start.generation),
        i64::try_from(start.allocated_at),
    ) else {
        return Ok(Outcome::Ignored);
    };
    if db::pod_allocation_deleted(ctx.c, &start.instance, start.generation)? {
        return Ok(Outcome::Ignored);
    }
    let instance = start.instance.to_string();
    let machine = machine.to_string();
    // The certificate is checked at the receiving leader. Only the exact committed row
    // can consume this claim, even when another worker has since replaced the allocation.
    let accepted = ctx
        .c
        .prepare_cached(
            "INSERT OR IGNORE INTO pod_start_receipt (instance, generation, allocated_at)
         SELECT a.instance, a.generation, a.allocated_at
         FROM allocation a JOIN machine m ON m.id = a.machine
         WHERE a.instance = ?1 AND a.generation = ?2 AND a.allocated_at = ?3 AND m.id = ?4
         AND m.joined = 1",
        )?
        .execute(params![instance, generation, allocated_at, machine])?;
    if accepted == 0 {
        return Ok(Outcome::Ignored);
    }
    if let Some(a) = db::get_alloc_at(ctx.c, &start.instance, start.generation, start.allocated_at)?
    {
        super::rollout::pod_event(ctx, event_type::POD_STARTED, &a)?;
        super::activation::started(ctx, &a, started_at)?;
    }
    Ok(Outcome::Done)
}

pub(crate) struct ActivationTask;

#[async_trait::async_trait]
impl LeaderTask for ActivationTask {
    fn name(&self) -> &'static str {
        "worker-receipt-activation"
    }

    fn interval(&self, _cfg: &crate::NodeConfig) -> Duration {
        Duration::from_secs(3)
    }

    async fn tick(&mut self, ctx: &LeaderContext) -> Result<()> {
        if ctx.raft.worker_receipts_active() {
            return Ok(());
        }
        let Some(membership_idx) = ctx.raft.membership_index() else {
            return Ok(());
        };
        match ctx
            .propose(Command::ActivateWorkerReceipts { membership_idx })
            .await
        {
            Ok(Ok(_)) => Ok(()),
            Ok(Err(e)) | Err(e)
                if matches!(e.code, ErrorCode::Conflict | ErrorCode::Unavailable) =>
            {
                tracing::debug!(error = %e, "worker receipt activation deferred");
                Ok(())
            }
            Ok(Err(e)) | Err(e) => Err(e),
        }
    }
}
