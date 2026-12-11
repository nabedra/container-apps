//! App runtime through `/v2` (v2.md §9 `AppStatus` and `Pod`, §10.2, §11.2 `status`, `pods`,
//! `logs`, §12 pod and app events, §13.2; plans `cluster/app.md`, `cluster/deployments.md`,
//! `cluster/app/pod_spec.md`): status and pods, readiness, liveness, crashes, pull failures,
//! logs, events, internal DNS and resilience. Rolling updates and rollout failures are in
//! `v2_rollouts.rs`. Rubric records are named in each test's doc comment; `[B]` marks a record
//! `docs/testing/BETA-BLOCKERS.md` lists as a launch blocker; "negative control" says how the
//! test shows that its assertion can fail.
//!
//! The health timings are the production ones (see `support/v2_runtime.rs`): a test that waits
//! for a probe verdict waits real seconds. The 10-minute no-progress deadline and the 5-minute
//! start-up window are constants nothing shortens, so those time paths are not covered here.
//!
//! Tests share ten address lanes (test ids 74-83): at most ten clusters live at a time and
//! four run at a time.

#[path = "support/v2_runtime.rs"]
mod rt;
mod support;

use nabedra_container_apps::types::{LogSource, now_ms};
use rt::*;
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};
use std::time::{Duration, Instant};
use support::cluster::{LONG, SHORT};

/// How long after the answer of `apps.stop` a pod may still read its old status: the controller's
/// reaction before it begins the release. v2.md §9 puts `stopped` at "from the stop", so the lag
/// is measured and reported, and a pod that is not `stopped` after this window fails.
const STOP_LAG: Duration = Duration::from_millis(1500);
use support::v2::*;
use support::{wait_for, wait_until};

fn is_ms(v: &Value) -> bool {
    v.as_i64().is_some_and(|t| t > 1_600_000_000_000)
}

// ═════════════════════════════ status and pods ═════════════════════════════

/// COR-034 [B], COR-209 [B], COR-040, COR-038 (counts): every field of `AppStatus` and `Pod`
/// has the right value as three pods are placed, held not ready, become ready, one fails its
/// ready probe (the app was ready and now reads `degraded`, decision 47, with the count and the
/// pod's reason in `message`) and recovers (`ready`, no message), and the count goes 3 -> 5 -> 2.
/// The pod ids are the same all along (a slot keeps its pod), `Pod.image` is digest-pinned, the generation never moves for
/// a scale change. Negative control: the first phase holds every probe failing while the
/// containers run, so `ready_pods == 0` there proves that the count follows the probe and not
/// the container; the failure phase's `ready_pods == 2` can only come from the one pod.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor034_status_and_pod_fields_follow_placement_readiness_failure_and_scaling() {
    let f = Rt::start(0, 3, 0).await;
    let t0 = now_ms();
    let v1 = f.digest("fixture/shop:1");
    f.health(&v1, false, true);
    let dep = f.deploy(svc("shop", "fixture/shop:1", 3)).await;
    let rev = dep["revision"].as_u64().expect("revision");
    let r = &f;

    // Placed and running, none ready.
    let st = wait_until(SHORT, "three pods placed", || async move {
        let s = r.status("shop").await;
        (s["running_pods"] == json!(3)).then_some(s)
    })
    .await;
    assert_status_shape(&st);
    assert_eq!(st["app_id"], json!("shop"));
    assert_eq!(
        st["revision"],
        json!(rev),
        "AppStatus.revision is the cluster revision"
    );
    assert_eq!(st["desired_pods"], json!(3));
    assert_eq!(st["ready_pods"], json!(0), "no probe passed: {st}");
    assert_eq!(st["pending_pods"], json!(0));
    assert_eq!(st["stopped"], json!(false));
    assert_eq!(
        st["state"],
        json!("rolling_out"),
        "placed, none ready: {st}"
    );
    let generation = st["generation"].as_u64().expect("generation");
    assert!(generation >= 1);
    let pods = f.pods("shop").await;
    assert_eq!(pods.len(), 3, "{}", summary(&pods));
    let mut machines = BTreeSet::new();
    for p in &pods {
        assert_pod_shape(p);
        assert_eq!(p["app_id"], json!("shop"));
        assert_eq!(p["kind"], json!("app"));
        assert_eq!(p["generation"], json!(generation));
        assert_eq!(p["ready"], json!(false), "{p}");
        assert_ne!(p["status"], json!("ready"));
        let image = p["image"].as_str().unwrap();
        assert!(image.contains("fixture/shop@"), "image {image}");
        assert!(
            image.ends_with(&format!("@{v1}")),
            "image {image} is not the pinned {v1}"
        );
        let created = p["created_at"].as_i64().unwrap();
        assert!(
            created >= t0 - 2_000 && created <= now_ms() + 2_000,
            "created_at {created} outside the deploy window"
        );
        machines.insert(p["machine_id"].as_str().unwrap().to_string());
    }
    assert_eq!(machines.len(), 3, "three pods spread over three machines");
    assert_eq!(
        ids(&pods).len(),
        3,
        "pod ids are unique: {}",
        summary(&pods)
    );
    wait_for(
        SHORT,
        "the three containers run: only the probe keeps the pods not ready",
        || async move { r.ctrs("shop").len() == 3 },
    )
    .await;
    let first_ids = ids(&pods);

    // Probes pass: ready.
    f.health(&v1, true, true);
    let dep_status = f.wait_ready(&dep, 90).await;
    assert_eq!(dep_status["state"], json!("ready"));
    let st = f.status("shop").await;
    assert_status_shape(&st);
    assert_eq!(st["ready_pods"], json!(3));
    assert_eq!(st["running_pods"], json!(3));
    assert_eq!(st["pending_pods"], json!(0));
    assert_eq!(st["state"], json!("ready"));
    assert_eq!(st["message"], Value::Null);
    assert_eq!(st["generation"], json!(generation));
    let pods = f.pods("shop").await;
    for p in &pods {
        assert_pod_shape(p);
        assert_eq!(p["status"], json!("ready"));
        assert_eq!(p["ready"], json!(true));
        assert_eq!(p["message"], Value::Null, "a ready pod has no reason: {p}");
    }
    assert_eq!(
        ids(&pods),
        first_ids,
        "the pod ids did not change when the pods became ready"
    );
    f.wait_dns("shop", &ready_addrs(&pods), 8).await;

    // One pod fails its ready probe.
    f.health("shop/main/1", false, true);
    let st = wait_until(secs_(90), "ready_pods drops to 2", || async move {
        let s = r.status("shop").await;
        (s["ready_pods"] == json!(2)).then_some(s)
    })
    .await;
    assert_status_shape(&st);
    assert_eq!(st["running_pods"], json!(3), "the container still runs");
    assert_eq!(st["desired_pods"], json!(3));
    // Decision 47, v2.md §10.2: the app was ready and has a slot with no ready pod, so it is
    // `degraded` (not `ready`, and neither `rolling_out` nor `failed`), the message says how many
    // pods are ready and why the third is not.
    assert_eq!(st["state"], json!("degraded"), "{st}");
    let message = st["message"].as_str().unwrap_or("");
    assert!(
        message.starts_with("2 of 3 pods ready") && message.contains("readiness"),
        "AppStatus.message gives the count and the pod's reason: {st}"
    );
    let pods = f.pods("shop").await;
    assert_eq!(ids(&pods), first_ids, "a not-ready pod is not replaced");
    let sick = pod_of_slot(&pods, 1).expect("slot 1");
    assert_pod_shape(sick);
    assert_eq!(sick["ready"], json!(false));
    assert_ne!(sick["status"], json!("ready"));
    assert!(
        sick["message"]
            .as_str()
            .is_some_and(|m| m.contains("readiness")),
        "Pod.message says why: {sick}"
    );
    assert_eq!(ready_ids(&pods).len(), 2);

    // It recovers.
    f.health("shop/main/1", true, true);
    let st = f.wait_ready_pods("shop", 3, 60).await;
    assert_eq!(st["state"], json!("ready"), "{st}");
    assert_eq!(st["message"], Value::Null, "{st}");
    assert_eq!(ids(&f.pods("shop").await), first_ids);

    // Scale up and down: no rollout, the same pods stay.
    f.deploy(svc("shop", "fixture/shop:1", 5)).await;
    let st = f.wait_ready_pods("shop", 5, 60).await;
    assert_eq!(st["desired_pods"], json!(5));
    assert_eq!(st["running_pods"], json!(5));
    assert_eq!(
        st["generation"],
        json!(generation),
        "a scale change is not a rollout"
    );
    let pods = f.pods("shop").await;
    assert_eq!(pods.len(), 5);
    assert!(first_ids.iter().all(|i| ids(&pods).contains(i)));
    f.deploy(svc("shop", "fixture/shop:1", 2)).await;
    wait_until(secs_(60), "two pods remain", || async move {
        let p = r.pods("shop").await;
        let s = r.status("shop").await;
        (p.len() == 2 && s["desired_pods"] == json!(2) && s["ready_pods"] == json!(2)).then_some(())
    })
    .await;
    let pods = f.pods("shop").await;
    for slot in [0u32, 1] {
        let before = first_ids.iter().find(|i| slot_of(i) == slot).unwrap();
        assert_eq!(
            pod_of_slot(&pods, slot).unwrap()["id"],
            json!(before),
            "slot {slot} keeps its pod when the count goes down"
        );
    }
    let st = f.status("shop").await;
    assert_eq!(st["generation"], json!(generation));
    assert_eq!(st["state"], json!("ready"));
}

/// COR-209 [B] (pod identity), COR-034: the pod id is the same in `apps.pods` and in
/// `machines.pods` of the machine that runs it, field by field; it stays the same while the pod
/// lives; a pod that replaces it (here: an explicit restart) has a different id. Negative
/// control: the restart half asserts the ids differ, which a constant id would fail.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor209_pod_id_is_stable_equal_in_machine_pods_and_new_for_a_new_pod() {
    let f = Rt::start(1, 3, 0).await;
    let dep = f.deploy(svc("idapp", "fixture/id:1", 3)).await;
    f.wait_ready(&dep, 90).await;
    let pods = f.pods("idapp").await;
    assert_eq!(pods.len(), 3);
    let mut seen = Vec::new();
    for i in 0..3 {
        let list = f
            .v2(i)
            .list_all(&format!("/v2/machines/{}/pods", f.id(i)), &[])
            .await;
        for mp in list.iter().filter(|p| p["app_id"] == json!("idapp")) {
            assert_pod_shape(mp);
            assert_eq!(
                mp["machine_id"],
                json!(f.id(i)),
                "listed on the wrong machine"
            );
            let ap = pods
                .iter()
                .find(|p| p["id"] == mp["id"])
                .unwrap_or_else(|| panic!("machine pod {mp} is not in apps.pods"));
            for k in [
                "id",
                "app_id",
                "kind",
                "machine_id",
                "generation",
                "image",
                "status",
                "ready",
                "addresses",
                "created_at",
            ] {
                assert_eq!(
                    ap[k], mp[k],
                    "field {k} differs between apps.pods and machines.pods"
                );
            }
            seen.push(mp["id"].as_str().unwrap().to_string());
        }
    }
    seen.sort();
    assert_eq!(
        seen,
        ids(&pods),
        "every pod is on exactly one machine's list"
    );

    tokio::time::sleep(Duration::from_secs(4)).await;
    let later = f.pods("idapp").await;
    assert_eq!(ids(&later), ids(&pods), "the ids are stable");
    for p in &later {
        let before = pods.iter().find(|q| q["id"] == p["id"]).unwrap();
        assert_eq!(p["created_at"], before["created_at"]);
        assert_eq!(p["machine_id"], before["machine_id"]);
        assert_eq!(p["addresses"], before["addresses"]);
    }

    let old = ids(&pods);
    let restart = f.api().app_action("idapp", "restart").await.ok();
    assert_eq!(restart["action"], json!("restarted"));
    f.wait_ready(&restart, 120).await;
    let new_pods = f.pods("idapp").await;
    assert_eq!(new_pods.len(), 3, "{}", summary(&new_pods));
    for id in ids(&new_pods) {
        assert!(!old.contains(&id), "pod id {id} was reused by a new pod");
    }
}

/// COR-035 [B], COR-211 (c) [B]: `apps.stop` removes every container of the app and of no other
/// app, leaves the declaration, revision and generation, and reads `stopped` in `apps.status`
/// and in the app's deployment; during the release every listed pod of the app reads `stopped`
/// (never `draining`), seen at least once, and then the list is empty (v2.md §9); `apps.start`
/// brings back the same number of pods at the same generation and digest, none `stopped`.
/// Negative control: a second app keeps its containers (its container
/// ids are compared before and after) and the stopped app's containers are gone (counted in the
/// fake Docker), so a stop that did nothing, or stopped everything, fails.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor035_stop_removes_every_container_and_start_restores_the_same_pods() {
    let f = Rt::start(2, 3, 0).await;
    let d1 = f.deploy(svc("a1", "fixture/a1:1", 3)).await;
    let d2 = f.deploy(svc("a2", "fixture/a2:1", 2)).await;
    f.wait_ready(&d1, 90).await;
    f.wait_ready(&d2, 90).await;
    let before = f.status("a1").await;
    let digests: BTreeSet<String> = f
        .pods("a1")
        .await
        .iter()
        .map(|p| p["image"].as_str().unwrap().to_string())
        .collect();
    let a2_before = f.ids_by_slot("a2");
    assert_eq!(a2_before.len(), 2);

    assert!(
        f.pods("a1")
            .await
            .iter()
            .all(|p| p["status"] == json!("ready")),
        "control: the three pods are ready before the stop"
    );
    f.api().app_action("a1", "stop").await.ok();
    // During the release every listed pod of the stopped app reads `stopped` (v2.md §9: from the
    // stop until its machine confirms the container removed), never `draining`, `ready` or
    // `pending`; then the list is empty. Sampled every 40 ms from the stop's answer. An empty
    // list also satisfies "every listed pod reads stopped", so the sampling must see the pods
    // listed as `stopped` at least once.
    let release = Instant::now();
    let mut saw_stopped = 0;
    let mut lag = Duration::ZERO;
    loop {
        let pods = f.pods("a1").await;
        for p in &pods {
            if p["status"] != json!("stopped") && release.elapsed() < STOP_LAG {
                // The controller has not begun the release yet: tolerated for `STOP_LAG`, the
                // lag is measured and printed below.
                lag = release.elapsed();
                continue;
            }
            assert_eq!(
                p["status"],
                json!("stopped"),
                "a listed pod of a stopped app, {:?} after the stop: {p}",
                release.elapsed()
            );
        }
        if pods.iter().any(|p| p["status"] == json!("stopped")) {
            saw_stopped = saw_stopped.max(pods.len());
        }
        if pods.is_empty() && f.ctrs("a1").is_empty() {
            break;
        }
        assert!(
            release.elapsed() < SHORT,
            "the stopped app's pods are still listed after {SHORT:?}: {}",
            summary(&pods)
        );
        tokio::time::sleep(Duration::from_millis(40)).await;
    }
    assert!(
        saw_stopped > 0,
        "the sampling never saw a pod listed as `stopped` during the release (a list that is \
         empty from the stop's answer on does not show what a pod reads while it is released)"
    );
    let r = &f;
    wait_for(SHORT, "a1 reads stopped with no container", || async move {
        let s = r.status("a1").await;
        s["stopped"] == json!(true) && s["running_pods"] == json!(0) && r.ctrs("a1").is_empty()
    })
    .await;
    let st = f.status("a1").await;
    assert_status_shape(&st);
    assert_eq!(st["state"], json!("stopped"), "{st}");
    assert_eq!(
        st["generation"], before["generation"],
        "stop commits no generation"
    );
    assert_eq!(
        st["revision"], before["revision"],
        "stop commits no revision"
    );
    assert_eq!(st["ready_pods"], json!(0));
    assert_eq!(st["pending_pods"], json!(0), "a stopped app wants no pod");
    // Once the machines confirmed the containers removed the pods are no longer listed (and no
    // pending pod stands in for them).
    assert!(
        f.pods("a1").await.is_empty(),
        "a stopped app lists no pod after the release: {}",
        summary(&f.pods("a1").await)
    );
    let d1s = f.dep(&d1).await;
    assert_eq!(
        d1s["state"],
        json!("stopped"),
        "the app's deployment reads stopped: {d1s}"
    );
    assert_eq!(
        f.ids_by_slot("a2"),
        a2_before,
        "stopping a1 touched a2's containers"
    );
    assert_eq!(f.status("a2").await["ready_pods"], json!(2));

    f.api().app_action("a1", "start").await.ok();
    let st = f.wait_ready_pods("a1", 3, 90).await;
    assert_eq!(
        st["generation"], before["generation"],
        "start commits no generation"
    );
    assert_eq!(st["stopped"], json!(false));
    assert_eq!(st["state"], json!("ready"));
    assert_eq!(st["desired_pods"], json!(3));
    let after: BTreeSet<String> = f
        .pods("a1")
        .await
        .iter()
        .map(|p| p["image"].as_str().unwrap().to_string())
        .collect();
    assert_eq!(after, digests, "the same digest comes back");
    assert!(
        f.pods("a1")
            .await
            .iter()
            .all(|p| p["status"] != json!("stopped")),
        "after the start no listed pod reads stopped"
    );
    assert_eq!(f.dep(&d1).await["state"], json!("ready"));
    assert_eq!(
        f.ids_by_slot("a2"),
        a2_before,
        "starting a1 touched a2's containers"
    );
}

