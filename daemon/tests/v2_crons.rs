//! Crons and their runs through `/v2` (v2.md §7.3, §9 `CronRun`, §11.10, §12, §13.2; plan
//! `cluster/crons.md`, SDK-15). Rubric records are named in each test's doc comment; `[B]` marks
//! a record `docs/testing/BETA-BLOCKERS.md` lists as a launch blocker. Each test ends with its
//! negative control or says where it is.
//!
//! Helpers: `support/v2_crons.rs` (test ids 84-89: at most six clusters run at a time).
//!
//! # How long the file takes
//!
//! The daemon reads the wall clock and a cron expression has five fields, so a scheduled run is
//! only seen at a real minute boundary. Ten tests wait for boundaries (1.5 to 3.5 minutes each)
//! and run side by side in the six lanes; the rest take seconds, apart from the retention test
//! (about 100 runs one after another). Expect roughly seven to ten minutes for the file.
//!
//! # Decisions the plan leaves open (DECISIONS 25, 26 and 28; v2.md §7.3, §11.10)
//!
//! - A cron has no concurrency limit: every scheduled occurrence and every `trigger` is a run of
//!   its own, also while earlier runs of the cron are `pending` or `running`; each run has its
//!   own attempts, retries and timeout and none is stopped, skipped or failed because another
//!   one started. `DELETE /v2/crons/{id}` is `409` while any run is `pending` or `running`.
//! - A stopped app's crons keep their schedule; `crons.pause` is what holds a cron, and it holds
//!   scheduled occurrences only (a trigger still works, a running run goes on).
//! - Occurrences recorded more than 10 s late are skipped (that is how "missed" is decided).
//! - The newest 100 finished runs of a cron are kept; a `pending` or `running` run never is.
//! - Daylight saving (v2.md §7.3): a local time the clocks skip fires once at the first instant
//!   after the gap, a repeated one fires once at its first occurrence, and an expression whose
//!   minute or hour field is a wildcard follows real time.

#[path = "support/v2_crons.rs"]
mod crons;
mod support;

use crons::*;
use nabedra_container_apps::types::MachineId;
use serde_json::{Value, json};
use std::collections::BTreeSet;
use std::time::Duration;
use support::fakes::Op;
use support::v2::*;
use support::{wait_for, wait_until};

fn ms(n: u64) -> Duration {
    Duration::from_millis(n)
}

fn secs(n: u64) -> Duration {
    Duration::from_secs(n)
}

/// An app without a `port` (its pods become ready on the fake runtime), `cpu` cores.
fn svc_app(id: &str, cpu: f64) -> Value {
    let mut a = app_json(id).cpu(cpu).memory(32 * MIB);
    a.0["pod_spec"]
        .as_object_mut()
        .expect("pod_spec")
        .remove("port");
    a.build()
}

/// The `run_id`s of a list of runs, in order.
fn ids(runs: &[Value]) -> Vec<String> {
    runs.iter()
        .map(|r| r["id"].as_str().expect("run id").to_string())
        .collect()
}

// ═════════════════════════════════ declaration ═════════════════════════════════

/// COR-216 (declaration), v2.md §7.3, §8, §10.1, §11.10 [B]: a deploy creates; an identical
/// deploy (also with whitespace in the expression) is `unchanged`, appends a deployment record
/// and no revision; an interval is stored in its largest exact unit; a changed one is `updated`
/// with the diff and one revision; plain env values are redacted. Negative control: the changed
/// deploy moves the revision, which the no-op deploys must not.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cron_deploy_creates_then_identical_is_unchanged_then_updated() {
    let f = Fleet::single().await;
    let api = f.api();
    let r0 = api.revision().await;

    let spec = cron_json("report")
        .schedule("0 3 * * *")
        .timezone("Europe/Madrid")
        .retries(2)
        .timeout_ms(3_600_000)
        .label("team", "data")
        .env("MODE", "plain-secret-looking-value");
    let r = api.cron_put(spec.clone()).await;
    assert_eq!(r.status, 200, "{}", r.summary());
    let d1 = r.json.clone();
    assert_eq!(d1["kind"], "cron", "{d1}");
    assert_eq!(d1["resource_id"], "report");
    assert_eq!(d1["app_id"], Value::Null);
    assert_eq!(d1["action"], "created");
    assert_eq!(d1["revision"], json!(r0 + 1));
    assert!(
        d1["id"].as_str().is_some_and(|s| s.starts_with("d-")),
        "{d1}"
    );
    let changes = d1["changes"].as_array().expect("changes");
    assert_eq!(changes.len(), 1, "{d1}");
    assert_eq!(changes[0]["action"], "create");
    assert_eq!(changes[0]["kind"], "cron");
    assert_eq!(changes[0]["resource_id"], "report");
    assert!(
        changes[0]["diff"]
            .as_object()
            .is_some_and(|d| !d.is_empty()),
        "a create lists its fields: {d1}"
    );
    assert!(
        !r.text().contains("plain-secret-looking-value"),
        "a plain env value must be redacted in the deployment: {}",
        r.text()
    );

    // identical, and the same expression with extra blanks: no-op
    for body in [
        spec.clone().build(),
        spec.clone().schedule("0  3  *  *  *").build(),
    ] {
        let d = api.cron_put(body).await.ok();
        assert_eq!(d["action"], "unchanged", "{d}");
        assert_eq!(d["revision"], d1["revision"], "a no-op keeps the revision");
        assert_eq!(d["changes"], json!([]));
        assert_ne!(
            d["id"], d1["id"],
            "every deploy appends a deployment record"
        );
        let st = api.deployment_status(d["id"].as_str().unwrap()).await.ok();
        assert_eq!(st["state"], "ready", "{st}");
        assert_eq!(st["apps"], json!([]));
    }
    assert_eq!(api.revision().await, r0 + 1, "no-ops committed no revision");

    // changed: updated, one revision, the diff names the field (the control)
    let d3 = api.cron_deploy(spec.clone().retries(3)).await;
    assert_eq!(d3["action"], "updated", "{d3}");
    assert_eq!(d3["revision"], json!(r0 + 2));
    assert_eq!(d3["changes"][0]["action"], "update");
    assert_eq!(
        d3["changes"][0]["diff"]["retries"],
        json!({"before": 2, "after": 3}),
        "{d3}"
    );
    assert_eq!(api.revision().await, r0 + 2);

    // get: every field, defaults filled
    let got = api.cron_get("report").await.ok();
    assert_eq!(got["cron_id"], "report");
    assert_eq!(got["schedule"], "0 3 * * *");
    assert_eq!(got["timezone"], "Europe/Madrid");
    assert_eq!(got["app_id"], Value::Null);
    assert_eq!(got["retries"], 3);
    assert_eq!(got["timeout"], 3_600_000);
    assert_eq!(got["labels"], json!({"team": "data"}));
    assert_eq!(got["pod_spec"]["image"], "docker.io/fixture/report:1");
    assert!(got["pod_spec"].get("health").is_some(), "{got}");

    // an interval is kept in its largest exact unit; the same value written so is a no-op
    let i1 = api.cron_deploy(cron_json("ival").schedule("300s")).await;
    assert_eq!(i1["action"], "created");
    assert_eq!(api.cron_get("ival").await.ok()["schedule"], "5m");
    let i2 = api.cron_deploy(cron_json("ival").schedule("5m")).await;
    assert_eq!(i2["action"], "unchanged", "{i2}");

    // list: by ID ascending, paginated
    let all = api.crons_list().await;
    let listed: Vec<&str> = all.iter().map(|c| c["cron_id"].as_str().unwrap()).collect();
    assert_eq!(listed, ["ival", "report"]);
    let page = api
        .call("GET", "/v2/crons")
        .query("limit", "1")
        .send()
        .await
        .ok();
    assert_eq!(page["items"].as_array().unwrap().len(), 1);
    assert!(page["next_page_token"].is_string(), "{page}");
    f.shutdown().await;
}

/// COR-216 (invalid forms), v2.md §5, §7.3 [B]: each invalid declaration is `400 invalid`
/// with the documented path and commits nothing (no cron, no revision). Negative control: the
/// untouched base declaration of the table is accepted.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cron_validation_table_rejects_with_a_path_and_commits_nothing() {
    let f = Fleet::single().await;
    let api = f.api();
    let r0 = api.revision().await;
    let base = || cron_json("v");

    let cases: Vec<(&str, Value, Option<&str>)> = vec![
        (
            "four-field expression",
            base().schedule("* * * *").build(),
            Some("schedule"),
        ),
        (
            "minute out of range",
            base().schedule("61 * * * *").build(),
            Some("schedule"),
        ),
        (
            "interval under 1m",
            base().schedule("30s").build(),
            Some("schedule"),
        ),
        (
            "zero interval",
            base().schedule("0m").build(),
            Some("schedule"),
        ),
        (
            "not a schedule",
            base().schedule("banana").build(),
            Some("schedule"),
        ),
        (
            "timezone with an interval",
            base().schedule("5m").timezone("Europe/Madrid").build(),
            Some("timezone"),
        ),
        (
            "unknown timezone",
            base().schedule("0 3 * * *").timezone("Mars/Base").build(),
            Some("timezone"),
        ),
        (
            "timezone without a schedule",
            base().timezone("Europe/Madrid").build(),
            Some("timezone"),
        ),
        ("unknown app_id", base().app("nope").build(), Some("app_id")),
        (
            "missing secret",
            base().env_secret("TOKEN", "no-such-secret").build(),
            Some("pod_spec.env[\"TOKEN\"]"),
        ),
        (
            "timeout zero",
            base().timeout_ms(0).build(),
            Some("timeout"),
        ),
        (
            "memory below 6Mi",
            base().memory(1).build(),
            Some("pod_spec.memory"),
        ),
        (
            "unknown field",
            base().set("concurrency", json!("allow")).build(),
            None,
        ),
    ];
    for (name, body, path) in cases {
        let r = api.put("/v2/crons/v", body).await;
        let e = r.expect_error(400, "invalid");
        if let Some(p) = path {
            assert_eq!(e.path.as_deref(), Some(p), "{name}: {}", r.summary());
            assert!(
                e.message.contains(p),
                "{name}: message names the path: {e:?}"
            );
        }
        assert_eq!(
            api.cron_get("v").await.status,
            404,
            "{name}: nothing was committed"
        );
    }
    // the cron ID of the body must be the one of the path
    let r = api.put("/v2/crons/v", cron_json("w").build()).await;
    assert_eq!(
        r.expect_error(400, "invalid").path.as_deref(),
        Some("cron_id")
    );
    assert!(api.crons_list().await.is_empty());
    assert_eq!(
        api.revision().await,
        r0,
        "an invalid deploy moves no revision"
    );

    // control: the base itself is valid
    api.cron_deploy(base()).await;
    assert_eq!(api.cron_get("v").await.status, 200);
    f.shutdown().await;
}

/// v2.md §1 (CAS), §10.3, §11.10: a stale `expected_revision` is `409 conflict` for deploy and
/// remove and applies nothing; the current one is accepted. Negative control: the same calls
/// with the current revision succeed.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cron_stale_expected_revision_is_conflict() {
    let f = Fleet::single().await;
    let api = f.api();
    let r = api.revision().await;
    let stale = api
        .call("PUT", "/v2/crons/cas")
        .json(cron_json("cas").build())
        .if_match(r + 5)
        .send()
        .await;
    stale.expect_error(409, "conflict");
    assert_eq!(api.cron_get("cas").await.status, 404, "nothing applied");
    assert_eq!(api.revision().await, r);

    let ok = api
        .call("PUT", "/v2/crons/cas")
        .json(cron_json("cas").build())
        .if_match(r)
        .send()
        .await
        .ok();
    assert_eq!(ok["action"], "created");

    // the revision moved: the old one is stale for remove, the new one removes
    let old = api.call("DELETE", "/v2/crons/cas").if_match(r).send().await;
    old.expect_error(409, "conflict");
    assert_eq!(api.cron_get("cas").await.status, 200, "still there");
    let now = api.revision().await;
    let gone = api
        .call("DELETE", "/v2/crons/cas")
        .if_match(now)
        .send()
        .await
        .ok();
    assert_eq!(gone["removed"], true);
    f.shutdown().await;
}

/// v2.md §11.10: `remove` is idempotent (a missing cron answers `removed: false` at the same
/// revision) and refuses with `409` while a run is `pending` or `running`; once the run is
/// cancelled the cron and its runs go. Negative control: the removal that was refused succeeds
/// after the cancel.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cron_remove_is_idempotent_and_refused_while_a_run_is_active() {
    let f = Fleet::single().await;
    let api = f.api();
    api.cron_deploy(cron_json("rm")).await;
    let r1 = api.revision().await;

    let gone = api.cron_delete("rm").await.ok();
    assert_eq!(gone["removed"], true);
    assert_eq!(gone["revision"], json!(r1 + 1));
    let again = api.cron_delete("rm").await.ok();
    assert_eq!(again["removed"], false, "{again}");
    assert_eq!(
        again["revision"],
        json!(r1 + 1),
        "a missing cron moves no revision"
    );
    assert_eq!(api.cron_get("rm").await.status, 404);

    // a running run blocks the removal
    api.cron_deploy(cron_json("rm")).await;
    let run = api.trigger_ok("rm").await;
    let id = run["id"].as_str().unwrap().to_string();
    api.wait_run(&id, "running", 20).await;
    let rev = api.revision().await;
    api.cron_delete("rm").await.expect_error(409, "conflict");
    assert_eq!(api.revision().await, rev);
    assert_eq!(api.cron_get("rm").await.status, 200);

    api.run_cancel(&id).await.ok();
    api.wait_run(&id, "cancelled", 20).await;
    let rm = api.cron_delete("rm").await.ok();
    assert_eq!(rm["removed"], true, "{rm}");
    assert_eq!(api.run_get(&id).await.status, 404, "its runs go with it");
    api.get("/v2/runs?cron_id=rm")
        .await
        .expect_error(404, "not_found");
    f.shutdown().await;
}

/// COR-217 (image half), v2.md §8 "Image pinning" [B]: the image is pinned to a digest at
/// deploy; a moved tag changes nothing (an identical redeploy is `unchanged`, the next run
/// still uses the old digest) until `refresh_images=true`, which is `updated` with a
/// `resolved_images` diff, and the next run uses the new digest and a newer revision.
/// Negative control: the three digests compared differ, so the check cannot pass by default.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cron_image_is_pinned_until_refresh() {
    let f = Fleet::single().await;
    let api = f.api();
    let w = f.world();
    let a = format!("sha256:{}", "a".repeat(64));
    let b = format!("sha256:{}", "b".repeat(64));
    w.set_tag("docker.io/fixture/pin:1", &a);
    exit_when(&w, "pin", 0, ms(200));

    let d1 = api.cron_deploy(cron_json("pin")).await;
    let rev1 = d1["revision"].as_u64().unwrap();
    let r1 = api.trigger_ok("pin").await;
    let r1id = r1["id"].as_str().unwrap();
    api.wait_terminal(r1id, 30).await;
    let c1 = run_containers(&w, r1id);
    assert_eq!(c1.len(), 1);
    assert!(c1[0].spec.image.0.contains(&a), "{}", c1[0].spec.image.0);

    // the registry moves the tag: nothing changes
    w.set_tag("docker.io/fixture/pin:1", &b);
    let same = api.cron_deploy(cron_json("pin")).await;
    assert_eq!(same["action"], "unchanged", "{same}");
    let r2 = api.trigger_ok("pin").await;
    let r2id = r2["id"].as_str().unwrap();
    api.wait_terminal(r2id, 30).await;
    let c2 = run_containers(&w, r2id);
    assert!(
        c2[0].spec.image.0.contains(&a),
        "a moved tag must not change a deployed cron: {}",
        c2[0].spec.image.0
    );

    // the documented refresh
    let up = api.cron_refresh(cron_json("pin")).await.ok();
    assert_eq!(up["action"], "updated", "{up}");
    let rev2 = up["revision"].as_u64().unwrap();
    assert!(rev2 > rev1);
    assert!(
        up["changes"][0]["diff"]
            .as_object()
            .unwrap()
            .keys()
            .any(|k| k.starts_with("resolved_images")),
        "{up}"
    );
    let r3 = api.trigger_ok("pin").await;
    let r3id = r3["id"].as_str().unwrap();
    api.wait_terminal(r3id, 30).await;
    let c3 = run_containers(&w, r3id);
    assert!(c3[0].spec.image.0.contains(&b), "{}", c3[0].spec.image.0);
    assert_eq!(api.run_get(r3id).await.json["revision"], json!(rev2));
    assert_eq!(api.run_get(r1id).await.json["revision"], json!(rev1));
    assert_ne!(a, b);
    f.shutdown().await;
}

// ═════════════════════════════════ trigger and runs ═════════════════════════════════

/// COR-092, COR-101 [B]: a manual run of a cron with no schedule and of one whose next
/// occurrence is far away starts at once; the answer is `201` with a pending run of attempt 1;
/// the state only moves pending, running, succeeded; timestamps are ordered; the container is
/// removed; the run is listed. Negative control: the states polled every 20 ms include
/// `running` (non-vacuous) and the final body does not change afterwards.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn manual_run_goes_pending_running_succeeded_and_stays_so() {
    let f = Fleet::single().await;
    let api = f.api();
    let w = f.world();
    exit_when(&w, "job", 0, ms(1500));
    exit_when(&w, "far", 0, ms(300));
    let rev = api.cron_deploy(cron_json("job")).await["revision"]
        .as_u64()
        .unwrap();
    api.cron_deploy(cron_json("far").schedule("0 0 1 1 *"))
        .await;

    let t0 = now();
    let run = api.trigger_ok("job").await;
    assert_run_shape(&run);
    assert_eq!(run["cron_id"], "job");
    assert_eq!(run["state"], "pending");
    assert_eq!(run["attempt"], 1);
    assert_eq!(run["revision"], json!(rev));
    assert_eq!(run["started_at"], Value::Null);
    assert_eq!(run["finished_at"], Value::Null);
    assert_eq!(run["exit_code"], Value::Null);
    assert!(run["id"].as_str().unwrap().starts_with("r-"));
    let id = run["id"].as_str().unwrap().to_string();

    let rank = |s: &str| {
        ["pending", "running", "succeeded"]
            .iter()
            .position(|x| *x == s)
    };
    let mut seen: Vec<String> = Vec::new();
    let final_run = loop {
        let r = api.run_get(&id).await.ok();
        let s = r["state"].as_str().unwrap().to_string();
        if seen.last() != Some(&s) {
            seen.push(s.clone());
        }
        if is_terminal(&r) {
            break r;
        }
        assert!(now() - t0 < 30_000, "run does not finish: {r}");
        tokio::time::sleep(ms(20)).await;
    };
    let ranks: Vec<_> = seen.iter().map(|s| rank(s).expect("known state")).collect();
    assert!(
        ranks.windows(2).all(|p| p[0] < p[1]),
        "states went back: {seen:?}"
    );
    assert!(
        seen.contains(&"running".to_string()),
        "never seen running: {seen:?}"
    );
    assert_eq!(final_run["state"], "succeeded");
    assert_eq!(final_run["exit_code"], 0);
    assert_eq!(final_run["attempt"], 1);
    assert_eq!(final_run["message"], Value::Null);
    let (c, s, e) = (
        final_run["created_at"].as_i64().unwrap(),
        final_run["started_at"].as_i64().unwrap(),
        final_run["finished_at"].as_i64().unwrap(),
    );
    assert!(t0 - 1000 <= c && c <= s && s <= e, "{final_run}");
    assert!(e - s >= 1000, "the container ran 1.5 s: {final_run}");
    wait_for(secs(20), "the run's container is removed", || {
        let w = w.clone();
        let id = id.clone();
        async move {
            let cs = run_containers(&w, &id);
            cs.len() == 1 && cs[0].removed
        }
    })
    .await;
    tokio::time::sleep(ms(1500)).await;
    assert_eq!(
        api.run_get(&id).await.json,
        final_run,
        "a finished run never changes"
    );
    assert_eq!(api.runs_of("job").await.len(), 1);

    // a cron whose next occurrence is a year away: the manual run is immediate
    let far = api.trigger_ok("far").await;
    let fid = far["id"].as_str().unwrap();
    api.wait_run(fid, "succeeded", 20).await;
    assert_eq!(api.runs_of("far").await.len(), 1, "exactly the manual run");
    f.shutdown().await;
}

