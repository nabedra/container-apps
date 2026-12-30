//! Owner: C. The desired workload, read from a [`ClusterSnapshot`] once per pass and shared
//! by the scheduler and the cluster reconciler. Plain lookups, no I/O.
//!
//! Spec names (`archive/design-review-2026-12-07:specs/allocation/Allocation.tla`): `desired`, `gen`, `Stateful`, `RowsOf`,
//! `RunningAt` (here: an active row whose committed status is `ready`), `NeedsAlloc`,
//! `InTransition`.

use crate::state::ClusterSnapshot;
use crate::state::steps::Stage;
use crate::state::trial::{Trial, TrialKey};
use crate::types::*;
use std::collections::{BTreeMap, BTreeSet};

static ANYWHERE: std::sync::LazyLock<Placement> = std::sync::LazyLock::new(Placement::default);

/// One pod at its committed generation, or the version before that stands beside it.
pub(crate) struct PodModel<'a> {
    pub app: &'a str,
    pub pod: &'a Pod,
    pub generation: u64,
    /// The pod's placement, or its app's.
    pub placement: &'a Placement,
    /// Mounts a persistent volume: updates in place, never reallocated automatically.
    pub stateful: bool,
    /// Desired replica count; 0 when the pod or its app is stopped.
    pub replicas: u32,
    /// How many of them this version has: fewer than `replicas` for the wanted version at a step
    /// of its rollout, and none once it failed (`state/steps.rs`).
    pub slots: u32,
    /// (1.2.12) The wanted version and the one before have slots of their own: up to this
    /// generation a copy is of the version before. `None`: they share the slots.
    pub reserve: Option<u64>,
    /// (1.2.12) What the version before is there for.
    pub stage: Stage,
    /// (1.2.12) A failed rollout of an app without a route may have replaced a pod before it
    /// failed, and that one works on: its slot is not empty.
    pub mixed: bool,
    /// (1.2.12) The version before, while it has slots of its own.
    pub before: Option<Box<PodModel<'a>>>,
    /// (1.3.1) During the update of a pod with a disk, and after it failed: the slots that are for
    /// this version (`state/disk_slots.rs`). `None`: all.
    pub own: Option<BTreeSet<u32>>,
    /// (1.3.1) The older versions that have the other ones.
    pub older: Vec<PodModel<'a>>,
    /// What one replica counts for: `cpu`/`memory` ([`crate::state::least`]), and as disk its own
    /// request plus the declared `size` of its local volumes (rule 1, "Fit").
    pub request: Quantity,
    /// Architectures its image supports (rule 2); `None` or empty: any.
    pub platforms: Option<&'a [String]>,
    /// Rule 3 (P7): slot -> the zone of the external disk it mounts (`volume_rule`). extend here: P7
    pub volume_zones: BTreeMap<u32, &'a str>,
    /// The volumes it mounts that wait for their handler or failed: slot (`None`: every slot) and why
    /// (`volume_rule`).
    pub volume_waits: Vec<(Option<u32>, &'a str)>,
}

impl<'a> PodModel<'a> {
    /// The versions of this pod that have slots, this one last.
    pub fn versions(&self) -> impl Iterator<Item = &PodModel<'a>> {
        let older = self.before.as_deref().into_iter().chain(&self.older);
        older.chain([self])
    }

    /// Whether a copy of `generation` takes a slot of this version.
    pub fn owns(&self, generation: u64) -> bool {
        match self.reserve {
            None => true,
            Some(before) if self.generation <= before => generation <= before,
            Some(_) => generation == self.generation,
        }
    }

    /// Whether `r` fills a slot of this version.
    pub fn fills(&self, r: &AllocationRecord) -> bool {
        self.owns(r.generation)
            || (self.mixed
                && r.state == AllocationState::Active
                && r.status == CommittedStatus::Ready)
    }

    /// Rule 2, "Architecture": the image supports the machine's architecture.
    pub fn runs_on(&self, m: &MachineRecord) -> bool {
        match self.platforms {
            Some(p) if !p.is_empty() => {
                let arch = machine_architecture(&m.info);
                p.iter().any(|a| *a == arch)
            }
            _ => true,
        }
    }
}

/// The wire architecture of a machine (`amd64`, `arm64`, else the raw name).
pub(crate) fn machine_architecture(info: &MachineInfo) -> String {
    info.facts
        .arch
        .clone()
        .unwrap_or_else(|| crate::machine::facts::architecture(&info.architecture))
}

