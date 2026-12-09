#![cfg(feature = "integration-faults")]

//! EDGE-029 through the normal API and replicated apply. The test drives the same
//! autoscaler as the leader loop with an injected decision time, so twenty seeds do
//! not wait one minute each.

mod support;

use nabedra_container_apps::{
    NodeConfig,
    api::peer::fixture_legacy_scale_peer,
    scaling::{AutoscaleMemory, Metrics, autoscale},
    types::{Autoscaling, Blueprint, Command, Metric, Millis, ScaleAggregation, ScaleSource},
};
use serde_json::json;
use std::time::Duration;
use support::*;

const APP: &str = "scale-review";
const POD: &str = "web";
const PATH: &str = "/v1/apps/scale-review/pods/web";

fn manual_clock(cfg: &mut NodeConfig) {
    cfg.autoscale_interval = Duration::from_secs(3_600);
}

fn policy(max: u32) -> Autoscaling {
    Autoscaling {
        min_replicas: 2,
        max_replicas: max,
        metrics: vec![Metric::Custom {
            name: "q".into(),
            target: 10.0,
            aggregation: ScaleAggregation::Mean,
            source: ScaleSource::External,
            max_age: None,
        }],
        cooldown: "60s".into(),
        ..Default::default()
    }
}

async fn configure(admin: &Admin, max: u32) {
    let mut workload = app(APP, &[(POD, "test/web:1", 2, 0.1, "16Mi")]);
    workload.pods[0].autoscaling = Some(policy(max));
    admin
        .apply(
            &Blueprint {
                apps: vec![workload],
                ..Default::default()
            },
            None,
            None,
        )
        .await
        .expect("configure autoscaled pod");
}

async fn replicas(admin: &Admin) -> u64 {
    admin.get(PATH).await.unwrap()["spec"]["replicas"]
        .as_u64()
        .unwrap()
}

async fn decision_at(cluster: &Cluster, leader: usize, delta_ms: Millis) -> Vec<Command> {
    let state = cluster.nodes[leader].cluster().group_state().unwrap();
    let (snapshot, times) = state.autoscaling_inputs().unwrap();
    let scaled_at = times
        .iter()
        .find_map(|(app, pod, at)| (app == APP && pod == POD).then_some(*at))
        .expect("manual scale time persisted");
    let reply = cluster.admin_of(leader).get("/v1/metrics").await.unwrap();
    let q = reply["custom"]
        .as_array()
        .unwrap()
        .iter()
        .find(|row| row["app"] == APP && row["pod"] == POD && row["name"] == "q")
        .expect("leader received the custom metric");
    let value = q["value"].as_f64().unwrap();
    let time = q["at"].as_i64().unwrap();
    let mut metrics = Metrics::default();
    metrics
        .custom
        .insert((APP.into(), POD.into(), "q".into()), (value, time));
    let mut memory = AutoscaleMemory::default();
    memory.observe_committed(times);
    autoscale(&snapshot, &metrics, &mut memory, scaled_at + delta_ms)
}

async fn push_metric(admin: &Admin) {
    admin
        .post(
            &format!("{PATH}/metrics"),
            json!({"name": "q", "value": 12.0}),
        )
        .await
        .expect("push custom metric");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge_029_bounds_cooldown_and_policy_replacement() {
    let mut cluster = Cluster::new(43).await;
    cluster.tweak = Some(manual_clock);
    for _ in 0..3 {
        cluster.add_node(NodeOpts::default()).await;
    }
    cluster.init(0).await;
    for index in 1..3 {
        cluster.join(index).await;
    }
    cluster.wait_voters(3).await;

    let first_leader = cluster.leader().await;
    let leader = cluster.admin_of(first_leader);
    configure(&leader, 5).await;
    fixture_legacy_scale_peer(Some(cluster.nodes[(first_leader + 1) % 3].advertise()));
    let fallback = leader.scale(APP, POD, 10).await;
    fixture_legacy_scale_peer(None);
    fallback.expect("legacy peer does not block a scale");
    assert_eq!(
        replicas(&leader).await,
        5,
        "EDGE-029 legacy fallback must clamp"
    );
    let (_, clock) = cluster.nodes[first_leader]
        .cluster()
        .group_state()
        .unwrap()
        .autoscaling_inputs()
        .unwrap();
    assert!(clock.is_empty(), "legacy cohort activated guarded scale");
    eprintln!("EDGE-029 legacy capability absence preserves legacy wire apply");

    for seed in 0..20 {
        let mut rng = Rng::new(seed);
        let entry = cluster.admin_of(rng.below(3) as usize);
        configure(&entry, 5).await;
        push_metric(&entry).await;
        let history = entry.history().await.unwrap();
        for (requested, expected) in [(10, 5), (0, 2), (3, 3)] {
            let reply = entry.scale(APP, POD, requested).await.unwrap();
            assert_eq!(reply["type"], "done", "existing scale response");
            let spec = &entry.get(PATH).await.unwrap()["spec"];
            assert_eq!(
                spec["replicas"], expected,
                "EDGE-029 guarded scale bypassed min/max at seed {seed} for {requested}"
            );
            assert_eq!(
                spec["autoscaling"],
                serde_json::to_value(policy(5)).unwrap(),
                "scale changed the policy"
            );
        }
        assert_eq!(entry.history().await.unwrap(), history);
        let mut leader = cluster.leader().await;
        let replaced = (seed == 0).then_some(leader);
        if let Some(old_leader) = replaced {
            cluster.kill(old_leader).await;
            leader = cluster.leader().await;
            assert_ne!(leader, old_leader);
            push_metric(&cluster.admin_of(leader)).await;
        }
        assert!(
            decision_at(&cluster, leader, 59_999).await.is_empty(),
            "EDGE-029 cooldown ended early at seed {seed}"
        );
        let commands = decision_at(&cluster, leader, 60_000).await;
        assert!(matches!(
            commands.as_slice(),
            [Command::ScalePod { app, pod, replicas: 4, observed_at: Some(_) }]
                if app == APP && pod == POD
        ));
        let raft = cluster.nodes[leader].cluster().raft.as_ref().unwrap();
        for command in commands {
            raft.propose(command, None).await.unwrap().unwrap();
        }
        let check = cluster.admin_of(leader);
        assert_eq!(replicas(&check).await, 4);

        if let Some(old_leader) = replaced {
            cluster.restart(old_leader).await;
            cluster.wait_joined(cluster.nodes[old_leader].id()).await;
        }
        configure(&check, 5).await;
        let scale = cluster.admin_of((leader + 1) % 3);
        let replace = check.clone();
        let (response, ()) = tokio::join!(scale.scale(APP, POD, 10), configure(&replace, 3));
        response.unwrap();
        let final_count = replicas(&check).await;
        assert!(
            matches!(final_count, 2 | 3),
            "EDGE-029 replacement race selected stale capacity: {final_count}"
        );
        eprintln!(
            "EDGE-029 seed={seed} simulated_early=59999 simulated_due=60000 final_after_policy_race={final_count}"
        );
    }
    cluster.shutdown_all().await;
}
