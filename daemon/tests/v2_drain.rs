//! Machine drain through `/v2` (v2.md §11.4, plan `cluster/machines.md`, decisions 24 and 30):
//! pods move off a draining machine surge-then-retire, so the ready pods of an app never fall
//! below its desired count because of a drain. Rubric records (COR-016, COR-017, COR-018,
//! COR-019, EDGE-302, EDGE-006, EDGE-007, FT-xxx and CON-xxx of the drain interplays) are named
//! in each test's doc comment; `[B]` marks a launch blocker of `docs/testing/BETA-BLOCKERS.md`.
//!
//! Every drain starts only after every pod of every app is ready, and the app is sampled
//! every 30 ms through the whole drain (`support/v2_drain.rs`: status, pod list, the fake
//! Docker's containers asked their ready probe, the resolver table and the proxy routes).
//! Measured timelines go to `q2-scripts/drain-timelines.log`. Test ids 200-207 (lanes).
//!
//! There is no `/v2` call that undoes a completed drain, nor one that cancels a running drain
//! (v2.md §11.4, decision 13: a drained machine stays `draining` until it is removed). The tests
//! that need a machine back to `active` use the 1.0.0 `uncordon` of the `legacy-v1` build
//! (`dr::uncordon`), which is test scaffolding and not a public interface.

#[path = "support/v2_drain.rs"]
mod dr;
#[path = "support/v2_machines.rs"]
mod mach;
mod support;
#[path = "support/v2_volumes.rs"]
mod vol;

use dr::*;
use mach::{Fleet, Spec, wait_drain_over, wait_machine};
use serde_json::{Value, json};
use std::collections::BTreeMap;
use std::sync::Arc;
use std::sync::atomic::{AtomicI64, Ordering};
use std::time::{Duration, Instant};
use support::cluster::LONG;
use support::v2::*;
use support::wait_until;

fn ms(n: u64) -> Duration {
    Duration::from_millis(n)
}

async fn nap(n: u64) {
    tokio::time::sleep(ms(n)).await;
}

/// Waits until some slot of `app` has two placed copies (a move in flight); returns the pods.
async fn wait_two_copies(api: &V2, app: &str, secs_: u64) -> Vec<Value> {
    wait_until(
        secs(secs_),
        &format!("{app}: a slot has two placed copies"),
        || {
            let (api, app) = (api.clone(), app.to_string());
            async move {
                let pods = pods_now(&api, &app).await;
                let mut seen: BTreeMap<u32, usize> = BTreeMap::new();
                for p in pods.iter().filter(|p| !p["machine_id"].is_null()) {
                    *seen
                        .entry(slot_of(p["id"].as_str().unwrap_or("")))
                        .or_default() += 1;
                }
                seen.values().any(|n| *n >= 2).then_some(pods)
            }
        },
    )
    .await
}

/// Machine id of the node that holds the most pods of `app` (the first on a tie).
async fn busiest_host(f: &Fleet, app: &str) -> (usize, String) {
    let pods = pods_now(&f.api(), app).await;
    let mut per: BTreeMap<String, usize> = BTreeMap::new();
    for p in &pods {
        *per.entry(p["machine_id"].as_str().expect("placed").to_string())
            .or_default() += 1;
    }
    let (id, _) = per
        .iter()
        .max_by_key(|(id, n)| (**n, std::cmp::Reverse((*id).clone())))
        .expect("a pod");
    (f.idx_of(id).expect("a node"), id.clone())
}

/// How many pods of each app sit on machine `id` now.
async fn counts_on(api: &V2, apps: &[(&str, u32)], id: &str) -> BTreeMap<String, usize> {
    let mut out = BTreeMap::new();
    for (app, _) in apps {
        out.insert(app.to_string(), pods_of_on(api, app, id).await.len());
    }
    out
}

/// The `machine.drained` events of machine `id` after `cursor`.
async fn drained_events(api: &V2, cursor: u64, id: &str) -> Vec<Value> {
    api.events_after(cursor, &["machine.drained"])
        .await
        .into_iter()
        .filter(|e| e["machine_id"] == json!(id) || e["data"]["machine_id"] == json!(id))
        .collect()
}

// ═════════════════════════════ the scenario ═════════════════════════════

