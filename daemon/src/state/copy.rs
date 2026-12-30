//! The cluster in memory: one copy of what the leader's tasks decide on, brought up to date
//! with the rows each committed batch changed, so a pass costs what changed, not what exists.
//!
//! No writer has to remember it. SQLite reports every row the writing connection inserts,
//! updates or deletes ([`Memory::watch`]), before the transaction commits. The next reader
//! reads those rows again, by the keys they had and the keys they have now, and shares the
//! result. A node nobody asks for a snapshot (a follower) keeps no copy.
//!
//! `state.db` stays the truth. A reader takes the changes of finished commits, opens a read
//! transaction, and also reads again the rows of a commit that is still under way, which it
//! leaves noted for the next reader. So the copy is exactly the state its transaction saw.
//! Debug builds and the `integration-faults` feature compare it with a full read every time
//! the applied index moved ([`Copy::check`]).

use super::disk_slots::DiskSlot;
use super::rollout::RolloutInputs;
use super::rows::Rows;
use super::{ClusterSnapshot, StateReader, db, quota, read, rollout, volumes};
use crate::types::*;
use crate::{Error, Result};
use rusqlite::hooks::Action;
use rusqlite::{Connection, OptionalExtension};
use std::cmp::Ordering;
use std::collections::{BTreeSet, HashMap, HashSet};
use std::sync::{Arc, Mutex, MutexGuard, PoisonError};
use std::time::{Duration, Instant};

/// Whether this build compares the copy with a full read of the database.
const CHECKED: bool = cfg!(any(debug_assertions, feature = "integration-faults"));

/// More noted rows than this and the copy is dropped: reading everything again costs no more,
/// and a node that stopped leading gives the memory back.
const MAX_NOTED: usize = 32_768;

/// Separates the parts of a row's key in [`SOURCES`]. No name holds a control character.
const SEP: char = '\u{1}';

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
enum Table {
    Resource,
    Allocation,
    Limits,
    Detail,
    AppDecl,
    Decl,
    Machine,
    VolumeHome,
    Volume,
    ScaleClock,
    CronState,
    Occurrence,
    Run,
    RunState,
    RunPlacement,
    Identity,
    Handler,
    Quota,
    RolloutState,
    ImagePlatform,
    Trial,
    ZoneProbe,
    Updating,
    IngressProblem,
    Step,
    Template,
    Sandbox,
    Snapshot,
    SandboxHolding,
    DiskSlot,
    Least,
}

struct Source {
    table: Table,
    name: &'static str,
    /// The key of a row, in SQL. `None`: the table is small and read whole when it changes.
    key: Option<&'static str>,
    /// The rows the copy depends on when it is built. Their keys are remembered, so a row that
    /// changes or goes away also touches what it was. `None`: no key is remembered, because
    /// the rows are written with `INSERT OR REPLACE`, which removes a row without a report.
    rows: Option<&'static str>,
}

const fn source(table: Table, name: &'static str, key: &'static str) -> Source {
    Source {
        table,
        name,
        key: Some(key),
        rows: Some(""),
    }
}

const fn replaced(table: Table, name: &'static str, key: &'static str) -> Source {
    Source {
        rows: None,
        ..source(table, name, key)
    }
}

const fn whole(table: Table, name: &'static str) -> Source {
    Source {
        table,
        name,
        key: None,
        rows: None,
    }
}

const ACTIVE_RUN: &str = "WHERE id IN (SELECT id FROM run WHERE done = 0)";

