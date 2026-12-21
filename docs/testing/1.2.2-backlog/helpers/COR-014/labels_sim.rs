//! COR-014, the simulated part: machine labels are never an input of the I/O-free scheduler core.
//!
//! This file is copied to `daemon/tests/cor014_labels_sim.rs` of a scratch copy of the tree by `run_sim.sh`; it
//! is never added to the product tree and never to the repository's suites. It calls the public core
//! `scheduler::schedule` (snapshot in, `Allocate` commands out) and plays what `apply(Allocate)` commits on a
//! model, so that a sequence of pods can be placed pass after pass.
//!
//! Fixed before the first run (the record: "3 to 7 machines, 2,000 seeds of random pod sequences placed once with
//! random machine labels and once with every label removed; the two runs give identical placements in every seed"):
//!
//! S1  Seeds 1..=2000 (`COR014_SEEDS` may lower the count for a smoke run; the judged run uses 2000). Seed `n` has
//!     3 + ((n - 1) mod 5) machines, so each of 3, 4, 5, 6 and 7 machines has 400 seeds. Per seed, from
//!     `Rng::new(seed)`: the machines (capacity, zone fact or none, architecture, ingress flag, controller or
//!     worker), and a random sequence of 14 to 28 operations: a new app of 1 to 3 pods (replicas 1 to 5, CPU 0.05
//!     to 1.5, memory 64 to 1,024 MiB, shared, app- or pod-isolated, distinct machines, an image that supports one
//!     or both architectures), a scale up, a scale down (the rows above the new count are released), a new
//!     generation of a pod (a rollout: the old row is released when the new one is placed), a machine drained or
//!     cordoned (and later active again), a machine the leader does not know alive (and later alive again).
//! S2  Two worlds are driven through the same operations. World A carries random machine labels, changed between
//!     operations (a label set, overwritten or deleted on 1 to 3 machines, keys `zone`, `disk`, `tier`, `preferred`,
//!     `ingress`, `team`, `rack`, `gpu-class`; `preferred=true` is on a machine with probability 0.4). World B has
//!     every label removed (the empty map). The machine facts (the zone fact, the architecture, the ingress flag,
//!     the cell) are the same in both: they are not labels.
//! S3  After every operation, and after every settle, the core is called on A and on B: the two `Vec<Command>` must
//!     be equal (instance, machine, generation, digest, in order). Every `Allocate` is then committed to both
//!     worlds and the core is called again until a pass is empty (at most 8 passes). At the end of the seed the two
//!     allocation tables must be equal. A seed passes when every comparison held.
//! S4  Not judged, printed: how many `Allocate` commands were compared, how many seeds placed at least one pod, how
//!     many label operations were made, and how many times a machine labelled `preferred=true` was eligible in A
//!     while the pod went to another machine (the labels were there to steer, and did not).
//! X1  Extra, not judged and not part of the record's pass criteria: seeds 1..=100 again with pods that carry
//!     `requires` (the 1.2 declaration field, `placement.selector.labels` in the core) matching the labels of random
//!     machines of A. The core reads labels for such a pod (`scheduler/mod.rs`, `Slot::admits`); the count of seeds
//!     where A and B differ is printed.
//!
//! Output: `seeds identical: N of M` and the statistics; `FAILED` lines for the first failing seeds. The test fails
//! when any judged seed differs.

use nabedra_container_apps::scheduler::{DigestMap, schedule};
use nabedra_container_apps::state::ClusterSnapshot;
use nabedra_container_apps::types::*;
use std::collections::BTreeSet;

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
    fn below(&mut self, n: u64) -> u64 {
        self.next() % n
    }
    fn range(&mut self, lo: u64, hi: u64) -> u64 {
        lo + self.below(hi - lo + 1)
    }
    fn chance(&mut self, percent: u64) -> bool {
        self.below(100) < percent
    }
}

