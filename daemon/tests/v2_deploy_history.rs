//! App deploys, part 3: images, history and rollback, idempotent replay, durability.
//! `PUT /v2/apps/{id}`, `POST /v2/apps/{id}:rollback`, `GET /v2/apps/{id}/history`, `POST
//! /v2/images:resolve` and the `Idempotency-Key` of every write, through the public `/v2` API
//! on in-process clusters (docs/api/v2.md §6, §8, §10.3, §11; plans/1.1.0/cluster/deployments.md).
//! Part 1 is `v2_deploy_validation.rs` (refusals, "identical"), part 2 `v2_deploy.rs` (what a
//! committed deploy does).
//!
//! Rubric records covered here: COR-203 (a moving tag changes nothing until a refresh), COR-204
//! and EDGE-017 (rollback, missing revision), COR-029 and COR-031 (history is append-only),
//! COR-060 (`images:resolve`), COR-205 (rollback leaves runtime state), EDGE-203 (an image that
//! cannot be resolved commits nothing), IDM-201 (a rollback to the current content is a no-op),
//! IDM-202 (a lost response gives one effect), IDM-005 (a key reused for another request),
//! SEC-009 (keys never cross tokens), FT-201 and durability (declarations, pins, revisions and
//! the stopped flag survive; a leader change in a deploy leaves all or nothing).
//!
//! Not covered by these tests: the registry answers "not found" or "unauthorised" (`#[ignore]`
//! below; the fake registry has since learned both, see that stub); `set_down(machine, true)`
//! gives the registry-unreachable case (`unavailable`) that these tests use.
//!
//! Run: `~/nca110/bin/cg test --locked --features integration-faults,legacy-v1 --test v2_deploy_history`.

mod support;

use serde_json::{Value, json};
use std::collections::BTreeSet;
use std::time::Duration;
use support::cluster::LONG;
use support::fakes::{FakeWorld, Op};
use support::v2::*;
use support::v2_deploy::*;

fn images_at(world: &FakeWorld, app: &str, g: u64) -> BTreeSet<String> {
    pods_at(world, app, g)
        .into_iter()
        .map(|c| c.spec.image.0)
        .collect()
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
        if !matches!(r.status, 503 | 504) || start.elapsed() > LONG {
            return r;
        }
        tokio::time::sleep(Duration::from_millis(200)).await;
    }
}

/// Every item of `path` with an explicit page size.
async fn pages(v2: &V2, path: &str, limit: &str) -> (Vec<Value>, usize) {
    let mut out = Vec::new();
    let mut token: Option<String> = None;
    let mut n = 0;
    loop {
        let mut call = v2.call("GET", path).query("limit", limit);
        if let Some(t) = &token {
            call = call.query("page_token", t);
        }
        let page = call.send().await.ok();
        n += 1;
        out.extend(page["items"].as_array().cloned().unwrap_or_default());
        match page["next_page_token"].as_str() {
            Some(t) if !t.is_empty() && n < 1_000 => token = Some(t.to_string()),
            _ => return (out, n),
        }
    }
}

// ───────────────────────────── images ─────────────────────────────