/// COR-035 [B]: a stopped app keeps `desired_pods` (the declaration's count), which is how a
/// reader tells "stopped" from "scaled to zero". Negative control: the app is declared at 3 and
/// the assertion is on that value after the containers are gone.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor035_stopped_app_status_keeps_desired_pods() {
    let f = Rt::start(3, 1, 0).await;
    let d = f.deploy(svc("keep", "fixture/keep:1", 3)).await;
    f.wait_ready(&d, 90).await;
    f.api().app_action("keep", "stop").await.ok();
    let r = &f;
    wait_for(SHORT, "stopped with no container", || async move {
        r.status("keep").await["running_pods"] == json!(0) && r.ctrs("keep").is_empty()
    })
    .await;
    let st = f.status("keep").await;
    assert_eq!(st["stopped"], json!(true));
    assert_eq!(
        st["desired_pods"],
        json!(3),
        "COR-035: `desired_pods` keeps its value while the app is stopped: {st}"
    );
}

/// COR-035 [B] (what the pod list shows after a stop, sampled): three pods on three machines are
/// stopped; from the stop's answer for 30 s the pod list, the containers of the fake Docker and
/// `AppStatus.stopped` are read every 250 ms and the changes are printed as a timeline. v2.md §9
/// (`stopped`): every pod listed after the stop reads `stopped` (never `ready`, `draining` or
/// `pending`: a stopped app wants no pod), the containers are gone within the 30 s, and the list
/// then empties and stays empty ("then it is no longer listed"). Negative control: the pods are
/// three `ready` pods before the stop, so the sampling does see a change; an empty list from the
/// first sample on would satisfy "every listed pod is stopped", so `stopped` must have been
/// listed at least once (sampled every 40 ms for the first 5 s); a pod that stayed `draining` or
/// `stopped` for the 30 s fails the emptiness assertion.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor035_the_pod_list_after_a_stop_settles_to_stopped_and_stays() {
    let f = Rt::start(5, 3, 0).await;
    let d = f.deploy(svc("stp", "fixture/stp:1", 3)).await;
    f.wait_ready(&d, 90).await;
    let ready_before = f.pods("stp").await;
    assert_eq!(ready_before.len(), 3);
    assert!(
        ready_before.iter().all(|p| p["status"] == json!("ready")),
        "control: {}",
        summary(&ready_before)
    );
    let t0 = Instant::now();
    f.api().app_action("stp", "stop").await.ok();
    let mut timeline: Vec<String> = Vec::new();
    let mut last = String::new();
    let mut seen: BTreeSet<String> = BTreeSet::new();
    let mut containers_gone: Option<Duration> = None;
    let mut emptied: Option<Duration> = None;
    let mut regressions = 0;
    let mut lag = Duration::ZERO;
    while t0.elapsed() < secs_(30) {
        let pods = f.pods("stp").await;
        let ctrs = f.ctrs("stp").len();
        let st = f.status("stp").await;
        let mut statuses: Vec<String> = pods
            .iter()
            .map(|p| p["status"].as_str().unwrap_or("?").to_string())
            .collect();
        statuses.sort();
        if t0.elapsed() >= STOP_LAG || pods.iter().all(|p| p["status"] == json!("stopped")) {
            seen.extend(statuses.iter().cloned());
        }
        let line = format!(
            "pods [{}] containers {ctrs} stopped={} running_pods={} desired_pods={} pending_pods={}",
            statuses.join(","),
            st["stopped"],
            st["running_pods"],
            st["desired_pods"],
            st["pending_pods"]
        );
        if line != last {
            timeline.push(format!("{:>6.2}s {line}", t0.elapsed().as_secs_f64()));
            last = line;
        }
        if ctrs == 0 && containers_gone.is_none() {
            containers_gone = Some(t0.elapsed());
        }
        if pods.iter().any(|p| p["status"] != json!("stopped")) {
            if t0.elapsed() < STOP_LAG {
                lag = t0.elapsed();
            } else {
                panic!(
                    "a pod of a stopped app reads something else than `stopped`:\n  {}",
                    timeline.join("\n  ")
                );
            }
        }
        match (pods.is_empty(), emptied) {
            (true, None) => emptied = Some(t0.elapsed()),
            (false, Some(_)) => {
                emptied = None;
                regressions += 1;
            }
            _ => {}
        }
        // The first seconds are sampled fast, so a short `stopped` window is not missed.
        let nap = if t0.elapsed() < secs_(5) { 40 } else { 250 };
        tokio::time::sleep(Duration::from_millis(nap)).await;
    }
    eprintln!(
        "COR-035 pod list after a stop of 3 pods on 3 machines (a pod not yet `stopped` for {lag:?} \
         after the stop's answer, containers gone at {containers_gone:?}, \
         list empty at {emptied:?}, regressions {regressions}):\n  {}",
        timeline.join("\n  ")
    );
    assert_eq!(
        seen,
        BTreeSet::from(["stopped".to_string()]),
        "the statuses listed after the stop (an empty list is not enough: `stopped` must be listed \
         while the pods are released): {seen:?}\n  {}",
        timeline.join("\n  ")
    );
    assert!(
        containers_gone.is_some(),
        "a container is left 30 s after the stop"
    );
    assert!(
        emptied.is_some(),
        "after 30 s a pod of the stopped app is still listed:\n  {}",
        timeline.join("\n  ")
    );
    assert_eq!(regressions, 0, "the list had pods again after it was empty");
}

/// v2.md §11.2, §5: `status`, `pods` and `logs` of an app that does not exist are `not_found`;
/// a read-scope key may read all three of an app that does; `pods` pages by id (`limit`,
/// `next_page_token`) and the pages together hold every pod once, in id order. Negative
/// control: the paging half asserts there is more than one page.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor209_unknown_app_is_not_found_read_key_reads_and_pods_page_by_id() {
    let f = Rt::start(4, 1, 0).await;
    let d = f.deploy(svc("pg", "fixture/pg:1", 5)).await;
    f.wait_ready(&d, 90).await;
    let api = f.api();
    for path in [
        "/v2/apps/ghost/status",
        "/v2/apps/ghost/pods",
        "/v2/apps/ghost/logs",
    ] {
        api.get(path).await.expect_error(404, "not_found");
    }
    let read = scoped_credential(&f.c, 0, "read").await;
    let reader = V2::node_tls(&f.c, 0, Some(&read));
    for path in ["/v2/apps/pg/status", "/v2/apps/pg/pods", "/v2/apps/pg/logs"] {
        let r = reader.get(path).await;
        assert_eq!(r.status, 200, "a read key reads {path}: {}", r.summary());
    }
    let all = ids(&f.pods("pg").await);
    assert_eq!(all.len(), 5);
    let mut got: Vec<String> = Vec::new();
    let mut token: Option<String> = None;
    let mut pages = 0;
    loop {
        let mut q = vec![("limit", "2".to_string())];
        if let Some(t) = &token {
            q.push(("page_token", t.clone()));
        }
        let qs: Vec<(&str, &str)> = q.iter().map(|(k, v)| (*k, v.as_str())).collect();
        let page = api
            .call("GET", "/v2/apps/pg/pods")
            .queries(&qs)
            .send()
            .await
            .ok();
        let items = page["items"].as_array().unwrap();
        assert!(items.len() <= 2, "limit=2 gave {} items", items.len());
        got.extend(items.iter().map(|p| p["id"].as_str().unwrap().to_string()));
        pages += 1;
        match page["next_page_token"].as_str() {
            Some(t) if !t.is_empty() => token = Some(t.to_string()),
            _ => break,
        }
        assert!(pages < 10, "paging does not end");
    }
    assert!(
        pages >= 3,
        "five pods at two per page are three pages, got {pages}"
    );
    assert_eq!(got, all, "pages hold every pod once, in id order");
}

/// COR-127 (the pod half), v2.md §9 `Pod.cpu_usage` and `memory_usage`: the usage fields of a
/// ready pod show the latest sample the runtime reports (here 250 millicores and 16 MiB) within
/// 60 s, and a pod that is not running shows none. Negative control: the sample is 250 millicores
/// only for slot 0; slot 1 reports the fake's default (0), so a pod view that reported the same
/// value for every pod fails.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor127_pod_usage_fields_show_the_latest_sample() {
    let f = Rt::start(5, 1, 0).await;
    f.c.world.set_cpu("use/main/0", 250);
    let d = f.deploy(svc("use", "fixture/use:1", 2)).await;
    f.wait_ready(&d, 90).await;
    let r = &f;
    let pods = wait_until(secs_(60), "pod 0 shows 0.25 cores", || async move {
        let pods = r.pods("use").await;
        let p = pod_of_slot(&pods, 0)?;
        (p["cpu_usage"]
            .as_f64()
            .is_some_and(|c| (c - 0.25).abs() < 1e-9))
        .then_some(pods)
    })
    .await;
    let p0 = pod_of_slot(&pods, 0).unwrap();
    assert_eq!(p0["memory_usage"], json!(16 * 1024 * 1024), "{p0}");
    let p1 = pod_of_slot(&pods, 1).unwrap();
    assert_ne!(
        p1["cpu_usage"].as_f64(),
        Some(0.25),
        "slot 1 has its own sample: {p1}"
    );
}

// ═════════════════════════════ readiness ═════════════════════════════

/// COR-212 [B] (4): a pod that has not passed its ready probe is not ready: it is not counted
/// by `ready_pods`, not in `<app>.internal` on any controller and the deployment is not ready,
/// although its container runs for the whole 12 s; once the probe passes it is ready, in DNS
/// within a few seconds, and the deployment is ready. Negative control: the same pods before and
/// after the probe flips differ only in the probe, so each "not ready" assertion fails on a
/// build that takes "container started" for ready.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor212_pod_is_not_ready_and_not_in_dns_until_its_probe_passes() {
    let f = Rt::start(6, 3, 0).await;
    let v = f.digest("fixture/gate:1");
    f.health(&v, false, true);
    let dep = f.deploy(svc("gate", "fixture/gate:1", 2)).await;
    let r = &f;
    wait_for(SHORT, "two pods running", || async move {
        r.status("gate").await["running_pods"] == json!(2)
    })
    .await;
    let start = Instant::now();
    while start.elapsed() < secs_(12) {
        let pods = f.pods("gate").await;
        assert!(
            pods.iter().all(|p| p["ready"] == json!(false)),
            "{}",
            summary(&pods)
        );
        assert_eq!(f.status("gate").await["ready_pods"], json!(0));
        assert_ne!(f.dep(&dep).await["state"], json!("ready"));
        for i in 0..3 {
            assert!(
                f.dns(i, "gate").unwrap_or_default().is_empty(),
                "an unready pod is in DNS on node {i}: {:?}",
                f.dns(i, "gate")
            );
        }
        tokio::time::sleep(Duration::from_millis(500)).await;
    }
    assert_eq!(f.ctrs("gate").len(), 2, "the containers ran the whole time");

    f.health(&v, true, true);
    f.wait_ready(&dep, 60).await;
    let pods = f.pods("gate").await;
    assert_eq!(ready_ids(&pods).len(), 2);
    let flipped = Instant::now();
    f.wait_dns("gate", &ready_addrs(&pods), 30).await;
    eprintln!(
        "gate.internal complete {:?} after the deployment was ready",
        flipped.elapsed()
    );
}

/// COR-040, COR-212 (6): a pod whose container runs but whose ready probe fails reports
/// `running` (v2.md §9: `running` is "container up, ready probe not passing"; `starting` is
/// the container being created and started), not `starting` and not `ready`. Negative control:
/// the pod becomes `ready` once the probe passes, so the status is not stuck.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor040_container_up_with_failing_ready_probe_reports_running() {
    let f = Rt::start(7, 1, 0).await;
    let v = f.digest("fixture/up:1");
    f.health(&v, false, true);
    let dep = f.deploy(svc("up", "fixture/up:1", 1)).await;
    let r = &f;
    wait_for(SHORT, "the container runs", || async move {
        r.ctrs("up").len() == 1
    })
    .await;
    tokio::time::sleep(secs_(5)).await;
    let pods = f.pods("up").await;
    assert_eq!(pods.len(), 1);
    assert_eq!(
        pods[0]["status"],
        json!("running"),
        "COR-040: the container is up and the probe fails: {}",
        pods[0]
    );
    f.health(&v, true, true);
    f.wait_ready(&dep, 60).await;
    assert_eq!(f.pods("up").await[0]["status"], json!("ready"));
}

