//! Connections and the network policy through `/v2` (v2.md §7.2, §10, §11.9; plan
//! `cluster/connections.md`) on in-process clusters with the fake runtime. Helpers are in
//! `support/v2_connections_webhooks.rs`.
//!
//! Each test says which rubric records it covers (`docs/testing/daemon/rubrics/*.csv`); `[B]`
//! marks a record `docs/testing/BETA-BLOCKERS.md` lists as a launch blocker of the 1.1.0 public
//! beta: SEC-205, COR-208, EDGE-010, EDGE-012, EDGE-204, EDGE-011 (via names), CON-201,
//! IDM-201, SEC-202. Not blockers but covered: COR-077, SEC-019 (in process form), COR-076
//! (only the `.internal` side).
//!
//! How the policy is observed: the in-process machines have no nftables. Each machine hands the
//! rule set it would apply to the fake host network, and the tests evaluate those rule sets
//! against every ordered pair of pods (`matrix`): a flow is admitted when the rule set of the
//! machine of the SOURCE pod has a rule for the pair, the protocol and the destination port.
//! Not testable this way (needs real nftables and Docker machines, `scripts/live`): a refused TCP
//! connection answered with a reset, replies of an admitted flow (conntrack), the 5 s bound on
//! established flows (SEC-018), address reuse against a stale machine (SEC-017), the policy
//! while no voter is reachable (FT-025), the atomic `nft -f` swap itself (SEC-019 beyond the
//! sequence of rule sets), overlay encryption (SEC-044, SEC-045).
//!
//! Every test names its negative control: the assertion that shows the detector can fail (a
//! matrix compared with the wrong connections is not empty, a stale revision commits nothing
//! while the current one does, a changed image does replace the containers, ...).
//!
//! Address lanes: test ids 90-97 (DECISIONS.md point 19); at most four clusters run at a time.

#[path = "support/v2_connections_webhooks.rs"]
mod cw;
mod support;

use cw::*;
use nabedra_container_apps::types::Protocol;
use serde_json::{Value, json};
use std::collections::BTreeSet;
use std::time::Duration;
use support::cluster::LONG;
use support::v2::*;
use support::v2_secrets_events::disturbed_since;
use support::wait_until;

use Protocol::{Tcp, Udp};

const BIG: Duration = Duration::from_secs(90);

async fn deploy_apps(env: &Env, apps: Vec<Value>) {
    env.api().deploy_batch(apps).await.ok();
}

fn two_apps_json() -> Vec<Value> {
    vec![
        net_app("api", 8080, None, 1).build(),
        net_app("db", 5432, None, 1).build(),
    ]
}

// ═════════════════════════════════════════ declaration ═════════════════════════════════════════

/// Deploy creates a connection with the derived ID; an identical deploy is `unchanged`; `get`,
/// `list` (with and without `app_id`), `remove` (idempotent); the deployment record has kind
/// `connection` and is `ready`; an update of a named connection is `updated` with a diff.
/// Covers IDM-201 [B], COR-023 (declaration round trip), SCA-008 (lists), the §10 deployment record.
/// Negative control: a changed field IS `updated` and bumps the revision; removing an absent
/// connection does NOT bump it.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn connection_deploy_get_list_remove_lifecycle() {
    let env = Env::new(0, 1, None).await;
    let api = env.api();
    deploy_apps(
        &env,
        vec![
            net_app("api", 8080, None, 1).build(),
            net_app("db", 5432, None, 1).build(),
            net_app("web", 8080, None, 1).build(),
        ],
    )
    .await;

    let rev0 = api.revision().await;
    let d = api
        .conn_put(conn_json("api", "db", "tcp", false))
        .await
        .ok();
    assert_eq!(d["kind"], "connection", "{d}");
    assert_eq!(d["resource_id"], "api->db/tcp", "the derived ID: {d}");
    assert_eq!(d["action"], "created", "{d}");
    assert!(d["app_id"].is_null(), "{d}");
    assert_eq!(d["revision"], json!(rev0 + 1), "{d}");
    assert!(
        d["id"].as_str().is_some_and(|i| i.starts_with("d-")),
        "deployment id: {d}"
    );
    assert!(
        d["changes"].as_array().is_some_and(|c| !c.is_empty()),
        "a create lists its change: {d}"
    );
    let st = api.deployment_status(&dep_id(&d)).await.ok();
    assert_eq!(
        st["state"], "ready",
        "a connection deployment is ready: {st}"
    );
    assert_eq!(st["apps"], json!([]), "{st}");

    // Identical: unchanged, no new revision, but a deployment record of the right kind.
    let again = api
        .conn_put(conn_json("api", "db", "tcp", false))
        .await
        .ok();
    assert_eq!(again["action"], "unchanged", "{again}");
    assert_eq!(again["kind"], "connection", "{again}");
    assert_eq!(again["changes"], json!([]), "{again}");
    assert_eq!(again["revision"], d["revision"], "{again}");
    assert_eq!(
        api.revision().await,
        rev0 + 1,
        "an unchanged deploy bumped the revision"
    );
    assert_ne!(
        again["id"], d["id"],
        "every deploy gets its own deployment record"
    );
    assert_eq!(
        api.deployment_status(&dep_id(&again)).await.ok()["state"],
        "ready"
    );

    // get: the declaration with every default filled (§7.2).
    let got = api.conn_get("api->db/tcp").await.ok();
    assert_eq!(
        got,
        json!({"source": "api", "target": "db", "protocol": "tcp", "bidirectional": false,
               "name": null})
    );
    api.conn_get("ghost->db/tcp")
        .await
        .expect_error(404, "not_found");

    // A named and a UDP connection; list with and without app_id (source or target).
    let named = json!({"source": "db", "target": "api", "protocol": "udp", "bidirectional": false,
                       "name": "db-to-api"});
    assert_eq!(
        api.conn_put(named.clone()).await.ok()["resource_id"],
        "db-to-api"
    );
    api.conn_put(conn_json("web", "api", "tcp", false))
        .await
        .ok();
    let sd = |v: &[Value]| -> Vec<(String, String)> {
        v.iter()
            .map(|c| {
                (
                    c["source"].as_str().unwrap().to_string(),
                    c["target"].as_str().unwrap().to_string(),
                )
            })
            .collect()
    };
    let all = api.conn_list(None).await;
    assert_eq!(all.len(), 3, "{all:?}");
    let pairs = |p: &[(&str, &str)]| -> BTreeSet<(String, String)> {
        p.iter()
            .map(|(a, b)| (a.to_string(), b.to_string()))
            .collect()
    };
    assert_eq!(
        sd(&all).into_iter().collect::<BTreeSet<_>>(),
        pairs(&[("api", "db"), ("db", "api"), ("web", "api")])
    );
    // By ID ascending (§1 list order): "api->db/tcp" < "db-to-api" < "web->api/tcp".
    assert_eq!(
        sd(&all),
        vec![
            ("api".to_string(), "db".to_string()),
            ("db".to_string(), "api".to_string()),
            ("web".to_string(), "api".to_string())
        ]
    );
    assert_eq!(
        sd(&api.conn_list(Some("db")).await)
            .into_iter()
            .collect::<BTreeSet<_>>(),
        pairs(&[("api", "db"), ("db", "api")]),
        "app_id matches source or target"
    );
    assert_eq!(api.conn_list(Some("web")).await.len(), 1);
    assert_eq!(api.conn_list(Some("ghost")).await.len(), 0);

    // An update of the named connection: `updated`, with a diff, and a new revision.
    let rev = api.revision().await;
    let upd = api
        .conn_put(json!({"source": "db", "target": "api", "protocol": "udp",
                         "bidirectional": true, "name": "db-to-api"}))
        .await
        .ok();
    assert_eq!(upd["action"], "updated", "{upd}");
    assert_eq!(
        upd["revision"],
        json!(rev + 1),
        "negative control: a change bumps: {upd}"
    );
    assert!(
        upd["changes"][0]["diff"]
            .to_string()
            .contains("bidirectional"),
        "{upd}"
    );
    assert_eq!(api.conn_get("db-to-api").await.ok()["bidirectional"], true);

    // remove: removed true + revision; a second remove is idempotent and bumps nothing.
    let rev = api.revision().await;
    let rm = api.conn_remove("api->db/tcp").await.ok();
    assert_eq!(rm["removed"], true, "{rm}");
    assert_eq!(rm["revision"], json!(rev + 1), "{rm}");
    let rm2 = api.conn_remove("api->db/tcp").await.ok();
    assert_eq!(rm2["removed"], false, "{rm2}");
    assert_eq!(rm2["revision"], json!(rev + 1), "{rm2}");
    assert_eq!(
        api.revision().await,
        rev + 1,
        "negative control: an absent remove bumps nothing"
    );
    api.conn_get("api->db/tcp")
        .await
        .expect_error(404, "not_found");
    assert_eq!(api.conn_list(None).await.len(), 2);
    env.shutdown().await;
}

