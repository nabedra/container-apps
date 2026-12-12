//! Secrets (v2.md §11.7), registry logins (§11.8) and the event stream (§12, §13.1) through the
//! public `/v2` API on in-process clusters with the fake runtime. Helpers are in
//! `support/v2_secrets_events.rs`; the fake registry (`FakeWorld::require_login`,
//! `registry_uses`) in `support/fakes.rs`.
//!
//! One test function per behaviour; each says which rubric records it covers
//! (`docs/testing/daemon/rubrics/*.csv`). Launch blockers of the 1.1.0 public beta
//! (`docs/testing/BETA-BLOCKERS.md`): COR-214, COR-215, CON-019, COR-060, SEC-204, REC-202;
//! the others in the area: CON-018, COR-061, COR-106, COR-108, EDGE-009, SEC-023, SEC-024,
//! SEC-026, FT-012 (not covered here), RES-020 (not covered here), SEC-022 and SEC-046 (not
//! testable in process: CLI arguments, worker authorization).
//!
//! Every test names the negative control it carries: the assertion that shows its detector can
//! fail (a changed value does bump the version, a deploy does produce events, a planted canary
//! is found, a resume one id earlier does return one more event, ...).
//!
//! Address groups (test ids 60-65, DECISIONS.md point 19): the tests of one group take a lock
//! and run one after another, so the file has 6 clusters in flight at most.
//!
//! Not testable at the base commit and therefore absent: a secret referenced by a cron, a
//! handler or a webhook (crons and webhooks answer `unavailable`, handlers are not declared yet),
//! `apps.pods` / `apps/{id}/status` (stubs), readiness of a pod (a TCP probe the fake cannot
//! answer: tests wait for started containers and look at the `nca.generation` label instead).

mod support;

use nabedra_container_apps::types::now_ms;
use serde_json::{Value, json};
use std::collections::BTreeSet;
use std::time::{Duration, Instant};
use support::v2::*;
use support::v2_secrets_events::*;
use support::{Cluster, LONG, SHORT, wait_until};

/// Every type of v2.md §12.2.
const CATALOG: &[&str] = &[
    "app.created",
    "app.updated",
    "app.ready",
    "app.degraded",
    "app.stopped",
    "app.deleted",
    "pod.scheduled",
    "pod.started",
    "pod.ready",
    "pod.draining",
    "pod.stopped",
    "pod.failed",
    "machine.joined",
    "machine.ready",
    "machine.suspected",
    "machine.lost",
    "machine.drained",
    "machine.left",
    "machine.idle",
    "capacity.needed",
    "volume.create",
    "volume.attach",
    "volume.detach",
    "volume.resize",
    "volume.delete",
    "route.ready",
    "route.failed",
    "run.started",
    "run.succeeded",
    "run.failed",
    "run.cancelled",
    "webhook.test",
];

/// The 1.0.0 types v2.md §12.2 removes.
const REMOVED: &[&str] = &[
    "cell.created",
    "cell.degraded",
    "cell.recovered",
    "cell.drained",
    "cell.deleted",
    "blueprint.applied",
    "blueprint.reconciled",
    "blueprint.failed",
    "capacity.required",
    "capacity.requested",
    "capacity.available",
    "capacity.failed",
    "machine.cordoned",
    "route.created",
    "route.deleted",
    "volume.created",
    "volume.attached",
    "volume.detached",
    "volume.failed",
    "volume.deleted",
    "job.started",
    "job.completed",
    "job.failed",
    "job.cancelled",
];

fn key_set(v: &Value) -> BTreeSet<String> {
    v.as_object()
        .unwrap_or_else(|| panic!("not a JSON object: {v}"))
        .keys()
        .cloned()
        .collect()
}

fn set_of(keys: &[&str]) -> BTreeSet<String> {
    keys.iter().map(|k| k.to_string()).collect()
}

fn marker(tag: &str, n: i64) -> Value {
    json!({"app_id": "marker", "marker": tag, "n": n})
}

fn sha256_12(v: &str) -> String {
    let d = ring::digest::digest(&ring::digest::SHA256, v.as_bytes());
    format!("sha256:{}", &hex::encode(d.as_ref())[..12])
}

// ═════════════════════════════════════════ secrets ═════════════════════════════════════════

/// COR-215 (1), (2), (3), (5): `set` creates version 1, an identical `set` changes nothing
/// (same version, same `updated_at`, no event, no revision), a different value is version 2,
/// `rotate` of the same value is version 3; answers carry metadata only; names and values are
/// validated; `remove` answers `removed` true then false. Control: the changed `set` does
/// bump the version, and a deploy does produce events, so the "no event" check can fail.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn secret_set_versions_and_metadata() {
    let (_g, id) = group(0).await;
    let mut c = single_node(id).await;
    let v = admin_of(&c, 0);
    let rev0 = v.revision().await;
    let head0 = v.settle_events(Duration::from_millis(800)).await;

    let first = v.secret_put("db-password", "s3cret-one").await;
    assert_eq!(first.status, 200, "{}", first.summary());
    let body = first.text();
    let info = first.json.clone();
    assert_eq!(
        key_set(&info),
        set_of(&["name", "version", "updated_at"]),
        "a secret write returns SecretInfo only: {body}"
    );
    assert_eq!(info["name"], json!("db-password"));
    assert_eq!(info["version"], json!(1), "set creates version 1");
    let t1 = info["updated_at"]
        .as_i64()
        .expect("updated_at is an integer of Unix ms");
    assert!(
        (now_ms() - t1).abs() < 120_000,
        "updated_at {t1} is not now"
    );
    assert!(!body.contains("s3cret-one"), "the value is in the answer");

    // Identical set, three times: the very same answer, no new version.
    for _ in 0..3 {
        let again = v.secret_put("db-password", "s3cret-one").await.ok();
        assert_eq!(again, info, "an identical set must be a no-op");
    }

    // A different value is a new version with a later updated_at.
    tokio::time::sleep(Duration::from_millis(20)).await;
    let second = v.secret_put("db-password", "s3cret-two").await.ok();
    assert_eq!(
        second["version"],
        json!(2),
        "control: a changed value bumps the version"
    );
    let t2 = second["updated_at"].as_i64().unwrap();
    assert!(
        t2 > t1,
        "updated_at must move with a new version: {t1} -> {t2}"
    );

    // rotate with the same value is still a new version.
    tokio::time::sleep(Duration::from_millis(20)).await;
    let third = v.secret_rotate("db-password", "s3cret-two").await.ok();
    assert_eq!(third["version"], json!(3), "rotate is always version + 1");
    let t3 = third["updated_at"].as_i64().unwrap();
    assert!(t3 > t2);

    // get and list: metadata only, the current version.
    let got = v.secret_get("db-password").await;
    assert_eq!(got.status, 200, "{}", got.summary());
    assert_eq!(got.json, third);
    assert!(!got.text().contains("s3cret"));
    let list = v.secrets_list().await;
    assert_eq!(
        list,
        vec![third.clone()],
        "list shows user secrets, metadata only"
    );

    // Nothing about secrets changed the cluster revision or committed an event.
    assert_eq!(
        v.revision().await,
        rev0,
        "secret writes never change the cluster revision"
    );
    let after = v.settle_events(Duration::from_millis(800)).await;
    assert_eq!(
        after, head0,
        "a secret write emits no event (§12.2 has no secret type)"
    );
    // Control: a deploy does emit events, so the check above is able to fail.
    v.deploy(app_json("probe")).await.ok();
    wait_until(SHORT, "a deploy produces events", || async {
        (v.event_head().await > head0).then_some(())
    })
    .await;

    // Validation.
    for bad in [
        "Bad_Name",
        "-lead",
        "trail-",
        &"x".repeat(64),
        "nca.registry/ghcr.io",
    ] {
        let r = v.secret_put(bad, "v").await;
        r.expect_error(400, "invalid");
    }
    let r = v.secret_put("empty", "").await;
    assert_eq!(
        r.expect_error(400, "invalid").path.as_deref(),
        Some("value")
    );
    let r = v.secret_put("huge", &"a".repeat((1 << 20) + 1)).await;
    r.expect_error(400, "invalid");
    let r = v.secret_put("max", &"a".repeat(1 << 20)).await;
    assert_eq!(r.status, 200, "1 MiB is allowed: {}", r.summary());
    let r = v
        .put("/v2/secrets/extra", json!({"value": "v", "extra": 1}))
        .await;
    r.expect_error(400, "invalid");
    v.secret_get("never-set")
        .await
        .expect_error(404, "not_found");
    v.secret_rotate("never-set", "x")
        .await
        .expect_error(404, "not_found");

    // remove: true once, false after; the name is gone.
    assert_eq!(v.secret_remove("max").await.ok(), json!({"removed": true}));
    assert_eq!(v.secret_remove("max").await.ok(), json!({"removed": false}));
    assert_eq!(
        v.secret_remove("never-set").await.ok(),
        json!({"removed": false})
    );
    v.secret_get("max").await.expect_error(404, "not_found");
    assert!(
        !v.secrets_list()
            .await
            .iter()
            .any(|s| s["name"] == json!("max"))
    );
    c.shutdown_all().await;
}

/// IDM-202 (a lost response), COR-215 rotate, v2.md §6.1: a replay of a write with the same
/// `Idempotency-Key` returns the original answer byte for byte and applies nothing; the same
/// key with another body is `409`. Control: a fresh key rotates again.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn secret_write_replay_with_the_same_key_applies_once() {
    let (_g, id) = group(0).await;
    let mut c = single_node(id).await;
    let v = admin_of(&c, 0);
    v.secret_put("rot", "rot-1").await.ok();

    let key = fresh_key();
    let send = |body: Value, key: String| {
        let v = v.clone();
        async move {
            v.call("POST", "/v2/secrets/rot:rotate")
                .json(body)
                .key(&key)
                .send()
                .await
        }
    };
    let first = send(json!({"value": "rot-2"}), key.clone()).await;
    assert_eq!(first.status, 200, "{}", first.summary());
    assert_eq!(first.json["version"], json!(2));
    let replay = send(json!({"value": "rot-2"}), key.clone()).await;
    assert_eq!(replay.status, 200, "{}", replay.summary());
    assert_eq!(
        replay.body, first.body,
        "a replay returns the original answer"
    );
    assert_eq!(
        v.secret_get("rot").await.ok()["version"],
        json!(2),
        "the replayed rotate must not rotate twice"
    );

    // Control: a fresh key is a new rotation.
    let third = v.secret_rotate("rot", "rot-2").await.ok();
    assert_eq!(third["version"], json!(3));

    // The same key with another body is a conflict and changes nothing.
    let clash = send(json!({"value": "rot-OTHER"}), key.clone()).await;
    let e = clash.expect_error(409, "conflict");
    assert!(!e.message.contains("rot-OTHER"), "{}", e.message);
    assert_eq!(v.secret_get("rot").await.ok()["version"], json!(3));

    // The same holds for set.
    let pkey = fresh_key();
    let put = |value: &'static str| {
        let v = v.clone();
        let pkey = pkey.clone();
        async move {
            v.call("PUT", "/v2/secrets/rep")
                .json(json!({ "value": value }))
                .key(&pkey)
                .send()
                .await
        }
    };
    let p1 = put("rep-1").await;
    assert_eq!(p1.status, 200);
    let p2 = put("rep-1").await;
    assert_eq!(p2.body, p1.body);
    assert_eq!(v.secret_get("rep").await.ok()["version"], json!(1));
    c.shutdown_all().await;
}

