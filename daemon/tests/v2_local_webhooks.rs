//! Daemon-local webhooks (`/v2/local/webhooks`, `nca webhook`; docs/api/v2.md §11.13, DECISIONS
//! 33 and 39) on in-process clusters with the fake runtime. A daemon-local webhook is kept in one
//! machine's `local.db`, sent that daemon's own `daemon.*` events and served on that machine's
//! Unix socket only.
//!
//! Rubric records: COR-113 (a daemon webhook delivers its machine's events: `daemon.stopping`,
//! `daemon.started`, `daemon.ready` in order, other machines' none, listed on its own machine
//! only), REC-025 (the cursor is on the machine's disk: events committed while the daemon was
//! stopped are delivered after the restart), COR-024 and SEC-035 (the socket and the TLS port
//! serve different things: nothing of `/v2/local/*` is reachable over TLS, and a worker's socket
//! serves it).
//!
//! What is checked, test by test:
//!
//! - `lifecycle_...`: create, list (by name), get, update (`PUT` keeps the name, `POST` replaces),
//!   delete; a read answers the secret as `"(set)"` or `null` and never the value; writing `"(set)"`
//!   back keeps the secret (a delivery still verifies under it), a new literal replaces it, `null`
//!   removes it (the delivery has no signature); `"(set)"` for a webhook that has no secret is
//!   `invalid` at `secret`; unknown names are `404`; over TLS every route is `403` with or without a
//!   key (the local gate comes first), and changes nothing.
//! - `events_are_limited_...`: only `daemon.started|ready|failed|stopping`, `daemon.*` and `*`
//!   (or an empty list); anything else is `invalid` at `events[i]` with the index of the first
//!   wrong entry; unknown fields, a name that differs from the path, a `scope` other than
//!   `daemon` are `invalid`.
//! - `targets_...`: link-local, unspecified, non-dotted-decimal IPv4 and the daemon's own ports
//!   (listen, advertise, the proxy admin port, 7400 and 2019) are refused at `url`; loopback on
//!   another port, `http://`, a private address and a host name are allowed.
//! - `test_send_...`: `:test` sends one signed `webhook.test` event (event 0), records the
//!   attempt (status 200, 500, no answer, over `http://`; an `https://` issuer that is not trusted is a
//!   transport failure), `deliveries` lists the
//!   attempts newest first and pages.
//! - `a_daemon_event_...`: events are delivered signed, in order, once the daemon has restarted;
//!   subscriptions filter.
//! - `a_workers_socket_...`: a worker serves them on its socket, delivers its own events, and its
//!   webhooks are not on the controller.
//!
//! Every test says its negative control next to the assertion: the same call with the other
//! outcome (another secret does not verify, a `daemon.ready` subscription does not get
//! `daemon.started`, a webhook of another machine is not listed, ...).
//!
//! Test ids 200-206 (loopback range `127.<id>.x.y`).
//!
//! Run: `~/nca110/bin/cg test --locked --features integration-faults,legacy-v1 --test v2_local_webhooks`.

#[path = "support/v2_connections_webhooks.rs"]
mod cw;
mod support;

