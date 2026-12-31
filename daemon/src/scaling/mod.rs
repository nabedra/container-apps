//! Owner: P9 (app autoscaling and metrics). Plan: `plans/1.1.0/cluster/app/scaling.md`,
//! `app.md` (metrics), `pod_spec.md` (`metrics_port`); wire: `docs/api/v3.md`.
//!
//! I/O-free core of the app autoscaler, the in-memory metrics store every voter keeps, and the
//! leader task that runs the autoscaler ([`AutoscaleTask`]). The read and push routes are in
//! [`api`]; `/metrics` scraping is `machine::scrape`.
//!
//! **Metrics store** ([`Metrics`], memory only, on every voter). CPU and memory usage per
//! instance arrive with machine status reports (and are shared between voters); custom
//! samples pushed through `POST /v3/apps/{id}/metrics` are kept by the receiving voter and
//! handed to every other voter (`/peer/v1/metric`); samples scraped from `metrics_port` are
//! sent by the machine to every voter. A pushed sample without `pod_id` is the app-wide value
//! (stored under the internal pod name, `main`); a sample with one belongs to that pod.
//!
//! **Autoscaler** (the leader, every `autoscale_interval` and when a full wave of usage
//! samples arrived). For each autoscaled pod set of a running app, each rule recommends a
//! count (plan `scaling.md`):
//! - CPU and memory: sum fresh usage (60 s) and divide by the target fraction of one pod's
//!   maximum. Positive usage at an exact multiple asks for the next pod. A missing sample
//!   adds no demand and prevents ordinary scale-down.
//! - Requests: divide concurrent public HTTP requests across ingress machines by the
//!   per-pod target, rounding up. At zero pods, WakeApp performs the quota-checked start.
//! - Custom rules: the ceiling of the total (or the mean times the current count) divided by
//!   the target, retaining the 1e-9 rounding tolerance. An app-wide sample takes precedence
//!   over per-pod samples.
//! - The maximum recommendation of the valid rules wins, clamped to `[min, max]`. A rule with
//!   missing or stale data (older than its `max_age`; 60 s for usage), or with data for only
//!   some of the pods, is not valid for a scale-down: the count may then rise on the other
//!   rules but never fall. A rollout in progress (pods of an older generation still active)
//!   also holds scale-downs. With no valid rule the count is only clamped.
//! - With `min == 0` only external `total` rules and request activity decide whether the app
//!   runs at all ([`sleep`]): the other rules, valid or not, scale it between one and `max`.
//!   Only `total` rules work at zero pods. Both public and private requests use `WakeApp`.
//! - Cooldowns: a scale-up waits until `scale_up_cooldown` has passed since the last change
//!   of the count (either direction), a scale-down until `scale_down_cooldown` has. The time
//!   of every committed change is persisted (`pod_scale_clock`, written by the apply of
//!   `ScalePod`), so a leader change never shortens a cooldown.
//! - Stopped apps are not scaled. The count is runtime state: `ScalePod` never bumps the
//!   cluster revision, and the deploy core keeps it across deploys (`state::deploy`).
//! - Scale-down removes the highest ordinals (the apply of the scale gives their pods their
//!   stop intent); added pods that fit nowhere stay pending (the capacity package reports
//!   them as `capacity.needed`).

pub mod api;
pub(crate) mod asked; // 1.2.12 the requests of a rollout with steps
pub mod requests;
pub mod sleep; // 1.2.2 sleep and wake

use crate::leader::{LeaderContext, LeaderTask};
use crate::state::ClusterSnapshot;
use crate::state::steps::Template;
use crate::types::*;
use crate::{Error, Result};
use async_trait::async_trait;
use std::collections::{BTreeMap, BTreeSet};
use std::time::Duration;
use tokio::sync::watch;

/// A custom sample older than this is stale for a rule that names no `max_age`.
pub const STALE_MS: Millis = 5 * 60 * 1000;
/// A CPU or memory usage sample older than this is not used (machines report every 30 s at
/// most, autoscaled pods every `autoscale_interval`).
pub const USAGE_MAX_AGE_MS: Millis = 60_000;
/// Samples are dropped from memory this long after they were taken.
const RETAIN_MS: Millis = 24 * 60 * 60 * 1000;
/// How often the store looks for samples to drop.
const PRUNE_EVERY_MS: Millis = 60_000;

