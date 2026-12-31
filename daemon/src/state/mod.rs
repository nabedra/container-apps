//! Owner: A. Plan: Architecture ("Writes", "Protocol rules"), Contracts (`state.db`).
//!
//! `state.db`, the Raft state machine. [`StateStore::apply_raft_entries`] alone validates and
//! applies an [`Entry`] in one SQLite transaction together with `applied.log_idx`. It reads
//! no clock and re-checks capacity, isolation, ownership, eligibility and generation itself
//! (rule "Machine state", "Release", "Status reports"), so a stale proposer cannot break an
//! invariant.
//!
//! Readers use [`StateReader`] (queries for the API and view builder) or take a
//! [`ClusterSnapshot`] for the I/O-free cores (scheduler, reconciler, jobs, scaling).

pub mod schema;

pub(crate) mod activation;
mod alloc;
mod apply;
pub mod automatic; // 1.2.6 automatic certificates
pub(crate) mod batch;
pub(crate) mod cell_events;
pub(crate) mod cells;
pub(crate) mod certificates; // 1.2.1 P2
mod db;
pub(crate) mod decl_cron; // P4 (1.1.0 crons and their runs)
pub mod disk_slots; // 1.3.1 updates of an app with a disk
mod dispatch;
pub(crate) mod event_jobs;
pub(crate) mod idle_episodes;
mod image_credentials; // 1.2.2
pub(crate) mod job_mounts;
mod jobs;
pub(crate) mod lifecycle;
pub mod machines; // 1.1.0: public for P6 resources (allocatable, resources)
mod private;
mod promotion;
pub(crate) mod read;
pub(crate) mod responders;
pub(crate) mod restart_receipts;
pub(crate) mod route_receipts;
mod sandbox_pages;
pub(crate) mod secrets;
pub(crate) mod suspicion;
pub(crate) mod volume_receipts;
pub(crate) mod wake; // 1.2.2 sleep and wake
pub(crate) mod webhook;
pub(crate) mod worker_receipts;
mod workloads;
// 1.1.0 (change-map 2.3): one state file per owning package.
pub mod cluster_config; // P0 (P6, P10 add keys)
mod copy; // 1.2.5 the cluster in memory
mod decl; // P2, P4, P5, P10 (one function each)
mod decl_machine_scale; // 1.2.2
mod decl_usage_webhook; // 1.2.3
mod decl_webhook; // P5b
mod deploy; // P2
pub mod drain; // P6
pub mod handlers; // P8
mod held; // 1.2.12 what only the version before uses
pub mod ingress; // 1.2.6
pub mod least; // 1.3.1 what a pod counts for
pub mod links; // 1.2.5 cluster links
pub mod pairs; // 1.2.6
pub(crate) mod placements;
pub mod quota; // 1.2.3 label quotas
pub mod rollout; // P3
mod rows; // 1.2.5
mod sandbox_capacity;
pub(crate) mod sandboxes;
pub mod shortage; // P6
pub mod steps; // 1.2.12 rollouts with steps
pub mod tokens; // P1
pub mod trial; // 1.2.6 the trial of a new version
pub(crate) mod update; // 1.2.4
pub(crate) mod usage; // P10
pub mod volumes; // P7
pub(crate) mod zones;

pub(crate) use alloc::{STOP_GATE_MS, StopGateTask};
pub(crate) use copy::Quiet;
pub(crate) use decl_cron::NO_APP_SCOPE;
pub use dispatch::DispatchWake;
use dispatch::{DispatchChanges, DispatchWatches, ViewWake};
pub(crate) use jobs::LATE_OCCURRENCE_MS;
pub use rows::Rows;

use crate::Result;
use crate::error::{Error, ErrorCode};
use crate::leader::ContactTracker;
use crate::types::*;
use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicI64, Ordering};
use std::sync::{Arc, Mutex, MutexGuard};
use tokio::sync::watch;

