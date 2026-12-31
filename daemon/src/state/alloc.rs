//! Owner: A. `Allocate`, `Release`, `RecordStatus` and the placement checks `apply` makes
//! itself (spec `archive/design-review-2026-12-07:specs/allocation`, rules "Machine state", "Release", "Status reports").

use super::apply::{Ctx, violates};
use super::least::Counting;
use super::{db, disk_slots};
use crate::error::{Error, Result};
use crate::types::*;
use rusqlite::{Connection, OptionalExtension, params};
use std::collections::{BTreeMap, BTreeSet};
use std::net::Ipv4Addr;

/// Requests of a pod or job: `requests` wins over the simple form.
pub(crate) fn resources_quantity(r: Option<&Resources>) -> Result<Quantity> {
    let Some(r) = r else {
        return Ok(Quantity::default());
    };
    let req = r.requests.as_ref();
    let cpu = req.and_then(|q| q.cpu).or(r.cpu);
    let memory = req
        .and_then(|q| q.memory.clone())
        .or_else(|| r.memory.clone());
    let disk = req.and_then(|q| q.disk.clone()).or_else(|| r.disk.clone());
    let gpu = req.map(|q| q.gpu).filter(|g| *g > 0).unwrap_or(r.gpu);
    if let Some(c) = cpu {
        if !(c >= 0.0) || !c.is_finite() {
            return Err(Error::invalid("cpu must be a non-negative number"));
        }
    }
    Ok(Quantity {
        cpu_milli: cpu.map(cpu_milli).unwrap_or(0),
        memory_bytes: memory.as_deref().map(parse_bytes).transpose()?.unwrap_or(0),
        disk_bytes: disk.as_deref().map(parse_bytes).transpose()?.unwrap_or(0),
        gpu,
    })
}

/// The instance id a job attempt runs under: pod `"<job>.<run>"` (a `.` never appears in a
/// pod name), ordinal = attempt.
pub fn job_instance(app: &str, job: &str, run: &JobRunId, attempt: u32) -> InstanceId {
    InstanceId::new(app, format!("{job}.{}", run.0), attempt)
}

fn is_job_instance(i: &InstanceId) -> bool {
    i.pod.contains('.')
}

/// Whether the pod mounts a persistent or shared volume of its app (or a top-level one).
pub(crate) fn is_stateful(c: &Connection, app: &str, pod: &Pod) -> Result<bool> {
    for m in &pod.mounts {
        for scope in [app, ""] {
            if let Some((v, _)) = db::get_typed::<Volume>(c, Kind::Volume, scope, &m.volume)? {
                if v.is_persistent() {
                    return Ok(true);
                }
            }
        }
    }
    Ok(false)
}

/// G14: the volumes a pod mounts whose data lives on one machine: `persistent`, pod-scoped,
/// on the `local` driver (a `hostpath` share or a `shared` volume is reachable elsewhere).
/// Returns (scope, name, declared size), scope being the app the volume row belongs to or `""`.
fn machine_bound_volumes(
    c: &Connection,
    app: &str,
    pod: &Pod,
) -> Result<Vec<(String, String, u64)>> {
    let mut out = Vec::new();
    for m in &pod.mounts {
        for scope in [app, ""] {
            if let Some((v, _)) = db::get_typed::<Volume>(c, Kind::Volume, scope, &m.volume)? {
                if v.kind == VolumeType::Persistent
                    && v.scope == VolumeScope::Pod
                    && v.driver.name == "local"
                {
                    let size = super::machines::local_volume_size(&v).0;
                    out.push((scope.to_string(), m.volume.clone(), size));
                }
                break;
            }
        }
    }
    Ok(out)
}

/// Isolation of (app, pod), as [`owner`] reads it.
type IsolationCache = BTreeMap<String, BTreeMap<String, Isolation>>;

/// Placement inputs reused within one state-machine entry (see `Ctx::allocations`).
#[derive(Default)]
pub(crate) struct EntryCache {
    zones: Option<super::zones::Policy>,
    iso: IsolationCache,
    apps: BTreeMap<String, Option<(std::rc::Rc<App>, u64)>>,
    pods: BTreeMap<(String, String), Option<(std::rc::Rc<Pod>, u64)>>,
    machines: BTreeMap<MachineId, std::rc::Rc<MachineRecord>>,
    reservations: BTreeMap<MachineId, Reservations>,
}

impl EntryCache {
    pub fn clear(&mut self) {
        *self = EntryCache::default();
    }

    fn machine(&mut self, c: &Connection, id: MachineId) -> Result<std::rc::Rc<MachineRecord>> {
        if let Some(machine) = self.machines.get(&id) {
            return Ok(machine.clone());
        }
        let machine = std::rc::Rc::new(eligible_machine(c, id)?);
        self.machines.insert(id, machine.clone());
        Ok(machine)
    }

    fn app(&mut self, c: &Connection, app: &str) -> Result<Option<(std::rc::Rc<App>, u64)>> {
        if let Some(v) = self.apps.get(app) {
            return Ok(v.clone());
        }
        let v = db::get_typed::<App>(c, Kind::App, "", app)?.map(|(a, g)| (std::rc::Rc::new(a), g));
        self.apps.insert(app.to_string(), v.clone());
        Ok(v)
    }

    fn pod(
        &mut self,
        c: &Connection,
        app: &str,
        pod: &str,
    ) -> Result<Option<(std::rc::Rc<Pod>, u64)>> {
        let key = (app.to_string(), pod.to_string());
        if let Some(v) = self.pods.get(&key) {
            return Ok(v.clone());
        }
        let v =
            db::get_typed::<Pod>(c, Kind::Pod, app, pod)?.map(|(p, g)| (std::rc::Rc::new(p), g));
        self.pods.insert(key, v.clone());
        Ok(v)
    }
}

/// Who an allocation belongs to for isolation: (app, pod, isolation).
fn owner(c: &Connection, cache: &mut IsolationCache, i: &InstanceId) -> Result<Isolation> {
    if let Some(iso) = cache.get(&i.app).and_then(|app| app.get(&i.pod)) {
        return Ok(*iso);
    }
    let app = db::get_typed::<App>(c, Kind::App, "", &i.app)?.map(|(a, _)| a);
    let pod = if is_job_instance(i) {
        None
    } else {
        db::get_typed::<Pod>(c, Kind::Pod, &i.app, &i.pod)?.map(|(p, _)| p)
    };
    let iso = pod
        .and_then(|p| p.placement)
        .or_else(|| app.map(|a| a.placement))
        .map(|p| p.isolation)
        .unwrap_or_default();
    cache
        .entry(i.app.clone())
        .or_default()
        .insert(i.pod.clone(), iso);
    Ok(iso)
}

/// Re-checks a placement against committed state and returns the pod address to use.
/// Eligibility is checked by the caller.
pub(crate) fn check_fit(
    c: &Connection,
    machine: &MachineRecord,
    instance: &InstanceId,
    placement: &Placement,
    qty: Quantity,
) -> Result<Ipv4Addr> {
    if !super::zones::Policy::current(c)?
        .allows(machine, super::machines::is_controller(c, machine.id)?)
    {
        return Err(Error::conflict(
            "machine is reserved for cluster work or its zone is not available",
        ));
    }
    let held = Reservations::read(c, machine.id)?;
    check_fit_with(
        c,
        &mut IsolationCache::new(),
        &held,
        machine,
        instance,
        placement,
        held.counting.of(qty),
    )
}

#[derive(Default)]
struct Reservations {
    // G05_NoOverCapacity: a stopping allocation keeps its reservation until it is deleted.
    used: Quantity,
    counting: Counting,
    // Keep SQL's instance/generation order so a rejection identifies the same conflicting row.
    instances: BTreeMap<(String, i64), InstanceId>,
    ips: BTreeSet<Ipv4Addr>,
    /// (1.3.1) What `used` has for slots beyond their pods ([`disk_slots::Kept`]).
    kept: BTreeMap<InstanceId, Quantity>,
}

