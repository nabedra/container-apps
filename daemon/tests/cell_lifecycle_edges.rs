#![cfg(feature = "integration-faults")]

mod support;

use nabedra_container_apps::state::capacity::CapacityCommand;
use nabedra_container_apps::state::{RaftApplyEntry, StateStore};
use nabedra_container_apps::types::*;
use std::path::Path;
use std::time::Duration;
use support::{Cluster, NodeOpts};

const CELL: &str = "event-cell";

fn apply(store: &StateStore, term: u64, command: Command) -> Outcome {
    let idx = store.reader().applied() + 1;
    store
        .apply_raft_entries(&[RaftApplyEntry {
            idx,
            term,
            membership_idx: Some(42),
            entry: Entry {
                at: idx as Millis,
                idempotency: None,
                command,
            },
        }])
        .unwrap()
        .remove(0)
        .unwrap()
}

fn cell_events(store: &StateStore, after: u64) -> Vec<String> {
    store
        .reader()
        .events(after, &[], 200)
        .unwrap()
        .into_iter()
        .filter(|e| e.data["cell"] == CELL)
        .map(|e| e.event_type)
        .collect()
}

fn change(machine: MachineId, reachable: Option<bool>, state: Option<OperationalState>) -> Command {
    Command::SetMachineState {
        id: machine,
        state,
        reachable,
        joined: None,
        labels: None,
    }
}

