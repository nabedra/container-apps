//! Tester harness for the status/rollout beta blockers (CON-014 surge bound, CON-019 rotation
//! convergence) on real Raft nodes with the fake machine runtime. Review harness (tester role);
//! both tests are `#[ignore]`d and run on demand: `cargo test --test review_status_rollout -- --ignored`.

mod support;

use nabedra_container_apps::types::Blueprint;
use serde_json::{Value, json};
use std::{
    collections::BTreeMap,
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
    time::Duration,
};
use support::{Cluster, NodeOpts, Rng, db};
use tokio::time::Instant;

const SEEDS: u64 = 50;
const PARALLEL: u64 = 4;

async fn boot(id: u8) -> Cluster {
    // 3 voters and 2 further members.
    let mut cluster = Cluster::new(id).await;
    for _ in 0..5 {
        cluster.add_node(NodeOpts::default()).await;
    }
    cluster.init(0).await;
    for node in 1..5 {
        cluster.join(node).await;
    }
    cluster.wait_voters(3).await;
    cluster
}

fn pod_json(image: &str, replicas: u32, gate: &str) -> Value {
    json!({"name": "web", "image": image, "replicas": replicas,
        "resources": {"cpu": 0.01, "memory": "8Mi"},
        "lifecycle": {"grace_period": "1s"},
        "readiness": {"type": "exec", "command": [gate], "interval": "100ms", "timeout": "100ms", "retries": 2}})
}

fn blueprint(app: &str, pod: Value, secrets: Option<(&str, &str)>) -> Blueprint {
    let mut a = json!({"name": app, "pods": [pod]});
    if let Some((var, name)) = secrets {
        a["secrets"] = json!({ var: name });
    }
    serde_json::from_value(json!({"apps": [a]})).unwrap()
}

// ───────────────────────────── CON-014 ─────────────────────────────

#[derive(Default, Debug)]
struct Sampled {
    samples: u64,
    max_rows: i64,
    max_doubled: i64,
    violations: Vec<String>,
}

fn sample_loop(paths: Vec<std::path::PathBuf>, stop: Arc<AtomicBool>) -> Sampled {
    let sql = "WITH a AS (SELECT instance FROM allocation WHERE state = 'active' AND instance LIKE 'roll/web/%')
        SELECT (SELECT CAST(json_extract(spec, '$.replicas') AS INTEGER) FROM resource
                  WHERE kind = 'pod' AND app = 'roll' AND name = 'web'),
               (SELECT count(DISTINCT instance) FROM a),
               (SELECT count(*) FROM a),
               (SELECT count(*) FROM (SELECT instance FROM a GROUP BY instance HAVING count(*) > 1)),
               (SELECT max(CAST(substr(instance, 10) AS INTEGER)) FROM a)";
    let mut out = Sampled::default();
    let conns: Vec<_> = paths.iter().filter_map(|p| db::open(p).ok()).collect();
    while !stop.load(Ordering::Relaxed) {
        for (node, c) in conns.iter().enumerate() {
            let Ok(rows) = db::rows_on(c, sql) else {
                continue;
            };
            let r = &rows[0];
            let n = |i: usize| r[i].parse::<i64>().unwrap_or(-1);
            let (replicas, ordinals, count, doubled, top) = (n(0), n(1), n(2), n(3), n(4));
            if replicas < 0 {
                continue;
            }
            out.samples += 1;
            out.max_rows = out.max_rows.max(count);
            out.max_doubled = out.max_doubled.max(doubled);
            if ordinals > replicas || doubled > 1 || count > replicas + 1 || top >= replicas {
                if out.violations.len() < 20 {
                    out.violations.push(format!(
                        "node {node}: replicas {replicas} ordinals {ordinals} active_rows {count} doubled {doubled} max_ordinal {top}"
                    ));
                }
            }
        }
        std::thread::sleep(Duration::from_millis(2));
    }
    out
}

