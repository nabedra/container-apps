//! COR-044, the simulated part. A test module of `scheduler` (added to a copy of the tree by `run_core.sh`, never to the
//! product): it builds a `ClusterSnapshot` by hand, runs the I/O-free `schedule()` once and judges the commands with an
//! oracle that does not use the scheduler's code. The expectations (S1 to S4 and the self test) are in `expectations.md`,
//! written before the first run.
//!
//! The oracle's own accounting: a machine's room is its allocatable minus, on a controller, the handler reserve (CPU and
//! memory); what is used is the sum of the rows placed on it, each at the pod's cpu, memory and counted disk; counted disk is
//! the sum of the declared sizes of the pod's ephemeral volumes and of its persistent volumes of the `local` driver. A
//! placement is legal when the machine is eligible and `used + need <= room` in CPU, in memory and, when the pod's counted
//! disk is more than 0, in disk.
//!
//! Output: one `SEED` line per seed, `FAILED` lines for the first failing seeds, `SUMMARY` lines. The test fails when any
//! seed fails. `COR044_SEEDS` lowers the count for a smoke run; the judged run uses 1000.

use super::*;
use std::collections::BTreeMap;
use std::net::Ipv4Addr;

const NOW: Millis = 1_800_000_000_000;
const MIB: u64 = 1 << 20;
const GIB: u64 = 1 << 30;

