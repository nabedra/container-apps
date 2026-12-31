//! (1.3.1) Updates of an app whose pods have a disk of their own
//! (plans/1.3.1/failed-updates.md). One disk can't take two versions at once, so the old pod of a
//! slot stops before the new one starts. Two things keep that short:
//!
//! - The machine with the disk downloads the image of the new version while the old pod serves.
//! - A slot remembers the last version that worked in it. When the new one fails there, that one
//!   starts again, with the same disk and with what it had ([`Template`]). Nothing that came since
//!   keeps it out: its room is kept for it ([`Kept`]).
//!
//! A `disk_slot` row says that for each slot whose declared version has not passed yet. A slot
//! without one runs the declared version, and what happens to its pods is no matter of an update.
//!
//! | phase | the slot is for | it ends |
//! |---|---|---|
//! | [`Phase::Waits`] | what runs | when it is this slot's turn ([`fetch`]) |
//! | [`Phase::Fetch`] | what runs | when the image is there and the old pod stops ([`replace`]) |
//! | [`Phase::Try`] | the declared version | when that passed ([`passed`]) or failed ([`failed`]) |
//! | [`Phase::Back`] | what runs | with the next deploy ([`replaced`]) |
//!
//! Two pods never have a disk at once, for a slot is for one version at a time and
//! `alloc::allocate` places its pod only when the slot has none that may still mount the disk.

use super::apply::Ctx;
use super::least::Counting;
use super::steps::{Halt, Template};
use super::{alloc, db, deploy, lifecycle, rollout, steps, trial};
use crate::types::*;
use crate::{Error, Result};
use rusqlite::{Connection, OptionalExtension, params};
use std::collections::{BTreeMap, BTreeSet};
use std::sync::Arc;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Phase {
    /// Another slot of the pod is updated first.
    Waits,
    /// Its machine downloads the image of the declared version.
    Fetch,
    /// The declared version has the slot, until it has passed or failed.
    Try,
    /// The declared version failed, here or in another slot.
    Back,
}

impl Phase {
    const ALL: [(Phase, &'static str); 4] = [
        (Phase::Waits, "waits"),
        (Phase::Fetch, "fetch"),
        (Phase::Try, "try"),
        (Phase::Back, "back"),
    ];

    fn name(self) -> &'static str {
        Phase::ALL
            .iter()
            .find(|(p, _)| *p == self)
            .map_or("", |p| p.1)
    }

    fn parse(name: &str) -> Result<Phase> {
        let found = Phase::ALL.iter().find(|(_, n)| *n == name);
        found
            .map(|(p, _)| *p)
            .ok_or_else(|| Error::internal(format!("bad phase {name:?} in disk_slot")))
    }
}

/// A `disk_slot` row.
#[derive(Clone, Debug, PartialEq)]
pub struct DiskSlot {
    /// The last version that worked in this slot.
    pub runs: u64,
    /// What that is, unless it is the declared one.
    pub template: Option<Arc<Template>>,
    pub phase: Phase,
    /// The entry with which the phase began, or the download on this machine: its name.
    pub at: LogIndex,
    /// When that was, or when the machine was back in contact.
    pub since: Millis,
    /// Where the pod of the slot is, or was last.
    pub machine: Option<MachineId>,
    /// The image is there.
    pub fetched: bool,
    /// Why the last try to download it failed.
    pub message: Option<String>,
    /// A pod that was placed before this entry starts again (`:restart`).
    pub renew: LogIndex,
    /// Its room, from when its pod stops for this module until it is placed again.
    pub kept: Option<Kept>,
}

/// What the pod of the last version that worked in a slot had on its machine. No other pod, job or
/// sandbox gets it while another version is tried there. Its quotas count it as well
/// (`state/quota.rs`), and one that was lowered since does not keep that version out.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Kept {
    pub machine: MachineId,
    pub cpu_milli: u64,
    pub memory_bytes: u64,
}

impl Kept {
    fn of(a: &AllocationRecord) -> Kept {
        Kept {
            machine: a.machine,
            cpu_milli: a.cpu_milli,
            memory_bytes: a.memory_bytes,
        }
    }

    /// What of it the `pods` of its slot don't have now.
    fn left<'a>(
        &self,
        counting: Counting,
        pods: impl IntoIterator<Item = &'a AllocationRecord>,
    ) -> Quantity {
        let counted = |cpu_milli, memory_bytes| {
            counting.of(Quantity {
                cpu_milli,
                memory_bytes,
                ..Default::default()
            })
        };
        let mut left = counted(self.cpu_milli, self.memory_bytes);
        for a in pods.into_iter().filter(|a| a.machine == self.machine) {
            let has = counted(a.cpu_milli, a.memory_bytes);
            left.cpu_milli = left.cpu_milli.saturating_sub(has.cpu_milli);
            left.memory_bytes = left.memory_bytes.saturating_sub(has.memory_bytes);
        }
        left
    }
}

/// Whether `q` more is too much for a machine that has `all` and has given `used`. What is `kept`
/// for the slot is part of `used` and is room for it, also on a machine that gave more than it has.
pub(crate) fn over(used: u64, q: u64, kept: Option<u64>, all: u64) -> bool {
    match kept {
        Some(kept) if q <= kept => false,
        kept => used.saturating_add(q - kept.unwrap_or(0)) > all,
    }
}

impl DiskSlot {
    /// The version that the slot is for, while `current` is declared.
    pub fn due(&self, current: u64) -> u64 {
        match self.phase {
            Phase::Try => current,
            _ => self.runs,
        }
    }

    /// Whether `generation` worked here and comes back to what is kept for it.
    pub fn returns(&self, generation: u64) -> bool {
        self.kept.is_some() && self.runs == generation
    }

    /// Whether the declared version may still come to this slot without another deploy.
    pub fn open(&self) -> bool {
        self.phase != Phase::Back
    }
}

impl super::ClusterSnapshot {
    /// The rows of a pod, by slot.
    pub fn disk_slots_of<'a>(&'a self, app: &str, pod: &str) -> BTreeMap<u32, &'a DiskSlot> {
        self.disk_slots
            .range(|(i, _)| (i.app.as_str(), i.pod.as_str()).cmp(&(app, pod)))
            .map(|(i, s)| (i.ordinal, s))
            .collect()
    }

    /// The slots for which room is kept, on which machine, and what of it their pods don't have.
    pub(crate) fn kept(&self) -> impl Iterator<Item = (&InstanceId, MachineId, Quantity)> {
        self.disk_slots.iter().filter_map(|(i, slot)| {
            let kept = slot.kept?;
            let pods = self.allocations.range(|a| a.instance.cmp(i));
            Some((i, kept.machine, kept.left(self.counting, pods)))
        })
    }

    /// What is there once `old` is gone. When the image of the declared version is what it waited
    /// for, the slot is for that one then, and else for the one that it is for now.
    pub(crate) fn once_replaced(&self, old: &AllocationRecord) -> super::ClusterSnapshot {
        let i = &old.instance;
        let mut next = self.clone();
        let Some(slot) = self.disk_slots.get(i) else {
            return next;
        };
        next.quotas.keep(i);
        let slot = DiskSlot {
            phase: match slot.phase {
                Phase::Fetch => Phase::Try,
                phase => phase,
            },
            kept: Some(Kept::of(old)),
            ..slot.clone()
        };
        (next.disk_slots).put(|(of, _)| of.cmp(i), [(i.clone(), slot)]);
        next.allocations.put(|a| a.instance.cmp(i), []);
        next
    }
}