/// Validation: each defect is `invalid` with its path, commits nothing (revision, list and event
/// log unchanged), and its valid twin deploys. Covers EDGE-010 [B], EDGE-011 (names), EDGE-012
/// [B] (dangling source or target). Negative control: the valid twin of every case succeeds, so
/// no case is refused for another reason.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn connection_validation_refuses_each_defect_whole() {
    let env = Env::new(1, 1, None).await;
    let api = env.api();
    deploy_apps(&env, two_apps_json()).await;
    let rev = api.revision().await;
    // The deploy's own pod events (`pod.started`, `pod.ready`) arrive after it answered: take
    // the head once they have settled, or they count as events of the refused calls below.
    let head = api.settle_events(Duration::from_secs(2)).await;

    let long_name = "a".repeat(64);
    let cases: Vec<(&str, Value, &str, &str)> = vec![
        (
            "unknown source",
            conn_json("ghost", "db", "tcp", false),
            "source",
            "ghost",
        ),
        (
            "unknown target",
            conn_json("api", "ghost", "tcp", false),
            "target",
            "ghost",
        ),
        (
            "uppercase source",
            conn_json("API", "db", "tcp", false),
            "source",
            "",
        ),
        (
            "underscore target",
            conn_json("api", "d_b", "tcp", false),
            "target",
            "",
        ),
        (
            "empty source",
            conn_json("", "db", "tcp", false),
            "source",
            "",
        ),
        (
            "name with upper case",
            json!({"source": "api", "target": "db", "protocol": "tcp", "bidirectional": false,
                   "name": "Bad"}),
            "name",
            "",
        ),
        (
            "name of 64 characters",
            json!({"source": "api", "target": "db", "protocol": "tcp", "bidirectional": false,
                   "name": long_name}),
            "name",
            "",
        ),
        (
            "name with a leading dash",
            json!({"source": "api", "target": "db", "protocol": "tcp", "bidirectional": false,
                   "name": "-x"}),
            "name",
            "",
        ),
    ];
    for (label, body, path, mentions) in cases {
        let r = api.conn_put(body.clone()).await;
        let e = r.expect_error(400, "invalid");
        assert_eq!(e.path.as_deref(), Some(path), "{label}: {}", r.summary());
        assert!(
            e.message.starts_with(&format!("{path}: ")),
            "{label}: message is '<path>: <reason>': {}",
            e.message
        );
        assert!(e.message.contains(mentions), "{label}: {}", e.message);
    }
    // A connection joins two different apps; the path may name either field.
    let r = api.conn_put(conn_json("api", "api", "tcp", false)).await;
    let e = r.expect_error(400, "invalid");
    assert!(
        matches!(e.path.as_deref(), Some("source" | "target")),
        "self-connection: {}",
        r.summary()
    );
    // Body defects that serde catches: only the code is common to every path syntax.
    for (label, body) in [
        (
            "unknown protocol",
            json!({"source": "api", "target": "db", "protocol": "icmp", "bidirectional": false,
                   "name": null}),
        ),
        (
            "unknown field",
            json!({"source": "api", "target": "db", "protocol": "tcp", "bidirectional": false,
                   "name": null, "ports": [80]}),
        ),
        (
            "bidirectional is not a boolean",
            json!({"source": "api", "target": "db", "protocol": "tcp", "bidirectional": "yes",
                   "name": null}),
        ),
        (
            "source is not a string",
            json!({"source": 7, "target": "db", "protocol": "tcp", "bidirectional": false,
                   "name": null}),
        ),
    ] {
        let r = api.put(&conn_path("api->db/tcp"), body).await;
        let e = r.expect_error(400, "invalid");
        assert!(!e.message.is_empty(), "{label}");
    }
    // The path ID must equal the derived ID.
    let r = api
        .put(&conn_path("other"), conn_json("api", "db", "tcp", false))
        .await;
    r.expect_error(400, "invalid");
    let r = api
        .put(
            &conn_path("api->db/udp"),
            conn_json("api", "db", "tcp", false),
        )
        .await;
    r.expect_error(400, "invalid");

    assert_eq!(
        api.revision().await,
        rev,
        "a refused deployment bumped the revision"
    );
    assert!(
        api.conn_list(None).await.is_empty(),
        "a refused deployment was stored"
    );
    assert_eq!(
        api.event_head().await,
        head,
        "a refused deployment emitted an event"
    );

    // Negative control: the valid twins deploy (derived ID and a name of 63 characters).
    api.conn_put(conn_json("api", "db", "tcp", false))
        .await
        .ok();
    let named63 = "n".repeat(63);
    api.conn_put(json!({"source": "db", "target": "api", "protocol": "udp",
                        "bidirectional": false, "name": named63}))
        .await
        .ok();
    assert_eq!(api.conn_list(None).await.len(), 2);
    env.shutdown().await;
}

