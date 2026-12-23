//! Raft RPC over the peer API: one JSON envelope per call, `POST /peer/v1/raft`, sent with
//! the machine certificate over a [`Pool`] of persistent HTTP/1.1 connections. The receiving
//! side is [`super::RaftHandle::handle_rpc`], which the peer router calls after verifying the
//! cluster certificate; it accepts a message only when the authenticated caller is the sender
//! the message names (the leader or candidate in its vote).
//!
//! Why a pool: OpenRaft bounds every heartbeat by the heartbeat interval itself. A fresh TCP
//! and TLS handshake per RPC does not fit in that budget under load, so heartbeats failed,
//! followers heard nothing while the log was idle, and the cluster kept electing new
//! leaders. Connections are now reused; each RPC holds one connection exclusively (HTTP/1.1
//! has one request in flight per connection), so a heartbeat never waits behind a snapshot
//! or a large append: it takes another idle connection or dials one. A dial runs in its own
//! task under [`crate::api::client::CONNECT_TIMEOUT`]; if the RPC that asked for it gives up
//! first, the finished connection is kept for the next RPC instead of being thrown away.

use super::sm::{Snapshot, SnapshotBytes};
use super::{LeaderInfo, TypeConfig, changed_from};
use bytes::Bytes;
use http_body_util::{BodyExt, Full, Limited};
use hyper::client::conn::http1::SendRequest;
use hyper::{HeaderMap, Method, Request, StatusCode};
use openraft::BasicNode;
use openraft::Instant as _;
use openraft::error::{RPCError, ReplicationClosed, StreamingError, Unreachable};
use openraft::network::{RPCOption, RaftNetworkFactory, RaftNetworkV2};
use openraft::raft::{
    AppendEntriesRequest, AppendResult, SnapshotResponse, StreamAppendError, TransferLeaderRequest,
    TransferLeaderResponse, VoteRequest, VoteResponse,
};
use openraft::type_config::alias::{LogIdOf, SnapshotMetaOf, VoteOf};
use openraft::vote::{RaftLeaderId, RaftVote};
use std::collections::HashMap;
use std::future::Future;
use std::net::SocketAddr;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use tokio::sync::watch;

/// Idle connections kept per peer address. A peer sees at most a replication stream, a
/// heartbeat, a vote and a read index at once, plus the proposals a member forwards.
const MAX_IDLE_PER_PEER: usize = 8;
/// Dials in flight per peer address; a further RPC waits for one of them (or for an idle
/// connection), within its own timeout, rather than opening yet another socket.
const MAX_DIALS_PER_PEER: usize = 2;
/// How often an RPC waiting for a connection looks again.
const DIAL_WAIT: Duration = Duration::from_millis(5);
/// An idle connection older than this is closed rather than reused.
const IDLE_FOR: Duration = Duration::from_secs(60);
/// How long a peer's kernel may stay silent, on a dial or on an open connection, before the
/// connection counts as lost: its host lost power or its network, and no reset will come. A
/// call that waits for an answer (a view long poll, a forwarded write) then fails and its
/// caller turns to another controller, instead of waiting out its own timeout. A busy or
/// stopped process does not count, its kernel still acknowledges, and Raft's own timers do not
/// depend on this. As long as one failure-detection period (`scheduler::liveness`).
const SILENT_PEER: Duration = Duration::from_secs(5);
/// When an open connection without traffic is probed first, and how often after that.
const PROBE_IDLE: Duration = Duration::from_secs(2);
const PROBE_EVERY: Duration = Duration::from_secs(1);
/// Largest answer read back (Raft answers are small; a machine's full view is the largest).
const MAX_ANSWER: usize = crate::api::client::MAX_BODY;

