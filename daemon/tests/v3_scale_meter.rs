//! VPOD-004 through the production v3 API, leader tasks and worker recorder.
//! Run using docs/testing/1.2.0/daemon/helpers/resource_management/VPOD-004/run.sh.
//!
//! From 1.2.3 the reserved and used usage of `metering` is read in the records a `UsageWebhook`
//! delivers to a receiver in this process (`support/usage_receiver.rs`), summed per resource:
//! the usage query and the costs are gone. The webhook's `every` is 10 s (its minimum), so a
//! step of the controlled clock shows in the records after the next settle of the worker and the
//! next seal of the leader.

#[path = "support/v2_connections_webhooks.rs"]
mod cw;
mod support;
#[path = "support/usage_receiver.rs"]
mod ur;

use nabedra_container_apps::{
    ErrorCode,
    cluster::{InitOptions, init},
    raft::TypeConfig,
    types::{Command, Millis, now_ms},
};
use openraft::{EntryPayload, type_config::alias::EntryOf};
use serde_json::{Value, json};
use std::collections::BTreeMap;
use std::time::{Duration, Instant};
use support::{Admin, Cluster, LONG, NodeOpts, Rng, db, wait_until};

const BASE: Millis = 1_797_069_600_000; // 2026-12-12 10:00:00 UTC
const SECOND: Millis = 1_000;
const MIB: u64 = 1 << 20;
const EVALUATE: Duration = Duration::from_secs(2);

fn trace(stage: &str, data: Value) {
    println!("{}", json!({"stage":stage,"at_ms":now_ms(),"data":data}));
}

#[cfg(target_os = "linux")]
fn clock(at: Millis) {
    // Loaded into the test executable by the campaign runner.
    unsafe {
        let ptr = libc::dlsym(libc::RTLD_DEFAULT, c"nca_fixture_set_time_ms".as_ptr());
        assert!(!ptr.is_null(), "run VPOD-004 through run.sh");
        let set: unsafe extern "C" fn(Millis) = std::mem::transmute(ptr);
        set(at);
    }
    assert_eq!(now_ms(), at);
    trace("clock", json!({"at_ms":at}));
}

#[cfg(not(target_os = "linux"))]
fn clock(_: Millis) {
    panic!("run the controlled clock fixture on Linux");
}

struct Fixture(Cluster);

