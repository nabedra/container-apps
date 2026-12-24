//! Owner: P3 (app runtime). The rollout planner and the rollout task
//! (plans/1.1.0/cluster/app.md "Rollouts").
//!
//! - Surge, then retire: the scheduler places a new pod beside every old one at once, as far as
//!   machines and quotas have room (one at a time while a daemon before 1.2.5 may be in the
//!   cluster); [`retire_outdated`] lets an old copy go only once its own replacement is
//!   ready and has stayed healthy for [`HEALTHY_HOLD_MS`], or when it serves nothing itself
//!   and the app keeps a copy. A rollout never takes an app with nothing ready to zero.
//! - Persistent volumes: stop-then-start, one slot at a time ([`plan_stateful_update`], the
//!   one place the volumes package changes).
//! - No room for a surge pod: it is pending without an allocation and counts for nothing.
//! - Failure stops the rollout: [`RolloutTask`] commits `failed` for a generation whose new
//!   pod did not become healthy within [`PROGRESS_DEADLINE_MS`] of its placement or crash
//!   loops; from then on no old pod is retired, they keep serving, the other new pods that are not
//!   ready go ([`retire_failed`]), and a later deploy (a newer generation) supersedes it.

use crate::leader::{LeaderContext, LeaderTask};
use crate::scheduler::model::{Model, PodModel};
use crate::state::ClusterSnapshot;
use crate::state::rollout::{
    CRASH_LOOP_EXITS, HEALTHY_HOLD_MS, PROGRESS_DEADLINE_MS, PodDetail, RolloutInputs, detail_key,
    keeper, pod_id,
};
use crate::types::*;
use async_trait::async_trait;
use std::collections::{BTreeMap, BTreeSet};
use std::time::Duration;

/// Exits count as a crash loop only this long after the pod was placed. An exit is seen at
/// once, and three take about 2.5 s: an app that exits while the database deployed with it still
/// starts would fail its rollout. The start backoff puts the fifth start at about 10 s, and this
/// leaves it the time to become ready.
const CRASH_LOOP_AFTER_MS: Millis = 12_000;

/// Active ready rows per (app, pod), for the never-to-zero rule.
pub(crate) fn ready_counts<'a>(model: &Model<'a>) -> BTreeMap<(&'a str, &'a str), usize> {
    let mut out = BTreeMap::new();
    for (&i, rows) in &model.rows {
        let n = rows
            .iter()
            .filter(|r| r.state == AllocationState::Active && r.status == CommittedStatus::Ready)
            .count();
        *out.entry((i.app.as_str(), i.pod.as_str())).or_insert(0) += n;
    }
    out
}

fn failed(inputs: &RolloutInputs, i: &InstanceId, generation: u64) -> bool {
    inputs
        .failed
        .contains(&(i.app.clone(), i.pod.clone(), generation))
}

/// Whether the reconciler retires `r`, an active outdated copy of a stateless instance
/// (`rows` are the instance's rows, `current` its pod's generation).
pub(crate) fn retire_outdated(
    model: &Model<'_>,
    rows: &[&AllocationRecord],
    r: &AllocationRecord,
    current: u64,
    ready_in_pod: usize,
    inputs: &RolloutInputs,
    now: Millis,
) -> bool {
    // A failed rollout replaces nothing more: the old pods keep serving.
    if failed(inputs, &r.instance, current) {
        return false;
    }
    // The version before is replaced by the wanted one only, not by one whose trial was cut short.
    let trial = model.trial(&r.instance);
    if trial.is_some_and(|t| r.generation <= t.reserve) && r.status == CommittedStatus::Ready {
        return false; // JudgeTrial retires these together.
    }
    let trial = trial.is_some();
    let newer = |q: &AllocationRecord| {
        q.generation > r.generation
            && (!trial || q.generation == current)
            && q.state == AllocationState::Active
            && model.machines.get(&q.machine).is_some_and(|m| m.reachable)
    };
    retire_for(rows, r, newer, ready_in_pod, inputs, now)
}