// ───────────────────────────── the format ─────────────────────────────

/// `state_meta`: there are, or were, rows of this module. From the first one on no machine with an
/// older daemon joins: it could neither read them nor download an image ahead.
const FORMAT: &str = "disk_slot_format_1_3_1";
const FIRST: &str = "1.3.1";

/// Whether every machine knows these rows. Until then there are none, and an update of an app with
/// a disk goes on as before 1.3.1.
fn known(c: &Connection) -> Result<bool> {
    Ok(db::meta_get(c, FORMAT)? > 0 || super::update::supports(c, FIRST)?)
}

/// A machine that joins must know what is committed.
pub(super) fn check_reader(c: &Connection, info: &MachineInfo) -> Result<()> {
    if db::meta_get(c, FORMAT)? > 0
        && !crate::update::release::compare(&info.daemon_version, FIRST).is_some_and(|o| o.is_ge())
    {
        return Err(Error::conflict(format!(
            "updates of apps with a disk in this cluster require nca {FIRST} or later: install it \
             on this machine first"
        )));
    }
    Ok(())
}

// ───────────────────────────── rows ─────────────────────────────

/// Every row, or those of the pod `one`, by slot.
pub(super) fn rows(
    c: &Connection,
    one: Option<(&str, &str)>,
) -> Result<Vec<(InstanceId, DiskSlot)>> {
    let clause = if one.is_some() {
        "WHERE app = ?1 AND pod = ?2 ORDER BY ordinal"
    } else {
        "WHERE ?1 = ?2 ORDER BY app, pod, ordinal"
    };
    let (app, pod) = one.unwrap_or_default();
    let found: Vec<(InstanceId, String, [Option<String>; 2], [u64; 2], DiskSlot)> = {
        let mut st = c.prepare_cached(&format!(
            "SELECT app, pod, ordinal, phase, machine, runs, at, since, fetched, message, renew,
                    kept, kept_cpu, kept_memory
             FROM disk_slot {clause}"
        ))?;
        let rows = st.query_map([app, pod], |r| {
            let (app, pod): (String, String) = (r.get(0)?, r.get(1)?);
            Ok((
                InstanceId::new(&app, &pod, r.get(2)?),
                r.get(3)?,
                [r.get(4)?, r.get(11)?],
                [db::u(r.get(12)?), db::u(r.get(13)?)],
                DiskSlot {
                    runs: db::u(r.get(5)?),
                    template: None,
                    phase: Phase::Waits,
                    at: db::u(r.get(6)?),
                    since: r.get(7)?,
                    machine: None,
                    fetched: r.get(8)?,
                    message: r.get(9)?,
                    renew: db::u(r.get(10)?),
                    kept: None,
                },
            ))
        })?;
        rows.collect::<rusqlite::Result<_>>()?
    };
    let mut templates: BTreeMap<(String, String, u64), Option<Arc<Template>>> = BTreeMap::new();
    let mut out = Vec::with_capacity(found.len());
    for (i, phase, [machine, kept], [cpu_milli, memory_bytes], slot) in found {
        let template = match templates.entry((i.app.clone(), i.pod.clone(), slot.runs)) {
            std::collections::btree_map::Entry::Occupied(known) => known.get().clone(),
            std::collections::btree_map::Entry::Vacant(new) => {
                let template = steps::template(c, &i.app, &i.pod, slot.runs)?.map(Arc::new);
                new.insert(template).clone()
            }
        };
        let slot = DiskSlot {
            template,
            phase: Phase::parse(&phase)?,
            machine: machine.map(|m| m.parse()).transpose()?,
            kept: match kept {
                Some(machine) => Some(Kept {
                    machine: machine.parse()?,
                    cpu_milli,
                    memory_bytes,
                }),
                None => None,
            },
            ..slot
        };
        out.push((i, slot));
    }
    Ok(out)
}

pub(super) fn of(c: &Connection, i: &InstanceId) -> Result<Option<DiskSlot>> {
    let mut rows = rows(c, Some((&i.app, &i.pod)))?.into_iter();
    Ok(rows.find(|(of, _)| of == i).map(|(_, slot)| slot))
}

/// The newest version that some slot of the pod may go back to.
pub(super) fn before(c: &Connection, app: &str, pod: &str) -> Result<Option<Arc<Template>>> {
    let rows = rows(c, Some((app, pod)))?;
    let templates = rows.into_iter().filter_map(|(_, s)| s.template);
    Ok(templates.max_by_key(|t| t.generation))
}

/// The versions that a slot of the pod may go back to: what they use stays.
pub(super) fn named(c: &Connection, app: &str, pod: &str) -> Result<BTreeSet<u64>> {
    let mut st = c.prepare_cached("SELECT runs FROM disk_slot WHERE app = ?1 AND pod = ?2")?;
    let rows = st.query_map([app, pod], |r| Ok(db::u(r.get(0)?)))?;
    Ok(rows.collect::<rusqlite::Result<_>>()?)
}

/// The slots for which `machine` keeps room, and what of it their pods don't have
/// ([`super::ClusterSnapshot::kept`]).
pub(super) fn kept_on(c: &Connection, machine: MachineId) -> Result<Vec<(InstanceId, Quantity)>> {
    let counting = Counting::read(c)?;
    let mut st = c.prepare_cached(
        "SELECT app, pod, ordinal, kept_cpu, kept_memory FROM disk_slot WHERE kept = ?1
         ORDER BY app, pod, ordinal",
    )?;
    let kept = st.query_map([machine.to_string()], |r| {
        let (app, pod): (String, String) = (r.get(0)?, r.get(1)?);
        let kept = Kept {
            machine,
            cpu_milli: db::u(r.get(3)?),
            memory_bytes: db::u(r.get(4)?),
        };
        Ok((InstanceId::new(&app, &pod, r.get(2)?), kept))
    })?;
    let mut out = Vec::new();
    for row in kept {
        let (i, kept) = row?;
        let left = kept.left(counting, &db::allocs_of_instance(c, &i)?);
        out.push((i, left));
    }
    Ok(out)
}

