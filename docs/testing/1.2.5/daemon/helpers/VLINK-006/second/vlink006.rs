//! VLINK-006, "A change is made at most once, and never late": one seed, the check after the fix
//! round. `run.sh` copies this file into `daemon/tests` of a scratch copy of the tree, builds it once
//! and runs one process per seed. It is not a repository test. What it expects is in `EXPECTED.md`
//! beside it; what differs from the first check's harness is listed there.
//!
//! Three real `Node`s in this process (the repository's harness, `daemon/tests/support`: real Raft,
//! SWIM, SQLite, admin API and link loop; Docker, host network and Caddy are fakes) and the shared
//! test website in a child process, over HTTPS on loopback.
//!
//! Environment: `SEED` (1 to 10), `OUT` (directory), `SHARED` (helpers/shared), `HERE`
//! (helpers/VLINK-006/second), `BESIDE=0` (leave out the tries beside the pass criteria),
//! `SMOKE=1` (harness development only: 20 writes, no result counts).

#![allow(clippy::all)]

mod support;

use nabedra_container_apps::NodeConfig;
use nabedra_container_apps::cluster::{InitOptions, init};
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};
use std::io::Write;
use std::net::SocketAddr;
use std::path::PathBuf;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::time::{Duration, Instant};
use support::v3::{invite_v3, wait_serving_v3};
use support::{Admin, Cluster, LONG, NodeOpts, Rng, wait_until};
use tokio::io::{AsyncReadExt, AsyncWriteExt};

const LABEL: &str = "s";
const APPS: usize = 10;
const WAVE: usize = 5;
/// 20 cuts, by kind: before the cluster got the requests; between the commit and the answer
/// (the answer never arrives, or arrives and is not acknowledged); in the middle of the answer.
const CUTS: [(&str, usize); 4] = [
    ("drop_requests", 7),
    ("drop_answers", 4),
    ("lose_ack", 3),
    ("half_response", 6),
];
const WRITE_LEFT_MS: i64 = 600_000;
/// The first write of a seed: its time has passed when it is given again.
const FIRST_LEFT_MS: i64 = 30_000;
const EXPIRED: usize = 20;
const EXPIRED_LEFT_MS: i64 = -1_000;
const BEHIND_MS: i64 = 600_000;
const LIVE_LEFT_MS: i64 = 30_000;
const WAIT_ANSWERS: Duration = Duration::from_secs(180);

fn var(name: &str) -> String {
    std::env::var(name).unwrap_or_else(|_| panic!("{name} is not set"))
}

fn load() -> String {
    std::fs::read_to_string("/proc/loadavg")
        .unwrap_or_default()
        .split_whitespace()
        .take(3)
        .collect::<Vec<_>>()
        .join(" ")
}

/// Every timer at its production default: 30 nodes run side by side on a busy laptop, and the
/// short timers of the repository's harness would make elections nobody asked for.
fn tweak(cfg: &mut NodeConfig) {
    let own = cfg.clone();
    *cfg = NodeConfig {
        data_dir: own.data_dir,
        config_path: own.config_path,
        socket_path: own.socket_path,
        docker_socket: own.docker_socket,
        listen: own.listen,
        advertise: own.advertise,
        caddy_admin: own.caddy_admin,
        dns_port: 0,
        allow_loopback_webhooks: true,
        extra_webhook_roots: vec![PathBuf::from(var("VLINK006_CA"))],
        ..NodeConfig::default()
    };
}

// ───────────────────────────── the report ─────────────────────────────

struct Report {
    seed: u64,
    started: Instant,
    observed: Vec<Value>,
    false_count: usize,
}

impl Report {
    fn say(&self, line: &str) {
        println!(
            "[seed {} t+{:.1}s load {}] {line}",
            self.seed,
            self.started.elapsed().as_secs_f64(),
            load()
        );
        let _ = std::io::stdout().flush();
    }
    fn obs(&mut self, check: &str, ok: bool, detail: String) {
        self.false_count += usize::from(!ok);
        self.say(&format!(
            "OBS {check} {} {detail}",
            if ok { "ok" } else { "FALSE" }
        ));
        self.observed
            .push(json!({"check": check, "ok": ok, "detail": detail}));
    }
}

// ───────────────────────────── the website ─────────────────────────────

struct Web {
    control: SocketAddr,
}