/// Surge, then retire, for copy `r` against the copies `replaces` names: a ready `r` goes
/// once one of them is ready and has stayed healthy for the hold; an `r` that serves nothing
/// goes once one of them is placed, or while another copy of the pod serves (a newer
/// generation committed mid-surge, CON-019). Never the last copy of an app with nothing
/// ready.
fn retire_for(
    rows: &[&AllocationRecord],
    r: &AllocationRecord,
    replaces: impl Fn(&AllocationRecord) -> bool,
    ready_in_pod: usize,
    inputs: &RolloutInputs,
    now: Millis,
) -> bool {
    if r.status == CommittedStatus::Ready {
        rows.iter().filter(|q| replaces(q)).any(|q| {
            let key = detail_key(q);
            q.status == CommittedStatus::Ready
                && !inputs.traffic_holds.contains_key(&key)
                && PodDetail::held(inputs.details.get(&key), now)
        })
    } else {
        rows.iter().any(|q| replaces(q)) || ready_in_pod > 0
    }
}

/// Propose the due traffic promotions and schedule the next wake, even when the old
/// allocation has already disappeared. Apply verifies the same conditions again.
pub(crate) fn traffic_promotions(
    snap: &ClusterSnapshot,
    inputs: &RolloutInputs,
    now: Millis,
) -> (Vec<Command>, Option<Millis>) {
    let mut commands = Vec::new();
    let mut next: Option<Millis> = None;
    if inputs.traffic_holds.is_empty() {
        return (commands, next);
    }
    let reachable: BTreeSet<_> = snap
        .machines
        .iter()
        .filter(|m| m.joined && m.reachable)
        .map(|m| m.id)
        .collect();
    for allocation in &snap.allocations {
        if allocation.state != AllocationState::Active
            || allocation.status != CommittedStatus::Ready
            || !reachable.contains(&allocation.machine)
        {
            continue;
        }
        let key = detail_key(allocation);
        let Some(&recovered_at) = inputs.traffic_holds.get(&key) else {
            continue;
        };
        let Some(ready_at) = inputs.details.get(&key).and_then(|d| d.ready_since) else {
            continue;
        };
        let at = ready_at.max(recovered_at).saturating_add(HEALTHY_HOLD_MS);
        if at <= now {
            commands.push(Command::PromoteRolloutPod {
                instance: key.0,
                generation: key.1,
                allocated_at: key.2,
            });
        } else {
            next = Some(next.map_or(at, |due| due.min(at)));
        }
    }
    (commands, next)
}

/// Drain (decision 24, COR-016): whether the reconciler retires `r`, an active copy of a
/// stateless slot on a machine being vacated (`rows` are the instance's rows). Its
/// replacement is a copy of the same or a newer generation on a machine that keeps it (the
/// scheduler moves one per pod at a time); `r` goes by the rollout's rule
/// ([`retire_for`]), so the ready pods of an app never fall below its desired count because of
/// a drain. A failed rollout does not hold a drain back: the scheduler moves the copy that
/// serves, of the older generation (`Model::alloc_generation`), and it must still be ready.
pub(crate) fn retire_moved(
    model: &Model<'_>,
    rows: &[&AllocationRecord],
    r: &AllocationRecord,
    ready_in_pod: usize,
    inputs: &RolloutInputs,
    now: Millis,
) -> bool {
    // A version that failed may be ready, and still replaces nothing (1.2.6).
    let sound = |q: &AllocationRecord| {
        q.generation == r.generation
            || !failed(inputs, &q.instance, q.generation)
                && !model.cut_short(q)
                && model
                    .trial(&r.instance)
                    .is_none_or(|t| r.generation > t.reserve)
    };
    let replacement = |q: &AllocationRecord| {
        q.allocated_at != r.allocated_at
            && q.generation >= r.generation
            && sound(q)
            && q.state == AllocationState::Active
            && model.keeps(q.machine)
            && model.machines.get(&q.machine).is_some_and(|m| m.reachable)
    };
    retire_for(rows, r, replacement, ready_in_pod, inputs, now)
}

