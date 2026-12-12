//! Credentials of the `/v2` admin API (docs/api/v2.md §2 to §4, §6.1, §11.1, §11.4, §11.6, §16;
//! plans/1.1.0/cluster.md "API key format", cluster/tokens.md, cluster/machines.md `invite`):
//! API keys, scopes, tokens, join tokens, the `/v2/info` handshake, the admin certificate.
//!
//! Test ids (cluster address ranges) 44-49, helpers in `support/v2_auth.rs`:
//!
//! | id | tests |
//! |---|---|
//! | 44 | `keys_*`: the key, the answers to bad credentials, shown once, never in outputs, `/v2/info` |
//! | 45 | `scopes_*`: the §4 matrix, the infrastructure limits, join tokens on the admin API |
//! | 46 | `tokens_*`: two-step issuance, collection, replay, list and revoke, defaults and limits |
//! | 47 | `invite_*`, `join_*`: invites, labels, roles, uses, expiry, retries, CA pinning |
//! | 48 | `controllers_*`: one key on three controllers, revoke, leader change, restarts |
//! | 49 | `admin_cert_*`: the admin certificate and the SANs |
//!
//! Each test names the rubric records it covers (`docs/testing/daemon/rubrics/`). A control
//! next to each assertion shows it can fail: the same call with a valid credential succeeds,
//! the scanner finds a planted secret, the verified handshake of a wrong name fails. Where the
//! product has no seam the test says so (the 5-minute token collection runs with a clock the
//! test chooses, see `collect_unconfirmed`).
//!
//! Run: `cg test --locked --features integration-faults,legacy-v1 --test v2_auth`.

mod support;

use serde_json::{Value, json};
use std::net::{IpAddr, SocketAddr};
use std::time::Duration;
use support::Cluster;
use support::LONG;
use support::v2::*;
use support::v2_auth::*;

/// The one answer to every failed credential check (v2.md §3.2).
const INVALID: &str = "invalid or expired credential";

fn tls(c: &Cluster, idx: usize, key: &str) -> V2 {
    V2::node_tls(c, idx, Some(key))
}

fn cluster_id_of(c: &Cluster) -> String {
    c.init_result
        .as_ref()
        .expect("init result")
        .cluster_id
        .hyphenated()
        .to_string()
}

/// The body of an error answer is the envelope and nothing else: no resource data.
#[track_caller]
fn only_the_envelope(r: &Resp) {
    let keys: Vec<&String> = r
        .json
        .as_object()
        .unwrap_or_else(|| panic!("not a JSON object: {}", r.summary()))
        .keys()
        .collect();
    assert_eq!(
        keys,
        ["error"],
        "an error answer carries only `error`: {}",
        r.summary()
    );
}

/// The five credentials of every scope, issued through `/v2` and confirmed.
struct Creds {
    admin: String,
    read: String,
    infra: String,
    worker: String,
    controller: String,
}

async fn creds(c: &Cluster) -> Creds {
    let admin_key = admin_credential(c);
    let admin = V2::node_tls(c, 0, Some(&admin_key));
    Creds {
        read: admin.create_token("read", None, None).await.value,
        infra: admin.create_token("infrastructure", None, None).await.value,
        worker: admin.invite("worker", None, None, None).await.value,
        controller: admin.invite("controller", None, None, None).await.value,
        admin: admin_key,
    }
}

// ═════════════════════════════ 44: the key ═════════════════════════════

/// COR-201 (format, metadata, secret size), SEC-201 (the CA of the key verifies the admin
/// listener at the advertised address), SEC-028 (the server presents a certificate, never an
/// unverifiable one). Control: a CA the key does not carry fails the same handshake.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn keys_init_key_names_this_cluster_and_its_ca_verifies_the_admin_listener() {
    let _g = lock(&[44]).await;
    let mut c = single_node(44).await;
    let key = admin_credential(&c);
    let init = c.init_result.clone().expect("init result");
    assert!(key.starts_with("nca_v1."), "init returns an nca_v1 key");

    // v2.md §3.1: exactly these four keys, written in this order; version 1.
    let p = parse_key(&key);
    let mut names: Vec<&str> = p
        .meta
        .as_object()
        .expect("object")
        .keys()
        .map(String::as_str)
        .collect();
    names.sort_unstable();
    assert_eq!(
        names,
        ["ca_certificate", "cluster_id", "token_id", "version"]
    );
    let at: Vec<usize> = [
        "\"version\"",
        "\"cluster_id\"",
        "\"token_id\"",
        "\"ca_certificate\"",
    ]
    .iter()
    .map(|k| {
        p.meta_text
            .find(k)
            .unwrap_or_else(|| panic!("{k} in {}", p.meta_text))
    })
    .collect();
    assert!(
        at.windows(2).all(|w| w[0] < w[1]),
        "metadata key order: {}",
        p.meta_text
    );
    assert_eq!(p.meta["version"], json!(1));
    assert_eq!(p.meta["cluster_id"], json!(cluster_id_of(&c)));
    let token_id = p.meta["token_id"].as_str().expect("token_id");
    assert!(
        token_id.len() == 12
            && token_id
                .bytes()
                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b)),
        "token_id is 12 lowercase hex characters: {token_id}"
    );
    let ca = ca_of_key(&key);
    assert!(
        ca.starts_with("-----BEGIN CERTIFICATE-----"),
        "the issuer writes PEM"
    );
    assert_eq!(
        hex::encode(sha256(&pem_der(&ca))),
        init.ca_fingerprint,
        "the CA in the key is the cluster CA init reported"
    );
    assert_eq!(p.secret.len(), 32, "the secret is 32 random bytes");

    // The CA verifies the admin listener at the listen and at the advertised address.
    let node = &c.nodes[0];
    let ca_cn = cert_info(&pem_der(&ca)).subject_cn;
    for addr in [node.listen(), node.advertise()] {
        let ans = verified_get(addr, &addr.ip().to_string(), &ca, Some(&key), "/v2/info")
            .await
            .unwrap_or_else(|e| panic!("verified handshake with {addr}: {e}"));
        assert_eq!(ans.status, 200, "{addr}: {}", ans.body);
        let info: Value = serde_json::from_str(&ans.body).expect("info JSON");
        assert_eq!(info["cluster_id"], p.meta["cluster_id"]);
        let leaf = cert_info(&ans.chain[0]);
        assert!(
            leaf.server_auth && !leaf.client_auth,
            "server authentication only: {leaf:?}"
        );
        assert!(!leaf.is_ca, "the leaf is not a CA: {leaf:?}");
        assert_eq!(leaf.issuer_cn, ca_cn, "the leaf is signed by the key's CA");
        let now = now_ms() / 1000;
        assert!(
            leaf.not_before <= now && now < leaf.not_after,
            "valid now: {leaf:?}"
        );
    }

    // Control: a CA that is not the key's refuses the very same handshake.
    let e = verified_get(
        node.listen(),
        &node.listen().ip().to_string(),
        &unrelated_ca_pem(),
        Some(&key),
        "/v2/info",
    )
    .await
    .expect_err("a foreign CA must not verify the admin certificate");
    assert!(e.contains("UnknownIssuer"), "refused for its issuer: {e}");
    c.shutdown_all().await;
}

/// SEC-028, COR-201 (altered key), COR-202 (foreign key), IDM-204/§3.2: every credential the
/// server cannot accept is `401 unauthenticated` with the same message and no data, on a read,
/// a write and the token route, and changes nothing. A valid join token is `403` (§4), never
/// `200`, and spends no use. Control: the unaltered key is accepted on the same four calls.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn keys_bad_credentials_get_one_answer_and_change_nothing() {
    let _g = lock(&[44, 49]).await;
    let mut c = single_node(44).await;
    let mut other = single_node(49).await;
    let cid = cluster_id_of(&c);
    let key = admin_credential(&c);
    let key_other = admin_credential(&other);
    let admin = tls(&c, 0, &key);
    let legacy = legacy_admin_bearer(&c, 0).await;
    let read = admin.create_token("read", None, None).await;
    let worker = admin.invite("worker", None, None, None).await;
    let controller = admin.invite("controller", None, None, None).await;
    let unconfirmed_key = admin
        .create_token_resp(
            json!({"scope": "admin", "expires_in": null, "max_uses": null, "labels": null}),
        )
        .await
        .ok()["value"]
        .as_str()
        .expect("value")
        .to_string();
    let unconfirmed_join = admin.invite_resp(json!({"role": "worker"})).await.ok()["value"]
        .as_str()
        .expect("value")
        .to_string();
    let revoked = admin.create_token("read", None, None).await;
    admin
        .delete(&format!("/v2/tokens/{}", enc(&revoked.id)))
        .await
        .ok();
    let (head, _) = key.rsplit_once('.').expect("parts");
    let meta_only = key.rsplit_once('.').expect("parts").0.to_string();
    let secret_text = parse_key(&key).secret_text;

    let cases: Vec<(&str, String)> = vec![
        (
            "metadata names another cluster id",
            key_with_meta(
                &key,
                "cluster_id",
                json!(uuid::Uuid::new_v4().hyphenated().to_string()),
            ),
        ),
        ("the real key of another cluster", key_other.clone()),
        (
            "one bit of the secret flipped",
            key_with_flipped_secret(&key),
        ),
        (
            "first secret character changed",
            key_with_changed_secret_char(&key),
        ),
        ("truncated by 5 characters", key_truncated(&key, 5)),
        ("secret cut off, metadata only", meta_only),
        ("empty secret", format!("{head}.")),
        ("a fourth part", format!("{key}.x")),
        (
            "unknown token id",
            key_with_meta(&key, "token_id", json!("000000000000")),
        ),
        (
            "metadata version 2",
            key_with_meta(&key, "version", json!(2)),
        ),
        (
            "metadata is not JSON",
            format!("nca_v1.bm90LWpzb24.{secret_text}"),
        ),
        ("another prefix", key.replacen("nca_v1", "nca_v2", 1)),
        ("a 1.0.0 bearer, valid in the state", legacy.clone()),
        (
            "a 1.0.0 bearer, unknown",
            nabedra_container_apps::auth::generate_token().bearer,
        ),
        ("garbage", "hello".to_string()),
        ("a key revoked a moment ago", revoked.value.clone()),
        ("a key never confirmed", unconfirmed_key),
        ("a join token never confirmed", unconfirmed_join),
    ];
    let before = admin.state_digest().await;
    let mut messages = Vec::new();
    for (label, cred) in &cases {
        let v2 = tls(&c, 0, cred);
        let probes = [
            v2.get("/v2/info").await,
            v2.get("/v2/apps").await,
            v2.put("/v2/apps/refused-x", app_json("refused-x").build())
                .await,
            v2.post(
                "/v2/tokens",
                json!({"scope": "admin", "expires_in": null, "max_uses": null, "labels": null}),
            )
            .await,
        ];
        for r in probes {
            let e = r.expect_error(401, "unauthenticated");
            assert_eq!(e.message, INVALID, "{label}: {}", r.summary());
            r.assert_v2_headers(Some(&cid));
            only_the_envelope(&r);
            messages.push(e.message);
        }
    }
    assert!(
        messages.iter().all(|m| m == INVALID),
        "one message for every failure"
    );
    assert_eq!(
        admin.state_digest().await,
        before,
        "refused calls change nothing"
    );

    // Not a credential at all: 401, whatever the message. Not in the header: ignored.
    let anon = V2::node_tls(&c, 0, None);
    anon.get("/v2/info")
        .await
        .expect_error(401, "unauthenticated");
    let r = anon
        .raw(
            "GET",
            "/v2/info",
            &[],
            None,
            &[("authorization", "Basic YTpi")],
        )
        .await;
    r.expect_error(401, "unauthenticated");
    let r = anon
        .raw(
            "GET",
            "/v2/info",
            &[("token", &key), ("api_key", &key)],
            None,
            &[("cookie", &format!("token={key}"))],
        )
        .await;
    r.expect_error(401, "unauthenticated");

    // A join token is a credential of the join scopes only: 403 on the admin API, no data,
    // and not one use spent.
    for (label, token) in [("worker", &worker), ("controller", &controller)] {
        let v2 = tls(&c, 0, &token.value);
        for r in [
            v2.get("/v2/info").await,
            v2.get("/v2/apps").await,
            v2.put("/v2/apps/refused-x", app_json("refused-x").build())
                .await,
            v2.get("/v2/tokens").await,
        ] {
            r.expect_error(403, "forbidden");
            only_the_envelope(&r);
        }
        let row = admin
            .token_row(&token.id)
            .await
            .expect("join token is listed");
        assert_eq!(row["uses_left"], json!(1), "the {label} token kept its use");
    }
    // The inner bearer of a join token is not an admin credential either.
    tls(&c, 0, &inner_bearer(&worker.value))
        .get("/v2/info")
        .await
        .expect_error(401, "unauthenticated");

    // A header a client sets does not change who it is (SEC-028).
    let r = tls(&c, 0, &read.value)
        .call("PUT", "/v2/apps/refused-x")
        .json(app_json("refused-x").build())
        .header("x-forwarded-for", "127.0.0.1")
        .header("x-forwarded-user", "admin")
        .header("x-nca-principal", "admin")
        .header("x-nca-scope", "admin")
        .header("x-nca-machine-id", "0000000000000001")
        .send()
        .await;
    r.expect_error(403, "forbidden");
    assert_eq!(admin.state_digest().await, before);

    // Control: the key itself is accepted on the same four calls, and the other cluster's key
    // is accepted by the other cluster (so it is the cluster, not the key, that refused it).
    assert_eq!(admin.get("/v2/info").await.status, 200);
    assert_eq!(admin.get("/v2/apps").await.status, 200);
    assert_eq!(
        admin
            .put("/v2/apps/refused-x", app_json("refused-x").build())
            .await
            .status,
        200
    );
    assert_eq!(
        admin
            .post("/v2/tokens", json!({"scope": "read"}))
            .await
            .status,
        201
    );
    assert_eq!(tls(&other, 0, &key_other).get("/v2/info").await.status, 200);
    tls(&other, 0, &key)
        .get("/v2/info")
        .await
        .expect_error(401, "unauthenticated");
    c.shutdown_all().await;
    other.shutdown_all().await;
}