/// IDM-203 [B], COR-101, COR-098: a retry of `trigger` with the same `Idempotency-Key` answers
/// the original run byte for byte and creates no second run; the key with another request is
/// `409`; a new key creates a new run; ten concurrent triggers with distinct keys create ten
/// distinct runs, all `201` (no concurrency limit: DECISIONS 25). Negative control: the new key
/// does create a second run, so the dedup is by key and not by cron.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn trigger_with_the_same_key_returns_the_same_run_and_distinct_keys_make_distinct_runs() {
    let f = Fleet::single().await;
    let api = f.api();
    let w = f.world();
    exit_when(&w, "once", 0, ms(300));
    exit_when(&w, "other", 0, ms(300));
    api.cron_deploy(cron_json("once")).await;
    api.cron_deploy(cron_json("other")).await;

    let key = fresh_key();
    let r1 = api
        .call("POST", "/v2/crons/once/runs")
        .json(json!({}))
        .key(&key)
        .send()
        .await;
    let r2 = api
        .call("POST", "/v2/crons/once/runs")
        .json(json!({}))
        .key(&key)
        .send()
        .await;
    assert_eq!(
        (r1.status, r2.status),
        (201, 201),
        "{} / {}",
        r1.summary(),
        r2.summary()
    );
    assert_eq!(
        r1.body, r2.body,
        "a replay answers the original body byte for byte"
    );
    let id = r1.json["id"].as_str().unwrap().to_string();
    assert_eq!(api.runs_of("once").await.len(), 1);

    // the key used for another request
    api.call("POST", "/v2/crons/other/runs")
        .json(json!({}))
        .key(&key)
        .send()
        .await
        .expect_error(409, "conflict");
    assert!(api.runs_of("other").await.is_empty());

    api.wait_terminal(&id, 20).await;
    let r3 = api.trigger_ok("once").await;
    assert_ne!(r3["id"], json!(id), "a new key is a new run");
    api.wait_terminal(r3["id"].as_str().unwrap(), 20).await;
    assert_eq!(api.runs_of("once").await.len(), 2);

    // ten triggers at once, distinct keys: ten runs, none refused because another is active
    let futs: Vec<_> = (0..10)
        .map(|_| {
            let api = api.clone();
            async move { api.trigger("once").await }
        })
        .collect();
    let answers = together(futs).await;
    assert!(
        answers.iter().all(|r| r.status == 201),
        "{:?}",
        answers.iter().map(|r| r.summary()).collect::<Vec<_>>()
    );
    let fresh: BTreeSet<String> = answers
        .iter()
        .map(|r| r.json["id"].as_str().expect("run id").to_string())
        .collect();
    assert_eq!(
        fresh.len(),
        10,
        "ten triggers, ten distinct runs: {fresh:?}"
    );
    assert!(
        !fresh.contains(&id) && !fresh.contains(r3["id"].as_str().unwrap()),
        "none of them is an earlier run"
    );
    let after = api.runs_of("once").await;
    assert_eq!(after.len(), 12, "two earlier runs and ten new ones");
    for run in &fresh {
        let done = api.wait_terminal(run, 60).await;
        assert_eq!(done["state"], "succeeded", "{done}");
        assert_eq!(done["attempt"], 1, "{done}");
    }
    f.shutdown().await;
}

/// v2.md §11.10, COR-102 (trigger half), COR-098 (DECISIONS 25): a trigger is allowed while the
/// cron is paused (pause stops schedules only), and a trigger while a run is active is `201`
/// and a second run: the first one is not stopped, cancelled or failed, and both finish. Negative
/// control: a trigger after both ended makes a third run, so the second `201` is not a replay.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn trigger_works_while_paused_and_during_a_run_makes_a_second_run() {
    let f = Fleet::single().await;
    let api = f.api();
    let w = f.world();
    exit_when(&w, "pz", 0, ms(2500));
    api.cron_deploy(cron_json("pz").schedule("0 0 1 1 *")).await;
    api.cron_action("pz", "pause").await.ok();

    let run = api.trigger_ok("pz").await;
    let id = run["id"].as_str().unwrap().to_string();
    api.wait_run(&id, "running", 20).await;
    let second = api.trigger("pz").await;
    assert_eq!(second.status, 201, "{}", second.summary());
    let id2 = second.json["id"].as_str().unwrap().to_string();
    assert_ne!(id2, id, "a trigger during a run is a run of its own");
    assert_eq!(second.json["cron_id"], "pz");
    assert_eq!(second.json["attempt"], 1);
    assert_eq!(api.runs_of("pz").await.len(), 2);

    let first_done = api.wait_terminal(&id, 30).await;
    let second_done = api.wait_terminal(&id2, 30).await;
    for done in [&first_done, &second_done] {
        assert_eq!(done["state"], "succeeded", "{done}");
        assert_eq!(done["attempt"], 1, "{done}");
        assert_eq!(done["exit_code"], 0, "{done}");
    }
    assert_eq!(
        (run_calls(&w, &id, Op::Stop), run_calls(&w, &id2, Op::Stop)),
        (0, 0),
        "neither run was stopped for the other"
    );
    assert_eq!(run_containers(&w, &id).len(), 1);
    assert_eq!(run_containers(&w, &id2).len(), 1);

    let third = api.trigger_ok("pz").await;
    assert!(
        third["id"] != json!(id) && third["id"] != json!(id2),
        "{third}"
    );
    assert_eq!(api.runs_of("pz").await.len(), 3);
    f.shutdown().await;
}

/// COR-095, IDM-203 [B]: cancel stops the running container and ends the run `cancelled`
/// with no further attempt although retries remain; repeated and concurrent cancels all
/// succeed with the same body and one container stop; cancel of a finished run (succeeded or
/// failed) changes nothing; an unknown run is `404`; a pending run is cancelled before any
/// container exists. Negative control: the run really was running before the cancel, and the
/// untouched succeeded run keeps its state.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cancel_is_idempotent_final_and_starts_no_retry() {
    let f = Fleet::single().await;
    let api = f.api();
    let w = f.world();
    api.cron_deploy(cron_json("cx").retries(3)).await;
    let run = api.trigger_ok("cx").await;
    let id = run["id"].as_str().unwrap().to_string();
    api.wait_run(&id, "running", 20).await;

    let first = api.run_cancel(&id).await.ok();
    assert_eq!(first["state"], "cancelled", "{first}");
    for _ in 0..2 {
        assert_eq!(
            api.run_cancel(&id).await.ok(),
            first,
            "sequential cancels agree"
        );
    }
    let futs: Vec<_> = (0..5)
        .map(|_| {
            let api = api.clone();
            let id = id.clone();
            async move { api.run_cancel(&id).await }
        })
        .collect();
    for r in together(futs).await {
        assert_eq!(r.status, 200, "{}", r.summary());
        assert_eq!(r.json, first);
    }
    wait_for(secs(20), "the cancelled container is gone", || {
        let w = w.clone();
        let id = id.clone();
        async move { run_containers(&w, &id).iter().all(|c| !c.running()) }
    })
    .await;
    tokio::time::sleep(secs(3)).await;
    assert_eq!(run_containers(&w, &id).len(), 1, "no retry after a cancel");
    assert_eq!(
        run_calls(&w, &id, Op::Stop),
        1,
        "one stop however many cancels"
    );
    let now = api.run_get(&id).await.ok();
    assert_eq!(now["state"], "cancelled");
    assert_eq!(now["attempt"], 1);
    assert_eq!(api.events_of(&["run.cancelled"]).await.len(), 1);

    // finished runs: unchanged
    exit_when(&w, "okr", 0, ms(200));
    exit_when(&w, "badr", 1, ms(200));
    api.cron_deploy(cron_json("okr")).await;
    api.cron_deploy(cron_json("badr")).await;
    for c in ["okr", "badr"] {
        let r = api.trigger_ok(c).await;
        let rid = r["id"].as_str().unwrap();
        let done = api.wait_terminal(rid, 30).await;
        let c1 = api.run_cancel(rid).await;
        assert_eq!(c1.status, 200, "{}", c1.summary());
        assert_eq!(
            c1.json, done,
            "cancel of a finished {c} run changes nothing"
        );
    }
    api.run_cancel("r-0000000000000000")
        .await
        .expect_error(404, "not_found");

    // pending: no room anywhere
    api.cron_deploy(cron_json("nofit").cpu(10_000.0)).await;
    let p = api.trigger_ok("nofit").await;
    let pid = p["id"].as_str().unwrap().to_string();
    tokio::time::sleep(ms(1500)).await;
    assert_eq!(api.run_state(&pid).await, "pending");
    let c = api.run_cancel(&pid).await.ok();
    assert_eq!(c["state"], "cancelled");
    assert!(
        run_containers(&w, &pid).is_empty(),
        "a pending run never got a container"
    );
    f.shutdown().await;
}

/// COR-093, EDGE-026: a run has at most `1 + retries` attempts, numbered in order, each one a
/// container of its own; `retries` left out and `0` mean one attempt; a failing run ends
/// `failed` with the last attempt; a run that succeeds on attempt 2 has two attempts and no
/// third. Negative control: the retries=2 run does get its three attempts.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn retries_bound_the_attempts_of_a_run() {
    let f = Fleet::single().await;
    let api = f.api();
    let w = f.world();
    for c in ["r0", "rdef", "r2"] {
        exit_when(&w, c, 1, ms(200));
    }
    api.cron_deploy(cron_json("r0").retries(0)).await;
    api.cron_deploy(cron_json("rdef")).await;
    api.cron_deploy(cron_json("r2").retries(2)).await;

    for (cron, attempts) in [("r0", 1usize), ("rdef", 1), ("r2", 3)] {
        let run = api.trigger_ok(cron).await;
        let id = run["id"].as_str().unwrap().to_string();
        let done = api.wait_terminal(&id, 40).await;
        assert_eq!(done["state"], "failed", "{cron}: {done}");
        assert_eq!(done["attempt"], json!(attempts), "{cron}: {done}");
        tokio::time::sleep(secs(2)).await;
        let cs = run_containers(&w, &id);
        assert_eq!(cs.len(), attempts, "{cron}: one container per attempt");
        let nums: Vec<u32> = cs.iter().map(attempt_of).collect();
        assert_eq!(nums, (1..=attempts as u32).collect::<Vec<_>>(), "{cron}");
        let started = api
            .events_of(&["run.started"])
            .await
            .into_iter()
            .filter(|e| e["data"]["run_id"] == json!(id))
            .count();
        assert_eq!(started, attempts, "{cron}: one run.started per attempt");
        assert_eq!(
            api.run_get(&id).await.json["attempt"],
            json!(attempts),
            "no later attempt"
        );
    }

    // fails once, then succeeds on attempt 2
    exit_when(&w, "flaky", 1, secs(2));
    api.cron_deploy(cron_json("flaky").retries(3)).await;
    let run = api.trigger_ok("flaky").await;
    let id = run["id"].as_str().unwrap().to_string();
    wait_containers(&w, &id, 2, 30).await;
    exit_when(&w, "flaky", 0, ms(200));
    let done = api.wait_terminal(&id, 30).await;
    assert_eq!(done["state"], "succeeded", "{done}");
    assert_eq!(done["attempt"], 2);
    tokio::time::sleep(secs(2)).await;
    assert_eq!(
        run_containers(&w, &id).len(),
        2,
        "no attempt after the one that succeeded"
    );
    f.shutdown().await;
}

/// COR-092 (failure), v2.md §9 `CronRun.exit_code`: a run that ends `failed` reports the exit
/// code of its last attempt.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn failed_run_reports_the_exit_code_of_its_last_attempt() {
    let f = Fleet::single().await;
    let api = f.api();
    let w = f.world();
    exit_when(&w, "code7", 7, ms(200));
    api.cron_deploy(cron_json("code7")).await;
    let run = api.trigger_ok("code7").await;
    let done = api.wait_terminal(run["id"].as_str().unwrap(), 30).await;
    assert_eq!(done["state"], "failed");
    assert_eq!(done["exit_code"], 7, "{done}");
    assert!(done["message"].is_string());
    f.shutdown().await;
}

/// COR-094: an attempt still running `timeout` after its own start is stopped and counts
/// against the retries; the next attempt gets a full timeout from its own start; the run ends
/// `failed` with a message. Negative control (EDGE-027): an identical cron without timeout is
/// never stopped though it runs longer than the other's timeout, and ends `succeeded`.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn timeout_stops_each_attempt_and_no_timeout_is_never_stopped() {
    let f = Fleet::single().await;
    let api = f.api();
    let w = f.world();
    api.cron_deploy(cron_json("tmo").timeout_ms(3000).retries(1))
        .await;
    exit_when(&w, "notmo", 0, secs(8));
    api.cron_deploy(cron_json("notmo")).await;

    let slow = api.trigger_ok("notmo").await;
    let slow_id = slow["id"].as_str().unwrap().to_string();
    let run = api.trigger_ok("tmo").await;
    let id = run["id"].as_str().unwrap().to_string();
    let done = api.wait_terminal(&id, 60).await;
    assert_eq!(done["state"], "failed", "{done}");
    assert_eq!(
        done["attempt"], 2,
        "the timeout counts against the retries: {done}"
    );
    assert!(
        done["message"].as_str().is_some_and(|m| m.contains("time")),
        "the message says why: {done}"
    );
    let starts = start_instants(&w, &id);
    assert_eq!(starts.len(), 2, "two attempts started");
    let cs = run_containers(&w, &id);
    assert_eq!(cs.len(), 2);
    wait_for(secs(30), "the last attempt's container is stopped", || {
        let w = w.clone();
        let name = cs[1].spec.name.clone();
        async move {
            w.calls().iter().any(|c| {
                matches!(c.op, Op::Stop | Op::Remove)
                    && c.container.as_deref() == Some(name.as_str())
            })
        }
    })
    .await;
    for (k, s) in starts.iter().enumerate() {
        // the first call that ends this attempt's container: a stop or a forced removal
        let name = cs[k].spec.name.clone();
        let stop = w
            .calls()
            .iter()
            .filter(|c| matches!(c.op, Op::Stop | Op::Remove))
            .filter(|c| c.container.as_deref() == Some(name.as_str()) && c.at >= *s)
            .map(|c| c.at)
            .min()
            .unwrap_or_else(|| panic!("attempt {} was never stopped", k + 1));
        let held = stop.duration_since(*s);
        assert!(
            // the timeout counts from the attempt's placement, up to a second before the
            // runtime's start call
            held >= ms(2000) && held <= secs(12),
            "attempt {} stopped after {held:?} of its start call, timeout is 3 s",
            k + 1
        );
    }
    assert!(
        starts[1].duration_since(starts[0]) >= ms(2000),
        "the second attempt starts after the first ended"
    );

    let slow_done = api.wait_terminal(&slow_id, 60).await;
    assert_eq!(slow_done["state"], "succeeded", "{slow_done}");
    assert_eq!(slow_done["attempt"], 1);
    assert_eq!(
        run_calls(&w, &slow_id, Op::Stop),
        0,
        "a cron without timeout is never stopped"
    );
    f.shutdown().await;
}

/// COR-096: the log of a run is readable through every controller (a relay when the run's
/// machine is another one), after the container was removed, and holds the latest attempt
/// only; `tail` limits it; `follow` of a running run streams; a run that never started a pod
/// and an unknown run are `404`. Negative control: the lines name the container of attempt 2,
/// not that of attempt 1 (their names differ).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn run_logs_are_readable_through_every_controller_after_removal() {
    let f = Fleet::new(3, 3).await;
    let api = f.api();
    let w = f.world();
    exit_when(&w, "logc", 0, ms(500));
    api.cron_deploy(cron_json("logc")).await;
    let run = api.trigger_ok("logc").await;
    let id = run["id"].as_str().unwrap().to_string();
    api.wait_terminal(&id, 30).await;
    wait_for(secs(30), "the container is removed", || {
        let w = w.clone();
        let id = id.clone();
        async move {
            let cs = run_containers(&w, &id);
            !cs.is_empty() && cs.iter().all(|c| c.removed)
        }
    })
    .await;
    let machine = run_containers(&w, &id)[0].machine;
    let mut texts = Vec::new();
    for i in 0..3 {
        let r = f.v2(i).run_log(&id, &[], secs(15)).await;
        assert_eq!(r.status, 200, "controller {i}: {}", r.summary());
        assert!(
            r.header("content-type")
                .is_some_and(|c| c.contains("ndjson")),
            "{:?}",
            r.header("content-type")
        );
        let lines = r.lines();
        assert!(
            !lines.is_empty(),
            "controller {i} (run on node {machine}): no lines"
        );
        for l in &lines {
            for k in ["timestamp", "app_id", "pod_id", "stream", "message"] {
                assert!(l.get(k).is_some(), "Log has no {k}: {l}");
            }
            assert!(l["pod_id"].as_str().unwrap().ends_with(":1"), "{l}");
            assert!(
                l["message"].as_str().unwrap().contains("fake log line"),
                "{l}"
            );
        }
        texts.push(
            lines
                .iter()
                .map(|l| l["message"].as_str().unwrap().to_string())
                .collect::<Vec<_>>(),
        );
    }
    assert!(
        texts.windows(2).all(|p| p[0] == p[1]),
        "the controllers disagree: {texts:?}"
    );
    let tail = f
        .v2(0)
        .run_log(&id, &[("tail", "1")], secs(15))
        .await
        .lines();
    assert_eq!(tail.len(), 1);

    // latest attempt only
    exit_when(&w, "logr", 1, secs(2));
    api.cron_deploy(cron_json("logr").retries(1)).await;
    let r2 = api.trigger_ok("logr").await;
    let r2id = r2["id"].as_str().unwrap().to_string();
    wait_containers(&w, &r2id, 2, 30).await;
    exit_when(&w, "logr", 0, ms(300));
    api.wait_run(&r2id, "succeeded", 30).await;
    wait_for(secs(30), "both attempt containers removed", || {
        let w = w.clone();
        let r2id = r2id.clone();
        async move { run_containers(&w, &r2id).iter().all(|c| c.removed) }
    })
    .await;
    let cs = run_containers(&w, &r2id);
    assert_ne!(cs[0].spec.name, cs[1].spec.name);
    let lines = f.v2(1).run_log(&r2id, &[], secs(15)).await.lines();
    assert!(!lines.is_empty());
    for l in &lines {
        assert!(l["pod_id"].as_str().unwrap().ends_with(":2"), "{l}");
        let m = l["message"].as_str().unwrap();
        assert!(
            m.contains(&cs[1].spec.name),
            "line is not of attempt 2: {l}"
        );
        assert!(!m.contains(&cs[0].spec.name), "line of attempt 1: {l}");
    }

    // follow of a running run streams
    api.cron_deploy(cron_json("logf")).await;
    let rf = api.trigger_ok("logf").await;
    let fid = rf["id"].as_str().unwrap().to_string();
    api.wait_run(&fid, "running", 20).await;
    let live = api.run_log(&fid, &[("follow", "true")], secs(10)).await;
    assert!(!live.lines().is_empty(), "{}", live.summary());
    api.run_cancel(&fid).await.ok();

    // no pod yet, unknown
    api.cron_deploy(cron_json("nopod").cpu(10_000.0)).await;
    let np = api.trigger_ok("nopod").await;
    api.get(&format!("/v2/runs/{}/logs", np["id"].as_str().unwrap()))
        .await
        .expect_error(404, "not_found");
    api.get("/v2/runs/r-0000000000000000/logs")
        .await
        .expect_error(404, "not_found");
    f.shutdown().await;
}

