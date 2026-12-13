//! Machine idle episodes (`machine_idle_episode`). 1.1.0 (P6b): an episode is opened only by
//! the leader's set-based check (`state::shortage::IdleTask`, `IdleEpisode{Open}`), never by
//! a machine merely becoming empty; it ends here the moment a pod is placed on the machine
//! ([`end`] from `apply(Allocate)`), when the machine is removed, and when it stops being
//! eligible ([`eligibility_changed`]). `machine.idle` is emitted by `state::shortage` only.

use super::{apply::Ctx, db};
use crate::leader::{LeaderContext, LeaderTask};
use crate::types::*;
use crate::{Error, ErrorCode, Result};
use rusqlite::Connection;
use std::time::Duration;

const FEATURE: &str = "machine_idle_episodes";

pub(super) fn active(c: &Connection) -> Result<bool> {
    match db::meta_get(c, FEATURE)? {
        0 => Ok(false),
        1 => Ok(true),
        _ => Err(Error::unavailable(
            "unsupported machine idle episode protocol",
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
            "incompatible snapshot machine idle episode protocol",
        ));
    }
    if version == 1
        && c.query_row(
            "SELECT COUNT(*) FROM snap.sqlite_master WHERE type = 'table'
             AND name = 'machine_idle_episode'",
            [],
            |r| r.get::<_, i64>(0),
        )? != 1
    {
        return Err(Error::unavailable("snapshot lacks machine idle episodes"));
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
    // Episodes are opened by the leader's set-based idle check only (P6b).
    db::meta_set(ctx.c, FEATURE, 1)?;
    Ok(Outcome::Done)
}

pub(super) fn end(ctx: &Ctx<'_>, machine: MachineId) -> Result<()> {
    ctx.c
        .prepare_cached("DELETE FROM machine_idle_episode WHERE machine = ?1")?
        .execute([machine.to_string()])?;
    Ok(())
}

/// A pod left `machine`. Whether that makes it idle is the leader's set-based check (an
/// empty machine is not idle on its own if the set it belongs to is not removable), so
/// nothing opens here (P6b).
pub(super) fn after_release(_ctx: &Ctx<'_>, _machine: MachineId) -> Result<()> {
    Ok(())
}

/// A machine that stops being eligible (draining, unreachable, leaving) ends its episode in
/// the same entry. Becoming eligible opens nothing: the leader's check decides.
pub(super) fn eligibility_changed(
    ctx: &Ctx<'_>,
    before: &MachineRecord,
    after: &MachineRecord,
) -> Result<()> {
    if before.eligible() && !after.eligible() {
        end(ctx, after.id)?;
    }
    Ok(())
}

pub(crate) struct ActivationTask;

#[async_trait::async_trait]
impl LeaderTask for ActivationTask {
    fn name(&self) -> &'static str {
        "machine-idle-activation"
    }

    fn interval(&self, _cfg: &crate::NodeConfig) -> Duration {
        Duration::from_secs(3)
    }

    async fn tick(&mut self, ctx: &LeaderContext) -> Result<()> {
        if ctx.raft.machine_idle_active() {
            return Ok(());
        }
        let Some(membership_idx) = ctx.raft.membership_index() else {
            return Ok(());
        };
        match ctx
            .propose(Command::ActivateMachineIdle { membership_idx })
            .await
        {
            Ok(Ok(_)) => Ok(()),
            Ok(Err(e)) | Err(e)
                if matches!(e.code, ErrorCode::Conflict | ErrorCode::Unavailable) =>
            {
                tracing::debug!(error = %e, "machine idle activation deferred");
                Ok(())
            }
            Ok(Err(e)) | Err(e) => Err(e),
        }
    }
}
