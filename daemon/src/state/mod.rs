//! Owner: A. Plan: Architecture ("Writes", "Protocol rules"), Contracts (`state.db`).
//!
//! `state.db`, the Raft state machine. [`apply`] is the single function that validates and
//! applies an [`Entry`] in one SQLite transaction together with `applied.log_idx`. It reads
//! no clock and re-checks capacity, isolation, ownership, eligibility and generation itself
//! (rule "Machine state", "Release", "Status reports"), so a stale proposer cannot break an
//! invariant.
//!
//! Readers use [`StateReader`] (queries for the API and view builder) or take a
//! [`ClusterSnapshot`] for the I/O-free cores (scheduler, reconciler, jobs, scaling).

pub mod schema;
pub(crate) mod upgrade;

pub(crate) mod activation;
mod alloc;
mod apply;
pub(crate) mod batch;
mod blueprint;
pub(crate) mod cell_events;
pub(crate) mod cells;
pub(crate) mod certificates; // 1.2.1 P2
mod db;
mod decl_cron; // P4 (1.1.0 crons and their runs)
mod dispatch;
pub(crate) mod event_jobs;
pub(crate) mod idle_episodes;
mod image_credentials; // 1.2.2
pub(crate) mod job_mounts;
mod jobs;
pub(crate) mod lifecycle;
pub mod machines; // 1.1.0: public for P6 resources (allocatable, resources)
mod read;
pub(crate) mod responders;
pub(crate) mod restart_receipts;
pub(crate) mod route_receipts;
pub(crate) mod secrets;
pub(crate) mod suspicion;
pub(crate) mod volume_receipts;
pub(crate) mod wake; // 1.2.2 sleep and wake
pub(crate) mod webhook;
pub(crate) mod worker_receipts;
// 1.1.0 (change-map 2.3): one state file per owning package.
pub mod cluster_config; // P0 (P6, P10 add keys)
mod decl; // P2, P4, P5, P10 (one function each)
mod decl_connection; // P5b
mod decl_machine_scale; // 1.2.2
mod decl_usage_webhook; // 1.2.3
mod decl_webhook; // P5b
mod deploy; // P2
pub mod drain; // P6
pub mod handlers; // P8
pub mod quota; // 1.2.3 label quotas
pub mod rollout; // P3
pub mod shortage; // P6
pub mod tokens; // P1
pub(crate) mod usage; // P10
pub mod volumes_v2; // P7

pub(crate) use alloc::quota_limits;
pub(crate) use alloc::{STOP_GATE_MS, StopGateTask};
pub use blueprint::{PlanChange, plan_blueprint};
pub(crate) use blueprint::{flatten as flatten_blueprint, put_rows};
pub(crate) use decl_cron::NO_APP_SCOPE;
pub use dispatch::DispatchWake;
use dispatch::{AllocationViewWake, DispatchChanges, DispatchWatches};
pub(crate) use jobs::LATE_OCCURRENCE_MS;
pub use jobs::{manual_run_id, manual_run_prefix};
pub(crate) use read::CellView;
pub use read::DeadLetterRow;

use crate::Result;
use crate::error::{Error, ErrorCode};
use crate::types::*;
use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicI64, Ordering};
use std::sync::{Arc, Mutex, MutexGuard};
use tokio::sync::watch;

/// Validates and applies one committed entry inside `tx`, writes `applied.log_idx = log_idx`,
/// and returns the deterministic response. Never reads a clock or the environment: every
/// time comes from `entry.at`. A rejected command returns `Err` and leaves `tx` with only the
/// `applied` update. Idempotency: if `entry.idempotency` names a stored key with the same
/// request hash, returns `Outcome::Replayed`; a different hash is `conflict`; otherwise the
/// response is stored with the key.
///
/// An `Err` with code `unavailable` is a local storage fault, never a rejection: the caller
/// ([`StateStore::apply_entries`]) rolls the transaction back and fails the batch.
pub fn apply(tx: &rusqlite::Transaction<'_>, log_idx: LogIndex, entry: &Entry) -> Response {
    apply_with_raft_position(tx, log_idx, 0, None, entry)
}

