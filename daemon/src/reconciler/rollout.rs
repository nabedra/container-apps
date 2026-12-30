//! Owner: P3 (app runtime). The rollout planner and the rollout task
//! (plans/1.1.0/cluster/app.md "Rollouts").
//!
//! - Surge, then retire: the scheduler places a new pod beside every old one at once, as far as
//!   machines and quotas have room. [`retire_outdated`] lets an old copy go once its replacement is
//!   ready and has stayed healthy for [`HEALTHY_HOLD_MS`], or when it serves nothing itself
//!   and the app keeps a copy. A rollout never takes an app with nothing ready to zero.
//! - The last version that served stays until then, also while its pods are not ready or their
//!   machine is away ([`keeps_place`]): an update that fails leaves the app with it. Without a newer
//!   copy in its slot it stays for a limited time only.
//! - Persistent volumes: stop-then-start, one slot at a time ([`plan_stateful_update`], the
//!   one place the volumes package changes).
//! - No room for a surge pod: it is pending without an allocation and counts for nothing.
//! - Failure stops the rollout: [`RolloutTask`] commits `failed` for a generation whose new
//!   pod did not become healthy within [`PROGRESS_DEADLINE_MS`] of its placement or crash
//!   loops; from then on no old pod is retired, they keep serving, the other new pods that are not
//!   ready go ([`retire_failed`]), and a later deploy (a newer generation) supersedes it.

use crate::leader::{LeaderContext, LeaderTask};
use crate::machine::health::PodsPass;
use crate::scheduler::model::{Model, PodModel};
use crate::scheduler::{Next, next_version};
use crate::state::ClusterSnapshot;
use crate::state::disk_slots::{OnTry, Phase};
use crate::state::rollout::{
    CRASH_LOOP_EXITS, DetailKey, HEALTHY_HOLD_MS, PROGRESS_DEADLINE_MS, PodDetail, RolloutInputs,
    detail_key, exit_code, keeper, pod_id,
};
use crate::state::steps::{Stage, Step, trial_id};
use crate::types::*;
use async_trait::async_trait;
use std::collections::{BTreeMap, BTreeSet};
use std::sync::OnceLock;
use std::time::{Duration, Instant};

/// Exits count as a crash loop only this long after the pod was placed. An exit is seen at
/// once, and three take about 2.5 s: an app that exits while the database deployed with it still
/// starts would fail its rollout. The start backoff puts the fifth start at about 10 s, and this
/// leaves it the time to become ready.
const CRASH_LOOP_AFTER_MS: Millis = 12_000;

/// How long a copy of the version before that is not ready keeps a slot without a newer copy while
/// another one serves: a restart takes less.
const NOT_READY_MS: Millis = 60_000;
/// How long it keeps such a slot after its machine was committed unreachable: a machine that is
/// stopped and started is back by then.
pub(crate) const LOST_MS: Millis = 180_000;

