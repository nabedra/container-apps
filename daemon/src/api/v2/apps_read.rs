//! Owner: P3 (P8: deliveries, P9: app_metrics). App status, pods and logs (v2.md §11.2,
//! §13.2).
//!
//! - `status`: the app's current generation by the deployment rules of v2.md §10.2; a
//!   `pending` app says why in `message` (its first pod with no machine).
//! - `pods`: the app's current pods ([`pod_dto`], also `GET /v2/machines/{id}/pods`), and every
//!   pod that should run and has no machine (`machine_id: null`, status `pending`, the reason
//!   in `message`; decision 31).
//! - `logs`: NDJSON `Log` lines of one pod or every current app pod, read on the machines
//!   that run them (locally or through the peer API), with `follow`, `tail`, `stream` and
//!   `pod_id`. Each line has the stream it was written to and the time the container runtime
//!   recorded it. `since` is not part of v2.md §13.2 and answers `unavailable`.

use super::deploy::read_barrier;
use super::{Req, unavailable, voter};
use crate::api::http::{self, ApiResult};
use crate::error::Error;
use crate::state::rollout::{PodDetail, PodRow, is_run, pod_id};
use crate::state::volumes_v2::MAIN_POD;
use crate::types::*;
use crate::v2::wire;
use axum::body::{Body, Bytes};
use axum::extract::Path;
use axum::http::{HeaderValue, Method, Request, Response, header};
use futures_util::stream::{self, BoxStream, StreamExt};
use std::collections::{BTreeMap, BTreeSet};
use std::time::Duration;

/// An empty line after this much silence keeps idle connections open (§13).
const KEEPALIVE: Duration = Duration::from_secs(15);
/// Headers of a machine's log answer arrive within this.
const PEER_TIMEOUT: Duration = Duration::from_secs(30);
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

/// A pod's machine as its status sees it ([`Reach::of`]).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum Reach {
    /// Not committed unreachable.
    Reachable,
    /// Committed unreachable (or gone).
    Unreachable,
    /// Committed unreachable, it holds the data of the local persistent volume of the pod's
    /// slot (G14, `volume_home`), and the slot is still wanted: the slot waits for that machine
    /// (decision 87), also while a restart or a redeploy retires the pod (a stateful slot is
    /// stopped before it starts again, so it has no other entry).
    HoldsVolume,
}

/// The machines of a list of pods that are committed unreachable, and on them the still
/// wanted slots whose local persistent volume lives there ([`machine_reach`]).
pub(super) struct Unreachable {
    machines: BTreeSet<MachineId>,
    waiting: BTreeSet<(MachineId, InstanceId)>,
}

impl Reach {
    /// Where `a`'s machine stands.
    pub(super) fn of(u: &Unreachable, a: &AllocationRecord) -> Reach {
        if !u.machines.contains(&a.machine) {
            Reach::Reachable
        } else if u.waiting.contains(&(a.machine, a.instance.clone())) {
            Reach::HoldsVolume
        } else {
            Reach::Unreachable
        }
    }
}

/// `Pod.status` (v2.md §9). A pod on a machine committed unreachable is `unknown` (decision
/// 43: its machine reports no usable state), from that commit until the machine is reachable
/// again; a pod whose slot is still wanted and keeps its local persistent volume on that
/// machine is `pending` instead, also while it is being retired (decision 87: the slot waits
/// for its machine). A pod whose allocation is being
/// released is `stopped` when its app is stopped (`apps.stop`: the pod reads `stopped` from the
/// stop's commit until its machine confirms the container removed, after which it is no
/// longer listed) and `draining` otherwise (retired by a rollout, a scale-down, a restart or a
/// machine drain).
fn pod_status(
    a: &AllocationRecord,
    detail: Option<&PodDetail>,
    app_stopped: bool,
    reach: Reach,
) -> wire::PodStatus {
    use wire::PodStatus as S;
    match (a.state, a.status) {
        _ if reach == Reach::HoldsVolume => S::Pending,
        _ if reach == Reach::Unreachable => S::Unknown,
        (AllocationState::Stopping, _) if app_stopped => S::Stopped,
        (AllocationState::Stopping, _) => S::Draining,
        (_, CommittedStatus::Ready) => S::Ready,
        (_, CommittedStatus::Failed) => S::Failed,
        (_, CommittedStatus::Scheduled) => match detail.and_then(|d| d.status.as_deref()) {
            Some("pulling") => S::Pulling,
            Some("starting") => S::Starting,
            // A run's attempt (a handler-run pod) is never committed `ready`: its machine's
            // `running` (or `ready`) is its status.
            Some("running" | "ready") => S::Running,
            Some("failed") => S::Failed,
            Some("unknown") => S::Unknown,
            _ => S::Pending,
        },
    }
}