fn apply_with_raft_position(
    tx: &rusqlite::Transaction<'_>,
    log_idx: LogIndex,
    term: u64,
    membership_idx: Option<LogIndex>,
    entry: &Entry,
) -> Response {
    let response = apply::run(tx, log_idx, term, membership_idx, entry);
    if let Err(e) = write_applied(tx, log_idx) {
        return Err(e);
    }
    response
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

fn guarded_scale_active(c: &rusqlite::Connection) -> Result<bool> {
    Ok(c.query_row(
        "SELECT EXISTS(SELECT 1 FROM state_meta WHERE key = 'guarded_scale')",
        [],
        |r| r.get(0),
    )?)
}

const CONDITIONAL_DELETE: &str = "conditional_delete";

fn lock(m: &Mutex<rusqlite::Connection>) -> Result<MutexGuard<'_, rusqlite::Connection>> {
    m.lock()
        .map_err(|_| Error::internal("state.db connection lock poisoned"))
}

fn open_conn(path: &Path) -> Result<rusqlite::Connection> {
    let conn = rusqlite::Connection::open(path)?;
    conn.execute_batch(schema::PRAGMAS)?;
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
    webhook_protocol: Arc<AtomicBool>,
    cron_replay: Arc<AtomicBool>,
    guarded_scale: Arc<AtomicBool>,
    conditional_delete: Arc<AtomicBool>,
    lifecycle_events: Arc<AtomicBool>,
    machine_suspicion: Arc<AtomicBool>,
    worker_receipts: Arc<AtomicBool>,
    route_receipts: Arc<AtomicBool>,
    volume_receipts: Arc<AtomicBool>,
    machine_idle: Arc<AtomicBool>,
    job_volume_receipts: Arc<AtomicBool>,
    pod_restarts: Arc<AtomicBool>,
    cell_drain: Arc<AtomicBool>,
    cell_transitions: Arc<AtomicBool>,
    scoped_roles: Arc<AtomicBool>,
    pagination_epoch: Arc<AtomicI64>,
    path: PathBuf,
}

