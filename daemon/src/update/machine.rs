//! How one machine moves to a release, and how it goes back.
//!
//! Beside the installed binary (`/usr/local/bin/nca`, the path this daemon was started from):
//!
//! - `.nca.new`: the downloaded binary, complete only once its hash was checked.
//! - `.nca.previous`: a copy of the binary that ran when the move started. The guard runs from it
//!   and puts it back.
//!
//! In `<data_dir>/update/`, each written whole with a rename:
//!
//! - `pending.json` ([`Swap`]): a move is past its download and not confirmed yet.
//! - `rollback.json`: the guard decided to go back and is not done yet. It is `pending.json`
//!   renamed, so exactly one of the new daemon (which removes `pending.json`) and the guard
//!   (which renames it) wins.
//! - `refused.json` ([`Failure`]): the new daemon can't go on here (its ingress does not start). It
//!   does not confirm, and the guard goes back at once.
//! - `failed.json` ([`Failure`]): the last attempt that failed here. It is reported until the
//!   cluster recorded it, and the attempt is never made a second time.
//!
//! # What a stop at each point leaves, and what the next start does (VUPD-005)
//!
//! The installed path is only ever changed by a rename of a complete, synced file, so it holds
//! the old or the new binary at every point.
//!
//! | Stop | On disk | Next start |
//! |---|---|---|
//! | (a), (e) during the download | old binary, part of `.nca.new` | The old daemon. The cluster still names this machine as the one that moves: it downloads again. |
//! | (b) after the download, before the swap | old binary, all of `.nca.new`; `pending.json` and a running guard when it stopped late | The old daemon. `pending.json` names another version than its own, so the swap never happened: it removes the file (the guard then ends) and moves again, with the download it has. |
//! | (c) between the swap and the restart | new binary, `pending.json`, guard running | The new daemon (systemd starts the installed path). It confirms like after an ordinary restart. |
//! | (d) during the new version's first start | as (c) | The same: one end is not enough to go back. The guard counts it, and its time goes on. |
//! | the new daemon's third end before it confirmed (`MAX_ENDS`), whatever ended it: an exit at start, a crash, a `kill -9` by a person or a test | as (c) | The guard goes back at once. The old daemon starts and reports why. |
//! | the new binary can't be executed at all | as (c) | The same, after the first try. |
//! | after the new daemon confirmed | new binary, no `pending.json` | The new daemon. It reports its version again until a controller took it. |
//! | the guard, while it goes back | `rollback.json`, old or new binary | The guard's unit starts again (by systemd, or at boot) and does all of it again: every step can be repeated. |
//! | the whole machine, after the swap | as (c) | Both units start at boot; the guard counts its time from there. |

use super::release::{Asset, Release};
use super::{SignedRelease, ViewUpdate};
use crate::install::sync_dir;
use crate::machine::MachineContext;
use crate::{Error, Result, VERSION};
use serde::{Deserialize, Serialize};
use std::io::Write;
use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::process::Command;
use std::time::{Duration, Instant};

/// How long the new daemon has to become an active member before the guard puts the previous
/// binary back, counted from the end of the previous daemon.
pub const GUARD_TIMEOUT: Duration = Duration::from_secs(2 * 60);
/// The guard doesn't wait that long for a new daemon that ended this often before it confirmed.
/// One end is not enough: a daemon killed during its first start comes up at the next.
const MAX_ENDS: u32 = 3;
/// systemd's exit status for a program that it could not execute (`EXIT_EXEC`).
const CANNOT_EXECUTE: i32 = 203;
/// The guard's own systemd unit: it does not live or die with the daemon's.
pub const GUARD_UNIT: &str = "nca-update-guard.service";
pub const GUARD_UNIT_PATH: &str = "/etc/systemd/system/nca-update-guard.service";

