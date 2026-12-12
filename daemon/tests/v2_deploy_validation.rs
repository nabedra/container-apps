//! App deploys, part 1: what the daemon refuses and what it calls "the same declaration".
//! `PUT /v2/apps/{id}` and `POST /v2/apps:deploy` through the public `/v2` API on in-process
//! clusters (docs/api/v2.md §5, §7.1, §8, §10; plans/1.1.0/cluster/deployments.md).
//!
//! Rubric records covered (the 1.1.0 ids; the reworded older ones in brackets):
//! EDGE-010 (invalid declarations, nothing committed), EDGE-011 (names), EDGE-012 (dangling
//! secret), EDGE-013 (conflicting declarations), EDGE-014 (size limits), EDGE-015 (empty equals
//! omitted), EDGE-202 (normalization decides what identical means), EDGE-203 (a deploy that
//! cannot be admitted commits nothing), COR-023 (declaration JSON round trip), IDM-201 (an
//! identical deploy is a no-op), COR-208 / COR-203 (what a change does).
//!
//! Negative controls, in the cheapest honest form: every refusal test deploys the valid twin
//! of what it refused (the same call without the defect commits), and every "unchanged" test
//! ends with a deploy that differs by one meaningful value and must be `updated` and move the
//! revision, so the assertions on the revision, the generation and the container counter can
//! be seen to fail. The key-order variants of EDGE-202 cannot be produced by this client
//! (`serde_json::Value` keeps keys sorted); the daemon parses JSON objects, so order cannot
//! reach it.
//!
//! Run: `~/nca110/bin/cg test --locked --features integration-faults,legacy-v1 --test v2_deploy_validation`.

mod support;

use serde_json::{Value, json};
use support::v2::*;
use support::v2_deploy::*;

/// Waits until each of `ids` reports `state: "ready"`, then for the pod, app and route events
/// that follow to be committed (the deploy's own readiness events, which a baseline taken as soon
/// as the containers exist would count as changes made by what the test does next).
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

// ───────────────────────────── the table of invalid declarations ─────────────────────────────

struct Case {
    label: String,
    /// The `{id}` of the URL; default: the `id` of the body.
    url_id: Option<String>,
    body: Value,
    path: String,
}

fn base() -> Value {
    small("x").scale(0).build()
}

fn case(label: &str, path: &str, f: impl FnOnce(&mut Value)) -> Case {
    let mut body = base();
    f(&mut body);
    Case {
        label: label.to_string(),
        url_id: None,
        body,
        path: path.to_string(),
    }
}

fn case_at(label: &str, url_id: &str, path: &str, f: impl FnOnce(&mut Value)) -> Case {
    let mut c = case(label, path, f);
    c.url_id = Some(url_id.to_string());
    c
}

fn handler() -> Value {
    json!({"event": "capacity.needed", "pod_spec": {"image": "shop/h:1"}})
}

macro_rules! row {
    ($rows:ident, $label:expr, $path:expr, |$v:ident| $body:expr) => {
        $rows.push(case($label, $path, |$v: &mut Value| {
            $body;
        }))
    };
}

