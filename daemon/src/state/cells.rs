//! Durable cell drain intent and protection against new allocation during drain.

use super::{apply::Ctx, db};
use crate::error::{Error, ErrorCode, Result};
use crate::leader::{LeaderContext, LeaderTask};
use crate::types::*;
use rusqlite::{Connection, OptionalExtension, params};
use std::time::Duration;

const TRANSITIONS: &str = "cell_transition_activation";

pub(super) fn active(c: &Connection) -> Result<bool> {
    match db::meta_get(c, "cell_drain")? {
        0 => Ok(false),
        1 => Ok(true),
        _ => Err(Error::unavailable("unsupported cell drain protocol")),
    }
}

pub(super) fn activate(ctx: &Ctx<'_>, membership_idx: LogIndex) -> Response {
    if active(ctx.c)? {
        return Ok(Outcome::Ignored);
    }
    if ctx.membership_idx != Some(membership_idx) {
        return Err(Error::conflict("Raft membership changed before activation"));
    }
    super::cell_events::seed_machine_drains(ctx)?;
    db::meta_set(ctx.c, "cell_drain", 1)?;
    Ok(Outcome::Done)
}

pub(super) fn transitions_active(c: &Connection) -> Result<bool> {
    match db::meta_get(c, TRANSITIONS)? {
        0 => Ok(false),
        1 if active(c)? => Ok(true),
        _ => Err(Error::unavailable("unsupported cell transition activation")),
    }
}

pub(super) fn activate_transitions(ctx: &Ctx<'_>, membership_idx: LogIndex) -> Response {
    if transitions_active(ctx.c)? {
        return Ok(Outcome::Ignored);
    }
    if ctx.membership_idx != Some(membership_idx) {
        return Err(Error::conflict("Raft membership changed before activation"));
    }
    activate(ctx, membership_idx)?;
    db::meta_set(ctx.c, TRANSITIONS, 1)?;
    Ok(Outcome::Done)
}

pub(super) fn draining(c: &Connection, cell: Option<&str>) -> Result<bool> {
    let Some(cell) = cell else {
        return Ok(false);
    };
    Ok(
        c.prepare_cached("SELECT 1 FROM cell_drain WHERE cell = ?1")?
            .query_row([cell], |_| Ok(()))
            .optional()?
            .is_some(),
    )
}

/// A completed cell drain can be resumed by the existing machine uncordon operation.
/// The protocol capability persists independently of the per-cell drain episode.
pub(super) fn reopen_for_machine(
    c: &Connection,
    cell: &str,
    state: OperationalState,
) -> Result<()> {
    let completed = c
        .prepare_cached("SELECT completed_at FROM cell_drain WHERE cell = ?1")?
        .query_row([cell], |row| row.get::<_, Option<i64>>(0))
        .optional()?;
    match (completed, state) {
        (Some(None), OperationalState::Active | OperationalState::Cordoned) => Err(
            Error::conflict(format!("drain of cell {cell:?} is still in progress")),
        ),
        (Some(Some(_)), OperationalState::Active) => {
            c.execute("DELETE FROM cell_drain WHERE cell = ?1", [cell])?;
            Ok(())
        }
        _ => Ok(()),
    }
}

pub(super) fn drain(ctx: &Ctx<'_>, name: &str, membership_idx: LogIndex) -> Response {
    if db::get_resource(ctx.c, Kind::Cell, "", name)?.is_none() {
        return Err(Error::not_found(format!("cell {name:?}")));
    }
    activate(ctx, membership_idx)?;
    let inserted = ctx.c.execute(
        "INSERT OR IGNORE INTO cell_drain (cell, started_at) VALUES (?1, ?2)",
        params![name, db::i(ctx.idx)],
    )?;
    if inserted == 0 {
        return Ok(Outcome::Ignored);
    }
    for mut machine in
        db::machines_where(ctx.c, "WHERE json_extract(info, '$.cell') = ?1", &[&name])?
    {
        if matches!(
            machine.state,
            OperationalState::Draining | OperationalState::Leaving
        ) {
            continue;
        }
        machine.state = OperationalState::Draining;
        db::update_machine(ctx.c, &machine, ctx.idx)?;
        super::machines::track_vacate(ctx, &machine)?;
        super::idle_episodes::end(ctx, machine.id)?;
        super::cell_events::start_machine_drain(ctx, &machine)?;
    }
    complete(ctx, name)?;
    Ok(Outcome::Done)
}

/// Only an active drain with no remaining allocation can emit completion. The
/// marker and event roll back together on a failed write.
pub(super) fn complete(ctx: &Ctx<'_>, name: &str) -> Result<()> {
    let updated = ctx.c.execute(
        "UPDATE cell_drain SET completed_at = ?2 WHERE cell = ?1 AND completed_at IS NULL
         AND NOT EXISTS (
           SELECT 1 FROM machine m JOIN allocation a ON a.machine = m.id
           WHERE json_extract(m.info, '$.cell') = ?1
         )",
        params![name, db::i(ctx.idx)],
    )?;
    if updated != 0 {
        ctx.event(event_type::CELL_DRAINED, serde_json::json!({"cell": name}))?;
    }
    Ok(())
}

pub(super) fn validate_snapshot(c: &Connection) -> Result<()> {
    let version = c.query_row(
        "SELECT COALESCE((SELECT value FROM snap.state_meta WHERE key = 'cell_drain'), 0)",
        [],
        |r| r.get::<_, i64>(0),
    )?;
    if !matches!(version, 0 | 1) || version == 0 && active(c)? {
        return Err(Error::unavailable(
            "incompatible snapshot cell drain protocol",
        ));
    }
    let transitions = c.query_row(
        "SELECT COALESCE((SELECT value FROM snap.state_meta WHERE key = ?1), 0)",
        [TRANSITIONS],
        |r| r.get::<_, i64>(0),
    )?;
    if !matches!(transitions, 0 | 1)
        || transitions == 1 && version != 1
        || transitions == 0 && transitions_active(c)?
    {
        return Err(Error::unavailable(
            "incompatible snapshot cell transition activation",
        ));
    }
    if version == 1
        && c.query_row(
            "SELECT COUNT(*) FROM snap.sqlite_master WHERE type = 'table'
         AND name IN ('cell_drain', 'machine_drain_receipt')",
            [],
            |r| r.get::<_, i64>(0),
        )? != 2
    {
        return Err(Error::unavailable("snapshot lacks active cell drain state"));
    }
    Ok(())
}

pub(crate) struct ActivationTask;

#[async_trait::async_trait]
impl LeaderTask for ActivationTask {
    fn name(&self) -> &'static str {
        "cell-transition-activation"
    }

    fn interval(&self, _cfg: &crate::NodeConfig) -> Duration {
        Duration::from_secs(3)
    }

    async fn tick(&mut self, ctx: &LeaderContext) -> Result<()> {
        if ctx.raft.cell_transitions_active() {
            return Ok(());
        }
        let Some(membership_idx) = ctx.raft.membership_index() else {
            return Ok(());
        };
        match ctx
            .propose(Command::ActivateCellTransitions { membership_idx })
            .await
        {
            Ok(Ok(_)) => Ok(()),
            Ok(Err(e)) | Err(e)
                if matches!(e.code, ErrorCode::Conflict | ErrorCode::Unavailable) =>
            {
                tracing::debug!(error = %e, "cell transition activation deferred");
                Ok(())
            }
            Ok(Err(e)) | Err(e) => Err(e),
        }
    }
}
