//! Owner: C. Plan: Architecture ("Scheduling"), Protocol rules ("Machine state"), Tests T3.
//!
//! I/O-free scheduler: from a [`ClusterSnapshot`] and a clock, the `Allocate` commands for
//! pending instances. The 1.1.0 rules, in order (plan `cluster/app.md`, "Scheduling"):
//! 1. fit: CPU, memory and disk within the machine's allocatable
//!    ([`crate::state::machines::allocatable`]), local volume sizes counted as disk;
//! 2. architecture: the image supports the machine's (`app_decl.resolved_images`);
//! 3. data: the `volume_rule` hook (and G14 local persistent homes);
//! 4. spread an app's pods across machines, then across zones;
//! 5. among the machines left, pack onto the fullest: the one with the least CPU and memory
//!    left.
//!
//! Isolation, placement labels, cells and distinct machines constrain placement.
//! If no machine has room, the instance stays pending
//! ([`pending_for_room`]); the shortage episodes of `state::shortage` report it as
//! `capacity.needed` (the scheduler itself emits no event).
//! `apply(Allocate)` re-checks everything, so a stale decision is rejected, never committed.
//!
//! Cost: one pass indexes the eligible machines once (usage, apps and pods present,
//! isolation) and then checks each pending instance against each eligible machine with
//! map lookups only: O(instances x machines x log n), no scan of the allocations per check.

pub(crate) mod digest;
pub(crate) mod handler_rule;
pub(crate) mod liveness;
pub(crate) mod model;
pub(crate) mod sandboxes;
pub(crate) mod volume_rule;

pub use digest::{RuntimeResolver, pinned_digest};

use crate::leader::{LeaderContext, LeaderTask};
use crate::state::ClusterSnapshot;
use crate::state::disk_slots::{DiskSlot, Phase, over};
use crate::state::shortage::{NoNewMachine, zone_key};
use crate::types::*;
use async_trait::async_trait;
use model::{Model, PodModel};
use std::collections::{BTreeMap, BTreeSet};
use std::time::Duration;

/// The digest each pending instance will run ([`digests`]). Keyed by (app, pod, generation).
pub type DigestMap = BTreeMap<(String, String, u64), ImageDigest>;

/// A machine's pod addresses: the host addresses of its block minus the bridge gateway.
fn address_capacity(block: &Ipv4Net) -> u64 {
    let bits = 32u32.saturating_sub(u32::from(block.prefix_len()));
    let size = 1u64 << bits.min(32);
    let hosts = if bits >= 2 { size - 2 } else { size };
    hosts.saturating_sub(1)
}

/// Labels a selector matches against: the machine's labels plus `ingress=true` on ingress
/// machines.
pub(crate) fn label_matches(m: &MachineRecord, key: &str, value: &str) -> bool {
    match m.info.labels.get(key) {
        Some(v) => v == value,
        None => key == "ingress" && value == "true" && m.info.ingress,
    }
}

/// The failure domain of a machine: its zone, or (no zone) the machine alone.
#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord)]
enum Domain<'a> {
    Zone(&'a str),
    Machine(MachineId),
}

fn domain(m: &MachineRecord) -> Domain<'_> {
    match m.info.facts.zone.as_deref() {
        Some(z) if !z.is_empty() => Domain::Zone(z),
        _ => Domain::Machine(m.id),
    }
}

/// One candidate machine and what is already reserved on it.
struct Slot<'a> {
    m: &'a MachineRecord,
    /// `state::machines::allocatable`: capacity minus the system reservation and, on a
    /// controller, the handler reservation.
    allocatable: Quantity,
    cpu: u64,
    memory: u64,
    disk: u64,
    sleeping: sandboxes::Sleeping<'a>,
    gpu: u64,
    rows: u64,
    addresses: u64,
    apps: BTreeSet<&'a str>,
    /// (app, pod) -> ordinals present.
    pods: BTreeMap<(&'a str, &'a str), BTreeSet<u32>>,
    /// Apps with an `app`-isolated instance here.
    app_iso: BTreeSet<&'a str>,
    /// Pods with a `pod`-isolated instance here.
    pod_iso: BTreeSet<(&'a str, &'a str)>,
    /// Disk counted in `disk` for the volumes that no copy here mounts, by slot: a copy that
    /// does comes back to them ([`Slot::need`]).
    stored: BTreeMap<&'a InstanceId, Vec<(&'a str, u64)>>,
    /// Set on an overcommitted machine: the slots whose volumes it holds, the only ones it
    /// takes (`ClusterSnapshot::overcommitted`).
    only: Option<&'a BTreeSet<InstanceId>>,
    /// (1.3.1) What `cpu` and `memory` have for slots beyond their pods
    /// (`ClusterSnapshot::kept`), which it takes as well.
    kept: BTreeMap<&'a InstanceId, Quantity>,
}

