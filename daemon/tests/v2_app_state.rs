//! `AppStatus.state` `degraded` (DECISIONS 47, docs/api/v2.md §9, §10.2, §12.2) on in-process
//! clusters with the fake runtime.
//!
//! Once an app's generation has rolled out, an app with fewer ready pods on reachable machines
//! than desired reads `degraded` (message: how many are ready and why the others are not), from
//! its `app.degraded` (one event) until its `app.ready` (one event). A pod on a machine
//! committed unreachable is not ready (decision 43), so the app reads `degraded` there too, while
//! the deployment that rolled it out keeps reading `ready` (its own rules 1-6 on committed
//! readiness). Growing, rolling out, stopping and starting an app are not degraded.
//!
//! - `dec47_an_app_whose_machine_is_lost_...`, `dec47_the_message_names_...`: machines holding
//!   pods of a ready app are lost: the status, the message, the events, the deployment, and the
//!   way back (the pods moved; the machines came back).
//! - `dec47_a_pod_that_fails_its_readiness_...`: every pod stops answering its readiness probe
//!   and answers again.
//! - `dec47_growing_...`, `dec47_rolling_out_...`, `dec47_stopping_...`: the negative controls
//!   (no `degraded` sample and no `app.degraded` event at all).
//!
//! Test ids 210-219 (the loopback range `127.<id>.x.y`); at most three clusters run at a time
//! (DECISIONS 23: a quiet machine). Node 0 is the only controller; the others are workers.
//!
//! Run: `~/nca110/bin/cg test --locked --features integration-faults,legacy-v1 --test v2_app_state`.

#[path = "support/v2_runtime.rs"]
mod rt;
mod support;

use nabedra_container_apps::cluster::JoinOptions;
use nabedra_container_apps::types::ReserveRequest;
use rt::{assert_status_shape, svc};
use serde_json::{Value, json};
use std::collections::BTreeSet;
use std::time::{Duration, Instant};
use support::cluster::{Cluster, LONG, NodeOpts};
use support::fakes::FakeHealth;
use support::v2::*;
use support::wait_until;

static RUNNING: tokio::sync::Semaphore = tokio::sync::Semaphore::const_new(3);

fn secs(n: u64) -> Duration {
    Duration::from_secs(n)
}

// ───────────────────────────── the cluster ─────────────────────────────

/// One controller (node 0) and `workers` workers on test id `id`, every machine committing a
/// machine unreachable and rescheduling its stateless pods `delay` after it last heard of it.
struct Env {
    c: Cluster,
    admin: String,
    _slot: tokio::sync::SemaphorePermit<'static>,
}

impl Env {
    async fn start(id: u8, workers: usize, delay: Duration) -> Env {
        let slot = RUNNING.acquire().await.expect("semaphore");
        let mut c = Cluster::new(id).await;
        for _ in 0..=workers {
            c.add_node(NodeOpts::default()).await;
        }
        for n in c.nodes.iter_mut() {
            n.cfg.reschedule_delay = delay;
        }
        c.init(0).await;
        let admin = admin_credential(&c);
        let mut e = Env {
            c,
            admin,
            _slot: slot,
        };
        for i in 1..=workers {
            e.join_worker(i).await;
        }
        e
    }

    async fn join_worker(&mut self, idx: usize) {
        let token = self
            .c
            .admin()
            .await
            .create_token("join", Some("10m"), Some(1))
            .await
            .expect("create join token")
            .1;
        let peer = self.c.any_up_except(idx);
        self.c.start(idx).await;
        let opts = JoinOptions {
            peer: self.c.nodes[peer].advertise(),
            token,
            cell: None,
            advertise: self.c.nodes[idx].cfg.advertise,
            ingress: false,
            admin_sans: Vec::new(),
            reserve: ReserveRequest::default(),
        };
        let id =
            nabedra_container_apps::cluster::join(self.c.nodes[idx].node.as_ref().unwrap(), opts)
                .await
                .unwrap_or_else(|e| panic!("join node {idx}: {e}"));
        self.c.nodes[idx].machine = Some(id);
        self.c.kill(idx).await;
        self.c.start(idx).await;
        let local = V2::node_local(&self.c, idx);
        wait_until(LONG, &format!("node {idx} serves /v2/local/status"), || {
            let local = local.clone();
            async move {
                let r = local.get("/v2/local/status").await;
                if r.status != 200 {
                    return None;
                }
                (r.json["initialised"] == json!(true)).then_some(())
            }
        })
        .await;
        self.c.wait_joined(id).await;
    }

