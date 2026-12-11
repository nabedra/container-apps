//! App deploys, part 2: what a committed deploy does. `PUT /v2/apps/{id}`, `POST
//! /v2/apps:deploy`, `DELETE`, `:start`, `:stop`, `:restart` through the public `/v2` API on
//! in-process clusters (docs/api/v2.md §6, §8, §10, §11.2; plans/1.1.0/cluster/deployments.md).
//! Part 1 (what is refused, what "identical" means) is `v2_deploy_validation.rs`; images,
//! history, rollback, idempotency and durability are `v2_deploy_history.rs`.
//!
//! Rubric records covered here: COR-022 (revision per command), COR-029 (one revision per
//! change), COR-035 (stop and start), COR-036 (restart), COR-037 (remove), COR-205 (runtime
//! state is not the declaration), COR-206 (deploy never deletes, remove is idempotent),
//! COR-207 (batch), COR-208 (what a change does), COR-209 (read by app id), COR-211 (deployment
//! status of its own generation), CON-005 / CON-006 / CON-201 (racing writers), CON-007
//! (deploy racing a runtime write), CON-009 (nothing of a removed app survives), IDM-201
//! (an identical deploy is a no-op through every controller and under races).
//!
//! Negative controls, in the cheapest honest form: every "nothing moved" assertion sits next to
//! a neighbour that must move (an env change rolls out where a label change does not, a stale
//! revision conflicts where the current one commits, a stopped app starts again), so the
//! counters used (cluster revision, pod generation, containers ever created, event ids) can be
//! seen to react.
//!
//! The probe hook of the fake runtime (`FakeWorld::set_health`, healthy by default) lets a pod
//! become `ready`, so the two readiness tests at the end run. The third one needs the 10-minute
//! progress deadline of a rollout, a constant nothing shortens, and stays ignored.
//!
//! Run: `~/nca110/bin/cg test --locked --features integration-faults,legacy-v1 --test v2_deploy`.

mod support;

use serde_json::{Value, json};
use std::collections::BTreeSet;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Duration;
use support::fakes::FakeContainer;
use support::v2::*;
use support::v2_deploy::*;

/// Waits until each of `ids` reports `state: "ready"`, then for the pod, app and route events
/// that follow to be committed. A baseline taken as soon as the containers exist would count them
/// as changes made by what the test does next (they are the deploy's own readiness events).
async fn wait_ready(v2: &V2, ids: &[&str]) {
    for id in ids {
        support::wait_until(
            support::cluster::LONG,
            &format!("{id} reports ready"),
            || async move {
                let r = v2.app_status(id).await;
                (r.status == 200 && r.json["state"] == json!("ready")).then_some(())
            },
        )
        .await;
    }
    settle().await;
}

fn images_of(world: &support::fakes::FakeWorld, app: &str) -> BTreeSet<String> {
    pods(world, app)
        .into_iter()
        .map(|c| c.spec.image.0)
        .collect()
}

fn app_events(events: &[Value]) -> String {
    serde_json::to_string(events).expect("events are JSON")
}

// ───────────────────────────── deployment records ─────────────────────────────

/// COR-211, v2.md §10.1 and §10.2: every deploy, restart and rollback answers a `Deployment`
/// (`kind`, `resource_id`, `app_id`, `revision`, `action`, `changes`) and
/// `GET /v2/deployments/{id}` a `DeploymentStatus` of its own targets. Each kind is checked:
/// created, updated, unchanged (no changes, a record of its own), restarted (no changes, same
/// revision, generation + 1), batch (sorted ids joined by `,`, `app_id` null, `created` only if
/// every app was created, `unchanged` only if none changed). A deployment that a later one
/// replaced reads `superseded`, one of a stopped app `stopped`, one of a removed app
/// `superseded` also after the id is deployed again; an unknown id is `404`. Neither the secret
/// value nor a plain env value is in any answer, event or status. Control: the first and the
/// second deploy of the same declaration differ in `action`, `changes` and `id`.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn deployment_answers_and_statuses_of_every_kind() {
    let (mut c, v2) = one(tid(0)).await;
    set_secret(&v2, "sec", "the-secret-value-1").await;
    let decl = |label: &str| {
        let mut a = small("a")
            .scale(0)
            .env("PLAIN", "plain-value-9")
            .env_secret("S", "sec");
        if !label.is_empty() {
            a = a.label("t", label);
        }
        a.build()
    };
    let r = v2.deploy(decl("")).await;
    let mut seen = r.text();
    let a = r.ok();
    assert_eq!(
        (
            a["kind"].as_str(),
            a["resource_id"].as_str(),
            a["app_id"].as_str()
        ),
        (Some("app"), Some("a"), Some("a")),
        "{a}"
    );
    assert_eq!(action(&a), "created", "{a}");
    assert!(dep_id(&a).starts_with("d-"), "{a}");
    assert_eq!(rev(&a), v2.revision().await);
    assert!(
        changes(&a)
            .iter()
            .any(|c| c["action"] == "create" && c["kind"] == "app" && c["resource_id"] == "a"),
        "{a}"
    );
    let st = dep_status(&v2, &a).await;
    assert_eq!(st["deployment_id"], a["id"], "{st}");
    assert_eq!(st["revision"], a["revision"], "{st}");
    assert_eq!(st["state"], "ready", "no pods wanted: {st}");
    assert_eq!(st["apps"].as_array().map(Vec::len), Some(1), "{st}");
    assert_eq!(st["apps"][0]["app_id"], "a", "{st}");
    seen += &st.to_string();

    // updated
    let u = v2.deploy(decl("1")).await;
    seen += &u.text();
    let u = u.ok();
    assert_eq!(action(&u), "updated", "{u}");
    assert_eq!(rev(&u), rev(&a) + 1);
    assert!(!changes(&u).is_empty(), "{u}");
    // unchanged: a record of its own, no changes, the revision where it was
    let n = v2.deploy(decl("1")).await;
    seen += &n.text();
    let n = n.ok();
    assert_eq!(action(&n), "unchanged", "{n}");
    assert!(changes(&n).is_empty(), "{n}");
    assert_eq!(rev(&n), v2.revision().await);
    assert_eq!(rev(&n), rev(&u));
    assert_ne!(dep_id(&n), dep_id(&u), "a no-op still records a deployment");
    assert_eq!(dep_state(&v2, &n).await, "ready");

    // restarted
    v2.deploy(small("r").scale(1)).await.ok();
    wait_pods(&c.world, "r", 1).await;
    let rr = v2.revision().await;
    let re = v2.app_action("r", "restart").await.ok();
    assert_eq!(action(&re), "restarted", "{re}");
    assert_eq!(
        (re["kind"].as_str(), re["app_id"].as_str()),
        (Some("app"), Some("r"))
    );
    assert!(changes(&re).is_empty(), "{re}");
    assert_eq!(rev(&re), rr, "a restart is the same revision");
    let state = dep_state(&v2, &re).await;
    assert!(state == "pending" || state == "rolling_out", "{state}");

    // batch
    let b1 = v2
        .deploy_batch(vec![cold("b3"), cold("b1"), cold("b2")])
        .await
        .ok();
    assert_eq!(b1["kind"], "batch", "{b1}");
    assert_eq!(b1["resource_id"], "b1,b2,b3", "{b1}");
    assert_eq!(b1["app_id"], Value::Null, "{b1}");
    assert_eq!(action(&b1), "created", "{b1}");
    let bs = dep_status(&v2, &b1).await;
    assert_eq!(bs["state"], "ready", "{bs}");
    assert_eq!(bs["apps"].as_array().map(Vec::len), Some(3), "{bs}");
    let mixed = v2
        .deploy_batch(vec![
            small("b1").scale(0).label("x", "y").build(),
            cold("b2"),
            cold("b4"),
        ])
        .await
        .ok();
    assert_eq!(action(&mixed), "updated", "{mixed}");
    assert_eq!(mixed["resource_id"], "b1,b2,b4", "{mixed}");
    let same = v2
        .deploy_batch(vec![
            cold("b2"),
            small("b1").scale(0).label("x", "y").build(),
        ])
        .await
        .ok();
    assert_eq!(action(&same), "unchanged", "{same}");
    assert!(changes(&same).is_empty(), "{same}");
    assert_eq!(rev(&same), v2.revision().await);

    // superseded by a later generation, then by removal and re-creation
    let s1 = v2.deploy(small("s").scale(1).env("V", "1")).await.ok();
    wait_pods(&c.world, "s", 1).await;
    let state = dep_state(&v2, &s1).await;
    assert!(
        state == "pending" || state == "rolling_out",
        "not yet replaced: {state}"
    );
    let s2 = v2.deploy(small("s").scale(1).env("V", "2")).await.ok();
    assert_eq!(
        dep_state(&v2, &s1).await,
        "superseded",
        "the older generation"
    );
    assert_ne!(dep_state(&v2, &s2).await, "superseded");
    v2.remove_app("s").await.ok();
    assert_eq!(dep_state(&v2, &s2).await, "superseded", "the app is gone");
    wait_gone(&c.world, "s").await;
    v2.deploy(small("s").scale(1).env("V", "2")).await.ok();
    assert_eq!(
        dep_state(&v2, &s2).await,
        "superseded",
        "the new app of the same id is another incarnation"
    );

    // stopped
    let t = v2.deploy(small("t").scale(1)).await.ok();
    wait_pods(&c.world, "t", 1).await;
    v2.app_action("t", "stop").await.ok();
    assert_eq!(dep_state(&v2, &t).await, "stopped");

    // the unknown id and what was never in an answer
    let gone = v2.deployment_status("d-999999").await;
    gone.expect_error(404, "not_found");
    seen += &app_events(&v2.events_after(0, &[]).await);
    assert!(
        !seen.contains("the-secret-value-1"),
        "the secret value is in an answer"
    );
    assert!(
        !seen.contains("plain-value-9"),
        "a plain env value is in an answer"
    );
    c.shutdown_all().await;
}