pub(crate) const RAFT_PATH: &str = "/peer/v1/raft";
pub(crate) const CRON_REPLAY_HEADER: &str = "x-nca-cron-replay";
pub(crate) const CRON_REPLAY_VERSION: &str = "1";
pub(crate) const GUARDED_SCALE_HEADER: &str = "x-nca-guarded-scale";
pub(crate) const GUARDED_SCALE_VERSION: &str = "1";
pub(crate) const CONDITIONAL_DELETE_HEADER: &str = "x-nca-conditional-delete";
pub(crate) const CONDITIONAL_DELETE_VERSION: &str = "1";
pub(crate) const LIFECYCLE_EVENTS_HEADER: &str = "x-nca-lifecycle-events";
pub(crate) const LIFECYCLE_EVENTS_VERSION: &str = "1";
pub(crate) const CELL_DRAIN_HEADER: &str = "x-nca-cell-drain";
pub(crate) const SCOPED_ROLE_HEADER: &str = "x-nca-scoped-role";
pub(crate) const SCOPED_ROLE_VERSION: &str = "1";
pub(crate) const CELL_DRAIN_VERSION: &str = "1";
pub(crate) const MACHINE_SUSPICION_HEADER: &str = "x-nca-machine-suspicion";
pub(crate) const MACHINE_SUSPICION_VERSION: &str = "1";
pub(crate) const WORKER_RECEIPTS_HEADER: &str = "x-nca-worker-receipts";
pub(crate) const WORKER_RECEIPTS_VERSION: &str = "1";
pub(crate) const ROUTE_RECEIPTS_HEADER: &str = "x-nca-route-receipts";
pub(crate) const ROUTE_RECEIPTS_VERSION: &str = "1";
pub(crate) const VOLUME_RECEIPTS_HEADER: &str = "x-nca-volume-receipts";
pub(crate) const VOLUME_RECEIPTS_VERSION: &str = "1";
pub(crate) const MACHINE_IDLE_HEADER: &str = "x-nca-machine-idle-episodes";
pub(crate) const MACHINE_IDLE_VERSION: &str = "1";
pub(crate) const JOB_VOLUME_RECEIPTS_HEADER: &str = "x-nca-job-volume-receipts";
pub(crate) const JOB_VOLUME_RECEIPTS_VERSION: &str = "1";
pub(crate) const POD_RESTARTS_HEADER: &str = "x-nca-pod-restart-receipts";
pub(crate) const POD_RESTARTS_VERSION: &str = "1";
pub(crate) const CELL_TRANSITIONS_HEADER: &str = "x-nca-cell-transition-activation";
pub(crate) const CELL_TRANSITIONS_VERSION: &str = "1";
pub(crate) const WEBHOOK_PROTOCOL_HEADER: &str = "x-nca-webhook-protocol";
pub(crate) const WEBHOOK_PROTOCOL_VERSION: &str = "1";
pub(crate) const WEBHOOK_PROTOCOL_PATH: &str = "/peer/v1/webhook-protocol";
pub(crate) const PROPOSE_PATH: &str = "/peer/v1/propose";
/// Header of an error answer to [`PROPOSE_PATH`] by which the leader says that it proposed
/// nothing: [`REFUSED_NOT_LEADER`] (it is not the leader, or cannot act as one now: another
/// leader may take the proposal) or [`REFUSED`] (refused for another reason). An error answer
/// without it (a `504 unknown_outcome`, or anything that is not the leader's own refusal) leaves
/// the outcome unknown to the forwarding follower.
pub(crate) const PROPOSAL_HEADER: &str = "x-nca-proposal";
pub(crate) const REFUSED_NOT_LEADER: &str = "refused-not-leader";
pub(crate) const REFUSED: &str = "refused";
/// Instance usage a voter received, handed to the leader's autoscaler.
pub(crate) const USAGE_PATH: &str = "/peer/v1/usage";
/// A custom metric a voter received, handed to every other voter.
pub(crate) const METRIC_PATH: &str = "/peer/v1/metric";

#[derive(serde::Serialize, serde::Deserialize)]
pub(crate) struct Envelope {
    pub from: u64,
    pub to: u64,
    pub body: RpcRequest,
}

#[derive(serde::Serialize, serde::Deserialize)]
pub(crate) enum RpcRequest {
    /// An append (a heartbeat included), and whether the leader that sends it holds its quorum
    /// ([`super::QuorumTrack::holds`]): the receiver's cluster status reports it.
    Append(AppendEntriesRequest<TypeConfig>, bool),
    Vote(VoteRequest<TypeConfig>),
    Snapshot {
        vote: VoteOf<TypeConfig>,
        meta: SnapshotMetaOf<TypeConfig>,
        data: SnapshotBytes,
    },
    /// A follower asks the leader for a linearizable read index (ReadIndex).
    ReadIndex,
    /// The leader hands its leadership to the voter the request names (a leaving leader).
    TransferLeader(TransferLeaderRequest<TypeConfig>),
}

#[derive(serde::Serialize, serde::Deserialize)]
pub(crate) enum RpcResponse {
    Append(Result<Option<LogIdOf<TypeConfig>>, StreamAppendError<TypeConfig>>),
    Vote(VoteResponse<TypeConfig>),
    Snapshot(SnapshotResponse<TypeConfig>),
    ReadIndex(u64),
    TransferLeader(TransferLeaderResponse<TypeConfig>),
}

/// Body of `POST /peer/v1/propose`.
#[derive(serde::Serialize, serde::Deserialize)]
pub(crate) struct ForwardRequest {
    pub command: crate::types::Command,
    pub idempotency: Option<crate::types::IdempotencyKey>,
}

#[cfg(feature = "integration-faults")]
pub(crate) type AppendReplyLoss = dyn Fn(&AppendEntriesRequest<TypeConfig>) -> bool + Send + Sync;

#[derive(Clone)]
pub struct Network {
    pub(crate) me: u64,
    pub(crate) store: crate::state::StateStore,
    /// Persistent connections to the other group members (and to the leader for forwards
    /// and read indexes). Shared by every client OpenRaft creates.
    pub(crate) pool: Arc<Pool>,
    /// Lower bound of one RPC's own timeout (OpenRaft hands append RPCs a TTL equal to the
    /// heartbeat interval). Heartbeats stay bounded by OpenRaft's own timer.
    pub(crate) rpc_floor: Duration,
    /// This node's quorum standing while it leads, shared with the Raft handle.
    pub(super) quorum: Arc<Mutex<super::QuorumTrack>>,
    /// The leader lease (`election_timeout_max`) of [`super::QuorumTrack::holds`].
    pub(super) lease: Duration,
    #[cfg(feature = "integration-faults")]
    pub(crate) lose_append_reply: Arc<std::sync::OnceLock<Box<AppendReplyLoss>>>,
}

