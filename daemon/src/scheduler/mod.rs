//! Owner: C. Plan: Architecture ("Scheduling"), Protocol rules ("Machine state"), Tests T3.
//!
//! I/O-free scheduler: from a [`ClusterSnapshot`] and a clock, the `Allocate` commands for
//! pending instances. Filter by hard constraints (eligibility, cells, selector, isolation,
//! distinct machines), filter by allocatable capacity (CPU, memory, disk, pod addresses),
//! score by strategy (pack or spread). No eligible machine: the instance stays pending and
//! one `capacity.required` event is emitted (once per instance until it is placed).
//! `apply(Allocate)` re-checks everything, so a stale decision is rejected, never committed.

use crate::leader::{LeaderContext, LeaderTask};
use crate::state::ClusterSnapshot;
use crate::types::*;

/// The digest each pending instance will run, resolved by the leader before scheduling
/// (tag to digest via the registry). Keyed by (app, pod, generation).
pub type DigestMap = std::collections::BTreeMap<(String, String, u64), ImageDigest>;

/// Allocations to propose, plus `AppendEvent` commands for `capacity.required` and
/// `pod.scheduled`. `already_reported` holds instances whose `capacity.required` was emitted
/// this term (leader memory).
pub fn schedule(
    snap: &ClusterSnapshot,
    digests: &DigestMap,
    already_reported: &mut std::collections::BTreeSet<InstanceId>,
    now: Millis,
) -> Vec<Command> {
    todo!("C")
}

/// Instances that should exist (desired) but have no allocation.
pub fn pending(snap: &ClusterSnapshot) -> Vec<InstanceId> {
    todo!("C")
}

/// Leader task wrapping [`schedule`]; resolves digests through the leader's runtime-free
/// registry client.
pub struct SchedulerTask;