/// COR-203, v2.md §8: the tag is resolved to a digest at the first deploy and pinned
/// (`Revision.resolved_images`, the container's image `repo@sha256:..`), for the pod spec and
/// the handlers. After the tag moved: three identical redeploys are `unchanged`; a label
/// change is a revision that keeps the pin and starts nothing; a `cpu` change, a restart and a
/// scale-up run the pinned digest; `refresh_images=true` re-resolves, commits one revision whose
/// diff names `resolved_images`, and rolls out to the new digest; a second refresh with the tag
/// where it now is is `unchanged`; an app whose tag did not move refreshes to `unchanged`.
/// Control: the refresh is the only step that changes the digest the pods run.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_tag_is_pinned_at_the_first_deploy_and_only_a_refresh_moves_it() {
    let (mut c, v2) = one(tid(0)).await;
    c.world.set_tag(WEB, &digest(1));
    let mut doc = small("pin")
        .scale(1)
        .set("handlers", json!([hdl("shop/h:1")]))
        .build();
    let first = v2.deploy(doc.clone()).await.ok();
    let (pin1, pin2) = (
        pinned("docker.io/shop/web", &digest(1)),
        pinned("docker.io/shop/web", &digest(2)),
    );
    let h = history(&v2, "pin").await;
    assert_eq!(h[0]["resolved_images"][WEB], json!(pin1), "{}", h[0]);
    assert!(
        h[0]["resolved_images"].get("docker.io/shop/h:1").is_some(),
        "the handler image is not pinned: {}",
        h[0]
    );
    let handler_pin = h[0]["resolved_images"]["docker.io/shop/h:1"].clone();
    let g = generation(&v2, &first).await;
    wait_pods_at(&c.world, "pin", g, 1).await;
    assert_eq!(
        images_at(&c.world, "pin", g),
        BTreeSet::from([pin1.clone()])
    );

    c.world.set_tag(WEB, &digest(2));
    for _ in 0..3 {
        let d = v2.deploy(doc.clone()).await.ok();
        assert_eq!(action(&d), "unchanged", "{d}");
        assert_eq!(rev(&d), rev(&first));
    }
    // Another field changes: the pin stays, nothing starts.
    doc["labels"] = json!({"a": "b"});
    let r = v2.deploy(doc.clone()).await.ok();
    assert_eq!(action(&r), "updated", "{r}");
    assert!(
        !diff_keys(&r)
            .iter()
            .any(|k| k.starts_with("resolved_images")),
        "{r}"
    );
    assert_eq!(
        history(&v2, "pin").await[0]["resolved_images"][WEB],
        json!(pin1)
    );
    settle().await;
    assert_eq!(creates_of(&c.world, "pin"), 1);
    // A rollout, a restart and a scale-up use the pin.
    doc["pod_spec"]["cpu"] = json!(0.06);
    let r = v2.deploy(doc.clone()).await.ok();
    let g1 = generation(&v2, &r).await;
    wait_pods_at(&c.world, "pin", g1, 1).await;
    assert_eq!(
        images_at(&c.world, "pin", g1),
        BTreeSet::from([pin1.clone()])
    );
    let re = v2.app_action("pin", "restart").await.ok();
    let g2 = generation(&v2, &re).await;
    wait_pods_at(&c.world, "pin", g2, 1).await;
    assert_eq!(
        images_at(&c.world, "pin", g2),
        BTreeSet::from([pin1.clone()]),
        "a restart re-resolved the tag"
    );
    doc["scale"] = json!(3);
    let r = v2.deploy(doc.clone()).await.ok();
    assert!(!rolls_out(&r), "{r}");
    wait_pods_at(&c.world, "pin", g2, 3).await;
    assert_eq!(
        images_at(&c.world, "pin", g2),
        BTreeSet::from([pin1.clone()]),
        "a scale-up re-resolved the tag"
    );

    // An app deployed now pins the tag where it is now; an unmoved tag refreshes to unchanged.
    let other = v2.deploy(small("pin2").scale(0)).await.ok();
    assert_eq!(
        history(&v2, "pin2").await[0]["resolved_images"][WEB],
        json!(pin2)
    );
    let same = deploy_refresh(&v2, small("pin2").scale(0)).await.ok();
    assert_eq!(action(&same), "unchanged", "{same}");
    assert_eq!(rev(&same), rev(&other));

    // The refresh.
    let before = v2.revision().await;
    let moved = deploy_refresh(&v2, doc.clone()).await.ok();
    assert_eq!(action(&moved), "updated", "{moved}");
    assert_eq!(rev(&moved), before + 1);
    assert!(rolls_out(&moved), "{moved}");
    assert!(
        diff_keys(&moved).contains(&format!("resolved_images[\"{WEB}\"]")),
        "the diff does not name the digest: {moved}"
    );
    let h = history(&v2, "pin").await;
    assert_eq!(h[0]["resolved_images"][WEB], json!(pin2));
    assert_eq!(
        h[0]["resolved_images"]["docker.io/shop/h:1"], handler_pin,
        "the handler image moved"
    );
    let g3 = generation(&v2, &moved).await;
    assert_eq!(g3, g2 + 1);
    wait_pods_at(&c.world, "pin", g3, 1).await;
    assert_eq!(
        images_at(&c.world, "pin", g3),
        BTreeSet::from([pin2.clone()])
    );
    let again = deploy_refresh(&v2, doc.clone()).await.ok();
    assert_eq!(action(&again), "unchanged", "{again}");
    assert_eq!(v2.revision().await, before + 1);
    c.shutdown_all().await;
}

/// EDGE-203 (registry unreachable), v2.md §8: an image that cannot be resolved fails the whole
/// call with `unavailable` naming the image and commits nothing (state dump, containers
/// identical). Batches of five apps with the offender first, in the middle and last (the
/// others are pinned by digest and need no registry) commit none of their apps. With the cause
/// fixed the same three batches commit, one revision each.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn an_image_that_cannot_be_resolved_fails_the_whole_call() {
    let (mut c, v2) = one(tid(1)).await;
    v2.deploy(cold("base")).await.ok();
    let before = dump(&v2).await;
    let started = creates(&c.world);
    let by_digest = |id: &str| {
        small(id)
            .scale(0)
            .image(&format!("shop/web@{}", digest(3)))
            .build()
    };
    let batch = |p: &str, at: usize| -> Vec<Value> {
        (0..5)
            .map(|i| {
                let id = format!("{p}{i}");
                if i == at {
                    small(&id).scale(0).image("shop/unreachable:1").build()
                } else {
                    by_digest(&id)
                }
            })
            .collect()
    };
    c.world.set_down(0, true);
    let single = v2
        .deploy(small("one").scale(0).image("shop/unreachable:1"))
        .await;
    let e = single.expect_error(503, "unavailable");
    assert!(
        e.message.contains("shop/unreachable"),
        "{}",
        single.summary()
    );
    for (p, at) in [("f", 0), ("m", 2), ("l", 4)] {
        v2.deploy_batch(batch(p, at))
            .await
            .expect_error(503, "unavailable");
    }
    c.world.set_down(0, false);
    assert_eq!(
        dump(&v2).await,
        before,
        "a refused deploy changed the state"
    );
    assert_eq!(creates(&c.world), started);
    // The same calls with the cause fixed commit.
    for (n, (p, _)) in [("f", 0), ("m", 2), ("l", 4)].into_iter().enumerate() {
        let ok = v2.deploy_batch(batch(p, 99)).await.ok();
        assert_eq!(action(&ok), "created", "{ok}");
        assert_eq!(rev(&ok), before.revision + 1 + n as u64);
    }
    assert_eq!(
        action(
            &v2.deploy(small("one").scale(0).image("shop/unreachable:1"))
                .await
                .ok()
        ),
        "created"
    );
    c.shutdown_all().await;
}

/// COR-203 (6), v2.md §8: a reference that already carries `@sha256:` is used as given and
/// needs no registry: with the registry down the deploy commits, and the pin is the reference.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_digest_reference_is_used_as_given_without_the_registry() {
    let (mut c, v2) = one(tid(2)).await;
    c.world.set_down(0, true);
    let image = format!("shop/web@{}", digest(7));
    let r = v2.deploy(small("dg").scale(0).image(&image)).await;
    c.world.set_down(0, false);
    let r = r.ok();
    assert_eq!(action(&r), "created", "{r}");
    let h = history(&v2, "dg").await;
    let pins = h[0]["resolved_images"]
        .as_object()
        .expect("resolved_images")
        .clone();
    assert_eq!(pins.len(), 1, "{pins:?}");
    let pin = pins.values().next().and_then(Value::as_str).expect("pin");
    assert_eq!(pin, format!("docker.io/shop/web@{}", digest(7)));
    c.shutdown_all().await;
}

