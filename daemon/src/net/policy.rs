//! Owner: E. Plan: Networking ("Policy").
//!
//! One nftables ruleset (`table inet nca`) in the forward hook, rendered as text and applied
//! atomically with `nft -f -`. Also masquerades traffic leaving the pod CIDR.

use crate::types::*;

/// The full ruleset text for `nft -f`.
pub fn render(rules: &PolicySet) -> String {
    todo!("E")
}
