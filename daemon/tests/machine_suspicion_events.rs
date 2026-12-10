#![cfg(feature = "integration-faults")]

mod support;

use nabedra_container_apps::ErrorCode;
use nabedra_container_apps::api::{
    ForwardRequest,
    client::{Client, Endpoint},
    http::peer_tls,
    peer::fixture_legacy_suspicion_peer,
};
use nabedra_container_apps::state::{RaftApplyEntry, StateReader, StateStore};
use nabedra_container_apps::swim::Liveness;
use nabedra_container_apps::types::*;
use std::path::Path;
use std::time::{Duration, Instant};
use support::{Cluster, NodeOpts, wait_until};

const TYPES: &[&str] = &[event_type::MACHINE_SUSPECTED, event_type::MACHINE_LOST];
static FIXTURE: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());

fn events(state: &StateReader, machine: MachineId) -> Vec<Event> {
    events_after(state, machine, 0)
}

fn events_after(state: &StateReader, machine: MachineId, cursor: u64) -> Vec<Event> {
    let cursor = cursor.max(state.event_floor().unwrap().saturating_sub(1));
    state
        .events(
            cursor,
            &TYPES.iter().map(|t| (*t).to_owned()).collect::<Vec<_>>(),
            100,
        )
        .unwrap()
        .into_iter()
        .filter(|event| event.data["machine_id"] == machine.to_string())
        .collect()
}

fn apply(store: &StateStore, term: u64, command: Command) -> Response {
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
}

fn observation(row: &MachineRecord, incarnation: u64, term: u64) -> Command {
    Command::ObserveMachineSuspicion {
        machine: row.id,
        incarnation,
        machine_changed_at: row.changed_at,
        term,
    }
}

async fn wait_for_activation(conn: &rusqlite::Connection) {
    wait_until(
        Duration::from_secs(15),
        "committed suspicion capability",
        || async {
            conn.query_row(
            "SELECT EXISTS(SELECT 1 FROM state_meta WHERE key = 'machine_suspicion' AND value = 1)",
            [],
            |row| row.get::<_, bool>(0),
        ).ok().filter(|active| *active)
        },
    )
    .await;
}