/// Active ready rows on reachable machines per (app, pod), for the never-to-zero rule.
pub(crate) fn ready_counts<'a>(model: &Model<'a>) -> BTreeMap<(&'a str, &'a str), usize> {
    let mut out = BTreeMap::new();
    for (&i, rows) in &model.rows {
        let n = rows
            .iter()
            .filter(|r| r.state == AllocationState::Active && r.status == CommittedStatus::Ready)
            .filter(|r| model.machines.get(&r.machine).is_some_and(|m| m.reachable))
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

/// Whether `q` may take the place of `r`, an older copy of its slot, while `current` is wanted. The
/// version before is replaced by the wanted one only, not by one whose trial was cut short.
fn replaces(model: &Model<'_>, q: &AllocationRecord, r: &AllocationRecord, current: u64) -> bool {
    q.generation > r.generation
        && (q.generation == current || model.trial(&r.instance).is_none())
        && q.state == AllocationState::Active
        && model.machines.get(&q.machine).is_some_and(|m| m.reachable)
}

/// (1.2.12) Whether `r`, a copy of a wanted slot of `p`, keeps its place although it does not serve
/// now: its container, its daemon or its machine starts again, or a check fails. It does while it is
/// of the version that served when another one replaced it, until a newer copy in its slot is ready
/// and has stayed healthy for the hold. So an app whose new version never works has the one before.
///
/// It must not hold up a repair or a drain. While another copy of the pod serves, it goes when its
/// machine is being vacated, when it crash-loops and no newer copy in its slot has yet to get ready,
/// and when it was not ready for [`NOT_READY_MS`] and its slot has no newer copy: there may be no
/// room for one. On a lost machine it waits [`LOST_MS`] for a newer copy in its slot, not longer,
/// and not at all when nothing says since when the machine is lost.
///
/// The version before that has slots of its own does not come here ([`retire_beside`]).
pub(crate) fn keeps_place(
    model: &Model<'_>,
    p: &PodModel<'_>,
    rows: &[&AllocationRecord],
    r: &AllocationRecord,
    ready_in_pod: usize,
    inputs: &RolloutInputs,
    now: Millis,
) -> bool {
    let away = model.machines.get(&r.machine).is_none_or(|m| !m.reachable);
    if p.stateful
        || p.reserve.is_some()
        || r.generation >= p.generation
        || r.state != AllocationState::Active
        || (r.status == CommittedStatus::Ready && !away)
    {
        return false;
    }
    let (app, pod) = (&r.instance.app, &r.instance.pod);
    let trial = inputs.trials.get(&(app.clone(), pod.clone()));
    let before = trial.map_or(r.generation, |t| t.reserve);
    let served = (inputs.served).range(|(a, n, g)| (a, n, g).cmp(&(app, pod, &before)));
    if r.generation > before || served.len() == 0 {
        return false;
    }
    let ready = |q: &AllocationRecord| q.status == CommittedStatus::Ready;
    let detail = |q: &AllocationRecord| inputs.details.get(&detail_key(q));
    let newer = || (rows.iter().copied()).filter(|q| replaces(model, q, r, p.generation));
    if newer().any(|q| ready(q) && PodDetail::held(detail(q), now)) {
        return false;
    }
    let stays = model.keeps(r.machine);
    // A copy of a version whose trial was cut short never takes the place.
    let alone = newer().next().is_none() && rows.iter().all(|q| q.generation != p.generation);
    if away {
        return stays && (!alone || inputs.lost.contains(&r.machine));
    }
    if ready_in_pod == 0 {
        return true;
    }
    let crash_loops = detail(r).is_some_and(|d| {
        d.exits >= CRASH_LOOP_EXITS && d.message.as_deref().and_then(exit_code).is_some()
    });
    let long = detail(r).is_some_and(|d| now.saturating_sub(d.waiting_since) >= NOT_READY_MS);
    stays && !(crash_loops && newer().all(ready)) && !(long && alone)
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
    let ready = r.status == CommittedStatus::Ready;
    if ready
        && model
            .trial(&r.instance)
            .is_some_and(|t| r.generation <= t.reserve)
    {
        return false; // JudgeTrial retires these together.
    }
    // Not ready and not wanted any more, beside the version before: that one is what the app has.
    let between = !ready
        && (rows.iter()).any(|q| q.generation < r.generation && q.state == AllocationState::Active);
    let newer = |q: &AllocationRecord| replaces(model, q, r, current);
    between || retire_for(rows, r, newer, ready_in_pod, inputs, now)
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
            q.status == CommittedStatus::Ready && PodDetail::held(inputs.details.get(&key), now)
        })
    } else {
        rows.iter().any(|q| replaces(q)) || ready_in_pod > 0
    }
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