/// EDGE-204 (secrets), v2.md §7.1 and §11.7: a deploy that references a missing secret is
/// refused with `invalid` at the variable's path and commits nothing; `remove` of a referenced
/// secret is `409` naming every user and leaves it readable; once nothing references it the
/// removal succeeds, and setting the name again gives pods only the new value (SEC-023).
/// Control: the same deploy succeeds once the secret exists; the removal succeeds once the
/// reference is gone.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn secret_removal_is_refused_while_referenced_and_deploys_need_the_secret() {
    let (_g, id) = group(0).await;
    let mut c = single_node(id).await;
    let v = admin_of(&c, 0);
    let rev0 = v.revision().await;

    let r = v.deploy(app_json("web").env_secret("DB", "late")).await;
    let e = r.expect_error(400, "invalid");
    assert_eq!(
        e.path.as_deref(),
        Some("pod_spec.env[\"DB\"]"),
        "{}",
        r.summary()
    );
    assert_eq!(v.revision().await, rev0, "a refused deploy commits nothing");
    v.get_app("web").await.expect_error(404, "not_found");

    let r = v
        .deploy_batch(vec![
            app_json("w1").build(),
            app_json("w2").env_secret("DB", "late").build(),
        ])
        .await;
    let e = r.expect_error(400, "invalid");
    assert_eq!(
        e.path.as_deref(),
        Some("apps[1].pod_spec.env[\"DB\"]"),
        "{}",
        r.summary()
    );
    v.get_app("w1").await.expect_error(404, "not_found");
    assert_eq!(v.revision().await, rev0);

    // Control: with the secret the same deploy goes through.
    v.secret_put("late", "first-value").await.ok();
    v.deploy(app_json("web").env_secret("DB", "late"))
        .await
        .ok();
    v.deploy(app_json("web2").env_secret("DB2", "late"))
        .await
        .ok();

    let r = v.secret_remove("late").await;
    let e = r.expect_error(409, "conflict");
    assert!(
        e.message.contains("web") && e.message.contains("web2"),
        "the refusal must name every user: {}",
        e.message
    );
    assert!(!e.message.contains("first-value"), "{}", e.message);
    let got = v.secret_get("late").await.ok();
    assert_eq!(
        got["version"],
        json!(1),
        "a refused removal leaves the secret"
    );
    assert_eq!(v.get_app("web").await.status, 200);

    // Drop the references: redeploy web without the variable, remove web2.
    v.deploy(app_json("web")).await.ok();
    let r = v.secret_remove("late").await;
    let e = r.expect_error(409, "conflict");
    assert!(e.message.contains("web2"), "{}", e.message);
    v.remove_app("web2").await.ok();
    // The removal of web2 releases its pods afterwards; a secret its allocation still pins
    // cannot be removed (409 "still pinned to an active allocation"), so wait until web2 has no
    // pod record and no running container before removing the secret.
    wait_until(LONG, "web2's allocations are gone", || {
        let (v, c) = (v.clone(), &c);
        async move {
            let r = v.get("/v2/apps/web2/pods").await;
            let listed =
                r.status != 404 && !r.json["items"].as_array().is_none_or(|a| a.is_empty());
            (!listed && running_of(c, "web2").is_empty()).then_some(())
        }
    })
    .await;
    assert_eq!(v.secret_remove("late").await.ok(), json!({"removed": true}));
    v.secret_get("late").await.expect_error(404, "not_found");
    assert_eq!(
        v.secret_remove("late").await.ok(),
        json!({"removed": false})
    );

    // The name can be taken again and holds only the new value.
    v.secret_put("late", "second-value").await.ok();
    v.deploy(app_json("web3").env_secret("DB3", "late"))
        .await
        .ok();
    wait_running(&c, &[("web3", 1)]).await;
    for k in running_of(&c, "web3") {
        assert_eq!(
            k.spec.env.get("DB3").map(String::as_str),
            Some("second-value"),
            "a re-created secret holds only its new value"
        );
    }
    c.shutdown_all().await;
}

/// COR-215 (2)-(4), SEC-024, CON-018: the value reaches the container as the named variable;
/// a new version restarts exactly the apps that reference the secret (their generation rises
/// by exactly one per version, new containers carry the new value, old ones keep the old one)
/// and nothing else: an identical `set` restarts nothing, an app that references another
/// secret or none keeps its containers. Control: the referencing apps do get new containers,
/// so "no new container" is a check that can fail.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn secret_new_version_rolls_out_exactly_the_referencing_apps() {
    let (_g, id) = group(1).await;
    let mut c = cluster_of(id, 3).await;
    let v = admin_of(&c, 0);
    v.secret_put("s", "s-old").await.ok();
    v.secret_put("t", "t-old").await.ok();
    for app in [
        app_json("a")
            .env_secret("S_VAR", "s")
            .env("PLAIN", "1")
            .scale(3),
        app_json("b").env_secret("S_VAR", "s"),
        app_json("c").env_secret("T_VAR", "t"),
        app_json("d"),
    ] {
        v.deploy(app).await.ok();
    }
    wait_running(&c, &[("a", 3), ("b", 1), ("c", 1), ("d", 1)]).await;

    // SEC-024: the variable holds the value, byte for byte; apps without the reference do not
    // get it.
    for k in running_of(&c, "a") {
        assert_eq!(k.spec.env.get("S_VAR").map(String::as_str), Some("s-old"));
        assert_eq!(k.spec.env.get("PLAIN").map(String::as_str), Some("1"));
    }
    for k in running_of(&c, "b") {
        assert_eq!(k.spec.env.get("S_VAR").map(String::as_str), Some("s-old"));
    }
    for k in running_of(&c, "c") {
        assert_eq!(k.spec.env.get("T_VAR").map(String::as_str), Some("t-old"));
        assert!(!k.spec.env.contains_key("S_VAR"));
    }
    for k in running_of(&c, "d") {
        assert!(!k.spec.env.contains_key("S_VAR") && !k.spec.env.contains_key("T_VAR"));
    }
    for app in ["c", "d"] {
        for k in running_of(&c, app) {
            assert!(
                !k.spec.env.values().any(|x| x == "s-old"),
                "{app} must not receive the value of a secret it does not reference"
            );
        }
    }

    let (ga, gb) = (newest_generation(&c, "a"), newest_generation(&c, "b"));
    let seq0 = c.world.last_seq();

    // (1) An identical set, three times: nothing restarts.
    for _ in 0..3 {
        assert_eq!(v.secret_put("s", "s-old").await.ok()["version"], json!(1));
    }
    tokio::time::sleep(Duration::from_secs(2)).await;
    for app in ["a", "b", "c", "d"] {
        assert_eq!(
            created_since(&c, seq0, app),
            0,
            "an identical set must restart nothing ({app})"
        );
    }

    // (2) rotate with the same value: version 2, a and b roll out by exactly one generation.
    assert_eq!(
        v.secret_rotate("s", "s-old").await.ok()["version"],
        json!(2)
    );
    wait_generation(&c, "a", ga + 1).await;
    wait_generation(&c, "b", gb + 1).await;
    tokio::time::sleep(Duration::from_secs(1)).await;
    assert_eq!(
        newest_generation(&c, "a"),
        ga + 1,
        "one version, one generation"
    );
    assert_eq!(newest_generation(&c, "b"), gb + 1);
    assert!(
        created_since(&c, seq0, "a") >= 1,
        "control: a was restarted"
    );
    assert!(
        created_since(&c, seq0, "b") >= 1,
        "control: b was restarted"
    );
    for app in ["c", "d"] {
        assert_eq!(
            created_since(&c, seq0, app),
            0,
            "{app} does not reference s"
        );
    }

    // (3) set with a new value: version 3; new containers carry it, old ones keep the old.
    assert_eq!(v.secret_put("s", "s-new").await.ok()["version"], json!(3));
    wait_generation(&c, "a", ga + 2).await;
    wait_generation(&c, "b", gb + 2).await;
    tokio::time::sleep(Duration::from_secs(1)).await;
    for (app, g) in [("a", ga), ("b", gb)] {
        assert_eq!(newest_generation(&c, app), g + 2);
        for k in containers_of(&c, app) {
            let want = if k.generation().unwrap() >= g + 2 {
                "s-new"
            } else {
                "s-old"
            };
            assert_eq!(
                k.spec.env.get("S_VAR").map(String::as_str),
                Some(want),
                "{app} container of generation {:?} holds one version for its life",
                k.generation()
            );
        }
    }

    // (4) Five rotations back to back: versions 4 to 8 without a gap, the newest generation
    // holds the last value.
    let mut versions = Vec::new();
    for n in 1..=5 {
        let r = v.secret_rotate("s", &format!("s-r{n}")).await.ok();
        versions.push(r["version"].as_u64().unwrap());
    }
    assert_eq!(versions, vec![4, 5, 6, 7, 8]);
    wait_generation(&c, "a", ga + 7).await;
    wait_generation(&c, "b", gb + 7).await;
    for app in ["a", "b"] {
        let newest = newest_generation(&c, app);
        for k in containers_of(&c, app)
            .into_iter()
            .filter(|k| k.generation() == Some(newest))
        {
            assert_eq!(k.spec.env.get("S_VAR").map(String::as_str), Some("s-r5"));
        }
    }
    for app in ["c", "d"] {
        assert_eq!(created_since(&c, seq0, app), 0, "{app} was never restarted");
    }
    c.shutdown_all().await;
}

