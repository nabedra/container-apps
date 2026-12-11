//! COR-125 and DECISIONS 54 retested after the fix (`pod_count` is the number of pods
//! `apps.pods` lists, pending pods included; a cron run's attempt is listed by `machines.pods`
//! only and is not counted; `machine_count` leaves out removed machines): `GET
//! /v2/cluster/status` against the full lists, through every controller, at each step of a
//! sequence (v2.md §9 "`ClusterStatus.machine_count`, `app_count` and `pod_count` are the
//! lengths of the full `machines.list`, `apps.list` and, summed over every app, `apps.pods`
//! (pending pods included; a cron run's attempt, listed by `machines.pods` only, is not
//! counted)").
//!
//! # How the two answers are compared
//!
//! The status answer and the lists are separate calls, so a sample reads status, then every
//! list, then status again ([`sample`]) and compares only when the two status answers agree
//! (same revision and counts). A step ([`every_controller`]) waits until a stable sample of every
//! controller shows counts equal to its own lists (30 s at most: the live defect of COR-125 left
//! `pod_count` at 1 for at least 45 s with nothing listed) and until every controller gives the
//! same answer. A [`CountWatch`] samples a controller every 100 ms during a transition (a
//! rollout with a surge copy, a drain, a scale-down) and reports a mismatch only when two
//! consecutive stable samples show the same unequal numbers.
//!
//! | test | steps |
//! |---|---|
//! | `counts_equal_the_lists_at_every_step_of_an_app_sequence` | empty cluster, ready pods, a pod that cannot be placed, a rollout with a surge copy, scale up and down, stopped app, started again, removed apps |
//! | `a_cron_runs_attempt_is_not_an_app_pod_and_a_removed_cron_app_leaves_no_count` | a cron whose run is under way and finished, the removal of the cron and of its app |
//! | `a_handler_runs_pod_is_counted_while_it_runs` | a handler run (listed by `apps.pods`, kind `handler`) |
//! | `counts_equal_the_lists_through_a_drain_a_removal_and_an_unreachable_machine` | a drained machine, a removed machine, a machine committed `unreachable`, its forced removal |
//!
//! Helpers: `support/v2_crons.rs` (test ids 84-89), `support/v2_handlers.rs` (118-125).

#[path = "support/v2_capacity.rs"]
mod cap;
#[path = "support/v2_crons.rs"]
mod crons;
#[path = "support/v2_handlers.rs"]
mod hh;
#[path = "support/v2_machines.rs"]
mod mach;
mod support;

use crons::{Fleet, MIB, Spec, cron_json, end_attempt};
use serde_json::{Value, json};
use std::collections::BTreeMap;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};
use support::v2::*;
use support::wait_until;

fn ms(n: u64) -> Duration {
    Duration::from_millis(n)
}

fn secs(n: u64) -> Duration {
    Duration::from_secs(n)
}

/// An app without a `port` (its pods become ready on the fake runtime).
fn svc(id: &str, cpu: f64) -> AppJson {
    let mut a = app_json(id).cpu(cpu).memory(32 * MIB);
    a.0["pod_spec"]
        .as_object_mut()
        .expect("pod_spec")
        .remove("port");
    a
}

// ───────────────────────────── the two answers ─────────────────────────────

/// What `GET /v2/cluster/status` says.
#[derive(Clone, Debug, PartialEq, Eq)]
struct Counts {
    revision: u64,
    machines: u64,
    apps: u64,
    pods: u64,
}

/// What the full lists hold.
#[derive(Clone, Debug, PartialEq, Eq)]
struct Listed {
    machines: u64,
    apps: u64,
    pods: u64,
    per_app: BTreeMap<String, u64>,
}

async fn status(api: &V2) -> Counts {
    let r = api.cluster_status().await;
    assert_eq!(r.status, 200, "cluster status: {}", r.summary());
    let n = |k: &str| {
        r.json[k]
            .as_u64()
            .unwrap_or_else(|| panic!("no numeric {k}: {}", r.json))
    };
    Counts {
        revision: n("revision"),
        machines: n("machine_count"),
        apps: n("app_count"),
        pods: n("pod_count"),
    }
}

