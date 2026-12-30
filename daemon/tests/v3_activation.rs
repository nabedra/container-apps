//! Controlled-clock v3 acceptance for VLIFE-001 and VLIFE-002.
//! Run via docs/testing/1.2.0/daemon/helpers/lifecycle/run-clock.sh.

mod support;

use chrono::{DateTime, SecondsFormat, TimeZone, Utc};
use nabedra_container_apps::{
    ContainerRuntime, ErrorCode,
    cluster::{InitOptions, init},
    raft::TypeConfig,
    types::{Command, ContainerId, Entry, ImageRef, Millis, Outcome, now_ms},
};
use openraft::{EntryPayload, type_config::alias::EntryOf};
use serde_json::{Value, json};
use std::{
    sync::OnceLock,
    time::{Duration, Instant},
};
use support::{Admin, Cluster, LONG, NodeOpts, Op, Rng, db, wait_until};

const HOUR: Millis = 3_600_000;
const MINUTE: Millis = 60_000;
const DAY: Millis = 24 * HOUR;
const TICK: Duration = Duration::from_secs(1);
const TEST_WAIT: Duration = Duration::from_secs(20);
static ORIGIN: OnceLock<Instant> = OnceLock::new();

fn ten() -> Millis {
    Utc.with_ymd_and_hms(2026, 12, 12, 10, 0, 0)
        .unwrap()
        .timestamp_millis()
}

fn utc(ms: Millis) -> String {
    DateTime::from_timestamp_millis(ms)
        .unwrap()
        .to_rfc3339_opts(SecondsFormat::Millis, true)
}

fn trace(stage: &str, data: Value) {
    let origin = ORIGIN.get_or_init(Instant::now);
    println!(
        "{}",
        json!({"stage":stage,"utc":utc(now_ms()),"elapsed_ms":origin.elapsed().as_millis(),"data":data})
    );
}

#[cfg(target_os = "linux")]
fn clock(at: Millis) {
    // The test runner loads this symbol only into this integration-test executable.
    unsafe {
        let ptr = libc::dlsym(libc::RTLD_DEFAULT, c"nca_fixture_set_time_ms".as_ptr());
        assert!(!ptr.is_null(), "run the test through run-clock.sh");
        let set: unsafe extern "C" fn(Millis) = std::mem::transmute(ptr);
        set(at);
    }
    assert_eq!(now_ms(), at, "daemon wall clock was not intercepted");
    trace("clock", json!({"millis":at}));
}

#[cfg(not(target_os = "linux"))]
fn clock(_: Millis) {
    panic!("run the controlled clock fixture on Linux");
}

fn status_path(app: &str) -> String {
    format!("/v3/apps/{app}/status")
}

fn app_spec(id: &str, max_runtime: Option<Millis>, scale: Value) -> Value {
    json!({
        "id":id, "image":"fixture/clock:1", "max_runtime":max_runtime,
        "reserved_cpu":0.1, "reserved_memory":16 * 1024 * 1024,
        "stop_timeout":500, "scale":scale, "requires":{"clock":"allowed"}
    })
}

fn assert_clock(status: &Value, limit: Option<Millis>, started: Option<Millis>) {
    assert_eq!(
        status["max_runtime"],
        json!(limit),
        "effective duration: {status}"
    );
    assert_eq!(
        status["started_at"],
        json!(started),
        "first execution: {status}"
    );
    let expires = started.zip(limit).map(|(start, duration)| start + duration);
    assert_eq!(status["expires_at"], json!(expires), "expiry: {status}");
}

struct Fixture {
    cluster: Cluster,
}

impl Fixture {
    async fn start(id: u8) -> Self {
        let mut cluster = Cluster::new(id).await;
        // The real loops use monotonic Tokio time; keep their usual trigger order.
        cluster.tweak = Some(|cfg| {
            cfg.reconcile_interval = TICK;
            cfg.snapshot_logs_since_last = 20_000;
            cfg.event_retention = Duration::from_secs(30 * 24 * 3600);
        });
        for _ in 0..3 {
            cluster.add_node(NodeOpts::default()).await;
        }
        cluster.start(0).await;
        let options = InitOptions {
            name: format!("activation-{id}"),
            advertise: cluster.nodes[0].advertise(),
            pod_cidr: "100.64.0.0/10".parse().unwrap(),
            machine_prefix: 24,
            restore: None,
            restore_authority: None,
            admin_sans: Vec::new(),
            reserve: Default::default(),
        };
        let base = init(cluster.nodes[0].node.as_ref().unwrap(), options)
            .await
            .unwrap();
        cluster.nodes[0].machine = Some(base.machine);
        cluster.admin_token = Some(base.api_key.clone());
        cluster.init_result = Some(base);
        cluster.kill(0).await;
        cluster.start(0).await;
        let fixture = Self { cluster };
        fixture.wait_local(0).await;
        let mut fixture = fixture;
        for node in 1..3 {
            let admin = fixture.api(0);
            let invite = admin
                .post("/v3/machines:invite", json!({"role":"controller"}))
                .await
                .unwrap();
            admin
                .post(
                    &format!("/v3/tokens/{}:confirm", invite["id"].as_str().unwrap()),
                    json!({}),
                )
                .await
                .unwrap();
            fixture
                .cluster
                .try_join(node, 0, invite["value"].as_str().unwrap())
                .await
                .unwrap();
            fixture.cluster.kill(node).await;
            fixture.cluster.start(node).await;
            fixture.wait_local(node).await;
        }
        wait_until(LONG, "three voting controllers", || async {
            let leader = fixture.current_leader()?;
            let raft = fixture.cluster.nodes[leader].cluster().raft.as_ref()?;
            (raft.membership().voters.len() == 3).then_some(())
        })
        .await;
        fixture.controllers("fixture ready").await;
        fixture
    }

