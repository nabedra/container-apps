//! Owner: C. Plan: Architecture ("Failure handling", "Instances"), Protocol rules
//! ("Unreachable", "Release", "Secrets", "Rollback"), Tests T3, T4.
//!
//! The cluster reconciler: I/O-free, from a [`ClusterSnapshot`] and a clock to the commands
//! that move committed allocations toward the desired state. Scale down and rolling update
//! (stateful pods update in place one at a time, others surge, gated by readiness),
//! drain (decision 24: a stateless copy on a draining or leaving machine goes
//! once its move copy elsewhere is ready and held, [`rollout::retire_moved`]; a stateful one
//! stops first), release (stop intent first), reallocation of stateless instances on machines
//! committed unreachable, `Unknown` for stateful ones.
//!
//! The rules follow `archive/design-review-2026-12-07:specs/allocation/Allocation.tla` (`NeedsRelease`, `ReleaseInstance`,
//! `Reallocate`, `TimerExpire`, `CommitUnreachable`, `HearFrom`). Placing the replacement of a
//! released instance is the scheduler's job (`NeedsAlloc`).
//!
//! Also the unreachable timers: [`Unreachable`] is leader memory, reset at every term.

pub mod rollout; // P3: the rollout planner and task

use crate::leader::{ContactTracker, LeaderContext, LeaderTask};
use crate::scheduler::model::Model;
use crate::state::ClusterSnapshot;
use crate::state::rollout::RolloutInputs;
use crate::types::*;
use async_trait::async_trait;
use std::collections::BTreeSet;
use std::time::Duration;

fn release(r: &AllocationRecord, confirmed: bool) -> Command {
    Command::Release {
        instance: r.instance.clone(),
        generation: r.generation,
        confirmed,
        // The copy: a slot and generation has two while a drain moves it (decision 24).
        allocated_at: Some(r.allocated_at),
    }
}

