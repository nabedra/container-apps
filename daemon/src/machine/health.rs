//! Owner: D. Plan: Scope ("health checks"), SDK reference (`HealthCheck`), Tests T4
//! (readiness gates DNS and routes, liveness restart).
//!
//! Startup, readiness and liveness probes per running instance: HTTP and TCP from the
//! host to the pod address, exec through the runtime.

use crate::types::*;

/// One probe result.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ProbeResult {
    Success,
    Failure,
}

/// Runs one probe against an instance at `ip`.
pub async fn probe(
    runtime: &dyn crate::ContainerRuntime,
    container: &ContainerId,
    ip: std::net::Ipv4Addr,
    check: &HealthCheck,
) -> ProbeResult {
    todo!("D")
}

/// Per-instance probe state: consecutive failures against `retries`.
#[derive(Debug, Default)]
pub struct ProbeState {
    pub started: bool,
    pub ready: bool,
    pub failures: u32,
}