/// COR-060, v2.md §11.3: `images:resolve` answers the digest-pinned reference and the sorted
/// architectures the registry serves for the tag now, follows a moved tag, returns a digest
/// reference as it is, writes nothing and pulls nothing (dump and runtime calls identical),
/// answers `invalid` for an image that is no reference (or no `image`, or an unknown field) and
/// `unavailable` while the registry is unreachable. Control: the answer changes with the tag.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn images_resolve_reports_the_current_digest_and_writes_nothing() {
    let (mut c, v2) = one(tid(3)).await;
    v2.deploy(cold("any")).await.ok();
    let before = dump(&v2).await;
    let calls0 = c.world.calls().len();
    c.world.set_tag(WEB, &digest(1));
    c.world.set_platforms(WEB, &["arm64", "amd64"]);
    let resolve = |image: &str| {
        let v2 = v2.clone();
        let image = image.to_string();
        async move {
            v2.post("/v2/images:resolve", json!({ "image": image }))
                .await
        }
    };
    let r = resolve("shop/web:1").await.ok();
    assert_eq!(
        r["image"],
        json!(pinned("docker.io/shop/web", &digest(1))),
        "{r}"
    );
    assert_eq!(r["architectures"], json!(["amd64", "arm64"]), "{r}");
    c.world.set_tag(WEB, &digest(2));
    let r = resolve("shop/web:1").await.ok();
    assert_eq!(
        r["image"],
        json!(pinned("docker.io/shop/web", &digest(2))),
        "the tag moved: {r}"
    );
    let by_digest = format!("shop/web@{}", digest(5));
    let r = resolve(&by_digest).await.ok();
    assert_eq!(
        r["image"],
        json!(format!("docker.io/shop/web@{}", digest(5))),
        "{r}"
    );
    assert_eq!(dump(&v2).await, before, "resolve wrote state");
    assert!(
        c.world.calls()[calls0..]
            .iter()
            .all(|c| !matches!(c.op, Op::Pull(_) | Op::Create)),
        "resolve pulled or created something"
    );
    for bad in ["", "a b"] {
        let r = resolve(bad).await;
        let e = r.expect_error(400, "invalid");
        assert_eq!(e.path.as_deref(), Some("image"), "{bad:?}: {}", r.summary());
    }
    v2.post("/v2/images:resolve", json!({}))
        .await
        .expect_error(400, "invalid");
    v2.post("/v2/images:resolve", json!({"image": "shop/web:1", "x": 1}))
        .await
        .expect_error(400, "invalid");
    c.world.set_down(0, true);
    resolve("shop/web:1").await.expect_error(503, "unavailable");
    c.world.set_down(0, false);
    c.shutdown_all().await;
}

/// COR-060, v2.md §7.1 and §11.3 ("failures as §8"): `images:resolve` refuses
/// what a deploy refuses: an image whose repository has an upper-case letter is `invalid` at
/// `image`, as it is at `pod_spec.image` in a deploy (the table of `v2_deploy_validation.rs`).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn images_resolve_refuses_an_image_a_deploy_refuses() {
    let (mut c, v2) = one(tid(3)).await;
    let r = v2
        .post("/v2/images:resolve", json!({"image": "UPPER/case:1"}))
        .await;
    let e = r.expect_error(400, "invalid");
    assert_eq!(e.path.as_deref(), Some("image"), "{}", r.summary());
    c.shutdown_all().await;
}

/// EDGE-203 (tag or repository does not exist), COR-061 (login missing or refused). Since this
/// stub was written the fake registry answers "not found" for the tags a test names
/// (`FakeWorld::set_image_missing`; the case is
/// `v2_runtime.rs::edge203_a_tag_that_does_not_exist_commits_nothing_at_each_position_of_a_batch`)
/// and "forbidden" for a private registry without its login (`FakeWorld::require_login`; the
/// tests of `v2_error_paths.rs`). The stub itself is not filled in here.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
#[ignore = "needs a fake registry that answers not found and unauthorised"]
async fn an_image_that_does_not_exist_or_is_refused_fails_the_whole_call() {
    todo!("FakeWorld has no not-found or unauthorised answer for inspect_image");
}

// ───────────────────────────── history and rollback ─────────────────────────────

