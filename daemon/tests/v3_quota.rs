//! VQUO-001 (docs/testing/1.2.3/daemon/rubrics/quota.csv): a label quota bounds what its
//! workloads hold. The parts the record observes in the in-process cluster; its repeat on three
//! Docker machines is another package.
//!
//! The cluster has three controllers (three Raft voters, no capacity of their own) and three
//! workers with room for 40 cores in all (16, 16 and 8). The runtime is the harness's fake
//! Docker: "a pod runs" is a running container in the fake world, and "a pod is pending" is a
//! pod with no machine in `GET /v3/apps/{id}/pods`. Every call goes to the HTTP API of a node
//! (the Unix socket, or TLS with a `billing` key); the Python SDK is not in the loop.
//!
//! Three tests, one cluster each:
//! - `quota_bounds_what_a_group_holds`: the quota `{account: a}` of 4 cores, 8Gi and 10 pods
//!   against an app of scale 6 (4 run, 2 stay pending), a raise, a rollout that needs one pod
//!   more than the quota allows, a lowering that stops nothing, and a job run.
//! - `wildcard_leader_kill_and_billing_scope`: the `*` quota, the unlabelled workload, the
//!   quotas after the leader is killed, and what a key of scope `billing` may and may not call.
//! - `sleeping_app_at_a_zero_pod_quota_is_answered_503`: a request to an app at zero pods whose
//!   group has a quota of `pods=0`.
//!
//! The first two keep going after a failed observation and fail at the end with every
//! observation that was false, so that one failure does not hide the sentences after it. Each
//! observation is printed as a line starting `OBS`, `OK` or `FAIL`.

#![cfg(feature = "integration-faults")]

#[path = "support/v2_machines.rs"]
mod mach;
mod support;

use mach::Spec;
use nabedra_container_apps::{
    Error, ErrorCode,
    cluster::{InitOptions, init, keys},
    proxy::upstream_name,
    types::FactsReport,
};
use serde_json::{Value, json};
use std::collections::BTreeSet;
use std::future::Future;
use std::net::{IpAddr, Ipv4Addr, SocketAddr};
use std::time::{Duration, Instant};
use support::v3::{invite_v3, wait_serving_v3};
use support::{Admin, Cluster, FakeContainer, LONG, NodeOpts, SHORT, wait_until};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};

const MIB: u64 = 1 << 20;
const GIB: u64 = 1 << 30;

/// At most two of these clusters at once on a shared machine.
static CLUSTERS: tokio::sync::Semaphore = tokio::sync::Semaphore::const_new(2);

// ───────────────────────────────── a Caddy that serves metrics ─────────────────────────────────

/// The `GET /metrics` of an ingress machine's Caddy admin address: no request, none in progress.
/// (The route-activity reporter reads it; an app of `min=0` sleeps when every ingress machine
/// reports no request.)
struct FakeCaddy {
    task: tokio::task::JoinHandle<()>,
    addr: SocketAddr,
}

impl Drop for FakeCaddy {
    fn drop(&mut self) {
        self.task.abort();
    }
}

impl FakeCaddy {
    async fn start(ip: Ipv4Addr) -> FakeCaddy {
        let listener = TcpListener::bind((ip, 0)).await.expect("bind fake caddy");
        let addr = listener.local_addr().unwrap();
        let task = tokio::spawn(async move {
            loop {
                let Ok((mut stream, _)) = listener.accept().await else {
                    continue;
                };
                tokio::spawn(async move {
                    let mut head = Vec::new();
                    let mut chunk = [0u8; 1024];
                    while !head.windows(4).any(|w| w == b"\r\n\r\n") {
                        match stream.read(&mut chunk).await {
                            Ok(0) | Err(_) => return,
                            Ok(n) => head.extend_from_slice(&chunk[..n]),
                        }
                    }
                    let body = "# TYPE caddy_http_requests_total counter\n\
                                # TYPE caddy_http_requests_in_flight gauge\n";
                    let reply = format!(
                        "HTTP/1.1 200 OK\r\nContent-Type: text/plain; version=0.0.4\r\n\
                         Content-Length: {}\r\nConnection: close\r\n\r\n{body}",
                        body.len()
                    );
                    let _ = stream.write_all(reply.as_bytes()).await;
                    let _ = stream.shutdown().await;
                });
            }
        });
        FakeCaddy { task, addr }
    }
}

async fn free_port(ip: Ipv4Addr) -> u16 {
    TcpListener::bind((ip, 0))
        .await
        .unwrap()
        .local_addr()
        .unwrap()
        .port()
}

// ───────────────────────────────────────── the cluster ─────────────────────────────────────────

/// Machine sizes: the three controllers hold no pods, the workers have 40 cores in all.
fn sizes() -> [Spec; 6] {
    [
        Spec::exact(0., 0, 0),
        Spec::exact(0., 0, 0),
        Spec::exact(0., 0, 0),
        Spec::exact(16., 32 * 1024, 200),
        Spec::exact(16., 32 * 1024, 200),
        Spec::exact(8., 32 * 1024, 200),
    ]
}

struct Fx {
    cluster: Cluster,
    /// The wake listener of ingress machines 0 and 1 (empty without `ingress`).
    wake: Vec<SocketAddr>,
    _caddy: Vec<FakeCaddy>,
    _slot: tokio::sync::SemaphorePermit<'static>,
}