/// The internal pod set every app materializes to (the deploy core's `MAIN_POD`); also the
/// store key of an app-wide pushed sample.
pub const MAIN_POD: &str = "main";

/// Use the same ID for metrics and deployment status.
pub use crate::state::rollout::pod_id as pod_id_of;

/// [`pod_id_of`] for an allocation.
pub fn pod_id(a: &AllocationRecord) -> String {
    pod_id_of(&a.instance, a.allocated_at)
}

/// Recent usage per instance and custom metric values.
#[derive(Debug, Default)]
pub struct Metrics {
    pub usage: BTreeMap<InstanceId, Usage>,
    /// Origin of the corresponding usage sample, where the producer supplied one.
    pub usage_machines: BTreeMap<InstanceId, MachineId>,
    /// (1.2.12) The last minute of the same by pod, of which a slot has two while two versions
    /// run, and the machine that said it.
    pod_usage: BTreeMap<(InstanceId, LogIndex), (Usage, Option<MachineId>)>,
    /// Pushed samples: (app, key, name) -> (value, at). The key is a pod ID for a per-pod
    /// sample, else the internal pod name (`main`): the app-wide sample.
    pub custom: BTreeMap<(String, String, String), (f64, Millis)>,
    /// Scraped samples: (app, pod ID, name) -> (value, at, machine that scraped it).
    pub scraped: BTreeMap<(String, String, String), (f64, Millis, MachineId)>,
    /// (1.2.2) Ingress reports: (machine, app) -> its latest activity ([`sleep`]).
    pub route_activity: BTreeMap<(MachineId, String), sleep::RouteActivity>,
    /// Latest concurrent HTTP request counts from each public ingress.
    pub requests: BTreeMap<MachineId, requests::Sample>,
    /// Private calls by target and source machine, separate from ingress on the same host.
    private_activity: BTreeMap<String, BTreeMap<MachineId, sleep::PrivateActivity>>,
    /// (1.2.6) What each ingress machine counted last in the trials of new versions, and when it
    /// said so.
    trials: BTreeMap<MachineId, (Millis, Vec<TrialCount>)>,
    /// (1.2.12) The requests of each trial by ingress machine, to be shown.
    asked: BTreeMap<String, BTreeMap<MachineId, asked::Count>>,
    /// (1.2.12) No status waits for the first reports to this daemon any more.
    all_told: bool,
    /// (1.2.12) When the first one began to.
    first_asked: Option<std::time::Instant>,
    /// Changes when a machine says that a trial failed.
    verdicts: Verdicts,
    usage_wave: UsageWave,
    pruned_at: Millis,
}

#[derive(Debug)]
struct Verdicts(watch::Sender<()>);

impl Default for Verdicts {
    fn default() -> Self {
        Verdicts(watch::channel(()).0)
    }
}