const KEYS: [&str; 8] = ["zone", "disk", "tier", "preferred", "ingress", "team", "rack", "gpu-class"];
const VALUES: [&str; 6] = ["a", "b", "ssd", "gold", "1", "false"];
const MIB: u64 = 1 << 20;

fn random_value(rng: &mut Rng, key: &str) -> String {
    if key == "preferred" {
        return if rng.chance(70) { "true".into() } else { "false".into() };
    }
    if key == "ingress" && rng.chance(50) {
        return "true".into();
    }
    VALUES[rng.below(VALUES.len() as u64) as usize].to_string()
}

fn random_labels(rng: &mut Rng) -> Labels {
    let mut out = Labels::new();
    for key in KEYS {
        let present = if key == "preferred" { rng.chance(40) } else { rng.chance(35) };
        if present {
            let value = random_value(rng, key);
            out.insert(key.to_string(), value);
        }
    }
    out
}

#[derive(Clone)]
enum Op {
    NewApp { name: String, pods: Vec<NewPod> },
    Scale { app: String, pod: String, by: i64 },
    NewGeneration { app: String, pod: String },
    MachineState { machine: MachineId, state: OperationalState },
    Alive { machine: MachineId, alive: bool },
    /// Only world A sees it.
    Relabel { machine: MachineId, change: Vec<(String, Option<String>)> },
}

#[derive(Clone)]
struct NewPod {
    name: String,
    replicas: u32,
    cpu_milli: u64,
    memory_mib: u64,
    isolation: Isolation,
    distinct: bool,
    platforms: Vec<String>,
    requires: Option<(String, String)>,
}

struct Script {
    machines: Vec<MachineRecord>,
    controllers: BTreeSet<MachineId>,
    handler_reserve: Quantity,
    initial_labels: Vec<Labels>,
    ops: Vec<Op>,
}

fn machine(rng: &mut Rng, n: u64) -> MachineRecord {
    let cpu = rng.range(2, 16) * 1000;
    let mem = rng.range(2, 32) * 1024 * MIB;
    let disk = rng.range(10, 400) << 30;
    let reserve_cpu = rng.range(100, 400);
    let reserve_mem = rng.range(128, 512) * MIB;
    let arch = if rng.chance(25) { "arm64" } else { "amd64" };
    let zone = if rng.chance(60) { Some(format!("z{}", rng.below(3))) } else { None };
    MachineRecord {
        id: MachineId(n),
        install_id: uuid::Uuid::nil(),
        info: MachineInfo {
            hostname: format!("m{n}"),
            addresses: Vec::new(),
            advertise: "127.0.0.1:7400".parse().unwrap(),
            architecture: arch.into(),
            operating_system: "linux".into(),
            daemon_version: "sim".into(),
            capacity: Quantity { cpu_milli: cpu, memory_bytes: mem, disk_bytes: disk, gpu: 0 },
            allocatable: Quantity {
                cpu_milli: cpu - reserve_cpu,
                memory_bytes: mem - reserve_mem,
                disk_bytes: disk,
                gpu: 0,
            },
            labels: Labels::new(),
            cell: None,
            ingress: rng.chance(30),
            facts: MachineFacts { arch: Some(arch.into()), zone, ..Default::default() },
            reserve: Default::default(),
        },
        state: OperationalState::Active,
        reachable: true,
        joined: true,
        token: None,
        block: format!("10.4.{n}.0/24").parse().unwrap(),
        changed_at: 1,
    }
}

