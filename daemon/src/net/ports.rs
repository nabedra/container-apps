//! Owner: E. Plan: Networking ("Policy"), 1.2.2.
//!
//! One guard per pod interface (`table netdev nca_ports`): a chain with an ingress hook on the
//! host end of the pod's veth pair. The `inet` policy knows a pod only by its address and the
//! bridge, and a pod with a raw socket (Docker's default capabilities include `NET_RAW`) can
//! write any address into a packet. The guard lets through IPv4 from the pod's own address
//! and MAC, and ARP that announces that address (or 0.0.0.0, a probe) with that MAC; it
//! drops everything else the pod sends: other sources, VLAN-tagged frames, IPv6, other
//! protocols. So a pod can neither borrow another pod's grants nor take its address over on
//! the bridge. IPv4 to a broadcast or multicast MAC or address is dropped too: the `inet`
//! policy passes destinations outside the pod CIDR, so the bridge would hand such a packet
//! to the pods of other apps. Pods talk by unicast and ARP; nothing else needs those.
//!
//! The chain is named after the device and ends with a rule whose comment (the marker) names
//! a fingerprint of the chain's rules, the address, the MAC, the device's index and the
//! container, so the reconcile pass reads the kernel's table once and writes only what is
//! missing: a guard is there before a pod's program runs (`docker::pod_runtime`; on Docker's
//! network it is added at once after the container starts), and added again where the table
//! lost it or holds rules of another version. The host end is found from the
//! kernel, never from the pod's file system: the one port of the pod bridge whose other end is
//! in the network namespace of the container's process, and is that namespace's only veth.
//!
//! The `bridge` family is not used (WSL2 and other kernels are built without it). A kernel
//! without the `netdev` family or its ingress hook gets one warning, and pods run unguarded.

use crate::types::*;
use crate::{Error, Result};
use std::collections::{BTreeMap, HashMap};
use std::fmt::Write;
use std::net::Ipv4Addr;

use super::netlink::{self, Socket};
use super::{nft, valid_ifname};

/// The table of the guards, in the `netdev` family.
pub const TABLE: &str = "nca_ports";
const MARKER: &str = "nca ";
const OWN_DEVICE: &str = "ncp";
/// What the support check asks: the kernel validates it and commits nothing.
const PROBE: &str =
    "table netdev nca_check { chain c { type filter hook ingress device \"lo\" priority 0; }; }\n";

/// The host end of a pod's veth pair and what its guard admits.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(super) struct Port {
    pub device: String,
    pub ifindex: u32,
    pub ip: Ipv4Addr,
    /// The pod's MAC, lower case.
    pub mac: String,
}

/// A container whose port could not be found is looked up again by the pass after this long.
const RETRY: std::time::Duration = std::time::Duration::from_secs(60);

/// What this run knows: the port of each guarded container, when a lookup last failed, and
/// whether a failure is logged.
#[derive(Default)]
pub(super) struct Memory {
    ports: HashMap<String, Port>,
    failed: HashMap<String, std::time::Instant>,
    warned: bool,
}

/// The accept rules of a port's chain. IPv4 passes only to a unicast MAC (the low bit of the
/// first byte clear) and not to a multicast or the broadcast address.
fn rules(port: &Port) -> String {
    rules_of(&port.device, &port.ip.to_string(), &port.mac)
}

fn rules_of(d: &str, ip: &str, mac: &str) -> String {
    format!(
        "add rule netdev {TABLE} {d} ether saddr {mac} ether daddr & 01:00:00:00:00:00 == 00:00:00:00:00:00 ether type ip ip saddr {ip} ip daddr != {{ 224.0.0.0/4, 255.255.255.255 }} accept\n\
         add rule netdev {TABLE} {d} ether saddr {mac} ether type arp arp saddr ether {mac} arp saddr ip {{ 0.0.0.0, {ip} }} accept\n"
    )
}

