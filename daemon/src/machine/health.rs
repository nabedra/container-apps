//! Owner: P3 (1.1.0; D in 1.0.0). Plan: `cluster/app/pod_spec.md` ("health"), DECISIONS 11.
//!
//! Startup, readiness and liveness probes per running instance, all through
//! [`crate::ContainerRuntime::probe`] (by default: HTTP and TCP from the host to the pod
//! address, exec through the runtime). One watcher task per running container of a listed
//! active allocation:
//!
//! - Start-up tolerance: while the startup check has not passed, for at most its
//!   `interval x retries` (5 minutes for a v2 pod, DECISIONS 11), the pod gets no traffic and
//!   no failure restarts it.
//! - Readiness gates the `Ready` status, which gates DNS, routes and the rollout. Without a
//!   readiness check (or without a port for a network check) a running container is ready.
//! - Liveness: `retries` consecutive failures restart the container when another pod of the
//!   app is serving or the app has one pod. When every pod of a multi-pod app fails together,
//!   the pod is pulled from traffic and left running until its liveness check passes again
//!   (DECISIONS 11: the daemon never restarts every pod of an app at once).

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

/// Per-instance probe state: consecutive failures against `retries`.
#[derive(Debug, Default)]
pub struct ProbeState {
    pub started: bool,
    pub ready: bool,
    pub failures: u32,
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
/// v2 pod, DECISIONS 11).
fn tolerance(c: &HealthCheck) -> Duration {
    interval(c).saturating_mul(c.retries.max(1))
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
        Ok(true) => {}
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
    loop {
        // Start-up tolerance: not ready, and no failure restarts the pod, until the startup
        // check passes or its tolerance ends; after that the liveness rule decides.
        if let Some(check) = &startup {
            let until = tokio::time::Instant::now() + tolerance(check);
            loop {
                if probe(ctx.runtime.as_ref(), &id, ip, check).await == ProbeResult::Success {
                    break;
                }
                if tokio::time::Instant::now() >= until {
                    tracing::info!(instance = %alloc.record.instance,
                        "startup check still failing after the start-up tolerance");
                    break;
                }
                tokio::time::sleep(interval(check)).await;
            }
        }
        let mut ready = readiness.is_none();
        if ready {
            ctx.status
                .report(report(&alloc, InstanceStatus::Ready, None));
        }
        let (mut ready_failures, mut live_failures) = (0u32, 0u32);
        // Every pod of the app failed liveness together: out of traffic, left running.
        let mut held = false;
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
                            if !ready && !held {
                                ready = true;
                                ctx.status
                                    .report(report(&alloc, InstanceStatus::Ready, None));
                            }
                        }
                        ProbeResult::Failure => {
                            ready_failures += 1;
                            // Out of traffic, or never in: the reason goes on the pod once.
                            if (ready || !said_unready)
                                && !held
                                && ready_failures >= r.retries.max(1)
                            {
                                ready = false;
                                said_unready = true;
                                ctx.status.report(report(
                                    &alloc,
                                    InstanceStatus::Starting,
                                    Some("readiness check failing".into()),
                                ));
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
                            if held {
                                held = false;
                                if readiness.is_none() {
                                    ready = true;
                                    ctx.status
                                        .report(report(&alloc, InstanceStatus::Ready, None));
                                }
                            }
                        }
                        ProbeResult::Failure => live_failures += 1,
                    }
                    if live_failures >= l.retries.max(1) && !held {
                        // DECISIONS 11: one pod (or one of several while another serves)
                        // is restarted; when every pod fails together they are pulled
                        // from traffic and left running.
                        if pod.replicas <= 1 || others_serving(&ctx, &alloc) {
                            break true;
                        }
                        held = true;
                        ready = false;
                        ctx.status.report(report(
                            &alloc,
                            InstanceStatus::Starting,
                            Some(
                                "liveness check failing on every pod of the app: pulled from \
                                 traffic, left running"
                                    .into(),
                            ),
                        ));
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
                Some("liveness check failed: restarting".into()),
            ));
            restart_detached(&ctx, &restarts, &alloc, &id).await;
        }
    }
}

/// Supervises one watcher per running container of a listed active allocation. Watchers are
/// keyed by the allocation (instance, generation, `allocated_at`, A16) and the container, so
/// two generations of one instance on this machine are probed independently.
pub async fn run(ctx: super::MachineContext, mut shutdown: tokio::sync::watch::Receiver<bool>) {
    use super::reconciler::AllocKey;
    let mut watchers: HashMap<(AllocKey, ContainerId), tokio::task::JoinHandle<()>> =
        HashMap::new();
    let restarts: Restarts = Arc::default();
    let tick = ctx
        .cfg
        .machine_reconcile_interval
        .min(Duration::from_secs(1));
    loop {
        if *shutdown.borrow() || *ctx.gone.borrow() {
            break;
        }
        if let (Some(view), Ok(observed)) = (ctx.view.current(), ctx.runtime.list().await) {
            let mut wanted = HashMap::new();
            for c in observed
                .iter()
                .filter(|c| c.state == ContainerState::Running)
            {
                let Some(k) = AllocKey::of_container(c) else {
                    continue;
                };
                if let Some(a) = super::reconciler::row(&view, &k)
                    .filter(|a| a.record.state == AllocationState::Active && a.job.is_none())
                {
                    wanted.insert((k, c.id.clone()), a.clone());
                }
            }
            watchers.retain(|k, h| {
                let keep = wanted.contains_key(k) && !h.is_finished();
                if !keep {
                    h.abort();
                }
                keep
            });
            for (k, a) in wanted {
                if !watchers.contains_key(&k) {
                    let h = tokio::spawn(watch(ctx.clone(), restarts.clone(), a, k.1.clone()));
                    watchers.insert(k, h);
                }
            }
        }
        tokio::select! {
            _ = tokio::time::sleep(tick) => {}
            _ = shutdown.changed() => {}
        }
    }
    for (_, h) in watchers {
        h.abort();
    }
}