/// A stale `expected_revision` commits nothing and the current one commits, on deploy and on
/// remove; with N writes at the same revision through three controllers exactly one commits.
/// Covers CON-201 [B]. Negative control: the same six writes without `If-Match` all commit.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn connection_stale_expected_revision_commits_nothing_and_one_writer_wins() {
    let env = Env::new(2, 3, None).await;
    let api = env.api();
    deploy_apps(
        &env,
        vec![
            net_app("a", 8080, None, 1).build(),
            net_app("b", 8080, None, 1).build(),
            net_app("c", 8080, None, 1).build(),
        ],
    )
    .await;

    // Sequential: stale refused, current accepted.
    let r0 = api.revision().await;
    let first = api
        .call("PUT", &conn_path("a->b/tcp"))
        .json(conn_json("a", "b", "tcp", false))
        .if_match(r0)
        .send()
        .await
        .ok();
    assert_eq!(first["revision"], json!(r0 + 1), "{first}");
    let stale = api
        .call("PUT", &conn_path("a->c/tcp"))
        .json(conn_json("a", "c", "tcp", false))
        .if_match(r0)
        .send()
        .await;
    stale.expect_error(409, "conflict");
    assert_eq!(api.revision().await, r0 + 1);
    api.conn_get("a->c/tcp")
        .await
        .expect_error(404, "not_found");
    let stale_rm = api
        .call("DELETE", &conn_path("a->b/tcp"))
        .if_match(r0)
        .send()
        .await;
    stale_rm.expect_error(409, "conflict");
    api.conn_get("a->b/tcp").await.ok();
    let ok_rm = api
        .call("DELETE", &conn_path("a->b/tcp"))
        .if_match(r0 + 1)
        .send()
        .await
        .ok();
    assert_eq!(ok_rm["removed"], true);

    // Concurrent: six distinct connections, two through each controller, all at one revision.
    let r = api.revision().await;
    let pairs = [
        ("a", "b"),
        ("a", "c"),
        ("b", "a"),
        ("b", "c"),
        ("c", "a"),
        ("c", "b"),
    ];
    let clients: Vec<V2> = (0..6).map(|i| env.v2(i % 3)).collect();
    let results = futures_join_all(pairs.iter().zip(&clients).map(|((s, t), v2)| {
        let body = conn_json(s, t, "tcp", false);
        let path = conn_path(&derived_connection_id(&body));
        let v2 = v2.clone();
        async move { v2.call("PUT", &path).json(body).if_match(r).send().await }
    }))
    .await;
    let won = results.iter().filter(|x| x.is_success()).count();
    assert_eq!(
        won,
        1,
        "exactly one of six writes at revision {r} commits: {:?}",
        results.iter().map(|x| x.status).collect::<Vec<_>>()
    );
    for x in results.iter().filter(|x| !x.is_success()) {
        x.expect_error(409, "conflict");
    }
    assert_eq!(api.revision().await, r + 1);
    assert_eq!(
        api.conn_list(None).await.len(),
        1,
        "only the winner is stored"
    );

    // Negative control: without If-Match the same six all commit.
    for (s, t) in pairs {
        api.conn_put(conn_json(s, t, "tcp", false)).await.ok();
    }
    assert_eq!(api.conn_list(None).await.len(), 6);
    env.shutdown().await;
}

/// Runs the futures at the same time on the current task and collects their outputs in order.
async fn futures_join_all<I, F, T>(it: I) -> Vec<T>
where
    I: IntoIterator<Item = F>,
    F: std::future::Future<Output = T> + Send + 'static,
    T: Send + 'static,
{
    let handles: Vec<_> = it.into_iter().map(tokio::spawn).collect();
    let mut out = Vec::new();
    for h in handles {
        out.push(h.await.expect("task"));
    }
    out
}

/// Removing an app that has connections is refused `conflict` naming the connection, whether the
/// app is the source or the target, running, stopped or at scale 0, through every controller;
/// after the connections are removed the same removal succeeds. Covers EDGE-204 [B] (the
/// connection part), SEC-205 ("removing an app that has connections is the documented answer").
/// Negative control: an app without a connection is removed at once.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn connection_blocks_removal_of_its_apps() {
    let env = Env::new(3, 3, None).await;
    let api = env.api();
    deploy_apps(
        &env,
        vec![
            net_app("a", 8080, None, 1).build(),
            net_app("b", 8080, None, 1).build(),
            net_app("free", 8080, None, 1).build(),
        ],
    )
    .await;
    api.conn_put(conn_json("a", "b", "tcp", false)).await.ok();
    let rev = api.revision().await;
    let head = api.event_head().await;

    for app in ["a", "b"] {
        for node in 0..3 {
            let r = env.v2(node).remove_app(app).await;
            let e = r.expect_error(409, "conflict");
            assert!(
                e.message.contains("a->b/tcp"),
                "node {node}, removing {app}: the refusal names the connection: {}",
                e.message
            );
        }
        api.get_app(app).await.ok();
    }
    assert_eq!(
        api.revision().await,
        rev,
        "a refused removal changed the revision"
    );
    assert!(
        api.events_after(head, &["app.deleted"]).await.is_empty(),
        "a refused removal emitted app.deleted"
    );
    // Stopped, or at scale 0, the answer is the same.
    api.app_action("b", "stop").await.ok();
    api.remove_app("b").await.expect_error(409, "conflict");
    api.deploy(net_app("a", 8080, None, 0)).await.ok();
    api.remove_app("a").await.expect_error(409, "conflict");
    api.app_action("b", "start").await.ok();

    // Negative control: the app that no connection names goes.
    assert_eq!(api.remove_app("free").await.ok()["removed"], true);
    // After the connection goes the removals succeed.
    api.conn_remove("a->b/tcp").await.ok();
    assert_eq!(api.remove_app("a").await.ok()["removed"], true);
    assert_eq!(api.remove_app("b").await.ok()["removed"], true);
    env.shutdown().await;
}

