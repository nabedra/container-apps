//! Owner: A. Plan: Contracts ("Workflow"), Trust model, Protocol rules ("Join", "Voters"),
//! Scope ("control-plane backup and restore").
//!
//! Enrolment and the control-plane lifecycle: `nca init`, `nca join`, the join handler on
//! the serving side, voter management (add standby, promote when caught up, replace a
//! leaving voter), backup and restore. The CLI calls these through the daemon's Unix socket.

use crate::Result;
use crate::types::*;
use std::net::SocketAddr;
use std::path::PathBuf;

/// `nca init --name NAME --advertise ADDR [--pod-cidr CIDR] [--machine-prefix N] [--restore FILE]`.
#[derive(Clone, Debug, serde::Serialize, serde::Deserialize)]
pub struct InitOptions {
    pub name: String,
    pub advertise: SocketAddr,
    pub pod_cidr: Ipv4Net,
    pub machine_prefix: u8,
    pub restore: Option<PathBuf>,
}

/// What `nca init` prints once.
#[derive(Clone, Debug, serde::Serialize, serde::Deserialize)]
pub struct InitResult {
    pub cluster_id: uuid::Uuid,
    pub machine: MachineId,
    pub admin_token: String,
    pub ca_fingerprint: String,
}

/// Creates the CA, data key and gossip key, a one-voter Raft group, commits the cluster
/// settings, registers this machine and an admin token. With `restore`, starts from the
/// backup's `state.db` instead (fresh Raft group, same cluster id and keys).
pub async fn init(node: &crate::Node, opts: InitOptions) -> Result<InitResult> {
    todo!("A")
}

/// `nca join --peer ADDR --token-stdin [--cell CELL] [--ingress]`.
#[derive(Clone, Debug, serde::Serialize, serde::Deserialize)]
pub struct JoinOptions {
    pub peer: SocketAddr,
    pub token: String,
    pub cell: Option<String>,
    pub ingress: bool,
}

/// `POST /v1/join` request (join token only).
#[derive(Clone, Debug, serde::Serialize, serde::Deserialize)]
pub struct JoinRequest {
    pub install_id: uuid::Uuid,
    pub info: MachineInfo,
}

/// `POST /v1/join` response: identity plus the cluster keys, over the CA-pinned channel.
#[derive(Clone, Debug, serde::Serialize, serde::Deserialize)]
pub struct JoinResponse {
    pub machine: MachineId,
    pub cluster_id: uuid::Uuid,
    pub block: Ipv4Net,
    pub ca_pem: String,
    pub cert_pem: String,
    pub key_pem: String,
    /// Base64 of the 32-byte keys.
    pub data_key: String,
    pub gossip_key: String,
    /// Voters to long-poll and SWIM seeds.
    pub voters: Vec<SocketAddr>,
    pub seeds: Vec<SocketAddr>,
}

/// Joiner side: persists `install_id` first, dials `peer` pinning the CA fingerprint from
/// the token, retries until it has an identity, then stores it in `local.db`. The first
/// peer call with the machine certificate marks it joined (`SetMachineState { joined }`).
pub async fn join(node: &crate::Node, opts: JoinOptions) -> Result<MachineId> {
    todo!("A")
}

/// Serving side of `POST /v1/join` (rule "Join"): one identity per `install_id`.
pub async fn handle_join(
    cluster: &crate::NodeCluster,
    token_bearer: &str,
    req: JoinRequest,
) -> Result<JoinResponse> {
    todo!("A")
}

/// Leader task: keeps one voter until three machines are enrolled, then three, plus up to
/// two standbys; promotes only caught-up learners; replaces a leaving voter first.
pub struct VoterTask;

/// `nca cluster backup FILE`: `VACUUM INTO` of `state.db` on a voter, plus the cluster keys
/// sealed in the same file (so `init --restore` keeps secrets readable).
pub async fn backup(cluster: &crate::NodeCluster, path: &std::path::Path) -> Result<()> {
    todo!("A")
}