impl<'a> Slot<'a> {
    fn new(m: &'a MachineRecord, snap: &'a ClusterSnapshot) -> Slot<'a> {
        Slot {
            m,
            allocatable: crate::state::machines::allocatable(
                &m.info,
                snap.controllers.contains(&m.id),
                &snap.handler_reserve,
            ),
            cpu: 0,
            memory: 0,
            disk: 0,
            sleeping: Default::default(),
            gpu: 0,
            rows: 0,
            addresses: address_capacity(&m.block),
            apps: BTreeSet::new(),
            pods: BTreeMap::new(),
            app_iso: BTreeSet::new(),
            pod_iso: BTreeSet::new(),
            stored: BTreeMap::new(),
            only: snap.overcommitted.get(&m.id),
            kept: BTreeMap::new(),
        }
    }

    #[allow(clippy::too_many_arguments)]
    fn add(
        &mut self,
        app: &'a str,
        pod: &'a str,
        ordinal: u32,
        cpu: u64,
        memory: u64,
        q: Quantity,
        iso: Isolation,
    ) {
        self.cpu = self.cpu.saturating_add(cpu);
        self.memory = self.memory.saturating_add(memory);
        self.disk = self.disk.saturating_add(q.disk_bytes);
        self.gpu = self.gpu.saturating_add(u64::from(q.gpu));
        self.rows += 1;
        self.apps.insert(app);
        self.pods.entry((app, pod)).or_default().insert(ordinal);
        match iso {
            Isolation::App => {
                self.app_iso.insert(app);
            }
            Isolation::Pod => {
                self.pod_iso.insert((app, pod));
            }
            Isolation::Shared => {}
        }
    }

    /// Machine-level constraints include the pinned image's architecture
    /// and the labels required by the workload.
    fn admits(&self, p: &PodModel<'_>) -> bool {
        if !p.runs_on(self.m) {
            return false;
        }
        let info = &self.m.info;
        // Cells.
        if let Some(cells) = &p.placement.cells {
            if !cells.is_empty() && !info.cell.as_ref().is_some_and(|c| cells.contains(c)) {
                return false;
            }
        }
        // Selector.
        if let Some(sel) = &p.placement.selector {
            if sel
                .architecture
                .as_ref()
                .is_some_and(|arch| arch != &info.architecture)
            {
                return false;
            }
            if !sel.labels.iter().all(|(k, v)| label_matches(self.m, k, v)) {
                return false;
            }
        }
        true
    }

    /// What slot `i` of `p` still needs here: a volume of it that this machine stores is
    /// counted already.
    fn need(&self, i: &InstanceId, p: &PodModel<'_>) -> Quantity {
        let stored = self.stored.get(i).into_iter().flatten();
        let its = stored.filter(|(volume, _)| p.pod.mounts_volume(volume));
        let bytes = its.map(|(_, bytes)| *bytes).fold(0, u64::saturating_add);
        crate::state::machines::slot_need(p.request, bytes)
    }

    /// Rule 1 ("Fit") against what is available, rule 2, the data rule hook, and the
    /// hard constraints (`FreshTarget`). A machine never takes a pod over its allocatable.
    fn fits(&self, i: &InstanceId, p: &PodModel<'_>) -> bool {
        self.fits_with_disk(i, p, self.disk)
    }

    fn fits_with_disk(&self, i: &InstanceId, p: &PodModel<'_>, disk: u64) -> bool {
        let a = &self.allocatable;
        let q = self.need(i, p);
        // A machine with less than nothing available takes no new pod, whatever the pod needs.
        let kept = self.kept.get(i);
        if kept.is_none() && self.only.is_some_and(|slots| !slots.contains(i)) {
            return false;
        }
        // Capacity: CPU, memory, disk (only when the pod needs more of it: a slot whose volumes
        // are all here still comes back to a machine short of disk), GPU, pod addresses (G05).
        if (kept.is_none() && self.rows >= self.addresses)
            || over(
                self.cpu,
                q.cpu_milli,
                kept.map(|k| k.cpu_milli),
                a.cpu_milli,
            )
            || over(
                self.memory,
                q.memory_bytes,
                kept.map(|k| k.memory_bytes),
                a.memory_bytes,
            )
            || (q.disk_bytes > 0 && disk.saturating_add(q.disk_bytes) > a.disk_bytes)
            || self.gpu.saturating_add(u64::from(q.gpu)) > u64::from(a.gpu)
        {
            return false;
        }
        if !self.admits(p) {
            return false;
        }
        let app = i.app.as_str();
        let pod = i.pod.as_str();
        // Distinct machines: no other ordinal of this pod here.
        if p.placement.distinct_machines
            && self
                .pods
                .get(&(app, pod))
                .is_some_and(|ords| ords.iter().any(|o| *o != i.ordinal))
        {
            return false;
        }
        // Isolation, both ways (`Compatible` in the spec; G06).
        match p.placement.isolation {
            Isolation::App if self.apps.iter().any(|x| *x != app) => return false,
            Isolation::Pod if self.pods.keys().any(|k| *k != (app, pod)) => return false,
            _ => {}
        }
        if self.app_iso.iter().any(|x| *x != app) || self.pod_iso.iter().any(|k| *k != (app, pod)) {
            return false;
        }
        // 1.1.0 rule hooks. extend here: P8 (handler_rule), P7 (volume_rule: rule 3, data)
        if !handler_rule::check(self.m, i, p) || !volume_rule::check(self.m, i, p) {
            return false;
        }
        true
    }

    /// What is left here, less being fuller (rule 5): CPU and memory, each as a share of the
    /// `largest` allocatable of the candidates, so that machines of different sizes compare by
    /// what they have left and not by the share of themselves in use. Both shares are brought
    /// to one denominator: any difference in room counts. Pod addresses decide between equals.
    fn room(&self, largest: &Quantity) -> (u128, u64) {
        let left = |all: u64, used: u64| u128::from(all.saturating_sub(used));
        let cpu = left(self.allocatable.cpu_milli, self.cpu);
        let memory = left(self.allocatable.memory_bytes, self.memory);
        (
            (cpu * u128::from(largest.memory_bytes.max(1)))
                .saturating_add(memory * u128::from(largest.cpu_milli.max(1))),
            self.addresses.saturating_sub(self.rows),
        )
    }
}

/// The candidate machines of one pass, in machine id order, with each app's pods per
/// failure domain.
struct Index<'a> {
    zones: &'a crate::state::zones::Policy,
    /// Keep a rollout or drain in its zone unless recovery selected a move.
    destinations: BTreeMap<InstanceId, &'a str>,
    slots: Vec<Slot<'a>>,
    can_reclaim: bool,
    /// The largest allocatable CPU and memory of any candidate ([`Slot::room`]).
    largest: Quantity,
    /// (domain, app, pod) -> replicas of the pod in that domain.
    domains: BTreeMap<(Domain<'a>, &'a str, &'a str), u64>,
}

impl<'a> Index<'a> {
    /// `take`: which machines may receive pods (normally the eligible ones, rule "Machine
    /// state").
    fn build(
        snap: &'a ClusterSnapshot,
        model: &Model<'a>,
        take: impl Fn(&MachineRecord) -> bool,
    ) -> Index<'a> {
        let mut slots: Vec<Slot<'a>> = snap
            .machines
            .iter()
            .filter(|m| take(m) && snap.zones.allows(m, snap.controllers.contains(&m.id)))
            .map(|m| Slot::new(m, snap))
            .collect();
        slots.sort_by_key(|s| s.m.id);
        let most = |of: fn(&Quantity) -> u64| slots.iter().map(|s| of(&s.allocatable)).max();
        let largest = Quantity {
            cpu_milli: most(|a| a.cpu_milli).unwrap_or(0),
            memory_bytes: most(|a| a.memory_bytes).unwrap_or(0),
            ..Default::default()
        };
        let pos: BTreeMap<MachineId, usize> =
            slots.iter().enumerate().map(|(n, s)| (s.m.id, n)).collect();
        let machines: BTreeMap<MachineId, &'a MachineRecord> =
            snap.machines.iter().map(|m| (m.id, m)).collect();
        let mut domains: BTreeMap<(Domain<'a>, &'a str, &'a str), u64> = BTreeMap::new();
        let mut destinations = BTreeMap::new();
        for r in &snap.allocations {
            if snap.zones.enabled()
                && r.state == AllocationState::Active
                && let Some(m) = machines.get(&r.machine)
                && m.reachable // A copy on a lost machine binds nothing to its zone.
                && !snap.controllers.contains(&m.id)
                && let Some(z) =
                    crate::state::zones::aws_zone(m).filter(|z| snap.zones.healthy.contains(*z))
            {
                destinations.insert(r.instance.clone(), z);
            }
            // Spread counts every active copy, on any machine (a draining machine's copies
            // are leaving and do not count).
            if r.state == AllocationState::Active
                && let Some(m) = machines.get(&r.machine)
                && m.state == OperationalState::Active
                && (!snap.zones.enabled()
                    || m.reachable && snap.zones.allows(m, snap.controllers.contains(&m.id)))
            {
                *domains
                    .entry((domain(m), r.instance.app.as_str(), r.instance.pod.as_str()))
                    .or_default() += 1;
            }
            let Some(&n) = pos.get(&r.machine) else {
                continue;
            };
            let (q, iso, cpu) = model
                .version_of(r)
                .map(|p| {
                    // Existing unversioned commands retain their committed charge.
                    // For a current pod generation, placement can also account for
                    // the exact spec's conservative scheduling request.
                    let cpu = if p.generation == r.generation {
                        r.cpu_milli.max(p.request.cpu_milli)
                    } else {
                        r.cpu_milli
                    };
                    (p.request, p.placement.isolation, cpu)
                })
                .unwrap_or((Quantity::default(), Isolation::Shared, r.cpu_milli));
            if let Some(slot) = slots.get_mut(n) {
                // A responder still holds an address and participates in isolation.
                // Its CPU and memory are already excluded by Slot::new.
                let (cpu, memory) = if crate::state::handlers::is_handler_run(&r.instance) {
                    (0, 0)
                } else {
                    let held = snap.counting.of(Quantity {
                        cpu_milli: cpu,
                        memory_bytes: r.memory_bytes,
                        ..Default::default()
                    });
                    (held.cpu_milli, held.memory_bytes)
                };
                slot.add(
                    &r.instance.app,
                    &r.instance.pod,
                    r.instance.ordinal,
                    cpu,
                    memory,
                    q,
                    iso,
                );
            }
        }
        // For the others a slot that has room here is as good as there.
        for (i, machine, left) in snap.kept() {
            let Some(slot) = pos.get(&machine).and_then(|&n| slots.get_mut(n)) else {
                continue;
            };
            let iso = (model.pod_of(i)).map_or(Isolation::Shared, |p| p.placement.isolation);
            slot.add(
                &i.app,
                &i.pod,
                i.ordinal,
                left.cpu_milli,
                left.memory_bytes,
                Quantity::default(),
                iso,
            );
            slot.kept.insert(i, left);
        }
        sandboxes::account(snap, &mut slots, &pos);
        let can_reclaim = slots.iter().any(|slot| slot.sleeping.bytes > 0);
        // Local persistent volumes keep their disk reserved on the machine storing them
        // while their replica runs elsewhere or not at all, retained volumes of removed apps
        // included (P7: the same rows as the apply-side `machines::homed_volume_disk`; a
        // replica with a row there counts the volumes its pod mounts in its own request, and
        // only the ones it does not mount, such as a dropped retained declaration, here).
        for (i, home, volume, bytes) in &snap.volume_home_disk {
            let Some(&n) = pos.get(home) else {
                continue;
            };
            let Some(slot) = slots.get_mut(n) else {
                continue;
            };
            let mounts = |r: &&AllocationRecord| {
                r.machine == *home
                    && (model.version_of(r)).is_some_and(|p| p.pod.mounts_volume(volume))
            };
            if !model.rows_of(i).iter().any(mounts) {
                slot.stored.entry(i).or_default().push((volume, *bytes));
                slot.disk = slot.disk.saturating_add(*bytes);
            }
        }
        Index {
            can_reclaim,
            zones: &snap.zones,
            destinations: {
                destinations.extend(model.moves.clone());
                destinations
            },
            slots,
            largest,
            domains,
        }
    }

