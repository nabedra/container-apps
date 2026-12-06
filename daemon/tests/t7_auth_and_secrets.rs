//! T7 `auth_and_secrets` (plan, Tests): no token, read token on a write, join token on the
//! admin API, revoked token, peer without a cluster certificate, forged gossip packet: all
//! rejected; a secret's plaintext appears in no export, event, log line or database file.
//! Guarantee: G19 (and the trust model, R4). Spec property: Blueprint B08
//! `OneSecretVersionPerGeneration` (a rotation commits a new generation).

mod support;

use nabedra_container_apps::ErrorCode;
use nabedra_container_apps::auth::{Ca, GossipKey, JoinToken};
use nabedra_container_apps::swim::{
    Input, Liveness, Member, Output, Swim, SwimConfig, decode, encode,
};
use nabedra_container_apps::types::*;
use std::io::Write;
use std::sync::{Arc, Mutex};
use std::time::Duration;
use support::*;

/// Every log line of the process, at debug level.
#[derive(Clone, Default)]
struct Capture(Arc<Mutex<Vec<u8>>>);
impl Write for Capture {
    fn write(&mut self, b: &[u8]) -> std::io::Result<usize> {
        self.0.lock().unwrap().extend_from_slice(b);
        Ok(b.len())
    }
    fn flush(&mut self) -> std::io::Result<()> {
        Ok(())
    }
}

