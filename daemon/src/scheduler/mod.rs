//! Owner: C. Plan: Architecture ("Scheduling"), Protocol rules ("Machine state"), Tests T3.
//!
//! I/O-free scheduler: from a [`ClusterSnapshot`] and a clock, the `Allocate` commands for
//! pending instances. Filter by hard constraints (eligibility, cells, selector, isolation,
//! distinct machines), filter by allocatable capacity (CPU, memory, disk, pod addresses),
//! score by strategy (pack or spread). No eligible machine: the instance stays pending and
//! one `capacity.required` event is emitted (once per instance until it is placed).
//! `apply(Allocate)` re-checks everything, so a stale decision is rejected, never committed.
//!
//! Cost: one pass indexes the eligible machines once (usage, apps and pods present,
//! isolation) and then checks each pending instance against each eligible machine with
//! map lookups only: O(instances x machines x log n), no scan of the allocations per check.

pub(crate) mod digest;
pub(crate) mod handler_rule;
pub(crate) mod model;
pub(crate) mod volume_rule;

pub use digest::{DigestResolver, RuntimeResolver, pinned_digest};

use crate::leader::{LeaderContext, LeaderTask};
use crate::state::ClusterSnapshot;
use crate::types::*;
use async_trait::async_trait;
use futures_util::StreamExt;
use model::{Model, PodModel};
use std::collections::{BTreeMap, BTreeSet};
use std::time::Duration;

/// The digest each pending instance will run, resolved by the leader before scheduling
/// (tag to digest via the registry). Keyed by (app, pod, generation).
pub type DigestMap = std::collections::BTreeMap<(String, String, u64), ImageDigest>;

/// A machine's pod addresses: the host addresses of its block minus the bridge gateway.
fn address_capacity(block: &Ipv4Net) -> u64 {
    let bits = 32u32.saturating_sub(u32::from(block.prefix_len()));
    let size = 1u64 << bits.min(32);
    let hosts = if bits >= 2 { size - 2 } else { size };
    hosts.saturating_sub(1)
}

/// Labels a selector matches against: the machine's labels plus `ingress=true` on ingress
/// machines.
fn label_matches(m: &MachineRecord, key: &str, value: &str) -> bool {
    match m.info.labels.get(key) {
        Some(v) => v == value,
        None => key == "ingress" && value == "true" && m.info.ingress,
    }
}

