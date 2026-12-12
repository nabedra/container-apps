//! Handlers through `/v2` (v2.md §7.1 `handlers[i]`, §12, §15; plans `cluster/app/handlers.md`,
//! `cluster/machines/autoscaling.md`, `cluster/app/volumes.md`): pods the cluster starts on a
//! controller in response to an event. Test ids 118-125 (DECISIONS 19). Helpers in
//! `support/v2_handlers.rs`.
//!
//! Rubric records covered (each test names its own): CON-302, COR-208 (handler part), COR-317,
//! COR-318, EDGE-019, EDGE-306, FT-305, IDM-302 (the handler's side), RES-303, SEC-302,
//! SEC-303 (the in-process part), and the handler's side of the autoscaling loops of COR-308,
//! COR-309 and COR-313.
//!
//! # How the tests play a handler
//!
//! A handler run is a container of the fake Docker whose environment is what the product
//! handed it (`NCA_EVENT`, `NCA_ENDPOINT`, `NCA_API_KEY`, the handler's `env` and secrets).
//! The program in the image is played by the test: it chooses when a container ends and with
//! which exit code (`Script::hold`, `auto`, `finish`) and, in the loops, calls the API with the
//! run's own key from that environment, exactly as a real handler would.
//!
//! # Time
//!
//! The daemon runs on the real clock. The retry backoff (1 s doubling to 5 min, ten attempts
//! for an ordinary event) cannot be run to its end: the tests measure the first three gaps and
//! the timeout kill; the cap of 300 s and the give-up after ten attempts are not testable
//! without a simulated clock (reported as such).
//!
//! # Events used
//!
//! Most tests need events that start no pods: `ev_setup` deploys the app `ev` and every
//! `bump` relabels it, which commits one `app.updated` event.
//!
//! # Negative controls
//!
//! Each behaviour has the cheapest honest control the daemon allows without editing it: a
//! second subject in the same cluster that the assertion must tell apart (a handler with a
//! long timeout next to one with a short timeout; a pattern handler next to the exact one; the
//! admin key next to the scoped keys), or an assertion on both sides of the change (the key
//! works while the run goes, is refused after).

#[path = "support/v2_capacity.rs"]
mod cap;
#[path = "support/v2_handlers.rs"]
mod hh;
#[path = "support/v2_machines.rs"]
mod mach;
mod support;

use hh::*;
use serde_json::{Value, json};
use std::time::{Duration, Instant};
use support::v2::*;
use support::wait_until;

/// A fixed number of seconds as a `Duration`.
fn s_(n: u64) -> Duration {
    Duration::from_secs(n)
}

/// `path` of an error, as text.
fn path_of(e: &ApiErr) -> String {
    e.path.clone().unwrap_or_default()
}

// ═════════════════════════════ declaration ═════════════════════════════

/// COR-318 (a handler-only app has no desired pods, and no container), COR-317 (an app with a
/// pod and a handler keeps its pod and starts nothing until an event), EDGE-306 (the accepted
/// declarations). Control: the same app with a pod has a pod.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor318_handler_only_app_has_no_pods_and_a_pod_app_keeps_its_own() {
    let f = fleet(0, big(), vec![], QUIET).await;
    let api = f.api();
    let solo = script(&f, "solo");
    solo.hold();
    let rev0 = api.revision().await;
    let dep = api
        .deploy(handler_app(
            "solo",
            vec![h("app.updated", &image("solo")).timeout_ms(60_000)],
        ))
        .await
        .ok();
    assert_eq!(dep["app_id"], json!("solo"), "{dep}");
    assert_eq!(dep["action"], json!("created"), "{dep}");
    assert_eq!(
        api.revision().await,
        rev0 + 1,
        "a handler-only app is one revision"
    );
    // v2.md §10.3: a handler-only app is `ready` at commit.
    api.wait_ready(dep["id"].as_str().unwrap(), s_(10)).await;

    let app = api.get_app("solo").await.ok();
    assert!(app["pod_spec"].is_null(), "{app}");
    assert!(app["scale"].is_null(), "{app}");
    assert_eq!(app["handlers"].as_array().map(Vec::len), Some(1), "{app}");
    assert_eq!(app["handlers"][0]["timeout"], json!(60_000), "{app}");
    let st = api.app_status("solo").await.ok();
    assert_eq!(st["desired_pods"], json!(0), "{st}");
    assert_eq!(st["running_pods"], json!(0), "{st}");
    assert_eq!(st["pending_pods"], json!(0), "{st}");
    assert_eq!(st["state"], json!("ready"), "{st}");
    assert!(
        api.pods("solo").await.is_empty(),
        "no pod of a handler-only app"
    );
    assert!(f.containers("solo").is_empty());
    tokio::time::sleep(s_(1)).await;
    assert_eq!(solo.count(), 0, "no container before an event");

    // Control: the same declaration with a pod_spec has a pod, and still no handler container.
    let both = f
        .deploy(with_handlers(
            mach::svc("both", 0.05, 32),
            vec![h("app.updated", &image("both"))],
        ))
        .await;
    f.wait_ready(&both, 30).await;
    assert_eq!(f.containers("both").len(), 1, "the pod app has its pod");
    assert_eq!(pod_kinds(&api, "both").await, vec!["app"]);
    let both_script = script(&f, "both");
    assert_eq!(
        both_script.count(),
        0,
        "no handler container before an event"
    );
    f.shutdown().await;
}

/// EDGE-306: invalid handler declarations are refused whole, with the path of the offending
/// field, alone and inside a batch next to a valid app; the valid twins are accepted. The
/// twins are the negative control: the same endpoint accepts handler declarations, so each
/// refusal is for its own defect.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge306_invalid_handler_declarations_are_refused_whole_and_valid_twins_accepted() {
    let f = fleet(1, big(), vec![], QUIET).await;
    let api = f.api();
    let img = image("v");
    let two = |a: &str, b: &str| handler_app("bad", vec![h(a, &img), h(b, &img)]);
    let mut zero_timeout = h("machine.lost", &img);
    zero_timeout.0["timeout"] = json!(0);
    let no_image = json!({"id": "bad", "handlers": [
        {"event": "machine.lost", "pod_spec": {"cpu": 0.05, "memory": 32 * MIB}}]});
    let routes = json!({"id": "bad", "handlers": [h("machine.lost", &img).build()],
        "routes": [{"domain": "x.example.com", "path": "/", "https": true}]});
    let volumes = json!({"id": "bad", "handlers": [h("machine.lost", &img).build()],
        "volumes": {"/data": {"name": "d", "type": "ephemeral", "size": null}}});
    let scaled = json!({"id": "bad", "handlers": [h("machine.lost", &img).build()], "scale": 2});
    // (what is wrong, declaration, path of the offending field; `~` prefix: only a prefix)
    let cases: Vec<(&str, Value, &str)> = vec![
        (
            "the same event twice",
            two("volume.create", "volume.create"),
            "handlers[1].event",
        ),
        (
            "the same pattern twice",
            two("volume.*", "volume.*"),
            "handlers[1].event",
        ),
        (
            "an unknown prefix",
            handler_app("bad", vec![h("nosuch.*", &img)]),
            "handlers[0].event",
        ),
        (
            "a removed 1.0.0 type",
            handler_app("bad", vec![h("cell.created", &img)]),
            "handlers[0].event",
        ),
        (
            "a daemon-local type",
            handler_app("bad", vec![h("daemon.started", &img)]),
            "handlers[0].event",
        ),
        (
            "a timeout of zero",
            handler_app("bad", vec![zero_timeout]),
            "handlers[0].timeout",
        ),
        (
            "a memory below the minimum",
            handler_app("bad", vec![h("machine.lost", &img).memory_mib(1)]),
            "handlers[0].pod_spec.memory",
        ),
        ("a pod_spec without image", no_image, "~handlers[0]"),
        (
            "neither pod_spec nor handlers",
            json!({"id": "bad"}),
            "pod_spec",
        ),
        ("a handler-only app with scale 2", scaled, "scale"),
        ("a handler-only app with routes", routes, "routes"),
        ("a handler-only app with volumes", volumes, "volumes"),
        (
            "a secret that does not exist",
            handler_app(
                "bad",
                vec![h("machine.lost", &img).env_secret("TOKEN", "no-such-secret")],
            ),
            "~handlers[0].pod_spec.env",
        ),
    ];
    let state = |api: &V2| {
        let api = api.clone();
        async move { (api.revision().await, api.list_apps().await.len()) }
    };
    let before = state(&api).await;
    for (what, decl, want) in &cases {
        let r = api.deploy(decl.clone()).await;
        let e = r.expect_error(400, "invalid");
        let p = path_of(&e);
        match want.strip_prefix('~') {
            Some(prefix) => assert!(p.starts_with(prefix), "{what}: path {p:?}: {}", r.summary()),
            None => assert_eq!(&p, want, "{what}: {}", r.summary()),
        }
        assert_eq!(state(&api).await, before, "{what}: something was committed");
        api.get_app("bad").await.expect_error(404, "not_found");

        // The same declaration next to a valid app: refused whole, the valid one not deployed.
        let r = api
            .deploy_batch(vec![mach::svc("okb", 0.05, 32).build(), decl.clone()])
            .await;
        let e = r.expect_error(400, "invalid");
        let p = path_of(&e);
        match want.strip_prefix('~') {
            Some(prefix) => assert!(
                p.starts_with(&format!("apps[1].{prefix}")),
                "{what} (batch): path {p:?}: {}",
                r.summary()
            ),
            None => assert_eq!(
                p,
                format!("apps[1].{want}"),
                "{what} (batch): {}",
                r.summary()
            ),
        }
        assert_eq!(
            state(&api).await,
            before,
            "{what} (batch): something was committed"
        );
        api.get_app("okb").await.expect_error(404, "not_found");
    }

    // The valid twins.
    let mut ten_minutes = h("machine.lost", &img);
    ten_minutes.0["timeout"] = json!("10m");
    let twins: Vec<(&str, Value)> = vec![
        (
            "an exact type together with the pattern that covers it",
            handler_app("good1", vec![h("volume.create", &img), h("volume.*", &img)]),
        ),
        (
            "handlers on an app that also has a pod_spec",
            with_handlers(mach::svc("good2", 0.05, 32), vec![h("machine.lost", &img)]),
        ),
        (
            "three handlers of different types",
            handler_app(
                "good3",
                vec![
                    h("machine.lost", &img),
                    h("machine.joined", &img),
                    h("route.*", &img),
                ],
            ),
        ),
        ("a timeout of 10m", handler_app("good4", vec![ten_minutes])),
    ];
    for (what, decl) in twins {
        let id = decl["id"].as_str().unwrap().to_string();
        let r = api.deploy(decl).await;
        assert!(r.is_success(), "{what}: {}", r.summary());
        api.get_app(&id).await.ok();
    }
    let g4 = api.get_app("good4").await.ok();
    assert_eq!(g4["handlers"][0]["timeout"], json!(600_000), "{g4}");
    assert_eq!(
        api.get_app("good1").await.ok()["handlers"]
            .as_array()
            .map(Vec::len),
        Some(2)
    );
    f.shutdown().await;
}

/// COR-208 (handler part), COR-318: adding, changing and removing a handler is a revision and
/// never restarts or rolls out the app's own pods (same container ids, same generation,
/// `requires_rollout` false). Control: an image change of the pod in the same sequence replaces
/// the pods and bumps the generation.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor208_handler_changes_make_a_revision_and_restart_no_pod() {
    let f = fleet(2, big(), vec![], QUIET).await;
    let api = f.api();
    let web = || mach::svc("web", 0.05, 32).scale(2);
    let dep = f
        .deploy(with_handlers(
            web(),
            vec![h("capacity.needed", &image("a1")).timeout_ms(60_000)],
        ))
        .await;
    f.wait_ready(&dep, 30).await;
    let ids0 = f.containers("web");
    assert_eq!(ids0.len(), 2);
    let st0 = api.app_status("web").await.ok();
    let gen0 = st0["generation"].as_u64().expect("generation");
    let mut rev = api.revision().await;

    let steps: Vec<(&str, Vec<H>)> = vec![
        (
            "the handler's image and timeout change",
            vec![h("capacity.needed", &image("a2")).timeout_ms(90_000)],
        ),
        (
            "a second handler is added",
            vec![
                h("capacity.needed", &image("a2")).timeout_ms(90_000),
                h("machine.lost", &image("b1")),
            ],
        ),
        (
            "the second handler is removed",
            vec![h("capacity.needed", &image("a2")).timeout_ms(90_000)],
        ),
        ("every handler is removed", vec![]),
    ];
    for (what, handlers) in steps {
        let d = api.deploy(with_handlers(web(), handlers)).await.ok();
        rev += 1;
        assert_eq!(api.revision().await, rev, "{what}: one revision");
        let changes = d["changes"].as_array().cloned().unwrap_or_default();
        assert!(!changes.is_empty(), "{what}: no change listed: {d}");
        for c in &changes {
            assert_eq!(c["requires_rollout"], json!(false), "{what}: {c}");
        }
        assert_eq!(f.containers("web"), ids0, "{what}: the pods were touched");
        let st = api.app_status("web").await.ok();
        assert_eq!(st["generation"].as_u64(), Some(gen0), "{what}: {st}");
        assert_eq!(st["running_pods"], json!(2), "{what}: {st}");
        assert_eq!(st["desired_pods"], json!(2), "{what}: {st}");
    }

    // Control: a change of the pod's image does restart them.
    let d = api
        .deploy(with_handlers(web().image("fixture/web:2"), vec![]))
        .await
        .ok();
    assert!(
        d["changes"]
            .as_array()
            .is_some_and(|c| c.iter().any(|c| c["requires_rollout"] == json!(true))),
        "an image change is a rollout: {d}"
    );
    let ids1 = wait_until(s_(40), "the pods are replaced", || {
        let now = f.containers("web");
        let old = ids0.clone();
        async move { (now.len() == 2 && now.keys().all(|k| !old.contains_key(k))).then_some(now) }
    })
    .await;
    assert_eq!(ids1.len(), 2);
    let gen1 = api.app_status("web").await.ok()["generation"]
        .as_u64()
        .unwrap();
    assert!(gen1 > gen0, "the rollout bumped the generation");
    f.shutdown().await;
}

/// EDGE-306 (a handler that cannot fit in the room every controller has left is refused at
/// deploy, nothing committed) and RES-303 (the check counts the reservations of every other
/// app and the exact boundary; removing an app releases its room): the answer names
/// `handlers[i].pod_spec.cpu` or `.memory`.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge306_a_handler_that_does_not_fit_the_controllers_is_refused_with_its_path() {
    let f = fleet(3, big(), vec![], QUIET).await; // controllers of 2 cores, 2 GiB
    let api = f.api();
    let img = image("room");
    let state = |api: &V2| {
        let api = api.clone();
        async move { (api.revision().await, api.list_apps().await.len()) }
    };
    let before = state(&api).await;
    let cases: Vec<(&str, Value, &str)> = vec![
        (
            "more cores than a controller has",
            handler_app("r", vec![h("machine.lost", &img).cpu(2.5)]),
            "handlers[0].pod_spec.cpu",
        ),
        (
            "more memory than a controller has",
            handler_app("r", vec![h("machine.lost", &img).memory_mib(3072)]),
            "handlers[0].pod_spec.memory",
        ),
    ];
    for (what, decl, path) in cases {
        let r = api.deploy(decl.clone()).await;
        let e = r.expect_error(400, "invalid");
        assert!(path_of(&e).ends_with(path), "{what}: {}", r.summary());
        assert_eq!(state(&api).await, before, "{what}: something was committed");
        let r = api
            .deploy_batch(vec![mach::svc("okb", 0.05, 32).build(), decl])
            .await;
        let e = r.expect_error(400, "invalid");
        assert_eq!(
            path_of(&e),
            format!("apps[1].{path}"),
            "{what}: {}",
            r.summary()
        );
        assert_eq!(state(&api).await, before, "{what} (batch)");
    }

    // The reservations of the other apps count: 1.2 + 1.2 > 2.0, 1.2 + 0.8 = 2.0 fits exactly.
    api.deploy(handler_app("s1", vec![h("machine.lost", &img).cpu(1.2)]))
        .await
        .ok();
    let r = api
        .deploy(handler_app("s2", vec![h("machine.lost", &img).cpu(1.2)]))
        .await;
    let e = r.expect_error(400, "invalid");
    assert_eq!(path_of(&e), "handlers[0].pod_spec.cpu", "{}", r.summary());
    api.get_app("s2").await.expect_error(404, "not_found");
    api.deploy(handler_app("s2", vec![h("machine.lost", &img).cpu(0.8)]))
        .await
        .ok();
    // The controllers are now exactly full of reservations: one more millicore is refused...
    let r = api
        .deploy(handler_app("s3", vec![h("machine.lost", &img).cpu(0.01)]))
        .await;
    r.expect_error(400, "invalid");
    // ...until an app is removed: its reservation is released.
    api.remove_app("s1").await.ok();
    api.deploy(handler_app("s3", vec![h("machine.lost", &img).cpu(0.01)]))
        .await
        .ok();
    f.shutdown().await;
}

