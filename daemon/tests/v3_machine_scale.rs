//! 1.2.2 `MachineScale` in a simulated cluster (record VMS-001 of
//! docs/testing/1.2.2/daemon/rubrics/machine_scale.csv) and the observations of VDEL-001
//! (docs/testing/1.2.2/daemon/rubrics/removal.csv) that need a running daemon: the removed 1.0.0
//! machine autoscaling leaves no table, no peer command and no event type.
//!
//! Three scenarios, each on a cluster of real nodes over loopback with the fake runtime:
//!
//! - `machine_scale_bounds_in_a_cluster`: `MachineScale(min=2, max=3)` with three controllers
//!   and workers that join one by one: the floor event, the ceiling, `machine.idle`, the floor
//!   under an infrastructure drain, `GET /v3/machine-scale` at every step, and two leader
//!   changes.
//! - `machine_scale_responder_rules_and_unbounded_control`: a responder for `capacity.needed`
//!   needs a `MachineScale`; a cluster without one behaves as in 1.2.1.
//! - `removed_machine_autoscaling_has_no_state_or_wire_path`: VDEL-001.
//!
//! Timings are cluster settings (`capacity_grace`, `capacity_repeat`, `idle_after`) shortened to
//! seconds. Event times are the commit times the daemon stamps (`timestamp`, Unix ms).
//!
//! Assertion messages start with the sentence of the pass criteria they check: `[S1]` to `[S11]`
//! for VMS-001 and `[D1]` to `[D4]` for the VDEL-001 parts. The sentences are, in order:
//!
//! - S1 the floor event with no worker and its exact fields
//! - S2 `needed` 1 after one worker joined
//! - S3 the floor episode closes at two staying workers
//! - S4 the pending event with `room` 1
//! - S5 silence at the ceiling for two repeats, and the pending reason in `apps.pods`
//! - S6 exactly one `machine.idle`
//! - S7 the infrastructure drain accepted at three staying workers, refused at two, admin allowed
//! - S8 `GET /v3/machine-scale` equal to the observed state at each step
//! - S9 leader change after the floor event and after the idle event
//! - S10 a responder without `MachineScale` is `invalid`, `DELETE` with it is `conflict`
//! - S11 the control cluster without `MachineScale`

#![cfg(feature = "integration-faults")]

#[path = "support/v2_machines.rs"]
mod mach;
mod support;

use mach::{MIB, Spec};
use nabedra_container_apps::ErrorCode;
use nabedra_container_apps::cluster::{InitOptions, init, keys};
use nabedra_container_apps::state::StateReader;
use nabedra_container_apps::state::shortage::FLOOR_KEY;
use nabedra_container_apps::types::{Command, FactsReport, event_type, now_ms};
use serde_json::{Value, json};
use std::time::{Duration, Instant};
use support::v2::*;
use support::v3::{invite_v3, scoped_credential_v3, wait_serving_v3};
use support::{Admin, Cluster, LONG, NodeOpts, SHORT, db, wait_until};

/// One scenario at a time: the windows below are measured against a real clock.
static FIXTURE: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());

const GRACE: Duration = Duration::from_secs(2);
const REPEAT: Duration = Duration::from_secs(15);
const IDLE: Duration = Duration::from_secs(6);
/// `idle_after` while the fixture is built, so no machine reports idle by accident.
const IDLE_HELD: Duration = Duration::from_secs(600);

// ───────────────────────────── requests ─────────────────────────────

fn v3<'a>(api: &'a V2, method: &str, path: &str) -> Call<'a> {
    api.call(method, path).version("3")
}

async fn list_all(api: &V2, path: &str) -> Vec<Value> {
    let mut out = Vec::new();
    let mut token: Option<String> = None;
    loop {
        let mut call = v3(api, "GET", path).query("limit", "1000");
        if let Some(t) = &token {
            call = call.query("page_token", t);
        }
        let page = call.send().await.ok();
        out.extend(page["items"].as_array().cloned().unwrap_or_default());
        match page["next_page_token"].as_str() {
            Some(t) if !t.is_empty() => token = Some(t.to_string()),
            _ => return out,
        }
    }
}

/// The events of `types` from the start of the log, ascending; `None` while the node cannot
/// answer (an election).
async fn events_try(api: &V2, types: &str) -> Option<Vec<Value>> {
    let r = v3(api, "GET", "/v3/events")
        .queries(&[("cursor", "0"), ("types", types), ("limit", "1000")])
        .send()
        .await;
    r.is_success().then(|| r.items())
}

async fn deploy(api: &V2, resources: Vec<Value>) -> Resp {
    v3(api, "POST", "/v3/deploy")
        .json(json!({ "resources": resources }))
        .send()
        .await
}

fn machine_scale(min: u64, max: u64) -> Value {
    json!({"kind": "machine_scale", "spec": {"min": min, "max": max}})
}

/// An image given in the object form. The string form `"image": "ref"` is refused by this
/// build: `v3::split_image` removes a string `image` from the spec and returns, so the deploy
/// answers `invalid` at `image: required`. The object form `{"ref": ...}` takes the other
/// branch and is accepted; it is what these scenarios use.
fn image(reference: &str) -> Value {
    json!({ "ref": reference })
}

/// An app without a port: its pods run on the fake runtime. 0.9 cores each, so a worker of one
/// core holds exactly one.
fn load_app(id: &str, scale: u32) -> Value {
    json!({"kind": "app", "spec": {
        "id": id, "image": image("fixture/load:1"), "port": null, "scale": scale,
        "reserved_cpu": 0.9, "reserved_memory": 64 * MIB,
        "max_cpu": 1.0, "max_memory": 128 * MIB, "stop_timeout": 1_000,
    }})
}

fn responder_job() -> Value {
    json!({"kind": "job", "spec": {
        "id": "provisioner", "image": image("fixture/provisioner:1"), "on": ["capacity.needed"],
        "reserved_cpu": 0.1, "reserved_memory": 32 * MIB, "timeout": 300_000,
        "infrastructure": true,
    }})
}