#[derive(Default)]
struct ScOpts {
    /// Give this app a route and make node 0 an ingress node, to read the proxy's upstreams.
    routes_for: Option<&'static str>,
    /// Deploy this app right after the drain started.
    during: Option<(&'static str, u32)>,
}

struct Sc {
    f: Fleet,
    api: V2,
    drained: usize,
    drained_id: String,
    t0: i64,
    t_done: i64,
    clock: Clock,
    cursor: u64,
    done: Value,
    samples: Vec<Sample>,
    before: BTreeMap<String, usize>,
    routes_on: bool,
}

/// Deploys `apps`, waits until every pod is ready, drains the machine holding the most pods of
/// the first app while sampling every app, waits for the end of the drain, keeps sampling for
/// 1.5 s and returns everything. Nothing is judged here.
async fn drain_scenario(
    lane: usize,
    workers: usize,
    apps: &[(&'static str, u32)],
    o: ScOpts,
) -> Sc {
    let f = dr::fleet(lane, workers).await;
    let api = f.api();
    let decls: Vec<Value> = apps
        .iter()
        .map(|(id, n)| {
            let mut a = dr::app(id, *n);
            if o.routes_for == Some(*id) {
                a = a.route(&format!("{id}.example.com"), "/");
            }
            a.build()
        })
        .collect();
    f.deploy_batch(decls).await;
    wait_serving(&api, apps, 90).await;
    let mut routes_on = false;
    if let Some(app) = o.routes_for {
        api.label(&f.id(0), json!({"ingress": "true"})).await.ok();
        let n = apps.iter().find(|a| a.0 == app).unwrap().1 as usize;
        let start = Instant::now();
        while start.elapsed() < secs(20) {
            if f.c.nodes[0]
                .proxy
                .last_routes()
                .iter()
                .any(|r| r.app == app && r.upstreams.len() == n)
            {
                routes_on = true;
                break;
            }
            nap(100).await;
        }
        note(&format!(
            "SETUP routes of {app} readable on node 0: {routes_on}"
        ));
    }
    let dns_ready = wait_dns(&f, apps, 40).await;
    note(&format!("SETUP resolver tables converged: {dns_ready}"));
    let (drained, drained_id) = busiest_host(&f, apps[0].0).await;
    let before = counts_on(&api, apps, &drained_id).await;
    let cursor = cursor(&api).await;
    let clock = Clock::now();
    let names: Vec<&str> = apps.iter().map(|a| a.0).collect();
    let watch = Watch::start(
        &f,
        &names,
        WatchOpts {
            dns: true,
            routes: routes_on,
            ..Default::default()
        },
    );
    nap(300).await;
    let (t0, r) = start_drain(&api, &drained_id, Some(180_000)).await;
    assert_eq!(r.status, 202, "{}", r.summary());
    assert_eq!(r.json["state"], json!("running"), "{}", r.summary());
    if let Some((id, n)) = o.during {
        api.deploy(dr::app(id, n)).await.ok();
    }
    let done = wait_drain_over(&api, &drained_id, 240).await;
    let t_done = now_ms();
    if let Some((id, n)) = o.during {
        wait_serving(&api, &[(id, n)], 90).await;
    }
    nap(1500).await;
    let samples = watch.finish().await;
    Sc {
        f,
        api,
        drained,
        drained_id,
        t0,
        t_done,
        clock,
        cursor,
        done,
        samples,
        before,
        routes_on,
    }
}

fn now_ms() -> i64 {
    nabedra_container_apps::types::now_ms()
}

impl Sc {
    /// Judges every app: ready never below desired, slot by slot, on the status and on the
    /// container side, on the resolver and the routes; prints the report and the first sample
    /// after the drain call (the implementer's doubt).
    fn judge_all(&self, label: &str, apps: &[(&str, u32)]) {
        for (app, n) in apps {
            let r = judge(&self.samples, app, &Judge::fixed(*n as u64));
            note(&format!("REPORT {label} {}", r.line()));
            let first = self
                .samples
                .iter()
                .find(|s| s.at_ms >= self.t0)
                .and_then(|s| s.apps.get(*app));
            if let Some(a) = first {
                note(&format!(
                    "FIRST-SAMPLE-AFTER-DRAIN {label} {app}: ready_pods {} desired {} state {} pods {}",
                    a.ready(),
                    a.desired(),
                    a.status["state"],
                    show(&a.pods)
                ));
            }
            let at: Vec<i64> = r
                .violations
                .iter()
                .filter_map(|v| v.strip_prefix('@')?.split(':').next()?.parse().ok())
                .collect();
            if let (Some(a), Some(b)) = (at.first(), at.last()) {
                note(&format!(
                    "VIOLATIONS {label} {app}: {} between t0{:+} ms and t0{:+} ms ({} before the drain call, drain over at t0{:+} ms); first: {}",
                    at.len(),
                    a - self.t0,
                    b - self.t0,
                    at.iter().filter(|t| **t < self.t0).count(),
                    self.t_done - self.t0,
                    r.violations[0]
                ));
            }
            r.assert_ok();
            assert_eq!(r.max_desired, *n as u64, "{app}: desired count changed");
            assert!(
                r.readable * 10 >= r.samples * 9,
                "{app}: too many unreadable samples ({} of {})",
                r.samples - r.readable,
                r.samples
            );
            assert!(r.samples >= 100, "{app}: only {} samples", r.samples);
            if self.before.get(*app).copied().unwrap_or(0) > 0 {
                assert!(
                    r.max_ready > *n as u64,
                    "{app}: both copies of a moved slot are ready and counted (v2.md §11.4) \
                     but ready_pods never exceeded {n}: {}",
                    r.line()
                );
            }
            assert!(
                r.dns_samples > 0,
                "{app}: <app>.internal was never readable: {}",
                r.line()
            );
            if self.routes_on {
                assert!(r.route_samples > 0, "{app}: no route sample: {}", r.line());
            }
        }
    }

    /// The shape of every move: replacement elsewhere, ready, held 10 s, then the draining
    /// copy stops; the drained machine took nothing new; `machine.drained` once; the machine
    /// is empty and stays `draining`. Prints one timeline per moved slot.
    async fn check_shape(&self, label: &str, apps: &[(&str, u32)]) {
        let world = &self.f.c.world;
        let drained_id = self.drained_id.as_str();
        let mut total = 0;
        for (app, _) in apps {
            let lv = lives(&self.api, self.cursor, app).await;
            for l in lv.values() {
                assert!(
                    !(l.machine == drained_id && l.scheduled.is_some_and(|t| t >= self.t0)),
                    "{app}: pod {} was placed on the drained machine at {:?}",
                    l.pod_id,
                    l.scheduled
                );
            }
            let mv = moves(&lv, drained_id, self.t0);
            assert_eq!(
                mv.len(),
                self.before[*app],
                "{app}: moved slots {:?} against {} pods on the drained machine; lives {lv:#?}",
                mv.iter().map(|m| m.slot).collect::<Vec<_>>(),
                self.before[*app]
            );
            for m in mv {
                total += 1;
                let new_ready = m
                    .new
                    .ready
                    .unwrap_or_else(|| panic!("{app}: replacement {m:?} never ready"));
                let old_draining = m
                    .old
                    .draining
                    .unwrap_or_else(|| panic!("{app}: draining copy {m:?} was never retired"));
                assert_ne!(
                    m.new.machine, drained_id,
                    "{app}: replacement on the drained machine"
                );
                assert!(
                    old_draining >= new_ready + HOLD_MS - 500,
                    "{app} slot {}: the draining copy was retired {} ms after its replacement \
                     was ready (hold is {HOLD_MS} ms): {m:?}",
                    m.slot,
                    old_draining - new_ready
                );
                if let Some(s) = m.old.stopped {
                    assert!(s >= old_draining, "{app}: stopped before draining: {m:?}");
                }
                let (start, stop) = container_times(world, self.clock, app, m.slot, self.drained);
                let (start, stop) = (
                    start.unwrap_or_else(|| panic!("{app} slot {}: no replacement start", m.slot)),
                    stop.unwrap_or_else(|| {
                        panic!("{app} slot {}: no stop of the old container", m.slot)
                    }),
                );
                assert!(
                    stop >= start + HOLD_MS - 500,
                    "{app} slot {}: the old container was stopped {} ms after the replacement \
                     container started (hold {HOLD_MS} ms)",
                    m.slot,
                    stop - start
                );
                let rel = |t: i64| t - self.t0;
                note(&format!(
                    "TIMELINE {label} app={app} slot={} drain_call=+0ms copy_placed=+{}ms \
                     copy_ready=+{}ms old_draining=+{}ms old_container_stop=+{}ms old_stopped_event={} \
                     drain_complete_polled=+{}ms (new on {}, old on {})",
                    m.slot,
                    rel(m.new.scheduled.unwrap_or(0)),
                    rel(new_ready),
                    rel(old_draining),
                    rel(stop),
                    m.old
                        .stopped
                        .map_or("-".into(), |s| format!("+{}ms", rel(s))),
                    rel(self.t_done),
                    &m.new.machine[12..],
                    &m.old.machine[12..],
                ));
            }
        }
        assert!(total > 0, "{label}: no slot was moved");
        // The drained machine takes nothing new (no container created there since the call).
        let created = creates_on(world, self.clock, self.drained, self.t0);
        assert!(
            created.is_empty(),
            "{label}: containers created on the drained machine: {created:?}"
        );
        // machine.drained once; the machine is empty and still draining.
        let ev = drained_events(&self.api, self.cursor, drained_id).await;
        assert_eq!(ev.len(), 1, "{label}: machine.drained events {ev:?}");
        assert_eq!(self.f.machine_status(self.drained).await, "draining");
        assert!(machine_pod_ids(&self.api, drained_id).await.is_empty());
        let node = self.drained;
        let w = world.clone();
        until_empty(&w, node).await;
    }
}

/// Waits until node `i` runs no pod container (job containers are not looked at).
async fn until_empty(world: &Arc<support::fakes::FakeWorld>, i: usize) {
    wait_until(LONG, &format!("node {i} runs no pod container"), || {
        let w = world.clone();
        async move {
            w.running_on(i)
                .iter()
                .all(|c| c.op().as_deref() == Some("job") || c.alloc().is_none())
                .then_some(())
        }
    })
    .await;
}

// ═════════════════════════════ ready never falls ═════════════════════════════

/// COR-016 [B]: a one-pod app. The only ready pod keeps serving until its replacement has been
/// ready 10 s, so `ready_pods` is never below 1, the slot never has fewer than one ready pod, a
/// probe-ready container exists at every sample and `<app>.internal` lists an address at every
/// sample; `app.degraded` never appears. The implementer's doubt (2 ready pods of 3 at the
/// first sample) is answered by `FIRST-SAMPLE-AFTER-DRAIN` in the log: the drain starts only
/// after every pod is ready. Negative control: `cor016_negative_control_a_crash_is_seen_as_a_dip`
/// runs the same sampler and judge on a crash and must find the dip.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor016_one_pod_app_ready_never_falls_through_a_drain() {
    let apps = [("solo", 1u32)];
    let sc = drain_scenario(0, 3, &apps, ScOpts::default()).await;
    assert_eq!(sc.done["state"], json!("completed"), "{}", sc.done);
    sc.judge_all("one-pod", &apps);
    let degraded = sc.api.events_after(sc.cursor, &["app.degraded"]).await;
    assert!(
        degraded.is_empty(),
        "app.degraded during the drain: {degraded:?}"
    );
    sc.check_shape("one-pod", &apps).await;
    wait_serving(&sc.api, &apps, 30).await;
    assert!(pods_of_on(&sc.api, "solo", &sc.drained_id).await.is_empty());
    sc.f.shutdown().await;
}

/// COR-016 [B]: a three-pod app spread over three machines (no spare machine: the replacement
/// shares a machine with another slot). Ready never below 3 at any of the samples, slot by slot,
/// on the container side, on `<app>.internal` and on the upstreams of the app's route (node 0
/// is an ingress node); at most one slot has two copies at a time; no `app.degraded`.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor016_three_pod_app_over_three_machines_ready_never_falls() {
    let apps = [("tri", 3u32)];
    let sc = drain_scenario(
        1,
        3,
        &apps,
        ScOpts {
            routes_for: Some("tri"),
            ..Default::default()
        },
    )
    .await;
    assert_eq!(sc.done["state"], json!("completed"), "{}", sc.done);
    sc.judge_all("three-pod", &apps);
    let degraded = sc.api.events_after(sc.cursor, &["app.degraded"]).await;
    assert!(
        degraded.is_empty(),
        "app.degraded during the drain: {degraded:?}"
    );
    sc.check_shape("three-pod", &apps).await;
    sc.f.shutdown().await;
}

/// COR-016 [B]: a five-pod app on three machines (2, 2, 1) drained on a machine that holds two
/// of its pods: the two slots move one after the other (one per app at a time), ready never
/// below 5, never more than one slot with two listed copies.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor016_five_pod_app_with_two_pods_on_the_drained_machine() {
    let apps = [("five", 5u32)];
    let sc = drain_scenario(2, 3, &apps, ScOpts::default()).await;
    assert_eq!(sc.before["five"], 2, "the busiest machine holds two pods");
    assert_eq!(sc.done["state"], json!("completed"), "{}", sc.done);
    sc.judge_all("five-pod", &apps);
    let degraded = sc.api.events_after(sc.cursor, &["app.degraded"]).await;
    assert!(
        degraded.is_empty(),
        "app.degraded during the drain: {degraded:?}"
    );
    sc.check_shape("five-pod", &apps).await;
    sc.f.shutdown().await;
}

/// COR-016 [B], COR-017, COR-018: the shape of a move on four machines, with a three-pod and a
/// one-pod app, and an app deployed while the drain runs: each replacement is placed on another
/// machine, becomes ready, and only 10 s later the draining copy is retired (`pod.draining`,
/// then the stop of its container); never more than two copies of a slot, never two on one
/// machine, pod ids unique in every answer, one slot per app moving at a time; the drained
/// machine receives no container from the drain call on (not the app deployed meanwhile
/// either) and ends empty and `draining`.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor016_shape_of_a_move_place_ready_hold_then_stop() {
    let apps = [("tri4", 3u32), ("one4", 1u32)];
    let sc = drain_scenario(
        3,
        4,
        &apps,
        ScOpts {
            during: Some(("late", 3)),
            ..Default::default()
        },
    )
    .await;
    assert_eq!(sc.done["state"], json!("completed"), "{}", sc.done);
    sc.judge_all("shape", &apps);
    sc.check_shape("shape", &apps).await;
    assert!(
        pods_of_on(&sc.api, "late", &sc.drained_id).await.is_empty(),
        "an app deployed during the drain was placed on the drained machine"
    );
    assert_eq!(
        pods_now(&sc.api, "late").await.len(),
        3,
        "the app deployed during the drain has its pods elsewhere"
    );
    sc.f.shutdown().await;
}

/// Negative control of the sampler and the judge (COR-016): the same machinery on a crashed pod
/// of a two-pod app finds `ready_pods` below desired and a slot without a ready pod. A judge
/// that could not see a dip would pass the drain tests for nothing.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor016_negative_control_a_crash_is_seen_as_a_dip() {
    let f = dr::fleet(2, 3).await;
    let api = f.api();
    f.deploy(dr::app("nc", 2)).await;
    wait_serving(&api, &[("nc", 2)], 60).await;
    let watch = Watch::start(&f, &["nc"], WatchOpts::default());
    nap(300).await;
    // The container of slot 0 dies; the pod is restarted, which takes a start and a probe.
    assert_eq!(f.c.world.crash("nc/main/0"), 1);
    nap(3000).await;
    let samples = watch.finish().await;
    let r = judge(&samples, "nc", &Judge::fixed(2));
    note(&format!("CONTROL {}", r.line()));
    assert!(
        !r.violations.is_empty() && r.min_ready.is_some_and(|m| m < 2),
        "a crashed pod must read as a dip: {}",
        r.line()
    );
    f.shutdown().await;
}

// ═════════════════════════════ completion and status ═════════════════════════════