use cw::{Receiver, Req, closed_port, hooks};
use serde_json::{Value, json};
use std::sync::atomic::{AtomicU16, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Instant;
use support::v2::*;
use support::{Cluster, LONG, NodeOpts, wait_until};
use tokio::io::{AsyncReadExt, AsyncWriteExt};

const LOCAL: &str = "/v2/local/webhooks";

fn path_of(name: &str) -> String {
    format!("{LOCAL}/{}", enc(name))
}

/// A daemon-local webhook body (1.0.0 shape): `secret` is `{"secret": "<literal>"}` or `null`.
fn hook(name: Option<&str>, url: &str, events: &[&str], secret: Option<&str>) -> Value {
    let mut b = json!({
        "url": url,
        "events": events,
        "secret": secret.map(|s| json!({"secret": s})),
        "scope": "daemon",
    });
    if let Some(n) = name {
        b["name"] = json!(n);
    }
    b
}

/// One initialised controller whose receivers are trusted (`hooks`), its Unix-socket client
/// and its admin client over TLS.
async fn one_node(id: u8) -> (Cluster, V2, V2) {
    daemon_log::capture();
    let mut c = Cluster::new(id).await;
    c.tweak = Some(hooks);
    c.add_node(NodeOpts::default()).await;
    c.init(0).await;
    let key = admin_credential(&c);
    let local = V2::node_local(&c, 0);
    let admin = V2::node_tls(&c, 0, Some(&key));
    (c, local, admin)
}

async fn wait_requests(r: &Plain, n: usize) -> Vec<Req> {
    wait_until(
        LONG,
        &format!("{n} request(s) at the receiver"),
        || async move { (r.count() >= n).then(|| r.requests()) },
    )
    .await
}

fn names_of(list: &Resp) -> Vec<String> {
    list.items()
        .iter()
        .map(|w| w["name"].as_str().unwrap_or("?").to_string())
        .collect()
}

/// The `type` of the single event in a delivery body (daemon deliveries are a JSON array).
fn event_types(r: &Req) -> Vec<String> {
    r.json()
        .as_array()
        .unwrap_or_else(|| panic!("a daemon delivery's body is an array: {}", r.text()))
        .iter()
        .map(|e| e["type"].as_str().unwrap_or("?").to_string())
        .collect()
}

// ───────────────────────────── a plain `http://` receiver ─────────────────────────────

/// A receiver over plain HTTP on `127.0.0.1` (daemon-local webhooks may be `http://`).
struct Plain {
    url: String,
    port: u16,
    status: Arc<AtomicU16>,
    got: Arc<Mutex<Vec<Req>>>,
    task: tokio::task::JoinHandle<()>,
}

impl Drop for Plain {
    fn drop(&mut self) {
        self.task.abort();
    }
}

impl Plain {
    async fn start() -> Plain {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind");
        let port = listener.local_addr().expect("addr").port();
        let got: Arc<Mutex<Vec<Req>>> = Arc::new(Mutex::new(Vec::new()));
        let seen = got.clone();
        let status = Arc::new(AtomicU16::new(200));
        let answer = status.clone();
        let task = tokio::spawn(async move {
            loop {
                let Ok((mut s, _)) = listener.accept().await else {
                    continue;
                };
                let seen = seen.clone();
                let answer = answer.clone();
                tokio::spawn(async move {
                    let mut buf = Vec::new();
                    let mut chunk = [0u8; 4096];
                    let (head_end, len) = loop {
                        let n = s.read(&mut chunk).await.unwrap_or(0);
                        if n == 0 {
                            return;
                        }
                        buf.extend_from_slice(&chunk[..n]);
                        let Some(pos) = buf.windows(4).position(|w| w == b"\r\n\r\n") else {
                            continue;
                        };
                        let head = String::from_utf8_lossy(&buf[..pos]).to_ascii_lowercase();
                        let len = head
                            .lines()
                            .find_map(|l| l.strip_prefix("content-length:"))
                            .and_then(|v| v.trim().parse::<usize>().ok())
                            .unwrap_or(0);
                        if buf.len() >= pos + 4 + len {
                            break (pos, len);
                        }
                    };
                    let head = String::from_utf8_lossy(&buf[..head_end]).to_string();
                    let mut lines = head.lines();
                    let first = lines.next().unwrap_or("");
                    let mut parts = first.split_whitespace();
                    let method = parts.next().unwrap_or("").to_string();
                    let path = parts.next().unwrap_or("").to_string();
                    let headers: Vec<(String, String)> = lines
                        .filter_map(|l| l.split_once(':'))
                        .map(|(k, v)| (k.trim().to_ascii_lowercase(), v.trim().to_string()))
                        .collect();
                    {
                        let mut g = seen.lock().unwrap();
                        let n = g.len() + 1;
                        g.push(Req {
                            n,
                            at: Instant::now(),
                            at_ms: nabedra_container_apps::types::now_ms(),
                            method,
                            path,
                            headers,
                            body: buf[head_end + 4..head_end + 4 + len].to_vec(),
                        });
                    }
                    let reply = format!(
                        "HTTP/1.1 {} X\r\nContent-Length: 0\r\nConnection: close\r\n\r\n",
                        answer.load(Ordering::SeqCst)
                    );
                    let _ = s.write_all(reply.as_bytes()).await;
                    let _ = s.shutdown().await;
                });
            }
        });
        Plain {
            url: format!("http://127.0.0.1:{port}/hook"),
            port,
            status,
            got,
            task,
        }
    }

    fn requests(&self) -> Vec<Req> {
        self.got.lock().unwrap().clone()
    }

    fn count(&self) -> usize {
        self.got.lock().unwrap().len()
    }

    fn url_at(&self, path: &str) -> String {
        format!("http://127.0.0.1:{}{path}", self.port)
    }

    /// Answers every request with this status from now on.
    fn answer(&self, status: u16) {
        self.status.store(status, Ordering::SeqCst);
    }
}

// ═════════════════════════════ create, read, update, delete ═════════════════════════════

/// COR-113, v2.md §11.13: create, list (by name), get, update and delete a daemon-local webhook
/// on the socket. A read answers `secret` as `"(set)"` or `null` and the literal appears in no
/// answer; `"(set)"` written back keeps the secret (the next `:test` still verifies under it), a
/// new literal replaces it (verifies under the new one only), `null` removes it (no signature
/// header). `POST` of an existing name replaces. `"(set)"` for a webhook with no secret is
/// `invalid` at `secret`. `DELETE` answers `{"type": "done"}`; a name that is not there is `404`
/// on get, delete, `:test` and `deliveries`, and `PUT` creates it. Over TLS every route is `403`
/// with the admin key and without one, nothing changes, the receiver is not contacted and
/// the cluster webhook list never shows a daemon-local one. Negative controls: each verify that
/// must pass sits next to the same signature checked under another secret; the TLS refusals sit
/// next to the same calls on the socket.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn lifecycle_of_a_daemon_webhook_and_its_secret_is_never_read_back() {
    let (mut c, local, admin) = one_node(200).await;
    let rcv = Plain::start().await;
    let (s1, s2) = ("lw-secret-8c1f0a77-sentinel", "lw-secret-other-51d2e3b9");

    let empty = local.get(LOCAL).await;
    assert_eq!(empty.status, 200, "{}", empty.summary());
    assert_eq!(empty.json, json!({"items": [], "next_page_token": null}));

    // Create.
    let made = local
        .post(
            LOCAL,
            hook(Some("ops"), &rcv.url, &["daemon.ready"], Some(s1)),
        )
        .await;
    assert_eq!(made.status, 200, "{}", made.summary());
    assert_eq!(
        made.json,
        json!({"name": "ops", "url": rcv.url, "events": ["daemon.ready"], "scope": "daemon",
               "secret": "(set)"}),
        "{}",
        made.summary()
    );
    let mut every_answer = made.text();
    // A second webhook without a secret; the list is by name.
    let plain = local
        .post(LOCAL, hook(Some("aaa"), &rcv.url, &[], None))
        .await;
    assert_eq!(plain.status, 200, "{}", plain.summary());
    assert_eq!(plain.json["secret"], Value::Null, "{}", plain.summary());
    assert_eq!(plain.json["events"], json!([]), "{}", plain.summary());
    let list = local.get(LOCAL).await;
    every_answer += &list.text();
    assert_eq!(names_of(&list), ["aaa", "ops"], "{}", list.summary());
    assert_eq!(list.json["next_page_token"], Value::Null);
    let got = local.get(&path_of("ops")).await;
    every_answer += &got.text();
    assert_eq!(got.json, made.json, "{}", got.summary());

    // `PUT` keeps the name and takes the new fields; `"(set)"` keeps the secret.
    let put = local
        .put(
            &path_of("ops"),
            json!({"url": rcv.url_at("/two"), "events": ["daemon.*"], "secret": "(set)"}),
        )
        .await;
    every_answer += &put.text();
    assert_eq!(put.status, 200, "{}", put.summary());
    assert_eq!(
        put.json,
        json!({"name": "ops", "url": rcv.url_at("/two"), "events": ["daemon.*"],
               "scope": "daemon", "secret": "(set)"}),
        "{}",
        put.summary()
    );
    assert_eq!(
        local
            .post(&format!("{}:test", path_of("ops")), json!({}))
            .await
            .json,
        json!({"status": 200, "ok": true})
    );
    let reqs = wait_requests(&rcv, 1).await;
    assert_eq!(reqs[0].path, "/two", "the test went to the updated url");
    assert!(reqs[0].verifies(s1), "\"(set)\" must keep the secret");
    assert!(
        !reqs[0].verifies(s2),
        "control: the signature is not valid under another secret"
    );

    // A new literal replaces it.
    local
        .put(
            &path_of("ops"),
            hook(None, &rcv.url_at("/two"), &["daemon.*"], Some(s2)),
        )
        .await
        .ok();
    local
        .post(&format!("{}:test", path_of("ops")), json!({}))
        .await
        .ok();
    let reqs = wait_requests(&rcv, 2).await;
    assert!(reqs[1].verifies(s2), "the new secret signs");
    assert!(
        !reqs[1].verifies(s1),
        "control: the old secret no longer verifies"
    );
    // `null` removes it.
    let cleared = local
        .put(
            &path_of("ops"),
            hook(None, &rcv.url_at("/two"), &["daemon.*"], None),
        )
        .await;
    assert_eq!(cleared.json["secret"], Value::Null, "{}", cleared.summary());
    local
        .post(&format!("{}:test", path_of("ops")), json!({}))
        .await
        .ok();
    let reqs = wait_requests(&rcv, 3).await;
    assert!(
        reqs[2].header("x-nca-signature").is_none(),
        "a webhook without a secret signs nothing"
    );
    // `"(set)"` for a webhook that has none.
    let e = local
        .put(
            &path_of("aaa"),
            json!({"url": rcv.url, "events": [], "secret": "(set)"}),
        )
        .await
        .expect_error(400, "invalid");
    assert_eq!(e.path.as_deref(), Some("secret"), "{e:?}");
    // `POST` of an existing name replaces it.
    local
        .post(
            LOCAL,
            hook(Some("ops"), &rcv.url, &["daemon.started"], Some(s1)),
        )
        .await
        .ok();
    let after = local.get(&path_of("ops")).await.ok();
    assert_eq!(after["events"], json!(["daemon.started"]), "{after}");
    assert_eq!(after["url"], json!(rcv.url), "{after}");
    assert_eq!(names_of(&local.get(LOCAL).await), ["aaa", "ops"]);
    every_answer += &after.to_string();
    for literal in [s1, s2] {
        assert!(
            !every_answer.contains(literal),
            "a secret literal is in an answer"
        );
    }

    // Over TLS: refused whatever the key, nothing happens.
    let none = V2::node_tls(&c, 0, None);
    let before = rcv.count();
    let calls: Vec<(&str, String, Option<Value>)> = vec![
        ("GET", LOCAL.into(), None),
        (
            "POST",
            LOCAL.into(),
            Some(hook(Some("sneak"), &rcv.url, &[], Some("x"))),
        ),
        ("GET", path_of("ops"), None),
        (
            "PUT",
            path_of("ops"),
            Some(hook(None, &rcv.url_at("/sneak"), &[], None)),
        ),
        ("DELETE", path_of("ops"), None),
        ("POST", format!("{}:test", path_of("ops")), Some(json!({}))),
        ("GET", format!("{}/deliveries", path_of("ops")), None),
    ];
    for (method, path, body) in calls {
        for (who, v, status, code) in [
            ("the admin key", &admin, 403, "forbidden"),
            ("no key", &none, 403, "forbidden"),
        ] {
            let mut call = v.call(method, &path);
            if let Some(b) = &body {
                call = call.json(b.clone());
            }
            let r = call.send().await;
            assert_eq!(
                (r.status, r.error().map(|e| e.code)),
                (status, Some(code.to_string())),
                "{method} {path} over TLS with {who}: {}",
                r.summary()
            );
            r.expect_error(status, code);
        }
    }
    assert_eq!(rcv.count(), before, "a TLS call contacted the receiver");
    // Control: the refusal is the local gate's, not a blanket one: a cluster call without a key is
    // `401` and with the admin key is served.
    none.get("/v2/apps")
        .await
        .expect_error(401, "unauthenticated");
    assert_eq!(admin.get("/v2/apps").await.status, 200);
    let after_tls = local.get(&path_of("ops")).await.ok();
    assert_eq!(
        after_tls, after,
        "a TLS call changed the webhook: {after_tls}"
    );
    assert_eq!(names_of(&local.get(LOCAL).await), ["aaa", "ops"]);
    local
        .get(&path_of("sneak"))
        .await
        .expect_error(404, "not_found");
    // The cluster's own list does not show daemon-local webhooks.
    assert!(
        admin.wh_list().await.is_empty(),
        "a cluster webhook list shows a daemon-local webhook"
    );

    // Delete; unknown names.
    assert_eq!(
        local.delete(&path_of("ops")).await.ok(),
        json!({"type": "done"})
    );
    local
        .get(&path_of("ops"))
        .await
        .expect_error(404, "not_found");
    local
        .delete(&path_of("ops"))
        .await
        .expect_error(404, "not_found");
    local
        .post(&format!("{}:test", path_of("ops")), json!({}))
        .await
        .expect_error(404, "not_found");
    local
        .get(&format!("{}/deliveries", path_of("ops")))
        .await
        .expect_error(404, "not_found");
    assert_eq!(names_of(&local.get(LOCAL).await), ["aaa"]);
    // `PUT` creates a webhook that is not there yet.
    let created = local
        .put(&path_of("fresh"), json!({"url": rcv.url, "events": ["*"]}))
        .await;
    assert_eq!(created.status, 200, "{}", created.summary());
    assert_eq!(created.json["name"], json!("fresh"));
    assert_eq!(names_of(&local.get(LOCAL).await), ["aaa", "fresh"]);
    c.shutdown_all().await;
}