impl Reservations {
    fn add(
        &mut self,
        key: String,
        generation: i64,
        instance: InstanceId,
        ip: Ipv4Addr,
        qty: Quantity,
    ) {
        // Controller attempts already consume the dedicated responder pool.
        if !super::handlers::is_handler_run(&instance) {
            let qty = self.counting.of(qty);
            let kept = self.kept.get(&instance).copied().unwrap_or_default();
            let more = |q: u64, kept: u64| q.saturating_sub(kept);
            self.used.cpu_milli =
                (self.used.cpu_milli).saturating_add(more(qty.cpu_milli, kept.cpu_milli));
            self.used.memory_bytes =
                (self.used.memory_bytes).saturating_add(more(qty.memory_bytes, kept.memory_bytes));
        }
        self.used.disk_bytes = self.used.disk_bytes.saturating_add(qty.disk_bytes);
        self.used.gpu = self.used.gpu.saturating_add(qty.gpu);
        self.instances.insert((key, generation), instance);
        self.ips.insert(ip);
    }

    fn read(c: &Connection, machine: MachineId) -> Result<Self> {
        let mut held = Self {
            counting: Counting::read(c)?,
            ..Self::default()
        };
        // 1.1.0 (P6): local persistent volumes stored here for slots running elsewhere (or
        // stopped) keep their disk reserved.
        held.used.disk_bytes =
            super::machines::homed_volume_disk(c, machine, super::machines::Volumes::Declared)?;
        super::sandbox_capacity::include(c, machine, &mut held.used)?;
        let mut boxes = c.prepare_cached(
            "SELECT s.name,json_extract(s.record,'$.ip')
            FROM sandbox_holding h JOIN sandbox s USING(id) WHERE h.machine=?1 AND h.cpu_milli>0",
        )?;
        let mut rows = boxes.query([machine.to_string()])?;
        while let Some(row) = rows.next()? {
            let name: String = row.get(0)?;
            let ip: String = row.get(1)?;
            held.ips.insert(
                ip.parse()
                    .map_err(|_| Error::internal("bad sandbox address in state.db"))?,
            );
            held.instances.insert(
                (format!("@sandbox/{name}"), 0),
                InstanceId::new("@sandbox", name, 0),
            );
        }
        let mut st = c.prepare_cached(
            "SELECT a.instance, a.generation, a.ip, a.cpu_milli, a.memory_bytes,
                    COALESCE(e.disk_bytes, 0), COALESCE(e.gpu, 0)
             FROM allocation a LEFT JOIN allocation_extra e
               ON e.instance = a.instance AND e.generation = a.generation
             WHERE a.machine = ?1",
        )?;
        let mut rows = st.query([machine.to_string()])?;
        while let Some(r) = rows.next()? {
            let inst: String = r.get(0)?;
            let generation: i64 = r.get(1)?;
            let ip: String = r.get(2)?;
            let (cpu, mem, disk, gpu): (i64, i64, i64, i64) =
                (r.get(3)?, r.get(4)?, r.get(5)?, r.get(6)?);
            let instance = inst
                .parse()
                .map_err(|_| Error::internal("bad instance in state.db"))?;
            let ip = ip
                .parse()
                .map_err(|_| Error::internal("bad pod address in state.db"))?;
            held.add(
                inst,
                generation,
                instance,
                ip,
                Quantity {
                    cpu_milli: db::u(cpu),
                    memory_bytes: db::u(mem),
                    disk_bytes: db::u(disk),
                    gpu: u32::try_from(gpu.max(0)).unwrap_or(u32::MAX),
                },
            );
        }
        // For the others the slot is as good as there.
        for (i, left) in disk_slots::kept_on(c, machine)? {
            held.used.cpu_milli = held.used.cpu_milli.saturating_add(left.cpu_milli);
            held.used.memory_bytes = held.used.memory_bytes.saturating_add(left.memory_bytes);
            held.instances.insert((i.to_string(), 0), i.clone());
            held.kept.insert(i, left);
        }
        Ok(held)
    }
}

pub(super) fn check_sandbox(
    c: &Connection,
    machine: &MachineRecord,
    s: &SandboxRecord,
) -> Result<()> {
    let mut held = Reservations::read(c, machine.id)?;
    if let Some(old) = super::sandboxes::by_id(c, &s.id)?.filter(|s| s.machine == Some(machine.id))
    {
        let used = old.reservation();
        held.used.cpu_milli = held.used.cpu_milli.saturating_sub(used.cpu_milli);
        held.used.memory_bytes = held.used.memory_bytes.saturating_sub(used.memory_bytes);
        held.used.disk_bytes = held.used.disk_bytes.saturating_sub(used.disk_bytes);
        if let Some(ip) = old.ip {
            held.ips.remove(&ip);
        }
    }
    check_fit_with(
        c,
        &mut IsolationCache::new(),
        &held,
        machine,
        &InstanceId::new("@sandbox", &s.name, 0),
        &Placement::default(),
        s.reservation(),
    )?;
    Ok(())
}

fn check_fit_with(
    c: &Connection,
    iso: &mut IsolationCache,
    held: &Reservations,
    machine: &MachineRecord,
    instance: &InstanceId,
    placement: &Placement,
    qty: Quantity,
) -> Result<Ipv4Addr> {
    let used = held.used;
    // 1.1.0 (P6): capacity minus the system reservation and, on a controller, the handler
    // reservation (the scheduler's rule 1, `machines::allocatable`).
    let cap = super::machines::allocatable(
        &machine.info,
        super::machines::is_controller(c, machine.id)?,
        &super::machines::handler_reserve(c)?,
    );
    let kept = held.kept.get(instance);
    let (cpu, memory) = (kept.map(|k| k.cpu_milli), kept.map(|k| k.memory_bytes));
    if disk_slots::over(used.cpu_milli, qty.cpu_milli, cpu, cap.cpu_milli)
        || disk_slots::over(
            used.memory_bytes,
            qty.memory_bytes,
            memory,
            cap.memory_bytes,
        )
        || (qty.disk_bytes > 0 && used.disk_bytes.saturating_add(qty.disk_bytes) > cap.disk_bytes)
        || used.gpu.saturating_add(qty.gpu) > cap.gpu
    {
        return Err(violates(
            "G05_NoOverCapacity",
            format!("machine {} has no room for {instance}", machine.id),
        ));
    }

    // G06_IsolationHeld, in both directions.
    for existing in held.instances.values() {
        if existing.app == "@sandbox" {
            if placement.isolation != Isolation::Shared {
                return Err(Error::conflict(
                    "an isolated workload cannot share a sandbox machine",
                ));
            }
            continue;
        }
        let same_app = existing.app == instance.app;
        let same_pod = same_app && existing.pod == instance.pod;
        let ok_new = match placement.isolation {
            Isolation::Shared => true,
            Isolation::App => same_app,
            Isolation::Pod => same_pod,
        };
        let ok_old = match owner(c, iso, existing)? {
            Isolation::Shared => true,
            Isolation::App => same_app,
            Isolation::Pod => same_pod,
        };
        if !ok_new || !ok_old {
            return Err(violates(
                "G06_IsolationHeld",
                format!(
                    "{instance} cannot share machine {} with {}",
                    machine.id, existing
                ),
            ));
        }
        // The older generation of the same instance (a surge) does not count.
        if placement.distinct_machines && same_pod && existing != instance {
            return Err(Error::conflict(format!(
                "{instance}: machine {} already runs {} (distinct_machines)",
                machine.id, existing
            )));
        }
    }

    // Hard constraints: selector, architecture, cells.
    if let Some(sel) = &placement.selector {
        if sel
            .labels
            .iter()
            .any(|(k, v)| !crate::scheduler::label_matches(machine, k, v))
        {
            return Err(Error::conflict(format!(
                "machine {} does not match the selector of {instance}",
                machine.id
            )));
        }
        if let Some(arch) = &sel.architecture {
            if arch != &machine.info.architecture {
                return Err(Error::conflict(format!(
                    "machine {} is not {arch}",
                    machine.id
                )));
            }
        }
    }
    if let Some(cells) = &placement.cells {
        let cell = machine.info.cell.as_deref().unwrap_or("");
        if !cells.iter().any(|c| c == cell) {
            return Err(Error::conflict(format!(
                "machine {} is outside the cells of {instance}",
                machine.id
            )));
        }
    }

    // A free host address of the block (the first host is the bridge gateway): the proof that
    // the machine has room for one more pod. [`insert_alloc`] chooses which one it gets.
    machine
        .block
        .hosts()
        .skip(1)
        .find(|ip| !held.ips.contains(ip))
        .ok_or_else(|| {
            violates(
                "G05_NoOverCapacity",
                format!("machine {} has no free pod address", machine.id),
            )
        })
}