/// §1 pagination and list order, §11.10: `runs.list` newest first, filtered by `cron_id` and
/// `state`, paged with `limit` and `page_token` without gap or repeat; a token of another
/// query, a bad state and an unknown cron are refused. Negative control: filters that match
/// nothing return an empty list, and the failed and succeeded sets are disjoint and complete.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn runs_list_filters_pages_and_orders_newest_first() {
    let f = Fleet::single().await;
    let api = f.api();
    let w = f.world();
    exit_when(&w, "la", 0, ms(100));
    exit_when(&w, "lb", 1, ms(100));
    api.cron_deploy(cron_json("la")).await;
    api.cron_deploy(cron_json("lb")).await;
    let mut order = Vec::new();
    for c in ["la", "lb", "la", "lb", "la", "lb", "la"] {
        let r = api.trigger_ok(c).await;
        let id = r["id"].as_str().unwrap().to_string();
        api.wait_terminal(&id, 30).await;
        order.push(id);
        tokio::time::sleep(ms(5)).await;
    }
    let newest_first: Vec<String> = order.iter().rev().cloned().collect();

    let all = api.list_all("/v2/runs", &[]).await;
    assert_eq!(ids(&all), newest_first, "newest first");
    let times = created_times(&all);
    let listed: Vec<i64> = all
        .iter()
        .map(|r| r["created_at"].as_i64().unwrap())
        .collect();
    let mut desc = times.clone();
    desc.reverse();
    assert_eq!(listed, desc);

    let la = api.runs_of("la").await;
    assert_eq!(la.len(), 4);
    assert!(la.iter().all(|r| r["cron_id"] == "la"));
    let failed = api.list_all("/v2/runs", &[("state", "failed")]).await;
    let ok = api.list_all("/v2/runs", &[("state", "succeeded")]).await;
    assert_eq!((failed.len(), ok.len()), (3, 4));
    assert!(failed.iter().all(|r| r["cron_id"] == "lb"));
    assert!(
        api.list_all("/v2/runs", &[("state", "running")])
            .await
            .is_empty()
    );
    assert!(
        api.list_all("/v2/runs", &[("cron_id", "la"), ("state", "failed")])
            .await
            .is_empty()
    );

    // pages of two
    let mut walked = Vec::new();
    let mut token: Option<String> = None;
    let mut pages = 0;
    loop {
        let mut c = api.call("GET", "/v2/runs").query("limit", "2");
        if let Some(t) = &token {
            c = c.query("page_token", t);
        }
        let page = c.send().await.ok();
        let items = page["items"].as_array().unwrap().clone();
        assert!(items.len() <= 2);
        walked.extend(ids(&items));
        pages += 1;
        match page["next_page_token"].as_str() {
            Some(t) => token = Some(t.to_string()),
            None => break,
        }
    }
    assert_eq!(pages, 4);
    assert_eq!(walked, newest_first, "no gap and no repeat across pages");

    let first = api
        .call("GET", "/v2/runs")
        .query("cron_id", "la")
        .query("limit", "1")
        .send()
        .await
        .ok();
    let token = first["next_page_token"]
        .as_str()
        .expect("a next page")
        .to_string();
    api.call("GET", "/v2/runs")
        .query("cron_id", "lb")
        .query("limit", "1")
        .query("page_token", &token)
        .send()
        .await
        .expect_error(400, "invalid");
    api.get("/v2/runs?state=bogus")
        .await
        .expect_error(400, "invalid");
    api.get("/v2/runs?cron_id=nope")
        .await
        .expect_error(404, "not_found");
    f.shutdown().await;
}

/// v2.md §11.10 (retention): the newest 100 finished runs of a cron are kept, older ones answer
/// `404`. Negative control: the 100 kept are exactly the newest, so the 3 oldest are the ones
/// gone.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn run_history_keeps_the_newest_hundred() {
    let f = Fleet::single().await;
    let api = f.api();
    let w = f.world();
    exit_when(&w, "ret", 0, ms(10));
    api.cron_deploy(cron_json("ret")).await;
    let mut order = Vec::new();
    for _ in 0..103 {
        let r = api.trigger_ok("ret").await;
        let id = r["id"].as_str().unwrap().to_string();
        api.wait_terminal(&id, 30).await;
        order.push(id);
    }
    let kept = api.runs_of("ret").await;
    assert_eq!(kept.len(), 100);
    let want: Vec<String> = order.iter().skip(3).rev().cloned().collect();
    assert_eq!(ids(&kept), want);
    for gone in &order[..3] {
        api.run_get(gone).await.expect_error(404, "not_found");
    }
    f.shutdown().await;
}

// ═════════════════════════════════ placement ═════════════════════════════════

/// COR-044, COR-306 (for runs): a run is placed like any pod: never over a machine's
/// allocatable (two 0.6-core runs never run together on a 1-core machine and the machines'
/// `available` is never negative), a run no machine can hold stays `pending` with no container
/// and starts once a machine with room joins, on that machine. Negative control: the watcher
/// took samples and the two small runs both finished, one after the other.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn run_is_never_placed_over_capacity_and_waits_pending_until_room() {
    let mut f = Fleet::exact(vec![Spec::exact(1.0, 2048, 50)], 1).await;
    let api = f.api();
    let w = f.world();
    exit_when(&w, "m1", 0, secs(2));
    exit_when(&w, "m2", 0, secs(2));
    exit_when(&w, "big", 0, ms(300));
    api.cron_deploy(cron_json("m1").cpu(0.6)).await;
    api.cron_deploy(cron_json("m2").cpu(0.6)).await;
    api.cron_deploy(cron_json("big").cpu(4.0)).await;
    let watch = Watch::start(api.clone());
    let peak = RunningPeak::start(w.clone());

    let a = api.trigger_ok("m1").await["id"]
        .as_str()
        .unwrap()
        .to_string();
    let b = api.trigger_ok("m2").await["id"]
        .as_str()
        .unwrap()
        .to_string();
    let big = api.trigger_ok("big").await["id"]
        .as_str()
        .unwrap()
        .to_string();
    api.wait_run(&a, "succeeded", 40).await;
    api.wait_run(&b, "succeeded", 40).await;
    tokio::time::sleep(secs(2)).await;
    let big_now = api.run_get(&big).await.ok();
    assert_eq!(big_now["state"], "pending", "{big_now}");
    assert_eq!(big_now["started_at"], Value::Null);
    assert!(
        run_containers(&w, &big).is_empty(),
        "no container for a run that fits nowhere"
    );
    assert_eq!(f.c.nodes[0].up(), true);
    assert!(
        peak.finish().await <= 1,
        "two 0.6-core runs shared a 1-core machine"
    );

    let room = f.add_worker(Spec::exact(8.0, 8192, 50)).await;
    api.wait_run(&big, "succeeded", 40).await;
    let cs = run_containers(&w, &big);
    assert_eq!(cs.len(), 1);
    assert_eq!(cs[0].machine, room, "placed on the machine with room");
    let (violations, samples) = watch.finish().await;
    assert!(violations.is_empty(), "{violations:?}");
    assert!(samples > 20, "the watcher sampled {samples} times");
    f.shutdown().await;
}

/// COR-047 (for runs): a run only goes to a machine whose architecture its image supports,
/// and stays `pending` when no machine supports it. Negative control: the multi-arch image
/// runs, and the two single-arch runs land on different machines.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn run_goes_only_to_a_machine_of_its_images_architecture() {
    let f = Fleet::exact(
        vec![
            Spec::exact(2.0, 4096, 50),
            Spec::exact(2.0, 4096, 50).arch("arm64"),
        ],
        1,
    )
    .await;
    let api = f.api();
    let w = f.world();
    w.set_platforms("docker.io/fixture/armc:1", &["arm64"]);
    w.set_platforms("docker.io/fixture/amdc:1", &["amd64"]);
    w.set_platforms("docker.io/fixture/multi:1", &["amd64", "arm64"]);
    w.set_platforms("docker.io/fixture/rv:1", &["riscv64"]);
    for c in ["armc", "amdc", "multi", "rv"] {
        exit_when(&w, c, 0, ms(300));
        api.cron_deploy(cron_json(c)).await;
    }
    let mut ids_of = std::collections::BTreeMap::new();
    for c in ["armc", "amdc", "multi", "rv"] {
        ids_of.insert(
            c,
            api.trigger_ok(c).await["id"].as_str().unwrap().to_string(),
        );
        if c != "rv" {
            api.wait_terminal(&ids_of[c], 30).await;
        }
    }
    let machine_of = |c: &str| run_containers(&w, &ids_of[c])[0].machine;
    assert_eq!(
        machine_of("armc"),
        1,
        "arm64-only image runs on the arm64 machine"
    );
    assert_eq!(
        machine_of("amdc"),
        0,
        "amd64-only image runs on the amd64 machine"
    );
    assert_eq!(api.run_state(&ids_of["multi"]).await, "succeeded");
    tokio::time::sleep(secs(2)).await;
    assert_eq!(
        api.run_state(&ids_of["rv"]).await,
        "pending",
        "no machine can run riscv64"
    );
    assert!(run_containers(&w, &ids_of["rv"]).is_empty());
    f.shutdown().await;
}

/// COR-019 [B] (new runs): a drained machine takes no new run. Negative control: before the
/// drain the same cron's run goes to that machine (the roomiest one).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn drained_machine_takes_no_new_run() {
    let f = Fleet::exact(
        vec![
            Spec::exact(2.0, 4096, 50),
            Spec::exact(2.0, 4096, 50),
            Spec::exact(8.0, 8192, 50),
        ],
        1,
    )
    .await;
    let api = f.api();
    let w = f.world();
    exit_when(&w, "dr", 0, ms(300));
    api.cron_deploy(cron_json("dr")).await;
    let first = api.trigger_ok("dr").await["id"]
        .as_str()
        .unwrap()
        .to_string();
    api.wait_terminal(&first, 30).await;
    assert_eq!(
        run_containers(&w, &first)[0].machine,
        2,
        "control: the roomiest machine takes the run while it is active"
    );
    let worker = f.id(2);
    let d = api
        .post(&format!("/v2/machines/{worker}:drain"), json!({}))
        .await;
    assert_eq!(d.status, 202, "{}", d.summary());
    wait_until(secs(30), "the drain completes", || async {
        let st = api.get(&format!("/v2/machines/{worker}/drain")).await.json;
        (st["state"] == json!("completed")).then_some(())
    })
    .await;
    for _ in 0..3 {
        let r = api.trigger_ok("dr").await["id"]
            .as_str()
            .unwrap()
            .to_string();
        api.wait_terminal(&r, 30).await;
        assert_ne!(
            run_containers(&w, &r)[0].machine,
            2,
            "a draining machine takes no new run"
        );
    }
    f.shutdown().await;
}

/// COR-019 [B] (preemption): a drain of a machine running a long run is accepted; the run that
/// outlasts the drain timeout (10 minutes, a constant of the daemon: the leader's decision is
/// read at a simulated clock, as `review_job_clock.rs` does) is stopped, a new attempt of the
/// same run starts on another machine without counting against `retries` (0), and the drain
/// completes. Negative control: before the timeout the run keeps running on the drained
/// machine and the drain is still `running`.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn drain_keeps_new_runs_away_and_preempts_a_long_run_after_the_timeout() {
    let f = Fleet::exact(
        vec![
            Spec::exact(2.0, 4096, 50),
            Spec::exact(2.0, 4096, 50),
            Spec::exact(2.0, 4096, 50),
            Spec::exact(8.0, 8192, 50),
        ],
        3,
    )
    .await;
    let api = f.api();
    let w = f.world();
    api.cron_deploy(cron_json("long")).await;
    api.cron_deploy(cron_json("fresh")).await;
    exit_when(&w, "fresh", 0, ms(300));
    let long = api.trigger_ok("long").await["id"]
        .as_str()
        .unwrap()
        .to_string();
    api.wait_run(&long, "running", 30).await;
    assert_eq!(
        run_containers(&w, &long)[0].machine,
        3,
        "the roomy worker has it"
    );
    let worker_id = f.id(3);

    let d = api
        .post(
            &format!("/v2/machines/{worker_id}:drain"),
            json!({"timeout": null}),
        )
        .await;
    assert_eq!(d.status, 202, "{}", d.summary());
    let fresh = api.trigger_ok("fresh").await["id"]
        .as_str()
        .unwrap()
        .to_string();
    api.wait_terminal(&fresh, 30).await;
    assert_ne!(
        run_containers(&w, &fresh)[0].machine,
        3,
        "a draining machine takes no run"
    );

    tokio::time::sleep(secs(3)).await;
    assert_eq!(
        api.run_state(&long).await,
        "running",
        "not stopped before the timeout"
    );
    let st = api
        .get(&format!("/v2/machines/{worker_id}/drain"))
        .await
        .ok();
    assert_eq!(st["state"], "running", "{st}");

    // the leader's decision with its clock 11 minutes after the drain began
    let leader = f.leader().await;
    let cluster = f.c.nodes[leader].cluster();
    let snap = cluster.group_state().unwrap().snapshot().unwrap();
    let id: MachineId = f.c.nodes[3].id();
    let since = [(id, now() - 11 * MINUTE)].into_iter().collect();
    let cmds = nabedra_container_apps::jobs::drain_pass(&snap, now(), &since, &BTreeSet::new());
    assert!(
        !cmds.is_empty(),
        "the drain pass stops the long run's attempt"
    );
    let raft = cluster.raft.as_ref().unwrap();
    for c in cmds {
        raft.propose(c, None).await.unwrap().unwrap();
    }
    wait_until(
        secs(40),
        "attempt 2 of the run starts elsewhere",
        || async {
            let r = api.run_get(&long).await.json;
            (r["attempt"] == json!(2) && r["state"] == json!("running")).then_some(())
        },
    )
    .await;
    let cs = run_containers(&w, &long);
    assert_eq!(cs.len(), 2);
    assert_ne!(cs[1].machine, 3);
    wait_until(secs(40), "the drain completes", || async {
        let st = api
            .get(&format!("/v2/machines/{worker_id}/drain"))
            .await
            .json;
        (st["state"] == json!("completed")).then_some(())
    })
    .await;
    f.shutdown().await;
}

/// COR-019 [B] (a run that ends by itself): a drain of a machine running a long run is accepted
/// and waits; the run ends with exit 0 on that machine before the drain timeout. It is never
/// preempted: the run is `succeeded` at attempt 1 with one container, no second attempt starts
/// anywhere, `retries` (0) is untouched, the drain completes by itself once the attempt is gone,
/// and the leader's drain decision 11 minutes later (past the timeout) has nothing left to stop.
/// Negative control: while the run still ran (before it ended) the drain was `running` and the same
/// decision at the 11 minute clock was not empty (it would have preempted the attempt).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn drain_lets_a_run_that_ends_by_itself_finish_unpreempted() {
    let f = Fleet::exact(
        vec![
            Spec::exact(2.0, 4096, 50),
            Spec::exact(2.0, 4096, 50),
            Spec::exact(2.0, 4096, 50),
            Spec::exact(8.0, 8192, 50),
        ],
        3,
    )
    .await;
    let api = f.api();
    let w = f.world();
    api.cron_deploy(cron_json("own")).await;
    let run = api.trigger_ok("own").await["id"]
        .as_str()
        .unwrap()
        .to_string();
    api.wait_run(&run, "running", 30).await;
    assert_eq!(run_containers(&w, &run)[0].machine, 3, "the roomy worker");
    let worker_id = f.id(3);
    let d = api
        .post(
            &format!("/v2/machines/{worker_id}:drain"),
            json!({"timeout": null}),
        )
        .await;
    assert_eq!(d.status, 202, "{}", d.summary());

    // The drain waits for the run; the decision at the 11 minute clock would preempt it.
    tokio::time::sleep(secs(3)).await;
    assert_eq!(api.run_state(&run).await, "running");
    let st = api
        .get(&format!("/v2/machines/{worker_id}/drain"))
        .await
        .ok();
    assert_eq!(st["state"], "running", "{st}");
    let leader = f.leader().await;
    let cluster = f.c.nodes[leader].cluster();
    let id: MachineId = f.c.nodes[3].id();
    let since: std::collections::BTreeMap<MachineId, i64> =
        [(id, now() - 11 * MINUTE)].into_iter().collect();
    let snap = cluster.group_state().unwrap().snapshot().unwrap();
    assert!(
        !nabedra_container_apps::jobs::drain_pass(&snap, now(), &since, &BTreeSet::new())
            .is_empty(),
        "control: past the timeout the drain pass would stop the attempt"
    );

    // The program ends by itself, before the timeout.
    end_attempt(&w, &run, 1, 0).await;
    let done = api.wait_terminal(&run, 30).await;
    assert_eq!(done["state"], "succeeded", "{done}");
    assert_eq!(
        done["attempt"],
        json!(1),
        "never preempted, never retried: {done}"
    );
    wait_until(secs(40), "the drain completes", || async {
        let st = api
            .get(&format!("/v2/machines/{worker_id}/drain"))
            .await
            .json;
        (st["state"] == json!("completed")).then_some(())
    })
    .await;
    assert_eq!(
        run_containers(&w, &run).len(),
        1,
        "no second attempt anywhere"
    );
    let snap = cluster.group_state().unwrap().snapshot().unwrap();
    assert!(
        nabedra_container_apps::jobs::drain_pass(&snap, now(), &since, &BTreeSet::new()).is_empty(),
        "nothing left on the machine to stop"
    );
    let started = api.events_of(&["run.started"]).await;
    assert_eq!(
        started.len(),
        1,
        "one attempt, one run.started: {started:?}"
    );
    f.shutdown().await;
}

// ═════════════════════════════════ machine loss ═════════════════════════════════