/// One refusal per rule family of v2.md §7.1, with the path the document names.
fn invalid_declarations() -> Vec<Case> {
    let mut rows: Vec<Case> = Vec::new();

    // id (§1 IDs, §7.1 `id`)
    row!(rows, "id uppercase", "id", |v| v["id"] = json!("Web"));
    row!(rows, "id of 64 characters", "id", |v| v["id"] =
        json!("a".repeat(64)));
    row!(rows, "id leading dash", "id", |v| v["id"] = json!("-a"));
    row!(rows, "id trailing dash", "id", |v| v["id"] = json!("a-"));
    row!(rows, "id underscore", "id", |v| v["id"] = json!("a_b"));
    row!(rows, "id dot", "id", |v| v["id"] = json!("a.b"));
    row!(rows, "id space", "id", |v| v["id"] = json!("a b"));
    row!(rows, "id non-ascii letter", "id", |v| v["id"] =
        json!("caf\u{e9}"));
    rows.push(case_at("id differs from the path", "x", "id", |v| {
        v["id"] = json!("y")
    }));
    rows.push(case_at("id missing", "x", "id", |v| {
        v.as_object_mut().unwrap().remove("id");
    }));
    rows.push(case_at("id not a string", "x", "id", |v| {
        v["id"] = json!(5)
    }));

    // pod_spec
    row!(
        rows,
        "pod_spec null and no handlers",
        "pod_spec",
        |v| v["pod_spec"] = Value::Null
    );
    row!(
        rows,
        "pod_spec not an object",
        "pod_spec",
        |v| v["pod_spec"] = json!("x")
    );
    row!(
        rows,
        "pod_spec without image",
        "pod_spec.image",
        |v| v["pod_spec"] = json!({"cpu": 0.05})
    );
    row!(
        rows,
        "image with an uppercase repository",
        "pod_spec.image",
        |v| v["pod_spec"]["image"] = json!("Shop/Web:1")
    );
    row!(
        rows,
        "image with a bad digest",
        "pod_spec.image",
        |v| v["pod_spec"]["image"] = json!("shop/web@sha256:abc")
    );
    row!(
        rows,
        "empty image",
        "pod_spec.image",
        |v| v["pod_spec"]["image"] = json!("")
    );
    row!(
        rows,
        "image with a space",
        "pod_spec.image",
        |v| v["pod_spec"]["image"] = json!("shop/web :1")
    );
    row!(rows, "port 0", "pod_spec.port", |v| v["pod_spec"]["port"] =
        json!(0));
    row!(
        rows,
        "port 65536",
        "pod_spec.port",
        |v| v["pod_spec"]["port"] = json!(65536)
    );
    row!(rows, "port as a string", "pod_spec.port", |v| v["pod_spec"]
        ["port"] =
        json!("80"));
    row!(rows, "negative port", "pod_spec.port", |v| v["pod_spec"]
        ["port"] =
        json!(-1));
    row!(rows, "cpu 0", "pod_spec.cpu", |v| v["pod_spec"]["cpu"] =
        json!(0));
    row!(
        rows,
        "negative cpu",
        "pod_spec.cpu",
        |v| v["pod_spec"]["cpu"] = json!(-1)
    );
    row!(rows, "cpu not a multiple of 0.001", "pod_spec.cpu", |v| v
        ["pod_spec"]["cpu"] =
        json!(0.0005));
    row!(rows, "cpu as a string", "pod_spec.cpu", |v| v["pod_spec"]
        ["cpu"] =
        json!("0.5"));
    row!(rows, "memory 1 MiB", "pod_spec.memory", |v| v["pod_spec"]
        ["memory"] =
        json!(MIB));
    row!(
        rows,
        "memory one byte under 6 MiB",
        "pod_spec.memory",
        |v| v["pod_spec"]["memory"] = json!(6 * MIB - 1)
    );
    row!(rows, "memory 8GB2", "pod_spec.memory", |v| v["pod_spec"]
        ["memory"] =
        json!("8GB2"));
    row!(rows, "memory -1Mi", "pod_spec.memory", |v| v["pod_spec"]
        ["memory"] =
        json!("-1Mi"));
    row!(
        rows,
        "negative memory",
        "pod_spec.memory",
        |v| v["pod_spec"]["memory"] = json!(-5)
    );
    row!(
        rows,
        "max_cpu below cpu",
        "pod_spec.max_cpu",
        |v| v["pod_spec"]["max_cpu"] = json!(0.01)
    );
    row!(
        rows,
        "max_memory below memory",
        "pod_spec.max_memory",
        |v| v["pod_spec"]["max_memory"] = json!(MIB)
    );
    row!(
        rows,
        "env name starting with a digit",
        r#"pod_spec.env["1BAD"]"#,
        |v| v["pod_spec"]["env"] = json!({"1BAD": "x"})
    );
    row!(
        rows,
        "env name with a dash",
        r#"pod_spec.env["A-B"]"#,
        |v| v["pod_spec"]["env"] = json!({"A-B": "x"})
    );
    row!(
        rows,
        "env PORT is reserved",
        r#"pod_spec.env["PORT"]"#,
        |v| v["pod_spec"]["env"] = json!({"PORT": "1"})
    );
    row!(
        rows,
        "env METRICS_PORT is reserved",
        r#"pod_spec.env["METRICS_PORT"]"#,
        |v| v["pod_spec"]["env"] = json!({"METRICS_PORT": "1"})
    );
    row!(
        rows,
        "env NCA_ prefix is reserved",
        r#"pod_spec.env["NCA_X"]"#,
        |v| v["pod_spec"]["env"] = json!({"NCA_X": "1"})
    );
    row!(rows, "env value with NUL", r#"pod_spec.env["K"]"#, |v| v
        ["pod_spec"]["env"] =
        json!({"K": "a\u{0}b"}));
    row!(rows, "env value a number", r#"pod_spec.env["K"]"#, |v| v
        ["pod_spec"]["env"] =
        json!({"K": 5}));
    row!(
        rows,
        "env secret with a bad name",
        r#"pod_spec.env["K"].secret"#,
        |v| v["pod_spec"]["env"] = json!({"K": {"secret": "Bad_Name"}})
    );
    row!(rows, "command empty", "pod_spec.command", |v| v["pod_spec"]
        ["command"] =
        json!([]));
    row!(
        rows,
        "command with NUL",
        "pod_spec.command[0]",
        |v| v["pod_spec"]["command"] = json!(["a\u{0}b"])
    );
    row!(
        rows,
        "command not a list",
        "pod_spec.command",
        |v| v["pod_spec"]["command"] = json!("sh")
    );
    row!(
        rows,
        "health without a slash",
        "pod_spec.health",
        |v| v["pod_spec"]["health"] = json!("healthz")
    );
    row!(
        rows,
        "health with a query",
        "pod_spec.health",
        |v| v["pod_spec"]["health"] = json!("/h?x=1")
    );
    row!(
        rows,
        "health with a fragment",
        "pod_spec.health",
        |v| v["pod_spec"]["health"] = json!("/h#f")
    );
    row!(rows, "health of 1025 characters", "pod_spec.health", |v| {
        v["pod_spec"]["health"] = json!(format!("/{}", "h".repeat(1024)))
    });
    row!(
        rows,
        "metrics_port equals port",
        "pod_spec.metrics_port",
        |v| v["pod_spec"]["metrics_port"] = json!(8080)
    );
    row!(
        rows,
        "metrics_port 0",
        "pod_spec.metrics_port",
        |v| v["pod_spec"]["metrics_port"] = json!(0)
    );

    // scale
    row!(rows, "scale -1", "scale", |v| v["scale"] = json!(-1));
    row!(rows, "scale 1.5", "scale", |v| v["scale"] = json!(1.5));
    row!(rows, "scale as a string", "scale", |v| v["scale"] =
        json!("3"));
    row!(
        rows,
        "scale true (booleans are not numbers)",
        "scale",
        |v| v["scale"] = json!(true)
    );
    row!(
        rows,
        "scale null with a pod_spec",
        "scale",
        |v| v["scale"] = Value::Null
    );
    row!(
        rows,
        "autoscale min above max",
        "scale.min",
        |v| v["scale"] = json!({"min": 3, "max": 2})
    );
    row!(rows, "autoscale max 0", "scale.max", |v| v["scale"] =
        json!({"min": 0, "max": 0}));
    row!(
        rows,
        "autoscale rules empty",
        "scale.rules",
        |v| v["scale"] = json!({"max": 3, "rules": []})
    );
    row!(
        rows,
        "two cpu rules",
        "scale.rules[1].type",
        |v| v["scale"] = json!({"max": 3, "rules": [{"type": "cpu", "target": 50},
                                    {"type": "cpu", "target": 60}]})
    );
    row!(
        rows,
        "cpu target 0",
        "scale.rules[0].target",
        |v| v["scale"] = json!({"max": 3, "rules": [{"type": "cpu", "target": 0}]})
    );
    row!(
        rows,
        "cpu target 101",
        "scale.rules[0].target",
        |v| v["scale"] = json!({"max": 3, "rules": [{"type": "cpu", "target": 101}]})
    );
    row!(
        rows,
        "memory rule with a name",
        "scale.rules[0].name",
        |v| v["scale"] =
            json!({"max": 3, "rules": [{"type": "memory", "target": 50, "name": "x"}]})
    );
    row!(
        rows,
        "custom rule without a name",
        "scale.rules[0].name",
        |v| v["scale"] =
            json!({"max": 3, "rules": [{"type": "custom", "target": 5, "source": "external"}]})
    );
    row!(
        rows,
        "custom rule with a bad name",
        "scale.rules[0].name",
        |v| v["scale"] = json!({"max": 3, "rules": [{"type": "custom", "name": "1x", "target": 5,
                                    "source": "external"}]})
    );
    row!(rows, "custom rule target 0", "scale.rules[0].target", |v| {
        v["scale"] = json!({"max": 3, "rules": [{"type": "custom", "name": "q", "target": 0,
                                    "source": "external"}]})
    });
    row!(rows, "custom names repeated", "scale.rules[1].name", |v| {
        v["scale"] = json!({"max": 3, "rules": [
            {"type": "custom", "name": "q", "target": 5, "source": "external"},
            {"type": "custom", "name": "q", "target": 6, "source": "external"}]})
    });
    row!(
        rows,
        "source app without metrics_port",
        "scale.rules[0].source",
        |v| v["scale"] = json!({"max": 3, "rules": [{"type": "custom", "name": "q", "target": 5}]})
    );
    row!(rows, "custom max_age 0", "scale.rules[0].max_age", |v| v
        ["scale"] = json!({"max": 3, "rules": [{"type": "custom", "name": "q", "target": 5,
                                    "source": "external", "max_age": 0}]}));
    row!(
        rows,
        "min 0 with only a cpu rule",
        "scale.min",
        |v| v["scale"] = json!({"min": 0, "max": 3})
    );
    row!(
        rows,
        "scale_up_cooldown 0",
        "scale.scale_up_cooldown",
        |v| v["scale"] = json!({"max": 3, "scale_up_cooldown": 0})
    );
    row!(
        rows,
        "scale_down_cooldown 5q",
        "scale.scale_down_cooldown",
        |v| v["scale"] = json!({"max": 3, "scale_down_cooldown": "5q"})
    );
    row!(
        rows,
        "unknown rule type",
        "scale.rules[0].type",
        |v| v["scale"] = json!({"max": 3, "rules": [{"type": "bogus", "target": 5}]})
    );
    row!(
        rows,
        "unknown autoscale field",
        "scale.bogus",
        |v| v["scale"] = json!({"max": 3, "bogus": 1})
    );

    // routes
    let route = |v: &mut Value, r: Value| v["routes"] = json!([r]);
    rows.push(case("route domain uppercase", "routes[0].domain", |v| {
        route(v, json!({"domain": "A.example.com"}))
    }));
    rows.push(case(
        "route domain with one label",
        "routes[0].domain",
        |v| route(v, json!({"domain": "localhost"})),
    ));
    rows.push(case("route domain trailing dot", "routes[0].domain", |v| {
        route(v, json!({"domain": "a.example.com."}))
    }));
    rows.push(case("route domain wildcard", "routes[0].domain", |v| {
        route(v, json!({"domain": "*.example.com"}))
    }));
    rows.push(case(
        "route domain an IP literal",
        "routes[0].domain",
        |v| route(v, json!({"domain": "10.0.0.1"})),
    ));
    rows.push(case("route path without a slash", "routes[0].path", |v| {
        route(v, json!({"domain": "a.example.com", "path": "api"}))
    }));
    rows.push(case("route path trailing slash", "routes[0].path", |v| {
        route(v, json!({"domain": "a.example.com", "path": "/a/"}))
    }));
    rows.push(case("route path with //", "routes[0].path", |v| {
        route(v, json!({"domain": "a.example.com", "path": "/a//b"}))
    }));
    rows.push(case("route path with a query", "routes[0].path", |v| {
        route(v, json!({"domain": "a.example.com", "path": "/a?x=1"}))
    }));
    rows.push(case("route path with a fragment", "routes[0].path", |v| {
        route(v, json!({"domain": "a.example.com", "path": "/a#f"}))
    }));
    row!(rows, "route declared twice in one app", "routes[1]", |v| {
        v["routes"] = json!([{"domain": "a.example.com"}, {"domain": "a.example.com", "path": "/"}])
    });
    rows.push(case("route https maybe", "routes[0].https", |v| {
        route(v, json!({"domain": "a.example.com", "https": "maybe"}))
    }));
    rows.push(case("route https 1", "routes[0].https", |v| {
        route(v, json!({"domain": "a.example.com", "https": 1}))
    }));
    rows.push(case("route unknown field", "routes[0].foo", |v| {
        route(v, json!({"domain": "a.example.com", "foo": 1}))
    }));
    rows.push(case("route without a domain", "routes[0].domain", |v| {
        route(v, json!({"path": "/"}))
    }));

    // volumes
    let vol = |v: &mut Value, k: &str, d: Value| v["volumes"] = json!({ k: d });
    rows.push(case("volume path relative", r#"volumes["data"]"#, |v| {
        vol(v, "data", json!({"name": "d"}))
    }));
    rows.push(case("volume path /", r#"volumes["/"]"#, |v| {
        vol(v, "/", json!({"name": "d"}))
    }));
    rows.push(case(
        "volume path trailing slash",
        r#"volumes["/a/"]"#,
        |v| vol(v, "/a/", json!({"name": "d"})),
    ));
    rows.push(case("volume path with ..", r#"volumes["/a/../b"]"#, |v| {
        vol(v, "/a/../b", json!({"name": "d"}))
    }));
    rows.push(case(
        "volume name uppercase",
        r#"volumes["/d"].name"#,
        |v| vol(v, "/d", json!({"name": "Data"})),
    ));
    rows.push(case("volume name missing", r#"volumes["/d"].name"#, |v| {
        vol(v, "/d", json!({}))
    }));
    row!(
        rows,
        "two volumes with one name",
        r#"volumes["/b"].name"#,
        |v| v["volumes"] = json!({"/a": {"name": "n"}, "/b": {"name": "n"}})
    );
    rows.push(case(
        "persistent volume without a size",
        r#"volumes["/d"].size"#,
        |v| vol(v, "/d", json!({"name": "d", "type": "persistent"})),
    ));
    rows.push(case("volume size 0", r#"volumes["/d"].size"#, |v| {
        vol(v, "/d", json!({"name": "d", "size": 0}))
    }));
    rows.push(case("volume size 8GB2", r#"volumes["/d"].size"#, |v| {
        vol(v, "/d", json!({"name": "d", "size": "8GB2"}))
    }));
    rows.push(case("volume type weird", r#"volumes["/d"].type"#, |v| {
        vol(v, "/d", json!({"name": "d", "type": "weird"}))
    }));
    rows.push(case("volume unknown field", r#"volumes["/d"].foo"#, |v| {
        vol(v, "/d", json!({"name": "d", "foo": 1}))
    }));

    // labels
    row!(
        rows,
        "label key uppercase",
        r#"labels["Bad"]"#,
        |v| v["labels"] = json!({"Bad": "x"})
    );
    row!(
        rows,
        "label value of 256 characters",
        r#"labels["k"]"#,
        |v| v["labels"] = json!({"k": "v".repeat(256)})
    );
    row!(
        rows,
        "label value with a control character",
        r#"labels["k"]"#,
        |v| v["labels"] = json!({"k": "a\nb"})
    );
    row!(rows, "label value not a string", r#"labels["k"]"#, |v| v
        ["labels"] =
        json!({"k": 5}));
    let long_key = "k".repeat(64);
    rows.push(case(
        "label key of 64 characters",
        &format!(r#"labels["{long_key}"]"#),
        |v| v["labels"] = json!({ long_key.as_str(): "x" }),
    ));

    // handlers
    row!(rows, "handler event of no type", "handlers[0].event", |v| {
        v["handlers"] = json!([{"event": "bogus.event", "pod_spec": {"image": "shop/h:1"}}])
    });
    row!(
        rows,
        "handler event pattern of no prefix",
        "handlers[0].event",
        |v| v["handlers"] = json!([{"event": "nope.*", "pod_spec": {"image": "shop/h:1"}}])
    );
    row!(
        rows,
        "handler event empty",
        "handlers[0].event",
        |v| v["handlers"] = json!([{"event": "", "pod_spec": {"image": "shop/h:1"}}])
    );
    row!(
        rows,
        "two handlers for one event",
        "handlers[1].event",
        |v| v["handlers"] = json!([handler(), handler()])
    );
    row!(
        rows,
        "handler image invalid",
        "handlers[0].pod_spec.image",
        |v| v["handlers"] =
            json!([{"event": "capacity.needed", "pod_spec": {"image": "Bad Image"}}])
    );
    row!(
        rows,
        "handler without a pod_spec",
        "handlers[0].pod_spec",
        |v| v["handlers"] = json!([{"event": "capacity.needed"}])
    );
    row!(
        rows,
        "handler timeout 0",
        "handlers[0].timeout",
        |v| v["handlers"] =
            json!([{"event": "capacity.needed", "pod_spec": {"image": "shop/h:1"}, "timeout": 0}])
    );
    row!(rows, "handler timeout abc", "handlers[0].timeout", |v| v
        ["handlers"] = json!([{"event": "capacity.needed", "pod_spec": {"image": "shop/h:1"},
                "timeout": "abc"}]));
    row!(
        rows,
        "handler unknown field",
        "handlers[0].foo",
        |v| v["handlers"] =
            json!([{"event": "capacity.needed", "pod_spec": {"image": "shop/h:1"}, "foo": 1}])
    );

    // handler-only apps
    row!(rows, "handler-only app with a scale", "scale", |v| {
        v["pod_spec"] = Value::Null;
        v["scale"] = json!(3);
        v["handlers"] = json!([handler()]);
    });
    row!(rows, "handler-only app with routes", "routes", |v| {
        v["pod_spec"] = Value::Null;
        v["scale"] = Value::Null;
        v["routes"] = json!([{"domain": "a.example.com"}]);
        v["handlers"] = json!([handler()]);
    });
    row!(rows, "handler-only app with volumes", "volumes", |v| {
        v["pod_spec"] = Value::Null;
        v["scale"] = Value::Null;
        v["volumes"] = json!({"/d": {"name": "d"}});
        v["handlers"] = json!([handler()]);
    });

    // unknown fields and wrong types at the top
    row!(rows, "unknown top-level field", "foo", |v| v["foo"] =
        json!(1));
    row!(
        rows,
        "unknown pod_spec field",
        "pod_spec.bar",
        |v| v["pod_spec"]["bar"] = json!(1)
    );
    row!(rows, "labels not an object", "labels", |v| v["labels"] =
        json!("x"));
    row!(rows, "routes not a list", "routes", |v| v["routes"] =
        json!({}));
    row!(rows, "volumes not an object", "volumes", |v| v["volumes"] =
        json!([]));
    row!(rows, "handlers not a list", "handlers", |v| v["handlers"] =
        json!({}));
    rows
}

