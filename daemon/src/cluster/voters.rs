//! The leader chooses one complete voting group. A heartbeat observes only
//! the current group. The shared machine rows change on a committed edit and
//! trigger a recount, independently of deploy or report volume.
use crate::leader::{LeaderContext, LeaderTask};
use crate::raft::{Membership, RaftHandle, VoterView};
use crate::state::{ClusterSnapshot, Rows, StateReader, machines};
use crate::types::{MachineId, MachineRecord, OperationalState};
use crate::{Error, Result};
use async_trait::async_trait;
use std::cmp::Reverse;
use std::collections::{BTreeMap, BTreeSet};
use std::time::{Duration, Instant};

pub(crate) const LOSS: Duration = Duration::from_secs(300);
const MAX_STANDBYS: usize = 2;

pub(crate) fn target<'a>(machines: impl IntoIterator<Item = &'a MachineRecord>) -> usize {
    if machines
        .into_iter()
        .filter(|m| m.joined && m.state != OperationalState::Leaving)
        .nth(2)
        .is_some()
    {
        3
    } else {
        1
    }
}

fn staying(m: &MachineRecord) -> bool {
    m.joined
        && matches!(
            m.state,
            OperationalState::Active | OperationalState::Cordoned
        )
}

fn machine(snap: &ClusterSnapshot, id: MachineId) -> Option<&MachineRecord> {
    snap.machines.range(|m| m.id.cmp(&id)).next()
}

fn zone(m: &MachineRecord) -> Option<&str> {
    m.info.facts.zone.as_deref().filter(|z| !z.is_empty())
}

pub(crate) struct Health {
    pub ready: usize,
    pub target: usize,
    pub zones: usize,
    pub action: String,
    pub blocker: Option<String>,
}

/// Status remains readable without a leader. A replica that cannot hear
/// a quorum can attest only to its own vote.
pub(crate) fn status(
    state: &StateReader,
    raft: &RaftHandle,
    membership: &Membership,
    quorum: bool,
) -> Result<Health> {
    let machines = state.machine_records()?;
    let target = target(&machines);
    let voters: Vec<_> = machines
        .iter()
        .filter(|m| membership.voters.contains(&m.id))
        .collect();
    let ready = voters
        .iter()
        .filter(|m| {
            m.id == raft.me()
                || (quorum
                    && m.joined
                    && m.reachable
                    && raft.acked_within(m.id, Duration::from_secs(5)) != Some(false))
        })
        .count();
    let zones = voters
        .iter()
        .filter_map(|m| zone(m))
        .collect::<BTreeSet<_>>()
        .len();
    let staying = voters.iter().filter(|m| staying(m)).count();
    let current = membership.voters.len();
    let mut health = Health {
        ready,
        target,
        zones,
        action: "steady".into(),
        blocker: None,
    };
    if !quorum {
        health.action = "wait".into();
        health.blocker = Some("lost majority".into());
    } else if current > target {
        health.action = "shrink".into();
    } else if staying < target {
        health.action = if current < target { "grow" } else { "replace" }.into();
        let controllers = state.trusted_machines()?;
        let spare = controllers
            .iter()
            .filter(|m| !membership.voters.contains(&m.id) && m.eligible())
            .map(|m| {
                raft.voter_excluded(m.id)
                    .map(|excluded| usize::from(!excluded))
            })
            .sum::<Result<usize>>()?;
        let missing = target.saturating_sub(staying + spare);
        if let Some(id) = state.controller_moving()? {
            health.blocker = Some(format!("waiting for controller {id} to finish its update"));
        } else if !super::activation::pending_promotions(state)?.is_empty() {
            health.action = "prepare controllers".into();
            health.blocker = Some("waiting for controller activation".into());
        } else if missing == 0 {
            // The leader takes only some of the controllers that are up.
            let snap = state.cron_inputs()?;
            let fit = candidates(state, raft, &snap, membership, false)?.len();
            health.blocker = Some(
                if staying + fit >= target {
                    "standbys catching up"
                } else {
                    "a controller runs another version, is outside the configured zones or is not activated yet"
                }
                .into(),
            );
        } else {
            let automatic = state.automatic_machines()?;
            let workers = machines
                .iter()
                .filter(|m| m.eligible() && !controllers.iter().any(|c| c.id == m.id));
            let active = workers.clone().any(|m| automatic.contains(&m.id));
            let floor = state
                .machine_bounds()?
                .is_some_and(|b| workers.count() as u64 <= b.min);
            if active && floor {
                health.blocker = Some("waiting for worker capacity".into());
            } else if active {
                let snap = state.snapshot()?;
                let eligible = candidates(state, raft, &snap, membership, true)?;
                if eligible.iter().any(|c| {
                    !c.trusted && super::activation::check_promotion(state, c.machine.id).is_ok()
                }) {
                    health.action = "prepare controllers".into();
                } else {
                    health.blocker = Some(
                        "waiting for a compatible host with safe placement and spare resources"
                            .into(),
                    );
                }
            } else {
                health.blocker = Some(format!(
                    "need {missing} trusted machine{}",
                    if missing == 1 { "" } else { "s" }
                ));
            }
        }
    } else if ready < current {
        health.action = "observe voter loss".into();
        health.blocker = Some("waiting for sustained loss or recovery".into());
    } else if target == 3 && zones < target {
        health.blocker = Some("reduced zone protection".into());
    }
    Ok(health)
}