// ═════════════════════════════ events and bodies ═════════════════════════════

/// COR-113, v2.md §11.13: `events` takes `daemon.started`, `daemon.ready`, `daemon.failed`,
/// `daemon.stopping`, `daemon.*`, `*` or an empty list; anything else is `invalid` at
/// `events[i]` with the index of the first wrong entry (`app.created`, `pod.*`, `machine.lost`,
/// an unknown `daemon.` type, an empty string) and nothing is created. Unknown fields, a name
/// that differs from the path, a `scope` other than `daemon` (a cluster webhook is declared at
/// `/v2/webhooks`), an upper-case name and a missing `url` are `invalid`. Negative control: each
/// accepted list is stored as sent and read back.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn events_are_limited_to_daemon_types_and_bodies_are_validated() {
    let (mut c, local, _admin) = one_node(201).await;
    let url = "http://127.0.0.1:5999/hook";
    let wrong: &[(&[&str], usize)] = &[
        (&["app.created"], 0),
        (&["daemon.ready", "pod.ready"], 1),
        (&["daemon.started", "daemon.ready", "machine.lost"], 2),
        (&["pod.*"], 0),
        (&["machine.*"], 0),
        (&["daemon.nonsense"], 0),
        (&["daemon.ready", "daemon."], 1),
        (&[""], 0),
        (&["webhook.test"], 0),
    ];
    for (events, at) in wrong {
        for (method, path) in [("POST", LOCAL.to_string()), ("PUT", path_of("w"))] {
            let r = local
                .call(method, &path)
                .json(hook(
                    if method == "POST" { Some("w") } else { None },
                    url,
                    events,
                    None,
                ))
                .send()
                .await;
            let e = r.expect_error(400, "invalid");
            assert_eq!(
                e.path.as_deref(),
                Some(format!("events[{at}]").as_str()),
                "{method} {events:?}: {e:?}"
            );
        }
    }
    assert!(
        local.get(LOCAL).await.items().is_empty(),
        "a refused webhook was created"
    );

    // What is accepted is stored as sent.
    let ok: &[&[&str]] = &[
        &["daemon.started"],
        &["daemon.ready"],
        &["daemon.failed"],
        &["daemon.stopping"],
        &[
            "daemon.started",
            "daemon.ready",
            "daemon.failed",
            "daemon.stopping",
        ],
        &["daemon.*"],
        &["*"],
        &[],
    ];
    for events in ok {
        let r = local.post(LOCAL, hook(Some("w"), url, events, None)).await;
        assert_eq!(r.status, 200, "{events:?}: {}", r.summary());
        assert_eq!(r.json["events"], json!(events), "{}", r.summary());
        assert_eq!(local.get(&path_of("w")).await.json["events"], json!(events));
    }
    local.delete(&path_of("w")).await.ok();

    // Other bad bodies: all `invalid`, the ones that name a field name it.
    local
        .post(
            LOCAL,
            json!({"name": "w", "url": url, "events": [], "colour": "red"}),
        )
        .await
        .expect_error(400, "invalid");
    local
        .post(LOCAL, json!({"name": "w", "events": []}))
        .await
        .expect_error(400, "invalid");
    local
        .post(LOCAL, json!({"url": url, "events": []}))
        .await
        .expect_error(400, "invalid");
    let e = local
        .put(&path_of("w"), {
            let mut b = hook(Some("other"), url, &[], None);
            b["name"] = json!("other");
            b
        })
        .await
        .expect_error(400, "invalid");
    assert_eq!(
        e.path.as_deref(),
        Some("name"),
        "a name that differs from the path: {e:?}"
    );
    let mut b = hook(Some("w"), url, &[], None);
    b["scope"] = json!("cluster");
    let e = local.post(LOCAL, b).await.expect_error(400, "invalid");
    assert_eq!(e.path.as_deref(), Some("scope"), "{e:?}");
    let e = local
        .post(LOCAL, hook(Some("Upper"), url, &[], None))
        .await
        .expect_error(400, "invalid");
    assert_eq!(e.path.as_deref(), Some("name"), "{e:?}");
    let e = local
        .post(
            LOCAL,
            json!({"name": "w", "url": url, "events": [], "secret": {"secret": ""}}),
        )
        .await
        .expect_error(400, "invalid");
    assert_eq!(e.path.as_deref(), Some("secret"), "{e:?}");
    let e = local
        .post(
            LOCAL,
            json!({"name": "w", "url": url, "events": [], "secret": 7}),
        )
        .await
        .expect_error(400, "invalid");
    assert_eq!(e.path.as_deref(), Some("secret"), "{e:?}");
    assert!(
        local.get(LOCAL).await.items().is_empty(),
        "a refused body created a webhook"
    );
    // Control: the same body without the fault is created.
    local
        .post(LOCAL, hook(Some("w"), url, &["daemon.*"], Some("s")))
        .await
        .ok();
    assert_eq!(names_of(&local.get(LOCAL).await), ["w"]);
    c.shutdown_all().await;
}

