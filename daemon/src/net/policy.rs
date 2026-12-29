//! Owner: E. Plan: Networking ("Policy").
//!
//! One nftables ruleset (`table inet nca`) in the forward hook, rendered as text and applied
//! atomically with `nft -f -`. Also masquerades traffic leaving the pod CIDR.
//!
//! The `bridge` family is not used (WSL2 and some kernels do not build it): with
//! `br_netfilter` loaded, bridged pod-to-pod traffic on one machine passes the `inet`
//! forward hook too, so one table covers same-machine and cross-machine traffic.
//!
//! Both ends decide, each from its own view. The sending machine decides which new
//! connections its own pods (addresses in its block) may open: everything else from a local
//! pod into the pod CIDR is refused, a TCP reset or an ICMP administratively-prohibited
//! (G13). The receiving machine decides which new connections from other machines its pods
//! may accept (chain `inbound`): everything else is dropped, not refused, so a SYN sent
//! before it learned a new source pod is retransmitted and passes once it has. A machine
//! whose view is stale keeps its last rules, so a reused address does not inherit them on
//! the other end. ICMP is allowed along every allowed pair, so `ping` works wherever a
//! connection may be opened.
//!
//! Established flows between pods are decided again for every packet, at both ends (chain
//! `established`): a flow lasts as long as the grant that admitted it (an app, a direction of
//! a connection, a route), so removing a connection cuts its flows within one rule set.
//! Withdrawn pods keep their flows until they stop, those of a removed route too. ICMP
//! errors of a flow (`related`) and replies from outside the pod CIDR pass.

use super::service;
use crate::types::*;
use std::collections::{BTreeMap, BTreeSet};
use std::fmt::Write;
use std::net::{Ipv4Addr, SocketAddrV4};

/// The full policy table, installed atomically with removal of the startup guard.
pub const TABLE: &str = "nca";
pub(super) const STARTUP_TABLE: &str = "nca_boot";
pub(super) const OVERLAY_AUTH_TABLE: &str = "nca_overlay_auth";
/// A regular chain of the policy and the overlay authorization tables that no rule jumps to.
/// Its one inert rule carries the fingerprint of the text the table was rendered from, so a
/// daemon (a restarted one included) sees that the kernel already holds exactly that table
/// and does not replace it (DECISIONS 50: start-up reconciles by difference).
pub(super) const FINGERPRINT_CHAIN: &str = "fingerprint";
const FINGERPRINT_PREFIX: &str = "nca ";
/// 64-bit FNV-1a of `text`, as 16 hex digits.
pub(super) fn fingerprint_of(text: &str) -> String {
    let mut h: u64 = 0xcbf2_9ce4_8422_2325;
    for b in text.bytes() {
        h ^= u64::from(b);
        h = h.wrapping_mul(0x0100_0000_01b3);
    }
    format!("{h:016x}")
}

/// Closes a `table inet NAME {` definition rendered into `out` with the fingerprint chain of
/// everything rendered so far, and returns that fingerprint.
fn close_with_fingerprint(out: &mut String) -> String {
    let fingerprint = fingerprint_of(out);
    let _ = writeln!(
        out,
        "\tchain {FINGERPRINT_CHAIN} {{\n\t\taccept comment \"{FINGERPRINT_PREFIX}{fingerprint}\"\n\t}}\n}}"
    );
    fingerprint
}

/// The fingerprint in the output of `nft list chain inet TABLE fingerprint`, if any.
pub(super) fn installed_fingerprint(listing: &str) -> Option<&str> {
    let start = listing.find(&format!("comment \"{FINGERPRINT_PREFIX}"))?;
    let rest = &listing[start + "comment \"".len() + FINGERPRINT_PREFIX.len()..];
    let end = rest.find('"')?;
    Some(&rest[..end])
}

/// Whether `table inet NAME` appears in the output of `nft list tables inet`.
pub(super) fn lists_table(tables: &str, name: &str) -> bool {
    tables
        .lines()
        .any(|line| line.split_whitespace().eq(["table", "inet", name]))
}

pub(super) fn set<T: std::fmt::Display>(items: &[T]) -> String {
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
    render_rules(rules, None, &service::Policy::default()).0
}

