//! Owner: P3. Plan: `cluster/app/pod_spec.md` ("health"), DECISIONS 11.
//!
//! Startup, readiness and liveness probes per running instance, all through
//! [`crate::ContainerRuntime::probe`] (by default: HTTP and TCP from the host to the pod
//! address, exec through the runtime). One watcher task per running container of a listed
//! active allocation:
//!
//! - Start-up tolerance: while the startup check has not passed, for at most its
//!   `interval x retries` (5 minutes for a pod, DECISIONS 11), the pod gets no traffic and
//!   no failure restarts it. It is tried as soon as the container runs and then at waits that
//!   widen to its interval ([`startup_wait`]), so a pod is ready soon after it listens.
//! - Readiness gates the `Ready` status, which gates DNS, routes and the rollout. Without a
//!   readiness check (or without a port for a network check) a running container is ready.
//!   A pod whose container runs and which is not ready reads `running`
//!   ([`crate::state::rollout::UP_PREFIX`]).
//! - Liveness (DECISIONS 11): `retries` consecutive failures restart a one-pod app's pod at
//!   once. A pod of a multi-pod app is first pulled from traffic; once it has been out for two
//!   liveness intervals, it is restarted only if another pod of the app is serving. Every pod
//!   that fails within the same probe period has pulled itself by then, wherever it runs, so
//!   when they all fail together none is restarted: they stay out of traffic and running until
//!   their liveness check passes again (the daemon never restarts every pod of an app at once).

use crate::types::*;
use http_body_util::{BodyExt, Empty};
use std::collections::HashMap;
use std::sync::{Arc, Mutex};
use std::time::Duration;

/// Health restarts per container on this machine: how many ran back to back and when the
/// last one ran. The first restart after a quiet spell runs at once; repeats back off.
type Restarts = Arc<Mutex<HashMap<ContainerId, (u32, tokio::time::Instant)>>>;

/// A restart this long after the previous one starts the count over.
const RESTART_QUIET: Duration = Duration::from_secs(60);

/// The wait before a health restart: none for the first, then the start backoff doubling up
/// to its maximum while restarts keep following each other (a crash loop).
fn restart_delay(ctx: &super::MachineContext, restarts: &Restarts, id: &ContainerId) -> Duration {
    let now = tokio::time::Instant::now();
    let Ok(mut map) = restarts.lock() else {
        return Duration::ZERO;
    };
    let forget = ctx.cfg.start_backoff_max.max(RESTART_QUIET) * 2;
    map.retain(|_, (_, at)| now.saturating_duration_since(*at) < forget);
    let entry = map.entry(id.clone()).or_insert((0, now));
    if now.saturating_duration_since(entry.1) >= RESTART_QUIET {
        entry.0 = 0;
    }
    let n = entry.0;
    let delay = if n == 0 {
        Duration::ZERO
    } else {
        let factor = 1u32 << n.saturating_sub(1).min(16);
        ctx.cfg
            .start_backoff_min
            .saturating_mul(factor)
            .min(ctx.cfg.start_backoff_max)
    };
    // Measured from when the restart runs, so a long backoff does not read as a quiet spell.
    *entry = (n.saturating_add(1), now + delay);
    delay
}

/// Runs a restart in its own task and waits for it. The supervisor aborts a watcher as soon
/// as its container stops running, which the restart itself causes; the detached task keeps
/// that abort from cancelling the restart between its stop and its start.
async fn restart_detached(
    ctx: &super::MachineContext,
    restarts: &Restarts,
    alloc: &ViewAllocation,
    id: &ContainerId,
) {
    let delay = restart_delay(ctx, restarts, id);
    if !delay.is_zero() {
        tracing::info!(instance = %alloc.record.instance, ?delay, "health restart backing off");
        tokio::time::sleep(delay).await;
    }
    let (ctx, alloc, id) = (ctx.clone(), alloc.clone(), id.clone());
    let _ = tokio::spawn(async move { restart(&ctx, &alloc, &id).await }).await;
}

/// One probe result.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ProbeResult {
    Success,
    Failure,
}

