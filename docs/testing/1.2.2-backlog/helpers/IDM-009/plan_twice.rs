//! IDM-009, the simulated part. A test module of `machine::reconciler` (added to a copy of the tree
//! by `plan-twice.patch`, never to the product): it calls the I/O-free planner `plan` over random
//! views and containers and plays the executor's effects on a model, so a second pass can be planned
//! over the same view.
//!
//! Fixed before the first run (the record: "running a pass twice over the same view yields an empty
//! action list the second time", 1,000 seeds):
//!
//! E1  Seeds 1..=1000 (`IDM009_SEEDS` may lower the count for a smoke run; the judged run uses 1000).
//!     For each seed a random view and a random set of observed containers (running, paused, exited,
//!     created, dead, restarting; duplicates; unlisted ones; a proxy container; one without a
//!     generation label; one newer than the view) are planned and executed on the model, pass after
//!     pass, until a pass plans nothing. That must happen within 4 passes. Then 20 more passes with the
//!     clock advancing 2 s each, over the same view: every one must plan nothing ("any number of
//!     passes").
//! E2  The literal sentence: if the first pass of a seed contains no removal, the second pass over the
//!     same view plans nothing.
//! E3  From the settled state of each seed, a pass planned twice in a row (the second one after the
//!     first one's actions were executed on the model) gives an empty list both times.
//! E4  The only action allowed: from the settled state, one listed, non-job container of an allocation
//!     that can start (image set, dependencies ready, no volume wait, not a stateful allocation before
//!     boot confirmation) is set to `Exited` and its restart backoff cleared; the planner then returns
//!     exactly `[Start { key }]` for it, and after the model ran it the next pass is empty again.
//!
//! The model of the executor (`execute` in the file above): `Remove` deletes the container; `Start` of
//! a key with a container restarts it (state `Running`, `set_backoff`), without one creates it
//! `Running` with the three labels; both leave `Starting` as the key's last report (`attempt_status`
//! through `send`), a job's start `Running`; `Report` records the status in `memory.reported` (and the
//! message in `memory.waits` for `Scheduled`), as `send` does. Before each plan the model runs what the
//! loop in `run` runs before it and that this module can call: `reconcile_deadlines`, `hold_for_gates`
//! and the `retain` of the memory maps. The views here carry no execution deadline and no stop gate,
//! so those two are no-ops; the pool of pulls, the image check and a real Docker are not modelled.
//!
//! Output: one line per statistic, and `FAILED` lines for the first failing seeds. The test fails when
//! any seed fails.

use super::*;
use std::collections::BTreeMap;

const BASE_NOW: Millis = 1_800_000_000_000;
const INTERVAL_MS: Millis = 2_000;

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
    fn chance(&mut self, percent: u64) -> bool {
        self.below(100) < percent
    }
}

fn machine_record(machine: MachineId) -> MachineRecord {
    MachineRecord {
        id: machine,
        install_id: uuid::Uuid::nil(),
        info: MachineInfo {
            hostname: "worker".into(),
            addresses: Vec::new(),
            advertise: "127.0.0.1:7400".parse().unwrap(),
            architecture: "amd64".into(),
            operating_system: "linux".into(),
            daemon_version: "sim".into(),
            capacity: Quantity::default(),
            allocatable: Quantity::default(),
            facts: Default::default(),
            reserve: Default::default(),
            labels: Default::default(),
            cell: None,
            ingress: false,
        },
        state: OperationalState::Active,
        reachable: true,
        joined: true,
        token: None,
        block: "10.4.0.0/24".parse().unwrap(),
        changed_at: 8,
    }
}

fn empty_view(machine: MachineId, cursor: LogIndex) -> View {
    View {
        machine,
        cursor,
        settings: ClusterSettings {
            id: uuid::Uuid::nil(),
            name: "sim".into(),
            pod_cidr: "10.4.0.0/16".parse().unwrap(),
            machine_prefix: 24,
        },
        record: machine_record(machine),
        allocations: Vec::new(),
        secrets: Vec::new(),
        endpoints: Vec::new(),
        connections: Vec::new(),
        routes: Vec::new(),
        peers: Vec::new(),
        prepull: Vec::new(),
        volumes_v2: Vec::new(),
        certificates: Vec::new(),
        extra: Default::default(),
        endpoints_at: cursor,
        endpoints_digest: 0,
        sections_hash: 0,
        reach_hash: 0,
    }
}

