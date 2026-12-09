//! Owner: P6 (machines). Shortage episodes (`shortage` table, `capacity.needed`), idle
//! episodes (`machine.idle`), and the leader's 1.1.0 [`CapacityTask`] that proposes them
//! (change-map 2.7). The 1.0.0 `scaling::CapacityTask` stays until P6 rewrites it.

use super::apply::{Ctx, not_in_this_build};
use crate::Result;
use crate::types::*;
use serde_json::Value;

/// `Shortage` (P6 stub).
pub(crate) fn apply(ctx: &Ctx<'_>, op: ShortageOp, id: Option<u64>, payload: &Value) -> Response {
    not_in_this_build("capacity shortage episodes")
}

/// `IdleEpisode` (P6 stub).
pub(crate) fn idle_episode(ctx: &Ctx<'_>, machines: &[MachineId], op: EpisodeOp) -> Response {
    not_in_this_build("machine idle episodes")
}

/// Leader task proposing shortage and idle episodes (P6 stub: does nothing).
#[derive(Default)]
pub struct CapacityTask;

#[async_trait::async_trait]
impl crate::leader::LeaderTask for CapacityTask {
    fn name(&self) -> &'static str {
        "capacity_v2"
    }
    fn interval(&self, _cfg: &crate::NodeConfig) -> std::time::Duration {
        std::time::Duration::from_secs(5)
    }
    async fn tick(&mut self, _ctx: &crate::leader::LeaderContext) -> Result<()> {
        Ok(())
    }
}