/// COR-212 [B] (2), (5): a pod whose ready probe fails while its live probe passes leaves
/// `ready_pods` and `<app>.internal` but is not restarted (no stop, no second start of its
/// container); fewer than 3 consecutive failures leave it ready (a 6 s blip changes nothing);
/// when the probe passes again it is ready and back in DNS. Negative control: the blip phase
/// asserts the pod stays ready under 2 failures, so a build that flips on the first failure
/// fails; the sustained phase asserts the flip does happen.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor212_failing_ready_probe_pulls_a_pod_from_traffic_without_restarting_it() {
    let f = Rt::start(8, 3, 0).await;
    let dep = f.deploy(svc("flip", "fixture/flip:1", 3)).await;
    f.wait_ready(&dep, 90).await;
    let pods = f.pods("flip").await;
    let all = ready_addrs(&pods);
    f.wait_dns("flip", &all, 8).await;
    let slot1 = pod_of_slot(&pods, 1).unwrap().clone();
    let alloc = "flip/main/1";
    let (ctr, starts, stops) = (
        f.ctr_of(alloc).unwrap(),
        f.starts_of(alloc),
        f.stops_of(alloc),
    );
    assert_eq!(starts, 1);

    // A blip: at most two failed probes, the pod stays ready.
    f.health(alloc, false, true);
    let blip = Instant::now();
    while blip.elapsed() < secs_(6) {
        let p = f.pods("flip").await;
        assert_eq!(
            pod_of_slot(&p, 1).unwrap()["ready"],
            json!(true),
            "fewer than 3 consecutive failures left the pod unready"
        );
        tokio::time::sleep(Duration::from_millis(300)).await;
    }
    f.health(alloc, true, true);
    tokio::time::sleep(secs_(6)).await;
    assert_eq!(
        pod_of_slot(&f.pods("flip").await, 1).unwrap()["ready"],
        json!(true)
    );

    // Sustained failure: out of traffic, still running.
    f.health(alloc, false, true);
    let r = &f;
    let st = wait_until(secs_(60), "the pod leaves ready_pods", || async move {
        let s = r.status("flip").await;
        (s["ready_pods"] == json!(2)).then_some(s)
    })
    .await;
    assert_eq!(st["running_pods"], json!(3));
    let pods = f.pods("flip").await;
    let sick = pod_of_slot(&pods, 1).unwrap();
    assert_eq!(sick["id"], slot1["id"], "the pod is not replaced");
    assert_eq!(sick["ready"], json!(false));
    let rest: Vec<String> = ready_addrs(&pods);
    assert_eq!(rest.len(), 2);
    assert!(!rest.contains(&slot1["addresses"][0].as_str().unwrap().to_string()));
    f.wait_dns("flip", &rest, 8).await;
    tokio::time::sleep(secs_(25)).await;
    assert_eq!(
        f.ctr_of(alloc).unwrap(),
        ctr,
        "the container was restarted for a ready failure"
    );
    assert_eq!(f.starts_of(alloc), starts);
    assert_eq!(f.stops_of(alloc), stops);

    // Back.
    f.health(alloc, true, true);
    f.wait_ready_pods("flip", 3, 60).await;
    f.wait_dns("flip", &all, 8).await;
    assert_eq!(f.starts_of(alloc), starts, "still the same process");
}

/// COR-212 [B] (5): an app without `health` is checked by a TCP connect to its port for both
/// purposes: a pod whose port does not answer is not ready and gets no DNS entry, a pod whose
/// port answers is ready. The fake answers a TCP probe with `ready && live`. Negative control:
/// the same pod is first held closed (never ready for 8 s) and then opened (ready), so the
/// check can both fail and pass.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor212_app_without_a_health_path_is_checked_by_a_tcp_connect() {
    let f = Rt::start(9, 1, 0).await;
    let v = f.digest("fixture/tcp:1");
    f.health(&v, false, false);
    let dep = f.deploy(svc_tcp("tcp", "fixture/tcp:1", 1)).await;
    let r = &f;
    wait_for(SHORT, "container runs", || async move {
        r.ctrs("tcp").len() == 1
    })
    .await;
    tokio::time::sleep(secs_(8)).await;
    let pods = f.pods("tcp").await;
    assert_eq!(
        pods[0]["ready"],
        json!(false),
        "a closed port is not ready: {}",
        pods[0]
    );
    assert!(f.dns(0, "tcp").unwrap_or_default().is_empty());
    f.health(&v, true, true);
    f.wait_ready(&dep, 60).await;
    let pods = f.pods("tcp").await;
    f.wait_dns("tcp", &ready_addrs(&pods), 8).await;
}

// ═════════════════════════════ liveness ═════════════════════════════

/// COR-055, FT-203 (b) (d) [B]: a single-pod app whose live probe fails is restarted in place
/// (the process starts again, same machine, address, slot, generation and pod id; the old process
/// is stopped first); in a three-pod app only the failing pod is restarted and the other two keep
/// their processes. Both restarted pods become ready again once the probe passes. Negative
/// control: a healthy app (`ctl`) and the healthy slots of `trio` keep their start counts, so a
/// build that restarts everything fails.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor055_failing_liveness_restarts_the_failing_pod_in_place_and_leaves_the_others() {
    let f = Rt::start(0, 3, 0).await;
    let d1 = f.deploy(svc("solo", "fixture/solo:1", 1)).await;
    let d2 = f.deploy(svc("trio", "fixture/trio:1", 3)).await;
    let d3 = f.deploy(svc("ctl", "fixture/ctl:1", 1)).await;
    for d in [&d1, &d2, &d3] {
        f.wait_ready(d, 90).await;
    }
    let solo = f.ctr_of("solo/main/0").unwrap();
    let trio2 = f.ctr_of("trio/main/2").unwrap();
    let ids_before = (ids(&f.pods("solo").await), ids(&f.pods("trio").await));
    let others: Vec<(String, Ctr, usize)> = ["trio/main/0", "trio/main/1", "ctl/main/0"]
        .iter()
        .map(|a| (a.to_string(), f.ctr_of(a).unwrap(), f.starts_of(a)))
        .collect();

    f.health("solo/main/0", true, false);
    f.health("trio/main/2", true, false);
    let r = &f;
    wait_for(
        secs_(150),
        "both failing pods were started again",
        || async move { r.starts_of("solo/main/0") >= 2 && r.starts_of("trio/main/2") >= 2 },
    )
    .await;
    // Stop failing at once, so the new processes do not fail a second time.
    f.health("solo/main/0", true, true);
    f.health("trio/main/2", true, true);

    for (alloc, before) in [("solo/main/0", &solo), ("trio/main/2", &trio2)] {
        assert_eq!(f.starts_of(alloc), 2, "{alloc} restarted exactly once");
        assert!(
            f.stops_of(alloc) >= 1,
            "{alloc}: the old process was stopped first"
        );
        let now = f.ctr_of(alloc).unwrap();
        assert_eq!(now.machine, before.machine, "{alloc} stays on its machine");
        assert_eq!(now.ip, before.ip, "{alloc} keeps its address");
        assert_eq!(now.generation, before.generation);
        assert!(
            now.started_at > before.started_at,
            "{alloc}: the process start time did not move"
        );
    }
    for (alloc, before, starts) in &others {
        assert_eq!(&f.ctr_of(alloc).unwrap(), before, "{alloc} was touched");
        assert_eq!(f.starts_of(alloc), *starts, "{alloc} was restarted");
    }
    assert_eq!(
        (ids(&f.pods("solo").await), ids(&f.pods("trio").await)),
        ids_before,
        "a health restart keeps the pod ids (same allocation)"
    );
    f.wait_ready_pods("solo", 1, 60).await;
    f.wait_ready_pods("trio", 3, 60).await;
    assert_eq!(f.pods("trio").await.len(), 3);
}

/// FT-203 (a) [B], DECISIONS 11: when every pod of a multi-pod app fails the live probe at the
/// same time, they are pulled from traffic and left running: after 55 s (longer than the three
/// failed 10 s checks) no process was stopped or started again, no pod is ready, DNS is empty;
/// when the failure clears they are ready again within 40 s with the same processes. Negative
/// control: a build that restarts failing pods one by one restarts at least two of the three in
/// that window, which the start counts show.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft203_every_pod_failing_liveness_together_is_pulled_from_traffic_and_left_running() {
    let f = Rt::start(1, 3, 0).await;
    let dep = f.deploy(svc("hold", "fixture/hold:1", 3)).await;
    f.wait_ready(&dep, 90).await;
    let allocs = ["hold/main/0", "hold/main/1", "hold/main/2"];
    let before: Vec<Ctr> = allocs.iter().map(|a| f.ctr_of(a).unwrap()).collect();
    f.health("hold/main/", true, false);
    tokio::time::sleep(secs_(55)).await;
    for (a, b) in allocs.iter().zip(&before) {
        assert_eq!(
            f.starts_of(a),
            1,
            "{a} was started again while every pod failed"
        );
        assert_eq!(f.stops_of(a), 0, "{a} was stopped while every pod failed");
        assert_eq!(&f.ctr_of(a).unwrap(), b);
    }
    let pods = f.pods("hold").await;
    assert_eq!(pods.len(), 3);
    assert!(
        pods.iter().all(|p| p["ready"] == json!(false)),
        "pods failing liveness are pulled from traffic: {}",
        summary(&pods)
    );
    assert_eq!(f.status("hold").await["ready_pods"], json!(0));
    assert!(f.dns(0, "hold").unwrap_or_default().is_empty());
    f.health("hold/main/", true, true);
    f.wait_ready_pods("hold", 3, 40).await;
    for (a, b) in allocs.iter().zip(&before) {
        assert_eq!(
            &f.ctr_of(a).unwrap(),
            b,
            "{a} is the same process after the failure cleared"
        );
        assert_eq!(f.starts_of(a), 1);
    }
}

/// FT-203 (b) (d) [B], COR-055, DECISIONS 11 (timing): the live probe runs every 10 s and three
/// failures count. When one pod of the three-pod app `tri` (on three machines) and the pod of the
/// one-pod app `one` start failing at the same moment, `one` is restarted at once with its third
/// failure (20 to 30 s later, not later), while the `tri` pod is first pulled from traffic at its
/// third failure and restarted two liveness intervals after that (18 to 23 s after it left
/// traffic), and the other two `tri` pods are ready in every sample until then and are never
/// touched; a healthy one-pod app (`ctl`) keeps its process. Negative control: the same loop
/// reads the pulled moment and the restart moment of `tri` apart (a build that restarted
/// at the third failure would read them together), and `one` and `tri` go through the same
/// failures, so the difference of their restart times is the rule.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft203_a_one_pod_app_is_restarted_at_once_and_one_failing_pod_of_three_after_two_intervals()
{
    let f = Rt::start(4, 3, 0).await;
    let d1 = f.deploy(svc("one", "fixture/one:1", 1)).await;
    let d3 = f.deploy(svc("tri", "fixture/tri:1", 3)).await;
    let d0 = f.deploy(svc("ctl", "fixture/ctl:1", 1)).await;
    for d in [&d1, &d3, &d0] {
        f.wait_ready(d, 90).await;
    }
    let tri_pods = f.pods("tri").await;
    let machines: BTreeSet<&str> = tri_pods
        .iter()
        .map(|p| p["machine_id"].as_str().unwrap())
        .collect();
    assert_eq!(
        machines.len(),
        3,
        "tri's pods share a machine: {}",
        summary(&tri_pods)
    );
    let (one, sick, well0, well2, ctl) = (
        "one/main/0",
        "tri/main/1",
        "tri/main/0",
        "tri/main/2",
        "ctl/main/0",
    );
    let untouched: Vec<(&str, Ctr)> = [well0, well2, ctl]
        .iter()
        .map(|a| (*a, f.ctr_of(a).unwrap()))
        .collect();
    assert_eq!((f.starts_of(one), f.starts_of(sick)), (1, 1));

    f.health(one, true, false);
    f.health(sick, true, false);
    let t0 = Instant::now();
    let (mut one_at, mut pulled_at, mut sick_at) = (None, None, None);
    while one_at.is_none() || sick_at.is_none() {
        let now = t0.elapsed();
        assert!(
            now < secs_(120),
            "restarts not seen in 120 s: one {one_at:?} pulled {pulled_at:?} sick {sick_at:?}"
        );
        let pods = f.pods("tri").await;
        if sick_at.is_none() {
            for slot in [0u32, 2] {
                assert_eq!(
                    pod_of_slot(&pods, slot).unwrap()["ready"],
                    json!(true),
                    "at {now:?} slot {slot} left traffic: {}",
                    summary(&pods)
                );
            }
        }
        if pulled_at.is_none() && pod_of_slot(&pods, 1).is_some_and(|p| p["ready"] == json!(false))
        {
            pulled_at = Some(now);
        }
        if one_at.is_none() && f.starts_of(one) >= 2 {
            one_at = Some(now);
            f.health(one, true, true);
        }
        if sick_at.is_none() && f.starts_of(sick) >= 2 {
            sick_at = Some(now);
            f.health(sick, true, true);
        }
        tokio::time::sleep(Duration::from_millis(200)).await;
    }
    let (one_at, pulled_at, sick_at) = (
        one_at.unwrap(),
        pulled_at.expect("pulled"),
        sick_at.unwrap(),
    );
    eprintln!(
        "FT-203: one-pod app restarted {:.1}s after the failures began; tri's pod left traffic at {:.1}s and was restarted at {:.1}s",
        one_at.as_secs_f64(),
        pulled_at.as_secs_f64(),
        sick_at.as_secs_f64()
    );
    let secs = |d: Duration| d.as_secs_f64();
    assert!(
        (19.5..=33.0).contains(&secs(one_at)),
        "the one-pod app was restarted at {one_at:?} (three failures of 10 s apart: 20 to 30 s)"
    );
    assert!(
        (19.5..=33.5).contains(&secs(pulled_at)),
        "the tri pod left traffic at {pulled_at:?}"
    );
    let out_for = sick_at.saturating_sub(pulled_at);
    assert!(
        (18.0..=23.0).contains(&secs(out_for)),
        "the tri pod was restarted {out_for:?} after it left traffic (two liveness intervals: 20 s)"
    );
    assert_eq!((f.starts_of(one), f.starts_of(sick)), (2, 2));
    for (alloc, before) in &untouched {
        assert_eq!(&f.ctr_of(alloc).unwrap(), before, "{alloc} was touched");
        assert_eq!(f.starts_of(alloc), 1, "{alloc} was restarted");
    }
    assert_eq!(
        ids(&f.pods("tri").await),
        ids(&tri_pods),
        "a health restart keeps the pod ids"
    );
    f.wait_ready_pods("tri", 3, 60).await;
    f.wait_ready_pods("one", 1, 60).await;
}

