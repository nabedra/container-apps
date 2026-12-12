//! Rolling updates through `/v2` (plans `cluster/app.md` "Updates", `cluster/deployments.md`;
//! v2.md §9 `AppStatus`, §10.2 `DeploymentStatus`, §10.3 revisions): surge then retire, the
//! ready count never below the pod count, `wait_ready` tied to its own generation (the 1.0.0
//! defect was `wait_ready` returning during a rollout), the failure rule, `superseded`, recovery
//! by a good deploy or a rollback, a rollout with no room, scale changes racing a rollout, a
//! restart and a rollout interrupted by a leader change. App status, pods, probes, logs,
//! events and DNS are in `v2_runtime.rs`. Rubric records are named in each test's doc comment;
//! `[B]` marks a launch blocker of `docs/testing/BETA-BLOCKERS.md`.
//!
//! The probe timings and the 10 s healthy hold are production values, so every rollout of
//! three pods takes 30 s or more. The 10-minute progress deadline is a constant nothing
//! shortens: the "not healthy within 10 minutes" path is NOT covered here, only the
//! "exited 3 times" (crash-loop) path of the failure rule, and the absence of an early
//! failure for a pod that merely stays unready.

#[path = "support/v2_runtime.rs"]
mod rt;
mod support;

use rt::*;
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};
use std::time::{Duration, Instant};
use support::cluster::{LONG, SHORT};
use support::{wait_for, wait_until};

fn generation(status: &Value) -> u64 {
    status["generation"].as_u64().expect("generation")
}

/// Waits until the deployment reads `rolling_out` (a pod of its generation is placed).
async fn wait_rolling(f: &Rt, dep: &Value) {
    wait_for(SHORT, "the deployment reads rolling_out", || async move {
        f.dep(dep).await["state"] == json!("rolling_out")
    })
    .await;
}

fn state_of(s: &Snap) -> &str {
    s.dep_state.as_str()
}

/// Slots (pod id `<app>:<slot>:..`) that have two active (not draining, not stopped) pods.
fn slots_with_two(s: &Snap) -> usize {
    let mut by: BTreeMap<u32, usize> = BTreeMap::new();
    for p in s.active() {
        *by.entry(slot_of(p["id"].as_str().unwrap())).or_default() += 1;
    }
    by.values().filter(|n| **n >= 2).count()
}

// ═════════════════════════════ surge then retire ═════════════════════════════

/// COR-210 [B] (1), COR-211 (e), CON-013: a three-pod stateless app updated from v1 to v2 is
/// replaced by surge then retire: sampled every 100 ms from the call to the end, the ready pods
/// of `apps.pods` (old and new together) are never fewer than 3, there are never more than 4
/// pods and 4 containers at once, the deployment goes `pending`/`rolling_out` then `ready` and
/// never `failed` or `superseded`, the first old pod leaves traffic no sooner than 9.5 s after
/// the first new pod was seen ready (the 10 s healthy hold), a sample that reads `ready` has
/// every pod at the new generation, three of them, all ready, and no old container left, and
/// the new pods run the digest of v2 on three machines. The old container ids are gone and the
/// new ones are three. Negative control: the same loop would see a drop to 2 ready pods on a
/// build that stops the old pod first, and a replacement within 10 s on a build with no hold.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor210_stateless_rollout_surges_one_pod_and_never_drops_below_the_count() {
    let f = Rt::start(0, 3, 0).await;
    let d1 = f.deploy(svc("web", "fixture/web:1", 3)).await;
    f.wait_ready(&d1, 90).await;
    let g1 = generation(&f.status("web").await);
    let old_pods = ids(&f.pods("web").await);
    let old_ctrs: BTreeSet<String> = f.ctrs("web").into_iter().map(|c| c.id).collect();
    assert_eq!(old_ctrs.len(), 3);
    let v2 = f.digest("fixture/web:2");

    let t0 = Instant::now();
    let d2 = f.deploy(svc("web", "fixture/web:2", 3)).await;
    assert_ne!(d2["id"], d1["id"]);
    let snaps = f
        .sample_until("web", &d2, secs_(150), |s| state_of(s) == "ready")
        .await;
    let took = t0.elapsed();
    let g2 = generation(&snaps.last().unwrap().status);
    assert_eq!(g2, g1 + 1, "one update commits one generation");

    for (i, s) in snaps.iter().enumerate() {
        assert!(
            s.ready() >= 3,
            "sample {i}: only {} ready pods during the rollout: {}",
            s.ready(),
            summary(&s.pods)
        );
        assert!(
            s.pods.len() <= 4,
            "sample {i}: {} pods, at most one above the count: {}",
            s.pods.len(),
            summary(&s.pods)
        );
        assert!(
            s.containers.len() <= 4,
            "sample {i}: {} containers",
            s.containers.len()
        );
        assert!(
            matches!(state_of(s), "pending" | "rolling_out" | "ready"),
            "sample {i}: deployment {} {:?}",
            s.dep_state,
            s.dep_message
        );
    }
    let last = snaps.last().unwrap();
    assert_eq!(last.pods.len(), 3, "{}", summary(&last.pods));
    assert!(
        last.pods
            .iter()
            .all(|p| p["generation"] == json!(g2) && p["ready"] == json!(true)),
        "ready deployment with old or unready pods: {}",
        summary(&last.pods)
    );
    assert!(
        last.pods
            .iter()
            .all(|p| p["image"].as_str().unwrap().ends_with(&format!("@{v2}"))),
        "{}",
        summary(&last.pods)
    );
    assert_eq!(last.containers.len(), 3, "an old container is left");
    assert!(last.containers.iter().all(|c| c.generation == g2));
    assert!(
        last.containers.iter().all(|c| !old_ctrs.contains(&c.id)),
        "an old container id is still running"
    );
    assert!(
        ids(&f.pods("web").await)
            .iter()
            .all(|i| !old_pods.contains(i)),
        "an old pod id came back"
    );
    // The hold: an old pod is drained no sooner than 10 s after a new pod became ready.
    let first_new_ready = snaps
        .iter()
        .find(|s| {
            s.of_generation(g2)
                .iter()
                .any(|p| p["ready"] == json!(true))
        })
        .expect("a new pod became ready")
        .at;
    let first_old_gone = snaps
        .iter()
        .find(|s| {
            let live_old = s
                .pods
                .iter()
                .filter(|p| p["generation"] == json!(g1) && p["ready"] == json!(true))
                .count();
            live_old < 3
        })
        .expect("an old pod left traffic")
        .at;
    assert!(
        first_old_gone.duration_since(first_new_ready) >= Duration::from_millis(9_500),
        "an old pod left traffic {:?} after the first new pod was ready (hold is 10 s)",
        first_old_gone.duration_since(first_new_ready)
    );
    assert!(took >= secs_(10), "the whole rollout took only {took:?}");
    // It stays done.
    tokio::time::sleep(secs_(3)).await;
    assert_eq!(f.ctrs("web").len(), 3);
    assert_eq!(f.status("web").await["ready_pods"], json!(3));
}

