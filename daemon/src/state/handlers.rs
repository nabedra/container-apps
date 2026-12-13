//! Owner: P8 (handlers). `StartHandlerRun` and `AckHandler` (`handler_cursor`, `run` rows
//! with `event_seq`, per-run token), and `applies(event)` for the retry rule (change-map 2.6).
//!
//! An app with handlers has one durable cursor (`handler_cursor`): `seq` is the last event the
//! app is done with, `run` the handler run in flight (at most one per app: v2.md §15, runs go
//! one at a time in event order). A run is an ordinary job run (`run` row, cron `NULL`,
//! `event_seq` set) whose id starts with [`RUN_PREFIX`]; the job pass places and times out
//! its attempts on controllers (`scheduler::handler_rule`), and the leader's `HandlerTask`
//! (`crate::handlers`) decides everything else:
//!
//! - `StartHandlerRun` with no run in flight starts a run for the next event after the cursor
//!   that one of the app's handlers selects (the cursor moves to just before that event); with
//!   the run in flight whose latest attempt failed or was preempted (a drain or leave of its
//!   controller, COR-019), it starts that run's next attempt. Either
//!   way it brings the run's key (`HandlerRunKey`, sealed with the data key: no plaintext in
//!   the log), replacing the previous one, valid until the attempt's `timeout` + 60 s.
//! - `AckHandler` ends the run in flight: `succeeded` (an attempt exited 0) and `gave_up` move
//!   the cursor past the event; `stopped` (the app was stopped) stops the run and leaves the
//!   cursor before the event, so it is delivered again in a new run once the app starts. The
//!   run's key is revoked in the same entry.
//!
//! A handler sees only events committed after it was deployed (`handler.since`). The delivery
//! log (`handler_delivery`, `apps.deliveries`) has one row per run.
//!
//! A controller running an attempt that is committed unreachable does not hold the app's
//! dispatch: the job pass fails that attempt at once (cron attempts there stay `unknown`,
//! FT-029), the handler task starts the next one elsewhere after its backoff with a fresh
//! key, and the orphan keeps its allocation as a stop intent until its controller confirms
//! the container removed or is removed (`HandlerOrphanFenced`, `state::jobs`). Every ended
//! attempt revokes the run's key in the entry that ends it (failed, timed out, cancelled,
//! preempted: [`attempt_ended`], lost with a removed machine: [`machine_removed`]), so an
//! orphan that runs on can no longer call the cluster, and only `StartHandlerRun` gives the
//! next attempt a key.
//! `AttemptIdsDistinct` is unchanged: a new attempt still follows only an ended one.

use super::apply::{Ctx, violates};
use super::{StateReader, db};
use crate::error::{Error, Result};
use crate::types::*;
use crate::v2::wire::Scope;
use rusqlite::{Connection, OptionalExtension, params};
use serde_json::Value;
use std::collections::BTreeSet;

/// Every handler run id starts with this and nothing else creates a run with it
/// (`jobs::record_attempt` refuses), so an instance `<job>.<run>` names a handler run exactly.
pub const RUN_PREFIX: &str = "hr-";
/// Attempts of an event that has no "still applies" rule (v2.md §15, same as webhooks).
pub const MAX_ATTEMPTS: u32 = 10;
/// A run key stays valid this long after its attempt's `timeout` (v2.md §15).
const KEY_GRACE_MS: Millis = 60_000;
/// Finished deliveries kept per app (the newest), and for how long at most.
const KEEP_DELIVERIES: i64 = 1000;
const KEEP_DELIVERY_MS: Millis = 7 * 24 * 3600 * 1000;

/// Whether `run` is the id of a handler run.
pub fn is_handler_run_id(run: &str) -> bool {
    run.starts_with(RUN_PREFIX)
}

/// Whether `instance` (`app/<job>.<run>/<attempt>`) is an attempt of a handler run.
pub fn is_handler_run(instance: &InstanceId) -> bool {
    instance
        .pod
        .split_once('.')
        .is_some_and(|(_, run)| is_handler_run_id(run))
}

/// Whether a handler's `event` (a type or `"<prefix>.*"`) selects `event_type`. Only types of
/// the 1.1.0 catalog are ever delivered (a removed 1.0.0 type an engine path still commits
/// starts nothing).
pub fn pattern_matches(pattern: &str, event_type: &str) -> bool {
    if !event_type::CURRENT.contains(&event_type) {
        return false;
    }
    pattern == event_type
        || pattern.strip_suffix(".*").is_some_and(|prefix| {
            event_type
                .strip_prefix(prefix)
                .is_some_and(|rest| rest.starts_with('.'))
        })
}

/// One handler of an app (`handler` row).
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct HandlerRow {
    pub job: String,
    pub event: String,
    /// The last event committed before the handler was deployed.
    pub since: u64,
}

/// The handler of `handlers` that gets event `seq` of `event_type`: an exact type beats a
/// `prefix.*` pattern; only handlers deployed before the event count (v2.md §15).
pub fn select<'a>(
    handlers: &'a [HandlerRow],
    event_type: &str,
    seq: u64,
) -> Option<&'a HandlerRow> {
    let live = || handlers.iter().filter(move |h| h.since < seq);
    live()
        .find(|h| h.event == event_type && pattern_matches(&h.event, event_type))
        .or_else(|| {
            live().find(|h| h.event.ends_with(".*") && pattern_matches(&h.event, event_type))
        })
}

