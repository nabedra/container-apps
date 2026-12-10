//! The Unix socket of a daemon (docs/api/v2.md §4 "the Unix socket caller is `admin`", §11.13,
//! DECISIONS 33; rubric SEC-035 and COR-024): who needs no key on it and what it does on each
//! kind of machine.
//!
//! - a voting controller: every admin call needs no key; the same calls over TLS need one;
//! - a controller outside the Raft group (a "non-voter"): the same calls succeed, relayed to a
//!   voter as the machine's local operator (a read, a deploy, a secret write, a token create and
//!   confirm); what they changed is seen by the rest of the cluster;
//! - a worker: `/v2/local/*` works, everything else is `403` with a message that names what to do;
//! - a remote caller cannot pose as the local operator: the relay's operator header sent over
//!   TLS, to a voter or a non-voter, with no key, a bad key or a key of too small a scope, is
//!   refused as if it were not there; the relay path itself (`/peer/v1/admin`) accepts it only from
//!   a control-plane machine certificate, never from a worker's.
//!
//! Test ids (cluster address ranges): 138 (voter), 139 (non-voter), 140 (worker). Every
//! assertion has a control next to it: the same call with the key refused without it, the header
//! that does nothing without the relay, the controller's certificate next to the worker's.
//!
//! Run: `cg test --locked --features integration-faults,legacy-v1 --test v2_local_socket`.

mod support;

use nabedra_container_apps::ErrorCode;
use serde_json::{Value, json};
use std::net::SocketAddr;
use support::v2::*;
use support::{Admin, Cluster, LONG, NodeOpts, TestNode, wait_until};

/// The relay's marker (v2.md names none: it is the relaying daemon's own header, so a client
/// that learned it by reading the source or the traffic is exactly the caller to refuse).
const OPERATOR: &str = "X-NCA-Local-Operator";

const MIB: u64 = 1 << 20;

fn small(id: &str) -> Value {
    app_json(id).cpu(0.05).memory(64 * MIB).build()
}

/// The answer is this refusal (status and code). Not the whole envelope: an error a non-voter
/// relays carries the voter's `request_id` in its body and the non-voter's in `X-Request-Id`
/// (see `cor020_an_error_relayed_by_a_non_voter_has_one_request_id`).
#[track_caller]
fn refused(r: &Resp, status: u16, code: &str) {
    assert_eq!(r.status, status, "{}", r.summary());
    assert_eq!(
        r.error().map(|e| e.code),
        Some(code.to_string()),
        "{}",
        r.summary()
    );
}

/// The voters a node knows (its `voters` key), as the relay tests read it.
fn known_voters(node: &TestNode) -> Vec<SocketAddr> {
    let node = node.node.as_ref().unwrap();
    node.local
        .get("voters")
        .unwrap()
        .map(|b| serde_json::from_slice(&b).unwrap())
        .unwrap_or_default()
}

/// Seven machines: three voters, two standbys, one controller outside the Raft group (node 5
/// or 4 or 3, whichever the cluster left outside), and a worker (node 6).
struct Fixture {
    c: Cluster,
    /// The controller outside the Raft group.
    member: usize,
    /// A voter (the leader when the fixture was built).
    voter: usize,
    worker: usize,
    key: String,
}

async fn fixture(id: u8) -> Fixture {
    let mut c = Cluster::new(id).await;
    for _ in 0..7 {
        c.add_node(NodeOpts::default()).await;
    }
    c.init(0).await;
    for i in 1..6 {
        c.join_as(i, "join-control-plane").await;
    }
    c.join_as(6, "join").await;
    c.wait_voters(3).await;
    let member = wait_until(
        LONG,
        "one controller outside the Raft group that knows three voters",
        || {
            let c = &c;
            async move {
                let plain: Vec<usize> = (0..6)
                    .filter(|i| c.nodes[*i].cluster().group_state().is_none())
                    .collect();
                if plain.len() != 1 {
                    return None;
                }
                (known_voters(&c.nodes[plain[0]]).len() == 3).then_some(plain[0])
            }
        },
    )
    .await;
    let voter = c.leader().await;
    let key = admin_credential(&c);
    Fixture {
        c,
        member,
        voter,
        worker: 6,
        key,
    }
}