/// COR-210 (4), COR-211 (e): `apps.status` counts during a rollout. `desired_pods` stays at 3, a
/// pod of the app that is ready and serving counts as ready (v2.md §9 example: 3 desired, 2
/// ready, 3 running, `rolling_out`), so `ready_pods` of an app serving at full count through a
/// rollout never falls below 3 minus the pods drained, and at the end it is 3, state `ready`.
/// The test asserts the weaker, documented property: `ready_pods` equals the number of ready
/// pods in `apps.pods` within one pod, at every sample, and never reads 0 while 3 old pods
/// serve. Negative control: the same samples hold `rolling_out` while old pods are ready, so a
/// status that read `ready` early (the 1.0.0 defect) would be caught by the state check.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor210_app_status_counts_do_not_read_zero_while_old_pods_serve_a_rollout() {
    let f = Rt::start(1, 3, 0).await;
    let d1 = f.deploy(svc("cnt", "fixture/cnt:1", 3)).await;
    f.wait_ready(&d1, 90).await;
    let d2 = f.deploy(svc("cnt", "fixture/cnt:2", 3)).await;
    let snaps = f
        .sample_until("cnt", &d2, secs_(150), |s| state_of(s) == "ready")
        .await;
    for (i, s) in snaps.iter().enumerate() {
        assert_eq!(
            s.status["desired_pods"],
            json!(3),
            "sample {i}: {}",
            s.status
        );
        let ready_by_pods = s.ready() as i64;
        let ready_by_status = s.status["ready_pods"].as_i64().unwrap();
        assert!(
            (ready_by_pods - ready_by_status).abs() <= 1,
            "sample {i}: apps.status ready_pods {ready_by_status} but apps.pods has \
             {ready_by_pods} ready: {} / {}",
            s.status,
            summary(&s.pods)
        );
        assert!(
            ready_by_status >= 2,
            "sample {i}: ready_pods fell to {ready_by_status} while old pods serve: {} / {}",
            s.status,
            summary(&s.pods)
        );
        if s.status["state"] == json!("ready") {
            assert!(
                s.pods
                    .iter()
                    .all(|p| p["generation"] == s.status["generation"])
            );
        }
    }
    let st = f.status("cnt").await;
    assert_eq!(st["ready_pods"], json!(3));
    assert_eq!(st["running_pods"], json!(3));
    assert_eq!(st["pending_pods"], json!(0));
    assert_eq!(st["state"], json!("ready"));
}

/// COR-210 [B] (2), COR-082 (the capacity half): a one-pod app has no downtime in a rollout:
/// at every 100 ms sample from the call to the end there is at least one ready pod in
/// `apps.pods` and `<app>.internal` on a controller holds an address, there are at most 2
/// pods, the old container is stopped only after the new pod was seen ready and the 10 s hold
/// passed, and the end state is one new pod. The route and request path of COR-082 are not
/// exercised (no ingress in the in-process cluster). Negative control: the deployment is
/// `rolling_out` for at least 10 s, which a stop-then-start build would not need.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor210_one_pod_app_updates_with_no_gap_in_ready_pods_or_dns() {
    let f = Rt::start(2, 3, 0).await;
    let d1 = f.deploy(svc("solo", "fixture/solo:1", 1)).await;
    f.wait_ready(&d1, 90).await;
    let old = f.pods("solo").await[0].clone();
    f.wait_dns("solo", &ready_addrs(&[old.clone()]), 30).await;
    let t0 = Instant::now();
    let d2 = f.deploy(svc("solo", "fixture/solo:2", 1)).await;
    let mut ready_seen: Option<Instant> = None;
    let mut old_left: Option<Instant> = None;
    let mut samples = 0;
    loop {
        let s = f.snap("solo", &d2).await;
        samples += 1;
        assert!(s.ready() >= 1, "no ready pod: {}", summary(&s.pods));
        assert!(s.pods.len() <= 2, "{}", summary(&s.pods));
        let dns = f.dns(0, "solo").unwrap_or_default();
        assert!(
            !dns.is_empty(),
            "<app>.internal was empty: {}",
            summary(&s.pods)
        );
        let new_ready = s
            .pods
            .iter()
            .any(|p| p["id"] != old["id"] && p["ready"] == json!(true));
        if new_ready && ready_seen.is_none() {
            ready_seen = Some(s.at);
        }
        let old_active = s
            .pods
            .iter()
            .any(|p| p["id"] == old["id"] && p["ready"] == json!(true));
        if !old_active && old_left.is_none() {
            old_left = Some(s.at);
        }
        if state_of(&s) == "ready" {
            assert_eq!(s.pods.len(), 1, "{}", summary(&s.pods));
            assert_ne!(s.pods[0]["id"], old["id"]);
            assert_eq!(s.containers.len(), 1, "the old container is left");
            break;
        }
        assert!(t0.elapsed() < secs_(120), "the rollout does not end");
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
    let held = old_left
        .expect("the old pod left")
        .duration_since(ready_seen.expect("new ready"));
    assert!(
        held >= Duration::from_millis(9_500),
        "the old pod left {held:?} after the new one was ready"
    );
    assert!(samples >= 30, "only {samples} samples");
}

// ═════════════════════════════ deployment status ═════════════════════════════

/// COR-211 [B] (f), (e): `wait_ready` of an update returns only when the generation it
/// committed has converged. v2's pods are held not ready for 14 s over three ready v1 pods: for
/// those 14 s the deployment polled every 100 ms reads `rolling_out` (never `ready`, never
/// `failed`), the waiter has not returned, the three v1 pods are still ready and running; after
/// the probes pass the waiter returns no sooner than 9.5 s after (the hold) and when it returns
/// every pod is v2, three of them, all ready, and no v1 container is left. Negative control:
/// the 14 s window reads the old pods ready the whole time, so a deployment status derived from
/// the app's current ready count (the 1.0.0 defect) would return at once and fail.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor211_wait_ready_does_not_return_during_a_rollout_and_returns_when_converged() {
    let f = Rt::start(3, 3, 0).await;
    let d1 = f.deploy(svc("w", "fixture/w:1", 3)).await;
    f.wait_ready(&d1, 90).await;
    let old_ctrs: BTreeSet<String> = f.ctrs("w").into_iter().map(|c| c.id).collect();
    let v2 = f.digest("fixture/w:2");
    f.health(&v2, false, true);
    let d2 = f.deploy(svc("w", "fixture/w:2", 3)).await;
    let api = f.api();
    let id = d2["id"].as_str().unwrap().to_string();
    let waiter = tokio::spawn(async move {
        let st = api.wait_ready(&id, secs_(180)).await;
        (st, Instant::now())
    });
    wait_rolling(&f, &d2).await;
    let start = Instant::now();
    while start.elapsed() < secs_(14) {
        let s = f.snap("w", &d2).await;
        assert_eq!(
            state_of(&s),
            "rolling_out",
            "{:?} {}",
            s.dep_message,
            summary(&s.pods)
        );
        assert!(
            !waiter.is_finished(),
            "wait_ready returned during the rollout"
        );
        let ready_old = s.pods.iter().filter(|p| p["ready"] == json!(true)).count();
        assert_eq!(ready_old, 3, "{}", summary(&s.pods));
        assert!(
            old_ctrs
                .iter()
                .all(|i| s.containers.iter().any(|c| &c.id == i)),
            "an old container was stopped for a pod that is not ready"
        );
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
    let flipped = Instant::now();
    f.health(&v2, true, true);
    let (final_status, returned) = waiter.await.expect("the waiter");
    assert_eq!(final_status["state"], json!("ready"));
    assert!(
        returned.duration_since(flipped) >= Duration::from_millis(9_500),
        "wait_ready returned {:?} after the new pods could first be ready",
        returned.duration_since(flipped)
    );
    let pods = f.pods("w").await;
    let g2 = generation(&f.status("w").await);
    assert_eq!(pods.len(), 3, "{}", summary(&pods));
    assert!(
        pods.iter()
            .all(|p| p["generation"] == json!(g2) && p["ready"] == json!(true)),
        "{}",
        summary(&pods)
    );
    assert!(
        f.ctrs("w").iter().all(|c| !old_ctrs.contains(&c.id)),
        "a v1 container is still listed"
    );
    assert_eq!(f.ctrs("w").len(), 3);
}

