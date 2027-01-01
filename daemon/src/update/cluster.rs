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
//! (`raft::voters`). Neither waits for the other for good: a change that is open is finished
//! whatever the update does, and a move ends by itself: done, failed or, when the controller
//! is lost, given up. The release may be what took it down, so the others go on without it only
//! while a controller that runs the target is reachable. Else the update stays stopped.

use super::SignedRelease;
use super::release::Release;
use super::source::{Problem, Source};
use crate::Result;
use crate::cluster::voters::LOSS;
use crate::leader::{LeaderContext, LeaderTask};
use crate::scheduler::liveness::failure_detection_period;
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

/// How the reason starts for a controller that was lost or removed while it moved: the update
/// goes on by itself once a controller that runs the target is reachable.
const LOST: &str = "it was lost on its way to nca";
/// The same for one that ran the target already, as the last that could be reached.
const LOST_AFTER: &str = "was lost or removed after it moved to nca";

/// Why such a controller is given up. `proven`: another one that runs `version` is reachable.
pub(crate) fn lost(version: &str, proven: bool) -> String {
    let next = "`nca update` tries again once the voting group is whole";
    if proven {
        format!(
            "{LOST} {version}; the others go on while a controller that runs it is reachable, \
             else {next}"
        )
    } else {
        format!("{LOST} {version} and no reachable controller runs {version} yet: {next}")
    }
}

/// Why the update stops when the last reachable controller that runs `version` is removed.
pub(crate) fn lost_after(version: &str) -> String {
    format!(
        "{LOST_AFTER} {version}, and no other reachable controller runs {version}: `nca update` \
         tries again once the voting group is whole"
    )
}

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
    /// Since when this machine leads.
    leads: Option<Instant>,
    /// The scheduled check that runs now, beside the moves.
    checking: Option<tokio::task::JoinHandle<()>>,
    /// Since when a machine that moves is not reachable.
    silent: HashMap<MachineId, Instant>,
    /// Since when a voter waits for its turn because the voting group grows.
    growing: Option<Instant>,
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
        self.leads.get_or_insert_with(Instant::now);
        let plan = ctx.state.update_plan()?;
        self.schedule(ctx, &plan).await?;
        match &plan.target {
            Some(target) => self.advance(ctx, &plan, target).await,
            None => {
                self.silent.clear();
                self.growing = None;
                Ok(())
            }
        }
    }
}

async fn propose(ctx: &LeaderContext, op: UpdateOp) -> Result<()> {
    ctx.propose(Command::Update { op }).await??;
    Ok(())
}

/// Goes on with the release that the cluster was moving to, as a check does that finds it again.
/// One that a check would refuse for the machines there are now stays stopped.
async fn go_on(ctx: &LeaderContext, target: &Target) -> Result<()> {
    let (_, versions, architectures) = ctx.state.update_inputs()?;
    let Some(release) = (target.release.verify().ok())
        .filter(|release| release.offers(&versions, &architectures) == Ok(true))
    else {
        return Ok(());
    };
    let found = UpdateFound::Offer {
        version: release.version,
        updates_from: release.updates_from,
        release: target.release.clone(),
        leader: target.leader,
    };
    let by_hand = true;
    let op = UpdateOp::Checked { by_hand, found };
    ctx.raft.go_on(&target.version, op).await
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
        let membership = ctx.raft.membership();
        let voters: BTreeSet<MachineId> = membership.voters.iter().copied().collect();
        // A controller that runs the target and is reachable is the sign that the release works.
        let moved = |m: &&MachineRecord| !older(m) && controllers.contains(&m.id);
        let proven = machines.iter().filter(moved).any(|m| up.contains(&m.id));
        self.give_up(ctx, plan, target, &up, &controllers, proven)
            .await?;
        if target.stopped {
            let says = |text: &str| target.reason.as_ref().is_some_and(|r| r.contains(text));
            if proven && (says(LOST) || says(LOST_AFTER)) {
                return go_on(ctx, target).await;
            }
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
            // Those that moved are all away: this release does not take another one down.
            if !proven && machines.iter().any(|m| moved(&m)) {
                return Ok(());
            }
            // A new leader takes a machine for gone until it hears from it (`scheduler::liveness`),
            // also one that is about to complete the voting group.
            let period = failure_detection_period(&ctx.cfg);
            let heard = |id: &MachineId| {
                up.contains(id)
                    && (*id == ctx.me
                        || !member(id)
                        || ctx.raft.acked_within(*id, period) == Some(true))
            };
            if self.leads.is_some_and(|since| since.elapsed() < period)
                && !controllers.iter().chain(&membership.learners).all(heard)
            {
                return Ok(());
            }
            // A bigger group can spare a voter. One that never gets there does not hold up the
            // update for good.
            if crate::cluster::voters::growing(&ctx.state, &ctx.raft, &membership)? {
                if self.growing.get_or_insert_with(Instant::now).elapsed() < SILENT_TIMEOUT {
                    return Ok(());
                }
            } else {
                self.growing = None;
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

    /// A machine that was told to move and never comes back stops the update too. A controller
    /// is lost as at any other time (`cluster::voters`), and once that is recorded the voting
    /// group can change.
    async fn give_up(
        &mut self,
        ctx: &LeaderContext,
        plan: &Plan,
        target: &Target,
        up: &BTreeSet<MachineId>,
        controllers: &BTreeSet<MachineId>,
        proven: bool,
    ) -> Result<()> {
        // Without its quorum this leader can't tell who is away.
        let quorum = ctx.raft.quorum_lease(ctx.term).is_some_and(|l| l.holds);
        let moves = |id: &MachineId| plan.moving.iter().any(|m| m.machine == *id);
        self.silent
            .retain(|id, _| quorum && moves(id) && !up.contains(id));
        for m in &plan.moving {
            let minutes = |d: Duration| d.as_secs() / 60;
            let id = m.machine;
            let silent = match up.contains(&id) {
                true => Duration::ZERO,
                false => self.silent.entry(id).or_insert_with(Instant::now).elapsed(),
            };
            let reason = if controllers.contains(&id)
                && silent >= LOSS
                && ctx.raft.acked_within(id, LOSS) != Some(true)
            {
                lost(&target.version, proven)
            } else if silent >= SILENT_TIMEOUT {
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
                machine: id,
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
