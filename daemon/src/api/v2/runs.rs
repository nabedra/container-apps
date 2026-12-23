//! Job triggers and attempt history for the public runs API.

use super::crons::{cron_key, empty_body};
use super::deploy::{path_and_query, read_barrier};
use super::events::cluster_pagination;
use super::{Req, voter};
use crate::api::http::{self, ApiResult, RequestId};
use crate::error::{Error, Result};
use crate::types::*;
use crate::v2::wire;
use axum::Extension;
use axum::body::{Body, Bytes};
use axum::extract::Path;
use axum::http::{HeaderValue, Method, Request, Response, StatusCode, Uri, header};
use futures_util::StreamExt;
use rusqlite::{OptionalExtension, params};
use serde_json::{Value, json};
use std::time::Duration;

/// An empty line after this much silence keeps idle connections and proxies open (§13).
const KEEPALIVE: Duration = http::STREAM_KEEPALIVE;

fn not_found(id: &str) -> Error {
    Error::not_found(format!("run {id:?} not found"))
}

/// The `usage` of a run (plan `usage.md`): what its attempts' pods consumed, summed over
/// attempts, grouped by job. Filled in once the run finished and
/// its machine reported the run's metering; `complete` once every attempt was metered to the
/// removal of its pod. `None` before that (and for a run that never got a pod). A lookup
/// failure leaves it `None` rather than failing the read of the run.
fn run_usage(state: &crate::state::StateReader, run: &wire::CronRun) -> Option<wire::UsageRow> {
    if !terminal(run.state) {
        return None;
    }
    let (t, closed) = state.usage_run(&run.id).ok()??;
    Some(wire::UsageRow {
        day: None,
        group: [("job_id".to_string(), Some(run.cron_id.clone()))].into(),
        pod_ms: t.pod_ms,
        cpu_reserved_core_ms: t.cpu_reserved_core_ms,
        cpu_used_core_ms: t.cpu_used_core_ms,
        cpu_burst_core_ms: t.cpu_burst_core_ms,
        memory_reserved_mib_ms: t.memory_reserved_mib_ms,
        memory_used_mib_ms: t.memory_used_mib_ms,
        memory_burst_mib_ms: t.memory_burst_mib_ms,
        disk_mib_ms: t.disk_mib_ms,
        complete: closed,
    })
}

