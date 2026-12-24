//! (1.2.6) The trial of a new version (plans/1.2.6/rollouts.md): it gets requests as soon as a
//! pod of it is ready, a few first, while the pods of the version before stay beside it. Each
//! ingress judges what it answers and turns back at once by itself ([`crate::ingress::trial`]);
//! what is committed here tells all of them which pods are which.
//!
//! One row for each pod of an app that has a new version placed beside an older one. It stays
//! until the last pod of the version before is retired, and it counts only while the app has a
//! route. A trial that failed is a `rollout_state` row `failed`, like a crash loop.
//!
//! Older daemons don't have the table. No row is written while one may be in the cluster, and
//! without a row everything goes as in 1.2.5.

use super::apply::Ctx;
use super::db;
use super::rollout::exit_code;
use super::rows::Rows;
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
    let routed: BTreeSet<(&str, &str)> = snap
        .routes
        .iter()
        .filter_map(|(app, route)| {
            let named = route.app.as_deref().unwrap_or_default();
            let app = if app.is_empty() { named } else { app.as_str() };
            Some((app, crate::net::route_target(&route.target)?.0))
        })
        .collect();
    trials
        .iter()
        .filter(|((app, pod), _)| routed.contains(&(app.as_str(), pod.as_str())))
        .cloned()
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
fn row(c: &Connection, app: &str, pod: &str) -> Result<Option<Trial>> {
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

/// Whether every daemon knows trials. It follows from the committed state alone.
pub(crate) fn known(c: &Connection) -> bool {
    matches!(super::update::older_daemon(c, super::SINCE_126), Ok(None))
}

/// The oldest version up to `below` that has a pod which is not stopping.
fn oldest(c: &Connection, app: &str, pod: &str, below: u64) -> Result<Option<u64>> {
    let g: Option<i64> = c
        .prepare_cached(
            "SELECT MIN(generation) FROM allocation
             WHERE instance >= ?1 AND instance < ?2 AND generation < ?3 AND state = 'active'",
        )?
        .query_row(
            params![
                format!("{app}/{pod}/"),
                format!("{app}/{pod}0"),
                db::i(below)
            ],
            |r| r.get(0),
        )?;
    Ok(g.map(db::u))
}

/// A pod of a new version was placed: its trial begins with the first one that has an older pod
/// beside it. The caller checked that the pod has no disk of its own and that [`known`] holds.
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
    let reserve = before.map_or(oldest, |t| t.reserve);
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
/// version; one that never got ready counts for the crash loop alone.
pub(super) fn exited(ctx: &Ctx<'_>, a: &AllocationRecord, message: &str) -> Result<()> {
    let (app, pod) = (a.instance.app.as_str(), a.instance.pod.as_str());
    if of(ctx.c, app, pod)?.is_none_or(|t| t.generation != a.generation || t.exited.is_some()) {
        return Ok(());
    }
    ctx.c.execute(
        "UPDATE rollout_trial SET exit_code = ?3, exited_at = ?4 WHERE app = ?1 AND pod = ?2",
        params![app, pod, exit_code(message), ctx.at],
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
    ctx.c.execute(
        "UPDATE rollout_trial SET failed = ?3 WHERE app = ?1 AND pod = ?2 AND reserve < ?3",
        params![app, pod, db::i(generation)],
    )?;
    let current = db::get_resource(ctx.c, Kind::Pod, app, pod)?.map(|r| r.generation);
    Ok(message.is_some_and(|m| m.starts_with(FAILED))
        && current == Some(generation)
        && row(ctx.c, app, pod)?.is_some())
}

/// Only a leader with completed reports may propose retirement. Apply uses committed
/// inputs alone and rechecks the cohort, membership, migration, exits and readiness.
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
    let (wave, ingress) = match verdict {
        TrialVerdict::Failed(message) => {
            return super::rollout::set_state(ctx, app, pod, generation, "failed", Some(message));
        }
        TrialVerdict::Passed { wave, ingress } => (wave, ingress),
    };
    let machines = db::all_machines(ctx.c)?;
    if t.exited.is_some() || participants(machines.iter()).as_ref() != Some(ingress) {
        return Ok(Outcome::Ignored);
    }
    for &id in ingress {
        if super::ingress::still_moves(ctx.c, id)? {
            return Ok(Outcome::Ignored);
        }
    }
    let up: BTreeSet<_> = machines
        .iter()
        .filter(|m| m.joined && m.reachable)
        .map(|m| m.id)
        .collect();
    let rows = db::allocs_with_prefix(ctx.c, &format!("{app}/{pod}/"))?;
    let active = || rows.iter().filter(|a| a.state == AllocationState::Active);
    let mut ready = BTreeSet::new();
    let mut observed = TrialWave::default();
    for a in active().filter(|a| a.generation == generation) {
        if a.status != CommittedStatus::Ready
            || !up.contains(&a.machine)
            || super::rollout::traffic_held(ctx.c, a)?
        {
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
    // A constrained cluster may have placed just the first few slots. Only those
    // reserves can go. The next placements get another observation window.
    for a in active().filter(|a| a.generation <= t.reserve && ready.contains(&a.instance.ordinal)) {
        super::alloc::stop_intent(ctx, a)?;
    }
    Ok(Outcome::Done)
}

/// A disconnected ingress cannot hold back the ones still serving. If all have
/// disappeared, wait for a report or the committed removal of the last one.
pub(crate) fn participants<'a>(
    machines: impl Iterator<Item = &'a MachineRecord>,
) -> Option<Vec<MachineId>> {
    let mut ingress = Vec::new();
    let mut any = false;
    for m in machines.filter(|m| m.joined && crate::proxy::is_ingress(m)) {
        any = true;
        if m.reachable {
            ingress.push(m.id);
        }
    }
    ingress.sort_unstable();
    (!any || !ingress.is_empty()).then_some(ingress)
}

/// Keep the exclusion of every failed or superseded generation, even for
/// ordinals added during the trial, until the last such copy has gone.
pub(super) fn withdrawn(c: &Connection, a: &AllocationRecord) -> Result<()> {
    let (app, pod) = (a.instance.app.as_str(), a.instance.pod.as_str());
    let Some(trial) = row(c, app, pod)? else {
        return Ok(());
    };
    let current = db::get_resource(c, Kind::Pod, app, pod)?.map_or(u64::MAX, |r| r.generation);
    if oldest(c, app, pod, current.max(trial.generation))?.is_none() {
        c.execute(
            "DELETE FROM rollout_trial WHERE app = ?1 AND pod = ?2",
            params![app, pod],
        )?;
    }
    Ok(())
}

/// Whether the app has a pod of the version before that serves: ready, not stopping, and
/// on a machine that is reachable.
pub(super) fn reserve_serves(c: &Connection, instance: &InstanceId, trial: &Trial) -> Result<bool> {
    Ok(c.prepare_cached(
        "SELECT 1 FROM allocation a JOIN machine m ON m.id = a.machine
         WHERE a.instance >= ?1 AND a.instance < ?3 AND a.generation <= ?2 AND a.state = 'active'
           AND a.status = 'ready' AND m.joined = 1 AND m.reachable = 1",
    )?
    .query_row(
        params![
            format!("{}/{}/", instance.app, instance.pod),
            db::i(trial.reserve),
            format!("{}/{}0", instance.app, instance.pod)
        ],
        |_| Ok(()),
    )
    .optional()?
    .is_some())
}