fn script(seed: u64, with_requires: bool) -> Script {
    let mut rng = Rng::new(seed);
    let count = 3 + (seed - 1) % 5;
    let machines: Vec<MachineRecord> = (1..=count).map(|n| machine(&mut rng, n)).collect();
    let controllers: BTreeSet<MachineId> = machines.iter().take(3).map(|m| m.id).collect();
    let handler_reserve = Quantity {
        cpu_milli: rng.range(0, 200),
        memory_bytes: rng.range(0, 256) * MIB,
        disk_bytes: 0,
        gpu: 0,
    };
    let initial_labels: Vec<Labels> = machines.iter().map(|_| random_labels(&mut rng)).collect();
    let mut ops = Vec::new();
    let mut apps: Vec<(String, Vec<String>)> = Vec::new();
    let steps = rng.range(14, 28);
    let mut next_app = 0;
    for _ in 0..steps {
        // Labels change before most operations, on 1 to 3 machines.
        if rng.chance(75) {
            for _ in 0..rng.range(1, 3) {
                let m = MachineId(rng.range(1, count));
                let mut change = Vec::new();
                for _ in 0..rng.range(1, 3) {
                    let key = KEYS[rng.below(KEYS.len() as u64) as usize];
                    let how = rng.below(4);
                    if how == 0 {
                        change.push((key.to_string(), None));
                    } else {
                        let value = random_value(&mut rng, key);
                        change.push((key.to_string(), Some(value)));
                    }
                }
                ops.push(Op::Relabel { machine: m, change });
            }
        }
        let kind = rng.below(100);
        if kind < 40 || apps.is_empty() {
            let name = format!("app{next_app}");
            next_app += 1;
            let mut pods = Vec::new();
            for p in 0..rng.range(1, 3) {
                let platforms = match rng.below(5) {
                    0 => vec!["amd64".to_string()],
                    1 => vec!["arm64".to_string()],
                    2 => vec!["amd64".to_string(), "arm64".to_string()],
                    _ => Vec::new(),
                };
                let requires = (with_requires && rng.chance(50)).then(|| {
                    let key = ["disk", "tier", "zone"][rng.below(3) as usize].to_string();
                    (key, VALUES[rng.below(4) as usize].to_string())
                });
                pods.push(NewPod {
                    name: format!("p{p}"),
                    replicas: rng.range(1, 5) as u32,
                    cpu_milli: rng.range(1, 30) * 50,
                    memory_mib: [64, 128, 256, 512, 1024][rng.below(5) as usize],
                    isolation: match rng.below(10) {
                        0 => Isolation::App,
                        1 => Isolation::Pod,
                        _ => Isolation::Shared,
                    },
                    distinct: rng.chance(10),
                    platforms,
                    requires,
                });
            }
            apps.push((name.clone(), pods.iter().map(|p| p.name.clone()).collect()));
            ops.push(Op::NewApp { name, pods });
        } else if kind < 60 {
            let (app, pods) = apps[rng.below(apps.len() as u64) as usize].clone();
            let pod = pods[rng.below(pods.len() as u64) as usize].clone();
            ops.push(Op::Scale { app, pod, by: rng.range(1, 3) as i64 });
        } else if kind < 68 {
            let (app, pods) = apps[rng.below(apps.len() as u64) as usize].clone();
            let pod = pods[rng.below(pods.len() as u64) as usize].clone();
            ops.push(Op::Scale { app, pod, by: -(rng.range(1, 2) as i64) });
        } else if kind < 78 {
            let (app, pods) = apps[rng.below(apps.len() as u64) as usize].clone();
            let pod = pods[rng.below(pods.len() as u64) as usize].clone();
            ops.push(Op::NewGeneration { app, pod });
        } else if kind < 90 {
            let state = match rng.below(3) {
                0 => OperationalState::Draining,
                1 => OperationalState::Cordoned,
                _ => OperationalState::Active,
            };
            ops.push(Op::MachineState { machine: MachineId(rng.range(1, count)), state });
        } else {
            ops.push(Op::Alive { machine: MachineId(rng.range(1, count)), alive: rng.chance(50) });
        }
    }
    Script { machines, controllers, handler_reserve, initial_labels, ops }
}

struct World {
    snap: ClusterSnapshot,
    digests: DigestMap,
    labelled: bool,
    at: u64,
    next_ip: u32,
    label_ops: u64,
}

