//! (1.2.5) Has the machine look at its containers and at the pods' network the moment the runtime
//! says that one of them went, not at the next periodic look. That one stays, for what happens
//! while the runtime cannot be followed.

use std::time::Duration;
use tokio::time::Instant;

/// The first event is looked at at once, those of the next moment together.
const GAP: Duration = Duration::from_millis(100);
/// The waits before a runtime that went away is followed again: the first, doubled up to the last.
const RETRY: (Duration, Duration) = (Duration::from_millis(100), Duration::from_secs(5));

pub(super) async fn run(
    ctx: super::MachineContext,
    mut shutdown: tokio::sync::watch::Receiver<bool>,
) {
    let news = tokio::sync::Notify::new();
    let follow = async {
        let mut wait = RETRY.0;
        loop {
            let began = Instant::now();
            let end = ctx.runtime.follow(&news).await;
            tracing::debug!("the runtime's events ended: {end:?}");
            let followed = began.elapsed() > RETRY.1;
            if followed || end.is_ok() {
                // It stops, and its containers next. A look at them now would wait for its return.
                ctx.ended.send_if_modified(|times| {
                    *times += 1;
                    false
                });
            }
            if followed {
                wait = RETRY.0;
            }
            tokio::time::sleep(wait).await;
            wait = (wait * 2).min(RETRY.1);
        }
    };
    let pass_on = async {
        loop {
            news.notified().await;
            ctx.ended.send_modify(|_| ());
            tokio::time::sleep(GAP).await;
        }
    };
    tokio::select! {
        () = follow => {}
        () = pass_on => {}
        _ = shutdown.changed() => {}
    }
}