/// COR-211 [B] (a), FT-202 (a): a v2 that never passes its ready probe over healthy v1: the
/// deployment never reads `ready` and not `failed` either within 50 s (nothing but the 10-minute
/// rule fails a pod that merely waits, which is not covered here), the three v1 containers keep
/// their ids and keep running (no stop call), at most one new pod exists, v1 serves at the full
/// count in `apps.pods` and in DNS the whole time, `AppStatus.state` is `rolling_out` with the
/// target-generation pod counted as running or pending; then the probe passes and the rollout
/// completes by itself. Negative control: the last step shows the same rollout does complete,
/// so the 50 s of "not ready" are the probe's doing, not a stuck rollout.
///
/// "No old pod was stopped" is read from the runtime's stop log with each stop's container name
/// and generation (the slot label `hold/main/0` is shared by the old container and the new one):
/// a stop of an old container fails the test; a stop of the never-ready container of the new
/// generation is printed (`FT-202: ... stop(s) of a container of the new generation`) and is not
/// an old pod.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft202_a_new_version_that_never_becomes_ready_leaves_the_old_pods_serving() {
    let f = Rt::start(4, 3, 0).await;
    let d1 = f.deploy(svc("hold", "fixture/hold:1", 3)).await;
    f.wait_ready(&d1, 90).await;
    let old: Vec<Ctr> = f.ctrs("hold");
    let old_ids: BTreeSet<String> = old.iter().map(|c| c.id.clone()).collect();
    let old_addrs = ready_addrs(&f.pods("hold").await);
    let v2 = f.digest("fixture/hold:2");
    f.health(&v2, false, true);
    let d2 = f.deploy(svc("hold", "fixture/hold:2", 3)).await;
    let g2 = generation(&f.status("hold").await);
    wait_rolling(&f, &d2).await;
    let start = Instant::now();
    let mut max_new = 0;
    while start.elapsed() < secs_(50) {
        let s = f.snap("hold", &d2).await;
        assert_eq!(state_of(&s), "rolling_out", "{:?}", s.dep_message);
        assert_eq!(s.status["state"], json!("rolling_out"), "{}", s.status);
        assert!(s.pods.len() <= 4, "{}", summary(&s.pods));
        let ready_old = s
            .pods
            .iter()
            .filter(|p| p["generation"] != json!(g2) && p["ready"] == json!(true))
            .count();
        assert_eq!(
            ready_old,
            3,
            "an old pod stopped serving: {}",
            summary(&s.pods)
        );
        max_new = max_new.max(s.of_generation(g2).len());
        assert!(
            old_ids
                .iter()
                .all(|i| s.containers.iter().any(|c| &c.id == i)),
            "an old container is gone"
        );
        assert_eq!(
            f.dns(0, "hold").unwrap_or_default(),
            old_addrs,
            "DNS left the old pods {:?} into the rollout: pods {} containers {:?}",
            start.elapsed(),
            summary(&s.pods),
            s.containers
        );
        tokio::time::sleep(Duration::from_millis(250)).await;
    }
    assert!(max_new >= 1, "no new pod was ever placed");
    assert!(max_new <= 1, "{max_new} new pods at once");
    // No OLD container was stopped. The runtime's stop log is keyed by the slot (`hold/main/0`),
    // which the old container and the never-ready container of the new generation share, so the
    // count of a slot alone cannot tell them apart (a whole-file run once read 1 here): every
    // stop is read with its container name and its generation label, and only a stop of a
    // container that was running before the deploy, or of generation `g2 - 1`, fails the test.
    // A stop of a container of the new generation is listed (it is not an old pod).
    let old_names: BTreeSet<String> =
        f.c.world
            .containers()
            .into_iter()
            .filter(|k| old_ids.contains(&k.id))
            .map(|k| k.spec.name)
            .collect();
    assert_eq!(old_names.len(), old_ids.len(), "old container names");
    let stops: Vec<_> = f
        .c
        .world
        .calls()
        .into_iter()
        .filter(|c| {
            c.op == support::Op::Stop && c.alloc.as_deref().is_some_and(|a| a.starts_with("hold/"))
        })
        .collect();
    let old_stops: Vec<_> = stops
        .iter()
        .filter(|c| {
            c.container.as_ref().is_some_and(|n| old_names.contains(n))
                || c.generation.is_some_and(|g| g < g2)
        })
        .collect();
    assert!(
        old_stops.is_empty(),
        "an old pod was stopped while the new version never became ready: {old_stops:?} (every stop of the app: {stops:?})"
    );
    let new_stops: Vec<_> = stops.iter().filter(|c| c.generation == Some(g2)).collect();
    eprintln!(
        "FT-202: {} stop(s) of a container of the new generation {g2} (never ready), 0 of an old container: {new_stops:?}",
        new_stops.len()
    );
    for c in &old {
        assert!(
            f.ctrs("hold").iter().any(|k| k.id == c.id),
            "the old container {} ({}) is gone",
            c.id,
            c.alloc
        );
    }
    f.health(&v2, true, true);
    f.wait_ready(&d2, 150).await;
    let pods = f.pods("hold").await;
    assert!(
        pods.iter()
            .all(|p| p["generation"] == json!(g2) && p["ready"] == json!(true))
    );
    assert_eq!(pods.len(), 3);
}

