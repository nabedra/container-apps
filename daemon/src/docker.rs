//! Owner: D. Plan: Decisions ("Containers and image pulls"), Contracts (`trait
//! ContainerRuntime`), Protocol rules ("Boot fencing": restart policy `no`).
//!
//! Docker Engine API over `/var/run/docker.sock`, spoken with `hyper` (HTTP/1.1 client
//! connection over a `tokio::net::UnixStream`, `hyper_util::rt::TokioIo`). No `bollard`:
//! the handful of endpoints used (images/create, containers create/start/stop/delete/json,
//! exec, logs, stats, networks) are cheaper to call directly than to adapt.

use crate::types::*;
use crate::{ContainerRuntime, Result};
use async_trait::async_trait;
use std::path::PathBuf;
use std::time::Duration;

pub struct Docker {
    pub socket: PathBuf,
}

impl Docker {
    pub fn new(socket: PathBuf) -> Docker {
        Docker { socket }
    }

    /// Creates the `nca` bridge network for this machine's block (bridge `nca0`, gateway
    /// `.1`, masquerade off) if missing. Called by `net` before `HostNet::ensure` routes.
    pub async fn ensure_network(&self, name: &str, bridge: &str, block: Ipv4Net) -> Result<()> {
        todo!("D")
    }
}

#[async_trait]
impl ContainerRuntime for Docker {
    async fn pull(&self, image: &ImageRef, auth: Option<&RegistryAuth>) -> Result<ImageDigest> {
        todo!("D")
    }
    async fn create(&self, spec: &ContainerSpec) -> Result<ContainerId> {
        todo!("D")
    }
    async fn start(&self, id: &ContainerId) -> Result<()> {
        todo!("D")
    }
    async fn stop(&self, id: &ContainerId, grace: Duration) -> Result<()> {
        todo!("D")
    }
    async fn remove(&self, id: &ContainerId) -> Result<()> {
        todo!("D")
    }
    async fn list(&self) -> Result<Vec<ContainerStatus>> {
        todo!("D")
    }
    async fn exec(&self, id: &ContainerId, cmd: &[String]) -> Result<ExecOutput> {
        todo!("D")
    }
    async fn logs(&self, id: &ContainerId, follow: bool) -> Result<LogStream> {
        todo!("D")
    }
    async fn stats(&self, id: &ContainerId) -> Result<Usage> {
        todo!("D")
    }
}
