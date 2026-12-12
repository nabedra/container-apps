//! `/v2` foundation (v2.md §2 handshake, §4 scopes, §5 errors, §11 route table): what holds at
//! the base commit of 1.1.0 through the shared harness `support::v2`, whatever package has
//! landed since. Nothing here asserts what a stub answers.
//!
//! - `v1_is_gone`: without the cargo feature `legacy-v1` every `/v1` path answers
//!   `410 incompatible_api` before authentication, on TLS and on the socket. Compiled only
//!   without that feature: run it with
//!   `cg test --locked --features integration-faults --test v2_foundation`.
//! - `handshake_headers`: a wrong `X-NCA-API-Version` is `410`; every `/v2` answer carries the
//!   version, request id and (once initialised) cluster id.
//! - `scope_gate`: driven by the route table below, itself checked against the router's source
//!   so a new route fails the test until it is classified.
//!
//! With the feature (`--features integration-faults,legacy-v1`, what the repo's suite uses) the
//! `/v1` test is absent and the other two run.

mod support;

use serde_json::json;
use support::Cluster;
use support::v2::*;

// ───────────────────────────── /v1 is gone (release build) ─────────────────────────────

/// v2.md §2, verbatim.
#[cfg(not(feature = "legacy-v1"))]
const V1_GONE: &str = "admin API v1 was removed in nca 1.1.0; use a client for API v2 (nabedra-container-apps >= 1.1.0)";

/// 1.0.0 paths: the ones the task names plus a spread over every 1.0.0 resource and verb.
#[cfg(not(feature = "legacy-v1"))]
const V1_PATHS: &[(&str, &str)] = &[
    ("GET", "/v1/status"),
    ("GET", "/v1/blueprint"),
    ("PUT", "/v1/blueprint"),
    ("GET", "/v1/machines"),
    ("GET", "/v1/machines/1"),
    ("DELETE", "/v1/machines/1"),
    ("GET", "/v1/apps/x/pods"),
    ("GET", "/v1/resources"),
    ("GET", "/v1/events"),
    ("POST", "/v1/tokens"),
    ("PUT", "/v1/secrets/x"),
    ("POST", "/v1/join"),
    ("GET", "/v1/local/status"),
    ("POST", "/v1/local/init"),
    ("POST", "/v1/local/join"),
    ("GET", "/v1"),
    ("GET", "/v1/"),
    ("GET", "/v1/no/such/thing"),
];

#[cfg(not(feature = "legacy-v1"))]
#[track_caller]
fn assert_gone(r: &Resp) {
    let e = r.expect_error(410, "incompatible_api");
    assert_eq!(e.message, V1_GONE, "{}", r.summary());
}

#[cfg(not(feature = "legacy-v1"))]
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn v1_is_gone() {
    let mut c = Cluster::new(40).await;
    c.add_node(Default::default()).await;
    c.start(0).await;
    let local = V2::node_local(&c, 0);

    // Before init, on the socket: the daemon holds no cluster and still refuses /v1.
    for (m, p) in V1_PATHS {
        let body = json!({});
        let r = local
            .raw(
                m,
                p,
                &[],
                (*m != "GET" && *m != "DELETE").then_some(&body),
                &[],
            )
            .await;
        assert_gone(&r);
    }

    c.init(0).await;
    let admin = admin_credential(&c);
    let tls_admin = V2::node_tls(&c, 0, Some(&admin));
    let tls_anon = V2::node_tls(&c, 0, None);
    let tls_bogus = V2::node_tls(&c, 0, Some("nca_tok_000000000000_bogus"));

    for (m, p) in V1_PATHS {
        let body = json!({});
        let body = (*m != "GET" && *m != "DELETE").then_some(&body);
        // On the socket, on TLS with the admin credential, with none, with a bogus one, and
        // with an Authorization header that is not a bearer at all: 410 in every case,
        // because /v1 is refused before authentication.
        assert_gone(&local.raw(m, p, &[], body, &[]).await);
        assert_gone(&tls_admin.raw(m, p, &[], body, &[]).await);
        assert_gone(&tls_anon.raw(m, p, &[], body, &[]).await);
        assert_gone(&tls_bogus.raw(m, p, &[], body, &[]).await);
        assert_gone(
            &tls_anon
                .raw(m, p, &[], body, &[("authorization", "Basic YTpi")])
                .await,
        );
    }

    // /v2 is unaffected by the refusal: the socket still serves it.
    local.get("/v2/local/status").await.ok();
    c.shutdown_all().await;
}

