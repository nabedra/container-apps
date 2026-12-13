//! (1.2.2) Sleep of request-woken apps: an app with `Autoscale(min=0)` and a route stops its
//! last pod only after `scale_down_cooldown` with no request through its routes.
//!
//! Each ingress machine reports, every `autoscale_interval`, when it last saw a request on the
//! route domains of each app (`StatusReport.route_activity`, read from Caddy's per-host
//! counters by `machine::route_activity`). Every voter keeps the latest report per (machine,
//! app) with the time it arrived ([`Metrics::record_route_activity`]).
//!
//! At one pod, a request-woken app is awake unless every eligible ingress machine has a report
//! at most [`ACTIVITY_MAX_AGE_MS`] old and `scale_down_cooldown` has passed since the later of
//! the last request and the last change of the count: a missing or stale report keeps it
//! awake. The step from one pod to zero is taken only when every rule observable at zero pods
//! recommends zero: the request rule (awake votes one) and the external total rules. CPU,
//! memory and per-pod rules still scale between one and `max`, never to zero. At zero pods
//! nothing here raises the count: the external total rules (as before) and `WakeApp` do.

use super::{Metrics, recommend};
use crate::proxy::is_ingress;
use crate::state::ClusterSnapshot;
use crate::types::*;
use std::collections::BTreeSet;

/// A report older than this from an eligible ingress machine keeps the app awake.
pub const ACTIVITY_MAX_AGE_MS: Millis = 60_000;

/// The latest activity report of one ingress machine for one app.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct RouteActivity {
    /// When the machine last saw a request on one of the app's route domains (its clock).
    pub last_request: Millis,
    /// When this voter received the report.
    pub sampled_at: Millis,
}

impl Metrics {
    /// Records one ingress machine's report (`StatusReport.route_activity`) received at `at`.
    /// The last request never moves back (a restarted ingress daemon reports `0` until it
    /// sees a request).
    pub fn record_route_activity(
        &mut self,
        machine: MachineId,
        activity: &[(String, Millis)],
        at: Millis,
    ) {
        self.prune(at);
        for (app, last_request) in activity {
            let entry = self
                .route_activity
                .entry((machine, app.clone()))
                .or_default();
            entry.last_request = entry.last_request.max(*last_request);
            entry.sampled_at = entry.sampled_at.max(at);
        }
    }
}

/// What the request rule needs from a snapshot: the apps with a route and the eligible
/// ingress machines.
pub(super) struct Inputs<'a> {
    routed: BTreeSet<&'a str>,
    ingress: Vec<MachineId>,
}

impl<'a> Inputs<'a> {
    pub(super) fn of(snap: &'a ClusterSnapshot) -> Self {
        Inputs {
            routed: snap.routes.iter().map(|(app, _)| app.as_str()).collect(),
            ingress: snap
                .machines
                .iter()
                .filter(|m| m.eligible() && is_ingress(m))
                .map(|m| m.id)
                .collect(),
        }
    }

    /// Whether `app`'s pod set `pod` under `policy` is request-woken.
    pub(super) fn request_woken(&self, app: &str, pod: &Pod, policy: &Autoscaling) -> bool {
        policy.min_replicas == 0 && pod.name == super::MAIN_POD && self.routed.contains(app)
    }

    /// Whether `app` may be idle: every eligible ingress machine reported on it recently, and
    /// `cooldown` passed since the later of its last request and `last_change`.
    fn awake(
        &self,
        metrics: &Metrics,
        app: &str,
        last_change: Option<Millis>,
        cooldown: Millis,
        now: Millis,
    ) -> bool {
        let mut last_request: Millis = 0;
        for machine in &self.ingress {
            match metrics.route_activity.get(&(*machine, app.to_string())) {
                Some(a) if now.saturating_sub(a.sampled_at) <= ACTIVITY_MAX_AGE_MS => {
                    last_request = last_request.max(a.last_request);
                }
                _ => return true,
            }
        }
        let since = last_request.max(last_change.unwrap_or(0));
        now.saturating_sub(since) < cooldown
    }
}

/// The count of a request-woken pod set, given `desired` (what the rules and `[min, max]`
/// want, before cooldowns). `last_change` is the last change of the count, `cooldown` the
/// policy's `scale_down_cooldown`.
#[allow(clippy::too_many_arguments)]
pub(super) fn request_woken_count(
    inputs: &Inputs<'_>,
    policy: &Autoscaling,
    metrics: &Metrics,
    app: &str,
    pod: &Pod,
    generation: u64,
    allocs: &[&AllocationRecord],
    desired: u32,
    last_change: Option<Millis>,
    cooldown: Millis,
    now: Millis,
) -> u32 {
    let current = pod.replicas;
    if current == 0 {
        return desired;
    }
    let floor = desired.max(1);
    // A rollout in progress keeps the pod it counts on.
    if current != 1 || allocs.iter().any(|a| a.generation != generation) {
        return floor;
    }
    if inputs.awake(metrics, app, last_change, cooldown, now) {
        return floor;
    }
    for metric in &policy.metrics {
        if !matches!(
            metric,
            Metric::Custom {
                aggregation: ScaleAggregation::Total,
                source: ScaleSource::External,
                ..
            }
        ) {
            continue;
        }
        match recommend(metrics, app, &pod.name, current, allocs, metric, now) {
            Some(r) if r.desired == 0 => {}
            _ => return floor,
        }
    }
    tracing::info!(app = %app, cooldown_ms = cooldown, "no request for the cooldown: the app sleeps");
    0
}