/// FT-203 (a) [B], DECISIONS 11: three pods of one app on three machines all fail the live
/// probe: each pulls itself from traffic and none is restarted (no stop, no second start) while
/// no other pod serves, 25 s after the last one left traffic; when one of them passes again it is
/// back in traffic and the two that are still failing are restarted, once each, because another
/// pod now serves; the pod that recovered keeps its process. The three machines see each other's
/// state only through the committed view, so this is the rule across machines. Negative control:
/// the restart of the two is asserted after the hold, so a build that never restarts (or always
/// does) fails one of the two halves.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft203_pods_on_three_machines_stay_out_while_none_serves_and_restart_once_one_serves_again()
{
    let f = Rt::start(2, 3, 0).await;
    let d = f.deploy(svc("mix", "fixture/mix:1", 3)).await;
    f.wait_ready(&d, 90).await;
    let pods = f.pods("mix").await;
    let machines: BTreeSet<&str> = pods
        .iter()
        .map(|p| p["machine_id"].as_str().unwrap())
        .collect();
    assert_eq!(
        machines.len(),
        3,
        "mix's pods share a machine: {}",
        summary(&pods)
    );
    let allocs = ["mix/main/0", "mix/main/1", "mix/main/2"];
    let before: Vec<Ctr> = allocs.iter().map(|a| f.ctr_of(a).unwrap()).collect();

    f.health("mix/main/", true, false);
    let r = &f;
    wait_for(
        secs_(60),
        "all three pods are out of traffic",
        || async move {
            let p = r.pods("mix").await;
            p.len() == 3 && p.iter().all(|x| x["ready"] == json!(false))
        },
    )
    .await;
    tokio::time::sleep(secs_(25)).await;
    for (a, b) in allocs.iter().zip(&before) {
        assert_eq!(f.starts_of(a), 1, "{a} was restarted while no pod served");
        assert_eq!(f.stops_of(a), 0, "{a} was stopped while no pod served");
        assert_eq!(&f.ctr_of(a).unwrap(), b);
    }
    assert_eq!(f.status("mix").await["ready_pods"], json!(0));

    // Slot 0 passes again; the other two keep failing.
    f.health("mix/main/0", true, true);
    wait_until(secs_(45), "slot 0 serves again", || async move {
        let p = r.pods("mix").await;
        pod_of_slot(&p, 0)
            .is_some_and(|x| x["ready"] == json!(true))
            .then_some(())
    })
    .await;
    wait_for(
        secs_(75),
        "slots 1 and 2 were started again",
        || async move { r.starts_of("mix/main/1") >= 2 && r.starts_of("mix/main/2") >= 2 },
    )
    .await;
    f.health("mix/main/", true, true);
    tokio::time::sleep(secs_(3)).await;
    assert_eq!(
        f.starts_of("mix/main/0"),
        1,
        "the pod that recovered was restarted"
    );
    assert_eq!(&f.ctr_of("mix/main/0").unwrap(), &before[0]);
    assert_eq!(f.starts_of("mix/main/1"), 2);
    assert_eq!(f.starts_of("mix/main/2"), 2);
    f.wait_ready_pods("mix", 3, 60).await;
    assert_eq!(ids(&f.pods("mix").await), ids(&pods));
}

/// COR-056 [B], DECISIONS 11: a pod that never passes any probe is not restarted by liveness
/// while it starts: after 45 s (longer than the 30 s of three live failures) its process was
/// neither stopped nor started again and it is not ready; when it then becomes healthy it
/// becomes ready on that same process. The 5-minute end of the window is not covered (a
/// constant nothing shortens). Negative control: the pod's probes fail with `live == false`
/// during the window, so a liveness rule that applied from process start would have restarted
/// it (COR-055's test shows that rule restarts within about 40 s).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor056_a_pod_that_never_passes_a_probe_is_not_restarted_while_it_starts() {
    let f = Rt::start(2, 1, 0).await;
    let v = f.digest("fixture/slow:1");
    f.health(&v, false, false);
    let dep = f.deploy(svc("slow", "fixture/slow:1", 1)).await;
    let r = &f;
    wait_for(SHORT, "the container runs", || async move {
        r.ctrs("slow").len() == 1
    })
    .await;
    let ctr = f.ctr_of("slow/main/0").unwrap();
    tokio::time::sleep(secs_(45)).await;
    assert_eq!(
        f.starts_of("slow/main/0"),
        1,
        "restarted during the start-up window"
    );
    assert_eq!(f.stops_of("slow/main/0"), 0);
    assert_eq!(f.ctr_of("slow/main/0").unwrap(), ctr);
    assert_eq!(f.pods("slow").await[0]["ready"], json!(false));
    f.health(&v, true, true);
    f.wait_ready(&dep, 60).await;
    assert_eq!(
        f.ctr_of("slow/main/0").unwrap(),
        ctr,
        "ready on the same process"
    );
}

// ═════════════════════════════ crashes and pulls ═════════════════════════════

/// FT-010, COR-103 (the restart half): a container that dies (killed from outside, exit 137) is
/// started again on its machine, same allocation: exactly one container runs, the pod id and
/// address are the same, the pod shows the exit in `Pod.message`, and the leader committed one
/// `pod.failed` whose `exit_code` is 137. Negative control: the process start count is 1 before
/// and 2 after; a build that never restarts exited containers fails the wait.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft010_a_container_that_dies_is_started_again_as_the_same_pod() {
    let f = Rt::start(3, 1, 0).await;
    let dep = f.deploy(svc("die2", "fixture/die2:1", 1)).await;
    f.wait_ready(&dep, 90).await;
    let pod = f.pods("die2").await[0].clone();
    let cursor = f.cursor().await;
    assert_eq!(f.starts_of("die2/main/0"), 1);
    assert_eq!(f.c.world.crash("die2/main/0"), 1);
    let r = &f;
    wait_for(SHORT, "started again", || async move {
        r.starts_of("die2/main/0") == 2
    })
    .await;
    wait_for(SHORT, "the pod shows the exit", || async move {
        r.pods("die2").await[0]["message"]
            .as_str()
            .is_some_and(|m| m.contains("137"))
    })
    .await;
    let after = f.pods("die2").await;
    assert_eq!(after.len(), 1);
    assert_eq!(
        after[0]["id"], pod["id"],
        "a restarted container is the same pod"
    );
    assert_eq!(after[0]["addresses"], pod["addresses"]);
    assert_eq!(f.ctrs("die2").len(), 1, "exactly one container");
    let ev = f.api().events_after(cursor, &["pod.*"]).await;
    let failed: Vec<&Value> = ev
        .iter()
        .filter(|e| e["type"] == json!("pod.failed"))
        .collect();
    assert_eq!(failed.len(), 1, "one pod.failed for one death: {ev:?}");
    assert_eq!(failed[0]["data"]["pod_id"], pod["id"]);
    assert_eq!(failed[0]["data"]["exit_code"], json!(137), "{}", failed[0]);
}

/// FT-010, FT-016 (container half), COR-103: after the container that died is started again
/// the pod is ready again within 90 s, and a `pod.ready` for the same pod follows the
/// `pod.failed`. Negative control: the pod is `failed` and not ready until the restart.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft010_a_container_that_dies_is_started_again_and_the_pod_fails_then_recovers() {
    let f = Rt::start(3, 1, 0).await;
    let dep = f.deploy(svc("die", "fixture/die:1", 1)).await;
    f.wait_ready(&dep, 90).await;
    let pod = f.pods("die").await[0].clone();
    let cursor = f.cursor().await;
    assert_eq!(f.starts_of("die/main/0"), 1);
    assert_eq!(f.c.world.crash("die/main/0"), 1);
    let r = &f;
    wait_for(SHORT, "started again", || async move {
        r.starts_of("die/main/0") == 2
    })
    .await;
    // The exit has to show first: until then `ready_pods` is still the 1 of before the crash
    // and the wait below would return on it (as the `die2` test does; the message names the exit).
    wait_for(SHORT, "the pod shows the exit", || async move {
        r.pods("die").await[0]["message"]
            .as_str()
            .is_some_and(|m| m.contains("137"))
    })
    .await;
    f.wait_ready_pods("die", 1, 90).await;
    let after = f.pods("die").await;
    assert_eq!(after.len(), 1);
    assert_eq!(
        after[0]["id"], pod["id"],
        "a restarted container is the same pod"
    );
    assert_eq!(after[0]["addresses"], pod["addresses"]);
    assert_eq!(f.ctrs("die").len(), 1, "exactly one container");
    let ev = f.api().events_after(cursor, &["pod.*"]).await;
    let failed: Vec<&Value> = ev
        .iter()
        .filter(|e| e["type"] == json!("pod.failed"))
        .collect();
    assert_eq!(failed.len(), 1, "one pod.failed for one death: {ev:?}");
    assert_eq!(failed[0]["data"]["pod_id"], pod["id"]);
    assert_eq!(failed[0]["data"]["exit_code"], json!(137), "{}", failed[0]);
    assert!(
        ev.iter()
            .any(|e| e["type"] == json!("pod.ready") && e["data"]["pod_id"] == pod["id"]),
        "pod.ready after the restart: {ev:?}"
    );
}

/// FT-010: a container that keeps exiting is restarted with back-off (the gaps between its
/// starts grow to the cap and never beyond it) and the pod shows the count: `Pod.message` reads
/// "container exited with code 3 (N exits)" with N growing past 3. The test config caps the
/// back-off at 800 ms. Negative control: the first and the last gap are compared, so a constant
/// delay (no back-off) fails; the cap is asserted so an unbounded delay fails.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft010_a_crash_looping_container_is_restarted_with_growing_back_off_and_counted() {
    let f = Rt::start(4, 1, 0).await;
    let v = f.digest("fixture/loopy:1");
    f.c.world.exit_after(&v, 3, Duration::from_millis(400));
    f.deploy(svc("loopy", "fixture/loopy:1", 1)).await;
    let mut max_exits = 0u32;
    let mut message = String::new();
    let start = Instant::now();
    while start.elapsed() < secs_(14) {
        for p in f.pods("loopy").await {
            if let Some(m) = p["message"].as_str() {
                if let Some(n) = m
                    .split('(')
                    .nth(1)
                    .and_then(|t| t.split(' ').next())
                    .and_then(|n| n.parse::<u32>().ok())
                {
                    max_exits = max_exits.max(n);
                }
                message = m.to_string();
            }
        }
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
    assert!(
        message.contains("exited with code 3"),
        "Pod.message: {message:?}"
    );
    assert!(
        max_exits >= 4,
        "the pod does not count its exits (saw {max_exits}): {message:?}"
    );
    let starts: Vec<Instant> =
        f.c.world
            .calls()
            .iter()
            .filter(|c| c.op == support::Op::Start && c.alloc.as_deref() == Some("loopy/main/0"))
            .map(|c| c.at)
            .collect();
    assert!(starts.len() >= 6, "only {} starts in 14 s", starts.len());
    let gaps: Vec<f64> = starts
        .windows(2)
        .map(|w| (w[1] - w[0]).as_secs_f64())
        .collect();
    let (first, last) = (gaps[0], *gaps.last().unwrap());
    assert!(
        last >= first + 0.25,
        "the gaps do not grow: first {first:.2}s last {last:.2}s of {gaps:?}"
    );
    let cap = gaps.iter().cloned().fold(0.0, f64::max);
    assert!(
        cap <= 3.0,
        "a gap of {cap:.2}s exceeds the back-off cap: {gaps:?}"
    );
}

/// FT-010, FT-011 [B], EDGE-203, COR-103: an image that cannot be pulled on a machine shows the
/// reason (the pod is `failed`, its message and the app status and deployment messages say
/// "pull failed"); the machine retries in place (many pull attempts, the pod keeps its machine,
/// no second `pod.scheduled`); the leader commits one `pod.failed` per pod, not one per attempt,
/// with `exit_code` null; and when the pull works again the pod becomes ready with no action,
/// as the same pod. Negative control: a retry-less build shows one pull attempt per pod and the
/// recovery step times out.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft010_an_unpullable_image_shows_its_reason_retries_in_place_and_recovers() {
    let f = Rt::start(5, 3, 0).await;
    let v = f.digest("fixture/bad:1");
    f.c.world.fail_pulls(&v, u32::MAX);
    let cursor = f.cursor().await;
    let dep = f.deploy(svc("bad", "fixture/bad:1", 3)).await;
    let r = &f;
    let pods = wait_until(secs_(40), "three pods show a pull failure", || async move {
        let p = r.pods("bad").await;
        (p.len() == 3
            && p.iter().all(|x| {
                x["status"] == json!("failed")
                    && x["message"].as_str().is_some_and(|m| m.contains("pull"))
            }))
        .then_some(p)
    })
    .await;
    for p in &pods {
        assert_pod_shape(p);
        assert_eq!(p["ready"], json!(false));
        assert!(
            p["message"].as_str().unwrap().contains("pull failed"),
            "the reason is the pull: {p}"
        );
    }
    let st = f.status("bad").await;
    assert_eq!(st["ready_pods"], json!(0));
    assert_eq!(
        st["running_pods"],
        json!(3),
        "failed pods keep their allocation: {st}"
    );
    assert_ne!(st["state"], json!("ready"));
    assert!(
        st["message"]
            .as_str()
            .is_some_and(|m| m.contains("pull failed")),
        "the app status names the reason: {st}"
    );
    let d = f.dep(&dep).await;
    assert_ne!(d["state"], json!("ready"), "{d}");
    assert!(
        d["message"]
            .as_str()
            .is_some_and(|m| m.contains("pull failed"))
            || d["apps"][0]["message"]
                .as_str()
                .is_some_and(|m| m.contains("pull failed")),
        "the deployment does not hang silently: {d}"
    );
    let placed: Vec<(String, String)> = pods
        .iter()
        .map(|p| {
            (
                p["id"].as_str().unwrap().into(),
                p["machine_id"].as_str().unwrap().into(),
            )
        })
        .collect();
    let pulls_then =
        f.c.world
            .calls()
            .iter()
            .filter(|c| matches!(&c.op, support::Op::Pull(i) if i.contains("fixture/bad")))
            .count();
    tokio::time::sleep(secs_(6)).await;
    let pulls_now =
        f.c.world
            .calls()
            .iter()
            .filter(|c| matches!(&c.op, support::Op::Pull(i) if i.contains("fixture/bad")))
            .count();
    assert!(
        pulls_now >= pulls_then + 6,
        "the machines do not retry the pull ({pulls_then} -> {pulls_now} attempts)"
    );
    let again: Vec<(String, String)> = f
        .pods("bad")
        .await
        .iter()
        .map(|p| {
            (
                p["id"].as_str().unwrap().into(),
                p["machine_id"].as_str().unwrap().into(),
            )
        })
        .collect();
    assert_eq!(
        again, placed,
        "a bad image stays on the machine it was placed on"
    );
    let ev = f.api().events_after(cursor, &["pod.*"]).await;
    let count = |t: &str| ev.iter().filter(|e| e["type"] == json!(t)).count();
    assert_eq!(count("pod.scheduled"), 3, "no pod was placed again: {ev:?}");
    assert_eq!(
        count("pod.failed"),
        3,
        "one pod.failed per pod, not per attempt: {ev:?}"
    );
    for e in ev.iter().filter(|e| e["type"] == json!("pod.failed")) {
        assert_eq!(
            data_keys(e),
            keys(&[
                "pod_id",
                "app_id",
                "machine_id",
                "generation",
                "exit_code",
                "message"
            ])
        );
        assert_eq!(e["data"]["exit_code"], Value::Null);
        assert!(e["data"]["message"].as_str().unwrap().contains("pull"));
        assert_eq!(e["data"]["app_id"], json!("bad"));
    }

    f.c.world.clear_failures();
    f.wait_ready(&dep, 60).await;
    let after = f.pods("bad").await;
    let ids_after: Vec<(String, String)> = after
        .iter()
        .map(|p| {
            (
                p["id"].as_str().unwrap().into(),
                p["machine_id"].as_str().unwrap().into(),
            )
        })
        .collect();
    assert_eq!(ids_after, placed, "the same pods recovered");
    assert!(after.iter().all(|p| p["ready"] == json!(true)));
}