/// How often the agent looks again while it waits for something.
const AGAIN: Duration = Duration::from_secs(1);
/// How often the guard looks at the daemon's unit: several times within the unit's
/// `RestartSec`, so that it sees the end of every run.
const LOOK: Duration = Duration::from_millis(500);
/// How long the leader that is about to restart tries to hand the lead over first.
const HAND_OVER: Duration = Duration::from_secs(10);
/// systemd ends the old daemon after `TimeoutStopSec` (90 s) at the latest.
const RESTART_TIMEOUT: Duration = Duration::from_secs(120);

/// `pending.json`: this machine is moving from `from` to `to`.
#[derive(Clone, Debug, Serialize, Deserialize)]
struct Swap {
    attempt: u64,
    from: String,
    to: String,
    binary: PathBuf,
    /// The daemon that made the swap; the guard's time starts when it is gone.
    pid: u32,
    pid_started: u64,
}

/// `failed.json`.
#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Failure {
    pub attempt: u64,
    pub version: String,
    pub reason: String,
}

/// The files of a move.
#[derive(Clone, Debug)]
struct Files {
    dir: PathBuf,
}

impl Files {
    fn new(data_dir: &Path) -> Files {
        Files {
            dir: data_dir.join("update"),
        }
    }
    fn pending(&self) -> PathBuf {
        self.dir.join("pending.json")
    }
    fn rollback(&self) -> PathBuf {
        self.dir.join("rollback.json")
    }
    fn refused(&self) -> PathBuf {
        self.dir.join("refused.json")
    }
    fn failed(&self) -> PathBuf {
        self.dir.join("failed.json")
    }
}

fn beside(binary: &Path, suffix: &str) -> PathBuf {
    let name = binary.file_name().unwrap_or_default().to_string_lossy();
    binary.with_file_name(format!(".{name}.{suffix}"))
}

fn new_binary(binary: &Path) -> PathBuf {
    beside(binary, "new")
}

fn previous_binary(binary: &Path) -> PathBuf {
    beside(binary, "previous")
}

fn cannot(what: &str, path: &Path) -> impl FnOnce(std::io::Error) -> String {
    let at = format!("cannot {what} {}", path.display());
    move |e| format!("{at}: {e}")
}

fn read<T: serde::de::DeserializeOwned>(path: &Path) -> Option<T> {
    serde_json::from_slice(&std::fs::read(path).ok()?).ok()
}

/// Replaces `path` with `content` in one step: a stop leaves the old file or the new one.
fn replace(path: &Path, content: &[u8], mode: u32) -> std::io::Result<()> {
    let tmp = beside(path, "tmp");
    let _ = std::fs::remove_file(&tmp);
    let mut f = std::fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(mode)
        .open(&tmp)?;
    f.write_all(content)?;
    f.set_permissions(std::fs::Permissions::from_mode(mode))?;
    f.sync_all()?;
    drop(f);
    std::fs::rename(&tmp, path)?;
    sync_dir(path)
}

fn write_json<T: Serialize>(path: &Path, value: &T) -> std::result::Result<(), String> {
    let body = serde_json::to_vec(value).map_err(|e| e.to_string())?;
    if let Some(dir) = path.parent() {
        std::fs::create_dir_all(dir).map_err(cannot("create", dir))?;
    }
    replace(path, &body, 0o600).map_err(cannot("write", path))
}

/// Removes `path`; whether it was there.
fn remove(path: &Path) -> std::io::Result<bool> {
    match std::fs::remove_file(path) {
        Ok(()) => sync_dir(path).map(|()| true),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(false),
        Err(e) => Err(e),
    }
}

/// The path this daemon was started from. Taken once, at the start: after a swap the kernel
/// names the replaced file.
pub fn installed_binary() -> Option<&'static PathBuf> {
    static BINARY: std::sync::OnceLock<Option<PathBuf>> = std::sync::OnceLock::new();
    BINARY
        .get_or_init(|| std::env::current_exe().ok().filter(|p| p.is_file()))
        .as_ref()
}

