//! A VM's only cable terminates on the pod bridge. The guard on the
//! host end authenticates the source, including raw Ethernet sent by root.
//! The policy below is installed atomically with pod policy. The guard
//! stays closed until that policy recognizes this address.
mod link;
pub(crate) use link::{attach_tap, enable, isolated, prepare, remove, sweep};

use super::{gateway, policy::set};
use crate::types::*;
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet};
use std::fmt::Write;
use std::net::Ipv4Addr;

pub(crate) const KEY: &str = "sandbox_network";
const MARK: &str = "0x4e434142";
const NONPUBLIC: &str = "{ 0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16, 172.16.0.0/12, 192.0.0.0/24, 192.0.2.0/24, 192.88.99.0/24, 192.168.0.0/16, 198.18.0.0/15, 198.51.100.0/24, 203.0.113.0/24, 224.0.0.0/3 }";

#[derive(Serialize, Deserialize)]
pub(crate) struct Grant {
    pub id: String,
    pub incarnation: u64,
    pub apps: BTreeSet<String>,
}

#[derive(Serialize, Deserialize, Clone, PartialEq, Eq, Debug)]
pub(crate) struct Local {
    pub internet: SandboxInternet,
    pub intercept: bool,
}

impl Local {
    pub(crate) fn dns(&self, name: &str) -> bool {
        match &self.internet {
            SandboxInternet::Enabled(enabled) => *enabled,
            SandboxInternet::Allow(entries) => entries.iter().any(|entry| {
                let pattern = entry.split(':').next().unwrap_or_default();
                if let Some(domain) = pattern.strip_prefix("*.") {
                    name.strip_suffix(domain)
                        .is_some_and(|s| s.len() > 1 && s.ends_with('.'))
                } else {
                    name == pattern
                }
            }),
        }
    }

    pub(crate) fn proxy(&self) -> bool {
        self.intercept || matches!(self.internet, SandboxInternet::Allow(_))
    }
}

#[derive(Default, Serialize, Deserialize)]
pub(crate) struct Projection {
    pub grants: BTreeMap<Ipv4Addr, Grant>,
    pub local: BTreeMap<Ipv4Addr, Local>,
    pub machines: BTreeSet<Ipv4Addr>,
    #[serde(skip)]
    pub listener: Option<u16>,
}

impl Projection {
    pub(crate) fn of(view: &View) -> Self {
        view.extra
            .get(KEY)
            .and_then(|v| serde_json::from_value(v.clone()).ok())
            .unwrap_or_default()
    }

