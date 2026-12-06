//! Owner: E. Plan: Networking ("The overlay is routed").
//!
//! VXLAN device and per-peer route, neighbour and forwarding entries, through `ip` and
//! `bridge` commands (argument vectors, never a shell). Diffing against what is installed
//! keeps `ensure` idempotent.
//!
//! Addressing, chosen so no extra state has to be exchanged between machines:
//! - Each machine's VTEP address is the network address of its block (`100.64.5.0` for
//!   `100.64.5.0/24`), held as a `/32` on its VXLAN device. Pods never get it.
//! - Each machine's VXLAN MAC is derived from its block: `02:<a>:<b>:<c>:<d>:<prefix>`
//!   (locally administered, unicast; blocks are disjoint, so MACs are unique).
//! - Per peer: `route <block> via <vtep> dev nca-vx onlink`, a permanent neighbour
//!   `<vtep> -> <mac>`, and an FDB entry `<mac> -> dst <underlay>`.

use super::{argv, run};
use crate::types::*;
use crate::{Error, Result};
use serde_json::Value;
use std::collections::BTreeMap;
use std::net::{IpAddr, Ipv4Addr};

/// The VTEP address of a block (its network address).
pub fn vtep(block: Ipv4Net) -> Ipv4Addr {
    block.trunc().network()
}

/// The VXLAN MAC of the machine owning `block`.
pub fn mac(block: Ipv4Net) -> String {
    let o = block.trunc().network().octets();
    format!(
        "02:{:02x}:{:02x}:{:02x}:{:02x}:{:02x}",
        o[0],
        o[1],
        o[2],
        o[3],
        block.prefix_len()
    )
}

/// Inverse of [`mac`]; `None` for any MAC not in our scheme.
pub fn block_of_mac(s: &str) -> Option<Ipv4Net> {
    let mut b = [0u8; 6];
    let mut parts = s.trim().split(':');
    for slot in b.iter_mut() {
        *slot = u8::from_str_radix(parts.next()?, 16).ok()?;
    }
    if parts.next().is_some() || b[0] != 0x02 || b[5] > 32 {
        return None;
    }
    let net = Ipv4Net::new(Ipv4Addr::new(b[1], b[2], b[3], b[4]), b[5]).ok()?;
    (net.trunc() == net).then_some(net)
}

fn add_cmds(p: &PeerRoute, dev: &str) -> Vec<(String, Vec<String>)> {
    let b = p.block.trunc();
    let (v, m) = (vtep(b).to_string(), mac(b));
    vec![
        (
            "bridge".into(),
            argv(&[
                "fdb",
                "replace",
                &m,
                "dev",
                dev,
                "dst",
                &p.underlay.to_string(),
                "self",
                "permanent",
            ]),
        ),
        (
            "ip".into(),
            argv(&[
                "neigh",
                "replace",
                &v,
                "lladdr",
                &m,
                "dev",
                dev,
                "nud",
                "permanent",
            ]),
        ),
        (
            "ip".into(),
            argv(&[
                "route",
                "replace",
                &b.to_string(),
                "via",
                &v,
                "dev",
                dev,
                "onlink",
            ]),
        ),
    ]
}

fn del_cmds(block: Ipv4Net, dev: &str) -> Vec<(String, Vec<String>)> {
    let b = block.trunc();
    vec![
        (
            "ip".into(),
            argv(&["route", "del", &b.to_string(), "dev", dev]),
        ),
        (
            "ip".into(),
            argv(&["neigh", "del", &vtep(b).to_string(), "dev", dev]),
        ),
        (
            "bridge".into(),
            argv(&["fdb", "del", &mac(b), "dev", dev, "self"]),
        ),
    ]
}

