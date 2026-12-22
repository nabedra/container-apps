//! Linux WireGuard cryptokey routing for the pod prefixes in a machine's view.

use super::{argv, run, valid_ifname};
use crate::types::{Ipv4Net, MachineId, OverlayIdentity, PeerRoute};
use crate::{Error, NodeConfig, Result};
use serde_json::Value;
use std::collections::{BTreeMap, BTreeSet};
use std::net::{Ipv4Addr, SocketAddr};
use std::path::PathBuf;
use std::time::{Duration, Instant};

/// MTU of the WireGuard device and of the pod network (`Docker::ensure_network`), so a pod
/// packet that fits the pod interface also fits the overlay to another machine. WireGuard adds
/// 60 bytes over an IPv4 underlay and 80 over IPv6: 1,420 fits a 1,500-byte uplink either way.
pub(crate) const MTU: u32 = 1420;

fn key_path(cfg: &NodeConfig) -> PathBuf {
    cfg.data_dir.join("overlay.key")
}

pub(super) fn check_config(cfg: &NodeConfig) -> Result<()> {
    valid_ifname(&cfg.wireguard_device)?;
    valid_ifname(&cfg.vxlan_device)?;
    if cfg.wireguard_device == cfg.bridge_device {
        return Err(Error::invalid(
            "the bridge and WireGuard device must be distinct",
        ));
    }
    if cfg.wireguard_port == 0 || cfg.wireguard_port == cfg.listen.port() {
        return Err(Error::invalid(
            "the WireGuard UDP port must be nonzero and distinct from SWIM",
        ));
    }
    Ok(())
}

#[cfg(unix)]
fn read_key(path: &std::path::Path) -> Result<Option<String>> {
    use std::io::Read;
    use std::os::unix::fs::{MetadataExt, OpenOptionsExt};

    let file = match std::fs::OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)
    {
        Ok(file) => file,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(None),
        Err(e) => return Err(e.into()),
    };
    let metadata = file.metadata()?;
    if !metadata.is_file() || metadata.mode() & 0o077 != 0 {
        return Err(Error::invalid(
            "the WireGuard key must be a private regular file",
        ));
    }
    let mut key = String::new();
    file.take(46).read_to_string(&mut key)?;
    if key.len() > 45 || crate::auth::key32_from_b64(key.trim()).is_err() {
        return Err(Error::invalid("the WireGuard key file is invalid"));
    }
    Ok(Some(key))
}

#[cfg(unix)]
fn store_new_key(path: &std::path::Path, key: &str) -> Result<()> {
    use std::io::Write;
    use std::os::unix::fs::OpenOptionsExt;

    let tmp = path.with_extension(format!("key.{}", uuid::Uuid::new_v4()));
    let mut file = std::fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(&tmp)?;
    let result = (|| -> Result<()> {
        file.write_all(key.as_bytes())?;
        file.sync_all()?;
        match std::fs::hard_link(&tmp, path) {
            Ok(()) => {}
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => {}
            Err(e) => return Err(e.into()),
        }
        if let Some(dir) = path.parent() {
            std::fs::File::open(dir)?.sync_all()?;
        }
        Ok(())
    })();
    std::fs::remove_file(tmp)?;
    result
}

/// Runs `wg` with `private` on its stdin. `wg` never gets the path of a key file: a security
/// profile may let it open keys only under `/etc/wireguard` (Ubuntu 26.04's AppArmor profile).
/// An error says what failed and why in `wg`'s own words, unless those repeat the key.
async fn wg_with_key(args: &[String], private: &str, failed: &str) -> Result<String> {
    let key = private.trim();
    run("wg", args, Some(format!("{key}\n").as_bytes()))
        .await
        .map_err(|e| {
            // The start is enough: `run` may have cut a long message inside the key.
            let shows_key = key.get(..8).is_some_and(|start| e.message.contains(start));
            let reason = if shows_key {
                "wg refused the key; its message is left out because it repeats the key"
            } else {
                e.message.as_str()
            };
            Error::unavailable(format!("{failed}: {reason}"))
        })
}

/// Sets the private key and the listen port of the WireGuard device `dev`.
async fn set_identity(dev: &str, private: &str, port: u16) -> Result<()> {
    let args = argv(&[
        "set",
        dev,
        "listen-port",
        &port.to_string(),
        "private-key",
        "/dev/stdin",
    ]);
    let failed = format!("cannot set the WireGuard key and port of {dev}");
    wg_with_key(&args, private, &failed).await.map(drop)
}