/// COR-204, v2.md §10.3: rollback commits the old spec with its old digests as a new revision
/// (the cluster revision + 1, one more history entry) even though the tag moved on; the
/// entries it did not write are byte-identical before and after; the pods of the new
/// generation, numbered one above every one before, run the old digest and the old env;
/// r1 -> r2 -> r1 returns each time exactly to that declaration at a higher generation; a
/// rollback to the current content is `unchanged` and adds nothing, and so is the identical
/// deploy after it (IDM-201); another app is untouched; a stopped app stays stopped and runs the
/// rolled-back declaration after `start` (COR-205). Refused, with nothing committed: a stale
/// `If-Match` (`conflict`), a revision of another app, a revision above the newest (`404`).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn rollback_commits_the_old_spec_and_digest_as_a_new_revision() {
    let (mut c, v2) = one(tid(4)).await;
    c.world.set_tag(WEB, &digest(1));
    let one_doc = || small("rb").scale(1).env("MODE", "one").build();
    let two_doc = || small("rb").scale(1).env("MODE", "two").build();
    let d1 = v2.deploy(one_doc()).await.ok();
    v2.deploy(small("bystander").scale(1)).await.ok();
    let r1 = rev(&d1);
    let g1 = generation(&v2, &d1).await;
    wait_pods_at(&c.world, "rb", g1, 1).await;
    let bystander = pod_ids(&c.world, "bystander");
    c.world.set_tag(WEB, &digest(2));
    let d2 = deploy_refresh(&v2, two_doc()).await.ok();
    let r2 = rev(&d2);
    let g2 = generation(&v2, &d2).await;
    assert_eq!(g2, g1 + 1);
    wait_pods_at(&c.world, "rb", g2, 1).await;
    let (pin1, pin2) = (
        pinned("docker.io/shop/web", &digest(1)),
        pinned("docker.io/shop/web", &digest(2)),
    );
    assert_eq!(
        images_at(&c.world, "rb", g2),
        BTreeSet::from([pin2.clone()])
    );
    let before = history(&v2, "rb").await;
    assert_eq!(before.len(), 2);
    let declared_one = before[1]["spec"].clone();

    let r = rollback(&v2, "rb", r1).await.ok();
    assert_eq!((action(&r), rev(&r)), ("updated", r2 + 1), "{r}");
    assert!(rolls_out(&r), "{r}");
    let g3 = generation(&v2, &r).await;
    assert!(g3 > g2, "the generation is not above every earlier one");
    let h = history(&v2, "rb").await;
    assert_eq!(h.len(), 3);
    assert_eq!(h[0]["id"], json!(r2 + 1));
    assert_eq!(
        h[0]["spec"], declared_one,
        "the new revision is not the old spec"
    );
    assert_eq!(
        h[0]["resolved_images"], before[1]["resolved_images"],
        "the old digests are not restored"
    );
    assert_eq!(h[0]["resolved_images"][WEB], json!(pin1));
    assert_eq!(h[1], before[0]);
    assert_eq!(h[2], before[1], "an old entry changed");
    assert_eq!(v2.get_app("rb").await.ok(), declared_one);
    wait_pods_at(&c.world, "rb", g3, 1).await;
    assert_eq!(
        images_at(&c.world, "rb", g3),
        BTreeSet::from([pin1.clone()]),
        "the tag, not the pin, was deployed"
    );
    assert!(
        pods_at(&c.world, "rb", g3)
            .iter()
            .all(|p| p.spec.env.get("MODE").map(String::as_str) == Some("one"))
    );
    assert_eq!(
        pod_ids(&c.world, "bystander"),
        bystander,
        "a rollback touched another app"
    );

    // r2, then r1 again: exactly each declaration, higher generations each time.
    let back2 = rollback(&v2, "rb", r2).await.ok();
    assert_eq!(
        v2.get_app("rb").await.ok()["pod_spec"]["env"]["MODE"],
        "two"
    );
    let g4 = generation(&v2, &back2).await;
    let back1 = rollback(&v2, "rb", r1).await.ok();
    let g5 = generation(&v2, &back1).await;
    assert!(g3 < g4 && g4 < g5, "{g3} {g4} {g5}");
    assert_eq!(v2.get_app("rb").await.ok(), declared_one);
    // No-ops: the content is the current one.
    let cur = v2.revision().await;
    let noop = rollback(&v2, "rb", r1).await.ok();
    assert_eq!((action(&noop), rev(&noop)), ("unchanged", cur), "{noop}");
    assert_eq!(generation(&v2, &noop).await, g5);
    let same = v2.deploy(one_doc()).await.ok();
    assert_eq!((action(&same), rev(&same)), ("unchanged", cur), "{same}");
    assert_eq!(history(&v2, "rb").await.len(), 5);

    // Refused: nothing is committed.
    v2.deploy(small("other").scale(0)).await.ok();
    let other_rev = history(&v2, "other").await[0]["id"].as_u64().expect("id");
    let state = dump(&v2).await;
    let started = creates(&c.world);
    v2.call("POST", "/v2/apps/rb:rollback")
        .if_match(cur)
        .json(json!({"revision": r1}))
        .send()
        .await
        .expect_error(409, "conflict");
    rollback(&v2, "rb", other_rev)
        .await
        .expect_error(404, "not_found");
    rollback(&v2, "rb", cur + 100)
        .await
        .expect_error(404, "not_found");
    rollback(&v2, "ghost", r1)
        .await
        .expect_error(404, "not_found");
    assert_eq!(
        dump(&v2).await,
        state,
        "a refused rollback changed the state"
    );
    assert_eq!(creates(&c.world), started);

    // Runtime state: a stopped app stays stopped through a rollback.
    v2.app_action("rb", "stop").await.ok();
    wait_pods(&c.world, "rb", 0).await;
    let to_two = rollback(&v2, "rb", r2).await.ok();
    assert_eq!(action(&to_two), "updated", "{to_two}");
    settle().await;
    assert_eq!(
        pods(&c.world, "rb").len(),
        0,
        "a rollback resumed a stopped app"
    );
    assert_eq!(dep_state(&v2, &to_two).await, "stopped");
    v2.app_action("rb", "start").await.ok();
    let g6 = generation(&v2, &to_two).await;
    wait_pods_at(&c.world, "rb", g6, 1).await;
    assert!(
        pods_at(&c.world, "rb", g6)
            .iter()
            .all(|p| p.spec.env.get("MODE").map(String::as_str) == Some("two"))
    );
    c.shutdown_all().await;
}

