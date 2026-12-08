#![cfg(feature = "integration-faults")]

//! The committed idle clock survives work entirely between samples and a term change.

mod support;

use nabedra_container_apps::{
    state::{CapacityCommand, IdleObservation, RaftApplyEntry, StateStore},
    types::{
        Blueprint, Command, Entry, ImageDigest, InstanceId, Kind, MachineAutoscaling, MachineId,
        Millis, Outcome, event_type,
    },
};
use std::path::Path;
use support::{Cluster, LONG, NodeOpts, wait_for, wait_until};

const POLICY: &str = "idle-check";

fn commit(store: &StateStore, at: Millis, term: u64, command: Command) -> Outcome {
    let index = store.reader().applied() + 1;
    store
        .apply_raft_entries(&[RaftApplyEntry {
            idx: index,
            term,
            membership_idx: None,
            entry: Entry {
                at,
                command,
                idempotency: None,
            },
        }])
        .unwrap()
        .remove(0)
        .unwrap()
}

fn window(path: &Path, machine: MachineId) -> (IdleObservation, Millis) {
    let c = support::db::open(path).unwrap();
    let (version, policy_since): (i64, Millis) = c
        .query_row(
            "SELECT version, since FROM machine_idle_policy WHERE name = ?1",
            [POLICY],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .unwrap();
    let (episode, machine_since): (i64, Millis) = c
        .query_row(
            "SELECT episode, since FROM machine_idle_episode WHERE machine = ?1",
            [machine.to_string()],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .unwrap();
    let observation = IdleObservation {
        autoscaling: POLICY.into(),
        machine,
        policy_version: u64::try_from(version).unwrap(),
        episode: u64::try_from(episode).unwrap(),
    };
    (observation, policy_since.max(machine_since))
}

fn idle(observation: &IdleObservation) -> Command {
    Command::Capacity {
        op: CapacityCommand::ObserveIdle {
            observation: observation.clone(),
        },
    }
}

fn events(store: &StateStore, machine: MachineId) -> usize {
    store
        .reader()
        .events(0, &[event_type::MACHINE_IDLE.into()], 20)
        .unwrap()
        .into_iter()
        .filter(|e| e.data["machine"] == machine.to_string())
        .count()
}

fn exercise(source: &Path, path: &Path, machine: MachineId, seed: u64) {
    std::fs::copy(source, path).unwrap();
    let store = StateStore::open(path).unwrap();
    let (old, start) = window(path, machine);
    let duration = 10_000;
    assert!(matches!(
        commit(&store, start + 999, 1, idle(&old)),
        Outcome::Ignored
    ));
    let slot = 1_000 + (seed as i64 * 433) % 8_000;
    let instance = InstanceId::new("idle-app", "web", 0);
    let scale = |replicas| Command::ScalePod {
        app: "idle-app".into(),
        pod: "web".into(),
        replicas,
        observed_at: None,
    };
    commit(&store, start + slot, 1, scale(1));
    commit(
        &store,
        start + slot,
        1,
        Command::Allocate {
            instance: instance.clone(),
            machine,
            generation: 1,
            digest: ImageDigest(format!("sha256:{}", "a".repeat(64))),
        },
    );
    commit(&store, start + slot + 1, 1, scale(0));
    let release = |confirmed, allocated_at| Command::Release {
        instance: instance.clone(),
        generation: 1,
        confirmed,
        allocated_at,
    };
    let allocated_at = store.reader().allocations_of_machine(machine).unwrap()[0].allocated_at;
    commit(&store, start + slot + 1, 1, release(false, None));
    commit(
        &store,
        start + slot + 2,
        1,
        release(true, Some(allocated_at)),
    );
    assert!(
        store
            .reader()
            .allocations_of_machine(machine)
            .unwrap()
            .is_empty()
    );
    let (current, reset) = window(path, machine);
    assert_ne!(
        old.episode, current.episode,
        "COR-105 workload did not end the previous idle episode"
    );
    assert_eq!(reset, start + slot + 2);
    drop(store);

    let store = StateStore::open(path).unwrap();
    assert!(
        matches!(
            commit(&store, start + duration, 2, idle(&old)),
            Outcome::Ignored
        ),
        "COR-105 stale idle ticket survived an intervening allocation"
    );
    assert!(matches!(
        commit(&store, reset + duration - 1, 2, idle(&current)),
        Outcome::Ignored
    ));
    assert!(matches!(
        commit(&store, reset + duration, 2, idle(&current)),
        Outcome::Done
    ));
    assert!(matches!(
        commit(&store, reset + duration + 1, 3, idle(&current)),
        Outcome::Ignored
    ));
    assert_eq!(
        events(&store, machine),
        1,
        "COR-105 idle episode emitted more than once"
    );
    eprintln!(
        "COR-105 seed={seed} intervening workload reset the ten-second window and survived reopen"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor105_idle_is_a_committed_continuous_episode() {
    let mut cluster = Cluster::new(82).await;
    for _ in 0..5 {
        cluster.add_node(NodeOpts::default()).await;
    }
    cluster.init(0).await;
    for n in 1..5 {
        cluster.join(n).await;
    }
    let voters = cluster.wait_voters(3).await;
    for node in &cluster.nodes {
        cluster.wait_joined(node.id()).await;
    }
    let member = cluster
        .nodes
        .iter()
        .map(|n| n.id())
        .find(|id| !voters.contains(id))
        .unwrap();
    let leader = cluster.leader().await;
    let admin = cluster.admin_of(leader);
    let state_path = cluster.nodes[leader].cfg.state_db();
    wait_for(LONG, "machine idle episode feature activated", || async {
        support::db::rows(
            &state_path,
            "SELECT value FROM state_meta WHERE key = 'machine_idle_episodes'",
        )
        .is_ok_and(|rows| rows == [vec!["1".to_string()]])
    })
    .await;
    admin
        .apply(
            &Blueprint {
                apps: vec![support::app(
                    "idle-app",
                    &[("web", "fixtures/idle:1", 0, 0.1, "16Mi")],
                )],
                autoscaling: vec![MachineAutoscaling {
                    name: POLICY.into(),
                    min_machines: 5,
                    idle_timeout: "10s".into(),
                    ..Default::default()
                }],
                ..Default::default()
            },
            None,
            None,
        )
        .await
        .unwrap();
    let state = cluster.nodes[leader].cluster().group_state().unwrap();
    assert!(
        state
            .resource(Kind::Autoscaling, None, POLICY)
            .unwrap()
            .is_some()
    );
    let rows = state
        .events(0, &[event_type::MACHINE_IDLE.into()], 20)
        .unwrap();
    assert!(
        rows.is_empty(),
        "COR-105 machine became idle before the policy interval"
    );
    let evidence = tempfile::tempdir().unwrap();
    let snapshot = evidence.path().join("idle.db");
    let conn = rusqlite::Connection::open(&state_path).unwrap();
    conn.execute("VACUUM INTO ?1", [snapshot.to_str().unwrap()])
        .unwrap();
    drop(conn);
    for seed in 0..20 {
        exercise(
            &snapshot,
            &evidence.path().join(format!("case-{seed}.db")),
            member,
            seed,
        );
    }
    let emitted = wait_until(
        LONG,
        "COR-105 capacity pass never emitted machine.idle",
        || async {
            let rows = admin.events(0, &[event_type::MACHINE_IDLE]).await.ok()?;
            (rows.len() >= 2).then_some(rows)
        },
    )
    .await;
    assert_eq!(emitted.len(), 2);
    assert!(emitted.iter().all(|event| {
        voters
            .iter()
            .all(|id| event.data["machine"] != id.to_string())
    }));
    assert!(
        emitted
            .iter()
            .any(|event| event.data["machine"] == member.to_string())
    );
    assert_ne!(emitted[0].data["machine"], emitted[1].data["machine"]);
    cluster.shutdown_all().await;
}
