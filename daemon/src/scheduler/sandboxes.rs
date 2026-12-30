//! Sandboxes share the ordinary placement index, including addresses, isolation,
//! local disks, handler reserves and the app/job quota book.
use super::*;
use crate::state::{quota::QuotaBook, shortage::PendingPod};

/// Plan only as much cleanup as the next placement needs. Every disk remains
/// charged until the corresponding worker confirms its removal.
#[derive(Default)]
pub(super) struct Sleeping<'a> {
    pub bytes: u64,
    needed: u64,
    in_progress: u64,
    oldest: Option<Millis>,
    disks: Vec<&'a SandboxRecord>,
}

impl<'a> Sleeping<'a> {
    fn add(&mut self, s: &'a SandboxRecord) {
        self.bytes = self.bytes.saturating_add(s.spec.disk);
        if s.evicting {
            self.in_progress = self.in_progress.saturating_add(s.spec.disk);
        } else {
            let at = s.slept_at.unwrap_or(s.used_at);
            self.oldest = Some(self.oldest.unwrap_or(at).min(at));
            self.disks.push(s);
        }
    }

    pub(super) fn evict(mut self, commands: &mut Vec<Command>) {
        let mut need = self.needed.saturating_sub(self.in_progress);
        if need == 0 {
            return;
        }
        self.disks
            .sort_unstable_by_key(|s| (s.slept_at.unwrap_or(s.used_at), &s.id));
        for s in self.disks {
            commands.push(command(SandboxOp::Evict {
                id: s.id.clone(),
                version: s.version,
            }));
            need = need.saturating_sub(s.spec.disk);
            if need == 0 {
                break;
            }
        }
    }
}

impl Slot<'_> {
    pub(super) fn reclaim(&mut self, bytes: u64) {
        let short = self
            .disk
            .saturating_add(bytes)
            .saturating_sub(self.allocatable.disk_bytes);
        self.sleeping.needed = self.sleeping.needed.max(short);
    }
}

pub(super) fn account<'a>(
    snap: &'a ClusterSnapshot,
    slots: &mut [Slot<'a>],
    pos: &BTreeMap<MachineId, usize>,
) {
    for s in &snap.sandboxes {
        let Some(n) = s.machine.and_then(|m| pos.get(&m)) else {
            continue;
        };
        let slot = &mut slots[*n];
        let q = s.reservation();
        if matches!(s.task, Some(SandboxTask::Save { .. })) {
            slot.disk = slot.disk.saturating_add(q.disk_bytes);
        }
        if s.holds_cpu() {
            slot.add(
                "@sandbox",
                &s.name,
                0,
                q.cpu_milli,
                q.memory_bytes,
                q,
                Isolation::Shared,
            );
        } else {
            slot.disk = slot.disk.saturating_add(q.disk_bytes);
            if s.can_release() {
                slot.sleeping.add(s);
            }
        }
    }
    for saved in &snap.sandbox_snapshots {
        for m in &saved.machines {
            if let Some(&n) = pos.get(m) {
                slots[n].disk = slots[n].disk.saturating_add(saved.size);
            }
        }
    }
}

fn fits(slot: &Slot<'_>, q: Quantity) -> bool {
    let cap = slot.allocatable;
    slot.only.is_none()
        && slot.rows < slot.addresses
        && slot.app_iso.is_empty()
        && slot.pod_iso.is_empty()
        && slot.cpu.saturating_add(q.cpu_milli) <= cap.cpu_milli
        && slot.memory.saturating_add(q.memory_bytes) <= cap.memory_bytes
        && slot
            .disk
            .saturating_sub(slot.sleeping.bytes)
            .saturating_add(q.disk_bytes)
            <= cap.disk_bytes
}

#[derive(Default)]
pub(super) struct Decisions {
    pub commands: Vec<Command>,
    pub demand: Vec<PendingPod>,
}

