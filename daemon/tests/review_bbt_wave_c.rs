//! Beta blocker wave C tester harness (2026-12-07): COR-101, IDM-013, FT-029, COR-019, FT-036
//! against the in-process cluster. Run each test once.

mod support;

use axum::{Json, Router, extract::State, http::StatusCode, routing::post};
use nabedra_container_apps::ErrorCode;
use nabedra_container_apps::types::*;
use serde_json::{Value, json};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use support::*;

fn now_ms() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_millis() as i64
}

async fn cluster_of(
    id: u8,
    voters_and_members: usize,
    tweak: Option<fn(&mut nabedra_container_apps::NodeConfig)>,
) -> Cluster {
    let mut cluster = Cluster::new(id).await;
    cluster.tweak = tweak;
    for _ in 0..voters_and_members {
        cluster.add_node(NodeOpts::default()).await;
    }
    cluster.init(0).await;
    for i in 1..voters_and_members {
        cluster.join(i).await;
    }
    cluster.wait_voters(3).await;
    cluster
}

// ───────────────────────────── COR-101 ─────────────────────────────

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor101_manual_cron_run() {
    let cluster = cluster_of(71, 3, None).await;
    let leader = cluster.leader().await;
    let admin = cluster.admin_of(leader);
    let world = cluster.world.clone();
    world.exit_after("fixtures/quick", 0, Duration::from_millis(100));
    world.exit_after("fixtures/bad", 1, Duration::from_millis(100));
    let quick = Job {
        name: "quick".into(),
        image: "fixtures/quick:1".into(),
        ..Default::default()
    };
    let bad = Job {
        name: "bad".into(),
        image: "fixtures/bad:1".into(),
        retries: 1,
        ..Default::default()
    };
    const N: usize = 20;
    let mut crons = Vec::new();
    for i in 0..N {
        crons.push(Cron {
            name: format!("annual-{i}"),
            job: "quick".into(),
            schedule: "0 0 1 1 *".into(),
            ..Default::default()
        });
        crons.push(Cron {
            name: format!("minute-{i}"),
            job: "quick".into(),
            schedule: "* * * * *".into(),
            ..Default::default()
        });
    }
    crons.push(Cron {
        name: "retry".into(),
        job: "bad".into(),
        schedule: "0 0 1 1 *".into(),
        ..Default::default()
    });
    admin
        .apply(
            &Blueprint {
                apps: vec![App {
                    name: "cor101".into(),
                    jobs: vec![quick, bad],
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
    let base = "/v1/apps/cor101";
    // annual crons: run creates a run within 1 s, completes; history lists exactly that run.
    let mut max_ms = 0u128;
    for i in 0..N {
        let t = Instant::now();
        let r = admin
            .post(&format!("{base}/crons/annual-{i}:run"), json!({}))
            .await
            .unwrap();
        let ms = t.elapsed().as_millis();
        max_ms = max_ms.max(ms);
        let id = r["id"].as_str().unwrap().to_string();
        assert!(ms < 1000, "run took {ms} ms");
        wait_until(LONG, "manual run succeeded", || async {
            let run = admin.get(&format!("{base}/jobs/{id}")).await.ok()?;
            (run["state"] == "succeeded").then_some(())
        })
        .await;
        let hist = admin
            .list_all(&format!("{base}/crons/annual-{i}/history"))
            .await
            .unwrap();
        assert_eq!(hist.len(), 1, "annual-{i} history {hist:?}");
        assert_eq!(hist[0]["run"], id);
        assert_eq!(hist[0]["manual"], true);
    }
    eprintln!(
        "COR101 annual: {N} crons, run latency max {max_ms} ms, history exactly 1 each, manual=true"
    );
    // retries: manual run of a failing job follows retries.
    let r = admin
        .post(&format!("{base}/crons/retry:run"), json!({}))
        .await
        .unwrap();
    let id = r["id"].as_str().unwrap().to_string();
    let run = wait_until(LONG, "retry run failed", || async {
        let run = admin.get(&format!("{base}/jobs/{id}")).await.ok()?;
        (run["state"] == "failed" && run["attempt"] == 2).then_some(run)
    })
    .await;
    eprintln!("COR101 retries: manual run of retries=1 failing job ended {run}");
    // minute crons: run at second 30; the next occurrence still fires.
    wait_until(Duration::from_secs(80), "second 30 of a minute", || async {
        let s = (now_ms() / 1000) % 60;
        (s == 30).then_some(())
    })
    .await;
    let minute_start = now_ms() / 60_000 * 60_000;
    let mut ids = Vec::new();
    for i in 0..N {
        let r = admin
            .post(&format!("{base}/crons/minute-{i}:run"), json!({}))
            .await
            .unwrap();
        ids.push(r["id"].as_str().unwrap().to_string());
    }
    let next = minute_start + 60_000;
    let wait = (next + 5_000 + 100 - now_ms()).max(0) as u64;
    tokio::time::sleep(Duration::from_millis(wait)).await;
    for i in 0..N {
        let hist = admin
            .list_all(&format!("{base}/crons/minute-{i}/history"))
            .await
            .unwrap();
        let in_minute: Vec<_> = hist
            .iter()
            .filter(|h| {
                h["scheduled_at"].as_i64().unwrap() > minute_start
                    && h["scheduled_at"].as_i64().unwrap() <= next
            })
            .collect();
        assert_eq!(in_minute.len(), 2, "minute-{i} history in minute: {hist:?}");
        let manual: Vec<_> = in_minute.iter().filter(|h| h["manual"] == true).collect();
        let occ: Vec<_> = in_minute.iter().filter(|h| h["manual"] != true).collect();
        assert_eq!(manual.len(), 1);
        assert_eq!(manual[0]["run"], ids[i]);
        assert_eq!(occ.len(), 1, "minute-{i}");
        assert_eq!(occ[0]["scheduled_at"], next);
        assert!(
            occ[0]["run"].is_string(),
            "scheduled occurrence did not start: {hist:?}"
        );
    }
    eprintln!(
        "COR101 minute: {N} crons: manual at s=30 plus occurrence at next minute, both started"
    );
    // Ids: sample.
    eprintln!(
        "COR101 sample manual id {} ; occurrence id format check",
        ids[0]
    );
    let mut cluster = cluster;
    cluster.shutdown_all().await;
}

// ───────────────────────────── IDM-013 ─────────────────────────────

#[derive(Clone)]
struct Sink(Arc<Mutex<Vec<Value>>>);

async fn sink(State(s): State<Sink>, Json(events): Json<Vec<Event>>) -> StatusCode {
    for e in events {
        s.0.lock().unwrap().push(e.data);
    }
    StatusCode::NO_CONTENT
}

fn pod_for(name: &str, label: &str) -> Pod {
    Pod {
        name: name.into(),
        image: "fixture/scale-event:1".into(),
        replicas: 1,
        placement: Some(Placement {
            selector: Some(MachineSelector {
                labels: [("capacity-label".into(), label.into())].into(),
                ..Default::default()
            }),
            ..Default::default()
        }),
        ..Default::default()
    }
}

async fn capacity_events(admin: &Admin) -> Vec<(String, Value)> {
    admin
        .events(0, &[])
        .await
        .unwrap()
        .into_iter()
        // `capacity.needed` (1.1.0) is announced on its own timer (grace, growth, repeat) and
        // says nothing about the 1.0.0 request rows this test repeats calls on.
        .filter(|e| e.event_type.starts_with("capacity.") && e.event_type != "capacity.needed")
        .map(|e| (e.event_type, e.data))
        .collect()
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn idm013_repeat_ack_fail() {
    let mut cluster = Cluster::new(72).await;
    for i in 0..4 {
        let opts = if i == 3 {
            NodeOpts {
                labels: [("capacity-label".into(), "fulfilled".into())].into(),
                ..Default::default()
            }
        } else {
            NodeOpts::default()
        };
        cluster.add_node(opts).await;
    }
    cluster.init(0).await;
    cluster.join(1).await;
    cluster.join(2).await;
    cluster.wait_voters(3).await;
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let deliveries = Sink(Arc::new(Mutex::new(Vec::new())));
    let d2 = deliveries.clone();
    let handler = tokio::spawn(async move {
        axum::serve(
            listener,
            Router::new().route("/expand", post(sink)).with_state(d2),
        )
        .await
        .unwrap();
    });
    let leader = cluster.leader().await;
    let admin = cluster.admin_of(leader);
    let bp = Blueprint {
        autoscaling: vec![MachineAutoscaling {
            name: "pool".into(),
            max_machines: 6,
            on_expand: Some(Webhook {
                name: "expand".into(),
                url: format!("http://{addr}/expand"),
                ..Default::default()
            }),
            ..Default::default()
        }],
        apps: vec![App {
            name: "idm013".into(),
            pods: vec![
                pod_for("fulfilled", "fulfilled"),
                pod_for("failed", "unavailable"),
            ],
            ..Default::default()
        }],
        ..Default::default()
    };
    admin.apply(&bp, None, None).await.unwrap();
    let (ful, fai, token) = wait_until(LONG, "two capacity requests delivered", || async {
        let d = deliveries.0.lock().unwrap();
        let find = |pod: &str| {
            d.iter()
                .find(|x| {
                    x["kind"] == "expand" && x["instance"].as_str().is_some_and(|i| i.contains(pod))
                })
                .cloned()
        };
        let (a, b) = (find("fulfilled")?, find("failed")?);
        Some((
            a["request"].as_str()?.to_string(),
            b["request"].as_str()?.to_string(),
            a["join_token"].as_str()?.to_string(),
        ))
    })
    .await;
    admin
        .post("/v1/autoscaling/pool:pause", Value::Null)
        .await
        .unwrap();
    let a0 = cluster.admin_of((leader + 1) % 3);
    let a1 = cluster.admin_of((leader + 2) % 3);
    let route = |id: &str, act: &str| format!("/v1/autoscaling/requests/{id}:{act}");
    let state = |id: String| {
        let a = admin.clone();
        async move {
            a.get(&format!("/v1/autoscaling/requests/{id}"))
                .await
                .unwrap()
        }
    };
    // Request 1 (failed pod): ack twice (other machine), fail, fail again through another, ack after fail.
    admin
        .post(&route(&fai, "acknowledge"), Value::Null)
        .await
        .unwrap();
    let r_ack = state(fai.clone()).await;
    assert_eq!(r_ack["state"], "acknowledged");
    let ev_after_first_ack = capacity_events(&admin).await.len();
    let reqs_before = admin.list_all("/v1/autoscaling/requests").await.unwrap();
    let again = a0.post(&route(&fai, "acknowledge"), Value::Null).await;
    assert!(again.is_ok(), "repeat ack must succeed: {again:?}");
    assert_eq!(
        state(fai.clone()).await,
        r_ack,
        "repeat ack changed the row"
    );
    admin
        .post(&route(&fai, "fail"), json!({"reason":"first reason"}))
        .await
        .unwrap();
    let failed = state(fai.clone()).await;
    assert_eq!(failed["state"], "failed");
    assert_eq!(failed["reason"], "first reason");
    let events_after_fail = capacity_events(&admin).await;
    // Leader change between the two calls.
    let mut cluster = cluster;
    cluster.kill(leader).await;
    let new_leader = cluster.leader().await;
    assert_ne!(new_leader, leader);
    let nadmin = cluster.admin_of(new_leader);
    let other = (0..3).find(|i| *i != leader && *i != new_leader).unwrap();
    let oadmin = cluster.admin_of(other);
    for (who, act, body) in [
        (&nadmin, "fail", json!({"reason":"second reason"})),
        (&oadmin, "fail", json!({"reason":"third reason"})),
        (&oadmin, "acknowledge", Value::Null),
    ] {
        let res = who.post(&route(&fai, act), body).await;
        assert_eq!(
            code(&res),
            Some(ErrorCode::Conflict),
            "{act} on failed: {res:?}"
        );
    }
    let still = nadmin
        .get(&format!("/v1/autoscaling/requests/{fai}"))
        .await
        .unwrap();
    assert_eq!(still["state"], "failed");
    assert_eq!(still["reason"], "first reason");
    eprintln!(
        "IDM013 repeat ack ok; repeat fail/late ack after failed = conflict across leader change; reason kept: {still}"
    );
    // Request 2: fulfilled by join, then ack and fail conflict.
    nadmin
        .post(&route(&ful, "acknowledge"), Value::Null)
        .await
        .unwrap();
    let machine = cluster.try_join(3, new_leader, &token).await.unwrap();
    cluster.restart(3).await;
    cluster.wait_joined(machine).await;
    wait_until(LONG, "request fulfilled", || async {
        let r = nadmin
            .get(&format!("/v1/autoscaling/requests/{ful}"))
            .await
            .ok()?;
        (r["state"] == "fulfilled").then_some(r)
    })
    .await;
    let fulfilled = nadmin
        .get(&format!("/v1/autoscaling/requests/{ful}"))
        .await
        .unwrap();
    let before_events = capacity_events(&nadmin).await;
    let before_list = nadmin.list_all("/v1/autoscaling/requests").await.unwrap();
    for (act, body) in [
        ("acknowledge", Value::Null),
        ("fail", json!({"reason":"late"})),
    ] {
        for who in [&nadmin, &oadmin] {
            let res = who.post(&route(&ful, act), body.clone()).await;
            assert_eq!(
                code(&res),
                Some(ErrorCode::Conflict),
                "{act} on fulfilled: {res:?}"
            );
        }
    }
    assert_eq!(
        nadmin
            .get(&format!("/v1/autoscaling/requests/{ful}"))
            .await
            .unwrap(),
        fulfilled
    );
    assert_eq!(
        capacity_events(&nadmin).await.len(),
        before_events.len(),
        "events grew on repeats"
    );
    assert_eq!(
        nadmin
            .list_all("/v1/autoscaling/requests")
            .await
            .unwrap()
            .len(),
        before_list.len()
    );
    assert!(events_after_fail.len() >= ev_after_first_ack);
    assert_eq!(reqs_before.len(), 2, "requests in flight {reqs_before:?}");
    eprintln!("IDM013 fulfilled: ack/fail answer conflict, state unchanged: {fulfilled}");
    handler.abort();
    cluster.shutdown_all().await;
}

// ───────────────────────────── FT-029 ─────────────────────────────

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft029_unreachable_attempt_unknown() {
    let mut cluster = Cluster::new(73).await;
    for _ in 0..5 {
        cluster.add_node(NodeOpts::default()).await;
    }
    cluster.init(0).await;
    for i in 1..5 {
        cluster.join(i).await;
    }
    cluster.wait_voters(3).await;
    let leader = cluster.leader().await;
    let admin = cluster.admin_of(leader);
    let machines = admin.machines().await.unwrap();
    let voters = cluster.voters().await;
    let members: Vec<usize> = (0..5)
        .filter(|i| !voters.contains(&cluster.nodes[*i].id()))
        .collect();
    eprintln!("FT029 voters {:?} members {:?}", voters, members);
    assert_eq!(members.len(), 2);
    for i in 0..5 {
        if !members.contains(&i) {
            admin
                .post(
                    &format!("/v1/machines/{}:cordon", cluster.nodes[i].id()),
                    Value::Null,
                )
                .await
                .unwrap();
        }
    }
    let _ = machines;
    let job = Job {
        name: "slow".into(),
        image: "fixtures/forever:1".into(),
        retries: 1,
        timeout: Some("4s".into()),
        ..Default::default()
    };
    admin
        .apply(
            &Blueprint {
                apps: vec![App {
                    name: "ft029".into(),
                    jobs: vec![job],
                    ..Default::default()
                }],
                ..Default::default()
            },
            None,
            None,
        )
        .await
        .unwrap();
    let base = "/v1/apps/ft029/jobs";
    let r = admin
        .post(
            base,
            json!({"name":"slow","image":"fixtures/forever:1","retries":1,"timeout":"4s"}),
        )
        .await
        .unwrap();
    let id = r["id"].as_str().unwrap().to_string();
    let run = wait_until(LONG, "running", || async {
        let run = admin.get(&format!("{base}/{id}")).await.ok()?;
        (run["state"] == "running").then_some(run)
    })
    .await;
    eprintln!("FT029 precondition run {run}");
    let alloc_calls = cluster.world.running();
    let host = alloc_calls
        .iter()
        .find(|c| c.alloc().is_some_and(|a| a.contains(&id)))
        .expect("container of the run")
        .machine;
    assert!(
        members.contains(&host),
        "attempt on node {host}, not a member"
    );
    // Cut the member off.
    let t0 = Instant::now();
    cluster.partition(host);
    let hid = cluster.nodes[host].id();
    let mut log = Vec::new();
    let mut committed_at = None;
    let mut healed = false;
    loop {
        let t = t0.elapsed();
        let reach = admin
            .machine(hid)
            .await
            .map(|m| m.reachable)
            .unwrap_or(true);
        if !reach && committed_at.is_none() {
            committed_at = Some(t);
        }
        let run = admin.get(&format!("{base}/{id}")).await.unwrap();
        let minst = admin
            .get(&format!("/v1/machines/{hid}"))
            .await
            .ok()
            .map(|m| m["instances"].clone());
        log.push(format!(
            "t={:?} reachable={reach} run_state={} attempt={} alloc_listed={}",
            t,
            run["state"],
            run["attempt"],
            minst
                .as_ref()
                .map(|v| v.to_string().contains(&id))
                .unwrap_or(false)
        ));
        if let Some(c) = committed_at {
            if t - c >= Duration::from_secs(8) && !healed {
                cluster.heal(host);
                healed = true;
                log.push(format!("t={:?} HEAL", t));
            }
            if healed && t - c >= Duration::from_secs(20) {
                break;
            }
        }
        if t > Duration::from_secs(120) {
            break;
        }
        tokio::time::sleep(Duration::from_millis(500)).await;
    }
    for l in &log {
        eprintln!("FT029 {l}");
    }
    let final_run = admin.get(&format!("{base}/{id}")).await.unwrap();
    eprintln!("FT029 final {final_run}");
    cluster.shutdown_all().await;
}

// ───────────────────────────── COR-019 ─────────────────────────────

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor019_leave_preempts_job() {
    let mut cluster = Cluster::new(74).await;
    for _ in 0..4 {
        cluster.add_node(NodeOpts::default()).await;
    }
    cluster.init(0).await;
    for i in 1..4 {
        cluster.join(i).await;
    }
    cluster.wait_voters(3).await;
    let leader = cluster.leader().await;
    let admin = cluster.admin_of(leader);
    let voters = cluster.voters().await;
    let member = (0..4)
        .find(|i| !voters.contains(&cluster.nodes[*i].id()))
        .unwrap();
    let mid = cluster.nodes[member].id();
    for i in 0..4 {
        if i != member {
            admin
                .post(
                    &format!("/v1/machines/{}:cordon", cluster.nodes[i].id()),
                    Value::Null,
                )
                .await
                .unwrap();
        }
    }
    let job = Job {
        name: "forever".into(),
        image: "fixtures/forever:1".into(),
        ..Default::default()
    };
    admin
        .apply(
            &Blueprint {
                apps: vec![App {
                    name: "cor019".into(),
                    jobs: vec![job],
                    ..Default::default()
                }],
                ..Default::default()
            },
            None,
            None,
        )
        .await
        .unwrap();
    let base = "/v1/apps/cor019/jobs";
    let r = admin
        .post(base, json!({"name":"forever","image":"fixtures/forever:1"}))
        .await
        .unwrap();
    let id = r["id"].as_str().unwrap().to_string();
    wait_until(LONG, "running on the member", || async {
        let run = admin.get(&format!("{base}/{id}")).await.ok()?;
        (run["state"] == "running").then_some(())
    })
    .await;
    for i in 0..4 {
        if i != member {
            admin
                .post(
                    &format!("/v1/machines/{}:uncordon", cluster.nodes[i].id()),
                    Value::Null,
                )
                .await
                .unwrap();
        }
    }
    let on = cluster
        .world
        .running()
        .iter()
        .find(|c| c.alloc().is_some_and(|a| a.contains(&id)))
        .map(|c| c.machine);
    eprintln!("COR019 attempt 1 running on node {on:?}; member node {member}");
    assert_eq!(on, Some(member));
    let t0 = Instant::now();
    admin
        .post(&format!("/v1/machines/{mid}:leave"), json!({}))
        .await
        .unwrap();
    eprintln!("COR019 leave issued");
    let mut last = String::new();
    let mut last_leader = String::new();
    let mut stop_at = None;
    let mut second_at = None;
    let mut removed_at = None;
    while t0.elapsed() < Duration::from_secs(12 * 60 + 30) {
        let t = t0.elapsed();
        let run = admin.get(&format!("{base}/{id}")).await.unwrap();
        let lid = format!(
            "{:?}",
            cluster
                .admin_of(leader)
                .status()
                .await
                .ok()
                .and_then(|s| s.leader)
        );
        if lid != last_leader {
            eprintln!("COR019 t={t:?} LEADER {lid}");
            last_leader = lid;
        }
        let cur = format!("state={} attempt={}", run["state"], run["attempt"]);
        if cur != last {
            eprintln!("COR019 t={:?} {cur} {run}", t);
            last = cur;
        }
        if stop_at.is_none()
            && !cluster
                .world
                .running()
                .iter()
                .any(|c| c.machine == member && c.alloc().is_some_and(|a| a.contains(&id)))
        {
            stop_at = Some(t);
            eprintln!("COR019 t={t:?} container of attempt 1 no longer running on member");
        }
        if second_at.is_none() && run["attempt"].as_u64() == Some(2) && run["state"] == "running" {
            second_at = Some(t);
            let on2 = cluster
                .world
                .running()
                .iter()
                .find(|c| c.alloc().is_some_and(|a| a.contains(&id)))
                .map(|c| c.machine);
            eprintln!("COR019 t={t:?} attempt 2 running on node {on2:?}");
        }
        if removed_at.is_none() && admin.machine(mid).await.is_err() {
            removed_at = Some(t);
            eprintln!("COR019 t={t:?} member removed from the cluster");
        }
        if removed_at.is_some() && second_at.is_some() {
            break;
        }
        tokio::time::sleep(Duration::from_secs(1)).await;
    }
    let final_run = admin.get(&format!("{base}/{id}")).await.unwrap();
    eprintln!(
        "COR019 summary stop={stop_at:?} second_attempt={second_at:?} removed={removed_at:?} final={final_run}"
    );
    cluster.shutdown_all().await;
}

// ───────────────────────────── FT-036 ─────────────────────────────

async fn sample(
    cluster: &Cluster,
    nodes: &[usize],
    phase: &str,
    round: usize,
    out: &mut Vec<String>,
) {
    for &i in nodes {
        let t = Instant::now();
        let r = tokio::time::timeout(
            Duration::from_secs(5),
            cluster.nodes[i].admin().get("/v1/local/status"),
        )
        .await;
        let ms = t.elapsed().as_millis();
        let line = match r {
            Ok(Ok(v)) => format!(
                "{phase} round={round} node={i} ms={ms} role={} leader_addr={} view_age_ms={} leader={}",
                v["role"], v["leader_addr"], v["view_age_ms"], v["leader"]
            ),
            Ok(Err(e)) => format!("{phase} round={round} node={i} ms={ms} ERROR {e}"),
            Err(_) => format!("{phase} round={round} node={i} TIMEOUT"),
        };
        eprintln!("FT036 {line}");
        out.push(line);
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft036_local_status() {
    let mut cluster = Cluster::new(75).await;
    for _ in 0..5 {
        cluster.add_node(NodeOpts::default()).await;
    }
    cluster.init(0).await;
    for i in 1..5 {
        cluster.join(i).await;
    }
    cluster.wait_voters(3).await;
    let voters = cluster.voters().await;
    let vidx: Vec<usize> = (0..5)
        .filter(|i| voters.contains(&cluster.nodes[*i].id()))
        .collect();
    let midx: Vec<usize> = (0..5).filter(|i| !vidx.contains(i)).collect();
    eprintln!("FT036 voters {vidx:?} members {midx:?}");
    let mut out = Vec::new();
    sample(&cluster, &[0, 1, 2, 3, 4], "baseline", 0, &mut out).await;
    // Phase 1: stop 2 voters (keep the first voter that is alive).
    let (alive_v, dead_v) = (vidx[0], vec![vidx[1], vidx[2]]);
    for d in &dead_v {
        cluster.kill(*d).await;
    }
    let running: Vec<usize> = (0..5).filter(|i| !dead_v.contains(i)).collect();
    let _ = alive_v;
    let phase_len = std::env::var("FT036_SECS")
        .ok()
        .and_then(|s| s.parse().ok())
        .unwrap_or(300u64);
    let start = Instant::now();
    let mut round = 0;
    while start.elapsed() < Duration::from_secs(phase_len) {
        round += 1;
        sample(&cluster, &running, "phase1", round, &mut out).await;
        tokio::time::sleep(Duration::from_secs(10)).await;
    }
    for d in &dead_v {
        cluster.restart(*d).await;
    }
    cluster.wait_voters(3).await;
    cluster.leader().await;
    // Phase 2: one member cut off from every voter.
    let cut = midx[0];
    cluster.partition(cut);
    let start = Instant::now();
    round = 0;
    while start.elapsed() < Duration::from_secs(phase_len) {
        round += 1;
        sample(
            &cluster,
            &(0..5).collect::<Vec<_>>(),
            "phase2",
            round,
            &mut out,
        )
        .await;
        tokio::time::sleep(Duration::from_secs(10)).await;
    }
    cluster.heal(cut);
    let txt = out.join("\n");
    let dir = std::env::var("BBT_OUT").unwrap_or_else(|_| "/tmp".into());
    std::fs::write(format!("{dir}/ft036-samples.txt"), txt).unwrap();
    cluster.shutdown_all().await;
}

// FT-029 part 2: the machine's own report ends the attempt; removal ends it too.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft029b_report_and_removal() {
    let mut cluster = Cluster::new(76).await;
    for _ in 0..5 {
        cluster.add_node(NodeOpts::default()).await;
    }
    cluster.init(0).await;
    for i in 1..5 {
        cluster.join(i).await;
    }
    cluster.wait_voters(3).await;
    let leader = cluster.leader().await;
    let admin = cluster.admin_of(leader);
    let voters = cluster.voters().await;
    let members: Vec<usize> = (0..5)
        .filter(|i| !voters.contains(&cluster.nodes[*i].id()))
        .collect();
    for i in 0..5 {
        if !members.contains(&i) {
            admin
                .post(
                    &format!("/v1/machines/{}:cordon", cluster.nodes[i].id()),
                    Value::Null,
                )
                .await
                .unwrap();
        }
    }
    cluster
        .world
        .exit_after("fixtures/exits", 0, Duration::from_secs(6));
    let base = "/v1/apps/ft029b/jobs";
    let jobs = vec![
        Job {
            name: "exits".into(),
            image: "fixtures/exits:1".into(),
            retries: 1,
            ..Default::default()
        },
        Job {
            name: "stays".into(),
            image: "fixtures/stays:1".into(),
            retries: 1,
            ..Default::default()
        },
    ];
    admin
        .apply(
            &Blueprint {
                apps: vec![App {
                    name: "ft029b".into(),
                    jobs,
                    ..Default::default()
                }],
                ..Default::default()
            },
            None,
            None,
        )
        .await
        .unwrap();
    // A: the container exits (0) while its machine is cut off; the report after the heal is the outcome.
    let r = admin
        .post(
            base,
            json!({"name":"exits","image":"fixtures/exits:1","retries":1}),
        )
        .await
        .unwrap();
    let id = r["id"].as_str().unwrap().to_string();
    wait_until(LONG, "A running", || async {
        (admin.get(&format!("{base}/{id}")).await.ok()?["state"] == "running").then_some(())
    })
    .await;
    let host = cluster
        .world
        .running()
        .iter()
        .find(|c| c.alloc().is_some_and(|a| a.contains(&id)))
        .unwrap()
        .machine;
    let t0 = Instant::now();
    cluster.partition(host);
    let mut healed = false;
    let mut log = Vec::new();
    loop {
        let t = t0.elapsed();
        let run = admin.get(&format!("{base}/{id}")).await.unwrap();
        let exited = !cluster
            .world
            .running()
            .iter()
            .any(|c| c.alloc().is_some_and(|a| a.contains(&id)));
        log.push(format!(
            "A t={t:?} state={} attempt={} container_exited={exited}",
            run["state"], run["attempt"]
        ));
        if t > Duration::from_secs(12) && !healed {
            cluster.heal(host);
            healed = true;
            log.push(format!("A t={t:?} HEAL"));
        }
        if healed && (run["state"] == "succeeded" || t > Duration::from_secs(40)) {
            break;
        }
        tokio::time::sleep(Duration::from_millis(500)).await;
    }
    for l in &log {
        eprintln!("FT029b {l}");
    }
    let fin = admin.get(&format!("{base}/{id}")).await.unwrap();
    eprintln!("FT029b A final {fin}");
    // B: the machine is removed while cut off: attempt 2 starts elsewhere.
    let r = admin
        .post(
            base,
            json!({"name":"stays","image":"fixtures/stays:1","retries":1}),
        )
        .await
        .unwrap();
    let id = r["id"].as_str().unwrap().to_string();
    wait_until(LONG, "B running", || async {
        (admin.get(&format!("{base}/{id}")).await.ok()?["state"] == "running").then_some(())
    })
    .await;
    let host = cluster
        .world
        .running()
        .iter()
        .find(|c| c.alloc().is_some_and(|a| a.contains(&id)))
        .unwrap()
        .machine;
    let hid = cluster.nodes[host].id();
    cluster.partition(host);
    wait_until(LONG, "B unknown", || async {
        (admin.get(&format!("{base}/{id}")).await.ok()?["state"] == "unknown").then_some(())
    })
    .await;
    eprintln!("FT029b B unknown on node {host}; removing it");
    admin
        .post(&format!("/v1/machines/{hid}:leave"), json!({"force": true}))
        .await
        .unwrap();
    let t1 = Instant::now();
    for _ in 0..40 {
        let run = admin.get(&format!("{base}/{id}")).await.unwrap();
        eprintln!(
            "FT029b B t={:?} state={} attempt={} machine_known={}",
            t1.elapsed(),
            run["state"],
            run["attempt"],
            admin.machine(hid).await.is_ok()
        );
        if run["attempt"] == 2 && run["state"] == "running" {
            break;
        }
        tokio::time::sleep(Duration::from_millis(500)).await;
    }
    cluster.shutdown_all().await;
}

// COR-019 with leader changes during the drain (round 2 retest).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor019b_leave_with_leader_changes() {
    let mut cluster = Cluster::new(77).await;
    for _ in 0..4 {
        cluster.add_node(NodeOpts::default()).await;
    }
    cluster.init(0).await;
    for i in 1..4 {
        cluster.join(i).await;
    }
    cluster.wait_voters(3).await;
    let leader = cluster.leader().await;
    let admin = cluster.admin_of(leader);
    let voters = cluster.voters().await;
    let member = (0..4)
        .find(|i| !voters.contains(&cluster.nodes[*i].id()))
        .unwrap();
    let mid = cluster.nodes[member].id();
    for i in 0..4 {
        if i != member {
            admin
                .post(
                    &format!("/v1/machines/{}:cordon", cluster.nodes[i].id()),
                    Value::Null,
                )
                .await
                .unwrap();
        }
    }
    let job = Job {
        name: "forever".into(),
        image: "fixtures/forever:1".into(),
        ..Default::default()
    };
    admin
        .apply(
            &Blueprint {
                apps: vec![App {
                    name: "cor019b".into(),
                    jobs: vec![job],
                    ..Default::default()
                }],
                ..Default::default()
            },
            None,
            None,
        )
        .await
        .unwrap();
    let base = "/v1/apps/cor019b/jobs";
    let r = admin
        .post(base, json!({"name":"forever","image":"fixtures/forever:1"}))
        .await
        .unwrap();
    let id = r["id"].as_str().unwrap().to_string();
    wait_until(LONG, "running", || async {
        (admin.get(&format!("{base}/{id}")).await.ok()?["state"] == "running").then_some(())
    })
    .await;
    for i in 0..4 {
        if i != member {
            admin
                .post(
                    &format!("/v1/machines/{}:uncordon", cluster.nodes[i].id()),
                    Value::Null,
                )
                .await
                .unwrap();
        }
    }
    assert!(
        cluster
            .world
            .running()
            .iter()
            .any(|c| c.machine == member && c.alloc().is_some_and(|a| a.contains(&id)))
    );
    let t0 = Instant::now();
    admin
        .post(&format!("/v1/machines/{mid}:leave"), json!({}))
        .await
        .unwrap();
    eprintln!("COR019b leave issued");
    let mut changes = vec![120u64, 240, 360, 480];
    let mut stop_at = None;
    let mut second_at = None;
    let mut removed_at = None;
    let mut terms = 0;
    while t0.elapsed() < Duration::from_secs(12 * 60 + 30) {
        let t = t0.elapsed();
        if changes.first().is_some_and(|c| t.as_secs() >= *c) {
            changes.remove(0);
            let cur = cluster.leader().await;
            eprintln!("COR019b t={t:?} killing leader node {cur}");
            cluster.kill(cur).await;
            let new = cluster.leader().await;
            eprintln!("COR019b t={:?} new leader node {new}", t0.elapsed());
            cluster.restart(cur).await;
            terms += 1;
        }
        let a = cluster.admin().await;
        if let Ok(run) = a.get(&format!("{base}/{id}")).await {
            if stop_at.is_none()
                && !cluster
                    .world
                    .running()
                    .iter()
                    .any(|c| c.machine == member && c.alloc().is_some_and(|x| x.contains(&id)))
            {
                stop_at = Some(t);
                eprintln!("COR019b t={t:?} attempt 1 container no longer running on member");
            }
            if second_at.is_none()
                && run["attempt"].as_u64() == Some(2)
                && run["state"] == "running"
            {
                second_at = Some(t);
                eprintln!("COR019b t={t:?} attempt 2 running {run}");
            }
        }
        if removed_at.is_none() && a.machine(mid).await.is_err() {
            removed_at = Some(t);
            eprintln!("COR019b t={t:?} member removed");
        }
        if removed_at.is_some() && second_at.is_some() {
            break;
        }
        tokio::time::sleep(Duration::from_secs(1)).await;
    }
    eprintln!(
        "COR019b summary leader_kills={terms} stop={stop_at:?} second={second_at:?} removed={removed_at:?}"
    );
    cluster.shutdown_all().await;
}