/// Keeps `room` for what slot `i` runs. `most`: the maximums that its quotas count
/// ([`rollout::Limits`]).
fn keep(c: &Connection, i: &InstanceId, room: &Kept, most: Option<rollout::Limits>) -> Result<()> {
    let (max_cpu, max_memory) = most.unzip();
    c.execute(
        "UPDATE disk_slot SET kept = ?4, kept_cpu = ?5, kept_memory = ?6, kept_max_cpu = ?7,
                kept_max_memory = ?8
         WHERE app = ?1 AND pod = ?2 AND ordinal = ?3",
        params![
            i.app,
            i.pod,
            i.ordinal,
            room.machine.to_string(),
            db::i(room.cpu_milli),
            db::i(room.memory_bytes),
            max_cpu,
            max_memory
        ],
    )?;
    Ok(())
}

/// Whether an update of the pod is on its way.
pub(super) fn updating(c: &Connection, app: &str, pod: &str) -> Result<bool> {
    let rows = rows(c, Some((app, pod)))?;
    Ok(rows.iter().any(|(_, s)| s.open()))
}

/// `slot` in its next `phase`, which begins with this entry.
fn enter(ctx: &Ctx<'_>, i: &InstanceId, phase: Phase, machine: Option<MachineId>) -> Result<()> {
    ctx.c.execute(
        "UPDATE disk_slot SET phase = ?4, at = ?5, since = ?6, machine = coalesce(?7, machine),
                fetched = 0, message = NULL
         WHERE app = ?1 AND pod = ?2 AND ordinal = ?3",
        params![
            i.app,
            i.pod,
            i.ordinal,
            phase.name(),
            db::i(ctx.idx),
            ctx.at,
            machine.map(|m| m.to_string())
        ],
    )?;
    Ok(())
}

fn put(
    ctx: &Ctx<'_>,
    i: &InstanceId,
    runs: u64,
    phase: Phase,
    machine: Option<MachineId>,
    renew: LogIndex,
) -> Result<()> {
    if db::meta_get(ctx.c, FORMAT)? == 0 {
        db::meta_set(ctx.c, FORMAT, 1)?;
    }
    ctx.c.execute(
        "INSERT INTO disk_slot (app, pod, ordinal, runs, phase, at, since, renew)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8)
         ON CONFLICT (app, pod, ordinal) DO UPDATE SET runs = excluded.runs,
             renew = excluded.renew",
        params![
            i.app,
            i.pod,
            i.ordinal,
            db::i(runs),
            phase.name(),
            db::i(ctx.idx),
            ctx.at,
            db::i(renew)
        ],
    )?;
    enter(ctx, i, phase, machine)
}

pub(super) fn forget(c: &Connection, app: &str, pod: &str) -> Result<()> {
    c.execute(
        "DELETE FROM disk_slot WHERE app = ?1 AND pod = ?2",
        params![app, pod],
    )?;
    Ok(())
}

fn active(rows: &[AllocationRecord]) -> impl Iterator<Item = &AllocationRecord> {
    (rows.iter()).filter(|a| a.state == AllocationState::Active)
}

// ───────────────────────────── a new version ─────────────────────────────

/// Another version of a pod, `new`, is about to take the place of `old`, which was `declared`.
/// Whoever calls this has kept the template of that one ([`steps::keep_template`]).
///
/// Each slot goes on with the version that worked in it last until the machine of its disk is ready
/// for the new one. A slot that has no pod or in which none has worked, or an app that is stopped
/// or asleep, has nothing that serves meanwhile: it gets the new version at once. Where none has
/// worked, the slot then goes back to what the others run. Without a version that worked in any
/// slot there is none to go back to, and the pods are replaced as they were before 1.3.1.
pub(super) fn replaced(
    ctx: &Ctx<'_>,
    app: &App,
    old: &Pod,
    declared: u64,
    new: &Pod,
) -> Result<()> {
    let (name, pod) = (app.name.as_str(), new.name.as_str());
    if !alloc::is_stateful(ctx.c, name, new)? || !known(ctx.c)? {
        return forget(ctx.c, name, pod);
    }
    let rows: BTreeMap<u32, DiskSlot> = (rows(ctx.c, Some((name, pod)))?.into_iter())
        .map(|(i, slot)| (i.ordinal, slot))
        .collect();
    let trial = trial::row(ctx.c, name, pod)?;
    let idle = app.stopped || old.replicas == 0;
    // In a pod with rows, a slot without one has the declared version since it passed there.
    let stands = !rows.is_empty()
        || (!rollout::has_failed(ctx.c, name, pod, declared)?
            && (idle || lifecycle::was_ready(ctx.c, name)?));
    let slots = match new.replicas {
        0 => rows
            .keys()
            .map(|n| n + 1)
            .max()
            .max(Some(old.replicas))
            .unwrap_or(0),
        some => some,
    };
    let mut found = Vec::new();
    for ordinal in 0..slots {
        let i = InstanceId::new(name, pod, ordinal);
        let pods = db::allocs_of_instance(ctx.c, &i)?;
        let runs = match rows.get(&ordinal) {
            Some(slot) => Some(slot.runs),
            None => {
                let last = trial.as_ref().map_or(declared, |t| t.reserve);
                match worked(ctx.c, &pods, last)? {
                    None if stands => Some(last),
                    found => found,
                }
            }
        };
        found.push((i, pods, runs));
    }
    // The oldest: a slot that an earlier update has not reached runs what this one ran before.
    let others = found.iter().filter_map(|(.., runs)| *runs).min();
    for (i, pods, own) in found {
        let Some(runs) = own.or(others) else {
            continue;
        };
        if steps::template(ctx.c, name, pod, runs)?.is_none() {
            continue;
        }
        let phase = if idle || pods.is_empty() || own.is_none() {
            Phase::Try
        } else {
            Phase::Waits
        };
        let machine = active(&pods).max_by_key(|a| a.allocated_at);
        put(ctx, &i, runs, phase, machine.map(|a| a.machine), 0)?;
    }
    if new.replicas > 0 {
        ctx.c.execute(
            "DELETE FROM disk_slot WHERE app = ?1 AND pod = ?2 AND ordinal >= ?3",
            params![name, pod, new.replicas],
        )?;
    }
    // Two versions with a disk are never beside each other, so there is no trial.
    steps::forget(ctx.c, name, pod)
}

/// The newest version up to `last` of which one of the `pods` of a slot has worked.
fn worked(c: &Connection, pods: &[AllocationRecord], last: u64) -> Result<Option<u64>> {
    let mut best = None;
    for a in active(pods).filter(|a| a.generation <= last) {
        let detail = rollout::detail_at(c, &a.instance, a.generation, a.allocated_at)?;
        if a.status == CommittedStatus::Ready || detail.is_some_and(|d| d.settled) {
            best = best.max(Some(a.generation));
        }
    }
    Ok(best)
}

