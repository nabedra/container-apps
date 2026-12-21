//! Helpers of the fleet tests that read the placement history (`gap_volumes.rs`,
//! `v2_liveness_placement.rs`). Included with `#[path = "support/v2_usage.rs"] mod uh;` next to
//! `#[path = "support/v2_machines.rs"] mod mach;` (so `support/mod.rs` stays untouched).
//!
//! In-process clusters of real nodes over the fake Docker ([`fleet`], the `Fleet` of
//! `support/v2_machines.rs` with machines of exact sizes). The oracle for placement is the event
//! log ([`lives`]: `pod.scheduled` to `pod.stopped` per pod). Usage rows, price sheets and costs
//! are gone from NCA (1.2.3); usage is observed through the records of a `UsageWebhook`, with
//! `support/usage_receiver.rs`.

#![allow(dead_code)]

use crate::mach::{Fleet, Spec};
use crate::support::v2::*;
use crate::support::wait_until;
use nabedra_container_apps::types::ReserveRequest;
use serde_json::Value;
use std::collections::BTreeMap;
use std::time::Duration;

pub const MIB: u64 = 1 << 20;

// ───────────────────────────── the cluster ─────────────────────────────

/// What a usage cluster changes in its nodes' configuration.
#[derive(Clone, Debug, Default)]
pub struct Cfg {
    /// `usage_settle` of every node (default 1000 ms).
    pub settle_ms: Option<u64>,
    /// `usage_clock_offset_ms` of every node.
    pub offset_ms: Option<i64>,
    /// `usage_settle` of single nodes (index, ms), over `settle_ms`.
    pub node_settle_ms: Vec<(usize, u64)>,
    /// `snapshot_logs_since_last` of every node (a small value makes the log compact early).
    pub snapshot: Option<u64>,
    /// Nodes created and configured but neither joined nor injected: the test joins them.
    pub late: Vec<usize>,
    /// Every node gets the fake block devices of the volumes tests (one shared directory), so
    /// an external persistent volume or a shared one can be mounted without a device.
    pub fake_disks: bool,
    /// `volume_idle_detach` of every node, in seconds (a slot with no pod this long has its
    /// disk detached).
    pub idle_detach_s: Option<u64>,
    /// `reschedule_delay` of every node, in milliseconds (the harness uses 2 s; 60 s in production).
    pub reschedule_ms: Option<u64>,
}

/// A cluster of `specs.len()` nodes of exactly these sizes: the first `controllers` are
/// controllers (three make three voters), the rest workers. Takes lane `lane` (0..=5: test
/// ids 126-131).
pub async fn fleet(lane: usize, specs: Vec<Spec>, controllers: usize, cfg: Cfg) -> Fleet {
    assert!(
        lane < 6,
        "the usage tests own lanes 0..=5 (test ids 126-131)"
    );
    static FIRST: std::sync::Once = std::sync::Once::new();
    FIRST.call_once(|| crate::mach::set_first_id(126));
    let n = specs.len();
    let mut f = Fleet::empty(lane, n, true).await;
    let fake = f.c.tmp.path().join("fake-disks");
    for i in 0..n {
        let c = &mut f.c.nodes[i].cfg;
        if cfg.fake_disks {
            c.fake_block_devices = Some(fake.clone());
        }
        if let Some(s) = cfg.idle_detach_s {
            c.volume_idle_detach = Duration::from_secs(s);
        }
        c.usage_settle = Duration::from_millis(cfg.settle_ms.unwrap_or(1_000));
        if let Some(o) = cfg.offset_ms {
            c.usage_clock_offset_ms = o;
        }
        if let Some((_, ms)) = cfg.node_settle_ms.iter().find(|(k, _)| *k == i) {
            c.usage_settle = Duration::from_millis(*ms);
        }
        if let Some(s) = cfg.snapshot {
            c.snapshot_logs_since_last = s;
        }
        if let Some(ms) = cfg.reschedule_ms {
            c.reschedule_delay = Duration::from_millis(ms);
        }
    }
    f.init0(ReserveRequest::default()).await;
    for i in 1..controllers {
        if !cfg.late.contains(&i) {
            f.join_controller(i, ReserveRequest::default()).await;
        }
    }
    if controllers >= 3 && cfg.late.is_empty() {
        f.c.wait_voters(3).await;
    }
    for i in controllers..n {
        if !cfg.late.contains(&i) {
            f.join_worker(i, ReserveRequest::default()).await;
        }
    }
    for (i, s) in specs.iter().enumerate() {
        if !cfg.late.contains(&i) {
            f.inject(i, s).await;
        }
    }
    for (i, s) in specs.iter().enumerate() {
        if !cfg.late.contains(&i) {
            f.wait_applied(i, s).await;
        }
    }
    f
}