/// Sets a throwaway key on `dev` the way [`ensure_device`] sets this machine's (port 0: the
/// kernel picks one).
pub(super) async fn probe_identity(dev: &str) -> Result<()> {
    let key = run("wg", &argv(&["genkey"]), None).await?;
    set_identity(dev, &key, 0).await
}

#[cfg(unix)]
pub(super) async fn local_identity(cfg: &NodeConfig) -> Result<OverlayIdentity> {
    check_config(cfg)?;
    let path = key_path(cfg);
    let private = match read_key(&path)? {
        Some(key) => key,
        None => {
            let key = run("wg", &argv(&["genkey"]), None).await?;
            store_new_key(&path, &key)?;
            read_key(&path)?.ok_or_else(|| Error::unavailable("the WireGuard key disappeared"))?
        }
    };
    let failed = "cannot compute the public key of the local WireGuard key";
    let public = wg_with_key(&argv(&["pubkey"]), &private, failed).await?;
    let identity = OverlayIdentity {
        public_key: public.trim().into(),
        port: cfg.wireguard_port,
    };
    identity.validate()?;
    Ok(identity)
}

#[cfg(not(unix))]
pub(super) async fn local_identity(_: &NodeConfig) -> Result<OverlayIdentity> {
    Err(Error::unavailable(
        "WireGuard host networking requires Linux",
    ))
}

async fn ip_json(args: &[&str]) -> Result<Vec<Value>> {
    let text = run("ip", &argv(args), None).await?;
    Ok(serde_json::from_str(&text)?)
}

/// Delete the managed legacy transport before touching the bridge or setting up WireGuard.
pub(super) async fn remove_legacy_device(cfg: &NodeConfig) -> Result<()> {
    valid_ifname(&cfg.vxlan_device)?;
    for link in ip_json(&["-j", "link", "show", "type", "vxlan"]).await? {
        if link["ifname"].as_str() == Some(cfg.vxlan_device.as_str()) {
            run(
                "ip",
                &argv(&["link", "del", "dev", &cfg.vxlan_device]),
                None,
            )
            .await?;
        }
    }
    Ok(())
}

/// Creates the device where it is missing and sets the key, listen port, MTU and link state
/// only where they differ from what the device holds (a key or port written again would reset
/// every session).
pub(super) async fn ensure_device(cfg: &NodeConfig, identity: &OverlayIdentity) -> Result<()> {
    let dev = cfg.wireguard_device.as_str();
    let links = ip_json(&["-j", "link", "show", "type", "wireguard"]).await?;
    let link = links.iter().find(|l| l["ifname"].as_str() == Some(dev));
    if link.is_none() {
        run(
            "ip",
            &argv(&["link", "add", "dev", dev, "type", "wireguard"]),
            None,
        )
        .await?;
    }
    let public = argv(&["show", dev, "public-key"]);
    let port = argv(&["show", dev, "listen-port"]);
    let (public, port) = tokio::try_join!(run("wg", &public, None), run("wg", &port, None))?;
    if public.trim() != identity.public_key || port.trim().parse::<u16>() != Ok(identity.port) {
        let private = read_key(&key_path(cfg))?
            .ok_or_else(|| Error::unavailable("the WireGuard key disappeared"))?;
        set_identity(dev, &private, identity.port).await?;
    }
    let up = link.is_some_and(|l| {
        l["flags"]
            .as_array()
            .is_some_and(|flags| flags.iter().any(|flag| flag == "UP"))
    });
    if !up || link.and_then(|l| l["mtu"].as_u64()) != Some(u64::from(MTU)) {
        run(
            "ip",
            &argv(&["link", "set", "dev", dev, "mtu", &MTU.to_string(), "up"]),
            None,
        )
        .await?;
    }
    Ok(())
}

fn wg_rows(text: &str) -> BTreeMap<&str, &str> {
    text.lines()
        .filter_map(|line| line.split_once('\t'))
        .collect()
}

/// WireGuard's `REJECT_AFTER_TIME`: a session's keys are refused this long after the handshake
/// that made them. With [`KEEPALIVE`] a working session is rekeyed well before (the initiator
/// rekeys at 120 s when it sends, at 165 s when it receives), so a peer whose latest handshake
/// stays older than this has no usable session.
const REJECT_AFTER: Duration = Duration::from_secs(180);
/// `persistent-keepalive` of every peer, in seconds: each side sends at least every 25 s, so
/// every session is rekeyed in time even without pod traffic, a peer behind NAT stays
/// reachable, and a session that cannot be rekeyed is seen by [`check_sessions`].
const KEEPALIVE: &str = "25";

