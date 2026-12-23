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
//! /peer/v1/propose` decodes `{command, idempotency}` and returns the [`ForwardAnswer`] of
//! [`RaftHandle::handle_forward`] (`{"response": {"Ok": ..} | {"Err": ..}, "index": n}`),
//! and an `Err` of the call itself as the usual error body.

mod log;
pub(crate) mod net;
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
    /// The machines `state.db` lists as removed, refreshed by the state machine whenever an
    /// applied entry or an installed snapshot can change it. Raft RPCs are checked against it
    /// without touching SQLite.
    pub(crate) removed: Removed,
    /// Test builds only: read by [`RaftHandle::fixture_committed_deploy_entries`].
    #[cfg(feature = "integration-faults")]
    pub(crate) fixture_deploy_entries: Arc<std::sync::atomic::AtomicU64>,
}

pub(crate) type Removed = Arc<std::sync::RwLock<std::collections::HashSet<MachineId>>>;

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

/// Observe a changed leader or term without the check-then-subscribe race. The receiver
/// was subscribed before choosing the leader, and checks its current value on entry.
async fn changed_from(rx: &mut watch::Receiver<Option<LeaderInfo>>, chosen: &LeaderInfo) {
    loop {
        if rx.borrow_and_update().as_ref() != Some(chosen) {
            return;
        }
        if rx.changed().await.is_err() {
            return;
        }
    }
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
    #[cfg(feature = "integration-faults")]
    fixture_not_sent: std::sync::OnceLock<watch::Sender<u64>>,
    #[cfg(feature = "integration-faults")]
    fixture_deploy_entries: Arc<std::sync::atomic::AtomicU64>,
    /// Set once when the Raft core stopped on its own (a fatal storage or apply error).
    failed_tx: watch::Sender<bool>,
    removed: Removed,
    /// Membership changes run one at a time and are re-checked against the effective
    /// configuration under this lock (Membership spec: commit-time re-check).
    membership_lock: tokio::sync::Mutex<()>,
    /// This node's own writes in OpenRaft, and whether a leadership hand-over closed them
    /// ([`RaftHandle::transfer_leader`]).
    writes: watch::Sender<WriteGate>,
    /// The voter this local member last selected for relayed admin requests.
    admin_voter: std::sync::Mutex<Option<SocketAddr>>,
    watcher: std::sync::Mutex<Option<tokio::task::JoinHandle<()>>>,
    /// A fresh member's timer starts when it first receives log state. Once started,
    /// the timer stays on through promotions and demotions.
    ticker: std::sync::OnceLock<()>,
    /// There was local Raft history to recover before accepting peer traffic.
    recovering_membership: bool,
    /// This node's leadership and the quorum acknowledgements it got ([`observe_quorum`]).
    /// Shared with the network, whose appends say whether it holds ([`QuorumTrack::holds`]).
    quorum: Arc<std::sync::Mutex<QuorumTrack>>,
    /// The leader whose append this node accepted last, when, and whether that append said the
    /// leader held its quorum: a follower's or standby's evidence that a quorum is reachable
    /// ([`RaftHandle::status_view`]).
    heard: std::sync::Mutex<Option<(u64, std::time::Instant, bool)>>,
}

/// One leadership of this node as its quorum acknowledgements show it. Fed by the metrics
/// watcher on every update and by every reader before it answers, so a reader never sees the
/// acknowledgement that ends a gap without the gap.
#[derive(Default)]
struct QuorumTrack {
    /// The term this node leads, as last observed.
    term: Option<u64>,
    /// The newest quorum acknowledgement seen in that term (OpenRaft's `last_quorum_acked`:
    /// the send time of the heartbeat a quorum answered), or, before the first, when this node
    /// was first seen leading the term (winning the election was a quorum's answer).
    acked: Option<openraft::TokioInstant>,
    /// When acknowledgements resumed after the last gap of more than one leader lease in that
    /// term (wall clock, ms): the quorum came back then.
    regained: Option<Millis>,
    /// This node is the only voter, as last observed: it is its own quorum.
    alone: bool,
}

impl QuorumTrack {
    /// A quorum acknowledged this leader of `term` within one `lease` before `now`, or it is
    /// the only voter: OpenRaft's own test before it accepts a write. A term not observed yet
    /// has just begun, and winning its election was a quorum's answer.
    fn holds(&self, term: u64, now: openraft::TokioInstant, lease: Duration) -> bool {
        self.term != Some(term) || self.alone || self.acked.is_some_and(|q| now < q + lease)
    }
}

/// The fields of one metrics update that [`observe_quorum`] reads.
struct QuorumSeen {
    leading: bool,
    term: u64,
    alone: bool,
    acked: Option<openraft::TokioInstant>,
}

impl QuorumSeen {
    fn of(m: &Metrics, me: u64) -> QuorumSeen {
        let mut voters = m.membership_config.membership().voter_ids();
        QuorumSeen {
            leading: m.current_leader == Some(me),
            term: m.current_term,
            alone: voters.next() == Some(me) && voters.next().is_none(),
            acked: m.last_quorum_acked.as_ref().map(|at| **at),
        }
    }
}

/// This leader's standing with its quorum ([`RaftHandle::quorum_lease`]).
#[derive(Clone, Copy, Debug)]
pub(crate) struct QuorumLease {
    /// A quorum acknowledged this leader within one leader lease (`election_timeout_max`),
    /// or it is the only voter: OpenRaft's own test before it accepts a write.
    pub holds: bool,
    /// When the quorum last came back in this term after more than one lease without an
    /// acknowledgement (wall clock, ms), if it ever did.
    pub regained_at: Option<Millis>,
}

/// Follows this node's leadership through one metrics update `seen`; `None` when it does not
/// lead. A gap is two consecutive acknowledgements more than one leader lease apart: the
/// lease ran out in between, and OpenRaft refused every write meanwhile.
fn observe_quorum(i: &RaftInner, seen: &QuorumSeen) -> Option<(u64, bool, Option<Millis>)> {
    use openraft::Instant as _;
    let mut t = i.quorum.lock().unwrap_or_else(|e| e.into_inner());
    if !seen.leading {
        *t = QuorumTrack::default();
        return None;
    }
    let now = openraft::TokioInstant::now();
    let lease = i.cfg.election_timeout_max;
    if t.term != Some(seen.term) {
        *t = QuorumTrack {
            term: Some(seen.term),
            acked: Some(now),
            ..QuorumTrack::default()
        };
    }
    t.alone = seen.alone;
    if let (Some(q), Some(prev)) = (seen.acked, t.acked)
        && q > prev
    {
        if q - prev > lease {
            // Wall clock, as leader tasks count time: `q` (a heartbeat's send time) is past.
            let ago = if q < now { (now - q).as_millis() } else { 0 };
            t.regained = Some(now_ms().saturating_sub(i64::try_from(ago).unwrap_or(0)));
            tracing::info!(
                term = seen.term,
                without_ms = u64::try_from((q - prev).as_millis()).unwrap_or(u64::MAX),
                "a quorum acknowledges this leader again"
            );
        }
        t.acked = Some(q);
    }
    Some((seen.term, t.holds(seen.term, now, lease), t.regained))
}

/// The leader's answer to `POST /peer/v1/propose`: the `Response` of `apply` and the log
/// index of the entry, which the forwarding node waits to apply before it answers its
/// own caller (rule "read your writes").
#[derive(Clone, Debug, serde::Serialize, serde::Deserialize)]
pub struct ForwardAnswer {
    pub response: Response,
    pub index: u64,
}

/// This node's own writes in OpenRaft and the gate a leadership hand-over closes.
#[derive(Clone, Copy, Debug, Default)]
struct WriteGate {
    /// A hand-over waits for this node's writes to end: new ones are refused
    /// [`NOT_LEADER`] (nothing proposed) and the caller retries on the next leader.
    handing_over: bool,
    /// Writes handed to OpenRaft and not answered yet.
    in_flight: usize,
}

/// One write admitted through the [`WriteGate`]; dropping it ends the write.
struct InFlight<'a>(&'a watch::Sender<WriteGate>);

impl Drop for InFlight<'_> {
    fn drop(&mut self) {
        self.0
            .send_modify(|g| g.in_flight = g.in_flight.saturating_sub(1));
    }
}

/// Opens the [`WriteGate`] again when a hand-over returns, whatever its outcome.
struct Reopen<'a>(&'a watch::Sender<WriteGate>);

