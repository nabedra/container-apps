// owner: TA
//! Behavioural fakes for the three host traits (plan: Tests, "Only Docker, host networking
//! and Caddy are replaced by behavioural fakes in daemon/tests/support/"). TA fills them;
//! each fake keeps its state in memory and can be inspected and faulted by the tests.

#![allow(dead_code, unused)]

use async_trait::async_trait;
use nabedra_container_apps::types::*;
use nabedra_container_apps::{ContainerRuntime, HostNet, Proxy, Result};
use std::time::Duration;

#[derive(Default)]
pub struct FakeRuntime {}

#[async_trait]
impl ContainerRuntime for FakeRuntime {
    async fn pull(&self, image: &ImageRef, auth: Option<&RegistryAuth>) -> Result<ImageDigest> {
        todo!("TA")
    }
    async fn create(&self, spec: &ContainerSpec) -> Result<ContainerId> {
        todo!("TA")
    }
    async fn start(&self, id: &ContainerId) -> Result<()> {
        todo!("TA")
    }
    async fn stop(&self, id: &ContainerId, grace: Duration) -> Result<()> {
        todo!("TA")
    }
    async fn remove(&self, id: &ContainerId) -> Result<()> {
        todo!("TA")
    }
    async fn list(&self) -> Result<Vec<ContainerStatus>> {
        todo!("TA")
    }
    async fn exec(&self, id: &ContainerId, cmd: &[String]) -> Result<ExecOutput> {
        todo!("TA")
    }
    async fn logs(&self, id: &ContainerId, follow: bool) -> Result<LogStream> {
        todo!("TA")
    }
    async fn stats(&self, id: &ContainerId) -> Result<Usage> {
        todo!("TA")
    }
}

#[derive(Default)]
pub struct FakeNet {}

#[async_trait]
impl HostNet for FakeNet {
    async fn ensure(&self, block: Ipv4Net, peers: &[PeerRoute]) -> Result<()> {
        todo!("TA")
    }
    async fn apply_policy(&self, rules: &PolicySet) -> Result<()> {
        todo!("TA")
    }
}

#[derive(Default)]
pub struct FakeProxy {}

#[async_trait]
impl Proxy for FakeProxy {
    async fn load(&self, routes: &[ResolvedRoute]) -> Result<()> {
        todo!("TA")
    }
}