/// Start time of a process in clock ticks since boot: with the pid, names one process.
fn process_started(pid: u32) -> Option<u64> {
    let stat = std::fs::read_to_string(format!("/proc/{pid}/stat")).ok()?;
    // Field 22; the command in field 2 may hold spaces and ends at the last ')'.
    stat.rsplit_once(')')?
        .1
        .split_whitespace()
        .nth(19)?
        .parse()
        .ok()
}

fn systemctl(args: &[&str]) -> std::result::Result<String, String> {
    let out = Command::new("systemctl")
        .args(args)
        .output()
        .map_err(|e| format!("systemctl could not run: {e}"))?;
    if out.status.success() {
        Ok(String::from_utf8_lossy(&out.stdout).into_owned())
    } else {
        Err(format!(
            "systemctl {} failed: {}",
            args.join(" "),
            String::from_utf8_lossy(&out.stderr).trim()
        ))
    }
}

/// What systemd says about the daemon's unit.
#[derive(Clone, Debug, Default)]
struct Unit {
    /// 0: no process now.
    pid: u32,
    active: String,
    /// The latest process, also after its end: `ExecMainPID` and when it started. 0: none yet.
    run: (u32, u64),
    /// `ExecMainCode`: 0 still runs, 1 exited, 2 and 3 ended by a signal.
    code: i32,
    status: i32,
}

impl Unit {
    fn read() -> Unit {
        let mut unit = Unit::default();
        let shown = systemctl(&[
            "show",
            crate::install::UNIT_NAME,
            "--property=MainPID,ActiveState,ExecMainPID,ExecMainStartTimestampMonotonic,\
             ExecMainCode,ExecMainStatus",
        ])
        .unwrap_or_default();
        for (key, value) in shown.lines().filter_map(|l| l.split_once('=')) {
            match key {
                "MainPID" => unit.pid = value.parse().unwrap_or(0),
                "ActiveState" => unit.active = value.to_string(),
                "ExecMainPID" => unit.run.0 = value.parse().unwrap_or(0),
                "ExecMainStartTimestampMonotonic" => unit.run.1 = value.parse().unwrap_or(0),
                "ExecMainCode" => unit.code = value.parse().unwrap_or(0),
                "ExecMainStatus" => unit.status = value.parse().unwrap_or(0),
                _ => {}
            }
        }
        unit
    }
}

// ───────────────────────────── the move ─────────────────────────────

/// A pause point of the fault-injection build: while `<data_dir>/update/pause-<point>`
/// exists, the move waits here. `<data_dir>/update/paused-<point>` says that it does.
#[cfg(feature = "integration-faults")]
async fn pause(files: &Files, point: &str) {
    let hold = files.dir.join(format!("pause-{point}"));
    let held = files.dir.join(format!("paused-{point}"));
    if hold.exists() {
        tracing::warn!(point, "update paused by a fault-injection point");
        let _ = std::fs::write(&held, b"");
        while hold.exists() {
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
        let _ = std::fs::remove_file(&held);
    }
}

#[cfg(not(feature = "integration-faults"))]
async fn pause(_files: &Files, _point: &str) {}

async fn blocking<T: Send + 'static>(
    f: impl FnOnce() -> std::result::Result<T, String> + Send + 'static,
) -> std::result::Result<T, String> {
    tokio::task::spawn_blocking(f)
        .await
        .map_err(|e| format!("the update step stopped: {e}"))?
}

/// Whether `path` already holds the whole asset (a stop after the download).
fn holds(path: &Path, asset: &Asset) -> bool {
    let whole = std::fs::metadata(path).is_ok_and(|m| m.is_file() && m.len() == asset.size);
    whole
        && std::fs::read(path).is_ok_and(|b| {
            hex::encode(aws_lc_rs::digest::digest(&aws_lc_rs::digest::SHA256, &b).as_ref())
                == asset.sha256
        })
}