impl StateStore {
    pub fn open(path: &Path) -> Result<StateStore> {
        let conn = open_conn(path)?;
        if let Some(found) = foreign_state_format(&conn, "main")? {
            return Err(Error::invalid(state_format_refusal(
                "state.db",
                found,
                "preserve the original directory and use the matching daemon",
            )));
        }
        conn.execute_batch(schema::STATE_DB)?;
        mark_state_format(&conn)?;
        let applied = read_applied(&conn)?;
        let webhook_protocol = webhook::protocol_active(&conn)?;
        let cron_replay = jobs::cron_protocol(&conn)?.is_some();
        let guarded_scale = guarded_scale_active(&conn)?;
        let conditional_delete = db::meta_get(&conn, CONDITIONAL_DELETE)? == 1;
        let lifecycle_events = lifecycle::active(&conn)?;
        let machine_suspicion = suspicion::active(&conn)?;
        let worker_receipts = worker_receipts::active(&conn)?;
        let route_receipts = route_receipts::active(&conn)?;
        let volume_receipts = volume_receipts::active(&conn)?;
        let machine_idle = idle_episodes::active(&conn)?;
        let job_volume_receipts = job_mounts::active(&conn)?;
        let pod_restarts = restart_receipts::active(&conn)?;
        let cell_drain = cells::active(&conn)?;
        let cell_transitions = cells::transitions_active(&conn)?;
        let scoped_roles = db::scoped_roles_active(&conn)?;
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
            webhook_protocol: Arc::new(AtomicBool::new(webhook_protocol)),
            cron_replay: Arc::new(AtomicBool::new(cron_replay)),
            guarded_scale: Arc::new(AtomicBool::new(guarded_scale)),
            conditional_delete: Arc::new(AtomicBool::new(conditional_delete)),
            lifecycle_events: Arc::new(AtomicBool::new(lifecycle_events)),
            machine_suspicion: Arc::new(AtomicBool::new(machine_suspicion)),
            worker_receipts: Arc::new(AtomicBool::new(worker_receipts)),
            route_receipts: Arc::new(AtomicBool::new(route_receipts)),
            volume_receipts: Arc::new(AtomicBool::new(volume_receipts)),
            machine_idle: Arc::new(AtomicBool::new(machine_idle)),
            job_volume_receipts: Arc::new(AtomicBool::new(job_volume_receipts)),
            pod_restarts: Arc::new(AtomicBool::new(pod_restarts)),
            cell_drain: Arc::new(AtomicBool::new(cell_drain)),
            cell_transitions: Arc::new(AtomicBool::new(cell_transitions)),
            scoped_roles: Arc::new(AtomicBool::new(scoped_roles)),
            pagination_epoch: Arc::new(AtomicI64::new(pagination_epoch)),
            path: path.to_path_buf(),
        })
    }

    /// Applies a batch of committed entries, one transaction each, and publishes the new
    /// applied index to every [`StateReader::changes`] receiver. An entry at or below the
    /// applied index is skipped (answered `Ignored`). A storage fault stops the batch with
    /// `Err`: the entries before it stay applied, the failing one is rolled back.
    pub fn apply_entries(&self, entries: &[(LogIndex, Entry)]) -> Result<Vec<Response>> {
        self.apply_batch(entries.iter().map(|(idx, entry)| (*idx, 0, None, entry)))
    }

    /// Apply committed entries using their original Raft positions.
    pub fn apply_raft_entries(&self, entries: &[RaftApplyEntry]) -> Result<Vec<Response>> {
        self.apply_batch(
            entries
                .iter()
                .map(|entry| (entry.idx, entry.term, entry.membership_idx, &entry.entry)),
        )
    }

    fn apply_batch<'a>(
        &self,
        entries: impl ExactSizeIterator<Item = (LogIndex, u64, Option<LogIndex>, &'a Entry)>,
    ) -> Result<Vec<Response>> {
        let mut out = Vec::with_capacity(entries.len());
        let mut result = Ok(());
        let mut changes = DispatchChanges::default();
        {
            let mut conn = lock(&self.conn)?;
            for (idx, term, membership_idx, entry) in entries {
                match apply_one(&mut conn, idx, term, membership_idx, Some(entry), &[]) {
                    Ok(r) => {
                        if let Some(response) = &r {
                            changes.include(&conn, idx, &entry.command, response);
                        }
                        if !self.scoped_roles_active()
                            && matches!(
                                &entry.command,
                                Command::PutToken {
                                    scoped_role: Some(_),
                                    ..
                                }
                            )
                            && r.as_ref().is_some_and(Result::is_ok)
                        {
                            self.scoped_roles
                                .store(db::scoped_roles_active(&conn)?, Ordering::Release);
                        }
                        out.push(r.unwrap_or(Ok(Outcome::Ignored)));
                    }
                    Err(e) => {
                        result = Err(e);
                        break;
                    }
                }
            }
        }
        self.publish()?;
        self.dispatch.notify(changes);
        result.map(|_| out)
    }

    /// For the Raft state machine: applies `entry` (None for a blank or membership entry) and
    /// writes `meta` (for example `last_applied`, `membership`) into `raft_meta` in the same
    /// transaction as `applied.log_idx`, then publishes. Returns the entry's response.
    pub fn apply_raft_entry(
        &self,
        log_idx: LogIndex,
        entry: Option<&Entry>,
        meta: &[(&str, Vec<u8>)],
    ) -> Result<Option<Response>> {
        let mut changes = DispatchChanges::default();
        let r = {
            let mut conn = lock(&self.conn)?;
            let r = apply_one(&mut conn, log_idx, 0, None, entry, meta)?;
            if let (Some(entry), Some(response)) = (entry, &r) {
                changes.include(&conn, log_idx, &entry.command, response);
            }
            r
        };
        self.publish()?;
        self.dispatch.notify(changes);
        Ok(r)
    }

    /// Records the Raft voter set (machine ids) and OpenRaft's membership blob at `log_idx`.
    /// The capacity rule reads the voters (a voter is never a scale-down candidate).
    pub fn record_membership(
        &self,
        log_idx: LogIndex,
        voters: &[MachineId],
        blob: &[u8],
    ) -> Result<()> {
        let voters = serde_json::to_vec(voters)?;
        self.apply_raft_entry(
            log_idx,
            None,
            &[("voters", voters), ("membership", blob.to_vec())],
        )?;
        Ok(())
    }

    fn publish(&self) -> Result<()> {
        let idx = {
            let conn = lock(&self.conn)?;
            self.webhook_protocol
                .store(webhook::protocol_active(&conn)?, Ordering::Release);
            if !self.cron_replay_active() {
                self.cron_replay
                    .store(jobs::cron_protocol(&conn)?.is_some(), Ordering::Release);
            }
            if !self.guarded_scale_active() {
                self.guarded_scale
                    .store(guarded_scale_active(&conn)?, Ordering::Release);
            }
            if !self.conditional_delete_active() {
                self.conditional_delete.store(
                    db::meta_get(&conn, CONDITIONAL_DELETE)? == 1,
                    Ordering::Release,
                );
            }
            if !self.lifecycle_events_active() {
                self.lifecycle_events
                    .store(lifecycle::active(&conn)?, Ordering::Release);
            }
            if !self.machine_suspicion_active() {
                self.machine_suspicion
                    .store(suspicion::active(&conn)?, Ordering::Release);
            }
            if !self.worker_receipts_active() {
                self.worker_receipts
                    .store(worker_receipts::active(&conn)?, Ordering::Release);
            }
            if !self.route_receipts_active() {
                self.route_receipts
                    .store(route_receipts::active(&conn)?, Ordering::Release);
            }
            if !self.volume_receipts_active() {
                self.volume_receipts
                    .store(volume_receipts::active(&conn)?, Ordering::Release);
            }
            if !self.machine_idle_active() {
                self.machine_idle
                    .store(idle_episodes::active(&conn)?, Ordering::Release);
            }
            if !self.job_volume_receipts_active() {
                self.job_volume_receipts
                    .store(job_mounts::active(&conn)?, Ordering::Release);
            }
            if !self.pod_restarts_active() {
                self.pod_restarts
                    .store(restart_receipts::active(&conn)?, Ordering::Release);
            }
            if !self.cell_drain_active() {
                self.cell_drain
                    .store(cells::active(&conn)?, Ordering::Release);
            }
            if !self.cell_transitions_active() {
                self.cell_transitions
                    .store(cells::transitions_active(&conn)?, Ordering::Release);
            }
            read_applied(&conn)?
        };
        self.applied.send_replace(idx);
        Ok(())
    }

    pub(crate) fn cron_replay_active(&self) -> bool {
        self.cron_replay.load(Ordering::Acquire)
    }

    pub(crate) fn guarded_scale_active(&self) -> bool {
        self.guarded_scale.load(Ordering::Acquire)
    }

    pub(crate) fn conditional_delete_active(&self) -> bool {
        self.conditional_delete.load(Ordering::Acquire)
    }

    pub(crate) fn lifecycle_events_active(&self) -> bool {
        self.lifecycle_events.load(Ordering::Acquire)
    }

    pub(crate) fn machine_suspicion_active(&self) -> bool {
        self.machine_suspicion.load(Ordering::Acquire)
    }

    pub(crate) fn worker_receipts_active(&self) -> bool {
        self.worker_receipts.load(Ordering::Acquire)
    }

    pub(crate) fn route_receipts_active(&self) -> bool {
        self.route_receipts.load(Ordering::Acquire)
    }

    pub(crate) fn volume_receipts_active(&self) -> bool {
        self.volume_receipts.load(Ordering::Acquire)
    }

    pub(crate) fn machine_idle_active(&self) -> bool {
        self.machine_idle.load(Ordering::Acquire)
    }

    pub(crate) fn job_volume_receipts_active(&self) -> bool {
        self.job_volume_receipts.load(Ordering::Acquire)
    }

    pub(crate) fn pod_restarts_active(&self) -> bool {
        self.pod_restarts.load(Ordering::Acquire)
    }

    pub(crate) fn cell_drain_active(&self) -> bool {
        self.cell_drain.load(Ordering::Acquire)
    }

    pub(crate) fn cell_transitions_active(&self) -> bool {
        self.cell_transitions.load(Ordering::Acquire)
    }

    pub(crate) fn scoped_roles_active(&self) -> bool {
        self.scoped_roles.load(Ordering::Acquire)
    }

    pub(crate) fn pagination_epoch(&self) -> i64 {
        self.pagination_epoch.load(Ordering::Acquire)
    }

    pub(crate) fn webhook_protocol_active(&self) -> bool {
        self.webhook_protocol.load(Ordering::Acquire)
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
    /// then publishes the snapshot's applied index.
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
            let r = copy_from_snap(&mut conn);
            let detach = conn.execute_batch("DETACH DATABASE snap");
            r?;
            detach?;
            self.pagination_epoch.store(
                db::meta_get(&conn, "admin_pagination_epoch")?,
                Ordering::Release,
            );
            self.scoped_roles
                .store(db::scoped_roles_active(&conn)?, Ordering::Release);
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
            applied: self.applied.subscribe(),
            dispatch: self.dispatch.clone(),
        }
    }

    /// The expiry announcements the leader would propose at `now`: for each stored certificate,
    /// the smallest threshold of 30, 14, 7, 1 and 0 days it has reached and not announced.
    pub fn due_certificate_expiries(&self, now: Millis) -> Result<Vec<Command>> {
        self.reader().due_certificate_expiries(now)
    }
}