/// A `read` key lists and gets connections and cannot deploy or remove them; an
/// `infrastructure` key cannot read them; no key is `401`. A refused write changes nothing.
/// Covers SEC-202 [B] (the connection routes). Negative control: the admin key deploys.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn connection_scope_read_key_reads_and_cannot_write() {
    let env = Env::new(4, 1, None).await;
    let admin = env.api();
    deploy_apps(&env, two_apps_json()).await;
    admin
        .conn_put(conn_json("api", "db", "tcp", false))
        .await
        .ok();
    let read = scoped_credential(&env.c, 0, "read").await;
    let infra = scoped_credential(&env.c, 0, "infrastructure").await;
    let reader = env.api_as(&read);
    let rev = admin.revision().await;
    let head = admin.event_head().await;

    assert_eq!(reader.conn_list(None).await.len(), 1);
    reader.conn_get("api->db/tcp").await.ok();
    reader
        .conn_put(conn_json("db", "api", "tcp", false))
        .await
        .expect_error(403, "forbidden");
    reader
        .conn_remove("api->db/tcp")
        .await
        .expect_error(403, "forbidden");
    let infra_v2 = env.api_as(&infra);
    infra_v2
        .get("/v2/connections")
        .await
        .expect_error(403, "forbidden");
    infra_v2
        .conn_put(conn_json("db", "api", "tcp", false))
        .await
        .expect_error(403, "forbidden");
    env.api()
        .with_bearer(None)
        .get("/v2/connections")
        .await
        .expect_error(401, "unauthenticated");
    assert_eq!(
        admin.revision().await,
        rev,
        "a refused write changed the revision"
    );
    assert_eq!(admin.event_head().await, head);
    assert_eq!(admin.conn_list(None).await.len(), 1);
    // Negative control: the admin key can.
    admin
        .conn_put(conn_json("db", "api", "tcp", false))
        .await
        .ok();
    assert_eq!(admin.conn_list(None).await.len(), 2);
    env.shutdown().await;
}

// ═════════════════════════════════════════ effect ═════════════════════════════════════════

/// By default no connection exists: on every machine the materialized policy admits no flow
/// between pods of different apps (any port, either protocol, `metrics_port` included) and
/// admits every flow between pods of one app, on every port and both protocols, across
/// machines. Covers SEC-205 [B] (default denial), COR-077 (same-app traffic).
/// Negative control: the same matrix against a declaration with a connection that does not exist
/// shows disagreements.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn network_default_denies_cross_app_and_allows_same_app() {
    let env = Env::new(5, 3, None).await;
    let apps = vec![
        netapp("web", 8080, Some(9100)),
        netapp("api", 8081, Some(9101)),
        netapp("db", 5432, None),
    ];
    deploy_apps(
        &env,
        vec![
            net_app("web", 8080, Some(9100), 2).build(),
            net_app("api", 8081, Some(9101), 2).build(),
            net_app("db", 5432, None, 2).build(),
        ],
    )
    .await;
    let pods = wait_pods(&env, &[("web", 2), ("api", 2), ("db", 2)], false).await;
    for a in ["web", "api", "db"] {
        let nodes: BTreeSet<usize> = pods.iter().filter(|p| p.app == a).map(|p| p.node).collect();
        assert!(
            nodes.len() >= 2,
            "precondition: {a} spans machines: {nodes:?}"
        );
    }

    let m = settle_matrix(&env, &apps, &[], "no connection").await;
    assert_eq!(
        m.cross_app_allowed, 0,
        "a flow between apps is admitted by default"
    );
    assert!(
        m.cases >= 200,
        "the matrix is not vacuous: {} cases",
        m.cases
    );
    assert!(m.allowed > 0, "same-app flows are admitted");
    assert!(
        m.cross_machine_allowed > 0,
        "same-app flows across machines are admitted"
    );
    // Every machine holds a policy (a machine without one would admit nothing).
    for n in &env.c.nodes {
        assert!(
            policy_of(&env.c, n.idx).is_some(),
            "node {} has no policy",
            n.idx
        );
    }
    // Negative control.
    let pods = pods_at(&env, &["web", "api", "db"]).await;
    let wrong = matrix(&env.c, &pods, &apps, &[link("web", "api", Tcp, false)]);
    assert!(
        !wrong.diffs.is_empty(),
        "the matrix cannot tell a missing connection from an existing one"
    );
    env.shutdown().await;
}

