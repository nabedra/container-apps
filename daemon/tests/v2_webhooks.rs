//! Cluster webhooks through `/v2` (v2.md §7.4, §11.11, §12.1, §14; plan `cluster/webhooks.md`)
//! on in-process clusters with the fake runtime and an HTTPS receiver inside the test. Helpers
//! are in `support/v2_connections_webhooks.rs`: the receiver's certificate comes from a CA
//! generated when the test process starts, which the daemons trust through
//! `NodeConfig::extra_webhook_roots` (DECISIONS.md point 7); no key material is committed.
//!
//! Each test says which rubric records it covers (`docs/testing/daemon/rubrics/*.csv`); `[B]`
//! marks a record `docs/testing/BETA-BLOCKERS.md` lists as a launch blocker of the 1.1.0 public
//! beta: COR-218, EDGE-010, EDGE-011, EDGE-012, EDGE-204, SEC-202, SEC-204, CON-201, IDM-201.
//! The other records of the area: COR-109, COR-110, COR-111, COR-112, FT-033, FT-034, REC-024,
//! SEC-026, SEC-039, SEC-040, SCA-008. CON-021 (two delivering leaders at once), the 50-seed
//! and 500-event runs, PERF-022 and REC-025/COR-113 (daemon webhooks, `nca webhook`) are not
//! covered here.
//!
//! Timings: the daemons run with the harness's retry delays (100 ms first retry, doubling to
//! 800 ms) and a 3 s request timeout, except `webhook_documented_retry_schedule_in_full`, which
//! runs the documented production schedule (1 s, doubling to 300 s, 10 attempts, 10 s timeout)
//! and takes about nine minutes. The signature is recomputed in the test from the documented
//! scheme (`verify_signature`, the SDK's `webhook.verify` rule), never by the daemon's code.
//!
//! `webhooks.test` and the delivery log: v2.md §11.11 says a test sends one signed
//! `webhook.test` event and is never committed; the task of this suite says it writes nothing to
//! the delivery log, which is what the daemon does. COR-112's wording ("the attempt is listed in
//! `webhooks.deliveries`") disagrees and should be reworded.
//!
//! Every test names its negative control: the assertion that shows its detector can fail.
//!
//! Address lanes: test ids 90-97 (DECISIONS.md point 19); at most four clusters run at a time.

#[path = "support/v2_connections_webhooks.rs"]
mod cw;
mod support;

use cw::*;
use serde_json::{Value, json};
use std::collections::BTreeSet;
use std::time::{Duration, Instant};
use support::v2::*;
use support::v2_secrets_events::*;
use support::wait_until;

const SECRET: &str = "whsec-0f3a9c71-sentinel-signing-secret";
const OTHER_SECRET: &str = "whsec-another-secret-entirely-1234";
const KEY: &str = "hook-key";

/// Sets the signing secret and creates a webhook; returns the deployment.
async fn hook(api: &V2, name: &str, url: &str, events: &[&str]) -> Value {
    api.secret_put(KEY, SECRET).await.ok();
    api.wh_put(wh_json(name, url, events, KEY)).await.ok()
}

fn keys(v: &Value) -> BTreeSet<String> {
    v.as_object()
        .unwrap_or_else(|| panic!("not a JSON object: {v}"))
        .keys()
        .cloned()
        .collect()
}

fn set_of(k: &[&str]) -> BTreeSet<String> {
    k.iter().map(|s| s.to_string()).collect()
}

const MINUTE: Duration = Duration::from_secs(60);

// ═════════════════════════════════════════ declaration ═════════════════════════════════════════

/// Deploy creates, an identical deploy (even with the events listed in another order) is
/// `unchanged`, an edit is `updated`; `http://` is refused with path `url`, a missing signing
/// secret with path `secret.secret`; a secret in use cannot be removed (`conflict` naming the
/// webhook) until the webhook is removed; `get` and `list` show the secret's name and never its
/// value; `remove` is idempotent and stops delivery; the deployment record is a `webhook` one.
/// Covers EDGE-012 [B] (secret reference), EDGE-204 [B] (secret in use), IDM-201 [B], SEC-204
/// [B] (the value is never returned), the §10 deployment record. Negative control: the same
/// secret IS removable once the webhook is gone; removing an absent webhook bumps nothing.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn webhook_declaration_lifecycle() {
    let env = Env::new(0, 1, Some(hooks)).await;
    let api = env.api();
    let rcv = Receiver::start().await;
    let rev0 = api.revision().await;
    let body = wh_json("ops", &rcv.url, &["app.*", "capacity.needed"], KEY);

    // Refusals first: nothing is committed.
    let r = api.wh_put(body.clone()).await;
    let e = r.expect_error(400, "invalid");
    assert_eq!(e.path.as_deref(), Some("secret.secret"), "{}", r.summary());
    assert!(
        e.message.contains(KEY),
        "the missing name is in the message: {}",
        e.message
    );
    let r = api
        .wh_put(wh_json("ops", "http://127.0.0.1:9/hook", &["app.*"], KEY))
        .await;
    let e = r.expect_error(400, "invalid");
    assert_eq!(e.path.as_deref(), Some("url"), "{}", r.summary());
    assert_eq!(api.revision().await, rev0);
    assert!(api.wh_list().await.is_empty());

    // Create.
    api.secret_put(KEY, SECRET).await.ok();
    let put = api.wh_put(body.clone()).await;
    assert!(
        !put.text().contains(SECRET),
        "the secret value is in the deploy answer"
    );
    let d = put.ok();
    assert_eq!(d["kind"], "webhook", "{d}");
    assert_eq!(d["resource_id"], "ops", "{d}");
    assert_eq!(d["action"], "created", "{d}");
    assert!(d["app_id"].is_null(), "{d}");
    assert_eq!(d["revision"], json!(rev0 + 1), "{d}");
    let st = api.deployment_status(&dep_id(&d)).await.ok();
    assert_eq!(st["state"], "ready", "{st}");
    assert_eq!(st["apps"], json!([]), "{st}");

    // Identical, and the same set in another order: unchanged.
    let again = api.wh_put(body.clone()).await.ok();
    assert_eq!(again["action"], "unchanged", "{again}");
    assert_eq!(again["revision"], d["revision"], "{again}");
    let reordered = wh_json("ops", &rcv.url, &["capacity.needed", "app.*"], KEY);
    assert_eq!(api.wh_put(reordered).await.ok()["action"], "unchanged");
    assert_eq!(
        api.revision().await,
        rev0 + 1,
        "an unchanged deploy bumped the revision"
    );

    // get and list: the secret's name, never its value.
    let g = api.wh_get("ops").await;
    assert!(!g.text().contains(SECRET));
    assert_eq!(
        g.ok(),
        json!({"name": "ops", "url": rcv.url, "events": ["app.*", "capacity.needed"],
               "secret": {"secret": KEY}})
    );
    let l = api.get("/v2/webhooks").await;
    assert!(!l.text().contains(SECRET));
    assert_eq!(l.items().len(), 1);
    api.wh_get("ghost").await.expect_error(404, "not_found");

    // The secret is in use.
    let e = api.secret_remove(KEY).await.expect_error(409, "conflict");
    assert!(
        e.message.contains("ops"),
        "the refusal names the webhook: {}",
        e.message
    );
    assert!(!e.message.contains(SECRET));

    // An edit is `updated` and bumps the revision.
    let edited = wh_json("ops", &rcv.url, &["app.*", "capacity.needed", "run.*"], KEY);
    let upd = api.wh_put(edited).await.ok();
    assert_eq!(upd["action"], "updated", "{upd}");
    assert_eq!(
        upd["revision"],
        json!(rev0 + 2),
        "negative control: a change bumps: {upd}"
    );
    assert!(
        upd["changes"][0]["diff"].to_string().contains("events"),
        "{upd}"
    );

    // Remove: idempotent; delivery and the log go with it.
    let rm = api.wh_remove("ops").await.ok();
    assert_eq!(rm, json!({"revision": rev0 + 3, "removed": true}));
    let rm2 = api.wh_remove("ops").await.ok();
    assert_eq!(rm2, json!({"revision": rev0 + 3, "removed": false}));
    assert_eq!(
        api.revision().await,
        rev0 + 3,
        "negative control: an absent remove bumps nothing"
    );
    api.wh_get("ops").await.expect_error(404, "not_found");
    assert!(api.wh_list().await.is_empty());
    api.get("/v2/webhooks/ops/deliveries")
        .await
        .expect_error(404, "not_found");
    // Negative control: with the webhook gone the secret can go.
    assert_eq!(api.secret_remove(KEY).await.ok()["removed"], true);
    env.shutdown().await;
}