fn check_edges(
    snapshot: &Path,
    path: &Path,
    recovering: MachineId,
    leaving: MachineId,
    seed: usize,
) {
    std::fs::copy(snapshot, path).unwrap();
    let store = StateStore::open(path).unwrap();
    for machine in [recovering, leaving] {
        apply(&store, 1, change(machine, Some(true), None));
    }
    let initial = store.reader().events(0, &[], 200).unwrap();
    let cursor = initial.last().unwrap().seq;
    let drained = |store: &StateStore| {
        store
            .reader()
            .events(cursor, &[event_type::MACHINE_DRAINED.into()], 100)
            .unwrap()
            .into_iter()
            .filter(|e| e.data["machine"] == serde_json::json!(recovering))
            .count()
    };
    let historical = cell_events(&store, 0);
    assert_eq!(
        historical
            .iter()
            .filter(|e| *e == event_type::CELL_CREATED)
            .count(),
        1
    );
    assert!(!historical.iter().any(|e| e == event_type::CELL_DRAINED));
    for machine in [recovering, leaving] {
        let owned: Vec<_> = initial
            .iter()
            .filter(|e| {
                e.data["machine"] == machine.to_string()
                    && matches!(
                        e.event_type.as_str(),
                        event_type::MACHINE_JOINED | event_type::MACHINE_READY
                    )
            })
            .collect();
        assert_eq!(
            owned
                .iter()
                .map(|e| e.event_type.as_str())
                .collect::<Vec<_>>(),
            [event_type::MACHINE_JOINED, event_type::MACHINE_READY]
        );
        apply(&store, 1, change(machine, Some(false), None));
    }
    apply(&store, 1, change(recovering, Some(true), None));
    assert_eq!(
        cell_events(&store, cursor),
        [event_type::CELL_DEGRADED],
        "first recovery incorrectly recovered the cell"
    );
    apply(
        &store,
        2,
        Command::RemoveMachine {
            id: leaving,
            force: false,
        },
    );
    assert_eq!(
        cell_events(&store, cursor),
        [event_type::CELL_DEGRADED, event_type::CELL_RECOVERED]
    );
    let machine_ready: Vec<_> = store
        .reader()
        .events(cursor, &[event_type::MACHINE_READY.into()], 100)
        .unwrap();
    assert!(
        machine_ready.is_empty(),
        "reachability repeated machine enrollment readiness"
    );

    let app = support::app(
        "cell-events",
        &[("pod", "fixture:cell-events", 1, 0.1, "1Mi")],
    );
    apply(
        &store,
        2,
        Command::ApplyBlueprint {
            blueprint: Blueprint {
                apps: vec![app],
                cells: vec![Cell {
                    name: CELL.into(),
                    ..Default::default()
                }],
                ..Default::default()
            },
            expected_revision: None,
            prune: false,
        },
    );
    let generation = store
        .reader()
        .resource(Kind::Pod, Some("cell-events"), "pod")
        .unwrap()
        .unwrap()
        .generation;
    let instance = InstanceId::new("cell-events", "pod", 0);
    apply(
        &store,
        2,
        Command::Allocate {
            instance: instance.clone(),
            machine: recovering,
            generation,
            digest: ImageDigest(format!("sha256:{:064x}", seed + 1)),
        },
    );
    let allocation = store
        .reader()
        .allocations_of_machine(recovering)
        .unwrap()
        .pop()
        .unwrap();
    let drain = Command::DrainCell {
        name: CELL.into(),
        membership_idx: 42,
    };
    apply(&store, 2, drain.clone());
    apply(&store, 3, drain.clone());
    assert!(
        !cell_events(&store, cursor)
            .iter()
            .any(|e| e == event_type::CELL_DRAINED),
        "cell completed drain while it held an allocation"
    );
    assert_eq!(drained(&store), 0);
    apply(
        &store,
        3,
        Command::Release {
            instance: instance.clone(),
            generation,
            confirmed: false,
            allocated_at: None,
        },
    );
    assert!(
        !cell_events(&store, cursor)
            .iter()
            .any(|e| e == event_type::CELL_DRAINED)
    );
    apply(
        &store,
        3,
        Command::Release {
            instance,
            generation,
            confirmed: true,
            allocated_at: Some(allocation.allocated_at),
        },
    );
    apply(&store, 4, drain.clone());
    assert_eq!(drained(&store), 1);
    drop(store);
    let store = StateStore::open(path).unwrap();
    let terminate = |id: &str| Command::Capacity {
        op: CapacityCommand::Terminate {
            id: id.into(),
            autoscaling: "fixture".into(),
            machine: recovering,
            deadline: i64::MAX,
        },
    };
    apply(&store, 4, terminate("terminate-first"));
    apply(&store, 5, terminate("terminate-first"));
    apply(
        &store,
        5,
        Command::Capacity {
            op: CapacityCommand::Fail {
                id: "terminate-first".into(),
                reason: "fixture".into(),
            },
        },
    );
    apply(&store, 6, terminate("terminate-next"));
    assert_eq!(
        drained(&store),
        1,
        "capacity termination repeated the same machine drain"
    );
    assert_eq!(
        cell_events(&store, cursor),
        [
            event_type::CELL_DEGRADED,
            event_type::CELL_RECOVERED,
            event_type::CELL_DRAINED
        ]
    );
    apply(
        &store,
        6,
        change(recovering, None, Some(OperationalState::Active)),
    );
    apply(&store, 6, drain);
    assert_eq!(drained(&store), 2);
    assert_eq!(
        cell_events(&store, cursor),
        [
            event_type::CELL_DEGRADED,
            event_type::CELL_RECOVERED,
            event_type::CELL_DRAINED,
            event_type::CELL_DRAINED
        ]
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn committed_cell_edges_track_the_last_unreachable_member_and_final_allocation() {
    let mut cluster = Cluster::new(58).await;
    for _ in 0..3 {
        cluster.add_node(NodeOpts::default()).await;
    }
    for _ in 0..2 {
        cluster
            .add_node(NodeOpts {
                cell: Some(CELL.into()),
                ..Default::default()
            })
            .await;
    }
    cluster.init(0).await;
    cluster.join(1).await;
    cluster.join(2).await;
    cluster.wait_voters(3).await;
    let leader = cluster.leader().await;
    let raft = cluster.nodes[leader].cluster().raft.as_ref().unwrap();
    raft.propose(
        Command::ActivateCellLifecycle {
            membership_idx: raft.membership_index().unwrap(),
        },
        None,
    )
    .await
    .unwrap()
    .unwrap();
    raft.propose(
        Command::PutResource {
            kind: Kind::Cell,
            app: None,
            name: CELL.into(),
            spec: serde_json::to_value(Cell {
                name: CELL.into(),
                ..Default::default()
            })
            .unwrap(),
            expected_version: None,
            observed_at: None,
        },
        None,
    )
    .await
    .unwrap()
    .unwrap();
    cluster.join(3).await;
    cluster.join(4).await;
    let members = [cluster.nodes[3].id(), cluster.nodes[4].id()];
    let directory = tempfile::tempdir().unwrap();
    let snapshot = directory.path().join("cell-seed.db");
    let leader = cluster.leader().await;
    let conn = rusqlite::Connection::open(cluster.nodes[leader].cfg.state_db()).unwrap();
    conn.busy_timeout(Duration::from_secs(5)).unwrap();
    conn.execute("VACUUM INTO ?1", [snapshot.to_str().unwrap()])
        .unwrap();
    drop(conn);
    cluster.shutdown_all().await;

    for seed in 0..20 {
        check_edges(
            &snapshot,
            &directory.path().join(format!("case-{seed}.db")),
            members[seed % 2],
            members[(seed + 1) % 2],
            seed,
        );
        println!("COR-105 seed={seed} verified overlapping losses and fenced cell drains");
    }
}
