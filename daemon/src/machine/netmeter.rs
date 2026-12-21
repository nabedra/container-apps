//! (1.2.3) Plan: "What is measured". The network bytes of this machine's pods, by pod
//! address, from the `inet nca_meter` table ([`crate::net::meter`] has the rules and what
//! each counter holds). The table is installed beside the policy (`HostNet::apply_policy`),
//! put back when it is found missing, and never flushed: a policy change and a daemon restart
//! leave the counters of running pods as they are. The counters of an address last until
//! [`forget`]: a later pod with the same address starts at zero only after it.

use super::MachineContext;
use std::collections::HashMap;
use std::net::Ipv4Addr;

/// Cumulative bytes of one pod address since its counters were created.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct NetCounters {
    pub ingress_bytes: u64,
    pub egress_bytes: u64,
    pub private_bytes: u64,
}

/// The counters of every pod address on this machine that has any. Reads the kernel once.
pub async fn read(ctx: &MachineContext) -> crate::Result<HashMap<Ipv4Addr, NetCounters>> {
    ctx.net.read_meter().await
}

/// Ends the counters of `addr`: a later pod with the same address starts at zero.
pub async fn forget(ctx: &MachineContext, addr: Ipv4Addr) -> crate::Result<()> {
    ctx.net.forget_meter(addr).await
}