fn apply_one(
    conn: &mut rusqlite::Connection,
    log_idx: LogIndex,
    term: u64,
    membership_idx: Option<LogIndex>,
    entry: Option<&Entry>,
    meta: &[(&str, Vec<u8>)],
) -> Result<Option<Response>> {
    // A deployment preview on the reader connection is a rollback-only writer.
    // Reserve the writer before reading the cursor. A deferred read-to-write
    // upgrade can fail immediately with SQLITE_BUSY even with a busy timeout.
    let tx = conn.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
    if log_idx <= read_applied(&tx)? && log_idx != 0 {
        return Ok(None);
    }
    let response = match entry {
        Some(e) => Some(apply_with_raft_position(
            &tx,
            log_idx,
            term,
            membership_idx,
            e,
        )),
        None => {
            write_applied(&tx, log_idx)?;
            None
        }
    };
    if let Some(Err(e)) = &response {
        if e.code == ErrorCode::Unavailable {
            tracing::error!(log_idx, error = %e, "state.db fault while applying an entry");
            return Err(e.clone());
        }
    }
    if entry.is_some_and(|entry| matches!(entry.command, Command::ScalePodBounded { .. })) {
        tx.execute(
            "INSERT OR IGNORE INTO state_meta (key, value) VALUES ('guarded_scale', 1)",
            [],
        )?;
    }
    if entry.is_some_and(|entry| matches!(entry.command, Command::DeleteResourceIfMatch { .. })) {
        tx.execute(
            "INSERT OR IGNORE INTO state_meta (key, value) VALUES (?1, 1)",
            [CONDITIONAL_DELETE],
        )?;
    }
    for (k, v) in meta {
        tx.execute(
            "INSERT INTO raft_meta (key, value) VALUES (?1, ?2)
             ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            rusqlite::params![k, v],
        )?;
    }
    tx.commit()?;
    Ok(response)
}