/// How long a released pod address is not handed out again (decision 57): longer than any
/// machine's view takes to drop it, so a lagging machine's stale route never reaches another
/// pod that got the address.
pub(crate) const ADDRESS_QUARANTINE_MS: Millis = 60_000;

/// Gives the addresses released by this entry (`db::delete_alloc_copy` leaves their time
/// open) the entry's time. Run once per entry, after its command.
pub(crate) fn stamp_released(ctx: &Ctx<'_>) -> Result<()> {
    ctx.c
        .prepare_cached("UPDATE released_address SET released_ms = ?1 WHERE released_ms IS NULL")?
        .execute([ctx.at])?;
    Ok(())
}

/// Decision 57: the address a new allocation on `machine` gets. Next-fit: the first free host
/// address of the block after the last one handed out there (wrapping around), skipping the
/// addresses released less than [`ADDRESS_QUARANTINE_MS`] ago; when the block has no other
/// free address, the free one released longest ago. Decided from committed rows and the
/// entry's own time only, so every replica picks the same.
pub(super) fn pick_address(ctx: &Ctx<'_>, machine: MachineId) -> Result<Ipv4Addr> {
    let no_room = || {
        violates(
            "G05_NoOverCapacity",
            format!("machine {machine} has no free pod address"),
        )
    };
    let record = db::get_machine(ctx.c, machine)?.ok_or_else(no_room)?;
    let key = machine.to_string();
    let parse = |ip: String| {
        ip.parse::<Ipv4Addr>()
            .map_err(|_| Error::internal("bad pod address in state.db"))
    };
    let mut used = BTreeSet::new();
    {
        let mut st = ctx
            .c
            .prepare_cached("SELECT ip FROM allocation WHERE machine = ?1
                UNION ALL SELECT json_extract(record,'$.ip') FROM sandbox JOIN sandbox_holding USING(id)
                WHERE machine=?1 AND json_extract(record,'$.ip') IS NOT NULL")?;
        let mut rows = st.query([&key])?;
        while let Some(r) = rows.next()? {
            used.insert(parse(r.get(0)?)?);
        }
    }
    // Every machine's quarantine that ended is forgotten (rows of removed machines too).
    ctx.c
        .prepare_cached(
            "DELETE FROM released_address WHERE released_ms IS NOT NULL AND released_ms <= ?1",
        )?
        .execute([ctx.at.saturating_sub(ADDRESS_QUARANTINE_MS)])?;
    let mut recent: BTreeMap<Ipv4Addr, Millis> = BTreeMap::new();
    {
        let mut st = ctx
            .c
            .prepare_cached("SELECT ip, released_ms FROM released_address WHERE machine = ?1")?;
        let mut rows = st.query([&key])?;
        while let Some(r) = rows.next()? {
            // No time yet: released by this very entry.
            let at: Option<Millis> = r.get(1)?;
            recent.insert(parse(r.get(0)?)?, at.unwrap_or(ctx.at));
        }
    }
    let cursor: Option<Ipv4Addr> = ctx
        .c
        .prepare_cached("SELECT ip FROM pod_address_cursor WHERE machine = ?1")?
        .query_row([&key], |r| r.get::<_, String>(0))
        .optional()?
        .and_then(|ip| ip.parse().ok());
    let hosts = || record.block.hosts().skip(1);
    let after = |ip: &Ipv4Addr| cursor.is_none_or(|c| *ip > c);
    let next = hosts()
        .filter(after)
        .chain(hosts().filter(|ip| !after(ip)))
        .find(|ip| !used.contains(ip) && !recent.contains_key(ip));
    let ip = match next {
        Some(ip) => ip,
        None => recent
            .iter()
            .filter(|(ip, _)| !used.contains(ip) && hosts().any(|h| h == **ip))
            .min_by_key(|(ip, at)| (**at, **ip))
            .map(|(ip, _)| *ip)
            .ok_or_else(no_room)?,
    };
    ctx.c.execute(
        "INSERT INTO pod_address_cursor (machine, ip) VALUES (?1, ?2)
         ON CONFLICT (machine) DO UPDATE SET ip = excluded.ip",
        params![key, ip.to_string()],
    )?;
    ctx.c.execute(
        "DELETE FROM released_address WHERE machine = ?1 AND ip = ?2",
        params![key, ip.to_string()],
    )?;
    Ok(ip)
}

/// Inserts the allocation and returns the pod address it got ([`pick_address`]). `_fit` is the
/// address the placement check found free: proof that one is.
pub(crate) fn insert_alloc(
    ctx: &Ctx<'_>,
    instance: &InstanceId,
    machine: MachineId,
    generation: u64,
    digest: &str,
    qty: Quantity,
    _fit: Ipv4Addr,
) -> Result<Ipv4Addr> {
    let ip = pick_address(ctx, machine)?;
    // `allocated_at` is this entry's log index and never changes: it names the allocation, so
    // a report about an earlier allocation with the same instance, generation and machine
    // cannot be applied to this one (A16).
    ctx.c.execute(
        "INSERT INTO allocation (instance, machine, generation, state, status, cpu_milli,
         memory_bytes, digest, changed_at, ip, allocated_at)
         VALUES (?1, ?2, ?3, 'active', 'scheduled', ?4, ?5, ?6, ?7, ?8, ?7)",
        params![
            instance.to_string(),
            machine.to_string(),
            db::i(generation),
            db::i(qty.cpu_milli),
            db::i(qty.memory_bytes),
            digest,
            db::i(ctx.idx),
            ip.to_string()
        ],
    )?;
    super::idle_episodes::end(ctx, machine)?;
    super::rollout::allocated(ctx, instance, machine, generation, ctx.idx)?;
    ctx.c.execute(
        "INSERT OR REPLACE INTO allocation_extra (instance, generation, disk_bytes, gpu)
         VALUES (?1, ?2, ?3, ?4)",
        params![
            instance.to_string(),
            db::i(generation),
            db::i(qty.disk_bytes),
            qty.gpu
        ],
    )?;
    Ok(ip)
}

/// NoAllocationOnIneligibleMachine: only a joined, `Active`, reachable machine.
pub(crate) fn eligible_machine(c: &Connection, id: MachineId) -> Result<MachineRecord> {
    let m = db::get_machine(c, id)?.ok_or_else(|| {
        violates(
            "NoAllocationOnIneligibleMachine",
            format!("machine {id} does not exist"),
        )
    })?;
    if !m.eligible() {
        return Err(violates(
            "NoAllocationOnIneligibleMachine",
            format!(
                "machine {id} is not eligible (state {:?}, reachable {}, joined {})",
                m.state, m.reachable, m.joined
            ),
        ));
    }
    Ok(m)
}

/// Whether machine `id` is being vacated (draining or leaving): a copy there is moved away
/// (decision 24). A machine that is gone counts as vacated.
pub(crate) fn vacating(c: &Connection, id: MachineId) -> Result<bool> {
    Ok(db::get_machine(c, id)?.is_none_or(|m| {
        matches!(
            m.state,
            OperationalState::Draining | OperationalState::Leaving
        )
    }))
}

/// Whether the rollout of `generation` of `instance`'s pod halted (rule 4, `rollout_state`
/// `failed`).
fn rollout_halted(c: &Connection, instance: &InstanceId, generation: u64) -> Result<bool> {
    super::rollout::has_failed(c, &instance.app, &instance.pod, generation)
}

/// Whether copy `a` is being retired: it is stopping, or its machine is being vacated, so a
/// replacement copy of its slot and generation may be placed (G04_SingleOwner, decision 24).
pub(crate) fn retiring(c: &Connection, a: &AllocationRecord) -> Result<bool> {
    Ok(a.state == AllocationState::Stopping || vacating(c, a.machine)?)
}