/// Commands (program, args) that take the host from `current` to `desired` peers.
///
/// Entries are keyed by block. A current entry that is incomplete (see [`installed`]) has an
/// unspecified underlay, so it never equals a desired one and is rewritten or removed.
/// Removal commands contain the word `del`; the caller tolerates their failure.
pub fn diff(
    current: &[PeerRoute],
    desired: &[PeerRoute],
    cfg: &crate::NodeConfig,
) -> Vec<(String, Vec<String>)> {
    let dev = cfg.vxlan_device.as_str();
    let cur: BTreeMap<Ipv4Net, IpAddr> = current
        .iter()
        .map(|p| (p.block.trunc(), p.underlay))
        .collect();
    let want: BTreeMap<Ipv4Net, &PeerRoute> =
        desired.iter().map(|p| (p.block.trunc(), p)).collect();
    let mut out = Vec::new();
    for (b, _) in cur.iter().filter(|(b, _)| !want.contains_key(b)) {
        out.extend(del_cmds(*b, dev));
    }
    for (b, p) in &want {
        if cur.get(b) != Some(&p.underlay) {
            out.extend(add_cmds(p, dev));
        }
    }
    out
}

fn json_array(text: &str) -> Vec<Value> {
    match serde_json::from_str::<Value>(text.trim()) {
        Ok(Value::Array(a)) => a,
        _ => Vec::new(),
    }
}

fn str_field<'a>(v: &'a Value, key: &str) -> Option<&'a str> {
    v.get(key).and_then(Value::as_str)
}

/// Reads the installed peer entries. A block is complete when its route, neighbour and FDB
/// entry all agree; an incomplete one is returned with an unspecified underlay. `machine`
/// is not recoverable from the host and is `0`.
pub async fn installed(cfg: &crate::NodeConfig) -> Result<Vec<PeerRoute>> {
    let dev = cfg.vxlan_device.as_str();
    super::valid_ifname(dev)?;
    let routes = run("ip", &argv(&["-j", "route", "show", "dev", dev]), None).await?;
    let neighs = run("ip", &argv(&["-j", "neigh", "show", "dev", dev]), None).await?;
    let fdb = run("bridge", &argv(&["-j", "fdb", "show", "dev", dev]), None).await?;

    #[derive(Default)]
    struct Seen {
        route: bool,
        neigh: bool,
        underlay: Option<IpAddr>,
    }
    let mut seen: BTreeMap<Ipv4Net, Seen> = BTreeMap::new();

    for r in json_array(&routes) {
        let Some(dst) = str_field(&r, "dst").and_then(|d| d.parse::<Ipv4Net>().ok()) else {
            continue;
        };
        let ok =
            str_field(&r, "gateway").and_then(|g| g.parse::<Ipv4Addr>().ok()) == Some(vtep(dst));
        // A route we do not recognise on our device is replaced or removed by `diff`.
        seen.entry(dst.trunc()).or_default().route = ok;
    }
    for n in json_array(&neighs) {
        let Some(b) = str_field(&n, "lladdr").and_then(block_of_mac) else {
            continue;
        };
        let ok = str_field(&n, "dst").and_then(|d| d.parse::<Ipv4Addr>().ok()) == Some(vtep(b));
        let permanent = n
            .get("state")
            .and_then(Value::as_array)
            .is_none_or(|s| s.iter().any(|x| x.as_str() == Some("PERMANENT")));
        seen.entry(b).or_default().neigh = ok && permanent;
    }
    for f in json_array(&fdb) {
        let Some(b) = str_field(&f, "mac").and_then(block_of_mac) else {
            continue;
        };
        let dst = str_field(&f, "dst").and_then(|d| d.parse::<IpAddr>().ok());
        let e = seen.entry(b).or_default();
        // More than one remote for one MAC is not ours: force a rewrite.
        e.underlay = match (e.underlay, dst) {
            (None, Some(d)) => Some(d),
            _ => Some(IpAddr::V4(Ipv4Addr::UNSPECIFIED)),
        };
    }

    Ok(seen
        .into_iter()
        .map(|(block, s)| PeerRoute {
            machine: MachineId(0),
            block,
            underlay: match (s.route, s.neigh, s.underlay) {
                (true, true, Some(u)) => u,
                _ => IpAddr::V4(Ipv4Addr::UNSPECIFIED),
            },
        })
        .collect())
}