/// (1.1.0, change-map 2.8) `state_meta.state_format` of the state database this build writes and
/// reads; also the format of a backup (`cluster::backup_file`) and of a data directory
/// (`cluster::keys::DATA_FORMAT`). nca 1.0.0 wrote no mark: its state is format 1. Format 2 is
/// nca 1.1, format 3 nca 1.2.0 to 1.2.2, format 4 (1.2.3: the usage tables of `UsageWebhook`)
/// this build. Raised whenever an on-disk format changes: no earlier state is read.
pub const STATE_FORMAT: i64 = 4;
const STATE_FORMAT_KEY: &str = "state_format";

/// The state format of the database `schema` (`main` or `snap`, of `conn`) when it holds a
/// cluster this build cannot read: machines but no [`STATE_FORMAT`] mark. `None` when it is of
/// this format or holds no cluster yet (a new database).
pub(crate) fn foreign_state_format(
    conn: &rusqlite::Connection,
    schema: &str,
) -> Result<Option<i64>> {
    let table = |name: &str| -> Result<bool> {
        Ok(conn.query_row(
            &format!(
                "SELECT EXISTS(SELECT 1 FROM {schema}.sqlite_master WHERE type = 'table' AND name = ?1)"
            ),
            [name],
            |r| r.get(0),
        )?)
    };
    if !table("machine")? {
        return Ok(None);
    }
    let machines: bool = conn.query_row(
        &format!("SELECT EXISTS(SELECT 1 FROM {schema}.machine)"),
        [],
        |r| r.get(0),
    )?;
    let format: i64 = if table("state_meta")? {
        conn.query_row(
            &format!("SELECT COALESCE((SELECT value FROM {schema}.state_meta WHERE key = ?1), 1)"),
            [STATE_FORMAT_KEY],
            |r| r.get(0),
        )?
    } else {
        1
    };
    Ok((machines && format != STATE_FORMAT).then_some(format))
}