/// How a pooled call failed.
pub(crate) enum CallError {
    /// The request never left this machine (the dial failed, or every reusable connection
    /// was closed before the request was written): nothing happened on the peer.
    NotSent(crate::Error),
    /// The request was written; the answer was lost.
    Lost(crate::Error),
    /// The peer answered with an error body.
    Answered(crate::Error),
}

impl CallError {
    pub(crate) fn into_error(self) -> crate::Error {
        match self {
            CallError::NotSent(e) | CallError::Lost(e) | CallError::Answered(e) => e,
        }
    }
}

type Sender = SendRequest<Full<Bytes>>;
pub(super) type WireReply = (StatusCode, HeaderMap, Bytes);

/// A checked-out connection has not seen the caller's request yet. Return it to the idle
/// pool if readiness is canceled, including cancellation after a dial's oneshot succeeded.
struct Checkout {
    pool: Arc<Pool>,
    addr: SocketAddr,
    idle: Option<Sender>,
    reused: bool,
}

impl Checkout {
    fn new(pool: &Arc<Pool>, addr: SocketAddr, sender: Sender, reused: bool) -> Self {
        Self {
            pool: pool.clone(),
            addr,
            idle: Some(sender),
            reused,
        }
    }

    fn take(&mut self) -> Sender {
        self.idle.take().expect("checkout still owns its sender")
    }
}

impl Drop for Checkout {
    fn drop(&mut self) {
        if let Some(sender) = self.idle.take() {
            self.pool.put(self.addr, sender);
        }
    }
}

struct ForwardGate<'a> {
    chosen: &'a LeaderInfo,
    leaders: &'a mut watch::Receiver<Option<LeaderInfo>>,
}

enum ExchangeError {
    Call(CallError),
    LeaderChanged,
}

impl From<CallError> for ExchangeError {
    fn from(error: CallError) -> Self {
        Self::Call(error)
    }
}

#[derive(Default)]
struct PoolState {
    idle: HashMap<SocketAddr, Vec<(Sender, Instant)>>,
    dialing: HashMap<SocketAddr, usize>,
}

/// Keep-alive HTTP/1.1 connections over mutual TLS to peer daemons, a few per address.
pub(crate) struct Pool {
    tls: Arc<rustls::ClientConfig>,
    /// Source IP of outgoing peer sockets (`cfg.listen`'s IP when specific).
    bind: Option<std::net::IpAddr>,
    state: Mutex<PoolState>,
    #[cfg(feature = "integration-faults")]
    fixture_handoff: Mutex<Option<(SocketAddr, Box<dyn FnOnce() + Send>)>>,
}

/// The live pools of this process (one per running daemon; a test process runs many), by
/// the address of their TLS config. An entry whose pool was dropped is pruned on the next
/// registration and never upgraded.
fn registry() -> &'static Mutex<HashMap<usize, std::sync::Weak<Pool>>> {
    static R: std::sync::OnceLock<Mutex<HashMap<usize, std::sync::Weak<Pool>>>> =
        std::sync::OnceLock::new();
    R.get_or_init(|| Mutex::new(HashMap::new()))
}

/// The pool of the running daemon whose peer TLS config is `tls` (the same `Arc`) and whose
/// sockets bind to `bind`; `None` for any other client (CLI, joins, tests).
pub(crate) fn pool_for(
    tls: &Arc<rustls::ClientConfig>,
    bind: Option<std::net::IpAddr>,
) -> Option<Arc<Pool>> {
    let pool = registry()
        .lock()
        .ok()?
        .get(&(Arc::as_ptr(tls) as usize))?
        .upgrade()?;
    (Arc::ptr_eq(&pool.tls, tls) && pool.bind == bind).then_some(pool)
}

impl Pool {
    /// A pool for the daemon whose peer TLS config is `tls`, registered so that the same
    /// daemon's peer API client ([`crate::api::client::Client`], view polls and status
    /// reports to voters) reuses its connections too ([`pool_for`]).
    pub(crate) fn new(tls: Arc<rustls::ClientConfig>, bind: Option<std::net::IpAddr>) -> Arc<Pool> {
        let pool = Arc::new(Pool {
            tls,
            bind,
            state: Mutex::new(PoolState::default()),
            #[cfg(feature = "integration-faults")]
            fixture_handoff: Mutex::new(None),
        });
        if let Ok(mut r) = registry().lock() {
            r.retain(|_, w| w.strong_count() > 0);
            r.insert(Arc::as_ptr(&pool.tls) as usize, Arc::downgrade(&pool));
        }
        pool
    }

    fn take_idle(&self, addr: SocketAddr) -> Option<Sender> {
        let mut st = self.state.lock().ok()?;
        let list = st.idle.get_mut(&addr)?;
        let mut found = None;
        while let Some((s, since)) = list.pop() {
            if !s.is_closed() && since.elapsed() < IDLE_FOR {
                found = Some(s);
                break;
            }
        }
        if list.is_empty() {
            st.idle.remove(&addr);
        }
        found
    }

