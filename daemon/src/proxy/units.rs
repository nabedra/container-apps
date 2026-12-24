//! The systemd units of the ingress.
//!
//! | Unit | What it does |
//! |---|---|
//! | `nca-ingress-80.socket`, `nca-ingress-443.socket` | systemd holds the ports, so a connection waits there while no process accepts. One each: a port that another program has does not close the other |
//! | `nca-ingress-port@.service` | does nothing. A socket belongs to a service, opens only while that is stopped, and starts it when somebody connects: with the switch in this place a visitor would start it after each failure, and systemd closes the port after 20 in 2 s |
//! | `nca-ingress@N.service` | one process, number N. All get the same sockets |
//! | `nca-ingress.service` | the switch ([`switch`]): starts process N+1, waits until it serves and tells the others to finish. Enabled, so it also starts the ingress at boot |
//!
//! So `systemctl restart nca-ingress` is a change of process that loses nothing, whoever types it.
//! A new version that does not start leaves the old process serving, and the restart fails.
//!
//! They run a copy of `nca` ([`BINARY`]): the installed one may lie where only root gets in, and the
//! ingress is not root.

use crate::ingress::client;
use crate::install::{sync_dir, systemctl, systemd_quote, write_if_changed};
use crate::{Error, Result};
use std::collections::{BTreeMap, BTreeSet};
use std::os::fd::AsRawFd;
use std::path::{Path, PathBuf};
use std::time::Duration;

const DIR: &str = "/etc/systemd/system";
/// Called `nca` like the installed one: the name says whose process it is.
const BINARY: &str = "/usr/local/libexec/nca/nca";
const SWITCH: &str = "nca-ingress.service";
const PROCESS: &str = "nca-ingress@.service";
const PORT: &str = "nca-ingress-port@.service";
/// Outside the directories the ingress may write to: root writes and trusts these.
const LOCK: &str = "/run/nca-ingress.lock";
const SERVING: &str = "/run/nca-ingress.serving";
/// Where systemd keeps the state of a service without a fixed user; `STATE_DIR` is a link to it.
const PRIVATE_STATE: &str = "/var/lib/private/nca-ingress";
/// For a process that was told to finish and does not answer.
const FINISH: Duration = Duration::from_secs(10);
/// How long a new process may be without a table while an old one serves.
const TABLE: Duration = Duration::from_secs(10);
/// The numbers go up by one. The ingress's user can make a file with any number, and it must not
/// decide what the next one is.
const AHEAD: u64 = 1_000;

/// The ports an ingress serves.
pub(super) const PORTS: [u16; 2] = [80, 443];

fn socket(port: u16) -> String {
    format!("nca-ingress-{port}.socket")
}

fn port_unit(port: u16) -> String {
    format!("nca-ingress-port@{port}.service")
}

fn process(number: u64) -> String {
    format!("nca-ingress@{number}.service")
}

/// Whether systemd runs this host.
pub(super) fn available() -> bool {
    Path::new("/run/systemd/system").is_dir()
}