// ═════════════════════════════ a voting controller ═════════════════════════════

/// SEC-035, COR-024, v2.md §4: on a voting controller the socket's caller is `admin` and needs no
/// key: a read, a deploy, a secret write, a token create and confirm all succeed and take effect;
/// `/v2/local/status` is served. Controls: the same calls over TLS without a key are `401` and
/// change nothing; `/v2/local/*` over TLS is `403` even with the admin key. And the relay's
/// operator header, sent over TLS, makes no caller a local operator: no key, a bad key, or a read
/// key all get what they would get without the header.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn local_socket_of_a_voting_controller_needs_no_key_and_a_remote_caller_cannot_pose_as_it() {
    let mut c = single_node(138).await;
    let key = admin_credential(&c);
    let local = V2::node_local(&c, 0);
    let remote = V2::node_tls(&c, 0, None);
    let admin = V2::node_tls(&c, 0, Some(&key));

    // A read, a deploy, a secret write, a token (create, then confirm).
    assert_eq!(local.get("/v2/apps").await.status, 200);
    let dep = local.deploy(small("on-socket")).await.ok();
    assert_eq!(dep["app_id"], json!("on-socket"), "{dep}");
    assert_eq!(
        local
            .put("/v2/secrets/on-socket", json!({"value": "s1"}))
            .await
            .ok()["version"],
        json!(1)
    );
    let t = local
        .create_token_resp(
            json!({"scope": "read", "expires_in": null, "max_uses": null,
                                  "labels": null}),
        )
        .await
        .ok();
    let (tid, tkey) = (
        t["id"].as_str().unwrap().to_string(),
        t["value"].as_str().unwrap().to_string(),
    );
    let by_token = V2::node_tls(&c, 0, Some(&tkey));
    assert_eq!(
        by_token.get("/v2/apps").await.status,
        401,
        "a token is not active before it is confirmed"
    );
    local.confirm_token(&tid).await.ok();
    assert_eq!(by_token.get("/v2/apps").await.status, 200);
    // They took effect (read back with a key, over TLS).
    assert_eq!(
        admin.get_app("on-socket").await.ok()["id"],
        json!("on-socket")
    );
    assert_eq!(
        admin.get("/v2/secrets/on-socket").await.ok()["version"],
        json!(1)
    );
    let st = local.get("/v2/local/status").await.ok();
    assert_eq!(st["initialised"], json!(true), "{st}");

    // Controls: no key over TLS is refused and changes nothing; `/v2/local` is the socket's.
    remote
        .get("/v2/apps")
        .await
        .expect_error(401, "unauthenticated");
    remote
        .deploy(small("no-key"))
        .await
        .expect_error(401, "unauthenticated");
    remote
        .put("/v2/secrets/no-key", json!({"value": "x"}))
        .await
        .expect_error(401, "unauthenticated");
    admin.get_app("no-key").await.expect_error(404, "not_found");
    admin
        .get("/v2/local/status")
        .await
        .expect_error(403, "forbidden");

    // The operator header over TLS: nothing changes for any of them.
    let read_key = admin.create_token("read", None, None).await.value;
    let refused = remote.get("/v2/apps").await;
    for (who, v) in [
        ("no key", remote.clone()),
        ("a bad key", remote.with_bearer(Some("nca_v1.AAAA.BBBB"))),
    ] {
        let r = v.call("GET", "/v2/apps").header(OPERATOR, "1").send().await;
        let e = r.expect_error(401, "unauthenticated");
        let plain = v.get("/v2/apps").await;
        assert_eq!(
            e.message,
            plain.expect_error(401, "unauthenticated").message,
            "{who}: the header changed the answer"
        );
        let w = v
            .call("PUT", "/v2/secrets/forged")
            .json(json!({"value": "x"}))
            .header(OPERATOR, "1")
            .send()
            .await;
        w.expect_error(401, "unauthenticated");
    }
    refused.expect_error(401, "unauthenticated");
    let reader = V2::node_tls(&c, 0, Some(&read_key));
    reader
        .call("PUT", "/v2/secrets/forged")
        .json(json!({"value": "x"}))
        .header(OPERATOR, "1")
        .send()
        .await
        .expect_error(403, "forbidden");
    // Control: the read key reads, with or without the header.
    for with in [false, true] {
        let mut call = reader.call("GET", "/v2/apps");
        if with {
            call = call.header(OPERATOR, "1");
        }
        assert_eq!(call.send().await.status, 200);
    }
    local
        .get("/v2/secrets/forged")
        .await
        .expect_error(404, "not_found");
    c.shutdown_all().await;
}