fn rejected<T: std::fmt::Debug>(what: &str, r: &nabedra_container_apps::Result<T>) {
    assert!(
        matches!(
            code(r),
            Some(ErrorCode::Unauthenticated | ErrorCode::Forbidden)
        ),
        "{what} was not rejected: {r:?}"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn auth_and_secrets() {
    let logs = Capture::default();
    let sink = logs.clone();
    let _ = tracing_subscriber::fmt()
        .with_max_level(tracing::Level::DEBUG)
        .with_ansi(false)
        .with_writer(move || sink.clone())
        .try_init();

    let mut c = Cluster::new(7).await;
    for _ in 0..3 {
        c.add_node(NodeOpts::default()).await;
    }
    let init = c.init(0).await;
    c.join(1).await;
    c.join(2).await;
    let admin = c.admin().await;
    let addr = c.nodes[0].listen();

    // ── admin API over TLS ──
    let ok = Admin::tls(addr, Some(&init.admin_token)).status().await;
    assert!(ok.is_ok(), "the admin token works over TLS: {ok:?}");
    rejected("no token", &Admin::tls(addr, None).status().await);
    rejected(
        "a wrong token",
        &Admin::tls(addr, Some("nca_tok_000000000000_bogus"))
            .status()
            .await,
    );

    let (_, read) = admin
        .create_token("read", None, None)
        .await
        .expect("read token");
    let reader = Admin::tls(addr, Some(&read));
    assert!(reader.status().await.is_ok(), "a read token reads");
    let bp = Blueprint {
        apps: vec![app("ro", &[("x", "ro/x:1", 1, 0.01, "8Mi")])],
        ..Default::default()
    };
    let w = reader.apply(&bp, None, None).await;
    assert_eq!(
        code(&w),
        Some(ErrorCode::Forbidden),
        "read token wrote: {w:?}"
    );

    let (_, join) = admin
        .create_token("join", Some("10m"), Some(5))
        .await
        .expect("join token");
    let join_bearer = JoinToken::decode(&join)
        .map(|j| j.bearer)
        .unwrap_or(join.clone());
    for b in [&join, &join_bearer] {
        rejected(
            "a join token on GET /v1/status",
            &Admin::tls(addr, Some(b)).status().await,
        );
        rejected(
            "a join token on PUT /v1/blueprint",
            &Admin::tls(addr, Some(b)).apply(&bp, None, None).await,
        );
    }

    let (rid, revokable) = admin
        .create_token("admin", None, None)
        .await
        .expect("admin token");
    assert!(Admin::tls(addr, Some(&revokable)).status().await.is_ok());
    admin.revoke_token(&rid).await.expect("revoke");
    rejected(
        "a revoked token",
        &Admin::tls(addr, Some(&revokable)).status().await,
    );

    // ── peer API without a cluster certificate ──
    let view_path = format!("/peer/v1/view?machine={}&cursor=0", c.nodes[1].id());
    let no_cert = Admin::tls(addr, Some(&init.admin_token))
        .get(&view_path)
        .await;
    assert!(
        no_cert.is_err(),
        "peer API answered without a client certificate"
    );
    let forged_ca = Ca::generate("forged").expect("forged CA");
    let forged = forged_ca
        .issue(c.nodes[1].id(), &[addr.ip()])
        .expect("forged machine cert");
    let foreign = Admin::tls_with_cert(addr, &forged.cert_pem, &forged.key_pem)
        .get(&view_path)
        .await;
    assert!(
        foreign.is_err(),
        "peer API accepted a certificate from another CA"
    );

    // ── forged gossip ──
    let me_sock = tokio::net::UdpSocket::bind((addr.ip(), 0)).await.unwrap();
    let intruder = MachineId(0xdead_beef);
    let cfg = SwimConfig {
        period_ms: 100,
        probe_timeout_ms: 40,
        indirect_probes: 3,
        suspicion_periods: 5,
        piggyback: 8,
    };
    let mut fake = Swim::new(
        cfg,
        Member {
            id: intruder,
            addr: me_sock.local_addr().unwrap(),
            incarnation: 1,
            liveness: Liveness::Alive,
        },
        7,
    );
    let mut msgs = Vec::new();
    for o in fake.step(0, Input::Join { seeds: vec![addr] }) {
        if let Output::Send { message, .. } = o {
            msgs.push(message);
        }
    }
    for t in 1..5u64 {
        for o in fake.step(t * 100, Input::Tick) {
            if let Output::Send { message, .. } = o {
                msgs.push(message);
            }
        }
    }
    assert!(
        !msgs.is_empty(),
        "the SWIM core produced no message to forge"
    );
    let wrong = GossipKey([7u8; 32]);
    for m in &msgs {
        let packet = encode(&wrong, m);
        assert!(
            decode(&GossipKey([8u8; 32]), &packet).is_err(),
            "decode accepted a foreign tag"
        );
        let mut tampered = packet.clone();
        if let Some(b) = tampered.last_mut() {
            *b ^= 1;
        }
        assert!(
            decode(&wrong, &tampered).is_err(),
            "decode accepted a tampered payload"
        );
        for _ in 0..3 {
            me_sock.send_to(&packet, addr).await.unwrap();
        }
    }
    tokio::time::sleep(Duration::from_secs(1)).await; // ten SWIM periods
    for n in 0..3 {
        let members = c.nodes[n].cluster().swim.members();
        assert!(
            members.iter().all(|m| m.id != intruder),
            "node {n} admitted a member from a forged packet"
        );
    }

    // ── secrets never leave in the clear (G19) ──
    let plaintext = "PLAINTEXT-T7-7f3a9c1e5b";
    admin
        .set_secret("api-key", plaintext)
        .await
        .expect("set secret");
    let mut svc = app("svc", &[("api", "svc/api:1", 1, 0.01, "8Mi")]);
    svc.secrets.insert("API_KEY".into(), "api-key".into());
    let bp = Blueprint {
        apps: vec![svc],
        ..Default::default()
    };
    admin.apply(&bp, None, None).await.expect("apply svc");
    let world = c.world.clone();
    wait_for(LONG, "svc/api/0 running with its secret", || {
        let w = world.clone();
        async move {
            w.running_of("svc/api/0")
                .iter()
                .any(|k| k.spec.env.get("API_KEY").map(String::as_str) == Some(plaintext))
        }
    })
    .await;
    let gen1 = admin.instances("svc", "api").await.unwrap()[0].generation;

    // Rotation commits a new generation (rule "Secrets", B08).
    let rotated = "PLAINTEXT-T7-rotated-42d8e0";
    admin.set_secret("api-key", rotated).await.expect("rotate");
    let gen2 = wait_until(LONG, "rotation rolls svc/api to a new generation", || {
        let a = admin.clone();
        async move {
            let l = a.ready_instances("svc", "api").await.ok()?;
            l.first().map(|i| i.generation).filter(|g| *g > gen1)
        }
    })
    .await;
    for k in world.containers() {
        if k.alloc().as_deref() != Some("svc/api/0") {
            continue;
        }
        let v = k.spec.env.get("API_KEY").cloned().unwrap_or_default();
        match k.generation() {
            Some(g) if g == gen1 => assert_eq!(v, plaintext, "OneSecretVersionPerGeneration"),
            Some(g) if g == gen2 => assert_eq!(v, rotated, "OneSecretVersionPerGeneration"),
            _ => {}
        }
    }

    let mut exports = Vec::new();
    exports.push(admin.get("/v1/blueprint").await.unwrap().to_string());
    exports.push(admin.plan(&bp).await.unwrap().to_string());
    exports.push(serde_json::to_string(&admin.history().await.unwrap()).unwrap());
    exports.push(serde_json::to_string(&admin.list_all("/v1/secrets").await.unwrap()).unwrap());
    exports.push(
        admin
            .get("/v1/secrets/api-key")
            .await
            .map(|v| v.to_string())
            .unwrap_or_default(),
    );
    exports.push(serde_json::to_string(&admin.events(0, &[]).await.unwrap()).unwrap());
    for e in &exports {
        for p in [plaintext, rotated] {
            assert!(
                !e.contains(p),
                "G19: secret plaintext in an API export: {e}"
            );
        }
    }
    let backup = c.tmp.path().join("backup.nca");
    let leader = c.leader().await;
    nabedra_container_apps::cluster::backup(c.nodes[leader].cluster(), &backup)
        .await
        .expect("backup");
    c.shutdown_all().await;
    for p in [plaintext, rotated] {
        let hits = db::files_containing(c.tmp.path(), p.as_bytes());
        assert!(hits.is_empty(), "G19: secret plaintext in files {hits:?}");
        let log = logs.0.lock().unwrap();
        assert!(
            !log.windows(p.len()).any(|w| w == p.as_bytes()),
            "G19: secret plaintext in a log line"
        );
    }
}