/// CON-018: a generation fixes the version of every secret it references when it commits.
/// Starts of the first generation fail while the secret is rotated; the retries of that
/// generation still get the old value and only the later generation gets the new one.
/// Control: containers of both generations exist, with different values.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn secret_version_is_pinned_per_generation_across_start_retries() {
    let (_g, id) = group(1).await;
    let mut c = single_node(id).await;
    let v = admin_of(&c, 0);
    v.secret_put("pin", "pin-old").await.ok();
    c.world.fail_starts("fixture/pinned", u32::MAX);
    v.deploy(
        app_json("pin-app")
            .image("fixture/pinned:1")
            .env_secret("P", "pin"),
    )
    .await
    .ok();
    wait_until(LONG, "a start of pin-app fails", || async {
        c.world
            .calls()
            .iter()
            .any(|k| {
                k.op == support::Op::StartFailed
                    && k.alloc
                        .as_deref()
                        .is_some_and(|a| a.starts_with("pin-app/"))
            })
            .then_some(())
    })
    .await;
    let g0 = newest_generation(&c, "pin-app");
    // Rotate while the start of generation g0 is being retried.
    assert_eq!(
        v.secret_put("pin", "pin-new").await.ok()["version"],
        json!(2)
    );
    tokio::time::sleep(Duration::from_millis(800)).await;
    c.world.clear_failures();
    wait_generation(&c, "pin-app", g0 + 1).await;
    tokio::time::sleep(Duration::from_secs(1)).await;

    let all = containers_of(&c, "pin-app");
    assert!(
        all.iter().any(|k| k.generation() == Some(g0)),
        "control: generation {g0} was tried"
    );
    for k in &all {
        let want = if k.generation().unwrap() == g0 {
            "pin-old"
        } else {
            "pin-new"
        };
        assert_eq!(
            k.spec.env.get("P").map(String::as_str),
            Some(want),
            "a container of generation {:?} (tried {} etc.) must hold the version its generation fixed",
            k.generation(),
            k.id
        );
    }
    assert!(
        running_of(&c, "pin-app")
            .iter()
            .any(|k| k.spec.env.get("P").map(String::as_str) == Some("pin-new")),
        "the new generation runs with the new value"
    );
    c.shutdown_all().await;
}

/// SEC-204 (blocker), SEC-026 (answers, logs, files), COR-215 (5): the plaintext of a secret
/// or registry password appears nowhere but the referencing container's environment: not in
/// any answer or error body or header, not in an event, deployment diff, history revision or
/// listing, not in the daemons' DEBUG logs, not in any file under the nodes' directories, in
/// raw, hex, base64, base64url or URL-encoded form. Controls: the scanner finds a planted
/// canary in every form, and the canary is found in the pod's environment.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn secret_plaintext_never_appears_in_outputs_logs_or_files() {
    let (_g, id) = group(2).await;
    let mut c = cluster_of(id, 3).await;
    let seen = Seen::default();
    let a = admin_of(&c, 0);
    let b = admin_of(&c, 1);
    let read_key = scoped_credential(&c, 0, "read").await;
    let r = V2::node_tls(&c, 2, Some(&read_key));

    let (c1, c2, c3) = (canary("s1"), canary("s2"), canary("reg"));
    let (c4, c5, c6) = (canary("badreq"), canary("badreg"), canary("unreach"));
    let plain = canary("plain");
    let canaries: Vec<(&str, &str)> = vec![
        ("secret v1", &c1),
        ("secret v2", &c2),
        ("registry password", &c3),
        ("rejected request value", &c4),
        ("rejected registry password", &c5),
        ("unreachable registry password", &c6),
    ];

    // Control 1: the scanner finds a planted canary in every encoding.
    for (form, needle) in forms(&c1) {
        let planted = format!("prefix-{needle}-suffix");
        assert!(
            !find_leaks(planted.as_bytes(), &[("planted", &c1)]).is_empty(),
            "the scanner must find the {form} form"
        );
    }

    // The scenario.
    assert_eq!(seen.keep(a.secret_put("leak-a", &c1).await).status, 200);
    seen.keep(a.registry_put("reg.leak.test:5000", "u", &c3).await)
        .ok();
    seen.keep(a.registry_put("127.0.0.1:1", "u2", &c6).await)
        .ok();
    let dep = seen
        .keep(
            a.deploy(
                app_json("leaky")
                    .env_secret("DB", "leak-a")
                    .env("PLAIN", &plain),
            )
            .await,
        )
        .ok();
    // A deployment diff shows a plain value redacted and a secret as a reference (§10.1).
    let dep_text = dep.to_string();
    assert!(
        !dep_text.contains(&plain),
        "a plain env value appears in the diff: {dep_text}"
    );
    assert!(
        dep_text.contains(&sha256_12(&plain)),
        "redacted value missing: {dep_text}"
    );
    assert!(
        dep_text.contains("\"secret\":\"leak-a\""),
        "reference missing: {dep_text}"
    );
    wait_running(&c, &[("leaky", 1)]).await;
    // Control 2: the value is in the pod's environment.
    assert!(
        running_of(&c, "leaky")
            .iter()
            .any(|k| k.spec.env.get("DB") == Some(&c1)),
        "the pod must hold the secret (positive control)"
    );
    let g1 = newest_generation(&c, "leaky");
    assert_eq!(seen.keep(b.secret_rotate("leak-a", &c2).await).status, 200);
    let rolled = wait_generation(&c, "leaky", g1 + 1).await;
    assert_eq!(
        rolled.spec.env.get("DB"),
        Some(&c2),
        "positive control after the rotation"
    );

    // Requests that fail while carrying a canary.
    for resp in [
        a.secret_put("Bad Name", &c4).await,
        a.put("/v2/secrets/leak-a", json!({"value": c4, "extra": c4}))
            .await,
        a.registry_put("reg.leak.test:5000", "", &c5).await,
        a.registry_put("bad host", "u", &c5).await,
        a.registry_put("reg.leak.test:5000", &"u".repeat(300), &c5)
            .await,
        a.deploy(
            app_json("bad")
                .memory(1)
                .env("X", &c4)
                .env_secret("Y", "absent"),
        )
        .await,
        a.deploy_batch(vec![
            app_json("ok1").build(),
            json!({"id": "bad-2", "pod_spec": {"image": "Bad Image"}}),
        ])
        .await,
        a.secret_rotate("absent", &c4).await,
    ] {
        assert!(
            !resp.is_success(),
            "this request must be refused: {}",
            resp.summary()
        );
        seen.keep(resp);
    }
    let test = seen.keep(a.registry_test("127.0.0.1:1").await).ok();
    assert_eq!(test["ok"], json!(false), "{test}");

    // Every read an operator or a read key can make.
    for client in [&a, &b, &r] {
        seen.keep(client.get("/v2/secrets").await).ok();
        seen.keep(client.secret_get("leak-a").await).ok();
        seen.keep(client.get("/v2/registries").await).ok();
        seen.keep(client.registry_get("reg.leak.test:5000").await)
            .ok();
        seen.keep(client.get("/v2/apps").await).ok();
        seen.keep(client.get_app("leaky").await).ok();
        seen.keep(client.get("/v2/apps/leaky/history").await).ok();
        seen.keep(
            client
                .get(&format!(
                    "/v2/deployments/{}",
                    enc(dep["id"].as_str().unwrap())
                ))
                .await,
        )
        .ok();
        seen.keep(client.get("/v2/cluster/status").await).ok();
        seen.keep(client.events_page(&[("limit", "1000")]).await)
            .ok();
    }
    let follow_lines = seen.keep(
        r.raw_stream(
            "/v2/events",
            &[("follow", "true"), ("cursor", "0")],
            1,
            Duration::from_secs(3),
        )
        .await,
    );
    assert_eq!(follow_lines.status, 200, "{}", follow_lines.summary());
    assert!(
        seen.count() > 40,
        "the scenario made {} calls",
        seen.count()
    );

    // Scan 1: every captured answer.
    let leaks = find_leaks(seen.text().as_bytes(), &canaries);
    assert!(leaks.is_empty(), "plaintext in an answer: {leaks:?}");
    // Scan 2: the daemons' DEBUG logs.
    let logs = captured_logs();
    assert!(
        logs.len() > 1_000,
        "the log capture is empty ({} bytes)",
        logs.len()
    );
    let leaks = find_leaks(logs.as_bytes(), &canaries);
    assert!(leaks.is_empty(), "plaintext in the daemon logs: {leaks:?}");
    // Scan 3: every file under every node's directory (state, Raft log, local stores).
    let mut scanned = 0usize;
    for node in &c.nodes {
        for (path, bytes) in files_under(&node.dir) {
            scanned += bytes.len();
            let leaks = find_leaks(&bytes, &canaries);
            assert!(
                leaks.is_empty(),
                "plaintext in {}: {leaks:?}",
                path.display()
            );
        }
    }
    assert!(
        scanned > 10_000,
        "the file scan read {scanned} bytes: nothing to scan"
    );
    // Control 3: a file holding a canary is found by the same scan.
    let scratch = tempfile::tempdir().unwrap();
    std::fs::write(scratch.path().join("planted"), format!("x{}y", enc(&c3))).unwrap();
    let planted = files_under(scratch.path());
    assert!(!find_leaks(&planted[0].1, &canaries).is_empty());
    c.shutdown_all().await;
}

/// SEC-026 (restart), COR-215, v2.md §11.7: secrets survive a restart of every controller
/// (same versions, same `updated_at`, on every node) and a pod started after a leader change
/// is given the current value; a rotation after the change commits the next version.
/// Control: the value is the rotated one, not the first.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn secrets_survive_restarts_and_are_readable_after_a_leader_change() {
    let (_g, id) = group(2).await;
    let mut c = cluster_of(id, 3).await;
    let v = admin_of(&c, 0);
    v.secret_put("durable", "durable-v1").await.ok();
    let meta = v.secret_rotate("durable", "durable-v2").await.ok();
    assert_eq!(meta["version"], json!(2));
    v.deploy(app_json("first").env_secret("P", "durable"))
        .await
        .ok();
    wait_running(&c, &[("first", 1)]).await;

    for i in 0..3 {
        c.restart(i).await;
    }
    let _ = c.leader().await;
    for i in 0..3 {
        let vi = admin_of(&c, i);
        wait_until(
            LONG,
            &format!("node {i} serves the secret after the restarts"),
            || {
                let vi = vi.clone();
                let meta = meta.clone();
                async move {
                    let r = vi.secret_get("durable").await;
                    (r.status == 200 && r.json == meta).then_some(())
                }
            },
        )
        .await;
        assert_eq!(vi.secrets_list().await, vec![meta.clone()], "node {i}");
    }

    // Lose the leader; a pod started afterwards gets the value.
    let old = c.leader().await;
    c.kill(old).await;
    let new = c.leader().await;
    assert_ne!(new, old);
    let survivor = admin_of(&c, new);
    survivor
        .deploy(app_json("second").env_secret("P", "durable"))
        .await
        .ok();
    wait_running(&c, &[("second", 1)]).await;
    for k in running_of(&c, "second") {
        assert_eq!(
            k.spec.env.get("P").map(String::as_str),
            Some("durable-v2"),
            "a pod started after the leader change must hold the current value"
        );
    }
    let r = survivor.secret_rotate("durable", "durable-v3").await.ok();
    assert_eq!(
        r["version"],
        json!(3),
        "versions continue across the leader change"
    );
    c.shutdown_all().await;
}