fn apply_with_raft_position(
    tx: &rusqlite::Transaction<'_>,
    log_idx: LogIndex,
    term: u64,
    membership_idx: Option<LogIndex>,
    entry: &Entry,
) -> Response {
    let response = apply::run(tx, log_idx, term, membership_idx, entry);
    if let Err(e) = still_open(tx).and_then(|()| write_applied(tx, log_idx)) {
        return Err(e);
    }
    response
}

/// SQLite ends a transaction by itself after some faults, a failed read included. What followed
/// would then commit alone, and the position would name entries that are gone.
fn still_open(tx: &rusqlite::Transaction<'_>) -> Result<()> {
    if tx.is_autocommit() {
        return Err(Error::unavailable("state.db ended the transaction"));
    }
    Ok(())
}

/// A committed application entry and the Raft context at that index.
#[derive(Clone)]
pub struct RaftApplyEntry {
    pub idx: LogIndex,
    pub term: u64,
    pub membership_idx: Option<LogIndex>,
    pub entry: Entry,
}

fn write_applied(c: &rusqlite::Connection, log_idx: LogIndex) -> Result<()> {
    c.execute(
        "INSERT INTO applied (id, log_idx) VALUES (1, ?1)
         ON CONFLICT(id) DO UPDATE SET log_idx = excluded.log_idx",
        [db::i(log_idx)],
    )?;
    Ok(())
}

fn read_applied(c: &rusqlite::Connection) -> Result<LogIndex> {
    use rusqlite::OptionalExtension;
    let v: Option<i64> = c
        .query_row("SELECT log_idx FROM applied WHERE id = 1", [], |r| r.get(0))
        .optional()?;
    Ok(v.map(db::u).unwrap_or(0))
}

fn lock(m: &Mutex<rusqlite::Connection>) -> Result<MutexGuard<'_, rusqlite::Connection>> {
    m.lock()
        .map_err(|_| Error::internal("state.db connection lock poisoned"))
}

fn open_conn(path: &Path) -> Result<rusqlite::Connection> {
    let conn = crate::local::open_database(path)?;
    conn.set_prepared_statement_cache_capacity(128);
    Ok(conn)
}

/// The state machine's store, owned by the Raft state machine (A). Opens `state.db` with
/// [`schema::PRAGMAS`] and [`schema::STATE_DB`].
#[derive(Clone)]
pub struct StateStore {
    pub(crate) conn: Arc<Mutex<rusqlite::Connection>>,
    applied: Arc<watch::Sender<LogIndex>>,
    dispatch: Arc<DispatchWatches>,
    /// A second connection for readers, so WAL readers never wait on the writer.
    read_conn: Arc<Mutex<rusqlite::Connection>>,
    /// Peer membership checks must not queue behind building member views or snapshots.
    membership_conn: Arc<Mutex<rusqlite::Connection>>,
    /// The cluster in memory, and what changed since it was read.
    memory: Arc<copy::Memory>,
    /// When each machine joined, of the joins applied since this daemon started. Kept on every
    /// voter, so that a leader elected right after a join knows of it (`scheduler::liveness`).
    joins: Arc<ContactTracker>,
    /// The authorization epoch of the newest of them: a roster of that epoch lists them all.
    joined_epoch: Arc<watch::Sender<u64>>,
    pagination_epoch: Arc<AtomicI64>,
    path: PathBuf,
}

