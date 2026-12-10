//! One request id end to end (docs/api/v2.md §1 "Request ID", §5; rubric COR-020): every answer
//! carries `X-Request-Id: req_<32 hex>` and an error repeats it in its body, also when the call
//! is relayed by a controller outside the Raft group to a voter; a request id a client sends is
//! never adopted from a remote caller (only a relayed request from a control-plane machine
//! certificate keeps the id its relaying daemon gave it).
//!
//! The fixture is the one of `v2_local_socket.rs`: three voters, two standbys, one controller
//! outside the Raft group (the "member") and a worker.
//!
//! - `an_error_answered_through_a_member...`: error kinds `unauthenticated`, `forbidden`,
//!   `not_found`, `invalid`, `conflict` and an unknown route, asked through the member's TLS port
//!   with the admin key (a relay), through the member's Unix socket (relayed as the local
//!   operator) and, as the control, through a voter: header and body carry one id, well formed,
//!   and no two answers share one.
//! - `a_request_id_sent_by_a_client...`: a well-formed and a malformed `X-Request-Id` on a failing
//!   and a succeeding call, to a voter and to the member over TLS and the socket: the answer's id
//!   is the daemon's own; the same header sent to the relay path `/peer/v1/admin/...` with the
//!   admin key but no machine certificate, and with a worker's certificate, is not adopted
//!   either. Negative control: with a controller's certificate (what a relaying daemon
//!   presents) the same header IS kept, so the check can see an adopted id.
//!
//! Test ids 206 and 207.
//!
//! Run: `~/nca110/bin/cg test --locked --features integration-faults,legacy-v1 --test v2_request_id`.

mod support;

use nabedra_container_apps::ErrorCode;
use serde_json::{Value, json};
use std::collections::BTreeSet;
use std::net::SocketAddr;
use support::v2::*;
use support::{Admin, Cluster, LONG, NodeOpts, TestNode, wait_until};

const OPERATOR: &str = "X-NCA-Local-Operator";
const MIB: u64 = 1 << 20;

fn small(id: &str) -> Value {
    app_json(id).cpu(0.05).memory(64 * MIB).build()
}

fn known_voters(node: &TestNode) -> Vec<SocketAddr> {
    let node = node.node.as_ref().unwrap();
    node.local
        .get("voters")
        .unwrap()
        .map(|b| serde_json::from_slice(&b).unwrap())
        .unwrap_or_default()
}

struct Fixture {
    c: Cluster,
    member: usize,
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

/// `X-Request-Id` and the body's `request_id` are one well-formed id; returns it.
#[track_caller]
fn one_id(r: &Resp, what: &str) -> String {
    let header = r
        .header("x-request-id")
        .unwrap_or_else(|| panic!("{what}: no X-Request-Id: {}", r.summary()));
    assert!(
        is_request_id(header),
        "{what}: malformed X-Request-Id {header:?}: {}",
        r.summary()
    );
    if let Some(e) = r.error() {
        assert_eq!(
            e.request_id,
            header,
            "{what}: the body has one request id and the header another: {}",
            r.summary()
        );
    }
    header.to_string()
}

// ═════════════════════════════ errors through a member ═════════════════════════════

/// COR-020, v2.md §1, §5: an error that a controller outside the Raft group answers by relaying
/// to a voter (a missing app, an invalid declaration, a stale `If-Match`, a read key that writes,
/// an unknown route, a bad key) has ONE request id: the `request_id` of its body is the
/// `X-Request-Id` of the answer, well formed, through the member's TLS port and through its Unix
/// socket, and no two of the answers share an id. Control: the same calls through a voter
/// (already consistent) and a success through the member (header only, well formed).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn an_error_answered_through_a_member_has_one_request_id_of_every_kind() {
    let fx = fixture(206).await;
    let Fixture {
        mut c,
        member,
        voter,
        key,
        ..
    } = fx;
    let admin_voter = V2::node_tls(&c, voter, Some(&key));
    let via_member = V2::node_tls(&c, member, Some(&key));
    let socket_member = V2::node_local(&c, member);
    let read = admin_voter.create_token("read", None, None).await.value;
    let reader_member = V2::node_tls(&c, member, Some(&read));
    let bad_member = V2::node_tls(&c, member, Some("nca_v1.AAAA.BBBB"));
    let nobody_member = V2::node_tls(&c, member, None);
    admin_voter.deploy(small("known")).await.ok();
    let revision = admin_voter.revision().await;

    let mut ids = BTreeSet::new();
    let mut check = |what: &str, r: &Resp, status: u16, code: &str| {
        let e = r.expect_error(status, code);
        ids.insert(one_id(r, what));
        e
    };

