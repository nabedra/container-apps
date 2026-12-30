//! (1.2.6) The trial of a new version (plans/1.2.6/rollouts.md): it gets requests as soon as a
//! pod of it is ready, a few first, while the pods of the version before stay beside it. Each
//! ingress judges what it answers and turns back at once by itself ([`crate::ingress::trial`]);
//! what is committed here tells all of them which pods are which.
//!
//! One row for each pod of an app that has a new version placed beside an older one. It stays
//! until the last pod of the version before is retired, and it counts only while the app has a
//! route. A trial that failed is a `rollout_state` row `failed`, like a crash loop.

use super::apply::Ctx;
use super::rollout::exit_code;
use super::rows::Rows;
use super::{db, steps};
use crate::Result;
use crate::types::*;
use rusqlite::{Connection, OptionalExtension, params};
use std::collections::{BTreeMap, BTreeSet};

/// How the message of a failed trial begins, whoever writes it.
pub(crate) const FAILED: &str = "the new version ";

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Trial {
    /// The version on trial.
    pub generation: u64,
    /// The entry that placed its first pod: a later app of the same name has another trial.
    pub started: LogIndex,
    /// The version before, whose pods stay: the last one that passed a trial.
    pub reserve: u64,
    /// The newest version after `reserve` that failed (0: none did).
    pub failed: u64,
    /// The exit code of a pod of the version on trial that had been ready, and when.
    pub exited: Option<(Option<i64>, Millis)>,
}

/// What a copy of a pod on trial is for.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Part {
    /// Of the version before, or an older one.
    Reserve,
    /// Of a version whose trial another deploy cut short.
    CutShort,
    /// Of the version on trial, or one about to be.
    New,
    /// Of a version that failed.
    Failed,
}

impl Trial {
    /// Names this trial in the tables and reports of the ingress machines.
    pub fn id(&self, app: &str, pod: &str) -> String {
        format!("{app}/{pod}/{}.{}", self.generation, self.started)
    }

    /// The part of a copy of `generation`, while `current` is wanted.
    pub fn part(&self, generation: u64, current: u64) -> Part {
        if generation <= self.reserve {
            Part::Reserve
        } else if generation <= self.failed
            || (generation == self.generation && self.exited.is_some())
        {
            Part::Failed
        } else if generation < current {
            Part::CutShort
        } else {
            Part::New
        }
    }
}

/// (app, pod), as the rows are ordered.
pub type TrialKey = (String, String);

/// The trials of pods whose app has a route, as [`of`] says it, from the leader's snapshot.
pub(crate) fn on_trial(
    snap: &super::ClusterSnapshot,
    trials: &Rows<(TrialKey, Trial)>,
) -> BTreeMap<TrialKey, Trial> {
    if trials.is_empty() {
        return BTreeMap::new();
    }
    let routed = with_route(snap);
    trials
        .iter()
        .filter(|((app, pod), _)| routed.contains(&(app.as_str(), pod.as_str())))
        .cloned()
        .collect()
}

/// The pods that a route sends requests to.
pub(super) fn with_route(snap: &super::ClusterSnapshot) -> BTreeSet<(&str, &str)> {
    (snap.routes.iter())
        .filter_map(|(app, route)| {
            let named = route.app.as_deref().unwrap_or_default();
            let app = if app.is_empty() { named } else { app.as_str() };
            Some((app, crate::net::route_target(&route.target)?.0))
        })
        .collect()
}

/// Every trial, or the one of `one`.
pub(super) fn trials(c: &Connection, one: Option<(&str, &str)>) -> Result<Vec<(TrialKey, Trial)>> {
    let clause = if one.is_some() {
        "WHERE app = ?1 AND pod = ?2"
    } else {
        "WHERE ?1 = ?2 ORDER BY app, pod"
    };
    let (app, pod) = one.unwrap_or_default();
    let mut st = c.prepare_cached(&format!(
        "SELECT app, pod, generation, started, reserve, failed, exit_code, exited_at
         FROM rollout_trial {clause}"
    ))?;
    let rows = st.query_map([app, pod], |r| {
        let exited_at: Option<Millis> = r.get(7)?;
        let code: Option<i64> = r.get(6)?;
        Ok((
            (r.get(0)?, r.get(1)?),
            Trial {
                generation: db::u(r.get(2)?),
                started: db::u(r.get(3)?),
                reserve: db::u(r.get(4)?),
                failed: db::u(r.get(5)?),
                exited: exited_at.map(|at| (code, at)),
            },
        ))
    })?;
    Ok(rows.collect::<rusqlite::Result<_>>()?)
}