/// (1.3.2) Whether controllers that are up complete the voting group soon.
pub(crate) fn growing(
    state: &StateReader,
    raft: &RaftHandle,
    members: &Membership,
) -> Result<bool> {
    let mut snap = state.cron_inputs()?;
    let missing = target(&snap.machines).saturating_sub(members.voters.len());
    if missing == 0 {
        return Ok(false);
    }
    machines::fill_liveness(state, &mut snap);
    Ok(
        candidates(state, raft, &snap, members, false)?.len() >= missing
            || !super::activation::pending_promotions(state)?.is_empty(),
    )
}

#[derive(Default)]
pub struct VoterTask {
    previous: Option<Rows<MachineRecord>>,
    target: usize,
    automatic: bool,
    /// The committed row revision catches recovery and renewed loss between ticks.
    loss: BTreeMap<MachineId, (u64, Instant)>,
    observed: Option<(Instant, Option<i64>)>,
    /// Both learners must have copied the same recorded commit. A new
    /// membership revision or a new leader starts a new catch-up pass.
    copying: Option<(u64, u64)>,
    saved: Option<u64>,
}

#[async_trait]
impl LeaderTask for VoterTask {
    fn name(&self) -> &'static str {
        "voters"
    }
    fn interval(&self, cfg: &crate::NodeConfig) -> Duration {
        (cfg.raft_heartbeat * 4).max(Duration::from_millis(200))
    }

    async fn tick(&mut self, ctx: &LeaderContext) -> Result<()> {
        let view = ctx.raft.voter_view(ctx.term)?;
        if self.saved != Some(view.revision) {
            let addrs = super::voter_addrs(&ctx.raft, &ctx.state)?;
            super::store_voters(&ctx.local, &addrs)?;
            self.saved = Some(view.revision);
        }
        let Some(lease) = ctx.raft.quorum_lease(ctx.term).filter(|l| l.holds) else {
            self.loss.clear();
            self.observed = None;
            return Ok(());
        };
        let mut snap = ctx.state.cron_inputs()?;
        if self
            .previous
            .as_ref()
            .is_none_or(|rows| !rows.same_version(&snap.machines))
        {
            self.target = target(&snap.machines);
            self.automatic = !ctx.state.automatic_machines()?.is_empty();
            self.previous = Some(snap.machines.clone());
        }
        if self.copying.is_none_or(|(idx, _)| idx != view.revision) {
            self.copying = Some((view.revision, view.commit));
        }
        let lost = self.observe(ctx, &snap, &view.membership, lease.regained_at);
        if let Some(target) = &view.joint_target {
            return self
                .change(ctx, &view, target, None, "finish joint configuration")
                .await;
        }
        let members = &view.membership;
        for &id in &members.learners {
            if machine(&snap, id).is_none_or(|m| !staying(m)) {
                return ctx.raft.remove_learner(id).await;
            }
        }
        // (1.3.2) An open update does not hold a change back, only a controller that moves now.
        // `update::cluster` gives it up when it is lost, and moves none while the group changes
        // or misses a voter.
        if ctx.state.controller_moving()?.is_some() {
            return Ok(());
        }
        let mut keep: BTreeSet<_> = members
            .voters
            .iter()
            .copied()
            .filter(|id| machine(&snap, *id).is_some_and(staying))
            .collect();
        let leaving = keep.len() != members.voters.len();
        if keep.len() > self.target {
            // Prefer a healthy incumbent leader on shrink. When it is
            // leaving, the same ordering elects a continuing voter first.
            let mut survivors: Vec<_> = keep
                .iter()
                .copied()
                .filter(|id| {
                    machine(&snap, *id).is_some_and(|m| m.reachable)
                        && (*id == ctx.me || ctx.raft.is_caught_up(*id))
                })
                .collect();
            // A pre-upgrade replacement can leave four voters. Never shrink
            // that group to one or drop a missing voter merely for being down.
            if self.target > 1 && survivors.len() != keep.len() {
                return Ok(());
            }
            survivors.sort_by_key(|id| (*id != ctx.me, *id));
            let next: BTreeSet<_> = survivors.into_iter().take(self.target).collect();
            if next.len() == self.target {
                return self.change(ctx, &view, &next, None, "planned shrink").await;
            }
            return Ok(());
        }
        let lost = lost.filter(|_| !leaving && keep.len() == self.target);
        if let Some((id, _)) = lost {
            keep.remove(&id);
        }
        // A sole voter can leave through a caught-up successor even with
        // hundreds of worker-only peers. Finish that handover separately
        // from ordinary growth and keep reporting the actual target.
        let departing = members
            .voters
            .iter()
            .any(|id| machine(&snap, *id).is_none_or(|m| m.state == OperationalState::Leaving));
        let goal = if departing && members.voters.len() <= 2 {
            1
        } else {
            self.target
        };
        let need = goal.saturating_sub(keep.len());
        if need == 0 && leaving {
            return self
                .change(ctx, &view, &keep, None, "planned departure")
                .await;
        }
        let warm = members.learners.len() < MAX_STANDBYS
            && snap.controllers.len() > members.learners.len() + members.voters.len();
        if (need == 0 && !warm)
            || (!departing && !self.automatic && snap.controllers.len() <= members.voters.len())
        {
            return Ok(());
        }
        machines::fill_liveness(&ctx.state, &mut snap);
        let mut choices = candidates(&ctx.state, &ctx.raft, &snap, members, need > 0)?;
        let mut covered: BTreeSet<_> = keep
            .iter()
            .filter_map(|id| machine(&snap, *id).and_then(zone))
            .collect();
        while keep.len() < goal || need == 0 {
            let Some((at, _)) = choices
                .iter()
                .enumerate()
                .filter(|(_, c)| need > 0 || !members.learners.contains(&c.machine.id))
                .max_by_key(|(_, c)| {
                    (
                        c.ready,
                        zone(c.machine).is_some_and(|z| !covered.contains(z)),
                        c.trusted,
                        c.newest,
                        c.spare,
                        Reverse(c.machine.id),
                    )
                })
            else {
                // A deliberate departure can finish without a spare. A
                // failure or drain never authorizes this smaller group.
                if departing
                    && !keep.is_empty()
                    && keep.iter().all(|id| members.voters.contains(id))
                {
                    return self
                        .change(ctx, &view, &keep, None, "planned departure with a shortage")
                        .await;
                }
                return Ok(());
            };
            let next = choices.swap_remove(at);
            let id = next.machine.id;
            if !next.trusted {
                if !super::activation::pending_promotions(&ctx.state)?.is_empty() {
                    return Ok(());
                }
                if super::activation::check_promotion(&ctx.state, id).is_err() {
                    continue;
                }
                tracing::info!(revision = view.revision, %id, ?lost, "authorize a missing controller");
                return super::activation::promote(ctx, id).await;
            }
            if !members.learners.contains(&id) {
                tracing::info!(revision = view.revision, %id, ?lost, "copy committed state to standby");
                return ctx.raft.add_learner(id, next.machine.info.advertise).await;
            }
            keep.insert(id);
            if let Some(z) = zone(next.machine) {
                covered.insert(z);
            }
        }
        if keep
            .iter()
            .any(|id| !members.voters.contains(id) && !ctx.raft.is_caught_up(*id))
        {
            return Ok(());
        }
        let reason = if lost.is_some() {
            "sustained loss of reachability and replication"
        } else if leaving {
            "planned departure"
        } else {
            "growth"
        };
        self.change(ctx, &view, &keep, lost, reason).await
    }
}