/// One eligible machine and what is already reserved on it.
struct Slot<'a> {
    m: &'a MachineRecord,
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
    fn new(m: &'a MachineRecord) -> Slot<'a> {
        Slot {
            m,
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

    /// The constraints that depend on the machine alone (cells, selector), not on what runs
    /// there: the machines a pod may ever use.
    fn admits(&self, p: &PodModel<'_>) -> bool {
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

    /// Hard constraints and allocatable capacity (`FreshTarget`).
    fn fits(&self, i: &InstanceId, p: &PodModel<'_>) -> bool {
        let a = &self.m.info.allocatable;
        let q = &p.request;
        // Capacity: CPU, memory, disk, GPU, pod addresses (G05).
        if self.rows >= self.addresses
            || self.cpu.saturating_add(q.cpu_milli) > a.cpu_milli
            || self.memory.saturating_add(q.memory_bytes) > a.memory_bytes
            || self.disk.saturating_add(q.disk_bytes) > a.disk_bytes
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
        // 1.1.0 rule hooks. extend here: P8 (handler_rule), P7 (volume_rule)
        if !handler_rule::check(self.m, i, p) || !volume_rule::check(self.m, i, p) {
            return false;
        }
        true
    }

    /// How many more copies of `q` the free capacity holds (hard constraints aside).
    fn room(&self, q: &Quantity) -> u64 {
        let a = &self.m.info.allocatable;
        let per = |free: u64, need: u64| free.checked_div(need).unwrap_or(u64::MAX);
        per(a.cpu_milli.saturating_sub(self.cpu), q.cpu_milli)
            .min(per(
                a.memory_bytes.saturating_sub(self.memory),
                q.memory_bytes,
            ))
            .min(per(a.disk_bytes.saturating_sub(self.disk), q.disk_bytes))
            .min(per(
                u64::from(a.gpu).saturating_sub(self.gpu),
                u64::from(q.gpu),
            ))
            .min(self.addresses.saturating_sub(self.rows))
    }

    /// Fraction of CPU and memory reserved after placing `q` (0 for an unknown dimension).
    fn utilisation(&self, q: &Quantity) -> f64 {
        let a = &self.m.info.allocatable;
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

/// The eligible machines of one pass, in machine id order.
struct Index<'a> {
    slots: Vec<Slot<'a>>,
}

impl<'a> Index<'a> {
    fn build(snap: &'a ClusterSnapshot, model: &Model<'a>) -> Index<'a> {
        let mut slots: Vec<Slot<'a>> = snap
            .machines
            .iter()
            .filter(|m| m.eligible()) // rule "Machine state"
            .map(Slot::new)
            .collect();
        slots.sort_by_key(|s| s.m.id);
        let pos: BTreeMap<MachineId, usize> =
            slots.iter().enumerate().map(|(n, s)| (s.m.id, n)).collect();
        for r in &snap.allocations {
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
                slot.add(
                    &r.instance.app,
                    &r.instance.pod,
                    r.instance.ordinal,
                    cpu,
                    r.memory_bytes,
                    q,
                    iso,
                );
            }
        }
        Index { slots }
    }

    /// The best eligible machine for `i`, by the pod's strategy; ties go to the lower id.
    /// `rest` is how many copies of the pod this pass still places, this one included.
    fn best(&self, i: &InstanceId, p: &PodModel<'_>, rest: u64) -> Option<usize> {
        let key = (i.app.as_str(), i.pod.as_str());
        let mut best: Option<(usize, u64, bool, f64)> = None;
        for (n, s) in self.slots.iter().enumerate() {
            if !s.fits(i, p) {
                continue;
            }
            let same = s.pods.get(&key).map_or(0, |o| o.len() as u64);
            let holds_rest = s.room(&p.request) >= rest;
            let util = s.utilisation(&p.request);
            let better = match (&best, p.placement.strategy) {
                (None, _) => true,
                // Pack: the machine already holding most copies of this pod; then one that
                // holds every copy still to place (the fullest machine with room for only
                // some of them would split the pod); then the fullest that fits.
                (Some((_, bs, bh, bu)), Strategy::Pack) => {
                    (same, holds_rest) > (*bs, *bh)
                        || ((same, holds_rest) == (*bs, *bh) && util > *bu)
                }
                // Spread: fewest copies of this pod, then the emptiest machine.
                (Some((_, bs, _, bu)), Strategy::Spread) => {
                    same < *bs || (same == *bs && util < *bu)
                }
            };
            if better {
                best = Some((n, same, holds_rest, util));
            }
        }
        best.map(|(n, ..)| n)
    }

    /// The slot of machine `id`, if it is eligible.
    fn slot_of(&self, id: MachineId) -> Option<usize> {
        self.slots.iter().position(|s| s.m.id == id)
    }
}

fn capacity_event(i: &InstanceId, p: &PodModel<'_>) -> Command {
    crate::events::event(
        event_type::CAPACITY_REQUIRED,
        serde_json::json!({
            "instance": i.to_string(),
            "app": i.app,
            "pod": i.pod,
            "name": i.name(),
            "generation": p.generation,
            "request": p.request,
        }),
    )
}

/// Allocations to propose, plus `AppendEvent` commands for `capacity.required`.
/// `already_reported` holds instances whose `capacity.required` was emitted this term
/// (leader memory); an instance leaves it once it is no longer waiting for a slot, so a
/// later shortage is reported again (`OneCapacityEventPerShortage`). `pod.scheduled` is
/// emitted by `apply(Allocate)` in the committing entry, so a rejected proposal never
/// produces one.
pub fn schedule(
    snap: &ClusterSnapshot,
    digests: &DigestMap,
    already_reported: &mut std::collections::BTreeSet<InstanceId>,
    now: Millis,
) -> Vec<Command> {
    let model = Model::build(snap);
    let mut index = Index::build(snap, &model);
    already_reported.retain(|i| model.needs_alloc_ignoring_surge(i));
    // Most constrained first: a pod that only a few machines admit (selector, cells) is
    // placed before pods that may go anywhere, so a pod free to choose never takes the last
    // room on the only machines a constrained pod can use. Among pods that admit as many
    // machines, an `app`- or `pod`-isolated one goes first: it needs a machine free of every
    // other app (or pod), and once shared pods have spread over every machine none is left,
    // while a shared pod can still use any machine an isolated one did not take (G06). Ties
    // keep app, pod order.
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
    // quota stays Pending without a capacity event (`apply` re-checks committed rows).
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
    let mut out = Vec::new();
    for (_, p) in pods {
        let (app, pod) = (p.app, p.pod.name.as_str());
        if p.replicas == 0 {
            continue;
        }
        // DependsOnOrder: a dependent pod is placed only once its dependencies are ready.
        if !model.deps_ready(p) {
            continue;
        }
        let digest = digests.get(&(app.to_string(), pod.to_string(), p.generation));
        // AtMostOneSurge: one instance of a stateless pod holds two generations at a time.
        let mut surging = model.surging(app, pod);
        // Copies of this pod this pass may still place (pack keeps them together).
        let mut rest = (0..p.replicas)
            .filter(|n| model.needs_alloc_ignoring_surge(&InstanceId::new(app, pod, *n)))
            .count() as u64;
        for ordinal in 0..p.replicas {
            let i = InstanceId::new(app, pod, ordinal);
            if !model.needs_alloc_ignoring_surge(&i) {
                continue;
            }
            let this_rest = rest;
            rest = rest.saturating_sub(1);
            let replaces = !model.rows_of(&i).is_empty();
            if replaces && surging {
                continue;
            }
            let Some(digest) = digest else {
                continue; // not resolved yet: not a shortage, try next pass
            };
            if let Some(((cpu, memory), held)) = quotas.get(app)
                && (cpu.is_some_and(|l| held.0.saturating_add(p.request.cpu_milli) > l)
                    || memory.is_some_and(|l| held.1.saturating_add(p.request.memory_bytes) > l))
            {
                continue;
            }
            // G14: an ordinal whose local persistent volume holds data on a machine goes back
            // to that machine only; while it cannot (not eligible, or full) it waits. That is
            // not a shortage another machine could answer, so no capacity event.
            let chosen = match model.home(&i) {
                Some(home) => match index.slot_of(home) {
                    Some(n) if index.slots.get(n).is_some_and(|s| s.fits(&i, p)) => Some(n),
                    _ => continue,
                },
                None => index.best(&i, p, this_rest),
            };
            match chosen {
                Some(n) => {
                    if let Some(slot) = index.slots.get_mut(n) {
                        // Reserve in the index so later instances of this pass see it.
                        slot.add(
                            p.app,
                            p.pod.name.as_str(),
                            ordinal,
                            p.request.cpu_milli,
                            p.request.memory_bytes,
                            p.request,
                            p.placement.isolation,
                        );
                        out.push(Command::Allocate {
                            instance: i,
                            machine: slot.m.id,
                            generation: p.generation,
                            digest: digest.clone(),
                        });
                        if let Some((_, held)) = quotas.get_mut(app) {
                            held.0 = held.0.saturating_add(p.request.cpu_milli);
                            held.1 = held.1.saturating_add(p.request.memory_bytes);
                        }
                        surging |= replaces;
                    }
                }
                None => {
                    if already_reported.insert(i.clone()) {
                        out.push(capacity_event(&i, p));
                    }
                }
            }
        }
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

/// How long one tag resolution may take, and how long a failed one waits before a retry.
const RESOLVE_TIMEOUT: Duration = Duration::from_secs(120);
const RESOLVE_RETRY_MS: i64 = 30_000;
const RESOLVE_CONCURRENCY: usize = 4;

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

/// Leader task wrapping [`schedule`]. Resolves digests through [`LeaderContext::resolver`]
/// once per (app, pod, generation): the digest of an existing allocation of that generation
/// first, then a pinned `@sha256:` reference, then the registry (G22).
#[derive(Default)]
pub struct SchedulerTask {
    reported: BTreeSet<InstanceId>,
    resolved: DigestMap,
    /// (app, pod, generation) -> do not retry before.
    failed: BTreeMap<(String, String, u64), Millis>,
}

impl SchedulerTask {
    /// Seeds `reported` from the committed event log, so a new leader does not repeat a
    /// `capacity.required` event for a shortage an earlier leader already reported.
    fn seed_reported(state: &crate::state::StateReader) -> crate::Result<BTreeSet<InstanceId>> {
        let snap = state.snapshot()?;
        let waiting: BTreeSet<InstanceId> = pending(&snap).into_iter().collect();
        let mut reported = BTreeSet::new();
        let types = vec![event_type::CAPACITY_REQUIRED.to_string()];
        let mut cursor = 0u64;
        loop {
            let batch = state.events(cursor, &types, 1_000)?;
            let Some(last) = batch.last() else {
                break;
            };
            cursor = last.seq;
            for e in &batch {
                let inst = e
                    .data
                    .get("instance")
                    .and_then(|v| v.as_str())
                    .and_then(|s| s.parse::<InstanceId>().ok());
                if let Some(i) = inst.filter(|i| waiting.contains(i)) {
                    reported.insert(i);
                }
            }
        }
        Ok(reported)
    }

    async fn digests(
        &mut self,
        ctx: &LeaderContext,
    ) -> crate::Result<(ClusterSnapshot, DigestMap)> {
        let state = ctx.state.clone();
        let mut resolved = self.resolved.clone();
        let failed = self.failed.clone();
        let (snap, mut map, wanted, resolved, now) = placement_work(move || {
            let snap = state.snapshot()?;
            let now = now_ms();
            let mut map = resolved.clone();
            for r in &snap.allocations {
                map.entry((r.instance.app.clone(), r.instance.pod.clone(), r.generation))
                    .or_insert_with(|| r.digest.clone());
            }
            let model = Model::build(&snap);
            let mut wanted = BTreeMap::new();
            for i in pending_in(&model) {
                let Some(p) = model.pod_of(&i) else {
                    continue;
                };
                let key = (i.app.clone(), i.pod.clone(), p.generation);
                // One lookup per (app, pod, generation), not one per pending instance.
                if map.contains_key(&key)
                    || wanted.contains_key(&key)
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
            Ok::<_, crate::Error>((snap, map, wanted, resolved, now))
        })
        .await??;
        self.resolved = resolved;
        let resolver = ctx.resolver.clone();
        let results: Vec<_> = futures_util::stream::iter(wanted)
            .map(|(key, image)| {
                let resolver = resolver.clone();
                async move {
                    let r = tokio::time::timeout(RESOLVE_TIMEOUT, resolver.resolve(&key.0, &image))
                        .await
                        .unwrap_or_else(|_| {
                            Err(crate::Error::unavailable("digest resolution timed out"))
                        });
                    (key, image, r)
                }
            })
            .buffer_unordered(RESOLVE_CONCURRENCY)
            .collect()
            .await;
        for (key, image, r) in results {
            match r {
                Ok(d) => {
                    self.failed.remove(&key);
                    map.insert(key.clone(), d.clone());
                    self.resolved.insert(key, d);
                }
                Err(e) => {
                    tracing::warn!(app = %key.0, pod = %key.1, image = %image, "cannot resolve image digest: {e}");
                    self.failed.insert(key, now + RESOLVE_RETRY_MS);
                }
            }
        }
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
    async fn start_term(&mut self, ctx: &LeaderContext) -> crate::Result<()> {
        self.reported.clear();
        self.resolved.clear();
        self.failed.clear();
        let state = ctx.state.clone();
        match placement_work(move || Self::seed_reported(&state)).await? {
            Ok(reported) => self.reported = reported,
            Err(e) => tracing::warn!("cannot read earlier capacity events: {e}"),
        }
        Ok(())
    }
    async fn tick(&mut self, ctx: &LeaderContext) -> crate::Result<()> {
        let (snap, digests) = self.digests(ctx).await?;
        let mut reported = self.reported.clone();
        let now = now_ms();
        let (commands, reported) = placement_work(move || {
            let commands = schedule(&snap, &digests, &mut reported, now);
            (commands, reported)
        })
        .await?;
        self.reported = reported;
        if commands.is_empty() {
            return Ok(());
        }
        let results = ctx.propose_each(commands.clone()).await;
        let mut first_err = None;
        // One summary per pass that proposed something: placements accepted and rejected
        // (with the first reason), capacity events, transport errors.
        let (mut placed, mut rejected, mut events, mut lost) = (0u32, 0u32, 0u32, 0u32);
        let mut first_rejection: Option<String> = None;
        for (cmd, res) in commands.into_iter().zip(results) {
            match (&cmd, &res) {
                (Command::Allocate { .. }, Ok(Ok(_))) => placed += 1,
                (Command::Allocate { instance, .. }, Ok(Err(e))) => {
                    rejected += 1;
                    first_rejection.get_or_insert_with(|| format!("{instance}: {e}"));
                }
                (Command::AppendEvent { .. }, _) => events += 1,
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
                (Command::AppendEvent { data, .. }, Ok(Err(e))) => {
                    tracing::debug!("capacity event rejected: {e}");
                    if let Some(i) = data
                        .get("instance")
                        .and_then(|v| v.as_str())
                        .and_then(|s| s.parse::<InstanceId>().ok())
                    {
                        self.reported.remove(&i);
                    }
                }
                (_, Err(e)) => {
                    first_err.get_or_insert(e);
                }
                _ => {}
            }
        }
        let line = format!(
            "SCHED pass: placed={placed} rejected={rejected} capacity_events={events} \
             lost={lost} first_rejection={first_rejection:?}"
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