/// COR-317: a handler sees only the events committed after it was deployed, not the earlier
/// ones and not the events of its own deploy; a handler added later to a running app starts
/// from its own deploy too. The first run is for the first event after the deploy.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor317_a_new_handler_gets_no_earlier_events_and_not_its_own_deploys() {
    let f = fleet(4, big(), vec![], QUIET).await;
    let api = f.api();
    // Let the pod of `ev` become ready first: its `app.ready` is an event too, and must not
    // arrive after the deploy below and be mistaken for an early one.
    let dep = api.deploy(ev_app(0)).await.ok();
    api.wait_ready(dep["id"].as_str().unwrap(), s_(40)).await;
    wait_until(s_(20), "ev reports ready", || {
        let api = api.clone();
        async move { (!api.events_after(0, &["app.ready"]).await.is_empty()).then_some(()) }
    })
    .await;
    let e1 = bump(&api, 1).await;
    let e2 = bump(&api, 2).await;
    let late = script(&f, "late");
    late.hold();
    api.deploy(handler_app("late", vec![h("app.*", &image("late"))]))
        .await
        .ok();
    let head = api
        .events_after(0, &[])
        .await
        .last()
        .and_then(|e| e["id"].as_u64())
        .unwrap();
    assert!(head > e2, "the deploy committed events after e2");
    tokio::time::sleep(Duration::from_millis(2500)).await;
    // `app.created` of `late` and the earlier `app.updated` events all match `app.*`: none goes.
    assert_eq!(
        late.count(),
        0,
        "events before the deploy or of the deploy were delivered: runs {:?}, e1 {e1}, e2 {e2}, head {head}, events {:?}",
        late.runs()
            .iter()
            .map(|r| r.event_text())
            .collect::<Vec<_>>(),
        api.events_after(0, &[])
            .await
            .iter()
            .map(|e| (e["id"].as_u64(), e["type"].as_str().map(String::from)))
            .collect::<Vec<_>>()
    );
    let e3 = bump(&api, 3).await;
    let r1 = late.nth(1, 20).await;
    assert_eq!(
        r1.event_id(),
        e3,
        "the first run is for the first event after the deploy"
    );
    assert!(r1.event_id() > head);
    // One run at a time per app: let the first handler's runs go quickly from here on, so the
    // handler added below is not queued behind a held one.
    late.finish(&r1, 0).await;
    late.auto(0);
    // A handler added to the running app starts from its own deploy as well.
    let x = script(&f, "xtra");
    x.hold();
    let e4 = bump(&api, 4).await;
    wait_delivery(&api, "late", e4, "delivered", 20).await;
    api.deploy(handler_app(
        "late",
        vec![h("app.*", &image("late")), h("app.updated", &image("xtra"))],
    ))
    .await
    .ok();
    tokio::time::sleep(Duration::from_millis(2500)).await;
    assert_eq!(x.count(), 0, "the new handler got the earlier app.updated");
    let e5 = bump(&api, 5).await;
    let rx = x.nth(1, 20).await;
    assert_eq!(
        rx.event_id(),
        e5,
        "the new handler's first run is for the first event after it was added"
    );
    let _ = (e1, e2);
    f.shutdown().await;
}

// ═════════════════════════════ dispatch ═════════════════════════════

/// COR-317 (one run per matching committed event) and CON-302 (one at a time, in commit
/// order): five events in a burst start five runs, each only after the previous one ended, with
/// the events' ids in order; the deliveries list them newest first, one per run, delivered
/// after exit 0, in pages. Control: `count()` is checked after each event, so a build that
/// started the runs as the events commit shows a second container at once.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn con302_cor317_one_run_per_event_one_at_a_time_in_commit_order() {
    let f = fleet(5, big(), vec![], QUIET).await;
    let api = f.api();
    ev_setup(&api).await;
    let ord = script(&f, "ord");
    ord.hold();
    api.deploy(handler_app("ord", vec![h("app.updated", &image("ord"))]))
        .await
        .ok();
    let mut events = Vec::new();
    for n in 1..=5 {
        events.push(bump(&api, n).await);
    }
    for (k, e) in events.iter().enumerate() {
        let r = ord.nth(k + 1, 20).await;
        assert_eq!(r.event_id(), *e, "run {} is for event {e}", k + 1);
        assert_eq!(r.event()["type"], json!("app.updated"));
        // Nothing runs ahead while this one goes (the events are all committed already).
        tokio::time::sleep(Duration::from_millis(400)).await;
        assert_eq!(
            ord.count(),
            k + 1,
            "a run started before the previous one ended"
        );
        assert_eq!(ord.running().len(), 1);
        ord.finish(&r, 0).await;
    }
    let items = wait_all_delivered(&api, "ord", 5, 20).await;
    assert_eq!(ord.count(), 5, "exactly one container per event");
    assert_eq!(
        f.c.world.max_running_image("fixture/hnd-ord"),
        1,
        "runs overlapped"
    );
    let order: Vec<u64> = items
        .iter()
        .map(|d| d["event_id"].as_u64().unwrap())
        .collect();
    let mut newest_first = events.clone();
    newest_first.reverse();
    assert_eq!(order, newest_first, "newest first");
    let mut run_ids = std::collections::BTreeSet::new();
    for d in &items {
        assert_eq!(d["state"], json!("delivered"), "{d}");
        assert_eq!(d["attempts"], json!(1), "{d}");
        assert!(d["message"].is_null(), "{d}");
        assert!(d["last_attempt_at"].as_i64().unwrap_or(0) > 0, "{d}");
        assert!(d["id"].as_str().unwrap().starts_with("hr-"), "{d}");
        assert!(d["pod_id"].as_str().unwrap().ends_with(":1"), "{d}");
        run_ids.insert(d["id"].as_str().unwrap().to_string());
    }
    assert_eq!(run_ids.len(), 5, "one run id per delivery");

    // Pages: 2 + 2 + 1, no repeat, no gap.
    let mut seen: Vec<u64> = Vec::new();
    let mut token: Option<String> = None;
    let mut pages = 0;
    loop {
        let mut call = api
            .call("GET", "/v2/apps/ord/deliveries")
            .query("limit", "2");
        if let Some(t) = &token {
            call = call.query("page_token", t);
        }
        let page = call.send().await.ok();
        pages += 1;
        let got: Vec<u64> = page["items"]
            .as_array()
            .unwrap()
            .iter()
            .map(|d| d["event_id"].as_u64().unwrap())
            .collect();
        assert!(got.len() <= 2, "{page}");
        seen.extend(got);
        match page["next_page_token"].as_str() {
            Some(t) if !t.is_empty() => token = Some(t.to_string()),
            _ => break,
        }
        assert!(pages < 10);
    }
    assert_eq!(pages, 3);
    assert_eq!(seen, newest_first);
    api.get("/v2/apps/nope/deliveries")
        .await
        .expect_error(404, "not_found");
    f.shutdown().await;
}

/// COR-317: an exact type beats a `prefix.*` pattern of the same app (only the exact handler
/// runs for its type), the pattern gets every other type of its prefix, and an event no handler
/// selects starts nothing. Control: both handlers did run, for different events.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor317_exact_type_beats_pattern_and_unmatched_events_start_nothing() {
    let f = fleet(6, big(), vec![], QUIET).await;
    let api = f.api();
    ev_setup(&api).await;
    let (a, b, c) = (
        script(&f, "exact"),
        script(&f, "pattern"),
        script(&f, "other"),
    );
    a.auto(0);
    b.auto(0);
    c.auto(0);
    api.deploy(handler_app(
        "x",
        vec![
            h("app.updated", &image("exact")),
            h("app.*", &image("pattern")),
            h("capacity.needed", &image("other")),
        ],
    ))
    .await
    .ok();
    let e1 = bump(&api, 1).await;
    let e2 = bump(&api, 2).await;
    // A new app: `app.created` (and later `app.ready`) go to the pattern handler only.
    api.deploy(mach::svc("fresh", 0.05, 32)).await.ok();
    let created = last_id(&api, "app.created").await;
    a.wait_count(2, 20).await;
    b.wait_count(1, 20).await;
    tokio::time::sleep(s_(2)).await;
    let a_events: Vec<u64> = a.runs().iter().map(Run::event_id).collect();
    assert_eq!(
        a_events,
        vec![e1, e2],
        "the exact handler: one run per app.updated"
    );
    for r in a.runs() {
        assert_eq!(r.event()["type"], json!("app.updated"));
    }
    let b_runs = b.runs();
    assert!(!b_runs.is_empty());
    for r in &b_runs {
        let t = r.event()["type"].as_str().unwrap().to_string();
        assert!(t.starts_with("app."), "the pattern handler got {t}");
        assert_ne!(
            t, "app.updated",
            "the pattern handler ran for an event the exact one owns"
        );
    }
    assert!(
        b_runs.iter().any(|r| r.event_id() == created),
        "the pattern handler missed app.created of the new app: {:?}",
        b_runs.iter().map(Run::event_id).collect::<Vec<_>>()
    );
    assert_eq!(
        c.count(),
        0,
        "capacity.needed never happened: nothing may start"
    );
    f.shutdown().await;
}

/// COR-317, CON-302: each app with a matching handler gets its own run per event, and the runs
/// of different apps overlap while each app's go one at a time (one app's slow run does not
/// hold the other's).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn con302_cor317_every_app_gets_its_own_run_and_apps_do_not_wait_for_each_other() {
    let f = fleet(7, big(), vec![], QUIET).await;
    let api = f.api();
    ev_setup(&api).await;
    let (p1, p2) = (script(&f, "p1"), script(&f, "p2"));
    p1.hold();
    p2.hold();
    api.deploy(handler_app("p1", vec![h("app.updated", &image("p1"))]))
        .await
        .ok();
    api.deploy(handler_app("p2", vec![h("app.updated", &image("p2"))]))
        .await
        .ok();
    let e1 = bump(&api, 1).await;
    let e2 = bump(&api, 2).await;
    let r1 = p1.nth(1, 20).await;
    let q1 = p2.nth(1, 20).await;
    assert!(
        r1.running() && q1.running(),
        "the two apps' runs go at the same time"
    );
    assert_eq!(
        (r1.event_id(), q1.event_id()),
        (e1, e1),
        "both are for the first event"
    );
    assert_ne!(r1.alloc, q1.alloc);
    // p1 finishes and moves on to the second event while p2's first run still goes.
    p1.finish(&r1, 0).await;
    let r2 = p1.nth(2, 20).await;
    assert_eq!(r2.event_id(), e2);
    assert_eq!(p2.count(), 1, "p2 is still on its first run");
    assert!(p2.get(&q1.id).running());
    p2.finish(&q1, 0).await;
    let q2 = p2.nth(2, 20).await;
    assert_eq!(q2.event_id(), e2);
    p1.finish(&r2, 0).await;
    p2.finish(&q2, 0).await;
    wait_all_delivered(&api, "p1", 2, 20).await;
    wait_all_delivered(&api, "p2", 2, 20).await;
    assert_eq!(f.c.world.max_running_image("fixture/hnd-p1"), 1);
    assert_eq!(f.c.world.max_running_image("fixture/hnd-p2"), 1);
    f.shutdown().await;
}

/// COR-317 (the documented environment), SEC-303 (an app's own pods get no daemon credential):
/// `NCA_EVENT` is the §12.1 envelope the events API returns, compact; `NCA_ENDPOINT` is
/// `https://` plus the advertise address of the controller running the pod; `NCA_API_KEY` is an
/// `nca_v1` key; the handler's `env` and secrets come at their current version (a rotation
/// between two runs shows in the second); a handler's port fields are omitted from its runtime
/// environment, an unhealthy answer fails nothing, and the app's own pods carry no `NCA_*` variables.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor317_environment_of_a_run_and_the_apps_own_pods_have_no_credential() {
    let f = fleet(0, big(), vec![], QUIET).await;
    let api = f.api();
    api.secret_put("tok", "secret-value-one").await.ok();
    ev_setup(&api).await;
    let run = script(&f, "envr");
    run.hold();
    f.c.world.set_healthy("fixture/hnd-envr", false);
    let app = with_handlers(
        mach::svc("webe", 0.05, 32),
        vec![
            h("app.updated", &image("envr"))
                .env("LOG_LEVEL", "debug")
                .env_secret("API_TOKEN", "tok")
                .port(9999)
                .metrics_port(9998)
                .health("/h"),
        ],
    );
    let dep = f.deploy(app).await;
    f.wait_ready(&dep, 30).await;
    let e1 = bump(&api, 1).await;
    let r1 = run.nth(1, 20).await;

    let text = r1.event_text();
    assert_eq!(r1.event_id(), e1);
    assert!(
        !text.contains('\n') && !text.contains("\": "),
        "not compact: {text}"
    );
    let from_api = api.events_after(e1 - 1, &["app.updated"]).await;
    let want = from_api
        .iter()
        .find(|e| e["id"] == json!(e1))
        .expect("the event");
    assert_eq!(
        &r1.event(),
        want,
        "NCA_EVENT is the envelope of GET /v2/events"
    );
    for k in [
        "id",
        "cursor",
        "type",
        "timestamp",
        "cluster_id",
        "app_id",
        "machine_id",
        "data",
    ] {
        assert!(r1.event().get(k).is_some(), "envelope field {k}");
    }
    assert_eq!(
        r1.endpoint(),
        format!("https://{}", f.c.nodes[r1.node].advertise()),
        "NCA_ENDPOINT names the advertise address of the controller running the pod"
    );
    assert!(r1.key().starts_with("nca_v1"), "NCA_API_KEY");
    assert_eq!(r1.env["LOG_LEVEL"], "debug");
    assert_eq!(r1.env["API_TOKEN"], "secret-value-one");
    assert!(!r1.env.contains_key("PORT"), "handler routing port ignored");
    assert!(
        !r1.env.contains_key("METRICS_PORT"),
        "handler metrics port ignored"
    );
    assert!(r1.node < 3, "a run goes on a controller");
    // Unhealthy per the fake, and the run goes on: a handler is not health checked.
    tokio::time::sleep(s_(2)).await;
    assert!(
        run.get(&r1.id).running(),
        "a handler pod is not health checked"
    );
    wait_delivery(&api, "webe", e1, "pending", 20).await;
    run.finish(&r1, 0).await;
    let d = wait_delivery(&api, "webe", e1, "delivered", 20).await;
    assert_eq!(d["attempts"], json!(1), "{d}");

    // A rotation between two runs: the second run has the current version.
    api.secret_rotate("tok", "secret-value-two").await.ok();
    let e2 = bump(&api, 2).await;
    let r2 = run.nth(2, 20).await;
    assert_eq!(r2.event_id(), e2);
    assert_eq!(
        r2.env["API_TOKEN"], "secret-value-two",
        "the current secret version"
    );
    assert_ne!(r1.key(), r2.key(), "a key of its own for every run");
    run.finish(&r2, 0).await;

    // The app's own pods (and `ev`'s): no NCA_* variable, no key, no handler secret.
    let mut checked = 0;
    for c in f.c.world.containers() {
        if c.op().as_deref() == Some("job") {
            continue;
        }
        checked += 1;
        for (k, v) in &c.spec.env {
            assert!(!k.starts_with("NCA_"), "{}: {k}", c.id);
            assert!(!v.starts_with("nca_v1"), "{}: a key in {k}", c.id);
            assert!(
                !v.contains("secret-value"),
                "{}: the handler's secret in {k}",
                c.id
            );
        }
    }
    assert!(
        checked >= 2,
        "the pods of webe and ev were checked ({checked})"
    );
    f.shutdown().await;
}

