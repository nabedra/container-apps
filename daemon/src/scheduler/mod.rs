//! Owner: C. Plan: Architecture ("Scheduling"), Protocol rules ("Machine state"), Tests T3.
//!
//! I/O-free scheduler: from a [`ClusterSnapshot`] and a clock, the `Allocate` commands for
//! pending instances. The 1.1.0 rules, in order (plan `cluster/app.md`, "Scheduling"):
//! 1. fit: CPU, memory and disk within the machine's allocatable
//!    ([`crate::state::machines::allocatable`]), local volume sizes counted as disk;
//! 2. architecture: the image supports the machine's (`app_decl.resolved_images`);
//! 3. data: the `volume_rule` hook (and G14 local persistent homes);
//! 4. spread an app's pods across machines, then across zones;
//! 5. among the machines left, pack onto the fullest.
//!
//! The 1.0.0 hard constraints (cells, selector, isolation, distinct machines) still filter
//! (no-ops for v2 declarations). No machine with room: the instance stays pending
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
pub(crate) mod volume_rule;

pub use digest::{DigestResolver, RuntimeResolver, pinned_digest};

use crate::leader::{LeaderContext, LeaderTask};
use crate::state::ClusterSnapshot;
use crate::types::*;
use async_trait::async_trait;
use model::{Model, PodModel};
use std::collections::{BTreeMap, BTreeSet};
use std::time::Duration;
use tokio::sync::{oneshot, watch};

/// The digest each pending instance will run, resolved by the leader before scheduling
/// (tag to digest via the registry). Keyed by (app, pod, generation).
pub type DigestMap = BTreeMap<PodKey, ImageDigest>;

/// (app, pod, generation).
type PodKey = (String, String, u64);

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
}

