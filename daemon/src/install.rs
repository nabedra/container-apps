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
    crate::docker::Docker::new(config.docker_socket.clone())
        .check_reachable()
        .await?;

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

/// Stops and disables the unit and removes it. Leaves `/var/lib/nca` unless `purge`.
/// `/etc/nca` (the node config) is kept with the data and removed only with `purge`.
/// Containers are not touched.
pub fn uninstall(purge: bool) -> Result<()> {
    require_root()?;
    let unit = Path::new(UNIT_PATH);
    if unit.exists() {
        // Not loaded or already stopped is fine: uninstall is safe to repeat.
        let _ = systemctl(&["disable", "--now", UNIT_NAME]);
        std::fs::remove_file(unit).map_err(|e| Error::internal(format!("{UNIT_PATH}: {e}")))?;
        systemctl(&["daemon-reload"])?;
    }
    remove_tree(RUN_DIR)?;
    if purge {
        remove_tree(DATA_DIR)?;
        remove_tree(CONFIG_DIR)?;
    }
    Ok(())
}

fn remove_tree(path: &str) -> Result<()> {
    match std::fs::remove_dir_all(path) {
        Ok(()) => Ok(()),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(()),
        Err(e) => Err(Error::internal(format!("{path}: {e}"))),
    }
}