async fn http_probe(addr: std::net::SocketAddr, path: &str) -> bool {
    let Ok(stream) = tokio::net::TcpStream::connect(addr).await else {
        return false;
    };
    let Ok((mut sender, conn)) =
        hyper::client::conn::http1::handshake(hyper_util::rt::TokioIo::new(stream)).await
    else {
        return false;
    };
    tokio::spawn(async move {
        let _ = conn.await;
    });
    let path = if path.starts_with('/') { path } else { "/" };
    let Ok(req) = hyper::Request::builder()
        .method("GET")
        .uri(path)
        .header(hyper::header::HOST, addr.to_string())
        .header(hyper::header::USER_AGENT, "nca-health")
        .body(Empty::<bytes::Bytes>::new())
    else {
        return false;
    };
    match sender.send_request(req).await {
        Ok(resp) => {
            let ok = (200..400).contains(&resp.status().as_u16());
            let _ = http_body_util::Limited::new(resp.into_body(), 64 * 1024)
                .collect()
                .await;
            ok
        }
        Err(_) => false,
    }
}

/// The real network probe from the host to a pod at `ip` (the default of
/// [`crate::ContainerRuntime::probe`]): `GET <path>` answered 2xx/3xx, or a TCP connect.
/// An exec probe is not a network probe (`false`). Unbounded: the caller applies the timeout.
pub async fn network_probe(ip: std::net::Ipv4Addr, probe: &Probe) -> bool {
    match probe {
        Probe::Http { path, port } => http_probe((ip, port.unwrap_or(80)).into(), path).await,
        Probe::Tcp { port } => tokio::net::TcpStream::connect((ip, *port)).await.is_ok(),
        Probe::Exec { .. } => false,
    }
}

/// Runs one probe against an instance at `ip`, bounded by the check's timeout.
pub async fn probe(
    runtime: &dyn crate::ContainerRuntime,
    container: &ContainerId,
    ip: std::net::Ipv4Addr,
    check: &HealthCheck,
) -> ProbeResult {
    let timeout = parse_duration(&check.timeout).unwrap_or(Duration::from_secs(2));
    let started = tokio::time::Instant::now();
    let kind = match &check.probe {
        Probe::Http { .. } => "http",
        Probe::Tcp { .. } => "tcp",
        Probe::Exec { .. } => "exec",
    };
    let ok = tokio::time::timeout(timeout, runtime.probe(container, ip, check))
        .await
        .unwrap_or(false);
    tracing::debug!(
        container = %container,
        probe = kind,
        elapsed_ms = started.elapsed().as_millis() as u64,
        timeout_ms = timeout.as_millis() as u64,
        ok,
        "health probe"
    );
    if ok {
        ProbeResult::Success
    } else {
        ProbeResult::Failure
    }
}

/// A check with the pod's first port filled in for HTTP checks that name none. `None` for an
/// HTTP check of a pod without a port: an app without a port has no network probe.
fn with_port(check: &HealthCheck, pod: &Pod) -> Option<HealthCheck> {
    let mut c = check.clone();
    if let Probe::Http { port, .. } = &mut c.probe {
        if port.is_none() {
            *port = Some(*pod.ports.first()?);
        }
    }
    Some(c)
}

/// The start-up tolerance of a check: its `interval x retries` (2 s x 150 = 5 minutes for a
/// pod, DECISIONS 11).
pub(super) fn tolerance(c: &HealthCheck) -> Duration {
    interval(c).saturating_mul(c.retries.max(1))
}

/// The wait before the next try of a startup check that has been failing for `waited`: a fixed
/// part of that time, at most the check's interval. A network check is one connection from this
/// host, so a pod that listens after `t` is seen at most a sixteenth of `t` later (about 100
/// tries before it is down to one per interval). A command starts a process in the pod: a
/// quarter of `t`, about 30 tries.
fn startup_wait(waited: Duration, check: &HealthCheck) -> Duration {
    let (part, least) = match check.probe {
        Probe::Exec { .. } => (4, Duration::from_millis(10)),
        Probe::Http { .. } | Probe::Tcp { .. } => (16, Duration::from_millis(5)),
    };
    (waited / part).max(least).min(interval(check))
}

/// How long a `Ready` report waits for the container exit reported before it to be committed.
const FAILURE_COMMIT_WAIT: Duration = Duration::from_secs(10);