    fn api(&self) -> V2 {
        V2::node_tls(&self.c, 0, Some(&self.admin))
    }

    /// Waits until each of the workers `idxs` can take a pod: its record reads `active`, the
    /// controllers have heard from it, and its allocatable room (CPU and memory) is not used up.
    async fn wait_workers_can_take_a_pod(&self, idxs: &[usize]) {
        let api = self.api();
        for &i in idxs {
            let id = self.id(i);
            wait_until(LONG, &format!("worker {i} ({id}) can take a pod"), || {
                let (api, id) = (api.clone(), id.clone());
                async move {
                    let r = api.get(&format!("/v2/machines/{id}")).await;
                    if r.status != 200 {
                        return None;
                    }
                    let m = &r.json;
                    let room =
                        |k: &str| m["resources"]["available"][k].as_f64().unwrap_or(0.0) > 0.0;
                    (m["status"] == json!("active")
                        && !m["last_seen"].is_null()
                        && room("cpu")
                        && room("memory"))
                    .then_some(())
                }
            })
            .await;
        }
    }

    fn id(&self, i: usize) -> String {
        self.c.nodes[i].id().to_string()
    }
}

// ───────────────────────────── reads ─────────────────────────────

/// `state/ready_pods/message` of an `AppStatus`, for assertion messages.
fn brief(s: &Value) -> String {
    format!("{}/{}/{}", s["state"], s["ready_pods"], s["message"])
}

/// Reads `apps.status` of `app` every 150 ms until `done` holds of it, and returns every answer
/// (the one that ended it last). Panics with the last ones after `limit`.
async fn watch(
    api: &V2,
    app: &str,
    limit: Duration,
    what: &str,
    done: impl Fn(&Value) -> bool,
) -> Vec<Value> {
    let start = Instant::now();
    let mut seen: Vec<Value> = Vec::new();
    loop {
        let r = api.app_status(app).await;
        if r.status == 200 {
            assert_status_shape(&r.json);
            let end = done(&r.json);
            seen.push(r.json);
            if end {
                return seen;
            }
        }
        if start.elapsed() > limit {
            let tail: Vec<String> = seen.iter().rev().take(6).map(brief).collect();
            panic!("{app}: {what} not reached in {limit:?}; last answers (newest first) {tail:?}");
        }
        tokio::time::sleep(Duration::from_millis(150)).await;
    }
}

/// The id of the newest event (0 when none).
async fn cursor(api: &V2) -> u64 {
    api.list_all("/v2/events", &[])
        .await
        .last()
        .and_then(|e| e["id"].as_u64())
        .unwrap_or(0)
}

/// The `app.degraded` and `app.ready` events of `app` after `cursor`, in order.
async fn lifecycle(api: &V2, cursor: u64, app: &str) -> Vec<Value> {
    api.events_after(cursor, &["app.degraded", "app.ready"])
        .await
        .into_iter()
        .filter(|e| e["data"]["app_id"] == json!(app))
        .collect()
}

fn types(events: &[Value]) -> Vec<String> {
    events
        .iter()
        .map(|e| e["type"].as_str().unwrap_or("?").to_string())
        .collect()
}

/// No sample of `seen` reads `degraded`, and the app has no `app.degraded` after `cursor`.
async fn assert_never_degraded(api: &V2, cursor: u64, app: &str, seen: &[Value], what: &str) {
    let bad: Vec<String> = seen
        .iter()
        .filter(|s| s["state"] == json!("degraded"))
        .map(brief)
        .collect();
    assert!(
        bad.is_empty(),
        "{what}: apps.status read degraded {} times: {bad:?}",
        bad.len()
    );
    let ev = lifecycle(api, cursor, app).await;
    assert!(
        !types(&ev).contains(&"app.degraded".to_string()),
        "{what}: app.degraded was emitted: {ev:?}"
    );
}

// ───────────────────────────── machines lost ─────────────────────────────

const GIB: u64 = 1 << 30;

/// The pods of `app` per machine id.
fn on(pods: &[Value], machine: &str) -> usize {
    pods.iter()
        .filter(|p| p["machine_id"] == json!(machine))
        .count()
}