fn is_unknown_field(c: &Case) -> bool {
    c.label.contains("unknown") && c.label.contains("field")
}

/// What is wrong with the answers to every row (empty: all are `invalid` at the row's path,
/// with a message that starts with that path).
async fn refusals(v2: &V2, rows: &[Case]) -> Vec<String> {
    let mut failures = Vec::new();
    for row in rows {
        let url_id = row
            .url_id
            .clone()
            .or_else(|| row.body["id"].as_str().map(str::to_string))
            .unwrap_or_else(|| "x".to_string());
        let r = v2
            .put(&format!("/v2/apps/{}", enc(&url_id)), row.body.clone())
            .await;
        let Some(e) = r.error() else {
            failures.push(format!(
                "{}: expected `invalid` at {}, got no error: {}",
                row.label,
                row.path,
                r.summary()
            ));
            continue;
        };
        let want = format!("{}: ", row.path);
        let ok = r.status == 400
            && e.code == "invalid"
            && e.path.as_deref() == Some(row.path.as_str())
            && e.message.starts_with(&want);
        if !ok {
            failures.push(format!(
                "{}: expected 400 invalid at {:?} (message `{want}...`), got {}",
                row.label,
                row.path,
                r.summary()
            ));
        }
    }
    failures
}

/// EDGE-010 (unknown fields refused), v2.md §5 (`path` names the offending field) and §7.1
/// ("unknown fields are refused"): an unknown field of the app, `pod_spec`, a route, a volume,
/// a handler, the autoscale object and the batch body is `invalid` at the path OF THAT FIELD
/// (`foo`, `pod_spec.bar`, `routes[0].foo`), once. Nothing is committed. Control: the table test
/// above refuses 117 other defects at their paths with the same machinery, and the valid twin
/// of the base deploys.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn unknown_fields_are_refused_at_their_own_path() {
    let (mut c, v2) = one(tid(9)).await;
    let before = dump(&v2).await;
    let rows: Vec<Case> = invalid_declarations()
        .into_iter()
        .filter(is_unknown_field)
        .collect();
    assert!(rows.len() >= 6, "only {} rows", rows.len());
    let mut failures = refusals(&v2, &rows).await;
    failures.extend(want(
        "unknown batch field",
        &v2.post("/v2/apps:deploy", json!({"apps": five("b"), "x": 1}))
            .await,
        400,
        "invalid",
        "x",
        "",
    ));
    assert!(
        failures.is_empty(),
        "{} wrong refusals:\n{}",
        failures.len(),
        failures.join("\n")
    );
    assert_eq!(
        dump(&v2).await,
        before,
        "a refused deploy changed the state"
    );
    let twin = v2.deploy(base()).await.ok();
    assert_eq!(action(&twin), "created", "{twin}");
    c.shutdown_all().await;
}

