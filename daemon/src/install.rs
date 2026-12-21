//! Owner: F. Plan: Contracts ("Workflow": `sudo nca install` writes the systemd unit and
//! starts the daemon uninitialised), CLI reference (Daemon group), CI `install-smoke`.
//!
//! Idempotent: running `nca install` twice leaves one unit and one running daemon. Every
//! external command gets its arguments as an argv array, never through a shell.

use crate::{Error, NodeConfig, Result};
use std::io::Write;
use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::process::Command;

pub const UNIT_NAME: &str = "nca.service";
pub const UNIT_PATH: &str = "/etc/systemd/system/nca.service";
pub const CONFIG_DIR: &str = "/etc/nca";
pub const DATA_DIR: &str = "/var/lib/nca";
pub const RUN_DIR: &str = "/run/nca";

/// The unit file text (`ExecStart=<binary> daemon`).
///
/// `Restart=always` is the restart of a crashed daemon (and of a crashed joiner, M10).
/// systemd also recreates `/run/nca` (tmpfs) at every start through `RuntimeDirectory`.
pub fn unit_file(binary: &std::path::Path) -> String {
    format!(
        "# Written by `nca install`; `nca uninstall` removes it.\n\
[Unit]\n\
Description=Nabedra Container Apps daemon\n\
Documentation=https://github.com/nabedra/container-apps\n\
Wants=network-online.target docker.service\n\
After=network-online.target docker.service\n\
\n\
[Service]\n\
Type=simple\n\
ExecStart={bin} daemon\n\
Restart=always\n\
RestartSec=2\n\
TimeoutStopSec=90\n\
KillMode=mixed\n\
LimitNOFILE=1048576\n\
RuntimeDirectory=nca\n\
RuntimeDirectoryMode=0700\n\
StateDirectory=nca\n\
StateDirectoryMode=0700\n\
ConfigurationDirectory=nca\n\
ConfigurationDirectoryMode=0700\n\
\n\
[Install]\n\
WantedBy=multi-user.target\n",
        bin = systemd_quote(binary)
    )
}

/// Quotes a path for an `ExecStart=` line when it needs it.
fn systemd_quote(p: &Path) -> String {
    let s = p.to_string_lossy();
    if s.chars()
        .all(|c| c.is_ascii_alphanumeric() || matches!(c, '/' | '-' | '_' | '.' | '+'))
    {
        s.into_owned()
    } else {
        let escaped = s
            .replace('\\', "\\\\")
            .replace('"', "\\\"")
            .replace('%', "%%")
            .replace('$', "$$");
        format!("\"{escaped}\"")
    }
}

fn require_root() -> Result<()> {
    // SAFETY: geteuid has no preconditions and cannot fail.
    if unsafe { libc::geteuid() } != 0 {
        return Err(Error::forbidden("this command must run as root (sudo)"));
    }
    Ok(())
}

fn ensure_dir(path: &str, mode: u32) -> Result<()> {
    std::fs::create_dir_all(path).map_err(|e| Error::internal(format!("{path}: {e}")))?;
    std::fs::set_permissions(path, std::fs::Permissions::from_mode(mode))
        .map_err(|e| Error::internal(format!("{path}: {e}")))?;
    Ok(())
}

/// Writes `contents` to `path` with `mode`, atomically. Returns whether the file changed.
fn write_if_changed(path: &Path, contents: &[u8], mode: u32) -> Result<bool> {
    if let Ok(existing) = std::fs::read(path) {
        if existing == contents {
            std::fs::set_permissions(path, std::fs::Permissions::from_mode(mode))?;
            return Ok(false);
        }
    }
    let dir = path
        .parent()
        .ok_or_else(|| Error::internal(format!("{}: no parent", path.display())))?;
    let name = path
        .file_name()
        .map(|n| n.to_string_lossy().into_owned())
        .unwrap_or_default();
    let tmp = dir.join(format!(".{name}.tmp"));
    let _ = std::fs::remove_file(&tmp);
    let mut f = std::fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(mode)
        .open(&tmp)
        .map_err(|e| Error::internal(format!("{}: {e}", tmp.display())))?;
    f.write_all(contents)?;
    f.sync_all()?;
    drop(f);
    std::fs::rename(&tmp, path).map_err(|e| Error::internal(format!("{}: {e}", path.display())))?;
    Ok(true)
}

/// Runs `systemctl <args>`; `Err` with its stderr on a non-zero exit.
fn systemctl(args: &[&str]) -> Result<()> {
    let out = Command::new("systemctl")
        .args(args)
        .output()
        .map_err(|e| Error::unavailable(format!("systemctl: {e}")))?;
    if out.status.success() {
        Ok(())
    } else {
        Err(Error::unavailable(format!(
            "systemctl {}: {}",
            args.join(" "),
            String::from_utf8_lossy(&out.stderr).trim()
        )))
    }
}