/// The trial of one pod, whether or not its app has a route.
pub(super) fn row(c: &Connection, app: &str, pod: &str) -> Result<Option<Trial>> {
    Ok(trials(c, Some((app, pod)))?.pop().map(|(_, t)| t))
}

/// Whether a route of the app sends requests to `pod`.
pub(crate) fn routed(c: &Connection, app: &str, pod: &str) -> Result<bool> {
    Ok(c.prepare_cached(
        "SELECT EXISTS (SELECT 1 FROM resource
                        WHERE kind = 'route'
                          AND (app = ?1 OR (app = '' AND json_extract(spec, '$.app') = ?1))
                          AND instr(json_extract(spec, '$.target'), ?2) = 1)",
    )?
    .query_row(params![app, format!("{pod}:")], |r| r.get(0))?)
}

/// The trial of one pod that gets requests.
pub(crate) fn of(c: &Connection, app: &str, pod: &str) -> Result<Option<Trial>> {
    match row(c, app, pod)? {
        Some(trial) if routed(c, app, pod)? => Ok(Some(trial)),
        _ => Ok(None),
    }
}

/// The oldest version below `below` that has a pod which is not stopping.
pub(super) fn oldest(c: &Connection, app: &str, pod: &str, below: u64) -> Result<Option<u64>> {
    oldest_of(c, app, pod, below, false)
}

/// [`oldest`], or with `stopping` of all pods that are still there.
fn oldest_of(
    c: &Connection,
    app: &str,
    pod: &str,
    below: u64,
    stopping: bool,
) -> Result<Option<u64>> {
    let g: Option<i64> = c
        .prepare_cached(
            "SELECT MIN(generation) FROM allocation
             WHERE instance >= ?1 AND instance < ?2 AND generation < ?3
               AND (state = 'active' OR ?4)",
        )?
        .query_row(
            params![
                format!("{app}/{pod}/"),
                format!("{app}/{pod}0"),
                db::i(below),
                stopping
            ],
            |r| r.get(0),
        )?;
    Ok(g.map(db::u))
}

/// A pod of a new version was placed: its trial begins with the first one that has an older pod
/// beside it. The caller checked that the pod has no disk of its own.
pub(super) fn placed(ctx: &Ctx<'_>, instance: &InstanceId, generation: u64) -> Result<()> {
    let (app, pod) = (instance.app.as_str(), instance.pod.as_str());
    let before = row(ctx.c, app, pod)?;
    if before.as_ref().is_some_and(|t| t.generation >= generation) {
        return Ok(());
    }
    let Some(oldest) = oldest(ctx.c, app, pod, generation)? else {
        return Ok(());
    };
    // The version before stays the reserve when another deploy cuts a trial short.
    start(
        ctx,
        app,
        pod,
        generation,
        before.map_or(oldest, |t| t.reserve),
    )
}

/// The trial of `generation` begins with this entry, beside the pods of `reserve`.
pub(super) fn start(
    ctx: &Ctx<'_>,
    app: &str,
    pod: &str,
    generation: u64,
    reserve: u64,
) -> Result<()> {
    ctx.c.execute(
        "INSERT INTO rollout_trial (app, pod, generation, started, reserve)
         VALUES (?1, ?2, ?3, ?4, ?5)
         ON CONFLICT (app, pod) DO UPDATE SET generation = excluded.generation,
             started = excluded.started, exit_code = NULL, exited_at = NULL",
        params![app, pod, db::i(generation), db::i(ctx.idx), db::i(reserve)],
    )?;
    Ok(())
}

/// A container of `a` exited, which had been ready before. Such an exit ends the trial of its
/// version, in a rollout with steps as [`steps::exited`] says; one that never got ready counts for
/// the crash loop alone. A container that hangs and is started again ([`rollout::HANGS`]) counts as
/// one more exit in a rollout with steps. The trial of ten seconds is over before that shows.
///
/// [`rollout::HANGS`]: super::rollout::HANGS
pub(super) fn exited(ctx: &Ctx<'_>, a: &AllocationRecord, message: &str) -> Result<()> {
    let (app, pod) = (a.instance.app.as_str(), a.instance.pod.as_str());
    let Some(trial) = of(ctx.c, app, pod)?.filter(|t| t.exited.is_none()) else {
        return Ok(());
    };
    let hangs = message == super::rollout::HANGS;
    let ends = match steps::load(ctx.c, app, pod)? {
        Some(step) => steps::exited(ctx, &trial, &step, a, hangs)?,
        None => !hangs && trial.generation == a.generation,
    };
    if !ends {
        return Ok(());
    }
    ctx.c.execute(
        "UPDATE rollout_trial SET exit_code = ?3, exited_at = ?4 WHERE app = ?1 AND pod = ?2",
        params![app, pod, exit_code(message), ctx.at],
    )?;
    Ok(())
}