/// What this daemon run wrote to or learned from the device, per peer public key.
#[derive(Default)]
pub(crate) struct Memory {
    peers: BTreeMap<String, PeerMemory>,
}

struct PeerMemory {
    /// The endpoint the cluster's view gave when this run last wrote the peer's endpoint, or
    /// accepted the one the kernel had learned by roaming instead.
    view_endpoint: SocketAddr,
    /// The latest handshake time the device showed for the peer, and since when (monotonic)
    /// this run has seen that same value; for a peer just added, when it was added.
    handshake: u64,
    unchanged_since: Instant,
    /// Reported stale and not seen with a new handshake since.
    stale: bool,
}

/// One desired peer: its pod block, the endpoint the view gives, and its machine.
type Desired = BTreeMap<String, (Ipv4Net, SocketAddr, MachineId)>;

fn desired_peers(own: Ipv4Net, identity: &OverlayIdentity, peers: &[PeerRoute]) -> Result<Desired> {
    let mut desired = BTreeMap::new();
    for peer in peers {
        let Some(remote) = &peer.overlay else {
            continue;
        };
        let block = peer.block.trunc();
        if block.contains(&own.network())
            || own.contains(&block.network())
            || peer.underlay.is_unspecified()
        {
            continue;
        }
        remote.validate()?;
        if remote.public_key == identity.public_key
            || desired
                .insert(
                    remote.public_key.clone(),
                    (
                        block,
                        SocketAddr::new(peer.underlay, remote.port),
                        peer.machine,
                    ),
                )
                .is_some()
        {
            return Err(Error::conflict(
                "WireGuard identity was assigned to multiple machines",
            ));
        }
    }
    Ok(desired)
}

/// The device's peers as `wg show` lists them (public keys only, never the private key).
struct DeviceState {
    allowed: BTreeMap<String, String>,
    endpoints: BTreeMap<String, String>,
    handshakes: BTreeMap<String, u64>,
    keepalive: BTreeMap<String, String>,
}

async fn device_state(dev: &str) -> Result<DeviceState> {
    let allowed = argv(&["show", dev, "allowed-ips"]);
    let endpoints = argv(&["show", dev, "endpoints"]);
    let handshakes = argv(&["show", dev, "latest-handshakes"]);
    let keepalive = argv(&["show", dev, "persistent-keepalive"]);
    let (allowed, endpoints, handshakes, keepalive) = tokio::try_join!(
        run("wg", &allowed, None),
        run("wg", &endpoints, None),
        run("wg", &handshakes, None),
        run("wg", &keepalive, None),
    )?;
    let owned = |text: &str| -> BTreeMap<String, String> {
        wg_rows(text)
            .into_iter()
            .map(|(k, v)| (k.to_string(), v.trim().to_string()))
            .collect()
    };
    Ok(DeviceState {
        allowed: owned(&allowed),
        endpoints: owned(&endpoints),
        handshakes: wg_rows(&handshakes)
            .into_iter()
            .map(|(k, v)| (k.to_string(), v.trim().parse().unwrap_or(0)))
            .collect(),
        keepalive: owned(&keepalive),
    })
}

fn unix_now() -> u64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

/// Whether the peer's endpoint is written: the device's endpoint is kept when it is the
/// view's, when this run already wrote the view's same address and the kernel has since learned
/// another one by roaming, and on this run's first look at the peer when a recent handshake
/// shows the endpoint the kernel holds works. It is written when the view's address changed,
/// and when nothing shows the kernel's endpoint works.
fn write_endpoint(
    kernel: Option<&str>,
    view: SocketAddr,
    remembered: Option<SocketAddr>,
    handshake: u64,
) -> bool {
    let Some(kernel) = kernel else {
        return true;
    };
    if kernel == view.to_string() {
        return false;
    }
    match remembered {
        Some(previous) => previous != view,
        None => handshake == 0 || unix_now().saturating_sub(handshake) >= REJECT_AFTER.as_secs(),
    }
}