/// `Allocate`, and with `beside_others` `AllocateSurge`: the same without the rule that no
/// other instance of the pod is surging or moving.
pub(crate) fn allocate(
    ctx: &Ctx<'_>,
    instance: &InstanceId,
    machine: MachineId,
    generation: u64,
    digest: &ImageDigest,
    beside_others: bool,
) -> Response {
    let m = ctx.allocations.borrow_mut().machine(ctx.c, machine)?;
    {
        let mut cache = ctx.allocations.borrow_mut();
        if cache.zones.is_none() {
            cache.zones = Some(super::zones::Policy::current(ctx.c)?);
        }
        if let Some(policy) = &cache.zones
            && policy.enabled()
            && !policy.allows(&m, super::machines::is_controller(ctx.c, machine)?)
        {
            return Err(Error::conflict(
                "machine is reserved for cluster work or its zone is not available",
            ));
        }
    }
    if is_job_instance(instance) {
        return Err(Error::invalid(
            "job attempts are placed by RecordJobAttempt",
        ));
    }

    // The instance must still be desired at this generation.
    let not_desired = |why: String| {
        violates(
            "G04_SingleOwner",
            format!("{instance} is not desired: {why}"),
        )
    };
    let specs = {
        let mut cache = ctx.allocations.borrow_mut();
        let app = cache.app(ctx.c, &instance.app)?;
        let pod = cache.pod(ctx.c, &instance.app, &instance.pod)?;
        (app, pod)
    };
    let Some((app, _)) = specs.0 else {
        return Err(not_desired("no such app".into()));
    };
    let Some((pod, current)) = specs.1 else {
        return Err(not_desired("no such pod".into()));
    };
    if app.stopped {
        return Err(not_desired("stopped".into()));
    }
    let prefix = format!("{}/{}/", instance.app, instance.pod);
    if instance.ordinal >= pod.replicas {
        return Err(not_desired(format!(
            "ordinal outside {} replicas",
            pod.replicas
        )));
    }
    // 1.2.12: the version before has slots of its own during the steps of a rollout, while it is
    // kept and after the rollout failed. A copy of it runs what it ran before.
    let versions = super::steps::of(ctx.c, &instance.app, &instance.pod)?;
    let beside = versions.and_then(|v| Some((v.new_pods(current, pod.replicas)?, v.before?)));
    // 1.3.1: a slot with a disk is for one version at a time.
    let slot = disk_slots::of(ctx.c, instance)?;
    if let Some(due) = slot
        .as_ref()
        .map(|s| s.due(current))
        .filter(|due| *due != generation)
    {
        return Err(not_desired(format!("its slot is for generation {due}")));
    }
    let before = match &slot {
        Some(slot) => slot.template.as_ref(),
        None => beside.as_ref().map(|(_, b)| b),
    };
    let before = before.filter(|b| b.generation == generation);
    let (app, pod) = match before {
        Some(b) => (
            std::rc::Rc::new(App {
                env: b.env.clone(),
                secrets: b.secrets.clone(),
                ..(*app).clone()
            }),
            std::rc::Rc::new(b.pod.clone()),
        ),
        None => (app, pod),
    };
    if let Some((slots, _)) = &beside
        && generation == current
        && instance.ordinal >= *slots
    {
        return Err(not_desired(format!(
            "generation {generation} has {slots} pods at this step of its rollout"
        )));
    }
    let mut rows = db::allocs_of_instance(ctx.c, instance)?;
    // G07_NoConcurrentStatefulWriter: whatever versions the slot had, two pods never mount one of
    // its disks. The one before may still write until its machine says that it is gone.
    for a in &rows {
        if disk_slots::writes_with(ctx.c, a, &pod)? {
            return Err(violates(
                "OneCopyPerStatefulOrdinal",
                format!(
                    "{instance}: generation {} still has its disk on machine {}",
                    a.generation, a.machine
                ),
            ));
        }
    }
    // Copies of a version that has other slots are not in the way.
    let same_slot = |a: &AllocationRecord| {
        (beside.as_ref())
            .is_none_or(|(_, b)| (a.generation <= b.generation) == (generation <= b.generation))
    };
    rows.retain(same_slot);
    // Rule 4: while the rollout of the current generation is halted, its copies stand beside
    // the older ones that serve and nothing retires them; they are no surge in progress.
    let halted = rollout_halted(ctx.c, instance, current)?.then_some(current);
    if before.is_some() || (slot.is_some() && generation == current) {
        // Its slot is empty or its machine is being vacated (G04 below).
    } else if generation != current {
        // Decision 24 under a halted rollout: a drain moves the copy that serves, an older
        // generation's, off a draining or leaving machine (G04 below: every copy of that
        // generation is being retired). Anything else wants the current generation.
        let mut moved = false;
        if halted.is_some() && generation < current {
            for a in rows.iter().filter(|a| a.generation == generation) {
                moved |= a.state == AllocationState::Active && vacating(ctx.c, a.machine)?;
            }
        }
        if !moved {
            return Err(not_desired(format!(
                "generation {generation} is not current {current}"
            )));
        }
    } else if halted.is_some()
        && (!rows.is_empty()
            || super::trial::of(ctx.c, &instance.app, &instance.pod)?
                .is_some_and(|t| t.failed >= current))
    {
        // Rule 4: a halted rollout replaces nothing more; its slots keep the copies they have.
        return Err(violates(
            "RolloutHalted",
            format!("the rollout of generation {generation} of {prefix} is halted"),
        ));
    }

    // G04_SingleOwner (1.1.0, decision 24): at most one copy of (instance, generation) that is
    // not being retired. A second copy is admitted only while every other copy of this
    // generation is being retired ([`retiring`]: stopping, or on a draining or leaving
    // machine): the move of a drain, surge then retire. Never two copies on one machine.
    for a in rows.iter().filter(|a| a.generation == generation) {
        if a.machine == machine
            || (!retiring(ctx.c, a)? && !super::zones::can_move(ctx.c, a, &m, &prefix)?)
        {
            return Err(violates(
                "G04_SingleOwner",
                format!(
                    "{instance} generation {generation} is already allocated on machine {}",
                    a.machine
                ),
            ));
        }
    }
    if !rows.is_empty() {
        // OneCopyPerStatefulOrdinal: a stateful instance never has two rows (its volume moves
        // with it: stop, then start).
        if slot.is_some() || is_stateful(ctx.c, &instance.app, &pod)? {
            return Err(violates(
                "OneCopyPerStatefulOrdinal",
                format!("{instance} is stateful and still allocated"),
            ));
        }
        // AtMostOneSurge (SurgeFree): the new row replaces exactly one older row (an older
        // generation, or this generation's copy that a drain moves), and no other instance of
        // the pod is surging or moving. A halted rollout's copies do not count (above), except
        // in a slot that gets one more of them.
        // Neither does a copy whose trial this generation cut short: it goes at once.
        let trial = super::trial::of(ctx.c, &instance.app, &instance.pod)?;
        let leftover = |a: &AllocationRecord| {
            a.generation < current && trial.as_ref().is_some_and(|t| a.generation > t.reserve)
        };
        let counts = |a: &AllocationRecord| {
            !leftover(a) && (Some(a.generation) != halted || a.generation == generation)
        };
        let counted: Vec<&AllocationRecord> = rows.iter().filter(|a| counts(a)).collect();
        if counted.len() > 1 || counted.iter().any(|a| a.generation > generation) {
            return Err(violates(
                "AtMostOneSurge",
                format!("{instance} already has a newer or a second row"),
            ));
        }
        let pod_rows = if beside_others {
            Vec::new()
        } else {
            db::allocs_with_prefix(ctx.c, &prefix)?
        };
        let mut per_instance: BTreeMap<&InstanceId, usize> = BTreeMap::new();
        let surge =
            |a: &&AllocationRecord| Some(a.generation) != halted && !leftover(a) && same_slot(a);
        for a in pod_rows.iter().filter(surge) {
            *per_instance.entry(&a.instance).or_default() += 1;
        }
        if per_instance.iter().any(|(i, n)| *i != instance && *n > 1) {
            return Err(violates(
                "AtMostOneSurge",
                format!("another instance of {prefix} is already surging"),
            ));
        }
    }

    // G22_OneDigestPerGeneration.
    if digest.0.is_empty() {
        return Err(Error::invalid("an allocation needs an image digest"));
    }
    let fixed: Option<String> = ctx
        .c
        .query_row(
            "SELECT digest FROM generation_digest WHERE app = ?1 AND pod = ?2 AND generation = ?3",
            params![instance.app, instance.pod, db::i(generation)],
            |r| r.get(0),
        )
        .optional()?;
    match fixed {
        Some(d) if d != digest.0 => {
            return Err(violates(
                "G22_OneDigestPerGeneration",
                format!("generation {generation} of {prefix} runs {d}"),
            ));
        }
        Some(_) => {}
        None => {
            ctx.c.execute(
                "INSERT INTO generation_digest (app, pod, generation, digest) VALUES (?1, ?2, ?3, ?4)",
                params![instance.app, instance.pod, db::i(generation), digest.0],
            )?;
        }
    }

    // A disk can acquire a zone after the scheduler takes its snapshot. Recheck
    // every physical disk that this copy mounts before committing any replacement.
    if instance.pod == super::volumes::MAIN_POD && !pod.mounts.is_empty() {
        let elsewhere: Vec<(String, String)> = {
            let mut st = ctx.c.prepare_cached(
                "SELECT name, zone FROM provisioned_volume
                 WHERE app=?1 AND slot=?2 AND removed=0 AND zone IS NOT NULL AND zone<>''
                   AND zone IS NOT ?3 ORDER BY name",
            )?;
            let of = params![instance.app, instance.ordinal, m.info.facts.zone];
            let rows = st.query_map(of, |r| Ok((r.get(0)?, r.get(1)?)))?;
            rows.collect::<rusqlite::Result<_>>()?
        };
        let incompatible = elsewhere
            .into_iter()
            .find(|(name, _)| pod.mounts_volume(name));
        if let Some((volume, zone)) = incompatible {
            return Err(Error::conflict(format!(
                "{instance}: volume {volume:?} requires zone {zone:?}"
            )));
        }
    }

    // G14_PersistentStorageSurvivesReplacement: an instance whose local persistent volume
    // already holds data on a machine is placed on that machine only, until the machine is
    // removed or the volume deleted.
    let bound = machine_bound_volumes(ctx.c, &instance.app, &pod)?;
    let mut stored = 0u64;
    for (scope, volume, size) in &bound {
        let home: Option<String> = ctx
            .c
            .query_row(
                "SELECT machine FROM volume_home WHERE instance = ?1 AND scope = ?2 AND volume = ?3",
                params![instance.to_string(), scope, volume],
                |r| r.get(0),
            )
            .optional()?;
        let Some(home) = home else {
            continue;
        };
        if home != machine.to_string() {
            return Err(violates(
                "G14_PersistentStorageSurvivesReplacement",
                format!("{instance}: volume {volume:?} holds its data on machine {home}"),
            ));
        }
        stored = stored.saturating_add(*size);
    }

    let placement = pod
        .placement
        .clone()
        .unwrap_or_else(|| app.placement.clone());
    let mut qty = resources_quantity(pod.resources.as_ref())?;
    // 1.2.3: the label quotas of the app (`state::quota`), which the scheduler checked too. (1.3.1)
    // None keeps out a version that worked in the slot before another one was tried.
    if !slot.as_ref().is_some_and(|s| s.returns(generation)) {
        super::quota::check(ctx.c, instance, &super::quota::need(pod.resources.as_ref()))?;
    }
    // 1.1.0 (P6), rule 1: the declared size of the pod's local volumes is disk it holds on
    // the machine (the quota above counts requests only).
    let (volume_disk, _) = super::machines::pod_volume_disk(ctx.c, &instance.app, &pod)?;
    qty.disk_bytes = qty.disk_bytes.saturating_add(volume_disk);
    // A slot with a volume stored here has no other row (OneCopyPerStatefulOrdinal above), so
    // that volume is in the machine's used disk. The slot takes it over below.
    let need = super::machines::slot_need(qty, stored);
    // 1.1.0 (P6), rule 2: the image must support the machine's architecture.
    let platforms = super::read::image_platforms_of(ctx.c, &instance.app)?;
    if let Some(archs) = platforms.get(&pod.image).filter(|a| !a.is_empty()) {
        let arch = crate::scheduler::model::machine_architecture(&m.info);
        if !archs.contains(&arch) {
            return Err(Error::conflict(format!(
                "{instance}: image {} supports {}, not machine {}'s {arch}",
                pod.image,
                archs.join(", "),
                m.id
            )));
        }
    }
    let ip = {
        let mut cache = ctx.allocations.borrow_mut();
        let EntryCache {
            reservations, iso, ..
        } = &mut *cache;
        let held = match reservations.entry(machine) {
            std::collections::btree_map::Entry::Occupied(entry) => entry.into_mut(),
            std::collections::btree_map::Entry::Vacant(entry) => {
                entry.insert(Reservations::read(ctx.c, machine)?)
            }
        };
        let need = held.counting.of(need);
        check_fit_with(ctx.c, iso, held, &m, instance, &placement, need)?
    };
    let ip = insert_alloc(ctx, instance, machine, generation, &digest.0, qty, ip)?;
    if generation > 1 && generation == current && !is_stateful(ctx.c, &instance.app, &pod)? {
        super::trial::placed(ctx, instance, generation)?;
    }
    if let Some(slot) = &slot {
        disk_slots::placed(ctx, instance, slot, machine)?;
    }
    super::secrets::pin_assignment(
        ctx,
        instance,
        generation,
        Some(&app),
        &pod.image,
        pod.image_credentials.as_ref(),
        &pod.files,
        false,
    )?;
    for (scope, volume, _) in &bound {
        let fresh = ctx.c.execute(
            "INSERT OR IGNORE INTO volume_home (instance, scope, volume, machine)
             VALUES (?1, ?2, ?3, ?4)",
            params![instance.to_string(), scope, volume, machine.to_string()],
        )?;
        if scope == &instance.app && instance.pod == super::deploy::MAIN_POD {
            super::volumes::bind_local(ctx, instance, volume, &m, fresh == 1)?;
        }
        // Usage: this commit creates the slot's volume on the machine; it is charged from here.
        if fresh == 1 {
            super::usage::slot_volume_created(ctx, instance, scope, volume)?;
        }
    }
    if let Some(a) = db::get_alloc_at(ctx.c, instance, generation, ctx.idx)? {
        super::rollout::pod_event(ctx, event_type::POD_SCHEDULED, &a)?;
    }
    // Record the reservation after the last fallible write. A rejected allocation never
    // changes cached reservations. A failed savepoint release aborts the entry and drops the cache.
    if let Some(held) = ctx.allocations.borrow_mut().reservations.get_mut(&machine) {
        held.add(
            instance.to_string(),
            db::i(generation),
            instance.clone(),
            ip,
            Quantity {
                cpu_milli: db::u(db::i(need.cpu_milli)),
                memory_bytes: db::u(db::i(need.memory_bytes)),
                disk_bytes: db::u(db::i(need.disk_bytes)),
                gpu: need.gpu,
            },
        );
    }
    Ok(Outcome::Done)
}