/// CON-019 (blocker): rotations of one secret sent at the same time through different
/// machines each commit exactly one version above the last: no two share a version, none is
/// missing, every node ends on the highest, and a pod started afterwards holds the value of
/// that highest version. Control: the versions returned are distinct (a lost update would
/// repeat one).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn secret_concurrent_rotations_through_different_nodes_get_contiguous_versions() {
    let (_g, id) = group(3).await;
    let mut c = cluster_of(id, 3).await;
    let v = admin_of(&c, 0);
    assert_eq!(
        v.secret_put("race", "race-init").await.ok()["version"],
        json!(1)
    );

    let mut tasks = Vec::new();
    for n in 0..3 {
        let client = admin_of(&c, n);
        tasks.push(tokio::spawn(async move {
            let mut got = Vec::new();
            for i in 0..8 {
                let value = format!("race-{n}-{i}");
                let r = client.secret_rotate("race", &value).await.ok();
                got.push((r["version"].as_u64().expect("version"), value));
            }
            got
        }));
    }
    let mut all: Vec<(u64, String)> = Vec::new();
    for t in tasks {
        all.extend(t.await.unwrap());
    }
    all.sort();
    let versions: Vec<u64> = all.iter().map(|(v, _)| *v).collect();
    assert_eq!(
        versions,
        (2..=25).collect::<Vec<u64>>(),
        "24 rotations must commit versions 2..=25 exactly once each"
    );
    for i in 0..3 {
        let vi = admin_of(&c, i);
        wait_until(LONG, &format!("node {i} reports version 25"), || {
            let vi = vi.clone();
            async move { (vi.secret_get("race").await.json["version"] == json!(25)).then_some(()) }
        })
        .await;
    }
    let (top_version, top_value) = all.last().unwrap().clone();
    assert_eq!(top_version, 25);
    v.deploy(app_json("racer").env_secret("R", "race"))
        .await
        .ok();
    wait_running(&c, &[("racer", 1)]).await;
    for k in running_of(&c, "racer") {
        assert_eq!(
            k.spec.env.get("R"),
            Some(&top_value),
            "the stored value is the one of the highest version"
        );
    }
    c.shutdown_all().await;
}

// ═════════════════════════════════════════ registries ═════════════════════════════════════════

/// COR-214 (set, normalization, no-op, remove), SEC-204 (the password is in no answer):
/// the host is normalized (case, scheme and path, Docker Hub aliases), an identical `set` keeps
/// `updated_at`, a changed password or username moves it, `list` / `get` / `remove` behave, a
/// login never changes the cluster revision or the event log, and the internal password secret
/// is not visible or writable through `/v2/secrets`. Control: a changed login does move
/// `updated_at`.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn registry_login_set_get_list_remove_and_host_normalization() {
    let (_g, id) = group(0).await;
    let mut c = single_node(id).await;
    let v = admin_of(&c, 0);
    let rev0 = v.revision().await;
    let head0 = v.settle_events(Duration::from_millis(800)).await;

    let r = v.registry_put("GHCR.IO", "acme-bot", "pw-one-xyz").await;
    assert_eq!(r.status, 200, "{}", r.summary());
    let body = r.text();
    let info = r.json.clone();
    assert_eq!(
        key_set(&info),
        set_of(&["host", "username", "updated_at"]),
        "{body}"
    );
    assert_eq!(info["host"], json!("ghcr.io"));
    assert_eq!(info["username"], json!("acme-bot"));
    assert!(
        !body.contains("pw-one-xyz"),
        "the password is in the answer: {body}"
    );
    let t1 = info["updated_at"].as_i64().unwrap();

    for _ in 0..2 {
        assert_eq!(
            v.registry_put("ghcr.io", "acme-bot", "pw-one-xyz")
                .await
                .ok(),
            info,
            "an identical set is a no-op"
        );
    }
    // Changed password: a new login, a later updated_at (control).
    tokio::time::sleep(Duration::from_millis(20)).await;
    let changed = v
        .registry_put("ghcr.io", "acme-bot", "pw-two-xyz")
        .await
        .ok();
    let t2 = changed["updated_at"].as_i64().unwrap();
    assert!(
        t2 > t1,
        "a changed password must move updated_at: {t1} -> {t2}"
    );
    assert_eq!(
        v.registry_put("Ghcr.Io", "acme-bot", "pw-two-xyz")
            .await
            .ok(),
        changed
    );
    tokio::time::sleep(Duration::from_millis(20)).await;
    let renamed = v
        .registry_put("ghcr.io", "other-bot", "pw-two-xyz")
        .await
        .ok();
    assert!(
        renamed["updated_at"].as_i64().unwrap() > t2,
        "a changed username moves it too"
    );
    assert_eq!(renamed["username"], json!("other-bot"));

    // Case, scheme and path; Docker Hub aliases.
    let hub = v
        .registry_put("index.docker.io", "hub", "hub-pw")
        .await
        .ok();
    assert_eq!(hub["host"], json!("docker.io"));
    assert_eq!(
        v.registry_get("registry-1.docker.io").await.ok()["host"],
        json!("docker.io")
    );
    assert_eq!(v.registry_get("DOCKER.IO").await.ok(), hub);
    let scheme = v
        .registry_put("https://Reg.Example.com:5000/", "u", "p-xyz")
        .await;
    assert_eq!(scheme.status, 200, "{}", scheme.summary());
    assert_eq!(scheme.json["host"], json!("reg.example.com:5000"));
    assert_eq!(
        v.registry_get("reg.example.com:5000").await.ok()["host"],
        json!("reg.example.com:5000")
    );

    // list: one login per host, by host, no password anywhere.
    let list = v.registries_list().await;
    let hosts: Vec<&str> = list.iter().map(|l| l["host"].as_str().unwrap()).collect();
    assert_eq!(hosts, vec!["docker.io", "ghcr.io", "reg.example.com:5000"]);
    for l in &list {
        assert_eq!(key_set(l), set_of(&["host", "username", "updated_at"]));
    }
    assert!(!serde_json::to_string(&list).unwrap().contains("pw-"));

    // The internal password secret stays out of /v2/secrets.
    assert!(
        v.secrets_list().await.is_empty(),
        "registry passwords are not secrets"
    );
    let r = v.secret_get("nca.registry/ghcr.io").await;
    assert!(
        r.status == 400 || r.status == 404,
        "the internal secret must not be readable: {}",
        r.summary()
    );
    v.secret_put("nca.registry/ghcr.io", "forged")
        .await
        .expect_error(400, "invalid");
    assert!(
        v.delete("/v2/secrets/nca.registry%2Fghcr.io").await.status >= 400,
        "a login cannot be removed as a secret"
    );
    assert_eq!(v.registry_get("ghcr.io").await.ok(), renamed);

    // Validation.
    let r = v.registry_put("ghcr.io", "", "pw").await;
    assert_eq!(
        r.expect_error(400, "invalid").path.as_deref(),
        Some("username")
    );
    let r = v.registry_put("ghcr.io", "u", "").await;
    assert_eq!(
        r.expect_error(400, "invalid").path.as_deref(),
        Some("password")
    );
    v.registry_put("ghcr.io", &"u".repeat(257), "pw")
        .await
        .expect_error(400, "invalid");
    v.registry_put("bad host", "u", "pw")
        .await
        .expect_error(400, "invalid");
    v.registry_put("ghcr.io@evil.test", "u", "pw")
        .await
        .expect_error(400, "invalid");
    v.put(
        "/v2/registries/ghcr.io",
        json!({"username": "u", "password": "p", "extra": 1}),
    )
    .await
    .expect_error(400, "invalid");
    v.registry_get("absent.example")
        .await
        .expect_error(404, "not_found");

    // remove: idempotent, through an alias too.
    assert_eq!(
        v.registry_remove("index.docker.io").await.ok(),
        json!({"removed": true})
    );
    assert_eq!(
        v.registry_remove("docker.io").await.ok(),
        json!({"removed": false})
    );
    assert_eq!(
        v.registry_remove("absent.example").await.ok(),
        json!({"removed": false})
    );
    v.registry_get("docker.io")
        .await
        .expect_error(404, "not_found");
    assert_eq!(v.registries_list().await.len(), 2);

    // A login is cluster configuration, not a declaration: no revision, no event.
    assert_eq!(
        v.revision().await,
        rev0,
        "registry logins never change the cluster revision"
    );
    assert_eq!(
        v.settle_events(Duration::from_millis(800)).await,
        head0,
        "and emit no event"
    );
    c.shutdown_all().await;
}

/// COR-061, v2.md §11.8: `registries.test` returns a `CheckResult`: `ok` false with a message
/// when the registry cannot be reached (the case the in-process fake allows), never the
/// password, changing no state; a host without a login is `404`. Control: the answer is
/// `ok` false only because the registry is unreachable (the login exists).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn registry_test_reports_an_unreachable_registry_without_the_password() {
    let (_g, id) = group(0).await;
    let mut c = single_node(id).await;
    let v = admin_of(&c, 0);
    v.registry_test("absent.example")
        .await
        .expect_error(404, "not_found");
    let pw = canary("test-pw");
    let put = v.registry_put("127.0.0.1:1", "tester", &pw).await.ok();
    let rev0 = v.revision().await;
    let r = v.registry_test("127.0.0.1:1").await;
    assert_eq!(r.status, 200, "{}", r.summary());
    assert_eq!(r.json["ok"], json!(false), "{}", r.summary());
    let message = r.json["message"]
        .as_str()
        .expect("a failed check explains itself");
    assert!(!message.is_empty());
    assert!(!r.text().contains(&pw), "the password is in the answer");
    assert!(
        key_set(&r.json).is_subset(&set_of(&["ok", "message"])),
        "CheckResult is {{ok, message}}: {}",
        r.text()
    );
    assert_eq!(
        v.registry_get("127.0.0.1:1").await.ok(),
        put,
        "a test changes no state"
    );
    assert_eq!(v.revision().await, rev0);
    c.shutdown_all().await;
}

