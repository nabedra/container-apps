//! Owner: A. Crons and job runs: `RecordCronOccurrence`, `SetCronPaused`,
//! `RecordJobAttempt`. Spec `specs/cron` (C02–C09), rule "Cron pass".
//!
//! A run is busy (running or unknown, for `forbid` and `replace`) until it is done: an
//! attempt succeeded or was cancelled, or the last allowed attempt failed.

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

/// The run id of an occurrence, decided in `apply` so two leaders can never create two runs
/// for one occurrence (G17_OneRunPerOccurrence).
pub fn occurrence_run_id(cron: &str, scheduled_at: Millis) -> JobRunId {
    let d = ring::digest::digest(
        &ring::digest::SHA256,
        format!("{cron}\0{scheduled_at}").as_bytes(),
    );
    JobRunId(format!("cron-{}", hex::encode(&d.as_ref()[..16])))
}

fn cron_state(c: &Connection, cron: &str) -> Result<(bool, Millis)> {
    Ok(c.query_row(
        "SELECT paused, cursor FROM cron_state WHERE cron = ?1",
        [cron],
        |r| Ok((r.get::<_, i64>(0)? != 0, r.get::<_, i64>(1)?)),
    )
    .optional()?
    .unwrap_or((false, 0)))
}

fn busy_runs(c: &Connection, cron: &str) -> Result<Vec<String>> {
    let mut st = c.prepare_cached("SELECT id FROM run WHERE cron = ?1 AND done = 0")?;
    let rows = st.query_map([cron], |r| r.get::<_, String>(0))?;
    Ok(rows.collect::<rusqlite::Result<_>>()?)
}

pub(crate) fn record_occurrence(
    ctx: &Ctx<'_>,
    cron: &str,
    scheduled_at: Millis,
    skipped: bool,
) -> Response {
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
    let busy = busy_runs(ctx.c, cron)?;
    // ForbidNeverOverlaps: under forbid, a running or unknown run turns this into a skip.
    let skip = skipped || (spec.concurrency == Concurrency::Forbid && !busy.is_empty());
    if skip {
        ctx.c.execute(
            "INSERT INTO cron_occurrence (cron, scheduled_at, job_run) VALUES (?1, ?2, NULL)",
            params![cron, scheduled_at],
        )?;
        return Ok(Outcome::Done);
    }
    if db::get_resource(ctx.c, Kind::Job, app, &spec.job)?.is_none() {
        return Err(Error::invalid(format!(
            "cron {cron:?} names unknown job {:?}",
            spec.job
        )));
    }
    // ReplaceStopsBeforeStart: stop intent on the busy runs; the new run's first attempt
    // commits only once they are done (record_attempt).
    if spec.concurrency == Concurrency::Replace && !busy.is_empty() {
        ctx.c.execute(
            "UPDATE run SET stop = 1 WHERE cron = ?1 AND done = 0",
            [cron],
        )?;
    }
    let run = occurrence_run_id(cron, scheduled_at);
    ctx.c.execute(
        "INSERT INTO run (id, app, job, cron, scheduled_at, created_at) VALUES (?1, ?2, ?3, ?4, ?5, ?6)",
        params![run.0, app, spec.job, cron, scheduled_at, ctx.at],
    )?;
    ctx.c.execute(
        "INSERT INTO cron_occurrence (cron, scheduled_at, job_run) VALUES (?1, ?2, ?3)",
        params![cron, scheduled_at, run.0],
    )?;
    Ok(Outcome::Done)
}