/// The scope of a run's key: `infrastructure` for `capacity.*`, `machine.*` and `volume.*`
/// handlers (or one of their types), `read` otherwise; never `admin` (v2.md §15).
pub fn key_scope(event: &str) -> Scope {
    match event.split('.').next().unwrap_or_default() {
        "capacity" | "machine" | "volume" => Scope::Infrastructure,
        _ => Scope::Read,
    }
}

/// User-issued infrastructure keys use the standard route gate. An attempt
/// key is narrower: one action and the target named by the committed event.
pub(super) fn check_action(
    c: &Connection,
    id: &TokenId,
    term: u64,
    at: Millis,
    command: &Command,
) -> Result<()> {
    let deny = || Error::forbidden("infrastructure action not authorized");
    let token = super::tokens::get_record(c, id)?.ok_or_else(deny)?;
    if !token.usable(at) || token.scope() != Some(Scope::Infrastructure) {
        return Err(deny());
    }
    let (method, path, machine) = match command {
        Command::StartDrain { machine, .. } => (
            "POST",
            format!("/v3/machines/{machine}:drain"),
            Some(*machine),
        ),
        Command::RemoveMachine { id, force: false }
        | Command::SetMachineState {
            id,
            state: Some(OperationalState::Leaving),
            ..
        } => ("DELETE", format!("/v3/machines/{id}"), Some(*id)),
        Command::RemoveMachine { id, .. } if token.run.is_none() => {
            ("DELETE", format!("/v3/machines/{id}"), Some(*id))
        }
        Command::PutToken { v2: Some(v), .. }
            if v.created_by.as_ref() == Some(id) && v.scope == Scope::JoinAsWorker.as_str() =>
        {
            ("POST", "/v3/machines:invite".to_string(), None)
        }
        Command::ConfirmToken { id: target, by } if by == id => {
            ("POST", format!("/v3/tokens/{target}:confirm"), None)
        }
        _ => return Err(deny()),
    };
    if let Some(machine) = machine
        && super::machines::is_controller(c, machine)?
    {
        return Err(deny());
    }
    authorize_run_in_term(c, id, term, method, &path)?;
    if let Command::StartDrain { machine, .. } = command {
        super::shortage::check_floor_drain(c, *machine)?;
    }
    Ok(())
}

pub(crate) fn authorize_run(c: &Connection, id: &TokenId, method: &str, path: &str) -> Result<()> {
    authorize(c, id, None, method, path)
}

pub(crate) fn authorize_run_in_term(
    c: &Connection,
    id: &TokenId,
    term: u64,
    method: &str,
    path: &str,
) -> Result<()> {
    authorize(c, id, Some(term), method, path)
}

fn authorize(
    c: &Connection,
    id: &TokenId,
    term: Option<u64>,
    method: &str,
    path: &str,
) -> Result<()> {
    let deny = || Error::forbidden("outside responder attempt scope");
    let token = super::tokens::get_record(c, id)?.ok_or_else(deny)?;
    let Some(run) = token.run else { return Ok(()) };
    let raw: String = c
        .query_row(
            "SELECT t.event FROM run_trigger t JOIN run r USING(id)
        WHERE t.id=?1 AND t.authority_term IS NOT NULL AND r.done=0 AND r.stop=0
         AND (?2 IS NULL OR t.authority_term=?2)",
            params![run, term.map(db::i)],
            |r| r.get(0),
        )
        .optional()?
        .ok_or_else(deny)?;
    let event: Event = serde_json::from_str(&raw)?;
    let parts: Vec<_> = path.trim_matches('/').split('/').collect();
    let permitted = match (event.event_type.as_str(), method, parts.as_slice()) {
        (_, "GET", ["v3", "info"]) => true,
        (
            event_type::CAPACITY_NEEDED | event_type::MACHINE_IDLE,
            "GET",
            ["v3", "machine-scale"],
        ) => true,
        (event_type::CAPACITY_NEEDED, "POST", ["v3", "machines:invite"]) => true,
        (event_type::CAPACITY_NEEDED, "POST", ["v3", "tokens", target]) => {
            target.ends_with(":confirm")
        }
        (
            event_type::CAPACITY_NEEDED,
            "GET",
            ["v3", "machines"] | ["v3", "cluster", "resources" | "status"],
        ) => true,
        (
            event_type::MACHINE_IDLE,
            "GET",
            ["v3", "machines", machine] | ["v3", "machines", machine, "drain"],
        )
        | (event_type::MACHINE_IDLE, "DELETE", ["v3", "machines", machine]) => {
            event.data["machine_id"] == *machine
        }
        (event_type::MACHINE_IDLE, "POST", ["v3", "machines", target]) => target
            .strip_suffix(":drain")
            .is_some_and(|m| event.data["machine_id"] == m),
        (kind, "GET", ["v3", "volumes"]) => kind.starts_with("volume."),
        (kind, "POST", ["v3", "volumes", target]) => {
            target.rsplit_once(':').is_some_and(|(request, verb)| {
                kind.starts_with("volume.")
                    && event.data["request_id"] == request
                    && matches!(verb, "failed" | "done")
            })
        }
        _ => false,
    };
    if permitted { Ok(()) } else { Err(deny()) }
}

/// The state of a handler run, from its `run` row and its latest attempt.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct HandlerRunState {
    pub run: String,
    pub job: String,
    pub event_seq: u64,
    pub done: bool,
    pub stop: bool,
    /// The latest attempt (0 before the first).
    pub attempt: u32,
    pub state: Option<JobRunState>,
    /// Attempts that count against the limit: a preempted one (drain, COR-019) does not.
    pub counted: u32,
}