/// Everything up to the restart. An error leaves the machine on its version.
async fn move_to(
    ctx: &MachineContext,
    raft: &crate::raft::RaftHandle,
    attempt: u64,
    signed: &SignedRelease,
) -> std::result::Result<(), String> {
    // Never trust what the cluster stored: this machine checks the release itself.
    let release = signed.verify()?;
    release.accepts(VERSION)?;
    let asset = release
        .asset(&crate::machine::facts::host_architecture())?
        .clone();
    let binary = installed_binary()
        .ok_or("the path of the installed nca could not be read")?
        .clone();
    let me = std::process::id();
    let started = process_started(me).ok_or("the daemon's own process could not be read")?;
    if blocking(|| Ok(Unit::read().pid)).await? != me {
        return Err(format!(
            "this daemon is not run by the systemd unit {}, so nothing could restart it or put \
             the old version back",
            crate::install::UNIT_NAME
        ));
    }
    let files = Files::new(&ctx.cfg.data_dir);
    let new = new_binary(&binary);

    let have = {
        let (new, asset) = (new.clone(), asset.clone());
        blocking(move || Ok(holds(&new, &asset))).await?
    };
    if have {
        let mode = std::fs::Permissions::from_mode(0o755);
        std::fs::set_permissions(&new, mode).map_err(cannot("write", &new))?;
    } else {
        tracing::info!(version = %release.version, source = %signed.source, "downloading the update");
        super::source::Source::new(&ctx.cfg, &signed.source)
            .download(&release.version, &asset, &new)
            .await?;
    }
    if granted(ctx) != Some(attempt) {
        return Err("the cluster gave up on this move while the release was downloaded".into());
    }

    let swap = Swap {
        attempt,
        from: VERSION.to_string(),
        to: release.version.clone(),
        binary: binary.clone(),
        pid: me,
        pid_started: started,
    };
    {
        let (files, swap) = (files.clone(), swap.clone());
        blocking(move || prepare(&files, &swap)).await?;
    }
    pause(&files, "before-swap").await;
    hand_over(raft).await;
    let swapped = {
        let (new, binary) = (new.clone(), binary.clone());
        blocking(move || {
            // Also a whole download that an earlier try did not get to sync.
            std::fs::File::open(&new)
                .and_then(|f| f.sync_all())
                .and_then(|()| std::fs::rename(&new, &binary))
                .map_err(cannot("replace", &binary))?;
            sync_dir(&binary).map_err(cannot("replace", &binary))
        })
        .await
    };
    if let Err(e) = swapped {
        undo(&files, &swap);
        return Err(e);
    }
    pause(&files, "before-restart").await;
    tracing::info!(from = VERSION, to = %release.version, "restarting on the new version");
    let restarted =
        blocking(|| systemctl(&["restart", "--no-block", crate::install::UNIT_NAME]).map(drop))
            .await;
    if let Err(e) = restarted {
        undo(&files, &swap);
        return Err(e);
    }
    // The restart ends this task with the daemon.
    tokio::time::sleep(RESTART_TIMEOUT).await;
    undo(&files, &swap);
    Err("systemd did not restart the daemon".into())
}

/// Keeps the running binary, writes the journal and starts the guard, in this order: the
/// guard runs from the kept binary and needs the journal.
fn prepare(files: &Files, swap: &Swap) -> std::result::Result<(), String> {
    let previous = previous_binary(&swap.binary);
    // The program this process runs, not what the path holds: it is known to work.
    let running = std::fs::read("/proc/self/exe").map_err(cannot("read", &swap.binary))?;
    replace(&previous, &running, 0o755).map_err(cannot("write", &previous))?;
    drop(running);
    remove(&files.refused()).map_err(cannot("remove", &files.refused()))?;
    write_json(&files.pending(), swap)?;
    let guard = || -> std::result::Result<(), String> {
        let unit = guard_unit(&previous, files);
        let path = Path::new(GUARD_UNIT_PATH);
        if std::fs::read(path).ok().as_deref() != Some(unit.as_bytes()) {
            replace(path, unit.as_bytes(), 0o644).map_err(cannot("write", path))?;
            systemctl(&["daemon-reload"])?;
        }
        systemctl(&["enable", GUARD_UNIT])?;
        // Its link, before the swap: at the next boot only the guard can take the swap back.
        let _ = sync_dir(
            &path
                .with_file_name("multi-user.target.wants")
                .join(GUARD_UNIT),
        );
        // `restart`: a guard of an earlier attempt may be about to end.
        systemctl(&["restart", GUARD_UNIT]).map(drop)
    };
    guard().map_err(|e| {
        let _ = remove(&files.pending());
        format!("the guard that would put the old version back could not start: {e}")
    })
}