/// The pod has the slots `from..to` now, which it had not before. They begin with what the other
/// slots run.
pub(super) fn added(ctx: &Ctx<'_>, app: &str, pod: &str, from: u32, to: u32) -> Result<()> {
    if from == 0 {
        started(ctx, app)?;
    }
    let rows = rows(ctx.c, Some((app, pod)))?;
    let last = (rows.iter().filter(|(_, s)| s.template.is_some())).max_by_key(|(_, s)| s.runs);
    let Some((_, last)) = last else {
        return Ok(());
    };
    let phase = if last.open() {
        Phase::Waits
    } else {
        Phase::Back
    };
    for ordinal in from..to {
        let i = InstanceId::new(app, pod, ordinal);
        if !rows.iter().any(|(of, _)| *of == i) {
            put(ctx, &i, last.runs, phase, None, 0)?;
        }
    }
    Ok(())
}

/// The pod has only `replicas` slots left. What failed in one of the others is remembered for when
/// it comes back, and an app that sleeps goes on with its update when it wakes up. Without a pod they
/// need no room.
pub(super) fn dropped(c: &Connection, app: &str, pod: &str, replicas: u32) -> Result<()> {
    c.execute(
        "UPDATE disk_slot SET kept = NULL WHERE app = ?1 AND pod = ?2 AND ordinal >= ?3",
        params![app, pod, replicas],
    )?;
    if replicas > 0 {
        c.execute(
            "DELETE FROM disk_slot
             WHERE app = ?1 AND pod = ?2 AND ordinal >= ?3 AND phase <> 'back'",
            params![app, pod, replicas],
        )?;
    }
    Ok(())
}

// ───────────────────────────── one slot after another ─────────────────────────────

/// Whether every slot of the pod has a pod that serves, or one of a version that is still to be
/// replaced, and no other slot is being updated.
fn others_stand(ctx: &Ctx<'_>, i: &InstanceId, pod: &Pod, current: u64) -> Result<bool> {
    let paced = trial::routed(ctx.c, &i.app, &i.pod)?;
    let slots: BTreeMap<u32, DiskSlot> = (rows(ctx.c, Some((&i.app, &i.pod)))?.into_iter())
        .map(|(of, slot)| (of.ordinal, slot))
        .collect();
    for ordinal in (0..pod.replicas).filter(|n| *n != i.ordinal) {
        let slot = slots.get(&ordinal);
        if slot.is_some_and(|s| matches!(s.phase, Phase::Fetch | Phase::Try)) {
            return Ok(false);
        }
        let due = slot.map_or(current, |s| s.due(current));
        let mut stands = false;
        for a in active(&db::allocs_of_instance(
            ctx.c,
            &InstanceId::new(&i.app, &i.pod, ordinal),
        )?) {
            let old = match slot {
                Some(s) => s.phase == Phase::Waits || a.allocated_at < s.renew,
                None => a.generation < current,
            };
            let detail = rollout::detail_at(ctx.c, &a.instance, a.generation, a.allocated_at)?;
            stands |= old
                || (a.generation == due
                    && a.status == CommittedStatus::Ready
                    && (!paced || rollout::PodDetail::held(detail.as_ref(), ctx.at)));
        }
        if !stands {
            return Ok(false);
        }
    }
    Ok(true)
}

/// The declared pod of `i`, while its app runs and the slot is one of its own.
fn wanted(ctx: &Ctx<'_>, i: &InstanceId) -> Result<Option<(Pod, u64)>> {
    let running =
        db::get_typed::<App>(ctx.c, Kind::App, "", &i.app)?.is_some_and(|(a, _)| !a.stopped);
    let pod = db::get_typed::<Pod>(ctx.c, Kind::Pod, &i.app, &i.pod)?;
    Ok(pod.filter(|(p, _)| running && i.ordinal < p.replicas))
}

/// `DiskSlot` with [`DiskStep::Fetch`]: the machine that has the slot's pod downloads the image of
/// `generation`.
fn fetch(ctx: &Ctx<'_>, i: &InstanceId, generation: u64) -> Response {
    let (Some(slot), Some((pod, current))) = (of(ctx.c, i)?, wanted(ctx, i)?) else {
        return Ok(Outcome::Ignored);
    };
    if slot.phase != Phase::Waits
        || generation != current
        || rollout::has_failed(ctx.c, &i.app, &i.pod, current)?
        || !others_stand(ctx, i, &pod, current)?
    {
        return Ok(Outcome::Ignored);
    }
    let pods = db::allocs_of_instance(ctx.c, i)?;
    let Some(machine) = active(&pods)
        .find(|a| a.generation == slot.runs)
        .map(|a| a.machine)
    else {
        return Ok(Outcome::Ignored);
    };
    download(ctx, i, &pod, machine)?;
    Ok(Outcome::Done)
}

/// `machine` begins to download what `pod` runs. A machine that cannot run the image has nothing to
/// download: the pod goes to another one.
fn download(ctx: &Ctx<'_>, i: &InstanceId, pod: &Pod, machine: MachineId) -> Result<()> {
    enter(ctx, i, Phase::Fetch, Some(machine))?;
    let platforms = super::read::image_platforms_of(ctx.c, &i.app)?;
    if let Some(archs) = platforms.get(&pod.image).filter(|a| !a.is_empty())
        && let Some(m) = db::get_machine(ctx.c, machine)?
        && !archs.contains(&crate::scheduler::model::machine_architecture(&m.info))
    {
        ctx.c.execute(
            "UPDATE disk_slot SET fetched = 1 WHERE app = ?1 AND pod = ?2 AND ordinal = ?3",
            params![i.app, i.pod, i.ordinal],
        )?;
    }
    Ok(())
}

/// What `machine` says about the download `at`: `starting` once the image is there, `failed` with
/// the reason when it could not be pulled, which it tries again.
pub(super) fn reported(
    ctx: &Ctx<'_>,
    i: &InstanceId,
    generation: u64,
    machine: MachineId,
    at: LogIndex,
    status: InstanceStatus,
    message: Option<&str>,
) -> Response {
    let Some(slot) = of(ctx.c, i)? else {
        return Ok(Outcome::Ignored);
    };
    let its = slot.phase == Phase::Fetch
        && !slot.fetched
        && slot.at == at
        && slot.machine == Some(machine)
        && wanted(ctx, i)?.is_some_and(|(_, current)| current == generation);
    let (fetched, message) = match status {
        InstanceStatus::Starting => (true, None),
        InstanceStatus::Failed => (false, message.map(|m| m.chars().take(1024).collect())),
        _ => return Ok(Outcome::Ignored),
    };
    if !its || (!fetched && message == slot.message) {
        return Ok(Outcome::Ignored);
    }
    ctx.c.execute(
        "UPDATE disk_slot SET fetched = ?4, message = ?5
         WHERE app = ?1 AND pod = ?2 AND ordinal = ?3",
        params![i.app, i.pod, i.ordinal, fetched, message],
    )?;
    Ok(Outcome::Done)
}