// ───────────────────────────── handshake and headers ─────────────────────────────

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn handshake_headers() {
    let mut c = Cluster::new(41).await;
    c.add_node(Default::default()).await;
    c.start(0).await;
    let local = V2::node_local(&c, 0);

    // Not initialised yet: the version is named, the cluster is not (v2.md §2 "once initialised").
    let r = local.get("/v2/local/status").await;
    assert_eq!(r.status, 200, "{}", r.summary());
    r.assert_v2_headers(None);
    assert!(
        r.header(CLUSTER_ID_HEADER).is_none(),
        "an uninitialised daemon names no cluster: {}",
        r.summary()
    );
    assert_eq!(r.json["initialised"], json!(false), "{}", r.summary());

    let init = c.init(0).await;
    let cid = init.cluster_id.to_string();
    let admin = admin_credential(&c);
    let read = scoped_credential(&c, 0, "read").await;
    let tls_admin = V2::node_tls(&c, 0, Some(&admin));
    let tls_read = V2::node_tls(&c, 0, Some(&read));
    let tls_anon = V2::node_tls(&c, 0, None);

    // A success answer, with the header, with an explicit 2, and with a lower-case name.
    for r in [
        local.call("GET", "/v2/local/status").send().await,
        local
            .call("GET", "/v2/local/status")
            .no_version()
            .send()
            .await,
        local
            .raw(
                "GET",
                "/v2/local/status",
                &[],
                None,
                &[("x-nca-api-version", "2")],
            )
            .await,
    ] {
        assert_eq!(r.status, 200, "{}", r.summary());
        r.assert_v2_headers(Some(&cid));
        assert_eq!(r.json["initialised"], json!(true), "{}", r.summary());
        assert_eq!(r.json["api_version"], json!(2), "{}", r.summary());
    }

    // A request without the header is accepted (curl-friendly), over TLS too.
    let r = tls_admin.call("GET", "/v2/apps").no_version().send().await;
    assert_ne!(
        r.status,
        410,
        "no version header must be accepted: {}",
        r.summary()
    );
    r.assert_v2_headers(Some(&cid));

    // A version other than 2 is refused as 410 incompatible_api, with the headers, before
    // authentication or routing matter.
    for v in ["1", "3", "abc", "2.0", "02"] {
        let r = local
            .call("GET", "/v2/local/status")
            .version(v)
            .send()
            .await;
        r.expect_error(410, "incompatible_api");
        r.assert_v2_headers(Some(&cid));
        for client in [&tls_admin, &tls_read] {
            let r = client.call("GET", "/v2/apps").version(v).send().await;
            r.expect_error(410, "incompatible_api");
            r.assert_v2_headers(Some(&cid));
        }
        let r = tls_admin
            .call("PUT", "/v2/apps/x")
            .json(app_json("x").build())
            .version(v)
            .send()
            .await;
        r.expect_error(410, "incompatible_api");
    }

    // Error answers of every other kind carry the same headers and a matching request id.
    let r = tls_anon.get("/v2/apps").await;
    r.expect_error(401, "unauthenticated");
    r.assert_v2_headers(Some(&cid));

    let r = tls_read.put("/v2/apps/x", app_json("x").build()).await;
    r.expect_error(403, "forbidden");
    r.assert_v2_headers(Some(&cid));

    for client in [&tls_admin, &local] {
        let r = client.get("/v2/this-route-does-not-exist").await;
        r.expect_error(404, "not_found");
        r.assert_v2_headers(Some(&cid));
    }

    // Two requests never share a request id.
    let a = local.get("/v2/local/status").await;
    let b = local.get("/v2/local/status").await;
    assert_ne!(a.header("x-request-id"), b.header("x-request-id"));
    c.shutdown_all().await;
}