// ═════════════════════════════ resources and placement ═════════════════════════════

/// Pulls of an image containing `needle`, per node (index = node), from the fake Docker's log.
fn pulls(world: &support::FakeWorld, needle: &str) -> [usize; 8] {
    let mut per_node = [0usize; 8];
    for c in world.calls() {
        if let support::Op::Pull(img) = &c.op {
            if img.contains(needle) {
                per_node[c.machine] += 1;
            }
        }
    }
    per_node
}

/// RES-303: runs go only on controllers; the largest `cpu` and `memory` among an app's handlers
/// are held back on every controller (their available room drops by exactly that, and their
/// allocatable, v2.md §9) and not on workers; the handler images are pulled onto every
/// controller at deploy time, once, and a run does not pull again; a controller that joins
/// later pulls them too; removing the app releases the room. Control: the workers are roomy
/// (8 cores), so a scheduler that treated a run as an ordinary pod could put it there.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn res303_runs_only_on_controllers_inside_a_reservation_with_images_prepulled() {
    let mut f = fleet_with_spare(6, big(), vec![worker(8.0), worker(8.0)], 1, QUIET).await;
    let api = f.api();
    let world = f.c.world.clone();
    ev_setup_ready(&api).await;
    let nodes = [0usize, 1, 2, 3, 4];
    let mut before = Vec::new();
    for i in nodes {
        before.push(f.res(i).await);
    }
    let a = script(&f, "rsv-a");
    a.auto(0);
    let big_handler = h("app.updated", &image("rsv-a")).cpu(0.5).memory_mib(256);
    let small_handler = h("machine.lost", &image("rsv-b")).cpu(0.1).memory_mib(64);
    api.deploy(handler_app("rsv", vec![big_handler, small_handler]))
        .await
        .ok();
    // The reservation is the largest cpu and the largest memory among the app's handlers.
    let want_cpu = 500i64;
    let want_mem = 256 * MIB as i64;
    for i in nodes {
        let now = f.res(i).await;
        let (b, n) = (&before[i], &now);
        if i < 3 {
            assert_eq!(n[1].0, b[1].0 - want_cpu, "controller {i}: allocatable cpu");
            assert_eq!(
                n[1].1,
                b[1].1 - want_mem,
                "controller {i}: allocatable memory"
            );
            assert_eq!(n[3].0, b[3].0 - want_cpu, "controller {i}: available cpu");
            assert_eq!(
                n[3].1,
                b[3].1 - want_mem,
                "controller {i}: available memory"
            );
        } else {
            assert_eq!(n, b, "worker {i} is not touched by the reservation");
        }
    }

    // Prepull: every controller pulled both images, no worker did.
    wait_until(s_(30), "every controller pulled the handler images", || {
        let (x, y) = (pulls(&world, "hnd-rsv-a"), pulls(&world, "hnd-rsv-b"));
        async move { (x[..3].iter().all(|n| *n >= 1) && y[..3].iter().all(|n| *n >= 1)).then_some(()) }
    })
    .await;
    tokio::time::sleep(s_(2)).await;
    let (pa, pb) = (pulls(&world, "hnd-rsv-a"), pulls(&world, "hnd-rsv-b"));
    assert_eq!(&pa[3..], &[0; 5], "no worker pulls a handler image: {pa:?}");
    assert_eq!(&pb[3..], &[0; 5], "no worker pulls a handler image: {pb:?}");
    assert!(
        pa[..3].iter().all(|n| *n == 1),
        "each controller pulled once: {pa:?}"
    );

    // Runs: on controllers only, and no pull for them.
    for n in 1..=4 {
        bump(&api, n).await;
    }
    a.wait_count(4, 40).await;
    tokio::time::sleep(s_(1)).await;
    for r in a.runs() {
        assert!(r.node < 3, "a run went to node {} (a worker)", r.node);
    }
    assert_eq!(pulls(&world, "hnd-rsv-a"), pa, "a run pulled an image");
    assert!(
        world
            .containers()
            .iter()
            .filter(|c| c.machine >= 3)
            .all(|c| !c.spec.image.0.contains("hnd-rsv")),
        "a handler container on a worker"
    );

    // A controller that joins later pulls the images.
    f.join_controller(5, Default::default()).await;
    f.inject(5, &big()).await;
    // (`wait_applied` would wait for allocatable == capacity, which a reservation prevents.)
    let want_cap = (2000i64, 2048 * MIB as i64, 20 * 1024 * MIB as i64);
    wait_until(s_(60), "the new controller shows its size", || {
        let f = &f;
        async move { (f.res(5).await[0] == want_cap).then_some(()) }
    })
    .await;
    wait_until(
        s_(60),
        "the new controller pulled the handler image",
        || {
            let (x, y) = (pulls(&world, "hnd-rsv-a"), pulls(&world, "hnd-rsv-b"));
            async move { (x[5] >= 1 && y[5] >= 1).then_some(()) }
        },
    )
    .await;
    let late = f.res(5).await;
    assert_eq!(
        late[3].0,
        2000 - want_cpu,
        "the new controller holds the reservation too"
    );

    // Removal releases it.
    api.remove_app("rsv").await.ok();
    for i in nodes {
        let b = before[i];
        wait_until(s_(20), &format!("node {i} gets its room back"), || {
            let f = &f;
            async move { (f.res(i).await == b).then_some(()) }
        })
        .await;
    }
    assert_eq!(f.res(5).await[3].0, 2000, "the new controller too");
    f.shutdown().await;
}

/// RES-303: on a full cluster (no room for any ordinary pod) a run still starts within seconds
/// on a controller, and after a controller is lost the next run starts on a surviving one.
/// Control: an ordinary pod stays pending on the same cluster, so it was really full.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn res303_a_run_starts_on_a_full_cluster_and_on_any_surviving_controller() {
    let mut f = fleet(7, big(), vec![], QUIET).await;
    let api = f.api();
    ev_setup(&api).await;
    let s = script(&f, "full");
    s.hold();
    api.deploy(handler_app(
        "fc",
        vec![h("app.updated", &image("full")).cpu(0.5).memory_mib(256)],
    ))
    .await
    .ok();
    // Fill: one 1.0-core pod per controller, then a 0.4-core pod per controller.
    cap::deploy_and_wait(&api, mach::svc("fill-a", 1.0, 64).scale(3), (3, 0)).await;
    cap::deploy_and_wait(&api, mach::svc("fill-b", 0.4, 64).scale(3), (3, 0)).await;
    // No room left for an ordinary pod anywhere: it stays pending.
    api.deploy(mach::svc("probe", 0.2, 32)).await.ok();
    tokio::time::sleep(s_(2)).await;
    assert_eq!(
        cap::app_counts(&api, "probe").await,
        (0, 1),
        "the cluster is not full: an ordinary pod found room"
    );

    let t0 = Instant::now();
    let e1 = bump(&api, 1).await;
    let r1 = s.nth(1, 10).await;
    assert!(
        t0.elapsed() < s_(10),
        "the run took {:?} to start",
        t0.elapsed()
    );
    assert_eq!(r1.event_id(), e1);
    assert!(r1.node < 3);
    s.finish(&r1, 0).await;
    wait_delivery(&api, "fc", e1, "delivered", 20).await;

    // Lose a controller that is not the leader, then fire again.
    let leader = f.c.leader().await;
    let victim = (0..3)
        .find(|i| *i != leader && *i != r1.node)
        .unwrap_or((leader + 1) % 3);
    f.c.kill(victim).await;
    f.c.world.power_off(victim);
    let api = f.api();
    let e2 = wait_until(s_(30), "an event commits with two controllers", || {
        let api = api.clone();
        async move {
            let r = api.deploy(ev_app(2)).await;
            if !r.is_success() {
                return None;
            }
            let evs = api.events_after(0, &["app.updated"]).await;
            evs.last().and_then(|e| e["id"].as_u64())
        }
    })
    .await;
    let t1 = Instant::now();
    let r2 = s.nth(2, 15).await;
    assert!(t1.elapsed() < s_(15));
    assert_eq!(r2.event_id(), e2);
    assert_ne!(
        r2.node, victim,
        "the run went to the controller that is gone"
    );
    assert!(r2.node < 3);
    s.finish(&r2, 0).await;
    wait_delivery(&api, "fc", e2, "delivered", 20).await;
    f.shutdown().await;
}

/// The addresses a node's last policy allows to the metadata service.
fn imds_of(f: &mach::Fleet, node: usize) -> Vec<std::net::Ipv4Addr> {
    f.c.nodes[node]
        .net
        .last_policy()
        .map(|p| p.imds)
        .unwrap_or_default()
}

/// SEC-303 (in-process part): the instance metadata address is reachable only from handler
/// pods. The node's policy set lists exactly the addresses of the handler runs placed on it
/// (`imds`), never an app pod's, and shrinks when the run ends; the app's own pods carry no
/// daemon credential (the live reachability of 169.254.169.254 is not testable in-process).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn sec303_only_handler_pods_are_allowed_to_the_metadata_address() {
    let f = fleet(0, big(), vec![], QUIET).await;
    let api = f.api();
    ev_setup(&api).await;
    let s = script(&f, "imds");
    s.hold();
    let dep = f
        .deploy(with_handlers(
            mach::svc("webm", 0.05, 32).scale(3),
            vec![h("app.updated", &image("imds"))],
        ))
        .await;
    f.wait_ready(&dep, 30).await;
    let app_ips: Vec<std::net::Ipv4Addr> =
        f.c.world
            .running()
            .iter()
            .filter(|c| c.op().as_deref() != Some("job"))
            .filter_map(|c| c.spec.ip)
            .collect();
    assert!(app_ips.len() >= 3, "{app_ips:?}");
    let e1 = bump(&api, 1).await;
    let r = s.nth(1, 20).await;
    assert_eq!(r.event_id(), e1);
    let ip = r.ip.expect("the run has a pod address");
    let node = r.node;
    wait_until(
        s_(15),
        "the host of the run allows its address to the metadata service",
        || {
            let f = &f;
            async move { imds_of(f, node).contains(&ip).then_some(()) }
        },
    )
    .await;
    for n in 0..3 {
        let list = imds_of(&f, n);
        if n != node {
            assert!(
                !list.contains(&ip),
                "node {n} allows {ip} but does not run it"
            );
        }
        for a in &app_ips {
            assert!(
                !list.contains(a),
                "node {n}: an app pod ({a}) may reach the metadata service"
            );
        }
    }
    s.finish(&r, 0).await;
    wait_until(s_(15), "the address is withdrawn when the run ends", || {
        let f = &f;
        async move { (!imds_of(f, node).contains(&ip)).then_some(()) }
    })
    .await;
    f.shutdown().await;
}

// ═════════════════════════════ the per-run key ═════════════════════════════

/// SEC-302: the scope of a run's key follows the event family: `infrastructure` for
/// `machine.*` (also `capacity.*`, `volume.*`), `read` for the rest, never `admin`. Two calls
/// confirm it for each: an infrastructure key invites a worker and cannot deploy or list apps; a
/// read key lists apps and cannot invite. Control: the admin key makes every one of them.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn sec302_the_scope_of_a_key_follows_the_event_family_and_is_never_admin() {
    let mut f = fleet(1, big(), vec![], QUIET).await;
    let api = f.api();
    ev_setup(&api).await;
    let (i, r) = (script(&f, "scopei"), script(&f, "scoper"));
    i.hold();
    r.hold();
    api.deploy(handler_app("hi", vec![h("machine.*", &image("scopei"))]))
        .await
        .ok();
    api.deploy(handler_app("hr", vec![h("app.updated", &image("scoper"))]))
        .await
        .ok();
    // The infrastructure event: a worker joins.
    let inv = api.invite_with("worker", None, 600_000, 1, true).await;
    cap::join_by_invite(&mut f, worker(1.0), &inv.value, None).await;
    let run_i = i.nth(1, 30).await;
    assert!(
        run_i.event()["type"]
            .as_str()
            .unwrap()
            .starts_with("machine."),
        "{}",
        run_i.event()
    );
    let pi = probe(&run_i.client()).await;
    // The read event.
    bump(&api, 1).await;
    let run_r = r.nth(1, 30).await;
    let pr = probe(&run_r.client()).await;
    // Control: the admin key.
    let pa = probe(&api).await;

    let ok = |s: u16| (200..300).contains(&s);
    assert_eq!(
        pi["invite.worker"], 201,
        "infrastructure invites a worker: {pi:?}"
    );
    assert_eq!(pi["apps.deploy"], 403, "{pi:?}");
    assert_eq!(pi["apps.list"], 403, "{pi:?}");
    assert_eq!(pi["invite.controller"], 403, "{pi:?}");
    assert_eq!(pi["tokens.create.admin"], 403, "never admin: {pi:?}");
    assert_eq!(pi["machines.list"], 200, "{pi:?}");
    assert_eq!(pi["cluster.status"], 200, "{pi:?}");
    assert_eq!(pi["events.list"], 403, "{pi:?}");
    assert_eq!(pi["secrets.list"], 403, "{pi:?}");
    assert_eq!(pi["tokens.list"], 403, "{pi:?}");

    assert_eq!(pr["apps.list"], 200, "read lists apps: {pr:?}");
    assert_eq!(pr["invite.worker"], 403, "read cannot invite: {pr:?}");
    assert_eq!(pr["apps.deploy"], 403, "{pr:?}");
    assert_eq!(pr["invite.controller"], 403, "{pr:?}");
    assert_eq!(pr["tokens.create.admin"], 403, "never admin: {pr:?}");
    assert_eq!(pr["tokens.list"], 403, "{pr:?}");
    assert_eq!(pr["machines.list"], 200, "{pr:?}");
    assert_eq!(pr["events.list"], 200, "{pr:?}");

    assert!(ok(pa["apps.deploy"]) && ok(pa["invite.worker"]) && ok(pa["invite.controller"]));
    assert!(
        ok(pa["tokens.create.admin"]) && ok(pa["apps.list"]),
        "{pa:?}"
    );
    f.shutdown().await;
}

/// SEC-302: a key works while its run goes and is refused within 5 s of the run's end: after
/// exit 0, when the app is removed, and when the handler is removed from the app. (Each time the
/// same key answers 200 before the end: the check can tell the two states apart.)
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn sec302_a_key_dies_with_its_run() {
    let f = fleet(2, big(), vec![], QUIET).await;
    let api = f.api();
    ev_setup(&api).await;
    let (s, s2) = (script(&f, "kd"), script(&f, "ke"));
    s.hold();
    s2.hold();
    api.deploy(handler_app("kd1", vec![h("app.updated", &image("kd"))]))
        .await
        .ok();
    let five = s_(5);

    // (a) The run ends with exit 0.
    bump(&api, 1).await;
    let r1 = s.nth(1, 20).await;
    let (addr, k1) = (r1.endpoint_addr(), r1.key());
    assert_eq!(
        key_status(addr, &k1).await,
        200,
        "the key works while the run goes"
    );
    s.finish(&r1, 0).await;
    let took = wait_refused(addr, &k1, Instant::now(), 20).await;
    assert!(took <= five, "refused only {took:?} after the run ended");

    // (b) The app is removed under a running run.
    bump(&api, 2).await;
    let r2 = s.nth(2, 20).await;
    let k2 = r2.key();
    assert_eq!(key_status(addr, &k2).await, 200);
    api.remove_app("kd1").await.ok();
    let took = wait_refused(addr, &k2, Instant::now(), 20).await;
    assert!(
        took <= five,
        "refused only {took:?} after the app was removed"
    );
    s.ended(&r2.id, 20).await;

    // (c) The handler is removed from the app under a running run.
    api.deploy(handler_app("kd3", vec![h("app.updated", &image("ke"))]))
        .await
        .ok();
    bump(&api, 3).await;
    let r3 = s2.nth(1, 20).await;
    let k3 = r3.key();
    assert_eq!(key_status(r3.endpoint_addr(), &k3).await, 200);
    api.deploy(handler_app(
        "kd3",
        vec![h("machine.lost", &image("kd-other"))],
    ))
    .await
    .ok();
    let took = wait_refused(r3.endpoint_addr(), &k3, Instant::now(), 20).await;
    assert!(
        took <= five,
        "refused only {took:?} after the handler was removed"
    );
    f.shutdown().await;
}

