#![cfg(feature = "integration-faults")]

mod support;

use nabedra_container_apps::state::{RaftApplyEntry, StateStore};
use nabedra_container_apps::types::*;
use std::path::Path;
use std::time::Duration;
use support::{Cluster, NodeOpts, wait_until};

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

fn assert_job_run_finality(snapshot: &Path, path: &Path, seed: usize) {
    std::fs::copy(snapshot, path).unwrap();
    let store = StateStore::open(path).unwrap();
    let run = JobRunId(format!("retry-{seed}"));
    let attempt = |attempt, state| Command::RecordJobAttempt {
        app: "start-receipt".into(),
        job: "retry".into(),
        run: run.clone(),
        attempt,
        state,
        machine: None,
        cron: None,
    };
    apply(&store, 1, attempt(1, JobRunState::Running));
    apply(&store, 1, attempt(1, JobRunState::Failed));
    assert!(matches!(
        apply(&store, 2, attempt(1, JobRunState::Failed)),
        Outcome::Ignored
    ));
    apply(&store, 2, attempt(2, JobRunState::Running));
    let terminal = if seed % 2 == 0 {
        JobRunState::Succeeded
    } else {
        JobRunState::Failed
    };
    apply(&store, 3, attempt(2, terminal));
    assert!(matches!(
        apply(&store, 4, attempt(2, terminal)),
        Outcome::Ignored
    ));
    let events: Vec<_> = store
        .reader()
        .events(0, &[], 200)
        .unwrap()
        .into_iter()
        .filter(|e| e.data["run"] == run.0)
        .map(|e| e.event_type)
        .collect();
    let final_event = if terminal == JobRunState::Succeeded {
        event_type::JOB_COMPLETED
    } else {
        event_type::JOB_FAILED
    };
    assert_eq!(
        events,
        [
            event_type::JOB_STARTED,
            event_type::JOB_STARTED,
            final_event
        ],
        "job terminal event was emitted before the run ended"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn worker_receipt_precedes_ready_and_job_retry_has_one_final_event() {
    let mut cluster = Cluster::new(77).await;
    for _ in 0..3 {
        cluster.add_node(NodeOpts::default()).await;
    }
    cluster.init(0).await;
    cluster.join(1).await;
    cluster.join(2).await;
    cluster.wait_voters(3).await;
    wait_until(
        Duration::from_secs(20),
        "workers received the activated receipt view",
        || async {
            cluster
                .nodes
                .iter()
                .all(|node| {
                    node.cluster().view.current().is_some_and(|view| {
                        view.extra
                            .get("worker_receipts_v1")
                            .and_then(serde_json::Value::as_bool)
                            == Some(true)
                    })
                })
                .then_some(())
        },
    )
    .await;
    let admin = cluster.admin().await;
    let mut app = support::app("start-receipt", &[("pod", "fixture:image", 1, 0.1, "1Mi")]);
    app.jobs.push(Job {
        name: "retry".into(),
        image: "fixture:job".into(),
        retries: 1,
        ..Job::default()
    });
    let hold = cluster.world.hold_create("nca-start-receipt-pod-0-");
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
    tokio::time::timeout(Duration::from_secs(15), hold.reached.notified())
        .await
        .unwrap();
    let types = [
        event_type::POD_SCHEDULED,
        event_type::POD_STARTED,
        event_type::POD_READY,
    ];
    let held = admin.events(0, &types).await.unwrap();
    let observed: Vec<_> = held
        .into_iter()
        .filter(|e| support::pod_event_of(&e.data, "start-receipt/pod/0"))
        .map(|e| e.event_type)
        .collect();
    assert_eq!(
        observed,
        [event_type::POD_SCHEDULED],
        "container creation alone emitted pod.started"
    );
    hold.release.notify_one();
    let events = wait_until(
        Duration::from_secs(20),
        "pod.started before its matching Ready",
        || async {
            let current: Vec<_> = admin
                .events(0, &types)
                .await
                .ok()?
                .into_iter()
                .filter(|event| support::pod_event_of(&event.data, "start-receipt/pod/0"))
                .map(|event| event.event_type)
                .collect();
            current
                .iter()
                .any(|e| e == event_type::POD_READY)
                .then_some(current)
        },
    )
    .await;
    assert_eq!(
        events,
        [
            event_type::POD_SCHEDULED,
            event_type::POD_STARTED,
            event_type::POD_READY
        ],
        "pod.started does not follow actual start before Ready"
    );
    let directory = tempfile::tempdir().unwrap();
    let snapshot = directory.path().join("worker-seed.db");
    let leader = cluster.leader().await;
    let conn = rusqlite::Connection::open(cluster.nodes[leader].cfg.state_db()).unwrap();
    conn.busy_timeout(Duration::from_secs(5)).unwrap();
    conn.execute("VACUUM INTO ?1", [snapshot.to_str().unwrap()])
        .unwrap();
    drop(conn);
    cluster.shutdown_all().await;
    for seed in 0..20 {
        assert_job_run_finality(
            &snapshot,
            &directory.path().join(format!("case-{seed}.db")),
            seed,
        );
        println!("COR-104 seed={seed} verified two start events and one final job event");
    }
}