/// Every pod `apps.pods` lists for `id`; `None` when the app is gone by now.
async fn pods_listed(api: &V2, id: &str) -> Option<Vec<Value>> {
    let mut out = Vec::new();
    let mut token: Option<String> = None;
    loop {
        let mut q: Vec<(&str, &str)> = vec![("limit", "1000")];
        if let Some(t) = &token {
            q.push(("page_token", t.as_str()));
        }
        let r = api
            .call("GET", &format!("/v2/apps/{}/pods", enc(id)))
            .queries(&q)
            .send()
            .await;
        if r.status == 404 {
            return None;
        }
        assert_eq!(r.status, 200, "pods of {id}: {}", r.summary());
        out.extend(r.items());
        match r.json["next_page_token"].as_str() {
            Some(t) if !t.is_empty() => token = Some(t.to_string()),
            _ => return Some(out),
        }
    }
}

async fn listed(api: &V2) -> Listed {
    let machines = api.list_all("/v2/machines", &[]).await.len() as u64;
    let apps = api.list_apps().await;
    let mut per_app = BTreeMap::new();
    for a in &apps {
        let id = a["id"].as_str().expect("app id");
        if let Some(p) = pods_listed(api, id).await {
            per_app.insert(id.to_string(), p.len() as u64);
        }
    }
    Listed {
        machines,
        apps: per_app.len() as u64,
        pods: per_app.values().sum(),
        per_app,
    }
}

/// Status, the lists, status again.
async fn sample(api: &V2) -> (Counts, Listed, Counts) {
    let before = status(api).await;
    let lists = listed(api).await;
    let after = status(api).await;
    (before, lists, after)
}

fn equal(c: &Counts, l: &Listed) -> bool {
    (c.machines, c.apps, c.pods) == (l.machines, l.apps, l.pods)
}

/// `(machines, apps, pods)` the test knows the cluster holds (`None`: only compare with lists).
type Expect = (Option<u64>, Option<u64>, Option<u64>);

fn expect_ok(e: Expect, l: &Listed) -> bool {
    e.0.is_none_or(|m| m == l.machines)
        && e.1.is_none_or(|a| a == l.apps)
        && e.2.is_none_or(|p| p == l.pods)
}

/// Waits until one stable sample of `api` shows the counts equal to its lists (and to
/// `expect`); panics after 30 s with the last sample. Returns the status counts and how long
/// it took.
async fn agree(api: &V2, label: &str, expect: Expect) -> (Counts, Duration) {
    let start = Instant::now();
    loop {
        let (a, l, b) = sample(api).await;
        if a == b && equal(&a, &l) && expect_ok(expect, &l) {
            return (a, start.elapsed());
        }
        if start.elapsed() > secs(30) {
            panic!(
                "{label}: after 30 s status says {a:?} then {b:?}, the lists hold {l:?}, \
                 expected {expect:?}"
            );
        }
        tokio::time::sleep(ms(250)).await;
    }
}

/// One step: through every controller, the counts equal that controller's lists (and
/// `expect`), and every controller gives the same answer.
async fn every_controller(apis: &[V2], label: &str, expect: Expect) -> Counts {
    let start = Instant::now();
    loop {
        let mut got = Vec::new();
        let mut slowest = Duration::ZERO;
        for (i, api) in apis.iter().enumerate() {
            let (c, took) = agree(api, &format!("{label}, controller {i}"), expect).await;
            slowest = slowest.max(took);
            got.push(c);
        }
        if got.windows(2).all(|w| w[0] == w[1]) {
            println!(
                "step {label:?}: {:?} through {} controllers (slowest agreed after {slowest:?})",
                got[0],
                apis.len()
            );
            return got.swap_remove(0);
        }
        if start.elapsed() > secs(30) {
            panic!("{label}: the controllers do not give one answer: {got:?}");
        }
        tokio::time::sleep(ms(250)).await;
    }
}

