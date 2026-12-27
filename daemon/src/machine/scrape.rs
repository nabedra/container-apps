//! Owner: P9 (autoscaling and metrics). `/metrics` scraping of app pods (plan `pod_spec.md`
//! `metrics_port`: "scraped every 15 s for `Metric.custom(source="app")` rules").
//!
//! Every `autoscale_interval` (15 s by default) the machine reads
//! `http://<pod-ip>:<metrics_port>/metrics` of each of its active pods whose autoscaling policy
//! has a custom rule with `source: "app"`, keeps only the metric names those rules name (the
//! Prometheus text format; all series of one name are summed into one value per pod), and
//! sends the samples to every voter in a status report (`StatusReport.scraped`), so whichever
//! voter leads, and every voter that answers `apps.metrics`, holds them. Nothing is proposed.
//! The port is the pod's `METRICS_PORT` (the deploy core injects it); it is reached from the
//! host like the health probes and is never exposed through routes or connections. The
//! request goes through `ContainerRuntime::scrape_metrics` (default: [`fetch`]), so a test
//! runtime can serve a pod's metrics text without a reachable pod address.

use crate::types::*;
use futures_util::StreamExt;
use http_body_util::{BodyExt, Empty};
use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::net::{Ipv4Addr, SocketAddr};
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, Instant};

/// One scrape (connect, request and body) gives up after this.
const SCRAPE_TIMEOUT: Duration = Duration::from_secs(5);
/// A `/metrics` body larger than this is not read.
const MAX_BODY: usize = 4 << 20;
/// Scrapes in flight at once on one machine.
const CONCURRENCY: usize = 16;
/// Samples per report.
const PER_REPORT: usize = 1000;

/// When each machine of this process last scraped (in-process clusters run several).
fn last_scrape() -> &'static Mutex<HashMap<MachineId, Instant>> {
    static LAST: OnceLock<Mutex<HashMap<MachineId, Instant>>> = OnceLock::new();
    LAST.get_or_init(Default::default)
}

/// Whether a scrape is due on this machine (at most one per `autoscale_interval`).
fn due(ctx: &super::MachineContext) -> bool {
    let Ok(mut last) = last_scrape().lock() else {
        return false;
    };
    let now = Instant::now();
    match last.get(&ctx.me) {
        Some(at) if now.saturating_duration_since(*at) < ctx.cfg.autoscale_interval => false,
        _ => {
            last.insert(ctx.me, now);
            true
        }
    }
}

/// The metric names the policy scrapes (`Metric.custom(source="app")`).
fn scraped_names(policy: &Autoscaling) -> BTreeSet<String> {
    policy
        .metrics
        .iter()
        .filter_map(|m| match m {
            Metric::Custom {
                name,
                source: ScaleSource::App,
                ..
            } => Some(name.clone()),
            _ => None,
        })
        .collect()
}

struct Target {
    instance: InstanceId,
    allocated_at: LogIndex,
    ip: Ipv4Addr,
    port: u16,
    names: BTreeSet<String>,
}

fn targets(view: &View) -> Vec<Target> {
    let mut out = Vec::new();
    for a in &view.allocations {
        if a.job.is_some() || a.record.state != AllocationState::Active {
            continue;
        }
        let Some(policy) = a.pod.autoscaling.as_ref().filter(|p| !p.paused) else {
            continue;
        };
        let names = scraped_names(policy);
        if names.is_empty() {
            continue;
        }
        let Some(port) = a
            .pod
            .env
            .get("METRICS_PORT")
            .and_then(|p| p.parse::<u16>().ok())
        else {
            continue;
        };
        out.push(Target {
            instance: a.record.instance.clone(),
            allocated_at: a.record.allocated_at,
            ip: a.record.ip,
            port,
            names,
        });
    }
    out
}

/// The running container of each allocation on this machine, by its `nca.alloc` and
/// `nca.allocated_at` labels.
async fn running_containers(
    ctx: &super::MachineContext,
) -> HashMap<(String, LogIndex), ContainerId> {
    let Ok(listed) = ctx.runtime.list().await else {
        return HashMap::new();
    };
    listed
        .into_iter()
        .filter(|c| c.state == ContainerState::Running)
        .filter_map(|c| {
            let alloc = c.labels.get(labels::ALLOC)?.clone();
            let at = c.labels.get(labels::ALLOCATED_AT)?.parse().ok()?;
            Some(((alloc, at), c.id))
        })
        .collect()
}

