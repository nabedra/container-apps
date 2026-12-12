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
use std::collections::BTreeSet;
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
    refuse(api, Req::One(decl.clone()), status, code, path).await;
    refuse(
        api,
        Req::Batch(vec![
            svc("zzz", 0.05, 32).build(),
            svc("mmm", 0.05, 32).build(),
            decl,
        ]),
        status,
        code,
        &format!("apps[2].{path}"),
    )
    .await;
}

/// What a test sends: one app (`PUT /v2/apps/{id}`) or a batch (`POST /v2/apps:deploy`).
#[derive(Clone)]
enum Req {
    One(Value),
    Batch(Vec<Value>),
}

impl Req {
    async fn send(&self, api: &V2) -> Resp {
        match self {
            Req::One(d) => api.deploy(d.clone()).await,
            Req::Batch(a) => api.deploy_batch(a.clone()).await,
        }
    }

    /// The JSON body as the caller sent it (the root a §5 path starts from).
    fn body(&self) -> Value {
        match self {
            Req::One(d) => d.clone(),
            Req::Batch(a) => json!({ "apps": a }),
        }
    }

    fn ids(&self) -> Vec<String> {
        let id = |d: &Value| d["id"].as_str().unwrap_or("").to_string();
        match self {
            Req::One(d) => vec![id(d)],
            Req::Batch(a) => a.iter().map(id).collect(),
        }
    }
}

/// The value a §5 path names in what the caller sent: dotted fields, `[i]`, `["key"]`.
fn locate<'a>(root: &'a Value, path: &str) -> Option<&'a Value> {
    let mut cur = root;
    let mut rest = path;
    while !rest.is_empty() {
        if let Some(r) = rest.strip_prefix('.') {
            rest = r;
        } else if let Some(r) = rest.strip_prefix("[\"") {
            let mut escaped = false;
            let mut end = None;
            for (i, ch) in r.char_indices() {
                if escaped {
                    escaped = false;
                    continue;
                }
                match ch {
                    '\\' => escaped = true,
                    '"' => {
                        end = Some(i);
                        break;
                    }
                    _ => {}
                }
            }
            let end = end?;
            let key: String = serde_json::from_str(&format!("\"{}\"", &r[..end])).ok()?;
            cur = cur.get(&key)?;
            rest = r[end + 1..].strip_prefix(']')?;
        } else if let Some(r) = rest.strip_prefix('[') {
            let (n, tail) = r.split_once(']')?;
            cur = cur.get(n.parse::<usize>().ok()?)?;
            rest = tail;
        } else {
            let end = rest.find(['.', '[']).unwrap_or(rest.len());
            cur = cur.get(&rest[..end])?;
            rest = &rest[end..];
        }
    }
    Some(cur)
}

/// The placed pods and the pending ones of these apps, on every machine and by `apps.pods`.
async fn pods_of(api: &V2, ids: &[String]) -> Vec<Value> {
    let mut out = Vec::new();
    for m in api.list_all("/v2/machines", &[]).await {
        let id = m["id"].as_str().unwrap_or("").to_string();
        for p in api.list_all(&format!("/v2/machines/{id}/pods"), &[]).await {
            if ids.iter().any(|i| p["app_id"] == json!(i)) {
                out.push(p);
            }
        }
    }
    for id in ids {
        let r = api.get(&format!("/v2/apps/{}/pods", enc(id))).await;
        if r.status == 200 {
            out.extend(r.items());
        }
    }
    out
}