/// The units' names and texts, for the copy of `nca` at `binary`.
fn texts(binary: &Path) -> Vec<(String, String)> {
    let nca = systemd_quote(binary);
    let mut units: Vec<(String, String)> = PORTS
        .into_iter()
        .map(|port| {
            let text = format!(
                "# Written by nca; `nca uninstall --purge` removes it.\n\
[Unit]\n\
Description=Port {port} of the nca ingress\n\
\n\
[Socket]\n\
ListenStream={port}\n\
BindIPv6Only=both\n\
ReusePort=yes\n\
NoDelay=yes\n\
Backlog=65535\n\
Service={}\n\
\n\
[Install]\n\
WantedBy=sockets.target\n",
                port_unit(port)
            );
            (socket(port), text)
        })
        .collect();
    let sockets = PORTS.map(socket).join(" ");
    // The processes share the sockets with everything that is given them, and `O_NONBLOCK` with
    // them: without `NonBlocking=` systemd clears it, and the process that serves then hangs in
    // its next `accept`.
    units.push((
        PORT.into(),
        "# Written by nca; `nca uninstall --purge` removes it.\n\
[Unit]\n\
Description=Port %i of the nca ingress is in use\n\
\n\
[Service]\n\
Type=oneshot\n\
RemainAfterExit=yes\n\
NonBlocking=yes\n\
ExecStart=/bin/true\n"
            .into(),
    ));
    units.push((
        SWITCH.into(),
        format!(
            "# Written by nca; `nca uninstall --purge` removes it.\n\
# Started again, it starts a new ingress process and tells the running one to finish.\n\
[Unit]\n\
Description=Nabedra Container Apps ingress\n\
Documentation=https://github.com/nabedra/container-apps\n\
Wants={sockets}\n\
After={sockets}\n\
StartLimitIntervalSec=0\n\
\n\
[Service]\n\
Type=oneshot\n\
RemainAfterExit=yes\n\
ExecStart={nca} ingress --switch\n\
\n\
[Install]\n\
WantedBy=multi-user.target\n"
        ),
    ));
    // It faces the internet: another user, no capability (systemd opens the ports), a read-only
    // host, and nothing of nca, the pods or Docker to see. The denied addresses give a cloud
    // machine's credentials to whoever asks from it.
    units.push((
        PROCESS.into(),
        format!(
            "# Written by nca; `nca uninstall --purge` removes it.\n\
[Unit]\n\
Description=Nabedra Container Apps ingress, process %i\n\
StartLimitIntervalSec=0\n\
\n\
[Service]\n\
Type=notify\n\
Sockets={sockets}\n\
NonBlocking=yes\n\
ExecStart={nca} ingress --number %i\n\
Restart=on-failure\n\
RestartSec=100ms\n\
TimeoutStartSec=30\n\
TimeoutStopSec=10\n\
WatchdogSec=60\n\
MemoryMax=75%\n\
LimitNOFILE=1048576\n\
User=nca-ingress\n\
DynamicUser=yes\n\
RuntimeDirectory=nca-ingress\n\
RuntimeDirectoryMode=0700\n\
RuntimeDirectoryPreserve=yes\n\
StateDirectory=nca-ingress\n\
StateDirectoryMode=0700\n\
CapabilityBoundingSet=\n\
NoNewPrivileges=yes\n\
ProtectSystem=strict\n\
ProtectHome=yes\n\
PrivateDevices=yes\n\
PrivateTmp=yes\n\
ProtectClock=yes\n\
ProtectHostname=yes\n\
ProtectKernelLogs=yes\n\
ProtectKernelTunables=yes\n\
ProtectKernelModules=yes\n\
ProtectControlGroups=yes\n\
ProtectProc=invisible\n\
ProcSubset=pid\n\
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX\n\
IPAddressDeny=169.254.169.254 fd00:ec2::254\n\
RestrictNamespaces=yes\n\
RestrictRealtime=yes\n\
RestrictSUIDSGID=yes\n\
LockPersonality=yes\n\
MemoryDenyWriteExecute=yes\n\
SystemCallFilter=@system-service\n\
SystemCallFilter=~@privileged @resources\n\
SystemCallArchitectures=native\n\
InaccessiblePaths=-/etc/nca -/var/lib/nca -/run/nca -/run/docker.sock -/var/lib/docker\n"
        ),
    ));
    units
}