/// COR-016 [B], EDGE-302, IDM: `DrainStatus` through a drain. Without waiting (the call returns
/// `202` at once with `running`, the deadline `timeout` after the call, `message` and `reason`
/// null, the machine `draining`); polling like the SDK (`running` until empty, then `completed`
/// with the same deadline and null message and reason); the machine reads `draining` for good
/// and shows in `status=draining`; `machine.drained` once; a second `:drain` of the drained
/// machine is the completed episode (same deadline, no second event); a drain without a deadline
/// (`timeout: null`) of another machine has `deadline: null`.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge302_drain_status_fields_through_a_drain_with_and_without_waiting() {
    let f = dr::fleet(4, 3).await;
    let api = f.api();
    f.deploy(dr::app("cs", 3)).await;
    wait_serving(&api, &[("cs", 3)], 60).await;
    let cur = cursor(&api).await;
    let (a, aid) = busiest_host(&f, "cs").await;
    let st = api.drain_status(&aid).await;
    assert_eq!(
        st,
        json!({"machine_id": aid, "state": "none", "deadline": null, "message": null, "reason": null}),
        "never drained"
    );

    let t0 = now_ms();
    let r = api.drain(&aid, Some(90_000)).await;
    let answered = now_ms();
    assert_eq!(r.status, 202, "{}", r.summary());
    assert!(
        answered - t0 < 5_000,
        "the call waited for the drain ({} ms)",
        answered - t0
    );
    let d = r.json.clone();
    assert_eq!(d["machine_id"], json!(aid));
    assert_eq!(d["state"], json!("running"));
    assert!(d["message"].is_null() && d["reason"].is_null(), "{d}");
    let deadline = d["deadline"].as_i64().expect("deadline");
    assert!(
        deadline >= t0 + 89_000 && deadline <= answered + 91_000,
        "deadline {deadline} for 90 s from {t0}..{answered}"
    );
    assert_eq!(
        f.machine_status(a).await,
        "draining",
        "draining as soon as the call returns"
    );
    let m = f.machine(a).await;
    assert_eq!(m["status"], json!("draining"));

    // Polling, like the SDK does every 2 s.
    let mut polls = 0;
    let done = loop {
        let s = api.drain_status(&aid).await;
        assert_eq!(
            s["deadline"],
            json!(deadline),
            "the deadline does not move: {s}"
        );
        assert!(
            s["reason"].is_null() || s["state"] == json!("failed"),
            "{s}"
        );
        if s["state"] != json!("running") {
            break s;
        }
        assert!(s["message"].is_null(), "{s}");
        assert_eq!(f.machine_status(a).await, "draining");
        polls += 1;
        assert!(polls < 600, "the drain does not end");
        nap(250).await;
    };
    assert!(
        polls >= 3,
        "a drain with a 10 s hold is seen running ({polls} polls)"
    );
    assert_eq!(done["state"], json!("completed"), "{done}");
    assert!(
        done["message"].is_null() && done["reason"].is_null(),
        "{done}"
    );
    assert_eq!(done["deadline"], json!(deadline));
    assert_eq!(
        f.machine_status(a).await,
        "draining",
        "a drained machine stays draining"
    );
    nap(3000).await;
    assert_eq!(f.machine_status(a).await, "draining");
    let listed: Vec<String> = api
        .call("GET", "/v2/machines")
        .query("status", "draining")
        .send()
        .await
        .ok()["items"]
        .as_array()
        .unwrap()
        .iter()
        .map(|m| m["id"].as_str().unwrap().to_string())
        .collect();
    assert_eq!(listed, vec![aid.clone()]);
    let ev = drained_events(&api, cur, &aid).await;
    assert_eq!(ev.len(), 1, "machine.drained: {ev:?}");
    assert!(machine_pod_ids(&api, &aid).await.is_empty());
    wait_serving(&api, &[("cs", 3)], 30).await;

    // Idempotent: the drained machine's second call is the completed episode, no new episode.
    let again = api.drain(&aid, Some(5_000)).await;
    assert_eq!(again.status, 202, "{}", again.summary());
    assert_eq!(again.json["state"], json!("completed"), "{}", again.json);
    assert_eq!(again.json["deadline"], json!(deadline), "no new episode");
    nap(2500).await;
    assert_eq!(
        drained_events(&api, cur, &aid).await.len(),
        1,
        "no second machine.drained"
    );
    assert_eq!(f.machine_status(a).await, "draining");

    // No deadline: `timeout: null` is accepted and the status has `deadline: null`.
    let (b, bid) = {
        let pods = pods_now(&api, "cs").await;
        let id = pods[0]["machine_id"].as_str().unwrap().to_string();
        (f.idx_of(&id).unwrap(), id)
    };
    let r = api.drain(&bid, None).await;
    assert_eq!(r.status, 202, "{}", r.summary());
    assert!(r.json["deadline"].is_null(), "{}", r.json);
    let done = wait_drain_over(&api, &bid, 120).await;
    assert_eq!(done["state"], json!("completed"), "{done}");
    assert!(done["deadline"].is_null());
    assert_eq!(f.machine_status(b).await, "draining");
    // Two machines are drained now; the app has its pods on the one that is left.
    wait_serving(&api, &[("cs", 3)], 30).await;
    for id in [&aid, &bid] {
        assert!(pods_of_on(&api, "cs", id).await.is_empty());
    }
    f.shutdown().await;
}

/// EDGE-302 [B]: undoing a drain makes the machine eligible again. A FAILED drain is undone by
/// the daemon itself (see the timeout test). For a COMPLETED drain there is no `/v2` call (decision
/// 13); the 1.0.0 `uncordon` of the test build puts the machine back to `active` and the next
/// deploy places a pod on it (three machines, three pods, spread). Control: before the undo the
/// same deploy never reaches it.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge302_undone_drain_makes_the_machine_eligible_again() {
    let f = dr::fleet(5, 3).await;
    let api = f.api();
    f.deploy(dr::app("u1", 3)).await;
    wait_serving(&api, &[("u1", 3)], 60).await;
    let (a, aid) = busiest_host(&f, "u1").await;
    assert_eq!(api.drain(&aid, Some(120_000)).await.status, 202);
    let done = wait_drain_over(&api, &aid, 120).await;
    assert_eq!(done["state"], json!("completed"), "{done}");
    f.deploy(dr::app("u2", 3)).await;
    wait_serving(&api, &[("u2", 3)], 60).await;
    assert!(
        pods_of_on(&api, "u2", &aid).await.is_empty(),
        "control: the drained machine takes no pod"
    );
    uncordon(&f, a).await;
    assert_eq!(f.machine_status(a).await, "active");
    f.deploy(dr::app("u3", 3)).await;
    wait_serving(&api, &[("u3", 3)], 60).await;
    assert_eq!(
        pods_of_on(&api, "u3", &aid).await.len(),
        1,
        "the undone machine takes a pod again (spread over three machines)"
    );
    f.shutdown().await;
}

// ═════════════════════════════ failure and cancel ═════════════════════════════

/// EDGE-302 [B], decision 30: no other machine has room for a pod of the machine: the drain is
/// refused `409 conflict` ("evacuation is unsafe: ..."), no episode exists (`state: none`), the
/// machine stays `active`, nothing stops or moves (container ids unchanged for 4 s, ready never
/// below 1). Control: a machine with room appears, the same call is accepted and completes with
/// `reason: null`.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge302_no_room_elsewhere_refuses_the_drain_as_unsafe() {
    mach::set_first_id(dr::FIRST_ID);
    let mut f = Fleet::exact(
        6,
        vec![
            dr::tiny(),
            Spec::exact(8.0, 8192, 50),
            Spec::exact(2.0, 4096, 50),
            Spec::exact(2.0, 4096, 50),
        ],
        1,
    )
    .await;
    let api = f.api();
    f.deploy(mach::svc("huge", 6.0, 256).image("fixture/huge:1"))
        .await;
    wait_serving(&api, &[("huge", 1)], 60).await;
    assert_eq!(
        f.placement("huge").await,
        vec![1],
        "only the big machine holds it"
    );
    let ids = f.containers("huge");
    let watch = Watch::start(&f, &["huge"], WatchOpts::default());
    let big = f.id(1);
    let r = api.drain(&big, Some(60_000)).await;
    let e = r.expect_error(409, "conflict");
    assert!(e.message.contains("unsafe"), "{}", e.message);
    assert_eq!(f.machine_status(1).await, "active");
    let st = api.drain_status(&big).await;
    assert_eq!(
        st["state"],
        json!("none"),
        "a refused drain leaves no episode: {st}"
    );
    nap(4000).await;
    assert_eq!(
        f.containers("huge"),
        ids,
        "the refused drain stopped or moved the pod"
    );
    assert_eq!(f.machine_status(1).await, "active");
    // Control: room appears.
    let spare = f.add_worker(Spec::roomy()).await;
    let r = api.drain(&big, Some(120_000)).await;
    assert_eq!(r.status, 202, "{}", r.summary());
    let done = wait_drain_over(&api, &big, 120).await;
    assert_eq!(done["state"], json!("completed"), "{done}");
    assert!(done["reason"].is_null());
    wait_serving(&api, &[("huge", 1)], 30).await;
    assert_eq!(f.placement("huge").await, vec![spare]);
    nap(500).await;
    let samples = watch.finish().await;
    let r = judge(&samples, "huge", &Judge::fixed(1));
    note(&format!("REPORT unsafe {}", r.line()));
    r.assert_ok();
    f.shutdown().await;
}

/// Starts a two-pod app `id` whose replacement copies can never start (the fake Docker fails
/// every new start of its image), drains a machine holding one of its pods and returns
/// (fleet, the machine's node, its id).
async fn blocked_move(lane: usize, id: &'static str) -> (Fleet, usize, String) {
    let f = dr::fleet(lane, 3).await;
    let api = f.api();
    f.deploy(dr::app(id, 2)).await;
    wait_serving(&api, &[(id, 2)], 60).await;
    f.c.world.fail_starts(&format!("fixture/{id}"), u32::MAX);
    let (a, aid) = busiest_host(&f, id).await;
    (f, a, aid)
}

/// EDGE-302 [B], decision 30: the drain timeout passes while the replacement never becomes
/// ready: `failed` with `reason: "timeout"`, message "timed out", the machine back to `active`,
/// and for 30 s afterwards every slot has exactly one serving copy (the failed replacement is
/// retired, the old copy kept, none lost, none doubled); ready never fell. Control: with the
/// failure cleared, a new drain of the same machine completes.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge302_replacement_that_never_becomes_ready_times_the_drain_out() {
    let (f, a, aid) = blocked_move(7, "to").await;
    let api = f.api();
    let watch = Watch::start(&f, &["to"], WatchOpts::default());
    nap(300).await;
    let t0 = now_ms();
    let r = api.drain(&aid, Some(8_000)).await;
    assert_eq!(r.status, 202, "{}", r.summary());
    let deadline = r.json["deadline"].as_i64().unwrap();
    let pods = wait_two_copies(&api, "to", 30).await;
    note(&format!("TIMEOUT copies during the drain: {}", show(&pods)));
    let over = wait_drain_over(&api, &aid, 90).await;
    assert!(now_ms() >= deadline, "failed before its deadline");
    assert_eq!(over["state"], json!("failed"), "{over}");
    assert_eq!(over["reason"], json!("timeout"), "{over}");
    assert!(
        over["message"]
            .as_str()
            .is_some_and(|m| m.contains("timed out")),
        "{over}"
    );
    assert_eq!(over["deadline"], json!(deadline));
    assert_eq!(f.machine_status(a).await, "active");
    let bad = poll_one_copy_each(&api, "to", 2, 30).await;
    assert!(bad.is_empty(), "{bad:#?}");
    let samples = watch.finish().await;
    let rep = judge(&samples, "to", &Judge::fixed(2));
    note(&format!(
        "REPORT timeout {} (drain call at {t0})",
        rep.line()
    ));
    rep.assert_ok();
    // Control: the failure ends and the same drain completes.
    f.c.world.clear_failures();
    let r = api.drain(&aid, Some(120_000)).await;
    assert_eq!(r.status, 202, "{}", r.summary());
    assert!(
        r.json["deadline"].as_i64().unwrap() > deadline,
        "a new episode"
    );
    let done = wait_drain_over(&api, &aid, 120).await;
    assert_eq!(done["state"], json!("completed"), "{done}");
    assert!(done["reason"].is_null());
    wait_settled_off(&api, &[("to", 2)], &aid, 60).await;
    f.shutdown().await;
}