/// One chain as an `nft -f` text that replaces whatever the chain held (atomic within its
/// transaction: the hook stays registered while its rules change). The marker starts with a
/// fingerprint of the rules, so a chain that another version wrote is replaced.
fn render(container: &str, port: &Port) -> String {
    let Port {
        device,
        ifindex,
        ip,
        mac,
    } = port;
    let (index, ip) = (ifindex.to_string(), ip.to_string());
    chain(
        device,
        &ip,
        mac,
        &super::policy::fingerprint_of(&rules(port)),
        &index,
        container,
    )
}

/// The guard as the script writes it that starts a pod on our own network
/// (`docker::pod_runtime`): with the script's variables for what is the pod's.
pub(crate) fn template() -> String {
    let chain = chain(
        "$device",
        "${address%/*}",
        "$mac",
        "$fingerprint",
        "$index",
        "$last",
    );
    format!("add table netdev {TABLE}\n{chain}")
}

/// Binds the port of a pod whose container is not started yet.
pub(crate) async fn bind(
    container: &str,
    device: String,
    ifindex: u32,
    ip: Ipv4Addr,
    mac: String,
) -> Result<()> {
    let port = Port {
        device,
        ifindex,
        ip,
        mac,
    };
    let chain = render(container, &port);
    nft::nft(&format!("add table netdev {TABLE}\n{chain}"))
        .await
        .map(drop)
}

/// `$fingerprint` of [`template`].
pub(crate) fn fingerprint(device: &str, ip: Ipv4Addr, mac: &str) -> String {
    super::policy::fingerprint_of(&rules_of(device, &ip.to_string(), mac))
}

/// The host end of the cable of a pod on our own network.
pub(crate) fn device(ip: Ipv4Addr) -> String {
    format!("{OWN_DEVICE}{:08x}", u32::from(ip))
}

fn chain(
    d: &str,
    ip: &str,
    mac: &str,
    fingerprint: &str,
    ifindex: &str,
    container: &str,
) -> String {
    let rules = rules_of(d, ip, mac);
    let mut out = String::new();
    let _ = writeln!(
        out,
        "add chain netdev {TABLE} {d} {{ type filter hook ingress device \"{d}\" priority filter; policy accept; }}"
    );
    let _ = writeln!(out, "flush chain netdev {TABLE} {d}");
    out.push_str(&rules);
    let _ = writeln!(
        out,
        "add rule netdev {TABLE} {d} drop comment \"{MARKER}{fingerprint} {ip} {mac} {ifindex} {container}\""
    );
    out
}

/// The chains in the output of `nft list table netdev nca_ports`, by name: the container and
/// port of its marker, `None` for a chain without one (its rules were flushed) or whose
/// fingerprint is not that of this version's rules.
fn installed(listing: &str) -> BTreeMap<String, Option<(String, Port)>> {
    let mut out = BTreeMap::new();
    let mut chain: Option<String> = None;
    for line in listing.lines().map(str::trim) {
        if let Some(name) = line
            .strip_prefix("chain ")
            .and_then(|rest| rest.strip_suffix('{'))
        {
            let name = name.trim().trim_matches('"').to_string();
            // Only names this module writes; anything else in the table is left alone.
            chain = valid_device(&name).then(|| {
                out.insert(name.clone(), None);
                name
            });
            continue;
        }
        let (Some(name), Some(at)) = (&chain, line.find(&format!("comment \"{MARKER}"))) else {
            continue;
        };
        let marker = &line[at + "comment \"".len() + MARKER.len()..];
        let mut words = marker.trim_end_matches('"').split_whitespace();
        let parsed = (|| {
            let fingerprint = words.next()?;
            let ip = words.next()?.parse().ok()?;
            let mac = words.next()?.to_string();
            let ifindex = words.next()?.parse().ok()?;
            let container = words.next()?.to_string();
            let port = Port {
                device: name.clone(),
                ifindex,
                ip,
                mac,
            };
            (super::policy::fingerprint_of(&rules(&port)) == fingerprint)
                .then_some((container, port))
        })();
        out.insert(name.clone(), parsed);
    }
    out
}

/// A device name that is also a plain `nft` chain name.
fn valid_device(name: &str) -> bool {
    valid_ifname(name).is_ok() && name.starts_with(|c: char| c.is_ascii_alphabetic())
}