impl VoterTask {
    fn observe(
        &mut self,
        ctx: &LeaderContext,
        snap: &ClusterSnapshot,
        members: &Membership,
        regained: Option<i64>,
    ) -> Option<(MachineId, u64)> {
        let now = Instant::now();
        let gap = self.interval(&ctx.cfg) * 2;
        if self
            .observed
            .replace((now, regained))
            .is_none_or(|(at, epoch)| epoch != regained || now.duration_since(at) > gap)
        {
            self.loss.clear();
        }
        self.loss.retain(|id, _| members.voters.contains(id));
        for &id in &members.voters {
            let failed = machine(snap, id).filter(|m| {
                id != ctx.me
                    && staying(m)
                    && !m.reachable
                    && ctx
                        .raft
                        .acked_within(id, gap.max(ctx.cfg.raft_catch_up_window))
                        == Some(false)
            });
            if let Some(m) = failed {
                let since = self.loss.entry(id).or_insert((m.changed_at, now));
                if since.0 != m.changed_at {
                    *since = (m.changed_at, now);
                }
            } else {
                self.loss.remove(&id);
            }
        }
        self.loss
            .iter()
            .find(|(_, (_, at))| now.duration_since(*at) >= LOSS)
            .map(|(id, (changed, _))| (*id, *changed))
    }

