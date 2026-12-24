//! (1.2.2) Route activity of an ingress machine, the input of the sleep rule
//! (`scaling::sleep`).
//!
//! Report the latest request per app across every serving and draining process.
//! Missing reports keep apps awake when the ingress cannot be reached.

use super::MachineContext;
use crate::types::*;
use std::collections::{BTreeMap, HashMap};

#[derive(Default)]
struct Tracker {
    /// App -> last request seen.
    last_request: HashMap<String, Millis>,
}

impl Tracker {
    /// The apps of `routes` with their last request: the newest of what was known and what `last`
    /// says of each domain.
    fn report(
        &mut self,
        routes: &[ResolvedRoute],
        now: Millis,
        last_of: impl Fn(&str) -> Option<Millis>,
    ) -> Vec<(String, Millis)> {
        let mut out: BTreeMap<String, Millis> = BTreeMap::new();
        for r in routes.iter().filter(|r| !r.domain.is_empty()) {
            let last = out
                .entry(r.app.clone())
                .or_insert_with(|| self.last_request.get(&r.app).copied().unwrap_or(0));
            if let Some(at) = last_of(&r.domain) {
                *last = (*last).max(at.min(now));
            }
        }
        self.last_request = out.iter().map(|(a, t)| (a.clone(), *t)).collect();
        out.into_iter().collect()
    }
}

pub(super) async fn run(ctx: MachineContext, mut shutdown: tokio::sync::watch::Receiver<bool>) {
    let mut timer = tokio::time::interval(ctx.cfg.autoscale_interval);
    timer.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
    let mut tracker = Tracker::default();
    loop {
        tokio::select! {
            _ = timer.tick() => {}
            _ = shutdown.changed() => return,
        }
        if *shutdown.borrow() || *ctx.gone.borrow() {
            return;
        }
        if !ctx
            .view
            .current()
            .is_some_and(|v| crate::proxy::is_ingress(&v.record))
        {
            continue;
        }
        let routes = ctx.wake.routes();
        if routes.is_empty() {
            continue;
        }
        let counted = match ctx.proxy.activity().await {
            Ok(counted) => counted,
            Err(e) => {
                tracing::debug!(error = %e, "the ingress does not say what it counted; no route activity reported");
                continue;
            }
        };
        let now = now_ms();
        let activity = tracker.report(&routes, now, |domain| {
            let one = counted.get(domain)?;
            match one.idle_ms {
                _ if one.open > 0 => Some(now),
                Some(idle) => Some(now.saturating_sub(i64::try_from(idle).unwrap_or(i64::MAX))),
                None => None,
            }
        });
        send(&ctx, activity).await;
    }
}

/// Sends the report to every voter.
async fn send(ctx: &MachineContext, activity: Vec<(String, Millis)>) {
    if activity.is_empty() {
        return;
    }
    let report = StatusReport {
        route_activity: activity,
        ..StatusReport::of(ctx.me)
    };
    tell_voters(ctx, &report).await;
}

/// Sends what needs no answer to every voter.
pub(super) async fn tell_voters(ctx: &MachineContext, report: &StatusReport) {
    let Ok(body) = serde_json::to_value(report) else {
        return;
    };
    let voters = super::voters(ctx);
    let calls = voters.iter().map(|addr| {
        let client = super::peer_client(ctx, *addr);
        let body = &body;
        async move {
            let call = client.request::<StatusAck>("POST", "/peer/v1/status", Some(body), &[]);
            match tokio::time::timeout(ctx.cfg.propose_timeout, call).await {
                Ok(Ok(_)) => {}
                Ok(Err(e)) => tracing::debug!(voter = %addr, "report not delivered: {e}"),
                Err(_) => tracing::debug!(voter = %addr, "report not delivered in time"),
            }
        }
    });
    futures_util::future::join_all(calls).await;
}