/// Whether `r`, an active copy on a machine that keeps it, is the extra one of two kept copies
/// of one slot and generation (a drain that failed or was cancelled while it moved the slot):
/// every kept active copy but [`crate::state::rollout::keeper`] goes. The keeper is a ready
/// copy when there is one, so the slot keeps serving.
pub(crate) fn retire_duplicate(
    model: &Model<'_>,
    rows: &[&AllocationRecord],
    r: &AllocationRecord,
) -> bool {
    let kept = || {
        rows.iter().copied().filter(|q| {
            q.generation == r.generation
                && q.state == AllocationState::Active
                && model.keeps(q.machine)
        })
    };
    if kept().count() < 2 {
        return false;
    }
    keeper(kept()).is_some_and(|k| k.allocated_at != r.allocated_at)
}

/// Whether `r`, a copy of the pod's current generation, is a leftover of its failed rollout: not
/// ready, beside the older copy it was to replace. All of them go but the pod the rollout failed
/// for, whose logs and reason stay to be read. The scheduler places none again
/// ([`Model::alloc_generation`]).
pub(crate) fn retire_failed(
    model: &Model<'_>,
    rows: &[&AllocationRecord],
    r: &AllocationRecord,
    inputs: &RolloutInputs,
) -> bool {
    r.status != CommittedStatus::Ready
        && failed(inputs, &r.instance, r.generation)
        && !inputs
            .failed_pods
            .contains(&pod_id(&r.instance, r.allocated_at))
        && !(model.trial(&r.instance).is_some()
            && (model.pod_of(&r.instance)).is_some_and(|p| shows_why(model, p, r, inputs)))
        && rows.iter().any(|q| {
            q.generation < r.generation
                && q.state == AllocationState::Active
                && model.machines.get(&q.machine).is_some_and(|m| m.reachable)
        })
}

/// (1.2.6) Whether `r` is what a trial left beside a pod of the version before that serves its slot:
/// a copy of a version that another deploy cut short, or of one that failed. Of a failed one, the
/// pod it failed for stays, or else one that shows why: its logs are to be read.
pub(crate) fn retire_after_trial(
    model: &Model<'_>,
    r: &AllocationRecord,
    inputs: &RolloutInputs,
) -> bool {
    let (Some(trial), Some(p)) = (model.trial(&r.instance), model.pod_of(&r.instance)) else {
        return false;
    };
    if r.generation <= trial.reserve {
        return false;
    }
    let served = (0..p.replicas)
        .flat_map(|n| model.rows_of(&InstanceId::new(p.app, &p.pod.name, n)))
        .any(|q| {
            q.generation <= trial.reserve
                && q.state == AllocationState::Active
                && q.status == CommittedStatus::Ready
                && model.machines.get(&q.machine).is_some_and(|m| m.reachable)
        });
    if !served || r.generation < p.generation {
        return served;
    }
    failed(inputs, &r.instance, r.generation) && !shows_why(model, p, r, inputs)
}

/// Whether `r` is the pod of the failed version of `p` that stays: the one it failed for, else one
/// that is not ready, else the oldest.
fn shows_why(
    model: &Model<'_>,
    p: &PodModel<'_>,
    r: &AllocationRecord,
    inputs: &RolloutInputs,
) -> bool {
    let copies = (0..p.replicas)
        .flat_map(|n| model.rows_of(&InstanceId::new(p.app, p.pod.name.as_str(), n)))
        .filter(|q| q.generation == r.generation && q.state == AllocationState::Active)
        .filter(|q| model.keeps(q.machine));
    let kept = copies.min_by_key(|q| {
        let id = pod_id(&q.instance, q.allocated_at);
        (
            !inputs.failed_pods.contains(&id),
            q.status == CommittedStatus::Ready,
            q.allocated_at,
            &q.instance,
        )
    });
    kept.is_some_and(|q| q.allocated_at == r.allocated_at && q.instance == r.instance)
}

