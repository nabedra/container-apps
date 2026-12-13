//! 1.2.2 sleep and wake in a simulated cluster (records VZERO-001 and VZERO-002 of
//! docs/testing/1.2.2/daemon/rubrics/sleep_and_wake.csv): the parts the records observe here and
//! not on live Docker machines.
//!
//! The cluster has three controllers (three Raft voters). Controllers 0 and 1 are ingress
//! machines, controller 2 is not. Every ingress machine runs its real wake listener
//! (`NodeConfig.wake_listen`, one loopback address per machine) and its real route-activity
//! reporter, which reads the `caddy_http_requests_total` and `caddy_http_requests_in_flight`
//! series from `NodeConfig.caddy_admin`. The proxy is the harness's `FakeProxy`, so what stands in
//! for Caddy is a small HTTP server per ingress machine ([`FakeCaddy`]) that serves those two
//! series from numbers the test sets: a request is a counter that moves, a request in progress
//! is a gauge above zero. A machine whose metrics cannot be read reports nothing, and the test
//! makes that happen by making its [`FakeCaddy`] answer `503`: that is how an activity sample is
//! withheld, and it is the product's own condition ("Nothing is reported while Caddy's metrics
//! cannot be read").
//!
//! A wake reaches the voters through the entry points an ingress machine uses: `GET
//! /wake/{upstream}` on the wake listener, and `POST /peer/v1/wake` called with the machine
//! certificate of an ingress machine (or of the non-ingress controller, for the refusal).

#![cfg(feature = "integration-faults")]

mod support;

use nabedra_container_apps::{
    Error, ErrorCode,
    cluster::{InitOptions, init},
    proxy::upstream_name,
    scaling::sleep::ACTIVITY_MAX_AGE_MS,
};
use serde_json::{Value, json};
use std::collections::BTreeMap;
use std::net::{IpAddr, Ipv4Addr, SocketAddr};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use support::v3::{invite_v3, wait_serving_v3};
use support::{Admin, Cluster, LONG, NodeOpts, wait_until};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};

const MIB: u64 = 1 << 20;
/// `scale_down_cooldown` of the apps below, in milliseconds.
const COOLDOWN: u64 = 2_000;

// ───────────────────────────────── a Caddy that serves metrics ─────────────────────────────────

#[derive(Default)]
struct CaddyState {
    /// `false`: the metrics endpoint answers `503`, so the machine cannot read it.
    unreadable: bool,
    requests: BTreeMap<String, u64>,
    in_flight: BTreeMap<String, u64>,
}

/// The `GET /metrics` of an ingress machine's Caddy admin address.
struct FakeCaddy {
    addr: SocketAddr,
    state: Arc<Mutex<CaddyState>>,
    task: tokio::task::JoinHandle<()>,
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
        let state = Arc::new(Mutex::new(CaddyState::default()));
        let served = state.clone();
        let task = tokio::spawn(async move {
            loop {
                let Ok((mut stream, _)) = listener.accept().await else {
                    continue;
                };
                let served = served.clone();
                tokio::spawn(async move {
                    let mut head = Vec::new();
                    let mut chunk = [0u8; 1024];
                    while !head.windows(4).any(|w| w == b"\r\n\r\n") {
                        match stream.read(&mut chunk).await {
                            Ok(0) | Err(_) => return,
                            Ok(n) => head.extend_from_slice(&chunk[..n]),
                        }
                    }
                    let (status, body) = {
                        let s = served.lock().unwrap();
                        if s.unreadable {
                            ("503 Service Unavailable", String::new())
                        } else {
                            ("200 OK", render(&s))
                        }
                    };
                    let reply = format!(
                        "HTTP/1.1 {status}\r\nContent-Type: text/plain; version=0.0.4\r\n\
                         Content-Length: {}\r\nConnection: close\r\n\r\n{body}",
                        body.len()
                    );
                    let _ = stream.write_all(reply.as_bytes()).await;
                    let _ = stream.shutdown().await;
                });
            }
        });
        FakeCaddy { addr, state, task }
    }

    /// Caddy can (`true`) or cannot (`false`) be read by the daemon's reporter.
    fn readable(&self, readable: bool) {
        self.state.lock().unwrap().unreadable = !readable;
    }

    /// One finished request to `host` went through this machine's proxy.
    fn request(&self, host: &str) {
        *self
            .state
            .lock()
            .unwrap()
            .requests
            .entry(host.into())
            .or_default() += 1;
    }

    /// A request to `host` is in progress (the proxy's in-flight gauge is above zero).
    fn begin(&self, host: &str) {
        *self
            .state
            .lock()
            .unwrap()
            .in_flight
            .entry(host.into())
            .or_default() += 1;
    }

    fn end(&self, host: &str) {
        let mut s = self.state.lock().unwrap();
        let held = s.in_flight.entry(host.into()).or_default();
        *held = held.saturating_sub(1);
    }
}

