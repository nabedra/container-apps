//! Error paths index the request body, not the normalized declaration (decision 32; v2.md §5,
//! §8; plan `cluster/app.md`): the normalizer sorts `handlers` by event, `routes` by
//! `(domain, path)`, `scale.rules` by their canonical JSON and a webhook's `events`; an error about
//! the second entry the caller sent is at `...[1]`, also when it is found after normalization,
//! by the state machine (a handler that does not fit, a missing secret, a route owned by another
//! app) or while an image is resolved, and in a batch the app is `apps[i]` by the request's index
//! (not by the order the daemon sorts the apps in).
//!
//! Rubric records: EDGE-010 (a malformed declaration is refused whole, naming the field),
//! EDGE-306 (invalid handler declarations), RES-303 (a handler that does not fit the
//! controllers), EDGE-012 (a secret that does not exist), EDGE-013 (a route owned by another
//! app), EDGE-203 (an image that cannot be resolved, `invalid` at the image's path).
//!
//! Every case asks for the same refusal twice: alone and inside a batch (`apps[2].`), and checks
//! that nothing was committed. The requests are built so that the sorted order differs from the
//! request's: handlers `[machine.lost, app.updated, machine.joined]` sort to indices
//! `[2, 0, 1]`, so a path that used the normalized index would name another handler than the
//! one in error (negative control: for the entry in error the normalized and the request's index
//! differ in every case). The second and the third entry of a list are each invalid in a
//! different way, and fixing the second makes the third the error (negative control: the valid
//! twin of the declaration is accepted).

#[path = "support/v2_machines.rs"]
mod mach;
mod support;

use mach::*;
use serde_json::{Value, json};
use support::v2::*;

/// A handler of `event` running `image`: 0.05 cores, 32 MiB.
fn hd(event: &str, image: &str) -> Value {
    json!({"event": event, "pod_spec": {"image": image, "cpu": 0.05, "memory": 32 * MIB}})
}

/// A handler-only app.
fn happ(id: &str, handlers: Vec<Value>) -> Value {
    json!({"id": id, "handlers": handlers})
}

/// The three handlers as the request lists them: `[machine.lost, app.updated, machine.joined]`
/// (they sort to `app.updated, machine.joined, machine.lost`, so request indices 0, 1, 2 are
/// normalized indices 2, 0, 1). An entry whose event is `x` gets its place's event; any other
/// event is kept (a case that wants an invalid event).
fn three(a: Value, b: Value, c: Value) -> Vec<Value> {
    let mut out = Vec::new();
    for (mut h, event) in [
        (a, "machine.lost"),
        (b, "app.updated"),
        (c, "machine.joined"),
    ] {
        if h["event"] == json!("x") {
            h["event"] = json!(event);
        }
        out.push(h);
    }
    out
}

/// Controllers of 2 cores and 2 GiB (every handler reservation is checked against them).
async fn cluster(lane_no: usize) -> Fleet {
    Fleet::exact(lane_no, vec![Spec::exact(2.0, 2048, 20); 3], 3).await
}

/// `PUT /v2/secrets/{name}`.
async fn secret(api: &V2, name: &str) {
    api.put(&format!("/v2/secrets/{}", enc(name)), json!({"value": "v"}))
        .await
        .ok();
}

/// The cluster's observable state: its revision and the apps it holds.
async fn state(api: &V2) -> (u64, Vec<String>) {
    let apps = api
        .list_apps()
        .await
        .iter()
        .map(|a| a["id"].as_str().unwrap_or("").to_string())
        .collect();
    (api.revision().await, apps)
}