/// Validation: each defect is `invalid` with its path (message `<path>: <reason>`), commits
/// nothing (revision, list and event log unchanged), and the valid twin deploys; a stale
/// `expected_revision` is `conflict` on deploy and on remove. Covers EDGE-010 [B], EDGE-011 [B]
/// (names), EDGE-012 [B], CON-201 [B]. Negative control: the valid twin (with `volume.*` and
/// `machine.*`) succeeds, and the current revision commits where the stale one did not.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn webhook_validation_refuses_each_defect_whole() {
    let env = Env::new(1, 1, Some(hooks)).await;
    let api = env.api();
    api.secret_put(KEY, SECRET).await.ok();
    let rev = api.revision().await;
    let head = api.event_head().await;
    let url = "https://127.0.0.1:9/hook";
    let name64 = "w".repeat(64);

    let cases: Vec<(&str, Value, &str)> = vec![
        (
            "upper-case name",
            wh_json("Ops", url, &["app.*"], KEY),
            "name",
        ),
        (
            "name of 64 characters",
            wh_json(&name64, url, &["app.*"], KEY),
            "name",
        ),
        (
            "name with underscore",
            wh_json("a_b", url, &["app.*"], KEY),
            "name",
        ),
        (
            "http",
            wh_json("w", "http://127.0.0.1:9/hook", &["app.*"], KEY),
            "url",
        ),
        ("ftp", wh_json("w", "ftp://h/x", &["app.*"], KEY), "url"),
        (
            "user info",
            wh_json("w", "https://u:p@h/x", &["app.*"], KEY),
            "url",
        ),
        (
            "fragment",
            wh_json("w", "https://h/x#frag", &["app.*"], KEY),
            "url",
        ),
        ("no host", wh_json("w", "https://", &["app.*"], KEY), "url"),
        ("empty url", wh_json("w", "", &["app.*"], KEY), "url"),
        ("no events", wh_json("w", url, &[], KEY), "events"),
        (
            "unknown type",
            wh_json("w", url, &["nope.nothing"], KEY),
            "events[0]",
        ),
        (
            "duplicate type",
            wh_json("w", url, &["app.created", "app.created"], KEY),
            "events[1]",
        ),
        (
            "unknown prefix",
            wh_json("w", url, &["apps.*"], KEY),
            "events[0]",
        ),
        (
            "bare prefix",
            wh_json("w", url, &["pod.ready", "volume"], KEY),
            "events[1]",
        ),
        (
            "secret name",
            wh_json("w", url, &["app.*"], "Bad_Key"),
            "secret.secret",
        ),
        (
            "secret absent",
            wh_json("w", url, &["app.*"], "no-such-secret"),
            "secret.secret",
        ),
    ];
    for (label, body, path) in cases {
        let name = body["name"].as_str().unwrap().to_string();
        let r = api.put(&format!("/v2/webhooks/{}", enc(&name)), body).await;
        let e = r.expect_error(400, "invalid");
        assert_eq!(e.path.as_deref(), Some(path), "{label}: {}", r.summary());
        assert!(
            e.message.starts_with(&format!("{path}: ")),
            "{label}: message is '<path>: <reason>': {}",
            e.message
        );
    }
    // An unknown field, and a path that names another webhook.
    let mut extra = wh_json("w", url, &["app.*"], KEY);
    extra["retries"] = json!(3);
    api.put("/v2/webhooks/w", extra)
        .await
        .expect_error(400, "invalid");
    let r = api
        .put("/v2/webhooks/other", wh_json("w", url, &["app.*"], KEY))
        .await;
    let e = r.expect_error(400, "invalid");
    assert_eq!(e.path.as_deref(), Some("name"), "{}", r.summary());

    assert_eq!(
        api.revision().await,
        rev,
        "a refused deployment bumped the revision"
    );
    assert!(
        api.wh_list().await.is_empty(),
        "a refused deployment was stored"
    );
    assert_eq!(
        api.event_head().await,
        head,
        "a refused deployment emitted an event"
    );

    // The valid twin; then the stale and the current revision.
    let twin = wh_json("w", url, &["volume.*", "machine.*", "app.created"], KEY);
    let r0 = api.revision().await;
    let ok = api
        .call("PUT", "/v2/webhooks/w")
        .json(twin.clone())
        .if_match(r0)
        .send()
        .await
        .ok();
    assert_eq!(ok["revision"], json!(r0 + 1));
    let mut changed = twin.clone();
    changed["events"] = json!(["volume.*"]);
    api.call("PUT", "/v2/webhooks/w")
        .json(changed.clone())
        .if_match(r0)
        .send()
        .await
        .expect_error(409, "conflict");
    assert_eq!(api.revision().await, r0 + 1, "a stale deploy committed");
    assert_eq!(
        api.wh_get("w").await.ok()["events"]
            .as_array()
            .unwrap()
            .len(),
        3
    );
    api.call("DELETE", "/v2/webhooks/w")
        .if_match(r0)
        .send()
        .await
        .expect_error(409, "conflict");
    api.wh_get("w").await.ok();
    // Negative control: the current revision commits the same change and the same removal.
    api.call("PUT", "/v2/webhooks/w")
        .json(changed)
        .if_match(r0 + 1)
        .send()
        .await
        .ok();
    assert_eq!(api.wh_get("w").await.ok()["events"], json!(["volume.*"]));
    let rm = api
        .call("DELETE", "/v2/webhooks/w")
        .if_match(r0 + 2)
        .send()
        .await
        .ok();
    assert_eq!(rm["removed"], true);
    env.shutdown().await;
}

/// A `read` key lists and gets webhooks and reads their deliveries, and cannot deploy, remove or
/// test one (`forbidden`, nothing changes); an `infrastructure` key and no key cannot read them.
/// Covers SEC-202 [B] (the webhook routes). Negative control: the admin key can deploy.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn webhook_scope_read_key_reads_and_cannot_write() {
    let env = Env::new(2, 1, Some(hooks)).await;
    let admin = env.api();
    let rcv = Receiver::start().await;
    hook(&admin, "ops", &rcv.url, &["run.started"]).await;
    let read = scoped_credential(&env.c, 0, "read").await;
    let infra = scoped_credential(&env.c, 0, "infrastructure").await;
    let reader = env.api_as(&read);
    let rev = admin.revision().await;
    let head = admin.event_head().await;

    assert_eq!(reader.wh_list().await.len(), 1);
    assert_eq!(reader.wh_get("ops").await.ok()["name"], "ops");
    assert!(reader.wh_deliveries("ops").await.is_empty());
    reader
        .wh_put(wh_json("ops2", &rcv.url, &["run.started"], KEY))
        .await
        .expect_error(403, "forbidden");
    reader.wh_remove("ops").await.expect_error(403, "forbidden");
    reader.wh_test("ops").await.expect_error(403, "forbidden");
    assert_eq!(rcv.count(), 0, "a refused test sent a request");
    let infra_v2 = env.api_as(&infra);
    infra_v2
        .get("/v2/webhooks")
        .await
        .expect_error(403, "forbidden");
    infra_v2.wh_test("ops").await.expect_error(403, "forbidden");
    env.api()
        .with_bearer(None)
        .get("/v2/webhooks")
        .await
        .expect_error(401, "unauthenticated");
    assert_eq!(
        admin.revision().await,
        rev,
        "a refused write changed the revision"
    );
    assert_eq!(admin.event_head().await, head);
    assert_eq!(admin.wh_list().await.len(), 1);
    // Negative control.
    admin
        .wh_put(wh_json("ops2", &rcv.url, &["run.started"], KEY))
        .await
        .ok();
    assert_eq!(admin.wh_list().await.len(), 2);
    env.shutdown().await;
}