fn apis_of(f: &Fleet) -> Vec<V2> {
    (0..f.controllers)
        .filter(|i| f.c.nodes[*i].up())
        .map(|i| f.v2(i))
        .collect()
}

// ───────────────────────────── transitions ─────────────────────────────

/// What a [`CountWatch`] saw.
#[derive(Clone, Debug, Default)]
struct WatchOut {
    samples: u64,
    stable: u64,
    violations: Vec<String>,
    max_listed: BTreeMap<String, u64>,
}

/// Samples one controller every 100 ms until [`CountWatch::finish`].
struct CountWatch {
    stop: Arc<AtomicBool>,
    task: tokio::task::JoinHandle<WatchOut>,
}

impl CountWatch {
    fn start(api: V2) -> CountWatch {
        let stop = Arc::new(AtomicBool::new(false));
        let flag = stop.clone();
        let task = tokio::spawn(async move {
            let mut out = WatchOut::default();
            let mut previous: Option<(Counts, Listed)> = None;
            while !flag.load(Ordering::Relaxed) {
                let (a, l, b) = sample(&api).await;
                out.samples += 1;
                for (app, n) in &l.per_app {
                    let m = out.max_listed.entry(app.clone()).or_insert(0);
                    *m = (*m).max(*n);
                }
                if a == b {
                    out.stable += 1;
                    if equal(&a, &l) {
                        previous = None;
                    } else {
                        if previous.as_ref() == Some(&(a.clone(), l.clone())) {
                            out.violations.push(format!("status {a:?}, lists {l:?}"));
                        }
                        previous = Some((a, l));
                    }
                } else {
                    previous = None;
                }
                tokio::time::sleep(ms(100)).await;
            }
            out
        });
        CountWatch { stop, task }
    }

    async fn finish(self, label: &str) -> WatchOut {
        self.stop.store(true, Ordering::Relaxed);
        let out = self.task.await.expect("watch task");
        assert!(
            out.stable >= 3,
            "{label}: only {} stable samples",
            out.stable
        );
        println!(
            "watch {label:?}: {} samples, {} stable, listed at most {:?}",
            out.samples, out.stable, out.max_listed
        );
        assert!(
            out.violations.is_empty(),
            "{label}: the status counts stayed unequal to the lists in two consecutive stable \
             samples: {:#?}",
            out.violations
        );
        out
    }
}

fn nodes_of(machines: usize, controllers: usize, big: f64, small: f64) -> Vec<Spec> {
    (0..machines)
        .map(|i| Spec::exact(if i < controllers { big } else { small }, 4096, 50))
        .collect()
}

// ═════════════════════════════════ app sequence ═════════════════════════════════

