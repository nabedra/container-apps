//! Owner: TA. Plan: Tests ("Only Docker, host networking and Caddy are replaced by behavioural
//! fakes in `daemon/tests/support/`").
//!
//! Shared by T1–T7. Each test file does `mod support;` and uses what it needs.
//! - [`fakes`]: `FakeRuntime` (Docker), `FakeNet` (bridge, overlay, nftables), `FakeProxy`
//!   (Caddy), all recording every call into one shared [`fakes::FakeWorld`].
//! - [`cluster`]: N real `Node`s in one process over loopback, each behind a harness proxy
//!   so a node can be partitioned; init, join, kill, restart.
//! - [`api`]: the admin API calls the tests make, in one place (request shapes the plan's
//!   Contracts leave open are fixed here and nowhere else).
//! - [`v2`]: the 1.1.0 `/v2` client (raw and typed calls, credentials, shared helpers), see its
//!   module docs. Not glob re-exported: `use support::v2::*;`.
//! - [`invariants`]: checkers named exactly as the spec properties, reading committed state
//!   through the admin API.
//! - [`wait_until`]: polling with a deadline and a message, never a fixed sleep.

#![allow(dead_code, non_snake_case, unused_imports, clippy::all)]

pub mod api;
pub mod backup_file;
pub mod cluster;
pub mod db;
pub mod fakes;
pub mod invariants;
pub mod rng;
pub mod v2;
pub mod v2_auth;
pub mod v2_deploy;
pub mod v2_secrets_events;
pub mod v3;

pub use api::*;
pub use cluster::*;
pub use fakes::*;
pub use invariants::*;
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
/// layer of [`v2_secrets_events::capture_logs`] (off until a test switches it on). It is the
/// capture layer's home because a process can set its global subscriber only once: whichever
/// test starts a cluster first decides, and a capture installed by the test that needs it would
/// be silently dropped when another test got there first.
pub fn init_tracing() {
    use std::sync::Once;
    static ONCE: Once = Once::new();
    ONCE.call_once(v2_secrets_events::install_subscriber);
}

/// A small app: `pods` = (name, image, replicas, cpu cores, memory).
pub fn app(
    name: &str,
    pods: &[(&str, &str, u32, f64, &str)],
) -> nabedra_container_apps::types::App {
    use nabedra_container_apps::types::*;
    App {
        name: name.into(),
        pods: pods
            .iter()
            .map(|(p, image, replicas, cpu, mem)| Pod {
                name: (*p).into(),
                image: (*image).into(),
                replicas: *replicas,
                resources: Some(Resources {
                    cpu: Some(*cpu),
                    memory: Some((*mem).into()),
                    ..Default::default()
                }),
                ..Default::default()
            })
            .collect(),
        ..Default::default()
    }
}

/// The one place tests build an `InstanceReport` by hand.
///
/// `allocated_at` names the allocation (log index of its `Allocate` entry).
pub fn instance_report(
    instance: &nabedra_container_apps::types::InstanceId,
    generation: u64,
    allocated_at: u64,
    status: nabedra_container_apps::types::InstanceStatus,
    removed: bool,
) -> nabedra_container_apps::types::InstanceReport {
    nabedra_container_apps::types::InstanceReport {
        instance: instance.clone(),
        generation,
        allocated_at,
        status,
        message: Some("test report".into()),
        removed,
        usage: None,
    }
}

/// A status report from `machine` carrying `instances`.
pub fn status_report(
    machine: nabedra_container_apps::types::MachineId,
    instances: Vec<nabedra_container_apps::types::InstanceReport>,
) -> nabedra_container_apps::types::StatusReport {
    nabedra_container_apps::types::StatusReport {
        machine,
        resync: false,
        instances,
        machine_usage: None,
        usage: Vec::new(),
        facts: None,
        scraped: Vec::new(),
        route_activity: Vec::new(),
    }
}

/// Asserts an invariant checker result, naming the property.
#[track_caller]
pub fn hold(name: &str, r: Result<(), String>) {
    if let Err(e) = r {
        panic!("{name} violated: {e}");
    }
}
