//! Apply scheduled occurrences, pauses and job attempts. The declaration pins a run's
//! execution settings. App handlers use their own job rows and retry policy.

use super::alloc;
use super::apply::{Ctx, violates};
use super::db;
use crate::error::{Error, Result};
use crate::types::*;
use rusqlite::{Connection, OptionalExtension, params};

pub(crate) fn split_cron(cron: &str) -> Result<(&str, &str)> {
    cron.split_once('/')
        .filter(|(a, n)| !a.is_empty() && !n.is_empty() && !n.contains('/'))
        .ok_or_else(|| Error::invalid(format!("bad cron {cron:?}: expected \"app/name\"")))
}

pub(crate) fn state_str(s: JobRunState) -> &'static str {
    match s {
        JobRunState::Pending => "pending",
        JobRunState::Running => "running",
        JobRunState::Succeeded => "succeeded",
        JobRunState::Failed => "failed",
        JobRunState::Cancelled => "cancelled",
        JobRunState::Unknown => "unknown",
    }
}

pub(crate) fn state_parse(s: &str) -> JobRunState {
    match s {
        "running" => JobRunState::Running,
        "succeeded" => JobRunState::Succeeded,
        "failed" => JobRunState::Failed,
        "cancelled" => JobRunState::Cancelled,
        "unknown" => JobRunState::Unknown,
        _ => JobRunState::Pending,
    }
}

fn terminal(s: JobRunState) -> bool {
    matches!(
        s,
        JobRunState::Succeeded | JobRunState::Failed | JobRunState::Cancelled
    )
}

fn cron_state(c: &Connection, cron: &str) -> Result<(bool, Millis)> {
    Ok(c.query_row(
        "SELECT paused, MAX(cursor, 0)
           FROM cron_state WHERE cron = ?1",
        [cron],
        |r| Ok((r.get::<_, i64>(0)? != 0, r.get::<_, i64>(1)?)),
    )
    .optional()?
    .unwrap_or((false, 0)))
}

pub(super) fn busy_runs(c: &Connection, cron: &str) -> Result<Vec<String>> {
    // A terminal timeout can still own its pod while the stop grace elapses.
    let mut st = c.prepare_cached(
        "SELECT id FROM run WHERE cron = ?1 AND
       (done = 0 OR EXISTS (SELECT 1 FROM allocation
         WHERE instance = run.app || '/' || run.job || '.' || run.id || '/' ||
             (SELECT attempt FROM cron_run WHERE id=run.id)))
       ORDER BY created_at,id",
    )?;
    let rows = st.query_map([cron], |r| r.get::<_, String>(0))?;
    Ok(rows.collect::<rusqlite::Result<_>>()?)
}

/// Missed occurrences outside this window are never replayed.
pub const LATE_OCCURRENCE_MS: Millis = 10_000;