/// Reports the pod ready. When the last report about it is a container exit (`Failed`; the
/// machine reconciler started the container again since), the failure is committed first:
/// the status queue keeps one report per pod, so a `Ready` queued before the failure was sent
/// would replace it, and the cluster would never see the exit (no `pod.failed`, the reason
/// lost). Waits until the view shows the pod failed, another report replaced the failure, or
/// [`FAILURE_COMMIT_WAIT`] passed.
async fn report_ready(ctx: &super::MachineContext, alloc: &ViewAllocation) {
    let r = &alloc.record;
    let key = super::reconciler::AllocKey::of(alloc);
    let failure_pending = || {
        ctx.status
            .last(&r.instance, r.generation, r.allocated_at)
            .is_some_and(|last| last.status == InstanceStatus::Failed)
            && !ctx.view.current().is_some_and(|view| {
                super::reconciler::row(&view, &key)
                    .is_some_and(|a| a.record.status == CommittedStatus::Failed)
            })
    };
    if failure_pending() {
        let mut views = ctx.view.subscribe();
        let deadline = tokio::time::Instant::now() + FAILURE_COMMIT_WAIT;
        while failure_pending() {
            match tokio::time::timeout_at(deadline, views.changed()).await {
                Ok(Ok(())) => {}
                Ok(Err(_)) | Err(_) => break,
            }
        }
    }
    ctx.status
        .report(report(alloc, InstanceStatus::Ready, None));
}

/// Whether the pod is reported `running` when its container runs: the cluster was told
/// neither that it is ready nor that it failed (a failure stays on the pod until it is ready
/// again). Without a report from this run of the daemon, only a pod committed as neither
/// ready nor failed is (a pod that serves is not taken out of traffic by a restart of its
/// machine's daemon).
fn report_up(ctx: &super::MachineContext, alloc: &ViewAllocation) -> bool {
    let r = &alloc.record;
    match ctx.status.last(&r.instance, r.generation, r.allocated_at) {
        Some(last) => !matches!(
            last.status,
            InstanceStatus::Ready | InstanceStatus::Running | InstanceStatus::Failed
        ),
        None => ctx.view.current().is_some_and(|view| {
            super::reconciler::row(&view, &super::reconciler::AllocKey::of(alloc))
                .is_some_and(|a| a.record.status == CommittedStatus::Scheduled)
        }),
    }
}

/// Whether another pod of the allocation's app serves traffic, as this machine's view
/// shows it (the endpoints of its own apps are always in its view).
fn others_serving(ctx: &super::MachineContext, alloc: &ViewAllocation) -> bool {
    let me = &alloc.record;
    ctx.view.current().is_some_and(|view| {
        view.endpoints.iter().any(|e| {
            e.ready
                && e.instance.app == me.instance.app
                && e.instance.pod == me.instance.pod
                && !(e.instance == me.instance && e.ip == me.ip)
        })
    })
}

fn interval(c: &HealthCheck) -> Duration {
    parse_duration(&c.interval)
        .unwrap_or(Duration::from_secs(10))
        .max(Duration::from_millis(100))
}

fn report(
    alloc: &ViewAllocation,
    status: InstanceStatus,
    message: Option<String>,
) -> InstanceReport {
    InstanceReport {
        instance: alloc.record.instance.clone(),
        generation: alloc.record.generation,
        allocated_at: alloc.record.allocated_at,
        status,
        message,
        removed: false,
        usage: None,
    }
}