    fn api(&self, node: usize) -> Admin {
        self.cluster.admin_of(node)
    }

    async fn wait_local(&self, node: usize) {
        wait_until(LONG, "node has booted and discovered a leader", || async {
            let status = self.api(node).get("/v3/local/status").await.ok()?;
            (status["initialised"] == true && !status["leader"].is_null()).then_some(())
        })
        .await;
    }

    fn current_leader(&self) -> Option<usize> {
        self.cluster.nodes.iter().find_map(|node| {
            let is_self = node
                .node
                .as_ref()?
                .cluster
                .as_ref()?
                .raft
                .as_ref()?
                .leader()?
                .is_self;
            is_self.then_some(node.idx)
        })
    }

    async fn leader(&self) -> usize {
        wait_until(LONG, "leader elected", || async { self.current_leader() }).await
    }

    async fn controllers(&self, stage: &str) {
        for node in self.cluster.nodes.iter().filter(|node| node.up()) {
            let raft = node.cluster().raft.as_ref().unwrap();
            let status = self.api(node.idx).get("/v3/cluster/status").await.unwrap();
            let mut view = json!({"node":node.idx,"raft":raft.leader(),"status":status});
            view["applied"] = json!(node.cluster().group_state().unwrap().applied());
            trace(stage, view);
        }
    }

    async fn label(&self, node: usize, key: &str) {
        let target = self.cluster.nodes[node].id();
        let path = format!("/v3/machines/{target}:label");
        let body = json!({"labels":{(key):"allowed"}});
        self.api(self.leader().await)
            .post(&path, body.clone())
            .await
            .unwrap();
        trace(
            "placement admitted",
            json!({"path":path,"request":body,"node":node}),
        );
    }

    async fn deploy(&self, node: usize, spec: &Value) -> Value {
        let body = json!({"resources":[{"kind":"app","spec":spec}]});
        let response = self
            .api(node)
            .post("/v3/deploy", body.clone())
            .await
            .unwrap();
        trace(
            "deployment",
            json!({"node":node,"request":body,"response":response}),
        );
        response
    }

    async fn action(
        &self,
        node: usize,
        app: &str,
        action: &str,
        request: Value,
    ) -> nabedra_container_apps::Result<Value> {
        let path = format!("/v3/apps/{app}:{action}");
        let result = self.api(node).post(&path, request.clone()).await;
        trace(
            "lifecycle request",
            json!({
                "node":node,"path":path,"request":request,
                "result":result.as_ref().ok(),"error":result.as_ref().err().map(|e| e.code),
            }),
        );
        result
    }

    async fn runtime(&self, node: usize, app: &str, limit: Option<Millis>) {
        self.action(node, app, "set-max-runtime", json!({"max_runtime":limit}))
            .await
            .unwrap();
    }

    async fn wait_status(
        &self,
        app: &str,
        name: &str,
        condition: impl Fn(&Value) -> bool,
    ) -> Value {
        let node = self.leader().await;
        let path = status_path(app);
        let started = Instant::now();
        loop {
            let result = self.api(node).get(&path).await;
            if let Ok(status) = &result
                && condition(status)
            {
                trace(name, json!({"node":node,"status":status}));
                return status.clone();
            }
            assert!(
                started.elapsed() < TEST_WAIT,
                "{app}: {name} timed out: {result:?}"
            );
            tokio::time::sleep(Duration::from_millis(25)).await;
        }
    }

    async fn observe(
        &self,
        stage: &str,
        app: &str,
        limit: Option<Millis>,
        started: Option<Millis>,
        stopped: bool,
    ) {
        let leader = self.leader().await;
        let fence = self.cluster.nodes[leader]
            .cluster()
            .group_state()
            .unwrap()
            .applied();
        for node in self.cluster.nodes.iter().filter(|node| node.up()) {
            let state = node.cluster().group_state().unwrap();
            wait_until(TEST_WAIT, "follower caught up", || async {
                (state.applied() >= fence).then_some(())
            })
            .await;
            let status = self.api(node.idx).get(&status_path(app)).await.unwrap();
            let allocations = state.allocations_of_app(app).unwrap();
            let db = db::open(&node.cfg.state_db()).unwrap();
            let activation: i64 = db
                .query_row(
                    "SELECT activation FROM app_activation WHERE app=?1",
                    [app],
                    |row| row.get(0),
                )
                .unwrap();
            trace(
                stage,
                json!({
                    "node":node.idx, "applied":state.applied(), "activation":activation,
                    "status":status, "allocations":allocations,
                    "started_utc":status["started_at"].as_i64().map(utc),
                    "expires_utc":status["expires_at"].as_i64().map(utc)
                }),
            );
            assert_clock(&status, limit, started);
            assert_eq!(status["stopped"], stopped, "{stage}: {status}");
        }
    }