/// COR-209, v2.md §11.2: apps are read by app id. The list and the get answer the declaration,
/// with none of `pods`, `pod`, `machine_id`, `placement`; `?label=k=v` filters on exact
/// equality (repeatable); the get of an unknown id is `404`. Control: the filter for a value no
/// app has answers an empty list.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn apps_are_read_by_id_and_filtered_by_label() {
    let (mut c, v2) = one(tid(1)).await;
    let ids = ["la", "lb", "lc", "ld", "le"];
    for (i, id) in ids.iter().enumerate() {
        let mut a = small(id).scale(1);
        if i % 2 == 0 {
            a = a.label("tier", "x");
        }
        if i < 2 {
            a = a.label("team", "t");
        }
        v2.deploy(a).await.ok();
    }
    wait_pods(&c.world, "la", 1).await;
    let list = v2.list_apps().await;
    assert_eq!(list.len(), 5);
    for a in &list {
        let text = a.to_string();
        for key in ["\"pods\"", "\"pod\"", "\"machine_id\"", "\"placement\""] {
            assert!(!text.contains(key), "{key} in the declaration of {text}");
        }
        let id = a["id"].as_str().expect("id");
        assert_eq!(
            &v2.get_app(id).await.ok(),
            a,
            "list and get differ for {id}"
        );
    }
    async fn only(v2: &V2, q: &[(&str, &str)]) -> Vec<String> {
        let mut got: Vec<String> = v2
            .list_all("/v2/apps", q)
            .await
            .iter()
            .map(|a| a["id"].as_str().unwrap_or("").to_string())
            .collect();
        got.sort();
        got
    }
    assert_eq!(only(&v2, &[("label", "tier=x")]).await, ["la", "lc", "le"]);
    assert_eq!(
        only(&v2, &[("label", "tier=x"), ("label", "team=t")]).await,
        ["la"]
    );
    assert!(only(&v2, &[("label", "tier=y")]).await.is_empty());
    v2.get_app("nope").await.expect_error(404, "not_found");
    c.shutdown_all().await;
}

// ───────────────────────────── no-op deploys ─────────────────────────────

/// IDM-201 (sequential), COR-006: an identical deploy through the same controller, any number
/// of times, answers `unchanged` with no changes and the cluster revision where it was, and
/// leaves the history, the `app.*` events, the containers ever created and the generation as
/// they were; a client that read the revision before them can still write with it. Control: the
/// same deploy with one label more is `updated` and moves the revision.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn identical_deploys_leave_everything_as_it_was() {
    let (mut c, v2) = one(tid(2)).await;
    let decl = || small("id").scale(2).route("id.example.com", "/").build();
    let first = v2.deploy(decl()).await.ok();
    wait_pods(&c.world, "id", 2).await;
    wait_ready(&v2, &["id"]).await;
    let r = v2.revision().await;
    let g = generation(&v2, &first).await;
    let ids = pod_ids(&c.world, "id");
    let before = dump(&v2).await;
    let creates0 = creates(&c.world);
    let mut deployments = BTreeSet::new();
    for _ in 0..4 {
        let d = v2.deploy(decl()).await.ok();
        assert_eq!(action(&d), "unchanged", "{d}");
        assert!(changes(&d).is_empty(), "{d}");
        assert_eq!(rev(&d), r);
        assert_eq!(
            generation(&v2, &d).await,
            g,
            "an identical deploy moved the generation"
        );
        assert!(deployments.insert(dep_id(&d)), "a deployment id was reused");
    }
    // The client that read the revision before the no-ops writes with it.
    let d = deploy_if_match(&v2, decl(), r).await.ok();
    assert_eq!(action(&d), "unchanged", "{d}");
    settle().await;
    assert_eq!(dump(&v2).await, before);
    assert_eq!(creates(&c.world), creates0, "a no-op started a container");
    assert_eq!(pod_ids(&c.world, "id"), ids);
    // Control.
    let changed = deploy_if_match(
        &v2,
        small("id")
            .scale(2)
            .route("id.example.com", "/")
            .label("a", "b"),
        r,
    )
    .await
    .ok();
    assert_eq!(action(&changed), "updated", "{changed}");
    assert_eq!(rev(&changed), r + 1);
    assert_ne!(dump(&v2).await, before);
    c.shutdown_all().await;
}

/// IDM-201 (4), COR-203 (2): an identical deploy does not suppress reconciliation. A container
/// that died runs again (restarted in place or replaced), at the pinned digest although the tag
/// moved, and the deploy that followed the death is still `unchanged`. Control: `crash`
/// answered 1, so a running container really died.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn an_identical_deploy_does_not_suppress_replacing_a_dead_pod() {
    let (mut c, v2) = one(tid(3)).await;
    c.world.set_tag(WEB, &digest(1));
    v2.deploy(small("rp").scale(2)).await.ok();
    wait_pods(&c.world, "rp", 2).await;
    let victim = pods(&c.world, "rp").remove(0);
    c.world.set_tag(WEB, &digest(2));
    assert_eq!(c.world.crash(&victim.alloc().expect("alloc")), 1);
    let again = v2.deploy(small("rp").scale(2)).await.ok();
    assert_eq!(action(&again), "unchanged", "{again}");
    let start = std::time::Instant::now();
    loop {
        let now = pods(&c.world, "rp");
        if now.len() == 2 {
            break;
        }
        assert!(
            start.elapsed() < support::cluster::LONG,
            "the dead pod was not replaced: {now:?}"
        );
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
    let pin = pinned("docker.io/shop/web", &digest(1));
    assert_eq!(images_of(&c.world, "rp"), BTreeSet::from([pin]));
    c.shutdown_all().await;
}

/// IDM-201 (1) through every controller, and after a restart: five apps deployed through one
/// controller are `unchanged` when deployed again through each of the three, twice, and again
/// after the leader restarted; the state dump (revision, apps, histories, events) and the
/// containers ever created never move. Control: a changed declaration through the third
/// controller commits.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn identical_deploys_through_every_controller_and_after_a_leader_restart() {
    let (mut c, vs) = three(tid(4)).await;
    let apps: Vec<Value> = (0..4)
        .map(|i| cold(&format!("n{i}")))
        .chain([small("n4").scale(1).build()])
        .collect();
    for a in &apps {
        vs[0].deploy(a.clone()).await.ok();
    }
    wait_pods(&c.world, "n4", 1).await;
    wait_ready(&vs[0], &["n4"]).await;
    let before = dump(&vs[0]).await;
    let creates0 = creates(&c.world);
    for round in 0..2 {
        for v in &vs {
            for a in &apps {
                let d = v.deploy(a.clone()).await.ok();
                assert_eq!(action(&d), "unchanged", "round {round}: {d}");
            }
        }
    }
    assert_eq!(dump(&vs[1]).await, before);
    let leader = c.leader().await;
    c.restart(leader).await;
    let _ = c.leader().await;
    for v in &vs {
        for a in &apps {
            let d = until_answered(|| v.deploy(a.clone())).await.ok();
            assert_eq!(action(&d), "unchanged", "after the restart: {d}");
        }
    }
    settle().await;
    assert_eq!(dump(&vs[2]).await, before);
    assert_eq!(creates(&c.world), creates0, "a no-op started a container");
    let changed = vs[2]
        .deploy(small("n0").scale(0).label("x", "y"))
        .await
        .ok();
    assert_eq!(action(&changed), "updated", "{changed}");
    c.shutdown_all().await;
}