    fn put(&self, addr: SocketAddr, s: Sender) {
        if s.is_closed() {
            return;
        }
        if let Ok(mut st) = self.state.lock() {
            let list = st.idle.entry(addr).or_default();
            list.retain(|(s, at)| !s.is_closed() && at.elapsed() < IDLE_FOR);
            if list.len() < MAX_IDLE_PER_PEER {
                list.push((s, Instant::now()));
            }
        }
    }

    /// Dials in a task of its own: a caller that gives up early leaves the connection to the
    /// pool, so the next RPC finds it ready. `Ok(None)`: enough dials to `addr` are in flight
    /// already; the caller waits for one of them (or an idle connection) instead.
    async fn dial(self: &Arc<Self>, addr: SocketAddr) -> crate::Result<Option<Checkout>> {
        {
            let mut st = self
                .state
                .lock()
                .map_err(|_| crate::Error::internal("raft pool lock poisoned"))?;
            let n = st.dialing.entry(addr).or_insert(0);
            if *n >= MAX_DIALS_PER_PEER {
                return Ok(None);
            }
            *n += 1;
        }
        let (tx, rx) = tokio::sync::oneshot::channel();
        let pool = self.clone();
        tokio::spawn(async move {
            let r = tokio::time::timeout(crate::api::client::CONNECT_TIMEOUT, pool.connect(addr))
                .await
                .unwrap_or_else(|_| {
                    Err(crate::Error::unavailable(format!(
                        "connecting to {addr}: timed out"
                    )))
                });
            if let Ok(mut st) = pool.state.lock() {
                if let Some(n) = st.dialing.get_mut(&addr) {
                    *n = n.saturating_sub(1);
                    if *n == 0 {
                        st.dialing.remove(&addr);
                    }
                }
            }
            // The loan travels through the channel. If either side loses the race with
            // cancellation, dropping the unclaimed response returns its idle socket.
            let delivered = tx.send(r.map(|sender| Checkout::new(&pool, addr, sender, false)));
            #[cfg(feature = "integration-faults")]
            if delivered.is_ok() {
                let mut fixture = pool.fixture_handoff.lock().unwrap();
                if fixture.as_ref().is_some_and(|(target, _)| *target == addr) {
                    let (_, change) = fixture.take().unwrap();
                    change();
                }
            }
            drop(delivered);
        });
        rx.await
            .unwrap_or_else(|_| Err(crate::Error::unavailable("dial task ended")))
            .map(Some)
    }

    #[cfg(feature = "integration-faults")]
    pub(super) fn fixture_counts(&self, addr: SocketAddr) -> (usize, usize) {
        let state = self.state.lock().unwrap();
        (
            state.idle.get(&addr).map_or(0, Vec::len),
            state.dialing.get(&addr).copied().unwrap_or(0),
        )
    }

    #[cfg(feature = "integration-faults")]
    pub(super) fn fixture_on_handoff(&self, addr: SocketAddr, change: Box<dyn FnOnce() + Send>) {
        *self.fixture_handoff.lock().unwrap() = Some((addr, change));
    }

    async fn connect(&self, addr: SocketAddr) -> crate::Result<Sender> {
        let dial = crate::api::client::connect_tcp(self.bind, addr);
        let tcp = tokio::time::timeout(SILENT_PEER, dial)
            .await
            .unwrap_or_else(|_| Err(std::io::ErrorKind::TimedOut.into()))
            .map_err(|e| crate::Error::unavailable(format!("connecting to {addr}: {e}")))?;
        let _ = tcp.set_nodelay(true);
        crate::api::http::bound_silent_peer(&tcp, PROBE_IDLE, PROBE_EVERY, SILENT_PEER);
        let name =
            rustls::pki_types::ServerName::try_from(crate::auth::PEER_SERVER_NAME.to_string())
                .map_err(|_| crate::Error::internal("bad peer server name"))?;
        let tls = tokio_rustls::TlsConnector::from(self.tls.clone())
            .connect(name, tcp)
            .await
            .map_err(|e| crate::Error::unavailable(format!("connecting to {addr}: {e}")))?;
        let (sender, conn) =
            hyper::client::conn::http1::handshake(hyper_util::rt::TokioIo::new(tls))
                .await
                .map_err(|e| crate::Error::unavailable(format!("http handshake: {e}")))?;
        tokio::spawn(async move {
            if let Err(e) = conn.await {
                tracing::debug!(error = %e, "raft peer connection closed");
            }
        });
        Ok(sender)
    }

    /// `POST path` with a JSON body; the answer's bytes on success. Not bounded in time: the
    /// caller wraps it (an abandoned call drops its connection, never reuses it).
    pub(crate) async fn post(
        self: &Arc<Self>,
        addr: SocketAddr,
        path: &'static str,
        body: Bytes,
    ) -> Result<Bytes, CallError> {
        let json = [(hyper::header::CONTENT_TYPE.as_str(), "application/json")];
        self.request(addr, hyper::Method::POST, path, &json, body)
            .await
    }