    /// One least-populated eligible zone and its count. A relocation or a rollout
    /// that must preserve a specific zone uses the maximum count to exclude ties.
    fn least(&self, i: &InstanceId, p: &PodModel<'_>) -> Option<(&'a str, u64)> {
        if !self.zones.enabled()
            || p.stateful
            || (p.replicas < 2 && !self.destinations.contains_key(i))
        {
            return None;
        }
        if let Some(&z) = self.destinations.get(i) {
            return Some((z, u64::MAX));
        }
        self.zones
            .healthy
            .iter()
            .map(|z| {
                let n = self
                    .domains
                    .get(&(Domain::Zone(z), p.app, &p.pod.name))
                    .copied()
                    .unwrap_or_default();
                (z.as_str(), n)
            })
            .min_by_key(|(_, n)| *n)
    }

    /// On a protected placement, only the least-populated zones can compete.
    /// Ordinary placement keeps the legacy machine-first order.
    fn best(&self, i: &InstanceId, p: &PodModel<'_>) -> Option<usize> {
        self.best_with_disk(i, p, false)
    }

    fn best_with_disk(&self, i: &InstanceId, p: &PodModel<'_>, reclaim: bool) -> Option<usize> {
        let key = (i.app.as_str(), i.pod.as_str());
        let least = self.least(i, p);
        self.slots
            .iter()
            .enumerate()
            .filter(|(_, s)| {
                if let Some((z, n)) = least {
                    let zone = s.m.info.facts.zone.as_deref();
                    if zone != Some(z)
                        && (n == u64::MAX
                            || self
                                .domains
                                .get(&(domain(s.m), key.0, key.1))
                                .copied()
                                .unwrap_or_default()
                                != n)
                    {
                        return false;
                    }
                }
                if reclaim {
                    s.sleeping.bytes > 0
                        && s.fits_with_disk(i, p, s.disk.saturating_sub(s.sleeping.bytes))
                } else {
                    s.fits(i, p)
                }
            })
            .min_by_key(|(_, s)| {
                let here = s.pods.get(&key).map_or(0, BTreeSet::len);
                let zone = self.domains.get(&(domain(s.m), key.0, key.1)).copied();
                if least.is_some() {
                    (zone.unwrap_or(0), here as u64, s.room(&self.largest))
                } else {
                    (here as u64, zone.unwrap_or(0), s.room(&self.largest))
                }
            })
            .map(|(n, _)| n)
    }

    /// The slot of machine `id`, if it is a candidate.
    fn slot_of(&self, id: MachineId) -> Option<usize> {
        self.slots.iter().position(|s| s.m.id == id)
    }

    /// Reserves replica `i` of `p` on slot `n` for the rest of the pass.
    fn reserve(&mut self, n: usize, i: &InstanceId, p: &'a PodModel<'a>) {
        if let Some(slot) = self.slots.get_mut(n) {
            let need = slot.need(i, p);
            let kept = slot.kept.get(i).copied().unwrap_or_default();
            slot.add(
                p.app,
                p.pod.name.as_str(),
                i.ordinal,
                need.cpu_milli.saturating_sub(kept.cpu_milli),
                need.memory_bytes.saturating_sub(kept.memory_bytes),
                need,
                p.placement.isolation,
            );
            *self
                .domains
                .entry((domain(slot.m), p.app, p.pod.name.as_str()))
                .or_default() += 1;
        }
    }
}

/// One placement of a pass.
struct Placed {
    instance: InstanceId,
    machine: MachineId,
    generation: u64,
    /// A replacement beside others of its pod (`Command::AllocateSurge`).
    surge: bool,
}

/// One pass over the pending instances: the placements it makes and the instances that fit
/// on no machine.
struct Pass<'s> {
    book: crate::state::quota::QuotaBook,
    missing: BTreeMap<InstanceId, String>,
    placed: Vec<Placed>,
    unplaced: Vec<(InstanceId, &'s PodModel<'s>)>,
    /// (1.2.3) Instances a label quota holds back, with the reason (`state::quota`). Not a
    /// shortage: no machine would place them.
    over_quota: BTreeMap<InstanceId, String>,
}

/// What became of one instance.
#[derive(PartialEq)]
enum Try {
    Placed,
    NoRoom,
    /// A quota or its volume's machine holds it back: no shortage.
    Held,
}

/// What a pass reserves as it places.
struct Placer<'s, 'i> {
    snap: &'s ClusterSnapshot,
    model: &'s Model<'s>,
    index: &'i mut Index<'s>,
    /// 1.2.3: what each label group holds, plus the pods this pass places (`state::quota`).
    book: crate::state::quota::QuotaBook,
    out: Pass<'s>,
}