/// When the next replacement pod ends its healthy hold (ms, after `now`): the earliest
/// `ready_since + HEALTHY_HOLD_MS` of a ready pod that an older ready copy of the same slot,
/// or a ready copy on a machine being vacated, waits for ([`retire_outdated`],
/// [`retire_moved`] let that copy go then). The reconciler task wakes up at
/// that time, so the old pod is retired when the hold ends, not at the next periodic pass.
pub(crate) fn next_hold_end(
    snap: &ClusterSnapshot,
    inputs: &RolloutInputs,
    now: Millis,
) -> Option<Millis> {
    let ready = |r: &AllocationRecord| {
        r.state == AllocationState::Active && r.status == CommittedStatus::Ready
    };
    // Machines being vacated: a ready copy there waits for its move copy's hold (decision 24).
    let vacating: BTreeSet<MachineId> = snap
        .machines
        .iter()
        .filter(|m| {
            matches!(
                m.state,
                OperationalState::Draining | OperationalState::Leaving
            )
        })
        .map(|m| m.id)
        .collect();
    let mut slots: BTreeMap<&InstanceId, Vec<&AllocationRecord>> = BTreeMap::new();
    for a in &snap.allocations {
        if !crate::state::rollout::is_run(&a.instance) {
            slots.entry(&a.instance).or_default().push(a);
        }
    }
    // The slots of a pod with a disk go one after another, each once the one before has been ready
    // for the hold.
    let mut newest: BTreeMap<(&str, &str), (u64, u64)> = BTreeMap::new();
    for a in slots.values().flatten() {
        let g = a.generation;
        let (low, high) = newest
            .entry((a.instance.app.as_str(), a.instance.pod.as_str()))
            .or_insert((g, g));
        (*low, *high) = ((*low).min(g), (*high).max(g));
    }
    let updating = |q: &AllocationRecord| {
        (newest.get(&(q.instance.app.as_str(), q.instance.pod.as_str())))
            .is_some_and(|(low, high)| low < high && q.generation == *high)
    };
    let mut next: Option<Millis> = None;
    for rows in slots.values() {
        for q in rows.iter().filter(|q| ready(q)) {
            let outdated = rows.iter().any(|r| r.generation < q.generation && ready(r));
            let moved = !vacating.contains(&q.machine)
                && rows.iter().any(|r| {
                    r.allocated_at != q.allocated_at
                        && r.generation <= q.generation
                        && vacating.contains(&r.machine)
                        && ready(r)
                });
            if !(moved || ((outdated || updating(q)) && !failed(inputs, &q.instance, q.generation)))
            {
                continue;
            }
            let since = inputs
                .details
                .get(&detail_key(q))
                .and_then(|d| d.ready_since);
            if let Some(end) = since.map(|t| t.saturating_add(HEALTHY_HOLD_MS)) {
                if end > now {
                    next = Some(next.map_or(end, |n| n.min(end)));
                }
            }
        }
    }
    next
}

/// Stop-then-start for a pod with a persistent volume, local or external (plan
/// `cluster/app/volumes.md`: a slot's volume is never mounted by two pods; a shared volume
/// does not make a pod stateful): the slot whose outdated copy is stopped now, if any. One slot
/// of the pod at a time (`OneCopyPerStatefulOrdinal`): the next one waits until the new copy of
/// the last one receives traffic and, with a route, has been ready for [`HEALTHY_HOLD_MS`], and nothing more is stopped once the rollout failed. A slot
/// whose outdated copy never took over (a newer generation committed mid-rollout) is down
/// already, so it goes before one that serves. The new copy of an external slot then waits on its
/// machine for the disk (detach, attach) before it starts.
///
/// `for_traffic` false, while a daemon before 1.2.5 may be in the cluster: the next slot waits
/// only until the new copy is ready, and slots go in order. Waiting for traffic needs
/// `Command::ReplaceSlot`, without which the last slot would get no hold.
pub(crate) fn plan_stateful_update(
    model: &Model<'_>,
    p: &PodModel<'_>,
    inputs: &RolloutInputs,
    for_traffic: bool,
    routed: bool,
    now: Millis,
) -> Option<InstanceId> {
    let waits = |r: &AllocationRecord| {
        let key = detail_key(r);
        for_traffic
            && (inputs.traffic_holds.contains_key(&key)
                || routed && !PodDetail::held(inputs.details.get(&key), now))
    };
    let slots = || (0..p.replicas).map(|n| InstanceId::new(p.app, p.pod.name.as_str(), n));
    if slots().any(|i| failed(inputs, &i, p.generation) || model.in_transition(&i, &waits)) {
        return None;
    }
    let took_over = |r: &AllocationRecord| {
        let key = detail_key(r);
        !inputs.traffic_holds.contains_key(&key)
            && (r.status == CommittedStatus::Ready
                || inputs.details.get(&key).is_none_or(|d| d.settled))
    };
    slots()
        .filter_map(|i| {
            let old = model
                .rows_of(&i)
                .iter()
                .find(|r| r.generation < p.generation && r.state == AllocationState::Active)?;
            Some((for_traffic && took_over(old), i))
        })
        .min()
        .map(|(_, i)| i)
}

