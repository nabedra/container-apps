//! Owner: P6 (machines). Drain episodes: `StartDrain`, `FinishDrain` (`drain_episode` table)
//! and the leader's [`DrainTask`] that completes, fails or times them out (v2.md §11.4).
//! P7 adds only the `detach_external` call in the marked place.

use super::apply::{Ctx, not_in_this_build};
use crate::Result;
use crate::types::*;

/// `StartDrain` (P6 stub).
pub(crate) fn start_drain(ctx: &Ctx<'_>, machine: MachineId, deadline: Option<Millis>) -> Response {
    not_in_this_build("machine drain")
}

/// `FinishDrain` (P6 stub).
pub(crate) fn finish_drain(
    ctx: &Ctx<'_>,
    machine: MachineId,
    outcome: DrainOutcome,
    message: Option<&str>,
) -> Response {
    // extend here: P7 (detach_external)
    not_in_this_build("machine drain")
}

/// Leader task driving drain episodes (P6 stub: does nothing).
#[derive(Default)]
pub struct DrainTask;

#[async_trait::async_trait]
impl crate::leader::LeaderTask for DrainTask {
    fn name(&self) -> &'static str {
        "drain"
    }
    fn interval(&self, _cfg: &crate::NodeConfig) -> std::time::Duration {
        std::time::Duration::from_secs(5)
    }
    async fn tick(&mut self, _ctx: &crate::leader::LeaderContext) -> Result<()> {
        Ok(())
    }
}