/// COR-201 (30 keys: distinct secrets of at least 16 bytes, each connects with its own scope,
/// each refused with one byte changed, shown once, no value in listings, also after a restart).
/// Control: the listing check also fails when the listing has a value (the needle scanner finds a
/// planted key, see `keys_secrets_never_appear_in_outputs_or_stores`).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn keys_thirty_keys_are_distinct_scoped_and_shown_once() {
    let _g = lock(&[44]).await;
    let mut c = single_node(44).await;
    let cid = cluster_id_of(&c);
    let admin_key = admin_credential(&c);
    let admin = tls(&c, 0, &admin_key);

    let mut issued = Vec::new();
    for _ in 0..10 {
        for scope in ["admin", "read", "infrastructure"] {
            issued.push(admin.create_token(scope, None, None).await);
        }
    }
    let mut secrets = std::collections::BTreeSet::new();
    secrets.insert(parse_key(&admin_key).secret);
    for t in &issued {
        let p = parse_key(&t.value);
        assert!(p.secret.len() >= 16, "at least 128 random bits");
        assert!(
            secrets.insert(p.secret.clone()),
            "a secret was issued twice"
        );
        assert_eq!(p.meta["token_id"], json!(t.id), "the key names its token");
        assert_eq!(p.meta["cluster_id"], json!(cid));
        assert_eq!(t.json["scope"], json!(t.scope));
        assert!(
            t.json["bootstrap"].is_null()
                && t.json["uses_left"].is_null()
                && t.json["expires_at"].is_null()
        );
        let info = tls(&c, 0, &t.value).get("/v2/info").await.ok();
        assert_eq!(
            info["scope"],
            json!(t.scope),
            "each key connects with its own scope"
        );
        let altered = key_with_flipped_secret(&t.value);
        tls(&c, 0, &altered)
            .get("/v2/info")
            .await
            .expect_error(401, "unauthenticated");
    }
    assert_eq!(secrets.len(), 31);

    // Shown once: no later call returns a key, before and after a restart.
    let needles: Vec<(String, Vec<u8>)> = issued
        .iter()
        .map(|t| t.value.as_str())
        .chain([admin_key.as_str()])
        .flat_map(credential_needles)
        .collect();
    for round in ["before restart", "after restart"] {
        let page = admin.get("/v2/tokens").await;
        assert!(
            find_needles(&answer_bytes(&page), &needles).is_empty(),
            "{round}: a key in the listing"
        );
        let rows = admin.list_all("/v2/tokens", &[]).await;
        assert!(
            rows.len() >= 31,
            "{round}: 30 issued keys and the init key are listed, got {}",
            rows.len()
        );
        for row in &rows {
            assert!(
                row["value"].is_null() && row["bootstrap"].is_null(),
                "{round}: {row}"
            );
        }
        for t in &issued {
            assert!(
                rows.iter().any(|r| r["id"] == json!(t.id)),
                "{round}: {} is listed",
                t.id
            );
        }
        if round == "before restart" {
            c.restart(0).await;
            // The same keys work on the restarted daemon.
            for t in issued.iter().take(3) {
                assert_eq!(
                    tls(&c, 0, &t.value).get("/v2/info").await.ok()["scope"],
                    json!(t.scope)
                );
            }
        }
    }
    c.shutdown_all().await;
}

/// SEC-204 (keys and join tokens in outputs), SEC-032 (no credential or secret in any store),
/// SEC-301 (no credential in the event log), COR-201 (the server keeps the hash). Captures every
/// answer of a scenario that issues, uses, misuses and revokes credentials of every kind, reads
/// every listing, and then searches the data directory of the stopped daemon for each
/// credential and each part of it in raw, hex, base64 and base64url. Positive control: the
/// SHA-256 of the admin secret IS in the store. Negative control: the same scanner finds a
/// credential planted in a file and in an answer. Daemon logs are not scanned (the harness
/// sends them to the test runner's capture).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn keys_secrets_never_appear_in_outputs_or_stores() {
    let _g = lock(&[44]).await;
    let mut c = single_node(44).await;
    let admin_key = admin_credential(&c);
    let admin = tls(&c, 0, &admin_key);
    let cr = creds(&c).await;
    let second_admin = admin.create_token("admin", None, None).await;
    let revoked = admin.create_token("read", None, None).await;
    let unconfirmed = admin
        .create_token_resp(json!({"scope": "infrastructure", "expires_in": null, "max_uses": null, "labels": null}))
        .await
        .ok();
    let unconfirmed_key = unconfirmed["value"].as_str().expect("value").to_string();
    admin
        .delete(&format!("/v2/tokens/{}", enc(&revoked.id)))
        .await
        .ok();

    let issued_values: Vec<String> = vec![
        admin_key.clone(),
        cr.read.clone(),
        cr.infra.clone(),
        cr.worker.clone(),
        cr.controller.clone(),
        second_admin.value.clone(),
        revoked.value.clone(),
        unconfirmed_key.clone(),
    ];
    let mut needles: Vec<(String, Vec<u8>)> = issued_values
        .iter()
        .map(String::as_str)
        .flat_map(credential_needles)
        .collect();
    // What clients present in error cases is also a credential that must not come back.
    let mut presented = vec![
        key_with_flipped_secret(&admin_key),
        key_with_changed_secret_char(&cr.read),
        key_truncated(&cr.infra, 7),
    ];
    for p in &presented {
        needles.push(("presented credential".into(), p.as_bytes().to_vec()));
        needles.push((
            "presented secret part".into(),
            parse_key_secret_text(p).into_bytes(),
        ));
    }

    // The scenario. Every answer is kept.
    let mut seen: Vec<Resp> = Vec::new();
    for path in [
        "/v2/info",
        "/v2/cluster/status",
        "/v2/cluster/resources",
        "/v2/tokens",
        "/v2/machines",
        "/v2/apps",
        "/v2/secrets",
        "/v2/registries",
        "/v2/connections",
        "/v2/crons",
        "/v2/webhooks",
        "/v2/runs",
        "/v2/volumes",
        "/v2/prices",
        "/v2/usage",
    ] {
        seen.push(admin.get(path).await);
    }
    for r in admin.events_after(0, &[]).await {
        seen.push(Resp {
            method: "GET".into(),
            path: "event".into(),
            status: 200,
            headers: Default::default(),
            body: serde_json::to_vec(&r).expect("event"),
            json: r,
        });
    }
    seen.push(admin.get("/v2/events").await);
    let machine = admin.machine_ids().await.remove(0);
    seen.push(admin.get(&format!("/v2/machines/{machine}")).await);
    // Every credential used where it does not belong, and every error path of the token routes.
    for cred in presented.drain(..).chain([
        cr.worker.clone(),
        cr.controller.clone(),
        cr.read.clone(),
        cr.infra.clone(),
        revoked.value.clone(),
        unconfirmed_key.clone(),
    ]) {
        let v2 = tls(&c, 0, &cred);
        for path in ["/v2/info", "/v2/tokens", "/v2/apps", "/v2/secrets"] {
            seen.push(v2.get(path).await);
        }
        seen.push(v2.post("/v2/tokens", json!({"scope": "read"})).await);
        seen.push(
            v2.post("/v2/machines:invite", json!({"role": "controller"}))
                .await,
        );
    }
    seen.push(
        admin
            .post("/v2/tokens", json!({"scope": "read", "max_uses": 3}))
            .await,
    );
    seen.push(admin.post("/v2/tokens", json!({"scope": "nope"})).await);
    seen.push(
        admin
            .post(
                "/v2/tokens",
                json!({"scope": "join-as-worker", "labels": {"Bad Key": "x"}}),
            )
            .await,
    );
    seen.push(admin.confirm_token(&revoked.id).await);
    seen.push(admin.confirm_token("000000000000").await);
    seen.push(
        tls(&c, 0, &second_admin.value)
            .confirm_token(&unconfirmed["id"].as_str().expect("id").to_string())
            .await,
    );
    seen.push(
        admin
            .delete(&format!("/v2/tokens/{}", enc(&revoked.id)))
            .await,
    );
    seen.push(admin.delete("/v2/tokens/000000000000").await);
    let j = joiner(&c, 1);
    seen.push(raw_join(&admin, &cr.worker, &j).await);
    seen.push(raw_join_bearer(&admin, Some(&cr.read), &j).await);
    seen.push(raw_join_bearer(&admin, Some(&admin_key), &j).await);
    seen.push(raw_join_bearer(&admin, Some(&inner_bearer(&cr.controller)), &joiner(&c, 2)).await);
    // The replay of an issuance may return its value again, to the same caller: that is the
    // one place a credential may appear. It is not part of `seen`.
    assert!(
        seen.len() > 60,
        "a scenario of at least 60 answers, got {}",
        seen.len()
    );
    for r in &seen {
        let hits = find_needles(&answer_bytes(r), &needles);
        assert!(
            hits.is_empty(),
            "a credential in an answer ({hits:?}): {}",
            r.summary()
        );
    }

    // The stores: stop the daemon, search every file of its directory.
    c.kill(0).await;
    let hits = scan_tree(&c.nodes[0].dir, &needles);
    assert!(hits.is_empty(), "credentials found at rest: {hits:?}");
    // Positive control: the hash the daemon keeps of the admin secret is there.
    let digest = sha256(&parse_key(&admin_key).secret);
    let wanted = [
        ("sha256 raw".to_string(), digest.clone()),
        ("sha256 hex".to_string(), hex::encode(&digest).into_bytes()),
    ];
    assert!(
        !scan_tree(&c.nodes[0].dir, &wanted).is_empty(),
        "the store holds the SHA-256 of the admin secret"
    );

    // Negative control: the scanner finds a credential planted in a file and in an answer.
    let dir = tempfile::tempdir().expect("tempdir");
    let planted = format!("junk{}junk", hex::encode(parse_key(&cr.read).secret));
    std::fs::write(dir.path().join("planted.bin"), planted).expect("write");
    assert!(
        !scan_tree(dir.path(), &needles).is_empty(),
        "the scanner finds a planted secret"
    );
    let mut leaky = seen[0].clone();
    leaky.body = format!("{{\"value\": \"{}\"}}", cr.worker).into_bytes();
    assert!(
        !find_needles(&answer_bytes(&leaky), &needles).is_empty(),
        "the scanner finds a leaked token"
    );
    c.shutdown_all().await;
}

/// The secret text of a key (its third part), for presented keys that may be malformed.
fn parse_key_secret_text(key: &str) -> String {
    key.rsplit('.').next().unwrap_or("").to_string()
}

/// v2.md §2 `GET /v2/info`: names the API version, this cluster, this controller and the
/// caller's scope for every key scope; join scopes get 403; a version header other than 2 is
/// `410 incompatible_api` before authentication; no header is accepted. COR-201 (cluster id the
/// key carries), EDGE-205 (the `/v2` side). Control: the answers differ by scope.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn keys_info_handshake_names_version_cluster_machine_and_scope() {
    let _g = lock(&[44]).await;
    let mut c = single_node(44).await;
    let cid = cluster_id_of(&c);
    let init = c.init_result.clone().expect("init");
    let cr = creds(&c).await;
    for (scope, key) in [
        ("admin", &cr.admin),
        ("read", &cr.read),
        ("infrastructure", &cr.infra),
    ] {
        let r = tls(&c, 0, key).get("/v2/info").await;
        r.assert_v2_headers(Some(&cid));
        let info = r.ok();
        assert_eq!(info["api_version"], json!(2));
        assert_eq!(info["cluster_id"], json!(cid));
        assert_eq!(
            info["cluster_id"],
            parse_key(key).meta["cluster_id"],
            "the id the key carries"
        );
        assert_eq!(info["cluster_name"], json!("t44"));
        assert_eq!(
            info["daemon_version"],
            json!(nabedra_container_apps::VERSION)
        );
        assert_eq!(info["machine_id"], json!(init.machine.to_string()));
        assert_eq!(info["scope"], json!(scope), "the caller's scope");
    }
    for key in [&cr.worker, &cr.controller] {
        let r = tls(&c, 0, key).get("/v2/info").await;
        r.expect_error(403, "forbidden");
        r.assert_v2_headers(Some(&cid));
    }
    let admin = tls(&c, 0, &cr.admin);
    for v in ["1", "3", "abc"] {
        for client in [
            &admin,
            &V2::node_tls(&c, 0, None),
            &tls(&c, 0, &key_with_flipped_secret(&cr.admin)),
        ] {
            let r = client.call("GET", "/v2/info").version(v).send().await;
            r.expect_error(410, "incompatible_api");
            r.assert_v2_headers(Some(&cid));
        }
    }
    assert_eq!(
        admin
            .call("GET", "/v2/info")
            .no_version()
            .send()
            .await
            .status,
        200
    );
    c.shutdown_all().await;
}

// ═════════════════════════════ 45: scopes ═════════════════════════════

/// What v2.md §4 lets each scope call, per route.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Class {
    /// `A`.
    Admin,
    /// `I` or admin (a read key is refused).
    InfraOrAdmin,
    /// `R` or admin.
    Read,
    /// `R I` or admin.
    ReadOrInfra,
    /// The Unix socket only: `403` over TLS for every scope.
    Local,
}
use Class::*;

fn allowed(class: Class, scope: &str) -> bool {
    match class {
        Admin => scope == "admin",
        InfraOrAdmin => matches!(scope, "admin" | "infrastructure"),
        Read => matches!(scope, "admin" | "read"),
        ReadOrInfra => matches!(scope, "admin" | "read" | "infrastructure"),
        Local => false,
    }
}