/// EDGE-203 [B]: a call the cluster cannot admit commits nothing. (a) A batch with one repeated
/// app id is `invalid` and leaves the cluster revision, the app list, the events and every
/// container as they were, wherever the offending element sits; (b) a deploy whose tag cannot be
/// resolved because the registry cannot be reached is `unavailable`, with the same nothing left
/// behind, and the same call commits once the registry is back. A tag that does not exist is
/// `edge203_a_tag_that_does_not_exist_commits_nothing_at_each_position_of_a_batch` below (the
/// fake registry answers `not_found` for the tags a test names).
/// Negative control: the same batches without the fault commit all their apps in one revision.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge203_a_deploy_that_cannot_be_admitted_commits_nothing() {
    let f = Rt::start(6, 3, 0).await;
    let api = f.api();
    let good = |n: &str| svc(n, &format!("fixture/{n}:1"), 1).build();
    let rev0 = f.revision().await;
    let cursor = f.cursor().await;
    let apps0 = api.list_apps().await.len();
    let containers0 = f.c.world.live_containers().len();

    for (i, batch) in [
        vec![good("e1"), good("e2"), good("e3"), good("e1")],
        vec![good("e1"), good("e1"), good("e3")],
        vec![good("e3"), good("e1"), good("e2"), good("e2")],
    ]
    .into_iter()
    .enumerate()
    {
        let r = api.deploy_batch(batch).await;
        let e = r.expect_error(400, "invalid");
        assert!(
            e.path.is_some(),
            "batch {i}: the error names the element: {e:?}"
        );
        assert_eq!(f.revision().await, rev0, "batch {i} committed a revision");
        assert_eq!(
            api.list_apps().await.len(),
            apps0,
            "batch {i} created an app"
        );
    }
    tokio::time::sleep(secs_(2)).await;
    assert_eq!(
        f.c.world.live_containers().len(),
        containers0,
        "a container was created"
    );
    assert!(
        api.events_after(cursor, &[]).await.is_empty(),
        "a refused call emitted events"
    );

    // The registry cannot be reached.
    for i in 0..3 {
        f.c.world.set_down(i, true);
    }
    let r = api
        .deploy_batch(vec![good("e1"), good("e2"), good("e3")])
        .await;
    assert_eq!(r.status, 503, "{}", r.summary());
    r.expect_error(503, "unavailable");
    for i in 0..3 {
        f.c.world.set_down(i, false);
    }
    assert_eq!(
        f.revision().await,
        rev0,
        "an unreachable registry committed a revision"
    );
    assert_eq!(api.list_apps().await.len(), apps0);
    assert!(api.events_after(cursor, &[]).await.is_empty());

    // Fixed: the same call commits, all in one revision.
    let dep = api
        .deploy_batch(vec![good("e1"), good("e2"), good("e3")])
        .await
        .ok();
    assert_eq!(
        dep["revision"],
        json!(rev0 + 1),
        "one revision for the batch: {dep}"
    );
    f.wait_ready(&dep, 90).await;
    assert_eq!(api.list_apps().await.len(), apps0 + 3);
}

/// EDGE-203 [B], the cause "a tag that does not exist" (v2.md §8: `invalid` at `pod_spec.image`,
/// naming the image). 3 controllers, the fake runtime and a fake registry that answers `not_found`
/// for the one tag the test names. A batch of 5 valid apps with the offending app placed first,
/// in the middle and last (each call sent through a different controller) is refused whole with
/// `400 invalid` at `apps[i].pod_spec.image`, the message naming the image; a full state dump
/// (revision, every app and its history, every `app.*` event) taken before and after is identical;
/// the runtime's start counter and the set of containers are unchanged; no event of any type
/// follows; no pod record of any app of the batch exists on any machine (none `Pending`) and no
/// app of the batch exists (`not_found`). The registry was asked about the tag. With the tag
/// existing, the same three batches commit all 5 apps each, one revision per batch.
/// Negative control: the dump taken after those commits differs from the one taken before (so the
/// comparison can fail), and the three revisions, 15 apps and their pods are there.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge203_a_tag_that_does_not_exist_commits_nothing_at_each_position_of_a_batch() {
    let f = Rt::start(9, 3, 0).await;
    let gone = "fixture/gone:1";
    f.c.world
        .set_image_missing(&format!("docker.io/{gone}"), true);
    // A batch of five valid apps, the one at `at` (when given) running the tag that does not exist.
    let batch = |p: &str, at: Option<usize>| -> Vec<Value> {
        (0..5)
            .map(|i| {
                let id = format!("{p}{i}");
                let image = if Some(i) == at {
                    gone.to_string()
                } else {
                    format!("fixture/{id}:1")
                };
                svc(&id, &image, 1).build()
            })
            .collect()
    };
    let prefixes = ["f", "m", "l"];
    let ids: Vec<String> = prefixes
        .iter()
        .flat_map(|p| (0..5).map(move |i| format!("{p}{i}")))
        .collect();

    // Something committed first, so the dump is not the dump of an empty cluster.
    f.deploy(svc("base", "fixture/base:1", 0)).await;
    let api = f.api();
    let before = support::v2_deploy::dump(&api).await;
    let rev0 = before.revision;
    let cursor = f.cursor().await;
    let starts = |f: &Rt| {
        f.c.world
            .calls()
            .iter()
            .filter(|c| {
                matches!(
                    c.op,
                    support::Op::Create | support::Op::Start | support::Op::StartFailed
                )
            })
            .count()
    };
    let started = starts(&f);
    let containers0: BTreeSet<String> =
        f.c.world
            .live_containers()
            .into_iter()
            .map(|c| c.id)
            .collect();

    for (n, (p, at)) in prefixes.iter().zip([0usize, 2, 4]).enumerate() {
        let r = f.v2(n).deploy_batch(batch(p, Some(at))).await;
        let e = r.expect_error(400, "invalid");
        assert_eq!(
            e.path.as_deref(),
            Some(format!("apps[{at}].pod_spec.image").as_str()),
            "offender at {at}: {}",
            r.summary()
        );
        assert!(
            e.message.contains(gone),
            "offender at {at}: the error names the image: {}",
            r.summary()
        );
    }
    assert!(
        !f.c.world.registry_uses_of("fixture/gone").is_empty(),
        "the registry was never asked about the tag"
    );
    tokio::time::sleep(secs_(2)).await;
    assert_eq!(
        support::v2_deploy::dump(&api).await,
        before,
        "a refused batch changed the committed state"
    );
    assert_eq!(f.revision().await, rev0);
    assert_eq!(starts(&f), started, "a refused batch started a container");
    let containers: BTreeSet<String> =
        f.c.world
            .live_containers()
            .into_iter()
            .map(|c| c.id)
            .collect();
    assert_eq!(containers, containers0, "a container was created");
    assert!(
        api.events_after(cursor, &[]).await.is_empty(),
        "a refused batch emitted an event"
    );
    for i in 0..3 {
        let list = f
            .v2(i)
            .list_all(&format!("/v2/machines/{}/pods", f.id(i)), &[])
            .await;
        assert!(
            list.iter()
                .all(|p| !ids.iter().any(|id| p["app_id"] == json!(id))),
            "machine {i} holds a pod record of a refused app: {list:?}"
        );
    }
    for id in &ids {
        api.get_app(id).await.expect_error(404, "not_found");
    }

    // The tag exists now: the same three batches commit, all five apps in one revision each.
    f.c.world
        .set_image_missing(&format!("docker.io/{gone}"), false);
    let mut deps = Vec::new();
    for (n, (p, at)) in prefixes.iter().zip([0usize, 2, 4]).enumerate() {
        let dep = f.v2(n).deploy_batch(batch(p, Some(at))).await.ok();
        assert_eq!(
            dep["revision"],
            json!(rev0 + 1 + n as u64),
            "one revision for the batch of {p}: {dep}"
        );
        deps.push(dep);
    }
    for dep in &deps {
        f.wait_ready(dep, 90).await;
    }
    assert_eq!(api.list_apps().await.len(), 1 + 15);
    assert_eq!(f.revision().await, rev0 + 3);
    assert_ne!(
        support::v2_deploy::dump(&api).await,
        before,
        "control: the dump does not change when apps are committed"
    );
    assert!(starts(&f) >= started + 15, "the committed apps started");
}

/// What a refused call must leave as it was: the committed state dump, the newest event, the
/// runtime's start counter and the set of containers.
struct Mark {
    dump: support::v2_deploy::Dump,
    cursor: u64,
    started: usize,
    containers: BTreeSet<String>,
}

fn runtime_starts(f: &Rt) -> usize {
    f.c.world
        .calls()
        .iter()
        .filter(|c| {
            matches!(
                c.op,
                support::Op::Create | support::Op::Start | support::Op::StartFailed
            )
        })
        .count()
}

fn container_ids(f: &Rt) -> BTreeSet<String> {
    f.c.world
        .live_containers()
        .into_iter()
        .map(|c| c.id)
        .collect()
}

/// Lets what earlier commits started settle, then records the comparison point.
async fn mark(f: &Rt) -> Mark {
    tokio::time::sleep(secs_(2)).await;
    Mark {
        cursor: f.cursor().await,
        dump: support::v2_deploy::dump(&f.api()).await,
        started: runtime_starts(f),
        containers: container_ids(f),
    }
}

/// After a refused call: the full state dump, the revision, the start counter, the containers and
/// the events (of every type) are those of `m`, and no machine holds a pod record of `ids`.
async fn assert_untouched(f: &Rt, m: &Mark, ids: &[String], what: &str) {
    tokio::time::sleep(secs_(2)).await;
    let api = f.api();
    assert_eq!(
        support::v2_deploy::dump(&api).await,
        m.dump,
        "{what}: the refused call changed the committed state"
    );
    assert_eq!(f.revision().await, m.dump.revision, "{what}: revision");
    assert_eq!(
        runtime_starts(f),
        m.started,
        "{what}: the runtime started a container"
    );
    assert_eq!(
        container_ids(f),
        m.containers,
        "{what}: a container was created"
    );
    let events = api.events_after(m.cursor, &[]).await;
    assert!(
        events.is_empty(),
        "{what}: the refused call emitted events: {events:?}"
    );
    for i in 0..3 {
        let list = f
            .v2(i)
            .list_all(&format!("/v2/machines/{}/pods", f.id(i)), &[])
            .await;
        assert!(
            list.iter()
                .all(|p| !ids.iter().any(|id| p["app_id"] == json!(id))),
            "{what}: machine {i} holds a pod record of a refused app: {list:?}"
        );
    }
}

/// EDGE-203 [B], the whole criterion in one test: a batch of 5 valid apps with 1 offending element
/// placed first, in the middle and last, for each of the 3 causes (an app id twice, a tag that does
/// not exist, a registry that cannot be reached): 9 calls on 3 controllers (each call through
/// another controller, the fake runtime, a fake registry). Each call fails with the documented
/// error (`400 invalid` at `apps[i].id` of the later occurrence of the repeated id; `400 invalid`
/// at `apps[i].pod_spec.image` naming the image; `503 unavailable` naming the image); after each
/// call the state dump (revision, every app and its history, every `app.*` event id), the revision,
/// the runtime's start counter, the containers and the events of every type are those of before,
/// and no machine holds a pod record of an app of the batch (none `Pending`). The apps other than
/// the offender of the unreachable-registry batches are pinned by digest (they need no registry),
/// so only the offender can fail. Then, for each cause fixed (ids unique, the tag exists, the
/// registry reachable), the same three batches commit, all 5 apps in one revision each, and their
/// pods are ready. Negative control: the dump after the commits differs from the dump before, and
/// each commit moves the revision by one, so the comparison can fail.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge203_five_apps_three_causes_three_positions_are_nine_refused_calls_then_commit() {
    let f = Rt::start(4, 3, 0).await;
    let gone = "fixture/gone:1";
    let unreachable = "fixture/unreachable:1";
    f.c.world
        .set_image_missing(&format!("docker.io/{gone}"), true);
    f.deploy(svc("base", "fixture/base:1", 0)).await;
    let mut call = 0usize;

    // The unreachable registry comes first: no pod runs yet while the runtime of every machine is
    // down, so nothing but the refused call can emit an event.
    for (cause, name) in [
        ("u", "registry down"),
        ("r", "repeated id"),
        ("t", "missing tag"),
    ] {
        // `at` is the position of the offending element in the batch of five.
        let batch = |pos: &str, at: usize, broken: bool| -> Vec<Value> {
            let mut apps: Vec<Value> = (0..5)
                .map(|i| {
                    let id = format!("{cause}{pos}{i}");
                    let image = if cause == "u" {
                        // Pinned by digest: no registry is needed for it.
                        let d = f.digest(&format!("fixture/{id}:1"));
                        format!("fixture/{id}@{d}")
                    } else {
                        format!("fixture/{id}:1")
                    };
                    svc(&id, &image, 1).build()
                })
                .collect();
            if broken && cause == "t" {
                apps[at]["pod_spec"]["image"] = json!(gone);
            }
            if broken && cause == "u" {
                apps[at]["pod_spec"]["image"] = json!(unreachable);
            }
            if broken && cause == "r" {
                // The element repeats the id of the next one (of the first one, for the last).
                apps[at] = apps[(at + 1) % 5].clone();
            }
            apps
        };
        let ids: Vec<String> = ["f", "m", "l"]
            .iter()
            .flat_map(|pos| (0..5).map(move |i| format!("{cause}{pos}{i}")))
            .collect();
        let positions = [("f", 0usize), ("m", 2), ("l", 4)];

        let before = mark(&f).await;
        if cause == "u" {
            for i in 0..3 {
                f.c.world.set_down(i, true);
            }
        }
        for (pos, at) in positions {
            let what = format!("{name} at position {at} (call {})", call + 1);
            let r = f.v2(call % 3).deploy_batch(batch(pos, at, true)).await;
            call += 1;
            match cause {
                "r" => {
                    let later = at.max((at + 1) % 5);
                    let e = r.expect_error(400, "invalid");
                    assert_eq!(
                        e.path.as_deref(),
                        Some(format!("apps[{later}].id").as_str()),
                        "{what}: {}",
                        r.summary()
                    );
                }
                "t" => {
                    let e = r.expect_error(400, "invalid");
                    assert_eq!(
                        e.path.as_deref(),
                        Some(format!("apps[{at}].pod_spec.image").as_str()),
                        "{what}: {}",
                        r.summary()
                    );
                    assert!(e.message.contains(gone), "{what}: {}", r.summary());
                }
                _ => {
                    let e = r.expect_error(503, "unavailable");
                    assert!(
                        e.message.contains("fixture/unreachable"),
                        "{what}: the error names the image: {}",
                        r.summary()
                    );
                }
            }
            assert_untouched(&f, &before, &ids, &what).await;
        }
        if cause == "t" {
            assert!(
                !f.c.world.registry_uses_of("fixture/gone").is_empty(),
                "the registry was never asked about the tag"
            );
        }
        // The cause is fixed (the ids are unique, the tag exists, the registry is reachable): the
        // same three batches commit, five apps in one revision each.
        if cause == "u" {
            for i in 0..3 {
                f.c.world.set_down(i, false);
            }
        }
        if cause == "t" {
            f.c.world
                .set_image_missing(&format!("docker.io/{gone}"), false);
        }
        let mut deps = Vec::new();
        for (n, (pos, at)) in positions.into_iter().enumerate() {
            let dep = f
                .v2(n)
                .deploy_batch(batch(pos, at, cause != "r"))
                .await
                .ok();
            assert_eq!(
                dep["revision"],
                json!(before.dump.revision + 1 + n as u64),
                "{name}: one revision for the batch at position {at}: {dep}"
            );
            deps.push(dep);
        }
        for dep in &deps {
            f.wait_ready(dep, 90).await;
        }
        for id in &ids {
            assert_eq!(
                f.api().get_app(id).await.ok()["id"],
                json!(id),
                "{name}: app {id} was not committed"
            );
        }
        assert_eq!(f.revision().await, before.dump.revision + 3, "{name}");
        assert_ne!(
            support::v2_deploy::dump(&f.api()).await,
            before.dump,
            "control: the dump does not change when apps are committed"
        );
    }
    assert_eq!(call, 9, "nine refused calls");
    assert_eq!(f.api().list_apps().await.len(), 1 + 45);
}