    pub(super) fn render(&self, out: &mut String, rules: &PolicySet, bridge: &str) {
        if self.local.is_empty() {
            return;
        }
        let gw = gateway(rules.block);
        let cidr = rules.pod_cidr;
        let group = |select: fn(&Local) -> bool| {
            let ips = self
                .local
                .iter()
                .filter_map(|(ip, p)| select(p).then_some(ip))
                .collect::<Vec<_>>();
            (!ips.is_empty()).then(|| set(&ips))
        };
        let public = group(|p| matches!(p.internet, SandboxInternet::Enabled(true)));
        // The proxy marks upstream sockets before connect. Re-check
        // machine membership at packet time, including on an existing
        // connection whose destination joined after name resolution.
        let _ = writeln!(
            out,
            " chain vm_upstream {{
            type filter hook output priority -9; policy accept;
            meta mark != 0x4e434150 return
            meta nfproto != ipv4 drop
            fib daddr type != unicast drop
            ip daddr {cidr} drop
            ip daddr {{ 0.0.0.0/8, 127.0.0.0/8, 169.254.0.0/16, 224.0.0.0/3 }} drop"
        );
        if !self.machines.is_empty() {
            let _ = writeln!(
                out,
                "  ip daddr {} drop",
                set(&self.machines.iter().collect::<Vec<_>>())
            );
        }
        let _ = writeln!(out, " }}");
        let listed = group(|p| matches!(p.internet, SandboxInternet::Allow(_)));
        let inspect =
            group(|p| p.intercept && matches!(p.internet, SandboxInternet::Enabled(true)));
        // A separate persistent chain drops packets still carrying the
        // guard's mark after this point. It also covers a missing policy.
        let _ = writeln!(
            out,
            " set vm_addresses {{ type ipv4_addr; elements = {{ {} }}; }}",
            self.local
                .keys()
                .map(ToString::to_string)
                .collect::<Vec<_>>()
                .join(", ")
        );
        let _ = writeln!(
            out,
            " chain vm_source {{
            type filter hook prerouting priority -120; policy accept;
            iifname \"{bridge}\" ip saddr @vm_addresses meta mark != {MARK} drop
            iifname \"{bridge}\" ip saddr @vm_addresses meta mark set 0
        }}"
        );
        if let Some(port) = self.listener {
            // Leave pod traffic to the ordinary grants. A listed request
            // cannot reach a host address through any direct forwarding path.
            let _ = writeln!(
                out,
                " chain vm_proxy {{
                type nat hook prerouting priority dstnat - 2; policy accept;
                iifname != \"{bridge}\" return
                ip daddr {cidr} return
                ip daddr 169.254.0.0/16 return"
            );
            if let Some(ips) = listed {
                let _ = writeln!(
                    out,
                    "  ip saddr {ips} meta l4proto tcp dnat ip to {gw}:{port}"
                );
            }
            if let Some(ips) = &inspect {
                let _ = writeln!(out, "  ip saddr {ips} tcp dport 443 dnat ip to {gw}:{port}");
            }
            let _ = writeln!(out, " }}");
        }
        let _ = writeln!(
            out,
            " chain vm_input {{
            type filter hook input priority -10; policy accept;"
        );
        if let Some(port) = self.listener {
            let _ = writeln!(
                out,
                "  ip daddr {gw} tcp dport {port} ip saddr != @vm_addresses drop
                ip daddr {gw} tcp dport {port} ct status dnat iifname \"{bridge}\" accept"
            );
        }
        // An app on this bridge is one hop closer than the gateway, so the
        // kernel sends the guest an ICMP redirect to it. The cable accepts
        // only the gateway as next hop: a guest that followed the redirect
        // would lose every later packet to that app.
        let _ = writeln!(out, "  ip saddr @vm_addresses ip daddr {gw} ct original ip daddr {gw} meta l4proto {{ udp, tcp }} th dport 53 accept
            ip saddr @vm_addresses drop
        }}
        chain vm_output {{
            type filter hook output priority -10; policy accept;
            ip daddr @vm_addresses icmp type redirect drop
            ip daddr @vm_addresses ct direction reply ct state established,related accept
            ip daddr @vm_addresses drop
        }}
        chain vm_forward {{
            type filter hook forward priority -10; policy accept;
            ip daddr @vm_addresses ct direction reply ct state established,related accept
            ip daddr @vm_addresses drop
            meta nfproto != ipv4 return
            ip saddr != @vm_addresses return
            ct status dnat drop
            ip daddr 169.254.0.0/16 drop
            ip daddr {cidr} meta l4proto tcp accept
            ip daddr {cidr} drop
            ip daddr {NONPUBLIC} drop");
        if !self.machines.is_empty() {
            let _ = writeln!(
                out,
                "  ip daddr {} drop",
                set(&self.machines.iter().collect::<Vec<_>>())
            );
        }
        if let Some(ips) = inspect {
            let _ = writeln!(out, "  ip saddr {ips} tcp dport 443 drop");
        }
        if let Some(ips) = public {
            let _ = writeln!(
                out,
                "  ip saddr {ips} meta l4proto {{ tcp, udp, icmp }} accept"
            );
        }
        let _ = writeln!(out, "  drop\n }}");
    }
}