fn with_usage(state: &crate::state::StateReader, mut run: wire::CronRun) -> Result<Value> {
    run.usage = run_usage(state, &run);
    state.read(|c|{
        let mut dto=serde_json::to_value(&run)?;
        if let Some(fields)=dto.as_object_mut(){
            fields.remove("cron_id");
        }
        dto["job_id"]=json!(run.cron_id);
        let (incarnation,event,scheduled,scope,owner,image):(i64,Option<i64>,Option<i64>,String,String,Option<String>)=c.query_row(
            "SELECT COALESCE(t.incarnation,x.revision),t.event_seq,r.scheduled_at,r.app,r.job,json_extract(r.spec,'$.job.image') FROM run r
              JOIN cron_run x USING(id) LEFT JOIN run_trigger t USING(id) WHERE r.id=?1",
            [&run.id],|r|Ok((r.get(0)?,r.get(1)?,r.get(2)?,r.get(3)?,r.get(4)?,r.get(5)?)))?;
        dto["job_incarnation"]=json!(incarnation);
        dto["image"]=json!(image);
        // 1.2.3: a pending run a label quota holds back says so, as a pending pod does.
        let reason = match (&run.message, run.state) {
            (None, wire::CronRunState::Pending) => crate::state::quota::run_reason(c, &run.id)?,
            (m, _) => m.clone(),
        };
        dto["reason"]=json!(reason);
        dto["trigger"]=json!(if event.is_some(){"event"}else if scheduled.is_some(){"schedule"}else{"manual"});
        dto["event_id"]=json!(event);
        dto["scheduled_at"]=json!(scheduled);
        let mut st=c.prepare_cached("SELECT j.attempt,j.state,a.machine,a.started_at,h.created_at,h.finished_at,h.message,h.exit_code
            FROM job_run j JOIN job_attempt a USING(id,attempt) LEFT JOIN attempt_history h USING(id,attempt)
            WHERE j.id=?1 ORDER BY j.attempt")?;
        let attempts=st.query_map([&run.id],|r|{
            let attempt:u32=r.get(0)?;
            let machine:Option<String>=r.get(2)?;
            let pod=machine.as_ref().map(|_|format!("{scope}:{owner}.{}:{attempt}",run.id));
            let created=r.get::<_,Option<i64>>(4)?.unwrap_or(run.created_at);
            let started=r.get::<_,Option<i64>>(3)?;
            Ok(json!({"attempt":attempt,"state":r.get::<_,String>(1)?,"machine_id":machine,"pod_id":pod,
                "created_at":created,"started_at":started,"pending_ms":started.map(|s|s.saturating_sub(created).max(0)),
                "finished_at":r.get::<_,Option<i64>>(5)?,"message":r.get::<_,Option<String>>(6)?,"exit_code":r.get::<_,Option<i64>>(7)?}))
        })?.collect::<rusqlite::Result<Vec<_>>>()?;
        dto["attempts"]=Value::Array(attempts);
        Ok(dto)
    })
}

fn terminal(state: wire::CronRunState) -> bool {
    matches!(
        state,
        wire::CronRunState::Succeeded
            | wire::CronRunState::Failed
            | wire::CronRunState::Cancelled
            | wire::CronRunState::Skipped
    )
}

/// Proposes `cmd` with the request's idempotency key; the raw committed outcome.
async fn propose_raw(r: &Req, uri: &Uri, cmd: Command) -> Result<Outcome> {
    let (cluster, _) = voter(&r.ctx)?;
    let raft = cluster
        .raft
        .as_ref()
        .ok_or_else(|| Error::unavailable("this machine is not a voter"))?;
    let key = http::idempotency_key(
        &r.headers,
        &r.caller.token_id(),
        &r.method,
        &path_and_query(r, uri),
        &r.body,
    )?;
    raft.propose(cmd, key).await?
}

/// Trigger one logical run. A retry resolves to the original committed ID.
pub async fn trigger(Path(cron_id): Path<String>, uri: Uri, r: Req) -> ApiResult {
    empty_body(&r)?;
    read_barrier(&r).await?;
    let fresh = crate::jobs::new_run_id();
    let outcome = if let Some(saved) = super::deploy::receipt(&r, &uri)? {
        // The job may have since been deleted. Its run history and the original
        // receipt remain valid, and replay should not append another Raft entry.
        serde_json::from_value::<crate::types::Response>(saved).map_err(Error::internal)??
    } else {
        let key = cron_key(&r, &cron_id)?;
        let (scope, _) = key
            .split_once('/')
            .ok_or_else(|| Error::internal("bad cron key"))?;
        let cmd = crate::jobs::start_run(scope, &cron_id, fresh.clone());
        propose_raw(&r, &uri, cmd).await?
    };
    let run_id = match outcome {
        Outcome::Replayed { response } => response
            .get("run_id")
            .and_then(Value::as_str)
            .map(str::to_string)
            .ok_or_else(|| {
                Error::conflict("Idempotency-Key was already used for a different request")
            })?,
        _ => fresh.0,
    };
    read_barrier(&r).await?;
    let (_, state) = voter(&r.ctx)?;
    let run = state.cron_run(&run_id)?.ok_or_else(|| {
        Error::not_found(format!(
            "run {run_id:?} of this request is no longer kept (history retention)"
        ))
    })?;
    // The run as created, so a replay answers exactly what the first request did.
    let created = wire::CronRun {
        attempt: 1,
        state: wire::CronRunState::Pending,
        started_at: None,
        finished_at: None,
        exit_code: None,
        message: None,
        ..run
    };
    let mut dto = with_usage(state, created)?;
    dto["attempts"] = json!([{"attempt":1,"state":"pending","created_at":dto["created_at"],
        "started_at":null,"finished_at":null,"pending_ms":null,"message":null,"exit_code":null,"pod_id":null,"machine_id":null}]);
    Ok(http::json_response(StatusCode::CREATED, &dto))
}

/// `GET /v3/runs?job_id=&state=`, newest first.
pub async fn list(r: Req) -> ApiResult {
    let cron_id = r.query.get("job_id").filter(|s| !s.is_empty()).cloned();
    let run_state = r.query.get("state").filter(|s| !s.is_empty()).cloned();
    if let Some(s) = &run_state {
        if !matches!(
            s.as_str(),
            "pending" | "running" | "succeeded" | "failed" | "cancelled" | "skipped" | "unknown"
        ) {
            return Err(Error::invalid_at(
                "state",
                "one of pending, running, unknown, succeeded, failed, cancelled, skipped",
            )
            .into());
        }
    }
    let page = cluster_pagination(&r, ("runs", &cron_id, &run_state))?;
    read_barrier(&r).await?;
    let (_, state) = voter(&r.ctx)?;
    let rows = state.cron_runs(cron_id.as_deref(), run_state.as_deref(), &page.request)?;
    let items = rows
        .items
        .into_iter()
        .map(|run| with_usage(state, run))
        .collect::<Result<Vec<_>>>()?;
    let next = page.next_token(rows.next_page_token)?;
    http::ok(&json!({"items": items, "next_page_token": next}))
}

/// `GET /v3/runs/{run_id}`.
pub async fn get(r: Req) -> ApiResult {
    let id = r.id()?.to_string();
    read_barrier(&r).await?;
    let (_, state) = voter(&r.ctx)?;
    let run = state.cron_run(&id)?.ok_or_else(|| not_found(&id))?;
    http::ok(&with_usage(state, run)?)
}

/// `POST /v3/runs/{run_id}:cancel` is idempotent. A finished run is answered unchanged. A
/// running attempt's pod is stopped (its allocation ends with the attempt).
pub async fn action(uri: Uri, r: Req) -> ApiResult {
    let id = r.id()?.to_string();
    if r.verb() != Some("cancel") {
        return Err(Error::not_found(format!(
            "no action {:?} on a run",
            r.verb().unwrap_or_default()
        ))
        .into());
    }
    empty_body(&r)?;
    read_barrier(&r).await?;
    let (_, state) = voter(&r.ctx)?;
    let run = state.cron_run(&id)?.ok_or_else(|| not_found(&id))?;
    if terminal(run.state) {
        return http::ok(&with_usage(state, run)?);
    }
    propose_raw(
        &r,
        &uri,
        Command::CancelRun {
            run: JobRunId(id.clone()),
        },
    )
    .await?;
    read_barrier(&r).await?;
    let run = state.cron_run(&id)?.ok_or_else(|| not_found(&id))?;
    http::ok(&with_usage(state, run)?)
}

/// `GET /v3/runs/{run_id}/logs?follow=&tail=&attempt=` returns lines of the latest attempt
/// that was placed (§13.2). Each line has the stream it was written to and the time the
/// container runtime recorded it (kept with the line when the attempt's container is gone).
/// `tail` counts the last lines retained and applies with and without `follow`; `stream`
/// (`stdout`, `stderr`, `all`) is accepted as for app logs.
pub async fn logs(
    rid: Option<Extension<RequestId>>,
    Path(run_id): Path<String>,
    r: Req,
) -> ApiResult {
    let request_id = rid.map(|Extension(RequestId(id))| id).unwrap_or_default();
    let query = super::apps_read::log_query(&r)?;
    read_barrier(&r).await?;
    let (_, state) = voter(&r.ctx)?;
    let target = state
        .cron_run_target(&run_id)?
        .ok_or_else(|| not_found(&run_id))?;
    let explicit = r.query.contains_key("attempt");
    let placed = if let Some(value) = r.query.get("attempt") {
        let n = value
            .parse::<u32>()
            .ok()
            .filter(|n| *n > 0)
            .ok_or_else(|| Error::invalid_at("attempt", "expected a positive attempt number"))?;
        let machine=state.read(|c|Ok(c.query_row("SELECT machine FROM job_attempt WHERE id=?1 AND attempt=?2 AND machine IS NOT NULL",
            params![run_id,n],|row|row.get::<_,String>(0)).optional()?))?;
        machine.and_then(|m| Some((n, m.parse::<MachineId>().ok()?)))
    } else {
        target.placed
    };
    let follow = query.follow;
    let lines = match placed {
        Some(placed) => {
            attempt_lines(
                &r,
                (&target.scope, &target.job),
                &run_id,
                placed,
                query,
                &request_id,
            )
            .await?
        }
        // A follow of a run that has not placed an attempt yet waits for it.
        None if follow && !explicit && !finished(state, &run_id)? => {
            let state = state.clone();
            let opened = async move {
                let placed = first_placed(&state, &run_id).await;
                let lines = match placed {
                    Ok(Some(placed)) => {
                        attempt_lines(
                            &r,
                            (&target.scope, &target.job),
                            &run_id,
                            placed,
                            query,
                            &request_id,
                        )
                        .await
                    }
                    Ok(None) => return futures_util::stream::empty().boxed(),
                    Err(e) => Err(e),
                };
                lines.unwrap_or_else(|e| {
                    futures_util::stream::iter([error_line(e, &request_id)]).boxed()
                })
            };
            futures_util::stream::once(opened).flatten().boxed()
        }
        None => {
            return Err(Error::not_found(format!(
                "run {run_id:?} has not started a pod yet: no logs"
            ))
            .into());
        }
    };
    let mut resp = Response::new(Body::from_stream(keepalive(lines, follow)));
    resp.headers_mut().insert(
        header::CONTENT_TYPE,
        HeaderValue::from_static("application/x-ndjson"),
    );
    Ok(resp)
}

/// Whether the run ended (or is no longer kept).
fn finished(state: &crate::state::StateReader, run_id: &str) -> Result<bool> {
    Ok(state
        .cron_run(run_id)?
        .is_none_or(|run| terminal(run.state)))
}

/// Waits until the run placed an attempt; `None` once it ended without one.
async fn first_placed(
    state: &crate::state::StateReader,
    run_id: &str,
) -> Result<Option<(u32, MachineId)>> {
    let mut changes = state.changes();
    loop {
        changes.borrow_and_update();
        let target = state
            .cron_run_target(run_id)?
            .ok_or_else(|| not_found(run_id))?;
        if target.placed.is_some() {
            return Ok(target.placed);
        }
        if finished(state, run_id)? {
            return Ok(None);
        }
        changes
            .changed()
            .await
            .map_err(|_| Error::unavailable("this machine stopped"))?;
    }
}

/// The NDJSON lines of one placed attempt, from this machine or the one that ran it.
async fn attempt_lines(
    r: &Req,
    (scope, job): (&str, &str),
    run_id: &str,
    (attempt, machine): (u32, MachineId),
    mut query: LogQuery,
    request_id: &str,
) -> Result<futures_util::stream::BoxStream<'static, Bytes>> {
    let (cluster, state) = voter(&r.ctx)?;
    // A finished attempt has nothing to wait for: its machine answers what it kept.
    if query.follow {
        let done = state.read(|c| {
            Ok(c.query_row(
                "SELECT state NOT IN ('pending','running','unknown') FROM job_run WHERE id=?1 AND attempt=?2",
                params![run_id, attempt],
                |row| row.get::<_, bool>(0),
            )
            .optional()?)
        })?;
        query.follow = !done.unwrap_or(false);
    }
    let instance = InstanceId::new(scope, format!("{job}.{run_id}"), attempt);
    let rec = state.machine(machine)?.ok_or_else(|| {
        Error::not_found(format!(
            "machine {machine} was removed: the logs of run {run_id:?} went with it"
        ))
    })?;
    let lines: LogLines = if machine == cluster.identity.machine && r.ctx.machine.is_some() {
        let m = r
            .ctx
            .machine
            .as_ref()
            .ok_or_else(|| Error::unavailable("this daemon runs no workloads"))?;
        crate::machine::joblogs::stream(m, &instance, &query).await?
    } else {
        if !rec.reachable {
            return Err(Error::unavailable(format!(
                "machine {machine} is unreachable"
            )));
        }
        peer_logs(
            r,
            cluster,
            (machine, rec.info.advertise),
            &instance,
            &query,
            request_id,
        )
        .await?
    };
    let pod_id = format!("{scope}:{job}.{run_id}:{attempt}");
    Ok(ndjson(
        lines,
        job.to_string(),
        run_id.to_string(),
        attempt,
        pod_id,
        request_id.to_string(),
    ))
}