/// Asserts that sending `req` is refused with `status`/`code` at exactly `path`, and that:
/// the message starts with the path; the path names a field of what was sent (the caller can
/// find it); the same request sent again gets the same answer (v2.md §5: the first error in
/// document order is deterministic); nothing was committed (revision and apps are as before) and
/// no pod of an app that did not exist before is placed or pending. Returns the error.
async fn refuse(api: &V2, req: Req, status: u16, code: &str, path: &str) -> ApiErr {
    let before = state(api).await;
    let fresh: Vec<String> = req
        .ids()
        .into_iter()
        .filter(|i| !before.1.contains(i))
        .collect();
    let r = req.send(api).await;
    let e = r.expect_error(status, code);
    assert_eq!(
        e.path.as_deref(),
        Some(path),
        "wrong path for {}: {}",
        req.body(),
        r.summary()
    );
    assert!(
        e.message.starts_with(&format!("{path}: ")),
        "the message starts with the path: {}",
        r.summary()
    );
    assert!(
        locate(&req.body(), path).is_some(),
        "the path {path:?} names nothing in what was sent: {}",
        req.body()
    );
    let again = req.send(api).await;
    let e2 = again.expect_error(status, code);
    assert_eq!(
        (&e2.path, &e2.message),
        (&e.path, &e.message),
        "the same request, another error: {} / {}",
        r.summary(),
        again.summary()
    );
    assert_ne!(
        e2.request_id, e.request_id,
        "two answers share a request id"
    );
    assert_eq!(state(api).await, before, "{path}: something was committed");
    for id in &fresh {
        assert_eq!(
            api.get_app(id).await.status,
            404,
            "{path}: the refused app {id} exists"
        );
    }
    let pods = pods_of(api, &fresh).await;
    assert!(
        pods.is_empty(),
        "{path}: a pod exists after a refusal: {pods:?}"
    );
    e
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

// ═════════════════════════════ document order, in every order ═════════════════════════════
//
// Decision 42, v2.md §5: of several wrong entries the answer names the first in document order:
// a batch's `apps[i]` by `i`; inside an app the fields in the order of §7.1 (`pod_spec`,
// `scale`, `routes`, `volumes`, `labels`, `handlers`), list entries by their index in the request,
// map entries by key; three stages (the declaration's own rules, then the images, then the checks
// at commit), an error of an earlier stage wins. Each test below asks for two (or three) wrong
// entries in every possible order, so that the sorted (normalized) order and the request's order
// differ; the secret and image names are chosen so that sorting by name also gives the other
// answer. The negative control of each test is the set of paths it expects: the same entries in
// another order must change the reported index (asserted), and the valid twin is accepted.

/// The three handler events as the request lists them (the sorted order is the reverse) and
/// as the daemon sorts them.
const REV: [&str; 3] = ["machine.lost", "machine.joined", "app.updated"];
const SORTED: [&str; 3] = ["app.updated", "machine.joined", "machine.lost"];

/// The pairs of positions two wrong entries of a list of three can take.
const PAIRS: [(usize, usize); 3] = [(0, 1), (0, 2), (1, 2)];

/// The commit-time error of a missing secret at handler `k`'s `S` entry.
fn secret_at(k: usize) -> String {
    format!("handlers[{k}].pod_spec.env[\"S\"]")
}

/// EDGE-012 [B] (launch blocker), decision 42, v2.md §5: two missing secrets, in every order.
/// - `handlers`, in the request's two orders of events (`machine.lost` first, which sorts last,
///   and sorted), at every pair of positions, with the secret names in both alphabetical orders:
///   the earlier handler is named;
/// - map entries by key: `pod_spec.env` with `A_B` and `A1` missing names `A1` (bytes `1` < `_`),
///   and so does a handler's env; a lower handler index beats a lower key;
/// - a top-level `pod_spec.env` entry comes before every handler entry; with the top-level one
///   present, the handler is named;
/// - a batch of apps that are wrong in the same way names the first app of the request, whatever
///   the ids sort to (`zzz`, `mmm`, `aaa`), alone or after right ones.
/// Every refusal is the same twice, names a path found in what was sent, and commits nothing.
/// Negative control: entries swapped change the reported index; once the secrets exist the same
/// requests are accepted.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge012_two_missing_secrets_name_the_earlier_entry_in_every_order() {
    let f = cluster(7).await;
    let api = f.api();
    let img = "fixture/ok:1";

    // handlers: every pair of positions, both event orders, both alphabetical orders.
    let mut seen = BTreeSet::new();
    for events in [REV, SORTED] {
        for (i, j) in PAIRS {
            for (first, second) in [("zz-secret", "aa-secret"), ("aa-secret", "zz-secret")] {
                let handlers = (0..3)
                    .map(|k| {
                        let s = match k {
                            _ if k == i => Some(first),
                            _ if k == j => Some(second),
                            _ => None,
                        };
                        named(events[k], img, s)
                    })
                    .collect();
                let path = secret_at(i);
                refused(&api, happ("aaa", handlers), 400, "invalid", &path).await;
                seen.insert(path);
            }
        }
    }
    assert_eq!(
        seen,
        BTreeSet::from([secret_at(0), secret_at(1)]),
        "negative control: the reported index follows the entries"
    );

    // Map entries by key, in an app's own pod_spec and in a handler's.
    let app = svc("aaa", 0.05, 32)
        .env_secret("A_B", "m-one")
        .env_secret("A1", "m-two")
        .env("PLAIN", "x")
        .build();
    refused(&api, app, 400, "invalid", "pod_spec.env[\"A1\"]").await;
    let app = svc("aaa", 0.05, 32)
        .env_secret("A1", "m-one")
        .env_secret("A_B", "m-two")
        .build();
    refused(&api, app, 400, "invalid", "pod_spec.env[\"A1\"]").await;
    let two_keys = |event: &str, keys: [&str; 2]| {
        let mut h = hd(event, img);
        for (n, k) in keys.iter().enumerate() {
            h["pod_spec"]["env"][*k] = json!({"secret": format!("m-{n}")});
        }
        h
    };
    refused(
        &api,
        happ(
            "aaa",
            vec![
                two_keys("machine.lost", ["Z", "Y"]),
                two_keys("machine.joined", ["B", "A"]),
            ],
        ),
        400,
        "invalid",
        "handlers[0].pod_spec.env[\"Y\"]",
    )
    .await;
    refused(
        &api,
        happ(
            "aaa",
            vec![
                hd("machine.lost", img),
                two_keys("machine.joined", ["B", "A"]),
            ],
        ),
        400,
        "invalid",
        "handlers[1].pod_spec.env[\"A\"]",
    )
    .await;

    // A top-level entry before every handler's; with the secret created, the handler's.
    let top = || {
        let mut a = svc("aaa", 0.05, 32).env_secret("Z", "m-top").build();
        a["handlers"] = json!([named("machine.lost", img, Some("m-h"))]);
        a
    };
    refused(&api, top(), 400, "invalid", "pod_spec.env[\"Z\"]").await;
    secret(&api, "m-top").await;
    refused(&api, top(), 400, "invalid", &secret_at(0)).await;

    // A batch: the first app of the request, whatever the ids sort to.
    let bad = |id: &str, s: &str| svc(id, 0.05, 32).env_secret("S", s).build();
    let ok = |id: &str| svc(id, 0.05, 32).build();
    let path = |i: usize| format!("apps[{i}].pod_spec.env[\"S\"]");
    refuse(
        &api,
        Req::Batch(vec![
            bad("zzz", "m-1"),
            bad("mmm", "m-2"),
            bad("aaa", "m-3"),
        ]),
        400,
        "invalid",
        &path(0),
    )
    .await;
    refuse(
        &api,
        Req::Batch(vec![
            bad("aaa", "m-1"),
            bad("mmm", "m-2"),
            bad("zzz", "m-3"),
        ]),
        400,
        "invalid",
        &path(0),
    )
    .await;
    refuse(
        &api,
        Req::Batch(vec![ok("zzz"), bad("mmm", "m-2"), bad("aaa", "m-3")]),
        400,
        "invalid",
        &path(1),
    )
    .await;
    refuse(
        &api,
        Req::Batch(vec![ok("zzz"), ok("mmm"), bad("aaa", "m-3")]),
        400,
        "invalid",
        &path(2),
    )
    .await;

    // The valid twin: with the secrets in place the same declarations deploy.
    for s in [
        "zz-secret",
        "aa-secret",
        "m-one",
        "m-two",
        "m-0",
        "m-1",
        "m-2",
        "m-3",
        "m-h",
    ] {
        secret(&api, s).await;
    }
    let handlers = (0..3)
        .map(|k| {
            let s = if k == 0 { "zz-secret" } else { "aa-secret" };
            named(REV[k], img, Some(s))
        })
        .collect();
    api.deploy(happ("aaa", handlers)).await.ok();
    api.deploy_batch(vec![
        bad("zzz", "m-1"),
        bad("mmm", "m-2"),
        bad("bbb", "m-3"),
    ])
    .await
    .ok();
    f.shutdown().await;
}

