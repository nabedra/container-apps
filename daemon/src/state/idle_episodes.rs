//! Machine idle episodes (`machine_idle_episode`). 1.1.0 (P6b): an episode is opened only by
//! the leader's set-based check (`state::shortage::IdleTask`, `IdleEpisode{Open}`), never by
//! a machine merely becoming empty; it ends here the moment a pod is placed on the machine
//! ([`end`] from `apply(Allocate)`), when the machine is removed, and when it stops being
//! eligible ([`eligibility_changed`]). `machine.idle` is emitted by `state::shortage` only.

use super::apply::Ctx;
use crate::Result;
use crate::types::*;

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