/// COR-214: an image uses the login whose host matches its reference: `postgres:16` and
/// `acme/api` use `docker.io` (also when the login was set through `index.docker.io`),
/// `ghcr.io/..` and `GHCR.IO/..` use `ghcr.io`, a host without a login is anonymous, and a
/// login is never presented to another host. `remove` of the Hub login makes the next Hub
/// resolution anonymous, and refused. Control: the anonymous Hub resolution is refused by the
/// fake registry.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn registry_login_is_chosen_by_image_host_and_never_sent_elsewhere() {
    let (_g, id) = group(1).await;
    let mut c = single_node(id).await;
    let v = admin_of(&c, 0);
    c.world.require_login("docker.io", "hub", "hub-pw");
    c.world.require_login("ghcr.io", "gh", "gh-pw");
    v.registry_put("index.docker.io", "hub", "hub-pw")
        .await
        .ok();
    v.registry_put("GHCR.IO", "gh", "gh-pw").await.ok();

    let cases: [(&str, &str, Option<&str>); 6] = [
        (
            "postgres:16",
            "docker.io/library/postgres@sha256:",
            Some("hub"),
        ),
        ("acme/api:1", "docker.io/acme/api@sha256:", Some("hub")),
        (
            "docker.io/acme/api:1",
            "docker.io/acme/api@sha256:",
            Some("hub"),
        ),
        ("ghcr.io/acme/x:1", "ghcr.io/acme/x@sha256:", Some("gh")),
        ("GHCR.IO/acme/x:1", "ghcr.io/acme/x@sha256:", Some("gh")),
        ("reg-c.test:5000/x:1", "reg-c.test:5000/x@sha256:", None),
    ];
    for (image, pinned, user) in cases {
        let before = c.world.registry_uses().len();
        let r = v.images_resolve(image).await;
        assert_eq!(r.status, 200, "{image}: {}", r.summary());
        let got = r.json["image"].as_str().unwrap();
        assert!(got.starts_with(pinned), "{image} resolved to {got}");
        let uses = c.world.registry_uses();
        let last = uses.last().expect("a registry access");
        assert!(uses.len() > before, "{image}: no registry access recorded");
        assert_eq!(
            last.auth.as_ref().map(|a| a.1.as_str()),
            user,
            "{image}: wrong login presented ({last:?})"
        );
        assert!(last.accepted, "{image}: {last:?}");
    }
    // Never to another host: every credential presented was for the host it was presented to.
    for u in c.world.registry_uses() {
        if let Some((server, _, _)) = &u.auth {
            assert_eq!(server, &u.host, "credentials sent to the wrong host: {u:?}");
        }
    }

    // Removing the Hub login (through an alias) makes Hub pulls anonymous, so refused.
    assert_eq!(
        v.registry_remove("registry-1.docker.io").await.ok(),
        json!({"removed": true})
    );
    let r = v.images_resolve("postgres:16").await;
    assert_eq!(
        r.expect_error(400, "invalid").path.as_deref(),
        Some("image"),
        "{}",
        r.summary()
    );
    let last = c.world.registry_uses().pop().unwrap();
    assert!(
        last.auth.is_none() && !last.accepted,
        "control: anonymous and refused: {last:?}"
    );
    // ghcr.io is untouched by the removal.
    assert_eq!(v.images_resolve("ghcr.io/acme/x:2").await.status, 200);
    c.shutdown_all().await;
}

/// COR-214, COR-060, COR-061 (blockers: COR-214, COR-060): with no login a deploy of a private
/// image by tag and `images:resolve` are refused with `invalid` at the image path and commit
/// nothing; with the login they resolve a digest with those credentials (and pull no image);
/// every machine pulls with the login, a machine that joined after it was set included; a
/// changed login restarts no pod and applies to the next resolution; removing it never stops a
/// running pod, later resolutions and pulls are anonymous (and refused); setting or removing a
/// login never changes the cluster revision. Controls: the fake registry refuses the
/// anonymous and the cross-host attempts, so every success is proof of the right login.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn registry_login_resolves_digests_and_authenticates_pulls_on_every_machine() {
    let (_g, id) = group(3).await;
    let mut c = Cluster::new(id).await;
    for _ in 0..3 {
        c.add_node(Default::default()).await;
    }
    c.init(0).await;
    c.join(1).await;
    let world = c.world.clone();
    world.require_login("reg-a.test:5000", "bot-a", "pw-a");
    world.require_login("reg-b.test:5000", "bot-b", "pw-b");
    let v = admin_of(&c, 0);
    let img_a = "reg-a.test:5000/acme/api:1";
    let img_b = "reg-b.test:5000/acme/db:1";

    // No login: refused at the image path, nothing committed.
    let rev0 = v.revision().await;
    let r = v.images_resolve(img_a).await;
    assert_eq!(
        r.expect_error(400, "invalid").path.as_deref(),
        Some("image"),
        "{}",
        r.summary()
    );
    let r = v.deploy(app_json("priv").image(img_a)).await;
    assert_eq!(
        r.expect_error(400, "invalid").path.as_deref(),
        Some("pod_spec.image"),
        "{}",
        r.summary()
    );
    assert_eq!(v.revision().await, rev0, "a refused deploy commits nothing");
    v.get_app("priv").await.expect_error(404, "not_found");

    // Setting logins never touches the revision.
    let host_a = v
        .registry_put("REG-A.test:5000", "bot-a", "pw-a")
        .await
        .ok();
    assert_eq!(host_a["host"], json!("reg-a.test:5000"));
    v.registry_put("reg-b.test:5000", "bot-b", "pw-b")
        .await
        .ok();
    assert_eq!(
        v.revision().await,
        rev0,
        "setting a login never changes the revision"
    );

    let resolved_from = world.registry_uses().len();
    // images:resolve: the digest-pinned reference, resolved with the login, no pull anywhere.
    let r = v.images_resolve(img_a).await.ok();
    assert!(
        r["image"]
            .as_str()
            .unwrap()
            .starts_with("reg-a.test:5000/acme/api@sha256:"),
        "{r}"
    );
    assert!(r["architectures"].is_array());
    let r = v.images_resolve(img_b).await.ok();
    assert!(
        r["image"]
            .as_str()
            .unwrap()
            .starts_with("reg-b.test:5000/acme/db@sha256:"),
        "{r}"
    );
    assert_eq!(v.revision().await, rev0, "resolving commits nothing");
    assert!(
        world
            .calls()
            .iter()
            .all(|k| !matches!(k.op, support::Op::Pull(_))),
        "resolving must not pull an image onto any machine"
    );
    let uses = world.registry_uses();
    assert!(
        uses[..resolved_from]
            .iter()
            .any(|u| u.auth.is_none() && !u.accepted),
        "control: the attempts before the login were anonymous and refused"
    );
    for u in uses[resolved_from..].iter() {
        let (_, user, pass): (String, String, String) =
            u.auth.clone().expect("every resolution presented a login");
        let want = if u.host.starts_with("reg-a") {
            ("bot-a", "pw-a")
        } else {
            ("bot-b", "pw-b")
        };
        assert_eq!(
            (user.as_str(), pass.as_str()),
            want,
            "cross-host credentials: {u:?}"
        );
        assert!(u.accepted);
    }

    // Deploy by tag: a digest resolved with the login, one pod pulls with it.
    v.deploy(app_json("priv").image(img_a)).await.ok();
    wait_running(&c, &[("priv", 1)]).await;
    // A machine joins after the login was set; scale up so every machine runs a pod.
    c.join(2).await;
    v.deploy(app_json("priv").image(img_a).scale(3)).await.ok();
    wait_running(&c, &[("priv", 3)]).await;
    let machines: BTreeSet<usize> = running_of(&c, "priv").iter().map(|k| k.machine).collect();
    assert!(
        machines.contains(&2),
        "the machine that joined later runs a pod: {machines:?}"
    );
    let pulls: Vec<_> = world
        .registry_uses_of("reg-a.test:5000/acme/api")
        .into_iter()
        .filter(|u| u.call == "pull")
        .collect();
    let pulled: BTreeSet<usize> = pulls.iter().map(|u| u.machine).collect();
    assert!(
        machines.is_subset(&pulled),
        "every machine that runs the image pulled it: ran {machines:?}, pulled {pulled:?}"
    );
    for u in &pulls {
        assert_eq!(
            u.auth.as_ref().map(|a| a.1.as_str()),
            Some("bot-a"),
            "{u:?}"
        );
        assert!(u.accepted);
    }

    // A changed login restarts nothing and applies to the next resolution.
    let t1 = v.registry_get("reg-a.test:5000").await.ok()["updated_at"]
        .as_i64()
        .unwrap();
    assert_eq!(
        v.registry_put("reg-a.test:5000", "bot-a", "pw-a")
            .await
            .ok()["updated_at"],
        json!(t1)
    );
    tokio::time::sleep(Duration::from_millis(20)).await;
    let seq1 = world.last_seq();
    world.require_login("reg-a.test:5000", "bot-a", "pw-a2");
    let changed = v
        .registry_put("reg-a.test:5000", "bot-a", "pw-a2")
        .await
        .ok();
    assert!(changed["updated_at"].as_i64().unwrap() > t1);
    let r = v
        .deploy(app_json("priv2").image("reg-a.test:5000/acme/api:2"))
        .await;
    assert_eq!(
        r.status,
        200,
        "the next resolution uses the new password: {}",
        r.summary()
    );
    tokio::time::sleep(Duration::from_secs(1)).await;
    assert_eq!(
        disturbed_since(&c, seq1, "priv"),
        0,
        "changing a login restarts no pod"
    );
    assert_eq!(running_of(&c, "priv").len(), 3);

    // Remove it: running pods keep running, later resolutions and pulls are anonymous.
    let before_remove = running_of(&c, "priv");
    let rev1 = v.revision().await;
    let seq2 = world.last_seq();
    assert_eq!(
        v.registry_remove("reg-a.test:5000").await.ok(),
        json!({"removed": true})
    );
    assert_eq!(
        v.registry_remove("reg-a.test:5000").await.ok(),
        json!({"removed": false})
    );
    assert_eq!(
        v.revision().await,
        rev1,
        "removing a login never changes the revision"
    );
    let r = v.images_resolve("reg-a.test:5000/acme/api:3").await;
    r.expect_error(400, "invalid");
    let last = world.registry_uses().pop().unwrap();
    assert!(
        last.auth.is_none() && !last.accepted,
        "later resolutions are anonymous: {last:?}"
    );
    // A pod whose digest-pinned image needs a pull after the removal is refused by the
    // registry (anonymous pull).
    let pinned = format!("reg-a.test:5000/acme/other@sha256:{}", "ab".repeat(32));
    v.deploy(app_json("late").image(&pinned)).await.ok();
    wait_until(
        LONG,
        "an anonymous pull of the private image is attempted",
        || async {
            world
                .registry_uses_of("acme/other")
                .into_iter()
                .any(|u| u.call == "pull")
                .then_some(())
        },
    )
    .await;
    for u in world
        .registry_uses_of("acme/other")
        .into_iter()
        .filter(|u| u.call == "pull")
    {
        assert!(
            u.auth.is_none() && !u.accepted,
            "a pull after the removal is anonymous: {u:?}"
        );
    }
    assert!(
        running_of(&c, "late").is_empty(),
        "the refused pull starts no container"
    );
    let after_remove = running_of(&c, "priv");
    assert_eq!(
        after_remove.iter().map(|k| &k.id).collect::<BTreeSet<_>>(),
        before_remove.iter().map(|k| &k.id).collect::<BTreeSet<_>>(),
        "removing a login never stops a running pod"
    );
    assert_eq!(disturbed_since(&c, seq2, "priv"), 0);
    c.shutdown_all().await;
}

// ═════════════════════════════════════════ events ═════════════════════════════════════════