/// EDGE-017, v2.md §10.3: a rollback that names a revision above the newest, or revision 0, is
/// `404 not_found`; one that can never be a revision (negative, a string, a fraction, no
/// number) is `invalid`; the app must exist (`404`), the revision must belong to the app
/// (`404`). With and without a matching
/// `If-Match`. Nothing is committed: history length and order, the app, the events and the
/// containers are as they were. Control: the newest revision rolls back fine.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn rollback_to_a_missing_revision_commits_nothing() {
    let (mut c, v2) = one(tid(5)).await;
    for n in 1..=3 {
        v2.deploy(small("mr").scale(1).label("n", &n.to_string()))
            .await
            .ok();
    }
    v2.deploy(small("neighbour").scale(0)).await.ok();
    wait_pods(&c.world, "mr", 1).await;
    // `app.ready` follows the pod's readiness: let it land before the state is recorded.
    settle().await;
    let before = dump(&v2).await;
    let started = creates(&c.world);
    let newest = history(&v2, "mr").await[0]["id"].as_u64().expect("id");
    let neighbour = history(&v2, "neighbour").await[0]["id"]
        .as_u64()
        .expect("id");
    let r = before.revision;
    let path = "/v2/apps/mr:rollback";
    let mut seen = Vec::new();
    for with_match in [false, true] {
        for body in [
            json!({"revision": newest + 1}),
            json!({"revision": 999}),
            json!({"revision": neighbour}),
            json!({"revision": 0}),
            json!({"revision": -1}),
            json!({"revision": "x"}),
            json!({"revision": 1.5}),
            json!({}),
            json!({"revision": newest, "x": 1}),
        ] {
            let mut call = v2.call("POST", path).json(body.clone());
            if with_match {
                call = call.if_match(r);
            }
            let resp = call.send().await;
            let e = resp
                .error()
                .unwrap_or_else(|| panic!("{body}: not refused: {}", resp.summary()));
            seen.push((body.to_string(), resp.status, e.code));
        }
    }
    for (body, status, code) in &seen {
        let missing = body.contains(&format!("{}", newest + 1))
            || body.contains("999")
            || body.contains(&format!("{neighbour}"))
            || body.contains("\"revision\":0");
        if missing {
            assert_eq!((*status, code.as_str()), (404, "not_found"), "{body}");
        } else {
            assert_eq!((*status, code.as_str()), (400, "invalid"), "{body}");
        }
    }
    assert_eq!(
        dump(&v2).await,
        before,
        "a refused rollback changed the state"
    );
    assert_eq!(history(&v2, "mr").await.len(), 3);
    settle().await;
    assert_eq!(
        creates(&c.world),
        started,
        "a refused rollback restarted a pod"
    );
    // Control.
    let ok = rollback(&v2, "mr", newest).await.ok();
    assert_eq!(action(&ok), "unchanged", "{ok}");
    let ok = rollback(
        &v2,
        "mr",
        history(&v2, "mr").await[2]["id"].as_u64().expect("id"),
    )
    .await
    .ok();
    assert_eq!((action(&ok), rev(&ok)), ("updated", r + 1), "{ok}");
    c.shutdown_all().await;
}

/// COR-029, COR-031, v2.md §10.3: history lists the revisions newest first, one per committed
/// change of the app, with the id of the cluster revision of that commit, the declaration as
/// stored then, the resolved images and a `created_at` that never decreases; after every
/// operation of a sequence (deploy, label change, identical deploy, scale change, stop, start,
/// restart, rollback, identical rollback) the previous list is the tail of the new one; the
/// sequence adds exactly the entries of the commits (no entry for the identical deploy, stop,
/// start, restart or the rollback to the current content). Pages of one entry give the same list.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn history_is_newest_first_append_only_and_has_one_entry_per_commit() {
    let (mut c, v2) = one(tid(6)).await;
    let mut seen: Vec<Value> = Vec::new();
    let mut commits: Vec<(u64, Value)> = Vec::new();
    let mut ops: Vec<(&str, bool)> = Vec::new();
    macro_rules! op {
        ($label:expr, $commits:expr, $call:expr) => {{
            let resp: Value = $call.await;
            let h = history(&v2, "hs").await;
            if $commits {
                commits.push((rev(&resp), v2.get_app("hs").await.ok()));
            }
            assert_eq!(h.len(), commits.len(), "{}: {} entries", $label, h.len());
            assert!(
                h.ends_with(&seen),
                "{}: the previous history is not the tail",
                $label
            );
            seen = h;
            ops.push(($label, $commits));
        }};
    }
    op!("create", true, async {
        v2.deploy(small("hs").scale(1)).await.ok()
    });
    op!("label", true, async {
        v2.deploy(small("hs").scale(1).label("a", "b")).await.ok()
    });
    op!("identical", false, async {
        v2.deploy(small("hs").scale(1).label("a", "b")).await.ok()
    });
    op!("scale", true, async {
        v2.deploy(small("hs").scale(2).label("a", "b")).await.ok()
    });
    op!("stop", false, async {
        v2.app_action("hs", "stop").await.ok();
        json!({"revision": 0})
    });
    op!("start", false, async {
        v2.app_action("hs", "start").await.ok();
        json!({"revision": 0})
    });
    wait_pods(&c.world, "hs", 2).await;
    op!("restart", false, async {
        v2.app_action("hs", "restart").await.ok()
    });
    let first = seen.last().expect("first entry")["id"]
        .as_u64()
        .expect("id");
    op!("rollback", true, async {
        rollback(&v2, "hs", first).await.ok()
    });
    op!("identical rollback", false, async {
        rollback(&v2, "hs", first).await.ok()
    });
    assert_eq!(ops.iter().filter(|(_, c)| *c).count(), 4);

    // Contents: ids are the commits' revisions, specs the declarations stored then.
    let ids: Vec<u64> = seen.iter().map(|r| r["id"].as_u64().expect("id")).collect();
    let want: Vec<u64> = commits.iter().rev().map(|(r, _)| *r).collect();
    assert_eq!(ids, want);
    assert!(
        ids.windows(2).all(|w| w[0] > w[1]),
        "not strictly decreasing: {ids:?}"
    );
    for (entry, (_, spec)) in seen.iter().zip(commits.iter().rev()) {
        assert_eq!(&entry["spec"], spec, "{entry}");
        assert_eq!(
            (entry["kind"].as_str(), entry["resource_id"].as_str()),
            (Some("app"), Some("hs"))
        );
        assert!(entry["resolved_images"].is_object(), "{entry}");
    }
    let stamps: Vec<u64> = seen
        .iter()
        .map(|r| r["created_at"].as_u64().expect("created_at"))
        .collect();
    assert!(
        stamps.windows(2).all(|w| w[0] >= w[1]),
        "created_at went back: {stamps:?}"
    );
    let (paged, n) = pages(&v2, "/v2/apps/hs/history", "1").await;
    assert_eq!(paged, seen);
    assert_eq!(n, seen.len());
    c.shutdown_all().await;
}