/// EDGE-010 (every class of defect refused whole with `invalid` and a path), EDGE-011 (names),
/// EDGE-013 (the intra-app conflicts: duplicate route, `max_*` below the reservation), v2.md
/// §5/§7.1. Each row is one defect of an app that already exists; after all of them the app,
/// the history, the revision and the events are what they were. Control: the base declaration
/// deploys before (created) and after (unchanged), so no row can have been refused for a reason
/// of the cluster.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn invalid_declarations_one_per_rule_family() {
    let (mut c, v2) = one(tid(0)).await;
    let first = v2.deploy(base()).await.ok();
    assert_eq!(action(&first), "created", "{first}");
    let before = dump(&v2).await;
    let runtime_before = creates(&c.world);

    // Rows about unknown fields have a test of their own (`unknown_fields_are_refused_at_their_own_path`).
    let rows: Vec<Case> = invalid_declarations()
        .into_iter()
        .filter(|c| !is_unknown_field(c))
        .collect();
    assert!(rows.len() >= 100, "the table shrank to {}", rows.len());
    let failures = refusals(&v2, &rows).await;
    assert!(
        failures.is_empty(),
        "{} of {} refusals are wrong:\n{}",
        failures.len(),
        rows.len(),
        failures.join("\n")
    );

    // Bodies that are not an App at all: `invalid` without a path.
    for body in [json!([]), json!("x"), json!(5), json!(null)] {
        let r = v2.put("/v2/apps/x", body.clone()).await;
        r.expect_error(400, "invalid");
    }

    // Nothing was committed: state, history, revision, events and containers as before.
    assert_eq!(
        dump(&v2).await,
        before,
        "a refused deploy changed the state"
    );
    assert_eq!(
        creates(&c.world),
        runtime_before,
        "a refused deploy started a pod"
    );
    // Control: the valid twin is still unchanged, the same document with one defect is not.
    let twin = v2.deploy(base()).await.ok();
    assert_eq!(action(&twin), "unchanged", "{twin}");
    assert_eq!(rev(&twin), rev(&first));
    let mut changed = base();
    changed["labels"] = json!({"k": "v"});
    assert_eq!(action(&v2.deploy(changed).await.ok()), "updated");
    c.shutdown_all().await;
}

/// Decision 63 (validation order), v2.md §5 and §7: when a body has more than one defect, the one
/// reported is the first in document order, a rule that relates two fields is checked after the
/// own rules of both and is reported at the earlier field, and a repeated `group_by` key is
/// `invalid` at `group_by[i]`. One table, each row a body with its defect(s) and the `code` and
/// path the daemon answers: `scale: {min 1, max 0}` at `scale.max` (the own rule of `max` comes
/// before the relation); `{min 3, max 2}` at `scale.min` (the relation, at the earlier field);
/// a custom rule with a bad `name` and a bad `target` at the name; a cron with an unknown
/// timezone and a schedule that never occurs (31 February) at `timezone`; a repeated key of
/// `group_by` at its second place for `GET /v2/usage` (comma list and repeated parameter) and
/// `POST /v2/usage:costs`. Control: nothing was committed by the refusals, and each defect alone
/// is reported at its own field (the two cron defects separately: `timezone`, `schedule`).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn decision63_the_first_defect_in_validation_order_is_the_one_reported() {
    let (mut c, v2) = one(tid(4)).await;
    let before = dump(&v2).await;
    let mut failures: Vec<String> = Vec::new();
    let mut check = |label: &str, r: &Resp, path: &str| {
        failures.extend(want(label, r, 400, "invalid", path, ""));
    };

    // The scale object of an app.
    let custom = |name: &str, target: i64| {
        json!({"max": 3, "rules": [{"type": "custom", "name": name, "target": target,
                                    "source": "external"}]})
    };
    let scales: Vec<(&str, Value, &str)> = vec![
        ("min 1, max 0", json!({"min": 1, "max": 0}), "scale.max"),
        ("min 3, max 2", json!({"min": 3, "max": 2}), "scale.min"),
        (
            "custom rule, bad name and bad target",
            custom("1x", 0),
            "scale.rules[0].name",
        ),
        (
            "control: custom rule, bad target only",
            custom("q", 0),
            "scale.rules[0].target",
        ),
        (
            "control: custom rule, bad name only",
            custom("1x", 5),
            "scale.rules[0].name",
        ),
    ];
    for (label, scale, path) in &scales {
        let mut body = base();
        body["scale"] = scale.clone();
        let r = v2.put("/v2/apps/x", body).await;
        check(label, &r, path);
    }

    // A cron: an unknown timezone and a schedule that never occurs.
    let cron = |schedule: &str, timezone: &str| {
        json!({"cron_id": "v", "schedule": schedule, "timezone": timezone,
               "pod_spec": {"image": "shop/web:1", "cpu": 0.05, "memory": 16 * MIB}})
    };
    for (label, schedule, timezone, path) in [
        (
            "cron, bad timezone and never-occurring schedule",
            "0 0 31 2 *",
            "Mars/Base",
            "timezone",
        ),
        (
            "control: cron, bad timezone only",
            "0 3 * * *",
            "Mars/Base",
            "timezone",
        ),
        (
            "control: cron, never-occurring schedule only",
            "0 0 31 2 *",
            "Europe/Madrid",
            "schedule",
        ),
    ] {
        let r = v2.put("/v2/crons/v", cron(schedule, timezone)).await;
        check(label, &r, path);
    }

    // A repeated `group_by` key, for usage and for costs.
    let range = [("start", "2026-12-01"), ("end", "2026-12-04")];
    let usage = |group_by: &[&'static str]| {
        let mut q: Vec<(&str, &str)> = range.to_vec();
        q.extend(group_by.iter().map(|g| ("group_by", *g)));
        let v2 = v2.clone();
        async move { v2.call("GET", "/v2/usage").queries(&q).send().await }
    };
    check(
        "usage, group_by=app_id,app_id",
        &usage(&["app_id,app_id"]).await,
        "group_by[1]",
    );
    check(
        "usage, group_by=app_id&group_by=kind&group_by=app_id",
        &usage(&["app_id", "kind", "app_id"]).await,
        "group_by[2]",
    );
    let sheet = json!({"currency": "USD", "rules": [
        {"match": {}, "cpu_core_hour": "1", "memory_gib_hour": "1", "disk_gib_month": "1"}]});
    let costs = |group_by: Value| {
        let (v2, sheet) = (v2.clone(), sheet.clone());
        async move {
            v2.post(
                "/v2/usage:costs",
                json!({"start": "2026-12-01", "end": "2026-12-04", "group_by": group_by,
                       "prices": sheet}),
            )
            .await
        }
    };
    check(
        "costs, [app_id, app_id]",
        &costs(json!(["app_id", "app_id"])).await,
        "group_by[1]",
    );
    check(
        "costs, [kind, app_id, kind]",
        &costs(json!(["kind", "app_id", "kind"])).await,
        "group_by[2]",
    );
    let ok = usage(&["app_id,kind"]).await;
    assert_eq!(
        ok.status,
        200,
        "control: two different keys are accepted: {}",
        ok.summary()
    );

    assert!(
        failures.is_empty(),
        "{} wrong refusals:\n{}",
        failures.len(),
        failures.join("\n")
    );
    assert_eq!(
        dump(&v2).await,
        before,
        "a refused request changed the state"
    );
    c.shutdown_all().await;
}

/// EDGE-011, EDGE-013 (legal neighbours), v2.md §7.1: the valid twin of each rule is accepted,
/// so a refusal above is about the defect and not about the shape of the call. Every app is
/// deployed with `scale: 0` where it would otherwise need room.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn valid_neighbours_of_each_rule_are_accepted() {
    let (mut c, v2) = one(tid(1)).await;
    let r0 = v2.revision().await;
    let mut apps: Vec<(&str, Value)> = Vec::new();
    let mk = |id: &str, f: &dyn Fn(&mut Value)| {
        let mut v = small(id).scale(0).build();
        f(&mut v);
        v
    };
    apps.push(("63-character id", mk(&"a".repeat(63), &|_| {})));
    apps.push(("id with digits and inner dashes", mk("a-1-b", &|_| {})));
    apps.push(("port 1", mk("p1", &|v| v["pod_spec"]["port"] = json!(1))));
    apps.push((
        "port 65535",
        mk("p2", &|v| v["pod_spec"]["port"] = json!(65535)),
    ));
    apps.push((
        "cpu 0.001",
        mk("c1", &|v| v["pod_spec"]["cpu"] = json!(0.001)),
    ));
    apps.push((
        "memory exactly 6 MiB",
        mk("m1", &|v| v["pod_spec"]["memory"] = json!(6 * MIB)),
    ));
    apps.push((
        "memory \"6Mi\"",
        mk("m2", &|v| v["pod_spec"]["memory"] = json!("6Mi")),
    ));
    apps.push((
        "max_cpu equal to cpu",
        mk("mx1", &|v| v["pod_spec"]["max_cpu"] = json!(0.05)),
    ));
    apps.push((
        "max_memory equal to memory",
        mk("mx2", &|v| v["pod_spec"]["max_memory"] = json!(16 * MIB)),
    ));
    apps.push((
        "metrics_port other than port",
        mk("mp", &|v| v["pod_spec"]["metrics_port"] = json!(9100)),
    ));
    apps.push((
        "env names _x1, NCA and PORTS",
        mk("e1", &|v| {
            v["pod_spec"]["env"] = json!({"_x1": "1", "NCA": "2", "PORTS": "3"})
        }),
    ));
    apps.push((
        "health /",
        mk("h1", &|v| v["pod_spec"]["health"] = json!("/")),
    ));
    apps.push((
        "routes a.test/ beside a.test/api and b.test/",
        mk("r1", &|v| {
            v["routes"] = json!([
                {"domain": "a.test", "path": "/"},
                {"domain": "a.test", "path": "/api"},
                {"domain": "b.test", "path": "/", "https": false},
                {"domain": "c.test", "https": "internal"}])
        }),
    ));
    apps.push((
        "ephemeral volume and a persistent volume with a size",
        mk("v1", &|v| {
            v["volumes"] = json!({"/tmp/s": {"name": "s"},
                                  "/var/d": {"name": "d", "type": "persistent", "size": "1Gi"}})
        }),
    ));
    apps.push((
        "label key with dots, an empty label value",
        mk("l1", &|v| v["labels"] = json!({"a.b_c-d": "", "team": "x"})),
    ));
    apps.push((
        "handler-only app",
        json!({"id": "ho", "pod_spec": null, "scale": null, "handlers": [handler()]}),
    ));
    apps.push((
        "handler-only app with scale omitted",
        json!({"id": "ho2", "pod_spec": null, "handlers": [handler()]}),
    ));
    apps.push((
        "autoscale from zero with an external total rule",
        mk("as0", &|v| {
            v["scale"] = json!({"min": 0, "max": 2, "rules": [
                {"type": "custom", "name": "q", "target": 10, "source": "external",
                 "aggregation": "total"}]})
        }),
    ));
    apps.push((
        "autoscale with durations as strings",
        mk(
            "as1",
            &|v| {
                v["scale"] =
                    json!({"max": 2, "scale_up_cooldown": "30s", "scale_down_cooldown": "5m"})
            },
        ),
    ));
    let mut failures = Vec::new();
    for (label, body) in &apps {
        let r = v2.deploy(body.clone()).await;
        if r.status != 200 || r.json["action"] != json!("created") {
            failures.push(format!("{label}: {}", r.summary()));
        }
    }
    assert!(
        failures.is_empty(),
        "valid declarations refused:\n{}",
        failures.join("\n")
    );
    assert_eq!(
        v2.revision().await,
        r0 + apps.len() as u64,
        "one revision per created app"
    );
    assert_eq!(v2.list_apps().await.len(), apps.len());
    // Control: one more byte on a name is refused.
    v2.deploy(mk(&"a".repeat(64), &|_| {}))
        .await
        .expect_error(400, "invalid");
    c.shutdown_all().await;
}