/// Every route of v2.md §11 (one row per method and action) except `POST /v2/join`, with ids
/// that name nothing. Written from §4 and the Scope column of §11, not from the router.
const ROUTES: &[(&str, &str, Class)] = &[
    ("GET", "/v2/info", ReadOrInfra),
    ("GET", "/v2/cluster/status", ReadOrInfra),
    ("GET", "/v2/cluster/resources", ReadOrInfra),
    ("GET", "/v2/cluster/metrics", Read),
    ("POST", "/v2/apps:deploy", Admin),
    ("GET", "/v2/deployments/d-0", Read),
    ("GET", "/v2/events", Read),
    ("GET", "/v2/backup", Admin),
    ("GET", "/v2/restore-authority", Admin),
    ("GET", "/v2/apps", Read),
    ("GET", "/v2/apps/gate-x", Read),
    ("PUT", "/v2/apps/gate-x", Admin),
    ("DELETE", "/v2/apps/gate-x", Admin),
    ("POST", "/v2/apps/gate-x:start", Admin),
    ("POST", "/v2/apps/gate-x:stop", Admin),
    ("POST", "/v2/apps/gate-x:restart", Admin),
    ("POST", "/v2/apps/gate-x:rollback", Admin),
    ("GET", "/v2/apps/gate-x/status", Read),
    ("GET", "/v2/apps/gate-x/metrics", Read),
    ("POST", "/v2/apps/gate-x/metrics", Admin),
    ("GET", "/v2/apps/gate-x/pods", Read),
    ("GET", "/v2/apps/gate-x/logs", Read),
    ("GET", "/v2/apps/gate-x/history", Read),
    ("GET", "/v2/apps/gate-x/deliveries", Read),
    ("GET", "/v2/apps/gate-x/volumes/v", ReadOrInfra),
    ("GET", "/v2/apps/gate-x/volumes/v/status", ReadOrInfra),
    ("POST", "/v2/images:resolve", Admin),
    ("GET", "/v2/machines", ReadOrInfra),
    ("POST", "/v2/machines:invite", InfraOrAdmin),
    ("GET", "/v2/machines/0000000000000000", ReadOrInfra),
    ("POST", "/v2/machines/0000000000000000:label", Admin),
    ("POST", "/v2/machines/0000000000000000:drain", InfraOrAdmin),
    ("DELETE", "/v2/machines/0000000000000000", InfraOrAdmin),
    (
        "GET",
        "/v2/machines/0000000000000000/resources",
        ReadOrInfra,
    ),
    ("GET", "/v2/machines/0000000000000000/metrics", ReadOrInfra),
    ("GET", "/v2/machines/0000000000000000/pods", ReadOrInfra),
    ("GET", "/v2/machines/0000000000000000/drain", ReadOrInfra),
    ("GET", "/v2/volumes", ReadOrInfra),
    ("POST", "/v2/volumes/v-0000000000000000:ready", InfraOrAdmin),
    (
        "POST",
        "/v2/volumes/v-0000000000000000:detached",
        InfraOrAdmin,
    ),
    (
        "POST",
        "/v2/volumes/v-0000000000000000:resized",
        InfraOrAdmin,
    ),
    (
        "POST",
        "/v2/volumes/v-0000000000000000:deleted",
        InfraOrAdmin,
    ),
    (
        "POST",
        "/v2/volumes/v-0000000000000000:failed",
        InfraOrAdmin,
    ),
    ("GET", "/v2/tokens", Admin),
    ("POST", "/v2/tokens", Admin),
    ("POST", "/v2/tokens/000000000000:confirm", InfraOrAdmin),
    ("DELETE", "/v2/tokens/000000000000", Admin),
    ("GET", "/v2/secrets", Read),
    ("GET", "/v2/secrets/gate-x", Read),
    ("PUT", "/v2/secrets/gate-x", Admin),
    ("DELETE", "/v2/secrets/gate-x", Admin),
    ("POST", "/v2/secrets/gate-x:rotate", Admin),
    ("GET", "/v2/registries", Read),
    ("GET", "/v2/registries/gate.example.com", Read),
    ("PUT", "/v2/registries/gate.example.com", Admin),
    ("DELETE", "/v2/registries/gate.example.com", Admin),
    ("POST", "/v2/registries/gate.example.com:test", Admin),
    ("GET", "/v2/connections", Read),
    ("GET", "/v2/connections/a-%3Eb%2Ftcp", Read),
    ("PUT", "/v2/connections/a-%3Eb%2Ftcp", Admin),
    ("DELETE", "/v2/connections/a-%3Eb%2Ftcp", Admin),
    ("GET", "/v2/crons", Read),
    ("GET", "/v2/crons/gate-x", Read),
    ("PUT", "/v2/crons/gate-x", Admin),
    ("DELETE", "/v2/crons/gate-x", Admin),
    ("POST", "/v2/crons/gate-x:pause", Admin),
    ("POST", "/v2/crons/gate-x:resume", Admin),
    ("POST", "/v2/crons/gate-x/runs", Admin),
    ("GET", "/v2/runs", Read),
    ("GET", "/v2/runs/r-0", Read),
    ("POST", "/v2/runs/r-0:cancel", Admin),
    ("GET", "/v2/runs/r-0/logs", Read),
    ("GET", "/v2/webhooks", Read),
    ("GET", "/v2/webhooks/gate-x", Read),
    ("PUT", "/v2/webhooks/gate-x", Admin),
    ("DELETE", "/v2/webhooks/gate-x", Admin),
    ("POST", "/v2/webhooks/gate-x:test", Admin),
    ("GET", "/v2/webhooks/gate-x/deliveries", Read),
    ("GET", "/v2/usage", Read),
    ("POST", "/v2/usage:costs", Read),
    ("GET", "/v2/prices", Read),
    ("PUT", "/v2/prices", Admin),
    ("DELETE", "/v2/prices", Admin),
    ("GET", "/v2/local/status", Local),
    ("POST", "/v2/local/init", Local),
    ("POST", "/v2/local/join", Local),
    ("POST", "/v2/local/leave", Local),
    ("POST", "/v2/local/backup", Local),
    ("GET", "/v2/local/webhooks", Local),
    ("POST", "/v2/local/webhooks", Local),
    ("GET", "/v2/local/webhooks/gate-x", Local),
    ("PUT", "/v2/local/webhooks/gate-x", Local),
    ("DELETE", "/v2/local/webhooks/gate-x", Local),
    ("POST", "/v2/local/webhooks/gate-x:test", Local),
    ("GET", "/v2/local/webhooks/gate-x/deliveries", Local),
];

async fn send_route(v2: &V2, method: &str, path: &str) -> Resp {
    let mut call = v2.call(method, path);
    if matches!(method, "POST" | "PUT") {
        call = call.json(json!({}));
    }
    call.send().await
}

/// A 404 the router gives (no route, unknown action), as opposed to an absent resource.
fn route_level_404(r: &Resp) -> bool {
    r.status == 404
        && r.error().is_some_and(|e| {
            e.message == "no such route"
                || e.message.starts_with("no action")
                || e.message.contains("needs an action")
        })
}

/// What one refused call must leave alone.
async fn light_digest(admin: &V2) -> Value {
    json!({
        "status": admin.cluster_status().await.ok(),
        "tokens": admin.token_ids().await,
        "events": admin.events_after(0, &[]).await.len(),
    })
}

/// SEC-202 (read and join scopes), SEC-203 (infrastructure), v2.md §4: every route of §11 against
/// every scope. A scope that may call a route reaches the handler (anything but 401, 403 or a
/// route-level 404); every other scope gets `403 forbidden`, an envelope without data, and
/// leaves the cluster revision, tokens, machines and events as they were. The two join scopes
/// are refused everywhere. Controls: admin reaches the handler on every row, the unauthenticated
/// caller gets 401, and the matrix has refusals and acceptances in every class (so a gate that
/// refuses or accepts everything fails it). The route list is the doc's: a new route needs a row.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn scopes_matrix_of_every_route_against_every_scope() {
    let _g = lock(&[45]).await;
    let mut c = single_node(45).await;
    let cr = creds(&c).await;
    let admin = tls(&c, 0, &cr.admin);
    let credentials = [
        ("admin", &cr.admin),
        ("read", &cr.read),
        ("infrastructure", &cr.infra),
        ("join-as-worker", &cr.worker),
        ("join-as-controller", &cr.controller),
    ];
    let mut bad: Vec<String> = Vec::new();
    let mut accepted = 0usize;
    let mut refused = 0usize;
    for (method, path, class) in ROUTES {
        for (scope, key) in credentials {
            let v2 = tls(&c, 0, key);
            let id = format!("{scope} {method} {path} ({class:?})");
            let digest = if allowed(*class, scope) {
                None
            } else {
                Some(admin.state_digest_light().await)
            };
            let r = send_route(&v2, method, path).await;
            if allowed(*class, scope) {
                accepted += 1;
                if matches!(r.status, 401 | 403 | 405) || route_level_404(&r) {
                    bad.push(format!("{id}: must reach the handler: {}", r.summary()));
                }
            } else {
                refused += 1;
                if !(r.status == 403 && r.error().is_some_and(|e| e.code == "forbidden")) {
                    bad.push(format!("{id}: must be 403 forbidden: {}", r.summary()));
                } else {
                    only_the_envelope(&r);
                    if Some(admin.state_digest_light().await) != digest {
                        bad.push(format!("{id}: a refused call changed the state"));
                    }
                }
            }
        }
        let r = send_route(&V2::node_tls(&c, 0, None), method, path).await;
        if r.status != 401 && *class != Local {
            bad.push(format!(
                "anonymous {method} {path}: must be 401: {}",
                r.summary()
            ));
        }
    }
    assert!(
        bad.is_empty(),
        "{} violations of the §4 matrix:\n{}",
        bad.len(),
        bad.join("\n")
    );
    assert!(
        accepted > 100 && refused > 150,
        "the matrix has both outcomes: {accepted} accepted, {refused} refused"
    );
    // The join scopes are never accepted on any row: 2 scopes x every row.
    let join_rows = ROUTES.len() * 2;
    assert!(
        refused >= join_rows,
        "every row is refused to both join scopes"
    );
    c.shutdown_all().await;
}

impl V2 {
    /// [`light_digest`] as a method, for the matrix.
    async fn state_digest_light(&self) -> Value {
        light_digest(self).await
    }
}

/// SEC-203 (infrastructure key), v2.md §4, §11.4: with a real worker in the cluster, the key
/// reads machines and volumes, issues and confirms worker invites (a `join-as-worker` token with
/// the default 15 minutes and one use), drains a worker, removes a worker and answers volume
/// events; it is `403` on apps, secrets, controller invites, every `tokens.create`, `tokens.revoke`,
/// registries, crons, connections, labels, and on draining or removing the control-plane voter,
/// which stays a voter; nothing changes. Control: the admin key, on the same shapes, is not
/// refused (and gets `409` rather than `403` on the voter).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn scopes_infrastructure_key_acts_on_workers_and_volumes_only() {
    let _g = lock(&[45]).await;
    let mut c = single_node(45).await;
    c.add_node(Default::default()).await;
    let controller = c.init_result.as_ref().expect("init").machine.to_string();
    let admin_key = admin_credential(&c);
    let admin = tls(&c, 0, &admin_key);
    let infra_key = admin.create_token("infrastructure", None, None).await.value;
    let infra2_key = admin.create_token("infrastructure", None, None).await.value;
    let infra = tls(&c, 0, &infra_key);
    let invite = admin.invite("worker", None, None, None).await;
    let worker = enrol(&mut c, 1, &invite.value, &[]).await.to_string();

    // ── allowed ──
    assert_eq!(
        infra.get("/v2/info").await.ok()["scope"],
        json!("infrastructure")
    );
    infra.cluster_status().await.ok();
    infra.get("/v2/cluster/resources").await.ok();
    let listed: Vec<String> = infra.machine_ids().await;
    assert!(
        listed.contains(&controller) && listed.contains(&worker),
        "machines: {listed:?}"
    );
    assert_eq!(
        infra.get(&format!("/v2/machines/{worker}")).await.ok()["role"],
        json!("worker")
    );
    assert_eq!(
        infra.get(&format!("/v2/machines/{controller}")).await.ok()["role"],
        json!("controller")
    );
    // Volumes: this build answers 503 "not available" for the listing (not implemented yet);
    // what the scope decides is that the answer is not a 401/403.
    let listing = infra.get("/v2/volumes").await;
    assert!(
        !matches!(listing.status, 401 | 403),
        "the infrastructure key lists volumes: {}",
        listing.summary()
    );
    let volume_answer = infra
        .post(
            "/v2/volumes/v-0000000000000000:failed",
            json!({"message": "x"}),
        )
        .await;
    assert!(
        !matches!(volume_answer.status, 401 | 403),
        "a volume answer reaches its handler: {}",
        volume_answer.summary()
    );

    let before = now_ms();
    let inv = infra
        .invite_resp(json!({"role": "worker", "labels": {"tier": "gold"}}))
        .await;
    assert_eq!(inv.status, 201, "{}", inv.summary());
    let t = inv.json.clone();
    assert_eq!(
        t["scope"],
        json!("join-as-worker"),
        "a worker invite is a join-as-worker token"
    );
    assert_eq!(t["uses_left"], json!(1), "one use by default");
    let expires = t["expires_at"].as_i64().expect("expires_at");
    assert!(
        (before + 15 * 60_000 - 10_000..=now_ms() + 15 * 60_000 + 10_000).contains(&expires),
        "15 minutes by default: {expires} vs {before}"
    );
    assert!(t["value"].as_str().is_some_and(|v| v.starts_with("ncaj_")));
    let id = t["id"].as_str().expect("id").to_string();
    let confirmed = infra.confirm_token(&id).await.ok();
    assert_eq!(confirmed["active"], json!(true));
    tls(&c, 0, &infra2_key)
        .confirm_token(&id)
        .await
        .expect_error(403, "forbidden");
    let row = admin
        .token_row(&id)
        .await
        .expect("the invite is a listed token");
    assert_eq!(
        (row["scope"].clone(), row["uses_left"].clone()),
        (json!("join-as-worker"), json!(1))
    );

    let drain = infra
        .post(&format!("/v2/machines/{worker}:drain"), json!({}))
        .await;
    assert_eq!(drain.status, 202, "{}", drain.summary());
    let state = infra
        .get(&format!("/v2/machines/{worker}/drain"))
        .await
        .ok();
    assert!(
        matches!(state["state"].as_str(), Some("running" | "completed")),
        "{state}"
    );
    // Removal of a worker record that never became a machine (a raw enrolment).
    let fake = admin.invite("worker", None, None, None).await;
    let joined = raw_join(&admin, &fake.value, &joiner(&c, 1)).await.ok();
    let fake_id = joined["machine"].as_str().expect("machine").to_string();
    assert_eq!(
        infra.delete(&format!("/v2/machines/{fake_id}")).await.ok()["removed"],
        json!(true)
    );
    assert!(
        !admin.machine_ids().await.contains(&fake_id),
        "the removed worker is gone"
    );

    // ── refused ──
    let digest = admin.state_digest().await;
    let admin_token_id = parse_key(&admin_key).meta["token_id"]
        .as_str()
        .expect("id")
        .to_string();
    let mut refused: Vec<(String, Resp)> = Vec::new();
    let mut add = |what: &str, r: Resp| refused.push((what.to_string(), r));
    add("deploy", infra.deploy(app_json("infra-x")).await);
    add(
        "deploy batch",
        infra.deploy_batch(vec![app_json("infra-x").build()]).await,
    );
    add("remove app", infra.remove_app("infra-x").await);
    add("stop app", infra.app_action("infra-x", "stop").await);
    add("list apps", infra.get("/v2/apps").await);
    add("events", infra.get("/v2/events").await);
    add("list secrets", infra.get("/v2/secrets").await);
    add("get secret", infra.get("/v2/secrets/s").await);
    add(
        "set secret",
        infra.put("/v2/secrets/s", json!({"value": "v"})).await,
    );
    add("list tokens", infra.get("/v2/tokens").await);
    add(
        "controller invite",
        infra
            .post("/v2/machines:invite", json!({"role": "controller"}))
            .await,
    );
    for scope in [
        "admin",
        "read",
        "infrastructure",
        "join-as-worker",
        "join-as-controller",
    ] {
        add(
            &format!("create {scope}"),
            infra.post("/v2/tokens", json!({"scope": scope})).await,
        );
    }
    add(
        "revoke the admin key",
        infra.delete(&format!("/v2/tokens/{admin_token_id}")).await,
    );
    add(
        "set registry",
        infra
            .put(
                "/v2/registries/ghcr.io",
                json!({"username": "u", "password": "p"}),
            )
            .await,
    );
    add("deploy cron", infra.put("/v2/crons/c1", json!({})).await);
    add(
        "deploy connection",
        infra.put("/v2/connections/a-%3Eb%2Ftcp", json!({})).await,
    );
    add(
        "label a worker",
        infra
            .post(
                &format!("/v2/machines/{worker}:label"),
                json!({"labels": {"a": "b"}}),
            )
            .await,
    );
    add(
        "drain the voter",
        infra
            .post(&format!("/v2/machines/{controller}:drain"), json!({}))
            .await,
    );
    add(
        "remove the voter",
        infra.delete(&format!("/v2/machines/{controller}")).await,
    );
    add(
        "force-remove the voter",
        infra
            .call("DELETE", &format!("/v2/machines/{controller}"))
            .query("force", "true")
            .send()
            .await,
    );
    add("backup", infra.get("/v2/backup").await);
    for (what, r) in &refused {
        r.expect_error(403, "forbidden");
        only_the_envelope(r);
        assert!(!what.is_empty());
    }
    assert!(refused.len() >= 25, "{} refusals checked", refused.len());
    assert_eq!(
        admin.state_digest().await,
        digest,
        "refused calls changed nothing"
    );
    assert_eq!(
        voter_ids(&admin).await,
        vec![controller.clone()],
        "the voter set is unchanged"
    );
    assert_eq!(
        admin.get("/v2/info").await.status,
        200,
        "the admin key was not revoked"
    );

    // ── control: the admin key is not refused on the same shapes ──
    admin.deploy(app_json("infra-x")).await.ok();
    assert_eq!(
        admin
            .post("/v2/machines:invite", json!({"role": "controller"}))
            .await
            .status,
        201
    );
    assert_eq!(
        admin
            .post("/v2/tokens", json!({"scope": "read"}))
            .await
            .status,
        201
    );
    let voter_drain = admin
        .post(&format!("/v2/machines/{controller}:drain"), json!({}))
        .await;
    assert_ne!(
        voter_drain.status,
        403,
        "admin is not refused by scope: {}",
        voter_drain.summary()
    );
    c.shutdown_all().await;
}

