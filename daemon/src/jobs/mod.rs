//! Owner: C. Plan: Protocol rules ("Cron pass"), SDK reference (jobs), Tests T6.
//! Spec: `archive/design-review-2026-12-07:specs/cron/README.md` (rows C01-C09, liveness C04).
//!
//! Jobs and crons, I/O-free: the cron sweep (ordered due occurrences after the committed
//! scheduling floor; `forbid` records a skip when the previous run is running
//! or unknown; `replace` cancels it), and the job pass (place attempts, retries with distinct
//! attempt numbers, timeouts). Job attempts run as allocations with `nca.op=job` on the
//! chosen machine through the machine's view (`ViewAllocation.job`).
//!
//! Division of work with `apply` (as in the spec):
//! - Before replay activates, the legacy cron pass proposes `RecordCronOccurrence { skipped: false }`. `apply` re-checks
//!   pause, the cursor and the newest recorded occurrence (`G17_OneRunPerOccurrence`,
//!   `CatchUpAtMostOne`, `NoOccurrenceWhilePaused`), decides `forbid` (records the occurrence
//!   as skipped when the previous run is running or unknown, `ForbidNeverOverlaps`) and
//!   `replace` (stop intent on the cron's other runs, `ReplaceStopsBeforeStart`), and creates
//!   the occurrence's run.
//! - The job pass drives every active run, whichever leader recorded it
//!   (`new_leader_ignores_unstarted` is the bug it avoids): it places a run that has no
//!   placed attempt, retries a failed or lost attempt with the next attempt number while
//!   attempts remain (`AttemptIdsDistinct`, `AttemptsBounded`), and fails an attempt that
//!   ran past its `timeout`. Attempt numbers start at 1; a run allows `1 + retries` attempts.

use crate::leader::{LeaderContext, LeaderTask};
use crate::state::{ActiveRun, ClusterSnapshot};
use crate::types::*;
use crate::{Error, Result};
use async_trait::async_trait;
use chrono::{DateTime, TimeZone, Utc};
use std::collections::BTreeMap;
use std::str::FromStr;
use std::time::Duration;

/// Parses a schedule. Six or seven fields (`sec min hour dom month dow [year]`, day of week
/// 1-7 from Sunday) are the `cron` crate's own syntax. Five fields are classic crontab
/// (`min hour dom month dow`, day of week 0-7 with 0 and 7 Sunday): seconds are set to 0
/// and numeric days of week are translated.
fn parse_schedule(schedule: &str) -> Result<cron::Schedule> {
    let fields: Vec<&str> = schedule.split_whitespace().collect();
    let expr = match fields.len() {
        5 => {
            let dow = crontab_dow(fields[4])
                .ok_or_else(|| Error::invalid(format!("bad cron schedule {schedule:?}")))?;
            format!(
                "0 {} {} {} {} {}",
                fields[0], fields[1], fields[2], fields[3], dow
            )
        }
        6 | 7 => fields.join(" "),
        _ => {
            return Err(Error::invalid(format!(
                "bad cron schedule {schedule:?}: expected 5, 6 or 7 fields"
            )));
        }
    };
    cron::Schedule::from_str(&expr)
        .map_err(|e| Error::invalid(format!("bad cron schedule {schedule:?}: {e}")))
}

/// Classic crontab day of week (0-7, 0 and 7 Sunday) to the `cron` crate's (1-7, 1 Sunday).
/// Names, `*` and `?` pass through. `None` for a value out of range.
fn crontab_dow(field: &str) -> Option<String> {
    fn day(s: &str) -> Option<Option<u8>> {
        if s.chars().all(|c| c.is_ascii_digit()) && !s.is_empty() {
            let n: u8 = s.parse().ok()?;
            if n > 7 {
                return None;
            }
            Some(Some(n % 7 + 1))
        } else {
            Some(None) // a name such as MON: unchanged
        }
    }
    let mut out = Vec::new();
    for item in field.split(',') {
        let (base, step) = match item.split_once('/') {
            Some((b, s)) => (b, Some(s)),
            None => (item, None),
        };
        let suffix = step.map(|s| format!("/{s}")).unwrap_or_default();
        if base == "*" || base == "?" {
            out.push(format!("{base}{suffix}"));
            continue;
        }
        match base.split_once('-') {
            Some((a, b)) => match (day(a)?, day(b)?) {
                (Some(x), Some(y)) => {
                    // `5-7` (Fri..Sun) becomes `6-7` plus Sunday (1); a step stays on the
                    // first part, which covers the common forms.
                    if y < x {
                        out.push(format!("{x}-7{suffix}"));
                        out.push("1".to_string());
                    } else {
                        out.push(format!("{x}-{y}{suffix}"));
                    }
                }
                (None, None) => out.push(item.to_string()),
                _ => return None,
            },
            None => match day(base)? {
                Some(x) => out.push(format!("{x}{suffix}")),
                None => out.push(item.to_string()),
            },
        }
    }
    Some(out.join(","))
}