/// COR-125, DECISIONS 54, through four controllers (three voters and one standby) and two
/// workers, at each step: an empty cluster; an app with ready pods; an app that cannot be placed
/// (its one pod is listed `pending` with no machine and counted); a rollout with a surge copy
/// (watched every 100 ms; the app is listed with more pods than it wants at some moment, so the
/// check is not vacuous); a scale-up and a scale-down; a stopped app; the app started again; a
/// removed app (the count drops when the list does); every app removed. At each step every
/// controller's counts equal its own lists, every controller gives the same answer, and where
/// the test knows the numbers they are those. Negative control: the two numbers differ at the
/// step with the pending pod when only placed pods are counted (the placed ones are 3 of 4).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn counts_equal_the_lists_at_every_step_of_an_app_sequence() {
    let f = Fleet::exact(nodes_of(6, 4, 4.0, 2.0), 4).await;
    let api = f.api();
    let apis = apis_of(&f);
    assert_eq!(apis.len(), 4, "four controllers answer");
    let w0 = CountWatch::start(f.v2(0));
    let w3 = CountWatch::start(f.v2(3));

    every_controller(&apis, "an empty cluster", (Some(6), Some(0), Some(0))).await;

    let dep = api.deploy(svc("web", 0.1).scale(3)).await.ok();
    api.wait_ready(dep["id"].as_str().unwrap(), secs(90)).await;
    every_controller(&apis, "an app with ready pods", (Some(6), Some(1), Some(3))).await;

    // A pod that cannot be placed: pending, listed, counted.
    api.deploy(svc("huge", 64.0)).await.ok();
    let pods = pods_listed(&api, "huge").await.expect("huge is listed");
    assert_eq!(pods.len(), 1, "{pods:?}");
    assert_eq!(pods[0]["status"], json!("pending"), "{pods:?}");
    assert_eq!(pods[0]["machine_id"], Value::Null, "{pods:?}");
    let c = every_controller(
        &apis,
        "a pod that cannot be placed",
        (Some(6), Some(2), Some(4)),
    )
    .await;
    assert_eq!(c.pods, 4, "the pending pod is counted");

    // A rollout with a surge copy.
    let dep = api
        .deploy(svc("web", 0.1).scale(3).env("V", "2"))
        .await
        .ok();
    api.wait_ready(dep["id"].as_str().unwrap(), secs(150)).await;
    every_controller(&apis, "after the rollout", (Some(6), Some(2), Some(4))).await;

    // Scale up, then down.
    let dep = api
        .deploy(svc("web", 0.1).scale(5).env("V", "2"))
        .await
        .ok();
    api.wait_ready(dep["id"].as_str().unwrap(), secs(90)).await;
    every_controller(&apis, "scaled up to 5", (Some(6), Some(2), Some(6))).await;
    let dep = api
        .deploy(svc("web", 0.1).scale(1).env("V", "2"))
        .await
        .ok();
    api.wait_ready(dep["id"].as_str().unwrap(), secs(90)).await;
    every_controller(&apis, "scaled down to 1", (Some(6), Some(2), Some(2))).await;

    // Stopped, then started.
    api.app_action("web", "stop").await.ok();
    every_controller(&apis, "a stopped app", (Some(6), Some(2), None)).await;
    api.app_action("web", "start").await.ok();
    wait_until(secs(60), "the started app has its pod ready", || async {
        let s = api.app_status("web").await.json;
        (s["ready_pods"] == json!(1) && s["state"] == json!("ready")).then_some(())
    })
    .await;
    every_controller(&apis, "the app started again", (Some(6), Some(2), Some(2))).await;

    // Removed: the count drops when the list does.
    api.remove_app("huge").await.ok();
    every_controller(
        &apis,
        "the pending app removed",
        (Some(6), Some(1), Some(1)),
    )
    .await;
    api.remove_app("web").await.ok();
    every_controller(&apis, "every app removed", (Some(6), Some(0), Some(0))).await;

    let o0 = w0.finish("leader side, whole sequence").await;
    let o3 = w3.finish("standby, whole sequence").await;
    for o in [&o0, &o3] {
        assert!(
            o.max_listed.get("web").copied().unwrap_or(0) >= 4,
            "a surge copy was listed beside the 3 pods of the rollout (non-vacuous): {:?}",
            o.max_listed
        );
    }
    f.shutdown().await;
}

// ═════════════════════════════════ a cron's runs ═════════════════════════════════

