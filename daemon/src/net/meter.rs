//! (1.2.3) Plan: "What is measured". Per-pod network byte counters: the `inet nca_meter`
//! table, apart from the policy table (`inet nca`), which is replaced whole whenever the
//! policy changes and would take any counter in it along.
//!
//! Three dynamic sets keyed by a pod address of this machine; the packet path adds an
//! element the first time an address sends or receives and gives it its own counter:
//!
//! - `rx_outside`: bytes the pod received from anything that is not a pod (`ingress_bytes`);
//! - `tx_outside`: bytes the pod sent to anything that is not a pod (`egress_bytes`);
//! - `tx_pods`: bytes the pod sent to a pod of the cluster, on this machine or another
//!   (`private_bytes`). What a pod receives from a pod is counted at its sender only.
//!
//! The other end is a pod when its address is in the pod CIDR and is not a machine's bridge
//! gateway. Every machine's block has the cluster's fixed `machine_prefix` (the settings are
//! fixed at init) and its gateway is the block's first host address, so "a gateway" is "host
//! part 1" under this machine's own block mask, with no list of machines to keep current.
//! The gateway is where a machine itself appears to pods: the resolver, health probes, the
//! API, and the ingress, which reaches a pod of its own machine across the bridge and a pod of
//! another machine through the overlay from its own gateway (`overlay::reconcile_routes`).
//! Any other address outside the pod CIDR (this host's own addresses, other hosts, the
//! internet) is not a pod either. So traffic through a route, health probes and DNS count as
//! ingress and egress.
//!
//! Hooks, each after the filter chains at priority 0 (the policy, Docker's iptables), so a
//! dropped packet is not counted: `forward` (pod to pod on the bridge, through
//! `br_netfilter`; pod to and from another machine through the overlay; pod to and from the
//! outside before masquerading and after its reversal), `input` (pod to this machine) and
//! `output` (this machine to a pod). A packet crosses exactly one of them.
//!
//! The table is only ever added to: sets are declared with `add` and never flushed, the
//! chains are flushed and refilled in the same transaction, so applying the text again (a
//! restart, a changed input) keeps every element and its counter. An address's elements go
//! only through [`render_forget`].
//!
//! Relies on: nftables `inet` family, dynamic sets (`flags dynamic`) updated from the packet
//! path with a per-element `counter` (`update @set { ip saddr counter }`), bitwise matches on
//! an address (`ip daddr & 0.0.0.255 != 0.0.0.1`), `nft -j` listings. All of it is in Linux
//! 5.15 with nftables 1.0.2 (Ubuntu 22.04).

use crate::machine::netmeter::NetCounters;
use crate::types::Ipv4Net;
use crate::{Error, Result};
use std::collections::HashMap;
use std::fmt::Write;
use std::net::Ipv4Addr;

/// The metering table (`inet` family). `nca leave` and `nca purge` remove it with every
/// other `inet nca_*` table.
pub const TABLE: &str = "nca_meter";
/// Bytes received from anything that is not a pod.
pub const RX_OUTSIDE: &str = "rx_outside";
/// Bytes sent to anything that is not a pod.
pub const TX_OUTSIDE: &str = "tx_outside";
/// Bytes sent to pods.
pub const TX_PODS: &str = "tx_pods";
const SETS: [&str; 3] = [RX_OUTSIDE, TX_OUTSIDE, TX_PODS];
/// Elements per set: more than a machine's block holds at any `machine_prefix` in use.
const SET_SIZE: u32 = 65536;
/// After the filter chains at priority 0 (the policy table, Docker's iptables).
const PRIORITY: i32 = 10;