fn parse_tz(timezone: &str) -> Result<chrono_tz::Tz> {
    let tz = if timezone.is_empty() { "UTC" } else { timezone };
    tz.parse::<chrono_tz::Tz>()
        .map_err(|_| Error::invalid(format!("bad time zone {timezone:?}")))
}

fn to_utc(ms: Millis) -> Result<DateTime<Utc>> {
    Utc.timestamp_millis_opt(ms)
        .single()
        .ok_or_else(|| Error::invalid(format!("time out of range: {ms}")))
}

/// Checks a schedule and a time zone (for the API's validation of `Cron`).
pub fn validate(schedule: &str, timezone: &str) -> Result<()> {
    parse_schedule(schedule)?;
    parse_tz(timezone)?;
    Ok(())
}

/// Next scheduled time of `schedule` in `timezone` strictly after `after`, as Unix ms
/// (`cron` + `chrono-tz`). `invalid` for a bad expression or zone.
pub fn next_after(schedule: &str, timezone: &str, after: Millis) -> crate::Result<Option<Millis>> {
    let sched = parse_schedule(schedule)?;
    let tz = parse_tz(timezone)?;
    let start = to_utc(after)?.with_timezone(&tz);
    Ok(sched
        .after(&start)
        .map(|t| t.timestamp_millis())
        .find(|&t| t > after))
}

/// Latest scheduled time of `schedule` in `timezone` at or before `at`, as Unix ms.
pub fn latest_at_or_before(
    schedule: &str,
    timezone: &str,
    at: Millis,
) -> crate::Result<Option<Millis>> {
    let sched = parse_schedule(schedule)?;
    let tz = parse_tz(timezone)?;
    // Scheduled times are whole seconds; search backwards from just after `at`.
    let start = to_utc(at.saturating_add(1))?.with_timezone(&tz);
    Ok(sched
        .after(&start)
        .rev()
        .map(|t| t.timestamp_millis())
        .take(3)
        .find(|&t| t <= at))
}

/// `"app/name"`, the cron's key in `cron_state` and in commands.
pub fn cron_key(app: &str, name: &str) -> String {
    format!("{app}/{name}")
}

pub const CRON_SWEEP_PAGE_SIZE: usize = 15;
pub const CRON_OCCURRENCES_PER_PAGE_ITEM: usize = 4;
const _: () = assert!(CRON_SWEEP_PAGE_SIZE * CRON_OCCURRENCES_PER_PAGE_ITEM < MAX_BATCH);

fn due_prefix(cron: &Cron, floor: Millis, now: Millis) -> Result<Vec<Millis>> {
    let schedule = parse_schedule(&cron.schedule)?;
    let timezone = parse_tz(&cron.timezone)?;
    let start = to_utc(floor)?.with_timezone(&timezone);
    Ok(schedule
        .after(&start)
        .map(|tick| tick.timestamp_millis())
        .filter(|&tick| tick > floor)
        .take_while(|&tick| tick <= now)
        .take(CRON_OCCURRENCES_PER_PAGE_ITEM)
        .collect())
}