impl StateStore {
    pub fn open(path: &Path) -> Result<StateStore> {
        let mut conn = open_conn(path)?;
        let tx = conn.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
        let empty: bool = tx.query_row(
            "SELECT NOT EXISTS(SELECT 1 FROM sqlite_master WHERE type = 'table')",
            [],
            |r| r.get(0),
        )?;
        if empty {
            // Commit the schema and its marker together, even on a power loss at setup.
            tx.execute_batch(schema::STATE_DB)?;
            tx.execute(
                "INSERT INTO state_meta (key, value) VALUES (?1, ?2)",
                rusqlite::params![STATE_FORMAT_KEY, STATE_FORMAT],
            )?;
        } else if let Some(found) = foreign_state_format(&tx, "main")? {
            return Err(Error::invalid(state_format_refusal(
                "state.db",
                found,
                "preserve the original directory and use the matching daemon",
            )));
        }
        for added in schema::ADDED {
            tx.execute_batch(added)?;
        }
        tx.commit()?;
        // An applied batch does not wait for the disk ([`StateStore::sync`]).
        conn.pragma_update(None, "synchronous", "NORMAL")?;
        // Pages of an open transaction stay in memory up to 256 MB, so a full disk fails the
        // commit of a batch and not one command in it, which would look like a rejection.
        conn.pragma_update(None, "cache_spill", 65_536)?;
        let memory = copy::Memory::watch(&mut conn)?;
        let applied = read_applied(&conn)?;
        let pagination_epoch = db::meta_get(&conn, "admin_pagination_epoch")?;
        let read_conn = open_conn(path)?;
        let membership_conn = open_conn(path)?;
        let (tx, _rx) = watch::channel(applied);
        Ok(StateStore {
            conn: Arc::new(Mutex::new(conn)),
            applied: Arc::new(tx),
            dispatch: Arc::new(DispatchWatches::default()),
            read_conn: Arc::new(Mutex::new(read_conn)),
            membership_conn: Arc::new(Mutex::new(membership_conn)),
            memory,
            joins: Arc::default(),
            joined_epoch: Arc::default(),
            pagination_epoch: Arc::new(AtomicI64::new(pagination_epoch)),
            path: path.to_path_buf(),
        })
    }

    /// Applies the committed entries that OpenRaft hands over at once in one transaction. Its
    /// commit does not wait for the disk ([`Self::sync`]). Every entry still succeeds or fails by
    /// itself: `apply` runs its command under a savepoint, and a rejected one leaves only its
    /// receipt behind. A storage fault takes the whole batch back, answers nobody and stops the
    /// node.
    pub fn apply_raft_entries(&self, entries: &[RaftApplyEntry]) -> Result<Vec<Response>> {
        let mut out = Vec::with_capacity(entries.len());
        let mut changes = DispatchChanges::default();
        let mut joined_epoch = None;
        {
            let mut conn = lock(&self.conn)?;
            // A deployment preview on the reader connection is a rollback-only writer.
            // Reserve the writer before reading the cursor. A deferred read-to-write
            // upgrade can fail immediately with SQLITE_BUSY even with a busy timeout.
            let tx = conn.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
            let mut applied = read_applied(&tx)?;
            for entry in entries {
                if entry.idx <= applied && entry.idx != 0 {
                    out.push(Ok(Outcome::Ignored));
                    continue;
                }
                let response = apply_one(&tx, entry)?;
                changes.include(&tx, entry.idx, &entry.entry.command, &response);
                // Before the commit: no pass sees the machine joined and does not find this.
                if let Some(machine) = machines::just_joined(&entry.entry.command, &response) {
                    // Never ahead of this machine's clock, which times the period from here.
                    self.joins.touch(machine, entry.entry.at.min(now_ms()));
                    joined_epoch = Some(db::u(db::meta_get(&tx, machines::AUTHORIZATION_EPOCH)?));
                }
                // `include` only logs a read that failed.
                still_open(&tx)?;
                out.push(response);
                applied = entry.idx;
            }
            tx.commit()?;
        }
        self.publish()?;
        if let Some(epoch) = joined_epoch {
            self.joined_epoch.send_replace(epoch);
        }
        self.dispatch.notify(changes);
        Ok(out)
    }

    fn publish(&self) -> Result<()> {
        let idx = {
            let conn = lock(&self.conn)?;
            self.memory.settle();
            read_applied(&conn)?
        };
        self.applied.send_replace(idx);
        Ok(())
    }

    pub(crate) fn pagination_epoch(&self) -> i64 {
        self.pagination_epoch.load(Ordering::Acquire)
    }