/// The index of each of `devices` on this host (`/sys/class/net`), the absent ones left out.
async fn indexes(devices: Vec<String>) -> HashMap<String, u32> {
    tokio::task::spawn_blocking(move || {
        devices
            .into_iter()
            .filter_map(|d| {
                let index = std::fs::read_to_string(format!("/sys/class/net/{d}/ifindex")).ok()?;
                Some((d, index.trim().parse().ok()?))
            })
            .collect()
    })
    .await
    .unwrap_or_default()
}

/// The port of the running container `id` on the pod bridge. Of a container `started` just
/// now the kernel names the process; otherwise Docker does.
async fn lookup(
    cfg: &crate::NodeConfig,
    id: &ContainerId,
    ip: Ipv4Addr,
    started: bool,
) -> Result<Port> {
    if started {
        let (bridge, id) = (cfg.bridge_device.clone(), id.0.clone());
        let found = netlink::blocking(move || {
            let pid = first_process(&id).ok_or_else(|| Error::unavailable("no cgroup"))?;
            port_of(&bridge, pid, ip)
        });
        if let Ok(port) = found.await {
            return Ok(port);
        }
    }
    let docker = crate::docker::Docker::new(cfg.docker_socket.clone());
    let pid = docker.pid(&id.0).await?;
    let bridge = cfg.bridge_device.clone();
    netlink::blocking(move || port_of(&bridge, pid, ip))
        .await
        .map_err(|e| Error::unavailable(format!("container {}: {}", id.0, e.message)))
}

/// The first process of a container, from the cgroup Docker made for it (cgroup v2; with the
/// systemd or the cgroupfs driver).
fn first_process(id: &str) -> Option<u32> {
    [
        format!("/sys/fs/cgroup/system.slice/docker-{id}.scope/cgroup.procs"),
        format!("/sys/fs/cgroup/docker/{id}/cgroup.procs"),
    ]
    .iter()
    .find_map(|path| {
        let processes = std::fs::read_to_string(path).ok()?;
        processes.lines().next()?.parse().ok()
    })
}

/// The port of `bridge` that leads to the network namespace of process `pid`. Each end must
/// name the other, so nothing a pod sets up in its namespace points at another pod's port.
fn port_of(bridge: &str, pid: u32, ip: Ipv4Addr) -> Result<Port> {
    let mut socket = Socket::route()?;
    let namespace = socket.namespace(&std::fs::File::open(format!("/proc/{pid}/ns/net"))?)?;
    let mut ends = socket.links_of(namespace)?;
    ends.retain(|link| link.peer_namespace.is_some());
    let [end] = ends.as_slice() else {
        return Err(Error::unavailable("no single veth"));
    };
    let (Some(peer), Some(mac)) = (end.peer, end.mac) else {
        return Err(Error::unavailable("its veth has no other end or no MAC"));
    };
    let bridge_index = socket.link(bridge)?.map(|link| link.index);
    let port = socket
        .link_at(peer)?
        .filter(|port| {
            port.master.is_some()
                && port.master == bridge_index
                && port.peer == Some(end.index)
                && port.peer_namespace == Some(namespace)
                && valid_device(&port.name)
        })
        .ok_or_else(|| Error::unavailable(format!("interface {peer} is not a port of {bridge}")))?;
    let [a, b, c, d, e, f] = mac;
    Ok(Port {
        device: port.name,
        ifindex: peer,
        ip,
        mac: format!("{a:02x}:{b:02x}:{c:02x}:{d:02x}:{e:02x}:{f:02x}"),
    })
}

/// Whether the kernel takes a `netdev` chain with an ingress hook (checked, not committed).
pub(crate) async fn supported() -> bool {
    match nft::check(PROBE).await {
        Ok(()) => true,
        Err(e) => {
            tracing::warn!(
                "pods are not bound to their addresses: the kernel's nftables has no netdev \
                 ingress hook ({}); it needs CONFIG_NF_TABLES_NETDEV and CONFIG_NETFILTER_INGRESS",
                super::first_line(&e.message)
            );
            false
        }
    }
}

