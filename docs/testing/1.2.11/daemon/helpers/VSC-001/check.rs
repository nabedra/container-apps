//! Deterministic scaling decisions from deployed templates and synthetic, fresh reports.
use nabedra_container_apps::{
    contract::{normalize, wire},
    scaling::{AutoscaleMemory, Metrics, autoscale},
    state::{ClusterSnapshot, RaftApplyEntry, StateStore},
    types::*,
};
use std::path::Path;

const NOW: Millis = 1_800_000_000_000;
const MIB: u64 = 1 << 20;
const CPU: &str = r#"{"type":"cpu","target":70}"#;
const MEMORY: &str = r#"{"type":"memory","target":50}"#;
const LIMITS: &str = r#","max_cpu":2,"max_memory":"1Gi""#;

// Leave max out of the declaration itself so the daemon resolves the bound.
fn deploy(store: &StateStore, cpu: f64, limits: &str, rules: &str, bound: &str) -> ClusterSnapshot {
    let body = format!(
        r#"{{
        "id":"web","routes":[{{"domain":"web.example.test","https":false}}],
        "pod_spec":{{"image":"example.test/web:v1","port":8080,"cpu":{cpu},"memory":"128Mi"{limits}}},
        "scale":{{"min":1{bound},"scale_up_cooldown":5000,"scale_down_cooldown":10000,"rules":[{rules}]}}
    }}"#
    );
    let app = normalize::app(&wire::parse(body.as_bytes()).unwrap()).unwrap();
    let digest = format!("sha256:{}", "a".repeat(64));
    let pin = ImagePin::Resolved {
        reference: format!("example.test/web@{digest}"),
        architectures: None,
    };
    let decl = AppDecl {
        id: "web".into(),
        declared: app.declared,
        normalized_hash: app.hash.to_vec(),
        images: [(app.images[0].clone(), pin)].into(),
        order: app.order,
    };
    let batch = DeploymentBatch {
        actor: "local".into(),
        resources: vec![(DeclKind::App, decl)],
        positions: vec![0],
        adopt: vec![],
        measured: vec![],
        expected: None,
        zone_check: None,
    };
    let result = store
        .apply_raft_entries(&[RaftApplyEntry {
            idx: store.reader().applied() + 1,
            term: 1,
            membership_idx: None,
            entry: Entry {
                at: NOW - 60_000,
                idempotency: None,
                command: Command::DeployResources { batch },
            },
        }])
        .unwrap();
    result.into_iter().next().unwrap().unwrap();
    println!("policy {body}");
    let mut snap = store.reader().snapshot().unwrap();
    snap.machines = [1, 2].into_iter().map(ingress).collect();
    snap
}

fn ingress(n: u64) -> MachineRecord {
    MachineRecord {
        id: MachineId(n),
        install_id: format!("00000000-0000-0000-0000-{n:012}").parse().unwrap(),
        info: MachineInfo {
            hostname: format!("ingress-{n}"),
            addresses: vec![],
            advertise: format!("192.0.2.{n}:7400").parse().unwrap(),
            architecture: "amd64".into(),
            operating_system: "linux".into(),
            daemon_version: nabedra_container_apps::VERSION.into(),
            capacity: Default::default(),
            allocatable: Default::default(),
            labels: Default::default(),
            cell: None,
            ingress: true,
            facts: Default::default(),
            reserve: Default::default(),
        },
        state: OperationalState::Active,
        reachable: true,
        joined: true,
        token: None,
        block: format!("10.0.{n}.0/24").parse().unwrap(),
        changed_at: 1,
    }
}