fn ts(e: &Value) -> i64 {
    e["timestamp"].as_i64().expect("event timestamp")
}

fn data<'a>(e: &'a Value, key: &str) -> &'a Value {
    &e["data"][key]
}

fn reason(e: &Value) -> &str {
    e["data"]["reason"].as_str().unwrap_or("")
}

fn floor_of(events: &[Value]) -> Vec<Value> {
    events
        .iter()
        .filter(|e| reason(e) == "min")
        .cloned()
        .collect()
}

fn pending_of(events: &[Value]) -> Vec<Value> {
    events
        .iter()
        .filter(|e| reason(e) == "pending")
        .cloned()
        .collect()
}

fn keys_of(v: &Value) -> Vec<String> {
    let mut k: Vec<String> = v
        .as_object()
        .unwrap_or_else(|| panic!("not an object: {v}"))
        .keys()
        .cloned()
        .collect();
    k.sort();
    k
}

fn brief(events: &[Value]) -> Vec<String> {
    events
        .iter()
        .map(|e| format!("#{} {} {}", e["id"], e["type"], e["data"]))
        .collect()
}

/// A time with second precision and a `Z`, as `pending_since` is written.
fn is_iso_utc(s: &str) -> bool {
    s.len() == 20 && s.ends_with('Z') && s.as_bytes()[10] == b'T'
}

/// The exact fields of a floor event: no pod, zero sizes, empty requirements.
#[track_caller]
fn assert_floor_event(e: &Value, needed: u64, room: u64, joining: u64, machines: u64, what: &str) {
    assert_eq!(e["type"], json!("capacity.needed"), "{what}: {e}");
    assert_eq!(
        keys_of(&e["data"]),
        [
            "architectures",
            "joining",
            "largest_pod",
            "machines",
            "needed",
            "pending_pods",
            "pending_since",
            "preferred_zone",
            "reason",
            "requested",
            "required_zone",
            "requires",
            "room",
            "shortage_id"
        ],
        "{what}: the fields of the event: {e}"
    );
    assert_eq!(*data(e, "reason"), json!("min"), "{what}: reason: {e}");
    assert_eq!(*data(e, "needed"), json!(needed), "{what}: needed: {e}");
    assert_eq!(*data(e, "room"), json!(room), "{what}: room: {e}");
    assert_eq!(
        *data(e, "pending_pods"),
        json!(0),
        "{what}: pending_pods: {e}"
    );
    for key in ["requested", "largest_pod"] {
        let v = data(e, key);
        assert_eq!(v["cpu"].as_f64(), Some(0.0), "{what}: {key}.cpu: {e}");
        assert_eq!(v["memory"], json!("0"), "{what}: {key}.memory: {e}");
        assert_eq!(v["disk"], json!("0"), "{what}: {key}.disk: {e}");
    }
    assert_eq!(
        *data(e, "architectures"),
        json!([]),
        "{what}: architectures: {e}"
    );
    assert_eq!(*data(e, "requires"), json!({}), "{what}: requires: {e}");
    assert!(
        data(e, "required_zone").is_null(),
        "{what}: required_zone: {e}"
    );
    assert!(
        data(e, "preferred_zone").is_null(),
        "{what}: preferred_zone: {e}"
    );
    assert_eq!(*data(e, "joining"), json!(joining), "{what}: joining: {e}");
    assert_eq!(
        *data(e, "machines"),
        json!(machines),
        "{what}: machines: {e}"
    );
    assert!(
        data(e, "shortage_id")
            .as_str()
            .is_some_and(|s| s.starts_with("sh-")),
        "{what}: shortage_id: {e}"
    );
    assert!(
        data(e, "pending_since").as_str().is_some_and(is_iso_utc),
        "{what}: pending_since: {e}"
    );
}

// ───────────────────────────── the cluster ─────────────────────────────

/// Controllers first (nodes `0..controllers`), then the workers that have not joined yet.
struct Env {
    c: Cluster,
    next_worker: usize,
    isolated: Option<usize>,
}

/// A controller too small for any pod of these tests.
fn controller_spec() -> Spec {
    Spec::exact(0.25, 256, 10)
}

/// A worker of one core: it holds one pod of `load_app`.
fn worker_spec() -> Spec {
    Spec::exact(1.0, 1024, 20)
}

/// Makes node `i` report exactly `spec` (a node measures the real host otherwise).
async fn inject(c: &Cluster, i: usize, spec: &Spec) {
    wait_until(
        SHORT,
        &format!("node {i} measured its facts"),
        || async move {
            let raw = c.nodes[i].node.as_ref()?.local.get(keys::FACTS).ok()??;
            serde_json::from_slice::<FactsReport>(&raw).ok().map(|_| ())
        },
    )
    .await;
    c.nodes[i]
        .node
        .as_ref()
        .expect("node is up")
        .local
        .put(keys::FACTS, &serde_json::to_vec(&spec.report()).unwrap())
        .expect("write facts");
}

