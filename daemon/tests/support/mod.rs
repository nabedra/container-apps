//! Shared by the integration tests. Each test file does `mod support;` and uses what it needs.
//! - [`fakes`]: `FakeRuntime` (Docker), `FakeNet` (bridge, overlay, nftables), `FakeProxy`
//!   (ingress), all recording every call into one shared [`fakes::FakeWorld`].
//! - [`cluster`]: N real `Node`s in one process over loopback, each behind a harness proxy
//!   so a node can be partitioned; add, start, kill, join.
//! - [`api`]: the admin API transport the tests call through (`Admin`).
//! - [`http_client`]: the HTTP client the v3 tests use (raw and typed calls, credentials), see its
//!   module docs. Not glob re-exported: `use support::http_client::*;`.
//! - [`v3`]: cluster start-up and credentials on the v3 API.
//! - [`wait_until`]: polling with a deadline and a message, never a fixed sleep.

#![allow(dead_code, non_snake_case, unused_imports, clippy::all)]

pub mod api;
pub mod auth;
pub mod backup_file;
pub mod cluster;
pub mod db;
pub mod fakes;
pub mod http_client;
pub mod rng;
pub mod secrets_events;
pub mod v3;

pub use api::*;
pub use cluster::*;
pub use fakes::*;
pub use rng::Rng;

use std::future::Future;
use std::time::{Duration, Instant};

/// Polls `cond` every 50 ms until it returns `Some`, or panics after `deadline` with `what`.
pub async fn wait_until<T, F, Fut>(deadline: Duration, what: &str, mut cond: F) -> T
where
    F: FnMut() -> Fut,
    Fut: Future<Output = Option<T>>,
{
    let start = Instant::now();
    loop {
        if let Some(v) = cond().await {
            return v;
        }
        if start.elapsed() > deadline {
            panic!("timed out after {deadline:?} waiting for: {what}");
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
}

/// Like [`wait_until`] for a boolean condition.
pub async fn wait_for<F, Fut>(deadline: Duration, what: &str, mut cond: F)
where
    F: FnMut() -> Fut,
    Fut: Future<Output = bool>,
{
    wait_until(deadline, what, || {
        let f = cond();
        async move { if f.await { Some(()) } else { None } }
    })
    .await
}

/// Installs the process's one `tracing` subscriber, once (RUST_LOG-free): warnings and errors to
/// the test output, so a failing test shows the daemon's own complaints, and the log capture
/// layer of [`secrets_events::capture_logs`] (off until a test switches it on). It is the
/// capture layer's home because a process can set its global subscriber only once: whichever
/// test starts a cluster first decides, and a capture installed by the test that needs it would
/// be silently dropped when another test got there first.
pub fn init_tracing() {
    use std::sync::Once;
    static ONCE: Once = Once::new();
    ONCE.call_once(secrets_events::install_subscriber);
}