// ═════════════════════════════ targets ═════════════════════════════

/// COR-113, v2.md §11.13 (SEC-040's rule for a machine's own operator): a daemon-local webhook
/// may not target a link-local address (IPv4 and IPv6), the unspecified address, an IPv4 host in
/// another notation than dotted decimal (a decimal, hexadecimal, octal or short form) or the
/// daemon's own ports (the listen and advertise port, the proxy admin port, 7400 and 2019, on
/// loopback, on `localhost` and on this machine's addresses): `invalid` at `url`. A URL with user
/// info, a fragment or another scheme is `invalid` at `url`. Loopback on another port, `http://`,
/// `https://`, `localhost` on another port, a private address, an IPv6 loopback and a host name
/// are allowed. Nothing refused is stored. Negative control: the same host that is refused on a
/// daemon port is accepted on another port.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn targets_follow_the_machines_own_rule() {
    let (mut c, local, _admin) = one_node(202).await;
    let cfg = &c.nodes[0].cfg;
    let daemon_port = cfg.listen.port();
    let listen_ip = cfg.listen.ip();
    let advertise = cfg.advertise.expect("advertise");
    let proxy_admin = cfg.caddy_admin.port();
    let free = closed_port();
    assert!(
        ![daemon_port, proxy_admin, 7400, 2019].contains(&free),
        "the free port is one of the daemon's"
    );

    let refused: Vec<String> = vec![
        "http://169.254.169.254/latest/meta-data".into(),
        "http://169.254.0.1:8080/".into(),
        "http://[fe80::1]:8080/".into(),
        "http://0.0.0.0:8080/".into(),
        "http://[::]:8080/".into(),
        "http://2130706433:8080/".into(),
        "http://0x7f000001:8080/".into(),
        "http://0x7f.0.0.1:8080/".into(),
        "http://127.1:8080/".into(),
        "http://0177.0.0.1:8080/".into(),
        format!("http://127.0.0.1:{daemon_port}/"),
        format!("http://localhost:{daemon_port}/"),
        format!("http://{listen_ip}:{daemon_port}/"),
        format!("http://{}:{}/", advertise.ip(), advertise.port()),
        format!("http://127.0.0.1:{proxy_admin}/"),
        "http://127.0.0.1:7400/".into(),
        "http://127.0.0.1:2019/".into(),
        "http://u:p@127.0.0.1:8080/".into(),
        format!("http://127.0.0.1:{free}/#frag"),
        format!("ftp://127.0.0.1:{free}/"),
        format!("127.0.0.1:{free}"),
        "http://".into(),
        "".into(),
    ];
    for url in &refused {
        let r = local
            .post(LOCAL, hook(Some("t"), url, &["daemon.*"], None))
            .await;
        let e = r.expect_error(400, "invalid");
        assert_eq!(e.path.as_deref(), Some("url"), "{url:?}: {e:?}");
        let r = local
            .put(&path_of("t"), hook(None, url, &["daemon.*"], None))
            .await;
        assert_eq!(
            r.expect_error(400, "invalid").path.as_deref(),
            Some("url"),
            "PUT {url:?}"
        );
    }
    assert!(
        local.get(LOCAL).await.items().is_empty(),
        "a refused target was stored: {:?}",
        local.get(LOCAL).await.json
    );

    let allowed: Vec<String> = vec![
        format!("http://127.0.0.1:{free}/hook"),
        format!("https://127.0.0.1:{free}/hook"),
        format!("http://localhost:{free}/hook"),
        format!("http://[::1]:{free}/hook"),
        format!("http://{listen_ip}:{free}/hook"),
        "http://10.1.2.3:8080/hook".into(),
        "http://hooks.example.com/hook".into(),
        "https://hooks.example.com:8443/hook".into(),
    ];
    for url in &allowed {
        let r = local
            .post(LOCAL, hook(Some("t"), url, &["daemon.*"], None))
            .await;
        assert_eq!(r.status, 200, "{url:?}: {}", r.summary());
        assert_eq!(r.json["url"], json!(url), "{}", r.summary());
    }
    c.shutdown_all().await;
}

// ═════════════════════════════ :test and deliveries ═════════════════════════════