fn check_retained_receipt(snapshot: &Path, path: &Path, machine: MachineId, seed: u64) {
    std::fs::copy(snapshot, path).unwrap();
    let store = StateStore::open(path).unwrap();
    assert!(
        apply(
            &store,
            1,
            Command::SetMachineState {
                id: machine,
                reachable: Some(true),
                state: None,
                joined: None,
                labels: None,
            }
        )
        .is_ok()
    );
    let cursor = events(&store.reader(), machine)
        .last()
        .map_or(0, |event| event.seq);
    let row = store.reader().machine(machine).unwrap().unwrap();
    let incarnation = u64::MAX - 2 * seed - 3;
    let command = observation(&row, incarnation, 1);
    assert!(matches!(
        apply(&store, 2, command.clone()),
        Ok(Outcome::Ignored)
    ));
    assert!(events_after(&store.reader(), machine, cursor).is_empty());
    assert!(matches!(apply(&store, 1, command), Ok(Outcome::Done)));
    assert!(store.reader().machine(machine).unwrap().unwrap().reachable);
    assert_eq!(events_after(&store.reader(), machine, cursor).len(), 1);

    let trim = Command::WebhookProtocol {
        action: WebhookCommand::Trim { cutoff: i64::MAX },
    };
    if apply(&store, 1, trim).is_err() {
        assert!(apply(&store, 1, Command::TrimEvents { before: u64::MAX }).is_ok());
    }
    assert!(events(&store.reader(), machine).is_empty());
    drop(store);

    let store = StateStore::open(path).unwrap();
    let duplicate = apply(&store, 2, observation(&row, incarnation, 2));
    assert!(
        matches!(duplicate, Ok(Outcome::Ignored)),
        "replayed suspicion after trim and restart"
    );
    assert!(matches!(
        apply(&store, 2, observation(&row, incarnation - 1, 2)),
        Ok(Outcome::Ignored)
    ));
    assert!(events(&store.reader(), machine).is_empty());
    assert!(matches!(
        apply(&store, 2, observation(&row, incarnation + 1, 2)),
        Ok(Outcome::Done)
    ));
    let committed = events(&store.reader(), machine);
    // v2.md §12.2: `machine.suspected` carries `machine_id` only (the incarnation is not part
    // of the payload any more); exactly one event per accepted observation.
    assert_eq!(committed.len(), 1);
    assert_eq!(
        committed[0].data,
        serde_json::json!({"machine_id": machine.to_string()})
    );
    assert!(matches!(
        apply(
            &store,
            2,
            Command::SetMachineState {
                id: machine,
                state: Some(OperationalState::Cordoned),
                reachable: None,
                joined: None,
                labels: None,
            }
        ),
        Ok(Outcome::Done)
    ));
    assert_eq!(
        apply(&store, 2, observation(&row, incarnation + 2, 2))
            .unwrap_err()
            .code,
        ErrorCode::Conflict
    );
    assert_eq!(events(&store.reader(), machine).len(), 1);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn committed_suspicion_is_fenced_and_survives_retention() {
    let _fixture = FIXTURE.lock().await;
    let mut cluster = Cluster::new(47).await;
    for _ in 0..3 {
        cluster.add_node(NodeOpts::default()).await;
    }
    fixture_legacy_suspicion_peer(Some(cluster.nodes[1].advertise()));
    cluster.init(0).await;
    cluster.join(1).await;
    cluster.join(2).await;
    cluster.wait_voters(3).await;
    let leader = cluster.leader().await;
    let legacy = (0..3).find(|node| *node != leader).unwrap();
    fixture_legacy_suspicion_peer(Some(cluster.nodes[legacy].advertise()));
    let raft = cluster.nodes[leader].cluster().raft.as_ref().unwrap();
    let command = Command::ActivateMachineSuspicion {
        membership_idx: raft.membership_index().unwrap(),
    };
    let error = raft.propose(command.clone(), None).await.unwrap_err();
    assert_eq!(error.code, ErrorCode::Unavailable);
    assert!(error.message.contains("x-nca-machine-suspicion"));
    let directory = tempfile::tempdir().unwrap();
    let previous = directory.path().join("pre-suspicion.db");
    let snapshot = directory.path().join("active-suspicion.db");
    let conn = rusqlite::Connection::open(cluster.nodes[leader].cfg.state_db()).unwrap();
    conn.busy_timeout(Duration::from_secs(5)).unwrap();
    conn.execute("VACUUM INTO ?1", [previous.to_str().unwrap()])
        .unwrap();
    fixture_legacy_suspicion_peer(None);
    wait_for_activation(&conn).await;
    conn.execute("VACUUM INTO ?1", [snapshot.to_str().unwrap()])
        .unwrap();
    drop(conn);
    let receiver = directory.path().join("active-restore.db");
    std::fs::copy(&snapshot, &receiver).unwrap();
    let store = StateStore::open(&receiver).unwrap();
    assert!(
        store
            .install(&previous)
            .unwrap_err()
            .message
            .contains("machine suspicion protocol")
    );
    drop(store);
    let members: Vec<_> = cluster.nodes.iter().map(|node| node.id()).collect();
    cluster.shutdown_all().await;

    for seed in 0..20 {
        let machine = members[seed as usize % members.len()];
        check_retained_receipt(
            &snapshot,
            &directory.path().join(format!("case-{seed}.db")),
            machine,
            seed,
        );
        println!("COR-105 seed={seed} checked stale admission and retention replay");
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn leader_commits_real_swim_suspicion_without_early_loss() {
    let _fixture = FIXTURE.lock().await;
    let mut cluster = Cluster::new(48).await;
    for _ in 0..5 {
        cluster.add_node(NodeOpts::default()).await;
    }
    // Let join traffic settle before activating replicated suspicion observations.
    fixture_legacy_suspicion_peer(Some(cluster.nodes[1].advertise()));
    cluster.init(0).await;
    for node in 1..5 {
        cluster.join(node).await;
    }
    let voters = cluster.wait_voters(3).await;
    let leader = cluster.leader().await;
    let target = (0..5)
        .find(|node| !voters.contains(&cluster.nodes[*node].id()))
        .unwrap();
    let machine = cluster.nodes[target].id();
    let leader_cluster = cluster.nodes[leader].cluster();
    let addr = cluster.nodes[leader].advertise();
    let (tls, _) = peer_tls(cluster.nodes[target].cluster(), addr).unwrap();
    let peer = Client {
        endpoint: Endpoint::Tls {
            addr,
            server_name: addr.ip().to_string(),
        },
        token: None,
        tls: Some(tls),
        bind: Some(cluster.nodes[target].listen().ip()),
    };
    let state = leader_cluster.state.as_ref().unwrap();
    let row = state.machine(machine).unwrap().unwrap();
    for command in [
        observation(&row, 1, 0),
        Command::AppendEvent {
            event_type: event_type::MACHINE_SUSPECTED.into(),
            data: serde_json::json!({"machine_id": machine.to_string()}),
        },
    ] {
        let body = serde_json::to_value(ForwardRequest {
            command,
            idempotency: None,
        })
        .unwrap();
        let error = peer
            .request::<serde_json::Value>("POST", "/peer/v1/propose", Some(&body), &[])
            .await
            .expect_err("reserved leader command was allowed from an enrolled peer");
        assert_eq!(error.code, ErrorCode::Forbidden);
    }
    fixture_legacy_suspicion_peer(None);
    let activation_db = rusqlite::Connection::open(cluster.nodes[leader].cfg.state_db()).unwrap();
    activation_db.busy_timeout(Duration::from_secs(5)).unwrap();
    wait_for_activation(&activation_db).await;
    drop(activation_db);
    wait_until(
        Duration::from_secs(8),
        "joined reachable partition target",
        || async {
            let current = state.machine(machine).ok()??;
            (current.joined
                && current.reachable
                && leader_cluster.swim.liveness(machine) == Some(Liveness::Alive))
            .then_some(())
        },
    )
    .await;
    let historical = events(state, machine);
    // 1.0.0 also asserted here that the candidate's current SWIM incarnation had not been
    // observed yet; `machine.suspected` no longer carries the incarnation (v2.md §12.2), so
    // the precondition cannot be read from the event stream. Only events after `cursor` are
    // judged below.
    let cursor = historical.last().map_or(0, |event| event.seq);

    let partitioned = Instant::now();
    cluster.partition(target);
    let suspected = wait_until(
        Duration::from_secs(8),
        "missing committed SWIM suspicion",
        || async {
            events_after(state, machine, cursor)
                .into_iter()
                .find(|event| event.event_type == event_type::MACHINE_SUSPECTED)
        },
    )
    .await;
    println!(
        "COR-105 real SWIM partition to committed suspicion {} ms",
        partitioned.elapsed().as_millis()
    );
    let lost = wait_until(
        Duration::from_secs(20),
        "separate committed unreachable edge",
        || async {
            events_after(state, machine, cursor)
                .into_iter()
                .find(|event| event.event_type == event_type::MACHINE_LOST)
        },
    )
    .await;
    assert!(
        lost.seq > suspected.seq,
        "loss was recorded before suspicion"
    );
    assert_eq!(events_after(state, machine, cursor).len(), 2);
    cluster.shutdown_all().await;
}