/// EDGE-013 [B] (launch blocker), decision 42, v2.md §5: routes owned by other apps, in every
/// order. Three entries drawn from owned domains (`a`, `m`, `z`, `q`) and free ones (`f`, `g`) in
/// every permutation: the first owned entry as listed is named; routes that differ only by path
/// (`m /free` before `m /b`, `a /` listed after `m /b`) likewise; a batch names the first app
/// that has an owned route whatever the ids sort to, and a route two apps of the same batch both
/// want is named in the later app. Negative control: the index follows the order (asserted over
/// all permutations: all three indices appear), and routes nobody owns are accepted.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge013_two_owned_routes_name_the_earlier_entry_in_every_order() {
    let f = Fleet::exact(0, vec![Spec::roomy()], 1).await;
    let api = f.api();
    for (id, domain) in [
        ("own-a", "a.example.com"),
        ("own-m", "m.example.com"),
        ("own-z", "z.example.com"),
    ] {
        api.deploy(svc(id, 0.05, 32).route(domain, "/")).await.ok();
    }
    api.deploy(
        svc("own-mb", 0.05, 32)
            .route("m.example.com", "/b")
            .route("q.example.com", "/"),
    )
    .await
    .ok();
    let domain = |x: &str| format!("{x}.example.com");
    let owned = ["a", "m", "z", "q"];
    let mut indices = BTreeSet::new();
    for set in [
        ["z", "a", "f"],
        ["a", "m", "f"],
        ["a", "z", "m"],
        ["q", "f", "z"],
        ["f", "g", "a"],
    ] {
        for perm in [
            [0, 1, 2],
            [0, 2, 1],
            [1, 0, 2],
            [1, 2, 0],
            [2, 0, 1],
            [2, 1, 0],
        ] {
            let order: Vec<String> = perm.iter().map(|k| domain(set[*k])).collect();
            let first = perm
                .iter()
                .position(|k| owned.contains(&set[*k]))
                .expect("an owned domain");
            let routes: Vec<(&str, &str)> = order.iter().map(|d| (d.as_str(), "/")).collect();
            let path = format!("routes[{first}]");
            refused(&api, routed(routes), 409, "conflict", &path).await;
            indices.insert(first);
        }
    }
    assert_eq!(
        indices,
        BTreeSet::from([0, 1, 2]),
        "negative control: the index follows the entries"
    );
    // The same domain with two paths: `m /b` is owned, `m /free` is not.
    refused(
        &api,
        routed(vec![("m.example.com", "/free"), ("m.example.com", "/b")]),
        409,
        "conflict",
        "routes[1]",
    )
    .await;
    refused(
        &api,
        routed(vec![("m.example.com", "/b"), ("a.example.com", "/")]),
        409,
        "conflict",
        "routes[0]",
    )
    .await;
    refused(
        &api,
        routed(vec![
            ("a.example.com", "/"),
            ("m.example.com", "/b"),
            ("z.example.com", "/"),
        ]),
        409,
        "conflict",
        "routes[0]",
    )
    .await;

    // A batch: the first app of the request with an owned route, whatever the ids sort to.
    let with = |id: &str, d: &str| svc(id, 0.05, 32).route(d, "/").build();
    let free = |id: &str| svc(id, 0.05, 32).build();
    let at = |i: usize| format!("apps[{i}].routes[0]");
    refuse(
        &api,
        Req::Batch(vec![
            with("zzz", "z.example.com"),
            with("mmm", "m.example.com"),
            with("aaa", "a.example.com"),
        ]),
        409,
        "conflict",
        &at(0),
    )
    .await;
    refuse(
        &api,
        Req::Batch(vec![
            with("aaa", "a.example.com"),
            with("mmm", "m.example.com"),
            with("zzz", "z.example.com"),
        ]),
        409,
        "conflict",
        &at(0),
    )
    .await;
    refuse(
        &api,
        Req::Batch(vec![
            free("zzz"),
            with("mmm", "m.example.com"),
            with("aaa", "a.example.com"),
        ]),
        409,
        "conflict",
        &at(1),
    )
    .await;
    refuse(
        &api,
        Req::Batch(vec![free("zzz"), free("mmm"), with("aaa", "a.example.com")]),
        409,
        "conflict",
        &at(2),
    )
    .await;
    // A route two apps of one batch both declare: the app listed later is the one refused.
    refuse(
        &api,
        Req::Batch(vec![
            with("zzz", "dup.example.com"),
            with("aaa", "dup.example.com"),
        ]),
        409,
        "conflict",
        &at(1),
    )
    .await;

    // The valid twin: routes nobody owns.
    api.deploy(routed(vec![
        ("f.example.com", "/"),
        ("g.example.com", "/"),
        ("h.example.com", "/"),
    ]))
    .await
    .ok();
    f.shutdown().await;
}