/// COR-113, v2.md §11.13: `POST .../{name}:test` sends one signed `webhook.test` event (event 0,
/// `data: {"webhook": <name>}`, a one-element array as 1.0.0 batches are) and answers
/// `{"status", "ok"}`: `200`/true, `500`/false, and `{"status": null, "ok": false, "error"}`
/// when nobody answers. Each attempt is recorded: `GET .../deliveries` lists them newest first
/// (`id`, `scope: "daemon"`, `event: 0`, `attempt: 1`, `status`, `error`, `at`, `dead_letter`),
/// pages with `limit` and `page_token`, and a webhook of another name has none. Over `http://`
/// the same. Negative control: the signature does not verify under another secret, and an
/// unsigned webhook's test carries no signature.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn test_send_is_signed_recorded_and_deliveries_list_newest_first() {
    let (mut c, local, _admin) = one_node(203).await;
    let rcv = Plain::start().await;
    let plain = Plain::start().await;
    let secret = "lw-test-send-secret-3d9f";
    let test = |name: &str| format!("{}:test", path_of(name));
    local
        .post(
            LOCAL,
            hook(Some("t1"), &rcv.url, &["daemon.ready"], Some(secret)),
        )
        .await
        .ok();
    local
        .post(
            LOCAL,
            hook(Some("other"), &rcv.url, &["daemon.ready"], None),
        )
        .await
        .ok();

    // 1: https, 200.
    let r = local.post(&test("t1"), json!({})).await;
    assert_eq!(
        r.json,
        json!({"status": 200, "ok": true}),
        "{}",
        r.summary()
    );
    let reqs = wait_requests(&rcv, 1).await;
    let req = &reqs[0];
    assert_eq!(req.method, "POST");
    assert_eq!(req.header("content-type"), Some("application/json"));
    assert!(
        req.header("user-agent")
            .is_some_and(|u| u.starts_with("nca/")),
        "{:?}",
        req.header("user-agent")
    );
    assert_eq!(req.event_id(), Some(0), "X-NCA-Event-Id of a test event");
    let body = req.json();
    let events = body.as_array().expect("an array of one event");
    assert_eq!(events.len(), 1, "{body}");
    assert_eq!(events[0]["type"], json!("webhook.test"), "{body}");
    assert_eq!(events[0]["data"], json!({"webhook": "t1"}), "{body}");
    assert!(req.verifies(secret), "the test event is signed");
    assert!(!req.verifies("another-secret"), "control");

    // An unsigned webhook's test has no signature.
    local.post(&test("other"), json!({})).await.ok();
    let reqs = wait_requests(&rcv, 2).await;
    assert!(reqs[1].header("x-nca-signature").is_none());
    assert_eq!(reqs[1].json()[0]["data"], json!({"webhook": "other"}));

    // 2: the receiver answers 500.
    rcv.answer(500);
    let r = local.post(&test("t1"), json!({})).await;
    assert_eq!(
        r.json,
        json!({"status": 500, "ok": false}),
        "{}",
        r.summary()
    );
    // 3: nobody listens.
    let dead = format!("http://127.0.0.1:{}/hook", closed_port());
    local
        .put(
            &path_of("t1"),
            hook(None, &dead, &["daemon.ready"], Some(secret)),
        )
        .await
        .ok();
    let r = local.post(&test("t1"), json!({})).await;
    assert_eq!(r.status, 200, "{}", r.summary());
    assert_eq!(r.json["status"], Value::Null, "{}", r.summary());
    assert_eq!(r.json["ok"], json!(false), "{}", r.summary());
    assert!(
        r.json["error"].as_str().is_some_and(|e| !e.is_empty()),
        "{}",
        r.summary()
    );
    // 4: plain `http://`.
    local
        .put(
            &path_of("t1"),
            hook(None, &plain.url, &["daemon.ready"], Some(secret)),
        )
        .await
        .ok();
    let r = local.post(&test("t1"), json!({})).await;
    assert_eq!(
        r.json,
        json!({"status": 200, "ok": true}),
        "{}",
        r.summary()
    );
    let got = plain.requests();
    assert_eq!(got.len(), 1, "one request over http");
    assert_eq!(got[0].json()[0]["type"], json!("webhook.test"));
    assert!(got[0].verifies(secret), "signed over http as well");
    // 5: `https://` whose issuer the daemon does not trust (a daemon-local webhook is verified
    // against the system roots alone, as in 1.0.0): refused as a transport failure, nothing sent.
    let tls = Receiver::start().await;
    local
        .post(
            LOCAL,
            hook(Some("tls"), &tls.url, &["daemon.ready"], Some(secret)),
        )
        .await
        .ok();
    let r = local.post(&test("tls"), json!({})).await;
    assert_eq!(r.status, 200, "{}", r.summary());
    assert_eq!(r.json["ok"], json!(false), "{}", r.summary());
    assert_eq!(r.json["status"], Value::Null, "{}", r.summary());
    assert!(
        r.json["error"]
            .as_str()
            .is_some_and(|e| e.contains("certificate")),
        "{}",
        r.summary()
    );
    assert_eq!(tls.count(), 0, "a request reached an untrusted receiver");

    // The record, newest first.
    let log = local.get(&format!("{}/deliveries", path_of("t1"))).await;
    assert_eq!(log.status, 200, "{}", log.summary());
    let rows = log.items();
    let statuses: Vec<Value> = rows.iter().map(|r| r["status"].clone()).collect();
    assert_eq!(
        statuses,
        [json!(200), Value::Null, json!(500), json!(200)],
        "newest first: {}",
        log.text()
    );
    for r in &rows {
        assert_eq!(r["scope"], json!("daemon"), "{r}");
        assert_eq!(r["event"], json!(0), "{r}");
        assert_eq!(r["attempt"], json!(1), "{r}");
        assert_eq!(r["dead_letter"], json!(false), "{r}");
        assert!(
            r["at"].as_i64().is_some_and(|t| t > 1_600_000_000_000),
            "{r}"
        );
    }
    assert!(
        rows[1]["error"].as_str().is_some_and(|e| !e.is_empty()),
        "the attempt nobody answered carries its error: {}",
        rows[1]
    );
    assert!(rows[0]["error"].is_null(), "{}", rows[0]);
    let ids: Vec<i64> = rows.iter().map(|r| r["id"].as_i64().unwrap()).collect();
    assert!(ids.windows(2).all(|w| w[0] > w[1]), "ids descend: {ids:?}");
    let ats: Vec<i64> = rows.iter().map(|r| r["at"].as_i64().unwrap()).collect();
    assert!(
        ats.windows(2).all(|w| w[0] >= w[1]),
        "times descend: {ats:?}"
    );
    // Another webhook's attempts are not here.
    let other = local
        .get(&format!("{}/deliveries", path_of("other")))
        .await
        .items();
    assert_eq!(other.len(), 1, "{other:?}");

    // Pages.
    let first = local
        .call("GET", &format!("{}/deliveries", path_of("t1")))
        .query("limit", "3")
        .send()
        .await;
    assert_eq!(first.items().len(), 3, "{}", first.summary());
    let token = first.json["next_page_token"]
        .as_str()
        .unwrap_or_else(|| panic!("a first page of 3 of 4 has a token: {}", first.summary()))
        .to_string();
    let second = local
        .call("GET", &format!("{}/deliveries", path_of("t1")))
        .query("limit", "3")
        .query("page_token", &token)
        .send()
        .await;
    assert_eq!(second.status, 200, "{}", second.summary());
    assert_eq!(second.items().len(), 1, "{}", second.summary());
    assert_eq!(second.json["next_page_token"], Value::Null);
    assert_eq!(second.items()[0], rows[3], "the oldest attempt is last");
    c.shutdown_all().await;
}

// ═════════════════════════════ daemon events after a restart ═════════════════════════════

/// COR-113, REC-025, v2.md §11.13 and §14: a daemon-local webhook receives its own daemon's
/// events, signed, one array of one event per request with `X-NCA-Event-Id`, in event order:
/// after `restart` of the daemon a webhook subscribed to everything (an empty `events`) gets
/// `daemon.stopping`, `daemon.started`, `daemon.ready` in that order (the stop event was
/// committed while the daemon went down and its cursor is on disk), every request verifies under
/// the webhook's secret, and the delivery list shows them delivered (`status` 200, not dead
/// letters). Negative controls: a webhook subscribed to `daemon.ready` only gets no other type;
/// a signature does not verify under another secret.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_daemon_event_is_delivered_signed_and_in_order_after_a_restart() {
    let (mut c, local, _admin) = one_node(204).await;
    let all = Plain::start().await;
    let ready = Plain::start().await;
    let secret = "lw-restart-secret-77aa";
    local
        .post(LOCAL, hook(Some("every"), &all.url, &[], Some(secret)))
        .await
        .ok();
    local
        .post(
            LOCAL,
            hook(Some("ready"), &ready.url, &["daemon.ready"], Some(secret)),
        )
        .await
        .ok();

    c.restart(0).await;
    let local = V2::node_local(&c, 0);
    // The webhooks are still there, with their secrets kept and unread.
    assert_eq!(names_of(&local.get(LOCAL).await), ["every", "ready"]);
    assert_eq!(
        local.get(&path_of("every")).await.json["secret"],
        json!("(set)")
    );

    // Wait for the three events of the restart, in order.
    let seen = wait_until(LONG, "stopping, started and ready arrive", || async {
        let ids = all.requests();
        let types: Vec<String> = ids.iter().flat_map(event_types).collect();
        let pos = |t: &str, from: usize| {
            types
                .iter()
                .enumerate()
                .skip(from)
                .find(|(_, x)| x.as_str() == t)
                .map(|(i, _)| i)
        };
        let stopping = pos("daemon.stopping", 0)?;
        let started = pos("daemon.started", stopping)?;
        pos("daemon.ready", started)?;
        Some(ids)
    })
    .await;
    let mut ids = Vec::new();
    for r in &seen {
        let evs = r.json();
        let evs = evs.as_array().expect("an array");
        assert_eq!(evs.len(), 1, "one event per request: {}", r.text());
        let id = evs[0]["id"].as_u64().expect("event id");
        assert_eq!(r.event_id(), Some(id), "X-NCA-Event-Id names the event");
        assert!(
            evs[0]["type"].as_str().unwrap_or("").starts_with("daemon."),
            "{}",
            r.text()
        );
        assert!(
            r.verifies(secret),
            "delivery {id} is signed under the secret"
        );
        assert!(!r.verifies("not-the-secret"), "control");
        ids.push(id);
    }
    let first_arrivals = cw::first_arrivals(&ids);
    assert!(
        first_arrivals.windows(2).all(|w| w[0] < w[1]),
        "events arrive in order: {ids:?}"
    );

    // Its own delivery list: delivered, newest first.
    let log = wait_until(LONG, "the deliveries are recorded", || async {
        let rows = local
            .get(&format!("{}/deliveries", path_of("every")))
            .await
            .items();
        (rows.len() >= first_arrivals.len()).then_some(rows)
    })
    .await;
    for r in &log {
        assert_eq!(r["scope"], json!("daemon"), "{r}");
        assert_eq!(r["status"], json!(200), "{r}");
        assert_eq!(r["dead_letter"], json!(false), "{r}");
    }
    let rows: Vec<i64> = log.iter().map(|r| r["event"].as_i64().unwrap()).collect();
    assert!(
        rows.windows(2).all(|w| w[0] >= w[1]),
        "newest first: {rows:?}"
    );

    // The subscription filters.
    let types: Vec<String> = ready.requests().iter().flat_map(event_types).collect();
    assert!(
        types.iter().any(|t| t == "daemon.ready"),
        "the daemon.ready webhook got nothing: {types:?}"
    );
    assert!(
        types.iter().all(|t| t == "daemon.ready"),
        "a daemon.ready subscription got another type: {types:?}"
    );
    let all_types: Vec<String> = seen.iter().flat_map(event_types).collect();
    assert!(
        all_types.iter().any(|t| t == "daemon.started"),
        "control: the unfiltered webhook does get daemon.started: {all_types:?}"
    );
    c.shutdown_all().await;
}