/// SEC-302: every run and every attempt has a key of its own; the key of an attempt that was
/// replaced by the next attempt is refused while the new one works.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn sec302_every_run_and_every_attempt_has_its_own_key() {
    let f = fleet(3, big(), vec![], QUIET).await;
    let api = f.api();
    ev_setup(&api).await;
    let s = script(&f, "ek");
    s.hold();
    api.deploy(handler_app("ek", vec![h("app.updated", &image("ek"))]))
        .await
        .ok();
    let e1 = bump(&api, 1).await;
    let e2 = bump(&api, 2).await;
    let r1 = s.nth(1, 20).await;
    s.finish(&r1, 1).await; // attempt 1 of event 1 fails
    let r2 = s.nth(2, 20).await; // attempt 2 of event 1
    assert_eq!((r1.event_id(), r2.event_id()), (e1, e1));
    assert_eq!((r1.attempt(), r2.attempt()), (1, 2));
    assert_eq!(r1.run_id(), r2.run_id(), "one run, two attempts");
    assert_ne!(r1.key(), r2.key(), "a new key for the new attempt");
    assert_eq!(key_status(r2.endpoint_addr(), &r2.key()).await, 200);
    assert_eq!(
        key_status(r1.endpoint_addr(), &r1.key()).await,
        401,
        "the replaced attempt's key still works"
    );
    s.finish(&r2, 0).await;
    let r3 = s.nth(3, 20).await; // event 2
    assert_eq!(r3.event_id(), e2);
    assert_ne!(r3.run_id(), r2.run_id());
    let keys = [r1.key(), r2.key(), r3.key()];
    assert!(keys.iter().all(|k| k.starts_with("nca_v1")));
    assert!(keys[0] != keys[2] && keys[1] != keys[2], "{keys:?}");
    s.finish(&r3, 0).await;
    f.shutdown().await;
}

/// SEC-302: the key of a failed attempt is refused soon after the attempt ends (the rubric:
/// within 5 s, also after a crash or a timeout kill), not only when the next attempt replaces
/// it. After the fourth failure the next attempt is 8 s away, so a key that is still valid
/// 5 s after the attempt died stays valid for a dead attempt.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn sec302_the_key_of_a_failed_attempt_is_refused_within_five_seconds() {
    let f = fleet(4, big(), vec![], QUIET).await;
    let api = f.api();
    ev_setup(&api).await;
    let s = script(&f, "fk");
    s.hold();
    api.deploy(handler_app("fk", vec![h("app.updated", &image("fk"))]))
        .await
        .ok();
    bump(&api, 1).await;
    for k in 1..=3 {
        let r = s.nth(k, 30).await;
        s.finish(&r, 1).await;
    }
    let r4 = s.nth(4, 30).await;
    let (addr, k4) = (r4.endpoint_addr(), r4.key());
    assert_eq!(
        key_status(addr, &k4).await,
        200,
        "the key works while its attempt goes"
    );
    // The container crashes (killed): the attempt is over, the next one is 8 s away.
    assert_eq!(f.c.world.crash(&r4.alloc), 1);
    let t0 = Instant::now();
    let took = wait_refused(addr, &k4, t0, 14).await;
    assert!(
        took <= s_(5),
        "the key of a dead attempt still worked {took:?} after it crashed"
    );
    f.shutdown().await;
}

/// SEC-302 (no leak): across a run's attempts, no key value (whole, its secret part, or in hex,
/// base64, URL or JSON-escaped form) appears in any event, delivery, app, pod, machine or log
/// answer, in the pods' logs, or in the daemon's own log. Control: the scan does find the key in
/// the container's environment, where it is meant to be.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn sec302_a_key_appears_in_no_event_delivery_answer_or_log() {
    let f = fleet(5, big(), vec![], QUIET).await;
    let api = f.api();
    ev_setup(&api).await;
    let s = script(&f, "lk");
    s.hold();
    api.deploy(handler_app("lk", vec![h("app.updated", &image("lk"))]))
        .await
        .ok();
    bump(&api, 1).await;
    bump(&api, 2).await;
    let r1 = s.nth(1, 20).await;
    s.finish(&r1, 1).await;
    let r2 = s.nth(2, 20).await;
    s.finish(&r2, 0).await;
    let r3 = s.nth(3, 20).await;
    s.finish(&r3, 0).await;
    wait_all_delivered(&api, "lk", 2, 20).await;

    let runs = [r1, r2, r3];
    let mut needles: Vec<(String, String)> = Vec::new();
    for (n, r) in runs.iter().enumerate() {
        let k = r.key();
        needles.push((format!("key {n}"), k.clone()));
        if let Some(secret) = k.rsplit('.').next() {
            assert!(secret.len() >= 16, "the secret part of a key is long");
            needles.push((format!("secret part of key {n}"), secret.to_string()));
        }
    }
    let refs: Vec<(&str, &str)> = needles
        .iter()
        .map(|(a, b)| (a.as_str(), b.as_str()))
        .collect();

    // Control: the environment holds the key, and the scan sees it.
    let env_dump = format!("{:?}", runs[0].env);
    assert!(
        !support::v2_secrets_events::find_leaks(env_dump.as_bytes(), &refs[..1]).is_empty(),
        "the scan cannot see a key it is shown"
    );
    let logs = captured_logs();
    assert!(
        logs.len() > 2000,
        "the daemon's log was not captured ({} bytes)",
        logs.len()
    );

    let stacks = haystacks(&api, &["lk", "ev"]).await;
    assert!(stacks.len() > 20, "{} places looked at", stacks.len());
    let mut leaks = Vec::new();
    for (name, text) in &stacks {
        for hit in support::v2_secrets_events::find_leaks(text.as_bytes(), &refs) {
            leaks.push(format!("{name}: {hit}"));
        }
    }
    assert!(leaks.is_empty(), "keys leaked: {leaks:?}");
    f.shutdown().await;
}

// ═════════════════════════════ results and retries ═════════════════════════════

/// COR-318: while a run goes it is a pod of its app with `kind: "handler"` (the app's pods are
/// `app`), on the machine's pod list too; the app's status counts leave it out; the app's logs
/// leave it out unless it is named; its output is read by pod id during the run and after; the
/// delivery names that pod; a pod that is not the app's is `404`. Control: the two app pods are
/// listed and counted exactly as before the run.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor318_a_run_is_a_handler_pod_of_its_app_and_inert_to_the_apps_own_pods() {
    let f = fleet(6, big(), vec![], QUIET).await;
    let api = f.api();
    ev_setup(&api).await;
    let s = script(&f, "vis");
    s.hold();
    let app = with_handlers(
        app_json("web")
            .cpu(0.05)
            .memory(32 * MIB)
            .health("/h")
            .scale(2),
        vec![h("app.updated", &image("vis"))],
    );
    let dep = api.deploy(app).await.ok();
    api.wait_ready(dep["id"].as_str().unwrap(), s_(40)).await;
    let before = api.app_status("web").await.ok();
    assert_eq!(before["desired_pods"], json!(2), "{before}");
    assert_eq!(before["ready_pods"], json!(2), "{before}");

    let e1 = bump(&api, 1).await;
    let r1 = s.nth(1, 20).await;
    let mut kinds = pod_kinds(&api, "web").await;
    kinds.sort();
    assert_eq!(kinds, vec!["app", "app", "handler"]);
    let pods = api.pods("web").await;
    let hp = pods
        .iter()
        .find(|p| p["kind"] == json!("handler"))
        .expect("a handler pod");
    assert_eq!(hp["id"], json!(r1.pod_id()), "{hp}");
    assert_eq!(hp["app_id"], json!("web"));
    assert_eq!(hp["machine_id"], json!(f.id(r1.node)), "{hp}");
    // (The pod's `image` is checked by `cor318_a_handler_pod_shows_its_image`.)
    let on_machine = api
        .get(&format!("/v2/machines/{}/pods", f.id(r1.node)))
        .await
        .items();
    assert!(
        on_machine
            .iter()
            .any(|p| p["id"] == json!(r1.pod_id()) && p["kind"] == json!("handler")),
        "the machine's pod list includes the run"
    );
    let during = api.app_status("web").await.ok();
    for k in [
        "desired_pods",
        "ready_pods",
        "running_pods",
        "pending_pods",
        "generation",
    ] {
        assert_eq!(
            during[k], before[k],
            "{k} changed while a run goes: {during}"
        );
    }
    // The app's logs without a pod id leave the run out.
    let all = api.get("/v2/apps/web/logs").await;
    assert_eq!(all.status, 200);
    for l in all.lines() {
        assert_ne!(l["pod_id"], json!(r1.pod_id()), "{l}");
    }
    // Named, the run's output is read while it goes.
    let named = api
        .call("GET", "/v2/apps/web/logs")
        .query("pod_id", &r1.pod_id())
        .send()
        .await;
    assert_eq!(named.status, 200, "{}", named.summary());
    assert!(!named.lines().is_empty(), "the run's log is empty");
    s.finish(&r1, 0).await;
    let d = wait_delivery(&api, "web", e1, "delivered", 20).await;
    assert_eq!(d["pod_id"], json!(r1.pod_id()), "{d}");
    assert_eq!(d["attempts"], json!(1));
    // After the run: still readable, no longer a pod.
    let after = api
        .call("GET", "/v2/apps/web/logs")
        .query("pod_id", &r1.pod_id())
        .send()
        .await;
    assert_eq!(after.status, 200, "{}", after.summary());
    let lines = after.lines();
    assert!(!lines.is_empty());
    for l in &lines {
        assert_eq!(l["pod_id"], json!(r1.pod_id()));
        assert!(
            l["message"].as_str().unwrap().contains("fake log line"),
            "{l}"
        );
    }
    wait_until(s_(10), "the finished run leaves the pod list", || {
        let api = api.clone();
        async move { (pod_kinds(&api, "web").await == vec!["app", "app"]).then_some(()) }
    })
    .await;
    api.call("GET", "/v2/apps/web/logs")
        .query("pod_id", "web:h-000000000000.hr-0000000000000000:1")
        .send()
        .await
        .expect_error(404, "not_found");
    api.call("GET", "/v2/apps/ev/logs")
        .query("pod_id", &r1.pod_id())
        .send()
        .await
        .expect_error(404, "not_found");
    f.shutdown().await;
}

/// FT-305: a failed run is retried with the same event after 1 s, 2 s, 4 s, each gap within
/// `[delay - 0.25 s, delay + 3.5 s]`; the event (`NCA_EVENT`) is identical in every attempt;
/// `Delivery.attempts` counts them and `message` states the last failure while it waits; the
/// run ends `delivered` after exit 0. (A constant 1 s delay would fail the second gap.) The cap
/// of 5 minutes and the ten attempts of an ordinary event are not testable in real time.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft305_failed_runs_are_retried_with_a_doubling_backoff_and_the_same_event() {
    let f = fleet(7, big(), vec![], QUIET).await;
    let api = f.api();
    ev_setup(&api).await;
    let s = script(&f, "bo");
    s.hold();
    api.deploy(handler_app("bo", vec![h("app.updated", &image("bo"))]))
        .await
        .ok();
    let e1 = bump(&api, 1).await;
    let mut runs: Vec<Run> = Vec::new();
    let mut gaps: Vec<i64> = Vec::new();
    let mut prev_end = 0;
    for k in 1..=3 {
        let r = s.nth(k, 30).await;
        if k > 1 {
            gaps.push(r.started_at.unwrap() - prev_end);
        }
        runs.push(r.clone());
        prev_end = s.finish(&r, 1).await;
    }
    // While it waits, the delivery says so.
    wait_until(s_(3), "the delivery says attempt 3 failed", || {
        let api = api.clone();
        async move {
            let d = delivery_of(&api, "bo", e1).await?;
            (d["state"] == json!("pending")
                && d["attempts"] == json!(3)
                && d["message"] == json!("attempt 3 failed; retrying"))
            .then_some(())
        }
    })
    .await;
    let r4 = s.nth(4, 30).await;
    gaps.push(r4.started_at.unwrap() - prev_end);
    runs.push(r4.clone());
    s.finish(&r4, 0).await;
    let d = wait_delivery(&api, "bo", e1, "delivered", 20).await;
    assert_eq!(d["attempts"], json!(4), "{d}");
    assert!(d["message"].is_null(), "{d}");
    assert_eq!(
        deliveries(&api, "bo").await.len(),
        1,
        "one delivery for the event"
    );
    for (k, (g, want)) in gaps.iter().zip([1000i64, 2000, 4000]).enumerate() {
        assert!(
            *g >= want - 250 && *g <= want + 3500,
            "gap {} was {g} ms, expected about {want} ms (gaps {gaps:?})",
            k + 1
        );
    }
    assert!(
        gaps[1] > gaps[0] + 500 && gaps[2] > gaps[1] + 1000,
        "not doubling: {gaps:?}"
    );
    let first = runs[0].event_text();
    for r in &runs {
        assert_eq!(r.event_text(), first, "the same event in every attempt");
        assert_eq!(r.event_id(), e1);
        assert_eq!(r.run_id(), runs[0].run_id(), "one run");
    }
    assert_eq!(
        runs.iter().map(Run::attempt).collect::<Vec<_>>(),
        vec![1, 2, 3, 4]
    );
    f.shutdown().await;
}

/// FT-305: a run still going at its `timeout` is killed, counted as failed and retried. The
/// handler with the 2 s timeout is killed about 2 s after it started (the same kind of handler
/// with the default 5 minutes is still going at that moment: the control), its next attempt
/// has the same event and another key.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft305_a_run_past_its_timeout_is_killed_and_retried() {
    let f = fleet(0, big(), vec![], QUIET).await;
    let api = f.api();
    ev_setup(&api).await;
    let (slow, calm) = (script(&f, "slow"), script(&f, "calm"));
    slow.hold();
    calm.hold();
    api.deploy(handler_app(
        "sl",
        vec![h("app.updated", &image("slow")).timeout_ms(2000)],
    ))
    .await
    .ok();
    api.deploy(handler_app("ca", vec![h("app.updated", &image("calm"))]))
        .await
        .ok();
    let e1 = bump(&api, 1).await;
    let r1 = slow.nth(1, 20).await;
    let c1 = calm.nth(1, 20).await;
    let killed = wait_until(s_(15), "the slow run is killed", || {
        let slow = slow.clone();
        let id = r1.id.clone();
        async move { (!slow.get(&id).running()).then(cap::now_ms) }
    })
    .await;
    let lived = killed - r1.started_at.unwrap();
    assert!(
        (1800..=6500).contains(&lived),
        "killed {lived} ms after it started, the timeout is 2000 ms"
    );
    assert!(calm.get(&c1.id).running(), "the default timeout is not 2 s");
    // Retried: same event, another key, a second attempt on record.
    let r2 = slow.nth(2, 20).await;
    assert_eq!(r2.event_id(), e1);
    assert_eq!(r2.run_id(), r1.run_id());
    assert_ne!(r2.key(), r1.key());
    slow.finish(&r2, 0).await;
    let d = wait_delivery(&api, "sl", e1, "delivered", 20).await;
    assert_eq!(d["attempts"], json!(2), "{d}");
    calm.finish(&c1, 0).await;
    let d = wait_delivery(&api, "ca", e1, "delivered", 20).await;
    assert_eq!(d["attempts"], json!(1), "{d}");
    f.shutdown().await;
}

/// FT-305: a run whose container crashes (killed, exit 137) is retried with the same event.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft305_a_crashed_run_is_retried_with_the_same_event() {
    let f = fleet(1, big(), vec![], QUIET).await;
    let api = f.api();
    ev_setup(&api).await;
    let s = script(&f, "cr");
    s.hold();
    api.deploy(handler_app("cr", vec![h("app.updated", &image("cr"))]))
        .await
        .ok();
    let e1 = bump(&api, 1).await;
    let r1 = s.nth(1, 20).await;
    assert_eq!(f.c.world.crash(&r1.alloc), 1);
    let r2 = s.nth(2, 20).await;
    assert_eq!(r2.event_id(), e1);
    assert_eq!(r2.attempt(), 2);
    s.finish(&r2, 0).await;
    let d = wait_delivery(&api, "cr", e1, "delivered", 20).await;
    assert_eq!(d["attempts"], json!(2), "{d}");
    f.shutdown().await;
}