// ═════════════════════════════ logs ═════════════════════════════

/// COR-062 [B], COR-209 [B], EDGE-032 (bytes): the logs of an app are NDJSON `Log` lines with
/// `timestamp` (Unix ms), `app_id`, `pod_id`, `stream`, `message`; without `pod_id` they hold
/// every pod of the app and no other; with `pod_id` one pod, also when the pod runs on another
/// machine than the controller that serves the request; `tail=0` returns nothing and `tail=1` one
/// line per pod; `follow=true` returns the same lines and the stream closes when the pods are
/// gone; a pod of another app and an unknown pod are `not_found`; a bad `stream` is `invalid`.
/// The fake Docker serves one fixed line per container and cannot append, so this test does not
/// cover lines arriving later, ordering of many lines or the 16 KiB rules. Negative control: the
/// narrowed read is compared with the set of all pods (three pods, so a filter that ignored
/// `pod_id` returns lines of three pod ids).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor062_logs_of_all_pods_one_pod_tail_follow_and_unknown_pod() {
    let f = Rt::start(7, 3, 0).await;
    let d = f.deploy(svc("lg", "fixture/lg:1", 3)).await;
    let d2 = f.deploy(svc("lgother", "fixture/lgother:1", 1)).await;
    f.wait_ready(&d, 90).await;
    f.wait_ready(&d2, 90).await;
    let pods = f.pods("lg").await;
    let t_before = now_ms();
    let want_ids: BTreeSet<String> = ids(&pods).into_iter().collect();
    let other_pod = f.pods("lgother").await[0]["id"]
        .as_str()
        .unwrap()
        .to_string();

    for i in 0..3 {
        let v = f.v2(i);
        let r = v.raw_stream("/v2/apps/lg/logs", &[], 100, secs_(10)).await;
        assert_eq!(r.status, 200, "{}", r.summary());
        assert!(
            r.header("content-type")
                .is_some_and(|c| c.starts_with("application/x-ndjson")),
            "{:?}",
            r.header("content-type")
        );
        let lines = r.lines();
        let got: BTreeSet<String> = lines
            .iter()
            .map(|l| l["pod_id"].as_str().unwrap().to_string())
            .collect();
        assert_eq!(
            got, want_ids,
            "through node {i}: lines of every pod and no other"
        );
        for l in &lines {
            assert_eq!(
                keys_of_line(l),
                keys(&["timestamp", "app_id", "pod_id", "stream", "message"]),
                "{l}"
            );
            assert_eq!(l["app_id"], json!("lg"));
            assert!(is_ms(&l["timestamp"]), "{l}");
            let ts = l["timestamp"].as_i64().unwrap();
            assert!(
                ts >= t_before - 600_000 && ts <= now_ms() + 5_000,
                "timestamp {ts} is not near now: {l}"
            );
            assert!(
                matches!(l["stream"].as_str(), Some("stdout" | "stderr")),
                "{l}"
            );
            assert!(
                l["message"]
                    .as_str()
                    .is_some_and(|m| m.contains("fake log line")),
                "{l}"
            );
        }
    }

    // One pod, read through a controller that does not run it.
    for p in &pods {
        let pid = p["id"].as_str().unwrap();
        let host = f.idx_of(p["machine_id"].as_str().unwrap());
        let via = (host + 1) % 3;
        let r = f
            .v2(via)
            .raw_stream("/v2/apps/lg/logs", &[("pod_id", pid)], 100, secs_(10))
            .await;
        assert_eq!(r.status, 200, "{}", r.summary());
        let lines = r.lines();
        assert!(!lines.is_empty(), "no line of pod {pid} through node {via}");
        assert!(lines.iter().all(|l| l["pod_id"] == json!(pid)), "{lines:?}");
    }

    // tail and follow.
    let r = f
        .api()
        .raw_stream("/v2/apps/lg/logs", &[("tail", "0")], 100, secs_(10))
        .await;
    assert_eq!(r.status, 200);
    assert!(r.lines().is_empty(), "tail=0 returns no line: {}", r.text());
    let r = f
        .api()
        .raw_stream("/v2/apps/lg/logs", &[("tail", "1")], 100, secs_(10))
        .await;
    let per_pod: BTreeSet<String> = r
        .lines()
        .iter()
        .map(|l| l["pod_id"].as_str().unwrap().to_string())
        .collect();
    assert_eq!(per_pod, want_ids);
    assert_eq!(r.lines().len(), 3, "tail=1 is one line per pod");
    let started = Instant::now();
    let r = f
        .api()
        .raw_stream("/v2/apps/lg/logs", &[("follow", "true")], 100, secs_(20))
        .await;
    assert_eq!(r.status, 200);
    let followed: BTreeSet<String> = r
        .lines()
        .iter()
        .map(|l| l["pod_id"].as_str().unwrap().to_string())
        .collect();
    assert_eq!(
        followed, want_ids,
        "follow returns the retained lines of every pod"
    );
    // The stream ends once no pod is left: scale the app to zero while a follow is open.
    let api = f.api();
    let follower = tokio::spawn(async move {
        api.raw_stream("/v2/apps/lg/logs", &[("follow", "true")], 10_000, secs_(60))
            .await
    });
    tokio::time::sleep(secs_(2)).await;
    f.deploy(svc("lg", "fixture/lg:1", 0)).await;
    let closed = follower.await.expect("follower");
    assert_eq!(closed.status, 200);
    assert!(
        started.elapsed() < secs_(120),
        "the follow stream did not end when the pods went"
    );

    // Not found.
    let api = f.api();
    api.get(&format!("/v2/apps/lg/logs?pod_id={}", enc(&other_pod)))
        .await
        .expect_error(404, "not_found");
    api.get("/v2/apps/lg/logs?pod_id=lg%3A9%3A1")
        .await
        .expect_error(404, "not_found");
    api.get("/v2/apps/lg/logs?stream=sideways")
        .await
        .expect_error(400, "invalid");
    api.get("/v2/apps/lg/logs?tail=-1")
        .await
        .expect_error(400, "invalid");
}

fn keys_of_line(l: &Value) -> Vec<String> {
    let mut k: Vec<String> = l
        .as_object()
        .expect("a log line is an object")
        .keys()
        .cloned()
        .collect();
    k.sort();
    k
}

/// COR-062 [B], v2.md §13.2 `stream`: `stream=stdout` and `stream=stderr` select one stream:
/// each answers 200 and every line it returns has that `stream`; `all` (the default) returns
/// both selections together. The fake Docker's output is one merged stream that the daemon labels
/// itself, so the selection is checked for consistency, not for a stderr line arriving.
/// Negative control: the three reads are compared, so a filter that ignored `stream` returns
/// lines labelled with the other stream or a different count.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor062_stream_selection_returns_only_the_selected_stream() {
    let f = Rt::start(8, 1, 0).await;
    let d = f.deploy(svc("st", "fixture/st:1", 2)).await;
    f.wait_ready(&d, 90).await;
    let api = f.api();
    let read = |s: &'static str| {
        let api = api.clone();
        async move {
            let r = api
                .raw_stream("/v2/apps/st/logs", &[("stream", s)], 100, secs_(10))
                .await;
            assert_eq!(r.status, 200, "stream={s}: {}", r.summary());
            r.lines()
        }
    };
    let (out, err, all) = (
        read("stdout").await,
        read("stderr").await,
        read("all").await,
    );
    assert!(
        out.iter().all(|l| l["stream"] == json!("stdout")),
        "{out:?}"
    );
    assert!(
        err.iter().all(|l| l["stream"] == json!("stderr")),
        "{err:?}"
    );
    assert_eq!(
        out.len() + err.len(),
        all.len(),
        "stdout and stderr together are all: {} + {} != {}",
        out.len(),
        err.len(),
        all.len()
    );
    assert!(all.len() >= 2, "{all:?}");
}

/// What a test makes the fake Docker record for one container: (Unix ms, stream, message).
type Script = Vec<(i64, &'static str, String)>;

/// Five lines of pod `slot` of `app`, one second apart starting at `base`: out, err, out, err,
/// out. Every message names its app, slot and number, so a line cannot be mistaken for another.
fn script(app: &str, slot: u32, base: i64) -> Script {
    let m = |k: &str| format!("{app} slot {slot} {k}");
    vec![
        (base, "stdout", m("out 1")),
        (base + 1_000, "stderr", m("err 1")),
        (base + 2_000, "stdout", m("out 2")),
        (base + 3_000, "stderr", m("err 2")),
        (base + 4_000, "stdout", m("out 3")),
    ]
}

fn source(s: &str) -> LogSource {
    if s == "stderr" {
        LogSource::Stderr
    } else {
        LogSource::Stdout
    }
}

/// One read of `GET /v2/apps/{app}/logs`: its lines by pod id, in arrival order.
async fn read_logs(api: &V2, app: &str, query: &[(&str, &str)]) -> BTreeMap<String, Vec<Value>> {
    let r = api
        .raw_stream(&format!("/v2/apps/{app}/logs"), query, 1000, secs_(10))
        .await;
    assert_eq!(r.status, 200, "{}", r.summary());
    let mut by: BTreeMap<String, Vec<Value>> = BTreeMap::new();
    for l in r.lines() {
        by.entry(l["pod_id"].as_str().expect("pod_id").to_string())
            .or_default()
            .push(l);
    }
    by
}

/// Asserts that every pod of `pods` returned exactly the lines `pick` (indexes into its
/// [`script`]) with the stream and the timestamp the runtime recorded, in that order, timestamps
/// not decreasing, and that no other pod returned a line.
#[track_caller]
fn assert_logs(
    what: &str,
    got: &BTreeMap<String, Vec<Value>>,
    pods: &[Value],
    app: &str,
    base: i64,
    pick: &[usize],
) {
    let want_pods: BTreeSet<&str> = if pick.is_empty() {
        BTreeSet::new()
    } else {
        pods.iter().map(|p| p["id"].as_str().unwrap()).collect()
    };
    assert_eq!(
        got.keys().map(String::as_str).collect::<BTreeSet<_>>(),
        want_pods,
        "{what}: the pods that returned lines"
    );
    for (pid, lines) in got {
        let slot = slot_of(pid);
        let full = script(app, slot, base);
        let want: Vec<(i64, String, String)> = pick
            .iter()
            .map(|i| (full[*i].0, full[*i].1.to_string(), full[*i].2.clone()))
            .collect();
        let have: Vec<(i64, String, String)> = lines
            .iter()
            .map(|l| {
                assert_eq!(
                    keys_of_line(l),
                    keys(&["timestamp", "app_id", "pod_id", "stream", "message"]),
                    "{what}: {l}"
                );
                assert_eq!(l["app_id"], json!(app), "{what}: {l}");
                (
                    l["timestamp"].as_i64().expect("timestamp"),
                    l["stream"].as_str().expect("stream").to_string(),
                    l["message"].as_str().expect("message").to_string(),
                )
            })
            .collect();
        assert_eq!(have, want, "{what}: lines of {pid}");
        assert!(
            have.windows(2).all(|w| w[0].0 <= w[1].0),
            "{what}: timestamps of {pid} decrease: {have:?}"
        );
    }
}

/// COR-062 [B], v2.md §9 `Log`, §13.2: each pod's lines carry the stream and the time its runtime
/// recorded (the fake records out, err, out, err, out, one second apart, a minute in the past, so
/// a timestamp stamped at read time fails); `stream=stdout` and `stream=stderr` return exactly the
/// lines written to that stream and `all` returns the five; `tail=n` returns the last `n` lines of
/// the SELECTED streams of each pod, with and without `follow`; `tail=0` returns nothing; an unknown
/// `stream` is `invalid` and names the parameter. The fake cannot append during a follow, so the
/// follow half checks `tail` and `stream` pass through and that the retained lines come back.
/// Negative control: the cases have different expected line sets (5, 3, 2, 2, 1, 3, 5, 0), so a
/// filter that ignored `stream` or `tail` fails at least one; every message is unique to its line.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor062_logs_keep_the_runtimes_stream_and_time_and_tail_counts_the_selected_lines() {
    let f = Rt::start(6, 1, 0).await;
    let d = f.deploy(svc("lgs", "fixture/lgs:1", 2)).await;
    f.wait_ready(&d, 90).await;
    let pods = f.pods("lgs").await;
    assert_eq!(pods.len(), 2, "{}", summary(&pods));
    let base = now_ms() - 60_000;
    for c in f.ctrs("lgs") {
        let slot: u32 = c.alloc.rsplit('/').next().unwrap().parse().unwrap();
        for (t, s, m) in script("lgs", slot, base) {
            f.c.world.append_log(&c.id, source(s), t, &m);
        }
    }
    let api = f.api();
    let cases: Vec<(&str, Vec<(&str, &str)>, Vec<usize>)> = vec![
        ("no filter", vec![], vec![0, 1, 2, 3, 4]),
        ("stream=all", vec![("stream", "all")], vec![0, 1, 2, 3, 4]),
        ("stream=stdout", vec![("stream", "stdout")], vec![0, 2, 4]),
        ("stream=stderr", vec![("stream", "stderr")], vec![1, 3]),
        ("tail=2", vec![("tail", "2")], vec![3, 4]),
        (
            "tail=2 stream=stderr",
            vec![("tail", "2"), ("stream", "stderr")],
            vec![1, 3],
        ),
        (
            "tail=1 stream=stdout",
            vec![("tail", "1"), ("stream", "stdout")],
            vec![4],
        ),
        (
            "tail=3 stream=stdout",
            vec![("tail", "3"), ("stream", "stdout")],
            vec![0, 2, 4],
        ),
        ("tail=9", vec![("tail", "9")], vec![0, 1, 2, 3, 4]),
        ("tail=0", vec![("tail", "0")], vec![]),
    ];
    for follow in [false, true] {
        for (what, q, pick) in &cases {
            let mut q = q.clone();
            if follow {
                q.push(("follow", "true"));
            }
            let got = read_logs(&api, "lgs", &q).await;
            assert_logs(
                &format!("{what} follow={follow}"),
                &got,
                &pods,
                "lgs",
                base,
                pick,
            );
        }
    }
    for bad in ["sideways", "err"] {
        let e = api
            .get(&format!("/v2/apps/lgs/logs?stream={bad}"))
            .await
            .expect_error(400, "invalid");
        assert!(
            e.path.as_deref().is_some_and(|p| p.contains("stream")),
            "the error names the parameter: {e:?}"
        );
    }
}