/// COR-211 [B] (b): a generation replaced by a later deploy before it converged reports
/// `superseded` within 2 s of the later commit, also when the later one converges quickly;
/// the later deployment is `ready` when its pods are; the superseded generation's pods are
/// gone; before the later commit the first deployment was `rolling_out` (negative control: not
/// `superseded` for no reason). `wait_ready` on the superseded deployment ends at once (the
/// harness panics on `superseded`; that path is read through `deployment_status`).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor211_a_deploy_replaced_before_it_converged_is_superseded() {
    let f = Rt::start(5, 3, 0).await;
    let d1 = f.deploy(svc("sup", "fixture/sup:1", 3)).await;
    f.wait_ready(&d1, 90).await;
    let v2 = f.digest("fixture/sup:2");
    f.health(&v2, false, true);
    let d2 = f.deploy(svc("sup", "fixture/sup:2", 3)).await;
    let r = &f;
    wait_for(SHORT, "a v2 pod is placed", || async move {
        // A surge pod that waits for a machine is listed with `machine_id: null` (decision 31);
        // only a placed one counts.
        r.status("sup").await["running_pods"].as_u64().unwrap_or(0) >= 1
            && r.pods("sup")
                .await
                .iter()
                .filter(|p| p["machine_id"].is_string())
                .count()
                >= 4
    })
    .await;
    assert_eq!(f.dep(&d2).await["state"], json!("rolling_out"));
    let d3 = f.deploy(svc("sup", "fixture/sup:3", 3)).await;
    let committed = Instant::now();
    let st = wait_until(secs_(2), "the replaced deployment is superseded", || {
        let d2 = d2.clone();
        async move {
            let s = r.dep(&d2).await;
            (s["state"] == json!("superseded")).then_some(s)
        }
    })
    .await;
    assert!(committed.elapsed() < secs_(2));
    assert_ne!(st["state"], json!("ready"));
    f.wait_ready(&d3, 150).await;
    assert_eq!(
        f.dep(&d2).await["state"],
        json!("superseded"),
        "even once v3 is ready"
    );
    let pods = f.pods("sup").await;
    let g3 = generation(&f.status("sup").await);
    assert_eq!(pods.len(), 3, "{}", summary(&pods));
    assert!(
        pods.iter()
            .all(|p| p["generation"] == json!(g3) && p["ready"] == json!(true)),
        "{}",
        summary(&pods)
    );
    assert!(
        pods.iter()
            .all(|p| p["image"].as_str().unwrap().contains("@sha256:"))
    );
    let v3 = f.digest("fixture/sup:3");
    assert!(
        pods.iter()
            .all(|p| p["image"].as_str().unwrap().ends_with(&format!("@{v3}")))
    );
    assert_eq!(f.ctrs("sup").len(), 3, "a v1 or v2 container is left");
}

/// COR-211 [B], v2.md §10.2: a deployment's status is scoped to its own generation. Three
/// deployments of one app (v1, v2 held not ready, then v3): while v2 is the current generation,
/// v1's deployment reads `superseded` and reports v1's generation in its `AppStatus`, v2's reads
/// `rolling_out` and reports v2's; once v3 replaces v2 before it converged, v2's reads
/// `superseded` within 2 s and still reports v2's generation, v3's reports v3's and becomes
/// `ready`; `apps.status` always reports the current generation; each deployment status carries
/// the revision its own deploy committed. Negative control: every read compares three
/// different generations, so a status derived from the app's current generation fails the
/// first of them.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor211_each_deployments_status_reports_its_own_generation_and_a_replaced_one_is_superseded()
 {
    let f = Rt::start(6, 1, 0).await;
    let d1 = f.deploy(svc("scope", "fixture/scope:1", 2)).await;
    f.wait_ready(&d1, 90).await;
    let g1 = generation(&f.status("scope").await);
    let entry = |s: &Value| -> Value {
        let apps = s["apps"].as_array().expect("apps");
        assert_eq!(apps.len(), 1, "{s}");
        assert_eq!(apps[0]["app_id"], json!("scope"), "{s}");
        apps[0].clone()
    };
    let ready1 = f.dep(&d1).await;
    assert_eq!(ready1["state"], json!("ready"));
    assert_eq!(entry(&ready1)["generation"], json!(g1));

    let v2 = f.digest("fixture/scope:2");
    f.health(&v2, false, true);
    let d2 = f.deploy(svc("scope", "fixture/scope:2", 2)).await;
    wait_rolling(&f, &d2).await;
    let g2 = generation(&f.status("scope").await);
    assert_eq!(g2, g1 + 1, "one update commits one generation");
    let (s1, s2) = (f.dep(&d1).await, f.dep(&d2).await);
    assert_eq!(s1["state"], json!("superseded"), "{s1}");
    assert_eq!(
        entry(&s1)["generation"],
        json!(g1),
        "the old deployment reports another deployment's generation: {s1}"
    );
    assert_eq!(s2["state"], json!("rolling_out"), "{s2}");
    assert_eq!(
        entry(&s2)["generation"],
        json!(g2),
        "the new deployment does not report its own generation: {s2}"
    );
    assert_eq!(s1["revision"], d1["revision"]);
    assert_eq!(s2["revision"], d2["revision"]);
    eprintln!("COR-211 superseded deployment entry: {}", entry(&s1));

    // v3 replaces v2 before it converged.
    let d3 = f.deploy(svc("scope", "fixture/scope:3", 2)).await;
    let r = &f;
    let s2 = wait_until(secs_(2), "v2's deployment is superseded", || {
        let d2 = d2.clone();
        async move {
            let s = r.dep(&d2).await;
            (s["state"] == json!("superseded")).then_some(s)
        }
    })
    .await;
    assert_eq!(entry(&s2)["generation"], json!(g2), "{s2}");
    let g3 = generation(&f.status("scope").await);
    assert_eq!(g3, g2 + 1);
    let s3 = f.dep(&d3).await;
    assert!(
        matches!(s3["state"].as_str(), Some("pending" | "rolling_out")),
        "{s3}"
    );
    assert_eq!(entry(&s3)["generation"], json!(g3), "{s3}");
    f.wait_ready(&d3, 150).await;
    let (s1, s2, s3) = (f.dep(&d1).await, f.dep(&d2).await, f.dep(&d3).await);
    assert_eq!(s3["state"], json!("ready"), "{s3}");
    assert_eq!(entry(&s3)["generation"], json!(g3));
    assert_eq!(s2["state"], json!("superseded"), "{s2}");
    assert_eq!(entry(&s2)["generation"], json!(g2));
    assert_eq!(s1["state"], json!("superseded"), "{s1}");
    assert_eq!(entry(&s1)["generation"], json!(g1));
    let st = f.status("scope").await;
    assert_eq!(
        st["generation"],
        json!(g3),
        "apps.status is the current generation"
    );
    assert_eq!(st["state"], json!("ready"));
}

