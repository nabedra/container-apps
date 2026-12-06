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
//!
//! Every enrolled machine runs a `RaftHandle`. On a plain member it is idle (not in the
//! membership, no log, never campaigns) until the voter task adds it as a learner, so a
//! member can become a standby without a restart.
//!
//! Wire contract with `api` (F): `POST /peer/v1/raft` passes the raw body to
//! [`RaftHandle::handle_rpc`] and returns its bytes as `application/json`; `POST
//! /peer/v1/propose` decodes `{command, idempotency}` and returns the `Response` of
//! [`RaftHandle::handle_forward`] serialised as is (`{"Ok": ..}` / `{"Err": ..}`), and an
//! `Err` of the call itself as the usual error body.

mod log;
mod net;
mod sm;

use crate::types::*;
use crate::{Error, ErrorCode, Result};
use openraft::async_runtime::watch::WatchReceiver;
use openraft::error::{ClientWriteError, RaftError};
use openraft::raft::ClientWriteResponse;
use openraft::{BasicNode, ChangeMembers, ReadPolicy};
use std::collections::{BTreeMap, BTreeSet};
use std::net::SocketAddr;
use std::sync::Arc;
use std::time::Duration;
use tokio::sync::watch;

pub use sm::{Snapshot, SnapshotBytes};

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

pub type Raft = openraft::Raft<TypeConfig, StateMachine>;

/// OpenRaft state machine adapter over [`crate::state::StateStore`]. Implements
/// `RaftStateMachine` and `RaftSnapshotBuilder` (snapshots are `VACUUM INTO` files).
#[derive(Clone)]
pub struct StateMachine {
    pub store: crate::state::StateStore,
    pub(crate) log: LogStore,
    pub(crate) dir: std::path::PathBuf,
    pub(crate) inner: Arc<tokio::sync::Mutex<sm::SmInner>>,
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
    raft: Raft,
    cfg: Arc<crate::NodeConfig>,
    me: u64,
    network: net::Network,
    store: crate::state::StateStore,
    leader_tx: watch::Sender<Option<LeaderInfo>>,
    /// Membership changes run one at a time and are re-checked against the effective
    /// configuration under this lock (Membership spec: commit-time re-check).
    membership_lock: tokio::sync::Mutex<()>,
    watcher: std::sync::Mutex<Option<tokio::task::JoinHandle<()>>>,
}

/// Message of the `unavailable` error that means "nothing was proposed: not the leader".
/// A forwarding follower relies on it to answer `unavailable` rather than `unknown_outcome`.
pub const NOT_LEADER: &str = "not the leader";

fn ms(d: Duration) -> u64 {
    u64::try_from(d.as_millis()).unwrap_or(u64::MAX).max(1)
}

type Metrics = openraft::RaftMetrics<TypeConfig>;

fn leader_from(m: &Metrics, me: u64) -> Option<LeaderInfo> {
    let id = m.current_leader?;
    let node = m.membership_config.membership().get_node(&id)?;
    let addr = node.addr.parse().ok()?;
    Some(LeaderInfo {
        id: MachineId(id),
        addr,
        term: m.current_term,
        is_self: id == me,
    })
}