// ───────────────────────────── batches and references ─────────────────────────────

/// `None` when `r` is the error `code` at `path` with `status` and a message containing
/// `contains`, else a description of what was wrong.
fn want(
    label: &str,
    r: &Resp,
    status: u16,
    code: &str,
    path: &str,
    contains: &str,
) -> Option<String> {
    let ok = r.status == status
        && r.error().is_some_and(|e| {
            e.code == code && e.path.as_deref() == Some(path) && e.message.contains(contains)
        });
    (!ok).then(|| {
        format!(
            "{label}: expected {status} {code} at {path} (message with {contains:?}): {}",
            r.summary()
        )
    })
}

fn five(prefix: &str) -> Vec<Value> {
    (0..5)
        .map(|i| small(&format!("{prefix}{i}")).scale(0).build())
        .collect()
}

/// EDGE-203 (duplicate ids), EDGE-010 (a defect in one app of a batch), EDGE-012 (a missing
/// secret in a batch), EDGE-013 (a route clash inside a batch and against a committed app),
/// COR-207 (all or none), v2.md §5 (`apps[i].` paths) and §11.1. The offending app is placed
/// first, in the middle and last; each call answers the documented error, and the state, the
/// history, the revision and the events are those of before. Control: the same batches with
/// the cause removed commit all five apps in one revision.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn batch_that_cannot_be_admitted_commits_nothing() {
    let (mut c, v2) = one(tid(2)).await;
    // An app that owns a route, for the clash against committed state.
    let mut owner = small("owner").scale(0).build();
    owner["routes"] = json!([{"domain": "own.example.com"}]);
    v2.deploy(owner).await.ok();
    let before = dump(&v2).await;
    let runtime_before = creates(&c.world);

    let mut failures: Vec<String> = Vec::new();
    for p in [0usize, 2, 4] {
        // A defect inside one app.
        let mut apps = five("b");
        apps[p]["pod_spec"]["memory"] = json!(MIB);
        failures.extend(want(
            &format!("invalid memory at {p}"),
            &v2.deploy_batch(apps).await,
            400,
            "invalid",
            &format!("apps[{p}].pod_spec.memory"),
            "",
        ));
        // A reference to a secret that does not exist.
        let mut apps = five("b");
        apps[p]["pod_spec"]["env"] = json!({"S": {"secret": "nope"}});
        failures.extend(want(
            &format!("missing secret at {p}"),
            &v2.deploy_batch(apps).await,
            400,
            "invalid",
            &format!("apps[{p}].pod_spec.env[\"S\"]"),
            "nope",
        ));
        // An app id twice (the later occurrence is the offender).
        let mut apps = five("b");
        apps[p] = apps[(p + 1) % 5].clone();
        let later = p.max((p + 1) % 5);
        failures.extend(want(
            &format!("duplicate id at {p}"),
            &v2.deploy_batch(apps).await,
            400,
            "invalid",
            &format!("apps[{later}].id"),
            "",
        ));
        // A route claimed by an app of the same batch (the later claimant is the offender).
        let mut apps = five("b");
        let q = if p == 4 { 3 } else { p };
        apps[q]["routes"] = json!([{"domain": "clash.example.com"}]);
        apps[q + 1]["routes"] = json!([{"domain": "clash.example.com"}]);
        failures.extend(want(
            &format!("route clash inside the batch at {q}"),
            &v2.deploy_batch(apps).await,
            409,
            "conflict",
            &format!("apps[{}].routes[0]", q + 1),
            "",
        ));
        // A route owned by a committed app.
        let mut apps = five("b");
        apps[p]["routes"] = json!([{"domain": "own.example.com"}]);
        failures.extend(want(
            &format!("route owned by another app at {p}"),
            &v2.deploy_batch(apps).await,
            409,
            "conflict",
            &format!("apps[{p}].routes[0]"),
            "owner",
        ));
    }
    // An empty list, and a field the batch body does not have.
    failures.extend(want(
        "empty batch",
        &v2.post("/v2/apps:deploy", json!({"apps": []})).await,
        400,
        "invalid",
        "apps",
        "",
    ));
    // (The path of an unknown batch field: `unknown_fields_are_refused_at_their_own_path`.)
    let r = v2
        .post("/v2/apps:deploy", json!({"apps": five("b"), "x": 1}))
        .await;
    if r.status != 400 || r.error().is_none_or(|e| e.code != "invalid") {
        failures.push(format!("unknown batch field: {}", r.summary()));
    }
    assert!(
        failures.is_empty(),
        "wrong refusals:\n{}",
        failures.join("\n")
    );

    assert_eq!(dump(&v2).await, before, "a refused batch changed the state");
    assert_eq!(creates(&c.world), runtime_before);
    // Control: with the causes removed the batch commits as one revision.
    let ok = v2.deploy_batch(five("b")).await.ok();
    assert_eq!(action(&ok), "created", "{ok}");
    assert_eq!(rev(&ok), before.revision + 1, "five apps are one revision");
    assert_eq!(v2.list_apps().await.len(), 6);
    c.shutdown_all().await;
}