/// Commands for one pass: `Release` (a stop intent, or the confirmed delete of a stateless
/// instance on a machine committed unreachable). `inputs`: failed rollouts, and when new pods
/// became ready; the release of outdated copies follows [`rollout::retire_outdated`] and
/// [`rollout::plan_stateful_update`].
pub fn reconcile_with(snap: &ClusterSnapshot, inputs: &RolloutInputs, now: Millis) -> Vec<Command> {
    let trials = crate::state::trial::on_trial(snap, &inputs.trials);
    let model = Model::build(snap).with_trials(trials);
    let ready_in_pod = rollout::ready_counts(&model);
    let mut out = Vec::new();
    // OneCopyPerStatefulOrdinal: per stateful pod, at most one ordinal is between its old
    // and new copy.
    let updating: Vec<_> = model
        .all_pods()
        .filter(|p| {
            let slot = |n| InstanceId::new(p.app, p.pod.name.as_str(), n);
            let outdated = |r: &&AllocationRecord| r.generation < p.generation;
            p.own.is_some()
                || (p.stateful
                    && (0..p.replicas).any(|n| model.rows_of(&slot(n)).iter().any(outdated)))
        })
        .collect();
    let in_place: BTreeSet<InstanceId> = updating
        .into_iter()
        .filter_map(|p| {
            let to = |(app, r): &(String, Route)| {
                (app == p.app || r.app.as_deref() == Some(p.app))
                    && crate::net::route_target(&r.target).is_some_and(|(pod, _)| pod == p.pod.name)
            };
            let routed = snap.routes.iter().any(to);
            if p.own.is_some() {
                out.extend(rollout::plan_disk_slots(
                    snap, &model, p, inputs, routed, now,
                ));
                return None;
            }
            rollout::plan_stateful_update(&model, p, inputs, routed, now)
        })
        .collect();
    for (&instance, rows) in &model.rows {
        // A job attempt (`app/<job>.<run>/<attempt>`) is no pod instance, so it is never
        // "desired": its allocation is driven by the job pass (`jobs::job_pass`, `stop_pass`,
        // `release_pass`) and ends with the attempt, never by a stop intent from here.
        if instance.pod.contains('.') {
            continue;
        }
        let p = model.pod_of(instance);
        let desired = model.desired(instance);
        let current = p.map(|p| p.generation);
        for r in rows {
            let machine = model.machines.get(&r.machine);
            // A row whose pod is gone has an unknown volume layout: treat it as stateful, so it
            // is never deleted without its machine's report (G07).
            let stateful = model.version_of(r).is_none_or(|p| p.stateful);
            let ready = ready_in_pod
                .get(&(instance.app.as_str(), instance.pod.as_str()))
                .copied()
                .unwrap_or(0);
            // 1.3.1: which version has the slot is said by its row.
            let by_slot = p.is_some_and(|p| p.own.is_some());
            // 1.2.12: the last version that served stays until a newer one works.
            if desired
                && !by_slot
                && p.is_some_and(|p| rollout::keeps_place(&model, p, rows, r, ready, inputs, now))
            {
                continue;
            }
            // Failure handling: a stateless instance on a machine committed unreachable is
            // deleted without the removal report and scheduled again
            // (ReallocateOnlyWhenCommittedUnreachable: the committed flag, never a hint).
            // It goes down `apply`'s unconfirmed path (`confirmed: false`), the only one
            // that deletes without a report; a confirmed `Release` is a machine's report.
            if !stateful && machine.is_some_and(|m| !m.reachable) {
                out.push(release(r, false));
                continue;
            }
            // A stopping row waits for its machine's removal report (rule "Release").
            if r.state != AllocationState::Active {
                continue;
            }
            let draining = machine.is_some_and(|m| {
                matches!(
                    m.state,
                    OperationalState::Draining | OperationalState::Leaving
                )
            });
            let outdated = current.is_some_and(|g| r.generation < g);
            // A copy of the current generation on a machine whose architecture its image does
            // not support: a machine read the image's platform after it was placed there
            // (`RecordImagePlatform`). It goes; the scheduler places it where the image runs,
            // or it stays pending.
            let misplaced = model.version_of(r).is_some_and(|p| {
                r.generation == p.generation && machine.is_some_and(|m| !p.runs_on(m))
            });
            let needs_release = if !desired || (draining && (stateful || by_slot)) || misplaced {
                // Not wanted, or a slot with a persistent volume on a machine being vacated:
                // stop, then start (its volume moves with it). Or misplaced (above).
                true
            } else if by_slot {
                false // `rollout::plan_disk_slots` above
            } else if let Some(p) = p.filter(|p| p.reserve.is_some()) {
                // 1.2.12: the version before has slots of its own.
                rollout::retire_beside(&model, p, rows, r, ready, inputs, now)
            } else if !stateful && rollout::retire_after_trial(&model, r, inputs) {
                // The version before serves the slot.
                true
            } else if draining {
                // Drain (decision 24): surge, then retire. The copy goes once a replacement
                // on a machine that keeps it is ready and held healthy (the rollout rule).
                rollout::retire_moved(&model, rows, r, ready, inputs, now)
            } else if model.zones.enabled()
                && !stateful
                && !outdated
                && rows.iter().any(|q| {
                    q.generation == r.generation
                        && q.allocated_at != r.allocated_at
                        && q.state == AllocationState::Active
                })
            {
                // A relocation is a same-generation surge. Keep the original until the
                // new copy serves, and abandon a move whose destination went away.
                let accepts = |q: &AllocationRecord| {
                    model.machines.get(&q.machine).is_some_and(|m| {
                        m.eligible() && model.zones.allows(m, snap.controllers.contains(&m.id))
                    })
                };
                let preferred = rows.iter().any(|q| {
                    q.generation == r.generation
                        && q.state == AllocationState::Active
                        && accepts(q)
                        && (q.allocated_at > r.allocated_at || !accepts(r))
                });
                preferred && rollout::retire_moved(&model, rows, r, ready, inputs, now)
            } else if let (true, Some(g), false) = (outdated, current, stateful) {
                // Surge (WorkloadRollout `RequestStop`), 1.1.0 rules (P3): a newer copy is
                // ready and held healthy first, or this
                // outdated copy serves nothing. A newer generation committed mid-surge (a
                // secret rotation, CON-019) leaves the surge outdated too: without this,
                // neither copy is ever released and the rollout stalls.
                // Under a halted rollout a drain moves the older copy itself (decision 24): a
                // drain that ended mid-move leaves two kept copies of it, and one goes.
                rollout::retire_outdated(&model, rows, r, g, ready, inputs, now)
                    || rollout::retire_duplicate(&model, rows, r)
            } else if outdated {
                // In place, one at a time: no other ordinal of the pod is in transition.
                if in_place.contains(instance) {
                    out.push(Command::ReplaceSlot {
                        instance: instance.clone(),
                        generation: r.generation,
                        allocated_at: r.allocated_at,
                    });
                    continue;
                }
                false
            } else {
                // Two kept copies of one generation (a drain that ended while it moved the
                // slot; `drain::finish_drain` retires the extra one itself): one goes. Or what
                // a failed rollout left beside an older copy.
                rollout::retire_duplicate(&model, rows, r)
                    || (!stateful && rollout::retire_failed(&model, rows, r, inputs))
            };
            if needs_release {
                out.push(release(r, false));
            }
        }
    }
    out
}

