//! (1.2.6) Tells every controller what this machine's ingress counts in the trials of new versions
//! ([`crate::ingress`]). The leader makes a verdict final; the others keep it for the next leader.
//! The ingress has turned back long before, by itself.

use super::MachineContext;
use crate::types::*;
use std::time::Duration;

/// Counts without a verdict are not sent more often than this.
const SPACING: Duration = Duration::from_millis(250);

pub(super) async fn run(ctx: MachineContext, mut shutdown: tokio::sync::watch::Receiver<bool>) {
    let Some(mut trials) = ctx.proxy.trials() else {
        return;
    };
    let mut failed = 0;
    loop {
        tokio::select! {
            changed = trials.changed() => if changed.is_err() { return },
            _ = shutdown.changed() => return,
        }
        if *ctx.gone.borrow() {
            return;
        }
        let mut counts = trials.borrow_and_update().clone();
        if ctx.proxy.caddy() {
            for c in &mut counts {
                c.complete = None;
            }
        }
        if counts.is_empty() {
            continue;
        }
        let verdicts = counts.iter().filter(|c| c.failed).count();
        let report = StatusReport {
            trials: counts,
            ..StatusReport::of(ctx.me)
        };
        // A controller that does not answer holds up nobody.
        let told = tokio::spawn({
            let ctx = ctx.clone();
            async move { super::route_activity::tell_voters(&ctx, &report).await }
        });
        if verdicts <= failed {
            let _ = tokio::time::timeout(SPACING, told).await;
            tokio::time::sleep(SPACING).await;
        }
        failed = verdicts;
    }
}
