//! VUSE-002 (docs/testing/1.2.3/daemon/rubrics/usage_webhook.csv): every record is delivered at
//! least once and counted once. Three tests, one cluster each, run one after another (a semaphore
//! of one) because the machine is shared:
//!
//! - `delivery_at_least_once_counted_once_over_ten_seeds`: the seeded scenario of the pass
//!   criteria, seeds 1 to 10 in a row. A cluster of 3 controllers (the three Raft voters) and 3
//!   workers on the real clock, `every` 10 s, `usage_batch_records` 5, `split_by` `account`; 12 apps
//!   over the three values `a`, `b`, `c` of `account` (four each) and one app without the label
//!   (`d-none`), each of 3 pods; the workers carry three different machine labels so that an app
//!   has up to three records per window. The receiver (HTTPS, in this process) answers `200`,
//!   answers `500` or reads the request and closes the connection without answering: by seed, 3 of
//!   every 10 requests fail (which 3, and which way, is a function of the seed and the request's
//!   arrival number), after a delay of 100 to 600 ms. It keeps every body. The leader is killed
//!   twice per seed, the first time while a request is in flight (the receiver holds the next
//!   request 2.5 s and the kill follows its arrival), the second at a time the seed draws; the
//!   killed node is started again each time. The scenario runs until at least 60 s and 20 retried
//!   deliveries have passed, then every app is stopped and, after quiescence, checks (1) to (6)
//!   are made. Each seed prints the seed and its counts.
//! - `failing_and_recovered_events_and_usage_test`: `usage.test()`, and `usage.delivery_failing`
//!   once and `usage.delivery_recovered` once with the failing threshold shortened to 15 s.
//! - `at_most_16_batches_in_flight`: the receiver holds every request 2 s and batches hold one
//!   record, so that more than 16 batches are waiting at each seal; the most requests in flight at
//!   once at the receiver is printed and asserted to be 16.
//!
//! Every test keeps going after a false observation and fails at the end with every observation
//! that was false. Each observation is a line starting `OBS`, `OK` or `FAIL`.

#![cfg(feature = "integration-faults")]

#[path = "support/connections_webhooks.rs"]
mod cw;
#[path = "support/machines.rs"]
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
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use support::v3::{invite_v3, wait_serving_v3};
use support::{Admin, Cluster, LONG, NodeOpts, Rng, SHORT, db, wait_until};

const MIB: u64 = 1 << 20;
const SECRET: &str = "vuse-002-signing-key-value";
const EVERY_MS: i64 = 10_000;
/// The batch size of the record: 5 records, by `usage_batch_records`.
const BATCH: usize = 5;
/// `usage_failing_after` of the events test.
const FAILING_AFTER_MS: i64 = 15_000;
/// How long the receiver holds the request the first kill follows (the daemons give a receiver
/// 3 s, `cw::hooks`).
const HOLD_MS: u64 = 2_500;
/// How long the receiver holds each request in the in-flight test.
const PARALLEL_HOLD_MS: u64 = 2_000;
/// The scenario runs at least this long (since the deploy) and until this many deliveries were
/// repeated.
const MIN_RUN_MS: u64 = 60_000;
const MIN_RETRIED: usize = 20;
const MAX_RUN_MS: u64 = 240_000;
/// Quiescence: a record that ends this long after the last pod stopped (three seals) was
/// delivered and nothing is undelivered. Every machine has reported past the last stop, and a seal
/// came after that and after the last accepted batch with a pod's usage: an app with an undelivered
/// batch gets no record until the next seal.
const QUIET_MS: i64 = 32_000;
/// So long the leader may take to commit an answer of the receiver: it stores several of them
/// at once, up to 1.2 s after the first.
const ACK_MS: i64 = 2_000;

/// One cluster at a time on a shared machine.
static CLUSTERS: tokio::sync::Semaphore = tokio::sync::Semaphore::const_new(1);

// ───────────────────────────────────────── the cluster ─────────────────────────────────────────

/// The daemons trust the receiver's certificate and may send to loopback; machines have no
/// allocatable room until their size is injected; batches of 5 records.
fn tweak_seeds(cfg: &mut NodeConfig) {
    cfg.reserve = mach::hidden();
    cw::hooks(cfg);
    cfg.usage_batch_records = BATCH as u32;
}

/// The failing threshold shortened to 15 s.
fn tweak_events(cfg: &mut NodeConfig) {
    cfg.reserve = mach::hidden();
    cw::hooks(cfg);
    cfg.usage_failing_after = Duration::from_millis(FAILING_AFTER_MS as u64);
}