/// EDGE-203 [B] (launch blocker), decision 42, v2.md §5, §8: two images that cannot be resolved,
/// in every order. One lives on a registry that has no login at all (`priv-a`), the other on a
/// registry whose stored login is wrong (`priv-b`); they sort the other way round in some
/// orders. Handlers in both event orders, every pair of positions, both assignments of the
/// images: the earlier handler's image is named; a batch whose apps are wrong in the same way
/// names the first app of the request, whatever the ids sort to, and the second when only the
/// second and the third are wrong. Negative control: the reported index follows the entries, and
/// with both logins right the declarations are accepted.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge203_two_unresolvable_images_name_the_earlier_entry_in_every_order() {
    let f = Fleet::exact(3, vec![Spec::roomy()], 1).await;
    let api = f.api();
    f.c.world.require_login("priv-a.example.com", "u", "p");
    f.c.world.require_login("priv-b.example.com", "u", "p");
    api.put(
        "/v2/registries/priv-b.example.com",
        json!({"username": "u", "password": "wrong"}),
    )
    .await
    .ok();
    let (a, b) = ("priv-a.example.com/x/a:1", "priv-b.example.com/x/b:1");
    let ok = "fixture/ok:1";
    let image_at = |k: usize| format!("handlers[{k}].pod_spec.image");

    let mut seen = BTreeSet::new();
    for events in [REV, SORTED] {
        for (i, j) in PAIRS {
            for (first, second) in [(a, b), (b, a)] {
                let handlers = (0..3)
                    .map(|k| {
                        let image = match k {
                            _ if k == i => first,
                            _ if k == j => second,
                            _ => ok,
                        };
                        named(events[k], image, None)
                    })
                    .collect();
                let path = image_at(i);
                refused(&api, happ("aaa", handlers), 400, "invalid", &path).await;
                seen.insert(path);
            }
        }
    }
    assert_eq!(
        seen,
        BTreeSet::from([image_at(0), image_at(1)]),
        "negative control: the reported index follows the entries"
    );

    // A batch, the apps' ids sorting the other way round.
    let app = |id: &str, image: &str| svc(id, 0.05, 32).image(image).build();
    let path = |i: usize| format!("apps[{i}].pod_spec.image");
    refuse(
        &api,
        Req::Batch(vec![app("zzz", a), app("mmm", b), app("aaa", a)]),
        400,
        "invalid",
        &path(0),
    )
    .await;
    refuse(
        &api,
        Req::Batch(vec![app("zzz", b), app("mmm", a), app("aaa", b)]),
        400,
        "invalid",
        &path(0),
    )
    .await;
    refuse(
        &api,
        Req::Batch(vec![app("zzz", ok), app("mmm", b), app("aaa", a)]),
        400,
        "invalid",
        &path(1),
    )
    .await;
    // The same bad image in two apps: the first one in the request.
    refuse(
        &api,
        Req::Batch(vec![app("zzz", ok), app("mmm", a), app("aaa", a)]),
        400,
        "invalid",
        &path(1),
    )
    .await;

    // The valid twin: both registries have the right login.
    for host in ["priv-a.example.com", "priv-b.example.com"] {
        api.put(
            &format!("/v2/registries/{host}"),
            json!({"username": "u", "password": "p"}),
        )
        .await
        .ok();
    }
    api.deploy(happ(
        "aaa",
        vec![
            named(REV[0], a, None),
            named(REV[1], b, None),
            named(REV[2], ok, None),
        ],
    ))
    .await
    .ok();
    f.shutdown().await;
}