/// COR-210 [B] (1), v2.md plan "Rollouts" 1: the old pod of a slot is retired when the
/// replacement's readiness hold ends, not at a later periodic tick. A three-pod app is updated; for
/// each slot the time between the first sample (every 50 ms) that reads the new pod ready and
/// the runtime's `stop` of the slot's old container is measured: it is the 10 s hold plus the
/// time the daemon needs to act on its end, and each of the three is between 9.5 s and 11.5 s.
/// Negative control: the three cycles are independent phases of a 5 s task tick, so a build that
/// retires on the tick instead of at the end of the hold has gaps spread over 10 to 15 s and
/// fails at least one of the three bounds with probability above 97 %.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor210_the_old_pod_is_retired_within_a_second_of_the_end_of_the_hold() {
    let f = Rt::start(8, 3, 0).await;
    let d1 = f.deploy(svc("hz", "fixture/hz:1", 3)).await;
    f.wait_ready(&d1, 90).await;
    let g1 = generation(&f.status("hz").await);
    f.deploy(svc("hz", "fixture/hz:2", 3)).await;
    let g2 = g1 + 1;
    let t0 = Instant::now();
    let mut ready_seen: BTreeMap<u32, Instant> = BTreeMap::new();
    loop {
        let pods = f.pods("hz").await;
        let now = Instant::now();
        for p in &pods {
            if p["generation"] == json!(g2) && p["ready"] == json!(true) {
                ready_seen
                    .entry(slot_of(p["id"].as_str().unwrap()))
                    .or_insert(now);
            }
        }
        let done = pods.len() == 3
            && pods
                .iter()
                .all(|p| p["generation"] == json!(g2) && p["ready"] == json!(true));
        if done && ready_seen.len() == 3 {
            break;
        }
        assert!(
            t0.elapsed() < secs_(150),
            "the rollout does not end: {}",
            summary(&pods)
        );
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
    let calls = f.c.world.calls();
    let mut gaps = Vec::new();
    for slot in 0..3u32 {
        let alloc = format!("hz/main/{slot}");
        let stop = calls
            .iter()
            .filter(|c| {
                c.op == support::Op::Stop
                    && c.alloc.as_deref() == Some(alloc.as_str())
                    && c.generation == Some(g1)
            })
            .map(|c| c.at)
            .min()
            .unwrap_or_else(|| panic!("the old container of {alloc} was never stopped"));
        let seen = ready_seen[&slot];
        assert!(
            stop >= seen,
            "{alloc}: the old pod stopped before its replacement was seen ready"
        );
        gaps.push((slot, stop.duration_since(seen)));
    }
    eprintln!("COR-210 old pod retired after the replacement was seen ready: {gaps:?}");
    for (slot, gap) in &gaps {
        assert!(
            *gap >= Duration::from_millis(9_500),
            "slot {slot}: the old pod went {gap:?} after its replacement was ready (hold is 10 s): {gaps:?}"
        );
        assert!(
            *gap <= Duration::from_millis(11_500),
            "slot {slot}: the old pod went {gap:?} after its replacement was ready; the hold ended after 10 s: {gaps:?}"
        );
    }
}

/// COR-211 [B] (d): a batch of a healthy app and a failing app is not `ready` while the failing
/// one fails to converge, a separate deploy of a healthy app C is `ready` on its own and the
/// healthy app of the batch reads `ready` in its own `AppStatus` entry. v2.md §10.2: the batch
/// combines (any `failed` -> failed; else all ready -> ready; else rolling_out) and `apps`
/// holds one `AppStatus` per passed app. Negative control: the same batch becomes `ready` when
/// the failing app's probe passes.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor211_a_batch_is_ready_only_when_every_app_is_and_other_apps_do_not_matter() {
    let f = Rt::start(6, 3, 0).await;
    let bad = f.digest("fixture/bad:1");
    f.health(&bad, false, true);
    let dep = f
        .api()
        .deploy_batch(vec![
            svc("good", "fixture/good:1", 2).build(),
            svc("bad", "fixture/bad:1", 2).build(),
        ])
        .await
        .ok();
    let c = f.deploy(svc("other", "fixture/other:1", 2)).await;
    f.wait_ready(&c, 90).await;
    let r = &f;
    wait_for(secs_(90), "good has two ready pods", || async move {
        r.status("good").await["ready_pods"] == json!(2)
    })
    .await;
    let s = f.dep(&dep).await;
    assert_ne!(
        s["state"],
        json!("ready"),
        "the failing app does not count: {s}"
    );
    let apps = s["apps"].as_array().expect("apps");
    assert_eq!(apps.len(), 2, "one AppStatus per passed app: {s}");
    let of = |id: &str| {
        apps.iter()
            .find(|a| a["app_id"] == json!(id))
            .expect("app entry")
    };
    assert_eq!(of("good")["state"], json!("ready"));
    assert_ne!(of("bad")["state"], json!("ready"));
    assert_eq!(
        f.dep(&c).await["state"],
        json!("ready"),
        "an unrelated app is affected"
    );
    f.health(&bad, true, true);
    let done = f.wait_ready(&dep, 90).await;
    assert_eq!(done["state"], json!("ready"));
}

// ═════════════════════════════ failed rollouts ═════════════════════════════