/// Builds the entry for one committed sweep page. Repeated passes use the committed
/// floor, and each cron may contribute only a bounded prefix.
pub fn cron_sweep(page: crate::state::CronSweepPage, now: Millis) -> Option<Command> {
    let mut commands = Vec::new();
    for item in page.crons.into_iter().filter(|item| item.eligible) {
        let key = cron_key(&item.key.app, &item.key.name);
        match due_prefix(&item.cron, item.fence.floor, now) {
            Ok(times) => {
                let mut fence = item.fence;
                for scheduled_at in times {
                    commands.push(Command::RecordNextCronOccurrence {
                        cron: key.clone(),
                        scheduled_at,
                        fence,
                    });
                    fence.floor = scheduled_at;
                }
            }
            Err(error) => tracing::warn!(cron = %key, %error, "cron schedule cannot be evaluated"),
        }
    }
    if page.after != page.next_after {
        commands.push(Command::AdvanceCronSweep {
            expected_after: page.after,
            after: page.next_after,
        });
    }
    (!commands.is_empty()).then_some(Command::Batch { commands })
}

/// Rule "Cron pass": for each cron that is not paused, the latest scheduled time at or
/// before `now` (the leader's clock) and after both the cron's newest recorded occurrence
/// and its resume cursor, proposed as `RecordCronOccurrence { skipped: false }`. Earlier
/// unrecorded times are skipped by that choice (`CatchUpAtMostOne`); it never waits for the
/// clock to equal a tick (`fire_on_exact_tick` is the bug it avoids). `forbid` and `replace`
/// are decided in `apply` from committed state; the run is created there and started by
/// [`job_pass`].
pub fn cron_pass(snap: &ClusterSnapshot, now: Millis) -> Vec<Command> {
    let states: BTreeMap<&str, &crate::state::CronRow> = snap
        .cron_state
        .iter()
        .map(|row| (row.cron.as_str(), row))
        .collect();
    let mut out = Vec::new();
    for (app, cron) in &snap.crons {
        if snap.apps.iter().any(|a| &a.name == app && a.stopped) {
            continue;
        }
        if !snap
            .jobs
            .iter()
            .any(|(a, j)| a == app && j.name == cron.job)
        {
            tracing::debug!(app = %app, cron = %cron.name, job = %cron.job, "cron names no job; not fired");
            continue;
        }
        let key = cron_key(app, &cron.name);
        // A cron with no state row is not paused and has no cursor and no occurrence.
        let (paused, cursor, newest) = match states.get(key.as_str()) {
            Some(row) => (
                row.paused,
                row.cursor,
                row.last_occurrence.as_ref().map(|(t, _)| *t),
            ),
            None => (false, 0, None),
        };
        if paused {
            continue; // NoOccurrenceWhilePaused
        }
        let due = match latest_at_or_before(&cron.schedule, &cron.timezone, now) {
            Ok(Some(t)) => t,
            Ok(None) => continue,
            Err(e) => {
                tracing::warn!(cron = %key, error = %e, "cron schedule cannot be evaluated");
                continue;
            }
        };
        let floor = newest.map_or(cursor, |n| n.max(cursor));
        if due > floor {
            out.push(Command::RecordCronOccurrence {
                cron: key,
                scheduled_at: due,
                skipped: false,
            });
        }
    }
    out
}

/// CPU millicores and memory bytes a job asks for (requests, else the simple form).
fn job_request(job: &Job) -> (u64, u64) {
    resources_request(job.resources.as_ref())
}

/// CPU millicores and memory bytes of a `Resources` (requests, else the simple form).
pub(crate) fn resources_request(r: Option<&Resources>) -> (u64, u64) {
    let Some(r) = r else {
        return (0, 0);
    };
    let cpu = r
        .requests
        .as_ref()
        .and_then(|c| c.cpu)
        .or(r.cpu)
        .map(cpu_milli)
        .unwrap_or(0);
    let mem = r
        .requests
        .as_ref()
        .and_then(|c| c.memory.clone())
        .or_else(|| r.memory.clone())
        .and_then(|m| parse_bytes(&m).ok())
        .unwrap_or(0);
    (cpu, mem)
}

/// Pod addresses a machine block offers: all hosts but the gateway.
fn block_capacity(block: &Ipv4Net) -> u64 {
    let hosts = 1u64 << (32 - u32::from(block.prefix_len()).min(32));
    hosts.saturating_sub(3)
}