    async fn change(
        &self,
        ctx: &LeaderContext,
        view: &VoterView,
        target: &BTreeSet<MachineId>,
        lost: Option<(MachineId, u64)>,
        reason: &'static str,
    ) -> Result<()> {
        let through = self.copying.map_or(view.commit, |(_, point)| point);
        let mut proposed = target.clone();
        if !target.contains(&ctx.me) {
            if let Some(to) = target
                .iter()
                .copied()
                .find(|id| view.membership.voters.contains(id) && ctx.raft.is_caught_up(*id))
            {
                tracing::info!(revision = view.revision, %to, reason, "hand over leadership");
                return ctx.raft.transfer_leader(to).await;
            }
            // A sole departing voter needs one temporary joint owner before
            // it can hand over. Ordinary growth always proposes all three.
            if view.membership.voters.len() != 1 || target.len() != 1 {
                return Err(Error::unavailable("waiting for a continuing voter"));
            }
            proposed.insert(ctx.me);
        }
        tracing::info!(revision = view.revision, old = ?view.membership.voters, ?proposed,
            ?lost, through, reason, "propose voting group");
        ctx.raft
            .set_voters(ctx.term, view, &proposed, through, lost)
            .await?;
        tracing::info!(
            revision = view.revision,
            ?proposed,
            reason,
            "voting group confirmed"
        );
        Ok(())
    }
}

struct Candidate<'a> {
    machine: &'a MachineRecord,
    trusted: bool,
    ready: bool,
    /// It runs the version the cluster moves to, or the only one there is.
    newest: bool,
    spare: (i128, i128, i128),
}

fn candidates<'a>(
    state: &StateReader,
    raft: &RaftHandle,
    snap: &'a ClusterSnapshot,
    membership: &Membership,
    missing: bool,
) -> Result<Vec<Candidate<'a>>> {
    let automatic = if missing {
        state.automatic_machines()?
    } else {
        BTreeSet::new()
    };
    let worker_room = !automatic.is_empty()
        && state.machine_bounds()?.is_none_or(|b| {
            snap.machines
                .iter()
                .filter(|m| m.eligible() && !snap.controllers.contains(&m.id))
                .count() as u64
                > b.min
        });
    let versions = state.voter_versions()?;
    let mut out = Vec::new();
    for m in &snap.machines {
        let trusted = snap.controllers.contains(&m.id);
        if membership.voters.contains(&m.id)
            || !snap.placeable(m)
            || !versions.contains(&m.info.daemon_version)
            || (!trusted && (!worker_room || !automatic.contains(&m.id)))
            || (trusted
                && (state.promotion_notice(m.id)?.is_some() || raft.voter_excluded(m.id)?))
        {
            continue;
        }
        if snap.zones.enabled() {
            if !crate::state::zones::aws_zone(m).is_some_and(|z| snap.zones.configured.contains(z))
            {
                continue;
            }
            // A worker with live allocations, ingress or a retained disk
            // cannot become a dedicated controller in place.
            if !trusted
                && (crate::proxy::is_ingress(m)
                    || snap.allocations.iter().any(|a| a.machine == m.id)
                    || state.holds_local_persistent(m.id)?)
            {
                continue;
            }
        }
        let spare = state.read(|c| {
            let allocated = machines::allocated_on(c, m.id, machines::Volumes::Declared)?;
            Ok(machines::resources(&m.info, true, &snap.handler_reserve, allocated).available())
        })?;
        // Promotion needs room on a worker. A controller already holds back what
        // the daemon uses, so apps that fill it cost it its place in the order,
        // never its vote.
        if !trusted && (spare.0 <= 0 || spare.1 <= 0 || spare.2 <= 0) {
            continue;
        }
        out.push(Candidate {
            machine: m,
            trusted,
            ready: membership.learners.contains(&m.id) && raft.is_caught_up(m.id),
            newest: versions.last() == Some(&m.info.daemon_version),
            spare,
        });
    }
    Ok(out)
}