impl Env {
    /// `controllers` enrolled controllers with `controller_specs`, and `workers` nodes created
    /// but not started. `idle_after` is held at ten minutes until a test releases it.
    async fn start(
        test_id: u8,
        controllers: usize,
        workers: usize,
        repeat: Duration,
        controller_spec: Spec,
    ) -> Env {
        let mut c = Cluster::new(test_id).await;
        for _ in 0..controllers + workers {
            let i = c.add_node(NodeOpts::default()).await;
            let cfg = &mut c.nodes[i].cfg;
            // No pod can land on a node before its size is injected.
            cfg.reserve = mach::hidden();
            cfg.snapshot_logs_since_last = 20_000;
            cfg.capacity_grace = GRACE;
            cfg.capacity_repeat = repeat;
            cfg.idle_after = IDLE_HELD;
        }
        c.start(0).await;
        let initialised = init(
            c.nodes[0].node.as_ref().unwrap(),
            InitOptions {
                name: format!("machine-scale-{test_id}"),
                advertise: c.nodes[0].advertise(),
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
        c.nodes[0].machine = Some(initialised.machine);
        c.admin_token = Some(initialised.api_key.clone());
        c.init_result = Some(initialised);
        c.kill(0).await;
        c.start(0).await;
        wait_serving_v3(&c, 0, true).await;
        for node in 1..controllers {
            let token = invite_v3(&c, 0, "controller").await;
            c.try_join(node, 0, &token)
                .await
                .unwrap_or_else(|e| panic!("join controller {node}: {e}"));
            c.kill(node).await;
            c.start(node).await;
            wait_serving_v3(&c, node, true).await;
        }
        let want = if controllers >= 3 { 3 } else { 1 };
        wait_until(LONG, &format!("{want} voting controllers"), || async {
            let leader = c.nodes.iter().take(controllers).find_map(|node| {
                let raft = node.node.as_ref()?.cluster.as_ref()?.raft.as_ref()?;
                raft.leader()?.is_self.then_some(raft)
            })?;
            (leader.membership().voters.len() == want).then_some(())
        })
        .await;
        let env = Env {
            c,
            next_worker: controllers,
            isolated: None,
        };
        for i in 0..controllers {
            inject(&env.c, i, &controller_spec).await;
        }
        for i in 0..controllers {
            env.wait_profile(i, &controller_spec).await;
        }
        env
    }

    /// The node that leads in the highest term among the nodes that are not cut off.
    fn leader_idx(&self) -> Option<usize> {
        self.c
            .nodes
            .iter()
            .filter(|n| Some(n.idx) != self.isolated)
            .filter_map(|n| {
                let raft = n.node.as_ref()?.cluster.as_ref()?.raft.as_ref()?;
                let l = raft.leader()?;
                l.is_self.then_some((l.term, n.idx))
            })
            .max()
            .map(|(_, idx)| idx)
    }

    async fn leader(&self) -> usize {
        wait_until(LONG, "a leader is elected", || async { self.leader_idx() }).await
    }

    fn api_opt(&self) -> Option<V2> {
        self.leader_idx().map(|i| V2::node_local(&self.c, i))
    }

    async fn api(&self) -> V2 {
        V2::node_local(&self.c, self.leader().await)
    }

    fn state_opt(&self) -> Option<StateReader> {
        let i = self.leader_idx()?;
        self.c.nodes[i].cluster().group_state().cloned()
    }

    async fn state(&self) -> StateReader {
        wait_until(LONG, "the leader's state", || async { self.state_opt() }).await
    }

    /// Waits until the committed record of node `n` shows `spec`.
    async fn wait_profile(&self, n: usize, spec: &Spec) {
        let id = self.c.nodes[n].id().to_string();
        let want = (spec.cpu_milli as i64, spec.memory as i64, spec.disk as i64);
        wait_until(
            LONG,
            &format!("node {n}'s record shows its injected size"),
            || async {
                let api = self.api_opt()?;
                let r = v3(&api, "GET", &format!("/v3/machines/{id}")).send().await;
                if r.status != 200 {
                    return None;
                }
                let res = mach::four(&r.json["resources"]);
                (res[0] == want && res[1] == want).then_some(())
            },
        )
        .await;
    }

    async fn set_config(&self, key: &str, value_ms: u64) {
        wait_until(LONG, &format!("commit setting {key}"), || async {
            let l = self.leader_idx()?;
            let raft = self.c.nodes[l].cluster().raft.as_ref()?;
            let r = raft
                .propose(
                    Command::SetClusterConfig {
                        key: key.to_string(),
                        value: json!(value_ms),
                    },
                    None,
                )
                .await
                .ok()?;
            r.ok().map(|_| ())
        })
        .await;
    }

    // ── workers ──

    /// `POST /v3/machines:invite` for a worker (confirmed); returns the node that will use it
    /// and the join token.
    async fn invite_worker(&mut self) -> (usize, String) {
        let node = self.next_worker;
        self.next_worker += 1;
        let leader = self.leader().await;
        let token = invite_v3(&self.c, leader, "worker").await;
        (node, token)
    }

    /// The worker `node` joins with `token`, restarts into its enrolled state, reports `spec`
    /// and is joined, reachable and active.
    async fn join_worker(&mut self, node: usize, token: &str, spec: &Spec) {
        let peer = self.leader().await;
        self.c
            .try_join(node, peer, token)
            .await
            .unwrap_or_else(|e| panic!("join worker {node}: {e}"));
        self.c.kill(node).await;
        self.c.start(node).await;
        wait_serving_v3(&self.c, node, false).await;
        let id = self.c.nodes[node].id();
        wait_until(LONG, "the joined worker is reachable", || async {
            let rec = self.state_opt()?.machine(id).ok()??;
            rec.eligible().then_some(())
        })
        .await;
        inject(&self.c, node, spec).await;
        self.wait_profile(node, spec).await;
    }

    /// Workers (nodes `from..`) that are joined, reachable and active in the leader's state.
    async fn staying(&self, workers: &[usize]) -> usize {
        let state = self.state().await;
        workers
            .iter()
            .filter(|&&i| {
                state
                    .machine(self.c.nodes[i].id())
                    .ok()
                    .flatten()
                    .is_some_and(|m| m.eligible())
            })
            .count()
    }

    // ── observation ──

    async fn needed(&self) -> Vec<Value> {
        wait_until(LONG, "capacity.needed events are readable", || async {
            events_try(&self.api_opt()?, "capacity.needed").await
        })
        .await
    }

    async fn idle_events(&self) -> Vec<Value> {
        wait_until(LONG, "machine.idle events are readable", || async {
            events_try(&self.api_opt()?, "machine.idle").await
        })
        .await
    }

    /// Waits until `ready` holds for the `capacity.needed` events; returns them.
    async fn wait_needed(
        &self,
        secs: u64,
        what: &str,
        ready: impl Fn(&[Value]) -> bool,
    ) -> Vec<Value> {
        wait_until(Duration::from_secs(secs), what, || async {
            let events = events_try(&self.api_opt()?, "capacity.needed").await?;
            ready(&events).then_some(events)
        })
        .await
    }

    /// Asserts the number of events of `ty` stays `n` for `hold`.
    async fn hold_count(&self, ty: &str, n: usize, hold: Duration, what: &str) {
        let start = Instant::now();
        loop {
            if let Some(api) = self.api_opt()
                && let Some(events) = events_try(&api, ty).await
            {
                assert_eq!(
                    events.len(),
                    n,
                    "{what}: the number of {ty} events changed after {:?}: {:?}",
                    start.elapsed(),
                    brief(&events)
                );
            }
            if start.elapsed() >= hold {
                return;
            }
            tokio::time::sleep(Duration::from_millis(250)).await;
        }
    }

    /// `GET /v3/machine-scale` equals `(min, max, workers, joining)` and the workers the
    /// machine list shows.
    async fn assert_scale(&self, step: &str, min: u64, max: u64, workers: u64, joining: u64) {
        let api = self.api().await;
        let got = v3(&api, "GET", "/v3/machine-scale").send().await;
        assert!(got.is_success(), "[S8] {step}: {}", got.summary());
        let listed = list_all(&api, "/v3/machines")
            .await
            .iter()
            .filter(|m| m["role"] == json!("worker") && m["state"] != json!("left"))
            .count() as u64;
        let s = &got.json;
        assert_eq!(
            (&s["min"], &s["max"], &s["workers"], &s["joining"]),
            (&json!(min), &json!(max), &json!(workers), &json!(joining)),
            "[S8] {step}: GET /v3/machine-scale differs from the observed (min, max, workers, \
             joining): {s}"
        );
        assert_eq!(
            listed, workers,
            "[S8] {step}: the machine list shows {listed} workers, the test expects {workers}"
        );
        assert!(s["version"].as_u64().is_some(), "[S8] {step}: version: {s}");
    }

    /// Cuts the leader off, waits for another controller to lead and heals the old one.
    async fn change_leader(&mut self) -> (usize, usize) {
        let old = self.leader().await;
        let term = self.c.nodes[old]
            .cluster()
            .raft
            .as_ref()
            .unwrap()
            .leader()
            .unwrap()
            .term;
        self.isolated = Some(old);
        self.c.partition(old);
        let new = wait_until(LONG, "another controller takes over", || async {
            self.leader_idx()
        })
        .await;
        self.c.heal(old);
        self.isolated = None;
        let new_id = self.c.nodes[new].id();
        wait_until(LONG, "the old leader follows the new one", || async {
            let l = self.c.nodes[old].cluster().raft.as_ref()?.leader()?;
            (!l.is_self && l.id == new_id).then_some(())
        })
        .await;
        let new_term = self.c.nodes[new]
            .cluster()
            .raft
            .as_ref()
            .unwrap()
            .leader()
            .unwrap()
            .term;
        assert_ne!(new, old, "[S9] the leader did not change");
        assert!(new_term > term, "[S9] the term did not advance");
        println!(
            "[S9] leader changed from node {old} (term {term}) to node {new} (term {new_term})"
        );
        (old, new)
    }

    async fn shutdown(mut self) {
        self.c.shutdown_all().await;
    }
}

// ───────────────────────────── VMS-001 ─────────────────────────────

/// `MachineScale(min=2, max=3)` from no worker to three: the floor, the ceiling, the idle
/// machine, the floor under a drain, `GET /v3/machine-scale` at each step and two leader
/// changes (S1 to S9).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn machine_scale_bounds_in_a_cluster() {
    let _fixture = FIXTURE.lock().await;
    let repeat_ms = REPEAT.as_millis() as i64;
    let mut env = Env::start(170, 3, 3, REPEAT, controller_spec()).await;

    // No `MachineScale` yet: nothing is emitted and the read is `404`.
    {
        let api = env.api().await;
        v3(&api, "GET", "/v3/machine-scale")
            .send()
            .await
            .expect_error(404, "not_found");
        assert!(
            env.needed().await.is_empty(),
            "[S1] a capacity.needed exists before the MachineScale is deployed"
        );
    }

    // ── S1: below the floor with no worker and no pod ──
    let before_deploy = now_ms();
    let api = env.api().await;
    let r = deploy(&api, vec![machine_scale(2, 3)]).await;
    assert!(r.is_success(), "[S1] deploy MachineScale: {}", r.summary());
    let events = env
        .wait_needed(30, "[S1] the floor event", |e| !e.is_empty())
        .await;
    let first = events[0].clone();
    println!("[S1] floor event: {first}");
    assert_eq!(events.len(), 1, "[S1] one event, got {:?}", brief(&events));
    assert_floor_event(&first, 2, 3, 0, 0, "[S1]");
    assert!(
        ts(&first) - before_deploy < repeat_ms / 2,
        "[S1] the floor event came {} ms after the deploy: it is at once, not after the \
         repeat period",
        ts(&first) - before_deploy
    );
    let apps = list_all(&api, "/v3/apps").await;
    assert!(apps.is_empty(), "[S1] a pod exists: {apps:?}");
    env.assert_scale("no worker", 2, 3, 0, 0).await;
    env.hold_count(
        "capacity.needed",
        1,
        Duration::from_secs(4),
        "[S1] the floor event is not repeated within the repeat period",
    )
    .await;
    let episode = data(&first, "shortage_id").clone();

    // ── S9, first half: the leader changes after the floor event ──
    env.change_leader().await;
    // S2: one worker joins; the next floor emission follows the repeat period and says 1.
    let (w1, token1) = env.invite_worker().await;
    env.assert_scale("one invite is open", 2, 3, 0, 1).await;
    env.join_worker(w1, &token1, &worker_spec()).await;
    env.assert_scale("one worker joined", 2, 3, 1, 0).await;
    let seen = env.needed().await.len();
    let events = env
        .wait_needed(
            60,
            "[S2] the next floor emission after the worker joined",
            |e| e.len() > seen,
        )
        .await;
    let floor = floor_of(&events);
    println!("[S2] floor events: {}", brief(&floor).join(" | "));
    let third = floor.last().expect("a floor event").clone();
    assert_floor_event(&third, 1, 2, 0, 1, "[S2]");
    // S9: the leader change neither repeated nor lost the episode's events.
    assert!(
        floor.len() >= 2 && floor.len() == events.len(),
        "[S9] only floor events are expected here: {:?}",
        brief(&events)
    );
    for pair in floor.windows(2) {
        assert_eq!(
            pair[0]["data"]["shortage_id"],
            pair[1]["data"]["shortage_id"],
            "[S9] the episode changed across the leader change: {:?}",
            brief(&floor)
        );
        let gap = ts(&pair[1]) - ts(&pair[0]);
        assert!(
            gap >= repeat_ms - 500,
            "[S9] two events of one episode {gap} ms apart (the repeat period is {repeat_ms} \
             ms): an event was emitted twice: {:?}",
            brief(&floor)
        );
        assert!(
            gap <= repeat_ms + 12_000,
            "[S9] two events of one episode {gap} ms apart (the repeat period is {repeat_ms} \
             ms): an event is missing: {:?}",
            brief(&floor)
        );
    }
    assert_eq!(
        *data(&floor[0], "shortage_id"),
        episode,
        "[S9] the first event's episode"
    );

    // ── S3: two staying workers close the floor episode ──
    let (w2, token2) = env.invite_worker().await;
    env.assert_scale("second invite is open", 2, 3, 1, 1).await;
    env.join_worker(w2, &token2, &worker_spec()).await;
    env.assert_scale("two workers joined", 2, 3, 2, 0).await;
    let workers = [w1, w2];
    assert_eq!(
        env.staying(&workers).await,
        2,
        "[S3] two workers are not staying"
    );
    let state = env.state().await;
    wait_until(LONG, "[S3] the floor episode closes", || async {
        let open = state.open_shortages().ok()?;
        (!open.iter().any(|s| s.zone_key == FLOOR_KEY)).then_some(())
    })
    .await;
    let floor_count = floor_of(&env.needed().await).len();
    // The idle clock runs while the two workers sit empty at the floor: no machine.idle may
    // name a machine the floor needs.
    env.set_config("idle_after", IDLE.as_millis() as u64).await;
    let settle = Instant::now();
    env.hold_count(
        "capacity.needed",
        floor_count,
        REPEAT + REPEAT / 2,
        "[S3] a floor event appeared with two staying workers",
    )
    .await;
    println!("[S3] held {:?} without a floor event", settle.elapsed());
    assert!(
        env.idle_events().await.is_empty(),
        "[S6] machine.idle named a machine the floor needs: {:?}",
        brief(&env.idle_events().await)
    );
    assert!(
        env.state().await.idle_episodes().unwrap().is_empty(),
        "[S6] an idle episode is open for a machine the floor needs"
    );
    env.assert_scale("floor met", 2, 3, 2, 0).await;
    env.set_config("idle_after", IDLE_HELD.as_millis() as u64)
        .await;

    // ── S4: pods that need a third and a fourth machine ──
    let api = env.api().await;
    let r = deploy(&api, vec![load_app("load", 4)]).await;
    assert!(r.is_success(), "[S4] deploy the load: {}", r.summary());
    wait_until(LONG, "[S4] two pods run and two wait", || async {
        let s = v3(&env.api_opt()?, "GET", "/v3/apps/load/status")
            .send()
            .await;
        (s.is_success() && s.json["running_pods"] == json!(2) && s.json["pending_pods"] == json!(2))
            .then_some(s.json)
    })
    .await;
    let before = env.needed().await.len();
    let events = env
        .wait_needed(60, "[S4] the pending event", |e| e.len() > before)
        .await;
    let pending = pending_of(&events);
    assert_eq!(
        pending.len(),
        1,
        "[S4] one pending event expected: {:?}",
        brief(&events)
    );
    let p = &pending[0];
    println!("[S4] pending event: {p}");
    assert_eq!(*data(p, "reason"), json!("pending"), "[S4] {p}");
    assert_eq!(
        *data(p, "room"),
        json!(1),
        "[S4] room is max - workers - joining: {p}"
    );
    assert!(
        data(p, "needed").is_null(),
        "[S4] needed on a pending event: {p}"
    );
    assert_eq!(*data(p, "pending_pods"), json!(2), "[S4] {p}");
    assert_eq!(*data(p, "joining"), json!(0), "[S4] {p}");
    assert_eq!(*data(p, "machines"), json!(2), "[S4] {p}");
    assert!(
        (data(p, "requested")["cpu"].as_f64().unwrap_or(0.0) - 1.8).abs() < 1e-6,
        "[S4] requested cpu is two pods of 0.9 cores: {p}"
    );
    assert_ne!(
        data(p, "shortage_id"),
        &episode,
        "[S4] the pending episode is not the floor episode"
    );
    assert_eq!(
        floor_of(&events).len(),
        floor_count,
        "[S4] a floor event appeared while the floor is met"
    );
    env.assert_scale("two pods wait for room", 2, 3, 2, 0).await;
    let pending_count = events.len();

    // ── S5: at the ceiling nothing is emitted ──
    let (w3, token3) = env.invite_worker().await;
    env.assert_scale("third invite is open", 2, 3, 2, 1).await;
    env.join_worker(w3, &token3, &worker_spec()).await;
    env.assert_scale("three workers", 2, 3, 3, 0).await;
    wait_until(LONG, "[S5] three pods run and one waits", || async {
        let s = v3(&env.api_opt()?, "GET", "/v3/apps/load/status")
            .send()
            .await;
        (s.is_success() && s.json["running_pods"] == json!(3) && s.json["pending_pods"] == json!(1))
            .then_some(())
    })
    .await;
    env.hold_count(
        "capacity.needed",
        pending_count,
        REPEAT * 2 + Duration::from_secs(2),
        "[S5] a capacity.needed was emitted at the ceiling",
    )
    .await;
    let api = env.api().await;
    let pods = list_all(&api, "/v3/apps/load/pods").await;
    let waiting: Vec<&Value> = pods.iter().filter(|p| p["machine_id"].is_null()).collect();
    assert_eq!(waiting.len(), 1, "[S5] one pod waits: {pods:?}");
    let message = waiting[0]["message"].as_str().unwrap_or("");
    println!("[S5] pending reason: {message}");
    assert!(
        message.contains("maximum of 3 machines"),
        "[S5] the pending reason does not name the maximum: {message:?}"
    );
    env.assert_scale("at the ceiling", 2, 3, 3, 0).await;

    // ── S6: remove the load; one machine is idle, never a second ──
    let r = v3(&api, "DELETE", "/v3/apps/load").send().await;
    assert!(r.is_success(), "[S6] remove the load: {}", r.summary());
    wait_until(LONG, "[S6] the pods are gone", || async {
        let state = env.state_opt()?;
        state
            .allocations_of_app("load")
            .ok()?
            .is_empty()
            .then_some(())
    })
    .await;
    env.set_config("idle_after", IDLE.as_millis() as u64).await;
    let idle = wait_until(Duration::from_secs(90), "[S6] machine.idle", || async {
        let e = events_try(&env.api_opt()?, "machine.idle").await?;
        (!e.is_empty()).then_some(e)
    })
    .await;
    assert_eq!(
        idle.len(),
        1,
        "[S6] machine.idle for exactly one machine: {:?}",
        brief(&idle)
    );
    let idle_machine = idle[0]["data"]["machine_id"].as_str().unwrap().to_string();
    let worker_nodes = [w1, w2, w3];
    let worker_ids: Vec<String> = worker_nodes
        .iter()
        .map(|&i| env.c.nodes[i].id().to_string())
        .collect();
    assert!(
        worker_ids.contains(&idle_machine),
        "[S6] the idle machine {idle_machine} is not a worker of {worker_ids:?}"
    );
    assert_eq!(*data(&idle[0], "machines"), json!(3), "[S6] {}", idle[0]);
    assert_eq!(*data(&idle[0], "pods"), json!(0), "[S6] {}", idle[0]);
    println!("[S6] machine.idle: {}", idle[0]);
    env.hold_count(
        "machine.idle",
        1,
        IDLE * 3,
        "[S6] a second machine.idle was emitted",
    )
    .await;
    let episodes = env.state().await.idle_episodes().unwrap();
    assert_eq!(
        episodes.len(),
        1,
        "[S6] staying - min is 1, so one idle episode: {episodes:?}"
    );
    env.assert_scale("one machine is idle", 2, 3, 3, 0).await;

    // ── S9, second half: the leader changes after the idle event ──
    env.change_leader().await;
    env.hold_count(
        "machine.idle",
        1,
        IDLE * 2 + Duration::from_secs(3),
        "[S9] the idle event was emitted again after the leader change",
    )
    .await;
    let idle_after_change = env.idle_events().await;
    assert_eq!(
        idle_after_change.len(),
        1,
        "[S9] the idle event is missing or repeated: {:?}",
        brief(&idle_after_change)
    );
    assert_eq!(
        idle_after_change[0]["id"], idle[0]["id"],
        "[S9] the idle event changed"
    );
    assert_eq!(
        env.state().await.idle_episodes().unwrap().len(),
        1,
        "[S9] the idle episode did not survive the leader change"
    );
    assert_eq!(
        floor_of(&env.needed().await).len(),
        floor_count,
        "[S9] a floor event appeared after the leader change"
    );
    env.assert_scale("after the second leader change", 2, 3, 3, 0)
        .await;

    // ── S7: drains by an infrastructure key and by an admin ──
    let leader = env.leader().await;
    let infra = scoped_credential_v3(&env.c, leader, "infrastructure").await;
    let infra_api = V2::node_tls(&env.c, leader, Some(&infra));
    let target_y = *worker_nodes
        .iter()
        .find(|&&i| env.c.nodes[i].id().to_string() != idle_machine)
        .unwrap();
    let target_x = *worker_nodes
        .iter()
        .find(|&&i| env.c.nodes[i].id().to_string() == idle_machine)
        .unwrap();
    assert_eq!(
        env.staying(&worker_nodes).await,
        3,
        "[S7] three workers must be staying before the first drain"
    );
    let drain = |node: usize| format!("/v3/machines/{}:drain", env.c.nodes[node].id());
    let r = v3(&infra_api, "POST", &drain(target_y))
        .json(json!({}))
        .send()
        .await;
    assert_eq!(
        r.status,
        202,
        "[S7] the infrastructure drain at three staying workers: {}",
        r.summary()
    );
    wait_until(
        LONG,
        "[S7] the drained worker leaves the staying set",
        || async { (env.staying(&worker_nodes).await == 2).then_some(()) },
    )
    .await;
    let r = v3(&infra_api, "POST", &drain(target_x))
        .json(json!({}))
        .send()
        .await;
    let refused = r.expect_error(409, "conflict");
    println!("[S7] refused drain: {}", refused.message);
    assert!(
        refused.message.contains("minimum of 2"),
        "[S7] the refusal does not name the minimum: {}",
        refused.message
    );
    assert_eq!(
        env.staying(&worker_nodes).await,
        2,
        "[S7] the refused drain changed the staying workers"
    );
    let admin_api = env.api().await;
    let r = v3(&admin_api, "POST", &drain(target_x))
        .json(json!({}))
        .send()
        .await;
    assert_eq!(
        r.status,
        202,
        "[S7] the same drain with an admin key: {}",
        r.summary()
    );
    wait_until(
        LONG,
        "[S7] the admin-drained worker leaves the staying set",
        || async { (env.staying(&worker_nodes).await == 1).then_some(()) },
    )
    .await;
    // A draining worker still exists: `workers` counts it, the floor episode reopens without
    // an emission because the ceiling is reached.
    env.assert_scale("after the drains", 2, 3, 3, 0).await;

    env.shutdown().await;
}

// ───────────────────────────── VMS-001: responder rules and control ─────────────────────────────

/// A cluster with no `MachineScale` and no responder reports a pending pod as in 1.2.1 (S11);
/// a responder for `capacity.needed` needs a `MachineScale` (S10).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn machine_scale_responder_rules_and_unbounded_control() {
    let _fixture = FIXTURE.lock().await;
    let repeat = Duration::from_secs(8);
    let env = Env::start(171, 1, 0, repeat, Spec::roomy()).await;
    let api = env.api().await;