/// The previous binary goes back and the guard ends, in the daemon that made the swap.
fn undo(files: &Files, swap: &Swap) {
    if let Err(e) = restore(&swap.binary) {
        // The guard is still there and does it.
        tracing::error!("{e}");
        return;
    }
    let _ = remove(&files.pending());
}

fn restore(binary: &Path) -> std::result::Result<(), String> {
    let previous = previous_binary(binary);
    let old = std::fs::read(&previous).map_err(cannot("read", &previous))?;
    replace(binary, &old, 0o755).map_err(cannot("replace", binary))
}

/// A leader that restarts would stop every write until an election ends; it hands the lead
/// to a caught-up voter first. The cluster moves its leader last, so this is for a machine
/// that became the leader while it moved.
async fn hand_over(raft: &crate::raft::RaftHandle) {
    let deadline = tokio::time::Instant::now() + HAND_OVER;
    while raft.leader().is_some_and(|l| l.is_self) && tokio::time::Instant::now() < deadline {
        let me = raft.me();
        let to = raft
            .membership()
            .voters
            .into_iter()
            .find(|v| *v != me && raft.is_caught_up(*v));
        let Some(to) = to else { return };
        if let Err(e) = raft.transfer_leader(to).await {
            tracing::warn!(%to, error = %e, "handing the lead over before the restart failed");
        }
        tokio::time::sleep(Duration::from_millis(200)).await;
    }
}

// ───────────────────────────── the agent ─────────────────────────────

fn section(ctx: &MachineContext) -> Option<ViewUpdate> {
    ViewUpdate::of(ctx.view.current().as_deref()?)
}

/// The attempt the cluster gave this machine, if any.
fn granted(ctx: &MachineContext) -> Option<u64> {
    section(ctx)?.go.map(|g| g.attempt)
}

/// Runs on every enrolled machine: confirms this version after a start, reports it, and
/// moves this machine when the cluster says it is its turn.
pub async fn agent(
    ctx: MachineContext,
    raft: crate::raft::RaftHandle,
    state: crate::state::StateReader,
    mut shutdown: tokio::sync::watch::Receiver<bool>,
) {
    tokio::select! {
        _ = shutdown.changed() => {}
        _ = run(&ctx, &raft) => {}
        _ = accept(&ctx, &raft, &state) => {}
    }
}

/// Keeps the accepted peer versions those of the update, for as long as the daemon runs.
async fn accept(
    ctx: &MachineContext,
    raft: &crate::raft::RaftHandle,
    state: &crate::state::StateReader,
) {
    let mut views = ctx.view.subscribe();
    loop {
        views.borrow_and_update();
        let m = raft.membership();
        let member = m.voters.contains(&ctx.me) || m.learners.contains(&ctx.me);
        super::accept(&ctx.view, member.then_some(state));
        let _ = tokio::time::timeout(AGAIN, views.changed()).await;
    }
}