impl<'s> Placer<'s, '_> {
    fn place(&mut self, i: &InstanceId, p: &'s PodModel<'s>, generation: u64, surge: bool) -> Try {
        // 1.2.3: no placement takes a label group of the app over its quota; the pod
        // stays pending, and it is no shortage. (1.3.1) None keeps out a version that worked in
        // the slot before another one was tried.
        let slot = self.snap.disk_slots.get(i);
        let returns = slot.is_some_and(|s| s.returns(generation));
        let need =
            (!self.book.is_empty()).then(|| crate::state::quota::need(p.pod.resources.as_ref()));
        let asked = need.as_ref().filter(|_| !returns);
        if let Some(why) = asked.and_then(|n| self.book.blocked(i, n)) {
            self.out.over_quota.insert(i.clone(), why);
            return Try::Held;
        }
        // G14 (rule 3, data): an ordinal whose local persistent volume holds data on a
        // machine goes back to that machine only; while it cannot (not eligible, or
        // full) it waits. That is not a shortage another machine could answer.
        let home = self.model.home(i, p);
        let chosen = match home {
            Some(home) => match self.index.slot_of(home) {
                Some(n) if self.index.slots.get(n).is_some_and(|s| s.fits(i, p)) => Some(n),
                _ => None,
            },
            // (1.3.1) A slot with a disk stays where its images are, and a disk that can move, or
            // goes back to the machine that keeps room for it.
            None => slot
                .and_then(|s| {
                    let kept = s.kept.filter(|_| returns).map(|k| k.machine);
                    self.index.slot_of(kept.or(s.machine)?)
                })
                .filter(|&n| self.index.slots.get(n).is_some_and(|s| s.fits(i, p)))
                .or_else(|| self.index.best(i, p)),
        };
        let Some(n) = chosen else {
            if self.index.can_reclaim {
                let target = match home {
                    Some(m) => self.index.slot_of(m).filter(|&n| {
                        let s = &self.index.slots[n];
                        s.fits_with_disk(i, p, s.disk.saturating_sub(s.sleeping.bytes))
                    }),
                    None => self.index.best_with_disk(i, p, true),
                };
                if let Some(n) = target {
                    let slot = &mut self.index.slots[n];
                    slot.reclaim(slot.need(i, p).disk_bytes);
                    return Try::Held;
                }
            }
            if home.is_some() {
                return Try::Held;
            }
            if let Some((zone, n)) = self.index.least(i, p) {
                self.out.missing.insert(i.clone(), zone.to_owned());
                // Reserve the shortage's place in the distribution as well. A
                // completely empty inventory must produce one request per zone.
                if n != u64::MAX {
                    *self
                        .index
                        .domains
                        .entry((Domain::Zone(zone), p.app, &p.pod.name))
                        .or_default() += 1;
                }
            }
            if let Some(zone) = volume_rule::required_zone(i, p)
                && self.index.zones.enabled()
                && !self.index.zones.healthy.contains(zone)
            {
                return Try::Held;
            }
            return Try::NoRoom;
        };
        self.out.placed.push(Placed {
            instance: i.clone(),
            machine: self.index.slots[n].m.id,
            generation,
            surge,
        });
        // Reserve in the index so later instances of this pass see it.
        self.index.reserve(n, i, p);
        if let Some(n) = &need {
            self.book.add(i, n);
        }
        Try::Placed
    }
}

/// The slots of one version of a pod that need a copy, with its generation.
struct Wanted<'s> {
    p: &'s PodModel<'s>,
    /// Slots without any copy, or without one of the version before that has slots of its own.
    empty: Vec<(InstanceId, u64)>,
    /// Slots whose copy is replaced: by a rollout, or by a drain that moves it.
    replaced: Vec<(InstanceId, u64)>,
}

/// A dry run treats every image as resolved.
fn pass<'s>(
    snap: &'s ClusterSnapshot,
    model: &'s Model<'s>,
    index: &mut Index<'s>,
    digests: Option<&DigestMap>,
) -> Pass<'s> {
    // Most constrained first: a pod that only a few machines admit (architecture, and the
    // selector and cells) is placed before pods that may go anywhere, so a pod free to
    // choose never takes the last room on the only machines a constrained pod can use.
    // Among pods that admit as many machines, an `app`- or `pod`-isolated one goes first
    // (G06). Ties keep app, pod order.
    let mut pods: Vec<((usize, bool), &PodModel<'_>)> = model
        .versions()
        .filter(|p| model.waits(p))
        .map(|p| {
            let admitted = index.slots.iter().filter(|s| s.admits(p)).count();
            let shared = p.placement.isolation == Isolation::Shared;
            ((admitted, shared), p)
        })
        .collect();
    pods.sort_by_key(|(k, _)| *k);
    let mut wanted = Vec::new();
    for (_, p) in pods {
        let (app, pod) = (p.app, p.pod.name.as_str());
        if digests
            .is_some_and(|d| !d.contains_key(&(app.to_string(), pod.to_string(), p.generation)))
        {
            continue; // no digest to run: no shortage either
        }
        let (mut empty, mut replaced) = (Vec::new(), Vec::new());
        // The version before serves: a slot that lost its pod is as good as empty.
        let serves = |r: &&AllocationRecord| p.reserve != Some(p.generation) || p.fills(r);
        for ordinal in 0..p.slots {
            let i = InstanceId::new(app, pod, ordinal);
            // The pod's generation, or an older one a drain moves under a halted rollout.
            if let Some(generation) = model.alloc_generation(p, &i) {
                if !model.rows_of(&i).iter().any(serves) {
                    empty.push((i, generation));
                } else {
                    replaced.push((i, generation));
                }
            }
        }
        if !(empty.is_empty() && replaced.is_empty()) {
            wanted.push(Wanted { p, empty, replaced });
        }
    }
    let mut to = Placer {
        snap,
        model,
        index,
        book: snap.quotas.clone(),
        out: Pass {
            book: Default::default(),
            missing: BTreeMap::new(),
            placed: Vec::new(),
            unplaced: Vec::new(),
            over_quota: BTreeMap::new(),
        },
    };
    // A slot with no pod at all goes before every replacement of a pod that serves. (1.3.1) First
    // the ones whose pod stopped for an update: it did because there is room once it is gone.
    let empty = || {
        (wanted.iter()).flat_map(|w| {
            w.empty
                .iter()
                .map(move |(i, generation)| (w.p, i, *generation))
        })
    };
    let switches = |i: &InstanceId| {
        let slot = snap.disk_slots.get(i);
        slot.is_some_and(|s| matches!(s.phase, Phase::Try | Phase::Back))
    };
    let (first, rest): (Vec<_>, Vec<_>) = empty().partition(|(_, i, _)| switches(i));
    for (p, i, generation) in first.into_iter().chain(rest) {
        if to.place(i, p, generation, false) == Try::NoRoom {
            to.out.unplaced.push((i.clone(), p));
        }
    }
    // Then one replacement for each pod that has none under way. When none of its slots
    // finds room, only the first counts as unplaced, not one per replica.
    let mut more = Vec::new();
    for w in wanted {
        let mut under_way = w.replaced.is_empty() || model.surging(w.p);
        let mut rest = Vec::new();
        let mut no_room = None;
        for (i, generation) in w.replaced {
            if under_way {
                rest.push((i, generation));
                continue;
            }
            match to.place(&i, w.p, generation, false) {
                Try::Placed => under_way = true,
                Try::NoRoom => {
                    no_room.get_or_insert(i);
                }
                Try::Held => {}
            }
        }
        if !under_way {
            to.out.unplaced.extend(no_room.map(|i| (i, w.p)));
        }
        // A rollout replaces the others beside it. A drain moves one at a time.
        rest.retain(|(i, generation)| {
            if w.p.reserve.is_some() {
                return !model.rows_of(i).iter().any(|r| w.p.owns(r.generation));
            }
            let mut rows = model.rows_of(i).iter().filter(|r| !model.cut_short(r));
            let old = rows.next().is_some_and(|old| old.generation < *generation);
            old && rows.next().is_none()
        });
        if !rest.is_empty() {
            more.push((w.p, rest));
        }
    }
    for (p, rest) in more {
        for (i, generation) in rest {
            // The slots of a pod differ in what fits only by `distinct_machines`.
            if to.place(&i, p, generation, true) != Try::Placed && !p.placement.distinct_machines {
                break;
            }
        }
    }
    to.out.book = to.book;
    to.out
}

/// The placements to propose, including concurrent rollout replacements. Instances that fit
/// nowhere stay pending; the shortage episodes (`state::shortage`) report them. `pod.scheduled`
/// is emitted by `apply(Allocate)` in the committing entry, so a rejected proposal never
/// produces one.
pub fn schedule(snap: &ClusterSnapshot, digests: &DigestMap, _now: Millis) -> Vec<Command> {
    schedule_with(snap, &Model::build(snap), digests)
}