/// `systemctl is-active nca`: `active`, `inactive`, `failed`, ...
pub fn unit_state() -> String {
    Command::new("systemctl")
        .args(["is-active", UNIT_NAME])
        .output()
        .map(|o| String::from_utf8_lossy(&o.stdout).trim().to_string())
        .ok()
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| "unknown".into())
}

/// The installed binary path written into the unit.
fn binary_path() -> Result<PathBuf> {
    let exe = std::env::current_exe().map_err(|e| Error::internal(format!("current_exe: {e}")))?;
    Ok(std::fs::canonicalize(&exe).unwrap_or(exe))
}

/// Writes `/etc/systemd/system/nca.service`, `/etc/nca/config.json` if absent, the data
/// directories, then `systemctl daemon-reload` and `enable --now nca`.
pub fn install() -> Result<()> {
    // Keep the blocking entry point callable from threads already running Tokio.
    std::thread::Builder::new()
        .name("nca-install".into())
        .spawn(|| {
            tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()?
                .block_on(install_async())
        })?
        .join()
        .map_err(|_| Error::internal("installer thread panicked"))?
}

pub(crate) async fn install_async() -> Result<()> {
    require_root()?;
    let cfg_path = Path::new(CONFIG_DIR).join("config.json");
    let (config, needs_config): (NodeConfig, bool) = match std::fs::read(&cfg_path) {
        Ok(contents) => (
            serde_json::from_slice(&contents)
                .map_err(|e| Error::invalid(format!("{}: {e}", cfg_path.display())))?,
            false,
        ),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => (NodeConfig::default(), true),
        Err(e) => return Err(Error::internal(format!("{}: {e}", cfg_path.display()))),
    };
    let docker = crate::docker::Docker::new(config.docker_socket.clone());
    let net = crate::net::LinuxNet::new(std::sync::Arc::new(config.clone()));
    for note in crate::check_host(&docker, &net, false).await? {
        eprintln!("warning: {note} (nca init and nca join need it)");
    }

    ensure_dir(CONFIG_DIR, 0o700)?;
    ensure_dir(DATA_DIR, 0o700)?;
    ensure_dir(RUN_DIR, 0o700)?;

    if needs_config && !cfg_path.exists() {
        let text = serde_json::to_vec_pretty(&config)?;
        write_if_changed(&cfg_path, &text, 0o600)?;
    }

    let unit = unit_file(&binary_path()?);
    let changed = write_if_changed(Path::new(UNIT_PATH), unit.as_bytes(), 0o644)?;
    systemctl(&["daemon-reload"])?;
    systemctl(&["enable", UNIT_NAME])?;
    if changed && unit_state() == "active" {
        // A new binary path or unit text: pick it up. Containers keep running.
        systemctl(&["restart", UNIT_NAME])?;
    } else {
        systemctl(&["start", UNIT_NAME])?;
    }
    Ok(())
}

/// Stops and disables the unit and removes it. Leaves `/var/lib/nca`, `/etc/nca` and the
/// workload containers unless `purge`; see [`uninstall_async`].
pub fn uninstall(purge: bool) -> Result<Vec<String>> {
    std::thread::Builder::new()
        .name("nca-uninstall".into())
        .spawn(move || {
            tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()?
                .block_on(uninstall_async(purge))
        })?
        .join()
        .map_err(|_| Error::internal("uninstaller thread panicked"))?
}