/// The text for `nft -f` that creates the table where it is missing and makes its rules those
/// for `block` (this machine's) in `pod_cidr`, keeping every set element and counter; and its
/// fingerprint (the comment of the table's fingerprint chain).
pub fn render(block: Ipv4Net, pod_cidr: Ipv4Net) -> (String, String) {
    let block = block.trunc();
    let cidr = pod_cidr.trunc();
    let gateway = super::gateway(block);
    let hostmask = block.hostmask();
    let t = format!("inet {TABLE}");
    let mut out = format!("add table {t}\n");
    for set in SETS {
        let _ = writeln!(
            out,
            "add set {t} {set} {{ type ipv4_addr; size {SET_SIZE}; flags dynamic; }}"
        );
    }
    let _ = writeln!(out, "add chain {t} sent\nadd chain {t} received");
    for hook in ["forward", "input", "output"] {
        let _ = writeln!(
            out,
            "add chain {t} {hook} {{ type filter hook {hook} priority {PRIORITY}; policy accept; }}"
        );
    }
    let _ = writeln!(out, "add chain {t} {}", super::policy::FINGERPRINT_CHAIN);
    for chain in ["sent", "received", "forward", "input", "output"] {
        let _ = writeln!(out, "flush chain {t} {chain}");
    }
    // The other end is a pod: in the pod CIDR and not a machine's gateway (host part 1).
    let pod = |field: &str| format!("ip {field} {cidr} ip {field} & {hostmask} != 0.0.0.1");
    // Both halves of a proxied private call are metered only at their
    // sending pod. At the caller the original VIP survives DNAT. At the
    // backend a remote gateway is marked by the inbound grant, and a
    // same-machine relay here (it does not pass through forward).
    let tag = super::service::TAG;
    let _ = writeln!(
        out,
        "add rule {t} output ip saddr {gateway} ip daddr {block} ip dscp {} meta l4proto tcp ct mark set {tag:#010x}",
        super::service::DSCP
    );
    let _ = writeln!(
        out,
        "add rule {t} sent ip daddr {gateway} ct original ip daddr {} update @{TX_PODS} {{ ip saddr counter }} return",
        super::service::range(cidr)
    );
    let _ = writeln!(
        out,
        "add rule {t} received ip saddr {gateway} ct original ip daddr {} return",
        super::service::range(cidr)
    );
    let _ = writeln!(
        out,
        "add rule {t} sent ip daddr {cidr} ct mark & {tag:#010x} == {tag:#010x} update @{TX_PODS} {{ ip saddr counter }} return"
    );
    let _ = writeln!(
        out,
        "add rule {t} received ip saddr {cidr} ct mark & {tag:#010x} == {tag:#010x} return"
    );
    let _ = writeln!(
        out,
        "add rule {t} sent {} update @{TX_PODS} {{ ip saddr counter }} return",
        pod("daddr")
    );
    let _ = writeln!(
        out,
        "add rule {t} sent update @{TX_OUTSIDE} {{ ip saddr counter }}"
    );
    let _ = writeln!(out, "add rule {t} received {} return", pod("saddr"));
    let _ = writeln!(
        out,
        "add rule {t} received update @{RX_OUTSIDE} {{ ip daddr counter }}"
    );
    // A pod of this machine: in its block, not its gateway.
    let local = |field: &str| format!("ip {field} {block} ip {field} != {gateway}");
    for (hook, field, chain) in [
        ("forward", "saddr", "sent"),
        ("forward", "daddr", "received"),
        ("input", "saddr", "sent"),
        ("output", "daddr", "received"),
    ] {
        let _ = writeln!(out, "add rule {t} {hook} {} jump {chain}", local(field));
    }
    let fingerprint = super::policy::fingerprint_of(&out);
    let chain = super::policy::FINGERPRINT_CHAIN;
    let _ = writeln!(
        out,
        "flush chain {t} {chain}\nadd rule {t} {chain} accept comment \"nca {fingerprint}\""
    );
    (out, fingerprint)
}

/// The text for `nft -f` that removes `addr`'s elements from the three sets, whether or not
/// it has them: each is added (a no-op where it exists) and deleted in one transaction.
pub fn render_forget(addr: Ipv4Addr) -> String {
    let mut out = String::new();
    for set in SETS {
        let _ = writeln!(
            out,
            "add element inet {TABLE} {set} {{ {addr} }}\ndelete element inet {TABLE} {set} {{ {addr} }}"
        );
    }
    out
}

/// The counters in `nft -j list table inet nca_meter`, by pod address. An address is listed
/// when it has a counter in at least one set; the others read 0. Elements without a counter
/// and anything not of the three sets are ignored.
pub fn parse(listing: &str) -> Result<HashMap<Ipv4Addr, NetCounters>> {
    let doc: serde_json::Value = serde_json::from_str(listing)?;
    let items = doc
        .get("nftables")
        .and_then(serde_json::Value::as_array)
        .ok_or_else(|| Error::invalid("nft -j: the listing has no \"nftables\" array"))?;
    let mut out: HashMap<Ipv4Addr, NetCounters> = HashMap::new();
    for item in items {
        let Some(set) = item.get("set") else {
            continue;
        };
        if set.get("table").and_then(|v| v.as_str()) != Some(TABLE)
            || set.get("family").and_then(|v| v.as_str()) != Some("inet")
        {
            continue;
        }
        let field: fn(&mut NetCounters) -> &mut u64 = match set.get("name").and_then(|v| v.as_str())
        {
            Some(RX_OUTSIDE) => |c| &mut c.ingress_bytes,
            Some(TX_OUTSIDE) => |c| &mut c.egress_bytes,
            Some(TX_PODS) => |c| &mut c.private_bytes,
            _ => continue,
        };
        let elements = set.get("elem").and_then(|v| v.as_array());
        for element in elements.into_iter().flatten() {
            // `{"elem": {"val": "10.0.1.2", "counter": {"packets": 3, "bytes": 252}}}`; an
            // element without a statement is the bare value.
            let element = element.get("elem").unwrap_or(element);
            let Some(addr) = element
                .get("val")
                .and_then(|v| v.as_str())
                .and_then(|v| v.parse::<Ipv4Addr>().ok())
            else {
                continue;
            };
            let Some(bytes) = element
                .get("counter")
                .and_then(|c| c.get("bytes"))
                .and_then(|b| b.as_u64())
            else {
                continue;
            };
            *field(out.entry(addr).or_default()) = bytes;
        }
    }
    Ok(out)
}