    for (who, v) in [
        ("member TLS", &via_member),
        ("member socket", &socket_member),
        ("voter TLS", &admin_voter),
    ] {
        check(
            &format!("{who}: not_found"),
            &v.get_app("no-such-app").await,
            404,
            "not_found",
        );
        check(
            &format!("{who}: not_found on an action"),
            &v.app_action("no-such-app", "stop").await,
            404,
            "not_found",
        );
        let e = check(
            &format!("{who}: invalid"),
            &v.deploy(
                json!({"id": "bad-app", "pod_spec": {"image": "fixture/web:1", "cpu": -1,
                             "memory": 1}}),
            )
            .await,
            400,
            "invalid",
        );
        assert!(
            e.path.is_some(),
            "{who}: an invalid declaration names a path: {e:?}"
        );
        check(
            &format!("{who}: invalid id"),
            &v.deploy(
                json!({"id": "Not_A_Label", "pod_spec": {"image": "fixture/web:1",
                             "cpu": 0.1, "memory": 134217728}}),
            )
            .await,
            400,
            "invalid",
        );
        check(
            &format!("{who}: conflict"),
            &v.call("PUT", "/v2/apps/known")
                .if_match(revision + 1000)
                .json(small("known"))
                .send()
                .await,
            409,
            "conflict",
        );
        check(
            &format!("{who}: unknown route"),
            &v.get("/v2/no-such-collection").await,
            404,
            "not_found",
        );
    }
    // Refused at the member before or after the relay.
    check(
        "forbidden",
        &reader_member
            .put("/v2/secrets/nope", json!({"value": "x"}))
            .await,
        403,
        "forbidden",
    );
    check(
        "unauthenticated (bad key)",
        &bad_member.get("/v2/apps").await,
        401,
        "unauthenticated",
    );
    check(
        "unauthenticated (no key)",
        &nobody_member.get("/v2/apps").await,
        401,
        "unauthenticated",
    );
    // A success through the member: the header, well formed (control).
    let ok = via_member.get("/v2/apps").await;
    assert_eq!(ok.status, 200, "{}", ok.summary());
    ids.insert(one_id(&ok, "success through the member"));

    // 3 x 6 + 3 errors and one success: every id is its own.
    assert_eq!(ids.len(), 3 * 6 + 3 + 1, "request ids repeat: {ids:?}");
    c.shutdown_all().await;
}

// ═════════════════════════════ ids a client sends ═════════════════════════════

/// COR-020, v2.md §1: a client never chooses its request id. `X-Request-Id` sent with a failing
/// and with a succeeding call, well formed (`req_` and 32 hex) or not, to a voter and to the
/// member over TLS and over the socket, is answered with the daemon's own id (never the sent
/// one; an error body agrees with its header); the same header sent to the relay path
/// `/peer/v1/admin/...` by a remote caller with the admin key and no machine certificate, and
/// with a worker's certificate, is not adopted either. Negative control: with a controller's
/// certificate (the relaying daemon's own) and the operator header on the relay path, the sent id
/// IS the one the answer carries.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_request_id_sent_by_a_client_is_not_adopted_from_a_remote_caller() {
    let fx = fixture(207).await;
    let Fixture {
        mut c,
        member,
        voter,
        worker,
        key,
    } = fx;
    let sent_good = format!("req_{}", "ab".repeat(16));
    let sent_bad = "not-a-request-id";
    let clients = [
        ("voter TLS", V2::node_tls(&c, voter, Some(&key))),
        ("member TLS", V2::node_tls(&c, member, Some(&key))),
        ("member socket", V2::node_local(&c, member)),
        ("voter socket", V2::node_local(&c, voter)),
    ];
    for sent in [sent_good.as_str(), sent_bad] {
        for (who, v) in &clients {
            let fail = v
                .call("GET", "/v2/apps/no-such-app")
                .header("X-Request-Id", sent)
                .send()
                .await;
            fail.expect_error(404, "not_found");
            let id = one_id(&fail, who);
            assert_ne!(
                id, sent,
                "{who}: the client's request id {sent:?} was adopted"
            );
            let ok = v
                .call("GET", "/v2/apps")
                .header("X-Request-Id", sent)
                .send()
                .await;
            assert_eq!(ok.status, 200, "{who}: {}", ok.summary());
            assert_ne!(
                one_id(&ok, who),
                sent,
                "{who}: the client's request id was echoed on a success"
            );
        }
    }

    // The relay path, by a remote caller without a machine certificate.
    let relay = "/peer/v1/admin/v2/apps/no-such-app";
    for node in [voter, member] {
        let r = V2::node_tls(&c, node, Some(&key))
            .call("GET", relay)
            .header("X-Request-Id", &sent_good)
            .header(OPERATOR, "1")
            .send()
            .await;
        let id = one_id(&r, "relay path without a certificate");
        assert_ne!(
            id,
            sent_good,
            "a remote caller chose its request id on the relay path: {}",
            r.summary()
        );
        assert!(r.status >= 400, "{}", r.summary());
    }
    // With certificates: what the error message carries is `(request <id>)`.
    let cert = |i: usize| {
        let id = &c.nodes[i].cluster().identity;
        Admin::tls_with_cert(
            c.nodes[voter].advertise(),
            &id.cert.cert_pem,
            &id.cert.key_pem,
        )
    };
    let headers = [("X-Request-Id", sent_good.as_str()), (OPERATOR, "1")];
    let by_worker = cert(worker)
        .client
        .request::<Value>("GET", relay, None, &headers)
        .await
        .expect_err("a worker's certificate used the relay path");
    assert_eq!(by_worker.code, ErrorCode::Forbidden, "{by_worker}");
    assert!(
        !by_worker.message.contains(&sent_good),
        "a worker's certificate chose the request id: {}",
        by_worker.message
    );
    assert!(
        by_worker.message.contains("(request req_"),
        "the refusal carries its own request id: {}",
        by_worker.message
    );
    let by_controller = cert(member)
        .client
        .request::<Value>("GET", relay, None, &headers)
        .await
        .expect_err("no such app");
    assert_eq!(by_controller.code, ErrorCode::NotFound, "{by_controller}");
    assert!(
        by_controller
            .message
            .contains(&format!("(request {sent_good})")),
        "control: a relaying controller's id is kept, so the check can see an adopted one: {}",
        by_controller.message
    );
    c.shutdown_all().await;
}