/// Puts a copy of this program at [`BINARY`], where every user may read it. The copy has the time of
/// its original, which tells without reading either that nothing changed.
fn place_binary() -> Result<()> {
    use std::os::unix::fs::{DirBuilderExt, PermissionsExt};
    let failed = |e: std::io::Error| Error::internal(format!("{BINARY}: {e}"));
    let to = Path::new(BINARY);
    // This program itself, also when an update has already replaced its file.
    let mut from = std::fs::File::open("/proc/self/exe").map_err(failed)?;
    let ours = from.metadata().map_err(failed)?;
    let written = ours.modified().map_err(failed)?;
    if let Ok(there) = std::fs::metadata(to)
        && there.len() == ours.len()
        && there.modified().is_ok_and(|at| at == written)
        && there.permissions().mode() & 0o777 == 0o755
    {
        return Ok(());
    }
    let dir = to.parent().unwrap_or(Path::new("/"));
    std::fs::DirBuilder::new()
        .recursive(true)
        .mode(0o755)
        .create(dir)
        .map_err(failed)?;
    // The daemon's umask may have taken something away.
    std::fs::set_permissions(dir, std::fs::Permissions::from_mode(0o755)).map_err(failed)?;
    let new = dir.join(".nca.new");
    let _ = std::fs::remove_file(&new);
    let copied = (|| {
        let mut copy = std::fs::File::create_new(&new)?;
        std::io::copy(&mut from, &mut copy)?;
        copy.set_permissions(std::fs::Permissions::from_mode(0o755))?;
        copy.set_modified(written)?;
        copy.sync_all()?;
        std::fs::rename(&new, to)?;
        sync_dir(to)
    })();
    copied.map_err(|e| {
        let _ = std::fs::remove_file(&new);
        failed(e)
    })
}

/// Writes the units of this version, and the program they run.
pub(super) fn write() -> Result<()> {
    place_binary()?;
    let mut changed = false;
    for (name, text) in texts(Path::new(BINARY)) {
        changed |= write_if_changed(&Path::new(DIR).join(name), text.as_bytes(), 0o644)?;
    }
    if changed {
        systemctl(&["daemon-reload"])?;
    }
    Ok(())
}

/// What is wrong with a port, for each that could not be opened.
pub(super) type Closed = BTreeMap<u16, String>;

/// What to say when a program that shares no port with an ingress listens on `port`. Caddy, and an
/// older process of ours, share it.
pub(super) fn foreign(port: u16) -> Option<String> {
    super::ports::holder(port)
        .filter(|name| !["caddy", "nca", "systemd"].contains(&name.as_str()))
        .map(|name| taken(port, &name))
}

fn taken(port: u16, name: &str) -> String {
    format!("another program ({name}) uses port {port}")
}

fn is_active(unit: &str) -> bool {
    systemctl(&["is-active", "--quiet", unit]).is_ok()
}

/// Opens each port that is not open yet. A running process gets a port that was opened now with
/// the next [`restart`]; the second value says that it is needed.
pub(super) fn open() -> (Closed, bool) {
    let missing: Vec<u16> = PORTS
        .into_iter()
        .filter(|port| !is_active(&socket(*port)))
        .collect();
    if missing.is_empty() {
        return (Closed::new(), false);
    }
    let mut closed = Closed::new();
    let mut opened = false;
    for port in missing {
        if let Some(why) = foreign(port) {
            closed.insert(port, why);
            continue;
        }
        let _ = systemctl(&["stop", &port_unit(port)]);
        match systemctl(&["start", &socket(port)]) {
            Ok(()) => opened = true,
            Err(e) => {
                let _ = systemctl(&["reset-failed", &socket(port)]);
                let why = match super::ports::holder(port) {
                    Some(name) => taken(port, &name),
                    None => format!("port {port} can't be opened: {}", e.message),
                };
                closed.insert(port, why);
            }
        }
    }
    (closed, opened)
}

/// Runs the switch, whatever its unit was. On an error the process that served goes on.
pub(super) fn restart() -> Result<()> {
    systemctl(&["restart", SWITCH])
}

/// From now on the ingress starts with the machine.
pub(super) fn enable() -> Result<()> {
    let sockets = PORTS.map(socket);
    let link = |target: &str, unit: &str| {
        std::fs::symlink_metadata(Path::new(DIR).join(format!("{target}.target.wants/{unit}")))
            .is_ok()
    };
    if link("multi-user", SWITCH) && sockets.iter().all(|unit| link("sockets", unit)) {
        return Ok(());
    }
    let mut args = vec!["enable", "--quiet", SWITCH];
    args.extend(sockets.iter().map(String::as_str));
    systemctl(&args)?;
    // The links must be there after a power loss: Caddy is not started any more.
    sync_dir(&Path::new(DIR).join("sockets.target.wants").join("x"))?;
    sync_dir(&Path::new(DIR).join("multi-user.target.wants").join("x"))?;
    Ok(())
}