async fn trial014(seed: u64) -> (u64, Sampled, Duration) {
    let started = Instant::now();
    let mut cluster = boot(175 + (seed % PARALLEL) as u8).await;
    let world = cluster.world.clone();
    world.set_cmd_exit(&["gate-old"], 0);
    world.set_cmd_exit(&["gate-new"], 1);
    let admin = cluster.admin_of(0);
    admin
        .apply(
            &blueprint("roll", pod_json("fixture/web:1", 5, "gate-old"), None),
            None,
            None,
        )
        .await
        .unwrap();
    support::wait_for(Duration::from_secs(60), "five ready", || {
        let a = admin.clone();
        async move {
            a.ready_instances("roll", "web")
                .await
                .map(|l| l.len() == 5)
                .unwrap_or(false)
        }
    })
    .await;
    let stop = Arc::new(AtomicBool::new(false));
    let paths: Vec<_> = cluster.nodes.iter().map(|n| n.cfg.state_db()).collect();
    let sampler = {
        let stop = stop.clone();
        std::thread::spawn(move || sample_loop(paths, stop))
    };
    let mut rng = Rng::new(seed);
    // Update; the new generation's readiness is held failing, so the surge copy stays at Starting.
    admin
        .apply(
            &blueprint("roll", pod_json("fixture/web:2", 5, "gate-new"), None),
            None,
            None,
        )
        .await
        .unwrap();
    support::wait_for(Duration::from_secs(60), "surge placed", || {
        let w = world.clone();
        async move { w.running_of("roll/web/").len() >= 6 }
    })
    .await;
    tokio::time::sleep(Duration::from_millis(rng.below(300))).await;
    // Scale 5 -> 2 through a follower; then depose the leader and scale to 6 elsewhere.
    let leader = cluster.leader().await;
    let via = (leader + 1) % 3;
    let admin_via = cluster.admin_of(via);
    let mut ok2 = false;
    for _ in 0..100 {
        if admin_via.scale("roll", "web", 2).await.is_ok() {
            ok2 = true;
            break;
        }
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
    assert!(ok2, "seed {seed}: scale to 2 never accepted");
    tokio::time::sleep(Duration::from_millis(rng.below(200))).await;
    cluster.partition(leader);
    let other = (leader + 2) % 3;
    let admin_other = cluster.admin_of(other);
    let mut scaled = false;
    for _ in 0..200 {
        if admin_other.scale("roll", "web", 6).await.is_ok() {
            scaled = true;
            break;
        }
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
    assert!(
        scaled,
        "seed {seed}: scale to 6 never accepted after the leader was cut off"
    );
    tokio::time::sleep(Duration::from_millis(rng.below(400))).await;
    cluster.heal(leader);
    tokio::time::sleep(Duration::from_millis(500)).await;
    world.set_cmd_exit(&["gate-new"], 0);
    let converge = Instant::now();
    let mut last = String::new();
    loop {
        let all = admin_other
            .instances("roll", "web")
            .await
            .unwrap_or_default();
        let ready = all.iter().filter(|i| i.is_ready()).count();
        let running = world.running_of("roll/web/");
        if ready == 6
            && all.len() == 6
            && running.len() == 6
            && running.iter().all(|c| c.spec.image.0.contains("web:2"))
        {
            break;
        }
        last = format!(
            "instances={:?} running={:?}",
            all.iter()
                .map(|i| (i.name.clone(), i.status.clone(), i.generation))
                .collect::<Vec<_>>(),
            running
                .iter()
                .map(|c| (c.alloc(), c.generation(), c.spec.image.0.clone()))
                .collect::<Vec<_>>()
        );
        if converge.elapsed() > Duration::from_secs(120) {
            let paths: Vec<_> = cluster.nodes.iter().map(|n| n.cfg.state_db()).collect();
            let mut dump = Vec::new();
            for p in paths {
                if let Ok(rows) = db::rows(
                    &p,
                    "SELECT instance, generation, state, status FROM allocation WHERE instance LIKE 'roll/web/%' ORDER BY instance, generation",
                ) {
                    dump.push(rows);
                }
            }
            panic!(
                "seed {seed}: no convergence in 120 s. last={last}\nstate.db allocation rows per node={dump:?}"
            );
        }
        tokio::time::sleep(Duration::from_millis(200)).await;
    }
    let took = converge.elapsed();
    stop.store(true, Ordering::Relaxed);
    let sampled = sampler.join().unwrap();
    cluster.shutdown_all().await;
    (seed, sampled, started.elapsed().max(took))
}

#[tokio::test(flavor = "multi_thread", worker_threads = 12)]
#[ignore = "CON-014 simulated cluster: 50 seeds, 5 -> 2 -> 6 with a deposed leader"]
async fn con014_surge_scale_race() {
    let mut worst = Sampled::default();
    let mut total_samples = 0;
    for first in (0..SEEDS).step_by(PARALLEL as usize) {
        let tasks: Vec<_> = (first..(first + PARALLEL).min(SEEDS))
            .map(|s| tokio::spawn(trial014(s)))
            .collect();
        for t in tasks {
            let (seed, s, took) = t.await.unwrap();
            eprintln!(
                "CON-014 seed={seed} samples={} max_active_rows={} max_doubled={} violations={} took_s={:.1}",
                s.samples,
                s.max_rows,
                s.max_doubled,
                s.violations.len(),
                took.as_secs_f32()
            );
            total_samples += s.samples;
            worst.max_rows = worst.max_rows.max(s.max_rows);
            worst.max_doubled = worst.max_doubled.max(s.max_doubled);
            worst.violations.extend(
                s.violations
                    .into_iter()
                    .map(|v| format!("seed {seed}: {v}")),
            );
        }
    }
    eprintln!(
        "CON-014 TOTAL seeds={SEEDS} samples={total_samples} max_active_rows={} max_doubled={} violations={}",
        worst.max_rows,
        worst.max_doubled,
        worst.violations.len()
    );
    assert!(worst.violations.is_empty(), "{:#?}", worst.violations);
}

// ───────────────────────────── CON-019 ─────────────────────────────

const CLIENTS: usize = 4;
const ROTATIONS: usize = 100;

async fn trial019(seed: u64) -> (u64, Duration, usize) {
    let mut cluster = boot(180 + (seed % PARALLEL) as u8).await;
    let world = cluster.world.clone();
    let admin = cluster.admin_of(0);
    let initial = format!("s{seed}-initial");
    admin.set_secret("rot-key", &initial).await.unwrap();
    admin
        .apply(
            &blueprint(
                "rot",
                pod_json("fixture/web:1", 3, "gate-old"),
                Some(("ROT", "rot-key")),
            ),
            None,
            None,
        )
        .await
        .unwrap();
    world.set_cmd_exit(&["gate-old"], 0);
    support::wait_for(Duration::from_secs(60), "three ready", || {
        let a = admin.clone();
        async move {
            a.ready_instances("rot", "web")
                .await
                .map(|l| l.len() == 3)
                .unwrap_or(false)
        }
    })
    .await;
    let base = admin.get("/v1/secrets/rot-key").await.unwrap()["version"]
        .as_u64()
        .unwrap();
    let mut tasks = Vec::new();
    for client in 0..CLIENTS {
        let endpoint = cluster.admin_of(client % 5);
        tasks.push(tokio::spawn(async move {
            let mut got = Vec::new();
            for round in 0..ROTATIONS {
                let value = format!("s{seed}-c{client}-r{round}");
                let key = format!("rot-{seed}-{client}-{round}");
                let reply: Value = loop {
                    match endpoint
                        .client
                        .request::<Value>(
                            "PUT",
                            "/v1/secrets/rot-key",
                            Some(&json!({"value": value})),
                            &[("Idempotency-Key", &key)],
                        )
                        .await
                    {
                        Ok(v) => break v,
                        Err(e) if e.code == nabedra_container_apps::ErrorCode::Unavailable => {
                            tokio::time::sleep(Duration::from_millis(20)).await
                        }
                        Err(e) => panic!("seed {seed}: rotation failed: {e}"),
                    }
                };
                got.push((reply["version"].as_u64().expect("version in reply"), value));
            }
            got
        }));
    }
    let mut by_version: BTreeMap<u64, Vec<String>> = BTreeMap::new();
    for t in tasks {
        for (version, value) in t.await.unwrap() {
            by_version.entry(version).or_default().push(value);
        }
    }
    let acked = Instant::now();
    let total = CLIENTS * ROTATIONS;
    let expected: Vec<u64> = (base + 1..=base + total as u64).collect();
    let seen: Vec<u64> = by_version.keys().copied().collect();
    assert_eq!(seen, expected, "seed {seed}: versions not contiguous");
    assert!(
        by_version.values().all(|v| v.len() == 1),
        "seed {seed}: two successes share a version"
    );
    let stored = admin.get("/v1/secrets/rot-key").await.unwrap()["version"]
        .as_u64()
        .unwrap();
    assert_eq!(stored, base + total as u64, "seed {seed}: stored version");
    let final_value = by_version[&stored][0].clone();
    // Every instance ends on the highest version within grace (1 s) + 30 s per instance (3).
    let bound = Duration::from_secs(1 + 30 * 3);
    support::wait_for(bound, "all instances on the highest version", || {
        let w = world.clone();
        let a = admin.clone();
        let fv = final_value.clone();
        async move {
            let running = w.running_of("rot/web/");
            let ready = a.ready_instances("rot", "web").await.unwrap_or_default();
            running.len() == 3
                && ready.len() == 3
                && running.iter().all(|c| c.spec.env.get("ROT") == Some(&fv))
        }
    })
    .await;
    let took = acked.elapsed();
    cluster.shutdown_all().await;
    (seed, took, total)
}

#[tokio::test(flavor = "multi_thread", worker_threads = 12)]
#[ignore = "CON-019 simulated cluster: 50 seeds, 4 clients x 100 rotations"]
async fn con019_concurrent_rotations() {
    let mut worst = Duration::ZERO;
    for first in (0..SEEDS).step_by(PARALLEL as usize) {
        let tasks: Vec<_> = (first..(first + PARALLEL).min(SEEDS))
            .map(|s| tokio::spawn(trial019(s)))
            .collect();
        for t in tasks {
            let (seed, took, total) = t.await.unwrap();
            eprintln!(
                "CON-019 seed={seed} rotations={total} converged_after_last_ack_ms={}",
                took.as_millis()
            );
            worst = worst.max(took);
        }
    }
    eprintln!(
        "CON-019 TOTAL seeds={SEEDS} worst_convergence_ms={}",
        worst.as_millis()
    );
}
