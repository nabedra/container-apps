//! Owner: E. Plan: Networking, Contracts (`trait HostNet`), Tests (live check step 3).
//!
//! [`LinuxNet`] implements [`crate::HostNet`]: the `nca` Docker bridge (via
//! `crate::docker::Docker::ensure_network`), the VXLAN device (VNI 88, port 4789, learning
//! off) with one route, neighbour and FDB entry per peer in the view ([`overlay`]), and the
//! nftables ruleset in the `inet` forward hook with `br_netfilter` ([`policy`]). [`dns`] is
//! the pod resolver on the bridge gateway. Also the pure functions that turn a view into
//! peers, policy and DNS records, so the machine side only feeds them.
//!
//! Every name or address that reaches `ip` or `nft` is validated or typed first (R7).

pub mod dns;
pub mod overlay;
pub mod policy;

use crate::types::*;
use crate::{HostNet, Result};
use async_trait::async_trait;

pub struct LinuxNet {
    pub cfg: std::sync::Arc<crate::NodeConfig>,
}

#[async_trait]
impl HostNet for LinuxNet {
    async fn ensure(&self, block: Ipv4Net, peers: &[PeerRoute]) -> Result<()> {
        todo!("E")
    }
    async fn apply_policy(&self, rules: &PolicySet) -> Result<()> {
        todo!("E")
    }
}

/// Peers this machine needs overlay entries for: machines hosting endpoints in the view.
pub fn peers_from_view(view: &View) -> Vec<PeerRoute> {
    todo!("E")
}

/// The policy set for this machine: same-app allowed, cross-app only through `Connection`s.
pub fn policy_from_view(view: &View) -> PolicySet {
    todo!("E")
}

/// Ready upstreams for each route (ingress machines).
pub fn routes_from_view(view: &View) -> Vec<ResolvedRoute> {
    todo!("E")
}
