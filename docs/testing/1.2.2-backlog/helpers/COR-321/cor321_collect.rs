//! COR-321, in-process half: collects what the judgement needs, on three real
//! nodes in one process (real Raft, SQLite and API; Docker, network and proxy are the fakes of
//! `daemon/tests/support`). Local volumes only: their metering is done by `apply` from the
//! replicated rows and the leader-stamped time of each log entry, so the fake Docker does not
//! change it.
//!
//! This file is NOT part of the repository's test suite. `run-sim.sh` copies it to
//! `daemon/tests/cor321_collect.rs` for one run and removes it afterwards. It judges nothing:
//! it writes `raw.jsonl` (see below) and `analyze.py` holds the expectations, which were written
//! before the first run.
//!
//! # Scale
//!
//! `usage_settle` is `COR321_SETTLE_MS` (default 5000 ms) instead of 5 minutes, so one "hour"
//! of the record is 12 settle periods (the 6 hours are 72 periods, 360 s at the default). The
//! campaign of `NCA_FULL=1` (6 real hours) is not run here.
//!
//! # Timeline (T0 = both slots of `c321` ready)
//!
//! - deploy of `c321` (2 slots, local volume `data` 10 GiB `retain=false`, an ephemeral volume
//!   `scratch` of 1 GiB, labels), `eph` (ephemeral volume only), `pend` (1 slot, local volume
//!   1 GiB) and `unplaced` (`requires` a label no machine has, local volume 1 GiB)
//! - T0 + 1h: `pend` is stopped, redeployed with `requires` a label no machine has and started:
//!   its pod is pending while its volume stays on its machine
//! - T0 + 2h: `c321` is stopped
//! - T0 + 3h: `c321` is redeployed with scale 1 and started (slot 1 keeps its volume)
//! - T0 + 3h: `pend` is removed (its volume is deleted)
//! - T0 + 5h: `c321` is redeployed without the volume `data` (retain false: both slots deleted)
//! - then `short`: synchronised to a `RecordUsage` entry, deployed (1 slot, local 512 MiB), removed
//!   as soon as its slot is placed
//! - until T0 + 6h and at least 4 settle periods after the last deletion
//!
//! # Output (`$COR321_OUT/raw.jsonl`, one JSON object per line)
//!
//! - `meta`: settle, hour, test start
//! - `phase`: name, wall time `t` (ms), response
//! - `sample`: every 100 ms when something changed: `usage` (rows of kind `volume` of the
//!   voter's state: day, resource_id, machine_id, labels, disk_mib_ms, updated_at_ms),
//!   `app_disk` (sum of `disk_mib_ms` of other kinds), `home` (`volume_home`), `disk`
//!   (`local_disk`), `alloc` (allocation rows: instance, machine)
//! - `log`: every log entry of voter 0 that has a time: idx, at, type, command (when small)
//! - `usage_api`: the answers of `GET /v3/usage`
//! - `pods`: pod lists at the phases

mod support;

use nabedra_container_apps::cluster::{InitOptions, init};
use nabedra_container_apps::types::now_ms;
use rusqlite::{Connection, types::ValueRef};
use serde_json::{Value, json};
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use support::v3::{invite_v3, wait_serving_v3};
use support::{Admin, Cluster, LONG, NodeOpts, db, wait_until};

const IMAGE: &str = "docker.io/fixture/cor321:1";
const DIGEST: &str = "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";
const TEST_ID: u8 = 241;
const GIB: u64 = 1 << 30;
const MIB: u64 = 1 << 20;

fn settle_ms() -> u64 {
    std::env::var("COR321_SETTLE_MS")
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(5000)
}

fn hour() -> Duration {
    Duration::from_millis(12 * settle_ms())
}