/// Decision 47, decision 43, v2.md §10.2 and §12.2: three stateless pods of `web` over three
/// machines; the daemon of a worker that holds a pod stops. The machine is committed
/// unreachable, the pod is released and placed again (the reschedule delay is 8 s). From the
/// commit the app reads `degraded` (fewer ready pods than desired on reachable machines), with
/// a message that starts `<n> of 3 pods ready` (n below 3, the count the answer's `ready_pods`
/// gives), until the new pod is ready: then `ready` with no message and 3 ready pods.
/// `app.degraded` is emitted once, carries the count, the desired count, the generation and a
/// message, and `app.ready` once after it. Negative controls: before the loss the app reads
/// `ready` with no message and there is no event of the app; no `ready` answer carries fewer
/// ready pods than desired (the state follows the counts both ways); a pod that moved is not
/// on the lost machine.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn dec47_an_app_whose_machine_is_lost_is_degraded_until_its_pod_has_moved() {
    let mut e = Env::start(210, 2, secs(8)).await;
    let api = e.api();
    let d = api.deploy(svc("web", "fixture/web:1", 3)).await.ok();
    let st = api
        .wait_ready(d["id"].as_str().expect("deployment id"), secs(120))
        .await;
    assert_eq!(st["state"], json!("ready"), "{st}");
    let before = watch(&api, "web", secs(60), "three ready pods", |s| {
        s["state"] == json!("ready") && s["ready_pods"] == json!(3)
    })
    .await;
    let st = before.last().unwrap();
    assert!(
        st["message"].is_null(),
        "control: ready has a message: {st}"
    );
    let generation = st["generation"].clone();
    let cur = cursor(&api).await;
    assert!(lifecycle(&api, cur, "web").await.is_empty());

    let pods = api.pods("web").await;
    let victim = (1..=2)
        .find(|w| on(&pods, &e.id(*w)) > 0)
        .unwrap_or_else(|| panic!("no worker holds a pod: {pods:?}"));
    let lost = e.id(victim);
    e.c.kill(victim).await;

    let seen = watch(&api, "web", secs(90), "degraded", |s| {
        s["state"] == json!("degraded")
    })
    .await;
    for s in &seen[..seen.len() - 1] {
        assert_eq!(s["state"], json!("ready"), "before degraded: {s}");
        assert_eq!(s["ready_pods"], json!(3), "before degraded: {s}");
    }
    let first = seen.last().unwrap();
    let n = first["ready_pods"].as_u64().unwrap();
    assert!(n < 3, "{first}");
    assert!(
        first["message"]
            .as_str()
            .is_some_and(|m| m.starts_with(&format!("{n} of 3 pods ready"))),
        "{first}"
    );
    assert_eq!(first["desired_pods"], json!(3), "{first}");
    assert_eq!(first["generation"], generation, "{first}");
    let ev = lifecycle(&api, cur, "web").await;
    assert_eq!(types(&ev), vec!["app.degraded"], "{ev:?}");
    let data = &ev[0]["data"];
    assert_eq!(data["desired_pods"], json!(3), "{data}");
    assert_eq!(data["generation"], generation, "{data}");
    assert!(data["ready_pods"].as_u64().is_some_and(|r| r < 3), "{data}");
    assert!(
        data["message"]
            .as_str()
            .is_some_and(|m| m.contains(" of 3 pods ready")),
        "{data}"
    );

    let back = watch(&api, "web", secs(150), "ready again", |s| {
        s["state"] == json!("ready") && s["ready_pods"] == json!(3)
    })
    .await;
    for s in &back {
        if s["state"] == json!("ready") {
            assert_eq!(s["ready_pods"], json!(3), "ready with fewer pods: {s}");
        }
    }
    let end = back.last().unwrap();
    assert!(end["message"].is_null(), "{end}");
    assert_eq!(end["pending_pods"], json!(0), "{end}");
    let ev = lifecycle(&api, cur, "web").await;
    assert_eq!(types(&ev), vec!["app.degraded", "app.ready"], "{ev:?}");
    assert_eq!(ev[1]["data"]["ready_pods"], json!(3), "{}", ev[1]);
    let pods = api.pods("web").await;
    assert_eq!(pods.len(), 3, "{pods:?}");
    assert_eq!(on(&pods, &lost), 0, "a pod stayed on the lost machine");
    assert!(pods.iter().all(|p| p["ready"] == json!(true)), "{pods:?}");
    e.c.shutdown_all().await;
}