/// EDGE-306 [B], decision 42, v2.md §5, §7.1 `volumes`: the volume rules checked at commit, two
/// wrong entries in every order. The app `vz` has persistent volumes `/a` (name `da`) and `/b`
/// (name `db`) of 2 GiB. Map entries are by key (the path): shrinking both names `/a`, also when
/// the names are swapped between the paths; one shrink and one type change at `/a` and `/b` in
/// both ways; a shared volume without a handler at a key before and after a shrunk one (the
/// earlier key is named whichever check finds it); a new app with two shared volumes names the
/// first key. A batch of two redeployed apps names the first one in the request, in either order,
/// and the second when the first is unchanged. Negative control: a shrink at one key names that
/// key (the index follows the entry), and growing both volumes is accepted.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge306_two_wrong_volumes_name_the_earlier_key_in_every_order() {
    let f = Fleet::exact(4, vec![Spec::roomy()], 1).await;
    let api = f.api();
    let vol = |name: &str, kind: &str, gib: Option<u64>| json!({"name": name, "type": kind, "size": gib.map(|g| g * GIB)});
    let base = |id: &str| {
        let mut a = svc(id, 0.05, 32).build();
        a["volumes"] = json!({"/a": vol("da", "persistent", Some(2)),
                              "/b": vol("db", "persistent", Some(2))});
        a
    };
    let with_volumes = |id: &str, volumes: Value| {
        let mut a = svc(id, 0.05, 32).build();
        a["volumes"] = volumes;
        a
    };
    api.deploy(base("vz")).await.ok();
    api.deploy(base("vm")).await.ok();
    let size = |k: &str| format!("volumes[\"{k}\"].size");
    let kind = |k: &str| format!("volumes[\"{k}\"].type");

    // Both shrunk: the first key, also when the names are swapped between the paths.
    refused(
        &api,
        with_volumes(
            "vz",
            json!({"/a": vol("da", "persistent", Some(1)),
                   "/b": vol("db", "persistent", Some(1))}),
        ),
        400,
        "invalid",
        &size("/a"),
    )
    .await;
    refused(
        &api,
        with_volumes(
            "vz",
            json!({"/a": vol("db", "persistent", Some(1)),
                   "/b": vol("da", "persistent", Some(1))}),
        ),
        400,
        "invalid",
        &size("/a"),
    )
    .await;
    // One shrunk: the key follows the entry (negative control).
    refused(
        &api,
        with_volumes(
            "vz",
            json!({"/a": vol("da", "persistent", Some(2)),
                   "/b": vol("db", "persistent", Some(1))}),
        ),
        400,
        "invalid",
        &size("/b"),
    )
    .await;
    refused(
        &api,
        with_volumes(
            "vz",
            json!({"/a": vol("da", "persistent", Some(1)),
                   "/b": vol("db", "persistent", Some(2))}),
        ),
        400,
        "invalid",
        &size("/a"),
    )
    .await;
    // A type change and a shrink, both ways round.
    refused(
        &api,
        with_volumes(
            "vz",
            json!({"/a": vol("da", "persistent", Some(1)), "/b": vol("db", "ephemeral", None)}),
        ),
        400,
        "invalid",
        &size("/a"),
    )
    .await;
    refused(
        &api,
        with_volumes(
            "vz",
            json!({"/a": vol("da", "ephemeral", None), "/b": vol("db", "persistent", Some(1))}),
        ),
        400,
        "invalid",
        &kind("/a"),
    )
    .await;
    // A shared volume without a handler (checked apart from the shrink) at a key after / before.
    refused(
        &api,
        with_volumes(
            "vz",
            json!({"/a": vol("da", "persistent", Some(2)),
                   "/b": vol("db", "persistent", Some(1)),
                   "/c": vol("dc", "shared", None)}),
        ),
        400,
        "invalid",
        &size("/b"),
    )
    .await;
    refused(
        &api,
        with_volumes(
            "vz",
            json!({"/0": vol("d0", "shared", None),
                   "/a": vol("da", "persistent", Some(1)),
                   "/b": vol("db", "persistent", Some(2))}),
        ),
        400,
        "invalid",
        &kind("/0"),
    )
    .await;
    // Two shared volumes in a new app: the first key.
    refused(
        &api,
        with_volumes(
            "shr",
            json!({"/y": vol("dy", "shared", None), "/x": vol("dx", "shared", None)}),
        ),
        400,
        "invalid",
        &kind("/x"),
    )
    .await;

    // A batch of two redeployed apps, both with a shrunk volume.
    let shrunk = |id: &str| {
        with_volumes(
            id,
            json!({"/a": vol("da", "persistent", Some(1)),
                   "/b": vol("db", "persistent", Some(1))}),
        )
    };
    refuse(
        &api,
        Req::Batch(vec![shrunk("vz"), shrunk("vm")]),
        400,
        "invalid",
        &format!("apps[0].{}", size("/a")),
    )
    .await;
    refuse(
        &api,
        Req::Batch(vec![shrunk("vm"), shrunk("vz")]),
        400,
        "invalid",
        &format!("apps[0].{}", size("/a")),
    )
    .await;
    // The first one is unchanged (no checks run for it): the second one is named.
    refuse(
        &api,
        Req::Batch(vec![base("vz"), shrunk("vm")]),
        400,
        "invalid",
        &format!("apps[1].{}", size("/a")),
    )
    .await;

    // The valid twin: both volumes grown.
    api.deploy(with_volumes(
        "vz",
        json!({"/a": vol("da", "persistent", Some(3)),
               "/b": vol("db", "persistent", Some(3))}),
    ))
    .await
    .ok();
    f.shutdown().await;
}