pub(crate) fn record_occurrence(ctx: &Ctx<'_>, cron: &str, scheduled_at: Millis) -> Response {
    let (app, name) = split_cron(cron)?;
    let Some((spec, _)) = db::get_typed::<Cron>(ctx.c, Kind::Cron, app, name)? else {
        return Err(Error::not_found(format!("cron {cron:?}")));
    };
    let (paused, cursor) = cron_state(ctx.c, cron)?;
    // NoOccurrenceWhilePaused.
    if paused {
        return Err(violates(
            "NoOccurrenceWhilePaused",
            format!("cron {cron:?} is paused"),
        ));
    }
    // G17_OneRunPerOccurrence and CatchUpAtMostOne: strictly after the newest recorded
    // occurrence and after the resume cursor.
    // G17_OneRunPerOccurrence: the key (cron, scheduled_at) dedups; a second record of the
    // same occurrence (a retry or a deposed leader) is a no-op.
    let recorded = ctx
        .c
        .query_row(
            "SELECT 1 FROM cron_occurrence WHERE cron = ?1 AND scheduled_at = ?2",
            params![cron, scheduled_at],
            |_| Ok(()),
        )
        .optional()?
        .is_some();
    if recorded {
        return Ok(Outcome::Ignored);
    }
    let newest: Option<i64> = ctx.c.query_row(
        "SELECT MAX(scheduled_at) FROM cron_occurrence WHERE cron = ?1",
        [cron],
        |r| r.get(0),
    )?;
    if scheduled_at <= cursor || newest.map(|n| scheduled_at <= n).unwrap_or(false) {
        return Err(violates(
            "G17_OneRunPerOccurrence",
            format!("{cron} at {scheduled_at} is not after the newest recorded occurrence"),
        ));
    }
    if scheduled_at > ctx.at {
        return Err(Error::invalid(format!(
            "{cron} at {scheduled_at} is not due"
        )));
    }
    if ctx.at.saturating_sub(scheduled_at) > LATE_OCCURRENCE_MS
        || crate::jobs::latest_at_or_before(&spec.schedule, &spec.timezone, ctx.at)?
            != Some(scheduled_at)
    {
        return Ok(Outcome::Ignored);
    }
    let decl = super::decl_cron::by_job(ctx.c, app, name)?
        .ok_or_else(|| Error::not_found(format!("cron {cron:?}")))?;
    let skip = spec.concurrency == Concurrency::Forbid && !busy_runs(ctx.c, cron)?.is_empty();
    // An occurrence has one stable id even if two leaders propose it. A recreated
    // job has a new incarnation and cannot reuse a run of its predecessor.
    let incarnation: i64 = ctx.c.query_row(
        "SELECT incarnation FROM job_identity WHERE id=?1",
        [&decl.id],
        |r| r.get(0),
    )?;
    let run = super::decl_cron::occurrence_run_id(&format!("{cron}/{incarnation}"), scheduled_at);
    ctx.c.execute(
        "INSERT INTO run (id, app, job, cron, scheduled_at, created_at) VALUES (?1, ?2, ?3, ?4, ?5, ?6)",
        params![run.0, app, name, cron, scheduled_at, ctx.at],
    )?;
    ctx.c.execute(
        "INSERT INTO cron_occurrence (cron, scheduled_at, job_run) VALUES (?1, ?2, ?3)",
        params![cron, scheduled_at, run.0],
    )?;
    super::decl_cron::run_created(ctx, &run, &decl)?;
    if skip {
        super::event_jobs::skip(ctx, &run, &decl.id, "overlap: a previous run is unfinished")?;
    }
    super::decl_cron::trim_occurrences(ctx, cron)?;
    Ok(Outcome::Done)
}

/// Resume records the resume time as the cursor, so nothing before it fires (no backfill).
pub(crate) fn set_paused(ctx: &Ctx<'_>, cron: &str, paused: bool) -> Response {
    let (app, name) = split_cron(cron)?;
    // Manual-only jobs keep their pause flag for a later schedule.
    if super::decl_cron::by_job(ctx.c, app, name)?.is_none() {
        return Err(Error::not_found(format!("cron {cron:?}")));
    }
    let (was, cursor) = cron_state(ctx.c, cron)?;
    if was == paused {
        return Ok(Outcome::Ignored);
    }
    let cursor = if paused { cursor } else { cursor.max(ctx.at) };
    ctx.c.execute(
        "INSERT INTO cron_state (cron, paused, cursor) VALUES (?1, ?2, ?3)
         ON CONFLICT(cron) DO UPDATE SET paused = excluded.paused, cursor = excluded.cursor",
        params![cron, paused as i64, cursor],
    )?;
    super::responders::validate(ctx.c)?;
    let version = db::meta_get(ctx.c, "resource_version")?
        .checked_add(1)
        .ok_or_else(|| Error::internal("resource version exhausted"))?;
    db::meta_set(ctx.c, "resource_version", version)?;
    ctx.c.execute(
        "UPDATE resource SET version = ?1 WHERE kind = 'cron' AND app = ?2 AND name = ?3",
        params![version, app, name],
    )?;
    Ok(Outcome::Done)
}

