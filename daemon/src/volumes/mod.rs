//! Owner: P7 (volumes). The leader's [`VolumeTask`]: decides create, attach, detach, resize
//! and delete of `volume_v2` rows and proposes `VolumeRequest` (change-map 2.7).

use crate::Result;
use crate::leader::{LeaderContext, LeaderTask};
use std::time::Duration;

/// P7 stub: does nothing.
#[derive(Default)]
pub struct VolumeTask;

#[async_trait::async_trait]
impl LeaderTask for VolumeTask {
    fn name(&self) -> &'static str {
        "volumes"
    }
    fn interval(&self, _cfg: &crate::NodeConfig) -> Duration {
        Duration::from_secs(5)
    }
    async fn tick(&mut self, _ctx: &LeaderContext) -> Result<()> {
        Ok(())
    }
}