/// FT-029 [B]: when the machine running an attempt is committed unreachable, the run stays
/// `running` at attempt 1, no second attempt starts, also after its timeout passed; when the
/// machine is back the run takes what the machine observed (success for the run whose process
/// ended; a timeout failure for the one whose process still ran). Negative control: the
/// machine really was reported `unreachable` first.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn unreachable_machine_leaves_the_run_running_and_unretried() {
    let f = Fleet::exact(
        vec![
            Spec::exact(2.0, 4096, 50),
            Spec::exact(2.0, 4096, 50),
            Spec::exact(2.0, 4096, 50),
            Spec::exact(8.0, 8192, 50),
        ],
        3,
    )
    .await;
    let api = f.api();
    let w = f.world();
    api.cron_deploy(cron_json("lost").retries(1)).await;
    api.cron_deploy(cron_json("lostt").retries(1).timeout_ms(25_000))
        .await;
    let a = api.trigger_ok("lost").await["id"]
        .as_str()
        .unwrap()
        .to_string();
    let b = api.trigger_ok("lostt").await["id"]
        .as_str()
        .unwrap()
        .to_string();
    api.wait_run(&a, "running", 30).await;
    api.wait_run(&b, "running", 30).await;
    assert_eq!(run_containers(&w, &a)[0].machine, 3);
    assert_eq!(run_containers(&w, &b)[0].machine, 3);
    let wid = f.id(3);

    f.c.partition(3);
    wait_until(secs(40), "the worker is reported unreachable", || async {
        let m = api.get(&format!("/v2/machines/{wid}")).await.json;
        (m["status"] == json!("unreachable")).then_some(())
    })
    .await;
    // The timeout (25 s from the attempt's start) is far enough away that the machine is
    // committed unreachable before it passes (the record's scenario: the timeout expires
    // while the machine is committed unreachable), and it expires during the outage: watch
    // until 7 s after it.
    let started_b = api.run_get(&b).await.ok()["started_at"]
        .as_i64()
        .expect("the run started");
    assert!(
        now() < started_b + 25_000,
        "the machine was reported unreachable only after the timeout"
    );
    while now() < started_b + 32_000 {
        tokio::time::sleep(ms(500)).await;
        for id in [&a, &b] {
            let r = api.run_get(id).await.ok();
            assert_eq!(r["state"], "running", "outage must not fail the run: {r}");
            assert_eq!(r["attempt"], 1, "{r}");
        }
    }
    assert_eq!(run_containers(&w, &a).len(), 1);
    assert_eq!(
        run_containers(&w, &b).len(),
        1,
        "no second attempt during the outage"
    );

    // the process of the first run ends while the machine is cut off
    exit_when(&w, "lost", 0, Duration::ZERO);
    f.c.heal(3);
    let done = api.wait_terminal(&a, 60).await;
    assert_eq!(done["state"], "succeeded", "{done}");
    assert_eq!(done["attempt"], 1);
    let late = api.wait_terminal(&b, 90).await;
    assert_eq!(late["state"], "failed", "{late}");
    f.shutdown().await;
}

/// v2.md §11.4, plan crons (loss of the machine running it): when the machine running an
/// attempt is removed (forced, it is unreachable) the attempt is lost; with `retries` left
/// the next attempt runs on another machine and the run succeeds, without `retries` the run
/// ends `failed` and says the machine was removed. Negative control: both runs were running
/// on the removed machine before.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn removed_machine_loses_the_attempt_and_retries_elsewhere() {
    let f = Fleet::exact(
        vec![
            Spec::exact(2.0, 4096, 50),
            Spec::exact(2.0, 4096, 50),
            Spec::exact(2.0, 4096, 50),
            Spec::exact(8.0, 8192, 50),
        ],
        3,
    )
    .await;
    let api = f.api();
    let w = f.world();
    api.cron_deploy(cron_json("gone1").retries(1)).await;
    api.cron_deploy(cron_json("gone0")).await;
    let a = api.trigger_ok("gone1").await["id"]
        .as_str()
        .unwrap()
        .to_string();
    let b = api.trigger_ok("gone0").await["id"]
        .as_str()
        .unwrap()
        .to_string();
    api.wait_run(&a, "running", 30).await;
    api.wait_run(&b, "running", 30).await;
    assert_eq!(run_containers(&w, &a)[0].machine, 3);
    assert_eq!(run_containers(&w, &b)[0].machine, 3);
    let wid = f.id(3);
    f.c.partition(3);
    wait_until(secs(40), "the worker is unreachable", || async {
        let m = api.get(&format!("/v2/machines/{wid}")).await.json;
        (m["status"] == json!("unreachable")).then_some(())
    })
    .await;
    exit_when(&w, "gone1", 0, ms(300));
    api.delete(&format!("/v2/machines/{wid}?force=true"))
        .await
        .ok();

    let failed = api.wait_terminal(&b, 60).await;
    assert_eq!(failed["state"], "failed", "{failed}");
    assert!(
        failed["message"]
            .as_str()
            .is_some_and(|m| m.contains("removed")),
        "{failed}"
    );
    let ok = api.wait_terminal(&a, 60).await;
    assert_eq!(ok["state"], "succeeded", "{ok}");
    assert_eq!(ok["attempt"], 2);
    let cs = run_containers(&w, &a);
    assert_eq!(cs.len(), 2);
    assert_ne!(cs[1].machine, 3, "the next attempt is on another machine");
    f.shutdown().await;
}

// ═════════════════════════════════ secrets, env, apps, events ═════════════════════════════════

/// COR-217 (env half), v2.md §11.7: a run's container gets the cron's plain env and its secret
/// at the version current when the run is placed; a rotated secret reaches the next run; a
/// secret a cron references cannot be removed (`409`); no value appears in the cron, the
/// deployment or the events. Negative control: the first run keeps the first version.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn run_gets_current_secret_version_and_plain_env() {
    let f = Fleet::single().await;
    let api = f.api();
    let w = f.world();
    exit_when(&w, "sec", 0, ms(200));
    exit_when(&w, "nosec", 0, ms(200));
    api.secret_put("tok", "value-one-9f3a").await.ok();
    let dep = api
        .cron_put(
            cron_json("sec")
                .env("PLAIN", "p-value")
                .env_secret("TOKEN", "tok"),
        )
        .await;
    assert_eq!(dep.status, 200, "{}", dep.summary());
    assert!(!dep.text().contains("value-one-9f3a"));
    api.cron_deploy(cron_json("nosec")).await;

    let r1 = api.trigger_ok("sec").await["id"]
        .as_str()
        .unwrap()
        .to_string();
    api.wait_terminal(&r1, 30).await;
    let env1 = run_containers(&w, &r1)[0].spec.env.clone();
    assert_eq!(
        env1.get("TOKEN").map(String::as_str),
        Some("value-one-9f3a")
    );
    assert_eq!(env1.get("PLAIN").map(String::as_str), Some("p-value"));

    api.secret_rotate("tok", "value-two-71bc").await.ok();
    let r2 = api.trigger_ok("sec").await["id"]
        .as_str()
        .unwrap()
        .to_string();
    api.wait_terminal(&r2, 30).await;
    let env2 = run_containers(&w, &r2)[0].spec.env.clone();
    assert_eq!(
        env2.get("TOKEN").map(String::as_str),
        Some("value-two-71bc")
    );
    assert_eq!(
        run_containers(&w, &r1)[0]
            .spec
            .env
            .get("TOKEN")
            .map(String::as_str),
        Some("value-one-9f3a"),
        "the first run keeps its version"
    );

    api.delete("/v2/secrets/tok")
        .await
        .expect_error(409, "conflict");
    let r3 = api.trigger_ok("nosec").await["id"]
        .as_str()
        .unwrap()
        .to_string();
    api.wait_terminal(&r3, 30).await;
    assert!(!run_containers(&w, &r3)[0].spec.env.contains_key("TOKEN"));

    let mut surfaces = vec![
        api.cron_get("sec").await.text(),
        api.run_get(&r1).await.text(),
    ];
    surfaces.push(
        api.events_of(&[])
            .await
            .iter()
            .map(|e| e.to_string())
            .collect::<Vec<_>>()
            .join("\n"),
    );
    for s in surfaces {
        assert!(
            !s.contains("value-one-9f3a") && !s.contains("value-two-71bc"),
            "secret leaked"
        );
    }
    f.shutdown().await;
}

/// v2.md §11.2 and §11.10: an app that a cron names cannot be removed (`409`, naming the
/// cron); its cron runs; once the cron is removed the app goes. A manual run of a cron of a
/// stopped app works. Negative control: the same removal succeeds after the cron is gone.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn app_with_a_cron_cannot_be_removed_until_the_cron_is() {
    let f = Fleet::single().await;
    let api = f.api();
    let w = f.world();
    exit_when(&w, "audit", 0, ms(200));
    api.deploy(svc_app("ledger", 0.1)).await.ok();
    let d = api.cron_deploy(cron_json("audit").app("ledger")).await;
    assert_eq!(d["app_id"], "ledger", "{d}");

    let e = api.remove_app("ledger").await.expect_error(409, "conflict");
    assert!(e.message.contains("audit"), "{e:?}");
    assert_eq!(api.get_app("ledger").await.status, 200);

    api.app_action("ledger", "stop").await.ok();
    let run = api.trigger_ok("audit").await["id"]
        .as_str()
        .unwrap()
        .to_string();
    let done = api.wait_terminal(&run, 30).await;
    assert_eq!(
        done["state"], "succeeded",
        "a stopped app's cron can be run by hand: {done}"
    );

    api.cron_delete("audit").await.ok();
    let rm = api.remove_app("ledger").await.ok();
    assert_eq!(rm["removed"], true);
    f.shutdown().await;
}

/// §12.2, COR-104: `run.started` once per attempt and exactly one of `run.succeeded`,
/// `run.failed`, `run.cancelled` per run, each with exactly the keys `run_id`, `cron_id`,
/// `attempt`, `exit_code`, `message`; the envelope's `app_id` is the cron's app and
/// `machine_id` the machine of the attempt; no `cron.*` event exists. Negative control: the
/// retried run has two `run.started`, which a once-per-run emitter would not.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn run_events_carry_exactly_the_documented_data() {
    let f = Fleet::single().await;
    let api = f.api();
    let w = f.world();
    api.deploy(svc_app("evapp", 0.1)).await.ok();
    exit_when(&w, "ev1", 0, ms(300));
    exit_when(&w, "ev2", 3, ms(200));
    api.cron_deploy(cron_json("ev1").app("evapp")).await;
    api.cron_deploy(cron_json("ev2").app("evapp").retries(1))
        .await;
    api.cron_deploy(cron_json("ev3")).await;

    let r1 = api.trigger_ok("ev1").await["id"]
        .as_str()
        .unwrap()
        .to_string();
    api.wait_terminal(&r1, 30).await;
    let r2 = api.trigger_ok("ev2").await["id"]
        .as_str()
        .unwrap()
        .to_string();
    api.wait_terminal(&r2, 40).await;
    let r3 = api.trigger_ok("ev3").await["id"]
        .as_str()
        .unwrap()
        .to_string();
    api.wait_run(&r3, "running", 30).await;
    api.run_cancel(&r3).await.ok();
    api.wait_terminal(&r3, 30).await;

    let events = api.events_of(&["run.*"]).await;
    let of = |run: &str| -> Vec<Value> {
        events
            .iter()
            .filter(|e| e["data"]["run_id"] == json!(run))
            .cloned()
            .collect()
    };
    let keys: BTreeSet<&str> = ["run_id", "cron_id", "attempt", "exit_code", "message"].into();
    for e in &events {
        let got: BTreeSet<&str> = e["data"]
            .as_object()
            .unwrap()
            .keys()
            .map(String::as_str)
            .collect();
        assert_eq!(got, keys, "{e}");
        assert_eq!(e["id"], e["cursor"]);
    }
    let types = |run: &str| -> Vec<String> {
        of(run)
            .iter()
            .map(|e| e["type"].as_str().unwrap().to_string())
            .collect()
    };
    assert_eq!(types(&r1), ["run.started", "run.succeeded"]);
    assert_eq!(types(&r2), ["run.started", "run.started", "run.failed"]);
    assert_eq!(types(&r3), ["run.started", "run.cancelled"]);

    let e1 = of(&r1);
    assert_eq!(e1[0]["data"]["attempt"], 1);
    assert_eq!(e1[0]["data"]["exit_code"], Value::Null);
    assert_eq!(e1[1]["data"]["exit_code"], 0);
    assert_eq!(e1[1]["data"]["cron_id"], "ev1");
    let e2 = of(&r2);
    assert_eq!(
        (
            e2[0]["data"]["attempt"].clone(),
            e2[1]["data"]["attempt"].clone(),
            e2[2]["data"]["attempt"].clone()
        ),
        (json!(1), json!(2), json!(2))
    );
    assert!(e2[2]["data"]["message"].is_string(), "{}", e2[2]);
    assert!(of(&r3)[1]["data"]["message"].is_string());

    for e in of(&r3) {
        assert_eq!(e["app_id"], Value::Null, "a cron without an app: {e}");
    }
    let all = api.events_of(&[]).await;
    assert!(
        all.iter()
            .all(|e| !e["type"].as_str().unwrap().starts_with("cron.")),
        "v2.md §12.2 has no cron.* events"
    );
    f.shutdown().await;
}

/// §12.2 (envelope column "app / machine" of the run events), COR-104: the envelope of a run
/// event names the cron's app, and the machine of the attempt for `run.started`.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn run_events_envelope_names_the_app_and_the_machine() {
    let f = Fleet::single().await;
    let api = f.api();
    let w = f.world();
    api.deploy(svc_app("envapp", 0.1)).await.ok();
    exit_when(&w, "env1", 0, ms(300));
    api.cron_deploy(cron_json("env1").app("envapp")).await;
    let r1 = api.trigger_ok("env1").await["id"]
        .as_str()
        .unwrap()
        .to_string();
    api.wait_terminal(&r1, 30).await;
    let events: Vec<Value> = api
        .events_of(&["run.*"])
        .await
        .into_iter()
        .filter(|e| e["data"]["run_id"] == json!(r1))
        .collect();
    assert_eq!(events.len(), 2, "{events:?}");
    for e in &events {
        assert_eq!(e["app_id"], "envapp", "run events name the cron's app: {e}");
    }
    assert_eq!(
        events[0]["machine_id"],
        json!(f.id(0)),
        "run.started names the machine: {}",
        events[0]
    );
    f.shutdown().await;
}

// ═════════════════════════════════ schedule: the simulated clock ═════════════════════════════════

fn expect_occurrences(got: &BTreeSet<(String, i64)>, cron: &str, want: &[i64], label: &str) {
    let key = format!("_crons/{cron}");
    let mut have: Vec<i64> = got
        .iter()
        .filter(|(k, _)| *k == key)
        .map(|(_, t)| *t)
        .collect();
    have.sort_unstable();
    assert_eq!(have, want, "{label}: occurrences of {cron}");
}

async fn dst_fleet(crons: &[(&str, &str, &str)]) -> Fleet {
    let f = Fleet::single().await;
    let api = f.api();
    for (id, schedule, tz) in crons {
        api.cron_deploy(cron_json(id).schedule(schedule).timezone(tz))
            .await;
    }
    f
}

/// EDGE-028 (gap): on the day the clocks go forward a daily time inside the gap fires once,
/// at the first instant after the gap, and the days around fire at their own times; a cron in
/// UTC is unaffected. Decisions are the daemon's cron pass at a simulated leader clock over
/// the committed declarations of a real cluster. Negative control: the days before and after
/// are found at the expected instants, so the sampling sees occurrences at all.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn dst_gap_day_fires_once_after_the_gap() {
    let f = dst_fleet(&[
        ("mad", "30 2 * * *", "Europe/Madrid"),
        ("ny", "30 2 * * *", "America/New_York"),
        ("utc", "30 2 * * *", "UTC"),
    ])
    .await;
    let from = utc_ms(2027, 3, 12, 12, 0);
    let to = utc_ms(2027, 3, 30, 0, 0);
    let got = simulated_occurrences(&f.c, 0, from, to, MINUTE);
    // Europe/Madrid: 2027-03-28 01:00 UTC is 02:00 CET, clocks go to 03:00 CEST
    let mut mad_want = Vec::new();
    for d in 12..=29 {
        // local 02:30, except the gap day (28th) at 03:00 CEST = 01:00 UTC
        let t = match d {
            28 => utc_ms(2027, 3, 28, 1, 0),
            d if d < 28 => utc_ms(2027, 3, d, 1, 30),
            d => utc_ms(2027, 3, d, 0, 30),
        };
        if t > from && t <= to {
            mad_want.push(t);
        }
    }
    expect_occurrences(&got, "mad", &mad_want, "Europe/Madrid across 2027-03-28");
    // America/New_York: 2027-03-14 07:00 UTC is 02:00 EST, clocks go to 03:00 EDT
    let mut ny_want = Vec::new();
    for d in 12..=29 {
        let t = match d {
            14 => utc_ms(2027, 3, 14, 7, 0),
            d if d < 14 => utc_ms(2027, 3, d, 7, 30),
            d => utc_ms(2027, 3, d, 6, 30),
        };
        if t > from && t <= to {
            ny_want.push(t);
        }
    }
    expect_occurrences(&got, "ny", &ny_want, "America/New_York across 2027-03-14");
    let utc_want: Vec<i64> = (13..=29).map(|d| utc_ms(2027, 3, d, 2, 30)).collect();
    expect_occurrences(&got, "utc", &utc_want, "UTC is unaffected");
    f.shutdown().await;
}

/// EDGE-028 (overlap): on the day the clocks go back a local time that happens twice fires
/// once, at its first occurrence; a cron in UTC is unaffected. Same method as the gap test.
/// Negative control: the neighbouring days are each found once at the expected instants.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn dst_overlap_day_fires_once_at_the_first_occurrence() {
    let f = dst_fleet(&[
        ("ny", "30 1 * * *", "America/New_York"),
        ("mad", "30 2 * * *", "Europe/Madrid"),
        ("utc", "30 1 * * *", "UTC"),
    ])
    .await;
    // New York: 2027-11-07 06:00 UTC is 02:00 EDT -> 01:00 EST; 01:30 happens at 05:30Z and 06:30Z
    let from = utc_ms(2027, 11, 4, 12, 0);
    let to = utc_ms(2027, 11, 9, 0, 0);
    let got = simulated_occurrences(&f.c, 0, from, to, MINUTE);
    expect_occurrences(
        &got,
        "ny",
        &[
            utc_ms(2027, 11, 5, 5, 30),
            utc_ms(2027, 11, 6, 5, 30),
            utc_ms(2027, 11, 7, 5, 30),
            utc_ms(2027, 11, 8, 6, 30),
        ],
        "America/New_York across 2027-11-07",
    );
    expect_occurrences(
        &got,
        "utc",
        &(5..=8)
            .map(|d| utc_ms(2027, 11, d, 1, 30))
            .collect::<Vec<_>>(),
        "UTC is unaffected",
    );
    // Madrid: 2027-10-31 01:00 UTC is 03:00 CEST -> 02:00 CET; 02:30 happens at 00:30Z and 01:30Z
    let from = utc_ms(2027, 10, 29, 12, 0);
    let to = utc_ms(2027, 11, 2, 0, 0);
    let got = simulated_occurrences(&f.c, 0, from, to, MINUTE);
    expect_occurrences(
        &got,
        "mad",
        &[
            utc_ms(2027, 10, 30, 0, 30),
            utc_ms(2027, 10, 31, 0, 30),
            utc_ms(2027, 11, 1, 1, 30),
        ],
        "Europe/Madrid across 2027-10-31",
    );
    f.shutdown().await;
}