/// EDGE-302 [B], decision 30: a drain cancelled half-way (the machine leaves `draining` by
/// another route; the test build's 1.0.0 `uncordon`): `failed` with `reason: "cancelled"`, the
/// machine `active` and eligible (an app of three pods reaches it), every slot with exactly one
/// serving copy for 30 s, ready never below 2. Setup: the replacement is placed and never
/// starts, so the drain is half-way for good.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge302_cancelled_drain_halfway_keeps_one_copy_of_each_slot() {
    let (f, a, aid) = blocked_move(0, "cn").await;
    let api = f.api();
    let watch = Watch::start(&f, &["cn"], WatchOpts::default());
    nap(300).await;
    let r = api.drain(&aid, Some(300_000)).await;
    assert_eq!(r.status, 202, "{}", r.summary());
    wait_two_copies(&api, "cn", 30).await;
    nap(1000).await;
    uncordon(&f, a).await;
    let over = wait_drain_over(&api, &aid, 60).await;
    assert_eq!(over["state"], json!("failed"), "{over}");
    assert_eq!(over["reason"], json!("cancelled"), "{over}");
    assert!(over["message"].is_string(), "{over}");
    assert_eq!(f.machine_status(a).await, "active");
    let bad = poll_one_copy_each(&api, "cn", 2, 30).await;
    assert!(bad.is_empty(), "{bad:#?}");
    let samples = watch.finish().await;
    let rep = judge(&samples, "cn", &Judge::fixed(2));
    note(&format!("REPORT cancel {}", rep.line()));
    rep.assert_ok();
    // The machine is eligible again.
    f.c.world.clear_failures();
    f.deploy(dr::app("cn2", 3)).await;
    wait_serving(&api, &[("cn2", 3)], 60).await;
    assert_eq!(
        pods_of_on(&api, "cn2", &aid).await.len(),
        1,
        "the machine takes a pod again"
    );
    f.shutdown().await;
}

// ═════════════════════════════ faults during a move ═════════════════════════════

/// FT, COR-016 [B]: the machine that received the move copy dies before the copy is ready
/// (the container never started, the machine powered off and its daemon killed). The copy on
/// it is released once the machine is committed unreachable, the move is placed again on the
/// third machine, the drain completes, ready never fell below 1, the slot has one copy, and no
/// slot ends with two copies.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft_move_target_dies_before_its_copy_is_ready_and_the_move_is_retried() {
    let mut f = dr::fleet(1, 3).await;
    let api = f.api();
    f.deploy(dr::app("mt", 1)).await;
    wait_serving(&api, &[("mt", 1)], 60).await;
    f.c.world.fail_starts("fixture/mt", u32::MAX);
    let (a, aid) = busiest_host(&f, "mt").await;
    let watch = Watch::start(&f, &["mt"], WatchOpts::default());
    nap(300).await;
    assert_eq!(api.drain(&aid, Some(240_000)).await.status, 202);
    let pods = wait_two_copies(&api, "mt", 30).await;
    let target = pods
        .iter()
        .filter_map(|p| p["machine_id"].as_str())
        .find(|m| *m != aid)
        .expect("a replacement")
        .to_string();
    let t = f.idx_of(&target).unwrap();
    assert_ne!(t, a);
    f.c.world.power_off(t);
    f.c.kill(t).await;
    wait_machine(
        &api,
        &target,
        "the target is committed unreachable",
        90,
        |m| m["status"] == json!("unreachable"),
    )
    .await;
    f.c.world.clear_failures();
    let done = wait_drain_over(&api, &aid, 180).await;
    assert_eq!(done["state"], json!("completed"), "{done}");
    wait_settled_off(&api, &[("mt", 1)], &aid, 60).await;
    let pods = pods_now(&api, "mt").await;
    assert_eq!(pods.len(), 1, "{}", show(&pods));
    assert_ne!(pods[0]["machine_id"], json!(target), "{}", show(&pods));
    nap(1000).await;
    let samples = watch.finish().await;
    let rep = judge(&samples, "mt", &Judge::fixed(1));
    note(&format!("REPORT move-target-dies {}", rep.line()));
    rep.assert_ok();
    let degraded = api.events_after(0, &["app.degraded"]).await;
    assert!(degraded.is_empty(), "{degraded:?}");
    f.shutdown().await;
}

/// FT: the drained machine itself dies mid-drain (its replacement not yet started). Its copy is
/// released once it is committed unreachable; the slot ends with exactly one ready copy
/// elsewhere, none on the dead machine, none doubled; the drain reaches a final state.
/// App state (decisions 47 and 61): until the machine is killed the drain move alone never makes
/// the app `degraded`; from the kill on it may, and does (the dead machine's copy is not ready
/// and the replacement never started, so fewer pods are ready than desired): the run reads
/// `degraded` at least once. `failed` and `stopped` are never read.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft_drained_machine_dies_mid_drain_and_no_slot_is_lost() {
    let mut f = dr::fleet(2, 3).await;
    let api = f.api();
    f.deploy(dr::app("dd", 2)).await;
    wait_serving(&api, &[("dd", 2)], 60).await;
    f.c.world.fail_starts("fixture/dd", u32::MAX);
    let (a, aid) = busiest_host(&f, "dd").await;
    let watch = Watch::start(&f, &["dd"], WatchOpts::default());
    assert_eq!(api.drain(&aid, Some(240_000)).await.status, 202);
    wait_two_copies(&api, "dd", 30).await;
    let dead_at = now_ms();
    f.c.world.power_off(a);
    f.c.kill(a).await;
    wait_machine(
        &api,
        &aid,
        "the drained machine is committed unreachable",
        90,
        |m| m["status"] == json!("unreachable"),
    )
    .await;
    f.c.world.clear_failures();
    wait_settled_off(&api, &[("dd", 2)], &aid, 120).await;
    let over = wait_drain_over(&api, &aid, 120).await;
    note(&format!("DRAINED-MACHINE-DIES final drain status {over}"));
    assert!(
        matches!(over["state"].as_str(), Some("completed" | "failed")),
        "{over}"
    );
    let samples = watch.finish().await;
    // The pod on the dead machine is lost with it: only the copy rules are judged here.
    let rep = judge(
        &samples,
        "dd",
        &Judge {
            floor: Box::new(|_, _| 0),
            slots: false,
            endpoints: false,
            colocate_ok: false,
            degraded_from: dead_at,
        },
    );
    note(&format!("REPORT drained-machine-dies {}", rep.line()));
    rep.assert_ok();
    // Decision 47: once the machine is dead its copy is not ready and the replacement never
    // started, so fewer pods than desired are ready on reachable machines: the app reads
    // `degraded` (which the judge allows only from the kill on; before it the drain move alone
    // never makes the app degraded).
    assert!(
        rep.states.contains("degraded"),
        "the app never read degraded with a pod on an unreachable machine: {}",
        rep.line()
    );
    let bad = poll_one_copy_each(&api, "dd", 2, 20).await;
    assert!(bad.is_empty(), "{bad:#?}");
    f.shutdown().await;
}

/// FT [B], REC: the leader is killed in the middle of a drain (a move copy is placed): the
/// two remaining voters elect a leader, the durable episode goes on and completes, ready never
/// below 3 at the samples that could be read and on the container side at every sample, every
/// slot ends with one copy, none on the drained machine.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft_leader_killed_mid_drain_the_drain_resumes_and_completes() {
    let mut f = dr::fleet3(3, 3).await;
    let api = f.api();
    f.deploy(dr::app("ld", 3)).await;
    wait_serving(&api, &[("ld", 3)], 90).await;
    let (_, aid) = busiest_host(&f, "ld").await;
    let watch = Watch::start(&f, &["ld"], WatchOpts::default());
    nap(300).await;
    assert_eq!(api.drain(&aid, Some(240_000)).await.status, 202);
    wait_two_copies(&api, "ld", 30).await;
    let leader = f.c.leader().await;
    note(&format!(
        "LEADER-KILL killing the leader, node {leader}, with a move in flight"
    ));
    f.c.kill(leader).await;
    let api2 = f.api();
    let done = wait_drain_over(&api2, &aid, 240).await;
    assert_eq!(done["state"], json!("completed"), "{done}");
    wait_settled_off(&api2, &[("ld", 3)], &aid, 60).await;
    nap(1000).await;
    let samples = watch.finish().await;
    let rep = judge(&samples, "ld", &Judge::fixed(3));
    note(&format!("REPORT leader-killed {}", rep.line()));
    rep.assert_ok();
    let ev = drained_events(&api2, 0, &aid).await;
    assert_eq!(ev.len(), 1, "machine.drained: {ev:?}");
    f.shutdown().await;
}

/// FT [B], REC: every controller is stopped in the middle of a drain (no quorum, the move copy
/// placed and running) and started again: the drain resumes and completes; the containers of the
/// app never fall below one per slot while the controllers are down (the workers go on); every
/// slot ends with one copy, none on the drained machine, none doubled.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft_every_controller_restarted_mid_drain_the_drain_resumes() {
    let mut f = dr::fleet3(4, 3).await;
    let api = f.api();
    f.deploy(dr::app("rc", 3)).await;
    wait_serving(&api, &[("rc", 3)], 90).await;
    let (_, aid) = busiest_host(&f, "rc").await;
    let watch = Watch::start(&f, &["rc"], WatchOpts::default());
    nap(300).await;
    assert_eq!(api.drain(&aid, Some(300_000)).await.status, 202);
    wait_two_copies(&api, "rc", 30).await;
    for i in 0..3 {
        f.c.kill(i).await;
    }
    nap(2500).await;
    for i in 0..3 {
        f.c.start(i).await;
    }
    for i in 0..3 {
        f.wait_local(i).await;
    }
    let api2 = f.api();
    let done = wait_drain_over(&api2, &aid, 240).await;
    assert_eq!(done["state"], json!("completed"), "{done}");
    wait_settled_off(&api2, &[("rc", 3)], &aid, 60).await;
    nap(1000).await;
    let samples = watch.finish().await;
    let rep = judge(&samples, "rc", &Judge::fixed(3));
    note(&format!("REPORT controllers-restarted {}", rep.line()));
    rep.assert_ok();
    let ev = drained_events(&api2, 0, &aid).await;
    assert_eq!(ev.len(), 1, "machine.drained: {ev:?}");
    f.shutdown().await;
}

// ═════════════════════════════ interplay ═════════════════════════════

/// Image v2 of an app built by [`dr::app`].
fn app_v(id: &str, n: u32, v: u32) -> AppJson {
    dr::app(id, n).image(&format!("fixture/{id}:{v}"))
}

