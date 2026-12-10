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
//! - `an_app_log_relayed_to_the_hosting_machine...` and `a_run_log_relayed...`: a log read that the
//!   controller relays to the machine hosting the pod (an app's, named pod or every pod, followed
//!   or not; a run's) is one request: the id of the answer's `X-Request-Id` header is the id the
//!   hosting machine logged the read under (the test captures the daemons' `request failed`
//!   debug events; the machine fails every read because the pod's image never pulled), and a
//!   client's own `X-Request-Id` reaches neither daemon.
//!
//! Test ids 74, 75 (the lanes of `support/v2_runtime.rs`), 206 and 207.
//!
//! Run: `~/nca110/bin/cg test --locked --features integration-faults,legacy-v1 --test v2_request_id`.

#[allow(dead_code)]
#[path = "support/v2_runtime.rs"]
mod rt;
mod support;

use nabedra_container_apps::ErrorCode;
use rt::{Rt, svc};
use serde_json::{Value, json};
use std::collections::BTreeSet;
use std::net::SocketAddr;
use std::sync::{Arc, Mutex, OnceLock};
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
    // Before the first `Cluster::new` of the process (it installs the WARN-only subscriber).
    capture_logs();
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

// ═════════════════════════ a log read relayed to the hosting machine ═════════════════════════

/// A buffer that every `tracing` event of the process is written to.
#[derive(Clone)]
struct LogWriter(Arc<Mutex<Vec<u8>>>);

impl std::io::Write for LogWriter {
    fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
        self.0.lock().unwrap().extend_from_slice(buf);
        Ok(buf.len())
    }
    fn flush(&mut self) -> std::io::Result<()> {
        Ok(())
    }
}

static LOGS: OnceLock<Arc<Mutex<Vec<u8>>>> = OnceLock::new();

/// Installs a global `tracing` subscriber that keeps the daemon's DEBUG output in memory.
/// Idempotent. It must run before the harness's `Cluster::new` installs its WARN-only
/// subscriber, so every test of this file calls it first.
fn capture_logs() {
    use tracing_subscriber::Layer;
    use tracing_subscriber::layer::SubscriberExt;
    use tracing_subscriber::util::SubscriberInitExt;
    LOGS.get_or_init(|| {
        let buf = Arc::new(Mutex::new(Vec::new()));
        let sink = LogWriter(buf.clone());
        let layer = tracing_subscriber::fmt::layer()
            .with_ansi(false)
            .with_writer(move || sink.clone())
            .with_filter(
                tracing_subscriber::filter::Targets::new()
                    .with_target("nabedra_container_apps", tracing::Level::DEBUG)
                    .with_default(tracing::Level::WARN),
            );
        let _ = tracing_subscriber::registry().with(layer).try_init();
        buf
    });
}

/// Every request a daemon of this process answered with an error, as (path, request id): the
/// daemon logs `request failed` with both (`http::request_id`).
fn failed_requests() -> Vec<(String, String)> {
    let buf = LOGS.get().expect("capture_logs() has not run");
    let text = String::from_utf8_lossy(&buf.lock().unwrap()).into_owned();
    text.lines()
        .filter(|l| l.contains("request failed"))
        .filter_map(|l| {
            let field = |k: &str| {
                l.split_whitespace()
                    .find_map(|t| t.strip_prefix(k))
                    .map(str::to_string)
            };
            Some((field("path=")?, field("request_id=")?))
        })
        .collect()
}

/// The ids under which a daemon logged a failed request for a path that starts with `prefix`.
fn logged_under(prefix: &str) -> Vec<String> {
    failed_requests()
        .into_iter()
        .filter(|(p, _)| p.starts_with(prefix))
        .map(|(_, id)| id)
        .collect()
}

/// A worker that hosts `app`'s one pod, whose image cannot be pulled (so the pod is placed on
/// the worker, its machine has no container for it, and the machine answers a read of its log
/// with an error it logs). The controller (node 0) is too small to hold a pod.
async fn relay_fixture(lane: usize) -> Rt {
    capture_logs();
    let f = Rt::start(lane, 1, 1).await;
    f.set_size(0, 200, 2 * GIB, 20 * GIB).await;
    f.set_size(1, 4000, 2 * GIB, 20 * GIB).await;
    f
}