/// Whether the machine of attempt `n` is removed. A machine only committed unreachable does
/// not end its attempt: that attempt is `unknown` and keeps its allocation until the machine
/// reports its end or is removed (FT-029, `FT029_UnreachableAttemptUnknown`).
fn prev_machine_removed(c: &Connection, run: &JobRunId, n: u64) -> Result<bool> {
    let m: Option<Option<String>> = c
        .query_row(
            "SELECT machine FROM job_attempt WHERE id = ?1 AND attempt = ?2",
            params![run.0, db::i(n)],
            |r| r.get(0),
        )
        .optional()?;
    let Some(Some(m)) = m else {
        return Ok(false);
    };
    let Ok(id) = m.parse::<MachineId>() else {
        return Ok(false);
    };
    Ok(db::get_machine(c, id)?.is_none())
}

/// Attempts of `run` before `attempt` that were preempted (stopped by a drain or leave of
/// their machine, COR-019): recorded `cancelled` while the run goes on. A cancelled attempt
/// in any other case ends its run, so only preempted ones precede another attempt.
fn preempted_attempts(c: &Connection, run: &JobRunId, attempt: u32) -> Result<u64> {
    let n: i64 = c.query_row(
        "SELECT COUNT(*) FROM job_run WHERE id = ?1 AND attempt < ?2 AND state = 'cancelled'",
        params![run.0, attempt],
        |r| r.get(0),
    )?;
    Ok(db::u(n))
}

/// COR-019: a pending or running job attempt whose allocation a machine confirmed removed
/// after a stop intent (the drain or leave of its machine, an instance drain), in a run that
/// is not being stopped, is preempted: recorded `cancelled` without ending the run, and the
/// job pass starts the next attempt elsewhere without counting it against the retries.
/// Called by `apply` when a confirmed release deletes a job attempt's allocation.
pub(crate) fn allocation_released(ctx: &Ctx<'_>, instance: &InstanceId) -> Result<()> {
    let Some((_, run)) = instance.pod.split_once('.') else {
        return Ok(());
    };
    let preempted = ctx.c.execute(
        "UPDATE job_run SET state = 'cancelled' WHERE id = ?1 AND attempt = ?2
         AND state IN ('pending', 'running', 'unknown')
         AND attempt = (SELECT MAX(attempt) FROM job_run WHERE id = ?1)
         AND EXISTS (SELECT 1 FROM run WHERE id = ?1 AND app = ?3 AND stop = 0 AND done = 0)",
        params![run, instance.ordinal, instance.app],
    )?;
    if preempted > 0 {
        ctx.c.execute("UPDATE attempt_history SET finished_at=?3,message='attempt preempted' WHERE id=?1 AND attempt=?2",
            params![run,instance.ordinal,ctx.at])?;
        ctx.c.execute(
            "UPDATE run_trigger SET authority_term=NULL WHERE id=?1",
            [run],
        )?;
        // (1.1.0, P8) A handler attempt's key is refused once the attempt ends (SEC-302).
        super::handlers::attempt_ended(ctx, run)?;
    }
    // (1.1.0, P4) A preempted attempt puts its cron run back to `pending`.
    super::decl_cron::sync_run(ctx, &JobRunId(run.to_string()), None, None)?;
    Ok(())
}

/// The run's pinned execution settings. App handlers have no pinned run spec.
pub(crate) fn run_spec(c: &Connection, run: &str) -> Result<Option<super::RunSpec>> {
    let raw: Option<Option<String>> = c
        .query_row("SELECT spec FROM run WHERE id = ?1", [run], |r| r.get(0))
        .optional()?;
    raw.flatten()
        .map(|s| {
            serde_json::from_str(&s)
                .map_err(|e| Error::internal(format!("bad stored spec of run {run}: {e}")))
        })
        .transpose()
}

/// Only app handlers read their live job row. All other runs pin a spec at creation.
pub(crate) fn attempt_job(c: &Connection, app: &str, job: &str, run: &str) -> Result<Option<Job>> {
    if let Some(spec) = run_spec(c, run)? {
        return Ok(Some(spec.job));
    }
    if super::handlers::is_run_row(c, &JobRunId(run.to_string()))? {
        return Ok(db::get_typed::<Job>(c, Kind::Job, app, job)?.map(|(j, _)| j));
    }
    Ok(None)
}

impl super::StateReader {
    /// [`attempt_job`] (the machine's view of a job attempt).
    pub(crate) fn attempt_job(&self, app: &str, job: &str, run: &str) -> Result<Option<Job>> {
        self.read(|c| attempt_job(c, app, job, run))
    }
}

