//! Hosted API and committed job attempts with a simulated leader decision clock.

mod support;

use nabedra_container_apps::{
    jobs::job_pass,
    types::{App, Blueprint, Command, Cron, Job, JobRunState},
};
use serde_json::{Value, json};
use std::time::Duration;
use support::*;

const JOBS: &str = "/v1/apps/job-clock/jobs";

async fn run_state(admin: &Admin, id: &str, state: &str) -> Value {
    let path = format!("{JOBS}/{id}");
    wait_until(SHORT, state, || async {
        let run = admin.get(&path).await.ok()?;
        (run["state"] == state).then_some(run)
    })
    .await
}

fn runtime_calls(world: &FakeWorld, id: &str, op: Op) -> usize {
    world
        .calls()
        .iter()
        .filter(|call| call.op == op && call.alloc.as_ref().is_some_and(|alloc| alloc.contains(id)))
        .count()
}

fn decision_at(cluster: &Cluster, leader: usize, id: &str, delta_ms: i64) -> Vec<Command> {
    let state = cluster.nodes[leader].cluster().group_state().unwrap();
    let snapshot = state.snapshot().unwrap();
    let Some(active) = snapshot.active_runs.iter().find(|run| run.run.0 == id) else {
        return Vec::new();
    };
    let time = active
        .started_at
        .expect("run has a committed attempt start");
    job_pass(&snapshot, time + delta_ms)
        .into_iter()
        .filter(|command| matches!(command, Command::RecordJobAttempt { run, .. } if run.0 == id))
        .collect()
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn job_attempt_timeout_zero_retry_unlimited_and_cancel() {
    let mut cluster = Cluster::new(57).await;
    for _ in 0..3 {
        cluster.add_node(NodeOpts::default()).await;
    }
    cluster.init(0).await;
    for node in 1..3 {
        cluster.join(node).await;
    }
    cluster.wait_voters(3).await;
    let leader = cluster.leader().await;
    let admin = cluster.admin_of(leader);
    let world = cluster.world.clone();
    world.exit_after("fixtures/zero:", 1, Duration::from_millis(100));
    for seed in 0..20 {
        let endless_image = format!("fixtures/unlimited-{seed}:1");
        let timed = Job {
            name: "timed".into(),
            image: "fixtures/timed:1".into(),
            timeout: Some("5s".into()),
            ..Default::default()
        };
        let zero = Job {
            name: "zero".into(),
            image: "fixtures/zero:1".into(),
            ..Default::default()
        };
        let default = Job {
            name: "default".into(),
            ..zero.clone()
        };
        let mut crons = Vec::new();
        for job in [&zero, &default, &timed] {
            crons.push(Cron {
                name: job.name.clone(),
                job: job.name.clone(),
                schedule: "0 0 0 1 1 * 2099".into(),
                ..Default::default()
            });
        }
        admin
            .apply(
                &Blueprint {
                    apps: vec![App {
                        name: "job-clock".into(),
                        jobs: vec![zero.clone(), default, timed.clone()],
                        crons,
                        ..Default::default()
                    }],
                    ..Default::default()
                },
                None,
                None,
            )
            .await
            .unwrap();

        for (start, body, timeout) in [
            (JOBS.to_string(), serde_json::to_value(zero).unwrap(), false),
            (
                JOBS.to_string(),
                json!({"name":"default","image":"fixtures/zero:1"}),
                false,
            ),
            (JOBS.to_string(), serde_json::to_value(timed).unwrap(), true),
            ("/v1/apps/job-clock/crons/zero:run".into(), json!({}), false),
            (
                "/v1/apps/job-clock/crons/default:run".into(),
                json!({}),
                false,
            ),
            ("/v1/apps/job-clock/crons/timed:run".into(), json!({}), true),
        ] {
            let result = admin.post(&start, body).await.unwrap();
            let id = result["id"].as_str().unwrap();
            if timeout {
                run_state(&admin, id, "running").await;
                assert!(decision_at(&cluster, leader, id, 4_999).is_empty());
                let commands = decision_at(&cluster, leader, id, 5_000);
                assert!(
                    matches!(
                        commands.as_slice(),
                        [Command::RecordJobAttempt {
                            attempt: 1,
                            state: JobRunState::Failed,
                            ..
                        }]
                    ),
                    "COR-094 deadline did not fail attempt 1"
                );
                let raft = cluster.nodes[leader].cluster().raft.as_ref().unwrap();
                for command in commands {
                    raft.propose(command, None).await.unwrap().unwrap();
                }
            }
            let failed = run_state(&admin, id, "failed").await;
            assert_eq!(failed["attempt"], 1);
            let db = db::open(&cluster.nodes[leader].cfg.state_db()).unwrap();
            let failures: u32 = db.query_row(
                "SELECT COUNT(*) FROM event WHERE type = 'job.failed' AND json_extract(data, '$.run') = ?1",
                [id],
                |row| row.get(0),
            ).unwrap();
            assert_eq!(failures, 1, "EDGE-026 emitted multiple failure events");
            assert!(
                decision_at(&cluster, leader, id, 30 * 60 * 1000).is_empty(),
                "EDGE-026 retried a zero-retry job"
            );
            assert_eq!(runtime_calls(&world, id, Op::Start), 1);
        }

        let launched = admin
            .post(JOBS, json!({"name":"unlimited","image": &endless_image}))
            .await
            .unwrap();
        let id = launched["id"].as_str().unwrap();
        run_state(&admin, id, "running").await;
        assert!(
            decision_at(&cluster, leader, id, 72 * 60 * 60 * 1000).is_empty(),
            "EDGE-027 introduced a default timeout"
        );
        assert_eq!(runtime_calls(&world, id, Op::Stop), 0);
        world.exit_after(&endless_image, 0, Duration::ZERO);
        assert_eq!(run_state(&admin, id, "succeeded").await["attempt"], 1);
        assert_eq!(runtime_calls(&world, id, Op::Start), 1);

        let cancelled = admin
            .post(
                JOBS,
                json!({"name":"cancel","image":"fixtures/cancel:1","retries":3}),
            )
            .await
            .unwrap();
        let id = cancelled["id"].as_str().unwrap();
        run_state(&admin, id, "running").await;
        admin
            .post(&format!("{JOBS}/{id}:cancel"), json!({}))
            .await
            .unwrap();
        assert_eq!(run_state(&admin, id, "cancelled").await["attempt"], 1);
        wait_for(SHORT, "runtime removed cancelled attempt", || async {
            runtime_calls(&world, id, Op::Remove) >= 1
        })
        .await;
        assert!(decision_at(&cluster, leader, id, 60_000).is_empty());
        assert_eq!(runtime_calls(&world, id, Op::Start), 1);
        eprintln!("JOB clock seed={seed} six failed once, unlimited exit and cancel settled");
    }
    cluster.shutdown_all().await;
}