/// Ends the process that should serve and does not, at once, and closes the ports.
pub(super) fn kill() {
    let sockets = PORTS.map(socket);
    let mut args = vec!["stop"];
    args.extend(sockets.iter().map(String::as_str));
    let _ = systemctl(&args);
    // Without a stop first systemd would start it again.
    end_newest(true);
}

/// Ends the process that should serve and does not. systemd starts it again on the same ports.
pub(super) fn kill_newest() {
    end_newest(false);
}

fn end_newest(stop: bool) {
    let newest = client::processes()
        .unwrap_or_default()
        .last()
        .copied()
        .unwrap_or_default();
    // It may have ended before it had a socket: then only systemd knows its number.
    for number in BTreeSet::from([newest, serving()]) {
        let unit = process(number);
        if stop {
            let _ = systemctl(&["stop", "--no-block", &unit]);
        }
        let _ = systemctl(&["kill", "-s", "KILL", &unit]);
    }
}

/// Closes the ports and lets every process finish what it has. Nothing starts with the machine, and
/// the last table and its keys are gone from the disk: who finishes has them in memory.
pub(super) async fn close() {
    let done = tokio::task::spawn_blocking(|| {
        let sockets = PORTS.map(socket);
        let mut args = vec!["disable", "--quiet", "--now", SWITCH];
        args.extend(sockets.iter().map(String::as_str));
        systemctl(&args)
    })
    .await;
    if let Ok(Err(e)) = done {
        tracing::debug!(error = %e, "closing the ingress's ports");
    }
    let _ =
        tokio::task::spawn_blocking(|| systemctl(&["stop", "nca-ingress-port@*.service"])).await;
    let every = client::processes().unwrap_or_default().into_iter();
    futures_util::future::join_all(every.map(finish)).await;
    let _ = tokio::task::spawn_blocking(remove_state).await;
}

/// Ends every process now.
pub(super) fn stop() {
    let sockets = PORTS.map(socket);
    let mut args = vec![
        "stop",
        SWITCH,
        "nca-ingress@*.service",
        "nca-ingress-port@*.service",
    ];
    args.extend(sockets.iter().map(String::as_str));
    let _ = systemctl(&args);
    let _ = systemctl(&["reset-failed", "nca-ingress@*.service"]);
}

/// Everything the ingress has on this host, its last table and certificates included. What was
/// removed.
pub(crate) fn remove() -> Vec<String> {
    let mut removed = Vec::new();
    let names: Vec<String> = texts(Path::new("nca"))
        .into_iter()
        .map(|(n, _)| n)
        .collect();
    let files: Vec<PathBuf> = names.iter().map(|n| Path::new(DIR).join(n)).collect();
    if files.iter().any(|f| f.exists()) {
        let sockets = PORTS.map(socket);
        let mut args = vec!["disable", "--quiet", SWITCH];
        args.extend(sockets.iter().map(String::as_str));
        let _ = systemctl(&args);
        stop();
        for file in files {
            if std::fs::remove_file(&file).is_ok() {
                removed.push(format!("unit {}", file.display()));
            }
        }
        let _ = systemctl(&["daemon-reload"]);
    }
    let _ = std::fs::remove_file(LOCK);
    let _ = std::fs::remove_file(SERVING);
    let _ = std::fs::remove_dir_all(crate::ingress::protocol::RUN_DIR);
    if std::fs::remove_file(BINARY).is_ok() {
        removed.push(format!("file {BINARY}"));
        // Only if nothing else is in it.
        let _ = Path::new(BINARY).parent().map(std::fs::remove_dir);
    }
    if remove_state() {
        removed.push(format!("directory {}", crate::ingress::protocol::STATE_DIR));
    }
    removed
}