/// Every table the copy is made of, in the order of [`Table`].
const SOURCES: [Source; 31] = [
    source(
        Table::Resource,
        "resource",
        "kind || char(1) || app || char(1) || name",
    ),
    source(Table::Allocation, "allocation", "instance"),
    replaced(Table::Limits, "allocation_limits", "instance"),
    replaced(Table::Detail, "pod_detail", "instance"),
    source(Table::AppDecl, "app_decl", "app"),
    source(Table::Decl, "decl", quota::DECL_KEY),
    source(Table::Machine, "machine", "id"),
    source(Table::VolumeHome, "volume_home", "instance"),
    replaced(Table::Volume, "provisioned_volume", "app"),
    source(
        Table::ScaleClock,
        "pod_scale_clock",
        "app || char(1) || pod",
    ),
    source(Table::CronState, "cron_state", "cron"),
    Source {
        rows: Some(
            "WHERE (cron, scheduled_at) IN
               (SELECT cron, MAX(scheduled_at) FROM cron_occurrence GROUP BY cron)",
        ),
        ..source(Table::Occurrence, "cron_occurrence", "cron")
    },
    Source {
        rows: Some("WHERE done = 0"),
        ..source(Table::Run, "run", "id")
    },
    Source {
        rows: Some(ACTIVE_RUN),
        ..source(Table::RunState, "job_run", "id")
    },
    Source {
        rows: Some(ACTIVE_RUN),
        ..source(Table::RunPlacement, "job_attempt", "id")
    },
    whole(Table::Identity, "machine_identity"),
    whole(Table::Handler, "handler"),
    whole(Table::Quota, "quota"),
    whole(Table::RolloutState, "rollout_state"),
    whole(Table::ImagePlatform, "image_platform"),
    source(Table::Trial, "rollout_trial", "app || char(1) || pod"),
    whole(Table::ZoneProbe, "zone_probe"),
    whole(Table::Updating, "update_machine"),
    whole(Table::IngressProblem, "ingress_problem"),
    source(Table::Step, "rollout_step", "app || char(1) || pod"),
    source(
        Table::Template,
        "generation_template",
        "app || char(1) || pod",
    ),
    source(Table::Sandbox, "sandbox", "id"),
    source(Table::Snapshot, "sandbox_snapshot", "id"),
    source(Table::SandboxHolding, "sandbox_holding", "machine"),
    source(Table::DiskSlot, "disk_slot", "app || char(1) || pod"),
    whole(Table::Least, "pod_least"),
];

const _: () = {
    let mut n = 0;
    while n < SOURCES.len() {
        assert!(SOURCES[n].table as usize == n);
        n += 1;
    }
};

// ───────────────────────────── what changed ─────────────────────────────

/// Changed rows, by table and rowid.
struct Noted {
    /// Too many to name, or no copy exists: everything is read again.
    all: bool,
    rows: HashSet<(Table, i64)>,
}

impl Noted {
    fn everything() -> Noted {
        Noted {
            all: true,
            rows: HashSet::new(),
        }
    }

    fn nothing() -> Noted {
        Noted {
            all: false,
            rows: HashSet::new(),
        }
    }

    fn is_empty(&self) -> bool {
        !self.all && self.rows.is_empty()
    }

    fn add(&mut self, rows: impl IntoIterator<Item = (Table, i64)>) {
        if self.all {
            return;
        }
        self.rows.extend(rows);
        if self.rows.len() > MAX_NOTED {
            *self = Noted::everything();
        }
    }

    fn merge(&mut self, other: &Noted) {
        if other.all {
            *self = Noted::everything();
        } else {
            self.add(other.rows.iter().copied());
        }
    }
}

struct Log {
    /// Changes of commits that finished: every read transaction opened from now on sees them.
    finished: Noted,
    /// Changes since. Their transaction may commit at any moment, or never.
    under_way: Noted,
}

/// The copy and what changed since it was last brought up to date: one per open `state.db`.
pub(super) struct Memory {
    log: Mutex<Log>,
    kept: Mutex<Kept>,
}

struct Kept {
    copy: Option<Copy>,
    /// Goes up every time the content of the copy changes.
    content: u64,
}

fn held<T>(m: &Mutex<T>) -> MutexGuard<'_, T> {
    m.lock().unwrap_or_else(PoisonError::into_inner)
}

