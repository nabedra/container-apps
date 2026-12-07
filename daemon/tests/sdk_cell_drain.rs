#![cfg(feature = "integration-faults")]

mod support;

use nabedra_container_apps::ErrorCode;
use nabedra_container_apps::api::peer::fixture_legacy_cell_peer;
use nabedra_container_apps::state::StateStore;
use nabedra_container_apps::types::{Command, OperationalState, Outcome, event_type};
use serde_json::json;
use support::{Cluster, NodeOpts};

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cell_drain_fences_legacy_members_and_survives_snapshot_restore() {
    let mut cluster = Cluster::new(67).await;
    cluster.add_node(NodeOpts::default()).await;
    let target = NodeOpts {
        cell: Some("service".into()),
        ..Default::default()
    };
    cluster.add_node(target.clone()).await;
    cluster.add_node(target.clone()).await;
    fixture_legacy_cell_peer(Some(cluster.nodes[1].advertise()));
    cluster.init(0).await;
    let admin = cluster.admin().await;
    admin
        .post("/v1/cells", json!({"name":"service"}))
        .await
        .unwrap();
    let first = cluster.join(1).await;
    let second = cluster.join(2).await;
    cluster.wait_voters(3).await;
    let leader = cluster.leader().await;
    let legacy = (0..3).find(|index| *index != leader).unwrap();
    fixture_legacy_cell_peer(Some(cluster.nodes[legacy].advertise()));
    let admin = cluster.nodes[leader].admin();
    let directory = tempfile::tempdir().unwrap();
    let old_snapshot = directory.path().join("pre-drain.db");
    let database = rusqlite::Connection::open(cluster.nodes[leader].cfg.state_db()).unwrap();
    database
        .busy_timeout(std::time::Duration::from_secs(5))
        .unwrap();
    database
        .execute("VACUUM INTO ?1", [old_snapshot.to_str().unwrap()])
        .unwrap();

    let error = admin
        .post("/v1/cells/service:drain", json!({}))
        .await
        .unwrap_err();
    assert_eq!(error.code, ErrorCode::Unavailable);
    assert!(error.message.contains("x-nca-cell-drain"));
    for id in [first, second] {
        assert_eq!(
            admin.machine(id).await.unwrap().state,
            OperationalState::Active
        );
    }
    let stored: i64 = database
        .query_row("SELECT COUNT(*) FROM cell_drain", [], |row| row.get(0))
        .unwrap();
    assert_eq!(stored, 0);
    let raft = cluster.nodes[leader].cluster().raft.as_ref().unwrap();
    let new_config = raft.membership_index().unwrap();
    let stale = raft
        .propose(
            Command::DrainCell {
                name: "service".into(),
                membership_idx: new_config + 1,
            },
            None,
        )
        .await
        .unwrap_err();
    assert_eq!(stale.code, ErrorCode::Conflict);
    fixture_legacy_cell_peer(None);
    admin
        .post("/v1/cells/service:drain", json!({}))
        .await
        .unwrap();
    admin
        .post("/v1/cells/service:drain", json!({}))
        .await
        .unwrap();
    for id in [first, second] {
        assert_eq!(
            admin.machine(id).await.unwrap().state,
            OperationalState::Draining
        );
    }
    let started: i64 = database
        .query_row(
            "SELECT started_at FROM cell_drain WHERE cell = 'service' AND completed_at IS NOT NULL",
            [],
            |row| row.get(0),
        )
        .unwrap();
    assert_eq!(
        admin
            .events(0, &[event_type::CELL_DRAINED])
            .await
            .unwrap()
            .len(),
        1
    );
    let snapshot = directory.path().join("post-drain.db");
    database
        .execute("VACUUM INTO ?1", [snapshot.to_str().unwrap()])
        .unwrap();
    let restored = StateStore::open(&directory.path().join("restored.db")).unwrap();
    restored.install(&snapshot).unwrap();
    assert!(
        restored
            .install(&old_snapshot)
            .unwrap_err()
            .message
            .contains("cell drain protocol")
    );

    let admitted = cluster.add_node(target).await;
    let third = cluster.join(admitted).await;
    assert_eq!(
        admin.machine(third).await.unwrap().state,
        OperationalState::Draining
    );
    admin
        .machine_action(first, "uncordon", json!({}))
        .await
        .unwrap();
    assert_eq!(
        admin.machine(first).await.unwrap().state,
        OperationalState::Active
    );
    assert_eq!(
        admin.machine(second).await.unwrap().state,
        OperationalState::Draining
    );

    let reopened = admin
        .post("/v1/cells/service:drain", json!({}))
        .await
        .unwrap();
    assert_eq!(reopened, serde_json::to_value(Outcome::Done).unwrap());
    let next: i64 = database
        .query_row(
            "SELECT started_at FROM cell_drain WHERE cell = 'service'",
            [],
            |row| row.get(0),
        )
        .unwrap();
    assert!(next > started);
    assert_eq!(
        admin
            .events(0, &[event_type::CELL_DRAINED])
            .await
            .unwrap()
            .len(),
        2
    );
    println!(
        "PYCOR-012 legacy peer rejected, 3 cell machines drained, restore guard and explicit recovery passed"
    );
    cluster.shutdown_all().await;
}