/// Restarts a container after a failed startup or liveness check.
async fn restart(ctx: &super::MachineContext, alloc: &ViewAllocation, id: &ContainerId) {
    let grace = alloc
        .pod
        .lifecycle
        .as_ref()
        .and_then(|l| parse_duration(&l.grace_period).ok())
        .unwrap_or(ctx.cfg.stop_grace);
    tracing::info!(instance = %alloc.record.instance, "health check failed: restarting");
    // A restart stops the container like any other stop: `on_stop` first (bounded by the
    // grace period), `on_start` once it runs again (rule "Lifecycle hooks").
    let lifecycle = alloc.pod.lifecycle.as_ref();
    let prepare = async {
        if let Some(cmd) = lifecycle
            .and_then(|l| l.on_stop.as_ref())
            .filter(|c| !c.is_empty())
        {
            match tokio::time::timeout(grace, ctx.runtime.exec(id, cmd)).await {
                Ok(Ok(out)) if out.exit_code == 0 => {}
                Ok(Ok(out)) => {
                    tracing::warn!(hook = "on_stop", exit = out.exit_code, "hook failed")
                }
                Ok(Err(e)) => tracing::warn!(hook = "on_stop", "hook failed: {e}"),
                Err(_) => tracing::warn!(hook = "on_stop", "hook timed out"),
            }
        }
        if let Err(e) = ctx.runtime.stop(id, grace).await {
            tracing::warn!(instance = %alloc.record.instance, "stop for restart failed: {e}");
        }
    };
    let key = super::reconciler::AllocKey::of(alloc);
    match super::start_occurrences::start_existing(ctx, &key, id, prepare).await {
        // A restarted container has a new interface: bound before anything else.
        Ok(true) => {
            ctx.net
                .guard_pods(&[(id.clone(), alloc.record.ip)], true)
                .await;
            // Its watcher ended with the run that was stopped.
            ctx.started.send_modify(|n| *n = n.wrapping_add(1));
        }
        Ok(false) => return,
        Err(e) => {
            tracing::warn!(instance = %alloc.record.instance, "restart failed: {e}");
            return;
        }
    }
    if let Some(cmd) = lifecycle
        .and_then(|l| l.on_start.as_ref())
        .filter(|c| !c.is_empty())
    {
        match tokio::time::timeout(grace, ctx.runtime.exec(id, cmd)).await {
            Ok(Ok(out)) if out.exit_code == 0 => {}
            Ok(Ok(out)) => tracing::warn!(hook = "on_start", exit = out.exit_code, "hook failed"),
            Ok(Err(e)) => tracing::warn!(hook = "on_start", "hook failed: {e}"),
            Err(_) => tracing::warn!(hook = "on_start", "hook timed out"),
        }
    }
}