impl World {
    fn new(s: &Script, labelled: bool) -> World {
        let mut snap = ClusterSnapshot::default();
        snap.machines = s.machines.clone();
        snap.controllers = s.controllers.clone();
        snap.handler_reserve = s.handler_reserve;
        if labelled {
            for (m, l) in snap.machines.iter_mut().zip(&s.initial_labels) {
                m.info.labels = l.clone();
                if m.info.ingress {
                    m.info.labels.insert("ingress".into(), "true".into());
                }
            }
        }
        World { snap, digests: DigestMap::new(), labelled, at: 10, next_ip: 2, label_ops: 0 }
    }

    fn machine_mut(&mut self, id: MachineId) -> &mut MachineRecord {
        self.snap.machines.iter_mut().find(|m| m.id == id).unwrap()
    }

    fn pod_row(&mut self, app: &str, pod: &str) -> usize {
        self.snap.pods.iter().position(|(a, p, _)| a == app && p.name == pod).unwrap()
    }

    fn digest(&mut self, app: &str, pod: &str, generation: u64) {
        self.digests.insert(
            (app.to_string(), pod.to_string(), generation),
            ImageDigest(format!("sha256:{app}{pod}{generation:0>8}")),
        );
    }

    fn apply_op(&mut self, op: &Op) {
        match op {
            Op::NewApp { name, pods } => {
                let mut app = App { name: name.clone(), ..Default::default() };
                for p in pods {
                    let image = format!("img/{name}/{}", p.name);
                    let placement = (p.isolation != Isolation::Shared || p.distinct || p.requires.is_some()).then(|| Placement {
                        isolation: p.isolation,
                        distinct_machines: p.distinct,
                        selector: p.requires.as_ref().map(|(k, v)| MachineSelector {
                            labels: [(k.clone(), v.clone())].into_iter().collect(),
                            architecture: None,
                        }),
                        ..Default::default()
                    });
                    let pod = Pod {
                        name: p.name.clone(),
                        image: image.clone(),
                        replicas: p.replicas,
                        resources: Some(Resources {
                            cpu: Some(p.cpu_milli as f64 / 1000.0),
                            memory: Some(format!("{}Mi", p.memory_mib)),
                            ..Default::default()
                        }),
                        placement,
                        ..Default::default()
                    };
                    app.pods.push(pod.clone());
                    self.snap.pods.push((name.clone(), pod, 1));
                    self.snap
                        .image_platforms
                        .entry(name.clone())
                        .or_default()
                        .insert(image, p.platforms.clone());
                    self.digest(name, &p.name, 1);
                }
                self.snap.apps.push(app);
            }
            Op::Scale { app, pod, by } => {
                let i = self.pod_row(app, pod);
                let now = i64::from(self.snap.pods[i].1.replicas);
                let to = (now + by).max(1) as u32;
                self.snap.pods[i].1.replicas = to;
                // A scale down releases the rows above the new count.
                let (a, p) = (app.clone(), pod.clone());
                self.snap
                    .allocations
                    .retain(|r| !(r.instance.app == a && r.instance.pod == p && r.instance.ordinal >= to));
            }
            Op::NewGeneration { app, pod } => {
                let i = self.pod_row(app, pod);
                self.snap.pods[i].2 += 1;
                let generation = self.snap.pods[i].2;
                self.digest(app, pod, generation);
            }
            Op::MachineState { machine, state } => {
                self.machine_mut(*machine).state = *state;
            }
            Op::Alive { machine, alive } => {
                if *alive {
                    self.snap.not_alive.remove(machine);
                } else {
                    self.snap.not_alive.insert(*machine);
                }
            }
            Op::Relabel { machine, change } => {
                if self.labelled {
                    let ingress = self.machine_mut(*machine).info.ingress;
                    let labels = &mut self.machine_mut(*machine).info.labels;
                    for (k, v) in change {
                        match v {
                            Some(v) => {
                                labels.insert(k.clone(), v.clone());
                            }
                            None => {
                                labels.remove(k);
                            }
                        }
                    }
                    if ingress {
                        labels.insert("ingress".into(), "true".into());
                    }
                    self.label_ops += change.len() as u64;
                }
            }
        }
    }

