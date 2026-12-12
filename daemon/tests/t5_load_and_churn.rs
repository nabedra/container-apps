//! T5 `load_and_churn` on the 1.1.0 `/v2` surface: three controllers and 200 worker machines,
//! 5,000 pods; eight clients issue 500 mixed mutations over 20 s (scale changes, machine labels,
//! machine drains) while the leader is killed and twenty workers restart; an autoscaled app is
//! driven by a square-wave CPU load the whole time.
//! Pass criteria declared in the plan: no capacity violation at any sampled moment; observed
//! state equals desired state within 60 s of the last mutation; admin API p99 under 1 s, not
//! counting requests answered `unavailable` during an election; the autoscaler stays inside
//! `min..max` and changes the count no more often than once per cooldown. Prints benchmarks P1
//! and P2 on `bench:` lines.
//!
//! What changed from 1.0.0 (why the old test failed): a joined worker serves no admin API any
//! more (only controllers answer `/v1/status`, which `Cluster::restart` waits for), and the
//! 1.0.0 surface it used (Blueprint apply, `scale`, `cordon`, `uncordon`, placement
//! selectors) is gone. Workers restart through `kill`/`start` (no wait for an admin API),
//! clients talk to controllers over `/v2`, `drain` takes the place of `cordon`, and the
//! autoscaler is an `Autoscale` policy on an app.
//!
//! The 200 workers are real `Node`s that joined as plain members: no Raft log, the real view
//! sync and machine reconciler over `FakeRuntime`.

#[path = "support/v2_autoscaling.rs"]
mod asc;
mod support;

use asc::*;
use serde_json::{Value, json};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use support::v2::*;
use support::{Rng, wait_until};

const MEMBERS: usize = 200;
const APPS: usize = 50;
const REPLICAS: u32 = 100; // 50 x 100 = 5,000 pods
/// Cooldown of the autoscaled app, both directions.
const COOLDOWN: Duration = Duration::from_secs(2);

/// Per-node loops at a pace 203 daemons in one process can sustain on 4 cores.
fn slow(cfg: &mut nabedra_container_apps::NodeConfig) {
    cfg.machine_reconcile_interval = Duration::from_millis(1_000);
    cfg.swim_period = Duration::from_millis(500);
    cfg.swim_probe_timeout = Duration::from_millis(200);
    cfg.view_poll_timeout = Duration::from_millis(2_000);
    cfg.status_retry = Duration::from_millis(500);
    cfg.resync_interval = Duration::from_secs(15);
    cfg.reschedule_delay = Duration::from_secs(10);
}

fn p99(mut v: Vec<Duration>) -> Duration {
    if v.is_empty() {
        return Duration::ZERO;
    }
    v.sort();
    v[((v.len() as f64) * 0.99).ceil() as usize - 1]
}

fn load_app(i: usize, cpu: f64, scale: u32) -> AppJson {
    asvc(&format!("a{i}"), cpu, 8).scale(scale)
}

/// Running containers per app prefix in the fake Docker: app -> slots.
fn running_slots(lab: &Lab, app: &str) -> Vec<u32> {
    let mut v: Vec<u32> = lab
        .c
        .world
        .running_of(&format!("{app}/main/"))
        .iter()
        .filter_map(|c| c.alloc()?.rsplit('/').next()?.parse().ok())
        .collect();
    v.sort();
    v
}

