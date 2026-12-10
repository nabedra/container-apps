//! Owner: P3 (P8: deliveries, P9: app_metrics). App status, pods and logs (v2.md §11.2,
//! §13.2).
//!
//! - `status`: the app's current generation by the deployment rules of v2.md §10.2.
//! - `pods`: the app's current pods ([`pod_dto`], also `GET /v2/machines/{id}/pods`).
//! - `logs`: NDJSON `Log` lines of one pod or every current app pod, read on the machines
//!   that run them (locally or through the peer API), with `follow`, `tail` and `pod_id`.
//!   The container runtime hands over stdout and stderr merged and without timestamps:
//!   lines are `"stream": "stdout"` with the time they were read, and `stream=stdout|stderr`
//!   answers `unavailable` rather than a filter that would not filter.

use super::deploy::read_barrier;
use super::{Req, unavailable, voter};
use crate::api::http::{self, ApiResult};
use crate::error::Error;
use crate::state::rollout::{PodDetail, PodRow, is_run, pod_id};
use crate::types::*;
use crate::v2::wire;
use axum::body::{Body, Bytes};
use axum::extract::Path;
use axum::http::{HeaderValue, Method, Request, Response, header};
use futures_util::stream::{self, BoxStream, StreamExt};
use std::collections::VecDeque;
use std::time::Duration;

/// An empty line after this much silence keeps idle connections open (§13).
const KEEPALIVE: Duration = Duration::from_secs(15);
/// Headers of a machine's log answer arrive within this.
const PEER_TIMEOUT: Duration = Duration::from_secs(30);
/// A longer run of bytes without a newline is cut into lines of this size.
const MAX_LINE: usize = 64 * 1024;
const DEFAULT_LIMIT: u32 = 100;
const MAX_LIMIT: u32 = 1000;

fn not_found(app: &str) -> Error {
    Error::not_found(format!("app {app:?} not found"))
}

async fn blocking<T: Send + 'static>(
    f: impl FnOnce() -> crate::Result<T> + Send + 'static,
) -> crate::Result<T> {
    crate::probe::blocking(f).await.map_err(Error::internal)?
}

fn pod_status(a: &AllocationRecord, detail: Option<&PodDetail>) -> wire::PodStatus {
    use wire::PodStatus as S;
    match (a.state, a.status) {
        (AllocationState::Stopping, _) => S::Draining,
        (_, CommittedStatus::Ready) => S::Ready,
        (_, CommittedStatus::Failed) => S::Failed,
        (_, CommittedStatus::Scheduled) => match detail.and_then(|d| d.status.as_deref()) {
            Some("pulling") => S::Pulling,
            Some("starting") => S::Starting,
            Some("running") => S::Running,
            Some("failed") => S::Failed,
            Some("unknown") => S::Unknown,
            _ => S::Pending,
        },
    }
}

/// The public `Pod` of an allocation (v2.md §9): its id ([`pod_id`]), status and reason from
/// what its machine last reported, and its latest usage sample.
pub(super) fn pod_dto(row: &PodRow, usage: Option<&Usage>) -> wire::Pod {
    let (a, detail) = (&row.alloc, row.detail.as_ref());
    let ready = a.state == AllocationState::Active && a.status == CommittedStatus::Ready;
    wire::Pod {
        id: pod_id(&a.instance, a.allocated_at),
        app_id: a.instance.app.clone(),
        // P8: handler-run pods are `kind: handler`
        kind: if crate::state::handlers::is_handler_run(&a.instance) {
            wire::PodKind::Handler
        } else {
            wire::PodKind::App
        },
        machine_id: Some(a.machine.to_string()),
        generation: a.generation,
        image: row.image.clone(),
        status: pod_status(a, detail),
        ready,
        addresses: vec![a.ip.to_string()],
        created_at: detail.map(|d| d.created_at).unwrap_or(0),
        message: if ready {
            None
        } else {
            detail.and_then(|d| d.message.clone())
        },
        cpu_usage: usage.map(|u| u.cpu_milli as f64 / 1000.0),
        memory_usage: usage.map(|u| i64::try_from(u.memory_bytes).unwrap_or(i64::MAX)),
    }
}