impl Memory {
    /// Notes every change `conn` makes from now on. `conn` is the only connection that commits.
    ///
    /// SQLite reports foreign-key cascades too. It does not report a `DELETE` without `WHERE`,
    /// which happens to a table of [`SOURCES`] only when a snapshot is installed
    /// ([`Memory::replaced`]), nor the row an `INSERT OR REPLACE` removes ([`Source::rows`]).
    pub(super) fn watch(conn: &mut Connection) -> Result<Arc<Memory>> {
        let memory = Arc::new(Memory {
            log: Mutex::new(Log {
                finished: Noted::everything(),
                under_way: Noted::nothing(),
            }),
            kept: Mutex::new(Kept {
                copy: None,
                content: 0,
            }),
        });
        let noted = memory.clone();
        conn.update_hook(Some(
            move |_action: Action, _db: &str, table: &str, row: i64| {
                if let Some(s) = SOURCES.iter().find(|s| s.name == table) {
                    held(&noted.log).under_way.add([(s.table, row)]);
                }
            },
        ))?;
        Ok(memory)
    }

    /// The transaction about to commit replaces the whole database.
    pub(super) fn replaced(&self) {
        let mut log = held(&self.log);
        log.under_way = Noted::everything();
    }

    /// No transaction is open on the writing connection: what it changed is committed.
    pub(super) fn settle(&self) {
        let mut log = held(&self.log);
        let done = std::mem::replace(&mut log.under_way, Noted::nothing());
        log.finished.merge(&done);
        let unread = log.finished.all;
        drop(log);
        // Nobody asks for the copy any more (or all of it is stale). A reader that holds it now
        // is replacing it.
        if unread && let Ok(mut kept) = self.kept.try_lock() {
            kept.copy = None;
        }
    }

    fn unchanged(&self) -> bool {
        let log = held(&self.log);
        log.finished.is_empty() && log.under_way.is_empty()
    }

    /// Poisoned when [`Copy::check`] failed: no reader decides on a wrong copy after that.
    fn kept(&self) -> Result<MutexGuard<'_, Kept>> {
        self.kept
            .lock()
            .map_err(|_| Error::internal("the copy of the cluster in memory is unusable"))
    }
}

impl StateReader {
    /// `f` over the copy as of the latest applied entry. Reads the database only when a row the
    /// copy depends on changed.
    pub(super) fn copied<T>(&self, f: impl FnOnce(&Copy) -> T) -> Result<T> {
        {
            let mut kept = self.memory.kept()?;
            // Read before the notes: a commit is noted before its index is published.
            let applied = self.applied();
            if let Some(copy) = &mut kept.copy
                && self.memory.unchanged()
                && !(CHECKED && copy.snap.applied < applied)
            {
                copy.snap.applied = copy.snap.applied.max(applied);
                return Ok(f(copy));
            }
        }
        self.copied_with(|copy, _| Ok(f(copy)))
    }

    /// `f` over the copy and a read transaction that see the same state.
    pub(super) fn copied_with<T>(
        &self,
        f: impl FnOnce(&Copy, &Connection) -> Result<T>,
    ) -> Result<T> {
        let mut kept = self.memory.kept()?;
        // Until this read succeeds the copy is gone and so are the notes: after an error the
        // next reader reads everything.
        let old = kept.copy.take();
        let mut noted = std::mem::replace(&mut held(&self.memory.log).finished, Noted::nothing());
        if old.is_none() {
            noted = Noted::everything();
        }
        let content = &mut kept.content;
        let (now, out) = self.read(|c| {
            // The first read fixes the state this transaction sees. Only then copy the notes of
            // commits it may or may not see.
            let applied = super::read_applied(c)?;
            {
                let log = held(&self.memory.log);
                noted.merge(&log.finished);
                noted.merge(&log.under_way);
            }
            let few = |copy: &Copy| !noted.all && noted.rows.len() <= 1_000 + copy.keys.len() / 4;
            let (mut now, changed) = match old.filter(few) {
                Some(mut copy) => {
                    let changed = copy.refresh(c, &noted.rows)?;
                    (copy, changed)
                }
                None => (Copy::build(c)?, true),
            };
            *content += u64::from(changed);
            now.snap.applied = applied;
            now.snap.content = *content;
            #[cfg(any(debug_assertions, feature = "integration-faults"))]
            now.check(c)?;
            let out = f(&now, c);
            Ok((now, out))
        })?;
        kept.copy = Some(now);
        out
    }
}

