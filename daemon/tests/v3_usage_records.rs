//! VUSE-001 (docs/testing/1.2.3/daemon/rubrics/usage_webhook.csv): usage records carry exact
//! usage and every label. The parts the record observes in the in-process cluster; its repeat of
//! the first scenario on three Docker machines is another package.
//!
//! The cluster has three controllers (three Raft voters, size 0, so they hold no pods) and three
//! workers (16, 16 and 8 cores). The runtime, network and proxy are the harness's fakes
//! (`support/fakes.rs`). A `UsageWebhook` with `every` 10 s posts to an HTTPS receiver in this
//! process (`support/usage_receiver.rs`) that answers `200`; the real clock runs.
//!
//! Two tests, one cluster each:
//!
//! - `records_carry_exact_usage_and_every_label`: an app of 3 pods (reserved CPU 0.5, reserved
//!   memory 256Mi, labels `account=a` and `env=prod`, readiness delayed by 15 s), an app that stays
//!   pending, a job run of 20 s with reserved CPU 1, an app with a local volume of 10Gi that is
//!   stopped for more than 60 s, an app deployed before the webhook, a relabel of the 3-pod app to
//!   `account=b` while it runs, and the three workers' own records. After the last record
//!   arrives, every sentence of the record's pass criteria that this cluster can show is
//!   checked, then every body is given to `webhook.verify_usage` of the Python SDK.
//! - `no_usage_rows_without_a_webhook`: a cluster that never has a `UsageWebhook` runs pods for
//!   60 s and its three controllers' `usage_days` stays empty; `JobRun.usage` still reports its
//!   totals. Control: deploying a `UsageWebhook` then fills `usage_days`.
//!
//! Both keep going after a false observation and fail at the end with every observation that was
//! false, so one failure does not hide the sentences after it. Each observation is printed as a
//! line starting `OBS`, `OK` or `FAIL`.

#![cfg(feature = "integration-faults")]

#[path = "support/v2_connections_webhooks.rs"]
mod cw;
#[path = "support/v2_machines.rs"]
mod mach;
mod support;
#[path = "support/usage_receiver.rs"]
mod ur;

use mach::Spec;
use nabedra_container_apps::{
    NodeConfig,
    cluster::{InitOptions, init, keys},
    types::{FactsReport, now_ms},
};
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};
use std::time::{Duration, Instant};
use support::v3::{invite_v3, wait_serving_v3};
use support::{Admin, Cluster, FakeHealth, LONG, NodeOpts, SHORT, db, wait_until};

const MIB: u64 = 1 << 20;
const GIB: u64 = 1 << 30;
const SECRET: &str = "vuse-001-signing-key-value";
const EVERY_MS: i64 = 10_000;

/// At most two of these clusters at once on a shared machine.
static CLUSTERS: tokio::sync::Semaphore = tokio::sync::Semaphore::const_new(2);

// ───────────────────────────────────────── the cluster ─────────────────────────────────────────

/// With a `UsageWebhook`: the daemons trust the receiver's certificate and may send to loopback;
/// machines have no allocatable room until their size is injected.
fn with_webhook(cfg: &mut NodeConfig) {
    cfg.reserve = mach::hidden();
    cw::hooks(cfg);
}

/// Without one: workers settle every 2 s (the default is 5 min), so that rows would be there were
/// they kept.
fn without_webhook(cfg: &mut NodeConfig) {
    cfg.reserve = mach::hidden();
    cw::hooks(cfg);
    cfg.usage_settle = Duration::from_secs(2);
}

/// Machine sizes: the three controllers hold no pods, the workers differ in size.
fn sizes() -> [Spec; 6] {
    [
        Spec::exact(0., 0, 0),
        Spec::exact(0., 0, 0),
        Spec::exact(0., 0, 0),
        Spec::exact(16., 32 * 1024, 200),
        Spec::exact(16., 24 * 1024, 200),
        Spec::exact(8., 16 * 1024, 200),
    ]
}

struct Fx {
    cluster: Cluster,
    _slot: tokio::sync::SemaphorePermit<'static>,
}