/// The host's ruleset text and its fingerprint (the comment of the table's fingerprint chain).
#[cfg(test)]
pub(super) fn render_linux(rules: &PolicySet, bridge: &str, overlay: &str) -> (String, String) {
    render_services(rules, bridge, overlay, &service::Policy::default())
}

pub(super) fn render_services(
    rules: &PolicySet,
    bridge: &str,
    overlay: &str,
    services: &service::Policy,
) -> (String, String) {
    let (text, fingerprint) = render_rules(rules, Some((bridge, overlay)), services);
    (text, fingerprint.unwrap_or_default())
}

/// The start-up guards for the tables `installed` (the output of `nft list tables inet`)
/// lacks, as one `nft -f` text (empty when nothing is missing). A daemon restart finds its
/// earlier run's tables and leaves them serving (DECISIONS 50); after a host reboot or on a
/// first start the overlay is closed and the bridge-only policy applies until the feed and
/// the authorization task install the real ones.
pub(super) fn render_startup_guards(
    installed: &str,
    block: Ipv4Net,
    pod_cidr: Option<Ipv4Net>,
    bridge: &str,
    overlay: &str,
    own_ports: [u16; 2],
) -> String {
    let has = |name: &str| lists_table(installed, name);
    let mut out = String::new();
    if !has(OVERLAY_AUTH_TABLE) {
        out.push_str(&render_overlay_authorization(overlay, bridge, own_ports, &[], 0, &[]).0);
    }
    if !has(TABLE) {
        out.push_str(&render_startup(block, pod_cidr, bridge));
    }
    out
}

/// Local workloads may use their own bridge while the current view is unavailable. An
/// existing full policy remains installed until the feed replaces it.
fn render_startup(block: Ipv4Net, pod_cidr: Option<Ipv4Net>, bridge: &str) -> String {
    let block = block.trunc();
    // The ingress runs on the host and can outlive the daemon. A reply with a current view
    // is required before it can proxy to remote pod addresses again.
    let output = pod_cidr.map_or_else(String::new, |cidr| {
        format!(
            "chain output {{\n\
                 type filter hook output priority filter; policy accept;\n\
                 ip daddr {} ip daddr != {block} drop\n\
             }}\n",
            cidr.trunc(),
        )
    });
    let ingress: String = gateway_ingress(block, &format!("\"{bridge}\""))
        .iter()
        .map(|rule| format!("{rule}\n"))
        .collect();
    // No view yet, so no handler run: the whole link-local range is refused.
    let link_local = link_local_rule(&format!("ip saddr {block} iifname \"{bridge}\" "), &[]);
    format!(
        "table inet {STARTUP_TABLE}\n\
         delete table inet {STARTUP_TABLE}\n\
         table inet {STARTUP_TABLE} {{\n\
             {output}\
             chain input {{\n\
                 type filter hook input priority filter; policy accept;\n\
                 ip daddr {block} iifname != {{ \"{bridge}\", \"lo\" }} drop\n\
                 {link_local}\n\
                 {ingress}\
             }}\n\
             chain forward {{\n\
                 type filter hook forward priority filter; policy accept;\n\
                 ip daddr {block} iifname != \"{bridge}\" drop\n\
                 iifname \"{bridge}\" oifname != \"{bridge}\" drop\n\
             }}\n\
         }}\n"
    )
}