/// A connection opens exactly source to target on the target's declared port and nothing else:
/// not the reverse direction, not `metrics_port`, not another port, not the other protocol, not a
/// third app; `protocol="udp"` and `bidirectional` work; updating and removing close what they
/// should; none of it restarts a pod. Covers SEC-205 [B], COR-208 [B] (connection part), EDGE-204
/// side. The counts are exact: the admitted flows between apps are `source pods x target pods`
/// on one port and one protocol per connection.
/// Negative control: before each commit and after the removal the matrix compared with the
/// connection shows disagreements.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn connection_opens_exactly_source_to_target_on_the_declared_port() {
    let env = Env::new(6, 3, None).await;
    let api = env.api();
    let all = vec![
        netapp("web", 8080, Some(9100)),
        netapp("api", 8081, Some(9101)),
        netapp("db", 5432, None),
        netapp("stat", 8125, None),
        netapp("coord", 7000, None),
        netapp("work", 7000, None),
    ];
    deploy_apps(
        &env,
        vec![
            net_app("web", 8080, Some(9100), 2).build(),
            net_app("api", 8081, Some(9101), 2).build(),
            net_app("db", 5432, None, 1).build(),
            net_app("stat", 8125, None, 1).build(),
            net_app("coord", 7000, None, 2).build(),
            net_app("work", 7000, None, 2).build(),
        ],
    )
    .await;
    let pods = wait_pods(
        &env,
        &[
            ("web", 2),
            ("api", 2),
            ("db", 1),
            ("stat", 1),
            ("coord", 2),
            ("work", 2),
        ],
        false,
    )
    .await;
    let coord_nodes: BTreeSet<usize> = pods
        .iter()
        .filter(|p| p.app == "coord")
        .map(|p| p.node)
        .collect();
    assert!(coord_nodes.len() >= 2, "precondition: coord spans machines");
    let names = ["web", "api", "db", "stat", "coord", "work"];
    let before = live_containers(&env.c, &names);
    let mark = call_mark(&env.c);
    let mut generation = std::collections::BTreeMap::new();
    for n in names {
        generation.insert(n, api.app_status(n).await.ok()["generation"].clone());
    }

    let mut links: Vec<Link> = Vec::new();
    let m = settle_matrix(&env, &all, &links, "baseline").await;
    assert_eq!(m.cross_app_allowed, 0);

    // 1. web -> api over TCP: 2 x 2 flows on 8081/tcp, nothing else.
    api.conn_put(conn_json("web", "api", "tcp", false))
        .await
        .ok();
    links.push(link("web", "api", Tcp, false));
    let m = settle_matrix(&env, &all, &links, "web -> api").await;
    assert_eq!(
        m.cross_app_allowed, 4,
        "web(2) x api(2) on the one declared port"
    );
    // Negative control: compared with the declaration BEFORE the connection, the policy disagrees.
    let stale = matrix(&env.c, &pods_at(&env, &names).await, &all, &links[..0]);
    assert!(
        !stale.diffs.is_empty(),
        "negative control: the detector sees the connection"
    );

    // 2. api -> db over TCP; web -> db stays denied (it is in the matrix as a denied pair).
    api.conn_put(conn_json("api", "db", "tcp", false))
        .await
        .ok();
    links.push(link("api", "db", Tcp, false));
    let m = settle_matrix(&env, &all, &links, "api -> db").await;
    assert_eq!(m.cross_app_allowed, 4 + 2);

    // 3. api -> stat over UDP: the UDP datagram to 8125 only, TCP stays denied.
    api.conn_put(conn_json("api", "stat", "udp", false))
        .await
        .ok();
    links.push(link("api", "stat", Udp, false));
    let m = settle_matrix(&env, &all, &links, "api -> stat/udp").await;
    assert_eq!(m.cross_app_allowed, 4 + 2 + 2);

    // 4. A named bidirectional connection: both sides may initiate, on the one port.
    api.conn_put(
        json!({"source": "coord", "target": "work", "protocol": "tcp",
                        "bidirectional": true, "name": "coord-work"}),
    )
    .await
    .ok();
    links.push(link("coord", "work", Tcp, true));
    let m = settle_matrix(&env, &all, &links, "coord <-> work").await;
    assert_eq!(m.cross_app_allowed, 4 + 2 + 2 + 8);

    // 5. Removal closes exactly what it opened.
    let rm = api.conn_remove("web->api/tcp").await.ok();
    assert_eq!(rm["removed"], true);
    let with_old = links.clone();
    links.remove(0);
    let m = settle_matrix(&env, &all, &links, "web -> api removed").await;
    assert_eq!(m.cross_app_allowed, 2 + 2 + 8);
    let stale = matrix(&env.c, &pods_at(&env, &names).await, &all, &with_old);
    assert!(
        !stale.diffs.is_empty(),
        "negative control: the removed flow is gone"
    );

    // 6. The bidirectional one becomes one-way by an update of the same name.
    api.conn_put(
        json!({"source": "coord", "target": "work", "protocol": "tcp",
                        "bidirectional": false, "name": "coord-work"}),
    )
    .await
    .ok();
    links[2] = link("coord", "work", Tcp, false);
    let m = settle_matrix(&env, &all, &links, "coord -> work one-way").await;
    assert_eq!(m.cross_app_allowed, 2 + 2 + 4);

    // None of it touched a pod (COR-208).
    assert_eq!(
        live_containers(&env.c, &names),
        before,
        "a container changed"
    );
    for n in names {
        assert_eq!(
            disturbed_since(&env.c, mark, n),
            0,
            "the runtime was asked to create, stop or remove a pod of {n}"
        );
        assert_eq!(
            api.app_status(n).await.ok()["generation"],
            generation[n],
            "generation of {n}"
        );
    }
    env.shutdown().await;
}

/// A connection deployed, updated and removed leaves the pods of both apps untouched: the same
/// containers, the same generation, ready pods at the desired count throughout (sampled every
/// 100 ms), no surge pod, and each connection `Change` says `requires_rollout: false`. Covers
/// COR-208 [B], IDM-201. Positive control (same sequence): an image change does replace the
/// containers and raises the generation.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn connection_changes_leave_pods_running() {
    let env = Env::new(7, 1, None).await;
    let api = env.api();
    let dep = dep_id(
        &api.deploy_batch(vec![
            net_app("a", 8080, None, 3).build(),
            net_app("b", 5432, None, 2).build(),
        ])
        .await
        .ok(),
    );
    api.wait_ready(&dep, BIG).await;
    let before = live_containers(&env.c, &["a", "b"]);
    assert_eq!(before.len(), 5, "{before:?}");
    let gen_a = api.app_status("a").await.ok()["generation"].clone();
    let gen_b = api.app_status("b").await.ok()["generation"].clone();
    let mark = call_mark(&env.c);

    // Sample ready pods every 100 ms while the connection changes.
    let sampler_api = api.clone();
    let stop = std::sync::Arc::new(std::sync::atomic::AtomicBool::new(false));
    let flag = stop.clone();
    let sampler = tokio::spawn(async move {
        let mut problems = Vec::new();
        let mut samples = 0u32;
        while !flag.load(std::sync::atomic::Ordering::Relaxed) {
            for (app, want) in [("a", 3u64), ("b", 2u64)] {
                let s = sampler_api.app_status(app).await;
                if s.status != 200 {
                    continue;
                }
                let (ready, running) = (
                    s.json["ready_pods"].as_u64(),
                    s.json["running_pods"].as_u64(),
                );
                if ready != Some(want) || running != Some(want) {
                    problems.push(format!("{app}: {}", s.json));
                }
            }
            samples += 1;
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
        (problems, samples)
    });

    let mut changes = Vec::new();
    changes.push(api.conn_put(conn_json("a", "b", "tcp", false)).await.ok());
    tokio::time::sleep(Duration::from_millis(700)).await;
    changes.push(api.conn_put(conn_json("a", "b", "tcp", true)).await.ok());
    // (the derived ID is the same, so the second is an update of the first)
    tokio::time::sleep(Duration::from_millis(700)).await;
    let rm = api.conn_remove("a->b/tcp").await.ok();
    assert_eq!(rm["removed"], true);
    tokio::time::sleep(Duration::from_millis(700)).await;
    stop.store(true, std::sync::atomic::Ordering::Relaxed);
    let (problems, samples) = sampler.await.expect("sampler");
    assert!(samples >= 15, "the sampler ran {samples} times");
    assert!(
        problems.is_empty(),
        "ready pods left the desired count during a connection change: {problems:?}"
    );
    assert_eq!(changes[0]["action"], "created");
    assert_eq!(changes[1]["action"], "updated");
    for c in &changes {
        for ch in c["changes"].as_array().unwrap() {
            assert_eq!(
                ch["requires_rollout"], false,
                "a connection change never rolls pods: {ch}"
            );
        }
    }
    assert_eq!(
        live_containers(&env.c, &["a", "b"]),
        before,
        "a container changed"
    );
    assert_eq!(api.app_status("a").await.ok()["generation"], gen_a);
    assert_eq!(api.app_status("b").await.ok()["generation"], gen_b);
    assert_eq!(disturbed_since(&env.c, mark, "a"), 0);
    assert_eq!(disturbed_since(&env.c, mark, "b"), 0);

    // Positive control: an image change replaces the pods and raises the generation.
    let dep = dep_id(
        &api.deploy(net_app("b", 5432, None, 2).image("fixture/web:2"))
            .await
            .ok(),
    );
    api.wait_ready(&dep, BIG).await;
    wait_until(LONG, "the old containers of b are gone", || {
        let env = &env;
        let before = &before;
        async move {
            let now = live_containers(&env.c, &["b"]);
            (!now.is_empty() && now.keys().all(|id| !before.contains_key(id))).then_some(())
        }
    })
    .await;
    assert_ne!(api.app_status("b").await.ok()["generation"], gen_b);
    assert!(disturbed_since(&env.c, mark, "b") > 0);
    env.shutdown().await;
}