impl Fx {
    /// Three controllers (nodes 0 to 2, the Raft voters) and three workers (nodes 3 to 5) on the
    /// v3 start-up path, each sized by [`sizes`].
    async fn start(test_id: u8, tweak: fn(&mut NodeConfig)) -> Fx {
        let slot = CLUSTERS.acquire().await.expect("semaphore");
        let mut cluster = Cluster::new(test_id).await;
        cluster.tweak = Some(tweak);
        for _ in 0..6usize {
            cluster.add_node(NodeOpts::default()).await;
        }
        cluster.start(0).await;
        let initialised = init(
            cluster.nodes[0].node.as_ref().unwrap(),
            InitOptions {
                name: format!("usage-records-{test_id}"),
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
        for node in 1..6 {
            let role = if node < 3 { "controller" } else { "worker" };
            let token = invite_v3(&cluster, 0, role).await;
            cluster
                .try_join(node, 0, &token)
                .await
                .unwrap_or_else(|e| panic!("join node {node}: {e}"));
            cluster.kill(node).await;
            cluster.start(node).await;
            wait_serving_v3(&cluster, node, node < 3).await;
        }
        wait_until(LONG, "three voting controllers", || async {
            let leader = cluster.nodes.iter().find_map(|node| {
                let raft = node.node.as_ref()?.cluster.as_ref()?.raft.as_ref()?;
                raft.leader()?.is_self.then_some(raft)
            })?;
            (leader.membership().voters.len() == 3).then_some(())
        })
        .await;
        let fx = Fx {
            cluster,
            _slot: slot,
        };
        let specs = sizes();
        for (n, spec) in specs.iter().enumerate() {
            fx.inject(n, spec).await;
        }
        for (n, spec) in specs.iter().enumerate() {
            fx.wait_applied(n, spec).await;
        }
        fx
    }

    /// Makes node `n` report exactly `spec` (the way `v3_placement.rs` sizes its machines).
    async fn inject(&self, n: usize, spec: &Spec) {
        wait_until(SHORT, &format!("node {n} measured its facts"), || async {
            let raw = self.cluster.nodes[n]
                .node
                .as_ref()?
                .local
                .get(keys::FACTS)
                .ok()??;
            serde_json::from_slice::<FactsReport>(&raw).ok().map(|_| ())
        })
        .await;
        let raw = serde_json::to_vec(&spec.report()).unwrap();
        self.cluster.nodes[n]
            .node
            .as_ref()
            .expect("node is up")
            .local
            .put(keys::FACTS, &raw)
            .expect("write facts");
    }

    async fn wait_applied(&self, n: usize, spec: &Spec) {
        let path = format!("/v3/machines/{}", self.cluster.nodes[n].id());
        let expected = (spec.cpu_milli as i64, spec.memory as i64, spec.disk as i64);
        wait_until(LONG, &format!("node {n} shows its size"), || async {
            let machine = self.api().await.get(&path).await.ok()?;
            let r = mach::four(&machine["resources"]);
            (r[0] == expected && r[1] == expected).then_some(())
        })
        .await;
    }

    fn leader_index(&self) -> Option<usize> {
        self.cluster.nodes.iter().find_map(|node| {
            let raft = node.node.as_ref()?.cluster.as_ref()?.raft.as_ref()?;
            raft.leader()?.is_self.then_some(node.idx)
        })
    }

    async fn leader(&self) -> usize {
        wait_until(LONG, "a leader", || async { self.leader_index() }).await
    }

    /// The admin API (Unix socket, local admin) of the current leader.
    async fn api(&self) -> Admin {
        self.cluster.admin_of(self.leader().await)
    }

    async fn deploy(&self, resources: Vec<Value>) -> Value {
        let shown = resources.clone();
        self.api()
            .await
            .post("/v3/deploy", json!({"resources": resources}))
            .await
            .unwrap_or_else(|e| panic!("deploy {shown:?} refused: {e}"))
    }

    async fn status(&self, app: &str) -> Option<Value> {
        self.api()
            .await
            .get(&format!("/v3/apps/{app}/status"))
            .await
            .ok()
    }

    async fn pods(&self, app: &str) -> Vec<Value> {
        self.api()
            .await
            .list_all(&format!("/v3/apps/{app}/pods"))
            .await
            .unwrap_or_default()
    }

    /// Running containers of the app (fake Docker), whatever machine they are on.
    fn running(&self, app: &str) -> usize {
        self.cluster.world.running_of(&format!("{app}/main/")).len()
    }

    /// Containers ever created for allocations of `app`.
    fn created(&self, app: &str) -> usize {
        let needle = format!("{app}/main/");
        self.cluster
            .world
            .containers()
            .iter()
            .filter(|c| c.alloc().is_some_and(|a| a.contains(&needle)))
            .count()
    }

    async fn events(&self, types: &str) -> Vec<Value> {
        self.api()
            .await
            .list_all(&format!("/v3/events?types={types}"))
            .await
            .unwrap_or_else(|e| panic!("GET /v3/events?types={types}: {e}"))
    }

    /// `COUNT(*)` of `usage_days` in the state database of node `idx`.
    fn usage_days(&self, idx: usize) -> i64 {
        let path = self.cluster.nodes[idx].cfg.state_db();
        let rows = db::rows(&path, "SELECT COUNT(*) FROM usage_days")
            .unwrap_or_else(|e| panic!("read usage_days of node {idx}: {e}"));
        rows[0][0].parse().expect("a count")
    }
}

// ───────────────────────────────────────── declarations ─────────────────────────────────────────

fn app(id: &str, scale: u32, port: Option<u16>, cpu: f64, mem: u64, labels: Value) -> Value {
    let mut spec = json!({
        "id": id, "image": {"ref": format!("fixtures/{id}:1")}, "port": port, "scale": scale,
        "reserved_cpu": cpu, "reserved_memory": mem, "max_cpu": cpu * 2.0, "max_memory": mem * 2,
        "labels": labels, "stop_timeout": 1_000,
    });
    if port.is_some() {
        spec["health"] = json!("/ready");
    }
    json!({"kind": "app", "spec": spec})
}

fn job(id: &str, labels: Value) -> Value {
    json!({"kind": "job", "spec": {
        "id": id, "image": {"ref": format!("fixtures/{id}:1")},
        "reserved_cpu": 1.0, "reserved_memory": 128 * MIB, "max_cpu": 1.0, "max_memory": GIB,
        "labels": labels,
    }})
}

fn usage_webhook(url: &str, every_ms: i64) -> Value {
    json!({"kind": "usage_webhook", "spec": {
        "url": url, "secret": {"secret": "usage-key"}, "every": every_ms, "split_by": "account",
    }})
}

async fn set_secret(admin: &Admin) {
    admin
        .put("/v3/secrets/usage-key", json!({"value": SECRET}))
        .await
        .unwrap_or_else(|e| panic!("set the usage secret: {e}"));
}

// ───────────────────────────────────────── observations ─────────────────────────────────────────

/// The observations of one test: each is printed, a false one is kept and fails the test at the
/// end.
#[derive(Default)]
struct Obs {
    fails: Vec<String>,
}

impl Obs {
    fn check(&mut self, ok: bool, what: impl Into<String>) {
        let what = what.into();
        println!("{} {what}", if ok { "OK  " } else { "FAIL" });
        if !ok {
            self.fails.push(what);
        }
    }

    fn finish(self) {
        assert!(
            self.fails.is_empty(),
            "VUSE-001: {} observation(s) were false:\n{}",
            self.fails.len(),
            self.fails.join("\n")
        );
    }
}

fn note(what: impl AsRef<str>) {
    println!("OBS  {}", what.as_ref());
}

fn at(ms: i64, base: i64) -> String {
    format!("{ms} (t0{:+} ms)", ms - base)
}

/// Timestamps of events of `ty` about app `app`.
fn event_ts(events: &[Value], ty: &str, app: &str) -> Vec<i64> {
    events
        .iter()
        .filter(|e| e["type"] == ty && e["data"]["app_id"] == app)
        .filter_map(|e| e["timestamp"].as_i64())
        .collect()
}

fn labels_of(pairs: &[(&str, &str)]) -> BTreeMap<String, String> {
    pairs
        .iter()
        .map(|(k, v)| (k.to_string(), v.to_string()))
        .collect()
}

/// The end of the newest seal the receiver has heard of (every record of a seal ends at the
/// seal's time).
fn latest_seal(rx: &ur::UsageReceiver) -> Option<i64> {
    ur::unique_batches(&rx.requests())
        .ok()?
        .iter()
        .flat_map(|b| &b.records)
        .map(|r| r.end)
        .max()
}

/// Waits until the clock stands `offset_ms` after a seal the receiver has heard of and the next
/// seal is still more than 2.5 s away; returns that seal's time. A change of labels, or a stop,
/// made then does not fall within 2 s before a seal.
async fn after_seal(rx: &ur::UsageReceiver, offset_ms: i64) -> i64 {
    let end = Instant::now() + Duration::from_secs(90);
    loop {
        assert!(Instant::now() < end, "no seal heard of within 90 s");
        if let Some(s) = latest_seal(rx) {
            let now = now_ms();
            if now >= s + offset_ms && now <= s + EVERY_MS - 2_500 {
                return s;
            }
            if now < s + offset_ms {
                tokio::time::sleep(Duration::from_millis((s + offset_ms - now) as u64 + 5)).await;
                continue;
            }
        }
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
}

const PYTHON: &str = r#"
import sys, json, os
sys.path.insert(0, sys.argv[1])
from nabedra_container_apps import webhook
from nabedra_container_apps.errors import AuthenticationError

out_dir, secret = sys.argv[2], sys.argv[3]
res = []
names = sorted(n[:-5] for n in os.listdir(out_dir) if n.endswith(".body"))
for n in names:
    body = open(os.path.join(out_dir, n + ".body"), "rb").read()
    sig = open(os.path.join(out_dir, n + ".sig")).read().strip()
    headers = {"X-NCA-Signature": sig, "Content-Type": "application/json"}
    row = {"n": n}
    try:
        batch = webhook.verify_usage(body, headers, secret=secret, max_skew="1h")
        wire = json.loads(body)
        row["verified"] = True
        row["id_matches"] = batch.id == wire["id"]
        row["records_match"] = len(batch.records) == len(wire["records"])
        row["type"] = type(batch).__name__
    except Exception as e:
        row["verified"] = False
        row["error"] = type(e).__name__ + ": " + str(e)
    mutated = bytearray(body)
    mutated[len(mutated) // 2] ^= 0x01
    try:
        webhook.verify_usage(bytes(mutated), headers, secret=secret, max_skew="1h")
        row["mutated"] = "no error"
    except AuthenticationError:
        row["mutated"] = "AuthenticationError"
    except Exception as e:
        row["mutated"] = type(e).__name__
    res.append(row)
print(json.dumps(res))
"#;

// ═══════════════════ the records of a cluster with a UsageWebhook ═══════════════════

/// VUSE-001, the in-process cluster of the pass criteria (see the module doc).
#[tokio::test(flavor = "multi_thread", worker_threads = 6)]
async fn records_carry_exact_usage_and_every_label() {
    let fx = Fx::start(253, with_webhook).await;
    let mut o = Obs::default();
    let rx = ur::UsageReceiver::start(cw::trusted_acceptor()).await;
    let world = fx.cluster.world.clone();
    let admin = fx.api().await;

    // The three workers: one machine label set, read back from the API.
    let workers: Vec<(usize, String)> = (3..6)
        .map(|i| (i, fx.cluster.nodes[i].id().to_string()))
        .collect();
    for (_, id) in &workers {
        admin
            .post(
                &format!("/v3/machines/{id}:label"),
                json!({"labels": {"capacity_type": "spot"}}),
            )
            .await
            .unwrap_or_else(|e| panic!("label machine {id}: {e}"));
    }
    let mut machine_labels = BTreeSet::new();
    let mut allocatable: BTreeMap<String, (i64, i64)> = BTreeMap::new();
    for (_, id) in &workers {
        let m = admin.get(&format!("/v3/machines/{id}")).await.unwrap();
        let l: BTreeMap<String, String> =
            serde_json::from_value(m["labels"].clone()).unwrap_or_default();
        machine_labels.insert(l);
        let a = mach::four(&m["resources"])[1];
        allocatable.insert(id.clone(), (a.0, a.1));
    }
    note(format!(
        "workers {workers:?}: machine labels {machine_labels:?}, allocatable (cpu milli, memory bytes) {allocatable:?}"
    ));
    assert_eq!(
        machine_labels.len(),
        1,
        "the three workers must carry the same machine labels"
    );
    let machine_labels = machine_labels.into_iter().next().unwrap();
    set_secret(&admin).await;

    // An app that runs before the webhook is deployed.
    fx.deploy(vec![app(
        "usage-early",
        1,
        None,
        0.25,
        64 * MIB,
        json!({"account": "e"}),
    )])
    .await;
    wait_until(LONG, "usage-early runs", || async {
        (fx.running("usage-early") == 1).then_some(())
    })
    .await;
    tokio::time::sleep(Duration::from_secs(3)).await;

    // The batch: the webhook, the 3-pod app (readiness delayed), a pod that stays pending, a job
    // and an app with a volume. They all commit in one entry, so one timestamp is the deploy.
    world.set_health(
        "usage-a/main/",
        FakeHealth {
            ready: false,
            live: true,
        },
    );
    world.exit_after("fixtures/usage-job", 0, Duration::from_secs(20));
    let before_deploy = now_ms();
    let deployed = fx
        .deploy(vec![
            usage_webhook(&rx.url, EVERY_MS),
            app(
                "usage-a",
                3,
                Some(8080),
                0.5,
                256 * MIB,
                json!({"account": "a", "env": "prod"}),
            ),
            app("usage-pend", 1, None, 64.0, GIB, json!({"account": "p"})),
            {
                let mut v = app("usage-vol", 1, None, 0.1, 64 * MIB, json!({"account": "v"}));
                v["spec"]["volumes"] = json!({"/data": {
                    "name": "disk", "type": "local", "size": "10Gi", "retain": true}});
                v
            },
            job("usage-job", json!({"account": "j", "team": "batch"})),
        ])
        .await;
    let after_deploy = now_ms();
    note(format!("the batch deploy answered {deployed}"));
    let created = fx.events("app.created").await;
    let created_ts: BTreeSet<i64> = ["usage-a", "usage-pend", "usage-vol"]
        .iter()
        .flat_map(|a| event_ts(&created, "app.created", a))
        .collect();
    let since = *created_ts.iter().next().expect("app.created events");
    let t0 = since;
    note(format!(
        "the deploy entry: app.created timestamps {created_ts:?} (before the call {}, after it {}); t0 = {since}",
        at(before_deploy, t0),
        at(after_deploy, t0)
    ));

    // The job run, right after the deploy.
    let run = admin
        .post("/v3/jobs/usage-job/runs", json!({}))
        .await
        .unwrap_or_else(|e| panic!("trigger usage-job: {e}"));
    let run_id = run["id"].as_str().expect("run id").to_string();
    note(format!("job run triggered: {run}"));

    // The 3 pods are placed; their readiness comes 15 s after the last placement.
    let lives = wait_until(LONG, "three pods of usage-a placed", || async {
        let l: Vec<_> = ur::pod_lives(&ur::pod_events(&admin).await)
            .into_iter()
            .filter(|l| l.app == "usage-a")
            .collect();
        (l.len() == 3).then_some(l)
    })
    .await;
    let placed_max = lives.iter().map(|l| l.placed).max().unwrap();
    let machines_used: BTreeSet<&str> = lives.iter().map(|l| l.machine.as_str()).collect();
    note(format!(
        "usage-a pods placed at {:?} (t0 offsets), on {} machine(s): {machines_used:?}",
        lives.iter().map(|l| l.placed - t0).collect::<Vec<_>>(),
        machines_used.len()
    ));
    let ready_at = placed_max + 15_000;
    let wait = (ready_at - now_ms()).max(0) as u64;
    tokio::time::sleep(Duration::from_millis(wait)).await;
    let before_ready = fx.status("usage-a").await.unwrap_or(Value::Null);
    o.check(
        before_ready["ready_pods"] == 0 && fx.running("usage-a") == 3,
        format!(
            "15 s after their placement the 3 pods run and none is ready (ready {}, pending {}, running containers {})",
            before_ready["ready_pods"],
            before_ready["pending_pods"],
            fx.running("usage-a")
        ),
    );
    world.set_healthy("usage-a/main/", true);
    let ready = wait_until(LONG, "usage-a ready", || async {
        let s = fx.status("usage-a").await?;
        (s["ready_pods"] == 3).then_some(s)
    })
    .await;
    note(format!(
        "readiness granted {} ms after the last placement; usage-a status {ready}",
        now_ms() - placed_max
    ));

    // The volume app runs for a few windows, then is stopped for more than 60 s.
    wait_until(LONG, "usage-vol runs", || async {
        (fx.running("usage-vol") == 1).then_some(())
    })
    .await;
    let s = after_seal(&rx, 3_500).await;
    let stop_requested = now_ms();
    admin
        .post("/v3/apps/usage-vol:stop", json!({}))
        .await
        .unwrap_or_else(|e| panic!("stop usage-vol: {e}"));
    let vol_stop_ts = wait_until(LONG, "app.stopped of usage-vol", || async {
        let e = fx.events("app.stopped").await;
        event_ts(&e, "app.stopped", "usage-vol").into_iter().max()
    })
    .await;
    note(format!(
        "usage-vol stopped: requested {} s after a seal, app.stopped at {}",
        (stop_requested - s) as f64 / 1000.0,
        at(vol_stop_ts, t0)
    ));

    // The pending pod has been pending for 30 s.
    let pend_wait = (since + 30_000 - now_ms()).max(0) as u64;
    tokio::time::sleep(Duration::from_millis(pend_wait)).await;
    let pend = fx.status("usage-pend").await.unwrap_or(Value::Null);
    let pend_pods = fx.pods("usage-pend").await;
    note(format!(
        "usage-pend {} s after the deploy: status {pend}; pods {pend_pods:?}",
        (now_ms() - since) as f64 / 1000.0
    ));
    o.check(
        pend["pending_pods"] == 1 && fx.running("usage-pend") == 0,
        "an unschedulable pod is pending 30 s after the deploy and runs nowhere",
    );

    // The job run has finished.
    let finished = wait_until(Duration::from_secs(90), "the job run finished", || async {
        let r = admin.get(&format!("/v3/runs/{run_id}")).await.ok()?;
        matches!(
            r["state"].as_str(),
            Some("succeeded" | "failed" | "cancelled")
        )
        .then_some(r)
    })
    .await;
    note(format!("job run finished: {finished}"));

    // Usage rows are held on the controllers while a webhook is deployed (control for the second
    // test's emptiness).
    let rows: Vec<i64> = (0..3).map(|i| fx.usage_days(i)).collect();
    note(format!(
        "usage_days rows on controllers 0, 1 and 2 with a UsageWebhook deployed: {rows:?}"
    ));

    // Relabel while the app runs: after two windows of `account=a`.
    wait_until(Duration::from_secs(60), "two usage-a records", || async {
        let b = ur::unique_batches(&rx.requests()).ok()?;
        (ur::records_of(&b, "app", "usage-a").len() >= 2).then_some(())
    })
    .await;
    let before_pods = fx.pods("usage-a").await;
    let before_created = fx.created("usage-a");
    let s = after_seal(&rx, 3_500).await;
    let relabel_requested = now_ms();
    let relabeled = fx
        .deploy(vec![app(
            "usage-a",
            3,
            Some(8080),
            0.5,
            256 * MIB,
            json!({"account": "b", "env": "prod"}),
        )])
        .await;
    let updated = fx.events("app.updated").await;
    let cut = event_ts(&updated, "app.updated", "usage-a")
        .into_iter()
        .max()
        .expect("app.updated of usage-a");
    note(format!(
        "relabel: requested {} s after the seal at {}, deployed as {relabeled}; app.updated at {} (cut)",
        (relabel_requested - s) as f64 / 1000.0,
        at(s, t0),
        at(cut, t0)
    ));
    tokio::time::sleep(Duration::from_secs(3)).await;
    let after_pods = fx.pods("usage-a").await;
    let after_created = fx.created("usage-a");
    let sig = |pods: &[Value]| {
        let mut v: Vec<(String, Value, Value, Value)> = pods
            .iter()
            .map(|p| {
                (
                    p["id"].as_str().unwrap_or_default().to_string(),
                    p["generation"].clone(),
                    p["machine_id"].clone(),
                    p["ready"].clone(),
                )
            })
            .collect();
        v.sort_by(|a, b| a.0.cmp(&b.0));
        v
    };
    note(format!(
        "relabel: pods before {:?}, after {:?}; containers created before {before_created}, after {after_created}",
        sig(&before_pods),
        sig(&after_pods)
    ));
    o.check(
        !before_pods.is_empty() && sig(&before_pods) == sig(&after_pods),
        "relabel: the pod ids, generations, machines and readiness are unchanged",
    );
    o.check(
        before_created == after_created && before_created == 3,
        format!(
            "relabel: no container was created for usage-a (3 before, {after_created} after): no pod restarted"
        ),
    );
    o.check(
        !relabeled.to_string().contains("\"requires_rollout\":true"),
        "relabel: the deploy requires no rollout",
    );

    // Two more windows under account=b, then the stop of usage-a (just after a seal).
    wait_until(
        Duration::from_secs(60),
        "two usage-a records after the cut",
        || async {
            let b = ur::unique_batches(&rx.requests()).ok()?;
            (ur::records_of(&b, "app", "usage-a")
                .iter()
                .filter(|r| r.start >= cut)
                .count()
                >= 2)
                .then_some(())
        },
    )
    .await;
    let s = after_seal(&rx, 3_500).await;
    let a_stop_requested = now_ms();
    admin
        .post("/v3/apps/usage-a:stop", json!({}))
        .await
        .unwrap_or_else(|e| panic!("stop usage-a: {e}"));
    note(format!(
        "usage-a stop requested {} s after the seal at {}",
        (a_stop_requested - s) as f64 / 1000.0,
        at(s, t0)
    ));

    // The volume app stays stopped for more than 60 s, then starts again.
    let restart_at = vol_stop_ts + 72_000;
    tokio::time::sleep(Duration::from_millis((restart_at - now_ms()).max(0) as u64)).await;
    let vol_start_requested = now_ms();
    admin
        .post("/v3/apps/usage-vol:start", json!({}))
        .await
        .unwrap_or_else(|e| panic!("start usage-vol: {e}"));
    note(format!(
        "usage-vol started again {} s after app.stopped",
        (vol_start_requested - vol_stop_ts) as f64 / 1000.0
    ));
    wait_until(LONG, "usage-vol runs again", || async {
        (fx.running("usage-vol") == 1).then_some(())
    })
    .await;
    tokio::time::sleep(Duration::from_secs(12)).await;

    // Everything stops; the receiver then hears two more seals.
    for app in ["usage-vol", "usage-early"] {
        admin
            .post(&format!("/v3/apps/{app}:stop"), json!({}))
            .await
            .unwrap_or_else(|e| panic!("stop {app}: {e}"));
    }
    let lives = wait_until(LONG, "every pod stopped", || async {
        let l = ur::pod_lives(&ur::pod_events(&admin).await);
        (l.len() >= 6 && l.iter().all(|l| l.stopped.is_some())).then_some(l)
    })
    .await;
    let last_stop = lives.iter().filter_map(|l| l.stopped).max().unwrap();
    wait_until(
        Duration::from_secs(90),
        "two seals after the last stop",
        || async { latest_seal(&rx).filter(|s| *s >= last_stop + 12_000) },
    )
    .await;
    wait_until(Duration::from_secs(60), "no batch undelivered", || async {
        let u = admin.get("/v3/usage-webhook").await.ok()?;
        (u["undelivered"] == 0).then_some(())
    })
    .await;
    let status = admin.get("/v3/usage-webhook").await.unwrap();
    note(format!("GET /v3/usage-webhook at the end: {status}"));

    // ───────────── the sums ─────────────
    let reqs = rx.requests();
    let batches = ur::unique_batches(&reqs).expect("every body parses");
    let records: usize = batches.iter().map(|b| b.records.len()).sum();
    note(format!(
        "the receiver got {} requests: {} batches, {records} records",
        reqs.len(),
        batches.len(),
    ));
    o.check(
        reqs.iter()
            .all(|r| r.answered == Some(ur::Answered::Status(200)))
            && reqs.len() == batches.len(),
        format!(
            "every request was answered 200 and no batch was sent twice ({} requests, {} batches)",
            reqs.len(),
            batches.len()
        ),
    );
    let bad_signatures: Vec<String> = reqs
        .iter()
        .filter_map(|r| {
            r.verifies(SECRET, 3_600_000)
                .err()
                .map(|e| format!("request {}: {e}", r.n))
        })
        .collect();
    o.check(
        bad_signatures.is_empty(),
        format!("every request's X-NCA-Signature verifies in Rust under the declared secret {bad_signatures:?}"),
    );
    let late: Vec<String> = reqs
        .iter()
        .filter_map(|r| {
            let t = r.signed_at()?;
            ((t - r.at_ms).abs() > 5_000)
                .then(|| format!("request {}: t={t}, arrival {}", r.n, r.at_ms))
        })
        .collect();
    o.check(
        late.is_empty(),
        format!("the `t` of each signature is within 5 s of its arrival {late:?}"),
    );

    let lives = ur::pod_lives(&ur::pod_events(&admin).await);
    let cut_events = fx.events("app.stopped").await;
    let a_stops = event_ts(&cut_events, "app.stopped", "usage-a");
    note(format!("app.stopped of usage-a: {a_stops:?}"));

    // The 3-pod app against the event log.
    let exp = ur::expected(&lives, "usage-a", 500, 256 * MIB, None, None);
    let got = ur::sums_of(&batches, "app", "usage-a");
    note(format!(
        "usage-a: {} pod intervals, oracle pod_ms {}, cpu_reserved_core_ms {:.1}, memory_reserved_mib_ms {:.1}; records sum {got:?}",
        exp.intervals, exp.pod_ms, exp.cpu_reserved_core_ms, exp.memory_reserved_mib_ms
    ));
    for l in lives.iter().filter(|l| l.app == "usage-a") {
        note(format!(
            "usage-a pod {} on {}: placed {}, stopped {:?}",
            l.pod,
            l.machine,
            at(l.placed, t0),
            l.stopped.map(|s| at(s, t0))
        ));
    }
    for line in ur::check_sums(&got, &exp, 500, 256 * MIB) {
        o.check(
            line.ok,
            format!("usage-a, whole interval, both label sets: {line}"),
        );
    }
    o.check(
        exp.intervals == 3,
        format!(
            "usage-a has 3 pod intervals in the event log ({})",
            exp.intervals
        ),
    );
    // The two label sets.
    let by = ur::sums_by_labels(&batches, "app", "usage-a");
    note(format!("usage-a sums per label set: {by:?}"));
    let a_set = by.get(&labels_of(&[("account", "a"), ("env", "prod")]));
    let b_set = by.get(&labels_of(&[("account", "b"), ("env", "prod")]));
    o.check(
        by.len() == 2 && a_set.is_some() && b_set.is_some(),
        format!("usage-a's records carry exactly two label sets, account=a and account=b, both with env=prod (found {:?})", by.keys().collect::<Vec<_>>()),
    );
    let split_exp_a: i64 = lives
        .iter()
        .filter(|l| l.app == "usage-a")
        .map(|l| cut - l.placed)
        .sum();
    note(format!(
        "usage-a pod_ms under account=a {:?}, under account=b {:?}; oracle for a if cut at the deploy entry: {split_exp_a} (the worker may see a relabel up to about 1 s later)",
        a_set.and_then(|s| s.get("pod_ms")),
        b_set.and_then(|s| s.get("pod_ms")),
    ));

    // Each record of usage-a.
    let a_records = ur::records_of(&batches, "app", "usage-a");
    let sent_before: Vec<&&ur::Record> = a_records
        .iter()
        .filter(|r| r.arrival_ms < relabel_requested)
        .collect();
    let changed: Vec<String> = sent_before
        .iter()
        .filter(|r| r.labels != labels_of(&[("account", "a"), ("env", "prod")]))
        .map(|r| r.id.clone())
        .collect();
    let resent: Vec<String> = batches
        .iter()
        .filter(|b| sent_before.iter().any(|r| r.batch == b.id) && b.attempts > 1)
        .map(|b| b.id.clone())
        .collect();
    o.check(
        !sent_before.is_empty() && changed.is_empty() && resent.is_empty(),
        format!(
            "the relabel changes no record already sent: {} records of usage-a arrived before it, all still account=a, none sent again {changed:?} {resent:?}",
            sent_before.len()
        ),
    );
    let wrong_labels: Vec<String> = a_records
        .iter()
        .filter_map(|r| {
            let want_account = if r.end <= cut {
                Some("a")
            } else if r.start >= cut {
                Some("b")
            } else {
                None
            };
            let expect = want_account.map(|a| labels_of(&[("account", a), ("env", "prod")]));
            (expect.as_ref() != Some(&r.labels) || r.machine_labels != machine_labels).then(|| {
                format!(
                    "{} [{}, {}] labels {:?} machine_labels {:?}",
                    r.id,
                    at(r.start, t0),
                    at(r.end, t0),
                    r.labels,
                    r.machine_labels
                )
            })
        })
        .collect();
    note(format!(
        "usage-a records: {} ({} ending at or before the cut, {} starting at or after it)",
        a_records.len(),
        a_records.iter().filter(|r| r.end <= cut).count(),
        a_records.iter().filter(|r| r.start >= cut).count(),
    ));
    o.check(
        wrong_labels.is_empty(),
        format!("every record of usage-a that ended before the relabel carries account=a, every one that started after it account=b, both carry env=prod and the machines' labels, none straddles the cut {wrong_labels:?}"),
    );
    let duplicates: Vec<String> = {
        let mut seen: BTreeMap<(i64, i64), Vec<String>> = BTreeMap::new();
        for r in &a_records {
            seen.entry((r.start, r.end)).or_default().push(r.id.clone());
        }
        seen.into_iter()
            .filter(|(_, ids)| ids.len() > 1)
            .map(|((s, e), ids)| format!("[{s}, {e}]: {ids:?}"))
            .collect()
    };
    o.check(
        duplicates.is_empty() && machines_used.len() >= 2,
        format!(
            "the app's pods sit on {} machines with the same machine labels and each window has one record {duplicates:?}",
            machines_used.len()
        ),
    );

    // held of the last record before the stop.
    let first_stop = lives
        .iter()
        .filter(|l| l.app == "usage-a")
        .filter_map(|l| l.stopped)
        .min()
        .unwrap();
    let last_before_stop = a_records
        .iter()
        .filter(|r| r.end <= first_stop)
        .max_by_key(|r| r.end);
    note(format!(
        "usage-a: first pod stopped at {}; last record before the stop {:?}",
        at(first_stop, t0),
        last_before_stop.map(|r| (&r.id, r.end, &r.held))
    ));
    o.check(
        last_before_stop.is_some_and(|r| {
            r.held.pods == 3
                && r.held.reserved_cpu == 1.5
                && r.held.reserved_memory == 805_306_368
        }),
        "the held of usage-a's last record before the stop reports 3 pods, 1.5 reserved cores and 805306368 bytes of reserved memory",
    );

    // Pending pod.
    let pend_records = ur::records_of(&batches, "app", "usage-pend");
    o.check(
        pend_records.is_empty() && lives.iter().all(|l| l.app != "usage-pend"),
        format!(
            "the pending pod adds nothing: usage-pend has {} records and no placement",
            pend_records.len()
        ),
    );

    // The job.
    let job_records = ur::records_of(&batches, "job", "usage-job");
    let job_sums = ur::sums_of(&batches, "job", "usage-job");
    let run_final = admin.get(&format!("/v3/runs/{run_id}")).await.unwrap();
    note(format!(
        "job run {run_id}: JobRun.usage {}; job records {} summing {job_sums:?}",
        run_final["usage"],
        job_records.len()
    ));
    o.check(
        !job_records.is_empty()
            && batches
                .iter()
                .flat_map(|b| &b.records)
                .all(|r| r.resource_id != "usage-job" || r.kind == "job"),
        "the job run is in records of kind `job`",
    );
    let mut unequal = Vec::new();
    for key in [
        "pod_ms",
        "cpu_reserved_core_ms",
        "memory_reserved_mib_ms",
        "cpu_used_core_ms",
        "cpu_burst_core_ms",
        "memory_used_mib_ms",
        "memory_burst_mib_ms",
    ] {
        let want = run_final["usage"][key].as_i64().unwrap_or(0);
        let got = job_sums.get(key).copied().unwrap_or(0);
        if want != got {
            unequal.push(format!("{key}: JobRun.usage {want}, records {got}"));
        }
    }
    o.check(
        unequal.is_empty() && run_final["usage"]["pod_ms"].as_i64().unwrap_or(0) > 0,
        format!("the job run's records sum to JobRun.usage (nonzero) {unequal:?}"),
    );
    note(format!(
        "job run: pod_ms {}, cpu_reserved_core_ms {} for a 20 s run of 1 core",
        run_final["usage"]["pod_ms"], run_final["usage"]["cpu_reserved_core_ms"]
    ));
    o.check(
        job_records.iter().all(|r| {
            r.labels == labels_of(&[("account", "j"), ("team", "batch")])
                && r.machine_labels == machine_labels
        }),
        "every job record carries the job's labels and its machine labels",
    );

    // Continuity and zeros, over everything.
    // The sentence is about the record before in time. The order of arrival is VUSE-002's
    // sentence (4): it is printed, not asserted here (`split_by` puts the two records that meet
    // at the relabel in two batches that are sent in parallel).
    let gaps = ur::continuity_problems_by_time(&batches);
    let arrival = ur::continuity_problems(&batches);
    note(format!(
        "order of arrival (VUSE-002 sentence 4, not asserted here): {} record(s) arrived before the one that precedes them in time {arrival:?}",
        arrival.len()
    ));
    o.check(
        gaps.is_empty(),
        format!(
            "for each resource the start of a record equals the end of the one before in time {gaps:?}"
        ),
    );
    let zeros = ur::zero_usage_problems(&batches);
    o.check(zeros.is_empty(), format!("no usage holds a zero {zeros:?}"));
    let conflicts = ur::id_body_conflicts(&reqs);
    o.check(
        conflicts.is_empty(),
        format!("one body per batch id {conflicts:?}"),
    );

    // The volume.
    let vol_records = ur::records_of(&batches, "volume", "usage-vol/disk");
    note(format!(
        "usage-vol/disk: {} records; app stopped at {}, started again after a request at {}",
        vol_records.len(),
        at(vol_stop_ts, t0),
        at(vol_start_requested, t0)
    ));
    let in_window: Vec<_> = vol_records
        .iter()
        .filter(|r| r.start >= vol_stop_ts && r.end <= vol_start_requested)
        .collect();
    for r in &in_window {
        note(format!(
            "volume record {} [{}, {}] {} ms: disk_mib_ms {} (10240 x ms = {}, diff {:+})",
            r.id,
            at(r.start, t0),
            at(r.end, t0),
            r.end - r.start,
            r.get("disk_mib_ms"),
            10_240 * (r.end - r.start),
            r.get("disk_mib_ms") - 10_240 * (r.end - r.start)
        ));
    }
    let off: Vec<String> = in_window
        .iter()
        .filter(|r| (r.get("disk_mib_ms") - 10_240 * (r.end - r.start)).abs() > 10_240 * 25)
        .map(|r| {
            format!(
                "{}: disk_mib_ms {} for {} ms",
                r.id,
                r.get("disk_mib_ms"),
                r.end - r.start
            )
        })
        .collect();
    let span: i64 = in_window.iter().map(|r| r.end - r.start).sum();
    let disk: i64 = in_window.iter().map(|r| r.get("disk_mib_ms")).sum();
    note(format!(
        "volume records inside the stopped time: {} records over {span} ms of the {} ms the app was stopped; disk_mib_ms {disk} against {}",
        in_window.len(),
        vol_start_requested - vol_stop_ts,
        10_240 * span
    ));
    o.check(
        in_window.len() >= 5 && off.is_empty() && (disk - 10_240 * span).abs() <= 10_240 * 25,
        format!(
            "the volume's records for the 60 s the app was stopped hold disk_mib_ms of 10240 times their milliseconds within 25 ms ({} records) {off:?}",
            in_window.len()
        ),
    );
    o.check(
        vol_records
            .iter()
            .all(|r| r.labels == labels_of(&[("account", "v")])),
        "every volume record carries the app's labels",
    );

    // The machines.
    for (_, id) in &workers {
        let recs = ur::records_of(&batches, "machine", id);
        let (cpu_milli, mem_bytes) = allocatable[id];
        let bad: Vec<String> = recs
            .iter()
            .filter_map(|r| {
                let ms = r.end - r.start;
                let cpu = cpu_milli * ms / 1000;
                let mem = mem_bytes * ms / MIB as i64;
                (r.get("cpu_capacity_core_ms") != cpu
                    || r.get("memory_capacity_mib_ms") != mem)
                .then(|| {
                    format!(
                        "{} {} ms: cpu_capacity_core_ms {} (want {cpu}), memory_capacity_mib_ms {} (want {})",
                        r.id,
                        ms,
                        r.get("cpu_capacity_core_ms"),
                        r.get("memory_capacity_mib_ms"),
                        mem
                    )
                })
            })
            .collect();
        note(format!(
            "machine {id}: {} records, allocatable {} cores / {} MiB, labels {:?}",
            recs.len(),
            cpu_milli as f64 / 1000.0,
            mem_bytes / MIB as i64,
            recs.first().map(|r| &r.machine_labels)
        ));
        o.check(
            recs.len() >= 6
                && bad.is_empty()
                && recs.iter().all(|r| r.labels.is_empty() && r.machine_labels == machine_labels),
            format!(
                "machine {id}: every record holds cpu_capacity_core_ms and memory_capacity_mib_ms equal to its allocatable times end - start ({} records) {bad:?}",
                recs.len()
            ),
        );
    }
    let controller_records = (0..3)
        .map(|i| ur::records_of(&batches, "machine", &fx.cluster.nodes[i].id().to_string()).len())
        .collect::<Vec<_>>();
    note(format!(
        "records of the three controllers (allocatable 0): {controller_records:?}"
    ));

    // Metering starts at the deploy: the app that ran before.
    let early_records = ur::records_of(&batches, "app", "usage-early");
    let early_first = early_records.iter().map(|r| r.start).min();
    let early_lives: Vec<_> = lives.iter().filter(|l| l.app == "usage-early").collect();
    note(format!(
        "usage-early placed {:?} (before the deploy entry at t0), first record starts {:?}",
        early_lives
            .iter()
            .map(|l| l.placed - t0)
            .collect::<Vec<_>>(),
        early_first.map(|s| s - t0)
    ));
    o.check(
        early_first.is_some_and(|s| s >= since) && early_lives.iter().all(|l| l.placed < since),
        "no record of the app that ran before the UsageWebhook starts before the deploy",
    );
    let exp_early = ur::expected(&lives, "usage-early", 250, 64 * MIB, Some(since), None);
    for line in ur::check_sums(
        &ur::sums_of(&batches, "app", "usage-early"),
        &exp_early,
        250,
        64 * MIB,
    ) {
        o.check(
            line.ok,
            format!("usage-early counts only from the deploy of the UsageWebhook: {line}"),
        );
    }
    let all_before: Vec<String> = batches
        .iter()
        .flat_map(|b| &b.records)
        .filter(|r| r.start < since)
        .map(|r| format!("{} {} start {}", r.kind, r.resource_id, r.start - since))
        .collect();
    o.check(
        all_before.is_empty(),
        format!("no record of any resource covers time before the deploy {all_before:?}"),
    );

    // Controllers hold rows while a webhook is deployed.
    o.check(
        rows.iter().all(|n| *n > 0),
        format!(
            "control: usage_days has rows on every controller with a UsageWebhook deployed {rows:?}"
        ),
    );

    // The Python SDK.
    let dir = tempfile::tempdir().expect("tempdir");
    for r in &reqs {
        std::fs::write(dir.path().join(format!("{:04}.body", r.n)), &r.body).unwrap();
        std::fs::write(
            dir.path().join(format!("{:04}.sig", r.n)),
            r.header("x-nca-signature").unwrap_or(""),
        )
        .unwrap();
    }
    let src = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .unwrap()
        .join("sdk/python/src");
    let out = tokio::time::timeout(
        Duration::from_secs(120),
        tokio::process::Command::new("python3")
            .arg("-I")
            .arg("-c")
            .arg(PYTHON)
            .arg(&src)
            .arg(dir.path())
            .arg(SECRET)
            .output(),
    )
    .await
    .expect("python3 did not finish within 120 s")
    .expect("spawn python3");
    if !out.status.success() {
        o.check(
            false,
            format!(
                "the Python check ran: {}{}",
                String::from_utf8_lossy(&out.stderr),
                String::from_utf8_lossy(&out.stdout)
            ),
        );
    } else {
        let rows: Vec<Value> = serde_json::from_slice(&out.stdout).expect("python prints JSON");
        let not_verified: Vec<&Value> = rows.iter().filter(|r| r["verified"] != true).collect();
        let mismatched: Vec<&Value> = rows
            .iter()
            .filter(|r| {
                r["verified"] == true && (r["id_matches"] != true || r["records_match"] != true)
            })
            .collect();
        let not_rejected: Vec<&Value> = rows
            .iter()
            .filter(|r| r["mutated"] != "AuthenticationError")
            .collect();
        note(format!(
            "Python verify_usage over {} bodies: first {:?}",
            rows.len(),
            rows.first()
        ));
        o.check(
            rows.len() == reqs.len() && not_verified.is_empty() && mismatched.is_empty(),
            format!(
                "each of the {} batches verifies with nabedra_container_apps.webhook.verify_usage and the declared secret and returns a UsageBatch with its id and records {not_verified:?} {mismatched:?}",
                rows.len()
            ),
        );
        o.check(
            !rows.is_empty() && not_rejected.is_empty(),
            format!("after one byte of the body is changed every batch raises AuthenticationError {not_rejected:?}"),
        );
    }
    println!(
        "OBS  `usage_webhook` status at the end {status}; latest seal {:?}",
        latest_seal(&rx)
    );
    o.finish();
}

// ═══════════════════ a cluster that never had a UsageWebhook ═══════════════════

/// VUSE-001, the last steps of the pass criteria: in a cluster that never had a `UsageWebhook`,
/// after 60 s of running pods `usage_days` is empty on every controller, and `JobRun.usage` is
/// unchanged (it reports the run's totals). Control: with a `UsageWebhook` deployed, rows appear.
#[tokio::test(flavor = "multi_thread", worker_threads = 6)]
async fn no_usage_rows_without_a_webhook() {
    let fx = Fx::start(254, without_webhook).await;
    let mut o = Obs::default();
    let world = fx.cluster.world.clone();
    let admin = fx.api().await;
    world.exit_after("fixtures/usage-job", 0, Duration::from_secs(5));
    fx.deploy(vec![
        app(
            "usage-a",
            3,
            None,
            0.5,
            256 * MIB,
            json!({"account": "a", "env": "prod"}),
        ),
        job("usage-job", json!({"account": "j"})),
    ])
    .await;
    wait_until(LONG, "three pods run", || async {
        (fx.running("usage-a") == 3).then_some(())
    })
    .await;
    let run = admin
        .post("/v3/jobs/usage-job/runs", json!({}))
        .await
        .unwrap_or_else(|e| panic!("trigger usage-job: {e}"));
    let run_id = run["id"].as_str().expect("run id").to_string();
    let t = Instant::now();
    let finished = wait_until(Duration::from_secs(60), "the job run finished", || async {
        let r = admin.get(&format!("/v3/runs/{run_id}")).await.ok()?;
        (r["state"] == "succeeded" && !r["usage"].is_null()).then_some(r)
    })
    .await;
    note(format!(
        "job run finished after {:?}: {finished}",
        t.elapsed()
    ));
    o.check(
        finished["usage"]["pod_ms"].as_i64().unwrap_or(0) > 0
            && finished["usage"]["cpu_reserved_core_ms"]
                .as_i64()
                .unwrap_or(0)
                > 0
            && finished["usage"]["memory_reserved_mib_ms"]
                .as_i64()
                .unwrap_or(0)
                > 0,
        "JobRun.usage reports the run's totals without a UsageWebhook",
    );
    let status = fx.api().await.get("/v3/usage-webhook").await;
    note(format!(
        "GET /v3/usage-webhook with none deployed: {status:?}"
    ));
    o.check(
        status.is_err(),
        "no UsageWebhook is deployed in this cluster (GET /v3/usage-webhook is refused)",
    );
    // 60 s of running pods.
    tokio::time::sleep(Duration::from_secs(62)).await;
    let rows: Vec<i64> = (0..3).map(|i| fx.usage_days(i)).collect();
    note(format!(
        "after 62 s of 3 running pods (workers settle every 2 s): usage_days rows on controllers 0, 1, 2 = {rows:?}; pods running {}",
        fx.running("usage-a")
    ));
    o.check(
        fx.running("usage-a") == 3 && rows == vec![0, 0, 0],
        format!("after 60 s of running pods usage_days is empty on every controller {rows:?}"),
    );
    // Control: deploy a UsageWebhook, rows appear.
    let rx = ur::UsageReceiver::start(cw::trusted_acceptor()).await;
    set_secret(&admin).await;
    fx.deploy(vec![usage_webhook(&rx.url, EVERY_MS)]).await;
    let grown = wait_until(Duration::from_secs(40), "usage_days gets rows", || async {
        let n = fx.usage_days(fx.leader().await);
        (n > 0).then_some(n)
    })
    .await;
    note(format!(
        "control: with a UsageWebhook deployed the leader's usage_days has {grown} rows"
    ));
    o.check(
        grown > 0,
        "control: deploying a UsageWebhook makes usage_days fill",
    );
    o.finish();
}
