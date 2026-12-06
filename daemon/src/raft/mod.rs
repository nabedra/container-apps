//! Owner: A. Plan: Decisions ("Consensus"), Architecture ("Voters", "Writes"), Protocol rules
//! ("Time", "Voters"). Reference code: nabedra-database `server/src/cache/cluster/controller/
//! {log,machine,network}.rs` (see the phase 2 research notes for the 0.10 signatures).
//!
//! OpenRaft 0.10 over `raft.db` (log store) and [`crate::state::StateStore`] (state machine),
//! peer RPC over the TLS peer API (`POST /peer/v1/raft`, mounted by `api`). Voters only hold
//! the log: one voter until three machines are enrolled, then three, plus up to two learners.
//!
//! Everyone else proposes through [`RaftHandle::propose`]: it stamps `at` on the leader and
//! forwards from a follower, so callers never deal with leadership.

use crate::Result;
use crate::types::*;
use std::net::SocketAddr;
use std::sync::Arc;
use tokio::sync::watch;

// Same runtime choice as the sibling: named so a simulation runtime can replace it later.
#[allow(deprecated)]
pub type Runtime = openraft::impls::TokioRuntime;

// OpenRaft type configuration: the app data is a whole `Entry`, the response the
// deterministic `Response` of `state::apply`.
openraft::declare_raft_types!(
    pub TypeConfig:
        D = Entry,
        R = Response,
        NodeId = u64,
        Node = openraft::BasicNode,
        AsyncRuntime = Runtime,
);

// A: `pub type Raft = openraft::Raft<TypeConfig, StateMachine>;` once StateMachine
// implements `RaftStateMachine<TypeConfig>`.

/// OpenRaft state machine adapter over [`crate::state::StateStore`]. Implements
/// `RaftStateMachine` and `RaftSnapshotBuilder` (snapshots are `VACUUM INTO` files).
#[derive(Clone)]
pub struct StateMachine {
    pub store: crate::state::StateStore,
}

/// OpenRaft log store over `raft.db` (`log`, `meta`). Implements `RaftLogStorage` and
/// `RaftLogReader`; `append` calls `IOFlushed::io_completed` on every path.
#[derive(Clone)]
pub struct LogStore {
    pub(crate) conn: Arc<std::sync::Mutex<rusqlite::Connection>>,
}

/// Who leads, as this node sees it.
#[derive(Clone, Debug, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct LeaderInfo {
    pub id: MachineId,
    /// Peer/admin endpoint to forward to.
    pub addr: SocketAddr,
    pub term: u64,
    /// True when this node is the leader.
    pub is_self: bool,
}

/// Current Raft membership.
#[derive(Clone, Debug, Default, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct Membership {
    pub voters: Vec<MachineId>,
    pub learners: Vec<MachineId>,
}

/// Handle used by every other module. Cheap to clone.
#[derive(Clone)]
pub struct RaftHandle {
    inner: Arc<RaftInner>,
}

struct RaftInner {
    // A: the openraft::Raft instance, the peer client pool, the config.
}

impl RaftHandle {
    /// Opens `raft.db`, builds the state machine over `store` and starts OpenRaft.
    /// `initialize` is true only for `nca init` (single voter, itself).
    pub async fn start(
        cfg: Arc<crate::NodeConfig>,
        id: MachineId,
        tls: crate::auth::PeerTls,
        store: crate::state::StateStore,
        initialize: bool,
    ) -> Result<RaftHandle> {
        todo!("A")
    }

    /// Proposes a command and waits until it is committed and applied. On the leader, stamps
    /// `Entry.at` with its clock; on a follower, forwards the command to the leader over the
    /// peer API. Errors: `unavailable` (no leader, retry), `unknown_outcome` (sent, result
    /// not known: the caller must not assume either way). A command `apply` rejects comes
    /// back as `Ok(Err(..))`.
    pub async fn propose(
        &self,
        command: Command,
        idempotency: Option<IdempotencyKey>,
    ) -> Result<Response> {
        todo!("A")
    }

    /// Leader-only: proposes an entry whose `at` the caller (a leader task) already stamped.
    /// Fails `unavailable` if this node is not the leader of `term`.
    pub async fn propose_as_leader(&self, term: u64, entry: Entry) -> Result<Response> {
        todo!("A")
    }

    pub fn leader(&self) -> Option<LeaderInfo> {
        todo!("A")
    }

    /// Changes on every leader or term change. The leader tasks runner watches it.
    pub fn leader_watch(&self) -> watch::Receiver<Option<LeaderInfo>> {
        todo!("A")
    }

    /// Linearizable read barrier (ReadIndex) before serving a read from `StateReader`.
    pub async fn read_barrier(&self) -> Result<()> {
        todo!("A")
    }

    pub fn membership(&self) -> Membership {
        todo!("A")
    }

    /// Adds a standby (learner) and starts replicating to it.
    pub async fn add_learner(&self, id: MachineId, addr: SocketAddr) -> Result<()> {
        todo!("A")
    }

    /// "Caught up" (rule "Voters"): the learner's matched index is within
    /// `cfg.raft_catch_up_lag` of the leader's last log index and it acknowledged within
    /// `cfg.raft_catch_up_window`. Leader only; false elsewhere.
    pub fn is_caught_up(&self, id: MachineId) -> bool {
        todo!("A")
    }

    /// Promotes a caught-up learner to voter; `conflict` if it is not caught up.
    pub async fn promote(&self, id: MachineId) -> Result<()> {
        todo!("A")
    }

    /// Removes a voter or learner from the membership (needs a quorum of the remaining
    /// voters). Used by leave, after a standby replaced the voter.
    pub async fn remove(&self, id: MachineId) -> Result<()> {
        todo!("A")
    }

    /// Inbound peer RPC (`POST /peer/v1/raft`), from an authenticated cluster certificate.
    /// The body is one JSON envelope (append, vote, snapshot), as in the sibling.
    pub async fn handle_rpc(&self, from: MachineId, body: bytes::Bytes) -> Result<bytes::Bytes> {
        todo!("A")
    }

    /// Inbound forwarded proposal (`POST /peer/v1/propose`) from a follower.
    pub async fn handle_forward(
        &self,
        entry_command: Command,
        idempotency: Option<IdempotencyKey>,
    ) -> Result<Response> {
        todo!("A")
    }

    pub async fn shutdown(&self) -> Result<()> {
        todo!("A")
    }
}