/// A machine that joins after the connection and pods placed after it are covered: the policy of
/// every machine, the new one included, equals the declared connections once pods land there
/// (scale up of source, target and a third app); removing the connection closes it on all four
/// machines. Covers SEC-205 [B] (a new pod is covered from its first policy; later machines),
/// COR-208. Negative control: the matrix compared with the removed connection disagrees.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn connection_covers_a_later_machine_and_later_pods() {
    let mut env = Env::new(0, 3, None).await;
    let api = env.api();
    let all = vec![
        netapp("a", 8080, Some(9100)),
        netapp("b", 5432, None),
        netapp("c", 8082, None),
    ];
    deploy_apps(
        &env,
        vec![
            net_app("a", 8080, Some(9100), 2).build(),
            net_app("b", 5432, None, 2).build(),
            net_app("c", 8082, None, 2).build(),
        ],
    )
    .await;
    wait_pods(&env, &[("a", 2), ("b", 2), ("c", 2)], false).await;
    api.conn_put(conn_json("a", "b", "tcp", false)).await.ok();
    let mut links = vec![link("a", "b", Tcp, false)];
    let m = settle_matrix(&env, &all, &links, "three machines").await;
    assert_eq!(m.cross_app_allowed, 4);

    // A fourth machine joins; the apps grow onto it.
    let node = env.add_machine().await;
    assert_eq!(node, 3);
    let api = env.api();
    deploy_apps(
        &env,
        vec![
            net_app("a", 8080, Some(9100), 4).build(),
            net_app("b", 5432, None, 4).build(),
            net_app("c", 8082, None, 4).build(),
        ],
    )
    .await;
    let pods = wait_pods(&env, &[("a", 4), ("b", 4), ("c", 4)], false).await;
    for app in ["a", "b", "c"] {
        assert!(
            pods.iter().any(|p| p.app == app && p.node == 3),
            "precondition: a pod of {app} runs on the machine that joined later"
        );
    }
    let m = settle_matrix(&env, &all, &links, "a machine that joined later").await;
    assert_eq!(m.cross_app_allowed, 16, "a(4) x b(4) on one port");
    assert!(policy_of(&env.c, 3).is_some());

    // Pods placed later: the target grows again.
    deploy_apps(
        &env,
        vec![
            net_app("a", 8080, Some(9100), 4).build(),
            net_app("b", 5432, None, 7).build(),
            net_app("c", 8082, None, 4).build(),
        ],
    )
    .await;
    wait_pods(&env, &[("b", 7)], false).await;
    let m = settle_matrix(&env, &all, &links, "pods placed later").await;
    assert_eq!(m.cross_app_allowed, 4 * 7);

    // Removal closes it on every machine.
    api.conn_remove("a->b/tcp").await.ok();
    let old = links.clone();
    links.clear();
    let m = settle_matrix(&env, &all, &links, "removed").await;
    assert_eq!(m.cross_app_allowed, 0);
    let stale = matrix(&env.c, &pods_at(&env, &["a", "b", "c"]).await, &all, &old);
    assert!(!stale.diffs.is_empty(), "negative control");
    env.shutdown().await;
}

/// The source resolves the target's name as the plan says: `<app-id>.internal` holds the app's
/// ready pods on each machine that hosts or is connected to the app, no per-pod names exist, a
/// name resolving grants nothing (the matrix still refuses web -> db), a pod that stops being
/// ready leaves the answer, and the name of a removed app goes. An app resolves its own name and
/// the names of the apps it has a connection to, not the name of any other app. Covers SEC-205 [B]
/// (name lookups), COR-076 (the `.internal` side only; forwarding to the host resolver is not
/// testable here).
/// Negative control: a name that must not resolve to a pod address does not.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn connection_dns_resolves_ready_pods_and_grants_nothing() {
    let env = Env::new(1, 3, None).await;
    let api = env.api();
    let all = vec![
        netapp("web", 8080, None),
        netapp("api", 8081, None),
        netapp("db", 5432, None),
    ];
    deploy_apps(
        &env,
        vec![
            net_app("web", 8080, None, 2).build(),
            net_app("api", 8081, None, 2).build(),
            net_app("db", 5432, None, 2).build(),
        ],
    )
    .await;
    let pods = wait_pods(&env, &[("web", 2), ("api", 2), ("db", 2)], true).await;
    api.conn_put(conn_json("web", "api", "tcp", false))
        .await
        .ok();
    let links = vec![link("web", "api", Tcp, false)];
    settle_matrix(&env, &all, &links, "web -> api").await;

    let ips = |app: &str| -> Vec<std::net::Ipv4Addr> {
        let mut v: Vec<_> = pods
            .iter()
            .filter(|p| p.app == app && p.ready)
            .map(|p| p.ip)
            .collect();
        v.sort();
        v
    };
    // A machine's resolver table covers the apps its view reaches: those it hosts and the other
    // side of a connection that touches them (machine/view.rs). Machines hosting nothing have
    // no table, and the name of an app a machine neither hosts nor is connected to is not in
    // it: an app resolves its own name and the names of the apps it has a connection to, and
    // no other (COR-076, decided rule; asserted below as the exact set of names).
    let mut checked = 0;
    for node in 0..3 {
        let mut reached: std::collections::BTreeSet<&str> = pods
            .iter()
            .filter(|p| p.node == node)
            .map(|p| p.app.as_str())
            .collect();
        if reached.contains("web") || reached.contains("api") {
            reached.extend(["web", "api"]);
        }
        if reached.is_empty() {
            continue;
        }
        checked += 1;
        let until = std::time::Instant::now() + LONG;
        let t = loop {
            let t = dns_table(&env.c, node);
            if reached
                .iter()
                .all(|a| t.contains_key(&format!("{a}.internal")))
            {
                break t;
            }
            assert!(
                std::time::Instant::now() < until,
                "node {node}: the resolver table never listed {reached:?}; last table: {t:?}"
            );
            tokio::time::sleep(Duration::from_millis(100)).await;
        };
        // One name per app, no per-pod names, and a name never holds another app's addresses.
        for (name, got) in &t {
            let app = name.strip_suffix(".internal").unwrap_or(name);
            assert!(
                ["web", "api", "db"].contains(&app),
                "node {node}: {name} is not an app's name"
            );
            assert_eq!(got, &ips(app), "node {node}: {name}");
        }
        let names: std::collections::BTreeSet<&str> = t
            .keys()
            .map(|n| n.strip_suffix(".internal").unwrap_or(n))
            .collect();
        assert_eq!(
            names, reached,
            "node {node}: the names that resolve are its own apps and the apps they connect to"
        );
        for a in &reached {
            assert!(!ips(a).is_empty(), "the pods of {a} had addresses");
        }
        assert!(
            t["api.internal"].iter().all(|ip| !ips("db").contains(ip)),
            "negative control: api.internal does not hold db's addresses"
        );
    }
    assert!(checked >= 2, "at least two machines host pods");
    // Resolution grants nothing: the packet to an app without a connection is refused.
    let m = matrix(
        &env.c,
        &pods_at(&env, &["web", "api", "db"]).await,
        &all,
        &links,
    );
    assert!(m.diffs.is_empty(), "{:?}", m.diffs);
    let web = pods.iter().find(|p| p.app == "web").unwrap();
    let db_ip = ips("db")[0];
    assert!(
        !admits(
            &policy_of(&env.c, web.node).unwrap(),
            web.ip,
            db_ip,
            5432,
            Tcp
        ),
        "web -> db is dropped without a connection"
    );

    // A pod that is not ready leaves the answer; a removed app's name goes.
    let victim = support::v2_secrets_events::running_of(&env.c, "api")
        .into_iter()
        .next()
        .expect("an api container");
    env.c.world.set_healthy(&victim.alloc().unwrap(), false);
    let web_node = web.node;
    wait_until(LONG, "api.internal drops the unready pod", || {
        let env = &env;
        async move {
            (dns_table(&env.c, web_node)
                .get("api.internal")
                .map(Vec::len)
                == Some(1))
            .then_some(())
        }
    })
    .await;
    let db_node = pods.iter().find(|p| p.app == "db").unwrap().node;
    assert!(dns_table(&env.c, db_node).contains_key("db.internal"));
    api.remove_app("db").await.ok();
    wait_until(LONG, "db.internal goes", || {
        let env = &env;
        async move { (!dns_table(&env.c, db_node).contains_key("db.internal")).then_some(()) }
    })
    .await;
    env.shutdown().await;
}