/// The disk the local volumes mounted by `pod` reserve. `volume`
/// finds a volume by name in the pod's app, then at the top level.
pub(crate) fn local_volume_disk<'v>(pod: &Pod, volume: impl Fn(&str) -> Option<&'v Volume>) -> u64 {
    pod.mounts
        .iter()
        .filter_map(|m| volume(&m.volume))
        .map(|v| crate::state::machines::local_volume_size(v).0)
        .fold(0, u64::saturating_add)
}

pub(crate) struct Model<'a> {
    /// One voluntary relocation per pod. Only its source and target need to
    /// change, and no existing copy is removed while the new one starts.
    pub moves: BTreeMap<InstanceId, &'a str>,
    pub zones: &'a crate::state::zones::Policy,
    /// app -> pod -> model.
    pods: BTreeMap<&'a str, BTreeMap<&'a str, PodModel<'a>>>,
    /// Committed rows per instance, by generation.
    pub rows: BTreeMap<&'a InstanceId, Vec<&'a AllocationRecord>>,
    pub machines: BTreeMap<MachineId, &'a MachineRecord>,
    /// G14: instance -> its local persistent volumes, each with the machine its data lives on.
    homes: BTreeMap<&'a InstanceId, Vec<(&'a str, MachineId)>>,
    /// Halted rollouts (rule 4), (app, pod, generation): set by the scheduler's own pass
    /// ([`Model::with_failed_rollouts`]); empty for every other reader.
    failed: BTreeSet<(String, String, u64)>,
    /// New versions beside the version before ([`Model::with_trials`]); empty for readers that
    /// neither place nor retire.
    trials: BTreeMap<TrialKey, Trial>,
}