impl<'a> Slot<'a> {
    fn new(m: &'a MachineRecord, controller: bool, handler_reserve: &Quantity) -> Slot<'a> {
        Slot {
            m,
            allocatable: crate::state::machines::allocatable(&m.info, controller, handler_reserve),
            cpu: 0,
            memory: 0,
            disk: 0,
            gpu: 0,
            rows: 0,
            addresses: address_capacity(&m.block),
            apps: BTreeSet::new(),
            pods: BTreeMap::new(),
            app_iso: BTreeSet::new(),
            pod_iso: BTreeSet::new(),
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

    /// The constraints that depend on the machine alone, not on what runs there: the
    /// machines a pod may ever use. Rule 2 (architecture); cells and selectors only for
    /// 1.0.0 declarations (the v2 path materializes none).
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

    /// Rule 1 ("Fit") against what is available, rule 2, the data rule hook, and the 1.0.0
    /// hard constraints (`FreshTarget`). A machine never takes a pod over its allocatable.
    fn fits(&self, i: &InstanceId, p: &PodModel<'_>) -> bool {
        let a = &self.allocatable;
        let q = &p.request;
        // Capacity: CPU, memory, disk (only when the pod needs disk: a machine whose disk
        // came back smaller still takes diskless pods), GPU, pod addresses (G05).
        if self.rows >= self.addresses
            || self.cpu.saturating_add(q.cpu_milli) > a.cpu_milli
            || self.memory.saturating_add(q.memory_bytes) > a.memory_bytes
            || (q.disk_bytes > 0 && self.disk.saturating_add(q.disk_bytes) > a.disk_bytes)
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

    /// Fraction of CPU and memory reserved after placing `q` (0 for an unknown dimension).
    fn utilisation(&self, q: &Quantity) -> f64 {
        let a = &self.allocatable;
        let mut u = 0.0;
        if a.cpu_milli > 0 {
            u += (self.cpu.saturating_add(q.cpu_milli)) as f64 / a.cpu_milli as f64;
        }
        if a.memory_bytes > 0 {
            u += (self.memory.saturating_add(q.memory_bytes)) as f64 / a.memory_bytes as f64;
        }
        if self.addresses > 0 {
            u += 0.01 * (self.rows + 1) as f64 / self.addresses as f64;
        }
        u
    }
}

/// The candidate machines of one pass, in machine id order, with each app's pods per
/// failure domain.
struct Index<'a> {
    slots: Vec<Slot<'a>>,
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
            .filter(|m| take(m))
            .map(|m| Slot::new(m, snap.controllers.contains(&m.id), &snap.handler_reserve))
            .collect();
        slots.sort_by_key(|s| s.m.id);
        let pos: BTreeMap<MachineId, usize> =
            slots.iter().enumerate().map(|(n, s)| (s.m.id, n)).collect();
        let machines: BTreeMap<MachineId, &'a MachineRecord> =
            snap.machines.iter().map(|m| (m.id, m)).collect();
        let mut domains: BTreeMap<(Domain<'a>, &'a str, &'a str), u64> = BTreeMap::new();
        for r in &snap.allocations {
            // Spread counts every active copy, on any machine (a draining machine's copies
            // are leaving and do not count).
            if r.state == AllocationState::Active
                && let Some(m) = machines.get(&r.machine)
                && m.state == OperationalState::Active
            {
                *domains
                    .entry((domain(m), r.instance.app.as_str(), r.instance.pod.as_str()))
                    .or_default() += 1;
            }
            let Some(&n) = pos.get(&r.machine) else {
                continue;
            };
            let (q, iso, cpu) = model
                .pod_of(&r.instance)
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
                    (cpu, r.memory_bytes)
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
        // Local persistent volumes keep their disk reserved on the machine storing them
        // while their replica runs elsewhere or not at all, retained volumes of removed apps
        // included (P7: the same rows as the apply-side `machines::homed_volume_disk`; a
        // replica with a row there counts the volumes its pod mounts in its own request, and
        // only the ones it no longer mounts, such as a dropped retained declaration, here).
        for (i, home, bytes, unmounted) in &snap.volume_home_disk {
            let Some(&n) = pos.get(home) else {
                continue;
            };
            let bytes = if model.rows_of(i).iter().any(|r| r.machine == *home) {
                *unmounted
            } else {
                *bytes
            };
            if let Some(slot) = slots.get_mut(n) {
                slot.disk = slot.disk.saturating_add(bytes);
            }
        }
        Index { slots, domains }
    }

    /// The best machine for `i` (plan `cluster/app.md`, rules in order): among the machines
    /// that fit (rules 1-3), the one with the fewest replicas of this pod (rule 4, spread
    /// across machines), then the fewest in its failure domain (rule 4, across zones; a
    /// machine without a zone is its own domain), then the fullest (rule 5, pack across
    /// apps). Ties go to the lower id.
    fn best(&self, i: &InstanceId, p: &PodModel<'_>) -> Option<usize> {
        let key = (i.app.as_str(), i.pod.as_str());
        let mut best: Option<(usize, u64, u64, f64)> = None;
        for (n, s) in self.slots.iter().enumerate() {
            if !s.fits(i, p) {
                continue;
            }
            let here = s.pods.get(&key).map_or(0, |o| o.len() as u64);
            let zone = self
                .domains
                .get(&(domain(s.m), key.0, key.1))
                .copied()
                .unwrap_or(0);
            let util = s.utilisation(&p.request);
            let better = match &best {
                None => true,
                Some((_, bh, bz, bu)) => {
                    (here, zone) < (*bh, *bz) || ((here, zone) == (*bh, *bz) && util > *bu)
                }
            };
            if better {
                best = Some((n, here, zone, util));
            }
        }
        best.map(|(n, ..)| n)
    }

    /// The slot of machine `id`, if it is a candidate.
    fn slot_of(&self, id: MachineId) -> Option<usize> {
        self.slots.iter().position(|s| s.m.id == id)
    }

    /// Reserves one replica of `p` on slot `n` for the rest of the pass.
    fn reserve(&mut self, n: usize, p: &'a PodModel<'a>, ordinal: u32) {
        if let Some(slot) = self.slots.get_mut(n) {
            slot.add(
                p.app,
                p.pod.name.as_str(),
                ordinal,
                p.request.cpu_milli,
                p.request.memory_bytes,
                p.request,
                p.placement.isolation,
            );
            *self
                .domains
                .entry((domain(slot.m), p.app, p.pod.name.as_str()))
                .or_default() += 1;
        }
    }
}

/// One pass over the pending instances: the placements it makes and the instances that fit
/// on no machine. `digests: None` treats every image as resolved (a dry run).
struct Pass<'s> {
    placed: Vec<(InstanceId, MachineId, u64)>,
    unplaced: Vec<(InstanceId, &'s PodModel<'s>)>,
    /// (1.2.3) Instances a label quota holds back, with the reason (`state::quota`). Not a
    /// shortage: no machine would place them.
    over_quota: BTreeMap<InstanceId, String>,
}

fn pass<'s>(
    snap: &'s ClusterSnapshot,
    model: &'s Model<'s>,
    index: &mut Index<'s>,
    digests: Option<&DigestMap>,
) -> Pass<'s> {
    // Most constrained first: a pod that only a few machines admit (architecture, and the
    // 1.0.0 selector and cells) is placed before pods that may go anywhere, so a pod free to
    // choose never takes the last room on the only machines a constrained pod can use.
    // Among pods that admit as many machines, an `app`- or `pod`-isolated one goes first
    // (G06). Ties keep app, pod order.
    let mut pods: Vec<((usize, bool), &PodModel<'_>)> = model
        .all_pods()
        .filter(|p| p.replicas > 0)
        .map(|p| {
            let admitted = index.slots.iter().filter(|s| s.admits(p)).count();
            let shared = p.placement.isolation == Isolation::Shared;
            ((admitted, shared), p)
        })
        .collect();
    pods.sort_by_key(|(k, _)| *k);
    // RES-008: what each app with a quota holds; an instance that would exceed its app's
    // quota stays Pending, and is no shortage (`apply` re-checks committed rows).
    let mut quotas: BTreeMap<&str, ((Option<u64>, Option<u64>), (u64, u64))> = snap
        .apps
        .iter()
        .filter_map(|a| {
            crate::state::quota_limits(a)
                .map(|(cpu, memory, _)| (a.name.as_str(), ((cpu, memory), (0, 0))))
        })
        .collect();
    for a in &snap.allocations {
        if let Some((_, held)) = quotas.get_mut(a.instance.app.as_str()) {
            held.0 = held.0.saturating_add(a.cpu_milli);
            held.1 = held.1.saturating_add(a.memory_bytes);
        }
    }
    // 1.2.3: what each label group holds, plus the pods this pass places (`state::quota`).
    let mut book = snap.quotas.clone();
    let mut out = Pass {
        placed: Vec::new(),
        unplaced: Vec::new(),
        over_quota: BTreeMap::new(),
    };
    for (_, p) in pods {
        let (app, pod) = (p.app, p.pod.name.as_str());
        let need = (!book.is_empty()).then(|| crate::state::quota::need(p.pod.resources.as_ref()));
        // DependsOnOrder: a dependent pod is placed only once its dependencies are ready.
        if !model.deps_ready(p) {
            continue;
        }
        if digests
            .is_some_and(|d| !d.contains_key(&(app.to_string(), pod.to_string(), p.generation)))
        {
            continue; // not resolved yet: not a shortage, try next pass
        }
        // AtMostOneSurge: one instance of a stateless pod holds two generations at a time.
        let mut surging = model.surging(app, pod);
        // The first replacement that fits nowhere: the one surge pod the rollout waits for.
        // Later ordinals are still tried (one may fit elsewhere and surge instead), but while
        // no surge is placed only this one counts as unplaced, not one per replica.
        let mut waiting_surge = None;
        for ordinal in 0..p.replicas {
            let i = InstanceId::new(app, pod, ordinal);
            // The pod's generation, or an older one a drain moves under a halted rollout.
            let Some(generation) = model.alloc_generation(&i) else {
                continue;
            };
            let replaces = !model.rows_of(&i).is_empty();
            if replaces && surging {
                continue;
            }
            if let Some(((cpu, memory), held)) = quotas.get(app)
                && (cpu.is_some_and(|l| held.0.saturating_add(p.request.cpu_milli) > l)
                    || memory.is_some_and(|l| held.1.saturating_add(p.request.memory_bytes) > l))
            {
                continue;
            }
            // 1.2.3: no placement takes a label group of the app over its quota; the pod
            // stays pending, and it is no shortage.
            if let Some(why) = need.as_ref().and_then(|n| book.blocked(&i, n)) {
                out.over_quota.insert(i, why);
                continue;
            }
            // G14 (rule 3, data): an ordinal whose local persistent volume holds data on a
            // machine goes back to that machine only; while it cannot (not eligible, or
            // full) it waits. That is not a shortage another machine could answer.
            let chosen = match model.home(&i) {
                Some(home) => match index.slot_of(home) {
                    Some(n) if index.slots.get(n).is_some_and(|s| s.fits(&i, p)) => Some(n),
                    _ => continue,
                },
                None => index.best(&i, p),
            };
            match chosen {
                Some(n) => {
                    let machine = index.slots[n].m.id;
                    // Reserve in the index so later instances of this pass see it.
                    index.reserve(n, p, ordinal);
                    if let Some(n) = &need {
                        book.add(&i, n);
                    }
                    out.placed.push((i, machine, generation));
                    if let Some((_, held)) = quotas.get_mut(app) {
                        held.0 = held.0.saturating_add(p.request.cpu_milli);
                        held.1 = held.1.saturating_add(p.request.memory_bytes);
                    }
                    surging |= replaces;
                }
                None if replaces => {
                    waiting_surge.get_or_insert((i, p));
                }
                None => out.unplaced.push((i, p)),
            }
        }
        if !surging {
            out.unplaced.extend(waiting_surge);
        }
    }
    out
}

/// The `Allocate` commands to propose. Instances that fit nowhere stay pending; the
/// shortage episodes (`state::shortage`) report them. `pod.scheduled` is emitted by
/// `apply(Allocate)` in the committing entry, so a rejected proposal never produces one.
pub fn schedule(snap: &ClusterSnapshot, digests: &DigestMap, now: Millis) -> Vec<Command> {
    schedule_with(snap, digests, BTreeSet::new(), now)
}

/// [`schedule`] knowing the halted rollouts, (app, pod, generation) of `rollout_state`
/// `failed` (the scheduler task's pass): a halted rollout places no more copies of its
/// generation in slots an older copy serves, and a drain moves that older copy
/// ([`Model::alloc_generation`]).
pub fn schedule_with(
    snap: &ClusterSnapshot,
    digests: &DigestMap,
    failed: BTreeSet<(String, String, u64)>,
    _now: Millis,
) -> Vec<Command> {
    let model = Model::build(snap).with_failed_rollouts(failed);
    // Decision 56: no new placement on a machine the leader does not know alive.
    let mut index = Index::build(snap, &model, |m| snap.placeable(m));
    let result = pass(snap, &model, &mut index, Some(digests));
    let mut out = Vec::new();
    for (i, machine, generation) in result.placed {
        let Some(digest) = digests.get(&(i.app.clone(), i.pod.clone(), generation)) else {
            continue;
        };
        out.push(Command::Allocate {
            instance: i,
            machine,
            generation,
            digest: digest.clone(),
        });
    }
    out
}

/// Instances that should exist (desired) but have no allocation at their current
/// generation and may get one now (`NeedsAlloc`: a stateful instance waits for its old copy
/// to be gone, a stateless one waits while another instance of its pod is surging).
pub fn pending(snap: &ClusterSnapshot) -> Vec<InstanceId> {
    let model = Model::build(snap);
    pending_in(&model)
}

fn pending_in(model: &Model<'_>) -> Vec<InstanceId> {
    let mut out = Vec::new();
    for p in model.all_pods() {
        let (app, pod) = (p.app, p.pod.name.as_str());
        let surging = model.surging(app, pod);
        for ordinal in 0..p.replicas {
            let i = InstanceId::new(app, pod, ordinal);
            if model.needs_alloc_ignoring_surge(&i) && !(surging && !model.rows_of(&i).is_empty()) {
                out.push(i);
            }
        }
    }
    out
}

// ───────────────────────────── 1.1.0 (P6): room and fit for other packages ─────────────────────────────

/// A pod that is pending because no machine has room for it (no other reason: a stopped
/// app, a local volume on an unavailable machine or a quota are not counted).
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

/// The reason a pod that fits nowhere is pending.
pub fn lacks_room_reason(request: &Quantity, architectures: &[String]) -> String {
    let mut s = format!(
        "no machine has room: needs {} CPU, {} memory, {} disk",
        request.cpu_milli as f64 / 1000.0,
        crate::v2::units::canonical_size(request.memory_bytes),
        crate::v2::units::canonical_size(request.disk_bytes),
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
    let mut index = Index::build(snap, &model, MachineRecord::eligible);
    let result = pass(snap, &model, &mut index, None);
    result
        .unplaced
        .into_iter()
        .map(|(i, p)| {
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
                required_zone: volume_rule::required_zone(&i, p).map(str::to_string),
                instance: i,
            }
        })
        .collect()
}

/// A pod of an app that should run and has no machine (v2.md §9: a `Pod` with
/// `machine_id: null`, status `pending`).
#[derive(Clone, Debug, PartialEq)]
pub struct Unplaced {
    pub resources: crate::v2::wire::PodResources,
    pub instance: InstanceId,
    /// The pod's current generation.
    pub generation: u64,
    /// The pinned image it will run.
    pub image: String,
    /// Why it has no machine yet, for a user to act on.
    pub reason: String,
}

/// The reason of a pod that fits and is simply not placed yet (the scheduler's next pass, an
/// image digest still being resolved, a dependency or quota of a 1.0.0 declaration).
const AWAITING_PLACEMENT: &str = "waiting to be placed on a machine";

/// The pods of `pod` of `app` that should run and have no placement, by slot, with why each
/// waits (decision 31). The same pods `AppStatus.pending_pods` counts
/// (`state::deploy::target_status`): every wanted slot with no allocation at all, plus,
/// during a rollout while no surge pod is placed, the one surge pod the rollout waits for
/// (the lowest slot still on an older generation; a slot with a persistent volume is replaced
/// in place and waits for its old copy to be gone, after which it is an empty slot). A stopped
/// app wants no pod. Read-only: one dry scheduling pass over `snap` (every image resolved).
/// `at_maximum` is the `MachineScale` maximum when the cluster is at it
/// (`state::shortage::at_maximum`): a pod short of room then says so.
pub fn unplaced(
    snap: &ClusterSnapshot,
    app: &str,
    pod: &str,
    at_maximum: Option<u64>,
) -> Vec<Unplaced> {
    let model = Model::build(snap);
    let Some(p) = model.pod(app, pod) else {
        return Vec::new();
    };
    let mut wanted: Vec<InstanceId> = Vec::new();
    let mut surge: Option<InstanceId> = None;
    for ordinal in 0..p.replicas {
        let i = InstanceId::new(app, pod, ordinal);
        let rows = model.rows_of(&i);
        if rows.is_empty() {
            wanted.push(i);
        } else if !p.stateful && !rows.iter().any(|r| r.generation == p.generation) {
            surge.get_or_insert(i);
        }
    }
    if !model.surging(app, pod) {
        wanted.extend(surge);
    }
    if wanted.is_empty() {
        return Vec::new();
    }
    wanted.sort();
    // The reasons name the committed eligible machines; the dry pass places like the
    // scheduler, on the machines known alive (decision 56).
    let index = Index::build(snap, &model, MachineRecord::eligible);
    let mut dry = Index::build(snap, &model, |m| snap.placeable(m));
    let dry = pass(snap, &model, &mut dry, None);
    let short: BTreeSet<InstanceId> = dry.unplaced.into_iter().map(|(i, _)| i).collect();
    let over_quota = dry.over_quota;
    wanted
        .into_iter()
        .map(|i| Unplaced {
            resources: crate::v2::wire::PodResources::from_template(p.pod.resources.as_ref()),
            reason: {
                let mut reason =
                    unplaced_reason(&model, &index, &snap.not_alive, &short, &i, p, at_maximum);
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
    let q = &p.request;
    let needs = format!(
        "needs {} CPU, {} memory, {} disk",
        q.cpu_milli as f64 / 1000.0,
        crate::v2::units::canonical_size(q.memory_bytes),
        crate::v2::units::canonical_size(q.disk_bytes),
    );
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
    if let Some(home) = model.home(i) {
        return match index.slot_of(home).and_then(|n| index.slots.get(n)) {
            // The machine is no member any more (a forced removal, or a machine of the cluster
            // a restore came from): the data is gone with it (v2.md §11.14, FT-304).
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
                format!("no room on machine {home}, which holds its local volume: {needs}")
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
                "no machine known to be alive has room ({needs}); {noun} {} {verb} not \
                 answering",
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

    /// Whether `instance` (of a pod that exists) could go on `machine` now (rules 1-3).
    pub fn fits(&self, instance: &InstanceId, machine: MachineId) -> bool {
        let Some(p) = self.model.pod_of(instance) else {
            return false;
        };
        self.index
            .slot_of(machine)
            .and_then(|n| self.index.slots.get(n))
            .is_some_and(|s| s.fits(instance, p))
    }

    /// Places `instance` on the best candidate under the scheduling rules and reserves its
    /// room there; `None` when no candidate fits.
    pub fn place(&mut self, instance: &InstanceId) -> Option<MachineId> {
        let p: &PodModel<'_> = self.model.pod_of(instance)?;
        let n = match self.model.home(instance) {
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
        let (app, pod, request, iso) =
            (p.app, p.pod.name.as_str(), p.request, p.placement.isolation);
        if let Some(slot) = self.index.slots.get_mut(n) {
            slot.add(
                app,
                pod,
                instance.ordinal,
                request.cpu_milli,
                request.memory_bytes,
                request,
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
    let mut copies: BTreeMap<&InstanceId, BTreeSet<MachineId>> = BTreeMap::new();
    let mut on: BTreeMap<MachineId, Vec<&InstanceId>> = BTreeMap::new();
    let mut busy: BTreeSet<MachineId> = BTreeSet::new();
    for r in &snap.allocations {
        if r.state != AllocationState::Active {
            continue;
        }
        if model.pod_of(&r.instance).is_none() {
            busy.insert(r.machine);
            continue;
        }
        if !model.desired(&r.instance) {
            continue;
        }
        copies.entry(&r.instance).or_default().insert(r.machine);
        on.entry(r.machine).or_default().push(&r.instance);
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
    let homeless = |set: &BTreeSet<MachineId>| -> Vec<(&InstanceId, Quantity)> {
        let mut out: Vec<(&InstanceId, Quantity)> = Vec::new();
        let mut seen = BTreeSet::new();
        for m in set {
            for &i in on.get(m).map(Vec::as_slice).unwrap_or(&[]) {
                // A copy on a machine being vacated is leaving too (decision 24: the copy a
                // drain placed elsewhere is the one that stays).
                let stays = copies
                    .get(i)
                    .is_some_and(|c| c.iter().any(|x| !set.contains(x) && model.keeps(*x)));
                if stays || !seen.insert(i) {
                    continue;
                }
                if let Some(p) = model.pod_of(i) {
                    out.push((i, p.request));
                }
            }
        }
        out.sort_by(|a, b| {
            (b.1.cpu_milli, b.1.memory_bytes, b.1.disk_bytes)
                .cmp(&(a.1.cpu_milli, a.1.memory_bytes, a.1.disk_bytes))
                .then_with(|| a.0.cmp(b.0))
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
            if !pods.iter().all(|(i, _)| rest.place(i).is_some()) {
                continue;
            }
        }
        chosen = trial;
    }
    chosen
}

/// How long one tag resolution may take, and how long a failed one waits before a retry.
const RESOLVE_TIMEOUT: Duration = Duration::from_secs(120);
const RESOLVE_RETRY_MS: i64 = 30_000;
/// Lookups at once in one registry. A registry that is stuck fills only its own share.
const RESOLVE_PER_REGISTRY: usize = 4;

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

/// A running registry lookup of one image. Dropping it ends it.
struct Lookup {
    /// The pods it answers for: those that wanted the image when it started. A later deploy
    /// of the same tag asks again, so it never runs what the tag meant before it.
    pods: BTreeSet<PodKey>,
    answer: oneshot::Receiver<crate::Result<ImageDigest>>,
    task: tokio::task::AbortHandle,
}

impl Drop for Lookup {
    fn drop(&mut self) {
        self.task.abort();
    }
}

/// Leader task wrapping [`schedule`]. Resolves digests through [`LeaderContext::resolver`]
/// once per (app, pod, generation): the digest of an existing allocation of that generation
/// first, then a pinned `@sha256:` reference, then the registry (G22). A registry lookup
/// runs beside the passes and wakes the next one, so it delays only the pods that wait for it.
#[derive(Default)]
pub struct SchedulerTask {
    resolved: DigestMap,
    /// Do not retry before.
    failed: BTreeMap<PodKey, Millis>,
    /// By image. They end with the term, which drops this task.
    lookups: BTreeMap<String, Lookup>,
    /// Starts a pass: a commit, or the answer of a lookup.
    wake: watch::Sender<()>,
}

impl SchedulerTask {
    /// Takes the answers of the lookups that ended.
    fn collect_lookups(&mut self) {
        let now = now_ms();
        let (resolved, failed) = (&mut self.resolved, &mut self.failed);
        self.lookups.retain(|image, lookup| {
            let answer = match lookup.answer.try_recv() {
                Ok(answer) => answer,
                Err(oneshot::error::TryRecvError::Empty) => return true,
                Err(oneshot::error::TryRecvError::Closed) => {
                    Err(crate::Error::internal("digest resolution stopped"))
                }
            };
            for key in std::mem::take(&mut lookup.pods) {
                match &answer {
                    Ok(d) => {
                        failed.remove(&key);
                        resolved.insert(key, d.clone());
                    }
                    Err(e) => {
                        tracing::warn!(app = %key.0, pod = %key.1, image = %image, "cannot resolve image digest: {e}");
                        failed.insert(key, now + RESOLVE_RETRY_MS);
                    }
                }
            }
            false
        });
    }

    /// Starts the lookups `wanted` asks for, one per image at a time and at most
    /// [`RESOLVE_PER_REGISTRY`] per registry. The rest start when one of those ends.
    fn start_lookups(&mut self, ctx: &LeaderContext, wanted: BTreeMap<PodKey, String>) {
        let mut busy: BTreeMap<String, usize> = BTreeMap::new();
        for image in self.lookups.keys() {
            *busy
                .entry(digest::image_host(image).to_string())
                .or_default() += 1;
        }
        let mut images: BTreeMap<String, BTreeSet<PodKey>> = BTreeMap::new();
        for (key, image) in wanted {
            images.entry(image).or_default().insert(key);
        }
        let mut images: Vec<_> = images.into_iter().collect();
        // Never asked first, then the longest since it failed: every image gets its turn.
        images.sort_by_key(|(_, pods)| pods.iter().map(|key| self.failed.get(key).copied()).min());
        for (image, pods) in images {
            let busy = busy
                .entry(digest::image_host(&image).to_string())
                .or_default();
            if *busy >= RESOLVE_PER_REGISTRY || self.lookups.contains_key(&image) {
                continue;
            }
            *busy += 1;
            let (resolver, wake) = (ctx.resolver.clone(), self.wake.clone());
            let app = pods.first().map(|key| key.0.clone()).unwrap_or_default();
            let (tx, answer) = oneshot::channel();
            let reference = image.clone();
            let task = tokio::spawn(async move {
                let answer =
                    tokio::time::timeout(RESOLVE_TIMEOUT, resolver.resolve(&app, &reference))
                        .await
                        .unwrap_or_else(|_| {
                            Err(crate::Error::unavailable("digest resolution timed out"))
                        });
                let _ = tx.send(answer);
                wake.send_replace(());
            })
            .abort_handle();
            self.lookups.insert(image, Lookup { pods, answer, task });
        }
    }

    async fn digests(
        &mut self,
        ctx: &LeaderContext,
    ) -> crate::Result<(ClusterSnapshot, DigestMap)> {
        self.collect_lookups();
        let state = ctx.state.clone();
        let mut resolved = self.resolved.clone();
        let failed = self.failed.clone();
        let mut looking: BTreeSet<PodKey> = self
            .lookups
            .values()
            .flat_map(|l| l.pods.iter().cloned())
            .collect();
        let (snap, map, wanted, resolved, looking) = placement_work(move || {
            let snap = state.snapshot()?;
            let now = now_ms();
            let mut map = resolved.clone();
            for r in &snap.allocations {
                map.entry((r.instance.app.clone(), r.instance.pod.clone(), r.generation))
                    .or_insert_with(|| r.digest.clone());
            }
            let model = Model::build(&snap);
            // A newer deploy, a stop or a removal ends the wait for the older one's image.
            looking.retain(|(app, pod, generation)| {
                model
                    .pod(app, pod)
                    .is_some_and(|p| p.generation == *generation && p.replicas > 0)
            });
            let mut wanted = BTreeMap::new();
            for i in pending_in(&model) {
                let Some(p) = model.pod_of(&i) else {
                    continue;
                };
                let key = (i.app.clone(), i.pod.clone(), p.generation);
                // One lookup per (app, pod, generation), not one per pending instance.
                if map.contains_key(&key)
                    || wanted.contains_key(&key)
                    || looking.contains(&key)
                    || failed.get(&key).is_some_and(|t| *t > now)
                {
                    continue;
                }
                // G22: a committed digest wins over a fresh resolution even after its
                // generation's allocation rows have all been deleted.
                match state.generation_digest(&i.app, &i.pod, p.generation) {
                    Ok(Some(d)) => {
                        map.insert(key.clone(), d.clone());
                        resolved.insert(key, d);
                        continue;
                    }
                    Ok(None) => {}
                    Err(e) => {
                        tracing::debug!(app = %i.app, pod = %i.pod, "generation digest unreadable: {e}");
                        continue;
                    }
                }
                if let Some(d) = pinned_digest(&p.pod.image) {
                    map.insert(key.clone(), d.clone());
                    resolved.insert(key, d);
                    continue;
                }
                wanted.insert(key, p.pod.image.clone());
            }
            Ok::<_, crate::Error>((snap, map, wanted, resolved, looking))
        })
        .await??;
        self.resolved = resolved;
        self.lookups.retain(|_, lookup| {
            lookup.pods.retain(|key| looking.contains(key));
            !lookup.pods.is_empty()
        });
        self.start_lookups(ctx, wanted);
        Ok((snap, map))
    }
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
    /// Commits, and the answers of the lookups. The forwarding task ends with the term (when
    /// the task loop drops the receiver).
    fn wake_updates(&self, ctx: &LeaderContext) -> Option<watch::Receiver<()>> {
        let mut commits = self
            .wake_on_commit()
            .map(|wake| ctx.state.dispatch_changes(wake))?;
        let (wake, updates) = (self.wake.clone(), self.wake.subscribe());
        tokio::spawn(async move {
            loop {
                tokio::select! {
                    _ = wake.closed() => return,
                    r = commits.changed() => {
                        if r.is_err() {
                            return;
                        }
                        wake.send_replace(());
                    }
                }
            }
        });
        Some(updates)
    }
    async fn start_term(&mut self, ctx: &LeaderContext) -> crate::Result<()> {
        self.resolved.clear();
        self.failed.clear();
        self.lookups.clear();
        liveness::register(ctx);
        Ok(())
    }
    async fn tick(&mut self, ctx: &LeaderContext) -> crate::Result<()> {
        let (snap, digests) = self.digests(ctx).await?;
        let now = now_ms();
        let state = ctx.state.clone();
        let commands = placement_work(move || -> crate::Result<Vec<Command>> {
            // Halted rollouts: what a drain moves for them (`Model::alloc_generation`). A
            // rollout that halts after this read is re-checked by `apply(Allocate)`.
            let failed = state.failed_rollouts()?;
            Ok(schedule_with(&snap, &digests, failed, now))
        })
        .await??;
        if commands.is_empty() {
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
                (Command::Allocate { .. }, Ok(Ok(_))) => placed += 1,
                (Command::Allocate { instance, .. }, Ok(Err(e))) => {
                    rejected += 1;
                    first_rejection.get_or_insert_with(|| format!("{instance}: {e}"));
                }
                (_, Err(_)) => lost += 1,
                _ => {}
            }
            match (cmd, res) {
                // `pod.scheduled` is emitted by `apply(Allocate)` in the same entry.
                (Command::Allocate { .. }, Ok(Ok(_))) => {}
                (Command::Allocate { instance, .. }, Ok(Err(e))) => {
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
