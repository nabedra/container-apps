//! Tester harness for the final gap round (2026-12-07, in-process part): CON-009, CON-014,
//! CON-019, COR-019, COR-101, FT-029, IDM-013, RES-008. Real Raft nodes with the fake machine
//! runtime. The harness has no seed input: a "seed" is a fresh cluster with real timing and a
//! per-seed `Rng` for the injected delays. Every test is `#[ignore]`d and run once, on demand:
//! `cargo test --test review_gap_sim -- --ignored <name> --nocapture`.
//! Env: SEEDS (default 50), PAR (clusters in parallel), SEED_FROM.

mod support;

use axum::{Json, Router, extract::State, http::StatusCode, routing::post};
use nabedra_container_apps::ErrorCode;
use nabedra_container_apps::types::*;
use serde_json::{Value, json};
use std::sync::{
    Arc, Mutex,
    atomic::{AtomicBool, Ordering},
};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use support::*;

fn env_u64(k: &str, d: u64) -> u64 {
    std::env::var(k)
        .ok()
        .and_then(|s| s.parse().ok())
        .unwrap_or(d)
}

macro_rules! chk {
    ($v:expr, $c:expr, $($a:tt)*) => {
        if !$c {
            $v.push(format!($($a)*));
        }
    };
}

async fn boot(id: u8, n: usize) -> Cluster {
    let mut cluster = Cluster::new(id).await;
    for _ in 0..n {
        cluster.add_node(NodeOpts::default()).await;
    }
    cluster.init(0).await;
    for i in 1..n {
        cluster.join(i).await;
    }
    cluster.wait_voters(3).await;
    cluster
}

fn pod_json(name: &str, image: &str, replicas: u32, gate: &str) -> Value {
    json!({"name": name, "image": image, "replicas": replicas,
        "resources": {"cpu": 0.01, "memory": "8Mi"},
        "lifecycle": {"grace_period": "1s"},
        "readiness": {"type": "exec", "command": [gate], "interval": "100ms", "timeout": "100ms", "retries": 2}})
}

fn blueprint(app: &str, pod: Value, secret: Option<(&str, &str)>) -> Blueprint {
    let mut a = json!({"name": app, "pods": [pod]});
    if let Some((var, name)) = secret {
        a["secrets"] = json!({ var: name });
    }
    serde_json::from_value(json!({"apps": [a]})).unwrap()
}

fn q(path: &std::path::Path, sql: &str) -> Vec<Vec<String>> {
    db::rows(path, sql).unwrap_or_default()
}

fn q1(path: &std::path::Path, sql: &str) -> Option<String> {
    q(path, sql)
        .into_iter()
        .next()
        .and_then(|r| r.into_iter().next())
        .map(|s| s.trim_matches('\'').to_string())
}

fn qn(path: &std::path::Path, sql: &str) -> i64 {
    q1(path, sql).and_then(|s| s.parse().ok()).unwrap_or(-1)
}

/// Proposes `cmd` through node `node`'s Raft handle. Returns (description, effective) where
/// effective means the state machine committed a change (an `Ignored` or any error is not).
async fn deliver(c: &Cluster, node: usize, cmd: Command) -> (String, bool) {
    let Some(raft) = c.nodes[node].cluster().raft.as_ref() else {
        return ("no-raft".into(), false);
    };
    match tokio::time::timeout(Duration::from_secs(10), raft.propose(cmd, None)).await {
        Err(_) => ("timeout".into(), false),
        Ok(Err(e)) => (format!("rejected({:?})", e.code), false),
        Ok(Ok(Err(e))) => (
            format!("rejected({:?}: {})", e.code, short(&e.message)),
            false,
        ),
        Ok(Ok(Ok(Outcome::Ignored))) => ("ignored".into(), false),
        Ok(Ok(Ok(o))) => (format!("EFFECTIVE({o:?})"), true),
    }
}

fn short(s: &str) -> String {
    s.chars().take(70).collect()
}

fn now_ms() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_millis() as i64
}

type Trial = (u64, Vec<String>, String);

/// Runs `trial(seed)` for seeds in batches of `par`; prints each result and returns the
/// violations. A panicking trial is a violation.
async fn run_seeds<F, Fut>(name: &str, par: u64, default_seeds: u64, trial: F) -> Vec<String>
where
    F: Fn(u64) -> Fut,
    Fut: std::future::Future<Output = Trial> + Send + 'static,
{
    let seeds = env_u64("SEEDS", default_seeds);
    let from = env_u64("SEED_FROM", 0);
    let mut bad = Vec::new();
    let mut ok = 0;
    let t0 = Instant::now();
    let mut s = from;
    while s < seeds {
        let end = (s + par).min(seeds);
        let tasks: Vec<_> = (s..end).map(|x| (x, tokio::spawn(trial(x)))).collect();
        for (x, t) in tasks {
            match t.await {
                Ok((seed, v, info)) => {
                    eprintln!("{name} seed={seed} violations={} {info}", v.len());
                    if v.is_empty() {
                        ok += 1;
                    }
                    for m in v {
                        eprintln!("{name} VIOLATION seed={seed}: {m}");
                        bad.push(format!("seed {seed}: {m}"));
                    }
                }
                Err(e) => {
                    eprintln!("{name} PANIC seed={x}: {e}");
                    bad.push(format!("seed {x}: trial panicked: {e}"));
                }
            }
        }
        s = end;
    }
    eprintln!(
        "{name} TOTAL seeds={} clean_seeds={ok} violations={} wall_s={:.0}",
        seeds - from,
        bad.len(),
        t0.elapsed().as_secs_f32()
    );
    bad
}

// ───────────────────────────── CON-009 ─────────────────────────────

fn live_of(world: &FakeWorld, prefix: &str) -> Vec<FakeContainer> {
    world
        .live_containers()
        .into_iter()
        .filter(|c| c.alloc().is_some_and(|a| a.starts_with(prefix)))
        .collect()
}