    async fn pods(&self, app: &str) -> Vec<(String, u64)> {
        let node = self.leader().await;
        let mut pods = self
            .api(node)
            .list_all(&format!("/v3/apps/{app}/pods"))
            .await
            .unwrap()
            .into_iter()
            .map(|pod| {
                (
                    pod["id"].as_str().unwrap().into(),
                    pod["generation"].as_u64().unwrap(),
                )
            })
            .collect::<Vec<_>>();
        pods.sort();
        pods
    }

    async fn declaration(&self, app: &str) -> Value {
        self.api(self.leader().await)
            .get(&format!("/v3/apps/{app}"))
            .await
            .unwrap()
    }

    async fn applied(&self) -> u64 {
        self.cluster.nodes[self.leader().await]
            .cluster()
            .group_state()
            .unwrap()
            .applied()
    }

    async fn activation(&self, app: &str) -> u64 {
        let node = &self.cluster.nodes[self.leader().await];
        let id: i64 = db::open(&node.cfg.state_db())
            .unwrap()
            .query_row(
                "SELECT activation FROM app_activation WHERE app=?1",
                [app],
                |row| row.get(0),
            )
            .unwrap();
        u64::try_from(id).unwrap()
    }

    async fn timer(&self, command: Command) -> Outcome {
        let node = &self.cluster.nodes[self.leader().await];
        let raft = node.cluster().raft.as_ref().unwrap();
        let at = now_ms();
        let term = raft.leader().unwrap().term;
        let entry = Entry {
            at,
            command,
            idempotency: None,
        };
        let response = raft
            .propose_as_leader(term, entry.clone())
            .await
            .unwrap()
            .unwrap();
        trace(
            "queued timer delivered",
            json!({"term":term,"entry":entry,"outcome":response}),
        );
        response
    }

    async fn commits(&self, app: &str, after: u64) -> Vec<(i64, Command)> {
        let node = &self.cluster.nodes[self.leader().await];
        let state = node.cluster().group_state().unwrap();
        let log = db::open(&node.cfg.raft_db()).unwrap();
        let mut statement = log
            .prepare("SELECT idx,term,entry FROM log WHERE idx>?1 AND idx<=?2 ORDER BY idx")
            .unwrap();
        let rows = statement
            .query_map(
                [
                    i64::try_from(after).unwrap(),
                    i64::try_from(state.applied()).unwrap(),
                ],
                |row| {
                    Ok((
                        row.get::<_, i64>(0)?,
                        row.get::<_, i64>(1)?,
                        row.get::<_, Vec<u8>>(2)?,
                    ))
                },
            )
            .unwrap();
        let mut ordered = Vec::new();
        for row in rows {
            let (index, term, bytes) = row.unwrap();
            let envelope: EntryOf<TypeConfig> = serde_json::from_slice(&bytes).unwrap();
            let EntryPayload::Normal(entry) = envelope.payload else {
                continue;
            };
            if matches!(&entry.command,
                Command::SetMaxRuntime { app: id, .. } |
                Command::ExpireApp { app: id, .. } |
                Command::SetStopped { app: id, .. } if id == app)
            {
                trace(
                    "ordered applied command",
                    json!({
                        "app":app,"index":index,"term":term,"at":entry.at,"command":entry.command
                    }),
                );
                ordered.push((index, entry.command.clone()));
            }
        }
        ordered
    }

    fn processes(&self, app: &str) {
        let prefix = format!("{app}/main/");
        let calls: Vec<_> = self
            .cluster
            .world
            .calls()
            .iter()
            .filter(|c| {
                c.alloc.as_deref().is_some_and(|a| a.starts_with(&prefix))
                    && matches!(
                        c.op,
                        Op::Create | Op::Start | Op::StartFailed | Op::Stop | Op::Remove
                    )
            })
            .map(|c| {
                json!({"seq":c.seq,"node":c.machine,"op":format!("{:?}", c.op),
                "elapsed_ms":c.at.duration_since(*ORIGIN.get().unwrap()).as_millis(),
                "container":c.container,"allocation":c.alloc,"generation":c.generation})
            })
            .collect();
        let containers: Vec<_> = self
            .cluster
            .world
            .containers()
            .iter()
            .filter(|c| c.alloc().is_some_and(|a| a.starts_with(&prefix)))
            .map(|c| {
                json!({"id":c.id,"node":c.machine,"allocation":c.alloc(),
                "generation":c.generation(),"started_at":c.started_at,"image":c.spec.image,
                "exit_code":c.exit_code,"running":c.running(),"removed":c.removed})
            })
            .collect();
        trace(
            "process timeline",
            json!({"app":app,"calls":calls,"containers":containers}),
        );
    }