/// Decision 47, decision 43, v2.md §9 (the unknown pod) and §10.2: three pods of `db` with a
/// local volume each (they stay on their machines, so they are not moved) over three machines;
/// the daemons of both workers stop. Once the leader commits them unreachable the app reads
/// `degraded` with `"<k> of 3 pods ready; machines <a>, <b> are unreachable"` (the ids sorted)
/// and `ready_pods` k (the pods of the controller), while the deployment that rolled it out
/// still reads `ready` (its pods' committed readiness) and its entry reads `degraded`. One
/// worker comes back: the app is still `degraded` and the message names the other machine alone
/// (`machine <b> is unreachable`) with the count up by the pods that worker holds. The other
/// comes back: `ready` with no message and 3 ready pods. Exactly one `app.degraded` (with the
/// count and the cause) and then one `app.ready` in the whole story. Negative controls: the
/// state before the loss is `ready` with no message; the pods of a machine that came back are
/// counted ready again with the ids they had.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn dec47_the_message_names_the_unreachable_machines_and_follows_them_back() {
    let mut e = Env::start(211, 2, secs(6)).await;
    let api = e.api();
    // Pods are placed over the machines that can take one at the time of the deploy: wait until
    // both workers can (active, heard from, with room), or the three pods land on fewer machines.
    e.wait_workers_can_take_a_pod(&[1, 2]).await;
    let d = api
        .deploy(svc("db", "fixture/db:1", 3).volume("/data", "data", "persistent", Some(GIB)))
        .await
        .ok();
    api.wait_ready(d["id"].as_str().expect("deployment id"), secs(120))
        .await;
    let before = watch(&api, "db", secs(60), "three ready pods", |s| {
        s["state"] == json!("ready") && s["ready_pods"] == json!(3)
    })
    .await;
    assert!(before.last().unwrap()["message"].is_null());
    let cur = cursor(&api).await;
    let pods = api.pods("db").await;
    let ids = [e.id(0), e.id(1), e.id(2)];
    let held: Vec<usize> = ids.iter().map(|m| on(&pods, m)).collect();
    assert!(
        held[1] > 0 && held[2] > 0,
        "the pods did not spread over the workers: {pods:?}"
    );
    let ids_of_pods: BTreeSet<String> = pods
        .iter()
        .map(|p| p["id"].as_str().unwrap().to_string())
        .collect();

    e.c.kill(1).await;
    e.c.kill(2).await;
    let both = if ids[1] < ids[2] {
        format!("{}, {}", ids[1], ids[2])
    } else {
        format!("{}, {}", ids[2], ids[1])
    };
    let both_said = format!(
        "{} of 3 pods ready; machines {both} are unreachable",
        held[0]
    );
    let seen = watch(&api, "db", secs(90), "both machines named", |s| {
        s["state"] == json!("degraded") && s["message"] == json!(both_said)
    })
    .await;
    for s in &seen {
        assert!(
            s["state"] == json!("ready") || s["state"] == json!("degraded"),
            "{s}"
        );
        if s["state"] == json!("degraded") {
            assert_eq!(
                s["ready_pods"].as_u64().unwrap() as usize,
                s["message"]
                    .as_str()
                    .unwrap()
                    .split(' ')
                    .next()
                    .unwrap()
                    .parse::<usize>()
                    .unwrap(),
                "the count of the message is not ready_pods: {s}"
            );
        }
    }
    let last = seen.last().unwrap();
    assert_eq!(last["ready_pods"], json!(held[0]), "{last}");
    assert_eq!(last["running_pods"], json!(held[0]), "{last}");
    assert_eq!(last["pending_pods"], json!(0), "{last}");
    assert_status_shape(last);
    let dep = api.deployment_status(d["id"].as_str().unwrap()).await.ok();
    assert_eq!(dep["state"], json!("ready"), "{dep}");
    assert_eq!(dep["apps"][0]["state"], json!("degraded"), "{dep}");
    assert_eq!(dep["apps"][0]["message"], json!(both_said), "{dep}");
    let ev = lifecycle(&api, cur, "db").await;
    assert_eq!(types(&ev), vec!["app.degraded"], "{ev:?}");
    assert!(
        ev[0]["data"]["message"]
            .as_str()
            .is_some_and(|m| m.contains(" of 3 pods ready; machine")),
        "{}",
        ev[0]
    );

    // Worker 1 comes back: worker 2 stays the only unreachable machine.
    e.c.start(1).await;
    let one = format!(
        "{} of 3 pods ready; machine {} is unreachable",
        held[0] + held[1],
        ids[2]
    );
    let mid = watch(&api, "db", secs(90), "one machine named", |s| {
        s["message"] == json!(one)
    })
    .await;
    let last = mid.last().unwrap();
    assert_eq!(last["state"], json!("degraded"), "{last}");
    assert_eq!(last["ready_pods"], json!(held[0] + held[1]), "{last}");

    // Worker 2 comes back: ready, every pod is the one it was.
    e.c.start(2).await;
    let end = watch(&api, "db", secs(90), "ready again", |s| {
        s["state"] == json!("ready")
    })
    .await;
    let end = end.last().unwrap();
    assert_eq!(end["ready_pods"], json!(3), "{end}");
    assert!(end["message"].is_null(), "{end}");
    let after = api.pods("db").await;
    let ids_after: BTreeSet<String> = after
        .iter()
        .map(|p| p["id"].as_str().unwrap().to_string())
        .collect();
    assert_eq!(ids_after, ids_of_pods, "a pod was replaced: {after:?}");
    let ev = lifecycle(&api, cur, "db").await;
    assert_eq!(types(&ev), vec!["app.degraded", "app.ready"], "{ev:?}");
    e.c.shutdown_all().await;
}