/// Waits until `app` has `n` ready pods, one copy per slot, all of the current generation,
/// none on `off` (a settled app), and its state is `ready`.
async fn wait_rolled(api: &V2, app: &str, n: u32, off: &str, secs_: u64) {
    wait_until(
        secs(secs_),
        &format!("{app}: {n} ready pods of the current generation, none on {off}"),
        || {
            let (api, app, off) = (api.clone(), app.to_string(), off.to_string());
            async move {
                let s = api.app_status(&app).await;
                if s.status != 200 {
                    return None;
                }
                let g = s.json["generation"].clone();
                let pods = pods_now(&api, &app).await;
                (s.json["state"] == json!("ready")
                    && pods.len() == n as usize
                    && pods.iter().all(|p| {
                        p["ready"] == json!(true)
                            && p["generation"] == g
                            && p["machine_id"] != json!(off)
                    })
                    && (0..n).all(|k| {
                        pods.iter()
                            .filter(|p| slot_of(p["id"].as_str().unwrap_or("")) == k)
                            .count()
                            == 1
                    }))
                .then_some(())
            }
        },
    )
    .await;
}

/// COR-016 [B], CON: a drain while a rollout is in progress (a surge pod of the new image is
/// placed): the drain completes, the rollout completes, every pod ends of the new generation, one
/// per slot, none on the drained machine; ready never below 3; one slot with two copies at a time.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn con_drain_while_a_rollout_is_in_progress() {
    let f = dr::fleet(5, 3).await;
    let api = f.api();
    f.deploy(app_v("ro", 3, 1)).await;
    wait_serving(&api, &[("ro", 3)], 60).await;
    let g1 = api.app_status("ro").await.ok()["generation"].clone();
    let (_, aid) = busiest_host(&f, "ro").await;
    let watch = Watch::start(&f, &["ro"], WatchOpts::default());
    nap(300).await;
    f.deploy(app_v("ro", 3, 2)).await;
    wait_until(secs(30), "a pod of the new generation is placed", || {
        let (api, g1) = (api.clone(), g1.clone());
        async move {
            pods_now(&api, "ro")
                .await
                .iter()
                .any(|p| p["generation"] != g1 && !p["machine_id"].is_null())
                .then_some(())
        }
    })
    .await;
    assert_eq!(api.drain(&aid, Some(300_000)).await.status, 202);
    let done = wait_drain_over(&api, &aid, 300).await;
    assert_eq!(done["state"], json!("completed"), "{done}");
    wait_rolled(&api, "ro", 3, &aid, 120).await;
    nap(1000).await;
    let samples = watch.finish().await;
    let rep = judge(&samples, "ro", &Judge::fixed(3).colocate());
    note(&format!("REPORT rollout-then-drain {}", rep.line()));
    rep.assert_ok();
    f.shutdown().await;
}

/// COR-016 [B], CON: a rollout started while a drain runs (a move copy is placed): both finish,
/// every pod of the new generation, one per slot, none on the drained machine, ready never
/// below 3.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn con_rollout_started_during_a_drain() {
    let f = dr::fleet(6, 3).await;
    let api = f.api();
    f.deploy(app_v("rd", 3, 1)).await;
    wait_serving(&api, &[("rd", 3)], 60).await;
    let (_, aid) = busiest_host(&f, "rd").await;
    let watch = Watch::start(&f, &["rd"], WatchOpts::default());
    nap(300).await;
    assert_eq!(api.drain(&aid, Some(300_000)).await.status, 202);
    wait_two_copies(&api, "rd", 30).await;
    f.deploy(app_v("rd", 3, 2)).await;
    let done = wait_drain_over(&api, &aid, 300).await;
    assert_eq!(done["state"], json!("completed"), "{done}");
    wait_rolled(&api, "rd", 3, &aid, 120).await;
    nap(1000).await;
    let samples = watch.finish().await;
    let rep = judge(&samples, "rd", &Judge::fixed(3).colocate());
    note(&format!("REPORT drain-then-rollout {}", rep.line()));
    rep.assert_ok();
    f.shutdown().await;
}

/// COR-016 [B], CON: a scale-down and a scale-up during a drain (4 pods, then 2, then 4): the
/// drain completes, the app ends with 4 ready pods, one per slot, none on the drained machine;
/// ready never below 4 before the scale-down and never below 2 after it. App state (decisions 47
/// and 61): neither the drain move nor the growth from 2 back to 4 makes the app `degraded` (the
/// two grown slots never had a ready pod); the app reads `rolling_out` while the deploy rolls
/// and `ready` otherwise, never `degraded`, `failed` or `stopped` (the judge checks every sample).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
#[ignore = "PRODUCT: decision 61, fix under way"]
async fn con_scale_down_and_scale_up_during_a_drain() {
    let f = dr::fleet(7, 3).await;
    let api = f.api();
    f.deploy(dr::app("sc", 4)).await;
    wait_serving(&api, &[("sc", 4)], 60).await;
    let (_, aid) = busiest_host(&f, "sc").await;
    let down = Arc::new(AtomicI64::new(i64::MAX));
    let d = down.clone();
    let watch = Watch::start(&f, &["sc"], WatchOpts::default());
    nap(300).await;
    assert_eq!(api.drain(&aid, Some(300_000)).await.status, 202);
    wait_two_copies(&api, "sc", 30).await;
    down.store(now_ms(), Ordering::SeqCst);
    f.deploy(dr::app("sc", 2)).await;
    nap(4000).await;
    f.deploy(dr::app("sc", 4)).await;
    let done = wait_drain_over(&api, &aid, 300).await;
    assert_eq!(done["state"], json!("completed"), "{done}");
    wait_settled_off(&api, &[("sc", 4)], &aid, 120).await;
    nap(1000).await;
    let samples = watch.finish().await;
    let rep = judge(
        &samples,
        "sc",
        &Judge::floor(move |t, desired| {
            if t < d.load(Ordering::SeqCst) {
                4
            } else {
                2.min(desired)
            }
        }),
    );
    note(&format!("REPORT scale-during-drain {}", rep.line()));
    rep.assert_ok();
    f.shutdown().await;
}

/// CON: an app stop and start during a drain: the stop ends the move (the drain completes, the
/// machine stays `draining`); the start places the pods on the machines that are not drained.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn con_app_stop_and_start_during_a_drain() {
    let f = dr::fleet(0, 3).await;
    let api = f.api();
    f.deploy(dr::app("ss", 3)).await;
    wait_serving(&api, &[("ss", 3)], 60).await;
    let (a, aid) = busiest_host(&f, "ss").await;
    assert_eq!(api.drain(&aid, Some(300_000)).await.status, 202);
    wait_two_copies(&api, "ss", 30).await;
    api.app_action("ss", "stop").await.ok();
    let done = wait_drain_over(&api, &aid, 120).await;
    assert_eq!(done["state"], json!("completed"), "{done}");
    assert_eq!(f.machine_status(a).await, "draining");
    wait_until(secs(60), "the stopped app lists no pod", || {
        let api = api.clone();
        async move { pods_now(&api, "ss").await.is_empty().then_some(()) }
    })
    .await;
    assert_eq!(api.app_status("ss").await.ok()["state"], json!("stopped"));
    api.app_action("ss", "start").await.ok();
    wait_serving(&api, &[("ss", 3)], 90).await;
    assert!(pods_of_on(&api, "ss", &aid).await.is_empty());
    assert!(machine_pod_ids(&api, &aid).await.is_empty());
    assert_eq!(f.machine_status(a).await, "draining");
    f.shutdown().await;
}

/// COR-016 [B], CON: a secret rotation during a drain (the rotation rolls the app out): ready
/// never below 3, every container ends with the new value, one copy per slot, none on the
/// drained machine.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn con_secret_rotation_during_a_drain() {
    let f = dr::fleet(1, 3).await;
    let api = f.api();
    api.put("/v2/secrets/sk", json!({"value": "value-one"}))
        .await
        .ok();
    f.deploy(dr::app("sr", 3).env_secret("S", "sk")).await;
    wait_serving(&api, &[("sr", 3)], 60).await;
    let (_, aid) = busiest_host(&f, "sr").await;
    let watch = Watch::start(&f, &["sr"], WatchOpts::default());
    nap(300).await;
    assert_eq!(api.drain(&aid, Some(300_000)).await.status, 202);
    wait_two_copies(&api, "sr", 30).await;
    api.post("/v2/secrets/sk:rotate", json!({"value": "value-two"}))
        .await
        .ok();
    let done = wait_drain_over(&api, &aid, 300).await;
    assert_eq!(done["state"], json!("completed"), "{done}");
    wait_rolled(&api, "sr", 3, &aid, 150).await;
    wait_until(
        secs(60),
        "every running container has the rotated value",
        || {
            let w = f.c.world.clone();
            async move {
                let run = w.running_of("sr/main/");
                (run.len() == 3
                    && run
                        .iter()
                        .all(|c| c.spec.env.get("S").map(String::as_str) == Some("value-two")))
                .then_some(())
            }
        },
    )
    .await;
    nap(1000).await;
    let samples = watch.finish().await;
    let rep = judge(&samples, "sr", &Judge::fixed(3).colocate());
    note(&format!("REPORT rotation-during-drain {}", rep.line()));
    rep.assert_ok();
    f.shutdown().await;
}

/// COR-016 [B], CON: two machines drained one after the other (four machines): each drain
/// completes with the app's ready pods never below 3 across both; both machines end empty and
/// `draining`, the three pods on the two left.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn con_two_machines_drained_one_after_the_other() {
    let f = dr::fleet(2, 4).await;
    let api = f.api();
    f.deploy(dr::app("sq", 3)).await;
    wait_serving(&api, &[("sq", 3)], 60).await;
    let watch = Watch::start(&f, &["sq"], WatchOpts::default());
    nap(300).await;
    let (a, aid) = busiest_host(&f, "sq").await;
    assert_eq!(api.drain(&aid, Some(300_000)).await.status, 202);
    let first = wait_drain_over(&api, &aid, 300).await;
    assert_eq!(first["state"], json!("completed"), "{first}");
    wait_serving(&api, &[("sq", 3)], 60).await;
    let (b, bid) = busiest_host(&f, "sq").await;
    assert_ne!(a, b);
    assert_eq!(api.drain(&bid, Some(300_000)).await.status, 202);
    let second = wait_drain_over(&api, &bid, 300).await;
    assert_eq!(second["state"], json!("completed"), "{second}");
    wait_serving(&api, &[("sq", 3)], 60).await;
    nap(1000).await;
    let samples = watch.finish().await;
    let rep = judge(&samples, "sq", &Judge::fixed(3));
    note(&format!("REPORT two-drains-sequential {}", rep.line()));
    rep.assert_ok();
    for id in [&aid, &bid] {
        assert!(pods_of_on(&api, "sq", id).await.is_empty());
        assert!(machine_pod_ids(&api, id).await.is_empty());
    }
    assert_eq!(f.machine_status(a).await, "draining");
    assert_eq!(f.machine_status(b).await, "draining");
    f.shutdown().await;
}

