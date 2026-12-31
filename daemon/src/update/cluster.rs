//! How the cluster moves to a release (leader only): the daily check, and the order of the
//! machines. Everything it needs to go on is in the replicated state (`state/update.rs`), so a
//! new leader continues where the old one stopped.
//!
//! The order: controllers one at a time, the followers first; the leader hands the lead to a
//! controller on the target and that one moves it last; then the workers, at most 1 in
//! [`WORKERS_PART`] at a time. A machine is done when it reported the target as an active
//! member (`machine::Report`), and the next controller moves only when every member of the
//! Raft group that already moved has caught up with the log.
//!
//! A controller that is lost meanwhile is replaced as at any other time (`cluster::voters`).
//! No controller moves while the voting group changes, and the group does not change while one
//! moves. Each side looks again when it writes, under one lock and with the whole log applied
//! (`raft::voters`). Neither waits for the other for good: a move ends by itself, done or given
//! up, and a change that is open is finished whatever the update does.

use super::SignedRelease;
use super::release::Release;
use super::source::{Problem, Source};
use crate::Result;
use crate::leader::{LeaderContext, LeaderTask};
use crate::state::StateReader;
use crate::state::update::{Plan, Target};
use crate::types::*;
use async_trait::async_trait;
use std::collections::{BTreeSet, HashMap};
use std::time::{Duration, Instant};

/// How often a cluster asks its source.
pub const CHECK_INTERVAL: Duration = Duration::from_secs(24 * 60 * 60);
/// At most one worker in this many moves at a time, and at least one.
const WORKERS_PART: usize = 20;
/// A machine that was told to move and is not reachable for this long has failed. Longer than
/// the guard needs to put the old version back, or a machine to boot.
const SILENT_TIMEOUT: Duration = Duration::from_secs(10 * 60);
/// A machine that was told to move and says nothing for this long has failed. Longer than the
/// longest download (`source`), the restart and the guard together.
const MOVE_TIMEOUT: Duration = Duration::from_secs(45 * 60);

/// The first check after `base`: a fixed time of day (of each [`CHECK_INTERVAL`]) that depends
/// on the cluster's id, so that clusters are spread over the day.
pub fn next_check(cluster_id: &str, base: Millis) -> Millis {
    let interval = CHECK_INTERVAL.as_millis() as i64;
    let digest = aws_lc_rs::digest::digest(&aws_lc_rs::digest::SHA256, cluster_id.as_bytes());
    let mut first = [0u8; 8];
    first.copy_from_slice(&digest.as_ref()[..8]);
    let offset = (u64::from_be_bytes(first) % interval as u64) as i64;
    base + interval - (base - offset).rem_euclid(interval)
}

/// Asks the source and judges what it offers against the machines of the cluster.
pub async fn check(
    cfg: &crate::NodeConfig,
    state: &StateReader,
    leader: Option<MachineId>,
) -> Result<UpdateFound> {
    let (source, versions, architectures) = state.update_inputs()?;
    let refused = |version, message| UpdateFound::Refused { version, message };
    let (manifest, signature) = match Source::new(cfg, &source).manifest().await {
        Ok(read) => read,
        Err(Problem::Unreachable(message)) => return Ok(UpdateFound::Unreachable { message }),
        Err(Problem::Refused(message)) => return Ok(refused(None, message)),
    };
    let release = match Release::verified(&manifest, &signature) {
        Ok(r) => r,
        Err(message) => return Ok(refused(None, message)),
    };
    Ok(match release.offers(&versions, &architectures) {
        Ok(false) => UpdateFound::UpToDate {
            version: release.version,
        },
        Ok(true) => UpdateFound::Offer {
            version: release.version,
            updates_from: release.updates_from,
            release: SignedRelease {
                source,
                manifest: String::from_utf8_lossy(&manifest).into_owned(),
                signature: String::from_utf8_lossy(&signature).trim().to_string(),
            },
            leader,
        },
        Err(message) => refused(Some(release.version), message),
    })
}

#[derive(Default)]
pub struct UpdateTask {
    /// The scheduled check that runs now, beside the moves.
    checking: Option<tokio::task::JoinHandle<()>>,
    /// Since when a machine that moves is not reachable.
    silent: HashMap<MachineId, Instant>,
}

impl Drop for UpdateTask {
    fn drop(&mut self) {
        if let Some(check) = &self.checking {
            check.abort();
        }
    }
}

#[async_trait]
impl LeaderTask for UpdateTask {
    fn name(&self) -> &'static str {
        "update"
    }

    fn interval(&self, _cfg: &crate::NodeConfig) -> Duration {
        Duration::from_secs(1)
    }

    async fn tick(&mut self, ctx: &LeaderContext) -> Result<()> {
        let plan = ctx.state.update_plan()?;
        self.schedule(ctx, &plan).await?;
        match &plan.target {
            Some(target) => self.advance(ctx, &plan, target).await,
            None => {
                self.silent.clear();
                Ok(())
            }
        }
    }
}

async fn propose(ctx: &LeaderContext, op: UpdateOp) -> Result<()> {
    ctx.propose(Command::Update { op }).await??;
    Ok(())
}