/// The log lines of `instance` from the machine that ran it. The read carries this request's
/// id, which the machine keeps (`http::request_id`): one request has one id end to end.
async fn peer_logs(
    r: &Req,
    cluster: &crate::NodeCluster,
    (machine, addr): (MachineId, std::net::SocketAddr),
    instance: &InstanceId,
    query: &LogQuery,
    request_id: &str,
) -> Result<LogLines> {
    let path = format!(
        "/peer/v1/jobs/{}/{}/{}/logs{}",
        instance.app,
        instance.pod,
        instance.ordinal,
        crate::api::peer::log_query_string(query)
    );
    let mut req = Request::builder()
        .method(Method::GET)
        .uri(path)
        .header(header::HOST, addr.to_string());
    if !request_id.is_empty() {
        req = req.header(http::REQUEST_ID_HEADER, request_id);
    }
    let req = req
        .body(http_body_util::Full::new(Bytes::new()))
        .map_err(|e| Error::invalid(format!("request: {e}")))?;
    let tls = http::member_tls(cluster, machine)?;
    let timeout = r.ctx.cfg.webhook_timeout.max(Duration::from_secs(30));
    let resp = http::send_from(
        crate::api::client::listen_bind(r.ctx.cfg.listen),
        addr,
        Some(tls),
        req,
        timeout,
    )
    .await?;
    if !resp.status().is_success() {
        let (status, body) = http::collect(resp, timeout).await?;
        let _: Value = http::decode_peer(status, &body)?;
        return Err(Error::unavailable(format!(
            "machine {machine} answered {status} for the run's logs"
        )));
    }
    use http_body_util::BodyExt;
    let body = resp
        .into_body()
        .into_data_stream()
        .map(|chunk| chunk.map_err(|e| Error::unavailable(format!("log stream: {e}"))));
    Ok(crate::api::peer::log_lines_of(body))
}

