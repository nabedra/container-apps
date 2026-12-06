//! Owner: C. Plan: Scope (should-ship: pod autoscaling, machine autoscaling requests),
//! SDK reference (scaling), Tests T5 (square-wave autoscaler).
//!
//! I/O-free: the pod autoscaler (inside `min_replicas..max_replicas`, at most one change
//! per cooldown) and the capacity pass (`capacity.requested` / `available` / `failed`
//! events for `MachineAutoscaling`). Usage arrives with status reports and custom metrics
//! with `pod.metrics_push`; both are leader memory in [`Metrics`].
//!
//! Pod autoscaling (shipped). Each metric gives a ratio of observed to target:
//! - `Metric.cpu(target)` / `Metric.memory(target)`: utilisation of the pod's active
//!   instances, summed usage over summed requests (the allocation's `cpu_milli` /
//!   `memory_bytes`). `target` is a fraction (`0.7`); a value above 1 is read as a percent
//!   (`70`).
//! - `Metric.custom(name, target)`: the last value pushed for the pod, read as a
//!   per-replica average, over `target`.
//!
//! Desired replicas are `ceil(current * ratio)` for the largest ratio (ratios within 10 % of
//! 1 change nothing), clamped to `min_replicas..max_replicas`, proposed as `ScalePod`.
//! Samples older than [`STALE_MS`] are ignored; with no fresh sample the count is only
//! clamped. A pod changes at most once per `cooldown`, and a new leader waits one cooldown
//! from the start of its term before its first change, so a leader change never shortens it.
//! `idle_timeout` is not acted on (wake from zero is deferred past 1.0.0).
//!
//! Machine autoscaling requests (NOT SHIPPED in this module): [`capacity_pass`] proposes
//! nothing. The plan's rule "Capacity requests" needs committed request records (state,
//! deadline, the shortage each names, a single-use join token) and their checks in `apply`,
//! which no `Command` or table carries yet. It is first in the cut order.

use crate::leader::{LeaderContext, LeaderTask};
use crate::state::ClusterSnapshot;
use crate::types::*;
use crate::{Error, Result};
use async_trait::async_trait;
use std::collections::BTreeMap;
use std::time::Duration;

/// A usage sample or custom value older than this is not used.
pub const STALE_MS: Millis = 5 * 60 * 1000;
/// Ratios within this band of 1 change nothing (no flapping around the target).
const TOLERANCE: f64 = 0.1;

/// Recent usage per instance and custom metric values per pod (leader memory).
#[derive(Debug, Default)]
pub struct Metrics {
    pub usage: BTreeMap<InstanceId, Usage>,
    /// (app, pod, metric) -> (value, at).
    pub custom: BTreeMap<(String, String, String), (f64, Millis)>,
}

/// Autoscaler memory: last change per pod.
#[derive(Debug, Default)]
pub struct AutoscaleMemory {
    pub last_change: BTreeMap<(String, String), Millis>,
}

fn fraction(target: f64) -> f64 {
    if target > 1.0 { target / 100.0 } else { target }
}

/// Observed over target for one metric of one pod; `None` without fresh data.
fn ratio(
    snap: &ClusterSnapshot,
    metrics: &Metrics,
    app: &str,
    pod: &str,
    metric: &Metric,
    now: Millis,
) -> Option<f64> {
    let fresh = |at: Millis| now.saturating_sub(at) <= STALE_MS;
    match metric {
        Metric::Custom { name, target } => {
            let (value, at) =
                metrics
                    .custom
                    .get(&(app.to_string(), pod.to_string(), name.clone()))?;
            (fresh(*at) && *target > 0.0 && value.is_finite()).then(|| value / target)
        }
        Metric::Cpu { target } | Metric::Memory { target } => {
            let cpu = matches!(metric, Metric::Cpu { .. });
            let t = fraction(*target);
            if !(t > 0.0) {
                return None;
            }
            let (mut used, mut requested) = (0u64, 0u64);
            for a in snap.allocations.iter().filter(|a| {
                a.instance.app == app && a.instance.pod == pod && a.state == AllocationState::Active
            }) {
                let Some(u) = metrics.usage.get(&a.instance).filter(|u| fresh(u.at)) else {
                    continue;
                };
                if cpu {
                    used = used.saturating_add(u.cpu_milli);
                    requested = requested.saturating_add(a.cpu_milli);
                } else {
                    used = used.saturating_add(u.memory_bytes);
                    requested = requested.saturating_add(a.memory_bytes);
                }
            }
            (requested > 0).then(|| (used as f64 / requested as f64) / t)
        }
    }
}