/// Creates or repairs the VXLAN device: VNI, port, learning off, MAC and VTEP address
/// derived from `block`, local underlay address when known, up. Changes nothing when the
/// device already matches.
pub async fn ensure_device(
    cfg: &crate::NodeConfig,
    block: Ipv4Net,
    local: Option<IpAddr>,
) -> Result<()> {
    let dev = cfg.vxlan_device.as_str();
    super::valid_ifname(dev)?;
    let want_mac = mac(block);
    let want_addr = vtep(block);

    let existing = run("ip", &argv(&["-j", "-d", "link", "show", "dev", dev]), None)
        .await
        .ok()
        .and_then(|t| json_array(&t).into_iter().next());

    let matches = existing.as_ref().is_some_and(|l| {
        let info = l.get("linkinfo");
        let kind = info.and_then(|i| str_field(i, "info_kind"));
        let data = info.and_then(|i| i.get("info_data"));
        let id = data.and_then(|d| d.get("id")).and_then(Value::as_u64);
        let port = data.and_then(|d| d.get("port")).and_then(Value::as_u64);
        let learning = data
            .and_then(|d| d.get("learning"))
            .and_then(Value::as_bool)
            .unwrap_or(false);
        let addr = str_field(l, "address").map(str::to_ascii_lowercase);
        let local_ok = match local {
            None => true,
            Some(IpAddr::V4(a)) => {
                data.and_then(|d| str_field(d, "local")) == Some(a.to_string().as_str())
            }
            Some(IpAddr::V6(a)) => {
                data.and_then(|d| str_field(d, "local6"))
                    .and_then(|s| s.parse::<std::net::Ipv6Addr>().ok())
                    == Some(a)
            }
        };
        kind == Some("vxlan")
            && id == Some(u64::from(cfg.vxlan_vni))
            && port == Some(u64::from(cfg.vxlan_port))
            && !learning
            && addr.as_deref() == Some(want_mac.as_str())
            && local_ok
    });

    if !matches {
        if existing.is_some() {
            tracing::info!(
                device = dev,
                "recreating VXLAN device with the wanted settings"
            );
            run("ip", &argv(&["link", "del", "dev", dev]), None).await?;
        }
        let mut args = argv(&[
            "link",
            "add",
            dev,
            "address",
            &want_mac,
            "type",
            "vxlan",
            "id",
            &cfg.vxlan_vni.to_string(),
            "dstport",
            &cfg.vxlan_port.to_string(),
            "nolearning",
        ]);
        if let Some(l) = local {
            args.extend(argv(&["local", &l.to_string()]));
        }
        run("ip", &args, None).await?;
    }

    // Exactly one address: the VTEP /32.
    let addrs = run("ip", &argv(&["-j", "addr", "show", "dev", dev]), None).await?;
    let mut have = false;
    let mut up = false;
    for l in json_array(&addrs) {
        up |= l
            .get("flags")
            .and_then(Value::as_array)
            .is_some_and(|f| f.iter().any(|x| x.as_str() == Some("UP")));
        for a in l
            .get("addr_info")
            .and_then(Value::as_array)
            .into_iter()
            .flatten()
        {
            if str_field(a, "family") != Some("inet") {
                continue;
            }
            let Some(local) = str_field(a, "local").and_then(|s| s.parse::<Ipv4Addr>().ok()) else {
                continue;
            };
            let plen = a.get("prefixlen").and_then(Value::as_u64);
            if local == want_addr && plen == Some(32) {
                have = true;
            } else {
                let cidr = format!("{local}/{}", plen.unwrap_or(32));
                run("ip", &argv(&["addr", "del", &cidr, "dev", dev]), None).await?;
            }
        }
    }
    if !have {
        let cidr = format!("{want_addr}/32");
        run("ip", &argv(&["addr", "replace", &cidr, "dev", dev]), None).await?;
    }
    if !up {
        run("ip", &argv(&["link", "set", "dev", dev, "up"]), None).await?;
    }
    if existing.is_none() || !matches {
        tracing::info!(device = dev, vni = cfg.vxlan_vni, port = cfg.vxlan_port, %block, "VXLAN device ready");
    }
    Ok(())
}

/// Rejects a block that cannot carry a VTEP address and pods.
pub fn check_block(block: Ipv4Net) -> Result<()> {
    if block.prefix_len() > 30 {
        return Err(Error::invalid(format!("block {block} is too small")));
    }
    Ok(())
}