/// Whether the instance counts as stateful for the "Release" rule. An instance whose pod is
/// gone is treated as stateful (no shortcut) unless it is a job attempt.
fn instance_stateful(c: &Connection, a: &AllocationRecord) -> Result<bool> {
    let instance = &a.instance;
    if is_job_instance(instance) {
        return Ok(false);
    }
    if db::pod_allocation_deleted(c, instance, a.generation)? {
        return Ok(true);
    }
    match super::steps::version_of(c, a)? {
        Some(pod) => is_stateful(c, &instance.app, &pod),
        None => Ok(true),
    }
}

/// Rule "Release": stop intent first; the row goes only when the machine confirms the
/// container removed, except for a stateless pod instance (never a job attempt) on a machine
/// committed unreachable.
///
/// `allocated_at` names the copy (A16; the reconciler's stop intents and a machine's
/// confirmation always name it). Without it the release is about every copy of the
/// instance's generation: a job attempt has one, and a scale-down stops each copy of a slot
/// it drops.
pub(crate) fn release(
    ctx: &Ctx<'_>,
    instance: &InstanceId,
    generation: u64,
    confirmed: bool,
    allocated_at: Option<LogIndex>,
) -> Response {
    let copies = match allocated_at {
        Some(at) => db::get_alloc_at(ctx.c, instance, generation, at)?
            .into_iter()
            .collect(),
        None => db::allocs_of_generation(ctx.c, instance, generation)?,
    };
    let mut done = false;
    for a in &copies {
        done |= matches!(
            release_copy(ctx, a, confirmed, allocated_at.is_some())?,
            Outcome::Done
        );
    }
    Ok(if done {
        Outcome::Done
    } else {
        Outcome::Ignored
    })
}