/// The rule sets a machine is told to apply never admit a flow both the old and the new
/// declaration deny and never refuse a flow both allow, through connection creates and
/// removals, scale changes of an unrelated app and a daemon restart (no empty interval): in the
/// whole history of every machine, a never-connected pair is never admitted and a flow once
/// admitted by an unchanged connection and same-app flows stay admitted in every later rule
/// set. Covers SEC-019 (the sequence of rule sets; the atomic `nft -f` swap and a daemon kill
/// under SYN load need real machines), SEC-205. Negative control: the same check on a history
/// with one rule set emptied (flush then add) and on one with a rule for the denied pair finds
/// violations.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn network_policy_history_never_admits_a_denied_flow_or_refuses_an_allowed_one() {
    let mut env = Env::new(2, 3, None).await;
    let api = env.api();
    deploy_apps(
        &env,
        vec![
            net_app("web", 8080, None, 2).build(),
            net_app("api", 8081, None, 2).build(),
            net_app("db", 5432, None, 2).build(),
            net_app("extra", 9000, None, 1).build(),
            net_app("other", 9001, None, 1).build(),
        ],
    )
    .await;
    wait_pods(
        &env,
        &[
            ("web", 2),
            ("api", 2),
            ("db", 2),
            ("extra", 1),
            ("other", 1),
        ],
        false,
    )
    .await;
    let stable = ["web", "api", "db"];
    let pods0 = pods_at(&env, &stable).await;

    api.conn_put(conn_json("web", "api", "tcp", false))
        .await
        .ok();
    api.conn_put(conn_json("api", "db", "tcp", false))
        .await
        .ok();
    for round in 0..4 {
        api.conn_put(conn_json("extra", "other", "tcp", false))
            .await
            .ok();
        deploy_apps(
            &env,
            vec![net_app("extra", 9000, None, 1 + round % 3).build()],
        )
        .await;
        tokio::time::sleep(Duration::from_millis(250)).await;
        api.conn_remove("extra->other/tcp").await.ok();
        tokio::time::sleep(Duration::from_millis(250)).await;
    }
    env.bounce(1).await;
    env.bounce(2).await;
    api.conn_put(conn_json("extra", "other", "tcp", false))
        .await
        .ok();
    let all = vec![
        netapp("web", 8080, None),
        netapp("api", 8081, None),
        netapp("db", 5432, None),
    ];
    let links = vec![
        link("web", "api", Tcp, false),
        link("api", "db", Tcp, false),
    ];
    settle_matrix(&env, &all, &links, "after the churn").await;

    let pods1 = pods_at(&env, &stable).await;
    let key = |v: &[PodAt]| {
        let mut k: Vec<_> = v.iter().map(|p| (p.id.clone(), p.ip, p.node)).collect();
        k.sort();
        k
    };
    assert_eq!(
        key(&pods0),
        key(&pods1),
        "the stable pods moved: the history check needs them still"
    );

    let mut checked = 0usize;
    for node in 0..3 {
        let history = policy_history(&env.c, node);
        assert!(
            history.len() >= 4,
            "node {node}: {} rule sets",
            history.len()
        );
        let problems = history_problems(&history, &pods1, node);
        assert!(problems.is_empty(), "node {node}: {problems:#?}");
        checked += history.len();

        // Negative controls on a copy of the real history.
        let mut flushed = history.clone();
        let last = flushed.len() - 1;
        flushed[last].allow.clear();
        if pods1.iter().any(|p| p.node == node) {
            assert!(
                !history_problems(&flushed, &pods1, node).is_empty(),
                "node {node}: an emptied rule set (flush before add) is not detected"
            );
        }
        let mut leaky = history.clone();
        if let (Some(web), Some(db)) = (
            pods1.iter().find(|p| p.app == "web" && p.node == node),
            pods1.iter().find(|p| p.app == "db"),
        ) {
            leaky[0]
                .allow
                .push(nabedra_container_apps::types::PolicyRule {
                    from: vec![web.ip],
                    to: vec![db.ip],
                    ports: Vec::new(),
                    protocol: Tcp,
                    id: 0,
                });
            assert!(
                !history_problems(&leaky, &pods1, node).is_empty(),
                "node {node}: a rule for a denied pair is not detected"
            );
        }
    }
    assert!(checked >= 12);
    env.shutdown().await;
}