pub(super) fn decide<'a>(
    snap: &'a ClusterSnapshot,
    index: &mut Index<'a>,
    mut book: QuotaBook,
) -> Decisions {
    let mut out = Decisions::default();
    if snap.sandboxes.is_empty() {
        return out;
    }
    let saved: BTreeMap<_, _> = snap.sandbox_snapshots.iter().map(|s| (&s.id, s)).collect();
    let parents: BTreeMap<_, _> = snap.sandboxes.iter().map(|s| (&s.id, s)).collect();
    let capable = index
        .slots
        .iter()
        .any(|slot| slot.m.info.facts.sandboxes.as_deref() == Some("ready"));
    for s in snap
        .sandboxes
        .iter()
        .filter(|s| s.state == SandboxState::Pending)
    {
        let mut waiting = |why: String| {
            if s.reason.as_deref() != Some(&why) {
                out.commands.push(command(SandboxOp::Waiting {
                    id: s.id.clone(),
                    version: s.version,
                    reason: why,
                }));
            }
        };
        if let Some(why) = book.sandbox_blocked(s) {
            waiting(why);
            continue;
        }
        let request = Quantity {
            cpu_milli: u64::from(s.spec.cpu) * 250,
            memory_bytes: s.spec.memory,
            disk_bytes: if s.machine.is_some() { 0 } else { s.spec.disk },
            gpu: 0,
        };
        let parent = s.fork_of.as_ref().and_then(|id| parents.get(id));
        let source = s.snapshot_id.as_ref().and_then(|id| saved.get(id));
        if (s.fork_of.is_some() && parent.is_none())
            || (s.snapshot_id.is_some() && source.is_none())
        {
            waiting("the original disk is no longer available".into());
            continue;
        }
        let preferred = s.machine.or_else(|| parent.and_then(|p| p.machine));
        let local = source.filter(|s| !s.has_copy());
        let best = index
            .slots
            .iter()
            .enumerate()
            .filter(|(_, slot)| {
                slot.m.info.facts.sandboxes.as_deref() == Some("ready")
                    && preferred.is_none_or(|m| m == slot.m.id)
                    && local.is_none_or(|saved| saved.machines.contains(&slot.m.id))
                    && fits(slot, request)
            })
            .min_by_key(|(_, slot)| {
                let short = slot
                    .disk
                    .saturating_add(request.disk_bytes)
                    .saturating_sub(slot.allocatable.disk_bytes);
                let evict = short > slot.sleeping.in_progress;
                (
                    short > 0,
                    evict,
                    evict.then_some(slot.sleeping.oldest),
                    slot.room(&index.largest),
                    slot.m.id,
                )
            });
        if let Some((n, _)) = best {
            let slot = &mut index.slots[n];
            if slot.disk.saturating_add(request.disk_bytes) > slot.allocatable.disk_bytes {
                slot.reclaim(request.disk_bytes);
                waiting("waiting for stored sleeping disks to leave the machine".into());
                continue;
            }
            slot.add(
                "@sandbox",
                &s.name,
                0,
                request.cpu_milli,
                request.memory_bytes,
                request,
                Isolation::Shared,
            );
            book.add_sandbox(s);
            out.commands.push(command(SandboxOp::Place {
                id: s.id.clone(),
                version: s.version,
                machine: slot.m.id,
            }));
        } else {
            let reason = if !capable {
                "no machine of this cluster can run sandboxes. Enable nested virtualization or add a supported Intel type such as m8i.large to aws.Machines".into()
            } else if preferred.is_some() || local.is_some() {
                "waiting for space on a ready machine holding the source disk".into()
            } else {
                lacks_room_reason(&request, &["amd64".into()])
            };
            waiting(reason);
            if preferred.is_none() && local.is_none() {
                out.demand.push(PendingPod {
                    app: "@sandbox".into(),
                    request,
                    architectures: vec!["amd64".into()],
                    required_zone: None,
                    requires: Labels::new(),
                    sandbox: true,
                });
            }
        }
    }
    out
}

fn command(op: SandboxOp) -> Command {
    Command::Sandbox { op: Box::new(op) }
}

pub(super) fn expired(snap: &ClusterSnapshot, now: Millis) -> Vec<Command> {
    snap.sandboxes
        .iter()
        .filter(|s| {
            s.state != SandboxState::Removing
                && s.task.is_none()
                && s.spec
                    .remove_after
                    .is_some_and(|age| now.saturating_sub(s.used_at) >= age)
        })
        .map(|s| {
            command(SandboxOp::Expire {
                id: s.id.clone(),
                version: s.version,
            })
        })
        .collect()
}

pub(super) fn pending(snap: &ClusterSnapshot) -> bool {
    snap.sandboxes
        .iter()
        .any(|s| s.state == SandboxState::Pending)
}