/// A separate set bounds WireGuard traffic even while the daemon is stopped. The trusted
/// control plane uses its own credentials and its prefixes have no worker lease deadline.
/// Returns the text and its fingerprint (a worker prefix's timeout is part of it, so a
/// renewal is applied; a set of control prefixes alone renders the same every time).
///
/// The same table keeps pods off the machines' gossip and WireGuard listeners (UDP): what
/// arrives from the bridge for `own_ports` (this machine's, at any of its addresses) is
/// dropped in `input`, and what the bridge sends to one of `listeners` (every enrolled
/// machine's advertised address with its gossip and its WireGuard port) is dropped in
/// `forward`, before routing it out or masquerading it. Other destinations on those ports,
/// pods and outside hosts, are not matched.
pub(super) fn render_overlay_authorization(
    overlay: &str,
    bridge: &str,
    own_ports: [u16; 2],
    prefixes: &[(Ipv4Net, bool)],
    worker_ms: u64,
    listeners: &[SocketAddrV4],
) -> (String, String) {
    let mut out = format!(
        "table inet {OVERLAY_AUTH_TABLE}\ndelete table inet {OVERLAY_AUTH_TABLE}\ntable inet {OVERLAY_AUTH_TABLE} {{\n"
    );
    let _ = writeln!(
        out,
        "\tset permitted {{\n\t\ttype ipv4_addr; flags interval, timeout;"
    );
    let items = prefixes
        .iter()
        .filter_map(|(prefix, control)| {
            if *control {
                Some(prefix.trunc().to_string())
            } else if worker_ms > 0 {
                Some(format!("{} timeout {worker_ms}ms", prefix.trunc()))
            } else {
                None
            }
        })
        .collect::<Vec<_>>();
    if !items.is_empty() {
        let _ = writeln!(out, "\t\telements = {{ {} }}", items.join(", "));
    }
    let _ = writeln!(out, "\t}}");
    let mut ports = own_ports.to_vec();
    ports.sort_unstable();
    ports.dedup();
    let listeners: BTreeSet<&SocketAddrV4> = listeners.iter().collect();
    for (chain, hook, ingress, egress) in [
        ("input", "input", true, false),
        ("forward", "forward", true, true),
        ("output", "output", false, true),
    ] {
        let _ = writeln!(
            out,
            "\tchain {chain} {{\n\t\ttype filter hook {hook} priority filter; policy accept;"
        );
        if ingress {
            let _ = writeln!(out, "\t\tiifname \"{overlay}\" ip saddr != @permitted drop");
        }
        if egress {
            let _ = writeln!(out, "\t\toifname \"{overlay}\" ip daddr != @permitted drop");
        }
        if chain == "input" {
            let _ = writeln!(
                out,
                "\t\tiifname \"{bridge}\" udp dport {} drop",
                set(&ports)
            );
        }
        if chain == "forward" && !listeners.is_empty() {
            let items: Vec<String> = listeners
                .iter()
                .map(|l| format!("{} . {}", l.ip(), l.port()))
                .collect();
            let _ = writeln!(
                out,
                "\t\tiifname \"{bridge}\" ip daddr . udp dport {{ {} }} drop",
                items.join(", ")
            );
        }
        let _ = writeln!(out, "\t}}");
    }
    let fingerprint = close_with_fingerprint(&mut out);
    (out, fingerprint)
}

/// The bridge accepts a TCP handshake only for a currently authorized
/// (local source, service address, primary port). A raw connection to
/// the listener, even from a pod, is never an authorized service call.
fn redirects(out: &mut String, services: &service::Policy, block: Ipv4Net, bridge: &str) {
    let Some(port) = services.listener else {
        return;
    };
    let key = |(ip, to): &service::Flow| format!("{ip} . {} . {}", to.ip(), to.port());
    let _ = writeln!(
        out,
        "\tset private_tcp {{\n\t\ttype ipv4_addr . ipv4_addr . inet_service;"
    );
    if !services.grants.is_empty() {
        let flows = services
            .grants
            .keys()
            .map(key)
            .collect::<Vec<_>>()
            .join(", ");
        let _ = writeln!(out, "\t\telements = {{ {flows} }}");
    }
    let _ = writeln!(out, "\t}}");
    if !services.udp.is_empty() {
        let flows = services
            .udp
            .iter()
            .map(|(k, ip)| format!("{} : {ip}", key(k)))
            .collect::<Vec<_>>()
            .join(", ");
        let _ = writeln!(
            out,
            "\tmap private_udp {{\n\t\ttype ipv4_addr . ipv4_addr . inet_service : ipv4_addr;\n\t\telements = {{ {flows} }}\n\t}}"
        );
    }
    let _ = writeln!(
        out,
        "\tchain private_redirect {{\n\t\ttype nat hook prerouting priority dstnat - 1; policy accept;"
    );
    let _ = writeln!(
        out,
        "\t\tiifname \"{bridge}\" ip saddr . ip daddr . tcp dport @private_tcp dnat ip to {}:{port}",
        super::gateway(block)
    );
    if !services.udp.is_empty() {
        let _ = writeln!(
            out,
            "\t\tiifname \"{bridge}\" meta l4proto udp dnat ip to ip saddr . ip daddr . udp dport map @private_udp"
        );
    }
    let _ = writeln!(out, "\t}}");
}