/// SEC-202 (join scopes), SEC-002 (no enrolment without a join token), SEC-005 (a worker gets no
/// signing authority), v2.md §4, §16: a join token reaches no admin route and keeps its use;
/// admin, read and infrastructure keys, a valid 1.0.0 bearer, garbage and no credential enrol
/// nothing on `POST /v2/join`; a worker join token enrols exactly one worker, which is not a
/// voter, and the answer carries no private key. Control: the same request with the worker join
/// token enrols.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn scopes_join_tokens_enrol_only_and_nothing_else_enrols() {
    let _g = lock(&[45]).await;
    let mut c = single_node(45).await;
    let controller = c.init_result.as_ref().expect("init").machine.to_string();
    let cr = creds(&c).await;
    let admin = tls(&c, 0, &cr.admin);
    let legacy = legacy_admin_bearer(&c, 0).await;

    // A join token on the admin API: refused, no data, no use spent.
    let digest = admin.state_digest().await;
    for token in [&cr.worker, &cr.controller] {
        let v2 = tls(&c, 0, token);
        for (method, path) in [
            ("GET", "/v2/apps"),
            ("GET", "/v2/tokens"),
            ("GET", "/v2/machines"),
            ("GET", "/v2/events"),
            ("GET", "/v2/secrets"),
            ("POST", "/v2/tokens"),
            ("POST", "/v2/machines:invite"),
            ("PUT", "/v2/apps/join-x"),
            ("GET", "/v2/info"),
            ("GET", "/v2/backup"),
        ] {
            let r = send_route(&v2, method, path).await;
            r.expect_error(403, "forbidden");
            only_the_envelope(&r);
        }
    }
    assert_eq!(admin.state_digest().await, digest);
    for t in [&cr.worker, &cr.controller] {
        let id = parse_join_row(&admin, t).await;
        assert_eq!(
            id["uses_left"],
            json!(1),
            "no use spent by the admin routes"
        );
    }

    // Nothing but a join token enrols.
    let machines = admin.machine_ids().await;
    let mut n = 0u8;
    for (what, bearer) in [
        ("admin key", Some(cr.admin.clone())),
        ("read key", Some(cr.read.clone())),
        ("infrastructure key", Some(cr.infra.clone())),
        ("1.0.0 admin bearer", Some(legacy)),
        ("garbage", Some("not-a-token".to_string())),
        ("no credential", None),
    ] {
        n += 1;
        let r = raw_join_bearer(&admin, bearer.as_deref(), &joiner(&c, n)).await;
        assert!(
            matches!(r.status, 401 | 403),
            "{what} must not enrol: {}",
            r.summary()
        );
        assert!(
            r.error().is_some(),
            "{what}: an error envelope: {}",
            r.summary()
        );
        assert!(
            r.json.get("machine").is_none(),
            "{what}: no identity in the answer"
        );
        if what == "no credential" {
            r.expect_error(401, "unauthenticated");
        }
    }
    assert_eq!(
        admin.machine_ids().await,
        machines,
        "no machine was registered"
    );

    // Control: the worker join token enrols one worker, and nothing like signing authority
    // comes with it.
    let r = raw_join(&admin, &cr.worker, &joiner(&c, 9)).await;
    assert_eq!(r.status, 200, "{}", r.summary());
    let text = r.text();
    assert!(
        r.json.get("control_plane").is_none(),
        "a worker gets no control-plane keys"
    );
    assert!(
        !text.contains("PRIVATE KEY"),
        "no private key in a worker's join answer"
    );
    let id = r.json["machine"].as_str().expect("machine").to_string();
    assert_eq!(admin.machine_ids().await.len(), machines.len() + 1);
    assert_eq!(
        admin.get(&format!("/v2/machines/{id}")).await.ok()["role"],
        json!("worker")
    );
    assert_eq!(
        voter_ids(&admin).await,
        vec![controller],
        "the worker is not a voter"
    );
    // The scanner would have seen a private key (control for the assertion above).
    assert!(
        find_needles(
            b"-----BEGIN PRIVATE KEY-----",
            &[("pk".into(), b"PRIVATE KEY".to_vec())]
        )
        .len()
            == 1
    );
    // A spent join token is an invalid credential like any other (401); one that has been used
    // and still has a use left reaches no admin route afterwards either (403).
    tls(&c, 0, &cr.worker)
        .get("/v2/apps")
        .await
        .expect_error(401, "unauthenticated");
    let two = admin.invite("worker", None, Some(600_000), Some(2)).await;
    joined_machine(&raw_join(&admin, &two.value, &joiner(&c, 10)).await);
    tls(&c, 0, &two.value)
        .get("/v2/apps")
        .await
        .expect_error(403, "forbidden");
    // The inner bearer alone is a 1.0.0-shaped credential: the admin API refuses it as invalid
    // (it is meant for `POST /v2/join` only).
    tls(&c, 0, &inner_bearer(&two.value))
        .get("/v2/apps")
        .await
        .expect_error(401, "unauthenticated");
    c.shutdown_all().await;
}

/// The listed row of a join token (by the id inside its inner bearer: `nca_tok_<id>_<secret>`).
async fn parse_join_row(admin: &V2, join_token: &str) -> Value {
    let bearer = inner_bearer(join_token);
    let id = bearer
        .strip_prefix("nca_tok_")
        .and_then(|r| r.split('_').next())
        .expect("bearer id")
        .to_string();
    admin
        .token_row(&id)
        .await
        .unwrap_or_else(|| panic!("join token {id} is listed"))
}

// ═════════════════════════════ 46: tokens ═════════════════════════════

fn create_body(scope: &str) -> Value {
    json!({"scope": scope, "expires_in": null, "max_uses": null, "labels": null})
}

/// IDM-204 (1) and v2.md §11.6: a token is created inactive and unusable (as an API key, and as
/// a join token at enrolment) until its caller confirms; confirming twice changes nothing; a
/// different caller cannot confirm it, an unknown id is 404. Control (the negative control of
/// the record): after the confirm the same value is accepted, so the 401 before it was the
/// inactive state and not a bad value; a build that activates at creation fails the first 401.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn tokens_are_inactive_until_confirmed() {
    let _g = lock(&[46]).await;
    let mut c = single_node(46).await;
    let admin_key = admin_credential(&c);
    let admin = tls(&c, 0, &admin_key);
    let other_admin = admin.create_token("admin", None, None).await.value;
    let read = admin.create_token("read", None, None).await.value;

    for scope in ["read", "infrastructure", "admin"] {
        let r = admin.create_token_resp(create_body(scope)).await;
        assert_eq!(r.status, 201, "{}", r.summary());
        let id = r.json["id"].as_str().expect("id").to_string();
        let value = r.json["value"].as_str().expect("value").to_string();
        let key = tls(&c, 0, &value);
        let e = key
            .get("/v2/info")
            .await
            .expect_error(401, "unauthenticated");
        assert_eq!(e.message, INVALID);
        if scope == "admin" {
            key.put("/v2/apps/inactive-x", app_json("inactive-x").build())
                .await
                .expect_error(401, "unauthenticated");
            assert!(
                admin.list_apps().await.is_empty(),
                "an unconfirmed admin key deployed nothing"
            );
        }
        assert!(
            admin.token_row(&id).await.is_none(),
            "an unconfirmed token is not listed"
        );
        // A different caller cannot confirm it; an unknown id is 404.
        tls(&c, 0, &other_admin)
            .confirm_token(&id)
            .await
            .expect_error(403, "forbidden");
        tls(&c, 0, &read)
            .confirm_token(&id)
            .await
            .expect_error(403, "forbidden");
        assert_eq!(
            key.get("/v2/info").await.status,
            401,
            "still inactive after the refused confirms"
        );
        let done = admin.confirm_token(&id).await.ok();
        assert_eq!(
            (done["id"].clone(), done["active"].clone()),
            (json!(id), json!(true))
        );
        assert_eq!(
            key.get("/v2/info").await.ok()["scope"],
            json!(scope),
            "usable after the confirm"
        );
        // Twice changes nothing.
        let before = admin.token_row(&id).await.expect("listed");
        assert_eq!(admin.confirm_token(&id).await.ok()["active"], json!(true));
        assert_eq!(admin.token_row(&id).await, Some(before));
    }
    admin
        .confirm_token("000000000000")
        .await
        .expect_error(404, "not_found");

    // A join token: refused at enrolment until confirmed, accepted after.
    let r = admin.invite_resp(json!({"role": "worker"})).await;
    assert_eq!(r.status, 201, "{}", r.summary());
    let (id, value) = (
        r.json["id"].as_str().expect("id").to_string(),
        r.json["value"].as_str().expect("value").to_string(),
    );
    let j = joiner(&c, 1);
    raw_join(&admin, &value, &j)
        .await
        .expect_error(401, "unauthenticated");
    let machines = admin.machine_ids().await;
    admin.confirm_token(&id).await.ok();
    assert_eq!(
        raw_join(&admin, &value, &j).await.status,
        200,
        "enrols once confirmed"
    );
    assert_eq!(admin.machine_ids().await.len(), machines.len() + 1);
    c.shutdown_all().await;
}

/// RES-201 (and v2.md §11.6): a token never confirmed is deleted 5 minutes after creation, a
/// confirmed one never. The daemon has no clock seam and its collector runs every 15 s of real
/// time, so the test proposes the collector's own command (`ExpirePendingTokens`, leader-stamped
/// `now`) with a clock it chooses, through the voter: 4 min 59 s after the creation nothing is
/// collected, 5 min 1 s after all unconfirmed tokens are, a confirm then is 404, the credential
/// stays refused, the confirmed tokens survive an hour. NOT covered: that the leader's task
/// proposes it by itself within 15 s of the deadline, and the 1,000-token / three-controller /
/// backup parts of the record (no seam for the clock, 5 minutes of real time). Control: the
/// early collection deletes nothing (the confirms at 4:59 succeed).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn tokens_unconfirmed_are_collected_after_five_minutes() {
    let _g = lock(&[46]).await;
    let mut c = single_node(46).await;
    let admin = tls(&c, 0, &admin_credential(&c));
    let five = 5 * 60_000;

    let before = now_ms();
    let mut issued = Vec::new();
    for scope in ["read", "join-as-worker", "admin", "infrastructure", "read"] {
        issued.push(admin.create_token_resp(create_body(scope)).await.ok());
    }
    let after = now_ms();
    let id = |i: usize| issued[i]["id"].as_str().expect("id").to_string();
    let value = |i: usize| issued[i]["value"].as_str().expect("value").to_string();

    collect_unconfirmed(&c, 0, before + five - 1_000).await;
    // At 4:59 everything still exists: two confirms succeed.
    for i in [0, 3] {
        assert_eq!(
            admin.confirm_token(&id(i)).await.ok()["active"],
            json!(true),
            "token {i} exists at 4:59"
        );
    }
    collect_unconfirmed(&c, 0, after + five + 1_000).await;
    for i in [1, 2, 4] {
        admin
            .confirm_token(&id(i))
            .await
            .expect_error(404, "not_found");
    }
    tls(&c, 0, &value(2))
        .get("/v2/info")
        .await
        .expect_error(401, "unauthenticated");
    tls(&c, 0, &value(4))
        .get("/v2/info")
        .await
        .expect_error(401, "unauthenticated");
    raw_join(&admin, &value(1), &joiner(&c, 1))
        .await
        .expect_error(401, "unauthenticated");
    // The confirmed ones are never collected.
    collect_unconfirmed(&c, 0, after + 60 * 60_000).await;
    assert_eq!(
        tls(&c, 0, &value(0)).get("/v2/info").await.ok()["scope"],
        json!("read")
    );
    assert_eq!(
        tls(&c, 0, &value(3)).get("/v2/info").await.ok()["scope"],
        json!("infrastructure")
    );
    assert!(admin.token_row(&id(0)).await.is_some() && admin.token_row(&id(3)).await.is_some());
    c.shutdown_all().await;
}

/// IDM-204 (2), SEC-009, SEC-032 (receipts), v2.md §6.1: `POST /v2/tokens` and
/// `POST /v2/machines:invite` repeated with the same Idempotency-Key and the same body answer the
/// original `201` byte for byte (the one-time value included) and mint nothing new; the token
/// stays inactive until confirmed; a new key mints a new token; the same key with another body is
/// `409`; the same key from another caller is `409` and its answer holds neither the value nor
/// the id; without a key every call mints. Control: the new key's token differs, and the list
/// grows by exactly one per distinct key (so a build that ignores the key fails the counts).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn tokens_create_replay_returns_the_original_and_mints_nothing() {
    let _g = lock(&[46]).await;
    let mut c = single_node(46).await;
    let admin = tls(&c, 0, &admin_credential(&c));
    let other = tls(&c, 0, &admin.create_token("admin", None, None).await.value);
    for (what, path, body) in [
        ("tokens.create", "/v2/tokens", create_body("read")),
        (
            "machines.invite",
            "/v2/machines:invite",
            json!({"role": "worker", "labels": {"tier": "gold"}}),
        ),
    ] {
        let base = admin.token_ids().await;
        let key = format!("replay-{what}");
        let first = admin
            .call("POST", path)
            .key(&key)
            .json(body.clone())
            .send()
            .await;
        assert_eq!(first.status, 201, "{what}: {}", first.summary());
        let (id, value) = (
            first.json["id"].as_str().expect("id").to_string(),
            first.json["value"].as_str().expect("value").to_string(),
        );
        for _ in 0..3 {
            let again = admin
                .call("POST", path)
                .key(&key)
                .json(body.clone())
                .send()
                .await;
            assert_eq!(again.status, 201, "{what}: {}", again.summary());
            assert_eq!(
                again.body, first.body,
                "{what}: the replay is byte for byte the original"
            );
        }
        // Still inactive: the replays activated nothing.
        let credential = if path == "/v2/tokens" {
            tls(&c, 0, &value).get("/v2/info").await
        } else {
            raw_join(&admin, &value, &joiner(&c, 1)).await
        };
        credential.expect_error(401, "unauthenticated");
        assert_eq!(
            admin.token_ids().await,
            base,
            "{what}: nothing listed before the confirm"
        );
        admin.confirm_token(&id).await.ok();
        let mut expected = base.clone();
        expected.push(id.clone());
        expected.sort();
        assert_eq!(
            admin.token_ids().await,
            expected,
            "{what}: exactly one token after 4 identical calls"
        );
        // After the confirm the replay still answers the original, to the same caller.
        let after = admin
            .call("POST", path)
            .key(&key)
            .json(body.clone())
            .send()
            .await;
        assert_eq!(after.body, first.body);
        assert_eq!(admin.token_ids().await, expected);

        // Another body under the same key, and the same request from another caller.
        let mut changed = body.clone();
        changed["expires_in"] = json!(60_000);
        let r = admin
            .call("POST", path)
            .key(&key)
            .json(changed)
            .send()
            .await;
        r.expect_error(409, "conflict");
        let r = other
            .call("POST", path)
            .key(&key)
            .json(body.clone())
            .send()
            .await;
        r.expect_error(409, "conflict");
        only_the_envelope(&r);
        for secret in [&value, &id] {
            assert!(
                !r.text().contains(secret.as_str()),
                "{what}: the foreign replay leaks {secret}"
            );
        }
        other
            .confirm_token(&id)
            .await
            .expect_error(403, "forbidden");

        // A new key mints a new token; no key at all mints on every call.
        let fresh = admin
            .call("POST", path)
            .key(&format!("{key}-new"))
            .json(body.clone())
            .send()
            .await
            .ok();
        assert_ne!(fresh["id"], json!(id));
        assert_ne!(fresh["value"], json!(value));
        let m1 = admin
            .call("POST", path)
            .no_key()
            .json(body.clone())
            .send()
            .await
            .ok();
        let m2 = admin
            .call("POST", path)
            .no_key()
            .json(body.clone())
            .send()
            .await
            .ok();
        assert_ne!(
            m1["id"], m2["id"],
            "{what}: without a key nothing is deduplicated"
        );
        for t in [&fresh, &m1, &m2] {
            admin
                .confirm_token(t["id"].as_str().expect("id"))
                .await
                .ok();
        }
        let ids = admin.token_ids().await;
        for t in [&fresh, &m1, &m2] {
            assert!(ids.contains(&t["id"].as_str().expect("id").to_string()));
        }
    }
    c.shutdown_all().await;
}