/// Decision 56: the copies to place again at once, (instance, generation, allocated_at): a
/// stateless app pod (never a job or handler attempt, FT-029), active and still `scheduled`,
/// on a machine the leader's failure detection suspects (`ClusterSnapshot::suspected`) that is
/// still committed reachable (an unreachable one is released above). The caller drops the
/// ones whose machine sent a start receipt: a pod the machine started waits for the
/// committed `reschedule_delay` like any running pod; `apply` checks all of it again.
pub fn unacknowledged_on_suspected(snap: &ClusterSnapshot) -> Vec<(InstanceId, u64, LogIndex)> {
    if snap.suspected.is_empty() {
        return Vec::new();
    }
    let model = Model::build(snap);
    snap.allocations
        .iter()
        .filter(|r| {
            r.state == AllocationState::Active
                && r.status == CommittedStatus::Scheduled
                && !r.instance.pod.contains('.')
                && snap.suspected.contains(&r.machine)
                && model.machines.get(&r.machine).is_some_and(|m| m.reachable)
                && model.version_of(r).is_some_and(|p| !p.stateful)
        })
        .map(|r| (r.instance.clone(), r.generation, r.allocated_at))
        .collect()
}

/// Leaving machines that hold no allocation any more: their removal may proceed.
pub fn leavable(snap: &ClusterSnapshot) -> Vec<MachineId> {
    let busy: BTreeSet<MachineId> = snap.allocations.iter().map(|a| a.machine).collect();
    snap.machines
        .iter()
        .filter(|m| m.state == OperationalState::Leaving && !busy.contains(&m.id))
        .map(|m| m.id)
        .collect()
}

/// Rule "Unreachable": per-machine timers measured within the current term.
#[derive(Debug, Default)]
pub struct Unreachable {
    /// Term start (every timer starts here at the latest).
    pub term_start: Millis,
    /// When this term first saw each machine. A machine that joins during the term gets its
    /// full `delay` from then: without it, a machine enrolled long after the term started and
    /// not yet heard from (its daemon restarting right after enrolment) would be committed
    /// unreachable at once.
    first_seen: std::collections::HashMap<MachineId, Millis>,
    /// When this leader's quorum last came back in this term after an outage. While no quorum
    /// acknowledged the leader it could hear nobody officially, so every timer starts again
    /// here, as at a term start.
    quorum_back: Millis,
}

impl Unreachable {
    pub fn start_term(&mut self, now: Millis) {
        self.term_start = now;
        self.first_seen.clear();
        self.quorum_back = 0;
    }
    /// The quorum came back at `at` (never moves backwards).
    pub fn quorum_regained(&mut self, at: Millis) {
        self.quorum_back = self.quorum_back.max(at);
    }

    fn due_for_machines(
        &mut self,
        machines: &[MachineRecord],
        last_contact: &dyn Fn(MachineId) -> Option<Millis>,
        delay_ms: i64,
        now: Millis,
    ) -> Vec<Command> {
        self.first_seen
            .retain(|id, _| machines.iter().any(|m| m.id == *id));
        for m in machines {
            self.first_seen.entry(m.id).or_insert(now);
        }
        let set = |id: MachineId, reachable: bool| Command::SetMachineState {
            id,
            state: None,
            reachable: Some(reachable),
            joined: None,
            labels: None,
        };
        let mut out = Vec::new();
        for m in machines {
            // A contact from an earlier term does not count: this leader did not see it.
            let last = last_contact(m.id).filter(|t| *t >= self.term_start);
            if m.reachable {
                let seen = self
                    .first_seen
                    .get(&m.id)
                    .copied()
                    .unwrap_or(self.term_start);
                let since = last
                    .unwrap_or(self.term_start)
                    .max(self.term_start)
                    .max(self.quorum_back)
                    .max(seen);
                if now.saturating_sub(since) >= delay_ms {
                    out.push(set(m.id, false));
                }
            } else if last.is_some_and(|t| now.saturating_sub(t) < delay_ms) {
                out.push(set(m.id, true));
            }
        }
        out
    }
}