fn labels_of(key: &AllocKey) -> Labels {
    let mut l = Labels::new();
    l.insert(labels::ALLOC.into(), key.instance.to_string());
    l.insert(labels::GENERATION.into(), key.generation.to_string());
    l.insert(labels::ALLOCATED_AT.into(), key.allocated_at.to_string());
    l.insert(labels::OP.into(), "instance".into());
    l
}

struct World {
    view: View,
    observed: Vec<ContainerStatus>,
    memory: LocalMemory,
    boot_confirmed: bool,
    next_container: u64,
}

impl World {
    fn container(&mut self, labels: Labels, state: ContainerState, now: Millis) -> ContainerStatus {
        self.next_container += 1;
        let n = self.next_container;
        ContainerStatus {
            id: ContainerId(format!("c{n:04}")),
            name: format!("nca-sim-{n}"),
            labels,
            state,
            exit_code: (state == ContainerState::Exited).then_some(1),
            oom_killed: false,
            started_at: (state != ContainerState::Created).then_some(now - 120_000),
            ip: None,
            image_digest: None,
        }
    }
}

fn generate(seed: u64) -> World {
    let mut rng = Rng::new(seed);
    let machine = MachineId(1);
    let cursor: LogIndex = 10 + rng.below(40);
    let now = BASE_NOW;
    let mut w = World {
        view: empty_view(machine, cursor),
        observed: Vec::new(),
        memory: LocalMemory::default(),
        boot_confirmed: rng.chance(70),
        next_container: 0,
    };
    let count = rng.below(13);
    let mut seen: BTreeSet<AllocKey> = BTreeSet::new();
    for _ in 0..count {
        let instance = InstanceId::new(
            format!("a{}", rng.below(3)),
            format!("p{}", rng.below(3)),
            rng.below(3) as u32,
        );
        let generation = 1 + rng.below(3);
        let allocated_at = 1 + rng.below(cursor + 3);
        let key = AllocKey {
            instance: instance.clone(),
            generation,
            allocated_at,
        };
        if !seen.insert(key.clone()) {
            continue;
        }
        let state = if rng.chance(80) {
            AllocationState::Active
        } else {
            AllocationState::Stopping
        };
        let mut pod = Pod {
            name: instance.pod.clone(),
            image: if rng.chance(5) { String::new() } else { format!("reg/{}:1", instance.app) },
            ..Pod::default()
        };
        let mut volumes = Vec::new();
        if rng.chance(15) {
            volumes.push(Volume {
                name: "data".into(),
                kind: VolumeType::Persistent,
                ..Volume::default()
            });
            pod.mounts.push(Mount {
                volume: "data".into(),
                path: "/data".into(),
                read_only: false,
            });
        }
        if rng.chance(8) {
            // A provisioned disk that the view does not list yet: the pod waits and says why.
            volumes.push(Volume {
                name: "disk".into(),
                kind: VolumeType::Persistent,
                driver: StorageDriver {
                    name: "external".into(),
                    config: BTreeMap::new(),
                },
                ..Volume::default()
            });
            pod.mounts.push(Mount {
                volume: "disk".into(),
                path: "/disk".into(),
                read_only: false,
            });
        }
        if rng.chance(15) {
            pod.depends_on.push("dep".into());
            let dep = InstanceId::new(instance.app.clone(), "dep", 0);
            if !w.view.endpoints.iter().any(|e| e.instance == dep) {
                w.view.endpoints.push(Endpoint {
                    instance: dep,
                    machine,
                    ip: std::net::Ipv4Addr::new(10, 4, 0, 200),
                    ready: rng.chance(50),
                    ports: vec![80],
                });
            }
        }
        let job = rng.chance(10).then(|| ViewJob {
            job: Job::default(),
            run: JobRunId::from("run-1"),
            attempt: 1,
        });
        let record = AllocationRecord {
            instance,
            machine,
            generation,
            state,
            status: match rng.below(3) {
                0 => CommittedStatus::Scheduled,
                1 => CommittedStatus::Ready,
                _ => CommittedStatus::Failed,
            },
            cpu_milli: 100,
            memory_bytes: 1 << 26,
            digest: ImageDigest(format!("sha256:{:064x}", rng.next())),
            ip: std::net::Ipv4Addr::new(10, 4, 0, 2 + (w.view.allocations.len() as u8)),
            changed_at: allocated_at,
            allocated_at,
        };
        w.view.allocations.push(ViewAllocation {
            record,
            app_env: Default::default(),
            app_secrets: Default::default(),
            pod,
            volumes,
            secret_versions: Default::default(),
            job,
            image_auth: None,
        });
    }
    // Containers: one per listed allocation, in a random state or none.
    let keys: Vec<AllocKey> = w.view.allocations.iter().map(AllocKey::of).collect();
    for key in &keys {
        let state = match rng.below(100) {
            0..=54 => Some(ContainerState::Running),
            55..=64 => Some(ContainerState::Exited),
            65..=69 => Some(ContainerState::Paused),
            70..=72 => Some(ContainerState::Created),
            73..=74 => Some(ContainerState::Dead),
            75..=76 => Some(ContainerState::Restarting),
            _ => None,
        };
        if let Some(state) = state {
            let c = w.container(labels_of(key), state, now);
            w.observed.push(c);
        }
        if rng.chance(8) {
            // A second container of the same allocation (G08).
            let c = w.container(labels_of(key), ContainerState::Running, now);
            w.observed.push(c);
        }
    }
    // Containers the view does not list.
    if rng.chance(30) {
        let key = AllocKey {
            instance: InstanceId::new("gone", "p0", 0),
            generation: 1,
            allocated_at: 1,
        };
        let state = if rng.chance(50) { ContainerState::Running } else { ContainerState::Exited };
        let c = w.container(labels_of(&key), state, now);
        w.observed.push(c);
    }
    if rng.chance(10) {
        // The proxy container: no `nca.alloc`, `nca.op=proxy`.
        let mut l = Labels::new();
        l.insert(labels::OP.into(), "proxy".into());
        let c = w.container(l, ContainerState::Running, now);
        w.observed.push(c);
        // And a workload-labelled one marked as proxy.
        let mut l = labels_of(&AllocKey {
            instance: InstanceId::new("edge", "proxy", 0),
            generation: 1,
            allocated_at: 1,
        });
        l.insert(labels::OP.into(), "proxy".into());
        let c = w.container(l, ContainerState::Running, now);
        w.observed.push(c);
    }
    if rng.chance(10) {
        // `nca.alloc` without a generation: its key does not parse, it is removed.
        let mut l = labels_of(&AllocKey {
            instance: InstanceId::new("odd", "p0", 0),
            generation: 1,
            allocated_at: 1,
        });
        l.remove(labels::GENERATION);
        let c = w.container(l, ContainerState::Running, now);
        w.observed.push(c);
    }
    if rng.chance(10) {
        // Newer than the view: left alone until a voter confirmed the view.
        let key = AllocKey {
            instance: InstanceId::new("newer", "p0", 0),
            generation: 1,
            allocated_at: cursor + 50,
        };
        let c = w.container(labels_of(&key), ContainerState::Running, now);
        w.observed.push(c);
    }
    // A start backoff still running on one listed allocation.
    if rng.chance(15) && !keys.is_empty() {
        let k = keys[rng.below(keys.len() as u64) as usize].clone();
        w.memory.backoff.insert(k, (2, now + 3_600_000));
    }
    w
}

