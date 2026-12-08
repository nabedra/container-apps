//! Linux WireGuard cryptokey routing for the pod prefixes in a machine's view.

use super::{argv, run, valid_ifname};
use crate::types::{Ipv4Net, OverlayIdentity, PeerRoute};
use crate::{Error, NodeConfig, Result};
use serde_json::Value;
use std::collections::{BTreeMap, BTreeSet};
use std::net::{Ipv4Addr, SocketAddr};
use std::path::PathBuf;

const MTU: &str = "1420";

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
    let public = run("wg", &argv(&["pubkey"]), Some(private.as_bytes()))
        .await
        .map_err(|_| Error::unavailable("wg could not read the local WireGuard key"))?;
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

async fn ensure_device(cfg: &NodeConfig, identity: &OverlayIdentity) -> Result<()> {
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
        let path = key_path(cfg);
        let path = path
            .to_str()
            .ok_or_else(|| Error::invalid("WireGuard key path is not UTF-8"))?;
        let args = argv(&[
            "set",
            dev,
            "listen-port",
            &identity.port.to_string(),
            "private-key",
            path,
        ]);
        run("wg", &args, None).await.map_err(|_| {
            Error::unavailable("wg could not configure the local WireGuard identity and port")
        })?;
    }
    let up = link.is_some_and(|l| {
        l["flags"]
            .as_array()
            .is_some_and(|flags| flags.iter().any(|flag| flag == "UP"))
    });
    if !up || link.and_then(|l| l["mtu"].as_u64()) != Some(1420) {
        run(
            "ip",
            &argv(&["link", "set", "dev", dev, "mtu", MTU, "up"]),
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

async fn reconcile_peers(
    dev: &str,
    own: Ipv4Net,
    identity: &OverlayIdentity,
    peers: &[PeerRoute],
) -> Result<BTreeSet<Ipv4Net>> {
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
                    remote.public_key.as_str(),
                    (block, SocketAddr::new(peer.underlay, remote.port)),
                )
                .is_some()
        {
            return Err(Error::conflict(
                "WireGuard identity was assigned to multiple machines",
            ));
        }
    }
    let allowed = argv(&["show", dev, "allowed-ips"]);
    let endpoints = argv(&["show", dev, "endpoints"]);
    let (allowed, endpoints) =
        tokio::try_join!(run("wg", &allowed, None), run("wg", &endpoints, None))?;
    let allowed = wg_rows(&allowed);
    let endpoints = wg_rows(&endpoints);
    let mut changes = Vec::new();
    for key in allowed.keys().filter(|key| !desired.contains_key(*key)) {
        changes.push(argv(&["peer", key, "remove"]));
    }
    for (key, (block, endpoint)) in &desired {
        let endpoint = endpoint.to_string();
        let cidr = block.to_string();
        if allowed.get(key) != Some(&cidr.as_str())
            || endpoints.get(key) != Some(&endpoint.as_str())
        {
            changes.push(argv(&[
                "peer",
                key,
                "endpoint",
                &endpoint,
                "allowed-ips",
                &cidr,
            ]));
        }
    }
    // Bound the command size. Process obsolete keys before assigning their prefixes again.
    for batch in changes.chunks(128) {
        let mut args = argv(&["set", dev]);
        args.extend(batch.iter().flatten().cloned());
        run("wg", &args, None).await?;
    }
    Ok(desired.values().map(|(block, _)| *block).collect())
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

pub(super) async fn ensure(
    cfg: &NodeConfig,
    own: Ipv4Net,
    identity: &OverlayIdentity,
    peers: &[PeerRoute],
) -> Result<()> {
    ensure_device(cfg, identity).await?;
    let dev = cfg.wireguard_device.as_str();
    let desired = reconcile_peers(dev, own, identity, peers).await?;
    reconcile_routes(dev, super::gateway(own), desired).await
}