/// The refusal of state in format `found` (DECISIONS 22: no backwards compatibility).
/// `what` names it ("state.db", "this backup"); `remedy` says what to do instead.
pub(crate) fn state_format_refusal(what: &str, found: i64, remedy: &str) -> String {
    let writer = match found {
        3 => "nca 1.2.0 to 1.2.2",
        2 => "nca 1.1",
        f if f < STATE_FORMAT => "nca 1.0.0",
        _ => "a later nca",
    };
    format!(
        "{what} holds state format {found} (written by {writer}); nca {} reads state format \
         {STATE_FORMAT} only and requires offline conversion: {remedy}",
        crate::VERSION
    )
}

/// Refuses a database of another format, then marks this one as format 3.
fn mark_state_format(conn: &rusqlite::Connection) -> Result<()> {
    if let Some(found) = foreign_state_format(conn, "main")? {
        return Err(Error::invalid(state_format_refusal(
            "state.db",
            found,
            "preserve the source directory and use the matching daemon or an offline converted copy",
        )));
    }
    conn.execute(
        "INSERT OR IGNORE INTO state_meta (key, value) VALUES (?1, ?2)",
        rusqlite::params![STATE_FORMAT_KEY, STATE_FORMAT],
    )?;
    Ok(())
}

fn copy_from_snap(conn: &mut rusqlite::Connection) -> Result<()> {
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
    if guarded_scale_active(&tx)?
        && !tx.query_row(
            "SELECT EXISTS(SELECT 1 FROM snap.state_meta WHERE key = 'guarded_scale')",
            [],
            |r| r.get::<_, bool>(0),
        )?
    {
        return Err(Error::unavailable("snapshot predates active guarded scale"));
    }
    let conditional_delete = tx.query_row(
        "SELECT COALESCE((SELECT value FROM snap.state_meta WHERE key = ?1), 0)",
        [CONDITIONAL_DELETE],
        |r| r.get::<_, i64>(0),
    )?;
    if !matches!(conditional_delete, 0 | 1)
        || conditional_delete == 0 && db::meta_get(&tx, CONDITIONAL_DELETE)? == 1
    {
        return Err(Error::unavailable(
            "incompatible snapshot conditional delete protocol",
        ));
    }
    let lifecycle_version = tx.query_row(
        "SELECT COALESCE((SELECT value FROM snap.state_meta WHERE key = 'lifecycle_events'), 0)",
        [],
        |r| r.get::<_, i64>(0),
    )?;
    if !matches!(lifecycle_version, 0 | 1) || lifecycle_version == 0 && lifecycle::active(&tx)? {
        return Err(Error::unavailable(
            "incompatible snapshot lifecycle event protocol",
        ));
    }
    if lifecycle_version == 1
        && tx.query_row(
            "SELECT COUNT(*) FROM snap.sqlite_master WHERE type = 'table'
             AND name IN ('lifecycle_app', 'lifecycle_revision', 'lifecycle_target')",
            [],
            |r| r.get::<_, i64>(0),
        )? != 3
    {
        return Err(Error::unavailable(
            "snapshot lacks active lifecycle event state",
        ));
    }
    suspicion::validate_snapshot(&tx)?;
    worker_receipts::validate_snapshot(&tx)?;
    route_receipts::validate_snapshot(&tx)?;
    volume_receipts::validate_snapshot(&tx)?;
    idle_episodes::validate_snapshot(&tx)?;
    job_mounts::validate_snapshot(&tx)?;
    restart_receipts::validate_snapshot(&tx)?;
    cells::validate_snapshot(&tx)?;
    let scoped_roles = tx.query_row(
        "SELECT COALESCE((SELECT value FROM snap.state_meta WHERE key = ?1), 0)",
        [db::SCOPED_ROLE_PROTOCOL],
        |r| r.get::<_, i64>(0),
    )?;
    if !matches!(scoped_roles, 0 | 1) || (scoped_roles == 0 && db::scoped_roles_active(&tx)?) {
        return Err(Error::unavailable(
            "incompatible snapshot scoped role protocol",
        ));
    }
    let version = tx.query_row(
        "SELECT COALESCE((SELECT value FROM snap.state_meta WHERE key = 'webhook_protocol'), 0)",
        [],
        |r| r.get::<_, i64>(0),
    )?;
    if !matches!(version, 0 | 1) || (version == 0 && webhook::protocol_active(&tx)?) {
        return Err(Error::unavailable(format!(
            "incompatible snapshot webhook protocol {version}"
        )));
    }
    if jobs::cron_protocol(&tx)?.is_some() {
        let has_protocol: bool = tx.query_row(
            "SELECT EXISTS(SELECT 1 FROM snap.sqlite_master WHERE type = 'table' AND name = 'cron_protocol')",
            [], |r| r.get(0),
        )?;
        let active = has_protocol
            && tx.query_row(
                "SELECT EXISTS(SELECT 1 FROM snap.cron_protocol WHERE id = 1)",
                [],
                |r| r.get(0),
            )?;
        if !active {
            return Err(Error::unavailable(
                "snapshot predates active cron replay protocol",
            ));
        }
    }
    let tables: Vec<String> = {
        let mut st = tx.prepare(
            "SELECT name FROM main.sqlite_master WHERE type = 'table'
             AND name NOT LIKE 'sqlite_%' AND name IN
             (SELECT name FROM snap.sqlite_master WHERE type = 'table')",
        )?;
        let rows = st.query_map([], |r| r.get::<_, String>(0))?;
        rows.collect::<rusqlite::Result<Vec<_>>>()?
    };
    let main_tables: Vec<String> = {
        let mut st = tx.prepare(
            "SELECT name FROM main.sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'",
        )?;
        let rows = st.query_map([], |r| r.get::<_, String>(0))?;
        rows.collect::<rusqlite::Result<Vec<_>>>()?
    };
    for t in &main_tables {
        // Table names come from sqlite_master, not from input; quoted anyway.
        tx.execute_batch(&format!("DELETE FROM main.\"{t}\""))?;
    }
    for t in &tables {
        tx.execute_batch(&format!(
            "INSERT INTO main.\"{t}\" SELECT * FROM snap.\"{t}\""
        ))?;
    }
    mark_state_format(&tx)?;
    tx.commit()?;
    Ok(())
}