fn render(s: &CaddyState) -> String {
    let mut out = String::from("# TYPE caddy_http_requests_total counter\n");
    for (host, n) in &s.requests {
        out += &format!(
            "caddy_http_requests_total{{server=\"srv0\",handler=\"reverse_proxy\",host=\"{host}\",code=\"200\"}} {n}\n"
        );
    }
    out += "# TYPE caddy_http_requests_in_flight gauge\n";
    for (host, n) in &s.in_flight {
        out += &format!(
            "caddy_http_requests_in_flight{{server=\"srv0\",handler=\"reverse_proxy\",host=\"{host}\"}} {n}\n"
        );
    }
    out
}

// ───────────────────────────────────────── the cluster ─────────────────────────────────────────

struct Fx {
    cluster: Cluster,
    /// The fake Caddy of ingress machines 0 and 1.
    caddy: Vec<FakeCaddy>,
    /// The wake listener of ingress machines 0 and 1.
    wake: Vec<SocketAddr>,
}

async fn free_port(ip: Ipv4Addr) -> u16 {
    TcpListener::bind((ip, 0))
        .await
        .unwrap()
        .local_addr()
        .unwrap()
        .port()
}

impl Fx {
    /// Three controllers, the first two ingress machines, on the v3 start-up path.
    async fn start(test_id: u8) -> Fx {
        let mut cluster = Cluster::new(test_id).await;
        let mut caddy = Vec::new();
        let mut wake = Vec::new();
        for idx in 0..3usize {
            let ingress = idx < 2;
            cluster
                .add_node(NodeOpts {
                    ingress,
                    ..Default::default()
                })
                .await;
            if ingress {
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
                name: format!("wake-{test_id}"),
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
        wait_until(LONG, "three voting controllers", || async {
            let leader = cluster.nodes.iter().find_map(|node| {
                let raft = node.node.as_ref()?.cluster.as_ref()?.raft.as_ref()?;
                raft.leader()?.is_self.then_some(raft)
            })?;
            (leader.membership().voters.len() == 3).then_some(())
        })
        .await;
        Fx {
            cluster,
            caddy,
            wake,
        }
    }

    fn leader_index(&self) -> Option<usize> {
        self.cluster.nodes.iter().find_map(|node| {
            let raft = node.node.as_ref()?.cluster.as_ref()?.raft.as_ref()?;
            raft.leader()?.is_self.then_some(node.idx)
        })
    }

    async fn api(&self) -> Admin {
        let leader = wait_until(LONG, "a leader", || async { self.leader_index() }).await;
        self.cluster.admin_of(leader)
    }

    async fn deploy(&self, resources: Vec<Value>) -> Result<Value, Error> {
        self.api()
            .await
            .post("/v3/deploy", json!({"resources": resources}))
            .await
    }

    async fn deploy_ok(&self, resources: Vec<Value>) {
        let shown = resources.clone();
        self.deploy(resources)
            .await
            .unwrap_or_else(|e| panic!("deploy {shown:?} refused: {e}"));
    }

    async fn status(&self, app: &str) -> Value {
        self.api()
            .await
            .get(&format!("/v3/apps/{app}/status"))
            .await
            .unwrap_or_else(|e| panic!("status of {app}: {e}"))
    }

    async fn pods(&self, app: &str) -> Vec<Value> {
        self.api()
            .await
            .list_all(&format!("/v3/apps/{app}/pods"))
            .await
            .unwrap_or_else(|e| panic!("pods of {app}: {e}"))
    }

    fn running(&self, app: &str) -> Vec<support::FakeContainer> {
        self.cluster.world.running_of(&format!("{app}/main/"))
    }

    /// One pod desired, ready and running.
    async fn wait_awake(&self, app: &str) {
        wait_until(LONG, &format!("{app}: one ready pod"), || async {
            let s = self.status(app).await;
            (s["desired_pods"] == 1 && s["ready_pods"] == 1 && self.running(app).len() == 1)
                .then_some(())
        })
        .await;
    }

    /// Zero pods wanted, none running and `apps.status` says the app is sleeping. Returns the
    /// status.
    async fn wait_asleep(&self, app: &str) -> Value {
        wait_until(LONG, &format!("{app}: zero pods and sleeping"), || async {
            let s = self.status(app).await;
            (s["desired_pods"] == 0
                && s["ready_pods"] == 0
                && s["message"]
                    .as_str()
                    .is_some_and(|m| m.contains("sleeping"))
                && self.running(app).is_empty())
            .then_some(s)
        })
        .await
    }

    /// Polls for `span` and fails at the first moment the app does not want exactly one pod.
    async fn hold_one_pod(&self, app: &str, span: Duration, what: &str) {
        let end = Instant::now() + span;
        while Instant::now() < end {
            let s = self.status(app).await;
            assert!(
                s["desired_pods"] == 1 && s["stopped"] == false,
                "{what}: {app} must keep one pod, observed {s}"
            );
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
        assert_eq!(
            self.running(app).len(),
            1,
            "{what}: {app} must still run one pod"
        );
    }

    /// The domain of the app's one route.
    fn domain(app: &str) -> String {
        format!("{app}.example.test")
    }

    /// `POST /peer/v1/wake` to the first voter with the machine certificate of node `caller`.
    fn peer(&self, caller: usize) -> Admin {
        let identity = &self.cluster.nodes[caller].cluster().identity;
        Admin::tls_with_cert(
            self.cluster.nodes[0].advertise(),
            &identity.cert.cert_pem,
            &identity.cert.key_pem,
        )
    }

    async fn peer_wake(&self, caller: usize, app: &str) -> Result<Value, Error> {
        self.peer(caller)
            .post("/peer/v1/wake", json!({"app": app}))
            .await
    }

    /// The name the proxy gives the app's route, from the route set machine `node` loaded.
    async fn upstream(&self, node: usize, app: &str) -> String {
        wait_until(
            LONG,
            &format!("{app}: route loaded on node {node}"),
            || async {
                self.cluster.nodes[node]
                    .proxy
                    .last_routes()
                    .iter()
                    .find(|r| r.app == app)
                    .map(upstream_name)
            },
        )
        .await
    }

    async fn stop_app(&self, app: &str) {
        self.api()
            .await
            .post(&format!("/v3/apps/{app}:stop"), json!({}))
            .await
            .unwrap_or_else(|e| panic!("stop {app}: {e}"));
    }
}

fn image(app: &str) -> String {
    format!("fixtures/{app}:1")
}

/// A request-woken or other app with one route.
fn app(id: &str, scale: Value, routed: bool, env: &str) -> Value {
    let mut spec = json!({
        // The object form of `image`: `v3::split_image` drops a plain string `image` (see the
        // hand-over), so every deploy of a string image is refused as `image: required`.
        "id": id, "image": {"ref": image(id)}, "port": 8080, "scale": scale,
        "reserved_cpu": 0.1, "reserved_memory": 16 * MIB,
        "env": {"V": env},
    });
    if routed {
        spec["routes"] = json!([{"domain": Fx::domain(id), "path": "/", "https": false}]);
    }
    json!({"kind": "app", "spec": spec})
}

fn autoscale(min: u32, max: u32, cooldown: u64, rules: Value) -> Value {
    json!({"min": min, "max": max, "scale_up_cooldown": 1, "scale_down_cooldown": cooldown, "rules": rules})
}

fn cpu_rule() -> Value {
    json!({"type": "cpu", "target": 70})
}

fn external_total() -> Value {
    json!({"type": "custom", "name": "demand", "target": 1, "aggregation": "total", "source": "external"})
}

/// Where a refused declaration says the problem is.
fn at(e: &Error) -> String {
    format!("{} {}", e.path.clone().unwrap_or_default(), e.message)
}

// ───────────────────────────── the wake listener, over plain HTTP ─────────────────────────────

struct Reply {
    status: u16,
    retry_after: Option<String>,
    body: String,
}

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

/// The most pods `GET /v3/apps/{app}/pods` shows while the guard lives.
struct PodSampler {
    peak: Arc<AtomicUsize>,
    stop: Arc<AtomicBool>,
    task: tokio::task::JoinHandle<()>,
}

impl PodSampler {
    fn start(api: Admin, app: &str) -> PodSampler {
        let peak = Arc::new(AtomicUsize::new(0));
        let stop = Arc::new(AtomicBool::new(false));
        let path = format!("/v3/apps/{app}/pods");
        let (p, s) = (peak.clone(), stop.clone());
        let task = tokio::spawn(async move {
            while !s.load(Ordering::Relaxed) {
                if let Ok(items) = api.list_all(&path).await {
                    p.fetch_max(items.len(), Ordering::Relaxed);
                }
                tokio::time::sleep(Duration::from_millis(30)).await;
            }
        });
        PodSampler { peak, stop, task }
    }

    async fn finish(self) -> usize {
        self.stop.store(true, Ordering::Relaxed);
        let _ = self.task.await;
        self.peak.load(Ordering::Relaxed)
    }
}

// ═════════════════════════════ VZERO-001: validation and the deploy ═════════════════════════════

/// VZERO-001: `Autoscale(min=0)` with no route and no external total rule is `invalid` at
/// `scale.min`; a second app that `connects_to` a request-woken app is `invalid`; `min=0` with a
/// route, and `min=0` with an external total rule and no route, are accepted. A deploy that
/// creates a request-woken app runs one pod; after it sleeps, a redeploy with a changed
/// environment variable runs one pod with the new value.
#[tokio::test(flavor = "multi_thread", worker_threads = 6)]
async fn validation_and_deploy() {
    let fx = Fx::start(171).await;

    // Refused: min 0, no route, no external total rule (a CPU rule alone cannot wake from zero).
    let err = fx
        .deploy(vec![app(
            "no-route",
            autoscale(0, 2, COOLDOWN, json!([cpu_rule()])),
            false,
            "1",
        )])
        .await
        .expect_err("VZERO-001 validation: min 0 without a route and without an external total rule must be refused");
    assert_eq!(
        err.code,
        ErrorCode::Invalid,
        "VZERO-001 validation: refused as invalid: {err}"
    );
    assert!(
        at(&err).contains("scale.min"),
        "VZERO-001 validation: the refusal is at scale.min: path {:?}, message {:?}",
        err.path,
        err.message
    );
    let stored = fx
        .api()
        .await
        .get("/v3/apps/no-route/status")
        .await
        .expect_err("VZERO-001 validation: the refused app is not stored");
    assert_eq!(stored.code, ErrorCode::NotFound);

    // Accepted: min 0 with an external total rule and no route.
    fx.deploy(vec![app(
        "rule-only",
        autoscale(0, 2, COOLDOWN, json!([external_total()])),
        false,
        "1",
    )])
    .await
    .unwrap_or_else(|e| {
        panic!(
            "VZERO-001 validation: min 0 with an external total rule and no route is accepted: {e}"
        )
    });

    // Accepted: min 0 with a route (the app of the deploy sentence below).
    let woken = |env: &str| {
        app(
            "wakes",
            autoscale(0, 2, COOLDOWN, json!([cpu_rule()])),
            true,
            env,
        )
    };
    let deployed_at = Instant::now();
    fx.deploy(vec![woken("one")])
        .await
        .unwrap_or_else(|e| panic!("VZERO-001 validation: min 0 with a route is accepted: {e}"));

    // A second app that connects_to the request-woken app is refused as invalid.
    let mut caller = app("caller", json!(1), false, "1");
    caller["spec"]["connects_to"] = json!(["wakes"]);
    let err = fx
        .deploy(vec![caller.clone()])
        .await
        .expect_err("VZERO-001 validation: connects_to a request-woken app must be refused");
    assert_eq!(
        err.code,
        ErrorCode::Invalid,
        "VZERO-001 validation: connects_to a request-woken app is invalid: {err}"
    );
    assert!(
        at(&err).contains("connects_to"),
        "VZERO-001 validation: the refusal names connects_to: path {:?}, message {:?}",
        err.path,
        err.message
    );
    // Control: the same app connecting to an ordinary app is accepted.
    fx.deploy_ok(vec![app("plain", json!(1), false, "1")]).await;
    caller["spec"]["connects_to"] = json!(["plain"]);
    fx.deploy(vec![caller])
        .await
        .unwrap_or_else(|e| panic!("control: connects_to an ordinary app is accepted: {e}"));

    // The deploy sentence: the new request-woken app runs one pod (`apps.pods` shows one).
    fx.wait_awake("wakes").await;
    let pods = fx.pods("wakes").await;
    assert_eq!(
        pods.len(),
        1,
        "VZERO-001 deploy: a deploy that creates a request-woken app runs one pod: {pods:?}"
    );
    let first = fx.running("wakes");
    assert_eq!(first[0].spec.env.get("V").map(String::as_str), Some("one"));

    // It sleeps (both ingress machines report no request), and not before the cooldown.
    fx.wait_asleep("wakes").await;
    let slept_after = deployed_at.elapsed();
    println!("wakes slept {slept_after:?} after its deploy (cooldown {COOLDOWN} ms)");
    assert!(
        slept_after >= Duration::from_millis(COOLDOWN / 2),
        "VZERO-002: the app slept {slept_after:?} after its deploy, before the cooldown of {COOLDOWN} ms"
    );

    // Redeploy with a changed environment variable: one pod runs with the new value.
    fx.deploy_ok(vec![woken("two")]).await;
    wait_until(LONG, "wakes: one pod with V=two", || async {
        let running = fx.running("wakes");
        (running.len() == 1 && running[0].spec.env.get("V").map(String::as_str) == Some("two"))
            .then_some(())
    })
    .await;
    let pods = fx.pods("wakes").await;
    assert_eq!(
        pods.len(),
        1,
        "VZERO-001 deploy: after the redeploy of a sleeping app one pod runs: {pods:?}"
    );
    assert!(
        fx.cluster.world.max_running_image("fixtures/wakes") <= 1,
        "VZERO-001 deploy: never more than one pod of the app ran at once"
    );
}

// ═══════════════════════════════ VZERO-001: wake command semantics ═══════════════════════════════

/// VZERO-001, through `POST /peer/v1/wake` and the wake listener: from zero pods one call starts
/// exactly one pod; 20 calls at once never show more than one pod; a stopped app, an app expired
/// by `max_runtime` and an app with fixed `scale=0` start nothing and the caller is told so; a
/// caller that is not an ingress machine is refused.
#[tokio::test(flavor = "multi_thread", worker_threads = 6)]
async fn wake_commands() {
    let fx = Fx::start(172).await;
    let main = "wmain";
    let mut apps = vec![
        app(
            main,
            autoscale(0, 2, COOLDOWN, json!([cpu_rule()])),
            true,
            "1",
        ),
        app(
            "wstop",
            autoscale(0, 2, COOLDOWN, json!([cpu_rule()])),
            true,
            "1",
        ),
        // Three seconds after its first start the activation ends.
        app(
            "wexp",
            autoscale(0, 2, COOLDOWN, json!([cpu_rule()])),
            true,
            "1",
        ),
        app("wfixed", json!(0), true, "1"),
    ];
    apps[2]["spec"]["max_runtime"] = json!(3_000);
    fx.deploy_ok(apps).await;
    fx.wait_asleep(main).await;
    fx.wait_asleep("wstop").await;
    let upstream_main = fx.upstream(0, main).await;

    // A caller that is not an ingress machine is refused; nothing starts.
    let refused = fx
        .peer_wake(2, main)
        .await
        .expect_err("VZERO-001 wake: a caller that is not an ingress machine must be refused");
    assert_eq!(
        refused.code,
        ErrorCode::Forbidden,
        "VZERO-001 wake: refused as forbidden: {refused}"
    );
    assert!(
        fx.running(main).is_empty(),
        "VZERO-001 wake: the refused caller started a pod"
    );

    // From zero pods, 20 requests at once through the wake listeners of both ingress machines.
    let sampler = PodSampler::start(fx.api().await, main);
    let domain = Fx::domain(main);
    for caddy in &fx.caddy {
        caddy.request(&domain);
    }
    let mut calls = Vec::new();
    for i in 0..20 {
        let (listener, name) = (fx.wake[i % 2], upstream_main.clone());
        calls.push(tokio::spawn(async move { wake_get(listener, &name).await }));
    }
    for (i, call) in calls.into_iter().enumerate() {
        let reply = call.await.unwrap();
        assert_eq!(
            reply.status, 204,
            "VZERO-001 wake: request {i} of 20 at once must be answered 204 (a ready pod is loaded): body {:?}",
            reply.body
        );
    }
    let peak = sampler.finish().await;
    assert_eq!(
        fx.pods(main).await.len(),
        1,
        "VZERO-001 wake: 20 requests at once leave one pod"
    );
    assert_eq!(
        fx.cluster
            .world
            .max_running_image(&format!("fixtures/{main}")),
        1,
        "VZERO-001 wake: 20 requests at once never run more than one pod"
    );
    assert!(
        peak <= 1,
        "VZERO-001 wake: apps.pods showed {peak} pods during 20 requests at once"
    );

    // It sleeps again; then 20 peer calls at once from the two ingress machines: one
    // `started`, the others `running`, one pod.
    fx.wait_asleep(main).await;
    let sampler = PodSampler::start(fx.api().await, main);
    let mut calls = Vec::new();
    for i in 0..20 {
        let peer = fx.peer(i % 2);
        calls.push(tokio::spawn(async move {
            peer.post("/peer/v1/wake", json!({"app": "wmain"})).await
        }));
    }
    let mut answers: BTreeMap<String, usize> = BTreeMap::new();
    for call in calls {
        let answer = call.await.unwrap().unwrap_or_else(|e| {
            panic!("VZERO-001 wake: an ingress machine's wake call failed: {e}")
        });
        *answers
            .entry(answer.as_str().unwrap().to_string())
            .or_default() += 1;
    }
    println!("20 peer wake calls at once answered {answers:?}");
    assert_eq!(
        answers.get("started"),
        Some(&1),
        "VZERO-001 wake: from zero pods exactly one of 20 calls starts the app: {answers:?}"
    );
    assert_eq!(
        answers.get("running"),
        Some(&19),
        "VZERO-001 wake: the other 19 calls find it running: {answers:?}"
    );
    fx.wait_awake(main).await;
    let peak = sampler.finish().await;
    assert!(
        peak <= 1,
        "VZERO-001 wake: apps.pods showed {peak} pods during 20 peer calls at once"
    );
    assert_eq!(
        fx.cluster
            .world
            .max_running_image(&format!("fixtures/{main}")),
        1,
        "VZERO-001 wake: 20 peer calls at once never run more than one pod"
    );

    // A stopped app, an expired app and a fixed scale of 0 start nothing and say so.
    let upstream_stop = fx.upstream(0, "wstop").await;
    fx.stop_app("wstop").await;
    let upstream_fixed = fx.upstream(0, "wfixed").await;
    let upstream_exp = fx.upstream(0, "wexp").await;
    wait_until(LONG, "wexp: expired by max_runtime", || async {
        let s = fx.status("wexp").await;
        (s["stopped"] == true && s["reason"] == "max_runtime").then_some(())
    })
    .await;
    let results = [
        ("wstop", "stopped", &upstream_stop),
        ("wexp", "expired", &upstream_exp),
        ("wfixed", "not_wakeable", &upstream_fixed),
    ];
    for (name, want, _) in &results {
        let got = fx
            .peer_wake(0, name)
            .await
            .unwrap_or_else(|e| panic!("{name}: wake call: {e}"));
        assert_eq!(
            got,
            json!(want),
            "VZERO-001 wake: the call for {name} is answered {want} and starts nothing"
        );
    }
    let unknown = fx.peer_wake(0, "no-such-app").await.unwrap();
    assert_eq!(unknown, json!("not_wakeable"), "an app that does not exist");
    for (name, _, upstream) in &results {
        let reply = wake_get(fx.wake[0], upstream).await;
        println!(
            "wake listener for {name}: {} retry-after {:?} body {:?}",
            reply.status, reply.retry_after, reply.body
        );
        assert_eq!(
            reply.status, 503,
            "VZERO-001 wake: the listener answers {name} with 503, body {:?}",
            reply.body
        );
        assert_eq!(
            reply.retry_after.as_deref(),
            Some("5"),
            "VZERO-001 wake: the 503 for {name} carries Retry-After: 5"
        );
    }
    tokio::time::sleep(Duration::from_millis(COOLDOWN + 500)).await;
    for (name, _, _) in &results {
        assert!(
            fx.running(name).is_empty(),
            "VZERO-001 wake: {name} started a pod although it must not"
        );
        let s = fx.status(name).await;
        assert_eq!(
            s["desired_pods"], 0,
            "VZERO-001 wake: {name} wants no pod: {s}"
        );
    }
}

// ══════════════════════════════════ VZERO-002: the sleep rules ══════════════════════════════════

/// VZERO-002 with activity read the way an ingress machine reads it (request counters that move,
/// requests in progress): a request within the cooldown keeps the app at one pod; with none and
/// none in progress it reaches zero pods and `apps.status` contains `sleeping`; an open request
/// keeps it awake; busy CPU and memory do not; an app with `min=1` keeps its pod.
#[tokio::test(flavor = "multi_thread", worker_threads = 6)]
async fn sleep_rules() {
    let fx = Fx::start(173).await;
    let cooldown = Duration::from_millis(COOLDOWN);
    // `s-cpu` has a longer cooldown so the busy pod can be seen before it sleeps.
    let busy_cooldown = 6_000;
    fx.deploy_ok(vec![
        app(
            "s-req",
            autoscale(0, 1, COOLDOWN, json!([cpu_rule()])),
            true,
            "1",
        ),
        app(
            "s-cpu",
            autoscale(
                0,
                1,
                busy_cooldown,
                json!([cpu_rule(), {"type": "memory", "target": 70}]),
            ),
            true,
            "1",
        ),
        app(
            "s-min1",
            autoscale(1, 2, COOLDOWN, json!([cpu_rule()])),
            true,
            "1",
        ),
    ])
    .await;
    // The pod of `s-cpu` uses 300% of its reserved CPU and 400% of its reserved memory.
    fx.cluster.world.set_cpu("s-cpu/main/0", 300);
    fx.cluster.world.set_memory("s-cpu/main/0", 64 * MIB);
    for id in ["s-req", "s-cpu", "s-min1"] {
        fx.wait_awake(id).await;
    }

    // The control, watched for the whole test.
    let control_failures = Arc::new(Mutex::new(Vec::<String>::new()));
    let control_stop = Arc::new(AtomicBool::new(false));
    let control = {
        let (api, failures, stop) = (
            fx.api().await,
            control_failures.clone(),
            control_stop.clone(),
        );
        tokio::spawn(async move {
            while !stop.load(Ordering::Relaxed) {
                if let Ok(s) = api.get("/v3/apps/s-min1/status").await
                    && (s["desired_pods"] != 1 || s["ready_pods"] != 1)
                {
                    failures.lock().unwrap().push(s.to_string());
                }
                tokio::time::sleep(Duration::from_millis(100)).await;
            }
        })
    };

    // CPU and memory do not keep an app awake: the busy pod is seen, then it sleeps.
    let usage = wait_until(LONG, "s-cpu: the pod reports its usage", || async {
        let pods = fx.pods("s-cpu").await;
        let p = pods.first()?;
        (p["cpu_usage"].as_f64()? > 0.2 && p["memory_usage"].as_u64()? >= 32 * MIB)
            .then_some(p.clone())
    })
    .await;
    println!("s-cpu pod before it sleeps: {usage}");
    let s = fx.wait_asleep("s-cpu").await;
    println!("s-cpu asleep: {s}");

    // No request, none in progress: zero pods and `sleeping` (`s-req`).
    let s = fx.wait_asleep("s-req").await;
    assert!(
        s["message"].as_str().unwrap().starts_with("sleeping"),
        "VZERO-002 sleep: apps.status reports the app sleeping: {s}"
    );
    assert_eq!(fx.running("s-req").len(), 0);

    // A request every second, alternately through each ingress machine, keeps one pod across
    // three cooldowns (the ingress reports a request each time its counter moves).
    let domain = Fx::domain("s-req");
    fx.caddy[0].request(&domain);
    assert_eq!(
        fx.peer_wake(0, "s-req").await.unwrap(),
        json!("started"),
        "VZERO-002 sleep: the request wakes the app"
    );
    fx.wait_awake("s-req").await;
    let end = Instant::now() + cooldown * 3 + Duration::from_millis(500);
    let mut turn = 0usize;
    while Instant::now() < end {
        fx.caddy[turn % 2].request(&domain);
        turn += 1;
        fx.hold_one_pod(
            "s-req",
            Duration::from_millis(COOLDOWN / 2),
            "VZERO-002 sleep: with a request every second",
        )
        .await;
    }
    // The requests stop: zero pods again.
    let stopped_at = Instant::now();
    let s = fx.wait_asleep("s-req").await;
    println!(
        "s-req slept {:?} after its last request: {s}",
        stopped_at.elapsed()
    );

    // A request in progress and no new request: the pod stays for four cooldowns, and only the
    // end of the request lets it sleep.
    fx.caddy[1].request(&domain);
    assert_eq!(fx.peer_wake(1, "s-req").await.unwrap(), json!("started"));
    fx.wait_awake("s-req").await;
    fx.caddy[1].begin(&domain);
    fx.hold_one_pod(
        "s-req",
        cooldown * 4,
        "VZERO-002 sleep: with one request open and no new request",
    )
    .await;
    fx.caddy[1].end(&domain);
    fx.wait_asleep("s-req").await;

    // The control kept its pod throughout.
    control_stop.store(true, Ordering::Relaxed);
    let _ = control.await;
    let failures = control_failures.lock().unwrap().clone();
    assert!(
        failures.is_empty(),
        "control: an app with min=1 and the same cooldown keeps one pod: {failures:?}"
    );
    assert_eq!(fx.running("s-min1").len(), 1);
}

// ═══════════════════ VZERO-002: an ingress machine that sends no activity sample ═══════════════════

/// VZERO-002, the sentence only a simulated cluster observes: with two eligible ingress
/// machines, one of which sends no activity sample for the app, the app keeps one pod for three
/// cooldowns; when its samples resume with no request, the app reaches zero pods.
///
/// The sample is withheld by making that machine's Caddy metrics unreadable: its reporter then
/// sends nothing. In the first half the machine is silent from before the app exists, so no voter
/// has a sample of it (missing). In the second half it sends samples, then goes silent again, and
/// the app is woken only after `ACTIVITY_MAX_AGE_MS` really passed, so the last sample is stale.
#[tokio::test(flavor = "multi_thread", worker_threads = 6)]
async fn silent_ingress_machine() {
    let fx = Fx::start(174).await;
    let cooldown = Duration::from_millis(COOLDOWN);
    let app_id = "quiet";
    let domain = Fx::domain(app_id);
    // Machine 1's Caddy metrics cannot be read before the app exists, so no voter ever receives
    // a sample of machine 1 for it. Machine 0 reports every autoscale interval, with no request.
    fx.caddy[1].readable(false);
    fx.deploy_ok(vec![app(
        app_id,
        autoscale(0, 1, COOLDOWN, json!([cpu_rule()])),
        true,
        "1",
    )])
    .await;
    fx.wait_awake(app_id).await;
    // The cooldown from the deploy ends after one cooldown; the app must keep its pod for three
    // cooldowns more.
    fx.hold_one_pod(
        app_id,
        cooldown * 4,
        "VZERO-002 simulated: machine 1 sent no sample",
    )
    .await;

    // Machine 1's samples resume with no request: the app reaches zero pods.
    let resumed = Instant::now();
    fx.caddy[1].readable(true);
    fx.wait_asleep(app_id).await;
    println!(
        "samples of machine 1 resumed; zero pods {:?} later",
        resumed.elapsed()
    );

    // Stale, not only missing: machine 1 goes silent again. Its last sample is current for
    // ACTIVITY_MAX_AGE_MS; after that long the app is woken and must keep its pod although the
    // last sample says no request.
    fx.caddy[1].readable(false);
    let silent_since = Instant::now();
    let stale_after = Duration::from_millis(ACTIVITY_MAX_AGE_MS as u64) + Duration::from_secs(3);
    tokio::time::sleep(stale_after).await;
    assert!(silent_since.elapsed() > Duration::from_millis(ACTIVITY_MAX_AGE_MS as u64));
    assert!(
        fx.running(app_id).is_empty(),
        "the app stays at zero pods while nothing wakes it"
    );
    fx.caddy[0].request(&domain);
    assert_eq!(fx.peer_wake(1, app_id).await.unwrap(), json!("started"));
    fx.wait_awake(app_id).await;
    fx.hold_one_pod(
        app_id,
        cooldown * 4,
        "VZERO-002 simulated: the last sample of machine 1 is older than 60 s",
    )
    .await;
    fx.caddy[1].readable(true);
    fx.wait_asleep(app_id).await;
}
