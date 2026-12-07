//! Cell edges are projected from the committed membership and allocation changes.

use super::{apply::Ctx, cells, db};
use crate::ErrorCode;
use crate::Result;
use crate::leader::{LeaderContext, LeaderTask};
use crate::types::*;
use rusqlite::{OptionalExtension, params};
use std::time::Duration;

pub(crate) struct ActivationTask;

#[async_trait::async_trait]
impl LeaderTask for ActivationTask {
    fn name(&self) -> &'static str {
        "cell-lifecycle-activation"
    }

    fn interval(&self, _cfg: &crate::NodeConfig) -> Duration {
        Duration::from_secs(3)
    }

    async fn tick(&mut self, ctx: &LeaderContext) -> Result<()> {
        #[cfg(feature = "integration-faults")]
        if crate::api::peer::fixture_cell_activation_deferred() {
            return Ok(());
        }
        if ctx.raft.cell_drain_active() {
            return Ok(());
        }
        let Some(membership_idx) = ctx.raft.membership_index() else {
            return Ok(());
        };
        match ctx
            .propose(Command::ActivateCellLifecycle { membership_idx })
            .await
        {
            Ok(Ok(_)) => Ok(()),
            Ok(Err(e)) | Err(e)
                if matches!(e.code, ErrorCode::Conflict | ErrorCode::Unavailable) =>
            {
                tracing::debug!(error = %e, "cell lifecycle activation deferred");
                Ok(())
            }
            Ok(Err(e)) | Err(e) => Err(e),
        }
    }
}

/// Called after storing the new machine state or removing the machine. Only the first
/// unreachable member and the departure/recovery of the last one change cell health.
pub(super) fn reachability(
    ctx: &Ctx<'_>,
    before: &MachineRecord,
    after: Option<&MachineRecord>,
) -> Result<()> {
    let was_unreachable = before.joined && !before.reachable;
    let is_unreachable = after.is_some_and(|m| m.joined && !m.reachable);
    if was_unreachable == is_unreachable {
        return Ok(());
    }
    let Some(cell) = before.info.cell.as_deref() else {
        return Ok(());
    };
    if !cells::active(ctx.c)? || db::get_resource(ctx.c, Kind::Cell, "", cell)?.is_none() {
        return Ok(());
    }
    let another = ctx
        .c
        .prepare_cached(
            "SELECT EXISTS(SELECT 1 FROM machine
         WHERE json_extract(info, '$.cell') = ?1 AND joined = 1 AND reachable = 0 AND id != ?2)",
        )?
        .query_row(params![cell, before.id.to_string()], |row| {
            row.get::<_, bool>(0)
        })?;
    if another {
        return Ok(());
    }
    ctx.event(
        if is_unreachable {
            event_type::CELL_DEGRADED
        } else {
            event_type::CELL_RECOVERED
        },
        serde_json::json!({"cell": cell}),
    )?;
    Ok(())
}

/// Check a pending drain only after an allocation was actually removed. This lookup is
/// by machine primary key and skips the aggregate allocation query for ordinary releases.
pub(super) fn allocation_removed(ctx: &Ctx<'_>, machine: MachineId) -> Result<()> {
    complete_machine_drain(ctx, machine)?;
    let cell: Option<String> = ctx.c.prepare_cached(
        "SELECT d.cell FROM machine m JOIN cell_drain d ON d.cell = json_extract(m.info, '$.cell')
         WHERE m.id = ?1 AND d.completed_at IS NULL",
    )?.query_row([machine.to_string()], |row| row.get(0)).optional()?;
    if let Some(cell) = cell {
        cells::complete(ctx, &cell)?;
    }
    Ok(())
}

/// Continuing drains can complete after activation. For legacy drains already empty at
/// the boundary, establish a baseline without replaying a possibly trimmed legacy event.
pub(super) fn seed_machine_drains(ctx: &Ctx<'_>) -> Result<()> {
    ctx.c.execute(
        "INSERT OR IGNORE INTO machine_drain_receipt (machine, started_at, completed_at)
         SELECT m.id, m.changed_at,
             CASE WHEN NOT EXISTS (SELECT 1 FROM allocation a WHERE a.machine = m.id) THEN ?1 END
         FROM machine m WHERE m.joined = 1 AND m.state = 'draining'",
        [db::i(ctx.idx)],
    )?;
    Ok(())
}

pub(super) fn start_machine_drain(ctx: &Ctx<'_>, machine: &MachineRecord) -> Result<()> {
    if !machine.joined || !cells::active(ctx.c)? {
        return Ok(());
    }
    ctx.c.execute(
        "INSERT OR IGNORE INTO machine_drain_receipt (machine, started_at) VALUES (?1, ?2)",
        params![machine.id.to_string(), db::i(ctx.idx)],
    )?;
    complete_machine_drain(ctx, machine.id)
}

pub(super) fn clear_machine_drain(ctx: &Ctx<'_>, machine: MachineId) -> Result<()> {
    ctx.c.execute(
        "DELETE FROM machine_drain_receipt WHERE machine = ?1",
        [machine.to_string()],
    )?;
    Ok(())
}

/// The row names the current drain episode. Its completion and event survive takeover
/// and retention. Removing a hosted allocation never completes a different episode.
pub(super) fn complete_machine_drain(ctx: &Ctx<'_>, machine: MachineId) -> Result<()> {
    let updated = ctx
        .c
        .prepare_cached(
            "UPDATE machine_drain_receipt SET completed_at = ?2
         WHERE machine = ?1 AND completed_at IS NULL
         AND EXISTS (SELECT 1 FROM machine WHERE id = ?1 AND state = 'draining' AND joined = 1)
         AND NOT EXISTS (SELECT 1 FROM allocation WHERE machine = ?1)",
        )?
        .execute(params![machine.to_string(), db::i(ctx.idx)])?;
    if updated != 0 {
        ctx.event(
            event_type::MACHINE_DRAINED,
            serde_json::json!({"machine": machine}),
        )?;
    }
    Ok(())
}