/// Whether the leader has to look at slot `i` after this report: the download `at` is over, or the
/// pod that tries the new version said something.
pub(super) fn matters(c: &Connection, i: &InstanceId, at: LogIndex) -> Result<bool> {
    Ok(c.prepare_cached(
        "SELECT EXISTS(SELECT 1 FROM disk_slot WHERE app = ?1 AND pod = ?2 AND ordinal = ?3
                       AND (phase = 'try' OR (at = ?4 AND fetched = 1)))",
    )?
    .query_row(params![i.app, i.pod, i.ordinal, db::i(at)], |r| r.get(0))?)
}

/// For so long after a phase began a request waits for the pod that comes ([`switching`]).
const SWITCHES_MS: Millis = 15_000;

/// Whether a slot of the app has no ready pod because of its update: the old one stopped for the
/// declared version, or that one failed and the one before starts again. Once a pod that came back
/// has exited or stopped being ready, the app is down for another reason. `sleeps`: a request waits
/// for a pod of this app in any case, and the first one of a deploy may start the declared version
/// long after that.
pub(super) fn switching(c: &Connection, app: &str, now: Millis, sleeps: bool) -> Result<bool> {
    for (i, slot) in rows(c, Some((app, deploy::MAIN_POD)))? {
        let recent =
            now.saturating_sub(slot.since) < SWITCHES_MS || (sleeps && slot.phase == Phase::Try);
        if recent && slot.phase == Phase::Try {
            return Ok(true);
        }
        if recent && slot.phase == Phase::Back {
            let pods = rollout::details_where(c, "WHERE instance = ?1", &[&i.to_string()])?;
            let broke = pods.iter().any(|((_, _, placed), pod)| {
                *placed > slot.at && (pod.exits > 0 || pod.waiting_since != pod.created_at)
            });
            if !broke {
                return Ok(true);
            }
        }
    }
    Ok(false)
}

/// `ReplaceSlot` in a slot with a row: whether its pod `old` stops with this entry.
pub(super) fn replace(
    ctx: &Ctx<'_>,
    old: &AllocationRecord,
    slot: &DiskSlot,
    pod: &Pod,
    current: u64,
) -> Response {
    let i = &old.instance;
    // A version that failed, or that another deploy replaced before it had passed, serves nobody
    // that the one before does not serve better.
    if old.generation != slot.due(current) {
        return alloc::stop_intent(ctx, old);
    }
    let again = old.allocated_at < slot.renew;
    let next = slot.phase == Phase::Fetch
        && slot.fetched
        && slot.machine == Some(old.machine)
        && !rollout::has_failed(ctx.c, &i.app, &i.pod, current)?;
    if !(again || next) || !others_stand(ctx, i, pod, current)? {
        return Ok(Outcome::Ignored);
    }
    let stopped = alloc::stop_intent(ctx, old)?;
    if matches!(stopped, Outcome::Done) {
        keep(ctx.c, i, &Kept::of(old), rollout::limits_of(ctx.c, old)?)?;
        if next {
            enter(ctx, i, Phase::Try, None)?;
        }
    }
    Ok(stopped)
}

/// A pod of slot `i` was placed on `machine`. When that is another one in the middle of the
/// download, the new one begins with it. The version that worked here is back with it, unless the
/// declared one is tried.
pub(super) fn placed(
    ctx: &Ctx<'_>,
    i: &InstanceId,
    slot: &DiskSlot,
    machine: MachineId,
) -> Result<()> {
    if slot.phase == Phase::Fetch {
        if let Some((pod, _)) = db::get_typed::<Pod>(ctx.c, Kind::Pod, &i.app, &i.pod)? {
            download(ctx, i, &pod, machine)?;
        }
        return Ok(());
    }
    let on_try = slot.phase == Phase::Try;
    ctx.c.execute(
        "UPDATE disk_slot SET machine = ?4, kept = CASE WHEN ?5 THEN kept END
         WHERE app = ?1 AND pod = ?2 AND ordinal = ?3",
        params![i.app, i.pod, i.ordinal, machine.to_string(), on_try],
    )?;
    if on_try && slot.kept.is_none() {
        keep_if_room(ctx, i, slot, machine)?;
    }
    Ok(())
}

/// The declared version is tried in slot `i` on `machine`, and no pod has stopped for it: the app
/// slept or was stopped. From now on there is room for the version before too, if there is any on the
/// machine and in the quotas of the app.
fn keep_if_room(ctx: &Ctx<'_>, i: &InstanceId, slot: &DiskSlot, machine: MachineId) -> Result<()> {
    let (Some(before), Some(m)) = (&slot.template, db::get_machine(ctx.c, machine)?) else {
        return Ok(());
    };
    let resources = before.pod.resources.as_ref();
    let need = super::quota::need(resources);
    if super::quota::blocked_without(ctx.c, i, &need)?.is_some() {
        return Ok(());
    }
    let q = alloc::resources_quantity(resources)?;
    let room = Kept {
        machine,
        cpu_milli: q.cpu_milli,
        memory_bytes: q.memory_bytes,
    };
    let more = room.left(Counting::read(ctx.c)?, &db::allocs_of_instance(ctx.c, i)?);
    let volumes = super::machines::Volumes::Running;
    let (cpu, memory, _) = super::machines::machine_resources(ctx.c, &m, volumes)?.available();
    if i128::from(more.cpu_milli) <= cpu && i128::from(more.memory_bytes) <= memory {
        let most = rollout::limits_on(resources, &m.info.capacity);
        keep(ctx.c, i, &room, Some(most))?;
        // What this entry places next reads the room again.
        ctx.allocations.borrow_mut().clear();
    }
    Ok(())
}

/// The last pod of slot `i` is gone: the new one has its time to find a machine from now on.
pub(super) fn emptied(ctx: &Ctx<'_>, i: &InstanceId) -> Result<()> {
    ctx.c.execute(
        "UPDATE disk_slot SET since = ?4
         WHERE app = ?1 AND pod = ?2 AND ordinal = ?3 AND phase = 'try'
           AND NOT EXISTS (SELECT 1 FROM allocation WHERE instance = ?5)",
        params![i.app, i.pod, i.ordinal, ctx.at, i.to_string()],
    )?;
    Ok(())
}

/// `machine` is in contact again: a download or a start there has its time from now on.
pub(super) fn contact(ctx: &Ctx<'_>, machine: MachineId) -> Result<()> {
    ctx.c.execute(
        "UPDATE disk_slot SET since = ?2 WHERE machine = ?1 AND phase IN ('fetch', 'try')",
        params![machine.to_string(), ctx.at],
    )?;
    Ok(())
}

/// The app has pods again: a slot that waited for that has its time from now on.
pub(super) fn started(ctx: &Ctx<'_>, app: &str) -> Result<()> {
    ctx.c.execute(
        "UPDATE disk_slot SET since = ?2 WHERE app = ?1 AND phase IN ('fetch', 'try')",
        params![app, ctx.at],
    )?;
    Ok(())
}

