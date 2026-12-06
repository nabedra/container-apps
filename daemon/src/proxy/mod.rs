//! Owner: E. Plan: Networking ("Caddy runs with host networking on machines labelled
//! ingress=true"), Contracts (`trait Proxy`), live check step 4.
//!
//! [`Caddy`] implements [`crate::Proxy`]: runs the Caddy container (host network, data in
//! `/var/lib/nca/caddy/`) and posts the full JSON config to `127.0.0.1:2019/load` with
//! `hyper` over TCP whenever routes or ready endpoints change.

use crate::types::*;
use crate::{Proxy, Result};
use async_trait::async_trait;
use std::sync::Arc;

pub struct Caddy {
    pub cfg: Arc<crate::NodeConfig>,
    pub runtime: Arc<dyn crate::ContainerRuntime>,
}

impl Caddy {
    /// Starts (or adopts) the Caddy container on an ingress machine.
    pub async fn ensure_running(&self) -> Result<()> {
        todo!("E")
    }
}

/// The Caddy JSON config for `routes` (`https`: `true` ACME, `false` HTTP only, `"internal"`
/// Caddy's local CA).
pub fn render(routes: &[ResolvedRoute]) -> serde_json::Value {
    todo!("E")
}

#[async_trait]
impl Proxy for Caddy {
    async fn load(&self, routes: &[ResolvedRoute]) -> Result<()> {
        todo!("E")
    }
}