/// RES-303 [B], EDGE-306, decision 42, v2.md §5, §7.1 `handlers[i]`: handlers that do not fit the
/// controllers (2 cores, 2 GiB). The check names the app's largest handler for the resource that
/// does not fit, the first the request lists among equal ones: three equal handlers name
/// `handlers[0]` in both event orders; two equal ones after a small one name `handlers[1]`; a
/// memory error in an earlier handler comes before a cpu error in a later one and the other way
/// round, and in one handler `cpu` comes before `memory` (§7.1 field order of the pod spec); a
/// batch in which every app is too big names the first app of the request whatever the ids sort
/// to. The case the document does not settle (two apps that fit alone and not together) is
/// printed. Negative control: the reported index follows the entry, and small handlers deploy.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn res303_handlers_that_do_not_fit_name_the_earliest_entry_in_every_order() {
    let f = cluster(0).await;
    let api = f.api();
    let img = "fixture/ok:1";
    let sized = |event: &str, cpu: f64, mem_mib: u64| {
        let mut h = hd(event, img);
        h["pod_spec"]["cpu"] = json!(cpu);
        h["pod_spec"]["memory"] = json!(mem_mib * MIB);
        h
    };
    let cpu = |k: usize| format!("handlers[{k}].pod_spec.cpu");
    let memory = |k: usize| format!("handlers[{k}].pod_spec.memory");
    for events in [REV, SORTED] {
        // Three equal ones: the first listed.
        refused(
            &api,
            happ("aaa", events.iter().map(|e| sized(*e, 2.5, 32)).collect()),
            400,
            "invalid",
            &cpu(0),
        )
        .await;
        refused(
            &api,
            happ(
                "aaa",
                events.iter().map(|e| sized(*e, 0.05, 3072)).collect(),
            ),
            400,
            "invalid",
            &memory(0),
        )
        .await;
        // A small one first: the first of the two equal ones.
        refused(
            &api,
            happ(
                "aaa",
                vec![
                    sized(events[0], 0.05, 32),
                    sized(events[1], 2.5, 32),
                    sized(events[2], 2.5, 32),
                ],
            ),
            400,
            "invalid",
            &cpu(1),
        )
        .await;
        // Memory earlier, cpu later; and the other way round.
        refused(
            &api,
            happ(
                "aaa",
                vec![
                    sized(events[0], 0.05, 3072),
                    sized(events[1], 2.5, 32),
                    sized(events[2], 0.05, 32),
                ],
            ),
            400,
            "invalid",
            &memory(0),
        )
        .await;
        refused(
            &api,
            happ(
                "aaa",
                vec![
                    sized(events[0], 2.5, 32),
                    sized(events[1], 0.05, 3072),
                    sized(events[2], 0.05, 32),
                ],
            ),
            400,
            "invalid",
            &cpu(0),
        )
        .await;
        // One handler too big in both: cpu before memory.
        refused(
            &api,
            happ(
                "aaa",
                vec![
                    sized(events[0], 0.05, 32),
                    sized(events[1], 2.5, 3072),
                    sized(events[2], 0.05, 32),
                ],
            ),
            400,
            "invalid",
            &cpu(1),
        )
        .await;
    }

    // A batch in which every app is too big on its own.
    let big = |id: &str| happ(id, vec![sized("machine.lost", 3.0, 32)]);
    let at = |i: usize| format!("apps[{i}].handlers[0].pod_spec.cpu");
    refuse(
        &api,
        Req::Batch(vec![big("zzz"), big("mmm"), big("aaa")]),
        400,
        "invalid",
        &at(0),
    )
    .await;
    refuse(
        &api,
        Req::Batch(vec![big("aaa"), big("mmm"), big("zzz")]),
        400,
        "invalid",
        &at(0),
    )
    .await;
    refuse(
        &api,
        Req::Batch(vec![
            happ("zzz", vec![sized("machine.lost", 0.05, 32)]),
            big("mmm"),
            big("aaa"),
        ]),
        400,
        "invalid",
        &at(1),
    )
    .await;

    // Not settled by the document: two apps that fit alone (1.5 cores each) and not together.
    let half = |id: &str| happ(id, vec![sized("machine.lost", 1.5, 32)]);
    let r = api.deploy_batch(vec![half("zzz"), half("aaa")]).await;
    eprintln!(
        "RES-303 two handlers of 1.5 cores in one batch on 2-core controllers: {}",
        r.summary()
    );
    assert!(
        r.status == 400 || r.is_success(),
        "an unexpected answer: {}",
        r.summary()
    );
    if r.is_success() {
        api.remove_app("zzz").await.ok();
        api.remove_app("aaa").await.ok();
    }

    // The valid twin.
    api.deploy(happ(
        "aaa",
        vec![sized(REV[0], 0.1, 64), sized(REV[1], 0.1, 64)],
    ))
    .await
    .ok();
    f.shutdown().await;
}