/// Resolved requests of a pod: `requests` when given, else the simple form. A malformed size
/// counts as zero here; declaration validation and `apply` reject it.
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
        // `pod`: the wanted one, or what the version before runs.
        let model_of = |app_name: &'a String, pod: &'a Pod, generation: u64| {
            let app = apps.get(app_name.as_str()).copied();
            let placement = pod
                .placement
                .as_ref()
                .or_else(|| app.map(|a| &a.placement))
                .unwrap_or(&ANYWHERE);
            let stateful = pod.mounts.iter().any(|m| {
                volumes
                    .get(&(app_name.as_str(), m.volume.as_str()))
                    .is_some_and(|v| v.is_persistent())
            });
            let volume_disk = local_volume_disk(pod, |name| {
                volumes
                    .get(&(app_name.as_str(), name))
                    .or_else(|| volumes.get(&("", name)))
                    .copied()
            });
            let mut request = snap.counting.of(pod_request(pod));
            request.disk_bytes = request.disk_bytes.saturating_add(volume_disk);
            let platforms = snap
                .image_platforms
                .get(app_name.as_str())
                .and_then(|m| m.get(&pod.image))
                .map(Vec::as_slice);
            let mut volume_zones = BTreeMap::new();
            let mut volume_waits = Vec::new();
            if pod.name == crate::state::volumes::MAIN_POD {
                for (_, volume, slot, zone) in
                    snap.volume_zones.range(|(app, ..)| app.cmp(app_name))
                {
                    if pod.mounts_volume(volume) {
                        volume_zones.entry(*slot).or_insert(zone.as_str());
                    }
                }
                for w in &snap.volume_waits {
                    if w.app == *app_name && pod.mounts_volume(&w.volume) {
                        volume_waits.push((w.slot, w.why.as_str()));
                    }
                }
            }
            let replicas = if app.is_some_and(|a| a.stopped) {
                0
            } else {
                pod.replicas
            };
            PodModel {
                app: app_name.as_str(),
                pod,
                generation,
                placement,
                stateful,
                replicas,
                slots: replicas,
                reserve: None,
                stage: Stage::Replaced,
                mixed: false,
                before: None,
                own: None,
                older: Vec::new(),
                request,
                platforms,
                volume_zones,
                volume_waits,
            }
        };
        for (app_name, pod, generation) in &snap.pods {
            let mut p = model_of(app_name, pod, *generation);
            if let Some(v) = snap.versions_of(app_name, &pod.name)
                && let Some(before) = &v.before
                && let Some(slots) = v.new_pods(p.generation, p.replicas)
            {
                let mut old = model_of(app_name, &before.pod, before.generation);
                let routed = |(app, r): &(String, Route)| {
                    app == app_name || r.app.as_deref() == Some(app_name.as_str())
                };
                let stage = v.stage(p.generation);
                (old.replicas, old.slots) = (p.replicas, p.replicas);
                (old.reserve, old.stage) = (Some(before.generation), stage);
                old.mixed = stage == Stage::Failed && !snap.routes.iter().any(routed);
                p.slots = slots;
                (p.reserve, p.stage) = (Some(before.generation), stage);
                p.before = Some(Box::new(old));
            }
            let slots = snap.disk_slots_of(app_name, &pod.name);
            if !slots.is_empty() {
                let mut own: BTreeSet<u32> = (0..p.replicas).collect();
                for (ordinal, slot) in slots {
                    let due = slot.due(p.generation);
                    if due == p.generation || !own.remove(&ordinal) {
                        continue;
                    }
                    let older = match p.older.iter_mut().find(|o| o.generation == due) {
                        Some(older) => older,
                        None => {
                            let Some(before) = &slot.template else {
                                continue;
                            };
                            let mut older = model_of(app_name, &before.pod, due);
                            (older.replicas, older.slots) = (p.replicas, p.replicas);
                            older.own = Some(BTreeSet::new());
                            p.older.push(older);
                            let Some(older) = p.older.last_mut() else {
                                continue;
                            };
                            older
                        }
                    };
                    older.own.get_or_insert_default().insert(ordinal);
                }
                p.own = Some(own);
            }
            let by_name: &mut BTreeMap<&str, PodModel<'_>> =
                pods.entry(app_name.as_str()).or_default();
            by_name.insert(pod.name.as_str(), p);
        }
        // In the order of (instance, generation, allocated_at) already.
        let mut rows: Vec<(&InstanceId, Vec<&AllocationRecord>)> = Vec::new();
        for r in &snap.allocations {
            match rows.last_mut() {
                Some((instance, copies)) if **instance == r.instance => copies.push(r),
                _ => rows.push((&r.instance, vec![r])),
            }
        }
        let machines = snap.machines.iter().map(|m| (m.id, m)).collect();
        let mut homes: BTreeMap<&InstanceId, Vec<(&str, MachineId)>> = BTreeMap::new();
        for (i, volume, m) in &snap.volume_homes {
            homes.entry(i).or_default().push((volume, *m));
        }
        let mut model = Model {
            zones: &snap.zones,
            moves: BTreeMap::new(),
            pods,
            rows: rows.into_iter().collect(),
            machines,
            homes,
            failed: BTreeSet::new(),
            trials: BTreeMap::new(),
        };
        if snap.zones.enabled() && !snap.zones.healthy.is_empty() {
            model.moves = model
                .all_pods()
                .filter(|p| !p.stateful && p.replicas > 0)
                .filter_map(|p| model.relocation(snap, p))
                .collect();
        }
        model
    }

    /// Rebalance only a settled generation, never a partial rollout. Prefer
    /// evacuating a controller, an impaired location or an updating worker.
    /// An ordinary rebalance strictly decreases the difference between zones.
    fn relocation(
        &self,
        snap: &'a ClusterSnapshot,
        p: &PodModel<'a>,
    ) -> Option<(InstanceId, &'a str)> {
        let mut counts: BTreeMap<&str, u32> =
            snap.zones.healthy.iter().map(|z| (z.as_str(), 0)).collect();
        let mut candidates = Vec::new();
        let mut vacate = None;
        for n in 0..p.replicas {
            let i = InstanceId::new(p.app, &p.pod.name, n);
            let [a] = self.rows_of(&i) else {
                return None;
            };
            let m = *self.machines.get(&a.machine)?;
            if a.generation != p.generation
                || a.status != CommittedStatus::Ready
                || a.state != AllocationState::Active
                || !m.reachable
                || !self.keeps(m.id)
            {
                return None;
            }
            let zone = crate::state::zones::aws_zone(m).filter(|z| counts.contains_key(*z));
            let controller = snap.controllers.contains(&m.id);
            if !snap.zones.allows(m, controller) {
                if controller || p.replicas > 1 {
                    vacate = Some((i, if controller { None } else { zone }));
                }
            } else if let Some(z) = zone {
                *counts.get_mut(z)? += 1;
                candidates.push((i, z));
            }
        }
        let (&least, &low) = counts.iter().min_by_key(|(_, n)| *n)?;
        if let Some((i, zone)) = vacate {
            return Some((i, zone.unwrap_or(least)));
        }
        let (&most, &high) = counts.iter().max_by_key(|(_, n)| *n)?;
        if high.saturating_sub(low) < 2 {
            return None;
        }
        candidates
            .into_iter()
            .rev()
            .find(|(_, z)| *z == most)
            .map(|(i, _)| (i, least))
    }

    /// The model with the halted rollouts (`rollout_state` `failed`), for the scheduler's own
    /// pass: a halted rollout places no more copies of its generation where an older copy
    /// serves, and a drain moves the older copy instead ([`Model::alloc_generation`]).
    pub fn with_failed_rollouts(mut self, failed: BTreeSet<(String, String, u64)>) -> Self {
        self.failed = failed;
        self
    }

    /// The model with the trials of new versions (1.2.6), as [`crate::state::trial::on_trial`]
    /// gives them.
    pub fn with_trials(mut self, trials: BTreeMap<TrialKey, Trial>) -> Self {
        self.trials = trials;
        self
    }

    /// The trial of an instance's pod.
    pub fn trial(&self, i: &InstanceId) -> Option<&Trial> {
        if self.trials.is_empty() {
            return None;
        }
        self.trials.get(&(i.app.clone(), i.pod.clone()))
    }

    /// Whether another deploy cut the trial of `r`'s version short: `r` replaces nothing and goes
    /// at once.
    pub fn cut_short(&self, r: &AllocationRecord) -> bool {
        self.trial(&r.instance).is_some_and(|t| {
            r.generation > t.reserve
                && (self.pod_of(&r.instance)).is_some_and(|p| r.generation < p.generation)
        })
    }

    /// Whether the rollout of `p`'s current generation halted (rule 4, "Failure stops the
    /// rollout"), as far as this model knows.
    fn rollout_halted(&self, p: &PodModel<'_>) -> bool {
        !self.failed.is_empty()
            && self
                .failed
                .contains(&(p.app.to_string(), p.pod.name.clone(), p.generation))
    }

    /// G14: the machine that slot `i` of version `p` must be placed on, if the data of a volume it
    /// mounts lives on one.
    pub fn home(&self, i: &InstanceId, p: &PodModel<'_>) -> Option<MachineId> {
        let homes = self.homes.get(i)?;
        let mounted = homes.iter().filter(|(v, _)| p.pod.mounts_volume(v));
        mounted.map(|(_, m)| *m).min()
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

    /// Every version that has slots, by app then pod: the version before goes first.
    pub fn versions(&self) -> impl Iterator<Item = &PodModel<'a>> {
        self.all_pods().flat_map(PodModel::versions)
    }

    /// The version whose slots a copy of `i` at `generation` takes.
    pub fn version(&self, i: &InstanceId, generation: u64) -> Option<&PodModel<'a>> {
        let p = self.pod_of(i)?;
        let before = p.before.as_deref().filter(|b| b.owns(generation));
        let older = p.older.iter().find(|o| o.generation == generation);
        Some(older.or(before).unwrap_or(p))
    }

    /// [`Self::version`] of copy `r`.
    pub fn version_of(&self, r: &AllocationRecord) -> Option<&PodModel<'a>> {
        self.version(&r.instance, r.generation)
    }

    pub fn rows_of(&self, i: &InstanceId) -> &[&'a AllocationRecord] {
        self.rows.get(i).map(Vec::as_slice).unwrap_or(&[])
    }

    /// `desired[i]`: the pod exists, is not stopped, and the ordinal is below `replicas`.
    pub fn desired(&self, i: &InstanceId) -> bool {
        self.pod_of(i).is_some_and(|p| i.ordinal < p.replicas)
    }

    /// `RunningAt(i, g)`: an active row at `g` whose committed status is ready and which does not
    /// `wait` (a new pod of a routed app counts once its healthy hold ended).
    fn serves_at(&self, i: &InstanceId, g: u64, wait: &dyn Fn(&AllocationRecord) -> bool) -> bool {
        self.rows_of(i).iter().any(|r| {
            r.generation == g
                && r.state == AllocationState::Active
                && r.status == CommittedStatus::Ready
                && !wait(r)
        })
    }

    /// `InTransition(j)`: desired, its current generation does not serve (not ready, or it has to
    /// `wait`), and no active row at an older generation (its old copy is stopping or gone, the
    /// new one does not serve yet). `alloc::replace_slot` checks the same at the commit.
    pub fn in_transition(&self, j: &InstanceId, wait: &dyn Fn(&AllocationRecord) -> bool) -> bool {
        let Some(p) = self.pod_of(j) else {
            return false;
        };
        j.ordinal < p.replicas
            && !self.serves_at(j, p.generation, wait)
            && !self
                .rows_of(j)
                .iter()
                .any(|r| r.generation < p.generation && r.state == AllocationState::Active)
    }

    /// Some slot of version `p` holds two rows (a surge, or a drain's move, in progress). The
    /// copy a halted rollout left beside an old one (rule 4) is no surge in progress: nothing
    /// retires it while the rollout stays halted, and a drain must still move the pod's slots.
    pub fn surging(&self, p: &PodModel<'_>) -> bool {
        let halted = self.rollout_halted(p).then_some(p.generation);
        let slot = |n| InstanceId::new(p.app, p.pod.name.as_str(), n);
        self.rows
            .range::<InstanceId, _>(slot(0)..=slot(u32::MAX))
            .any(|(_, rows)| {
                let counts = |r: &&&AllocationRecord| {
                    Some(r.generation) != halted && !self.cut_short(r) && p.owns(r.generation)
                };
                rows.iter().filter(counts).count() > 1
            })
    }

    /// Whether machine `id` keeps what runs there: it exists and is neither draining nor
    /// leaving. A copy on a machine being vacated is moved (decision 24).
    pub fn keeps(&self, id: MachineId) -> bool {
        self.machines.get(&id).is_some_and(|m| {
            !matches!(
                m.state,
                OperationalState::Draining | OperationalState::Leaving
            )
        })
    }

    /// Whether some slot of version `p` needs a copy ([`Self::alloc_generation`]).
    pub fn waits(&self, p: &PodModel<'_>) -> bool {
        let mut i = InstanceId::new(p.app, p.pod.name.as_str(), 0);
        (0..p.slots).any(|ordinal| {
            i.ordinal = ordinal;
            self.alloc_generation(p, &i).is_some()
        })
    }

    /// `NeedsAlloc(i)`: desired, no row at the current generation, and
    /// for a stateful pod no row at all (in place: the old copy must be gone first).
    ///
    /// Drain (decision 24): a stateless slot whose only rows of the current generation are on
    /// machines being vacated needs a copy too: the move copy, placed before the draining
    /// copy stops (surge, then retire). A stateful slot keeps stop-then-start.
    ///
    /// This is the generation of the copy that slot `i` of version `p` needs now, if it needs one.
    /// With slots of its own, a version needs one in each slot that has none. Else it is the pod's
    /// current generation, except while its rollout is halted
    /// (rule 4, known only to the scheduler's own pass, [`Self::with_failed_rollouts`]). A
    /// halted rollout places no new copy in a slot that already has one; when a drain vacates
    /// the machine of a slot's older copy, the one that serves, and no machine that keeps it
    /// has a copy of that generation, the move copy is of that older generation (decision 24:
    /// the copy that serves moves, so the app's ready pods do not fall, and the rollout stays
    /// halted).
    pub fn alloc_generation(&self, p: &PodModel<'_>, i: &InstanceId) -> Option<u64> {
        if i.ordinal >= p.slots {
            return None;
        }
        let rows = self.rows_of(i);
        if let Some(own) = &p.own {
            // One disk, one pod: also when the version that has the slot now mounts none.
            return (own.contains(&i.ordinal) && rows.is_empty()).then_some(p.generation);
        }
        if p.reserve.is_some() {
            let mine = |r: &&AllocationRecord| p.fills(r) && (p.stateful || self.keeps(r.machine));
            return (!rows.iter().any(mine)).then_some(p.generation);
        }
        if p.stateful {
            return rows.is_empty().then_some(p.generation);
        }
        // An added slot may have no reserve of its own. Do not start the
        // failed generation again after its trial withdrew that copy.
        if rows.is_empty() && self.trial(i).is_some_and(|t| t.failed >= p.generation) {
            return None;
        }
        if !rows.is_empty() && self.rollout_halted(p) {
            let older = || {
                rows.iter()
                    .filter(|r| r.generation < p.generation && r.state == AllocationState::Active)
            };
            if older().any(|r| self.keeps(r.machine)) {
                return None;
            }
            return older().map(|r| r.generation).max();
        }
        (self.moves.contains_key(i)
            || !rows
                .iter()
                .any(|r| r.generation == p.generation && self.keeps(r.machine)))
        .then_some(p.generation)
    }
}