fn membership_from(m: &Metrics) -> Membership {
    let mem = m.membership_config.membership();
    Membership {
        voters: mem.voter_ids().map(MachineId).collect(),
        learners: mem.non_write_voter_ids().map(MachineId).collect(),
    }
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
        std::fs::create_dir_all(&cfg.data_dir)?;
        let log = LogStore::open(&cfg.raft_db())?;
        let machine = StateMachine::open(store.clone(), log.clone(), cfg.data_dir.clone()).await?;
        let network = net::Network {
            me: id.0,
            tls: tls.client.clone(),
            bind: crate::api::client::listen_bind(cfg.listen),
            rpc_floor: cfg.election_timeout_min,
        };
        let config = openraft::Config {
            cluster_name: "nca".to_string(),
            heartbeat_interval: ms(cfg.raft_heartbeat),
            election_timeout_min: ms(cfg.election_timeout_min),
            election_timeout_max: ms(cfg.election_timeout_max),
            snapshot_policy: openraft::SnapshotPolicy::LogsSinceLast(
                cfg.snapshot_logs_since_last.max(1),
            ),
            max_in_snapshot_log_to_keep: 1_000,
            ..openraft::Config::default()
        }
        .validate()
        .map_err(|e| Error::invalid(format!("raft config: {e}")))?;
        let raft = Raft::new(id.0, Arc::new(config), network.clone(), log, machine)
            .await
            .map_err(|e| Error::internal(format!("raft start: {e}")))?;
        if initialize
            && !raft
                .is_initialized()
                .await
                .map_err(|e| Error::internal(format!("raft: {e}")))?
        {
            let addr = cfg
                .advertise
                .ok_or_else(|| Error::invalid("init needs an advertise address"))?;
            let mut members = BTreeMap::new();
            members.insert(id.0, BasicNode::new(addr));
            raft.initialize(members)
                .await
                .map_err(|e| Error::internal(format!("raft initialize: {e}")))?;
        }
        let (leader_tx, _) = watch::channel(None);
        let inner = Arc::new(RaftInner {
            raft,
            cfg,
            me: id.0,
            network,
            store,
            leader_tx,
            membership_lock: tokio::sync::Mutex::new(()),
            watcher: std::sync::Mutex::new(None),
        });
        let watcher = tokio::spawn(watch_metrics(Arc::downgrade(&inner)));
        if let Ok(mut w) = inner.watcher.lock() {
            *w = Some(watcher);
        }
        Ok(RaftHandle { inner })
    }

    pub fn me(&self) -> MachineId {
        MachineId(self.inner.me)
    }

    fn metrics(&self) -> Metrics {
        self.inner.raft.metrics().borrow_watched().clone()
    }

    /// Waits up to `timeout` for a known leader.
    pub async fn wait_leader(&self, timeout: Duration) -> Option<LeaderInfo> {
        let mut rx = self.inner.leader_tx.subscribe();
        let wait = async {
            loop {
                if let Some(l) = rx.borrow_and_update().clone() {
                    return Some(l);
                }
                if rx.changed().await.is_err() {
                    return None;
                }
            }
        };
        tokio::time::timeout(timeout, wait).await.ok().flatten()
    }

    /// Writes one entry through the local Raft (must be leader).
    async fn write_entry(&self, entry: Entry) -> Result<Response> {
        let fut = self.inner.raft.client_write(entry);
        match tokio::time::timeout(self.inner.cfg.propose_timeout, fut).await {
            Err(_) => Err(Error::unknown_outcome("proposal timed out")),
            Ok(Ok(resp)) => Ok(resp.data),
            Ok(Err(e)) => Err(map_write_err(e)),
        }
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
        let wait = self.inner.cfg.election_timeout_max * 2;
        let leader = self
            .wait_leader(wait)
            .await
            .ok_or_else(|| Error::unavailable("no leader"))?;
        if leader.is_self {
            let entry = Entry {
                at: now_ms(),
                idempotency: idempotency.clone(),
                command: command.clone(),
            };
            match self.write_entry(entry).await {
                Err(e) if is_not_leader(&e) => {}
                other => return other,
            }
            // Lost leadership before appending: forward to whoever leads now.
            let leader = self
                .wait_leader(wait)
                .await
                .filter(|l| !l.is_self)
                .ok_or_else(|| Error::unavailable("no leader"))?;
            return self.forward(leader.addr, command, idempotency).await;
        }
        self.forward(leader.addr, command, idempotency).await
    }

    async fn forward(
        &self,
        addr: SocketAddr,
        command: Command,
        idempotency: Option<IdempotencyKey>,
    ) -> Result<Response> {
        let body = serde_json::to_value(net::ForwardRequest {
            command,
            idempotency,
        })?;
        let client = self.inner.network.client(addr);
        let call = client.request::<Response>("POST", net::PROPOSE_PATH, Some(&body), &[]);
        // The leader bounds its own write by `propose_timeout`; allow one round trip more.
        let limit = self.inner.cfg.propose_timeout + self.inner.cfg.election_timeout_max;
        match tokio::time::timeout(limit, call).await {
            Err(_) => Err(Error::unknown_outcome("forwarded proposal timed out")),
            Ok(Ok(resp)) => Ok(resp),
            Ok(Err(e)) if is_not_leader(&e) => Err(e),
            // Anything else from the transport may have happened after the leader received
            // the proposal: the outcome is unknown.
            Ok(Err(e)) if e.code == ErrorCode::Unavailable => Err(Error::unknown_outcome(format!(
                "forwarding failed: {}",
                e.message
            ))),
            Ok(Err(e)) => Err(e),
        }
    }

    /// Leader-only: proposes an entry whose `at` the caller (a leader task) already stamped.
    /// Fails `unavailable` if this node is not the leader of `term`.
    pub async fn propose_as_leader(&self, term: u64, entry: Entry) -> Result<Response> {
        let m = self.metrics();
        if m.current_leader != Some(self.inner.me) || m.current_term != term {
            return Err(Error::unavailable(NOT_LEADER));
        }
        self.write_entry(entry).await
    }

    pub fn leader(&self) -> Option<LeaderInfo> {
        leader_from(&self.metrics(), self.inner.me)
    }

    /// Changes on every leader or term change. The leader tasks runner watches it.
    pub fn leader_watch(&self) -> watch::Receiver<Option<LeaderInfo>> {
        self.inner.leader_tx.subscribe()
    }

    async fn leader_read_index(&self) -> Result<u64> {
        let fut = self.inner.raft.ensure_linearizable(ReadPolicy::ReadIndex);
        match tokio::time::timeout(self.inner.cfg.propose_timeout, fut).await {
            Err(_) => Err(Error::unavailable("read barrier timed out")),
            Ok(Ok(read)) => Ok(read.index()),
            Ok(Err(e)) => Err(Error::unavailable(format!("{NOT_LEADER}: {e}"))),
        }
    }

    /// Linearizable read barrier (ReadIndex) before serving a read from `StateReader`.
    pub async fn read_barrier(&self) -> Result<()> {
        let leader = self
            .wait_leader(self.inner.cfg.election_timeout_max * 2)
            .await
            .ok_or_else(|| Error::unavailable("no leader"))?;
        let index = if leader.is_self {
            self.leader_read_index().await?
        } else {
            let env = net::Envelope {
                from: self.inner.me,
                to: leader.id.0,
                body: net::RpcRequest::ReadIndex,
            };
            match net::call(
                &self.inner.network.client(leader.addr),
                &env,
                self.inner.cfg.propose_timeout,
            )
            .await?
            {
                net::RpcResponse::ReadIndex(i) => i,
                _ => return Err(Error::unavailable("bad read index reply")),
            }
        };
        // Wait until this node has applied up to the read index.
        let reached = async {
            loop {
                let applied = self.metrics().last_applied.map(|l| l.index).unwrap_or(0);
                if applied >= index {
                    return;
                }
                let mut rx = self.inner.store.reader().changes();
                let _ = tokio::time::timeout(Duration::from_millis(50), rx.changed()).await;
            }
        };
        tokio::time::timeout(self.inner.cfg.propose_timeout, reached)
            .await
            .map_err(|_| Error::unavailable("read barrier: this node lags the leader"))
    }

    pub fn membership(&self) -> Membership {
        membership_from(&self.metrics())
    }

    /// The advertise address Raft holds for a member.
    pub fn node_addr(&self, id: MachineId) -> Option<SocketAddr> {
        let m = self.metrics();
        m.membership_config
            .membership()
            .get_node(&id.0)
            .and_then(|n| n.addr.parse().ok())
    }

    fn require_leader(&self) -> Result<Metrics> {
        let m = self.metrics();
        if m.current_leader != Some(self.inner.me) {
            return Err(Error::unavailable(NOT_LEADER));
        }
        Ok(m)
    }

    async fn change(&self, change: ChangeMembers<u64, BasicNode>) -> Result<()> {
        let fut = self.inner.raft.change_membership(change, false);
        match tokio::time::timeout(self.inner.cfg.propose_timeout, fut).await {
            Err(_) => Err(Error::unknown_outcome("membership change timed out")),
            Ok(Ok(_)) => Ok(()),
            Ok(Err(e)) => Err(map_write_err(e)),
        }
    }

    /// Adds a standby (learner) and starts replicating to it.
    pub async fn add_learner(&self, id: MachineId, addr: SocketAddr) -> Result<()> {
        let _guard = self.inner.membership_lock.lock().await;
        let m = self.require_leader()?;
        let current = membership_from(&m);
        if current.voters.contains(&id) || current.learners.contains(&id) {
            return Ok(());
        }
        let fut = self
            .inner
            .raft
            .add_learner(id.0, BasicNode::new(addr), false);
        match tokio::time::timeout(self.inner.cfg.propose_timeout, fut).await {
            Err(_) => Err(Error::unknown_outcome("add learner timed out")),
            Ok(Ok(_)) => Ok(()),
            Ok(Err(e)) => Err(map_write_err(e)),
        }
    }

    /// "Caught up" (rule "Voters"): the learner's matched index is within
    /// `cfg.raft_catch_up_lag` of the leader's last log index and it acknowledged within
    /// `cfg.raft_catch_up_window`. Leader only; false elsewhere.
    pub fn is_caught_up(&self, id: MachineId) -> bool {
        caught_up(&self.metrics(), self.inner.me, id.0, &self.inner.cfg)
    }

    /// Promotes a caught-up learner to voter; `conflict` if it is not caught up.
    pub async fn promote(&self, id: MachineId) -> Result<()> {
        let _guard = self.inner.membership_lock.lock().await;
        let m = self.require_leader()?;
        let current = membership_from(&m);
        if current.voters.contains(&id) {
            return Ok(());
        }
        if !current.learners.contains(&id) {
            return Err(Error::conflict(format!("machine {id} is not a standby")));
        }
        if !caught_up(&m, self.inner.me, id.0, &self.inner.cfg) {
            return Err(Error::conflict(format!("standby {id} has not caught up")));
        }
        self.change(ChangeMembers::AddVoterIds(BTreeSet::from([id.0])))
            .await
    }

    /// Removes a voter or learner from the membership (needs a quorum of the remaining
    /// voters). Used by leave, after a standby replaced the voter.
    pub async fn remove(&self, id: MachineId) -> Result<()> {
        let _guard = self.inner.membership_lock.lock().await;
        let m = self.require_leader()?;
        let current = membership_from(&m);
        if current.voters.contains(&id) {
            // Re-checked against the effective configuration: never remove the last voter.
            if current.voters.len() <= 1 {
                return Err(Error::conflict("cannot remove the last voter"));
            }
            // G09_QuorumPreserved: the remaining voters that are up and caught up (the leader
            // counts itself) must still be a majority of the remaining configuration.
            let remaining: Vec<&MachineId> = current.voters.iter().filter(|v| **v != id).collect();
            let healthy = remaining
                .iter()
                .filter(|v| {
                    v.0 == self.inner.me || caught_up(&m, self.inner.me, v.0, &self.inner.cfg)
                })
                .count();
            if 2 * healthy <= remaining.len() {
                return Err(Error::conflict(
                    "removing this voter would leave no healthy quorum",
                ));
            }
            self.change(ChangeMembers::RemoveVoters(BTreeSet::from([id.0])))
                .await?;
            // RemoveVoters with retain=false drops the node entirely.
            Ok(())
        } else if current.learners.contains(&id) {
            self.change(ChangeMembers::RemoveNodes(BTreeSet::from([id.0])))
                .await
        } else {
            Ok(())
        }
    }

    /// Inbound peer RPC (`POST /peer/v1/raft`), from an authenticated cluster certificate.
    /// The body is one JSON envelope (append, vote, snapshot), as in the sibling.
    pub async fn handle_rpc(&self, from: MachineId, body: bytes::Bytes) -> Result<bytes::Bytes> {
        use openraft::vote::{RaftLeaderId, RaftVote};
        let env: net::Envelope =
            serde_json::from_slice(&body).map_err(|_| Error::invalid("malformed raft envelope"))?;
        drop(body);
        if env.from != from.0 || env.to != self.inner.me {
            return Err(Error::forbidden("raft envelope identity mismatch"));
        }
        let raft = &self.inner.raft;
        let fatal = |e: RaftError<TypeConfig>| Error::unavailable(format!("raft: {e}"));
        let resp = match env.body {
            net::RpcRequest::Append(req) if *req.vote.leader_id().node_id() == from.0 => {
                let r = raft.append_entries(req).await.map_err(fatal)?;
                net::RpcResponse::Append(r.map_err(Into::into))
            }
            net::RpcRequest::Vote(req) if *req.vote.leader_id().node_id() == from.0 => {
                net::RpcResponse::Vote(raft.vote(req).await.map_err(fatal)?)
            }
            net::RpcRequest::Snapshot { vote, meta, data }
                if *vote.leader_id().node_id() == from.0 =>
            {
                let snap = Snapshot {
                    meta,
                    snapshot: data,
                };
                net::RpcResponse::Snapshot(
                    raft.install_full_snapshot(vote, snap)
                        .await
                        .map_err(|e| Error::unavailable(format!("raft: {e}")))?,
                )
            }
            net::RpcRequest::ReadIndex => {
                self.require_leader()?;
                net::RpcResponse::ReadIndex(self.leader_read_index().await?)
            }
            _ => return Err(Error::forbidden("raft vote identity mismatch")),
        };
        Ok(bytes::Bytes::from(serde_json::to_vec(&resp)?))
    }

    /// Inbound forwarded proposal (`POST /peer/v1/propose`) from a follower.
    pub async fn handle_forward(
        &self,
        entry_command: Command,
        idempotency: Option<IdempotencyKey>,
    ) -> Result<Response> {
        // Never forwards again: a proposal makes at most one hop.
        self.require_leader()?;
        self.write_entry(Entry {
            at: now_ms(),
            idempotency,
            command: entry_command,
        })
        .await
    }

    pub async fn shutdown(&self) -> Result<()> {
        if let Ok(mut w) = self.inner.watcher.lock() {
            if let Some(h) = w.take() {
                h.abort();
            }
        }
        self.inner
            .raft
            .shutdown()
            .await
            .map_err(|e| Error::internal(format!("raft shutdown: {e}")))
    }
}

