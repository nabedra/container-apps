//! COR-319, in-process half: the timeline of the record on three real nodes in one process (real Raft, SQLite,
//! metering and API; Docker, network and proxy are the fakes of `daemon/tests/support`), on the real clock with
//! `usage_settle` set by configuration. Judges nothing: it writes `$COR319_OUT/raw.jsonl` in the format of
//! `analyze.py` (meta, phase, log, events, pods, runs, usage_api, hold, leader, end), which holds every expectation.
//!
//! This file is NOT part of the repository's test suite: `run-sim.sh` copies it to `daemon/tests/cor319_collect.rs`
//! for one run and removes it afterwards.
//!
//! The fake Docker has no registry and no process, so the two delays of the record are stand-ins that the
//! measurement shows (`hold` lines):
//! - the pull (20 s): the fake `create` of a pod's container is held for 20 s (`hold_create`); the pod is placed, so
//!   its machine meters it, and its container does not exist yet;
//! - the readiness delay (15 s): the pod's health answers "not ready" until 15 s after the container was created
//!   (`set_health`); `never319` answers "not ready, alive" for ever.
//! A job's container exits by itself after its run time (`exit_after`): 30 s for `cron319`, 10 s for `hdl319`.
//!
//! The timeline is that of `live_collect.py` (see its header), at the same lengths: a319 three pods one after the
//! other, never319 stopped 60 s after its placement, pend319 pending for 60 s, cron319 one run of 30 s (1 core),
//! lr319 across a restart of the Raft leader, hdl319 one handler run of 10 s on `app.created`.

mod support;

use nabedra_container_apps::cluster::{InitOptions, init};
use nabedra_container_apps::types::now_ms;
use rusqlite::Connection;
use serde_json::{Value, json};
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Duration;
use support::v3::{invite_v3, wait_serving_v3};
use support::{Admin, Cluster, FakeHealth, FakeWorld, LONG, NodeOpts, db, wait_until};

const TEST_ID: u8 = 219;
const MIB: u64 = 1 << 20;
const PULL: Duration = Duration::from_secs(20);
const READY: Duration = Duration::from_secs(15);
const IMG_A: &str = "docker.io/fixture/cor319-a:1";
const IMG_NEVER: &str = "docker.io/fixture/cor319-never:1";
const IMG_CRON: &str = "docker.io/fixture/cor319-cron:1";
const IMG_HDL: &str = "docker.io/fixture/cor319-hdl:1";
const IMG_TRG: &str = "docker.io/fixture/cor319-trg:1";
const POD_EVENTS: &str = "pod.scheduled,pod.started,pod.ready,pod.failed,pod.draining,pod.stopped,run.started,run.succeeded,run.failed,run.cancelled,app.created";
const TRIES: usize = 6;

fn settle_ms() -> u64 {
    std::env::var("COR319_SETTLE_MS")
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(5000)
}

fn out_dir() -> PathBuf {
    PathBuf::from(std::env::var("COR319_OUT").expect("COR319_OUT"))
}

struct Out {
    file: Mutex<std::fs::File>,
}

impl Out {
    fn new() -> Self {
        let dir = out_dir();
        std::fs::create_dir_all(&dir).unwrap();
        Self {
            file: Mutex::new(std::fs::File::create(dir.join("raw.jsonl")).unwrap()),
        }
    }
    fn line(&self, kind: &str, data: Value) {
        let l = json!({"kind": kind, "data": data}).to_string();
        let mut f = self.file.lock().unwrap();
        writeln!(f, "{l}").unwrap();
        f.flush().unwrap();
    }
}

fn digest(n: u8) -> String {
    format!("sha256:{}", format!("{n:02x}").repeat(32))
}

fn app(id: &str, image: &str, scale: u64, requires: Value, port: Option<u16>, cpu: f64, mem_mib: u64) -> Value {
    json!({"kind": "app", "spec": {
        "id": id, "image": image, "port": port, "scale": scale, "requires": requires,
        "labels": {"team": "cor319"}, "reserved_cpu": cpu, "reserved_memory": mem_mib * MIB,
        "stop_timeout": 2_000}})
}

