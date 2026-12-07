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
    let cell: Option<String> = ctx.c.prepare_cached(
        "SELECT d.cell FROM machine m JOIN cell_drain d ON d.cell = json_extract(m.info, '$.cell')
         WHERE m.id = ?1 AND d.completed_at IS NULL",
    )?.query_row([machine.to_string()], |row| row.get(0)).optional()?;
    if let Some(cell) = cell {
        cells::complete(ctx, &cell)?;
    }
    Ok(())
}
