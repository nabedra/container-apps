//! (1.2.2) Sleep of apps with `Autoscale(min=0)`: when the count goes to zero.
//!
//! Each ingress machine reports, every `autoscale_interval`, when it last saw a request on the
//! route domains of each app (`StatusReport.route_activity`, read from Caddy's per-host
//! counters by `machine::route_activity`). Every voter keeps the latest report per (machine,
//! app) with the time it arrived ([`Metrics::record_route_activity`]).
//!
//! An app with `min == 0` goes to zero pods, from whatever count, when every signal that can
//! wake it is quiet, and only then ([`Inputs::idle`]):
//! - Its external total rules: each has a fresh sample and recommends zero. Without a route they
//!   decide alone.
//! - Requests, when it has a route: every eligible ingress machine has a report at most
//!   [`ACTIVITY_MAX_AGE_MS`] old, and `scale_down_cooldown` has passed since the later of the
//!   last request and the last change of the count. A missing or stale report keeps it awake.
//!
//! CPU, memory, per-pod and scraped rules cannot wake an app, so they do not keep it awake
//! either: they scale between one and `max`. At zero pods nothing here raises the count: the
//! external total rules and `WakeApp` do.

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

    /// Whether every signal that can wake `pod` of `app` from zero is quiet, so it may go
    /// there. `allocs` are its active allocations, `last_change` is the last change of its
    /// count, `cooldown` the policy's `scale_down_cooldown`.
    #[allow(clippy::too_many_arguments)]
    pub(super) fn idle(
        &self,
        policy: &Autoscaling,
        metrics: &Metrics,
        app: &str,
        pod: &Pod,
        allocs: &[&AllocationRecord],
        last_change: Option<Millis>,
        cooldown: Millis,
        now: Millis,
    ) -> bool {
        let routed = pod.name == super::MAIN_POD && self.routed.contains(app);
        if routed && self.awake(metrics, app, last_change, cooldown, now) {
            return false;
        }
        let mut totals = policy
            .metrics
            .iter()
            .filter(|metric| {
                matches!(
                    metric,
                    Metric::Custom {
                        aggregation: ScaleAggregation::Total,
                        source: ScaleSource::External,
                        ..
                    }
                )
            })
            .peekable();
        // Without either signal nothing could wake it again.
        (routed || totals.peek().is_some())
            && totals.all(|metric| {
                recommend(metrics, app, &pod.name, pod.replicas, allocs, metric, now)
                    .is_some_and(|r| r.complete && r.desired == 0)
            })
    }

    /// Whether requests keep `app` awake: an eligible ingress machine has not reported on it
    /// recently, or `cooldown` has not passed since the later of its last request and
    /// `last_change`.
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