fn job(id: &str, image: &str, on: Option<&str>, cpu: f64, mem_mib: u64) -> Value {
    let mut spec = json!({"id": id, "image": image, "command": ["fixture"], "labels": {"team": "cor319"},
        "reserved_cpu": cpu, "reserved_memory": mem_mib * MIB, "stop_timeout": 2_000});
    if let Some(e) = on {
        spec["on"] = json!([e]);
    }
    json!({"kind": "job", "spec": spec})
}

fn a319(scale: u64) -> Value {
    app("a319", IMG_A, scale, json!({}), Some(8080), 0.5, 256)
}
fn never319() -> Value {
    app("never319", IMG_NEVER, 1, json!({}), Some(8080), 0.5, 256)
}
fn pend319() -> Value {
    app("pend319", IMG_NEVER, 1, json!({"gpu": "yes"}), Some(8080), 0.5, 256)
}
fn lr319() -> Value {
    app("lr319", IMG_A, 1, json!({}), Some(8080), 0.5, 256)
}
fn trg319() -> Value {
    app("trg319", IMG_TRG, 1, json!({}), None, 0.1, 16)
}

async fn call<F, Fut, E>(out: &Out, name: &str, f: F) -> Value
where
    F: Fn() -> Fut,
    Fut: std::future::Future<Output = Result<Value, E>>,
    E: std::fmt::Display,
{
    let mut errors: Vec<String> = Vec::new();
    for _ in 0..TRIES {
        match f().await {
            Ok(r) => {
                out.line("phase", json!({"name": name, "t": now_ms(), "response": r, "failed_tries": errors}));
                return r;
            }
            Err(e) => {
                errors.push(e.to_string());
                tokio::time::sleep(Duration::from_secs(1)).await;
            }
        }
    }
    panic!("{name}: {errors:?}");
}

async fn deploy(a: &Admin, out: &Out, name: &str, resources: Vec<Value>) -> Value {
    call(out, name, || a.post("/v3/deploy", json!({"resources": resources.clone()}))).await
}

async fn action(a: &Admin, out: &Out, name: &str, path: &str) -> Value {
    call(out, name, || a.post(path, json!({}))).await
}

fn phase(out: &Out, name: &str) {
    out.line("phase", json!({"name": name, "t": now_ms()}));
}

async fn pods_of(a: &Admin, app: &str) -> Value {
    match a.list_all(&format!("/v3/apps/{app}/pods")).await {
        Ok(p) => json!(p.iter().map(|p| json!([p["id"], p["state"], p["machine_id"]])).collect::<Vec<_>>()),
        Err(e) => json!(e.to_string()),
    }
}

async fn ready_count(a: &Admin, app: &str) -> usize {
    a.list_all(&format!("/v3/apps/{app}/pods"))
        .await
        .unwrap_or_default()
        .iter()
        .filter(|p| p["state"] == "ready")
        .count()
}

async fn events(a: &Admin) -> Vec<Value> {
    let r = a
        .get(&format!("/v3/events?types={POD_EVENTS}&cursor=0&limit=10000"))
        .await
        .unwrap_or_default();
    r["items"].as_array().cloned().unwrap_or_default()
}

async fn event_time(a: &Admin, type_: &str, app_id: &str) -> Option<i64> {
    events(a)
        .await
        .iter()
        .find(|e| e["type"] == type_ && e["app_id"] == app_id)
        .and_then(|e| e["timestamp"].as_i64())
}

/// The pull and the readiness delay of one pod, as in the header: the container's creation is held `PULL`, then its
/// health answers "ready" `READY` later. `name` is the container name, `alloc` the `nca.alloc` label.
fn slow_start(world: &Arc<FakeWorld>, out: &Arc<Out>, name: &str, alloc: &str) {
    let hold = world.hold_create(name);
    world.set_health(alloc, FakeHealth { ready: false, live: true });
    let (world, out, name, alloc) = (world.clone(), out.clone(), name.to_string(), alloc.to_string());
    tokio::spawn(async move {
        tokio::time::timeout(Duration::from_secs(600), hold.reached.notified())
            .await
            .expect("a container was created for the hold");
        let t0 = now_ms();
        tokio::time::sleep(PULL).await;
        let t1 = now_ms();
        hold.release.notify_one();
        tokio::time::sleep(READY).await;
        world.set_health(&alloc, FakeHealth { ready: true, live: true });
        out.line("hold", json!({"container": name, "alloc": alloc, "created_t": t0, "released_t": t1,
                                "health_ready_t": now_ms(), "pull_ms": t1 - t0}));
    });
}

