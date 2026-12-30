//! The host-side veth is initially down. A persistent netdev guard
//! authenticates the Ethernet frames before the bridge learns anything.
//! The private namespace holds only the TAP, a two-port bridge and the
//! other end of the cable. It has no host IP address or default route.
use super::MARK;
use crate::net::{argv, gateway, netlink, nft, overlay, run, valid_ifname};
use crate::sandbox::{Network, Spec};
use crate::types::Ipv4Net;
use crate::{Error, Result};
use std::collections::BTreeMap;
use std::io;
use std::net::Ipv4Addr;
use tokio::fs;

fn names(id: &str, incarnation: u64) -> Result<(String, String)> {
    let Some(hex) = id
        .strip_prefix("sb_")
        .filter(|h| h.len() == 12 && h.bytes().all(|b| b.is_ascii_hexdigit()))
    else {
        return Err(Error::invalid("invalid sandbox network identity"));
    };
    Ok((format!("nca-{id}-{incarnation}"), format!("ncb{hex}")))
}

async fn ip(args: &[&str]) -> Result<()> {
    run("ip", &argv(args), None).await.map(drop)
}

async fn batch(ns: &str, text: String) -> Result<()> {
    run(
        "ip",
        &argv(&["-n", ns, "-batch", "-"]),
        Some(text.as_bytes()),
    )
    .await
    .map(drop)
}

fn mac(address: [u8; 6]) -> String {
    address.map(|b| format!("{b:02x}")).join(":")
}

pub(crate) async fn prepare(
    id: &str,
    incarnation: u64,
    address: Ipv4Addr,
    block: Ipv4Net,
    bridge: &str,
) -> Result<Network> {
    let (ns, device) = names(id, incarnation)?;
    valid_ifname(bridge)?;
    let gw = gateway(block);
    if !block.contains(&address) || [gw, block.network(), block.broadcast()].contains(&address) {
        return Err(Error::invalid("invalid sandbox network assignment"));
    }
    let name = bridge.to_owned();
    let router = netlink::blocking(move || {
        netlink::Socket::route()?
            .link(&name)?
            .and_then(|l| l.mac)
            .ok_or_else(|| Error::unavailable("sandbox bridge unavailable"))
    })
    .await?;
    let [a, b, c, d] = address.octets();
    let guest = [0x02, 0x53, a, b, c, d];
    let mtu = overlay::MTU;
    if !fs::try_exists(format!("/run/netns/{ns}")).await? {
        ip(&["netns", "add", &ns]).await?;
    }
    if !fs::try_exists(format!("/sys/class/net/{device}")).await? {
        ip(&[
            "link",
            "add",
            &device,
            "mtu",
            &mtu.to_string(),
            "type",
            "veth",
            "peer",
            "name",
            "uplink",
            "netns",
            &ns,
        ])
        .await?;
        ip(&["link", "set", "dev", &device, "alias", &ns]).await?;
        batch(&ns, format!("link add br0 type bridge\nlink set br0 mtu {mtu} up\nlink set uplink mtu {mtu} master br0 up\n")).await?;
    }
    if !ours(&device, &ns).await? {
        return Err(Error::invalid("sandbox network identity mismatch"));
    }
    // Only the router can be the next IP hop. A local app replying
    // directly may ARP for this guest. Suppress other tenants' ARP,
    // multicast and unknown-unicast floods even in promiscuous mode.
    let vm = mac(guest);
    let router = mac(router);
    let table = format!("netdev nca_{device}");
    nft::nft(&format!(
        "table {table}
         delete table {table}
         table {table} {{
           chain from_vm {{
             type filter hook ingress device \"{device}\" priority filter; policy drop;
             ether saddr != {vm} drop
             ether type ip ether daddr {router} ip saddr {address} ip hdrlength 5 meta mark set {MARK} accept
             ether type arp arp saddr ether {vm} arp saddr ip {address} arp daddr ip {gw} accept
             ether type arp arp saddr ether {vm} arp saddr ip {address} arp operation reply arp daddr ip {block} accept
           }}
           chain to_vm {{
             type filter hook egress device \"{device}\" priority filter; policy drop;
             ether type ip ether daddr {vm} ip daddr {address} accept
             ether type arp arp daddr ip {address} accept
           }}
         }}
         add table inet nca_vm_guard
         add chain inet nca_vm_guard check_source {{ type filter hook prerouting priority -119; policy accept; }}
         flush chain inet nca_vm_guard check_source
         add rule inet nca_vm_guard check_source meta mark {MARK} drop
        "
    )).await?;
    ip(&["link", "set", "dev", &device, "master", bridge]).await?;
    Ok(Network {
        ip: address,
        prefix: 32,
        gateway: gw,
        dns: vec![gw],
        mtu: mtu as u16,
        mac: guest,
    })
}