/// The rollout task's commands for one pass: `SetRolloutState` `failed` for each current
/// generation with a new pod that is placed, not ready, never was healthy for the hold, and
/// either crash loops ([`CRASH_LOOP_AFTER_MS`] after its placement or later) or was placed
/// [`PROGRESS_DEADLINE_MS`] ago; `cleared` for the row of a pod that is gone. Pods without an
/// allocation (no room) count for nothing (DECISIONS 12). With them, when to look again: the
/// earliest time from which the exits of a pod that has some count.
pub fn plan(
    snap: &ClusterSnapshot,
    inputs: &RolloutInputs,
    now: Millis,
) -> (Vec<Command>, Option<Millis>) {
    let model = Model::build(snap);
    let mut out = Vec::new();
    let mut next: Option<Millis> = None;
    let mut done: BTreeSet<(&str, &str)> = BTreeSet::new();
    for a in &snap.allocations {
        let i = &a.instance;
        if crate::state::rollout::is_run(i) || done.contains(&(i.app.as_str(), i.pod.as_str())) {
            continue;
        }
        let Some(p) = model.pod_of(i) else {
            continue;
        };
        if p.replicas == 0
            || a.generation != p.generation
            || a.state != AllocationState::Active
            || a.status == CommittedStatus::Ready
            || failed(inputs, i, p.generation)
        {
            continue;
        }
        // A drain's move copy (decision 24): its slot has another copy of this generation,
        // and a move that does not get healthy fails the drain, not the rollout.
        if model
            .rows_of(i)
            .iter()
            .any(|q| q.generation == a.generation && q.allocated_at != a.allocated_at)
        {
            continue;
        }
        let Some(d) = inputs.details.get(&detail_key(a)) else {
            continue; // a 1.0.0 row: no placement time
        };
        if d.settled {
            continue; // it was healthy: a later failure is the pod's, not the rollout's
        }
        let id = pod_id(i, a.allocated_at);
        let reason = d.message.as_deref().unwrap_or("not ready");
        let counts_from = d.created_at.saturating_add(CRASH_LOOP_AFTER_MS);
        if d.exits > 0 && now < counts_from {
            next = Some(next.map_or(counts_from, |n| n.min(counts_from)));
        }
        let message = if d.exits >= CRASH_LOOP_EXITS && now >= counts_from {
            format!("pod {id} is crash-looping: {reason}")
        } else if now.saturating_sub(d.created_at) >= PROGRESS_DEADLINE_MS {
            format!("pod {id} did not become healthy within 10 minutes: {reason}")
        } else {
            continue;
        };
        done.insert((i.app.as_str(), i.pod.as_str()));
        out.push(Command::SetRolloutState {
            app: i.app.clone(),
            pod: i.pod.clone(),
            generation: p.generation,
            state: "failed".to_string(),
            message: Some(message),
        });
    }
    for (app, pod, generation) in &inputs.failed {
        if model
            .pod(app, pod)
            .is_none_or(|p| p.generation > *generation)
        {
            out.push(Command::SetRolloutState {
                app: app.clone(),
                pod: pod.clone(),
                generation: *generation,
                state: "cleared".to_string(),
                message: None,
            });
        }
    }
    (out, next)
}

/// Leader task for the 10-minute and crash-loop rules ([`plan`]).
pub struct RolloutTask;