/// Asserts that deploying `decl` (an app with the id `aaa`) is refused with `status`/`code` at
/// `path`, alone and as the third app of a batch (`apps[2].<path>`), and commits nothing.
async fn refused(api: &V2, decl: Value, status: u16, code: &str, path: &str) {
    assert_eq!(
        decl["id"],
        json!("aaa"),
        "the declarations of this file are `aaa`"
    );
    let before = state(api).await;
    let r = api.deploy(decl.clone()).await;
    let e = r.expect_error(status, code);
    assert_eq!(e.path.as_deref(), Some(path), "alone: {}", r.summary());
    assert!(
        e.message.starts_with(&format!("{path}: ")),
        "the message starts with the path: {}",
        r.summary()
    );
    let batch_path = format!("apps[2].{path}");
    let r = api
        .deploy_batch(vec![
            svc("zzz", 0.05, 32).build(),
            svc("mmm", 0.05, 32).build(),
            decl,
        ])
        .await;
    let e = r.expect_error(status, code);
    assert_eq!(
        e.path.as_deref(),
        Some(batch_path.as_str()),
        "in a batch: {}",
        r.summary()
    );
    assert!(
        e.message.starts_with(&format!("{batch_path}: ")),
        "{}",
        r.summary()
    );
    assert_eq!(state(api).await, before, "{path}: something was committed");
}

/// `aaa` as an app with a main pod, these routes, and no handler.
fn routed(routes: Vec<(&str, &str)>) -> Value {
    let mut a = svc("aaa", 0.05, 32).build();
    a["routes"] = Value::Array(
        routes
            .into_iter()
            .map(|(d, p)| json!({"domain": d, "path": p, "https": true}))
            .collect(),
    );
    a
}

// ═════════════════════════════════ body validation ═════════════════════════════════

/// EDGE-010 [B], EDGE-306 [B] (decision 32, v2.md §5): an error found while the body is validated
/// names the entry as sent, for every list the normalizer sorts: `handlers`, `routes`,
/// `scale.rules`, a webhook's `events`. In each list the second and the third entry are invalid
/// in different ways; the daemon reports the second (the first in document order), and once that
/// is fixed the third. Alone and in a batch (`apps[2].`).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge010_body_errors_name_the_entry_as_sent_in_every_sorted_list() {
    let f = Fleet::exact(0, vec![Spec::roomy()], 1).await;
    let api = f.api();
    let img = "fixture/ok:1";

    // handlers: the second has an unknown event, the third a timeout of zero.
    let mut bad_event = hd("x", img);
    bad_event["event"] = json!("nosuch.event");
    let mut zero_timeout = hd("x", img);
    zero_timeout["timeout"] = json!(0);
    refused(
        &api,
        happ("aaa", three(hd("x", img), bad_event, zero_timeout.clone())),
        400,
        "invalid",
        "handlers[1].event",
    )
    .await;
    refused(
        &api,
        happ("aaa", three(hd("x", img), hd("x", img), zero_timeout)),
        400,
        "invalid",
        "handlers[2].timeout",
    )
    .await;
    // handlers: the second has too little memory, the third repeats the first one's event.
    let mut tiny = hd("x", img);
    tiny["pod_spec"]["memory"] = json!(MIB);
    refused(
        &api,
        happ("aaa", {
            let mut v = three(hd("x", img), tiny, hd("x", img));
            v[2]["event"] = json!("machine.lost");
            v
        }),
        400,
        "invalid",
        "handlers[1].pod_spec.memory",
    )
    .await;
    refused(
        &api,
        happ("aaa", {
            let mut v = three(hd("x", img), hd("x", img), hd("x", img));
            v[2]["event"] = json!("machine.lost");
            v
        }),
        400,
        "invalid",
        "handlers[2].event",
    )
    .await;

    // routes: the second has a path without a slash, the third an upper-case domain.
    refused(
        &api,
        routed(vec![
            ("m.example.com", "/"),
            ("z.example.com", "nope"),
            ("A.example.com", "/"),
        ]),
        400,
        "invalid",
        "routes[1].path",
    )
    .await;
    refused(
        &api,
        routed(vec![
            ("m.example.com", "/"),
            ("z.example.com", "/"),
            ("A.example.com", "/"),
        ]),
        400,
        "invalid",
        "routes[2].domain",
    )
    .await;

    // scale.rules: the second has a CPU target over 100, the third a second memory rule.
    let scaled = |rules: Vec<Value>| {
        let mut a = svc("aaa", 0.05, 32).build();
        a["scale"] = json!({"min": 1, "max": 3, "rules": rules});
        a
    };
    refused(
        &api,
        scaled(vec![
            json!({"type": "memory", "target": 50.0}),
            json!({"type": "cpu", "target": 150.0}),
            json!({"type": "memory", "target": 60.0}),
        ]),
        400,
        "invalid",
        "scale.rules[1].target",
    )
    .await;
    refused(
        &api,
        scaled(vec![
            json!({"type": "memory", "target": 50.0}),
            json!({"type": "cpu", "target": 70.0}),
            json!({"type": "memory", "target": 60.0}),
        ]),
        400,
        "invalid",
        "scale.rules[2].type",
    )
    .await;
    // The valid twin of all of the above is accepted (the control: these lists do deploy).
    let mut ok = routed(vec![
        ("m.example.com", "/"),
        ("z.example.com", "/"),
        ("a.example.com", "/"),
    ]);
    ok["scale"] = json!({"min": 1, "max": 3,
        "rules": [{"type": "memory", "target": 50.0}, {"type": "cpu", "target": 70.0}]});
    ok["handlers"] = Value::Array(three(hd("x", img), hd("x", img), hd("x", img)));
    api.deploy(ok).await.ok();
    api.remove_app("aaa").await.ok();

    // A webhook's events (no batch: webhooks are deployed one at a time).
    secret(&api, "whs").await;
    let wh = |events: Vec<&str>| {
        json!({"name": "ops", "url": "https://hooks.example.com/x", "events": events,
               "secret": {"secret": "whs"}})
    };
    for (events, path) in [
        (
            vec!["machine.lost", "bogus.type", "machine.lost"],
            "events[1]",
        ),
        (
            vec!["machine.lost", "app.updated", "machine.lost"],
            "events[2]",
        ),
    ] {
        let r = api.put("/v2/webhooks/ops", wh(events)).await;
        let e = r.expect_error(400, "invalid");
        assert_eq!(e.path.as_deref(), Some(path), "{}", r.summary());
    }
    api.put(
        "/v2/webhooks/ops",
        wh(vec!["machine.lost", "app.updated", "machine.joined"]),
    )
    .await
    .ok();
    f.shutdown().await;
}

