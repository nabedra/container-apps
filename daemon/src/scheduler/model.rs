//! Owner: C. The desired workload, read from a [`ClusterSnapshot`] once per pass and shared
//! by the scheduler and the cluster reconciler. Plain lookups, no I/O.
//!
//! Spec names (`archive/design-review-2026-12-07:specs/allocation/Allocation.tla`): `desired`, `gen`, `Stateful`, `RowsOf`,
//! `RunningAt` (here: an active row whose committed status is `ready`), `NeedsAlloc`,
//! `InTransition`.

use crate::state::ClusterSnapshot;
use crate::types::*;
use std::collections::BTreeMap;

/// One pod at its committed generation.
pub(crate) struct PodModel<'a> {
    pub app: &'a str,
    pub pod: &'a Pod,
    pub generation: u64,
    /// The pod's placement, or its app's.
    pub placement: Placement,
    /// Mounts a persistent volume: updates in place, never reallocated automatically.
    pub stateful: bool,
    /// Desired replica count; 0 when the pod or its app is stopped.
    pub replicas: u32,
    pub request: Quantity,
}

pub(crate) struct Model<'a> {
    /// app -> pod -> model.
    pods: BTreeMap<&'a str, BTreeMap<&'a str, PodModel<'a>>>,
    /// Committed rows per instance, by generation.
    pub rows: BTreeMap<&'a InstanceId, Vec<&'a AllocationRecord>>,
    pub machines: BTreeMap<MachineId, &'a MachineRecord>,
    /// G14: instance -> the machine its local persistent volume's data lives on.
    homes: BTreeMap<&'a InstanceId, MachineId>,
}

/// Resolved requests of a pod: `requests` when given, else the simple form. A malformed size
/// counts as zero here; blueprint validation and `apply` reject it.
pub(crate) fn pod_request(pod: &Pod) -> Quantity {
    let Some(res) = &pod.resources else {
        return Quantity::default();
    };
    let cpu = res
        .requests
        .as_ref()
        .and_then(|request| request.cpu)
        .or(res.cpu);
    let (memory, disk, gpu) = match &res.requests {
        Some(c) => (c.memory.as_deref(), c.disk.as_deref(), c.gpu),
        None => (res.memory.as_deref(), res.disk.as_deref(), res.gpu),
    };
    Quantity {
        cpu_milli: cpu.map(cpu_request_milli).unwrap_or(0),
        memory_bytes: memory.and_then(|s| parse_bytes(s).ok()).unwrap_or(0),
        disk_bytes: disk.and_then(|s| parse_bytes(s).ok()).unwrap_or(0),
        gpu,
    }
}

impl<'a> Model<'a> {
    pub fn build(snap: &'a ClusterSnapshot) -> Model<'a> {
        let apps: BTreeMap<&str, &App> = snap.apps.iter().map(|a| (a.name.as_str(), a)).collect();
        let volumes: BTreeMap<(&str, &str), &Volume> = snap
            .volumes
            .iter()
            .map(|(app, v)| ((app.as_str(), v.name.as_str()), v))
            .collect();
        let mut pods = BTreeMap::new();
        for (app_name, pod, generation) in &snap.pods {
            let app = apps.get(app_name.as_str()).copied();
            let placement = pod
                .placement
                .clone()
                .or_else(|| app.map(|a| a.placement.clone()))
                .unwrap_or_default();
            let stateful = pod.mounts.iter().any(|m| {
                volumes
                    .get(&(app_name.as_str(), m.volume.as_str()))
                    .is_some_and(|v| v.is_persistent())
            });
            let stopped = pod.stopped || app.is_some_and(|a| a.stopped);
            let by_name: &mut BTreeMap<&str, PodModel<'_>> =
                pods.entry(app_name.as_str()).or_default();
            by_name.insert(
                pod.name.as_str(),
                PodModel {
                    app: app_name.as_str(),
                    pod,
                    generation: *generation,
                    placement,
                    stateful,
                    replicas: if stopped { 0 } else { pod.replicas },
                    request: pod_request(pod),
                },
            );
        }
        let mut rows: BTreeMap<&InstanceId, Vec<&AllocationRecord>> = BTreeMap::new();
        for r in &snap.allocations {
            rows.entry(&r.instance).or_default().push(r);
        }
        for list in rows.values_mut() {
            list.sort_by_key(|r| r.generation);
        }
        let machines = snap.machines.iter().map(|m| (m.id, m)).collect();
        let homes = snap.volume_homes.iter().map(|(i, m)| (i, *m)).collect();
        Model {
            pods,
            rows,
            machines,
            homes,
        }
    }

    /// G14: the machine an instance must be placed on, if its volume data lives on one.
    pub fn home(&self, i: &InstanceId) -> Option<MachineId> {
        self.homes.get(i).copied()
    }

    pub fn pod(&self, app: &str, pod: &str) -> Option<&PodModel<'a>> {
        self.pods.get(app).and_then(|m| m.get(pod))
    }