// ───────────────────────────── the scope gate ─────────────────────────────

/// What a route requires (`daemon/src/api/v2/mod.rs` `Gate`, v2.md §4).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Class {
    /// `A`: admin only.
    Admin,
    /// `I` or admin (and the token creator for `:confirm`): a read credential is refused.
    InfraOrAdmin,
    /// `R`: read or admin.
    Read,
    /// `R I`: read, infrastructure or admin.
    ReadOrInfra,
    /// Unix socket only: `403` over TLS, even for admin.
    Local,
    /// `POST /v2/join`: a join token, checked by the join itself.
    Join,
}
use Class::*;

/// One request: `method` on the router's `template`, sent to the concrete `path`.
#[derive(Clone, Copy, Debug)]
struct Row {
    method: &'static str,
    template: &'static str,
    path: &'static str,
    class: Class,
}

const fn row(
    method: &'static str,
    template: &'static str,
    path: &'static str,
    class: Class,
) -> Row {
    Row {
        method,
        template,
        path,
        class,
    }
}

/// Every route of `daemon/src/api/v2/mod.rs` `router()` and v2.md §11: one row per
/// (method, action). Ids are dummies that name nothing: an admin call must not change state.
/// `routes_match_the_router_source` keeps this table equal to the router.
const ROUTES: &[Row] = &[
    // §11.1 cluster
    row("GET", "/v2/info", "/v2/info", ReadOrInfra),
    row(
        "GET",
        "/v2/cluster/status",
        "/v2/cluster/status",
        ReadOrInfra,
    ),
    row(
        "GET",
        "/v2/cluster/resources",
        "/v2/cluster/resources",
        ReadOrInfra,
    ),
    row("GET", "/v2/cluster/metrics", "/v2/cluster/metrics", Read),
    row("POST", "/v2/apps:deploy", "/v2/apps:deploy", Admin),
    row(
        "GET",
        "/v2/deployments/{deployment_id}",
        "/v2/deployments/d-0",
        Read,
    ),
    row("GET", "/v2/events", "/v2/events", Read),
    row("GET", "/v2/backup", "/v2/backup", Admin),
    row(
        "GET",
        "/v2/restore-authority",
        "/v2/restore-authority",
        Admin,
    ),
    // §11.2 apps
    row("GET", "/v2/apps", "/v2/apps", Read),
    row("GET", "/v2/apps/{app_id}", "/v2/apps/gate-x", Read),
    row("PUT", "/v2/apps/{app_id}", "/v2/apps/gate-x", Admin),
    row("DELETE", "/v2/apps/{app_id}", "/v2/apps/gate-x", Admin),
    row("POST", "/v2/apps/{app_id}", "/v2/apps/gate-x:start", Admin),
    row("POST", "/v2/apps/{app_id}", "/v2/apps/gate-x:stop", Admin),
    row(
        "POST",
        "/v2/apps/{app_id}",
        "/v2/apps/gate-x:restart",
        Admin,
    ),
    row(
        "POST",
        "/v2/apps/{app_id}",
        "/v2/apps/gate-x:rollback",
        Admin,
    ),
    row(
        "GET",
        "/v2/apps/{app_id}/status",
        "/v2/apps/gate-x/status",
        Read,
    ),
    row(
        "GET",
        "/v2/apps/{app_id}/metrics",
        "/v2/apps/gate-x/metrics",
        Read,
    ),
    row(
        "POST",
        "/v2/apps/{app_id}/metrics",
        "/v2/apps/gate-x/metrics",
        Admin,
    ),
    row(
        "GET",
        "/v2/apps/{app_id}/pods",
        "/v2/apps/gate-x/pods",
        Read,
    ),
    row(
        "GET",
        "/v2/apps/{app_id}/logs",
        "/v2/apps/gate-x/logs",
        Read,
    ),
    row(
        "GET",
        "/v2/apps/{app_id}/history",
        "/v2/apps/gate-x/history",
        Read,
    ),
    row(
        "GET",
        "/v2/apps/{app_id}/deliveries",
        "/v2/apps/gate-x/deliveries",
        Read,
    ),
    row(
        "GET",
        "/v2/apps/{app_id}/volumes/{name}",
        "/v2/apps/gate-x/volumes/v",
        ReadOrInfra,
    ),
    row(
        "GET",
        "/v2/apps/{app_id}/volumes/{name}/status",
        "/v2/apps/gate-x/volumes/v/status",
        ReadOrInfra,
    ),
    // §11.3 images
    row("POST", "/v2/images:resolve", "/v2/images:resolve", Admin),
    // §11.4 machines
    row("GET", "/v2/machines", "/v2/machines", ReadOrInfra),
    row(
        "POST",
        "/v2/machines:invite",
        "/v2/machines:invite",
        InfraOrAdmin,
    ),
    row(
        "GET",
        "/v2/machines/{id}",
        "/v2/machines/0000000000000000",
        ReadOrInfra,
    ),
    row(
        "POST",
        "/v2/machines/{id}",
        "/v2/machines/0000000000000000:label",
        Admin,
    ),
    row(
        "POST",
        "/v2/machines/{id}",
        "/v2/machines/0000000000000000:drain",
        InfraOrAdmin,
    ),
    row(
        "DELETE",
        "/v2/machines/{id}",
        "/v2/machines/0000000000000000",
        InfraOrAdmin,
    ),
    row(
        "GET",
        "/v2/machines/{id}/resources",
        "/v2/machines/0000000000000000/resources",
        ReadOrInfra,
    ),
    row(
        "GET",
        "/v2/machines/{id}/metrics",
        "/v2/machines/0000000000000000/metrics",
        ReadOrInfra,
    ),
    row(
        "GET",
        "/v2/machines/{id}/pods",
        "/v2/machines/0000000000000000/pods",
        ReadOrInfra,
    ),
    row(
        "GET",
        "/v2/machines/{id}/drain",
        "/v2/machines/0000000000000000/drain",
        ReadOrInfra,
    ),
    // §11.5 volumes
    row("GET", "/v2/volumes", "/v2/volumes", ReadOrInfra),
    row(
        "POST",
        "/v2/volumes/{volume_id}",
        "/v2/volumes/v-0000000000000000:ready",
        InfraOrAdmin,
    ),
    row(
        "POST",
        "/v2/volumes/{volume_id}",
        "/v2/volumes/v-0000000000000000:detached",
        InfraOrAdmin,
    ),
    row(
        "POST",
        "/v2/volumes/{volume_id}",
        "/v2/volumes/v-0000000000000000:resized",
        InfraOrAdmin,
    ),
    row(
        "POST",
        "/v2/volumes/{volume_id}",
        "/v2/volumes/v-0000000000000000:deleted",
        InfraOrAdmin,
    ),
    row(
        "POST",
        "/v2/volumes/{volume_id}",
        "/v2/volumes/v-0000000000000000:failed",
        InfraOrAdmin,
    ),
    // §11.6 tokens
    row("GET", "/v2/tokens", "/v2/tokens", Admin),
    row("POST", "/v2/tokens", "/v2/tokens", Admin),
    row(
        "POST",
        "/v2/tokens/{id}",
        "/v2/tokens/000000000000:confirm",
        InfraOrAdmin,
    ),
    row(
        "DELETE",
        "/v2/tokens/{id}",
        "/v2/tokens/000000000000",
        Admin,
    ),
    // §11.7 secrets
    row("GET", "/v2/secrets", "/v2/secrets", Read),
    row("GET", "/v2/secrets/{name}", "/v2/secrets/gate-x", Read),
    row("PUT", "/v2/secrets/{name}", "/v2/secrets/gate-x", Admin),
    row("DELETE", "/v2/secrets/{name}", "/v2/secrets/gate-x", Admin),
    row(
        "POST",
        "/v2/secrets/{name}",
        "/v2/secrets/gate-x:rotate",
        Admin,
    ),
    // §11.8 registries
    row("GET", "/v2/registries", "/v2/registries", Read),
    row(
        "GET",
        "/v2/registries/{host}",
        "/v2/registries/gate.example.com",
        Read,
    ),
    row(
        "PUT",
        "/v2/registries/{host}",
        "/v2/registries/gate.example.com",
        Admin,
    ),
    row(
        "DELETE",
        "/v2/registries/{host}",
        "/v2/registries/gate.example.com",
        Admin,
    ),
    row(
        "POST",
        "/v2/registries/{host}",
        "/v2/registries/gate.example.com:test",
        Admin,
    ),
    // §11.9 connections
    row("GET", "/v2/connections", "/v2/connections", Read),
    row(
        "GET",
        "/v2/connections/{id}",
        "/v2/connections/a-%3Eb%2Ftcp",
        Read,
    ),
    row(
        "PUT",
        "/v2/connections/{id}",
        "/v2/connections/a-%3Eb%2Ftcp",
        Admin,
    ),
    row(
        "DELETE",
        "/v2/connections/{id}",
        "/v2/connections/a-%3Eb%2Ftcp",
        Admin,
    ),
    // §11.10 crons and runs
    row("GET", "/v2/crons", "/v2/crons", Read),
    row("GET", "/v2/crons/{cron_id}", "/v2/crons/gate-x", Read),
    row("PUT", "/v2/crons/{cron_id}", "/v2/crons/gate-x", Admin),
    row("DELETE", "/v2/crons/{cron_id}", "/v2/crons/gate-x", Admin),
    row(
        "POST",
        "/v2/crons/{cron_id}",
        "/v2/crons/gate-x:pause",
        Admin,
    ),
    row(
        "POST",
        "/v2/crons/{cron_id}",
        "/v2/crons/gate-x:resume",
        Admin,
    ),
    row(
        "POST",
        "/v2/crons/{cron_id}/runs",
        "/v2/crons/gate-x/runs",
        Admin,
    ),
    row("GET", "/v2/runs", "/v2/runs", Read),
    row("GET", "/v2/runs/{run_id}", "/v2/runs/r-0", Read),
    row("POST", "/v2/runs/{run_id}", "/v2/runs/r-0:cancel", Admin),
    row("GET", "/v2/runs/{run_id}/logs", "/v2/runs/r-0/logs", Read),
    // §11.11 webhooks
    row("GET", "/v2/webhooks", "/v2/webhooks", Read),
    row("GET", "/v2/webhooks/{name}", "/v2/webhooks/gate-x", Read),
    row("PUT", "/v2/webhooks/{name}", "/v2/webhooks/gate-x", Admin),
    row(
        "DELETE",
        "/v2/webhooks/{name}",
        "/v2/webhooks/gate-x",
        Admin,
    ),
    row(
        "POST",
        "/v2/webhooks/{name}",
        "/v2/webhooks/gate-x:test",
        Admin,
    ),
    row(
        "GET",
        "/v2/webhooks/{name}/deliveries",
        "/v2/webhooks/gate-x/deliveries",
        Read,
    ),
    // §11.12 usage, costs and prices (`usage:costs` is a read sent as POST)
    row("GET", "/v2/usage", "/v2/usage", Read),
    row("POST", "/v2/usage:costs", "/v2/usage:costs", Read),
    row("GET", "/v2/prices", "/v2/prices", Read),
    row("PUT", "/v2/prices", "/v2/prices", Admin),
    row("DELETE", "/v2/prices", "/v2/prices", Admin),
    // §11.13 local socket only
    row("GET", "/v2/local/status", "/v2/local/status", Local),
    row("POST", "/v2/local/init", "/v2/local/init", Local),
    row("POST", "/v2/local/join", "/v2/local/join", Local),
    row("POST", "/v2/local/leave", "/v2/local/leave", Local),
    row("POST", "/v2/local/backup", "/v2/local/backup", Local),
    row("GET", "/v2/local/webhooks", "/v2/local/webhooks", Local),
    row("POST", "/v2/local/webhooks", "/v2/local/webhooks", Local),
    row(
        "GET",
        "/v2/local/webhooks/{name}",
        "/v2/local/webhooks/gate-x",
        Local,
    ),
    row(
        "PUT",
        "/v2/local/webhooks/{name}",
        "/v2/local/webhooks/gate-x",
        Local,
    ),
    row(
        "DELETE",
        "/v2/local/webhooks/{name}",
        "/v2/local/webhooks/gate-x",
        Local,
    ),
    row(
        "POST",
        "/v2/local/webhooks/{name}",
        "/v2/local/webhooks/gate-x:test",
        Local,
    ),
    row(
        "GET",
        "/v2/local/webhooks/{name}/deliveries",
        "/v2/local/webhooks/gate-x/deliveries",
        Local,
    ),
    // §16 daemon to daemon
    row("POST", "/v2/join", "/v2/join", Join),
];