/// From now on the version before is the one that serves, and `generation` failed beside it.
pub(super) fn put_failed(c: &Connection, app: &str, pod: &str, generation: u64) -> Result<()> {
    c.execute(
        "UPDATE rollout_trial SET failed = ?3 WHERE app = ?1 AND pod = ?2 AND reserve < ?3",
        params![app, pod, db::i(generation)],
    )?;
    Ok(())
}

/// The rollout of `generation` failed. Whether that was the verdict of its trial.
pub(super) fn failed(
    ctx: &Ctx<'_>,
    app: &str,
    pod: &str,
    generation: u64,
    message: Option<&str>,
) -> Result<bool> {
    if row(ctx.c, app, pod)?.is_none()
        && let Some(before) = oldest(ctx.c, app, pod, generation)?
        && steps::template(ctx.c, app, pod, before)?.is_some()
        && let Some((spec, _)) = db::get_typed::<Pod>(ctx.c, Kind::Pod, app, pod)?
        && !super::alloc::is_stateful(ctx.c, app, &spec)?
    {
        // None of its pods found room: the version before is the one to keep all the same.
        start(ctx, app, pod, generation, before)?;
    }
    put_failed(ctx.c, app, pod, generation)?;
    let current = db::get_resource(ctx.c, Kind::Pod, app, pod)?.map(|r| r.generation);
    Ok(message.is_some_and(|m| m.starts_with(FAILED))
        && current == Some(generation)
        && row(ctx.c, app, pod)?.is_some())
}

/// Only a leader with completed reports may propose retirement. Apply uses committed
/// inputs alone and rechecks the cohort, membership, exits and readiness.
pub(super) fn judge(
    ctx: &Ctx<'_>,
    app: &str,
    pod: &str,
    started: LogIndex,
    generation: u64,
    verdict: &TrialVerdict,
) -> Response {
    let Some(t) = of(ctx.c, app, pod)? else {
        return Ok(Outcome::Ignored);
    };
    if t.started != started
        || t.generation != generation
        || t.failed >= generation
        || db::get_resource(ctx.c, Kind::Pod, app, pod)?.is_none_or(|r| r.generation != generation)
    {
        return Ok(Outcome::Ignored);
    }
    let (wave, ingress, requests) = match verdict {
        TrialVerdict::Failed(message) => {
            return super::rollout::set_state(ctx, app, pod, generation, "failed", Some(message));
        }
        TrialVerdict::Passed {
            wave,
            ingress,
            requests,
        } => (wave, ingress, requests),
    };
    let machines = db::all_machines(ctx.c)?;
    let policy = super::zones::Policy::current(ctx.c)?;
    if t.exited.is_some()
        || participants(machines.iter().filter(|m| policy.trial_member(m))) != *ingress
    {
        return Ok(Outcome::Ignored);
    }
    let up: BTreeSet<_> = machines
        .iter()
        .filter(|m| m.joined && m.reachable)
        .map(|m| m.id)
        .collect();
    let step = steps::load(ctx.c, app, pod)?;
    if step
        .as_ref()
        .is_some_and(|s| s.share < 100 || s.passed.is_some())
    {
        return Ok(Outcome::Ignored);
    }
    let rows = db::allocs_with_prefix(ctx.c, &format!("{app}/{pod}/"))?;
    let active = || rows.iter().filter(|a| a.state == AllocationState::Active);
    let mut ready = BTreeSet::new();
    let mut observed = TrialWave {
        step: step.as_ref().map_or(0, |s| s.at),
        ..TrialWave::default()
    };
    for a in active().filter(|a| a.generation == generation) {
        if a.status != CommittedStatus::Ready || !up.contains(&a.machine) {
            return Ok(Outcome::Ignored);
        }
        let d = super::rollout::detail_at(ctx.c, &a.instance, generation, a.allocated_at)?;
        if !super::rollout::PodDetail::held(d.as_ref(), ctx.at) {
            return Ok(Outcome::Ignored);
        }
        observed.include(a);
        ready.insert(a.instance.ordinal);
    }
    if observed != *wave {
        return Ok(Outcome::Ignored);
    }
    if let Some(step) = &step {
        let wanted =
            db::get_typed::<Pod>(ctx.c, Kind::Pod, app, pod)?.map_or(0, |(p, _)| p.replicas);
        let all = (0..wanted).all(|n| ready.contains(&n));
        if steps::passed(ctx, app, pod, step, all, requests.unwrap_or_default())? {
            return Ok(Outcome::Done);
        }
    }
    // A constrained cluster may have placed just the first few slots. Only those
    // reserves can go. The next placements get another observation window.
    for a in active().filter(|a| a.generation <= t.reserve && ready.contains(&a.instance.ordinal)) {
        super::alloc::stop_intent(ctx, a)?;
    }
    Ok(Outcome::Done)
}