async fn run(ctx: &MachineContext, raft: &crate::raft::RaftHandle) {
    let files = Files::new(&ctx.cfg.data_dir);
    let pending: Option<Swap> = read(&files.pending());
    if let Some(swap) = pending.as_ref().filter(|s| s.to != VERSION) {
        // Stopped between the journal and the swap: this is still the old binary.
        tracing::info!(to = %swap.to, "the update stopped before the new version was installed");
        if let Err(e) = remove(&files.pending()) {
            tracing::warn!(error = %e, "cannot remove the update journal");
        }
    }
    // An active member: a controller answered this run of the daemon, and a machine of the
    // Raft group has applied everything a majority committed.
    loop {
        let m = raft.membership();
        let member = m.voters.contains(&ctx.me) || m.learners.contains(&ctx.me);
        if ctx.view.confirmed() && (!member || raft.read_barrier().await.is_ok()) {
            break;
        }
        tokio::time::sleep(Duration::from_millis(250)).await;
    }
    if let Some(swap) = pending.filter(|s| s.to == VERSION) {
        // The old ingress serves until the new one does, so nothing was lost yet.
        if let Err(e) = ctx.proxy.become_current().await {
            tracing::error!(error = %e, "the ingress of this version does not start; the guard puts the old version back");
            let refused = Failure {
                attempt: swap.attempt,
                version: VERSION.into(),
                reason: e.message,
            };
            if let Err(e) = write_json(&files.refused(), &refused) {
                tracing::error!("{e}");
            }
            return std::future::pending().await;
        }
        match remove(&files.pending()) {
            Ok(true) => {
                tracing::info!(from = %swap.from, to = VERSION, "this machine runs the new version");
                let _ = remove(&previous_binary(&swap.binary));
                let _ = remove(&new_binary(&swap.binary));
            }
            // The guard was faster and is about to stop this daemon.
            Ok(false) => return std::future::pending().await,
            Err(e) => {
                // Nothing may claim the new version while the guard could still undo it.
                tracing::error!(error = %e, "cannot remove the update journal; the guard puts the old version back");
                return std::future::pending().await;
            }
        }
    }
    let version = Report {
        version: VERSION.into(),
        failed: None,
    };
    while !report(ctx, &version).await {
        tokio::time::sleep(AGAIN).await;
    }

    let mut views = ctx.view.subscribe();
    let mut last: Option<Failure> = read(&files.failed());
    loop {
        views.borrow_and_update();
        let turn = section(ctx)
            .filter(|s| s.version != VERSION)
            .and_then(|s| s.go);
        // While the guard goes back, it owns the files.
        if let Some(go) = turn.filter(|_| !files.rollback().exists()) {
            if last.as_ref().is_none_or(|f| f.attempt != go.attempt) {
                if let Err(reason) = move_to(ctx, raft, go.attempt, &go.release).await {
                    tracing::warn!(
                        attempt = go.attempt,
                        "this machine could not be updated: {reason}"
                    );
                    let failure = Failure {
                        attempt: go.attempt,
                        version: section(ctx).map(|s| s.version).unwrap_or_default(),
                        reason,
                    };
                    if let Err(e) = write_json(&files.failed(), &failure) {
                        tracing::warn!("{e}");
                    }
                    last = Some(failure);
                }
            }
            if let Some(f) = last.as_ref().filter(|f| f.attempt == go.attempt) {
                let failed = Report {
                    version: VERSION.into(),
                    failed: Some(f.clone()),
                };
                report(ctx, &failed).await;
            }
        }
        let _ = tokio::time::timeout(5 * AGAIN, views.changed()).await;
    }
}

/// `POST /peer/v1/update`: what a machine tells the cluster about itself.
#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Report {
    /// The version it runs, as an active member.
    pub version: String,
    /// The attempt that failed here.
    #[serde(default)]
    pub failed: Option<Failure>,
}