pub(super) fn step(ctx: &Ctx<'_>, i: &InstanceId, generation: u64, step: DiskStep) -> Response {
    match step {
        DiskStep::Fetch => fetch(ctx, i, generation),
        DiskStep::Passed => passed(ctx, i, generation),
    }
}

/// `DiskSlot` with [`DiskStep::Passed`]: the declared version works in the slot. From now on it is
/// the one that the slot runs, and nothing that happens to it is the update's any more.
fn passed(ctx: &Ctx<'_>, i: &InstanceId, generation: u64) -> Response {
    let (Some(slot), Some((_, current))) = (of(ctx.c, i)?, wanted(ctx, i)?) else {
        return Ok(Outcome::Ignored);
    };
    if slot.phase != Phase::Try
        || generation != current
        || rollout::has_failed(ctx.c, &i.app, &i.pod, current)?
    {
        return Ok(Outcome::Ignored);
    }
    let pods = db::allocs_of_instance(ctx.c, i)?;
    let mut holds = false;
    for a in active(&pods).filter(|a| a.generation == current) {
        let detail = rollout::detail_at(ctx.c, i, a.generation, a.allocated_at)?;
        holds |=
            a.status == CommittedStatus::Ready && rollout::PodDetail::held(detail.as_ref(), ctx.at);
    }
    if !holds {
        return Ok(Outcome::Ignored);
    }
    ctx.c.execute(
        "DELETE FROM disk_slot WHERE app = ?1 AND pod = ?2 AND ordinal = ?3",
        params![i.app, i.pod, i.ordinal],
    )?;
    db::gc_generation_rows(ctx.c, &i.app, &i.pod)?;
    Ok(Outcome::Done)
}

// ───────────────────────────── what it answers ─────────────────────────────

/// The declared version in the slots of a pod that try it. The ingress machines judge its answers by
/// those of the app in the minute before ([`crate::ingress::trial`]).
pub struct OnTry {
    pub app: String,
    pub pod: String,
    pub generation: u64,
    slots: BTreeSet<u32>,
    pub trial: OnTrial,
}

impl OnTry {
    pub(crate) fn has(&self, a: &AllocationRecord) -> bool {
        a.generation == self.generation
            && a.state == AllocationState::Active
            && a.instance.app == self.app
            && a.instance.pod == self.pod
            && self.slots.contains(&a.instance.ordinal)
    }

    /// With its pods among those that are `ready`.
    pub(crate) fn with<'a>(mut self, ready: impl Iterator<Item = &'a AllocationRecord>) -> OnTry {
        let mut wave = TrialWave::default();
        ready.filter(|a| self.has(a)).for_each(|a| wave.include(a));
        self.trial.wave = wave;
        self
    }
}

/// `tries`: the slots that try the declared version, and since which entry. `declared`: the
/// generation and the number of pods of one that gets requests.
fn on_try(
    tries: impl Iterator<Item = (InstanceId, LogIndex)>,
    declared: impl Fn(&str, &str) -> Result<Option<(u64, u32)>>,
) -> Result<Vec<OnTry>> {
    let mut pods: BTreeMap<(String, String), Vec<(u32, LogIndex)>> = BTreeMap::new();
    for (i, at) in tries {
        let slots = pods.entry((i.app, i.pod)).or_default();
        slots.push((i.ordinal, at));
    }
    let mut out = Vec::new();
    for ((app, pod), mut slots) in pods {
        let Some((generation, replicas)) = declared(&app, &pod)? else {
            continue;
        };
        slots.retain(|(n, _)| *n < replicas);
        let Some(began) = slots.iter().map(|(_, at)| *at).max() else {
            continue;
        };
        let trial = OnTrial {
            id: format!("{app}/{pod}/{generation}.{began}"),
            wave: TrialWave::default(),
            of: replicas,
            failed: false,
            steps: None,
            in_place: true,
        };
        out.push(OnTry {
            app,
            pod,
            generation,
            slots: slots.into_iter().map(|(n, _)| n).collect(),
            trial,
        });
    }
    Ok(out)
}

pub(super) fn all_on_try(c: &Connection) -> Result<Vec<OnTry>> {
    let mut st =
        c.prepare_cached("SELECT app, pod, ordinal, at FROM disk_slot WHERE phase = 'try'")?;
    let tries = st.query_map([], |r| {
        let (app, pod): (String, String) = (r.get(0)?, r.get(1)?);
        Ok((InstanceId::new(&app, &pod, r.get(2)?), db::u(r.get(3)?)))
    })?;
    let tries = tries.collect::<rusqlite::Result<Vec<_>>>()?;
    on_try(tries.into_iter(), |app, pod| {
        if !trial::routed(c, app, pod)? {
            return Ok(None);
        }
        let declared = db::get_typed::<Pod>(c, Kind::Pod, app, pod)?;
        Ok(declared.map(|(p, generation)| (generation, p.replicas)))
    })
}

impl super::ClusterSnapshot {
    pub(crate) fn on_try(&self) -> Result<Vec<OnTry>> {
        let tries = (self.disk_slots.iter()).filter(|(_, s)| s.phase == Phase::Try);
        let tries: Vec<_> = tries.map(|(i, s)| (i.clone(), s.at)).collect();
        if tries.is_empty() {
            return Ok(Vec::new());
        }
        let routed = trial::with_route(self);
        on_try(tries.into_iter(), |app, pod| {
            let declared = (self.pods.iter()).find(|(a, p, _)| a == app && p.name == pod);
            let declared = declared.filter(|_| routed.contains(&(app, pod)));
            Ok(declared.map(|(_, p, generation)| (*generation, p.replicas)))
        })
    }
}

// ───────────────────────────── going back ─────────────────────────────

/// Whether what broke `generation` is over by now: it was said of a pod that is ready again. The
/// answers that visitors got are another matter.
pub(super) fn recovered(
    c: &Connection,
    app: &str,
    pod: &str,
    generation: u64,
    message: Option<&str>,
) -> Result<bool> {
    if message.is_some_and(|m| m.starts_with(trial::FAILED)) {
        return Ok(false);
    }
    let mut tried = false;
    for (i, _) in rows(c, Some((app, pod)))?
        .iter()
        .filter(|(_, s)| s.phase == Phase::Try)
    {
        tried = true;
        let pods = db::allocs_of_instance(c, i)?;
        if !active(&pods).any(|a| a.generation == generation && a.status == CommittedStatus::Ready)
        {
            return Ok(false);
        }
    }
    Ok(tried)
}

