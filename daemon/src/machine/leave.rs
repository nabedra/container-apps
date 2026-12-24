//! (1.1.0, DECISIONS 36) What a daemon whose machine left the cluster removes from its host.
//!
//! The machine agent already removed every `nca` container when a voter answered `gone`
//! (`view::fence`). Once the node is stopped, the process removes the rest of what it ran for
//! the cluster: the `nca` Docker network (its bridge, sized for the old pod block, would stop a
//! later join from starting any container), the `inet nca*` and `netdev nca_ports` nftables
//! tables, the overlay (WireGuard) device, the legacy VXLAN and bridge devices and the
//! `DOCKER-USER` accept rule. Containers are listed and removed again first, for a daemon that
//! stopped half way through the fence. The same host resources as `nca uninstall --purge`,
//! minus the unit and the data directory: the daemon stays installed and can join again.
//!
//! Called by the real daemon only (`cli::daemon`): in-process test nodes share the host, so
//! the host network is never touched from [`crate::Node`] itself.

use crate::{ContainerRuntime, Error, NodeConfig, Result};

/// Removes this host's cluster resources (see the module). Every step runs even when an
/// earlier one failed; the error names every step that failed.
pub async fn release_host(cfg: &NodeConfig, rt: &dyn ContainerRuntime) -> Result<Vec<String>> {
    let mut removed = Vec::new();
    let mut failed = Vec::new();
    // Its pods are gone: nothing is left to answer with.
    match tokio::task::spawn_blocking(crate::proxy::units::remove).await {
        Ok(units) => removed.extend(units),
        Err(e) => failed.push(format!("the ingress: {e}")),
    }
    if let Err(e) = crate::proxy::remove_file(cfg) {
        failed.push(format!("the ingress: {e}"));
    }
    match rt.list().await {
        Ok(list) => {
            for c in list {
                match rt.remove(&c.id).await {
                    Ok(()) => removed.push(format!("container {}", c.name)),
                    Err(e) if e.code == crate::ErrorCode::NotFound => {}
                    Err(e) => failed.push(format!("container {}: {}", c.name, e.message)),
                }
            }
        }
        Err(e) => failed.push(format!("listing containers: {}", e.message)),
    }
    // After its container, which writes there. A next cluster must not get these certificates.
    if let Err(e) = crate::proxy::forget_caddy(cfg) {
        failed.push(format!("what Caddy kept: {e}"));
    }
    remove_docker_network(cfg, &mut removed, &mut failed).await;
    remove_host_network(cfg, &mut removed, &mut failed).await;
    if failed.is_empty() {
        Ok(removed)
    } else {
        Err(Error::unavailable(format!(
            "the cluster's host resources were not all removed: {}",
            failed.join("; ")
        )))
    }
}

/// The Docker bridge network `cfg.bridge_network`, through the Docker Engine API.
async fn remove_docker_network(
    cfg: &NodeConfig,
    removed: &mut Vec<String>,
    failed: &mut Vec<String>,
) {
    let net = &cfg.bridge_network;
    let valid = !net.is_empty()
        && net
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.'));
    if !valid {
        return;
    }
    let docker = crate::api::client::Client::local(cfg.docker_socket.clone());
    match docker
        .request::<serde_json::Value>("DELETE", &format!("/networks/{net}"), None, &[])
        .await
    {
        Ok(_) => removed.push(format!("docker network {net}")),
        Err(e) if e.code == crate::ErrorCode::NotFound => {}
        Err(e) => failed.push(format!("docker network {net}: {}", e.message)),
    }
}

/// The `inet nca*` and `netdev nca_ports` nftables tables, the overlay and legacy devices,
/// the `DOCKER-USER` rule.
async fn remove_host_network(
    cfg: &NodeConfig,
    removed: &mut Vec<String>,
    failed: &mut Vec<String>,
) {
    let run = |program: &'static str, args: Vec<String>| async move {
        crate::net::run(program, &args, None).await
    };
    let s = |v: &[&str]| v.iter().map(|x| x.to_string()).collect::<Vec<_>>();
    for _ in 0..crate::net::remove_docker_user_rule(cfg).await {
        removed.push("iptables DOCKER-USER overlay rule".into());
    }
    match run("nft", s(&["list", "tables"])).await {
        Ok(out) => {
            for line in out.lines() {
                let mut w = line.split_whitespace();
                let (Some("table"), Some(family), Some(name)) = (w.next(), w.next(), w.next())
                else {
                    continue;
                };
                if !matches!(family, "inet" | "netdev")
                    || !(name == "nca" || name.starts_with("nca_"))
                {
                    continue;
                }
                match run("nft", s(&["delete", "table", family, name])).await {
                    Ok(_) => removed.push(format!("nftables table {family} {name}")),
                    Err(e) => failed.push(format!("nftables table {family} {name}: {}", e.message)),
                }
            }
        }
        // No nft on the host: the daemon never created a table.
        Err(e) if e.message.contains("cannot start") => {}
        Err(e) => failed.push(format!("nft list tables: {}", e.message)),
    }
    for dev in [&cfg.wireguard_device, &cfg.vxlan_device, &cfg.bridge_device] {
        if crate::net::valid_ifname(dev).is_err() {
            continue;
        }
        if run("ip", s(&["link", "show", "dev", dev])).await.is_err() {
            continue;
        }
        match run("ip", s(&["link", "del", "dev", dev])).await {
            Ok(_) => removed.push(format!("network device {dev}")),
            Err(e) => failed.push(format!("network device {dev}: {}", e.message)),
        }
    }
}