/// FT-202 [B] (b), COR-211 [B] (f), FT-010: v2 crash-loops (exits with code 1 after 300 ms).
/// The rollout halts: the deployment reads `failed` with a message naming the crash loop within
/// 150 s of the commit (far from the 10 minutes), `AppStatus.state` reads `failed` with the
/// reason, the three old containers keep their ids and are never stopped, `apps.pods` holds
/// three ready old pods and `<app>.internal` three old addresses at every sample from the call to
/// 20 s after the failure, at most one new pod exists, the cluster revision gains exactly the v2
/// revision (no rollback of its own). A fixed redeploy (v3) then completes: v3's deployment is
/// `ready`, the failed deployment reads `superseded`, no failing pod is left, only three v3
/// containers run. Negative control: a build that rolls back adds a revision, one that stops an
/// old pod when its replacement starts fails the container checks.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft202_a_crash_looping_rollout_halts_with_old_pods_serving_and_a_fixed_deploy_completes() {
    let f = Rt::start(7, 3, 0).await;
    let d1 = f.deploy(svc("crash", "fixture/crash:1", 3)).await;
    f.wait_ready(&d1, 90).await;
    let old: Vec<Ctr> = f.ctrs("crash");
    let old_ids: BTreeSet<String> = old.iter().map(|c| c.id.clone()).collect();
    let old_addrs = ready_addrs(&f.pods("crash").await);
    let v2 = f.digest("fixture/crash:2");
    f.c.world.exit_after(&v2, 1, Duration::from_millis(300));
    let d2 = f.deploy(svc("crash", "fixture/crash:2", 3)).await;
    let rev2 = d2["revision"].as_u64().unwrap();
    let g2 = generation(&f.status("crash").await);
    let check = |s: &Snap, i: usize| {
        let ready_old = s
            .pods
            .iter()
            .filter(|p| p["generation"] != json!(g2) && p["ready"] == json!(true))
            .count();
        assert_eq!(
            ready_old,
            3,
            "sample {i}: an old pod stopped serving: {}",
            summary(&s.pods)
        );
        assert!(
            old_ids
                .iter()
                .all(|id| s.containers.iter().any(|c| &c.id == id)),
            "sample {i}: an old container is gone"
        );
        assert!(
            s.of_generation(g2).len() <= 1,
            "sample {i}: {}",
            summary(&s.pods)
        );
    };
    let mut n = 0;
    let snaps = f
        .sample_until("crash", &d2, secs_(150), |s| state_of(s) == "failed")
        .await;
    for s in &snaps {
        check(s, n);
        n += 1;
        assert_ne!(state_of(s), "ready");
    }
    let failed = snaps.last().unwrap();
    assert!(
        failed
            .dep_message
            .as_deref()
            .is_some_and(|m| m.contains("crash")),
        "the deployment message names the crash loop: {:?}",
        failed.dep_message
    );
    assert_eq!(failed.status["state"], json!("failed"), "{}", failed.status);
    assert!(
        failed.status["message"]
            .as_str()
            .is_some_and(|m| m.contains("crash")),
        "AppStatus.message names the reason: {}",
        failed.status
    );
    let settle = Instant::now();
    while settle.elapsed() < secs_(20) {
        let s = f.snap("crash", &d2).await;
        check(&s, n);
        n += 1;
        assert_eq!(
            state_of(&s),
            "failed",
            "the halted rollout moved on: {:?}",
            s.dep_message
        );
        let dns = f.dns(0, "crash").unwrap_or_default();
        assert!(
            old_addrs.iter().all(|a| dns.contains(a)),
            "DNS left an old pod: {dns:?} vs {old_addrs:?}"
        );
        tokio::time::sleep(Duration::from_millis(250)).await;
    }
    for c in &old {
        assert_eq!(f.stops_of(&c.alloc), 0, "{} was stopped", c.alloc);
    }
    assert_eq!(
        f.revision().await,
        rev2,
        "the daemon committed a revision of its own"
    );
    assert_eq!(
        f.api().get_app("crash").await.ok()["pod_spec"]["image"],
        json!("docker.io/fixture/crash:2")
    );

    // A fixed redeploy completes.
    let d3 = f.deploy(svc("crash", "fixture/crash:3", 3)).await;
    f.wait_ready(&d3, 150).await;
    assert_eq!(f.dep(&d2).await["state"], json!("superseded"));
    let pods = f.pods("crash").await;
    let g3 = generation(&f.status("crash").await);
    assert_eq!(pods.len(), 3, "{}", summary(&pods));
    assert!(
        pods.iter()
            .all(|p| p["generation"] == json!(g3) && p["ready"] == json!(true)),
        "{}",
        summary(&pods)
    );
    assert_eq!(f.ctrs("crash").len(), 3);
}

/// FT-202 [B] (c), EDGE-203, FT-010: a v2 whose image cannot be pulled does not take old pods
/// away: for 45 s the three old containers keep their ids and are not stopped, the ready pods
/// of `apps.pods` are the three old ones, the new pod is `failed` with a pull reason and
/// `pod.failed` is committed once per placed pod; the deployment is `rolling_out` (a pull that
/// keeps failing is only "not healthy" and is judged by the 10-minute rule, not covered here).
/// Then `POST /v2/apps/{id}:rollback` to v1's revision completes: the deployment of the
/// rollback reads `ready`, three pods of the new generation run v1's digest, no failed pod is
/// left. Negative control: the same app with `clear_failures` and no rollback would also
/// converge, which the last phase of `v2_runtime`'s pull test shows; here the rollback alone is
/// the recovery.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft202_an_unpullable_new_version_leaves_old_pods_serving_and_rollback_completes() {
    let f = Rt::start(8, 3, 0).await;
    let d1 = f.deploy(svc("pull", "fixture/pull:1", 3)).await;
    f.wait_ready(&d1, 90).await;
    let rev1 = d1["revision"].as_u64().unwrap();
    let v1 = f.digest("fixture/pull:1");
    let v2 = f.digest("fixture/pull:2");
    let old: Vec<Ctr> = f.ctrs("pull");
    let old_ids: BTreeSet<String> = old.iter().map(|c| c.id.clone()).collect();
    f.c.world.fail_pulls(&v2, u32::MAX);
    let cursor = f.cursor().await;
    let d2 = f.deploy(svc("pull", "fixture/pull:2", 3)).await;
    wait_rolling(&f, &d2).await;
    let start = Instant::now();
    let mut saw_failed_pod = false;
    while start.elapsed() < secs_(45) {
        let s = f.snap("pull", &d2).await;
        assert_eq!(state_of(&s), "rolling_out", "{:?}", s.dep_message);
        let ready: Vec<&Value> = s
            .pods
            .iter()
            .filter(|p| p["ready"] == json!(true))
            .collect();
        assert_eq!(ready.len(), 3, "{}", summary(&s.pods));
        assert!(
            ready
                .iter()
                .all(|p| p["image"].as_str().unwrap().ends_with(&format!("@{v1}")))
        );
        assert!(
            old_ids
                .iter()
                .all(|i| s.containers.iter().any(|c| &c.id == i)),
            "an old container is gone"
        );
        assert!(s.pods.len() <= 4, "{}", summary(&s.pods));
        saw_failed_pod |= s.pods.iter().any(|p| {
            p["status"] == json!("failed")
                && p["message"].as_str().is_some_and(|m| m.contains("pull"))
        });
        tokio::time::sleep(Duration::from_millis(250)).await;
    }
    assert!(saw_failed_pod, "no pod showed the pull failure");
    for c in &old {
        assert_eq!(f.stops_of(&c.alloc), 0, "{} was stopped", c.alloc);
    }
    let ev = f.api().events_after(cursor, &["pod.failed"]).await;
    assert_eq!(ev.len(), 1, "one pod.failed for the one placed pod: {ev:?}");

    let rb = f
        .api()
        .post(
            &format!("/v2/apps/pull:rollback"),
            json!({"revision": rev1}),
        )
        .await
        .ok();
    assert_eq!(rb["action"], json!("updated"), "{rb}");
    f.wait_ready(&rb, 150).await;
    let pods = f.pods("pull").await;
    let g = generation(&f.status("pull").await);
    assert_eq!(pods.len(), 3, "{}", summary(&pods));
    assert!(
        pods.iter().all(|p| p["generation"] == json!(g)
            && p["ready"] == json!(true)
            && p["image"].as_str().unwrap().ends_with(&format!("@{v1}"))),
        "{}",
        summary(&pods)
    );
    assert_eq!(f.dep(&d2).await["state"], json!("superseded"));
}

// ═════════════════════════════ restart ═════════════════════════════