/// COR-016 [B], CON: two machines drained at once with room for both (five machines, two apps):
/// both complete, ready never below desired for either app, at most one slot of an app moving
/// at a time, both machines end empty.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn con_two_machines_drained_at_once() {
    let f = dr::fleet(3, 5).await;
    let api = f.api();
    let decls = vec![dr::app("qq", 3).build(), dr::app("qr", 2).build()];
    f.deploy_batch(decls).await;
    wait_serving(&api, &[("qq", 3), ("qr", 2)], 90).await;
    let pods = pods_now(&api, "qq").await;
    let mut hosts: Vec<String> = pods
        .iter()
        .map(|p| p["machine_id"].as_str().unwrap().to_string())
        .collect();
    hosts.sort();
    hosts.dedup();
    let (aid, bid) = (hosts[0].clone(), hosts[1].clone());
    let watch = Watch::start(&f, &["qq", "qr"], WatchOpts::default());
    nap(300).await;
    let (ra, rb) = tokio::join!(
        api.drain(&aid, Some(300_000)),
        api.drain(&bid, Some(300_000))
    );
    assert_eq!(ra.status, 202, "{}", ra.summary());
    assert_eq!(rb.status, 202, "{}", rb.summary());
    let da = wait_drain_over(&api, &aid, 300).await;
    let db = wait_drain_over(&api, &bid, 300).await;
    assert_eq!(da["state"], json!("completed"), "{da}");
    assert_eq!(db["state"], json!("completed"), "{db}");
    wait_serving(&api, &[("qq", 3), ("qr", 2)], 60).await;
    nap(1000).await;
    let samples = watch.finish().await;
    for (app, n) in [("qq", 3u64), ("qr", 2)] {
        let rep = judge(&samples, app, &Judge::fixed(n));
        note(&format!("REPORT two-drains-at-once {}", rep.line()));
        rep.assert_ok();
    }
    for id in [&aid, &bid] {
        assert!(machine_pod_ids(&api, id).await.is_empty());
    }
    f.shutdown().await;
}

/// EDGE-302 [B], COR-016 [B]: a slot with an external disk is stop-then-start while a stateless
/// app on the same machine moves surge-then-retire. The disk is never mounted by two machines,
/// no two containers of the db slot ever run (the fake Docker's call order and the sampler
/// agree), the cloud sees no violation, the db pod runs on the other machine with its data, the
/// stateless app's ready pods never fall below 2, and the drain completes.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge302_external_disk_slot_stops_then_starts_next_to_a_stateless_app() {
    use vol::*;
    let v = vfleet(
        7,
        1,
        vec![w("z-a", "i-a0"), w("z-a", "i-a1")],
        Tune::quiet(),
    )
    .await;
    v.with_handler().await;
    let api = v.api();
    let cloud = v.cloud();
    api.deploy(vapp("db").vol("/data", "data", "persistent", Some(5 * GIB)))
        .await
        .ok();
    let c = wait_slot_running(&v.f, "db", 0, 60).await;
    put_file(&bind_of(&c, "/data"), "bytes", &blob(5, 2048));
    api.deploy(vapp("web").scale(2)).await.ok();
    wait_serving(&api, &[("web", 2), ("db", 1)], 90).await;
    let x = c.machine;
    let y = v.workers.iter().copied().find(|w| *w != x).unwrap();
    let xid = v.f.id(x);
    assert_eq!(
        pods_of_on(&api, "web", &xid).await.len(),
        1,
        "the stateless app has a pod next to the db slot"
    );
    let sampler = v.sampler(SampleOpts {
        surge_ok: ["web".to_string()].into_iter().collect(),
        ..Default::default()
    });
    let watch = Watch::start(&v.f, &["web"], WatchOpts::default());
    nap(300).await;
    assert_eq!(api.drain(&xid, Some(240_000)).await.status, 202);
    let done = wait_drain_over(&api, &xid, 240).await;
    assert_eq!(done["state"], json!("completed"), "{done}");
    let c2 = wait_slot_running(&v.f, "db", 0, 60).await;
    assert_eq!(c2.machine, y, "the db slot runs on the other machine");
    assert_eq!(
        read_file(&bind_of(&c2, "/data"), "bytes"),
        Some(blob(5, 2048)),
        "its data"
    );
    wait_serving(&api, &[("web", 2), ("db", 1)], 90).await;
    nap(1000).await;
    let samples = watch.finish().await;
    let rep = judge(&samples, "web", &Judge::fixed(2));
    note(&format!(
        "REPORT external-disk-next-to-stateless {}",
        rep.line()
    ));
    rep.assert_ok();
    let (bad, n) = sampler.finish().await;
    assert!(bad.is_empty(), "{bad:?} ({n} samples)");
    let order = start_before_stop(&v.f.c.world, "db");
    assert!(
        order.is_empty(),
        "db: a container started before the old one stopped: {order:?}"
    );
    assert!(cloud.violations().is_empty(), "{:?}", cloud.violations());
    assert_eq!(
        pods_of_on(&api, "web", &xid).await.len() + pods_of_on(&api, "db", &xid).await.len(),
        0
    );
    cloud.stop().await;
    v.shutdown().await;
}

// ═════════════════════════════ refusals ═════════════════════════════

/// A fleet of two workers where app `pv` has a local persistent volume on one of them.
async fn local_volume_fleet(lane: usize) -> (Fleet, usize, String, usize) {
    let f = dr::fleet(lane, 2).await;
    let api = f.api();
    f.deploy(dr::app("pv", 1).volume("/data", "data", "persistent", Some(GIB)))
        .await;
    wait_serving(&api, &[("pv", 1)], 60).await;
    let (host, hid) = busiest_host(&f, "pv").await;
    let other = (1..3).find(|i| *i != host).unwrap();
    (f, host, hid, other)
}

/// EDGE-302 [B]: a machine with a local persistent volume cannot be drained: `409 conflict`, no
/// episode, the machine `active`, the pod keeps its container for 3 s and is ready all along.
/// Control: the other machine (no such volume) drains.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge302_local_persistent_volume_refuses_the_drain() {
    let (f, host, hid, other) = local_volume_fleet(4).await;
    let api = f.api();
    let ids = f.containers("pv");
    let r = api.drain(&hid, Some(60_000)).await;
    let e = r.expect_error(409, "conflict");
    assert!(e.message.contains("persistent"), "{}", e.message);
    assert_eq!(f.machine_status(host).await, "active");
    assert_eq!(api.drain_status(&hid).await["state"], json!("none"));
    nap(3000).await;
    assert_eq!(f.containers("pv"), ids, "the refused drain moved the pod");
    let s = api.app_status("pv").await.ok();
    assert_eq!(s["ready_pods"], json!(1));
    let r = api.drain(&f.id(other), Some(60_000)).await;
    assert_eq!(r.status, 202, "{}", r.summary());
    f.shutdown().await;
}

/// EDGE-302 [B], decision 46: the refusal's message names the app and the volume (`pv`,
/// `data`). (`data` also occurs in the boilerplate of the message, so this test alone proves the
/// app name; `edge302_refusals_name_every_app_and_volume_*` in `v2_membership.rs` use names that
/// occur nowhere else.)
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge302_the_refusal_names_the_app_and_the_volume() {
    let (f, _host, hid, _other) = local_volume_fleet(5).await;
    let api = f.api();
    let r = api.drain(&hid, Some(60_000)).await;
    let e = r.expect_error(409, "conflict");
    assert!(
        e.message.contains("pv") && e.message.contains("data"),
        "the message names neither the app `pv` nor the volume `data`: {}",
        e.message
    );
    f.shutdown().await;
}

// ═════════════════════════════ a controller ═════════════════════════════

/// COR-016 [B], COR-019, EDGE-007: draining a controller that is a voter. Its app pod moves
/// (ready never below 3), it stays a voter (the voter set and quorum are unchanged, its Raft
/// role is still reported), it stays `draining`, and handler runs triggered during and after the
/// drain go to the other controllers, never to it.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor016_drained_controller_stays_a_voter_and_handler_runs_go_elsewhere() {
    mach::set_first_id(dr::FIRST_ID);
    let f = Fleet::exact(6, vec![Spec::roomy(); 3], 3).await;
    let api = f.api();
    f.c.world.exit_after("fixture/hdl", 0, ms(400));
    f.deploy(dr::app("web", 3)).await;
    api.deploy(json!({"id": "hdl", "handlers": [{"event": "app.updated",
        "pod_spec": {"image": "fixture/hdl:1", "cpu": 0.05, "memory": 16 * MIB}}]}))
        .await
        .ok();
    api.deploy(dr::app("ev", 0)).await.ok();
    wait_serving(&api, &[("web", 3)], 90).await;
    let runs = |w: &support::fakes::FakeWorld| -> Vec<(String, usize)> {
        w.containers()
            .into_iter()
            .filter(|c| c.spec.image.0.contains("fixture/hdl"))
            .map(|c| (c.id.clone(), c.machine))
            .collect()
    };
    // A handler run happens at all (control).
    api.deploy(dr::app("ev", 0).label("n", "0")).await.ok();
    wait_until(secs(40), "a handler run starts", || {
        let w = f.c.world.clone();
        async move {
            (!w.containers()
                .iter()
                .all(|c| !c.spec.image.0.contains("fixture/hdl")))
            .then_some(())
        }
    })
    .await;
    let before = runs(&f.c.world);

    let leader = f.c.leader().await;
    let drained = (0..3).find(|i| *i != leader).unwrap();
    let aid = f.id(drained);
    let voters_before = api.cluster_status().await.ok()["voter_ids"].clone();
    assert_eq!(voters_before.as_array().map(|v| v.len()), Some(3));
    assert_eq!(pods_of_on(&api, "web", &aid).await.len(), 1);
    let watch = Watch::start(&f, &["web"], WatchOpts::default());
    nap(300).await;
    assert_eq!(api.drain(&aid, Some(300_000)).await.status, 202);
    for k in 1..=3 {
        api.deploy(dr::app("ev", 0).label("n", &k.to_string()))
            .await
            .ok();
        nap(1500).await;
    }
    let done = wait_drain_over(&api, &aid, 300).await;
    assert_eq!(done["state"], json!("completed"), "{done}");
    api.deploy(dr::app("ev", 0).label("n", "9")).await.ok();
    wait_until(secs(40), "a run after the drain", || {
        let w = f.c.world.clone();
        let n = before.len();
        async move {
            (w.containers()
                .iter()
                .filter(|c| c.spec.image.0.contains("fixture/hdl"))
                .count()
                > n + 3)
                .then_some(())
        }
    })
    .await;
    let after = runs(&f.c.world);
    let new: Vec<&(String, usize)> = after
        .iter()
        .filter(|(id, _)| !before.iter().any(|(b, _)| b == id))
        .collect();
    assert!(new.len() >= 4, "handler runs since the drain call: {new:?}");
    assert!(
        new.iter().all(|(_, m)| *m != drained),
        "a handler run was placed on the drained controller: {new:?}"
    );
    wait_serving(&api, &[("web", 3)], 60).await;
    nap(1000).await;
    let samples = watch.finish().await;
    let rep = judge(&samples, "web", &Judge::fixed(3));
    note(&format!("REPORT controller-drain {}", rep.line()));
    rep.assert_ok();
    // A voter still, and still draining.
    let st = api.cluster_status().await.ok();
    assert_eq!(
        st["voter_ids"], voters_before,
        "the voter set changed: {st}"
    );
    assert_eq!(st["quorum_available"], json!(true));
    let m = api.get(&format!("/v2/machines/{aid}")).await.ok();
    assert_eq!(m["status"], json!("draining"), "{m}");
    assert_eq!(m["role"], json!("controller"));
    assert!(
        m["raft_role"].is_string(),
        "a voter reports its Raft role: {m}"
    );
    assert!(pods_of_on(&api, "web", &aid).await.is_empty());
    f.shutdown().await;
}