    // ── S11: control, no MachineScale and no responder ──
    let huge = json!({"kind": "app", "spec": {
        "id": "huge", "image": image("fixture/huge:1"), "port": null, "scale": 1,
        "reserved_cpu": 64.0, "reserved_memory": 64 * MIB,
        "max_cpu": 64.0, "max_memory": 128 * MIB, "stop_timeout": 1_000,
    }});
    let r = deploy(&api, vec![huge]).await;
    assert!(r.is_success(), "[S11] deploy the pod: {}", r.summary());
    let events = env
        .wait_needed(60, "[S11] two capacity.needed events", |e| e.len() >= 2)
        .await;
    for e in &events {
        assert_eq!(
            keys_of(&e["data"]),
            [
                "architectures",
                "joining",
                "largest_pod",
                "machines",
                "needed",
                "pending_pods",
                "pending_since",
                "preferred_zone",
                "reason",
                "requested",
                "required_zone",
                "requires",
                "room",
                "shortage_id"
            ],
            "[S11] the fields of the event: {e}"
        );
        assert_eq!(*data(e, "reason"), json!("pending"), "[S11] {e}");
        assert!(
            data(e, "room").is_null(),
            "[S11] room is null without a rule: {e}"
        );
        assert!(data(e, "needed").is_null(), "[S11] needed is null: {e}");
        assert_eq!(*data(e, "pending_pods"), json!(1), "[S11] {e}");
    }
    assert!(
        floor_of(&events).is_empty(),
        "[S11] a floor event appeared without a MachineScale: {:?}",
        brief(&events)
    );
    let state = env.state().await;
    assert!(
        !state
            .open_shortages()
            .unwrap()
            .iter()
            .any(|s| s.zone_key == FLOOR_KEY),
        "[S11] a floor episode is open without a MachineScale"
    );
    v3(&api, "GET", "/v3/machine-scale")
        .send()
        .await
        .expect_error(404, "not_found");
    let r = v3(&api, "DELETE", "/v3/apps/huge").send().await;
    assert!(r.is_success(), "[S11] remove the pod: {}", r.summary());
    wait_until(LONG, "[S11] the shortage episode closes", || async {
        env.state_opt()?
            .open_shortages()
            .ok()?
            .is_empty()
            .then_some(())
    })
    .await;