// ═════════════════════════════ a worker ═════════════════════════════

/// COR-113, COR-024, v2.md §11.13: a worker's socket serves the daemon-local webhook routes
/// (its other `/v2` calls are `403`), keeps them on that machine alone (the controller's list
/// does not show them and the other way round), delivers the worker daemon's own events signed
/// after the worker restarts. Negative control: the
/// controller's own webhook of the same name is a different webhook, unchanged by the
/// worker's.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_workers_socket_serves_them_and_they_stay_on_that_machine() {
    daemon_log::capture();
    let mut c = Cluster::new(205).await;
    c.tweak = Some(hooks);
    c.add_node(NodeOpts::default()).await;
    c.add_node(NodeOpts::default()).await;
    c.init(0).await;
    c.join_as(1, "join").await;
    let ctl = V2::node_local(&c, 0);
    let wrk = V2::node_local(&c, 1);
    let rcv = Plain::start().await;
    let secret = "lw-worker-secret-91c4";

    let made = wrk
        .post(LOCAL, hook(Some("same"), &rcv.url, &[], Some(secret)))
        .await;
    assert_eq!(made.status, 200, "{}", made.summary());
    assert_eq!(made.json["secret"], json!("(set)"));
    assert_eq!(names_of(&wrk.get(LOCAL).await), ["same"]);
    assert_eq!(wrk.get(&path_of("same")).await.json["url"], json!(rcv.url));
    assert!(
        ctl.get(LOCAL).await.items().is_empty(),
        "the controller lists the worker's webhook"
    );
    ctl.get(&path_of("same"))
        .await
        .expect_error(404, "not_found");
    // Its other `/v2` calls are refused (control: the routes above are served).
    wrk.get("/v2/apps").await.expect_error(403, "forbidden");
    // A webhook of the same name on the controller is another one.
    ctl.post(
        LOCAL,
        hook(
            Some("same"),
            "http://127.0.0.1:9999/other",
            &["daemon.ready"],
            None,
        ),
    )
    .await
    .ok();
    assert_eq!(wrk.get(&path_of("same")).await.json["url"], json!(rcv.url));
    // `:test` from the worker.
    assert_eq!(
        wrk.post(&format!("{}:test", path_of("same")), json!({}))
            .await
            .json,
        json!({"status": 200, "ok": true})
    );
    let reqs = wait_requests(&rcv, 1).await;
    assert!(reqs[0].verifies(secret));

    // The worker's own events after it restarts.
    c.restart(1).await;
    let wrk = V2::node_local(&c, 1);
    let seen = wait_until(LONG, "the worker's daemon events arrive", || async {
        let all = rcv.requests();
        let types: Vec<String> = all.iter().flat_map(event_types).collect();
        (types.iter().any(|t| t == "daemon.started") && types.iter().any(|t| t == "daemon.ready"))
            .then_some(all)
    })
    .await;
    for r in seen.iter().filter(|r| r.event_id() != Some(0)) {
        assert!(r.verifies(secret), "{}", r.text());
    }
    assert_eq!(names_of(&wrk.get(LOCAL).await), ["same"]);
    let log = wrk
        .get(&format!("{}/deliveries", path_of("same")))
        .await
        .items();
    assert!(
        log.iter()
            .any(|r| r["event"].as_i64().unwrap_or(0) > 0 && r["status"] == json!(200)),
        "no daemon event delivered: {log:?}"
    );
    assert_eq!(
        ctl.get(&path_of("same")).await.json["url"],
        json!("http://127.0.0.1:9999/other"),
        "the controller's webhook is unchanged"
    );
    c.shutdown_all().await;
}

/// COR-024, SEC-035, v2.md §11.13: a worker's TLS listener answers `403` to cluster calls and to
/// the local routes (`/v2/local/webhooks`) with the admin key of the cluster. Negative control:
/// the same call on the worker's socket is served, and a controller's TLS listener answers `403`.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_workers_tls_listener_answers_403_to_the_local_routes() {
    daemon_log::capture();
    let mut c = Cluster::new(206).await;
    c.tweak = Some(hooks);
    c.add_node(NodeOpts::default()).await;
    c.add_node(NodeOpts::default()).await;
    c.init(0).await;
    c.join_as(1, "join").await;
    let key = admin_credential(&c);
    // Control: the controller's TLS listener is `403`, the worker's socket serves the route.
    V2::node_tls(&c, 0, Some(&key))
        .get(LOCAL)
        .await
        .expect_error(403, "forbidden");
    V2::node_local(&c, 1).get(LOCAL).await.ok();
    V2::node_tls(&c, 1, Some(&key))
        .get(LOCAL)
        .await
        .expect_error(403, "forbidden");
    c.shutdown_all().await;
}

// ═════════════════════════════ a worker's TLS listener answers 403 to /v2 ═════════════════════════════

/// Keeps the daemon's own log (DEBUG and up for the crate) in memory, so a test can scan it for a
/// credential. Must run before the harness's `Cluster::new` installs its own subscriber.
mod daemon_log {
    use std::io::Write;
    use std::sync::{Arc, Mutex, OnceLock};

    static LOGS: OnceLock<Arc<Mutex<Vec<u8>>>> = OnceLock::new();
    const CAP: usize = 128 << 20;

    struct Sink(Arc<Mutex<Vec<u8>>>);

    impl Write for Sink {
        fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
            let mut g = self.0.lock().unwrap();
            if g.len() < CAP {
                g.extend_from_slice(buf);
            }
            Ok(buf.len())
        }
        fn flush(&mut self) -> std::io::Result<()> {
            Ok(())
        }
    }

    pub fn capture() {
        use tracing_subscriber::Layer;
        use tracing_subscriber::layer::SubscriberExt;
        use tracing_subscriber::util::SubscriberInitExt;
        LOGS.get_or_init(|| {
            let buf = Arc::new(Mutex::new(Vec::new()));
            let sink = buf.clone();
            let layer = tracing_subscriber::fmt::layer()
                .with_ansi(false)
                .with_writer(move || Sink(sink.clone()))
                .with_filter(
                    tracing_subscriber::filter::Targets::new()
                        .with_target("nabedra_container_apps", tracing::Level::DEBUG)
                        .with_default(tracing::Level::WARN),
                );
            let _ = tracing_subscriber::registry().with(layer).try_init();
            buf
        });
    }

    pub fn text() -> String {
        let buf = LOGS.get().expect("daemon_log::capture() has not run");
        String::from_utf8_lossy(&buf.lock().unwrap()).into_owned()
    }
}