    /// One request on a pooled connection (any method; `headers` beyond `Host` and `Accept`).
    /// The answer's bytes on success; an error status is decoded into `Answered`. Not
    /// bounded in time: the caller wraps it.
    pub(crate) async fn request(
        self: &Arc<Self>,
        addr: SocketAddr,
        method: hyper::Method,
        path: &str,
        headers: &[(&str, &str)],
        body: Bytes,
    ) -> Result<Bytes, CallError> {
        let (status, _, bytes) = self.exchange(addr, method, path, headers, body).await?;
        if !status.is_success() {
            return Err(CallError::Answered(crate::api::client::decode_error(
                status.as_u16(),
                &bytes,
            )));
        }
        Ok(bytes)
    }

    /// One request on a pooled connection, answered whatever its status: the status, the
    /// headers and the whole body (at most [`MAX_ANSWER`] bytes). For a relay that passes
    /// the answer on as it is. Not bounded in time: the caller wraps it.
    pub(crate) async fn exchange(
        self: &Arc<Self>,
        addr: SocketAddr,
        method: hyper::Method,
        path: &str,
        headers: &[(&str, &str)],
        body: Bytes,
    ) -> Result<WireReply, CallError> {
        let req = request_at(addr, method, path, headers, body)?;
        match self.exchange_checked(addr, path, req, None).await {
            Ok(reply) => Ok(reply),
            Err(ExchangeError::Call(error)) => Err(error),
            Err(ExchangeError::LeaderChanged) => {
                unreachable!("an unguarded exchange has no leader or deadline to check")
            }
        }
    }

    /// Abort a forwarding checkout when our observed leader changes. After handing a
    /// request to Hyper, only the original response deadline can stop waiting. The leader's
    /// answer is returned whatever its status (the caller reads [`PROPOSAL_HEADER`]).
    pub(super) async fn forward_to_leader(
        self: &Arc<Self>,
        chosen: &LeaderInfo,
        leaders: &mut watch::Receiver<Option<LeaderInfo>>,
        body: Bytes,
    ) -> Result<Option<WireReply>, CallError> {
        let headers = [(hyper::header::CONTENT_TYPE.as_str(), "application/json")];
        let request = request_at(chosen.addr, Method::POST, PROPOSE_PATH, &headers, body)?;
        let gate = ForwardGate { chosen, leaders };
        match self
            .exchange_checked(chosen.addr, PROPOSE_PATH, request, Some(gate))
            .await
        {
            Ok(reply) => Ok(Some(reply)),
            Err(ExchangeError::Call(error)) => Err(error),
            Err(ExchangeError::LeaderChanged) => Ok(None),
        }
    }

    async fn checkout(self: &Arc<Self>, addr: SocketAddr) -> Result<Checkout, CallError> {
        loop {
            let mut checkout = match self.take_idle(addr) {
                Some(sender) => Checkout::new(self, addr, sender, true),
                None => match self.dial(addr).await.map_err(CallError::NotSent)? {
                    Some(checkout) => checkout,
                    None => {
                        tokio::time::sleep(DIAL_WAIT).await;
                        continue;
                    }
                },
            };
            if let Err(e) = checkout
                .idle
                .as_mut()
                .expect("checkout owns its sender")
                .ready()
                .await
            {
                drop(checkout.take());
                if checkout.reused {
                    continue; // closed while idle: try the next one, then a fresh dial
                }
                return Err(CallError::NotSent(crate::Error::unavailable(format!(
                    "connection to {addr}: {e}"
                ))));
            }
            return Ok(checkout);
        }
    }

    async fn exchange_checked(
        self: &Arc<Self>,
        addr: SocketAddr,
        path: &str,
        mut request: Request<Full<Bytes>>,
        mut gate: Option<ForwardGate<'_>>,
    ) -> Result<WireReply, ExchangeError> {
        loop {
            let mut checkout = if let Some(gate) = &mut gate {
                #[cfg(feature = "integration-faults")]
                let _time = crate::probe::observe(&crate::probe::PROPOSAL_CHECKOUT);
                tokio::select! {
                    biased;
                    _ = changed_from(gate.leaders, gate.chosen) => return Err(ExchangeError::LeaderChanged),
                    checkout = self.checkout(addr) => checkout?,
                }
            } else {
                self.checkout(addr).await?
            };

            let mut sender;
            let awaiting = {
                // Hyper queues synchronously in `try_send_request`. Keep the last watch
                // check ordered with that handoff, and drop the guard before awaiting I/O.
                let observed = gate.as_ref().map(|gate| gate.leaders.borrow());
                if let Some((gate, observed)) = gate.as_ref().zip(observed.as_deref()) {
                    if observed.as_ref() != Some(gate.chosen) {
                        return Err(ExchangeError::LeaderChanged);
                    }
                }
                sender = checkout.take();
                sender.try_send_request(request)
            };

            let finish = async {
                let response = match awaiting.await {
                    Ok(response) => response,
                    Err(mut error) => {
                        let unsent = error.take_message();
                        return Err((unsent, format!("{path} to {addr}: {}", error.error())));
                    }
                };
                let (parts, body) = response.into_parts();
                let bytes = Limited::new(body, MAX_ANSWER)
                    .collect()
                    .await
                    .map_err(|error| (None, format!("{path} answer from {addr}: {error}")))?
                    .to_bytes();
                Ok((parts.status, parts.headers, bytes))
            };
            let finished = {
                #[cfg(feature = "integration-faults")]
                let _time = gate
                    .is_some()
                    .then(|| crate::probe::observe(&crate::probe::PROPOSAL_HANDOFF))
                    .flatten();
                finish.await
            };
            match finished {
                Ok(reply) => {
                    self.put(addr, sender);
                    return Ok(reply);
                }
                Err((Some(returned), _)) if checkout.reused => request = returned,
                Err((Some(_), error)) => {
                    return Err(CallError::NotSent(crate::Error::unavailable(error)).into());
                }
                Err((None, error)) => {
                    return Err(CallError::Lost(crate::Error::unavailable(error)).into());
                }
            }
        }
    }
}