/// EDGE-012: a `Secret` that is not set is `invalid` at the referring field, in the app, in a
/// handler and in a batch, naming the secret; nothing is committed; the same call after the
/// secret is set commits, and the stored declaration holds the reference, never the value.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn missing_secret_is_refused_at_the_referring_field() {
    let (mut c, v2) = one(tid(3)).await;
    let before = dump(&v2).await;
    let with_secret = |id: &str| small(id).scale(0).env_secret("DB", "db-pass").build();
    let r = v2.deploy(with_secret("s1")).await;
    let e = r.expect_error(400, "invalid");
    assert_eq!(
        e.path.as_deref(),
        Some(r#"pod_spec.env["DB"]"#),
        "{}",
        r.summary()
    );
    assert!(
        e.message.contains("db-pass"),
        "the message names the secret: {}",
        r.summary()
    );

    let mut h = small("s2").scale(0).build();
    h["handlers"] = json!([{"event": "capacity.needed",
        "pod_spec": {"image": "shop/h:1", "env": {"T": {"secret": "h-token"}}}}]);
    let r = v2.deploy(h.clone()).await;
    let e = r.expect_error(400, "invalid");
    assert_eq!(
        e.path.as_deref(),
        Some(r#"handlers[0].pod_spec.env["T"]"#),
        "{}",
        r.summary()
    );
    assert!(e.message.contains("h-token"), "{}", r.summary());

    let r = v2
        .deploy_batch(vec![small("s3").scale(0).build(), with_secret("s4")])
        .await;
    let e = r.expect_error(400, "invalid");
    assert_eq!(
        e.path.as_deref(),
        Some(r#"apps[1].pod_spec.env["DB"]"#),
        "{}",
        r.summary()
    );
    assert_eq!(
        dump(&v2).await,
        before,
        "a refused deploy changed the state"
    );

    // The twins with the secrets set commit; the stored declaration has the reference only.
    set_secret(&v2, "db-pass", "hunter2-plaintext").await;
    set_secret(&v2, "h-token", "tok-plaintext").await;
    let d = v2.deploy(with_secret("s1")).await.ok();
    assert_eq!(action(&d), "created", "{d}");
    assert_eq!(action(&v2.deploy(h).await.ok()), "created");
    let got = v2.get_app("s1").await;
    assert_eq!(
        got.json["pod_spec"]["env"]["DB"],
        json!({"secret": "db-pass"})
    );
    for text in [
        got.text(),
        d.to_string(),
        history(&v2, "s1").await[0].to_string(),
    ] {
        assert!(
            !text.contains("hunter2-plaintext"),
            "a secret value leaked: {text}"
        );
    }
    c.shutdown_all().await;
}

/// EDGE-013 (cross-app cases), v2.md §7.1 `routes[i]`: a `(domain, path)` owned by another
/// app is `409 conflict` naming the owner and committing nothing; an app that redeploys its
/// own route is not in conflict; the same domain with another path, and another domain with
/// the same path, are accepted; a route disappears from the owner's claim when the owner drops
/// it, so the other app can then take it.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn route_owned_by_another_app_is_a_conflict() {
    let (mut c, v2) = one(tid(4)).await;
    let routed = |id: &str, domain: &str, path: &str| {
        let mut v = small(id).scale(0).build();
        v["routes"] = json!([{"domain": domain, "path": path}]);
        v
    };
    assert_eq!(
        action(&v2.deploy(routed("a", "a.test", "/")).await.ok()),
        "created"
    );
    let before = dump(&v2).await;
    let r = v2.deploy(routed("b", "a.test", "/")).await;
    let e = r.expect_error(409, "conflict");
    assert_eq!(e.path.as_deref(), Some("routes[0]"), "{}", r.summary());
    assert!(
        e.message.contains("\"a\""),
        "the message names the owner: {}",
        r.summary()
    );
    assert_eq!(dump(&v2).await, before, "a refused route changed the state");

    // The owner redeploys its own route with another change: not a conflict.
    let mut own = routed("a", "a.test", "/");
    own["labels"] = json!({"k": "v"});
    assert_eq!(action(&v2.deploy(own).await.ok()), "updated");
    // Legal neighbours.
    assert_eq!(
        action(&v2.deploy(routed("b", "a.test", "/api")).await.ok()),
        "created"
    );
    assert_eq!(
        action(&v2.deploy(routed("c", "b.test", "/")).await.ok()),
        "created"
    );
    // Dropping the route frees it.
    v2.deploy(small("a").scale(0).label("k", "v")).await.ok();
    assert_eq!(
        action(&v2.deploy(routed("d", "a.test", "/")).await.ok()),
        "created"
    );
    c.shutdown_all().await;
}

// ───────────────────────────── size limits ─────────────────────────────

fn body_of_exactly(bytes: usize) -> Value {
    let mut v = small("big").scale(0).build();
    v["pod_spec"]["command"] = json!([""]);
    let empty = serde_json::to_vec(&v).expect("json").len();
    v["pod_spec"]["command"] = json!(["a".repeat(bytes - empty)]);
    assert_eq!(serde_json::to_vec(&v).expect("json").len(), bytes);
    v
}

/// EDGE-014 (body limit), v2.md §1: a deploy body of exactly 4 MiB (4,194,304 bytes) is
/// accepted and applied; one byte more is `invalid` (400) and commits nothing.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn deploy_body_of_exactly_4_mib_is_accepted_and_one_more_byte_is_refused() {
    let (mut c, v2) = one(tid(5)).await;
    let before = dump(&v2).await;
    let r = v2.deploy(body_of_exactly(4_194_305)).await;
    r.expect_error(400, "invalid");
    assert_eq!(
        dump(&v2).await,
        before,
        "an oversized deploy changed the state"
    );
    let ok = v2.deploy(body_of_exactly(4_194_304)).await;
    assert_eq!(ok.status, 200, "{}", ok.summary());
    assert_eq!(action(&ok.json), "created");
    assert_eq!(v2.revision().await, before.revision + 1);
    c.shutdown_all().await;
}

/// EDGE-014 (environment entries): an entry `NAME=value` with its terminating byte of exactly
/// 128 KiB (131,072 bytes) is accepted; one byte more is `invalid` at deploy at
/// `pod_spec.env["NAME"]`, never accepted and failed later at container start.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn environment_entry_of_128_kib_is_accepted_and_one_more_byte_is_refused() {
    let (mut c, v2) = one(tid(6)).await;
    let before = dump(&v2).await;
    let entry = |value_len: usize| {
        small("envbig")
            .scale(0)
            .env("BIG", &"v".repeat(value_len))
            .build()
    };
    // "BIG=" + value + the terminating byte.
    let exact = 131_072 - "BIG=".len() - 1;
    let r = v2.deploy(entry(exact + 1)).await;
    let e = r.expect_error(400, "invalid");
    assert_eq!(
        e.path.as_deref(),
        Some(r#"pod_spec.env["BIG"]"#),
        "{}",
        r.summary()
    );
    assert_eq!(
        dump(&v2).await,
        before,
        "an oversized entry changed the state"
    );
    let ok = v2.deploy(entry(exact)).await;
    assert_eq!(ok.status, 200, "{}", ok.summary());
    c.shutdown_all().await;
}

// ───────────────────────────── normalization ─────────────────────────────

fn eq_base() -> Value {
    json!({
        "id": "eq",
        "pod_spec": {"image": "shop/web:1", "env": {"B": {"secret": "s1"}, "A": "1"},
                     "command": ["sh", "-c", "run"]},
        "routes": [{"domain": "a.example.com"}, {"domain": "b.example.com", "path": "/api"}],
        "volumes": {"/data": {"name": "data"}},
        "labels": {"team": "x", "tier": "y"},
        "handlers": [
            {"event": "capacity.needed", "pod_spec": {"image": "shop/h:1"}},
            {"event": "machine.idle", "pod_spec": {"image": "shop/h:1"}}],
    })
}

fn eq_variant(f: impl FnOnce(&mut Value)) -> Value {
    let mut v = eq_base();
    f(&mut v);
    v
}