/// Read-only handle to `state.db` on a voter or standby. Cheap to clone. Reads are of the
/// local applied state; call `RaftHandle::read_barrier` first when linearizability matters.
#[derive(Clone)]
pub struct StateReader {
    pub(crate) conn: Arc<Mutex<rusqlite::Connection>>,
    membership_conn: Arc<Mutex<rusqlite::Connection>>,
    applied: watch::Receiver<LogIndex>,
    dispatch: Arc<DispatchWatches>,
}

/// One keyset page of inputs for the leader's ordered cron sweep.
#[derive(Clone, Debug)]
pub struct CronSweepPage {
    pub after: Option<CronSweepKey>,
    pub next_after: Option<CronSweepKey>,
    pub crons: Vec<CronSweepItem>,
}

#[derive(Clone, Debug)]
pub struct CronSweepItem {
    pub key: CronSweepKey,
    pub cron: Cron,
    pub fence: CronFence,
    pub eligible: bool,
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
pub struct RevisionRow {
    pub id: u64,
    pub blueprint: Blueprint,
    pub created_at: Millis,
}

#[derive(Clone, Debug, PartialEq, serde::Serialize, serde::Deserialize)]
pub struct TokenRow {
    pub id: TokenId,
    pub hash: Vec<u8>,
    pub role: String,
    pub expires_at: Option<Millis>,
    pub uses_left: Option<u32>,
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

#[derive(serde::Serialize)]
pub(crate) struct LatestJobRun {
    #[serde(flatten)]
    pub run: JobRunRow,
    pub job: String,
}

#[derive(Clone, Debug, PartialEq, serde::Serialize, serde::Deserialize)]
pub struct CronRow {
    /// `"app/name"`.
    pub cron: String,
    pub paused: bool,
    /// Resume cursor; nothing at or before it fires.
    pub cursor: Millis,
    /// Newest recorded occurrence, if any, and its run (`None`: skipped).
    pub last_occurrence: Option<(Millis, Option<JobRunId>)>,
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