/// What a leader's pass that found nothing to do had looked at: a pass over the same again is
/// left out. It still runs every [`Quiet::LASTS`], for what a pass reads beside the snapshot.
#[derive(Clone, Debug, Default)]
pub(crate) struct Quiet(Option<(u64, [BTreeSet<MachineId>; 2], Instant)>);

impl Quiet {
    const LASTS: Duration = Duration::from_secs(10);

    pub fn note(&mut self, snap: &ClusterSnapshot) {
        let alive = [snap.not_alive.clone(), snap.suspected.clone()];
        self.0 = Some((snap.content, alive, Instant::now()));
    }

    pub fn covers(&self, snap: &ClusterSnapshot) -> bool {
        self.0.as_ref().is_some_and(|(content, alive, at)| {
            *content == snap.content
                && alive[0] == snap.not_alive
                && alive[1] == snap.suspected
                && at.elapsed() < Quiet::LASTS
        })
    }
}

// ───────────────────────────── the copy ─────────────────────────────

/// (app, pod, time) of the last committed scale.
pub(crate) type ScaleClock = Rows<(String, String, Millis)>;

pub(super) struct Copy {
    pub snap: ClusterSnapshot,
    pub rollout: RolloutInputs,
    pub scale_clock: ScaleClock,
    /// Active runs under a stop intent.
    pub stopping: Vec<JobRunId>,
    quota: quota::Kept,
    /// [`Source::rows`].
    keys: HashMap<(Table, i64), Box<str>>,
}

/// The keys to read again, by table.
#[derive(Default)]
struct Touched {
    keys: [BTreeSet<Box<str>>; SOURCES.len()],
    any: [bool; SOURCES.len()],
    /// A row whose key nobody remembers went away.
    gone: [bool; SOURCES.len()],
}

impl Touched {
    fn any(&self, table: Table) -> bool {
        self.any[table as usize]
    }

    fn keys(&self, table: Table) -> impl Iterator<Item = &str> {
        self.keys[table as usize].iter().map(|k| &**k)
    }
}

fn app_of(instance: &str) -> &str {
    instance.split_once('/').map_or(instance, |(app, _)| app)
}

fn bad_key(key: &str) -> Error {
    Error::internal(format!("bad key {key:?} in state.db"))
}

impl Copy {
    fn build(c: &Connection) -> Result<Copy> {
        let mut keys = HashMap::new();
        for s in &SOURCES {
            let (Some(key), Some(which)) = (s.key, s.rows) else {
                continue;
            };
            let mut st = c.prepare(&format!("SELECT rowid, {key} FROM {} {which}", s.name))?;
            let mut rows = st.query([])?;
            while let Some(r) = rows.next()? {
                keys.insert((s.table, r.get(0)?), r.get(1)?);
            }
        }
        let quota = quota::Kept::read(c)?;
        Ok(Copy {
            snap: read::snapshot_from(c, quota.book.clone())?,
            rollout: rollout::inputs(c)?,
            scale_clock: read::scale_clock(c, None)?.into(),
            stopping: read::job_stop_ids(c)?,
            quota,
            keys,
        })
    }

