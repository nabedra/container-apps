//! Committed work drives placement, rollout and job dispatch between periodic repairs.
//! The deliberately long repair periods make the ordinary ticks an invalid way to pass.

mod support;

use nabedra_container_apps::types::*;
use std::time::Duration;
use support::*;

const PASSES: Duration = Duration::from_secs(30);
/// 1.1.0 rolls one surge pod at a time and removes an old pod only after its replacement
/// was ready for 10 s, so six replicas take about a minute even without faults.
const ROLLOUT: Duration = Duration::from_secs(180);

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ready_reports_progress_while_the_full_usage_sample_is_held() {
    let mut cluster = Cluster::new(96).await;
    cluster.tweak = Some(|cfg| cfg.resync_interval = Duration::from_millis(250));
    cluster.add_node(NodeOpts::default()).await;
    cluster.init(0).await;
    let admin = cluster.admin().await;
    let image = format!("telemetry/sample@{}", digest_of("telemetry sample"));
    admin
        .apply(
            &Blueprint {
                apps: vec![app("telemetry", &[("web", &image, 1, 0.01, "8Mi")])],
                ..Default::default()
            },
            None,
            None,
        )
        .await
        .unwrap();
    wait_for(
        PASSES,
        "one committed Ready replica before full resync",
        || async {
            admin
                .instances("telemetry", "web")
                .await
                .is_ok_and(|instances| instances.len() == 1 && instances[0].is_ready())
        },
    )
    .await;

    let stats = cluster.world.hold_stats("nca-telemetry-web-0-");
    tokio::time::timeout(PASSES, stats.reached.notified())
        .await
        .expect("full resync started a Docker stats sample");
    admin.scale("telemetry", "web", 2).await.unwrap();
    // Docker stats has a 10 s timeout. Require completion while the same sample is blocked.
    wait_for(
        Duration::from_secs(4),
        "second committed Ready replica while resync stats are blocked",
        || async {
            admin
                .instances("telemetry", "web")
                .await
                .is_ok_and(|instances| {
                    instances.len() == 2 && instances.iter().all(InstanceView::is_ready)
                })
        },
    )
    .await;
    stats.release.notify_one();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn committed_rollout_and_jobs_cross_a_leader_change() {
    let mut cluster = Cluster::new(89).await;
    cluster.tweak = Some(|cfg| {
        cfg.scheduler_interval = Duration::from_secs(600);
        // 1.1.0: an old pod goes once its replacement was ready for 10 s. The hold expires
        // with no commit to wake the reconciler, so its tick has to be short here; placement
        // and cron dispatch, the committed work this test guards, keep the 600 s ticks.
        cfg.reconcile_interval = Duration::from_secs(2);
        cfg.cron_interval = Duration::from_secs(600);
    });
    for index in 0..4 {
        let role = if index == 3 { "worker" } else { "voter" };
        cluster
            .add_node(NodeOpts {
                labels: [("role".into(), role.into())].into(),
                ..Default::default()
            })
            .await;
    }
    cluster.init(0).await;
    cluster.join(1).await;
    cluster.join(2).await;
    cluster.wait_voters(3).await;
    cluster.join(3).await;
    let world = cluster.world.clone();
    let admin = cluster.admin().await;

    let old_image = format!("dispatch/old@{}", digest_of("dispatch-old"));
    let new_image = format!("dispatch/new@{}", digest_of("dispatch-new"));
    let job_image = format!("dispatch/job@{}", digest_of("dispatch-job"));
    world.exit_after("dispatch/job", 0, Duration::from_millis(100));
    let job = Job {
        name: "batch".into(),
        image: job_image,
        ..Default::default()
    };
    let mut workload = app("dispatch", &[("web", &old_image, 1, 0.01, "8Mi")]);
    workload.placement.selector = Some(MachineSelector {
        labels: [("role".into(), "worker".into())].into(),
        architecture: None,
    });
    workload.jobs.push(job.clone());
    let mut blueprint = Blueprint {
        apps: vec![workload],
        ..Default::default()
    };
    admin.apply(&blueprint, None, None).await.unwrap();
    wait_for(
        PASSES,
        "committed placement without the periodic tick",
        || async { world.running_of("dispatch/web/").len() == 1 },
    )
    .await;

    admin.scale("dispatch", "web", 6).await.unwrap();
    wait_for(
        PASSES,
        "six placements without the periodic tick",
        || async {
            admin
                .instances("dispatch", "web")
                .await
                .is_ok_and(|instances| {
                    instances.len() == 6 && instances.iter().all(InstanceView::is_ready)
                })
        },
    )
    .await;
    let old_generation = world.running_of("dispatch/web/")[0].generation().unwrap();
    world.set_cmd_exit(&["dispatch-ready"], 1);
    blueprint.apps[0].pods[0].replicas = 6;
    blueprint.apps[0].pods[0].image = new_image;
    blueprint.apps[0].pods[0].readiness = Some(HealthCheck {
        probe: Probe::Exec {
            command: vec!["dispatch-ready".into()],
        },
        interval: "100ms".into(),
        timeout: "100ms".into(),
        retries: 1,
    });
    admin.apply(&blueprint, None, None).await.unwrap();
    wait_for(
        PASSES,
        "new generation started but readiness is held",
        || async {
            world
                .running_of("dispatch/web/")
                .iter()
                .any(|pod| pod.generation() != Some(old_generation))
        },
    )
    .await;
    let old_leader = cluster.leader().await;
    cluster.kill(old_leader).await;
    assert_ne!(cluster.leader().await, old_leader);
    world.set_cmd_exit(&["dispatch-ready"], 0);

    let admin = cluster.admin().await;
    let submitted = admin
        .post("/v1/apps/dispatch/jobs", serde_json::to_value(job).unwrap())
        .await
        .expect("submit through a survivor");
    let id = submitted["id"].as_str().expect("job run identity");
    let rollout = tokio::time::timeout(ROLLOUT, async {
        loop {
            let live = world.live_containers();
            let pods: Vec<_> = live
                .iter()
                .filter(|c| c.alloc().is_some_and(|a| a.starts_with("dispatch/web/")))
                .collect();
            if pods.len() == 6
                && pods
                    .iter()
                    .all(|pod| pod.running() && pod.generation() != Some(old_generation))
                && admin
                    .instances("dispatch", "web")
                    .await
                    .is_ok_and(|instances| {
                        instances.len() == 6 && instances.iter().all(InstanceView::is_ready)
                    })
            {
                return;
            }
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
    })
    .await;
    assert!(
        rollout.is_ok(),
        "every old container removed and six new replicas Ready: instances={:?} lifecycle={:?}",
        admin.instances("dispatch", "web").await,
        world
            .calls()
            .iter()
            .filter(|call| matches!(call.op, Op::Start | Op::Stop | Op::Remove))
            .collect::<Vec<_>>(),
    );
    wait_for(
        PASSES,
        "job run starts without waiting for cron timer",
        || async {
            world
                .calls()
                .iter()
                .any(|c| c.op == Op::Start && c.alloc.as_deref().is_some_and(|a| a.contains(id)))
        },
    )
    .await;

    let calls = world.calls();
    let mut running = 6;
    let mut new_starts = 0;
    for call in &calls {
        if !call
            .alloc
            .as_deref()
            .is_some_and(|a| a.starts_with("dispatch/web/"))
        {
            continue;
        }
        if call.op == Op::Start && call.generation.is_some_and(|g| g > old_generation) {
            running += 1;
            new_starts += 1;
        } else if call.op == Op::Stop && call.generation == Some(old_generation) {
            running -= 1;
        }
        assert!(
            (6..=7).contains(&running),
            "rollout changed the one-surge bounds at {call:?}"
        );
    }
    assert_eq!((running, new_starts), (6, 6));
    assert_eq!(
        calls
            .iter()
            .filter(|c| c.op == Op::Start && c.alloc.as_deref().is_some_and(|a| a.contains(id)))
            .count(),
        1
    );
    cluster.start(old_leader).await;
    cluster.wait_serving(old_leader).await;
}