    /// Waits until everything applied so far is on disk. Batches do not: the Raft log holds
    /// their entries durably, and after a power loss they are applied again from there. So this
    /// comes before anything that lets the log forget an entry (`raft::sm`).
    ///
    /// Every commit since the last checkpoint is in the write-ahead log, and a checkpoint syncs
    /// both files before that log is reused.
    pub(crate) fn sync(&self) -> Result<()> {
        let _writer = lock(&self.conn)?;
        let mut wal = self.path.clone().into_os_string();
        wal.push("-wal");
        match std::fs::File::open(wal) {
            Ok(f) => Ok(f.sync_all()?),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(()),
            Err(e) => Err(e.into()),
        }
    }

    /// `VACUUM INTO path`: snapshots and `nca cluster backup`. An existing file at `path` is
    /// replaced.
    pub fn vacuum_into(&self, path: &Path) -> Result<()> {
        let target = path
            .to_str()
            .ok_or_else(|| Error::invalid("snapshot path is not UTF-8"))?;
        if path.exists() {
            std::fs::remove_file(path)?;
        }
        let conn = lock(&self.conn)?;
        conn.execute("VACUUM INTO ?1", [target])?;
        Ok(())
    }

    /// Replaces the database content with a snapshot or a restore file, in one transaction,
    /// then publishes the snapshot's applied index. Durable after [`Self::sync`].
    pub fn install(&self, path: &Path) -> Result<()> {
        let source = path
            .to_str()
            .ok_or_else(|| Error::invalid("snapshot path is not UTF-8"))?;
        if source == self.path.to_str().unwrap_or_default() {
            return Err(Error::invalid("cannot install state.db onto itself"));
        }
        {
            let mut conn = lock(&self.conn)?;
            conn.execute("ATTACH DATABASE ?1 AS snap", [source])?;
            let r = copy_from_snap(&mut conn, &self.memory);
            let detach = conn.execute_batch("DETACH DATABASE snap");
            r?;
            detach?;
            self.pagination_epoch.store(
                db::meta_get(&conn, "admin_pagination_epoch")?,
                Ordering::Release,
            );
        }
        self.publish()?;
        self.dispatch.reset_views();
        self.dispatch.notify(DispatchChanges::ALL);
        Ok(())
    }

    pub fn reader(&self) -> StateReader {
        StateReader {
            conn: self.read_conn.clone(),
            membership_conn: self.membership_conn.clone(),
            memory: self.memory.clone(),
            joins: self.joins.clone(),
            joined_epoch: self.joined_epoch.subscribe(),
            applied: self.applied.subscribe(),
            dispatch: self.dispatch.clone(),
        }
    }

    /// The expiry announcements the leader would propose at `now`: for each stored certificate,
    /// the smallest threshold of 30, 14, 7, 1 and 0 days it has reached and not announced.
    #[cfg(feature = "integration-faults")]
    pub fn due_certificate_expiries(&self, now: Millis) -> Result<Vec<Command>> {
        self.reader().due_certificate_expiries(now)
    }
}

/// Applies one entry inside its batch's transaction. `Err` is a storage fault, never a rejection.
fn apply_one(tx: &rusqlite::Transaction<'_>, e: &RaftApplyEntry) -> Result<Response> {
    let response = apply_with_raft_position(tx, e.idx, e.term, e.membership_idx, &e.entry);
    if let Err(error) = &response {
        if error.code == ErrorCode::Unavailable {
            tracing::error!(log_idx = e.idx, %error, "state.db fault while applying an entry");
            return Err(error.clone());
        }
    }
    Ok(response)
}

/// Shared format of state.db, snapshots, backups and enrolled machine directories.
/// Future rolling updates must preserve this format.
pub const STATE_FORMAT: i64 = 6;
const STATE_FORMAT_KEY: &str = "state_format";

/// Require the current marker even when there are no machines. Zero means unmarked.
pub(crate) fn foreign_state_format(
    conn: &rusqlite::Connection,
    schema: &str,
) -> Result<Option<i64>> {
    let marked: bool = conn.query_row(
        &format!("SELECT EXISTS(SELECT 1 FROM {schema}.sqlite_master WHERE type = 'table' AND name = 'state_meta')"),
        [],
        |r| r.get(0),
    )?;
    if !marked {
        return Ok(Some(0));
    }
    let format: i64 = conn.query_row(
        &format!("SELECT COALESCE((SELECT value FROM {schema}.state_meta WHERE key = ?1), 0)"),
        [STATE_FORMAT_KEY],
        |r| r.get(0),
    )?;
    Ok((format != STATE_FORMAT).then_some(format))
}

