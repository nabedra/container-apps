//! Owner: F. The daemon on this machine: `nca setup` and `nca join` install it (the systemd
//! unit, the node config, the directories) and `nca uninstall` removes it.
//!
//! Every external command gets its arguments as an argv array, never through a shell.

use crate::{Error, NodeConfig, Result};
use std::io::Write;
use std::os::fd::AsRawFd;
use std::os::unix::fs::{FileTypeExt, OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::process::Command;

pub const UNIT_NAME: &str = "nca.service";
pub const UNIT_PATH: &str = "/etc/systemd/system/nca.service";
pub const CONFIG_DIR: &str = "/etc/nca";
pub const DATA_DIR: &str = "/var/lib/nca";
pub const RUN_DIR: &str = "/run/nca";

/// The unit file text (`ExecStart=<binary> daemon`).
///
/// `Restart=always` is the restart of a crashed daemon (and of a crashed joiner, M10), and
/// `StartLimitIntervalSec=0` keeps systemd from giving up on it: an update counts on the restarts.
/// systemd also recreates `/run/nca` (tmpfs) at every start through `RuntimeDirectory`.
pub fn unit_file(binary: &std::path::Path) -> String {
    format!(
        "# Written by nca; `nca uninstall` removes it.\n\
[Unit]\n\
Description=Nabedra Container Apps daemon\n\
Documentation=https://github.com/nabedra/container-apps\n\
Wants=network-online.target docker.service\n\
After=network-online.target docker.service\n\
StartLimitIntervalSec=0\n\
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
pub(crate) fn systemd_quote(p: &Path) -> String {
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

fn not_root() -> Error {
    Error::forbidden("this command must run as root (sudo)")
}

pub(crate) fn require_root() -> Result<()> {
    // SAFETY: geteuid has no preconditions and cannot fail.
    if unsafe { libc::geteuid() } != 0 {
        return Err(not_root());
    }
    Ok(())
}

fn ensure_dir(path: &str, mode: u32) -> Result<()> {
    std::fs::create_dir_all(path).map_err(|e| Error::internal(format!("{path}: {e}")))?;
    std::fs::set_permissions(path, std::fs::Permissions::from_mode(mode))
        .map_err(|e| Error::internal(format!("{path}: {e}")))?;
    Ok(())
}

/// Makes a rename, a new file or an unlink in `path`'s directory durable. Without it a power
/// loss can undo a rename after a later write, a record of it or an answer survived.
pub(crate) fn sync_dir(path: &Path) -> std::io::Result<()> {
    match path.parent() {
        Some(dir) if dir.as_os_str().is_empty() => std::fs::File::open(".")?.sync_all(),
        Some(dir) => std::fs::File::open(dir)?.sync_all(),
        None => Ok(()),
    }
}

/// Writes `contents` to `path` with `mode`, atomically and durably. Returns whether the file
/// changed.
pub(crate) fn write_if_changed(path: &Path, contents: &[u8], mode: u32) -> Result<bool> {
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
    std::fs::rename(&tmp, path)
        .and_then(|()| sync_dir(path))
        .map_err(|e| Error::internal(format!("{}: {e}", path.display())))?;
    Ok(true)
}

/// Runs `systemctl <args>`; `Err` with its stderr on a non-zero exit.
pub(crate) fn systemctl(args: &[&str]) -> Result<()> {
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

/// Whether this machine shuts down or restarts. systemd says so from the moment it is told to, before
/// it ends the first container.
pub(crate) async fn machine_stops() -> bool {
    let asked = tokio::process::Command::new("systemctl")
        .arg("is-system-running")
        .kill_on_drop(true)
        .output();
    let answer = tokio::time::timeout(std::time::Duration::from_secs(5), asked).await;
    matches!(answer, Ok(Ok(out)) if out.stdout.starts_with(b"stopping"))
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
pub(crate) fn binary_path() -> Result<PathBuf> {
    let exe = std::env::current_exe().map_err(|e| Error::internal(format!("current_exe: {e}")))?;
    // An update may have put another nca in the place of this program since it started: the
    // kernel then names the file it replaced, and the path is still the right one.
    let exe = match exe.to_str().and_then(|p| p.strip_suffix(" (deleted)")) {
        Some(path) if !exe.exists() => PathBuf::from(path),
        _ => exe,
    };
    Ok(std::fs::canonicalize(&exe).unwrap_or(exe))
}

/// `/etc/nca/config.json`, or the defaults when there is none.
pub(crate) fn node_config() -> Result<NodeConfig> {
    let path = Path::new(CONFIG_DIR).join("config.json");
    match std::fs::read(&path) {
        Ok(contents) => serde_json::from_slice(&contents)
            .map_err(|e| Error::invalid(format!("{}: {e}", path.display()))),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(NodeConfig::default()),
        Err(e) if e.kind() == std::io::ErrorKind::PermissionDenied => Err(not_root()),
        Err(e) => Err(Error::internal(format!("{}: {e}", path.display()))),
    }
}

/// Whether this machine has the daemon's unit.
pub(crate) fn has_unit() -> bool {
    Path::new(UNIT_PATH).exists()
}

/// The host check of an installation. A missing program refuses an `enrolment` (the machine is in
/// no cluster yet); otherwise it is a warning.
pub(crate) async fn check_host(config: &NodeConfig, enrolment: bool) -> Result<()> {
    let docker = crate::docker::Docker::new(config.docker_socket.clone());
    let net = crate::net::LinuxNet::new(std::sync::Arc::new(config.clone()));
    for note in crate::check_host(&docker, &net, enrolment).await? {
        eprintln!("warning: {note}");
    }
    Ok(())
}

/// Checks the host, then writes the unit and what the daemon needs, and starts it. An
/// `enrolment` (the machine is in no cluster yet) is refused when a program is missing;
/// otherwise that is a warning. An existing node config is kept as it is.
pub(crate) async fn install_async(enrolment: bool) -> Result<()> {
    require_root()?;
    let config = node_config()?;
    check_host(&config, enrolment).await?;

    ensure_dir(CONFIG_DIR, 0o700)?;
    ensure_dir(DATA_DIR, 0o700)?;
    ensure_dir(RUN_DIR, 0o700)?;

    let cfg_path = Path::new(CONFIG_DIR).join("config.json");
    if !cfg_path.exists() {
        let text = serde_json::to_vec_pretty(&config)?;
        write_if_changed(&cfg_path, &text, 0o600)?;
    }

    let had_unit = has_unit();
    let unit = unit_file(&binary_path()?);
    let changed = write_if_changed(Path::new(UNIT_PATH), unit.as_bytes(), 0o644)?;
    systemctl(&["daemon-reload"])?;
    systemctl(&["enable", UNIT_NAME])?;
    if had_unit && changed && unit_state() == "active" {
        // A new binary path or unit text: pick it up. Containers keep running.
        systemctl(&["restart", UNIT_NAME])
    } else {
        systemctl(&["start", UNIT_NAME])
    }
}

pub(crate) fn start() -> Result<()> {
    systemctl(&["start", UNIT_NAME])
}

/// Returns once the daemon's process has ended.
pub(crate) fn stop() -> Result<()> {
    systemctl(&["stop", UNIT_NAME])
}

/// What [`install_async`] is about to add to a machine without a daemon. Taken before it, so
/// that a setup or a join that fails takes away that and nothing else: an operator's config, or
/// the data and containers a `nca uninstall` left, were there before.
pub(crate) struct Added {
    paths: Vec<PathBuf>,
}

impl Added {
    /// `None` when the machine has the unit: the daemon was there before.
    pub(crate) fn ahead(cfg: &NodeConfig) -> Option<Added> {
        if has_unit() {
            return None;
        }
        let mut paths = vec![
            PathBuf::from(RUN_DIR),
            cfg.data_dir.clone(),
            PathBuf::from(DATA_DIR),
            Path::new(CONFIG_DIR).join("config.json"),
            PathBuf::from(CONFIG_DIR),
        ];
        paths.extend(cfg.socket_path.parent().map(Path::to_path_buf));
        paths.retain(|p| !p.exists());
        Some(Added { paths })
    }

    /// Stops the daemon if it still runs and removes the unit and what is in the list. A daemon
    /// in no cluster made no container, network or firewall table.
    pub(crate) fn remove(&self) -> Result<()> {
        let mut removed = Vec::new();
        remove_unit(&mut removed)?;
        let mut failed = Vec::new();
        if let Err(e) = node_config().and_then(|cfg| crate::docker::unregister(&cfg)) {
            failed.push(format!("Docker's configuration: {}", e.message));
        }
        remove_paths(&self.paths, &mut removed, &mut failed);
        if failed.is_empty() {
            Ok(())
        } else {
            Err(Error::unavailable(failed.join("; ")))
        }
    }
}

/// The process of a daemon that runs on this machine: systemd's, also when the unit file is
/// gone, or one that was started by hand. Not one in a container.
fn daemon_process() -> Option<u32> {
    let main = Command::new("systemctl")
        .args(["show", "--property=MainPID", "--value", UNIT_NAME])
        .output();
    let main = main.map(|o| {
        String::from_utf8_lossy(&o.stdout)
            .trim()
            .parse()
            .unwrap_or(0)
    });
    if let Ok(pid @ 1..) = main {
        return Some(pid);
    }
    let mounts = |pid: &str| std::fs::read_link(format!("/proc/{pid}/ns/mnt")).ok();
    let is_daemon = |pid: &u32| {
        let line = std::fs::read(format!("/proc/{pid}/cmdline")).unwrap_or_default();
        let mut words = line.split(|b| *b == 0);
        let program = words.next().and_then(|w| w.rsplit(|b| *b == b'/').next());
        program.is_some_and(|name| name.starts_with(b"nca"))
            && words.next() == Some(b"daemon")
            && mounts(&pid.to_string()) == mounts("self")
    };
    let processes = std::fs::read_dir("/proc").ok()?.flatten();
    processes
        .filter_map(|p| p.file_name().to_str()?.parse().ok())
        .find(is_daemon)
}

/// Stops the daemon and removes its unit, if there is one. Fails with nothing removed while a
/// daemon still runs: it would mount again what an uninstall unmounts.
fn remove_unit(removed: &mut Vec<String>) -> Result<()> {
    let unit = Path::new(UNIT_PATH);
    // systemd can still run a unit whose file is gone. Not loaded or already stopped is fine:
    // uninstall is safe to repeat. The guard of an update would start the daemon again.
    let _ = systemctl(&["stop", crate::update::machine::GUARD_UNIT]);
    let stopped = systemctl(&["stop", UNIT_NAME]);
    if let Some(pid) = daemon_process() {
        let why = stopped.err().map(|e| format!(" ({})", e.message));
        return Err(Error::unavailable(format!(
            "the daemon still runs as process {pid}{}, so nothing was deleted. Stop it with \
             `systemctl stop nca`, or with `kill {pid}` if it was started by hand, then run this \
             again",
            why.unwrap_or_default()
        )));
    }
    if unit.exists() {
        let _ = systemctl(&["disable", UNIT_NAME]);
        std::fs::remove_file(unit).map_err(|e| Error::internal(format!("{UNIT_PATH}: {e}")))?;
        systemctl(&["daemon-reload"])?;
        removed.push(format!("unit {UNIT_PATH}"));
    }
    Ok(())
}

/// The mount that an open file or directory is on.
fn mount_of(file: &std::fs::File) -> std::io::Result<String> {
    let info = std::fs::read_to_string(format!("/proc/self/fdinfo/{}", file.as_raw_fd()))?;
    let id = info.lines().find_map(|l| l.strip_prefix("mnt_id:"));
    id.map(|id| id.trim().to_string())
        .ok_or_else(|| std::io::Error::other("the kernel does not name the mount of a directory"))
}

/// Deletes a directory with what is in it, or a link and not what it leads to. It never goes on
/// into what is mounted there, not even when that happens at this moment: each directory is
/// opened first, and the kernel says which mount the open one is on.
pub(crate) fn delete_dir(path: &Path) -> std::io::Result<()> {
    fn open(path: &Path) -> std::io::Result<std::fs::File> {
        std::fs::OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_DIRECTORY | libc::O_NOFOLLOW)
            .open(path)
    }
    /// `path` names the open `dir` in an error only.
    fn empty(dir: &std::fs::File, mount: &str, path: &Path) -> std::io::Result<()> {
        let here = PathBuf::from(format!("/proc/self/fd/{}", dir.as_raw_fd()));
        let entries: Vec<_> = std::fs::read_dir(&here)?.collect::<std::io::Result<_>>()?;
        for entry in entries {
            let (at, path) = (entry.path(), path.join(entry.file_name()));
            let gone = match entry.file_type()?.is_dir() {
                true => open(&at).and_then(|child| {
                    if mount_of(&child)? != mount {
                        return Err(std::io::Error::other(format!(
                            "something is mounted at {} again: unmount it, then run this again",
                            path.display()
                        )));
                    }
                    empty(&child, mount, &path)?;
                    std::fs::remove_dir(&at)
                }),
                false => std::fs::remove_file(&at),
            };
            match gone {
                Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
                Err(e) if e.raw_os_error().is_some() => {
                    let named = format!("{}: {e}", path.display());
                    return Err(std::io::Error::new(e.kind(), named));
                }
                other => other?,
            }
        }
        Ok(())
    }
    if !std::fs::symlink_metadata(path)?.is_dir() {
        return std::fs::remove_file(path);
    }
    let dir = open(path)?;
    empty(&dir, &mount_of(&dir)?, path)?;
    std::fs::remove_dir(path)
}

/// Removes files and whole directories; one that isn't there is fine. One that is a mount point
/// itself, a disk of its own or a container's volume, is emptied and stays.
fn remove_paths(paths: &[PathBuf], removed: &mut Vec<String>, failed: &mut Vec<String>) {
    for path in paths {
        // Never a root or a top-level system directory, whatever the config says.
        if path.components().count() < 3 {
            failed.push(format!("refusing to delete {}", path.display()));
            continue;
        }
        let kind = if path.is_dir() { "directory" } else { "file" };
        match delete_dir(path) {
            Ok(()) => removed.push(format!("{kind} {}", path.display())),
            Err(_) if std::fs::symlink_metadata(path).is_err() => {}
            Err(e)
                if e.kind() == std::io::ErrorKind::ResourceBusy
                    && std::fs::read_dir(path).is_ok_and(|mut left| left.next().is_none()) =>
            {
                removed.push(format!(
                    "what was in {} (a mount point, so the empty directory stays)",
                    path.display()
                ));
            }
            Err(e) => failed.push(format!("{}: {e}", path.display())),
        }
    }
}

/// The mount points below `dirs`, the deepest first. None for a directory that
/// [`remove_paths`] refuses.
fn mounts_below(dirs: &[PathBuf]) -> Result<Vec<PathBuf>> {
    let real = |d: &PathBuf| std::fs::canonicalize(d).unwrap_or_else(|_| d.clone());
    let dirs: Vec<PathBuf> = dirs
        .iter()
        .filter(|d| d.components().count() >= 3)
        .map(real)
        .collect();
    let mut mounts: Vec<PathBuf> = std::fs::read_to_string("/proc/self/mountinfo")?
        .lines()
        .filter_map(|line| line.split(' ').nth(4))
        .map(|path| PathBuf::from(crate::machine::facts::unescape(path)))
        .filter(|path| dirs.iter().any(|d| path != d && path.starts_with(d)))
        .collect();
    mounts.sort_by_key(|path| std::cmp::Reverse(path.components().count()));
    Ok(mounts)
}

/// (1.3.2) Unmounts what is mounted below `dirs`: the file system of the sandboxes, whose
/// engines run on without the daemon and are stopped first, and provisioned volumes. Nothing is
/// deleted while one of them stays.
fn unmount_below(dirs: &[PathBuf], removed: &mut Vec<String>) -> Result<()> {
    let stop = systemctl(&["stop", "nca-sandbox@*.service"]);
    let mut why = Vec::new();
    let mut silent = false;
    // The last process of a container or a sandbox may take a moment to let go.
    for attempt in 0..3 {
        if silent {
            break;
        }
        if attempt > 0 {
            std::thread::sleep(std::time::Duration::from_secs(1));
        }
        why.clear();
        let mounted = mounts_below(dirs)?;
        for path in &mounted {
            // A file server that is gone does not answer.
            let out = Command::new("timeout")
                .args(["-k", "5", "30", "umount"])
                .arg(path)
                .env("LC_ALL", "C")
                .output()?;
            if matches!(out.status.code(), Some(124 | 137)) {
                silent = true;
                why.push(format!("{}: no answer in 30 s", path.display()));
            } else if !out.status.success() {
                why.push(String::from_utf8_lossy(&out.stderr).trim().to_string());
            }
        }
        // One without an answer can be gone all the same.
        let left = mounts_below(dirs)?;
        let gone = mounted.iter().filter(|path| !left.contains(path));
        removed.extend(gone.map(|path| format!("mount {}", path.display())));
        if left.is_empty() {
            return Ok(());
        }
    }
    why.extend(stop.err().map(|e| e.message));
    let list = |paths: &[PathBuf], between: &str| {
        let names: Vec<String> = paths.iter().map(|p| p.display().to_string()).collect();
        names.join(between)
    };
    let left = mounts_below(dirs)?;
    let paths = list(&left, " ");
    Err(Error::unavailable(format!(
        "{} can't be unmounted ({}), so nothing in {} and {CONFIG_DIR} was deleted. Stop what \
         uses it (`fuser -vm {paths}` lists that) or, if its file server is gone, let go of it \
         with `umount -l {paths}`. Then run `nca uninstall --purge` again",
        list(&left, " and "),
        why.join("; "),
        list(dirs, ", "),
    )))
}

/// `nca uninstall [--purge]`. Without `purge`: the unit goes, `/run/nca` goes, the data, the
/// node config and the containers stay (a later `nca setup` resumes the machine).
///
/// With `purge` every host resource the daemon created goes, so the machine
/// can be installed and enrolled again from scratch. In order, after the daemon is stopped:
/// (1.2.6) the ingress with its units, its last table and its certificates;
/// every container labelled `nca.*` (workloads, job and handler runs) with
/// its anonymous volumes; the Docker bridge network (`bridge_network`, its bridge device);
/// the `inet nca*` and `netdev nca_ports` nftables tables; the WireGuard device (its routes
/// go with it), a bridge device left behind; the `DOCKER-USER`
/// accept rule for overlay traffic; the sandboxes; then `/run/nca`, the data directory and
/// `/etc/nca`. Every step runs even when an earlier one failed, except that nothing is done while
/// the daemon runs ([`remove_unit`]), the data directory stays while something is mounted in it
/// ([`unmount_below`]), and `/etc/nca`, which names it, stays as long as it does. The answer
/// lists what was removed, and a step that failed makes the whole command fail naming it. It can
/// be repeated.
pub async fn uninstall_async(purge: bool) -> Result<Vec<String>> {
    require_root()?;
    // The node config names the devices, network and directories; read it before it goes.
    let cfg: NodeConfig = match std::fs::read(Path::new(CONFIG_DIR).join("config.json")) {
        Ok(b) => serde_json::from_slice(&b).unwrap_or_default(),
        Err(_) => NodeConfig::default(),
    };
    let mut removed = Vec::new();
    remove_unit(&mut removed)?;
    removed.extend(crate::update::machine::uninstall(
        &cfg.data_dir,
        &binary_path()?,
    ));
    let mut failed: Vec<String> = Vec::new();
    if purge {
        // Without it the ingress goes on, as the pods do.
        removed.extend(crate::proxy::units::remove());
        purge_docker(&cfg, &mut removed, &mut failed).await;
        purge_host_network(&cfg, &mut removed, &mut failed).await;
    }
    // Pods that stay can only be stopped through our runtime; without Docker, nobody knows.
    if let Ok(false) = crate::docker::in_use(&cfg).await {
        match crate::docker::unregister(&cfg) {
            Ok(true) => removed.push("the runtime nca-runc in Docker's configuration".into()),
            Ok(false) => {}
            Err(e) => failed.push(format!("Docker's configuration: {}", e.message)),
        }
    }
    remove_paths(&[PathBuf::from(RUN_DIR)], &mut removed, &mut failed);
    // A socket elsewhere: its directory can be anybody's.
    let socket = &cfg.socket_path;
    if std::fs::symlink_metadata(socket).is_ok_and(|m| m.file_type().is_socket())
        && std::fs::remove_file(socket).is_ok()
    {
        removed.push(format!("file {}", socket.display()));
    }
    if purge {
        let mut data = vec![cfg.data_dir.clone(), PathBuf::from(DATA_DIR)];
        data.dedup();
        let before = failed.len();
        // One after the other: the first can be a mount point in the second, and is emptied
        // before that is unmounted.
        for dir in data.chunks(1) {
            match unmount_below(dir, &mut removed) {
                Ok(()) => remove_paths(dir, &mut removed, &mut failed),
                Err(e) => failed.push(e.message),
            }
            if failed.len() > before {
                break;
            }
        }
        // The config names the data directory to the next try.
        if failed.len() == before {
            remove_paths(&[PathBuf::from(CONFIG_DIR)], &mut removed, &mut failed);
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

/// nftables tables `inet nca*` and `netdev nca_ports`, the overlay and bridge devices, the
/// `DOCKER-USER` rule.
async fn purge_host_network(cfg: &NodeConfig, removed: &mut Vec<String>, failed: &mut Vec<String>) {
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
    for dev in [&cfg.wireguard_device, &cfg.bridge_device] {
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