/// (1.2.12) Whether the reconciler retires `r`, an active copy of a wanted slot of `p`, whose
/// version before has slots of its own: neither version replaces the other. A copy goes when
/// another one of its version takes its place (a drain, a duplicate), when it is of a version
/// that another deploy cut short or that failed, and when a promote or a lower scale left its
/// version fewer slots.
pub(crate) fn retire_beside(
    model: &Model<'_>,
    p: &PodModel<'_>,
    rows: &[&AllocationRecord],
    r: &AllocationRecord,
    ready_in_pod: usize,
    inputs: &RolloutInputs,
    now: Millis,
) -> bool {
    let before = p.reserve.is_some_and(|reserve| r.generation <= reserve);
    let of_same: Vec<&AllocationRecord> = rows
        .iter()
        .copied()
        .filter(|q| p.reserve.is_some_and(|g| (q.generation <= g) == before))
        .collect();
    if !before {
        let extra = r.generation == p.generation && p.slots > 0 && r.instance.ordinal >= p.slots;
        if extra || retire_after_trial(model, r, inputs) || retire_failed(model, rows, r, inputs) {
            return true;
        }
    }
    if model.keeps(r.machine) {
        return retire_duplicate(model, rows, r);
    }
    // What failed is not placed again: the version before takes the slot over.
    let taken_over = p.stage == Stage::Failed
        && !before
        && rows.iter().any(|q| {
            p.reserve.is_some_and(|reserve| q.generation <= reserve)
                && q.state == AllocationState::Active
                && q.status == CommittedStatus::Ready
                && model.keeps(q.machine)
        });
    taken_over || retire_moved(model, &of_same, r, ready_in_pod, inputs, now)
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
    // (1.3.1) A new version passes in its slot, or a pod that was started again counts.
    let in_slot = |q: &AllocationRecord| {
        let slots = snap.disk_slots_of(&q.instance.app, &q.instance.pod);
        (slots.get(&q.instance.ordinal))
            .is_some_and(|s| s.phase == Phase::Try || (s.renew > 0 && q.allocated_at >= s.renew))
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
            if !(moved
                || in_slot(q)
                || ((outdated || updating(q)) && !failed(inputs, &q.instance, q.generation)))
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
pub(crate) fn plan_stateful_update(
    model: &Model<'_>,
    p: &PodModel<'_>,
    inputs: &RolloutInputs,
    routed: bool,
    now: Millis,
) -> Option<InstanceId> {
    let waits = |r: &AllocationRecord| {
        let key = detail_key(r);
        routed && !PodDetail::held(inputs.details.get(&key), now)
    };
    let slots = || (0..p.replicas).map(|n| InstanceId::new(p.app, p.pod.name.as_str(), n));
    if slots().any(|i| failed(inputs, &i, p.generation) || model.in_transition(&i, &waits)) {
        return None;
    }
    let took_over = |r: &AllocationRecord| {
        let key = detail_key(r);
        r.status == CommittedStatus::Ready || inputs.details.get(&key).is_none_or(|d| d.settled)
    };
    slots()
        .filter_map(|i| {
            let old = model
                .rows_of(&i)
                .iter()
                .find(|r| r.generation < p.generation && r.state == AllocationState::Active)?;
            Some((took_over(old), i))
        })
        .min()
        .map(|(_, i)| i)
}

/// (1.3.1) What is next in the update of a pod with a disk whose `slots` have a row
/// (`state/disk_slots.rs`), or after it failed. A pod of a version that its slot is not for stops at
/// once. A new pod that has been ready for [`HEALTHY_HOLD_MS`] has passed; with a route its answers
/// decide that, in [`judge_in_place`]. One that exits for the third time has failed: nothing serves in
/// its slot meanwhile, so it doesn't get the time that [`plan`] gives one beside an old pod.
///
/// Beside that, one slot after another: its machine downloads the image, then its old pod stops; or,
/// after a `:restart`, its pod starts again. Neither stops before what follows it has a place. A slot
/// whose old pod does not work goes first. Apply checks again all but the place.
pub(crate) fn plan_disk_slots(
    snap: &ClusterSnapshot,
    model: &Model<'_>,
    p: &PodModel<'_>,
    inputs: &RolloutInputs,
    routed: bool,
    now: Millis,
) -> Vec<Command> {
    let slots = snap.disk_slots_of(p.app, &p.pod.name);
    let slot_of = |n: u32| InstanceId::new(p.app, p.pod.name.as_str(), n);
    let active = |n: u32| {
        let rows = model.rows_of(&slot_of(n)).iter().copied();
        rows.filter(|r| r.state == AllocationState::Active)
    };
    let held = |r: &AllocationRecord| PodDetail::held(inputs.details.get(&detail_key(r)), now);
    let replace = |r: &AllocationRecord| Command::ReplaceSlot {
        instance: r.instance.clone(),
        generation: r.generation,
        allocated_at: r.allocated_at,
    };
    let step = |n: u32, step: DiskStep| Command::DiskSlot {
        instance: slot_of(n),
        generation: p.generation,
        step,
    };
    let halted = failed(inputs, &slot_of(0), p.generation);
    let mut out = Vec::new();
    // The slots that stand in the way of the next one, and those that may be next.
    let mut moving = BTreeSet::new();
    let mut next = Vec::new();
    for n in 0..p.replicas {
        let slot = slots.get(&n).copied();
        let due = slot.map_or(p.generation, |s| s.due(p.generation));
        let ready = |r: &AllocationRecord| {
            r.generation == due && r.status == CommittedStatus::Ready && (!routed || held(r))
        };
        let mut stands = false;
        for r in active(n) {
            let outdated = match slot {
                Some(_) if r.generation != due => {
                    out.push(replace(r));
                    continue;
                }
                Some(s) if s.phase == Phase::Try => {
                    let detail = inputs.details.get(&detail_key(r));
                    let exits = detail.filter(|d| d.exits >= CRASH_LOOP_EXITS && !halted);
                    if r.status == CommittedStatus::Ready {
                        let passed = !routed && held(r);
                        out.extend(passed.then(|| step(n, DiskStep::Passed)));
                    } else if let Some(d) = exits {
                        out.push(Command::SetRolloutState {
                            app: p.app.to_string(),
                            pod: p.pod.name.clone(),
                            generation: p.generation,
                            state: "failed".to_string(),
                            message: Some(crash_looping(r, d)),
                        });
                    }
                    false
                }
                Some(s) if s.open() => !halted,
                Some(s) => r.allocated_at < s.renew,
                None => r.generation < p.generation && !halted,
            };
            stands |= outdated || ready(r);
            let fits = || {
                let found = next_version(snap, r, |m| snap.placeable(m));
                matches!(found, Next::Fits)
            };
            let then = match slot.map(|s| (s.phase, s)) {
                Some((Phase::Waits, _)) => step(n, DiskStep::Fetch),
                Some((Phase::Fetch, s))
                    if !s.fetched || s.machine != Some(r.machine) || !fits() =>
                {
                    continue;
                }
                Some((Phase::Back, _)) if outdated && !fits() => continue,
                _ => replace(r),
            };
            if outdated {
                let works = r.status == CommittedStatus::Ready
                    || (inputs.details.get(&detail_key(r))).is_none_or(|d| d.settled);
                next.push((works, n, then));
            }
        }
        let busy = slot.is_some_and(|s| matches!(s.phase, Phase::Fetch | Phase::Try));
        if busy || !stands {
            moving.insert(n);
        }
    }
    next.retain(|(_, n, _)| moving.iter().all(|m| m == n));
    let first = next.into_iter().min_by_key(|(works, n, _)| (*works, *n));
    out.extend(first.map(|(.., command)| command));
    out
}

/// (1.2.12) Whether a pod of the version before of `p` is ready.
fn version_before_serves(model: &Model<'_>, p: &PodModel<'_>) -> bool {
    (0..p.replicas)
        .flat_map(|n| model.rows_of(&InstanceId::new(p.app, p.pod.name.as_str(), n)))
        .any(|q| {
            p.reserve.is_some_and(|reserve| q.generation <= reserve)
                && q.state == AllocationState::Active
                && q.status == CommittedStatus::Ready
                && (model.machines.get(&q.machine)).is_some_and(|m| m.reachable)
        })
}

const NOT_READY: &str = "not ready";

fn crash_looping(a: &AllocationRecord, d: &PodDetail) -> String {
    let id = pod_id(&a.instance, a.allocated_at);
    let reason = d.message.as_deref().unwrap_or(NOT_READY);
    format!("pod {id} is crash-looping: {reason}")
}

/// The rollout task's commands for one pass: `SetRolloutState` `failed` for each current
/// generation with a new pod that is placed, not ready, never was healthy for the hold, and
/// either crash loops ([`CRASH_LOOP_AFTER_MS`] after its placement or later) or was placed
/// [`PROGRESS_DEADLINE_MS`] ago (1.2.12: at a step also one that was healthy and has not been ready
/// for as long); `cleared` for the row of a pod that is gone. Pods without an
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
            continue; // No placement time to judge yet.
        };
        // (1.3.1) In a slot with a disk the version has passed, or its row says that it has not. A
        // machine that is away takes no time from it.
        let mut from = d.created_at;
        let mut on_try = false;
        if p.own.is_some() {
            let slots = snap.disk_slots_of(&i.app, &i.pod);
            match slots.get(&i.ordinal).filter(|s| s.phase == Phase::Try) {
                Some(s) if model.machines.get(&a.machine).is_some_and(|m| m.reachable) => {
                    from = if d.settled { d.waiting_since } else { from }.max(s.since);
                    on_try = true;
                }
                _ => continue,
            }
        }
        let steps = p.stage == Stage::Steps;
        if (d.settled && !steps && !on_try) || p.stage == Stage::Kept {
            continue; // it was healthy: a later failure is the pod's, not the rollout's
        }
        let id = pod_id(i, a.allocated_at);
        let reason = d.message.as_deref().unwrap_or(NOT_READY);
        let message = if steps && !(model.machines.get(&a.machine)).is_some_and(|m| m.reachable) {
            continue; // the machine is lost, not the pod: it is placed again
        } else if steps && (d.settled || d.waiting_since != d.created_at) {
            // A step waits for its pods. The exits of one that has served are counted against
            // those of the version before (`state::steps::exited`). This is for one that is up and
            // does not get ready any more, while the version before does.
            if now.saturating_sub(d.waiting_since) < PROGRESS_DEADLINE_MS
                || !version_before_serves(&model, p)
            {
                continue;
            }
            format!("pod {id} has not passed its ready check for 10 minutes: {reason}")
        } else {
            let counts_from = d.created_at.saturating_add(CRASH_LOOP_AFTER_MS);
            if d.exits > 0 && now < counts_from {
                next = Some(next.map_or(counts_from, |n| n.min(counts_from)));
            }
            if d.exits >= CRASH_LOOP_EXITS && now >= counts_from {
                crash_looping(a, d)
            } else if now.saturating_sub(from) >= PROGRESS_DEADLINE_MS {
                format!("pod {id} did not become healthy within 10 minutes: {reason}")
            } else {
                continue;
            }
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
    for (i, slot) in &snap.disk_slots {
        let Some(p) = model.pod_of(i).filter(|p| i.ordinal < p.replicas) else {
            continue;
        };
        if now.saturating_sub(slot.since) < PROGRESS_DEADLINE_MS
            || failed(inputs, i, p.generation)
            || done.contains(&(i.app.as_str(), i.pod.as_str()))
        {
            continue;
        }
        let away = |m: &MachineId| model.machines.get(m).is_none_or(|m| !m.reachable);
        let message = match slot.phase {
            Phase::Fetch if !slot.fetched => {
                let Some(machine) = slot.machine.filter(|m| !away(m)) else {
                    continue;
                };
                let why = slot
                    .message
                    .as_deref()
                    .unwrap_or("the download is not done");
                format!("machine {machine} did not get the new image within 10 minutes: {why}")
            }
            // It ran on this machine until the new version came.
            Phase::Try
                if model.rows_of(i).is_empty() && slot.machine.is_some_and(|m| !away(&m)) =>
            {
                format!("pod {} found no machine within 10 minutes", i.name())
            }
            _ => continue,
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
///
/// (1.2.12) It is also the clock of the rollouts with steps ([`crate::state::steps`]). All that it
/// goes by is committed, so the next leader goes on where this one was. A share grows once its time
/// is over, all its pods are healthy and every ingress machine has watched it to the end. An ingress
/// machine that says nothing holds a rollout with steps and never fails it.
#[derive(Default)]
pub struct TrialTask {
    /// (1.2.12) Rollouts that are ready to pass but for pods that have no place, and since when.
    short: BTreeMap<String, Millis>,
    checks: Checks,
}

/// (1.2.12) The last look before more visitors get a new version. A pod that hangs, or whose machine
/// is gone, is committed as ready for some time after it stopped serving: its checks have to fail
/// several times first, and a silent machine may come back. So its machine is asked at the moment
/// that counts. No answer is no.
#[derive(Default)]
struct Checks {
    asked: BTreeMap<String, Asked>,
    /// The answers to what the current pass asked.
    fresh: Vec<Answer>,
}

type Answer = tokio::sync::watch::Receiver<Option<(bool, Instant)>>;

struct Asked {
    wave: TrialWave,
    at: Instant,
    limit: Duration,
    answer: Answer,
}

/// How long an answer counts, and how often a rollout that is held asks again.
const ANSWER_LASTS: Duration = Duration::from_secs(2);
/// Beside the time that the checks may take: for the way there and back.
const ANSWER_GRACE: Duration = Duration::from_secs(2);
/// How long a pass waits for the answers to its questions. They take a few milliseconds.
const ANSWERS_SOON: Duration = Duration::from_millis(300);

impl Checks {
    /// Whether all pods of `seen` pass their checks now. `false` until the answers are in.
    fn pass(
        &mut self,
        ctx: &LeaderContext,
        id: &str,
        seen: &Watched<'_>,
        model: &Model<'_>,
        pod: &Pod,
    ) -> bool {
        if let Some(asked) = self.asked.get(id).filter(|a| a.wave == seen.wave) {
            match *asked.answer.borrow() {
                Some((passes, at)) if at.elapsed() < ANSWER_LASTS => return passes,
                None if asked.at.elapsed() < asked.limit => return false,
                _ => {}
            }
        }
        let mut machines: BTreeMap<MachineId, (MachineRecord, Vec<DetailKey>)> = BTreeMap::new();
        for a in &seen.pods {
            let Some(machine) = model.machines.get(&a.machine) else {
                return false;
            };
            (machines.entry(a.machine))
                .or_insert_with(|| ((*machine).clone(), Vec::new()))
                .1
                .push(detail_key(a));
        }
        let limit = ANSWER_GRACE
            + [&pod.readiness, &pod.liveness]
                .into_iter()
                .flatten()
                .map(|check| parse_duration(&check.timeout).unwrap_or(ANSWER_GRACE))
                .max()
                .unwrap_or_default();
        let (tx, answer) = tokio::sync::watch::channel(None);
        let ctx = ctx.clone();
        tokio::spawn(async move {
            let answers = machines.into_values().map(|(machine, pods)| {
                let ctx = &ctx;
                async move {
                    let body = serde_json::to_vec(&PodsPass { pods })?;
                    let path = crate::api::peer::PODS_PASS_PATH;
                    crate::acme::machines::ask_within::<bool>(
                        ctx,
                        &machine,
                        path,
                        body.into(),
                        limit,
                    )
                    .await
                }
            });
            let passes = (futures_util::future::join_all(answers).await)
                .into_iter()
                .all(|answer: crate::Result<bool>| answer.unwrap_or(false));
            tx.send_replace(Some((passes, Instant::now())));
        });
        self.fresh.push(answer.clone());
        self.asked.insert(
            id.to_string(),
            Asked {
                wave: seen.wave,
                at: Instant::now(),
                limit,
                answer,
            },
        );
        false
    }

    /// At the end of a pass: whether there are answers that make another one worth it.
    async fn answered(&mut self) -> bool {
        self.asked
            .retain(|_, a| a.at.elapsed() < a.limit + ANSWER_LASTS);
        let mut fresh = std::mem::take(&mut self.fresh);
        let all = futures_util::future::join_all(fresh.iter_mut().map(|a| a.changed()));
        let _ = tokio::time::timeout(ANSWERS_SOON, all).await;
        fresh.iter().any(|a| a.borrow().is_some())
    }
}

/// After the exit of a pod, for what broke with it to be counted.
const EXIT_COUNTS_MS: Millis = 500;
/// Allow time for delayed views, inflight requests and a leader change after
/// the hold. Missing observations can only fail a trial, never promote it.
const REPORT_GRACE_MS: Millis = 60_000;
/// (1.2.12) A pod without a place for this long after all others are healthy finds no room beside
/// the version before. That one then makes room slot by slot, as in a rollout without steps.
const NO_ROOM_MS: Millis = 30_000;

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
    async fn pass(&mut self, ctx: &LeaderContext) -> crate::Result<Option<Duration>> {
        let state = ctx.state.clone();
        // Most of the time there is none, and this reads nothing but the copy in memory.
        let inputs = crate::scheduler::placement_work(move || state.rollout_inputs()).await??;
        let snap = ctx.state.snapshot()?;
        let in_place = snap.on_try()?;
        if inputs.trials.is_empty() && in_place.is_empty() {
            self.short.clear();
            return Ok(None);
        }
        let now = now_ms();
        let mut wait: Option<Millis> = None;
        let ingress = crate::state::trial::participants(
            snap.machines.iter().filter(|m| snap.zones.trial_member(m)),
        );
        for trial in in_place {
            let commands = {
                let metrics = ctx.metrics.lock().unwrap_or_else(|e| e.into_inner());
                judge_in_place(&metrics, &snap, trial, &inputs, &ingress, now)
            };
            for command in commands {
                if let Err(e) = ctx.propose(command).await? {
                    tracing::debug!(error = %e, "the verdict on a version with a disk was rejected");
                }
            }
        }
        let trials = crate::state::trial::on_trial(&snap, &inputs.trials);
        // A version that failed or is only kept may be there for days: neither needs it.
        let model = OnceLock::new();
        let mut short = BTreeMap::new();
        for ((app, pod), trial) in &trials {
            if trial.failed >= trial.generation {
                continue;
            }
            let step = (snap.versions_of(app, pod))
                .and_then(|v| v.step.as_ref())
                .filter(|s| s.generation == trial.generation);
            if let Some(kept) = step.filter(|s| s.passed.is_some()) {
                if !kept.ending && kept.kept_until().is_some_and(|until| now >= until) {
                    let end = Command::EndKept {
                        app: app.clone(),
                        pod: pod.clone(),
                        at: kept.at,
                    };
                    if let Err(e) = ctx.propose(end).await? {
                        tracing::debug!(app, error = %e, "the end of a kept version was rejected");
                    }
                }
                continue;
            }
            let model = model.get_or_init(|| Model::build(&snap));
            let Some(desired) = model.pod(app, pod) else {
                continue;
            };
            if desired.generation != trial.generation {
                continue;
            }
            let id = trial_id(app, pod, trial, step.is_some());
            let count = (ctx.metrics.lock())
                .unwrap_or_else(|e| e.into_inner())
                .trial(&id);
            let counted = count.as_ref().filter(|c| c.asked > 0);
            let climbs = step.filter(|s| s.share < 100);
            let verdict = match (trial.exited, counted, climbs) {
                (Some((_, at)), _, _) if now < at.saturating_add(EXIT_COUNTS_MS) && now >= at => {
                    let left = at.saturating_add(EXIT_COUNTS_MS) - now;
                    wait = Some(wait.map_or(left, |w| w.min(left)));
                    continue;
                }
                (Some((code, _)), counted, _) => {
                    let code = code.map_or("unknown".to_string(), |code| code.to_string());
                    let counted = counted.map_or(String::new(), |c| {
                        format!(" ({} of {} requests failed)", c.broken, c.asked)
                    });
                    let (exits, hung) = step.map_or((1, 0), |s| (s.exits_new, s.hung));
                    TrialVerdict::Failed(match (exits, hung) {
                        (0 | 1, 0) => format!("exited with code {code}{counted}"),
                        (_, 0) => format!("exited {exits} times, last with code {code}{counted}"),
                        (1, _) => format!("hung: its liveness check failed{counted}"),
                        _ => format!("exited or hung {exits} times{counted}"),
                    })
                }
                (None, Some(c), _) if c.failed => TrialVerdict::Failed(requests_failed(c)),
                (None, _, Some(step)) => {
                    if step.next_at().is_some_and(|due| now >= due)
                        && let Some(seen) = watched(&snap, model, desired, step, &inputs, now)
                        && ctx
                            .metrics
                            .lock()
                            .unwrap_or_else(|e| e.into_inner())
                            .finished(&id, seen.wave, &ingress, now)
                        && self.checks.pass(ctx, &id, &seen, model, desired.pod)
                    {
                        let next = Command::SetShare {
                            app: app.clone(),
                            pod: pod.clone(),
                            change: ShareChange::Time {
                                at: step.at,
                                wave: seen.wave,
                                ingress: ingress.clone(),
                            },
                        };
                        if let Err(e) = ctx.propose(next).await? {
                            tracing::debug!(app, error = %e, "the next share was rejected");
                        }
                    }
                    continue;
                }
                _ => {
                    let active = || {
                        (0..desired.replicas)
                            .flat_map(|n| model.rows_of(&InstanceId::new(app, pod, n)))
                            .copied()
                            .filter(|a| a.state == AllocationState::Active)
                    };
                    let mut seen = Watched::of(step);
                    let mut latest = Millis::MIN;
                    let mut ready = BTreeSet::new();
                    for a in active().filter(|a| a.generation == trial.generation) {
                        let detail = inputs.details.get(&detail_key(a));
                        if a.status != CommittedStatus::Ready || !PodDetail::held(detail, now) {
                            ready.clear();
                            break;
                        }
                        latest = latest.max(detail.and_then(|d| d.ready_since).unwrap_or(now));
                        seen.include(a);
                        ready.insert(a.instance.ordinal);
                    }
                    // The version before is kept as a whole, even when it lost all its pods.
                    let whole = step.is_some_and(|s| !s.ending) && !ready.is_empty();
                    if !whole
                        && !active().any(|a| {
                            a.generation <= trial.reserve && ready.contains(&a.instance.ordinal)
                        })
                    {
                        continue;
                    }
                    if whole && ready.len() < desired.replicas as usize {
                        let since = self.short.get(&id).copied().unwrap_or(now);
                        short.insert(id.clone(), since);
                        if now.saturating_sub(since) < NO_ROOM_MS {
                            continue;
                        }
                    }
                    // (1.3.1) A version that has answered nothing well doesn't pass. Where few
                    // visitors come it gets as long to do so as a pod gets to be ready.
                    let unanswered = counted.filter(|c| c.unanswered);
                    let since = step.map_or(Some(latest), |s| s.since);
                    let metrics = ctx.metrics.lock().unwrap_or_else(|e| e.into_inner());
                    if let Some(c) = unanswered {
                        if since.is_none_or(|at| now.saturating_sub(at) < PROGRESS_DEADLINE_MS) {
                            continue;
                        }
                        TrialVerdict::Failed(requests_failed(c))
                    } else if metrics.finished(&id, seen.wave, &ingress, now) {
                        if step.is_some() && !self.checks.pass(ctx, &id, &seen, model, desired.pod)
                        {
                            continue;
                        }
                        TrialVerdict::Passed {
                            wave: seen.wave,
                            ingress: ingress.clone(),
                            requests: step.and_then(|_| metrics.asked(&id)),
                        }
                    } else if step.is_none()
                        && now.saturating_sub(latest) >= HEALTHY_HOLD_MS + REPORT_GRACE_MS
                    {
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
        self.short = short;
        if self.checks.answered().await {
            wait = Some(0);
        }
        Ok(wait.map(|ms| Duration::from_millis(u64::try_from(ms).unwrap_or(0) + 20)))
    }
}

fn requests_failed(c: &TrialCount) -> String {
    format!("failed {} of {} requests ({})", c.broken, c.asked, c.why)
}

/// (1.3.1) What follows from the answers of a version that has the disk of the one before. Its pods
/// that pass leave the trial; when it fails, that one starts again in their slots. An ingress machine
/// that doesn't report holds it up for the grace only: to go back is another pause, and here nobody
/// has seen a reason for one.
fn judge_in_place(
    metrics: &crate::scaling::Metrics,
    snap: &ClusterSnapshot,
    trial: OnTry,
    inputs: &RolloutInputs,
    ingress: &[MachineId],
    now: Millis,
) -> Vec<Command> {
    let up = |id: MachineId| {
        let machine = snap.machines.iter().find(|m| m.id == id);
        machine.is_some_and(|m| m.joined && m.reachable)
    };
    let ready: Vec<&AllocationRecord> = (snap.allocations.iter())
        .filter(|a| trial.has(a) && a.status == CommittedStatus::Ready && up(a.machine))
        .collect();
    let trial = trial.with(ready.iter().copied());
    let fail = |c: &TrialCount| {
        vec![Command::SetRolloutState {
            app: trial.app.clone(),
            pod: trial.pod.clone(),
            generation: trial.generation,
            state: "failed".to_string(),
            message: Some(format!(
                "{}{}, the version before starts again",
                crate::state::trial::FAILED,
                requests_failed(c)
            )),
        }]
    };
    let id = &trial.trial.id;
    let counted = metrics.trial(id).filter(|c| c.asked > 0);
    if let Some(c) = counted.as_ref().filter(|c| c.failed) {
        return fail(c);
    }
    let detail = |a: &AllocationRecord| inputs.details.get(&detail_key(a));
    if ready.is_empty() || !ready.iter().all(|a| PodDetail::held(detail(a), now)) {
        return Vec::new();
    }
    let since = ready.iter().filter_map(|a| detail(a)?.ready_since).max();
    let time = now.saturating_sub(since.unwrap_or(now));
    if let Some(c) = counted.filter(|c| c.unanswered) {
        return match time >= PROGRESS_DEADLINE_MS {
            true => fail(&c),
            false => Vec::new(),
        };
    }
    if !metrics.finished(id, trial.trial.wave, ingress, now)
        && time < HEALTHY_HOLD_MS + REPORT_GRACE_MS
    {
        return Vec::new();
    }
    let passed = ready.iter().map(|a| Command::DiskSlot {
        instance: a.instance.clone(),
        generation: trial.generation,
        step: DiskStep::Passed,
    });
    passed.collect()
}

/// Ready pods of a new version, and the wave they are in the tables of the ingress machines.
struct Watched<'a> {
    wave: TrialWave,
    pods: Vec<&'a AllocationRecord>,
}

impl<'a> Watched<'a> {
    fn of(step: Option<&Step>) -> Self {
        Watched {
            wave: TrialWave {
                step: step.map_or(0, |s| s.at),
                ..TrialWave::default()
            },
            pods: Vec::new(),
        }
    }

    fn include(&mut self, a: &'a AllocationRecord) {
        self.wave.include(a);
        self.pods.push(a);
    }
}

/// (1.2.12) The ready pods of the new version of `p`, once all that it has were healthy for the hold
/// and are enough for the share of `step`. None on a machine that is silent counts.
fn watched<'a>(
    snap: &ClusterSnapshot,
    model: &Model<'a>,
    p: &PodModel<'_>,
    step: &Step,
    inputs: &RolloutInputs,
    now: Millis,
) -> Option<Watched<'a>> {
    let mut seen = Watched::of(Some(step));
    let mut held = 0;
    for ordinal in 0..p.replicas {
        let rows = model.rows_of(&InstanceId::new(p.app, p.pod.name.as_str(), ordinal));
        let mut placed = (rows.iter().copied())
            .filter(|a| {
                a.generation == p.generation
                    && a.state == AllocationState::Active
                    && (model.machines.get(&a.machine)).is_some_and(|m| m.joined && m.reachable)
            })
            .peekable();
        if placed.peek().is_none() {
            continue;
        }
        let mut healthy = false;
        for a in placed.filter(|a| a.status == CommittedStatus::Ready) {
            if snap.not_alive.contains(&a.machine) {
                return None;
            }
            seen.include(a);
            healthy |= PodDetail::held(inputs.details.get(&detail_key(a)), now);
        }
        if !healthy {
            return None;
        }
        held += 1;
    }
    (held >= step.needed(p.replicas)).then_some(seen)
}
