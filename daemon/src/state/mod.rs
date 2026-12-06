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

use crate::Result;
use crate::types::*;
use std::collections::BTreeMap;
use std::path::Path;
use std::sync::{Arc, Mutex};
use tokio::sync::watch;

/// Validates and applies one committed entry inside `tx`, writes `applied.log_idx = log_idx`,
/// and returns the deterministic response. Never reads a clock or the environment: every
/// time comes from `entry.at`. A rejected command returns `Err` and leaves `tx` with only the
/// `applied` update. Idempotency: if `entry.idempotency` names a stored key with the same
/// request hash, returns `Outcome::Replayed`; a different hash is `conflict`; otherwise the
/// response is stored with the key.
pub fn apply(tx: &rusqlite::Transaction<'_>, log_idx: LogIndex, entry: &Entry) -> Response {
    todo!("A: apply")
}

/// The state machine's store, owned by the Raft state machine (A). Opens `state.db` with
/// [`schema::PRAGMAS`] and [`schema::STATE_DB`].
#[derive(Clone)]
pub struct StateStore {
    pub(crate) conn: Arc<Mutex<rusqlite::Connection>>,
    applied: Arc<watch::Sender<LogIndex>>,
}

impl StateStore {
    pub fn open(path: &Path) -> Result<StateStore> {
        todo!("A")
    }
    /// Applies a batch of committed entries, one transaction each, and publishes the new
    /// applied index to every [`StateReader::changes`] receiver.
    pub fn apply_entries(&self, entries: &[(LogIndex, Entry)]) -> Result<Vec<Response>> {
        todo!("A")
    }
    /// `VACUUM INTO path`: snapshots and `nca cluster backup`.
    pub fn vacuum_into(&self, path: &Path) -> Result<()> {
        todo!("A")
    }
    /// Replaces the database with a snapshot or a restore file.
    pub fn install(&self, path: &Path) -> Result<()> {
        todo!("A")
    }
    pub fn reader(&self) -> StateReader {
        todo!("A")
    }
}

/// Read-only handle to `state.db` on a voter or standby. Cheap to clone. Reads are of the
/// local applied state; call `RaftHandle::read_barrier` first when linearizability matters.
#[derive(Clone)]
pub struct StateReader {
    pub(crate) conn: Arc<Mutex<rusqlite::Connection>>,
    applied: watch::Receiver<LogIndex>,
}

/// A stored resource row.
#[derive(Clone, Debug, PartialEq, serde::Serialize, serde::Deserialize)]
pub struct ResourceRow {
    pub kind: Kind,
    pub app: Option<String>,
    pub name: String,
    pub spec: serde_json::Value,
    pub generation: u64,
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
    /// Last applied log index.
    pub fn applied(&self) -> LogIndex {
        *self.applied.borrow()
    }
    /// Fires after every applied batch; long-polls (view, event watch) wait on it.
    pub fn changes(&self) -> watch::Receiver<LogIndex> {
        self.applied.clone()
    }
    /// Everything the I/O-free cores need, read in one transaction.
    pub fn snapshot(&self) -> Result<ClusterSnapshot> {
        todo!("A")
    }

    pub fn settings(&self) -> Result<Option<ClusterSettings>> {
        todo!("A")
    }
    pub fn machines(&self, page: &PageRequest) -> Result<Page<MachineRecord>> {
        todo!("A")
    }
    pub fn machine(&self, id: MachineId) -> Result<Option<MachineRecord>> {
        todo!("A")
    }
    pub fn machine_by_install_id(&self, install_id: uuid::Uuid) -> Result<Option<MachineRecord>> {
        todo!("A")
    }
    pub fn allocations(&self, page: &PageRequest) -> Result<Page<AllocationRecord>> {
        todo!("A")
    }
    pub fn allocations_of_machine(&self, id: MachineId) -> Result<Vec<AllocationRecord>> {
        todo!("A")
    }
    /// Allocations changed after `cursor` (view deltas cut by `changed_at`).
    pub fn allocations_changed_since(
        &self,
        id: MachineId,
        cursor: LogIndex,
    ) -> Result<Vec<AllocationRecord>> {
        todo!("A")
    }
    pub fn allocations_of_app(&self, app: &str) -> Result<Vec<AllocationRecord>> {
        todo!("A")
    }
    pub fn resource(
        &self,
        kind: Kind,
        app: Option<&str>,
        name: &str,
    ) -> Result<Option<ResourceRow>> {
        todo!("A")
    }
    pub fn resources(
        &self,
        kind: Kind,
        app: Option<&str>,
        page: &PageRequest,
    ) -> Result<Page<ResourceRow>> {
        todo!("A")
    }
    /// The current blueprint, reassembled from the resource rows.
    pub fn blueprint(&self) -> Result<(u64, Blueprint)> {
        todo!("A")
    }
    pub fn revisions(&self, page: &PageRequest) -> Result<Page<RevisionRow>> {
        todo!("A")
    }
    pub fn revision(&self, id: u64) -> Result<Option<RevisionRow>> {
        todo!("A")
    }
    pub fn token(&self, id: &TokenId) -> Result<Option<TokenRow>> {
        todo!("A")
    }
    pub fn tokens(&self, page: &PageRequest) -> Result<Page<TokenRow>> {
        todo!("A")
    }
    pub fn secret(&self, name: &str) -> Result<Option<SecretRow>> {
        todo!("A")
    }
    /// Names and versions only.
    pub fn secrets(&self, page: &PageRequest) -> Result<Page<(String, u64)>> {
        todo!("A")
    }
    pub fn idempotency(&self, key: &str) -> Result<Option<IdempotencyRow>> {
        todo!("A")
    }
    /// Events with `seq > cursor`, filtered by type. `not_found` if `cursor` is older than
    /// the oldest kept event (rule "Events and webhooks").
    pub fn events(&self, cursor: u64, types: &[String], limit: u32) -> Result<Vec<Event>> {
        todo!("A")
    }
    pub fn webhook_cursors(&self) -> Result<BTreeMap<String, u64>> {
        todo!("A")
    }
    pub fn job_runs(
        &self,
        app: &str,
        job: Option<&str>,
        page: &PageRequest,
    ) -> Result<Page<JobRunRow>> {
        todo!("A")
    }
    pub fn cron_occurrences(
        &self,
        cron: &str,
        page: &PageRequest,
    ) -> Result<Page<(Millis, Option<JobRunId>)>> {
        todo!("A")
    }
    // A: extend here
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
    pub machine_autoscaling: Vec<MachineAutoscaling>,
    /// Secret name -> version.
    pub secret_versions: BTreeMap<String, u64>,
    // C: extend here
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
}