/// [`release`] of one copy.
fn release_copy(
    ctx: &Ctx<'_>,
    a: &AllocationRecord,
    confirmed: bool,
    exact_copy: bool,
) -> Response {
    let instance = &a.instance;
    if confirmed {
        // A16: a machine's confirmation names the allocation it saw removed; a late one for
        // an earlier allocation of this instance and generation finds no row.
        if a.state != AllocationState::Stopping {
            return Ok(Outcome::Ignored);
        }
        delete_released(ctx, a)?;
        if is_job_instance(instance) {
            // COR-019: a job attempt stopped this way (drain, leave) is preempted.
            super::jobs::allocation_released(ctx, instance)?;
        }
        return Ok(Outcome::Done);
    }
    let machine = db::get_machine(ctx.c, a.machine)?;
    // G07_NoConcurrentStatefulWriter: a stateful instance has no exception on any path; its
    // row stays until the machine confirms or the machine is force-removed.
    let stateful = instance_stateful(ctx.c, a)?;
    let unreachable = machine.as_ref().map(|m| !m.reachable).unwrap_or(true);
    // ForbidNeverOverlaps: a job attempt's container may still run
    // on a machine committed unreachable, and its run counts as running until that is
    // confirmed. Its row goes only with the machine's removal report or the machine's
    // removal (`machines::remove`), never by this shortcut.
    let job_attempt = is_job_instance(instance);
    if !stateful && !job_attempt && unreachable {
        // ReallocateOnlyWhenCommittedUnreachable: the committed flag, never a hint.
        delete_released(ctx, a)?;
        return Ok(Outcome::Done);
    }
    // A stale release (even a drain proposal) cannot retire a trial reserve.
    // Replacing a duplicate with another copy of that reserve remains safe.
    if exact_copy
        && !stateful
        && !job_attempt
        && a.state == AllocationState::Active
        && a.status == CommittedStatus::Ready
        && super::trial::of(ctx.c, &instance.app, &instance.pod)?
            .is_some_and(|t| a.generation <= t.reserve)
        && let Some((pod, current)) =
            db::get_typed::<Pod>(ctx.c, Kind::Pod, &instance.app, &instance.pod)?
        && a.generation < current
        && instance.ordinal < pod.replicas
        && db::get_typed::<App>(ctx.c, Kind::App, "", &instance.app)?
            .is_some_and(|(app, _)| !app.stopped)
    {
        let mut duplicate = false;
        for q in db::allocs_of_generation(ctx.c, instance, a.generation)? {
            if q.allocated_at != a.allocated_at
                && q.state == AllocationState::Active
                && q.status == CommittedStatus::Ready
                && db::get_machine(ctx.c, q.machine)?.is_some_and(|m| m.joined && m.reachable)
            {
                duplicate = true;
            }
        }
        if !duplicate {
            return Ok(Outcome::Ignored);
        }
    }
    // The reconciler names an exact copy. A replacement found in its snapshot may
    // have lost readiness before this stop intent reached the committed log.
    if exact_copy
        && !stateful
        && !job_attempt
        && a.state == AllocationState::Active
        && a.status == CommittedStatus::Ready
        && !machine.is_some_and(|m| {
            matches!(
                m.state,
                OperationalState::Draining | OperationalState::Leaving
            )
        })
        && !can_retire_ready_generation(ctx, a)?
    {
        return Ok(Outcome::Ignored);
    }
    stop_intent(ctx, a)
}

/// `ReplaceSlot`: the stop intent of `instance`'s outdated copy, for its replacement in a slot
/// with a persistent volume. Another slot may have lost its pod, or the rollout may have failed,
/// since the leader looked: then nothing stops.
pub(crate) fn replace_slot(
    ctx: &Ctx<'_>,
    instance: &InstanceId,
    generation: u64,
    allocated_at: LogIndex,
) -> Response {
    let Some(old) = db::get_alloc_at(ctx.c, instance, generation, allocated_at)? else {
        return Ok(Outcome::Ignored);
    };
    let Some((pod, current)) =
        db::get_typed::<Pod>(ctx.c, Kind::Pod, &instance.app, &instance.pod)?
    else {
        return Ok(Outcome::Ignored);
    };
    if let Some(slot) = disk_slots::of(ctx.c, instance)?
        && old.state == AllocationState::Active
        && instance.ordinal < pod.replicas
    {
        return disk_slots::replace(ctx, &old, &slot, &pod, current);
    }
    if old.state != AllocationState::Active
        || generation >= current
        || instance.ordinal >= pod.replicas
        || !is_stateful(ctx.c, &instance.app, &pod)?
        || rollout_halted(ctx.c, instance, current)?
    {
        return Ok(Outcome::Ignored);
    }
    // Routed pods take requests as soon as they are ready. Pace the next replacement.
    let paced = super::trial::routed(ctx.c, &instance.app, &instance.pod)?;
    let settled = |a: &AllocationRecord| -> Result<bool> {
        let detail = super::rollout::detail_at(ctx.c, &a.instance, a.generation, a.allocated_at)?;
        Ok(!paced || super::rollout::PodDetail::held(detail.as_ref(), ctx.at))
    };
    let mut up = BTreeSet::new();
    for a in db::allocs_with_prefix(ctx.c, &format!("{}/{}/", instance.app, instance.pod))? {
        if a.state == AllocationState::Active
            && (a.generation < current || (a.status == CommittedStatus::Ready && settled(&a)?))
        {
            up.insert(a.instance.ordinal);
        }
    }
    if !(0..pod.replicas).all(|n| up.contains(&n)) {
        return Ok(Outcome::Ignored);
    }
    stop_intent(ctx, &old)
}

/// Keep a desired old slot in service until a reachable replacement can take traffic.
fn can_retire_ready_generation(ctx: &Ctx<'_>, old: &AllocationRecord) -> Result<bool> {
    let instance = &old.instance;
    let Some((pod, current)) =
        db::get_typed::<Pod>(ctx.c, Kind::Pod, &instance.app, &instance.pod)?
    else {
        return Ok(true);
    };
    if old.generation >= current || instance.ordinal >= pod.replicas {
        return Ok(true);
    }
    let app = db::get_typed::<App>(ctx.c, Kind::App, "", &instance.app)?;
    if app.is_none_or(|(app, _)| app.stopped) {
        return Ok(true);
    }

    let trial = super::trial::of(ctx.c, &instance.app, &instance.pod)?;
    if let Some(trial) = trial.as_ref().filter(|t| old.generation > t.reserve)
        && super::trial::reserve_serves(ctx.c, instance, trial)?
    {
        // Another deploy cut its trial short, or it failed: the version before serves.
        return Ok(true);
    }
    let halted = rollout_halted(ctx.c, instance, current)?;
    for next in db::allocs_of_instance(ctx.c, instance)? {
        if next.allocated_at == old.allocated_at
            || next.generation < old.generation
            || next.state != AllocationState::Active
            || next.status != CommittedStatus::Ready
            || !db::get_machine(ctx.c, next.machine)?.is_some_and(|m| m.joined && m.reachable)
        {
            continue;
        }
        if next.generation == old.generation {
            return Ok(true);
        }
        if trial.is_some() && next.generation != current {
            continue; // a version whose trial was cut short replaces nothing
        }
        let detail =
            super::rollout::detail_at(ctx.c, instance, next.generation, next.allocated_at)?;
        if !halted && super::rollout::PodDetail::held(detail.as_ref(), ctx.at) {
            return Ok(true);
        }
    }
    Ok(false)
}

/// Keeps the row until the worker confirms removal, including for a deleted pod.
pub(super) fn stop_intent(ctx: &Ctx<'_>, a: &AllocationRecord) -> Response {
    if a.state == AllocationState::Stopping {
        return Ok(Outcome::Ignored);
    }
    if !is_job_instance(&a.instance)
        && a.status == CommittedStatus::Ready
        && !super::zones::can_retire(ctx, a)?
    {
        return Ok(Outcome::Ignored);
    }
    ctx.c.execute(
        "UPDATE allocation SET state = 'stopping', changed_at = ?2 WHERE instance = ?1
         AND generation = ?3 AND allocated_at = ?4",
        params![
            a.instance.to_string(),
            db::i(ctx.idx),
            db::i(a.generation),
            db::i(a.allocated_at)
        ],
    )?;
    super::trial::withdrawn(ctx.c, a)?;
    super::rollout::pod_event(ctx, event_type::POD_DRAINING, a)?;
    if a.status == CommittedStatus::Ready {
        super::route_receipts::target_changed(ctx, &a.instance.app, &a.instance.pod)?;
        open_stop_gate(ctx, a)?;
    }
    Ok(Outcome::Done)
}