/// EDGE-012 [B] (the connection kind), decision 42, v2.md §5, §7.2: a connection whose `source`
/// and `target` are both apps that do not exist names `source` (the first field), whichever of
/// the two names sorts first; one that names an existing source and a missing target names
/// `target`; a missing source with an existing target names `source`. The same request twice
/// gives the same answer, the path names a field of the body, and nothing is committed. Negative
/// control: with both apps deployed the connection is accepted.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge012_a_connection_to_missing_apps_names_the_source_first() {
    let f = Fleet::exact(1, vec![Spec::roomy()], 1).await;
    let api = f.api();
    api.deploy(svc("real", 0.05, 32)).await.ok();
    let conn = |source: &str, target: &str| {
        json!({"source": source, "target": target, "protocol": "tcp", "bidirectional": false,
               "name": null})
    };
    let put = |c: &Value| {
        let id = format!(
            "{}->{}/tcp",
            c["source"].as_str().unwrap(),
            c["target"].as_str().unwrap()
        );
        (format!("/v2/connections/{}", enc(&id)), c.clone())
    };
    let cases = [
        (conn("zz-missing", "aa-missing"), "source"),
        (conn("aa-missing", "zz-missing"), "source"),
        (conn("real", "zz-missing"), "target"),
        (conn("zz-missing", "real"), "source"),
    ];
    let before = (
        api.revision().await,
        api.list_all("/v2/connections", &[]).await,
    );
    for (c, path) in &cases {
        let (url, body) = put(c);
        let r = api.put(&url, body.clone()).await;
        let e = r.expect_error(400, "invalid");
        assert_eq!(e.path.as_deref(), Some(*path), "{body}: {}", r.summary());
        assert!(
            e.message.starts_with(&format!("{path}: ")),
            "{}",
            r.summary()
        );
        assert!(
            locate(&body, path).is_some(),
            "{path} names nothing in {body}"
        );
        let again = api.put(&url, body.clone()).await;
        let e2 = again.expect_error(400, "invalid");
        assert_eq!((&e2.path, &e2.message), (&e.path, &e.message), "twice");
        assert_eq!(
            (
                api.revision().await,
                api.list_all("/v2/connections", &[]).await
            ),
            before,
            "{body}: something was committed"
        );
    }
    api.deploy(svc("other", 0.05, 32)).await.ok();
    let (url, body) = put(&conn("real", "other"));
    api.put(&url, body).await.ok();
    f.shutdown().await;
}

