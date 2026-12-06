//! T5 `load_and_churn` (plan, Tests): three voters and 200 member machines, 5,000 instances;
//! eight clients issue 500 mixed mutations over 20 s while the leader is killed and twenty
//! machines restart; then a square-wave metric drives the autoscaler.
//! Guarantees: G04 G05 G06. Pass criteria declared in the plan: no invariant violation at any
//! sampled commit; observed state equals desired state within 60 s of the last mutation;
//! admin API p99 under 1 s, not counting requests answered `unavailable` during an election;
//! the autoscaler stays inside `min_replicas..max_replicas` and changes replicas no more often
//! than once per cooldown. Prints benchmarks P1 and P2 on `bench:` lines.
//!
//! The 200 members are real `Node`s that joined as plain members: no Raft log, the real view
//! sync and machine reconciler over `FakeRuntime` (plan, Architecture).

mod support;

use nabedra_container_apps::ErrorCode;
use nabedra_container_apps::types::*;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use support::*;

const MEMBERS: usize = 200;
const APPS: usize = 10;
const PODS_PER_APP: usize = 5;
const REPLICAS: u32 = 100; // 10 x 5 x 100 = 5,000 instances

fn worker_placement() -> nabedra_container_apps::types::Placement {
    let mut labels = Labels::new();
    labels.insert("role".into(), "worker".into());
    nabedra_container_apps::types::Placement {
        selector: Some(MachineSelector {
            labels,
            architecture: None,
        }),
        strategy: Strategy::Spread,
        ..Default::default()
    }
}

fn load_blueprint(cpu: f64) -> Blueprint {
    let mut apps = Vec::new();
    for a in 0..APPS {
        let pods: Vec<(String, String)> = (0..PODS_PER_APP)
            .map(|p| (format!("p{p}"), format!("load/a{a}p{p}:1")))
            .collect();
        let spec: Vec<(&str, &str, u32, f64, &str)> = pods
            .iter()
            .map(|(n, i)| (n.as_str(), i.as_str(), REPLICAS, cpu, "4Mi"))
            .collect();
        let mut ap = app(&format!("a{a}"), &spec);
        ap.placement = worker_placement();
        apps.push(ap);
    }
    // One app-isolated app keeps G06 meaningful under load.
    let mut iso = app("iso", &[("i", "load/iso:1", 3, cpu, "4Mi")]);
    iso.placement = worker_placement();
    iso.placement.isolation = Isolation::App;
    apps.push(iso);
    Blueprint {
        apps,
        ..Default::default()
    }
}

fn check(c: &Committed) -> Result<(), String> {
    G05_NoOverCapacity(c)?;
    G04_SingleOwner(c)?;
    G06_IsolationHeld(c)
}

fn placed(c: &Committed) -> usize {
    c.instances
        .values()
        .map(|l| l.iter().filter(|i| i.machine.is_some()).count())
        .sum()
}