    pub(crate) fn allocation_view_changes(&self, machine: MachineId) -> Arc<AllocationViewWake> {
        self.dispatch.allocation_view(machine)
    }
}

/// A consistent copy of the state the leader-side cores decide on. Plain data; built by
/// [`StateReader::snapshot`], built by hand in tests.
#[derive(Clone, Debug, Default, PartialEq, serde::Serialize, serde::Deserialize)]
pub struct ClusterSnapshot {
    pub applied: LogIndex,
    pub settings: Option<ClusterSettings>,
    pub revision: u64,
    pub machines: Vec<MachineRecord>,
    pub allocations: Vec<AllocationRecord>,
    pub cells: Vec<Cell>,
    /// Apps without their children.
    pub apps: Vec<App>,
    /// (app, pod spec, generation).
    pub pods: Vec<(String, Pod, u64)>,
    pub volumes: Vec<(String, Volume)>,
    pub connections: Vec<Connection>,
    pub routes: Vec<(String, Route)>,
    pub jobs: Vec<(String, Job)>,
    pub crons: Vec<(String, Cron)>,
    pub cron_state: Vec<CronRow>,
    /// Job runs not in a terminal state, with their latest attempt.
    pub active_runs: Vec<ActiveRun>,
    /// Secret name -> version.
    pub secret_versions: BTreeMap<String, u64>,
    /// G14: (instance, machine) for every instance whose local persistent volume holds data
    /// on that machine; the instance is placed there only.
    pub volume_homes: Vec<(InstanceId, MachineId)>,
    // C: extend here
    // extend here: P6 (1.1.0) inputs of the scheduling rules (plan `cluster/app.md`).
    /// Machines that joined as controllers (they hold the handler reservation).
    #[serde(default)]
    pub controllers: std::collections::BTreeSet<MachineId>,
    /// What every controller holds back for handler runs (`machines::handler_reserve`).
    #[serde(default)]
    pub handler_reserve: Quantity,
    /// app -> image (as declared and as pinned) -> architectures the image supports
    /// (`[]`: any), from `app_decl.resolved_images` (`read::image_platforms_of`).
    #[serde(default)]
    pub image_platforms: BTreeMap<String, BTreeMap<String, Vec<String>>>,
    // extend here: P7 (1.1.0) rule 3, data (`scheduler::volume_rule`).
    /// (app, volume, slot, zone) of every external persistent disk whose zone is known: the
    /// slot's pod runs only in that zone.
    #[serde(default)]
    pub volume_zones: Vec<(String, String, u32, String)>,
    /// (app, slot, why) of every volume that waits for its handler or failed (slot `None`: a
    /// shared volume): no machine makes its pods run, so they are no shortage
    /// (`volumes_v2::volume_waits`).
    #[serde(default)]
    pub volume_waits: Vec<(String, Option<u32>, String)>,
    /// (instance, machine, bytes, unmounted bytes): the declared size of the local persistent
    /// volumes each instance stores on its home machine (retained volumes of removed apps
    /// included), and the part of it the instance's pod does not mount now. All of it is
    /// reserved there while the instance has no allocation on that machine, the unmounted
    /// part while it has one.
    #[serde(default)]
    pub volume_home_disk: Vec<(InstanceId, MachineId, u64, u64)>,
    /// The machines with less than nothing available in some dimension (their host came back
    /// smaller), each with the slots whose volumes it holds (`machines::overcommitted`). They
    /// get no new pod; one of these slots lives there, and comes back when it fits.
    #[serde(default)]
    pub overcommitted: BTreeMap<MachineId, std::collections::BTreeSet<InstanceId>>,
    // extend here: decision 56 (1.1.0) the leader's liveness view (`machines::liveness`),
    // leader memory, never committed; empty on any other node.
    /// Machines the leader's failure detection suspects, or has not heard from within one
    /// failure-detection period: they get no new placement (what runs there stays).
    #[serde(default)]
    pub not_alive: std::collections::BTreeSet<MachineId>,
    /// The part of `not_alive` failure detection suspects (SWIM suspect or dead, or a Raft
    /// member that stopped acknowledging the leader).
    #[serde(default)]
    pub suspected: std::collections::BTreeSet<MachineId>,
    /// (1.2.3) Label quotas, the labels of the workloads they bound and what each group holds
    /// (`quota::QuotaBook`); empty when no quota exists.
    #[serde(default)]
    pub quotas: quota::QuotaBook,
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
    /// (1.1.0, COR-217) What a run of a cron of the public API took from its cron when it was
    /// created; every attempt runs it. `None` for other runs (they run the job row).
    #[serde(default)]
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
    /// Architectures the pinned image supports (`[]`: any).
    #[serde(default)]
    pub architectures: Vec<String>,
    /// Environment variable -> secret name.
    #[serde(default)]
    pub secrets: BTreeMap<String, String>,
}