/// FT-305: the retries of a run end when its handler is removed from the app: the delivery is
/// `failed` with the reason, no further attempt starts, and the run's key is refused. (The
/// give-up after ten attempts of an ordinary event is not testable in real time: 511 s.)
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft305_removing_the_handler_ends_its_retries_and_says_why() {
    let f = fleet(2, big(), vec![], QUIET).await;
    let api = f.api();
    ev_setup(&api).await;
    let s = script(&f, "gu");
    s.hold();
    api.deploy(handler_app("gu", vec![h("app.updated", &image("gu"))]))
        .await
        .ok();
    let e1 = bump(&api, 1).await;
    let r1 = s.nth(1, 20).await;
    s.finish(&r1, 1).await;
    let r2 = s.nth(2, 20).await;
    s.finish(&r2, 1).await; // the next attempt is 2 s away
    let key = r2.key();
    api.deploy(handler_app(
        "gu",
        vec![h("machine.lost", &image("gu-other"))],
    ))
    .await
    .ok();
    let d = wait_delivery(&api, "gu", e1, "failed", 20).await;
    assert!(
        d["message"]
            .as_str()
            .unwrap_or("")
            .contains("handler was removed"),
        "{d}"
    );
    assert_eq!(d["attempts"], json!(2), "{d}");
    tokio::time::sleep(s_(4)).await;
    assert_eq!(
        s.count(),
        2,
        "an attempt started after the handler was removed"
    );
    assert_eq!(key_status(r2.endpoint_addr(), &key).await, 401);
    f.shutdown().await;
}

/// Waits until no delivery of `app` is `pending`; returns them.
async fn settle_deliveries(api: &V2, app: &str, secs: u64) -> Vec<Value> {
    wait_until(s_(secs), "every delivery is finished", || {
        let api = api.clone();
        let app = app.to_string();
        async move {
            let all = deliveries(&api, &app).await;
            (!all.is_empty() && all.iter().all(|d| d["state"] != json!("pending"))).then_some(all)
        }
    })
    .await
}

/// FT-305: a `capacity.needed` run that fails is retried (not given up after ten attempts)
/// as long as the shortage it reports lasts; once a machine that fits has joined the delivery
/// ends `failed` with "no longer applies" and no further attempt starts. Control: before the
/// join the handler is retried at least four times (an ordinary event would be too, but the
/// end after the join is the point).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft305_capacity_needed_is_retried_only_while_the_shortage_lasts() {
    let mut f = fleet(3, cap::ctl(), vec![worker(1.0)], cap::T).await;
    let api = f.api();
    let s = script(&f, "capn");
    s.auto(1);
    api.deploy(handler_app(
        "capn",
        vec![h("capacity.needed", &image("capn"))],
    ))
    .await
    .ok();
    api.deploy(cap::pod("big", 3.0, 128)).await.ok();
    let ev = cap::wait_events(&api, "capacity.needed", 1, 30, "the shortage is reported").await;
    let e1 = ev[0]["id"].as_u64().unwrap();
    let runs = s.wait_count(4, 40).await;
    assert!(runs.iter().all(|r| r.event_id() == e1 || r.event_id() > e1));
    // The shortage ends: a machine that fits joins.
    let inv = api.invite_with("worker", None, 600_000, 1, true).await;
    cap::join_by_invite(&mut f, worker(4.0), &inv.value, None).await;
    cap::wait_counts(&api, "big", (1, 0), 40).await;
    let d = wait_delivery(&api, "capn", e1, "failed", 40).await;
    let m = d["message"].as_str().unwrap_or("");
    assert!(m.contains("no longer applies"), "{d}");
    assert!(d["attempts"].as_u64().unwrap() >= 4, "{d}");
    settle_deliveries(&api, "capn", 40).await;
    // No further attempt of this event (a later, stale re-emit of the shortage may get one
    // attempt of its own, which fails as "no longer applies").
    let of_e1 = |s: &Script| s.runs().iter().filter(|r| r.event_id() == e1).count();
    let n = of_e1(&s);
    tokio::time::sleep(s_(6)).await;
    assert_eq!(
        of_e1(&s),
        n,
        "an attempt of the event started after the shortage was over"
    );
    f.shutdown().await;
}

/// FT-305: a `machine.idle` run that fails is retried while that machine is still idle;
/// when a pod lands on it the delivery ends `failed` with "no longer applies" and no further
/// attempt starts.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft305_machine_idle_is_retried_only_while_the_machine_is_idle() {
    let f = fleet(4, cap::ctl(), vec![worker(2.0), worker(2.0)], QUIET).await;
    let api = f.api();
    let s = script(&f, "idl");
    s.auto(1);
    api.deploy(handler_app("idl", vec![h("machine.idle", &image("idl"))]))
        .await
        .ok();
    cap::deploy_and_wait(&api, cap::pod("keep", 0.5, 64), (1, 0)).await;
    cap::release_idle(&f, cap::T).await;
    let ev = cap::wait_events(&api, "machine.idle", 1, 30, "one machine is idle").await;
    let e1 = ev[0]["id"].as_u64().unwrap();
    let x = ev[0]["data"]["machine_id"].as_str().unwrap().to_string();
    let xi = f.idx_of(&x).expect("the idle machine is a node");
    s.wait_count(3, 40).await;
    // A pod lands on it (it is the only machine with 1.9 free cores).
    api.deploy(cap::pod("fill", 1.9, 64)).await.ok();
    cap::wait_counts(&api, "fill", (1, 0), 30).await;
    assert_eq!(
        f.placement("fill").await,
        vec![xi],
        "the pod did not land on the idle machine"
    );
    let d = wait_delivery(&api, "idl", e1, "failed", 40).await;
    assert!(
        d["message"]
            .as_str()
            .unwrap_or("")
            .contains("no longer applies"),
        "{d}"
    );
    settle_deliveries(&api, "idl", 40).await;
    let n = s.count();
    tokio::time::sleep(s_(6)).await;
    assert_eq!(
        s.count(),
        n,
        "an attempt started for a machine that is not idle"
    );
    f.shutdown().await;
}

/// FT-305: a `volume.create` run that fails is retried until the request is answered;
/// the answer (`volumes.ready`) ends the retries with "no longer applies".
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft305_volume_request_is_retried_until_it_is_answered() {
    let f = fleet(5, big(), vec![], QUIET).await;
    let api = f.api();
    let s = script(&f, "vr");
    s.auto(1);
    api.deploy(handler_app("vr", vec![h("volume.create", &image("vr"))]))
        .await
        .ok();
    api.deploy(mach::svc("db", 0.05, 32).volume("/data", "d", "shared", Some(1 << 30)))
        .await
        .ok();
    let ev = cap::wait_events(&api, "volume.create", 1, 30, "the volume is requested").await;
    let e1 = ev[0]["id"].as_u64().unwrap();
    let vid = ev[0]["data"]["volume_id"].as_str().unwrap().to_string();
    s.wait_count(3, 40).await;
    let r = api
        .post(
            &format!("/v2/volumes/{vid}:ready"),
            json!({"external_id": "fs-1", "nfs": "10.0.0.9:/export", "device": null}),
        )
        .await
        .ok();
    assert_eq!(r["applied"], json!(true), "{r}");
    let d = wait_delivery(&api, "vr", e1, "failed", 40).await;
    assert!(
        d["message"]
            .as_str()
            .unwrap_or("")
            .contains("no longer applies"),
        "{d}"
    );
    settle_deliveries(&api, "vr", 40).await;
    let n = s.count();
    tokio::time::sleep(s_(6)).await;
    assert_eq!(
        s.count(),
        n,
        "an attempt started after the request was answered"
    );
    f.shutdown().await;
}

// ═════════════════════════════ lifecycle ═════════════════════════════

/// COR-318 / COR-326: stopping an app stops its run (key refused, delivery `failed` saying the
/// event comes again), nothing starts while it is stopped (events that commit meanwhile wait),
/// and `:start` delivers the event again and then the later ones, in order. `:restart` of a
/// handler-only app is a `409`. Control: another app's handler is not touched by the stop.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor326_stop_ends_the_run_and_start_delivers_the_events_again_in_order() {
    let f = fleet(6, big(), vec![], QUIET).await;
    let api = f.api();
    ev_setup(&api).await;
    let (s, o) = (script(&f, "lc"), script(&f, "oth"));
    s.hold();
    o.auto(0);
    api.deploy(handler_app("lc", vec![h("app.updated", &image("lc"))]))
        .await
        .ok();
    api.deploy(handler_app("oth", vec![h("app.updated", &image("oth"))]))
        .await
        .ok();
    api.app_action("lc", "restart")
        .await
        .expect_error(409, "conflict");
    let e1 = bump(&api, 1).await;
    let r1 = s.nth(1, 20).await;
    let key = r1.key();
    assert_eq!(key_status(r1.endpoint_addr(), &key).await, 200);
    api.app_action("lc", "stop").await.ok();
    s.ended(&r1.id, 20).await;
    let took = wait_refused(r1.endpoint_addr(), &key, Instant::now(), 20).await;
    assert!(took <= s_(5), "{took:?}");
    let d = wait_delivery(&api, "lc", e1, "failed", 20).await;
    assert!(
        d["message"].as_str().unwrap_or("").contains("stopped"),
        "{d}"
    );
    // Events that commit while it is stopped wait.
    let e2 = bump(&api, 2).await;
    let e3 = bump(&api, 3).await;
    tokio::time::sleep(s_(4)).await;
    assert_eq!(s.count(), 1, "a run started while the app was stopped");
    wait_delivery(&api, "oth", e3, "delivered", 20).await;
    api.app_action("lc", "start").await.ok();
    let mut order = Vec::new();
    for k in 2..=4 {
        let r = s.nth(k, 30).await;
        order.push(r.event_id());
        s.finish(&r, 0).await;
    }
    assert_eq!(
        order,
        vec![e1, e2, e3],
        "after the start the events come in order"
    );
    for e in [e1, e2, e3] {
        wait_delivery(&api, "lc", e, "delivered", 20).await;
    }
    f.shutdown().await;
}

/// EDGE-019 (handlers): removing an app that has a run going stops its container, refuses the
/// key, answers `404` for its deliveries, releases the reservation, and starts nothing for later
/// events.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge019_removing_an_app_stops_its_run_and_releases_the_reservation() {
    let f = fleet(7, big(), vec![], QUIET).await;
    let api = f.api();
    ev_setup_ready(&api).await;
    let mut before_all = Vec::new();
    for i in 0..3 {
        before_all.push(f.res(i).await);
    }
    let before = before_all[0];
    let s = script(&f, "rm");
    s.hold();
    api.deploy(handler_app(
        "rmv",
        vec![h("app.updated", &image("rm")).cpu(0.3).memory_mib(128)],
    ))
    .await
    .ok();
    assert_eq!(
        f.res(0).await[3].0,
        before[3].0 - 300,
        "the reservation is held"
    );
    bump(&api, 1).await;
    let r1 = s.nth(1, 20).await;
    let key = r1.key();
    assert_eq!(key_status(r1.endpoint_addr(), &key).await, 200);
    api.remove_app("rmv").await.ok();
    s.ended(&r1.id, 20).await;
    let took = wait_refused(r1.endpoint_addr(), &key, Instant::now(), 20).await;
    assert!(took <= s_(5), "{took:?}");
    api.get("/v2/apps/rmv/deliveries")
        .await
        .expect_error(404, "not_found");
    for i in 0..3 {
        let want = before_all[i];
        let t0 = Instant::now();
        while f.res(i).await != want && t0.elapsed() < s_(20) {
            tokio::time::sleep(ms(200)).await;
        }
        assert_eq!(
            f.res(i).await,
            want,
            "node {i}: the reservation was not released"
        );
    }
    bump(&api, 2).await;
    tokio::time::sleep(s_(3)).await;
    assert_eq!(s.count(), 1, "a run started for an app that was removed");
    f.shutdown().await;
}

// ═════════════════════════════ resilience ═════════════════════════════

/// FT-305 / CON-302: the leader is killed and every controller restarted in turn while runs go:
/// every event is delivered, each at least once and at most twice started (a run that a restart
/// interrupted may be started again), in the order the events were committed, and events that
/// commit after the restarts are delivered too.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft305_con302_leader_kill_and_restart_of_every_controller_deliver_every_event() {
    let mut f = fleet(0, big(), vec![], QUIET).await;
    let api = f.api();
    ev_setup(&api).await;
    let s = script(&f, "rs");
    s.world.exit_after("fixture/hnd-rs", 0, ms(1500));
    api.deploy(handler_app("rs", vec![h("app.updated", &image("rs"))]))
        .await
        .ok();
    let mut want = Vec::new();
    for n in 1..=4 {
        want.push(bump(&api, n).await);
    }
    s.nth(1, 20).await;
    let leader = f.c.leader().await;
    let mut order = vec![leader];
    order.extend((0..3).filter(|i| *i != leader));
    for i in order {
        f.bounce(i).await;
    }
    let api = f.api();
    let late = wait_until(s_(60), "an event commits after the restarts", || {
        let api = api.clone();
        async move {
            let before = last_id(&api, "app.updated").await;
            let r = api.deploy(ev_app(99)).await;
            if !r.is_success() {
                return None;
            }
            api.events_after(before, &["app.updated"])
                .await
                .iter()
                .find(|e| e["app_id"] == json!("ev"))
                .and_then(|e| e["id"].as_u64())
        }
    })
    .await;
    want.push(late);
    let all = wait_all_delivered(&api, "rs", want.len(), 120).await;
    assert!(
        all.iter().all(|d| d["state"] == json!("delivered")),
        "{all:?}"
    );
    let mut per_event: std::collections::BTreeMap<u64, usize> = Default::default();
    for r in s.runs() {
        *per_event.entry(r.event_id()).or_default() += 1;
    }
    for e in &want {
        let n = per_event.get(e).copied().unwrap_or(0);
        assert!(
            (1..=2).contains(&n),
            "event {e} was started {n} times ({per_event:?})"
        );
    }
    let mut first_seen: Vec<u64> = Vec::new();
    for r in s.runs() {
        if !first_seen.contains(&r.event_id()) {
            first_seen.push(r.event_id());
        }
    }
    assert_eq!(first_seen, want, "events were started out of order");
    f.shutdown().await;
}

/// FT-305 (known open point): the controller that runs an attempt becomes unreachable; the run
/// must complete on another controller and later events must still be dispatched.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft305_an_attempt_on_a_controller_that_becomes_unreachable_completes_elsewhere() {
    let mut f = fleet(1, big(), vec![], QUIET).await;
    let api = f.api();
    ev_setup(&api).await;
    let s = script(&f, "un");
    s.hold();
    api.deploy(handler_app("un", vec![h("app.updated", &image("un"))]))
        .await
        .ok();
    let e1 = bump(&api, 1).await;
    let r1 = s.nth(1, 20).await;
    let victim = r1.node;
    f.c.kill(victim).await;
    f.c.world.power_off(victim);
    s.auto(0);
    let api = f.api();
    let r2 = s.nth(2, 90).await;
    assert_ne!(
        r2.node, victim,
        "the run was started on the dead controller"
    );
    assert_eq!(r2.event_id(), e1);
    wait_delivery(&api, "un", e1, "delivered", 60).await;
    let e2 = wait_until(s_(30), "a later event commits", || {
        let api = api.clone();
        async move {
            let before = last_id(&api, "app.updated").await;
            let r = api.deploy(ev_app(2)).await;
            if !r.is_success() {
                return None;
            }
            api.events_after(before, &["app.updated"])
                .await
                .iter()
                .find(|e| e["app_id"] == json!("ev"))
                .and_then(|e| e["id"].as_u64())
        }
    })
    .await;
    wait_delivery(&api, "un", e2, "delivered", 60).await;
    f.shutdown().await;
}

// ═════════════════════════════ drained controllers ═════════════════════════════