fn out_dir() -> PathBuf {
    PathBuf::from(std::env::var("COR321_OUT").expect("COR321_OUT"))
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

fn rows(conn: &Connection, sql: &str) -> Vec<Value> {
    let Ok(mut st) = conn.prepare(sql) else {
        return vec![];
    };
    let n = st.column_count();
    let Ok(it) = st.query_map([], |r| {
        let mut row = Vec::new();
        for i in 0..n {
            row.push(match r.get_ref(i)? {
                ValueRef::Null => Value::Null,
                ValueRef::Integer(v) => json!(v),
                ValueRef::Real(v) => json!(v),
                ValueRef::Text(t) => json!(String::from_utf8_lossy(t)),
                ValueRef::Blob(_) => Value::Null,
            });
        }
        Ok(Value::Array(row))
    }) else {
        return vec![];
    };
    it.filter_map(|r| r.ok()).collect()
}

fn snapshot(conn: &Connection) -> Value {
    json!({
        "usage": rows(conn, "SELECT day, resource_id, machine_id, labels, disk_mib_ms, updated_at_ms FROM usage_days WHERE kind='volume' ORDER BY day, resource_id, machine_id, labels"),
        "app_disk": rows(conn, "SELECT COALESCE(SUM(disk_mib_ms),0) FROM usage_days WHERE kind!='volume'"),
        "home": rows(conn, "SELECT instance, scope, volume, machine FROM volume_home ORDER BY instance"),
        "disk": rows(conn, "SELECT volume_id, instance, app, name, machine, removed_at, deleting FROM local_disk ORDER BY volume_id"),
        "alloc": rows(conn, "SELECT instance, machine FROM allocation ORDER BY instance, machine"),
    })
}

struct Sampler {
    stop: Arc<AtomicBool>,
    handle: Option<std::thread::JoinHandle<()>>,
}

impl Sampler {
    fn start(path: PathBuf, out: Arc<Out>) -> Self {
        let stop = Arc::new(AtomicBool::new(false));
        let s = stop.clone();
        let handle = std::thread::spawn(move || {
            let mut conn = db::open(&path).ok();
            let mut last = Value::Null;
            while !s.load(Ordering::Relaxed) {
                if conn.is_none() {
                    conn = db::open(&path).ok();
                }
                if let Some(c) = &conn {
                    let t = now_ms();
                    let snap = snapshot(c);
                    if snap != last {
                        let mut v = snap.clone();
                        v["t"] = json!(t);
                        out.line("sample", v);
                        last = snap;
                    }
                }
                std::thread::sleep(Duration::from_millis(100));
            }
        });
        Self {
            stop,
            handle: Some(handle),
        }
    }
    fn finish(&mut self) {
        self.stop.store(true, Ordering::Relaxed);
        if let Some(h) = self.handle.take() {
            let _ = h.join();
        }
    }
}

impl Drop for Sampler {
    fn drop(&mut self) {
        self.finish();
    }
}

/// Every log entry of the voter that has a time, written as `log` lines.
fn dump_log(path: &Path, out: &Out) {
    let conn = db::open(path).unwrap();
    let mut st = conn.prepare("SELECT idx, entry FROM log ORDER BY idx").unwrap();
    let it = st
        .query_map([], |r| Ok((r.get::<_, i64>(0)?, r.get::<_, Vec<u8>>(1)?)))
        .unwrap();
    let mut n = 0;
    for r in it {
        let (idx, bytes) = r.unwrap();
        let v: Value = serde_json::from_slice(&bytes).unwrap();
        let normal = &v["payload"]["Normal"];
        if normal.is_null() {
            continue;
        }
        let cmd = &normal["command"];
        let small = cmd.to_string().len() < 700 && cmd["type"] != "batch";
        // The commands the entry holds (a `batch` holds several), reduced to the fields the
        // judgement uses: no command is dropped for its size.
        let mut holds: Vec<&Value> = vec![cmd];
        if let Some(list) = cmd["commands"].as_array() {
            holds.extend(list.iter());
        }
        let ops: Vec<Value> = holds
            .iter()
            .map(|c| {
                json!({"type": c["type"], "instance": c["instance"], "machine": c["machine"],
                       "volume_id": c["volume_id"], "request_id": c["request_id"],
                       "id": c["id"], "answer": c["answer"]})
            })
            .collect();
        out.line(
            "log",
            json!({"idx": idx, "at": normal["at"], "type": cmd["type"], "ops": ops,
                   "cmd": if small { cmd.clone() } else { Value::Null }}),
        );
        n += 1;
    }
    out.line("log_done", json!({"entries": n}));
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
    cluster.world.set_tag(IMAGE, DIGEST);
    cluster.start(0).await;
    let initialised = init(
        cluster.nodes[0].node.as_ref().unwrap(),
        InitOptions {
            name: "cor321".into(),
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
    wait_until(LONG, "3 voting controllers", || async {
        let leader = cluster.nodes.iter().find_map(|node| {
            let raft = node.node.as_ref()?.cluster.as_ref()?.raft.as_ref()?;
            raft.leader()?.is_self.then_some(raft)
        })?;
        (leader.membership().voters.len() == 3).then_some(())
    })
    .await;
    cluster
}

fn spec(id: &str, scale: u64, requires: Value, volumes: Value) -> Value {
    json!({"kind": "app", "spec": {
        "id": id, "image": IMAGE, "port": null, "scale": scale, "requires": requires,
        "labels": {"team": "cor321", "tier": id},
        "reserved_cpu": 0.05, "reserved_memory": 16 * MIB, "max_cpu": 1,
        "max_memory": 256 * MIB, "stop_timeout": 2_000, "volumes": volumes}})
}

fn local(name: &str, size: u64) -> Value {
    json!({"name": name, "type": "local", "size": size, "retain": false})
}

fn scratch() -> Value {
    json!({"name": "scratch", "type": "ephemeral", "size": GIB})
}

/// A call of the harness is repeated when it answers an error such as `unknown_outcome` (a
/// forwarded proposal timed out on a loaded host; the first attempt's control run lost the
/// removal of `pend` that way). Every failed try is written into the phase line.
const TRIES: usize = 6;

async fn deploy(a: &Admin, out: &Out, name: &str, resources: Vec<Value>) -> Value {
    let mut errors: Vec<String> = Vec::new();
    for _ in 0..TRIES {
        match a.post("/v3/deploy", json!({"resources": resources.clone()})).await {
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
    panic!("deploy {name}: {errors:?}");
}

async fn action(a: &Admin, out: &Out, name: &str, path: &str) -> Value {
    let mut errors: Vec<String> = Vec::new();
    for _ in 0..TRIES {
        match a.post(path, json!({})).await {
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
    panic!("{name} {path}: {errors:?}");
}

async fn remove_app(a: &Admin, out: &Out, name: &str, app: &str) {
    let mut errors: Vec<String> = Vec::new();
    for _ in 0..TRIES {
        match a.delete(&format!("/v3/apps/{app}")).await {
            Ok(r) => {
                out.line("phase", json!({"name": name, "t": now_ms(), "response": r, "failed_tries": errors}));
                return;
            }
            Err(e) => {
                let text = e.to_string();
                // an earlier try that timed out may have been committed after all: the app is gone
                if !errors.is_empty() && (text.contains("not_found") || text.contains("404")) {
                    out.line("phase", json!({"name": name, "t": now_ms(), "response": null,
                                             "gone_on_retry": text, "failed_tries": errors}));
                    return;
                }
                errors.push(text);
                tokio::time::sleep(Duration::from_secs(1)).await;
            }
        }
    }
    panic!("{name}: {errors:?}");
}

async fn pods(a: &Admin, out: &Out, tag: &str, apps: &[&str]) {
    let mut all = serde_json::Map::new();
    for app in apps {
        let p = a
            .list_all(&format!("/v3/apps/{app}/pods"))
            .await
            .unwrap_or_default();
        all.insert(
            app.to_string(),
            json!(
                p.iter()
                    .map(|p| json!([p["id"], p["state"], p["machine_id"]]))
                    .collect::<Vec<_>>()
            ),
        );
    }
    out.line("pods", json!({"tag": tag, "t": now_ms(), "apps": all}));
}

async fn count_pods(a: &Admin, app: &str, state: &str) -> usize {
    a.list_all(&format!("/v3/apps/{app}/pods"))
        .await
        .unwrap_or_default()
        .iter()
        .filter(|p| p["state"] == state)
        .count()
}

fn scalar(conn: &Connection, sql: &str) -> i64 {
    conn.query_row(sql, [], |r| r.get::<_, Option<i64>>(0))
        .ok()
        .flatten()
        .unwrap_or(0)
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn collect() {
    let out = Arc::new(Out::new());
    let mut c = start_cluster().await;
    let state_db = c.nodes[0].cfg.state_db();
    let raft_db = c.nodes[0].cfg.raft_db();
    out.line(
        "meta",
        json!({"settle_ms": settle_ms(), "hour_ms": hour().as_millis() as u64,
               "started": now_ms(), "voters": 3}),
    );
    let mut sampler = Sampler::start(state_db.clone(), out.clone());
    let conn = db::open(&state_db).unwrap();
    let a = c.admin_of(0);
    let h = hour();
    let none = json!({});
    let gpu = json!({"gpu": "yes"});

    deploy(
        &a,
        &out,
        "deploy c321 eph pend unplaced",
        vec![
            spec(
                "c321",
                2,
                none.clone(),
                json!({"/data": local("data", 10 * GIB), "/scratch": scratch()}),
            ),
            spec("eph", 1, none.clone(), json!({"/scratch": scratch()})),
            spec("pend", 1, none.clone(), json!({"/data": local("data", GIB)})),
            spec("unplaced", 1, gpu.clone(), json!({"/data": local("data", GIB)})),
        ],
    )
    .await;
    tokio::time::sleep(Duration::from_secs(10)).await;
    pods(&a, &out, "10 s after the first deploy", &["c321", "eph", "pend", "unplaced"]).await;
    wait_until(Duration::from_secs(120), "c321 2 ready, pend 1, eph 1", || async {
        (count_pods(&a, "c321", "ready").await == 2
            && count_pods(&a, "pend", "ready").await == 1
            && count_pods(&a, "eph", "ready").await == 1)
            .then_some(())
    })
    .await;
    let t0 = Instant::now();
    out.line("phase", json!({"name": "T0", "t": now_ms()}));
    pods(&a, &out, "T0", &["c321", "eph", "pend", "unplaced"]).await;

    // T0 + 1h: pend stopped, redeployed unplaceable, started: a pending pod holding a volume.
    tokio::time::sleep_until((t0 + h).into()).await;
    action(&a, &out, "stop pend", "/v3/apps/pend:stop").await;
    deploy(
        &a,
        &out,
        "redeploy pend requires gpu",
        vec![spec("pend", 1, gpu.clone(), json!({"/data": local("data", GIB)}))],
    )
    .await;
    action(&a, &out, "start pend", "/v3/apps/pend:start").await;
    tokio::time::sleep(Duration::from_secs(3)).await;
    pods(&a, &out, "pend pending", &["pend"]).await;

    // T0 + 2h: c321 stopped.
    tokio::time::sleep_until((t0 + 2 * h).into()).await;
    action(&a, &out, "stop c321", "/v3/apps/c321:stop").await;
    tokio::time::sleep(Duration::from_secs(3)).await;
    pods(&a, &out, "c321 stopped", &["c321"]).await;

    // T0 + 3h: c321 scale 1 and started; pend removed.
    tokio::time::sleep_until((t0 + 3 * h).into()).await;
    deploy(
        &a,
        &out,
        "redeploy c321 scale 1",
        vec![spec(
            "c321",
            1,
            none.clone(),
            json!({"/data": local("data", 10 * GIB), "/scratch": scratch()}),
        )],
    )
    .await;
    action(&a, &out, "start c321", "/v3/apps/c321:start").await;
    remove_app(&a, &out, "remove pend", "pend").await;
    tokio::time::sleep(Duration::from_secs(3)).await;
    pods(&a, &out, "c321 scale 1", &["c321"]).await;

    // T0 + 5h: the volume leaves the declaration of c321 (retain false).
    tokio::time::sleep_until((t0 + 5 * h).into()).await;
    deploy(
        &a,
        &out,
        "redeploy c321 without data",
        vec![spec("c321", 1, none.clone(), json!({"/scratch": scratch()}))],
    )
    .await;
    wait_until(Duration::from_secs(120), "c321 volumes cleaned", || async {
        (scalar(&conn, "SELECT COUNT(*) FROM local_disk WHERE app='c321'") == 0
            && scalar(&conn, "SELECT COUNT(*) FROM volume_home WHERE scope='c321'") == 0)
            .then_some(())
    })
    .await;
    out.line("phase", json!({"name": "c321 cleaned seen", "t": now_ms()}));

    // `short`: created right after a RecordUsage entry, removed as soon as it is placed.
    let tick = scalar(&conn, "SELECT MAX(updated_at_ms) FROM usage_days");
    wait_until(Duration::from_secs(60), "a usage entry", || async {
        (scalar(&conn, "SELECT MAX(updated_at_ms) FROM usage_days") > tick).then_some(())
    })
    .await;
    out.line("phase", json!({"name": "tick seen before short", "t": now_ms()}));
    deploy(
        &a,
        &out,
        "deploy short",
        vec![spec("short", 1, none.clone(), json!({"/data": local("data", 512 * MIB)}))],
    )
    .await;
    wait_until(Duration::from_secs(60), "short placed", || async {
        (scalar(&conn, "SELECT COUNT(*) FROM volume_home WHERE scope='short'") > 0).then_some(())
    })
    .await;
    out.line("phase", json!({"name": "short placed seen", "t": now_ms()}));
    remove_app(&a, &out, "remove short", "short").await;
    wait_until(Duration::from_secs(60), "short cleaned", || async {
        (scalar(&conn, "SELECT COUNT(*) FROM local_disk WHERE app='short'") == 0
            && scalar(&conn, "SELECT COUNT(*) FROM volume_home WHERE scope='short'") == 0)
            .then_some(())
    })
    .await;
    out.line("phase", json!({"name": "short cleaned seen", "t": now_ms()}));

    // Watch until T0 + 6h and at least 4 settle periods after the last deletion.
    let after = Instant::now() + Duration::from_millis(4 * settle_ms());
    tokio::time::sleep_until((t0 + 6 * h).max(after).into()).await;
    out.line("phase", json!({"name": "end of watch", "t": now_ms()}));
    pods(&a, &out, "end", &["c321", "eph", "unplaced"]).await;

    // The API's own reading of the rows.
    let day = |ms: i64| nabedra_container_apps::usage::day_of(ms);
    let (start, end) = (day(now_ms() - 86_400_000), day(now_ms() + 86_400_000));
    for group in ["kind,volume,machine_id", "kind,volume,label:team,label:tier", "kind,app_id"] {
        let r = a
            .get(&format!(
                "/v3/usage?start={start}&end={end}&group_by={group}"
            ))
            .await;
        out.line(
            "usage_api",
            json!({"group_by": group, "t": now_ms(), "response": r.as_ref().ok(),
                   "error": r.as_ref().err().map(|e| e.to_string())}),
        );
    }
    sampler.finish();
    dump_log(&raft_db, &out);
    c.shutdown_all().await;
}
