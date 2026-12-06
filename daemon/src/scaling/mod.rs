//! Owner: C. Plan: Scope (should-ship: pod autoscaling, machine autoscaling requests),
//! SDK reference (scaling), Tests T5 (square-wave autoscaler).
//!
//! I/O-free: the pod autoscaler (inside `min_replicas..max_replicas`, at most one change
//! per cooldown) and the capacity pass (`capacity.requested` / `available` / `failed`
//! events for `MachineAutoscaling`). Usage arrives with status reports and custom metrics
//! with `pod.metrics_push`; both are leader memory in [`Metrics`].

use crate::leader::{LeaderContext, LeaderTask};
use crate::state::ClusterSnapshot;
use crate::types::*;
use std::collections::BTreeMap;

/// Recent usage per instance and custom metric values per pod (leader memory).
#[derive(Debug, Default)]
pub struct Metrics {
    pub usage: BTreeMap<InstanceId, Usage>,
    /// (app, pod, metric) -> (value, at).
    pub custom: BTreeMap<(String, String, String), (f64, Millis)>,
}

/// Autoscaler memory: last change per pod.
#[derive(Debug, Default)]
pub struct AutoscaleMemory {
    pub last_change: BTreeMap<(String, String), Millis>,
}

/// `PutResource` commands that change `replicas`.
pub fn autoscale(
    snap: &ClusterSnapshot,
    metrics: &Metrics,
    memory: &mut AutoscaleMemory,
    now: Millis,
) -> Vec<Command> {
    todo!("C")
}

/// Capacity events for machine autoscaling groups.
pub fn capacity_pass(snap: &ClusterSnapshot, now: Millis) -> Vec<Command> {
    todo!("C")
}

pub struct AutoscaleTask;
pub struct CapacityTask;