/// The refusal of state in format `found` (DECISIONS 22: no backwards compatibility).
/// `what` names it ("state.db", "this backup"); `remedy` says what to do instead.
pub(crate) fn state_format_refusal(what: &str, found: i64, remedy: &str) -> String {
    format!(
        "{what} holds state format {found}. nca {} reads state format {STATE_FORMAT} only: {remedy}",
        crate::VERSION
    )
}

/// Whether the state of this version has the table `name`.
fn knows_table(name: &str) -> Result<bool> {
    let own = rusqlite::Connection::open_in_memory()?;
    own.execute_batch(schema::STATE_DB)?;
    for added in schema::ADDED {
        own.execute_batch(added)?;
    }
    Ok(own.query_row(
        "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?1)",
        [name],
        |r| r.get(0),
    )?)
}

fn copy_from_snap(conn: &mut rusqlite::Connection, memory: &copy::Memory) -> Result<()> {
    let tx = conn.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
    // Installation copies complete tables. Check worker-receipt allocation references at
    // commit, independent of sqlite_master enumeration order.
    tx.pragma_update(None, "defer_foreign_keys", true)?;
    if let Some(found) = foreign_state_format(&tx, "snap")? {
        return Err(Error::unavailable(state_format_refusal(
            "the snapshot",
            found,
            "every machine of a cluster runs the same version",
        )));
    }
    let epoch = db::meta_get(&tx, "admin_pagination_epoch")?;
    if epoch != 0
        && epoch != tx.query_row(
            "SELECT COALESCE((SELECT value FROM snap.state_meta WHERE key = 'admin_pagination_epoch'), 0)",
            [],
            |r| r.get::<_, i64>(0),
        )?
    {
        return Err(Error::unavailable("snapshot belongs to another pagination epoch"));
    }
    // Require all current tables before replacing anything. A view with the same
    // name cannot stand in for committed data.
    let main_tables: Vec<String> = {
        let mut st = tx.prepare(
            "SELECT m.name, s.name IS NOT NULL
             FROM main.sqlite_master m
             LEFT JOIN snap.sqlite_master s ON s.name = m.name AND s.type = 'table'
             WHERE m.type = 'table' AND m.name NOT LIKE 'sqlite_%'",
        )?;
        let mut rows = st.query([])?;
        let mut tables = Vec::new();
        while let Some(row) = rows.next()? {
            let name: String = row.get(0)?;
            if !row.get::<_, bool>(1)? {
                // (1.3.2) A newer version ran here and was taken back. The leader has no such
                // table, so nothing in it is committed.
                if !knows_table(&name)? {
                    tx.execute_batch(&format!("DELETE FROM main.\"{name}\""))?;
                    continue;
                }
                if matches!(
                    name.as_str(),
                    "sandbox" | "sandbox_snapshot" | "sandbox_holding"
                ) && !tx.query_row(
                    "SELECT EXISTS(SELECT 1 FROM snap.state_meta WHERE key='sandbox_format')",
                    [],
                    |r| r.get::<_, bool>(0),
                )? {
                    // A 1.2 leader cannot have committed any of these rows.
                    tx.execute_batch(&format!("DELETE FROM main.\"{name}\""))?;
                    continue;
                }
                if name == "machine_placement" {
                    // Snapshots from before the update have no launch decisions.
                    tx.execute("DELETE FROM machine_placement", [])?;
                    continue;
                }
                // Pre-1.2.10 snapshots have no automatic grants. Never inherit a local
                // decision or infer eligibility from a worker's labels or its token.
                if name == "machine_automatic" {
                    tx.execute("DELETE FROM machine_automatic", [])?;
                    continue;
                }
                if name == "machine_promotion" {
                    tx.execute("DELETE FROM machine_promotion", [])?;
                    continue;
                }
                // A leader before 1.2.12 has no rows for them.
                if matches!(
                    name.as_str(),
                    "rollout_step" | "generation_template" | "withdrawn_revision" | "held_resource"
                ) {
                    tx.execute_batch(&format!("DELETE FROM main.\"{name}\""))?;
                    continue;
                }
                // A leader before 1.3.1 counts what the pods reserve and has no such limits.
                if matches!(name.as_str(), "pod_least" | "quota_reserved") {
                    tx.execute_batch(&format!("DELETE FROM main.\"{name}\""))?;
                    continue;
                }
                // Nor does one before 1.3.1 have any for this one.
                if name == "disk_slot" {
                    tx.execute("DELETE FROM disk_slot", [])?;
                    continue;
                }
                // A 1.2.8 leader can still send a snapshot during the update.
                // It could never have enabled zones, so it has no path evidence.
                if name == "zone_probe"
                    && !tx.query_row(
                        "SELECT EXISTS(SELECT 1 FROM snap.decl WHERE kind='machine_scale'
                     AND json_array_length(declared,'$.zones')>0)",
                        [],
                        |r| r.get::<_, bool>(0),
                    )?
                {
                    zones::clear_probes(&tx)?;
                    continue;
                }
                return Err(Error::unavailable(format!("snapshot lacks table {name}")));
            }
            tables.push(name);
        }
        tables
    };
    for t in &main_tables {
        // Table names come from sqlite_master, not from input; quoted anyway.
        tx.execute_batch(&format!("DELETE FROM main.\"{t}\""))?;
    }
    for t in &main_tables {
        tx.execute_batch(&format!(
            "INSERT INTO main.\"{t}\" SELECT * FROM snap.\"{t}\""
        ))?;
    }
    memory.replaced();
    tx.commit()?;
    Ok(())
}