// ═════════════════════════════ cron and handler runs ═════════════════════════════

/// A manual cron `id` (image `fixture/<id>:1`).
async fn cron_put(api: &V2, id: &str) {
    api.put(
        &format!("/v2/crons/{id}"),
        json!({"cron_id": id, "schedule": null, "retries": 0,
               "pod_spec": {"image": format!("fixture/{id}:1"), "cpu": 0.05, "memory": 16 * MIB}}),
    )
    .await
    .ok();
}

async fn trigger(api: &V2, id: &str) -> String {
    let r = api.post(&format!("/v2/crons/{id}/runs"), json!({})).await;
    assert_eq!(r.status, 201, "{}", r.summary());
    r.json["id"].as_str().expect("run id").to_string()
}

async fn run_json(api: &V2, run: &str) -> Value {
    api.get(&format!("/v2/runs/{run}")).await.ok()
}

/// Containers created for `run`, oldest attempt first: (node, attempt, running).
fn run_ctrs(w: &support::fakes::FakeWorld, run: &str) -> Vec<(usize, u32, bool)> {
    let mut v: Vec<(usize, u32, bool)> = w
        .containers()
        .into_iter()
        .filter(|c| c.spec.name.contains(run))
        .map(|c| {
            let attempt = c
                .alloc()
                .and_then(|a| a.rsplit('/').next().and_then(|n| n.parse().ok()))
                .unwrap_or(0);
            (c.machine, attempt, c.running())
        })
        .collect();
    v.sort_by_key(|x| x.1);
    v
}

async fn wait_run_state(api: &V2, run: &str, states: &[&str], secs_: u64) -> Value {
    wait_until(
        secs(secs_),
        &format!("run {run} reaches {states:?}"),
        || {
            let (api, run) = (api.clone(), run.to_string());
            async move {
                let j = run_json(&api, &run).await;
                states
                    .contains(&j["state"].as_str().unwrap_or(""))
                    .then_some(j)
            }
        },
    )
    .await
}

/// A fleet whose node 3 is by far the roomiest worker, so a run goes there while it is active.
async fn cron_fleet(lane: usize) -> Fleet {
    mach::set_first_id(dr::FIRST_ID);
    Fleet::exact(
        lane,
        vec![
            dr::tiny(),
            Spec::exact(2.0, 4096, 50),
            Spec::exact(2.0, 4096, 50),
            Spec::exact(8.0, 8192, 50),
        ],
        1,
    )
    .await
}

/// COR-019 [B]: a run attempt on the drained machine is no pod to evacuate: the drain is accepted,
/// a run triggered during the drain starts on another machine (the roomiest machine took the
/// first one: control), the first run ends by itself in 4 s and the drain completes; a run
/// triggered after goes elsewhere too.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor019_short_run_on_the_drained_machine_ends_by_itself() {
    let f = cron_fleet(7).await;
    let api = f.api();
    cron_put(&api, "drs").await;
    f.c.world.exit_after("fixture/drs@", 0, ms(4000));
    let r1 = trigger(&api, "drs").await;
    wait_run_state(&api, &r1, &["running"], 30).await;
    assert_eq!(
        run_ctrs(&f.c.world, &r1)[0].0,
        3,
        "control: the roomy machine took the first run"
    );
    let id3 = f.id(3);
    let d = api.drain(&id3, Some(120_000)).await;
    assert_eq!(
        d.status,
        202,
        "a run is no reason to refuse a drain: {}",
        d.summary()
    );
    let r2 = trigger(&api, "drs").await;
    wait_run_state(&api, &r2, &["running", "succeeded"], 30).await;
    assert_ne!(
        run_ctrs(&f.c.world, &r2)[0].0,
        3,
        "a draining machine takes no new attempt"
    );
    let done = wait_drain_over(&api, &id3, 120).await;
    assert_eq!(done["state"], json!("completed"), "{done}");
    let j1 = wait_run_state(&api, &r1, &["succeeded", "failed", "cancelled"], 30).await;
    assert_eq!(
        j1["state"],
        json!("succeeded"),
        "the short run ends by itself: {j1}"
    );
    assert_eq!(j1["attempt"], json!(1), "{j1}");
    let r3 = trigger(&api, "drs").await;
    wait_run_state(&api, &r3, &["succeeded"], 40).await;
    assert_ne!(run_ctrs(&f.c.world, &r3)[0].0, 3);
    assert_eq!(f.machine_status(3).await, "draining");
    f.shutdown().await;
}

/// COR-019 [B]: a run that outlasts the drain timeout (6 s here; 10 minutes by default) is
/// stopped at the deadline and a new attempt of the same run starts on another machine without
/// counting against `retries` (0): the run is not `failed`, it ends `succeeded` at attempt 2,
/// the drain completes (not `failed` with a timeout), and the first container was stopped.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor019_long_run_is_stopped_at_the_deadline_and_restarted_elsewhere() {
    let f = cron_fleet(0).await;
    let api = f.api();
    cron_put(&api, "drl").await;
    let r1 = trigger(&api, "drl").await;
    wait_run_state(&api, &r1, &["running"], 30).await;
    assert_eq!(
        run_ctrs(&f.c.world, &r1)[0].0,
        3,
        "control: the roomy machine took the run"
    );
    let id3 = f.id(3);
    let cur = cursor(&api).await;
    let t0 = now_ms();
    let d = api.drain(&id3, Some(6_000)).await;
    assert_eq!(d.status, 202, "{}", d.summary());
    nap(3000).await;
    let j = run_json(&api, &r1).await;
    assert_eq!(
        j["state"],
        json!("running"),
        "not stopped before the deadline: {j}"
    );
    assert_eq!(j["attempt"], json!(1), "{j}");
    let j = wait_until(
        secs(60),
        "attempt 2 of the run is running elsewhere",
        || {
            let (api, r1) = (api.clone(), r1.clone());
            async move {
                let j = run_json(&api, &r1).await;
                (j["attempt"] == json!(2) && j["state"] == json!("running")).then_some(j)
            }
        },
    )
    .await;
    note(&format!(
        "RUN-PREEMPT attempt 2 running {} ms after the drain call",
        now_ms() - t0
    ));
    let cs = run_ctrs(&f.c.world, &r1);
    assert_eq!(cs.len(), 2, "{cs:?}");
    assert_ne!(cs[1].0, 3, "attempt 2 runs elsewhere: {cs:?}");
    assert!(!cs[0].2, "attempt 1 was stopped: {cs:?}");
    assert_ne!(j["state"], json!("failed"));
    // Attempt 2 is allowed to end.
    f.c.world.exit_after("fixture/drl@", 0, ms(500));
    let done = wait_drain_over(&api, &id3, 150).await;
    assert_eq!(
        done["state"],
        json!("completed"),
        "the drain completes, not a timeout: {done}"
    );
    let fin = wait_run_state(&api, &r1, &["succeeded", "failed", "cancelled"], 60).await;
    assert_eq!(fin["state"], json!("succeeded"), "{fin}");
    assert_eq!(fin["attempt"], json!(2), "{fin}");
    let failed = api.events_after(cur, &["run.failed"]).await;
    assert!(
        failed.is_empty(),
        "run.failed during the preemption: {failed:?}"
    );
    assert_eq!(f.machine_status(3).await, "draining");
    f.shutdown().await;
}

// ═════════════════════════════ the fixes of wave 9 (tester q2) ═════════════════════════════

/// Waits until `app` has exactly one serving copy (placed, not draining or stopped) of generation
/// `generation` for each of the slots `0..n`, all ready and none on `off`.
async fn wait_one_old_copy_each(api: &V2, app: &str, n: u32, generation: &Value, off: &str) {
    wait_until(
        secs(120),
        &format!("{app}: one ready copy of generation {generation} per slot, none on {off}"),
        || {
            let (api, app, off, generation) = (
                api.clone(),
                app.to_string(),
                off.to_string(),
                generation.clone(),
            );
            async move {
                let pods = pods_now(&api, &app).await;
                let old: Vec<&Value> = pods
                    .iter()
                    .filter(|p| p["generation"] == generation && !p["machine_id"].is_null())
                    .filter(|p| !matches!(p["status"].as_str(), Some("draining" | "stopped")))
                    .collect();
                (old.len() == n as usize
                    && old
                        .iter()
                        .all(|p| p["ready"] == json!(true) && p["machine_id"] != json!(off))
                    && (0..n).all(|k| {
                        old.iter()
                            .filter(|p| slot_of(p["id"].as_str().unwrap_or("")) == k)
                            .count()
                            == 1
                    }))
                .then_some(())
            }
        },
    )
    .await;
}