/// COR-019 [B] (new runs), RES-303, COR-016: a controller that is drained takes no new handler
/// run, and keeps holding the handler reservation. Three controllers, one handler app; the first
/// run goes to the controller the placement prefers (the control: it is the one drained next);
/// after the drain completes (a controller with no pod drains at once, the other two voters stay
/// active) three more events start three more runs, none on the drained controller, each
/// delivered once; the drained controller's allocatable room still has the reservation off and
/// nothing is left allocated on it.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor019_a_drained_controller_takes_no_new_handler_run_and_keeps_the_reservation() {
    let f = fleet(5, big(), vec![], QUIET).await;
    let api = f.api();
    api.deploy(quiet_ev(0)).await.ok();
    let s = script(&f, "dn");
    s.auto(0);
    api.deploy(handler_app(
        "dn",
        vec![h("app.updated", &image("dn")).cpu(0.5).memory_mib(256)],
    ))
    .await
    .ok();
    let mut base = Vec::new();
    for i in 0..3 {
        base.push(f.res(i).await);
    }
    let e1 = quiet_bump(&api, 1).await;
    let first = s.wait_count(1, 20).await;
    let k = first[0].node;
    assert!(k < 3, "a run goes to a controller");
    wait_delivery(&api, "dn", e1, "delivered", 20).await;

    let kid = f.id(k);
    let r = api.drain(&kid, Some(120_000)).await;
    assert_eq!(r.status, 202, "{}", r.summary());
    let done = mach::wait_drain_over(&api, &kid, 60).await;
    assert_eq!(done["state"], json!("completed"), "{done}");
    for n in 2..=4u64 {
        let e = quiet_bump(&api, n).await;
        let runs = s.wait_count(n as usize, 30).await;
        wait_delivery(&api, "dn", e, "delivered", 30).await;
        let run = &runs[n as usize - 1];
        assert_eq!(run.event_id(), e);
        assert_ne!(run.node, k, "run {n} started on the drained controller {k}");
    }
    assert_eq!(
        s.runs().iter().filter(|r| r.node == k).count(),
        1,
        "only the run from before the drain ran on controller {k}"
    );
    let now = f.res(k).await;
    assert_eq!(
        now[1], base[k][1],
        "the drained controller still holds the handler reservation"
    );
    assert_eq!(
        allocated(&f, k).await,
        (base[k][2].0, base[k][2].1),
        "nothing is left allocated on the drained controller"
    );
    assert_eq!(
        deliveries(&api, "dn").await.len(),
        4,
        "one delivery per event"
    );
    f.shutdown().await;
}

/// COR-019 [B] (preemption), RES-303, COR-016: a controller that is drained while it runs a
/// handler attempt: the drain is accepted (a run never makes it unsafe) and waits; no second
/// attempt starts before the drain timeout; the leader's decision with its clock 11 minutes after
/// the drain began (a daemon constant, as in `v2_crons.rs`) stops the attempt, a new attempt of
/// the same run (same event, one delivery row, a key of its own, the old key refused) starts on
/// another controller, the drain completes, the room the attempt held is released on the drained
/// controller and held on the new one, and the run ends `delivered` on that attempt. Negative
/// control: before the timeout the attempt keeps running and the drain is `running`.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor019_a_handler_run_on_a_drained_controller_moves_after_the_timeout() {
    use std::collections::{BTreeMap, BTreeSet};
    let f = fleet(6, big(), vec![], QUIET).await;
    let api = f.api();
    api.deploy(quiet_ev(0)).await.ok();
    let s = script(&f, "dp");
    s.hold();
    api.deploy(handler_app("dp", vec![h("app.updated", &image("dp"))]))
        .await
        .ok();
    let base = [
        allocated(&f, 0).await,
        allocated(&f, 1).await,
        allocated(&f, 2).await,
    ];
    let e1 = quiet_bump(&api, 1).await;
    let r1 = s.nth(1, 20).await;
    let x = r1.node;
    let xid = f.id(x);
    let plus = |i: usize| (base[i].0 + 50, base[i].1 + 32 * MIB as i64);
    assert_eq!(
        allocated(&f, x).await,
        plus(x),
        "the attempt is counted on its controller"
    );

    let d = api.drain(&xid, None).await;
    assert_eq!(d.status, 202, "{}", d.summary());
    tokio::time::sleep(s_(3)).await;
    assert!(s.get(&r1.id).running(), "not stopped before the timeout");
    assert_eq!(s.count(), 1, "no second attempt before the timeout");
    assert_eq!(api.drain_status(&xid).await["state"], json!("running"));

    // The leader's decision with its clock 11 minutes after the drain began.
    let leader = f.c.leader().await;
    let cluster = f.c.nodes[leader].cluster();
    let snap = cluster.group_state().unwrap().snapshot().unwrap();
    let id: nabedra_container_apps::types::MachineId = f.c.nodes[x].id();
    let t = cap::now_ms();
    let since: BTreeMap<_, _> = [(id, t - 11 * 60_000)].into_iter().collect();
    let cmds = nabedra_container_apps::jobs::drain_pass(&snap, t, &since, &BTreeSet::new());
    assert!(
        !cmds.is_empty(),
        "the drain pass stops the handler attempt past the timeout"
    );
    let raft = cluster.raft.as_ref().unwrap();
    for c in cmds {
        raft.propose(c, None).await.unwrap().unwrap();
    }
    let r2 = s.nth(2, 60).await;
    assert_ne!(
        r2.node, x,
        "the new attempt started on the drained controller"
    );
    // Decision 48: the preempted attempt's key is refused at once, as the new attempt starts
    // (while the old container is not yet reported ended), and the new key differs.
    assert_ne!(
        r2.key(),
        r1.key(),
        "the new attempt got the preempted one's key"
    );
    assert_eq!(
        key_status(f.c.nodes[r2.node].listen(), &r1.key()).await,
        401,
        "the preempted attempt's key was accepted when the new attempt started"
    );
    assert_eq!(r2.event_id(), e1);
    assert_eq!(r2.run_id(), r1.run_id(), "one run");
    assert_eq!(r2.attempt(), 2);
    s.ended(&r1.id, 30).await;
    let done = mach::wait_drain_over(&api, &xid, 60).await;
    assert_eq!(done["state"], json!("completed"), "{done}");
    assert_eq!(
        allocated(&f, x).await,
        base[x],
        "the drained controller released the attempt"
    );
    assert_eq!(
        allocated(&f, r2.node).await,
        plus(r2.node),
        "the new attempt's controller holds it"
    );
    let rows = deliveries(&api, "dp").await;
    assert_eq!(rows.len(), 1, "one delivery row for the run: {rows:?}");
    // v2.md section 15: each attempt gets a new key, revoked when that attempt ends, however it
    // ends (here: stopped by the drain pass).
    let live = f.c.nodes[r2.node].listen();
    assert_ne!(r2.key(), r1.key(), "a fresh key for the new attempt");
    assert_eq!(key_status(live, &r2.key()).await, 200, "the new key works");
    assert_eq!(
        key_status(live, &r1.key()).await,
        401,
        "the preempted attempt's key is refused"
    );
    s.finish(&r2, 0).await;
    let d = wait_delivery(&api, "dp", e1, "delivered", 20).await;
    assert_eq!(d["pod_id"], json!(r2.pod_id()), "{d}");
    assert_eq!(s.count(), 2, "two attempts, no more");
    f.shutdown().await;
}

// ═════════════════════════════ the autoscaling loop ═════════════════════════════

/// The loop for `capacity.needed`, played by a script with the run's own key from the
/// container: the key invites a worker and confirms the token, a machine joins with it, the
/// pod is placed; the same key cannot deploy. The run then exits 0: `delivered`.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn loop_capacity_needed_invites_a_worker_with_the_runs_key_and_it_joins() {
    let mut f = fleet(2, cap::ctl(), vec![worker(1.0)], cap::T).await;
    let api = f.api();
    let s = script(&f, "lcn");
    s.hold();
    api.deploy(handler_app(
        "lcn",
        vec![h("capacity.needed", &image("lcn"))],
    ))
    .await
    .ok();
    api.deploy(cap::pod("big", 3.0, 128)).await.ok();
    let r1 = s.nth(1, 40).await;
    let ev = r1.event();
    assert_eq!(ev["type"], json!("capacity.needed"), "{ev}");
    assert_eq!(ev["data"]["joining"], json!(0), "{ev}");
    let c = r1.client();
    let inv = c.invite_with("worker", None, 600_000, 1, true).await;
    assert_eq!(c.deploy(cap::pod("sneak", 0.05, 32)).await.status, 403);
    cap::join_by_invite(&mut f, worker(4.0), &inv.value, None).await;
    cap::wait_counts(&api, "big", (1, 0), 40).await;
    assert_eq!(f.placement("big").await, vec![f.c.nodes.len() - 1]);
    s.finish(&r1, 0).await;
    let d = wait_delivery(&api, "lcn", ev["id"].as_u64().unwrap(), "delivered", 20).await;
    assert_eq!(d["attempts"], json!(1), "{d}");
    f.shutdown().await;
}

/// The loop for `machine.idle`: the run's key drains the idle worker, waits for the drain,
/// removes it; the machine is gone; the same key cannot remove a controller.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn loop_machine_idle_drain_and_remove_with_the_runs_key() {
    let f = fleet(3, cap::ctl(), vec![worker(2.0), worker(2.0)], QUIET).await;
    let api = f.api();
    let s = script(&f, "lmi");
    s.hold();
    api.deploy(handler_app("lmi", vec![h("machine.idle", &image("lmi"))]))
        .await
        .ok();
    cap::deploy_and_wait(&api, cap::pod("keep", 0.5, 64), (1, 0)).await;
    cap::release_idle(&f, cap::T).await;
    let r1 = s.nth(1, 40).await;
    let ev = r1.event();
    assert_eq!(ev["type"], json!("machine.idle"), "{ev}");
    let x = ev["data"]["machine_id"].as_str().unwrap().to_string();
    let c = r1.client();
    assert_eq!(
        c.remove_machine(&f.id(0), false).await.status,
        403,
        "a controller"
    );
    let r = c.drain(&x, Some(120_000)).await;
    assert_eq!(r.status, 202, "{}", r.summary());
    let drain = mach::wait_drain_over(&c, &x, 60).await;
    assert_eq!(drain["state"], json!("completed"), "{drain}");
    let r = c.remove_machine(&x, false).await;
    assert_eq!(r.ok()["removed"], json!(true));
    assert_eq!(cap::machine(&api, &x).await.status, 404);
    assert_eq!(
        f.machines()
            .await
            .iter()
            .filter(|m| m["role"] == json!("worker"))
            .count(),
        1
    );
    s.finish(&r1, 0).await;
    wait_delivery(&api, "lmi", ev["id"].as_u64().unwrap(), "delivered", 20).await;
    f.shutdown().await;
}

/// The loop for `volume.create`: the run's key answers `volumes.ready`; the volume is
/// `available`; the same answer again is `applied: false`; the key cannot deploy.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn loop_volume_create_is_answered_ready_with_the_runs_key() {
    let f = fleet(4, big(), vec![], QUIET).await;
    let api = f.api();
    let s = script(&f, "lvc");
    s.hold();
    api.deploy(handler_app("lvc", vec![h("volume.create", &image("lvc"))]))
        .await
        .ok();
    api.deploy(mach::svc("db", 0.05, 32).volume("/data", "d", "shared", Some(1 << 30)))
        .await
        .ok();
    let r1 = s.nth(1, 40).await;
    let ev = r1.event();
    assert_eq!(ev["type"], json!("volume.create"), "{ev}");
    let vid = ev["data"]["volume_id"].as_str().unwrap().to_string();
    let c = r1.client();
    let body = json!({"external_id": "fs-1", "nfs": "10.0.0.9:/export", "device": null});
    let path = format!("/v2/volumes/{vid}:ready");
    assert_eq!(
        c.post(&path, body.clone()).await.ok()["applied"],
        json!(true)
    );
    assert_eq!(
        c.post(&path, body).await.ok()["applied"],
        json!(false),
        "a repeat"
    );
    let st = api.get("/v2/apps/db/volumes/d/status").await.ok();
    let items = st["items"].as_array().cloned().unwrap_or_default();
    assert!(
        items.iter().any(|v| v["state"] == json!("available")),
        "{st}"
    );
    assert_eq!(c.deploy(mach::svc("sneak", 0.05, 32)).await.status, 403);
    s.finish(&r1, 0).await;
    wait_delivery(&api, "lvc", ev["id"].as_u64().unwrap(), "delivered", 20).await;
    f.shutdown().await;
}

/// COR-318 (`Pod.image`, v2.md section 9): the pod of a run names the image it runs.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor318_a_handler_pod_shows_its_image() {
    let f = fleet(5, big(), vec![], QUIET).await;
    let api = f.api();
    ev_setup(&api).await;
    let s = script(&f, "pimg");
    s.hold();
    api.deploy(handler_app("pimg", vec![h("app.updated", &image("pimg"))]))
        .await
        .ok();
    bump(&api, 1).await;
    let r1 = s.nth(1, 20).await;
    let pods = api.pods("pimg").await;
    let hp = pods
        .iter()
        .find(|p| p["kind"] == json!("handler"))
        .expect("a handler pod");
    assert_eq!(hp["id"], json!(r1.pod_id()), "{hp}");
    assert!(
        hp["image"]
            .as_str()
            .unwrap_or("")
            .contains("fixture/hnd-pimg"),
        "{hp}"
    );
    f.shutdown().await;
}

/// EDGE-306 (v2.md section 5): the `path` of a declaration error names the field of the request:
/// with two handlers declared `machine.lost` (0.1 core) then `machine.joined` (2.5 cores, more than
/// a controller has) the path is `handlers[1].pod_spec.cpu`.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge306_the_path_of_a_handler_that_does_not_fit_is_its_declared_index() {
    let f = fleet(6, big(), vec![], QUIET).await;
    let api = f.api();
    let img = image("pth");
    let decl = handler_app(
        "r",
        vec![
            h("machine.lost", &img).cpu(0.1),
            h("machine.joined", &img).cpu(2.5),
        ],
    );
    let r = api.deploy(decl).await;
    let e = r.expect_error(400, "invalid");
    assert_eq!(path_of(&e), "handlers[1].pod_spec.cpu", "{}", r.summary());
    f.shutdown().await;
}

// ═════════════════════════════ a controller lost under a run ═════════════════════════════

/// A run whose first attempt sits on a controller that is then lost (its daemon stops, the
/// container keeps running on the host) and the retry that started elsewhere.
struct Lost {
    /// The attempt on the lost controller (still running on its host).
    r1: Run,
    /// The retry.
    r2: Run,
    /// The lost controller (node index).
    victim: usize,
    /// The event of the run.
    event: u64,
    /// What each controller had allocated (cpu, memory) before the run: the `ev` app's pod is
    /// on one of them.
    base: [(i64, i64); 3],
}

/// (cpu millicores, memory bytes) allocated on node `i`.
async fn allocated(f: &mach::Fleet, i: usize) -> (i64, i64) {
    let a = f.res(i).await[2];
    (a.0, a.1)
}

