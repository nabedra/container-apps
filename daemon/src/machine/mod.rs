//! Owner: D. Plan: Architecture ("Machine reconciler", "Observed state", "Every other
//! machine is a plain member"), Protocol rules ("Machine reconciler order", "Start failure",
//! "Boot fencing", "Status reports", "Secrets"), Tests T4.
//!
//! Everything that runs on every machine: view sync ([`view`]), the machine reconciler
//! ([`reconciler`], an I/O-free planner plus an executor over [`crate::ContainerRuntime`]),
//! health checks ([`health`]), status reports ([`status`]), volumes ([`volumes`]), and the
//! logs / exec / metrics paths the API calls on the machine that hosts an instance.

pub mod health;
pub mod reconciler;
pub mod status;
pub mod view;
pub mod volumes;

use crate::types::*;
use crate::{ContainerRuntime, HostNet, Proxy, Result};
use std::sync::Arc;

/// Everything the machine side needs; built by `Node::start` after enrolment.
#[derive(Clone)]
pub struct MachineContext {
    pub cfg: Arc<crate::NodeConfig>,
    pub me: MachineId,
    pub runtime: Arc<dyn ContainerRuntime>,
    pub net: Arc<dyn HostNet>,
    pub proxy: Arc<dyn Proxy>,
    pub local: crate::local::LocalHandle,
    pub view: view::ViewCache,
    pub status: status::StatusSender,
    pub data_key: crate::auth::DataKey,
    /// DNS table updates go to `net::dns`.
    pub dns: crate::net::dns::DnsHandle,
}

/// Starts view sync, the reconciler loop, health checks and status sending.
pub async fn start(
    ctx: MachineContext,
    shutdown: tokio::sync::watch::Receiver<bool>,
) -> Result<Vec<tokio::task::JoinHandle<()>>> {
    todo!("D")
}

/// `GET .../instances/{n}/logs` on the hosting machine.
pub async fn logs(ctx: &MachineContext, instance: &InstanceId, follow: bool) -> Result<LogStream> {
    todo!("D")
}

/// `POST .../instances/{n}/exec` on the hosting machine (should-ship).
pub async fn exec(
    ctx: &MachineContext,
    instance: &InstanceId,
    cmd: &[String],
) -> Result<ExecOutput> {
    todo!("D")
}

/// Usage of this machine's instances (`/v1/metrics`, autoscaling input).
pub async fn metrics(ctx: &MachineContext) -> Result<Vec<(InstanceId, Usage)>> {
    todo!("D")
}