fn request_at(
    addr: SocketAddr,
    method: Method,
    path: &str,
    headers: &[(&str, &str)],
    body: Bytes,
) -> Result<Request<Full<Bytes>>, CallError> {
    let mut request = Request::builder()
        .method(method)
        .uri(path)
        .header(
            hyper::header::HOST,
            format!("{}:{}", crate::auth::PEER_SERVER_NAME, addr.port()),
        )
        .header(hyper::header::ACCEPT, "application/json")
        // Peers refuse another daemon version (v2.md §16).
        .header(crate::v2::DAEMON_VERSION_HEADER, crate::VERSION);
    for (name, value) in headers {
        request = request.header(*name, *value);
    }
    request
        .body(Full::new(body))
        .map_err(|e| CallError::NotSent(crate::Error::internal(format!("request: {e}"))))
}

/// Sends one envelope and decodes the reply, bounded by `ttl`.
pub(crate) async fn call(
    pool: &Arc<Pool>,
    addr: SocketAddr,
    envelope: &Envelope,
    ttl: Duration,
    require_webhook_protocol: bool,
    require_cron_replay: bool,
    require_guarded_scale: bool,
    require_conditional_delete: bool,
    require_lifecycle_events: bool,
    require_machine_suspicion: bool,
    require_worker_receipts: bool,
    require_route_receipts: bool,
    require_volume_receipts: bool,
    require_machine_idle: bool,
    require_job_volume_receipts: bool,
    require_pod_restarts: bool,
    require_cell_drain: bool,
    require_cell_transitions: bool,
    require_scoped_roles: bool,
) -> crate::Result<RpcResponse> {
    let body = Bytes::from(serde_json::to_vec(envelope)?);
    let headers = [
        ("content-type", "application/json"),
        (WEBHOOK_PROTOCOL_HEADER, WEBHOOK_PROTOCOL_VERSION),
        (CRON_REPLAY_HEADER, CRON_REPLAY_VERSION),
        (GUARDED_SCALE_HEADER, GUARDED_SCALE_VERSION),
        (CONDITIONAL_DELETE_HEADER, CONDITIONAL_DELETE_VERSION),
        (LIFECYCLE_EVENTS_HEADER, LIFECYCLE_EVENTS_VERSION),
        (MACHINE_SUSPICION_HEADER, MACHINE_SUSPICION_VERSION),
        (WORKER_RECEIPTS_HEADER, WORKER_RECEIPTS_VERSION),
        (ROUTE_RECEIPTS_HEADER, ROUTE_RECEIPTS_VERSION),
        (VOLUME_RECEIPTS_HEADER, VOLUME_RECEIPTS_VERSION),
        (MACHINE_IDLE_HEADER, MACHINE_IDLE_VERSION),
        (JOB_VOLUME_RECEIPTS_HEADER, JOB_VOLUME_RECEIPTS_VERSION),
        (POD_RESTARTS_HEADER, POD_RESTARTS_VERSION),
        (CELL_DRAIN_HEADER, CELL_DRAIN_VERSION),
        (CELL_TRANSITIONS_HEADER, CELL_TRANSITIONS_VERSION),
        (SCOPED_ROLE_HEADER, SCOPED_ROLE_VERSION),
    ];
    let call = pool.exchange(addr, hyper::Method::POST, RAFT_PATH, &headers, body);
    match tokio::time::timeout(ttl, call).await {
        Ok(Ok((status, headers, bytes))) if status.is_success() => {
            if require_webhook_protocol
                && headers
                    .get(WEBHOOK_PROTOCOL_HEADER)
                    .and_then(|v| v.to_str().ok())
                    != Some(WEBHOOK_PROTOCOL_VERSION)
            {
                return Err(crate::Error::unavailable(
                    "Raft peer lacks active webhook protocol",
                ));
            }
            if require_cron_replay
                && headers
                    .get(CRON_REPLAY_HEADER)
                    .and_then(|v| v.to_str().ok())
                    != Some(CRON_REPLAY_VERSION)
            {
                return Err(crate::Error::unavailable(
                    "Raft peer lacks active cron replay protocol",
                ));
            }
            if require_guarded_scale
                && headers
                    .get(GUARDED_SCALE_HEADER)
                    .and_then(|v| v.to_str().ok())
                    != Some(GUARDED_SCALE_VERSION)
            {
                return Err(crate::Error::unavailable(
                    "Raft peer lacks active guarded scale",
                ));
            }
            if require_conditional_delete
                && headers
                    .get(CONDITIONAL_DELETE_HEADER)
                    .and_then(|v| v.to_str().ok())
                    != Some(CONDITIONAL_DELETE_VERSION)
            {
                return Err(crate::Error::unavailable(
                    "Raft peer lacks active conditional delete",
                ));
            }
            if require_lifecycle_events
                && headers
                    .get(LIFECYCLE_EVENTS_HEADER)
                    .and_then(|v| v.to_str().ok())
                    != Some(LIFECYCLE_EVENTS_VERSION)
            {
                return Err(crate::Error::unavailable(
                    "Raft peer lacks active lifecycle events",
                ));
            }
            if require_machine_suspicion
                && headers
                    .get(MACHINE_SUSPICION_HEADER)
                    .and_then(|v| v.to_str().ok())
                    != Some(MACHINE_SUSPICION_VERSION)
            {
                return Err(crate::Error::unavailable(
                    "Raft peer lacks active machine suspicion",
                ));
            }
            if require_cell_drain
                && headers.get(CELL_DRAIN_HEADER).and_then(|v| v.to_str().ok())
                    != Some(CELL_DRAIN_VERSION)
            {
                return Err(crate::Error::unavailable(
                    "Raft peer lacks active cell drain",
                ));
            }
            if require_scoped_roles
                && headers
                    .get(SCOPED_ROLE_HEADER)
                    .and_then(|v| v.to_str().ok())
                    != Some(SCOPED_ROLE_VERSION)
            {
                return Err(crate::Error::unavailable(
                    "Raft peer lacks active scoped roles",
                ));
            }
            if require_worker_receipts
                && headers
                    .get(WORKER_RECEIPTS_HEADER)
                    .and_then(|v| v.to_str().ok())
                    != Some(WORKER_RECEIPTS_VERSION)
            {
                return Err(crate::Error::unavailable(
                    "Raft peer lacks active worker receipts",
                ));
            }
            if require_route_receipts
                && headers
                    .get(ROUTE_RECEIPTS_HEADER)
                    .and_then(|v| v.to_str().ok())
                    != Some(ROUTE_RECEIPTS_VERSION)
            {
                return Err(crate::Error::unavailable(
                    "Raft peer lacks active route receipts",
                ));
            }
            if require_volume_receipts
                && headers
                    .get(VOLUME_RECEIPTS_HEADER)
                    .and_then(|v| v.to_str().ok())
                    != Some(VOLUME_RECEIPTS_VERSION)
            {
                return Err(crate::Error::unavailable(
                    "Raft peer lacks active volume receipts",
                ));
            }
            if require_machine_idle
                && headers
                    .get(MACHINE_IDLE_HEADER)
                    .and_then(|v| v.to_str().ok())
                    != Some(MACHINE_IDLE_VERSION)
            {
                return Err(crate::Error::unavailable(
                    "Raft peer lacks active machine idle episodes",
                ));
            }
            if require_job_volume_receipts
                && headers
                    .get(JOB_VOLUME_RECEIPTS_HEADER)
                    .and_then(|v| v.to_str().ok())
                    != Some(JOB_VOLUME_RECEIPTS_VERSION)
            {
                return Err(crate::Error::unavailable(
                    "Raft peer lacks active job volume receipts",
                ));
            }
            if require_pod_restarts
                && headers
                    .get(POD_RESTARTS_HEADER)
                    .and_then(|v| v.to_str().ok())
                    != Some(POD_RESTARTS_VERSION)
            {
                return Err(crate::Error::unavailable(
                    "Raft peer lacks active pod restart receipts",
                ));
            }
            if require_cell_transitions
                && headers
                    .get(CELL_TRANSITIONS_HEADER)
                    .and_then(|v| v.to_str().ok())
                    != Some(CELL_TRANSITIONS_VERSION)
            {
                return Err(crate::Error::unavailable(
                    "Raft peer lacks active cell transitions",
                ));
            }
            serde_json::from_slice(&bytes)
                .map_err(|e| crate::Error::unavailable(format!("undecodable raft answer: {e}")))
        }
        Ok(Ok((status, _, bytes))) => {
            Err(crate::api::client::decode_error(status.as_u16(), &bytes))
        }
        Ok(Err(e)) => Err(e.into_error()),
        Err(_) => Err(crate::Error::unavailable("raft rpc timed out")),
    }
}

