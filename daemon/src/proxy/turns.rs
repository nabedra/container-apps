//! Which ingress machine moves from Caddy now (leader only): one at a time, once every daemon of
//! the cluster has 1.2.6 and every ingress machine that is up has given the cluster what Caddy
//! kept for it. A machine that can't move stays with Caddy and holds nobody up.
//!
//! What it needs is in `state::ingress`, so a new leader goes on where the old one stopped.

use super::is_ingress;
use crate::Result;
use crate::leader::{LeaderContext, LeaderTask};
use crate::types::*;
use async_trait::async_trait;
use std::collections::HashMap;
use std::time::{Duration, Instant};

/// A machine that says nothing for this long about its move, or never hands over, has failed: it
/// may be gone, and the others must not wait for it.
const SILENT: Duration = Duration::from_secs(10 * 60);
/// When a machine that failed gets its next try, doubled with every try up to [`LONGEST`]: one that
/// went back to Caddy after it served would otherwise cost its visitors something every hour.
const AGAIN: Duration = Duration::from_secs(3600);
const LONGEST: Duration = Duration::from_secs(24 * 3600);

fn wait(attempt: u64) -> Duration {
    let doubled = u32::try_from(attempt.saturating_sub(1)).unwrap_or(u32::MAX);
    AGAIN
        .saturating_mul(2u32.saturating_pow(doubled))
        .min(LONGEST)
}

#[derive(Default)]
pub struct IngressTask {
    /// Since when this leader waits for a machine to hand over.
    waiting: HashMap<MachineId, Instant>,
}

#[async_trait]
impl LeaderTask for IngressTask {
    fn name(&self) -> &'static str {
        "ingress"
    }

    fn interval(&self, _cfg: &crate::NodeConfig) -> Duration {
        Duration::from_secs(1)
    }

    async fn start_term(&mut self, _ctx: &LeaderContext) -> Result<()> {
        self.waiting.clear();
        Ok(())
    }

    async fn tick(&mut self, ctx: &LeaderContext) -> Result<()> {
        if !ctx.state.knows_126() || ctx.state.update_running()? {
            return Ok(());
        }
        let rows = ctx.state.ingress_machines()?;
        let row = |id: MachineId| rows.iter().find(|row| row.machine == id);
        let up: Vec<MachineId> = ctx
            .state
            .update_machines()?
            .0
            .into_iter()
            .filter(|m| m.joined && is_ingress(m))
            .filter(|m| {
                m.id == ctx.me
                    || m.reachable && ctx.swim.liveness(m.id) == Some(crate::swim::Liveness::Alive)
            })
            .map(|m| m.id)
            .collect();
        let now = now_ms();
        let older = |since: Millis, age: Duration| now - since >= age.as_millis() as i64;

        if let Some(moving) = rows.iter().find(|r| r.state == IngressState::Switching) {
            if older(moving.since, SILENT) {
                let reason = "the machine did not say how its move went within 10 minutes";
                failed(ctx, moving.machine, moving.attempt, reason).await?;
            }
            return Ok(());
        }

        self.waiting
            .retain(|id, _| up.contains(id) && row(*id).is_none());
        let mut waits = false;
        for id in up.iter().filter(|id| row(**id).is_none()) {
            waits = true;
            if self
                .waiting
                .entry(*id)
                .or_insert_with(Instant::now)
                .elapsed()
                >= SILENT
            {
                let reason = "the machine did not give the cluster its certificates within 10 \
                              minutes";
                failed(ctx, *id, 0, reason).await?;
            }
        }
        if waits {
            return Ok(());
        }

        let next = up
            .iter()
            .filter_map(|id| row(*id))
            .filter(|r| r.handed_over.is_some())
            .filter(|r| match r.state {
                IngressState::Caddy => true,
                IngressState::Failed => older(r.since, wait(r.attempt)),
                IngressState::Switching | IngressState::Ours => false,
            })
            .min_by_key(|r| (r.state == IngressState::Failed, r.machine));
        if let Some(next) = next {
            let command = Command::IngressMove {
                machine: next.machine,
                state: IngressState::Switching,
                attempt: next.attempt + 1,
                reason: None,
            };
            tracing::info!(machine = %next.machine, "this ingress machine moves from Caddy to the ingress of nca");
            ctx.propose(command).await??;
        }
        Ok(())
    }
}

async fn failed(ctx: &LeaderContext, machine: MachineId, attempt: u64, why: &str) -> Result<()> {
    let command = Command::IngressMove {
        machine,
        state: IngressState::Failed,
        attempt,
        reason: Some(why.into()),
    };
    ctx.propose(command).await??;
    Ok(())
}