impl UpdateTask {
    async fn schedule(&mut self, ctx: &LeaderContext, plan: &Plan) -> Result<()> {
        let Some(base) = plan.base else {
            return propose(ctx, UpdateOp::Schedule).await;
        };
        let running = self.checking.as_ref().is_some_and(|c| !c.is_finished());
        if !plan.automatic || running {
            return Ok(());
        }
        let Some(cluster) = ctx.state.settings()?.map(|s| s.id.to_string()) else {
            return Ok(());
        };
        if now_ms() < next_check(&cluster, base) {
            return Ok(());
        }
        let ctx = ctx.clone();
        self.checking = Some(tokio::spawn(async move {
            let checked = async {
                let found = check(&ctx.cfg, &ctx.state, Some(ctx.me)).await?;
                let by_hand = false;
                propose(&ctx, UpdateOp::Checked { by_hand, found }).await
            };
            if let Err(e) = checked.await {
                tracing::warn!(error = %e, "the update check could not be recorded; it is made again");
                // The state still owes the check: the next one starts after this pause.
                tokio::time::sleep(Duration::from_secs(5)).await;
            }
        }));
        Ok(())
    }

    async fn advance(&mut self, ctx: &LeaderContext, plan: &Plan, target: &Target) -> Result<()> {
        let (machines, controllers) = ctx.state.update_machines()?;
        let older = |m: &&MachineRecord| m.info.daemon_version != target.version;
        if !machines.iter().any(|m| older(&m)) {
            // The last machine that was missing left the cluster.
            return propose(ctx, UpdateOp::Settle).await;
        }
        let up: BTreeSet<MachineId> = machines
            .iter()
            .filter(|m| {
                m.id == ctx.me
                    || m.reachable && ctx.swim.liveness(m.id) == Some(crate::swim::Liveness::Alive)
            })
            .map(|m| m.id)
            .collect();
        self.give_up(ctx, plan, &up).await?;
        if target.stopped {
            return Ok(());
        }
        let moving: BTreeSet<MachineId> = plan.moving.iter().map(|m| m.machine).collect();
        if moving.iter().any(|m| controllers.contains(m)) {
            return Ok(());
        }
        let go = |machine, limit| UpdateOp::Go {
            machine,
            version: target.version.clone(),
            limit,
        };

        let membership = ctx.raft.membership();
        let voters: BTreeSet<MachineId> = membership.voters.iter().copied().collect();
        let member = |id: &MachineId| voters.contains(id) || membership.learners.contains(id);
        let current = |id: &MachineId| {
            up.contains(id) && (*id == ctx.me || !member(id) || ctx.raft.is_caught_up(*id))
        };
        let next = machines
            .iter()
            .filter(|m| older(m) && controllers.contains(&m.id) && up.contains(&m.id))
            .min_by_key(|m| (m.id == ctx.me, Some(m.id) == target.leader, m.id));
        if let Some(next) = next {
            // One at a time, workers included, and only once those that moved have caught up.
            let moved_behind = machines.iter().any(|m| {
                !older(&m) && controllers.contains(&m.id) && up.contains(&m.id) && !current(&m.id)
            });
            if !moving.is_empty() || moved_behind || !quorum_without(next.id, &voters, &current) {
                return Ok(());
            }
            if next.id == ctx.me && voters.len() > 1 {
                let heir = machines
                    .iter()
                    .find(|m| !older(m) && voters.contains(&m.id) && current(&m.id));
                if let Some(heir) = heir {
                    tracing::info!(to = %heir.id, "handing the lead over before this machine is updated");
                    return ctx.raft.transfer_leader(heir.id).await;
                }
                return Ok(());
            }
            return propose(ctx, go(next.id, 1)).await;
        }

        let workers = machines.iter().filter(|m| !controllers.contains(&m.id));
        let limit = if plan.serial_workers {
            1
        } else {
            (workers.clone().count() / WORKERS_PART).max(1)
        };
        let free = limit.saturating_sub(moving.len());
        // After an election an earlier worker can become visible again. Apply accepts
        // only the worker already preparing, so reserve its place before taking the
        // batch. If it is down, wait for its return or committed removal.
        for m in workers
            .filter(|m| plan.preparing.is_none_or(|id| id == m.id))
            .filter(|m| older(m) && up.contains(&m.id) && !moving.contains(&m.id))
            .take(free)
        {
            propose(ctx, go(m.id, limit as u64)).await?;
        }
        Ok(())
    }

    /// A machine that was told to move and never comes back stops the update too.
    async fn give_up(
        &mut self,
        ctx: &LeaderContext,
        plan: &Plan,
        up: &BTreeSet<MachineId>,
    ) -> Result<()> {
        self.silent
            .retain(|id, _| !up.contains(id) && plan.moving.iter().any(|m| m.machine == *id));
        for m in &plan.moving {
            let minutes = |d: Duration| d.as_secs() / 60;
            let silent = !up.contains(&m.machine)
                && self
                    .silent
                    .entry(m.machine)
                    .or_insert_with(Instant::now)
                    .elapsed()
                    >= SILENT_TIMEOUT;
            let reason = if silent {
                format!(
                    "the machine has not been reachable for {} minutes",
                    minutes(SILENT_TIMEOUT)
                )
            } else if now_ms() - m.since >= MOVE_TIMEOUT.as_millis() as i64 {
                format!(
                    "the machine did not finish within {} minutes",
                    minutes(MOVE_TIMEOUT)
                )
            } else {
                continue;
            };
            let op = UpdateOp::Failed {
                machine: m.machine,
                attempt: m.attempt,
                reason,
            };
            propose(ctx, op).await?;
        }
        Ok(())
    }
}

/// Whether the voters keep a majority while `machine` restarts. A group too small to spare a
/// voter (one or two) moves all the same once its others are fine: it has no better moment.
/// A standby stays while a voter is missing: it may be the one that takes the vote.
pub(crate) fn quorum_without(
    machine: MachineId,
    voters: &BTreeSet<MachineId>,
    fine: &impl Fn(&MachineId) -> bool,
) -> bool {
    let others = voters.iter().filter(|v| **v != machine);
    let up = others.clone().filter(|v| fine(v)).count();
    up == others.count() || voters.contains(&machine) && up > voters.len() / 2
}