/// COR-216 (calendar), EDGE-028 (ordinary days): a daily expression in a zone fires once per
/// day at its local time on days without a clock change, an hourly interval is anchored to the
/// epoch, and an every-minute expression gives one occurrence per minute. Same method as the
/// DST tests. Negative control: the same expression in UTC gives other instants.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn occurrences_on_ordinary_days_are_one_per_scheduled_time() {
    let f = dst_fleet(&[
        ("daily", "0 9 * * *", "Europe/Madrid"),
        ("daily-utc", "0 9 * * *", "UTC"),
        ("minutely", "* * * * *", "UTC"),
        ("kath", "30 7 * * *", "Asia/Kathmandu"),
    ])
    .await;
    let api = f.api();
    api.cron_deploy(cron_json("hourly").schedule("1h")).await;
    api.cron_deploy(cron_json("leap").schedule("0 12 29 2 *"))
        .await;
    let from = utc_ms(2027, 1, 10, 0, 0);
    let to = utc_ms(2027, 1, 17, 0, 0);
    let got = simulated_occurrences(&f.c, 0, from, to, MINUTE);
    expect_occurrences(
        &got,
        "daily",
        &(10..=16)
            .map(|d| utc_ms(2027, 1, d, 8, 0))
            .collect::<Vec<_>>(),
        "09:00 CET",
    );
    expect_occurrences(
        &got,
        "daily-utc",
        &(10..=16)
            .map(|d| utc_ms(2027, 1, d, 9, 0))
            .collect::<Vec<_>>(),
        "09:00 UTC (control)",
    );
    expect_occurrences(
        &got,
        "kath",
        &(10..=16)
            .map(|d| utc_ms(2027, 1, d, 1, 45))
            .collect::<Vec<_>>(),
        "07:30 +05:45",
    );
    let hourly: Vec<i64> = got
        .iter()
        .filter(|(k, _)| k == "_crons/hourly")
        .map(|(_, t)| *t)
        .collect();
    assert_eq!(hourly.len(), 7 * 24, "one per hour after the window start");
    assert!(
        hourly.iter().all(|t| t % 3_600_000 == 0),
        "multiples of the interval"
    );
    let minutely = got.iter().filter(|(k, _)| k == "_crons/minutely").count();
    assert_eq!(minutely as i64, (to - from) / MINUTE);
    assert_eq!(
        got.iter().filter(|(k, _)| k == "_crons/leap").count(),
        0,
        "not on 29 February 2027"
    );
    let leap = simulated_occurrences(
        &f.c,
        0,
        utc_ms(2028, 2, 28, 0, 0),
        utc_ms(2028, 3, 2, 0, 0),
        MINUTE,
    );
    expect_occurrences(&leap, "leap", &[utc_ms(2028, 2, 29, 12, 0)], "leap day");
    f.shutdown().await;
}

// ═════════════════════════════════ schedule: real minute boundaries ═════════════════════════════════

/// COR-216 (1), (7), CON-020 (no duplicate) [B]: a run starts at each occurrence of an every-
/// minute expression and of an every-minute interval (exactly one per boundary, started within
/// 5 s of it, none before the first boundary), and a `2m` interval fires only at the multiples
/// of two minutes since the epoch, however it was deployed; a redeploy with another field and a
/// restart of the daemon in between shift and duplicate nothing, and the run carries the
/// revision of the redeploy. Negative control: the `2m` cron has exactly one run in a window of
/// two boundaries (an anchor at deploy time would give 0 or 2).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn scheduled_runs_start_at_each_occurrence_on_the_epoch_grid() {
    let mut f = Fleet::single().await;
    let api = f.api();
    let w = f.world();
    for c in ["gexp", "gint", "gint2"] {
        exit_when(&w, c, 0, ms(100));
    }
    wait_second(4, 12).await;
    api.cron_deploy(cron_json("gexp").schedule("* * * * *"))
        .await;
    api.cron_deploy(cron_json("gint").schedule("1m")).await;
    api.cron_deploy(cron_json("gint2").schedule("2m")).await;
    let deployed = now();
    let b1 = next_minute(deployed);
    let b2 = b1 + MINUTE;

    tokio::time::sleep(ms(2000)).await;
    for c in ["gexp", "gint", "gint2"] {
        assert!(
            api.runs_of(c).await.is_empty(),
            "{c}: a new cron fires nothing before its first occurrence"
        );
    }
    let up1 = api
        .cron_deploy(cron_json("gexp").schedule("* * * * *").label("v", "2"))
        .await;
    assert_eq!(up1["action"], "updated");
    let rev = up1["revision"].as_u64().unwrap();
    api.cron_deploy(cron_json("gint2").schedule("2m").timeout_ms(600_000))
        .await;
    f.bounce(0).await;
    assert!(
        now() < b1 - 3000,
        "the churn must end before the first boundary"
    );

    sleep_until(b2 + 8000).await;
    let in_window = |c: String, b: i64| {
        let api = api.clone();
        async move {
            let runs: Vec<Value> = api
                .runs_of(&c)
                .await
                .into_iter()
                .filter(|r| minute_of(r["created_at"].as_i64().unwrap()) == b)
                .collect();
            runs
        }
    };
    for c in ["gexp", "gint"] {
        let all = api.runs_of(c).await;
        assert_eq!(all.len(), 2, "{c}: one run per boundary: {all:?}");
        for b in [b1, b2] {
            let r = in_window(c.to_string(), b).await;
            assert_eq!(r.len(), 1, "{c}: boundary {b}");
            let created = r[0]["created_at"].as_i64().unwrap();
            assert!(
                created >= b && created <= b + 5000,
                "{c}: created {} after {b}",
                created - b
            );
            let started = r[0]["started_at"].as_i64().expect("started");
            assert!(
                started >= b && started <= b + 5100,
                "{c}: started {} after {b}",
                started - b
            );
            assert_eq!(r[0]["state"], "succeeded");
        }
    }
    let gexp = api.runs_of("gexp").await;
    assert!(
        gexp.iter().all(|r| r["revision"] == json!(rev)),
        "scheduled runs carry the revision: {gexp:?}"
    );
    let even = if b1 % (2 * MINUTE) == 0 { b1 } else { b2 };
    let g2 = api.runs_of("gint2").await;
    assert_eq!(
        g2.len(),
        1,
        "2m fires at multiples of 120 s since the epoch only: {g2:?}"
    );
    let c2 = g2[0]["created_at"].as_i64().unwrap();
    assert!(
        c2 >= even && c2 <= even + 5000,
        "created {} after the even boundary",
        c2 - even
    );
    f.shutdown().await;
}

/// COR-216 (4), (7), v2.md §7.3: an expression is evaluated in the cron's IANA timezone,
/// zones with non-whole-hour offsets included. Each cron has the local minute and hour of the
/// next UTC minute boundary in its zone and starts exactly then; the same expression of one
/// zone declared in UTC does not start. Negative control: that UTC cron has zero runs.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn expressions_are_evaluated_in_the_declared_timezone() {
    use chrono::{TimeZone, Timelike};
    let f = Fleet::single().await;
    let api = f.api();
    let w = f.world();
    wait_second(5, 18).await;
    let b = next_minute(now());
    let local = |tz: &str| {
        let z: chrono_tz::Tz = tz.parse().unwrap();
        let t = chrono::Utc
            .timestamp_millis_opt(b)
            .unwrap()
            .with_timezone(&z);
        format!("{} {} * * *", t.minute(), t.hour())
    };
    let zones = [
        ("tzk", "Asia/Kathmandu"),
        ("tzj", "America/St_Johns"),
        ("tzm", "Europe/Madrid"),
        ("tzu", "UTC"),
        ("tza", "Pacific/Auckland"),
    ];
    for (id, tz) in zones {
        exit_when(&w, id, 0, ms(100));
        api.cron_deploy(cron_json(id).schedule(&local(tz)).timezone(tz))
            .await;
    }
    // control: Kathmandu's expression read as UTC is a different instant
    exit_when(&w, "tzx", 0, ms(100));
    api.cron_deploy(cron_json("tzx").schedule(&local("Asia/Kathmandu")))
        .await;
    sleep_until(b + 8000).await;
    for (id, tz) in zones {
        let runs = api.runs_of(id).await;
        assert_eq!(runs.len(), 1, "{id} ({tz}): {runs:?}");
        let c = runs[0]["created_at"].as_i64().unwrap();
        assert!(
            c >= b && c <= b + 5000,
            "{id} ({tz}): created {} after the boundary",
            c - b
        );
    }
    assert!(
        api.runs_of("tzx").await.is_empty(),
        "a cron in UTC with Kathmandu's expression fired"
    );
    f.shutdown().await;
}

/// COR-101 [B]: a manual run consumes no occurrence and moves nothing in the schedule: an
/// every-minute cron triggered at second 30 runs at once and its next occurrence still starts
/// at the boundary, so the list shows two runs that minute. Negative control: before the
/// boundary the list holds only the manual run.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn manual_run_does_not_consume_the_next_occurrence() {
    let f = Fleet::single().await;
    let api = f.api();
    let w = f.world();
    exit_when(&w, "man", 0, ms(100));
    wait_second(5, 12).await;
    api.cron_deploy(cron_json("man").schedule("* * * * *"))
        .await;
    wait_second(30, 34).await;
    let t = now();
    let b = next_minute(t);
    let manual = api.trigger_ok("man").await;
    let mid = manual["id"].as_str().unwrap().to_string();
    api.wait_terminal(&mid, 20).await;
    let before = api.runs_of("man").await;
    assert_eq!(before.len(), 1, "only the manual run before the boundary");
    let created = before[0]["created_at"].as_i64().unwrap();
    assert!(created >= t - 500 && created < t + 3000, "started at once");

    sleep_until(b + 8000).await;
    let after = api.runs_of("man").await;
    assert_eq!(after.len(), 2, "{after:?}");
    let sched: Vec<&Value> = after.iter().filter(|r| r["id"] != json!(mid)).collect();
    assert_eq!(sched.len(), 1);
    let c = sched[0]["created_at"].as_i64().unwrap();
    assert!(
        c >= b && c <= b + 5000,
        "the scheduled run started {} after the boundary",
        c - b
    );
    f.shutdown().await;
}

/// §11.10, COR-098 (DECISIONS 25): an occurrence that falls while a run is active starts its own
/// run within the cron pass interval plus 5 s of its minute; the active run goes on untouched
/// (not stopped, cancelled or failed, still attempt 1) and a trigger meanwhile is a third run.
/// Cancelling the first run then ends that run only. Negative control: the next occurrence after
/// the cancel starts a run too, so the schedule was never held.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn occurrence_during_a_run_starts_its_own_run_and_the_first_goes_on() {
    let f = Fleet::single().await;
    let api = f.api();
    let w = f.world();
    wait_second(4, 12).await;
    api.cron_deploy(cron_json("busy").schedule("* * * * *"))
        .await;
    let b1 = next_minute(now());
    let b2 = b1 + MINUTE;
    let b3 = b2 + MINUTE;
    sleep_until(b1 + 6000).await;
    let first = api.runs_of("busy").await;
    assert_eq!(first.len(), 1, "{first:?}");
    let id = first[0]["id"].as_str().unwrap().to_string();
    api.wait_run(&id, "running", 20).await;
    let manual = api.trigger("busy").await;
    assert_eq!(
        manual.status,
        201,
        "a trigger during a run is not a conflict: {}",
        manual.summary()
    );
    let manual_id = manual.json["id"].as_str().unwrap().to_string();

    sleep_until(b2 + 8000).await;
    let mid = api.runs_of("busy").await;
    assert_eq!(
        mid.len(),
        3,
        "the first run, the manual one and the occurrence at the second boundary: {mid:?}"
    );
    let at_b2: Vec<&Value> = mid
        .iter()
        .filter(|r| r["id"] != json!(id) && r["id"] != json!(manual_id))
        .collect();
    assert_eq!(at_b2.len(), 1, "{mid:?}");
    let second_id = at_b2[0]["id"].as_str().unwrap().to_string();
    let created = at_b2[0]["created_at"].as_i64().unwrap();
    assert!(
        created >= b2 && created <= b2 + 5000,
        "the occurrence's run was created {} after b2",
        created - b2
    );
    api.wait_run(&second_id, "running", 20).await;
    let still = api.run_get(&id).await.ok();
    assert_eq!(
        still["state"], "running",
        "the first run is left alone: {still}"
    );
    assert_eq!(still["attempt"], 1, "{still}");
    assert_eq!(run_calls(&w, &id, Op::Stop), 0, "nobody stopped it");
    assert_eq!(run_containers(&w, &id).len(), 1);

    // cancelling the first run ends it and nothing else
    api.run_cancel(&id).await.ok();
    api.wait_run(&id, "cancelled", 20).await;
    for other in [&second_id, &manual_id] {
        assert_eq!(
            api.run_state(other).await,
            "running",
            "cancelling one run must not touch run {other}"
        );
    }

    sleep_until(b3 + 8000).await;
    let end = api.runs_of("busy").await;
    assert_eq!(end.len(), 4, "{end:?}");
    let newest = end[0]["created_at"].as_i64().unwrap();
    assert!(
        newest >= b3 && newest <= b3 + 5000,
        "{} after b3",
        newest - b3
    );
    f.shutdown().await;
}

/// v2.md §11.2 (`:stop` stops app pods and handler runs; it names no crons): a cron of a
/// stopped app keeps its schedule. Negative control: the cron of the app that is not stopped
/// runs at the same boundary.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cron_of_a_stopped_app_keeps_its_schedule() {
    let f = Fleet::single().await;
    let api = f.api();
    let w = f.world();
    api.deploy(svc_app("sleeper", 0.1)).await.ok();
    api.deploy(svc_app("awake", 0.1)).await.ok();
    exit_when(&w, "cs", 0, ms(100));
    exit_when(&w, "ca", 0, ms(100));
    api.app_action("sleeper", "stop").await.ok();
    wait_second(5, 15).await;
    api.cron_deploy(cron_json("cs").schedule("* * * * *").app("sleeper"))
        .await;
    api.cron_deploy(cron_json("ca").schedule("* * * * *").app("awake"))
        .await;
    let b = next_minute(now());
    sleep_until(b + 8000).await;
    assert_eq!(
        api.runs_of("ca").await.len(),
        1,
        "control: the running app's cron fired"
    );
    assert_eq!(
        api.runs_of("cs").await.len(),
        1,
        "the stopped app's cron fired too"
    );
    f.shutdown().await;
}

/// REC-201 [B]: when every controller is stopped across occurrences, no run is created for the
/// occurrences inside the outage (no replay, no burst after recovery), the next occurrence
/// fires once on time, and a cron that was paused before stays paused while one that was not
/// is not left paused. Negative control: the `live` cron does fire again after recovery, and
/// the outage covered two boundaries.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn occurrences_missed_while_the_control_plane_was_down_are_skipped() {
    let mut f = Fleet::new(3, 3).await;
    let w = f.world();
    exit_when(&w, "live", 0, ms(100));
    exit_when(&w, "held", 0, ms(100));
    wait_second(38, 46).await;
    let api = f.api();
    api.cron_deploy(cron_json("live").schedule("* * * * *"))
        .await;
    api.cron_deploy(cron_json("held").schedule("* * * * *"))
        .await;
    api.cron_action("held", "pause").await.ok();
    let down = now();
    let b1 = next_minute(down);
    let b2 = b1 + MINUTE;
    let b3 = b2 + MINUTE;
    f.kill_all().await;
    sleep_until(b2 + 15_000).await;
    f.start_all().await;
    let up = now();
    assert!(
        up < b3 - 3000,
        "recovery must finish before the next boundary"
    );
    let api = f.api();
    wait_until(secs(30), "the API answers after the restart", || async {
        (api.get("/v2/crons").await.status == 200).then_some(())
    })
    .await;
    assert!(
        api.runs_of("live").await.is_empty(),
        "occurrences of the outage were replayed after recovery"
    );
    sleep_until(b3 + 8000).await;
    let runs = api.runs_of("live").await;
    assert_eq!(runs.len(), 1, "{runs:?}");
    let c = runs[0]["created_at"].as_i64().unwrap();
    assert!(
        c >= b3 && c <= b3 + 5000,
        "the next occurrence fired {} after b3",
        c - b3
    );
    assert!(
        api.runs_of("held").await.is_empty(),
        "a paused cron stays paused"
    );
    f.shutdown().await;
}

/// COR-102, IDM-011: a paused cron fires nothing, however many occurrences pass, also after a
/// redeploy and after every controller restarted; pause and resume repeated are no-ops that
/// lose nothing; after resume nothing missed is replayed and the next occurrence fires once.
/// Negative control: the cron that is never paused fired at every boundary meanwhile.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn pause_survives_redeploy_and_restarts_and_resume_never_backfills() {
    let mut f = Fleet::new(3, 3).await;
    let w = f.world();
    exit_when(&w, "tick", 0, ms(100));
    exit_when(&w, "ctl", 0, ms(100));
    wait_second(2, 6).await;
    let api = f.api();
    api.cron_deploy(cron_json("tick").schedule("* * * * *"))
        .await;
    api.cron_deploy(cron_json("ctl").schedule("* * * * *"))
        .await;
    for _ in 0..2 {
        assert_eq!(api.cron_action("tick", "pause").await.ok(), json!({}));
    }
    let up = api
        .cron_deploy(cron_json("tick").schedule("* * * * *").label("v", "2"))
        .await;
    assert_eq!(up["action"], "updated");
    for i in 0..3 {
        f.bounce(i).await;
    }
    let api = f.api();
    let b1 = next_minute(now());
    let b2 = b1 + MINUTE;
    let b3 = b2 + MINUTE;
    sleep_until(b2 + 5000).await;
    assert!(api.runs_of("tick").await.is_empty(), "a paused cron fired");
    assert_eq!(
        api.runs_of("ctl").await.len(),
        2,
        "control: the schedule was alive"
    );

    for _ in 0..2 {
        assert_eq!(api.cron_action("tick", "resume").await.ok(), json!({}));
    }
    tokio::time::sleep(secs(4)).await;
    assert!(
        api.runs_of("tick").await.is_empty(),
        "resume replayed a missed occurrence"
    );
    sleep_until(b3 + 8000).await;
    let runs = api.runs_of("tick").await;
    assert_eq!(runs.len(), 1, "{runs:?}");
    let c = runs[0]["created_at"].as_i64().unwrap();
    assert!(c >= b3 && c <= b3 + 5000, "{} after b3", c - b3);
    f.shutdown().await;
}