/// The text, and with `devices` (the host's ruleset) its fingerprint.
fn render_rules(
    rules: &PolicySet,
    devices: Option<(&str, &str)>,
    services: &service::Policy,
) -> (String, Option<String>) {
    let cidr = rules.pod_cidr.trunc();
    let block = rules.block.trunc();
    let handlers: Vec<Ipv4Addr> = rules
        .imds
        .iter()
        .copied()
        .filter(|ip| block.contains(ip))
        .collect();
    let mut out = String::new();
    if devices.is_some() {
        let _ = writeln!(
            out,
            "table inet {STARTUP_TABLE}\ndelete table inet {STARTUP_TABLE}"
        );
    }
    // Create-then-delete-then-define in one transaction: an atomic replace that also works
    // the first time, when the table does not exist yet.
    let _ = writeln!(out, "table inet {TABLE}");
    let _ = writeln!(out, "delete table inet {TABLE}");
    let _ = writeln!(out, "table inet {TABLE} {{");
    established_chain(&mut out, rules, cidr);
    // The receiver's half (declared before the chain that jumps to it): a new flow from
    // another machine into this machine's block passes only along an `inbound` rule.
    let _ = writeln!(out, "\tchain inbound {{");
    allow_rules(
        &mut out,
        &rules.inbound,
        Some(block.hostmask()),
        |ip| cidr.contains(ip) && !block.contains(ip),
        |ip| block.contains(ip),
    );
    let _ = writeln!(out, "\t\tdrop\n\t}}");
    if let Some((bridge, overlay)) = devices {
        redirects(&mut out, services, block, bridge);
        services.boxes.render(&mut out, rules, bridge);
        // Protect host-originated upstream traffic and traffic on the bridge even when a
        // peer is absent and ordinary IP routing would select a physical interface.
        let _ = writeln!(out, "\tchain output {{");
        let _ = writeln!(
            out,
            "\t\ttype filter hook output priority filter; policy accept;"
        );
        let _ = writeln!(
            out,
            "\t\tip daddr {cidr} ip daddr != {block} oifname != \"{overlay}\" drop"
        );
        let _ = writeln!(out, "\t}}");
        let _ = writeln!(out, "\tchain input {{");
        let _ = writeln!(
            out,
            "\t\ttype filter hook input priority filter; policy accept;"
        );
        guard_ingress(&mut out, cidr, block, bridge, overlay);
        if let Some(port) = services.listener {
            let gateway = super::gateway(block);
            let _ = writeln!(
                out,
                "\t\tip daddr {gateway} tcp dport {port} iifname != \"{bridge}\" drop"
            );
            let _ = writeln!(
                out,
                "\t\tip daddr {gateway} tcp dport {port} ip saddr . ct original ip daddr . ct original proto-dst != @private_tcp reject with tcp reset"
            );
        }
        // A link-local address the host holds itself (a local metadata proxy or agent).
        let pods = format!("ip saddr {block} iifname \"{bridge}\" ");
        let _ = writeln!(out, "\t\t{}", link_local_rule(&pods, &handlers));
        for rule in gateway_ingress(block, &format!("{{ \"{bridge}\", \"{overlay}\" }}")) {
            let _ = writeln!(out, "\t\t{rule}");
        }
        let _ = writeln!(out, "\t}}");
    }
    let _ = writeln!(out, "\tchain forward {{");
    let _ = writeln!(
        out,
        "\t\ttype filter hook forward priority filter; policy accept;"
    );
    let _ = writeln!(out, "\t\tmeta nfproto != ipv4 accept");
    if let Some((bridge, overlay)) = devices {
        guard_ingress(&mut out, cidr, block, bridge, overlay);
        // Never route a stale address or an unauthorized probe off the host.
        let _ = writeln!(
            out,
            "\t\tiifname \"{bridge}\" ip daddr {} ip daddr != {cidr} meta l4proto tcp reject with tcp reset",
            service::range(cidr)
        );
        let _ = writeln!(
            out,
            "\t\tiifname \"{bridge}\" ip daddr {} ip daddr != {cidr} reject with icmpx type admin-prohibited",
            service::range(cidr)
        );
    }
    // Every packet between pods asks whether its grant still holds; replies to pods' own
    // requests outside the pod CIDR and ICMP errors of a flow pass.
    let _ = writeln!(out, "\t\tct state related accept");
    let _ = writeln!(
        out,
        "\t\tct state established ip saddr {cidr} ip daddr {cidr} jump established"
    );
    let _ = writeln!(out, "\t\tct state established accept");
    let _ = writeln!(out, "\t\tip saddr != {block} ip daddr {block} jump inbound");
    let _ = writeln!(out, "\t\tip saddr != {block} accept");
    // Placed after the accept above, so it decides for this machine's pods only.
    let _ = writeln!(out, "\t\t{}", link_local_rule("", &handlers));
    let _ = writeln!(out, "\t\tip daddr != {cidr} accept");
    // Only our own pods are decided here; drop anything else from a rule.
    allow_rules(
        &mut out,
        &rules.allow,
        None,
        |ip| block.contains(ip),
        |ip| cidr.contains(ip),
    );
    // G13: a connection no rule allows is refused, not silently dropped.
    let _ = writeln!(out, "\t\tmeta l4proto tcp reject with tcp reset");
    let _ = writeln!(out, "\t\treject with icmpx type admin-prohibited");
    let _ = writeln!(out, "\t}}");
    if let Some((_, overlay)) = devices {
        // Runs after `forward`, on what it let through: toward another machine's block only
        // through the overlay. Not in `forward` before its rules, so a new connection no rule
        // allows is refused there also while this machine has no route to that block (its
        // machine is no peer, or the route is not installed yet).
        let _ = writeln!(out, "\tchain overlay_only {{");
        let _ = writeln!(
            out,
            "\t\ttype filter hook forward priority filter + 1; policy accept;"
        );
        let _ = writeln!(
            out,
            "\t\tip daddr {cidr} ip daddr != {block} oifname != \"{overlay}\" drop"
        );
        let _ = writeln!(out, "\t}}");
    }
    let _ = writeln!(out, "\tchain postrouting {{");
    let _ = writeln!(
        out,
        "\t\ttype nat hook postrouting priority srcnat; policy accept;"
    );
    let _ = writeln!(out, "\t\tip saddr {block} ip daddr != {cidr} masquerade");
    let _ = writeln!(out, "\t}}");
    if devices.is_some() {
        let fingerprint = close_with_fingerprint(&mut out);
        return (out, Some(fingerprint));
    }
    let _ = writeln!(out, "}}");
    (out, None)
}

