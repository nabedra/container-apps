//! Owner: E. Plan: Networking ("The overlay is routed").
//!
//! VXLAN device and per-peer route, neighbour and forwarding entries, through `ip` and
//! `bridge` commands (argument vectors, never a shell). Diffing against what is installed
//! keeps `ensure` idempotent.

use crate::Result;
use crate::types::*;

/// Commands (program, args) that take the host from `current` to `desired` peers.
pub fn diff(
    current: &[PeerRoute],
    desired: &[PeerRoute],
    cfg: &crate::NodeConfig,
) -> Vec<(String, Vec<String>)> {
    todo!("E")
}

/// Reads the installed peer entries.
pub async fn installed(cfg: &crate::NodeConfig) -> Result<Vec<PeerRoute>> {
    todo!("E")
}