async fn start_cluster() -> Cluster {
    let mut cluster = Cluster::new(TEST_ID).await;
    cluster.tweak = Some(|cfg| {
        cfg.usage_settle = Duration::from_millis(settle_ms());
        // Keep the whole log: the check reads the commit times of every entry from it.
        cfg.snapshot_logs_since_last = 1_000_000;
    });
    for _ in 0..3 {
        cluster.add_node(NodeOpts::default()).await;
    }
    cluster.start(0).await;
    let initialised = init(
        cluster.nodes[0].node.as_ref().unwrap(),
        InitOptions {
            name: "cor319".into(),
            advertise: cluster.nodes[0].advertise(),
            pod_cidr: "100.64.0.0/10".parse().unwrap(),
            machine_prefix: 24,
            restore: None,
            restore_authority: None,
            admin_sans: Vec::new(),
            reserve: Default::default(),
        },
    )
    .await
    .expect("init node 0");
    cluster.nodes[0].machine = Some(initialised.machine);
    cluster.admin_token = Some(initialised.api_key.clone());
    cluster.init_result = Some(initialised);
    cluster.kill(0).await;
    cluster.start(0).await;
    wait_serving_v3(&cluster, 0, true).await;
    for node in 1..3 {
        let token = invite_v3(&cluster, 0, "controller").await;
        cluster
            .try_join(node, 0, &token)
            .await
            .unwrap_or_else(|e| panic!("join node {node}: {e}"));
        cluster.kill(node).await;
        cluster.start(node).await;
        wait_serving_v3(&cluster, node, true).await;
    }
    wait_voters(&cluster).await;
    cluster
}

async fn wait_voters(cluster: &Cluster) {
    wait_until(LONG, "3 voting controllers", || async {
        let leader = cluster.nodes.iter().find_map(|node| {
            let raft = node.node.as_ref()?.cluster.as_ref()?.raft.as_ref()?;
            raft.leader()?.is_self.then_some(raft)
        })?;
        (leader.membership().voters.len() == 3).then_some(())
    })
    .await;
}

fn leader_idx(cluster: &Cluster) -> Option<usize> {
    cluster.nodes.iter().position(|node| {
        node.node
            .as_ref()
            .and_then(|n| n.cluster.as_ref())
            .and_then(|c| c.raft.as_ref())
            .and_then(|r| r.leader())
            .is_some_and(|l| l.is_self)
    })
}

/// Every log entry of the voter that has a time, as `log` lines with the fields the judgement uses.
fn dump_log(path: &Path, out: &Out) {
    let conn: Connection = db::open(path).unwrap();
    let mut st = conn.prepare("SELECT idx, entry FROM log ORDER BY idx").unwrap();
    let it = st
        .query_map([], |r| Ok((r.get::<_, i64>(0)?, r.get::<_, Vec<u8>>(1)?)))
        .unwrap();
    let keys = [
        "type", "instance", "machine", "generation", "confirmed", "allocated_at", "app", "job", "run", "attempt", "state",
    ];
    let mut n = 0;
    for r in it {
        let (idx, bytes) = r.unwrap();
        let v: Value = serde_json::from_slice(&bytes).unwrap();
        let normal = &v["payload"]["Normal"];
        if normal.is_null() {
            continue;
        }
        let cmd = &normal["command"];
        let mut holds: Vec<&Value> = vec![cmd];
        if let Some(list) = cmd["commands"].as_array() {
            holds.extend(list.iter());
        }
        let ops: Vec<Value> = holds
            .iter()
            .filter(|c| c["type"] != "batch")
            .map(|c| {
                let mut o = serde_json::Map::new();
                for k in keys {
                    if c.get(k).is_some() {
                        o.insert(k.to_string(), c[k].clone());
                    }
                }
                Value::Object(o)
            })
            .collect();
        out.line("log", json!({"idx": idx, "at": normal["at"], "type": cmd["type"], "ops": ops}));
        n += 1;
    }
    out.line("log_done", json!({"entries": n}));
}