/// (1.1.0, decision 56) `ReleaseUnacknowledged`: the leader suspects the machine of a pod it
/// never acknowledged. Only a stateless app pod (never a job or handler attempt, FT-029),
/// still active and `scheduled`, with no start receipt, on a machine still committed
/// reachable (an unreachable one goes down [`release`]); anything else is ignored.
pub(crate) fn release_unacknowledged(
    ctx: &Ctx<'_>,
    instance: &InstanceId,
    generation: u64,
    allocated_at: LogIndex,
) -> Response {
    let Some(a) = db::get_alloc_at(ctx.c, instance, generation, allocated_at)? else {
        return Ok(Outcome::Ignored);
    };
    if is_job_instance(instance)
        || a.state != AllocationState::Active
        || a.status != CommittedStatus::Scheduled
        || instance_stateful(ctx.c, &a)?
        || !db::get_machine(ctx.c, a.machine)?.is_some_and(|m| m.reachable)
    {
        return Ok(Outcome::Ignored);
    }
    let started: bool = ctx.c.query_row(
        "SELECT EXISTS(SELECT 1 FROM pod_start_receipt
         WHERE instance = ?1 AND generation = ?2 AND allocated_at = ?3)",
        params![instance.to_string(), db::i(generation), db::i(allocated_at)],
        |r| r.get(0),
    )?;
    if started {
        return Ok(Outcome::Ignored);
    }
    // The machine did not confirm the stop: its reserved time ends at this entry all the same.
    delete_released(ctx, &a)?;
    Ok(Outcome::Done)
}

// ─────────────────────────── the stop gate (decision 55) ───────────────────────────
//
// A pod leaves the routes and the names before it is stopped. The stop intent withdraws it:
// from that entry on no view lists its endpoint (`machine::view` refreshes its endpoint book
// past the withdrawal before it answers), so each machine's resolver and proxy drop it as soon
// as they load such a view, and each machine reports the index it loaded (`RecordViewLoaded`).
// The pod's machine sends SIGTERM only once the gate passed: every other reachable machine
// reported a loaded view at or past the withdrawal (checked here, deterministically, at each
// report), or the leader passed it (`PassStopGates`: 5 s after the withdrawal, or once the
// machines that did not report are suspected); and once its own resolver and proxy are past it
// (`machine::reconciler`). Everything the gate decides on is committed, so a leader change or a
// daemon restart neither loses nor skips it. Only a pod that was ready is in any resolver or
// proxy; any other stop has no gate.

/// The longest a stop waits for the other machines after the withdrawal (decision 55).
pub(crate) const STOP_GATE_MS: Millis = 5_000;
/// `state_meta`: the withdrawal index of the newest stop gate that waits for other machines.
/// Every view carries it; a machine reports its loaded view while it is past what it reported.
pub(crate) const STOP_GATE_AT: &str = "stop_gate_at";

/// One stop gate as `stop_gate` holds it.
#[derive(Clone, Debug, PartialEq)]
pub(crate) struct StopGateRow {
    pub allocation: PodStartReceipt,
    pub machine: MachineId,
    pub withdrawn_at: LogIndex,
    pub withdrawn_ms: Millis,
    pub passed: bool,
}

/// The stop gates of `machine`'s allocations (`None`: of every machine), passed ones too unless
/// `pending_only`.
pub(crate) fn stop_gates(
    c: &Connection,
    machine: Option<MachineId>,
    pending_only: bool,
) -> Result<Vec<StopGateRow>> {
    let mut st = c.prepare_cached(
        "SELECT instance, generation, allocated_at, machine, withdrawn_at, withdrawn_ms,
                passed_at IS NOT NULL
         FROM stop_gate
         WHERE (?1 IS NULL OR machine = ?1) AND (?2 = 0 OR passed_at IS NULL)
         ORDER BY instance, generation, allocated_at",
    )?;
    let mut rows = st.query(params![machine.map(|m| m.to_string()), pending_only])?;
    let mut out = Vec::new();
    while let Some(r) = rows.next()? {
        let (instance, machine): (String, String) = (r.get(0)?, r.get(3)?);
        out.push(StopGateRow {
            allocation: PodStartReceipt {
                instance: instance
                    .parse()
                    .map_err(|_| Error::internal("bad instance in state.db"))?,
                generation: db::u(r.get(1)?),
                allocated_at: db::u(r.get(2)?),
            },
            machine: machine.parse()?,
            withdrawn_at: db::u(r.get(4)?),
            withdrawn_ms: r.get(5)?,
            passed: r.get(6)?,
        });
    }
    Ok(out)
}

/// Opens the stop gate of `a`, a ready pod withdrawn by this entry. With no other reachable
/// machine to wait for (a one-machine cluster) it passes at once.
fn open_stop_gate(ctx: &Ctx<'_>, a: &AllocationRecord) -> Result<()> {
    if is_job_instance(&a.instance) {
        return Ok(());
    }
    let others: bool = ctx
        .c
        .prepare_cached(
            "SELECT EXISTS(SELECT 1 FROM machine WHERE joined = 1 AND reachable = 1 AND id != ?1)",
        )?
        .query_row([a.machine.to_string()], |r| r.get(0))?;
    ctx.c.execute(
        "INSERT INTO stop_gate (instance, generation, allocated_at, machine, withdrawn_at,
                                withdrawn_ms, passed_at)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7)
         ON CONFLICT (instance, generation, allocated_at) DO NOTHING",
        params![
            a.instance.to_string(),
            db::i(a.generation),
            db::i(a.allocated_at),
            a.machine.to_string(),
            db::i(ctx.idx),
            ctx.at,
            (!others).then(|| db::i(ctx.idx)),
        ],
    )?;
    if others {
        db::meta_set(ctx.c, STOP_GATE_AT, db::i(ctx.idx))?;
    }
    Ok(())
}

/// Passes every waiting gate whose other reachable machines all reported a loaded view at or
/// past its withdrawal.
fn pass_reported_gates(ctx: &Ctx<'_>) -> Result<usize> {
    Ok(ctx
        .c
        .prepare_cached(
            "UPDATE stop_gate SET passed_at = ?1
             WHERE passed_at IS NULL AND NOT EXISTS (
                 SELECT 1 FROM machine m LEFT JOIN machine_view_loaded l ON l.machine = m.id
                 WHERE m.joined = 1 AND m.reachable = 1 AND m.id != stop_gate.machine
                   AND COALESCE(l.idx, 0) < stop_gate.withdrawn_at)",
        )?
        .execute([db::i(ctx.idx)])?)
}

/// `RecordViewLoaded`: machine `machine`'s resolver and proxy are past view index `index`.
pub(crate) fn record_view_loaded(ctx: &Ctx<'_>, machine: MachineId, index: LogIndex) -> Response {
    // A view is cut from committed state: it never names an index this entry has not passed.
    if index >= ctx.idx {
        return Err(Error::invalid(format!(
            "machine {machine} reports view {index}, which is not committed before {}",
            ctx.idx
        )));
    }
    if !db::get_machine(ctx.c, machine)?.is_some_and(|m| m.joined) {
        return Ok(Outcome::Ignored);
    }
    let changed = ctx.c.execute(
        "INSERT INTO machine_view_loaded (machine, idx) VALUES (?1, ?2)
         ON CONFLICT (machine) DO UPDATE SET idx = excluded.idx
         WHERE excluded.idx > machine_view_loaded.idx",
        params![machine.to_string(), db::i(index)],
    )?;
    if changed == 0 {
        return Ok(Outcome::Ignored);
    }
    pass_reported_gates(ctx)?;
    Ok(Outcome::Done)
}