/// Watches one running container until aborted.
async fn watch(
    ctx: super::MachineContext,
    restarts: Restarts,
    alloc: ViewAllocation,
    id: ContainerId,
) {
    let pod = &alloc.pod;
    let ip = alloc.record.ip;
    let startup = pod.startup.as_ref().and_then(|c| with_port(c, pod));
    let readiness = pod.readiness.as_ref().and_then(|c| with_port(c, pod));
    let liveness = pod.liveness.as_ref().and_then(|c| with_port(c, pod));
    let up = |reason: &str| {
        report(
            &alloc,
            InstanceStatus::Starting,
            Some(crate::state::rollout::up_message(reason)),
        )
    };
    loop {
        // The container runs (it was just started, or started again after a restart) and is
        // not ready until its checks pass (without any, it is ready at once, below).
        if (startup.is_some() || readiness.is_some()) && report_up(&ctx, &alloc) {
            ctx.status.report(up("waiting for the readiness check"));
        }
        // Start-up tolerance: not ready, and no failure restarts the pod, until the startup
        // check passes or its tolerance ends; after that the liveness rule decides.
        if let Some(check) = &startup {
            let began = tokio::time::Instant::now();
            loop {
                if probe(ctx.runtime.as_ref(), &id, ip, check).await == ProbeResult::Success {
                    break;
                }
                let waited = began.elapsed();
                if waited >= tolerance(check) {
                    tracing::info!(instance = %alloc.record.instance,
                        "startup check still failing after the start-up tolerance");
                    break;
                }
                tokio::time::sleep(startup_wait(waited, check)).await;
            }
        }
        let mut ready = readiness.is_none();
        if ready {
            report_ready(&ctx, &alloc).await;
        }
        let (mut ready_failures, mut live_failures) = (0u32, 0u32);
        // Pulled from traffic for failing liveness (since when): out of traffic, running.
        let mut pulled: Option<tokio::time::Instant> = None;
        // "No other pod serving: left running" was reported since the pod was pulled.
        let mut said_held = false;
        // The failing readiness check was reported since the pod last passed it.
        let mut said_unready = false;
        let start = tokio::time::Instant::now();
        let mut next_ready = start;
        let mut next_live = start + liveness.as_ref().map(interval).unwrap_or_default();
        let restarted = loop {
            let now = tokio::time::Instant::now();
            if let Some(r) = &readiness {
                if now >= next_ready {
                    match probe(ctx.runtime.as_ref(), &id, ip, r).await {
                        ProbeResult::Success => {
                            ready_failures = 0;
                            said_unready = false;
                            if !ready && pulled.is_none() {
                                ready = true;
                                report_ready(&ctx, &alloc).await;
                            }
                        }
                        ProbeResult::Failure => {
                            ready_failures += 1;
                            // Out of traffic, or never in: the reason goes on the pod once.
                            if (ready || !said_unready)
                                && pulled.is_none()
                                && ready_failures >= r.retries.max(1)
                            {
                                ready = false;
                                said_unready = true;
                                ctx.status.report(up("readiness check failing"));
                            }
                        }
                    }
                    next_ready = tokio::time::Instant::now() + interval(r);
                }
            }
            if let Some(l) = &liveness {
                if now >= next_live {
                    match probe(ctx.runtime.as_ref(), &id, ip, l).await {
                        ProbeResult::Success => {
                            live_failures = 0;
                            if pulled.take().is_some() {
                                said_held = false;
                                // Back in traffic: at once without a readiness check, else
                                // with its next pass.
                                if readiness.is_none() {
                                    ready = true;
                                    report_ready(&ctx, &alloc).await;
                                }
                            }
                        }
                        ProbeResult::Failure => live_failures += 1,
                    }
                    if live_failures >= l.retries.max(1) {
                        // DECISIONS 11: a one-pod app's pod is restarted.
                        if pod.replicas <= 1 {
                            break true;
                        }
                        match pulled {
                            // First out of traffic, so that every other pod failing in the
                            // same probe period shows as not serving before anyone decides.
                            None => {
                                pulled = Some(now);
                                ready = false;
                                ctx.status
                                    .report(up("liveness check failing: pulled from traffic"));
                            }
                            Some(at) => {
                                let settled = now.saturating_duration_since(at)
                                    >= interval(l).saturating_mul(2);
                                // Restarted only while another pod of the app serves.
                                if settled && others_serving(&ctx, &alloc) {
                                    break true;
                                }
                                if settled && !said_held {
                                    said_held = true;
                                    ctx.status.report(up(
                                        "liveness check failing and no other pod of the app \
                                         serving: pulled from traffic, left running",
                                    ));
                                }
                            }
                        }
                    }
                    next_live = tokio::time::Instant::now() + interval(l);
                }
            }
            let mut wake = start + Duration::from_secs(3600);
            if readiness.is_some() {
                wake = wake.min(next_ready);
            }
            if liveness.is_some() {
                wake = wake.min(next_live);
            }
            if readiness.is_none() && liveness.is_none() {
                // Nothing to probe: stay ready until aborted.
                std::future::pending::<()>().await;
            }
            tokio::time::sleep_until(wake).await;
        };
        if restarted {
            ctx.status.report(report(
                &alloc,
                InstanceStatus::Starting,
                Some(crate::state::rollout::HANGS.into()),
            ));
            restart_detached(&ctx, &restarts, &alloc, &id).await;
        }
    }
}

/// `POST /peer/v1/pods-pass`: pods of this machine.
#[derive(serde::Serialize, serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct PodsPass {
    pub pods: Vec<crate::state::rollout::DetailKey>,
}

/// (1.2.12) Whether each of `pods` runs here and passes its readiness and its liveness check at this
/// moment. A pod that hangs stays ready until a check has failed as often as it may.
pub(crate) async fn pass_now(
    ctx: &super::MachineContext,
    pods: Vec<crate::state::rollout::DetailKey>,
) -> crate::Result<bool> {
    use super::reconciler::AllocKey;
    let view = (ctx.view.current())
        .ok_or_else(|| crate::Error::unavailable("this machine has no view of the cluster yet"))?;
    let containers = ctx.runtime.list().await?;
    let answers = pods
        .into_iter()
        .map(|(instance, generation, allocated_at)| {
            let key = AllocKey {
                instance,
                generation,
                allocated_at,
            };
            let alloc = super::reconciler::row(&view, &key);
            let running = containers.iter().find(|c| {
                c.state == ContainerState::Running
                    && AllocKey::of_container(c).as_ref() == Some(&key)
            });
            async move {
                let (Some(alloc), Some(container)) = (alloc, running) else {
                    return false;
                };
                let pod = &alloc.pod;
                let readiness = pod.readiness.as_ref();
                // Most apps have one check for both.
                let liveness = (pod.liveness.as_ref())
                    .filter(|l| readiness.is_none_or(|r| r.probe != l.probe));
                let checks =
                    (readiness.into_iter().chain(liveness)).filter_map(|c| with_port(c, pod));
                let results = checks.map(|check| async move {
                    probe(ctx.runtime.as_ref(), &container.id, alloc.record.ip, &check).await
                });
                (futures_util::future::join_all(results).await)
                    .iter()
                    .all(|r| *r == ProbeResult::Success)
            }
        });
    Ok((futures_util::future::join_all(answers).await)
        .into_iter()
        .all(|passes| passes))
}

