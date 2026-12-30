//! Helpers of the machines and scheduling tests. Included by the `v3` test files that need
//! them with `#[path = "support/machines.rs"] mod mach;` (so `support/mod.rs` stays
//! untouched).
//!
//! # Machine sizes
//!
//! Every in-process node measures the REAL host (16 cores, many GiB), so the tests that need a
//! machine of an exact size inject it: a node's measured facts live in its `local.db` under
//! `keys::FACTS` and its status reports send them to the cluster while they differ from the
//! committed record (`UpdateMachineFacts`, the path a restart with other numbers takes). A
//! [`Spec`] is such a size (CPU, memory, disk, architecture, zone, reservation). A node is
//! started with a reservation so large that its allocatable is zero ([`hidden`]) until its
//! [`Spec`] is injected, so no pod ever lands on the host-sized record in between.

#![allow(dead_code)]

use crate::support::cluster::{Cluster, NodeOpts, SHORT};
use crate::support::wait_until;
use nabedra_container_apps::cluster::keys;
use nabedra_container_apps::types::{FactsReport, MachineFacts, Reserve};
use serde_json::Value;
use std::sync::atomic::Ordering;

pub const MIB: u64 = 1 << 20;
pub const GIB: u64 = 1 << 30;

// ───────────────────────────── lanes ─────────────────────────────

static LANES: [tokio::sync::Mutex<()>; 8] = [const { tokio::sync::Mutex::const_new(()) }; 8];
/// At most this many clusters run at once (DECISIONS 23: a quiet machine).
static RUNNING: tokio::sync::Semaphore = tokio::sync::Semaphore::const_new(4);
/// The test id of lane 0 (lane `n` is `FIRST_ID + n`). Another test file with its own id range
/// (capacity.rs: 98-103) calls [`set_first_id`] once before it takes a lane.
static FIRST_ID: std::sync::atomic::AtomicU8 = std::sync::atomic::AtomicU8::new(66);

pub fn set_first_id(first: u8) {
    FIRST_ID.store(first, Ordering::Relaxed);
}

/// The right to run one cluster in one lane.
pub struct LaneGuard {
    _lane: tokio::sync::MutexGuard<'static, ()>,
    _slot: tokio::sync::SemaphorePermit<'static>,
}

/// Takes lane `n` (0..8) for the life of the returned guard; the test id is `66 + n`.
pub async fn lane(n: usize) -> (LaneGuard, u8) {
    let slot = RUNNING.acquire().await.expect("semaphore");
    let guard = LANES[n].lock().await;
    (
        LaneGuard {
            _lane: guard,
            _slot: slot,
        },
        FIRST_ID.load(Ordering::Relaxed) + n as u8,
    )
}

// ───────────────────────────── machine sizes ─────────────────────────────

/// A reservation so large that a machine holding it has no allocatable room.
pub fn hidden() -> Reserve {
    Reserve {
        cpu_milli: Some(1 << 40),
        memory_bytes: Some(1 << 60),
        disk_bytes: Some(1 << 60),
    }
}

/// The size a test gives a machine.
#[derive(Clone, Debug)]
pub struct Spec {
    pub cpu_milli: u64,
    pub memory: u64,
    pub disk: u64,
    pub arch: String,
    pub zone: Option<String>,
    pub reserve: Reserve,
}

impl Spec {
    /// Capacity equals allocatable (a zero reservation): `cpu` cores, `memory_mib` MiB,
    /// `disk_gib` GiB, `amd64`, no zone.
    pub fn exact(cpu: f64, memory_mib: u64, disk_gib: u64) -> Spec {
        Spec {
            cpu_milli: (cpu * 1000.0).round() as u64,
            memory: memory_mib * MIB,
            disk: disk_gib * GIB,
            arch: "amd64".into(),
            zone: None,
            reserve: Reserve {
                cpu_milli: Some(0),
                memory_bytes: Some(0),
                disk_bytes: Some(0),
            },
        }
    }
    /// A roomy machine: 8 cores, 16 GiB, 200 GiB.
    pub fn roomy() -> Spec {
        Spec::exact(8.0, 16 * 1024, 200)
    }
    pub fn arch(mut self, arch: &str) -> Spec {
        self.arch = arch.into();
        self
    }
    pub fn zone(mut self, zone: &str) -> Spec {
        self.zone = Some(zone.into());
        self
    }
    /// What the node reports about itself once injected.
    pub fn report(&self) -> FactsReport {
        FactsReport {
            facts: MachineFacts {
                cpu_milli: Some(self.cpu_milli),
                memory_bytes: Some(self.memory),
                disk_bytes: Some(self.disk),
                arch: Some(self.arch.clone()),
                cloud: None,
                zone: self.zone.clone(),
                instance_id: None,
                instance_type: None,
                sandboxes: None,
            },
            reserve: self.reserve.clone(),
        }
    }
}

// ───────────────────────────── JSON helpers ─────────────────────────────

/// A `Quantity` as (cpu millicores, memory bytes, disk bytes).
pub fn q(v: &Value) -> (i64, i64, i64) {
    (
        (v["cpu"].as_f64().unwrap_or_else(|| panic!("no cpu in {v}")) * 1000.0).round() as i64,
        v["memory"]
            .as_i64()
            .unwrap_or_else(|| panic!("no memory in {v}")),
        v["disk"]
            .as_i64()
            .unwrap_or_else(|| panic!("no disk in {v}")),
    )
}

/// The `resources` of a machine or a `ClusterResources` as
/// (capacity, allocatable, allocated, available).
pub fn four(r: &Value) -> [(i64, i64, i64); 4] {
    [
        q(&r["capacity"]),
        q(&r["allocatable"]),
        q(&r["allocated"]),
        q(&r["available"]),
    ]
}

// ───────────────────────────── the fleet ─────────────────────────────

/// A cluster of in-process nodes with an admin credential, living in one lane.
pub struct Fleet {
    pub c: Cluster,
    pub admin: String,
    /// Nodes `0..controllers` are controllers.
    pub controllers: usize,
    _lane: LaneGuard,
}

impl Fleet {
    /// `nodes` nodes created, none started. `hide`: start every node with [`hidden`].
    pub async fn empty(lane_no: usize, nodes: usize, hide: bool) -> Fleet {
        let (guard, id) = lane(lane_no).await;
        let mut c = Cluster::new(id).await;
        for _ in 0..nodes {
            let i = c.add_node(NodeOpts::default()).await;
            if hide {
                c.nodes[i].cfg.reserve = hidden();
            }
        }
        Fleet {
            c,
            admin: String::new(),
            controllers: 0,
            _lane: guard,
        }
    }

    // ── facts injection ──

    /// Waits until node `i` has written what it measured at its start.
    pub async fn wait_measured(&self, i: usize) {
        wait_until(
            SHORT,
            &format!("node {i} measured its facts"),
            || async move {
                let raw = self.c.nodes[i]
                    .node
                    .as_ref()?
                    .local
                    .get(keys::FACTS)
                    .ok()??;
                serde_json::from_slice::<FactsReport>(&raw).ok().map(|_| ())
            },
        )
        .await;
    }

    /// Makes node `i` report exactly `spec`.
    pub async fn inject(&self, i: usize, spec: &Spec) {
        self.wait_measured(i).await;
        let raw = serde_json::to_vec(&spec.report()).unwrap();
        self.c.nodes[i]
            .node
            .as_ref()
            .expect("node is up")
            .local
            .put(keys::FACTS, &raw)
            .expect("write facts");
    }
}