struct Rng(u64);
impl Rng {
    fn new(seed: u64) -> Rng {
        Rng(seed.wrapping_mul(0x9E37_79B9_7F4A_7C15) | 1)
    }
    fn next(&mut self) -> u64 {
        let mut x = self.0;
        x ^= x >> 12;
        x ^= x << 25;
        x ^= x >> 27;
        self.0 = x;
        x.wrapping_mul(0x2545_F491_4F6C_DD1D)
    }
    /// 0 when `n` is 0.
    fn below(&mut self, n: u64) -> u64 {
        if n == 0 { 0 } else { self.next() % n }
    }
    fn chance(&mut self, percent: u64) -> bool {
        self.below(100) < percent
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Kind {
    Ephemeral,
    LocalPersistent,
    HandlerPersistent,
    Shared,
    Memory,
}
const KINDS: [Kind; 5] = [
    Kind::Ephemeral,
    Kind::LocalPersistent,
    Kind::HandlerPersistent,
    Kind::Shared,
    Kind::Memory,
];
impl Kind {
    /// The record: ephemeral volumes and persistent volumes with no volume handler reserve their declared size.
    fn counts(self) -> bool {
        matches!(self, Kind::Ephemeral | Kind::LocalPersistent)
    }
}

#[derive(Clone, Debug)]
struct Vol {
    kind: Kind,
    size: u64,
}

#[derive(Clone, Debug)]
struct PodDef {
    app: String,
    name: String,
    replicas: u32,
    cpu: u64,
    mem: u64,
    vols: Vec<Vol>,
}
impl PodDef {
    fn disk(&self) -> u64 {
        self.vols.iter().filter(|v| v.kind.counts()).map(|v| v.size).sum()
    }
}

#[derive(Clone, Debug)]
struct MachineDef {
    id: u64,
    cpu: u64,
    mem: u64,
    disk: u64,
    controller: bool,
    state: OperationalState,
    reachable: bool,
    joined: bool,
    not_alive: bool,
}
impl MachineDef {
    fn eligible(&self) -> bool {
        self.joined && self.reachable && self.state == OperationalState::Active && !self.not_alive
    }
}

#[derive(Clone, Debug)]
struct RowDef {
    app: String,
    pod: String,
    ordinal: u32,
    machine: u64,
}

#[derive(Clone, Debug)]
struct Sim {
    machines: Vec<MachineDef>,
    /// Handler reserve (cpu_milli, memory_bytes) held back on every controller.
    hr: (u64, u64),
    pods: Vec<PodDef>,
    rows: Vec<RowDef>,
}
impl Sim {
    fn pod(&self, app: &str, name: &str) -> Option<&PodDef> {
        self.pods.iter().find(|p| p.app == app && p.name == name)
    }
    fn room(&self, m: &MachineDef) -> (u64, u64, u64) {
        if m.controller {
            (m.cpu.saturating_sub(self.hr.0), m.mem.saturating_sub(self.hr.1), m.disk)
        } else {
            (m.cpu, m.mem, m.disk)
        }
    }
    /// What the rows hold on each machine: (cpu, memory, counted disk).
    fn used(&self) -> BTreeMap<u64, (u64, u64, u64)> {
        let mut used: BTreeMap<u64, (u64, u64, u64)> =
            self.machines.iter().map(|m| (m.id, (0, 0, 0))).collect();
        for r in &self.rows {
            if let Some(p) = self.pod(&r.app, &r.pod) {
                let e = used.entry(r.machine).or_default();
                e.0 += p.cpu;
                e.1 += p.mem;
                e.2 += p.disk();
            }
        }
        used
    }
    /// Available (room minus used) per machine, may be negative.
    fn available(&self, id: u64) -> (i128, i128, i128) {
        let m = self.machines.iter().find(|m| m.id == id).unwrap();
        let room = self.room(m);
        let u = self.used().get(&id).copied().unwrap_or_default();
        (
            i128::from(room.0) - i128::from(u.0),
            i128::from(room.1) - i128::from(u.1),
            i128::from(room.2) - i128::from(u.2),
        )
    }
}

// ───────────────────────────── the snapshot ─────────────────────────────

fn machine_record(m: &MachineDef) -> MachineRecord {
    let q = Quantity {
        cpu_milli: m.cpu,
        memory_bytes: m.mem,
        disk_bytes: m.disk,
        gpu: 0,
    };
    MachineRecord {
        id: MachineId(m.id),
        install_id: uuid::Uuid::nil(),
        info: MachineInfo {
            hostname: format!("m{}", m.id),
            addresses: Vec::new(),
            advertise: "127.0.0.1:7400".parse().unwrap(),
            architecture: "amd64".into(),
            operating_system: "linux".into(),
            daemon_version: "sim".into(),
            capacity: q,
            allocatable: q,
            facts: Default::default(),
            reserve: Default::default(),
            labels: Default::default(),
            cell: None,
            ingress: false,
        },
        state: m.state,
        reachable: m.reachable,
        joined: m.joined,
        token: None,
        block: "10.4.0.0/24".parse().unwrap(),
        changed_at: 8,
    }
}

fn volume_of(name: &str, app: &str, v: &Vol) -> Volume {
    let (kind, driver) = match v.kind {
        Kind::Ephemeral => (VolumeType::Ephemeral, StorageDriver::default()),
        Kind::LocalPersistent => (VolumeType::Persistent, StorageDriver::default()),
        Kind::HandlerPersistent => (
            VolumeType::Persistent,
            StorageDriver {
                name: "external".into(),
                config: BTreeMap::new(),
            },
        ),
        Kind::Shared => (VolumeType::Shared, StorageDriver::default()),
        Kind::Memory => (VolumeType::Memory, StorageDriver::default()),
    };
    Volume {
        name: name.into(),
        app: Some(app.into()),
        kind,
        scope: VolumeScope::Pod,
        size: Some(v.size.to_string()),
        driver,
        retain: false,
    }
}

fn digest_of(app: &str, pod: &str) -> ImageDigest {
    ImageDigest(format!("sha256:{:064x}", (app.len() * 31 + pod.len()) as u64))
}

fn snapshot(sim: &Sim) -> (ClusterSnapshot, DigestMap) {
    let mut s = ClusterSnapshot::default();
    let mut digests = DigestMap::new();
    for m in &sim.machines {
        s.machines.push(machine_record(m));
        if m.controller {
            s.controllers.insert(MachineId(m.id));
        }
        if m.not_alive {
            s.not_alive.insert(MachineId(m.id));
        }
    }
    s.handler_reserve = Quantity {
        cpu_milli: sim.hr.0,
        memory_bytes: sim.hr.1,
        disk_bytes: 0,
        gpu: 0,
    };
    for p in &sim.pods {
        if !s.apps.iter().any(|a| a.name == p.app) {
            s.apps.push(App {
                name: p.app.clone(),
                ..Default::default()
            });
        }
        let mut pod = Pod {
            name: p.name.clone(),
            image: format!("img/{}", p.app),
            replicas: p.replicas,
            resources: Some(Resources {
                cpu: Some(p.cpu as f64 / 1000.0),
                memory: Some(p.mem.to_string()),
                ..Default::default()
            }),
            ..Default::default()
        };
        for (n, v) in p.vols.iter().enumerate() {
            let vname = format!("{}-v{n}", p.name);
            pod.mounts.push(Mount {
                volume: vname.clone(),
                path: format!("/v{n}"),
                read_only: false,
            });
            s.volumes.push((p.app.clone(), volume_of(&vname, &p.app, v)));
        }
        digests.insert((p.app.clone(), p.name.clone(), 1), digest_of(&p.app, &p.name));
        s.pods.push((p.app.clone(), pod, 1));
    }
    for (n, r) in sim.rows.iter().enumerate() {
        let Some(p) = sim.pod(&r.app, &r.pod) else {
            continue;
        };
        s.allocations.push(AllocationRecord {
            instance: InstanceId::new(r.app.clone(), r.pod.clone(), r.ordinal),
            machine: MachineId(r.machine),
            generation: 1,
            state: AllocationState::Active,
            status: CommittedStatus::Ready,
            cpu_milli: p.cpu,
            memory_bytes: p.mem,
            digest: digest_of(&r.app, &r.pod),
            ip: Ipv4Addr::new(10, 4, 0, 2 + (n % 250) as u8),
            changed_at: 1,
            allocated_at: 1 + n as u64,
        });
    }
    (s, digests)
}

// ───────────────────────────── the oracle ─────────────────────────────

struct Verdict {
    /// (app/pod/ordinal, machine id) in command order.
    placed: Vec<(String, u64)>,
    violations: Vec<String>,
    /// Placements that left a machine with exactly 0 free in some dimension.
    tight: u64,
}

fn judge(sim: &Sim, cmds: &[Command]) -> Verdict {
    let mut used = sim.used();
    // An instance whose only rows are on machines being vacated (draining or leaving) is placed again: the move copy of a
    // drain (decision 24), the one case in which an instance with a row is legally pending.
    let keeps = |machine: u64| {
        sim.machines
            .iter()
            .find(|m| m.id == machine)
            .is_some_and(|m| !matches!(m.state, OperationalState::Draining | OperationalState::Leaving))
    };
    let mut seen: BTreeSet<(String, String, u32)> = sim
        .rows
        .iter()
        .filter(|r| keeps(r.machine))
        .map(|r| (r.app.clone(), r.pod.clone(), r.ordinal))
        .collect();
    let mut v = Verdict {
        placed: Vec::new(),
        violations: Vec::new(),
        tight: 0,
    };
    for c in cmds {
        let Command::Allocate {
            instance, machine, ..
        } = c
        else {
            v.violations.push("a command that is not Allocate".into());
            continue;
        };
        let name = format!("{}/{}/{}", instance.app, instance.pod, instance.ordinal);
        let Some(p) = sim.pod(&instance.app, &instance.pod) else {
            v.violations.push(format!("{name}: unknown pod"));
            continue;
        };
        if instance.ordinal >= p.replicas {
            v.violations.push(format!("{name}: ordinal beyond replicas"));
        }
        if !seen.insert((instance.app.clone(), instance.pod.clone(), instance.ordinal)) {
            v.violations.push(format!("{name}: placed although a machine that keeps its pods had a row of it, or placed twice"));
        }
        let Some(m) = sim.machines.iter().find(|m| m.id == machine.0) else {
            v.violations.push(format!("{name}: unknown machine {}", machine.0));
            continue;
        };
        if !m.eligible() {
            v.violations.push(format!("{name}: machine {} is not eligible", m.id));
        }
        let room = sim.room(m);
        let u = used.entry(m.id).or_default();
        let disk = p.disk();
        if u.0 + p.cpu > room.0 {
            v.violations.push(format!("{name}: CPU on machine {}: used {} + {} > {}", m.id, u.0, p.cpu, room.0));
        }
        if u.1 + p.mem > room.1 {
            v.violations.push(format!("{name}: memory on machine {}: used {} + {} > {}", m.id, u.1, p.mem, room.1));
        }
        if disk > 0 && u.2 + disk > room.2 {
            v.violations.push(format!("{name}: disk on machine {}: used {} + {} > {}", m.id, u.2, disk, room.2));
        }
        u.0 += p.cpu;
        u.1 += p.mem;
        u.2 += disk;
        if u.0 == room.0 || u.1 == room.1 || (disk > 0 && u.2 == room.2) {
            v.tight += 1;
        }
        v.placed.push((name, m.id));
    }
    v
}

// ───────────────────────────── S1: a random case ─────────────────────────────

fn pick_kind(rng: &mut Rng) -> Kind {
    KINDS[rng.below(KINDS.len() as u64) as usize]
}

fn random_sim(seed: u64) -> Sim {
    let mut rng = Rng::new(seed ^ 0xC0DE_0044);
    let mut machines = Vec::new();
    for id in 1..=3u64 {
        let mut m = MachineDef {
            id,
            cpu: 1000 + rng.below(63_000) + id,
            mem: 256 * MIB + rng.below(256 * GIB) + id,
            disk: GIB + rng.below(8 << 40) + id,
            controller: rng.chance(30),
            state: OperationalState::Active,
            reachable: true,
            joined: true,
            not_alive: false,
        };
        if rng.chance(20) {
            match rng.below(6) {
                0 => m.state = OperationalState::Cordoned,
                1 => m.state = OperationalState::Draining,
                2 => m.state = OperationalState::Leaving,
                3 => m.reachable = false,
                4 => m.joined = false,
                _ => m.not_alive = true,
            }
        }
        machines.push(m);
    }
    let hr = (rng.below(600), rng.below(300 * MIB));
    let mut sim = Sim {
        machines,
        hr,
        pods: Vec::new(),
        rows: Vec::new(),
    };
    // Existing pods: fractions of what each machine has.
    for mi in 0..3 {
        let room = sim.room(&sim.machines[mi]);
        let id = sim.machines[mi].id;
        for k in 0..rng.below(5) {
            let app = format!("e{id}x{k}");
            let mut vols = Vec::new();
            if rng.chance(60) {
                vols.push(Vol {
                    kind: pick_kind(&mut rng),
                    size: 1 + rng.below(room.2 * 40 / 100 + 1),
                });
            }
            sim.pods.push(PodDef {
                app: app.clone(),
                name: "main".into(),
                replicas: 1,
                cpu: rng.below(room.0 * 35 / 100 + 1),
                mem: rng.below(room.1 * 35 / 100 + 1),
                vols,
            });
            sim.rows.push(RowDef {
                app,
                pod: "main".into(),
                ordinal: 0,
                machine: id,
            });
        }
    }
    // Pending pods, sized from the middle machine.
    let mut cpus: Vec<u64> = sim.machines.iter().map(|m| m.cpu).collect();
    let mut mems: Vec<u64> = sim.machines.iter().map(|m| m.mem).collect();
    let mut disks: Vec<u64> = sim.machines.iter().map(|m| m.disk).collect();
    cpus.sort();
    mems.sort();
    disks.sort();
    for n in 0..(1 + rng.below(6)) {
        let app = format!("p{n}");
        let replicas = 1 + rng.below(4) as u32;
        let mut vols = Vec::new();
        for _ in 0..rng.below(3) {
            vols.push(Vol {
                kind: pick_kind(&mut rng),
                size: 1 + rng.below(disks[1] * 60 / 100),
            });
        }
        sim.pods.push(PodDef {
            app: app.clone(),
            name: "main".into(),
            replicas,
            cpu: 1 + rng.below(cpus[1] * 60 / 100),
            mem: MIB + rng.below(mems[1] * 60 / 100),
            vols,
        });
        if rng.chance(20) {
            let machine = 1 + rng.below(3);
            sim.rows.push(RowDef {
                app,
                pod: "main".into(),
                ordinal: 0,
                machine,
            });
        }
    }
    sim
}

// ───────────────────────────── S2, S3, S4: only one machine fits ─────────────────────────────

const DIMS: [&str; 3] = ["cpu", "mem", "disk"];

struct Scenario {
    one: Sim,
    none: Sim,
    freed: Sim,
    x: u64,
    z: u64,
    tight_x: bool,
}

/// `d`: the dimension in which only machine X has room (0 CPU, 1 memory, 2 disk).
fn scenario(seed: u64, d: usize) -> Scenario {
    let mut rng = Rng::new(seed.wrapping_mul(7919).wrapping_add(d as u64 * 104_729 + 44));
    // The request of the target pod, at least 2 in every dimension so that two different shortfalls exist.
    let r = [
        2 + rng.below(8000),
        2 * MIB + rng.below(8 * GIB),
        2 * MIB + rng.below(512 * GIB),
    ];
    let kind = if rng.chance(50) { Kind::Ephemeral } else { Kind::LocalPersistent };
    let x = rng.below(3) as usize;
    let others: Vec<usize> = (0..3).filter(|i| *i != x).collect();
    let (y, z) = if rng.chance(50) { (others[0], others[1]) } else { (others[1], others[0]) };
    // Free after what is placed now (ordinal 0 of the target on X), per machine and dimension.
    let mut free = [[0u64; 3]; 3];
    let mut fill = [[0u64; 3]; 3];
    let fill_max = [40_000u64, 64 * GIB, 4 << 40];
    let mut slack_d = 0;
    for mi in 0..3 {
        for dim in 0..3 {
            fill[mi][dim] = rng.below(fill_max[dim]);
            free[mi][dim] = if mi == x {
                // Room for exactly one more of the target in the dimension d, and not for a second one afterwards.
                let slack = if rng.chance(40) { 0 } else { rng.below(r[dim]) };
                if dim == d {
                    slack_d = slack;
                }
                r[dim] + slack
            } else if dim == d {
                0 // set below
            } else {
                r[dim] + if rng.chance(30) { 0 } else { rng.below(2 * r[dim] + 1) }
            };
        }
    }
    let mut delta = [0u64; 3];
    for mi in [y, z] {
        delta[mi] = if rng.chance(40) { 1 } else { 1 + rng.below(r[d]) };
    }
    if delta[y] == delta[z] {
        delta[z] = if delta[z] < r[d] { delta[z] + 1 } else { delta[z] - 1 };
    }
    for mi in [y, z] {
        free[mi][d] = r[d] - delta[mi];
        // So that the filler of this machine, once removed, leaves at least r[d]: used >= delta.
        fill[mi][d] += delta[mi];
    }
    let target_used = |mi: usize, dim: usize| if mi == x { r[dim] } else { 0 };
    let mut machines = Vec::new();
    for mi in 0..3 {
        machines.push(MachineDef {
            id: 1 + mi as u64,
            cpu: fill[mi][0] + target_used(mi, 0) + free[mi][0],
            mem: fill[mi][1] + target_used(mi, 1) + free[mi][1],
            disk: fill[mi][2] + target_used(mi, 2) + free[mi][2],
            controller: false,
            state: OperationalState::Active,
            reachable: true,
            joined: true,
            not_alive: false,
        });
    }
    let mut pods = Vec::new();
    let mut rows = Vec::new();
    for mi in 0..3 {
        let id = 1 + mi as u64;
        let app = format!("fill{id}");
        let vols = if fill[mi][2] > 0 {
            vec![Vol {
                kind: if rng.chance(50) { Kind::Ephemeral } else { Kind::LocalPersistent },
                size: fill[mi][2],
            }]
        } else {
            Vec::new()
        };
        pods.push(PodDef {
            app: app.clone(),
            name: "main".into(),
            replicas: 1,
            cpu: fill[mi][0],
            mem: fill[mi][1],
            vols,
        });
        rows.push(RowDef {
            app,
            pod: "main".into(),
            ordinal: 0,
            machine: id,
        });
    }
    let target = PodDef {
        app: "tgt".into(),
        name: "main".into(),
        replicas: 2,
        cpu: r[0],
        mem: r[1],
        vols: vec![Vol { kind, size: r[2] }],
    };
    pods.push(target.clone());
    let xid = 1 + x as u64;
    rows.push(RowDef {
        app: "tgt".into(),
        pod: "main".into(),
        ordinal: 0,
        machine: xid,
    });
    let one = Sim {
        machines,
        hr: (0, 0),
        pods,
        rows,
    };
    // S3: X is short by exactly one unit in the dimension d as well.
    let mut none = one.clone();
    let cut = slack_d + 1;
    match d {
        0 => none.machines[x].cpu -= cut,
        1 => none.machines[x].mem -= cut,
        _ => none.machines[x].disk -= cut,
    }
    // S4: the target's ordinal 1 is on X, the filler of Z is removed, a new pod of the same size is pending.
    let mut freed = one.clone();
    freed.rows.push(RowDef {
        app: "tgt".into(),
        pod: "main".into(),
        ordinal: 1,
        machine: xid,
    });
    let zid = 1 + z as u64;
    let zapp = format!("fill{zid}");
    freed.rows.retain(|rw| rw.app != zapp);
    freed.pods.retain(|p| p.app != zapp);
    freed.pods.push(PodDef {
        app: "nxt".into(),
        name: "main".into(),
        replicas: 1,
        cpu: r[0],
        mem: r[1],
        vols: vec![Vol { kind, size: r[2] }],
    });
    Scenario {
        one,
        none,
        freed,
        x: xid,
        z: zid,
        tight_x: slack_d == 0,
    }
}

fn run_cmds(sim: &Sim) -> Vec<Command> {
    let (snap, digests) = snapshot(sim);
    schedule(&snap, &digests, NOW)
}

/// "ok", or a text that says what happened.
fn expect_one(sim: &Sim, instance: &str, machine: u64) -> Result<(), String> {
    let cmds = run_cmds(sim);
    let v = judge(sim, &cmds);
    let mut why = Vec::new();
    if v.placed.len() != 1 {
        why.push(format!("{} placements, expected 1 ({:?})", v.placed.len(), v.placed));
    } else if v.placed[0] != (instance.to_string(), machine) {
        why.push(format!("placed {:?}, expected ({instance}, {machine})", v.placed[0]));
    }
    why.extend(v.violations);
    if why.is_empty() { Ok(()) } else { Err(why.join("; ")) }
}

fn expect_none(sim: &Sim) -> Result<(), String> {
    let cmds = run_cmds(sim);
    let v = judge(sim, &cmds);
    let mut why = Vec::new();
    if !v.placed.is_empty() {
        why.push(format!("placed {:?}, expected nothing", v.placed));
    }
    why.extend(v.violations);
    if why.is_empty() { Ok(()) } else { Err(why.join("; ")) }
}

// ───────────────────────────── self test of the oracle ─────────────────────────────

fn selftest() -> Vec<String> {
    let mut out = Vec::new();
    let machine = |id| MachineDef {
        id,
        cpu: 1000,
        mem: 1000 * MIB,
        disk: 1000 * MIB,
        controller: false,
        state: OperationalState::Active,
        reachable: true,
        joined: true,
        not_alive: false,
    };
    let pod = |cpu, mem, disk| PodDef {
        app: "a".into(),
        name: "main".into(),
        replicas: 1,
        cpu,
        mem,
        vols: if disk > 0 { vec![Vol { kind: Kind::Ephemeral, size: disk }] } else { Vec::new() },
    };
    let alloc = |machine| Command::Allocate {
        instance: InstanceId::new("a", "main", 0),
        machine: MachineId(machine),
        generation: 1,
        digest: digest_of("a", "main"),
    };
    // A fitting placement is accepted; an over-full one is flagged in exactly its dimension.
    let cases = [
        ("fits exactly", pod(1000, 1000 * MIB, 1000 * MIB), 0usize),
        ("over in cpu", pod(1001, 10 * MIB, 10 * MIB), 1),
        ("over in memory", pod(10, 1001 * MIB, 10 * MIB), 1),
        ("over in disk", pod(10, 10 * MIB, 1001 * MIB), 1),
    ];
    for (label, p, flagged) in cases {
        let sim = Sim {
            machines: vec![machine(1)],
            hr: (0, 0),
            pods: vec![p],
            rows: Vec::new(),
        };
        let v = judge(&sim, &[alloc(1)]);
        let ok = v.violations.len() == flagged;
        out.push(format!("SELFTEST {label}: {} violation(s), expected {flagged}: {}", v.violations.len(), if ok { "ok" } else { "WRONG" }));
    }
    out
}

// ───────────────────────────── the test ─────────────────────────────

#[test]
fn cor044_placement() {
    let seeds: u64 = std::env::var("COR044_SEEDS").ok().and_then(|s| s.parse().ok()).unwrap_or(1000);
    let mut failed_seeds: Vec<u64> = Vec::new();
    let mut failed_lines: Vec<String> = Vec::new();
    let st = selftest();
    let mut self_ok = true;
    for l in &st {
        println!("{l}");
        self_ok &= l.ends_with("ok");
    }
    let mut placements = 0u64;
    let mut tight = 0u64;
    let mut violations = 0u64;
    let mut ineligible_machines = 0u64;
    let mut checks = [[0u64; 2]; 3]; // per dimension: [one+none+freed run, failed]
    let mut one_ok = [0u64; 3];
    let mut none_ok = [0u64; 3];
    let mut freed_ok = [0u64; 3];
    let mut exact_fit_x = [0u64; 3];
    for seed in 1..=seeds {
        let mut line = format!("SEED {seed}");
        let mut seed_bad: Vec<String> = Vec::new();
        // S1
        let sim = random_sim(seed);
        ineligible_machines += sim.machines.iter().filter(|m| !m.eligible()).count() as u64;
        let cmds = run_cmds(&sim);
        let v = judge(&sim, &cmds);
        placements += v.placed.len() as u64;
        tight += v.tight;
        violations += v.violations.len() as u64;
        line.push_str(&format!(
            " random(eligible={},placed={},violations={})",
            sim.machines.iter().filter(|m| m.eligible()).count(),
            v.placed.len(),
            v.violations.len()
        ));
        for x in &v.violations {
            seed_bad.push(format!("S1 {x}"));
        }
        // S2, S3, S4
        for d in 0..3 {
            let sc = scenario(seed, d);
            // The scenario is well formed: three eligible machines whose available values differ.
            let avail: Vec<_> = (1..=3u64).map(|id| sc.one.available(id)).collect();
            if avail[0] == avail[1] || avail[1] == avail[2] || avail[0] == avail[2] {
                seed_bad.push(format!("{} scenario: available values do not differ", DIMS[d]));
            }
            if sc.tight_x {
                exact_fit_x[d] += 1;
            }
            let one = expect_one(&sc.one, "tgt/main/1", sc.x);
            let none = expect_none(&sc.none);
            let freed = expect_one(&sc.freed, "nxt/main/0", sc.z);
            checks[d][0] += 1;
            line.push_str(&format!(
                " {}(x=m{},z=m{},one={},none={},freed={})",
                DIMS[d],
                sc.x,
                sc.z,
                if one.is_ok() { "ok" } else { "FAIL" },
                if none.is_ok() { "ok" } else { "FAIL" },
                if freed.is_ok() { "ok" } else { "FAIL" }
            ));
            if one.is_ok() { one_ok[d] += 1 } else { seed_bad.push(format!("S2 {}: {}", DIMS[d], one.unwrap_err())) }
            if none.is_ok() { none_ok[d] += 1 } else { seed_bad.push(format!("S3 {}: {}", DIMS[d], none.unwrap_err())) }
            if freed.is_ok() { freed_ok[d] += 1 } else { seed_bad.push(format!("S4 {}: {}", DIMS[d], freed.unwrap_err())) }
        }
        println!("{line}");
        if !seed_bad.is_empty() {
            failed_seeds.push(seed);
            if failed_lines.len() < 40 {
                for b in seed_bad.iter().take(3) {
                    failed_lines.push(format!("FAILED seed {seed}: {}", b.chars().take(400).collect::<String>()));
                }
            }
        }
    }
    for l in &failed_lines {
        println!("{l}");
    }
    println!("SUMMARY seeds {seeds}; self test {}", if self_ok { "ok" } else { "WRONG" });
    println!(
        "SUMMARY S1 random cases: {placements} placements judged, {violations} violations, {tight} placements that filled a dimension exactly, {ineligible_machines} ineligible machines among {} drawn",
        seeds * 3
    );
    for d in 0..3 {
        println!(
            "SUMMARY {}: S2 one-fits {}/{} (exact fit on X in {}), S3 none-fits {}/{}, S4 freed {}/{}",
            DIMS[d], one_ok[d], checks[d][0], exact_fit_x[d], none_ok[d], checks[d][0], freed_ok[d], checks[d][0]
        );
    }
    println!("SUMMARY failing seeds: {} {:?}", failed_seeds.len(), failed_seeds.iter().take(30).collect::<Vec<_>>());
    assert!(self_ok, "the oracle's self test failed");
    assert!(failed_seeds.is_empty(), "{} seeds failed", failed_seeds.len());
}