/// The eligible machine with the most free CPU that fits the job, honouring the app's
/// placement (cells, selector, isolation). `apply` re-checks capacity and eligibility.
fn place(snap: &ClusterSnapshot, app: &str, job: &Job) -> Option<MachineId> {
    let (cpu, mem) = job_request(job);
    let placement = snap
        .apps
        .iter()
        .find(|a| a.name == app)
        .map(|a| a.placement.clone())
        .unwrap_or_default();
    best_machine(snap, app, &placement, cpu, mem)
}

/// What [`best_machine`] needs of each machine's allocations, read from a snapshot once:
/// the capacity pass asks about every pending instance, and a scan of every allocation per
/// machine per instance is quadratic in the cluster size (seconds on the leader's runtime
/// with 5,000 pending instances on 200 machines).
pub(crate) struct MachineUsage<'a> {
    by_machine: std::collections::HashMap<MachineId, Usage<'a>>,
    isolated_apps: Vec<&'a str>,
}

#[derive(Default)]
struct Usage<'a> {
    cpu: u64,
    mem: u64,
    count: u64,
    apps: std::collections::BTreeSet<&'a str>,
}

impl<'a> MachineUsage<'a> {
    pub(crate) fn of(snap: &'a ClusterSnapshot) -> MachineUsage<'a> {
        let mut by_machine: std::collections::HashMap<MachineId, Usage<'a>> =
            std::collections::HashMap::new();
        for a in &snap.allocations {
            let u = by_machine.entry(a.machine).or_default();
            u.cpu = u.cpu.saturating_add(a.cpu_milli);
            u.mem = u.mem.saturating_add(a.memory_bytes);
            u.count += 1;
            u.apps.insert(a.instance.app.as_str());
        }
        MachineUsage {
            by_machine,
            isolated_apps: snap
                .apps
                .iter()
                .filter(|a| a.placement.isolation != Isolation::Shared)
                .map(|a| a.name.as_str())
                .collect(),
        }
    }
}

/// The eligible machine with the most free CPU that has room for `cpu`/`mem` under
/// `placement` (cells, selector, isolation, pod addresses). Shared with the capacity pass.
pub(crate) fn best_machine(
    snap: &ClusterSnapshot,
    app: &str,
    placement: &Placement,
    cpu: u64,
    mem: u64,
) -> Option<MachineId> {
    best_machine_in(snap, &MachineUsage::of(snap), app, placement, cpu, mem)
}

/// [`best_machine`] over a [`MachineUsage`] of the same snapshot.
pub(crate) fn best_machine_in(
    snap: &ClusterSnapshot,
    usage: &MachineUsage<'_>,
    app: &str,
    placement: &Placement,
    cpu: u64,
    mem: u64,
) -> Option<MachineId> {
    let empty = Usage::default();
    let mut best: Option<(u64, MachineId)> = None;
    for m in snap.machines.iter().filter(|m| m.eligible()) {
        if let Some(cells) = &placement.cells {
            if !m.info.cell.as_ref().is_some_and(|c| cells.contains(c)) {
                continue;
            }
        }
        if let Some(sel) = &placement.selector {
            if !sel
                .labels
                .iter()
                .all(|(k, v)| m.info.labels.get(k) == Some(v))
            {
                continue;
            }
            if sel
                .architecture
                .as_ref()
                .is_some_and(|a| a != &m.info.architecture)
            {
                continue;
            }
        }
        let u = usage.by_machine.get(&m.id).unwrap_or(&empty);
        let (used_cpu, used_mem, count) = (u.cpu, u.mem, u.count);
        // G06: another app on the machine conflicts when either side is isolated.
        let conflict = u.apps.iter().any(|other| {
            *other != app
                && (placement.isolation != Isolation::Shared || usage.isolated_apps.contains(other))
        });
        if conflict || count >= block_capacity(&m.block) {
            continue;
        }
        let free_cpu = m.info.allocatable.cpu_milli.saturating_sub(used_cpu);
        let free_mem = m.info.allocatable.memory_bytes.saturating_sub(used_mem);
        if free_cpu < cpu || free_mem < mem {
            continue;
        }
        if best.is_none_or(|(c, _)| free_cpu > c) {
            best = Some((free_cpu, m.id));
        }
    }
    best.map(|(_, id)| id)
}

fn attempt_cmd(
    r: &ActiveRun,
    attempt: u32,
    state: JobRunState,
    machine: Option<MachineId>,
) -> Command {
    Command::RecordJobAttempt {
        app: r.app.clone(),
        job: r.job.clone(),
        run: r.run.clone(),
        attempt,
        state,
        machine,
        cron: r.cron.clone(),
    }
}

/// True while another run of the same cron is still active (running or unknown): a
/// `replace` run waits for it to be confirmed stopped (`ReplaceStopsBeforeStart`; `apply`
/// re-checks).
fn replace_must_wait(snap: &ClusterSnapshot, r: &ActiveRun) -> bool {
    let Some(occ) = &r.cron else { return false };
    let is_replace = snap.crons.iter().any(|(app, c)| {
        cron_key(app, &c.name) == occ.cron && c.concurrency == Concurrency::Replace
    });
    is_replace
        && snap
            .active_runs
            .iter()
            .any(|o| o.run != r.run && o.cron.as_ref().is_some_and(|c| c.cron == occ.cron))
}

/// Placement, retries and timeouts of active runs. One step per run per pass; the next
/// pass sees the committed result.
pub fn job_pass(snap: &ClusterSnapshot, now: Millis) -> Vec<Command> {
    let mut out = Vec::new();
    for r in &snap.active_runs {
        let Some((_, job)) = snap
            .jobs
            .iter()
            .find(|(app, j)| app == &r.app && j.name == r.job)
        else {
            tracing::debug!(app = %r.app, job = %r.job, run = %r.run, "active run names no job spec");
            continue;
        };
        // Preempted attempts (COR-019) do not count against the retries.
        let max_attempts = job.retries.saturating_add(1).saturating_add(r.preempted);
        let machine_row = r
            .machine
            .map(|id| snap.machines.iter().find(|m| m.id == id));
        let machine_lost = machine_row.is_some_and(|m| m.is_none_or(|m| !m.reachable));
        let machine_removed = machine_row.is_some_and(|m| m.is_none());
        // The next attempt on a fresh machine, or the run ends. The last attempt on a machine
        // committed unreachable is `unknown`, not failed: its container may still run there,
        // so the run stays busy (`ForbidNeverOverlaps`, `ReplaceStopsBeforeStart`) until the
        // machine reports its end, or is removed.
        let retry = |out: &mut Vec<Command>| {
            if r.attempt < max_attempts {
                if replace_must_wait(snap, r) {
                    return;
                }
                if let Some(m) = place(snap, &r.app, job) {
                    out.push(attempt_cmd(r, r.attempt + 1, JobRunState::Pending, Some(m)));
                }
            } else if machine_lost && !machine_removed {
                if !matches!(r.state, JobRunState::Unknown | JobRunState::Failed) {
                    out.push(attempt_cmd(r, r.attempt, JobRunState::Unknown, r.machine));
                }
            } else if r.state != JobRunState::Failed {
                out.push(attempt_cmd(r, r.attempt, JobRunState::Failed, r.machine));
            }
        };
        match (r.state, r.machine) {
            (JobRunState::Succeeded, _) => {}
            // A preempted attempt (its machine drained or left, COR-019; a cancelled attempt
            // otherwise ends its run): the next attempt starts elsewhere, not counted
            // against the retries.
            (JobRunState::Cancelled, _) => {
                if replace_must_wait(snap, r) {
                    continue;
                }
                if let Some(m) = place(snap, &r.app, job) {
                    out.push(attempt_cmd(r, r.attempt + 1, JobRunState::Pending, Some(m)));
                }
            }
            // A recorded run without a placed attempt: place it, whichever leader recorded it.
            (JobRunState::Pending | JobRunState::Running | JobRunState::Unknown, None) => {
                if replace_must_wait(snap, r) {
                    continue;
                }
                if let Some(m) = place(snap, &r.app, job) {
                    out.push(attempt_cmd(
                        r,
                        r.attempt.max(1),
                        JobRunState::Pending,
                        Some(m),
                    ));
                }
            }
            // A failed attempt (non-zero exit, timeout, lost machine) with attempts left.
            (JobRunState::Failed, _) => retry(&mut out),
            // A removed machine took its attempt with it: the next attempt, or the run fails.
            (JobRunState::Pending | JobRunState::Running | JobRunState::Unknown, Some(_))
                if machine_removed =>
            {
                retry(&mut out)
            }
            // FT-029: an attempt on a machine committed unreachable is `unknown`, keeps its
            // allocation and is not retried; neither its timeout nor a retry ends it. It
            // takes the outcome its machine reports, or ends with the machine's removal.
            (JobRunState::Pending | JobRunState::Running | JobRunState::Unknown, Some(m))
                if machine_lost =>
            {
                if r.state != JobRunState::Unknown {
                    out.push(attempt_cmd(r, r.attempt, JobRunState::Unknown, Some(m)));
                }
            }
            // Reachable (again): the timeout counts from the attempt's placement.
            (JobRunState::Pending | JobRunState::Running | JobRunState::Unknown, Some(m)) => {
                let timeout = job
                    .timeout
                    .as_deref()
                    .and_then(|t| parse_duration(t).ok())
                    .map(|d| i64::try_from(d.as_millis()).unwrap_or(i64::MAX));
                if let (Some(limit), Some(started)) = (timeout, r.started_at) {
                    if now.saturating_sub(started) >= limit {
                        out.push(attempt_cmd(r, r.attempt, JobRunState::Failed, Some(m)));
                    }
                }
            }
        }
    }
    out
}

/// Proposes `commands` one by one; a rejected command is logged and the rest go on. A
/// proposal error (term ended, no quorum) ends the pass.
async fn propose_each(ctx: &LeaderContext, task: &str, commands: Vec<Command>) -> Result<()> {
    for cmd in commands {
        match ctx.propose(cmd).await? {
            Ok(_) => {}
            Err(e) => tracing::debug!(task, error = %e, "proposal rejected by apply"),
        }
    }
    Ok(())
}

/// Proposes `commands` in entries of at most [`MAX_BATCH`] commands (`apply` checks each on
/// its own); a rejected command is logged and the rest go on.
async fn propose_batched(ctx: &LeaderContext, task: &str, commands: Vec<Command>) -> Result<()> {
    let mut commands = commands.into_iter().peekable();
    while commands.peek().is_some() {
        let mut chunk: Vec<Command> = commands.by_ref().take(MAX_BATCH).collect();
        let command = if chunk.len() == 1 {
            chunk.remove(0)
        } else {
            Command::Batch { commands: chunk }
        };
        match ctx.propose(command).await? {
            Ok(Outcome::Batch { results }) => {
                for error in results.into_iter().filter_map(std::result::Result::err) {
                    tracing::debug!(task, %error, "proposal rejected by apply");
                }
            }
            Ok(_) => {}
            Err(e) => tracing::debug!(task, error = %e, "proposal rejected by apply"),
        }
    }
    Ok(())
}

/// Leader task running [`cron_pass`] every `cron_interval`.
pub struct CronTask;

#[async_trait]
impl LeaderTask for CronTask {
    fn name(&self) -> &'static str {
        "cron"
    }
    fn interval(&self, cfg: &crate::NodeConfig) -> Duration {
        cfg.cron_interval
    }
    async fn tick(&mut self, ctx: &LeaderContext) -> Result<()> {
        let state = ctx.state.clone();
        let page = tokio::task::spawn_blocking(move || state.cron_sweep_page())
            .await
            .map_err(Error::internal)??;
        if let Some(page) = page {
            if let Some(batch) = cron_sweep(page, now_ms()) {
                match ctx.propose(batch).await?? {
                    Outcome::Batch { results } => {
                        for error in results.into_iter().filter_map(std::result::Result::err) {
                            tracing::debug!(%error, "cron sweep command rejected by apply");
                        }
                    }
                    _ => return Err(Error::internal("unexpected cron sweep response")),
                }
            }
            return Ok(());
        }
        let reader = ctx.state.clone();
        let snap = crate::probe::blocking(move || reader.legacy_cron_inputs())
            .await
            .map_err(Error::internal)??;
        let commands = cron_pass(&snap, now_ms());
        propose_each(ctx, "cron", commands).await
    }
}

