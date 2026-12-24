//! Linux WireGuard cryptokey routing for the pod prefixes in a machine's view.

use super::wireguard::{self, Change, Device, Key, Peer, Secret, Settings};
use super::{netlink, valid_ifname};
use crate::types::{Ipv4Net, MachineId, OverlayIdentity, PairKey, PeerRoute};
use crate::{Error, NodeConfig, Result};
use pkcs8::der::zeroize::Zeroizing;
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
fn read_key(path: &std::path::Path) -> Result<Option<Secret>> {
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
    let mut text = Zeroizing::new(String::with_capacity(46));
    file.take(46).read_to_string(&mut text)?;
    match crate::auth::key32_from_b64(&text) {
        Ok(key) if text.len() <= 45 => Ok(Some(Secret::new(key))),
        _ => Err(Error::invalid("the WireGuard key file is invalid")),
    }
}

#[cfg(unix)]
fn store_new_key(path: &std::path::Path, key: &Secret) -> Result<()> {
    use std::io::Write;
    use std::os::unix::fs::OpenOptionsExt;

    let tmp = path.with_extension(format!("key.{}", uuid::Uuid::new_v4()));
    let mut file = std::fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(&tmp)?;
    // As `wg genkey` writes it: nca before 1.2.6 reads the same file.
    let text = Zeroizing::new(format!(
        "{}\n",
        *Zeroizing::new(crate::auth::b64(key.bytes()))
    ));
    let result = (|| -> Result<()> {
        file.write_all(text.as_bytes())?;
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

#[cfg(unix)]
pub(super) async fn local_identity(cfg: &NodeConfig) -> Result<OverlayIdentity> {
    check_config(cfg)?;
    let path = key_path(cfg);
    let private = match read_key(&path)? {
        Some(key) => key,
        None => {
            store_new_key(&path, &Secret::generate())?;
            read_key(&path)?.ok_or_else(|| Error::unavailable("the WireGuard key disappeared"))?
        }
    };
    let identity = OverlayIdentity {
        public_key: crate::auth::b64(&private.public()?),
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

/// Delete the managed legacy transport before touching the bridge or setting up WireGuard.
pub(super) async fn remove_legacy_device(cfg: &NodeConfig) -> Result<()> {
    valid_ifname(&cfg.vxlan_device)?;
    let device = cfg.vxlan_device.clone();
    netlink::blocking(move || {
        let mut socket = netlink::Socket::route()?;
        if socket.link(&device)?.is_some_and(|l| l.kind == "vxlan") {
            socket.delete_link(&device)?;
        }
        Ok(())
    })
    .await
}

/// Creates the device where it is missing and sets the key, listen port, MTU and link state
/// only where they differ from what the device holds (a key or port written again would reset
/// every session).
pub(super) async fn ensure_device(cfg: &NodeConfig, identity: &OverlayIdentity) -> Result<()> {
    let (dev, key_file) = (cfg.wireguard_device.clone(), key_path(cfg));
    let public = crate::auth::key32_from_b64(&identity.public_key)?;
    let port = identity.port;
    netlink::blocking(move || {
        let mut socket = netlink::Socket::route()?;
        let link = socket.link(&dev)?.filter(|link| link.kind == "wireguard");
        if link.is_none() {
            socket.create_wireguard(&dev)?;
        }
        let device = wireguard::read(&dev)?;
        if device.public_key != public || device.port != port {
            let private = read_key(&key_file)?
                .ok_or_else(|| Error::unavailable("the WireGuard key disappeared"))?;
            wireguard::set_identity(&dev, &private, port)?;
        }
        if !link.is_some_and(|link| link.up && link.mtu == MTU) {
            socket.bring_up(&dev, MTU)?;
        }
        Ok(())
    })
    .await
}

/// WireGuard's `REJECT_AFTER_TIME`: a session's keys are refused this long after the handshake
/// that made them. With [`KEEPALIVE`] a working session is rekeyed well before (the initiator
/// rekeys at 120 s when it sends, at 165 s when it receives), so a peer whose latest handshake
/// stays older than this has no usable session.
const REJECT_AFTER: Duration = Duration::from_secs(180);
/// `persistent-keepalive` of every peer, in seconds: each side sends at least every 25 s, so
/// every session is rekeyed in time even without pod traffic, a peer behind NAT stays
/// reachable, and a session that cannot be rekeyed is seen by [`check_sessions`].
const KEEPALIVE: u16 = 25;

/// What this daemon run wrote to or learned from the device, per peer public key.
#[derive(Default)]
pub(crate) struct Memory {
    peers: BTreeMap<Key, PeerMemory>,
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
    /// Since when (monotonic) this run has seen the peer with its preshared key.
    keyed_since: Option<Instant>,
}

struct Wanted<'a> {
    block: Ipv4Net,
    /// The one the view gives.
    endpoint: SocketAddr,
    machine: MachineId,
    pair: Option<&'a PairKey>,
}

impl Wanted<'_> {
    /// Everything a peer needs.
    fn settings(&self, preshared: Option<Secret>) -> Settings {
        Settings {
            endpoint: Some(self.endpoint),
            allowed: Some(self.block.into()),
            keepalive: Some(KEEPALIVE),
            preshared: preshared.map(Some),
        }
    }

    /// The preshared key, once both machines are known to hold it.
    fn agreed(&self) -> Option<&Secret> {
        self.pair.filter(|pair| pair.both).map(|pair| &pair.key)
    }
}

type Desired<'a> = BTreeMap<Key, Wanted<'a>>;

fn desired_peers<'a>(
    own: Ipv4Net,
    identity: &OverlayIdentity,
    peers: &'a [PeerRoute],
) -> Result<Desired<'a>> {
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
                    crate::auth::key32_from_b64(&remote.public_key)?,
                    Wanted {
                        block,
                        endpoint: SocketAddr::new(peer.underlay, remote.port),
                        machine: peer.machine,
                        pair: peer.pair.as_ref(),
                    },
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

async fn device_peers(dev: &str) -> Result<BTreeMap<Key, Peer>> {
    let dev = dev.to_string();
    let Device { peers, .. } = netlink::blocking(move || wireguard::read(&dev)).await?;
    Ok(peers.into_iter().map(|peer| (peer.key, peer)).collect())
}

async fn change_peers(dev: &str, changes: Vec<Change>) -> Result<()> {
    if changes.is_empty() {
        return Ok(());
    }
    let dev = dev.to_string();
    netlink::blocking(move || wireguard::change_peers(&dev, &changes)).await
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
    kernel: Option<SocketAddr>,
    view: SocketAddr,
    remembered: Option<SocketAddr>,
    handshake: u64,
) -> bool {
    let Some(kernel) = kernel else {
        return true;
    };
    if kernel == view {
        return false;
    }
    match remembered {
        Some(previous) => previous != view,
        None => handshake == 0 || unix_now().saturating_sub(handshake) >= REJECT_AFTER.as_secs(),
    }
}

/// WireGuard renews a session with traffic within 145 s: the machine that began it does so with
/// the first packet it sends after 120 s. One older than this can't be renewed as things are, or
/// it is idle. An idle one may last until it expires: each keepalive puts off that of the other
/// machine too, so the one that has to renew the session may never send any.
const RENEWED_BY: u64 = 150;
/// How often [`check_sessions`] runs.
const PASS: u64 = 15;

/// Whether to use a preshared key of which this machine doesn't know that the other one holds it
/// too; `None` leaves it as it is. A handshake needs the same at both ends, and the other machine
/// may have been told while this one reaches no controller. So a session `age` seconds old that
/// isn't renewed is tried with the key and without it in turn, one pass each, the first in time
/// for the last packets of the old session. The machine with the higher public key takes two
/// passes each: when both try, they soon do the same, however their passes fall.
///
/// A session that came with the key (`proven`) shows that the other machine has it. It is only
/// tried when it is well past its end: an idle one is renewed by the first keepalive after that,
/// which must not fall into a pass without the key.
fn try_key(age: u64, proven: bool, lower: bool) -> Option<bool> {
    let from = if proven {
        REJECT_AFTER.as_secs() + 2 * PASS
    } else {
        RENEWED_BY
    };
    let turn = age.checked_sub(from)? / if lower { PASS } else { 2 * PASS };
    Some(turn.is_multiple_of(2))
}

/// Makes the device's peers those of `desired`, by difference: a peer is removed, added or
/// updated only where the device differs, and a working endpoint the kernel learned by roaming
/// is kept (see [`write_endpoint`]). A peer that is already right is not written at all, so a
/// daemon restart leaves every session as it is (DECISIONS 50).
async fn reconcile_peers(
    dev: &str,
    desired: &Desired<'_>,
    memory: &std::sync::Mutex<Memory>,
) -> Result<()> {
    let device = device_peers(dev).await?;
    let now = Instant::now();
    let mut changes = Vec::new();
    {
        let mut memory = memory
            .lock()
            .map_err(|_| Error::internal("overlay memory lock poisoned"))?;
        // Obsolete keys go before their prefixes are assigned again.
        for key in device.keys().filter(|key| !desired.contains_key(*key)) {
            changes.push(Change::Remove(*key));
        }
        memory.peers.retain(|key, _| desired.contains_key(key));
        for (key, wanted) in desired {
            let Some(held) = device.get(key) else {
                let preshared = wanted.agreed().cloned();
                changes.push(Change::Add(*key, wanted.settings(preshared)));
                memory.peers.insert(
                    *key,
                    PeerMemory {
                        view_endpoint: wanted.endpoint,
                        handshake: 0,
                        unchanged_since: now,
                        stale: false,
                        keyed_since: None,
                    },
                );
                continue;
            };
            let remembered = memory.peers.get(key).map(|p| p.view_endpoint);
            let write = write_endpoint(held.endpoint, wanted.endpoint, remembered, held.handshake);
            let wrong = Settings {
                endpoint: write.then_some(wanted.endpoint),
                allowed: (held.allowed != [wanted.block.into()]).then_some(wanted.block.into()),
                keepalive: (held.keepalive != KEEPALIVE).then_some(KEEPALIVE),
                // Without an agreed key it stays as it is: see `try_key`.
                preshared: wanted
                    .agreed()
                    .filter(|key| held.preshared.as_ref() != Some(*key))
                    .map(|key| Some(key.clone())),
            };
            if !wrong.is_empty() {
                changes.push(Change::Update(*key, wrong));
            }
            let entry = memory.peers.entry(*key).or_insert(PeerMemory {
                view_endpoint: wanted.endpoint,
                handshake: held.handshake,
                unchanged_since: now,
                stale: false,
                keyed_since: None,
            });
            entry.view_endpoint = wanted.endpoint;
        }
    }
    change_peers(dev, changes).await
}

/// Notices a peer of the view whose session cannot be used: its latest handshake has not
/// changed for [`REJECT_AFTER`] of this run's own time (a jump of the wall clock cannot
/// fake it) and is older than that by the wall clock too. Every key of such a session has
/// expired, so nothing passes on it: it is logged (a warning when the machine is reachable)
/// and repaired, by pointing the peer at the view's endpoint when the kernel holds another,
/// else by removing and adding the peer again, which clears its handshake state and starts a
/// new handshake at once (its keepalive). (1.2.6) It also tries the preshared key ([`try_key`]).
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
    let device = device_peers(dev).await?;
    let now = Instant::now();
    let wall = unix_now();
    let own_key = crate::auth::key32_from_b64(&identity.public_key)?;
    let mut repairs = Vec::new();
    {
        let mut memory = memory
            .lock()
            .map_err(|_| Error::internal("overlay memory lock poisoned"))?;
        for (key, wanted) in &desired {
            let (endpoint, machine) = (wanted.endpoint, wanted.machine);
            let Some(held) = device.get(key) else {
                continue; // not installed yet: the next reconciliation adds it
            };
            let handshake = held.handshake;
            let peer = memory.peers.entry(*key).or_insert(PeerMemory {
                view_endpoint: endpoint,
                handshake,
                unchanged_since: now,
                stale: false,
                keyed_since: None,
            });
            if peer.handshake != handshake {
                peer.handshake = handshake;
                peer.unchanged_since = now;
            }
            let age = (handshake != 0).then(|| wall.saturating_sub(handshake));
            // One that never was, as if it had come one pass before it was due to be tried.
            let unrenewed = age.unwrap_or_else(|| {
                RENEWED_BY - PASS + now.duration_since(peer.unchanged_since).as_secs()
            });
            let preshared = match wanted.pair {
                Some(pair) if pair.both => Some(pair.key.clone()),
                Some(pair) => {
                    let keyed = held.preshared.as_ref() == Some(&pair.key);
                    let since = keyed.then(|| peer.keyed_since.unwrap_or(now));
                    peer.keyed_since = since;
                    // The device tells whole seconds, and a session was old when it got the key.
                    let proven = since
                        .zip(age)
                        .is_some_and(|(since, age)| age <= now.duration_since(since).as_secs() + 1);
                    try_key(unrenewed, proven, own_key < *key)
                        .map(|with| with.then(|| pair.key.clone()))
                        .unwrap_or_else(|| held.preshared.clone())
                }
                None => held.preshared.clone(),
            };
            if preshared != held.preshared {
                peer.keyed_since = preshared.is_some().then_some(now);
                repairs.push(Change::Update(
                    *key,
                    Settings {
                        preshared: Some(preshared.clone()),
                        ..Settings::default()
                    },
                ));
            }
            let usable = age.is_some_and(|age| age < REJECT_AFTER.as_secs())
                || now.duration_since(peer.unchanged_since) < REJECT_AFTER;
            if usable {
                if peer.stale && age.is_some_and(|age| age < REJECT_AFTER.as_secs()) {
                    peer.stale = false;
                    tracing::info!(machine = %machine, "the WireGuard session with this machine works again");
                }
                continue;
            }
            let kernel = held.endpoint;
            let action = if kernel != Some(endpoint) {
                repairs.push(Change::Update(
                    *key,
                    Settings {
                        endpoint: Some(endpoint),
                        ..Settings::default()
                    },
                ));
                "pointing it at the view's endpoint"
            } else {
                repairs.push(Change::Remove(*key));
                repairs.push(Change::Add(*key, wanted.settings(preshared)));
                "adding the peer again"
            };
            let age_text = age.map_or_else(|| "never".to_string(), |a| format!("{a}s ago"));
            if unreachable.contains(&machine) {
                tracing::debug!(machine = %machine, endpoint = ?kernel, latest_handshake = %age_text, "no usable WireGuard session with an unreachable machine; {action}");
            } else {
                tracing::warn!(machine = %machine, endpoint = ?kernel, view_endpoint = %endpoint, latest_handshake = %age_text, "no usable WireGuard session with a reachable machine of the view; {action}");
            }
            peer.stale = true;
            peer.unchanged_since = now;
            peer.view_endpoint = endpoint;
        }
    }
    change_peers(dev, repairs).await
}

/// Makes the routes through the device those to `desired`, by difference.
fn reconcile_routes(dev: &str, gateway: Ipv4Addr, desired: &BTreeSet<Ipv4Net>) -> Result<()> {
    let mut socket = netlink::Socket::route()?;
    let link = socket
        .link(dev)?
        .ok_or_else(|| Error::unavailable(format!("no device {dev}")))?
        .index;
    let mut installed = BTreeSet::new();
    for route in socket.routes(link)? {
        if !desired.contains(&route.to) {
            socket.delete_route(route.to, link)?;
        } else if route.gateway.is_none() && route.source == Some(gateway) {
            installed.insert(route.to);
        }
    }
    for to in desired.difference(&installed) {
        // The bridge gateway belongs to this machine's assigned block. It is also the
        // inner source for host-originated requests (Caddy) and routes replies to this peer.
        socket.replace_route(*to, link, gateway)?;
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
    let blocks = desired.values().map(|wanted| wanted.block).collect();
    let dev = dev.to_string();
    netlink::blocking(move || reconcile_routes(&dev, super::gateway(own), &blocks)).await
}