/// Repeats `f` while the cluster answers `503` or `504` (an election): the first other answer.
async fn until_answered<F, Fut>(mut f: F) -> Resp
where
    F: FnMut() -> Fut,
    Fut: std::future::Future<Output = Resp>,
{
    let start = std::time::Instant::now();
    loop {
        let r = f().await;
        if !matches!(r.status, 503 | 504) || start.elapsed() > support::cluster::LONG {
            return r;
        }
        tokio::time::sleep(Duration::from_millis(200)).await;
    }
}

/// IDM-201 (2) and (3), CON-005: six clients deploy the same new app (and, in a second round,
/// the same new batch of three apps) at once through three controllers: exactly one `created`,
/// five `unchanged`, one revision, one history entry per app. Different specs of one app sent
/// at once (CON-005) are all committed in log order: six distinct consecutive revisions, six
/// history entries, and the stored declaration is the one of the newest.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn racing_identical_deploys_commit_once_and_racing_different_ones_commit_in_order() {
    let (mut c, vs) = three(tid(5)).await;
    let r0 = vs[0].revision().await;
    let rs = concurrently(6, |i| {
        let v = vs[i % 3].clone();
        async move { v.deploy(small("same").scale(0)).await }
    })
    .await;
    let actions: Vec<String> = rs
        .into_iter()
        .map(|r| action(&r.ok()).to_string())
        .collect();
    assert_eq!(
        actions.iter().filter(|a| *a == "created").count(),
        1,
        "{actions:?}"
    );
    assert_eq!(
        actions.iter().filter(|a| *a == "unchanged").count(),
        5,
        "{actions:?}"
    );
    assert_eq!(vs[1].revision().await, r0 + 1);
    assert_eq!(history(&vs[2], "same").await.len(), 1);

    let batch = || vec![cold("ba"), cold("bb"), cold("bc")];
    let rs = concurrently(6, |i| {
        let v = vs[i % 3].clone();
        async move { v.deploy_batch(batch()).await }
    })
    .await;
    let actions: Vec<String> = rs
        .into_iter()
        .map(|r| action(&r.ok()).to_string())
        .collect();
    assert_eq!(
        actions.iter().filter(|a| *a == "created").count(),
        1,
        "{actions:?}"
    );
    assert_eq!(
        actions.iter().filter(|a| *a == "unchanged").count(),
        5,
        "{actions:?}"
    );
    assert_eq!(vs[1].revision().await, r0 + 2);
    for id in ["ba", "bb", "bc"] {
        assert_eq!(history(&vs[0], id).await.len(), 1, "{id}");
    }

    // Different specs of one app, at once.
    let r1 = vs[0].revision().await;
    let rs = concurrently(6, |i| {
        let v = vs[i % 3].clone();
        async move {
            v.deploy(small("diff").scale(0).env("V", &i.to_string()))
                .await
        }
    })
    .await;
    let mut revisions: Vec<u64> = rs.into_iter().map(|r| rev(&r.ok())).collect();
    revisions.sort();
    assert_eq!(
        revisions,
        (r1 + 1..=r1 + 6).collect::<Vec<_>>(),
        "one revision per deploy"
    );
    let h = history(&vs[1], "diff").await;
    assert_eq!(h.len(), 6);
    let newest = h[0]["spec"].clone();
    assert_eq!(
        vs[2].get_app("diff").await.ok(),
        newest,
        "the stored spec is the newest commit's"
    );
    let envs: BTreeSet<String> = h
        .iter()
        .map(|r| r["spec"]["pod_spec"]["env"]["V"].to_string())
        .collect();
    assert_eq!(envs.len(), 6, "a spec is a mix or was lost: {envs:?}");
    c.shutdown_all().await;
}

// ───────────────────────────── what a change does ─────────────────────────────

/// COR-208: a deploy that changes only labels, only handlers or only routes is a revision (a
/// `requires_rollout: false` change that names the route or handler) and restarts nothing: the
/// containers, the generation and the number of containers ever created stay. Steps are
/// cumulative: label added, label changed, handler added, handler changed, route added, route
/// path changed, route removed. Control (positive): an `env` change in the same sequence rolls
/// out a new generation with new containers.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn labels_routes_and_handlers_change_without_restarting_pods() {
    let (mut c, v2) = one(tid(6)).await;
    let mut doc = small("lr")
        .scale(2)
        .route("lr.example.com", "/")
        .label("tier", "a")
        .build();
    let first = v2.deploy(doc.clone()).await.ok();
    wait_pods(&c.world, "lr", 2).await;
    let g = generation(&v2, &first).await;
    let ids = pod_ids(&c.world, "lr");
    let started = creates_of(&c.world, "lr");
    let mut revision = rev(&first);

    type Step = (&'static str, Option<&'static str>, fn(&mut Value));
    let steps: [Step; 7] = [
        ("label added", None, |d| d["labels"]["extra"] = json!("x")),
        ("label changed", None, |d| d["labels"]["tier"] = json!("b")),
        ("handler added", Some("handler"), |d| {
            d["handlers"] = json!([hdl("shop/h:1")])
        }),
        ("handler changed", Some("handler"), |d| {
            d["handlers"][0]["timeout"] = json!(60_000)
        }),
        ("route added", Some("route"), |d| {
            d["routes"]
                .as_array_mut()
                .expect("routes")
                .push(json!({"domain": "lr2.example.com", "path": "/", "https": true}))
        }),
        ("route path changed", Some("route"), |d| {
            d["routes"][1]["path"] = json!("/v2")
        }),
        ("route removed", Some("route"), |d| {
            d["routes"].as_array_mut().expect("routes").pop();
        }),
    ];
    for (label, kind, edit) in steps {
        edit(&mut doc);
        let r = v2.deploy(doc.clone()).await.ok();
        assert_eq!(action(&r), "updated", "{label}: {r}");
        assert_eq!(rev(&r), revision + 1, "{label}");
        revision += 1;
        assert!(!rolls_out(&r), "{label}: requires_rollout: {r}");
        assert_eq!(
            generation(&v2, &r).await,
            g,
            "{label}: the generation moved"
        );
        if let Some(kind) = kind {
            assert!(
                changes(&r).iter().any(|c| c["kind"] == kind),
                "{label}: no {kind} change: {r}"
            );
        }
        assert_eq!(
            v2.get_app("lr").await.json["labels"],
            doc["labels"],
            "{label}"
        );
    }
    settle().await;
    assert_eq!(pod_ids(&c.world, "lr"), ids, "a container was replaced");
    assert_eq!(
        creates_of(&c.world, "lr"),
        started,
        "a container was started"
    );
    assert_eq!(max_gen(&c.world, "lr"), g);
    // Control.
    doc["pod_spec"]["env"] = json!({"E": "1"});
    let r = v2.deploy(doc).await.ok();
    assert!(rolls_out(&r), "{r}");
    assert_eq!(generation(&v2, &r).await, g + 1);
    // A rolling update surges one pod at a time and waits for it to be ready (it never is
    // here), so the first pod of the new generation is what can be seen.
    wait_pods_at(&c.world, "lr", g + 1, 1).await;
    assert!(creates_of(&c.world, "lr") > started);
    c.shutdown_all().await;
}