/// CON-020, FT-030, REC-021 [B]: while the leader is killed just before three successive
/// boundaries (and brought back after), every occurrence of an every-minute expression and of
/// a `1m` interval has exactly one run: none doubled, none lost. Negative control: three
/// boundaries gave three runs per cron, and the killed node was the leader each time.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn no_occurrence_runs_twice_across_leader_changes() {
    let mut f = Fleet::new(3, 3).await;
    let w = f.world();
    exit_when(&w, "lx", 0, ms(100));
    exit_when(&w, "li", 0, ms(100));
    wait_second(2, 8).await;
    let api = f.api();
    api.cron_deploy(cron_json("lx").schedule("* * * * *")).await;
    api.cron_deploy(cron_json("li").schedule("1m")).await;
    let mut boundaries = Vec::new();
    for _ in 0..3 {
        let b = next_minute(now());
        boundaries.push(b);
        sleep_until(b - 2500).await;
        let leader = f.leader().await;
        f.c.kill(leader).await;
        sleep_until(b + 12_000).await;
        f.c.start(leader).await;
        f.wait_local(leader).await;
    }
    let api = f.api();
    sleep_until(boundaries[2] + 14_000).await;
    for c in ["lx", "li"] {
        let runs = api.runs_of(c).await;
        assert_eq!(runs.len(), 3, "{c}: {runs:?}");
        for b in &boundaries {
            let at: Vec<i64> = created_times(&runs)
                .into_iter()
                .filter(|t| *t >= *b && *t < *b + 12_000)
                .collect();
            assert_eq!(at.len(), 1, "{c}: boundary {b} has {} runs", at.len());
        }
    }
    f.shutdown().await;
}

// ═════════════════════════════════ no concurrency limit ═════════════════════════════════

/// COR-098 (DECISIONS 25), v2.md §11.10: an every-minute cron whose container runs 150 s gets a
/// run at every one of six successive minutes while the earlier ones are still running. Each
/// run's first attempt starts within the cron pass interval plus 5 s of its minute; from the
/// third occurrence on several runs run at once (sampled every 500 ms); no run is ever seen
/// cancelled or failed, none is stopped, and every run ends `succeeded` on its first attempt.
/// Negative control: a build that skips an occurrence while a run is active leaves minutes
/// without a run, which the one-run-per-minute check names; the peak of overlapping runs is
/// asserted so the observation cannot pass vacuously.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn overlapping_occurrences_each_get_a_run_and_none_is_skipped_or_disturbed() {
    let f = Fleet::single().await;
    let api = f.api();
    let w = f.world();
    exit_when(&w, "ovl", 0, secs(150));
    wait_second(4, 12).await;
    api.cron_deploy(cron_json("ovl").schedule("* * * * *"))
        .await;
    let b1 = next_minute(now());
    let bounds: Vec<i64> = (0..6).map(|k| b1 + k * MINUTE).collect();
    let sampler = RunSampler::start(api.clone(), "ovl", bounds[2] + 6000);

    sleep_until(bounds[5] + 8000).await;
    let runs = api.runs_of("ovl").await;
    assert_eq!(runs.len(), 6, "one run per minute, none skipped: {runs:?}");
    for b in &bounds {
        let at: Vec<&Value> = runs
            .iter()
            .filter(|r| minute_of(r["created_at"].as_i64().unwrap()) == *b)
            .collect();
        assert_eq!(at.len(), 1, "minute {b} has {} runs: {runs:?}", at.len());
        let created = at[0]["created_at"].as_i64().unwrap();
        assert!(
            created >= *b && created <= *b + 5000,
            "created {} after its minute",
            created - b
        );
        let started = at[0]["started_at"]
            .as_i64()
            .expect("its first attempt started");
        assert!(
            started >= *b && started <= *b + 5100,
            "the first attempt started {} after its minute",
            started - b
        );
    }

    let mut finals = Vec::new();
    for r in &runs {
        finals.push(api.wait_terminal(r["id"].as_str().unwrap(), 220).await);
    }
    let seen = sampler.finish().await;
    assert!(seen.samples > 600, "sampled {} times", seen.samples);
    assert!(
        seen.peak_running >= 3,
        "from the third occurrence on three runs of 150 s overlap, saw at most {}",
        seen.peak_running
    );
    for done in &finals {
        assert_eq!(done["state"], "succeeded", "{done}");
        assert_eq!(done["attempt"], 1, "{done}");
        assert_eq!(done["exit_code"], 0, "{done}");
        assert_eq!(done["message"], Value::Null, "{done}");
        let id = done["id"].as_str().unwrap();
        let states = &seen.states[id];
        assert!(
            states
                .iter()
                .all(|s| ["pending", "running", "succeeded"].contains(&s.as_str())),
            "run {id} was seen {states:?}"
        );
        assert_eq!(
            run_containers(&w, id).len(),
            1,
            "one attempt, one container"
        );
        assert_eq!(run_calls(&w, id, Op::Stop), 0, "run {id} was stopped");
        let lasted = done["finished_at"].as_i64().unwrap() - done["started_at"].as_i64().unwrap();
        assert!(lasted >= 140_000, "run {id} lasted {lasted} ms");
    }
    // each run was still running when the next one started
    let mut by_time = finals.clone();
    by_time.sort_by_key(|d| d["created_at"].as_i64().unwrap());
    for pair in by_time.windows(2) {
        assert!(
            pair[0]["finished_at"].as_i64().unwrap() > pair[1]["started_at"].as_i64().unwrap(),
            "runs {} and {} did not overlap",
            pair[0]["id"],
            pair[1]["id"]
        );
    }
    f.shutdown().await;
}

/// COR-098 (independence), COR-093, COR-094: two overlapping scheduled runs of a cron with
/// `retries = 1` and a 70 s timeout whose container runs 100 s each get their own two attempts:
/// every attempt is stopped about 70 s after its own start (not when the next minute's run
/// starts, which would be 60 s), the second attempt of a run starts after its first was stopped,
/// both runs end `failed` at attempt 2 with a message naming the timeout, and the runs'
/// attempts really overlapped. Negative control: the attempts of the first run end before the
/// attempts of the second one.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn overlapping_runs_keep_their_own_attempts_retries_and_timeouts() {
    let f = Fleet::single().await;
    let api = f.api();
    let w = f.world();
    exit_when(&w, "ovt", 0, secs(100));
    wait_second(4, 12).await;
    api.cron_deploy(
        cron_json("ovt")
            .schedule("* * * * *")
            .retries(1)
            .timeout_ms(70_000),
    )
    .await;
    let b1 = next_minute(now());
    let b2 = b1 + MINUTE;
    sleep_until(b2 + 8000).await;
    let runs = api.runs_of("ovt").await;
    assert_eq!(runs.len(), 2, "{runs:?}");
    let (second, first) = (&runs[0], &runs[1]);
    assert_eq!(minute_of(first["created_at"].as_i64().unwrap()), b1);
    assert_eq!(minute_of(second["created_at"].as_i64().unwrap()), b2);
    let a = first["id"].as_str().unwrap().to_string();
    let b = second["id"].as_str().unwrap().to_string();

    let a_done = api.wait_terminal(&a, 240).await;
    let b_done = api.wait_terminal(&b, 240).await;
    for (name, done) in [("first", &a_done), ("second", &b_done)] {
        assert_eq!(done["state"], "failed", "{name}: {done}");
        assert_eq!(done["attempt"], 2, "{name}: 1 + retries attempts: {done}");
        assert_eq!(
            done["exit_code"],
            Value::Null,
            "{name}: stopped, no exit: {done}"
        );
        assert!(
            done["message"]
                .as_str()
                .is_some_and(|m| m.contains("timed out")),
            "{name}: the message names the timeout: {done}"
        );
    }
    tokio::time::sleep(secs(3)).await;
    let spans_a = attempt_spans(&w, &a);
    let spans_b = attempt_spans(&w, &b);
    assert_eq!(
        (spans_a.len(), spans_b.len()),
        (2, 2),
        "two containers each"
    );
    for (name, spans) in [("first", &spans_a), ("second", &spans_b)] {
        for (k, (start, end)) in spans.iter().enumerate() {
            let held = end
                .unwrap_or_else(|| panic!("{name} run attempt {} was never stopped", k + 1))
                .duration_since(*start);
            assert!(
                held >= ms(68_000) && held <= secs(90),
                "{name} run attempt {} stopped after {held:?}, its timeout is 70 s from its own start",
                k + 1
            );
        }
        assert!(
            spans[1].0 >= spans[0].1.expect("attempt 1 ended"),
            "{name} run: attempt 2 started before attempt 1 ended"
        );
    }
    // Decision 85 (PR #43): the next attempt starts only after the timed-out attempt's container
    // is gone, that is after the last runtime `Stop` or `Remove` call on it, not just the first.
    let calls = w.calls();
    for (name, run) in [("first", &a), ("second", &b)] {
        let containers = run_containers(&w, run);
        let first_container = containers[0].spec.name.as_str();
        let attempt1_gone = calls
            .iter()
            .filter(|k| {
                matches!(k.op, Op::Stop | Op::Remove)
                    && k.container.as_deref() == Some(first_container)
            })
            .map(|k| k.at)
            .max()
            .unwrap_or_else(|| panic!("{name} run: {first_container} was never stopped"));
        let starts = start_instants(&w, run);
        assert!(
            starts[1] >= attempt1_gone,
            "{name} run: attempt 2 started {:?} before attempt 1's container was gone",
            attempt1_gone.duration_since(starts[1])
        );
        eprintln!(
            "OVERLAP {name} run: attempt 1 gone, attempt 2 started {:?} later",
            starts[1].duration_since(attempt1_gone)
        );
    }
    // PR #43 says a timed-out attempt now emits `pod.draining` and `pod.stopped`. It does not:
    // `state/rollout.rs::pod_event` emits nothing for a run's attempt (the tree's decision, see
    // its doc comment; v2.md 12.2 gives runs `run.*` events). Printed, not asserted: a question
    // for the orchestrator, see the report of the retest of fixes F1 to F4.
    let all_pod_events = api.events_of(&["pod.*"]).await;
    let of_the_runs: Vec<&Value> = all_pod_events
        .iter()
        .filter(|e| {
            let p = e["data"]["pod_id"].as_str().unwrap_or_default();
            p.contains(a.as_str()) || p.contains(b.as_str())
        })
        .collect();
    eprintln!(
        "OVERLAP {} pod.* events in all, {} of the two runs' attempts: {of_the_runs:?}",
        all_pod_events.len(),
        of_the_runs.len()
    );
    // the second run's first attempt began while the first run was still on its attempts
    assert!(
        spans_b[0].0 < spans_a[1].1.expect("the first run's last attempt ended"),
        "the two runs did not overlap"
    );
    assert!(
        a_done["finished_at"].as_i64().unwrap() < b_done["finished_at"].as_i64().unwrap(),
        "the first run ends first: {a_done} / {b_done}"
    );
    f.shutdown().await;
}

/// CON-020, REC-021, FT-030 [B] with overlapping runs: the leader of three controllers is killed
/// 2.5 s before each of three successive minute boundaries (an every-minute expression and a
/// `1m` interval, containers that run 100 s so several runs are active) and brought back after
/// the boundary; after the third, every controller is stopped and started again while the runs
/// of the last two minutes are still running. Every boundary has exactly one run of each cron
/// (none twice, none lost), every run ends `succeeded` on its first attempt with a single
/// container (the restarts neither started a second attempt nor failed a running one).
/// Negative control: four boundaries gave four runs per cron, the killed node was the leader each
/// time, and the restart really happened with runs active.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn no_occurrence_runs_twice_or_is_lost_when_leaders_change_and_every_controller_restarts_during_overlap()
 {
    let mut f = Fleet::new(3, 3).await;
    let w = f.world();
    exit_when(&w, "ox", 0, secs(100));
    exit_when(&w, "oi", 0, secs(100));
    wait_second(2, 8).await;
    let api = f.api();
    api.cron_deploy(cron_json("ox").schedule("* * * * *")).await;
    api.cron_deploy(cron_json("oi").schedule("1m")).await;
    let mut boundaries = Vec::new();
    for round in 0..4 {
        let b = next_minute(now());
        boundaries.push(b);
        if round < 3 {
            sleep_until(b - 2500).await;
            let leader = f.leader().await;
            f.c.kill(leader).await;
            sleep_until(b + 12_000).await;
            f.c.start(leader).await;
            f.wait_local(leader).await;
        }
        if round == 2 {
            sleep_until(b + 20_000).await;
            let active = w.running().len();
            assert!(
                active >= 4,
                "the restart must happen with runs active: {active}"
            );
            f.kill_all().await;
            f.start_all().await;
            assert!(
                now() < b + MINUTE - 3000,
                "every controller must be back before the next boundary"
            );
        }
    }
    let api = f.api();
    sleep_until(boundaries[3] + 14_000).await;
    let mut run_ids = Vec::new();
    for c in ["ox", "oi"] {
        let runs = api.runs_of(c).await;
        assert_eq!(runs.len(), 4, "{c}: {runs:?}");
        for b in &boundaries {
            let at: Vec<i64> = created_times(&runs)
                .into_iter()
                .filter(|t| *t >= *b && *t < *b + 12_000)
                .collect();
            assert_eq!(at.len(), 1, "{c}: boundary {b} has {} runs", at.len());
        }
        run_ids.extend(ids(&runs));
    }
    for id in &run_ids {
        let done = api.wait_terminal(id, 150).await;
        assert_eq!(done["state"], "succeeded", "{done}");
        assert_eq!(done["attempt"], 1, "{done}");
        assert_eq!(
            run_containers(&w, id).len(),
            1,
            "run {id}: one attempt only"
        );
        assert_eq!(
            run_calls(&w, id, Op::Start),
            1,
            "run {id} was started more than once"
        );
    }
    f.shutdown().await;
}

/// §11.10, COR-102, IDM-011 (pause, resume, delete with several active runs): a cron holding
/// one scheduled run and three manual ones (one triggered while paused, which works) is paused
/// right after its first occurrence: the next minute fires nothing, and the running scheduled run
/// is not stopped and ends `succeeded`. `DELETE` is `409` while any of the runs is active (all
/// four, then only the scheduled one after the manual ones were cancelled) and changes no
/// revision. After the resume nothing missed is replayed: the next occurrence, strictly after
/// the resume, starts one run within the pass interval plus 5 s. With two more manual runs
/// active and the cron paused again, `DELETE` stays `409` until every run ended, then removes the
/// cron and its runs. Negative control: the delete that was refused succeeds after the last run
/// ended, and the resumed schedule did fire.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cron_removal_waits_for_every_active_run_pause_holds_schedules_only_and_resume_never_backfills()
 {
    let f = Fleet::single().await;
    let api = f.api();
    let w = f.world();
    exit_when(&w, "hold", 0, secs(100));
    wait_second(4, 10).await;
    api.cron_deploy(cron_json("hold").schedule("* * * * *"))
        .await;
    let b1 = next_minute(now());
    let b2 = b1 + MINUTE;
    let b3 = b2 + MINUTE;
    sleep_until(b1 + 6000).await;
    let first = api.runs_of("hold").await;
    assert_eq!(first.len(), 1, "{first:?}");
    let scheduled = first[0]["id"].as_str().unwrap().to_string();
    api.wait_run(&scheduled, "running", 20).await;
    let m1 = api.trigger_ok("hold").await["id"]
        .as_str()
        .unwrap()
        .to_string();
    let m2 = api.trigger_ok("hold").await["id"]
        .as_str()
        .unwrap()
        .to_string();
    assert_eq!(api.cron_action("hold", "pause").await.ok(), json!({}));
    let m3 = api.trigger("hold").await;
    assert_eq!(
        m3.status,
        201,
        "a trigger works while paused: {}",
        m3.summary()
    );
    let m3 = m3.json["id"].as_str().unwrap().to_string();

    // the occurrence at b2 is held; the scheduled run goes on
    sleep_until(b2 + 8000).await;
    let held = api.runs_of("hold").await;
    assert_eq!(held.len(), 4, "a paused cron fired: {held:?}");
    assert!(
        held.iter()
            .all(|r| minute_of(r["created_at"].as_i64().unwrap()) == b1),
        "{held:?}"
    );
    assert_eq!(
        api.run_state(&scheduled).await,
        "running",
        "pause stops no run"
    );
    let rev = api.revision().await;
    for _ in 0..2 {
        api.cron_delete("hold").await.expect_error(409, "conflict");
    }
    assert_eq!(
        api.revision().await,
        rev,
        "a refused delete commits nothing"
    );
    for m in [&m1, &m2, &m3] {
        api.run_cancel(m).await.ok();
        api.wait_run(m, "cancelled", 20).await;
    }
    let e = api.cron_delete("hold").await.expect_error(409, "conflict");
    assert!(
        e.message.contains(&scheduled),
        "the scheduled run is still active and named: {e:?}"
    );
    assert_eq!(api.cron_get("hold").await.status, 200);

    // resume: nothing missed is replayed, the next occurrence fires once
    wait_second(22, 28).await;
    let resumed = now();
    assert!(
        resumed < b3 - 8000,
        "resume must leave time before the next minute"
    );
    for _ in 0..2 {
        assert_eq!(api.cron_action("hold", "resume").await.ok(), json!({}));
    }
    sleep_until(b3 - 3000).await;
    let before = api.runs_of("hold").await;
    assert_eq!(before.len(), 4, "resume replayed an occurrence: {before:?}");
    assert_eq!(
        api.run_state(&scheduled).await,
        "succeeded",
        "the run that was running when the pause committed went on to the end"
    );
    sleep_until(b3 + 8000).await;
    let after = api.runs_of("hold").await;
    assert_eq!(after.len(), 5, "{after:?}");
    let fresh = after
        .iter()
        .find(|r| minute_of(r["created_at"].as_i64().unwrap()) == b3)
        .expect("a run of the third minute");
    let created = fresh["created_at"].as_i64().unwrap();
    assert!(
        created >= b3 && created <= b3 + 5000,
        "{} after b3",
        created - b3
    );
    let r3 = fresh["id"].as_str().unwrap().to_string();

    // several active runs again, the schedule held so no more come
    let m4 = api.trigger_ok("hold").await["id"]
        .as_str()
        .unwrap()
        .to_string();
    let m5 = api.trigger_ok("hold").await["id"]
        .as_str()
        .unwrap()
        .to_string();
    api.cron_action("hold", "pause").await.ok();
    api.wait_run(&m4, "running", 20).await;
    api.wait_run(&m5, "running", 20).await;
    api.cron_delete("hold").await.expect_error(409, "conflict");
    api.run_cancel(&m4).await.ok();
    api.run_cancel(&m5).await.ok();
    api.wait_run(&m4, "cancelled", 20).await;
    api.wait_run(&m5, "cancelled", 20).await;
    api.cron_delete("hold").await.expect_error(409, "conflict"); // r3 is still running
    assert_eq!(api.run_state(&r3).await, "running");
    api.run_cancel(&r3).await.ok();
    api.wait_run(&r3, "cancelled", 20).await;
    let gone = api.cron_delete("hold").await.ok();
    assert_eq!(gone["removed"], true, "{gone}");
    assert_eq!(api.cron_get("hold").await.status, 404);
    assert_eq!(api.run_get(&r3).await.status, 404, "its runs go with it");
    f.shutdown().await;
}

// ═════════════════════════════════ exit codes and messages ═════════════════════════════════