/// `ScalePod` commands that change `replicas` (merged into the committed spec by `apply`).
pub fn autoscale(
    snap: &ClusterSnapshot,
    metrics: &Metrics,
    memory: &mut AutoscaleMemory,
    now: Millis,
) -> Vec<Command> {
    let mut out = Vec::new();
    for (app, pod, _generation) in &snap.pods {
        let Some(policy) = &pod.autoscaling else {
            continue;
        };
        if policy.paused || pod.stopped || snap.apps.iter().any(|a| &a.name == app && a.stopped) {
            continue;
        }
        let key = (app.clone(), pod.name.clone());
        let cooldown = parse_duration(&policy.cooldown)
            .map(|d| i64::try_from(d.as_millis()).unwrap_or(i64::MAX))
            .unwrap_or(60_000);
        if memory
            .last_change
            .get(&key)
            .is_some_and(|&last| now.saturating_sub(last) < cooldown)
        {
            continue;
        }
        let lo = policy.min_replicas;
        let hi = policy.max_replicas.max(lo);
        let current = pod.replicas;
        let base = f64::from(current.max(1));
        let wanted = policy
            .metrics
            .iter()
            .filter_map(|m| ratio(snap, metrics, app, &pod.name, m, now))
            .map(|r| {
                if (r - 1.0).abs() <= TOLERANCE {
                    current
                } else {
                    let d = (base * r).ceil();
                    if d >= f64::from(u32::MAX) {
                        u32::MAX
                    } else {
                        d.max(0.0) as u32
                    }
                }
            })
            .max()
            .unwrap_or(current);
        let desired = wanted.clamp(lo, hi);
        if desired != current {
            tracing::info!(app = %app, pod = %pod.name, from = current, to = desired, "autoscale");
            out.push(Command::ScalePod {
                app: app.clone(),
                pod: pod.name.clone(),
                replicas: desired,
            });
            memory.last_change.insert(key, now);
        }
    }
    // Forget pods that no longer exist.
    memory
        .last_change
        .retain(|(app, pod), _| snap.pods.iter().any(|(a, p, _)| a == app && &p.name == pod));
    out
}

/// Capacity events for machine autoscaling groups. NOT SHIPPED: proposes nothing (see the
/// module header); `capacity.required` is still emitted by the scheduler.
pub fn capacity_pass(snap: &ClusterSnapshot, now: Millis) -> Vec<Command> {
    let _ = (snap, now);
    Vec::new()
}

/// The error the API returns for machine autoscaling requests while they are not shipped
/// (`cluster.autoscaling.requests.*`).
pub fn capacity_unavailable() -> Error {
    Error::unavailable("machine autoscaling requests are not shipped in this release")
}

/// Leader task running [`autoscale`] every `autoscale_interval`.
#[derive(Default)]
pub struct AutoscaleTask {
    memory: AutoscaleMemory,
    term_start: Millis,
}

#[async_trait]
impl LeaderTask for AutoscaleTask {
    fn name(&self) -> &'static str {
        "autoscale"
    }
    fn interval(&self, cfg: &crate::NodeConfig) -> Duration {
        cfg.autoscale_interval
    }
    async fn start_term(&mut self, _ctx: &LeaderContext) -> Result<()> {
        self.memory.last_change.clear();
        self.term_start = now_ms();
        Ok(())
    }
    async fn tick(&mut self, ctx: &LeaderContext) -> Result<()> {
        let reader = ctx.state.clone();
        let snap = tokio::task::spawn_blocking(move || reader.snapshot())
            .await
            .map_err(Error::internal)??;
        // A new leader counts its term start as the last change of every pod it has not
        // changed yet, so a leader change never shortens a cooldown.
        for (app, pod, _) in &snap.pods {
            if pod.autoscaling.is_some() {
                self.memory
                    .last_change
                    .entry((app.clone(), pod.name.clone()))
                    .or_insert(self.term_start);
            }
        }
        let commands = {
            let metrics = ctx
                .metrics
                .lock()
                .map_err(|_| Error::internal("autoscaler metrics lock poisoned"))?;
            autoscale(&snap, &metrics, &mut self.memory, now_ms())
        };
        for cmd in commands {
            if let Err(e) = ctx.propose(cmd).await? {
                tracing::debug!(error = %e, "autoscale proposal rejected by apply");
            }
        }
        Ok(())
    }
}

/// Leader task for machine autoscaling. NOT SHIPPED: ticks [`capacity_pass`], which
/// proposes nothing.
pub struct CapacityTask;

#[async_trait]
impl LeaderTask for CapacityTask {
    fn name(&self) -> &'static str {
        "capacity"
    }
    fn interval(&self, cfg: &crate::NodeConfig) -> Duration {
        cfg.capacity_interval
    }
    async fn tick(&mut self, _ctx: &LeaderContext) -> Result<()> {
        Ok(())
    }
}
