//! Seeded, I/O-free COR-049 placement ordering on the production scheduler.
use nabedra_container_apps::{scheduler::{schedule, DigestMap}, state::ClusterSnapshot, types::*};
use std::collections::BTreeSet;

fn host(index: u64, constrained: u64, cpu: u64) -> MachineRecord {
    let machine = MachineId(index + 1);
    let quantity = Quantity { cpu_milli: cpu, memory_bytes: 1 << 30, disk_bytes: 1 << 40, gpu: 0 };
    MachineRecord {
        id: machine, install_id: format!("00000000-0000-4000-8000-{:012x}", index + 1).parse().unwrap(),
        info: MachineInfo { hostname: format!("host-{index}"), addresses: vec![],
            advertise: format!("127.1.1.{}:7400", index + 1).parse().unwrap(), architecture: "amd64".into(),
            operating_system: "linux".into(), daemon_version: "fixture".into(), capacity: quantity.clone(),
            allocatable: quantity, labels: if index == constrained { [("selected".into(), "yes".into())].into_iter().collect() } else { Default::default() },
            cell: None, ingress: false }, state: OperationalState::Active, reachable: true, joined: true,
        token: None, block: format!("100.64.{index}.0/24").parse().unwrap(), changed_at: 1,
    }
}

fn trial(seed: u64, isolation: bool, flip_names: bool) -> (usize, MachineId) {
    let (a, b) = if (seed % 2 == 0) ^ flip_names { ("aa", "zz") } else { ("zz", "aa") };
    let mut snap = ClusterSnapshot { machines: (0..3).map(|i| host(i, seed % 3, if isolation { 1000 } else { 500 })).collect(), ..Default::default() };
    let constrained = if isolation {
        Placement { isolation: Isolation::App, ..Default::default() }
    } else {
        Placement { selector: Some(MachineSelector { labels: [("selected".into(), "yes".into())].into_iter().collect(), architecture: None }), ..Default::default() }
    };
    let shared = Placement { strategy: Strategy::Spread, ..Default::default() };
    let mut digests = DigestMap::new();
    for (name, placement, replicas, cpu) in [(a, shared, if isolation { 3 } else { 2 }, 0.5),
                                           (b, constrained, 1, if isolation { 0.1 } else { 0.5 })] {
        snap.apps.push(App { name: name.into(), placement, ..Default::default() });
        snap.pods.push((name.into(), Pod { name: "work".into(), image: "fixture/known:1".into(), replicas,
            resources: Some(Resources { cpu: Some(cpu), memory: Some("16Mi".into()), ..Default::default() }),
            ..Default::default() }, 1));
        digests.insert((name.into(), "work".into(), 1), ImageDigest("sha256:fixture".into()));
    }
    if seed % 4 < 2 { snap.apps.reverse(); snap.pods.reverse(); }
    let items = schedule(&snap, &digests, &mut BTreeSet::new(), 0);
    let allocations: Vec<_> = items.iter().filter_map(|command| match command {
        Command::Allocate {instance, machine, ..} => Some((instance.app.as_str(), *machine)),
        _ => None,
    }).collect();
    assert_eq!(allocations.len(), if isolation { 4 } else { 3 }, "seed={seed} {items:?}");
    assert_eq!(allocations[0].0, b, "seed={seed} {items:?}");
    let host = allocations[0].1;
    if isolation {
        assert!(allocations[1..].iter().all(|(_, machine)| *machine != host));
    } else {
        assert_eq!(host, MachineId(seed % 3 + 1));
    }
    (allocations.len(), host)
}

fn main() {
    for seed in 0..10_000 {
        for isolation in [false, true] {
            let (n, _) = trial(seed, isolation, false);
            let (renamed, _) = trial(seed, isolation, true);
            assert_eq!(n, renamed);
        }
    }
    println!("10,000 seeds x two tight capacity scenarios x original/renamed ordering: 40,000 complete placements");
}