/// One app with handlers, as the leader's `HandlerTask` sees it.
#[derive(Clone, Debug)]
pub struct HandlerApp {
    pub app: String,
    pub stopped: bool,
    pub cursor: u64,
    pub handlers: Vec<HandlerRow>,
    pub run: Option<HandlerRunState>,
}

fn handler_rows(c: &Connection, app: &str) -> Result<Vec<HandlerRow>> {
    let mut st =
        c.prepare_cached("SELECT job, event, since FROM handler WHERE app = ?1 ORDER BY job")?;
    let rows = st.query_map([app], |r| {
        Ok(HandlerRow {
            job: r.get(0)?,
            event: r.get(1)?,
            since: db::u(r.get(2)?),
        })
    })?;
    Ok(rows.collect::<rusqlite::Result<_>>()?)
}

fn cursor_row(c: &Connection, app: &str) -> Result<Option<(u64, Option<String>)>> {
    Ok(c.query_row(
        "SELECT seq, run FROM handler_cursor WHERE app = ?1",
        [app],
        |r| Ok((db::u(r.get(0)?), r.get(1)?)),
    )
    .optional()?)
}

fn run_state(c: &Connection, run: &str) -> Result<Option<HandlerRunState>> {
    let row = c
        .query_row(
            "SELECT r.job, r.event_seq, r.done, r.stop, j.attempt, j.state,
                    (SELECT COUNT(*) FROM job_run p WHERE p.id = r.id AND p.attempt < j.attempt
                       AND p.state = 'cancelled')
             FROM run r
             LEFT JOIN job_run j ON j.id = r.id
                  AND j.attempt = (SELECT MAX(attempt) FROM job_run WHERE id = r.id)
             WHERE r.id = ?1 AND r.event_seq IS NOT NULL",
            [run],
            |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, i64>(1)?,
                    r.get::<_, i64>(2)? != 0,
                    r.get::<_, i64>(3)? != 0,
                    r.get::<_, Option<i64>>(4)?,
                    r.get::<_, Option<String>>(5)?,
                    r.get::<_, Option<i64>>(6)?,
                ))
            },
        )
        .optional()?;
    Ok(
        row.map(|(job, seq, done, stop, attempt, state, preempted)| {
            let attempt = attempt.and_then(|a| u32::try_from(a).ok()).unwrap_or(0);
            let preempted = preempted.and_then(|a| u32::try_from(a).ok()).unwrap_or(0);
            HandlerRunState {
                run: run.to_string(),
                job,
                event_seq: db::u(seq),
                done,
                stop,
                attempt,
                state: state.as_deref().map(super::jobs::state_parse),
                counted: attempt.saturating_sub(preempted),
            }
        }),
    )
}

fn event_row(c: &Connection, seq: u64) -> Result<Option<Event>> {
    let row = c
        .query_row(
            "SELECT type, ts, data FROM event WHERE seq = ?1",
            [db::i(seq)],
            |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, i64>(1)?,
                    r.get::<_, String>(2)?,
                ))
            },
        )
        .optional()?;
    row.map(|(event_type, ts, data)| {
        Ok(Event {
            seq,
            event_type,
            ts,
            data: serde_json::from_str(&data)?,
        })
    })
    .transpose()
}

fn app_stopped(c: &Connection, app: &str) -> Result<bool> {
    Ok(db::get_typed::<App>(c, Kind::App, "", app)?.is_some_and(|(a, _)| a.stopped))
}

/// Only the most recent notice for the same still-open operation is actionable.
pub(super) fn volume_applies(c: &Connection, e: &Event) -> Result<bool> {
    let Some(op) = e.event_type.strip_prefix("volume.") else {
        return Ok(false);
    };
    Ok(c.query_row(
        "SELECT EXISTS(SELECT 1 FROM volume_operation o JOIN volume_v2 v USING(volume_id)
        WHERE o.volume_id=?1 AND o.request_id=?2 AND o.current=1 AND o.receipt IS NULL
          AND o.op=?3 AND v.pending_op=o.op AND v.pending_event=?4 AND v.state!='failed')",
        params![
            e.data["volume_id"].as_str(),
            e.data["request_id"].as_str(),
            op,
            db::i(e.seq)
        ],
        |r| r.get(0),
    )?)
}

/// A fresh handler run id, decided in apply so a replayed proposal never makes two runs.
fn new_run_id(app: &str, event_seq: u64, idx: LogIndex) -> JobRunId {
    let d = ring::digest::digest(
        &ring::digest::SHA256,
        format!("{app}\0{event_seq}\0{idx}").as_bytes(),
    );
    JobRunId(format!("{RUN_PREFIX}{}", hex::encode(&d.as_ref()[..8])))
}

/// The `timeout` of a handler's job row, in ms (default 5 minutes).
fn timeout_ms(job: Option<&Job>) -> Millis {
    job.and_then(|j| j.timeout.as_deref())
        .and_then(|t| parse_duration(t).ok())
        .and_then(|d| Millis::try_from(d.as_millis()).ok())
        .unwrap_or(300_000)
}

/// When a run key given or refreshed now stops working: the attempt's `timeout` + 60 s.
pub(crate) fn key_expiry(job: Option<&Job>, at: Millis) -> Millis {
    at.saturating_add(timeout_ms(job))
        .saturating_add(KEY_GRACE_MS)
}