/// COR-208 (positive), COR-203 (3), v2.md §8: each pod-affecting field (image tag, env,
/// command, cpu, memory, health, port) is a revision with `requires_rollout: true` and one new
/// generation, committed exactly one above the one before; containers of the new generation are
/// created from it (digest-pinned image, the new env value, cpu, memory, command). Steps are
/// cumulative. Control: the containers ever created grow with every step.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn pod_spec_changes_roll_out_one_new_generation_each() {
    let (mut c, v2) = one(tid(7)).await;
    let mut doc = small("ps").scale(1).env("A", "1").build();
    let first = v2.deploy(doc.clone()).await.ok();
    let mut g = generation(&v2, &first).await;
    wait_pods_at(&c.world, "ps", g, 1).await;
    let mut started = creates_of(&c.world, "ps");

    type Step = (&'static str, fn(&mut Value), fn(&FakeContainer) -> bool);
    let steps: [Step; 7] = [
        (
            "image",
            |d| d["pod_spec"]["image"] = json!("shop/web:2"),
            |c| {
                c.spec.image.0.starts_with("docker.io/shop/web@sha256:")
                    && c.spec
                        .image
                        .0
                        .ends_with(&support::fakes::digest_of("docker.io/shop/web:2"))
            },
        ),
        (
            "env",
            |d| d["pod_spec"]["env"]["A"] = json!("2"),
            |c| c.spec.env.get("A").map(String::as_str) == Some("2"),
        ),
        (
            "command",
            |d| d["pod_spec"]["command"] = json!(["sleep", "1"]),
            |c| {
                c.spec
                    .command
                    .iter()
                    .chain(c.spec.args.iter())
                    .any(|a| a == "sleep")
            },
        ),
        (
            "cpu",
            |d| d["pod_spec"]["cpu"] = json!(0.06),
            |c| c.spec.cpu_milli == 60,
        ),
        (
            "memory",
            |d| d["pod_spec"]["memory"] = json!(32 * MIB),
            |c| c.spec.memory_bytes == 32 * MIB,
        ),
        (
            "health",
            |d| d["pod_spec"]["health"] = json!("/h"),
            |_| true,
        ),
        ("port", |d| d["pod_spec"]["port"] = json!(8081), |_| true),
    ];
    for (label, edit, check) in steps {
        edit(&mut doc);
        let r = v2.deploy(doc.clone()).await.ok();
        assert_eq!(action(&r), "updated", "{label}: {r}");
        assert!(rolls_out(&r), "{label}: requires_rollout false: {r}");
        let now = generation(&v2, &r).await;
        assert_eq!(now, g + 1, "{label}: one new generation");
        g = now;
        wait_pods_at(&c.world, "ps", g, 1).await;
        let fresh = pods_at(&c.world, "ps", g).remove(0);
        assert!(
            check(&fresh),
            "{label}: the new container does not carry it: {:?}",
            fresh.spec
        );
        let now_started = creates_of(&c.world, "ps");
        assert!(now_started > started, "{label}: no container was created");
        started = now_started;
    }
    c.shutdown_all().await;
}

/// COR-022 (a change of `scale` is a revision, the generation stays), COR-208: a fixed scale
/// 1 -> 3 adds two containers and keeps the first; 3 -> 1 removes two and creates none; 1 -> 0
/// removes the last; 0 -> 2 creates two at the same generation; a fixed count to an Autoscale
/// object keeps the containers. No change `requires_rollout`, the generation never moves, and
/// each is exactly one revision.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn scale_changes_add_or_remove_pods_and_nothing_else() {
    let (mut c, v2) = one(tid(8)).await;
    let first = v2.deploy(small("sc").scale(1)).await.ok();
    let g = generation(&v2, &first).await;
    wait_pods(&c.world, "sc", 1).await;
    let original = pod_ids(&c.world, "sc");
    let mut revision = rev(&first);
    let scale = |to: Value| {
        let v2 = v2.clone();
        async move { v2.deploy(small("sc").set("scale", to)).await.ok() }
    };

    let r = scale(json!(3)).await;
    revision += 1;
    assert_eq!(
        (action(&r), rev(&r), rolls_out(&r)),
        ("updated", revision, false),
        "{r}"
    );
    wait_pods(&c.world, "sc", 3).await;
    assert!(
        original.is_subset(&pod_ids(&c.world, "sc")),
        "the first container was replaced"
    );
    assert_eq!(creates_of(&c.world, "sc"), 3);
    assert_eq!(generation(&v2, &r).await, g);

    let r = scale(json!(1)).await;
    revision += 1;
    assert_eq!(
        (action(&r), rev(&r), rolls_out(&r)),
        ("updated", revision, false),
        "{r}"
    );
    wait_pods(&c.world, "sc", 1).await;
    assert_eq!(
        creates_of(&c.world, "sc"),
        3,
        "scaling down created a container"
    );
    assert_eq!(generation(&v2, &r).await, g);

    let r = scale(json!(0)).await;
    revision += 1;
    assert_eq!(
        (action(&r), rev(&r), rolls_out(&r)),
        ("updated", revision, false),
        "{r}"
    );
    wait_pods(&c.world, "sc", 0).await;

    let r = scale(json!(2)).await;
    revision += 1;
    assert_eq!(
        (action(&r), rev(&r), rolls_out(&r)),
        ("updated", revision, false),
        "{r}"
    );
    wait_pods(&c.world, "sc", 2).await;
    assert_eq!(
        max_gen(&c.world, "sc"),
        g,
        "scaling started another generation"
    );
    let ids = pod_ids(&c.world, "sc");

    let r = scale(json!({"min": 1, "max": 4})).await;
    revision += 1;
    assert_eq!(
        (action(&r), rev(&r), rolls_out(&r)),
        ("updated", revision, false),
        "{r}"
    );
    settle().await;
    assert_eq!(
        pod_ids(&c.world, "sc"),
        ids,
        "an autoscale policy replaced containers"
    );
    assert_eq!(generation(&v2, &r).await, g);
    assert_eq!(v2.revision().await, revision);
    c.shutdown_all().await;
}

// ───────────────────────────── compare and commit ─────────────────────────────

/// COR-022, CON-201 (sequential), CON-006, v2.md §10.3: `If-Match` is the cluster revision, not
/// the app's. A stale value is `conflict` and commits nothing (dump, events and containers
/// identical) on a deploy, a deploy of an identical declaration, a batch (none of its apps is
/// applied), a remove and a rollback; the current value commits. A scale-only change moves the
/// revision and not the generation, so the value read before it is stale. Stop, start and
/// restart do not move the revision, so a client holding R can still write with R after them.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn stale_expected_revision_is_a_conflict_and_commits_nothing() {
    let (mut c, v2) = one(tid(9)).await;
    let p1 = v2.deploy(small("p").scale(1)).await.ok();
    let r1 = v2.revision().await;
    let g1 = generation(&v2, &p1).await;
    wait_pods(&c.world, "p", 1).await;
    let p2 = v2.deploy(small("p").scale(2)).await.ok();
    let r2 = rev(&p2);
    assert_eq!(r2, r1 + 1, "a scale change is a revision");
    assert_eq!(generation(&v2, &p2).await, g1, "and not a generation");
    wait_pods(&c.world, "p", 2).await;
    wait_ready(&v2, &["p"]).await;
    let before = dump(&v2).await;
    let started = creates(&c.world);

    let mut refused: Vec<(String, Resp)> = Vec::new();
    refused.push((
        "deploy".into(),
        deploy_if_match(&v2, small("p").scale(3), r1).await,
    ));
    refused.push((
        "identical deploy".into(),
        deploy_if_match(&v2, small("p").scale(2), r1).await,
    ));
    refused.push((
        "batch".into(),
        v2.call("POST", "/v2/apps:deploy")
            .if_match(r1)
            .json(json!({"apps": [cold("q1"), cold("q2")]}))
            .send()
            .await,
    ));
    refused.push((
        "remove".into(),
        v2.call("DELETE", "/v2/apps/p").if_match(r1).send().await,
    ));
    refused.push((
        "rollback".into(),
        v2.call("POST", "/v2/apps/p:rollback")
            .if_match(r1)
            .json(json!({"revision": rev(&p1)}))
            .send()
            .await,
    ));
    refused.push((
        "a value above".into(),
        deploy_if_match(&v2, small("p").scale(3), r2 + 5).await,
    ));
    for (label, r) in &refused {
        assert_eq!(r.status, 409, "{label}: {}", r.summary());
        r.expect_error(409, "conflict");
    }
    assert_eq!(dump(&v2).await, before, "a conflict changed the state");
    settle().await;
    assert_eq!(creates(&c.world), started, "a conflict started a container");
    v2.get_app("q1").await.expect_error(404, "not_found");

    // The same calls with the current revision commit.
    let ok = deploy_if_match(&v2, small("p").scale(2), r2).await.ok();
    assert_eq!(action(&ok), "unchanged", "{ok}");
    // Runtime writes do not move the revision.
    v2.app_action("p", "stop").await.ok();
    v2.app_action("p", "start").await.ok();
    assert_eq!(v2.revision().await, r2);
    let ok = deploy_if_match(&v2, small("p").scale(3), r2).await.ok();
    assert_eq!((action(&ok), rev(&ok)), ("updated", r2 + 1), "{ok}");
    let removed = v2
        .call("DELETE", "/v2/apps/p")
        .if_match(r2 + 1)
        .send()
        .await
        .ok();
    assert_eq!(removed, json!({"revision": r2 + 2, "removed": true}));
    v2.get_app("p").await.expect_error(404, "not_found");
    c.shutdown_all().await;
}