/// Scrapes the due pods and sends the samples to every voter. Best effort: a pod that does
/// not answer gives no sample, so its rule sees missing data (which never scales down).
pub(crate) async fn send(ctx: &super::MachineContext, voters: &[SocketAddr]) {
    if voters.is_empty() || !due(ctx) {
        return;
    }
    let Some(view) = ctx.view.current() else {
        return;
    };
    let targets = targets(&view);
    if targets.is_empty() {
        return;
    }
    let containers = running_containers(ctx).await;
    let targets: Vec<(Target, ContainerId)> = targets
        .into_iter()
        .filter_map(|t| {
            let id = containers.get(&(t.instance.to_string(), t.allocated_at))?;
            Some((t, id.clone()))
        })
        .collect();
    let runtime = &ctx.runtime;
    let samples: Vec<ScrapedSample> = futures_util::stream::iter(targets)
        .map(|(t, id)| async move {
            let body =
                tokio::time::timeout(SCRAPE_TIMEOUT, runtime.scrape_metrics(&id, t.ip, t.port))
                    .await
                    .ok()
                    .flatten();
            let at = now_ms();
            body.map(|text| {
                parse(&text, &t.names)
                    .into_iter()
                    .map(|(name, value)| ScrapedSample {
                        instance: t.instance.clone(),
                        allocated_at: t.allocated_at,
                        name,
                        value,
                        at,
                    })
                    .collect::<Vec<_>>()
            })
            .unwrap_or_default()
        })
        .buffer_unordered(CONCURRENCY)
        .flat_map(futures_util::stream::iter)
        .collect()
        .await;
    if samples.is_empty() {
        return;
    }
    let calls = voters.iter().map(|addr| {
        let client = super::peer_client(ctx, *addr);
        let samples = &samples;
        async move {
            for chunk in samples.chunks(PER_REPORT) {
                let report = StatusReport {
                    machine: ctx.me,
                    resync: false,
                    instances: Vec::new(),
                    machine_usage: None,
                    usage: Vec::new(),
                    facts: None,
                    scraped: chunk.to_vec(),
                    route_activity: Vec::new(),
                    requests: None,
                    private_activity: Vec::new(),
                    private_open: Vec::new(),
                    trials: Vec::new(),
                };
                let Ok(body) = serde_json::to_value(&report) else {
                    return;
                };
                let call = client.request::<StatusAck>("POST", "/peer/v1/status", Some(&body), &[]);
                match tokio::time::timeout(ctx.cfg.propose_timeout, call).await {
                    Ok(Ok(_)) => {}
                    Ok(Err(e)) => {
                        tracing::debug!(voter = %addr, "scraped metrics not delivered: {e}");
                        return;
                    }
                    Err(_) => return,
                }
            }
        }
    });
    futures_util::future::join_all(calls).await;
}

/// `GET /metrics` on the pod; the body as text, or `None` on any failure or non-2xx answer.
/// The default of `ContainerRuntime::scrape_metrics`.
pub async fn fetch(addr: SocketAddr) -> Option<String> {
    let stream = tokio::net::TcpStream::connect(addr).await.ok()?;
    let (mut sender, conn) =
        hyper::client::conn::http1::handshake(hyper_util::rt::TokioIo::new(stream))
            .await
            .ok()?;
    tokio::spawn(async move {
        let _ = conn.await;
    });
    let req = hyper::Request::builder()
        .method("GET")
        .uri("/metrics")
        .header(hyper::header::HOST, addr.to_string())
        .header(hyper::header::USER_AGENT, "nca-metrics")
        .header(hyper::header::ACCEPT, "text/plain")
        .body(Empty::<bytes::Bytes>::new())
        .ok()?;
    let resp = sender.send_request(req).await.ok()?;
    if !resp.status().is_success() {
        return None;
    }
    let body = http_body_util::Limited::new(resp.into_body(), MAX_BODY)
        .collect()
        .await
        .ok()?
        .to_bytes();
    String::from_utf8(body.to_vec()).ok()
}

/// The Prometheus text exposition format, reduced to what a rule needs: for each wanted
/// name, the sum of the values of all its series (`name{labels} value [timestamp]`). Comment
/// lines, other names and non-finite values are skipped; a name with no finite value is absent.
pub(crate) fn parse(text: &str, wanted: &BTreeSet<String>) -> BTreeMap<String, f64> {
    let mut out: BTreeMap<String, f64> = BTreeMap::new();
    for line in text.lines() {
        let line = line.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        let end = line
            .find(|c: char| c == '{' || c.is_whitespace())
            .unwrap_or(line.len());
        let name = &line[..end];
        if !wanted.contains(name) {
            continue;
        }
        let mut rest = &line[end..];
        if rest.starts_with('{') {
            let Some(close) = labels_end(rest) else {
                continue;
            };
            rest = &rest[close + 1..];
        }
        let Some(value) = rest
            .split_whitespace()
            .next()
            .and_then(|v| v.parse::<f64>().ok())
            .filter(|v| v.is_finite())
        else {
            continue;
        };
        *out.entry(name.to_string()).or_insert(0.0) += value;
    }
    out.retain(|_, v| v.is_finite());
    out
}

/// Index of the `}` that closes a label set starting at index 0 (quoted values may hold `}`).
fn labels_end(s: &str) -> Option<usize> {
    let (mut quoted, mut escaped) = (false, false);
    for (i, c) in s.char_indices().skip(1) {
        match c {
            _ if escaped => escaped = false,
            '\\' if quoted => escaped = true,
            '"' => quoted = !quoted,
            '}' if !quoted => return Some(i),
            _ => {}
        }
    }
    None
}