/// The same declaration written differently (EDGE-202 (1), IDM-201 declaration compare, EDGE-015
/// for `null`s and defaults): sizes in other units, defaults written out, `null`s, permuted
/// routes and handlers, image spellings. Every variant, in both directions, is `unchanged`
/// with the revision where it was, no change, and a deployment record of its own. Afterwards
/// the revision, the history, the `app.*` events, the stored document and the number of
/// containers ever created are what they were: no pod restarted. Round trip (COR-023): the
/// document read back is itself `unchanged`. Control: `cpu` 0.25 against 0.26 is `updated`.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn equivalent_declarations_deploy_as_unchanged() {
    let (mut c, v2) = one(tid(7)).await;
    // The fake runtime reports 16 MiB of memory for every container, which is 100 % of what `as2`
    // (16 MiB, memory rule at 80 %) reserves: its autoscaler would add a second pod, which is the
    // app doing its job and not what this test looks at. Light pods keep every count where the
    // declaration puts it.
    c.world.set_memory_default(1 << 20);
    set_secret(&v2, "s1", "secret-one").await;
    let base = v2.deploy(eq_base()).await.ok();
    assert_eq!(action(&base), "created", "{base}");
    // An autoscaled app and an app of a single-segment Docker Hub image, in the same run.
    let as_base = json!({"id": "as", "pod_spec": {"image": "shop/web:1", "cpu": 0.05,
        "memory": "16Mi"}, "scale": {"min": 1, "max": 3}});
    let as_first = v2.deploy(as_base.clone()).await.ok();
    let lib_base = json!({"id": "lib", "pod_spec": {"image": "nginx"}, "scale": 0});
    let lib_first = v2.deploy(lib_base.clone()).await.ok();
    wait_pods(&c.world, "eq", 1).await;
    wait_pods(&c.world, "as", 1).await;
    // The deploys' own readiness events (`app.ready`, pods, routes) are committed a little after
    // the containers exist: the baseline of the `app.*` events is taken after them.
    wait_ready(&v2, &["eq", "as"]).await;
    let r1 = v2.revision().await;
    assert_eq!(r1, rev(&lib_first));
    let stored_eq = v2.get_app("eq").await.json;
    let stored_as = v2.get_app("as").await.json;
    let runtime_before = creates(&c.world);
    let events_before: Vec<u64> = v2
        .events_after(0, &["app.*"])
        .await
        .iter()
        .map(|e| e["id"].as_u64().expect("event id"))
        .collect();
    let g_before = generation(&v2, &base).await;

    let mut variants: Vec<(String, Value)> = Vec::new();
    let mut add =
        |label: &str, f: &dyn Fn(&mut Value)| variants.push((label.to_string(), eq_variant(f)));
    add("memory \"256Mi\"", &|v| {
        v["pod_spec"]["memory"] = json!("256Mi")
    });
    add("memory \"0.25Gi\"", &|v| {
        v["pod_spec"]["memory"] = json!("0.25Gi")
    });
    add("memory \"262144Ki\"", &|v| {
        v["pod_spec"]["memory"] = json!("262144Ki")
    });
    add("memory in bytes", &|v| {
        v["pod_spec"]["memory"] = json!(268_435_456u64)
    });
    add("cpu written", &|v| v["pod_spec"]["cpu"] = json!(0.25));
    add("cpu 0.250", &|v| v["pod_spec"]["cpu"] = json!(0.250));
    add("port written", &|v| v["pod_spec"]["port"] = json!(8080));
    add("max_cpu null", &|v| v["pod_spec"]["max_cpu"] = Value::Null);
    add("max_memory null", &|v| {
        v["pod_spec"]["max_memory"] = Value::Null
    });
    add("health null", &|v| v["pod_spec"]["health"] = Value::Null);
    add("metrics_port null", &|v| {
        v["pod_spec"]["metrics_port"] = Value::Null
    });
    add("scale written", &|v| v["scale"] = json!(1));
    add("route path and https written", &|v| {
        v["routes"] = json!([
            {"domain": "a.example.com", "path": "/", "https": true},
            {"domain": "b.example.com", "path": "/api", "https": true}])
    });
    add("routes in the other order", &|v| {
        v["routes"] = json!([
            {"domain": "b.example.com", "path": "/api"}, {"domain": "a.example.com"}])
    });
    add("handlers in the other order", &|v| {
        v["handlers"] = json!([
            {"event": "machine.idle", "pod_spec": {"image": "shop/h:1"}},
            {"event": "capacity.needed", "pod_spec": {"image": "shop/h:1"}}])
    });
    add("handler defaults written", &|v| {
        v["handlers"] = json!([
            {"event": "capacity.needed", "timeout": 300_000, "pod_spec": {"image": "shop/h:1",
                "port": 8080, "cpu": 0.25, "memory": "256Mi", "env": {}, "command": null}},
            {"event": "machine.idle", "timeout": "5m", "pod_spec": {"image": "shop/h:1"}}])
    });
    add("volume defaults written", &|v| {
        v["volumes"] = json!({"/data": {"name": "data", "type": "ephemeral", "size": null,
                                         "retain": true}})
    });
    add("image with docker.io", &|v| {
        v["pod_spec"]["image"] = json!("docker.io/shop/web:1")
    });
    add("image with an upper-case host", &|v| {
        v["pod_spec"]["image"] = json!("Docker.IO/shop/web:1")
    });
    add("image with index.docker.io", &|v| {
        v["pod_spec"]["image"] = json!("index.docker.io/shop/web:1")
    });
    add("image with registry-1.docker.io", &|v| {
        v["pod_spec"]["image"] = json!("registry-1.docker.io/shop/web:1")
    });
    let mut failures = Vec::new();
    let mut calls = 0;
    for (label, body) in &variants {
        for (dir, doc) in [("variant", body), ("base", &eq_base())] {
            calls += 1;
            let r = v2.deploy(doc.clone()).await;
            let ok = r.status == 200
                && r.json["action"] == json!("unchanged")
                && rev(&r.json) == r1
                && changes(&r.json).is_empty();
            if !ok {
                failures.push(format!("{label} ({dir}): {}", r.summary()));
            }
        }
    }
    // The autoscaled app: the default rule and cooldowns written out, durations as strings,
    // the two rules in the other order.
    let mut as_variants: Vec<(&str, Value)> = vec![
        (
            "default rule written",
            json!({"id": "as", "pod_spec": {"image": "shop/web:1", "cpu": 0.05,
            "memory": "16Mi"}, "scale": {"min": 1, "max": 3, "rules": [{"type": "cpu", "target": 70}]}}),
        ),
        (
            "cooldowns as durations",
            json!({"id": "as", "pod_spec": {"image": "shop/web:1", "cpu": 0.05,
            "memory": 16 * MIB}, "scale": {"max": 3, "scale_up_cooldown": "30s",
            "scale_down_cooldown": "5m"}}),
        ),
    ];
    let two_rules = |order: [Value; 2]| {
        json!({"id": "as2", "pod_spec": {"image": "shop/web:1", "cpu": 0.05, "memory": 16 * MIB},
               "scale": {"min": 1, "max": 3, "rules": order}})
    };
    let cpu = json!({"type": "cpu", "target": 60});
    let mem = json!({"type": "memory", "target": 80});
    let first_two = v2.deploy(two_rules([cpu.clone(), mem.clone()])).await.ok();
    wait_pods(&c.world, "as2", 1).await;
    wait_ready(&v2, &["as2"]).await;
    let r2 = rev(&first_two);
    as_variants.push((
        "autoscale rules permuted",
        two_rules([mem.clone(), cpu.clone()]),
    ));
    for (label, doc) in &as_variants {
        calls += 1;
        let r = v2.deploy(doc.clone()).await;
        // An unchanged deploy answers the current cluster revision, which `as2` moved.
        if !(r.status == 200 && r.json["action"] == json!("unchanged") && rev(&r.json) == r2) {
            failures.push(format!("autoscale: {label}: {}", r.summary()));
        }
    }
    // A single-segment Docker Hub image in its spellings.
    for spelling in [
        "docker.io/library/nginx:latest",
        "library/nginx",
        "docker.io/nginx",
        "nginx:latest",
    ] {
        calls += 1;
        let r = v2
            .deploy(json!({"id": "lib", "pod_spec": {"image": spelling}, "scale": 0}))
            .await;
        if !(r.status == 200 && r.json["action"] == json!("unchanged")) {
            failures.push(format!("image {spelling}: {}", r.summary()));
        }
    }
    // The document read back (`App.from_dict(to_dict())`, COR-023).
    for id in ["eq", "as", "lib"] {
        calls += 1;
        let doc = v2.get_app(id).await.ok();
        let r = v2.deploy(doc).await;
        if !(r.status == 200 && r.json["action"] == json!("unchanged")) {
            failures.push(format!("round trip of {id}: {}", r.summary()));
        }
    }
    assert!(calls >= 40, "only {calls} calls");
    assert!(
        failures.is_empty(),
        "{} calls were not unchanged:\n{}",
        failures.len(),
        failures.join("\n")
    );

    // Nothing moved.
    assert_eq!(
        v2.revision().await,
        r2,
        "an unchanged deploy moved the cluster revision"
    );
    assert_eq!(history(&v2, "eq").await.len(), 1);
    assert_eq!(v2.get_app("eq").await.json, stored_eq);
    assert_eq!(v2.get_app("as").await.json, stored_as);
    // The only `app.*` events since the baseline are `as2`'s own: its creation and its readiness.
    let new_events: Vec<Value> = v2
        .events_after(0, &["app.*"])
        .await
        .into_iter()
        .filter(|e| !events_before.contains(&e["id"].as_u64().expect("event id")))
        .collect();
    let mut got: Vec<(String, String)> = new_events
        .iter()
        .map(|e| {
            (
                e["type"].as_str().unwrap_or("").to_string(),
                e["app_id"].as_str().unwrap_or("").to_string(),
            )
        })
        .collect();
    let mut want = vec![
        ("app.created".to_string(), "as2".to_string()),
        ("app.ready".to_string(), "as2".to_string()),
    ];
    want.sort();
    got.sort();
    assert_eq!(
        got,
        want,
        "only as2 was created and became ready; the unchanged deploys emitted nothing. New events: {}",
        serde_json::to_string(&new_events).unwrap_or_default()
    );
    settle().await;
    assert_eq!(
        creates(&c.world),
        runtime_before + 1,
        "an unchanged deploy started a container"
    );
    let again = v2.deploy(eq_base()).await.ok();
    assert_eq!(generation(&v2, &again).await, g_before, "generation moved");
    assert_ne!(
        dep_id(&again),
        dep_id(&base),
        "a no-op still records a deployment"
    );
    let _ = as_first;

    // Control: a meaningful difference is a revision.
    let changed = v2
        .deploy(eq_variant(|v| v["pod_spec"]["cpu"] = json!(0.26)))
        .await
        .ok();
    assert_eq!(action(&changed), "updated", "{changed}");
    assert_eq!(rev(&changed), r2 + 1);
    assert!(
        diff_keys(&changed)
            .iter()
            .any(|k| k.starts_with("pod_spec.cpu")),
        "{changed}"
    );
    c.shutdown_all().await;
}