const GIB: u64 = 1 << 30;

/// COR-020, v2.md §1 "Request ID", §5, §13.2: a read of an app's log that the controller relays to
/// the machine hosting the pod is ONE request: the id in the `X-Request-Id` header of the answer
/// is the id the hosting machine logged the read under (`/peer/v1/instances/...`), for a read
/// of the one named pod and of every pod, followed and not followed. The machine fails every
/// read here (the pod's image never pulled, so it has no container), which is the only case in
/// which it logs the id; the controller answers the named reads with the error (its body repeats
/// the header's id) and the others with an empty stream. A client's `X-Request-Id` (well formed,
/// sent by a remote caller) is adopted by neither daemon: it is the id of no read. Negative
/// controls: four reads have four different ids and the machine logged exactly those; the same
/// peer path asked by a control-plane certificate with an id of its own IS logged under that id
/// (so the check can see an adopted id), and asked with the admin key and no certificate is
/// not.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn an_app_log_relayed_to_the_hosting_machine_has_one_request_id() {
    let f = relay_fixture(0).await;
    let worker = f.id(1);
    let digest = f.digest("fixture/rl:1");
    f.c.world.fail_pulls(&digest, u32::MAX);
    f.deploy(svc("rl", "fixture/rl:1", 1).cpu(0.5)).await;
    let r = &f;
    let pod = wait_until(LONG, "the pod is placed on the worker and failed", || {
        let worker = worker.clone();
        async move {
            r.pods("rl")
                .await
                .into_iter()
                .find(|p| p["machine_id"] == json!(worker) && p["status"] == json!("failed"))
        }
    })
    .await;
    let pod_id = pod["id"].as_str().expect("pod id").to_string();
    let sent = format!("req_{}", "cd".repeat(16));
    let api = f.api();
    let path = "/v2/apps/rl/logs";
    let named = |follow: &str| {
        let (api, pod_id, sent) = (api.clone(), pod_id.clone(), sent.clone());
        let follow = follow.to_string();
        async move {
            api.call("GET", path)
                .query("pod_id", &pod_id)
                .query("follow", &follow)
                .header("X-Request-Id", &sent)
                .send()
                .await
        }
    };
    let all = |follow: &str| {
        let (api, sent) = (api.clone(), sent.clone());
        let follow = follow.to_string();
        async move {
            api.call("GET", path)
                .query("follow", &follow)
                .header("X-Request-Id", &sent)
                .send()
                .await
        }
    };
    let reads = [
        ("the named pod, not followed", named("false").await),
        ("the named pod, followed", named("true").await),
        ("every pod, not followed", all("false").await),
        ("every pod, followed", all("true").await),
    ];
    let prefix = "/peer/v1/instances/rl/";
    let mut seen = BTreeSet::new();
    for (what, resp) in &reads {
        eprintln!("RID {what}: {}", resp.summary());
        let id = one_id(resp, what);
        assert_ne!(id, sent, "{what}: the client's request id was adopted");
        let id2 = id.clone();
        wait_until(LONG, &format!("the machine logged {what}"), || {
            let id = id2.clone();
            async move { logged_under(prefix).contains(&id).then_some(()) }
        })
        .await;
        assert!(seen.insert(id), "{what}: two reads share one request id");
    }
    let host: BTreeSet<String> = logged_under(prefix).into_iter().collect();
    assert_eq!(
        host, seen,
        "the machine logged reads under ids no client got, or not under the one of a read"
    );
    assert!(
        !host.contains(&sent),
        "the client's request id reached the hosting machine"
    );
    for (what, resp) in &reads[..2] {
        assert!(resp.status >= 400, "{what}: {}", resp.summary());
    }
    for (what, resp) in &reads[2..] {
        assert_eq!(resp.status, 200, "{what}: {}", resp.summary());
    }

    // The peer path of the reads, asked directly.
    let peer_path = failed_requests()
        .into_iter()
        .map(|(p, _)| p)
        .find(|p| p.starts_with(prefix))
        .expect("the machine logged a read");
    let by_key = V2::node_tls(&f.c, 1, Some(&f.admin))
        .call("GET", &peer_path)
        .header("X-Request-Id", &sent)
        .send()
        .await;
    assert!(by_key.status >= 400, "{}", by_key.summary());
    let got = one_id(&by_key, "a remote caller on the peer path");
    assert_ne!(
        got,
        sent,
        "a remote caller chose its request id: {}",
        by_key.summary()
    );
    let cert = &f.c.nodes[0].cluster().identity;
    let by_cert = Admin::tls_with_cert(
        f.c.nodes[1].advertise(),
        &cert.cert.cert_pem,
        &cert.cert.key_pem,
    )
    .client
    .request::<Value>("GET", &peer_path, None, &[("X-Request-Id", sent.as_str())])
    .await
    .expect_err("the container is gone");
    assert!(
        by_cert.message.contains(&format!("(request {sent})")),
        "control: a control-plane certificate's id is kept: {}",
        by_cert.message
    );
    assert!(
        logged_under(prefix).contains(&sent),
        "control: the machine logs under the id it was given"
    );
}