/// A machine out of contact may still be serving and have rejected the trial.
/// Only a committed change of membership or ingress role releases its vote.
pub(crate) fn participants<'a>(
    machines: impl Iterator<Item = &'a MachineRecord>,
) -> Vec<MachineId> {
    let mut ingress: Vec<_> = machines
        .filter(|m| m.joined && crate::proxy::is_ingress(m))
        .map(|m| m.id)
        .collect();
    ingress.sort_unstable();
    ingress
}

/// Keep the exclusion of every failed or superseded generation, even for
/// ordinals added during the trial, until the last such copy has gone.
pub(super) fn withdrawn(c: &Connection, a: &AllocationRecord) -> Result<()> {
    settle(c, &a.instance.app, &a.instance.pod)
}

/// The rows of a pod that has no version before any more go. A deployment that had passed stays
/// ready while the pods that were only kept stop, so its rows go with the last of them.
pub(super) fn settle(c: &Connection, app: &str, pod: &str) -> Result<()> {
    let Some(trial) = row(c, app, pod)? else {
        return Ok(());
    };
    let current = db::get_resource(c, Kind::Pod, app, pod)?.map_or(u64::MAX, |r| r.generation);
    let passed = steps::load(c, app, pod)?.is_some_and(|s| s.passed.is_some());
    if oldest_of(c, app, pod, current.max(trial.generation), passed)?.is_none()
        && !steps::comes_back(c, app, pod)?
    {
        steps::forget(c, app, pod)?;
    }
    Ok(())
}

/// Who watches a rollout with steps, and what they see of the wanted version.
pub(super) struct Seen {
    /// Its ready pods, as the ingress machines have them in their tables.
    pub wave: TrialWave,
    /// How many slots had a ready pod without a break for the hold.
    pub held: u64,
    /// Whether that is every slot that has a pod.
    pub whole: bool,
    pub ingress: Vec<MachineId>,
}

pub(super) fn observed(ctx: &Ctx<'_>, app: &str, pod: &str, generation: u64) -> Result<Seen> {
    let machines = db::all_machines(ctx.c)?;
    let policy = super::zones::Policy::current(ctx.c)?;
    let up: BTreeSet<_> = machines
        .iter()
        .filter(|m| m.joined && m.reachable)
        .map(|m| m.id)
        .collect();
    let mut wave = TrialWave::default();
    let (mut placed, mut held) = (BTreeSet::new(), BTreeSet::new());
    for a in db::allocs_with_prefix(ctx.c, &format!("{app}/{pod}/"))? {
        if a.generation != generation
            || a.state != AllocationState::Active
            || !up.contains(&a.machine)
        {
            continue;
        }
        placed.insert(a.instance.ordinal);
        if a.status != CommittedStatus::Ready {
            continue;
        }
        wave.include(&a);
        let d = super::rollout::detail_at(ctx.c, &a.instance, generation, a.allocated_at)?;
        if super::rollout::PodDetail::held(d.as_ref(), ctx.at) {
            held.insert(a.instance.ordinal);
        }
    }
    Ok(Seen {
        wave,
        held: held.len() as u64,
        whole: placed == held,
        ingress: participants(machines.iter().filter(|m| policy.trial_member(m))),
    })
}

/// Whether the app has a pod of the version before that serves.
pub(super) fn reserve_serves(c: &Connection, instance: &InstanceId, trial: &Trial) -> Result<bool> {
    serves(c, &instance.app, &instance.pod, trial.reserve)
}

/// Whether a pod of version `generation` or an older one serves: ready, not stopping, and on a
/// machine that is reachable.
pub(super) fn serves(c: &Connection, app: &str, pod: &str, generation: u64) -> Result<bool> {
    Ok(c.prepare_cached(
        "SELECT 1 FROM allocation a JOIN machine m ON m.id = a.machine
         WHERE a.instance >= ?1 AND a.instance < ?3 AND a.generation <= ?2 AND a.state = 'active'
           AND a.status = 'ready' AND m.joined = 1 AND m.reachable = 1",
    )?
    .query_row(
        params![
            format!("{app}/{pod}/"),
            db::i(generation),
            format!("{app}/{pod}0")
        ],
        |_| Ok(()),
    )
    .optional()?
    .is_some())
}