/// Problems in one machine's history of rule sets: (a) a flow of a never-connected pair
/// (`web -> db`, any port, either protocol) admitted in any rule set; (b) a flow that the
/// declarations allow throughout (same-app flows of pods on this machine, `web -> api` and
/// `api -> db` once admitted) refused in a later rule set.
fn history_problems(
    history: &[nabedra_container_apps::types::PolicySet],
    pods: &[PodAt],
    node: usize,
) -> Vec<String> {
    let mut out = Vec::new();
    let local: Vec<&PodAt> = pods.iter().filter(|p| p.node == node).collect();
    for (i, p) in history.iter().enumerate() {
        for s in local.iter().filter(|s| s.app == "web") {
            for d in pods.iter().filter(|d| d.app == "db") {
                for port in [5432u16, 1234, 8080] {
                    for proto in [Tcp, Udp] {
                        if admits(p, s.ip, d.ip, port, proto) {
                            out.push(format!(
                                "rule set {i}: web {} -> db {}:{port}/{proto:?} admitted",
                                s.ip, d.ip
                            ));
                        }
                    }
                }
            }
        }
    }
    // Flows that must stay admitted once they are: (src app, dst app, port).
    let kept = [
        ("web", "web", 1234u16),
        ("api", "api", 1234),
        ("db", "db", 1234),
        ("web", "api", 8081),
        ("api", "db", 5432),
    ];
    for (sa, da, port) in kept {
        for s in local.iter().filter(|s| s.app == sa) {
            for d in pods.iter().filter(|d| d.app == da && d.id != s.id) {
                let first = history
                    .iter()
                    .position(|p| admits(p, s.ip, d.ip, port, Tcp));
                if let Some(first) = first {
                    for (i, p) in history.iter().enumerate().skip(first) {
                        if !admits(p, s.ip, d.ip, port, Tcp) {
                            out.push(format!(
                                "rule set {i}: {sa} {} -> {da} {}:{port} refused after rule set {first} admitted it",
                                s.ip, d.ip
                            ));
                        }
                    }
                }
            }
        }
    }
    out
}

/// After the leader's machine stops and after another machine's daemon restarts, the policy of
/// every surviving machine still equals the declared connections for the pods that run, new
/// connections still deploy through the new leader, and removal still closes them. Covers
/// SEC-205 [B] ("all of it holds after a leader change and a restart of a machine"), FT-025 and
/// SEC-019 only as far as the rule sets go (no voter-less enforcement is observable here).
/// Negative control: the matrix before the leader change disagrees with the declaration made
/// after it.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn connection_policy_holds_after_a_leader_change_and_a_machine_restart() {
    let mut env = Env::new(3, 3, None).await;
    let api = env.api();
    let all = vec![
        netapp("web", 8080, None),
        netapp("api", 8081, None),
        netapp("db", 5432, None),
    ];
    deploy_apps(
        &env,
        vec![
            net_app("web", 8080, None, 2).build(),
            net_app("api", 8081, None, 2).build(),
            net_app("db", 5432, None, 2).build(),
        ],
    )
    .await;
    wait_pods(&env, &[("web", 2), ("api", 2), ("db", 2)], false).await;
    api.conn_put(conn_json("web", "api", "tcp", false))
        .await
        .ok();
    let mut links = vec![link("web", "api", Tcp, false)];
    settle_matrix(&env, &all, &links, "before the leader change").await;

    let leader = env.c.leader().await;
    env.c.kill(leader).await;
    let new_leader = env.c.leader().await;
    assert_ne!(new_leader, leader);
    // The pods of the stopped machine are replaced elsewhere; the policy follows the pods that run.
    wait_until(
        LONG,
        "web and api have two running pods on the machines that are up",
        || {
            let env = &env;
            async move {
                let pods = pods_at(env, &["web", "api", "db"]).await;
                let up = |a: &str| {
                    pods.iter()
                        .filter(|p| p.app == a && env.c.nodes[p.node].up())
                        .count()
                };
                (up("web") >= 2 && up("api") >= 2 && up("db") >= 2).then_some(())
            }
        },
    )
    .await;
    let m = settle_matrix_up(&env, &all, &links, "after the leader change").await;
    assert_eq!(m.cross_app_allowed, 4);

    // A new connection through the new leader's side; a removal.
    let api = env.api();
    api.conn_put(conn_json("api", "db", "tcp", false))
        .await
        .ok();
    let before = links.clone();
    links.push(link("api", "db", Tcp, false));
    settle_matrix_up(
        &env,
        &all,
        &links,
        "a connection deployed after the leader change",
    )
    .await;
    let stale = matrix(
        &env.c,
        &up_pods(&env, &["web", "api", "db"]).await,
        &all,
        &before,
    );
    assert!(!stale.diffs.is_empty(), "negative control");

    // A machine's daemon restarts: its policy comes back and the declaration still holds.
    let survivor = (0..3)
        .find(|i| *i != leader && *i != new_leader)
        .expect("a third machine");
    env.bounce(survivor).await;
    settle_matrix_up(&env, &all, &links, "after a daemon restart").await;
    env.api().conn_remove("web->api/tcp").await.ok();
    links.remove(0);
    settle_matrix_up(&env, &all, &links, "a removal after the restart").await;
    env.shutdown().await;
}

/// The pods that run on machines whose daemon is up.
async fn up_pods(env: &Env, apps: &[&str]) -> Vec<PodAt> {
    pods_at(env, apps)
        .await
        .into_iter()
        .filter(|p| env.c.nodes[p.node].up())
        .collect()
}

/// [`settle_matrix`] over the pods on machines that are up.
async fn settle_matrix_up(env: &Env, apps: &[AppNet], links: &[Link], what: &str) -> Matrix {
    let names: Vec<&str> = apps.iter().map(|a| a.id.as_str()).collect();
    let start = std::time::Instant::now();
    loop {
        let pods = up_pods(env, &names).await;
        let m = matrix(&env.c, &pods, apps, links);
        if m.diffs.is_empty() && !pods.is_empty() {
            tokio::time::sleep(Duration::from_millis(700)).await;
            let again = matrix(&env.c, &up_pods(env, &names).await, apps, links);
            assert!(
                again.diffs.is_empty(),
                "{what}: did not hold: {:#?}",
                again.diffs
            );
            return again;
        }
        if start.elapsed() > LONG {
            panic!(
                "{what}: still disagreeing after {LONG:?}: {:#?}",
                &m.diffs[..m.diffs.len().min(12)]
            );
        }
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
}