/// COR-201 (listing: metadata only), IDM-204 (3: revoke is idempotent and immediate), SEC-029 (one
/// controller; three are in `controllers_revoke_applies_on_every_controller`), v2.md §11.6: the
/// list shows id, scope, expiry and uses and never a value or a script, only confirmed tokens,
/// pages with `limit`; `DELETE` answers 200 `revoked: true` once and `revoked: false` after,
/// from five concurrent callers exactly one `true`; the revoked key is refused on the next request;
/// a revoked unknown id is 200 `false`; a revoked token cannot be confirmed. Control: the other
/// tokens keep working, and the list shrinks by exactly the revoked one.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn tokens_list_shows_metadata_only_and_revoke_is_idempotent() {
    let _g = lock(&[46]).await;
    let mut c = single_node(46).await;
    let admin_key = admin_credential(&c);
    let admin = tls(&c, 0, &admin_key);
    let a = admin.create_token("admin", Some(3_600_000), None).await;
    let r = admin.create_token("read", None, None).await;
    let i = admin.create_token("infrastructure", None, None).await;
    let w = admin
        .invite(
            "worker",
            Some(json!({"tier": "gold"})),
            Some(120_000),
            Some(3),
        )
        .await;
    let ctl = admin.invite("controller", None, None, None).await;
    let _unconfirmed = admin.create_token_resp(create_body("read")).await.ok();

    let page = admin.get("/v2/tokens").await;
    let rows = page.items();
    let needles: Vec<_> = [&a, &r, &i, &w, &ctl]
        .iter()
        .flat_map(|t| credential_needles(&t.value))
        .collect();
    let leaked = find_needles(&page.body, &needles);
    assert!(
        leaked.is_empty(),
        "no value in the listing; found: {leaked:?}"
    );
    assert!(
        !page.text().contains("#!/bin/sh"),
        "no bootstrap script in the listing"
    );
    for row in &rows {
        for field in [
            "id",
            "scope",
            "value",
            "bootstrap",
            "expires_at",
            "uses_left",
        ] {
            assert!(
                row.get(field).is_some(),
                "Token has `{field}` always present: {row}"
            );
        }
        assert!(
            row["value"].is_null() && row["bootstrap"].is_null(),
            "metadata only: {row}"
        );
    }
    let by_id = |id: &str| {
        rows.iter()
            .find(|x| x["id"] == json!(id))
            .cloned()
            .unwrap_or_else(|| panic!("{id} listed"))
    };
    assert_eq!(by_id(&r.id)["scope"], json!("read"));
    assert_eq!(by_id(&a.id)["scope"], json!("admin"));
    assert!(
        by_id(&a.id)["expires_at"].is_i64(),
        "an admin key with expires_in lists its expiry"
    );
    assert!(by_id(&r.id)["expires_at"].is_null() && by_id(&r.id)["uses_left"].is_null());
    assert_eq!(
        (
            by_id(&w.id)["scope"].clone(),
            by_id(&w.id)["uses_left"].clone()
        ),
        (json!("join-as-worker"), json!(3))
    );
    assert_eq!(by_id(&ctl.id)["scope"], json!("join-as-controller"));
    let init_id = parse_key(&admin_key).meta["token_id"]
        .as_str()
        .expect("id")
        .to_string();
    assert_eq!(
        by_id(&init_id)["scope"],
        json!("admin"),
        "the key init returned is listed"
    );
    assert!(
        rows.iter().all(|x| x["id"] != json!(_unconfirmed["id"])),
        "an unconfirmed token is not listed"
    );

    // Pages: limit=2 walks every token once, in ascending id order.
    let mut seen: Vec<String> = Vec::new();
    let mut token: Option<String> = None;
    loop {
        let mut call = admin.call("GET", "/v2/tokens").query("limit", "2");
        if let Some(t) = &token {
            call = call.query("page_token", t);
        }
        let p = call.send().await.ok();
        assert!(p["items"].as_array().expect("items").len() <= 2);
        seen.extend(
            p["items"]
                .as_array()
                .expect("items")
                .iter()
                .map(|x| x["id"].as_str().expect("id").to_string()),
        );
        match p["next_page_token"].as_str() {
            Some(t) => token = Some(t.to_string()),
            None => break,
        }
    }
    let mut sorted = seen.clone();
    sorted.sort();
    sorted.dedup();
    assert_eq!(seen, sorted, "ascending, no repeats");
    assert_eq!(
        seen,
        admin.token_ids().await,
        "the pages cover the whole list"
    );

    // Revoke.
    let all_before = admin.token_ids().await;
    let key = tls(&c, 0, &r.value);
    assert_eq!(key.get("/v2/info").await.status, 200);
    assert_eq!(
        admin.delete(&format!("/v2/tokens/{}", r.id)).await.ok()["revoked"],
        json!(true)
    );
    key.get("/v2/info")
        .await
        .expect_error(401, "unauthenticated");
    assert_eq!(
        admin.delete(&format!("/v2/tokens/{}", r.id)).await.ok()["revoked"],
        json!(false),
        "again: 200, nothing more"
    );
    assert_eq!(
        admin.delete("/v2/tokens/ffffffffffff").await.ok()["revoked"],
        json!(false)
    );
    admin
        .confirm_token(&r.id)
        .await
        .expect_error(404, "not_found");
    let mut expected = all_before.clone();
    expected.retain(|x| x != &r.id);
    assert_eq!(
        admin.token_ids().await,
        expected,
        "the list shrank by exactly the revoked token"
    );
    assert_eq!(
        tls(&c, 0, &i.value).get("/v2/info").await.status,
        200,
        "the others work"
    );
    // Five at once: one true, four false, all 200.
    let handles: Vec<_> = (0..5)
        .map(|_| {
            let v2 = admin.clone();
            let id = i.id.clone();
            tokio::spawn(async move { v2.delete(&format!("/v2/tokens/{id}")).await })
        })
        .collect();
    let mut trues = 0;
    for h in handles {
        let resp = h.await.expect("task");
        assert_eq!(resp.status, 200, "{}", resp.summary());
        trues += usize::from(resp.json["revoked"] == json!(true));
    }
    assert_eq!(
        trues, 1,
        "exactly one of five concurrent revokes revoked it"
    );
    tls(&c, 0, &i.value)
        .get("/v2/info")
        .await
        .expect_error(401, "unauthenticated");
    c.shutdown_all().await;
}

/// EDGE-201 (defaults, ranges, enforced expiry), EDGE-025 (invalid limits refused, smallest legal
/// accepted), v2.md §11.6, §11.4: join tokens and invites default to 15 minutes and one use;
/// admin, read and infrastructure keys have no expiry and no use limit; every invalid
/// `expires_in`, `max_uses`, `labels` or scope is `400 invalid` naming its field and creates
/// nothing; `max_uses` 1 and a 1 s expiry are accepted; an `expires_in` is enforced (the key is
/// refused after it and leaves the list). Control: the valid shapes of the same fields succeed,
/// so a build that accepts `max_uses: 0` or treats a missing one as unlimited fails.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn tokens_defaults_limits_and_expiry() {
    let _g = lock(&[46]).await;
    let mut c = single_node(46).await;
    let admin = tls(&c, 0, &admin_credential(&c));

    // Defaults.
    let fifteen = 15 * 60_000;
    for (what, resp) in [
        (
            "create join-as-worker",
            admin
                .post("/v2/tokens", json!({"scope": "join-as-worker"}))
                .await,
        ),
        (
            "create join-as-controller",
            admin
                .post("/v2/tokens", create_body("join-as-controller"))
                .await,
        ),
        (
            "invite worker",
            admin.post("/v2/machines:invite", json!({})).await,
        ),
        (
            "invite controller",
            admin
                .post("/v2/machines:invite", json!({"role": "controller"}))
                .await,
        ),
    ] {
        let issued_at = now_ms();
        assert_eq!(resp.status, 201, "{what}: {}", resp.summary());
        let at = resp.json["expires_at"]
            .as_i64()
            .expect("a join token always expires");
        assert!(
            (at - issued_at).abs() < fifteen + 30_000 && at > issued_at + fifteen - 30_000,
            "{what}: 15 minutes: {at} vs {issued_at}"
        );
        assert_eq!(resp.json["uses_left"], json!(1), "{what}: one use");
        assert!(
            resp.json["bootstrap"]
                .as_str()
                .is_some_and(|s| !s.is_empty()),
            "{what}: a join token comes with its script"
        );
    }
    for scope in ["admin", "read", "infrastructure"] {
        let t = admin.post("/v2/tokens", create_body(scope)).await.ok();
        assert!(
            t["expires_at"].is_null() && t["uses_left"].is_null(),
            "{scope}: no expiry, no use limit: {t}"
        );
        assert!(t["bootstrap"].is_null(), "{scope}: no script");
    }

    // Invalid inputs: 400, the field named, nothing created.
    let ids = admin.token_ids().await;
    let events = admin.events_after(0, &[]).await.len();
    let invalid: Vec<(&str, Value, &str)> = vec![
        (
            "/v2/tokens",
            json!({"scope": "join-as-worker", "max_uses": 0}),
            "max_uses",
        ),
        (
            "/v2/tokens",
            json!({"scope": "join-as-controller", "max_uses": 0}),
            "max_uses",
        ),
        (
            "/v2/tokens",
            json!({"scope": "join-as-worker", "max_uses": -1}),
            "max_uses",
        ),
        (
            "/v2/tokens",
            json!({"scope": "join-as-worker", "max_uses": "x"}),
            "max_uses",
        ),
        (
            "/v2/tokens",
            json!({"scope": "join-as-worker", "max_uses": true}),
            "max_uses",
        ),
        (
            "/v2/tokens",
            json!({"scope": "join-as-worker", "max_uses": 1.5}),
            "max_uses",
        ),
        (
            "/v2/tokens",
            json!({"scope": "join-as-worker", "expires_in": 0}),
            "expires_in",
        ),
        (
            "/v2/tokens",
            json!({"scope": "join-as-controller", "expires_in": -5}),
            "expires_in",
        ),
        (
            "/v2/tokens",
            json!({"scope": "join-as-worker", "expires_in": "15m"}),
            "expires_in",
        ),
        (
            "/v2/tokens",
            json!({"scope": "read", "expires_in": 0}),
            "expires_in",
        ),
        (
            "/v2/tokens",
            json!({"scope": "admin", "expires_in": -1}),
            "expires_in",
        ),
        (
            "/v2/tokens",
            json!({"scope": "admin", "max_uses": 3}),
            "max_uses",
        ),
        (
            "/v2/tokens",
            json!({"scope": "read", "max_uses": 1}),
            "max_uses",
        ),
        (
            "/v2/tokens",
            json!({"scope": "infrastructure", "max_uses": 2}),
            "max_uses",
        ),
        (
            "/v2/tokens",
            json!({"scope": "join-as-controller", "labels": {"a": "b"}}),
            "labels",
        ),
        (
            "/v2/tokens",
            json!({"scope": "admin", "labels": {"a": "b"}}),
            "labels",
        ),
        (
            "/v2/tokens",
            json!({"scope": "join-as-worker", "labels": {"Bad Key": "x"}}),
            "labels",
        ),
        (
            "/v2/tokens",
            json!({"scope": "join-as-worker", "labels": {"ok": "x\u{0001}"}}),
            "labels",
        ),
        ("/v2/tokens", json!({"scope": "nope"}), "scope"),
        ("/v2/tokens", json!({}), "scope"),
        (
            "/v2/tokens",
            json!({"scope": "read", "unknown_field": 1}),
            "unknown_field",
        ),
        ("/v2/machines:invite", json!({"max_uses": 0}), "max_uses"),
        ("/v2/machines:invite", json!({"max_uses": -1}), "max_uses"),
        ("/v2/machines:invite", json!({"max_uses": "x"}), "max_uses"),
        (
            "/v2/machines:invite",
            json!({"expires_in": 0}),
            "expires_in",
        ),
        (
            "/v2/machines:invite",
            json!({"expires_in": "15m"}),
            "expires_in",
        ),
        (
            "/v2/machines:invite",
            json!({"role": "controller", "labels": {"a": "b"}}),
            "labels",
        ),
        ("/v2/machines:invite", json!({"role": "admin"}), "role"),
    ];
    for (path, body, field) in &invalid {
        let r = admin.post(path, body.clone()).await;
        let e = r.expect_error(400, "invalid");
        assert!(
            e.message.contains(field) || e.path.as_deref().is_some_and(|p| p.contains(field)),
            "{path} {body}: the message names `{field}`: {}",
            r.summary()
        );
    }
    assert!(invalid.len() >= 28);
    assert_eq!(admin.token_ids().await, ids, "nothing was created");
    assert_eq!(
        admin.events_after(0, &[]).await.len(),
        events,
        "no event either"
    );

    // The smallest legal values, and labels where they belong.
    let t = admin
        .post(
            "/v2/tokens",
            json!({"scope": "join-as-worker", "max_uses": 1, "expires_in": 1_000}),
        )
        .await
        .ok();
    assert_eq!(t["uses_left"], json!(1));
    admin
        .confirm_token(t["id"].as_str().expect("id"))
        .await
        .ok();
    assert_eq!(
        admin
            .token_row(t["id"].as_str().expect("id"))
            .await
            .expect("listed")["uses_left"],
        json!(1)
    );
    assert_eq!(
        admin
            .post(
                "/v2/tokens",
                json!({"scope": "join-as-worker", "labels": {"tier": "gold"}})
            )
            .await
            .status,
        201
    );
    assert_eq!(
        admin
            .post(
                "/v2/tokens",
                json!({"scope": "join-as-worker", "max_uses": 4_000_000})
            )
            .await
            .status,
        201
    );

    // Enforced expiry: an admin key and a read key with a 2 s life.
    for scope in ["admin", "read"] {
        let k = admin.create_token(scope, Some(2_000), None).await;
        let at = k.json["expires_at"].as_i64().expect("expires_at");
        let v2 = tls(&c, 0, &k.value);
        assert_eq!(
            v2.get("/v2/info").await.status,
            200,
            "{scope}: works before its expiry"
        );
        assert!(admin.token_row(&k.id).await.is_some());
        let wait = (at - now_ms()).max(0) as u64 + 150;
        tokio::time::sleep(Duration::from_millis(wait)).await;
        v2.get("/v2/info")
            .await
            .expect_error(401, "unauthenticated");
        assert!(
            admin.token_row(&k.id).await.is_none(),
            "{scope}: an expired key leaves the list"
        );
    }
    c.shutdown_all().await;
}