/// Cancellation fences future starts immediately. Keep any allocation until
/// the owner confirms the stop. Between attempts no dummy retry is created.
pub(crate) fn cancel(ctx: &Ctx<'_>, run: &JobRunId) -> Response {
    let r = get_run(ctx.c, run)?.ok_or_else(|| Error::not_found("unknown run"))?;
    if r.done {
        return Ok(Outcome::Ignored);
    }
    ctx.c
        .execute("UPDATE run SET stop=1 WHERE id=?1", [&run.0])?;
    super::handlers::attempt_ended(ctx, &run.0)?;
    let last: Option<(u32, String)> = ctx
        .c
        .query_row(
            "SELECT attempt,state FROM job_run WHERE id=?1 ORDER BY attempt DESC LIMIT 1",
            [&run.0],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?;
    if let Some((attempt, state)) = last {
        let instance = alloc::job_instance(&r.app, &r.job, run, attempt);
        if let Some(a) = db::get_alloc(ctx.c, &instance, u64::from(attempt))? {
            return alloc::stop_intent(ctx, &a);
        }
        if !terminal(state_parse(&state)) {
            return record_attempt(
                ctx,
                &r.app,
                &r.job,
                run,
                attempt,
                JobRunState::Cancelled,
                None,
                None,
            );
        }
    }
    ctx.c
        .execute("UPDATE run SET done=1 WHERE id=?1", [&run.0])?;
    super::decl_cron::sync_run(ctx, run, None, None)?;
    Ok(Outcome::Done)
}

struct RunRow {
    app: String,
    job: String,
    cron: Option<String>,
    scheduled_at: Option<i64>,
    stop: bool,
    done: bool,
}

fn get_run(c: &Connection, id: &JobRunId) -> Result<Option<RunRow>> {
    Ok(c.query_row(
        "SELECT app, job, cron, scheduled_at, stop, done FROM run WHERE id = ?1",
        [&id.0],
        |r| {
            Ok(RunRow {
                app: r.get(0)?,
                job: r.get(1)?,
                cron: r.get(2)?,
                scheduled_at: r.get(3)?,
                stop: r.get::<_, i64>(4)? != 0,
                done: r.get::<_, i64>(5)? != 0,
            })
        },
    )
    .optional()?)
}

#[allow(clippy::too_many_arguments)]
pub(crate) fn record_attempt(
    ctx: &Ctx<'_>,
    app: &str,
    job: &str,
    run: &JobRunId,
    attempt: u32,
    state: JobRunState,
    machine: Option<MachineId>,
    cron: Option<&CronOccurrenceRef>,
) -> Response {
    if attempt == 0 {
        return Err(Error::invalid("attempts are numbered from 1"));
    }
    if run.0.is_empty() || run.0.len() > 64 || run.0.contains('/') || run.0.contains('.') {
        return Err(Error::invalid("bad run id"));
    }
    let r = match get_run(ctx.c, run)? {
        Some(r) => r,
        None => {
            // G17_OneRunPerOccurrence: an occurrence's run is created with the occurrence.
            if cron.is_some() {
                return Err(violates(
                    "G17_OneRunPerOccurrence",
                    format!("run {run} is not the run of a recorded occurrence"),
                ));
            }
            // Handler and infrastructure runs can only be created by their event paths.
            if super::handlers::is_handler_run_id(&run.0) {
                return Err(Error::invalid("bad run id"));
            }
            let decl = super::decl_cron::by_job(ctx.c, app, job)?
                .ok_or_else(|| Error::not_found(format!("job {app}/{job}")))?;
            let spec = decl.spec()?;
            if !spec.on.is_empty() {
                return Err(Error::invalid("event jobs only accept committed events"));
            }
            let key = decl.key();
            if spec.schedule.is_some()
                && spec.overlap != "allow"
                && !busy_runs(ctx.c, &key)?.is_empty()
            {
                return Err(Error::conflict("a previous run of this job is unfinished"));
            }
            ctx.c.execute(
                "INSERT INTO run (id, app, job, cron, created_at) VALUES (?1, ?2, ?3, ?4, ?5)",
                params![run.0, app, job, key, ctx.at],
            )?;
            super::decl_cron::run_created(ctx, run, &decl)?;
            RunRow {
                app: app.into(),
                job: job.into(),
                cron: Some(key),
                scheduled_at: None,
                stop: false,
                done: false,
            }
        }
    };
    if r.app != app || r.job != job {
        return Err(Error::invalid(format!(
            "run {run} belongs to {}/{}",
            r.app, r.job
        )));
    }
    if r.done || (r.stop && state != JobRunState::Cancelled) {
        return Ok(Outcome::Ignored);
    }
    // A handler can outlive removal of its job until cancellation is confirmed.
    // Every other run must use the original pinned spec, including after a redeploy.
    let pinned = run_spec(ctx.c, &run.0)?;
    let responder = pinned.as_ref().is_some_and(|p| p.infrastructure);
    let event = pinned.as_ref().is_some_and(|p| p.family.is_some());
    let handler_run = pinned.is_none();
    let job_spec = match &pinned {
        Some(p) => Some(p.job.clone()),
        None if super::handlers::is_run_row(ctx.c, run)? => {
            db::get_typed::<Job>(ctx.c, Kind::Job, app, job)?.map(|(j, _)| j)
        }
        None => return Err(Error::internal(format!("run {run} has no pinned spec"))),
    };
    if let Some(c) = cron {
        if r.cron.as_deref() != Some(c.cron.as_str()) || r.scheduled_at != Some(c.scheduled_at) {
            return Err(violates(
                "G17_OneRunPerOccurrence",
                format!("run {run} belongs to another occurrence"),
            ));
        }
    }

    let last: Option<(i64, String)> = ctx
        .c
        .query_row(
            "SELECT attempt, state FROM job_run WHERE id = ?1 ORDER BY attempt DESC LIMIT 1",
            [&run.0],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?;
    let instance = alloc::job_instance(app, job, run, attempt);
    let mut previous_state = None;
    let new_attempt = match &last {
        Some((n, s)) if db::u(*n) == u64::from(attempt) => {
            let current = state_parse(s);
            if terminal(current) {
                // A terminal state never changes; a repeat is a no-op.
                return if current == state {
                    Ok(Outcome::Ignored)
                } else {
                    Err(Error::conflict(format!(
                        "attempt {attempt} of {run} already ended"
                    )))
                };
            }
            // Applying the same proposal twice never moves an attempt backwards.
            if current == state
                || (current == JobRunState::Running && state == JobRunState::Pending)
            {
                if machine.is_none() {
                    return Ok(Outcome::Ignored);
                }
            }
            previous_state = Some(current);
            false
        }
        Some((n, s)) if db::u(*n) + 1 == u64::from(attempt) => {
            // AttemptIdsDistinct: a new attempt follows one that failed, one that was
            // preempted (`cancelled` in a run that goes on, COR-019), or one whose machine is
            // removed; that one is then unknown. An attempt on a machine only committed
            // unreachable has not ended (FT-029): it waits for its machine's report.
            let prev = state_parse(s);
            let lost = !terminal(prev) && prev_machine_removed(ctx.c, run, db::u(*n))?;
            if !matches!(prev, JobRunState::Failed | JobRunState::Cancelled) && !lost {
                return Err(violates(
                    "AttemptIdsDistinct",
                    format!("attempt {n} of {run} has not ended"),
                ));
            }
            // AttemptsNeverOverlap: the earlier attempt's container must be gone (its stop
            // intent confirmed) before the next one is placed. A cancellation recorded as the
            // next attempt runs nothing and need not wait.
            let prev_attempt = u32::try_from(*n).unwrap_or(u32::MAX);
            if !handler_run
                && state != JobRunState::Cancelled
                && db::get_alloc(
                    ctx.c,
                    &alloc::job_instance(app, job, run, prev_attempt),
                    u64::from(prev_attempt),
                )?
                .is_some()
            {
                return Err(violates(
                    "AttemptsNeverOverlap",
                    format!("attempt {n} of {run} is still being stopped"),
                ));
            }
            if lost {
                ctx.c.execute(
                    "UPDATE job_run SET state = 'unknown' WHERE id = ?1 AND attempt = ?2",
                    params![run.0, n],
                )?;
            }
            true
        }
        None if attempt == 1 => true,
        _ => {
            return Err(violates(
                "AttemptIdsDistinct",
                format!("attempt {attempt} of {run} is out of sequence"),
            ));
        }
    };

    if new_attempt {
        // App handlers have their own retry policy.
        let retries = job_spec.as_ref().map(|j| j.retries).unwrap_or(0);
        // A preempted attempt (COR-019) does not count against the retries.
        let counted = u64::from(attempt).saturating_sub(preempted_attempts(ctx.c, run, attempt)?);
        if counted > u64::from(retries) + 1 && !handler_run {
            return Err(violates(
                "AttemptsBounded",
                format!("run {run} has used its {retries} retries"),
            ));
        }
        ctx.c.execute(
            "INSERT INTO job_run (id, attempt, state) VALUES (?1, ?2, ?3)",
            params![run.0, attempt, state_str(state)],
        )?;
        ctx.c.execute(
            "INSERT INTO job_attempt (id, attempt, machine, started_at) VALUES (?1, ?2, NULL, NULL)",
            params![run.0, attempt],
        )?;
        if !handler_run {
            ctx.c.execute(
                "INSERT INTO attempt_history(id,attempt,created_at) VALUES(?1,?2,?3)",
                params![run.0, attempt, ctx.at],
            )?;
        }
    } else if !(previous_state == Some(JobRunState::Running) && state == JobRunState::Pending) {
        ctx.c.execute(
            "UPDATE job_run SET state = ?3 WHERE id = ?1 AND attempt = ?2",
            params![run.0, attempt, state_str(state)],
        )?;
    }

    // Placement: an attempt placed on a machine holds an allocation (re-checked like
    // `Allocate`) until it ends.
    let placed: Option<String> = ctx.c.query_row(
        "SELECT machine FROM job_attempt WHERE id = ?1 AND attempt = ?2",
        params![run.0, attempt],
        |row| row.get(0),
    )?;
    if let (Some(m), None) = (machine, &placed) {
        if !terminal(state) && state != JobRunState::Unknown {
            let spec = job_spec
                .as_ref()
                .ok_or_else(|| Error::not_found(format!("job {app}/{job}")))?;
            let rec = alloc::eligible_machine(ctx.c, m)?;
            let app_spec = db::get_typed::<App>(ctx.c, Kind::App, "", app)?.map(|(a, _)| a);
            let mut placement = app_spec
                .as_ref()
                .map(|a| a.placement.clone())
                .unwrap_or_default();
            if !spec.requires.is_empty() {
                placement.selector = Some(MachineSelector {
                    labels: spec.requires.clone(),
                    ..Default::default()
                });
            }
            if event {
                super::event_jobs::check_placement(ctx, run, attempt)?;
            }
            let qty = alloc::resources_quantity(spec.resources.as_ref())?;
            if db::get_alloc(ctx.c, &instance, u64::from(attempt))?.is_none() {
                // 1.2.3: the label quotas of the run's cron or app (`state::quota`).
                super::quota::check(
                    ctx.c,
                    &instance,
                    &super::quota::need(spec.resources.as_ref()),
                )?;
                let secrets_app = if let Some(p) = &pinned {
                    let archs = &p.architectures;
                    let arch = crate::scheduler::model::machine_architecture(&rec.info);
                    if !archs.is_empty() && !archs.contains(&arch) {
                        return Err(Error::conflict(format!(
                            "{instance}: image {} supports {}, not machine {m}'s {arch}",
                            spec.image,
                            archs.join(", ")
                        )));
                    }
                    super::decl_cron::secrets_app(app, p)
                } else {
                    super::handlers::secrets_app(ctx.c, app, job)?
                };
                let ip = if handler_run || responder {
                    super::handlers::check_run_fit(ctx.c, &rec, &instance, qty)?
                } else {
                    alloc::check_fit(ctx.c, &rec, &instance, &placement, qty)?
                };
                alloc::insert_alloc(ctx, &instance, m, u64::from(attempt), "", qty, ip)?;
                super::secrets::pin_assignment(
                    ctx,
                    &instance,
                    u64::from(attempt),
                    Some(&secrets_app),
                    &spec.image,
                    spec.image_credentials.as_ref(),
                    &spec.files,
                    true,
                )?;
                super::job_mounts::configure(ctx, m, &instance, spec)?;
            }
            // Pull and placement time belong to pending. Start on the first running report.
            ctx.c.execute(
                "UPDATE job_attempt SET machine = ?3 WHERE id = ?1 AND attempt = ?2",
                params![run.0, attempt, m.to_string()],
            )?;
            if handler_run {
                // The run's key lasts until this attempt's timeout + 60 s.
                ctx.c.execute(
                    "UPDATE token SET expires_at = ?2 WHERE run = ?1",
                    params![
                        run.0,
                        super::handlers::key_expiry(job_spec.as_ref(), ctx.at)
                    ],
                )?;
            }
        }
    } else if let (Some(m), Some(p)) = (machine, &placed) {
        if &m.to_string() != p {
            return Err(Error::conflict(format!(
                "attempt {attempt} of {run} runs on {p}"
            )));
        }
    }
    if matches!(
        state,
        JobRunState::Running | JobRunState::Succeeded | JobRunState::Failed
    ) {
        ctx.c.execute("UPDATE job_attempt SET started_at=COALESCE(started_at,?3) WHERE id=?1 AND attempt=?2 AND machine IS NOT NULL",
            params![run.0,attempt,ctx.at])?;
    }
    // How the attempt's container ended, as its machine reported it just before (the
    // detail goes with the allocation below): its exit code and an OOM kill, or why it could
    // not start (a failed pull, say).
    let mut exit_report: Option<String> = None;
    if terminal(state) {
        let detail = super::rollout::detail(ctx.c, &instance, u64::from(attempt))?;
        // Whether the attempt's machine reported its container ended by itself.
        let exited = detail
            .as_ref()
            .is_some_and(|d| matches!(d.status.as_deref(), Some("failed" | "stopped")));
        exit_report = detail
            .filter(|d| d.status.as_deref() == Some("failed"))
            .and_then(|d| d.message);
        let allocation = db::get_alloc(ctx.c, &instance, u64::from(attempt))?;
        // (1.1.0, P8) HandlerOrphanFenced: a handler attempt that ends while its machine is
        // committed unreachable (the job pass failed or cancelled it there) may still run on
        // that machine. Its allocation is not deleted but gets a stop intent: it keeps its
        // place in the controller's handler reservation, the machine stops the container
        // when it reports again and its removal report deletes the row (or the machine's
        // removal does). The run's key is revoked below, the next attempt gets a fresh one
        // (`StartHandlerRun`), a late report about this attempt is refused (it has ended or
        // is no longer the latest), and the delivery log has one row per run, so the orphan
        // and the attempt after it are one delivery.
        let orphan = match &allocation {
            Some(a) if handler_run => {
                db::get_machine(ctx.c, a.machine)?.is_some_and(|m| !m.reachable)
            }
            _ => false,
        };
        // (1.1.0, COR-093) AttemptsNeverOverlap: an attempt failed while its container still
        // runs (its timeout passed) keeps its allocation as a stop intent. Its machine stops
        // the container and its removal report deletes the row; only then is the run's next
        // attempt placed (below and `jobs::job_pass`), so two attempts of one run never run
        // at once. A container that ended by itself (an exit the machine reported) has
        // nothing left to stop. Handler runs keep their own rule (`HandlerOrphanFenced`).
        let stopping = !handler_run
            && state == JobRunState::Failed
            && !exited
            && allocation
                .as_ref()
                .is_some_and(|a| a.state == AllocationState::Active);
        match &allocation {
            Some(a) if orphan || stopping => {
                alloc::stop_intent(ctx, a)?;
            }
            _ => db::delete_alloc(ctx.c, &instance, u64::from(attempt))?,
        }
        let retries = job_spec.as_ref().map(|j| j.retries).unwrap_or(0);
        let counted = u64::from(attempt).saturating_sub(preempted_attempts(ctx.c, run, attempt)?);
        let last_try = counted > u64::from(retries) || job_spec.is_none();
        // A failed handler attempt does not end its run: the handler task retries it or
        // gives up (`AckHandler`).
        let done = state != JobRunState::Failed || (last_try && !handler_run) || job_spec.is_none();
        if done {
            ctx.c
                .execute("UPDATE run SET done = 1 WHERE id = ?1", [&run.0])?;
        }
        if handler_run || responder {
            // The attempt ended: its key stops working now; a next attempt gets
            // its own (`StartHandlerRun`), so an orphan left on a lost controller holds none.
            super::tokens::revoke_run_keys(ctx, &run.0)?;
        }
        // A stop intent's row ends with its removal report (`alloc::delete_released`).
        if let Some(allocation) = allocation.filter(|_| !orphan && !stopping) {
            // The end of the attempt's reserved time is this commit of its terminal state, as
            // for any released allocation (`alloc::delete_released`), not the later removal of
            // its container.
            super::usage::stop_mark(ctx, &allocation)?;
            super::idle_episodes::after_release(ctx, allocation.machine)?;
            super::volume_receipts::retire(ctx, &allocation)?;
            super::cell_events::allocation_removed(ctx, allocation.machine)?;
        }
    }
    if !handler_run {
        let (message, exit_code) = match state {
            JobRunState::Failed => {
                failure_message(ctx, run, attempt, job_spec.as_ref(), exit_report.as_deref())?
            }
            JobRunState::Cancelled => (Some("the run was cancelled".to_string()), None),
            _ => (None, None),
        };
        if terminal(state) {
            let code = if state == JobRunState::Succeeded {
                Some(0)
            } else {
                exit_code
            };
            ctx.c.execute("UPDATE attempt_history SET finished_at=?3, message=?4, exit_code=?5 WHERE id=?1 AND attempt=?2",
                params![run.0,attempt,ctx.at,message,code])?;
            if event {
                let retry_at = ctx
                    .at
                    .saturating_add(crate::jobs::next_attempt_delay(attempt).as_millis() as i64);
                ctx.c.execute(
                    "UPDATE run_trigger SET retry_at=?2,authority_term=NULL WHERE id=?1",
                    params![run.0, retry_at],
                )?;
            }
        }
        super::decl_cron::sync_run(ctx, run, message, exit_code)?;
    }
    Ok(Outcome::Done)
}

/// (1.1.0, P4) Why attempt `attempt` of `run` failed and its exit code: its timeout passed
/// (the daemon stopped it: no exit code), its machine was removed, or its container ended
/// as its machine reported (`exit` is that report: the exit code and an OOM kill, or why the
/// container could not start; only an exit report carries an exit code).
fn failure_message(
    ctx: &Ctx<'_>,
    run: &JobRunId,
    attempt: u32,
    job: Option<&Job>,
    exit: Option<&str>,
) -> Result<(Option<String>, Option<i64>)> {
    failure_reason(ctx, run, attempt, job).map(|reason| match (reason, exit) {
        (Some(reason), _) => (Some(reason), None),
        (None, Some(exit)) => (Some(exit.to_string()), super::rollout::exit_code(exit)),
        (None, None) => (Some(format!("attempt {attempt} ended with an error")), None),
    })
}

/// A failure the committed state explains by itself: a timeout or a removed machine.
fn failure_reason(
    ctx: &Ctx<'_>,
    run: &JobRunId,
    attempt: u32,
    job: Option<&Job>,
) -> Result<Option<String>> {
    let started: Option<Option<i64>> = ctx
        .c
        .query_row(
            "SELECT started_at FROM job_attempt WHERE id = ?1 AND attempt = ?2",
            params![run.0, attempt],
            |r| r.get(0),
        )
        .optional()?;
    let limit = job
        .and_then(|j| j.timeout.as_deref())
        .and_then(|t| parse_duration(t).ok())
        .map(|d| i64::try_from(d.as_millis()).unwrap_or(i64::MAX));
    if let (Some(limit), Some(Some(started))) = (limit, started) {
        if ctx.at.saturating_sub(started) >= limit {
            return Ok(Some(format!("the run timed out after {limit} ms")));
        }
    }
    if prev_machine_removed(ctx.c, run, u64::from(attempt))? {
        return Ok(Some(
            "the machine running the attempt was removed".to_string(),
        ));
    }
    Ok(None)
}