    // ── S10: a responder for capacity.needed needs a MachineScale ──
    let r = deploy(&api, vec![responder_job()]).await;
    let e = r.expect_error(400, "invalid");
    println!("[S10] refused deploy: {}", e.message);
    assert!(
        e.message.contains("machine_scale") && e.message.contains("capacity.needed"),
        "[S10] the refusal does not name the missing machine_scale: {}",
        e.message
    );
    let missing = v3(&api, "GET", "/v3/jobs/provisioner").send().await;
    assert_eq!(
        missing.status,
        404,
        "[S10] the refused deploy left the job behind: {}",
        missing.summary()
    );
    let r = deploy(&api, vec![machine_scale(0, 2), responder_job()]).await;
    assert!(
        r.is_success(),
        "[S10] a MachineScale in the same batch accepts the responder: {}",
        r.summary()
    );
    let r = v3(&api, "DELETE", "/v3/machine-scale").send().await;
    let e = r.expect_error(409, "conflict");
    println!("[S10] refused removal: {}", e.message);
    assert!(
        e.message.contains("job/provisioner"),
        "[S10] the refusal does not name the responder: {}",
        e.message
    );
    let still = v3(&api, "GET", "/v3/machine-scale").send().await;
    assert!(
        still.is_success() && still.json["min"] == json!(0) && still.json["max"] == json!(2),
        "[S10] the MachineScale changed after the refused removal: {}",
        still.summary()
    );
    // Without the responder the same removal is accepted.
    let r = v3(&api, "DELETE", "/v3/jobs/provisioner").send().await;
    assert!(
        r.is_success(),
        "[S10] remove the responder: {}",
        r.summary()
    );
    let r = v3(&api, "DELETE", "/v3/machine-scale").send().await;
    assert!(
        r.is_success(),
        "[S10] removal without a responder: {}",
        r.summary()
    );
    v3(&api, "GET", "/v3/machine-scale")
        .send()
        .await
        .expect_error(404, "not_found");