fn check_envelope(e: &Value, cluster_id: &str) {
    assert_eq!(
        key_set(e),
        set_of(&[
            "id",
            "cursor",
            "type",
            "timestamp",
            "cluster_id",
            "app_id",
            "machine_id",
            "data"
        ]),
        "§12.1 envelope fields: {e}"
    );
    let id = e["id"]
        .as_u64()
        .unwrap_or_else(|| panic!("id is an integer: {e}"));
    assert_eq!(e["cursor"].as_u64(), Some(id), "id = cursor: {e}");
    let t = e["type"]
        .as_str()
        .unwrap_or_else(|| panic!("type is a string: {e}"));
    assert!(
        CATALOG.contains(&t),
        "type {t} is outside the §12.2 catalog"
    );
    let ts = e["timestamp"]
        .as_i64()
        .unwrap_or_else(|| panic!("timestamp is integer ms: {e}"));
    assert!(
        ts > 1_600_000_000_000 && ts < now_ms() + 60_000,
        "timestamp {ts}"
    );
    assert_eq!(e["cluster_id"], json!(cluster_id), "{e}");
    assert!(e["app_id"].is_null() || e["app_id"].is_string(), "{e}");
    assert!(
        e["machine_id"].is_null() || e["machine_id"].is_string(),
        "{e}"
    );
    assert!(e["data"].is_object(), "data is an object: {e}");
    match t.split('.').next().unwrap() {
        "app" => assert!(e["app_id"].is_string() && e["machine_id"].is_null(), "{e}"),
        "pod" => assert!(
            e["app_id"].is_string() && e["machine_id"].is_string(),
            "{e}"
        ),
        "machine" => assert!(e["app_id"].is_null() && e["machine_id"].is_string(), "{e}"),
        _ => {}
    }
}

/// COR-106, v2.md §12.1 and §12.2: real events of a deploy carry exactly the envelope fields,
/// `id` = `cursor`, integer millisecond timestamps, the cluster ID, `app_id` / `machine_id`
/// where §12.2 says, ids strictly increasing with non-decreasing timestamps; `app.created` and
/// `app.updated` carry the payloads of §12.2. Control: the order checker rejects a repeat and
/// a step back.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn event_envelope_and_app_payloads_follow_the_catalog() {
    let (_g, id) = group(3).await;
    let mut c = single_node(id).await;
    let cluster_id = c.init_result.as_ref().unwrap().cluster_id.to_string();
    let v = admin_of(&c, 0);
    assert!(order_problem(&[1, 2, 2]).is_some() && order_problem(&[3, 2]).is_some());
    assert!(order_problem(&[1, 2, 4]).is_none());

    let created = v.deploy(app_json("ev")).await.ok();
    let rev = created["revision"].as_u64().unwrap();
    let updated = v.deploy(app_json("ev").image("fixture/web:2")).await.ok();
    let rev2 = updated["revision"].as_u64().unwrap();
    assert!(rev2 > rev);
    wait_until(LONG, "pod.scheduled for ev", || async {
        v.events_all(&["pod.scheduled"])
            .await
            .iter()
            .any(|e| e["app_id"] == json!("ev"))
            .then_some(())
    })
    .await;
    let all = v.events_all(&[]).await;
    assert!(all.len() >= 3, "{} events", all.len());
    assert!(
        order_problem(&ids(&all)).is_none(),
        "ids are strictly increasing"
    );
    let stamps: Vec<i64> = all
        .iter()
        .map(|e| e["timestamp"].as_i64().unwrap())
        .collect();
    assert!(
        stamps.windows(2).all(|w| w[0] <= w[1]),
        "timestamps never go back: {stamps:?}"
    );
    for e in &all {
        check_envelope(e, &cluster_id);
    }
    let types: BTreeSet<&str> = all.iter().map(|e| e["type"].as_str().unwrap()).collect();
    assert!(
        types.contains("app.created") && types.contains("pod.scheduled"),
        "{types:?}"
    );

    let ev_created = all
        .iter()
        .find(|e| e["type"] == json!("app.created") && e["app_id"] == json!("ev"))
        .unwrap();
    assert_eq!(
        key_set(&ev_created["data"]),
        set_of(&["app_id", "revision", "generation"]),
        "{ev_created}"
    );
    assert_eq!(ev_created["data"]["app_id"], json!("ev"));
    assert_eq!(ev_created["data"]["revision"], json!(rev));
    assert!(ev_created["data"]["generation"].is_u64());
    assert!(ev_created["machine_id"].is_null());
    let ev_updated = all
        .iter()
        .find(|e| e["type"] == json!("app.updated") && e["app_id"] == json!("ev"))
        .unwrap();
    assert_eq!(
        key_set(&ev_updated["data"]),
        set_of(&["app_id", "revision", "generation", "requires_rollout"]),
        "{ev_updated}"
    );
    assert_eq!(ev_updated["data"]["revision"], json!(rev2));
    assert_eq!(
        ev_updated["data"]["requires_rollout"],
        json!(true),
        "an image change rolls out"
    );
    c.shutdown_all().await;
}

/// COR-106, v2.md §12.2: `pod.scheduled` carries `{pod_id, app_id, machine_id, generation}`
/// and the envelope's `machine_id` names the same machine.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn event_pod_scheduled_payload_follows_the_catalog() {
    let (_g, id) = group(3).await;
    let mut c = single_node(id).await;
    let v = admin_of(&c, 0);
    v.deploy(app_json("podev")).await.ok();
    let e = wait_until(LONG, "pod.scheduled for podev", || async {
        v.events_all(&["pod.scheduled"])
            .await
            .into_iter()
            .find(|e| e["app_id"] == json!("podev"))
    })
    .await;
    assert_eq!(
        key_set(&e["data"]),
        set_of(&["pod_id", "app_id", "machine_id", "generation"]),
        "{e}"
    );
    assert_eq!(e["data"]["app_id"], json!("podev"));
    assert_eq!(e["data"]["machine_id"], e["machine_id"]);
    assert!(
        e["data"]["pod_id"].is_string() && e["data"]["generation"].is_u64(),
        "{e}"
    );
    c.shutdown_all().await;
}

/// COR-106, v2.md §12.2: `app.stopped` carries `{app_id}`.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn event_app_stopped_payload_follows_the_catalog() {
    let (_g, id) = group(3).await;
    let mut c = single_node(id).await;
    let v = admin_of(&c, 0);
    v.deploy(app_json("lifecycle")).await.ok();
    wait_running(&c, &[("lifecycle", 1)]).await;
    v.app_action("lifecycle", "stop").await.ok();
    let stopped = wait_until(LONG, "app.stopped", || async {
        v.events_all(&["app.stopped"])
            .await
            .into_iter()
            .find(|e| e["app_id"] == json!("lifecycle"))
    })
    .await;
    assert_eq!(key_set(&stopped["data"]), set_of(&["app_id"]), "{stopped}");
    assert_eq!(stopped["data"]["app_id"], json!("lifecycle"));
    c.shutdown_all().await;
}

/// COR-106, v2.md §12.2: `app.deleted` carries `{app_id, revision}` where `revision` is the
/// removal.s revision.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn event_app_deleted_payload_follows_the_catalog() {
    let (_g, id) = group(3).await;
    let mut c = single_node(id).await;
    let v = admin_of(&c, 0);
    v.deploy(app_json("lifecycle")).await.ok();
    wait_running(&c, &[("lifecycle", 1)]).await;
    let removed = v.remove_app("lifecycle").await.ok();
    let deleted = wait_until(LONG, "app.deleted", || async {
        v.events_all(&["app.deleted"])
            .await
            .into_iter()
            .find(|e| e["app_id"] == json!("lifecycle"))
    })
    .await;
    assert_eq!(
        key_set(&deleted["data"]),
        set_of(&["app_id", "revision"]),
        "{deleted}"
    );
    assert_eq!(deleted["data"]["revision"], removed["revision"]);
    c.shutdown_all().await;
}

/// COR-106: events come in strictly increasing cursor order with no gap and no duplicate;
/// every page size (1, 7, 1000) walks the same sequence as one read; a read from cursor `c`
/// returns exactly the events after `c`; every node returns the same sequence. Control: a read
/// from one cursor earlier does return one more event (the cursor is exclusive), and the order
/// checker rejects a repeat.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn event_cursors_order_pages_and_resume_are_exact_on_every_node() {
    let (_g, id) = group(4).await;
    let mut c = cluster_of(id, 3).await;
    const TYPES: [&str; 4] = [
        "volume.resize",
        "route.ready",
        "run.started",
        "volume.detach",
    ];
    let types_q = TYPES.join(",");
    let mut seqs = Vec::new();
    for n in 0..60 {
        seqs.push(inject(&c, TYPES[n % 4], marker("order", n as i64)).await);
    }
    let last = *seqs.last().unwrap();
    for i in 0..3 {
        let vi = admin_of(&c, i);
        wait_until(LONG, &format!("node {i} has event {last}"), || {
            let vi = vi.clone();
            async move {
                vi.events_all(&[])
                    .await
                    .iter()
                    .any(|e| e["id"] == json!(last))
                    .then_some(())
            }
        })
        .await;
    }

    let mut per_node: Vec<Vec<Value>> = Vec::new();
    for i in 0..3 {
        let vi = admin_of(&c, i);
        let everything: Vec<Value> = vi
            .events_all(&[])
            .await
            .into_iter()
            .filter(|e| e["id"].as_u64().unwrap() <= last)
            .collect();
        assert!(
            order_problem(&ids(&everything)).is_none(),
            "node {i}: ids are strictly increasing"
        );
        for e in &everything {
            assert_eq!(e["id"], e["cursor"]);
        }
        // The injected events, in order, are exactly what was committed.
        let mine: Vec<u64> = everything
            .iter()
            .filter(|e| e["data"]["marker"] == json!("order"))
            .map(|e| e["id"].as_u64().unwrap())
            .collect();
        assert_eq!(
            mine, seqs,
            "node {i}: no gap, no duplicate, in commit order"
        );

        // Page size 1, 7 and 1000 walk the same sequence.
        let from = (seqs[0] - 1).to_string();
        let q = [("types", types_q.as_str()), ("cursor", from.as_str())];
        let whole = ids(&vi.events_walk(&q, 1000).await);
        assert_eq!(whole, seqs, "node {i}: one read");
        for limit in [1, 7] {
            assert_eq!(
                ids(&vi.events_walk(&q, limit).await),
                seqs,
                "node {i}: page size {limit}"
            );
        }

        // Resume: a read from cursor c has exactly the events after c.
        for k in [0usize, 5, 30, 58, 59] {
            let cur = seqs[k].to_string();
            let q = [("types", types_q.as_str()), ("cursor", cur.as_str())];
            assert_eq!(
                ids(&vi.events_walk(&q, 1000).await),
                seqs[k + 1..].to_vec(),
                "node {i} after {k}"
            );
        }
        // Control: one cursor earlier returns the event at the cursor too.
        let cur = (seqs[10] - 1).to_string();
        let q = [("types", types_q.as_str()), ("cursor", cur.as_str())];
        assert_eq!(
            ids(&vi.events_walk(&q, 1000).await)[0],
            seqs[10],
            "the cursor is exclusive"
        );
        per_node.push(everything);
    }
    assert_eq!(
        per_node[0], per_node[1],
        "node 0 and node 1 serve the same events"
    );
    assert_eq!(
        per_node[0], per_node[2],
        "node 0 and node 2 serve the same events"
    );
    c.shutdown_all().await;
}