/// The arguments that add `key` with everything it needs.
fn add_peer(key: &str, endpoint: SocketAddr, block: Ipv4Net) -> Vec<String> {
    argv(&[
        "peer",
        key,
        "endpoint",
        &endpoint.to_string(),
        "allowed-ips",
        &block.to_string(),
        "persistent-keepalive",
        KEEPALIVE,
    ])
}

/// Makes the device's peers those of `desired`, by difference: a peer is removed, added or
/// updated only where the device differs, and a working endpoint the kernel learned by roaming
/// is kept (see [`write_endpoint`]). A peer that is already right is not written at all, so a
/// daemon restart leaves every session as it is (DECISIONS 50).
async fn reconcile_peers(
    dev: &str,
    desired: &Desired,
    memory: &std::sync::Mutex<Memory>,
) -> Result<()> {
    let device = device_state(dev).await?;
    let now = Instant::now();
    let mut changes = Vec::new();
    {
        let mut memory = memory
            .lock()
            .map_err(|_| Error::internal("overlay memory lock poisoned"))?;
        for key in device
            .allowed
            .keys()
            .filter(|key| !desired.contains_key(*key))
        {
            changes.push(argv(&["peer", key, "remove"]));
            memory.peers.remove(key);
        }
        memory.peers.retain(|key, _| desired.contains_key(key));
        for (key, (block, endpoint, _)) in desired {
            let handshake = device.handshakes.get(key).copied().unwrap_or(0);
            let Some(allowed) = device.allowed.get(key) else {
                changes.push(add_peer(key, *endpoint, *block));
                memory.peers.insert(
                    key.clone(),
                    PeerMemory {
                        view_endpoint: *endpoint,
                        handshake: 0,
                        unchanged_since: now,
                        stale: false,
                    },
                );
                continue;
            };
            let mut args = argv(&["peer", key]);
            let cidr = block.to_string();
            if allowed != &cidr {
                args.extend(argv(&["allowed-ips", &cidr]));
            }
            let kernel = device
                .endpoints
                .get(key)
                .map(String::as_str)
                .filter(|e| *e != "(none)");
            let remembered = memory.peers.get(key).map(|p| p.view_endpoint);
            if write_endpoint(kernel, *endpoint, remembered, handshake) {
                args.extend(argv(&["endpoint", &endpoint.to_string()]));
            }
            if device.keepalive.get(key).map(String::as_str) != Some(KEEPALIVE) {
                args.extend(argv(&["persistent-keepalive", KEEPALIVE]));
            }
            if args.len() > 2 {
                changes.push(args);
            }
            let entry = memory.peers.entry(key.clone()).or_insert(PeerMemory {
                view_endpoint: *endpoint,
                handshake,
                unchanged_since: now,
                stale: false,
            });
            entry.view_endpoint = *endpoint;
        }
    }
    // Bound the command size. Process obsolete keys before assigning their prefixes again.
    for batch in changes.chunks(128) {
        let mut args = argv(&["set", dev]);
        args.extend(batch.iter().flatten().cloned());
        run("wg", &args, None).await?;
    }
    Ok(())
}

