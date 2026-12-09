//! Owner: P10 (usage). The leader's [`UsageTask`]: batches worker usage reports into one
//! `RecordUsage` per tick and trims past retention (change-map 2.7).

use crate::Result;
use crate::leader::{LeaderContext, LeaderTask};
use std::time::Duration;

/// P10 stub: does nothing.
#[derive(Default)]
pub struct UsageTask;

#[async_trait::async_trait]
impl LeaderTask for UsageTask {
    fn name(&self) -> &'static str {
        "usage"
    }
    fn interval(&self, cfg: &crate::NodeConfig) -> Duration {
        cfg.usage_settle
    }
    async fn tick(&mut self, _ctx: &LeaderContext) -> Result<()> {
        Ok(())
    }
}
