//! Event admission is part of the transaction that appends the event. The trigger
//! survives event-log compaction. Only placement needs a leader and a fresh key.
use super::{apply::Ctx, db, decl_cron, handlers, jobs, responders};
use crate::types::*;
use crate::{Error, Result};
use rusqlite::{Connection, OptionalExtension, params};
use serde_json::Value;
use std::collections::BTreeSet;

const MAX_PENDING: i64 = 256;
const MAX_WAIT_MS: i64 = 24 * 60 * 60 * 1000;

/// Tie each tick to the active declaration. A pause, a replacement or a switch
/// to teardown must also invalidate any tick that has not been dispatched yet.
fn nat_owner(c: &Connection) -> Result<Option<Value>> {
    let mut statement = c.prepare_cached(
        "SELECT id, revision FROM decl
         WHERE kind='cron' AND json_extract(declared,'$.infrastructure')=1
           AND json_extract(declared,'$.on[0]')=?1
           AND NOT EXISTS(SELECT 1 FROM cron_state WHERE cron='_crons/'||id AND paused=1)",
    )?;
    Ok(statement
        .query_row([event_type::NAT_RECONCILE], |row| {
            let job: String = row.get(0)?;
            let revision: i64 = row.get(1)?;
            Ok(serde_json::json!({"job_id": job, "revision": revision}))
        })
        .optional()?)
}

/// Coalesce ticks across the whole pool, including when its owner changes
/// names. A timed-out attempt still owns the pool until its allocation ends.
pub(crate) fn nat_due(c: &Connection) -> Result<Option<Value>> {
    let Some(owner) = nat_owner(c)? else {
        return Ok(None);
    };
    let busy: bool = c.query_row(
        "SELECT EXISTS(SELECT 1 FROM run_trigger t JOIN run r USING(id)
         WHERE t.family=?1 AND (r.done=0 OR EXISTS(
            SELECT 1 FROM allocation a
            WHERE a.instance=r.app||'/'||r.job||'.'||r.id||'/'||t.dispatched)))",
        [responders::NAT],
        |r| r.get(0),
    )?;
    Ok((!busy).then_some(owner))
}

