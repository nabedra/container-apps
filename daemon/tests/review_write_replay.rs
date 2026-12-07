//! Hosted write replay contracts through separate TLS ingress points.

mod support;

use nabedra_container_apps::{
    ErrorCode,
    types::{App, Blueprint, Cron, Job},
};
use serde_json::{Value, json};
use std::time::Duration;
use support::*;

async fn cluster(test_id: u8) -> Cluster {
    let mut cluster = Cluster::new(test_id).await;
    for _ in 0..3 {
        cluster.add_node(NodeOpts::default()).await;
    }
    cluster.init(0).await;
    for index in 1..3 {
        cluster.join(index).await;
    }
    cluster.wait_voters(3).await;
    cluster
}

async fn keyed(
    admin: &Admin,
    method: &str,
    path: &str,
    body: Option<Value>,
    key: &str,
) -> nabedra_container_apps::Result<Value> {
    admin
        .call(method, path, body, &[("Idempotency-Key", key)])
        .await
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn idm004_job_and_manual_cron_replay_return_the_committed_run() {
    const JOBS: &str = "/v1/apps/job-replay/jobs";
    const CRON: &str = "/v1/apps/job-replay/crons/manual";
    const RUN_CRON: &str = "/v1/apps/job-replay/crons/manual:run";
    let mut cluster = cluster(53).await;
    let world = cluster.world.clone();
    world.exit_after("fixtures/job-replay", 0, Duration::from_millis(100));
    let leader = cluster.leader().await;
    let admin = cluster.admin_of(leader);
    let follower = cluster.admin_of((leader + 1) % 3);
    let job = Job {
        name: "work".into(),
        image: "fixtures/job-replay:1".into(),
        ..Default::default()
    };
    let spare = Job {
        name: "spare".into(),
        ..job.clone()
    };
    let mut cron = Cron {
        name: "manual".into(),
        schedule: "0 0 1 1 *".into(),
        job: job.name.clone(),
        ..Default::default()
    };
    admin
        .apply(
            &Blueprint {
                apps: vec![App {
                    name: "job-replay".into(),
                    jobs: vec![job.clone(), spare.clone()],
                    crons: vec![cron.clone()],
                    ..Default::default()
                }],
                ..Default::default()
            },
            None,
            None,
        )
        .await
        .unwrap();
    let job_body = serde_json::to_value(&job).unwrap();
    let (a, b) = tokio::join!(
        keyed(&admin, "POST", JOBS, Some(job_body.clone()), "review-job"),
        keyed(
            &follower,
            "POST",
            JOBS,
            Some(job_body.clone()),
            "review-job"
        ),
    );
    let original = a.expect("IDM-004 duplicate job did not replay its result");
    let duplicate = b.expect("IDM-004 duplicate job did not replay its result");
    assert_eq!(
        original, duplicate,
        "IDM-004 duplicate returned a different run"
    );
    let job_run = original["id"].as_str().unwrap();

    let error = keyed(
        &follower,
        "POST",
        JOBS,
        Some(serde_json::to_value(spare).unwrap()),
        "review-job",
    )
    .await
    .unwrap_err();
    assert_eq!(error.code, ErrorCode::Conflict);
    let error = keyed(&admin, "POST", RUN_CRON, None, "review-job")
        .await
        .unwrap_err();
    assert_eq!(error.code, ErrorCode::Conflict);
    let manual = keyed(&admin, "POST", RUN_CRON, None, "review-cron")
        .await
        .unwrap();
    let cron_run = manual["id"].as_str().unwrap();
    assert_ne!(job_run, cron_run);

    let state = cluster.nodes[leader].cfg.state_db();
    wait_until(LONG, "both original runs succeed", || async {
        let rows = db::rows(&state, "SELECT id, state FROM job_run ORDER BY id").unwrap();
        (rows.len() == 2 && rows.iter().all(|row| row[1] == "'succeeded'")).then_some(())
    })
    .await;
    let starts = || {
        world
            .calls()
            .iter()
            .filter(|call| call.op == Op::Start)
            .count()
    };
    assert_eq!(starts(), 2);

    // The stored cron response also keeps the original job name after edits.
    cron.job = "spare".into();
    admin
        .put(CRON, serde_json::to_value(cron).unwrap())
        .await
        .unwrap();
    cluster.kill(leader).await;
    let new_leader = cluster.leader().await;
    assert_ne!(leader, new_leader);
    cluster.restart(leader).await;

    for ingress in [new_leader, leader, (new_leader + 1) % 3] {
        let endpoint = cluster.admin_of(ingress);
        assert_eq!(
            original,
            keyed(
                &endpoint,
                "POST",
                JOBS,
                Some(job_body.clone()),
                "review-job"
            )
            .await
            .expect("IDM-004 duplicate job did not replay its result")
        );
        assert_eq!(
            manual,
            keyed(&endpoint, "POST", RUN_CRON, None, "review-cron")
                .await
                .expect("IDM-004 duplicate cron did not replay its result")
        );
        for id in [job_run, cron_run] {
            let run = endpoint.get(&format!("{JOBS}/{id}")).await.unwrap();
            assert_eq!(run["id"], id);
            assert_eq!(run["state"], "succeeded");
        }
    }
    assert_eq!(starts(), 2);
    let db = cluster.nodes[new_leader].cfg.state_db();
    assert_eq!(db::rows(&db, "SELECT id FROM job_run").unwrap().len(), 2);
    eprintln!("IDM-004 two retained IDs, two terminal runs and two starts through failover");
    cluster.shutdown_all().await;
}

fn write_state(cluster: &Cluster, leader: usize) -> [Vec<Vec<String>>; 4] {
    let state = cluster.nodes[leader].cfg.state_db();
    [
        db::rows(&state, "SELECT * FROM revision ORDER BY rowid").unwrap(),
        db::rows(&state, "SELECT * FROM resource ORDER BY kind, app, name").unwrap(),
        db::rows(&state, "SELECT * FROM allocation ORDER BY rowid").unwrap(),
        db::rows(&state, "SELECT COUNT(*) FROM event").unwrap(),
    ]
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn idm005_key_reuse_conflicts_and_first_response_survives() {
    const APPLY: &str = "/v1/blueprint";
    let mut cluster = cluster(54).await;
    let leader = cluster.leader().await;
    for seed in 0..30 {
        let mut rng = Rng::new(seed);
        let ingress = (leader + 1 + rng.below(2) as usize) % 3;
        let first = cluster.admin_of(leader);
        let other = cluster.admin_of(ingress);
        let mut bp = Blueprint {
            apps: vec![app(
                "key-review",
                &[("web", "fixtures/key:1", 0, 0.1, "16Mi")],
            )],
            ..Default::default()
        };
        bp.apps[0].pods[0].image = format!("fixtures/key:{}", seed * 4 + 1);
        let a = serde_json::to_value(&bp).unwrap();
        bp.apps[0].pods[0].image = format!("fixtures/key:{}", seed * 4 + 2);
        let b = serde_json::to_value(&bp).unwrap();
        let key = format!("review-key-{seed}");
        let initial = keyed(&first, "PUT", APPLY, Some(a.clone()), &key)
            .await
            .unwrap();
        let committed = write_state(&cluster, leader);
        for (verb, path, body) in [
            ("PUT", APPLY, Some(b.clone())),
            (
                "POST",
                "/v1/apps/key-review/pods/web:scale",
                Some(json!({"replicas": 1})),
            ),
            ("DELETE", "/v1/apps/key-review/pods/web", None),
        ] {
            let error = keyed(&other, verb, path, body, &key)
                .await
                .expect_err("IDM-005 reused key accepted a different request");
            assert_eq!(error.code, ErrorCode::Conflict);
            assert!(error.message.contains("different request"), "{error}");
            assert_eq!(write_state(&cluster, leader), committed);
        }
        let replay = keyed(&other, "PUT", APPLY, Some(a.clone()), &key)
            .await
            .unwrap();
        assert_eq!(replay, initial);

        bp.apps[0].pods[0].image = format!("fixtures/key:{}", seed * 4 + 3);
        let c = serde_json::to_value(&bp).unwrap();
        let race = format!("review-race-{seed}");
        let (left, right) = tokio::join!(
            keyed(&first, "PUT", APPLY, Some(b.clone()), &race),
            keyed(&other, "PUT", APPLY, Some(c.clone()), &race),
        );
        let (winner, original) = match (left, right) {
            (Ok(response), Err(error)) => (b, (response, error)),
            (Err(error), Ok(response)) => (c, (response, error)),
            other => panic!("IDM-005 expected one winner and one conflict: {other:?}"),
        };
        assert_eq!(original.1.code, ErrorCode::Conflict);
        assert!(original.1.message.contains("different request"));
        assert_eq!(
            keyed(&other, "PUT", APPLY, Some(winner), &race)
                .await
                .unwrap(),
            original.0
        );
        eprintln!("IDM-005 seed={seed} leader={leader} other={ingress} conflicts=4");
    }
    cluster.shutdown_all().await;
}