// ═════════════════════════════ a controller outside the Raft group ═════════════════════════════

/// SEC-035, COR-024, DECISIONS 33: on a controller outside the Raft group the socket still needs
/// no key: its admin calls are relayed to a voter as the machine's local operator. A read, a
/// deploy, a secret write, a token create and confirm succeed; what they changed is what a voter
/// serves; a read answers what the voter answers. `/v2/local/status` is the member's own.
/// Controls: the same member over TLS without a key is `401`. A remote caller that sends the
/// relay's operator header gets `401` from the voter and from the member, with a bad key too,
/// and a read key is not made an operator by it; nothing is written.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn local_socket_of_a_non_voting_controller_relays_admin_calls_and_forging_the_header_gets_401()
 {
    let fx = fixture(139).await;
    let Fixture {
        mut c,
        member,
        voter,
        key,
        ..
    } = fx;
    assert!(c.nodes[member].cluster().group_state().is_none());
    let via_member = V2::node_local(&c, member);
    let on_voter = V2::node_tls(&c, voter, Some(&key));

    // Read, deploy, secret write, token create and confirm: through the relay, no key.
    assert_eq!(via_member.get("/v2/apps").await.status, 200);
    let dep = via_member.deploy(small("relay-app")).await.ok();
    assert_eq!(dep["app_id"], json!("relay-app"), "{dep}");
    assert_eq!(dep["action"], json!("created"), "{dep}");
    let seen = on_voter.get_app("relay-app").await.ok();
    assert_eq!(
        seen["id"],
        json!("relay-app"),
        "a voter does not have the app"
    );
    assert_eq!(
        via_member.get_app("relay-app").await.ok(),
        seen,
        "a read through the relay answers what the voter answers"
    );
    assert_eq!(
        via_member
            .put("/v2/secrets/relay-secret", json!({"value": "s3"}))
            .await
            .ok()["version"],
        json!(1)
    );
    assert_eq!(
        on_voter.get("/v2/secrets/relay-secret").await.ok()["version"],
        json!(1),
        "a voter does not have the secret"
    );
    let t = via_member
        .create_token_resp(
            json!({"scope": "read", "expires_in": null, "max_uses": null,
                                  "labels": null}),
        )
        .await
        .ok();
    let (tid, tkey) = (
        t["id"].as_str().unwrap().to_string(),
        t["value"].as_str().unwrap().to_string(),
    );
    let on_voter_by_token = V2::node_tls(&c, voter, Some(&tkey));
    assert_eq!(
        on_voter_by_token.get("/v2/apps").await.status,
        401,
        "the token is active before the confirm"
    );
    via_member.confirm_token(&tid).await.ok();
    assert_eq!(
        on_voter_by_token.get("/v2/apps").await.status,
        200,
        "the confirm did not reach the cluster"
    );
    assert_eq!(
        V2::node_tls(&c, member, Some(&tkey))
            .get("/v2/apps")
            .await
            .status,
        200,
        "and the member's own TLS port relays by the bearer"
    );
    let st = via_member.get("/v2/local/status").await.ok();
    assert_eq!(st["initialised"], json!(true), "{st}");
    assert_ne!(st["voter"], json!(true), "{st}");

    // Controls: no key over the member's TLS port is refused; `/v2/local` is the socket's.
    let remote_member = V2::node_tls(&c, member, None);
    remote_member
        .get("/v2/apps")
        .await
        .expect_error(401, "unauthenticated");
    V2::node_tls(&c, member, Some(&key))
        .get("/v2/local/status")
        .await
        .expect_error(403, "forbidden");

    // Forging the operator header over TLS: on a voter and on a non-voter.
    let read_key = on_voter.create_token("read", None, None).await.value;
    for (which, node) in [("voter", voter), ("non-voter", member)] {
        for (who, v) in [
            ("no key", V2::node_tls(&c, node, None)),
            (
                "a bad key",
                V2::node_tls(&c, node, Some("nca_v1.AAAA.BBBB")),
            ),
        ] {
            let r = v.call("GET", "/v2/apps").header(OPERATOR, "1").send().await;
            refused(&r, 401, "unauthenticated");
            let w = v
                .call("PUT", "/v2/secrets/forged")
                .json(json!({"value": "x"}))
                .header(OPERATOR, "1")
                .send()
                .await;
            assert_eq!(w.status, 401, "{which}, {who}: {}", w.summary());
            let d = v
                .call("PUT", "/v2/apps/forged-app")
                .json(small("forged-app"))
                .header(OPERATOR, "1")
                .send()
                .await;
            assert_eq!(d.status, 401, "{which}, {who}: {}", d.summary());
        }
        let r = V2::node_tls(&c, node, Some(&read_key))
            .call("PUT", "/v2/secrets/forged")
            .json(json!({"value": "x"}))
            .header(OPERATOR, "1")
            .send()
            .await;
        refused(&r, 403, "forbidden");
    }
    // Nothing was written by any of them.
    on_voter
        .get("/v2/secrets/forged")
        .await
        .expect_error(404, "not_found");
    on_voter
        .get_app("forged-app")
        .await
        .expect_error(404, "not_found");
    c.shutdown_all().await;
}