/// COR-092, COR-093, v2.md §9 `CronRun.exit_code` and §12.2 `run.failed`: a run that is retried
/// and ends `failed` reports the exit code of its LAST attempt (3, 5 and 9 for three attempts),
/// in the run and in the `run.failed` event, with one `run.started` per attempt; a run whose
/// second attempt succeeds reports 0, not the 4 of its first. Negative control: the codes of
/// the attempts differ, so the first or the most common one cannot pass for the last.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn failed_run_of_a_retried_cron_carries_the_exit_code_of_its_last_attempt() {
    let f = Fleet::single().await;
    let api = f.api();
    let w = f.world();
    api.cron_deploy(cron_json("rx").retries(2)).await;
    let run = api.trigger_ok("rx").await["id"]
        .as_str()
        .unwrap()
        .to_string();
    end_attempt(&w, &run, 1, 3).await;
    end_attempt(&w, &run, 2, 5).await;
    end_attempt(&w, &run, 3, 9).await;
    let done = api.wait_terminal(&run, 40).await;
    assert_eq!(done["state"], "failed", "{done}");
    assert_eq!(done["attempt"], 3, "{done}");
    assert_eq!(done["exit_code"], 9, "the last attempt's code: {done}");
    assert!(
        done["message"].as_str().is_some_and(|m| m.contains('9')),
        "the message names the exit: {done}"
    );
    let events: Vec<Value> = api
        .events_of(&["run.*"])
        .await
        .into_iter()
        .filter(|e| e["data"]["run_id"] == json!(run))
        .collect();
    let types: Vec<&str> = events.iter().map(|e| e["type"].as_str().unwrap()).collect();
    assert_eq!(
        types,
        ["run.started", "run.started", "run.started", "run.failed"],
        "{events:?}"
    );
    assert_eq!(events[3]["data"]["exit_code"], 9);
    assert_eq!(events[3]["data"]["attempt"], 3);

    // a retry that succeeds: the run's exit code is the successful attempt's
    api.cron_deploy(cron_json("ry").retries(2)).await;
    let ok = api.trigger_ok("ry").await["id"]
        .as_str()
        .unwrap()
        .to_string();
    end_attempt(&w, &ok, 1, 4).await;
    end_attempt(&w, &ok, 2, 0).await;
    let done = api.wait_terminal(&ok, 40).await;
    assert_eq!(done["state"], "succeeded", "{done}");
    assert_eq!(done["attempt"], 2, "{done}");
    assert_eq!(done["exit_code"], 0, "{done}");
    f.shutdown().await;
}

/// COR-093, §9 `CronRun.message`, §12.2: an attempt that fails without an exit (its image cannot
/// be pulled) ends the run `failed` with no exit code and a message that says the pull failed,
/// for `retries = 0` (one attempt) and `retries = 1` (two attempts, both pulls tried), in the run
/// and in its `run.failed` event; no container ever existed. Negative control: a cron of a
/// pullable image beside it runs and succeeds in the same cluster.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn failure_that_is_not_an_exit_carries_a_message_saying_so() {
    let f = Fleet::single().await;
    let api = f.api();
    let w = f.world();
    exit_when(&w, "pullok", 0, ms(200));
    api.cron_deploy(cron_json("nopull0")).await;
    api.cron_deploy(cron_json("nopull1").retries(1)).await;
    api.cron_deploy(cron_json("pullok")).await;
    w.fail_pulls(&pinned("nopull0"), u32::MAX);
    w.fail_pulls(&pinned("nopull1"), u32::MAX);

    let good = api.trigger_ok("pullok").await["id"]
        .as_str()
        .unwrap()
        .to_string();
    assert_eq!(api.wait_terminal(&good, 30).await["state"], "succeeded");
    for (cron, attempts) in [("nopull0", 1), ("nopull1", 2)] {
        let run = api.trigger_ok(cron).await["id"]
            .as_str()
            .unwrap()
            .to_string();
        let done = api.wait_terminal(&run, 60).await;
        assert_eq!(done["state"], "failed", "{cron}: {done}");
        assert_eq!(done["attempt"], attempts, "{cron}: {done}");
        assert_eq!(
            done["exit_code"],
            Value::Null,
            "{cron}: no process exited: {done}"
        );
        let message = done["message"].as_str().unwrap_or_default().to_lowercase();
        assert!(
            message.contains("pull"),
            "{cron}: the message says the image could not be pulled: {done}"
        );
        assert!(
            !message.contains("exited with code"),
            "{cron}: nothing exited: {done}"
        );
        let failed: Vec<Value> = api
            .events_of(&["run.failed"])
            .await
            .into_iter()
            .filter(|e| e["data"]["run_id"] == json!(run))
            .collect();
        assert_eq!(failed.len(), 1, "{cron}: {failed:?}");
        assert_eq!(failed[0]["data"]["exit_code"], Value::Null);
        assert_eq!(failed[0]["data"]["message"], done["message"]);
        assert!(
            run_containers(&w, &run)
                .iter()
                .all(|c| c.state != nabedra_container_apps::types::ContainerState::Running),
            "{cron}: no container may run"
        );
    }
    f.shutdown().await;
}

// ═════════════════════════════════ retention ═════════════════════════════════

/// v2.md §11.10 (retention), COR-098: with many overlapping runs of one cron, the newest 100
/// finished runs (by creation) are kept, and a run that is `pending` or `running` is never
/// deleted, also when it is the oldest of all. One run is left running while 105 more are
/// triggered at once on a machine with three slots (most of them `pending`), and driven to their
/// end two at a time: the finished runs of the list never exceed 100, every run that leaves the
/// list had its container ended first (none disappears while pending or running), the oldest
/// running run is still there and `running` after 105 others finished, the five oldest finished
/// runs answer `404`, and when the long run finally ends it is the oldest finished one and goes
/// at once. Negative control: the list held exactly the 100 newest of the 105 before the long
/// run ended, so the trim does run.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn retention_with_overlapping_runs_keeps_active_runs_and_the_newest_hundred_finished() {
    let f = Fleet::exact(vec![Spec::exact(2.0, 4096, 50)], 1).await;
    let api = f.api();
    let w = f.world();
    api.cron_deploy(cron_json("ret2").cpu(0.6)).await;
    let long = api.trigger_ok("ret2").await["id"]
        .as_str()
        .unwrap()
        .to_string();
    api.wait_run(&long, "running", 30).await;
    let long_alloc = run_containers(&w, &long)[0].alloc().expect("alloc label");

    let futs: Vec<_> = (0..105)
        .map(|_| {
            let api = api.clone();
            async move { api.trigger("ret2").await }
        })
        .collect();
    let answers = together(futs).await;
    assert!(
        answers.iter().all(|r| r.status == 201),
        "{:?}",
        answers.iter().map(|r| r.summary()).collect::<Vec<_>>()
    );
    let mut made: Vec<(i64, String)> = answers
        .iter()
        .map(|r| {
            (
                r.json["created_at"].as_i64().unwrap(),
                r.json["id"].as_str().unwrap().to_string(),
            )
        })
        .collect();
    made.sort();
    assert_eq!(
        made.iter().map(|m| &m.1).collect::<BTreeSet<_>>().len(),
        105,
        "105 distinct runs"
    );

    let started = std::time::Instant::now();
    let mut previous: BTreeSet<String> = BTreeSet::new();
    let mut peak_pending = 0;
    let listed = loop {
        let listed = api.list_all("/v2/runs", &[("cron_id", "ret2")]).await;
        let finished = listed.iter().filter(|r| is_terminal(r)).count();
        assert!(finished <= 100, "{finished} finished runs are kept");
        assert!(
            listed
                .iter()
                .any(|r| r["id"] == json!(long) && r["state"] == json!("running")),
            "the long run must stay listed and running"
        );
        let now_listed: BTreeSet<String> = ids(&listed).into_iter().collect();
        for gone in previous.difference(&now_listed) {
            let cs = run_containers(&w, gone);
            assert!(
                !cs.is_empty() && cs.iter().all(|c| !c.running()),
                "run {gone} left the list while it was pending or running: {cs:?}"
            );
        }
        previous = listed
            .iter()
            .filter(|r| !is_terminal(r))
            .map(|r| r["id"].as_str().unwrap().to_string())
            .collect();
        peak_pending = peak_pending.max(listed.iter().filter(|r| r["state"] == "pending").count());
        let others: Vec<&Value> = listed
            .iter()
            .filter(|r| !is_terminal(r) && r["id"] != json!(long))
            .collect();
        if others.is_empty() {
            break listed;
        }
        assert!(
            started.elapsed() < secs(280),
            "{} runs still not finished",
            others.len()
        );
        for r in others.iter().filter(|r| r["state"] == "running") {
            let id = r["id"].as_str().unwrap();
            if let Some(alloc) = run_containers(&w, id).last().and_then(|c| c.alloc()) {
                w.exit_with(&alloc, 0);
            }
        }
        tokio::time::sleep(ms(100)).await;
    };
    assert!(
        peak_pending >= 50,
        "most of the runs must have waited pending (peak {peak_pending}): the machine has three slots"
    );
    // 100 newest of the 105 finished runs, plus the long run still running
    let want: BTreeSet<String> = made[5..].iter().map(|m| m.1.clone()).collect();
    let got: BTreeSet<String> = listed
        .iter()
        .filter(|r| is_terminal(r))
        .map(|r| r["id"].as_str().unwrap().to_string())
        .collect();
    assert_eq!(got, want, "the kept finished runs are the newest hundred");
    assert_eq!(listed.len(), 101, "{}", listed.len());
    for (_, gone) in &made[..5] {
        api.run_get(gone).await.expect_error(404, "not_found");
    }
    assert_eq!(api.run_state(&long).await, "running");
    assert_eq!(
        listed[100]["id"],
        json!(long),
        "the oldest run is last in the list"
    );

    // the long run ends: it is the oldest finished run and goes at once
    assert_eq!(w.exit_with(&long_alloc, 0), 1);
    wait_until(secs(60), "the long run is finished and trimmed", || async {
        (api.run_get(&long).await.status == 404).then_some(())
    })
    .await;
    let end = api.runs_of("ret2").await;
    assert_eq!(end.len(), 100, "{}", end.len());
    assert!(end.iter().all(is_terminal));
    f.shutdown().await;
}

// ═════════════════════════════════ usage of a run ═════════════════════════════════

/// COR-319 [B] (crons), v2.md §9 `CronRun.usage`, usage plan ("filled in when the run finishes"):
/// a run that has not finished has no usage; once it finished the usage appears after the first
/// settle (1 s here) with `group {"cron": id}`, `day` null, and figures that are the run pod's
/// reservation times the metered time (CPU 0.5 core, 256 MiB) for a container that ran 3 s,
/// within the plan's 25 ms bound plus the harness's report latency. The same holds for a run
/// whose machine was removed right after the run ended (the removal is allowed because the
/// machine holds no allocation any more). Negative control: the run before had a usage that
/// differs in resources from this one (another cron with 1 core and 64 MiB reads proportionally).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_finished_runs_usage_arrives_after_the_first_settle_and_survives_the_removal_of_its_machine()
 {
    let f = Fleet::exact_settling(
        vec![
            Spec::exact(2.0, 4096, 50),
            Spec::exact(2.0, 4096, 50),
            Spec::exact(8.0, 8192, 50),
        ],
        1,
        Some(secs(1)),
    )
    .await;
    let api = f.api();
    let w = f.world();
    exit_when(&w, "usg", 0, secs(3));
    exit_when(&w, "usb", 0, secs(3));
    api.cron_deploy(cron_json("usg").cpu(0.5).memory(256 * MIB))
        .await;
    api.cron_deploy(cron_json("usb").cpu(1.0).memory(64 * MIB))
        .await;

    // checks the figures of a finished run's usage against its reservation
    let check = |run: &Value, cpu: f64, mib: u64, label: &str| {
        let u = &run["usage"];
        assert!(u.is_object(), "{label}: no usage on a finished run: {run}");
        assert_eq!(u["group"], json!({"cron": run["cron_id"]}), "{label}: {u}");
        assert_eq!(u["day"], Value::Null, "{label}: {u}");
        let n = |k: &str| {
            u[k].as_i64()
                .unwrap_or_else(|| panic!("{label}: no {k}: {u}"))
        };
        let pod_ms = n("pod_ms");
        assert!(
            (1_800..=5_500).contains(&pod_ms),
            "{label}: pod_ms {pod_ms} for a container that ran 3 s (the plan's bound is 25 ms; the \
             recorder of a machine busy with six clusters at once saw the pod up to a second late)"
        );
        let want_cpu = (pod_ms as f64 * cpu).round() as i64;
        assert!(
            (n("cpu_reserved_core_ms") - want_cpu).abs() <= 2,
            "{label}: reserved CPU {} for {pod_ms} ms of {cpu} cores: {u}",
            n("cpu_reserved_core_ms")
        );
        assert!(
            (n("memory_reserved_mib_ms") - pod_ms * mib as i64).abs() <= 3,
            "{label}: reserved memory {} for {pod_ms} ms of {mib} MiB: {u}",
            n("memory_reserved_mib_ms")
        );
        let span = run["finished_at"].as_i64().unwrap() - run["started_at"].as_i64().unwrap();
        assert!(
            (pod_ms - span).abs() <= 2_500,
            "{label}: metered {pod_ms} ms, the run lasted {span} ms"
        );
    };
    let usage_of = |id: String| {
        let api = api.clone();
        async move {
            wait_until(secs(30), "the finished run carries its usage", || {
                let api = api.clone();
                let id = id.clone();
                async move {
                    let r = api.run_get(&id).await;
                    (r.json["state"] == json!("succeeded") && r.json["usage"].is_object())
                        .then_some(r.json)
                }
            })
            .await
        }
    };

    // The figures of the run once its meter is closed (`complete`), read after they first
    // appeared; the flag itself is only required where the machine stayed.
    let closed = |id: String| {
        let api = api.clone();
        async move {
            let deadline = std::time::Instant::now() + secs(20);
            loop {
                let r = api.run_get(&id).await.json;
                if r["usage"]["complete"] == json!(true) || std::time::Instant::now() > deadline {
                    return r;
                }
                tokio::time::sleep(ms(200)).await;
            }
        }
    };

    // a run that stays: usage appears after the first settle, once the run finished
    let t = api.trigger_ok("usg").await;
    assert_eq!(
        t["usage"],
        Value::Null,
        "a run that did not run has no usage"
    );
    let a = t["id"].as_str().unwrap().to_string();
    api.wait_run(&a, "running", 20).await;
    assert_eq!(
        api.run_get(&a).await.json["usage"],
        Value::Null,
        "none while it runs"
    );
    let a_first = usage_of(a.clone()).await;
    check(&a_first, 0.5, 256, "run A, first sight");
    let a_run = closed(a.clone()).await;
    check(&a_run, 0.5, 256, "run A, meter closed");
    assert_eq!(a_run["usage"]["complete"], json!(true), "{a_run}");
    let b = api.trigger_ok("usb").await["id"]
        .as_str()
        .unwrap()
        .to_string();
    usage_of(b.clone()).await;
    let b_run = closed(b).await;
    check(&b_run, 1.0, 64, "run of the other cron");
    assert_ne!(
        a_run["usage"]["cpu_reserved_core_ms"], b_run["usage"]["cpu_reserved_core_ms"],
        "different reservations, different figures"
    );

    // a run whose machine goes right after it ended
    let t = api.trigger_ok("usg").await;
    let c = t["id"].as_str().unwrap().to_string();
    api.wait_run(&c, "succeeded", 30).await;
    let node = run_containers(&w, &c)[0].machine;
    assert!(
        node >= 1,
        "the run is expected on a worker (the roomiest machine), it ran on controller {node}"
    );
    let machine = f.id(node);
    let removed = wait_until(secs(20), "the machine of the run is removed", || {
        let api = api.clone();
        let machine = machine.clone();
        async move {
            let r = api.delete(&format!("/v2/machines/{machine}")).await;
            (r.status == 200).then_some(r.json)
        }
    })
    .await;
    assert_eq!(removed["removed"], true, "{removed}");
    let c_first = usage_of(c.clone()).await;
    check(
        &c_first,
        0.5,
        256,
        "run whose machine was removed, first sight",
    );
    let c_run = closed(c).await;
    check(&c_run, 0.5, 256, "run whose machine was removed, later");
    f.shutdown().await;
}

// ═════════════════════════════════ daylight saving and the calendar ═════════════════════════════════

/// Every multiple of `step` ms in `(from, to]`.
fn grid(from: i64, to: i64, step: i64) -> Vec<i64> {
    ((from.div_euclid(step) + 1)..=to.div_euclid(step))
        .map(|k| k * step)
        .collect()
}

/// EDGE-028, v2.md §7.3: through both daylight-saving transitions of 2027 in `Europe/Madrid` and
/// `America/New_York`, an expression whose minute or hour field is a wildcard follows real time:
/// `* * * * *` gives one occurrence per real minute, `0 * * * *` one per real hour and
/// `*/15 * * * *` one per real quarter hour over 12 hours around the change, with none missing
/// (the spring hour that does not exist locally) and none lost in the repeated autumn hour; the
/// same expressions in `UTC` give the same instants (the control that the sampling sees them).
/// Decisions are the daemon's cron pass at a simulated leader clock over the committed
/// declarations of a real cluster. Negative control: 720 minute, 12 hour and 48 quarter-hour
/// occurrences per window, so the sets are not empty.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn dst_wildcard_schedules_fire_once_per_real_minute_hour_and_quarter_hour() {
    let zones = [
        ("mad", "Europe/Madrid"),
        ("ny", "America/New_York"),
        ("utc", "UTC"),
    ];
    let kinds = [
        ("min", "* * * * *", MINUTE),
        ("hour", "0 * * * *", 60 * MINUTE),
        ("quarter", "*/15 * * * *", 15 * MINUTE),
    ];
    let mut owned = Vec::new();
    for (z, tz) in zones {
        for (k, expr, _) in kinds {
            owned.push((format!("{z}-{k}"), expr, tz));
        }
    }
    let specs: Vec<(&str, &str, &str)> = owned
        .iter()
        .map(|(id, e, tz)| (id.as_str(), *e, *tz))
        .collect();
    let f = dst_fleet(&specs).await;
    let hours = 60 * MINUTE;
    // (name, the transition instant)
    let transitions = [
        ("Madrid forward 2027-03-28", utc_ms(2027, 3, 28, 1, 0)),
        ("Madrid back 2027-10-31", utc_ms(2027, 10, 31, 1, 0)),
        ("New York forward 2027-03-14", utc_ms(2027, 3, 14, 7, 0)),
        ("New York back 2027-11-07", utc_ms(2027, 11, 7, 6, 0)),
    ];
    for (name, at) in transitions {
        let (from, to) = (at - 6 * hours, at + 6 * hours);
        let got = simulated_occurrences(&f.c, 0, from, to, MINUTE);
        for (z, _) in zones {
            for (k, _, step) in kinds {
                let want = grid(from, to, step);
                assert!(!want.is_empty());
                expect_occurrences(
                    &got,
                    &format!("{z}-{k}"),
                    &want,
                    &format!("{name}, {z}-{k}"),
                );
            }
        }
    }
    f.shutdown().await;
}