/// DECISIONS 20, v2.md §10.3: after the app is removed its history answers `404` (the rubric
/// says a removed app's history is outside COR-031; v2.md says history is kept across removal
/// and re-creation: both are read as: not listed while the app is gone, listed again once the
/// id is deployed again). Rollback of a removed app is `404`. After the id is deployed again
/// the history lists the new revision first and the old ones behind it, and a revision of the
/// old incarnation can be rolled back to.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn history_after_remove_is_not_found_and_is_back_when_the_id_is_deployed_again() {
    let (mut c, v2) = one(tid(7)).await;
    let a = v2.deploy(small("hr").scale(0)).await.ok();
    let b = v2.deploy(small("hr").scale(0).label("v", "2")).await.ok();
    v2.remove_app("hr").await.ok();
    let gone = v2.get("/v2/apps/hr/history").await;
    gone.expect_error(404, "not_found");
    rollback(&v2, "hr", rev(&a))
        .await
        .expect_error(404, "not_found");
    let again = v2.deploy(small("hr").scale(0).label("v", "3")).await.ok();
    assert_eq!(action(&again), "created", "{again}");
    let ids: Vec<u64> = history(&v2, "hr")
        .await
        .iter()
        .map(|r| r["id"].as_u64().expect("id"))
        .collect();
    assert_eq!(
        ids,
        vec![rev(&again), rev(&b), rev(&a)],
        "history across removal and re-creation"
    );
    let back = rollback(&v2, "hr", rev(&a)).await.ok();
    assert_eq!(action(&back), "updated", "{back}");
    c.shutdown_all().await;
}

// ───────────────────────────── idempotent replay ─────────────────────────────

/// The writes of the replay tests: method, path, body. Each has its own key.
fn writes(first_rev: u64) -> Vec<(&'static str, &'static str, String, Option<Value>)> {
    vec![
        (
            "deploy create",
            "PUT",
            "/v2/apps/ia".into(),
            Some(small("ia").scale(1).build()),
        ),
        (
            "deploy update",
            "PUT",
            "/v2/apps/ia".into(),
            Some(small("ia").scale(1).label("a", "b").build()),
        ),
        (
            "batch",
            "POST",
            "/v2/apps:deploy".into(),
            Some(json!({"apps": [cold("ib"), cold("ic"), cold("id")]})),
        ),
        ("remove", "DELETE", "/v2/apps/ic".into(), None),
        (
            "rollback",
            "POST",
            "/v2/apps/ia:rollback".into(),
            Some(json!({"revision": first_rev})),
        ),
        (
            "restart",
            "POST",
            "/v2/apps/ia:restart".into(),
            Some(json!({})),
        ),
        ("stop", "POST", "/v2/apps/ia:stop".into(), Some(json!({}))),
    ]
}

/// IDM-202, v2.md §6.1: the same `Idempotency-Key` with the same request returns the original
/// status and body byte for byte and applies nothing again, for deploy (create and update),
/// batch, remove, rollback, restart and stop: after the replay the dump (revision, apps,
/// histories, events) and the containers ever created are what they were after the first call,
/// and a replayed restart answers the same deployment and generation. Control: a restart under
/// a new key is a new deployment and a new generation.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn the_same_key_replays_the_original_answer_and_applies_nothing_twice() {
    let (mut c, v2) = one(tid(8)).await;
    let mut first_rev = 0;
    for (n, (label, method, path, body)) in writes(0).into_iter().enumerate() {
        let (path, body) = if label == "rollback" {
            let b = json!({"revision": first_rev});
            (path, Some(b))
        } else {
            (path, body)
        };
        let key = format!("replay-key-{n}");
        let r1 = keyed(&v2, method, &path, body.clone(), &key).await;
        assert_eq!(r1.status, 200, "{label}: {}", r1.summary());
        if label == "deploy create" {
            first_rev = rev(&r1.json);
            wait_pods(&c.world, "ia", 1).await;
        }
        settle().await;
        let state = dump(&v2).await;
        let started = creates(&c.world);
        let r2 = keyed(&v2, method, &path, body, &key).await;
        assert_eq!(r2.status, r1.status, "{label}: {}", r2.summary());
        assert_eq!(
            r2.body, r1.body,
            "{label}: the replay is not byte-identical"
        );
        assert_eq!(
            dump(&v2).await,
            state,
            "{label}: the replay changed the state"
        );
        settle().await;
        assert_eq!(
            creates(&c.world),
            started,
            "{label}: the replay started a container"
        );
        if label == "restart" {
            // Control: a new key is a new restart.
            let g_first = generation(&v2, &r1.json).await;
            let again = v2.app_action("ia", "restart").await.ok();
            assert_ne!(again["id"], r1.json["id"]);
            assert_eq!(generation(&v2, &again).await, g_first + 1);
        }
        if label == "remove" {
            assert_eq!(
                r2.json,
                json!({"revision": v2.revision().await, "removed": true}),
                "the replay says what the first said"
            );
        }
    }
    c.shutdown_all().await;
}