/// The latest usage sample of `a`'s instance, when it came from `a`'s machine.
pub(super) fn usage_of(r: &Req, a: &AllocationRecord) -> Option<Usage> {
    let m = r.ctx.metrics.lock().ok()?;
    let from = m.usage_machines.get(&a.instance);
    if from.is_some_and(|x| *x != a.machine) {
        return None;
    }
    m.usage.get(&a.instance).copied()
}

/// `GET /v2/apps/{app_id}/status`.
pub async fn status(Path(id): Path<String>, r: Req) -> ApiResult {
    read_barrier(&r).await?;
    let (_, state) = voter(&r.ctx)?;
    let reader = state.clone();
    let app = id.clone();
    let status = blocking(move || reader.app_status(&app))
        .await?
        .ok_or_else(|| not_found(&id))?;
    http::ok(&status)
}

/// The app's current pods (active rows, cron run attempts excluded; a handler run's attempt
/// is a pod of its app, P8) with their details.
async fn current_pods(r: &Req, app: &str) -> crate::Result<Vec<PodRow>> {
    let (_, state) = voter(&r.ctx)?;
    let reader = state.clone();
    let name = app.to_string();
    let (decl, pods) =
        blocking(move || Ok((reader.app_decl(&name)?, reader.pods_of_app(&name)?))).await?;
    if decl.is_none() {
        return Err(not_found(app));
    }
    Ok(pods
        .into_iter()
        .filter(|p| {
            !is_run(&p.alloc.instance) || crate::state::handlers::is_handler_run(&p.alloc.instance)
        })
        .collect())
}

/// `limit`/`page_token` over items sorted by `key` (the token is the hex of the last key).
pub(super) fn page_by<T>(
    r: &Req,
    mut items: Vec<T>,
    key: impl Fn(&T) -> String,
) -> crate::Result<wire::Page<T>> {
    let request = http::page_request(&r.ctx.cfg, &r.query)?;
    let limit = request.limit.unwrap_or(DEFAULT_LIMIT).clamp(1, MAX_LIMIT) as usize;
    let after = match &request.page_token {
        None => String::new(),
        Some(t) => hex::decode(t)
            .ok()
            .and_then(|b| String::from_utf8(b).ok())
            .ok_or_else(|| Error::invalid_at("page_token", "not a page token of this list"))?,
    };
    items.sort_by_key(&key);
    let mut items: Vec<T> = items.into_iter().filter(|t| key(t) > after).collect();
    let next = if items.len() > limit {
        items.truncate(limit);
        items.last().map(|t| hex::encode(key(t).as_bytes()))
    } else {
        None
    };
    Ok(wire::Page {
        items,
        next_page_token: next,
    })
}

/// `GET /v2/apps/{app_id}/pods`.
pub async fn pods(Path(id): Path<String>, r: Req) -> ApiResult {
    read_barrier(&r).await?;
    let pods = current_pods(&r, &id).await?;
    let items: Vec<wire::Pod> = pods
        .iter()
        .map(|p| pod_dto(p, usage_of(&r, &p.alloc).as_ref()))
        .collect();
    http::ok(&page_by(&r, items, |p| p.id.clone())?)
}

/// Where a pod's log is: its instance, machine and allocation index.
type LogTarget = (InstanceId, MachineId, LogIndex);

/// The raw log bytes of a container, from this machine or the one running it. A run's
/// attempt (P8: a handler pod) is read from the job log, which outlives its container.
async fn open_logs(
    r: &Req,
    (i, machine, allocated_at): &LogTarget,
    follow: bool,
) -> crate::Result<BoxStream<'static, crate::Result<Bytes>>> {
    let (cluster, state) = voter(&r.ctx)?;
    let machine = *machine;
    let local = machine == cluster.identity.machine && r.ctx.machine.is_some();
    if local
        && is_run(i)
        && let Some(m) = r.ctx.machine.as_ref()
    {
        return Ok(crate::machine::joblogs::stream(m, i, follow).await?.boxed());
    }
    let resp: Response<Body> = if local {
        crate::api::peer::local_logs(&r.ctx, i, follow)
            .await
            .map_err(|e| e.0)?
    } else {
        let reader = state.clone();
        let rec = blocking(move || reader.machine(machine))
            .await?
            .ok_or_else(|| Error::unavailable(format!("machine {machine} is gone")))?;
        let addr = rec.info.advertise;
        let path = format!(
            "/peer/v1/{}/{}/{}/{}/logs{}",
            if is_run(i) { "jobs" } else { "instances" },
            i.app,
            i.pod,
            i.ordinal,
            if follow { "?follow=1" } else { "" }
        );
        let req = Request::builder()
            .method(Method::GET)
            .uri(path)
            .header(header::HOST, addr.to_string())
            .body(http_body_util::Full::new(Bytes::new()))
            .map_err(|e| Error::internal(format!("log request: {e}")))?;
        let tls = http::member_tls(cluster, machine)?;
        let resp = http::send_from(
            crate::api::client::listen_bind(r.ctx.cfg.listen),
            addr,
            Some(tls),
            req,
            PEER_TIMEOUT,
        )
        .await?;
        if !resp.status().is_success() {
            return Err(Error::unavailable(format!(
                "machine {machine} did not serve the logs of pod {} ({})",
                pod_id(i, *allocated_at),
                resp.status()
            )));
        }
        http::relay(resp)
    };
    Ok(resp
        .into_body()
        .into_data_stream()
        .map(|b| b.map_err(|e| Error::unavailable(format!("log stream broke: {e}"))))
        .boxed())
}