    async fn check_stops(&self, app: &str, expect: usize) {
        let node = &self.cluster.nodes[self.leader().await];
        let db = db::open(&node.cfg.state_db()).unwrap();
        let mut statement = db.prepare(
            "SELECT seq,ts FROM event WHERE type='app.stopped' AND json_extract(data,'$.app_id')=?1 ORDER BY seq",
        ).unwrap();
        let stops = statement
            .query_map([app], |row| Ok([row.get::<_, i64>(0)?, row.get(1)?]))
            .unwrap()
            .map(Result::unwrap)
            .collect::<Vec<_>>();
        trace("logical stops", json!({"app":app,"events":stops}));
        assert_eq!(stops.len(), expect, "logical app stops for {app}");
    }

    async fn stop_by_timer(&self, app: &str, at: Instant) {
        self.wait_status(app, "timer stop", |s| {
            s["stopped"] == true && s["reason"] == "max_runtime"
        })
        .await;
        let lag = at.elapsed();
        trace(
            "expiry lag",
            json!({"app":app,"observed_ms":lag.as_millis(),"interval_ms":TICK.as_millis()}),
        );
        assert!(
            lag <= 2 * TICK,
            "expiry exceeded two timer intervals: {lag:?}"
        );
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 6)]
#[ignore = "requires the Linux controlled-clock runner"]
async fn activation_clock_preserved() {
    let start = ten();
    clock(start - 30 * MINUTE);
    let mut fx = Fixture::start(244).await;
    let app = "single-clock";
    let mut spec = app_spec(app, Some(2 * HOUR), json!(3));
    let leader = fx.leader().await;
    fx.deploy(leader, &spec).await;
    fx.observe("placed on hold", app, Some(2 * HOUR), None, false)
        .await;
    let world = fx.cluster.world.clone();
    let late_one = world.hold_create("nca-single-clock-main-1-");
    let late_two = world.hold_create("nca-single-clock-main-2-");
    clock(start - 1);
    fx.observe("30 minutes pending", app, Some(2 * HOUR), None, false)
        .await;
    let pending = fx.pods(app).await;
    assert_eq!(pending.len(), 3);
    assert!(pending.iter().all(|(id, _)| id.ends_with(":pending")));
    clock(start);
    // A held create keeps every later start wave of its machine waiting. With the image there
    // already, the pods of a machine start in one wave: a pull that ends between two of them
    // would split it.
    for node in &fx.cluster.nodes {
        node.rt
            .pull(&ImageRef("docker.io/fixture/clock:1".into()), None)
            .await
            .unwrap();
    }
    for node in 0..3 {
        fx.label(node, "clock").await;
    }
    tokio::time::timeout(TEST_WAIT, late_one.reached.notified())
        .await
        .unwrap();
    tokio::time::timeout(TEST_WAIT, late_two.reached.notified())
        .await
        .unwrap();
    let pulls = |c: &&support::Call| matches!(c.op, Op::Pull(_));
    assert_eq!(
        world.calls().iter().filter(pulls).count(),
        3,
        "the image was on every machine before the pods"
    );
    fx.wait_status(app, "only first replica running", |s| {
        s["ready_pods"] == 1 && s["started_at"] == start
    })
    .await;
    fx.observe(
        "first replica at 10:00",
        app,
        Some(2 * HOUR),
        Some(start),
        false,
    )
    .await;
    clock(start + MINUTE);
    late_one.release.notify_one();
    fx.wait_status(app, "second replica running", |s| s["ready_pods"] == 2)
        .await;
    fx.observe(
        "late second replica",
        app,
        Some(2 * HOUR),
        Some(start),
        false,
    )
    .await;
    clock(start + 2 * MINUTE);
    late_two.release.notify_one();
    fx.wait_status(app, "three replicas running", |s| s["ready_pods"] == 3)
        .await;
    fx.observe(
        "late third replica",
        app,
        Some(2 * HOUR),
        Some(start),
        false,
    )
    .await;

    clock(start + 25 * MINUTE);
    let ordinal = "single-clock/main/0";
    let crashed = world.running_of(ordinal).into_iter().next().unwrap();
    let old = crashed.id;
    assert_eq!(world.crash(ordinal), 1);
    trace(
        "crashed replica",
        json!({"allocation":ordinal,"container":old,"exit_code":137}),
    );
    fx.cluster.nodes[crashed.machine]
        .rt
        .remove(&ContainerId(old.clone()))
        .await
        .unwrap();
    wait_until(TEST_WAIT, "crashed pod replaced", || async {
        world.running_of(ordinal).into_iter().find(|c| c.id != old)
    })
    .await;
    fx.wait_status(app, "replacement reported running", |s| {
        s["ready_pods"] == 3
    })
    .await;
    fx.observe(
        "after crash/replacement",
        app,
        Some(2 * HOUR),
        Some(start),
        false,
    )
    .await;

    clock(start + 50 * MINUTE);
    let old_pods = fx.pods(app).await;
    spec["image"] = json!("fixture/clock:2");
    let rolled = fx.deploy(fx.leader().await, &spec).await;
    let began = Instant::now();
    loop {
        let active = world.running_of("single-clock/main/");
        if active.len() == 3
            && active.iter().all(|container| {
                container
                    .generation()
                    .is_some_and(|generation| generation > old_pods[0].1)
            })
        {
            break;
        }
        assert!(
            began.elapsed() < TEST_WAIT,
            "new generation did not replace all old processes"
        );
        tokio::time::sleep(Duration::from_millis(300)).await;
        // The reconciler evaluates the real ten-second healthy window on this clock.
        clock(now_ms() + 11_000);
    }
    fx.observe(
        "after image rollout",
        app,
        Some(2 * HOUR),
        Some(start),
        false,
    )
    .await;
    assert_ne!(
        fx.pods(app).await,
        old_pods,
        "image change had no placement effect"
    );

    clock(start + 65 * MINUTE);
    let repeat = fx.deploy((fx.leader().await + 1) % 3, &spec).await;
    assert_eq!(repeat["revision"], rolled["revision"]);
    fx.observe(
        "after same declaration",
        app,
        Some(2 * HOUR),
        Some(start),
        false,
    )
    .await;
    fx.action(fx.leader().await, app, "start", json!({}))
        .await
        .unwrap();
    fx.observe(
        "after repeat start",
        app,
        Some(2 * HOUR),
        Some(start),
        false,
    )
    .await;

    clock(start + 90 * MINUTE);
    let prior = fx.leader().await;
    let old_term = fx.cluster.nodes[prior]
        .cluster()
        .raft
        .as_ref()
        .unwrap()
        .leader()
        .unwrap()
        .term;
    fx.cluster.kill(prior).await;
    let new = fx.leader().await;
    let term = fx.cluster.nodes[new]
        .cluster()
        .raft
        .as_ref()
        .unwrap()
        .leader()
        .unwrap()
        .term;
    assert_ne!(new, prior);
    assert!(term > old_term);
    fx.controllers("after leader failure").await;
    fx.observe(
        "clock after election",
        app,
        Some(2 * HOUR),
        Some(start),
        false,
    )
    .await;
    clock(start + 105 * MINUTE);
    fx.cluster.start(prior).await;
    fx.wait_local(prior).await;
    fx.controllers("after controller restart").await;
    fx.observe(
        "clock after controller restart",
        app,
        Some(2 * HOUR),
        Some(start),
        false,
    )
    .await;
    clock(start + 2 * HOUR - 1);
    fx.observe(
        "one millisecond before deadline",
        app,
        Some(2 * HOUR),
        Some(start),
        false,
    )
    .await;
    let boundary = Instant::now();
    clock(start + 2 * HOUR);
    fx.stop_by_timer(app, boundary).await;
    fx.observe(
        "exact original deadline",
        app,
        Some(2 * HOUR),
        Some(start),
        true,
    )
    .await;
    fx.check_stops(app, 1).await;
    fx.processes(app);

    let zero = "zero-clock";
    let start = start + DAY;
    clock(start);
    let autoscale = json!({"min":0,"max":3,"scale_up_cooldown":1,"scale_down_cooldown":1,
        "rules":[{"type":"custom","name":"demand","target":1,"aggregation":"total","source":"external"}]});
    fx.deploy(
        fx.leader().await,
        &app_spec(zero, Some(2 * HOUR), autoscale),
    )
    .await;
    let demand_path = format!("/v3/apps/{zero}/metrics");
    for (offset, demand) in [(0, 3), (30 * MINUTE, 0), (60 * MINUTE, 3), (90 * MINUTE, 0)] {
        clock(start + offset);
        let body = json!({"name":"demand","value":demand});
        fx.api(fx.leader().await)
            .post(&demand_path, body.clone())
            .await
            .unwrap();
        trace(
            "external metric",
            json!({"request":body,"path":demand_path}),
        );
        fx.wait_status(zero, "autoscaled and settled", |s| {
            s["desired_pods"] == demand
                && s["ready_pods"] == demand
                && (demand == 0 || !s["started_at"].is_null())
        })
        .await;
        if demand == 0 {
            wait_until(TEST_WAIT, "no live replicas", || async {
                world
                    .running_of("zero-clock/main/")
                    .is_empty()
                    .then_some(())
            })
            .await;
        }
        fx.observe(
            "clock after autoscale",
            zero,
            Some(2 * HOUR),
            Some(start),
            false,
        )
        .await;
    }
    clock(start + 2 * HOUR - 1);
    fx.observe(
        "zero replicas one millisecond before expiry",
        zero,
        Some(2 * HOUR),
        Some(start),
        false,
    )
    .await;
    let boundary = Instant::now();
    clock(start + 2 * HOUR);
    fx.stop_by_timer(zero, boundary).await;
    fx.observe(
        "zero-replica expiry",
        zero,
        Some(2 * HOUR),
        Some(start),
        true,
    )
    .await;
    fx.check_stops(zero, 1).await;
    let old_activation = fx.activation(zero).await;
    let restart = start + 2 * HOUR + MINUTE;
    clock(restart);
    fx.action(fx.leader().await, zero, "start", json!({}))
        .await
        .unwrap();
    assert_ne!(fx.activation(zero).await, old_activation);
    fx.observe(
        "new activation pending after explicit start",
        zero,
        Some(2 * HOUR),
        None,
        false,
    )
    .await;
    fx.api(fx.leader().await)
        .post(&demand_path, json!({"name":"demand","value":3}))
        .await
        .unwrap();
    fx.wait_status(zero, "three pods in explicit start", |s| {
        s["ready_pods"] == 3
    })
    .await;
    fx.observe(
        "new first execution and default deadline",
        zero,
        Some(2 * HOUR),
        Some(restart),
        false,
    )
    .await;
    fx.processes(zero);

    let unlimited = "unlimited-clock";
    let start = start + DAY;
    clock(start);
    fx.deploy(fx.leader().await, &app_spec(unlimited, None, json!(3)))
        .await;
    fx.wait_status(unlimited, "unlimited app running", |s| s["ready_pods"] == 3)
        .await;
    for hours in 0..=3 {
        clock(start + hours * HOUR);
        tokio::time::sleep(TICK).await;
        fx.observe("unlimited observation", unlimited, None, Some(start), false)
            .await;
        assert_eq!(world.running_of("unlimited-clock/main/").len(), 3);
    }
    fx.check_stops(unlimited, 0).await;
    fx.processes(unlimited);
    fx.cluster.shutdown_all().await;
}