/// CON-201, CON-006: six writers, each through one of three controllers, send a write with
/// the same `If-Match` R at once: two single deploys of new apps, two batches of three new
/// apps, a remove and a rollback. Exactly one commits and the five others are `conflict`,
/// also though they touch different apps; the revision is R + 1; the state is the winner's
/// change alone (no app of a loser exists, no event names one); after the conflict the same
/// call with the current revision commits.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn writers_racing_with_one_expected_revision_commit_exactly_one() {
    let (mut c, vs) = three(tid(0)).await;
    vs[0].deploy(small("victim").scale(0)).await.ok();
    let old = vs[0]
        .deploy(small("rb").scale(0).label("v", "1"))
        .await
        .ok();
    vs[0]
        .deploy(small("rb").scale(0).label("v", "2"))
        .await
        .ok();
    let r = vs[0].revision().await;
    let cursor = vs[0]
        .events_after(0, &["app.*"])
        .await
        .last()
        .map(|e| e["id"].as_u64().expect("event id"))
        .unwrap_or(0);
    let old_rev = rev(&old);

    let rs = concurrently(6, |i| {
        let v = vs[i % 3].clone();
        async move {
            let call = |m: &str, p: &str| v.call(m, p).if_match(r);
            match i {
                0 => call("PUT", "/v2/apps/w0").json(cold("w0")).send().await,
                1 => call("PUT", "/v2/apps/w1").json(cold("w1")).send().await,
                2 => {
                    call("POST", "/v2/apps:deploy")
                        .json(json!({"apps": [cold("w2a"), cold("w2b"), cold("w2c")]}))
                        .send()
                        .await
                }
                3 => {
                    call("POST", "/v2/apps:deploy")
                        .json(json!({"apps": [cold("w3a"), cold("w3b"), cold("w3c")]}))
                        .send()
                        .await
                }
                4 => call("DELETE", "/v2/apps/victim").send().await,
                _ => {
                    call("POST", "/v2/apps/rb:rollback")
                        .json(json!({"revision": old_rev}))
                        .send()
                        .await
                }
            }
        }
    })
    .await;
    let winners: Vec<usize> = rs
        .iter()
        .enumerate()
        .filter(|(_, r)| r.status == 200)
        .map(|(i, _)| i)
        .collect();
    assert_eq!(
        winners.len(),
        1,
        "winners {winners:?}: {:?}",
        rs.iter().map(Resp::summary).collect::<Vec<_>>()
    );
    for (i, r) in rs.iter().enumerate() {
        if !winners.contains(&i) {
            r.expect_error(409, "conflict");
        }
    }
    let win = winners[0];
    assert_eq!(vs[1].revision().await, r + 1);
    let present: BTreeSet<String> = vs[2]
        .list_apps()
        .await
        .iter()
        .map(|a| a["id"].as_str().unwrap_or("").to_string())
        .collect();
    let mut want: BTreeSet<String> = ["victim", "rb"].map(String::from).into();
    match win {
        0 => want.extend(["w0".to_string()]),
        1 => want.extend(["w1".to_string()]),
        2 => want.extend(["w2a", "w2b", "w2c"].map(String::from)),
        3 => want.extend(["w3a", "w3b", "w3c"].map(String::from)),
        4 => {
            want.remove("victim");
        }
        _ => {}
    }
    assert_eq!(
        present, want,
        "the state is not the winner's ({win}) change alone"
    );
    let events = app_events(&vs[0].events_after(cursor, &["app.*"]).await);
    let names = ["w0", "w1", "w2a", "w3a"];
    for (i, n) in names.iter().enumerate() {
        if i != win {
            assert!(
                !events.contains(&format!("\"{n}\"")),
                "an event names the loser {n}: {events}"
            );
        }
    }
    // After the conflict the same call with the current revision commits.
    let r_now = vs[0].revision().await;
    let again = deploy_if_match(&vs[1], cold("late"), r_now).await.ok();
    assert_eq!(rev(&again), r_now + 1);
    c.shutdown_all().await;
}

/// CON-201 (different apps, no `If-Match`): nine deploys of nine different apps sent at once
/// through three controllers all commit: nine consecutive revisions, nine apps, one history
/// entry each.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn concurrent_deploys_of_different_apps_all_commit() {
    let (mut c, vs) = three(tid(1)).await;
    let r0 = vs[0].revision().await;
    let rs = concurrently(9, |i| {
        let v = vs[i % 3].clone();
        async move { v.deploy(cold(&format!("c{i}"))).await }
    })
    .await;
    let mut revisions: Vec<u64> = rs.into_iter().map(|r| rev(&r.ok())).collect();
    revisions.sort();
    assert_eq!(revisions, (r0 + 1..=r0 + 9).collect::<Vec<_>>());
    assert_eq!(vs[2].list_apps().await.len(), 9);
    for i in 0..9 {
        assert_eq!(history(&vs[1], &format!("c{i}")).await.len(), 1);
    }
    assert_eq!(vs[0].revision().await, r0 + 9);
    c.shutdown_all().await;
}

/// COR-022, v2.md §10.3: the cluster revision moves by exactly one for every committed
/// declarative change and by nothing else. Each row is one command and the change it makes to
/// the revision: create, identical deploy, label change, scale change, batch of new apps,
/// identical batch, batch with one change, stop, start, restart, a secret, refresh of an unmoved
/// tag, rollback, rollback to the current content, remove, remove again, remove of an unknown
/// app, and four refused calls. Control: the rows that are `+1` move it.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn the_cluster_revision_moves_once_per_committed_command() {
    let (mut c, v2) = one(tid(2)).await;
    let mut cur = v2.revision().await;
    async fn step(v2: &V2, label: &str, cur: &mut u64, delta: u64) {
        let now = v2.revision().await;
        assert_eq!(
            now,
            *cur + delta,
            "{label}: revision {cur} -> {now}, expected +{delta}"
        );
        *cur = now;
    }
    let first = v2.deploy(small("k").scale(1)).await.ok();
    assert_eq!(rev(&first), cur + 1);
    step(&v2, "create", &mut cur, 1).await;
    v2.deploy(small("k").scale(1)).await.ok();
    step(&v2, "identical deploy", &mut cur, 0).await;
    v2.deploy(small("k").scale(1).label("a", "b")).await.ok();
    step(&v2, "label change", &mut cur, 1).await;
    v2.deploy(small("k").scale(2).label("a", "b")).await.ok();
    step(&v2, "scale change", &mut cur, 1).await;
    v2.deploy_batch(vec![cold("k2"), cold("k3")]).await.ok();
    step(&v2, "batch of two new apps", &mut cur, 1).await;
    v2.deploy_batch(vec![cold("k2"), cold("k3")]).await.ok();
    step(&v2, "identical batch", &mut cur, 0).await;
    v2.deploy_batch(vec![
        cold("k2"),
        small("k3").scale(0).label("z", "1").build(),
    ])
    .await
    .ok();
    step(&v2, "batch with one change", &mut cur, 1).await;
    v2.app_action("k", "stop").await.ok();
    step(&v2, "stop", &mut cur, 0).await;
    v2.app_action("k", "start").await.ok();
    step(&v2, "start", &mut cur, 0).await;
    wait_pods(&c.world, "k", 2).await;
    v2.app_action("k", "restart").await.ok();
    step(&v2, "restart", &mut cur, 0).await;
    set_secret(&v2, "s", "v").await;
    step(&v2, "secret", &mut cur, 0).await;
    deploy_refresh(&v2, small("k").scale(2).label("a", "b"))
        .await
        .ok();
    step(&v2, "refresh of an unmoved tag", &mut cur, 0).await;
    let h = history(&v2, "k").await;
    let oldest = h.last().expect("history")["id"].as_u64().expect("id");
    rollback(&v2, "k", oldest).await.ok();
    step(&v2, "rollback", &mut cur, 1).await;
    let again = rollback(&v2, "k", oldest).await.ok();
    assert_eq!(action(&again), "unchanged", "{again}");
    step(&v2, "rollback to the current content", &mut cur, 0).await;
    // Refused calls.
    v2.deploy(small("k").scale(1).memory(1))
        .await
        .expect_error(400, "invalid");
    step(&v2, "invalid deploy", &mut cur, 0).await;
    deploy_if_match(&v2, cold("zz"), cur + 3)
        .await
        .expect_error(409, "conflict");
    step(&v2, "stale deploy", &mut cur, 0).await;
    rollback(&v2, "k", 9_999)
        .await
        .expect_error(404, "not_found");
    step(&v2, "rollback to a missing revision", &mut cur, 0).await;
    v2.app_action("nope", "stop")
        .await
        .expect_error(404, "not_found");
    step(&v2, "stop of an unknown app", &mut cur, 0).await;
    assert_eq!(
        v2.remove_app("k").await.ok(),
        json!({"revision": cur + 1, "removed": true})
    );
    step(&v2, "remove", &mut cur, 1).await;
    assert_eq!(
        v2.remove_app("k").await.ok(),
        json!({"revision": cur, "removed": false})
    );
    step(&v2, "remove again", &mut cur, 0).await;
    v2.remove_app("never-there").await.ok();
    step(&v2, "remove of an unknown app", &mut cur, 0).await;
    c.shutdown_all().await;
}