/// A wake-up of the reconciler task at a given time, besides commits and its period.
type WakeAt = tokio::sync::watch::Sender<Option<tokio::time::Instant>>;

/// Leader task wrapping [`reconcile_with`], plus the removal of a leaving
/// machine once it is empty and no longer in the Raft membership (the voter task replaces
/// a leaving voter first). Besides commits it wakes up when a replacement pod's healthy hold
/// ends ([`rollout::next_hold_end`]): that is when its old copy may go, and no commit says so.
pub struct ReconcilerTask {
    /// The next hold end, set by every pass.
    hold_ends: WakeAt,
    /// Nothing to release, to report or to wait for.
    quiet: crate::state::Quiet,
}

impl Default for ReconcilerTask {
    fn default() -> ReconcilerTask {
        ReconcilerTask {
            hold_ends: tokio::sync::watch::channel(None).0,
            quiet: Default::default(),
        }
    }
}

/// A little after a hold ends, so the pass reads it as ended.
const HOLD_WAKE_MARGIN: Duration = Duration::from_millis(20);

#[async_trait]
impl LeaderTask for ReconcilerTask {
    fn name(&self) -> &'static str {
        "cluster-reconciler"
    }
    fn interval(&self, cfg: &crate::NodeConfig) -> Duration {
        cfg.reconcile_interval
    }
    fn wake_on_commit(&self) -> Option<crate::state::DispatchWake> {
        Some(crate::state::DispatchWake::Reconciliation)
    }
    /// Commits, and the hold end the last pass found. The forwarding task ends with the term
    /// (when the task loop drops the receiver).
    fn wake_updates(&self, ctx: &LeaderContext) -> Option<tokio::sync::watch::Receiver<()>> {
        let mut commits = self
            .wake_on_commit()
            .map(|wake| ctx.state.dispatch_changes(wake))?;
        let mut holds = self.hold_ends.subscribe();
        let (tx, rx) = tokio::sync::watch::channel(());
        tokio::spawn(async move {
            let mut due: Option<tokio::time::Instant> = *holds.borrow_and_update();
            let mut commits_open = true;
            loop {
                let at = due.unwrap_or_else(tokio::time::Instant::now);
                tokio::select! {
                    _ = tx.closed() => return,
                    r = commits.changed(), if commits_open => match r {
                        Ok(()) => {
                            tx.send_replace(());
                        }
                        Err(_) => commits_open = false,
                    },
                    r = holds.changed() => {
                        if r.is_err() {
                            return;
                        }
                        due = *holds.borrow_and_update();
                    }
                    _ = tokio::time::sleep_until(at), if due.is_some() => {
                        due = None;
                        tx.send_replace(());
                    }
                }
            }
        });
        Some(rx)
    }
    async fn start_term(&mut self, ctx: &LeaderContext) -> crate::Result<()> {
        crate::scheduler::liveness::register(ctx);
        Ok(())
    }
    async fn tick(&mut self, ctx: &LeaderContext) -> crate::Result<()> {
        let state = ctx.state.clone();
        let quiet = self.quiet.clone();
        let work = move || {
            let snap = state.snapshot()?;
            if quiet.covers(&snap) {
                return Ok(None);
            }
            let mut inputs = state.rollout_inputs()?;
            let now = now_ms();
            if snap.machines.iter().any(|m| !m.reachable) {
                inputs.lost = state.lost_since(now - rollout::LOST_MS)?;
            }
            let mut commands = reconcile_with(&snap, &inputs, now);
            // Decision 56: a pod its suspected machine never acknowledged is placed again now.
            let unacknowledged = unacknowledged_on_suspected(&snap);
            let started = state.started(&unacknowledged)?;
            commands.extend(
                unacknowledged
                    .into_iter()
                    .filter(|key| !started.contains(key))
                    .map(
                        |(instance, generation, allocated_at)| Command::ReleaseUnacknowledged {
                            instance,
                            generation,
                            allocated_at,
                        },
                    ),
            );
            let hold_end = rollout::next_hold_end(&snap, &inputs, now)
                .map(|end| Duration::from_millis(u64::try_from(end - now).unwrap_or(0)));
            let leaving = leavable(&snap);
            Ok::<_, crate::Error>(Some((snap, commands, leaving, hold_end)))
        };
        let Some((snap, commands, leaving, hold_end)) =
            crate::scheduler::placement_work(work).await??
        else {
            return Ok(());
        };
        if commands.is_empty() && leaving.is_empty() && hold_end.is_none() {
            self.quiet.note(&snap);
        }
        self.hold_ends.send_replace(
            hold_end.map(|wait| tokio::time::Instant::now() + wait + HOLD_WAKE_MARGIN),
        );
        let mut first_err = None;
        for (cmd, res) in commands
            .iter()
            .zip(ctx.propose_each(commands.clone()).await)
        {
            match res {
                Ok(Ok(_)) => {}
                Ok(Err(e)) => tracing::debug!(?cmd, "reconciler proposal rejected: {e}"),
                Err(e) => {
                    first_err.get_or_insert(e);
                }
            }
        }

        // Leave: an empty leaving machine that holds no Raft seat is removed.
        let membership = ctx.raft.membership();
        for id in leaving {
            if membership.voters.contains(&id) || membership.learners.contains(&id) {
                continue;
            }
            match ctx
                .propose(Command::RemoveMachine { id, force: false })
                .await
            {
                // `machine.left` is emitted by `apply(RemoveMachine)` itself.
                Ok(Ok(_)) => {}
                Ok(Err(e)) => tracing::debug!(machine = %id, "remove rejected: {e}"),
                Err(e) => {
                    first_err.get_or_insert(e);
                }
            }
        }
        match first_err {
            Some(e) => Err(e),
            None => Ok(()),
        }
    }
}