/// Every `/v2` route of v2.md (sections 11.x, 13) with a path that fills its parameters, the local
/// routes, then pairs a method does not have there: a worker's listener answers by the path
/// family only.
const V2_ROUTES: &[(&str, &str)] = &[
    ("GET", "/v2/info"),
    ("GET", "/v2/cluster/status"),
    ("GET", "/v2/cluster/resources"),
    ("GET", "/v2/cluster/metrics"),
    ("POST", "/v2/apps:deploy"),
    ("GET", "/v2/deployments/d-1"),
    ("GET", "/v2/events"),
    ("GET", "/v2/backup"),
    ("GET", "/v2/restore-authority"),
    ("GET", "/v2/apps"),
    ("GET", "/v2/apps/web"),
    ("PUT", "/v2/apps/web"),
    ("DELETE", "/v2/apps/web"),
    ("POST", "/v2/apps/web:start"),
    ("POST", "/v2/apps/web:stop"),
    ("POST", "/v2/apps/web:restart"),
    ("POST", "/v2/apps/web:rollback"),
    ("GET", "/v2/apps/web/status"),
    ("GET", "/v2/apps/web/metrics"),
    ("GET", "/v2/apps/web/pods"),
    ("GET", "/v2/apps/web/logs"),
    ("GET", "/v2/apps/web/history"),
    ("GET", "/v2/apps/web/deliveries"),
    ("GET", "/v2/apps/web/volumes/data"),
    ("GET", "/v2/apps/web/volumes/data/status"),
    ("POST", "/v2/images:resolve"),
    ("GET", "/v2/machines"),
    ("GET", "/v2/machines/0123456789abcdef"),
    ("GET", "/v2/machines/0123456789abcdef/resources"),
    ("GET", "/v2/machines/0123456789abcdef/metrics"),
    ("GET", "/v2/machines/0123456789abcdef/pods"),
    ("POST", "/v2/machines:invite"),
    ("POST", "/v2/machines/0123456789abcdef:label"),
    ("POST", "/v2/machines/0123456789abcdef:drain"),
    ("GET", "/v2/machines/0123456789abcdef/drain"),
    ("DELETE", "/v2/machines/0123456789abcdef"),
    ("GET", "/v2/volumes"),
    ("POST", "/v2/volumes/vol-1:ready"),
    ("POST", "/v2/volumes/vol-1:detached"),
    ("POST", "/v2/volumes/vol-1:failed"),
    ("POST", "/v2/tokens"),
    ("POST", "/v2/tokens/tok-1:confirm"),
    ("GET", "/v2/tokens"),
    ("DELETE", "/v2/tokens/tok-1"),
    ("GET", "/v2/secrets"),
    ("GET", "/v2/secrets/s"),
    ("PUT", "/v2/secrets/s"),
    ("POST", "/v2/secrets/s:rotate"),
    ("DELETE", "/v2/secrets/s"),
    ("GET", "/v2/registries"),
    ("PUT", "/v2/registries/ghcr.io"),
    ("POST", "/v2/registries/ghcr.io:test"),
    ("GET", "/v2/connections"),
    ("PUT", "/v2/connections/c1"),
    ("DELETE", "/v2/connections/c1"),
    ("GET", "/v2/crons"),
    ("PUT", "/v2/crons/nightly"),
    ("DELETE", "/v2/crons/nightly"),
    ("POST", "/v2/crons/nightly:pause"),
    ("POST", "/v2/crons/nightly/runs"),
    ("GET", "/v2/runs"),
    ("GET", "/v2/runs/run-1"),
    ("POST", "/v2/runs/run-1:cancel"),
    ("GET", "/v2/runs/run-1/logs"),
    ("GET", "/v2/webhooks"),
    ("PUT", "/v2/webhooks/w"),
    ("POST", "/v2/webhooks/w:test"),
    ("GET", "/v2/webhooks/w/deliveries"),
    ("GET", "/v2/usage"),
    ("POST", "/v2/usage:costs"),
    ("GET", "/v2/prices"),
    ("PUT", "/v2/prices"),
    ("DELETE", "/v2/prices"),
    // The local routes (§11.13): over TLS a worker answers them like every other `/v2` path.
    ("GET", "/v2/local/status"),
    ("POST", "/v2/local/init"),
    ("POST", "/v2/local/join"),
    ("POST", "/v2/local/leave"),
    ("POST", "/v2/local/backup"),
    ("GET", "/v2/local/webhooks"),
    ("POST", "/v2/local/webhooks"),
    ("PUT", "/v2/local/webhooks/hook"),
    ("DELETE", "/v2/local/webhooks/hook"),
    ("POST", "/v2/local/webhooks/hook:test"),
    ("GET", "/v2/local/webhooks/hook/deliveries"),
    // Methods those paths do not have, paths that exist nowhere, and the bare family.
    ("DELETE", "/v2/info"),
    ("PUT", "/v2/cluster/status"),
    ("PATCH", "/v2/apps/web"),
    ("POST", "/v2/apps"),
    ("HEAD", "/v2/apps"),
    ("PATCH", "/v2/secrets/s"),
    ("GET", "/v2/no/such/route"),
    ("GET", "/v2/./apps"),
    ("GET", "/v2/"),
    ("GET", "/v2"),
    ("POST", "/v2:deploy"),
];

/// The body a request of `method` carries (valid for the routes that read one, so a call that
/// slipped through to a handler would change something).
fn route_body(path: &str, method: &str) -> Option<Value> {
    if !matches!(method, "POST" | "PUT" | "PATCH") {
        return None;
    }
    Some(if path.starts_with("/v2/apps/web") && method == "PUT" {
        json!({"id": "web", "pod_spec": {"image": "fixture/web:1", "port": 8080,
                                         "cpu": 0.1, "memory": 134_217_728u64}, "scale": 1})
    } else if path.starts_with("/v2/secrets/") {
        json!({"value": "planted-by-a-worker-call"})
    } else if path == "/v2/tokens" {
        json!({"scope": "admin", "expires_in": null, "max_uses": null, "labels": null})
    } else if path == "/v2/machines:invite" {
        json!({"role": "worker", "labels": {}, "expires_in": 60000, "max_uses": 1})
    } else {
        json!({})
    })
}

/// What a controller shows of the cluster that a call to a worker could change: the cluster
/// revision, the apps, secrets, tokens, registries, crons, webhooks, connections and machines it
/// lists, and the number of events committed.
async fn fingerprint(api: &V2) -> Value {
    let mut out = json!({"revision": api.revision().await});
    for (name, path) in [
        ("apps", "/v2/apps"),
        ("secrets", "/v2/secrets"),
        ("tokens", "/v2/tokens"),
        ("registries", "/v2/registries"),
        ("crons", "/v2/crons"),
        ("webhooks", "/v2/webhooks"),
        ("connections", "/v2/connections"),
        ("machines", "/v2/machines"),
    ] {
        let items = api.list_all(path, &[]).await;
        // Machines carry live numbers (heartbeats): identity and status only.
        out[name] = if name == "machines" {
            Value::Array(
                items
                    .iter()
                    .map(|m| json!([m["id"], m["status"], m["role"], m["labels"]]))
                    .collect(),
            )
        } else {
            Value::Array(items)
        };
    }
    out["events"] = json!(api.events_after(0, &[]).await.len());
    out
}