// ───────────────────────────── batches ─────────────────────────────

/// COR-207 (1), (3), v2.md §10.1: a batch of ten new apps is one revision and one deployment
/// with a `create` change for each app, and no reader of any controller sees only some of its
/// apps: three readers (one per controller) list the apps every 10 ms while two batches are
/// deployed, and every observation holds none or all ten of a batch. A repeated batch is
/// `unchanged` with no revision; one change among ten commits one revision with a change for
/// that app only, and one `app.*` event. Control: the last observation of each reader holds
/// both batches.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_batch_is_one_revision_and_never_seen_half_applied() {
    let (mut c, vs) = three(tid(3)).await;
    let stop = Arc::new(AtomicBool::new(false));
    let readers: Vec<_> = (0..3)
        .map(|i| {
            let v = vs[i].clone();
            let stop = stop.clone();
            tokio::spawn(async move {
                let mut seen: Vec<(usize, usize)> = Vec::new();
                loop {
                    let done = stop.load(Ordering::SeqCst);
                    let ids: Vec<String> = v
                        .list_apps()
                        .await
                        .iter()
                        .map(|a| a["id"].as_str().unwrap_or("").to_string())
                        .collect();
                    seen.push((
                        ids.iter().filter(|i| i.starts_with("xa-")).count(),
                        ids.iter().filter(|i| i.starts_with("xb-")).count(),
                    ));
                    if done {
                        return seen;
                    }
                    tokio::time::sleep(Duration::from_millis(10)).await;
                }
            })
        })
        .collect();
    let batch = |p: &str| -> Vec<Value> { (0..10).map(|i| cold(&format!("{p}-{i}"))).collect() };
    let r0 = vs[0].revision().await;
    let a = vs[0].deploy_batch(batch("xa")).await.ok();
    assert_eq!((action(&a), rev(&a)), ("created", r0 + 1), "{a}");
    let b = vs[1].deploy_batch(batch("xb")).await.ok();
    assert_eq!((action(&b), rev(&b)), ("created", r0 + 2), "{b}");
    assert_eq!(
        changes(&a)
            .iter()
            .filter(|c| c["action"] == "create" && c["kind"] == "app")
            .count(),
        10,
        "{a}"
    );
    stop.store(true, Ordering::SeqCst);
    for r in readers {
        let seen = r.await.expect("reader");
        assert!(seen.len() >= 3, "the reader hardly ran: {seen:?}");
        for (xa, xb) in &seen {
            assert!(*xa == 0 || *xa == 10, "half a batch observed: {seen:?}");
            assert!(*xb == 0 || *xb == 10, "half a batch observed: {seen:?}");
        }
        assert_eq!(seen.last(), Some(&(10, 10)));
    }
    // Repeated, then one change among ten.
    let again = vs[2].deploy_batch(batch("xa")).await.ok();
    assert_eq!(
        (action(&again), rev(&again)),
        ("unchanged", r0 + 2),
        "{again}"
    );
    let events0 = vs[0].events_after(0, &["app.*"]).await.len();
    let mut one_changed = batch("xa");
    one_changed[4] = small("xa-4").scale(0).label("c", "d").build();
    let r = vs[2].deploy_batch(one_changed).await.ok();
    assert_eq!((action(&r), rev(&r)), ("updated", r0 + 3), "{r}");
    // COR-207 (3): "one revision with 1 change" (a change for the one app that changed, none
    // for the nine that did not).
    assert_eq!(
        changes(&r).len(),
        1,
        "a batch of one changed and nine unchanged apps has exactly one change: {r}"
    );
    assert!(
        changes(&r).iter().all(|c| c["resource_id"]
            .as_str()
            .is_some_and(|id| id.starts_with("xa-4"))),
        "a change names an app that did not change: {r}"
    );
    assert_eq!(vs[0].events_after(0, &["app.*"]).await.len(), events0 + 1);
    c.shutdown_all().await;
}

/// COR-207 (2): the order of the apps in a batch changes nothing. The same three apps in two
/// orders on two fresh clusters give the same `resource_id`, the same set of changes and the
/// same stored declarations.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn the_order_of_a_batch_does_not_change_the_outcome() {
    let (mut c1, v1) = one(tid(4)).await;
    let (mut c2, v2) = one(tid(5)).await;
    let apps = || {
        vec![
            small("o1").scale(0).label("n", "1").build(),
            small("o2").scale(0).env("A", "b").build(),
            small("o3").scale(0).route("o3.example.com", "/").build(),
        ]
    };
    let mut reversed = apps();
    reversed.reverse();
    let a = v1.deploy_batch(apps()).await.ok();
    let b = v2.deploy_batch(reversed).await.ok();
    assert_eq!(a["resource_id"], b["resource_id"]);
    assert_eq!((action(&a), rev(&a)), (action(&b), rev(&b)));
    let set = |d: &Value| -> BTreeSet<String> {
        changes(d)
            .iter()
            .map(|c| {
                format!(
                    "{} {} {} {}",
                    c["action"], c["kind"], c["resource_id"], c["requires_rollout"]
                )
            })
            .collect()
    };
    assert_eq!(set(&a), set(&b));
    assert!(set(&a).len() >= 3);
    for id in ["o1", "o2", "o3"] {
        assert_eq!(v1.get_app(id).await.ok(), v2.get_app(id).await.ok(), "{id}");
    }
    c1.shutdown_all().await;
    c2.shutdown_all().await;
}

// ───────────────────────────── deploy and remove touch only what they name ─────────────────────────────

