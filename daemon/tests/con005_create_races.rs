//! Public collection POST races on real Raft voters with the existing fake machine runtime.

mod support;

use nabedra_container_apps::{ErrorCode, types::Blueprint};
use serde_json::{Value, json};
use std::{collections::BTreeMap, sync::Arc, time::Duration};
use support::{Cluster, NodeOpts, Rng};
use tokio::{sync::Barrier, time::Instant};

const COLLECTIONS: [&str; 5] = ["apps", "pods", "routes", "volumes", "crons"];
const FIXTURE: &str = "con005";

fn object(kind: &str, name: &str, client: usize) -> Value {
    match kind {
        "apps" => json!({"name": name, "env": {"FIXTURE_MARKER": format!("client-{client}")}}),
        "pods" => json!({"name": name, "replicas": 1,
            "image": format!("fixture/con005@sha256:{client:064x}"),
            "env": {"FIXTURE_MARKER": format!("client-{client}")},
            "resources": {"cpu": 0.01, "memory": "8Mi"}}),
        "routes" => json!({"name": name, "domain": format!("{name}-{client}.example.test"),
            "target": "anchor:80", "https": false}),
        "volumes" => json!({"name": name, "type": "ephemeral", "scope": "pod",
            "size": format!("{}Mi", 8 + client)}),
        "crons" => json!({"name": name, "job": "anchor", "schedule": format!("{client} 0 1 1 *")}),
        _ => unreachable!("the fixture only exercises five known collection kinds"),
    }
}

fn collection(kind: &str) -> String {
    if kind == "apps" {
        "/v1/apps".into()
    } else {
        format!("/v1/apps/{FIXTURE}/{kind}")
    }
}

async fn trial(seed: u64, rounds: usize, release_limit: Option<Duration>) {
    let mut cluster = Cluster::new(110 + seed as u8).await;
    for _ in 0..5 {
        cluster.add_node(NodeOpts::default()).await;
    }
    cluster.init(0).await;
    for node in 1..5 {
        cluster.join(node).await;
    }
    let fixture: Blueprint = serde_json::from_value(json!({"apps": [{
        "name": FIXTURE,
        "pods": [{"name": "anchor", "image": "fixture/anchor:1", "replicas": 0, "ports": [80]}],
        "jobs": [{"name": "anchor", "image": "fixture/anchor:1"}]
    }]}))
    .unwrap();
    cluster
        .admin()
        .await
        .apply(&fixture, None, None)
        .await
        .unwrap();
    let deadline = Instant::now() + Duration::from_secs(30);
    for node in 0..5 {
        let admin = cluster.admin_of(node);
        loop {
            if admin.get("/v1/apps/con005").await.is_ok()
                && admin.get("/v1/apps/con005/pods/anchor").await.is_ok()
                && admin.get("/v1/apps/con005/jobs/anchor").await.is_ok()
            {
                break;
            }
            assert!(
                Instant::now() < deadline,
                "seed {seed}: fixture not visible on ingress {node}"
            );
            tokio::time::sleep(Duration::from_millis(25)).await;
        }
    }

    let mut rng = Rng::new(seed);
    let mut winners = BTreeMap::new();
    let mut maximum = Duration::ZERO;
    for round in 0..rounds {
        for kind in COLLECTIONS {
            let name = format!("race-{seed}-{round}");
            let path = collection(kind);
            let start = rng.below(5) as usize;
            let barrier = Arc::new(Barrier::new(4));
            let peers = (0..4)
                .map(|client| {
                    let endpoint = cluster.admin_of((start + client) % 5);
                    let request = object(kind, &name, client);
                    let path = path.clone();
                    let barrier = barrier.clone();
                    let key = format!("create-{seed}-{round}-{kind}-{client}");
                    tokio::spawn(async move {
                        barrier.wait().await;
                        let sent = Instant::now();
                        let reply = endpoint
                            .client
                            .request::<Value>(
                                "POST",
                                &path,
                                Some(&request),
                                &[("Idempotency-Key", &key)],
                            )
                            .await;
                        (sent, request, reply)
                    })
                })
                .collect::<Vec<_>>();
            let mut sent = Vec::new();
            let mut winner = None;
            for peer in peers {
                let (time, body, outcome) = peer.await.unwrap();
                sent.push(time);
                match outcome {
                    Ok(_) => assert!(
                        winner.replace(body).is_none(),
                        "{seed}/{round}/{kind}: multiple winners"
                    ),
                    Err(error) => assert_eq!(
                        error.code,
                        ErrorCode::Conflict,
                        "{seed}/{round}/{kind}: {error}"
                    ),
                }
            }
            let span = *sent.iter().max().unwrap() - *sent.iter().min().unwrap();
            if let Some(limit) = release_limit {
                assert!(span <= limit, "{seed}/{round}/{kind}: {span:?}");
            }
            maximum = maximum.max(span);
            let winner = winner.expect("one winner");
            let row = cluster
                .admin()
                .await
                .get(&format!("{path}/{name}"))
                .await
                .unwrap();
            let stored = row.get("spec").unwrap_or(&row);
            for (field, expected) in winner.as_object().unwrap() {
                if field == "resources" {
                    for (field, expected) in expected.as_object().unwrap() {
                        assert_eq!(
                            &stored["resources"][field], expected,
                            "{seed}/{round}/{kind}"
                        );
                    }
                } else {
                    assert_eq!(&stored[field], expected, "{seed}/{round}/{kind}");
                }
            }
            if kind == "pods" {
                let allocation = format!("{FIXTURE}/{name}/0");
                winners.insert(allocation, winner["image"].as_str().unwrap().to_owned());
            }
        }
        if (round + 1) % 25 == 0 {
            eprintln!(
                "CON-005 seed={seed} through_round={} max_release_us={}",
                round + 1,
                maximum.as_micros()
            );
        }
    }
    let deadline = Instant::now() + Duration::from_secs(60);
    loop {
        let all = cluster.world.containers();
        let mut running = BTreeMap::new();
        for container in all {
            let Some(key) = container.alloc() else {
                continue;
            };
            if !key.starts_with("con005/race-") {
                continue;
            }
            assert_eq!(
                winners[&key], container.spec.image.0,
                "{seed}/{key}: loser image reached Docker"
            );
            if container.running() {
                assert!(
                    running.insert(key, container.id).is_none(),
                    "{seed}: duplicated runtime owner"
                );
            }
        }
        if running.len() == winners.len() {
            break;
        }
        assert!(
            Instant::now() < deadline,
            "{seed}: only {} of {} Docker winners started",
            running.len(),
            winners.len()
        );
        tokio::time::sleep(Duration::from_millis(25)).await;
    }
    eprintln!(
        "CON-005 seed={seed} rounds={rounds} kinds=5 winner_containers={} max_release_us={}",
        winners.len(),
        maximum.as_micros()
    );
    cluster.shutdown_all().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 12)]
async fn con005_create_races() {
    trial(0, 1, None).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 12)]
#[ignore = "Full CON-005 timing matrix: 20 seeds, 200 rounds, and a 5 ms release bound"]
async fn con005_create_races_full_rubric() {
    for first in (0..20).step_by(4) {
        let tasks = (first..first + 4)
            .map(|seed| tokio::spawn(trial(seed, 200, Some(Duration::from_millis(5)))))
            .collect::<Vec<_>>();
        for task in tasks {
            task.await.unwrap();
        }
    }
}