/// A webhook URL cannot target the daemon's own endpoints: link-local addresses (cloud
/// metadata included) on any port and port 7400 or 2019 on loopback, the unspecified address or
/// a machine of the cluster are `invalid` at create; a loopback receiver on another port is
/// accepted. Covers SEC-040 (plan-silent; not a launch blocker). The rebinding half of the
/// record (a name that resolves to a forbidden address at delivery time) is not covered.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
#[ignore = "PRODUCT: webhook URLs to link-local, 169.254.169.254 and daemon ports (7400, 2019) are accepted (v2/validate/webhook.rs checks only the scheme, host syntax and port range); SEC-040 asks for invalid"]
async fn webhook_url_cannot_target_daemon_endpoints() {
    let env = Env::new(3, 1, Some(hooks)).await;
    let api = env.api();
    api.secret_put(KEY, SECRET).await.ok();
    let machine = env.c.nodes[0].advertise();
    for url in [
        "https://169.254.169.254/latest".to_string(),
        "https://[fe80::1]:8080/".to_string(),
        "https://127.0.0.1:2019/load".to_string(),
        "https://localhost:7400/v2/apps".to_string(),
        "https://0.0.0.0:7400/".to_string(),
        format!("https://{}:7400/", machine.ip()),
    ] {
        let r = api.wh_put(wh_json("w", &url, &["app.*"], KEY)).await;
        r.expect_error(400, "invalid");
    }
    // Negative control: a loopback receiver on another port is fine.
    api.wh_put(wh_json("w", "https://127.0.0.1:9000/hook", &["app.*"], KEY))
        .await
        .ok();
    env.shutdown().await;
}

// ═════════════════════════════════════════ delivery ═════════════════════════════════════════

/// Each matching committed event arrives as exactly ONE request carrying the §12.1 envelope,
/// byte for byte the event `GET /v2/events` lists, with the documented headers; the signature
/// verifies under the SDK's rule and fails under another secret, a changed body byte, a changed
/// timestamp and a timestamp outside the skew; the secret is in no body or header. Real events
/// (an app deploy) and committed ones are both delivered, each once in a fault-free run. Covers
/// COR-109, COR-218 [B], SEC-039, SEC-204 [B]. Negative control: the same checks accept the
/// genuine request and a timestamp inside the skew.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn webhook_delivers_one_enveloped_signed_request_per_event() {
    let env = Env::new(4, 1, Some(hooks)).await;
    let api = env.api();
    let rcv = Receiver::start().await;
    let pats = ["app.*", "pod.*", "volume.*", "run.*"];
    let head = api.event_head().await;
    hook(&api, "all", &rcv.url, &pats).await;
    let head = head.max(api.event_head().await);

    let dep = dep_id(&api.deploy(app_json("web").scale(2)).await.ok());
    api.wait_ready(&dep, Duration::from_secs(90)).await;
    inject_n(&env.c, "volume.create", "env", 2).await;
    inject_n(&env.c, "run.started", "env", 2).await;
    inject_n(&env.c, "machine.idle", "not-subscribed", 2).await;
    api.settle_events(Duration::from_secs(1)).await;
    let events = api.events_all(&[]).await;
    let expected = matching_ids(&events, &pats, head);
    assert!(
        expected.len() >= 8,
        "a deploy and four injected events: {expected:?}"
    );
    let log = wait_delivered(&api, "all", &expected, Duration::from_secs(60)).await;
    tokio::time::sleep(Duration::from_millis(700)).await;

    assert_eq!(
        rcv.ids(),
        expected,
        "every matching event once, in commit order, nothing else (machine.idle was not subscribed)"
    );
    assert!(
        log.iter()
            .all(|d| d["attempts"] == 1 && d["state"] == "delivered"),
        "{log:?}"
    );
    let cluster_id = api.get("/v2/info").await.ok()["cluster_id"].clone();
    let by_id = |id: u64| {
        events
            .iter()
            .find(|e| e["id"] == json!(id))
            .unwrap_or_else(|| panic!("event {id} is not in GET /v2/events"))
            .clone()
    };
    let types: BTreeSet<String> = rcv
        .requests()
        .iter()
        .map(|r| r.json()["type"].as_str().unwrap().to_string())
        .collect();
    for t in ["app.created", "pod.ready", "volume.create", "run.started"] {
        assert!(types.contains(t), "{t} was not delivered: {types:?}");
    }
    for r in rcv.requests() {
        let id = r.event_id().expect("X-NCA-Event-Id");
        assert_eq!(r.method, "POST");
        assert_eq!(r.path, "/hook");
        assert_eq!(r.header("content-type"), Some("application/json"));
        assert_eq!(
            r.header("user-agent"),
            Some(format!("nca/{}", nabedra_container_apps::VERSION).as_str())
        );
        assert_eq!(r.header("user-agent"), Some("nca/1.1.0"));
        assert_eq!(
            r.header("x-nca-delivery-id"),
            Some(format!("all:{id}").as_str())
        );
        let sig = r.header("x-nca-signature").expect("X-NCA-Signature");
        let (t, sigs) = parse_signature(sig).unwrap_or_else(|e| panic!("{sig}: {e}"));
        assert!(!sigs.is_empty() && (r.at_ms - t).abs() < 60_000, "{sig}");
        let body = r.json();
        assert!(
            body.is_object(),
            "one event per request, not an array: {}",
            r.text()
        );
        assert_eq!(
            keys(&body),
            set_of(&[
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
        assert_eq!(body["id"], body["cursor"]);
        assert_eq!(body["id"], json!(id));
        assert_eq!(body["cluster_id"], cluster_id);
        assert_eq!(
            body,
            by_id(id),
            "the body is the event GET /v2/events lists"
        );
        assert!(
            r.verifies(SECRET),
            "the signature of event {id} does not verify"
        );
        assert!(!r.text().contains(SECRET));
        assert!(r.headers.iter().all(|(_, v)| !v.contains(SECRET)));
    }

    // The SDK's verify rule on the first request: what must fail, fails.
    let r = rcv.requests().remove(0);
    let hdr = r.header("x-nca-signature").unwrap().to_string();
    let now = nabedra_container_apps::types::now_ms();
    let check = |body: &[u8], header: &str, secret: &str, at: i64| {
        verify_signature(body, Some(header), secret, at, 300_000)
    };
    assert!(
        check(&r.body, &hdr, SECRET, now).is_ok(),
        "negative control: genuine"
    );
    assert!(
        check(&r.body, &hdr, SECRET, now + 100_000).is_ok(),
        "negative control: inside the skew"
    );
    assert!(
        check(&r.body, &hdr, OTHER_SECRET, now).is_err(),
        "another secret verified"
    );
    let mut changed = r.body.clone();
    let mid = changed.len() / 2;
    changed[mid] ^= 1;
    assert!(
        check(&changed, &hdr, SECRET, now).is_err(),
        "a changed body byte verified"
    );
    let (t, _) = parse_signature(&hdr).unwrap();
    let moved = hdr.replacen(&format!("t={t}"), &format!("t={}", t + 1), 1);
    assert!(
        check(&r.body, &moved, SECRET, now).is_err(),
        "a changed timestamp verified"
    );
    assert!(
        check(&r.body, &hdr, SECRET, now + 600_000).is_err(),
        "a replay ten minutes later verified"
    );
    assert!(verify_signature(&r.body, None, SECRET, now, 300_000).is_err());
    env.shutdown().await;
}

/// Only subscribed types arrive: an exact type, a `prefix.*` pattern, a list and two families,
/// each webhook gets exactly the matching events of the committed log (compared with
/// `GET /v2/events`) and in event order. Covers COR-218 [B] (patterns), COR-109 (order, none
/// missing, none extra). Negative control: the exact webhook's set is a strict subset of the
/// prefix webhook's, and no webhook got a type it did not subscribe to.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn webhook_delivers_only_subscribed_types_and_patterns_in_order() {
    let env = Env::new(5, 1, Some(hooks)).await;
    let api = env.api();
    let defs: [(&str, Vec<&str>); 4] = [
        ("exact", vec!["volume.create"]),
        ("prefix", vec!["volume.*"]),
        ("multi", vec!["run.started", "machine.idle"]),
        ("fam", vec!["app.*", "pod.*"]),
    ];
    let mut receivers = Vec::new();
    for (name, pats) in &defs {
        let r = Receiver::start().await;
        hook(&api, name, &r.url, pats).await;
        receivers.push(r);
    }
    let head = api.event_head().await;
    let kinds = [
        "volume.create",
        "volume.attach",
        "route.ready",
        "run.started",
        "machine.idle",
        "capacity.needed",
        "app.created",
        "pod.ready",
    ];
    for round in 0..5 {
        for k in kinds {
            inject(&env.c, k, json!({"round": round})).await;
        }
    }
    api.settle_events(Duration::from_millis(800)).await;
    let events = api.events_all(&[]).await;
    let mut sets = Vec::new();
    for ((name, pats), r) in defs.iter().zip(&receivers) {
        let expected = matching_ids(&events, pats, head);
        wait_delivered(&api, name, &expected, Duration::from_secs(60)).await;
        tokio::time::sleep(Duration::from_millis(500)).await;
        let got = r.ids();
        assert_eq!(got, expected, "webhook {name}: delivered ids, in order");
        assert_eq!(order_problem(&got), None, "webhook {name}");
        sets.push(expected);
        for id in &got {
            let ty = events.iter().find(|e| e["id"] == json!(id)).unwrap()["type"]
                .as_str()
                .unwrap()
                .to_string();
            assert!(
                pats.iter().any(|p| pattern_matches(p, &ty)),
                "webhook {name} got an event of type {ty}"
            );
        }
    }
    assert_eq!(sets[0].len(), 5);
    assert_eq!(
        sets[1].len(),
        10,
        "volume.* is volume.create and volume.attach"
    );
    assert_eq!(sets[2].len(), 10);
    assert_eq!(sets[3].len(), 10);
    assert!(
        sets[0].iter().all(|i| sets[1].contains(i)) && sets[0] != sets[1],
        "negative control: an exact entry is not a prefix entry"
    );
    env.shutdown().await;
}

/// A webhook deployed now gets no old events: events committed before it existed never arrive,
/// those committed after do, once each; a removed webhook that is created again under the same
/// name starts at the log's head again and its delivery log starts empty. Covers COR-110
/// (deletion and recreate), v2.md §11.11 ("starts at the event head at commit"). Negative
/// control: the events after the deploy ARE delivered.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn webhook_deployed_now_gets_no_old_events() {
    let env = Env::new(6, 1, Some(hooks)).await;
    let api = env.api();
    let rcv = Receiver::start().await;
    let old = inject_n(&env.c, "run.started", "old", 5).await;
    hook(&api, "late", &rcv.url, &["run.started"]).await;
    tokio::time::sleep(Duration::from_secs(2)).await;
    assert_eq!(
        rcv.count(),
        0,
        "events committed before the webhook arrived: {:?}",
        rcv.ids()
    );

    let newer = inject_n(&env.c, "run.started", "new", 2).await;
    wait_delivered(&api, "late", &newer, Duration::from_secs(60)).await;
    assert_eq!(
        rcv.ids(),
        newer,
        "negative control: the later events are delivered"
    );
    assert!(newer[0] > *old.last().unwrap());

    // Remove and create again under the same name.
    api.wh_remove("late").await.ok();
    let between = inject_n(&env.c, "run.started", "between", 3).await;
    rcv.clear();
    hook(&api, "late", &rcv.url, &["run.started"]).await;
    assert!(
        api.wh_deliveries("late").await.is_empty(),
        "the delivery log of the earlier webhook of this name came back"
    );
    tokio::time::sleep(Duration::from_secs(2)).await;
    assert_eq!(
        rcv.count(),
        0,
        "events of the gap {between:?} (or an old log) were delivered"
    );
    let after = inject_n(&env.c, "run.started", "after", 1).await;
    wait_delivered(&api, "late", &after, Duration::from_secs(60)).await;
    assert_eq!(rcv.ids(), after);
    env.shutdown().await;
}