/// How long a job attempt keeps running on a draining or leaving machine before its stop
/// intent: the default `drain_timeout` (a Job has no lifecycle of its own). The machine then
/// stops the container with the default `grace_period`, so the attempt ends once both have
/// passed (COR-019).
pub fn job_drain_timeout() -> Millis {
    parse_duration(&Lifecycle::default().drain_timeout)
        .ok()
        .and_then(|d| i64::try_from(d.as_millis()).ok())
        .unwrap_or(600_000)
}

/// COR-019: stop intents on the allocations of job attempts whose machine has been draining
/// or leaving for [`job_drain_timeout`] (`draining_since`: when this leader first saw each
/// machine in that state, per term). Once the machine confirms the container removed,
/// `apply` records the attempt preempted and [`job_pass`] starts the next one elsewhere,
/// so a job that never ends never blocks a drain or a graceful leave.
pub fn drain_pass(
    snap: &ClusterSnapshot,
    now: Millis,
    draining_since: &BTreeMap<MachineId, Millis>,
    stopping: &std::collections::BTreeSet<JobRunId>,
) -> Vec<Command> {
    let limit = job_drain_timeout();
    let mut out = Vec::new();
    for r in &snap.active_runs {
        if stopping.contains(&r.run)
            || !matches!(r.state, JobRunState::Pending | JobRunState::Running)
        {
            continue;
        }
        let Some(m) = r.machine else { continue };
        let Some(since) = draining_since.get(&m) else {
            continue;
        };
        if now.saturating_sub(*since) < limit {
            continue;
        }
        let instance = InstanceId::new(r.app.clone(), format!("{}.{}", r.job, r.run.0), r.attempt);
        if let Some(a) = snap
            .allocations
            .iter()
            .find(|a| a.instance == instance && a.machine == m)
        {
            if a.state == AllocationState::Active {
                out.push(Command::Release {
                    instance: a.instance.clone(),
                    generation: a.generation,
                    confirmed: false,
                    allocated_at: None,
                });
            }
        }
    }
    out
}

