//! (1.2.2) Sleep of apps with `Autoscale(min=0)`: when the count goes to zero.
//!
//! Each ingress machine reports, every `autoscale_interval`, when it last saw a request on the
//! route domains of each app (`StatusReport.route_activity`, read from the ingress by `machine::route_activity`). Every voter keeps the latest report per (machine,
//! app) with the time it arrived ([`Metrics::record_route_activity`]).
//!
//! An app with `min == 0` goes to zero pods, from whatever count, when every signal that can
//! wake it is quiet, and only then ([`Inputs::idle`]):
//! - Its external total rules: each has a fresh sample and recommends zero.
//! - Private calls: every machine hosting an authorized TCP caller has reported recently,
//!   and the last call ended at least a cooldown ago. An open call reports the current time.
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
use std::collections::{BTreeMap, BTreeSet};

/// A report older than this from an eligible ingress machine keeps the app awake.
pub const ACTIVITY_MAX_AGE_MS: Millis = 60_000;

/// Private callers report at least every five seconds.
const PRIVATE_MAX_AGE_MS: Millis = 15_000;

/// The latest activity report of one machine for one app.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct RouteActivity {
    /// When the machine last saw a request for the app (its clock).
    pub last_request: Millis,
    /// When this voter received the report.
    pub sampled_at: Millis,
}

#[derive(Debug, Default)]
pub(super) struct PrivateActivity {
    pub(super) activity: RouteActivity,
    open: bool,
}

impl RouteActivity {
    fn observe(&mut self, last_request: Millis, at: Millis) {
        self.last_request = self.last_request.max(last_request);
        self.sampled_at = self.sampled_at.max(at);
    }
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
            self.route_activity
                .entry((machine, app.clone()))
                .or_default()
                .observe(*last_request, at);
        }
    }

    pub(crate) fn record_private_activity(
        &mut self,
        machine: MachineId,
        activity: &[(String, Millis)],
        open: &[String],
        at: Millis,
    ) {
        self.prune(at);
        let open: BTreeSet<_> = open.iter().collect();
        for (app, last_request) in activity {
            let report = self
                .private_activity
                .entry(app.clone())
                .or_default()
                .entry(machine)
                .or_default();
            // A delayed idle sample must not cancel an open call. A restarted
            // machine can report zero again once the last observation is stale.
            if *last_request >= report.activity.last_request
                || at.saturating_sub(report.activity.last_request) > PRIVATE_MAX_AGE_MS
            {
                report.open = open.contains(app);
            }
            report.activity.observe(*last_request, at);
        }
    }
}

/// Public ingress and private source machines expected to report for each target.
pub(super) struct Inputs<'a> {
    routed: BTreeSet<&'a str>,
    ingress: Vec<MachineId>,
    callers: BTreeMap<&'a str, BTreeSet<MachineId>>,
}

impl<'a> Inputs<'a> {
    pub(super) fn of(snap: &'a ClusterSnapshot) -> Self {
        let mut callers = BTreeMap::<_, BTreeSet<MachineId>>::new();
        let targets: BTreeSet<_> = snap
            .pods
            .iter()
            .filter(|(_, p, _)| {
                p.name == super::MAIN_POD
                    && !p.ports.is_empty()
                    && p.autoscaling.as_ref().is_some_and(|s| s.min_replicas == 0)
            })
            .map(|(app, _, _)| app.as_str())
            .collect();
        if !targets.is_empty() && !snap.connections.is_empty() {
            let mut sources = BTreeMap::<_, BTreeSet<MachineId>>::new();
            for a in &snap.allocations {
                if a.state == AllocationState::Active {
                    sources
                        .entry(crate::net::network_owner(&a.instance))
                        .or_default()
                        .insert(a.machine);
                }
            }
            for (_, grant) in &snap.connections {
                if grant.protocol == Protocol::Tcp
                    && targets.contains(grant.target.as_str())
                    && let Some(machines) = sources.get(grant.source.as_str())
                {
                    callers
                        .entry(grant.target.as_str())
                        .or_default()
                        .extend(machines);
                }
            }
        }
        Inputs {
            callers,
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
        let private = pod.name == super::MAIN_POD && !pod.ports.is_empty();
        if private && self.private_awake(metrics, app, cooldown, now) {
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
        // A private app may sleep even before its first caller is deployed.
        (routed || private || totals.peek().is_some())
            && totals.all(|metric| {
                recommend(metrics, app, &pod.name, pod.replicas, allocs, metric, now)
                    .is_some_and(|r| r.complete && r.desired == 0)
            })
    }

    fn private_awake(&self, metrics: &Metrics, app: &str, cooldown: Millis, now: Millis) -> bool {
        let reports = metrics.private_activity.get(app);
        if self.callers.get(app).is_some_and(|machines| {
            machines.iter().any(|id| {
                reports.and_then(|r| r.get(id)).is_none_or(|a| {
                    a.open || now.saturating_sub(a.activity.sampled_at) > PRIVATE_MAX_AGE_MS
                })
            })
        }) {
            return true;
        }
        // After revocation or a caller move, stop waiting for new samples from that
        // machine but honor the entire cooldown of its last observed call.
        reports.is_some_and(|r| {
            r.values()
                .any(|a| now.saturating_sub(a.activity.last_request) < cooldown)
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