/// The scheduler task's pass. `model` knows the halted rollouts: a halted rollout places no
/// more copies of its generation in slots an older copy serves, and a drain moves that older
/// copy ([`Model::alloc_generation`]).
fn schedule_with<'s>(
    snap: &'s ClusterSnapshot,
    model: &'s Model<'s>,
    digests: &DigestMap,
) -> Vec<Command> {
    // Decision 56: no new placement on a machine the leader does not know alive.
    let mut index = Index::build(snap, model, |m| snap.placeable(m));
    let mut out = Vec::new();
    let result = pass(snap, model, &mut index, Some(digests));
    for placed in result.placed {
        let Placed {
            instance,
            machine,
            generation,
            surge,
        } = placed;
        let key = (instance.app.clone(), instance.pod.clone(), generation);
        let Some(digest) = digests.get(&key).cloned() else {
            continue;
        };
        out.push(if surge {
            Command::AllocateSurge {
                instance,
                machine,
                generation,
                digest,
            }
        } else {
            Command::Allocate {
                instance,
                machine,
                generation,
                digest,
            }
        });
    }
    out.extend(sandboxes::decide(snap, &mut index, result.book).commands);
    for slot in index.slots {
        slot.sleeping.evict(&mut out);
    }
    out
}

// ───────────────────────────── 1.1.0 (P6): room and fit for other packages ─────────────────────────────

/// A pod that is pending because no machine has room for it (no other reason: a stopped
/// app, a local volume on an unavailable machine, a volume that waits for its handler or
/// failed, or a quota are not counted).
#[derive(Clone, Debug, PartialEq)]
pub struct PendingForRoom {
    pub instance: InstanceId,
    pub app: String,
    pub generation: u64,
    /// What it needs: `cpu_milli`, `memory_bytes`, `disk_bytes` (local volume sizes
    /// included).
    pub request: Quantity,
    /// Architectures its image supports; empty: any.
    pub architectures: Vec<String>,
    /// The zone it must run in (its external disk's zone). extend here: P7 (volume_rule).
    pub required_zone: Option<String>,
    /// Required worker labels carried into a capacity request.
    pub requires: Labels,
    /// The pending reason shown for the pod.
    pub reason: String,
}

impl PendingForRoom {
    fn of(i: InstanceId, p: &PodModel<'_>, zone: Option<&String>) -> PendingForRoom {
        let architectures = p.platforms.map(<[String]>::to_vec).unwrap_or_default();
        PendingForRoom {
            app: i.app.clone(),
            generation: p.generation,
            request: p.request,
            requires: p
                .placement
                .selector
                .as_ref()
                .map(|s| s.labels.clone())
                .unwrap_or_default(),
            reason: lacks_room_reason(&p.request, &architectures),
            architectures,
            required_zone: volume_rule::required_zone(&i, p)
                .map(str::to_string)
                .or_else(|| zone.cloned()),
            instance: i,
        }
    }
}

/// (1.3.1) Whether what follows the pod of a slot with a disk finds a place once that pod is gone.
pub(crate) enum Next {
    Fits,
    /// A quota or the machine of its local volume is in the way.
    Held,
    /// Another machine would do.
    NoRoom(PendingForRoom),
}

/// (1.3.1) What becomes of the version that is next in a slot with a disk when `old`, its pod, stops
/// now: the declared one, or after a `:restart` the one that `old` has. That one goes on until there is
/// room, for nothing serves in between.
pub(crate) fn next_version(
    snap: &ClusterSnapshot,
    old: &AllocationRecord,
    take: impl Fn(&MachineRecord) -> bool,
) -> Next {
    let i = &old.instance;
    let next = snap.once_replaced(old);
    let model = Model::build(&next);
    let has_slot = |p: &&PodModel<'_>| model.alloc_generation(p, i).is_some();
    let Some(p) = (model.pod_of(i)).and_then(|p| p.versions().find(has_slot)) else {
        return Next::Held;
    };
    let need = crate::state::quota::need(p.pod.resources.as_ref());
    if next.quotas.blocked(i, &need).is_some() {
        return Next::Held;
    }
    let index = Index::build(&next, &model, take);
    let slot = |n: usize| index.slots.get(n);
    // Disk that sleeping sandboxes give back counts as room, as in [`Placer::place`].
    let fits = |s: &Slot<'_>| {
        let least = s.disk.saturating_sub(s.sleeping.bytes);
        s.fits(i, p) || (index.can_reclaim && s.fits_with_disk(i, p, least))
    };
    let home = model.home(i, p);
    let found = match home {
        Some(home) => index.slot_of(home).and_then(slot).is_some_and(fits),
        None => {
            index.best(i, p).is_some()
                || (index.can_reclaim && index.best_with_disk(i, p, true).is_some())
        }
    };
    match (found, home) {
        (true, _) => Next::Fits,
        (false, Some(_)) => Next::Held,
        (false, None) => Next::NoRoom(PendingForRoom::of(i.clone(), p, None)),
    }
}

/// The reason a pod that fits nowhere is pending.
pub fn lacks_room_reason(request: &Quantity, architectures: &[String]) -> String {
    format!("no machine has room: {}", needs(request, architectures))
}

pub(crate) fn needs(request: &Quantity, architectures: &[String]) -> String {
    let mut s = format!(
        "needs {} CPU, {} memory, {} disk",
        request.cpu_milli as f64 / 1000.0,
        crate::contract::units::canonical_size(request.memory_bytes),
        crate::contract::units::canonical_size(request.disk_bytes),
    );
    if !architectures.is_empty() {
        s.push_str(&format!(" on {}", architectures.join(" or ")));
    }
    s
}

/// The pods pending for lack of room, with what each needs (input of `capacity.needed`).
/// The same pass as [`schedule`], dry: every image counts as resolved.
pub fn pending_for_room(snap: &ClusterSnapshot) -> Vec<PendingForRoom> {
    let model = Model::build(snap);
    // (1.3.1) A pod with a disk that goes on until there is room for what follows it.
    let waits = |s: &DiskSlot, old: &AllocationRecord| match s.phase {
        Phase::Fetch => s.fetched,
        Phase::Back => old.allocated_at < s.renew,
        Phase::Waits | Phase::Try => false,
    };
    let mut out: Vec<PendingForRoom> = (snap.disk_slots.iter())
        .filter(|(i, _)| model.desired(i))
        .filter_map(|(i, slot)| {
            let mut rows = model.rows_of(i).iter();
            let old = rows.find(|r| r.state == AllocationState::Active)?;
            if !waits(slot, old) {
                return None;
            }
            match next_version(snap, old, MachineRecord::eligible) {
                Next::NoRoom(pending) => Some(pending),
                Next::Fits | Next::Held => None,
            }
        })
        .collect();
    if !model.versions().any(|p| model.waits(p)) {
        return out;
    }
    let mut index = Index::build(snap, &model, MachineRecord::eligible);
    let result = pass(snap, &model, &mut index, None);
    let short = result.unplaced.into_iter();
    out.extend(
        short
            .filter(|(i, p)| volume_rule::waits_for(i, p).is_none())
            .map(|(i, p)| {
                let zone = result.missing.get(&i);
                PendingForRoom::of(i, p, zone)
            }),
    );
    out
}

pub(crate) fn sandbox_demand(snap: &ClusterSnapshot) -> Vec<crate::state::shortage::PendingPod> {
    if !sandboxes::pending(snap) {
        return Vec::new();
    }
    let model = Model::build(snap);
    let mut index = Index::build(snap, &model, MachineRecord::eligible);
    let result = pass(snap, &model, &mut index, None);
    sandboxes::decide(snap, &mut index, result.book).demand
}