    env.shutdown().await;
}

// ───────────────────────────── VDEL-001 ─────────────────────────────

const REMOVED_EVENTS: [&str; 4] = [
    "capacity.required",
    "capacity.requested",
    "capacity.available",
    "capacity.failed",
];

/// The names `event_type::LEGACY` held (`daemon/src/types.rs`), written out because the
/// constant went with the `legacy-v1` build.
const LEGACY_EVENTS: [&str; 20] = [
    "machine.cordoned",
    "cell.created",
    "cell.degraded",
    "cell.recovered",
    "cell.drained",
    "cell.deleted",
    "volume.created",
    "volume.attached",
    "volume.detached",
    "volume.failed",
    "volume.deleted",
    "job.started",
    "job.completed",
    "job.failed",
    "job.cancelled",
    "blueprint.applied",
    "blueprint.reconciled",
    "blueprint.failed",
    "route.created",
    "route.deleted",
];

/// The tables whose rows a refused command must leave as they were.
const CONTENT_TABLES: [&str; 7] = [
    "resource",
    "revision",
    "decl",
    "revision_v2",
    "token",
    "app_decl",
    "deployment",
];

fn content(path: &std::path::Path) -> Vec<(String, Vec<String>)> {
    let dump = db::dump(path).expect("dump state.db");
    CONTENT_TABLES
        .iter()
        .map(|t| (t.to_string(), dump.get(*t).cloned().unwrap_or_default()))
        .collect()
}