/// What `run` does between listing the containers and planning.
fn housekeeping(w: &mut World, now: Millis) {
    let listed: BTreeSet<AllocKey> = w.view.allocations.iter().map(AllocKey::of).collect();
    w.memory.backoff.retain(|k, _| listed.contains(k));
    w.memory.reported.retain(|k, _| listed.contains(k));
    w.memory.prepared.retain(|k, _| listed.contains(k));
    w.memory.exits.retain(|k, _| listed.contains(k));
    w.memory.waits.retain(|k, _| listed.contains(k));
    let _ = hold_for_gates(&w.view, &mut w.memory, 0, now);
    let _ = reconcile_deadlines(
        &w.view,
        &w.observed,
        &mut w.memory,
        now,
        Duration::from_millis(INTERVAL_MS as u64),
    );
}

fn plan_now(w: &World, now: Millis) -> Vec<Action> {
    plan(&w.view, &w.observed, &w.memory, w.boot_confirmed, now)
}

fn record_report(memory: &mut LocalMemory, r: &InstanceReport) {
    let k = AllocKey {
        instance: r.instance.clone(),
        generation: r.generation,
        allocated_at: r.allocated_at,
    };
    if r.status == InstanceStatus::Scheduled {
        memory.waits.insert(k.clone(), r.message.clone());
    }
    memory.reported.insert(k, r.status);
}