/// A pod of an app that should run and has no machine (a `Pod` with
/// `machine_id: null`, status `pending`).
#[derive(Clone, Debug, PartialEq)]
pub struct Unplaced {
    pub resources: crate::contract::wire::PodResources,
    pub instance: InstanceId,
    /// The generation it will be of.
    pub generation: u64,
    /// The pinned image it will run.
    pub image: String,
    /// Why it has no machine yet, for a user to act on.
    pub reason: String,
}

/// A pod waiting for the next placement pass.
const AWAITING_PLACEMENT: &str = "waiting to be placed on a machine";

/// The pods of `pod` of `app` that should run and have no placement, by slot, with why each
/// waits (decision 31). The same pods `AppStatus.pending_pods` counts
/// (`state::deploy::target_status`): every wanted slot with no allocation at all, plus,
/// during a rollout while no surge pod is placed, the one surge pod the rollout waits for
/// (the lowest slot still on an older generation; a slot with a persistent volume is replaced
/// in place and waits for its old copy to be gone, after which it is an empty slot). While the
/// version before has slots of its own (1.2.12), every slot of either version with no copy of it.
/// A stopped app wants no pod. Read-only: one dry scheduling pass over `snap` (every image resolved).
/// A pod short of room also says what `no_new_machine` knows: the cluster is at the maximum of
/// its `MachineScale`, or why no machine was added.
pub fn unplaced(
    snap: &ClusterSnapshot,
    app: &str,
    pod: &str,
    no_new_machine: &NoNewMachine,
) -> Vec<Unplaced> {
    let model = Model::build(snap);
    let Some(p) = model.pod(app, pod) else {
        return Vec::new();
    };
    let mut wanted: Vec<(InstanceId, &PodModel<'_>)> = Vec::new();
    let mut surge: Option<InstanceId> = None;
    for p in p.versions() {
        let own = |n: &u32| p.own.as_ref().is_none_or(|own| own.contains(n));
        for ordinal in (0..p.slots).filter(own) {
            let i = InstanceId::new(app, pod, ordinal);
            let mut rows = model.rows_of(&i).iter().filter(|r| p.fills(r));
            if rows.clone().next().is_none() {
                wanted.push((i, p));
            } else if !p.stateful
                && p.own.is_none()
                && p.reserve.is_none()
                && !rows.any(|r| r.generation == p.generation)
            {
                surge.get_or_insert(i);
            }
        }
    }
    if !model.surging(p) {
        wanted.extend(surge.map(|i| (i, p)));
    }
    if wanted.is_empty() {
        return Vec::new();
    }
    wanted.sort_by(|(a, p), (b, q)| (a, p.generation).cmp(&(b, q.generation)));
    // The reasons name the committed eligible machines; the dry pass places like the
    // scheduler, on the machines known alive (decision 56).
    let index = Index::build(snap, &model, MachineRecord::eligible);
    let mut dry = Index::build(snap, &model, |m| snap.placeable(m));
    let dry = pass(snap, &model, &mut dry, None);
    let short: BTreeSet<InstanceId> = dry.unplaced.into_iter().map(|(i, _)| i).collect();
    let over_quota = dry.over_quota;
    wanted
        .into_iter()
        .map(|(i, p)| Unplaced {
            resources: crate::contract::wire::PodResources::from_template(p.pod.resources.as_ref()),
            reason: {
                let mut reason = unplaced_reason(
                    &model,
                    &index,
                    &snap.not_alive,
                    &short,
                    &i,
                    p,
                    no_new_machine.at_maximum,
                );
                if let Some(why) = volume_rule::waits_for(&i, p) {
                    reason.push_str("; ");
                    reason.push_str(why);
                } else if short.contains(&i)
                    && let Some(why) = no_new_machine.failures.get(&zone_key(
                        volume_rule::required_zone(&i, p)
                            .or_else(|| dry.missing.get(&i).map(String::as_str)),
                        p.placement
                            .selector
                            .as_ref()
                            .map_or(&Labels::new(), |s| &s.labels),
                    ))
                {
                    reason.push_str("; no machine could be added: ");
                    reason.push_str(why);
                }
                // 1.2.3: appended like the machine-maximum reason (`state::quota`).
                if let Some(why) = over_quota.get(&i) {
                    reason.push_str("; ");
                    reason.push_str(why);
                }
                reason
            },
            generation: p.generation,
            image: p.pod.image.clone(),
            instance: i,
        })
        .collect()
}

/// Why instance `i` of `p` has no machine, by the scheduling rules in order: the machine that
/// holds its local volume (rule 3), a machine of an architecture its image supports (rule 2),
/// a machine in its external disk's zone (rule 3), room (rule 1). `index` holds the eligible
/// machines; `not_alive` those of them the leader does not know alive (decision 56: they get
/// no new placement); `short` the instances the dry pass found no room for on the others.
fn unplaced_reason(
    model: &Model<'_>,
    index: &Index<'_>,
    not_alive: &BTreeSet<MachineId>,
    short: &BTreeSet<InstanceId>,
    i: &InstanceId,
    p: &PodModel<'_>,
    at_maximum: Option<u64>,
) -> String {
    // No digest to run ([`digests`]).
    if pinned_digest(&p.pod.image).is_none()
        && !(0..p.replicas).any(|n| {
            let rows = model.rows_of(&InstanceId::new(p.app, p.pod.name.as_str(), n));
            rows.iter().any(|r| r.generation == p.generation)
        })
    {
        return format!(
            "its image {} is not pinned to a digest; deploy the app again",
            p.pod.image
        );
    }
    let q = &p.request;
    let needs = |q: &Quantity| {
        format!(
            "needs {} CPU, {} memory, {} disk",
            q.cpu_milli as f64 / 1000.0,
            crate::contract::units::canonical_size(q.memory_bytes),
            crate::contract::units::canonical_size(q.disk_bytes),
        )
    };
    let labels = p
        .placement
        .selector
        .as_ref()
        .map(|s| &s.labels)
        .filter(|m| !m.is_empty());
    let label_description = || {
        labels
            .into_iter()
            .flat_map(|m| m.iter())
            .map(|(k, v)| format!("{k}={v}"))
            .collect::<Vec<_>>()
            .join(", ")
    };
    if let Some(home) = model.home(i, p) {
        return match index.slot_of(home).and_then(|n| index.slots.get(n)) {
            // The machine is no member any more (a forced removal, or a machine of the cluster
            // a restore came from): the data is gone with it (FT-304).
            None if !model.machines.contains_key(&home) => format!(
                "the data of its local volume was on machine {home}, which is gone from the \
                 cluster; it stays pending until the volume (or its app) is removed and \
                 declared again, which starts it with an empty volume"
            ),
            None => format!(
                "waiting for machine {home}, which holds its local volume, to accept pods again"
            ),
            Some(_) if not_alive.contains(&home) => format!(
                "waiting for machine {home}, which holds its local volume, to answer again \
                 (it is not known to be alive)"
            ),
            Some(s) if labels.is_some_and(|m| !m.iter().all(|(k, v)| label_matches(s.m, k, v))) => {
                format!(
                    "local volume requires machine {home}, which lacks required labels {}",
                    label_description()
                )
            }
            Some(s) if !s.fits(i, p) => {
                format!(
                    "no room on machine {home}, which holds its local volume: {}",
                    needs(&s.need(i, p))
                )
            }
            Some(_) => AWAITING_PLACEMENT.to_string(),
        };
    }
    let architectures = p.platforms.map(<[String]>::to_vec).unwrap_or_default();
    let admitted: Vec<&Slot<'_>> = index.slots.iter().filter(|s| s.admits(p)).collect();
    if admitted.is_empty() && labels.is_some() {
        return format!(
            "no eligible machine satisfies required labels {} ({})",
            label_description(),
            lacks_room_reason(q, &architectures)
        );
    }
    if admitted.is_empty() && !architectures.is_empty() && !index.slots.is_empty() {
        return format!(
            "no machine has an architecture its image supports ({})",
            architectures.join(" or ")
        );
    }
    let zone = volume_rule::required_zone(i, p);
    if let Some(z) = zone
        && !admitted
            .iter()
            .any(|s| s.m.info.facts.zone.as_deref() == Some(z))
    {
        return format!("waiting for a machine in zone {z}, where the disk of its volume is");
    }
    if short.contains(i) {
        // Room only on machines the leader does not know alive: they get it back once they
        // answer (decision 56).
        let silent: Vec<String> = admitted
            .iter()
            .filter(|s| not_alive.contains(&s.m.id) && s.fits(i, p))
            .filter(|s| zone.is_none_or(|z| s.m.info.facts.zone.as_deref() == Some(z)))
            .map(|s| s.m.id.to_string())
            .collect();
        if !silent.is_empty() {
            let (noun, verb) = if silent.len() == 1 {
                ("machine", "is")
            } else {
                ("machines", "are")
            };
            return format!(
                "no machine known to be alive has room ({}); {noun} {} {verb} not answering",
                needs(q),
                silent.join(", ")
            );
        }
        let mut reason = lacks_room_reason(q, &architectures);
        if let Some(z) = zone {
            reason.push_str(&format!(" in zone {z}"));
        }
        if let Some(max) = at_maximum {
            reason.push_str(&format!(
                "; the cluster is at its maximum of {max} machines"
            ));
        }
        return reason;
    }
    AWAITING_PLACEMENT.to_string()
}

/// The fit check of the scheduling rules over a chosen set of machines, for "could these
/// pods go there" questions (drain safety, idle sets): placements reserve room, so a
/// sequence of [`Fit::place`] calls answers for a whole set of pods at once.
pub struct Fit<'a> {
    model: Model<'a>,
    index: Index<'a>,
}