/// `StartHandlerRun`.
pub(crate) fn start_run(
    ctx: &Ctx<'_>,
    app: &str,
    event_seq: u64,
    job: &str,
    key: &HandlerRunKey,
) -> Response {
    let c = ctx.c;
    let Some((cursor, in_flight)) = cursor_row(c, app)? else {
        return Err(Error::conflict(format!("app {app:?} has no handlers")));
    };
    let handlers = handler_rows(c, app)?;
    let Some(handler) = handlers.iter().find(|h| h.job == job) else {
        return Err(Error::conflict(format!("app {app:?} has no handler {job}")));
    };
    let event = event_row(c, event_seq)?
        .ok_or_else(|| Error::conflict(format!("event {event_seq} is not retained")))?;
    if select(&handlers, &event.event_type, event_seq).map(|h| h.job.as_str()) != Some(job) {
        return Err(Error::invalid(format!(
            "event {event_seq} ({}) does not go to handler {job} of app {app:?}",
            event.event_type
        )));
    }
    let spec = db::get_typed::<Job>(c, Kind::Job, app, job)?.map(|(j, _)| j);
    let expires = key_expiry(spec.as_ref(), ctx.at);
    if let Some(run) = in_flight {
        // The next attempt of the run in flight, after its latest attempt failed or was
        // preempted (`cancelled` in a run that goes on: its machine drained or left, COR-019).
        // Every attempt gets a key of its own (v2.md §15, SEC-302): the next one is never
        // placed with the key of the one before.
        let st = run_state(c, &run)?
            .ok_or_else(|| Error::internal(format!("handler run {run} has no run row")))?;
        if st.event_seq != event_seq || st.job != job {
            return Err(violates(
                "OneHandlerRunPerApp",
                format!("app {app:?} has run {run} in flight"),
            ));
        }
        if st.done
            || st.stop
            || !matches!(st.state, Some(JobRunState::Failed | JobRunState::Cancelled))
        {
            return Err(Error::conflict(format!(
                "run {run} has no ended attempt to follow"
            )));
        }
        super::tokens::revoke_run_keys(ctx, &run)?;
        super::tokens::put_run_key(ctx, key, key_scope(&handler.event), &run, expires)?;
        super::jobs::record_attempt(
            ctx,
            app,
            job,
            &JobRunId(run.clone()),
            st.attempt.saturating_add(1),
            JobRunState::Pending,
            None,
            None,
        )?;
        return Ok(Outcome::HandlerRun { run });
    }
    if event_seq <= cursor {
        return Err(Error::conflict(format!(
            "app {app:?} is done with event {event_seq}"
        )));
    }
    if app_stopped(c, app)? {
        return Err(Error::conflict(format!("app {app:?} is stopped")));
    }
    // One at a time: a run that is still being stopped blocks the next one.
    let busy: bool = c.query_row(
        "SELECT EXISTS(SELECT 1 FROM run WHERE app = ?1 AND event_seq IS NOT NULL AND done = 0)",
        [app],
        |r| r.get(0),
    )?;
    if busy {
        return Err(violates(
            "OneHandlerRunPerApp",
            format!("a handler run of app {app:?} is still ending"),
        ));
    }
    let run = new_run_id(app, event_seq, ctx.idx);
    c.execute(
        "INSERT INTO run (id, app, job, cron, created_at, event_seq) VALUES (?1, ?2, ?3, NULL, ?4, ?5)",
        params![run.0, app, job, ctx.at, db::i(event_seq)],
    )?;
    super::tokens::put_run_key(ctx, key, key_scope(&handler.event), &run.0, expires)?;
    super::jobs::record_attempt(ctx, app, job, &run, 1, JobRunState::Pending, None, None)?;
    c.execute(
        "UPDATE handler_cursor SET seq = ?2, run = ?3 WHERE app = ?1",
        params![app, db::i(event_seq - 1), run.0],
    )?;
    c.execute(
        "INSERT INTO handler_delivery (run, app, event_seq, idx, state, message, finished_at)
         VALUES (?1, ?2, ?3, ?4, 'pending', NULL, NULL)",
        params![run.0, app, db::i(event_seq), db::i(ctx.idx)],
    )?;
    Ok(Outcome::HandlerRun { run: run.0 })
}

/// Called by `apply` where an attempt of job run `run` ends outside `jobs::record_attempt`
/// (which revokes on every terminal state itself): preempted by the drain or leave of its
/// machine (`jobs::allocation_released`). A handler run's key is refused from that moment
/// (v2.md §15, SEC-302); the attempt after it gets a new one (`StartHandlerRun`).
pub(crate) fn attempt_ended(ctx: &Ctx<'_>, run: &str) -> Result<()> {
    if is_handler_run_id(run) {
        super::tokens::revoke_run_keys(ctx, run)?;
    }
    Ok(())
}

/// Called by `apply` when machine `machine` is removed: the attempts of handler runs still
/// going there are lost with it, and their keys are refused from that moment (v2.md §15); the
/// job pass then records them failed and the handler task starts the next attempt elsewhere
/// with a new key.
pub(crate) fn machine_removed(ctx: &Ctx<'_>, machine: MachineId) -> Result<()> {
    let runs: Vec<String> = {
        let mut st = ctx.c.prepare_cached(
            "SELECT DISTINCT a.id FROM job_attempt a
               JOIN job_run j ON j.id = a.id AND j.attempt = a.attempt
             WHERE a.machine = ?1 AND j.state IN ('pending', 'running', 'unknown')",
        )?;
        st.query_map([machine.to_string()], |r| r.get(0))?
            .collect::<rusqlite::Result<_>>()?
    };
    for run in runs.iter().filter(|r| is_handler_run_id(r)) {
        super::tokens::revoke_run_keys(ctx, run)?;
    }
    Ok(())
}