/// The effects of `execute` on the model.
fn apply(w: &mut World, actions: &[Action], now: Millis) {
    for a in actions {
        if let Action::Remove { id, .. } = a {
            w.observed.retain(|c| c.id != *id);
        }
    }
    for a in actions {
        match a {
            Action::Remove { .. } => {}
            Action::Report(r) => record_report(&mut w.memory, r),
            Action::Start { key } => {
                let alloc = row(&w.view, key).expect("a start names a listed allocation").clone();
                let existing = w
                    .observed
                    .iter()
                    .position(|c| AllocKey::of_container(c).as_ref() == Some(key));
                record_report(&mut w.memory, &report(key, InstanceStatus::Starting));
                match existing {
                    Some(i) => {
                        let c = &mut w.observed[i];
                        c.state = ContainerState::Running;
                        c.exit_code = None;
                        c.started_at = Some(now);
                        // `set_backoff` with the default `start_backoff_min` of 1 s.
                        let attempts = w.memory.backoff.get(key).map(|(n, _)| n + 1).unwrap_or(1);
                        let delay = 1_000i64.saturating_mul(1i64 << attempts.min(20).saturating_sub(1));
                        w.memory.backoff.insert(key.clone(), (attempts, now + delay.min(300_000)));
                    }
                    None => {
                        let c = w.container(labels_of(key), ContainerState::Running, now);
                        w.observed.push(c);
                    }
                }
                if alloc.job.is_some() {
                    record_report(&mut w.memory, &report(key, InstanceStatus::Running));
                }
            }
        }
    }
}

fn kinds(actions: &[Action]) -> (usize, usize, usize) {
    let mut k = (0, 0, 0);
    for a in actions {
        match a {
            Action::Remove { .. } => k.0 += 1,
            Action::Start { .. } => k.1 += 1,
            Action::Report(_) => k.2 += 1,
        }
    }
    k
}

#[derive(Default)]
struct Stats {
    seeds: u64,
    first_empty: u64,
    first_with_removal: u64,
    first_start_or_report_only: u64,
    removes: usize,
    starts: usize,
    reports: usize,
    max_passes_to_settle: usize,
    extra_passes: u64,
    twice_checked: u64,
    restart_checked: u64,
    restart_seeds_without_candidate: u64,
    failed_seeds: u64,
    failures: Vec<String>,
}