// ═════════════════════════════════ commit-time checks ═════════════════════════════════

/// EDGE-306 [B], RES-303 [B], EDGE-012 [B], decision 32: errors found by the state machine at commit name
/// the handler as sent: a missing secret in the second handler's `env` (the third is too big for
/// the controllers, a different way), then, once the secret exists, the third handler's CPU; a
/// second handler whose memory does not fit, then the third's. Alone and in a batch
/// (`apps[2].`); nothing is committed by a refusal. Negative control: the valid twin (secret
/// created, sizes small) is accepted.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge306_commit_time_handler_errors_name_the_handler_as_sent() {
    let f = cluster(1).await;
    let api = f.api();
    let img = "fixture/ok:1";
    let with_secret = |secret: &str| {
        let mut b = hd("x", img);
        b["pod_spec"]["env"] = json!({"S1": {"secret": secret}});
        b
    };
    let sized = |cpu: f64, mem_mib: u64| {
        let mut c = hd("x", img);
        c["pod_spec"]["cpu"] = json!(cpu);
        c["pod_spec"]["memory"] = json!(mem_mib * MIB);
        c
    };

    // Second: a secret that does not exist. Third: more cores than a controller has.
    refused(
        &api,
        happ(
            "aaa",
            three(hd("x", img), with_secret("s-one"), sized(2.5, 32)),
        ),
        400,
        "invalid",
        "handlers[1].pod_spec.env[\"S1\"]",
    )
    .await;
    secret(&api, "s-one").await;
    refused(
        &api,
        happ(
            "aaa",
            three(hd("x", img), with_secret("s-one"), sized(2.5, 32)),
        ),
        400,
        "invalid",
        "handlers[2].pod_spec.cpu",
    )
    .await;
    // Memory: the second handler asks for more than a controller has, then the third.
    let mut big_second = with_secret("s-one");
    big_second["pod_spec"]["memory"] = json!(3072 * MIB);
    refused(
        &api,
        happ("aaa", three(hd("x", img), big_second, sized(0.1, 32))),
        400,
        "invalid",
        "handlers[1].pod_spec.memory",
    )
    .await;
    refused(
        &api,
        happ(
            "aaa",
            three(hd("x", img), with_secret("s-one"), sized(0.1, 3072)),
        ),
        400,
        "invalid",
        "handlers[2].pod_spec.memory",
    )
    .await;
    // The valid twin.
    api.deploy(happ(
        "aaa",
        three(hd("x", img), with_secret("s-one"), sized(0.1, 64)),
    ))
    .await
    .ok();
    f.shutdown().await;
}