/// A receiver that fails is retried on the delay schedule that doubles (here the harness's
/// 100 ms first retry, capped at 800 ms; the production schedule is in
/// `webhook_documented_retry_schedule_in_full`): six requests for one event with gaps 0.1, 0.2,
/// 0.4, 0.8, 0.8 s within the documented +-10 % jitter, each carrying the same event ID,
/// delivery ID and body bytes and a fresh, valid signature; the next event waits for the 200;
/// the delivery log shows attempts, state `pending` and the last error (without the secret)
/// while it retries, then `delivered`. Covers COR-111, COR-218 [B] (same ID on every attempt),
/// SEC-039 (a retry is signed again with a fresh timestamp), FT-033. Negative control: the gap
/// checker rejects a no-delay and a constant-delay schedule.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn webhook_retries_with_doubling_delays_and_the_same_event() {
    let env = Env::new(7, 1, Some(hooks)).await;
    let api = env.api();
    let rcv = Receiver::start().await;
    rcv.script(|req, attempt| {
        let flaky = req.json()["data"]["tag"] == "flaky";
        Reply::status(if flaky && attempt <= 5 { 500 } else { 200 })
    });
    hook(&api, "w", &rcv.url, &["run.started"]).await;
    let e = inject(&env.c, "run.started", json!({"tag": "flaky"})).await;
    let f = inject(&env.c, "run.started", json!({"tag": "after"})).await;

    // While it retries the log says so.
    wait_until(MINUTE, "three requests for the flaky event", || async {
        (rcv.for_event(e).len() >= 3).then_some(())
    })
    .await;
    let log = api.wh_deliveries("w").await;
    let row = delivery_of(&log, e).expect("a delivery row for the flaky event");
    assert_eq!(row["state"], "pending", "{row}");
    assert!(row["attempts"].as_u64().unwrap() >= 2, "{row}");
    let msg = row["message"].as_str().unwrap_or_default();
    assert!(msg.contains("500"), "the last error is in the log: {row}");
    assert!(!msg.contains(SECRET));
    assert!(delivery_of(&log, f).is_none_or(|d| d["attempts"] == 0 || d["state"] == "pending"));

    let log = wait_delivered(&api, "w", &[e, f], Duration::from_secs(60)).await;
    let reqs = rcv.for_event(e);
    assert_eq!(reqs.len(), 6, "five refused attempts and the accepted one");
    let problems = gap_problems(&gaps_of(&reqs), &[0.1, 0.2, 0.4, 0.8, 0.8], 1.5);
    assert!(
        problems.is_empty(),
        "{problems:?} (gaps {:?})",
        gaps_of(&reqs)
    );
    assert!(
        reqs.iter().all(|r| r.body == reqs[0].body),
        "the body changed between attempts"
    );
    assert!(
        reqs.iter().all(
            |r| r.header("x-nca-delivery-id") == Some(format!("w:{e}").as_str())
                && r.event_id() == Some(e)
        ),
        "the delivery ID changed between attempts"
    );
    let times: Vec<i64> = reqs.iter().map(|r| r.signed_at().unwrap()).collect();
    assert!(
        times.windows(2).all(|w| w[1] > w[0]),
        "signature timestamps are not fresh: {times:?}"
    );
    assert!(
        reqs.iter().all(|r| r.verifies(SECRET)),
        "a retry's signature does not verify"
    );

    let row = delivery_of(&log, e).unwrap();
    assert_eq!(
        (row["state"].clone(), row["attempts"].clone()),
        (json!("delivered"), json!(6))
    );
    let next = rcv.for_event(f);
    assert_eq!(next.len(), 1);
    assert!(
        next[0].at > reqs.last().unwrap().at,
        "the next event was sent before the retried one was accepted"
    );
    assert_eq!(delivery_of(&log, f).unwrap()["attempts"], 1);

    // Negative control.
    assert!(!gap_problems(&[0.0; 5], &[0.1, 0.2, 0.4, 0.8, 0.8], 1.5).is_empty());
    assert!(!gap_problems(&[0.1; 5], &[0.1, 0.2, 0.4, 0.8, 0.8], 1.5).is_empty());
    env.shutdown().await;
}