impl Fx {
    /// Three controllers (nodes 0 to 2, the Raft voters) and three workers (nodes 3 to 5), on
    /// the v3 start-up path. With `ingress`, controllers 0 and 1 are ingress machines with a
    /// real wake listener and a fake Caddy.
    async fn start(test_id: u8, ingress: bool) -> Fx {
        let slot = CLUSTERS.acquire().await.expect("semaphore");
        let mut cluster = Cluster::new(test_id).await;
        // Every node starts with a reservation that leaves nothing allocatable until its size is
        // injected, so no pod ever lands on a machine sized by the host.
        cluster.tweak = Some(|cfg| cfg.reserve = mach::hidden());
        let mut caddy = Vec::new();
        let mut wake = Vec::new();
        for idx in 0..6usize {
            let ing = ingress && idx < 2;
            cluster
                .add_node(NodeOpts {
                    ingress: ing,
                    ..Default::default()
                })
                .await;
            if ing {
                let fake = FakeCaddy::start(Ipv4Addr::new(127, test_id, 3, idx as u8 + 1)).await;
                let wake_ip = Ipv4Addr::new(127, test_id, 4, idx as u8 + 1);
                let listen = SocketAddr::new(IpAddr::V4(wake_ip), free_port(wake_ip).await);
                cluster.nodes[idx].cfg.caddy_admin = fake.addr;
                cluster.nodes[idx].cfg.wake_listen = listen;
                caddy.push(fake);
                wake.push(listen);
            }
        }
        cluster.start(0).await;
        let initialised = init(
            cluster.nodes[0].node.as_ref().unwrap(),
            InitOptions {
                name: format!("quota-{test_id}"),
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
            wake,
            _caddy: caddy,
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

    async fn deploy(&self, resources: Vec<Value>) {
        let shown = resources.clone();
        self.api()
            .await
            .post("/v3/deploy", json!({"resources": resources}))
            .await
            .unwrap_or_else(|e| panic!("deploy {shown:?} refused: {e}"));
    }

    async fn status(&self, app: &str) -> Option<Value> {
        self.api()
            .await
            .get(&format!("/v3/apps/{app}/status"))
            .await
            .ok()
    }

    /// `GET /v3/apps/{app}/pods`: the placed pods and the ones with no machine.
    async fn pods(&self, app: &str) -> Option<Vec<Value>> {
        self.api()
            .await
            .list_all(&format!("/v3/apps/{app}/pods"))
            .await
            .ok()
    }

    /// Running containers of the app (fake Docker), whatever machine they are on.
    fn running(&self, app: &str) -> Vec<FakeContainer> {
        self.cluster.world.running_of(&format!("{app}/main/"))
    }

    /// Containers ever created for allocations whose name contains `needle`.
    fn created(&self, needle: &str) -> usize {
        self.cluster
            .world
            .containers()
            .iter()
            .filter(|c| c.alloc().is_some_and(|a| a.contains(needle)))
            .count()
    }

    async fn put_quota(
        &self,
        key: &str,
        value: &str,
        cpu_milli: Option<u64>,
        memory: Option<u64>,
        pods: Option<u64>,
    ) -> Value {
        let path = format!("/v3/quotas/{key}/{}", enc(value));
        self.api()
            .await
            .put(
                &path,
                json!({"cpu_milli": cpu_milli, "memory_bytes": memory, "pods": pods}),
            )
            .await
            .unwrap_or_else(|e| panic!("PUT {path}: {e}"))
    }

    async fn get_quota(&self, key: &str, value: &str) -> Option<Value> {
        self.api()
            .await
            .get(&format!("/v3/quotas/{key}/{}", enc(value)))
            .await
            .ok()
    }

    async fn list_quotas(&self, on: usize) -> Option<Vec<Value>> {
        self.cluster.admin_of(on).list_all("/v3/quotas").await.ok()
    }
}

/// A label value as a path segment.
fn enc(value: &str) -> String {
    if value == "*" {
        "%2A".to_string()
    } else {
        value.to_string()
    }
}

/// An app with no port: its pods run on the fake runtime. 0.5 cores reserved, up to 1 core and
/// 1 GiB, so a pod holds 1 core and 1 GiB against a quota, and 0.5 core against a machine.
fn app(id: &str, scale: u32, env: &str, labels: Value) -> Value {
    json!({"kind": "app", "spec": {
        "id": id, "image": {"ref": format!("fixtures/{id}:1")}, "port": null, "scale": scale,
        "reserved_cpu": 0.5, "reserved_memory": 128 * MIB, "max_cpu": 1.0, "max_memory": GIB,
        "env": {"V": env}, "labels": labels, "stop_timeout": 1_000,
    }})
}

/// A job with no schedule and no trigger event: it runs when `POST /v3/jobs/{id}/runs` says so.
fn job(id: &str, labels: Value) -> Value {
    json!({"kind": "job", "spec": {
        "id": id, "image": {"ref": format!("fixtures/{id}:1")},
        "reserved_cpu": 0.5, "reserved_memory": 128 * MIB, "max_cpu": 1.0, "max_memory": GIB,
        "labels": labels,
    }})
}

fn env_of(c: &FakeContainer) -> Option<String> {
    c.spec.env.get("V").map(String::from)
}

fn ids(pods: &[Value]) -> BTreeSet<String> {
    pods.iter()
        .filter(|p| !p["machine_id"].is_null())
        .map(|p| p["id"].as_str().unwrap_or_default().to_string())
        .collect()
}

fn pending_reasons(pods: &[Value]) -> Vec<String> {
    pods.iter()
        .filter(|p| p["machine_id"].is_null())
        .map(|p| p["message"].as_str().unwrap_or_default().to_string())
        .collect()
}

/// Polls `f` every 100 ms for at most `span`.
async fn within<T, F, Fut>(span: Duration, mut f: F) -> Option<T>
where
    F: FnMut() -> Fut,
    Fut: Future<Output = Option<T>>,
{
    let end = Instant::now() + span;
    loop {
        if let Some(v) = f().await {
            return Some(v);
        }
        if Instant::now() >= end {
            return None;
        }
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
}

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
            "VQUO-001: {} observation(s) were false:\n{}",
            self.fails.len(),
            self.fails.join("\n")
        );
    }
}

fn note(what: impl AsRef<str>) {
    println!("OBS  {}", what.as_ref());
}

// ═══════════════════ the quota against scale-ups, a rollout, a lowering and a job ═══════════════════

/// VQUO-001, the first steps of the pass criteria. Quota `{account: a}` of `cpu=4`, `memory=8Gi`,
/// `pods=10`; an app with `account=a`, `reserved_cpu` 0.5, `max_cpu` 1 and scale 6: exactly 4
/// pods run and 2 stay pending with a reason that names `account=a` and the quota, and the
/// quota reports 4 pods and 4.0 cores of `max_cpu` held. Raised to `cpu=6`: the 2 pods are
/// placed within 30 s. A changed environment variable while the app holds its whole quota: no
/// new pod is placed and the reason names the quota; after `cpu=7` the rollout completes.
/// Lowered to `cpu=2`: the 6 pods keep running for 60 s with the same pod ids, and a scale to 7
/// places nothing. A job with `account=a` triggered while the quota is full starts no run pod
/// until the quota is raised.
#[tokio::test(flavor = "multi_thread", worker_threads = 6)]
async fn quota_bounds_what_a_group_holds() {
    let fx = Fx::start(246, false).await;
    let mut o = Obs::default();
    let labels = json!({"account": "a"});

    // ── step 1: 4 run, 2 stay pending ──
    let set = fx
        .put_quota("account", "a", Some(4_000), Some(8 * GIB), Some(10))
        .await;
    note(format!("PUT /v3/quotas/account/a answered {set}"));
    o.check(
        set["cpu_milli"] == 4_000
            && set["memory_bytes"] == 8 * GIB
            && set["pods"] == 10
            && set["explicit"] == true,
        "quotas.set answers the limits it was given and explicit true",
    );
    fx.deploy(vec![app("alpha", 6, "1", labels.clone())]).await;
    let settled = within(Duration::from_secs(60), || async {
        let s = fx.status("alpha").await?;
        (fx.running("alpha").len() == 4 && s["pending_pods"] == 2).then_some(s)
    })
    .await;
    o.check(
        settled.is_some(),
        "step 1: 4 pods run and 2 are pending within 60 s of the deploy",
    );
    // It stays that way: watch for 10 s.
    let mut run_min = usize::MAX;
    let mut run_max = 0;
    let end = Instant::now() + Duration::from_secs(10);
    while Instant::now() < end {
        let n = fx.running("alpha").len();
        run_min = run_min.min(n);
        run_max = run_max.max(n);
        tokio::time::sleep(Duration::from_millis(250)).await;
    }
    let peak = fx.cluster.world.max_running_image("fixtures/alpha");
    note(format!(
        "step 1: running containers over 10 s: min {run_min}, max {run_max}; most ever running at once {peak}"
    ));
    o.check(
        run_min == 4 && run_max == 4 && peak == 4,
        format!("step 1: exactly 4 pods run (min {run_min}, max {run_max}, peak ever {peak})"),
    );
    let pods = fx.pods("alpha").await.unwrap_or_default();
    let reasons = pending_reasons(&pods);
    note(format!("step 1: pending reasons {reasons:?}"));
    o.check(
        reasons.len() == 2
            && reasons
                .iter()
                .all(|m| m.contains("account=a") && m.contains("quota")),
        "step 1: 2 pods are pending and each reason contains `account=a` and `quota`",
    );
    o.check(
        reasons
            .iter()
            .all(|m| m.contains("account=a holds 4 of its quota of 4 cores and this pod needs 1")),
        "step 1: the reason names the pair, what the group holds (4), the quota (4 cores) and what the pod needs (1)",
    );
    let q = fx.get_quota("account", "a").await.unwrap_or(Value::Null);
    note(format!("step 1: quotas.get answered {q}"));
    o.check(
        q["held"]["pods"] == 4 && q["held"]["max_cpu"] == 4.0,
        "step 1: quotas.get reports 4 pods and 4.0 cores of max_cpu held",
    );

    // ── step 2: raise to cpu=6 ──
    let t = Instant::now();
    fx.put_quota("account", "a", Some(6_000), Some(8 * GIB), Some(10))
        .await;
    let placed = within(Duration::from_secs(30), || async {
        let s = fx.status("alpha").await?;
        (fx.running("alpha").len() == 6 && s["pending_pods"] == 0).then_some(())
    })
    .await;
    note(format!(
        "step 2: quota raised to cpu=6; placed after {:?} (limit 30 s): {}",
        t.elapsed(),
        placed.is_some()
    ));
    o.check(
        placed.is_some(),
        "step 2: after cpu=6 the 2 pending pods are placed within 30 s",
    );

    // ── step 3: a rollout at the whole quota ──
    let q = fx.get_quota("account", "a").await.unwrap_or(Value::Null);
    note(format!(
        "step 3: before the rollout quotas.get answered {q}"
    ));
    o.check(
        q["held"]["pods"] == 6 && q["held"]["max_cpu"] == 6.0,
        "step 3: the app holds its whole quota (6 pods, 6.0 cores) before the rollout",
    );
    let before_pods = fx.pods("alpha").await.unwrap_or_default();
    let before_ids = ids(&before_pods);
    let generation = before_pods
        .iter()
        .find(|p| !p["machine_id"].is_null())
        .map(|p| p["generation"].clone())
        .unwrap_or(Value::Null);
    let created_before = fx.created("alpha/main/");
    fx.deploy(vec![app("alpha", 6, "2", labels.clone())]).await;
    let mut violations = Vec::new();
    let mut quota_reason = None;
    let end = Instant::now() + Duration::from_secs(10);
    while Instant::now() < end {
        let running = fx.running("alpha");
        if running.len() > 6 || running.iter().any(|c| env_of(c).as_deref() == Some("2")) {
            violations.push(format!(
                "{} running, envs {:?}",
                running.len(),
                running.iter().map(env_of).collect::<Vec<_>>()
            ));
        }
        if let Some(pods) = fx.pods("alpha").await {
            if ids(&pods) != before_ids {
                violations.push(format!("placed pods now {:?}", ids(&pods)));
            }
            for p in pods.iter().filter(|p| !p["machine_id"].is_null()) {
                if p["generation"] != generation {
                    violations.push(format!("a pod of generation {}", p["generation"]));
                }
            }
            if let Some(m) = pending_reasons(&pods)
                .into_iter()
                .find(|m| m.contains("account=a") && m.contains("quota"))
            {
                quota_reason = Some(m);
            }
        }
        tokio::time::sleep(Duration::from_millis(250)).await;
    }
    let created_after = fx.created("alpha/main/");
    note(format!(
        "step 3: containers created for alpha: {created_before} before the deploy, {created_after} 10 s after; violations {violations:?}; the pending pod's reason {quota_reason:?}; status {:?}",
        fx.status("alpha").await.map(|s| s["message"].clone())
    ));
    o.check(
        violations.is_empty() && created_after == created_before,
        "step 3: while the app holds its whole quota the changed environment variable places no new pod",
    );
    o.check(
        quota_reason.is_some(),
        "step 3: the pending pod's reason names the quota (`account=a` and `quota`)",
    );
    let t = Instant::now();
    fx.put_quota("account", "a", Some(7_000), Some(8 * GIB), Some(10))
        .await;
    // No deadline is stated for the rollout: allow 4 minutes and print its progress.
    let last_progress = std::cell::Cell::new(Instant::now());
    let rolled = within(Duration::from_secs(240), || async {
        let running = fx.running("alpha");
        let s = fx.status("alpha").await?;
        if last_progress.get().elapsed() >= Duration::from_secs(5) {
            last_progress.set(Instant::now());
            note(format!(
                "step 3: rollout at {:?}: running {} (V=2: {}), status {} desired {} ready {} pending {}",
                t.elapsed(),
                running.len(),
                running
                    .iter()
                    .filter(|c| env_of(c).as_deref() == Some("2"))
                    .count(),
                s["state"],
                s["desired_pods"],
                s["ready_pods"],
                s["pending_pods"]
            ));
        }
        (running.len() == 6
            && running.iter().all(|c| env_of(c).as_deref() == Some("2"))
            && s["ready_pods"] == 6
            && s["pending_pods"] == 0)
            .then_some(s)
    })
    .await;
    note(format!(
        "step 3: quota raised to cpu=7; rollout complete after {:?}: {:?}; most pods ever running at once {}",
        t.elapsed(),
        rolled,
        fx.cluster.world.max_running_image("fixtures/alpha")
    ));
    o.check(
        rolled.is_some(),
        "step 3: after cpu=7 the rollout completes (6 pods with V=2, none pending)",
    );

    // ── step 4: lower to cpu=2 ──
    let held_pods = fx.pods("alpha").await.unwrap_or_default();
    let held_ids = ids(&held_pods);
    let held_containers: BTreeSet<String> =
        fx.running("alpha").iter().map(|c| c.id.clone()).collect();
    fx.put_quota("account", "a", Some(2_000), Some(8 * GIB), Some(10))
        .await;
    let t = Instant::now();
    let mut changes = Vec::new();
    let mut samples = 0;
    while t.elapsed() < Duration::from_secs(60) {
        if let Some(pods) = fx.pods("alpha").await {
            samples += 1;
            if ids(&pods) != held_ids {
                changes.push(format!("{:?}: pod ids {:?}", t.elapsed(), ids(&pods)));
            }
        }
        let now: BTreeSet<String> = fx.running("alpha").iter().map(|c| c.id.clone()).collect();
        if now != held_containers {
            changes.push(format!("{:?}: containers {now:?}", t.elapsed()));
        }
        tokio::time::sleep(Duration::from_secs(1)).await;
    }
    let q = fx.get_quota("account", "a").await.unwrap_or(Value::Null);
    note(format!(
        "step 4: quota lowered to cpu=2; {samples} samples over 60 s, changes {changes:?}; quotas.get {q}"
    ));
    o.check(
        changes.is_empty() && held_ids.len() == 6 && held_containers.len() == 6,
        "step 4: the 6 pods keep running for 60 s with the same pod ids and containers",
    );
    o.check(
        q["cpu_milli"] == 2_000 && q["held"]["pods"] == 6,
        "step 4: quotas.get shows cpu_milli 2000 and the 6 pods held above it",
    );
    let created_before = fx.created("alpha/main/");
    fx.deploy(vec![app("alpha", 7, "2", labels.clone())]).await;
    let mut changes = Vec::new();
    let mut seventh = None;
    let end = Instant::now() + Duration::from_secs(15);
    while Instant::now() < end {
        if fx.running("alpha").len() != 6 {
            changes.push(format!("{} running", fx.running("alpha").len()));
        }
        if let Some(pods) = fx.pods("alpha").await {
            if ids(&pods) != held_ids {
                changes.push(format!("placed pods {:?}", ids(&pods)));
            }
            seventh = pending_reasons(&pods).into_iter().next();
        }
        tokio::time::sleep(Duration::from_millis(250)).await;
    }
    let created_after = fx.created("alpha/main/");
    let s = fx.status("alpha").await.unwrap_or(Value::Null);
    note(format!(
        "step 4: scale 7 at cpu=2: changes {changes:?}; containers created {created_before} -> {created_after}; the 7th pod's reason {seventh:?}; status desired {} ready {} pending {}",
        s["desired_pods"], s["ready_pods"], s["pending_pods"]
    ));
    o.check(
        changes.is_empty() && created_after == created_before && s["desired_pods"] == 7,
        "step 4: a scale to 7 places nothing (still the 6 pods, no container created, 7 wanted)",
    );
    // Back to 6 so the job below is the only one asking for the room.
    fx.deploy(vec![app("alpha", 6, "2", labels.clone())]).await;
    within(Duration::from_secs(30), || async {
        let s = fx.status("alpha").await?;
        (s["desired_pods"] == 6 && s["pending_pods"] == 0).then_some(())
    })
    .await;

    // ── step 5: a job run while the quota is full ──
    fx.deploy(vec![job("quota-job", labels.clone())]).await;
    let admin = fx.api().await;
    let run = admin
        .post("/v3/jobs/quota-job/runs", json!({}))
        .await
        .unwrap_or_else(|e| panic!("trigger quota-job: {e}"));
    let run_id = run["id"].as_str().expect("run id").to_string();
    note(format!(
        "step 5: run triggered at cpu=2 with 6 pods held: {run}"
    ));
    let mut started = Vec::new();
    let mut states = BTreeSet::new();
    let end = Instant::now() + Duration::from_secs(10);
    while Instant::now() < end {
        if fx.created("quota-job") > 0 {
            started.push(fx.created("quota-job"));
        }
        if let Ok(r) = fx.api().await.get(&format!("/v3/runs/{run_id}")).await {
            states.insert(r["state"].as_str().unwrap_or_default().to_string());
        }
        tokio::time::sleep(Duration::from_millis(250)).await;
    }
    let q = fx.get_quota("account", "a").await.unwrap_or(Value::Null);
    note(format!(
        "step 5: over 10 s the run's states {states:?}, containers created for the job {started:?}; quotas.get {q}"
    ));
    o.check(
        started.is_empty() && states == BTreeSet::from(["pending".to_string()]),
        "step 5: the job run stays pending and starts no run pod while the quota is full",
    );
    let t = Instant::now();
    fx.put_quota("account", "a", Some(7_000), Some(8 * GIB), Some(10))
        .await;
    let began = within(Duration::from_secs(30), || async {
        let r = fx
            .api()
            .await
            .get(&format!("/v3/runs/{run_id}"))
            .await
            .ok()?;
        (fx.created("quota-job") > 0 && r["state"] != "pending").then_some(r)
    })
    .await;
    note(format!(
        "step 5: quota raised to cpu=7; the run after {:?}: {began:?}",
        t.elapsed()
    ));
    o.check(
        began.is_some(),
        "step 5: after the quota is raised the run pod starts (a container is created, the run leaves pending)",
    );
    o.finish();
}

// ═══════════════════ `*`, the unlabelled workload, the leader kill, the billing key ═══════════════════

/// A call with a `billing` key: `Ok` or the refusal.
async fn call(key: &Admin, method: &str, path: &str, body: Option<Value>) -> Result<Value, Error> {
    key.call(method, path, body, &[]).await
}

/// VQUO-001: quota `{account: *}` of `pods=1`: an app of `account=c` with scale 3 runs 1 pod, and
/// an app without the label `account` with scale 3 runs 3. After the leader is killed,
/// `quotas.list` on the new leader returns the same quotas and the limits still hold for a new
/// scale-up. With a key of scope `billing`: the quota routes, `usage.get`, `apps.list`,
/// `apps.stop` and `apps.start` succeed, and `cluster.deploy`, `secrets.set`, `tokens.create`,
/// `apps.logs` and `machines.list` are answered `403`.
#[tokio::test(flavor = "multi_thread", worker_threads = 6)]
async fn wildcard_leader_kill_and_billing_scope() {
    let mut fx = Fx::start(247, false).await;
    let mut o = Obs::default();

    // ── the `*` quota and an app without the label ──
    fx.put_quota("account", "a", Some(4_000), Some(8 * GIB), Some(10))
        .await;
    let star = fx.put_quota("account", "*", None, None, Some(1)).await;
    note(format!("PUT /v3/quotas/account/%2A answered {star}"));
    o.check(
        star["value"] == "*" && star["pods"] == 1 && star["cpu_milli"].is_null(),
        "quotas.set of `*` answers value `*`, pods 1 and no cpu limit",
    );
    fx.deploy(vec![
        app("alpha", 6, "1", json!({"account": "a"})),
        app("beta", 3, "1", json!({"account": "c"})),
        app("gamma", 3, "1", json!({"env": "prod"})),
    ])
    .await;
    let settled = within(Duration::from_secs(60), || async {
        (fx.running("alpha").len() == 4
            && fx.running("beta").len() == 1
            && fx.running("gamma").len() == 3)
            .then_some(())
    })
    .await;
    // They stay that way.
    tokio::time::sleep(Duration::from_secs(8)).await;
    let (a, b, g) = (
        fx.running("alpha").len(),
        fx.running("beta").len(),
        fx.running("gamma").len(),
    );
    let peaks = (
        fx.cluster.world.max_running_image("fixtures/alpha"),
        fx.cluster.world.max_running_image("fixtures/beta"),
        fx.cluster.world.max_running_image("fixtures/gamma"),
    );
    note(format!(
        "running after 8 s: alpha (account=a, own quota) {a}, beta (account=c, `*` pods=1) {b}, gamma (no account label) {g}; most ever at once {peaks:?}; settled within 60 s: {}",
        settled.is_some()
    ));
    o.check(
        b == 1 && peaks.1 == 1,
        format!(
            "`*` pods=1: the app of account=c with scale 3 runs 1 pod (running {b}, peak {})",
            peaks.1
        ),
    );
    o.check(
        g == 3 && peaks.2 == 3,
        format!(
            "an app without the label `account` with scale 3 runs 3 pods (running {g}, peak {})",
            peaks.2
        ),
    );
    o.check(
        a == 4 && peaks.0 == 4,
        format!(
            "a value with its own quota is not limited by `*` (account=a runs {a}, peak {})",
            peaks.0
        ),
    );
    let reasons = pending_reasons(&fx.pods("beta").await.unwrap_or_default());
    note(format!("beta's pending reasons: {reasons:?}"));
    o.check(
        reasons.len() == 2
            && reasons
                .iter()
                .all(|m| m.contains("account=c holds 1 of its quota of 1 pods")),
        "the pods of account=c over `*` are pending with `account=c holds 1 of its quota of 1 pods`",
    );
    let c = fx.get_quota("account", "c").await.unwrap_or(Value::Null);
    note(format!("quotas.get account/c: {c}"));
    o.check(
        c["explicit"] == false && c["value"] == "c" && c["pods"] == 1 && c["held"]["pods"] == 1,
        "quotas.get of a value with no quota of its own answers the `*` limits, explicit false, and what it holds",
    );

    // ── the leader is killed ──
    let before: Vec<Value> = fx
        .list_quotas(fx.leader().await)
        .await
        .unwrap_or_default()
        .into_iter()
        .map(limits_only)
        .collect();
    let old = fx.leader().await;
    note(format!("killing the leader, node {old}"));
    fx.cluster.kill(old).await;
    let new = wait_until(LONG, "a new leader", || async {
        fx.leader_index().filter(|n| *n != old)
    })
    .await;
    let other = (0..3).find(|n| *n != old && *n != new).unwrap();
    let on_new = fx
        .list_quotas(new)
        .await
        .map(|v| v.into_iter().map(limits_only).collect::<Vec<_>>());
    let on_other = fx
        .list_quotas(other)
        .await
        .map(|v| v.into_iter().map(limits_only).collect::<Vec<_>>());
    note(format!(
        "quotas.list before: {before:?}; on the new leader (node {new}): {on_new:?}; on voter {other}: {on_other:?}"
    ));
    o.check(
        before.len() == 2 && on_new.as_ref() == Some(&before),
        "after the leader is killed `quotas.list` on the new leader returns the same quotas",
    );
    o.check(
        on_other.as_ref() == Some(&before),
        "the other surviving voter returns the same quotas",
    );
    // A new scale-up against each limit; the unlabelled app is the control that scale-ups work.
    fx.deploy(vec![
        app("alpha", 8, "1", json!({"account": "a"})),
        app("beta", 5, "1", json!({"account": "c"})),
        app("gamma", 5, "1", json!({"env": "prod"})),
        app("delta", 1, "1", json!({"account": "a"})),
    ])
    .await;
    let grew = within(Duration::from_secs(60), || async {
        (fx.running("gamma").len() == 5).then_some(())
    })
    .await;
    tokio::time::sleep(Duration::from_secs(8)).await;
    let counts = (
        fx.running("alpha").len(),
        fx.running("beta").len(),
        fx.running("delta").len(),
        fx.running("gamma").len(),
    );
    let peaks = (
        fx.cluster.world.max_running_image("fixtures/alpha"),
        fx.cluster.world.max_running_image("fixtures/beta"),
        fx.cluster.world.max_running_image("fixtures/delta"),
    );
    note(format!(
        "after the kill and a scale-up: running alpha {} (scale 8), beta {} (scale 5), delta {} (new app of account=a), gamma {} (scale 5, unlabelled; grew: {}); most ever at once {peaks:?}",
        counts.0,
        counts.1,
        counts.2,
        counts.3,
        grew.is_some()
    ));
    o.check(
        counts.0 == 4 && peaks.0 == 4 && counts.2 == 0 && peaks.2 == 0,
        "after the leader change `account=a` still holds at 4 cores: scale 8 and a new app place nothing more",
    );
    o.check(
        counts.1 == 1 && peaks.1 == 1,
        "after the leader change `*` pods=1 still holds: account=c scaled to 5 runs 1 pod",
    );
    o.check(
        counts.3 == 5,
        "control: the unlabelled app scaled to 5 runs 5 pods on the new leader",
    );

    // ── a key of scope billing ──
    let leader = fx.leader().await;
    let admin = fx.cluster.admin_of(leader);
    admin
        .put(
            "/v3/secrets/usage-signing-key",
            json!({"value": "quota-test-signing-key"}),
        )
        .await
        .unwrap_or_else(|e| panic!("set the usage secret: {e}"));
    let deployed = admin
        .post(
            "/v3/deploy",
            json!({"resources": [{"kind": "usage_webhook", "spec": {
                "url": "https://billing.example.com/nca/usage",
                "secret": {"secret": "usage-signing-key"}, "every": 3_600_000, "split_by": null,
            }}]}),
        )
        .await;
    note(format!(
        "usage_webhook deployed for `usage.get`: {deployed:?}"
    ));
    let token = admin.post("/v3/tokens", json!({"scope": "billing"})).await;
    let key = match &token {
        Ok(t) => {
            let confirmed = admin
                .post(
                    &format!(
                        "/v3/tokens/{}:confirm",
                        t["id"].as_str().unwrap_or_default()
                    ),
                    json!({}),
                )
                .await;
            note(format!(
                "billing key: created, confirmed {}",
                confirmed.is_ok()
            ));
            t["value"].as_str().map(str::to_string)
        }
        Err(e) => {
            note(format!("POST /v3/tokens scope billing refused: {e}"));
            None
        }
    };
    o.check(key.is_some(), "tokens.create accepts the scope `billing`");
    if let Some(key) = key {
        let b = Admin::tls(fx.cluster.nodes[leader].listen(), Some(&key));
        let allowed: Vec<(&str, &str, String, Option<Value>)> = vec![
            (
                "quotas.set",
                "PUT",
                "/v3/quotas/account/b".into(),
                Some(json!({"cpu_milli": 1000, "memory_bytes": null, "pods": 3})),
            ),
            ("quotas.get", "GET", "/v3/quotas/account/b".into(), None),
            ("quotas.list", "GET", "/v3/quotas".into(), None),
            ("usage.get", "GET", "/v3/usage-webhook".into(), None),
            (
                "apps.list",
                "GET",
                "/v3/apps?label=account%3Dc".into(),
                None,
            ),
            (
                "apps.stop",
                "POST",
                "/v3/apps/gamma:stop".into(),
                Some(json!({})),
            ),
            (
                "apps.start",
                "POST",
                "/v3/apps/gamma:start".into(),
                Some(json!({})),
            ),
            (
                "quotas.remove",
                "DELETE",
                "/v3/quotas/account/b".into(),
                None,
            ),
        ];
        for (name, method, path, body) in allowed {
            let r = call(&b, method, &path, body).await;
            match &r {
                Ok(v) => note(format!("billing key {name} ({method} {path}): 200 {v}")),
                Err(e) => note(format!(
                    "billing key {name} ({method} {path}): {:?} {e}",
                    e.code
                )),
            }
            o.check(r.is_ok(), format!("a billing key: {name} succeeds"));
        }
        let listed = call(&b, "GET", "/v3/apps?label=account%3Dc", None).await;
        o.check(
            listed.as_ref().is_ok_and(|v| {
                v["items"]
                    .as_array()
                    .is_some_and(|i| i.len() == 1 && i[0]["id"] == "beta")
            }),
            "a billing key: apps.list with the label filter lists the one app of account=c",
        );
        let stopped = fx.status("gamma").await.map(|s| s["stopped"].clone());
        note(format!(
            "gamma after the billing key's apps.stop and apps.start: stopped = {stopped:?}"
        ));
        o.check(
            stopped == Some(json!(false)),
            "a billing key: apps.stop then apps.start leaves the app started",
        );
        let refused: Vec<(&str, &str, String, Option<Value>)> = vec![
            (
                "cluster.deploy",
                "POST",
                "/v3/deploy".into(),
                Some(json!({"resources": [app("omega", 1, "1", json!({}))]})),
            ),
            (
                "secrets.set",
                "PUT",
                "/v3/secrets/billing-probe".into(),
                Some(json!({"value": "x"})),
            ),
            (
                "tokens.create",
                "POST",
                "/v3/tokens".into(),
                Some(json!({"scope": "read"})),
            ),
            ("apps.logs", "GET", "/v3/apps/beta/logs".into(), None),
            ("machines.list", "GET", "/v3/machines".into(), None),
        ];
        for (name, method, path, body) in refused {
            let r = call(&b, method, &path, body.clone()).await;
            match &r {
                Ok(v) => note(format!(
                    "billing key {name} ({method} {path}): succeeded, answered {v}"
                )),
                Err(e) => note(format!(
                    "billing key {name} ({method} {path}): {:?} {e}",
                    e.code
                )),
            }
            o.check(
                r.as_ref()
                    .err()
                    .is_some_and(|e| e.code == ErrorCode::Forbidden),
                format!("a billing key: {name} is answered 403"),
            );
            // Control: the same request with the admin key is not refused.
            let c = call(&admin, method, &path, body).await;
            note(format!(
                "  control, admin: {}",
                if c.is_ok() {
                    "ok".to_string()
                } else {
                    format!("{:?}", c.err())
                }
            ));
        }
    }
    o.finish();
}

/// A quota without `held`: the limits and who they belong to.
fn limits_only(q: Value) -> Value {
    json!({"key": q["key"], "value": q["value"], "cpu_milli": q["cpu_milli"],
           "memory_bytes": q["memory_bytes"], "pods": q["pods"], "explicit": q["explicit"]})
}

// ═══════════════════════════ a request to a sleeping app at a zero-pod quota ═══════════════════════════

struct Reply {
    status: u16,
    retry_after: Option<String>,
    body: String,
}

/// `GET /wake/{upstream}` on an ingress machine's wake listener, over plain HTTP.
async fn wake_get(listener: SocketAddr, upstream: &str) -> Reply {
    tokio::time::timeout(Duration::from_secs(45), async {
        let mut s = TcpStream::connect(listener)
            .await
            .expect("connect listener");
        s.write_all(
            format!(
                "GET /wake/{upstream} HTTP/1.1\r\nHost: {listener}\r\nConnection: close\r\n\r\n"
            )
            .as_bytes(),
        )
        .await
        .unwrap();
        let mut raw = Vec::new();
        s.read_to_end(&mut raw).await.unwrap();
        let text = String::from_utf8_lossy(&raw).to_string();
        let (head, body) = text.split_once("\r\n\r\n").unwrap_or((&text, ""));
        let mut lines = head.lines();
        let status = lines
            .next()
            .and_then(|l| l.split_whitespace().nth(1))
            .and_then(|c| c.parse().ok())
            .unwrap_or(0);
        let retry_after = lines.find_map(|l| {
            let (name, value) = l.split_once(':')?;
            name.eq_ignore_ascii_case("retry-after")
                .then(|| value.trim().to_string())
        });
        Reply {
            status,
            retry_after,
            body: body.to_string(),
        }
    })
    .await
    .expect("the wake listener answered within 45 s")
}

/// An app with one route that sleeps at zero pods: `Autoscale(min=0, max=1)` on CPU.
fn sleeper(id: &str, labels: Value) -> Value {
    json!({"kind": "app", "spec": {
        "id": id, "image": {"ref": format!("fixtures/{id}:1")}, "port": 8080,
        "scale": {"min": 0, "max": 1, "scale_up_cooldown": 1, "scale_down_cooldown": 2_000,
                  "rules": [{"type": "cpu", "target": 70}]},
        "reserved_cpu": 0.5, "reserved_memory": 128 * MIB, "max_cpu": 1.0, "max_memory": GIB,
        "labels": labels, "stop_timeout": 1_000,
        "routes": [{"domain": format!("{id}.example.test"), "path": "/", "https": false}],
    }})
}

/// VQUO-001: with quota `{account: z}` of `pods=0`, a request to a sleeping app of `account=z`
/// with `Autoscale(min=0)` is answered `503` and starts no pod. Control: with the quota removed,
/// the same request wakes the app.
#[tokio::test(flavor = "multi_thread", worker_threads = 6)]
async fn sleeping_app_at_a_zero_pod_quota_is_answered_503() {
    let fx = Fx::start(248, true).await;
    let mut o = Obs::default();
    fx.deploy(vec![sleeper("sleepy", json!({"account": "z"}))])
        .await;
    wait_until(LONG, "sleepy: one ready pod", || async {
        let s = fx.status("sleepy").await?;
        (s["desired_pods"] == 1 && s["ready_pods"] == 1 && fx.running("sleepy").len() == 1)
            .then_some(())
    })
    .await;
    let asleep = wait_until(LONG, "sleepy: zero pods and sleeping", || async {
        let s = fx.status("sleepy").await?;
        (s["desired_pods"] == 0
            && s["message"]
                .as_str()
                .is_some_and(|m| m.contains("sleeping"))
            && fx.running("sleepy").is_empty())
        .then_some(s)
    })
    .await;
    note(format!("sleepy asleep before the quota: {asleep}"));
    let upstream = wait_until(
        LONG,
        "sleepy: route loaded on ingress machine 0",
        || async {
            fx.cluster.nodes[0]
                .proxy
                .last_routes()
                .iter()
                .find(|r| r.app == "sleepy")
                .map(upstream_name)
        },
    )
    .await;

    let set = fx.put_quota("account", "z", None, None, Some(0)).await;
    note(format!("PUT /v3/quotas/account/z answered {set}"));
    let created_before = fx.created("sleepy/main/");
    let reply = wake_get(fx.wake[0], &upstream).await;
    note(format!(
        "wake listener at pods=0: {} Retry-After {:?} body {:?}",
        reply.status, reply.retry_after, reply.body
    ));
    o.check(
        reply.status == 503,
        format!(
            "a request to the sleeping app at quota pods=0 is answered 503 (observed {})",
            reply.status
        ),
    );
    // The ingress machine's wake call to a voter, as the listener makes it.
    let identity = &fx.cluster.nodes[0].cluster().identity;
    let peer = Admin::tls_with_cert(
        fx.cluster.nodes[0].advertise(),
        &identity.cert.cert_pem,
        &identity.cert.key_pem,
    );
    let answer = peer.post("/peer/v1/wake", json!({"app": "sleepy"})).await;
    note(format!("POST /peer/v1/wake at pods=0: {answer:?}"));
    // Nothing starts: watch for 8 s.
    let mut seen = Vec::new();
    let end = Instant::now() + Duration::from_secs(8);
    while Instant::now() < end {
        let running = fx.running("sleepy").len();
        let desired = fx.status("sleepy").await.map(|s| s["desired_pods"].clone());
        if running != 0 || desired != Some(json!(0)) {
            seen.push(format!("running {running}, desired {desired:?}"));
        }
        tokio::time::sleep(Duration::from_millis(250)).await;
    }
    let created_after = fx.created("sleepy/main/");
    note(format!(
        "after the request: containers created {created_before} -> {created_after}; deviations {seen:?}"
    ));
    o.check(
        seen.is_empty() && created_after == created_before,
        "the request starts no pod (no container created, zero pods wanted, none running for 8 s)",
    );

    // Control: the quota removed, the same request wakes the app.
    let removed = fx
        .api()
        .await
        .delete("/v3/quotas/account/z")
        .await
        .unwrap_or_else(|e| panic!("DELETE quota z: {e}"));
    let woken = wake_get(fx.wake[0], &upstream).await;
    note(format!(
        "control, quota removed ({removed}): the same request is answered {} ; running {}",
        woken.status,
        fx.running("sleepy").len()
    ));
    o.check(
        woken.status == 204 && fx.running("sleepy").len() == 1,
        "control: with the quota removed the same request wakes the app (204 and one pod)",
    );
    o.finish();
}