/// IDM-202 (through any controller), v2.md §6.1 (receipts are in the replicated state): every
/// write is replayed through the two other controllers with the same key and answers the
/// original body; and again after the leader was stopped, through a controller that is up. The
/// state dump, taken from a controller that stays up, never changes between the first answer
/// and the last replay.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn replay_through_another_controller_and_after_a_leader_change() {
    let (mut c, vs) = three(tid(9)).await;
    let mut first_rev = 0;
    let mut sent = Vec::new();
    for (n, (label, method, path, body)) in writes(0).into_iter().enumerate() {
        let body = if label == "rollback" {
            Some(json!({"revision": first_rev}))
        } else {
            body
        };
        let key = format!("multi-key-{n}");
        let r1 = keyed(&vs[0], method, &path, body.clone(), &key).await;
        assert_eq!(r1.status, 200, "{label}: {}", r1.summary());
        if label == "deploy create" {
            first_rev = rev(&r1.json);
        }
        sent.push((label, method, path, body, key, r1));
    }
    // The runtime's own events (`app.ready`, `app.stopped`) of the last writes arrive a moment
    // after their answers: let them come before the state is taken, as the single-node test
    // does, or a late event reads as "the replay changed the state".
    settle().await;
    let state = dump(&vs[0]).await;
    for (label, method, path, body, key, r1) in &sent {
        for v in &vs[1..] {
            let r = keyed(v, method, path, body.clone(), key).await;
            assert_eq!(
                (r.status, &r.body),
                (r1.status, &r1.body),
                "{label}: {}",
                r.summary()
            );
        }
    }
    assert_eq!(
        dump(&vs[1]).await,
        state,
        "a replay through another controller changed the state"
    );

    let leader = c.leader().await;
    c.kill(leader).await;
    let up: Vec<&V2> = (0..3).filter(|i| *i != leader).map(|i| &vs[i]).collect();
    let _ = c.leader().await;
    for (label, method, path, body, key, r1) in &sent {
        for v in &up {
            let r = until_answered(|| keyed(v, method, path, body.clone(), key)).await;
            assert_eq!(
                (r.status, &r.body),
                (r1.status, &r1.body),
                "after the leader change, {label}: {}",
                r.summary()
            );
        }
    }
    until_answered(|| up[0].get("/v2/cluster/status"))
        .await
        .ok();
    assert_eq!(
        dump(up[1]).await,
        state,
        "a replay after the leader change changed the state"
    );
    c.shutdown_all().await;
}

/// IDM-005, SEC-009, v2.md §6.1: the same key with another request is `conflict` ("idempotency
/// key reused for a different request") and applies nothing: another body, another path (a
/// remove under the key of a deploy), another query (`refresh_images`), and the same request
/// from another token (keys never cross tokens: the other token's call is a conflict too, not a
/// replay of someone else's answer). Control: the same key and request again replays, and a
/// write without any key is accepted and not deduplicated (two identical removes give
/// `removed: true` then `false`).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn the_same_key_with_another_request_or_token_is_a_conflict() {
    let (mut c, v2) = one(tid(0)).await;
    let key = "key-reuse-1";
    let a = keyed(
        &v2,
        "PUT",
        "/v2/apps/kr",
        Some(small("kr").scale(0).build()),
        key,
    )
    .await;
    assert_eq!(a.status, 200, "{}", a.summary());
    let state = dump(&v2).await;
    let refused = [
        (
            "another body",
            keyed(
                &v2,
                "PUT",
                "/v2/apps/kr",
                Some(small("kr").scale(0).label("x", "y").build()),
                key,
            )
            .await,
        ),
        (
            "another path",
            keyed(&v2, "DELETE", "/v2/apps/kr", None, key).await,
        ),
        (
            "another query",
            v2.call("PUT", "/v2/apps/kr")
                .key(key)
                .query("refresh_images", "true")
                .json(small("kr").scale(0).build())
                .send()
                .await,
        ),
    ];
    for (label, r) in &refused {
        let e = r.expect_error(409, "conflict");
        assert!(
            e.message.to_lowercase().contains("idempotency"),
            "{label}: {}",
            r.summary()
        );
    }
    assert_eq!(dump(&v2).await, state, "a reused key applied something");
    let replay = keyed(
        &v2,
        "PUT",
        "/v2/apps/kr",
        Some(small("kr").scale(0).build()),
        key,
    )
    .await;
    assert_eq!((replay.status, &replay.body), (a.status, &a.body));

    // Another token.
    let other = v2.create_token("admin", None, None).await;
    let v2b = v2.with_bearer(Some(&other.value));
    let crossed = keyed(
        &v2b,
        "PUT",
        "/v2/apps/kr",
        Some(small("kr").scale(0).build()),
        key,
    )
    .await;
    crossed.expect_error(409, "conflict");
    assert_ne!(crossed.body, a.body);
    assert_eq!(dump(&v2).await, state);

    // No key: not deduplicated.
    let r1 = v2.call("DELETE", "/v2/apps/kr").no_key().send().await.ok();
    let r2 = v2.call("DELETE", "/v2/apps/kr").no_key().send().await.ok();
    assert_eq!(
        (r1["removed"].clone(), r2["removed"].clone()),
        (json!(true), json!(false))
    );
    c.shutdown_all().await;
}

// ───────────────────────────── durability ─────────────────────────────

