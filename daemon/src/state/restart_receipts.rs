//! Committed facts about a distinct restart of an existing pod container.

use super::{apply::Ctx, db};
use crate::leader::{LeaderContext, LeaderTask};
use crate::types::*;
use crate::{Error, ErrorCode, Result};
use rusqlite::{Connection, params};
use std::time::Duration;

const FEATURE: &str = "pod_restart_receipts";

pub(super) fn active(c: &Connection) -> Result<bool> {
    match db::meta_get(c, FEATURE)? {
        0 => Ok(false),
        1 => Ok(true),
        _ => Err(Error::unavailable(
            "unsupported pod restart receipt protocol",
        )),
    }
}

pub(super) fn validate_snapshot(c: &Connection) -> Result<()> {
    let version = c.query_row(
        "SELECT COALESCE((SELECT value FROM snap.state_meta WHERE key = ?1), 0)",
        [FEATURE],
        |r| r.get::<_, i64>(0),
    )?;
    if !matches!(version, 0 | 1) || version == 0 && active(c)? {
        return Err(Error::unavailable(
            "incompatible snapshot pod restart receipt protocol",
        ));
    }
    if version == 1
        && !c.query_row(
            "SELECT EXISTS(SELECT 1 FROM snap.sqlite_master
             WHERE type = 'table' AND name = 'pod_restart_receipt')",
            [],
            |r| r.get::<_, bool>(0),
        )?
    {
        return Err(Error::unavailable("snapshot lacks pod restart receipts"));
    }
    Ok(())
}

pub(super) fn activate(ctx: &Ctx<'_>, membership_idx: LogIndex) -> Response {
    if active(ctx.c)? {
        return Ok(Outcome::Ignored);
    }
    if ctx.membership_idx != Some(membership_idx) || !super::worker_receipts::active(ctx.c)? {
        return Err(Error::conflict(
            "pod restart activation prerequisites changed",
        ));
    }
    db::meta_set(ctx.c, FEATURE, 1)?;
    Ok(Outcome::Done)
}

pub(super) fn record(ctx: &Ctx<'_>, machine: MachineId, receipt: &PodRestartReceipt) -> Response {
    if !active(ctx.c)? {
        return Err(Error::unavailable("pod restart receipts are inactive"));
    }
    let allocation = &receipt.allocation;
    let (Ok(generation), Ok(allocated_at)) = (
        i64::try_from(allocation.generation),
        i64::try_from(allocation.allocated_at),
    ) else {
        return Ok(Outcome::Ignored);
    };
    if allocation.instance.pod.contains('.')
        || receipt.container.0.is_empty()
        || receipt.container.0.len() > 128
        || receipt.started_at_nanos <= 0
        || db::pod_allocation_deleted(ctx.c, &allocation.instance, allocation.generation)?
    {
        return Ok(Outcome::Ignored);
    }
    let machine = machine.to_string();
    let instance = allocation.instance.to_string();
    let inserted = ctx.c.prepare_cached(
        "INSERT OR IGNORE INTO pod_restart_receipt (instance, generation, allocated_at, container, started_at_nanos)
         SELECT a.instance, a.generation, a.allocated_at, ?5, ?6
         FROM allocation a JOIN machine m ON m.id = a.machine
         WHERE a.instance = ?1 AND a.generation = ?2 AND a.allocated_at = ?3 AND m.id = ?4
         AND m.joined = 1",
    )?.execute(params![instance, generation, allocated_at, machine, receipt.container.0, receipt.started_at_nanos])?;
    if inserted == 0 {
        return Ok(Outcome::Ignored);
    }
    if let Some(a) = db::get_alloc_at(
        ctx.c,
        &allocation.instance,
        allocation.generation,
        allocation.allocated_at,
    )? {
        super::rollout::pod_event(ctx, event_type::POD_STARTED, &a)?;
    }
    Ok(Outcome::Done)
}

pub(crate) struct ActivationTask;

#[async_trait::async_trait]
impl LeaderTask for ActivationTask {
    fn name(&self) -> &'static str {
        "pod-restart-receipt-activation"
    }

    fn interval(&self, _cfg: &crate::NodeConfig) -> Duration {
        Duration::from_secs(3)
    }

    async fn tick(&mut self, ctx: &LeaderContext) -> Result<()> {
        if ctx.raft.pod_restarts_active() || !ctx.raft.worker_receipts_active() {
            return Ok(());
        }
        let Some(membership_idx) = ctx.raft.membership_index() else {
            return Ok(());
        };
        match ctx
            .propose(Command::ActivatePodRestarts { membership_idx })
            .await
        {
            Ok(Ok(_)) => Ok(()),
            Ok(Err(e)) | Err(e)
                if matches!(e.code, ErrorCode::Conflict | ErrorCode::Unavailable) =>
            {
                tracing::debug!(error = %e, "pod restart activation deferred");
                Ok(())
            }
            Ok(Err(e)) | Err(e) => Err(e),
        }
    }
}
