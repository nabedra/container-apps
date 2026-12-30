//! Owner: P7 (volumes). The leader's [`VolumeTask`]: decides create, attach, detach, resize
//! and delete of `provisioned_volume` rows and proposes `VolumeRequest` (change-map 2.7).
//!
//! Every decision is checked again by `apply` against committed state (a stale one is
//! ignored), so the task may decide from a snapshot that is a moment old. Its memory (when a
//! disk went idle, when a machine was first seen unreachable) is leader memory: a new leader
//! starts the clocks again, which only delays a detach.
//!
//! Timings (`NodeConfig`): an unanswered request is sent again every `volume_repeat`
//! (10 min); a disk whose slot has no pod on its machine is detached after
//! `volume_idle_detach` (5 min), at once when the slot's pod runs on another machine or its
//! machine drains; a disk on a machine unreachable for `volume_force_detach` (5 min) is
//! detached with `force` (the fence).

use crate::Result;
use crate::leader::{LeaderContext, LeaderTask};
use crate::state::ClusterSnapshot;
use crate::state::volumes::{self as rows, MAIN_POD, RequestPayload, VolumeRow};
use crate::types::*;
use std::collections::{BTreeMap, BTreeSet};
use std::time::Duration;

/// The task's leader memory.
#[derive(Default)]
pub struct VolumeTask {
    /// volume_id -> when its disk was first seen with no pod of its slot on its machine.
    idle_since: BTreeMap<String, Millis>,
    /// machine -> when it was first seen unreachable (committed `reachable = false`).
    unreachable_since: BTreeMap<MachineId, Millis>,
}

/// The timings of one pass.
#[derive(Clone, Copy, Debug)]
pub(crate) struct Timings {
    pub repeat_ms: Millis,
    pub idle_detach_ms: Millis,
    pub force_detach_ms: Millis,
}

impl Timings {
    pub fn of(cfg: &crate::NodeConfig) -> Timings {
        let ms = |d: Duration| Millis::try_from(d.as_millis()).unwrap_or(Millis::MAX);
        Timings {
            repeat_ms: ms(cfg.volume_repeat),
            idle_detach_ms: ms(cfg.volume_idle_detach),
            force_detach_ms: ms(cfg.volume_force_detach),
        }
    }
}

/// A new volume id: `v-` + 16 random hex digits.
pub fn new_volume_id() -> String {
    let mut random = [0u8; 8];
    if aws_lc_rs::rand::SecureRandom::fill(&aws_lc_rs::rand::SystemRandom::new(), &mut random)
        .is_err()
    {
        random.copy_from_slice(&uuid::Uuid::new_v4().as_bytes()[8..]);
    }
    format!("v-{}", hex::encode(random))
}

fn command(volume_id: &str, op: VolumeOp, payload: RequestPayload) -> Command {
    Command::VolumeRequest {
        volume_id: volume_id.to_string(),
        op,
        payload: serde_json::to_value(payload).unwrap_or_default(),
    }
}