    /// Reads again everything the changed `rows` have a part in. Whether anything differs.
    fn refresh(&mut self, c: &Connection, rows: &HashSet<(Table, i64)>) -> Result<bool> {
        let touched = self.touched(c, rows)?;
        let t = &touched;
        if t.any(Table::Least) {
            // Once in the life of a cluster: every machine has another amount of room.
            *self = Copy::build(c)?;
            return Ok(true);
        }
        let snap = &mut self.snap;
        let mut changed = false;
        // The apps whose stored volumes to size again; every app's when a volume of no app
        // changed.
        let mut disks: BTreeSet<&str> = BTreeSet::new();
        let mut all_disks = false;
        let mut crons: BTreeSet<(&str, &str)> = BTreeSet::new();
        // The machines whose room to measure again; every one when what all of them hold back
        // changed.
        let mut rooms: BTreeSet<MachineId> = BTreeSet::new();
        let mut all_rooms = false;
        for id in t.keys(Table::Sandbox) {
            if let Some(machine) = super::sandboxes::by_id(c, id)?.and_then(|s| s.machine) {
                rooms.insert(machine);
            }
            changed |= snap
                .sandboxes
                .put(|s| s.id.as_str().cmp(id), super::sandboxes::by_id(c, id)?);
        }
        for id in t.keys(Table::Snapshot) {
            changed |= snap.sandbox_snapshots.put(
                |s| s.id.as_str().cmp(id),
                super::sandboxes::snapshot_by_id(c, id)?,
            );
        }
        all_rooms |= t.any(Table::Snapshot);
        for machine in t.keys(Table::SandboxHolding) {
            rooms.insert(machine.parse()?);
        }

        for key in t.keys(Table::Resource) {
            let mut parts = key.splitn(3, SEP);
            let (Some(kind), Some(app), Some(name)) = (parts.next(), parts.next(), parts.next())
            else {
                return Err(bad_key(key));
            };
            let one = Some((app, name));
            changed |= match db::kind_from_str(kind)? {
                Kind::App => snap
                    .apps
                    .put(|a| a.name.as_str().cmp(name), read::apps(c, one)?),
                Kind::Pod => {
                    disks.insert(app);
                    snap.pods.put(
                        |(a, p, _)| (a.as_str(), p.name.as_str()).cmp(&(app, name)),
                        read::pods(c, one)?,
                    )
                }
                Kind::Volume => {
                    disks.insert(app);
                    all_disks |= app.is_empty();
                    snap.volumes.put(
                        |(a, v)| (a.as_str(), v.name.as_str()).cmp(&(app, name)),
                        read::children(c, Kind::Volume, one)?,
                    )
                }
                Kind::Route => snap.routes.put(
                    |(a, r)| (a.as_str(), r.name.as_str()).cmp(&(app, name)),
                    read::children(c, Kind::Route, one)?,
                ),
                Kind::Job => snap.jobs.put(
                    |(a, j)| (a.as_str(), j.name.as_str()).cmp(&(app, name)),
                    read::children(c, Kind::Job, one)?,
                ),
                Kind::Cron => {
                    crons.insert((app, name));
                    snap.crons.put(
                        |(a, k)| (a.as_str(), k.name.as_str()).cmp(&(app, name)),
                        read::children(c, Kind::Cron, one)?,
                    )
                }
                Kind::Connection => snap.connections.put(
                    |(a, g)| (a.as_str(), g.name.as_deref().unwrap_or_default()).cmp(&(app, name)),
                    read::children(c, Kind::Connection, one)?,
                ),
                Kind::Cell | Kind::Webhook | Kind::Cluster => false,
            };
        }
        for key in t.keys(Table::CronState).chain(t.keys(Table::Occurrence)) {
            crons.insert(key.split_once('/').ok_or_else(|| bad_key(key))?);
        }
        for (app, name) in crons {
            let declared = snap
                .crons
                .range(|(a, k)| (a.as_str(), k.name.as_str()).cmp(&(app, name)))
                .next()
                .is_some();
            let row = declared.then(|| read::cron_row(c, &format!("{app}/{name}")));
            changed |= snap.cron_state.put(
                |r| r.cron.split_once('/').cmp(&Some((app, name))),
                row.transpose()?,
            );
        }

        for key in t.keys(Table::Allocation) {
            let i: InstanceId = key.parse()?;
            let here = |a: &AllocationRecord| a.instance.cmp(&i);
            rooms.extend(snap.allocations.range(here).map(|a| a.machine));
            changed |= snap.allocations.put(here, db::allocs_of_instance(c, &i)?);
            rooms.extend(snap.allocations.range(here).map(|a| a.machine));
        }
        // A detail goes away with its allocation only, by a cascade.
        for key in t.keys(Table::Allocation).chain(t.keys(Table::Detail)) {
            let i: InstanceId = key.parse()?;
            changed |= self.rollout.details.put(
                |((of, ..), _)| of.cmp(&i),
                rollout::details_where(c, "WHERE instance = ?1", &[&key])?,
            );
        }
        if t.any(Table::RolloutState) {
            let failed = rollout::failed_rollouts(c)?;
            let failed_pods = rollout::failed_pods(c)?;
            changed |= failed != self.rollout.failed || failed_pods != self.rollout.failed_pods;
            self.rollout.failed = failed;
            self.rollout.failed_pods = failed_pods;
        }
        for key in t.keys(Table::Trial) {
            let one = key.split_once(SEP).ok_or_else(|| bad_key(key))?;
            changed |= self.rollout.trials.put(
                |((app, pod), _)| (app.as_str(), pod.as_str()).cmp(&one),
                super::trial::trials(c, Some(one))?,
            );
        }
        for key in t.keys(Table::Template) {
            let one = key.split_once(SEP).ok_or_else(|| bad_key(key))?;
            changed |= self.rollout.served.put(
                |(app, pod, _)| (app.as_str(), pod.as_str()).cmp(&one),
                super::steps::served(c, Some(one))?,
            );
        }
        for key in [Table::Trial, Table::Step, Table::Template]
            .into_iter()
            .flat_map(|table| t.keys(table))
        {
            let one = key.split_once(SEP).ok_or_else(|| bad_key(key))?;
            changed |= snap.versions.put(
                |((app, pod), _)| (app.as_str(), pod.as_str()).cmp(&one),
                super::steps::versions(c, Some(one))?,
            );
        }
        for key in t.keys(Table::DiskSlot).chain(t.keys(Table::Template)) {
            let one = key.split_once(SEP).ok_or_else(|| bad_key(key))?;
            let its = |(i, _): &(InstanceId, DiskSlot)| (i.app.as_str(), i.pod.as_str()).cmp(&one);
            let kept = |(_, s): &(InstanceId, DiskSlot)| Some(s.kept?.machine);
            rooms.extend(snap.disk_slots.range(its).filter_map(kept));
            changed |= (snap.disk_slots).put(its, super::disk_slots::rows(c, Some(one))?);
            rooms.extend(snap.disk_slots.range(its).filter_map(kept));
        }
        if t.any(Table::ImagePlatform) {
            // The platform of an image became known: that of any app's, and of any cron's, which
            // is read beside the snapshot (`job_inputs`).
            snap.image_platforms = read::image_platforms(c)?.into_iter().collect();
            changed = true;
        } else {
            let older = t
                .keys(Table::Template)
                .filter_map(|key| key.split(SEP).next());
            for app in t.keys(Table::AppDecl).chain(older) {
                let images = read::image_platforms_of(c, app)?;
                changed |= snap.image_platforms.put(
                    |(a, _)| a.as_str().cmp(app),
                    (!images.is_empty()).then(|| (app.to_string(), images)),
                );
            }
        }
        for key in t.keys(Table::Machine) {
            let id: MachineId = key.parse()?;
            rooms.insert(id);
            changed |= snap
                .machines
                .put(|m| m.id.cmp(&id), db::get_machine(c, id)?);
        }
        if t.any(Table::Identity) {
            let controllers = super::machines::controllers(c)?;
            all_rooms |= controllers != snap.controllers;
            snap.controllers = controllers;
        }
        if [
            Table::Machine,
            Table::Identity,
            Table::Decl,
            Table::ZoneProbe,
            Table::Updating,
            Table::IngressProblem,
        ]
        .into_iter()
        .any(|table| t.any(table))
        {
            let zones = super::zones::Policy::read(c, &snap.machines, &snap.controllers)?;
            changed |= zones != snap.zones;
            snap.zones = zones;
        }

        let homes: BTreeSet<&str> = t.keys(Table::VolumeHome).map(app_of).collect();
        for &app in &homes {
            let of = |(i, ..): &(InstanceId, String, MachineId)| i.app.as_str().cmp(app);
            rooms.extend(snap.volume_homes.range(of).map(|(.., m)| *m));
            changed |= snap.volume_homes.put(of, db::volume_homes(c, Some(app))?);
        }
        disks.extend(homes);
        // What a slot holds beyond its allocation follows from its app's declaration, the pod
        // and the volumes made of it, and the declaration its pod was placed with.
        for app in disks.iter().copied().chain(t.keys(Table::AppDecl)) {
            let of = |(i, ..): &(InstanceId, String, MachineId)| i.app.as_str().cmp(app);
            rooms.extend(snap.volume_homes.range(of).map(|(.., m)| *m));
        }
        all_rooms |= all_disks;
        if all_disks {
            changed |= snap
                .volume_home_disk
                .put(|_| Ordering::Equal, volumes::volume_home_disk(c, None)?);
        } else {
            for app in disks {
                changed |= snap.volume_home_disk.put(
                    |(i, ..)| i.app.as_str().cmp(app),
                    volumes::volume_home_disk(c, Some(app))?,
                );
            }
        }
        if t.gone[Table::Volume as usize] {
            changed |= snap
                .volume_zones
                .put(|_| Ordering::Equal, volumes::volume_zones(c, None)?);
            changed |= snap
                .volume_waits
                .put(|_| Ordering::Equal, volumes::volume_waits(c, None)?);
        } else {
            for app in t.keys(Table::Volume) {
                changed |= snap.volume_zones.put(
                    |(a, ..)| a.as_str().cmp(app),
                    volumes::volume_zones(c, Some(app))?,
                );
                changed |= snap.volume_waits.put(
                    |w| w.app.as_str().cmp(app),
                    volumes::volume_waits(c, Some(app))?,
                );
            }
        }

        let runs: BTreeSet<&str> = t
            .keys(Table::Run)
            .chain(t.keys(Table::RunState))
            .chain(t.keys(Table::RunPlacement))
            .collect();
        for run in runs {
            changed |= snap.active_runs.put(
                |r| r.run.0.as_str().cmp(run),
                read::active_runs(c, Some(run))?,
            );
        }
        if t.any(Table::Run) {
            let stopping = read::job_stop_ids(c)?;
            changed |= stopping != self.stopping;
            self.stopping = stopping;
        }
        // What handlers and responders reserve follows from their declarations and their runs.
        if [Table::Handler, Table::Decl, Table::CronState, Table::Run]
            .into_iter()
            .any(|table| t.any(table))
            || t.keys(Table::Allocation)
                .any(|i| app_of(i) == super::NO_APP_SCOPE)
        {
            let reserve = super::machines::handler_reserve(c)?;
            // Which jobs are handlers is read beside the snapshot (`handler_jobs`).
            changed |= t.any(Table::Handler);
            all_rooms |= reserve != snap.handler_reserve;
            snap.handler_reserve = reserve;
        }
        changed |= all_rooms;
        if all_rooms {
            rooms.extend(snap.machines.iter().map(|m| m.id));
        } else if t.any(Table::Volume) {
            // Which disks are attached there.
            rooms.extend(snap.overcommitted.iter().map(|(m, _)| *m));
        }
        for id in rooms {
            let slots = match snap.machines.range(|m| m.id.cmp(&id)).next() {
                Some(m) => super::machines::overcommitted(c, snap, m)?,
                None => None,
            };
            changed |= snap
                .overcommitted
                .put(|(m, _)| m.cmp(&id), slots.map(|slots| (id, slots)));
        }
        for key in t.keys(Table::ScaleClock) {
            let (app, pod) = key.split_once(SEP).ok_or_else(|| bad_key(key))?;
            changed |= self.scale_clock.put(
                |(a, p, _)| (a.as_str(), p.as_str()).cmp(&(app, pod)),
                read::scale_clock(c, Some((app, pod)))?,
            );
        }

        if t.any(Table::Quota) {
            self.quota = quota::Kept::read(c)?;
            changed = true;
        } else {
            let apps = t
                .keys(Table::Allocation)
                .chain(t.keys(Table::Limits))
                .map(app_of)
                .chain(t.keys(Table::AppDecl))
                // What is kept for a slot. The keys are of the app and the pod.
                .chain(
                    t.keys(Table::DiskSlot)
                        .map(|k| k.split_once(SEP).map_or(k, |(app, _)| app)),
                )
                .collect();
            changed |= self.quota.refresh(c, apps, t.keys(Table::Decl))?;
            if t.any(Table::SandboxHolding) && t.any(Table::Sandbox) {
                self.quota.refresh_sandboxes(c)?;
            }
        }
        snap.quotas = self.quota.book.clone();
        Ok(changed)
    }