/// COR-062 [B], v2.md §13.2 `pod_id`: while a rollout replaced the pod of a one-pod app on the one
/// machine, so that two containers of one slot exist, the id of each pod returns the log of its
/// own container (the old pod its "old" line, the new pod its "new" line, never the other's),
/// the read without `pod_id` labels every line with the pod it came from, and once the old pod
/// is gone its id is `not_found` while the new pod's id still answers. Negative control: the two
/// containers record different lines, so a read that picked the slot's newest container for both
/// ids fails the first assertion.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor062_a_pod_id_returns_its_own_containers_log_after_its_slot_was_replaced() {
    let f = Rt::start(7, 1, 0).await;
    let d1 = f.deploy(svc("lgr", "fixture/lgr:1", 1)).await;
    f.wait_ready(&d1, 90).await;
    let old_pod = f.pods("lgr").await[0]["id"].as_str().unwrap().to_string();
    let old_ctr = f.ctr_of("lgr/main/0").unwrap();
    let base = now_ms() - 30_000;
    f.c.world
        .append_log(&old_ctr.id, LogSource::Stdout, base, "lgr old container");
    f.c.world.append_log(
        &old_ctr.id,
        LogSource::Stderr,
        base + 500,
        "lgr old container err",
    );

    let d2 = f.deploy(svc("lgr", "fixture/lgr:2", 1)).await;
    let r = &f;
    let oc = &old_ctr;
    let new_ctr = wait_until(SHORT, "the replacement's container runs", || async move {
        r.ctrs("lgr")
            .into_iter()
            .find(|c| c.generation > oc.generation)
    })
    .await;
    f.c.world.append_log(
        &new_ctr.id,
        LogSource::Stdout,
        base + 1_000,
        "lgr new container",
    );
    // Both pods are listed: the old one serves until the new one has been ready for 10 s.
    let pods = f.pods("lgr").await;
    assert_eq!(pods.len(), 2, "{}", summary(&pods));
    let new_pod = pods
        .iter()
        .map(|p| p["id"].as_str().unwrap().to_string())
        .find(|i| *i != old_pod)
        .expect("a second pod");
    let api = f.api();
    let messages = |m: &BTreeMap<String, Vec<Value>>, pod: &str| -> Vec<String> {
        m.get(pod)
            .map(|v| {
                v.iter()
                    .map(|l| l["message"].as_str().unwrap().to_string())
                    .collect()
            })
            .unwrap_or_default()
    };
    let old_read = read_logs(&api, "lgr", &[("pod_id", old_pod.as_str())]).await;
    assert_eq!(
        old_read.keys().collect::<Vec<_>>(),
        vec![&old_pod],
        "the old pod's read returned lines of another pod"
    );
    assert_eq!(
        messages(&old_read, &old_pod),
        vec!["lgr old container", "lgr old container err"],
        "the old pod's id did not return its own container's log"
    );
    let stderr_only = read_logs(
        &api,
        "lgr",
        &[("pod_id", old_pod.as_str()), ("stream", "stderr")],
    )
    .await;
    assert_eq!(
        messages(&stderr_only, &old_pod),
        vec!["lgr old container err"]
    );
    let new_read = read_logs(&api, "lgr", &[("pod_id", new_pod.as_str())]).await;
    assert_eq!(
        new_read.keys().collect::<Vec<_>>(),
        vec![&new_pod],
        "the new pod's read returned lines of another pod"
    );
    assert_eq!(
        messages(&new_read, &new_pod),
        vec!["lgr new container"],
        "the new pod's id did not return its own container's log"
    );
    let both = read_logs(&api, "lgr", &[]).await;
    for (pod, lines) in &both {
        let own = if *pod == old_pod {
            "old"
        } else {
            assert_eq!(*pod, new_pod);
            "new"
        };
        for l in lines {
            assert!(
                l["message"].as_str().unwrap().contains(own),
                "a line of the {own} pod came from the other container: {l}"
            );
        }
    }

    // The rollout ends: the old pod is gone, the new pod's log stays.
    f.wait_ready(&d2, 120).await;
    api.get(&format!("/v2/apps/lgr/logs?pod_id={}", enc(&old_pod)))
        .await
        .expect_error(404, "not_found");
    let after = read_logs(&api, "lgr", &[("pod_id", new_pod.as_str())]).await;
    assert_eq!(messages(&after, &new_pod), vec!["lgr new container"]);
}

// ═════════════════════════════ events ═════════════════════════════

/// COR-103 [B], v2.md §12: the app and pod events of one scripted life carry exactly the
/// documented `data` keys, the envelope names the app (and the machine for a pod event, equal to
/// the pod's machine), ids ascend, and the causes commit their events: `app.created` and
/// `app.updated` (with `requires_rollout`), `pod.scheduled`, `pod.started`, `pod.ready`,
/// `pod.draining` and `pod.stopped` for the pods a rollout and a scale-down retire, `app.ready`,
/// `app.degraded` (once, `ready_pods` 1 of `desired_pods` 2) while one pod fails readiness,
/// `app.stopped`, `pod.failed` for an unpullable image (one, `exit_code` null) and `app.deleted`.
/// Negative control: every per-type key set is compared for equality, so an extra or a missing
/// key fails, and the exact count of each single-cause event is asserted.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor103_app_and_pod_events_carry_the_documented_data() {
    let f = Rt::start(9, 3, 0).await;
    let api = f.api();
    let cursor = f.cursor().await;
    let d1 = f.deploy(svc("ev", "fixture/ev:1", 2)).await;
    f.wait_ready(&d1, 90).await;
    let d2 = f.deploy(svc("ev", "fixture/ev:2", 2)).await;
    f.wait_ready(&d2, 120).await;
    let gen2 = f.status("ev").await["generation"].clone();
    f.health("ev/main/1", false, true);
    f.wait_ready_pods("ev", 1, 90).await;
    f.health("ev/main/1", true, true);
    f.wait_ready_pods("ev", 2, 60).await;
    f.deploy(svc("ev", "fixture/ev:2", 1)).await;
    let r = &f;
    wait_for(secs_(60), "one pod left", || async move {
        r.pods("ev").await.len() == 1
    })
    .await;
    let last_pod = f.pods("ev").await[0].clone();
    api.app_action("ev", "stop").await.ok();
    wait_for(SHORT, "stopped", || async move { r.ctrs("ev").is_empty() }).await;
    let bad_v = f.digest("fixture/evbad:1");
    f.c.world.fail_pulls(&bad_v, u32::MAX);
    let dbad = f.deploy(svc("evbad", "fixture/evbad:1", 1)).await;
    wait_for(secs_(40), "pull failed", || async move {
        let p = r.pods("evbad").await;
        p.iter().any(|x| x["status"] == json!("failed"))
    })
    .await;
    let bad_pod = f.pods("evbad").await[0].clone();
    api.remove_app("ev").await.ok();
    tokio::time::sleep(secs_(2)).await;
    let _ = dbad;

    let ev: Vec<Value> = api
        .events_after(cursor, &["app.*", "pod.*"])
        .await
        .into_iter()
        .filter(|e| matches!(e["app_id"].as_str(), Some("ev" | "evbad")))
        .collect();
    let mut last_id = 0;
    for e in &ev {
        assert_eq!(
            keys_of_line(e),
            keys(&[
                "id",
                "cursor",
                "type",
                "timestamp",
                "cluster_id",
                "app_id",
                "machine_id",
                "data"
            ])
        );
        assert_eq!(e["id"], e["cursor"]);
        let id = e["id"].as_u64().unwrap();
        assert!(id > last_id, "event ids ascend");
        last_id = id;
        assert!(is_ms(&e["timestamp"]));
        let t = e["type"].as_str().unwrap();
        let want: Vec<String> = match t {
            "app.created" => keys(&["app_id", "revision", "generation"]),
            "app.updated" => keys(&["app_id", "revision", "generation", "requires_rollout"]),
            "app.ready" => keys(&["app_id", "generation", "ready_pods"]),
            "app.degraded" => keys(&[
                "app_id",
                "generation",
                "ready_pods",
                "desired_pods",
                "message",
            ]),
            "app.stopped" => keys(&["app_id"]),
            "app.deleted" => keys(&["app_id", "revision"]),
            "pod.failed" => keys(&[
                "pod_id",
                "app_id",
                "machine_id",
                "generation",
                "exit_code",
                "message",
            ]),
            t if t.starts_with("pod.") => keys(&["pod_id", "app_id", "machine_id", "generation"]),
            other => panic!("unexpected event type {other}"),
        };
        assert_eq!(data_keys(e), want, "data of {t}: {e}");
        assert_eq!(e["data"]["app_id"], e["app_id"]);
        if t.starts_with("pod.") {
            let m = e["machine_id"]
                .as_str()
                .expect("a pod event names its machine");
            assert_eq!(e["data"]["machine_id"], json!(m));
            assert_eq!(m.len(), 16);
        } else {
            assert_eq!(e["machine_id"], Value::Null, "{e}");
        }
    }
    let of = |t: &str, app: &str| -> Vec<&Value> {
        ev.iter()
            .filter(|e| e["type"] == json!(t) && e["app_id"] == json!(app))
            .collect()
    };
    assert_eq!(of("app.created", "ev").len(), 1);
    assert_eq!(of("app.created", "evbad").len(), 1);
    let updated = of("app.updated", "ev");
    assert_eq!(
        updated.len(),
        2,
        "the image update and the scale change: {updated:?}"
    );
    assert_eq!(updated[0]["data"]["requires_rollout"], json!(true));
    assert_eq!(updated[1]["data"]["requires_rollout"], json!(false));
    assert_eq!(updated[0]["data"]["generation"], gen2);
    assert_eq!(of("app.stopped", "ev").len(), 1);
    assert_eq!(of("app.deleted", "ev").len(), 1);
    assert!(of("app.ready", "ev").len() >= 2);
    let degraded = of("app.degraded", "ev");
    assert_eq!(
        degraded.len(),
        1,
        "exactly one degraded episode: {degraded:?}"
    );
    assert_eq!(degraded[0]["data"]["ready_pods"], json!(1));
    assert_eq!(degraded[0]["data"]["desired_pods"], json!(2));
    assert!(
        degraded[0]["data"]["message"]
            .as_str()
            .is_some_and(|m| !m.is_empty())
    );
    let scheduled = of("pod.scheduled", "ev");
    assert_eq!(
        scheduled.len(),
        4,
        "two pods, then two replacements: {scheduled:?}"
    );
    assert_eq!(of("pod.started", "ev").len(), 4, "a start per placed pod");
    assert!(of("pod.ready", "ev").len() >= 4);
    assert!(
        of("pod.draining", "ev").len() >= 3,
        "two retired by the rollout, one by scale-down"
    );
    assert!(of("pod.stopped", "ev").len() >= 3);
    // Per pod: scheduled before ready before draining before stopped.
    let by_pod = |t: &str, pod: &str| {
        ev.iter()
            .find(|e| e["type"] == json!(t) && e["data"]["pod_id"] == json!(pod))
            .map(|e| e["id"].as_u64().unwrap())
    };
    for s in &scheduled {
        let pod = s["data"]["pod_id"].as_str().unwrap();
        let (sch, rdy) = (
            by_pod("pod.scheduled", pod).unwrap(),
            by_pod("pod.ready", pod),
        );
        assert!(rdy.is_none_or(|r| r > sch), "{pod}: ready before scheduled");
        if let (Some(r), Some(d)) = (rdy, by_pod("pod.draining", pod)) {
            assert!(d > r, "{pod}: draining before ready");
        }
        if let (Some(d), Some(st)) = (by_pod("pod.draining", pod), by_pod("pod.stopped", pod)) {
            assert!(st > d, "{pod}: stopped before draining");
        }
    }
    assert!(by_pod("pod.scheduled", last_pod["id"].as_str().unwrap()).is_some());
    let bad = of("pod.failed", "evbad");
    assert_eq!(
        bad.len(),
        1,
        "one pod.failed for the unpullable image: {bad:?}"
    );
    assert_eq!(bad[0]["data"]["pod_id"], bad_pod["id"]);
    assert_eq!(bad[0]["data"]["machine_id"], bad_pod["machine_id"]);
    assert_eq!(bad[0]["data"]["exit_code"], Value::Null);
    assert!(bad[0]["data"]["message"].as_str().unwrap().contains("pull"));
}

// ═════════════════════════════ internal DNS ═════════════════════════════

/// COR-074 [B], COR-209 [B], EDGE-018: `<app>.internal` holds exactly the addresses of the app's
/// ready pods, on every controller, within 6 s of each committed change: all ready; one pod
/// failing readiness; scale up to 5; the pod ready again; scale down to 2; every pod failing
/// readiness (no address, the name is not forwarded elsewhere); scale 0. The resolver holds no
/// per-pod name (`<pod>.<app>.internal`, `<pod-id>.internal`): its names are one per app. The
/// wire answers of the DNS server are not exercised (the in-process cluster does not bind a DNS
/// port); the resolver's table is read through `net::dns::table_from_view`. Negative control: the
/// unready pod's address is read from the pod list and asserted ABSENT from the table, so a table
/// of every allocated pod fails the second step.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor074_internal_dns_holds_exactly_the_ready_pods_and_no_per_pod_names() {
    let f = Rt::start(0, 3, 0).await;
    let d = f.deploy(svc("web", "fixture/dns:1", 3)).await;
    f.deploy(svc("client", "fixture/client:1", 1)).await;
    f.wait_ready(&d, 90).await;
    f.wait_ready_pods("client", 1, 60).await;
    let pods = f.pods("web").await;
    f.wait_dns("web", &ready_addrs(&pods), 6).await;
    f.wait_dns("client", &ready_addrs(&f.pods("client").await), 20)
        .await;
    for i in 0..3 {
        // A machine's view lists the apps it runs or is connected to: `web` runs on every
        // machine, `client` on one. Whatever names a table holds are one per app.
        let names: BTreeSet<String> = f.dns_names(i).into_iter().collect();
        assert!(names.contains("web.internal"), "node {i}: {names:?}");
        assert!(
            names.is_subset(&["client.internal".to_string(), "web.internal".to_string()].into()),
            "node {i}: a per-pod or unknown name: {names:?}"
        );
    }

    // One pod fails readiness.
    f.health("web/main/1", false, true);
    f.wait_ready_pods("web", 2, 90).await;
    let pods = f.pods("web").await;
    let sick = pod_of_slot(&pods, 1).unwrap()["addresses"][0]
        .as_str()
        .unwrap()
        .to_string();
    let want = ready_addrs(&pods);
    assert_eq!(want.len(), 2);
    assert!(!want.contains(&sick));
    f.wait_dns("web", &want, 6).await;

    // Scale up with the pod still unready.
    f.deploy(svc("web", "fixture/dns:1", 5)).await;
    f.wait_ready_pods("web", 4, 60).await;
    let pods = f.pods("web").await;
    assert_eq!(pods.len(), 5);
    f.wait_dns("web", &ready_addrs(&pods), 6).await;
    // It recovers.
    f.health("web/main/1", true, true);
    f.wait_ready_pods("web", 5, 60).await;
    f.wait_dns("web", &ready_addrs(&f.pods("web").await), 6)
        .await;
    // Scale down.
    f.deploy(svc("web", "fixture/dns:1", 2)).await;
    let r = &f;
    wait_for(secs_(60), "two pods", || async move {
        let p = r.pods("web").await;
        p.len() == 2 && ready_ids(&p).len() == 2
    })
    .await;
    f.wait_dns("web", &ready_addrs(&f.pods("web").await), 6)
        .await;
    // Every pod unready: no address.
    f.health("web/main/", false, true);
    f.wait_ready_pods("web", 0, 90).await;
    f.wait_dns("web", &[], 6).await;
    // Scale zero.
    f.health("web/main/", true, true);
    f.deploy(svc("web", "fixture/dns:1", 0)).await;
    wait_for(secs_(60), "no pod", || async move {
        r.pods("web").await.is_empty()
    })
    .await;
    f.wait_dns("web", &[], 6).await;
    for i in 0..3 {
        assert!(
            f.dns_names(i).iter().all(|n| n.matches('.').count() == 1),
            "a per-pod name appeared: {:?}",
            f.dns_names(i)
        );
    }
}