/// Read-only handle to `state.db` on a voter or standby. Cheap to clone. Reads are of the
/// local applied state; call `RaftHandle::read_barrier` first when linearizability matters.
#[derive(Clone)]
pub struct StateReader {
    pub(crate) conn: Arc<Mutex<rusqlite::Connection>>,
    membership_conn: Arc<Mutex<rusqlite::Connection>>,
    memory: Arc<copy::Memory>,
    /// See [`StateStore::joins`].
    pub(crate) joins: Arc<ContactTracker>,
    /// See [`StateStore::joined_epoch`]. Changes when a batch with a join was applied.
    pub(crate) joined_epoch: watch::Receiver<u64>,
    applied: watch::Receiver<LogIndex>,
    dispatch: Arc<DispatchWatches>,
}

/// A stored resource row.
#[derive(Clone, Debug, PartialEq, serde::Serialize, serde::Deserialize)]
pub struct ResourceRow {
    pub kind: Kind,
    pub app: Option<String>,
    pub name: String,
    pub spec: serde_json::Value,
    /// The rollout counter (pods: bumps when new containers are needed).
    pub generation: u64,
    /// Bumps on every committed change of the row, a scale or a pause included; the value an
    /// `If-Match` on the resource is checked against (rule "Imperative changes").
    pub version: u64,
}

#[derive(Clone, Debug, PartialEq, serde::Serialize, serde::Deserialize)]
pub struct SecretRow {
    pub name: String,
    pub ciphertext: Vec<u8>,
    pub version: u64,
}

#[derive(Clone, Debug, PartialEq, serde::Serialize, serde::Deserialize)]
pub struct JobRunRow {
    pub id: JobRunId,
    pub attempt: u32,
    pub state: JobRunState,
}

#[derive(Clone, Debug, PartialEq, serde::Serialize, serde::Deserialize)]
pub struct CronRow {
    /// `"app/name"`.
    pub cron: String,
    pub paused: bool,
    /// Resume cursor; nothing at or before it fires.
    pub cursor: Millis,
    /// Newest recorded occurrence, including a run skipped due to overlap.
    pub last_occurrence: Option<Millis>,
}