    fn request_of(&self, app: &str, pod: &str) -> (u64, u64) {
        let p = &self.snap.pods.iter().find(|(a, p, _)| a == app && p.name == pod).unwrap().1;
        let r = p.resources.as_ref().unwrap();
        (
            cpu_request_milli(r.cpu.unwrap()),
            parse_bytes(r.memory.as_deref().unwrap()).unwrap(),
        )
    }

    /// What `apply(Allocate)` commits: one active, ready row at the pod's address on the machine.
    fn commit(&mut self, cmds: &[Command]) {
        for c in cmds {
            if let Command::Allocate { instance, machine, generation, digest } = c {
                let (cpu, memory) = self.request_of(&instance.app, &instance.pod);
                self.at += 1;
                self.next_ip += 1;
                self.snap.allocations.push(AllocationRecord {
                    instance: instance.clone(),
                    machine: *machine,
                    generation: *generation,
                    state: AllocationState::Active,
                    status: CommittedStatus::Ready,
                    cpu_milli: cpu,
                    memory_bytes: memory,
                    digest: digest.clone(),
                    ip: std::net::Ipv4Addr::new(10, 4, 1, (self.next_ip % 250) as u8),
                    changed_at: self.at,
                    allocated_at: self.at,
                });
            }
        }
    }

    /// The release that follows a placement: a row of an older generation, or on a machine that no longer
    /// keeps what runs there, goes once a row of the pod's current generation runs on a machine that keeps it.
    fn settle(&mut self) -> bool {
        let gens: std::collections::BTreeMap<(String, String), u64> = self
            .snap
            .pods
            .iter()
            .map(|(a, p, g)| ((a.clone(), p.name.clone()), *g))
            .collect();
        let keeps: std::collections::BTreeMap<MachineId, bool> = self
            .snap
            .machines
            .iter()
            .map(|m| (m.id, !matches!(m.state, OperationalState::Draining | OperationalState::Leaving)))
            .collect();
        let before = self.snap.allocations.len();
        let rows = self.snap.allocations.clone();
        self.snap.allocations.retain(|r| {
            let current = gens.get(&(r.instance.app.clone(), r.instance.pod.clone())).copied().unwrap_or(0);
            let served = rows.iter().any(|o| {
                o.instance == r.instance && o.generation == current && keeps[&o.machine] && o.allocated_at != r.allocated_at
            });
            let stale = r.generation < current || !keeps[&r.machine];
            !(stale && served)
        });
        self.snap.allocations.len() != before
    }

    /// A machine carrying `preferred=true` that could receive pods now.
    fn preferred_eligible(&self) -> bool {
        self.snap
            .machines
            .iter()
            .any(|m| self.snap.placeable(m) && m.info.labels.get("preferred").is_some_and(|v| v == "true"))
    }

    fn on_preferred(&self, machine: MachineId) -> bool {
        self.snap
            .machines
            .iter()
            .find(|m| m.id == machine)
            .is_some_and(|m| m.info.labels.get("preferred").is_some_and(|v| v == "true"))
    }
}

#[derive(Default)]
struct Stats {
    commands: u64,
    seeds_with_commands: u64,
    label_ops: u64,
    on_preferred: u64,
    preferred_present_not_chosen: u64,
}