/// The last table and the certificates with their keys. Whether there were any.
fn remove_state() -> bool {
    // With systemd the first is a link to the second.
    let state = Path::new(crate::ingress::protocol::STATE_DIR);
    let gone = match std::fs::symlink_metadata(state) {
        Ok(m) if m.file_type().is_symlink() => std::fs::remove_file(state).is_ok(),
        Ok(_) => std::fs::remove_dir_all(state).is_ok(),
        Err(_) => false,
    };
    std::fs::remove_dir_all(PRIVATE_STATE).is_ok() || gone
}

// ───────────────────────────── nca ingress --switch ─────────────────────────────

fn serving() -> u64 {
    std::fs::read_to_string(SERVING)
        .ok()
        .and_then(|n| n.trim().parse().ok())
        .unwrap_or(0)
}

/// Whether a newer process serves: systemd starts one again that ended while it finished, and it
/// has nothing left to do.
pub(crate) fn is_over(number: u64) -> bool {
    number < serving()
}

/// `nca ingress --switch`: the next process serves, then the others finish.
pub(crate) async fn switch() -> Result<()> {
    crate::install::require_root()?;
    let lock = std::fs::File::create(LOCK).map_err(|e| Error::internal(format!("{LOCK}: {e}")))?;
    // SAFETY: the descriptor is open for as long as `lock`.
    if unsafe { libc::flock(lock.as_raw_fd(), libc::LOCK_EX) } != 0 {
        return Err(std::io::Error::last_os_error().into());
    }
    let last = serving();
    let (running, forged): (BTreeSet<u64>, BTreeSet<u64>) = client::processes()
        .unwrap_or_default()
        .into_iter()
        .partition(|number| *number <= last.saturating_add(AHEAD));
    for number in forged {
        tracing::warn!(
            number,
            "removing a socket that no ingress process was given"
        );
        let _ = std::fs::remove_file(crate::ingress::protocol::control_socket(number));
    }
    let next = last
        .max(running.last().copied().unwrap_or(0))
        .checked_add(1)
        .ok_or_else(|| Error::internal(format!("{SERVING}: no number is left")))?;
    // Before the new one starts: it removes what a dead one left.
    let mut table = false;
    for number in &running {
        table |= client::hello(*number)
            .await
            .is_ok_and(|hello| hello.table.is_some());
    }
    let unit = process(next);
    if let Err(e) = systemctl(&["start", &unit]) {
        let _ = systemctl(&["stop", &unit]);
        let _ = systemctl(&["reset-failed", &unit]);
        return Err(Error::unavailable(format!(
            "the new ingress process does not start (journalctl -u {unit}): {}",
            e.message
        )));
    }
    // It accepts nobody until it has a table, from the disk or from the daemon.
    if table && !has_table(next).await {
        let _ = systemctl(&["stop", &unit]);
        return Err(Error::unavailable(
            "the new ingress process has no routes, and the daemon gave it none",
        ));
    }
    // A short file on tmpfs: written beside and renamed, so nobody reads half a number.
    let new = format!("{SERVING}.new");
    std::fs::write(&new, format!("{next}\n"))?;
    std::fs::rename(&new, SERVING)?;
    for number in running {
        finish(number).await;
    }
    Ok(())
}

async fn has_table(number: u64) -> bool {
    let end = tokio::time::Instant::now() + TABLE;
    loop {
        let hello = client::hello(number).await;
        if hello.is_ok_and(|hello| hello.table.is_some()) {
            return true;
        }
        if tokio::time::Instant::now() >= end {
            return false;
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
}

/// Tells a process to finish. One that doesn't answer would go on taking connections: it ends.
async fn finish(number: u64) {
    match tokio::time::timeout(FINISH, client::finish(number)).await {
        Ok(Ok(())) => {}
        answer => {
            let unit = process(number);
            if tokio::task::spawn_blocking(move || {
                is_active(&unit) && systemctl(&["stop", "--no-block", &unit]).is_ok()
            })
            .await
            .unwrap_or(false)
            {
                tracing::warn!(
                    number,
                    ?answer,
                    "an ingress process did not finish; stopped"
                );
            }
        }
    }
}