/// EDGE-013 [B], decision 32, v2.md §5: a route owned by another app is `conflict` at the route as
/// sent: with routes `[m, z, a]` (they sort to `a, m, z`) the owned second route is
/// `routes[1]`, the owned third `routes[2]`; a body error in the third entry wins over the
/// ownership of the second (the body is validated first) and is `routes[2]`. Alone and in a batch.
/// Negative control: the same routes with nobody owning them are accepted.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge013_a_route_owned_by_another_app_is_named_by_the_request_index() {
    let f = Fleet::exact(2, vec![Spec::roomy()], 1).await;
    let api = f.api();
    api.deploy(svc("own-z", 0.05, 32).route("z.example.com", "/"))
        .await
        .ok();
    api.deploy(svc("own-a", 0.05, 32).route("a.example.com", "/"))
        .await
        .ok();
    // [m, z (owned by own-z), n]: the second.
    refused(
        &api,
        routed(vec![
            ("m.example.com", "/"),
            ("z.example.com", "/"),
            ("n.example.com", "/"),
        ]),
        409,
        "conflict",
        "routes[1]",
    )
    .await;
    // [m, n, a (owned by own-a)]: the third (its sorted index is 0).
    refused(
        &api,
        routed(vec![
            ("m.example.com", "/"),
            ("n.example.com", "/"),
            ("a.example.com", "/"),
        ]),
        409,
        "conflict",
        "routes[2]",
    )
    .await;
    // [m, z (owned), bad path]: the body error of the third entry is reported first.
    refused(
        &api,
        routed(vec![
            ("m.example.com", "/"),
            ("z.example.com", "/"),
            ("n.example.com", "no"),
        ]),
        400,
        "invalid",
        "routes[2].path",
    )
    .await;
    // The valid twin: nobody owns these.
    api.deploy(routed(vec![
        ("m.example.com", "/"),
        ("z.example.com", "/other"),
        ("n.example.com", "/"),
    ]))
    .await
    .ok();
    f.shutdown().await;
}

// ═════════════════════════════════ image resolution ═════════════════════════════════

/// EDGE-203 [B], decision 32 (`image_paths`), v2.md §8: an image that cannot be resolved (a
/// private registry without a login) is `invalid` at the path of the entry that names it in the
/// request: the second handler (`handlers[1].pod_spec.image`), the third, and, for an image two
/// handlers share, the one the request lists first; the top-level `pod_spec.image` wins over
/// a handler using the same image. Alone and in a batch (`apps[2].`). Negative control: after
/// `registries.set` the same declaration is accepted.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge203_an_unresolvable_image_is_named_by_the_request_index() {
    let f = Fleet::exact(3, vec![Spec::roomy()], 1).await;
    let api = f.api();
    f.c.world.require_login("priv-b.example.com", "u", "p");
    let bad = "priv-b.example.com/x/b:1";
    let ok = "fixture/ok:1";
    let hdl = |img: &str| hd("x", img);

    refused(
        &api,
        happ("aaa", three(hdl(ok), hdl(bad), hdl("fixture/ok2:1"))),
        400,
        "invalid",
        "handlers[1].pod_spec.image",
    )
    .await;
    refused(
        &api,
        happ("aaa", three(hdl(ok), hdl(ok), hdl(bad))),
        400,
        "invalid",
        "handlers[2].pod_spec.image",
    )
    .await;
    // Shared by the second and the third: the first use in the request.
    refused(
        &api,
        happ("aaa", three(hdl(ok), hdl(bad), hdl(bad))),
        400,
        "invalid",
        "handlers[1].pod_spec.image",
    )
    .await;
    // The app's own pod_spec uses it too: it comes first.
    let mut main = svc("aaa", 0.05, 32).image(bad).build();
    main["handlers"] = Value::Array(three(hdl(ok), hdl(bad), hdl(ok)));
    refused(&api, main, 400, "invalid", "pod_spec.image").await;

    // Control: with the login the same declaration is accepted.
    api.put(
        "/v2/registries/priv-b.example.com",
        json!({"username": "u", "password": "p"}),
    )
    .await
    .ok();
    api.deploy(happ("aaa", three(hdl(ok), hdl(bad), hdl(bad))))
        .await
        .ok();
    f.shutdown().await;
}