impl Web {
    async fn try_op(&self, op: &Value) -> Result<Value, String> {
        let body = op.to_string();
        let mut s = tokio::net::TcpStream::connect(self.control)
            .await
            .map_err(|e| e.to_string())?;
        let head = format!(
            "POST / HTTP/1.1\r\nHost: control\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
            body.len()
        );
        s.write_all(head.as_bytes())
            .await
            .map_err(|e| e.to_string())?;
        s.write_all(body.as_bytes())
            .await
            .map_err(|e| e.to_string())?;
        let mut all = Vec::new();
        s.read_to_end(&mut all).await.map_err(|e| e.to_string())?;
        let at = all
            .windows(4)
            .position(|w| w == b"\r\n\r\n")
            .ok_or("no head")?;
        let v: Value = serde_json::from_slice(&all[at + 4..]).map_err(|e| e.to_string())?;
        match v.get("ok") {
            Some(ok) => Ok(ok.clone()),
            None => Err(format!("website: {v}")),
        }
    }
    async fn op(&self, op: Value) -> Value {
        self.try_op(&op)
            .await
            .unwrap_or_else(|e| panic!("website {}: {e}", op["op"]))
    }
    async fn queue_many(&self, items: &[Value]) -> Vec<String> {
        let ids = self
            .op(json!({"op": "queue_many", "label": LABEL, "items": items}))
            .await;
        ids.as_array()
            .expect("ids")
            .iter()
            .map(|i| i.as_str().expect("id").to_string())
            .collect()
    }
    /// Every request of the link by id, bodies included.
    async fn results(&self) -> BTreeMap<String, Value> {
        let all = self
            .op(json!({"op": "results", "label": LABEL, "bodies": true}))
            .await;
        all.as_array()
            .expect("results")
            .iter()
            .map(|r| (r["id"].as_str().unwrap().to_string(), r.clone()))
            .collect()
    }
    async fn hits(&self) -> BTreeMap<String, usize> {
        let state = self.op(json!({"op": "state"})).await;
        let mut out = BTreeMap::new();
        for hit in state["hits"].as_array().expect("hits") {
            *out.entry(hit["kind"].as_str().unwrap().to_string())
                .or_insert(0) += 1;
        }
        out
    }
    /// The requests whose answers were in the call of the newest hit of `kind`.
    async fn last_hit(&self, kind: &str) -> Vec<String> {
        let state = self.op(json!({"op": "state"})).await;
        state["hits"]
            .as_array()
            .expect("hits")
            .iter()
            .rev()
            .find(|h| h["kind"] == kind)
            .and_then(|h| h["answers"].as_array())
            .map(|a| a.iter().filter_map(|i| i.as_str().map(str::to_string)).collect())
            .unwrap_or_default()
    }
    async fn arm(&self, kind: &str, count: usize, value: Option<u64>) {
        self.op(json!({"op": "arm", "kind": kind, "count": count, "value": value}))
            .await;
    }
    /// Waits until every one of `ids` has at least `count` answers; those that have not.
    async fn wait_answers(&self, ids: &[String], count: u64, limit: Duration) -> Vec<String> {
        let start = Instant::now();
        loop {
            let all = self.results().await;
            let missing: Vec<String> = ids
                .iter()
                .filter(|id| all[*id]["count"].as_u64().unwrap_or(0) < count)
                .cloned()
                .collect();
            if missing.is_empty() || start.elapsed() > limit {
                return missing;
            }
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
    }
}

struct Child(std::process::Child);

impl Drop for Child {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

// ───────────────────────────── the cluster, asked directly ─────────────────────────────

/// A call on any node's own socket, retried for a minute.
async fn direct(admins: &[Admin], method: &str, path: &str, body: Option<Value>) -> Value {
    let start = Instant::now();
    loop {
        let mut last = String::new();
        for admin in admins {
            match admin.call(method, path, body.clone(), &[]).await {
                Ok(v) => return v,
                Err(e) => last = format!("{e}"),
            }
        }
        assert!(
            start.elapsed() < Duration::from_secs(60),
            "{method} {path}: {last}"
        );
        tokio::time::sleep(Duration::from_millis(200)).await;
    }
}

struct Snapshot {
    revision: u64,
    /// Every history entry of every app: (app, revision, the entry's `env` as JSON text).
    history: Vec<(String, u64, String)>,
    /// Run ids per job.
    runs: BTreeMap<String, Vec<String>>,
}

impl Snapshot {
    async fn take(admins: &[Admin]) -> Snapshot {
        let status = direct(admins, "GET", "/v3/cluster/status", None).await;
        let mut history = Vec::new();
        for a in 0..APPS {
            let app = app_id(a);
            let page = direct(
                admins,
                "GET",
                &format!("/v3/apps/{app}/history?limit=1000"),
                None,
            )
            .await;
            assert!(page["next_page_token"].is_null(), "history has a next page");
            for item in page["items"].as_array().expect("history") {
                history.push((
                    app.clone(),
                    item["id"].as_u64().expect("revision"),
                    item["spec"]["env"].to_string(),
                ));
            }
        }
        let page = direct(admins, "GET", "/v3/runs?limit=1000", None).await;
        assert!(page["next_page_token"].is_null(), "runs have a next page");
        let mut runs: BTreeMap<String, Vec<String>> = BTreeMap::new();
        for item in page["items"].as_array().expect("runs") {
            let job = item["job_id"]
                .as_str()
                .unwrap_or_else(|| panic!("a run without job_id: {item}"));
            runs.entry(job.to_string())
                .or_default()
                .push(item["id"].as_str().expect("run id").to_string());
        }
        Snapshot {
            revision: status["revision"].as_u64().expect("revision"),
            history,
            runs,
        }
    }
    /// The history entries that carry `value`.
    fn entries(&self, value: &str) -> Vec<(&str, u64)> {
        let quoted = format!("\"{value}\"");
        self.history
            .iter()
            .filter(|(_, _, env)| env.contains(&quoted))
            .map(|(app, rev, _)| (app.as_str(), *rev))
            .collect()
    }
    fn run_count(&self) -> usize {
        self.runs.values().map(Vec::len).sum()
    }
}

fn app_id(a: usize) -> String {
    format!("a{a:02}")
}
fn job_id(j: usize) -> String {
    format!("j{j:02}")
}
fn app_resource(app: &str, value: &str) -> Value {
    json!({"kind": "app", "spec": {"id": app, "image": "busybox", "port": null, "env": {"V": value}}})
}
fn deploy_item(app: &str, value: &str, left_ms: i64) -> Value {
    json!({"method": "POST", "path": "/v3/deploy",
           "body": {"resources": [app_resource(app, value)]}, "left_ms": left_ms})
}

#[derive(Clone)]
enum Kind {
    Deploy { app: String, value: String },
    Run { job: String },
}

fn leader(cluster: &Cluster) -> Option<usize> {
    cluster.nodes.iter().position(|n| {
        n.node
            .as_ref()
            .and_then(|n| n.cluster.as_ref())
            .and_then(|c| c.raft.as_ref())
            .and_then(|r| r.leader())
            .is_some_and(|l| l.is_self)
    })
}

/// The `env` of an app, as JSON text.
async fn env_of(admins: &[Admin], app: &str) -> String {
    direct(admins, "GET", &format!("/v3/apps/{app}"), None).await["env"].to_string()
}

/// One deploy of `value` with `left_ms` left, in an answer the website holds for 20 s after it wrote
/// `now`. With `newer`, that value is deployed directly meanwhile. With `gate`, the gate is opened
/// once the request is queued. It has to be refused when `left_ms` is under the 20 s, else carried out.
#[allow(clippy::too_many_arguments)]
async fn held_up(
    report: &mut Report,
    web: &Web,
    admins: &[Admin],
    name: &str,
    app: &str,
    value: &str,
    left_ms: i64,
    newer: Option<&str>,
    gate: Option<f64>,
) {
    const HELD_MS: i64 = 20_000;
    let before = Snapshot::take(admins).await;
    let hits = web.hits().await.get("late").copied().unwrap_or(0);
    web.arm("late", 1, Some(HELD_MS as u64)).await;
    let ids = web.queue_many(&[deploy_item(app, value, left_ms)]).await;
    if let Some(drop_before) = gate {
        web.op(json!({"op": "gate_open", "drop_before": drop_before})).await;
    }
    let start = Instant::now();
    while web.hits().await.get("late").copied().unwrap_or(0) == hits {
        assert!(start.elapsed() < LONG, "no call took the held up request");
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
    if let Some(newer) = newer {
        direct(admins, "POST", "/v3/deploy", Some(json!({"resources": [app_resource(app, newer)]}))).await;
    }
    let missing = web.wait_answers(&ids, 1, WAIT_ANSWERS).await;
    let all = web.results().await;
    let result = &all[&ids[0]];
    let after = Snapshot::take(admins).await;
    let env = env_of(admins, app).await;
    let calls = web.op(json!({"op": "calls"})).await;
    let call = calls
        .as_array()
        .expect("calls")
        .iter()
        .find(|c| {
            c["late_ms"].is_number()
                && c["sent"]["requests"].as_array().is_some_and(|r| r.iter().any(|i| i == ids[0].as_str()))
        })
        .cloned()
        .unwrap_or(Value::Null);
    let held_for = call["released_t"].as_i64().unwrap_or(0) - call["sent"]["now"].as_i64().unwrap_or(0);
    let left_at_now = result["before"].as_i64().unwrap_or(0) - call["sent"]["now"].as_i64().unwrap_or(0);
    let after_before = call["released_t"].as_i64().unwrap_or(0) - result["before"].as_i64().unwrap_or(0);
    report.obs(
        &format!("harness {name}: the request reached the cluster only by the answer held 20 s"),
        result["given"] == 1 && call["client_gone"].is_null() && held_for >= HELD_MS,
        format!(
            "given {} time(s); the answer was held {held_for} ms after `now`; {left_at_now} ms were left at `now`; the cluster closed the call early: {}",
            result["given"], call["client_gone"]
        ),
    );
    let entries = after.entries(value).len();
    let change = after.revision - before.revision;
    let text = format!(
        "the answer left the website {after_before} ms after `before`; answered {}; {entries} history entries with its value; revision +{change}; the app's env is {env}",
        refusal_text(result)
    );
    let want = if left_ms < HELD_MS {
        let newer = format!("\"{}\"", newer.unwrap_or("-"));
        missing.is_empty() && is_late(result) && entries == 0 && change == 1 && env.contains(&newer)
    } else {
        missing.is_empty() && result["status"] == 200 && entries == 1 && change == 1 && env.contains(&format!("\"{value}\""))
    };
    let what = if left_ms < HELD_MS {
        "answered 503 with the reason, nothing committed, the newer deploy stays"
    } else {
        "carried out"
    };
    report.obs(&format!("{name}: {left_ms} ms left, answer held 20 s: {what}"), want, text);
}

async fn start_cluster(seed: u64) -> Cluster {
    let mut cluster = Cluster::new(100 + seed as u8).await;
    cluster.tweak = Some(tweak);
    for _ in 0..3 {
        cluster.add_node(NodeOpts::default()).await;
    }
    cluster.start(0).await;
    let initialised = init(
        cluster.nodes[0].node.as_ref().unwrap(),
        InitOptions {
            name: format!("vlink006-{seed}"),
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
        let i = leader(&cluster)?;
        let raft = cluster.nodes[i].node.as_ref()?.cluster.as_ref()?.raft.as_ref()?;
        (raft.membership().voters.len() == 3).then_some(())
    })
    .await;
    cluster
}

fn free_port() -> u16 {
    std::net::TcpListener::bind("127.0.0.1:0")
        .expect("bind")
        .local_addr()
        .expect("addr")
        .port()
}

fn answer_body(result: &Value) -> Value {
    serde_json::from_str(result["body"].as_str().unwrap_or("")).unwrap_or(Value::Null)
}

/// The status, code and message of an answer that is an error.
fn refusal_text(result: &Value) -> String {
    let body = answer_body(result);
    format!(
        "{} {} {}",
        result["status"],
        body["error"]["code"].as_str().unwrap_or("-"),
        body["error"]["message"].as_str().unwrap_or("-")
    )
}

/// Whether `result` is the refusal of a request whose time has passed, or may have passed.
fn is_late(result: &Value) -> bool {
    let body = answer_body(result);
    let message = body["error"]["message"].as_str().unwrap_or("");
    result["status"] == 503
        && body["error"]["code"] == "unavailable"
        && message.contains("`before`")
        && (message.contains("had passed") || message.contains("may have passed"))
        && message.contains("not carried out")
}

fn shuffle<T>(items: &mut [T], rng: &mut Rng) {
    for i in (1..items.len()).rev() {
        items.swap(i, rng.below(i as u64 + 1) as usize);
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn vlink006_seed() {
    let seed: u64 = var("SEED").parse().expect("SEED");
    let smoke = std::env::var("SMOKE").is_ok();
    let out = PathBuf::from(var("OUT")).join(format!("seed-{seed}"));
    let shared = var("SHARED");
    let here = var("HERE");
    std::fs::create_dir_all(&out).unwrap();
    let mode = if seed <= 5 { "at_once" } else { "hold" };
    let extra_probes = seed == 1 && std::env::var("BESIDE").as_deref() != Ok("0");
    let (deploys, runs) = if smoke { (28, 12) } else { (140, 60) };
    let mut report = Report {
        seed,
        started: Instant::now(),
        observed: Vec::new(),
        false_count: 0,
    };
    let mut rng = Rng::new(seed);
    report.say(&format!("start: website mode {mode}, smoke {smoke}"));

    // The website, in a directory of this seed. Its secrets are removed with the directory by run.sh.
    let pki = out.join("secret-pki");
    assert_eq!(PathBuf::from(var("VLINK006_CA")), pki.join("ca.crt"), "VLINK006_CA");
    let ok = std::process::Command::new("python3")
        .args(["-I", "-B", &format!("{shared}/website.py"), "pki"])
        .arg(&pki)
        .status()
        .expect("python3");
    assert!(ok.success(), "pki");
    let (port, control) = (free_port(), free_port());
    let site_dir = out.join("secret-web");
    let child = std::process::Command::new("python3")
        .args(["-I", "-B", &format!("{here}/site06.py")])
        .arg(&site_dir)
        .arg(&pki)
        .arg(format!("https://127.0.0.1:{port}/link"))
        .arg(format!("127.0.0.1:{port}"))
        .arg(format!("127.0.0.1:{control}"))
        .arg(mode)
        .env("VLINK006_SHARED", &shared)
        .spawn()
        .expect("website");
    let _child = Child(child);
    let web = Web {
        control: format!("127.0.0.1:{control}").parse().unwrap(),
    };
    wait_until(LONG, "the website answers", || async {
        web.try_op(&json!({"op": "state"})).await.ok()
    })
    .await;

    let mut cluster = start_cluster(seed).await;
    let admins: Vec<Admin> = (0..3).map(|i| cluster.admin_of(i)).collect();

    let token = web.op(json!({"op": "token", "label": LABEL})).await;
    let link = direct(&admins[..1], "POST", "/v3/links", Some(json!({"token": token}))).await;
    let link_id = link["id"].as_str().expect("link id").to_string();
    wait_until(LONG, "the link is connected", || async {
        let links = admins[0].get("/v3/links").await.ok()?;
        (links["items"][0]["state"] == "connected").then_some(())
    })
    .await;
    report.say(&format!("linked: {link_id}"));

    // The declarations the writes change.
    let mut resources: Vec<Value> = (0..APPS).map(|a| app_resource(&app_id(a), "init")).collect();
    resources.extend((0..runs).map(|j| {
        json!({"kind": "job", "spec": {"id": job_id(j), "image": "busybox", "command": ["true"]}})
    }));
    for part in resources.chunks(20) {
        direct(&admins[..1], "POST", "/v3/deploy", Some(json!({"resources": part}))).await;
    }
    let base = Snapshot::take(&admins).await;
    assert_eq!(base.history.len(), APPS, "one history entry per app at the start");
    assert_eq!(base.run_count(), 0, "no run at the start");

    // The owner cancels each run as soon as it exists (directly, not through the link): the job may
    // then run again, so a request carried out twice would show as a second run.
    let stop_cancel = Arc::new(AtomicBool::new(false));
    let cancelled = Arc::new(AtomicUsize::new(0));
    let canceller = {
        let (admins, stop, cancelled) = (admins.clone(), stop_cancel.clone(), cancelled.clone());
        tokio::spawn(async move {
            while !stop.load(Ordering::SeqCst) {
                for admin in &admins {
                    let Ok(page) = admin.get("/v3/runs?limit=1000").await else {
                        continue;
                    };
                    for run in page["items"].as_array().cloned().unwrap_or_default() {
                        let state = run["state"].as_str().unwrap_or("");
                        if matches!(state, "pending" | "running") {
                            let path = format!("/v3/runs/{}:cancel", run["id"].as_str().unwrap());
                            if admin.call("POST", &path, None, &[]).await.is_ok() {
                                cancelled.fetch_add(1, Ordering::SeqCst);
                            }
                        }
                    }
                    break;
                }
                tokio::time::sleep(Duration::from_millis(200)).await;
            }
        })
    };

    // ───────── the writes ─────────
    let mut order: Vec<bool> = (0..deploys + runs).map(|i| i < deploys).collect();
    shuffle(&mut order, &mut rng);
    let first_deploy = order.iter().position(|d| *d).unwrap();
    order.swap(0, first_deploy);
    let (mut d, mut r) = (0, 0);
    let writes: Vec<Kind> = order
        .iter()
        .map(|deploy| {
            if *deploy {
                let k = Kind::Deploy {
                    app: app_id(d % APPS),
                    value: format!("s{seed}-d{d}"),
                };
                d += 1;
                k
            } else {
                let k = Kind::Run { job: job_id(r) };
                r += 1;
                k
            }
        })
        .collect();
    let waves = writes.len() / WAVE;
    let stop_wave = if smoke { 3 } else { 10 + rng.below(20) as usize };
    let during = seed % 2 == 0;
    let mut cut_waves: Vec<usize> = (1..waves).filter(|w| *w != stop_wave).collect();
    shuffle(&mut cut_waves, &mut rng);
    let mut kinds: Vec<&str> = CUTS
        .iter()
        .flat_map(|(k, n)| std::iter::repeat_n(*k, *n))
        .collect();
    shuffle(&mut kinds, &mut rng);
    if smoke {
        kinds = vec!["drop_requests", "drop_answers", "lose_ack", "half_response"];
    }
    let cuts: BTreeMap<usize, &str> = cut_waves.into_iter().zip(kinds).collect();
    report.say(&format!(
        "plan: {} writes in {waves} waves; leader stop in wave {stop_wave} ({}); cuts {cuts:?}",
        writes.len(),
        if during { "as the requests are handed out" } else { "after the commit, before the answer" },
    ));

    let mut ids: Vec<String> = Vec::new();
    let mut first_queued = None;
    let mut held_back = 0;
    let mut unplanned_leader_changes = Vec::new();
    let mut last_leader = leader(&cluster);
    for w in 0..waves {
        let now_leader = leader(&cluster);
        if now_leader != last_leader {
            unplanned_leader_changes.push(json!({"before_wave": w, "from": last_leader, "to": now_leader, "load": load()}));
            report.say(&format!("leader change nobody caused: {last_leader:?} -> {now_leader:?}"));
        }
        let wave: Vec<&Kind> = writes[w * WAVE..(w + 1) * WAVE].iter().collect();
        let items: Vec<Value> = wave
            .iter()
            .enumerate()
            .map(|(n, kind)| {
                let left = if w == 0 && n == 0 { FIRST_LEFT_MS } else { WRITE_LEFT_MS };
                match kind {
                    Kind::Deploy { app, value } => deploy_item(app, value, left),
                    Kind::Run { job } => json!({"method": "POST", "path": format!("/v3/jobs/{job}/runs"), "left_ms": left}),
                }
            })
            .collect();
        let cut = cuts.get(&w).copied();
        if let Some(kind) = cut {
            web.arm(kind, 1, None).await;
        }
        let before_hits = web.hits().await;
        if w == stop_wave {
            // No answer of this wave reaches the website while the old leader is there.
            web.arm("drop_answers", 100_000, None).await;
        }
        let wave_ids = web.queue_many(&items).await;
        if w == 0 {
            first_queued = Some(Instant::now());
        }
        let mut stopped = None;
        if w == stop_wave {
            if during {
                loop {
                    let all = web.results().await;
                    if wave_ids.iter().any(|id| all[id]["given"].as_u64().unwrap_or(0) > 0) {
                        break;
                    }
                    tokio::time::sleep(Duration::from_millis(5)).await;
                }
                tokio::time::sleep(Duration::from_millis(rng.below(30))).await;
            } else {
                let start = Instant::now();
                loop {
                    let snap = Snapshot::take(&admins).await;
                    let committed = wave
                        .iter()
                        .filter(|k| match k {
                            Kind::Deploy { value, .. } => !snap.entries(value).is_empty(),
                            Kind::Run { job } => snap.runs.contains_key(job),
                        })
                        .count();
                    let lost = web.hits().await.get("drop_answers").copied().unwrap_or(0)
                        > before_hits.get("drop_answers").copied().unwrap_or(0);
                    if committed == WAVE && lost {
                        break;
                    }
                    assert!(start.elapsed() < LONG, "the wave was not committed: {committed}/{WAVE}, lost {lost}");
                    tokio::time::sleep(Duration::from_millis(20)).await;
                }
            }
            let snap = Snapshot::take(&admins).await;
            let committed = wave
                .iter()
                .filter(|k| match k {
                    Kind::Deploy { value, .. } => !snap.entries(value).is_empty(),
                    Kind::Run { job } => snap.runs.contains_key(job),
                })
                .count();
            let victim = leader(&cluster).expect("a leader to stop");
            report.say(&format!("stopping the leader, node {victim}: {committed}/{WAVE} of its wave committed"));
            cluster.kill(victim).await;
            let dropped = web.hits().await.get("drop_answers").copied().unwrap_or(0)
                - before_hits.get("drop_answers").copied().unwrap_or(0);
            held_back = dropped;
            web.op(json!({"op": "disarm"})).await;
            let all = web.results().await;
            let answered = wave_ids.iter().filter(|id| all[*id]["answered"] == true).count();
            report.say(&format!(
                "the leader is stopped; {dropped} calls with answers were held back, {answered}/{WAVE} of its wave answered"
            ));
            report.obs(
                "harness: no answer of the stop wave before the leader was down",
                answered == 0,
                format!("{answered} of the wave's {WAVE} requests had an answer when the leader was down"),
            );
            stopped = Some(victim);
        }
        let missing = web.wait_answers(&wave_ids, 1, WAIT_ANSWERS).await;
        if !missing.is_empty() {
            report.obs("answered", false, format!("wave {w} (cut {cut:?}): {} without an answer after 180 s", missing.len()));
        }
        if cut == Some("lose_ack") {
            // The cluster brings the answers of the unacknowledged call again; wait for that, so
            // that they are not in the call the next cut hits.
            let lost = web.last_hit("lose_ack").await;
            let missing = web.wait_answers(&lost, 2, WAIT_ANSWERS).await;
            if lost.is_empty() || !missing.is_empty() {
                report.obs("answered", false, format!("wave {w}: {} of {} unacknowledged answers not brought again", missing.len(), lost.len()));
            }
        }
        if let Some(kind) = cut {
            let hit = web.hits().await.get(kind).copied().unwrap_or(0) - before_hits.get(kind).copied().unwrap_or(0);
            if hit != 1 {
                report.obs("cut-hit", false, format!("wave {w}: {kind} hit {hit} times"));
            }
        }
        ids.extend(wave_ids);
        if let Some(victim) = stopped {
            let new = leader(&cluster);
            report.say(&format!("leader after the stop: {new:?}"));
            report.obs("harness: another node leads after the stop", new.is_some() && new != Some(victim), format!("stopped node {victim}, leader now {new:?}"));
            cluster.start(victim).await;
            wait_serving_v3(&cluster, victim, true).await;
        }
        last_leader = leader(&cluster);
        if w % 10 == 9 {
            report.say(&format!("waves done: {}", w + 1));
        }
    }

    // ───────── exactly one change, and every answer matches it ─────────
    // Every run is cancelled before the counts, so that a later repeat could start another one.
    wait_until(LONG, "no run is pending", || async {
        let page = admins[0].get("/v3/runs?state=pending&limit=1000").await.ok()?;
        page["items"].as_array()?.is_empty().then_some(())
    })
    .await;
    let one = Snapshot::take(&admins).await;
    let results = web.results().await;
    let count = |report: &mut Report, snap: &Snapshot, phase: &str| {
        let mut zero = Vec::new();
        let mut more = Vec::new();
        for (kind, id) in writes.iter().zip(&ids) {
            let n = match kind {
                Kind::Deploy { value, .. } => snap.entries(value).len(),
                Kind::Run { job } => snap.runs.get(job).map_or(0, Vec::len),
            };
            if n == 0 {
                zero.push(id.clone());
            }
            if n > 1 {
                more.push(format!(
                    "{id}: {}",
                    match kind {
                        Kind::Deploy { value, .. } => format!("deploy {value} in revisions {:?}", snap.entries(value)),
                        Kind::Run { job } => format!("job {job} has runs {:?}", snap.runs[job]),
                    }
                ));
            }
        }
        report.obs(
            &format!("{phase}: each request made exactly one change"),
            zero.is_empty() && more.is_empty(),
            format!(
                "{} requests; {} made no change {:?}; {} made more than one {:?}",
                ids.len(),
                zero.len(),
                zero.iter().take(5).collect::<Vec<_>>(),
                more.len(),
                more.iter().take(5).collect::<Vec<_>>()
            ),
        );
        let new_entries = snap.history.len() - base.history.len();
        let delta = snap.revision - base.revision;
        report.obs(
            &format!("{phase}: totals"),
            new_entries == deploys && delta == deploys as u64 && snap.run_count() == runs,
            format!("new history entries {new_entries} and cluster revision +{delta} for {deploys} deploys; {} runs for {runs} run requests", snap.run_count()),
        );
    };
    count(&mut report, &one, "writes");
    let match_answers = |report: &mut Report, snap: &Snapshot, results: &BTreeMap<String, Value>, phase: &str| {
        let mut wrong = Vec::new();
        for (kind, id) in writes.iter().zip(&ids) {
            let result = &results[id];
            let body = answer_body(result);
            let fits = match kind {
                Kind::Deploy { app, value } => {
                    result["status"] == 200
                        && body["resource_id"] == format!("app/{app}")
                        && snap.entries(value).iter().any(|(a, rev)| *a == app.as_str() && body["revision"] == *rev)
                }
                Kind::Run { job } => {
                    result["status"] == 201
                        && snap.runs.get(job).is_some_and(|all| all.iter().any(|run| body["id"] == run.as_str()))
                }
            };
            if !fits {
                wrong.push(format!("{id}: {} {}", result["status"], result["body"].as_str().unwrap_or("").chars().take(200).collect::<String>()));
            }
        }
        report.obs(
            &format!("{phase}: every answer matches its change"),
            wrong.is_empty(),
            format!("{} of {} do not {:?}", wrong.len(), ids.len(), wrong.iter().take(5).collect::<Vec<_>>()),
        );
    };
    match_answers(&mut report, &one, &results, "writes");

    // ───────── given again: the first result ─────────
    let first_age = first_queued.unwrap().elapsed();
    let need_age = Duration::from_millis(FIRST_LEFT_MS as u64 + 5_000);
    if first_age < need_age {
        tokio::time::sleep(need_age - first_age).await;
    }
    let want: BTreeMap<String, u64> = ids
        .iter()
        .map(|id| (id.clone(), results[id]["count"].as_u64().unwrap_or(0) + 1))
        .collect();
    let mut missing = ids.clone();
    let mut rounds = 0;
    while !missing.is_empty() && rounds < 2 {
        rounds += 1;
        for id in &missing {
            web.op(json!({"op": "again", "id": id})).await;
        }
        let start = Instant::now();
        loop {
            let all = web.results().await;
            missing.retain(|id| all[id]["count"].as_u64().unwrap_or(0) < want[id]);
            if missing.is_empty() || start.elapsed() > Duration::from_secs(60) {
                break;
            }
            tokio::time::sleep(Duration::from_millis(200)).await;
        }
        report.say(&format!("given again, round {rounds}: {} without a second answer", missing.len()));
    }
    report.obs("again: every request answered again", missing.is_empty(), format!("{} without after {rounds} rounds", missing.len()));
    // Let anything still under way end before the counts.
    tokio::time::sleep(Duration::from_secs(3)).await;
    let two = Snapshot::take(&admins).await;
    let results_again = web.results().await;
    count(&mut report, &two, "again");
    let differs: Vec<&String> = ids.iter().filter(|id| results_again[*id]["differs"] == true).collect();
    report.obs(
        "again: the repeat returns the first result",
        differs.is_empty(),
        format!("{} of {} differ from the first recorded answer {:?}", differs.len(), ids.len(), differs.iter().take(5).collect::<Vec<_>>()),
    );
    report.obs(
        "again: a carried out request whose time has passed gets its first result",
        results_again[&ids[0]]["differs"] == false && results_again[&ids[0]]["status"] == 200
            && results_again[&ids[0]]["count"].as_u64() >= Some(2),
        format!("first write, `before` passed: status {} count {}", results_again[&ids[0]]["status"], results_again[&ids[0]]["count"]),
    );
    // Every copy of an answer that reached the website, also in the calls it then cut.
    let calls = web.op(json!({"op": "calls"})).await;
    let mut copies: BTreeMap<String, Vec<(u64, String)>> = BTreeMap::new();
    for call in calls.as_array().expect("calls") {
        for answer in call["answers"].as_array().cloned().unwrap_or_default() {
            copies
                .entry(answer["id"].as_str().unwrap_or("").to_string())
                .or_default()
                .push((answer["status"].as_u64().unwrap_or(0), answer["body_sha256"].as_str().unwrap_or("").to_string()));
        }
    }
    let unequal: Vec<&String> = ids
        .iter()
        .filter(|id| copies.get(*id).map_or(0, |c| c.iter().collect::<BTreeSet<_>>().len()) != 1)
        .collect();
    let sent: usize = ids.iter().map(|id| copies.get(id).map_or(0, Vec::len)).sum();
    report.obs(
        "again: all copies of an answer are one",
        unequal.is_empty(),
        format!("{sent} copies of {} answers, the lost ones included; {} requests with unequal copies {:?}", ids.len(), unequal.len(), unequal.iter().take(5).collect::<Vec<_>>()),
    );

    // ───────── time passed ─────────
    let mut refusals: BTreeMap<&str, Vec<String>> = BTreeMap::new();
    for (offset, name) in [(0, "late"), (BEHIND_MS, "behind")] {
        web.op(json!({"op": "set", "clock_offset_ms": offset})).await;
        let items: Vec<Value> = (0..EXPIRED)
            .map(|n| deploy_item(&app_id(n % APPS), &format!("s{seed}-{name}{n}"), EXPIRED_LEFT_MS))
            .collect();
        let before = Snapshot::take(&admins).await;
        let late_ids = web.queue_many(&items).await;
        let missing = web.wait_answers(&late_ids, 1, WAIT_ANSWERS).await;
        let all = web.results().await;
        let refused = late_ids.iter().filter(|id| is_late(&all[*id])).count();
        let texts: Vec<String> = late_ids.iter().map(|id| refusal_text(&all[id])).collect();
        let mut distinct: BTreeMap<&str, usize> = BTreeMap::new();
        for text in &texts {
            *distinct.entry(text.as_str()).or_insert(0) += 1;
        }
        for (text, n) in &distinct {
            report.say(&format!("TEXT {name}: {n} of {EXPIRED}: {text}"));
        }
        drop(distinct);
        refusals.insert(name, texts);
        let after = Snapshot::take(&admins).await;
        let committed = (0..EXPIRED).filter(|n| !after.entries(&format!("s{seed}-{name}{n}")).is_empty()).count();
        report.obs(
            &format!("{name}: 20 deploys whose time has passed are answered 503 with the reason"),
            refused == EXPIRED,
            format!("website clock ahead by {offset} ms: {refused}/{EXPIRED} refused, {} unanswered; first answer: {} {}", missing.len(), all[&late_ids[0]]["status"], all[&late_ids[0]]["body"].as_str().unwrap_or("")),
        );
        report.obs(
            &format!("{name}: none is committed"),
            committed == 0 && after.revision == before.revision && after.history.len() == before.history.len(),
            format!("{committed} committed; revision {} -> {}; history entries {} -> {}", before.revision, after.revision, before.history.len(), after.history.len()),
        );
    }
    let live_value = format!("s{seed}-live");
    let before = Snapshot::take(&admins).await;
    let live = web.queue_many(&[deploy_item(&app_id(0), &live_value, LIVE_LEFT_MS)]).await;
    web.wait_answers(&live, 1, WAIT_ANSWERS).await;
    let all = web.results().await;
    let after = Snapshot::take(&admins).await;
    report.obs(
        "behind: a deploy with 30 s left is carried out",
        all[&live[0]]["status"] == 200 && after.entries(&live_value).len() == 1 && after.revision == before.revision + 1,
        format!("status {}; {} history entries; revision {} -> {}", all[&live[0]]["status"], after.entries(&live_value).len(), before.revision, after.revision),
    );
    web.op(json!({"op": "set", "clock_offset_ms": 0})).await;

    // ───────── seed 1 only, beside the pass criteria: a waiting deploy, and answers held up ─────────
    if extra_probes {
        // Away: the website is stopped, so the old deploy waits there.
        web.op(json!({"op": "stop"})).await;
        let waited = web.queue_many(&[deploy_item(&app_id(0), "w-old", 5_000)]).await;
        direct(&admins, "POST", "/v3/deploy", Some(json!({"resources": [app_resource(&app_id(0), "w-new")]}))).await;
        tokio::time::sleep(Duration::from_secs(10)).await;
        web.op(json!({"op": "start"})).await;
        let missing = web.wait_answers(&waited, 1, WAIT_ANSWERS).await;
        let all = web.results().await;
        let env = env_of(&admins, &app_id(0)).await;
        report.obs(
            "beside (away): a deploy that waited while the cluster was away does not undo a newer one",
            missing.is_empty() && is_late(&all[&waited[0]]) && env.contains("\"w-new\""),
            format!("old deploy answered {}; the app's env is {env}", refusal_text(&all[&waited[0]])),
        );

        held_up(&mut report, &web, &admins, "beside (a)", &app_id(1), "a-old", 5_000, Some("a-new"), None).await;
        held_up(&mut report, &web, &admins, "beside (b)", &app_id(2), "b-live", 30_000, None, None).await;

        // (c): the same as (a), in the answer to the first call of a new leader.
        web.op(json!({"op": "gate_close"})).await;
        let victim = leader(&cluster).expect("a leader to stop");
        let stop_from = web.op(json!({"op": "mark"})).await["mono_ms"].as_f64().expect("mono");
        cluster.kill(victim).await;
        let stopped_at = web.op(json!({"op": "mark"})).await["mono_ms"].as_f64().expect("mono");
        let start = Instant::now();
        loop {
            let waiting = web.op(json!({"op": "gate_waiting"})).await;
            if waiting.as_array().expect("waiting").iter().any(|m| m.as_f64().is_some_and(|m| m >= stopped_at)) {
                break;
            }
            assert!(start.elapsed() < LONG, "no call of a new leader");
            tokio::time::sleep(Duration::from_millis(5)).await;
        }
        let new = leader(&cluster);
        report.say(&format!("beside (c): stopped node {victim} in {:.0} ms; a call of a new leader waits at the website; leader {new:?}", stopped_at - stop_from));
        held_up(&mut report, &web, &admins, "beside (c)", &app_id(3), "c-old", 5_000, Some("c-new"), Some(stopped_at)).await;
        let calls = web.op(json!({"op": "calls"})).await;
        let calls = calls.as_array().expect("calls");
        let held = calls
            .iter()
            .rev()
            .find(|c| c["late_ms"].is_number())
            .cloned()
            .unwrap_or(Value::Null);
        // Calls that reached the website after the old leader was gone and before the held one.
        let between = calls
            .iter()
            .filter(|c| {
                c["mono_ms"].as_f64().is_some_and(|m| m >= stopped_at)
                    && c["seq"].as_u64() < held["seq"].as_u64()
            })
            .count();
        let dropped_late = calls
            .iter()
            .filter(|c| {
                c["fault"].as_array().is_some_and(|f| f.iter().any(|f| f == "gate_dropped"))
                    && c["mono_ms"].as_f64().is_some_and(|m| m >= stop_from)
            })
            .count();
        report.obs(
            "harness (c): the held answer went to the first call of a new leader",
            new.is_some()
                && new != Some(victim)
                && between == 0
                && stopped_at - stop_from < 1_000.0
                && held["mono_ms"].as_f64().is_some_and(|m| m >= stopped_at)
                && held["wait"] == 0
                && held["running"].as_array().is_some_and(Vec::is_empty),
            format!(
                "stopped node {victim}, leader {new:?}; the stop took {:.0} ms (an election takes 1000 ms or more); calls between the stop and the held one: {between}; calls of the stop's time dropped at the gate: {dropped_late}; the held call: wait {}, running {}, at the gate {} ms",
                stopped_at - stop_from, held["wait"], held["running"], held["gate_ms"]
            ),
        );
        cluster.start(victim).await;
        wait_serving_v3(&cluster, victim, true).await;
    }

    // ───────── the cuts and the rest ─────────
    let hits = web.hits().await;
    let planned: BTreeMap<&str, usize> = if smoke {
        cuts.values().map(|k| (*k, 1)).collect()
    } else {
        CUTS.into_iter().collect()
    };
    let got = |k: &str| hits.get(k).copied().unwrap_or(0);
    let before_requests = got("drop_requests");
    let between = got("drop_answers") - held_back + got("lose_ack");
    let middle = got("half_response");
    report.obs(
        "cuts: 20 connections cut, each point at least once, and the leader stopped once",
        planned.iter().all(|(k, n)| got(k) - if *k == "drop_answers" { held_back } else { 0 } == *n) && before_requests > 0 && between > 0 && middle > 0,
        format!("before the cluster got the requests {before_requests}; between commit and answer {between}; in the middle of the answer {middle}; held back around the stop {held_back}; all hits {hits:?}"),
    );
    let state = web.op(json!({"op": "state"})).await;
    report.obs("website: no violation", state["violations"].as_array().is_some_and(Vec::is_empty), state["violations"].to_string());
    let links = direct(&admins, "GET", "/v3/links", None).await;
    report.say(&format!("link at the end: {}", links["items"][0]));

    stop_cancel.store(true, Ordering::SeqCst);
    let _ = canceller.await;
    let calls = web.op(json!({"op": "calls"})).await;
    let mut log = String::new();
    for call in calls.as_array().unwrap() {
        log.push_str(&call.to_string());
        log.push('\n');
    }
    std::fs::write(out.join("calls.jsonl"), log).unwrap();
    let summary = json!({
        "seed": seed, "smoke": smoke, "mode": mode,
        "leader_stop": {"wave": stop_wave, "timing": if during { "as handed out" } else { "after commit" }, "held_back": held_back},
        "writes": {"deploys": deploys, "runs": runs}, "hits": hits, "runs_cancelled": cancelled.load(Ordering::SeqCst),
        "calls": calls.as_array().unwrap().len(), "unplanned_leader_changes": unplanned_leader_changes,
        "seconds": report.started.elapsed().as_secs_f64(), "false": report.false_count, "observed": report.observed,
        "refusals": refusals,
    });
    std::fs::write(out.join("summary.json"), serde_json::to_string_pretty(&summary).unwrap()).unwrap();
    report.say(&format!("end: {} observations false", report.false_count));
    cluster.shutdown_all().await;
    assert_eq!(report.false_count, 0, "seed {seed}: observations were false");
}