/// Whether a controller took the report.
async fn report(ctx: &MachineContext, report: &Report) -> bool {
    let body = serde_json::json!(report);
    for addr in crate::machine::voters(ctx) {
        let client = crate::machine::peer_client(ctx, addr);
        let sent =
            client.request::<serde_json::Value>("POST", super::REPORT_PATH, Some(&body), &[]);
        let timeout = ctx.cfg.propose_timeout + Duration::from_secs(5);
        match tokio::time::timeout(timeout, sent).await {
            Ok(Ok(_)) => return true,
            Ok(Err(e)) => tracing::debug!(voter = %addr, error = %e, "update report failed"),
            Err(_) => tracing::debug!(voter = %addr, "update report timed out"),
        }
    }
    false
}

// ───────────────────────────── the guard ─────────────────────────────

fn guard_unit(previous: &Path, files: &Files) -> String {
    let quote = crate::install::systemd_quote;
    let condition = |p: PathBuf| p.to_string_lossy().replace('%', "%%");
    format!(
        "# Written by nca when it updates itself; `nca uninstall` removes it.\n\
[Unit]\n\
Description=Puts the previous nca back when an update does not come up\n\
After={unit}\n\
ConditionPathExists=|{pending}\n\
ConditionPathExists=|{rollback}\n\
StartLimitIntervalSec=0\n\
\n\
[Service]\n\
Type=exec\n\
ExecStart={bin} update-guard --data-dir {data}\n\
Restart=on-failure\n\
RestartSec=5\n\
\n\
[Install]\n\
WantedBy=multi-user.target\n",
        unit = crate::install::UNIT_NAME,
        pending = condition(files.pending()),
        rollback = condition(files.rollback()),
        bin = quote(previous),
        data = quote(files.dir.parent().unwrap_or(Path::new("/"))),
    )
}

/// `nca update-guard`, run from `.nca.previous` by [`GUARD_UNIT`]: waits for the new daemon to
/// remove `pending.json` and puts the previous binary back when it does not, or as soon as it
/// is clear that it can't. It needs nothing from the new binary and nothing from the cluster.
pub fn guard(data_dir: &Path) -> Result<()> {
    let files = Files::new(data_dir);
    let fail = |swap: &Swap, reason: String| {
        let failure = Failure {
            attempt: swap.attempt,
            version: swap.to.clone(),
            reason,
        };
        write_json(&files.failed(), &failure).map_err(Error::internal)
    };
    if !files.rollback().exists() {
        let Some(swap) = read::<Swap>(&files.pending()) else {
            return Ok(());
        };
        let Some(reason) = watch(&files, &swap) else {
            return Ok(());
        };
        // From here the new daemon can't confirm any more.
        match std::fs::rename(files.pending(), files.rollback()) {
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(()),
            r => r.and_then(|()| sync_dir(&files.rollback()))?,
        }
        fail(&swap, reason)?;
    }
    let swap: Swap = read(&files.rollback())
        .ok_or_else(|| Error::internal("the update journal cannot be read"))?;
    // Stopped before the reason was written: without it the old daemon would try again.
    let told = read::<Failure>(&files.failed()).is_some_and(|f| f.attempt == swap.attempt);
    if !told {
        let reason = format!(
            "nca {} was not an active member of the cluster in time; nca {} was put back",
            swap.to, swap.from
        );
        fail(&swap, reason)?;
    }
    go_back(&files, &swap).map_err(Error::internal)
}