fn p99(mut v: Vec<Duration>) -> Duration {
    if v.is_empty() {
        return Duration::ZERO;
    }
    v.sort();
    v[((v.len() as f64) * 0.99).ceil() as usize - 1]
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn load_and_churn() {
    let mut c = Cluster::new(5).await;
    // Per-machine loops at a pace 203 daemons in one process can sustain on 4 cores.
    c.tweak = Some(|cfg| {
        cfg.machine_reconcile_interval = Duration::from_millis(1_000);
        cfg.swim_period = Duration::from_millis(500);
        cfg.swim_probe_timeout = Duration::from_millis(200);
        cfg.view_poll_timeout = Duration::from_millis(2_000);
        cfg.status_retry = Duration::from_millis(500);
        cfg.resync_interval = Duration::from_secs(15);
        cfg.reschedule_delay = Duration::from_secs(10);
    });
    for i in 0..3 + MEMBERS {
        let mut labels = Labels::new();
        labels.insert(
            "role".into(),
            if i < 3 { "control" } else { "worker" }.into(),
        );
        c.add_node(NodeOpts {
            labels,
            ..Default::default()
        })
        .await;
    }
    c.init(0).await;
    c.join(1).await;
    c.join(2).await;
    c.wait_voters(3).await;
    let token = c.join_token(Some("1h"), Some(MEMBERS as u32)).await;
    for i in 3..3 + MEMBERS {
        c.try_join(i, i % 3, &token)
            .await
            .unwrap_or_else(|e| panic!("join member {i}: {e}"));
        c.restart(i).await;
    }
    let admin = c.admin_of(0);
    wait_for(Duration::from_secs(120), "203 machines joined", || {
        let a = admin.clone();
        async move {
            a.machines()
                .await
                .map(|m| m.iter().filter(|m| m.joined && m.reachable).count() == 3 + MEMBERS)
                .unwrap_or(false)
        }
    })
    .await;

    // 40 slots per worker: 8,000 for 5,003 instances.
    let min_cpu = admin
        .machines()
        .await
        .unwrap()
        .iter()
        .map(|m| m.info.allocatable.cpu_milli)
        .min()
        .unwrap();
    let cpu = (min_cpu / 40) as f64 / 1000.0;
    let bp = load_blueprint(cpu);

    // ── P2: place 5,000 instances on 200 machines ──
    let t0 = Instant::now();
    admin.apply(&bp, None, None).await.expect("apply load");
    let all = wait_until(Duration::from_secs(120), "5,003 instances placed", || {
        let a = admin.clone();
        async move {
            tokio::time::sleep(Duration::from_millis(250)).await;
            let cm = read_committed(&a).await.ok()?;
            (placed(&cm) == (APPS * PODS_PER_APP) * REPLICAS as usize + 3).then_some(cm)
        }
    })
    .await;
    let p2 = t0.elapsed();
    println!(
        "bench: P2 place_5000_instances_on_200_machines_seconds={:.2}",
        p2.as_secs_f64()
    );
    hold("G05 G04 G06 after placement", check(&all));
    assert!(p2 < Duration::from_secs(60), "P2: placement took {p2:?}");

    // ── churn: 8 clients x ~63 mutations over 20 s, leader killed, 20 machines restart ──
    let timings = Arc::new(Mutex::new(Vec::with_capacity(500)));
    let violations: Arc<Mutex<Vec<String>>> = Default::default();
    let stop = Arc::new(std::sync::atomic::AtomicBool::new(false));
    // Clients and the sampler talk to members 3..11, which are never restarted.
    let mut tasks = Vec::new();
    for k in 0..8usize {
        let a = c.admin_of(3 + k);
        let timings = timings.clone();
        let ids: Vec<MachineId> = (100..120).map(|i| c.nodes[i].id()).collect();
        tasks.push(tokio::spawn(async move {
            let mut rng = Rng::new(0xC0FFEE + k as u64);
            let per = if k < 4 { 63 } else { 62 }; // 500 in all
            for n in 0..per {
                let app_i = rng.below(APPS as u64);
                let pod_i = rng.below(PODS_PER_APP as u64);
                let (app, pod) = (format!("a{app_i}"), format!("p{pod_i}"));
                let t = Instant::now();
                let (route, r) = match n % 4 {
                    0 | 1 => (
                        "scale",
                        a.scale(&app, &pod, 90 + rng.below(11) as u32).await,
                    ),
                    2 => {
                        let m = ids[rng.below(ids.len() as u64) as usize];
                        let act = if rng.chance(0.5) {
                            "cordon"
                        } else {
                            "uncordon"
                        };
                        (act, a.machine_action(m, act, serde_json::json!({})).await)
                    }
                    _ => {
                        let m = ids[rng.below(ids.len() as u64) as usize];
                        (
                            "label",
                            a.machine_action(
                                m,
                                "label",
                                serde_json::json!({ "labels": { "churn": n.to_string() } }),
                            )
                            .await,
                        )
                    }
                };
                let took = t.elapsed();
                let code = r.as_ref().err().map(|e| e.code);
                timings.lock().unwrap().push((t, took, k + 3, route, code));
                tokio::time::sleep(Duration::from_millis(320).saturating_sub(took)).await;
            }
        }));
    }
    let sampler = {
        let a = c.admin_of(11);
        let v = violations.clone();
        let stop = stop.clone();
        tokio::spawn(async move {
            let mut samples = 0u32;
            while !stop.load(std::sync::atomic::Ordering::Relaxed) {
                if let Ok(cm) = read_committed(&a).await {
                    samples += 1;
                    if let Err(e) = check(&cm) {
                        v.lock().unwrap().push(e);
                    }
                }
                tokio::time::sleep(Duration::from_millis(500)).await;
            }
            samples
        })
    };
    let churn_start = Instant::now();
    println!("bench: P1 churn_started");
    tokio::time::sleep(Duration::from_secs(5)).await;
    let leader = c.leader().await;
    println!(
        "bench: P1 leader_kill_ms={} voter={leader}",
        churn_start.elapsed().as_millis()
    );
    c.kill(leader).await;
    for i in 180..200 {
        c.kill(i).await;
    }
    tokio::time::sleep(Duration::from_secs(5)).await;
    for i in 180..200 {
        c.start(i).await;
    }
    c.start(leader).await;
    println!(
        "bench: P1 all_restarts_finished_ms={}",
        churn_start.elapsed().as_millis()
    );
    for t in tasks {
        t.await.expect("client task");
    }
    let last_mutation = Instant::now();
    println!(
        "bench: P1 churn_seconds={:.1} mutations=500",
        (last_mutation - churn_start).as_secs_f64()
    );

    // ── observed equals desired within 60 s of the last mutation ──
    let world = c.world.clone();
    wait_until(
        Duration::from_secs(60),
        "observed state equals desired state",
        || {
            let a = admin.clone();
            let w = world.clone();
            async move {
                let cm = read_committed(&a).await.ok()?;
                for ap in &cm.blueprint.apps {
                    for p in &ap.pods {
                        let l = cm.instances.get(&(ap.name.clone(), p.name.clone()))?;
                        if l.len() != p.replicas as usize || !l.iter().all(|i| i.is_ready()) {
                            return None;
                        }
                        let prefix = format!("{}/{}/", ap.name, p.name);
                        let mut running: Vec<String> = w
                            .running_of(&prefix)
                            .iter()
                            .filter_map(|k| k.alloc())
                            .collect();
                        running.sort();
                        running.dedup();
                        if running.len() != p.replicas as usize {
                            return None;
                        }
                    }
                }
                Some(())
            }
        },
    )
    .await;
    let settled = last_mutation.elapsed();
    stop.store(true, std::sync::atomic::Ordering::Relaxed);
    let samples = sampler.await.expect("sampler");
    let v = violations.lock().unwrap().clone();
    assert!(
        v.is_empty(),
        "invariant violations at sampled commits: {v:?}"
    );
    assert!(samples >= 5, "only {samples} samples taken");
    let timings = timings.lock().unwrap();
    let lat: Vec<_> = timings
        .iter()
        .filter(|(_, _, _, _, code)| *code != Some(ErrorCode::Unavailable))
        .map(|(_, took, _, _, _)| *took)
        .collect();
    let requests = lat.len();
    let api_p99 = p99(lat);
    for (started, took, member, route, code) in timings.iter() {
        println!(
            "bench: P1 request_start_ms={} member={member} route={route} result={code:?} latency_ms={}",
            started.saturating_duration_since(churn_start).as_millis(),
            took.as_millis()
        );
    }
    println!(
        "bench: P1 api_p99_ms={} requests={} settled_after_last_mutation_seconds={:.1} samples={samples}",
        api_p99.as_millis(),
        requests,
        settled.as_secs_f64()
    );
    drop(timings);
    assert!(
        api_p99 < Duration::from_secs(1),
        "P1: admin API p99 {api_p99:?}"
    );

    // ── square-wave metric drives the autoscaler ──
    let mut auto = app("auto", &[("w", "load/auto:1", 2, cpu, "4Mi")]);
    auto.placement = worker_placement();
    auto.pods[0].autoscaling = Some(Autoscaling {
        min_replicas: 2,
        max_replicas: 6,
        metrics: vec![Metric::Cpu { target: 0.5 }],
        cooldown: "2s".into(),
        ..Default::default()
    });
    let mut bp2 = admin.blueprint().await.unwrap();
    bp2.apps.push(auto);
    admin
        .apply(&bp2, None, None)
        .await
        .expect("apply autoscaled app");
    let cooldown = Duration::from_secs(2);
    let high = (cpu * 1000.0 * 4.0) as u64;
    let mut changes: Vec<(Instant, u32)> = Vec::new();
    let mut last: Option<u32> = None;
    let wave = Instant::now();
    while wave.elapsed() < Duration::from_secs(24) {
        let phase_high = (wave.elapsed().as_secs() / 6) % 2 == 0;
        for n in 0..6 {
            world.set_cpu(&format!("auto/w/{n}"), if phase_high { high } else { 0 });
        }
        if let Ok(b) = admin.blueprint().await {
            if let Some(p) = b
                .apps
                .iter()
                .find(|a| a.name == "auto")
                .and_then(|a| a.pods.first())
            {
                assert!(
                    (2..=6).contains(&p.replicas),
                    "autoscaler left min..max: {}",
                    p.replicas
                );
                if last != Some(p.replicas) {
                    if last.is_some() {
                        changes.push((Instant::now(), p.replicas));
                    }
                    last = Some(p.replicas);
                }
            }
        }
        tokio::time::sleep(Duration::from_millis(200)).await;
    }
    println!("bench: P1 autoscaler_changes={}", changes.len());
    assert!(
        changes.iter().any(|w| w.1 > 2) && changes.len() >= 2,
        "the square wave did not move the autoscaler both ways: {changes:?}"
    );
    for w in changes.windows(2) {
        let gap = w[1].0 - w[0].0;
        assert!(
            gap + Duration::from_millis(400) >= cooldown,
            "autoscaler changed twice within {gap:?} (cooldown {cooldown:?})"
        );
    }

    c.shutdown_all().await;
}
