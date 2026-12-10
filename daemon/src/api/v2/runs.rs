//! Owner: P4 (P10: run usage). Runs of crons (v2.md §11.10, §13.2): trigger, list, get,
//! cancel and logs. A run is the engine's job run of the cron's job row; its public state is
//! the `cron_run` row apply keeps (`state/decl_cron.rs`).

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
use serde_json::{Value, json};
use std::time::Duration;

/// An empty line after this much silence keeps idle connections and proxies open (§13).
const KEEPALIVE: Duration = Duration::from_secs(15);
/// The longest log line sent as one `Log`; longer lines are split.
const MAX_LINE: usize = 64 * 1024;

fn not_found(id: &str) -> Error {
    Error::not_found(format!("run {id:?} not found"))
}

/// The `usage` of a run (plan `usage.md`): what its attempts' pods consumed, summed over
/// attempts, `group` `{"cron": <cron_id>}`, `day` null. Filled in once the run finished and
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
        group: [("cron".to_string(), Some(run.cron_id.clone()))].into(),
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

fn with_usage(state: &crate::state::StateReader, mut run: wire::CronRun) -> wire::CronRun {
    run.usage = run_usage(state, &run);
    run
}

fn terminal(state: wire::CronRunState) -> bool {
    matches!(
        state,
        wire::CronRunState::Succeeded | wire::CronRunState::Failed | wire::CronRunState::Cancelled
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

/// `POST /v2/crons/{cron_id}/runs`: one run now, `201` with the run as created. Not
/// repeatable: with the same `Idempotency-Key` the original run is answered again. Allowed
/// while the cron is paused; `409` while another run of the cron is pending or running.
pub async fn trigger(Path(cron_id): Path<String>, uri: Uri, r: Req) -> ApiResult {
    empty_body(&r)?;
    let key = cron_key(&r, &cron_id)?;
    let (scope, _) = key
        .split_once('/')
        .ok_or_else(|| Error::internal("bad cron key"))?;
    let fresh = crate::jobs::new_run_id();
    let cmd = crate::jobs::start_run(scope, &cron_id, fresh.clone());
    let run_id = match propose_raw(&r, &uri, cmd).await? {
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
    Ok(http::json_response(
        StatusCode::CREATED,
        &with_usage(state, created),
    ))
}

/// `GET /v2/runs?cron_id=&state=`: newest first.
pub async fn list(r: Req) -> ApiResult {
    let cron_id = r.query.get("cron_id").filter(|s| !s.is_empty()).cloned();
    let run_state = r.query.get("state").filter(|s| !s.is_empty()).cloned();
    if let Some(s) = &run_state {
        if !matches!(
            s.as_str(),
            "pending" | "running" | "succeeded" | "failed" | "cancelled"
        ) {
            return Err(Error::invalid_at(
                "state",
                "one of pending, running, succeeded, failed, cancelled",
            )
            .into());
        }
    }
    let page = cluster_pagination(&r, ("runs", &cron_id, &run_state))?;
    read_barrier(&r).await?;
    let (_, state) = voter(&r.ctx)?;
    if let Some(id) = &cron_id {
        if state.cron_decl(id)?.is_none() {
            return Err(Error::not_found(format!("cron {id:?} not found")).into());
        }
    }
    let rows = state.cron_runs(cron_id.as_deref(), run_state.as_deref(), &page.request)?;
    let items: Vec<wire::CronRun> = rows
        .items
        .into_iter()
        .map(|run| with_usage(state, run))
        .collect();
    let next = page.next_token(rows.next_page_token)?;
    http::ok(&json!({"items": items, "next_page_token": next}))
}

/// `GET /v2/runs/{run_id}`.
pub async fn get(r: Req) -> ApiResult {
    let id = r.id()?.to_string();
    read_barrier(&r).await?;
    let (_, state) = voter(&r.ctx)?;
    let run = state.cron_run(&id)?.ok_or_else(|| not_found(&id))?;
    http::ok(&with_usage(state, run))
}

/// `POST /v2/runs/{run_id}:cancel`: idempotent; a finished run is answered unchanged. A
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
        return http::ok(&with_usage(state, run));
    }
    let target = state.cron_run_target(&id)?.ok_or_else(|| not_found(&id))?;
    if !target.done {
        // The latest attempt ends `cancelled`; between attempts (the last one failed or
        // was preempted) the cancellation is recorded as the next attempt, which runs
        // nothing.
        let attempt = match target.latest {
            None => 1,
            Some((n, JobRunState::Failed | JobRunState::Cancelled)) => n + 1,
            Some((n, _)) => n,
        };
        let cmd = Command::RecordJobAttempt {
            app: target.scope,
            job: target.job,
            run: JobRunId(id.clone()),
            attempt,
            state: JobRunState::Cancelled,
            machine: None,
            cron: None,
        };
        // A run that ended meanwhile is answered as it ended.
        match propose_raw(&r, &uri, cmd).await {
            Ok(_) => {}
            Err(e) if e.code == crate::error::ErrorCode::Conflict => {}
            Err(e) => return Err(e.into()),
        }
        read_barrier(&r).await?;
    }
    let run = state.cron_run(&id)?.ok_or_else(|| not_found(&id))?;
    http::ok(&with_usage(state, run))
}

/// `GET /v2/runs/{run_id}/logs?follow=&tail=`: NDJSON `Log` lines of the latest attempt
/// that was placed (§13.2). Lines are stamped when this node reads them; the stream is
/// `stdout` (the runtime's log of a job attempt does not keep the stream apart). `tail`
/// applies to what is already retained; with `follow` it is not applied.
pub async fn logs(
    rid: Option<Extension<RequestId>>,
    Path(run_id): Path<String>,
    r: Req,
) -> ApiResult {
    let request_id = rid.map(|Extension(RequestId(id))| id).unwrap_or_default();
    let follow = http::flag(&r.query, "follow");
    let tail = match r.query.get("tail").filter(|s| !s.is_empty()) {
        Some(t) => Some(
            t.parse::<usize>()
                .map_err(|_| Error::invalid_at("tail", "must be a whole number of lines"))?,
        ),
        None => None,
    };
    read_barrier(&r).await?;
    let (cluster, state) = voter(&r.ctx)?;
    let target = state
        .cron_run_target(&run_id)?
        .ok_or_else(|| not_found(&run_id))?;
    let Some((attempt, machine)) = target.placed else {
        return Err(
            Error::not_found(format!("run {run_id:?} has not started a pod yet: no logs")).into(),
        );
    };
    let instance = InstanceId::new(
        target.scope.clone(),
        format!("{}.{run_id}", target.job),
        attempt,
    );
    let rec = state.machine(machine)?.ok_or_else(|| {
        Error::not_found(format!(
            "machine {machine} was removed: the logs of run {run_id:?} went with it"
        ))
    })?;
    let raw: LogStream = if machine == cluster.identity.machine && r.ctx.machine.is_some() {
        let m = r
            .ctx
            .machine
            .as_ref()
            .ok_or_else(|| Error::unavailable("this daemon runs no workloads"))?;
        crate::machine::joblogs::stream(m, &instance, follow).await?
    } else {
        if !rec.reachable {
            return Err(Error::unavailable(format!("machine {machine} is unreachable")).into());
        }
        peer_logs(
            &r,
            cluster,
            (machine, rec.info.advertise),
            &instance,
            follow,
        )
        .await?
    };
    let pod_id = format!("{}:{}.{run_id}:{attempt}", target.scope, target.job);
    let lines = ndjson(raw, target.scope, pod_id, tail, follow, request_id);
    let mut resp = Response::new(Body::from_stream(lines));
    resp.headers_mut().insert(
        header::CONTENT_TYPE,
        HeaderValue::from_static("application/x-ndjson"),
    );
    Ok(resp)
}

/// The raw log of `instance` from the machine that ran it.
async fn peer_logs(
    r: &Req,
    cluster: &crate::NodeCluster,
    (machine, addr): (MachineId, std::net::SocketAddr),
    instance: &InstanceId,
    follow: bool,
) -> Result<LogStream> {
    let path = format!(
        "/peer/v1/jobs/{}/{}/{}/logs{}",
        instance.app,
        instance.pod,
        instance.ordinal,
        if follow { "?follow=1" } else { "" }
    );
    let req = Request::builder()
        .method(Method::GET)
        .uri(path)
        .header(header::HOST, addr.to_string())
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
    Ok(Box::pin(body))
}

fn log_line(app_id: &str, pod_id: &str, message: &[u8]) -> Bytes {
    let line = wire::Log {
        timestamp: now_ms(),
        app_id: app_id.to_string(),
        pod_id: pod_id.to_string(),
        stream: wire::LogStream::Stdout,
        message: String::from_utf8_lossy(message)
            .trim_end_matches('\r')
            .to_string(),
    };
    let mut bytes = serde_json::to_vec(&line).unwrap_or_default();
    bytes.push(b'\n');
    Bytes::from(bytes)
}

struct Lines {
    raw: LogStream,
    buf: Vec<u8>,
    ended: bool,
}

/// Raw log bytes -> NDJSON `Log` lines; an error ends the stream with an `{"error"}` line.
fn ndjson(
    raw: LogStream,
    app_id: String,
    pod_id: String,
    tail: Option<usize>,
    follow: bool,
    request_id: String,
) -> impl futures_util::Stream<Item = std::result::Result<Bytes, std::io::Error>> {
    let state = Lines {
        raw,
        buf: Vec::new(),
        ended: false,
    };
    // Without `follow`, `tail` keeps the last lines of the whole retained log.
    let tail = if follow { None } else { tail };
    futures_util::stream::unfold(Some(state), move |state| {
        let app_id = app_id.clone();
        let pod_id = pod_id.clone();
        let request_id = request_id.clone();
        async move {
            let mut s = state?;
            if s.ended {
                return None;
            }
            if let Some(n) = tail {
                // Read everything, keep the last `n` lines, send them as one chunk.
                let mut all = Vec::new();
                while let Some(chunk) = s.raw.next().await {
                    match chunk {
                        Ok(b) => all.extend_from_slice(&b),
                        Err(e) => {
                            let mut line =
                                serde_json::to_vec(&e.body(&request_id)).unwrap_or_default();
                            line.push(b'\n');
                            return Some((Ok(Bytes::from(line)), None));
                        }
                    }
                }
                let text: Vec<&[u8]> = all
                    .split(|b| *b == b'\n')
                    .filter(|l| !l.is_empty())
                    .collect();
                let mut out = Vec::new();
                for l in text.iter().skip(text.len().saturating_sub(n)) {
                    out.extend_from_slice(&log_line(&app_id, &pod_id, l));
                }
                s.ended = true;
                return Some((Ok(Bytes::from(out)), Some(s)));
            }
            loop {
                if let Some(pos) = s.buf.iter().position(|b| *b == b'\n') {
                    let rest = s.buf.split_off(pos + 1);
                    let line = std::mem::replace(&mut s.buf, rest);
                    let line = &line[..line.len() - 1];
                    if line.is_empty() {
                        continue;
                    }
                    return Some((Ok(log_line(&app_id, &pod_id, line)), Some(s)));
                }
                if s.buf.len() >= MAX_LINE {
                    let rest = s.buf.split_off(MAX_LINE);
                    let line = std::mem::replace(&mut s.buf, rest);
                    return Some((Ok(log_line(&app_id, &pod_id, &line)), Some(s)));
                }
                let next = if follow {
                    match tokio::time::timeout(KEEPALIVE, s.raw.next()).await {
                        Err(_) => return Some((Ok(Bytes::from_static(b"\n")), Some(s))),
                        Ok(next) => next,
                    }
                } else {
                    s.raw.next().await
                };
                match next {
                    Some(Ok(b)) => s.buf.extend_from_slice(&b),
                    Some(Err(e)) => {
                        let mut line = serde_json::to_vec(&e.body(&request_id)).unwrap_or_default();
                        line.push(b'\n');
                        return Some((Ok(Bytes::from(line)), None));
                    }
                    None => {
                        s.ended = true;
                        if s.buf.is_empty() {
                            return None;
                        }
                        let line = std::mem::take(&mut s.buf);
                        return Some((Ok(log_line(&app_id, &pod_id, &line)), Some(s)));
                    }
                }
            }
        }
    })
}