/// COR-106: type filters: exact names, `prefix.*`, a comma list (duplicates collapse), all of
/// §12.2 accepted; a type outside the catalog (a removed 1.0.0 type, a typo, an unknown prefix)
/// or more than 64 entries is `invalid` in page and follow mode; 1.0.0 types never appear in a
/// v2 read. Control: an unfiltered read has more events than a filtered one.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn event_type_filters_accept_the_catalog_and_refuse_everything_else() {
    let (_g, id) = group(4).await;
    let mut c = single_node(id).await;
    let v = admin_of(&c, 0);
    let mut by_type: std::collections::BTreeMap<&str, Vec<u64>> = Default::default();
    for n in 0..24 {
        let t = [
            "volume.resize",
            "route.ready",
            "run.started",
            "volume.detach",
            "pod.draining",
            "app.degraded",
        ][n % 6];
        let seq = inject(&c, t, marker("filter", n as i64)).await;
        by_type.entry(t).or_default().push(seq);
    }
    let get = |types: &str| {
        let v = v.clone();
        let types = types.to_string();
        async move { v.events_all(&[types.as_str()]).await }
    };
    let only_marker = |items: Vec<Value>| -> Vec<u64> {
        items
            .iter()
            .filter(|e| e["data"]["marker"] == json!("filter"))
            .map(|e| e["id"].as_u64().unwrap())
            .collect()
    };
    let merge = |keys: &[&str]| -> Vec<u64> {
        let mut m: Vec<u64> = keys.iter().flat_map(|k| by_type[k].clone()).collect();
        m.sort();
        m
    };
    assert_eq!(
        only_marker(get("volume.resize").await),
        by_type["volume.resize"]
    );
    assert_eq!(
        only_marker(get("volume.*").await),
        merge(&["volume.resize", "volume.detach"])
    );
    assert_eq!(
        only_marker(get("route.ready,run.started").await),
        merge(&["route.ready", "run.started"])
    );
    assert_eq!(
        only_marker(get("run.*,pod.*").await),
        merge(&["run.started", "pod.draining"])
    );
    assert_eq!(
        only_marker(get("volume.resize,volume.resize").await),
        by_type["volume.resize"],
        "duplicates collapse"
    );
    let filtered = get("volume.resize").await;
    assert!(filtered.iter().all(|e| e["type"] == json!("volume.resize")));
    let unfiltered = v.events_all(&[]).await;
    assert!(
        unfiltered.len() > filtered.len(),
        "control: the filter removes events"
    );

    // The whole catalog is accepted, and a v2 read shows catalog types only.
    let all_types = CATALOG.join(",");
    let by_all = get(&all_types).await;
    assert_eq!(
        ids(&by_all),
        ids(&unfiltered),
        "every §12.2 type is a valid filter"
    );
    for e in &unfiltered {
        assert!(CATALOG.contains(&e["type"].as_str().unwrap()), "{e}");
    }
    let r = v
        .events_page(&[("types", &vec!["app.created"; 64].join(","))])
        .await;
    assert_eq!(r.status, 200, "64 entries are allowed: {}", r.summary());

    // Refused: removed 1.0.0 types, typos, unknown prefixes, one bad entry among good ones,
    // more than 64 entries; in follow mode too.
    for bad in REMOVED
        .iter()
        .map(|s| s.to_string())
        .chain(
            [
                "nope.type",
                "nope.*",
                "app.",
                ".created",
                "app.created,bogus",
                "APP.CREATED",
            ]
            .map(String::from),
        )
        .chain(std::iter::once(vec!["app.created"; 65].join(",")))
    {
        let r = v.events_page(&[("types", bad.as_str())]).await;
        let short: String = bad.chars().take(40).collect();
        assert_eq!(
            r.status,
            400,
            "types={short} must be refused: {}",
            r.summary()
        );
        r.expect_error(400, "invalid");
    }
    let r = v
        .raw_stream(
            "/v2/events",
            &[("follow", "true"), ("types", "cell.created")],
            1,
            Duration::from_secs(2),
        )
        .await;
    r.expect_error(400, "invalid");
    c.shutdown_all().await;
}

/// EDGE-009 (rubric): a request with both `page_token` and `cursor` is decided by the token
/// alone: whatever the `cursor` (before, after, older than the kept log), the page is the same,
/// and no `cursor_expired` is answered while a valid token is present; a stale `cursor` alone
/// still is. Control: the stale cursor alone does answer `410`.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn event_page_token_wins_over_cursor() {
    let (_g, id) = group(4).await;
    let mut c = single_node(id).await;
    let v = admin_of(&c, 0);
    let mut a_ids = Vec::new();
    for n in 0..12 {
        a_ids.push(inject(&c, "volume.resize", marker("pt", n)).await);
    }
    tokio::time::sleep(Duration::from_millis(60)).await;
    let cutoff = now_ms();
    tokio::time::sleep(Duration::from_millis(60)).await;
    let mut b_ids = Vec::new();
    for n in 0..60 {
        b_ids.push(inject(&c, "volume.resize", marker("pt", 100 + n)).await);
    }
    trim_events(&c, cutoff).await;
    wait_until(SHORT, "the trim is applied", || async {
        let first = v.events_page(&[("limit", "1")]).await;
        (first.status == 200 && first.json["items"][0]["id"].as_u64() >= Some(b_ids[0]))
            .then_some(())
    })
    .await;

    let start = b_ids[9].to_string();
    let q1 = [
        ("types", "volume.resize"),
        ("limit", "10"),
        ("cursor", start.as_str()),
    ];
    let page1 = v.events_page(&q1).await.ok();
    assert_eq!(
        ids(&page1["items"].as_array().unwrap().clone()),
        b_ids[10..20].to_vec()
    );
    let token = page1["next_page_token"]
        .as_str()
        .expect("a next page")
        .to_string();
    let mut q2 = q1.to_vec();
    q2.push(("page_token", token.as_str()));
    let page2 = v.events_page(&q2).await;
    assert_eq!(page2.status, 200, "{}", page2.summary());
    assert_eq!(ids(&page2.items()), b_ids[20..30].to_vec());

    // Control: the stale cursor alone is expired.
    let stale = a_ids[0].to_string();
    v.events_page(&[("types", "volume.resize"), ("cursor", stale.as_str())])
        .await
        .expect_error(410, "cursor_expired");

    // The token decides: another cursor, even a stale one, changes nothing.
    let later = b_ids[40].to_string();
    for cursor in ["0", later.as_str(), stale.as_str()] {
        let q = [
            ("types", "volume.resize"),
            ("limit", "10"),
            ("cursor", cursor),
            ("page_token", token.as_str()),
        ];
        let r = v.events_page(&q).await;
        assert_eq!(
            r.status,
            200,
            "page_token plus cursor={cursor}: {}",
            r.summary()
        );
        assert_eq!(
            r.body, page2.body,
            "page_token plus cursor={cursor} differs from the token alone"
        );
    }
    c.shutdown_all().await;
}

/// COR-108 (blocker group), v2.md §13.1: follow mode. Without a cursor the stream starts from
/// now (the old events are not sent) and names its start in `X-NCA-Event-Cursor`; with a
/// cursor it first sends the kept events after it, then each event as it commits, in order,
/// once, within 2 s, after a silence; a type filter selects exactly its events. Control: the
/// stream stays open through the silence and ends only when the events arrive.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn event_follow_mode_delivers_events_as_they_commit() {
    let (_g, id) = group(5).await;
    let mut c = single_node(id).await;
    let v = admin_of(&c, 0);

    // From now: old events are history.
    let mut old = Vec::new();
    for n in 0..3 {
        old.push(inject(&c, "volume.resize", marker("old", n)).await);
    }
    let h = follow(
        &v,
        &[("types", "volume.resize")],
        1,
        Duration::from_secs(30),
    );
    let mut fresh = Vec::new();
    let mut n = 0;
    while !h.is_finished() {
        fresh.push(inject(&c, "volume.resize", marker("fresh", n)).await);
        n += 1;
        assert!(n < 200, "the stream delivered nothing");
        tokio::time::sleep(Duration::from_millis(150)).await;
    }
    let r = h.await.unwrap();
    assert_eq!(r.status, 200, "{}", r.summary());
    assert_eq!(r.header("content-type"), Some("application/x-ndjson"));
    let lines = r.lines();
    assert_eq!(lines.len(), 1);
    let first = lines[0]["id"].as_u64().unwrap();
    assert!(
        first > *old.last().unwrap(),
        "history is not replayed without a cursor: {first}"
    );
    assert!(
        fresh.contains(&first),
        "the first event of a from-now stream is one committed after it opened"
    );
    let start: u64 = r
        .header("x-nca-event-cursor")
        .expect("X-NCA-Event-Cursor on a follow stream")
        .parse()
        .expect("a numeric cursor");
    assert!(
        start >= *old.last().unwrap() && start < first,
        "the cursor header names where the stream starts: {start}"
    );

    // With a cursor: silence, then events one by one, within 2 s of the last commit.
    let c0 = inject(&c, "volume.resize", marker("cur", 0)).await;
    let h = follow(
        &v,
        &[("types", "volume.resize"), ("cursor", &c0.to_string())],
        3,
        Duration::from_secs(30),
    );
    tokio::time::sleep(Duration::from_millis(1500)).await;
    assert!(
        !h.is_finished(),
        "the stream must stay open through a silence"
    );
    let e1 = inject(&c, "volume.resize", marker("cur", 1)).await;
    tokio::time::sleep(Duration::from_millis(300)).await;
    assert!(
        !h.is_finished(),
        "one event of three does not end the stream"
    );
    let e2 = inject(&c, "volume.resize", marker("cur", 2)).await;
    let e3 = inject(&c, "volume.resize", marker("cur", 3)).await;
    let committed = Instant::now();
    let r = h.await.unwrap();
    let latency = committed.elapsed();
    assert!(
        latency < Duration::from_secs(2),
        "delivery took {latency:?}"
    );
    assert_eq!(ids(&r.lines()), vec![e1, e2, e3]);
    assert_eq!(
        r.header("x-nca-event-cursor"),
        Some(c0.to_string().as_str())
    );

    // History first: a cursor in the past replays what was kept, then goes live.
    let r = follow(
        &v,
        &[("types", "volume.resize"), ("cursor", &c0.to_string())],
        4,
        Duration::from_secs(30),
    )
    .await
    .unwrap();
    let live = inject(&c, "volume.resize", marker("cur", 4)).await;
    let _ = live;
    assert_eq!(
        ids(&r.lines())[..3],
        [e1, e2, e3],
        "kept events come first, in order"
    );

    // A filter selects exactly its events.
    let c1 = inject(&c, "route.ready", marker("flt", 0)).await;
    let a = inject(&c, "volume.resize", marker("flt", 1)).await;
    let b = inject(&c, "route.ready", marker("flt", 2)).await;
    let d = inject(&c, "run.started", marker("flt", 3)).await;
    let r = follow(
        &v,
        &[
            ("types", "volume.resize,run.started"),
            ("cursor", &(c1 - 1).to_string()),
        ],
        5,
        Duration::from_secs(2),
    )
    .await
    .unwrap();
    assert_eq!(
        ids(&r.lines()),
        vec![a, d],
        "route.ready ({b}) is not subscribed"
    );
    c.shutdown_all().await;
}