/// `nca uninstall [--purge]`. Without `purge`: the unit goes, `/run/nca` goes, the data, the
/// node config and the containers stay (a later `nca install` resumes the machine).
///
/// With `purge` (1.1.0: the 1.0.0 purge left the `nca` Docker network behind, and a machine
/// enrolled again then got a new pod block that no longer matched the network's subnet, so
/// no container could start): every host resource the daemon created goes, so the machine
/// can be installed and enrolled again from scratch. In order, after the daemon is stopped:
/// every container labelled `nca.*` (workloads, job and handler runs, the Caddy proxy) with
/// its anonymous volumes; the Docker bridge network (`bridge_network`, its bridge device);
/// the `inet nca*` and `netdev nca_ports` nftables tables; the WireGuard device (its routes
/// go with it), the legacy VXLAN device and a bridge device left behind; the `DOCKER-USER`
/// accept rule for overlay traffic; then `/run/nca`, the data directory and `/etc/nca`. Every step runs even
/// when an earlier one failed; the answer lists what was removed, and a step that failed
/// makes the whole command fail naming it.
pub async fn uninstall_async(purge: bool) -> Result<Vec<String>> {
    require_root()?;
    // The node config names the devices, network and directories; read it before it goes.
    let cfg: NodeConfig = match std::fs::read(Path::new(CONFIG_DIR).join("config.json")) {
        Ok(b) => serde_json::from_slice(&b).unwrap_or_default(),
        Err(_) => NodeConfig::default(),
    };
    let mut removed = Vec::new();
    let unit = Path::new(UNIT_PATH);
    if unit.exists() {
        // Not loaded or already stopped is fine: uninstall is safe to repeat.
        let _ = systemctl(&["disable", "--now", UNIT_NAME]);
        std::fs::remove_file(unit).map_err(|e| Error::internal(format!("{UNIT_PATH}: {e}")))?;
        systemctl(&["daemon-reload"])?;
        removed.push(format!("unit {UNIT_PATH}"));
    }
    let mut failed: Vec<String> = Vec::new();
    if purge {
        purge_docker(&cfg, &mut removed, &mut failed).await;
        purge_host_network(&cfg, &mut removed, &mut failed).await;
    }
    let mut dirs: Vec<PathBuf> = vec![PathBuf::from(RUN_DIR)];
    if let Some(dir) = cfg.socket_path.parent() {
        dirs.push(dir.to_path_buf());
    }
    if purge {
        dirs.extend([
            cfg.data_dir.clone(),
            PathBuf::from(DATA_DIR),
            PathBuf::from(CONFIG_DIR),
        ]);
    }
    dirs.dedup();
    for dir in dirs {
        // Never a root or a top-level system directory, whatever the config says.
        if dir.components().count() < 3 {
            failed.push(format!("refusing to delete {}", dir.display()));
            continue;
        }
        match std::fs::remove_dir_all(&dir) {
            Ok(()) => removed.push(format!("directory {}", dir.display())),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
            Err(e) => failed.push(format!("{}: {e}", dir.display())),
        }
    }
    if failed.is_empty() {
        Ok(removed)
    } else {
        Err(Error::unavailable(format!(
            "uninstall did not remove everything: {}",
            failed.join("; ")
        )))
    }
}

/// Containers labelled `nca.*`, then the bridge network, through the Docker Engine API.
async fn purge_docker(cfg: &NodeConfig, removed: &mut Vec<String>, failed: &mut Vec<String>) {
    use crate::api::client::Client;
    use serde_json::Value;
    let docker = Client::local(cfg.docker_socket.clone());
    match docker
        .request::<Value>("GET", "/containers/json?all=true", None, &[])
        .await
    {
        Ok(Value::Array(containers)) => {
            for c in containers {
                let ours = c
                    .get("Labels")
                    .and_then(Value::as_object)
                    .is_some_and(|l| l.keys().any(|k| k.starts_with("nca.")));
                let Some(id) = c.get("Id").and_then(Value::as_str).filter(|_| ours) else {
                    continue;
                };
                if !id.bytes().all(|b| b.is_ascii_hexdigit()) {
                    continue;
                }
                let path = format!("/containers/{id}?force=true&v=true");
                match docker.request::<Value>("DELETE", &path, None, &[]).await {
                    Ok(_) => removed.push(format!("container {}", &id[..id.len().min(12)])),
                    Err(e) if e.code == crate::ErrorCode::NotFound => {}
                    Err(e) => failed.push(format!("container {id}: {}", e.message)),
                }
            }
        }
        Ok(_) => failed.push("docker: unexpected container list".into()),
        Err(e) => failed.push(format!("docker containers: {}", e.message)),
    }
    let net = &cfg.bridge_network;
    if !net.is_empty()
        && net
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.'))
    {
        let path = format!("/networks/{net}");
        match docker.request::<Value>("DELETE", &path, None, &[]).await {
            Ok(_) => removed.push(format!("docker network {net}")),
            Err(e) if e.code == crate::ErrorCode::NotFound => {}
            Err(e) => failed.push(format!("docker network {net}: {}", e.message)),
        }
    }
}

/// nftables tables `inet nca*` and `netdev nca_ports`, the overlay and legacy devices, the
/// `DOCKER-USER` rule.
async fn purge_host_network(cfg: &NodeConfig, removed: &mut Vec<String>, failed: &mut Vec<String>) {
    let run = |program: &'static str, args: Vec<String>| async move {
        crate::net::run(program, &args, None).await
    };
    let s = |v: &[&str]| v.iter().map(|x| x.to_string()).collect::<Vec<_>>();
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
    let rule = s(&[
        "-w",
        "5",
        "-D",
        "DOCKER-USER",
        "-i",
        &cfg.wireguard_device,
        "-o",
        &cfg.bridge_device,
        "-j",
        "ACCEPT",
    ]);
    for _ in 0..16 {
        if run("iptables", rule.clone()).await.is_err() {
            break;
        }
        removed.push("iptables DOCKER-USER overlay rule".into());
    }
}