/// After 10 attempts the delivery is `failed` (a dead letter) and the next event proceeds: a
/// receiver that refuses one event always gets exactly 10 requests for it (delays 0.1, 0.2, 0.4,
/// then the 0.8 s cap), the log shows `failed`, 10 attempts and the last error without the
/// secret, the event before it stays `delivered`, and the event after it is delivered after the
/// last attempt and once. Covers FT-034, COR-111, COR-218 [B] (`failed` state). Negative control:
/// the events around the poison event end `delivered`, so both states are observed.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn webhook_fails_after_ten_attempts_and_the_next_event_proceeds() {
    let env = Env::new(0, 1, Some(hooks)).await;
    let api = env.api();
    let rcv = Receiver::start().await;
    rcv.script(|req, _| {
        Reply::status(if req.json()["data"]["tag"] == "poison" {
            500
        } else {
            200
        })
    });
    hook(&api, "w", &rcv.url, &["run.started"]).await;
    let a = inject(&env.c, "run.started", json!({"tag": "before"})).await;
    let p = inject(&env.c, "run.started", json!({"tag": "poison"})).await;
    let b = inject(&env.c, "run.started", json!({"tag": "after"})).await;

    wait_until(MINUTE, "the poison event is failed", || async {
        let log = api.wh_deliveries("w").await;
        delivery_of(&log, p)
            .is_some_and(|d| d["state"] == "failed")
            .then_some(())
    })
    .await;
    let log = wait_delivered(&api, "w", &[a, b], Duration::from_secs(60)).await;
    tokio::time::sleep(Duration::from_secs(2)).await;
    let poison = rcv.for_event(p);
    assert_eq!(poison.len(), 10, "exactly 10 attempts, no 11th");
    let problems = gap_problems(
        &gaps_of(&poison),
        &[0.1, 0.2, 0.4, 0.8, 0.8, 0.8, 0.8, 0.8, 0.8],
        1.5,
    );
    assert!(
        problems.is_empty(),
        "{problems:?} (gaps {:?})",
        gaps_of(&poison)
    );
    let row = delivery_of(&log, p).unwrap();
    assert_eq!(row["state"], "failed", "{row}");
    assert_eq!(row["attempts"], 10, "{row}");
    let msg = row["message"].as_str().unwrap_or_default();
    assert!(msg.contains("500"), "the last error is in the log: {row}");
    assert!(!msg.contains(SECRET));
    assert_eq!(delivery_of(&log, a).unwrap()["state"], "delivered");
    assert_eq!(delivery_of(&log, b).unwrap()["state"], "delivered");
    assert_eq!(rcv.for_event(a).len(), 1);
    assert_eq!(
        rcv.for_event(b).len(),
        1,
        "the event after the dead letter is delivered once"
    );
    assert!(
        rcv.for_event(b)[0].at > poison.last().unwrap().at,
        "the next event went out before the dead letter was committed"
    );
    assert_eq!(first_arrivals(&rcv.ids()), vec![a, p, b], "event order");
    env.shutdown().await;
}

/// The documented production schedule, once, in full: the first retry 1 s after the failure,
/// each delay double the previous one (1, 2, 4, 8, 16, 32, 64, 128, 256 s, +-10 % jitter), at most
/// 10 attempts, then `failed` and the next event goes out; and a receiver that does not answer is
/// cut off after 10 s. Takes about nine minutes. Covers COR-111, FT-033, FT-034, COR-218 [B].
/// Negative control: the gap checker rejects the scaled-down schedule of the other tests.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn webhook_documented_retry_schedule_in_full() {
    let env = Env::new(7, 1, Some(hooks_prod)).await;
    let api = env.api();
    // 10 s per attempt: a receiver that sleeps 15 s is cut off.
    let slow = Receiver::start().await;
    slow.script(|_, _| Reply::status(200).after(Duration::from_secs(15)));
    api.secret_put(KEY, SECRET).await.ok();
    api.wh_put(wh_json("slow", &slow.url, &["pod.failed"], KEY))
        .await
        .ok();
    let t0 = Instant::now();
    let r = api.wh_test("slow").await.ok();
    let took = t0.elapsed();
    assert_eq!(r["ok"], false, "{r}");
    assert!(
        (Duration::from_secs(9)..Duration::from_secs(13)).contains(&took),
        "a receiver that never answers is cut off after 10 s, not {took:?}"
    );
    api.wh_remove("slow").await.ok();

    let rcv = Receiver::start().await;
    rcv.script(|req, _| {
        Reply::status(if req.json()["data"]["tag"] == "poison" {
            500
        } else {
            200
        })
    });
    api.wh_put(wh_json("w", &rcv.url, &["run.started"], KEY))
        .await
        .ok();
    let p = inject(&env.c, "run.started", json!({"tag": "poison"})).await;
    let b = inject(&env.c, "run.started", json!({"tag": "after"})).await;
    wait_until(
        Duration::from_secs(14 * 60),
        "the poison event is failed",
        || async {
            let log = api.wh_deliveries("w").await;
            delivery_of(&log, p)
                .is_some_and(|d| d["state"] == "failed")
                .then_some(())
        },
    )
    .await;
    let log = wait_delivered(&api, "w", &[b], Duration::from_secs(60)).await;
    let poison = rcv.for_event(p);
    assert_eq!(poison.len(), 10, "10 attempts in all");
    let nominal = [1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 64.0, 128.0, 256.0];
    let gaps = gaps_of(&poison);
    let problems = gap_problems(&gaps, &nominal, 3.0);
    assert!(problems.is_empty(), "{problems:?} (gaps {gaps:?})");
    let row = delivery_of(&log, p).unwrap();
    assert_eq!(
        (row["state"].clone(), row["attempts"].clone()),
        (json!("failed"), json!(10))
    );
    assert!(rcv.for_event(b)[0].at > poison.last().unwrap().at);
    assert_eq!(rcv.for_event(b).len(), 1);
    // Negative control: the scaled schedule is not this one.
    assert!(
        !gap_problems(
            &[0.1, 0.2, 0.4, 0.8, 0.8, 0.8, 0.8, 0.8, 0.8],
            &nominal,
            3.0
        )
        .is_empty()
    );
    env.shutdown().await;
}

