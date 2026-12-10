mod support;

use nabedra_container_apps::ErrorCode;
use nabedra_container_apps::cluster::{InitOptions, backup};
use nabedra_container_apps::types::{App, Blueprint, Command, Concurrency, Cron, Job, now_ms};
use serde_json::json;
use std::time::Duration;
use support::{Admin, Cluster, NodeOpts, wait_until};

const HISTORY: &str = "/v1/apps/batch/crons/clock/history";
const RECOVERY: &str = "/v1/apps/batch/crons/clock/recovery";
const RECOVER: &str = "/v1/apps/batch/crons/clock:recover";

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn recovery_api_keeps_new_commands_out_of_legacy_raft_logs() {
    let mut source = Cluster::new(19).await;
    source.add_node(NodeOpts::default()).await;
    source.init(0).await;
    source
        .admin_of(0)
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
                        schedule: "0 0 0 1 1 * 2099".into(),
                        job: "tick".into(),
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
    let backup_path = source.tmp.path().join("legacy.nca");
    backup(source.nodes[0].cluster(), &backup_path)
        .await
        .unwrap();
    let restore_authority = support::cluster::restore_authority(
        source.nodes[0].cluster(),
        source.tmp.path().join("current-authority.json"),
    )
    .await;
    source.shutdown_all().await;

    // Drop protocol-specific state from a stopped backup. Restore creates a fresh
    // legacy Raft log and exercises startup against the pre-protocol schema.
    //
    // A backup file is the state database plus a trailer with a checksum of its whole content
    // (v2.md 11.14), so it cannot be edited in place: the content is edited as a database in a
    // scratch file and sealed again with a recomputed trailer, test side (what this test guards
    // lies behind the checksum, which the daemon verifies and which guards against damage, not
    // against forgery).
    let cursor = now_ms() - 60_000;
    let scratch = source.tmp.path().join("legacy-content.db");
    std::fs::write(
        &scratch,
        support::backup_file::content(&std::fs::read(&backup_path).unwrap()),
    )
    .unwrap();
    {
        let legacy = rusqlite::Connection::open(&scratch).unwrap();
        legacy
            .execute_batch(
                "DROP TABLE cron_protocol; DROP TABLE cron_cutoff; DROP TABLE cron_recovery;
             DROP TABLE webhook_claim;
             DELETE FROM state_meta WHERE key IN ('webhook_protocol', 'webhook_term');
             UPDATE machine SET joined = 0, reachable = 0;",
            )
            .unwrap();
        legacy
            .execute(
                "UPDATE cron_state SET cursor = ?1 WHERE cron = 'batch/clock'",
                [cursor],
            )
            .unwrap();
    }
    std::fs::write(
        &backup_path,
        support::backup_file::reseal(&std::fs::read(&scratch).unwrap()),
    )
    .unwrap();

    let mut cluster = Cluster::new(20).await;
    cluster.tweak = Some(|cfg| cfg.housekeeping_interval = Duration::from_secs(3600));
    cluster.add_node(NodeOpts::default()).await;
    cluster
        .init_with(
            0,
            InitOptions {
                name: "legacy".into(),
                advertise: cluster.nodes[0].advertise(),
                pod_cidr: "100.64.0.0/10".parse().unwrap(),
                machine_prefix: 24,
                restore: Some(backup_path),
                restore_authority: Some(restore_authority),
                admin_sans: Vec::new(),
                reserve: Default::default(),
            },
        )
        .await;
    let admin = cluster.admin_of(0);
    let status = admin.get("/v1/cluster/cron-replay").await.unwrap();
    assert_eq!(status["active"], false);
    let last_index = || {
        support::db::open(&cluster.nodes[0].cfg.raft_db())
            .unwrap()
            .query_row("SELECT MAX(idx) FROM log", [], |row| row.get::<_, i64>(0))
            .unwrap()
    };
    let cutoff = now_ms() - 10_000;
    let version = support::db::open(&cluster.nodes[0].cfg.state_db())
        .unwrap()
        .query_row(
            "SELECT version FROM resource WHERE kind = 'cron' AND app = 'batch' AND name = 'clock'",
            [],
            |row| row.get::<_, i64>(0),
        )
        .unwrap();
    let body = json!({"cutoff": cutoff, "fence": {"version": version, "resume_cursor": cursor, "floor": cursor}});
    // The restored node may still append background entries (for example the
    // reachability task's machine state) right after init. Take the baseline only
    // once the log index has been unchanged for 2 s (bounded at 60 s).
    let index = {
        let started = std::time::Instant::now();
        let mut seen = last_index();
        let mut since = std::time::Instant::now();
        while since.elapsed() < Duration::from_secs(2) {
            assert!(
                started.elapsed() < Duration::from_secs(60),
                "Raft log index never became stable"
            );
            tokio::time::sleep(Duration::from_millis(200)).await;
            let now = last_index();
            if now != seen {
                seen = now;
                since = std::time::Instant::now();
            }
        }
        seen
    };
    let error = admin.post(RECOVER, body.clone()).await.unwrap_err();
    assert_eq!(error.code, ErrorCode::Conflict);
    assert!(error.message.starts_with("cron replay is inactive"));
    assert_eq!(
        last_index(),
        index,
        "inactive recover appended to a legacy Raft log"
    );

    // Call the leader adapter directly to exercise the final check as well as
    // the API check, including a recovery embedded in a mixed command batch.
    let raft = cluster.nodes[0].cluster().raft.as_ref().unwrap();
    let command = Command::RecoverCron {
        cron: "batch/clock".into(),
        cutoff,
        fence: serde_json::from_value(body["fence"].clone()).unwrap(),
    };
    for command in [
        command.clone(),
        Command::Batch {
            commands: vec![command],
        },
    ] {
        let error = raft.propose(command, None).await.unwrap_err();
        assert_eq!(error.code, ErrorCode::Conflict);
        assert_eq!(last_index(), index);
    }

    admin
        .post(
            "/v1/cluster/cron-replay:activate",
            json!({"membership_idx": status["membership_idx"]}),
        )
        .await
        .unwrap();
    let fence = admin.get(RECOVERY).await.unwrap();
    assert_eq!(fence["fence"], body["fence"]);
    let admitted = last_index();
    assert_eq!(admin.post(RECOVER, body).await.unwrap()["type"], "ignored");
    assert!(last_index() > admitted);
    cluster.shutdown_all().await;
}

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
            RECOVER,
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
