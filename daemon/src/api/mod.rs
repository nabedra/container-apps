//! Owner: F. Plan: Contracts (HTTP surface, errors, `If-Match`, `Idempotency-Key`,
//! pagination), Trust model (tokens, join token only on `POST /v1/join`, peer certificate),
//! Architecture ("api forwards to the Raft leader").
//!
//! One `axum` router per listener:
//! - [`admin_router`]: `/v1/...` on TLS 7400 (bearer token) and on `/run/nca/nca.sock`
//!   (local root, `Principal::Local`).
//! - [`peer_router`]: `/peer/v1/...` on TLS 7400 with a cluster client certificate:
//!   `view` (D's `machine::view::build_delta`), `status` (D's `machine::status::ingest`),
//!   `raft` and `propose` (A's `RaftHandle::handle_rpc` / `handle_forward`), and the
//!   instance-local paths `logs` / `exec` proxied to the hosting machine.
//!
//! Errors are rendered as [`crate::error::ErrorBody`] with the code's HTTP status.

pub mod client;

use crate::Result;
use crate::types::*;
use std::sync::Arc;

/// Everything a handler may need. Fields that exist only on voters are `Option`.
#[derive(Clone)]
pub struct ApiContext {
    pub cfg: Arc<crate::NodeConfig>,
    pub local: crate::local::LocalHandle,
    pub cluster: Option<crate::NodeCluster>,
    /// Set on the machine side (logs, exec, metrics of local instances).
    pub machine: Option<crate::machine::MachineContext>,
    /// Leader memory fed by the peer API (contact times, usage).
    pub contact: Arc<crate::leader::ContactTracker>,
    pub metrics: Arc<std::sync::Mutex<crate::scaling::Metrics>>,
}

/// `/v1/...`
pub fn admin_router(ctx: ApiContext) -> axum::Router {
    todo!("F")
}

/// `/peer/v1/...`
pub fn peer_router(ctx: ApiContext) -> axum::Router {
    todo!("F")
}

/// Serves both routers on the TLS listener (peer paths require a cluster certificate) and
/// the admin router on the Unix socket (`0600`, root).
pub async fn serve(
    ctx: ApiContext,
    shutdown: tokio::sync::watch::Receiver<bool>,
) -> Result<Vec<tokio::task::JoinHandle<()>>> {
    todo!("F")
}

/// `GET /v1/status` body.
#[derive(Clone, Debug, serde::Serialize, serde::Deserialize)]
pub struct ClusterStatus {
    pub id: uuid::Uuid,
    pub name: String,
    pub revision: u64,
    pub leader: Option<MachineId>,
    pub voters: Vec<MachineId>,
    pub machines: u64,
    pub pods: u64,
    pub instances: u64,
}

/// `GET /v1/resources` body.
#[derive(Clone, Debug, Default, serde::Serialize, serde::Deserialize)]
pub struct ClusterResources {
    pub capacity: Quantity,
    pub allocatable: Quantity,
    pub allocated: Quantity,
    pub available: Quantity,
}