/// A little after the exits of a pod begin to count, so those of its neighbours do too.
const LOOK_MARGIN: Duration = Duration::from_millis(100);

#[async_trait]
impl LeaderTask for RolloutTask {
    fn name(&self) -> &'static str {
        "rollout"
    }
    fn interval(&self, _cfg: &crate::NodeConfig) -> Duration {
        Duration::from_secs(5)
    }
    async fn start_term(&mut self, _ctx: &LeaderContext) -> crate::Result<()> {
        Ok(())
    }
    async fn tick(&mut self, ctx: &LeaderContext) -> crate::Result<()> {
        // No commit says that the exits of a pod begin to count: the pass waits for it.
        while let Some(wait) = self.pass(ctx).await? {
            tokio::time::sleep(wait + LOOK_MARGIN).await;
        }
        Ok(())
    }
}

impl RolloutTask {
    /// Proposes what [`plan`] says, and returns how long until it is to be asked again, if that
    /// is before the next ordinary pass.
    async fn pass(&self, ctx: &LeaderContext) -> crate::Result<Option<Duration>> {
        let state = ctx.state.clone();
        let (commands, wait) = crate::scheduler::placement_work(move || {
            let snap = state.snapshot()?;
            let inputs = state.rollout_inputs()?;
            let now = now_ms();
            let (commands, next) = plan(&snap, &inputs, now);
            let wait = next.map(|at| Duration::from_millis(u64::try_from(at - now).unwrap_or(0)));
            Ok::<_, crate::Error>((commands, wait))
        })
        .await??;
        let wait = wait.filter(|w| *w < self.interval(&ctx.cfg));
        if commands.is_empty() {
            return Ok(wait);
        }
        let mut first_err = None;
        for (cmd, res) in commands
            .iter()
            .zip(ctx.propose_each(commands.clone()).await)
        {
            match res {
                Ok(Ok(_)) => {}
                Ok(Err(e)) => tracing::debug!(?cmd, "rollout proposal rejected: {e}"),
                Err(e) => {
                    first_err.get_or_insert(e);
                }
            }
        }
        match first_err {
            Some(e) => Err(e),
            None => Ok(wait),
        }
    }
}

/// (1.2.6) Leader task: makes the verdict of a trial final. The ingress machines have turned back
/// by themselves; from this on the old pods are no longer replaced, and everybody sees why.
pub struct TrialTask;

/// After the exit of a pod, for what broke with it to be counted.
const EXIT_COUNTS_MS: Millis = 500;
/// Allow time for delayed views, inflight requests and a leader change after
/// the hold. Missing observations can only fail a trial, never promote it.
const REPORT_GRACE_MS: Millis = 60_000;

#[async_trait]
impl LeaderTask for TrialTask {
    fn name(&self) -> &'static str {
        "trial"
    }
    fn interval(&self, _cfg: &crate::NodeConfig) -> Duration {
        Duration::from_secs(1)
    }
    /// The exit of a pod is a commit; a verdict is a report.
    fn wake_updates(&self, ctx: &LeaderContext) -> Option<tokio::sync::watch::Receiver<()>> {
        let wake = crate::state::DispatchWake::Reconciliation;
        let mut commits = ctx.state.dispatch_changes(wake);
        let mut verdicts = (ctx.metrics.lock())
            .unwrap_or_else(|e| e.into_inner())
            .verdicts();
        let (tx, rx) = tokio::sync::watch::channel(());
        tokio::spawn(async move {
            loop {
                let changed = tokio::select! {
                    _ = tx.closed() => return,
                    changed = commits.changed() => changed,
                    changed = verdicts.changed() => changed,
                };
                if changed.is_err() {
                    return;
                }
                tx.send_replace(());
            }
        });
        Some(rx)
    }
    async fn tick(&mut self, ctx: &LeaderContext) -> crate::Result<()> {
        while let Some(wait) = self.pass(ctx).await? {
            tokio::time::sleep(wait).await;
        }
        Ok(())
    }
}