/// Waits until the swap is confirmed (`None`), or the new daemon can't run or its time is up
/// (the reason).
fn watch(files: &Files, swap: &Swap) -> Option<String> {
    let mut deadline = Instant::now() + GUARD_TIMEOUT;
    // The new daemon's latest run, and whether its end was counted.
    let mut run = (0, 0);
    let mut counted = true;
    let mut ends = 0u32;
    let unseen = "with a status that was not seen";
    let mut how = unseen.to_string();
    let what = loop {
        std::thread::sleep(LOOK);
        match read::<Swap>(&files.pending()) {
            Some(now) if now.attempt == swap.attempt => {}
            _ => return None,
        }
        let unit = Unit::read();
        if unit.pid == swap.pid && process_started(unit.pid) == Some(swap.pid_started) {
            // The old daemon has not swapped yet or is still stopping.
            deadline = Instant::now() + GUARD_TIMEOUT;
            continue;
        }
        if let Some(refused) = read::<Failure>(&files.refused())
            && refused.attempt == swap.attempt
        {
            break format!("could not go on: {}", refused.reason);
        }
        // The end of the old daemon is not one of the new version's.
        if unit.run.0 != 0 && unit.run.0 != swap.pid {
            if unit.run != run {
                if !counted {
                    // The run before ended between two looks.
                    ends += 1;
                    how = unseen.to_string();
                }
                (run, counted) = (unit.run, false);
            }
            if unit.code != 0 && !counted {
                ends += 1;
                counted = true;
                how = match unit.code {
                    1 => format!("with status {}", unit.status),
                    _ => format!("on signal {}", unit.status),
                };
                if (unit.code, unit.status) == (1, CANNOT_EXECUTE) {
                    break "did not start: this machine cannot execute it".to_string();
                }
            }
            if ends >= MAX_ENDS {
                break format!("did not start: it exited {ends} times, the last time {how}");
            }
        }
        if Instant::now() >= deadline {
            let minutes = GUARD_TIMEOUT.as_secs() / 60;
            break match (unit.pid, ends) {
                (0, 0) => format!("did not start within {minutes} minutes"),
                (0, _) => format!("did not start within {minutes} minutes: it exited {how}"),
                _ => format!(
                    "started but was not an active member of the cluster within {minutes} minutes"
                ),
            };
        }
    };
    Some(format!(
        "nca {} {what}; nca {} was put back",
        swap.to, swap.from
    ))
}

/// Puts the previous binary back and runs it. Every step can be repeated.
fn go_back(files: &Files, swap: &Swap) -> std::result::Result<(), String> {
    restore(&swap.binary)?;
    let unit = Unit::read();
    // Stopped by an operator: the old binary is in place for the next start.
    if unit.active != "inactive" {
        let _ = systemctl(&["reset-failed", crate::install::UNIT_NAME]);
        systemctl(&["restart", "--no-block", crate::install::UNIT_NAME])?;
        // A new daemon that hangs may not even stop; systemd would wait 90 s for it.
        let started = process_started(unit.pid);
        let deadline = Instant::now() + Duration::from_secs(10);
        while unit.pid != 0 && started.is_some() && process_started(unit.pid) == started {
            if Instant::now() >= deadline {
                // SAFETY: kill has no memory effects; the pid was just checked to be the unit's.
                unsafe { libc::kill(unit.pid as libc::pid_t, libc::SIGKILL) };
                break;
            }
            std::thread::sleep(Duration::from_millis(200));
        }
    }
    remove(&files.rollback()).map_err(cannot("remove", &files.rollback()))?;
    Ok(())
}

/// Removes what updates left on this host (`nca uninstall`); names what was removed.
pub fn uninstall(data_dir: &Path, binary: &Path) -> Vec<String> {
    let mut removed = Vec::new();
    let unit = Path::new(GUARD_UNIT_PATH);
    if unit.exists() {
        let _ = systemctl(&["disable", "--now", GUARD_UNIT]);
        if remove(unit).unwrap_or(false) {
            removed.push(format!("unit {GUARD_UNIT_PATH}"));
        }
        let _ = systemctl(&["daemon-reload"]);
    }
    for file in [new_binary(binary), previous_binary(binary)] {
        if remove(&file).unwrap_or(false) {
            removed.push(format!("file {}", file.display()));
        }
    }
    let _ = crate::install::delete_dir(&Files::new(data_dir).dir);
    removed
}

impl SignedRelease {
    /// Checks the signature with this binary's own keys.
    pub fn verify(&self) -> std::result::Result<Release, String> {
        Release::verified(self.manifest.as_bytes(), self.signature.as_bytes())
    }
}
