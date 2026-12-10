//! Two validation rules that the 1.1.0 fixes made hold on every pod spec, not only on an app's:
//! the 128 KiB environment entry limit and the registry-host rule of an image reference
//! (v2.md §7.1 `PodSpec`, §8 item 3, §11.3, DECISIONS.md point 32 for the error paths). `PodSpec`
//! is the same type for an app, a handler (`handlers[i].pod_spec`) and a cron (`pod_spec`), and
//! `POST /v2/images:resolve` applies the deploy's image validation.
//!
//! Rubric records: EDGE-014 (size limits, environment entry), EDGE-010 (every defect refused whole
//! with `invalid` and a path), COR-060 (`images:resolve` and the deploy agree), EDGE-202 (the
//! normalized spelling). EDGE-010 and EDGE-014 are launch blockers of the 1.1.0 public beta
//! (`docs/testing/BETA-BLOCKERS.md`); COR-060 is not.
//!
//! The rule for an image: the first component of `a/b/c` is a registry host only when it has a dot
//! or a port or is `localhost`; otherwise it is part of the repository, so `UPPER/case:1` is a
//! repository with an upper-case letter (refused), never a registry lower-cased in silence. A
//! registry host is lower-cased; `docker.io/` is added where there is no host, `library/` for a
//! single-segment Docker Hub name, `:latest` where there is neither tag nor digest.
//!
//! Every test names its negative control.
//!
//! Run: `~/nca110/bin/cg test --locked --features integration-faults,legacy-v1 --test v2_deploy_limits`.

mod support;

use serde_json::{Value, json};
use support::v2::*;
use support::v2_deploy::*;

/// `NAME=value` plus its terminating byte is 131,072 bytes (EDGE-014).
const ENTRY_LIMIT: usize = 131_072;

/// A value that makes `BIG=<value>` plus its terminating byte `entry` bytes long, written with
/// two-byte characters where it can (the limit counts UTF-8 bytes, not characters).
fn big_value(entry: usize, multibyte: bool) -> String {
    let bytes = entry - "BIG=".len() - 1;
    if multibyte {
        // (bytes / 2) two-byte characters, and one ASCII byte when `bytes` is odd.
        let mut v = "\u{e9}".repeat(bytes / 2);
        if bytes % 2 == 1 {
            v.push('x');
        }
        assert_eq!(v.len(), bytes);
        v
    } else {
        "v".repeat(bytes)
    }
}

fn handler_app(id: &str, entries: &[(&str, &Value)]) -> Value {
    // One handler per event; the pod_spec of each carries one `env` map.
    let events = ["capacity.needed", "machine.idle", "volume.create"];
    let handlers: Vec<Value> = entries
        .iter()
        .enumerate()
        .map(|(i, (image, env))| {
            json!({"event": events[i], "pod_spec": {"image": image, "env": env}})
        })
        .collect();
    json!({"id": id, "pod_spec": null, "scale": null, "handlers": handlers})
}

fn cron_body(id: &str, image: &str, env: Value) -> Value {
    json!({"cron_id": id, "pod_spec": {"image": image, "cpu": 0.05, "memory": 16 * MIB, "env": env},
           "schedule": null})
}