impl Drop for Reopen<'_> {
    fn drop(&mut self) {
        self.0.send_modify(|g| g.handing_over = false);
    }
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
        // Existing replicas can need to recover or campaign before receiving any RPC.
        let initially_active =
            initialize || store.reader().applied() != 0 || log.has_recovery_state().await?;
        let machine = StateMachine::open(store.clone(), log.clone(), cfg.data_dir.clone()).await?;
        let removed = machine.removed.clone();
        #[cfg(feature = "integration-faults")]
        let fixture_deploy_entries = machine.fixture_deploy_entries.clone();
        let quorum = Arc::<std::sync::Mutex<QuorumTrack>>::default();
        let network = net::Network {
            me: id.0,
            store: store.clone(),
            pool: net::Pool::new(
                tls.client.clone(),
                crate::api::client::listen_bind(cfg.listen),
            ),
            // An append that carries entries may take longer than one election timeout under
            // load; cut off at the minimum it was retried whole and never landed (T5: the
            // followers stopped acknowledging, commits stalled). Heartbeats stay bounded by
            // OpenRaft's own timer, so this does not delay failure detection.
            rpc_floor: cfg.election_timeout_max,
            quorum: quorum.clone(),
            lease: cfg.election_timeout_max,
            #[cfg(feature = "integration-faults")]
            lose_append_reply: Default::default(),
        };
        let config = openraft::Config {
            cluster_name: "nca".to_string(),
            heartbeat_interval: ms(cfg.raft_heartbeat),
            enable_tick: initially_active,
            election_timeout_min: ms(cfg.election_timeout_min),
            election_timeout_max: ms(cfg.election_timeout_max),
            snapshot_policy: openraft::SnapshotPolicy::LogsSinceLast(
                cfg.snapshot_logs_since_last.max(1),
            ),
            max_in_snapshot_log_to_keep: 1_000,
            // Small appends: a burst of proposals (5,000 placements) is replicated in pieces
            // that each finish well inside the RPC timeout, instead of one large batch that
            // keeps timing out and being sent again.
            max_payload_entries: 64,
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
        let (failed_tx, _) = watch::channel(false);
        let inner = Arc::new(RaftInner {
            raft,
            cfg,
            me: id.0,
            network,
            store,
            leader_tx,
            #[cfg(feature = "integration-faults")]
            fixture_not_sent: Default::default(),
            #[cfg(feature = "integration-faults")]
            fixture_deploy_entries,
            failed_tx,
            removed,
            membership_lock: tokio::sync::Mutex::new(()),
            writes: watch::channel(WriteGate::default()).0,
            admin_voter: std::sync::Mutex::new(None),
            watcher: std::sync::Mutex::new(None),
            ticker: if initially_active {
                std::sync::OnceLock::from(())
            } else {
                std::sync::OnceLock::new()
            },
            recovering_membership: initially_active,
            quorum,
            heard: Default::default(),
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

    pub(crate) fn recovering_membership(&self) -> bool {
        self.inner.recovering_membership
    }

    fn activate_ticker(&self) {
        self.inner
            .ticker
            .get_or_init(|| self.inner.raft.runtime_config().tick(true));
    }

    /// This daemon's keep-alive peer connections (mutual TLS with its machine certificate).
    pub(crate) fn peer_pool(&self) -> std::sync::Arc<net::Pool> {
        self.inner.network.pool.clone()
    }

    pub(crate) fn admin_relays(&self, mut voters: Vec<SocketAddr>) -> Result<Vec<SocketAddr>> {
        voters.sort_unstable();
        voters.dedup();
        if voters.is_empty() {
            return Err(Error::unavailable("no voter known to relay to"));
        }
        let mut preferred = self
            .inner
            .admin_voter
            .lock()
            .map_err(|_| Error::internal("admin relay lock poisoned"))?;
        let start = preferred
            .and_then(|current| voters.binary_search(&current).ok())
            .unwrap_or_else(|| (self.inner.me % voters.len() as u64) as usize);
        *preferred = Some(voters[start]);
        voters.rotate_left(start);
        Ok(voters)
    }

    pub(crate) fn admin_relay_failed(&self, failed: SocketAddr, next: SocketAddr) -> Result<()> {
        let mut preferred = self
            .inner
            .admin_voter
            .lock()
            .map_err(|_| Error::internal("admin relay lock poisoned"))?;
        // A late failure from a concurrent request cannot displace a newer preference.
        if *preferred == Some(failed) {
            *preferred = Some(next);
        }
        Ok(())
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
        self.write_entry_at(entry).await.map(|(r, _)| r)
    }

    /// [`Self::write_entry`], with the log index of the entry. OpenRaft answers once the
    /// leader applied it, so this node's state already shows it.
    async fn write_entry_at(&self, mut entry: Entry) -> Result<(Response, u64)> {
        use std::sync::atomic::Ordering::Relaxed;
        if matches!(entry.command, Command::ScalePodBounded { .. }) {
            return Err(Error::invalid("guarded scale is selected by the leader"));
        }
        let _scale_membership = self.prepare_guarded_scale(&mut entry).await?;
        let _delete_membership = self.prepare_conditional_delete(&entry).await?;
        for command in proposal_commands(&entry.command)? {
            match command {
                Command::PutToken {
                    scoped_role: Some(_),
                    ..
                } if !self.scoped_roles_active()
                    && !matches!(&entry.command, Command::PutToken { .. }) =>
                {
                    return Err(Error::invalid(
                        "the first scoped token must be issued in its own entry",
                    ));
                }
                Command::RecordNextCronOccurrence { .. }
                | Command::RecoverCron { .. }
                | Command::AdvanceCronSweep { .. }
                    if !self.cron_replay_active() =>
                {
                    return Err(Error::conflict("cron replay is inactive"));
                }
                Command::WebhookProtocol { action }
                    if !matches!(action, WebhookCommand::Activate { .. })
                        && !self.webhook_protocol_active() =>
                {
                    return Err(Error::conflict("cluster webhook protocol is inactive"));
                }
                _ => {}
            }
        }
        // G09_QuorumPreserved at the leave itself: wherever it was asked (the voter's own
        // `leave`, a forwarded one, `machines.leave`), the leader decides it.
        for command in proposal_commands(&entry.command)? {
            if let Command::SetMachineState {
                id,
                state: Some(OperationalState::Leaving),
                ..
            } = command
            {
                self.voter_leave_keeps_quorum(*id).await?;
            }
        }
        let activation = match &entry.command {
            Command::PutToken {
                scoped_role: Some(binding),
                ..
            } if !self.scoped_roles_active() => Some((
                binding.membership_idx,
                net::SCOPED_ROLE_HEADER,
                net::SCOPED_ROLE_VERSION,
            )),
            Command::DrainCell { membership_idx, .. }
            | Command::ActivateCellLifecycle { membership_idx }
                if !self.cell_drain_active() =>
            {
                Some((
                    *membership_idx,
                    net::CELL_DRAIN_HEADER,
                    net::CELL_DRAIN_VERSION,
                ))
            }
            Command::ActivateCronReplay { membership_idx } if !self.cron_replay_active() => Some((
                *membership_idx,
                net::CRON_REPLAY_HEADER,
                net::CRON_REPLAY_VERSION,
            )),
            Command::WebhookProtocol {
                action: WebhookCommand::Activate { membership_idx },
            } if !self.webhook_protocol_active() => Some((
                *membership_idx,
                net::WEBHOOK_PROTOCOL_HEADER,
                net::WEBHOOK_PROTOCOL_VERSION,
            )),
            Command::ActivateLifecycleEvents { membership_idx }
                if !self.lifecycle_events_active() =>
            {
                Some((
                    *membership_idx,
                    net::LIFECYCLE_EVENTS_HEADER,
                    net::LIFECYCLE_EVENTS_VERSION,
                ))
            }
            Command::ActivateMachineSuspicion { membership_idx }
                if !self.machine_suspicion_active() =>
            {
                Some((
                    *membership_idx,
                    net::MACHINE_SUSPICION_HEADER,
                    net::MACHINE_SUSPICION_VERSION,
                ))
            }
            Command::ActivateWorkerReceipts { membership_idx }
                if !self.worker_receipts_active() =>
            {
                Some((
                    *membership_idx,
                    net::WORKER_RECEIPTS_HEADER,
                    net::WORKER_RECEIPTS_VERSION,
                ))
            }
            Command::ActivateRouteReceipts { membership_idx } if !self.route_receipts_active() => {
                Some((
                    *membership_idx,
                    net::ROUTE_RECEIPTS_HEADER,
                    net::ROUTE_RECEIPTS_VERSION,
                ))
            }
            Command::ActivateVolumeReceipts { membership_idx }
                if !self.volume_receipts_active() =>
            {
                Some((
                    *membership_idx,
                    net::VOLUME_RECEIPTS_HEADER,
                    net::VOLUME_RECEIPTS_VERSION,
                ))
            }
            Command::ActivateMachineIdle { membership_idx } if !self.machine_idle_active() => {
                Some((
                    *membership_idx,
                    net::MACHINE_IDLE_HEADER,
                    net::MACHINE_IDLE_VERSION,
                ))
            }
            Command::ActivateJobVolumeReceipts { membership_idx }
                if !self.job_volume_receipts_active() =>
            {
                Some((
                    *membership_idx,
                    net::JOB_VOLUME_RECEIPTS_HEADER,
                    net::JOB_VOLUME_RECEIPTS_VERSION,
                ))
            }
            Command::ActivatePodRestarts { membership_idx } if !self.pod_restarts_active() => {
                Some((
                    *membership_idx,
                    net::POD_RESTARTS_HEADER,
                    net::POD_RESTARTS_VERSION,
                ))
            }
            Command::ActivateCellTransitions { membership_idx }
                if !self.cell_transitions_active() =>
            {
                Some((
                    *membership_idx,
                    net::CELL_TRANSITIONS_HEADER,
                    net::CELL_TRANSITIONS_VERSION,
                ))
            }
            _ => None,
        };
        let _membership = if let Some((expected, header, version)) = activation {
            let guard = self.inner.membership_lock.lock().await;
            let metrics = self.require_leader()?;
            if metrics
                .membership_config
                .log_id()
                .as_ref()
                .map(|id| id.index)
                != Some(expected)
            {
                return Err(Error::conflict("Raft membership changed before activation"));
            }
            let membership = membership_from(&metrics);
            for id in membership.voters.into_iter().chain(membership.learners) {
                if id.0 != self.inner.me {
                    let addr = self
                        .node_addr(id)
                        .ok_or_else(|| Error::unavailable("Raft member has no address"))?;
                    self.require_protocol_peer(addr, header, version).await?;
                }
            }
            Some(guard)
        } else {
            None
        };
        // A leadership hand-over first lets every write this leader holds commit (and be
        // answered here), then hands over ([`Self::transfer_leader`]); a write that arrives
        // meanwhile is refused as "not the leader" with nothing proposed, so its caller retries
        // on the next leader at once rather than waiting for an answer that, once this node
        // is no longer a member, may never reach it.
        let admitted = self.inner.writes.send_if_modified(|g| {
            if g.handing_over {
                return false;
            }
            g.in_flight += 1;
            true
        });
        if !admitted {
            return Err(Error::unavailable(NOT_LEADER));
        }
        let _in_flight = InFlight(&self.inner.writes);
        self.confirm_quorum().await?;
        let fut = self.inner.raft.client_write(entry);
        let t = std::time::Instant::now();
        crate::probe::IN_FLIGHT.fetch_add(1, Relaxed);
        let r = tokio::time::timeout(self.inner.cfg.propose_timeout, fut).await;
        crate::probe::IN_FLIGHT.fetch_sub(1, Relaxed);
        crate::probe::PROPOSE.since(t);
        match r {
            Err(_) => {
                crate::probe::PROPOSE_TIMEOUT.fetch_add(1, Relaxed);
                Err(Error::unknown_outcome("proposal timed out"))
            }
            Ok(Ok(resp)) => Ok((resp.data, resp.log_id.index)),
            Ok(Err(e)) => {
                crate::probe::PROPOSE_ERR.fetch_add(1, Relaxed);
                Err(map_write_err(e))
            }
        }
    }

    /// Before a write is appended: a quorum of voters acknowledged a heartbeat this leader sent
    /// after the write arrived (OpenRaft's ReadIndex confirmation, without its wait for the
    /// local apply; a single voter passes at once). Without it the write is refused "not the
    /// leader" with nothing proposed, and the caller answers `503 unavailable` once no leader
    /// takes it (v2.md §5: no quorum is `503`, the write was not proposed).
    ///
    /// OpenRaft alone accepts a proposal for one leader lease (`election_timeout_max`) after
    /// the last quorum acknowledgement. A write that arrives in that window after the other
    /// voters stopped would be appended, could commit only once they are back, and would be
    /// answered `504 unknown_outcome` after the propose timeout (PYCMP-002, PYFT-011: two of
    /// three controllers stopped). The cost on a healthy cluster is one heartbeat round trip,
    /// shared by the writes that arrive together (heartbeats to a voter are coalesced).
    ///
    /// It adds no wait of its own when the leadership moves: OpenRaft fails a pending
    /// confirmation at once when this node stops leading (a hand-over, a higher term), and
    /// gives up on a quorum that does not answer after one leader lease (its default wait,
    /// `election_timeout_max`); the time-out here, two leases, only backs that up. A leader
    /// that is handing over refuses the write before this ([`Self::transfer_leader`]).
    async fn confirm_quorum(&self) -> Result<()> {
        let confirm = self.inner.raft.get_read_linearizer(ReadPolicy::ReadIndex);
        let backstop = self.inner.cfg.election_timeout_max * 2;
        match tokio::time::timeout(backstop, confirm).await {
            Ok(Ok(_)) => Ok(()),
            Ok(Err(e)) => Err(Error::unavailable(format!(
                "{NOT_LEADER}: no quorum confirmed this leader: {e}"
            ))),
            Err(_) => Err(Error::unavailable(format!(
                "{NOT_LEADER}: no quorum confirmed this leader in time"
            ))),
        }
    }

    /// Scale remains a legacy command on the forwarding wire. The leader alone selects
    /// bounded apply under the membership lock for the first compatible log entry.
    async fn prepare_guarded_scale(
        &self,
        entry: &mut Entry,
    ) -> Result<Option<tokio::sync::MutexGuard<'_, ()>>> {
        let Command::ScalePod {
            app,
            pod,
            replicas,
            observed_at,
        } = &mut entry.command
        else {
            return Ok(None);
        };
        let (supported, guard) = if self.guarded_scale_active() {
            (true, None)
        } else {
            let guard = self.inner.membership_lock.lock().await;
            let metrics = self.require_leader()?;
            let supported = self.guarded_scale_active()
                || self
                    .guarded_scale_cohort_supports(&membership_from(&metrics))
                    .await;
            (supported, Some(guard))
        };
        if supported {
            entry.command = Command::ScalePodBounded {
                app: std::mem::take(app),
                pod: std::mem::take(pod),
                replicas: *replicas,
                observed_at: *observed_at,
            };
        } else {
            // Legacy readers cannot apply the new command. Preserve the existing
            // wire operation and clamp against the current leader's best observation.
            if let Some(row) = self
                .inner
                .store
                .reader()
                .resource(Kind::Pod, Some(app), pod)?
            {
                let spec: Pod = serde_json::from_value(row.spec).map_err(Error::internal)?;
                if let Some(policy) = spec.autoscaling {
                    *replicas = policy.clamp_replicas(*replicas);
                }
            }
            check_replica_names(pod, *replicas)?;
        }
        Ok(guard)
    }

    async fn guarded_scale_cohort_supports(&self, membership: &Membership) -> bool {
        use futures_util::stream::{FuturesUnordered, StreamExt};
        let mut probes = FuturesUnordered::new();
        for id in membership.voters.iter().chain(&membership.learners) {
            if id.0 != self.inner.me {
                let Some(addr) = self.node_addr(*id) else {
                    return false;
                };
                probes.push(self.require_guarded_scale_peer(addr));
            }
        }
        while let Some(result) = probes.next().await {
            if result.is_err() {
                return false;
            }
        }
        true
    }

    async fn prepare_conditional_delete(
        &self,
        entry: &Entry,
    ) -> Result<Option<tokio::sync::MutexGuard<'_, ()>>> {
        if !matches!(entry.command, Command::DeleteResourceIfMatch { .. })
            || self.conditional_delete_active()
        {
            return Ok(None);
        }
        let guard = self.inner.membership_lock.lock().await;
        if self.conditional_delete_active() {
            return Ok(Some(guard));
        }
        use futures_util::stream::{FuturesUnordered, StreamExt};
        let membership = membership_from(&self.require_leader()?);
        let mut probes = FuturesUnordered::new();
        for id in membership.voters.iter().chain(&membership.learners) {
            if id.0 != self.inner.me {
                let addr = self
                    .node_addr(*id)
                    .ok_or_else(|| Error::unavailable("conditional delete peer has no address"))?;
                probes.push(self.require_conditional_delete_peer(addr));
            }
        }
        while let Some(result) = probes.next().await {
            result?;
        }
        Ok(Some(guard))
    }

    /// Waits until this node's `state.db` has applied `index`, at most until `deadline`.
    /// Read-your-writes: a write forwarded to the leader is answered only once a read on
    /// this node sees it. Past the deadline the write is still reported (it is committed).
    async fn wait_applied(&self, index: u64, mut deadline: tokio::time::Instant) {
        let reader = self.inner.store.reader();
        let mut changes = reader.changes();
        // A machine that is leaving may be removed from the group before this entry reaches
        // it, and then never applies it: its caller is answered within one election timeout,
        // not the whole propose timeout (COR-018/EDGE-006); a node no longer in the group at
        // all answers at once. The write is committed either way.
        let me = MachineId(self.inner.me);
        let member = {
            let m = membership_from(&self.metrics());
            m.voters.contains(&me) || m.learners.contains(&me)
        };
        if !member {
            deadline = tokio::time::Instant::now();
        } else if self.leaving() {
            deadline =
                deadline.min(tokio::time::Instant::now() + self.inner.cfg.election_timeout_max);
        }
        loop {
            changes.borrow_and_update();
            if reader.applied() >= index {
                return;
            }
            if tokio::time::timeout_at(deadline, changes.changed())
                .await
                .map_or(true, |r| r.is_err())
            {
                tracing::debug!(index, "a forwarded write is not applied here yet");
                return;
            }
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
        self.propose_with(command, idempotency, true).await
    }

    /// [`Self::propose`] for a caller that never reads its write back through this node
    /// (status reports, the joined mark): answered as soon as the leader applied it,
    /// without waiting for this node to apply it too.
    pub async fn propose_no_read(
        &self,
        command: Command,
        idempotency: Option<IdempotencyKey>,
    ) -> Result<Response> {
        self.propose_with(command, idempotency, false).await
    }

    async fn propose_with(
        &self,
        command: Command,
        idempotency: Option<IdempotencyKey>,
        read_your_write: bool,
    ) -> Result<Response> {
        self.propose_on_watch(self.leader_watch(), command, idempotency, read_your_write)
            .await
    }

    async fn propose_on_watch(
        &self,
        mut leaders: watch::Receiver<Option<LeaderInfo>>,
        command: Command,
        idempotency: Option<IdempotencyKey>,
        read_your_write: bool,
    ) -> Result<Response> {
        // A proposal that arrives during an election waits for the new leader, within its
        // own budget, rather than failing at once. A retry happens only when nothing was
        // proposed: the node refused as not the leader (wait for the next one, or ask it
        // again shortly), or it could not be reached at all (try again shortly; this node's
        // view of the leader changes once an election ran).
        let deadline = tokio::time::Instant::now() + self.leader_wait();
        let mut refused: Option<(MachineId, u64)> = None;
        loop {
            let leader = {
                #[cfg(feature = "integration-faults")]
                let _time = crate::probe::observe(&crate::probe::LEADER_SELECTION);
                let (until, last) = self.leader_wait_until(&leaders, deadline, refused);
                match Self::wait_on_leader(&mut leaders, until, refused).await {
                    Some(leader) => leader,
                    None if last => return Err(Error::unavailable(LEAVING_NO_LEADER)),
                    None if refused.is_some() && tokio::time::Instant::now() < deadline => {
                        refused = None;
                        continue;
                    }
                    None => return Err(Error::unavailable("no leader")),
                }
            };
            let result = if leader.is_self {
                let entry = Entry {
                    at: now_ms(),
                    idempotency: idempotency.clone(),
                    command: command.clone(),
                };
                self.write_entry(entry).await
            } else {
                if matches!(command, Command::DeleteResourceIfMatch { .. })
                    && !self.conditional_delete_active()
                {
                    tokio::time::timeout_at(
                        deadline,
                        self.require_conditional_delete_peer(leader.addr),
                    )
                    .await
                    .map_err(|_| {
                        Error::unavailable("conditional delete leader is unavailable")
                    })??;
                }
                match self
                    .forward(&leader, &mut leaders, command.clone(), idempotency.clone())
                    .await
                {
                    Ok(Some(answer)) => {
                        // Rule "read your writes": the next read through this node sees it.
                        if read_your_write {
                            #[cfg(feature = "integration-faults")]
                            let _time = crate::probe::observe(&crate::probe::FORWARD_READ_APPLIED);
                            let until =
                                tokio::time::Instant::now() + self.inner.cfg.propose_timeout;
                            self.wait_applied(answer.index, until).await;
                        }
                        Ok(answer.response)
                    }
                    // This attempt was canceled before handoff. A different leader can
                    // only be selected within the original leader wait budget.
                    Ok(None) if tokio::time::Instant::now() < deadline => continue,
                    Ok(None) => return Err(Error::unavailable("no leader")),
                    Err(e) => Err(e),
                }
            };
            match result {
                Err(e) if is_not_leader(&e) => refused = Some((leader.id, leader.term)),
                // A machine that is leaving asks no unreachable leader again (see
                // [`Self::leader_wait_until`]): the client asks another controller.
                Err(e) if is_unreachable(&e) && self.leaving() => {
                    return Err(Error::unavailable(LEAVING_NO_LEADER));
                }
                Err(e) if is_unreachable(&e) && tokio::time::Instant::now() < deadline => {
                    #[cfg(feature = "integration-faults")]
                    if let Some(attempts) = self.inner.fixture_not_sent.get() {
                        attempts.send_modify(|attempts| *attempts += 1);
                    }
                    let retry = deadline.min(tokio::time::Instant::now() + RETRY_PAUSE);
                    let _ =
                        tokio::time::timeout_at(retry, changed_from(&mut leaders, &leader)).await;
                }
                Err(e) if is_unreachable(&e) => return Err(Error::unavailable("no leader")),
                other => return other,
            }
        }
    }

    #[cfg(feature = "integration-faults")]
    #[doc(hidden)]
    pub async fn fixture_forward_watch(
        &self,
        leaders: watch::Receiver<Option<LeaderInfo>>,
        command: Command,
        idempotency: Option<IdempotencyKey>,
    ) -> Result<Response> {
        self.propose_on_watch(leaders, command, idempotency, true)
            .await
    }

    #[cfg(feature = "integration-faults")]
    #[doc(hidden)]
    pub async fn fixture_forward_preselected(
        &self,
        leader: &LeaderInfo,
        leaders: &mut watch::Receiver<Option<LeaderInfo>>,
        command: Command,
    ) -> Result<Option<ForwardAnswer>> {
        self.forward(leader, leaders, command, None).await
    }

    #[cfg(feature = "integration-faults")]
    #[doc(hidden)]
    pub fn fixture_forward_not_sent_events(&self) -> watch::Receiver<u64> {
        self.inner
            .fixture_not_sent
            .get_or_init(|| watch::channel(0).0)
            .subscribe()
    }

    /// Test builds only (`integration-faults`): how many committed Raft log entries carrying an
    /// app deploy this node's state machine has applied since this `RaftHandle` started.
    ///
    /// Counted: one per committed `Normal` log entry whose command is [`Command::DeployApps`]
    /// (what `POST /v2/apps:deploy` and `PUT /v2/apps/{id}` propose), or a [`Command::Batch`]
    /// holding at least one `DeployApps` (still one entry). An entry counts whatever its outcome:
    /// an `unchanged` deploy or one refused in apply (a stale `If-Match`, say) is still one
    /// committed entry. A batch deploy that commits as one entry adds exactly 1; a build that
    /// commits the apps of a batch one by one adds one per app.
    ///
    /// Left out: blank entries (a new leader's first entry), membership entries, and every
    /// other command, including what the leader and the machines commit on their own while a
    /// deploy runs (housekeeping, token collection, usage, status reports, allocations,
    /// receipts, events, protocol activations), and `RollbackApp` / `DeployDecl` /
    /// `RemoveDecl`. Not counted either: entries covered by an installed snapshot and entries
    /// applied before a restart of this node (the count is in memory and starts at 0).
    ///
    /// Read it on the leader: a deploy call answers once the leader has applied its entry, so
    /// the difference between a read before the call and one after it is the number of deploy
    /// entries the call committed (a follower may not have applied the entry yet).
    #[cfg(feature = "integration-faults")]
    #[doc(hidden)]
    pub fn fixture_committed_deploy_entries(&self) -> u64 {
        self.inner
            .fixture_deploy_entries
            .load(std::sync::atomic::Ordering::SeqCst)
    }

    #[cfg(feature = "integration-faults")]
    #[doc(hidden)]
    pub fn fixture_forward_pool_counts(&self, addr: SocketAddr) -> (usize, usize) {
        self.inner.network.pool.fixture_counts(addr)
    }

    #[cfg(feature = "integration-faults")]
    #[doc(hidden)]
    pub fn fixture_on_dial_handoff(
        &self,
        addr: SocketAddr,
        change: impl FnOnce() + Send + 'static,
    ) {
        self.inner
            .network
            .pool
            .fixture_on_handoff(addr, Box::new(change));
    }

    /// How long a request waits for a leader to be known: an election normally settles
    /// within two election timeouts; a busy cluster may need a few rounds, bounded by the
    /// proposal budget.
    fn leader_wait(&self) -> Duration {
        self.inner
            .cfg
            .propose_timeout
            .max(self.inner.cfg.election_timeout_max * 2)
    }

    /// Until when a request on this node waits for a leader other than the one that `refused`
    /// it, and whether it is refused `unavailable` ([`LEAVING_NO_LEADER`]) when none shows by
    /// then (`true`).
    ///
    /// A machine that is leaving the cluster, or has left it, waits for no election (COR-018,
    /// EDGE-006, decision 36). Once its leave is committed the leader may remove it from the
    /// group at any moment, and then no leader reaches it again: a node that never received
    /// the configuration without it campaigns alone, round after round, and its view of the
    /// leader stays empty, so a request that waited for one would be refused only after the
    /// whole leader wait (the propose timeout). Its requests go to the leader it knows. With
    /// none, they are refused at once, and after a refusal they wait one [`RETRY_PAUSE`] for
    /// another leader (a leaving leader refuses writes while it hands its leadership over,
    /// [`Self::transfer_leader`]): the client asks another controller, which can take them.
    fn leader_wait_until(
        &self,
        leaders: &watch::Receiver<Option<LeaderInfo>>,
        deadline: tokio::time::Instant,
        refused: Option<(MachineId, u64)>,
    ) -> (tokio::time::Instant, bool) {
        let until = refused_wait(deadline, refused);
        let known = leaders
            .borrow()
            .as_ref()
            .is_some_and(|l| refused != Some((l.id, l.term)));
        if known || !self.leaving() {
            return (until, false);
        }
        let pause = if refused.is_some() {
            RETRY_PAUSE
        } else {
            Duration::ZERO
        };
        (until.min(tokio::time::Instant::now() + pause), true)
    }

    /// This machine is leaving the cluster or has left it: its own applied state shows it
    /// leaving, or lists it as removed.
    fn leaving(&self) -> bool {
        let me = MachineId(self.inner.me);
        self.is_removed(me)
            || self
                .inner
                .store
                .reader()
                .machine(me)
                .ok()
                .flatten()
                .is_some_and(|r| r.state == OperationalState::Leaving)
    }

    /// The leader as this node sees it, waiting until `deadline` for one. `refused` (id and
    /// term) is skipped, so a leader that just refused or could not be reached is tried again
    /// only after the leadership changed.
    async fn wait_on_leader(
        rx: &mut watch::Receiver<Option<LeaderInfo>>,
        deadline: tokio::time::Instant,
        refused: Option<(MachineId, u64)>,
    ) -> Option<LeaderInfo> {
        let wait = async {
            loop {
                if let Some(l) = rx.borrow_and_update().clone() {
                    if refused != Some((l.id, l.term)) {
                        return Some(l);
                    }
                }
                if rx.changed().await.is_err() {
                    return None;
                }
            }
        };
        tokio::time::timeout_at(deadline, wait).await.ok().flatten()
    }

    async fn forward(
        &self,
        leader: &LeaderInfo,
        leaders: &mut watch::Receiver<Option<LeaderInfo>>,
        command: Command,
        idempotency: Option<IdempotencyKey>,
    ) -> Result<Option<ForwardAnswer>> {
        let body = bytes::Bytes::from(serde_json::to_vec(&net::ForwardRequest {
            command,
            idempotency,
        })?);
        // The leader bounds its own write by `propose_timeout`; allow one round trip more.
        let limit = self.inner.cfg.propose_timeout + self.inner.cfg.election_timeout_max;
        let call = self
            .inner
            .network
            .pool
            .forward_to_leader(leader, leaders, body);
        let reply = match tokio::time::timeout(limit, call).await {
            Ok(reply) => reply,
            Err(_) => return Err(Error::unknown_outcome("forwarded proposal timed out")),
        };
        match reply {
            Ok(None) => Ok(None),
            Ok(Some((status, _, bytes))) if status.is_success() => serde_json::from_slice::<
                ForwardAnswer,
            >(&bytes)
            .map(Some)
            .map_err(|e| {
                Error::unknown_outcome(format!("undecodable answer to a forwarded proposal: {e}"))
            }),
            Ok(Some((status, headers, bytes))) => {
                let refusal = headers
                    .get(net::PROPOSAL_HEADER)
                    .and_then(|v| v.to_str().ok());
                Err(forwarded_error(
                    crate::api::client::decode_error(status.as_u16(), &bytes),
                    refusal,
                ))
            }
            // Never written: nothing was proposed; the caller may wait for another leader.
            Err(net::CallError::NotSent(e)) => Err(Error::unavailable(format!(
                "{LEADER_UNREACHABLE}: {}",
                e.message
            ))),
            // Written and not answered: the leader may have proposed it.
            Err(net::CallError::Answered(e) | net::CallError::Lost(e)) => Err(
                Error::unknown_outcome(format!("forwarding failed: {}", e.message)),
            ),
        }
    }

    /// Shares a machine's usage with the other voters, including the leader's autoscaler.
    /// A lost sample is replaced by the next one.
    pub async fn share_usage(&self, machine: MachineId, usage: &[(InstanceId, Usage)]) {
        let Ok(body) = serde_json::to_vec(usage) else {
            return;
        };
        let body = bytes::Bytes::from(body);
        let origin = machine.to_string();
        let headers = [("x-nca-usage-machine", origin.as_str())];
        self.share_telemetry(net::USAGE_PATH, &headers, body).await;
    }

    /// Hands a custom metric this voter received to every other voter (`POST
    /// /peer/v1/metric`), so any voter's metrics and whichever voter leads next hold it
    /// (COR-127). Memory only, never a log entry. Best effort, all voters at once, each
    /// call bounded: a voter that misses a push has the pusher's next one.
    pub async fn share_metric(&self, metric: &crate::scaling::CustomMetric) {
        let Ok(body) = serde_json::to_vec(metric) else {
            return;
        };
        self.share_telemetry(net::METRIC_PATH, &[], bytes::Bytes::from(body))
            .await;
    }

    async fn share_telemetry(&self, path: &str, headers: &[(&str, &str)], body: bytes::Bytes) {
        let me = self.inner.me;
        let peers: Vec<SocketAddr> = {
            let m = self.metrics();
            let mem = m.membership_config.membership();
            mem.voter_ids()
                .filter(|id| *id != me)
                .filter_map(|id| mem.get_node(&id)?.addr.parse().ok())
                .collect()
        };
        let limit = self.inner.cfg.election_timeout_max * 2;
        let calls = peers.into_iter().map(|addr| {
            let call = self.inner.network.pool.exchange(
                addr,
                hyper::Method::POST,
                path,
                headers,
                body.clone(),
            );
            async move {
                match tokio::time::timeout(limit, call).await {
                    Ok(Ok((status, _, _))) if status.is_success() => {}
                    Ok(Ok((status, _, _))) => {
                        tracing::debug!(voter = %addr, path, %status, "sharing telemetry refused");
                    }
                    Ok(Err(
                        net::CallError::NotSent(e)
                        | net::CallError::Answered(e)
                        | net::CallError::Lost(e),
                    )) => tracing::debug!(voter = %addr, path, "sharing telemetry failed: {e}"),
                    Err(_) => tracing::debug!(voter = %addr, path, "sharing telemetry timed out"),
                }
            }
        });
        futures_util::future::join_all(calls).await;
    }

    /// Leader-only: proposes an entry whose `at` the caller (a leader task) already stamped.
    /// Fails `unavailable` if this node is not the leader of `term`.
    ///
    /// A leader whose lease ran out (no quorum acknowledged it for `election_timeout_max`)
    /// refuses at once, nothing proposed. The quorum confirmation of [`Self::write_entry`]
    /// would otherwise hold the entry until the quorum is back and then commit a decision
    /// taken while this leader heard nobody (FT-015: two machines committed unreachable the
    /// moment they returned). The task decides again on its next pass.
    pub async fn propose_as_leader(&self, term: u64, entry: Entry) -> Result<Response> {
        let m = self.metrics();
        if m.current_leader != Some(self.inner.me) || m.current_term != term {
            return Err(Error::unavailable(NOT_LEADER));
        }
        if !observe_quorum(&self.inner, &QuorumSeen::of(&m, self.inner.me))
            .is_some_and(|(_, holds, _)| holds)
        {
            return Err(Error::unavailable(format!(
                "{NOT_LEADER}: no quorum confirmed this leader within its lease"
            )));
        }
        self.write_entry(entry).await
    }

    /// This node's standing with its quorum while it leads `term`; `None` otherwise. Memory
    /// only: never waits for the quorum.
    pub(crate) fn quorum_lease(&self, term: u64) -> Option<QuorumLease> {
        let seen = QuorumSeen::of(&self.inner.raft.metrics().borrow_watched(), self.inner.me);
        let (led, holds, regained_at) = observe_quorum(&self.inner, &seen)?;
        if led != term {
            return None;
        }
        Some(QuorumLease { holds, regained_at })
    }

    /// Records an append (a heartbeat included) this node accepted from leader `from`, and
    /// whether it said that leader held its quorum.
    fn heard_from(&self, from: u64, quorum: bool) {
        if let Ok(mut heard) = self.inner.heard.lock() {
            *heard = Some((from, std::time::Instant::now(), quorum));
        }
    }

    /// Test-only transport fault after a follower successfully handles an append.
    #[cfg(feature = "integration-faults")]
    #[doc(hidden)]
    pub fn inject_append_reply_loss(
        &self,
        lose: impl Fn(&openraft::raft::AppendEntriesRequest<TypeConfig>) -> bool + Send + Sync + 'static,
    ) {
        assert!(
            self.inner
                .network
                .lose_append_reply
                .set(Box::new(lose))
                .is_ok(),
            "append reply fault already installed for this Raft instance"
        );
    }

    pub fn leader(&self) -> Option<LeaderInfo> {
        leader_from(&self.metrics(), self.inner.me)
    }

    /// Changes on every leader or term change. The leader tasks runner watches it.
    pub fn leader_watch(&self) -> watch::Receiver<Option<LeaderInfo>> {
        self.inner.leader_tx.subscribe()
    }

    /// Whether this node's applied state lists `id` as removed from the cluster. Memory only:
    /// the Raft RPC path checks it without waiting on SQLite or on a read barrier.
    pub fn is_removed(&self, id: MachineId) -> bool {
        self.inner
            .removed
            .read()
            .map(|s| s.contains(&id))
            .unwrap_or(false)
    }

    /// Turns true when the Raft core stopped on its own (fatal storage or apply error).
    pub fn failed(&self) -> watch::Receiver<bool> {
        self.inner.failed_tx.subscribe()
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
        // Like `propose`: a read during an election waits for the new leader within its
        // budget. Retrying a read index is always safe.
        let deadline = tokio::time::Instant::now() + self.leader_wait();
        let mut refused: Option<(MachineId, u64)> = None;
        let mut leaders = self.leader_watch();
        let index = loop {
            let (until, last) = self.leader_wait_until(&leaders, deadline, refused);
            let leader = match Self::wait_on_leader(&mut leaders, until, refused).await {
                Some(leader) => leader,
                None if last => return Err(Error::unavailable(LEAVING_NO_LEADER)),
                None if refused.is_some() && tokio::time::Instant::now() < deadline => {
                    refused = None;
                    continue;
                }
                None => return Err(Error::unavailable("no leader")),
            };
            let r = if leader.is_self {
                self.leader_read_index().await
            } else {
                let env = net::Envelope {
                    from: self.inner.me,
                    to: leader.id.0,
                    body: net::RpcRequest::ReadIndex,
                };
                let call = net::call(
                    &self.inner.network.pool,
                    leader.addr,
                    &env,
                    self.inner.cfg.propose_timeout,
                    self.webhook_protocol_active(),
                    self.cron_replay_active(),
                    self.guarded_scale_active(),
                    self.conditional_delete_active(),
                    self.lifecycle_events_active(),
                    self.machine_suspicion_active(),
                    self.worker_receipts_active(),
                    self.route_receipts_active(),
                    self.volume_receipts_active(),
                    self.machine_idle_active(),
                    self.job_volume_receipts_active(),
                    self.pod_restarts_active(),
                    self.cell_drain_active(),
                    self.cell_transitions_active(),
                    self.scoped_roles_active(),
                );
                // The answer of a leader that died never comes: the next one is asked as soon
                // as it is known.
                let answer = tokio::select! {
                    answer = call => answer,
                    _ = changed_from(&mut leaders, &leader) => {
                        Err(Error::unavailable("the leader changed"))
                    }
                };
                match answer {
                    Ok(net::RpcResponse::ReadIndex(i)) => Ok(i),
                    Ok(_) => Err(Error::unavailable("bad read index reply")),
                    Err(e) => Err(e),
                }
            };
            match r {
                Ok(i) => break i,
                // The leader answers `gone` to a ReadIndex only about the sender: this
                // machine was removed. The read may serve another machine (a `confirm=1` view
                // poll, a member check), and `gone` there means "you were removed" (rule "Boot
                // fencing"): passed on, it would fence a machine that is still in the
                // cluster. A removed voter serves no reads; the caller tries another voter.
                Err(e) if e.code == ErrorCode::Gone => {
                    return Err(Error::unavailable(format!(
                        "this voter serves no reads: {}",
                        e.message
                    )));
                }
                Err(e) if is_not_leader(&e) && tokio::time::Instant::now() < deadline => {
                    refused = Some((leader.id, leader.term));
                }
                // Transport trouble or a slow quorum: ask again shortly (the leader as this
                // node sees it changes once an election ran). A machine that is leaving does
                // not ask again ([`Self::leader_wait_until`]).
                Err(e)
                    if e.code == ErrorCode::Unavailable
                        && tokio::time::Instant::now() < deadline
                        && !self.leaving() =>
                {
                    tokio::time::sleep_until(
                        deadline.min(tokio::time::Instant::now() + RETRY_PAUSE),
                    )
                    .await;
                }
                Err(e) => return Err(e),
            }
        };
        // Wait until this node has applied up to the read index. A machine that is leaving may
        // be removed from the group before the index reaches it, and then never applies it:
        // it waits at most one election timeout, as [`Self::wait_applied`] does, and the read
        // is refused (COR-018/EDGE-006: a write that reads first is answered promptly).
        // Observe and wait on the same watch. SQLite can publish its apply
        // notification before Raft publishes last_applied. Waiting for the
        // next SQLite change in that gap used to add a 50 ms poll delay.
        let mut metrics = self.inner.raft.metrics();
        let caught_up = |m: &Metrics| m.last_applied.map_or(0, |l| l.index) >= index;
        if caught_up(&metrics.borrow_watched()) {
            return Ok(());
        }
        let mut wait = self.inner.cfg.propose_timeout;
        if self.leaving() {
            wait = wait.min(self.inner.cfg.election_timeout_max);
        }
        let reached = async {
            while metrics.changed().await.is_ok() {
                if caught_up(&metrics.borrow_watched()) {
                    return Ok(());
                }
            }
            Err(Error::unavailable("read barrier: raft stopped"))
        };
        tokio::time::timeout(wait, reached)
            .await
            .map_err(|_| Error::unavailable("read barrier: this node lags the leader"))?
    }

    /// The leader, the membership and whether a quorum is reachable, read from one metrics
    /// update so a leader election cannot splice two different views into a single cluster
    /// status response. Memory only, never a read barrier: it answers without a quorum.
    ///
    /// Reachable: on the leader, a quorum acknowledged it within one leader lease
    /// (`election_timeout_max`, the test OpenRaft applies before it accepts a write; a single
    /// voter always); elsewhere, a leader is known, this node accepted an append from it within
    /// one lease, and that append said the leader passed the same test when it sent it (every
    /// append carries [`QuorumTrack::holds`], heartbeats included).
    ///
    /// The leader turns false at most one lease after its quorum stops answering. Any other
    /// controller (a follower or a standby) turns false at most one lease after the leader stops
    /// reaching it, and, while it still hears the leader, on the leader's first heartbeat after
    /// the leader turned false: at most one heartbeat interval (`raft_heartbeat`) plus that
    /// heartbeat's delivery later than the leader. Both turn true again with the first
    /// acknowledgement or heartbeat after the quorum is back.
    pub(crate) fn status_view(&self) -> (Option<LeaderInfo>, Membership, bool) {
        let (leader, membership, seen) = {
            let metrics = self.inner.raft.metrics();
            let m = metrics.borrow_watched();
            (
                leader_from(&m, self.inner.me),
                membership_from(&m),
                QuorumSeen::of(&m, self.inner.me),
            )
        };
        let lease = self.inner.cfg.election_timeout_max;
        let quorum = match &leader {
            Some(l) if l.is_self => {
                observe_quorum(&self.inner, &seen).is_some_and(|(_, holds, _)| holds)
            }
            Some(l) => self
                .inner
                .heard
                .lock()
                .ok()
                .is_some_and(|heard| hears_quorum(*heard, l.id.0, lease)),
            None => false,
        };
        (leader, membership, quorum)
    }

    pub fn membership(&self) -> Membership {
        membership_from(&self.metrics())
    }

    /// Membership log index to include in a coordinated format activation.
    pub fn membership_index(&self) -> Option<LogIndex> {
        self.metrics()
            .membership_config
            .log_id()
            .as_ref()
            .map(|id| id.index)
    }

    pub(crate) fn webhook_protocol_active(&self) -> bool {
        self.inner.store.webhook_protocol_active()
    }

    pub(crate) fn cron_replay_active(&self) -> bool {
        self.inner.store.cron_replay_active()
    }

    pub(crate) fn guarded_scale_active(&self) -> bool {
        self.inner.store.guarded_scale_active()
    }

    pub(crate) fn conditional_delete_active(&self) -> bool {
        self.inner.store.conditional_delete_active()
    }

    pub(crate) fn lifecycle_events_active(&self) -> bool {
        self.inner.store.lifecycle_events_active()
    }

    pub(crate) fn machine_suspicion_active(&self) -> bool {
        self.inner.store.machine_suspicion_active()
    }

    pub(crate) fn worker_receipts_active(&self) -> bool {
        self.inner.store.worker_receipts_active()
    }

    pub(crate) fn route_receipts_active(&self) -> bool {
        self.inner.store.route_receipts_active()
    }

    pub(crate) fn volume_receipts_active(&self) -> bool {
        self.inner.store.volume_receipts_active()
    }

    pub(crate) fn machine_idle_active(&self) -> bool {
        self.inner.store.machine_idle_active()
    }

    async fn require_machine_idle_peer(&self, addr: SocketAddr) -> Result<()> {
        self.require_protocol_peer(addr, net::MACHINE_IDLE_HEADER, net::MACHINE_IDLE_VERSION)
            .await
    }

    pub(crate) fn job_volume_receipts_active(&self) -> bool {
        self.inner.store.job_volume_receipts_active()
    }

    pub(crate) fn pod_restarts_active(&self) -> bool {
        self.inner.store.pod_restarts_active()
    }

    async fn require_pod_restarts_peer(&self, addr: SocketAddr) -> Result<()> {
        self.require_protocol_peer(addr, net::POD_RESTARTS_HEADER, net::POD_RESTARTS_VERSION)
            .await
    }

    async fn require_job_volume_receipts_peer(&self, addr: SocketAddr) -> Result<()> {
        self.require_protocol_peer(
            addr,
            net::JOB_VOLUME_RECEIPTS_HEADER,
            net::JOB_VOLUME_RECEIPTS_VERSION,
        )
        .await
    }

    async fn require_volume_receipts_peer(&self, addr: SocketAddr) -> Result<()> {
        self.require_protocol_peer(
            addr,
            net::VOLUME_RECEIPTS_HEADER,
            net::VOLUME_RECEIPTS_VERSION,
        )
        .await
    }

    async fn require_route_receipts_peer(&self, addr: SocketAddr) -> Result<()> {
        self.require_protocol_peer(
            addr,
            net::ROUTE_RECEIPTS_HEADER,
            net::ROUTE_RECEIPTS_VERSION,
        )
        .await
    }

    async fn require_worker_receipts_peer(&self, addr: SocketAddr) -> Result<()> {
        self.require_protocol_peer(
            addr,
            net::WORKER_RECEIPTS_HEADER,
            net::WORKER_RECEIPTS_VERSION,
        )
        .await
    }

    pub(crate) fn cell_drain_active(&self) -> bool {
        self.inner.store.cell_drain_active()
    }

    pub(crate) fn cell_transitions_active(&self) -> bool {
        self.inner.store.cell_transitions_active()
    }

    async fn require_cell_transitions_peer(&self, addr: SocketAddr) -> Result<()> {
        self.require_protocol_peer(
            addr,
            net::CELL_TRANSITIONS_HEADER,
            net::CELL_TRANSITIONS_VERSION,
        )
        .await
    }

    pub(crate) fn scoped_roles_active(&self) -> bool {
        self.inner.store.scoped_roles_active()
    }

    async fn require_scoped_role_peer(&self, addr: SocketAddr) -> Result<()> {
        self.require_protocol_peer(addr, net::SCOPED_ROLE_HEADER, net::SCOPED_ROLE_VERSION)
            .await
    }

    async fn require_cell_drain_peer(&self, addr: SocketAddr) -> Result<()> {
        self.require_protocol_peer(addr, net::CELL_DRAIN_HEADER, net::CELL_DRAIN_VERSION)
            .await
    }

    async fn require_suspicion_peer(&self, addr: SocketAddr) -> Result<()> {
        self.require_protocol_peer(
            addr,
            net::MACHINE_SUSPICION_HEADER,
            net::MACHINE_SUSPICION_VERSION,
        )
        .await
    }

    async fn require_lifecycle_peer(&self, addr: SocketAddr) -> Result<()> {
        self.require_protocol_peer(
            addr,
            net::LIFECYCLE_EVENTS_HEADER,
            net::LIFECYCLE_EVENTS_VERSION,
        )
        .await
    }

    pub(crate) fn pagination_epoch(&self) -> i64 {
        self.inner.store.pagination_epoch()
    }

    pub(crate) async fn require_webhook_peer(&self, addr: SocketAddr) -> Result<()> {
        self.require_protocol_peer(
            addr,
            net::WEBHOOK_PROTOCOL_HEADER,
            net::WEBHOOK_PROTOCOL_VERSION,
        )
        .await
    }

    async fn require_cron_peer(&self, addr: SocketAddr) -> Result<()> {
        self.require_protocol_peer(addr, net::CRON_REPLAY_HEADER, net::CRON_REPLAY_VERSION)
            .await
    }

    async fn require_guarded_scale_peer(&self, addr: SocketAddr) -> Result<()> {
        self.require_protocol_peer(addr, net::GUARDED_SCALE_HEADER, net::GUARDED_SCALE_VERSION)
            .await
    }

    async fn require_conditional_delete_peer(&self, addr: SocketAddr) -> Result<()> {
        self.require_protocol_peer(
            addr,
            net::CONDITIONAL_DELETE_HEADER,
            net::CONDITIONAL_DELETE_VERSION,
        )
        .await
    }

    async fn require_protocol_peer(
        &self,
        addr: SocketAddr,
        header: &str,
        version: &str,
    ) -> Result<()> {
        let pool = self.peer_pool();
        let call = pool.exchange(
            addr,
            hyper::Method::GET,
            net::WEBHOOK_PROTOCOL_PATH,
            &[],
            bytes::Bytes::new(),
        );
        match tokio::time::timeout(self.inner.cfg.propose_timeout, call).await {
            Ok(Ok((status, headers, _)))
                if status.is_success()
                    && headers.get(header).and_then(|v| v.to_str().ok()) == Some(version) =>
            {
                Ok(())
            }
            _ => Err(Error::unavailable(format!(
                "peer {addr} has not verified {header} support"
            ))),
        }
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
        if !self
            .inner
            .store
            .reader()
            .machine_identity(id)?
            .is_some_and(|(_, control)| control)
        {
            return Err(Error::forbidden(
                "only a control-plane identity may become a Raft learner",
            ));
        }
        let current = membership_from(&m);
        if current.voters.contains(&id) || current.learners.contains(&id) {
            return Ok(());
        }
        // A newly elected leader may not have applied the first bounded entry when
        // membership control starts. Check the serving position before admitting a learner.
        if !self.guarded_scale_active()
            || !self.conditional_delete_active()
            || !self.lifecycle_events_active()
            || !self.machine_suspicion_active()
            || !self.worker_receipts_active()
            || !self.route_receipts_active()
            || !self.volume_receipts_active()
            || !self.machine_idle_active()
            || !self.job_volume_receipts_active()
            || !self.pod_restarts_active()
            || !self.cell_drain_active()
            || !self.cell_transitions_active()
            || !self.scoped_roles_active()
        {
            self.read_barrier().await?;
        }
        if self.webhook_protocol_active() {
            self.require_webhook_peer(addr).await?;
        }
        if self.cron_replay_active() {
            self.require_cron_peer(addr).await?;
        }
        if self.guarded_scale_active() {
            self.require_guarded_scale_peer(addr).await?;
        }
        if self.conditional_delete_active() {
            self.require_conditional_delete_peer(addr).await?;
        }
        if self.lifecycle_events_active() {
            self.require_lifecycle_peer(addr).await?;
        }
        if self.machine_suspicion_active() {
            self.require_suspicion_peer(addr).await?;
        }
        if self.worker_receipts_active() {
            self.require_worker_receipts_peer(addr).await?;
        }
        if self.route_receipts_active() {
            self.require_route_receipts_peer(addr).await?;
        }
        if self.volume_receipts_active() {
            self.require_volume_receipts_peer(addr).await?;
        }
        if self.machine_idle_active() {
            self.require_machine_idle_peer(addr).await?;
        }
        if self.job_volume_receipts_active() {
            self.require_job_volume_receipts_peer(addr).await?;
        }
        if self.pod_restarts_active() {
            self.require_pod_restarts_peer(addr).await?;
        }
        if self.cell_drain_active() {
            self.require_cell_drain_peer(addr).await?;
        }
        if self.cell_transitions_active() {
            self.require_cell_transitions_peer(addr).await?;
        }
        if self.scoped_roles_active() {
            self.require_scoped_role_peer(addr).await?;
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

    /// (1.1.0, decision 56) Replication progress as a liveness input: whether member `id`
    /// acknowledged this leader within `window` (`Some(false)` before its first
    /// acknowledgement in this term). `None` when this node is not the leader or `id` is no
    /// Raft member.
    pub(crate) fn acked_within(&self, id: MachineId, window: std::time::Duration) -> Option<bool> {
        use openraft::Instant;
        let m = self.metrics();
        if m.current_leader != Some(self.inner.me) {
            return None;
        }
        match m.heartbeat.as_ref()?.get(&id.0)? {
            Some(at) => {
                let at: openraft::TokioInstant = **at;
                Some(openraft::TokioInstant::now() - at <= window)
            }
            None => Some(false),
        }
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
        if !self
            .inner
            .store
            .reader()
            .machine_identity(id)?
            .is_some_and(|(_, control)| control)
        {
            return Err(Error::forbidden(
                "only a control-plane identity may become a Raft voter",
            ));
        }
        if !caught_up(&m, self.inner.me, id.0, &self.inner.cfg) {
            return Err(Error::conflict(format!("standby {id} has not caught up")));
        }
        if !self.guarded_scale_active()
            || !self.conditional_delete_active()
            || !self.lifecycle_events_active()
            || !self.machine_suspicion_active()
            || !self.worker_receipts_active()
            || !self.route_receipts_active()
            || !self.volume_receipts_active()
            || !self.machine_idle_active()
            || !self.job_volume_receipts_active()
            || !self.pod_restarts_active()
            || !self.cell_drain_active()
            || !self.cell_transitions_active()
            || !self.scoped_roles_active()
        {
            self.read_barrier().await?;
        }
        if self.webhook_protocol_active()
            || self.cron_replay_active()
            || self.guarded_scale_active()
            || self.conditional_delete_active()
            || self.lifecycle_events_active()
            || self.machine_suspicion_active()
            || self.worker_receipts_active()
            || self.route_receipts_active()
            || self.volume_receipts_active()
            || self.machine_idle_active()
            || self.job_volume_receipts_active()
            || self.pod_restarts_active()
            || self.cell_drain_active()
            || self.cell_transitions_active()
            || self.scoped_roles_active()
        {
            let addr = self
                .node_addr(id)
                .ok_or_else(|| Error::unavailable("standby has no address"))?;
            if self.webhook_protocol_active() {
                self.require_webhook_peer(addr).await?;
            }
            if self.cron_replay_active() {
                self.require_cron_peer(addr).await?;
            }
            if self.guarded_scale_active() {
                self.require_guarded_scale_peer(addr).await?;
            }
            if self.conditional_delete_active() {
                self.require_conditional_delete_peer(addr).await?;
            }
            if self.lifecycle_events_active() {
                self.require_lifecycle_peer(addr).await?;
            }
            if self.machine_suspicion_active() {
                self.require_suspicion_peer(addr).await?;
            }
            if self.worker_receipts_active() {
                self.require_worker_receipts_peer(addr).await?;
            }
            if self.route_receipts_active() {
                self.require_route_receipts_peer(addr).await?;
            }
            if self.volume_receipts_active() {
                self.require_volume_receipts_peer(addr).await?;
            }
            if self.machine_idle_active() {
                self.require_machine_idle_peer(addr).await?;
            }
            if self.job_volume_receipts_active() {
                self.require_job_volume_receipts_peer(addr).await?;
            }
            if self.pod_restarts_active() {
                self.require_pod_restarts_peer(addr).await?;
            }
            if self.cell_drain_active() {
                self.require_cell_drain_peer(addr).await?;
            }
            if self.cell_transitions_active() {
                self.require_cell_transitions_peer(addr).await?;
            }
            if self.scoped_roles_active() {
                self.require_scoped_role_peer(addr).await?;
            }
        }
        self.change(ChangeMembers::AddVoterIds(BTreeSet::from([id.0])))
            .await
    }

    /// Hands this leader's leadership to the voter `to` (a leader that leaves gives up its
    /// seat only once another voter leads). Returns once requested: the new leader shows in
    /// [`Self::leader_watch`]. If `to` has not taken over within an election timeout, this node
    /// steps down and an election runs.
    pub async fn transfer_leader(&self, to: MachineId) -> Result<()> {
        let _guard = self.inner.membership_lock.lock().await;
        let m = self.require_leader()?;
        if to.0 == self.inner.me || !membership_from(&m).voters.contains(&to) {
            return Err(Error::conflict(format!(
                "machine {to} is not another voter: leadership cannot go to it"
            )));
        }
        if !caught_up(&m, self.inner.me, to.0, &self.inner.cfg) {
            return Err(Error::conflict(format!("voter {to} has not caught up")));
        }
        // Writes this leader holds must be answered before it hands over: once the new leader
        // removes it from the membership nothing replicates to it any more, so it would never
        // learn that they committed and their callers would wait out the propose timeout.
        // New writes are refused "not the leader" meanwhile (nothing proposed, retried on the
        // next leader at once); the gate reopens when this returns, by which time OpenRaft
        // already refuses writes as not the leader (the request is queued before them).
        self.inner.writes.send_modify(|g| g.handing_over = true);
        let _reopen = Reopen(&self.inner.writes);
        let mut writes = self.inner.writes.subscribe();
        let drained = writes.wait_for(|g| g.in_flight == 0);
        if tokio::time::timeout(self.inner.cfg.propose_timeout, drained)
            .await
            .is_err()
        {
            return Err(Error::unavailable(
                "writes in flight did not end: leadership is not handed over",
            ));
        }
        // The target only takes over with this leader's whole log: wait for it to match the
        // last entry (one election timeout at most), else the hand-over would be ignored.
        let deadline = tokio::time::Instant::now() + self.inner.cfg.election_timeout_max;
        loop {
            let m = self.require_leader()?;
            let last = m.last_log_index.unwrap_or(0);
            let matched = m
                .replication
                .as_ref()
                .and_then(|r| r.get(&to.0))
                .and_then(|l| l.as_ref().map(|l| l.index))
                .unwrap_or(0);
            if matched >= last {
                break;
            }
            if tokio::time::Instant::now() >= deadline {
                return Err(Error::conflict(format!("voter {to} has not caught up")));
            }
            tokio::time::sleep(Duration::from_millis(5)).await;
        }
        let mut leaders = self.leader_watch();
        self.inner
            .raft
            .trigger()
            .transfer_leader(to.0)
            .await
            .map_err(|e| Error::unavailable(format!("raft: {e}")))?;
        // The gate stays closed until another node leads (or this one stepped down), at most
        // two election timeouts: a write that reached this node after the request would
        // otherwise be appended at the old term and either be lost with it or wait out the
        // propose timeout. Refused "not the leader" instead, it goes to the new leader as soon
        // as the watch shows it (COR-018/EDGE-006).
        let stepped_down = leaders.wait_for(|l| !l.as_ref().is_some_and(|l| l.is_self));
        let _ = tokio::time::timeout(self.inner.cfg.election_timeout_max * 2, stepped_down).await;
        Ok(())
    }

    /// Leader-only check of the leave of `leaving` (G09_QuorumPreserved): when it is a voter,
    /// the other voters that still answer this leader must be a majority of the voters left.
    /// "Answer" is Raft's own evidence, not gossip: a heartbeat or append acknowledged after
    /// this check began (the leader counts itself), so a voter killed a moment ago no longer
    /// counts once one heartbeat round passed. Waits for that round, at most one minimum
    /// election timeout. A voter that is itself leaving does not count. The leave of the only
    /// voter is decided by the caller (a standby must take its seat), so it passes here.
    async fn voter_leave_keeps_quorum(&self, leaving: MachineId) -> Result<()> {
        use openraft::Instant;
        let m = self.require_leader()?;
        let voters = membership_from(&m).voters;
        if !voters.contains(&leaving) {
            return Ok(());
        }
        let reader = self.inner.store.reader();
        let is_leaving = |id: MachineId| -> Result<bool> {
            Ok(reader
                .machine(id)?
                .is_some_and(|r| r.state == OperationalState::Leaving))
        };
        let others = voters.len() - 1;
        if others == 0 || is_leaving(leaving)? {
            // The only voter, or already leaving (the command changes nothing).
            return Ok(());
        }
        let mut rest = Vec::new();
        for v in voters.into_iter().filter(|v| *v != leaving) {
            if !is_leaving(v)? {
                rest.push(v);
            }
        }
        let since = openraft::TokioInstant::now();
        let deadline = tokio::time::Instant::now() + self.inner.cfg.election_timeout_min;
        loop {
            let m = self.require_leader()?;
            let answered = rest
                .iter()
                .filter(|v| {
                    v.0 == self.inner.me
                        || matches!(
                            m.heartbeat.as_ref().and_then(|h| h.get(&v.0)),
                            Some(Some(at)) if **at >= since
                        )
                })
                .count();
            if 2 * answered > others {
                return Ok(());
            }
            if tokio::time::Instant::now() >= deadline {
                return Err(Error::conflict(format!(
                    "machine {leaving} cannot leave: only {answered} of the other {others} \
                     voters answer the leader, so the cluster would lose its quorum. Bring the \
                     other controllers back first"
                )));
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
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
            net::RpcRequest::Append(req, quorum) if *req.vote.leader_id().node_id() == from.0 => {
                // Start timing before OpenRaft can install membership from this log.
                if !req.entries.is_empty() {
                    self.activate_ticker();
                }
                let t = std::time::Instant::now();
                let r = raft.append_entries(req).await.map_err(fatal)?;
                crate::probe::RPC_APPEND_IN.since(t);
                if !matches!(r, Err(openraft::raft::AppendError::HigherVote(_))) {
                    self.heard_from(from.0, quorum);
                }
                net::RpcResponse::Append(r.map_err(Into::into))
            }
            net::RpcRequest::Vote(req) if *req.vote.leader_id().node_id() == from.0 => {
                let t = std::time::Instant::now();
                let r = raft.vote(req).await.map_err(fatal)?;
                crate::probe::RPC_VOTE_IN.since(t);
                net::RpcResponse::Vote(r)
            }
            net::RpcRequest::Snapshot { vote, meta, data }
                if *vote.leader_id().node_id() == from.0 =>
            {
                self.activate_ticker();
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
            net::RpcRequest::TransferLeader(req)
                if *req.from_leader().leader_id().node_id() == from.0 =>
            {
                net::RpcResponse::TransferLeader(
                    raft.handle_transfer_leader(req)
                        .await
                        .map_err(|e| Error::unavailable(format!("raft: {e}")))?,
                )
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
    ) -> Result<ForwardAnswer> {
        for command in proposal_commands(&entry_command)? {
            match command {
                Command::ActivateLifecycleEvents { .. } | Command::ActivateCellLifecycle { .. } => {
                    return Err(Error::forbidden(
                        "lifecycle activation is internal to the leader",
                    ));
                }
                Command::ActivateMachineIdle { .. } => {
                    return Err(Error::forbidden(
                        "machine idle activation is internal to the leader",
                    ));
                }
                Command::ActivateMachineSuspicion { .. }
                | Command::ObserveMachineSuspicion { .. }
                | Command::ReleaseUnacknowledged { .. } => {
                    return Err(Error::forbidden(
                        "suspicion requires a local leader observation",
                    ));
                }
                Command::ActivateWorkerReceipts { .. }
                | Command::RecordPodStart { .. }
                | Command::RecordPodRestart { .. }
                | Command::ActivateRouteReceipts { .. }
                | Command::RecordRouteReady { .. }
                | Command::ActivateVolumeReceipts { .. }
                | Command::ActivateJobVolumeReceipts { .. }
                | Command::ActivatePodRestarts { .. }
                | Command::ActivateCellTransitions { .. }
                | Command::LocalDiskDeleted { .. }
                | Command::RecordVolumeReceipt { .. } => {
                    return Err(Error::forbidden(
                        "worker receipts require the original enrolled peer",
                    ));
                }
                Command::AppendEvent { event_type, .. }
                    if event_type == event_type::MACHINE_SUSPECTED =>
                {
                    return Err(Error::forbidden(
                        "suspicion requires a local leader observation",
                    ));
                }
                Command::AppendEvent { event_type, .. }
                    if matches!(
                        event_type.as_str(),
                        event_type::POD_STARTED
                            | event_type::ROUTE_READY
                            | event_type::ROUTE_FAILED
                            | event_type::VOLUME_ATTACHED
                            | event_type::VOLUME_DETACHED
                            | event_type::VOLUME_FAILED
                            | event_type::MACHINE_IDLE
                    ) =>
                {
                    return Err(Error::forbidden(
                        "worker observation events require their committed cause",
                    ));
                }
                Command::ScalePodBounded { .. } => {
                    return Err(Error::forbidden("guarded scale is selected by the leader"));
                }
                Command::WebhookProtocol { action }
                    if !matches!(action, WebhookCommand::Activate { .. }) =>
                {
                    return Err(Error::forbidden(
                        "webhook dispatch commands are internal to the leader",
                    ));
                }
                Command::RecordCronOccurrence { .. }
                | Command::RecordNextCronOccurrence { .. }
                | Command::AdvanceCronSweep { .. } => {
                    return Err(Error::forbidden(
                        "cron sweep commands are internal to the leader",
                    ));
                }
                _ => {}
            }
        }
        // Never forwards again: a proposal makes at most one hop.
        self.require_leader()?;
        let (response, index) = self
            .write_entry_at(Entry {
                at: now_ms(),
                idempotency,
                command: entry_command,
            })
            .await?;
        tracing::debug!(index, "committed a write another controller forwarded");
        Ok(ForwardAnswer { response, index })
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

/// A nested command must pass format checks before serialization into Raft.
fn proposal_commands(command: &Command) -> Result<&[Command]> {
    let Command::Batch { commands } = command else {
        return Ok(std::slice::from_ref(command));
    };
    for command in commands {
        match command {
            Command::Batch { .. } => return Err(Error::invalid("a batch cannot contain a batch")),
            Command::ActivateCronReplay { .. }
            | Command::ActivateMachineSuspicion { .. }
            | Command::ActivateCellLifecycle { .. }
            | Command::ActivateWorkerReceipts { .. }
            | Command::ActivateRouteReceipts { .. }
            | Command::ActivateVolumeReceipts { .. }
            | Command::ActivateMachineIdle { .. }
            | Command::ActivateJobVolumeReceipts { .. }
            | Command::ActivatePodRestarts { .. }
            | Command::ActivateCellTransitions { .. }
            | Command::ScalePodBounded { .. }
            | Command::DeleteResourceIfMatch { .. }
            | Command::WebhookProtocol {
                action: WebhookCommand::Activate { .. },
            } => {
                return Err(Error::invalid(
                    "protocol activation must be a standalone command",
                ));
            }
            _ => {}
        }
    }
    Ok(commands)
}

/// The leader this node knows could not be reached and nothing was sent to it.
const LEADER_UNREACHABLE: &str = "leader unreachable";
/// A request on a machine that is leaving the cluster, which knows no leader to send it to
/// ([`RaftHandle::leader_wait_until`]): nothing was proposed.
const LEAVING_NO_LEADER: &str = "this machine is leaving the cluster and knows no leader to send \
     the request to: send it to another controller";
/// Pause before asking an unreachable leader again, or one that refused as not the leader.
const RETRY_PAUSE: Duration = Duration::from_millis(100);

/// Until when a request waits for a leader other than the one that `refused` it (as not the
/// leader, nothing proposed), within its `deadline`: one [`RETRY_PAUSE`], after which it asks
/// that leader again. A refusal does not always mean another node leads: a node just elected
/// refuses until OpenRaft set up its term, and a leader handing over refuses until the next
/// one is known ([`RaftHandle::transfer_leader`]); waiting the whole budget for a change that
/// never comes would fail the request after the propose timeout.
fn refused_wait(
    deadline: tokio::time::Instant,
    refused: Option<(MachineId, u64)>,
) -> tokio::time::Instant {
    match refused {
        Some(_) => deadline.min(tokio::time::Instant::now() + RETRY_PAUSE),
        None => deadline,
    }
}

fn is_unreachable(e: &Error) -> bool {
    e.code == ErrorCode::Unavailable && e.message.starts_with(LEADER_UNREACHABLE)
}

fn is_not_leader(e: &Error) -> bool {
    e.code == ErrorCode::Unavailable && e.message.starts_with(NOT_LEADER)
}

/// What the leader tells a forwarding follower about a proposal it answers with error `e`
/// ([`net::PROPOSAL_HEADER`]): every error of the propose route except `unknown_outcome` is
/// answered before anything is appended (v2.md §5: `503` means not proposed), so it is a
/// refusal, [`net::REFUSED_NOT_LEADER`] when another leader may take the proposal. `None`:
/// the outcome is unknown.
pub(crate) fn proposal_refusal(e: &Error) -> Option<&'static str> {
    match e.code {
        ErrorCode::UnknownOutcome => None,
        _ if is_not_leader(e) => Some(net::REFUSED_NOT_LEADER),
        _ => Some(net::REFUSED),
    }
}

/// The follower's error for the leader's error answer `e` to a forwarded proposal, with the
/// leader's [`net::PROPOSAL_HEADER`] (`refusal`). A refusal keeps its code, so a `503` stays
/// `503 unavailable` (nothing was proposed); a refusal as not the leader is retried on the next
/// leader. An answer the leader did not mark as a refusal leaves the outcome unknown unless its
/// code says what happened: `504` is `unknown_outcome`, and so is a `503` the leader's propose
/// route did not answer itself (a proxy, a stopping server).
fn forwarded_error(e: Error, refusal: Option<&str>) -> Error {
    // The leader's peer authentication fenced this machine (removed from the group while its
    // daemon still runs): nothing was proposed, and another controller can take the write
    // (COR-018/EDGE-006).
    if e.code == ErrorCode::Gone {
        return Error::unavailable(
            "this machine has left the cluster: send the request to another controller",
        );
    }
    match refusal {
        Some(net::REFUSED_NOT_LEADER) if e.code == ErrorCode::Unavailable => {
            if e.message.starts_with(NOT_LEADER) {
                e
            } else {
                Error::unavailable(format!("{NOT_LEADER}: {}", e.message))
            }
        }
        Some(net::REFUSED_NOT_LEADER | net::REFUSED) => e,
        // Not a refusal of the leader's: a definite answer keeps its code, an unavailable one
        // may have come after the leader received the proposal.
        _ if e.code == ErrorCode::Unavailable => {
            Error::unknown_outcome(format!("forwarding failed: {}", e.message))
        }
        _ => e,
    }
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

/// A follower's or standby's reading of the quorum ([`RaftHandle::status_view`]): the append
/// it accepted last, `heard`, came from `leader` within one `lease` and said that leader held
/// its quorum.
fn hears_quorum(
    heard: Option<(u64, std::time::Instant, bool)>,
    leader: u64,
    lease: Duration,
) -> bool {
    heard.is_some_and(|(id, at, quorum)| quorum && id == leader && at.elapsed() < lease)
}

/// Publishes leader changes to `leader_tx` until the Raft node stops.
async fn watch_metrics(inner: std::sync::Weak<RaftInner>) {
    let (mut rx, me) = match inner.upgrade() {
        Some(i) => (i.raft.metrics(), i.me),
        None => return,
    };
    loop {
        let (info, fatal, seen) = {
            let m = rx.borrow_watched();
            (
                leader_from(&m, me),
                m.running_state.as_ref().err().map(|e| e.to_string()),
                QuorumSeen::of(&m, me),
            )
        };
        let Some(i) = inner.upgrade() else { return };
        if let Some(e) = fatal {
            core_stopped(&i, &e);
            return;
        }
        // OpenRaft publishes metrics on every turn of its core loop: this sees a term start
        // and each quorum acknowledgement when they happen.
        observe_quorum(&i, &seen);
        i.leader_tx.send_if_modified(|cur| {
            if *cur != info {
                *cur = info;
                true
            } else {
                false
            }
        });
        drop(i);
        if rx.changed().await.is_err() {
            // The core is gone without our shutdown (which stops this watcher first).
            if let Some(i) = inner.upgrade() {
                core_stopped(&i, "the raft core stopped");
            }
            return;
        }
    }
}

/// A Raft core that died must not leave a node that looks alive: nobody is leader as far as
/// this node knows (proposals answer `unavailable`), and [`RaftHandle::failed`] tells the
/// node to stop so the process can be restarted from disk.
fn core_stopped(i: &RaftInner, why: &str) {
    tracing::error!(error = %why, "the raft core stopped; this node stops");
    i.leader_tx.send_replace(None);
    i.failed_tx.send_replace(true);
}

#[allow(unused)]
fn _assert_send(h: &RaftHandle) {
    fn is_send<T: Send>(_: T) {}
    is_send(h.propose(Command::ExpireIdempotency, None));
    let _: Option<ClientWriteResponse<TypeConfig>> = None;
}

#[cfg(test)]
mod quorum_reading {
    use super::*;
    use openraft::Instant as _;

    #[test]
    fn appends_carry_the_leaders_lease_and_followers_report_only_that() {
        let lease = Duration::from_secs(2);
        let now = openraft::TokioInstant::now();
        let track = |acked: Duration, alone| QuorumTrack {
            term: Some(7),
            acked: Some(now - acked),
            regained: None,
            alone,
        };
        // The leader's side: an acknowledgement within one lease, the only voter, or a term the
        // track has not observed yet (just won) holds; an acknowledgement one lease old does not.
        assert!(track(Duration::from_millis(1_900), false).holds(7, now, lease));
        assert!(!track(lease, false).holds(7, now, lease));
        assert!(track(Duration::from_secs(60), true).holds(7, now, lease));
        assert!(track(Duration::from_secs(60), false).holds(8, now, lease));
        assert!(QuorumTrack::default().holds(1, now, lease));

        // A follower or standby: true only while the last append came from the leader within
        // one lease and said it held its quorum.
        let at = std::time::Instant::now();
        assert!(hears_quorum(Some((1, at, true)), 1, lease));
        assert!(!hears_quorum(Some((1, at, false)), 1, lease));
        assert!(!hears_quorum(Some((2, at, true)), 1, lease));
        assert!(!hears_quorum(Some((1, at - lease, true)), 1, lease));
        assert!(!hears_quorum(None, 1, lease));
    }
}