/// Durability, COR-205, COR-203: declarations, pins, revisions and the stopped flag survive a
/// stop and start of every controller. Two apps, one stopped, one updated twice, the tag moved
/// after the first deploy; all three controllers are stopped and started; then every controller
/// answers the same dump as before (revision, apps, histories, events), the stopped app is
/// still stopped (no container, restart is `conflict`) until `start`, an identical deploy is
/// `unchanged` (the pin survived: the moved tag was not taken), a refresh takes the moved tag.
/// Control: the refresh changes what the identical deploy did not.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn declarations_pins_revisions_and_the_stopped_flag_survive_a_restart_of_every_controller() {
    let (mut c, vs) = three(tid(1)).await;
    c.world.set_tag(WEB, &digest(1));
    vs[0].deploy(small("da").scale(1)).await.ok();
    vs[0].deploy(small("db").scale(1)).await.ok();
    wait_pods(&c.world, "da", 1).await;
    wait_pods(&c.world, "db", 1).await;
    vs[0].app_action("db", "stop").await.ok();
    wait_pods(&c.world, "db", 0).await;
    vs[0]
        .deploy(small("da").scale(1).label("a", "1"))
        .await
        .ok();
    vs[0]
        .deploy(small("da").scale(1).label("a", "2"))
        .await
        .ok();
    c.world.set_tag(WEB, &digest(2));
    let before = dump(&vs[0]).await;
    let da_pods = pod_ids(&c.world, "da");
    let pin1 = pinned("docker.io/shop/web", &digest(1));
    assert_eq!(before.histories["da"].len(), 3);

    for i in 0..3 {
        c.kill(i).await;
    }
    for i in 0..3 {
        c.start(i).await;
    }
    let _ = c.leader().await;
    for v in &vs {
        until_answered(|| v.get("/v2/cluster/status")).await.ok();
        assert_eq!(
            dump(v).await,
            before,
            "a controller lost state in the restart"
        );
    }
    settle().await;
    assert_eq!(pod_ids(&c.world, "da"), da_pods);
    assert_eq!(
        pods(&c.world, "db").len(),
        0,
        "the stopped app runs after the restart"
    );
    vs[2]
        .app_action("db", "restart")
        .await
        .expect_error(409, "conflict");
    let same = vs[1]
        .deploy(small("da").scale(1).label("a", "2"))
        .await
        .ok();
    assert_eq!(
        action(&same),
        "unchanged",
        "the pin did not survive: {same}"
    );
    let h = history(&vs[0], "da").await;
    assert!(
        h.iter().all(|r| r["resolved_images"][WEB] == json!(pin1)),
        "{h:?}"
    );
    let refreshed = deploy_refresh(&vs[2], small("da").scale(1).label("a", "2"))
        .await
        .ok();
    assert_eq!(action(&refreshed), "updated", "{refreshed}");
    vs[0].app_action("db", "start").await.ok();
    wait_pods(&c.world, "db", 1).await;
    c.shutdown_all().await;
}

/// FT-201, v2.md §6.1: the leader is stopped while a batch of ten apps is being deployed
/// through a follower. Whatever the answer (a `200`, or an error such as `503`/`504`), the
/// cluster holds either all ten apps or none, one revision more or none, and a `200` means all
/// ten. The same call with the same key through a controller that is up then ends with all ten
/// apps, exactly one revision more than before and one history entry per app, whether the
/// first attempt had committed (replay) or not (applied once).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_leader_change_in_the_middle_of_a_deploy_leaves_the_whole_deploy_or_nothing() {
    let (mut c, vs) = three(tid(2)).await;
    vs[0].deploy(cold("anchor")).await.ok();
    let r0 = vs[0].revision().await;
    let leader = c.leader().await;
    let client = (leader + 1) % 3;
    let survivor = (leader + 2) % 3;
    let apps: Vec<Value> = (0..10).map(|i| cold(&format!("lt-{i}"))).collect();
    let body = json!({"apps": apps});
    let key = "leader-change-batch";
    let v = vs[client].clone();
    let b = body.clone();
    let attempt =
        tokio::spawn(async move { keyed(&v, "POST", "/v2/apps:deploy", Some(b), key).await });
    tokio::time::sleep(Duration::from_millis(15)).await;
    c.kill(leader).await;
    let first = attempt.await.expect("the request task");

    let count = |v: V2| async move {
        let r = until_answered(|| v.get("/v2/apps")).await;
        let ids: Vec<String> = r
            .items()
            .iter()
            .map(|a| a["id"].as_str().unwrap_or("").to_string())
            .collect();
        ids.iter().filter(|i| i.starts_with("lt-")).count()
    };
    let n = count(vs[survivor].clone()).await;
    assert!(
        n == 0 || n == 10,
        "half a deploy after the leader change: {n} of 10 apps"
    );
    if first.status == 200 {
        assert_eq!(
            n,
            10,
            "a 200 for a deploy that is not there: {}",
            first.summary()
        );
    }
    let retry = until_answered(|| {
        keyed(
            &vs[survivor],
            "POST",
            "/v2/apps:deploy",
            Some(body.clone()),
            key,
        )
    })
    .await;
    assert_eq!(retry.status, 200, "{}", retry.summary());
    if first.status == 200 {
        assert_eq!(
            retry.body, first.body,
            "the retry did not replay the answer"
        );
    }
    assert_eq!(count(vs[survivor].clone()).await, 10);
    let revision = until_answered(|| vs[survivor].get("/v2/cluster/status"))
        .await
        .ok()["revision"]
        .as_u64()
        .expect("revision");
    assert_eq!(
        revision,
        r0 + 1,
        "the deploy was applied {} times",
        revision - r0
    );
    for i in 0..10 {
        assert_eq!(history(&vs[survivor], &format!("lt-{i}")).await.len(), 1);
    }
    c.shutdown_all().await;
}