fn run_seed(seed: u64, s: &mut Stats) {
    let mut w = generate(seed);
    let fail = |what: String, s: &mut Stats| {
        if s.failures.len() < 12 {
            s.failures.push(format!("seed {seed}: {what}"));
        } else if s.failures.len() == 12 {
            s.failures.push("... (further failures not listed)".into());
        }
    };
    let mut ok = true;
    // E1 and E2: pass after pass until a pass plans nothing.
    let mut now = BASE_NOW;
    let mut settled_after = None;
    let mut first_had_removal = false;
    for pass in 0..4usize {
        housekeeping(&mut w, now);
        let actions = plan_now(&w, now);
        let (r, st, rp) = kinds(&actions);
        if pass == 0 {
            s.removes += r;
            s.starts += st;
            s.reports += rp;
            if actions.is_empty() {
                s.first_empty += 1;
            } else if r > 0 {
                s.first_with_removal += 1;
                first_had_removal = true;
            } else {
                s.first_start_or_report_only += 1;
            }
        }
        if pass == 1 && !first_had_removal && !actions.is_empty() {
            fail(format!("E2: the first pass had no removal and the second planned {actions:?}"), s);
            ok = false;
        }
        if actions.is_empty() {
            settled_after = Some(pass);
            break;
        }
        apply(&mut w, &actions, now);
        now += INTERVAL_MS;
    }
    let Some(passes) = settled_after else {
        fail("E1: the view did not settle within 4 passes".into(), s);
        s.failed_seeds += 1;
        return;
    };
    s.max_passes_to_settle = s.max_passes_to_settle.max(passes);
    // E1: 20 more passes over the same view, 2 s apart, all empty.
    for _ in 0..20 {
        now += INTERVAL_MS;
        housekeeping(&mut w, now);
        let actions = plan_now(&w, now);
        s.extra_passes += 1;
        if !actions.is_empty() {
            fail(format!("E1: a settled view planned {actions:?}"), s);
            ok = false;
            break;
        }
    }
    // E3: a pass planned twice in a row, the second after the first one's actions ran.
    now += INTERVAL_MS;
    housekeeping(&mut w, now);
    let first = plan_now(&w, now);
    apply(&mut w, &first, now);
    housekeeping(&mut w, now);
    let second = plan_now(&w, now);
    s.twice_checked += 1;
    if !first.is_empty() || !second.is_empty() {
        fail(format!("E3: settled view, first {first:?}, second {second:?}"), s);
        ok = false;
    }
    // E4: the restart of an exited container is the only action.
    let candidates: Vec<AllocKey> = w
        .view
        .allocations
        .iter()
        .filter(|a| {
            a.record.state == AllocationState::Active
                && a.job.is_none()
                && !a.pod.image.is_empty()
                && a.pod.depends_on.is_empty()
                && a.volumes.iter().all(|v| !v.is_persistent())
        })
        .map(AllocKey::of)
        .filter(|k| {
            w.observed.iter().any(|c| {
                AllocKey::of_container(c).as_ref() == Some(k) && c.state == ContainerState::Running
            })
        })
        .collect();
    if candidates.is_empty() {
        s.restart_seeds_without_candidate += 1;
    } else {
        let mut rng = Rng::new(seed ^ 0xABCD);
        let key = candidates[rng.below(candidates.len() as u64) as usize].clone();
        for c in w.observed.iter_mut() {
            if AllocKey::of_container(c).as_ref() == Some(&key) {
                c.state = ContainerState::Exited;
                c.exit_code = Some(137);
            }
        }
        w.memory.backoff.remove(&key);
        now += INTERVAL_MS;
        housekeeping(&mut w, now);
        let actions = plan_now(&w, now);
        s.restart_checked += 1;
        if actions != vec![Action::Start { key: key.clone() }] {
            fail(format!("E4: one exited container, expected exactly its Start, got {actions:?}"), s);
            ok = false;
        } else {
            apply(&mut w, &actions, now);
            now += INTERVAL_MS;
            housekeeping(&mut w, now);
            let after = plan_now(&w, now);
            if !after.is_empty() {
                fail(format!("E4: after the restart the next pass planned {after:?}"), s);
                ok = false;
            }
        }
    }
    if !ok {
        s.failed_seeds += 1;
    }
}

#[test]
fn idm009_plan_twice_over_random_views() {
    let seeds: u64 = std::env::var("IDM009_SEEDS")
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(1000);
    let mut s = Stats::default();
    for seed in 1..=seeds {
        s.seeds += 1;
        run_seed(seed, &mut s);
    }
    println!("IDM009 seeds 1..={} run: {}", seeds, s.seeds);
    println!(
        "IDM009 first pass: {} empty, {} with removals, {} with starts or reports only",
        s.first_empty, s.first_with_removal, s.first_start_or_report_only
    );
    println!(
        "IDM009 first-pass actions over all seeds: {} removals, {} starts, {} reports",
        s.removes, s.starts, s.reports
    );
    println!("IDM009 most passes before a pass planned nothing: {}", s.max_passes_to_settle + 1);
    println!("IDM009 settled passes checked empty (20 per settled seed): {}", s.extra_passes);
    println!("IDM009 pass planned twice in a row after settling: {} seeds", s.twice_checked);
    println!(
        "IDM009 exited-container restart: {} seeds checked, {} seeds had no eligible container",
        s.restart_checked, s.restart_seeds_without_candidate
    );
    for f in &s.failures {
        println!("IDM009 FAILED {f}");
    }
    println!("IDM009 seeds failing: {} of {}", s.failed_seeds, s.seeds);
    assert!(s.failed_seeds == 0, "{} seeds failed", s.failed_seeds);
}