/// `AckHandler`.
pub(crate) fn ack(ctx: &Ctx<'_>, app: &str, seq: u64, outcome: HandlerOutcome) -> Response {
    let c = ctx.c;
    let Some((_, Some(run))) = cursor_row(c, app)? else {
        return Ok(Outcome::Ignored);
    };
    let st = run_state(c, &run)?
        .ok_or_else(|| Error::internal(format!("handler run {run} has no run row")))?;
    if st.event_seq != seq {
        return Err(Error::conflict(format!(
            "run {run} in flight is for event {}, not {seq}",
            st.event_seq
        )));
    }
    let handler = handler_rows(c, app)?.into_iter().find(|h| h.job == st.job);
    let (state, message) = match outcome {
        HandlerOutcome::Succeeded => {
            if st.state != Some(JobRunState::Succeeded) {
                return Err(Error::conflict(format!(
                    "no attempt of run {run} succeeded"
                )));
            }
            ("delivered", None)
        }
        HandlerOutcome::GaveUp => {
            let going = !st.done
                && matches!(
                    st.state,
                    None | Some(JobRunState::Pending | JobRunState::Running | JobRunState::Unknown)
                );
            let message = if handler.is_none() {
                "the handler was removed".to_string()
            } else if st.state == Some(JobRunState::Cancelled) && st.done {
                "the run was cancelled".to_string()
            } else if going && event_row(c, seq)?.is_some() {
                return Err(Error::conflict(format!("run {run} is still going")));
            } else if matches!(
                event_row(c, seq)?.map(|e| e.event_type),
                Some(t) if t == event_type::CAPACITY_NEEDED
                    || t == event_type::MACHINE_IDLE
                    || t.starts_with("volume.")
            ) {
                format!(
                    "the event no longer applies; {} attempt(s) failed",
                    st.counted
                )
            } else if event_row(c, seq)?.is_none() {
                "the event is no longer retained".to_string()
            } else {
                format!("gave up after {} failed attempt(s)", st.counted)
            };
            ("failed", Some(message))
        }
        HandlerOutcome::Stopped => (
            "failed",
            Some("the app was stopped; the event is delivered again when it starts".to_string()),
        ),
    };
    // The run ends here: an attempt still placed is stopped by the job pass (stop intent), an
    // ended one closes the run.
    let attempt_ended = matches!(
        st.state,
        Some(JobRunState::Succeeded | JobRunState::Failed | JobRunState::Cancelled)
    ) || st.attempt == 0;
    if !st.done {
        if attempt_ended {
            c.execute("UPDATE run SET done = 1 WHERE id = ?1", [&run])?;
        } else {
            c.execute("UPDATE run SET stop = 1 WHERE id = ?1", [&run])?;
        }
    }
    let next = match outcome {
        HandlerOutcome::Stopped => seq - 1,
        _ => seq,
    };
    c.execute(
        "UPDATE handler_cursor SET seq = MAX(seq, ?2), run = NULL WHERE app = ?1",
        params![app, db::i(next)],
    )?;
    super::tokens::revoke_run_keys(ctx, &run)?;
    c.execute(
        "UPDATE handler_delivery SET state = ?2, message = ?3, finished_at = ?4 WHERE run = ?1",
        params![run, state, message, ctx.at],
    )?;
    trim_deliveries(ctx, app)?;
    Ok(Outcome::Done)
}

/// Keeps the newest [`KEEP_DELIVERIES`] finished deliveries of `app` and none older than
/// 7 days, with their run rows.
fn trim_deliveries(ctx: &Ctx<'_>, app: &str) -> Result<()> {
    let old: Vec<String> = {
        let mut st = ctx.c.prepare_cached(
            "SELECT run FROM handler_delivery WHERE app = ?1 AND state != 'pending'
               AND (finished_at < ?2 OR idx <= (SELECT idx FROM handler_delivery WHERE app = ?1
                                                ORDER BY idx DESC LIMIT 1 OFFSET ?3))",
        )?;
        st.query_map(
            params![
                app,
                ctx.at.saturating_sub(KEEP_DELIVERY_MS),
                KEEP_DELIVERIES
            ],
            |r| r.get(0),
        )?
        .collect::<rusqlite::Result<_>>()?
    };
    for run in old {
        let done: bool = ctx
            .c
            .query_row("SELECT done FROM run WHERE id = ?1", [&run], |r| {
                r.get::<_, i64>(0)
            })
            .optional()?
            .is_none_or(|d| d != 0);
        if !done {
            continue;
        }
        for sql in [
            "DELETE FROM job_attempt WHERE id = ?1",
            "DELETE FROM job_run WHERE id = ?1",
            "DELETE FROM run WHERE id = ?1",
            "DELETE FROM handler_delivery WHERE run = ?1",
        ] {
            ctx.c.execute(sql, [&run])?;
        }
    }
    Ok(())
}

/// Called by the deploy core when it writes `app`'s handler rows: a handler new to the app is
/// marked to see only events committed after this deploy ([`handlers_deployed`] stamps it),
/// and the app gets its cursor at the current end of the log (a handler deployed now starts
/// from now).
pub(crate) fn handlers_written(ctx: &Ctx<'_>, app: &str, new_jobs: &[String]) -> Result<()> {
    let now = db::meta_get(ctx.c, "event_seq")?;
    for job in new_jobs {
        ctx.c.execute(
            "UPDATE handler SET since = -1 WHERE app = ?1 AND job = ?2",
            params![app, job],
        )?;
    }
    ctx.c.execute(
        "INSERT INTO handler_cursor (app, seq, run) VALUES (?1, ?2, NULL)
         ON CONFLICT(app) DO NOTHING",
        params![app, now],
    )?;
    Ok(())
}