// ═════════════════════════════ 47: invites and joins ═════════════════════════════

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

/// The machine `id` of a `POST /v2/join` answer.
#[track_caller]
fn joined_machine(r: &Resp) -> String {
    assert_eq!(r.status, 200, "{}", r.summary());
    r.json["machine"]
        .as_str()
        .unwrap_or_else(|| panic!("no machine in {}", r.summary()))
        .to_string()
}

/// COR-010 (join through any member needs the invite), IDM-205 (the invite carries what a new
/// machine needs, v2.md §11.4): `POST /v2/machines:invite` answers the join token and a bootstrap
/// script that names the cluster, the role, the cluster address and the token, pins the CA
/// the same key verifies, holds no admin key, and is valid `sh`. Control: a script of the other
/// role names the other role, so the role check is not satisfied by every script.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn invite_returns_a_join_token_and_a_bootstrap_script_naming_the_cluster() {
    let _g = lock(&[47]).await;
    let mut c = single_node(47).await;
    let key = admin_credential(&c);
    let admin = tls(&c, 0, &key);
    let cluster = cluster_id_of(&c);
    let peer = c.nodes[0].advertise();
    let ca_fingerprint = hex(&sha256(&pem_der(&ca_of_key(&key))));

    for (role, scope, other) in [
        ("worker", "join-as-worker", "controller"),
        ("controller", "join-as-controller", "worker"),
    ] {
        let r = admin
            .invite_resp(json!({"role": role, "expires_in": 600_000, "max_uses": 2}))
            .await;
        assert_eq!(r.status, 201, "{}", r.summary());
        assert_eq!(r.json["scope"], json!(scope));
        assert_eq!(r.json["uses_left"], json!(2));
        let value = r.json["value"].as_str().expect("value").to_string();
        let script = r.json["bootstrap"].as_str().expect("bootstrap").to_string();
        assert!(
            value.starts_with("ncaj_"),
            "a join token: {}",
            &value[..5.min(value.len())]
        );
        let token = nabedra_container_apps::auth::JoinToken::decode(&value)
            .expect("the join token decodes");
        assert_eq!(
            token.ca_fingerprint, ca_fingerprint,
            "the token pins the CA of the key"
        );
        assert!(
            token.peers.contains(&peer),
            "the token names the cluster address: {:?}",
            token.peers
        );
        assert!(token.bearer.starts_with("nca_tok_"));

        assert!(script.starts_with("#!/bin/sh"), "a POSIX shell script");
        assert!(script.contains(&cluster), "names the cluster");
        assert!(
            script.contains(&format!("as a {role}")),
            "names the role {role}"
        );
        assert!(
            !script.contains(&format!("as a {other}")),
            "and not the other one"
        );
        assert!(
            script.contains(&format!("NCA_PEER='{peer}'")),
            "names the cluster address {peer}"
        );
        assert!(
            script.contains(&format!("NCA_JOIN_TOKEN='{value}'")),
            "holds the token"
        );
        assert!(script.contains(&ca_fingerprint), "names the pinned CA");
        assert!(
            script.contains("nca join --peer") && script.contains("--token-stdin"),
            "joins with the token on stdin, not argv"
        );
        assert_eq!(script.matches("ncaj_").count(), 1, "the token appears once");
        for secret in credential_needles(&key) {
            assert!(
                find_needles(script.as_bytes(), std::slice::from_ref(&secret)).is_empty(),
                "the script holds the admin key ({})",
                secret.0
            );
        }
        assert!(
            !script.contains("nca_v1"),
            "no API key in a script that goes into cloud-init"
        );

        // Valid shell: `sh -n` parses it and runs nothing.
        use std::io::Write;
        let mut sh = std::process::Command::new("sh")
            .arg("-n")
            .stdin(std::process::Stdio::piped())
            .stderr(std::process::Stdio::piped())
            .spawn()
            .expect("sh");
        sh.stdin
            .take()
            .expect("stdin")
            .write_all(script.as_bytes())
            .expect("write");
        let out = sh.wait_with_output().expect("sh -n");
        assert!(
            out.status.success(),
            "sh -n: {}",
            String::from_utf8_lossy(&out.stderr)
        );
        admin
            .confirm_token(r.json["id"].as_str().expect("id"))
            .await
            .ok();
    }
    c.shutdown_all().await;
}

/// COR-305 (machine labels come from their documented sources: the worker invite), v2.md §11.4:
/// the labels of a worker invite arrive on every machine that joins with it, through the invite
/// and through `POST /v2/tokens` with `join-as-worker`; a machine joined without labels has
/// none of them; a controller invite refuses labels. Control: the unlabelled machine.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn invite_labels_arrive_on_the_joined_machine() {
    let _g = lock(&[47]).await;
    let mut c = single_node(47).await;
    for _ in 0..3 {
        c.add_node(Default::default()).await;
    }
    let admin = V2::node_local(&c, 0);
    let labels = json!({"tier": "gold", "zone.name": "a-1", "empty": ""});

    let invite = admin
        .invite("worker", Some(labels.clone()), Some(600_000), Some(1))
        .await;
    let m1 = enrol(&mut c, 1, &invite.value, &[]).await.to_string();
    let t = admin
        .create_token_resp(json!({"scope": "join-as-worker", "labels": labels, "expires_in": 600_000, "max_uses": 1}))
        .await
        .ok();
    admin
        .confirm_token(t["id"].as_str().expect("id"))
        .await
        .ok();
    let m2 = enrol(&mut c, 2, t["value"].as_str().expect("value"), &[])
        .await
        .to_string();
    let plain = admin.invite("worker", None, None, None).await;
    let m3 = enrol(&mut c, 3, &plain.value, &[]).await.to_string();

    for (what, id) in [("invite", &m1), ("create", &m2)] {
        let m = admin.get(&format!("/v2/machines/{id}")).await.ok();
        assert_eq!(m["role"], json!("worker"));
        for (k, v) in labels.as_object().expect("labels") {
            assert_eq!(
                m["labels"][k], *v,
                "{what}: label {k} reached machine {id}: {}",
                m["labels"]
            );
        }
        let by_label = admin
            .call("GET", "/v2/machines")
            .query("label", "tier=gold")
            .send()
            .await;
        assert!(
            by_label.items().iter().any(|x| x["id"] == json!(id)),
            "{what}: listed by its label"
        );
    }
    let m = admin.get(&format!("/v2/machines/{m3}")).await.ok();
    assert!(
        m["labels"].get("tier").is_none() && m["labels"].get("zone.name").is_none(),
        "no labels from nowhere: {}",
        m["labels"]
    );
    let by_label = admin
        .call("GET", "/v2/machines")
        .query("label", "tier=gold")
        .send()
        .await;
    assert!(by_label.items().iter().all(|x| x["id"] != json!(m3)));
    // A controller invite has no labels to give.
    admin
        .invite_resp(json!({"role": "controller", "labels": {"a": "b"}}))
        .await
        .expect_error(400, "invalid");
    c.shutdown_all().await;
}

/// SEC-005 / IDM-205 (a worker token cannot enrol a controller), v2.md §4: a machine that joins
/// with a worker invite is a worker: the machine view says so, it never becomes a voter (watched
/// for 4 s), the join answer carries no CA private key, and it is not served the control-plane
/// keys. Control: a controller invite enrols a controller that becomes a voter, so the voter
/// list and the role are not stuck.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn join_a_worker_token_cannot_enrol_a_controller() {
    let _g = lock(&[47]).await;
    let mut c = single_node(47).await;
    for _ in 0..3 {
        c.add_node(Default::default()).await;
    }
    let admin = V2::node_local(&c, 0);
    assert_eq!(voter_ids(&admin).await.len(), 1);

    // Raw: the answer to a worker token holds no private key at all.
    let worker = admin.invite("worker", None, Some(600_000), Some(2)).await;
    let raw = raw_join(&admin, &worker.value, &joiner(&c, 1)).await;
    let raw_machine = joined_machine(&raw);
    assert!(
        !raw.text().contains("PRIVATE KEY"),
        "a worker is given no key of the CA"
    );
    assert!(
        raw.json.get("control_plane").is_none(),
        "no control-plane section: {}",
        raw.json
            .as_object()
            .map(|o| o.keys().cloned().collect::<Vec<_>>().join(","))
            .unwrap_or_default()
    );

    // Real: a worker machine enrols and stays a worker.
    let id = enrol(&mut c, 1, &worker.value, &[]).await.to_string();
    let m = admin.get(&format!("/v2/machines/{id}")).await.ok();
    assert_eq!(m["role"], json!("worker"));
    assert!(m["raft_role"].is_null(), "no Raft role: {m}");
    let raw_view = admin.get(&format!("/v2/machines/{raw_machine}")).await.ok();
    assert_eq!(raw_view["role"], json!("worker"));
    let until = std::time::Instant::now() + Duration::from_secs(4);
    while std::time::Instant::now() < until {
        assert_eq!(
            voter_ids(&admin).await.len(),
            1,
            "a worker never becomes a voter"
        );
        tokio::time::sleep(Duration::from_millis(250)).await;
    }

    // Control: the controller invite.
    let ctl = admin
        .invite("controller", None, Some(600_000), Some(1))
        .await;
    let cid = enrol(&mut c, 2, &ctl.value, &[]).await.to_string();
    let ctl2 = admin
        .invite("controller", None, Some(600_000), Some(1))
        .await;
    let cid2 = enrol(&mut c, 3, &ctl2.value, &[]).await.to_string();
    c.wait_voters(3).await;
    let voters = voter_ids(&admin).await;
    assert!(
        voters.contains(&cid) && voters.contains(&cid2),
        "the controllers are voters"
    );
    for worker_machine in [&id, &raw_machine] {
        assert!(
            !voters.contains(worker_machine),
            "a worker is not among the three voters: {voters:?}"
        );
    }
    assert_eq!(
        admin.get(&format!("/v2/machines/{cid}")).await.ok()["role"],
        json!("controller")
    );
    c.shutdown_all().await;
}

/// CON-001 (concurrent joins never exceed the uses), EDGE-025 (no uses left, expired, unknown),
/// EDGE-201 (one use by default), SEC-009, v2.md §11.4 and §16, through raw `POST /v2/join`:
///  - the default token enrols once; a second machine is `401`; a retry of the first machine
///    (same install id) gets its identity again after the token is spent, and the list shows
///    `uses_left` 0;
///  - `max_uses` 3 enrols three and refuses the fourth; six concurrent joins with `max_uses` 2
///    enrol exactly two;
///  - an `expires_in` token enrols before and is refused after its expiry, and the machine
///    that had joined can still retry;
///  - a revoked token is refused to retries and to new machines, the machine record stays;
///  - unconfirmed, unknown, malformed and missing bearers are `401` and add no machine.
/// Control: each refusal sits next to a success of the same shape; machine counts prove that
/// the refused calls enrolled nobody.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn join_tokens_limits_expiry_revocation_and_retries() {
    let _g = lock(&[47]).await;
    let mut c = single_node(47).await;
    let admin = tls(&c, 0, &admin_credential(&c));
    let machines = |admin: V2| async move { admin.machine_ids().await.len() };
    let base = machines(admin.clone()).await;

    // Default: one use.
    let one = admin.invite("worker", None, None, None).await;
    assert_eq!(one.json["uses_left"], json!(1));
    let (j1, j2) = (joiner(&c, 1), joiner(&c, 2));
    let first = joined_machine(&raw_join(&admin, &one.value, &j1).await);
    raw_join(&admin, &one.value, &j2)
        .await
        .expect_error(401, "unauthenticated");
    assert_eq!(
        machines(admin.clone()).await,
        base + 1,
        "the refused machine was not enrolled"
    );
    assert_eq!(
        admin.token_row(&one.id).await.expect("listed")["uses_left"],
        json!(0)
    );
    let again = raw_join(&admin, &one.value, &j1).await;
    assert_eq!(
        joined_machine(&again),
        first,
        "a retry of the same install keeps its identity after the token is spent"
    );
    assert_eq!(machines(admin.clone()).await, base + 1);

    // max_uses 3.
    let three = admin.invite("worker", None, Some(600_000), Some(3)).await;
    for n in 3..6 {
        joined_machine(&raw_join(&admin, &three.value, &joiner(&c, n)).await);
    }
    raw_join(&admin, &three.value, &joiner(&c, 6))
        .await
        .expect_error(401, "unauthenticated");
    assert_eq!(machines(admin.clone()).await, base + 4);
    assert_eq!(
        admin.token_row(&three.id).await.expect("listed")["uses_left"],
        json!(0)
    );

    // Six at once on a token with two uses.
    let two = admin.invite("worker", None, Some(600_000), Some(2)).await;
    let handles: Vec<_> = (10..16u8)
        .map(|n| {
            let (v2, value, j) = (admin.clone(), two.value.clone(), joiner(&c, n));
            tokio::spawn(async move { raw_join(&v2, &value, &j).await })
        })
        .collect();
    let mut ok = 0;
    for h in handles {
        let r = h.await.expect("task");
        match r.status {
            200 => ok += 1,
            _ => {
                r.expect_error(401, "unauthenticated");
            }
        }
    }
    assert_eq!(ok, 2, "exactly the two uses were granted");
    assert_eq!(machines(admin.clone()).await, base + 6);

    // Expiry.
    let soon = admin.invite("worker", None, Some(2_000), Some(5)).await;
    let at = soon.json["expires_at"].as_i64().expect("expires_at");
    let jx = joiner(&c, 20);
    let before = joined_machine(&raw_join(&admin, &soon.value, &jx).await);
    tokio::time::sleep(Duration::from_millis((at - now_ms()).max(0) as u64 + 200)).await;
    raw_join(&admin, &soon.value, &joiner(&c, 21))
        .await
        .expect_error(401, "unauthenticated");
    assert_eq!(
        joined_machine(&raw_join(&admin, &soon.value, &jx).await),
        before,
        "the machine that had joined may retry after the expiry"
    );
    assert_eq!(machines(admin.clone()).await, base + 7);

    // Revocation: the retry of a machine that joined is refused too, its record stays.
    let revoked = admin.invite("worker", None, Some(600_000), Some(3)).await;
    let jr = joiner(&c, 30);
    let rid = joined_machine(&raw_join(&admin, &revoked.value, &jr).await);
    assert_eq!(
        admin
            .delete(&format!("/v2/tokens/{}", revoked.id))
            .await
            .ok()["revoked"],
        json!(true)
    );
    raw_join(&admin, &revoked.value, &jr)
        .await
        .expect_error(401, "unauthenticated");
    raw_join(&admin, &revoked.value, &joiner(&c, 31))
        .await
        .expect_error(401, "unauthenticated");
    assert!(
        admin.machine_ids().await.contains(&rid),
        "the record of the machine that joined stays"
    );
    assert_eq!(machines(admin.clone()).await, base + 8);

    // Never usable: unconfirmed, unknown secret, malformed, missing, an API key.
    let pending = admin.invite_resp(json!({"role": "worker"})).await.ok();
    let pending_value = pending["value"].as_str().expect("value").to_string();
    let live = admin.invite("worker", None, Some(600_000), Some(1)).await;
    let live_bearer = inner_bearer(&live.value);
    let (id_part, _) = live_bearer.rsplit_once('_').expect("nca_tok_<id>_<secret>");
    let wrong_secret = format!("{id_part}_{}", "A".repeat(43));
    for (what, bearer) in [
        ("unconfirmed", Some(inner_bearer(&pending_value))),
        ("right id, wrong secret", Some(wrong_secret)),
        ("garbage", Some("garbage".to_string())),
        ("the whole join token as bearer", Some(live.value.clone())),
        ("an API key", Some(admin_credential(&c))),
        ("empty", Some(String::new())),
        ("missing", None),
    ] {
        let r = raw_join_bearer(&admin, bearer, &joiner(&c, 40)).await;
        assert!(matches!(r.status, 401 | 403), "{what}: {}", r.summary());
        assert!(
            r.error().is_some(),
            "{what}: an error envelope: {}",
            r.summary()
        );
    }
    assert_eq!(
        machines(admin.clone()).await,
        base + 8,
        "none of them enrolled a machine"
    );
    assert_eq!(
        admin.token_row(&live.id).await.expect("listed")["uses_left"],
        json!(1),
        "and none spent a use"
    );
    // Control: the live token still works.
    joined_machine(&raw_join(&admin, &live.value, &joiner(&c, 41)).await);
    c.shutdown_all().await;
}