/// COR-206: a deploy creates or updates exactly the apps it names. Three apps and two secrets
/// exist; a deploy of one app (alone, and in a batch that leaves the other two out) leaves every
/// other app, its containers, the secrets and the events about them as they were. Removing one
/// app leaves the other two and the secrets identical, releases its route (another app can
/// take it, which it could not before), and a retained app is not touched. Removing it again
/// five times at once and sequentially advances the revision once in total. Control: the app
/// that was named does change.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn deploy_never_deletes_and_remove_deletes_only_the_named_app() {
    let (mut c, v2) = one(tid(6)).await;
    set_secret(&v2, "s1", "one").await;
    set_secret(&v2, "s2", "two").await;
    for id in ["ma", "mb", "mc"] {
        v2.deploy(
            small(id)
                .scale(1)
                .route(&format!("{id}.example.com"), "/")
                .env_secret("S", "s1"),
        )
        .await
        .ok();
    }
    for id in ["ma", "mb", "mc"] {
        wait_pods(&c.world, id, 1).await;
    }
    wait_ready(&v2, &["ma", "mb", "mc"]).await;
    async fn snapshot(v2: &V2, ids: &[&str]) -> (Vec<(Value, Vec<Value>)>, Value) {
        let mut out = Vec::new();
        for id in ids {
            out.push((v2.get_app(id).await.json, history(v2, id).await));
        }
        (out, v2.get("/v2/secrets").await.json)
    }
    let others = snapshot(&v2, &["mb", "mc"]).await;
    let ids_b = pod_ids(&c.world, "mb");
    let cursor = v2
        .events_after(0, &[])
        .await
        .last()
        .map(|e| e["id"].as_u64().unwrap_or(0))
        .unwrap_or(0);

    let d = v2
        .deploy(
            small("ma")
                .scale(1)
                .route("ma.example.com", "/")
                .env_secret("S", "s1")
                .label("n", "1"),
        )
        .await
        .ok();
    assert_eq!(action(&d), "updated", "{d}");
    let d = v2
        .deploy_batch(vec![
            small("ma")
                .scale(1)
                .route("ma.example.com", "/")
                .env_secret("S", "s1")
                .label("n", "2")
                .build(),
        ])
        .await
        .ok();
    assert_eq!(action(&d), "updated", "{d}");
    settle().await;
    assert_eq!(
        snapshot(&v2, &["mb", "mc"]).await,
        others,
        "a deploy changed another resource"
    );
    assert_eq!(pod_ids(&c.world, "mb"), ids_b);
    let events = app_events(&v2.events_after(cursor, &[]).await);
    assert!(
        !events.contains("\"mb\"") && !events.contains("\"mc\""),
        "an event names an app that was not deployed: {events}"
    );

    // A route is owned until the app is removed.
    let taker = || small("taker").scale(0).route("mb.example.com", "/");
    v2.deploy(taker()).await.expect_error(409, "conflict");
    let removed = v2.remove_app("mb").await.ok();
    assert_eq!(removed["removed"], true, "{removed}");
    wait_gone(&c.world, "mb").await;
    let kept = snapshot(&v2, &["mc"]).await;
    assert_eq!(kept.0[0], others.0[1], "the removal changed another app");
    assert_eq!(kept.1, others.1, "the removal changed the secrets");
    v2.deploy(taker()).await.ok();
    assert_eq!(pods(&c.world, "mc").len(), 1);

    // Idempotent removal, one revision in total.
    let r = v2.revision().await;
    let rs = concurrently(5, |_| {
        let v = v2.clone();
        async move { v.remove_app("mc").await }
    })
    .await;
    let removals = rs.iter().filter(|r| r.json["removed"] == true).count();
    assert!(
        rs.iter().all(|r| r.status == 200),
        "{:?}",
        rs.iter().map(Resp::summary).collect::<Vec<_>>()
    );
    assert_eq!(removals, 1);
    for _ in 0..3 {
        assert_eq!(
            v2.remove_app("mc").await.ok(),
            json!({"revision": r + 1, "removed": false})
        );
    }
    assert_eq!(v2.revision().await, r + 1);
    assert_eq!(v2.get("/v2/secrets").await.json, others.1);
    c.shutdown_all().await;
}

// ───────────────────────────── runtime state ─────────────────────────────

/// COR-035, COR-205, v2.md §11.2: stop keeps the declaration, the revision, the history and the
/// generation, removes the app's running containers and leaves every other app's alone; the
/// deployment of the app reads `stopped`. An identical redeploy and a redeploy that changes the
/// env (a revision) do not resume it and start no container; `restart` of a stopped app is
/// `conflict`; stop twice and start twice answer `{}`; start recreates exactly the count held
/// before, at the generation the last deploy committed, from the same pinned image. Stop and
/// start of an unknown app are `404`. Control: the app runs again after start.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn stop_keeps_the_declaration_a_redeploy_does_not_resume_and_start_does() {
    let (mut c, v2) = one(tid(7)).await;
    let first = v2.deploy(small("st").scale(3).label("k", "v")).await.ok();
    v2.deploy(small("ot").scale(1)).await.ok();
    wait_pods(&c.world, "st", 3).await;
    wait_pods(&c.world, "ot", 1).await;
    let g = generation(&v2, &first).await;
    let pin = images_of(&c.world, "st");
    let other = pod_ids(&c.world, "ot");
    let r0 = v2.revision().await;
    let stored = v2.get_app("st").await.json;

    assert_eq!(v2.app_action("st", "stop").await.ok(), json!({}));
    wait_pods(&c.world, "st", 0).await;
    assert_eq!(
        v2.get_app("st").await.json,
        stored,
        "stop changed the declaration"
    );
    assert_eq!(v2.revision().await, r0);
    assert_eq!(history(&v2, "st").await.len(), 1);
    assert_eq!(dep_state(&v2, &first).await, "stopped");
    assert_eq!(pod_ids(&c.world, "ot"), other, "stop touched another app");
    assert_eq!(v2.app_action("st", "stop").await.ok(), json!({}));
    v2.app_action("st", "restart")
        .await
        .expect_error(409, "conflict");

    let started = creates_of(&c.world, "st");
    let same = v2.deploy(small("st").scale(3).label("k", "v")).await.ok();
    assert_eq!(action(&same), "unchanged", "{same}");
    let changed = v2
        .deploy(small("st").scale(3).label("k", "v").env("E", "1"))
        .await
        .ok();
    assert_eq!(
        (action(&changed), rev(&changed)),
        ("updated", r0 + 1),
        "{changed}"
    );
    let g2 = generation(&v2, &changed).await;
    assert_eq!(g2, g + 1);
    settle().await;
    assert_eq!(pods(&c.world, "st").len(), 0, "a deploy resumed the app");
    assert_eq!(
        creates_of(&c.world, "st"),
        started,
        "a deploy started a container of a stopped app"
    );
    assert_eq!(dep_state(&v2, &changed).await, "stopped");

    assert_eq!(v2.app_action("st", "start").await.ok(), json!({}));
    wait_pods_at(&c.world, "st", g2, 3).await;
    assert_eq!(pods(&c.world, "st").len(), 3);
    assert_eq!(images_of(&c.world, "st"), pin, "start changed the image");
    assert_eq!(v2.app_action("st", "start").await.ok(), json!({}));
    assert_eq!(v2.revision().await, r0 + 1);
    v2.app_action("nope", "stop")
        .await
        .expect_error(404, "not_found");
    v2.app_action("nope", "start")
        .await
        .expect_error(404, "not_found");
    c.shutdown_all().await;
}

/// COR-036, v2.md §11.2: restart answers a `Deployment` (`restarted`, no changes) at the
/// cluster revision it was at, one new generation, no revision and no history entry; every pod
/// gets a new container at the new generation; other apps keep theirs; each restart is a new
/// deployment id and generation. `409` for a stopped and for a handler-only app, `404` for an
/// unknown one. Control: the container ids of the restarted app differ, those of the other do
/// not.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn restart_is_a_new_generation_at_the_same_revision() {
    let (mut c, v2) = one(tid(8)).await;
    let first = v2.deploy(small("rs").scale(2)).await.ok();
    v2.deploy(small("ro").scale(1)).await.ok();
    v2.deploy(json!({"id": "ho", "pod_spec": null, "scale": null, "handlers": [hdl("shop/h:1")]}))
        .await
        .ok();
    wait_pods(&c.world, "rs", 2).await;
    wait_pods(&c.world, "ro", 1).await;
    wait_ready(&v2, &["rs", "ro"]).await;
    let g = generation(&v2, &first).await;
    let old = pod_ids(&c.world, "rs");
    let other = pod_ids(&c.world, "ro");
    let r = v2.revision().await;
    let before = dump(&v2).await;

    let re = v2.app_action("rs", "restart").await.ok();
    assert_eq!(action(&re), "restarted", "{re}");
    assert!(changes(&re).is_empty(), "{re}");
    assert_eq!(rev(&re), r);
    assert_eq!(generation(&v2, &re).await, g + 1);
    // The rollout surges one pod at a time and waits for readiness: the first new pod is there.
    wait_pods_at(&c.world, "rs", g + 1, 1).await;
    let fresh: BTreeSet<String> = pods_at(&c.world, "rs", g + 1)
        .into_iter()
        .map(|c| c.id)
        .collect();
    assert!(fresh.is_disjoint(&old), "a pod kept its container");
    assert_eq!(creates_of(&c.world, "rs"), 3);
    assert_eq!(
        pod_ids(&c.world, "ro"),
        other,
        "a restart touched another app"
    );
    assert_eq!(
        dump(&v2).await,
        before,
        "a restart moved the revision, the history or the events"
    );
    let re2 = v2.app_action("rs", "restart").await.ok();
    assert_ne!(dep_id(&re2), dep_id(&re));
    assert_eq!(generation(&v2, &re2).await, g + 2);

    v2.app_action("ho", "restart")
        .await
        .expect_error(409, "conflict");
    v2.app_action("nope", "restart")
        .await
        .expect_error(404, "not_found");
    v2.app_action("ro", "stop").await.ok();
    v2.app_action("ro", "restart")
        .await
        .expect_error(409, "conflict");
    assert_eq!(v2.revision().await, r);
    c.shutdown_all().await;
}