/// Plays the start of FT-305's "controller lost" cases up to the retry: `name` is a handler app
/// whose image is held (`Script::hold`), event `app.updated`; the first attempt runs on a
/// controller, that controller is stopped, and the retry is running elsewhere when this
/// returns. Everything that holds at that point for every case is asserted here: the retry is
/// attempt 2 of the same run for the same event with a key of its own, the old key is refused
/// on a live controller while the new one works (and the old container really still runs, so
/// the refusal is the cluster's doing), one delivery row, the lost controller's allocation is
/// still counted in its reservation (the new attempt's controller counts its own).
async fn lose_the_controller_of_a_run(f: &mut mach::Fleet, name: &str) -> (Script, Lost) {
    let api = f.api();
    api.deploy(quiet_ev(0)).await.ok();
    let s = script(f, name);
    s.hold();
    api.deploy(handler_app(name, vec![h("app.updated", &image(name))]))
        .await
        .ok();
    let base = [
        allocated(f, 0).await,
        allocated(f, 1).await,
        allocated(f, 2).await,
    ];
    let event = quiet_bump(&api, 1).await;
    let r1 = s.nth(1, 20).await;
    let victim = r1.node;
    assert_eq!(r1.attempt(), 1);
    let plus = |i: usize| (base[i].0 + 50, base[i].1 + 32 * MIB as i64);
    assert_eq!(
        allocated(f, victim).await,
        plus(victim),
        "the running attempt is counted on its controller"
    );
    f.c.kill(victim).await;
    let api = f.api();
    let r2 = s.nth(2, 90).await;
    assert_ne!(r2.node, victim, "the retry started on the lost controller");
    assert_eq!(r2.event_id(), event);
    assert_eq!(r2.run_id(), r1.run_id(), "one run");
    assert_eq!(r2.attempt(), 2, "a new attempt id");
    assert_ne!(r2.alloc, r1.alloc);
    assert_ne!(r2.key(), r1.key(), "a fresh key");
    assert!(
        s.get(&r1.id).running(),
        "the orphan does not run any more: the refusal below proves nothing"
    );
    let live = f.c.nodes[r2.node].listen();
    assert_eq!(key_status(live, &r2.key()).await, 200, "the new key works");
    assert_eq!(
        key_status(live, &r1.key()).await,
        401,
        "the key of the lost attempt is still accepted"
    );
    let rows = deliveries(&api, name).await;
    assert_eq!(rows.len(), 1, "one delivery row for the run: {rows:?}");
    assert_eq!(rows[0]["event_id"], json!(event), "{rows:?}");
    assert_eq!(rows[0]["state"], json!("pending"), "{rows:?}");
    // The lost controller keeps the old attempt's place in its reservation until it is
    // released; the controller running the retry holds its own place; the third holds none.
    assert_eq!(
        allocated(f, victim).await,
        plus(victim),
        "the lost controller's room was released while it may still run the container"
    );
    assert_eq!(
        allocated(f, r2.node).await,
        plus(r2.node),
        "the retry's controller"
    );
    let third = (0..3).find(|i| *i != victim && *i != r2.node).unwrap();
    assert_eq!(
        allocated(f, third).await,
        base[third],
        "a controller with no run"
    );
    (
        s,
        Lost {
            r1,
            r2,
            victim,
            event,
            base,
        },
    )
}

/// FT-305 [B], v2.md section 15 (handler runs are at-least-once), plan `handlers.md` "Retries":
/// a controller that runs an attempt is lost; the retry runs on another controller as attempt 2
/// with a key of its own, the old key is refused, the delivery log has one row. When the lost
/// controller comes back it stops the orphan and the place it held in the handler reservation is
/// released; the run is unaffected and ends `delivered` after one more attempt, never a third.
/// Controls: the orphan was still running when the retry started (so the refusal of its key is
/// the cluster's), and the reservation was still held while the machine was away.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft305_a_lost_controllers_attempt_is_retried_elsewhere_and_released_when_it_returns() {
    let mut f = fleet(0, big(), vec![], QUIET).await;
    let (s, l) = lose_the_controller_of_a_run(&mut f, "lr").await;
    f.c.start(l.victim).await;
    f.wait_local(l.victim).await;
    wait_until(s_(60), "the orphan's place is released", || {
        let f = &f;
        async move { (allocated(f, l.victim).await == l.base[l.victim]).then_some(()) }
    })
    .await;
    let orphan = s.get(&l.r1.id);
    assert!(
        !orphan.running(),
        "the returned machine left its orphan running"
    );
    assert_eq!(allocated(&f, l.victim).await, l.base[l.victim]);
    // The run is as it was: attempt 2 goes on with its key, no third attempt, one row.
    let api = f.api();
    tokio::time::sleep(s_(3)).await;
    assert_eq!(s.count(), 2, "a third attempt started");
    assert!(s.get(&l.r2.id).running());
    assert_eq!(
        key_status(f.c.nodes[l.r2.node].listen(), &l.r2.key()).await,
        200
    );
    let rows = deliveries(&api, "lr").await;
    assert_eq!(rows.len(), 1, "{rows:?}");
    assert_eq!(rows[0]["state"], json!("pending"), "{rows:?}");
    s.finish(&l.r2, 0).await;
    let d = wait_delivery(&api, "lr", l.event, "delivered", 20).await;
    assert_eq!(d["attempts"], json!(2), "{d}");
    assert_eq!(d["pod_id"], json!(l.r2.pod_id()), "{d}");
    assert_eq!(deliveries(&api, "lr").await.len(), 1);
    f.shutdown().await;
}

/// FT-305 [B]: a late report about the old attempt changes nothing. The orphan finishes with
/// exit 0 on its host while the daemon is away; when the machine returns it reports that exit.
/// The run is not `delivered` by it, the retry (attempt 2) is not disturbed or replaced, and
/// the place the orphan held is released. Control: attempt 2 then really ends the run.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft305_a_late_report_about_the_lost_attempt_changes_nothing() {
    let mut f = fleet(1, big(), vec![], QUIET).await;
    let (s, l) = lose_the_controller_of_a_run(&mut f, "lt").await;
    assert_eq!(f.c.world.exit_with(&l.r1.alloc, 0), 1, "the orphan ends");
    f.c.start(l.victim).await;
    f.wait_local(l.victim).await;
    wait_until(s_(60), "the orphan's place is released", || {
        let f = &f;
        async move { (allocated(f, l.victim).await == l.base[l.victim]).then_some(()) }
    })
    .await;
    let api = f.api();
    // Give a delayed effect of the report time to show.
    tokio::time::sleep(s_(4)).await;
    let rows = deliveries(&api, "lt").await;
    assert_eq!(rows.len(), 1, "{rows:?}");
    assert_eq!(
        rows[0]["state"],
        json!("pending"),
        "the late exit 0 of attempt 1 delivered the event: {rows:?}"
    );
    assert_eq!(s.count(), 2, "an attempt was added or replaced");
    assert!(s.get(&l.r2.id).running(), "the retry was disturbed");
    assert_eq!(
        key_status(f.c.nodes[l.r2.node].listen(), &l.r2.key()).await,
        200,
        "the retry's key was revoked by the late report"
    );
    s.finish(&l.r2, 0).await;
    let d = wait_delivery(&api, "lt", l.event, "delivered", 20).await;
    assert_eq!(d["attempts"], json!(2), "{d}");
    assert_eq!(d["pod_id"], json!(l.r2.pod_id()), "{d}");
    f.shutdown().await;
}

/// FT-305 [B]: a lost controller that is REMOVED instead of coming back: the place its orphan
/// held goes with the machine, the run is untouched and ends `delivered` on attempt 2, the
/// app's pod list never shows a pod on the removed machine. Control: while the machine was only
/// lost (before the removal) its orphan's place was still counted.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft305_a_lost_controller_that_is_removed_releases_the_attempt_it_held() {
    let mut f = fleet(2, big(), vec![], QUIET).await;
    let (s, l) = lose_the_controller_of_a_run(&mut f, "lm").await;
    let api = f.api();
    let victim_id = f.id(l.victim);
    assert_eq!(
        api.remove_machine(&victim_id, true).await.ok(),
        json!({"removed": true})
    );
    api.get(&format!("/v2/machines/{victim_id}"))
        .await
        .expect_error(404, "not_found");
    let pods = api.pods("lm").await;
    assert!(
        pods.iter().all(|p| p["machine_id"] != json!(victim_id)),
        "a pod of the app is still on the removed machine: {pods:?}"
    );
    assert!(
        pods.iter().any(|p| p["id"] == json!(l.r2.pod_id())),
        "the retry's pod is listed: {pods:?}"
    );
    assert!(
        pods.iter().all(|p| p["id"] != json!(l.r1.pod_id())),
        "the lost attempt's pod is listed: {pods:?}"
    );
    // The run goes on as it was.
    tokio::time::sleep(s_(3)).await;
    assert_eq!(s.count(), 2, "a third attempt started");
    assert!(s.get(&l.r2.id).running());
    assert_eq!(
        key_status(f.c.nodes[l.r2.node].listen(), &l.r2.key()).await,
        200
    );
    s.finish(&l.r2, 0).await;
    let d = wait_delivery(&api, "lm", l.event, "delivered", 20).await;
    assert_eq!(d["attempts"], json!(2), "{d}");
    assert_eq!(deliveries(&api, "lm").await.len(), 1);
    f.shutdown().await;
}

/// FT-305 [B] (backoff memory, v2.md section 15 "backoff 1 s doubling to 5 min"): the leader
/// changes while a run waits out the delay after its fourth failure (8 s). The new leader never
/// shortens the wait to nothing and never loses the attempt count: the next attempt is attempt 5
/// of the same run and starts no earlier than 8 s after the fourth ended (a lost count would
/// wait 1 s, a lost delay none). Control: the same run's earlier gaps were 1 s, 2 s, 4 s.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft305_a_leader_change_during_a_backoff_keeps_the_delay_and_the_attempt_count() {
    let mut f = fleet(3, big(), vec![], QUIET).await;
    let api = f.api();
    ev_setup(&api).await;
    let s = script(&f, "lb");
    s.hold();
    api.deploy(handler_app("lb", vec![h("app.updated", &image("lb"))]))
        .await
        .ok();
    let e1 = bump(&api, 1).await;
    let mut gaps: Vec<i64> = Vec::new();
    let mut prev_end = 0;
    for k in 1..=4 {
        let r = s.nth(k, 30).await;
        if k > 1 {
            gaps.push(r.started_at.unwrap() - prev_end);
        }
        prev_end = s.finish(&r, 1).await;
    }
    wait_until(s_(5), "the delivery says attempt 4 failed", || {
        let api = api.clone();
        async move {
            let d = delivery_of(&api, "lb", e1).await?;
            (d["attempts"] == json!(4) && d["message"] == json!("attempt 4 failed; retrying"))
                .then_some(())
        }
    })
    .await;
    let leader = f.c.leader().await;
    f.c.kill(leader).await;
    let api = f.api();
    let r5 = s.nth(5, 90).await;
    let gap = r5.started_at.unwrap() - prev_end;
    assert!(
        gap >= 7_500,
        "attempt 5 started {gap} ms after attempt 4 ended; the delay after four failures is 8 s \
         (earlier gaps {gaps:?})"
    );
    assert_eq!(r5.attempt(), 5, "the attempt count was lost");
    assert_eq!(r5.event_id(), e1);
    assert_eq!(gaps.len(), 3);
    assert!(
        gaps[0] < 4_000 && gaps[2] >= 3_500,
        "the control gaps are not 1 s, 2 s, 4 s: {gaps:?}"
    );
    s.finish(&r5, 0).await;
    let d = wait_delivery(&api, "lb", e1, "delivered", 30).await;
    assert_eq!(d["attempts"], json!(5), "{d}");
    assert_eq!(s.count(), 5, "attempts started in all");
    assert_eq!(deliveries(&api, "lb").await.len(), 1);
    f.shutdown().await;
}

// ═════════════════════════════ handler pods and their logs ═════════════════════════════

/// COR-318 (v2.md section 9 `Pod`, section 13.2): while a run goes its pod is listed by the app
/// and by its machine with the pinned image of the handler and the status `running`; an ended
/// attempt leaves both lists. Logs: a run's lines are read by `pod_id` while it runs and after
/// its attempt ended (the earlier attempt's, while a later one runs), `stream` is honoured on
/// them, and without a `pod_id` they are left out of the app's logs. Control: the app's own pod
/// shows the same fields, and its lines are in the logs without a `pod_id`.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor318_handler_pods_show_image_and_status_and_their_logs_are_read_by_pod_id() {
    let f = fleet(4, big(), vec![], QUIET).await;
    let api = f.api();
    ev_setup(&api).await;
    let s = script(&f, "pl");
    s.hold();
    let dep = api
        .deploy(with_handlers(
            mach::svc("web", 0.05, 32),
            vec![h("app.updated", &image("pl"))],
        ))
        .await
        .ok();
    api.wait_ready(dep["id"].as_str().unwrap(), s_(40)).await;
    let e1 = bump(&api, 1).await;
    let r1 = s.nth(1, 20).await;
    let machine = f.id(r1.node);
    // The machine reports `running` a moment after its container exists (the run's container is
    // what the script sees): wait for that report, then read both lists.
    wait_until(s_(10), "the run's pod reads running", || {
        let api = api.clone();
        let pod_id = r1.pod_id();
        async move {
            let pods = api.pods("web").await;
            pods.iter()
                .any(|p| p["id"] == json!(pod_id) && p["status"] == json!("running"))
                .then_some(())
        }
    })
    .await;
    let in_app = api.pods("web").await;
    let in_machine = api
        .get(&format!("/v2/machines/{machine}/pods"))
        .await
        .items();
    for (list, from) in [(&in_app, "apps.pods"), (&in_machine, "machines.pods")] {
        let p = list
            .iter()
            .find(|p| p["id"] == json!(r1.pod_id()))
            .unwrap_or_else(|| panic!("{from} does not list the run: {list:?}"));
        assert_eq!(p["kind"], json!("handler"), "{from}: {p}");
        assert_eq!(p["status"], json!("running"), "{from}: {p}");
        assert!(
            p["image"]
                .as_str()
                .unwrap_or("")
                .contains("fixture/hnd-pl@sha256:"),
            "{from}: the pod's image is not the handler's pinned image: {p}"
        );
        assert_eq!(p["machine_id"], json!(machine), "{from}: {p}");
    }
    // Control: the app's own pod has the same fields.
    let own = in_app
        .iter()
        .find(|p| p["kind"] == json!("app"))
        .expect("the app's pod");
    assert!(
        own["image"].as_str().unwrap_or("").contains("@sha256:"),
        "{own}"
    );
    let own_id = own["id"].as_str().unwrap().to_string();

    // The first attempt fails; the retry runs; the first attempt's pod is gone from the lists.
    s.finish(&r1, 1).await;
    let r2 = s.nth(2, 20).await;
    wait_until(s_(10), "the ended attempt leaves the lists", || {
        let (api, id, id2) = (api.clone(), r1.pod_id(), r2.pod_id());
        async move {
            let ids: Vec<Value> = api
                .pods("web")
                .await
                .iter()
                .map(|p| p["id"].clone())
                .collect();
            (!ids.contains(&json!(id)) && ids.contains(&json!(id2))).then_some(())
        }
    })
    .await;
    let m = api
        .get(&format!("/v2/machines/{}/pods", f.id(r2.node)))
        .await
        .items();
    assert!(
        m.iter().all(|p| p["id"] != json!(r1.pod_id())),
        "the ended attempt is on its machine's list: {m:?}"
    );

    let logs = |pod: Option<String>, stream: Option<&'static str>| {
        let api = api.clone();
        async move {
            let mut c = api.call("GET", "/v2/apps/web/logs");
            if let Some(p) = &pod {
                c = c.query("pod_id", p);
            }
            if let Some(st) = stream {
                c = c.query("stream", st);
            }
            c.send().await
        }
    };
    // The ended attempt's lines, while a later one runs; and the running one's.
    for (what, run) in [("the ended attempt", &r1), ("the running attempt", &r2)] {
        let r = logs(Some(run.pod_id()), None).await;
        assert_eq!(r.status, 200, "{what}: {}", r.summary());
        let lines = r.lines();
        assert!(!lines.is_empty(), "{what}: no lines");
        for l in &lines {
            assert_eq!(l["pod_id"], json!(run.pod_id()), "{what}: {l}");
            assert_eq!(l["app_id"], json!("web"), "{what}: {l}");
        }
        // `stream` goes down to the run: the fake writes stdout only.
        let out = logs(Some(run.pod_id()), Some("stdout")).await;
        assert!(!out.lines().is_empty(), "{what}: stream=stdout has no line");
        let err = logs(Some(run.pod_id()), Some("stderr")).await;
        assert_eq!(err.status, 200, "{what}: {}", err.summary());
        assert!(
            err.lines().is_empty(),
            "{what}: stream=stderr shows lines: {:?}",
            err.lines()
        );
    }
    // Without a pod id: the app's own pod, not the runs.
    let all = logs(None, None).await;
    assert_eq!(all.status, 200, "{}", all.summary());
    let lines = all.lines();
    assert!(
        lines.iter().any(|l| l["pod_id"] == json!(own_id)),
        "the control: the app's own lines are missing: {lines:?}"
    );
    for l in &lines {
        assert_ne!(l["pod_id"], json!(r1.pod_id()), "{l}");
        assert_ne!(l["pod_id"], json!(r2.pod_id()), "{l}");
    }
    s.finish(&r2, 0).await;
    wait_delivery(&api, "web", e1, "delivered", 20).await;
    let after = logs(Some(r2.pod_id()), None).await;
    assert_eq!(after.status, 200, "{}", after.summary());
    assert!(!after.lines().is_empty(), "the finished run's lines");
    f.shutdown().await;
}