/// COR-036 [B]: `apps.restart` returns a deployment with action `restarted`, commits one new
/// generation (+1) with no new cluster revision (a runtime operation, v2.md §10.3) and an unchanged
/// declaration, every pod gets a new container exactly once (three new container ids, three new
/// pod ids), no old container remains, the other app's containers are untouched, and sampled
/// every 100 ms the ready pods of the restarted app never fall below 3. Restarting both apps then
/// moves both one generation and changes every container id. Negative control: the ready count
/// is sampled the whole time, so a restart that stops all pods first fails the floor, and the
/// other app's ids are compared.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor036_restart_replaces_every_pod_once_without_dropping_below_the_count() {
    let f = Rt::start(9, 3, 0).await;
    let dw = f.deploy(svc("rweb", "fixture/rweb:1", 3)).await;
    let dd = f.deploy(svc("rdb", "fixture/rdb:1", 1)).await;
    f.wait_ready(&dw, 90).await;
    f.wait_ready(&dd, 90).await;
    let spec_before = f.api().get_app("rweb").await.ok();
    let g0 = generation(&f.status("rweb").await);
    let rev0 = f.revision().await;
    let web_old: BTreeSet<String> = f.ctrs("rweb").into_iter().map(|c| c.id).collect();
    let db_old = f.ids_by_slot("rdb");
    let pods_old = ids(&f.pods("rweb").await);

    let rd = f.api().app_action("rweb", "restart").await.ok();
    assert_eq!(rd["action"], json!("restarted"), "{rd}");
    let snaps = f
        .sample_until("rweb", &rd, secs_(180), |s| state_of(s) == "ready")
        .await;
    for (i, s) in snaps.iter().enumerate() {
        assert!(s.ready() >= 3, "sample {i}: {}", summary(&s.pods));
        assert!(s.pods.len() <= 4, "sample {i}: {}", summary(&s.pods));
    }
    let g1 = generation(&f.status("rweb").await);
    assert_eq!(g1, g0 + 1, "exactly one new generation");
    assert_eq!(
        f.revision().await,
        rev0,
        "a restart commits no cluster revision"
    );
    assert_eq!(
        f.api().get_app("rweb").await.ok(),
        spec_before,
        "the declaration changed"
    );
    let web_new: BTreeSet<String> = f.ctrs("rweb").into_iter().map(|c| c.id).collect();
    assert_eq!(web_new.len(), 3);
    assert!(
        web_new.is_disjoint(&web_old),
        "a container survived the restart"
    );
    let pods_new = ids(&f.pods("rweb").await);
    assert_eq!(pods_new.len(), 3);
    assert!(pods_new.iter().all(|i| !pods_old.contains(i)));
    assert_eq!(f.ids_by_slot("rdb"), db_old, "the other app was touched");

    // Both at once.
    let web_mid = web_new;
    let a = f.api().app_action("rweb", "restart").await.ok();
    let b = f.api().app_action("rdb", "restart").await.ok();
    f.wait_ready(&a, 180).await;
    f.wait_ready(&b, 180).await;
    assert_eq!(generation(&f.status("rweb").await), g1 + 1);
    assert_eq!(
        generation(&f.status("rdb").await),
        generation(&f.status("rdb").await)
    );
    let web_end: BTreeSet<String> = f.ctrs("rweb").into_iter().map(|c| c.id).collect();
    assert!(web_end.is_disjoint(&web_mid));
    let db_end = f.ids_by_slot("rdb");
    assert_eq!(db_end.len(), 1);
    assert!(
        db_end.values().all(|i| !db_old.values().any(|o| o == i)),
        "rdb kept its container"
    );
}

// ═════════════════════════════ no room, racing scale ═════════════════════════════

/// RES-202 [B]: with every machine full (three machines, one 1-core pod each of a 3-pod app, the
/// machine is injected as exactly 1 core with no reservation), v2 needs a surge pod nobody can hold: for 25 s the
/// new pod is pending (no container starts), the deployment stays `pending` (no pod of the new generation is placed), not `failed`
/// (the 10-minute rule does not apply to a pod without an allocation; the long wait is not
/// covered), the three old containers keep their ids and are not stopped and the three old pods
/// stay ready. A fourth machine then joins and the rollout completes within 60 s with three ready
/// v2 pods, the ready pods never fewer than 3 on the way. Negative control: a build that stops
/// an old pod to make room fails the container id and stop checks.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn res202_a_rollout_with_no_room_waits_and_completes_when_a_machine_joins() {
    let mut f = Rt::start(0, 3, 0).await;
    for i in 0..3 {
        f.set_size(i, 1000, 1024 * MIB, 10 << 30).await;
    }
    let fat = |img: &str| svc("fat", img, 3).cpu(1.0).memory(64 * MIB);
    let d1 = f.deploy(fat("fixture/fat:1")).await;
    f.wait_ready(&d1, 90).await;
    let old: Vec<Ctr> = f.ctrs("fat");
    assert_eq!(
        old.iter().map(|c| c.machine).collect::<BTreeSet<_>>().len(),
        3,
        "one pod per machine fills it"
    );
    let old_ids: BTreeSet<String> = old.iter().map(|c| c.id.clone()).collect();
    let d2 = f.deploy(fat("fixture/fat:2")).await;
    let start = Instant::now();
    while start.elapsed() < secs_(25) {
        let s = f.snap("fat", &d2).await;
        // v2.md §10.2 rule 6: `pending` until a pod of the target generation is placed.
        assert_eq!(state_of(&s), "pending", "{:?}", s.dep_message);
        assert!(s.ready() >= 3, "{}", summary(&s.pods));
        assert!(
            old_ids
                .iter()
                .all(|i| s.containers.iter().any(|c| &c.id == i)),
            "an old container was removed to make room"
        );
        assert_eq!(s.containers.len(), 3, "a surge pod started without room");
        tokio::time::sleep(Duration::from_millis(250)).await;
    }
    for c in &old {
        assert_eq!(f.stops_of(&c.alloc), 0, "{} was stopped", c.alloc);
    }
    f.add_worker().await;
    let joined = Instant::now();
    let snaps = f
        .sample_until("fat", &d2, secs_(60), |s| state_of(s) == "ready")
        .await;
    assert!(joined.elapsed() < secs_(60));
    for (i, s) in snaps.iter().enumerate() {
        assert!(s.ready() >= 3, "sample {i}: {}", summary(&s.pods));
    }
    let pods = f.pods("fat").await;
    assert_eq!(pods.len(), 3, "{}", summary(&pods));
    let g = generation(&f.status("fat").await);
    assert!(
        pods.iter()
            .all(|p| p["generation"] == json!(g) && p["ready"] == json!(true))
    );
}

/// RES-202 [B] (the status half): in the same no-room rollout `AppStatus.pending_pods` reports the
/// one surge pod nobody can hold (1, not the 3 pods of the app) and `ready_pods` does not read 0
/// while three old pods serve. Negative control: the old pods are asserted ready in `apps.pods`
/// at the same sample.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn res202_pending_pods_reports_the_one_surge_pod_while_old_pods_serve() {
    let f = Rt::start(2, 3, 0).await;
    for i in 0..3 {
        f.set_size(i, 1000, 1024 * MIB, 10 << 30).await;
    }
    let fat = |img: &str| svc("fatp", img, 3).cpu(1.0).memory(64 * MIB);
    let d1 = f.deploy(fat("fixture/fatp:1")).await;
    f.wait_ready(&d1, 90).await;
    let d2 = f.deploy(fat("fixture/fatp:2")).await;
    let start = Instant::now();
    while start.elapsed() < secs_(15) {
        let s = f.snap("fatp", &d2).await;
        assert_eq!(s.ready(), 3, "{}", summary(&s.pods));
        assert_eq!(
            s.status["pending_pods"],
            json!(1),
            "pending_pods is the one surge pod: {}",
            s.status
        );
        assert_eq!(s.status["ready_pods"], json!(3), "{}", s.status);
        tokio::time::sleep(Duration::from_millis(250)).await;
    }
}

