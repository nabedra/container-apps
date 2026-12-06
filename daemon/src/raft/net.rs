//! Raft RPC over the peer API: one JSON envelope per call, `POST /peer/v1/raft`, sent with
//! the machine certificate through [`crate::api::client::Client`]. The receiving side is
//! [`super::RaftHandle::handle_rpc`], which the peer router calls after verifying the cluster
//! certificate; it accepts a message only when the authenticated caller is the sender the
//! message names (the leader or candidate in its vote).

use super::TypeConfig;
use super::sm::{Snapshot, SnapshotBytes};
use openraft::BasicNode;
use openraft::error::{RPCError, ReplicationClosed, StreamingError, Unreachable};
use openraft::network::{RPCOption, RaftNetworkFactory, RaftNetworkV2};
use openraft::raft::{
    AppendEntriesRequest, AppendResult, SnapshotResponse, StreamAppendError, VoteRequest,
    VoteResponse,
};
use openraft::type_config::alias::{LogIdOf, SnapshotMetaOf, VoteOf};
use std::future::Future;
use std::net::SocketAddr;
use std::sync::Arc;

pub(crate) const RAFT_PATH: &str = "/peer/v1/raft";
pub(crate) const PROPOSE_PATH: &str = "/peer/v1/propose";

#[derive(serde::Serialize, serde::Deserialize)]
pub(crate) struct Envelope {
    pub from: u64,
    pub to: u64,
    pub body: RpcRequest,
}

#[derive(serde::Serialize, serde::Deserialize)]
pub(crate) enum RpcRequest {
    Append(AppendEntriesRequest<TypeConfig>),
    Vote(VoteRequest<TypeConfig>),
    Snapshot {
        vote: VoteOf<TypeConfig>,
        meta: SnapshotMetaOf<TypeConfig>,
        data: SnapshotBytes,
    },
    /// A follower asks the leader for a linearizable read index (ReadIndex).
    ReadIndex,
}

#[derive(serde::Serialize, serde::Deserialize)]
pub(crate) enum RpcResponse {
    Append(Result<Option<LogIdOf<TypeConfig>>, StreamAppendError<TypeConfig>>),
    Vote(VoteResponse<TypeConfig>),
    Snapshot(SnapshotResponse<TypeConfig>),
    ReadIndex(u64),
}

/// Body of `POST /peer/v1/propose`.
#[derive(serde::Serialize, serde::Deserialize)]
pub(crate) struct ForwardRequest {
    pub command: crate::types::Command,
    pub idempotency: Option<crate::types::IdempotencyKey>,
}

#[derive(Clone)]
pub struct Network {
    pub(crate) me: u64,
    pub(crate) tls: Arc<rustls::ClientConfig>,
    /// Source IP of outgoing peer sockets (`cfg.listen`'s IP when specific).
    pub(crate) bind: Option<std::net::IpAddr>,
    /// Lower bound of one RPC's own timeout. Openraft hands append RPCs a TTL equal to the
    /// heartbeat interval, which is shorter than a fresh TLS connection takes to set up (each
    /// RPC dials anew); heartbeats stay bounded by openraft's own timer.
    pub(crate) rpc_floor: std::time::Duration,
}

impl Network {
    pub(crate) fn client(&self, addr: SocketAddr) -> crate::api::client::Client {
        peer_client(&self.tls, addr, self.bind)
    }
}

pub(crate) fn peer_client(
    tls: &Arc<rustls::ClientConfig>,
    addr: SocketAddr,
    bind: Option<std::net::IpAddr>,
) -> crate::api::client::Client {
    crate::api::client::Client {
        endpoint: crate::api::client::Endpoint::Tls {
            addr,
            server_name: crate::auth::PEER_SERVER_NAME.to_string(),
        },
        token: None,
        tls: Some(tls.clone()),
        bind,
    }
}

/// Sends one envelope and decodes the reply, bounded by `ttl`.
pub(crate) async fn call(
    client: &crate::api::client::Client,
    envelope: &Envelope,
    ttl: std::time::Duration,
) -> crate::Result<RpcResponse> {
    let body = serde_json::to_value(envelope)?;
    match tokio::time::timeout(
        ttl,
        client.request::<RpcResponse>("POST", RAFT_PATH, Some(&body), &[]),
    )
    .await
    {
        Ok(r) => r,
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
        call(&self.network.client(addr), &envelope, ttl)
            .await
            .map_err(|e| e.to_string())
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
        match self.send(RpcRequest::Append(rpc), &option).await {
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
}
