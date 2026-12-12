mod support;

use nabedra_container_apps::types::{Event, event_type};
use nabedra_container_apps::{Lifecycle, Node, events};
use std::time::Duration;
use support::{Cluster, LONG, NodeOpts, db, wait_for};

fn local_events(cluster: &Cluster, idx: usize) -> Vec<Event> {
    let c = db::open(&cluster.nodes[idx].cfg.local_db()).unwrap();
    let mut statement = c
        .prepare("SELECT seq, type, ts, data FROM local_event ORDER BY seq")
        .unwrap();
    statement
        .query_map([], |row| {
            let data: String = row.get(3)?;
            Ok(Event {
                seq: row.get::<_, i64>(0)? as u64,
                event_type: row.get(1)?,
                ts: row.get(2)?,
                data: serde_json::from_str(&data).unwrap(),
            })
        })
        .unwrap()
        .map(Result::unwrap)
        .collect()
}

fn kinds(events: &[Event]) -> Vec<&str> {
    events
        .iter()
        .map(|event| event.event_type.as_str())
        .collect()
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn daemon_lifecycle_is_local_ordered_and_durable() {
    use event_type::{DAEMON_FAILED, DAEMON_READY, DAEMON_STARTED, DAEMON_STOPPING};
    let mut cluster = Cluster::new(62).await;
    for _ in 0..3 {
        cluster.add_node(NodeOpts::default()).await;
    }
    cluster.init(0).await;
    for node in 1..3 {
        cluster.join(node).await;
    }
    cluster.wait_voters(3).await;
    let leader = cluster.leader().await;
    let member = (0..3).find(|node| *node != leader).unwrap();
    let initial = local_events(&cluster, member);
    assert!(kinds(&initial).ends_with(&[DAEMON_STARTED, DAEMON_READY]));
    let baseline = initial.last().unwrap().seq;

    cluster.kill(member).await;
    cluster.kill(member).await;
    assert_eq!(
        kinds(&local_events(&cluster, member)[initial.len()..]),
        [DAEMON_STOPPING]
    );
    cluster.start(member).await;
    cluster.wait_serving(member).await;
    let current_leader = cluster.leader().await;
    assert_ne!(member, current_leader);
    let raft = cluster.nodes[current_leader]
        .cluster()
        .raft
        .as_ref()
        .unwrap();
    // Break the next real state-machine apply on this disposable follower. The other
    // two voters keep quorum and the fatal watcher observes the core's actual exit.
    let db = rusqlite::Connection::open(cluster.nodes[member].cfg.state_db()).unwrap();
    db.busy_timeout(Duration::from_secs(5)).unwrap();
    db.execute("DROP TABLE applied", []).unwrap();
    drop(db);
    raft.propose(
        events::event(event_type::POD_READY, serde_json::Value::Null),
        None,
    )
    .await
    .unwrap()
    .unwrap();
    let node = cluster.nodes[member].node.as_mut().unwrap();
    assert_eq!(
        tokio::time::timeout(LONG, node.wait_lifecycle())
            .await
            .unwrap(),
        Lifecycle::Failed
    );
    cluster.kill(member).await;
    let recorded = local_events(&cluster, member);
    assert_eq!(
        kinds(&recorded[initial.len()..]),
        [DAEMON_STOPPING, DAEMON_STARTED, DAEMON_READY, DAEMON_FAILED]
    );
    assert_eq!(
        recorded[initial.len()..]
            .iter()
            .map(|e| e.seq)
            .collect::<Vec<_>>(),
        (baseline + 1..=baseline + 4).collect::<Vec<_>>()
    );
    for event in &recorded[initial.len()..] {
        assert_eq!(
            event.data["machine"],
            cluster.nodes[member].id().to_string()
        );
    }
    for other in (0..3).filter(|idx| *idx != member) {
        assert!(!kinds(&local_events(&cluster, other)).contains(&DAEMON_FAILED));
    }
    assert!(
        cluster
            .admin()
            .await
            .events(0, &["daemon.*"])
            .await
            .unwrap()
            .is_empty()
    );
    println!(
        "COR-105 daemon {:?} seq {}..={}",
        kinds(&recorded[initial.len()..]),
        baseline + 1,
        baseline + 4
    );
    cluster.shutdown_all().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn daemon_start_failure_and_trim_preserve_the_local_watermark() {
    use event_type::{DAEMON_FAILED, DAEMON_READY, DAEMON_STARTED, DAEMON_STOPPING};
    let mut cluster = Cluster::new(63).await;
    cluster.add_node(NodeOpts::default()).await;
    let cfg = &cluster.nodes[0].cfg;
    let local = nabedra_container_apps::local::LocalHandle::open(&cfg.local_db()).unwrap();
    // The data directory is a 1.1.0 one (it carries the format mark), so the start gets past
    // the format check and fails on the machine id this test means to be invalid.
    local
        .put(nabedra_container_apps::cluster::keys::DATA_FORMAT, b"2")
        .unwrap();
    local.put("machine_id", b"fixture-invalid-id").unwrap();
    let node = &cluster.nodes[0];
    let result = Node::start(
        node.cfg.clone(),
        node.rt.clone(),
        node.net.clone(),
        node.proxy.clone(),
    )
    .await;
    assert!(result.is_err());
    let failed = local_events(&cluster, 0);
    assert_eq!(kinds(&failed), [DAEMON_STARTED, DAEMON_FAILED]);
    assert!(
        failed
            .iter()
            .all(|e| e.data == serde_json::json!({"machine": null}))
    );
    local
        .conn
        .lock()
        .unwrap()
        .execute("DELETE FROM identity WHERE key = 'machine_id'", [])
        .unwrap();
    drop(local);

    cluster.start(0).await;
    cluster.kill(0).await;
    let before_trim = local_events(&cluster, 0);
    assert!(kinds(&before_trim).ends_with(&[DAEMON_STARTED, DAEMON_READY, DAEMON_STOPPING]));
    let high = before_trim.last().unwrap().seq;
    cluster.nodes[0].cfg.event_retention = Duration::ZERO;
    cluster.nodes[0].cfg.housekeeping_interval = Duration::from_millis(25);
    cluster.start(0).await;
    wait_for(
        LONG,
        "only the newest local event survives trim",
        || async {
            let rows = local_events(&cluster, 0);
            rows.len() == 1 && rows[0].seq == high + 2 && rows[0].event_type == DAEMON_READY
        },
    )
    .await;
    cluster.kill(0).await;
    let final_rows = local_events(&cluster, 0);
    assert_eq!(final_rows.last().unwrap().seq, high + 3);
    assert_eq!(final_rows.last().unwrap().event_type, DAEMON_STOPPING);
    println!(
        "COR-105 startup failure and trim/restart retained local sequence {high} through {}",
        high + 3
    );
    cluster.shutdown_all().await;
}
