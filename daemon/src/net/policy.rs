//! Owner: E. Plan: Networking ("Policy").
//!
//! One nftables ruleset (`table inet nca`) in the forward hook, rendered as text and applied
//! atomically with `nft -f -`. Also masquerades traffic leaving the pod CIDR.
//!
//! The `bridge` family is not used (WSL2 and some kernels do not build it): with
//! `br_netfilter` loaded, bridged pod-to-pod traffic on one machine passes the `inet`
//! forward hook too, so one table covers same-machine and cross-machine traffic.
//!
//! Enforcement is at the source: a machine decides which new connections its own pods
//! (addresses in its block) may open. Everything else from a local pod into the pod CIDR
//! is refused, a TCP reset or an ICMP administratively-prohibited (G13). Replies pass as
//! `established,related`. ICMP is allowed along every allowed pair, so `ping` works
//! wherever a connection may be opened.

use crate::types::*;
use std::collections::BTreeSet;
use std::fmt::Write;
use std::net::Ipv4Addr;

/// The nftables table name. Only this table is ever replaced.
pub const TABLE: &str = "nca";

fn set<T: std::fmt::Display>(items: &[T]) -> String {
    if items.len() == 1 {
        return items[0].to_string();
    }
    let mut s = String::from("{ ");
    for (i, x) in items.iter().enumerate() {
        if i > 0 {
            s.push_str(", ");
        }
        let _ = write!(s, "{x}");
    }
    s.push_str(" }");
    s
}

/// The full ruleset text for `nft -f`.
pub fn render(rules: &PolicySet) -> String {
    let cidr = rules.pod_cidr.trunc();
    let block = rules.block.trunc();
    let mut out = String::new();
    // Create-then-delete-then-define in one transaction: an atomic replace that also works
    // the first time, when the table does not exist yet.
    let _ = writeln!(out, "table inet {TABLE}");
    let _ = writeln!(out, "delete table inet {TABLE}");
    let _ = writeln!(out, "table inet {TABLE} {{");
    let _ = writeln!(out, "\tchain forward {{");
    let _ = writeln!(
        out,
        "\t\ttype filter hook forward priority filter; policy accept;"
    );
    let _ = writeln!(out, "\t\tmeta nfproto != ipv4 accept");
    let _ = writeln!(out, "\t\tct state established,related accept");
    let _ = writeln!(out, "\t\tip saddr != {block} accept");
    let _ = writeln!(out, "\t\tip daddr != {cidr} accept");

    let mut icmp_pairs: BTreeSet<(Vec<Ipv4Addr>, Vec<Ipv4Addr>)> = BTreeSet::new();
    for r in &rules.allow {
        // Only our own pods are decided here; drop anything else from the rule.
        let mut from: Vec<Ipv4Addr> = r
            .from
            .iter()
            .copied()
            .filter(|ip| block.contains(ip))
            .collect();
        let mut to: Vec<Ipv4Addr> =
            r.to.iter()
                .copied()
                .filter(|ip| cidr.contains(ip))
                .collect();
        from.sort();
        from.dedup();
        to.sort();
        to.dedup();
        if from.is_empty() || to.is_empty() {
            continue;
        }
        let proto = match r.protocol {
            Protocol::Tcp => "tcp",
            Protocol::Udp => "udp",
        };
        let mut ports: Vec<u16> = r.ports.iter().copied().filter(|p| *p != 0).collect();
        ports.sort();
        ports.dedup();
        let (f, t) = (set(&from), set(&to));
        if ports.is_empty() {
            let _ = writeln!(
                out,
                "\t\tip saddr {f} ip daddr {t} meta l4proto {proto} accept"
            );
        } else {
            let _ = writeln!(
                out,
                "\t\tip saddr {f} ip daddr {t} {proto} dport {} accept",
                set(&ports)
            );
        }
        icmp_pairs.insert((from, to));
    }
    for (from, to) in &icmp_pairs {
        let _ = writeln!(
            out,
            "\t\tip saddr {} ip daddr {} meta l4proto icmp accept",
            set(from),
            set(to)
        );
    }
    // G13: a connection no rule allows is refused, not silently dropped.
    let _ = writeln!(out, "\t\tmeta l4proto tcp reject with tcp reset");
    let _ = writeln!(out, "\t\treject with icmpx type admin-prohibited");
    let _ = writeln!(out, "\t}}");
    let _ = writeln!(out, "\tchain postrouting {{");
    let _ = writeln!(
        out,
        "\t\ttype nat hook postrouting priority srcnat; policy accept;"
    );
    let _ = writeln!(out, "\t\tip saddr {block} ip daddr != {cidr} masquerade");
    let _ = writeln!(out, "\t}}");
    let _ = writeln!(out, "}}");
    out
}