pub struct Peer {
    network: Network,
    target: u64,
    addr: Option<SocketAddr>,
}

impl RaftNetworkFactory<TypeConfig> for Network {
    type Network = Peer;

    async fn new_client(&mut self, target: u64, node: &BasicNode) -> Peer {
        Peer {
            network: self.clone(),
            target,
            addr: node.addr.parse().ok(),
        }
    }
}

impl Peer {
    async fn send(&self, body: RpcRequest, option: &RPCOption) -> Result<RpcResponse, String> {
        let addr = self
            .addr
            .ok_or_else(|| format!("no address for raft node {}", self.target))?;
        let envelope = Envelope {
            from: self.network.me,
            to: self.target,
            body,
        };
        let ttl = option.soft_ttl().max(self.network.rpc_floor);
        #[cfg(feature = "integration-faults")]
        let lose_reply = if let RpcRequest::Append(request, _) = &envelope.body {
            self.network
                .lose_append_reply
                .get()
                .is_some_and(|lose| lose(request))
        } else {
            false
        };
        let result = call(
            &self.network.pool,
            addr,
            &envelope,
            ttl,
            self.network.store.webhook_protocol_active(),
            self.network.store.cron_replay_active(),
            self.network.store.guarded_scale_active(),
            self.network.store.conditional_delete_active(),
            self.network.store.lifecycle_events_active(),
            self.network.store.machine_suspicion_active(),
            self.network.store.worker_receipts_active(),
            self.network.store.route_receipts_active(),
            self.network.store.volume_receipts_active(),
            self.network.store.machine_idle_active(),
            self.network.store.job_volume_receipts_active(),
            self.network.store.pod_restarts_active(),
            self.network.store.cell_drain_active(),
            self.network.store.cell_transitions_active(),
            self.network.store.scoped_roles_active(),
        )
        .await
        .map_err(|e| e.to_string())?;
        #[cfg(feature = "integration-faults")]
        if lose_reply && matches!(&result, RpcResponse::Append(Ok(_))) {
            return Err("integration fault: append reply lost after successful RPC".into());
        }
        Ok(result)
    }
}