    /// Every pod, by app then name.
    pub fn all_pods(&self) -> impl Iterator<Item = &PodModel<'a>> {
        self.pods.values().flat_map(|m| m.values())
    }

    pub fn pod_of(&self, i: &InstanceId) -> Option<&PodModel<'a>> {
        self.pod(&i.app, &i.pod)
    }

    pub fn rows_of(&self, i: &InstanceId) -> &[&'a AllocationRecord] {
        self.rows.get(i).map(Vec::as_slice).unwrap_or(&[])
    }

    /// `desired[i]`: the pod exists, is not stopped, and the ordinal is below `replicas`.
    pub fn desired(&self, i: &InstanceId) -> bool {
        self.pod_of(i).is_some_and(|p| i.ordinal < p.replicas)
    }

    /// `RunningAt(i, g)`: an active row at `g` whose committed status is ready.
    pub fn ready_at(&self, i: &InstanceId, g: u64) -> bool {
        self.rows_of(i).iter().any(|r| {
            r.generation == g
                && r.state == AllocationState::Active
                && r.status == CommittedStatus::Ready
        })
    }

    /// `InTransition(j)`: desired, its current generation not ready, and no active row at an
    /// older generation (its old copy is stopping or gone, the new one not ready yet).
    pub fn in_transition(&self, j: &InstanceId) -> bool {
        let Some(p) = self.pod_of(j) else {
            return false;
        };
        j.ordinal < p.replicas
            && !self.ready_at(j, p.generation)
            && !self
                .rows_of(j)
                .iter()
                .any(|r| r.generation < p.generation && r.state == AllocationState::Active)
    }

    /// Some instance of the pod holds rows at two generations (a surge in progress).
    pub fn surging(&self, app: &str, pod: &str) -> bool {
        self.rows
            .range::<InstanceId, _>(
                InstanceId::new(app, pod, 0)..=InstanceId::new(app, pod, u32::MAX),
            )
            .any(|(_, rows)| rows.len() > 1)
    }

    /// `NeedsAlloc(i)` without the surge gate: desired, no row at the current generation, and
    /// for a stateful pod no row at all (in place: the old copy must be gone first).
    pub fn needs_alloc_ignoring_surge(&self, i: &InstanceId) -> bool {
        let Some(p) = self.pod_of(i) else {
            return false;
        };
        if i.ordinal >= p.replicas {
            return false;
        }
        let rows = self.rows_of(i);
        if rows.iter().any(|r| r.generation == p.generation) {
            return false;
        }
        !(p.stateful && !rows.is_empty())
    }

    /// `depends_on`: every desired instance of every dependency pod (same app) has a ready
    /// row. A dependency that does not exist is never ready.
    pub fn deps_ready(&self, p: &PodModel<'_>) -> bool {
        p.pod
            .depends_on
            .iter()
            .all(|dep| match self.pod(p.app, dep) {
                None => false,
                Some(d) => (0..d.replicas).all(|n| {
                    let j = InstanceId::new(d.app, dep.as_str(), n);
                    self.rows_of(&j).iter().any(|r| {
                        r.state == AllocationState::Active && r.status == CommittedStatus::Ready
                    })
                }),
            })
    }
}
