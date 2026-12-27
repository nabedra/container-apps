//! (1.2.2) Route activity of an ingress machine, the input of the sleep rule
//! (`scaling::sleep`).
//!
//! Report open requests and the latest activity per app across every serving and
//! draining process. During an upgrade, domain activity still supplies sleep times.

use super::MachineContext;
use crate::ingress::protocol::Activity;
use crate::types::*;
use std::collections::{BTreeMap, HashMap};

#[derive(Default)]
struct Tracker {
    /// App -> last request seen.
    last_request: HashMap<String, Millis>,
}

impl Tracker {
    /// Keep the newest activity across process restarts and route changes.
    fn report(
        &mut self,
        routes: &[ResolvedRoute],
        now: Millis,
        counted: &BTreeMap<String, Activity>,
        by_app: bool,
    ) -> Vec<(String, Millis)> {
        let mut out: BTreeMap<String, Millis> = BTreeMap::new();
        for r in routes.iter().filter(|r| !r.domain.is_empty()) {
            let key = if by_app { &r.app } else { &r.domain };
            let one = counted.get(key);
            if by_app && one.is_none() {
                continue;
            }
            let last = out
                .entry(r.app.clone())
                .or_insert_with(|| self.last_request.get(&r.app).copied().unwrap_or(0));
            if let Some(one) = one {
                if one.open > 0 {
                    *last = (*last).max(now);
                } else if let Some(idle) = one.idle_ms {
                    let idle = i64::try_from(idle).unwrap_or(i64::MAX);
                    *last = (*last).max(now.saturating_sub(idle));
                }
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
        let activity = match ctx.proxy.app_activity().await {
            Ok(Some(apps)) => Ok((apps, true)),
            Ok(None) => ctx.proxy.activity().await.map(|domains| (domains, false)),
            Err(e) => Err(e),
        };
        let now = now_ms();
        let mut requests = RequestCounts {
            at: now,
            ..Default::default()
        };
        let route_activity = match activity {
            Ok((counted, by_app)) => {
                let times = tracker.report(&routes, now, &counted, by_app);
                if by_app {
                    requests.open = counted
                        .into_iter()
                        .map(|(app, one)| (app, one.open))
                        .collect();
                }
                times
            }
            Err(e) => {
                tracing::debug!(error = %e, "the ingress does not say what it counted; no route activity reported");
                // Invalidate the previous sample immediately. An empty snapshot
                // has no explicit zero for any app.
                Vec::new()
            }
        };
        let report = StatusReport {
            route_activity,
            requests: Some(requests),
            ..StatusReport::of(ctx.me)
        };
        tell_voters(&ctx, &report).await;
    }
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