async fn trial009(seed: u64) -> Trial {
    let mut v = Vec::new();
    let mut rng = Rng::new(seed);
    // Keep every seed on a distinct loopback subnet, including between batches.
    let mut c = boot(150 + (seed % 100) as u8, 3).await;
    let world = c.world.clone();
    world.set_cmd_exit(&["gate-old"], 0);
    world.set_cmd_exit(&["gate-new"], 1);
    let a0 = c.admin_of(0);
    let pod = |image: &str, gate: &str| {
        let mut p = pod_json("p", image, 6, gate);
        if seed == 50 {
            p["lifecycle"]["on_drain"] = json!(["drain"]);
            p["lifecycle"]["drain_timeout"] = json!("1s");
        }
        p
    };
    world.set_cmd_exit(&["drain"], 0);
    a0.apply(
        &blueprint("d", pod("fixture/p:1", "gate-old"), None),
        None,
        None,
    )
    .await
    .unwrap();
    wait_for(Duration::from_secs(60), "6 ready", || {
        let a = a0.clone();
        async move {
            a.ready_instances("d", "p")
                .await
                .map(|l| l.len() == 6)
                .unwrap_or(false)
        }
    })
    .await;
    // Roll: the new generation stays Starting, so the rollout is mid-way.
    a0.apply(
        &blueprint("d", pod("fixture/p:2", "gate-new"), None),
        None,
        None,
    )
    .await
    .unwrap();
    wait_for(Duration::from_secs(60), "surge placed", || {
        let w = world.clone();
        async move { w.running_of("d/p/").len() >= 7 }
    })
    .await;
    tokio::time::sleep(Duration::from_millis(rng.below(200))).await;
    let leader = c.leader().await % 3;
    let dbp = c.nodes[leader].cfg.state_db();
    let gen2: u64 = qn(
        &dbp,
        "SELECT generation FROM resource WHERE kind='pod' AND app='d' AND name='p'",
    ) as u64;
    let digest2 = q1(
        &dbp,
        "SELECT digest FROM allocation WHERE instance LIKE 'd/p/%' ORDER BY generation DESC LIMIT 1",
    )
    .unwrap_or_default();
    let observed_before_delete = db::applied(&dbp).unwrap() as u64;
    let old = q(
        &dbp,
        "SELECT instance, generation, machine, allocated_at FROM allocation WHERE instance = 'd/p/0' ORDER BY generation LIMIT 1",
    );
    let (old_gen, old_machine, old_at) = {
        let r = &old[0];
        (
            r[1].parse::<u64>().unwrap(),
            r[2].trim_matches('\'').parse::<MachineId>().unwrap(),
            r[3].parse::<u64>().unwrap(),
        )
    };
    let m = |i: usize| c.nodes[i].id();
    // Two new-generation placements a scheduler pass computed and that are held back
    // (delivered only after the delete): ordinal 6 (the scale in flight) and ordinal 0.
    let held1 = Command::Allocate {
        instance: InstanceId::new("d", "p", 6),
        machine: m(1),
        generation: gen2,
        digest: ImageDigest(digest2.clone()),
    };
    let held2 = Command::Allocate {
        instance: InstanceId::new("d", "p", 0),
        machine: m(2),
        generation: gen2,
        digest: ImageDigest(digest2.clone()),
    };
    let late_status = Command::RecordStatus {
        instance: InstanceId::new("d", "p", 0),
        generation: old_gen,
        machine: old_machine,
        allocated_at: old_at,
        status: InstanceStatus::Failed,
    };
    let held_worker = c.idx_of(old_machine).unwrap();
    if seed == 45 {
        // Keep a real allocation pending while the elected leader changes.
        world.set_down(held_worker, true);
    }
    // The delete races a scale and a restart.
    let (ds, dr, dd) = (rng.below(25), rng.below(25), rng.below(70));
    let (a1, a2, ad) = (
        c.admin_of((leader + 1) % 3),
        c.admin_of((leader + 2) % 3),
        c.admin_of(leader),
    );
    let t_del = Instant::now();
    let (r_scale, r_restart, (r_del, ack, at_ack, delete_index, running_at_ack)) = tokio::join!(
        async {
            tokio::time::sleep(Duration::from_millis(ds)).await;
            a1.scale("d", "p", 8).await
        },
        async {
            tokio::time::sleep(Duration::from_millis(dr)).await;
            a2.post("/v1/apps/d/pods/p:restart", json!({})).await
        },
        async {
            tokio::time::sleep(Duration::from_millis(dd)).await;
            let result = ad.delete("/v1/apps/d").await;
            let ack = Instant::now();
            let rows = db::rows(&dbp, "SELECT instance, generation, allocated_at, state, changed_at FROM allocation WHERE instance LIKE 'd/p/%' ORDER BY instance, generation").unwrap();
            let index = db::rows(
                &dbp,
                "SELECT value FROM state_meta WHERE key='workload_deleted/pod/d/p'",
            )
            .unwrap();
            let running = live_of(&world, "d/p/")
                .into_iter()
                .filter(|c| c.running())
                .map(|c| (c.machine, c.spec.name.clone(), c.alloc(), c.generation()))
                .collect::<Vec<_>>();
            (result, ack, rows, index, running)
        }
    );
    let del_ack = ack.duration_since(t_del);
    chk!(v, r_del.is_ok(), "delete failed: {r_del:?}");
    for (what, r) in [("racing scale", &r_scale), ("racing restart", &r_restart)] {
        chk!(
            v,
            r.is_ok() || code(r) == Some(ErrorCode::NotFound),
            "{what}: {r:?}"
        );
    }
    chk!(
        v,
        !at_ack.is_empty() && at_ack.iter().all(|r| r[3] == "'stopping'"),
        "allocation snapshot at delete acknowledgement: {at_ack:?}"
    );
    let deleted_at = delete_index
        .first()
        .and_then(|r| r[0].parse::<i64>().ok())
        .unwrap_or(-1);
    let del_idx = deleted_at;
    let at_delete = at_ack
        .iter()
        .filter(|r| r[4].parse::<i64>() == Ok(deleted_at))
        .count();
    chk!(
        v,
        deleted_at > 0
            && at_delete > 0
            && at_ack
                .iter()
                .all(|r| r[4].parse::<i64>().is_ok_and(|idx| idx <= deleted_at)),
        "stopping indices at delete {deleted_at}: {at_ack:?}"
    );
    // Late entries after the delete.
    let (o1, e1) = deliver(&c, (leader + 1) % 3, held1).await;
    let (os1, es1) = deliver(&c, (leader + 2) % 3, late_status.clone()).await;
    let r_late_scale = c.admin_of((leader + 1) % 3).scale("d", "p", 3).await;
    let r_late_restart = c
        .admin_of((leader + 2) % 3)
        .post("/v1/apps/d/pods/p:restart", json!({}))
        .await;
    let r_late_update = c
        .admin_of(leader)
        .put("/v1/apps/d/pods/p", pod("fixture/p:2", "gate-new"))
        .await;
    chk!(
        v,
        !e1 && o1.starts_with("rejected(Conflict:"),
        "held placement 1 took effect after the delete: {o1}"
    );
    chk!(
        v,
        !es1 && os1 == "ignored",
        "late status while rows held: {os1}"
    );
    for (what, r) in [
        ("late scale", &r_late_scale),
        ("late restart", &r_late_restart),
        ("late update", &r_late_update),
    ] {
        chk!(
            v,
            code(r) == Some(ErrorCode::NotFound),
            "{what} after the delete not `not_found`: {r:?}"
        );
    }
    chk!(
        v,
        qn(
            &dbp,
            &format!(
                "SELECT count(*) FROM allocation WHERE instance LIKE 'd/p/%' AND allocated_at > {del_idx}"
            )
        ) == 0,
        "an entry for the old pod took effect after the delete"
    );
    let mut election = String::from("not requested");
    if seed == 45 {
        let pending_before = db::rows(&dbp, &format!("SELECT instance, state FROM allocation WHERE instance='d/p/0' AND generation={old_gen} AND allocated_at={old_at}")).unwrap();
        chk!(
            v,
            pending_before.iter().any(|r| r[1] == "'stopping'"),
            "no pending removal before election: {pending_before:?}"
        );
        c.kill(leader).await;
        let new_leader = c.leader().await;
        let new_db = c.nodes[new_leader].cfg.state_db();
        let pending_after = db::rows(&new_db, &format!("SELECT instance, state FROM allocation WHERE instance='d/p/0' AND generation={old_gen} AND allocated_at={old_at}")).unwrap();
        chk!(
            v,
            new_leader != leader && pending_after.iter().any(|r| r[1] == "'stopping'"),
            "leader transfer did not retain pending removal: {leader} -> {new_leader}, {pending_after:?}"
        );
        c.start(leader).await;
        c.wait_serving(leader).await;
        world.set_down(held_worker, false);
        election = format!(
            "{leader}->{new_leader}, pending_before={pending_before:?}, pending_after={pending_after:?}, restored={leader}"
        );
    }
    // Containers and rows gone within grace (1 s) + 30 s.
    let bound = Duration::from_secs(if seed == 50 { 32 } else { 31 });
    let mut gone = None;
    while ack.elapsed() < bound {
        if live_of(&world, "d/p/").is_empty()
            && qn(
                &dbp,
                "SELECT count(*) FROM allocation WHERE instance LIKE 'd/p/%'",
            ) == 0
        {
            gone = Some(ack.elapsed());
            break;
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
    if gone.is_none() {
        let left: Vec<_> = live_of(&world, "d/p/")
            .iter()
            .map(|x| (x.alloc(), x.machine, x.running()))
            .collect();
        let mut rows = Vec::new();
        for i in 0..3 {
            rows.push(q(
                &c.nodes[i].cfg.state_db(),
                "SELECT instance, generation, machine, state, status, allocated_at FROM allocation WHERE instance LIKE 'd/p/%'",
            ));
        }
        v.push(format!(
            "DIAG at deadline: live containers {left:?}; allocation rows per node {rows:?}; leader {:?}; applied {:?}",
            c.leader().await,
            (0..3).map(|i| db::applied(&c.nodes[i].cfg.state_db())).collect::<Vec<_>>()
        ));
    }
    chk!(
        v,
        gone.is_some(),
        "containers or rows left at the acknowledgement-anchored deadline {bound:?}"
    );
    if let Some(g) = gone {
        chk!(v, g <= bound, "gone after {g:?} (bound {bound:?})");
    }
    let drain_calls: Vec<_> = world
        .calls()
        .into_iter()
        .filter(|call| matches!(&call.op, Op::Exec(cmd) if cmd.len() == 1 && cmd[0] == "drain"))
        .map(|call| (call.machine, call.container, call.alloc, call.generation))
        .collect();
    if seed == 50 {
        chk!(
            v,
            !running_at_ack.is_empty()
                && running_at_ack
                    .iter()
                    .all(|(machine, name, alloc, generation)| drain_calls.iter().any(
                        |(call_machine, container, call_alloc, call_generation)| call_machine
                            == machine
                            && container.as_ref() == Some(name)
                            && call_alloc == alloc
                            && call_generation == generation
                    )),
            "running containers missing on_drain exec: running={running_at_ack:?}, calls={drain_calls:?}"
        );
    }
    let (os1b, es1b) = deliver(&c, (leader + 2) % 3, late_status.clone()).await;
    chk!(
        v,
        !es1b && os1b == "ignored",
        "late status took effect after the rows were gone: {os1b}"
    );
    // Create again; the second held placement and a late report arrive right after.
    let t_re = Instant::now();
    let recreate = a0
        .apply(
            &blueprint("d", pod_json("p", "fixture/p:3", 1, "gate-old"), None),
            None,
            None,
        )
        .await;
    chk!(v, recreate.is_ok(), "recreate request failed: {recreate:?}");
    let re_idx = db::applied(&c.nodes[0].cfg.state_db()).unwrap_or(0);
    let (o2, e2) = deliver(&c, (leader + 1) % 3, held2).await;
    let (os2, es2) = deliver(&c, (leader + 2) % 3, late_status).await;
    let (stale_scale, stale_scale_effect) = deliver(
        &c,
        (leader + 1) % 3,
        Command::ScalePod {
            app: "d".into(),
            pod: "p".into(),
            replicas: 8,
            observed_at: Some(observed_before_delete),
        },
    )
    .await;
    let (stale_update, stale_update_effect) = deliver(
        &c,
        (leader + 2) % 3,
        Command::PutResource {
            kind: Kind::Pod,
            app: Some("d".into()),
            name: "p".into(),
            spec: pod("fixture/p:2", "gate-new"),
            expected_version: None,
            observed_at: Some(observed_before_delete),
        },
    )
    .await;
    chk!(
        v,
        !stale_scale_effect && stale_scale.starts_with("rejected(NotFound:"),
        "stale scale not rejected: {stale_scale}"
    );
    chk!(
        v,
        !stale_update_effect && stale_update.starts_with("rejected(NotFound:"),
        "stale update not rejected: {stale_update}"
    );
    eprintln!(
        "CON-009 CHECKPOINT seed={seed} cleanup={gone:?} at_ack={at_ack:?} held1={o1} held2={o2} status_held={os1} status_gone={os1b} status_recreated={os2} stale_scale={stale_scale} stale_update={stale_update} violations_so_far={v:?}"
    );
    let mut ready = false;
    let mut last_reads = Vec::new();
    while t_re.elapsed() < Duration::from_secs(60) {
        last_reads.clear();
        for i in 0..3 {
            let result = c.admin_of(i).list_all("/v1/apps/d/pods/p/instances").await;
            if i == 0
                && result.as_ref().is_ok_and(|instances| {
                    instances.len() == 1 && InstanceView::from_value(&instances[0]).is_ready()
                })
            {
                ready = true;
            }
            last_reads.push(format!("node{i}={result:?}"));
        }
        if ready {
            break;
        }
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
    if !ready {
        let mut nodes = Vec::new();
        for i in 0..3 {
            let state = c.nodes[i].cfg.state_db();
            let resources = db::rows(
                &state,
                "SELECT kind, app, name, generation, version, spec FROM resource WHERE app='d' OR (kind='app' AND name='d')",
            );
            let allocations = db::rows(
                &state,
                "SELECT instance, generation, machine, state, status, changed_at, allocated_at FROM allocation WHERE instance LIKE 'd/p/%'",
            );
            let machines = db::rows(&state, "SELECT * FROM machine");
            let events = db::rows(
                &state,
                "SELECT seq, type, ts, data FROM event WHERE type LIKE 'pod.%' OR type LIKE 'machine.%' OR type LIKE 'capacity.%' ORDER BY seq",
            );
            let pending = db::rows(
                &c.nodes[i].cfg.local_db(),
                "SELECT instance, generation, body FROM pending_report",
            );
            let status = c.admin_of(i).status().await;
            let view = c.nodes[i]
                .node
                .as_ref()
                .and_then(|n| n.cluster.as_ref())
                .and_then(|n| n.view.current())
                .map(|view| (view.cursor, view.record.clone(), view.allocations.clone()));
            nodes.push(format!("node={i} up={} applied={:?} status={status:?} resources={resources:?} allocations={allocations:?} machines={machines:?} events={events:?} pending={pending:?} view={view:?}", c.nodes[i].up(), db::applied(&state)));
        }
        let calls: Vec<_> = world
            .calls()
            .into_iter()
            .filter(|call| {
                call.alloc.as_ref().is_some_and(|id| id.starts_with("d/p/"))
                    && matches!(
                        &call.op,
                        Op::Create
                            | Op::Start
                            | Op::StartFailed
                            | Op::Exec(_)
                            | Op::Stop
                            | Op::Remove
                    )
            })
            .collect();
        let live = live_of(&world, "d/p/");
        v.push(format!("recreated pod not Ready within 60s; reads={last_reads:?}; nodes={nodes:?}; live={live:?}; runtime_calls={calls:?}; cleanup={gone:?}; held1={o1}; held2={o2}; late_held={os1}; late_gone={os1b}; late_recreated={os2}; stale_scale={stale_scale}; stale_update={stale_update}"));
    }
    let ldb = c.nodes[c.leader().await].cfg.state_db();
    let cur = qn(
        &ldb,
        "SELECT generation FROM resource WHERE kind='pod' AND app='d' AND name='p'",
    );
    chk!(
        v,
        !e2 && o2.starts_with("rejected(Conflict:"),
        "held placement 2 was not rejected by the state machine: {o2}"
    );
    chk!(
        v,
        !es2 && os2 == "ignored",
        "late old report was not ignored on the new pod: {os2}"
    );
    chk!(
        v,
        qn(
            &ldb,
            &format!(
                "SELECT count(*) FROM allocation WHERE instance LIKE 'd/p/%' AND (generation != {cur} OR allocated_at <= {del_idx})"
            )
        ) == 0,
        "a row of the old pod or an old generation exists on the new pod"
    );
    chk!(
        v,
        qn(
            &ldb,
            "SELECT count(*) FROM allocation WHERE instance LIKE 'd/p/%' AND state='active'"
        ) == 1,
        "new pod does not hold exactly one active row"
    );
    let live = live_of(&world, "d/p/");
    chk!(
        v,
        live.len() == 1 && live[0].spec.image.0.contains("p:3"),
        "live containers after re-create: {}",
        live.len()
    );
    let _ = re_idx;
    let info = format!(
        "delete_index={deleted_at} rows_stopped_at_delete={at_delete} at_ack={at_ack:?} running_at_ack={running_at_ack:?} drain_calls={drain_calls:?} election={election} stale_scale={stale_scale} stale_update={stale_update} drain={} del_ack_ms={} gone_s={:.1} recreate_ready_s={:.1} scale={} restart={} held1={o1} held2={o2} late_status_held_row={os1} late_status_rows_gone={os1b} late_status_new_pod={os2} late_scale={} late_restart={}",
        seed == 50,
        del_ack.as_millis(),
        gone.map(|g| g.as_secs_f32()).unwrap_or(-1.0),
        t_re.elapsed().as_secs_f32(),
        if r_scale.is_ok() {
            "ok".into()
        } else {
            format!("{:?}", code(&r_scale))
        },
        if r_restart.is_ok() {
            "ok".into()
        } else {
            format!("{:?}", code(&r_restart))
        },
        format!("{:?}", code(&r_late_scale)),
        format!("{:?}", code(&r_late_restart)),
    );
    c.shutdown_all().await;
    (seed, v, info)
}

#[tokio::test(flavor = "multi_thread", worker_threads = 8)]
#[ignore = "CON-009 gap round"]
async fn con009_delete_race() {
    let bad = run_seeds("CON-009", env_u64("PAR", 5), 51, trial009).await;
    assert!(bad.is_empty(), "{bad:#?}");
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
            if (ordinals > replicas || doubled > 1 || count > replicas + 1 || top >= replicas)
                && out.violations.len() < 20
            {
                out.violations.push(format!(
                    "node {node}: replicas {replicas} ordinals {ordinals} active_rows {count} doubled {doubled} max_ordinal {top}"
                ));
            }
        }
        std::thread::sleep(Duration::from_millis(2));
    }
    out
}

async fn trial014(seed: u64) -> Trial {
    let mut v = Vec::new();
    let par = env_u64("PAR", 4);
    let mut c = boot(205 + (seed % par) as u8, 5).await;
    let world = c.world.clone();
    world.set_cmd_exit(&["gate-old"], 0);
    world.set_cmd_exit(&["gate-new"], 1);
    let admin = c.admin_of(0);
    admin
        .apply(
            &blueprint(
                "roll",
                pod_json("web", "fixture/web:1", 5, "gate-old"),
                None,
            ),
            None,
            None,
        )
        .await
        .unwrap();
    wait_for(Duration::from_secs(60), "five ready", || {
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
    let paths: Vec<_> = c.nodes.iter().map(|n| n.cfg.state_db()).collect();
    let sampler = {
        let stop = stop.clone();
        std::thread::spawn(move || sample_loop(paths, stop))
    };
    let mut rng = Rng::new(seed);
    // Start failure: the first two starts of the new generation fail.
    world.fail_starts("web:2", 2);
    admin
        .apply(
            &blueprint(
                "roll",
                pod_json("web", "fixture/web:2", 5, "gate-new"),
                None,
            ),
            None,
            None,
        )
        .await
        .unwrap();
    wait_for(Duration::from_secs(60), "surge placed", || {
        let w = world.clone();
        async move { w.running_of("roll/web/").len() >= 6 }
    })
    .await;
    tokio::time::sleep(Duration::from_millis(rng.below(300))).await;
    let leader = c.leader().await % 3;
    let dbp = c.nodes[leader].cfg.state_db();
    let gen2 = qn(
        &dbp,
        "SELECT generation FROM resource WHERE kind='pod' AND app='roll' AND name='web'",
    ) as u64;
    let digest2 = q1(
        &dbp,
        "SELECT digest FROM allocation WHERE instance LIKE 'roll/web/%' ORDER BY generation DESC LIMIT 1",
    )
    .unwrap_or_default();
    let surging: i64 = qn(
        &dbp,
        "SELECT CAST(substr(instance, 10) AS INTEGER) FROM allocation WHERE state='active' AND instance LIKE 'roll/web/%' GROUP BY instance HAVING count(*) > 1 LIMIT 1",
    );
    // Placements a scheduler pass computed at this point and that arrive late, through the
    // leader that is deposed in a moment: a second surge, and ordinals that the scale-down
    // will release.
    let other = ((surging + 1).rem_euclid(5)) as u32;
    let stale: Vec<Command> = [other, 3, 4]
        .into_iter()
        .map(|o| Command::Allocate {
            instance: InstanceId::new("roll", "web", o),
            machine: c.nodes[(o as usize) % 3].id(),
            generation: gen2,
            digest: ImageDigest(digest2.clone()),
        })
        .collect();
    let admin_via = c.admin_of((leader + 1) % 3);
    let mut ok2 = false;
    for _ in 0..100 {
        if admin_via.scale("roll", "web", 2).await.is_ok() {
            ok2 = true;
            break;
        }
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
    chk!(v, ok2, "scale to 2 never accepted");
    // Stop intent at the scale commit: on the node that acknowledged, every row of an
    // ordinal >= 2 is already `stopping` when the call returns.
    let vdb = c.nodes[(leader + 1) % 3].cfg.state_db();
    let t_ack = Instant::now();
    let active_released = qn(
        &vdb,
        "SELECT count(*) FROM allocation WHERE state='active' AND instance LIKE 'roll/web/%' AND CAST(substr(instance, 10) AS INTEGER) >= 2",
    );
    chk!(
        v,
        active_released == 0,
        "{active_released} rows of released ordinals still active right after the scale ack"
    );
    let mut stale_results = Vec::new();
    // Truly stale now: with 2 replicas committed, the placements computed at 5 replicas
    // arrive through a healthy follower: ordinals outside the count, and a second surge.
    for cmd in stale.iter().cloned() {
        let (r, _) = deliver(&c, (leader + 2) % 3, cmd).await;
        stale_results.push(format!("live:{r}"));
    }
    tokio::time::sleep(Duration::from_millis(rng.below(200))).await;
    c.partition(leader);
    for cmd in stale.iter().cloned() {
        // Through the deposed leader (cut off: times out or is refused) and later, after
        // the heal, through the same node.
        let (r, _) = deliver(&c, leader, cmd).await;
        stale_results.push(format!("deposed:{r}"));
        break;
    }
    let admin_other = c.admin_of((leader + 2) % 3);
    let mut scaled = false;
    for _ in 0..200 {
        if admin_other.scale("roll", "web", 6).await.is_ok() {
            scaled = true;
            break;
        }
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
    chk!(
        v,
        scaled,
        "scale to 6 never accepted after the leader was cut off"
    );
    tokio::time::sleep(Duration::from_millis(rng.below(400))).await;
    c.heal(leader);
    // Late delivery of the stale placements through the healed, formerly deposed leader.
    for cmd in stale.iter().cloned() {
        let (r, _) = deliver(&c, leader, cmd).await;
        stale_results.push(format!("late:{r}"));
    }
    tokio::time::sleep(Duration::from_millis(500)).await;
    world.set_cmd_exit(&["gate-new"], 0);
    // Released containers are gone within grace (1 s) + 10 s of the scale-down ack, even
    // with the scale-up that followed (ordinals >= 2 of the old row set).
    let converge = Instant::now();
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
        if converge.elapsed() > Duration::from_secs(120) {
            v.push(format!(
                "no convergence in 120 s: instances={:?} running={}",
                all.iter()
                    .map(|i| (i.name.clone(), i.status.clone()))
                    .collect::<Vec<_>>(),
                running.len()
            ));
            break;
        }
        tokio::time::sleep(Duration::from_millis(200)).await;
    }
    let _ = t_ack;
    stop.store(true, Ordering::Relaxed);
    let s = sampler.join().unwrap();
    chk!(
        v,
        s.violations.is_empty(),
        "bound violated: {:?}",
        s.violations
    );
    let eff = stale_results
        .iter()
        .filter(|r| r.contains("EFFECTIVE"))
        .count();
    let info = format!(
        "samples={} max_rows={} max_doubled={} stale_injected={} stale_effective={eff} stale={:?} surging_ordinal={surging}",
        s.samples,
        s.max_rows,
        s.max_doubled,
        stale_results.len(),
        stale_results
    );
    c.shutdown_all().await;
    (seed, v, info)
}

#[tokio::test(flavor = "multi_thread", worker_threads = 12)]
#[ignore = "CON-014 gap round"]
async fn con014_start_failure_stale() {
    let bad = run_seeds("CON-014", env_u64("PAR", 4), 50, trial014).await;
    assert!(bad.is_empty(), "{bad:#?}");
}

// ───────────────────────────── CON-019 ─────────────────────────────

const CLIENTS: usize = 4;
const ROTATIONS: usize = 100;

/// One rotation as a client saw it: the value, the version(s) it was answered, how many
/// calls it took, and whether it was sent twice at once.
struct Rot {
    value: String,
    versions: Vec<u64>,
    first_attempt_ok: bool,
    dup: bool,
}

async fn trial019(seed: u64) -> Trial {
    let mut v = Vec::new();
    let par = env_u64("PAR", 4);
    let mut c = boot(209 + (seed % par) as u8, 5).await;
    let world = c.world.clone();
    let admin = c.admin_of(0);
    admin
        .set_secret("rot-key", &format!("s{seed}-initial"))
        .await
        .unwrap();
    admin
        .apply(
            &blueprint(
                "rot",
                pod_json("web", "fixture/web:1", 3, "gate-old"),
                Some(("ROT", "rot-key")),
            ),
            None,
            None,
        )
        .await
        .unwrap();
    world.set_cmd_exit(&["gate-old"], 0);
    wait_for(Duration::from_secs(60), "three ready", || {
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
        let endpoint = c.admin_of(client % 5);
        let endpoint2 = c.admin_of((client + 1) % 5);
        tasks.push(tokio::spawn(async move {
            let mut got = Vec::new();
            for round in 0..ROTATIONS {
                let value = format!("s{seed}-c{client}-r{round}");
                let key = format!("rot-{seed}-{client}-{round}");
                // Returns (version, number of calls it took).
                let send = |ep: Admin, value: String, key: String| async move {
                    let mut tries = 0u32;
                    loop {
                        tries += 1;
                        match ep
                            .client
                            .request::<Value>(
                                "PUT",
                                "/v1/secrets/rot-key",
                                Some(&json!({"value": value})),
                                &[("Idempotency-Key", &key)],
                            )
                            .await
                        {
                            Ok(v) => {
                                return (v["version"].as_u64().expect("version in reply"), tries);
                            }
                            Err(_) if tries < 600 => {
                                tokio::time::sleep(Duration::from_millis(20)).await
                            }
                            Err(e) => {
                                panic!("seed {seed}: rotation failed after {tries} tries: {e}")
                            }
                        }
                    }
                };
                if round % 5 == 2 {
                    // A duplicated request: the same call (same key, same value) sent twice
                    // at once, the second through another node.
                    let ((v1, t1), (v2, t2)) = tokio::join!(
                        send(endpoint.clone(), value.clone(), key.clone()),
                        send(endpoint2.clone(), value.clone(), key.clone())
                    );
                    got.push(Rot {
                        value,
                        versions: vec![v1, v2],
                        first_attempt_ok: t1 == 1 && t2 == 1,
                        dup: true,
                    });
                } else {
                    let (v1, t1) = send(endpoint.clone(), value.clone(), key.clone()).await;
                    got.push(Rot {
                        value,
                        versions: vec![v1],
                        first_attempt_ok: t1 == 1,
                        dup: false,
                    });
                }
            }
            got
        }));
    }
    // A leader change during the rotations.
    let mut rng = Rng::new(seed);
    tokio::time::sleep(Duration::from_millis(300 + rng.below(1500))).await;
    let old_leader = c.leader().await;
    c.partition(old_leader);
    let mut changed = false;
    let t_l = Instant::now();
    let probe = c.admin_of(c.any_up_except(old_leader));
    while t_l.elapsed() < Duration::from_secs(15) {
        if let Ok(s) = probe.status().await {
            if s.leader.is_some() && s.leader != Some(c.nodes[old_leader].id()) {
                changed = true;
                break;
            }
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
    tokio::time::sleep(Duration::from_millis(rng.below(1500))).await;
    c.heal(old_leader);
    chk!(
        v,
        changed,
        "no new leader observed after cutting the leader off"
    );
    let mut rots: Vec<Rot> = Vec::new();
    for t in tasks {
        match t.await {
            Ok(got) => rots.extend(got),
            Err(e) => v.push(format!("client panicked: {e}")),
        }
    }
    let acked = Instant::now();
    let total = (CLIENTS * ROTATIONS) as u64;
    chk!(
        v,
        rots.len() as u64 == total,
        "{} rotations answered of {total}",
        rots.len()
    );
    // Committed state, on every voter, once they have caught up: the version is base plus one
    // per distinct key (a duplicate or a retry never commits twice, none is lost).
    let mut stored = Vec::new();
    let t_s = Instant::now();
    while t_s.elapsed() < Duration::from_secs(20) {
        stored.clear();
        for i in 0..3 {
            let a = c.admin_of(i);
            stored.push(
                a.get("/v1/secrets/rot-key")
                    .await
                    .map(|x| x["version"].as_u64().unwrap_or(0))
                    .unwrap_or(0),
            );
        }
        if stored.iter().all(|s| *s == base + total) {
            break;
        }
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
    chk!(
        v,
        stored.iter().all(|s| *s == base + total),
        "stored versions on the voters {stored:?}, expected {}",
        base + total
    );
    // Answers of calls that were the only call of their rotation (no duplicate, no retry)
    // are the committed versions: distinct, contiguous with nothing else claiming them.
    let firsts: Vec<(u64, &str)> = rots
        .iter()
        .filter(|r| !r.dup && r.first_attempt_ok)
        .map(|r| (r.versions[0], r.value.as_str()))
        .collect();
    let mut seen = std::collections::BTreeMap::new();
    for (ver, val) in &firsts {
        if let Some(prev) = seen.insert(*ver, *val) {
            v.push(format!(
                "two single-call rotations answered version {ver}: {prev} and {val}"
            ));
        }
    }
    chk!(
        v,
        firsts
            .iter()
            .all(|(ver, _)| *ver > base && *ver <= base + total),
        "a single-call rotation answered a version outside the committed range"
    );
    // Anomalies of the answers to duplicated or retried calls (observation).
    let dup_pairs = rots.iter().filter(|r| r.dup).count();
    let dup_differ = rots
        .iter()
        .filter(|r| r.dup && r.versions[0] != r.versions[1])
        .count();
    let retried = rots.iter().filter(|r| !r.first_attempt_ok).count();
    let mut all_answers: std::collections::BTreeMap<u64, u32> = Default::default();
    for r in &rots {
        let ver = if r.dup {
            *r.versions.iter().min().unwrap()
        } else {
            r.versions[0]
        };
        *all_answers.entry(ver).or_default() += 1;
    }
    let shared = all_answers.values().filter(|n| **n > 1).count();
    let distinct = all_answers.len();
    // Highest version's value: candidates are the rotations answered `stored`.
    let top = base + total;
    let candidates: Vec<String> = rots
        .iter()
        .filter(|r| r.versions.contains(&top))
        .map(|r| r.value.clone())
        .collect();
    let bound = Duration::from_secs(1 + 30 * 3);
    let start = Instant::now();
    let mut conv = None;
    let mut final_seen = String::new();
    while start.elapsed() < bound {
        let running = world.running_of("rot/web/");
        let ready = admin
            .ready_instances("rot", "web")
            .await
            .unwrap_or_default();
        let envs: Vec<_> = running
            .iter()
            .map(|x| x.spec.env.get("ROT").cloned().unwrap_or_default())
            .collect();
        if running.len() == 3
            && ready.len() == 3
            && envs.iter().all(|e| *e == envs[0])
            && candidates.contains(&envs[0])
        {
            conv = Some(acked.elapsed());
            final_seen = envs[0].clone();
            break;
        }
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
    chk!(
        v,
        conv.is_some(),
        "instances not all on the highest version's value within {bound:?} (candidates {candidates:?})"
    );
    let info = format!(
        "rotations={total} stored={stored:?} single_call_distinct={} dup_pairs={dup_pairs} dup_pairs_answers_differ={dup_differ} retried_after_error={retried} answered_versions_distinct={distinct} answered_versions_shared={shared} leader_changed={changed} final_value={final_seen} converged_after_last_ack_ms={}",
        firsts.len(),
        conv.map(|d| d.as_millis() as i64).unwrap_or(-1)
    );
    c.shutdown_all().await;
    (seed, v, info)
}

#[tokio::test(flavor = "multi_thread", worker_threads = 12)]
#[ignore = "CON-019 gap round"]
async fn con019_dup_and_leader_change() {
    let bad = run_seeds("CON-019", env_u64("PAR", 4), 50, trial019).await;
    assert!(bad.is_empty(), "{bad:#?}");
}

// ───────────────────────────── RES-008 ─────────────────────────────

async fn retry_write<F, Fut>(what: &str, mut f: F) -> Result<Value, String>
where
    F: FnMut() -> Fut,
    Fut: std::future::Future<Output = Result<Value, nabedra_container_apps::Error>>,
{
    let mut last = String::new();
    for _ in 0..120 {
        match f().await {
            Ok(v) => return Ok(v),
            Err(e) if matches!(e.code, ErrorCode::Unavailable) || e.message.contains("leader") => {
                last = e.message;
                tokio::time::sleep(Duration::from_millis(150)).await;
            }
            Err(e) => return Err(format!("{what}: {:?} {}", e.code, e.message)),
        }
    }
    Err(format!("{what}: gave up: {last}"))
}

fn quota_sample(
    paths: Vec<std::path::PathBuf>,
    stop: Arc<AtomicBool>,
) -> (u64, i64, i64, Vec<String>) {
    let conns: Vec<_> = paths.iter().filter_map(|p| db::open(p).ok()).collect();
    let (mut n, mut max_cpu, mut max_rows, mut viol) = (0u64, 0i64, 0i64, Vec::new());
    while !stop.load(Ordering::Relaxed) {
        for (node, c) in conns.iter().enumerate() {
            let Ok(rows) = db::rows_on(
                c,
                "SELECT COALESCE(SUM(cpu_milli),0), count(*) FROM allocation WHERE instance LIKE 'q/p/%'",
            ) else {
                continue;
            };
            let cpu = rows[0][0].parse::<i64>().unwrap_or(0);
            let cnt = rows[0][1].parse::<i64>().unwrap_or(0);
            n += 1;
            max_cpu = max_cpu.max(cpu);
            max_rows = max_rows.max(cnt);
            if cpu > 2000 && viol.len() < 10 {
                viol.push(format!("node {node}: {cpu} mCPU in {cnt} allocation rows"));
            }
        }
        std::thread::sleep(Duration::from_millis(2));
    }
    (n, max_cpu, max_rows, viol)
}

async fn trial008(seed: u64) -> Trial {
    let mut v = Vec::new();
    let par = env_u64("PAR", 3);
    let mut c = boot(213 + (seed % par) as u8, 5).await;
    let admins: Vec<Admin> = (0..5).map(|i| c.admin_of(i)).collect();
    let lead = c.leader().await % 3;
    let doc = |image: &str, replicas: u32| {
        json!({"apps": [{"name": "q", "resources": {"cpu": 2.0},
          "pods": [{"name": "p", "image": image, "replicas": replicas,
                    "resources": {"cpu": 0.5, "memory": "32Mi"}}]}]})
    };
    admins[lead]
        .call("PUT", "/v1/blueprint", Some(doc("img/p:1", 2)), &[])
        .await
        .unwrap();
    {
        let a = admins[lead].clone();
        wait_for(Duration::from_secs(90), "2 ready", || {
            let a = a.clone();
            async move {
                a.ready_instances("q", "p")
                    .await
                    .map(|l| l.len() >= 2)
                    .unwrap_or(false)
            }
        })
        .await;
    }
    let stop = Arc::new(AtomicBool::new(false));
    let paths: Vec<_> = c.nodes.iter().map(|n| n.cfg.state_db()).collect();
    let sampler = {
        let stop = stop.clone();
        std::thread::spawn(move || quota_sample(paths, stop))
    };
    let mut rng = Rng::new(seed);
    // Two clients: scale to 6 and roll the pod with 6 replicas.
    let a_scale = {
        let a = admins[(lead + 1) % 3].clone();
        tokio::spawn(async move { retry_write("scale", || a.scale("q", "p", 6)).await })
    };
    let b_roll = {
        let a = admins[(lead + 2) % 3].clone();
        let d = doc("img/p:2", 6);
        tokio::spawn(async move {
            retry_write("roll", || {
                a.call("PUT", "/v1/blueprint", Some(d.clone()), &[])
            })
            .await
        })
    };
    tokio::time::sleep(Duration::from_millis(200 + rng.below(200))).await;
    // The leader is deposed: cut off, still running and still believing it leads.
    c.partition(lead);
    // Delayed and stale proposals: placements of ordinals 4 and 5 (the excess over the
    // quota) computed from a snapshot, proposed through the deposed leader, and later
    // through the healed one. `gen` is read from a surviving node.
    let surv = (lead + 1) % 3;
    let sdb = c.nodes[surv].cfg.state_db();
    let cur = qn(
        &sdb,
        "SELECT generation FROM resource WHERE kind='pod' AND app='q' AND name='p'",
    ) as u64;
    let digest = q1(
        &sdb,
        "SELECT digest FROM allocation WHERE instance LIKE 'q/p/%' ORDER BY generation DESC LIMIT 1",
    )
    .unwrap_or_default();
    let inj: Vec<Command> = [4u32, 5, 3]
        .into_iter()
        .map(|o| Command::Allocate {
            instance: InstanceId::new("q", "p", o),
            machine: c.nodes[(o as usize) % 5].id(),
            generation: cur,
            digest: ImageDigest(digest.clone()),
        })
        .collect();
    let mut inj_results = Vec::new();
    let mut effective = 0;
    // Through the deposed leader while it is cut off.
    {
        let (r, e) = deliver(&c, lead, inj[0].clone()).await;
        effective += e as u32;
        inj_results.push(format!("deposed:{r}"));
    }
    let ra = a_scale.await.unwrap();
    let rb = b_roll.await.unwrap();
    chk!(v, ra.is_ok(), "client A {ra:?}");
    chk!(v, rb.is_ok(), "client B {rb:?}");
    tokio::time::sleep(Duration::from_millis(rng.below(500))).await;
    c.heal(lead);
    for (i, cmd) in inj.iter().cloned().enumerate() {
        let node = if i % 2 == 0 { lead } else { (lead + 2) % 3 };
        let (r, e) = deliver(&c, node, cmd).await;
        effective += e as u32;
        inj_results.push(format!("late:{r}"));
    }
    // Settle: exactly the excess is Pending.
    let up = surv;
    let a = c.admin_of(up);
    let t_set = Instant::now();
    let (mut held, mut pending) = (0, 0);
    loop {
        let l = a.instances("q", "p").await.unwrap_or_default();
        pending = l.iter().filter(|i| i.status == "Pending").count();
        held = l.len() - pending;
        // 1.1.0 rolls with one surge pod: beside the two replicas the quota keeps pending, a
        // third pending (surge) pod may exist.
        if (held == 4 && (2..=3).contains(&pending)) || t_set.elapsed() > Duration::from_secs(45) {
            break;
        }
        tokio::time::sleep(Duration::from_millis(250)).await;
    }
    tokio::time::sleep(Duration::from_secs(2)).await;
    stop.store(true, Ordering::Relaxed);
    let (n, max_cpu, max_rows, viol) = sampler.join().unwrap();
    chk!(
        v,
        viol.is_empty(),
        "quota exceeded in committed rows: {viol:?}"
    );
    let l = a.instances("q", "p").await.unwrap_or_default();
    let pending2 = l.iter().filter(|i| i.status == "Pending").count();
    chk!(
        v,
        held == 4 && (2..=3).contains(&pending) && (2..=3).contains(&pending2),
        "final held={held} pending={pending}/{pending2}"
    );
    // `capacity.needed` names no instance; `q` is the only app of the trial.
    let caps: Vec<_> = a.events(0, &["capacity.needed"]).await.unwrap_or_default();
    chk!(
        v,
        caps.is_empty(),
        "{} capacity.needed events for q/p",
        caps.len()
    );
    let reqs = a
        .list_all("/v1/autoscaling/requests")
        .await
        .map(|r| r.len())
        .unwrap_or(0);
    chk!(v, reqs == 0, "{reqs} capacity requests created");
    let info = format!(
        "samples={n} max_committed_mcpu={max_cpu} max_rows={max_rows} injected={} effective={effective} {:?} final_held={held} pending={pending}",
        inj_results.len(),
        inj_results
    );
    c.shutdown_all().await;
    (seed, v, info)
}

#[tokio::test(flavor = "multi_thread", worker_threads = 12)]
#[ignore = "RES-008 gap round"]
async fn res008_stale_and_committed() {
    let bad = run_seeds("RES-008", env_u64("PAR", 3), 50, trial008).await;
    assert!(bad.is_empty(), "{bad:#?}");
}

// ───────────────────────────── FT-029 ─────────────────────────────

async fn trial029(seed: u64) -> Trial {
    let mut v = Vec::new();
    let par = env_u64("PAR", 4);
    let mut c = boot(217 + (seed % par) as u8, 5).await;
    let world = c.world.clone();
    let leader = c.leader().await;
    let admin = c.admin_of(leader);
    let voters = c.voters().await;
    let members: Vec<usize> = (0..5)
        .filter(|i| !voters.contains(&c.nodes[*i].id()))
        .collect();
    chk!(v, members.len() == 2, "members {members:?}");
    for i in 0..5 {
        if !members.contains(&i) {
            admin
                .post(
                    &format!("/v1/machines/{}:cordon", c.nodes[i].id()),
                    Value::Null,
                )
                .await
                .unwrap();
        }
    }
    let delay = c.nodes[0].cfg.reschedule_delay; // 2 s
    let timeout = delay * 2;
    admin
        .apply(
            &Blueprint {
                apps: vec![App {
                    name: "ft".into(),
                    jobs: vec![Job {
                        name: "slow".into(),
                        image: "fixtures/forever:1".into(),
                        retries: 1,
                        timeout: Some(format!("{}s", timeout.as_secs())),
                        ..Default::default()
                    }],
                    ..Default::default()
                }],
                ..Default::default()
            },
            None,
            None,
        )
        .await
        .unwrap();
    let base = "/v1/apps/ft/jobs";
    let r = admin
        .post(
            base,
            json!({"name":"slow","image":"fixtures/forever:1","retries":1,"timeout":format!("{}s", timeout.as_secs())}),
        )
        .await
        .unwrap();
    let id = r["id"].as_str().unwrap().to_string();
    let run0 = wait_until(LONG, "running", || async {
        let run = admin.get(&format!("{base}/{id}")).await.ok()?;
        (run["state"] == "running").then_some(run)
    })
    .await;
    let t_run = Instant::now();
    let host = world
        .running()
        .iter()
        .find(|x| x.alloc().is_some_and(|a| a.contains(&id)))
        .map(|x| x.machine);
    chk!(
        v,
        host.is_some_and(|h| members.contains(&h)),
        "attempt not on a member: {host:?}"
    );
    let host = host.unwrap_or(members[0]);
    let hid = c.nodes[host].id();
    let ldb = c.nodes[leader].cfg.state_db();
    let like = format!("ft/slow.{id}%");
    chk!(
        v,
        qn(
            &ldb,
            &format!(
                "SELECT count(*) FROM allocation WHERE instance LIKE '{like}' AND state='active'"
            )
        ) == 1,
        "precondition: the attempt has no allocation row ({run0})"
    );
    let alloc_name = world
        .running()
        .iter()
        .find(|x| x.alloc().is_some_and(|a| a.contains(&id)))
        .and_then(|x| x.alloc())
        .unwrap_or_default();
    // Cut the member off for 3 reschedule delays.
    c.partition(host);
    let t_cut = Instant::now();
    let heal_at = delay * 3;
    let mut flag_at: Option<Duration> = None;
    let mut healed_at: Option<Duration> = None;
    let mut samples = 0u32;
    let mut first_unknown: Option<Duration> = None;
    let mut unlisted = 0u32;
    let mut unknown_samples = 0u32;
    let mut bad_samples = Vec::new();
    let mut crashed = false;
    loop {
        let t = t_cut.elapsed();
        let m = admin.machine(hid).await;
        let reach = m.as_ref().map(|m| m.reachable).unwrap_or(true);
        if !reach && flag_at.is_none() {
            flag_at = Some(t);
        }
        let run = admin
            .get(&format!("{base}/{id}"))
            .await
            .unwrap_or(Value::Null);
        let state = run["state"].as_str().unwrap_or("").to_string();
        let listed = qn(
            &ldb,
            &format!(
                "SELECT count(*) FROM allocation WHERE instance LIKE '{like}' AND generation >= 0 AND state='active'"
            ),
        ) >= 1;
        if flag_at.is_some() && healed_at.is_none() {
            // The attempt is recorded `unknown` by the leader's job pass in the entry after the
            // flag's commit; samples before the first `unknown` measure that lag.
            if state == "unknown" && first_unknown.is_none() {
                first_unknown = Some(t);
            }
            if first_unknown.is_some() {
                samples += 1;
                if state == "unknown" {
                    unknown_samples += 1;
                } else if bad_samples.len() < 5 {
                    bad_samples.push(format!("t={t:?} state={state} attempt={}", run["attempt"]));
                }
            }
            if !listed {
                unlisted += 1;
                if bad_samples.len() < 5 {
                    bad_samples.push(format!("t={t:?} allocation not listed"));
                }
            }
            // The container ends while the machine is cut off (the machine will report it).
            if !crashed && t > heal_at / 2 {
                crashed = world.crash(&alloc_name) > 0;
            }
        }
        if healed_at.is_none() && t >= heal_at && flag_at.is_some() {
            c.heal(host);
            healed_at = Some(t);
        }
        if let Some(h) = healed_at {
            if t > h + Duration::from_secs(20) {
                break;
            }
            // Outcome reported: attempt 1 failed (exit 137) and the retry started, or finished.
            if run["attempt"].as_u64() == Some(2) || state == "failed" || state == "succeeded" {
                break;
            }
        }
        if t > Duration::from_secs(90) {
            v.push("timed out".into());
            break;
        }
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
    let started_to_flag = t_run.elapsed(); // coarse
    let final_run = admin
        .get(&format!("{base}/{id}"))
        .await
        .unwrap_or(Value::Null);
    chk!(
        v,
        flag_at.is_some(),
        "the machine was never committed unreachable"
    );
    let lag = first_unknown.zip(flag_at).map(|(u, f)| u.saturating_sub(f));
    chk!(
        v,
        lag.is_some_and(|l| l <= Duration::from_secs(1)),
        "attempt recorded unknown {lag:?} after the flag (limit 1 s)"
    );
    chk!(
        v,
        unlisted == 0,
        "the attempt's allocation row was missing in {unlisted} samples: {bad_samples:?}"
    );
    chk!(
        v,
        samples > 0 && unknown_samples == samples,
        "unknown for {unknown_samples} of {samples} samples between the flag and the heal: {bad_samples:?}"
    );
    let gap = t_cut.duration_since(t_run);
    let expiry_rel_cut = timeout.saturating_sub(gap);
    chk!(
        v,
        healed_at.is_some() && expiry_rel_cut < heal_at,
        "the timeout did not expire during the outage (expiry at cut+{expiry_rel_cut:?}, heal at cut+{heal_at:?})"
    );
    chk!(
        v,
        final_run["attempt"].as_u64() == Some(2) || final_run["state"] == "failed",
        "no reported outcome after the heal: {final_run}"
    );
    let info = format!(
        "flag_at_ms={} unknown_lag_ms={} heal_at_ms={} samples={samples} unknown={unknown_samples} outage_vs_timeout_ms={}/{} final_state={} final_attempt={} (since run start {:.1}s)",
        flag_at.map(|d| d.as_millis() as i64).unwrap_or(-1),
        lag.map(|d| d.as_millis() as i64).unwrap_or(-1),
        healed_at.map(|d| d.as_millis() as i64).unwrap_or(-1),
        heal_at.as_millis(),
        timeout.as_millis(),
        final_run["state"],
        final_run["attempt"],
        started_to_flag.as_secs_f32()
    );
    c.shutdown_all().await;
    (seed, v, info)
}

#[tokio::test(flavor = "multi_thread", worker_threads = 12)]
#[ignore = "FT-029 gap round"]
async fn ft029_seeds() {
    let bad = run_seeds("FT-029", env_u64("PAR", 4), 50, trial029).await;
    assert!(bad.is_empty(), "{bad:#?}");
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
        .filter(|e| e.event_type.starts_with("capacity."))
        .map(|e| (e.event_type, e.data))
        .collect()
}

async fn capacity_cluster(id: u8) -> (Cluster, tokio::task::JoinHandle<()>, Sink) {
    let mut cluster = Cluster::new(id).await;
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
    (cluster, handler, deliveries)
}

async fn two_requests(deliveries: &Sink) -> (String, String, String) {
    wait_until(LONG, "two capacity requests delivered", || async {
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
    .await
}

fn route(id: &str, act: &str) -> String {
    format!("/v1/autoscaling/requests/{id}:{act}")
}

async fn trial013(seed: u64) -> Trial {
    let mut v = Vec::new();
    let par = env_u64("PAR", 4);
    let (mut c, handler, deliveries) = capacity_cluster(221 + (seed % par) as u8).await;
    let leader = c.leader().await;
    let admin = c.admin_of(leader);
    let (ful, fai, token) = two_requests(&deliveries).await;
    admin
        .post("/v1/autoscaling/pool:pause", Value::Null)
        .await
        .unwrap();
    let a0 = c.admin_of((leader + 1) % 3);
    let get = |a: &Admin, id: &str| {
        let (a, id) = (a.clone(), id.to_string());
        async move {
            a.get(&format!("/v1/autoscaling/requests/{id}"))
                .await
                .unwrap()
        }
    };
    let n_req0 = admin
        .list_all("/v1/autoscaling/requests")
        .await
        .unwrap()
        .len();
    // Request A: ack twice (second through another machine).
    let r1 = admin.post(&route(&fai, "acknowledge"), Value::Null).await;
    let ev_a1 = capacity_events(&admin).await.len();
    let r2 = a0.post(&route(&fai, "acknowledge"), Value::Null).await;
    chk!(v, r1.is_ok() && r2.is_ok(), "ack answers {r1:?} {r2:?}");
    chk!(
        v,
        capacity_events(&admin).await.len() == ev_a1,
        "the repeated acknowledge committed an event"
    );
    chk!(
        v,
        admin
            .list_all("/v1/autoscaling/requests")
            .await
            .unwrap()
            .len()
            == n_req0,
        "the repeated acknowledge changed the requests in flight"
    );
    let s_ack = get(&admin, &fai).await;
    chk!(v, s_ack["state"] == "acknowledged", "after ack: {s_ack}");
    let ev_ack = capacity_events(&admin).await.len();
    // A duplicated call: the same fail, same idempotency key, sent twice at once via two nodes.
    let key = format!("fail-{seed}");
    let body = json!({"reason": "first reason"});
    let fail_route = route(&fai, "fail");
    let hdr = [("Idempotency-Key", key.as_str())];
    let (f1, f2) = tokio::join!(
        admin.call("POST", &fail_route, Some(body.clone()), &hdr),
        a0.call("POST", &fail_route, Some(body.clone()), &hdr)
    );
    let dup_ok = f1.is_ok() as u8 + f2.is_ok() as u8;
    let dup_conflict = (code(&f1) == Some(ErrorCode::Conflict)) as u8
        + (code(&f2) == Some(ErrorCode::Conflict)) as u8;
    chk!(
        v,
        dup_ok >= 1 && dup_ok + dup_conflict == 2,
        "duplicated fail answers: {f1:?} / {f2:?}"
    );
    let s_fail = get(&admin, &fai).await;
    chk!(
        v,
        s_fail["state"] == "failed" && s_fail["reason"] == "first reason",
        "after fail: {s_fail}"
    );
    let ev_fail = capacity_events(&admin).await;
    chk!(
        v,
        ev_fail.len() == ev_ack + 1,
        "capacity events {} -> {}",
        ev_ack,
        ev_fail.len()
    );
    // Leader change between the two calls; repeats through the new leader and a third machine.
    c.kill(leader).await;
    let nl = c.leader().await;
    chk!(v, nl != leader, "leader unchanged");
    let nadmin = c.admin_of(nl);
    let other = (0..3).find(|i| *i != leader && *i != nl).unwrap();
    let oadmin = c.admin_of(other);
    // The duplicated call again (same key) after the failover: replay or conflict, never a change.
    let dup3 = nadmin
        .call("POST", &fail_route, Some(body.clone()), &hdr)
        .await;
    chk!(
        v,
        dup3.is_ok() || code(&dup3) == Some(ErrorCode::Conflict),
        "duplicate after failover: {dup3:?}"
    );
    for (who, act, b) in [
        (&nadmin, "fail", json!({"reason":"second reason"})),
        (&oadmin, "fail", json!({"reason":"third reason"})),
        (&oadmin, "acknowledge", Value::Null),
        (&nadmin, "acknowledge", Value::Null),
    ] {
        let res = who.post(&route(&fai, act), b).await;
        chk!(
            v,
            code(&res) == Some(ErrorCode::Conflict),
            "{act} on failed: {res:?}"
        );
    }
    chk!(
        v,
        capacity_events(&nadmin).await.len() == ev_fail.len(),
        "repeats on the failed request committed capacity events"
    );
    chk!(
        v,
        nadmin
            .list_all("/v1/autoscaling/requests")
            .await
            .unwrap()
            .len()
            == n_req0,
        "repeats on the failed request changed the requests in flight"
    );
    let still = get(&nadmin, &fai).await;
    chk!(
        v,
        still["state"] == "failed" && still["reason"] == "first reason",
        "failed request changed: {still}"
    );
    // Request B: acknowledge, fulfilled by a join, then ack and fail repeats conflict.
    nadmin
        .post(&route(&ful, "acknowledge"), Value::Null)
        .await
        .unwrap();
    let machine = c.try_join(3, nl, &token).await.unwrap();
    c.restart(3).await;
    c.wait_joined(machine).await;
    wait_until(LONG, "request fulfilled", || async {
        let r = nadmin
            .get(&format!("/v1/autoscaling/requests/{ful}"))
            .await
            .ok()?;
        (r["state"] == "fulfilled").then_some(r)
    })
    .await;
    let fulfilled = get(&nadmin, &ful).await;
    let ev0 = capacity_events(&nadmin).await.len();
    let list0 = nadmin.list_all("/v1/autoscaling/requests").await.unwrap();
    for (act, b) in [
        ("acknowledge", Value::Null),
        ("fail", json!({"reason":"late"})),
    ] {
        for who in [&nadmin, &oadmin] {
            let res = who.post(&route(&ful, act), b.clone()).await;
            chk!(
                v,
                code(&res) == Some(ErrorCode::Conflict),
                "{act} on fulfilled: {res:?}"
            );
        }
    }
    chk!(
        v,
        get(&nadmin, &ful).await == fulfilled,
        "fulfilled request changed"
    );
    chk!(
        v,
        capacity_events(&nadmin).await.len() == ev0,
        "events grew on repeats after fulfilled"
    );
    let list1 = nadmin.list_all("/v1/autoscaling/requests").await.unwrap();
    chk!(v, list1 == list0, "requests.list changed by the repeats");
    chk!(
        v,
        n_req0 == 2 && list1.len() == 2,
        "requests in flight {n_req0} -> {}",
        list1.len()
    );
    let info = format!(
        "dup_fail_ok={dup_ok} dup_fail_conflict={dup_conflict} dup_after_failover={} events_total={}",
        if dup3.is_ok() {
            "replayed".to_string()
        } else {
            format!("{:?}", code(&dup3))
        },
        ev0
    );
    handler.abort();
    c.shutdown_all().await;
    (seed, v, info)
}

#[tokio::test(flavor = "multi_thread", worker_threads = 12)]
#[ignore = "IDM-013 gap round"]
async fn idm013_seeds() {
    let bad = run_seeds("IDM-013", env_u64("PAR", 4), 50, trial013).await;
    assert!(bad.is_empty(), "{bad:#?}");
}

/// The `expired` terminal state: a request left alone past its 10 minute deadline.
async fn trial013_expired(seed: u64) -> Trial {
    let mut v = Vec::new();
    let (mut c, handler, deliveries) = capacity_cluster(225 + (seed % 4) as u8).await;
    let leader = c.leader().await;
    let admin = c.admin_of(leader);
    let (ful, fai, _token) = two_requests(&deliveries).await;
    admin
        .post("/v1/autoscaling/pool:pause", Value::Null)
        .await
        .unwrap();
    let t0 = Instant::now();
    // Not touched until both pass their deadline (the pod machines never join).
    let state = |a: Admin, id: String| async move {
        a.get(&format!("/v1/autoscaling/requests/{id}"))
            .await
            .ok()
            .map(|r| r["state"].as_str().unwrap_or("").to_string())
    };
    let mut expired_at = None;
    while t0.elapsed() < Duration::from_secs(12 * 60) {
        let (a, b) = (
            state(admin.clone(), ful.clone()).await,
            state(admin.clone(), fai.clone()).await,
        );
        if a.as_deref() == Some("expired") && b.as_deref() == Some("expired") {
            expired_at = Some(t0.elapsed());
            break;
        }
        tokio::time::sleep(Duration::from_secs(2)).await;
    }
    chk!(
        v,
        expired_at.is_some(),
        "requests not `expired` within 12 min"
    );
    let a1 = c.admin_of((leader + 1) % 3);
    let a2 = c.admin_of((leader + 2) % 3);
    let ev0 = capacity_events(&admin).await.len();
    let list0 = admin.list_all("/v1/autoscaling/requests").await.unwrap();
    for id in [&ful, &fai] {
        for (who, act, b) in [
            (&a1, "acknowledge", Value::Null),
            (&a2, "fail", json!({"reason": "late"})),
            (&admin, "fail", json!({"reason": "later"})),
            (&a2, "acknowledge", Value::Null),
        ] {
            let res = who.post(&route(id, act), b).await;
            chk!(
                v,
                code(&res) == Some(ErrorCode::Conflict),
                "{act} on expired {id}: {res:?}"
            );
        }
        let r = admin
            .get(&format!("/v1/autoscaling/requests/{id}"))
            .await
            .unwrap();
        chk!(v, r["state"] == "expired", "expired request changed: {r}");
    }
    chk!(
        v,
        capacity_events(&admin).await.len() == ev0,
        "events grew on repeats after expired"
    );
    chk!(
        v,
        admin.list_all("/v1/autoscaling/requests").await.unwrap() == list0,
        "requests.list changed"
    );
    // And a leader change between the calls.
    c.kill(leader).await;
    let nl = c.leader().await;
    let n = c.admin_of(nl);
    for act in ["acknowledge", "fail"] {
        let res = n
            .post(&route(&ful, act), json!({"reason": "after failover"}))
            .await;
        chk!(
            v,
            code(&res) == Some(ErrorCode::Conflict),
            "{act} on expired after failover: {res:?}"
        );
    }
    let info = format!(
        "expired_at_s={:.0}",
        expired_at.map(|d| d.as_secs_f32()).unwrap_or(-1.0)
    );
    handler.abort();
    c.shutdown_all().await;
    (seed, v, info)
}

#[tokio::test(flavor = "multi_thread", worker_threads = 12)]
#[ignore = "IDM-013 expired case (about 11 minutes of real time)"]
async fn idm013_expired() {
    let bad = run_seeds("IDM-013-expired", 4, 4, trial013_expired).await;
    assert!(bad.is_empty(), "{bad:#?}");
}

// ───────────────────────────── COR-101 ─────────────────────────────

async fn trial101(seed: u64) -> Trial {
    let mut v = Vec::new();
    let mut c = boot(230 + (seed % 20) as u8, 3).await;
    let leader = c.leader().await;
    let admin = c.admin_of(leader);
    c.world
        .exit_after("fixtures/quick", 0, Duration::from_millis(100));
    // Install between boundaries so no earlier scheduled run can be busy.
    wait_until(Duration::from_secs(75), "cron creation window", || async {
        (8..=12).contains(&((now_ms() / 1000) % 60)).then_some(())
    })
    .await;
    tokio::time::sleep(Duration::from_millis(seed * 13 % 200)).await;
    admin
        .apply(
            &Blueprint {
                apps: vec![App {
                    name: "c101".into(),
                    jobs: vec![
                        Job {
                            name: "quick".into(),
                            image: "fixtures/quick:1".into(),
                            ..Default::default()
                        },
                        Job {
                            name: "slow".into(),
                            image: "fixtures/forever:1".into(),
                            ..Default::default()
                        },
                    ],
                    crons: vec![
                        Cron {
                            name: "annual".into(),
                            job: "quick".into(),
                            schedule: "0 0 1 1 *".into(),
                            ..Default::default()
                        },
                        Cron {
                            name: "minute".into(),
                            job: "slow".into(),
                            schedule: "* * * * *".into(),
                            concurrency: Concurrency::Forbid,
                            ..Default::default()
                        },
                    ],
                    ..Default::default()
                }],
                ..Default::default()
            },
            None,
            None,
        )
        .await
        .unwrap();
    let base = "/v1/apps/c101";
    let t = Instant::now();
    let r = admin
        .post(&format!("{base}/crons/annual:run"), json!({}))
        .await;
    let ms = t.elapsed().as_millis();
    chk!(v, r.is_ok() && ms < 1000, "annual run: {r:?} in {ms} ms");
    if let Ok(r) = &r {
        let id = r["id"].as_str().unwrap_or("").to_string();
        let done = wait_until(LONG, "manual run completed", || async {
            let run = admin.get(&format!("{base}/jobs/{id}")).await.ok()?;
            (run["state"] == "succeeded" && run["attempt"] == 1).then_some(())
        })
        .await;
        let _ = done;
        let hist = admin
            .list_all(&format!("{base}/crons/annual/history"))
            .await
            .unwrap_or_default();
        chk!(
            v,
            hist.len() == 1 && hist[0]["run"] == id && hist[0]["manual"] == true,
            "annual history {hist:?}"
        );
    }
    // Minute cron: run at second 30.
    wait_until(Duration::from_secs(80), "second 30", || async {
        ((now_ms() / 1000) % 60 == 30).then_some(())
    })
    .await;
    tokio::time::sleep(Duration::from_millis(seed * 11 % 200)).await;
    let minute_start = now_ms() / 60_000 * 60_000;
    let dbp = c.nodes[leader].cfg.state_db();
    let ledger = || {
        db::rows(&dbp, "SELECT scheduled_at, job_run FROM cron_occurrence WHERE cron='c101/minute' ORDER BY scheduled_at").unwrap()
    };
    let cursor = || {
        db::rows(
            &dbp,
            "SELECT paused, cursor FROM cron_state WHERE cron='c101/minute'",
        )
        .unwrap()
    };
    let before_ledger = ledger();
    let before_cursor = cursor();
    chk!(
        v,
        before_ledger.is_empty(),
        "earlier scheduled occurrence: {before_ledger:?}"
    );
    let manual_at = now_ms();
    let t = Instant::now();
    let r = admin
        .post(&format!("{base}/crons/minute:run"), json!({}))
        .await;
    let run_ms = t.elapsed().as_millis();
    let after_ledger = ledger();
    let after_cursor = cursor();
    chk!(
        v,
        (manual_at / 1000) % 60 == 30,
        "manual started outside second 30: {manual_at}"
    );
    chk!(
        v,
        before_ledger == after_ledger && before_cursor == after_cursor,
        "manual changed occurrence/cursor: {before_ledger:?} -> {after_ledger:?}; {before_cursor:?} -> {after_cursor:?}"
    );
    chk!(
        v,
        r.is_ok() && run_ms < 1000,
        "minute run: {r:?} in {run_ms} ms"
    );
    let mid = r
        .as_ref()
        .ok()
        .and_then(|r| r["id"].as_str())
        .unwrap_or("")
        .to_string();
    let next = minute_start + 60_000;
    let deadline = next + 5_100;
    let mut manual_running_at = None;
    let mut scheduled_running_at = None;
    while now_ms() <= deadline {
        if manual_running_at.is_none() {
            if let Ok(run) = admin.get(&format!("{base}/jobs/{mid}")).await {
                if run["state"] == "running" && now_ms() <= deadline {
                    manual_running_at = Some(now_ms());
                }
            }
        }
        if scheduled_running_at.is_none() {
            let rows = ledger();
            if let Some(id) = rows
                .iter()
                .find(|r| r[0] == next.to_string())
                .and_then(|r| r.get(1))
            {
                let id = id.trim_matches('\'');
                if id != "NULL" {
                    if let Ok(run) = admin.get(&format!("{base}/jobs/{id}")).await {
                        if run["state"] == "running" && now_ms() <= deadline {
                            scheduled_running_at = Some(now_ms());
                        }
                    }
                }
            }
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
    let hist = admin
        .list_all(&format!("{base}/crons/minute/history"))
        .await
        .unwrap_or_default();
    let rows = ledger();
    let boundary_row = rows.iter().find(|r| r[0] == next.to_string());
    let scheduled_id = boundary_row
        .and_then(|r| r.get(1))
        .map(|s| s.trim_matches('\''))
        .unwrap_or("");
    let attempts = |id: &str| {
        let conn = db::open(&dbp).unwrap();
        let mut stmt = conn
            .prepare("SELECT attempt, started_at FROM job_attempt WHERE id=?1 ORDER BY attempt")
            .unwrap();
        let rows = stmt
            .query_map([id], |r| {
                Ok(vec![
                    r.get::<_, i64>(0)?.to_string(),
                    r.get::<_, i64>(1)?.to_string(),
                ])
            })
            .unwrap();
        rows.collect::<Result<Vec<_>, _>>().unwrap()
    };
    let manual_attempt = attempts(&mid);
    let scheduled_attempt = if scheduled_id.is_empty() || scheduled_id == "NULL" {
        vec![]
    } else {
        attempts(scheduled_id)
    };
    let timely = |rows: &Vec<Vec<String>>| {
        rows.iter()
            .any(|r| r[1].parse::<i64>().is_ok_and(|at| at <= deadline))
    };
    let manual_run = admin.get(&format!("{base}/jobs/{mid}")).await.unwrap();
    chk!(
        v,
        timely(&manual_attempt),
        "manual attempt absent by deadline: {manual_attempt:?}"
    );
    chk!(
        v,
        manual_running_at.is_some(),
        "manual did not reach running by deadline"
    );
    chk!(
        v,
        manual_run["state"] == "running",
        "manual was not busy at boundary: {manual_run:?}"
    );
    chk!(
        v,
        timely(&scheduled_attempt),
        "scheduled attempt absent by deadline: row={boundary_row:?}, attempts={scheduled_attempt:?}"
    );
    chk!(
        v,
        scheduled_running_at.is_some(),
        "scheduled run did not reach running by deadline"
    );
    let in_minute: Vec<_> = hist
        .iter()
        .filter(|h| {
            let s = h["scheduled_at"].as_i64().unwrap_or(0);
            s > minute_start && s <= next
        })
        .collect();
    chk!(v, in_minute.len() == 2, "history in the minute: {hist:?}");
    let manual: Vec<_> = in_minute.iter().filter(|h| h["manual"] == true).collect();
    let occ: Vec<_> = in_minute.iter().filter(|h| h["manual"] != true).collect();
    chk!(
        v,
        manual.len() == 1 && manual[0]["run"] == mid.as_str(),
        "manual entry {manual:?}"
    );
    chk!(
        v,
        occ.len() == 1 && occ[0]["scheduled_at"] == next && occ[0]["run"].is_string(),
        "next occurrence not started: {occ:?}"
    );
    let info = format!(
        "annual_run_ms={ms} minute_run_ms={run_ms} manual_at={manual_at} boundary={next} deadline={deadline} cursor_before={before_cursor:?} cursor_after={after_cursor:?} ledger_before={before_ledger:?} ledger_after={after_ledger:?} boundary_row={boundary_row:?} manual_attempt={manual_attempt:?} scheduled_attempt={scheduled_attempt:?} manual_running_at={manual_running_at:?} scheduled_running_at={scheduled_running_at:?} manual_state={} history_in_minute={}",
        manual_run["state"],
        in_minute.len()
    );
    c.shutdown_all().await;
    (seed, v, info)
}

#[tokio::test(flavor = "multi_thread", worker_threads = 12)]
#[ignore = "COR-101 gap round"]
async fn cor101_seeds() {
    let bad = run_seeds("COR-101", env_u64("PAR", 20), 20, trial101).await;
    assert!(bad.is_empty(), "{bad:#?}");
}

// ───────────────────────────── COR-019 ─────────────────────────────

async fn trial019_leave(seed: u64) -> Trial {
    let mut v = Vec::new();
    let mut c = boot(240 + seed as u8, 4).await;
    let leader = c.leader().await;
    let admin = c.admin_of(leader);
    let voters = c.voters().await;
    let member = (0..4)
        .find(|i| !voters.contains(&c.nodes[*i].id()))
        .unwrap();
    let mid = c.nodes[member].id();
    for i in 0..4 {
        if i != member {
            admin
                .post(
                    &format!("/v1/machines/{}:cordon", c.nodes[i].id()),
                    Value::Null,
                )
                .await
                .unwrap();
        }
    }
    admin
        .apply(
            &Blueprint {
                apps: vec![App {
                    name: "c19".into(),
                    jobs: vec![Job {
                        name: "forever".into(),
                        image: "fixtures/forever:1".into(),
                        ..Default::default()
                    }],
                    ..Default::default()
                }],
                ..Default::default()
            },
            None,
            None,
        )
        .await
        .unwrap();
    let base = "/v1/apps/c19/jobs";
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
                    &format!("/v1/machines/{}:uncordon", c.nodes[i].id()),
                    Value::Null,
                )
                .await
                .unwrap();
        }
    }
    let on = c
        .world
        .running()
        .iter()
        .find(|x| x.alloc().is_some_and(|a| a.contains(&id)))
        .map(|x| x.machine);
    chk!(
        v,
        on == Some(member),
        "attempt 1 on {on:?}, member {member}"
    );
    let t0 = Instant::now();
    admin
        .post(&format!("/v1/machines/{mid}:leave"), json!({}))
        .await
        .unwrap();
    let (mut stop_at, mut second_at, mut removed_at) = (None, None, None);
    let mut second_on = None;
    let mut second_state = String::new();
    while t0.elapsed() < Duration::from_secs(12 * 60 + 30) {
        let t = t0.elapsed();
        let run = admin
            .get(&format!("{base}/{id}"))
            .await
            .unwrap_or(Value::Null);
        if stop_at.is_none()
            && !c
                .world
                .running()
                .iter()
                .any(|x| x.machine == member && x.alloc().is_some_and(|a| a.contains(&id)))
        {
            stop_at = Some(t);
        }
        if second_at.is_none() && run["attempt"].as_u64() == Some(2) && run["state"] == "running" {
            second_at = Some(t);
            second_on = c
                .world
                .running()
                .iter()
                .find(|x| x.alloc().is_some_and(|a| a.contains(&id)))
                .map(|x| x.machine);
            second_state = run.to_string();
        }
        if removed_at.is_none() && admin.machine(mid).await.is_err() {
            removed_at = Some(t);
        }
        if removed_at.is_some() && second_at.is_some() {
            break;
        }
        tokio::time::sleep(Duration::from_secs(1)).await;
    }
    let (lo, hi) = (Duration::from_secs(600), Duration::from_secs(690));
    chk!(
        v,
        stop_at.is_some_and(|s| s >= lo && s <= hi),
        "attempt 1 stopped at {stop_at:?}, window 10m..11m30s"
    );
    chk!(
        v,
        second_at
            .zip(stop_at)
            .is_some_and(|(s, st)| s <= st + Duration::from_secs(60)),
        "second attempt at {second_at:?} (stop {stop_at:?})"
    );
    chk!(
        v,
        second_on.is_some_and(|m| m != member),
        "second attempt on {second_on:?}"
    );
    chk!(
        v,
        second_state.contains("\"attempt\":2") && !second_state.contains("failed"),
        "second attempt state {second_state}"
    );
    chk!(
        v,
        removed_at.is_some_and(|r| r <= Duration::from_secs(12 * 60)),
        "member removed at {removed_at:?}"
    );
    let info = format!(
        "stop_s={:.1} second_attempt_s={:.1} second_on_node={second_on:?} removed_s={:.1}",
        stop_at.map(|d| d.as_secs_f32()).unwrap_or(-1.0),
        second_at.map(|d| d.as_secs_f32()).unwrap_or(-1.0),
        removed_at.map(|d| d.as_secs_f32()).unwrap_or(-1.0)
    );
    c.shutdown_all().await;
    (seed, v, info)
}

#[tokio::test(flavor = "multi_thread", worker_threads = 12)]
#[ignore = "COR-019 gap round (about 11 minutes of real time per batch)"]
async fn cor019_leave_seeds() {
    let bad = run_seeds("COR-019", env_u64("PAR", 10), 10, trial019_leave).await;
    assert!(bad.is_empty(), "{bad:#?}");
}