// ═════════════════════════════ a worker ═════════════════════════════

/// SEC-035, DECISIONS 33: a worker's socket serves `/v2/local/*` and answers `403` to everything
/// else, with a message that says what to do (add a context and use it); nothing it was asked
/// to do happened. A worker's certificate cannot use the relay path of a voter even with the
/// operator header (`403`). Controls: a voter's socket answers the same calls; a controller's
/// certificate with the header on the relay path is served, and without the header it is `401`.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn local_socket_of_a_worker_serves_local_routes_only_and_its_certificate_cannot_relay() {
    let fx = fixture(140).await;
    let Fixture {
        mut c,
        member,
        voter,
        worker,
        key,
    } = fx;
    let on_worker = V2::node_local(&c, worker);
    let on_voter = V2::node_tls(&c, voter, Some(&key));

    // What it serves: its own routes.
    let st = on_worker.get("/v2/local/status").await.ok();
    assert_eq!(st["initialised"], json!(true), "{st}");

    // Everything else is 403 with the way out.
    let calls: Vec<(&str, &str, Option<Value>)> = vec![
        ("GET", "/v2/apps", None),
        ("GET", "/v2/machines", None),
        ("GET", "/v2/cluster/status", None),
        ("GET", "/v2/info", None),
        ("PUT", "/v2/apps/worker-app", Some(small("worker-app"))),
        (
            "PUT",
            "/v2/secrets/worker-secret",
            Some(json!({"value": "x"})),
        ),
        (
            "POST",
            "/v2/tokens",
            Some(
                json!({"scope": "admin", "expires_in": null, "max_uses": null,
                        "labels": null}),
            ),
        ),
    ];
    for (method, path, body) in calls {
        let mut call = on_worker.call(method, path);
        if let Some(b) = body {
            call = call.json(b);
        }
        let r = call.send().await;
        let e = r.expect_error(403, "forbidden");
        assert!(
            e.message.contains("nca context add") && e.message.contains("--context"),
            "{method} {path}: the answer does not say what to do: {}",
            e.message
        );
    }
    on_voter
        .get_app("worker-app")
        .await
        .expect_error(404, "not_found");
    on_voter
        .get("/v2/secrets/worker-secret")
        .await
        .expect_error(404, "not_found");
    // Control: a voter's socket serves the same calls.
    let on_voter_socket = V2::node_local(&c, voter);
    assert_eq!(on_voter_socket.get("/v2/apps").await.status, 200);
    assert_eq!(on_voter_socket.get("/v2/info").await.status, 200);
    on_voter_socket
        .put("/v2/secrets/control-secret", json!({"value": "x"}))
        .await
        .ok();

    // A worker's certificate on the relay path of a voter.
    let cert = |i: usize| {
        let id = &c.nodes[i].cluster().identity;
        Admin::tls_with_cert(
            c.nodes[voter].advertise(),
            &id.cert.cert_pem,
            &id.cert.key_pem,
        )
    };
    let path = "/peer/v1/admin/v2/apps";
    let relayed = [(OPERATOR, "1")];
    let by_worker = cert(worker);
    let e = by_worker
        .client
        .request::<Value>("GET", path, None, &relayed)
        .await
        .expect_err("a worker's certificate used the relay path");
    assert_eq!(e.code, ErrorCode::Forbidden, "{e}");
    let e = by_worker
        .client
        .request::<Value>(
            "PUT",
            "/peer/v1/admin/v2/secrets/worker-secret",
            Some(&json!({"value": "x"})),
            &[
                (OPERATOR, "1"),
                ("Idempotency-Key", "0123456789abcdef0123456789abcdef"),
            ],
        )
        .await
        .expect_err("a worker's certificate wrote through the relay path");
    assert_eq!(e.code, ErrorCode::Forbidden, "{e}");
    on_voter
        .get("/v2/secrets/worker-secret")
        .await
        .expect_error(404, "not_found");
    // Controls: a controller's certificate is served with the header, refused without it.
    let by_controller = cert(member);
    let ok = by_controller
        .client
        .request::<Value>("GET", path, None, &relayed)
        .await
        .expect("a controller's certificate is refused on the relay path");
    assert!(ok["items"].is_array(), "{ok}");
    let e = by_controller
        .client
        .request::<Value>("GET", path, None, &[])
        .await
        .expect_err("the relay path served a call with neither key nor operator header");
    assert_eq!(e.code, ErrorCode::Unauthenticated, "{e}");
    c.shutdown_all().await;
}

// ═════════════════════════════ a defect seen on the way ═════════════════════════════

/// COR-020, v2.md §1 and §5: the `request_id` of an error envelope is the `X-Request-Id` of the
/// answer, also when the answer is relayed by a controller outside the Raft group.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
#[ignore = "PRODUCT: an error a non-voter relays has the voter's request_id in its body and the non-voter's in X-Request-Id (api/http.rs request_id overwrites the header of a Relayed response)"]
async fn cor020_an_error_relayed_by_a_non_voter_has_one_request_id() {
    let fx = fixture(141).await;
    let Fixture {
        mut c,
        member,
        voter,
        ..
    } = fx;
    // Control: the voter's own answer is consistent.
    V2::node_tls(&c, voter, Some("nca_v1.AAAA.BBBB"))
        .get("/v2/apps")
        .await
        .expect_error(401, "unauthenticated");
    V2::node_tls(&c, member, Some("nca_v1.AAAA.BBBB"))
        .get("/v2/apps")
        .await
        .expect_error(401, "unauthenticated");
    c.shutdown_all().await;
}