/// Called by the deploy core once it emitted the deploy's events: the handlers it added see
/// the events committed after it, not the deploy's own `app.created` or `app.updated`
/// (v2.md §15 "after their handler was deployed").
pub(crate) fn handlers_deployed(ctx: &Ctx<'_>) -> Result<()> {
    let now = db::meta_get(ctx.c, "event_seq")?;
    ctx.c.execute(
        "UPDATE handler SET since = ?1 WHERE since < 0",
        params![now],
    )?;
    Ok(())
}

/// Called by the deploy core before it deletes handler `job` of `app` (or every handler of a
/// removed app, `job` `None`): the keys of their runs stop working now (the runs themselves
/// are stopped by the job delete, EDGE-019).
pub(crate) fn handlers_removed(ctx: &Ctx<'_>, app: &str, job: Option<&str>) -> Result<()> {
    let runs: Vec<String> = {
        let mut st = ctx.c.prepare_cached(
            "SELECT id FROM run WHERE app = ?1 AND event_seq IS NOT NULL AND done = 0
               AND (?2 IS NULL OR job = ?2)",
        )?;
        st.query_map(params![app, job], |r| r.get(0))?
            .collect::<rusqlite::Result<_>>()?
    };
    for run in runs {
        super::tokens::revoke_run_keys(ctx, &run)?;
    }
    if job.is_none() {
        ctx.c
            .execute("DELETE FROM handler_delivery WHERE app = ?1", [app])?;
    }
    Ok(())
}

/// The reservation every controller holds for handler runs: per app with handlers, the
/// largest `cpu` and the largest `memory` among its handlers, summed over apps.
pub(crate) fn reserve(c: &Connection) -> Result<Quantity> {
    let (cpu, memory): (i64, i64) = c.query_row(
        "SELECT COALESCE(SUM(cpu), 0), COALESCE(SUM(mem), 0) FROM
           (SELECT MAX(cpu_milli) AS cpu, MAX(memory_bytes) AS mem FROM handler GROUP BY app)",
        [],
        |r| Ok((r.get(0)?, r.get(1)?)),
    )?;
    Ok(Quantity {
        cpu_milli: db::u(cpu),
        memory_bytes: db::u(memory),
        disk_bytes: 0,
        gpu: 0,
    })
}

/// The apply-side placement check of a handler attempt (as `alloc::check_fit` is for other
/// pods): only a controller, and only within its handler reservation (handler runs already
/// placed there count; app pods do not); returns the pod address to use.
pub(crate) fn check_run_fit(
    c: &Connection,
    machine: &MachineRecord,
    instance: &InstanceId,
    qty: Quantity,
) -> Result<std::net::Ipv4Addr> {
    if !super::machines::is_controller(c, machine.id)? {
        return Err(violates(
            "HandlerRunsOnControllers",
            format!("{instance}: machine {} is not a controller", machine.id),
        ));
    }
    let room = super::machines::handler_reserve(c)?;
    let (mut cpu, mut memory) = (0u64, 0u64);
    let mut ips = BTreeSet::new();
    let mut st = c.prepare_cached(
        "SELECT instance, ip, cpu_milli, memory_bytes FROM allocation WHERE machine = ?1",
    )?;
    let mut rows = st.query([machine.id.to_string()])?;
    while let Some(r) = rows.next()? {
        let inst: String = r.get(0)?;
        let ip: String = r.get(1)?;
        if let Ok(ip) = ip.parse::<std::net::Ipv4Addr>() {
            ips.insert(ip);
        }
        if inst.parse::<InstanceId>().is_ok_and(|i| is_handler_run(&i)) {
            cpu = cpu.saturating_add(db::u(r.get(2)?));
            memory = memory.saturating_add(db::u(r.get(3)?));
        }
    }
    if cpu.saturating_add(qty.cpu_milli) > room.cpu_milli
        || memory.saturating_add(qty.memory_bytes) > room.memory_bytes
    {
        return Err(violates(
            "G05_NoOverCapacity",
            format!(
                "{instance}: the handler reservation of machine {} is in use",
                machine.id
            ),
        ));
    }
    machine
        .block
        .hosts()
        .skip(1)
        .find(|ip| !ips.contains(ip))
        .ok_or_else(|| {
            violates(
                "G05_NoOverCapacity",
                format!("machine {} has no free pod address", machine.id),
            )
        })
}

/// Whether `run` is a handler run (its `run` row says so).
pub(crate) fn is_run_row(c: &Connection, run: &JobRunId) -> Result<bool> {
    Ok(c.query_row(
        "SELECT event_seq IS NOT NULL FROM run WHERE id = ?1",
        [&run.0],
        |r| r.get::<_, bool>(0),
    )
    .optional()?
    .unwrap_or(false))
}

/// The app whose secrets a handler attempt gets: the handler's own `pod_spec.env` secret
/// references, never the app's pods' (they are pinned at their current versions).
pub(crate) fn secrets_app(c: &Connection, app: &str, job: &str) -> Result<App> {
    Ok(App {
        name: app.to_string(),
        secrets: super::deploy::handler_secret_env(c, app, job)?,
        ..Default::default()
    })
}