#[derive(Debug, PartialEq)]
struct Desired {
    cluster_revision: Value,
    revision: Value,
    generation: Value,
    declaration: Value,
    pods: Vec<(String, u64)>,
    activation: u64,
}

async fn desired(fixture: &Fixture, app: &str) -> Desired {
    let node = fixture.leader().await;
    let status = fixture.api(node).get(&status_path(app)).await.unwrap();
    Desired {
        cluster_revision: fixture.api(node).get("/v3/cluster/status").await.unwrap()["revision"]
            .clone(),
        revision: status["revision"].clone(),
        generation: status["generation"].clone(),
        declaration: fixture.declaration(app).await,
        pods: fixture.pods(app).await,
        activation: fixture.activation(app).await,
    }
}

fn expiry(app: &str, activation: u64, expires_at: Millis) -> Command {
    Command::ExpireApp {
        app: app.into(),
        activation,
        expires_at,
    }
}

async fn denied(fixture: &Fixture, node: usize, app: &str) {
    let admin = fixture.api(node);
    let credential = admin
        .post(
            "/v3/tokens",
            json!({
                "scope":"deploy","workloads":[format!("app/{app}")]
            }),
        )
        .await
        .unwrap();
    admin
        .post(
            &format!("/v3/tokens/{}:confirm", credential["id"].as_str().unwrap()),
            json!({}),
        )
        .await
        .unwrap();
    let api = Admin::tls(
        fixture.cluster.nodes[node].listen(),
        credential["value"].as_str(),
    );
    let before = desired(fixture, app).await;
    let before_status = admin.get(&status_path(app)).await.unwrap();
    assert_eq!(api.get(&status_path(app)).await.unwrap(), before_status);
    let request = json!({"max_runtime":9 * HOUR});
    let path = format!("/v3/apps/{app}:set-max-runtime");
    let before_commit = fixture.applied().await;
    let error = api.post(&path, request.clone()).await.unwrap_err();
    trace(
        "denied deployment credential",
        json!({
            "scope":"deploy","workloads":[format!("app/{app}")],"node":node,
            "path":path,"request":request,"error":error.code
        }),
    );
    assert_eq!(error.code, ErrorCode::Forbidden);
    assert_eq!(before, desired(fixture, app).await);
    assert_eq!(before_status, admin.get(&status_path(app)).await.unwrap());
    assert!(fixture.commits(app, before_commit).await.is_empty());
}