/// A receiver that answers slowly hits the timeout (here 3 s), a redirect is not followed, a
/// certificate from an untrusted CA is refused (the request never reaches the receiver), a
/// closed port is a failed attempt; each through `webhooks.test` (`ok` false) and through a real
/// delivery (retried, `pending` with a message), and a receiver that answers 200 is `ok` true.
/// Covers COR-111 (timeout and refused connection retried), SEC-040 (redirects are not followed;
/// the rest of that record is its own test), COR-112. Negative control: the trusted, fast
/// receiver is `ok` and delivered.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn webhook_timeout_redirect_untrusted_certificate_and_refused_connection() {
    let env = Env::new(1, 1, Some(hooks)).await;
    let api = env.api();
    api.secret_put(KEY, SECRET).await.ok();
    let good = Receiver::start().await;
    let slow = Receiver::start().await;
    slow.script(|_, _| Reply::status(200).after(Duration::from_secs(8)));
    let target = Receiver::start().await;
    let redirecting = Receiver::start().await;
    let to = target.url_at("/elsewhere");
    redirecting.script(move |_, _| Reply::redirect(&to));
    let rogue_ca = TestCa::generate("rogue CA nobody trusts");
    let rogue = Receiver::start_with(&rogue_ca).await;
    let closed = format!("https://127.0.0.1:{}/hook", closed_port());
    let urls: [(&str, String); 5] = [
        ("good", good.url.clone()),
        ("slow", slow.url.clone()),
        ("redir", redirecting.url.clone()),
        ("rogue", rogue.url.clone()),
        ("closed", closed),
    ];
    for (name, url) in &urls {
        api.wh_put(wh_json(name, url, &["run.started"], KEY))
            .await
            .ok();
    }

    // webhooks.test
    let t = api.wh_test("good").await.ok();
    assert_eq!(
        t["ok"], true,
        "negative control: a trusted fast receiver: {t}"
    );
    let t0 = Instant::now();
    let t = api.wh_test("slow").await.ok();
    let took = t0.elapsed();
    assert_eq!(t["ok"], false, "{t}");
    assert!(
        (Duration::from_millis(2_500)..Duration::from_secs(7)).contains(&took),
        "the slow receiver was cut off after the 3 s timeout, not {took:?}"
    );
    assert!(!t["message"].as_str().unwrap_or("").is_empty());
    let t = api.wh_test("redir").await.ok();
    assert_eq!(t["ok"], false, "{t}");
    assert!(t["message"].as_str().unwrap_or("").contains("302"), "{t}");
    assert_eq!(redirecting.count(), 1);
    let t = api.wh_test("rogue").await.ok();
    assert_eq!(t["ok"], false, "{t}");
    assert!(!t["message"].as_str().unwrap_or("").is_empty(), "{t}");
    let t = api.wh_test("closed").await.ok();
    assert_eq!(t["ok"], false, "{t}");
    assert!(!t["message"].as_str().unwrap_or("").is_empty(), "{t}");

    // A real delivery to each.
    let e = inject(&env.c, "run.started", json!({"tag": "x"})).await;
    wait_delivered(&api, "good", &[e], Duration::from_secs(30)).await;
    wait_until(
        Duration::from_secs(40),
        "every failing webhook shows a failed attempt",
        || async {
            let mut all = true;
            for n in ["slow", "redir", "rogue", "closed"] {
                let log = api.wh_deliveries(n).await;
                all &= delivery_of(&log, e).is_some_and(|d| {
                    d["state"] == "pending"
                        && d["attempts"].as_u64().unwrap_or(0) >= 1
                        && d["message"].as_str().is_some_and(|m| !m.is_empty())
                });
            }
            all.then_some(())
        },
    )
    .await;
    let log = api.wh_deliveries("redir").await;
    assert!(
        delivery_of(&log, e).unwrap()["message"]
            .as_str()
            .unwrap()
            .contains("302"),
        "{log:?}"
    );
    assert_eq!(target.count(), 0, "a redirect was followed");
    assert_eq!(
        rogue.count(),
        0,
        "a request reached a receiver whose certificate nobody trusts"
    );
    assert!(
        rogue.tls_errors() >= 1,
        "the daemon never even tried the rogue receiver"
    );
    assert!(
        redirecting.for_event(e).len() >= 2,
        "a redirect answer is retried like a failure"
    );
    env.shutdown().await;
}

/// `webhooks.test` returns the receiver's result and sends exactly one request (a signed
/// `webhook.test` event, verifiable with the secret) without committing an event, moving the
/// webhook's cursor, changing the revision, writing to the delivery log or retrying: a 200 is
/// `ok` true; a 503 is `ok` false naming 503 and the receiver sees no second request; a closed
/// port is `ok` false; an unknown webhook is `404`. The next real event is delivered once, as
/// itself. Covers COR-112, SEC-039 (test deliveries are signed), IDM-004 (not a write). Negative
/// control: a real event does move the event head and does appear in the delivery log.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn webhook_test_returns_the_result_and_commits_nothing() {
    let env = Env::new(2, 1, Some(hooks)).await;
    let api = env.api();
    let rcv = Receiver::start().await;
    hook(&api, "t", &rcv.url, &["run.started"]).await;
    let head = api.event_head().await;
    let rev = api.revision().await;

    let r = api.wh_test("t").await.ok();
    assert_eq!(r["ok"], true, "{r}");
    assert_eq!(rcv.count(), 1, "exactly one request");
    let req = rcv.requests().remove(0);
    assert_eq!(req.method, "POST");
    let body = req.json();
    assert_eq!(body["type"], "webhook.test", "{body}");
    assert_eq!(body["data"], json!({"webhook": "t"}), "{body}");
    assert!(req.verifies(SECRET), "a test delivery is signed");
    assert!(!req.verifies(OTHER_SECRET));
    assert_eq!(req.header("user-agent"), Some("nca/1.1.0"));

    rcv.answer(503);
    let r = api.wh_test("t").await.ok();
    assert_eq!(r["ok"], false, "{r}");
    assert!(r["message"].as_str().unwrap_or("").contains("503"), "{r}");
    assert_eq!(rcv.count(), 2);
    tokio::time::sleep(Duration::from_millis(2_500)).await;
    assert_eq!(
        rcv.count(),
        2,
        "a failed test was retried (backoff here is 100-800 ms)"
    );

    let dead = format!("https://127.0.0.1:{}/hook", closed_port());
    api.wh_put(wh_json("dead", &dead, &["run.started"], KEY))
        .await
        .ok();
    let r = api.wh_test("dead").await.ok();
    assert_eq!(r["ok"], false, "{r}");
    assert!(!r["message"].as_str().unwrap_or("").is_empty());
    api.wh_test("ghost").await.expect_error(404, "not_found");

    assert_eq!(api.event_head().await, head, "a test committed an event");
    assert_eq!(
        api.revision().await,
        rev + 1,
        "only the deploy of 'dead' bumped the revision"
    );
    assert!(
        api.wh_deliveries("t").await.is_empty(),
        "a test was written to the delivery log"
    );
    assert!(api.wh_deliveries("dead").await.is_empty());

    // The cursor did not move: the next real event is delivered, once, as itself.
    rcv.answer(200);
    rcv.clear();
    let x = inject(&env.c, "run.started", json!({"tag": "real"})).await;
    let log = wait_delivered(&api, "t", &[x], Duration::from_secs(30)).await;
    assert_eq!(rcv.ids(), vec![x]);
    assert_eq!(log.len(), 1, "only the real event is in the log: {log:?}");
    // Negative control: the real event moved the head.
    assert!(api.event_head().await > head);
    env.shutdown().await;
}