/// The `NCA_*` variables of a handler attempt (v2.md §15), added by a voter to the secrets it
/// hands the controller running the attempt (`StateReader::assignment_secrets`): the event
/// as its §12.1 envelope, the endpoint of that controller and the run's key, unsealed here.
/// Empty for any other allocation.
pub(crate) fn run_environment(
    c: &Connection,
    instance: &InstanceId,
    machine: &MachineRecord,
    key: &crate::auth::DataKey,
) -> Result<Env> {
    let mut env = Env::new();
    let Some((_, run)) = instance.pod.split_once('.') else {
        return Ok(env);
    };
    if !is_handler_run_id(run) {
        return Ok(env);
    }
    let seq: Option<Option<i64>> = c
        .query_row(
            "SELECT event_seq FROM run WHERE id = ?1 AND app = ?2",
            params![run, instance.app],
            |r| r.get(0),
        )
        .optional()?;
    let event = if let Some(Some(seq)) = seq {
        event_row(c, db::u(seq))?.ok_or_else(|| Error::unavailable("event no longer retained"))?
    } else {
        let raw:String=c.query_row("SELECT event FROM run_trigger WHERE id=?1 AND dispatched=?2 AND authority_term IS NOT NULL",
            params![run,instance.ordinal],|r|r.get(0)).optional()?.ok_or_else(||Error::forbidden("responder attempt has ended"))?;
        serde_json::from_str(&raw)?
    };
    let cluster = db::settings(c)?
        .map(|s| s.id.to_string())
        .unwrap_or_default();
    let envelope = crate::events::envelope(&cluster, &event);
    let sealed: Option<Vec<u8>> = c
        .query_row(
            "SELECT sealed_response FROM token WHERE run = ?1 AND sealed_response IS NOT NULL
             ORDER BY id LIMIT 1",
            [run],
            |r| r.get(0),
        )
        .optional()?;
    let sealed = sealed
        .ok_or_else(|| Error::unavailable(format!("handler run {run} has no key any more")))?;
    env.insert("NCA_EVENT".into(), serde_json::to_string(&envelope)?);
    env.insert(
        "NCA_ENDPOINT".into(),
        format!("https://{}", machine.info.advertise),
    );
    env.insert(
        "NCA_API_KEY".into(),
        crate::auth::keys::open_run_key(key, &sealed)?,
    );
    Ok(env)
}

/// One page of an app's delivery log, newest first, below `before` (an `idx`).
fn deliveries(
    c: &Connection,
    app: &str,
    before: Option<u64>,
    limit: u32,
) -> Result<Vec<(u64, crate::v2::wire::Delivery)>> {
    use crate::v2::wire::{Delivery, DeliveryState};
    let mut st = c.prepare_cached(
        "SELECT d.run, d.event_seq, d.idx, d.state, d.message, r.job,
                (SELECT MAX(attempt) FROM job_run WHERE id = d.run),
                (SELECT MAX(attempt) FROM job_attempt WHERE id = d.run AND machine IS NOT NULL),
                (SELECT MAX(started_at) FROM job_attempt WHERE id = d.run)
         FROM handler_delivery d LEFT JOIN run r ON r.id = d.run
         WHERE d.app = ?1 AND d.idx < ?2 ORDER BY d.idx DESC LIMIT ?3",
    )?;
    let rows = st.query_map(
        params![app, before.map(db::i).unwrap_or(i64::MAX), i64::from(limit)],
        |r| {
            Ok((
                r.get::<_, String>(0)?,
                r.get::<_, i64>(1)?,
                r.get::<_, i64>(2)?,
                r.get::<_, String>(3)?,
                r.get::<_, Option<String>>(4)?,
                r.get::<_, Option<String>>(5)?,
                r.get::<_, Option<i64>>(6)?,
                r.get::<_, Option<i64>>(7)?,
                r.get::<_, Option<i64>>(8)?,
            ))
        },
    )?;
    let mut out = Vec::new();
    for row in rows {
        let (run, seq, idx, state, mut message, job, attempts, placed, last_at) = row?;
        let state = match state.as_str() {
            "delivered" => DeliveryState::Delivered,
            "failed" => DeliveryState::Failed,
            _ => DeliveryState::Pending,
        };
        let attempts = attempts.and_then(|a| u32::try_from(a).ok()).unwrap_or(0);
        if state == DeliveryState::Pending && message.is_none() && attempts > 0 {
            let latest: Option<String> = c
                .query_row(
                    "SELECT state FROM job_run WHERE id = ?1 AND attempt = ?2",
                    params![run, attempts],
                    |r| r.get(0),
                )
                .optional()?;
            if latest.as_deref() == Some("failed") {
                message = Some(format!("attempt {attempts} failed; retrying"));
            }
        }
        let pod_id = match (job, placed) {
            (Some(job), Some(n)) => Some(format!("{app}:{job}.{run}:{n}")),
            _ => None,
        };
        out.push((
            db::u(idx),
            Delivery {
                id: run,
                event_id: db::u(seq),
                attempts,
                state,
                last_attempt_at: last_at,
                pod_id,
                message,
            },
        ));
    }
    Ok(out)
}