/// Splits a byte stream into lines (without their `\n`); a broken stream ends the lines.
fn split_lines(bytes: BoxStream<'static, crate::Result<Bytes>>) -> BoxStream<'static, String> {
    struct S {
        bytes: BoxStream<'static, crate::Result<Bytes>>,
        buf: Vec<u8>,
        ready: VecDeque<String>,
        done: bool,
    }
    let text = |b: &[u8]| {
        String::from_utf8_lossy(b)
            .trim_end_matches(['\n', '\r'])
            .to_string()
    };
    let s = S {
        bytes,
        buf: Vec::new(),
        ready: VecDeque::new(),
        done: false,
    };
    stream::unfold(s, move |mut s| async move {
        loop {
            if let Some(line) = s.ready.pop_front() {
                return Some((line, s));
            }
            if s.done {
                return None;
            }
            match s.bytes.next().await {
                Some(Ok(chunk)) => {
                    s.buf.extend_from_slice(&chunk);
                    while let Some(p) = s.buf.iter().position(|b| *b == b'\n') {
                        let line: Vec<u8> = s.buf.drain(..=p).collect();
                        s.ready.push_back(text(&line));
                    }
                    while s.buf.len() > MAX_LINE {
                        let line: Vec<u8> = s.buf.drain(..MAX_LINE).collect();
                        s.ready.push_back(text(&line));
                    }
                }
                Some(Err(e)) => {
                    tracing::debug!("log stream ended: {e}");
                    s.done = true;
                }
                None => s.done = true,
            }
            if s.done && !s.buf.is_empty() {
                let rest = std::mem::take(&mut s.buf);
                s.ready.push_back(text(&rest));
            }
        }
    })
    .boxed()
}

/// One pod's lines: the last `tail` (all when `None`), then, when following, every new one.
async fn pod_lines(
    r: &Req,
    a: &LogTarget,
    follow: bool,
    tail: Option<usize>,
) -> crate::Result<BoxStream<'static, String>> {
    let Some(n) = tail else {
        return Ok(split_lines(open_logs(r, a, follow).await?));
    };
    let lines: Vec<String> = split_lines(open_logs(r, a, false).await?).collect().await;
    let seen = lines.len();
    let last: Vec<String> = lines.into_iter().skip(seen.saturating_sub(n)).collect();
    if !follow {
        return Ok(stream::iter(last).boxed());
    }
    // The followed stream repeats what is retained first: skip what the tail already read.
    let rest = split_lines(open_logs(r, a, true).await?).skip(seen);
    Ok(stream::iter(last).chain(rest).boxed())
}