/// Notices a peer of the view whose session cannot be used: its latest handshake has not
/// changed for [`REJECT_AFTER`] of this run's own time (a jump of the wall clock cannot
/// fake it) and is older than that by the wall clock too. Every key of such a session has
/// expired, so nothing passes on it: it is logged (a warning when the machine is reachable)
/// and repaired, by pointing the peer at the view's endpoint when the kernel holds another,
/// else by removing and adding the peer again, which clears its handshake state and starts a
/// new handshake at once (its keepalive).
pub(super) async fn check_sessions(
    cfg: &NodeConfig,
    own: Ipv4Net,
    identity: &OverlayIdentity,
    peers: &[PeerRoute],
    unreachable: &BTreeSet<MachineId>,
    memory: &std::sync::Mutex<Memory>,
) -> Result<()> {
    let dev = cfg.wireguard_device.as_str();
    valid_ifname(dev)?;
    let desired = desired_peers(own, identity, peers)?;
    let device = device_state(dev).await?;
    let now = Instant::now();
    let wall = unix_now();
    let mut repairs: Vec<(String, Vec<Vec<String>>)> = Vec::new();
    {
        let mut memory = memory
            .lock()
            .map_err(|_| Error::internal("overlay memory lock poisoned"))?;
        for (key, (block, endpoint, machine)) in &desired {
            if !device.allowed.contains_key(key) {
                continue; // not installed yet: the next reconciliation adds it
            }
            let handshake = device.handshakes.get(key).copied().unwrap_or(0);
            let peer = memory.peers.entry(key.clone()).or_insert(PeerMemory {
                view_endpoint: *endpoint,
                handshake,
                unchanged_since: now,
                stale: false,
            });
            if peer.handshake != handshake {
                peer.handshake = handshake;
                peer.unchanged_since = now;
            }
            let age = (handshake != 0).then(|| wall.saturating_sub(handshake));
            let usable = age.is_some_and(|age| age < REJECT_AFTER.as_secs())
                || now.duration_since(peer.unchanged_since) < REJECT_AFTER;
            if usable {
                if peer.stale && age.is_some_and(|age| age < REJECT_AFTER.as_secs()) {
                    peer.stale = false;
                    tracing::info!(machine = %machine, "the WireGuard session with this machine works again");
                }
                continue;
            }
            let kernel = device
                .endpoints
                .get(key)
                .map(String::as_str)
                .filter(|e| *e != "(none)");
            let action = if kernel != Some(endpoint.to_string().as_str()) {
                "pointing it at the view's endpoint"
            } else {
                "adding the peer again"
            };
            let age_text = age.map_or_else(|| "never".to_string(), |a| format!("{a}s ago"));
            if unreachable.contains(machine) {
                tracing::debug!(machine = %machine, endpoint = ?kernel, latest_handshake = %age_text, "no usable WireGuard session with an unreachable machine; {action}");
            } else {
                tracing::warn!(machine = %machine, endpoint = ?kernel, view_endpoint = %endpoint, latest_handshake = %age_text, "no usable WireGuard session with a reachable machine of the view; {action}");
            }
            peer.stale = true;
            peer.unchanged_since = now;
            peer.view_endpoint = *endpoint;
            let steps = if kernel != Some(endpoint.to_string().as_str()) {
                vec![argv(&["peer", key, "endpoint", &endpoint.to_string()])]
            } else {
                vec![
                    argv(&["peer", key, "remove"]),
                    add_peer(key, *endpoint, *block),
                ]
            };
            repairs.push((key.clone(), steps));
        }
    }
    for (_, steps) in repairs {
        // One `wg set` per step: the removal is complete before the peer is added again.
        for step in steps {
            let mut args = argv(&["set", dev]);
            args.extend(step);
            run("wg", &args, None).await?;
        }
    }
    Ok(())
}

async fn reconcile_routes(dev: &str, gateway: Ipv4Addr, desired: BTreeSet<Ipv4Net>) -> Result<()> {
    let routes = ip_json(&["-j", "-4", "route", "show", "dev", dev]).await?;
    let mut installed = BTreeMap::new();
    let src = gateway.to_string();
    for route in &routes {
        let Some(dst) = route["dst"]
            .as_str()
            .and_then(|dst| dst.parse::<Ipv4Net>().ok())
        else {
            continue;
        };
        if !desired.contains(&dst) {
            run(
                "ip",
                &argv(&["route", "del", &dst.to_string(), "dev", dev]),
                None,
            )
            .await?;
        } else {
            let direct =
                route.get("gateway").is_none() && route["prefsrc"].as_str() == Some(src.as_str());
            installed.insert(dst, direct);
        }
    }
    for dst in desired
        .iter()
        .filter(|dst| installed.get(dst) != Some(&true))
    {
        // The bridge gateway belongs to this machine's assigned block. It is also the
        // inner source for host-originated requests (Caddy) and routes replies to this peer.
        run(
            "ip",
            &argv(&[
                "route",
                "replace",
                &dst.to_string(),
                "dev",
                dev,
                "src",
                &src,
            ]),
            None,
        )
        .await?;
    }
    Ok(())
}

/// Makes the device's peers and the routes to their blocks those of `peers`, by difference.
/// The device itself must exist ([`ensure_device`]).
pub(super) async fn reconcile(
    cfg: &NodeConfig,
    own: Ipv4Net,
    identity: &OverlayIdentity,
    peers: &[PeerRoute],
    memory: &std::sync::Mutex<Memory>,
) -> Result<()> {
    let dev = cfg.wireguard_device.as_str();
    let desired = desired_peers(own, identity, peers)?;
    reconcile_peers(dev, &desired, memory).await?;
    let blocks = desired.values().map(|(block, _, _)| *block).collect();
    reconcile_routes(dev, super::gateway(own), blocks).await
}
