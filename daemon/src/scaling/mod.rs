//! Owner: C. Plan: Scope (should-ship: pod autoscaling, machine autoscaling requests),
//! SDK reference (scaling), Tests T5 (square-wave autoscaler).
//!
//! I/O-free: the pod autoscaler (inside `min_replicas..max_replicas`, at most one change
//! per cooldown) and the capacity pass (`capacity.requested` / `available` / `failed`
//! events for `MachineAutoscaling`). Usage arrives with status reports and custom metrics
//! with `pod.metrics_push`; both are held in memory on every voter in [`Metrics`].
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
//! Machine autoscaling requests: [`capacity`] (rule "Capacity requests", spec
//! `archive/design-review-2026-12-07:specs/capacity`).

pub mod capacity;
pub use capacity::{CapacityTask, capacity_pass};

use crate::leader::{LeaderContext, LeaderTask};
use crate::state::ClusterSnapshot;
use crate::types::*;
use crate::{Error, Result};
use async_trait::async_trait;
use std::collections::{BTreeMap, BTreeSet};
use std::time::Duration;
use tokio::sync::watch;

/// A usage sample or custom value older than this is not used.
pub const STALE_MS: Millis = 5 * 60 * 1000;
/// Ratios within this band of 1 change nothing (no flapping around the target).
const TOLERANCE: f64 = 0.1;

/// Recent usage per instance and custom metric values per pod.
#[derive(Debug, Default)]
pub struct Metrics {
    pub usage: BTreeMap<InstanceId, Usage>,
    /// Origin of the corresponding usage sample, where the producer supplied one.
    pub usage_machines: BTreeMap<InstanceId, MachineId>,
    /// (app, pod, metric) -> (value, at).
    pub custom: BTreeMap<(String, String, String), (f64, Millis)>,
    usage_wave: UsageWave,
}

/// One custom metric push, as the voter that received it stamped it; it is handed to every
/// other voter (`POST /peer/v1/metric`) so each voter's map holds it.
#[derive(Clone, Debug, serde::Serialize, serde::Deserialize)]
pub struct CustomMetric {
    pub app: String,
    pub pod: String,
    pub name: String,
    pub value: f64,
    pub at: Millis,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
struct UsageOwner {
    machine: MachineId,
    allocated_at: LogIndex,
}

/// Missing telemetry leaves the ordinary evaluation timer in charge.
#[derive(Debug)]
struct UsageWave {
    changes: watch::Sender<()>,
    cohort: BTreeMap<InstanceId, UsageOwner>,
    after: BTreeMap<InstanceId, Millis>,
    waiting: BTreeSet<InstanceId>,
}

impl Default for UsageWave {
    fn default() -> Self {
        Self {
            changes: watch::channel(()).0,
            cohort: BTreeMap::new(),
            after: BTreeMap::new(),
            waiting: BTreeSet::new(),
        }
    }
}

impl Metrics {
    fn track_usage_wave(&mut self, cohort: BTreeMap<InstanceId, UsageOwner>) {
        self.usage_wave.after = cohort
            .keys()
            .filter_map(|id| self.usage.get(id).map(|usage| (id.clone(), usage.at)))
            .collect();
        self.usage_wave.waiting = cohort.keys().cloned().collect();
        self.usage_wave.cohort = cohort;
    }

    fn from_current_wave(&self, id: &InstanceId, at: Millis, machine: Option<MachineId>) -> bool {
        self.usage_wave
            .cohort
            .get(id)
            .is_some_and(|owner| Some(owner.machine) == machine)
            && self
                .usage_wave
                .after
                .get(id)
                .is_none_or(|&after| at > after)
    }

    fn complete_wave(&self, cohort: &BTreeMap<InstanceId, UsageOwner>, now: Millis) -> bool {
        !cohort.is_empty()
            && self.usage_wave.waiting.is_empty()
            && self.usage_wave.cohort == *cohort
            && cohort.keys().all(|id| {
                self.usage.get(id).is_some_and(|sample| {
                    now.saturating_sub(sample.at) <= STALE_MS
                        && self.from_current_wave(
                            id,
                            sample.at,
                            self.usage_machines.get(id).copied(),
                        )
                })
            })
    }