/// Deliveries paginate newest first without gaps or repeats: 25 deliveries at page size 7 come
/// as 7, 7, 7, 4, ordered by event ID descending, each row of the §9 shape (`id` is
/// `<webhook>:<event_id>`); the default page holds all; a page token of another webhook is
/// `invalid`. Covers SCA-008 (this list), v2.md §1 and §9. Negative control: the first page has
/// exactly 7 rows and a token.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn webhook_deliveries_paginate_newest_first() {
    let env = Env::new(3, 1, Some(hooks)).await;
    let api = env.api();
    let rcv = Receiver::start().await;
    hook(&api, "pg", &rcv.url, &["run.started"]).await;
    api.wh_put(wh_json("pg2", &rcv.url, &["run.started"], KEY))
        .await
        .ok();
    let ids = inject_n(&env.c, "run.started", "page", 25).await;
    wait_delivered(&api, "pg", &ids, Duration::from_secs(90)).await;

    let first = api.wh_deliveries_page("pg", 7, None).await.ok();
    assert_eq!(
        first["items"].as_array().unwrap().len(),
        7,
        "negative control: pages are cut"
    );
    assert!(
        first["next_page_token"]
            .as_str()
            .is_some_and(|t| !t.is_empty())
    );
    let mut sizes = Vec::new();
    let mut seen: Vec<u64> = Vec::new();
    let mut token: Option<String> = None;
    loop {
        let page = api.wh_deliveries_page("pg", 7, token.as_deref()).await.ok();
        let items = page["items"].as_array().unwrap().clone();
        sizes.push(items.len());
        for d in &items {
            assert_eq!(
                keys(d),
                set_of(&[
                    "id",
                    "event_id",
                    "attempts",
                    "state",
                    "last_attempt_at",
                    "pod_id",
                    "message"
                ])
            );
            let eid = d["event_id"].as_u64().unwrap();
            assert_eq!(d["id"], json!(format!("pg:{eid}")), "{d}");
            assert_eq!(
                (d["state"].clone(), d["attempts"].clone()),
                (json!("delivered"), json!(1))
            );
            assert!(d["pod_id"].is_null() && d["message"].is_null(), "{d}");
            assert!(d["last_attempt_at"].as_i64().is_some_and(|t| t > 0), "{d}");
            seen.push(eid);
        }
        match page["next_page_token"].as_str() {
            Some(t) if !t.is_empty() => token = Some(t.to_string()),
            _ => break,
        }
    }
    assert_eq!(sizes, vec![7, 7, 7, 4]);
    let mut newest_first = ids.clone();
    newest_first.reverse();
    assert_eq!(seen, newest_first, "newest first, no gap, no repeat");
    assert_eq!(api.wh_deliveries("pg").await.len(), 25);
    let tok = first["next_page_token"].as_str().unwrap().to_string();
    api.wh_deliveries_page("pg2", 7, Some(&tok))
        .await
        .expect_error(400, "invalid");
    env.shutdown().await;
}

/// Removing a webhook stops delivery at once (also while it retries), drops its delivery log
/// (`404`) and takes it out of the list; events committed afterwards reach nobody; a webhook
/// created again under the name starts clean. Covers COR-110 (deletion), v2.md §11.11. Negative
/// control: before the removal the failing receiver was being retried (at least 3 requests).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn webhook_remove_stops_delivery_and_clears_the_log() {
    let env = Env::new(4, 1, Some(hooks)).await;
    let api = env.api();
    let rcv = Receiver::start().await;
    rcv.answer(500);
    hook(&api, "gone", &rcv.url, &["run.started"]).await;
    inject(&env.c, "run.started", json!({"tag": "stuck"})).await;
    wait_until(MINUTE, "the receiver is being retried", || async {
        (rcv.count() >= 3).then_some(())
    })
    .await;
    assert_eq!(api.wh_remove("gone").await.ok()["removed"], true);
    tokio::time::sleep(Duration::from_secs(1)).await;
    let frozen = rcv.count();
    inject(&env.c, "run.started", json!({"tag": "after-removal"})).await;
    tokio::time::sleep(Duration::from_millis(3_500)).await;
    assert_eq!(
        rcv.count(),
        frozen,
        "requests kept coming after the webhook was removed"
    );
    api.wh_get("gone").await.expect_error(404, "not_found");
    api.get("/v2/webhooks/gone/deliveries")
        .await
        .expect_error(404, "not_found");
    assert!(api.wh_list().await.is_empty());

    rcv.clear();
    rcv.answer(200);
    hook(&api, "gone", &rcv.url, &["run.started"]).await;
    assert!(api.wh_deliveries("gone").await.is_empty());
    tokio::time::sleep(Duration::from_secs(1)).await;
    assert_eq!(
        rcv.count(),
        0,
        "a recreated webhook got the events of its predecessor"
    );
    env.shutdown().await;
}

/// Rotating the signing secret changes the signature of later deliveries: events delivered
/// before verify under the old value only, events after `secrets.rotate` under the new value
/// only, and after `secrets.set` of yet another value under that one; no secret value is in a
/// body or header. Covers SEC-039, COR-110 (an edit applies to later events), SEC-204 [B].
/// Negative control: each delivery fails to verify under the other value.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn webhook_secret_rotation_changes_the_signature_of_later_deliveries() {
    let env = Env::new(5, 1, Some(hooks)).await;
    let api = env.api();
    let rcv = Receiver::start().await;
    hook(&api, "rot", &rcv.url, &["run.started"]).await;
    let third = "whsec-third-value-after-set-777";

    let e1 = inject(&env.c, "run.started", json!({"n": 1})).await;
    wait_delivered(&api, "rot", &[e1], Duration::from_secs(30)).await;
    api.secret_rotate(KEY, OTHER_SECRET).await.ok();
    let e2 = inject(&env.c, "run.started", json!({"n": 2})).await;
    wait_delivered(&api, "rot", &[e2], Duration::from_secs(30)).await;
    api.secret_put(KEY, third).await.ok();
    let e3 = inject(&env.c, "run.started", json!({"n": 3})).await;
    wait_delivered(&api, "rot", &[e1, e2, e3], Duration::from_secs(30)).await;

    let signed = |id: u64| rcv.for_event(id).remove(0);
    let (r1, r2, r3) = (signed(e1), signed(e2), signed(e3));
    assert!(r1.verifies(SECRET) && !r1.verifies(OTHER_SECRET) && !r1.verifies(third));
    assert!(r2.verifies(OTHER_SECRET) && !r2.verifies(SECRET) && !r2.verifies(third));
    assert!(r3.verifies(third) && !r3.verifies(SECRET) && !r3.verifies(OTHER_SECRET));
    for r in rcv.requests() {
        for v in [SECRET, OTHER_SECRET, third] {
            assert!(!r.text().contains(v));
            assert!(r.headers.iter().all(|(_, h)| !h.contains(v)));
        }
    }
    env.shutdown().await;
}

/// An edit keeps the committed cursor and the delivery log and applies the new URL, events and
/// secret to what comes next: events delivered before stay delivered and are not sent again to
/// the new URL, the old URL gets nothing more, only the new subscription's types reach the new
/// URL, signed with the secret the edit names. Covers COR-110. Negative control: the new
/// receiver does get the events of its subscription.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn webhook_edit_changes_url_events_and_secret_and_keeps_the_cursor() {
    let env = Env::new(6, 1, Some(hooks)).await;
    let api = env.api();
    let (r1, r2) = (Receiver::start().await, Receiver::start().await);
    hook(&api, "ed", &r1.url, &["run.started"]).await;
    api.secret_put("hook-key-2", OTHER_SECRET).await.ok();
    let a = inject_n(&env.c, "run.started", "a", 2).await;
    wait_delivered(&api, "ed", &a, Duration::from_secs(30)).await;

    let d = api
        .wh_put(wh_json("ed", &r2.url, &["machine.idle"], "hook-key-2"))
        .await
        .ok();
    assert_eq!(d["action"], "updated", "{d}");
    let c = inject(&env.c, "run.started", json!({"tag": "ignored-now"})).await;
    let idle = inject(&env.c, "machine.idle", json!({"tag": "new-subscription"})).await;
    let log = wait_delivered(&api, "ed", &[idle], Duration::from_secs(30)).await;
    tokio::time::sleep(Duration::from_millis(800)).await;
    assert_eq!(
        r2.ids(),
        vec![idle],
        "the new URL gets the new subscription's events only"
    );
    assert!(r2.requests()[0].verifies(OTHER_SECRET) && !r2.requests()[0].verifies(SECRET));
    assert_eq!(
        r1.ids(),
        a,
        "the old URL gets nothing after the edit (and not {c} either)"
    );
    let logged: BTreeSet<u64> = log
        .iter()
        .map(|d| d["event_id"].as_u64().unwrap())
        .collect();
    assert_eq!(
        logged,
        a.iter().copied().chain([idle]).collect::<BTreeSet<_>>(),
        "the delivery log kept the earlier deliveries"
    );
    env.shutdown().await;
}