#[derive(Clone, Debug, PartialEq, serde::Serialize, serde::Deserialize)]
pub struct IdempotencyRow {
    pub key: String,
    pub token: TokenId,
    pub request_hash: Vec<u8>,
    pub response: serde_json::Value,
    pub created_at: Millis,
}

impl StateReader {
    /// What `leader::CertificateExpiryTask` proposes at `now`
    /// ([`certificates::due_expiries`] in one read transaction).
    pub(crate) fn due_certificate_expiries(&self, now: Millis) -> Result<Vec<Command>> {
        self.read(|c| certificates::due_expiries(c, now))
    }

    /// Last applied log index.
    pub fn applied(&self) -> LogIndex {
        *self.applied.borrow()
    }
    /// Fires after every applied batch; long-polls (view, event watch) wait on it.
    pub fn changes(&self) -> watch::Receiver<LogIndex> {
        self.applied.clone()
    }

    pub(crate) fn dispatch_changes(&self, wake: DispatchWake) -> watch::Receiver<()> {
        self.dispatch.subscribe(wake)
    }

    pub(crate) fn view_wake(&self, machine: MachineId) -> Arc<ViewWake> {
        self.dispatch.view_wake(machine)
    }

    /// See [`DispatchWatches::reaches`].
    pub(crate) fn view_reaches(
        &self,
        machine: MachineId,
        ingress: bool,
        hash: u64,
        reach: &std::collections::BTreeSet<String>,
    ) {
        self.dispatch
            .reaches(machine, ingress, hash, reach, || self.applied());
    }
}

/// A consistent copy of the state the leader-side cores decide on, every list in the order of
/// its keys. Plain data; a clone shares its rows. Built by [`StateReader::snapshot`], built by
/// hand in tests.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct ClusterSnapshot {
    pub sandboxes: Rows<SandboxRecord>,
    pub sandbox_snapshots: Rows<SandboxSnapshot>,
    pub applied: LogIndex,
    /// The same number means the same content, whatever `applied` says ([`copy`]).
    pub content: u64,
    pub machines: Rows<MachineRecord>,
    pub allocations: Rows<AllocationRecord>,
    /// (1.2.12) The versions of pods whose version before has slots of its own ([`steps`]).
    pub versions: Rows<(trial::TrialKey, steps::Versions)>,
    /// (1.3.1) The slots with a disk whose declared version has not passed yet.
    pub disk_slots: Rows<(InstanceId, disk_slots::DiskSlot)>,
    /// Apps without their children.
    pub apps: Rows<App>,
    /// (app, pod spec, generation).
    pub pods: Rows<(String, Pod, u64)>,
    pub volumes: Rows<(String, Volume)>,
    pub routes: Rows<(String, Route)>,
    /// Grants used to locate the machines that must report private TCP activity.
    pub connections: Rows<(String, Connection)>,
    pub jobs: Rows<(String, Job)>,
    pub crons: Rows<(String, Cron)>,
    pub cron_state: Rows<CronRow>,
    /// Job runs not in a terminal state, with their latest attempt.
    pub active_runs: Rows<ActiveRun>,
    /// G14: (instance, volume, machine) for every local persistent volume that holds data on that
    /// machine: a pod of the instance that mounts it is placed there only.
    pub volume_homes: Rows<(InstanceId, String, MachineId)>,
    // C: extend here
    // extend here: P6 (1.1.0) inputs of the scheduling rules (plan `cluster/app.md`).
    /// Machines that joined as controllers (they hold the handler reservation).
    pub controllers: std::collections::BTreeSet<MachineId>,
    /// Empty until a subnet-verified policy is activated.
    pub zones: zones::Policy,
    /// What every controller holds back for handler runs (`machines::handler_reserve`).
    pub handler_reserve: Quantity,
    /// app -> image (as declared and as pinned) -> architectures the image supports
    /// (`[]`: any), from `app_decl.resolved_images` (`read::image_platforms_of`).
    pub image_platforms: Rows<(String, BTreeMap<String, Vec<String>>)>,
    // extend here: P7 (1.1.0) rule 3, data (`scheduler::volume_rule`).
    /// (app, volume, slot, zone) of every external persistent disk whose zone is known: the
    /// slot's pod that mounts it runs only in that zone.
    pub volume_zones: Rows<(String, String, u32, String)>,
    /// Every volume that waits for its handler or failed: no machine makes the pods that mount it
    /// run, so they are no shortage (`volumes::volume_waits`).
    pub volume_waits: Rows<volumes::VolumeWait>,
    /// (instance, machine, volume, bytes): the declared size of each local persistent volume an
    /// instance stores on its home machine (retained volumes of removed apps included). It is
    /// reserved there while no pod of the instance that mounts it is on that machine.
    pub volume_home_disk: Rows<(InstanceId, MachineId, String, u64)>,
    /// The machines with less than nothing available in some dimension (their host came back
    /// smaller), each with the slots whose volumes it holds (`machines::overcommitted`). They
    /// get no new pod; one of these slots lives there, and comes back when it fits.
    pub overcommitted: Rows<(MachineId, std::collections::BTreeSet<InstanceId>)>,
    // extend here: decision 56 (1.1.0) the leader's liveness view (`machines::liveness`),
    // leader memory, never committed; empty on any other node.
    /// Machines the leader's failure detection suspects, or has not heard from within one
    /// failure-detection period: they get no new placement (what runs there stays).
    pub not_alive: std::collections::BTreeSet<MachineId>,
    /// The part of `not_alive` failure detection suspects (SWIM suspect or dead, or a Raft
    /// member that stopped acknowledging the leader).
    pub suspected: std::collections::BTreeSet<MachineId>,
    /// (1.2.3) Label quotas, the labels of the workloads they bound and what each group holds
    /// (`quota::QuotaBook`); empty when no quota exists.
    pub quotas: quota::QuotaBook,
    /// (1.3.1) What a pod counts for on its machine ([`least`]).
    pub counting: least::Counting,
}