/// Log lines -> NDJSON `Log` lines; an error ends the stream with an `{"error"}` line.
fn ndjson(
    lines: LogLines,
    job_id: String,
    run_id: String,
    attempt: u32,
    pod_id: String,
    request_id: String,
) -> futures_util::stream::BoxStream<'static, Bytes> {
    futures_util::stream::unfold(Some(lines), move |lines| {
        let job_id = job_id.clone();
        let run_id = run_id.clone();
        let pod_id = pod_id.clone();
        let request_id = request_id.clone();
        async move {
            let mut lines = lines?;
            match lines.next().await? {
                Ok(line) => {
                    let log = json!({"job_id":job_id,"run_id":run_id,"attempt":attempt,"pod_id":pod_id,
                        "timestamp":line.timestamp,"message":line.message,
                        "stream":match line.stream{LogSource::Stdout=>"stdout",LogSource::Stderr=>"stderr"}});
                    let mut bytes = serde_json::to_vec(&log).unwrap_or_default();
                    bytes.push(b'\n');
                    Some((Bytes::from(bytes), Some(lines)))
                }
                Err(e) => Some((error_line(e, &request_id), None)),
            }
        }
    })
    .boxed()
}

/// The `{"error"}` line that ends a stream.
pub(super) fn error_line(e: Error, request_id: &str) -> Bytes {
    let mut bytes = serde_json::to_vec(&e.body(request_id)).unwrap_or_default();
    bytes.push(b'\n');
    Bytes::from(bytes)
}

/// While following, an empty line keeps a silent stream open (also while it waits for the
/// attempt's pod).
fn keepalive(
    lines: futures_util::stream::BoxStream<'static, Bytes>,
    follow: bool,
) -> impl futures_util::Stream<Item = std::result::Result<Bytes, std::io::Error>> {
    futures_util::stream::unfold(lines, move |mut lines| async move {
        let next = if follow {
            match tokio::time::timeout(KEEPALIVE, lines.next()).await {
                Err(_) => return Some((Ok(Bytes::from_static(b"\n")), lines)),
                Ok(next) => next,
            }
        } else {
            lines.next().await
        };
        next.map(|bytes| (Ok(bytes), lines))
    })
}