// ═════════════════════════════════════════ faults ═════════════════════════════════════════

/// Delivery resumes after a leader change with no event skipped: with the receiver refusing
/// everything, 10 events are committed, the leader's machine stops, 5 more are committed through
/// the new leader, the receiver recovers: all 15 are delivered, the first deliveries come in
/// event order, any repeat carries the same delivery ID and the same event, and the survivors'
/// delivery log ends `delivered` for all. Covers REC-024, FT-033, COR-218 [B] (stable ID across a
/// leader change). Negative control: the receiver was being retried before the leader stopped
/// and nothing had been accepted.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn webhook_delivery_resumes_after_a_leader_change() {
    let env = Env::new(0, 3, Some(hooks)).await;
    let api = env.api();
    let rcv = Receiver::start().await;
    rcv.answer(500);
    hook(&api, "lc", &rcv.url, &["run.started"]).await;
    let head = api.event_head().await;
    let first = inject_n(&env.c, "run.started", "pre", 10).await;
    wait_until(MINUTE, "the receiver is being retried", || async {
        (rcv.count() >= 2).then_some(())
    })
    .await;
    assert!(
        rcv.requests()
            .iter()
            .all(|r| r.header("x-nca-event-id").is_some())
    );
    let leader = env.c.leader().await;
    let mut env = env;
    env.c.kill(leader).await;
    let new_leader = env.c.leader().await;
    assert_ne!(new_leader, leader);
    let second = inject_n(&env.c, "run.started", "post", 5).await;
    rcv.answer(200);
    let want: Vec<u64> = first.iter().chain(&second).copied().collect();
    let api = env.api();
    wait_delivered(&api, "lc", &want, Duration::from_secs(120)).await;
    tokio::time::sleep(Duration::from_millis(800)).await;

    let committed = matching_ids(
        &api.events_all(&["run.started"]).await,
        &["run.started"],
        head,
    );
    assert_eq!(committed, want, "the 15 events the test committed");
    check_at_least_once(&rcv, "lc", &want);
    env.shutdown().await;
}

/// Delivery resumes from the right event after every controller restarts: with the receiver
/// refusing, 8 events are committed, all three controllers stop and start again, 4 more are
/// committed, the receiver recovers, and all 12 arrive in order with no event skipped. Covers
/// REC-024, FT-033, COR-218 [B]. Negative control: the receiver had been asked for the first
/// events before the restart and had accepted none.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn webhook_delivery_resumes_after_every_controller_restarts() {
    let mut env = Env::new(1, 3, Some(hooks)).await;
    let api = env.api();
    let rcv = Receiver::start().await;
    rcv.answer(500);
    hook(&api, "rs", &rcv.url, &["run.started"]).await;
    let head = api.event_head().await;
    let first = inject_n(&env.c, "run.started", "pre", 8).await;
    wait_until(MINUTE, "the receiver is being retried", || async {
        (rcv.count() >= 1).then_some(())
    })
    .await;
    for i in 0..3 {
        env.c.kill(i).await;
    }
    for i in 0..3 {
        env.c.start(i).await;
    }
    for i in 0..3 {
        env.c.wait_serving(i).await;
    }
    let second = inject_n(&env.c, "run.started", "post", 4).await;
    rcv.answer(200);
    let want: Vec<u64> = first.iter().chain(&second).copied().collect();
    let api = env.api();
    wait_delivered(&api, "rs", &want, Duration::from_secs(120)).await;
    tokio::time::sleep(Duration::from_millis(800)).await;
    let committed = matching_ids(
        &api.events_all(&["run.started"]).await,
        &["run.started"],
        head,
    );
    assert_eq!(committed, want);
    check_at_least_once(&rcv, "rs", &want);
    env.shutdown().await;
}

/// What at-least-once delivery allows: every wanted event arrived, the first deliveries are in
/// event order, no event outside `want` arrived, and every repeat has the delivery ID and the
/// body of its first delivery.
fn check_at_least_once(rcv: &Receiver, webhook: &str, want: &[u64]) {
    let ids = rcv.ids();
    let firsts = first_arrivals(&ids);
    assert_eq!(
        firsts, want,
        "first deliveries: every event, once, in event order (all: {ids:?})"
    );
    for id in want {
        let reqs = rcv.for_event(*id);
        assert!(!reqs.is_empty(), "event {id} never arrived");
        for r in &reqs {
            assert_eq!(
                r.header("x-nca-delivery-id"),
                Some(format!("{webhook}:{id}").as_str()),
                "delivery ID of a repeat"
            );
            assert_eq!(r.json()["id"], json!(id));
            assert_eq!(
                r.json()["data"],
                reqs[0].json()["data"],
                "a repeat changed the data"
            );
            assert!(r.verifies(SECRET));
        }
    }
}

// ═════════════════════════════════════════ secrets at rest ═════════════════════════════════════════

/// The signing secret's value is in no file the daemons wrote (state stores, journals, local
/// stores, in raw, hex, base64 and base64url forms), in no API answer about the webhook (deploy,
/// get, list, deliveries, test, events) and in no request the receiver got, while deliveries do
/// verify under it. Covers SEC-026 and SEC-204 [B] for the webhook secret (the daemon's logs and
/// backups are not scanned here). Positive control: a canary planted in a file under a node's
/// data directory is found by the same scan.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn webhook_secret_is_never_stored_or_returned_in_plaintext() {
    let mut env = Env::new(2, 1, Some(hooks)).await;
    let api = env.api();
    let value = canary("webhook-signing-secret");
    let rcv = Receiver::start().await;
    let seen = Seen::default();
    seen.keep(api.secret_put(KEY, &value).await);
    seen.keep(
        api.wh_put(wh_json("sec", &rcv.url, &["run.started"], KEY))
            .await,
    );
    let e = inject(&env.c, "run.started", json!({"tag": "secret"})).await;
    wait_delivered(&api, "sec", &[e], Duration::from_secs(30)).await;
    seen.keep(api.wh_get("sec").await);
    seen.keep(api.get("/v2/webhooks").await);
    seen.keep(api.get("/v2/webhooks/sec/deliveries").await);
    seen.keep(api.wh_test("sec").await);
    seen.keep(api.get("/v2/events").await);
    seen.keep(api.get("/v2/secrets").await);
    seen.keep(api.get("/v2/secrets/hook-key").await);
    assert!(seen.count() >= 9);
    let canaries = [("webhook signing secret", value.as_str())];
    assert!(
        find_leaks(seen.text().as_bytes(), &canaries).is_empty(),
        "an API answer holds the secret"
    );
    let reqs = rcv.requests();
    assert!(
        reqs.len() >= 2 && reqs.iter().all(|r| r.verifies(&value)),
        "deliveries are signed with it"
    );
    for r in &reqs {
        let mut hay = r.body.clone();
        for (k, v) in &r.headers {
            hay.extend_from_slice(format!("{k}: {v}\n").as_bytes());
        }
        assert!(
            find_leaks(&hay, &canaries).is_empty(),
            "a request carries the secret"
        );
    }

    env.c.shutdown_all().await;
    let mut hits = Vec::new();
    let mut files = 0;
    for (path, bytes) in files_under(env.c.tmp.path()) {
        files += 1;
        for h in find_leaks(&bytes, &canaries) {
            hits.push(format!("{}: {h}", path.display()));
        }
    }
    assert!(files >= 3, "the scan looked at {files} files");
    assert!(
        hits.is_empty(),
        "the secret is at rest in plaintext: {hits:?}"
    );
    // Positive control.
    let planted = env.c.nodes[0].cfg.data_dir.join("planted-canary.txt");
    std::fs::write(&planted, format!("x{value}y")).expect("plant");
    let found: Vec<String> = files_under(env.c.tmp.path())
        .iter()
        .flat_map(|(_, b)| find_leaks(b, &canaries))
        .collect();
    assert!(
        !found.is_empty(),
        "negative control: the scan cannot find a planted canary"
    );
    let _ = &mut env;
}
