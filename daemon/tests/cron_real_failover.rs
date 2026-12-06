mod support;

use nabedra_container_apps::ErrorCode;
use nabedra_container_apps::types::{App, Blueprint, Concurrency, Cron, Job, now_ms};
use serde_json::json;
use std::time::Duration;
use support::{Admin, Cluster, NodeOpts, wait_until};

const HISTORY: &str = "/v1/apps/batch/crons/clock/history";
const RECOVERY: &str = "/v1/apps/batch/crons/clock/recovery";

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn lost_real_leader_replays_tick_that_elapsed_without_quorum() {
    let mut cluster = Cluster::new(18).await;
    cluster.tweak = Some(|cfg| cfg.cron_interval = Duration::from_secs(1));
    for _ in 0..3 {
        cluster.add_node(NodeOpts::default()).await;
    }
    cluster.init(0).await;
    cluster.join(1).await;
    cluster.join(2).await;
    cluster.wait_voters(3).await;
    let admin = cluster.admin().await;
    admin
        .apply(
            &Blueprint {
                apps: vec![App {
                    name: "batch".into(),
                    jobs: vec![Job {
                        name: "tick".into(),
                        image: "example/tick:1".into(),
                        ..Job::default()
                    }],
                    crons: vec![Cron {
                        name: "clock".into(),
                        schedule: "0/10 * * * * *".into(),
                        job: "tick".into(),
                        concurrency: Concurrency::Allow,
                        ..Cron::default()
                    }],
                    ..App::default()
                }],
                ..Blueprint::default()
            },
            None,
            None,
        )
        .await
        .unwrap();

    let leader = cluster.leader().await;
    let (_, read_token) = admin.create_token("read", None, None).await.unwrap();
    let read = Admin::tls(cluster.nodes[leader].listen(), Some(&read_token));
    let state = read.get(RECOVERY).await.unwrap();
    let error = read
        .post(
            "/v1/apps/batch/crons/clock:recover",
            json!({"cutoff": now_ms(), "fence": state["fence"]}),
        )
        .await
        .unwrap_err();
    assert_eq!(error.code, ErrorCode::Forbidden);

    let now = now_ms();
    let due = (now / 10_000 + 2) * 10_000;
    tokio::time::sleep(Duration::from_millis((due - 2_500 - now) as u64)).await;
    let isolated = (leader + 1) % 3;
    let survivor = (leader + 2) % 3;
    cluster.partition(isolated);
    cluster.kill(leader).await;
    let killed = now_ms();
    assert!(killed < due);
    tokio::time::sleep(Duration::from_millis((due + 100 - killed) as u64)).await;
    let db = cluster.nodes[survivor].cfg.state_db();
    assert!(support::db::rows(
        &db,
        &format!("SELECT scheduled_at FROM cron_occurrence WHERE cron = 'batch/clock' AND scheduled_at = {due}"),
    ).unwrap().is_empty(), "the test must cross a genuinely unrecorded scheduled time");

    cluster.heal(isolated);
    let elapsed = wait_until(
        Duration::from_secs(20),
        "successor records the missed tick",
        || {
            let admin = cluster.admin_of(survivor);
            async move {
                let history = admin.list_all(HISTORY).await.ok()?;
                let rows = history
                    .iter()
                    .filter(|row| row["scheduled_at"] == due)
                    .collect::<Vec<_>>();
                if rows.is_empty() {
                    return None;
                }
                assert_eq!(rows.len(), 1);
                assert!(rows[0]["run"].as_str().is_some());
                Some(now_ms() - due)
            }
        },
    )
    .await;
    let successor = cluster.leader().await;
    assert_ne!(successor, leader);
    assert!(elapsed <= 20_000);
    eprintln!("real Raft successor recorded missed cron tick after {elapsed} ms");
    cluster.shutdown_all().await;
}