// ═════════════════════════════════ first error in document order ═════════════════════════════════

/// A handler of `event` that references secret `secret`, or runs `image`.
fn named(event: &str, image: &str, secret: Option<&str>) -> Value {
    let mut h = hd(event, image);
    if let Some(s) = secret {
        h["pod_spec"]["env"] = json!({"S": {"secret": s}});
    }
    h
}

/// v2.md §5: "The daemon reports the first error in document order": when the second AND the third
/// entry are wrong in the same way, the one reported is the second as the request lists them,
/// also when the sorted list would meet the third first. Handlers `[machine.lost,
/// machine.joined (error), app.updated (error)]` sort to `app.updated, machine.joined,
/// machine.lost`, so the third entry is first in the normalized list. Here: a secret that does
/// not exist in both of them.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
#[ignore = "PRODUCT: commit-time checks report the first error of the normalized list, not of the request: with two missing secrets in handlers[1] and handlers[2] the answer is at handlers[2] (v2.md §5)"]
async fn edge012_the_first_missing_secret_is_the_first_in_the_request() {
    let f = cluster(4).await;
    let api = f.api();
    refused(
        &api,
        happ(
            "aaa",
            vec![
                named("machine.lost", "fixture/ok:1", None),
                named("machine.joined", "fixture/ok:1", Some("no-one")),
                named("app.updated", "fixture/ok:1", Some("no-two")),
            ],
        ),
        400,
        "invalid",
        "handlers[1].pod_spec.env[\"S\"]",
    )
    .await;
    f.shutdown().await;
}

/// As [`edge012_the_first_missing_secret_is_the_first_in_the_request`] for an image that cannot be
/// resolved in both handlers (private registries, no login): the second handler's host sorts
/// after the third one's, so the sorted images meet the third first.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
#[ignore = "PRODUCT: image resolution reports the first image of the normalized list, not of the request: handlers[2].pod_spec.image instead of handlers[1] (v2.md §5)"]
async fn edge203_the_first_unresolvable_image_is_the_first_in_the_request() {
    let f = cluster(5).await;
    let api = f.api();
    f.c.world.require_login("priv-a.example.com", "u", "p");
    f.c.world.require_login("priv-b.example.com", "u", "p");
    refused(
        &api,
        happ(
            "aaa",
            vec![
                named("machine.lost", "fixture/ok:1", None),
                named("machine.joined", "priv-b.example.com/x/b:1", None),
                named("app.updated", "priv-a.example.com/x/a:1", None),
            ],
        ),
        400,
        "invalid",
        "handlers[1].pod_spec.image",
    )
    .await;
    f.shutdown().await;
}

/// As [`edge012_the_first_missing_secret_is_the_first_in_the_request`] for two routes owned by
/// other apps: request `[m, z, a]` sorts to `a, m, z`, and the owned routes are the second (`z`)
/// and the third (`a`).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
#[ignore = "PRODUCT: the route ownership check reports the first route of the normalized list, not of the request: routes[2] instead of routes[1] (v2.md §5)"]
async fn edge013_the_first_owned_route_is_the_first_in_the_request() {
    let f = Fleet::exact(6, vec![Spec::roomy()], 1).await;
    let api = f.api();
    api.deploy(svc("own-z", 0.05, 32).route("z.example.com", "/"))
        .await
        .ok();
    api.deploy(svc("own-a", 0.05, 32).route("a.example.com", "/"))
        .await
        .ok();
    refused(
        &api,
        routed(vec![
            ("m.example.com", "/"),
            ("z.example.com", "/"),
            ("a.example.com", "/"),
        ]),
        409,
        "conflict",
        "routes[1]",
    )
    .await;
    f.shutdown().await;
}