/// DECISIONS 49, v2.md §11.13, COR-024, SEC-035: a worker's TLS listener answers `403 forbidden`
/// to every `/v2/*` path and method, with the standard error body and a request id (the header
/// and the body's agree), with no key, the admin key, a read key, a join token, a revoked key
/// and a garbage key, before any key is looked at, and without the `X-NCA-API-Version` header.
/// The route table (`V2_ROUTES`, 95 pairs from v2.md's route list: the routes, the local
/// routes, methods a route does not have, unknown paths, the bare `/v2`) is sent with each of
/// the six credentials. Nothing changes: the controller's revision, apps, secrets, tokens,
/// registries, crons, webhooks, connections, machines and event count are the same afterwards, a
/// `PUT` that would create an app created none, and no credential that was sent appears in the
/// daemon's log. Paths outside `/v2` answer what they answered before: `404 not_found`
/// (`/`, `/v1/apps`, `/v20/apps`, `/V2/apps`, `/healthz`, `/v2x`). Controls: a voting controller
/// and a controller outside the Raft group answer `401` without a key, `200` to the admin key,
/// `404` to an unknown `/v2` path and `403` to the local routes over TLS; the worker's own
/// socket serves a local route (so a `403` is not a broken listener); the scan for credentials in
/// the log does find one it is shown.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_workers_tls_listener_answers_403_to_every_v2_path_and_method() {
    daemon_log::capture();
    let mut c = Cluster::new(220).await;
    for _ in 0..5 {
        c.add_node(NodeOpts::default()).await;
    }
    c.init(0).await;
    for i in 1..4 {
        c.join(i).await;
    }
    c.wait_voters(3).await;
    c.join_as(4, "join").await;
    let admin_key = admin_credential(&c);
    let voter = V2::node_tls(&c, 0, Some(&admin_key));
    let standby = V2::node_tls(&c, 3, Some(&admin_key));
    let read_key = scoped_credential(&c, 0, "read").await;
    let join_token = voter
        .create_token("join-as-worker", Some(600_000), Some(5))
        .await;
    // A key that existed and was revoked.
    let doomed = voter.create_token("read", None, None).await;
    voter
        .delete(&format!("/v2/tokens/{}", enc(&doomed.id)))
        .await
        .ok();
    let revoked = doomed.value.clone();
    let garbage = "nca_v1.not-a-key.garbage".to_string();
    let worker_addr = c.nodes[4].listen();

    // Controls: the controllers answer as they did, the worker's socket serves a local route.
    for (name, node, api) in [
        ("voter", 0usize, &voter),
        ("standby controller", 3, &standby),
    ] {
        V2::node_tls(&c, node, None)
            .get("/v2/apps")
            .await
            .expect_error(401, "unauthenticated");
        assert_eq!(api.get("/v2/apps").await.status, 200, "{name}");
        api.get("/v2/no/such/route")
            .await
            .expect_error(404, "not_found");
        api.get("/v2/local/webhooks")
            .await
            .expect_error(403, "forbidden");
    }
    V2::node_local(&c, 4).get(LOCAL).await.ok();

    let before = fingerprint(&voter).await;
    let credentials: [(&str, Option<String>); 6] = [
        ("no key", None),
        ("admin key", Some(admin_key.clone())),
        ("read key", Some(read_key.clone())),
        ("join token", Some(join_token.value.clone())),
        ("revoked key", Some(revoked.clone())),
        ("garbage key", Some(garbage.clone())),
    ];
    let mut pairs = 0;
    let mut wrong: Vec<String> = Vec::new();
    for (method, path) in V2_ROUTES {
        for (who, key) in &credentials {
            let client = V2::tls(worker_addr, key.as_deref());
            let mut call = client.call(method, path);
            if let Some(b) = route_body(path, method) {
                call = call.json(b);
            }
            let r = call.send().await;
            pairs += 1;
            // A HEAD answer has no body to hold the envelope: its status and request id.
            if *method == "HEAD" {
                if r.status != 403 || !r.header("x-request-id").is_some_and(is_request_id) {
                    wrong.push(format!("{method} {path} ({who}): {}", r.summary()));
                }
                continue;
            }
            match r.error() {
                Some(e)
                    if r.status == 403
                        && e.code == "forbidden"
                        && is_request_id(&e.request_id)
                        && r.header("x-request-id") == Some(e.request_id.as_str()) => {}
                _ => wrong.push(format!("{method} {path} ({who}): {}", r.summary())),
            }
        }
    }
    // Without the version header.
    for (method, path) in [
        ("GET", "/v2/apps"),
        ("PUT", "/v2/apps/web"),
        ("GET", "/v2/info"),
    ] {
        let client = V2::tls(worker_addr, Some(&admin_key));
        let r = client
            .call(method, path)
            .json(json!({}))
            .no_version()
            .send()
            .await;
        if r.status != 403 || r.error().is_none_or(|e| e.code != "forbidden") {
            wrong.push(format!(
                "{method} {path} (no version header): {}",
                r.summary()
            ));
        }
    }
    let client = V2::tls(worker_addr, Some(&admin_key));
    let odd = client.call("GET", "/v2/apps").version("999").send().await;
    eprintln!(
        "A WORKER with X-NCA-API-Version: 999 answers {}",
        odd.summary()
    );
    assert!(V2_ROUTES.len() >= 40, "{} route pairs", V2_ROUTES.len());
    assert!(
        wrong.is_empty(),
        "{} of {pairs} calls to a worker's TLS listener were not 403 forbidden with the standard \
         body:\n{}",
        wrong.len(),
        wrong
            .iter()
            .take(25)
            .cloned()
            .collect::<Vec<_>>()
            .join("\n")
    );

    // Paths outside `/v2` answer what they answered before: not found.
    for path in ["/", "/v1/apps", "/v20/apps", "/V2/apps", "/healthz", "/v2x"] {
        client.get(path).await.expect_error(404, "not_found");
    }

    // Nothing changed, and the PUT that carried a valid body created nothing.
    let after = fingerprint(&voter).await;
    assert_eq!(before, after, "a call to the worker changed the cluster");
    voter
        .get("/v2/apps/web")
        .await
        .expect_error(404, "not_found");
    voter
        .get("/v2/secrets/s")
        .await
        .expect_error(404, "not_found");
    // The read key still works (nothing revoked it) and the revoked one still does not.
    assert_eq!(
        V2::node_tls(&c, 1, Some(&read_key))
            .get("/v2/apps")
            .await
            .status,
        200
    );
    assert_eq!(
        V2::node_tls(&c, 1, Some(&revoked))
            .get("/v2/apps")
            .await
            .status,
        401
    );

    // No credential that was sent is in the daemon's log. Control: the scan finds one it is shown.
    let log = daemon_log::text();
    assert!(
        log.len() > 2000,
        "the daemon's log was not captured ({} bytes)",
        log.len()
    );
    let needles: Vec<(&str, &str)> = vec![
        ("admin key", admin_key.as_str()),
        ("read key", read_key.as_str()),
        ("join token", join_token.value.as_str()),
        ("revoked key", revoked.as_str()),
        ("garbage key", garbage.as_str()),
    ];
    let shown = format!("a log line that holds {read_key} by mistake");
    assert!(
        !support::v2_secrets_events::find_leaks(shown.as_bytes(), &needles[1..2]).is_empty(),
        "the scan cannot see a key it is shown"
    );
    let leaks = support::v2_secrets_events::find_leaks(log.as_bytes(), &needles);
    assert!(
        leaks.is_empty(),
        "credentials in the daemon's log: {leaks:?}"
    );
    c.shutdown_all().await;
}