/// Leader task running [`job_pass`] on committed work and every `cron_interval`.
#[derive(Default)]
pub struct JobTask {
    /// When this leader first saw each machine draining or leaving (reset every term, so a
    /// new leader never stops an attempt earlier than the drain timeout).
    draining_since: BTreeMap<MachineId, Millis>,
}

#[async_trait]
impl LeaderTask for JobTask {
    fn name(&self) -> &'static str {
        "jobs"
    }
    fn interval(&self, cfg: &crate::NodeConfig) -> Duration {
        cfg.cron_interval
    }
    fn wake_on_commit(&self) -> Option<crate::state::DispatchWake> {
        Some(crate::state::DispatchWake::Jobs)
    }
    async fn tick(&mut self, ctx: &LeaderContext) -> Result<()> {
        let reader = ctx.state.clone();
        let (snap, stopping, vacating) = crate::probe::blocking(move || {
            let (snap, stopping) = reader.job_inputs()?;
            Ok::<_, Error>((snap, stopping, reader.vacating_since()?))
        })
        .await
        .map_err(Error::internal)??;
        let stopping: std::collections::BTreeSet<_> = stopping.into_iter().collect();
        let now = now_ms();
        // COR-019: the drain deadline counts from the committed time the machine entered
        // Draining or Leaving, so a leader change never delays it. A machine that entered it
        // before that time was recorded falls back to when this leader first saw it.
        self.draining_since.retain(|id, _| {
            snap.machines.iter().any(|m| {
                m.id == *id
                    && matches!(
                        m.state,
                        OperationalState::Draining | OperationalState::Leaving
                    )
            })
        });
        for m in &snap.machines {
            if matches!(
                m.state,
                OperationalState::Draining | OperationalState::Leaving
            ) {
                let seen = self.draining_since.entry(m.id).or_insert(now);
                if let Some(since) = vacating.get(&m.id) {
                    *seen = *since;
                }
            }
        }
        // Runs under a `replace` stop intent are stopped, never placed or retried.
        let mut commands: Vec<Command> = job_pass(&snap, now)
            .into_iter()
            .filter(|c| match c {
                Command::RecordJobAttempt { run, .. } => !stopping.contains(run),
                _ => true,
            })
            .collect();
        // EDGE-019: the stop intents of one pass (every run of a deleted app, say) commit
        // in one entry, so each machine sees them in one view and stops those containers
        // concurrently instead of one grace period after another.
        let mut releases = stop_pass(&snap, &stopping);
        releases.extend(release_pass(&snap));
        releases.extend(drain_pass(&snap, now, &self.draining_since, &stopping));
        let (releases, other): (Vec<_>, Vec<_>) = releases
            .into_iter()
            .partition(|c| matches!(c, Command::Release { .. }));
        commands.extend(other);
        propose_each(ctx, "jobs", commands).await?;
        propose_batched(ctx, "jobs", releases).await
    }
}