/// A job run the jobs pass still drives.
#[derive(Clone, Debug, PartialEq, serde::Serialize, serde::Deserialize)]
pub struct ActiveRun {
    pub app: String,
    pub job: String,
    pub run: JobRunId,
    pub attempt: u32,
    pub state: JobRunState,
    pub machine: Option<MachineId>,
    pub started_at: Option<Millis>,
    pub cron: Option<CronOccurrenceRef>,
    /// Earlier attempts preempted by a drain or leave of their machine (COR-019): they do
    /// not count against the job's retries.
    #[serde(default)]
    pub preempted: u32,
    /// Every job attempt uses its run's pinned spec. Only app handlers use their job row.
    pub spec: Option<RunSpec>,
}

/// (1.1.0, COR-217) A cron run is pinned to the cron revision and image digest it was
/// created with (plan `cluster/crons.md`): its command, environment, digest-pinned image,
/// resources, timeout and retries, the architectures that image supports, and which secret
/// each secret variable names. Stored with the run (`run.spec`), so a redeploy or a refresh
/// changes no attempt of a run created before it. Secret versions are not part of a
/// revision: each attempt takes the current version of the secrets named here when it is
/// placed.
#[derive(Clone, Debug, Default, PartialEq, serde::Serialize, serde::Deserialize)]
pub struct RunSpec {
    #[serde(default)]
    pub infrastructure: bool,
    #[serde(default)]
    pub family: Option<String>,
    #[serde(default)]
    pub secret_versions: BTreeMap<String, u64>,
    pub job: Job,
    /// (1.2.6) The built-in image the job declares ([`crate::builtin::stored`]). It moves with
    /// the version of the cluster, so each attempt takes the digest the job has by then.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub builtin: Option<String>,
    /// Architectures the pinned image supports (`[]`: any).
    #[serde(default)]
    pub architectures: Vec<String>,
    /// Environment variable -> secret name.
    #[serde(default)]
    pub secrets: BTreeMap<String, String>,
}