/// Guards `pods` (running containers on the pod bridge and their addresses). `started`: they
/// were just started, so each is looked up and written without reading the table. Otherwise
/// the pass reads the table, keeps every guard whose marker and device still match, writes
/// the missing ones (from memory where the device is the same, else looked up again, at most
/// once per [`RETRY`] after a failure) and removes the chains whose device is gone. Nothing
/// is written when nothing changes; what changes is one transaction.
pub(super) async fn guard(
    cfg: &crate::NodeConfig,
    memory: &std::sync::Mutex<Memory>,
    pods: &[(ContainerId, Ipv4Addr)],
    started: bool,
) -> Result<()> {
    let remembered = |id: &ContainerId| {
        let m = memory.lock().ok()?;
        let retry = m.failed.get(&id.0).is_some_and(|at| at.elapsed() < RETRY);
        Some((m.ports.get(&id.0).cloned(), retry))
    };
    let mut chains = BTreeMap::new();
    if !started {
        // A missing table lists as an error: everything is written again.
        let listing = nft::nft(&format!("list table netdev {TABLE}"))
            .await
            .unwrap_or_default();
        chains = installed(&listing);
    }
    // A pod on our own network was bound before its program ran.
    let own: Vec<String> = pods.iter().map(|(_, ip)| device(*ip)).collect();
    let own = if started {
        indexes(own).await
    } else {
        HashMap::new()
    };
    let mut devices: Vec<String> = chains.keys().cloned().collect();
    devices.extend(
        pods.iter()
            .filter_map(|(id, _)| Some(remembered(id)?.0?.device)),
    );
    let alive = indexes(devices).await;
    let live = |p: &Port| alive.get(&p.device) == Some(&p.ifindex);
    let mut writes: Vec<(String, Port)> = Vec::new();
    let mut first_error = None;
    for (id, ip) in pods {
        if own.contains_key(&device(*ip)) {
            continue;
        }
        let matches = |p: &Port| p.ip == *ip && live(p);
        if chains
            .values()
            .flatten()
            .any(|(c, p)| *c == id.0 && matches(p))
        {
            continue;
        }
        let (port, waiting) = remembered(id).unwrap_or_default();
        let port = match port.filter(|p| !started && matches(p)) {
            Some(port) => port,
            None if waiting && !started => continue,
            None => match lookup(cfg, id, *ip, started).await {
                Ok(port) => port,
                Err(e) => {
                    if let Ok(mut m) = memory.lock() {
                        m.failed.insert(id.0.clone(), std::time::Instant::now());
                    }
                    first_error.get_or_insert(e);
                    continue;
                }
            },
        };
        writes.push((id.0.clone(), port));
    }
    let mut text = String::new();
    for (name, marker) in &chains {
        let stale = match alive.get(name) {
            None => true,
            Some(index) => marker.as_ref().is_some_and(|(_, p)| p.ifindex != *index),
        };
        if stale && !writes.iter().any(|(_, p)| p.device == *name) {
            let _ = writeln!(text, "delete chain netdev {TABLE} {name}");
        }
    }
    let chunks: Vec<String> = writes.iter().map(|(c, p)| render(c, p)).collect();
    if !text.is_empty() || !chunks.is_empty() {
        let table = format!("add table netdev {TABLE}\n");
        let all = format!("{table}{text}{}", chunks.concat());
        if let Err(e) = nft::nft(&all).await {
            // One device that went away fails the whole transaction: each change on its own.
            first_error.get_or_insert(e);
            for chunk in std::iter::once(&text).chain(&chunks) {
                if !chunk.is_empty() {
                    let one = format!("{table}{chunk}");
                    let _ = nft::nft(&one).await;
                }
            }
        }
    }
    if let Ok(mut m) = memory.lock() {
        let current = |c: &String| pods.iter().any(|(id, _)| id.0 == *c);
        if !started {
            m.ports.retain(|c, _| current(c));
            m.failed.retain(|c, _| current(c));
        }
        // What the kernel holds is remembered, so a flushed table is written again from here.
        for (c, p) in chains.into_values().flatten() {
            if live(&p) && current(&c) {
                m.ports.insert(c, p);
            }
        }
        for (c, p) in writes {
            tracing::debug!(container = %c, device = %p.device, ip = %p.ip, "pod interface guarded");
            m.failed.remove(&c);
            m.ports.insert(c, p);
        }
    }
    first_error.map_or(Ok(()), Err)
}