/// Supervises one watcher per running container of a listed active allocation. Watchers are
/// keyed by the allocation (instance, generation, `allocated_at`, A16) and the container, so
/// two generations of one instance on this machine are probed independently.
///
/// A container that exits is started again by the machine reconciler, which reports the exit
/// (`Failed`) first. When both happen between two looks of this loop the container is never
/// seen stopped: a failure reported after its watcher started, while the container runs,
/// means the watcher's state (ready, failures) belongs to the container's previous run, so a
/// fresh watcher replaces it and the pod becomes ready again once it passes its checks.
pub async fn run(ctx: super::MachineContext, mut shutdown: tokio::sync::watch::Receiver<bool>) {
    use super::reconciler::AllocKey;
    type Watcher = (tokio::task::JoinHandle<()>, Option<InstanceReport>);
    let mut watchers: HashMap<(AllocKey, ContainerId), Watcher> = HashMap::new();
    let last = |k: &AllocKey| ctx.status.last(&k.instance, k.generation, k.allocated_at);
    let restarts: Restarts = Arc::default();
    let mut started = ctx.started.subscribe();
    let mut ended = ctx.ended.subscribe();
    let tick = ctx
        .cfg
        .machine_reconcile_interval
        .min(Duration::from_secs(1));
    loop {
        if *shutdown.borrow() || *ctx.gone.borrow() {
            break;
        }
        // Marked seen before the listing: a start during it is looked at right after.
        started.borrow_and_update();
        ended.borrow_and_update();
        if let (Some(view), Ok(observed)) = (ctx.view.current(), ctx.runtime.list().await) {
            let mut wanted = HashMap::new();
            let mut paused = Vec::new();
            for c in observed
                .iter()
                .filter(|c| matches!(c.state, ContainerState::Running | ContainerState::Paused))
            {
                let Some(k) = AllocKey::of_container(c) else {
                    continue;
                };
                if let Some(a) = super::reconciler::row(&view, &k).filter(|a| {
                    a.record.state == AllocationState::Active
                        && a.job.is_none()
                        && !super::view::expired(&view, a, now_ms())
                }) {
                    if c.state == ContainerState::Paused {
                        paused.push(a);
                    } else {
                        wanted.insert((k, c.id.clone()), a.clone());
                    }
                }
            }
            watchers.retain(|k, (h, seen)| {
                let failed_since = last(&k.0).is_some_and(|r| {
                    r.status == InstanceStatus::Failed && seen.as_ref() != Some(&r)
                });
                let keep = wanted.contains_key(k) && !h.is_finished() && !failed_since;
                if !keep {
                    h.abort();
                }
                keep
            });
            // A paused process cannot serve, even on a portless worker. Drop
            // the old watcher before publishing the withdrawal. On resume a
            // fresh watcher proves readiness without recording a restart.
            for a in paused {
                ctx.status.report(report(
                    a,
                    InstanceStatus::Starting,
                    Some("container paused".into()),
                ));
            }
            for (k, a) in wanted {
                if !watchers.contains_key(&k) {
                    let seen = last(&k.0);
                    let h = tokio::spawn(watch(ctx.clone(), restarts.clone(), a, k.1.clone()));
                    watchers.insert(k, (h, seen));
                }
            }
        }
        tokio::select! {
            _ = tokio::time::sleep(tick) => {}
            // A container the reconciler just started is checked without waiting for the tick.
            r = started.changed() => if r.is_err() { break },
            r = ended.changed() => if r.is_err() { break },
            _ = shutdown.changed() => {}
        }
    }
    for (_, (h, _)) in watchers {
        h.abort();
    }
}