    /// The keys `rows` had when they were last read and the keys they have now.
    fn touched(&mut self, c: &Connection, rows: &HashSet<(Table, i64)>) -> Result<Touched> {
        let mut touched = Touched::default();
        for &(table, row) in rows {
            let s = &SOURCES[table as usize];
            touched.any[table as usize] = true;
            let Some(key) = s.key else { continue };
            let now: Option<Box<str>> = c
                .prepare_cached(&format!("SELECT {key} FROM {} WHERE rowid = ?1", s.name))?
                .query_row([row], |r| r.get(0))
                .optional()?;
            let was = match &now {
                _ if s.rows.is_none() => {
                    touched.gone[table as usize] |= now.is_none();
                    None
                }
                Some(key) => self.keys.insert((table, row), key.clone()),
                None => self.keys.remove(&(table, row)),
            };
            touched.keys[table as usize].extend(now.into_iter().chain(was));
        }
        Ok(touched)
    }

    /// Panics unless the copy equals a full read in the same transaction.
    #[cfg(any(debug_assertions, feature = "integration-faults"))]
    fn check(&self, c: &Connection) -> Result<()> {
        fn same<T: PartialEq + std::fmt::Debug>(what: &str, copy: &T, full: &T) {
            if copy == full {
                return;
            }
            let [copy, full] = [copy, full].map(|t| format!("{t:#?}"));
            let first = copy.lines().zip(full.lines()).position(|(a, b)| a != b);
            let around = |text: &str| {
                let from = first.unwrap_or(0).saturating_sub(12);
                text.lines()
                    .skip(from)
                    .take(24)
                    .collect::<Vec<_>>()
                    .join("\n")
            };
            panic!(
                "the copy of the cluster missed a change of the {what}\n--- copy\n{}\n--- state.db\n{}",
                around(&copy),
                around(&full)
            );
        }
        let mut full = Copy::build(c)?;
        full.snap.applied = self.snap.applied;
        full.snap.content = self.snap.content;
        same("snapshot", &self.snap, &full.snap);
        same("rollout inputs", &self.rollout, &full.rollout);
        same("scale clock", &self.scale_clock, &full.scale_clock);
        same("stopping runs", &self.stopping, &full.stopping);
        same("quotas", &self.quota, &full.quota);
        Ok(())
    }
}