/// The sets and the chain that decide established flows between pods. A rule that admits a
/// new flow marks it with the id of its grant (conntrack mark). A later packet passes while
/// that id is a current grant (`valid`) and each end is on the grant's side for its direction
/// (`from`, `into`), unless the view no longer names that end (`known`): a withdrawn pod on
/// another machine keeps its flows until it stops. A removed grant cuts its flows in both
/// directions; an address given to a pod of another app no longer matches the old grant.
fn established_chain(out: &mut String, rules: &PolicySet, cidr: Ipv4Net) {
    let mut valid = BTreeSet::new();
    let (mut from, mut to) = (BTreeSet::new(), BTreeSet::new());
    for r in &rules.established {
        valid.insert(r.id);
        from.extend(
            r.from
                .iter()
                .filter(|ip| cidr.contains(*ip))
                .map(|ip| (*ip, r.id)),
        );
        to.extend(
            r.to.iter()
                .filter(|ip| cidr.contains(*ip))
                .map(|ip| (*ip, r.id)),
        );
    }
    let mark = |id: &u32| format!("{id:#010x}");
    let member = |(ip, id): &(Ipv4Addr, u32)| format!("{ip} . {}", mark(id));
    let known: Vec<String> = rules
        .known
        .iter()
        .filter(|ip| cidr.contains(*ip))
        .map(Ipv4Addr::to_string)
        .collect();
    // `into`, not `to`: nftables 1.0.2 (Ubuntu 22.04) refuses its own keyword as a name.
    let sets: [(&str, &str, Vec<String>); 4] = [
        ("valid", "mark", valid.iter().map(mark).collect()),
        (
            "from",
            "ipv4_addr . mark",
            from.iter().map(member).collect(),
        ),
        ("into", "ipv4_addr . mark", to.iter().map(member).collect()),
        ("known", "ipv4_addr", known),
    ];
    for (name, kind, items) in sets {
        let _ = writeln!(out, "\tset {name} {{\n\t\ttype {kind};");
        if !items.is_empty() {
            let _ = writeln!(out, "\t\telements = {{ {} }}", items.join(", "));
        }
        let _ = writeln!(out, "\t}}");
    }
    let _ = writeln!(
        out,
        "\tchain established {{\n\t\tct mark != @valid drop\n\
         \t\tct direction original ip saddr @known ip saddr . ct mark != @from drop\n\
         \t\tct direction original ip daddr @known ip daddr . ct mark != @into drop\n\
         \t\tct direction reply ip saddr @known ip saddr . ct mark != @into drop\n\
         \t\tct direction reply ip daddr @known ip daddr . ct mark != @from drop\n\
         \t\taccept\n\t}}"
    );
}

