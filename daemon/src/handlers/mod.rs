//! Owner: P8 (handlers). The leader's [`HandlerTask`]: for each app with handlers and no run
//! in flight, the next matching event after its cursor becomes a `StartHandlerRun`
//! (change-map 2.6, v2.md §15).

use crate::Result;
use crate::leader::{LeaderContext, LeaderTask};
use std::time::Duration;

/// P8 stub: does nothing.
#[derive(Default)]
pub struct HandlerTask;

#[async_trait::async_trait]
impl LeaderTask for HandlerTask {
    fn name(&self) -> &'static str {
        "handlers"
    }
    fn interval(&self, _cfg: &crate::NodeConfig) -> Duration {
        Duration::from_secs(1)
    }
    async fn tick(&mut self, _ctx: &LeaderContext) -> Result<()> {
        Ok(())
    }
}