/// Runs one seed; `Ok` when every comparison held, else a description of the first difference.
fn run_seed(seed: u64, with_requires: bool, stats: &mut Stats) -> Result<(), String> {
    let s = script(seed, with_requires);
    let mut a = World::new(&s, true);
    let mut b = World::new(&s, false);
    let mut pass = |a: &mut World, b: &mut World, label: &str, stats: &mut Stats| -> Result<(), String> {
        for round in 0..8 {
            let ca = schedule(&a.snap, &a.digests, 1_800_000_000_000);
            let cb = schedule(&b.snap, &b.digests, 1_800_000_000_000);
            if ca != cb {
                return Err(format!(
                    "{label}, pass {round}: with labels {} commands {:?}; without {} commands {:?}",
                    ca.len(),
                    ca.iter().map(brief).collect::<Vec<_>>(),
                    cb.len(),
                    cb.iter().map(brief).collect::<Vec<_>>()
                ));
            }
            stats.commands += ca.len() as u64;
            if !ca.is_empty() {
                let pref = a.preferred_eligible();
                for c in &ca {
                    if let Command::Allocate { machine, .. } = c {
                        if a.on_preferred(*machine) {
                            stats.on_preferred += 1;
                        } else if pref {
                            stats.preferred_present_not_chosen += 1;
                        }
                    }
                }
            }
            let changed = {
                a.commit(&ca);
                b.commit(&cb);
                let x = a.settle();
                let y = b.settle();
                if x != y {
                    return Err(format!("{label}, pass {round}: settle differs"));
                }
                x
            };
            if ca.is_empty() && !changed {
                return Ok(());
            }
        }
        Ok(())
    };
    for (i, op) in s.ops.iter().enumerate() {
        a.apply_op(op);
        b.apply_op(op);
        if !matches!(op, Op::Relabel { .. }) {
            pass(&mut a, &mut b, &format!("operation {i}"), stats)?;
        }
    }
    if a.snap.allocations != b.snap.allocations {
        return Err("final allocation tables differ".into());
    }
    stats.label_ops += a.label_ops;
    if !a.snap.allocations.is_empty() {
        stats.seeds_with_commands += 1;
    }
    Ok(())
}

fn brief(c: &Command) -> String {
    match c {
        Command::Allocate { instance, machine, generation, .. } => format!("{instance}@{machine}/g{generation}"),
        other => format!("{other:?}"),
    }
}

#[test]
fn cor014_labels_are_no_input_of_the_scheduler_core() {
    let seeds: u64 = std::env::var("COR014_SEEDS").ok().and_then(|s| s.parse().ok()).unwrap_or(2000);
    let mut stats = Stats::default();
    let mut failed: Vec<(u64, String)> = Vec::new();
    for seed in 1..=seeds {
        if let Err(why) = run_seed(seed, false, &mut stats) {
            failed.push((seed, why));
        }
    }
    println!("judged seeds 1..={seeds}; machines per seed 3 + ((seed - 1) mod 5)");
    println!("seeds identical: {} of {seeds}", seeds - failed.len() as u64);
    println!("Allocate commands compared: {}", stats.commands);
    println!("seeds that placed at least one pod: {}", stats.seeds_with_commands);
    println!("label operations in the labelled world (key writes and deletes): {}", stats.label_ops);
    println!(
        "placements onto a machine labelled preferred=true: {}; placements elsewhere while a preferred=true machine was eligible: {}",
        stats.on_preferred, stats.preferred_present_not_chosen
    );
    for (seed, why) in failed.iter().take(12) {
        println!("FAILED seed {seed}: {}", &why[..why.len().min(400)]);
    }
    // Extra, not judged: pods that carry `requires`.
    let mut ignored = Stats::default();
    let extra_seeds = seeds.min(100);
    let differing = (1..=extra_seeds).filter(|s| run_seed(*s, true, &mut ignored).is_err()).count();
    println!("extra (not judged), pods with `requires`: seeds where labelled and unlabelled placements differ: {differing} of {extra_seeds}");
    assert!(failed.is_empty(), "{} of {seeds} seeds differ", failed.len());
}
