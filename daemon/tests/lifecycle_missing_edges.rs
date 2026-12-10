#![cfg(feature = "integration-faults")]

//! Runtime and committed authority checks for repeated starts of an existing pod container.

mod support;

use nabedra_container_apps::{
    ContainerRuntime, NodeConfig,
    state::{RaftApplyEntry, StateStore},
    types::*,
};
use std::path::Path;
use std::time::Duration;
use support::{Cluster, LONG, NodeOpts, Op, wait_for, wait_until};

async fn three_voters(test_id: u8) -> Cluster {
    let mut cluster = Cluster::new(test_id).await;
    cluster.tweak = Some(|cfg: &mut NodeConfig| {
        cfg.reschedule_delay = Duration::from_secs(30);
    });
    for _ in 0..3 {
        cluster.add_node(NodeOpts::default()).await;
    }
    cluster.init(0).await;
    cluster.join(1).await;
    cluster.join(2).await;
    cluster.wait_voters(3).await;
    cluster
}

fn verify_replay(
    path: &Path,
    owner: MachineId,
    other: MachineId,
    allocation: &PodStartReceipt,
    container: &str,
) {
    let store = StateStore::open(path).unwrap();
    let submit = |machine, term, receipt| {
        store
            .apply_raft_entries(&[RaftApplyEntry {
                idx: store.reader().applied() + 1,
                term,
                membership_idx: None,
                entry: Entry {
                    at: now_ms(),
                    idempotency: None,
                    command: Command::RecordPodRestart {
                        machine,
                        restart: receipt,
                    },
                },
            }])
            .unwrap()
            .remove(0)
            .unwrap()
    };
    for seed in 0..20 {
        let fresh = PodRestartReceipt {
            allocation: allocation.clone(),
            container: ContainerId(container.into()),
            started_at_nanos: (seed + 1) * 1_000_000_000,
        };
        let mut previous = fresh.clone();
        previous.allocation.allocated_at -= 1;
        assert!(matches!(submit(owner, 2, previous), Outcome::Ignored));
        assert!(matches!(submit(other, 2, fresh.clone()), Outcome::Ignored));
        assert!(matches!(submit(owner, 2, fresh.clone()), Outcome::Done));
        assert!(matches!(submit(owner, 3, fresh), Outcome::Ignored));
        eprintln!(
            "COR-103 seed={seed} distinct inspected start accepted once and wrong allocation or worker rejected"
        );
    }
    let count = store
        .reader()
        .events(0, &[event_type::POD_STARTED.into()], 100)
        .unwrap()
        .into_iter()
        .filter(|event| support::pod_event_of(&event.data, &allocation.instance.to_string()))
        .count();
    assert_eq!(count, 22, "each accepted physical start adds one event");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor103_recovers_a_second_start_on_the_same_container_and_allocation() {
    const KEY: &str = "start-occurrence/web/0";
    const PROBE: &[&str] = &["start-occurrence-healthy"];
    let mut cluster = three_voters(80).await;
    wait_for(
        LONG,
        "workers received restart occurrence capability",
        || async {
            cluster.nodes.iter().all(|node| {
                node.cluster().view.current().is_some_and(|view| {
                    view.extra
                        .get("pod_restart_receipts_v1")
                        .and_then(serde_json::Value::as_bool)
                        == Some(true)
                })
            })
        },
    )
    .await;
    let admin = cluster.admin().await;
    let world = cluster.world.clone();
    let mut app = support::app(
        "start-occurrence",
        &[("web", "fixtures/worker:1", 1, 0.1, "16Mi")],
    );
    app.pods[0].liveness = Some(HealthCheck {
        probe: Probe::Exec {
            command: PROBE.iter().map(|value| value.to_string()).collect(),
        },
        interval: "1s".into(),
        timeout: "1s".into(),
        retries: 1,
    });
    admin
        .apply(
            &Blueprint {
                apps: vec![app],
                ..Default::default()
            },
            None,
            None,
        )
        .await
        .unwrap();
    let first = wait_until(
        LONG,
        "first worker boot and one committed start event",
        || async {
            let rows = admin.events(0, &[event_type::POD_STARTED]).await.ok()?;
            if rows
                .iter()
                .filter(|row| support::pod_event_of(&row.data, KEY))
                .count()
                != 1
                || admin
                    .ready_instances("start-occurrence", "web")
                    .await
                    .ok()?
                    .len()
                    != 1
            {
                return None;
            }
            world.running_of(KEY).into_iter().next()
        },
    )
    .await;
    let allocation = first.spec.labels[labels::ALLOCATED_AT].clone();
    let runtime = cluster.nodes[first.machine].rt.clone();
    let id = ContainerId(first.id.clone());
    let first_start = runtime
        .last_start_identity(&id)
        .await
        .unwrap()
        .expect("runtime inspected the exact first start");
    let hold = world.hold_start(&first.spec.name);
    world.set_cmd_exit(PROBE, 1);
    tokio::time::timeout(LONG, hold.reached.notified())
        .await
        .unwrap();
    world.set_cmd_exit(PROBE, 0);
    let second = world.running_of(KEY).into_iter().next().unwrap();
    assert_eq!(second.id, first.id);
    assert_eq!(second.spec.labels[labels::ALLOCATED_AT], allocation);
    assert_eq!(second.generation(), first.generation());
    let second_start = runtime
        .last_start_identity(&id)
        .await
        .unwrap()
        .expect("runtime inspected the exact second start");
    assert!(second_start > first_start);
    eprintln!(
        "COR-103 runtime kept container {id} and changed inspected start {first_start} to {second_start} before returning"
    );
    cluster.kill(first.machine).await;
    hold.release.notify_one();
    cluster.restart(first.machine).await;
    let current = cluster.admin().await;
    wait_for(
        LONG,
        "COR-103 second physical start of the same allocation is absent",
        || async {
            current
                .events(0, &[event_type::POD_STARTED])
                .await
                .is_ok_and(|rows| {
                    rows.iter()
                        .filter(|row| support::pod_event_of(&row.data, KEY))
                        .count()
                        == 2
                })
        },
    )
    .await;
    let starts = world
        .calls()
        .iter()
        .filter(|call| call.op == Op::Start && call.alloc.as_deref() == Some(KEY))
        .count();
    assert_eq!(
        starts, 2,
        "the receiver recorded one event per physical start"
    );
    let installed = world.running_of(KEY).into_iter().next().unwrap();
    assert_eq!(installed.id, first.id);
    assert_eq!(installed.spec.labels[labels::ALLOCATED_AT], allocation);
    eprintln!("COR-103 repeated physical start kept container and allocation after worker restart");
    let leader = cluster.leader().await;
    let dir = tempfile::tempdir().unwrap();
    let snapshot = dir.path().join("start-occurrences.db");
    let source = rusqlite::Connection::open(cluster.nodes[leader].cfg.state_db()).unwrap();
    source
        .execute("VACUUM INTO ?1", [snapshot.to_str().unwrap()])
        .unwrap();
    drop(source);
    verify_replay(
        &snapshot,
        cluster.nodes[first.machine].id(),
        cluster.nodes[(first.machine + 1) % 3].id(),
        &PodStartReceipt {
            instance: KEY.parse().unwrap(),
            generation: first.generation().unwrap(),
            allocated_at: allocation.parse().unwrap(),
        },
        &first.id,
    );
    cluster.shutdown_all().await;
}
