//! The meter reads the engine's own cgroup. The idle clock is monotonic and
//! includes open relay sessions. On a busy machine a single reading of an
//! idle guest can exceed 5% of one core, or come late. The limit therefore
//! applies to an average, and a late reading doesn't restart the clock.
use super::{Assignment, MachineContext, Result, Vm};
use crate::types::*;
use crate::{Error, sandbox};
use std::collections::VecDeque;
use std::path::{Component, Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

/// Long enough that a burst of a few hundred milliseconds isn't work, short
/// enough that a steady load restarts the idle clock within seconds.
const WINDOW: Duration = Duration::from_secs(10);

pub(super) struct Activity {
    incarnation: u64,
    state: Mutex<Observation>,
}

#[derive(Default)]
struct Observation {
    group: Option<PathBuf>,
    sessions: usize,
    last_used: Option<Millis>,
    idle_since: Option<Instant>,
    /// CPU readings of the last [`WINDOW`], oldest first.
    readings: VecDeque<(Instant, u64)>,
}

pub struct Session(Arc<Activity>);

impl Drop for Session {
    fn drop(&mut self) {
        let mut state = self.0.state.lock().unwrap_or_else(|e| e.into_inner());
        state.sessions -= 1;
        state.last_used = Some(now_ms());
        state.idle_since = None;
    }
}

/// For use after authenticating the controller's relay. Keep the guard
/// until the entire stream or request finishes, including a half-close.
pub async fn session(ctx: &MachineContext, id: &str, incarnation: u64) -> Result<(Vm, Session)> {
    let absent = || Error::not_found("sandbox");
    // The controller can route the first command as soon as Running
    // commits, ahead of the watch that delivers it here. Wait only for
    // this incarnation, before sending a single byte to the guest.
    let activity = tokio::time::timeout(Duration::from_secs(5), async {
        let mut views = ctx.view.subscribe();
        loop {
            views.borrow_and_update();
            if *ctx.sandboxes.fenced.read().await {
                return Err(absent());
            }
            let (view, _) = ctx
                .view
                .current_confirmed()
                .filter(|(v, ok)| *ok && v.machine == ctx.me)
                .ok_or_else(absent)?;
            let row = crate::state::sandboxes::worker::assignments(&view)?
                .into_iter()
                .find(|a| a.target.id == id && a.target.incarnation == incarnation)
                .ok_or_else(absent)?;
            if row.state == SandboxState::Starting {
                views.changed().await.map_err(|_| absent())?;
                continue;
            }
            if row.state != SandboxState::Running || matches!(row.task, Some(SandboxTask::Sleep)) {
                return Err(absent());
            }
            if let Some(activity) = ctx
                .sandboxes
                .active
                .lock()
                .unwrap_or_else(|e| e.into_inner())
                .get(id)
                .filter(|a| a.incarnation == incarnation)
                .cloned()
            {
                return Ok(activity);
            }
            // On a daemon restart the confirmed view and this worker's
            // local session table become ready on separate tasks.
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .map_err(|_| Error::unavailable("waiting for the sandbox worker"))??;
    {
        let mut state = activity.state.lock().unwrap_or_else(|e| e.into_inner());
        state.sessions += 1;
        state.idle_since = None;
    }
    let guard = Session(activity);
    let vm = sandbox::inspect(&ctx.cfg.data_dir, id, incarnation)
        .await?
        .ok_or_else(|| Error::unavailable(super::STOPPED))?;
    Ok((vm, guard))
}

impl Activity {
    pub(super) fn new(incarnation: u64) -> Self {
        Self {
            incarnation,
            state: Mutex::default(),
        }
    }

    pub(super) async fn observe(&self, a: &Assignment, vm: &Vm) -> Option<SandboxReport> {
        let group = self
            .state
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .group
            .clone();
        let group = match group {
            Some(path) => Some(path),
            None => control_group(vm.id()).await,
        };
        let cpu = match &group {
            Some(path) => read_group(path.clone()).await.map(|c| c.0),
            None => None,
        };
        let active = activity(vm).await;
        let mut state = self.state.lock().unwrap_or_else(|e| e.into_inner());
        state.group = group;
        let instant = Instant::now();
        let wall = now_ms();
        let load = state.load(instant, cpu);
        if state.sessions != 0 || active == Some(true) {
            state.last_used = Some(wall);
        }
        let since = wall.saturating_sub(a.used_at);
        if state.sessions != 0 || active == Some(true) || load == Load::Work {
            state.idle_since = None;
        } else if active == Some(false) {
            state.idle_since.get_or_insert(instant);
        }
        if let Some(at) = state.last_used.filter(|at| *at > a.used_at)
            && since >= 60_000
        {
            return Some(SandboxReport::Used { at });
        }
        // An unanswered probe or a burst only postpones sleep to a later
        // reading. A command can't have started unseen in between: it opens
        // a session here first.
        if let Some(after) = a.sleep_after
            && active == Some(false)
            && load == Load::Low
            && since >= after
            && state
                .idle_since
                .is_some_and(|from| from.elapsed().as_millis() >= after as u128)
        {
            return Some(SandboxReport::Idle);
        }
        None
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Load {
    Low,
    /// At or above the limit since the last reading, but not over the window.
    Burst,
    /// At or above the limit in both, or unknown.
    Work,
}

impl Observation {
    fn load(&mut self, at: Instant, cpu: Option<u64>) -> Load {
        let Some(used) = cpu else {
            self.readings.clear();
            return Load::Work;
        };
        let last = self.readings.back().copied();
        // Keep one reading at or before the start of the window.
        while self
            .readings
            .get(1)
            .is_some_and(|(from, _)| at.duration_since(*from) >= WINDOW)
        {
            self.readings.pop_front();
        }
        let first = self.readings.front().copied();
        self.readings.push_back((at, used));
        let (Some(last), Some(first)) = (last, first) else {
            return Load::Work;
        };
        // After a longer gap an average could hide work that came and went.
        if used < last.1 || at.duration_since(last.0) > WINDOW {
            self.readings.clear();
            self.readings.push_back((at, used));
            return Load::Work;
        }
        let busy = |(from, before): (Instant, u64)| {
            u128::from(used.saturating_sub(before)) * 20 >= at.duration_since(from).as_micros()
        };
        match (busy(last), busy(first)) {
            (false, _) => Load::Low,
            (true, false) => Load::Burst,
            (true, true) => Load::Work,
        }
    }
}

async fn activity(vm: &Vm) -> Option<bool> {
    // Unknown guest activity always prevents automatic sleep.
    vm.activity().await.ok().map(|counts| counts != (0, 0))
}

async fn control_group(id: &str) -> Option<PathBuf> {
    let unit = format!("nca-sandbox@{id}.service");
    let mut command = tokio::process::Command::new("systemctl");
    let result = tokio::time::timeout(
        Duration::from_secs(3),
        command
            .args(["show", "--property=ControlGroup", "--value", &unit])
            .kill_on_drop(true)
            .output(),
    )
    .await
    .ok()?
    .ok()?;
    if !result.status.success() {
        return None;
    }
    let relative = Path::new(std::str::from_utf8(&result.stdout).ok()?.trim())
        .strip_prefix("/")
        .ok()?;
    if !relative
        .components()
        .all(|c| matches!(c, Component::Normal(_)))
        || relative.file_name()? != unit.as_str()
    {
        return None;
    }
    Some(Path::new("/sys/fs/cgroup").join(relative))
}

async fn read_group(group: PathBuf) -> Option<(u64, u64)> {
    tokio::task::spawn_blocking(move || {
        let cpu = std::fs::read_to_string(group.join("cpu.stat")).ok()?;
        let usec = cpu
            .lines()
            .find_map(|line| line.strip_prefix("usage_usec ")?.parse().ok())?;
        let bytes = std::fs::read_to_string(group.join("memory.current"))
            .ok()?
            .trim()
            .parse()
            .ok()?;
        Some((usec, bytes))
    })
    .await
    .ok()?
}

pub(in crate::machine) async fn counters(
    ctx: &MachineContext,
    id: &str,
    incarnation: u64,
) -> Option<(u64, u64)> {
    let activity = ctx
        .sandboxes
        .active
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .get(id)
        .filter(|a| a.incarnation == incarnation)
        .cloned()?;
    let group = activity
        .state
        .lock()
        .unwrap_or_else(|e| e.into_inner())
        .group
        .clone()?;
    read_group(group).await
}