/// One record per batch; `usage_parallel` stays at its default of 16.
fn tweak_parallel(cfg: &mut NodeConfig) {
    cfg.reserve = mach::hidden();
    cw::hooks(cfg);
    cfg.usage_batch_records = 1;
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
                name: format!("usage-delivery-{test_id}"),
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

    /// Through when the usage of each machine is in the cluster's state, as the leader has it.
    fn settled(&self) -> Vec<(String, i64)> {
        let read = || {
            let leader = self.leader_index()?;
            let c = db::open(&self.cluster.nodes[leader].cfg.state_db()).ok()?;
            let mut st = c
                .prepare("SELECT machine, settled_ms FROM usage_report")
                .ok()?;
            let rows = st.query_map([], |r| Ok((r.get(0)?, r.get(1)?))).ok()?;
            rows.collect::<Result<Vec<_>, _>>().ok()
        };
        read().unwrap_or_default()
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

    /// Starts a stopped-and-killed controller again and waits until it serves with a known
    /// leader.
    async fn restart(&mut self, idx: usize) {
        self.cluster.start(idx).await;
        wait_serving_v3(&self.cluster, idx, true).await;
    }

    /// Labels each worker with its own `rack` label; returns the worker ids and what the API
    /// reports for their allocatable `(cpu milli, memory bytes)`.
    async fn label_workers(&self) -> Vec<(String, i64, i64)> {
        let admin = self.api().await;
        let mut out = Vec::new();
        for i in 3..6 {
            let id = self.cluster.nodes[i].id().to_string();
            admin
                .post(
                    &format!("/v3/machines/{id}:label"),
                    json!({"labels": {"rack": format!("r{i}")}}),
                )
                .await
                .unwrap_or_else(|e| panic!("label machine {id}: {e}"));
            let m = admin.get(&format!("/v3/machines/{id}")).await.unwrap();
            let a = mach::four(&m["resources"])[1];
            out.push((id, a.0, a.1));
        }
        out
    }
}

// ───────────────────────────────────────── declarations ─────────────────────────────────────────

fn app(id: &str, scale: u32, cpu: f64, mem: u64, labels: Value) -> Value {
    json!({"kind": "app", "spec": {
        "id": id, "image": {"ref": format!("fixtures/{id}:1")}, "port": null, "scale": scale,
        "reserved_cpu": cpu, "reserved_memory": mem, "max_cpu": cpu * 2.0, "max_memory": mem * 2,
        "labels": labels, "stop_timeout": 1_000,
    }})
}

fn usage_webhook(url: &str) -> Value {
    json!({"kind": "usage_webhook", "spec": {
        "url": url, "secret": {"secret": "usage-key"}, "every": EVERY_MS, "split_by": "account",
    }})
}

async fn set_secret(admin: &Admin) {
    admin
        .put("/v3/secrets/usage-key", json!({"value": SECRET}))
        .await
        .unwrap_or_else(|e| panic!("set the usage secret: {e}"));
}

/// The 12 labelled apps (`d-a1` to `d-a4` of `account=a`, `d-b1`.. of `b`, `d-c1`.. of `c`) and
/// the one without the label (`d-none`, labels `env=prod` only), each of 3 pods of 0.25 core and
/// 64Mi.
fn apps() -> Vec<(String, Option<&'static str>)> {
    let mut v = Vec::new();
    for acct in ["a", "b", "c"] {
        for i in 1..=4 {
            v.push((format!("d-{acct}{i}"), Some(acct)));
        }
    }
    v.push(("d-none".to_string(), None));
    v
}

fn app_declarations() -> Vec<Value> {
    apps()
        .iter()
        .map(|(id, acct)| {
            let labels = match acct {
                Some(a) => json!({"account": a, "env": "prod"}),
                None => json!({"env": "prod"}),
            };
            app(id, 3, 0.25, 64 * MIB, labels)
        })
        .collect()
}

// ───────────────────────────────────────── observations ─────────────────────────────────────────

/// The observations of one run: each is printed, a false one is kept.
struct Obs {
    tag: String,
    fails: Vec<String>,
}

impl Obs {
    fn new(tag: impl Into<String>) -> Obs {
        Obs {
            tag: tag.into(),
            fails: Vec::new(),
        }
    }

    fn check(&mut self, ok: bool, what: impl Into<String>) {
        let what = format!("{} {}", self.tag, what.into());
        println!("{} {what}", if ok { "OK  " } else { "FAIL" });
        if !ok {
            self.fails.push(what);
        }
    }

    fn note(&self, what: impl AsRef<str>) {
        println!("OBS  {} {}", self.tag, what.as_ref());
    }
}

/// The receiver's decision for request number `n` of `seed`: `None` answers `200`, `Some(false)`
/// answers `500`, `Some(true)` reads the request and closes the connection. In every block of ten
/// consecutive requests (1 to 10, 11 to 20, ...) exactly three fail, at positions the seed
/// draws, each of the two ways with probability one half.
fn verdict(seed: u64, n: usize) -> Option<bool> {
    let block = (n - 1) / 10;
    let pos = (n - 1) % 10;
    let mut rng = Rng::new(seed.wrapping_mul(1_000_003).wrapping_add(block as u64));
    let mut perm: Vec<usize> = (0..10).collect();
    for i in (1..10).rev() {
        let j = rng.below(i as u64 + 1) as usize;
        perm.swap(i, j);
    }
    let rank = perm.iter().position(|p| *p == pos).unwrap();
    (rank < 3).then(|| Rng::new(seed ^ ((n as u64) << 20) ^ 0xC105E).chance(0.5))
}

/// How long the receiver takes over request `n` of `seed`: 100 to 599 ms.
fn delay_ms(seed: u64, n: usize) -> u64 {
    100 + Rng::new(seed ^ ((n as u64) << 24) ^ 0xD1).below(500)
}

fn is_2xx(r: &ur::Received) -> bool {
    matches!(r.answered, Some(ur::Answered::Status(s)) if (200..300).contains(&s))
}

fn is_failed(r: &ur::Received) -> bool {
    !is_2xx(r)
}

/// Number of requests the receiver has read and not yet decided on.
fn in_flight_now(rx: &ur::UsageReceiver) -> usize {
    rx.requests()
        .iter()
        .filter(|r| r.answered.is_none())
        .count()
}

/// The most requests in flight at once at the receiver, each request counted from its arrival to
/// the end of the delay the receiver put on it.
fn max_in_flight(reqs: &[ur::Received], delays: &BTreeMap<usize, u64>) -> usize {
    let Some(first) = reqs.iter().map(|r| r.at).min() else {
        return 0;
    };
    let mut events: Vec<(i64, i32)> = Vec::new();
    for r in reqs {
        let start = r.at.duration_since(first).as_micros() as i64;
        let end = start + 1_000 * delays.get(&r.n).copied().unwrap_or(0) as i64;
        events.push((start, 1));
        events.push((end, -1));
    }
    // An ending at the same instant as a start comes first.
    events.sort();
    let (mut now, mut peak) = (0i32, 0i32);
    for (_, d) in events {
        now += d;
        peak = peak.max(now);
    }
    peak as usize
}

/// `(cluster id, series, seq)` of a batch id `<cluster_id>.<series>.<seq>`.
fn parse_batch_id(id: &str) -> Option<(String, u64, u64)> {
    let mut parts = id.rsplitn(3, '.');
    let seq = parts.next()?.parse().ok()?;
    let series = parts.next()?.parse().ok()?;
    let cluster = parts.next()?.to_string();
    Some((cluster, series, seq))
}

fn median(v: &[i64]) -> i64 {
    let mut s = v.to_vec();
    s.sort();
    s.get(s.len() / 2).copied().unwrap_or(0)
}

/// A reading of `GET /v3/usage-webhook` on the leader.
#[derive(Clone, Debug)]
struct Sample {
    at_ms: i64,
    undelivered: i64,
    oldest: Option<i64>,
    last_error: Option<String>,
}

fn sample_of(v: &Value) -> Option<Sample> {
    Some(Sample {
        at_ms: now_ms(),
        undelivered: v["undelivered"].as_i64()?,
        oldest: v["oldest_undelivered"].as_i64(),
        last_error: v["last_error"].as_str().map(str::to_string),
    })
}

// ═══════════════════ the seeded scenario ═══════════════════

/// One leader kill.
#[derive(Debug)]
struct KillNote {
    old: usize,
    new: usize,
    hold: bool,
    held_n: usize,
    in_flight_before: usize,
    in_flight_after: usize,
    killed_at_ms: i64,
    elected_after_ms: i64,
    back_at_ms: i64,
}

struct Run {
    fx: Fx,
    rx: ur::UsageReceiver,
    hold: Arc<AtomicBool>,
    held: Arc<AtomicUsize>,
    delays: Arc<Mutex<BTreeMap<usize, u64>>>,
    samples: Vec<Sample>,
    leader_seq: Vec<usize>,
    kills: Vec<KillNote>,
}

impl Run {
    async fn start(seed: u64) -> Run {
        let fx = Fx::start(249, tweak_seeds).await;
        let rx = ur::UsageReceiver::start(cw::trusted_acceptor()).await;
        let hold = Arc::new(AtomicBool::new(false));
        let held = Arc::new(AtomicUsize::new(0));
        let delays = Arc::new(Mutex::new(BTreeMap::new()));
        {
            let (hold, held, delays) = (hold.clone(), held.clone(), delays.clone());
            rx.script(move |r| {
                let mut d = delay_ms(seed, r.n);
                if hold.swap(false, Ordering::SeqCst) {
                    d = HOLD_MS;
                    held.store(r.n, Ordering::SeqCst);
                }
                delays.lock().unwrap().insert(r.n, d);
                let reply = match verdict(seed, r.n) {
                    None => ur::Reply::status(200),
                    Some(false) => ur::Reply::status(500),
                    Some(true) => ur::Reply::close(),
                };
                reply.after(Duration::from_millis(d))
            });
        }
        Run {
            fx,
            rx,
            hold,
            held,
            delays,
            samples: Vec::new(),
            leader_seq: Vec::new(),
            kills: Vec::new(),
        }
    }

    /// One reading of the leader and of `GET /v3/usage-webhook`.
    async fn sample(&mut self) {
        let Some(l) = self.fx.leader_index() else {
            return;
        };
        if self.leader_seq.last() != Some(&l) {
            self.leader_seq.push(l);
        }
        let admin = self.fx.cluster.admin_of(l);
        if let Ok(Ok(v)) =
            tokio::time::timeout(Duration::from_secs(2), admin.get("/v3/usage-webhook")).await
            && let Some(s) = sample_of(&v)
        {
            self.samples.push(s);
        }
    }

    /// Sleeps `d`, reading `usage.get()` every 400 ms.
    async fn pump(&mut self, d: Duration) {
        let end = Instant::now() + d;
        loop {
            self.sample().await;
            let now = Instant::now();
            if now >= end {
                return;
            }
            tokio::time::sleep((end - now).min(Duration::from_millis(400))).await;
        }
    }

    /// When the receiver last accepted a batch with usage of pods.
    fn last_pods_accepted(&self) -> i64 {
        let delays = self.delays.lock().unwrap();
        self.rx
            .requests()
            .iter()
            .filter(|r| is_2xx(r))
            .filter(|r| {
                ur::Batch::parse(&r.body)
                    .is_ok_and(|b| b.records.iter().any(|r| r.kind != "machine"))
            })
            .map(|r| r.at_ms + delays.get(&r.n).map_or(0, |d| *d as i64))
            .max()
            .unwrap_or(0)
    }

    fn retried(&self) -> usize {
        let reqs = self.rx.requests();
        let ids: BTreeSet<String> = reqs.iter().filter_map(|r| r.batch_id()).collect();
        reqs.len().saturating_sub(ids.len())
    }

    /// Kills the leader, waits for the new one, starts the killed node again. With `hold` the
    /// receiver holds the next request for 2.5 s and the kill follows its arrival.
    async fn kill_leader(&mut self, hold: bool) {
        let old = self.fx.leader().await;
        let mut held_n = 0;
        if hold {
            self.held.store(0, Ordering::SeqCst);
            self.hold.store(true, Ordering::SeqCst);
            let end = Instant::now() + Duration::from_secs(40);
            let mut spins = 0u32;
            while Instant::now() < end {
                let n = self.held.load(Ordering::SeqCst);
                if n != 0 {
                    held_n = n;
                    break;
                }
                spins += 1;
                if spins % 25 == 0 {
                    self.sample().await;
                }
                tokio::time::sleep(Duration::from_millis(15)).await;
            }
            self.hold.store(false, Ordering::SeqCst);
        }
        let old = if self.fx.leader_index() == Some(old) {
            old
        } else {
            self.fx.leader().await
        };
        let in_flight_before = in_flight_now(&self.rx);
        let killed_at_ms = now_ms();
        let t = Instant::now();
        self.fx.cluster.kill(old).await;
        let in_flight_after = in_flight_now(&self.rx);
        let new = wait_until(LONG, "a new leader", || async {
            self.fx.leader_index().filter(|n| *n != old)
        })
        .await;
        let elected_after_ms = t.elapsed().as_millis() as i64;
        self.fx.restart(old).await;
        self.kills.push(KillNote {
            old,
            new,
            hold,
            held_n,
            in_flight_before,
            in_flight_after,
            killed_at_ms,
            elected_after_ms,
            back_at_ms: now_ms(),
        });
        self.sample().await;
    }
}

/// Runs one seed of the record's scenario and its checks (1) to (6); returns the observations
/// that were false.
async fn run_seed(seed: u64) -> Vec<String> {
    let mut o = Obs::new(format!("[seed {seed}]"));
    let mut rng = Rng::new(seed.wrapping_mul(0x51_7C_C1_B7).wrapping_add(99));
    let mut run = Run::start(seed).await;
    let admin = run.fx.api().await;
    let workers = run.fx.label_workers().await;
    set_secret(&admin).await;
    let mut resources = vec![usage_webhook(&run.rx.url)];
    resources.extend(app_declarations());
    let deployed_at = Instant::now();
    let deploy_ms = now_ms();
    run.fx.deploy(resources).await;
    o.note(format!(
        "deployed the webhook and {} apps at {deploy_ms}; workers {:?}",
        apps().len(),
        workers
    ));

    // The first kill, while a request is in flight; the second at a time the seed draws.
    let first_at = 14_000 + rng.below(6_000);
    let gap_after_first = 4_000 + rng.below(9_000);
    run.pump(Duration::from_millis(first_at)).await;
    run.kill_leader(true).await;
    run.pump(Duration::from_millis(gap_after_first)).await;
    run.kill_leader(false).await;
    for k in &run.kills {
        o.note(format!(
            "leader kill: node {} was leader, {} made leader {} ms after the kill began; first kill (request held) {}, request {} held; in flight at the receiver {} just before the kill and {} just after; node {} started again by {} ms after the kill",
            k.old, k.new, k.elected_after_ms, k.hold, k.held_n, k.in_flight_before, k.in_flight_after, k.old, k.back_at_ms - k.killed_at_ms
        ));
    }
    // Keep going until the run has lasted long enough and enough deliveries were repeated.
    while deployed_at.elapsed() < Duration::from_millis(MIN_RUN_MS) || run.retried() < MIN_RETRIED {
        if deployed_at.elapsed() > Duration::from_millis(MAX_RUN_MS) {
            o.note(format!(
                "the run stopped at {} s with {} retried deliveries",
                deployed_at.elapsed().as_secs(),
                run.retried()
            ));
            break;
        }
        run.pump(Duration::from_secs(1)).await;
    }
    o.note(format!(
        "{} s after the deploy: {} requests, {} retried deliveries; stopping the apps",
        deployed_at.elapsed().as_secs(),
        run.rx.count(),
        run.retried()
    ));

    // Stop everything and wait for quiescence.
    let stop_req_ms = now_ms();
    for (id, _) in apps() {
        run.fx
            .api()
            .await
            .post(&format!("/v3/apps/{id}:stop"), json!({}))
            .await
            .unwrap_or_else(|e| panic!("stop {id}: {e}"));
    }
    let stopped_after = deployed_at.elapsed();
    let expected_pods = apps().len() * 3;
    let lives = wait_until(LONG, "every pod stopped", || async {
        let l = ur::pod_lives(&ur::pod_events(&run.fx.api().await).await);
        (l.len() >= expected_pods && l.iter().all(|l| l.stopped.is_some())).then_some(l)
    })
    .await;
    let last_stop = lives.iter().filter_map(|l| l.stopped).max().unwrap();
    let end = Instant::now() + Duration::from_secs(300);
    let machines: BTreeSet<String> = lives.iter().map(|l| l.machine.clone()).collect();
    // When a machine's report from after the last stop was first seen in the cluster's state.
    let mut reported: BTreeMap<String, i64> = BTreeMap::new();
    let quiet = loop {
        // Both read before the sample of what is undelivered, so that it is not older than the seal.
        let newest_end = ur::unique_batches(&run.rx.requests())
            .ok()
            .and_then(|b| b.iter().flat_map(|b| b.records.iter().map(|r| r.end)).max());
        let accepted = run.last_pods_accepted();
        run.pump(Duration::from_millis(500)).await;
        for (machine, settled) in run.fx.settled() {
            if settled >= last_stop && machines.contains(&machine) {
                reported.entry(machine).or_insert_with(now_ms);
            }
        }
        let undelivered = run.samples.last().map(|s| s.undelivered);
        // Every seal has a record of the machines' capacity, which ends at it.
        let sealed_since = |at: i64| newest_end.is_some_and(|e| e >= at);
        if sealed_since(last_stop + QUIET_MS)
            && undelivered == Some(0)
            && now_ms() >= last_stop + QUIET_MS
            && machines
                .iter()
                .all(|m| reported.get(m).is_some_and(|at| sealed_since(*at)))
            && sealed_since(accepted + ACK_MS)
        {
            break true;
        }
        if Instant::now() > end {
            break false;
        }
    };
    o.note(format!(
        "apps stopped {} s after the deploy; quiescence reached {} s after the deploy",
        stopped_after.as_secs(),
        deployed_at.elapsed().as_secs()
    ));
    let late: Vec<String> = machines
        .iter()
        .map(|m| match reported.get(m) {
            Some(at) => format!("{m} {:.1} s", (at - last_stop) as f64 / 1000.0),
            None => format!("{m} never"),
        })
        .collect();
    let last_usage = ur::unique_batches(&run.rx.requests())
        .unwrap_or_default()
        .iter()
        .filter(|b| b.records.iter().any(|r| r.kind != "machine"))
        .map(|b| b.first_at_ms)
        .max()
        .unwrap_or(last_stop);
    o.note(format!(
        "how late after the last stop: each machine's report {late:?}; the last batch with usage of pods sent {:.1} s, accepted {:.1} s",
        (last_usage - last_stop) as f64 / 1000.0,
        (run.last_pods_accepted() - last_stop) as f64 / 1000.0
    ));
    o.check(
        quiet,
        format!(
            "quiescence: every pod stopped (last stop {}), a seal 32 s after it was delivered and usage.get() says 0 undelivered, within 300 s",
            last_stop - deploy_ms
        ),
    );
    o.check(
        machines.iter().all(|m| {
            reported
                .get(m)
                .is_some_and(|at| *at <= last_stop + QUIET_MS)
        }),
        format!("each machine's report from after the last stop came within 32 s of it {late:?}"),
    );
    let status = run.fx.api().await.get("/v3/usage-webhook").await;
    o.note(format!("GET /v3/usage-webhook at the end: {status:?}"));

    // ───────────── what arrived ─────────────
    let reqs = run.rx.requests();
    let delays = run.delays.lock().unwrap().clone();
    let batches = match ur::unique_batches(&reqs) {
        Ok(b) => b,
        Err(e) => {
            o.check(false, format!("every body parses as a batch: {e}"));
            return o.fails;
        }
    };
    let acked_reqs: Vec<ur::Received> = reqs.iter().filter(|r| is_2xx(r)).cloned().collect();
    let acked = ur::unique_batches(&acked_reqs).expect("bodies parse");
    let records: usize = batches.iter().map(|b| b.records.len()).sum();
    let failed: Vec<&ur::Received> = reqs.iter().filter(|r| is_failed(r)).collect();
    let n500 = failed
        .iter()
        .filter(|r| matches!(r.answered, Some(ur::Answered::Status(_))))
        .count();
    let nclosed = failed
        .iter()
        .filter(|r| r.answered == Some(ur::Answered::Closed))
        .count();
    let undecided = reqs.iter().filter(|r| r.answered.is_none()).count();
    let retried = reqs.len() - batches.len();
    let leader_changes_planned = run.kills.iter().filter(|k| k.old != k.new).count();
    let leader_changes_seen = run.leader_seq.len().saturating_sub(1);
    let at5 = batches.iter().filter(|b| b.records.len() == BATCH).count();
    let max_records = batches.iter().map(|b| b.records.len()).max().unwrap_or(0);
    let peak = max_in_flight(&reqs, &delays);
    println!(
        "SEED {seed}: requests {}, unique batches {}, retried deliveries {retried}, failed answers {} (500: {n500}, closed unanswered: {nclosed}; {:.1} % of requests), unanswered at the end {undecided}, leader changes {leader_changes_planned} (kills; leaders seen in order {:?}), unique records {records}, batches of {BATCH} records {at5}, most records in a batch {max_records}, most requests in flight at the receiver {peak}",
        reqs.len(),
        batches.len(),
        failed.len(),
        100.0 * failed.len() as f64 / reqs.len().max(1) as f64,
        run.leader_seq
    );

    // (1) every id was received at least once; bodies under one id are byte for byte the same.
    let ids: Vec<(String, u64, u64)> = batches
        .iter()
        .filter_map(|b| parse_batch_id(&b.id))
        .collect();
    o.check(
        ids.len() == batches.len(),
        format!(
            "(1) every batch id has the form <cluster_id>.<series>.<seq> ({} of {})",
            ids.len(),
            batches.len()
        ),
    );
    let clusters: BTreeSet<&str> = ids.iter().map(|i| i.0.as_str()).collect();
    let series: BTreeSet<u64> = ids.iter().map(|i| i.1).collect();
    let seqs: BTreeSet<u64> = ids.iter().map(|i| i.2).collect();
    let (lo, hi) = (
        seqs.iter().next().copied().unwrap_or(0),
        seqs.iter().next_back().copied().unwrap_or(0),
    );
    let missing: Vec<u64> = (lo..=hi).filter(|s| !seqs.contains(s)).collect();
    o.check(
        clusters.len() == 1
            && batches.iter().all(|b| Some(b.cluster_id.as_str()) == clusters.iter().next().copied())
            && series.len() == 1
            && missing.is_empty()
            && !seqs.is_empty(),
        format!(
            "(1) every id was received at least once: one cluster {clusters:?}, series {series:?}, seq {lo} to {hi} with no seq missing ({} distinct ids, missing {missing:?})",
            seqs.len()
        ),
    );
    let bad_record_ids: Vec<String> = batches
        .iter()
        .flat_map(|b| {
            b.records
                .iter()
                .enumerate()
                .filter(|(i, r)| r.id != format!("{}.{i}", b.id))
                .map(|(_, r)| r.id.clone())
        })
        .collect();
    o.check(
        bad_record_ids.is_empty(),
        format!("(1) each record id is <batch id>.<index in records> {bad_record_ids:?}"),
    );
    let conflicts = ur::id_body_conflicts(&reqs);
    o.check(
        conflicts.is_empty(),
        format!("(1) all bodies received under one id are byte for byte the same ({retried} repeated deliveries) {conflicts:?}"),
    );
    let bad_sig: Vec<String> = reqs
        .iter()
        .filter_map(|r| {
            r.verifies(SECRET, 3_600_000)
                .err()
                .map(|e| format!("request {}: {e}", r.n))
        })
        .collect();
    let off_t: Vec<String> = reqs
        .iter()
        .filter_map(|r| {
            let t = r.signed_at()?;
            ((t - r.at_ms).abs() > 5_000)
                .then(|| format!("request {}: t={t}, arrival {}", r.n, r.at_ms))
        })
        .collect();
    o.check(
        bad_sig.is_empty() && off_t.is_empty(),
        format!(
            "(1) every request's X-NCA-Signature verifies under the declared secret and its t is within 5 s of the arrival {bad_sig:?} {off_t:?}"
        ),
    );
    let mut t_per_id: BTreeMap<String, BTreeSet<i64>> = BTreeMap::new();
    for r in &reqs {
        if let (Some(id), Some(t)) = (r.batch_id(), r.signed_at()) {
            t_per_id.entry(id).or_default().insert(t);
        }
    }
    let repeated_ids = batches.iter().filter(|b| b.attempts > 1).count();
    let repeated_with_new_t = batches
        .iter()
        .filter(|b| b.attempts > 1)
        .filter(|b| t_per_id.get(&b.id).is_some_and(|s| s.len() > 1))
        .count();
    o.note(format!(
        "{repeated_ids} ids were received more than once (most attempts {}); {repeated_with_new_t} of them carry a different t on some attempt",
        batches.iter().map(|b| b.attempts).max().unwrap_or(0)
    ));

    // (2) after deduplicating on id, the sums equal the oracle. The receiver counts what it
    // acknowledged (answered 2xx): that is the set a receiver that records a batch only when it
    // answers 2xx has counted. The same is also computed over every body it read.
    let mut intervals = 0;
    for (label, set) in [
        ("acknowledged (2xx) bodies", &acked),
        ("every body read", &batches),
    ] {
        let mut bad = Vec::new();
        let mut n_ok = 0;
        for (id, _) in apps() {
            let exp = ur::expected(&lives, &id, 250, 64 * MIB, None, None);
            intervals = exp.intervals;
            if exp.intervals != 3 {
                bad.push(format!(
                    "{id}: {} pod intervals in the event log",
                    exp.intervals
                ));
            }
            let got = ur::sums_of(set, "app", &id);
            for line in ur::check_sums(&got, &exp, 250, 64 * MIB) {
                if line.ok {
                    n_ok += 1;
                } else {
                    bad.push(format!("{id} {line}"));
                }
            }
        }
        o.check(
            bad.is_empty(),
            format!(
                "(2) over the {label}, deduplicated on id: pod_ms, cpu_reserved_core_ms and memory_reserved_mib_ms of each of the 13 apps ({intervals} pod intervals each) are within 25 ms per pod interval of the event log ({n_ok} of 39 sums) {bad:?}"
            ),
        );
    }
    {
        // The largest difference seen, for the evidence note.
        let mut max_diff = (0.0f64, String::new());
        let mut total = (0i64, 0.0f64);
        for (id, _) in apps() {
            let exp = ur::expected(&lives, &id, 250, 64 * MIB, None, None);
            let got = ur::sums_of(&acked, "app", &id);
            for line in ur::check_sums(&got, &exp, 250, 64 * MIB) {
                let d = (line.got as f64 - line.want).abs();
                if line.key == "pod_ms" {
                    total.0 += line.got;
                    total.1 += line.want;
                }
                if d > max_diff.0 {
                    max_diff = (d, format!("{id} {line}"));
                }
            }
        }
        o.note(format!(
            "(2) over the 13 apps pod_ms {} against {} in the event log; largest difference {:.1}: {}",
            total.0, total.1, max_diff.0, max_diff.1
        ));
    }
    // Machines: a record's capacity is the allocatable times `end - start`, and (4) holds, so
    // nothing of a machine is counted twice or lost.
    let mut machine_bad = Vec::new();
    let mut machine_records = 0;
    for (id, cpu_milli, mem_bytes) in &workers {
        let recs = ur::records_of(&acked, "machine", id);
        machine_records += recs.len();
        for r in recs {
            let ms = r.end - r.start;
            let (cpu, mem) = (cpu_milli * ms / 1000, mem_bytes * ms / MIB as i64);
            if r.get("cpu_capacity_core_ms") != cpu || r.get("memory_capacity_mib_ms") != mem {
                machine_bad.push(format!(
                    "{} {ms} ms: cpu_capacity_core_ms {} (want {cpu}), memory_capacity_mib_ms {} (want {mem})",
                    r.id,
                    r.get("cpu_capacity_core_ms"),
                    r.get("memory_capacity_mib_ms")
                ));
            }
        }
    }
    o.check(
        machine_bad.is_empty() && machine_records > 0,
        format!("(2) each of the {machine_records} acknowledged machine records holds capacity equal to allocatable times end - start {machine_bad:?}"),
    );
    let machine_gaps: Vec<String> = ur::continuity_problems_by_time(&acked)
        .into_iter()
        .filter(|l| l.starts_with("machine"))
        .collect();
    o.check(
        machine_gaps.is_empty(),
        format!("(2) the acknowledged machine records are continuous: no machine time is missing or counted twice {machine_gaps:?}"),
    );

    // (3) at most 5 records, one value of `account` per batch, `split` names it, the app without
    // the label only in batches whose split is null.
    let mut big = Vec::new();
    let mut mixed = Vec::new();
    let mut wrong_split = Vec::new();
    let mut none_in_labelled = Vec::new();
    let mut splits_seen: BTreeSet<Option<String>> = BTreeSet::new();
    for b in &batches {
        splits_seen.insert(b.split.clone());
        if b.records.len() > BATCH || b.records.is_empty() {
            big.push(format!("{}: {} records", b.id, b.records.len()));
        }
        let values: BTreeSet<Option<&String>> =
            b.records.iter().map(|r| r.labels.get("account")).collect();
        if values.len() > 1 {
            mixed.push(format!("{}: {values:?}", b.id));
        }
        let only = values.iter().next().copied().flatten().cloned();
        if values.len() == 1 && only != b.split {
            wrong_split.push(format!(
                "{}: split {:?}, records carry {only:?}",
                b.id, b.split
            ));
        }
        if b.split.is_some()
            && b.records
                .iter()
                .any(|r| r.resource_id == "d-none" || r.kind == "machine")
        {
            none_in_labelled.push(b.id.clone());
        }
    }
    let none_records: Vec<&ur::Record> = batches
        .iter()
        .flat_map(|b| &b.records)
        .filter(|r| r.kind == "app" && r.resource_id == "d-none")
        .collect();
    let none_in_split: Vec<String> = batches
        .iter()
        .filter(|b| b.split.is_none())
        .flat_map(|b| b.records.iter())
        .filter(|r| r.labels.contains_key("account"))
        .map(|r| r.id.clone())
        .collect();
    o.check(
        big.is_empty(),
        format!("(3) no batch holds more than {BATCH} records (most {max_records}; {at5} batches hold exactly {BATCH}) {big:?}"),
    );
    o.check(
        mixed.is_empty() && wrong_split.is_empty(),
        format!("(3) no batch holds two values of account and split names the one value its records carry {mixed:?} {wrong_split:?}"),
    );
    o.check(
        none_in_labelled.is_empty() && none_in_split.is_empty() && !none_records.is_empty(),
        format!(
            "(3) the app without the label ({} records) is only in batches whose split is null; batches whose split is null hold no record with the label {none_in_labelled:?} {none_in_split:?}",
            none_records.len()
        ),
    );
    o.check(
        splits_seen
            == BTreeSet::from([
                None,
                Some("a".to_string()),
                Some("b".to_string()),
                Some("c".to_string()),
            ]),
        format!("(3) the batches' split values are null, a, b and c {splits_seen:?}"),
    );
    o.check(
        at5 > 0,
        format!(
            "(3) the shortened batch size was reached: {at5} batches hold exactly {BATCH} records"
        ),
    );

    // (4) per resource, in order of arrival, start equals the end of the one before.
    let arrival = ur::continuity_problems(&batches);
    let by_time = ur::continuity_problems_by_time(&batches);
    o.note(format!(
        "(4) in order of time {} violation(s); in order of arrival {} violation(s)",
        by_time.len(),
        arrival.len()
    ));
    o.check(
        arrival.is_empty(),
        format!("(4) for each resource, in order of arrival, each record's start equals the end of the one before {arrival:?}"),
    );
    if !arrival.is_empty() {
        // Exact records for the finding: arrival numbers, ids, start, end.
        let mut detail = Vec::new();
        for line in &arrival {
            detail.push(line.clone());
        }
        o.note(format!("(4) the violations in full: {detail:#?}"));
        for b in &batches {
            for r in &b.records {
                if arrival.iter().any(|l| l.contains(&r.id)) {
                    o.note(format!(
                        "(4) record {} {} {} labels {:?} machine {:?} [{}, {}] in batch {} (split {:?}, first arrival {} at {}, {} attempts)",
                        r.id, r.kind, r.resource_id, r.labels, r.machine_labels, r.start, r.end,
                        b.id, b.split, b.first_n, b.first_at_ms, b.attempts
                    ));
                }
            }
        }
        o.note(format!(
            "(4) kills: {:?}",
            run.kills
                .iter()
                .map(|k| (k.old, k.new, k.killed_at_ms, k.back_at_ms))
                .collect::<Vec<_>>()
        ));
    }
    {
        // Where the series of (4) break: each window with no record, which series lack it, and
        // what happened in it.
        let mut windows: BTreeMap<(i64, i64), BTreeSet<String>> = BTreeMap::new();
        let mut last: BTreeMap<ur::Series, i64> = BTreeMap::new();
        for r in ur::records_in_order(&batches) {
            if let Some(prev) = last.get(&r.series())
                && *prev != r.start
            {
                windows
                    .entry((*prev, r.start))
                    .or_default()
                    .insert(format!("{} {:?}", r.kind, r.machine_labels));
            }
            last.insert(r.series(), r.end);
        }
        for ((from, to), racks) in &windows {
            let kills_in: Vec<(usize, i64)> = run
                .kills
                .iter()
                .filter(|k| k.killed_at_ms <= *to && k.back_at_ms >= *from)
                .map(|k| (k.old, k.killed_at_ms - deploy_ms))
                .collect();
            let series_with: BTreeSet<String> = racks
                .iter()
                .map(|r| r.split(' ').skip(2).collect::<Vec<_>>().join(" "))
                .collect();
            o.note(format!(
                "(4) a window with no record in {} series: [{}, {}] ms after the deploy ({} ms), machine labels {series_with:?}; leader kills inside it {kills_in:?}; the stop was requested at {} ms and the last pod stopped at {} ms after the deploy",
                racks.len(),
                from - deploy_ms,
                to - deploy_ms,
                to - from,
                stop_req_ms - deploy_ms,
                last_stop - deploy_ms
            ));
        }
        // What the missing window cost: per app, the pod_ms short of the event log, by the
        // machine of each pod.
        let mut short: Vec<String> = Vec::new();
        for (id, _) in apps() {
            let exp = ur::expected(&lives, &id, 250, 64 * MIB, None, None);
            let got = ur::sums_of(&acked, "app", &id)
                .get("pod_ms")
                .copied()
                .unwrap_or(0);
            if (got - exp.pod_ms).abs() > 75 {
                let pods: Vec<String> = lives
                    .iter()
                    .filter(|l| l.app == id)
                    .map(|l| {
                        format!(
                            "{} on {} placed {} stopped {:?}",
                            l.pod,
                            l.machine,
                            l.placed - deploy_ms,
                            l.stopped.map(|t| t - deploy_ms)
                        )
                    })
                    .collect();
                let recs: Vec<String> = ur::records_of(&acked, "app", &id)
                    .iter()
                    .rev()
                    .take(8)
                    .map(|r| {
                        format!(
                            "{} {:?} [{}, {}] pod_ms {}",
                            r.id.rsplit('.').take(2).collect::<Vec<_>>().join("/"),
                            r.machine_labels,
                            r.start - deploy_ms,
                            r.end - deploy_ms,
                            r.get("pod_ms")
                        )
                    })
                    .collect();
                short.push(format!(
                    "{id}: pod_ms {got} against {} (short {}); pods {pods:?}; its last records (newest first) {recs:?}",
                    exp.pod_ms,
                    exp.pod_ms - got
                ));
            }
        }
        if !short.is_empty() {
            for l in &short {
                o.note(format!("(2) {l}"));
            }
            // Does the missing usage arrive later?
            run.pump(Duration::from_secs(45)).await;
            let later = ur::unique_batches(&run.rx.requests()).expect("bodies parse");
            let later_acked: Vec<ur::Received> = run
                .rx
                .requests()
                .into_iter()
                .filter(|r| is_2xx(r))
                .collect();
            let later_acked = ur::unique_batches(&later_acked).expect("bodies parse");
            let mut still = 0;
            let mut total_short = 0i64;
            for (id, _) in apps() {
                let exp = ur::expected(&lives, &id, 250, 64 * MIB, None, None);
                let got = ur::sums_of(&later_acked, "app", &id)
                    .get("pod_ms")
                    .copied()
                    .unwrap_or(0);
                if (got - exp.pod_ms).abs() > 75 {
                    still += 1;
                    total_short += exp.pod_ms - got;
                }
            }
            o.note(format!(
                "(2) 45 s later ({} batches now against {}): {still} apps still short, {total_short} pod_ms short in all",
                later.len(),
                batches.len()
            ));
        }
    }
    let zeros = ur::zero_usage_problems(&batches);
    o.check(
        zeros.is_empty(),
        format!("no record is empty, holds a zero or ends before it starts {zeros:?}"),
    );

    // (5) at least 20 retried deliveries and 2 leader changes.
    o.check(
        retried >= MIN_RETRIED,
        format!("(5) at least {MIN_RETRIED} retried deliveries happened: {retried} ({} requests carrying {} ids; {} failed answers)", reqs.len(), batches.len(), failed.len()),
    );
    o.check(
        leader_changes_planned >= 2 && leader_changes_seen >= 2,
        format!(
            "(5) at least 2 leader changes happened: {leader_changes_planned} killed leaders replaced by another node; {leader_changes_seen} changes of leader seen by polling (leaders in order {:?})",
            run.leader_seq
        ),
    );
    o.check(
        run.kills
            .first()
            .is_some_and(|k| k.hold && k.held_n != 0 && k.in_flight_before >= 1),
        format!(
            "the first kill came with a request in flight at the receiver {:?}",
            run.kills.first()
        ),
    );
    let scheduled: usize = (1..=reqs.len())
        .filter(|n| verdict(seed, *n).is_some())
        .count();
    let not_as_scheduled: Vec<String> = reqs
        .iter()
        .filter(|r| match (&r.answered, verdict(seed, r.n)) {
            (None, _) => false,
            (Some(ur::Answered::Status(200)), None) => false,
            (Some(ur::Answered::Status(500)), Some(false)) => false,
            (Some(ur::Answered::Closed), Some(true)) => false,
            _ => true,
        })
        .map(|r| {
            format!(
                "request {}: answered {:?}, schedule {:?}",
                r.n,
                r.answered,
                verdict(seed, r.n)
            )
        })
        .collect();
    let scheduled_share = scheduled as f64 / reqs.len().max(1) as f64;
    o.check(
        not_as_scheduled.is_empty()
            && (0.25..=0.35).contains(&scheduled_share)
            && n500 > 0
            && nclosed > 0,
        format!(
            "the receiver answered as its schedule says and the schedule fails {:.1} % of the {} requests (500 answered: {n500}, closed unanswered: {nclosed}, 200 answered: {}, never answered because the leader that sent them was killed: {undecided}) {not_as_scheduled:?}",
            100.0 * scheduled_share,
            reqs.len(),
            reqs.iter().filter(|r| is_2xx(r)).count()
        ),
    );

    // (6) usage.get(): 0 undelivered at the end, a last error while the receiver was failing.
    let end_status = status.ok();
    o.check(
        end_status.as_ref().is_some_and(|s| {
            s["undelivered"] == 0 && s["oldest_undelivered"].is_null() && s["last_error"].is_null()
        }),
        format!("(6) usage.get() at the end reports 0 undelivered, no oldest and no last error {end_status:?}"),
    );
    let with_error: Vec<&Sample> = run
        .samples
        .iter()
        .filter(|s| s.last_error.is_some())
        .collect();
    let errors: BTreeSet<String> = with_error
        .iter()
        .filter_map(|s| s.last_error.clone())
        .collect();
    let max_undelivered = run.samples.iter().map(|s| s.undelivered).max().unwrap_or(0);
    let inconsistent: Vec<String> = run
        .samples
        .iter()
        .filter(|s| (s.undelivered > 0) != s.oldest.is_some())
        .map(|s| format!("{s:?}"))
        .collect();
    o.check(
        !with_error.is_empty() && errors.iter().all(|e| !e.is_empty() && e.chars().count() <= 200),
        format!(
            "(6) usage.get() reported a last error while the receiver was failing: {} of {} readings carried one; distinct values {errors:?}",
            with_error.len(),
            run.samples.len()
        ),
    );
    // Every reading taken within 2 s after a failed answer, while the cluster has a batch the
    // receiver failed on still not acknowledged, is printed.
    o.note(format!(
        "(6) most batches undelivered in a reading {max_undelivered}; readings with a batch undelivered {}; readings where undelivered > 0 and oldest_undelivered is null or the reverse: {}",
        run.samples.iter().filter(|s| s.undelivered > 0).count(),
        inconsistent.len()
    ));
    o.check(
        inconsistent.is_empty(),
        format!(
            "(6) oldest_undelivered is set exactly when batches are undelivered {inconsistent:?}"
        ),
    );
    let first_error_after_failure = failed.first().and_then(|f| {
        run.samples
            .iter()
            .find(|s| s.at_ms >= f.at_ms && s.last_error.is_some())
            .map(|s| (s.at_ms - f.at_ms, s.last_error.clone()))
    });
    o.note(format!(
        "(6) first failed answer at request {} ({} ms after the deploy); first reading with a last error after it: {first_error_after_failure:?}",
        failed.first().map_or(0, |f| f.n),
        failed.first().map_or(0, |f| f.at_ms - deploy_ms)
    ));

    // The backoff between attempts of one id, as far as the scenario shows it.
    let mut by_id: BTreeMap<String, Vec<&ur::Received>> = BTreeMap::new();
    for r in &reqs {
        if let Some(id) = r.batch_id() {
            by_id.entry(id).or_default().push(r);
        }
    }
    let mut waits: BTreeMap<usize, Vec<i64>> = BTreeMap::new();
    let (mut short_woken, mut short_other, mut over_kill) = (0, 0, 0);
    let done_at =
        |r: &ur::Received| r.at + Duration::from_millis(delays.get(&r.n).copied().unwrap_or(0));
    for (id, rs) in by_id.iter().filter(|(_, v)| v.len() > 1) {
        for (k, w) in rs.windows(2).enumerate() {
            let held = delays.get(&w[0].n).copied().unwrap_or(0) as i64;
            let wait = w[1].at.duration_since(w[0].at).as_millis() as i64 - held;
            let spans_kill = run
                .kills
                .iter()
                .any(|kn| w[0].at_ms <= kn.back_at_ms && w[1].at_ms >= kn.killed_at_ms);
            if spans_kill {
                over_kill += 1;
                continue;
            }
            waits.entry(k + 1).or_default().push(wait);
            if wait < 1_000 {
                // Another batch acknowledged between the end of the failed attempt and this one.
                let woken = reqs.iter().any(|x| {
                    is_2xx(x)
                        && done_at(x) > done_at(w[0])
                        && done_at(x) <= w[1].at + Duration::from_millis(50)
                });
                if woken {
                    short_woken += 1;
                } else {
                    short_other += 1;
                    o.note(format!(
                        "backoff: batch {id} attempt {} (request {}, answered {:?}) was followed by attempt {} (request {}) after {wait} ms with no other 200 completing in between; elections seen: leaders {:?}",
                        k + 1, w[0].n, w[0].answered, k + 2, w[1].n, run.leader_seq
                    ));
                }
            }
        }
    }
    for (k, v) in &waits {
        o.note(format!(
            "backoff: wait before repeat attempt {} (gap between arrivals minus the receiver's delay on the failed one): {} cases, min {} ms, median {} ms, max {} ms",
            k + 1,
            v.len(),
            v.iter().min().unwrap(),
            median(v),
            v.iter().max().unwrap()
        ));
    }
    o.note(format!(
        "backoff: {short_woken} waits shorter than 1 s with another batch acknowledged in between, {short_other} shorter than 1 s without one, {over_kill} repeats across a leader kill left out"
    ));
    o.note(format!(
        "the nodes after the run: leaders in order {:?}; killed {:?}",
        run.leader_seq,
        run.kills.iter().map(|k| k.old).collect::<Vec<_>>()
    ));
    o.fails
}

/// VUSE-002, the seeded scenario of the pass criteria, seeds 1 to 10 one after another.
#[tokio::test(flavor = "multi_thread", worker_threads = 6)]
async fn delivery_at_least_once_counted_once_over_ten_seeds() {
    let mut fails: Vec<String> = Vec::new();
    // The record's ten seeds. `VUSE002_SEEDS=1,2` runs only those (used for the negative control).
    let seeds: Vec<u64> = match std::env::var("VUSE002_SEEDS") {
        Ok(v) => v.split(',').filter_map(|s| s.trim().parse().ok()).collect(),
        Err(_) => (1..=10).collect(),
    };
    for seed in seeds {
        let started = Instant::now();
        println!("===== SEED {seed} =====");
        match tokio::spawn(run_seed(seed)).await {
            Ok(f) => {
                println!(
                    "===== SEED {seed} done in {:.0} s: {} false observation(s) =====",
                    started.elapsed().as_secs_f64(),
                    f.len()
                );
                fails.extend(f);
            }
            Err(e) => {
                println!("===== SEED {seed} panicked: {e} =====");
                fails.push(format!("[seed {seed}] the run panicked: {e}"));
            }
        }
    }
    assert!(
        fails.is_empty(),
        "VUSE-002: {} observation(s) were false:\n{}",
        fails.len(),
        fails.join("\n")
    );
}

// ═══════════════════ usage.test() and the events ═══════════════════

const PYTHON: &str = r#"
import sys, json
sys.path.insert(0, sys.argv[1])
from nabedra_container_apps import webhook
body = open(sys.argv[2], "rb").read()
sig = open(sys.argv[3]).read().strip()
headers = {"X-NCA-Signature": sig, "Content-Type": "application/json"}
batch = webhook.verify_usage(body, headers, secret=sys.argv[4], max_skew="1h")
print(json.dumps({"id": batch.id, "cluster_id": batch.cluster_id, "split": batch.split, "records": len(batch.records)}))
"#;

fn events_of(events: &[Value], ty: &str) -> Vec<Value> {
    events.iter().filter(|e| e["type"] == ty).cloned().collect()
}

/// `usage.test()` sends one signed batch with no records; with the failing threshold at 15 s,
/// a receiver that fails for longer gets exactly one `usage.delivery_failing`, and exactly one
/// `usage.delivery_recovered` follows the next `200`.
#[tokio::test(flavor = "multi_thread", worker_threads = 6)]
async fn failing_and_recovered_events_and_usage_test() {
    let fx = Fx::start(250, tweak_events).await;
    let mut o = Obs::new("[events]");
    let rx = ur::UsageReceiver::start(cw::trusted_acceptor()).await;
    let admin = fx.api().await;
    set_secret(&admin).await;
    fx.deploy(vec![
        usage_webhook(&rx.url),
        app("ev-a", 2, 0.25, 64 * MIB, json!({"account": "a"})),
        app("ev-n", 1, 0.25, 64 * MIB, json!({"env": "prod"})),
    ])
    .await;
    let deployed = now_ms();

    // usage.test(): one signed batch with no records.
    let before = rx.count();
    let answer = admin
        .post("/v3/usage-webhook:test", json!({}))
        .await
        .unwrap_or_else(|e| panic!("POST /v3/usage-webhook:test: {e}"));
    o.note(format!("POST /v3/usage-webhook:test answered {answer}"));
    let new: Vec<ur::Received> = rx.requests().into_iter().skip(before).collect();
    let tests: Vec<&ur::Received> = new
        .iter()
        .filter(|r| r.batch_id().is_some_and(|id| id.contains(".test.")))
        .collect();
    o.check(
        answer["ok"] == true && tests.len() == 1,
        format!(
            "usage.test() answers ok and the receiver got exactly one test request ({} requests carrying a test id, {} new requests)",
            tests.len(),
            new.len()
        ),
    );
    if let Some(t) = tests.first() {
        let batch = ur::Batch::parse(&t.body).expect("test body parses");
        let (cluster, series_word, stamp) = {
            let mut p = batch.id.rsplitn(3, '.');
            let stamp = p.next().unwrap_or("").to_string();
            let word = p.next().unwrap_or("").to_string();
            (p.next().unwrap_or("").to_string(), word, stamp)
        };
        o.note(format!(
            "test batch id {}, cluster_id {}, split {:?}, records {}, signed at {:?}, arrived {}, headers {:?}",
            batch.id,
            batch.cluster_id,
            batch.split,
            batch.records.len(),
            t.signed_at(),
            t.at_ms,
            t.headers
        ));
        o.check(
            batch.records.is_empty()
                && batch.split.is_none()
                && series_word == "test"
                && cluster == batch.cluster_id
                && stamp.parse::<i64>().is_ok_and(|ms| (ms - t.at_ms).abs() < 5_000),
            "the test batch has no records, a null split and an id of the form <cluster_id>.test.<unix ms>",
        );
        o.check(
            t.verifies(SECRET, 5_000).is_ok(),
            format!(
                "the test batch's X-NCA-Signature verifies in Rust under the declared secret {:?}",
                t.verifies(SECRET, 5_000)
            ),
        );
        let dir = tempfile::tempdir().expect("tempdir");
        std::fs::write(dir.path().join("t.body"), &t.body).unwrap();
        std::fs::write(
            dir.path().join("t.sig"),
            t.header("x-nca-signature").unwrap_or(""),
        )
        .unwrap();
        let src = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap()
            .join("sdk/python/src");
        let out = tokio::process::Command::new("python3")
            .arg("-I")
            .arg("-c")
            .arg(PYTHON)
            .arg(&src)
            .arg(dir.path().join("t.body"))
            .arg(dir.path().join("t.sig"))
            .arg(SECRET)
            .output()
            .await
            .expect("spawn python3");
        o.note(format!(
            "Python webhook.verify_usage on the test batch: exit {:?}, stdout {}, stderr {}",
            out.status.code(),
            String::from_utf8_lossy(&out.stdout).trim(),
            String::from_utf8_lossy(&out.stderr).trim()
        ));
        o.check(
            out.status.success()
                && serde_json::from_slice::<Value>(&out.stdout)
                    .is_ok_and(|v| v["id"] == batch.id.as_str() && v["records"] == 0),
            "the test batch verifies with webhook.verify_usage and the declared secret and holds no records",
        );
    }
    // Against a failing receiver the answer says so (not asked by the record; observed).
    rx.answer(500);
    let bad = admin
        .post("/v3/usage-webhook:test", json!({}))
        .await
        .unwrap_or_else(|e| panic!("POST /v3/usage-webhook:test: {e}"));
    o.note(format!(
        "POST /v3/usage-webhook:test with the receiver answering 500: {bad}"
    ));
    o.check(
        bad["ok"] == false && bad["message"].is_string(),
        "usage.test() against a receiver that answers 500 reports ok false with a message",
    );
    rx.answer(200);
    let status = admin.get("/v3/usage-webhook").await.unwrap();
    o.note(format!("GET /v3/usage-webhook: {status}"));
    o.check(
        ["url", "secret", "every", "split_by", "undelivered", "oldest_undelivered", "last_error", "version"]
            .iter()
            .all(|k| status.get(*k).is_some()),
        "usage.get() carries url, secret, every, split_by, undelivered, oldest_undelivered, last_error and version",
    );

    // A first real batch is delivered; nothing is failing yet.
    wait_until(
        Duration::from_secs(60),
        "a real batch acknowledged",
        || async {
            let reqs = rx.requests();
            reqs.iter()
                .any(|r| is_2xx(r) && r.batch_id().is_some_and(|id| !id.contains(".test.")))
                .then_some(())
        },
    )
    .await;
    wait_until(Duration::from_secs(30), "0 undelivered", || async {
        (admin.get("/v3/usage-webhook").await.ok()?["undelivered"] == 0).then_some(())
    })
    .await;
    let ev = |admin: Admin| async move {
        admin
            .list_all("/v3/events?types=usage.delivery_failing,usage.delivery_recovered")
            .await
            .unwrap_or_default()
    };
    let e0 = ev(admin.clone()).await;
    o.check(
        e0.is_empty(),
        format!("no usage.delivery_failing or usage.delivery_recovered before the receiver fails ({} events)", e0.len()),
    );

    // The receiver fails: 500 and closed connections, alternating, from now on.
    rx.script(|r| {
        if r.n % 2 == 0 {
            ur::Reply::status(500)
        } else {
            ur::Reply::close()
        }
    });
    let fail_from = now_ms();
    let fail_from_n = rx.count();
    let last_ack = rx
        .requests()
        .iter()
        .filter(|r| is_2xx(r))
        .map(|r| r.at_ms)
        .max()
        .unwrap_or(0);
    o.note(format!(
        "the receiver fails from {} ms after the deploy (last 200 answered at {} ms after the deploy); threshold {FAILING_AFTER_MS} ms",
        fail_from - deployed,
        last_ack - deployed
    ));
    let mut seen_failing: Option<Value> = None;
    let mut readings: Vec<Sample> = Vec::new();
    let stop_failing_at;
    {
        let end = Instant::now() + Duration::from_secs(120);
        let mut event_at: Option<Instant> = None;
        loop {
            if let Ok(v) = admin.get("/v3/usage-webhook").await
                && let Some(s) = sample_of(&v)
            {
                readings.push(s);
            }
            let events = ev(admin.clone()).await;
            let failing = events_of(&events, "usage.delivery_failing");
            if seen_failing.is_none() && !failing.is_empty() {
                seen_failing = Some(failing[0].clone());
                event_at = Some(Instant::now());
            }
            if let Some(at) = event_at
                && at.elapsed() > Duration::from_secs(30)
            {
                stop_failing_at = now_ms();
                break;
            }
            if Instant::now() > end {
                stop_failing_at = now_ms();
                break;
            }
            tokio::time::sleep(Duration::from_millis(1_000)).await;
        }
    }
    let events = ev(admin.clone()).await;
    let failing = events_of(&events, "usage.delivery_failing");
    let recovered_before = events_of(&events, "usage.delivery_recovered");
    o.note(format!(
        "after {} s of failing: usage.delivery_failing events {failing:?}; usage.delivery_recovered events {recovered_before:?}",
        (stop_failing_at - fail_from) / 1000
    ));
    o.check(
        failing.len() == 1 && recovered_before.is_empty(),
        format!(
            "with the receiver failing longer than the threshold (here {} s, threshold {} s) usage.delivery_failing was emitted once ({} events) and usage.delivery_recovered not at all ({})",
            (stop_failing_at - fail_from) / 1000,
            FAILING_AFTER_MS / 1000,
            failing.len(),
            recovered_before.len()
        ),
    );
    if let Some(f) = failing.first() {
        let ts = f["timestamp"].as_i64().unwrap_or(0);
        let since = f["data"]["since"].as_i64().unwrap_or(0);
        o.note(format!(
            "usage.delivery_failing at {} ms after the deploy: data {}; {} ms after data.since; {} ms after the last 200 the receiver answered; {} ms after the receiver began to fail",
            ts - deployed,
            f["data"],
            ts - since,
            ts - last_ack,
            ts - fail_from
        ));
        o.check(
            f["data"]["batch"].is_string()
                && f["data"]["error"].as_str().is_some_and(|e| !e.is_empty())
                && ts - since >= FAILING_AFTER_MS
                && ts - last_ack >= FAILING_AFTER_MS,
            format!(
                "usage.delivery_failing data names a batch and an error, and comes at least the threshold ({FAILING_AFTER_MS} ms) after data.since ({} ms) and after the last acknowledgement ({} ms)",
                ts - since,
                ts - last_ack
            ),
        );
    }
    let failing_readings: Vec<&Sample> =
        readings.iter().filter(|s| s.last_error.is_some()).collect();
    o.note(format!(
        "while failing: {} readings, {} with a last error {:?}, most undelivered {}, oldest_undelivered set in {} readings with batches waiting",
        readings.len(),
        failing_readings.len(),
        failing_readings.iter().map(|s| s.last_error.clone()).collect::<BTreeSet<_>>(),
        readings.iter().map(|s| s.undelivered).max().unwrap_or(0),
        readings.iter().filter(|s| s.undelivered > 0 && s.oldest.is_some()).count()
    ));
    o.check(
        !failing_readings.is_empty()
            && readings
                .iter()
                .filter(|s| s.undelivered > 0)
                .all(|s| s.oldest.is_some_and(|t| t <= s.at_ms)),
        "while the receiver fails usage.get() reports a last error, a number of undelivered batches above 0 and the time of the oldest",
    );
    o.check(
        fail_from_n < rx.count(),
        format!(
            "the receiver kept being asked while failing ({} requests during the failure)",
            rx.count() - fail_from_n
        ),
    );

    // The next 200.
    rx.answer(200);
    let ok_from = now_ms();
    let recovered = wait_until(
        Duration::from_secs(90),
        "usage.delivery_recovered",
        || async {
            let r = events_of(&ev(admin.clone()).await, "usage.delivery_recovered");
            (!r.is_empty()).then_some(r)
        },
    )
    .await;
    let first_200 = rx
        .requests()
        .iter()
        .filter(|r| r.at_ms >= ok_from && is_2xx(r))
        .map(|r| r.at_ms)
        .min();
    o.note(format!(
        "usage.delivery_recovered {recovered:?}; receiver switched to 200 at {} ms after the deploy; first 200 answered at {:?} ms after it",
        ok_from - deployed,
        first_200.map(|t| t - ok_from)
    ));
    wait_until(Duration::from_secs(60), "0 undelivered", || async {
        let s = admin.get("/v3/usage-webhook").await.ok()?;
        (s["undelivered"] == 0).then_some(())
    })
    .await;
    // The same window again: nothing is repeated.
    tokio::time::sleep(Duration::from_secs(25)).await;
    let events = ev(admin.clone()).await;
    let failing = events_of(&events, "usage.delivery_failing");
    let recovered = events_of(&events, "usage.delivery_recovered");
    o.note(format!(
        "25 s after the recovery: failing {failing:?}, recovered {recovered:?}"
    ));
    o.check(
        failing.len() == 1 && recovered.len() == 1 && recovered[0]["data"] == json!({}),
        format!(
            "usage.delivery_recovered was emitted once after the next 200 ({} events), with data {{}}, and usage.delivery_failing is still the one event ({})",
            recovered.len(),
            failing.len()
        ),
    );
    o.check(
        recovered
            .first()
            .zip(failing.first())
            .is_some_and(|(r, f)| r["timestamp"].as_i64() > f["timestamp"].as_i64()
                && r["timestamp"].as_i64().unwrap_or(0) >= ok_from),
        "usage.delivery_recovered comes after usage.delivery_failing and after the receiver began to answer 200",
    );
    // This often comes just after a seal, with its batches still on their way. They get until the
    // next seal. An older batch or a failed delivery ends the wait at once.
    let period = Duration::from_millis(EVERY_MS as u64);
    let end_status = wait_until(period, "0 undelivered", || async {
        let s = admin.get("/v3/usage-webhook").await.unwrap();
        let on_its_way = s["last_error"].is_null()
            && s["oldest_undelivered"]
                .as_i64()
                .is_some_and(|sealed| now_ms() - sealed < EVERY_MS);
        (!on_its_way).then_some(s)
    })
    .await;
    o.note(format!("GET /v3/usage-webhook at the end: {end_status}"));
    o.check(
        end_status["undelivered"] == 0 && end_status["last_error"].is_null(),
        "after the recovery usage.get() reports 0 undelivered and no last error",
    );
    assert!(
        o.fails.is_empty(),
        "VUSE-002 events: {} observation(s) were false:\n{}",
        o.fails.len(),
        o.fails.join("\n")
    );
}

// ═══════════════════ up to 16 batches in flight ═══════════════════

/// With one record per batch and a receiver that holds each request 2 s, 30 or more batches are
/// waiting at each seal: at most 16 are in flight at once, and 16 are.
#[tokio::test(flavor = "multi_thread", worker_threads = 6)]
async fn at_most_16_batches_in_flight() {
    let fx = Fx::start(251, tweak_parallel).await;
    let mut o = Obs::new("[parallel]");
    let rx = ur::UsageReceiver::start(cw::trusted_acceptor()).await;
    let admin = fx.api().await;
    fx.label_workers().await;
    set_secret(&admin).await;
    let mut resources = vec![usage_webhook(&rx.url)];
    resources.extend(app_declarations());
    fx.deploy(resources).await;
    rx.script(|_| ur::Reply::status(200).after(Duration::from_millis(PARALLEL_HOLD_MS)));
    // Two seals' worth of requests, then everything delivered.
    wait_until(Duration::from_secs(120), "60 requests", || async {
        (rx.count() >= 60).then_some(())
    })
    .await;
    wait_until(Duration::from_secs(60), "0 undelivered", || async {
        let s = admin.get("/v3/usage-webhook").await.ok()?;
        (s["undelivered"] == 0).then_some(())
    })
    .await;
    let reqs = rx.requests();
    let delays: BTreeMap<usize, u64> = reqs.iter().map(|r| (r.n, PARALLEL_HOLD_MS)).collect();
    let peak = max_in_flight(&reqs, &delays);
    let batches = ur::unique_batches(&reqs).expect("bodies parse");
    let biggest = batches.iter().map(|b| b.records.len()).max().unwrap_or(0);
    // Waves: requests per second of arrival.
    let first = reqs.iter().map(|r| r.at).min().unwrap();
    let mut per_second: BTreeMap<u64, usize> = BTreeMap::new();
    for r in &reqs {
        *per_second
            .entry(r.at.duration_since(first).as_secs())
            .or_default() += 1;
    }
    o.note(format!(
        "{} requests, {} unique batches, most records in a batch {biggest}, arrivals per second {per_second:?}",
        reqs.len(),
        batches.len()
    ));
    o.note(format!(
        "most requests in flight at once at the receiver (each counted from its arrival for {PARALLEL_HOLD_MS} ms): {peak}"
    ));
    o.check(
        biggest == 1 && batches.len() >= 30,
        format!(
            "at least 30 batches of one record were sent ({} batches, most records in one {biggest})",
            batches.len()
        ),
    );
    o.check(
        peak == 16,
        format!("up to 16 batches are in flight at once: the most requests in flight at the receiver was {peak}"),
    );
    o.check(
        reqs.len() == batches.len(),
        format!(
            "every request was answered 200 and no batch was sent twice ({} requests, {} batches)",
            reqs.len(),
            batches.len()
        ),
    );
    assert!(
        o.fails.is_empty(),
        "VUSE-002 in flight: {} observation(s) were false:\n{}",
        o.fails.len(),
        o.fails.join("\n")
    );
}