/// 203 daemons in one process hold about 90 descriptors each (databases, listeners, sockets,
/// proxies); the usual soft limit of 10,240 ends at node 114 with `unable to open database
/// file`. Raises the soft limit to the hard one, as a service manager does for a real daemon.
fn raise_fd_limit() {
    let mut l = libc::rlimit {
        rlim_cur: 0,
        rlim_max: 0,
    };
    // SAFETY: plain libc calls on a local struct.
    unsafe {
        assert_eq!(libc::getrlimit(libc::RLIMIT_NOFILE, &mut l), 0);
        l.rlim_cur = l.rlim_max.min(1 << 20);
        assert_eq!(
            libc::setrlimit(libc::RLIMIT_NOFILE, &l),
            0,
            "raise RLIMIT_NOFILE"
        );
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn load_and_churn() {
    raise_fd_limit();
    let lab = Lab::big(5, 3, MEMBERS, slow).await;
    let api = lab.api();

    // 40 pods per worker: 8,000 slots for 5,003 pods.
    let machines = api.list_all("/v2/machines", &[]).await;
    assert_eq!(machines.len(), 3 + MEMBERS);
    let min_cpu = machines
        .iter()
        .map(|m| m["resources"]["allocatable"]["cpu"].as_f64().unwrap())
        .fold(f64::MAX, f64::min);
    let cpu = ((min_cpu * 1000.0 / 40.0).floor()) / 1000.0;
    assert!(cpu > 0.0, "machines too small: {min_cpu} cores");

    // The autoscaled app is part of the load from the start: min 2, max 6, CPU target 50 %.
    let auto = with_scale(
        asvc("auto", cpu, 8),
        policy(2, 6, vec![r_cpu(50.0)], 2_000, 2_000),
    );

    // ── P2: place 5,000 pods on 200 machines ──
    let t0 = Instant::now();
    let mut batch: Vec<Value> = (0..APPS)
        .map(|i| load_app(i, cpu, REPLICAS).into())
        .collect();
    batch.push(auto.into());
    api.deploy_batch(batch).await.ok();
    let lab_ref = &lab;
    wait_until(
        Duration::from_secs(120),
        "5,002 pods placed",
        || async move {
            tokio::time::sleep(Duration::from_millis(250)).await;
            (lab_ref.c.world.running().len() == APPS * REPLICAS as usize + 2).then_some(())
        },
    )
    .await;
    let p2 = t0.elapsed();
    println!(
        "bench: P2 place_5000_pods_on_200_machines_seconds={:.2}",
        p2.as_secs_f64()
    );
    lab.wait_running("auto", 2, 60).await;

    // ── churn: 8 clients x ~63 mutations over 20 s, leader killed, 20 workers restart ──
    let leader = lab.leader().await;
    let keep: Vec<usize> = (0..3).filter(|i| *i != leader).collect();
    let timings: Arc<Mutex<Vec<(Instant, Duration, usize, &'static str, Option<String>)>>> =
        Arc::new(Mutex::new(Vec::with_capacity(500)));
    let stop = Arc::new(AtomicBool::new(false));
    let churn_start = Instant::now();
    let mut tasks = Vec::new();
    for k in 0..8usize {
        let v2 = lab.v2(keep[k % keep.len()]);
        let timings = timings.clone();
        // Drains hit workers 100..110, labels workers 100..120; none of them restarts.
        let ids: Vec<String> = (100..120).map(|i| lab.id(i)).collect();
        tasks.push(tokio::spawn(async move {
            let mut rng = Rng::new(0xC0FFEE + k as u64);
            let per = if k < 4 { 63 } else { 62 }; // 500 in all
            for n in 0..per {
                let t = Instant::now();
                let (route, r) = match n % 4 {
                    0 | 1 => {
                        let a = rng.below(APPS as u64) as usize;
                        let to = 90 + rng.below(11) as u32;
                        ("scale", v2.deploy(load_app(a, cpu, to)).await)
                    }
                    2 => {
                        let id = &ids[rng.below(10) as usize];
                        (
                            "drain",
                            v2.post(
                                &format!("/v2/machines/{id}:drain"),
                                json!({ "timeout": 120_000 }),
                            )
                            .await,
                        )
                    }
                    _ => {
                        let id = &ids[rng.below(ids.len() as u64) as usize];
                        (
                            "label",
                            v2.post(
                                &format!("/v2/machines/{id}:label"),
                                json!({ "labels": { "churn": n.to_string() } }),
                            )
                            .await,
                        )
                    }
                };
                let took = t.elapsed();
                let code = r.error().map(|e| e.code);
                timings.lock().unwrap().push((t, took, k, route, code));
                tokio::time::sleep(Duration::from_millis(320).saturating_sub(took)).await;
            }
        }));
    }
    // The capacity sampler reads through a controller that stays up.
    let sampler = {
        let v2 = lab.v2(keep[0]);
        let stop = stop.clone();
        tokio::spawn(async move {
            let mut violations: Vec<String> = Vec::new();
            let mut samples = 0u32;
            while !stop.load(Ordering::Relaxed) {
                let r = v2.get("/v2/machines?limit=1000").await;
                if r.status == 200 {
                    samples += 1;
                    for m in r.items() {
                        let a = &m["resources"]["available"];
                        if a["cpu"].as_f64().unwrap_or(0.0) < 0.0
                            || a["memory"].as_i64().unwrap_or(0) < 0
                            || a["disk"].as_i64().unwrap_or(0) < 0
                        {
                            violations.push(format!("machine {} available {a}", m["id"]));
                        }
                    }
                }
                tokio::time::sleep(Duration::from_millis(500)).await;
            }
            (violations, samples)
        })
    };
    // The square wave: 6 s high (4x the request), 6 s idle, for 30 s, polled through a
    // controller that stays up.
    let wave = {
        let v2 = lab.v2(keep[1 % keep.len()]);
        let world = lab.c.world.clone();
        let high = (cpu * 4000.0) as u64;
        tokio::spawn(async move {
            let mut changes: Vec<(Instant, u64)> = Vec::new();
            let mut last: Option<u64> = None;
            let mut out_of_bounds: Vec<u64> = Vec::new();
            let start = Instant::now();
            while start.elapsed() < Duration::from_secs(30) {
                let hi = (start.elapsed().as_secs() / 6) % 2 == 0;
                for n in 0..6 {
                    world.set_cpu(&format!("auto/main/{n}"), if hi { high } else { 0 });
                }
                let r = v2.app_status("auto").await;
                if r.status == 200 {
                    if let Some(n) = r.json["desired_pods"].as_u64() {
                        if !(2..=6).contains(&n) {
                            out_of_bounds.push(n);
                        }
                        if last != Some(n) {
                            if last.is_some() {
                                changes.push((Instant::now(), n));
                            }
                            last = Some(n);
                        }
                    }
                }
                tokio::time::sleep(Duration::from_millis(200)).await;
            }
            (changes, out_of_bounds)
        })
    };
    println!("bench: P1 churn_started");
    tokio::time::sleep(Duration::from_secs(5)).await;
    println!(
        "bench: P1 leader_kill_ms={} voter={leader}",
        churn_start.elapsed().as_millis()
    );
    let mut lab = lab;
    lab.c.kill(leader).await;
    for i in 180..200 {
        lab.c.kill(i).await;
    }
    tokio::time::sleep(Duration::from_secs(5)).await;
    for i in 180..200 {
        lab.c.start(i).await;
    }
    lab.c.start(leader).await;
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
    lab.wait_local(leader).await;

    // ── observed state equals desired state within 60 s of the last mutation ──
    let reader = lab.v2(keep[0]);
    let (lab_ref, reader_ref) = (&lab, &reader);
    wait_until(
        Duration::from_secs(60),
        "observed state equals desired state",
        || async move {
            tokio::time::sleep(Duration::from_millis(1_000)).await;
            for i in 0..APPS {
                let id = format!("a{i}");
                let s = reader_ref.app_status(&id).await;
                if s.status != 200 {
                    return None;
                }
                let s = s.json;
                let want = s["desired_pods"].as_u64()?;
                if s["running_pods"].as_u64()? != want
                    || s["pending_pods"].as_u64()? != 0
                    || !(90..=100).contains(&want)
                    || running_slots(lab_ref, &id) != (0..want as u32).collect::<Vec<_>>()
                {
                    return None;
                }
            }
            Some(())
        },
    )
    .await;
    let settled = last_mutation.elapsed();
    stop.store(true, Ordering::Relaxed);
    let (violations, samples) = sampler.await.expect("sampler");
    assert!(
        violations.is_empty(),
        "capacity violations at sampled moments: {violations:?}"
    );
    assert!(samples >= 5, "only {samples} samples taken");
    // One owner per pod: no slot runs twice in the fake Docker once the cluster settled.
    for i in 0..APPS {
        let slots = running_slots(&lab, &format!("a{i}"));
        let mut dedup = slots.clone();
        dedup.dedup();
        assert_eq!(slots, dedup, "a{i} runs a slot twice");
    }

    let timings = timings.lock().unwrap();
    let lat: Vec<_> = timings
        .iter()
        .filter(|(_, _, _, _, code)| code.as_deref() != Some("unavailable"))
        .map(|(_, took, _, _, _)| *took)
        .collect();
    let requests = lat.len();
    let api_p99 = p99(lat);
    for (started, took, client, route, code) in timings.iter() {
        println!(
            "bench: P1 request_start_ms={} client={client} route={route} result={code:?} latency_ms={}",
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

    // ── the autoscaler held its bounds and its cooldown through all of it ──
    let (changes, out_of_bounds) = wave.await.expect("wave");
    println!("bench: P1 autoscaler_changes={}", changes.len());
    assert!(
        out_of_bounds.is_empty(),
        "the autoscaler left min..max: {out_of_bounds:?}"
    );
    assert!(
        changes.iter().any(|w| w.1 > 2) && changes.len() >= 2,
        "the square wave did not move the autoscaler both ways: {changes:?}"
    );
    for w in changes.windows(2) {
        let gap = w[1].0 - w[0].0;
        assert!(
            gap + Duration::from_millis(400) >= COOLDOWN,
            "autoscaler changed twice within {gap:?} (cooldown {COOLDOWN:?})"
        );
    }

    // The plan's two timing bounds are asserted last so that a slow phase still shows what
    // the rest of the run did.
    assert!(
        api_p99 < Duration::from_secs(1),
        "P1: admin API p99 {api_p99:?}"
    );
    assert!(p2 < Duration::from_secs(60), "P2: placement took {p2:?}");
    lab.shutdown().await;
}