/// EDGE-028, COR-216 (calendar): `0 9 * * *` fires once every day at 09:00 local time, also on
/// the two days a zone changes its clocks (09:00 CEST is 07:00 UTC and 09:00 CET 08:00 UTC in
/// Madrid; 09:00 EST is 14:00 UTC and 09:00 EDT 13:00 UTC in New York), and the same expression in
/// `UTC` is unaffected. Same simulated-clock method as the wildcard test. Negative control: the
/// UTC cron's instants never move while the zoned ones do, so the transition is inside each window.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn dst_daily_nine_oclock_fires_once_every_day_on_both_transition_days() {
    let f = dst_fleet(&[
        ("mad9", "0 9 * * *", "Europe/Madrid"),
        ("ny9", "0 9 * * *", "America/New_York"),
        ("utc9", "0 9 * * *", "UTC"),
    ])
    .await;
    // (window start, window end, Madrid 09:00 instants, New York 09:00 instants)
    let windows = [
        (
            "Madrid forward 2027-03-28",
            utc_ms(2027, 3, 26, 12, 0),
            utc_ms(2027, 3, 30, 12, 0),
            vec![
                utc_ms(2027, 3, 27, 8, 0),
                utc_ms(2027, 3, 28, 7, 0),
                utc_ms(2027, 3, 29, 7, 0),
                utc_ms(2027, 3, 30, 7, 0),
            ],
            None,
        ),
        (
            "Madrid back 2027-10-31",
            utc_ms(2027, 10, 29, 12, 0),
            utc_ms(2027, 11, 2, 12, 0),
            vec![
                utc_ms(2027, 10, 30, 7, 0),
                utc_ms(2027, 10, 31, 8, 0),
                utc_ms(2027, 11, 1, 8, 0),
                utc_ms(2027, 11, 2, 8, 0),
            ],
            None,
        ),
        (
            "New York forward 2027-03-14",
            utc_ms(2027, 3, 12, 20, 0),
            utc_ms(2027, 3, 16, 20, 0),
            vec![],
            Some(vec![
                utc_ms(2027, 3, 13, 14, 0),
                utc_ms(2027, 3, 14, 13, 0),
                utc_ms(2027, 3, 15, 13, 0),
                utc_ms(2027, 3, 16, 13, 0),
            ]),
        ),
        (
            "New York back 2027-11-07",
            utc_ms(2027, 11, 5, 20, 0),
            utc_ms(2027, 11, 9, 20, 0),
            vec![],
            Some(vec![
                utc_ms(2027, 11, 6, 13, 0),
                utc_ms(2027, 11, 7, 14, 0),
                utc_ms(2027, 11, 8, 14, 0),
                utc_ms(2027, 11, 9, 14, 0),
            ]),
        ),
    ];
    for (name, from, to, mad, ny) in windows {
        let got = simulated_occurrences(&f.c, 0, from, to, MINUTE);
        match (&mad[..], &ny) {
            (m, None) => expect_occurrences(&got, "mad9", m, name),
            (_, Some(n)) => expect_occurrences(&got, "ny9", n, name),
        }
        let utc: Vec<i64> = grid(from, to, 24 * 60 * MINUTE)
            .into_iter()
            .map(|d| d + 9 * 60 * MINUTE)
            .filter(|t| *t > from && *t <= to)
            .collect();
        assert_eq!(utc.len(), 4, "{name}");
        expect_occurrences(&got, "utc9", &utc, &format!("{name}: UTC is unaffected"));
    }
    f.shutdown().await;
}

/// EDGE-028: `0 12 29 2 *` fires only on 29 February: no occurrence across February 2027 or
/// 2029, one on 2028-02-29 at 12:00 local time in `UTC` (12:00 UTC), `Europe/Madrid` (11:00 UTC)
/// and `America/New_York` (17:00 UTC), and none on the days around it. Negative control: the
/// leap day of 2028 is found at the stated instants, so the sampling sees occurrences at all.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn leap_day_cron_fires_only_on_29_february() {
    let f = dst_fleet(&[
        ("leap-utc", "0 12 29 2 *", "UTC"),
        ("leap-mad", "0 12 29 2 *", "Europe/Madrid"),
        ("leap-ny", "0 12 29 2 *", "America/New_York"),
    ])
    .await;
    let quarter = 15 * MINUTE;
    for (name, from, to) in [
        (
            "February 2027",
            utc_ms(2027, 2, 1, 0, 0),
            utc_ms(2027, 3, 2, 0, 0),
        ),
        (
            "February 2029",
            utc_ms(2029, 2, 1, 0, 0),
            utc_ms(2029, 3, 2, 0, 0),
        ),
    ] {
        let got = simulated_occurrences(&f.c, 0, from, to, quarter);
        assert!(got.is_empty(), "{name}: {got:?}");
    }
    let got = simulated_occurrences(
        &f.c,
        0,
        utc_ms(2028, 2, 1, 0, 0),
        utc_ms(2028, 3, 2, 0, 0),
        quarter,
    );
    expect_occurrences(&got, "leap-utc", &[utc_ms(2028, 2, 29, 12, 0)], "2028 UTC");
    expect_occurrences(
        &got,
        "leap-mad",
        &[utc_ms(2028, 2, 29, 11, 0)],
        "2028 Madrid",
    );
    expect_occurrences(
        &got,
        "leap-ny",
        &[utc_ms(2028, 2, 29, 17, 0)],
        "2028 New York",
    );
    f.shutdown().await;
}

// ═════════════════════════════════ schedules that never occur ═════════════════════════════════

/// What a schedule in a zone must be answered with.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Verdict {
    /// `400 invalid` at `schedule`, "never occurs": no date matches it.
    Never,
    /// Accepted; the first occurrence after now is on this local date when the test knows it.
    Valid(Option<(i32, u32, u32)>),
    /// `400 invalid` at `schedule`, but not a "never occurs": it is not an expression.
    Malformed,
}

use Verdict::{Malformed, Never, Valid};

/// EDGE-010 [B] (the schedule class), v2.md §7.3: a table of 60 schedules, each through `PUT
/// /v2/crons/{id}` in UTC or in a zone with daylight saving. A schedule that never occurs (`0 0
/// 30 2 *`, a 31st in a list of 30-day months, ...) is `400 invalid` at `schedule` with "never
/// occurs" in the message, in every zone, and nothing is stored: the revision, `crons.list` and
/// the events are the same afterwards and `GET /v2/crons/{id}` is `404`. A schedule that occurs
/// rarely (`0 0 29 2 *`, and a leap day with each weekday, which needs up to 26 years) is accepted:
/// v2.md says "`0 0 29 2 *` is valid", the scheduler's calendar finds an occurrence before the
/// year 2100 for every weekday. An ordinary one is accepted, and so is a time that does not exist
/// on the change day but exists on other days (`30 2 * * *` in `Europe/Madrid`: it fires once
/// after the gap, §7.3) and one that exists only inside a gap or an overlap
/// (`30 2 25-31 3 0`). The daemon's validation and the scheduler agree: for every row the
/// scheduler's own `jobs::next_after` is `None` exactly for the never rows, and where the test
/// knows the date, the first occurrence is on it. A malformed expression is refused too, but not
/// as "never occurs". A refused change of a stored cron leaves it as it was (the whole request is
/// refused), and a batch deploy that carries a cron (`crons` is not a field of the batch) deploys
/// none of its apps. Negative control: every valid twin is stored by the same call and removed.
///
/// Recorded, not asserted (v2.md does not say how the day-of-month and day-of-week fields
/// combine): the answers for `0 0 31 2 1` and `* 2 25-31 3 0`, whose validity differs between
/// classic cron (day-of-month OR day-of-week) and the `cron` crate (both).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge010_schedules_that_never_occur_are_refused_whole_in_every_zone() {
    let f = Fleet::single().await;
    let api = f.api();
    let utc = "UTC";
    let mad = "Europe/Madrid";
    let ny = "America/New_York";
    let lh = "Australia/Lord_Howe";
    let table: Vec<(&str, &str, Verdict)> = vec![
        // never occurs, UTC
        ("0 0 30 2 *", utc, Never),
        ("0 0 31 4 *", utc, Never),
        ("0 0 31 4,6,9,11 *", utc, Never),
        ("0 0 31 2,4,6,9,11 *", utc, Never),
        ("0 0 30,31 2 *", utc, Never),
        ("59 23 30 2 *", utc, Never),
        ("0 3 31 9 *", utc, Never),
        ("*/5 * 31 11 *", utc, Never),
        ("0 0 30 FEB *", utc, Never),
        ("0 0 31 NOV *", utc, Never),
        ("5,10,15 4 31 6 *", utc, Never),
        ("0 0 29-31 2 *", utc, Valid(Some((2028, 2, 29)))),
        // never occurs, in zones with daylight saving (and without)
        ("0 0 30 2 *", mad, Never),
        ("0 0 31 4 *", ny, Never),
        ("0 0 30 2 *", lh, Never),
        ("0 0 31 6 *", "Pacific/Chatham", Never),
        ("0 0 31 2,4,6,9,11 *", "America/Sao_Paulo", Never),
        ("0 3 31 9 *", "Africa/Casablanca", Never),
        ("0 0 30 2 *", "Asia/Kolkata", Never),
        ("30 2 31 4 *", mad, Never),
        // occurs rarely
        ("0 0 29 2 *", utc, Valid(Some((2028, 2, 29)))),
        ("0 0 29 2 *", mad, Valid(Some((2028, 2, 29)))),
        ("0 0 29 2 *", ny, Valid(Some((2028, 2, 29)))),
        ("0 0 29 2 0", utc, Valid(None)),
        ("0 0 29 2 1", utc, Valid(None)),
        ("0 0 29 2 2", utc, Valid(None)),
        ("0 0 29 2 3", utc, Valid(None)),
        ("0 0 29 2 4", utc, Valid(None)),
        ("0 0 29 2 5", utc, Valid(None)),
        ("0 0 29 2 6", utc, Valid(None)),
        ("0 0 29 2 7", utc, Valid(None)),
        ("0 0 29 2 THU", mad, Valid(None)),
        // ordinary
        ("0 0 31 * *", utc, Valid(None)),
        ("0 0 31 1,3,5,7,8,10,12 *", utc, Valid(None)),
        ("0 0 30 4,6,9,11 *", utc, Valid(None)),
        ("0 0 31 2,4,6,9,11,12 *", utc, Valid(Some((2026, 12, 31)))),
        ("0 0 30,31 2,4 *", utc, Valid(None)),
        ("0 0 1 1 *", utc, Valid(Some((2027, 1, 1)))),
        ("*/5 * * * *", utc, Valid(None)),
        ("0 3 * * *", mad, Valid(None)),
        ("0 9 * * 1-5", ny, Valid(None)),
        ("0 0 1,15 * *", utc, Valid(None)),
        ("0 12 * * MON", utc, Valid(None)),
        ("0 0 * * 7", utc, Valid(None)),
        // the one grammar of v2.md §7.3 (PR #47): the accepted day-of-week forms (the days they
        // select are asserted after the table) and a leading zero
        ("0 0 * * MON-FRI/2", utc, Valid(None)),
        ("0 0 * * 5-7", utc, Valid(None)),
        ("0 0 * * 0-7", utc, Valid(None)),
        ("0 0 * * */2", utc, Valid(None)),
        ("05 03 * * *", utc, Valid(None)),
        ("0 0 * * 05", utc, Valid(None)),
        // daylight saving: a time that does not exist on the change day but exists on others
        ("30 2 * * *", mad, Valid(None)),
        ("30 2 * * *", ny, Valid(None)),
        ("30 1 * * *", "Europe/London", Valid(None)),
        ("15 2 * * *", lh, Valid(None)),
        ("0 0 * * *", lh, Valid(None)),
        ("45 2 * * *", "Pacific/Chatham", Valid(None)),
        ("30 0 * * *", "America/Santiago", Valid(None)),
        ("30 2 * * *", "Africa/Casablanca", Valid(None)),
        // daylight saving: it exists only inside a gap, or only twice
        ("30 2 25-31 3 0", mad, Valid(None)),
        ("30 2 8-14 3 0", ny, Valid(None)),
        ("30 1 25-31 3 0", "Europe/London", Valid(None)),
        ("30 2 25-31 10 0", mad, Valid(None)),
        // wildcards follow real time
        ("*/15 * * * *", mad, Valid(None)),
        ("0 */2 * * *", ny, Valid(None)),
        // not expressions
        ("@daily", utc, Malformed),
        // refused by the one grammar (v2.md §7.3, PR #47), each at `schedule`
        ("0 0 * * MON/2", utc, Malformed),
        ("5/15 * * * *", utc, Malformed),
        ("0 0 * * MON-5", utc, Malformed),
        ("0 0 * * MONDAY", utc, Malformed),
        ("5-1 * * * *", utc, Malformed),
        ("0 0 * * 5-1", utc, Malformed),
        ("0 0 ? * *", utc, Malformed),
        ("0 0 L * *", utc, Malformed),
        ("0 0 0 * * *", utc, Malformed),
        ("0 0 32 * *", utc, Malformed),
        ("0 0 0 2 *", utc, Malformed),
        ("0 0 30 13 *", utc, Malformed),
        ("60 0 * * *", utc, Malformed),
    ];
    assert!(table.len() >= 25);
    let now_ms = now();
    let mut stored = 0usize;
    for (n, (schedule, tz, verdict)) in table.iter().enumerate() {
        let id = format!("e{n}");
        let body = cron_json(&id).schedule(schedule).timezone(tz);
        let label = format!("{schedule:?} in {tz}");
        let rev0 = api.revision().await;
        let crons0 = api.crons_list().await.len();
        let events0 = api.events_of(&[]).await.len();
        let r = api.cron_put(body.clone()).await;
        let next = nabedra_container_apps::jobs::next_after(schedule, tz, now_ms);
        match verdict {
            Never | Malformed => {
                let e = r.expect_error(400, "invalid");
                assert_eq!(e.path.as_deref(), Some("schedule"), "{label}: {e:?}");
                let says_never = e.message.contains("never occurs");
                assert_eq!(
                    says_never,
                    *verdict == Never,
                    "{label}: the message must {}say `never occurs`: {e:?}",
                    if *verdict == Never { "" } else { "not " }
                );
                assert!(e.message.contains("schedule"), "{label}: {e:?}");
                assert_eq!(api.cron_get(&id).await.status, 404, "{label}: stored");
                assert_eq!(api.revision().await, rev0, "{label}: moved the revision");
                assert_eq!(api.crons_list().await.len(), crons0, "{label}: crons");
                assert_eq!(api.events_of(&[]).await.len(), events0, "{label}: events");
                if *verdict == Never {
                    assert!(
                        matches!(next, Ok(None)),
                        "{label}: the scheduler finds an occurrence the validation refuses: {next:?}"
                    );
                }
            }
            Valid(date) => {
                assert_eq!(r.status, 200, "{label}: {}", r.summary());
                let at = next
                    .unwrap_or_else(|e| panic!("{label}: {e:?}"))
                    .unwrap_or_else(|| {
                        panic!("{label}: accepted but the scheduler has no occurrence")
                    });
                assert!(at > now_ms, "{label}: {at}");
                let zone: chrono_tz::Tz = tz.parse().unwrap();
                let local = chrono::DateTime::<chrono::Utc>::from_timestamp_millis(at)
                    .unwrap()
                    .with_timezone(&zone);
                if let Some((y, m, d)) = date {
                    use chrono::Datelike;
                    assert_eq!(
                        (local.year(), local.month(), local.day()),
                        (*y, *m, *d),
                        "{label}: first occurrence {local}"
                    );
                }
                println!("accepted {label}: first occurrence {local}");
                assert_eq!(api.cron_get(&id).await.status, 200, "{label}: stored");
                let gone = api.cron_delete(&id).await;
                assert_eq!(gone.status, 200, "{label}: {}", gone.summary());
                stored += 1;
            }
        }
    }
    println!("table: {} rows, {stored} accepted", table.len());
    assert!(stored >= 10, "the valid twins were stored: {stored}");

    // The accepted day-of-week forms select exactly these days (0 is Sunday): the scheduler's
    // occurrences over the next 14 days, one at midnight UTC per selected day.
    for (field, want) in [
        ("MON-FRI/2", vec![1u32, 3, 5]),
        ("5-7", vec![5, 6, 0]),
        ("0-7", vec![0, 1, 2, 3, 4, 5, 6]),
        ("*/2", vec![0, 2, 4, 6]),
        ("05", vec![5]),
    ] {
        use chrono::Datelike;
        let schedule = format!("0 0 * * {field}");
        let (mut from, horizon) = (now_ms, now_ms + 14 * 86_400_000);
        let mut days = Vec::new();
        loop {
            let at = nabedra_container_apps::jobs::next_after(&schedule, "UTC", from)
                .unwrap_or_else(|e| panic!("{schedule}: {e:?}"))
                .unwrap_or_else(|| panic!("{schedule}: no occurrence after {from}"));
            if at >= horizon {
                break;
            }
            let day = chrono::DateTime::<chrono::Utc>::from_timestamp_millis(at).unwrap();
            assert_eq!(at % 86_400_000, 0, "{schedule}: {day} is not a midnight");
            days.push(day.weekday().num_days_from_sunday());
            from = at;
        }
        let mut sorted = days.clone();
        sorted.sort_unstable();
        sorted.dedup();
        let mut want_sorted = want.clone();
        want_sorted.sort_unstable();
        println!("days of {schedule:?}: {days:?}");
        assert_eq!(
            sorted, want_sorted,
            "{schedule}: weekdays of the next 14 days of occurrences {days:?}"
        );
        // 14 days hold every selected weekday exactly twice (the first partial day aside)
        assert!(
            days.len() >= 2 * want.len() - 1 && days.len() <= 2 * want.len() + 1,
            "{schedule}: {} occurrences in 14 days for {} selected weekdays: {days:?}",
            days.len(),
            want.len()
        );
    }

    // The whole request is refused: a stored cron is untouched by a change that carries a
    // schedule that never occurs.
    let kept = cron_json("kept").schedule("0 3 * * *").retries(1);
    api.cron_deploy(kept.clone()).await;
    let before = api.cron_get("kept").await.ok();
    let rev0 = api.revision().await;
    let r = api
        .cron_put(kept.clone().schedule("0 0 30 2 *").retries(7))
        .await;
    let e = r.expect_error(400, "invalid");
    assert_eq!(e.path.as_deref(), Some("schedule"), "{e:?}");
    assert_eq!(
        api.cron_get("kept").await.ok(),
        before,
        "the stored cron changed"
    );
    assert_eq!(api.revision().await, rev0);

    // A batch deploy has no crons: the field is unknown, and the valid apps beside it are not
    // deployed either.
    let batch = api
        .post(
            "/v2/apps:deploy",
            json!({
                "apps": [svc_app("b1", 0.1), svc_app("b2", 0.1)],
                "crons": [cron_json("bc").schedule("0 0 30 2 *").build()],
            }),
        )
        .await;
    batch.expect_error(400, "invalid");
    assert_eq!(api.get_app("b1").await.status, 404);
    assert_eq!(api.get_app("b2").await.status, 404);
    assert_eq!(api.cron_get("bc").await.status, 404);
    assert_eq!(
        api.revision().await,
        rev0,
        "a refused batch moved the revision"
    );

    // Recorded: how the day-of-month and day-of-week fields combine.
    for (schedule, tz) in [
        ("0 0 31 2 1", utc),
        ("* 2 25-31 3 0", mad),
        ("0 0 13 * 5", utc),
    ] {
        let r = api
            .cron_put(cron_json("obs").schedule(schedule).timezone(tz))
            .await;
        println!(
            "recorded: {schedule:?} in {tz} -> {} {}",
            r.status,
            r.error().map(|e| e.message).unwrap_or_default()
        );
        if r.status == 200 {
            api.cron_delete("obs").await.ok();
        }
    }
    f.shutdown().await;
}