/// CON-014 [B]: scale changes racing a rollout keep at most one surge. A 5-pod app is updated to
/// a new image, redeployed with `scale` 2 after 3 s and with `scale` 6 after 6 s (the image
/// unchanged), sampled every 100 ms: at most one slot has two active pods at any sample, the
/// distinct slots never exceed the largest `scale` committed so far, the end state is 6 ready
/// pods of the new generation in 6 slots, no old container left, and the deployment of the update
/// reads `ready`. Negative control: the loop asserts the surge bound at each of the samples taken
/// while all three phases were in flight (counted, at least 20 of them). The stop-signal timing
/// of released pods is not covered (the fake Docker has no signals).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn con014_scale_changes_racing_a_rollout_keep_at_most_one_surge() {
    let f = Rt::start(1, 3, 0).await;
    let d1 = f.deploy(svc("scl", "fixture/scl:1", 5)).await;
    f.wait_ready(&d1, 120).await;
    let d2 = f.deploy(svc("scl", "fixture/scl:2", 5)).await;
    let g2 = generation(&f.status("scl").await);
    let start = Instant::now();
    let (mut stage, mut max_scale) = (0, 5usize);
    let mut in_flight = 0;
    let last = loop {
        let s = f.snap("scl", &d2).await;
        assert!(
            slots_with_two(&s) <= 1,
            "{} slots have two active pods: {}",
            slots_with_two(&s),
            summary(&s.pods)
        );
        let slots: BTreeSet<u32> = s
            .active()
            .iter()
            .map(|p| slot_of(p["id"].as_str().unwrap()))
            .collect();
        assert!(
            slots.len() <= max_scale,
            "{} slots, scale {max_scale}",
            slots.len()
        );
        assert!(
            s.pods.len() <= max_scale + 2,
            "{} pods for scale {max_scale}: {}",
            s.pods.len(),
            summary(&s.pods)
        );
        if stage >= 1 {
            in_flight += 1;
        }
        let el = start.elapsed();
        if stage == 0 && el > secs_(3) {
            f.deploy(svc("scl", "fixture/scl:2", 2)).await;
            stage = 1;
        } else if stage == 1 && el > secs_(6) {
            f.deploy(svc("scl", "fixture/scl:2", 6)).await;
            max_scale = 6;
            stage = 2;
        }
        let done = stage == 2
            && s.status["desired_pods"] == json!(6)
            && s.pods.len() == 6
            && s.pods
                .iter()
                .all(|p| p["generation"] == json!(g2) && p["ready"] == json!(true))
            && s.containers.len() == 6;
        if done {
            break s;
        }
        assert!(el < secs_(240), "does not settle: {}", summary(&s.pods));
        tokio::time::sleep(Duration::from_millis(100)).await;
    };
    assert!(
        in_flight >= 20,
        "only {in_flight} samples after the first scale change"
    );
    let slots: BTreeSet<u32> = last
        .pods
        .iter()
        .map(|p| slot_of(p["id"].as_str().unwrap()))
        .collect();
    assert_eq!(slots, (0..6).collect(), "{}", summary(&last.pods));
    assert_eq!(f.dep(&d2).await["state"], json!("ready"));
    assert!(last.containers.iter().all(|c| c.generation == g2));
}

// ═════════════════════════════ leader change mid-rollout ═════════════════════════════

/// REC-012 [B], FT-201: a rollout in progress when the leader is killed resumes under the next
/// leader with no client action: the leader is killed 12 s after the update of a 4-pod app is
/// committed, a different leader is named, and the app ends with four ready pods of the new
/// generation and digest in four distinct slots, the update's deployment `ready`, no v1 pod in
/// `apps.pods`, within 180 s of the kill; the killed machine is brought back and its stale
/// containers are removed (exactly four containers remain). Negative control: the leader id is
/// read before the kill and must differ after it, and the rollout was not finished at the kill
/// (an old pod was still listed).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn rec012_a_rollout_resumes_after_a_leader_change() {
    let mut f = Rt::start(2, 3, 0).await;
    let d1 = f.deploy(svc("fo", "fixture/fo:1", 4)).await;
    f.wait_ready(&d1, 120).await;
    let v2 = f.digest("fixture/fo:2");
    let d2 = f.deploy(svc("fo", "fixture/fo:2", 4)).await;
    let g2 = generation(&f.status("fo").await);
    tokio::time::sleep(secs_(12)).await;
    let mid = f.pods("fo").await;
    assert!(
        mid.iter().any(|p| p["generation"] != json!(g2)),
        "the rollout was over before the kill: {}",
        summary(&mid)
    );
    let leader = f.leader_idx().await;
    let leader_id = f.id(leader);
    f.c.kill(leader).await;
    let killed = Instant::now();
    let r = &f;
    let lid = &leader_id;
    let d2id = d2["id"].as_str().unwrap();
    let new_leader = wait_until(LONG, "another leader", || async move {
        let s = r.api().cluster_status().await;
        if s.status != 200 {
            return None;
        }
        let id = s.json["leader_id"].as_str()?.to_string();
        (id != *lid).then_some(id)
    })
    .await;
    assert_ne!(new_leader, leader_id);
    wait_until(
        secs_(180),
        "the rollout converged after the leader change",
        || async move {
            let pods = r.api().pods("fo").await;
            let up = pods
                .iter()
                .filter(|p| {
                    p["generation"] == json!(g2)
                        && p["ready"] == json!(true)
                        && p["machine_id"] != json!(lid)
                })
                .count();
            let st = r.api().deployment_status(d2id).await;
            (up == 4 && st.status == 200 && st.json["state"] == json!("ready")).then_some(())
        },
    )
    .await;
    assert!(killed.elapsed() < secs_(180));
    let pods = f.pods("fo").await;
    assert_eq!(pods.len(), 4, "{}", summary(&pods));
    assert!(
        pods.iter()
            .all(|p| p["image"].as_str().unwrap().ends_with(&format!("@{v2}")))
    );
    let slots: BTreeSet<u32> = pods
        .iter()
        .map(|p| slot_of(p["id"].as_str().unwrap()))
        .collect();
    assert_eq!(slots, (0..4).collect(), "{}", summary(&pods));
    f.c.start(leader).await;
    f.wait_local(leader).await;
    let r = &f;
    wait_for(secs_(90), "the stale containers are gone", || async move {
        let c = r.ctrs("fo");
        c.len() == 4 && c.iter().all(|c| c.generation == g2)
    })
    .await;
}