// ═════════════════════════════ resilience ═════════════════════════════

/// REC-001 [B], COR-065: restarting the daemon of a machine that runs a pod adopts the running
/// container: the pod keeps its id, its process is not stopped or started again, no pod is
/// placed again (no `pod.scheduled` after the restart), and the app reads ready again. Negative
/// control: the process start counts of every slot are compared before and after, so a daemon
/// that restarted its containers at boot fails.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn rec001_a_daemon_restart_adopts_its_pods_and_restarts_none() {
    let mut f = Rt::start(1, 1, 2).await;
    let dep = f.deploy(svc("adopt", "fixture/adopt:1", 3)).await;
    f.wait_ready(&dep, 90).await;
    let pods = f.pods("adopt").await;
    let on_worker: Vec<&Value> = pods
        .iter()
        .filter(|p| p["machine_id"] == json!(f.id(1)))
        .collect();
    assert_eq!(
        on_worker.len(),
        1,
        "one pod on the worker we restart: {}",
        summary(&pods)
    );
    let allocs = ["adopt/main/0", "adopt/main/1", "adopt/main/2"];
    let starts: Vec<usize> = allocs.iter().map(|a| f.starts_of(a)).collect();
    let before: Vec<Ctr> = allocs.iter().map(|a| f.ctr_of(a).unwrap()).collect();
    let cursor = f.cursor().await;
    f.bounce(1).await;
    tokio::time::sleep(secs_(8)).await;
    f.wait_ready_pods("adopt", 3, 90).await;
    assert_eq!(
        ids(&f.pods("adopt").await),
        ids(&pods),
        "no pod was replaced"
    );
    for (i, a) in allocs.iter().enumerate() {
        assert_eq!(f.starts_of(a), starts[i], "{a} was started again");
        assert_eq!(f.stops_of(a), 0, "{a} was stopped");
        assert_eq!(f.ctr_of(a).unwrap(), before[i]);
    }
    let ev = f
        .api()
        .events_after(cursor, &["pod.scheduled", "pod.failed"])
        .await;
    assert!(ev.is_empty(), "the restart placed or failed a pod: {ev:?}");
}

/// REC-013 [B], FT-016: when every container on a machine dies at once (power loss; the fake's
/// `power_off`), the machine starts each of them again once, as the same pod: afterwards the app
/// is ready, every slot has exactly one running container, the pod ids are those from before and
/// nothing was placed again. Negative control: each slot's start count is 1 before and exactly
/// 2 after, so a double start (a duplicate container) or no restart fails.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn rec013_containers_lost_with_a_machine_are_started_again_once() {
    let f = Rt::start(2, 1, 2).await;
    let dep = f.deploy(svc("power", "fixture/power:1", 3)).await;
    f.wait_ready(&dep, 90).await;
    let pods = f.pods("power").await;
    let allocs = ["power/main/0", "power/main/1", "power/main/2"];
    let cursor = f.cursor().await;
    f.c.world.power_off(1);
    let on_machine: Vec<&str> = allocs
        .iter()
        .copied()
        .filter(|a| {
            pods.iter().any(|p| {
                p["machine_id"] == json!(f.id(1))
                    && slot_of(p["id"].as_str().unwrap()) == a[11..].parse::<u32>().unwrap()
            })
        })
        .collect();
    assert_eq!(on_machine.len(), 1);
    let r = &f;
    let lost = on_machine[0];
    wait_for(
        secs_(60),
        "the lost container started again",
        || async move { r.starts_of(lost) == 2 },
    )
    .await;
    f.wait_ready_pods("power", 3, 60).await;
    tokio::time::sleep(secs_(4)).await;
    assert_eq!(
        f.ids_by_slot("power").len(),
        3,
        "exactly one container per slot"
    );
    assert_eq!(f.ctrs("power").len(), 3);
    for a in allocs {
        let want = if a == lost { 2 } else { 1 };
        assert_eq!(f.starts_of(a), want, "{a}");
    }
    assert_eq!(ids(&f.pods("power").await), ids(&pods));
    let ev = f.api().events_after(cursor, &["pod.scheduled"]).await;
    assert!(ev.is_empty(), "a pod was placed again: {ev:?}");
}

/// FT-003 [B], FT-201 [B]: status and pods keep answering across a leader failure, the pod that
/// ran on the failed machine is replaced elsewhere, the app is ready at its full count again
/// within 90 s with the same deployment `ready`, and when the failed machine comes back its
/// stale container is removed (exactly 3 running containers, none on two machines for one slot).
/// Negative control: the leader is identified from the cluster status before the kill and the
/// kill is asserted to change the leader, so a test where nothing failed over fails.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft003_status_and_pods_keep_answering_across_a_leader_change() {
    let mut f = Rt::start(3, 3, 0).await;
    let dep = f.deploy(svc("fo", "fixture/fo:1", 3)).await;
    f.wait_ready(&dep, 90).await;
    let leader = f.leader_idx().await;
    let leader_id = f.id(leader);
    let on_leader: Vec<Value> = f
        .pods("fo")
        .await
        .into_iter()
        .filter(|p| p["machine_id"] == json!(leader_id))
        .collect();
    assert_eq!(on_leader.len(), 1);
    f.c.kill(leader).await;
    let r = &f;
    let lid = &leader_id;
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
    // Reads keep working through the survivors; the pod comes back elsewhere.
    wait_until(
        secs_(120),
        "the app is ready at its full count again",
        || async move {
            let s = r.api().app_status("fo").await;
            let pods = r.api().pods("fo").await;
            (s.status == 200
                && s.json["ready_pods"] == json!(3)
                && pods.len() == 3
                && pods.iter().all(|p| p["machine_id"] != json!(lid)))
            .then_some(())
        },
    )
    .await;
    assert_eq!(f.dep(&dep).await["state"], json!("ready"));
    f.c.start(leader).await;
    f.wait_local(leader).await;
    let r = &f;
    wait_for(secs_(90), "the stale container is gone", || async move {
        r.ctrs("fo").len() == 3
    })
    .await;
    assert_eq!(f.status("fo").await["ready_pods"], json!(3));
    let slots: BTreeSet<String> = f.ctrs("fo").into_iter().map(|c| c.alloc).collect();
    assert_eq!(
        slots.len(),
        3,
        "one container per slot after the old machine returned"
    );
}

// ═════════════════════════════ stop grace ═════════════════════════════

/// A runtime that wraps the fake Docker of one node and records every `stop` with its grace (the
/// fake Docker ignores the argument).
mod recording {
    use super::rt::Rt;
    use async_trait::async_trait;
    use nabedra_container_apps::types::*;
    use nabedra_container_apps::{ContainerRuntime, Node, Result};
    use std::sync::{Arc, Mutex};
    use std::time::Duration;

    pub struct Recording {
        stops: Mutex<Vec<(String, Duration)>>,
    }

    impl Recording {
        pub fn new() -> Arc<Recording> {
            Arc::new(Recording {
                stops: Mutex::new(Vec::new()),
            })
        }

        /// Every `stop` seen: the container id and the grace it was given.
        pub fn stops(&self) -> Vec<(String, Duration)> {
            self.stops.lock().unwrap().clone()
        }
    }

    struct Wrapped {
        inner: Arc<crate::support::fakes::FakeRuntime>,
        shared: Arc<Recording>,
    }

    /// Restarts node `i` with its runtime wrapped in `rec` (the same fake Docker underneath).
    pub async fn wrap(f: &mut Rt, i: usize, rec: &Arc<Recording>) {
        f.c.kill(i).await;
        let n = &f.c.nodes[i];
        let runtime = Arc::new(Wrapped {
            inner: n.rt.clone(),
            shared: rec.clone(),
        });
        // The harness shortens `stop_grace` to 200 ms: a pod whose spec says nothing is stopped
        // with the daemon's own default, which is what this test is about.
        let mut cfg = n.cfg.clone();
        cfg.stop_grace = nabedra_container_apps::NodeConfig::default().stop_grace;
        let node = Node::start(cfg, runtime, n.net.clone(), n.proxy.clone())
            .await
            .expect("Node::start");
        f.c.nodes[i].node = Some(node);
        f.wait_local(i).await;
    }

    #[async_trait]
    impl ContainerRuntime for Wrapped {
        async fn image_present(&self, image: &ImageRef) -> Result<bool> {
            self.inner.image_present(image).await
        }
        async fn resolve_image(
            &self,
            image: &ImageRef,
            auth: Option<&RegistryAuth>,
        ) -> Result<ImageDigest> {
            self.inner.resolve_image(image, auth).await
        }
        async fn inspect_image(
            &self,
            image: &ImageRef,
            auth: Option<&RegistryAuth>,
        ) -> Result<ResolvedImage> {
            self.inner.inspect_image(image, auth).await
        }
        async fn pull(&self, image: &ImageRef, auth: Option<&RegistryAuth>) -> Result<ImageDigest> {
            self.inner.pull(image, auth).await
        }
        async fn create(&self, spec: &ContainerSpec) -> Result<ContainerId> {
            self.inner.create(spec).await
        }
        async fn start(&self, id: &ContainerId) -> Result<()> {
            self.inner.start(id).await
        }
        async fn stop(&self, id: &ContainerId, grace: Duration) -> Result<()> {
            self.shared
                .stops
                .lock()
                .unwrap()
                .push((id.0.clone(), grace));
            self.inner.stop(id, grace).await
        }
        async fn remove(&self, id: &ContainerId) -> Result<()> {
            self.inner.remove(id).await
        }
        async fn list(&self) -> Result<Vec<ContainerStatus>> {
            self.inner.list().await
        }
        async fn container_started(&self, container: &ContainerStatus) -> Result<bool> {
            self.inner.container_started(container).await
        }
        async fn last_start_identity(&self, container: &ContainerId) -> Result<Option<i64>> {
            self.inner.last_start_identity(container).await
        }
        async fn exec(&self, id: &ContainerId, cmd: &[String]) -> Result<ExecOutput> {
            self.inner.exec(id, cmd).await
        }
        async fn logs(&self, id: &ContainerId, query: &LogQuery) -> Result<LogLines> {
            self.inner.logs(id, query).await
        }
        async fn stats(&self, id: &ContainerId) -> Result<Usage> {
            self.inner.stats(id).await
        }
        async fn usage_counters(&self, id: &ContainerId) -> Result<Option<(u64, u64)>> {
            self.inner.usage_counters(id).await
        }
        async fn probe(
            &self,
            id: &ContainerId,
            ip: std::net::Ipv4Addr,
            check: &HealthCheck,
        ) -> bool {
            self.inner.probe(id, ip, check).await
        }
        async fn scrape_metrics(
            &self,
            id: &ContainerId,
            ip: std::net::Ipv4Addr,
            port: u16,
        ) -> Option<String> {
            self.inner.scrape_metrics(id, ip, port).await
        }
    }
}

/// DECISIONS 44, plan `pod_spec.md` "Stopping" (SIGTERM, 30 s, SIGKILL), COR-019, EDGE-007: the
/// `stop` the daemon asks of the runtime carries the stop grace of the pod's lifecycle. A v2 app
/// pod is stopped with 30 s; a pod of the 1.0.0 blueprint (the engine regression path, the only
/// place a `lifecycle` can be declared) with no `lifecycle`, and one whose `lifecycle` leaves
/// `grace_period` out (`Lifecycle::default()`, which was 60 s), with 30 s; a pod that declares
/// `grace_period` `7s` is stopped with 7 s and one that declares `45s` with 45 s, so a daemon
/// that gave every pod 30 s (or its default to a declared one) fails the two. Negative control:
/// the four blueprint pods and the app pod are each found by the allocation label of the
/// container that was stopped, and five stops are seen.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn dec44_a_stopped_pod_gets_30_seconds_unless_its_lifecycle_declares_another_grace() {
    use nabedra_container_apps::types::{Blueprint, Lifecycle};
    let mut f = Rt::start(8, 1, 0).await;
    let rec = recording::Recording::new();
    recording::wrap(&mut f, 0, &rec).await;
    let mut gl = support::app(
        "gl",
        &[
            ("none", "fixture/gl-none:1", 1, 0.01, "8Mi"),
            ("partial", "fixture/gl-partial:1", 1, 0.01, "8Mi"),
            ("g7", "fixture/gl-g7:1", 1, 0.01, "8Mi"),
            ("g45", "fixture/gl-g45:1", 1, 0.01, "8Mi"),
        ],
    );
    // `lifecycle` as a 1.0.0 file spells it: `partial` names no grace.
    gl.pods[1].lifecycle = Some(
        serde_json::from_value::<Lifecycle>(json!({"drain_timeout": "9m"})).expect("a lifecycle"),
    );
    gl.pods[2].lifecycle = Some(Lifecycle {
        grace_period: "7s".into(),
        ..Default::default()
    });
    gl.pods[3].lifecycle = Some(Lifecycle {
        grace_period: "45s".into(),
        ..Default::default()
    });
    f.c.admin()
        .await
        .apply(
            &Blueprint {
                apps: vec![gl],
                ..Default::default()
            },
            None,
            None,
        )
        .await
        .expect("apply the blueprint");
    f.deploy(svc("gv2", "fixture/gv2:1", 1)).await;
    let r = &f;
    wait_for(
        LONG,
        "the four blueprint pods and the app pod run",
        || async move { r.c.world.running_of("gl/").len() == 4 && r.ctrs("gv2").len() == 1 },
    )
    .await;
    // Stop them all: the app is removed, and the blueprint is applied empty with `prune`.
    f.api().remove_app("gv2").await.ok();
    f.c.admin()
        .await
        .apply_prune(&Blueprint::default(), None, None, true)
        .await
        .expect("apply the empty blueprint");
    let rec2 = rec.clone();
    wait_for(LONG, "five containers were stopped", || {
        let rec = rec2.clone();
        async move { rec.stops().len() >= 5 }
    })
    .await;
    let mut grace: BTreeMap<String, Duration> = BTreeMap::new();
    for (id, g) in rec.stops() {
        let alloc =
            f.c.world
                .containers()
                .into_iter()
                .find(|c| c.id == id)
                .and_then(|c| c.alloc())
                .unwrap_or_else(|| format!("unknown container {id}"));
        grace.insert(alloc, g);
    }
    let secs = |n: u64| Duration::from_secs(n);
    assert_eq!(
        grace,
        BTreeMap::from([
            ("gl/none/0".to_string(), secs(30)),
            ("gl/partial/0".to_string(), secs(30)),
            ("gl/g7/0".to_string(), secs(7)),
            ("gl/g45/0".to_string(), secs(45)),
            ("gv2/main/0".to_string(), secs(30)),
        ]),
        "the stop grace each container was given"
    );
}