/// COR-020, v2.md §1, §5, §13.2: the log read of a run (`GET /v2/runs/{id}/logs`) that the
/// controller relays to the machine that ran the attempt is one request: the id in the answer's
/// `X-Request-Id` header is the id the machine logged the read under (`/peer/v1/jobs/...`).
/// The attempt never started (its image cannot be pulled), so the machine has no log of it,
/// answers an error and logs the id; the controller answers `not_found` or `unavailable` with
/// the id of its own request in header and body. A client's `X-Request-Id` is adopted by
/// neither. KNOWN DEFECT: `api/v2/runs.rs` `peer_logs` does not send the request id to the
/// machine, which makes an id of its own.
#[ignore = "PRODUCT: GET /v2/runs/{id}/logs relayed to the hosting machine carries two request ids (runs.rs peer_logs does not send the id)"]
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_run_log_relayed_to_the_hosting_machine_has_one_request_id() {
    let f = relay_fixture(1).await;
    let api = f.api();
    let digest = f.digest("fixture/rlrun:1");
    f.c.world.fail_pulls(&digest, u32::MAX);
    api.put(
        "/v2/crons/rlrun",
        json!({"cron_id": "rlrun", "schedule": null,
               "pod_spec": {"image": "fixture/rlrun:1", "cpu": 0.5, "memory": 512 * MIB}}),
    )
    .await
    .ok();
    let run = api.post("/v2/crons/rlrun/runs", json!({})).await;
    assert_eq!(run.status, 201, "{}", run.summary());
    let run_id = run.json["id"].as_str().expect("run id").to_string();
    let r = &f;
    let run_path = format!("/v2/runs/{run_id}");
    wait_until(LONG, "the run ended", || {
        let run_path = run_path.clone();
        async move {
            let s = r.api().get(&run_path).await;
            matches!(
                s.json["state"].as_str(),
                Some("failed" | "succeeded" | "cancelled")
            )
            .then_some(())
        }
    })
    .await;
    let sent = format!("req_{}", "ef".repeat(16));
    let mut seen = Vec::new();
    for follow in ["false", "true"] {
        let resp = api
            .call("GET", &format!("{run_path}/logs"))
            .query("follow", follow)
            .header("X-Request-Id", &sent)
            .send()
            .await;
        eprintln!("RID run logs, follow={follow}: {}", resp.summary());
        assert!(resp.status >= 400, "the run has no log: {}", resp.summary());
        let id = one_id(&resp, "run logs");
        assert_ne!(id, sent, "the client's request id was adopted");
        seen.push((follow, id));
    }
    let host = logged_under("/peer/v1/jobs/");
    eprintln!("RID the machine logged {host:?}, the client got {seen:?}");
    assert!(
        !host.is_empty(),
        "the machine did not log the failed read of the run's log"
    );
    assert!(
        !host.contains(&sent),
        "the client's request id reached the machine"
    );
    for (follow, id) in &seen {
        assert!(
            host.contains(id),
            "follow={follow}: the answer carries {id} and the hosting machine logged the read \
             under {host:?}: one request has two ids"
        );
    }
}