impl Fixture {
    async fn start(lane: u8) -> Self {
        let mut cluster = Cluster::new(lane).await;
        // Metering keeps the usual worker/leader settle path; the daemons trust the receiver's
        // certificate and may deliver to loopback.
        cluster.tweak = Some(|cfg| {
            cfg.autoscale_interval = EVALUATE;
            cfg.usage_settle = Duration::from_secs(1);
            cfg.snapshot_logs_since_last = 20_000;
            cw::hooks(cfg);
        });
        for _ in 0..3 {
            cluster.add_node(NodeOpts::default()).await;
        }
        cluster.start(0).await;
        let initialized = init(
            cluster.nodes[0].node.as_ref().unwrap(),
            InitOptions {
                name: format!("scale-meter-{lane}"),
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
        .unwrap();
        cluster.nodes[0].machine = Some(initialized.machine);
        cluster.admin_token = Some(initialized.api_key.clone());
        cluster.init_result = Some(initialized);
        cluster.kill(0).await;
        cluster.start(0).await;
        let mut fixture = Self(cluster);
        fixture.wait_local(0).await;
        for node in 1..3 {
            let admin = fixture.api(0);
            let token = admin
                .post("/v3/machines:invite", json!({"role":"controller"}))
                .await
                .unwrap();
            admin
                .post(
                    &format!("/v3/tokens/{}:confirm", token["id"].as_str().unwrap()),
                    json!({}),
                )
                .await
                .unwrap();
            fixture
                .0
                .try_join(node, 0, token["value"].as_str().unwrap())
                .await
                .unwrap();
            fixture.0.kill(node).await;
            fixture.0.start(node).await;
            fixture.wait_local(node).await;
        }
        wait_until(
            LONG,
            "three voting controllers and worker receipts",
            || async {
                let leader = fixture.current_leader()?;
                let node = &fixture.0.nodes[leader];
                let raft = node.cluster().raft.as_ref()?;
                let db = db::open(&node.cfg.state_db()).ok()?;
                let active: i64 = db
                    .query_row(
                        "SELECT COUNT(*) FROM state_meta WHERE key='worker_receipts' AND value=1",
                        [],
                        |row| row.get(0),
                    )
                    .ok()?;
                (raft.membership().voters.len() == 3 && active == 1).then_some(())
            },
        )
        .await;
        fixture.topology("fixture ready").await;
        fixture
    }

    async fn wait_local(&self, node: usize) {
        wait_until(LONG, "node has booted and discovered a leader", || async {
            let status = self.api(node).get("/v3/local/status").await.ok()?;
            (status["initialised"] == true && !status["leader"].is_null()).then_some(())
        })
        .await;
    }

    fn current_leader(&self) -> Option<usize> {
        self.0.nodes.iter().find_map(|node| {
            let raft = node.node.as_ref()?.cluster.as_ref()?.raft.as_ref()?;
            raft.leader()?.is_self.then_some(node.idx)
        })
    }

    async fn leader(&self) -> usize {
        wait_until(LONG, "a leader is elected", || async {
            self.current_leader()
        })
        .await
    }

    async fn topology(&self, stage: &str) {
        let leader = self.leader().await;
        let node = &self.0.nodes[leader];
        let raft = node.cluster().raft.as_ref().unwrap();
        trace(
            stage,
            json!({
                "leader":leader,
                "term":raft.leader().unwrap().term,
                "voters":raft.membership().voters,
                "applied":self.applied(leader),
                "nodes":self.0.nodes.iter().map(|n| json!({"id":n.id(),"up":n.up(),"addr":n.advertise()})).collect::<Vec<_>>(),
                "evaluation_ms":EVALUATE.as_millis()
            }),
        );
    }

    fn applied(&self, node: usize) -> u64 {
        self.0.nodes[node]
            .cluster()
            .group_state()
            .unwrap()
            .applied()
    }

    fn api(&self, node: usize) -> Admin {
        self.0.admin_of(node)
    }

    async fn admin(&self) -> Admin {
        self.api(self.leader().await)
    }

    async fn deploy(&self, node: usize, resources: Vec<Value>) -> Value {
        let body = json!({"resources":resources});
        let response = self.api(node).post("/v3/deploy", body.clone()).await;
        trace(
            "deploy",
            json!({"node":node,"request":body,"response":response.as_ref().ok()}),
        );
        response.unwrap()
    }

    async fn status(&self, app: &str) -> Value {
        self.admin()
            .await
            .get(&format!("/v3/apps/{app}/status"))
            .await
            .unwrap()
    }

    async fn ready(&self, app: &str, count: u32) -> Value {
        wait_until(LONG, "app reaches expected ready count", || async {
            let status = self.status(app).await;
            (status["ready_pods"] == count).then_some(status)
        })
        .await
    }

    async fn push(&self, node: usize, app: &str, value: u32) {
        let body = json!({"name":"queue","value":value});
        self.api(node)
            .post(&format!("/v3/apps/{app}/metrics"), body.clone())
            .await
            .unwrap();
        trace(
            "external metric",
            json!({"node":node,"app":app,"sample":body}),
        );
    }

    fn desired(&self, node: usize, app: &str) -> Option<(u32, bool, Option<Millis>)> {
        let state = self.0.nodes[node].cluster().group_state().unwrap();
        let (snapshot, times) = state.autoscaling_inputs().unwrap();
        let (_, pod, _) = snapshot.pods.iter().find(|(id, _, _)| id == app)?;
        let stopped = snapshot
            .apps
            .iter()
            .find(|record| record.name == app)?
            .stopped;
        let cool = times
            .iter()
            .find(|(id, _, _)| id == app)
            .map(|(_, _, at)| *at);
        Some((pod.replicas, stopped, cool))
    }

    fn scale_history(&self, node: usize, after: u64) -> Vec<(String, u32, Millis)> {
        let log = db::open(&self.0.nodes[node].cfg.raft_db()).unwrap();
        let mut statement = log
            .prepare("SELECT idx,term,entry FROM log WHERE idx>?1 AND idx<=?2 ORDER BY idx")
            .unwrap();
        let rows = statement
            .query_map([after as i64, self.applied(node) as i64], |row| {
                Ok((
                    row.get::<_, i64>(0)?,
                    row.get::<_, i64>(1)?,
                    row.get::<_, Vec<u8>>(2)?,
                ))
            })
            .unwrap();
        let mut scales = Vec::new();
        for row in rows {
            let (index, term, bytes) = row.unwrap();
            let envelope: EntryOf<TypeConfig> = serde_json::from_slice(&bytes).unwrap();
            if let EntryPayload::Normal(entry) = envelope.payload
                && let Command::ScalePod { app, replicas, .. }
                | Command::ScalePodBounded { app, replicas, .. } = entry.command
            {
                trace(
                    "applied scale",
                    json!({
                        "index":index,"term":term,"app":app,"replicas":replicas,"decision_ms":entry.at
                    }),
                );
                scales.push((app, replicas, entry.at));
            }
        }
        scales
    }
}

fn app(id: &str, scale: Value) -> Value {
    json!({"kind":"app","spec":{
        "id":id,"image":"fixture/vpod-004:1","port":null,"scale":scale,
        "reserved_cpu":0.5,"reserved_memory":512*MIB,
        "max_cpu":2,"max_memory":1024*MIB
    }})
}

fn policy(min: u32, max: u32, cool: Millis, rule: Value) -> Value {
    json!({"min":min,"max":max,"scale_up_cooldown":1,"scale_down_cooldown":cool,"rules":[rule]})
}

fn external(target: u32) -> Value {
    json!({"type":"custom","name":"queue","target":target,"aggregation":"total","source":"external"})
}

fn assert_noop(response: Value, revision: &Value) {
    assert_eq!(response["action"], "unchanged");
    assert_eq!(&response["revision"], revision);
    assert_eq!(response["changes"], json!([]));
}

async fn utilization_examples(fixture: &Fixture) {
    let leader = fixture.leader().await;
    let before = fixture.applied(leader);
    let mut resources = Vec::new();
    for (app_id, rule) in [("cpu-vpod", "cpu"), ("memory-vpod", "memory")] {
        let slot = format!("{app_id}/main/0");
        fixture.0.world.set_cpu(&slot, 400);
        fixture.0.world.set_memory(&slot, 384 * MIB);
        resources.push(app(
            app_id,
            policy(1, 2, 60 * SECOND, json!({"type":rule,"target":70})),
        ));
        let invalid = app(
            &format!("invalid-{rule}"),
            policy(0, 2, 60 * SECOND, json!({"type":rule,"target":70})),
        );
        let body = json!({"resources":[invalid]});
        let rejected = fixture
            .api(leader)
            .post("/v3/deploy", body.clone())
            .await
            .unwrap_err();
        trace(
            "unobservable zero policy rejected",
            json!({"request":body,"code":rejected.code,"message":rejected.message}),
        );
        assert_eq!(rejected.code, ErrorCode::Invalid);
        assert!(rejected.to_string().contains("scale.min"), "{rejected:?}");
    }
    fixture.deploy(leader, resources).await;
    for (id, used, reserved) in [("cpu-vpod", 400u32, 500u32), ("memory-vpod", 384, 512)] {
        let wanted = (used * 100).div_ceil(reserved * 70);
        let limit = Duration::from_secs(14);
        let started = Instant::now();
        loop {
            let status = fixture.status(id).await;
            if status["desired_pods"] == wanted {
                trace(
                    "utilization oracle",
                    json!({"app":id,"used":used,"reserved":reserved,
                    "percent":used*100/reserved,"target_percent":70,"count":wanted,"status":status}),
                );
                break;
            }
            assert!(
                started.elapsed() < limit,
                "{id}: reservation ratio must reach {wanted}, observed {status}"
            );
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
        let pods = fixture
            .api(leader)
            .get(&format!("/v3/apps/{id}/pods"))
            .await
            .unwrap();
        let measured = pods["items"]
            .as_array()
            .unwrap()
            .iter()
            .find(|pod| pod["slot"] == 0)
            .unwrap();
        assert_eq!(measured["reserved_cpu"], 0.5);
        assert_eq!(measured["reserved_memory"], 512 * MIB);
        assert_eq!(measured["max_cpu"], 2.0);
        assert_eq!(measured["max_memory"], 1024 * MIB);
        assert_eq!(measured["cpu_usage"], 0.4);
        assert_eq!(measured["memory_usage"], 384 * MIB);
        trace("positive pod reads", json!({"app":id,"pods":pods}));
    }
    assert_eq!(fixture.scale_history(leader, before).len(), 2);
}

struct Scenario {
    seed: u64,
    id: String,
    min: u32,
    max: u32,
    cool: Millis,
    high: u32,
    target: u32,
    declaration: Value,
}

impl Scenario {
    fn new(seed: u64) -> Self {
        let mut random = Rng::new(seed + 821);
        let id = format!("scaled-{seed:02}");
        let min = 1 + random.below(3) as u32;
        let max = min + 1 + random.below(4) as u32;
        let target = 2 + random.below(15) as u32;
        let high = min * target + 1 + random.below((max * target) as u64) as u32;
        let cool = 60 * SECOND;
        let mut declaration = app(&id, policy(min, max, cool, external(target)));
        // Pending placements exercise target commits without consuming the controller workers.
        declaration["spec"]["requires"] = json!({"vpod-004":"unavailable"});
        Self {
            seed,
            id,
            min,
            max,
            cool,
            high,
            target,
            declaration,
        }
    }

    fn oracle(&self, value: u32) -> u32 {
        value.div_ceil(self.target).clamp(self.min, self.max)
    }
}

async fn wait_counts(
    fixture: &Fixture,
    node: usize,
    scenarios: &[Scenario],
    value: impl Fn(&Scenario) -> u32,
    at: Millis,
) {
    let wait = EVALUATE * 2;
    let start = Instant::now();
    loop {
        let actual: Vec<_> = scenarios
            .iter()
            .map(|sample| {
                (
                    sample.id.as_str(),
                    fixture.desired(node, &sample.id),
                    value(sample),
                )
            })
            .collect();
        if actual
            .iter()
            .all(|(_, got, want)| *got == Some((*want, false, Some(at))))
        {
            trace(
                "oracle counts and cooldowns",
                json!({"node":node,"decision_ms":at,"state":actual}),
            );
            return;
        }
        assert!(
            start.elapsed() < wait,
            "counts did not settle within two intervals: {actual:?}"
        );
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
#[ignore = "run with the campaign clock shim"]
async fn autoscaling() {
    clock(BASE);
    let mut fixture = Fixture::start(56).await;
    utilization_examples(&fixture).await;
    let scenarios: Vec<_> = (0..20).map(Scenario::new).collect();
    let leader = fixture.leader().await;
    let declarations: Vec<_> = scenarios.iter().map(|s| s.declaration.clone()).collect();
    let before = fixture.applied(leader);
    let revision = fixture.deploy(leader, declarations.clone()).await["revision"].clone();
    let a = BASE + 5 * SECOND;
    clock(a);
    for scenario in &scenarios {
        assert_eq!(
            fixture.desired(leader, &scenario.id),
            Some((scenario.min, false, None))
        );
        fixture
            .push(scenario.seed as usize % 3, &scenario.id, scenario.high)
            .await;
        trace(
            "seed",
            json!({"seed":scenario.seed,"app":scenario.id,"min":scenario.min,
            "max":scenario.max,"high":scenario.high,"target":scenario.target,"cooldown_ms":scenario.cool,
            "up":scenario.oracle(scenario.high),"down":scenario.oracle(0)}),
        );
    }
    wait_counts(&fixture, leader, &scenarios, |s| s.oracle(s.high), a).await;

    clock(a + 20 * SECOND);
    for scenario in &scenarios {
        fixture
            .push(scenario.seed as usize % 3, &scenario.id, 0)
            .await;
    }
    assert_noop(
        fixture.deploy((leader + 1) % 3, declarations.clone()).await,
        &revision,
    );
    fixture.0.kill(leader).await;
    let new_leader = fixture.leader().await;
    assert_ne!(new_leader, leader);
    fixture
        .topology("changed leader during scale-down cooldown")
        .await;
    assert_noop(fixture.deploy(new_leader, declarations).await, &revision);
    wait_counts(&fixture, new_leader, &scenarios, |s| s.oracle(s.high), a).await;

    clock(a + 60 * SECOND - 1);
    tokio::time::sleep(EVALUATE + Duration::from_millis(150)).await;
    wait_counts(&fixture, new_leader, &scenarios, |s| s.oracle(s.high), a).await;
    let expires = a + 60 * SECOND;
    clock(expires);
    wait_counts(&fixture, new_leader, &scenarios, |s| s.oracle(0), expires).await;

    let history = fixture.scale_history(new_leader, before);
    for scenario in &scenarios {
        let actual: Vec<_> = history
            .iter()
            .filter(|(id, _, _)| id == &scenario.id)
            .cloned()
            .collect();
        assert_eq!(
            actual,
            [
                (scenario.id.clone(), scenario.oracle(scenario.high), a),
                (scenario.id.clone(), scenario.oracle(0), expires)
            ]
        );
    }

    let id = "suspended-zero-vpod";
    let resource = app(id, policy(0, 3, 60 * SECOND, external(2)));
    let revision = fixture.deploy(new_leader, vec![resource.clone()]).await["revision"].clone();
    assert_eq!(fixture.desired(new_leader, id), Some((0, false, None)));
    fixture.push(new_leader, id, 3).await;
    let scaled = fixture.ready(id, 2).await;
    assert_eq!(scaled["desired_pods"], 2);
    trace("one fresh pushed total wakes zero", scaled);
    let admin = fixture.api(new_leader);
    admin
        .post(&format!("/v3/apps/{id}:stop"), json!({}))
        .await
        .unwrap();
    fixture.ready(id, 0).await;
    let stop = fixture.desired(new_leader, id).unwrap();
    assert_eq!(stop, (2, true, Some(expires)));
    let starts = || {
        fixture
            .0
            .world
            .calls()
            .iter()
            .filter(|call| {
                call.op == support::Op::Start
                    && call
                        .alloc
                        .as_ref()
                        .is_some_and(|alloc| alloc.starts_with(id))
            })
            .count()
    };
    let starts_before_deploy = starts();
    assert_noop(fixture.deploy(new_leader, vec![resource]).await, &revision);
    tokio::time::sleep(EVALUATE + Duration::from_millis(150)).await;
    assert_eq!(fixture.desired(new_leader, id), Some(stop));
    assert_eq!(starts(), starts_before_deploy);
    assert!(
        fixture
            .0
            .world
            .running_of("suspended-zero-vpod/main/")
            .is_empty()
    );
    let stopped = fixture.status(id).await;
    assert_eq!(stopped["ready_pods"], 0);
    trace(
        "identical deploy preserves suspension",
        json!({"status":stopped,"start_calls_before":starts_before_deploy,"start_calls_after":starts()}),
    );
    admin
        .post(&format!("/v3/apps/{id}:start"), json!({}))
        .await
        .unwrap();
    trace(
        "explicit start restores readiness",
        fixture.ready(id, 2).await,
    );
    fixture.0.shutdown_all().await;
}

const METER_APP: &str = "meter-app-vpod";
const METER_JOB: &str = "meter-job-vpod";

#[cfg(target_os = "linux")]
fn enable_meter_clock() {
    // The same atomic timestamp now drives both wall time and recorder elapsed time.
    unsafe {
        let ptr = libc::dlsym(
            libc::RTLD_DEFAULT,
            c"nca_fixture_enable_meter_clock".as_ptr(),
        );
        assert!(!ptr.is_null(), "run VPOD-004 through run.sh");
        let enable: unsafe extern "C" fn() = std::mem::transmute(ptr);
        enable();
    }
}

#[cfg(not(target_os = "linux"))]
fn enable_meter_clock() {
    panic!("run the controlled clock fixture on Linux");
}

fn meter_allocations(
    fixture: &Fixture,
    node: usize,
) -> Vec<nabedra_container_apps::types::AllocationRecord> {
    fixture.0.nodes[node]
        .cluster()
        .group_state()
        .unwrap()
        .snapshot()
        .unwrap()
        .allocations
        .into_iter()
        .filter(|a| a.instance.app == METER_APP || a.instance.pod.starts_with(METER_JOB))
        .collect()
}

/// What the receiver has been sent so far for the app and the job: the sum of every usage key
/// over their records, or `None` while no record of the resource has arrived.
fn meter_usage(receiver: &ur::UsageReceiver) -> [Option<BTreeMap<String, i64>>; 2] {
    let batches = ur::unique_batches(&receiver.requests())
        .unwrap_or_else(|e| panic!("the receiver was sent a batch it cannot read: {e}"));
    [("app", METER_APP), ("job", METER_JOB)].map(|(kind, id)| {
        (!ur::records_of(&batches, kind, id).is_empty()).then(|| ur::sums_of(&batches, kind, id))
    })
}

/// Waits until the records of the app and of the job add up to `interval_ms` of pod time: the
/// next settle of the worker and the next seal of the leader (10 s each) have carried the step
/// of the clock to the receiver.
async fn wait_usage(receiver: &ur::UsageReceiver, interval_ms: u64) -> [BTreeMap<String, i64>; 2] {
    let begin = Instant::now();
    loop {
        let actual = meter_usage(receiver);
        if actual.iter().all(|sums| {
            sums.as_ref()
                .is_some_and(|s| s.get("pod_ms") == Some(&(interval_ms as i64)))
        }) {
            let sums = actual.map(Option::unwrap);
            trace(
                "usage settle",
                json!({"elapsed_ms":interval_ms,"sums":sums}),
            );
            return sums;
        }
        assert!(
            begin.elapsed() < Duration::from_secs(60),
            "expected records adding up to {interval_ms} ms of app and job pod time: {actual:?}"
        );
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
}

fn meter_amounts(column: impl Fn(&str) -> u64) -> [u64; 4] {
    [
        "cpu_reserved_core_ms",
        "memory_reserved_mib_ms",
        "cpu_used_core_ms",
        "memory_used_mib_ms",
    ]
    .map(column)
}

/// The four amounts of summed record usage (a key whose total is zero is not sent).
fn sum_amounts(sums: &BTreeMap<String, i64>) -> [u64; 4] {
    meter_amounts(|key| sums.get(key).copied().unwrap_or(0) as u64)
}

fn usage_oracle(placed_ms: u64, used_ms: u64) -> [u64; 4] {
    [
        placed_ms * 500 / 1000,
        placed_ms * 512,
        used_ms * 400 / 1000,
        used_ms * 384,
    ]
}

fn meter_bodies(fixture: &Fixture, worker: usize) -> Vec<Value> {
    let node = &fixture.0.nodes[worker];
    let store = db::open(&node.cfg.data_dir.join("usage.db")).unwrap();
    let mut statement = store.prepare(
        "SELECT body FROM meter WHERE json_extract(body, '$.resource_id') IN (?1,?2) ORDER BY id",
    ).unwrap();
    statement
        .query_map([METER_APP, METER_JOB], |row| row.get::<_, String>(0))
        .unwrap()
        .map(|row| serde_json::from_str(&row.unwrap()).unwrap())
        .collect()
}

fn first_closed_reports(fixture: &Fixture, node: usize, after: u64) -> Vec<(String, Value)> {
    use std::collections::BTreeMap;
    let log = db::open(&fixture.0.nodes[node].cfg.raft_db()).unwrap();
    let mut stmt = log
        .prepare("SELECT idx,entry FROM log WHERE idx>?1 AND idx<=?2 ORDER BY idx")
        .unwrap();
    let entries = stmt
        .query_map([after as i64, fixture.applied(node) as i64], |row| {
            Ok((row.get::<_, i64>(0)?, row.get::<_, Vec<u8>>(1)?))
        })
        .unwrap();
    let mut closed = BTreeMap::new();
    for row in entries {
        let (index, bytes) = row.unwrap();
        let envelope: EntryOf<TypeConfig> = serde_json::from_slice(&bytes).unwrap();
        let EntryPayload::Normal(entry) = envelope.payload else {
            continue;
        };
        let Command::RecordUsage { reports } = entry.command else {
            continue;
        };
        for report in reports {
            for meter in &report.meters {
                if meter.closed && matches!(meter.resource_id.as_str(), METER_APP | METER_JOB) {
                    let row = report
                        .rows
                        .iter()
                        .find(|r| r.resource_id == meter.resource_id);
                    // This is the first Raft report carrying the closed checkpoint. If an
                    // earlier report already carried the exact day row, it can be omitted here.
                    closed.entry(meter.resource_id.clone()).or_insert_with(|| json!({
                        "index":index,"at_ms":entry.at,"worker":report.machine,"sequence":report.seq,
                        "meter":meter,"row":row
                    }));
                }
            }
        }
    }
    closed.into_iter().collect()
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
#[ignore = "run with the campaign clock shim"]
async fn metering() {
    use nabedra_container_apps::types::AllocationState;
    use support::{FakeHealth, Op};

    let pending = BASE + 3600 * SECOND;
    clock(pending);
    enable_meter_clock();
    let mut fixture = Fixture::start(57).await;
    let leader = fixture.leader().await;
    let admin = fixture.api(leader);
    let world = fixture.0.world.clone();
    world.set_cpu_default(0);
    world.set_memory_default(0);
    world.set_health(
        METER_APP,
        FakeHealth {
            ready: false,
            live: true,
        },
    );
    // The stop is held while the records of the 115 s step are awaited (a settle and a seal, 10 s
    // each): longer than that wait, shorter than LONG.
    world.set_stop_delay("fixture/meter-", Duration::from_secs(40));

    let mut application = app(METER_APP, json!(1));
    application["spec"]["image"] = json!("fixture/meter-app:1");
    application["spec"]["port"] = json!(8080);
    application["spec"]["health"] = json!("/ready");
    application["spec"]["requires"] = json!({"meter":"eligible"});
    let job = json!({"kind":"job","spec":{
        "id":METER_JOB,"image":"fixture/meter-job:1","command":["fixture"],"requires":{"meter":"eligible"},
        "reserved_cpu":0.5,"reserved_memory":512*MIB,"max_cpu":2,"max_memory":1024*MIB
    }});
    // The records of both workloads go to this receiver; metering for delivery starts at the
    // deploy, before either of them is placed.
    let receiver = ur::UsageReceiver::start(cw::trusted_acceptor()).await;
    admin
        .put(
            "/v3/secrets/usage-key",
            json!({"value":"vpod-004-usage-signing-key"}),
        )
        .await
        .unwrap();
    let usage_webhook = json!({"kind":"usage_webhook","spec":{
        "url":receiver.url,"secret":{"secret":"usage-key"},"every":10_000
    }});
    fixture
        .deploy(leader, vec![usage_webhook, application, job])
        .await;
    let created = admin
        .post(&format!("/v3/jobs/{METER_JOB}/runs"), json!({}))
        .await
        .unwrap();
    let run = created["id"].as_str().unwrap();
    let run_path = format!("/v3/runs/{run}");
    let held = world.hold_create(METER_JOB);
    let app_pending = fixture.status(METER_APP).await;
    assert_eq!(app_pending["pending_pods"], 1);
    assert_eq!(created["state"], "pending");
    assert!(meter_allocations(&fixture, leader).is_empty());
    assert_eq!(meter_usage(&receiver), [None, None]);
    clock(pending + 29 * SECOND);
    tokio::time::sleep(Duration::from_millis(2100)).await;
    let still_pending = admin.get(&run_path).await.unwrap();
    assert_eq!(still_pending["state"], "pending");
    assert!(meter_allocations(&fixture, leader).is_empty());
    let unplaced_usage = meter_usage(&receiver);
    assert_eq!(unplaced_usage, [None, None]);
    trace(
        "pending workload usage",
        json!({"from_ms":pending,"app":app_pending,"run":still_pending,"sums":unplaced_usage}),
    );

    let placed = pending + 30 * SECOND;
    clock(placed);
    let worker = leader;
    let machine = fixture.0.nodes[worker].id();
    admin
        .post(
            &format!("/v3/machines/{machine}:label"),
            json!({"labels":{"meter":"eligible"}}),
        )
        .await
        .unwrap();
    let allocations = wait_until(LONG, "app and job placements", || async {
        let found = meter_allocations(&fixture, leader);
        (found.len() == 2).then_some(found)
    })
    .await;
    for placement in &allocations {
        assert_eq!(placement.machine, machine);
        assert_eq!(placement.cpu_milli, 500);
        assert_eq!(placement.memory_bytes, 512 * MIB);
    }
    tokio::time::timeout(Duration::from_secs(10), held.reached.notified())
        .await
        .unwrap();
    let opened = wait_until(LONG, "both worker meters opened on placement", || async {
        let rows = meter_bodies(&fixture, worker);
        (rows.len() == 2).then_some(rows)
    })
    .await;
    assert!(opened.iter().all(|row| row["settled_ms"] == placed));
    trace(
        "placements and meter openings",
        json!({"allocations":allocations,"meters":opened}),
    );
    assert_eq!(fixture.status(METER_APP).await["ready_pods"], 0);
    assert_eq!(admin.get(&run_path).await.unwrap()["state"], "pending");

    let mut history = Vec::new();
    clock(placed + 15 * SECOND);
    history.push((15_000, 0, wait_usage(&receiver, 15_000).await));
    assert_eq!(fixture.status(METER_APP).await["ready_pods"], 0);
    let pending_job = admin.get(&run_path).await.unwrap();
    assert_eq!(pending_job["state"], "pending");
    trace(
        "reservation before readiness and start",
        json!({"app":fixture.status(METER_APP).await,"run":pending_job}),
    );
    world.set_cpu_default(400);
    world.set_memory_default(384 * MIB);
    world.set_healthy(METER_APP, true);
    held.release.notify_one();
    trace("app ready", fixture.ready(METER_APP, 1).await);
    let started = wait_until(LONG, "job attempt starts", || async {
        let got = admin.get(&run_path).await.ok()?;
        (got["state"] == "running").then_some(got)
    })
    .await;
    trace("job running", started);

    for elapsed in (30..=105).step_by(15) {
        clock(placed + elapsed * SECOND);
        let interval = (elapsed * SECOND) as u64;
        history.push((
            interval,
            interval - 15_000,
            wait_usage(&receiver, interval).await,
        ));
    }

    world.set_cpu_default(0);
    world.set_memory_default(0);
    let before_stop = fixture.applied(leader);
    let app_stop = admin
        .post(&format!("/v3/apps/{METER_APP}:stop"), json!({}))
        .await
        .unwrap();
    let run_stop = admin
        .post(&format!("{run_path}:cancel"), json!({}))
        .await
        .unwrap();
    let stop_calls = wait_until(LONG, "delivered stop for both workloads", || async {
        let calls: Vec<_> = world
            .calls()
            .into_iter()
            .filter(|c| c.op == Op::Stop && c.alloc.is_some())
            .collect();
        (calls.len() == 2).then_some(calls)
    })
    .await;
    let terminating = meter_allocations(&fixture, leader);
    assert_eq!(terminating.len(), 2);
    assert!(
        terminating
            .iter()
            .all(|a| a.state == AllocationState::Stopping)
    );
    trace(
        "termination began",
        json!({
            "app":app_stop,"run":run_stop,"allocations":terminating,
            "stop_calls":stop_calls.iter().map(|c| json!({"seq":c.seq,"machine":c.machine,"alloc":c.alloc})).collect::<Vec<_>>()
        }),
    );
    clock(placed + 115 * SECOND);
    history.push((115_000, 90_000, wait_usage(&receiver, 115_000).await));
    assert_eq!(meter_allocations(&fixture, leader).len(), 2);
    assert_eq!(world.live_containers().len(), 2);

    clock(placed + 120 * SECOND);
    wait_until(LONG, "allocation released after stop delay", || async {
        (world.live_containers().is_empty() && meter_allocations(&fixture, leader).is_empty())
            .then_some(())
    })
    .await;
    let final_sums = wait_usage(&receiver, 120_000).await;
    let closed = wait_until(
        LONG,
        "both final recorder checkpoints committed",
        || async {
            let reports = first_closed_reports(&fixture, leader, before_stop);
            (reports.len() == 2).then_some(reports)
        },
    )
    .await;
    let finished_run = admin.get(&run_path).await.unwrap();
    trace(
        "first sealed usage reports and release",
        json!({
            "from_ms":placed,"through_ms":now_ms(),"closed_reports":closed,
            "final_usage":final_sums,"run":finished_run,"state":fixture.status(METER_APP).await
        }),
    );
    for (_, report) in &closed {
        assert_eq!(report["meter"]["settled_ms"], placed + 120 * SECOND);
    }
    assert_eq!(finished_run["state"], "cancelled");
    assert_eq!(finished_run["attempts"].as_array().unwrap().len(), 1);
    assert_eq!(
        meter_amounts(|column| finished_run["usage"][column].as_u64().unwrap()),
        sum_amounts(&final_sums[1])
    );
    history.push((120_000, 90_000, final_sums));

    // Leave the actual and oracle sums in the log so the cap control identifies its divergence.
    for (placed_ms, used_ms, sums) in history {
        for sums in sums {
            assert_eq!(
                sum_amounts(&sums),
                usage_oracle(placed_ms, used_ms),
                "reservation and actual amounts for the records' sums {sums:?}"
            );
        }
    }
    fixture.0.shutdown_all().await;
}