/// EDGE-202 (2), COR-208 / plan "Required deployment behavior": a difference that carries
/// meaning is never collapsed. Each row is deployed over the base and answers `updated`, one
/// revision more, a change whose diff names the field; `requires_rollout` is true exactly for
/// the pod-affecting fields (image, env, command, cpu, memory, max_*, port, health,
/// metrics_port, the set of volumes) and false for labels, routes, scale, handlers and
/// `retain`; the pod generation the deployment committed moves exactly when it is true. The
/// base is then deployed again (also `updated`). Apps have `scale: 0`: this is committed state.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn meaningful_differences_are_revisions_and_only_pod_fields_roll_out() {
    let (mut c, v2) = one(tid(8)).await;
    set_secret(&v2, "s1", "one").await;
    let base = || {
        json!({"id": "md", "scale": 0,
            "pod_spec": {"image": "shop/web:1", "memory": "256Mi", "command": ["a", "b", "c"],
                         "env": {"A": "1", "B": {"secret": "s1"}}},
            "labels": {"team": "x"}, "routes": [{"domain": "a.example.com"}],
            "volumes": {"/data": {"name": "data"}},
            "handlers": [{"event": "capacity.needed", "pod_spec": {"image": "shop/h:1"}}]})
    };
    let mut rows: Vec<(&str, Value, &str, bool)> = Vec::new();
    let mut row =
        |label: &'static str, expect: &'static str, rollout: bool, f: &dyn Fn(&mut Value)| {
            let mut v = base();
            f(&mut v);
            rows.push((label, v, expect, rollout));
        };
    row(
        "command in the other order",
        "pod_spec.command",
        true,
        &|v| v["pod_spec"]["command"] = json!(["c", "b", "a"]),
    );
    row("command argument changed", "pod_spec.command", true, &|v| {
        v["pod_spec"]["command"] = json!(["a", "b", "d"])
    });
    row("env value", r#"pod_spec.env["A"]"#, true, &|v| {
        v["pod_spec"]["env"]["A"] = json!("2")
    });
    row("env added", r#"pod_spec.env["C"]"#, true, &|v| {
        v["pod_spec"]["env"]["C"] = json!("3")
    });
    row(
        "secret reference against the same text",
        r#"pod_spec.env["B"]"#,
        true,
        &|v| v["pod_spec"]["env"]["B"] = json!("s1"),
    );
    row("cpu 0.25 against 0.26", "pod_spec.cpu", true, &|v| {
        v["pod_spec"]["cpu"] = json!(0.26)
    });
    row("memory by one byte", "pod_spec.memory", true, &|v| {
        v["pod_spec"]["memory"] = json!(268_435_457u64)
    });
    row(
        "max_memory none against set",
        "pod_spec.max_memory",
        true,
        &|v| v["pod_spec"]["max_memory"] = json!(536_870_912u64),
    );
    row("max_cpu none against set", "pod_spec.max_cpu", true, &|v| {
        v["pod_spec"]["max_cpu"] = json!(0.5)
    });
    row("port", "pod_spec.port", true, &|v| {
        v["pod_spec"]["port"] = json!(8081)
    });
    row("health", "pod_spec.health", true, &|v| {
        v["pod_spec"]["health"] = json!("/h")
    });
    row("metrics_port", "pod_spec.metrics_port", true, &|v| {
        v["pod_spec"]["metrics_port"] = json!(9100)
    });
    row("image tag", "pod_spec.image", true, &|v| {
        v["pod_spec"]["image"] = json!("shop/web:2")
    });
    row("volume added", "volumes[", true, &|v| {
        v["volumes"]["/cache"] = json!({"name": "cache"})
    });
    row("label value", r#"labels["team"]"#, false, &|v| {
        v["labels"]["team"] = json!("y")
    });
    row("label added", r#"labels["env"]"#, false, &|v| {
        v["labels"]["env"] = json!("prod")
    });
    row(
        "route added",
        "routes[",
        false,
        &|v| v["routes"] = json!([{"domain": "a.example.com"}, {"domain": "b.example.com"}]),
    );
    row("route path changed", "routes[", false, &|v| {
        v["routes"] = json!([{"domain": "a.example.com", "path": "/v2"}])
    });
    row("scale", "scale", false, &|v| v["scale"] = json!(1));
    row("handler timeout", "handlers[", false, &|v| {
        v["handlers"][0]["timeout"] = json!(60_000)
    });
    row("handler image", "handlers[", false, &|v| {
        v["handlers"][0]["pod_spec"]["image"] = json!("shop/h:2")
    });
    row("handler removed", "handlers[", false, &|v| {
        v["handlers"] = json!([])
    });
    row("volume retain", r#"volumes["/data"]"#, false, &|v| {
        v["volumes"]["/data"]["retain"] = json!(false)
    });
    assert!(rows.len() >= 22);

    let first = v2.deploy(base()).await.ok();
    assert_eq!(action(&first), "created");
    let mut revision = rev(&first);
    let mut prev_gen = generation(&v2, &first).await;
    let mut failures = Vec::new();
    for (label, doc, expect, rollout) in &rows {
        for (leg, body) in [("to", doc.clone()), ("back", base())] {
            let r = v2.deploy(body).await;
            if r.status != 200 {
                failures.push(format!("{label} ({leg}): {}", r.summary()));
                continue;
            }
            let d = &r.json;
            revision += 1;
            let g = generation(&v2, d).await;
            let named = leg == "back" || diff_keys(d).iter().any(|k| k.starts_with(expect));
            let ok = action(d) == "updated"
                && rev(d) == revision
                && named
                && rolls_out(d) == *rollout
                && (g > prev_gen) == *rollout
                && (*rollout || g == prev_gen);
            if !ok {
                failures.push(format!(
                    "{label} ({leg}): want updated at {revision}, diff {expect}, rollout {rollout}, generation after {prev_gen}; got {d} at generation {g}"
                ));
            }
            prev_gen = g;
        }
    }
    assert!(
        failures.is_empty(),
        "{} deploys wrong:\n{}",
        failures.len(),
        failures.join("\n")
    );
    assert_eq!(v2.revision().await, revision);
    assert_eq!(
        history(&v2, "md").await.len() as u64,
        1 + 2 * rows.len() as u64
    );
    c.shutdown_all().await;
}

/// EDGE-015: a collection given empty (`routes=[]`, `volumes={}`, `labels={}`, `handlers=[]`,
/// `env={}`) means what the omitted field means. Fresh app: all of them empty over all of them
/// omitted is `unchanged` at the same revision. Two identical apps with a route, a volume, a
/// label, a handler and an env entry: one deployed with the fields empty, the other with the
/// fields omitted, are read back equal (apart from the id). Control: a non-empty collection
/// over an empty one is `updated`.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn empty_collections_equal_omitted_ones() {
    let (mut c, v2) = one(tid(9)).await;
    let omitted = json!({"id": "e1", "pod_spec": {"image": "shop/web:1"}, "scale": 0});
    let empty = json!({"id": "e1", "scale": 0, "routes": [], "volumes": {}, "labels": {},
        "handlers": [], "pod_spec": {"image": "shop/web:1", "env": {}, "command": null}});
    let first = v2.deploy(omitted).await.ok();
    let again = v2.deploy(empty).await.ok();
    assert_eq!(action(&again), "unchanged", "{again}");
    assert_eq!(rev(&again), rev(&first));
    assert_eq!(history(&v2, "e1").await.len(), 1);

    let rich = |id: &str| {
        json!({"id": id, "scale": 0, "pod_spec": {"image": "shop/web:1", "env": {"A": "1"}},
            "routes": [{"domain": format!("{id}.example.com")}], "volumes": {"/d": {"name": "d"}},
            "labels": {"k": "v"},
            "handlers": [{"event": "capacity.needed", "pod_spec": {"image": "shop/h:1"}}]})
    };
    v2.deploy(rich("e2")).await.ok();
    v2.deploy(rich("e3")).await.ok();
    let strip_empty = |id: &str| {
        json!({"id": id, "scale": 0, "pod_spec": {"image": "shop/web:1", "env": {}},
            "routes": [], "volumes": {}, "labels": {}, "handlers": []})
    };
    let strip_omitted =
        |id: &str| json!({"id": id, "scale": 0, "pod_spec": {"image": "shop/web:1"}});
    let a = v2.deploy(strip_empty("e2")).await.ok();
    let b = v2.deploy(strip_omitted("e3")).await.ok();
    assert_eq!(action(&a), "updated");
    assert_eq!(action(&b), "updated");
    let mut g2 = v2.get_app("e2").await.ok();
    let mut g3 = v2.get_app("e3").await.ok();
    g2["id"] = json!("e");
    g3["id"] = json!("e");
    assert_eq!(g2, g3, "empty and omitted collections stored differently");
    assert_eq!(g2["routes"], json!([]));
    assert_eq!(g2["pod_spec"]["env"], json!({}));
    // Control: a collection with content is a change.
    let c1 = v2
        .deploy(
            json!({"id": "e1", "scale": 0, "pod_spec": {"image": "shop/web:1"},
        "labels": {"k": "v"}}),
        )
        .await
        .ok();
    assert_eq!(action(&c1), "updated");
    c.shutdown_all().await;
}