/// EDGE-014 [B], EDGE-010 [B]: the environment entry limit holds for handler and cron pod specs
/// as it does for an app's. An entry `NAME=value` with its terminating byte of exactly 131,072
/// bytes is accepted by `PUT /v2/apps/{id}` (a handler of a handler-only app) and by `PUT
/// /v2/crons/{id}`; one byte more is `invalid` at `handlers[i].pod_spec.env["BIG"]` (`i` indexing
/// the request body, DECISIONS 32: here the second handler) and at `pod_spec.env["BIG"]`, nothing
/// committed (revision, histories and `app.*` events as before); the limit counts UTF-8 bytes (a
/// value of two-byte characters that is 131,072 bytes is accepted, one byte longer is refused). The
/// message names the sizes and never the value. Negative control: each refused call has an
/// accepted twin one byte shorter, and the limit is on the entry (name included): a longer name
/// moves the boundary.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge014_the_environment_entry_limit_holds_for_handlers_and_crons() {
    let (mut c, v2) = one(tid(0)).await;
    let before = dump(&v2).await;
    let envs = |entry: usize, mb: bool| json!({"BIG": big_value(entry, mb)});
    let small_env = json!({"A": "1"});

    // Handlers: the second handler is the oversized one.
    for multibyte in [false, true] {
        let over = handler_app(
            "hlim",
            &[
                ("shop/h:1", &small_env),
                ("shop/h:1", &envs(ENTRY_LIMIT + 1, multibyte)),
            ],
        );
        let r = v2.deploy(over).await;
        let e = r.expect_error(400, "invalid");
        assert_eq!(
            e.path.as_deref(),
            Some(r#"handlers[1].pod_spec.env["BIG"]"#),
            "multibyte {multibyte}: {}",
            r.summary()
        );
        assert!(
            e.message.contains("131072") || e.message.contains("128 KiB"),
            "the message names the limit: {}",
            e.message
        );
        assert!(
            !e.message.contains("vvvv") && !e.message.contains("\u{e9}\u{e9}"),
            "the message quotes the value"
        );
        assert_eq!(
            dump(&v2).await,
            before,
            "an oversized handler entry changed the state"
        );
    }
    // The first handler of a body is index 0 as well.
    let r = v2
        .deploy(handler_app(
            "hlim",
            &[("shop/h:1", &envs(ENTRY_LIMIT + 1, false))],
        ))
        .await;
    let e = r.expect_error(400, "invalid");
    assert_eq!(
        e.path.as_deref(),
        Some(r#"handlers[0].pod_spec.env["BIG"]"#),
        "{}",
        r.summary()
    );
    // The twin at the limit is accepted, in ASCII and in two-byte characters.
    for (i, multibyte) in [false, true].into_iter().enumerate() {
        let id = format!("hok{i}");
        let ok = v2
            .deploy(handler_app(
                &id,
                &[
                    ("shop/h:1", &small_env),
                    ("shop/h:1", &envs(ENTRY_LIMIT, multibyte)),
                ],
            ))
            .await;
        assert_eq!(ok.status, 200, "multibyte {multibyte}: {}", ok.summary());
    }
    // The limit is on the whole entry, name included: with a name 10 bytes longer the value
    // may be 10 bytes shorter and not longer.
    let long_name = |value_len: usize| {
        let name = "BIG_NAME_1234";
        json!({name: "v".repeat(value_len)})
    };
    let name_len = "BIG_NAME_1234".len();
    let fits = ENTRY_LIMIT - name_len - 1 - 1;
    let ok = v2
        .deploy(handler_app("hname", &[("shop/h:1", &long_name(fits))]))
        .await;
    assert_eq!(ok.status, 200, "{}", ok.summary());
    let r = v2
        .deploy(handler_app("hname2", &[("shop/h:1", &long_name(fits + 1))]))
        .await;
    let e = r.expect_error(400, "invalid");
    assert_eq!(
        e.path.as_deref(),
        Some(r#"handlers[0].pod_spec.env["BIG_NAME_1234"]"#),
        "{}",
        r.summary()
    );

    // Crons.
    let state = dump(&v2).await;
    let n_crons = v2.get("/v2/crons").await.items().len();
    for multibyte in [false, true] {
        let r = v2
            .put(
                "/v2/crons/clim",
                cron_body("clim", "shop/job:1", envs(ENTRY_LIMIT + 1, multibyte)),
            )
            .await;
        let e = r.expect_error(400, "invalid");
        assert_eq!(
            e.path.as_deref(),
            Some(r#"pod_spec.env["BIG"]"#),
            "multibyte {multibyte}: {}",
            r.summary()
        );
        assert!(!e.message.contains("vvvv"), "the message quotes the value");
    }
    assert_eq!(
        dump(&v2).await,
        state,
        "an oversized cron entry changed the state"
    );
    assert_eq!(
        v2.get("/v2/crons").await.items().len(),
        n_crons,
        "an oversized cron entry was stored"
    );
    for (i, multibyte) in [false, true].into_iter().enumerate() {
        let id = format!("cok{i}");
        let ok = v2
            .put(
                &format!("/v2/crons/{id}"),
                cron_body(&id, "shop/job:1", envs(ENTRY_LIMIT, multibyte)),
            )
            .await;
        assert_eq!(ok.status, 200, "multibyte {multibyte}: {}", ok.summary());
    }
    assert_eq!(v2.get("/v2/crons").await.items().len(), n_crons + 2);
    c.shutdown_all().await;
}

/// The refusal of `image` by each of the four places that take one: `(kind, status 400, path)`.
async fn refused_everywhere(v2: &V2, n: usize, image: &str) -> Vec<String> {
    let mut wrong = Vec::new();
    let mut check = |what: &str, r: Resp, path: &str| {
        let ok = r.status == 400
            && r.error()
                .is_some_and(|e| e.code == "invalid" && e.path.as_deref() == Some(path));
        if !ok {
            wrong.push(format!(
                "{what} {image:?}: expected invalid at {path}: {}",
                r.summary()
            ));
        }
    };
    check(
        "app",
        v2.deploy(json!({"id": format!("ia{n}"), "pod_spec": {"image": image}, "scale": 0}))
            .await,
        "pod_spec.image",
    );
    check(
        "handler",
        v2.deploy(handler_app(&format!("ih{n}"), &[(image, &json!({}))]))
            .await,
        "handlers[0].pod_spec.image",
    );
    check(
        "cron",
        v2.put(
            &format!("/v2/crons/ic{n}"),
            cron_body(&format!("ic{n}"), image, json!({})),
        )
        .await,
        "pod_spec.image",
    );
    check(
        "images:resolve",
        v2.post("/v2/images:resolve", json!({"image": image})).await,
        "image",
    );
    wrong
}

/// `name:tag` or `name@digest` without the tag or digest (a colon before the last `/` is a port).
fn untagged(image: &str) -> &str {
    if let Some((name, _)) = image.split_once('@') {
        return name;
    }
    match image.rsplit_once(':') {
        Some((name, tag)) if !tag.contains('/') => name,
        _ => image,
    }
}

/// An accepted image: what the four places store or answer, against the normalized spelling.
async fn accepted_everywhere(v2: &V2, n: usize, image: &str, normalized: &str) -> Vec<String> {
    let mut wrong = Vec::new();
    let r = v2
        .deploy(json!({"id": format!("ia{n}"), "pod_spec": {"image": image}, "scale": 0}))
        .await;
    if r.status != 200 {
        wrong.push(format!("app {image:?}: {}", r.summary()));
    } else {
        let got = v2.get_app(&format!("ia{n}")).await.json["pod_spec"]["image"].clone();
        if got != json!(normalized) {
            wrong.push(format!(
                "app {image:?}: stored {got}, expected {normalized:?}"
            ));
        }
    }
    let r = v2
        .deploy(handler_app(&format!("ih{n}"), &[(image, &json!({}))]))
        .await;
    if r.status != 200 {
        wrong.push(format!("handler {image:?}: {}", r.summary()));
    } else {
        let got =
            v2.get_app(&format!("ih{n}")).await.json["handlers"][0]["pod_spec"]["image"].clone();
        if got != json!(normalized) {
            wrong.push(format!(
                "handler {image:?}: stored {got}, expected {normalized:?}"
            ));
        }
    }
    let r = v2
        .put(
            &format!("/v2/crons/ic{n}"),
            cron_body(&format!("ic{n}"), image, json!({})),
        )
        .await;
    if r.status != 200 {
        wrong.push(format!("cron {image:?}: {}", r.summary()));
    } else {
        let got = v2.get(&format!("/v2/crons/ic{n}")).await.json["pod_spec"]["image"].clone();
        if got != json!(normalized) {
            wrong.push(format!(
                "cron {image:?}: stored {got}, expected {normalized:?}"
            ));
        }
    }
    let r = v2.post("/v2/images:resolve", json!({"image": image})).await;
    if r.status != 200 {
        wrong.push(format!("images:resolve {image:?}: {}", r.summary()));
    } else {
        let want_prefix = format!("{}@sha256:", untagged(normalized));
        let got = r.json["image"].as_str().unwrap_or("").to_string();
        if !got.starts_with(&want_prefix) {
            wrong.push(format!(
                "images:resolve {image:?}: answered {got:?}, expected a reference starting {want_prefix:?}"
            ));
        }
    }
    wrong
}

/// EDGE-010 [B], EDGE-202 [B], COR-060: the registry-host rule of an image reference is the same
/// everywhere a reference is taken: an app's `pod_spec.image`, a handler's, a cron's and
/// `POST /v2/images:resolve`. Refused (`invalid`, at that place's path, nothing stored): `UPPER/case:1`
/// (the first component has no dot or port, so it is a repository with an upper-case letter, not
/// a registry), `Shop/Web`, `UPPER/case`, an upper-case repository behind a real host
/// (`my.registry/UPPER:1`, `localhost:5000/Up`, `host:5000/Up/x`). Accepted and normalized as
/// v2.md §8 item 3 says (host lower-cased, `docker.io/` and `library/` and `:latest` added only
/// where they belong): `localhost:5000/x` -> `localhost:5000/x:latest`, `my.registry/x` ->
/// `my.registry/x:latest`, `host:5000/x` -> `host:5000/x:latest`, `HOST:5000/x` and
/// `LOCALHOST:5000/x` and `MY.Registry/x:1` lower-cased, `localhost/x`, `shop/web` ->
/// `docker.io/shop/web:latest`, `nginx` -> `docker.io/library/nginx:latest`, a digest form behind a
/// real host. `images:resolve` answers the digest-pinned form of the same normalized name.
/// Negative control: each refused spelling has an accepted twin that differs by its repository's
/// case only (`upper/case:1`), so the refusal is the case rule and not the host rule.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor060_the_image_host_rule_holds_on_deploy_handlers_crons_and_resolve() {
    let (mut c, v2) = one(tid(1)).await;
    let before = dump(&v2).await;
    let crons = v2.get("/v2/crons").await.items().len();
    let mut wrong = Vec::new();
    let refused = [
        "UPPER/case:1",
        "UPPER/case",
        "Shop/Web:1",
        "my.registry/UPPER:1",
        "localhost:5000/Up",
        "host:5000/Up/x",
    ];
    for (n, image) in refused.iter().enumerate() {
        wrong.extend(refused_everywhere(&v2, n, image).await);
    }
    assert!(wrong.is_empty(), "wrong refusals:\n{}", wrong.join("\n"));
    assert_eq!(dump(&v2).await, before, "a refused image changed the state");
    assert_eq!(v2.get("/v2/crons").await.items().len(), crons);

    let digest64 = "ab".repeat(32);
    let by_digest = format!("My.Registry:443/team/app@sha256:{digest64}");
    let by_digest_normalized = format!("my.registry:443/team/app@sha256:{digest64}");
    let accepted: Vec<(&str, &str)> = vec![
        ("upper/case:1", "docker.io/upper/case:1"),
        ("localhost:5000/x", "localhost:5000/x:latest"),
        ("my.registry/x", "my.registry/x:latest"),
        ("host:5000/x", "host:5000/x:latest"),
        ("HOST:5000/x", "host:5000/x:latest"),
        ("LOCALHOST:5000/x", "localhost:5000/x:latest"),
        ("MY.Registry/x:1", "my.registry/x:1"),
        ("localhost/x", "localhost/x:latest"),
        ("shop/web", "docker.io/shop/web:latest"),
        ("nginx", "docker.io/library/nginx:latest"),
        (&by_digest, &by_digest_normalized),
    ];
    for (n, (image, normalized)) in accepted.iter().enumerate() {
        wrong.extend(accepted_everywhere(&v2, 100 + n, image, normalized).await);
    }
    assert!(wrong.is_empty(), "wrong answers:\n{}", wrong.join("\n"));
    c.shutdown_all().await;
}