/// One pass: the requests to propose. Pure apart from `task`'s clocks.
pub(crate) fn plan(
    task: &mut VolumeTask,
    snap: &ClusterSnapshot,
    rows: &[VolumeRow],
    t: Timings,
    now: Millis,
) -> Vec<Command> {
    let machines: BTreeMap<MachineId, &MachineRecord> =
        snap.machines.iter().map(|m| (m.id, m)).collect();
    // Machine clocks.
    task.unreachable_since
        .retain(|m, _| machines.get(m).is_some_and(|r| !r.reachable));
    for m in machines.values().filter(|m| !m.reachable) {
        task.unreachable_since.entry(m.id).or_insert(now);
    }
    let lost_long = |m: MachineId| match machines.get(&m) {
        None => true,
        // A zone partition is not evidence that the disk's writer has stopped.
        // Keep ownership until contact is restored or the machine is fenced.
        Some(r) if r.reachable || snap.zones.enabled() => false,
        Some(_) => task
            .unreachable_since
            .get(&m)
            .is_some_and(|s| now.saturating_sub(*s) >= t.force_detach_ms),
    };
    let lost_now = |m: MachineId| machines.get(&m).is_none_or(|r| !r.reachable);
    // Allocations of the slots that own disks (main pod), by instance.
    let mut allocs: BTreeMap<&InstanceId, Vec<&AllocationRecord>> = BTreeMap::new();
    let mut apps_running: BTreeSet<&str> = BTreeSet::new();
    for a in &snap.allocations {
        apps_running.insert(a.instance.app.as_str());
        if a.instance.pod == MAIN_POD {
            allocs.entry(&a.instance).or_default().push(a);
        }
    }
    // Whether the version of pod `a` mounts the volume `name`. One that does not, the next version
    // or one that failed and stays for its logs, neither holds the volume nor needs it: else the
    // disk would wait for that pod for ever, or go to the wrong machine.
    let mounts = |a: &AllocationRecord, name: &str| snap.mounts(a, name).unwrap_or(true);
    let active_on = |i: &InstanceId, name: &str| -> Option<MachineId> {
        allocs.get(i).and_then(|v| {
            v.iter()
                .filter(|a| a.state == AllocationState::Active && mounts(a, name))
                .max_by_key(|a| a.generation)
                .map(|a| a.machine)
        })
    };
    // Whether a pod of slot `i` that may mount its volume `name` is still on `m` (running or being
    // stopped): the disk is detached only once it is gone (plan `cluster/app/volumes.md`,
    // "after the slot's pod has stopped and the daemon has unmounted the disk").
    let any_on = |i: &InstanceId, m: MachineId, name: &str| -> bool {
        allocs
            .get(i)
            .is_some_and(|v| v.iter().any(|a| a.machine == m && mounts(a, name)))
    };
    let declared_size = |app: &str, name: &str| -> Option<u64> {
        snap.volumes
            .iter()
            .find(|(a, v)| a == app && v.name == name)
            .and_then(|(_, v)| v.size.as_deref())
            .and_then(|s| parse_bytes(s).ok())
    };
    let mut out = Vec::new();

    // New rows: a persistent external slot whose pod got a machine, a shared export whose
    // app runs pods.
    let have: BTreeSet<(&str, &str, Option<u32>)> = rows
        .iter()
        .map(|r| (r.app.as_str(), r.name.as_str(), r.slot))
        .collect();
    for (app, v) in &snap.volumes {
        if app.is_empty() {
            continue;
        }
        match (v.kind, v.driver.name.as_str()) {
            (VolumeType::Persistent, "external") => {
                let main = |(_, p, _): &&(String, Pod, u64)| p.name == MAIN_POD;
                let Some((_, pod, generation)) = snap.pods.range(|(a, ..)| a.cmp(app)).find(main)
                else {
                    continue;
                };
                // The version before has the slots of the wanted one while it has its own.
                let before = snap.versions_of(app, MAIN_POD).and_then(|v| {
                    v.new_pods(*generation, pod.replicas)?;
                    v.before.as_deref()
                });
                // (1.3.1) So has the one that a slot goes back to.
                let mut slots = snap.disk_slots_of(app, MAIN_POD).into_values();
                let backs = slots.any(|s| {
                    let template = s.template.as_ref();
                    template.is_some_and(|t| t.pod.mounts_volume(&v.name))
                });
                if !pod.mounts_volume(&v.name)
                    && !before.is_some_and(|b| b.pod.mounts_volume(&v.name))
                    && !backs
                {
                    continue;
                }
                let stopped = snap.apps.iter().any(|a| a.name == *app && a.stopped);
                let desired = if stopped { 0 } else { pod.replicas };
                // Every desired slot gets its row (`pending` until its pod has a machine, so
                // the status names it), and every slot that runs a pod.
                let slots: BTreeSet<u32> = (0..desired)
                    .chain(allocs.keys().filter(|i| i.app == *app).map(|i| i.ordinal))
                    .collect();
                for slot in slots {
                    if have.contains(&(app.as_str(), v.name.as_str(), Some(slot))) {
                        continue;
                    }
                    let instance = InstanceId::new(app, MAIN_POD, slot);
                    out.push(command(
                        &new_volume_id(),
                        VolumeOp::Create,
                        RequestPayload {
                            app: Some(app.clone()),
                            name: Some(v.name.clone()),
                            slot: Some(slot),
                            machine: active_on(&instance, &v.name),
                            ..Default::default()
                        },
                    ));
                }
            }
            (VolumeType::Shared, "nfs") => {
                if have.contains(&(app.as_str(), v.name.as_str(), None))
                    || !apps_running.contains(app.as_str())
                {
                    continue;
                }
                out.push(command(
                    &new_volume_id(),
                    VolumeOp::Create,
                    RequestPayload {
                        app: Some(app.clone()),
                        name: Some(v.name.clone()),
                        ..Default::default()
                    },
                ));
            }
            _ => {}
        }
    }

    let mut idle_seen = BTreeSet::new();
    for row in rows {
        let id = row.volume_id.as_str();
        let unretained_removal = row.removed && !row.retained;
        // A request in flight: send it again when unanswered, force a detach whose machine
        // stays lost.
        if let Some(op) = row.in_flight() {
            let since = row.pending_since.unwrap_or(now);
            let force = op == VolumeOp::Detach
                && !row.force
                && row.machine.is_some_and(|m| lost_long(m) && lost_now(m));
            if force || now.saturating_sub(since) >= t.repeat_ms {
                out.push(command(
                    id,
                    op,
                    RequestPayload {
                        repeat: true,
                        force,
                        ..Default::default()
                    },
                ));
            }
            continue;
        }
        // A replica slot that no longer exists (a scale-down): a row that never got a disk
        // goes, so the status stops naming it. A slot's disk is kept for a scale-up (plan
        // `cluster/app/volumes.md`); it is detached once idle like any other.
        if let Some(instance) = row.instance().filter(|_| {
            !row.removed
                && row.external_id.is_none()
                && matches!(row.state.as_str(), rows::PENDING | rows::FAILED)
        }) {
            let replicas = snap
                .pods
                .iter()
                .find(|(a, p, _)| *a == row.app && p.name == MAIN_POD)
                .map_or(0, |(_, p, _)| p.replicas);
            if instance.ordinal >= replicas && !allocs.contains_key(&instance) {
                out.push(command(
                    id,
                    VolumeOp::Delete,
                    RequestPayload {
                        forget: true,
                        ..Default::default()
                    },
                ));
                continue;
            }
        }
        // Removing the app before a failed attach/resize still leaves a
        // physical disk to detach. Reuse the normal writer and fencing gates.
        let state = if row.removed && row.needs_cleanup_detach() {
            rows::AVAILABLE
        } else if row.state == rows::FAILED {
            continue;
        } else {
            row.state.as_str()
        };
        match (state, row.instance()) {
            (rows::PENDING, instance) => {
                if row.removed {
                    out.push(command(
                        id,
                        VolumeOp::Delete,
                        RequestPayload {
                            forget: true,
                            ..Default::default()
                        },
                    ));
                } else if let Some(m) = instance.as_ref().and_then(|i| active_on(i, &row.name)) {
                    out.push(command(
                        id,
                        VolumeOp::Create,
                        RequestPayload {
                            machine: Some(m),
                            ..Default::default()
                        },
                    ));
                }
            }
            (rows::AVAILABLE, Some(instance)) => {
                let Some(m) = row.machine else {
                    continue;
                };
                if lost_long(m) && lost_now(m) {
                    out.push(command(
                        id,
                        VolumeOp::Detach,
                        RequestPayload {
                            force: true,
                            ..Default::default()
                        },
                    ));
                    continue;
                }
                // Its pod's row went without the machine's word: the disk may be mounted there.
                // Nothing needs it, so it waits for that machine, or for the force above.
                if row.removed && lost_now(m) {
                    continue;
                }
                if any_on(&instance, m, &row.name) {
                    if !row.removed
                        && declared_size(&row.app, &row.name)
                            .is_some_and(|d| row.size_bytes.is_none_or(|s| d > s))
                    {
                        out.push(command(id, VolumeOp::Resize, RequestPayload::default()));
                    }
                    continue;
                }
                let moved = active_on(&instance, &row.name).is_some_and(|other| other != m);
                let leaving = machines.get(&m).is_some_and(|r| {
                    matches!(
                        r.state,
                        OperationalState::Draining | OperationalState::Leaving
                    )
                });
                idle_seen.insert(id.to_string());
                let idle = *task.idle_since.entry(id.to_string()).or_insert(now);
                if moved || leaving || row.removed || now.saturating_sub(idle) >= t.idle_detach_ms {
                    out.push(command(id, VolumeOp::Detach, RequestPayload::default()));
                }
            }
            (rows::DETACHED, Some(instance)) => {
                if unretained_removal {
                    out.push(command(id, VolumeOp::Delete, RequestPayload::default()));
                } else if !row.removed {
                    if let Some(m) = active_on(&instance, &row.name) {
                        out.push(command(
                            id,
                            VolumeOp::Attach,
                            RequestPayload {
                                machine: Some(m),
                                ..Default::default()
                            },
                        ));
                    }
                }
            }
            (rows::AVAILABLE, None) => {
                if unretained_removal {
                    if !snap.allocations.iter().any(|a| {
                        a.instance.app == row.app
                            && a.instance.pod == MAIN_POD
                            && mounts(a, &row.name)
                    }) {
                        out.push(command(id, VolumeOp::Delete, RequestPayload::default()));
                    }
                } else if !row.removed
                    && declared_size(&row.app, &row.name)
                        .is_some_and(|d| row.size_bytes.is_some_and(|s| d > s))
                {
                    out.push(command(id, VolumeOp::Resize, RequestPayload::default()));
                }
            }
            _ => {}
        }
    }
    task.idle_since.retain(|id, _| idle_seen.contains(id));
    out
}

#[async_trait::async_trait]
impl LeaderTask for VolumeTask {
    fn name(&self) -> &'static str {
        "volumes"
    }
    fn interval(&self, cfg: &crate::NodeConfig) -> Duration {
        cfg.reconcile_interval
            .clamp(Duration::from_millis(250), Duration::from_secs(2))
    }
    async fn tick(&mut self, ctx: &LeaderContext) -> Result<()> {
        let state = ctx.state.clone();
        let inputs = crate::scheduler::placement_work(move || state.volume_inputs()).await??;
        let Some((snap, rows)) = inputs else {
            self.idle_since.clear();
            return Ok(());
        };
        let commands = plan(self, &snap, &rows, Timings::of(&ctx.cfg), now_ms());
        for command in commands {
            match ctx.propose(command).await? {
                Ok(_) => {}
                Err(e) => tracing::debug!("volume request rejected: {e}"),
            }
        }
        Ok(())
    }
}