/// Our own pods' cables that are in no bridge. A bridge that Docker made itself, for a daemon up
/// to 1.2.4, goes with its network in a `docker network prune`: for Docker nothing is on it.
pub(super) async fn unplugged() -> Vec<String> {
    tokio::task::spawn_blocking(|| {
        let devices = std::fs::read_dir("/sys/class/net").into_iter().flatten();
        devices
            .filter_map(|d| d.ok()?.file_name().into_string().ok())
            .filter(|d| d.starts_with(OWN_DEVICE) && valid_device(d))
            .filter(|d| !std::path::Path::new(&format!("/sys/class/net/{d}/master")).exists())
            .collect()
    })
    .await
    .unwrap_or_default()
}

/// Logs a failed guard pass once until a pass succeeds.
pub(super) fn report(memory: &std::sync::Mutex<Memory>, result: Result<()>) {
    let Ok(mut m) = memory.lock() else {
        return;
    };
    match result {
        Ok(()) => m.warned = false,
        Err(e) if m.warned => tracing::debug!(error = %e, "pod interface guard"),
        Err(e) => {
            m.warned = true;
            tracing::warn!(error = %e, "pod interface guard incomplete; retried every pass");
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn port() -> Port {
        Port {
            device: "veth1a2b3c4".into(),
            ifindex: 45,
            ip: Ipv4Addr::new(100, 64, 0, 3),
            mac: "02:42:64:40:00:03".into(),
        }
    }

    /// The rendered chain admits only the pod's address and MAC, and its listing (as `nft`
    /// prints it) gives the same port back; a flushed chain has no marker.
    /// A chain whose marker lacks this version's fingerprint (an older guard) has none either.
    #[test]
    fn chain_round_trips_through_the_listing() {
        let text = render("c0ffee", &port());
        assert!(text.contains(
            "ether saddr 02:42:64:40:00:03 ether daddr & 01:00:00:00:00:00 == 00:00:00:00:00:00 \
             ether type ip ip saddr 100.64.0.3 ip daddr != { 224.0.0.0/4, 255.255.255.255 } accept"
        ));
        assert!(text.contains("arp saddr ip { 0.0.0.0, 100.64.0.3 } accept"));
        assert!(text.contains("policy accept;"));
        let fingerprint = super::super::policy::fingerprint_of(&rules(&port()));
        let marker = format!("nca {fingerprint} 100.64.0.3 02:42:64:40:00:03 45 c0ffee");
        assert!(
            text.trim_end()
                .ends_with(&format!("drop comment \"{marker}\""))
        );
        let listing = format!(
            "table netdev nca_ports {{\n\
            \tchain veth1a2b3c4 {{\n\
            \t\ttype filter hook ingress device \"veth1a2b3c4\" priority filter; policy accept;\n\
            \t\tether saddr 02:42:64:40:00:03 ip saddr 100.64.0.3 accept\n\
            \t\tdrop comment \"{marker}\"\n\
            \t}}\n\
            \tchain vethflushed {{\n\
            \t\ttype filter hook ingress device \"vethflushed\" priority filter; policy accept;\n\
            \t}}\n\
            \tchain vethold {{\n\
            \t\ttype filter hook ingress device \"vethold\" priority filter; policy accept;\n\
            \t\tdrop comment \"nca 100.64.0.3 02:42:64:40:00:03 45 c0ffee\"\n\
            \t}}\n}}\n"
        );
        let chains = installed(&listing);
        assert_eq!(chains.len(), 3);
        assert_eq!(chains["veth1a2b3c4"], Some(("c0ffee".into(), port())));
        assert_eq!(chains["vethflushed"], None);
        assert_eq!(chains["vethold"], None);
    }

    #[test]
    fn chain_names_start_with_a_letter() {
        assert!(!valid_device("1veth") && valid_device("veth1a2b3c4"));
    }
}