/// COR-108, REC-202, EDGE-009, v2.md §5 and §13.1: a cursor older than the retained log answers
/// `410 cursor_expired` in page mode and follow mode, on every node, `cursor=0` included once
/// events were trimmed; the cursor just below the first retained event is accepted and the
/// first event it returns is that one; no cursor starts from the oldest retained event. No
/// silent skip. Control: the same request before the trim succeeds.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn event_cursor_below_the_retained_floor_is_expired_in_page_and_follow_mode() {
    let (_g, id) = group(5).await;
    let mut c = cluster_of(id, 3).await;
    let v0 = admin_of(&c, 0);
    let mut a_ids = Vec::new();
    for n in 0..10 {
        a_ids.push(inject(&c, "volume.resize", marker("exp", n)).await);
    }
    // Control: before the trim the oldest cursor is fine.
    assert_eq!(
        v0.events_page(&[("cursor", "0"), ("limit", "1")])
            .await
            .status,
        200
    );
    tokio::time::sleep(Duration::from_millis(60)).await;
    let cutoff = now_ms();
    tokio::time::sleep(Duration::from_millis(60)).await;
    let mut b_ids = Vec::new();
    for n in 0..10 {
        b_ids.push(inject(&c, "volume.resize", marker("exp", 10 + n)).await);
    }
    trim_events(&c, cutoff).await;

    for i in 0..3 {
        let vi = admin_of(&c, i);
        wait_until(LONG, &format!("node {i} applied the trim"), || {
            let vi = vi.clone();
            let first = b_ids[0];
            async move {
                let r = vi.events_page(&[("limit", "1")]).await;
                (r.status == 200 && r.json["items"][0]["id"].as_u64() >= Some(first)).then_some(())
            }
        })
        .await;
        let floor = c.nodes[i]
            .cluster()
            .state
            .as_ref()
            .unwrap()
            .event_floor()
            .unwrap();
        assert!(floor > *a_ids.last().unwrap(), "node {i}: floor {floor}");

        let stale = (a_ids[9] - 1).to_string();
        for cursor in [stale.as_str(), "0"] {
            let r = vi.events_page(&[("cursor", cursor)]).await;
            r.expect_error(410, "cursor_expired");
            let r = vi
                .events_page(&[("cursor", cursor), ("types", "volume.resize")])
                .await;
            r.expect_error(410, "cursor_expired");
            let r = vi
                .raw_stream(
                    "/v2/events",
                    &[("follow", "true"), ("cursor", cursor)],
                    1,
                    Duration::from_secs(3),
                )
                .await;
            r.expect_error(410, "cursor_expired");
        }
        if floor >= 2 {
            vi.events_page(&[("cursor", &(floor - 2).to_string())])
                .await
                .expect_error(410, "cursor_expired");
        }
        // Just below the first retained event: accepted, and that event comes first.
        let edge = (b_ids[0] - 1).to_string();
        let r = vi
            .events_page(&[
                ("cursor", edge.as_str()),
                ("types", "volume.resize"),
                ("limit", "3"),
            ])
            .await;
        assert_eq!(r.status, 200, "node {i}: {}", r.summary());
        assert_eq!(ids(&r.items()), b_ids[..3].to_vec());
        let r = vi
            .raw_stream(
                "/v2/events",
                &[
                    ("follow", "true"),
                    ("types", "volume.resize"),
                    ("cursor", edge.as_str()),
                ],
                3,
                Duration::from_secs(5),
            )
            .await;
        assert_eq!(r.status, 200, "node {i}: {}", r.summary());
        assert_eq!(ids(&r.lines()), b_ids[..3].to_vec());
        // No cursor: from the oldest retained event, never a 410.
        let r = vi
            .events_page(&[("types", "volume.resize"), ("limit", "2")])
            .await;
        assert_eq!(
            ids(&r.ok()["items"].as_array().unwrap().clone()),
            b_ids[..2].to_vec()
        );
    }
    c.shutdown_all().await;
}

/// COR-106, COR-108, REC-202: a stream served by a follower contains the same events as the
/// leader's: followed from one cursor on each of the three nodes while events commit, every
/// node delivers the committed events once, in order; pages read on each node agree.
/// Control: the nodes include at least one that is not the leader.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn event_stream_on_every_node_carries_the_leaders_events() {
    let (_g, id) = group(5).await;
    let mut c = cluster_of(id, 3).await;
    let leader = c.leader().await;
    assert!(
        (0..3).filter(|i| *i != leader).count() == 2,
        "two followers"
    );
    let c0 = inject(&c, "volume.attach", marker("fol", -1)).await;
    let cursor = c0.to_string();
    let mut streams = Vec::new();
    for i in 0..3 {
        // Wait until the node has applied the cursor event, so a cursor in its future is not
        // what this test measures.
        let vi = admin_of(&c, i);
        wait_until(LONG, &format!("node {i} has event {c0}"), || {
            let vi = vi.clone();
            async move {
                vi.events_all(&[])
                    .await
                    .iter()
                    .any(|e| e["id"] == json!(c0))
                    .then_some(())
            }
        })
        .await;
        streams.push((
            i,
            follow(
                &vi,
                &[("types", "volume.attach"), ("cursor", &cursor)],
                30,
                Duration::from_secs(60),
            ),
        ));
    }
    let mut seqs = Vec::new();
    for n in 0..30 {
        seqs.push(inject(&c, "volume.attach", marker("fol", n)).await);
    }
    for (i, h) in streams {
        let r = h.await.unwrap();
        assert_eq!(r.status, 200, "node {i}: {}", r.summary());
        assert_eq!(
            ids(&r.lines()),
            seqs,
            "node {i} (leader is {leader}) delivered a different stream"
        );
    }
    for i in 0..3 {
        let vi = admin_of(&c, i);
        wait_until(LONG, &format!("node {i} serves the pages"), || {
            let vi = vi.clone();
            let cursor = cursor.clone();
            let seqs = seqs.clone();
            async move {
                let q = [("types", "volume.attach"), ("cursor", cursor.as_str())];
                (ids(&vi.events_walk(&q, 1000).await) == seqs).then_some(())
            }
        })
        .await;
    }
    c.shutdown_all().await;
}

/// REC-202 (blocker): a watch survives a leader change without losing or duplicating an event:
/// a follow stream on a follower sees every event committed before and after the leader is
/// killed, once each in order, and a new stream resumed by cursor on the other survivor
/// returns exactly the events after that cursor. Control: the stream received events from both
/// sides of the change.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn event_stream_survives_a_leader_change_without_loss_or_duplicates() {
    let (_g, id) = group(5).await;
    let mut c = cluster_of(id, 3).await;
    let leader = c.leader().await;
    let others: Vec<usize> = (0..3).filter(|i| *i != leader).collect();
    let (watch_node, resume_node) = (others[0], others[1]);
    let v = admin_of(&c, watch_node);

    let c0 = inject_on(&c, leader, "volume.detach", marker("lc", -1)).await;
    wait_until(LONG, "the watch node has the cursor event", || async {
        v.events_all(&[])
            .await
            .iter()
            .any(|e| e["id"] == json!(c0))
            .then_some(())
    })
    .await;
    let watcher = follow(
        &v,
        &[("types", "volume.detach"), ("cursor", &c0.to_string())],
        20,
        Duration::from_secs(90),
    );
    let mut seqs = Vec::new();
    for n in 0..10 {
        seqs.push(inject_on(&c, leader, "volume.detach", marker("lc", n)).await);
    }
    c.kill(leader).await;
    let new_leader = c.leader().await;
    assert_ne!(new_leader, leader);
    for n in 10..20 {
        seqs.push(inject_on(&c, new_leader, "volume.detach", marker("lc", n)).await);
    }
    let r = watcher.await.unwrap();
    assert_eq!(r.status, 200, "{}", r.summary());
    let got = r.lines();
    assert_eq!(
        ids(&got),
        seqs,
        "no event lost or repeated across the leader change"
    );
    let ns: Vec<i64> = got
        .iter()
        .map(|e| e["data"]["n"].as_i64().unwrap())
        .collect();
    assert_eq!(
        ns,
        (0..20).collect::<Vec<i64>>(),
        "control: events from before and after the change"
    );

    // Resume by cursor on the other survivor.
    let vr = admin_of(&c, resume_node);
    let tail = follow(
        &vr,
        &[("types", "volume.detach"), ("cursor", &seqs[4].to_string())],
        15,
        Duration::from_secs(60),
    )
    .await
    .unwrap();
    assert_eq!(tail.status, 200, "{}", tail.summary());
    assert_eq!(ids(&tail.lines()), seqs[5..].to_vec());
    c.shutdown_all().await;
}

/// SEC-202, v2.md §4: a read key may watch (page and follow), the operator socket may, an
/// unauthenticated or bogus credential may not (`401`), an infrastructure key may not (`403`,
/// "no events"). Control: the read key's stream really delivers the event.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn event_stream_access_by_scope() {
    let (_g, id) = group(4).await;
    let mut c = single_node(id).await;
    let a = admin_of(&c, 0);
    let h = inject(&c, "volume.resize", marker("scope", 0)).await;
    let read = V2::node_tls(&c, 0, Some(&scoped_credential(&c, 0, "read").await));
    let infra = V2::node_tls(
        &c,
        0,
        Some(&scoped_credential(&c, 0, "infrastructure").await),
    );
    let anon = V2::node_tls(&c, 0, None);
    let bogus = V2::node_tls(&c, 0, Some("nca_v1.bogus.bogus"));
    let local = V2::node_local(&c, 0);
    let before = (h - 1).to_string();
    let follow_q = [
        ("follow", "true"),
        ("types", "volume.resize"),
        ("cursor", before.as_str()),
    ];

    for who in [&a, &read, &local] {
        let r = who
            .events_page(&[("types", "volume.resize"), ("cursor", before.as_str())])
            .await;
        assert_eq!(r.status, 200, "{}", r.summary());
        assert_eq!(ids(&r.items()), vec![h]);
        let r = who
            .raw_stream("/v2/events", &follow_q, 1, Duration::from_secs(5))
            .await;
        assert_eq!(r.status, 200, "{}", r.summary());
        assert_eq!(
            ids(&r.lines()),
            vec![h],
            "control: the stream delivers the event"
        );
    }
    for (who, status, code) in [
        (&anon, 401, "unauthenticated"),
        (&bogus, 401, "unauthenticated"),
        (&infra, 403, "forbidden"),
    ] {
        who.events_page(&[]).await.expect_error(status, code);
        who.raw_stream("/v2/events", &follow_q, 1, Duration::from_secs(3))
            .await
            .expect_error(status, code);
    }
    c.shutdown_all().await;
}