// ───────────────────────────── a pod that fails ─────────────────────────────

/// Decision 47, v2.md §10.2 and §12.2: two ready pods of `shop` stop answering the readiness
/// probe (the containers live): the app reads `degraded` with `ready_pods` 0 and a message that
/// starts `0 of 2 pods ready`, with one `app.degraded` (`ready_pods` 0, `desired_pods` 2); the
/// probe answers again: the app reads `ready` with no message, with one `app.ready`.
/// Negative controls: ready before (no message, no event); not a single `ready` answer with
/// fewer ready pods than desired in between.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn dec47_a_pod_that_fails_its_readiness_probe_degrades_the_app_and_recovery_clears_it() {
    let mut e = Env::start(212, 0, secs(2)).await;
    let api = e.api();
    let d = api.deploy(svc("shop", "fixture/shop:1", 2)).await.ok();
    api.wait_ready(d["id"].as_str().unwrap(), secs(120)).await;
    let st = watch(&api, "shop", secs(60), "two ready pods", |s| {
        s["state"] == json!("ready") && s["ready_pods"] == json!(2)
    })
    .await;
    assert!(st.last().unwrap()["message"].is_null(), "{st:?}");
    let cur = cursor(&api).await;
    assert!(lifecycle(&api, cur, "shop").await.is_empty());

    e.c.world.set_health(
        "shop/main/",
        FakeHealth {
            ready: false,
            live: true,
        },
    );
    let seen = watch(&api, "shop", secs(90), "degraded", |s| {
        s["state"] == json!("degraded")
    })
    .await;
    let first = seen.last().unwrap();
    assert_eq!(first["ready_pods"], json!(0), "{first}");
    assert!(
        first["message"]
            .as_str()
            .is_some_and(|m| m.starts_with("0 of 2 pods ready")),
        "{first}"
    );
    let ev = lifecycle(&api, cur, "shop").await;
    assert_eq!(types(&ev), vec!["app.degraded"], "{ev:?}");
    assert_eq!(ev[0]["data"]["ready_pods"], json!(0), "{}", ev[0]);
    assert_eq!(ev[0]["data"]["desired_pods"], json!(2), "{}", ev[0]);

    e.c.world.set_health(
        "shop/main/",
        FakeHealth {
            ready: true,
            live: true,
        },
    );
    let back = watch(&api, "shop", secs(90), "ready again", |s| {
        s["state"] == json!("ready")
    })
    .await;
    let end = back.last().unwrap();
    assert_eq!(end["ready_pods"], json!(2), "ready with fewer pods: {end}");
    assert!(end["message"].is_null(), "{end}");
    let ev = lifecycle(&api, cur, "shop").await;
    assert_eq!(types(&ev), vec!["app.degraded", "app.ready"], "{ev:?}");
    e.c.shutdown_all().await;
}

// ───────────────────────────── negative controls ─────────────────────────────