/// The public `Pod` of an allocation (v2.md §9): its id ([`pod_id`]), status and reason from
/// what its machine last reported, and its latest usage sample. `app_stopped`: its app is
/// stopped ([`stopped_apps`]). `reach`: its machine ([`machine_reach`]); when that machine is
/// committed unreachable the pod is `unknown` (or `pending`, [`Reach::HoldsVolume`]), not
/// ready, and says why.
pub(super) fn pod_dto(
    row: &PodRow,
    usage: Option<&Usage>,
    app_stopped: bool,
    reach: Reach,
) -> wire::Pod {
    let (a, detail) = (&row.alloc, row.detail.as_ref());
    let machine_reachable = reach == Reach::Reachable;
    let ready = machine_reachable
        && a.state == AllocationState::Active
        && a.status == CommittedStatus::Ready;
    let run = a.instance.pod.split_once('.');
    wire::Pod {
        id: pod_id(&a.instance, a.allocated_at),
        app_id: run.is_none().then(|| a.instance.app.clone()),
        slot: run.is_none().then_some(a.instance.ordinal),
        job_id: run.map(|(job, _)| job.to_owned()),
        run_id: run.map(|(_, id)| id.to_owned()),
        resources: row.resources.clone(),
        machine_id: Some(a.machine.to_string()),
        generation: a.generation,
        image: row.image.clone(),
        status: pod_status(a, detail, app_stopped, reach),
        ready,
        addresses: vec![a.ip.to_string()],
        // The placement time: the detail row is written in the entry that places the pod
        // (`state::rollout::allocated`, from `alloc::insert_alloc`), so a listed pod has it.
        // Never 0 (decision 38): without a row, the time of this answer.
        created_at: detail.map_or_else(now_ms, |d| d.created_at),
        message: if !machine_reachable {
            Some(format!("machine {} is unreachable", a.machine))
        } else if ready {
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

/// The apps of `apps` that are stopped (`apps.stop` sets the app's flag; a 1.0.0 pod stop sets
/// its pod's). Read after the pods it describes, so a stop committed between the two reads
/// still reads stopped.
pub(super) async fn stopped_apps(
    r: &Req,
    apps: BTreeSet<String>,
) -> crate::Result<BTreeSet<String>> {
    if apps.is_empty() {
        return Ok(BTreeSet::new());
    }
    let (_, state) = voter(&r.ctx)?;
    let reader = state.clone();
    blocking(move || {
        let flag = |row: Option<crate::state::ResourceRow>| {
            row.is_some_and(|row| {
                row.spec
                    .get("stopped")
                    .and_then(serde_json::Value::as_bool)
                    .unwrap_or(false)
            })
        };
        let mut out = BTreeSet::new();
        for app in apps {
            if flag(reader.resource(Kind::App, None, &app)?)
                || flag(reader.resource(Kind::Pod, Some(&app), MAIN_POD)?)
            {
                out.insert(app);
            }
        }
        Ok(out)
    })
    .await
}

/// The apps of `pods` whose pod is being released and that are stopped: what [`pod_dto`]
/// needs to tell `stopped` from `draining`.
pub(super) async fn stopped_apps_of(r: &Req, pods: &[PodRow]) -> crate::Result<BTreeSet<String>> {
    let releasing: BTreeSet<String> = pods
        .iter()
        .filter(|p| p.alloc.state == AllocationState::Stopping)
        .map(|p| p.alloc.instance.app.clone())
        .collect();
    stopped_apps(r, releasing).await
}

/// The machines of `pods` that are committed unreachable (or gone), and the pods on them whose
/// slot is still wanted and keeps its local persistent volume there: what [`pod_dto`] needs to
/// tell `unknown` (decision 43) from `pending` (decision 87). A slot is wanted while its app is
/// declared and not stopped (`apps.stop`) and the slot is below the pod's desired scale. The
/// volume homes and the declarations are read only for unreachable machines.
pub(super) async fn machine_reach(r: &Req, pods: &[PodRow]) -> crate::Result<Unreachable> {
    let mut placed: BTreeMap<MachineId, Vec<InstanceId>> = BTreeMap::new();
    for p in pods {
        placed
            .entry(p.alloc.machine)
            .or_default()
            .push(p.alloc.instance.clone());
    }
    let mut out = Unreachable {
        machines: BTreeSet::new(),
        waiting: BTreeSet::new(),
    };
    if placed.is_empty() {
        return Ok(out);
    }
    let (_, state) = voter(&r.ctx)?;
    let reader = state.clone();
    blocking(move || {
        // (app, pod) -> the desired scale while the app is not stopped, else 0.
        let mut wanted: BTreeMap<(String, String), u32> = BTreeMap::new();
        for (m, instances) in placed {
            if reader.machine(m)?.is_some_and(|rec| rec.reachable) {
                continue;
            }
            out.machines.insert(m);
            let homed = reader.volume_homes_on(m)?;
            for i in instances.into_iter().filter(|i| homed.contains(i)) {
                let key = (i.app.clone(), i.pod.clone());
                let scale = match wanted.get(&key) {
                    Some(n) => *n,
                    None => {
                        let n = wanted_scale(&reader, &i.app, &i.pod)?;
                        wanted.insert(key, n);
                        n
                    }
                };
                if i.ordinal < scale {
                    out.waiting.insert((m, i));
                }
            }
        }
        Ok(out)
    })
    .await
}

/// The desired scale of pod `pod` of `app`: its `replicas`, or 0 when the pod is not declared
/// or it or its app is stopped.
fn wanted_scale(reader: &crate::state::StateReader, app: &str, pod: &str) -> crate::Result<u32> {
    let stopped = |row: &crate::state::ResourceRow| {
        row.spec
            .get("stopped")
            .and_then(serde_json::Value::as_bool)
            .unwrap_or(false)
    };
    let Some(pod_row) = reader.resource(Kind::Pod, Some(app), pod)? else {
        return Ok(0);
    };
    if stopped(&pod_row)
        || reader
            .resource(Kind::App, None, app)?
            .is_some_and(|row| stopped(&row))
    {
        return Ok(0);
    }
    Ok(pod_row
        .spec
        .get("replicas")
        .and_then(serde_json::Value::as_u64)
        .map_or(0, |n| u32::try_from(n).unwrap_or(u32::MAX)))
}

/// The id of a pod that should run and has no machine (v2.md §9, decision 31): stable while it
/// waits, and never the id of a placed pod (those end in the allocation's log index).
fn pending_pod_id(i: &InstanceId) -> String {
    if i.pod == MAIN_POD {
        format!("{}:{}:pending", i.app, i.ordinal)
    } else {
        format!("{}:{}-{}:pending", i.app, i.pod, i.ordinal)
    }
}

/// The app's pods that should run and have no machine (decision 31), as `Pod`s with
/// `machine_id: null`, status `pending` and the reason in `message`. Only computed when
/// `AppStatus.pending_pods` says there are some: it reads the whole cluster (the scheduler's
/// dry pass needs every machine and allocation).
async fn unplaced_pods(r: &Req, app: &str) -> crate::Result<Vec<wire::Pod>> {
    let (_, state) = voter(&r.ctx)?;
    let reader = state.clone();
    let name = app.to_string();
    let now = now_ms();
    let unplaced = blocking(move || {
        let at_maximum = reader.read(|c| crate::state::shortage::at_maximum(c, now))?;
        Ok(crate::scheduler::unplaced(
            &reader.snapshot()?,
            &name,
            MAIN_POD,
            at_maximum,
        ))
    })
    .await?;
    Ok(unplaced
        .into_iter()
        .map(|u| wire::Pod {
            id: pending_pod_id(&u.instance),
            app_id: Some(u.instance.app.clone()),
            slot: Some(u.instance.ordinal),
            job_id: None,
            run_id: None,
            resources: u.resources,
            machine_id: None,
            generation: u.generation,
            image: u.image,
            status: wire::PodStatus::Pending,
            ready: false,
            addresses: Vec::new(),
            // It was never created: the time of this answer.
            created_at: now,
            message: Some(u.reason),
            cpu_usage: None,
            memory_usage: None,
        })
        .collect())
}

/// `GET /v2/apps/{app_id}/status`. A `pending` app's `message` is the reason of its first pod
/// that has no machine (decision 31).
pub async fn status(Path(id): Path<String>, r: Req) -> ApiResult {
    read_barrier(&r).await?;
    let (_, state) = voter(&r.ctx)?;
    let reader = state.clone();
    let app = id.clone();
    let mut status = blocking(move || reader.app_status(&app))
        .await?
        .ok_or_else(|| not_found(&id))?;
    if status.state == wire::DeploymentState::Pending
        && status.message.is_none()
        && status.pending_pods > 0
        && let Some(first) = unplaced_pods(&r, &id).await?.into_iter().next()
    {
        status.message = first
            .message
            .map(|reason| format!("pod {}: {reason}", first.id));
    }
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
    // The same rule `GET /v2/cluster/status` counts with (decision 54).
    Ok(pods
        .into_iter()
        .filter(|p| crate::state::rollout::listed_by_app_pods(&p.alloc.instance))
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

/// `GET /v2/apps/{app_id}/pods`: the placed pods (app pods, and the attempts of running
/// handler runs), then every pod that should run and has no machine (decision 31: during a
/// rollout with no room, the one surge pod it waits for).
pub async fn pods(Path(id): Path<String>, r: Req) -> ApiResult {
    read_barrier(&r).await?;
    let pods = current_pods(&r, &id).await?;
    let stopped = stopped_apps_of(&r, &pods).await?;
    let unreachable = machine_reach(&r, &pods).await?;
    let mut items: Vec<wire::Pod> = pods
        .iter()
        .map(|p| {
            pod_dto(
                p,
                usage_of(&r, &p.alloc).as_ref(),
                stopped.contains(&p.alloc.instance.app),
                Reach::of(&unreachable, &p.alloc),
            )
        })
        .collect();
    let (_, state) = voter(&r.ctx)?;
    let (reader, app) = (state.clone(), id.clone());
    let pending = blocking(move || reader.app_status(&app))
        .await?
        .is_some_and(|s| s.pending_pods > 0);
    if pending {
        items.extend(unplaced_pods(&r, &id).await?);
    }
    http::ok(&page_by(&r, items, |p| p.id.clone())?)
}

/// Where a pod's log is: its instance, machine and allocation index.
type LogTarget = (InstanceId, MachineId, LogIndex);

/// The log lines of one pod, from this machine or the one running it. An app pod is read
/// from the container of exactly its allocation (the pod, not its slot); a run's attempt
/// (P8: a handler pod) from the job log, which outlives its container. `request_id`: the id
/// of this request, which the machine running the pod answers and logs under (one request,
/// one id: `http::request_id`).
async fn open_logs(
    r: &Req,
    (i, machine, allocated_at): &LogTarget,
    query: &LogQuery,
    request_id: Option<&str>,
) -> crate::Result<LogLines> {
    let (cluster, state) = voter(&r.ctx)?;
    let (machine, allocated_at) = (*machine, *allocated_at);
    if machine == cluster.identity.machine
        && let Some(m) = r.ctx.machine.as_ref()
    {
        return if is_run(i) {
            crate::machine::joblogs::stream(m, i, query).await
        } else {
            crate::machine::logs(m, i, Some(allocated_at), query).await
        };
    }
    let resp: Response<Body> = {
        let reader = state.clone();
        let rec = blocking(move || reader.machine(machine))
            .await?
            .ok_or_else(|| Error::unavailable(format!("machine {machine} is gone")))?;
        let addr = rec.info.advertise;
        // A run's attempt has one allocation per attempt: the job route needs no index.
        let path = if is_run(i) {
            format!(
                "/peer/v1/jobs/{}/{}/{}/logs{}",
                i.app,
                i.pod,
                i.ordinal,
                crate::api::peer::log_query_string(query)
            )
        } else {
            format!(
                "/peer/v1/instances/{}/{}/{}/logs{}&allocated_at={allocated_at}",
                i.app,
                i.pod,
                i.ordinal,
                crate::api::peer::log_query_string(query)
            )
        };
        let mut req = Request::builder()
            .method(Method::GET)
            .uri(path)
            .header(header::HOST, addr.to_string());
        if let Some(id) = request_id {
            req = req.header(http::REQUEST_ID_HEADER, id);
        }
        let req = req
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
        if resp.status() == axum::http::StatusCode::NOT_FOUND {
            return Err(Error::not_found(if is_run(i) {
                format!(
                    "no log of pod {} is kept on machine {machine}",
                    pod_id(i, allocated_at)
                )
            } else {
                format!(
                    "the container of pod {} is gone from machine {machine}",
                    pod_id(i, allocated_at)
                )
            }));
        }
        if !resp.status().is_success() {
            return Err(Error::unavailable(format!(
                "machine {machine} did not serve the logs of pod {} ({})",
                pod_id(i, allocated_at),
                resp.status()
            )));
        }
        http::relay(resp)
    };
    let body = resp
        .into_body()
        .into_data_stream()
        .map(|b| b.map_err(|e| Error::unavailable(format!("log stream broke: {e}"))));
    Ok(crate::api::peer::log_lines_of(body))
}

/// The public `Log` (v2.md §9) of one line of a pod.
pub(super) fn log_dto(app_id: &str, pod_id: &str, line: LogLine) -> wire::Log {
    wire::Log {
        timestamp: line.timestamp,
        app_id: app_id.to_string(),
        pod_id: pod_id.to_string(),
        stream: match line.stream {
            LogSource::Stdout => wire::LogStream::Stdout,
            LogSource::Stderr => wire::LogStream::Stderr,
        },
        message: line.message,
    }
}

/// `follow`, `tail` and `stream` of a log request (v2.md §13.2).
pub(super) fn log_query(r: &Req) -> crate::Result<LogQuery> {
    let follow = match r.query.get("follow").map(String::as_str) {
        None | Some("false") | Some("0") => false,
        Some("true") | Some("1") | Some("") => true,
        Some(_) => return Err(Error::invalid_at("follow", "must be true or false")),
    };
    let tail = match r.query.get("tail") {
        None => None,
        Some(s) if !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit()) => {
            Some(s.parse::<usize>().unwrap_or(usize::MAX))
        }
        Some(_) => return Err(Error::invalid_at("tail", "must be a non-negative integer")),
    };
    let (stdout, stderr) = match r.query.get("stream").map(String::as_str) {
        None | Some("all") => (true, true),
        Some("stdout") => (true, false),
        Some("stderr") => (false, true),
        Some(_) => {
            return Err(Error::invalid_at("stream", "must be stdout, stderr or all"));
        }
    };
    Ok(LogQuery {
        follow,
        tail,
        stdout,
        stderr,
    })
}

/// `GET /v2/apps/{app_id}/logs` (§13.2). Each line carries the stream it was written to and
/// the time the container runtime recorded it. `tail` counts lines of the selected streams,
/// per pod, and applies with and without `follow`.
pub async fn logs(
    Path(id): Path<String>,
    rid: Option<axum::Extension<http::RequestId>>,
    r: Req,
) -> ApiResult {
    let request_id = rid.map(|axum::Extension(http::RequestId(id))| id);
    let query = log_query(&r)?;
    // Not part of v2.md §13.2.
    if r.query.contains_key("since") {
        return unavailable("log time filtering (since)");
    }
    read_barrier(&r).await?;
    let pods = current_pods(&r, &id).await?;
    let wanted = r.query.get("pod_id");
    let mut chosen: Vec<LogTarget> = Vec::new();
    for PodRow { alloc: a, .. } in pods {
        let pid = pod_id(&a.instance, a.allocated_at);
        // Every current app pod; a pod named by its id also while it drains after a rollout
        // replaced it (its container is read until the machine removes it). P8: a handler
        // pod's lines are read when it is named, not among every pod's.
        let take = match wanted {
            None => a.state == AllocationState::Active && !is_run(&a.instance),
            Some(w) => *w == pid,
        };
        if take {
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
        let lines = match open_logs(&r, a, &query, request_id.as_deref()).await {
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
                // A broken read ends only this pod's lines (best effort, §13.2).
                .take_while(|line| {
                    if let Err(e) = line {
                        tracing::debug!("log stream ended: {e}");
                    }
                    std::future::ready(line.is_ok())
                })
                .filter_map(move |line| {
                    let out = line.ok().map(|line| {
                        let mut bytes =
                            serde_json::to_vec(&log_dto(&app, &pid, line)).unwrap_or_default();
                        bytes.push(b'\n');
                        Bytes::from(bytes)
                    });
                    std::future::ready(out)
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
    // Decision 64: the app and its pods as committed (the samples themselves are memory).
    read_barrier(&r).await?;
    crate::scaling::api::app_metrics(r).await
}