/// Leader task for rule "Unreachable": feeds SWIM `alive` hints into the contact tracker and
/// commits `reachable` changes. Failure handling then acts on the committed flag only.
#[derive(Default)]
pub struct UnreachableTask {
    pub timers: Unreachable,
}

fn touch_alive(ctx: &LeaderContext, contact: &ContactTracker, now: Millis) {
    contact.touch(ctx.me, now);
    for member in ctx.swim.members() {
        if member.liveness == crate::swim::Liveness::Alive {
            contact.touch(member.id, now);
        }
    }
}

#[async_trait]
impl LeaderTask for UnreachableTask {
    fn name(&self) -> &'static str {
        "unreachable"
    }
    fn interval(&self, cfg: &crate::NodeConfig) -> Duration {
        cfg.reconcile_interval
    }
    async fn start_term(&mut self, _ctx: &LeaderContext) -> crate::Result<()> {
        self.timers.start_term(now_ms());
        Ok(())
    }
    async fn tick(&mut self, ctx: &LeaderContext) -> crate::Result<()> {
        let now = now_ms();
        touch_alive(ctx, &ctx.contact, now);
        // Decided only while a quorum acknowledges this leader, and timed from its return:
        // a decision taken without one (every machine looks silent) is never proposed, and
        // the first pass after an outage does not count the outage (FT-015).
        let quorum = ctx
            .raft
            .quorum_lease(ctx.term)
            .ok_or_else(|| crate::Error::unavailable(crate::raft::NOT_LEADER))?;
        if !quorum.holds {
            tracing::debug!("no quorum confirmed this leader: reachability waits for it");
            return Ok(());
        }
        if let Some(at) = quorum.regained_at {
            self.timers.quorum_regained(at);
        }
        let state = ctx.state.clone();
        let machines = crate::probe::blocking(move || state.machine_records())
            .await
            .map_err(crate::Error::internal)??;
        let delay = i64::try_from(ctx.cfg.reschedule_delay.as_millis()).unwrap_or(i64::MAX);
        let contact = ctx.contact.clone();
        let commands = self
            .timers
            .due_for_machines(&machines, &|id| contact.last(id), delay, now);
        let mut first_err = None;
        for cmd in commands {
            let (id, reachable) = match &cmd {
                Command::SetMachineState {
                    id,
                    reachable: Some(r),
                    ..
                } => (*id, *r),
                _ => continue,
            };
            match ctx.propose(cmd).await {
                // `machine.ready` / `machine.lost` are emitted by `apply(SetMachineState)`.
                Ok(Ok(_)) => {
                    tracing::info!(machine = %id, reachable, "committed machine reachability");
                }
                Ok(Err(e)) => tracing::debug!(machine = %id, "reachability change rejected: {e}"),
                Err(e) => {
                    first_err.get_or_insert(e);
                }
            }
        }
        match first_err {
            Some(e) => Err(e),
            None => Ok(()),
        }
    }
}