/// One accept rule per rule of `rules`, its addresses cut to `from_ok` and `to_ok` (a rule
/// left without either side is skipped), then ICMP along every pair. Each marks the flow it
/// admits with the id of its grant.
fn allow_rules(
    out: &mut String,
    rules: &[PolicyRule],
    gateway_mask: Option<Ipv4Addr>,
    from_ok: impl Fn(&Ipv4Addr) -> bool,
    to_ok: impl Fn(&Ipv4Addr) -> bool,
) {
    let mut icmp_pairs: BTreeMap<(Vec<Ipv4Addr>, Vec<Ipv4Addr>), u32> = BTreeMap::new();
    for r in rules {
        let mut from: Vec<Ipv4Addr> = r.from.iter().copied().filter(&from_ok).collect();
        let mut to: Vec<Ipv4Addr> = r.to.iter().copied().filter(&to_ok).collect();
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
        let (f, t, id) = (set(&from), set(&to), r.id);
        if id & service::TAG == service::TAG
            && gateway_mask
                .is_some_and(|mask| from.iter().all(|ip| u32::from(*ip) & u32::from(mask) == 1))
        {
            let _ = writeln!(
                out,
                "\t\tip saddr {f} ip daddr {t} ip dscp {} tcp dport {} ct mark set {id:#010x} accept",
                service::DSCP,
                set(&ports)
            );
            continue;
        }
        if ports.is_empty() {
            let _ = writeln!(
                out,
                "\t\tip saddr {f} ip daddr {t} meta l4proto {proto} ct mark set {id:#010x} accept"
            );
        } else {
            let _ = writeln!(
                out,
                "\t\tip saddr {f} ip daddr {t} {proto} dport {} ct mark set {id:#010x} accept",
                set(&ports)
            );
        }
        icmp_pairs.entry((from, to)).or_insert(id);
    }
    for ((from, to), id) in &icmp_pairs {
        let _ = writeln!(
            out,
            "\t\tip saddr {} ip daddr {} meta l4proto icmp ct mark set {id:#010x} accept",
            set(from),
            set(to)
        );
    }
}

/// The instance metadata service.
const IMDS: Ipv4Addr = Ipv4Addr::new(169, 254, 169, 254);
/// The link-local range, where the metadata service and other services of the cloud or of
/// the host answer.
const LINK_LOCAL: &str = "169.254.0.0/16";

/// (P8) This machine's pods reach no address of the link-local range, whether the host
/// routes it on (`forward`) or holds it itself (`input`): a connection is refused. The one
/// exception is a handler run (`handlers`, the addresses of this machine's), which reaches
/// the instance metadata service and no other address of the range. `pods` starts the rule
/// with what selects this machine's pods in its chain.
fn link_local_rule(pods: &str, handlers: &[Ipv4Addr]) -> String {
    let refuse = "reject with icmpx type admin-prohibited";
    if handlers.is_empty() {
        return format!("{pods}ip daddr {LINK_LOCAL} {refuse}");
    }
    let pairs: Vec<String> = handlers.iter().map(|ip| format!("{ip} . {IMDS}")).collect();
    format!(
        "{pods}ip daddr {LINK_LOCAL} ip saddr . ip daddr != {{ {} }} {refuse}",
        pairs.join(", ")
    )
}