pub(super) fn skip(ctx: &Ctx<'_>, run: &JobRunId, job: &str, reason: &str) -> Result<()> {
    ctx.c
        .execute("UPDATE run SET done=1 WHERE id=?1", [&run.0])?;
    ctx.c.execute("UPDATE cron_run SET state='skipped',attempt=COALESCE((SELECT MAX(attempt) FROM job_run WHERE id=?1),0),
        finished_at=?2,message=?3 WHERE id=?1",params![run.0,ctx.at,reason])?;
    decl_cron::trim_runs(ctx.c, job)
}

pub(super) fn admit(ctx: &Ctx<'_>, event: Event) -> Result<()> {
    if event.event_type != event_type::NAT_RECONCILE && !event_type::is_public(&event.event_type) {
        return Ok(());
    }
    let c = ctx.c;
    // Use the committed event type to narrow subscriptions before reading or
    // deserializing their execution inputs.
    let mut st = c.prepare_cached(
        "SELECT DISTINCT d.id FROM decl d, json_each(d.declared,'$.on') pat
        WHERE d.kind='cron' AND (?1=pat.value OR ?1 GLOB pat.value)
          AND NOT EXISTS(SELECT 1 FROM cron_state WHERE cron=?2||'/'||d.id AND paused=1)
        ORDER BY d.id",
    )?;
    let ids = st
        .query_map(params![event.event_type, decl_cron::NO_APP_SCOPE], |row| {
            row.get::<_, String>(0)
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    if ids.is_empty() {
        return Ok(());
    }
    let mut ancestors = BTreeSet::<String>::new();
    if let Some(parent) = event.data.get("run_id").and_then(Value::as_str) {
        if let Some(lineage) = c
            .query_row(
                "SELECT COALESCE(ancestry,'[]') FROM run_trigger WHERE id=?1",
                [parent],
                |row| row.get::<_, String>(0),
            )
            .optional()?
        {
            ancestors = serde_json::from_str(&lineage)?;
        }
    }
    let cluster = db::settings(c)?
        .map(|s| s.id.to_string())
        .unwrap_or_default();
    let envelope = serde_json::to_string(&crate::events::envelope(&cluster, &event))?;
    for id in ids {
        if ancestors.contains(&id) {
            continue;
        }
        let Some(decl) = decl_cron::load(c, &id)? else {
            continue;
        };
        let spec = decl.spec()?;
        if !spec
            .on
            .iter()
            .any(|p| crate::contract::declarations::matches_event(p, &event.event_type))
        {
            continue;
        }
        let (family, subject) = if spec.infrastructure {
            match event.event_type.as_str() {
                event_type::NAT_RECONCILE => (responders::NAT, None),
                event_type::CAPACITY_NEEDED => ("provision", event.data["shortage_id"].as_str()),
                event_type::MACHINE_IDLE => ("drain", event.data["machine_id"].as_str()),
                event_type::MACHINE_LOST if super::responders::names_lost(&decl.declared) => {
                    let machine = event.data["machine_id"].as_str();
                    // Pending and active controllers are outside the worker pool.
                    if let Some(id) = machine.and_then(|m| m.parse().ok())
                        && (super::machines::is_controller(c, id)?
                            || super::promotion::reserved(c, id, ctx.at)?)
                    {
                        continue;
                    }
                    (super::responders::LOST, machine)
                }
                t if t.starts_with("volume.") => ("volume", event.data["volume_id"].as_str()),
                // `capacity.*` also matches `capacity.failed`, which asks for nothing.
                _ => continue,
            }
        } else {
            ("ordinary", None)
        };
        let digest = aws_lc_rs::digest::digest(
            &aws_lc_rs::digest::SHA256,
            format!("event/{id}/{}", event.seq).as_bytes(),
        );
        let prefix = if spec.infrastructure {
            handlers::RUN_PREFIX
        } else {
            "r-"
        };
        let run = JobRunId(format!("{prefix}{}", hex::encode(&digest.as_ref()[..8])));
        let pending: i64 = c.query_row(
            "SELECT COUNT(*) FROM run WHERE cron=?1 AND done=0",
            [decl.key()],
            |r| r.get(0),
        )?;
        let inserted = c.execute(
            "INSERT OR IGNORE INTO run(id,app,job,cron,created_at) VALUES(?1,?2,?3,?4,?5)",
            params![run.0, decl.scope(), id, decl.key(), ctx.at],
        )?;
        if inserted == 0 {
            continue;
        }
        decl_cron::run_created(ctx, &run, &decl)?;
        let mut lineage = ancestors.clone();
        lineage.insert(id.clone());
        c.execute("UPDATE run_trigger SET event_seq=?2,event=?3,ancestry=?4,family=?5,subject=?6 WHERE id=?1",
            params![run.0,db::i(event.seq),serde_json::to_string(&event)?,serde_json::to_string(&lineage)?,family,subject])?;
        if !spec.infrastructure && pending >= MAX_PENDING {
            skip(ctx, &run, &id, "event queue overloaded (256 pending runs)")?;
            continue;
        }
        let mut pinned =
            jobs::run_spec(c, &run.0)?.ok_or_else(|| Error::internal("missing event job spec"))?;
        pinned.family = Some(family.to_owned());
        if family == responders::NAT {
            // The next tick retries with current settings even after an error.
            pinned.job.retries = 0;
        }
        pinned.job.env.insert("NCA_EVENT".into(), envelope.clone());
        if let Some(timeout) = spec.timeout {
            pinned
                .job
                .env
                .insert("NCA_ATTEMPT_TIMEOUT_MS".into(), timeout.to_string());
        }
        c.execute(
            "UPDATE run SET spec=?2 WHERE id=?1",
            params![run.0, serde_json::to_string(&pinned)?],
        )?;
    }
    Ok(())
}

/// Whether `instance` is an attempt of an infrastructure job.
pub(crate) fn is_responder(instance: &InstanceId) -> bool {
    instance.app == decl_cron::NO_APP_SCOPE && handlers::is_handler_run(instance)
}

/// Revoking a run key cannot fence EC2 calls. Give the isolated NAT handler
/// its full timeout to exit, even if a new leader has already failed the run.
/// A cancellation can have a stop intent before a terminal attempt report.
pub(crate) fn awaiting_nat_exit(
    c: &Connection,
    instance: &InstanceId,
    now: Millis,
) -> Result<bool> {
    let Some((_, run)) = instance.pod.split_once('.') else {
        return Ok(false);
    };
    Ok(c.query_row(
        "SELECT EXISTS(SELECT 1 FROM run_trigger t JOIN run r USING(id)
         JOIN attempt_history h USING(id) JOIN job_attempt a USING(id,attempt)
         WHERE t.id=?1 AND h.attempt=?2 AND t.family=?3
           AND ?4 - COALESCE(h.finished_at, a.started_at, h.created_at)
               < CAST(json_extract(r.spec,'$.job.env.NCA_ATTEMPT_TIMEOUT_MS') AS INTEGER))",
        params![run, instance.ordinal, responders::NAT, now],
        |r| r.get(0),
    )?)
}

#[derive(Clone, Copy, PartialEq, Eq)]
pub(crate) enum Decision {
    Wait,
    Place,
    Skip(&'static str),
}

/// Keep ordinary jobs strictly ordered. Responders can yield a family during
/// backoff to an unrelated subject. A live or stopping owner always wins.
pub(crate) fn decision(c: &Connection, run: &JobRunId, now: Millis) -> Result<Decision> {
    use Decision::*;
    let Some((job,family,seq,raw,subject,retry))=c.query_row(
        "SELECT t.job,t.family,t.event_seq,t.event,t.subject,t.retry_at FROM run_trigger t JOIN run r USING(id)
         WHERE t.id=?1 AND t.event_seq IS NOT NULL AND r.done=0 AND r.stop=0",
        [&run.0],|r|Ok((r.get::<_,String>(0)?,r.get::<_,String>(1)?,r.get::<_,i64>(2)?,
            r.get::<_,String>(3)?,r.get::<_,Option<String>>(4)?,r.get::<_,Option<i64>>(5)?))).optional()? else{return Ok(Wait)};
    let event: Event = serde_json::from_str(&raw)?;
    let held: bool = c.query_row(
        "SELECT EXISTS(SELECT 1 FROM allocation WHERE instance = '_crons/'||?1||'.'||?2||'/'||
             (SELECT dispatched FROM run_trigger WHERE id=?2))",
        params![job, run.0],
        |r| r.get(0),
    )?;
    if held {
        return Ok(Wait);
    }
    if family == "ordinary" {
        if now.saturating_sub(event.ts) >= MAX_WAIT_MS {
            return Ok(Skip("event expired after 24 hours"));
        }
    } else if !applies(c, &event, now)? {
        return Ok(Skip("infrastructure request is obsolete"));
    }
    if retry.is_some_and(|at| at > now) {
        return Ok(Wait);
    }
    let blocked:bool=c.query_row("SELECT EXISTS(
        SELECT 1 FROM run_trigger t JOIN run r USING(id)
        WHERE t.id<>?1 AND t.family=?2 AND (t.job=?3 OR (?2='volume' AND t.subject=?4))
        AND ((r.done=0 AND t.event_seq<?5 AND
            (?2='ordinary' OR t.subject=?4 OR COALESCE(t.retry_at,0)<=?6))
            OR EXISTS(SELECT 1 FROM allocation a WHERE a.instance=r.app||'/'||r.job||'.'||r.id||'/'||t.dispatched)))",
        params![run.0,family,job,subject,seq,now],|r|r.get(0))?;
    Ok(if blocked { Wait } else { Place })
}

fn applies(c: &Connection, event: &Event, now: Millis) -> Result<bool> {
    let d = &event.data;
    match event.event_type.as_str() {
        event_type::NAT_RECONCILE => Ok(nat_owner(c)?.as_ref() == Some(d)),
        event_type::CAPACITY_NEEDED => Ok(c.query_row(
            "SELECT EXISTS(SELECT 1 FROM shortage WHERE 'sh-'||id=?1 AND closed_at IS NULL)",
            [d["shortage_id"].as_str()],
            |r| r.get(0),
        )?),
        event_type::MACHINE_IDLE => {
            let since = c
                .query_row(
                    "SELECT since FROM machine_idle_episode WHERE machine=?1",
                    [d["machine_id"].as_str()],
                    |r| r.get::<_, i64>(0),
                )
                .optional()?;
            Ok(since.is_some_and(|s| d["idle_since"] == super::shortage::iso8601(s)))
        }
        event_type::MACHINE_LOST => still_lost(c, event, now),
        _ => handlers::volume_applies(c, event),
    }
}

/// Whether the machine of a `machine.lost` is still away since that event: not back, not
/// removed or on its way out, and not lost once more later, which is another run's event.
fn still_lost(c: &Connection, event: &Event, now: Millis) -> Result<bool> {
    let machine = event.data["machine_id"].as_str();
    let Some(id) = machine.and_then(|m| m.parse().ok()) else {
        return Ok(false);
    };
    if super::machines::is_controller(c, id)? || super::promotion::reserved(c, id, now)? {
        return Ok(false);
    }
    let away = db::get_machine(c, id)?
        .is_some_and(|m| !m.reachable && m.state != OperationalState::Leaving);
    Ok(away && !c.query_row(
        "SELECT EXISTS(SELECT 1 FROM run_trigger WHERE family=?1 AND subject=?2 AND event_seq>?3)",
        params![super::responders::LOST, machine, db::i(event.seq)],
        |r| r.get::<_, bool>(0),
    )?)
}

pub(super) fn check_placement(ctx: &Ctx<'_>, run: &JobRunId, attempt: u32) -> Result<()> {
    let authorized: bool = ctx.c.query_row(
        "SELECT EXISTS(SELECT 1 FROM run_trigger WHERE id=?1 AND dispatched=?2)",
        params![run.0, attempt],
        |r| r.get(0),
    )?;
    if !authorized {
        return Err(Error::conflict("event job requires a dispatch decision"));
    }
    Ok(())
}

pub(super) fn dispatch(
    ctx: &Ctx<'_>,
    run: &JobRunId,
    attempt: u32,
    machine: Option<MachineId>,
    key: Option<&HandlerRunKey>,
) -> Response {
    let Some(mut pinned) = jobs::run_spec(ctx.c, &run.0)? else {
        return Ok(Outcome::Ignored);
    };
    let next: u32 = ctx.c.query_row(
        "SELECT 1+COALESCE(MAX(attempt),0) FROM job_run WHERE id=?1",
        [&run.0],
        |r| r.get(0),
    )?;
    if attempt != next {
        return Ok(Outcome::Ignored);
    }
    match decision(ctx.c, run, ctx.at)? {
        Decision::Wait => return Ok(Outcome::Ignored),
        Decision::Skip(reason) => {
            skip(ctx, run, &pinned.job.name, reason)?;
            return Ok(Outcome::Done);
        }
        Decision::Place => {}
    }
    let Some(machine) = machine else {
        return Ok(Outcome::Ignored);
    };
    if decl_cron::follow_builtin(ctx.c, &mut pinned)? {
        ctx.c.execute(
            "UPDATE run SET spec=?2 WHERE id=?1",
            params![run.0, serde_json::to_string(&pinned)?],
        )?;
    }
    let job = &pinned.job;
    if pinned.infrastructure {
        let key = key.ok_or_else(|| Error::invalid("missing responder key"))?;
        super::tokens::revoke_run_keys(ctx, &run.0)?;
        super::tokens::put_run_key(
            ctx,
            key,
            crate::contract::wire::Scope::Infrastructure,
            &run.0,
            handlers::key_expiry(Some(job), ctx.at),
        )?;
    }
    ctx.c.execute(
        "UPDATE run_trigger SET dispatched=?2, retry_at=NULL,authority_term=?3 WHERE id=?1",
        params![
            run.0,
            attempt,
            pinned.infrastructure.then_some(db::i(ctx.term))
        ],
    )?;
    jobs::record_attempt(
        ctx,
        decl_cron::NO_APP_SCOPE,
        &job.name,
        run,
        attempt,
        JobRunState::Pending,
        Some(machine),
        None,
    )
}

/// Fence stale credentials at the first commit in a new term, even when the
/// previous controller is unreachable. The allocation remains until released.
pub(super) fn fence(ctx: &Ctx<'_>) -> Response {
    let mut st=ctx.c.prepare_cached("SELECT id,job,dispatched FROM run_trigger WHERE authority_term IS NOT NULL AND authority_term<>?1 ORDER BY id")?;
    let stale = st
        .query_map([db::i(ctx.term)], |r| {
            Ok((
                r.get::<_, String>(0)?,
                r.get::<_, String>(1)?,
                r.get::<_, u32>(2)?,
            ))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    for (id, job, attempt) in stale {
        super::tokens::revoke_run_keys(ctx, &id)?;
        ctx.c.execute(
            "UPDATE run_trigger SET authority_term=NULL WHERE id=?1",
            [&id],
        )?;
        jobs::record_attempt(
            ctx,
            decl_cron::NO_APP_SCOPE,
            &job,
            &JobRunId(id),
            attempt,
            JobRunState::Failed,
            None,
            None,
        )?;
    }
    Ok(Outcome::Done)
}