fn is_not_leader(e: &Error) -> bool {
    e.code == ErrorCode::Unavailable && e.message.starts_with(NOT_LEADER)
}

fn map_write_err(e: RaftError<TypeConfig, ClientWriteError<TypeConfig>>) -> Error {
    match e {
        RaftError::APIError(ClientWriteError::ForwardToLeader(_)) => Error::unavailable(NOT_LEADER),
        RaftError::APIError(ClientWriteError::LogEntryDiscarded(_)) => {
            Error::unknown_outcome("entry discarded on a leader change")
        }
        RaftError::APIError(ClientWriteError::ChangeMembershipError(e)) => {
            Error::conflict(format!("membership change: {e}"))
        }
        RaftError::APIError(e) => Error::unavailable(format!("raft: {e}")),
        // The node stopped; the entry may or may not have been appended.
        RaftError::Fatal(e) => Error::unknown_outcome(format!("raft stopped: {e}")),
    }
}

fn caught_up(m: &Metrics, me: u64, id: u64, cfg: &crate::NodeConfig) -> bool {
    use openraft::Instant;
    if m.current_leader != Some(me) {
        return false;
    }
    let last = m.last_log_index.unwrap_or(0);
    let matched = match m.replication.as_ref().and_then(|r| r.get(&id)) {
        Some(Some(l)) => l.index,
        _ => return false,
    };
    if last.saturating_sub(matched) > cfg.raft_catch_up_lag {
        return false;
    }
    match m.heartbeat.as_ref().and_then(|h| h.get(&id)) {
        Some(Some(at)) => {
            let at: openraft::TokioInstant = **at;
            openraft::TokioInstant::now() - at <= cfg.raft_catch_up_window
        }
        _ => false,
    }
}

/// Publishes leader changes to `leader_tx` until the Raft node stops.
async fn watch_metrics(inner: std::sync::Weak<RaftInner>) {
    let (mut rx, me) = match inner.upgrade() {
        Some(i) => (i.raft.metrics(), i.me),
        None => return,
    };
    loop {
        let info = leader_from(&rx.borrow_watched(), me);
        match inner.upgrade() {
            Some(i) => {
                i.leader_tx.send_if_modified(|cur| {
                    if *cur != info {
                        *cur = info;
                        true
                    } else {
                        false
                    }
                });
            }
            None => return,
        }
        if rx.changed().await.is_err() {
            return;
        }
    }
}

#[allow(unused)]
fn _assert_send(h: &RaftHandle) {
    fn is_send<T: Send>(_: T) {}
    is_send(h.propose(Command::ExpireIdempotency, None));
    let _: Option<ClientWriteResponse<TypeConfig>> = None;
}