/// `RecordImagePlatform`: the machine of the current allocation read `platform`
/// (`os/architecture`) from its image and did not start it. The image, by the allocation's
/// digest, is that platform's from now on (`read::learned_architectures`): the first answer
/// wins, as an image's own platform never changes. The reconciler then takes the pod's
/// copies from machines of another architecture and the scheduler places it where it runs.
pub(crate) fn record_image_platform(
    ctx: &Ctx<'_>,
    instance: &InstanceId,
    generation: u64,
    machine: MachineId,
    allocated_at: LogIndex,
    platform: &str,
) -> Response {
    if !crate::machine::facts::valid_platform(platform) {
        return Err(Error::invalid(format!(
            "{platform:?} is no image platform (os/architecture)"
        )));
    }
    let Some(a) = db::get_alloc_at(ctx.c, instance, generation, allocated_at)? else {
        return Ok(Outcome::Ignored);
    };
    if a.state != AllocationState::Active
        || a.machine != machine
        || crate::scheduler::pinned_digest(&format!("x@{}", a.digest.0)).is_none()
    {
        return Ok(Outcome::Ignored);
    }
    let changed = ctx.c.execute(
        "INSERT OR IGNORE INTO image_platform (digest, platform) VALUES (?1, ?2)",
        params![a.digest.0, platform],
    )?;
    if changed == 0 {
        return Ok(Outcome::Ignored);
    }
    Ok(Outcome::Done)
}

/// `PassStopGates`: the leader passes these gates (its [`StopGateTask`] decided it).
pub(crate) fn pass_stop_gates(ctx: &Ctx<'_>, allocations: &[PodStartReceipt]) -> Response {
    if allocations.len() > MAX_BATCH {
        return Err(Error::invalid(format!(
            "at most {MAX_BATCH} stop gates pass in one entry"
        )));
    }
    let mut passed = 0;
    for a in allocations {
        passed += ctx.c.execute(
            "UPDATE stop_gate SET passed_at = ?4
             WHERE instance = ?1 AND generation = ?2 AND allocated_at = ?3 AND passed_at IS NULL",
            params![
                a.instance.to_string(),
                db::i(a.generation),
                db::i(a.allocated_at),
                db::i(ctx.idx)
            ],
        )?;
    }
    Ok(if passed > 0 {
        Outcome::Done
    } else {
        Outcome::Ignored
    })
}

/// Leader task of the stop gate: passes a gate 5 s after its withdrawal (by the leader's
/// clock against the withdrawing entry's time, both committed or leader-stamped), and a gate
/// whose missing reports are all from machines SWIM suspects (or declared dead or gone), or
/// from machines that are no longer reachable or joined.
#[derive(Default)]
pub(crate) struct StopGateTask;

#[async_trait::async_trait]
impl crate::leader::LeaderTask for StopGateTask {
    fn name(&self) -> &'static str {
        "stop-gate"
    }

    fn interval(&self, _cfg: &crate::NodeConfig) -> std::time::Duration {
        std::time::Duration::from_millis(200)
    }

    async fn tick(&mut self, ctx: &crate::leader::LeaderContext) -> Result<()> {
        let (gates, machines) = ctx.state.read(|c| {
            let gates = stop_gates(c, None, true)?;
            if gates.is_empty() {
                return Ok((gates, Vec::new()));
            }
            let mut st = c.prepare_cached(
                "SELECT m.id, COALESCE(l.idx, 0) FROM machine m
                 LEFT JOIN machine_view_loaded l ON l.machine = m.id
                 WHERE m.joined = 1 AND m.reachable = 1",
            )?;
            let rows = st.query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?)))?;
            let mut machines = Vec::new();
            for row in rows {
                let (id, loaded) = row?;
                machines.push((id.parse::<MachineId>()?, db::u(loaded)));
            }
            Ok((gates, machines))
        })?;
        if gates.is_empty() {
            return Ok(());
        }
        use crate::swim::Liveness;
        let waited: Vec<(MachineId, LogIndex)> = machines
            .into_iter()
            .filter(|(m, _)| {
                !matches!(
                    ctx.swim.liveness(*m),
                    Some(Liveness::Suspect | Liveness::Dead | Liveness::Left)
                )
            })
            .collect();
        let now = now_ms();
        let passing: Vec<PodStartReceipt> = gates
            .into_iter()
            .filter(|g| {
                let timed_out = now.saturating_sub(g.withdrawn_ms) >= STOP_GATE_MS;
                let pass = timed_out
                    || waited
                        .iter()
                        .all(|(m, loaded)| *m == g.machine || *loaded >= g.withdrawn_at);
                if pass {
                    let how = if timed_out {
                        "after 5 s"
                    } else {
                        "without the suspected"
                    };
                    tracing::debug!(instance = %g.allocation.instance, "stop gate passes {how}");
                    if crate::probe::loud() {
                        eprintln!(
                            "STOP_GATE_LEADER instance={} after_ms={} {how}",
                            g.allocation.instance,
                            now.saturating_sub(g.withdrawn_ms)
                        );
                    }
                }
                pass
            })
            .map(|g| g.allocation)
            .collect();
        if passing.is_empty() {
            return Ok(());
        }
        let commands: Vec<Command> = passing
            .chunks(MAX_BATCH)
            .map(|c| Command::PassStopGates {
                allocations: c.to_vec(),
            })
            .collect();
        for result in ctx.propose_each(commands).await {
            match result {
                Ok(Ok(_)) => {}
                Ok(Err(e)) => tracing::debug!("stop gate pass rejected: {e}"),
                Err(e) => return Err(e),
            }
        }
        Ok(())
    }
}

fn delete_released(ctx: &Ctx<'_>, a: &AllocationRecord) -> Result<()> {
    db::delete_alloc_copy(ctx.c, a)?;
    disk_slots::emptied(ctx, &a.instance)?;
    if a.state == AllocationState::Active {
        super::trial::withdrawn(ctx.c, a)?;
    }
    // The end of the allocation's reserved time: the stop its machine's meter is reconciled to.
    super::usage::stop_mark(ctx, a)?;
    super::idle_episodes::after_release(ctx, a.machine)?;
    super::volume_receipts::retire(ctx, a)?;
    super::rollout::pod_event(ctx, event_type::POD_STOPPED, a)?;
    super::cell_events::allocation_removed(ctx, a.machine)?;
    if a.state == AllocationState::Active && a.status == CommittedStatus::Ready {
        super::route_receipts::target_changed(ctx, &a.instance.app, &a.instance.pod)?;
    }
    Ok(())
}

/// Rule "Status reports" (StatusOnlyForCurrentAllocation).
pub(crate) fn record_status(
    ctx: &Ctx<'_>,
    instance: &InstanceId,
    generation: u64,
    machine: MachineId,
    allocated_at: LogIndex,
    status: InstanceStatus,
) -> Response {
    let Some(a) = db::get_alloc_at(ctx.c, instance, generation, allocated_at)? else {
        return Ok(Outcome::Ignored);
    };
    // StatusOnlyForCurrentAllocation: a report for another machine, or about an earlier
    // allocation of this instance and generation (A16), is stale.
    if a.state != AllocationState::Active || a.machine != machine {
        return Ok(Outcome::Ignored);
    }
    let committed = match status {
        InstanceStatus::Ready | InstanceStatus::Running => CommittedStatus::Ready,
        InstanceStatus::Failed => CommittedStatus::Failed,
        InstanceStatus::Pending
        | InstanceStatus::Scheduled
        | InstanceStatus::PullingImage
        | InstanceStatus::Starting => CommittedStatus::Scheduled,
        InstanceStatus::Draining
        | InstanceStatus::Stopping
        | InstanceStatus::Stopped
        | InstanceStatus::Unknown => return Ok(Outcome::Ignored),
    };
    // A repeated report changes nothing.
    if committed == a.status {
        return Ok(Outcome::Ignored);
    }
    ctx.c.execute(
        "UPDATE allocation SET status = ?2, changed_at = ?3 WHERE instance = ?1
         AND generation = ?4 AND allocated_at = ?5",
        params![
            instance.to_string(),
            db::committed_status_str(committed),
            db::i(ctx.idx),
            db::i(generation),
            db::i(allocated_at)
        ],
    )?;
    match committed {
        CommittedStatus::Ready => {
            // A ready pod has started, even when its start receipt is still on its way.
            super::worker_receipts::first_start(ctx, &a)?;
            super::rollout::pod_event(ctx, event_type::POD_READY, &a)?;
        }
        CommittedStatus::Failed => super::rollout::pod_event(ctx, event_type::POD_FAILED, &a)?,
        CommittedStatus::Scheduled => {}
    }
    if committed == CommittedStatus::Ready || a.status == CommittedStatus::Ready {
        super::route_receipts::target_changed(ctx, &a.instance.app, &a.instance.pod)?;
    }
    // Counts from this entry until the start receipt gives the earlier, measured time.
    if committed == CommittedStatus::Ready {
        super::activation::started(ctx, &a, None)?;
    }
    Ok(Outcome::Done)
}