impl<'a> Fit<'a> {
    /// Candidates: the eligible machines minus `without`, plus `with` whatever its state.
    pub fn new(
        snap: &'a ClusterSnapshot,
        without: &BTreeSet<MachineId>,
        with: &BTreeSet<MachineId>,
    ) -> Fit<'a> {
        let model = Model::build(snap);
        let index = Index::build(snap, &model, |m| {
            (m.eligible() && !without.contains(&m.id)) || with.contains(&m.id)
        });
        Fit { model, index }
    }

    /// The generation whose slot copy `r` takes ([`Model::version_of`]).
    pub fn version(&self, r: &AllocationRecord) -> Option<u64> {
        self.model.version_of(r).map(|p| p.generation)
    }

    /// Whether `instance` (of a pod that exists), at `generation`, could go on `machine` now
    /// (rules 1-3).
    pub fn fits(&self, instance: &InstanceId, generation: u64, machine: MachineId) -> bool {
        let Some(p) = self.model.version(instance, generation) else {
            return false;
        };
        self.index
            .slot_of(machine)
            .and_then(|n| self.index.slots.get(n))
            .is_some_and(|s| s.fits(instance, p))
    }

    /// Places `instance` at `generation` on the best candidate under the scheduling rules and
    /// reserves its room there; `None` when no candidate fits.
    pub fn place(&mut self, instance: &InstanceId, generation: u64) -> Option<MachineId> {
        let p: &PodModel<'_> = self.model.version(instance, generation)?;
        let n = match self.model.home(instance, p) {
            Some(home) => self.index.slot_of(home).filter(|n| {
                self.index
                    .slots
                    .get(*n)
                    .is_some_and(|s| s.fits(instance, p))
            })?,
            None => self.index.best(instance, p)?,
        };
        let machine = self.index.slots.get(n)?.m.id;
        // SAFETY of the borrow: `p` borrows `self.model`, the index only the snapshot.
        let (app, pod, iso) = (p.app, p.pod.name.as_str(), p.placement.isolation);
        if let Some(slot) = self.index.slots.get_mut(n) {
            let need = slot.need(instance, p);
            slot.add(
                app,
                pod,
                instance.ordinal,
                need.cpu_milli,
                need.memory_bytes,
                need,
                iso,
            );
            *self
                .index
                .domains
                .entry((domain(slot.m), app, pod))
                .or_default() += 1;
        }
        Some(machine)
    }
}

/// The machines of `candidates` that can be removed together (plan
/// `machines/autoscaling.md`, `machine.idle`): every pod on them finds room on the eligible
/// machines that remain under the scheduling rules ([`Fit`]: fit, architecture, data, spread),
/// for the whole set at once, so two half-empty machines never both qualify on the strength
/// of each other's spare room. Greedy in the order given: a candidate joins the set only if
/// the set with it is still removable. A pod with a copy on a machine outside the set that
/// keeps it (a surge; not a draining or leaving machine, whose copy is the one moving away)
/// needs no room, and a copy leaving anyway (stopping, scaled away) is ignored. A
/// machine running something this check cannot move (a cron or handler run) is never in the
/// set. Cost per candidate: a total-room check, then one fit index and placing the set's pods.
pub fn removable_set(snap: &ClusterSnapshot, candidates: &[MachineId]) -> BTreeSet<MachineId> {
    let model = Model::build(snap);
    // A slot of each version, by the version's generation.
    let mut copies: BTreeMap<(&InstanceId, u64), BTreeSet<MachineId>> = BTreeMap::new();
    let mut on: BTreeMap<MachineId, Vec<(&InstanceId, u64)>> = BTreeMap::new();
    let mut busy: BTreeSet<MachineId> = BTreeSet::new();
    busy.extend(
        snap.sandboxes
            .iter()
            .filter(|s| !s.can_release())
            .filter_map(|s| s.machine),
    );
    // (1.3.1) A pod may come back to the room that is kept for it.
    busy.extend(snap.kept().map(|(_, machine, _)| machine));
    busy.extend(
        snap.sandbox_snapshots
            .iter()
            .filter(|s| !s.has_copy())
            .flat_map(|s| s.machines.iter().copied()),
    );
    for r in &snap.allocations {
        if r.state != AllocationState::Active {
            continue;
        }
        let Some(p) = model.version_of(r) else {
            busy.insert(r.machine);
            continue;
        };
        if !model.desired(&r.instance) {
            continue;
        }
        let slot = (&r.instance, p.generation);
        copies.entry(slot).or_default().insert(r.machine);
        on.entry(r.machine).or_default().push(slot);
    }
    // CPU and memory left on every eligible machine, for the total-room check.
    let all = Index::build(snap, &model, MachineRecord::eligible);
    let free: BTreeMap<MachineId, (u64, u64)> = all
        .slots
        .iter()
        .map(|s| {
            (
                s.m.id,
                (
                    s.allocatable.cpu_milli.saturating_sub(s.cpu),
                    s.allocatable.memory_bytes.saturating_sub(s.memory),
                ),
            )
        })
        .collect();
    let total = free.values().fold((0u64, 0u64), |a, f| {
        (a.0.saturating_add(f.0), a.1.saturating_add(f.1))
    });
    // The pods of `set` that need a new home, largest first (first-fit decreasing).
    let homeless = |set: &BTreeSet<MachineId>| -> Vec<((&InstanceId, u64), Quantity)> {
        let mut out: Vec<((&InstanceId, u64), Quantity)> = Vec::new();
        let mut seen = BTreeSet::new();
        for m in set {
            for &i in on.get(m).map(Vec::as_slice).unwrap_or(&[]) {
                // A copy on a machine being vacated is leaving too (decision 24: the copy a
                // drain placed elsewhere is the one that stays).
                let stays = copies
                    .get(&i)
                    .is_some_and(|c| c.iter().any(|x| !set.contains(x) && model.keeps(*x)));
                if stays || !seen.insert(i) {
                    continue;
                }
                if let Some(p) = model.version(i.0, i.1) {
                    out.push((i, p.request));
                }
            }
        }
        out.sort_by(|a, b| {
            (b.1.cpu_milli, b.1.memory_bytes, b.1.disk_bytes)
                .cmp(&(a.1.cpu_milli, a.1.memory_bytes, a.1.disk_bytes))
                .then_with(|| a.0.cmp(&b.0))
        });
        out
    };
    let none = BTreeSet::new();
    let mut chosen: BTreeSet<MachineId> = BTreeSet::new();
    for &m in candidates {
        if busy.contains(&m) || chosen.contains(&m) || !free.contains_key(&m) {
            continue;
        }
        let mut trial = chosen.clone();
        trial.insert(m);
        let pods = homeless(&trial);
        let need = pods.iter().fold((0u64, 0u64), |a, (_, q)| {
            (
                a.0.saturating_add(q.cpu_milli),
                a.1.saturating_add(q.memory_bytes),
            )
        });
        let gone = trial
            .iter()
            .filter_map(|x| free.get(x))
            .fold((0u64, 0u64), |a, f| {
                (a.0.saturating_add(f.0), a.1.saturating_add(f.1))
            });
        if need.0 > total.0.saturating_sub(gone.0) || need.1 > total.1.saturating_sub(gone.1) {
            continue;
        }
        if !pods.is_empty() {
            let mut rest = Fit::new(snap, &trial, &none);
            if !pods
                .iter()
                .all(|&((i, generation), _)| rest.place(i, generation).is_some())
            {
                continue;
            }
        }
        chosen = trial;
    }
    chosen
}