/// `generation` failed. When it is the declared one, every slot in which it has not passed is for
/// what ran there before. Whether there is one.
pub(super) fn failed(ctx: &Ctx<'_>, app: &str, pod: &str, generation: u64) -> Result<bool> {
    let declared = db::get_resource(ctx.c, Kind::Pod, app, pod)?;
    if declared.is_none_or(|row| row.generation != generation) {
        return Ok(false);
    }
    let mut any = false;
    for (i, slot) in rows(ctx.c, Some((app, pod)))? {
        any = true;
        if slot.open() {
            enter(ctx, &i, Phase::Back, None)?;
        }
    }
    Ok(any)
}

/// The app has no pods from this entry on. What runs in its slots starts again after that, and an
/// update that was on its way has failed.
pub(super) fn halted(ctx: &Ctx<'_>, app: &str, pod: &str, halt: Halt) -> Result<()> {
    if updating(ctx.c, app, pod)?
        && let Some(declared) = db::get_resource(ctx.c, Kind::Pod, app, pod)?
    {
        let generation = declared.generation;
        steps::cut_short(ctx.c, app, pod, generation, &halt.reason(), ctx.at)?;
        failed(ctx, app, pod, generation)?;
    }
    ctx.c.execute(
        "UPDATE disk_slot SET kept = NULL WHERE app = ?1 AND pod = ?2",
        params![app, pod],
    )?;
    Ok(())
}

/// `:restart` of an app whose declared version failed: every pod starts again with the version that
/// it has. `false`: nothing failed, so the restart is a new generation like any other.
pub(super) fn restart(ctx: &Ctx<'_>, app: &str, row: &super::ResourceRow) -> Result<bool> {
    let (pod, declared) = (row.name.as_str(), row.generation);
    let rows = rows(ctx.c, Some((app, pod)))?;
    if rows.is_empty() || !rollout::has_failed(ctx.c, app, pod, declared)? {
        return Ok(false);
    }
    let replicas = db::typed::<Pod>(row)?.replicas;
    for ordinal in 0..replicas {
        let i = InstanceId::new(app, pod, ordinal);
        let runs = (rows.iter().find(|(of, _)| *of == i)).map_or(declared, |(_, s)| s.runs);
        put(ctx, &i, runs, Phase::Back, None, ctx.idx)?;
    }
    Ok(true)
}

/// A backup was restored, and no pod is left: every slot starts with what worked in it last, and an
/// update that was on its way has failed for `reason`.
pub(super) fn restored(c: &Connection, reason: &str, now: Millis) -> Result<()> {
    let open: BTreeSet<(String, String)> = (rows(c, None)?.into_iter())
        .filter(|(_, slot)| slot.open())
        .map(|(i, _)| (i.app, i.pod))
        .collect();
    for (app, pod) in open {
        if let Some(wanted) = db::get_resource(c, Kind::Pod, &app, &pod)? {
            steps::cut_short(c, &app, &pod, wanted.generation, reason, now)?;
        }
    }
    c.execute(
        // The log begins anew, so no pod is older than a `:restart` that the backup knows of.
        "UPDATE disk_slot SET phase = 'back', machine = NULL, fetched = 0, message = NULL,
                renew = 0, kept = NULL",
        [],
    )?;
    Ok(())
}

// ───────────────────────────── the machines ─────────────────────────────

/// View `extra` key: a [`ViewDiskSlots`].
const VIEW_KEY: &str = "disk_slots";

/// What a machine needs to know of the slots whose disk it has.
#[derive(Clone, Debug, Default, PartialEq, serde::Serialize, serde::Deserialize)]
pub(crate) struct ViewDiskSlots {
    /// What it downloads now.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub fetch: Vec<ViewFetch>,
    /// The images that are in use although no pod may run them now.
    #[serde(default, skip_serializing_if = "BTreeSet::is_empty")]
    pub images: BTreeSet<ImageRef>,
    /// The slots that go back to the version before at the third exit.
    #[serde(default, skip_serializing_if = "BTreeSet::is_empty")]
    pub tries: BTreeSet<InstanceId>,
}

/// An image to download ahead of its pod. It is reported like a pod that was placed `at`.
#[derive(Clone, Debug, PartialEq, serde::Serialize, serde::Deserialize)]
pub(crate) struct ViewFetch {
    pub instance: InstanceId,
    pub generation: u64,
    pub at: LogIndex,
    pub image: ImageRef,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub auth: Option<ImageAuth>,
}

/// The section of a view; empty when it has none.
pub(crate) fn of_view(view: &View) -> ViewDiskSlots {
    view.extra
        .get(VIEW_KEY)
        .and_then(|v| serde_json::from_value(v.clone()).ok())
        .unwrap_or_default()
}

pub(crate) fn view_section(
    state: &super::StateReader,
    machine: MachineId,
    extra: &mut BTreeMap<String, serde_json::Value>,
) -> Result<()> {
    let section = state.read(|c| section(c, machine))?;
    if section != ViewDiskSlots::default() {
        extra.insert(VIEW_KEY.into(), serde_json::to_value(section)?);
    }
    Ok(())
}

/// Going back must not wait for a download, so the image of what a slot runs is in use for as long
/// as it has a row, also where its room is kept.
fn section(c: &Connection, machine: MachineId) -> Result<ViewDiskSlots> {
    let mut out = ViewDiskSlots::default();
    for (i, slot) in rows(c, None)? {
        let here = slot.machine == Some(machine);
        if !here && slot.kept.is_none_or(|k| k.machine != machine) {
            continue;
        }
        let before = slot.template.as_ref();
        out.images
            .extend(before.map(|t| ImageRef(t.pod.image.clone())));
        if !here || !matches!(slot.phase, Phase::Fetch | Phase::Try) {
            continue;
        }
        let Some((pod, generation)) = db::get_typed::<Pod>(c, Kind::Pod, &i.app, &i.pod)? else {
            continue;
        };
        let image = ImageRef(pod.image.clone());
        out.images.insert(image.clone());
        if slot.phase == Phase::Try {
            out.tries.insert(i);
        } else if !slot.fetched {
            let pull = super::secrets::ImagePull::of(&pod.image, pod.image_credentials.as_ref());
            out.fetch.push(ViewFetch {
                instance: i,
                generation,
                at: slot.at,
                image,
                auth: pull.map(|p| p.auth()),
            });
        }
    }
    Ok(out)
}

/// How `worker` pulls the image of the download that `assignment` names, if it has that one.
pub(super) fn pull_of(
    c: &Connection,
    worker: MachineId,
    assignment: &super::secrets::Assignment,
) -> Result<Option<Option<super::secrets::ImagePull>>> {
    let i = &assignment.instance;
    let slot = of(c, i)?.filter(|s| {
        s.phase == Phase::Fetch && s.at == assignment.allocated_at && s.machine == Some(worker)
    });
    let pod = db::get_typed::<Pod>(c, Kind::Pod, &i.app, &i.pod)?
        .filter(|(_, current)| slot.is_some() && *current == assignment.generation);
    Ok(pod.map(|(p, _)| super::secrets::ImagePull::of(&p.image, p.image_credentials.as_ref())))
}