/// `GET /v2/apps/{app_id}/logs` (§13.2).
pub async fn logs(Path(id): Path<String>, r: Req) -> ApiResult {
    let follow = match r.query.get("follow").map(String::as_str) {
        None | Some("false") | Some("0") => false,
        Some("true") | Some("1") | Some("") => true,
        Some(_) => return Err(Error::invalid_at("follow", "must be true or false").into()),
    };
    let tail = match r.query.get("tail") {
        None => None,
        Some(s) if !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit()) => {
            Some(s.parse::<usize>().unwrap_or(usize::MAX))
        }
        Some(_) => {
            return Err(Error::invalid_at("tail", "must be a non-negative integer").into());
        }
    };
    match r.query.get("stream").map(String::as_str) {
        None | Some("all") => {}
        Some("stdout" | "stderr") => {
            return unavailable(
                "log stream selection (stream=stdout|stderr: the container runtime merges \
                 both streams)",
            );
        }
        Some(_) => {
            return Err(Error::invalid_at("stream", "must be stdout, stderr or all").into());
        }
    }
    if r.query.contains_key("since") {
        return unavailable("log time filtering (since)");
    }
    read_barrier(&r).await?;
    let pods = current_pods(&r, &id).await?;
    let wanted = r.query.get("pod_id");
    let mut chosen: Vec<LogTarget> = Vec::new();
    for PodRow { alloc: a, .. } in pods {
        if a.state != AllocationState::Active {
            continue;
        }
        let pid = pod_id(&a.instance, a.allocated_at);
        // P8: a handler pod's lines are read when it is named, not among every pod's.
        let all = wanted.is_none() && !is_run(&a.instance);
        if all || wanted.is_some_and(|w| *w == pid) {
            chosen.push((a.instance, a.machine, a.allocated_at));
        }
    }
    if let Some(w) = wanted {
        if chosen.is_empty() {
            // P8: a handler-run pod of this app, also after its attempt ended.
            let (_, state) = voter(&r.ctx)?;
            let (reader, app, pod) = (state.clone(), id.clone(), w.clone());
            match blocking(move || reader.handler_pod(&app, &pod)).await? {
                Some((instance, machine)) => chosen.push((instance, machine, 0)),
                None => {
                    return Err(
                        Error::not_found(format!("pod {w:?} is not a pod of app {id:?}")).into(),
                    );
                }
            }
        }
    }
    let mut streams: Vec<BoxStream<'static, Bytes>> = Vec::new();
    for a in &chosen {
        let lines = match pod_lines(&r, a, follow, tail).await {
            Ok(l) => l,
            // One named pod: its error. Every pod: best effort (§13.2), the others still stream.
            Err(e) if wanted.is_some() => return Err(e.into()),
            Err(e) => {
                tracing::debug!(pod = %a.0, "logs not available: {e}");
                continue;
            }
        };
        let (app, pid) = (a.0.app.clone(), pod_id(&a.0, a.2));
        streams.push(
            lines
                .map(move |message| {
                    let log = wire::Log {
                        timestamp: now_ms(),
                        app_id: app.clone(),
                        pod_id: pid.clone(),
                        stream: wire::LogStream::Stdout,
                        message,
                    };
                    let mut line = serde_json::to_vec(&log).unwrap_or_default();
                    line.push(b'\n');
                    Bytes::from(line)
                })
                .boxed(),
        );
    }
    // No error line: a pod that goes away ends only its own lines (best effort, §13.2).
    let merged = stream::select_all(streams);
    let body = stream::unfold(merged, |mut merged| async move {
        match tokio::time::timeout(KEEPALIVE, merged.next()).await {
            Err(_) => Some((Ok::<_, std::io::Error>(Bytes::from_static(b"\n")), merged)),
            Ok(Some(line)) => Some((Ok(line), merged)),
            Ok(None) => None,
        }
    });
    let mut resp = Response::new(Body::from_stream(body));
    resp.headers_mut().insert(
        header::CONTENT_TYPE,
        HeaderValue::from_static("application/x-ndjson"),
    );
    Ok(resp)
}

/// `GET /v2/apps/{app_id}/deliveries`.
/// `GET /v2/apps/{app_id}/deliveries` (P8): the app's handler deliveries, newest first.
pub async fn deliveries(Path(id): Path<String>, r: Req) -> ApiResult {
    let page = super::events::cluster_pagination(&r, ("app_deliveries", &id))?;
    read_barrier(&r).await?;
    let (_, state) = voter(&r.ctx)?;
    let (reader, app, request) = (state.clone(), id.clone(), page.request.clone());
    let rows = blocking(move || reader.handler_deliveries(&app, &request))
        .await?
        .ok_or_else(|| not_found(&id))?;
    let next = page.next_token(rows.next_page_token)?;
    http::ok(&serde_json::json!({"items": rows.items, "next_page_token": next}))
}

/// `GET /v2/apps/{app_id}/metrics` (P9: `scaling::api`).
pub async fn app_metrics(r: Req) -> ApiResult {
    crate::scaling::api::app_metrics(r).await
}