fn unreachable(what: &str, detail: impl std::fmt::Display) -> Unreachable<TypeConfig> {
    Unreachable::from_string(format!("raft {what}: {detail}"))
}

impl RaftNetworkV2<TypeConfig> for Peer {
    type SnapshotData = SnapshotBytes;

    async fn append_entries(
        &mut self,
        rpc: AppendEntriesRequest<TypeConfig>,
        option: RPCOption,
    ) -> Result<AppendResult<TypeConfig>, RPCError<TypeConfig>> {
        let quorum = self
            .network
            .quorum
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .holds(
                rpc.vote.leader_id().term(),
                openraft::TokioInstant::now(),
                self.network.lease,
            );
        let t = std::time::Instant::now();
        let sent = self.send(RpcRequest::Append(rpc, quorum), &option).await;
        crate::probe::RPC_APPEND_OUT.since(t);
        if sent.is_err() {
            crate::probe::RPC_OUT_FAIL.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
        }
        match sent {
            Ok(RpcResponse::Append(result)) => Ok(result.map_err(Into::into)),
            Ok(_) => Err(RPCError::Unreachable(unreachable("append", "bad reply"))),
            Err(e) => Err(RPCError::Unreachable(unreachable("append", e))),
        }
    }

    async fn vote(
        &mut self,
        rpc: VoteRequest<TypeConfig>,
        option: RPCOption,
    ) -> Result<VoteResponse<TypeConfig>, RPCError<TypeConfig>> {
        match self.send(RpcRequest::Vote(rpc), &option).await {
            Ok(RpcResponse::Vote(result)) => Ok(result),
            Ok(_) => Err(RPCError::Unreachable(unreachable("vote", "bad reply"))),
            Err(e) => Err(RPCError::Unreachable(unreachable("vote", e))),
        }
    }

    async fn full_snapshot(
        &mut self,
        vote: VoteOf<TypeConfig>,
        snapshot: Snapshot,
        cancel: impl Future<Output = ReplicationClosed> + Send + 'static,
        option: RPCOption,
    ) -> Result<SnapshotResponse<TypeConfig>, StreamingError<TypeConfig>> {
        let body = RpcRequest::Snapshot {
            vote,
            meta: snapshot.meta,
            data: snapshot.snapshot,
        };
        // A snapshot may be large: give it the hard TTL rather than the soft one.
        let ttl_option = RPCOption::new(option.hard_ttl());
        tokio::select! {
            closed = cancel => Err(StreamingError::Closed(closed)),
            response = self.send(body, &ttl_option) => match response {
                Ok(RpcResponse::Snapshot(result)) => Ok(result),
                Ok(_) => Err(StreamingError::Unreachable(unreachable("snapshot", "bad reply"))),
                Err(e) => Err(StreamingError::Unreachable(unreachable("snapshot", e))),
            }
        }
    }

    async fn transfer_leader(
        &mut self,
        req: TransferLeaderRequest<TypeConfig>,
        option: RPCOption,
    ) -> Result<TransferLeaderResponse<TypeConfig>, RPCError<TypeConfig>> {
        match self.send(RpcRequest::TransferLeader(req), &option).await {
            Ok(RpcResponse::TransferLeader(result)) => Ok(result),
            Ok(_) => Err(RPCError::Unreachable(unreachable(
                "transfer leader",
                "bad reply",
            ))),
            Err(e) => Err(RPCError::Unreachable(unreachable("transfer leader", e))),
        }
    }
}