/// Resume records the resume time as the cursor, so nothing before it fires (no backfill).
pub(crate) fn set_paused(ctx: &Ctx<'_>, cron: &str, paused: bool) -> Response {
    let (app, name) = split_cron(cron)?;
    if db::get_resource(ctx.c, Kind::Cron, app, name)?.is_none() {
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
    Ok(Outcome::Done)
}

/// Whether the machine of attempt `n` is committed unreachable or removed.
fn prev_machine_lost(c: &Connection, run: &JobRunId, n: u64) -> Result<bool> {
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
    Ok(db::get_machine(c, id)?
        .map(|r| !r.reachable)
        .unwrap_or(true))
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
    let job_spec = db::get_typed::<Job>(ctx.c, Kind::Job, app, job)?.map(|(j, _)| j);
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
            if job_spec.is_none() {
                return Err(Error::not_found(format!("job {app}/{job}")));
            }
            ctx.c.execute(
                "INSERT INTO run (id, app, job, created_at) VALUES (?1, ?2, ?3, ?4)",
                params![run.0, app, job, ctx.at],
            )?;
            RunRow {
                app: app.into(),
                job: job.into(),
                cron: None,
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
            // AttemptIdsDistinct: a new attempt follows one that ended, or one whose machine
            // is committed unreachable (or removed); that one is then unknown.
            let prev = state_parse(s);
            let lost = !terminal(prev) && prev_machine_lost(ctx.c, run, db::u(*n))?;
            if !matches!(prev, JobRunState::Failed | JobRunState::Unknown) && !lost {
                return Err(violates(
                    "AttemptIdsDistinct",
                    format!("attempt {n} of {run} has not ended"),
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
        if r.done {
            return Err(Error::conflict(format!("run {run} is finished")));
        }
        if r.stop && state != JobRunState::Cancelled {
            return Err(violates(
                "ReplaceStopsBeforeStart",
                format!("run {run} is being stopped"),
            ));
        }
        // AttemptsBounded: 1 + retries attempts at most.
        let retries = job_spec.as_ref().map(|j| j.retries).unwrap_or(0);
        if u64::from(attempt) > u64::from(retries) + 1 {
            return Err(violates(
                "AttemptsBounded",
                format!("run {run} has used its {retries} retries"),
            ));
        }
        // ReplaceStopsBeforeStart: every other run of the cron must be done first.
        if let (Some(c), false) = (&r.cron, state == JobRunState::Cancelled) {
            let (capp, cname) = split_cron(c)?;
            let replace = db::get_typed::<Cron>(ctx.c, Kind::Cron, capp, cname)?
                .map(|(s, _)| s.concurrency == Concurrency::Replace)
                .unwrap_or(false);
            if replace && busy_runs(ctx.c, c)?.iter().any(|id| id != &run.0) {
                return Err(violates(
                    "ReplaceStopsBeforeStart",
                    format!("an earlier run of {c} is still running"),
                ));
            }
        }
        ctx.c.execute(
            "INSERT INTO job_run (id, attempt, state) VALUES (?1, ?2, ?3)",
            params![run.0, attempt, state_str(state)],
        )?;
        ctx.c.execute(
            "INSERT INTO job_attempt (id, attempt, machine, started_at) VALUES (?1, ?2, NULL, NULL)",
            params![run.0, attempt],
        )?;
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
            let placement = db::get_typed::<App>(ctx.c, Kind::App, "", app)?
                .map(|(a, _)| a.placement)
                .unwrap_or_default();
            let qty = alloc::resources_quantity(spec.resources.as_ref())?;
            if db::get_alloc(ctx.c, &instance, u64::from(attempt))?.is_none() {
                let ip = alloc::check_fit(ctx.c, &rec, &instance, &placement, qty)?;
                alloc::insert_alloc(ctx, &instance, m, u64::from(attempt), "", qty, ip)?;
            }
            // `started_at` is when the attempt was placed (timeouts count from it).
            ctx.c.execute(
                "UPDATE job_attempt SET machine = ?3, started_at = ?4 WHERE id = ?1 AND attempt = ?2",
                params![run.0, attempt, m.to_string(), ctx.at],
            )?;
        }
    } else if let (Some(m), Some(p)) = (machine, &placed) {
        if &m.to_string() != p {
            return Err(Error::conflict(format!(
                "attempt {attempt} of {run} runs on {p}"
            )));
        }
    }
    if state == JobRunState::Running && previous_state != Some(JobRunState::Running) {
        ctx.event(
            event_type::JOB_STARTED,
            serde_json::json!({ "app": app, "job": job, "run": run.0, "attempt": attempt }),
        )?;
    }
    if terminal(state) {
        db::delete_alloc(ctx.c, &instance, u64::from(attempt))?;
        let retries = job_spec.as_ref().map(|j| j.retries).unwrap_or(0);
        let last_try = u64::from(attempt) > u64::from(retries) || job_spec.is_none();
        let done = state != JobRunState::Failed || last_try;
        let data = serde_json::json!({
            "app": app, "job": job, "run": run.0, "attempt": attempt, "final": done
        });
        if done {
            ctx.c
                .execute("UPDATE run SET done = 1 WHERE id = ?1", [&run.0])?;
        }
        let t = match state {
            JobRunState::Succeeded => event_type::JOB_COMPLETED,
            JobRunState::Cancelled => event_type::JOB_CANCELLED,
            _ => event_type::JOB_FAILED,
        };
        ctx.event(t, data)?;
    }
    Ok(Outcome::Done)
}