/// `(METHOD, template)` of every `/v2` route in the router's source, read from
/// `daemon/src/api/v2/mod.rs` itself so a new route cannot go unclassified.
fn router_routes() -> Vec<(String, String)> {
    let src = include_str!("../src/api/v2/mod.rs");
    let start = src.find("pub fn router(").expect("router() in v2/mod.rs");
    let end = start
        + src[start..]
            .find("pub fn v1_removed")
            .expect("v1_removed() in v2/mod.rs");
    let mut out = Vec::new();
    for seg in src[start..end].split(".route(").skip(1) {
        let seg = seg.split(';').next().unwrap();
        let mut quoted = seg.splitn(3, '"');
        quoted.next();
        let template = quoted.next().expect("route template");
        let rest = quoted.next().unwrap_or("");
        for (needle, method) in [
            ("get(", "GET"),
            ("put(", "PUT"),
            ("post(", "POST"),
            ("delete(", "DELETE"),
        ] {
            for (at, _) in rest.match_indices(needle) {
                let before = rest[..at].chars().last();
                if before.is_some_and(|c| c.is_alphanumeric() || c == '_' || c == ':') {
                    continue;
                }
                out.push((method.to_string(), template.to_string()));
            }
        }
    }
    out.retain(|(_, t)| t.starts_with("/v2"));
    out
}