// Each decision starts with independent history. A missing command retains current.
fn decide(
    base: &ClusterSnapshot,
    current: u32,
    cpu_milli: &[u64],
    mib: u64,
    open: &[u64],
    elapsed: Option<Millis>,
    expected: u32,
) -> u32 {
    let mut snap = base.clone();
    let (app, mut pod, generation) = snap.pods.iter().next().unwrap().clone();
    pod.replicas = current;
    let cap = wire::PodResources::from_template(pod.resources.as_ref());
    let mut metrics = Metrics::default();
    let mut history = AutoscaleMemory::default();
    if let Some(ms) = elapsed {
        history.observe_committed([(app.clone(), pod.name.clone(), NOW - ms)]);
    }
    for (m, count) in snap.machines.iter().zip(open) {
        metrics.requests.insert(
            m.id,
            RequestCounts {
                at: NOW,
                open: [(app.clone(), *count)].into(),
            },
        );
    }
    snap.allocations = (0..current)
        .map(|i| {
            let instance = InstanceId::new(&app, &pod.name, i);
            let machine = MachineId(1 + u64::from(i % 2));
            if let Some(&used) = cpu_milli.get(i as usize) {
                metrics.usage_machines.insert(instance.clone(), machine);
                metrics.usage.insert(
                    instance.clone(),
                    Usage {
                        at: NOW,
                        cpu_milli: used,
                        memory_bytes: mib * MIB,
                        ..Default::default()
                    },
                );
            }
            AllocationRecord {
                instance,
                machine,
                generation,
                state: AllocationState::Active,
                status: CommittedStatus::Ready,
                cpu_milli: (cap.reserved_cpu * 1000.0).round() as u64,
                memory_bytes: cap.reserved_memory,
                digest: format!("sha256:{}", "a".repeat(64)).into(),
                ip: [10, 0, machine.0 as u8, 2 + i as u8].into(),
                changed_at: 1,
                allocated_at: 1,
            }
        })
        .collect();
    snap.pods = vec![(app, pod, generation)].into();
    let commands = autoscale(&snap, &metrics, &mut history, NOW);
    let desired = match commands.as_slice() {
        [] => current,
        [
            Command::ScalePod {
                app, pod, replicas, ..
            },
        ] if app == "web" && pod == "main" => *replicas,
        other => panic!("unexpected commands {other:?}"),
    };
    println!(
        "current={current} samples={} total_mCPU={} MiB_per_sample={mib} ingress={open:?} elapsed_ms={elapsed:?} desired={desired} expected={expected}",
        cpu_milli.len(),
        cpu_milli.iter().sum::<u64>()
    );
    assert_eq!(desired, expected);
    desired
}

fn main() {
    let store = StateStore::open(Path::new("state.db")).unwrap();
    println!("VSC-001 sample and evaluation time {NOW} ms");
    for cpu in [0.001, 0.25] {
        let policy = deploy(&store, cpu, LIMITS, CPU, "");
        let low = decide(&policy, 1, &[50], 0, &[], None, 1);
        if cpu == 0.001 {
            let control = (50u32 * 100).div_ceil(70);
            println!("reservation control at 50 mCPU / (1 mCPU x 70%) = {control} pods");
            assert_ne!(control, low);
        }
        decide(&policy, 1, &[1399], 0, &[], None, 1);
        decide(&policy, 1, &[1400], 0, &[], None, 2);
        decide(&policy, 2, &[1400, 1400], 0, &[], None, 3);
    }
    let mem = deploy(&store, 0.25, LIMITS, MEMORY, "");
    decide(&mem, 1, &[0], 511, &[], None, 1);
    decide(&mem, 1, &[0], 512, &[], None, 2);
    let fallback = deploy(&store, 0.25, "", CPU, "");
    decide(&fallback, 1, &[174], 0, &[], None, 1);
    decide(&fallback, 1, &[175], 0, &[], None, 2);
    let bounded = deploy(&store, 0.25, LIMITS, CPU, r#","max":2"#);
    decide(&bounded, 2, &[1400, 1400], 0, &[], None, 2);
    decide(&bounded, 1, &[1400], 0, &[], Some(4999), 1);
    decide(&bounded, 1, &[1400], 0, &[], Some(5000), 2);
    decide(&bounded, 2, &[50], 0, &[], None, 2);
    decide(&bounded, 2, &[50, 50], 0, &[], Some(9999), 2);
    decide(&bounded, 2, &[50, 50], 0, &[], Some(10000), 1);
    let uncapped = deploy(&store, 0.25, LIMITS, CPU, "");
    decide(&uncapped, 100, &[1400; 100], 0, &[], None, 101);
    println!("VSC-001 PASS");

    println!("VSC-002 two joined ingress machines");
    let rules = format!(r#"{CPU},{{"type":"requests","target":2}}"#);
    let both = deploy(&store, 0.25, LIMITS, &rules, "");
    decide(&both, 3, &[50; 3], 0, &[0], None, 3);
    decide(&both, 3, &[50; 3], 0, &[0, 0], None, 1);
    decide(&both, 2, &[1400; 2], 0, &[1, 1], None, 3);
    println!("VSC-002 missing ingress and larger CPU clauses PASS");
}