/// COR-125, DECISIONS 54, v2.md §9 ("a cron run's attempt, listed by `machines.pods` only, is
/// not counted"): an app `ca` with one pod and a cron `cj` that names it. While a run of the
/// cron is under way the run's attempt is listed by `machines.pods` with `kind: "cron"` (so the
/// step is not vacuous) and `pod_count` stays 1; when it ended it stays 1; after the cron and
/// then the app are removed `pod_count`, `app_count` are 0 as the lists are and stay 0 for 15 s
/// on every controller (the live defect left `pod_count` at 1 with nothing listed for at least
/// 45 s after a cron app was removed). A second run waits for room (it needs more than the
/// machines have) and is not counted either.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_cron_runs_attempt_is_not_an_app_pod_and_a_removed_cron_app_leaves_no_count() {
    let f = Fleet::exact(nodes_of(3, 3, 4.0, 4.0), 3).await;
    let api = f.api();
    let w = f.world();
    let apis = apis_of(&f);
    let watch = CountWatch::start(f.v2(0));
    let dep = api.deploy(svc("ca", 0.1)).await.ok();
    api.wait_ready(dep["id"].as_str().unwrap(), secs(60)).await;
    api.cron_deploy(cron_json("cj").app("ca")).await;
    api.cron_deploy(cron_json("big").cpu(64.0).app("ca")).await;
    every_controller(
        &apis,
        "an app and its cron, no run",
        (Some(3), Some(1), Some(1)),
    )
    .await;

    let run = api.trigger_ok("cj").await["id"]
        .as_str()
        .unwrap()
        .to_string();
    api.wait_run(&run, "running", 30).await;
    let mut attempt_listed = false;
    for i in 0..3 {
        let r = api.get(&format!("/v2/machines/{}/pods", f.id(i))).await;
        attempt_listed |= r.items().iter().any(|p| p["kind"] == json!("cron"));
    }
    assert!(
        attempt_listed,
        "the run's attempt is listed by `machines.pods` with kind `cron`"
    );
    let waiting = api.trigger_ok("big").await["id"]
        .as_str()
        .unwrap()
        .to_string();
    assert_eq!(api.run_state(&waiting).await, "pending");
    every_controller(
        &apis,
        "a run under way and one waiting",
        (Some(3), Some(1), Some(1)),
    )
    .await;

    end_attempt(&w, &run, 1, 0).await;
    api.wait_terminal(&run, 30).await;
    every_controller(&apis, "the run finished", (Some(3), Some(1), Some(1))).await;
    api.run_cancel(&waiting).await.ok();
    api.wait_terminal(&waiting, 30).await;

    api.cron_delete("big").await.ok();
    api.cron_delete("cj").await.ok();
    every_controller(&apis, "the crons removed", (Some(3), Some(1), Some(1))).await;
    api.remove_app("ca").await.ok();
    every_controller(&apis, "the cron's app removed", (Some(3), Some(0), Some(0))).await;
    // It must stay at zero: not 1 with nothing listed.
    let until = Instant::now() + secs(15);
    while Instant::now() < until {
        for (i, a) in apis.iter().enumerate() {
            let (s1, l, s2) = sample(a).await;
            assert!(
                s1 != s2 || (s1.pods == 0 && l.pods == 0),
                "controller {i}: pod_count {} with {} pods listed after the app was removed",
                s1.pods,
                l.pods
            );
        }
        tokio::time::sleep(secs(1)).await;
    }
    watch.finish("a cron and its app").await;
    f.shutdown().await;
}

// ═════════════════════════════════ a handler run ═════════════════════════════════