/// One custom metric push, as the voter that received it stamped it; it is handed to every
/// other voter (`POST /peer/v1/metric`) so each voter's map holds it. `pod` is the store key
/// of [`Metrics::custom`].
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
                    now.saturating_sub(sample.at) <= USAGE_MAX_AGE_MS
                        && self.from_current_wave(
                            id,
                            sample.at,
                            self.usage_machines.get(id).copied(),
                        )
                })
            })
    }

    /// Drops samples older than a day (at most once a minute), so the maps stay bounded by
    /// what was reported recently.
    fn prune(&mut self, now: Millis) {
        if now.saturating_sub(self.pruned_at) < PRUNE_EVERY_MS {
            return;
        }
        self.pruned_at = now;
        let keep = |at: Millis| now.saturating_sub(at) <= RETAIN_MS;
        self.custom.retain(|_, (_, at)| keep(*at));
        self.scraped.retain(|_, (_, at, _)| keep(*at));
        self.route_activity.retain(|_, a| keep(a.sampled_at));
        self.requests.retain(|_, s| keep(s.at));
        self.private_activity.retain(|_, machines| {
            machines.retain(|_, a| keep(a.activity.sampled_at));
            !machines.is_empty()
        });
        self.trials.retain(|_, (at, _)| keep(*at));
        self.asked
            .retain(|_, counts| counts.values().any(|c| keep(c.at)));
        self.pod_usage
            .retain(|_, (u, _)| now.saturating_sub(u.at) <= USAGE_MAX_AGE_MS);
        let old: Vec<InstanceId> = self
            .usage
            .iter()
            .filter(|(_, u)| !keep(u.at))
            .map(|(i, _)| i.clone())
            .collect();
        for i in old {
            self.usage.remove(&i);
            self.usage_machines.remove(&i);
        }
    }

    /// Records a pushed custom metric unless this map already holds a later push of it, so a
    /// push that reaches this voter twice, or after a newer one, changes nothing (COR-127). A
    /// sample with the same timestamp replaces the previous one.
    pub(crate) fn record_custom(&mut self, m: CustomMetric) {
        self.prune(now_ms());
        let key = (m.app, m.pod, m.name);
        if self.custom.get(&key).is_none_or(|(_, at)| *at <= m.at) {
            self.custom.insert(key, (m.value, m.at));
        }
    }

    /// (1.2.6) A machine sends the counts again each second, so a new leader has them too.
    pub(crate) fn record_trials(
        &mut self,
        machine: MachineId,
        mut counts: Vec<TrialCount>,
        at: Millis,
    ) {
        self.prune(at);
        for count in &counts {
            let asked = self.asked.entry(count.id.clone()).or_default();
            asked
                .entry(machine)
                .or_default()
                .heard(count.requests(), at);
        }
        // Reports travel independently. A delayed, earlier count cannot undo a verdict.
        if let Some((_, previous)) = self.trials.get(&machine) {
            for count in &mut counts {
                if let Some(failed) = previous.iter().find(|c| c.id == count.id && c.failed) {
                    count.clone_from(failed);
                }
            }
        }
        let failed = counts
            .iter()
            .any(|count| count.failed || count.complete.is_some());
        self.trials.insert(machine, (at, counts));
        if failed {
            self.verdicts.0.send_replace(());
        }
    }

    /// (1.2.6) Changes when a machine says that a trial failed.
    pub(crate) fn verdicts(&self) -> watch::Receiver<()> {
        self.verdicts.0.subscribe()
    }

    /// Every participating machine has closed the same trial to new observations.
    pub(crate) fn finished(
        &self,
        id: &str,
        wave: TrialWave,
        ingress: &[MachineId],
        now: Millis,
    ) -> bool {
        ingress.iter().all(|machine| {
            self.trials.get(machine).is_some_and(|(at, counts)| {
                now.saturating_sub(*at) <= 3_000
                    && counts
                        .iter()
                        .any(|c| c.id == id && !c.failed && c.complete == Some(wave))
            })
        })
    }

    /// (1.2.6) What all ingress machines counted in one trial. The reason is that of the machine
    /// where the most requests broke.
    pub(crate) fn trial(&self, id: &str) -> Option<TrialCount> {
        let mut sum: Option<TrialCount> = None;
        let mut most = 0;
        // One good answer at any machine is one. A machine older than 1.3.1 says nothing of it.
        let mut answered = false;
        for count in self.trials.values().flat_map(|(_, counts)| counts) {
            if count.id != id {
                continue;
            }
            let sum = sum.get_or_insert_with(|| TrialCount {
                id: id.to_string(),
                ..TrialCount::default()
            });
            sum.asked += count.asked;
            sum.broken += count.broken;
            sum.old_asked += count.old_asked;
            sum.old_broken += count.old_broken;
            sum.failed |= count.failed;
            answered |= count.asked > 0 && !count.unanswered;
            sum.unanswered = sum.asked > 0 && !answered;
            if count.broken > most {
                most = count.broken;
                sum.why = count.why.clone();
            }
        }
        sum
    }

    /// Records the samples a machine scraped from its pods (`machine::scrape`).
    pub(crate) fn record_scraped(&mut self, machine: MachineId, samples: Vec<ScrapedSample>) {
        self.prune(now_ms());
        for s in samples {
            if !s.value.is_finite() || s.instance.pod.contains('.') {
                continue;
            }
            let key = (
                s.instance.app.clone(),
                pod_id_of(&s.instance, s.allocated_at),
                s.name,
            );
            if self.scraped.get(&key).is_none_or(|(_, at, _)| *at <= s.at) {
                self.scraped.insert(key, (s.value, s.at, machine));
            }
        }
    }

    pub(crate) fn record_usage(
        &mut self,
        instance: InstanceId,
        usage: Usage,
        machine: Option<MachineId>,
    ) {
        if usage.pod != 0 {
            let key = (instance.clone(), usage.pod);
            let newer = |(old, _): &(Usage, _)| old.at > usage.at;
            if !self.pod_usage.get(&key).is_some_and(newer) {
                self.pod_usage.insert(key, (usage, machine));
            }
        }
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

    /// The latest usage of an allocation, if it is fresh (60 s) and was reported by the
    /// machine that holds the allocation (`Pod.cpu_usage` / `memory_usage`).
    pub fn allocation_usage(&self, a: &AllocationRecord, now: Millis) -> Option<Usage> {
        let own = self.pod_usage.get(&(a.instance.clone(), a.allocated_at));
        let (u, origin) = match own {
            Some((u, machine)) => (u, machine.as_ref()),
            // Of an older daemon, which does not say which pod of the slot it measured.
            None => (
                self.usage.get(&a.instance).filter(|u| u.pod == 0)?,
                self.usage_machines.get(&a.instance),
            ),
        };
        let origin_ok = origin.is_none_or(|m| *m == a.machine);
        (origin_ok && now.saturating_sub(u.at) <= USAGE_MAX_AGE_MS).then_some(*u)
    }

    /// Summed fresh usage of these allocations (each pod once): cores, bytes and the
    /// time of the newest sample summed, or `None` when none of them has a fresh sample.
    pub fn usage_sum<'a>(
        &self,
        allocations: impl IntoIterator<Item = &'a AllocationRecord>,
        now: Millis,
    ) -> (Option<f64>, Option<i64>, Option<Millis>) {
        let mut seen = BTreeSet::new();
        let (mut cpu, mut memory, mut newest) = (0u64, 0u64, None);
        for a in allocations {
            if a.state != AllocationState::Active {
                continue;
            }
            if let Some(u) = self.allocation_usage(a, now)
                && seen.insert((&a.instance, u.pod))
            {
                newest = newest.max(Some(u.at));
                cpu = cpu.saturating_add(u.cpu_milli);
                memory = memory.saturating_add(u.memory_bytes);
            }
        }
        if newest.is_none() {
            return (None, None, None);
        }
        (
            Some(cpu as f64 / 1000.0),
            Some(i64::try_from(memory).unwrap_or(i64::MAX)),
            newest,
        )
    }

    /// The latest custom value per name of `app`: its app-wide samples (keys without `:`)
    /// and the samples of the pods in `pods` (pushed or scraped), newest wins; and the time of
    /// the newest value returned.
    pub fn latest_custom(
        &self,
        app: &str,
        pods: &BTreeSet<String>,
    ) -> (BTreeMap<String, f64>, Option<Millis>) {
        let mut latest: BTreeMap<String, (Millis, f64)> = BTreeMap::new();
        let mut offer = |name: &str, value: f64, at: Millis| {
            if latest.get(name).is_none_or(|(t, _)| *t <= at) {
                latest.insert(name.to_string(), (at, value));
            }
        };
        let start = (app.to_string(), String::new(), String::new());
        for ((a, key, name), (value, at)) in self.custom.range(start.clone()..) {
            if a != app {
                break;
            }
            if !key.contains(':') || pods.contains(key) {
                offer(name, *value, *at);
            }
        }
        for ((a, key, name), (value, at, _)) in self.scraped.range(start..) {
            if a != app {
                break;
            }
            if pods.contains(key) {
                offer(name, *value, *at);
            }
        }
        let newest = latest.values().map(|(at, _)| *at).max();
        (
            latest.into_iter().map(|(n, (_, v))| (n, v)).collect(),
            newest,
        )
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
        .filter(|(app, pod, generation)| {
            // Two versions with slots of their own have no wave: the ordinary timer is theirs.
            !stopped_apps.contains(app.as_str())
                && Beside::of(snap, app, pod, *generation).is_none()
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

/// Autoscaler memory: last change per pod set.
#[derive(Debug, Default)]
pub struct AutoscaleMemory {
    pub last_change: BTreeMap<(String, String), Millis>,
}

impl AutoscaleMemory {
    pub fn observe_committed(&mut self, times: impl IntoIterator<Item = (String, String, Millis)>) {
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

fn millis(duration: &str, fallback: Millis) -> Millis {
    parse_duration(duration)
        .map(|d| i64::try_from(d.as_millis()).unwrap_or(i64::MAX))
        .unwrap_or(fallback)
}

/// `ceil(x)` as a pod count; a quotient within 1e-9 above an integer is that integer.
fn ceil_count(x: f64) -> u32 {
    if x.is_nan() || x <= 0.0 {
        return 0;
    }
    let c = (x - 1e-9).ceil();
    if c >= f64::from(u32::MAX) {
        u32::MAX
    } else {
        c.max(0.0) as u32
    }
}

/// A positive exact multiple crosses the threshold. Compute whole percentages with integer
/// arithmetic, including byte counts too large for a double to represent exactly.
fn resource_count(used: u128, maximum: u64, target: f64) -> u32 {
    if used == 0 {
        return 0;
    }
    let percent = (target * 100.0).round();
    let full = if percent > 0.0 && target == percent / 100.0 {
        // At most u32::MAX samples, each at most u64::MAX.
        let quotient = used * 100 / (u128::from(maximum) * percent as u128);
        u32::try_from(quotient).unwrap_or(u32::MAX)
    } else {
        let quotient = used as f64 / maximum as f64 / target;
        // A decimal fraction can land immediately below an exact multiple.
        (quotient + 2.0 * f64::EPSILON * quotient).floor() as u32
    };
    full.saturating_add(1)
}

/// What one rule recommends.
#[derive(Clone, Copy, Debug, PartialEq)]
struct Recommendation {
    desired: u32,
    /// Every pod counted by the rule had a fresh sample (or an app-wide sample covers them):
    /// the recommendation may lower the count.
    complete: bool,
}

/// (1.2.12) A pod whose version before has slots of its own (`state::steps`). Both versions share
/// the work, so a slot carries what its two pods do.
struct Beside<'a> {
    before: &'a Template,
    /// The slots of the new version.
    slots: u32,
}

impl<'a> Beside<'a> {
    fn of(snap: &'a ClusterSnapshot, app: &str, pod: &Pod, generation: u64) -> Option<Self> {
        let versions = snap.versions_of(app, &pod.name)?;
        Some(Beside {
            slots: versions.new_pods(generation, pod.replicas)?,
            before: versions.before.as_deref()?,
        })
    }

    fn is_before(&self, a: &AllocationRecord) -> bool {
        a.generation <= self.before.generation
    }
}

/// What a rule on CPU or memory takes for the maximum of a pod that has none, unless the pod
/// reserves more.
const NO_MAXIMUM_CPU_MILLI: u64 = 2_000;
const NO_MAXIMUM_MEMORY: u64 = 1 << 30;

/// The most one pod of the template `pod` can use: millicores or bytes. The deployed template
/// supplies both limits, defaulting to the reservation. Older templates can have just a simple
/// capacity or the record of an allocation.
fn maximum_of(pod: &Pod, cpu: bool, a: &AllocationRecord) -> u64 {
    let resources = pod.resources.as_ref();
    let cap = crate::contract::wire::PodResources::from_template(resources);
    if cpu {
        if cap.unlimited_cpu {
            cpu_milli(cap.reserved_cpu).max(NO_MAXIMUM_CPU_MILLI)
        } else if cap.max_cpu > 0.0 {
            cpu_milli(cap.max_cpu)
        } else {
            resources
                .and_then(|r| r.cpu)
                .map(cpu_milli)
                .unwrap_or(a.cpu_milli)
        }
    } else if cap.unlimited_memory {
        cap.reserved_memory.max(NO_MAXIMUM_MEMORY)
    } else if cap.max_memory > 0 {
        cap.max_memory
    } else {
        resources
            .and_then(|r| r.memory.as_deref())
            .and_then(|v| parse_bytes(v).ok())
            .unwrap_or(a.memory_bytes)
    }
}

/// One rule's recommendation for a pod set whose active allocations are
/// `allocs`; `None` without fresh data (the rule is then not valid).
fn recommend(
    metrics: &Metrics,
    app: &str,
    pod: &Pod,
    allocs: &[&AllocationRecord],
    beside: Option<&Beside<'_>>,
    metric: &Metric,
    now: Millis,
    demand: Option<(u64, bool)>,
) -> Option<Recommendation> {
    let current = pod.replicas;
    // The version before has a pod of its own in each slot.
    let is_before = |a: &AllocationRecord| beside.is_some_and(|b| b.is_before(a));
    let of_new = beside.map_or(0, |b| b.slots.min(current));
    // The pods the count names; a surge copy of a slot is the same pod for the formula.
    let counted = |a: &&&AllocationRecord| match beside {
        Some(b) if !b.is_before(a) => a.instance.ordinal < of_new,
        _ => a.instance.ordinal < current,
    };
    let expected = current as usize + of_new as usize;
    match metric {
        Metric::Cpu { target } | Metric::Memory { target } => {
            let cpu = matches!(metric, Metric::Cpu { .. });
            let t = fraction(*target);
            if !(t > 0.0) || current == 0 {
                return None;
            }
            // While a slot has a ready copy, that copy's usage is the slot's: the start of its
            // replacement (a surge) is not load on the app.
            let ready = |a: &AllocationRecord| a.status == CommittedStatus::Ready;
            let served: BTreeSet<(u32, bool)> = allocs
                .iter()
                .filter(|a| ready(a))
                .map(|a| (a.instance.ordinal, is_before(a)))
                .collect();
            let first = allocs.first()?;
            let maximum = maximum_of(pod, cpu, first);
            // Of the version before, in parts of what the wanted one can use.
            let before = beside.map_or(maximum, |b| maximum_of(&b.before.pod, cpu, first));
            let mut pods = BTreeMap::new();
            for a in allocs.iter().filter(counted) {
                let slot = (a.instance.ordinal, is_before(a));
                if !ready(a) && served.contains(&slot) {
                    continue;
                }
                let Some(u) = metrics.allocation_usage(a, now) else {
                    continue;
                };
                let sample = u128::from(if cpu { u.cpu_milli } else { u.memory_bytes });
                let sample = if slot.1 && before != maximum {
                    sample * u128::from(maximum) / u128::from(before.max(1))
                } else {
                    sample
                };
                pods.insert(slot, sample);
            }
            if pods.is_empty() || maximum == 0 {
                return None;
            }
            // The two pods of a slot divide its requests, but each has memory of its own.
            let mut slots: BTreeMap<u32, u128> = BTreeMap::new();
            for (&(ordinal, _), &sample) in &pods {
                let slot = slots.entry(ordinal).or_default();
                *slot = if cpu {
                    *slot + sample
                } else {
                    sample.max(*slot)
                };
            }
            Some(Recommendation {
                desired: resource_count(slots.values().sum(), maximum, t),
                complete: pods.len() >= expected,
            })
        }
        Metric::Requests { target } => {
            // Only WakeApp can admit the first pod on behalf of an HTTP caller.
            if current == 0 || *target == 0 {
                return None;
            }
            let (total, complete) = demand?;
            Some(Recommendation {
                desired: u32::try_from(total.div_ceil(*target)).unwrap_or(u32::MAX),
                complete,
            })
        }
        Metric::Custom {
            name,
            target,
            aggregation,
            source,
            max_age,
        } => {
            if !(*target > 0.0) || !target.is_finite() {
                return None;
            }
            let max_age = max_age.unwrap_or(STALE_MS);
            let fresh = |at: Millis| now.saturating_sub(at) <= max_age;
            // Per pod (slot, of each version): the newest fresh sample of its allocations.
            let mut per_pod: BTreeMap<(u32, bool), (Millis, f64)> = BTreeMap::new();
            for a in allocs.iter().filter(counted) {
                let key = (app.to_string(), pod_id(a), name.clone());
                let sample = match source {
                    ScaleSource::External => metrics.custom.get(&key).copied(),
                    ScaleSource::App => metrics
                        .scraped
                        .get(&key)
                        .filter(|(_, _, by)| *by == a.machine)
                        .map(|(v, at, _)| (*v, *at)),
                };
                let Some((value, at)) = sample.filter(|(v, at)| v.is_finite() && fresh(*at)) else {
                    continue;
                };
                let slot = (a.instance.ordinal, is_before(a));
                let slot = per_pod.entry(slot).or_insert((at, value));
                if slot.0 < at {
                    *slot = (at, value);
                }
            }
            let global = match source {
                ScaleSource::External => metrics
                    .custom
                    .get(&(app.to_string(), pod.name.clone(), name.clone()))
                    .filter(|(v, at)| v.is_finite() && fresh(*at))
                    .map(|(v, _)| *v),
                ScaleSource::App => None,
            };
            let all_pods = per_pod.len() >= expected;
            // COR-302 (plan `cluster/app/scaling.md`: "a cluster-wide queue depth is reported
            // once, not repeated by every pod"): a fresh app-wide sample (pushed without
            // `pod_id`) is the app's observed value on its own, for total and mean rules
            // alike; the per-pod samples count only while there is none (none was pushed, or
            // the latest one is older than `max_age`).
            match aggregation {
                ScaleAggregation::Total => {
                    let (total, complete) = match global {
                        Some(g) => (g, true),
                        None if per_pod.is_empty() => return None,
                        None => (per_pod.values().map(|(_, v)| v).sum::<f64>(), all_pods),
                    };
                    Some(Recommendation {
                        desired: ceil_count(total / target),
                        complete,
                    })
                }
                ScaleAggregation::Mean => {
                    if current == 0 {
                        return None;
                    }
                    let (mean, complete) = match global {
                        Some(g) => (g, true),
                        None if per_pod.is_empty() => return None,
                        None => {
                            let sum: f64 = per_pod.values().map(|(_, v)| v).sum();
                            let slots: BTreeSet<u32> = per_pod.keys().map(|(n, _)| *n).collect();
                            (sum / slots.len() as f64, all_pods)
                        }
                    };
                    Some(Recommendation {
                        desired: ceil_count(f64::from(current) * mean / target),
                        complete,
                    })
                }
            }
        }
    }
}

/// The count the policy wants for a pod set (before cooldowns): the maximum recommendation
/// of the valid rules, never below `current` while any rule lacks data or a rollout is in
/// progress, clamped to `[min, max]`.
fn decide(
    policy: &Autoscaling,
    metrics: &Metrics,
    (app, pod, generation): &(String, Pod, u64),
    allocs: &[&AllocationRecord],
    beside: Option<&Beside<'_>>,
    now: Millis,
    demand: Option<(u64, bool)>,
) -> u32 {
    let current = pod.replicas;
    let mut best: Option<u32> = None;
    let mut hold_down = false;
    for m in &policy.metrics {
        match recommend(metrics, app, pod, allocs, beside, m, now, demand) {
            Some(r) => {
                best = best.max(Some(r.desired));
                hold_down |= !r.complete;
            }
            None => hold_down = true,
        }
    }
    // A rollout in progress keeps the pods it counts on. With steps it may last for days, and both
    // versions get smaller together.
    let settled = |a: &&AllocationRecord| {
        a.generation == *generation || beside.is_some_and(|b| b.is_before(a))
    };
    if !allocs.iter().all(settled) {
        hold_down = true;
    }
    let mut desired = best.unwrap_or(current);
    if hold_down {
        desired = desired.max(current);
    }
    policy.clamp_replicas(desired)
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
    let requests = sleep::Inputs::of(snap);
    let mut allocs: BTreeMap<(&str, &str), Vec<&AllocationRecord>> = BTreeMap::new();
    for a in &snap.allocations {
        if a.state == AllocationState::Active {
            allocs
                .entry((a.instance.app.as_str(), a.instance.pod.as_str()))
                .or_default()
                .push(a);
        }
    }
    let stopped: BTreeSet<&str> = snap
        .apps
        .iter()
        .filter(|a| a.stopped)
        .map(|a| a.name.as_str())
        .collect();
    for entry @ (app, pod, generation) in &snap.pods {
        if sampled_pods.is_some_and(|sampled| !sampled.contains(&(app.as_str(), pod.name.as_str())))
        {
            continue;
        }
        let Some(policy) = &pod.autoscaling else {
            continue;
        };
        if policy.paused || stopped.contains(app.as_str()) {
            continue;
        }
        let current = pod.replicas;
        let mine = allocs
            .get(&(app.as_str(), pod.name.as_str()))
            .map(Vec::as_slice)
            .unwrap_or_default();
        let demand = if policy
            .metrics
            .iter()
            .any(|m| matches!(m, Metric::Requests { .. }))
        {
            requests::demand(snap, metrics, app, now)
        } else {
            Some((0, true))
        };
        let beside = Beside::of(snap, app, pod, *generation);
        let mut desired = decide(policy, metrics, entry, mine, beside.as_ref(), now, demand);
        let down = millis(&policy.cooldown, 300_000);
        let key = (app.clone(), pod.name.clone());
        let last_change = memory.last_change.get(&key).copied();
        if policy.min_replicas == 0 && current > 0 {
            // A rollout in progress keeps the pods it counts on.
            let idle = demand == Some((0, true))
                && mine.iter().all(|a| a.generation == *generation)
                && requests.idle(policy, metrics, app, pod, mine, last_change, down, now);
            desired = if idle { 0 } else { desired.max(1) };
        }
        if desired == current {
            continue;
        }
        let cooldown = if desired > current {
            policy
                .scale_up_cooldown
                .as_deref()
                .map_or(down, |up| millis(up, 30_000))
        } else {
            down
        };
        if last_change.is_some_and(|last| now.saturating_sub(last) < cooldown) {
            continue;
        }
        tracing::info!(app = %app, pod = %pod.name, from = current, to = desired, "autoscale");
        out.push(Command::ScalePod {
            app: app.clone(),
            pod: pod.name.clone(),
            replicas: desired,
            observed_at: Some(snap.applied),
        });
        memory.last_change.insert(key, now);
    }
    // Forget pods that no longer exist.
    memory.last_change.retain(|(app, pod), _| {
        let mut declared = snap.pods.range(|(a, p, _)| (a, &p.name).cmp(&(app, pod)));
        declared.next().is_some()
    });
    out
}

/// Leader task running [`autoscale`] periodically and when a complete sample wave arrives.
#[derive(Default)]
pub struct AutoscaleTask {
    memory: AutoscaleMemory,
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
    fn wake_spacing(&self, _pass: Duration) -> Duration {
        Duration::from_secs(1)
    }
    async fn start_term(&mut self, ctx: &LeaderContext) -> Result<()> {
        ctx.metrics
            .lock()
            .map_err(|_| Error::internal("autoscaler metrics lock poisoned"))?
            .track_usage_wave(BTreeMap::new());
        // The committed scale times (`pod_scale_clock`) are the cooldown clock of a new term.
        self.memory.last_change.clear();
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
        self.memory.observe_committed(times);
        let cohort = usage_cohort(&snap);
        let commands = {
            let mut metrics = ctx
                .metrics
                .lock()
                .map_err(|_| Error::internal("autoscaler metrics lock poisoned"))?;
            let now = now_ms();
            metrics.prune(now);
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

    /// A reading is stamped with its newest sample: the usage samples it sums (a stale one is
    /// left out) and the custom values it returns, each with its own time.
    #[test]
    fn a_reading_carries_the_time_of_its_newest_sample() {
        let now = now_ms();
        let alloc = |ordinal| AllocationRecord {
            instance: InstanceId::new("web", MAIN_POD, ordinal),
            machine: MachineId(1),
            generation: 1,
            state: AllocationState::Active,
            status: CommittedStatus::Ready,
            cpu_milli: 100,
            memory_bytes: 1 << 20,
            digest: ImageDigest(String::new()),
            ip: std::net::Ipv4Addr::LOCALHOST,
            changed_at: 4,
            allocated_at: 4,
        };
        let (fresh, stale) = (alloc(0), alloc(1));
        let sample = |at| Usage {
            at,
            cpu_milli: 500,
            memory_bytes: 1 << 20,
            ..Default::default()
        };
        let mut m = Metrics::default();
        assert_eq!(m.usage_sum([&fresh], now), (None, None, None));
        m.record_usage(
            fresh.instance.clone(),
            sample(now - 5_000),
            Some(MachineId(1)),
        );
        m.record_usage(
            stale.instance.clone(),
            sample(now - USAGE_MAX_AGE_MS - 1),
            Some(MachineId(1)),
        );
        let (cpu, _, at) = m.usage_sum([&fresh, &stale], now);
        assert_eq!((cpu, at), (Some(0.5), Some(now - 5_000)));

        let push = |name: &str, pod: &str, at| CustomMetric {
            app: "web".into(),
            pod: pod.into(),
            name: name.into(),
            value: 42.0,
            at,
        };
        m.record_custom(push("queue", MAIN_POD, now - 20_000));
        let pods = BTreeSet::from([pod_id(&fresh)]);
        assert_eq!(m.latest_custom("web", &pods).1, Some(now - 20_000));
        m.record_custom(push("lag", &pod_id(&fresh), now - 1_000));
        m.record_custom(push("gone", "web:9:3", now));
        let (custom, at) = m.latest_custom("web", &pods);
        assert_eq!(custom.len(), 2);
        assert_eq!(at, Some(now - 1_000));
    }
}