async fn usage_queries(a: &Admin, out: &Out) {
    let day = |ms: i64| nabedra_container_apps::usage::day_of(ms);
    let (start, end) = (day(now_ms() - 86_400_000), day(now_ms() + 86_400_000));
    for group in [
        "app_id",
        "job_id",
        "kind,app_id,job_id",
        "kind,app_id,job_id,machine_id",
        "kind,app_id,job_id,machine_id,label:team",
        "kind,app_id,job_id,machine_id,machine_label:nca.cell",
    ] {
        let r = a
            .get(&format!("/v3/usage?start={start}&end={end}&group_by={group}"))
            .await;
        out.line(
            "usage_api",
            json!({"group_by": group, "t": now_ms(), "response": r.as_ref().ok(),
                   "error": r.as_ref().err().map(|e| e.to_string())}),
        );
    }
}

async fn usage_sig(a: &Admin) -> String {
    let day = |ms: i64| nabedra_container_apps::usage::day_of(ms);
    let (start, end) = (day(now_ms() - 86_400_000), day(now_ms() + 86_400_000));
    let r = a
        .get(&format!(
            "/v3/usage?start={start}&end={end}&group_by=kind,app_id,job_id,machine_id"
        ))
        .await
        .unwrap_or_default();
    let mut items: Vec<String> = r["items"]
        .as_array()
        .cloned()
        .unwrap_or_default()
        .iter()
        .filter(|i| i["group"]["kind"] != "machine")
        .map(|i| i.to_string())
        .collect();
    items.sort();
    items.join("|")
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn collect() {
    let out = Arc::new(Out::new());
    let mut c = start_cluster().await;
    let raft_db = c.nodes[0].cfg.raft_db();
    let w = c.world.clone();
    for (img, n) in [(IMG_A, 0xa1), (IMG_NEVER, 0xa2), (IMG_CRON, 0xa3), (IMG_HDL, 0xa4), (IMG_TRG, 0xa5)] {
        w.set_tag(img, &digest(n));
    }
    w.exit_after("cor319-cron", 0, Duration::from_secs(30));
    w.exit_after("cor319-hdl", 0, Duration::from_secs(10));
    w.set_health("never319", FakeHealth { ready: false, live: true });
    out.line(
        "meta",
        json!({"settle_ms": settle_ms(), "started": now_ms(), "mode": "sim", "nodes": 3, "pull_s": PULL.as_secs(),
               "ready_s": READY.as_secs(),
               "loadavg_start": std::fs::read_to_string("/proc/loadavg").unwrap_or_default().trim()}),
    );
    let a = c.admin_of(0);
    let stop = Arc::new(AtomicBool::new(false));
    let sampler = {
        let (a, out, stop) = (c.admin_of(0), out.clone(), stop.clone());
        tokio::spawn(async move {
            while !stop.load(Ordering::Relaxed) {
                // the time of a sample is the time before its reads (a read may not see a deploy that returned later)
                let t = now_ms();
                let mut apps = serde_json::Map::new();
                for id in ["a319", "never319", "pend319", "lr319"] {
                    apps.insert(id.into(), pods_of(&a, id).await);
                }
                out.line("pods", json!({"t": t, "apps": apps}));
                tokio::time::sleep(Duration::from_secs(5)).await;
            }
        })
    };

    // T: the three first apps. a319's first pod is slow (pull 20 s, then 15 s of readiness delay).
    slow_start(&w, &out, "nca-a319-main-0-g1", "a319/main/0");
    deploy(&a, &out, "T: deploy a319 (1 pod), never319, pend319", vec![a319(1), never319(), pend319()]).await;
    let t_deploy = now_ms();

    let never_timer = {
        let (a, out) = (c.admin_of(0), out.clone());
        tokio::spawn(async move {
            let placed = wait_until(Duration::from_secs(180), "never319 placed", || async {
                event_time(&a, "pod.scheduled", "never319").await
            })
            .await;
            out.line("phase", json!({"name": "never319 placed", "t": now_ms(), "placed_event_ts": placed}));
            tokio::time::sleep(Duration::from_millis((placed + 60_000 - now_ms()).max(0) as u64)).await;
            action(&a, &out, "stop never319 (60 s after its placement)", "/v3/apps/never319:stop").await;
        })
    };
    let pend_timer = {
        let (a, out) = (c.admin_of(0), out.clone());
        tokio::spawn(async move {
            tokio::time::sleep(Duration::from_millis((t_deploy + 60_000 - now_ms()).max(0) as u64)).await;
            out.line("pods", json!({"t": now_ms(), "tag": "pend319 before removal", "apps": {"pend319": pods_of(&a, "pend319").await}}));
            call(&out, "remove pend319 (60 s after its deployment)", || a.delete("/v3/apps/pend319")).await;
        })
    };
    let cron = {
        let (a, out, w) = (c.admin_of(0), out.clone(), w.clone());
        tokio::spawn(async move {
            wait_until(Duration::from_secs(600), "a319 pod 1 ready", || async {
                (ready_count(&a, "a319").await >= 2).then_some(())
            })
            .await;
            let _ = &w;
            deploy(&a, &out, "deploy cron319", vec![job("cron319", IMG_CRON, None, 1.0, 64)]).await;
            let run = call(&out, "cron319 run started", || a.post("/v3/jobs/cron319/runs", json!({}))).await;
            let id = run["id"].as_str().unwrap().to_string();
            wait_until(Duration::from_secs(300), "cron319 run finished", || async {
                let r = a.get(&format!("/v3/runs/{id}")).await.ok()?;
                matches!(r["state"].as_str(), Some("succeeded" | "failed" | "cancelled")).then_some(())
            })
            .await;
            phase(&out, "cron319 run finished");
            id
        })
    };

    wait_until(Duration::from_secs(300), "a319 pod 0 ready", || async {
        (ready_count(&a, "a319").await >= 1).then_some(())
    })
    .await;
    phase(&out, "a319 pod 0 ready");
    tokio::time::sleep(Duration::from_secs(10)).await;
    slow_start(&w, &out, "nca-a319-main-1-g1", "a319/main/1");
    deploy(&a, &out, "a319 scale 2", vec![a319(2)]).await;
    wait_until(Duration::from_secs(300), "a319 2 ready", || async {
        (ready_count(&a, "a319").await >= 2).then_some(())
    })
    .await;
    phase(&out, "a319 pod 1 ready");
    tokio::time::sleep(Duration::from_secs(10)).await;
    slow_start(&w, &out, "nca-a319-main-2-g1", "a319/main/2");
    deploy(&a, &out, "a319 scale 3", vec![a319(3)]).await;
    wait_until(Duration::from_secs(300), "a319 3 ready", || async {
        (ready_count(&a, "a319").await >= 3).then_some(())
    })
    .await;
    phase(&out, "a319 pod 2 ready");
    tokio::time::sleep(Duration::from_secs(20)).await;
    deploy(&a, &out, "a319 scale 2 (pod 2 stops)", vec![a319(2)]).await;
    tokio::time::sleep(Duration::from_secs(12)).await;
    deploy(&a, &out, "a319 scale 1 (pod 1 stops)", vec![a319(1)]).await;
    tokio::time::sleep(Duration::from_secs(12)).await;
    action(&a, &out, "a319 stopped (pod 0 stops)", "/v3/apps/a319:stop").await;
    never_timer.await.unwrap();
    pend_timer.await.unwrap();
    let cron_run = cron.await.unwrap();
    wait_until(Duration::from_secs(120), "a319 pods gone", || async {
        a.list_all("/v3/apps/a319/pods").await.ok().filter(|p| p.is_empty()).map(|_| ())
    })
    .await;
    phase(&out, "a319 pods gone");

    // lr319: a pod placed before, stopped after, a restart of the Raft leader.
    slow_start(&w, &out, "nca-lr319-main-0-g1", "lr319/main/0");
    deploy(&a, &out, "deploy lr319", vec![lr319()]).await;
    wait_until(Duration::from_secs(300), "lr319 ready", || async {
        (ready_count(&a, "lr319").await >= 1).then_some(())
    })
    .await;
    phase(&out, "lr319 ready");
    tokio::time::sleep(Duration::from_secs(5)).await;
    let leader = leader_idx(&c).expect("a leader");
    let pod_machine = pods_of(&a, "lr319").await;
    out.line("leader", json!({"leader": format!("n{leader}"), "lr319_pod_machines": pod_machine, "t": now_ms()}));
    c.kill(leader).await;
    phase(&out, &format!("killed the leader n{leader}"));
    c.start(leader).await;
    wait_serving_v3(&c, leader, true).await;
    wait_voters(&c).await;
    let a = c.admin_of(0);
    phase(&out, "cluster whole after the leader restart");
    tokio::time::sleep(Duration::from_secs(10)).await;
    action(&a, &out, "lr319 stopped", "/v3/apps/lr319:stop").await;
    wait_until(Duration::from_secs(120), "lr319 pods gone", || async {
        a.list_all("/v3/apps/lr319/pods").await.ok().filter(|p| p.is_empty()).map(|_| ())
    })
    .await;
    phase(&out, "lr319 pods gone");

    // the handler
    deploy(&a, &out, "deploy hdl319 (on app.created)", vec![job("hdl319", IMG_HDL, Some("app.created"), 0.25, 64)]).await;
    tokio::time::sleep(Duration::from_secs(3)).await;
    deploy(&a, &out, "deploy trg319 (app.created)", vec![trg319()]).await;
    let hrun = wait_until(Duration::from_secs(120), "handler run", || async {
        let r = a.list_all("/v3/runs?job_id=hdl319").await.ok()?;
        r.first().and_then(|x| x["id"].as_str().map(str::to_string))
    })
    .await;
    phase(&out, "handler run seen");
    wait_until(Duration::from_secs(300), "handler run finished", || async {
        let r = a.get(&format!("/v3/runs/{hrun}")).await.ok()?;
        matches!(r["state"].as_str(), Some("succeeded" | "failed" | "cancelled")).then_some(())
    })
    .await;
    phase(&out, "handler run finished");
    tokio::time::sleep(Duration::from_secs(2)).await;
    action(&a, &out, "trg319 stopped", "/v3/apps/trg319:stop").await;
    wait_until(Duration::from_secs(120), "trg319 pods gone", || async {
        a.list_all("/v3/apps/trg319/pods").await.ok().filter(|p| p.is_empty()).map(|_| ())
    })
    .await;
    phase(&out, "trg319 pods gone");
    stop.store(true, Ordering::Relaxed);
    let _ = sampler.await;

    // settle: the rows stop changing
    tokio::time::sleep(Duration::from_millis(3 * settle_ms())).await;
    let mut last = String::new();
    for _ in 0..40 {
        let sig = usage_sig(&a).await;
        if sig == last {
            break;
        }
        last = sig;
        tokio::time::sleep(Duration::from_millis(2 * settle_ms())).await;
    }
    phase(&out, "usage stable");
    usage_queries(&a, &out).await;
    for (name, id) in [("run", cron_run), ("handler_run", hrun)] {
        let r = a.get(&format!("/v3/runs/{id}")).await.unwrap_or_default();
        out.line("runs", json!({"name": name, "t": now_ms(), "run": r}));
    }
    out.line("events", json!({"t": now_ms(), "items": events(&a).await}));
    let mut apps = serde_json::Map::new();
    for id in ["a319", "never319", "lr319", "trg319"] {
        apps.insert(id.into(), pods_of(&a, id).await);
    }
    out.line("pods", json!({"t": now_ms(), "tag": "end", "apps": apps}));
    phase(&out, "end of watch");
    dump_log(&raft_db, &out);
    out.line(
        "end",
        json!({"loadavg_end": std::fs::read_to_string("/proc/loadavg").unwrap_or_default().trim(), "t": now_ms(), "errors": []}),
    );
    c.shutdown_all().await;
}