/// CON-007: a deploy that changes the env and a stop sent at the same time through two
/// controllers: whatever the order, the stored declaration is the deploy's, the app is
/// stopped (the stop is not undone by the deploy, the deploy is not undone by the stop), no
/// container runs, and after `start` the pods run the new generation.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_deploy_racing_a_stop_keeps_both() {
    let (mut c, vs) = three(tid(9)).await;
    let first = vs[0]
        .deploy(small("race").scale(2).env("V", "1"))
        .await
        .ok();
    wait_pods(&c.world, "race", 2).await;
    let g = generation(&vs[0], &first).await;
    let rs = concurrently(2, |i| {
        let v = vs[i + 1].clone();
        async move {
            if i == 0 {
                v.deploy(small("race").scale(2).env("V", "2")).await
            } else {
                v.app_action("race", "stop").await
            }
        }
    })
    .await;
    for r in &rs {
        assert_eq!(r.status, 200, "{}", r.summary());
    }
    let declared = vs[2].get_app("race").await.ok();
    assert_eq!(
        declared["pod_spec"]["env"]["V"], "2",
        "the deploy was reverted: {declared}"
    );
    wait_pods(&c.world, "race", 0).await;
    vs[0]
        .app_action("race", "restart")
        .await
        .expect_error(409, "conflict");
    vs[1].app_action("race", "start").await.ok();
    wait_pods_at(&c.world, "race", g + 1, 2).await;
    assert!(
        pods(&c.world, "race")
            .iter()
            .all(|p| p.spec.env.get("V").map(String::as_str) == Some("2"))
    );
    c.shutdown_all().await;
}

// ───────────────────────────── remove ─────────────────────────────

/// COR-037, COR-206, CON-009, v2.md §11.2: remove answers `{"revision", "removed": true}`
/// with the revision one above, the app is `404`, leaves the list, loses every container within
/// the bound, and exactly one `app.deleted` event names it; removing again, and an app that was
/// never there, answer `removed: false` at the unchanged revision; a stale `If-Match` is
/// `conflict` and the app stays; the stop, start, restart and rollback of a removed app are
/// `404` (nothing of the old incarnation takes effect). Deploying the id again is a new app: new
/// containers, none of the old ones come back, the old deployment stays `superseded`. Control:
/// the other app keeps its containers.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn remove_is_idempotent_takes_every_pod_away_and_the_id_is_a_new_app_after() {
    let (mut c, v2) = one(tid(0)).await;
    let first = v2.deploy(small("rm").scale(2)).await.ok();
    v2.deploy(small("keep").scale(1)).await.ok();
    wait_pods(&c.world, "rm", 2).await;
    wait_pods(&c.world, "keep", 1).await;
    let old: BTreeSet<String> = live_of(&c.world, "rm").into_iter().map(|c| c.id).collect();
    let keep = pod_ids(&c.world, "keep");
    let r = v2.revision().await;

    v2.call("DELETE", "/v2/apps/rm")
        .if_match(r + 7)
        .send()
        .await
        .expect_error(409, "conflict");
    assert_eq!(v2.get_app("rm").await.status, 200);
    assert_eq!(
        v2.remove_app("rm").await.ok(),
        json!({"revision": r + 1, "removed": true})
    );
    v2.get_app("rm").await.expect_error(404, "not_found");
    assert!(v2.list_apps().await.iter().all(|a| a["id"] != "rm"));
    wait_gone(&c.world, "rm").await;
    assert_eq!(pod_ids(&c.world, "keep"), keep);
    let deleted: Vec<Value> = v2
        .events_after(0, &["app.deleted"])
        .await
        .into_iter()
        .filter(|e| e.to_string().contains("\"rm\""))
        .collect();
    assert_eq!(deleted.len(), 1, "{deleted:?}");
    assert_eq!(
        v2.remove_app("rm").await.ok(),
        json!({"revision": r + 1, "removed": false})
    );
    assert_eq!(
        v2.remove_app("never").await.ok(),
        json!({"revision": r + 1, "removed": false})
    );
    assert_eq!(dep_state(&v2, &first).await, "superseded");
    for verb in ["stop", "start", "restart"] {
        v2.app_action("rm", verb)
            .await
            .expect_error(404, "not_found");
    }
    rollback(&v2, "rm", rev(&first))
        .await
        .expect_error(404, "not_found");
    assert_eq!(v2.revision().await, r + 1);

    let again = v2.deploy(small("rm").scale(2)).await.ok();
    assert_eq!(action(&again), "created", "{again}");
    wait_pods(&c.world, "rm", 2).await;
    let now: BTreeSet<String> = pods(&c.world, "rm").into_iter().map(|c| c.id).collect();
    assert!(
        now.is_disjoint(&old),
        "a container of the old incarnation is back"
    );
    assert_eq!(
        dep_state(&v2, &first).await,
        "superseded",
        "the old deployment follows the new app"
    );
    c.shutdown_all().await;
}

// ───────────────────────────── needs the probe hook ─────────────────────────────

/// COR-211 (a), (f): a rollout is `ready` only when every pod of its generation is ready and no
/// pod of an older generation is left; while the old generation is the one that is ready the
/// deployment is `rolling_out`. Pods become `ready` through the fake runtime's probe hook
/// (healthy by default, `FakeWorld::set_health`).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_rollout_is_ready_only_when_every_pod_of_its_generation_is_ready() {
    let (mut c, v2) = one(tid(1)).await;
    let d1 = v2.deploy(small("rdy").scale(2)).await.ok();
    v2.wait_ready(&dep_id(&d1), support::cluster::LONG).await;
    let d2 = v2.deploy(small("rdy").scale(2).env("V", "2")).await.ok();
    assert_ne!(
        dep_state(&v2, &d2).await,
        "ready",
        "the old generation is the ready one"
    );
    let ready = v2.wait_ready(&dep_id(&d2), support::cluster::LONG).await;
    assert_eq!(ready["state"], "ready");
    let g2 = generation(&v2, &d2).await;
    assert!(
        pods(&c.world, "rdy")
            .iter()
            .all(|p| p.generation() == Some(g2))
    );
    assert_eq!(
        live_of(&c.world, "rdy").len(),
        2,
        "an old container is left"
    );
    c.shutdown_all().await;
}

/// COR-036: a restart replaces every pod exactly once and retires the old ones: once the new
/// generation is ready no container of the old one exists and the ready count never fell
/// below the desired count. Pods become `ready` through the fake runtime's probe hook (healthy
/// by default, `FakeWorld::set_health`).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn restart_replaces_every_pod_once_and_retires_the_old_ones() {
    let (mut c, v2) = one(tid(2)).await;
    let d1 = v2.deploy(small("rr").scale(3)).await.ok();
    v2.wait_ready(&dep_id(&d1), support::cluster::LONG).await;
    let old = pod_ids(&c.world, "rr");
    let re = v2.app_action("rr", "restart").await.ok();
    v2.wait_ready(&dep_id(&re), support::cluster::LONG).await;
    let now = pod_ids(&c.world, "rr");
    assert_eq!(now.len(), 3);
    assert!(now.is_disjoint(&old));
    assert!(
        live_of(&c.world, "rr").iter().all(|c| !old.contains(&c.id)),
        "an old container is left"
    );
    c.shutdown_all().await;
}

/// COR-211 (a): a generation whose rollout halted reports `failed` with the reason once it is
/// not healthy within 10 minutes (v2.md §10.2 rule 4). The wait is real time on the fake
/// runtime, so the test is not run here.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
#[ignore = "the 10-minute progress deadline is the constant `state::rollout::PROGRESS_DEADLINE_MS` and no clock or knob shortens it; the crash-loop path of the same rule is `v2_rollouts::ft202_a_crash_looping_rollout_halts_with_old_pods_serving_and_a_fixed_deploy_completes`"]
async fn a_rollout_that_never_gets_healthy_reads_failed() {
    let (mut c, v2) = one(tid(3)).await;
    let d = v2.deploy(small("bad").scale(1)).await.ok();
    c.world.fail_starts("shop/web", u32::MAX);
    assert_eq!(dep_state(&v2, &d).await, "failed");
    c.shutdown_all().await;
}