/// An event source with no pod: a handler-only app `ev` (its one handler is for an event that
/// never fires here), labelled `n`. A pod of the source would be allocated on some controller
/// and blur what the lost-controller tests read from the machines' `allocated`.
fn quiet_ev(n: u64) -> Value {
    let mut a = handler_app("ev", vec![h("route.failed", &image("quiet"))]);
    a["labels"] = json!({ "n": n.to_string() });
    a
}

/// Commits one `app.updated` event for the app of [`quiet_ev`] and returns its id.
async fn quiet_bump(api: &V2, n: u64) -> u64 {
    let before = last_id(api, "app.updated").await;
    api.deploy(quiet_ev(n)).await.ok();
    let evs = api.events_after(before, &["app.updated"]).await;
    let e = evs
        .iter()
        .find(|e| e["app_id"] == json!("ev"))
        .unwrap_or_else(|| panic!("no app.updated event of ev after {before}: {evs:?}"));
    e["id"].as_u64().expect("event id")
}

// ═════════════════════════════ one key per attempt (decision 48, SEC-302) ═════════════════════════════

/// The key of every attempt of one run, checked at the moment the last of them runs: no key was
/// seen before in this test (`seen` holds every key of every run so far), every earlier attempt's
/// key is refused (`401`) now that the next one runs, and the last one's works.
async fn assert_chain(
    attempts: &[&Run],
    seen: &mut std::collections::BTreeSet<String>,
    what: &str,
) {
    for r in attempts {
        seen.insert(r.key());
    }
    let keys: std::collections::BTreeSet<String> = attempts.iter().map(|r| r.key()).collect();
    assert_eq!(
        keys.len(),
        attempts.len(),
        "{what}: two attempts of one run share a key"
    );
    let (last, earlier) = attempts.split_last().expect("an attempt");
    let live = last.endpoint_addr();
    assert_eq!(
        key_status(live, &last.key()).await,
        200,
        "{what}: the key of the running attempt {} is refused",
        last.attempt()
    );
    for r in earlier {
        assert_eq!(
            key_status(live, &r.key()).await,
            401,
            "{what}: the key of attempt {}, which ended, is still accepted while attempt {} runs",
            r.attempt(),
            last.attempt()
        );
    }
}

/// The key of an attempt that ended is refused within `bound` of `since` (the moment the test saw
/// it end), and still refused afterwards.
async fn assert_refused_soon(
    attempt: &Run,
    live: std::net::SocketAddr,
    since: Instant,
    what: &str,
) {
    let took = wait_refused(live, &attempt.key(), since, 10).await;
    eprintln!(
        "SEC-302 {what}: the key of attempt {} was refused {took:?} after the attempt ended",
        attempt.attempt()
    );
    assert!(
        took <= s_(3),
        "{what}: the key of attempt {} was still accepted {took:?} after it ended",
        attempt.attempt()
    );
    assert_eq!(
        key_status(live, &attempt.key()).await,
        401,
        "{what}: a refused key is accepted again"
    );
}

/// No key of `keys` (whole, its secret part, hex, base64, URL, JSON-escaped) is in anything the
/// cluster shows about `apps` or itself (events, deliveries, apps, pods, machines, machines' pods,
/// logs of the handler pods) or in the daemon's log. Control: the scan sees the key in the
/// container's environment dump it is shown.
async fn assert_no_key_shown(api: &V2, apps: &[&str], runs: &[&Run], keys: &[String]) {
    let mut needles: Vec<(String, String)> = Vec::new();
    for (n, k) in keys.iter().enumerate() {
        needles.push((format!("key {n}"), k.clone()));
        if let Some(secret) = k.rsplit('.').next() {
            assert!(secret.len() >= 16, "the secret part of a key is long");
            needles.push((format!("secret part of key {n}"), secret.to_string()));
        }
    }
    let refs: Vec<(&str, &str)> = needles
        .iter()
        .map(|(a, b)| (a.as_str(), b.as_str()))
        .collect();
    let env_dump = format!("{:?}", runs[0].env);
    let first = runs[0].key();
    assert!(
        !support::v2_secrets_events::find_leaks(env_dump.as_bytes(), &[("first key", &first)])
            .is_empty(),
        "the scan cannot see a key it is shown"
    );
    let logs = captured_logs();
    assert!(logs.len() > 2000, "the daemon's log was not captured");
    let stacks = haystacks(api, apps).await;
    assert!(stacks.len() > 20, "{} places looked at", stacks.len());
    let mut leaks = Vec::new();
    for (name, text) in &stacks {
        for hit in support::v2_secrets_events::find_leaks(text.as_bytes(), &refs) {
            leaks.push(format!("{name}: {hit}"));
        }
    }
    assert!(leaks.is_empty(), "keys leaked: {leaks:?}");
}

/// SEC-302 (an attempt that follows another), decision 48, v2.md §15: for each way a run's next
/// attempt follows one (it exited non-zero, its container crashed, it was killed at its timeout),
/// the new attempt's `NCA_API_KEY` differs from every earlier key of the run and of the test; the
/// earlier key is refused within 3 s of the attempt's end and is still refused while the new
/// attempt runs (and while a third does); the new key works while its attempt runs and is
/// refused after it ends (the last attempt of each run exits 0). No key is in an event, a
/// delivery, a pod list, a machine's pods, a log of a handler pod or the daemon's log. Controls:
/// the same call with the running attempt's key is `200` (so a `401` means the key was
/// refused), and a handler with the default timeout next to the 2 s one is not killed.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn sec302_an_attempt_that_follows_another_has_a_key_of_its_own_whichever_way_the_first_ended()
{
    use std::collections::BTreeSet;
    let f = fleet(5, big(), vec![], QUIET).await;
    let api = f.api();
    ev_setup(&api).await;
    let (sf, sc, st) = (script(&f, "kf"), script(&f, "kc"), script(&f, "kt"));
    for s in [&sf, &sc, &st] {
        s.hold();
    }
    api.deploy(handler_app("kf", vec![h("app.updated", &image("kf"))]))
        .await
        .ok();
    api.deploy(handler_app("kc", vec![h("app.updated", &image("kc"))]))
        .await
        .ok();
    api.deploy(handler_app(
        "kt",
        vec![h("app.updated", &image("kt")).timeout_ms(2000)],
    ))
    .await
    .ok();
    let e1 = bump(&api, 1).await;
    let mut seen: BTreeSet<String> = BTreeSet::new();
    let (f1, c1, t1) = (
        sf.nth(1, 30).await,
        sc.nth(1, 30).await,
        st.nth(1, 30).await,
    );
    for r in [&f1, &c1, &t1] {
        assert_eq!(r.event_id(), e1);
        assert_eq!(r.attempt(), 1);
        assert_eq!(
            key_status(r.endpoint_addr(), &r.key()).await,
            200,
            "the key works while its attempt goes"
        );
    }
    let live = f1.endpoint_addr();

    // (c) First, because its timeout is short: the first attempt of `kt` is killed at its 2 s
    // timeout (control: `kf` and `kc`, with the default timeout, are still going), the second
    // is ended by the test at once.
    let killed = st.ended(&t1.id, 20).await;
    let since = Instant::now();
    assert!(!killed.running());
    assert!(
        sf.get(&f1.id).running() && sc.get(&c1.id).running(),
        "control: the handlers with the default timeout were killed too"
    );
    assert_refused_soon(&t1, live, since, "timeout").await;
    let t2 = st.nth(2, 30).await;
    assert_eq!((t2.event_id(), t2.run_id()), (e1, t1.run_id()));
    assert_chain(&[&t1, &t2], &mut seen, "kt after a timeout kill").await;
    st.finish(&t2, 0).await;

    // (a) The first attempt of `kf` exits 1; so does the second; the third exits 0.
    let ended = Instant::now();
    sf.finish(&f1, 1).await;
    assert_refused_soon(&f1, live, ended, "exit 1").await;
    let f2 = sf.nth(2, 30).await;
    assert_eq!((f2.event_id(), f2.run_id()), (e1, f1.run_id()));
    assert_chain(&[&f1, &f2], &mut seen, "kf after exit 1").await;
    let ended = Instant::now();
    sf.finish(&f2, 1).await;
    assert_refused_soon(&f2, live, ended, "exit 1 again").await;
    let f3 = sf.nth(3, 30).await;
    assert_chain(&[&f1, &f2, &f3], &mut seen, "kf third attempt").await;

    // (b) The container of the first attempt of `kc` crashes (exit 137); so does the second.
    let ended = Instant::now();
    assert_eq!(f.c.world.crash(&c1.alloc), 1);
    assert_refused_soon(&c1, live, ended, "crash").await;
    let c2 = sc.nth(2, 30).await;
    assert_eq!((c2.event_id(), c2.run_id()), (e1, c1.run_id()));
    assert_chain(&[&c1, &c2], &mut seen, "kc after a crash").await;
    let ended = Instant::now();
    assert_eq!(f.c.world.crash(&c2.alloc), 1);
    assert_refused_soon(&c2, live, ended, "crash again").await;
    let c3 = sc.nth(3, 30).await;
    assert_chain(&[&c1, &c2, &c3], &mut seen, "kc third attempt").await;

    // The three runs end `delivered` on their last attempt; the key of the last one is refused.
    for (s, last, app, attempts) in [(&sf, &f3, "kf", 3), (&sc, &c3, "kc", 3)] {
        let ended = Instant::now();
        s.finish(last, 0).await;
        assert_refused_soon(last, live, ended, "the last attempt").await;
        let d = wait_delivery(&api, app, e1, "delivered", 30).await;
        assert_eq!(d["attempts"], json!(attempts), "{d}");
    }
    let d = wait_delivery(&api, "kt", e1, "delivered", 30).await;
    assert!(d["attempts"].as_u64().unwrap_or(0) >= 2, "{d}");
    assert_refused_soon(&t2, live, Instant::now(), "the last attempt of kt").await;
    assert_eq!(
        seen.len(),
        8,
        "three attempts of kf, three of kc and two of kt have eight different keys: {seen:?}"
    );

    let keys: Vec<String> = seen.iter().cloned().collect();
    assert_no_key_shown(&api, &["kf", "kc", "kt", "ev"], &[&f1], &keys).await;
    f.shutdown().await;
}

/// SEC-302 (the controller of an attempt is committed unreachable), decision 48, v2.md §15: the
/// retry that runs elsewhere has a key of its own (differs from every key of the run), the lost
/// attempt's key is refused at once, while its container still runs on the dead machine and
/// again after the second attempt failed in its turn and a third runs; the third's key works while
/// it runs and is refused when it exits 0; the machine returns, its orphan is stopped and the
/// first key is still refused. No key is in any answer or log.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn sec302_the_attempt_that_follows_one_on_an_unreachable_controller_has_a_new_key() {
    use std::collections::BTreeSet;
    let mut f = fleet(6, big(), vec![], QUIET).await;
    let (s, l) = lose_the_controller_of_a_run(&mut f, "uk").await;
    let api = f.api();
    let mut seen: BTreeSet<String> = BTreeSet::new();
    let live = f.c.nodes[l.r2.node].listen();
    assert_chain(
        &[&l.r1, &l.r2],
        &mut seen,
        "the retry after a lost controller",
    )
    .await;
    // The second attempt fails in its turn: a third takes its place, on any live controller.
    let ended = Instant::now();
    s.finish(&l.r2, 1).await;
    assert_refused_soon(&l.r2, live, ended, "the second attempt").await;
    let r3 = s.nth(3, 60).await;
    assert_ne!(
        r3.node, l.victim,
        "the third attempt went to the lost controller"
    );
    assert_eq!(r3.event_id(), l.event);
    assert_chain(&[&l.r1, &l.r2, &r3], &mut seen, "the third attempt").await;
    // The lost machine comes back: its orphan is stopped, its key is still refused, the third
    // attempt's key still works.
    f.c.start(l.victim).await;
    f.wait_local(l.victim).await;
    wait_until(
        s_(60),
        "the orphan of the lost controller is stopped",
        || {
            let (s, id) = (s.clone(), l.r1.id.clone());
            async move { (!s.get(&id).running()).then_some(()) }
        },
    )
    .await;
    assert_chain(
        &[&l.r1, &l.r2, &r3],
        &mut BTreeSet::new(),
        "after the machine returned",
    )
    .await;
    let ended = Instant::now();
    s.finish(&r3, 0).await;
    assert_refused_soon(&r3, live, ended, "the last attempt").await;
    wait_delivery(&api, "uk", l.event, "delivered", 30).await;
    let keys: Vec<String> = seen.iter().cloned().collect();
    assert_eq!(keys.len(), 3);
    assert_no_key_shown(&api, &["uk", "ev"], &[&l.r1], &keys).await;
    f.shutdown().await;
}

/// SEC-302 (the machine of an attempt is removed), decision 48, v2.md §15: the controller that
/// runs an attempt is stopped and removed with `force`; its attempt's key is refused within 3 s
/// of the removal while the container still runs (nothing on that machine can use it any more),
/// the run's next attempt on another controller has a key of its own, works while it runs, is
/// refused after it fails in its turn, and so is every earlier key; the last attempt exits 0.
/// No key is in any answer or log.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn sec302_the_key_of_an_attempt_on_a_removed_machine_is_refused_and_the_next_attempt_has_its_own()
 {
    use std::collections::BTreeSet;
    let mut f = fleet(7, big(), vec![], QUIET).await;
    let api = f.api();
    api.deploy(quiet_ev(0)).await.ok();
    let s = script(&f, "rk");
    s.hold();
    api.deploy(handler_app("rk", vec![h("app.updated", &image("rk"))]))
        .await
        .ok();
    let e1 = quiet_bump(&api, 1).await;
    let r1 = s.nth(1, 20).await;
    let victim = r1.node;
    let other = (0..3).find(|i| *i != victim).unwrap();
    let live = f.c.nodes[other].listen();
    assert_eq!(
        key_status(live, &r1.key()).await,
        200,
        "the key works while its attempt goes"
    );
    f.c.kill(victim).await;
    let vid = f.id(victim);
    let api = f.api();
    // The machine is removed (forced) as soon as the cluster takes it: the key goes with it.
    let removed_at = wait_until(s_(90), "the stopped controller is removed", || {
        let (api, vid) = (api.clone(), vid.clone());
        async move {
            let r = api.remove_machine(&vid, true).await;
            (r.status == 200 && r.json["removed"] == json!(true)).then(Instant::now)
        }
    })
    .await;
    assert_refused_soon(&r1, live, removed_at, "the machine was removed").await;
    assert!(
        s.get(&r1.id).running(),
        "the orphan does not run any more: the refusal above proves nothing"
    );
    api.get(&format!("/v2/machines/{vid}"))
        .await
        .expect_error(404, "not_found");
    let r2 = s.nth(2, 90).await;
    assert_ne!(
        r2.node, victim,
        "the next attempt went to the removed machine"
    );
    assert_eq!((r2.event_id(), r2.run_id()), (e1, r1.run_id()));
    let mut seen: BTreeSet<String> = BTreeSet::new();
    assert_chain(
        &[&r1, &r2],
        &mut seen,
        "the attempt after a machine was removed",
    )
    .await;
    let ended = Instant::now();
    s.finish(&r2, 1).await;
    assert_refused_soon(&r2, live, ended, "the second attempt failed").await;
    let r3 = s.nth(3, 60).await;
    assert_chain(&[&r1, &r2, &r3], &mut seen, "the third attempt").await;
    let ended = Instant::now();
    s.finish(&r3, 0).await;
    assert_refused_soon(&r3, live, ended, "the last attempt").await;
    let d = wait_delivery(&api, "rk", e1, "delivered", 30).await;
    assert_eq!(d["attempts"], json!(3), "{d}");
    assert_eq!(deliveries(&api, "rk").await.len(), 1);
    let keys: Vec<String> = seen.iter().cloned().collect();
    assert_eq!(keys.len(), 3);
    assert_no_key_shown(&api, &["rk", "ev"], &[&r1], &keys).await;
    f.shutdown().await;
}