/// Decision 47, v2.md §10.2 ("once that generation has rolled out"): a ready app that is scaled
/// up from 2 to 3 pods is not degraded while the third pod starts: not one `apps.status` answer
/// reads `degraded` and no `app.degraded` is emitted. Control: the app reads `ready` with 3
/// ready pods at the end.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn dec47_growing_a_ready_app_is_not_degraded() {
    let mut e = Env::start(213, 0, secs(2)).await;
    let api = e.api();
    let d = api.deploy(svc("grow", "fixture/grow:1", 2)).await.ok();
    api.wait_ready(d["id"].as_str().unwrap(), secs(120)).await;
    watch(&api, "grow", secs(60), "two ready pods", |s| {
        s["state"] == json!("ready") && s["ready_pods"] == json!(2)
    })
    .await;
    let cur = cursor(&api).await;
    api.deploy(svc("grow", "fixture/grow:1", 3)).await.ok();
    let seen = watch(&api, "grow", secs(120), "three ready pods", |s| {
        s["state"] == json!("ready") && s["ready_pods"] == json!(3)
    })
    .await;
    assert!(seen.len() > 1, "the scale-up was never observed: {seen:?}");
    assert_never_degraded(&api, cur, "grow", &seen, "scaling 2 to 3").await;
    e.c.shutdown_all().await;
}

/// Decision 47, v2.md §10.2: a rollout (a new image over two ready pods; the surge pod and the
/// old pods count as one copy per slot) is not degraded: no answer of `apps.status` reads
/// `degraded` and no `app.degraded` is emitted. Control: the rollout was observed (an answer of
/// the new generation that is not yet ready) and ends `ready`.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn dec47_rolling_out_a_ready_app_is_not_degraded() {
    let mut e = Env::start(214, 0, secs(2)).await;
    let api = e.api();
    let d = api.deploy(svc("roll", "fixture/roll:1", 2)).await.ok();
    let st = api.wait_ready(d["id"].as_str().unwrap(), secs(120)).await;
    let g1 = st["apps"][0]["generation"].clone();
    watch(&api, "roll", secs(60), "two ready pods", |s| {
        s["state"] == json!("ready") && s["ready_pods"] == json!(2)
    })
    .await;
    let cur = cursor(&api).await;
    api.deploy(svc("roll", "fixture/roll:2", 2)).await.ok();
    let seen = watch(&api, "roll", secs(150), "the new generation ready", |s| {
        s["generation"] != g1
            && s["state"] == json!("ready")
            && s["ready_pods"] == json!(2)
            && s["running_pods"] == json!(2)
    })
    .await;
    assert!(
        seen.iter()
            .any(|s| s["generation"] != g1 && s["state"] != json!("ready")),
        "the rollout was never observed: {:?}",
        seen.iter().map(brief).collect::<Vec<_>>()
    );
    assert_never_degraded(&api, cur, "roll", &seen, "rolling out").await;
    e.c.shutdown_all().await;
}

/// Decision 47, v2.md §10.2 rule 3: a stopped app reads `stopped` with `ready_pods` 0 and the
/// message `app is stopped`, never `degraded`; started again it reads `ready`; no `app.degraded`
/// is emitted on the way. Control: the same app reads `ready` before the stop and after the start.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn dec47_stopping_and_starting_an_app_is_not_degraded() {
    let mut e = Env::start(215, 0, secs(2)).await;
    let api = e.api();
    let d = api.deploy(svc("tap", "fixture/tap:1", 2)).await.ok();
    api.wait_ready(d["id"].as_str().unwrap(), secs(120)).await;
    watch(&api, "tap", secs(60), "two ready pods", |s| {
        s["state"] == json!("ready") && s["ready_pods"] == json!(2)
    })
    .await;
    let cur = cursor(&api).await;
    api.app_action("tap", "stop").await.ok();
    let mut seen = watch(&api, "tap", secs(90), "stopped", |s| {
        s["state"] == json!("stopped")
    })
    .await;
    // `stopped` is read from the committed stop intent; the pods count as ready until the
    // containers are gone, so the count falls to 0 a moment later (v2.md §9 counts).
    assert_eq!(
        seen.last().unwrap()["message"],
        json!("app is stopped"),
        "{seen:?}"
    );
    seen.extend(
        watch(&api, "tap", secs(90), "no ready pod left", |s| {
            s["ready_pods"] == json!(0)
        })
        .await,
    );
    let st = seen.last().unwrap().clone();
    assert_eq!(st["state"], json!("stopped"), "{st}");
    assert_eq!(st["running_pods"], json!(0), "{st}");
    api.app_action("tap", "start").await.ok();
    seen.extend(
        watch(&api, "tap", secs(120), "ready again", |s| {
            s["state"] == json!("ready") && s["ready_pods"] == json!(2)
        })
        .await,
    );
    assert_never_degraded(&api, cur, "tap", &seen, "stop and start").await;
    let ev = lifecycle(&api, cur, "tap").await;
    assert_eq!(
        types(&ev),
        vec!["app.ready"],
        "start: one app.ready: {ev:?}"
    );
    e.c.shutdown_all().await;
}