/// SEC-004 (a joiner trusts only the CA whose fingerprint its token names): a machine joining
/// with a token whose fingerprint is the cluster's, through an address where an impostor holds a
/// certificate of its own CA, refuses the handshake and sends the impostor nothing, in
/// particular not the token. The token has its `peers` stripped so the only address is the
/// impostor's. Control: an impostor that the joiner does trust (its CA pinned) does receive the
/// request, so the empty record is not a dead listener; and the same token with the real peer
/// enrols.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn join_pins_the_ca_named_by_the_token() {
    use std::sync::Arc;
    use std::sync::atomic::{AtomicUsize, Ordering};
    use tokio::io::{AsyncReadExt, AsyncWriteExt};

    let _g = lock(&[47]).await;
    let mut c = single_node(47).await;
    c.add_node(Default::default()).await;
    let admin = V2::node_local(&c, 0);
    let invite = admin.invite("worker", None, Some(600_000), Some(2)).await;
    let mut token =
        nabedra_container_apps::auth::JoinToken::decode(&invite.value).expect("decodes");
    let real_fingerprint = token.ca_fingerprint.clone();
    token.peers.clear();
    let stripped = token.encode();

    // The impostor: its own CA, a leaf for 127.47.8.1, answers any request with 200 {}.
    let ca_key = rcgen::KeyPair::generate().expect("key");
    let mut ca_params = rcgen::CertificateParams::new(Vec::<String>::new()).expect("params");
    ca_params.is_ca = rcgen::IsCa::Ca(rcgen::BasicConstraints::Constrained(0));
    ca_params
        .distinguished_name
        .push(rcgen::DnType::CommonName, "impostor CA");
    let ca_cert = ca_params.clone().self_signed(&ca_key).expect("CA");
    let issuer = rcgen::Issuer::new(ca_params, ca_key);
    let leaf_key = rcgen::KeyPair::generate().expect("key");
    let leaf_params =
        rcgen::CertificateParams::new(vec!["127.47.8.1".to_string()]).expect("params");
    let leaf = leaf_params.signed_by(&leaf_key, &issuer).expect("leaf");
    let provider = Arc::new(rustls::crypto::ring::default_provider());
    let server = rustls::ServerConfig::builder_with_provider(provider)
        .with_safe_default_protocol_versions()
        .expect("versions")
        .with_no_client_auth()
        .with_single_cert(
            vec![leaf.der().clone(), ca_cert.der().clone()],
            rustls::pki_types::PrivateKeyDer::Pkcs8(rustls::pki_types::PrivatePkcs8KeyDer::from(
                leaf_key.serialize_der(),
            )),
        )
        .expect("server config");
    let acceptor = tokio_rustls::TlsAcceptor::from(Arc::new(server));
    let listener = tokio::net::TcpListener::bind("127.47.8.1:0")
        .await
        .expect("bind the impostor");
    let impostor_addr = listener.local_addr().expect("addr");
    let received = Arc::new(AtomicUsize::new(0));
    let seen = received.clone();
    let task = tokio::spawn(async move {
        loop {
            let Ok((tcp, _)) = listener.accept().await else {
                return;
            };
            let (acceptor, seen) = (acceptor.clone(), seen.clone());
            tokio::spawn(async move {
                let Ok(mut tls) = acceptor.accept(tcp).await else {
                    return;
                };
                let mut buf = vec![0u8; 8192];
                if let Ok(Ok(n)) =
                    tokio::time::timeout(Duration::from_secs(3), tls.read(&mut buf)).await
                {
                    seen.fetch_add(n, Ordering::SeqCst);
                    let _ = tls.write_all(b"HTTP/1.1 200 OK\r\ncontent-length: 2\r\ncontent-type: application/json\r\nconnection: close\r\n\r\n{}").await;
                    let _ = tls.shutdown().await;
                }
            });
        }
    });

    let advertise = c.nodes[1].cfg.advertise;
    let opts = move |peer: SocketAddr, token: &str| nabedra_container_apps::cluster::JoinOptions {
        peer,
        token: token.to_string(),
        cell: None,
        advertise,
        ingress: false,
        admin_sans: vec![],
        reserve: Default::default(),
    };
    if !c.nodes[1].up() {
        c.start(1).await;
    }
    let node = c.nodes[1].node.as_ref().expect("up");
    let outcome = tokio::time::timeout(
        Duration::from_secs(8),
        nabedra_container_apps::cluster::join(node, opts(impostor_addr, &stripped)),
    )
    .await;
    assert!(
        !matches!(outcome, Ok(Ok(_))),
        "the joiner enrolled through an impostor: {outcome:?}"
    );
    assert_eq!(
        received.load(Ordering::SeqCst),
        0,
        "the impostor received bytes (the token) from the joiner"
    );
    assert_eq!(admin.machine_ids().await.len(), 1, "nobody was enrolled");
    assert_eq!(
        admin.token_row(&invite.id).await.expect("listed")["uses_left"],
        json!(2),
        "no use was spent"
    );

    // Control 1: trusting the impostor's CA, the same listener answers; it is alive and records.
    let impostor_ca = ca_cert.pem();
    let _ = verified_get(
        impostor_addr,
        "127.47.8.1",
        &impostor_ca,
        Some("probe"),
        "/",
    )
    .await
    .expect("the impostor answers a client that trusts it");
    assert!(
        received.load(Ordering::SeqCst) > 0,
        "the recording impostor records"
    );
    // The pin is on the fingerprint the token names: that one is the cluster's, not the impostor's.
    assert_eq!(
        real_fingerprint,
        hex(&sha256(&pem_der(&ca_of_key(&admin_credential(&c)))))
    );
    assert_ne!(real_fingerprint, hex(&sha256(&pem_der(&impostor_ca))));
    task.abort();

    // Control 2: the real peer with the same stripped token enrols.
    let id = enrol(&mut c, 1, &stripped, &[]).await;
    assert!(admin.machine_ids().await.contains(&id.to_string()));
    c.shutdown_all().await;
}

// ═════════════════════════════ 48: three controllers ═════════════════════════════

/// The status each of `idxs` answers `GET /v2/info` with this key.
async fn info_statuses(c: &Cluster, idxs: &[usize], key: &str) -> Vec<u16> {
    let mut out = Vec::new();
    for &i in idxs {
        out.push(tls(c, i, key).get("/v2/info").await.status);
    }
    out
}

/// SEC-029 and v2.md §3, §4 (a key is a cluster credential, not a machine's): the key `init`
/// returned and keys issued on a follower are accepted by all three controllers, each answering
/// as itself (`machine_id`) with the key's scope; a token created on one controller is
/// confirmed on another; the token list is the same on all three; a read key is refused by
/// every controller's write routes. Control: a key of another cluster is refused on all three
/// (the `401` is not "any key goes").
#[tokio::test(flavor = "multi_thread", worker_threads = 6)]
async fn controllers_one_key_works_on_every_controller() {
    let _g = lock(&[48, 49]).await;
    let mut c = controllers(48, 3).await;
    let key = admin_credential(&c);
    let on = |i: usize, k: &str| tls(&c, i, k);

    let read = on(1, &key).create_token("read", None, None).await;
    let infra = on(2, &key).create_token("infrastructure", None, None).await;
    for (scope, value) in [
        ("admin", &key),
        ("read", &read.value),
        ("infrastructure", &infra.value),
    ] {
        for i in 0..3 {
            let info = on(i, value).get("/v2/info").await.ok();
            assert_eq!(
                info["machine_id"],
                json!(c.nodes[i].id().to_string()),
                "node {i} answers as itself"
            );
            assert_eq!(info["scope"], json!(scope), "{scope} key on node {i}");
            assert_eq!(info["cluster_id"], json!(cluster_id_of(&c)));
        }
    }
    // Created on controller 1, confirmed on controller 2, used on 0.
    let r = on(1, &key)
        .create_token_resp(create_body("admin"))
        .await
        .ok();
    let (id, value) = (
        r["id"].as_str().expect("id").to_string(),
        r["value"].as_str().expect("value").to_string(),
    );
    assert_eq!(
        info_statuses(&c, &[0, 1, 2], &value).await,
        [401, 401, 401],
        "inactive everywhere"
    );
    assert_eq!(
        on(2, &key).confirm_token(&id).await.ok()["active"],
        json!(true)
    );
    eventually(
        Duration::from_secs(5),
        "the confirmed key works on all three",
        || async { info_statuses(&c, &[0, 1, 2], &value).await == [200, 200, 200] },
    )
    .await;

    // The same list everywhere.
    let lists = [
        on(0, &key).token_ids().await,
        on(1, &key).token_ids().await,
        on(2, &key).token_ids().await,
    ];
    assert_eq!(lists[0], lists[1]);
    assert_eq!(lists[1], lists[2]);
    for t in [&read.id, &infra.id, &id] {
        assert!(lists[0].contains(t));
    }
    // Writes through every controller: the read key never writes.
    for i in 0..3 {
        on(i, &read.value)
            .create_token_resp(create_body("read"))
            .await
            .expect_error(403, "forbidden");
        on(i, &read.value)
            .delete(&format!("/v2/tokens/{id}"))
            .await
            .expect_error(403, "forbidden");
    }
    assert_eq!(on(0, &key).token_ids().await, lists[0], "nothing changed");
    // Control: another cluster's key.
    let other = single_node(49).await;
    let foreign = admin_credential(&other);
    assert_eq!(
        info_statuses(&c, &[0, 1, 2], &foreign).await,
        [401, 401, 401]
    );
    let mut other = other;
    other.shutdown_all().await;
    c.shutdown_all().await;
}

/// SEC-029, IDM-204 (3), v2.md §11.6: a key revoked through one controller is refused by every
/// controller within 5 s, and `revoked: false` the second time wherever it is asked. Control:
/// before the revoke all three accept it, and another key is untouched.
#[tokio::test(flavor = "multi_thread", worker_threads = 6)]
async fn controllers_revoke_applies_on_every_controller() {
    let _g = lock(&[48]).await;
    let mut c = controllers(48, 3).await;
    let key = admin_credential(&c);
    let admin = |i: usize| tls(&c, i, &key);
    let victim = admin(0).create_token("admin", None, None).await;
    let bystander = admin(0).create_token("read", None, None).await;
    eventually(
        Duration::from_secs(5),
        "both keys are known everywhere",
        || async {
            info_statuses(&c, &[0, 1, 2], &victim.value).await == [200; 3]
                && info_statuses(&c, &[0, 1, 2], &bystander.value).await == [200; 3]
        },
    )
    .await;

    // Revoke on a follower (the leader may be any), then watch all three.
    let leader = c.leader().await;
    let follower = (0..3).find(|i| *i != leader).expect("a follower");
    assert_eq!(
        admin(follower)
            .delete(&format!("/v2/tokens/{}", victim.id))
            .await
            .ok()["revoked"],
        json!(true)
    );
    let took = eventually(
        Duration::from_secs(5),
        "the revoked key is refused by all three",
        || async { info_statuses(&c, &[0, 1, 2], &victim.value).await == [401; 3] },
    )
    .await;
    assert!(took < Duration::from_secs(5), "{took:?}");
    for i in 0..3 {
        assert_eq!(
            admin(i)
                .delete(&format!("/v2/tokens/{}", victim.id))
                .await
                .ok()["revoked"],
            json!(false),
            "again, asked of node {i}"
        );
        assert!(admin(i).token_row(&victim.id).await.is_none());
    }
    assert_eq!(
        info_statuses(&c, &[0, 1, 2], &bystander.value).await,
        [200; 3],
        "the other key is untouched"
    );
    c.shutdown_all().await;
}

/// IDM-204 (a token created around a leader change is confirmable or cleanly absent, never
/// issued twice), v2.md §6.1, §11.6: a token creation with an Idempotency-Key races the death
/// of the leader. Whether the original request answered or not, repeating it with the same key
/// on a surviving controller ends with 201 and exactly one new token: when the first answer had
/// arrived the repeat is byte for byte the same answer. That token is confirmed through the
/// other survivor, works on both, and still works, with no second token listed, once the old
/// leader is back. Control: the token count before is the count after minus one.
#[tokio::test(flavor = "multi_thread", worker_threads = 6)]
async fn controllers_token_created_around_a_leader_change_is_issued_once() {
    let _g = lock(&[48]).await;
    let mut c = controllers(48, 3).await;
    let key = admin_credential(&c);
    let leader = c.leader().await;
    let survivors: Vec<usize> = (0..3).filter(|i| *i != leader).collect();
    let before = tls(&c, survivors[0], &key).token_ids().await;
    let body = create_body("admin");
    let idem = "leader-change-create";

    let first = {
        let v2 = tls(&c, leader, &key);
        let body = body.clone();
        tokio::spawn(async move {
            v2.call("POST", "/v2/tokens")
                .key(idem)
                .json(body)
                .send()
                .await
        })
    };
    c.kill(leader).await;
    let first = first.await.ok();

    // The same request again, on a survivor, until a leader answers.
    let mut again = None;
    let started = std::time::Instant::now();
    while started.elapsed() < LONG {
        let r = tls(&c, survivors[0], &key)
            .call("POST", "/v2/tokens")
            .key(idem)
            .json(body.clone())
            .send()
            .await;
        if r.status == 201 {
            again = Some(r);
            break;
        }
        assert!(
            matches!(r.status, 503 | 504 | 421 | 409 | 500),
            "a clean refusal while no leader: {}",
            r.summary()
        );
        assert_ne!(
            r.status,
            409,
            "the key is the caller's own: {}",
            r.summary()
        );
        tokio::time::sleep(Duration::from_millis(200)).await;
    }
    let again = again.expect("the repeat succeeded within LONG");
    if let Some(first) = first.filter(|r| r.status == 201) {
        assert_eq!(
            again.body, first.body,
            "the first answer arrived: the repeat is the same answer"
        );
    }
    let (id, value) = (
        again.json["id"].as_str().expect("id").to_string(),
        again.json["value"].as_str().expect("value").to_string(),
    );
    assert_eq!(
        tls(&c, survivors[1], &key).confirm_token(&id).await.ok()["active"],
        json!(true)
    );
    eventually(
        Duration::from_secs(5),
        "usable on both survivors",
        || async { info_statuses(&c, &survivors, &value).await == [200, 200] },
    )
    .await;
    let mut expected = before.clone();
    expected.push(id.clone());
    expected.sort();
    assert_eq!(
        tls(&c, survivors[0], &key).token_ids().await,
        expected,
        "exactly one new token"
    );

    // The old leader returns and agrees.
    c.start(leader).await;
    c.wait_voters(3).await;
    eventually(
        Duration::from_secs(10),
        "the old leader knows the token",
        || async { info_statuses(&c, &[leader], &value).await == [200] },
    )
    .await;
    assert_eq!(
        tls(&c, leader, &key).token_ids().await,
        expected,
        "no second token after the old leader's return"
    );
    c.shutdown_all().await;
}