/// EDGE-012 [B], EDGE-013 [B], EDGE-203 [B], EDGE-306 [B], decision 42, v2.md §5: kinds mixed in
/// one app follow the order of §7.1's fields (`pod_spec`, `routes`, `volumes`, `handlers`; inside
/// a handler `cpu` before `env`) wherever the entries sit: a missing secret in `handlers[0]` and
/// an owned route in `routes[1]` name the route, and a missing secret in `pod_spec.env` with an
/// owned route in `routes[0]` names the secret; the route comes before a handler's secret and a
/// shrunk volume before it, a route before a volume, a handler that does not fit before a secret
/// in the same handler and after a secret in an earlier one.
///
/// The stage rule: a declaration error wins over an image error, which wins over a commit-time
/// error, wherever each sits (`handlers[2].timeout` over `handlers[0]`'s image, over `pod_spec`'s
/// secret and a route); in a batch an error of an earlier stage in a later app wins over an error
/// of a later stage in an earlier app. Negative control: with the earlier-stage error removed
/// the next stage's error is the one named, and with everything put right the app deploys.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge012_mixed_kinds_follow_the_field_order_and_the_stages_win_in_order() {
    let f = cluster(2).await;
    let api = f.api();
    f.c.world.require_login("priv-b.example.com", "u", "p");
    let img = "fixture/ok:1";
    let bad_img = "priv-b.example.com/x/b:1";
    api.deploy(svc("own-z", 0.05, 32).route("z.example.com", "/"))
        .await
        .ok();
    let mut mx = svc("mx", 0.05, 32).build();
    mx["volumes"] = json!({"/a": {"name": "da", "type": "persistent", "size": 2 * GIB}});
    api.deploy(mx).await.ok();
    // A mixed app: `aaa` with these routes and handlers.
    let app = |routes: Vec<(&str, &str)>, handlers: Vec<Value>| {
        let mut a = routed(routes);
        if !handlers.is_empty() {
            a["handlers"] = Value::Array(handlers);
        }
        a
    };
    // Three handlers, the one at `k` with a secret that does not exist.
    let secret_handler = |k: usize| -> Vec<Value> {
        (0..3)
            .map(|n| named(REV[n], img, if n == k { Some("m-none") } else { None }))
            .collect()
    };
    let owned = ("z.example.com", "/");
    let free = ("f.example.com", "/");

    // routes before handlers (both orders of the two entries), and the route's own index.
    refused(
        &api,
        app(vec![free, owned], secret_handler(0)),
        409,
        "conflict",
        "routes[1]",
    )
    .await;
    refused(
        &api,
        app(vec![owned, free], secret_handler(1)),
        409,
        "conflict",
        "routes[0]",
    )
    .await;
    refused(
        &api,
        app(vec![owned], secret_handler(2)),
        409,
        "conflict",
        "routes[0]",
    )
    .await;
    // pod_spec before routes.
    let mut a = app(vec![owned, free], Vec::new());
    a["pod_spec"]["env"] = json!({"A": {"secret": "m-none"}});
    refused(&api, a, 400, "invalid", "pod_spec.env[\"A\"]").await;
    // With the pod_spec fine, the route.
    let mut a = app(vec![free, owned], Vec::new());
    a["pod_spec"]["env"] = json!({"A": "plain"});
    refused(&api, a, 409, "conflict", "routes[1]").await;

    // volumes: after routes, before handlers.
    let shrunk = |mut a: Value| {
        a["volumes"] = json!({"/a": {"name": "da", "type": "persistent", "size": GIB}});
        a["id"] = json!("mx");
        a
    };
    refused(
        &api,
        shrunk(app(vec![free], secret_handler(0))),
        400,
        "invalid",
        "volumes[\"/a\"].size",
    )
    .await;
    refused(
        &api,
        shrunk(app(vec![owned], secret_handler(0))),
        409,
        "conflict",
        "routes[0]",
    )
    .await;
    let mut shared = app(vec![free], secret_handler(1));
    shared["volumes"] = json!({"/s": {"name": "ds", "type": "shared", "size": null}});
    refused(&api, shared, 400, "invalid", "volumes[\"/s\"].type").await;
    let mut shared = app(vec![owned], secret_handler(1));
    shared["volumes"] = json!({"/s": {"name": "ds", "type": "shared", "size": null}});
    refused(&api, shared, 409, "conflict", "routes[0]").await;

    // handlers: a handler that does not fit, with a secret in the same or another handler.
    let big_with_secret = |event: &str| {
        let mut h = named(event, img, Some("m-none"));
        h["pod_spec"]["cpu"] = json!(2.5);
        h
    };
    refused(
        &api,
        happ("aaa", vec![big_with_secret(REV[0]), hd(REV[1], img)]),
        400,
        "invalid",
        "handlers[0].pod_spec.cpu",
    )
    .await;
    let mut late_big = hd(REV[1], img);
    late_big["pod_spec"]["cpu"] = json!(2.5);
    refused(
        &api,
        happ("aaa", vec![named(REV[0], img, Some("m-none")), late_big]),
        400,
        "invalid",
        &secret_at(0),
    )
    .await;
    let mut early_big = hd(REV[0], img);
    early_big["pod_spec"]["cpu"] = json!(2.5);
    refused(
        &api,
        happ("aaa", vec![early_big, named(REV[1], img, Some("m-none"))]),
        400,
        "invalid",
        "handlers[0].pod_spec.cpu",
    )
    .await;

    // The stages: declaration, then image, then commit, wherever each sits.
    let stage = |decl: bool, image: bool| {
        let mut zero = hd(REV[2], img);
        zero["timeout"] = json!(0);
        let mut hs = vec![
            named(REV[0], if image { bad_img } else { img }, None),
            named(REV[1], img, Some("m-none")),
            if decl { zero } else { hd(REV[2], img) },
        ];
        hs.truncate(3);
        let mut a = routed(vec![owned]);
        a["pod_spec"]["env"] = json!({"A": {"secret": "m-none"}});
        a["handlers"] = Value::Array(hs);
        a
    };
    refused(
        &api,
        stage(true, true),
        400,
        "invalid",
        "handlers[2].timeout",
    )
    .await;
    refused(
        &api,
        stage(false, true),
        400,
        "invalid",
        "handlers[0].pod_spec.image",
    )
    .await;
    refused(
        &api,
        stage(false, false),
        400,
        "invalid",
        "pod_spec.env[\"A\"]",
    )
    .await;

    // Stages across a batch: an earlier stage in a later app wins.
    let secret_app = |id: &str| svc(id, 0.05, 32).env_secret("S", "m-none").build();
    let image_app = |id: &str| svc(id, 0.05, 32).image(bad_img).build();
    let decl_app = |id: &str| {
        let mut a = svc(id, 0.05, 32).build();
        a["pod_spec"]["port"] = json!(0);
        a
    };
    refuse(
        &api,
        Req::Batch(vec![secret_app("zzz"), image_app("mmm"), decl_app("aaa")]),
        400,
        "invalid",
        "apps[2].pod_spec.port",
    )
    .await;
    refuse(
        &api,
        Req::Batch(vec![secret_app("zzz"), image_app("mmm")]),
        400,
        "invalid",
        "apps[1].pod_spec.image",
    )
    .await;
    refuse(
        &api,
        Req::Batch(vec![image_app("zzz"), decl_app("mmm"), secret_app("aaa")]),
        400,
        "invalid",
        "apps[1].pod_spec.port",
    )
    .await;
    refuse(
        &api,
        Req::Batch(vec![secret_app("zzz"), secret_app("mmm")]),
        400,
        "invalid",
        "apps[0].pod_spec.env[\"S\"]",
    )
    .await;

    // The valid twin of the mixed app: everything that was wrong is put right.
    secret(&api, "m-none").await;
    api.put(
        "/v2/registries/priv-b.example.com",
        json!({"username": "u", "password": "p"}),
    )
    .await
    .ok();
    let mut fine = app(vec![free], Vec::new());
    fine["handlers"] = Value::Array(vec![named(REV[0], bad_img, Some("m-none"))]);
    api.deploy(fine).await.ok();
    f.shutdown().await;
}