/// A namespace with a bridge for the TAP and no cable to the pod bridge.
pub(crate) async fn isolated(id: &str, incarnation: u64) -> Result<()> {
    let (ns, _) = names(id, incarnation)?;
    ip(&["netns", "add", &ns]).await?;
    batch(&ns, "link add br0 type bridge\nlink set br0 up\n".into()).await
}

pub(crate) async fn enable(id: &str, incarnation: u64) -> Result<()> {
    let (ns, device) = names(id, incarnation)?;
    if !ours(&device, &ns).await? {
        return Err(Error::invalid("sandbox cable is missing"));
    }
    ip(&["link", "set", "dev", &device, "up"]).await
}

/// The actual uid exists only after systemd started the unprivileged
/// engine. The device must be persistent across a failed memory restore
/// followed by disk boot. Replace it before assigning the next uid.
pub(crate) async fn attach_tap(spec: &Spec, uid: u32) -> io::Result<()> {
    let ns = format!("nca-{}-{}", spec.id, spec.incarnation);
    let mtu = overlay::MTU;
    if ip(&["-n", &ns, "link", "show", "tap0"]).await.is_ok() {
        ip(&["-n", &ns, "tuntap", "del", "dev", "tap0", "mode", "tap"])
            .await
            .map_err(|_| io::Error::other("could not retire sandbox TAP"))?;
    }
    // One queue pair, as specified by the engine's num_queues=2.
    batch(&ns, format!("tuntap add dev tap0 mode tap vnet_hdr user {uid}\nlink set tap0 mtu {mtu} master br0 up\n"))
        .await.map_err(|_| io::Error::other("could not prepare sandbox TAP"))
}

async fn ours(device: &str, ns: &str) -> Result<bool> {
    match fs::read_to_string(format!("/sys/class/net/{device}/ifalias")).await {
        Ok(alias) => Ok(alias.trim() == ns),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(false),
        Err(e) => Err(e.into()),
    }
}

pub(crate) async fn remove(id: &str, incarnation: u64) -> Result<()> {
    let (ns, device) = names(id, incarnation)?;
    if ours(&device, &ns).await? {
        ip(&["link", "del", "dev", &device]).await?;
    }
    if fs::try_exists(format!("/run/netns/{ns}")).await? {
        ip(&["netns", "del", &ns]).await?;
    }
    if !fs::try_exists(format!("/sys/class/net/{device}")).await? {
        let table = format!("netdev nca_{device}");
        nft::nft(&format!("table {table}\ndelete table {table}\n")).await?;
    }
    Ok(())
}

pub(crate) async fn sweep(live: &BTreeMap<&str, u64>) -> Result<()> {
    let mut list = match fs::read_dir("/run/netns").await {
        Ok(list) => list,
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(()),
        Err(e) => return Err(e.into()),
    };
    while let Some(entry) = list.next_entry().await? {
        let name = entry.file_name();
        if let Some((id, generation)) = name
            .to_str()
            .and_then(|n| n.strip_prefix("nca-"))
            .and_then(|n| n.rsplit_once('-'))
            && let Ok(incarnation) = generation.parse::<u64>()
            && names(id, incarnation).is_ok()
            // The trial start of this daemon removes its own.
            && id != crate::sandbox::trial::ID
            && live.get(id) != Some(&incarnation)
        {
            remove(id, incarnation).await?;
        }
    }
    Ok(())
}