/// The ingress listens on TCP ports 80 and 443. Reserve UDP port 443 as well on
/// every address, the bridge gateway included. A pod calls a route at a machine's host
/// address, as any client does; at the gateway, where pods reach only the resolver (53) and
/// the API (7400), traffic arriving on `ifaces` to those ports is refused: a TCP reset, an
/// ICMP port unreachable.
fn gateway_ingress(block: Ipv4Net, ifaces: &str) -> [String; 2] {
    let gateway = super::gateway(block);
    [
        format!(
            "ip daddr {gateway} iifname {ifaces} tcp dport {{ 80, 443 }} reject with tcp reset"
        ),
        format!(
            "ip daddr {gateway} iifname {ifaces} udp dport 443 reject with icmpx type port-unreachable"
        ),
    ]
}

fn guard_ingress(out: &mut String, cidr: Ipv4Net, block: Ipv4Net, bridge: &str, overlay: &str) {
    // Drop plaintext sources from another pod block even for established connections.
    let _ = writeln!(
        out,
        "\t\tip saddr {cidr} ip saddr != {block} iifname != \"{overlay}\" drop"
    );
    let _ = writeln!(
        out,
        "\t\tip saddr {block} iifname != {{ \"{bridge}\", \"lo\" }} drop"
    );
    // Accept external replies to requests pods made, while requiring the tunnel for new
    // connections arriving off the local bridge and claiming a pod destination.
    let _ = writeln!(
        out,
        "\t\tip daddr {block} iifname != {{ \"{bridge}\", \"{overlay}\", \"lo\" }} ct state != {{ established, related }} drop"
    );
}

#[cfg(test)]
mod tests {
    use super::*;

    /// (P8) The link-local range is refused to this machine's pods in `input` and in
    /// `forward`; a handler run of this machine is excepted for the metadata address only.
    #[test]
    fn link_local_is_refused_but_the_metadata_address_to_handler_runs() {
        let mut rules = PolicySet {
            pod_cidr: "100.64.0.0/10".parse().unwrap(),
            block: "100.64.1.0/24".parse().unwrap(),
            allow: vec![],
            imds: vec![],
            inbound: vec![],
            established: vec![],
            known: vec![],
        };
        let lines = |rules: &PolicySet| -> Vec<String> {
            let (text, _) = render_linux(rules, "nca0", "nca-wg");
            text.lines()
                .map(str::trim)
                .filter(|l| l.contains("169.254."))
                .map(String::from)
                .collect()
        };
        let input = "ip saddr 100.64.1.0/24 iifname \"nca0\" ip daddr 169.254.0.0/16";
        let refuse = "reject with icmpx type admin-prohibited";
        assert_eq!(
            lines(&rules),
            [
                format!("{input} {refuse}"),
                format!("ip daddr 169.254.0.0/16 {refuse}"),
            ]
        );
        // A handler run here and one of another machine's block, which is not excepted.
        rules.imds = vec![Ipv4Addr::new(100, 64, 1, 7), Ipv4Addr::new(100, 64, 2, 7)];
        let except = "ip saddr . ip daddr != { 100.64.1.7 . 169.254.169.254 }";
        assert_eq!(
            lines(&rules),
            [
                format!("{input} {except} {refuse}"),
                format!("ip daddr 169.254.0.0/16 {except} {refuse}"),
            ]
        );
    }

    /// A new connection no rule allows meets the reject of `forward` before any overlay check;
    /// the overlay check runs in a later chain, on what `forward` let through.
    #[test]
    fn refusal_precedes_the_overlay_route_check() {
        let rules = PolicySet {
            pod_cidr: "100.64.0.0/10".parse().unwrap(),
            block: "100.64.1.0/24".parse().unwrap(),
            allow: vec![],
            imds: vec![],
            inbound: vec![],
            established: vec![],
            known: vec![],
        };
        let (text, _) = render_linux(&rules, "nca0", "nca-wg");
        let only = "ip daddr 100.64.0.0/10 ip daddr != 100.64.1.0/24 oifname != \"nca-wg\" drop";
        let forward = &text[text.find("chain forward {").unwrap()..];
        let forward = &forward[..forward.find("\n\t}").unwrap()];
        assert!(forward.contains("meta l4proto tcp reject with tcp reset"));
        assert!(!forward.contains("oifname != \"nca-wg\""));
        let later = &text[text.find("chain overlay_only {").unwrap()..];
        let later = &later[..later.find("\n\t}").unwrap()];
        assert!(later.contains("type filter hook forward priority filter + 1; policy accept;"));
        assert!(later.contains(only));
    }
}