    /// Records a pushed custom metric unless this map already holds a later push of it, so a
    /// push that reaches this voter twice, or after a newer one, changes nothing (COR-127).
    pub(crate) fn record_custom(&mut self, m: CustomMetric) {
        let key = (m.app, m.pod, m.name);
        if self.custom.get(&key).is_none_or(|(_, at)| *at <= m.at) {
            self.custom.insert(key, (m.value, m.at));
        }
    }

    pub(crate) fn record_usage(
        &mut self,
        instance: InstanceId,
        usage: Usage,
        machine: Option<MachineId>,
    ) {
        // A report delayed in transit cannot replace a newer sample from the same
        // machine. A different machine has its own clock and may now own the instance.
        if self.usage_machines.get(&instance).copied() == machine
            && self
                .usage
                .get(&instance)
                .is_some_and(|old| old.at > usage.at)
        {
            return;
        }
        let reported = self.from_current_wave(&instance, usage.at, machine);
        self.usage.insert(instance.clone(), usage);
        if let Some(machine) = machine {
            self.usage_machines.insert(instance.clone(), machine);
        } else {
            self.usage_machines.remove(&instance);
        }
        if reported
            && self.usage_wave.waiting.remove(&instance)
            && self.usage_wave.waiting.is_empty()
        {
            self.usage_wave.changes.send_replace(());
        }
    }
}

fn usage_cohort(snap: &ClusterSnapshot) -> BTreeMap<InstanceId, UsageOwner> {
    let stopped_apps: BTreeSet<_> = snap
        .apps
        .iter()
        .filter(|app| app.stopped)
        .map(|app| app.name.as_str())
        .collect();
    let pods: BTreeSet<_> = snap
        .pods
        .iter()
        .filter(|(app, pod, _)| {
            !pod.stopped
                && !stopped_apps.contains(app.as_str())
                && pod.autoscaling.as_ref().is_some_and(|policy| {
                    !policy.paused
                        && policy.metrics.iter().any(|metric| {
                            matches!(metric, Metric::Cpu { .. } | Metric::Memory { .. })
                        })
                })
        })
        .map(|(app, pod, _)| (app.as_str(), pod.name.as_str()))
        .collect();
    let mut cohort = BTreeMap::new();
    if pods.is_empty() {
        return cohort;
    }
    for allocation in &snap.allocations {
        let subject = (
            allocation.instance.app.as_str(),
            allocation.instance.pod.as_str(),
        );
        if allocation.state == AllocationState::Active && pods.contains(&subject) {
            let owner = UsageOwner {
                machine: allocation.machine,
                allocated_at: allocation.allocated_at,
            };
            if cohort.insert(allocation.instance.clone(), owner).is_some() {
                // During a surge an instance can have multiple active generations. The
                // telemetry keys cannot distinguish them, so use the ordinary timer.
                return BTreeMap::new();
            }
        }
    }
    cohort
}

/// Autoscaler memory: last change per pod.
#[derive(Debug, Default)]
pub struct AutoscaleMemory {
    pub last_change: BTreeMap<(String, String), Millis>,
}

impl AutoscaleMemory {
    pub fn observe_committed(&mut self, times: Vec<(String, String, Millis)>) {
        for (app, pod, at) in times {
            self.last_change
                .entry((app, pod))
                .and_modify(|previous| *previous = (*previous).max(at))
                .or_insert(at);
        }
    }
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
    evaluate_pods(snap, metrics, memory, now, None)
}

fn evaluate_pods(
    snap: &ClusterSnapshot,
    metrics: &Metrics,
    memory: &mut AutoscaleMemory,
    now: Millis,
    sampled_pods: Option<&BTreeSet<(&str, &str)>>,
) -> Vec<Command> {
    let mut out = Vec::new();
    for (app, pod, _generation) in &snap.pods {
        if sampled_pods.is_some_and(|sampled| !sampled.contains(&(app.as_str(), pod.name.as_str())))
        {
            continue;
        }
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
        let desired = policy.clamp_replicas(wanted);
        if desired != current {
            tracing::info!(app = %app, pod = %pod.name, from = current, to = desired, "autoscale");
            out.push(Command::ScalePod {
                app: app.clone(),
                pod: pod.name.clone(),
                replicas: desired,
                observed_at: Some(snap.applied),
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

/// Leader task running [`autoscale`] periodically and when a complete sample wave arrives.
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
    fn wake_updates(&self, ctx: &LeaderContext) -> Option<watch::Receiver<()>> {
        Some(ctx.metrics.lock().ok()?.usage_wave.changes.subscribe())
    }
    fn wake_spacing(&self) -> Duration {
        Duration::from_secs(1)
    }
    async fn start_term(&mut self, ctx: &LeaderContext) -> Result<()> {
        ctx.metrics
            .lock()
            .map_err(|_| Error::internal("autoscaler metrics lock poisoned"))?
            .track_usage_wave(BTreeMap::new());
        self.memory.last_change.clear();
        self.term_start = now_ms();
        Ok(())
    }
    async fn tick(&mut self, ctx: &LeaderContext) -> Result<()> {
        self.evaluate(ctx, false).await
    }
    async fn tick_on_wake(&mut self, ctx: &LeaderContext) -> Result<()> {
        self.evaluate(ctx, true).await
    }
}

impl AutoscaleTask {
    async fn evaluate(&mut self, ctx: &LeaderContext, need_complete_wave: bool) -> Result<()> {
        let reader = ctx.state.clone();
        let (snap, times) = tokio::task::spawn_blocking(move || reader.autoscaling_inputs())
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
        self.memory.observe_committed(times);
        let cohort = usage_cohort(&snap);
        let commands = {
            let mut metrics = ctx
                .metrics
                .lock()
                .map_err(|_| Error::internal("autoscaler metrics lock poisoned"))?;
            let now = now_ms();
            let commands = if need_complete_wave {
                if !metrics.complete_wave(&cohort, now) {
                    return Ok(());
                }
                let sampled_pods = cohort
                    .keys()
                    .map(|id| (id.app.as_str(), id.pod.as_str()))
                    .collect();
                evaluate_pods(&snap, &metrics, &mut self.memory, now, Some(&sampled_pods))
            } else {
                autoscale(&snap, &metrics, &mut self.memory, now)
            };
            metrics.track_usage_wave(cohort);
            commands
        };
        for cmd in commands {
            if let Err(e) = ctx.propose(cmd).await? {
                tracing::debug!(error = %e, "autoscale proposal rejected by apply");
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn complete_wave_demands_current_owners_new_samples_and_the_same_allocations() {
        let a = InstanceId::new("web", "backend", 0);
        let b = InstanceId::new("web", "backend", 1);
        let ma = MachineId(1);
        let mb = MachineId(2);
        let owner = |machine| UsageOwner {
            machine,
            allocated_at: 4,
        };
        let cohort = BTreeMap::from([(a.clone(), owner(ma)), (b.clone(), owner(mb))]);
        let sample = |at| Usage {
            at,
            cpu_milli: 200,
            ..Default::default()
        };
        let mut m = Metrics::default();
        let mut changes = m.usage_wave.changes.subscribe();
        m.record_usage(a.clone(), sample(10), Some(ma));
        m.record_usage(b.clone(), sample(10), Some(mb));
        m.track_usage_wave(cohort.clone());
        m.record_usage(a.clone(), sample(11), Some(ma));
        m.record_usage(b.clone(), sample(11), Some(ma));
        m.record_usage(b.clone(), sample(10), Some(mb));
        assert!(!changes.has_changed().unwrap());
        assert!(!m.complete_wave(&cohort, 11));

        m.record_usage(b.clone(), sample(12), Some(mb));
        assert!(changes.has_changed().unwrap());
        changes.borrow_and_update();
        assert!(m.complete_wave(&cohort, 12));
        let mut replacement = cohort.clone();
        replacement.get_mut(&b).unwrap().allocated_at += 1;
        assert!(!m.complete_wave(&replacement, 12));
        assert!(!m.complete_wave(&cohort, 12 + STALE_MS + 1));

        m.record_usage(b.clone(), sample(9), Some(ma));
        assert!(!m.complete_wave(&cohort, 12));
        assert!(!changes.has_changed().unwrap());
        m.track_usage_wave(cohort.clone());
        m.record_usage(b, sample(13), Some(mb));
        assert!(!m.complete_wave(&cohort, 13));
    }
}
