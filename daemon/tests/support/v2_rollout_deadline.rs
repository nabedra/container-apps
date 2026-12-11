//! Helpers of `v2_rollout_deadline.rs` (FT-202, the 10-minute path of a rollout on the real
//! clock). A trimmed copy of the few parts of `support/v2_runtime.rs` the test needs: that
//! module limits the clusters that run at once to four (a mutex and a semaphore it keeps for its
//! two files) and the deadline test runs five clusters at the same time for eleven minutes, so it
//! cannot take its lanes. Included with `#[path = "support/v2_rollout_deadline.rs"] mod rd;`.
//!
//! The clusters are three controllers each (they take pods), over the fake Docker; the daemon's
//! timings are the production ones. Every cluster has a test id of its own (74 to 78: the
//! address range `127.<id>.x.y`; the port of a cluster is chosen at random among free ones, so
//! two test processes using the same ids do not collide).

#![allow(dead_code)]

use crate::support::cluster::{Cluster, NodeOpts};
use crate::support::fakes::{FakeHealth, Op};
use crate::support::v2::*;
use serde_json::Value;
use std::time::Duration;

pub const MIB: u64 = 1 << 20;

/// An app of `image` (`repo/name:tag`) with a `health` path `/h` (a probe answers per
/// `probe=ready|live`), a small pod and `scale` pods (as `support/v2_runtime.rs::svc`).
pub fn svc(id: &str, image: &str, scale: u32) -> AppJson {
    app_json(id)
        .image(image)
        .scale(scale)
        .cpu(0.05)
        .memory(32 * MIB)
        .health("/h")
}

/// A cluster of three controllers (three voters) with an admin credential.
pub struct Rt {
    pub c: Cluster,
    pub admin: String,
}

impl Rt {
    pub async fn start(test_id: u8) -> Rt {
        let mut c = Cluster::new(test_id).await;
        for _ in 0..3 {
            c.add_node(NodeOpts::default()).await;
        }
        c.init(0).await;
        for i in 1..3 {
            c.join(i).await;
        }
        c.wait_voters(3).await;
        let admin = admin_credential(&c);
        Rt { c, admin }
    }

    pub async fn shutdown(mut self) {
        self.c.shutdown_all().await;
    }

    /// Client of the first controller that is up.
    pub fn api(&self) -> V2 {
        for i in 0..3 {
            if self.c.nodes[i].up() {
                return V2::node_tls(&self.c, i, Some(&self.admin));
            }
        }
        panic!("no controller is up");
    }

    /// The digest the registry gives `image` (`repo/name:tag`) once normalized: set health or
    /// failures against it BEFORE deploying that image.
    pub fn digest(&self, image: &str) -> String {
        self.c.world.resolve(&format!("docker.io/{image}"))
    }

    /// Running containers of `app` in the fake Docker.
    pub fn ctrs(&self, app: &str) -> Vec<Ctr> {
        ctrs_in(&self.c, app)
    }

    /// How many times the runtime was asked to stop one of these containers.
    pub fn stops_of(&self, container_ids: &[String]) -> usize {
        stops_in(&self.c, container_ids)
    }

    /// Makes the probes of every container whose image or alloc label contains `pattern`
    /// answer `ready` and `live` as given.
    pub fn health(&self, pattern: &str, ready: bool, live: bool) {
        self.c.world.set_health(pattern, FakeHealth { ready, live });
    }
}

/// Running containers of `app` in the fake Docker of any cluster (`Rt::ctrs` for a fleet of the
/// shared machine helpers).
pub fn ctrs_in(c: &Cluster, app: &str) -> Vec<Ctr> {
    c.world
        .running_of(&format!("{app}/"))
        .into_iter()
        .map(|c| Ctr {
            id: c.id.clone(),
            alloc: c.alloc().unwrap_or_default(),
            generation: c.generation().unwrap_or(0),
        })
        .collect()
}

/// How many times the runtime of any cluster was asked to stop one of these containers.
pub fn stops_in(c: &Cluster, container_ids: &[String]) -> usize {
    c.world
        .calls()
        .iter()
        .filter(|c| {
            c.op == Op::Stop
                && c.container
                    .as_ref()
                    .is_some_and(|id| container_ids.contains(id))
        })
        .count()
}

/// One running container of the fake Docker.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Ctr {
    pub id: String,
    /// `<app>/main/<slot>`.
    pub alloc: String,
    pub generation: u64,
}

pub fn secs_(n: u64) -> Duration {
    Duration::from_secs(n)
}

/// `id status ready gen` of every pod, for messages.
pub fn summary(pods: &[Value]) -> String {
    pods.iter()
        .map(|p| {
            format!(
                "[{} {} ready={} gen={} msg={}]",
                p["id"], p["status"], p["ready"], p["generation"], p["message"]
            )
        })
        .collect::<Vec<_>>()
        .join(" ")
}

/// The generation of an app status.
pub fn generation_of(status: &Value) -> u64 {
    status["generation"].as_u64().unwrap_or(0)
}

/// The history of an app (`GET /v2/apps/{id}/history`, newest first).
pub async fn history(api: &V2, app: &str) -> Vec<Value> {
    api.list_all(&format!("/v2/apps/{app}/history"), &[]).await
}