/// An app that becomes ready on the fake runtime (HTTP health path, default port).
pub fn uapp(id: &str, cpu: f64, mem_mib: u64, scale: u32) -> AppJson {
    app_json(id)
        .cpu(cpu)
        .memory(mem_mib * MIB)
        .scale(scale)
        .health("/h")
}

/// Pods of `app` with a machine, at least `n`, once they are.
pub async fn placed(api: &V2, app: &str, n: usize, secs: u64) -> Vec<Value> {
    wait_until(
        Duration::from_secs(secs),
        &format!("{n} pods of {app} placed on machines"),
        || async move {
            let r = api.get(&format!("/v2/apps/{}/pods", enc(app))).await;
            if r.status != 200 {
                return None;
            }
            // `apps.pods` also lists a pod that waits for a machine (`machine_id: null`, decision
            // 31): only the placed ones count.
            let pods: Vec<Value> = r
                .items()
                .into_iter()
                .filter(|p| p["machine_id"].is_string())
                .collect();
            (pods.len() >= n).then_some(pods)
        },
    )
    .await
}

// ───────────────────────────── the placement history ─────────────────────────────

/// One pod's life in the event log: placed (`pod.scheduled`), first `pod.ready`, `pod.stopped`.
#[derive(Clone, Debug)]
pub struct Life {
    pub pod: String,
    pub app: String,
    pub machine: String,
    pub placed: i64,
    pub ready: Option<i64>,
    pub stopped: Option<i64>,
}

impl Life {
    /// Milliseconds from placement to stop (to `end` while the pod has not stopped).
    pub fn span(&self, end: i64) -> i64 {
        self.stopped.unwrap_or(end) - self.placed
    }
}

/// Every pod life in the event log, in placement order.
pub async fn lives(api: &V2) -> Vec<Life> {
    let events = api
        .events_after(0, &["pod.scheduled", "pod.ready", "pod.stopped"])
        .await;
    let mut by: BTreeMap<String, Life> = BTreeMap::new();
    let mut order: Vec<String> = Vec::new();
    for e in events {
        let (Some(t), Some(pod), Some(ts)) = (
            e["type"].as_str(),
            e["data"]["pod_id"].as_str(),
            e["timestamp"].as_i64(),
        ) else {
            continue;
        };
        match t {
            "pod.scheduled" => {
                order.push(pod.to_string());
                by.insert(
                    pod.to_string(),
                    Life {
                        pod: pod.to_string(),
                        app: e["data"]["app_id"].as_str().unwrap_or("").to_string(),
                        machine: e["data"]["machine_id"].as_str().unwrap_or("").to_string(),
                        placed: ts,
                        ready: None,
                        stopped: None,
                    },
                );
            }
            "pod.ready" => {
                if let Some(l) = by.get_mut(pod) {
                    l.ready.get_or_insert(ts);
                }
            }
            "pod.stopped" => {
                if let Some(l) = by.get_mut(pod) {
                    l.stopped.get_or_insert(ts);
                }
            }
            _ => {}
        }
    }
    order.iter().filter_map(|p| by.remove(p)).collect()
}