/// The removed 1.0.0 machine autoscaling is gone from a running daemon: no table, no peer
/// command, no event type (VDEL-001, the parts that need a daemon).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn removed_machine_autoscaling_has_no_state_or_wire_path() {
    let _fixture = FIXTURE.lock().await;
    let env = Env::start(172, 3, 0, REPEAT, controller_spec()).await;

    // [D1] a new cluster's state.db has none of the three tables (and does have the new one).
    for node in &env.c.nodes {
        let rows = db::rows(
            &node.cfg.state_db(),
            "SELECT name FROM sqlite_master WHERE type = 'table'",
        )
        .expect("list tables");
        let tables: Vec<String> = rows
            .iter()
            .map(|r| r[0].trim_matches('\'').to_string())
            .collect();
        for gone in [
            "capacity_request",
            "capacity_required",
            "machine_idle_policy",
        ] {
            assert!(
                !tables.iter().any(|t| t == gone),
                "[D1] node {} state.db has the table {gone}: {tables:?}",
                node.idx
            );
        }
        for present in ["machine_scale", "shortage", "machine_idle_episode"] {
            assert!(
                tables.iter().any(|t| t == present),
                "[D1] control: node {} state.db lacks {present}: {tables:?}",
                node.idx
            );
        }
    }

    // [D2] a control-plane peer's propose with the old commands is refused and changes nothing.
    let leader = env.leader().await;
    let follower = (0..3).find(|i| *i != leader).unwrap();
    let ident = &env.c.nodes[follower].cluster().identity;
    let peer = Admin::tls_with_cert(
        env.c.nodes[leader].advertise(),
        &ident.cert.cert_pem,
        &ident.cert.key_pem,
    );
    let machine = env.c.nodes[follower].id().to_string();
    let old_commands = [
        (
            "the old capacity command (acknowledge)",
            json!({"type": "capacity", "op": {"op": "acknowledge", "id": "cap-1"}}),
        ),
        (
            "the old capacity command (shrink)",
            json!({"type": "capacity",
                   "op": {"op": "shrink", "autoscaling": "workers", "machine": machine}}),
        ),
        (
            "the old autoscaling resource (put_resource)",
            json!({"type": "put_resource", "kind": "autoscaling", "app": null,
                   "name": "workers", "expected_version": null,
                   "spec": {"name": "workers", "min_machines": 1, "max_machines": 3,
                            "idle_timeout": "10m"}}),
        ),
        (
            "the old autoscaling resource (blueprint)",
            json!({"type": "apply_blueprint", "expected_revision": null, "prune": false,
                   "blueprint": {"autoscaling": [{"name": "workers", "min_machines": 1,
                                                  "max_machines": 3, "idle_timeout": "10m"}]}}),
        ),
    ];
    let leader_path = env.c.nodes[leader].cfg.state_db();
    let before = content(&leader_path);
    for (what, command) in &old_commands {
        let body = json!({"command": command, "idempotency": null});
        let got = peer.post("/peer/v1/propose", body).await;
        match got {
            Err(e) => {
                println!("[D2] {what}: refused: {} ({})", e.message, e.code.as_str());
                assert_eq!(
                    e.code,
                    ErrorCode::Invalid,
                    "[D2] {what} was refused with another code: {e}"
                );
            }
            Ok(v) => panic!("[D2] {what} was accepted: {v}"),
        }
    }
    // Control: the same peer with the same framing and a command that exists is accepted, so
    // the refusals above are about the payload.
    let accepted = peer
        .post(
            "/peer/v1/propose",
            json!({"command": {"type": "set_cluster_config", "key": "capacity_grace",
                               "value": GRACE.as_millis() as u64}, "idempotency": null}),
        )
        .await;
    assert!(
        accepted.is_ok(),
        "[D2] control: a command that exists was refused: {:?}",
        accepted.err()
    );
    let after = content(&leader_path);
    assert_eq!(
        before, after,
        "[D2] a refused old command changed the rows of the state"
    );
    for node in &env.c.nodes {
        let dump = db::dump(&node.cfg.state_db()).unwrap();
        for (table, rows) in &dump {
            assert!(
                !rows.iter().any(|r| r.contains("autoscaling")
                    && (table == "resource" || table == "decl" || table == "revision_v2")),
                "[D2] node {} table {table} holds an autoscaling row: {rows:?}",
                node.idx
            );
        }
    }

    // [D3] the type list holds none of the four removed names.
    for name in REMOVED_EVENTS {
        assert!(
            !event_type::ALL.contains(&name)
                && !event_type::CURRENT.contains(&name)
                && !LEGACY_EVENTS.contains(&name),
            "[D3] the event type list holds {name}"
        );
    }
    assert!(
        event_type::ALL.contains(&"capacity.needed") && event_type::ALL.contains(&"machine.idle"),
        "[D3] control: capacity.needed and machine.idle are event types"
    );

    // [D4] the running daemon refuses them as filters and accepts the two that remain.
    let api = env.api().await;
    for name in REMOVED_EVENTS {
        let r = v3(&api, "GET", "/v3/events")
            .queries(&[("types", name), ("cursor", "0")])
            .send()
            .await;
        r.expect_error(400, "invalid");
    }
    for name in ["capacity.needed", "machine.idle"] {
        let r = v3(&api, "GET", "/v3/events")
            .queries(&[("types", name), ("cursor", "0")])
            .send()
            .await;
        assert!(
            r.is_success(),
            "[D4] control: the filter {name}: {}",
            r.summary()
        );
    }

    env.shutdown().await;
}