/// SEC-029, COR-201 (keys are state, not memory), v2.md §3: keys survive the restart of each
/// controller in turn, the leader included; a key issued while one controller was down works
/// there once it is back; a key revoked while it was down is refused there; a key revoked
/// earlier stays revoked after restarts. Control: the keys are accepted again after each
/// restart (not refused by a node that lost its state) and the revoked one is refused before
/// and after.
#[tokio::test(flavor = "multi_thread", worker_threads = 6)]
async fn controllers_keys_survive_restarts() {
    let _g = lock(&[48]).await;
    let mut c = controllers(48, 3).await;
    let key = admin_credential(&c);
    let admin = tls(&c, 0, &key);
    let read = admin.create_token("read", None, None).await;
    let infra = admin.create_token("infrastructure", None, None).await;
    let revoked = admin.create_token("admin", None, None).await;
    assert_eq!(
        admin
            .delete(&format!("/v2/tokens/{}", revoked.id))
            .await
            .ok()["revoked"],
        json!(true)
    );
    eventually(Duration::from_secs(5), "known everywhere", || async {
        info_statuses(&c, &[0, 1, 2], &infra.value).await == [200; 3]
    })
    .await;

    for idx in [1usize, 2, 0] {
        c.restart(idx).await;
        c.wait_voters(3).await;
        let leader = c.leader().await;
        eventually(
            Duration::from_secs(10),
            &format!("keys on restarted node {idx}"),
            || async {
                {
                    let mut all = true;
                    for k in [&key, &read.value, &infra.value] {
                        all &= tls(&c, idx, k).get("/v2/info").await.status == 200;
                    }
                    all
                }
            },
        )
        .await;
        assert_eq!(
            info_statuses(&c, &[idx], &revoked.value).await,
            [401],
            "the revoked key stays revoked on node {idx} (leader {leader})"
        );
    }

    // Issued and revoked while node 2 is down.
    let victim = tls(&c, 0, &key).create_token("read", None, None).await;
    eventually(Duration::from_secs(5), "victim on 0 and 1", || async {
        info_statuses(&c, &[0, 1], &victim.value).await == [200, 200]
    })
    .await;
    c.kill(2).await;
    c.leader().await;
    let issued_while_down = tls(&c, 0, &key).create_token("admin", None, None).await;
    assert_eq!(
        tls(&c, 1, &key)
            .delete(&format!("/v2/tokens/{}", victim.id))
            .await
            .ok()["revoked"],
        json!(true)
    );
    c.start(2).await;
    c.wait_voters(3).await;
    eventually(Duration::from_secs(15), "node 2 caught up", || async {
        info_statuses(&c, &[2], &issued_while_down.value).await == [200]
            && info_statuses(&c, &[2], &victim.value).await == [401]
    })
    .await;
    assert_eq!(
        info_statuses(&c, &[0, 1, 2], &revoked.value).await,
        [401; 3]
    );
    c.shutdown_all().await;
}

// ═════════════════════════════ 49: the admin certificate ═════════════════════════════

/// `nca init` options of node `idx` with these cluster-wide admin SANs.
fn init_options(
    c: &Cluster,
    idx: usize,
    admin_sans: &[&str],
) -> nabedra_container_apps::cluster::InitOptions {
    nabedra_container_apps::cluster::InitOptions {
        name: format!("t{}", c.test_id),
        advertise: c.nodes[idx].advertise(),
        pod_cidr: "100.64.0.0/10".parse().expect("cidr"),
        machine_prefix: 24,
        restore: None,
        restore_authority: None,
        admin_sans: admin_sans.iter().map(|s| s.to_string()).collect(),
        reserve: Default::default(),
    }
}

/// `Ok` when a verified handshake (only `ca` trusted, `name` checked) and `GET /v2/info` with
/// `key` succeed at `addr`; `Err` with the TLS error text otherwise.
async fn verified_info(
    addr: SocketAddr,
    name: &str,
    ca: &str,
    key: &str,
) -> Result<TlsAnswer, String> {
    verified_get(addr, name, ca, Some(key), "/v2/info").await
}

#[track_caller]
fn assert_name_refused(r: &Result<TlsAnswer, String>, name: &str) {
    match r {
        Err(e) => assert!(
            e.contains("NotValidForName"),
            "{name}: refused for another reason than the name: {e}"
        ),
        Ok(a) => panic!("{name}: the certificate was accepted (status {})", a.status),
    }
}

/// SEC-201 (the admin certificate covers the advertised address), v2.md §3.4: with
/// `--admin-san NCA.Test --admin-san 10.9.8.7 --admin-san '*.apps.nca.test'` the listener's
/// certificate, verified with only the CA the key carries, is valid for the advertise IP (and
/// the bound IP), for `nca.test` (written upper case), for `10.9.8.7` and for one label under
/// `apps.nca.test`; it is refused, for the name, for two labels there, for `apps.nca.test`
/// itself, and for names that are not listed. The leaf is a server-authentication leaf only,
/// issued by that CA, not a CA, valid now. Control: a cluster with no `--admin-san` accepts the
/// IP and refuses `nca.test`, so the names above come from the option and are not accepted by
/// everything.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn admin_cert_covers_the_advertised_address_and_admin_sans() {
    let _g = lock(&[49]).await;
    let mut c = Cluster::new(49).await;
    c.add_node(Default::default()).await;
    c.start(0).await;
    let opts = init_options(&c, 0, &["NCA.Test", "10.9.8.7", "*.apps.nca.test"]);
    c.init_with(0, opts).await;
    let key = admin_credential(&c);
    let ca = ca_of_key(&key);
    let addr = c.nodes[0].advertise();
    let ip = addr.ip().to_string();

    for name in [
        ip.as_str(),
        "nca.test",
        "10.9.8.7",
        "api.apps.nca.test",
        "x-1.apps.nca.test",
    ] {
        let a = verified_info(addr, name, &ca, &key)
            .await
            .unwrap_or_else(|e| panic!("{name}: {e}"));
        assert_eq!(a.status, 200, "{name}: {}", a.body);
        assert!(a.body.contains(&cluster_id_of(&c)));
    }
    for name in [
        "a.b.apps.nca.test",
        "apps.nca.test",
        "evil.test",
        "10.9.8.8",
        "nca.test.evil.test",
        "127.0.0.9",
    ] {
        assert_name_refused(&verified_info(addr, name, &ca, &key).await, name);
    }
    // The leaf itself.
    let a = verified_info(addr, &ip, &ca, &key)
        .await
        .expect("handshake");
    let leaf = cert_info(&a.chain[0]);
    for name in ["nca.test", "*.apps.nca.test"] {
        assert!(
            leaf.dns.iter().any(|d| d == name),
            "DNS SAN {name} in {:?}",
            leaf.dns
        );
    }
    for want in [
        ip.parse::<IpAddr>().expect("ip"),
        "10.9.8.7".parse().expect("ip"),
    ] {
        assert!(leaf.ips.contains(&want), "IP SAN {want} in {:?}", leaf.ips);
    }
    assert!(
        leaf.server_auth && !leaf.client_auth,
        "server authentication only: {leaf:?}"
    );
    assert!(!leaf.is_ca, "an end-entity certificate");
    assert!(
        leaf.subject_cn.starts_with("nca admin"),
        "subject: {}",
        leaf.subject_cn
    );
    let ca_info = cert_info(&pem_der(&ca));
    assert!(ca_info.is_ca);
    assert_eq!(
        leaf.issuer_cn, ca_info.subject_cn,
        "issued by the CA of the key"
    );
    let now = now_ms() / 1000;
    assert!(
        leaf.not_before <= now + 60 && leaf.not_after > now,
        "valid now: {leaf:?}"
    );
    // Rotating nothing: a second handshake sees a certificate the same key verifies.
    assert_eq!(
        verified_info(addr, "nca.test", &ca, &key)
            .await
            .expect("again")
            .status,
        200
    );
    // A CA the key does not carry verifies nothing (control for the handshake itself).
    let foreign = verified_info(addr, &ip, &unrelated_ca_pem(), &key).await;
    assert!(
        foreign
            .as_ref()
            .err()
            .is_some_and(|e| e.contains("UnknownIssuer")),
        "{foreign:?}"
    );
    c.shutdown_all().await;

    // Control: no admin SAN.
    let mut plain = single_node(49).await;
    let key = admin_credential(&plain);
    let ca = ca_of_key(&key);
    let addr = plain.nodes[0].advertise();
    assert_eq!(
        verified_info(addr, &addr.ip().to_string(), &ca, &key)
            .await
            .expect("the advertise IP")
            .status,
        200
    );
    assert_name_refused(
        &verified_info(addr, "nca.test", &ca, &key).await,
        "nca.test (no admin SAN)",
    );
    plain.shutdown_all().await;
}

/// SEC-201 (a joined controller serves a certificate the same key verifies), v2.md §3.4: a
/// controller that joins gets the cluster-wide SANs (`nca.test`) and adds its own
/// (`node1.nca.test`); the key issued by the init machine verifies node 1 for its IP, its own
/// name and the cluster-wide one, and node 1 answers as itself; node 0 does not carry node 1's
/// own name. Control: node 1's own name is refused on node 0 and an unlisted name on node 1.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn admin_cert_joined_controller_serves_a_certificate_the_same_key_verifies() {
    let _g = lock(&[49]).await;
    let mut c = Cluster::new(49).await;
    for _ in 0..3 {
        c.add_node(Default::default()).await;
    }
    c.start(0).await;
    let opts = init_options(&c, 0, &["nca.test"]);
    c.init_with(0, opts).await;
    let key = admin_credential(&c);
    let ca = ca_of_key(&key);
    let admin = V2::node_local(&c, 0);
    let invite = admin
        .invite("controller", None, Some(600_000), Some(1))
        .await;
    let id = enrol(&mut c, 1, &invite.value, &["node1.nca.test"]).await;
    let third = admin
        .invite("controller", None, Some(600_000), Some(1))
        .await;
    enrol(&mut c, 2, &third.value, &[]).await;
    c.wait_voters(3).await;
    let (a0, a1) = (c.nodes[0].advertise(), c.nodes[1].advertise());

    for name in [a1.ip().to_string().as_str(), "node1.nca.test", "nca.test"] {
        let r = verified_info(a1, name, &ca, &key)
            .await
            .unwrap_or_else(|e| panic!("node 1, {name}: {e}"));
        assert_eq!(r.status, 200, "node 1, {name}: {}", r.body);
        let info: Value = serde_json::from_str(&r.body).expect("info JSON");
        assert_eq!(
            info["machine_id"],
            json!(id.to_string()),
            "node 1 answers as itself"
        );
        assert_eq!(info["scope"], json!("admin"));
    }
    for name in [a0.ip().to_string().as_str(), "nca.test"] {
        assert_eq!(
            verified_info(a0, name, &ca, &key)
                .await
                .unwrap_or_else(|e| panic!("node 0, {name}: {e}"))
                .status,
            200
        );
    }
    assert_name_refused(
        &verified_info(a0, "node1.nca.test", &ca, &key).await,
        "node1.nca.test on node 0",
    );
    assert_name_refused(
        &verified_info(a1, "other.nca.test", &ca, &key).await,
        "other.nca.test on node 1",
    );
    // The leaf of node 1 is its own, issued by the same CA, not node 0's.
    let l0 = cert_info(
        &verified_info(a0, "nca.test", &ca, &key)
            .await
            .expect("0")
            .chain[0],
    );
    let l1 = cert_info(
        &verified_info(a1, "nca.test", &ca, &key)
            .await
            .expect("1")
            .chain[0],
    );
    assert_ne!(
        l0.subject_cn, l1.subject_cn,
        "one admin certificate per controller"
    );
    assert_eq!(l0.issuer_cn, l1.issuer_cn);
    assert!(
        l1.ips.contains(&a1.ip())
            && l1.dns.iter().any(|d| d == "node1.nca.test")
            && l1.dns.iter().any(|d| d == "nca.test")
    );
    c.shutdown_all().await;
}

/// EDGE-011-style input check for `--admin-san` (v2.md §3.4): `nca init` refuses a name that
/// is not an IP address or a lowercase RFC 1123 name, a wildcard that is not the whole
/// left-most label of a name with two more labels, an unspecified address and an empty name,
/// and enrols nothing (the same node then initialises with a valid one). Control: the valid
/// list (including an upper-case name and a bracketed IPv6 address) is accepted.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn admin_cert_invalid_admin_sans_are_refused_at_init() {
    let _g = lock(&[49]).await;
    let mut c = Cluster::new(49).await;
    c.add_node(Default::default()).await;
    c.start(0).await;
    let bad = [
        "bad_name!",
        "*.com",
        "a.*.example.com",
        "*a.example.com",
        "0.0.0.0",
        "::",
        "",
        "-a.example.com",
        "a..example.com",
        "has space.example.com",
    ];
    for san in bad {
        let opts = init_options(&c, 0, &["ok.example.com", san]);
        let node = c.nodes[0].node.as_ref().expect("up");
        let e = nabedra_container_apps::cluster::init(node, opts)
            .await
            .expect_err(&format!("{san:?} must be refused"));
        assert!(
            e.to_string().to_lowercase().contains("san"),
            "{san:?}: the message names the admin SAN: {e}"
        );
    }
    // Nothing was initialised by the refusals.
    let node = c.nodes[0].node.as_ref().expect("up");
    let ok = init_options(
        &c,
        0,
        &[
            "NCA.Example.COM",
            "10.1.2.3",
            "[2001:db8::1]",
            "*.apps.example.com",
        ],
    );
    let res = nabedra_container_apps::cluster::init(node, ok)
        .await
        .expect("a valid list is accepted after the refusals");
    c.nodes[0].machine = Some(res.machine);
    c.shutdown_all().await;
}