impl TrialTask {
    /// Returns how long until the counts of an exit are in, if one waits for them.
    async fn pass(&self, ctx: &LeaderContext) -> crate::Result<Option<Duration>> {
        let state = ctx.state.clone();
        // Most of the time there is none, and this reads nothing but the copy in memory.
        let inputs = crate::scheduler::placement_work(move || state.rollout_inputs()).await??;
        if inputs.trials.is_empty() {
            return Ok(None);
        }
        let now = now_ms();
        let mut wait: Option<Millis> = None;
        let snap = ctx.state.snapshot()?;
        let ingress = crate::state::trial::participants(snap.machines.iter());
        let trials = crate::state::trial::on_trial(&snap, &inputs.trials);
        let model = Model::build(&snap);
        for ((app, pod), trial) in &trials {
            let Some(desired) = model.pod(app, pod) else {
                continue;
            };
            if trial.failed >= trial.generation || desired.generation != trial.generation {
                continue;
            }
            let id = trial.id(app, pod);
            let count = (ctx.metrics.lock())
                .unwrap_or_else(|e| e.into_inner())
                .trial(&id);
            let counted = count.as_ref().filter(|c| c.asked > 0);
            let verdict = match (trial.exited, counted) {
                (Some((_, at)), _) if now < at.saturating_add(EXIT_COUNTS_MS) && now >= at => {
                    let left = at.saturating_add(EXIT_COUNTS_MS) - now;
                    wait = Some(wait.map_or(left, |w| w.min(left)));
                    continue;
                }
                (Some((code, _)), counted) => {
                    let code = code.map_or("unknown".to_string(), |code| code.to_string());
                    let counted = counted.map_or(String::new(), |c| {
                        format!(" ({} of {} requests failed)", c.broken, c.asked)
                    });
                    TrialVerdict::Failed(format!("exited with code {code}{counted}"))
                }
                (None, Some(c)) if c.failed => TrialVerdict::Failed(format!(
                    "failed {} of {} requests ({})",
                    c.broken, c.asked, c.why
                )),
                _ => {
                    let active = || {
                        (0..desired.replicas)
                            .flat_map(|n| model.rows_of(&InstanceId::new(app, pod, n)))
                            .copied()
                            .filter(|a| a.state == AllocationState::Active)
                    };
                    let mut wave = TrialWave::default();
                    let mut latest = Millis::MIN;
                    let mut ready = BTreeSet::new();
                    for a in active().filter(|a| a.generation == trial.generation) {
                        let detail = inputs.details.get(&detail_key(a));
                        if a.status != CommittedStatus::Ready || !PodDetail::held(detail, now) {
                            ready.clear();
                            break;
                        }
                        latest = latest.max(detail.and_then(|d| d.ready_since).unwrap_or(now));
                        wave.include(a);
                        ready.insert(a.instance.ordinal);
                    }
                    if !active().any(|a| {
                        a.generation <= trial.reserve && ready.contains(&a.instance.ordinal)
                    }) {
                        continue;
                    }
                    if ctx
                        .metrics
                        .lock()
                        .unwrap_or_else(|e| e.into_inner())
                        .finished(&id, wave, &ingress, now)
                    {
                        TrialVerdict::Passed {
                            wave,
                            ingress: ingress.clone(),
                        }
                    } else if now.saturating_sub(latest) >= HEALTHY_HOLD_MS + REPORT_GRACE_MS {
                        TrialVerdict::Failed("did not get all ingress reports".into())
                    } else {
                        continue;
                    }
                }
            };
            let command = Command::JudgeTrial {
                app: app.clone(),
                pod: pod.clone(),
                generation: trial.generation,
                started: trial.started,
                verdict: match verdict {
                    TrialVerdict::Failed(what) => TrialVerdict::Failed(format!(
                        "{}{what}, the version before keeps serving",
                        crate::state::trial::FAILED
                    )),
                    passed => passed,
                },
            };
            if let Err(e) = ctx.propose(command).await? {
                tracing::debug!(app, error = %e, "the verdict of a trial was rejected");
            }
        }
        Ok(wait.map(|ms| Duration::from_millis(u64::try_from(ms).unwrap_or(0) + 20)))
    }
}