/// The run behind a handler-run pod id (`<app>:<job>.<run>:<attempt>`) of `app`: the attempt's
/// instance and the machine it was placed on.
pub(crate) fn handler_pod(
    c: &Connection,
    app: &str,
    pod_id: &str,
) -> Result<Option<(InstanceId, MachineId)>> {
    let Some(rest) = pod_id.strip_prefix(app).and_then(|r| r.strip_prefix(':')) else {
        return Ok(None);
    };
    let Some((pod, attempt)) = rest.rsplit_once(':') else {
        return Ok(None);
    };
    let (Some((job, run)), Ok(attempt)) = (pod.split_once('.'), attempt.parse::<u32>()) else {
        return Ok(None);
    };
    if !is_handler_run_id(run) {
        return Ok(None);
    }
    let machine: Option<Option<String>> = c
        .query_row(
            "SELECT a.machine FROM job_attempt a JOIN run r ON r.id = a.id
             WHERE a.id = ?1 AND a.attempt = ?2 AND r.app = ?3 AND r.job = ?4
               AND r.event_seq IS NOT NULL",
            params![run, attempt, app, job],
            |r| r.get(0),
        )
        .optional()?;
    Ok(machine
        .flatten()
        .and_then(|m| m.parse::<MachineId>().ok())
        .map(|m| (InstanceId::new(app, pod, attempt), m)))
}

impl StateReader {
    /// Every app with a handler cursor, with its handlers and its run in flight.
    pub(crate) fn handler_apps(&self) -> Result<Vec<HandlerApp>> {
        self.read(|c| {
            let cursors: Vec<(String, i64, Option<String>)> = {
                let mut st =
                    c.prepare_cached("SELECT app, seq, run FROM handler_cursor ORDER BY app")?;
                st.query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))?
                    .collect::<rusqlite::Result<_>>()?
            };
            let mut out = Vec::with_capacity(cursors.len());
            for (app, seq, run) in cursors {
                let run = match run {
                    Some(run) => run_state(c, &run)?,
                    None => None,
                };
                out.push(HandlerApp {
                    stopped: app_stopped(c, &app)?,
                    cursor: db::u(seq),
                    handlers: handler_rows(c, &app)?,
                    run,
                    app,
                });
            }
            Ok(out)
        })
    }

    /// The first event after `after` (at most `limit` read) that one of `handlers` gets, with
    /// that handler's job, and the last event read.
    pub(crate) fn handler_next_event(
        &self,
        handlers: &[HandlerRow],
        after: u64,
        limit: u32,
    ) -> Result<(Option<(u64, String)>, u64)> {
        self.read(|c| {
            let mut st = c.prepare_cached(
                "SELECT seq, type FROM event WHERE seq > ?1 ORDER BY seq LIMIT ?2",
            )?;
            let mut rows = st.query(params![db::i(after), i64::from(limit)])?;
            let mut end = after;
            while let Some(r) = rows.next()? {
                end = db::u(r.get(0)?);
                let t: String = r.get(1)?;
                if let Some(h) = select(handlers, &t, end) {
                    return Ok((Some((end, h.job.clone())), end));
                }
            }
            Ok((None, end))
        })
    }

    /// The committed event `seq`, while retained.
    pub(crate) fn handler_event(&self, seq: u64) -> Result<Option<Event>> {
        self.read(|c| event_row(c, seq))
    }

    /// Whether a failed event is still worth another attempt (v2.md §15): `capacity.needed`
    /// while its shortage episode is open, `machine.idle` while the machine's idle episode is,
    /// `volume.*` while it is the volume's pending request. `None`: no such rule (10 attempts).
    pub(crate) fn handler_event_applies(&self, e: &Event) -> Result<Option<bool>> {
        if e.event_type.starts_with("volume.") {
            return self.read(|c| volume_applies(c, e)).map(Some);
        }
        self.event_applies(&e.event_type, &e.data)
    }

    /// `GET /v2/apps/{app}/deliveries`: `None` for an unknown app.
    pub(crate) fn handler_deliveries(
        &self,
        app: &str,
        page: &PageRequest,
    ) -> Result<Option<Page<crate::v2::wire::Delivery>>> {
        let limit = db::limit(page);
        let after = db::after(page)?;
        let before = if after.is_empty() {
            None
        } else {
            Some(
                after
                    .parse::<u64>()
                    .map_err(|_| Error::invalid_at("page_token", "bad page_token"))?,
            )
        };
        self.read(|c| {
            if super::deploy::load_decl(c, app)?.is_none() {
                return Ok(None);
            }
            let rows = deliveries(c, app, before, limit + 1)?;
            let p = db::page(rows, limit, |(idx, _)| idx.to_string());
            Ok(Some(Page {
                items: p.items.into_iter().map(|(_, d)| d).collect(),
                next_page_token: p.next_page_token,
            }))
        })
    }

    /// Where the attempt behind a handler-run pod id of `app` ran (for its logs).
    pub(crate) fn handler_pod(
        &self,
        app: &str,
        pod_id: &str,
    ) -> Result<Option<(InstanceId, MachineId)>> {
        self.read(|c| handler_pod(c, app, pod_id))
    }

    /// The handler images every controller pulls ahead of any run (view section `prepull`);
    /// empty for a machine that is not a controller.
    pub(crate) fn handler_images(&self, machine: MachineId) -> Result<Vec<ImageRef>> {
        self.read(|c| {
            let mut out = BTreeSet::new();
            if !super::machines::is_controller(c, machine)? {
                return Ok(Vec::new());
            }
            let mut st = c.prepare_cached(
                "SELECT app, job FROM handler
                 UNION SELECT '_crons', id FROM decl WHERE kind='cron'
                     AND json_extract(declared,'$.infrastructure')=1 ORDER BY 1, 2",
            )?;
            let rows: Vec<(String, String)> = st
                .query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?
                .collect::<rusqlite::Result<_>>()?;
            for (app, job) in rows {
                if let Some((j, _)) = db::get_typed::<Job>(c, Kind::Job, &app, &job)? {
                    out.insert(j.image);
                }
            }
            Ok(out.into_iter().map(ImageRef).collect())
        })
    }
}