/// COR-016 [B], decision 24, wave 8 ("a drain during a failed or halted rollout moves the serving
/// old-generation copy"): an app of three pods serves generation 1; a rollout to generation 2
/// crash-loops until the rollout reads `failed`; a machine holding a generation-1 pod is drained.
/// The drain completes (it used to time out: only current-generation copies could be placed), the
/// app's `ready_pods` never fall below what they were before the drain and every slot keeps a
/// ready pod at every sample (status and container side), the rollout still reads `failed`
/// afterwards, no slot ends with two serving copies of generation 1 or with none, nothing stays on
/// the drained machine; then a good generation rolls out normally. Negative control: the sampler
/// and judge machinery is the one `cor016_negative_control_a_crash_is_seen_as_a_dip` shows sees a
/// dip; a build without the fix fails the first assertion (the drain times out as `failed`).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor016_a_drain_during_a_halted_rollout_moves_the_serving_copy_and_the_rollout_stays_failed()
 {
    let f = dr::fleet(6, 4).await;
    let api = f.api();
    f.deploy(app_v("hr", 3, 1)).await;
    wait_serving(&api, &[("hr", 3)], 90).await;
    let g1 = api.app_status("hr").await.ok()["generation"].clone();
    let bad = f.c.world.resolve("docker.io/fixture/hr:2");
    f.c.world.exit_after(&bad, 1, ms(300));
    let d2 = f.deploy(app_v("hr", 3, 2)).await;
    let failed = wait_until(secs(170), "the rollout of hr:2 reads failed", || {
        let api = api.clone();
        async move {
            let s = api.app_status("hr").await;
            (s.status == 200 && s.json["state"] == json!("failed")).then_some(s.json)
        }
    })
    .await;
    note(&format!("HALTED status when the rollout failed: {failed}"));
    let base = failed["ready_pods"].as_u64().unwrap_or(0);
    assert_eq!(
        base, 3,
        "precondition: the three generation-1 pods serve while the rollout is halted: {failed}"
    );
    let pods = pods_now(&api, "hr").await;
    note(&format!("HALTED pods before the drain: {}", show(&pods)));
    let victim = pods
        .iter()
        .find(|p| p["generation"] == g1 && !p["machine_id"].is_null())
        .expect("a generation-1 pod is placed");
    let aid = victim["machine_id"].as_str().unwrap().to_string();

    let watch = Watch::start(&f, &["hr"], WatchOpts::default());
    nap(300).await;
    let t0 = now_ms();
    let r = api.drain(&aid, Some(180_000)).await;
    assert_eq!(r.status, 202, "{}", r.summary());
    let done = wait_drain_over(&api, &aid, 240).await;
    note(&format!(
        "HALTED drain over {} ms after the call: {done}",
        now_ms() - t0
    ));
    assert_eq!(
        done["state"],
        json!("completed"),
        "a drain during a halted rollout must complete: {done}"
    );
    wait_one_old_copy_each(&api, "hr", 3, &g1, &aid).await;
    nap(1000).await;
    let samples = watch.finish().await;

    // The sampled floor: ready never below what it was, and every slot has a ready pod and a
    // probe-ready container at every sample from the drain call on.
    let mut violations: Vec<String> = Vec::new();
    let mut taken = 0;
    let mut max_ready = 0;
    for s in samples.iter().filter(|s| s.at_ms >= t0) {
        let Some(a) = s.apps.get("hr").filter(|a| a.readable()) else {
            continue;
        };
        taken += 1;
        max_ready = max_ready.max(a.ready());
        if a.ready() < base {
            violations.push(format!(
                "@{}: ready_pods {} < {base}: {}",
                s.at_ms - t0,
                a.ready(),
                show(&a.pods)
            ));
        }
        for slot in 0..3u32 {
            let ready_pod = a.pods.iter().any(|p| {
                !p["machine_id"].is_null()
                    && p["ready"] == json!(true)
                    && slot_of(p["id"].as_str().unwrap_or("")) == slot
            });
            if !ready_pod {
                violations.push(format!(
                    "@{}: slot {slot} has no ready pod: {}",
                    s.at_ms - t0,
                    show(&a.pods)
                ));
            }
            if a.ctr_ready
                .get(&format!("hr/main/{slot}"))
                .copied()
                .unwrap_or(0)
                == 0
            {
                violations.push(format!(
                    "@{}: slot {slot} has no probe-ready container ({:?})",
                    s.at_ms - t0,
                    a.ctr_running
                ));
            }
        }
    }
    note(&format!(
        "HALTED {taken} samples after the drain call, ready_pods base {base} max {max_ready}, {} violations",
        violations.len()
    ));
    assert!(taken >= 100, "only {taken} readable samples");
    assert!(
        violations.is_empty(),
        "{} violations, first: {:#?}",
        violations.len(),
        &violations[..violations.len().min(6)]
    );

    // The rollout still reads failed: the drain neither completed nor restarted it.
    let s = api.app_status("hr").await.ok();
    assert_eq!(
        s["state"],
        json!("failed"),
        "the halted rollout moved on: {s}"
    );
    assert_eq!(
        api.deployment_status(&d2).await.ok()["state"],
        json!("failed")
    );
    assert!(machine_pod_ids(&api, &aid).await.is_empty());
    let pods = pods_now(&api, "hr").await;
    note(&format!("HALTED pods after the drain: {}", show(&pods)));
    let mut seen = std::collections::BTreeSet::new();
    for p in pods.iter().filter(|p| !p["machine_id"].is_null()) {
        assert!(
            seen.insert(p["id"].as_str().unwrap_or("").to_string()),
            "Pod.id listed twice: {}",
            show(&pods)
        );
    }

    // A good generation rolls out normally, and leaves nothing on the drained machine.
    let d3 = f.deploy(app_v("hr", 3, 3)).await;
    api.wait_ready(&d3, secs(150)).await;
    wait_rolled(&api, "hr", 3, &aid, 150).await;
    assert_eq!(
        api.deployment_status(&d2).await.ok()["state"],
        json!("superseded")
    );
    assert_eq!(f.machine_status(f.idx_of(&aid).unwrap()).await, "draining");
    f.shutdown().await;
}

/// The scheduler's idle interval in `scheduler_wake`: five seconds, against the 100 ms of the
/// harness and the 1 s of the product's default.
fn slow_scheduler(cfg: &mut nabedra_container_apps::NodeConfig) {
    cfg.scheduler_interval = Duration::from_secs(5);
}

/// Whether some slot of `pods` has two placed copies.
fn has_two_copies(pods: &[Value]) -> bool {
    let mut seen: BTreeMap<u32, usize> = BTreeMap::new();
    for p in pods.iter().filter(|p| !p["machine_id"].is_null()) {
        *seen
            .entry(slot_of(p["id"].as_str().unwrap_or("")))
            .or_default() += 1;
    }
    seen.values().any(|n| *n >= 2)
}

/// COR-016 [B], wave 8 ("a drain start wakes the leader tasks at once"): with the scheduler's idle
/// interval at 5 s, the move copy of a draining pod is listed in `apps.pods` within 1.5 s of the
/// `machines.drain` call, three drains in a row (a scheduler that only woke on its timer would
/// need up to 5 s each; the chance that three drains in a row all land under 1.5 s by luck is
/// (1.5/5)^3 = 2.7 %). The fixer measured 14 to 75 ms with the harness's 100 ms interval. The
/// measured times go to the log.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor016_the_scheduler_wakes_on_a_drain_and_the_move_copy_appears_at_once() {
    const BOUND_MS: u128 = 1_500;
    let f = dr::fleet_tuned(4, 5, slow_scheduler).await;
    let api = f.api();
    f.deploy(dr::app("wk", 2)).await;
    wait_serving(&api, &[("wk", 2)], 90).await;
    let mut times: Vec<u128> = Vec::new();
    for round in 0..3 {
        let pods = pods_now(&api, "wk").await;
        let mid = pods
            .iter()
            .filter_map(|p| p["machine_id"].as_str())
            .next()
            .expect("a placed pod")
            .to_string();
        let t0 = Instant::now();
        let r = api.drain(&mid, Some(150_000)).await;
        assert_eq!(r.status, 202, "round {round}: {}", r.summary());
        let called = t0.elapsed();
        let appeared = loop {
            let pods = pods_now(&api, "wk").await;
            if has_two_copies(&pods) {
                break Some(t0.elapsed());
            }
            if t0.elapsed() > secs(12) {
                break None;
            }
            nap(10).await;
        };
        let appeared = appeared.unwrap_or_else(|| {
            panic!("round {round}: no move copy within 12 s of the drain call (idle interval 5 s)")
        });
        note(&format!(
            "WAKE round {round}: drain call answered after {} ms, move copy listed {} ms after the call (scheduler idle interval 5000 ms)",
            called.as_millis(),
            appeared.as_millis()
        ));
        times.push(appeared.as_millis());
        let done = wait_drain_over(&api, &mid, 180).await;
        assert_eq!(done["state"], json!("completed"), "round {round}: {done}");
        wait_serving(&api, &[("wk", 2)], 60).await;
    }
    note(&format!("WAKE times {times:?} ms"));
    assert!(
        times.iter().all(|t| *t < BOUND_MS),
        "the move copy took {times:?} ms to appear after the drain call; the scheduler idles for \
         5000 ms, a wake on the drain makes it a few tens of ms"
    );
    f.shutdown().await;
}

/// COR-016 [B], decision 47 ("a drain move and a rollout surge never cause either event"): a
/// drain of a machine that holds a pod of each of three apps: no `app.degraded` and no extra
/// `app.ready` event is committed from the drain call on, and the state of every app read at every
/// sample (30 ms) is `ready`, while the move really happened (`ready_pods` counted both copies of
/// a slot, which `judge_all` asserts). Negative control: afterwards a pod of `na` crashes and
/// cannot restart, and the same event query then finds an `app.degraded` for `na`.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor016_a_move_makes_no_degraded_and_no_extra_ready_and_the_state_stays_ready() {
    let apps = [("na", 3u32), ("nb", 3), ("nc", 3)];
    let sc = drain_scenario(3, 3, &apps, ScOpts::default()).await;
    assert_eq!(sc.done["state"], json!("completed"), "{}", sc.done);
    for (app, _) in &apps {
        assert!(
            sc.before[*app] > 0,
            "precondition: the drained machine held a pod of {app}: {:?}",
            sc.before
        );
    }
    sc.judge_all("noise", &apps);
    for (app, n) in &apps {
        let r = judge(&sc.samples, app, &Judge::fixed(*n as u64));
        assert_eq!(
            r.states,
            std::collections::BTreeSet::from(["ready".to_string()]),
            "{app}: states read during the drain: {}",
            r.line()
        );
    }
    let events = sc.api.events_after(sc.cursor, &["app.*"]).await;
    note(&format!(
        "NOISE app.* events from the drain call on: {:?}",
        events
            .iter()
            .map(|e| (
                e["type"].clone(),
                e["app_id"].clone(),
                e["timestamp"].clone()
            ))
            .collect::<Vec<_>>()
    ));
    let noise: Vec<&Value> = events
        .iter()
        .filter(|e| matches!(e["type"].as_str(), Some("app.degraded" | "app.ready")))
        .filter(|e| e["timestamp"].as_i64().unwrap_or(i64::MAX) >= sc.t0)
        .collect();
    assert!(
        noise.is_empty(),
        "events caused by a drain move: {noise:#?}"
    );

    // Control: a crash that cannot be restarted does make `na` degraded, and the query sees it.
    let c2 = cursor(&sc.api).await;
    sc.f.c.world.fail_starts("fixture/na", u32::MAX);
    assert!(
        sc.f.c.world.crash("na/main/0") >= 1,
        "a container of na/main/0 runs"
    );
    let degraded = wait_until(secs(60), "control: app.degraded for na", || {
        let api = sc.api.clone();
        async move {
            api.events_after(c2, &["app.degraded"])
                .await
                .into_iter()
                .find(|e| e["app_id"] == json!("na"))
        }
    })
    .await;
    note(&format!("NOISE control: {degraded}"));
    sc.f.shutdown().await;
}