async fn override_examples(fixture: &Fixture, start: Millis) {
    let changed = "clock-declaration";
    let pending = "clock-pending";
    let cleared = "clock-clear";
    let shortened = "clock-shorten";
    clock(start);
    let leader = fixture.leader().await;
    for app in [changed, pending, cleared, shortened] {
        let mut spec = app_spec(app, Some(2 * HOUR), json!(3));
        if app == pending {
            spec["requires"] = json!({"pending-clock":"allowed"});
        }
        fixture.deploy(leader, &spec).await;
    }
    for app in [changed, cleared, shortened] {
        fixture
            .wait_status(app, "three pods before a changed limit", |s| {
                s["ready_pods"] == 3
            })
            .await;
        fixture
            .observe(
                "two-hour declaration",
                app,
                Some(2 * HOUR),
                Some(start),
                false,
            )
            .await;
    }
    fixture
        .observe(
            "before pending override",
            pending,
            Some(2 * HOUR),
            None,
            false,
        )
        .await;
    let before = desired(fixture, pending).await;
    clock(start + 10 * MINUTE);
    fixture
        .runtime((leader + 1) % 3, pending, Some(3 * HOUR))
        .await;
    fixture
        .observe(
            "override while pending",
            pending,
            Some(3 * HOUR),
            None,
            false,
        )
        .await;
    assert_eq!(before, desired(fixture, pending).await);
    let pending_start = start + 11 * MINUTE;
    clock(pending_start);
    fixture.label(0, "pending-clock").await;
    fixture
        .wait_status(pending, "pending app first runs", |s| s["ready_pods"] == 3)
        .await;
    fixture
        .observe(
            "pending override used at first execution",
            pending,
            Some(3 * HOUR),
            Some(pending_start),
            false,
        )
        .await;

    clock(start + 90 * MINUTE);
    fixture
        .deploy(
            (leader + 1) % 3,
            &app_spec(changed, Some(4 * HOUR), json!(3)),
        )
        .await;
    fixture
        .observe(
            "new declaration without override",
            changed,
            Some(4 * HOUR),
            Some(start),
            false,
        )
        .await;

    let before = desired(fixture, cleared).await;
    let old_activation = fixture.activation(cleared).await;
    let old_timer = expiry(cleared, old_activation, start + 2 * HOUR);
    fixture.runtime((leader + 2) % 3, cleared, None).await;
    fixture
        .observe(
            "explicit null while running",
            cleared,
            None,
            Some(start),
            false,
        )
        .await;
    assert_eq!(before, desired(fixture, cleared).await);
    fixture
        .deploy(leader, &app_spec(cleared, Some(4 * HOUR), json!(3)))
        .await;
    fixture
        .observe(
            "null persists through redeploy",
            cleared,
            None,
            Some(start),
            false,
        )
        .await;
    assert_eq!(fixture.declaration(cleared).await["max_runtime"], 4 * HOUR);

    let short_before = desired(fixture, shortened).await;
    let boundary = Instant::now();
    fixture
        .runtime((leader + 1) % 3, shortened, Some(HOUR))
        .await;
    fixture.stop_by_timer(shortened, boundary).await;
    fixture
        .observe(
            "shortened below elapsed",
            shortened,
            Some(HOUR),
            Some(start),
            true,
        )
        .await;
    fixture.check_stops(shortened, 1).await;
    let short_after = desired(fixture, shortened).await;
    assert_eq!(short_before.revision, short_after.revision);
    assert_eq!(short_before.cluster_revision, short_after.cluster_revision);
    assert_eq!(short_before.generation, short_after.generation);
    assert_eq!(short_before.declaration, short_after.declaration);
    assert_eq!(short_before.activation, short_after.activation);
    let world = &fixture.cluster.world;
    assert_eq!(
        world
            .calls()
            .iter()
            .filter(|c| matches!(c.op, Op::Create)
                && c.alloc
                    .as_deref()
                    .is_some_and(|alloc| alloc.starts_with("clock-shorten/")))
            .count(),
        3
    );

    let no_timer_since = fixture.applied().await;
    clock(start + 2 * HOUR + 2 * TICK.as_millis() as i64 + 1);
    tokio::time::sleep(2 * TICK).await;
    assert!(fixture.commits(cleared, no_timer_since).await.is_empty());
    assert_eq!(fixture.timer(old_timer).await, Outcome::Ignored);
    fixture
        .observe(
            "no expiry past the cleared deadline",
            cleared,
            None,
            Some(start),
            false,
        )
        .await;
    fixture.check_stops(cleared, 0).await;
    for app in [pending, changed, cleared, shortened] {
        fixture.processes(app);
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 6)]
#[ignore = "requires the Linux controlled-clock runner"]
async fn activation_override_order_and_races() {
    let initial = ten();
    clock(initial - 30 * MINUTE);
    let mut fx = Fixture::start(245).await;
    for node in 0..3 {
        fx.label(node, "clock").await;
    }
    let seeds: u64 = std::env::var("NCA_CLOCK_SEEDS").map_or(20, |n| n.parse().unwrap());
    assert!((1..=20).contains(&seeds));
    for seed in 0..seeds {
        let start = initial + seed as i64 * DAY;
        let extension = format!("extend-first-{seed}");
        let expiration = format!("timer-first-{seed}");
        let mut rng = Rng::new(seed);
        let deploy_node = rng.below(3) as usize;
        let extension_node = rng.below(3) as usize;
        let expiration_node = rng.below(3) as usize;
        let delay = Duration::from_millis(rng.below(100));
        clock(start);
        trace(
            "race seed",
            json!({
                "seed":seed,"deploy":deploy_node,"extension":extension_node,
                "timer_first_override":expiration_node,"delivery_jitter_ms":delay.as_millis()
            }),
        );
        let before_commit = fx.applied().await;
        for app in [&extension, &expiration] {
            fx.deploy(deploy_node, &app_spec(app, Some(2 * HOUR), json!(3)))
                .await;
            fx.wait_status(app, "race replicas running", |s| s["ready_pods"] == 3)
                .await;
            fx.observe(
                "race first execution",
                app,
                Some(2 * HOUR),
                Some(start),
                false,
            )
            .await;
        }
        let ext_before = desired(&fx, &extension).await;
        let expiration_before = desired(&fx, &expiration).await;
        let queued = expiry(&extension, ext_before.activation, start + 2 * HOUR);
        let old_stop = expiry(&expiration, expiration_before.activation, start + 2 * HOUR);
        trace(
            "original timer candidates",
            json!({"override_first":queued,"timer_first":old_stop}),
        );
        clock(start + 90 * MINUTE);
        if seed == 0 {
            denied(&fx, extension_node, &extension).await;
        }
        fx.runtime(extension_node, &extension, Some(3 * HOUR)).await;
        fx.observe(
            "extension before timer",
            &extension,
            Some(3 * HOUR),
            Some(start),
            false,
        )
        .await;
        assert_eq!(
            ext_before,
            desired(&fx, &extension).await,
            "override changed desired state"
        );

        let boundary = Instant::now();
        clock(start + 2 * HOUR);
        tokio::time::sleep(delay).await;
        assert_eq!(
            fx.timer(queued).await,
            Outcome::Ignored,
            "old deadline stopped extended activation"
        );
        fx.observe(
            "old timer applied after extension",
            &extension,
            Some(3 * HOUR),
            Some(start),
            false,
        )
        .await;
        assert_eq!(ext_before, desired(&fx, &extension).await);
        fx.check_stops(&extension, 0).await;
        fx.stop_by_timer(&expiration, boundary).await;
        fx.observe(
            "timer committed before extension",
            &expiration,
            Some(2 * HOUR),
            Some(start),
            true,
        )
        .await;
        fx.check_stops(&expiration, 1).await;
        fx.wait_status(&expiration, "expired replicas stopped", |s| {
            s["running_pods"] == 0
        })
        .await;
        wait_until(TEST_WAIT, "expired replica placements removed", || async {
            fx.pods(&expiration).await.is_empty().then_some(())
        })
        .await;
        let failed = fx
            .action(
                expiration_node,
                &expiration,
                "set-max-runtime",
                json!({"max_runtime":3*HOUR}),
            )
            .await
            .unwrap_err();
        assert_eq!(failed.code, ErrorCode::Conflict);
        fx.observe(
            "extension after timer rejected",
            &expiration,
            Some(2 * HOUR),
            Some(start),
            true,
        )
        .await;
        assert!(fx.pods(&expiration).await.is_empty());
        assert_eq!(
            fx.cluster
                .world
                .calls()
                .iter()
                .filter(|c| matches!(c.op, Op::Create)
                    && c.alloc
                        .as_deref()
                        .is_some_and(|a| a.starts_with(&format!("{expiration}/"))))
                .count(),
            3
        );
        assert_eq!(
            fx.declaration(&expiration).await,
            expiration_before.declaration
        );

        let ext_commits = fx.commits(&extension, before_commit).await;
        let stop_commits = fx.commits(&expiration, before_commit).await;
        assert!(matches!(
            ext_commits.as_slice(),
            [
                (_, Command::SetMaxRuntime { .. }),
                (_, Command::ExpireApp { .. })
            ]
        ));
        assert!(matches!(
            stop_commits.as_slice(),
            [
                (_, Command::ExpireApp { .. }),
                (_, Command::SetMaxRuntime { .. })
            ]
        ));
        fx.deploy(deploy_node, &app_spec(&extension, Some(4 * HOUR), json!(3)))
            .await;
        fx.observe(
            "override after four-hour redeploy",
            &extension,
            Some(3 * HOUR),
            Some(start),
            false,
        )
        .await;
        assert_eq!(fx.declaration(&extension).await["max_runtime"], 4 * HOUR);

        let restarted = start + 2 * HOUR + MINUTE;
        clock(restarted);
        fx.action(expiration_node, &expiration, "start", json!({}))
            .await
            .unwrap();
        assert_ne!(
            fx.activation(&expiration).await,
            expiration_before.activation
        );
        fx.wait_status(&expiration, "fresh activation has three pods", |s| {
            s["ready_pods"] == 3
        })
        .await;
        let new_pods = fx.pods(&expiration).await;
        assert_ne!(new_pods, expiration_before.pods);
        assert_eq!(
            fx.timer(old_stop).await,
            Outcome::Ignored,
            "old activation timer applied"
        );
        assert_eq!(fx.pods(&expiration).await, new_pods);
        fx.observe(
            "old activation replay after explicit start",
            &expiration,
            Some(2 * HOUR),
            Some(restarted),
            false,
        )
        .await;
        fx.check_stops(&expiration, 1).await;
        for app in [&extension, &expiration] {
            fx.commits(app, before_commit).await;
            fx.processes(app);
            fx.api(deploy_node)
                .delete(&format!("/v3/apps/{app}"))
                .await
                .unwrap();
            let prefix = format!("{app}/main/");
            wait_until(TEST_WAIT, "deleted race pods stopped", || async {
                fx.cluster
                    .world
                    .running_of(&prefix)
                    .is_empty()
                    .then_some(())
            })
            .await;
        }
        trace(
            "seed passed",
            json!({"seed":seed,"orders":["override-first","timer-first"]}),
        );
    }
    override_examples(&fx, initial + 21 * DAY).await;
    fx.cluster.shutdown_all().await;
}