/// Bound the CPU work across leader terms. An old term may be cancelled while a
/// blocking job is running. Keeping its permit with the job also bounds that overlap.
pub(crate) async fn placement_work<T: Send + 'static>(
    work: impl FnOnce() -> T + Send + 'static,
) -> crate::Result<T> {
    static RUNNING: tokio::sync::Semaphore = tokio::sync::Semaphore::const_new(1);
    let permit = RUNNING.acquire().await.map_err(crate::Error::internal)?;
    crate::probe::blocking(move || {
        let _permit = permit;
        let started = std::time::Instant::now();
        let result = work();
        crate::probe::PLACEMENT_WORK.since(started);
        result
    })
    .await
    .map_err(crate::Error::internal)
}

/// The digest of every generation with a pod to place (G22): the one its committed
/// allocations run, the one its image is pinned to (every deploy pins its tags before it
/// commits), or the one stored when it was first placed. A generation without any is left out
/// and is not placed ([`unplaced_reason`] says so); no API writes one.
fn digests(
    state: &crate::state::StateReader,
    snap: &ClusterSnapshot,
    model: &Model<'_>,
) -> crate::Result<DigestMap> {
    let mut map = DigestMap::new();
    for r in &snap.allocations {
        map.entry((r.instance.app.clone(), r.instance.pod.clone(), r.generation))
            .or_insert_with(|| r.digest.clone());
    }
    for p in model.versions() {
        let (app, pod) = (p.app, p.pod.name.as_str());
        if !model.waits(p) {
            continue;
        }
        let key = (app.to_string(), pod.to_string(), p.generation);
        if map.contains_key(&key) {
            continue;
        }
        let digest = match pinned_digest(&p.pod.image) {
            Some(d) => Some(d),
            None => state.generation_digest(app, pod, p.generation)?,
        };
        map.extend(digest.map(|d| (key, d)));
    }
    Ok(map)
}

/// Leader task wrapping [`schedule`].
#[derive(Default)]
pub struct SchedulerTask {
    /// Nothing to place.
    quiet: crate::state::Quiet,
}

#[async_trait]
impl LeaderTask for SchedulerTask {
    fn name(&self) -> &'static str {
        "scheduler"
    }
    fn interval(&self, cfg: &crate::NodeConfig) -> Duration {
        cfg.scheduler_interval
    }
    fn wake_on_commit(&self) -> Option<crate::state::DispatchWake> {
        Some(crate::state::DispatchWake::Placement)
    }
    async fn start_term(&mut self, ctx: &LeaderContext) -> crate::Result<()> {
        liveness::register(ctx);
        Ok(())
    }
    async fn tick(&mut self, ctx: &LeaderContext) -> crate::Result<()> {
        let state = ctx.state.clone();
        let quiet = self.quiet.clone();
        let pass = placement_work(move || -> crate::Result<_> {
            let snap = state.snapshot()?;
            let mut expired = sandboxes::expired(&snap, now_ms());
            if quiet.covers(&snap) {
                return Ok((!expired.is_empty()).then_some((snap, expired)));
            }
            // Halted rollouts: what a drain moves for them (`Model::alloc_generation`). A
            // rollout that halts after this read is re-checked by `apply(Allocate)`.
            let rollouts = state.rollout_inputs()?;
            let trials = crate::state::trial::on_trial(&snap, &rollouts.trials);
            let model = Model::build(&snap)
                .with_failed_rollouts(rollouts.failed)
                .with_trials(trials);
            let commands = if sandboxes::pending(&snap) || model.versions().any(|p| model.waits(p))
            {
                let digests = digests(&state, &snap, &model)?;
                schedule_with(&snap, &model, &digests)
            } else {
                Vec::new()
            };
            expired.extend(commands);
            Ok(Some((snap, expired)))
        });
        let Some((snap, commands)) = pass.await?? else {
            return Ok(());
        };
        if commands.is_empty() {
            self.quiet.note(&snap);
            return Ok(());
        }
        let results = ctx.propose_each(commands.clone()).await;
        let mut first_err = None;
        // One summary per pass that proposed something: placements accepted and rejected
        // (with the first reason), transport errors.
        let (mut placed, mut rejected, mut lost) = (0u32, 0u32, 0u32);
        let mut first_rejection: Option<String> = None;
        for (cmd, res) in commands.into_iter().zip(results) {
            match (&cmd, &res) {
                (Command::Allocate { .. } | Command::AllocateSurge { .. }, Ok(Ok(_))) => {
                    placed += 1
                }
                (
                    Command::Allocate { instance, .. } | Command::AllocateSurge { instance, .. },
                    Ok(Err(e)),
                ) => {
                    rejected += 1;
                    first_rejection.get_or_insert_with(|| format!("{instance}: {e}"));
                }
                (_, Err(_)) => lost += 1,
                _ => {}
            }
            match (cmd, res) {
                (
                    Command::Allocate { instance, .. } | Command::AllocateSurge { instance, .. },
                    Ok(Err(e)),
                ) => {
                    // Stale snapshot or lost race: reconsidered next pass.
                    tracing::debug!(%instance, "allocate rejected: {e}");
                }
                (_, Err(e)) => {
                    first_err.get_or_insert(e);
                }
                _ => {}
            }
        }
        let line = format!(
            "SCHED pass: placed={placed} rejected={rejected} lost={lost} \
             first_rejection={first_rejection:?}"
        );
        if crate::probe::loud() {
            eprintln!("{line}");
        }
        tracing::debug!("{line}");
        match first_err {
            Some(e) => Err(e),
            None => Ok(()),
        }
    }
}