/// COR-125, v2.md §11.2 (`apps.pods` lists "running handler-run pods") and §9: a handler run
/// under way is a pod of its app (`kind: "handler"`) and is counted: with the app `ev` (one
/// pod) and the handler-only app `hx` the count is 2 while the run goes and equals the lists on
/// every controller, and 1 once the run ended and the delivery is `delivered`. Negative control:
/// the handler's pod is listed (kind `handler`) while the count is 2, so counting only app pods
/// would say 1.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_handler_runs_pod_is_counted_while_it_runs() {
    let f = hh::fleet(0, hh::big(), vec![], hh::QUIET).await;
    let api = f.api();
    let apis: Vec<V2> = (0..f.controllers).map(|i| f.v2(i)).collect();
    hh::ev_setup_ready(&api).await;
    let script = hh::script(&f, "cnt");
    script.hold();
    api.deploy(hh::handler_app(
        "hx",
        vec![hh::h("app.updated", &hh::image("cnt"))],
    ))
    .await
    .ok();
    every_controller(
        &apis,
        "a handler app and an app, no run",
        (Some(3), Some(2), Some(1)),
    )
    .await;

    let event = hh::bump(&api, 1).await;
    let run = script.nth(1, 40).await;
    let kinds = hh::pod_kinds(&api, "hx").await;
    assert!(
        kinds.iter().any(|k| k == "handler"),
        "the run's pod is listed with kind `handler`: {kinds:?}"
    );
    let c = every_controller(
        &apis,
        "a handler run under way",
        (Some(3), Some(2), Some(2)),
    )
    .await;
    assert_eq!(c.pods, 2);

    script.finish(&run, 0).await;
    hh::wait_delivery(&api, "hx", event, "delivered", 40).await;
    every_controller(
        &apis,
        "the handler run finished",
        (Some(3), Some(2), Some(1)),
    )
    .await;
    f.shutdown().await;
}

// ═════════════════════════════════ machines ═════════════════════════════════

/// COR-125 with machines: three controllers and two workers run `w1` (four pods, spread over
/// every machine). The counts equal the lists at each step, through every controller: a worker
/// drained (it stays `draining` and listed, so `machine_count` stays 5, while pods move with a
/// surge copy: watched every 100 ms); the drained worker removed (`machine_count` 4 when the
/// list says 4); the other worker cut off and committed `unreachable` (listed, so still
/// counted; its pods read `unknown` and are still listed, DECISIONS 43); that machine removed
/// with `force` (`machine_count` 3, and its pods follow the lists).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn counts_equal_the_lists_through_a_drain_a_removal_and_an_unreachable_machine() {
    let f = Fleet::exact(nodes_of(5, 3, 4.0, 2.0), 3).await;
    let api = f.api();
    let apis = apis_of(&f);
    let watch = CountWatch::start(f.v2(0));
    let dep = api.deploy(svc("w1", 0.1).scale(4)).await.ok();
    api.wait_ready(dep["id"].as_str().unwrap(), secs(90)).await;
    every_controller(
        &apis,
        "four pods on five machines",
        (Some(5), Some(1), Some(4)),
    )
    .await;

    // Drain worker 3.
    let drained = f.id(3);
    let d = api
        .post(&format!("/v2/machines/{drained}:drain"), json!({}))
        .await;
    assert_eq!(d.status, 202, "{}", d.summary());
    every_controller(&apis, "a machine draining", (Some(5), Some(1), None)).await;
    wait_until(secs(120), "the drain completes", || async {
        let st = api.get(&format!("/v2/machines/{drained}/drain")).await.json;
        (st["state"] == json!("completed")).then_some(())
    })
    .await;
    every_controller(&apis, "a machine drained", (Some(5), Some(1), Some(4))).await;

    // Remove it.
    wait_until(secs(60), "the drained machine is removed", || async {
        let r = api.delete(&format!("/v2/machines/{drained}")).await;
        (r.status == 200).then_some(())
    })
    .await;
    every_controller(&apis, "a machine removed", (Some(4), Some(1), Some(4))).await;

    // Cut the other worker off and wait until it is committed unreachable.
    let lost = f.id(4);
    f.c.partition(4);
    wait_until(
        secs(90),
        "the cut-off worker is committed unreachable",
        || async {
            let m = api.get(&format!("/v2/machines/{lost}")).await.json;
            (m["status"] == json!("unreachable")).then_some(())
        },
    )
    .await;
    every_controller(
        &apis,
        "a machine committed unreachable",
        (Some(4), Some(1), None),
    )
    .await;

    // Force-remove it.
    api.delete(&format!("/v2/machines/{lost}?force=true"))
        .await
        .ok();
    every_controller(
        &apis,
        "the unreachable machine removed",
        (Some(3), Some(1), None),
    )
    .await;
    watch.finish("drain, removal, unreachable").await;
    f.shutdown().await;
}