/// Stop intents on job attempt allocations that no longer belong to the latest attempt of an
/// active run: an attempt left behind on a machine committed unreachable when the next
/// attempt was placed (its container may still run there). The machine removes the
/// container when it reports again, and its removal report deletes the row (rule "Release").
/// The latest attempt's allocation ends with the attempt (`apply` deletes it on a terminal
/// state); a `replace` stop goes through [`stop_pass`].
pub fn release_pass(snap: &ClusterSnapshot) -> Vec<Command> {
    let latest: BTreeMap<&str, u32> = snap
        .active_runs
        .iter()
        .map(|r| (r.run.0.as_str(), r.attempt))
        .collect();
    snap.allocations
        .iter()
        .filter(|a| a.state == AllocationState::Active)
        .filter_map(|a| {
            let (_, run) = a.instance.pod.split_once('.')?;
            let current = latest.get(run) == Some(&a.instance.ordinal);
            (!current).then(|| Command::Release {
                instance: a.instance.clone(),
                generation: a.generation,
                confirmed: false,
                allocated_at: None,
            })
        })
        .collect()
}

/// Stops the runs `apply` marked with a stop intent (`replace`, `ReplaceStopsBeforeStart`):
/// first a stop intent on the attempt's allocation, then, once its machine confirmed the
/// container removed (the row is gone), the attempt is recorded `Cancelled`. An attempt in
/// `unknown` state, or on a machine committed unreachable, waits for its machine to report.
pub fn stop_pass(
    snap: &ClusterSnapshot,
    stopping: &std::collections::BTreeSet<JobRunId>,
) -> Vec<Command> {
    let mut out = Vec::new();
    for r in snap
        .active_runs
        .iter()
        .filter(|r| stopping.contains(&r.run))
    {
        if r.state == JobRunState::Succeeded {
            continue;
        }
        let machine_row = r
            .machine
            .map(|id| snap.machines.iter().find(|m| m.id == id));
        // ReplaceStopsBeforeStart: a removed machine took its rows with it (forced removal
        // asserts it is stopped, ForceOnlyWhenStopped), so the attempt ends here. A machine
        // committed unreachable is waited for: `apply` keeps a job attempt's row until the
        // machine reports its removal. An `unknown` attempt on a machine that is reachable
        // again is stopped like a running one.
        // A failed attempt with retries left already ended: the run is cancelled as its next
        // attempt (`apply` accepts a `Cancelled` attempt under a stop intent), since a
        // terminal state never changes.
        // So is a preempted one (`cancelled` in a run that goes on, COR-019).
        let ended = matches!(r.state, JobRunState::Failed | JobRunState::Cancelled);
        let cancel = if ended {
            attempt_cmd(r, r.attempt + 1, JobRunState::Cancelled, None)
        } else {
            attempt_cmd(r, r.attempt.max(1), JobRunState::Cancelled, r.machine)
        };
        if ended {
            out.push(cancel);
            continue;
        }
        if machine_row.is_some_and(|m| m.is_none()) {
            out.push(cancel);
            continue;
        }
        if machine_row.is_some_and(|m| m.is_some_and(|m| !m.reachable)) {
            continue;
        }
        let instance = InstanceId::new(r.app.clone(), format!("{}.{}", r.job, r.run.0), r.attempt);
        match snap.allocations.iter().find(|a| a.instance == instance) {
            Some(a) if a.state == AllocationState::Stopping => {}
            Some(a) => out.push(Command::Release {
                instance: a.instance.clone(),
                generation: a.generation,
                confirmed: false,
                allocated_at: None,
            }),
            None => out.push(cancel),
        }
    }
    out
}