// ───────────────────────────── status ─────────────────────────────

/// Which version the pods of an app have whose newest one, `current`, has not passed in every slot,
/// for `AppStatus.message`. `ready`: the pods that serve. `None`: it has passed.
pub(super) fn sentence(
    c: &Connection,
    app: &str,
    pod: &str,
    current: u64,
    replicas: u32,
    ready: &[&AllocationRecord],
) -> Result<Option<String>> {
    let mut rows = rows(c, Some((app, pod)))?;
    rows.retain(|(i, _)| i.ordinal < replicas);
    if rows.is_empty() {
        return Ok(None);
    }
    let new = ready.iter().filter(|a| a.generation == current).count();
    let old = ready.len() - new;
    let runs = |n: usize| if n == 1 { "runs" } else { "run" };
    let counts = match (new, old) {
        (0, 0) => format!("0 of {replicas} pods are ready"),
        (new, 0) => format!("{new} of {replicas} pods {} the new version", runs(new)),
        (0, old) => format!("{old} of {replicas} pods {} the version before", runs(old)),
        (new, old) => format!(
            "{new} of {replicas} pods {} the new version, {old} the version before",
            runs(new)
        ),
    };
    let Some((declared, _)) = db::get_typed::<Pod>(c, Kind::Pod, app, pod)? else {
        return Ok(Some(counts));
    };
    // What `next` waits for before the pod of slot `i` stops.
    let waits = |what: &str, i: &InstanceId, next: &Pod| -> Result<String> {
        let need = super::quota::need(next.resources.as_ref());
        if let Some(why) = super::quota::blocked_without(c, i, &need)? {
            return Ok(format!(
                "{counts}; {what} when the quota has room: without the pod that stops, {why}"
            ));
        }
        let request = alloc::resources_quantity(next.resources.as_ref())?;
        let mut request = Counting::read(c)?.of(request);
        let (disk, _) = super::machines::pod_volume_disk(c, app, next)?;
        request.disk_bytes = request.disk_bytes.saturating_add(disk);
        let needs = crate::scheduler::needs(&request, &[]);
        Ok(format!("{counts}; {what} when there is room: {needs}"))
    };
    let runs_on = |(i, s): &&(InstanceId, DiskSlot)| {
        let its = |a: &&&AllocationRecord| a.instance == *i && a.allocated_at < s.renew;
        ready.iter().any(|a| its(&a))
    };
    if let Some((i, slot)) = rows.iter().find(runs_on) {
        if let Some((id, _)) = not_back(c, app, pod, slot.renew)?.first() {
            return Ok(Some(format!(
                "{counts}; the restart goes on when pod {id} is ready"
            )));
        }
        let again = slot.template.as_ref().map_or(&declared, |t| &t.pod);
        return waits("the restart goes on", i, again).map(Some);
    }
    let Some((i, fetch)) = rows.iter().find(|(_, s)| s.phase == Phase::Fetch) else {
        return Ok(Some(counts));
    };
    if fetch.fetched {
        return waits("the new one starts", i, &declared).map(Some);
    }
    let machine = fetch.machine.map_or(String::new(), |m| m.to_string());
    let last = match &fetch.message {
        Some(message) => format!(", which failed so far: {message}"),
        None => String::new(),
    };
    Ok(Some(format!(
        "{counts}; machine {machine} downloads the new one before its old pod stops{last}"
    )))
}

/// The pods, by id, that a `:restart` at entry `at` started and that are not ready.
fn not_back(
    c: &Connection,
    app: &str,
    pod: &str,
    at: LogIndex,
) -> Result<Vec<(String, Option<rollout::PodDetail>)>> {
    let mut out = Vec::new();
    for a in db::allocs_with_prefix(c, &format!("{app}/{pod}/"))? {
        let newer = a.state == AllocationState::Active && a.allocated_at >= at;
        if newer && a.status != CommittedStatus::Ready {
            let detail = rollout::detail_at(c, &a.instance, a.generation, a.allocated_at)?;
            out.push((rollout::pod_id(&a.instance, a.allocated_at), detail));
        }
    }
    Ok(out)
}

/// Why the `:restart` at entry `at` goes no further: a pod that it started exits again and again,
/// or has not been ready for too long. The others run on as they are.
pub(super) fn restart_failed(
    c: &Connection,
    app: &str,
    pod: &str,
    at: LogIndex,
    now: Millis,
) -> Result<Option<String>> {
    let broken = |d: &rollout::PodDetail| {
        d.exits >= rollout::CRASH_LOOP_EXITS
            || now.saturating_sub(d.waiting_since) >= rollout::PROGRESS_DEADLINE_MS
    };
    let pods = not_back(c, app, pod, at)?;
    let found = pods.into_iter().find_map(|(id, d)| {
        let why = d.filter(broken)?.message;
        Some(format!(
            "pod {id}: {}",
            why.as_deref().unwrap_or("not ready")
        ))
    });
    Ok(found)
}

/// Whether the declared version of an app failed and what ran before has some of its slots.
pub(super) fn went_back(c: &Connection, app: &str, pod: &str) -> Result<bool> {
    Ok(rows(c, Some((app, pod)))?.iter().any(|(_, s)| !s.open()))
}

/// The secret `name` has a value of an older version than `version` in what a slot of one of these
/// apps goes on with.
pub(super) fn old_value_in(c: &Connection, name: &str, version: u64) -> Result<BTreeSet<String>> {
    let mut out = BTreeSet::new();
    for (i, slot) in rows(c, None)? {
        let Some(before) = slot.template.filter(|t| t.reads(name)) else {
            continue;
        };
        let pinned: Option<i64> = c
            .prepare_cached(
                "SELECT version FROM pinned_secret
                 WHERE app = ?1 AND pod = ?2 AND generation = ?3 AND secret = ?4",
            )?
            .query_row(params![i.app, i.pod, db::i(before.generation), name], |r| {
                r.get(0)
            })
            .optional()?;
        if pinned.is_some_and(|v| db::u(v) < version) {
            out.insert(i.app);
        }
    }
    Ok(out)
}

/// Whether pod `a` may write to a persistent volume that `pod`, another one of its slot, mounts.
/// Every controller has to decide the same about a placement, so before 1.3.1 nobody asks.
pub(super) fn writes_with(c: &Connection, a: &AllocationRecord, pod: &Pod) -> Result<bool> {
    if pod.mounts.is_empty() || !known(c)? {
        return Ok(false);
    }
    for mount in &pod.mounts {
        let one = Pod {
            mounts: vec![mount.clone()],
            ..Pod::default()
        };
        if alloc::is_stateful(c, &a.instance.app, &one)?
            && steps::mounts(c, &a.instance, a.generation, &mount.volume)?.unwrap_or(true)
        {
            return Ok(true);
        }
    }
    Ok(false)
}