#[test]
fn routes_match_the_router_source() {
    let source = router_routes();
    assert!(
        source.len() > 60,
        "route parser found only {} routes",
        source.len()
    );
    for (m, t) in &source {
        assert!(
            ROUTES.iter().any(|r| r.method == m && r.template == t),
            "route {m} {t} is in the router but not in the ROUTES table of this test: classify it"
        );
    }
    for r in ROUTES {
        assert!(
            source.iter().any(|(m, t)| r.method == m && r.template == t),
            "ROUTES row {} {} is not a route of the router",
            r.method,
            r.template
        );
    }
}

/// A 404 the router itself gives (no route, unknown action), as opposed to a resource that
/// is absent.
fn route_level_404(r: &Resp) -> bool {
    r.status == 404
        && r.error().is_some_and(|e| {
            e.message == "no such route"
                || e.message.starts_with("no action")
                || e.message.contains("needs an action")
        })
}

async fn send_row(client: &V2, row: &Row) -> Resp {
    let mut call = client.call(row.method, row.path);
    if matches!(row.method, "POST" | "PUT") {
        call = call.json(json!({}));
    }
    call.send().await
}

/// What a caller of each credential must get on each row. Returns every violation, so a
/// failure names all the routes at once.
async fn gate_violations(rows: &[Row], admin: &V2, read: &V2, anon: &V2) -> Vec<String> {
    let mut bad = Vec::new();
    for row in rows {
        let id = format!("{} {} ({:?})", row.method, row.path, row.class);
        match row.class {
            Admin | InfraOrAdmin => {
                let r = send_row(read, row).await;
                if !(r.status == 403 && r.error().is_some_and(|e| e.code == "forbidden")) {
                    bad.push(format!(
                        "{id}: a read credential must get 403 forbidden: {}",
                        r.summary()
                    ));
                }
                let r = send_row(anon, row).await;
                if !(r.status == 401 && r.error().is_some_and(|e| e.code == "unauthenticated")) {
                    bad.push(format!(
                        "{id}: no credential must get 401 unauthenticated: {}",
                        r.summary()
                    ));
                }
                let r = send_row(admin, row).await;
                if matches!(r.status, 401 | 403 | 405) || route_level_404(&r) {
                    bad.push(format!(
                        "{id}: an admin credential must reach the handler: {}",
                        r.summary()
                    ));
                }
            }
            Read | ReadOrInfra => {
                let r = send_row(read, row).await;
                if matches!(r.status, 401 | 403 | 405) || route_level_404(&r) {
                    bad.push(format!(
                        "{id}: a read credential must reach the handler: {}",
                        r.summary()
                    ));
                }
                let r = send_row(anon, row).await;
                if r.status != 401 {
                    bad.push(format!("{id}: no credential must get 401: {}", r.summary()));
                }
                let r = send_row(admin, row).await;
                if matches!(r.status, 401 | 403 | 405) || route_level_404(&r) {
                    bad.push(format!(
                        "{id}: an admin credential must reach the handler: {}",
                        r.summary()
                    ));
                }
            }
            Local => {
                // Never served over TLS, whoever asks (v2.md §11.13).
                let r = send_row(admin, row).await;
                if !(r.status == 403 && r.error().is_some_and(|e| e.code == "forbidden")) {
                    bad.push(format!(
                        "{id}: over TLS must be 403 forbidden even for admin: {}",
                        r.summary()
                    ));
                }
            }
            Join => {}
        }
    }
    bad
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn scope_gate() {
    let c = single_node(42).await;
    let admin = V2::node_tls(&c, 0, Some(&admin_credential(&c)));
    let read = V2::node_tls(&c, 0, Some(&scoped_credential(&c, 0, "read").await));
    let anon = V2::node_tls(&c, 0, None);

    let bad = gate_violations(ROUTES, &admin, &read, &anon).await;
    assert!(
        bad.is_empty(),
        "{} scope-gate violations:\n{}",
        bad.len(),
        bad.join("\n")
    );

    // The gate comes before the body is read (v2.md §4): a read credential sending nonsense
    // to a write gets 403, not 400.
    let r = read.put("/v2/apps/gate-x", json!({"not": "an app"})).await;
    r.expect_error(403, "forbidden");
    let r = read.post("/v2/apps:deploy", json!([1, 2, 3])).await;
    r.expect_error(403, "forbidden");

    // A malformed or foreign bearer is 401, never a 5xx or a 403.
    for bearer in ["nca_tok_000000000000_bogus", "nca_v1.e30.AAAA", "x"] {
        let r = anon.with_bearer(Some(bearer)).get("/v2/apps").await;
        r.expect_error(401, "unauthenticated");
    }

    let mut c = c;
    c.shutdown_all().await;
}

/// Negative control for `scope_gate`: the same checker, pointed at a route that is readable
/// by a read credential (`GET /v2/apps`) but classified as admin-only, MUST report a
/// violation. If it ever reported none, the gate test would be vacuous.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn scope_gate_negative_control() {
    let c = single_node(43).await;
    let admin = V2::node_tls(&c, 0, Some(&admin_credential(&c)));
    let read = V2::node_tls(&c, 0, Some(&scoped_credential(&c, 0, "read").await));
    let anon = V2::node_tls(&c, 0, None);

    let readable_as_admin = [row("GET", "/v2/apps", "/v2/apps", Admin)];
    let bad = gate_violations(&readable_as_admin, &admin, &read, &anon).await;
    assert_eq!(
        bad.len(),
        1,
        "the checker must flag a read-readable route classified admin-only, got: {bad:?}"
    );
    assert!(
        bad[0].contains("a read credential must get 403"),
        "wrong violation: {}",
        bad[0]
    );

    let mut c = c;
    c.shutdown_all().await;
}
