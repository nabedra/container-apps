//! Helpers of `v2_connections.rs` and `v2_webhooks.rs` (test ids 90-97, DECISIONS.md point 19).
//! Included by both files with `#[path = "support/v2_connections_webhooks.rs"] mod cw;` (so
//! `support/mod.rs` stays untouched).
//!
//! # Lanes and environments
//!
//! Test ids 90..=97 give the loopback range `127.<id>.x.y`. A test file has more tests than ids,
//! so a test takes a [`lane`] (a mutex per id) and at most four clusters run at a time
//! (DECISIONS 23: a quiet machine). [`Env`] is a cluster of enrolled in-process nodes with an
//! admin credential living in one lane.
//!
//! # Network policy (connections)
//!
//! The in-process machines have no nftables: each machine hands the rule set it would apply to
//! the fake host network (`TestNode::net`, `FakeNet::policies`, one `PolicySet` per change). A
//! rule's `from` is always a pod of THAT machine ("rules are enforced where the connection
//! starts", `net::policy_from_view`), so a flow `src -> dst` is admitted exactly when the last
//! policy of src's machine has a rule naming both addresses, the protocol and (unless the rule
//! has no ports) the destination port. Replies of an admitted flow are stateful and are not
//! rules. [`matrix`] checks every ordered pair of pods against what the declared connections
//! say; [`settle_matrix`] waits until the policies converge on it and then holds.
//!
//! # Webhooks
//!
//! [`Receiver`] is an HTTPS receiver inside the test: a certificate issued at test start by a CA
//! generated at test start ([`TestCa`]); the CA's PEM goes to a temp file the daemon trusts
//! through `NodeConfig::extra_webhook_roots` ([`hooks`] and [`hooks_prod`] are the `tweak`
//! functions that set it). No key material is committed. [`verify_signature`] is the SDK's
//! `webhook.verify` rule (v2.md §14) recomputed with `ring`.

#![allow(dead_code)]

use crate::support::cluster::{Cluster, LONG, NodeOpts};
use crate::support::v2::*;
use bytes::Bytes;
use http_body_util::{BodyExt, Full};
use hyper_util::rt::TokioIo;
use nabedra_container_apps::NodeConfig;
use nabedra_container_apps::types::{PolicySet, Protocol, now_ms};
use serde_json::{Value, json};
use std::collections::BTreeMap;
use std::net::{Ipv4Addr, SocketAddr};
use std::path::PathBuf;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::{Duration, Instant};

// ───────────────────────────── lanes and environments ─────────────────────────────

static LANES: [tokio::sync::Mutex<()>; 8] = [const { tokio::sync::Mutex::const_new(()) }; 8];
/// At most this many clusters run at once.
static RUNNING: tokio::sync::Semaphore = tokio::sync::Semaphore::const_new(4);
const FIRST_ID: u8 = 90;

/// The right to run one cluster in one lane.
pub struct LaneGuard {
    _lane: tokio::sync::MutexGuard<'static, ()>,
    _slot: tokio::sync::SemaphorePermit<'static>,
}

/// Takes lane `n` (0..8) for the life of the returned guard; the test id is `90 + n`.
pub async fn lane(n: usize) -> (LaneGuard, u8) {
    let slot = RUNNING.acquire().await.expect("semaphore");
    let guard = LANES[n].lock().await;
    (
        LaneGuard {
            _lane: guard,
            _slot: slot,
        },
        FIRST_ID + n as u8,
    )
}

/// A cluster of enrolled in-process nodes with an admin credential, living in one lane.
pub struct Env {
    pub c: Cluster,
    pub admin: String,
    _lane: LaneGuard,
}

impl Env {
    /// `nodes` enrolled nodes (node 0 inits, the others join; with three or more, waits for
    /// three voters), every node configured by `tweak`.
    pub async fn new(lane_no: usize, nodes: usize, tweak: Option<fn(&mut NodeConfig)>) -> Env {
        let (guard, id) = lane(lane_no).await;
        let mut c = Cluster::new(id).await;
        c.tweak = tweak;
        for _ in 0..nodes {
            c.add_node(NodeOpts::default()).await;
        }
        c.init(0).await;
        for i in 1..nodes {
            c.join(i).await;
        }
        if nodes >= 3 {
            c.wait_voters(3).await;
        }
        let admin = admin_credential(&c);
        Env {
            c,
            admin,
            _lane: guard,
        }
    }

    /// Admin client of node `i`.
    pub fn v2(&self, i: usize) -> V2 {
        V2::node_tls(&self.c, i, Some(&self.admin))
    }

    /// Admin client of the first node that is up.
    pub fn api(&self) -> V2 {
        for n in &self.c.nodes {
            if n.up() && n.machine.is_some() {
                return self.v2(n.idx);
            }
        }
        panic!("no node is up");
    }

    /// A client with this credential on the first node that is up.
    pub fn api_as(&self, bearer: &str) -> V2 {
        self.api().with_bearer(Some(bearer))
    }

    /// Adds a machine to the running cluster and returns its node index.
    pub async fn add_machine(&mut self) -> usize {
        let i = self.c.add_node(NodeOpts::default()).await;
        self.c.join(i).await;
        i
    }

    /// Stops node `i` and starts it again from its data dir; waits until it serves.
    pub async fn bounce(&mut self, i: usize) {
        self.c.kill(i).await;
        self.c.start(i).await;
        self.c.wait_serving(i).await;
    }

    /// The node index of a machine id (16 hex characters), if it is enrolled here.
    pub fn node_of(&self, machine_id: &str) -> Option<usize> {
        self.c
            .nodes
            .iter()
            .position(|n| n.machine.is_some_and(|m| m.to_string() == machine_id))
    }

    pub async fn shutdown(mut self) {
        self.c.shutdown_all().await;
    }
}

// ───────────────────────────── declarations and calls ─────────────────────────────

/// A `Connection` declaration (v2.md §7.2).
pub fn conn_json(source: &str, target: &str, protocol: &str, both: bool) -> Value {
    json!({"source": source, "target": target, "protocol": protocol, "bidirectional": both,
           "name": null})
}

/// The path of a connection (the ID contains `>` and `/`: percent-encoded, v2.md §1).
pub fn conn_path(id: &str) -> String {
    format!("/v2/connections/{}", enc(id))
}

/// A `Webhook` declaration (v2.md §7.4).
pub fn wh_json(name: &str, url: &str, events: &[&str], secret: &str) -> Value {
    json!({"name": name, "url": url, "events": events, "secret": {"secret": secret}})
}

impl V2 {
    /// `PUT /v2/connections/{derived id}` with `body`, an `Idempotency-Key` of its own.
    pub async fn conn_put(&self, body: Value) -> Resp {
        let id = derived_connection_id(&body);
        self.put(&conn_path(&id), body).await
    }
    pub async fn conn_get(&self, id: &str) -> Resp {
        self.get(&conn_path(id)).await
    }
    pub async fn conn_remove(&self, id: &str) -> Resp {
        self.delete(&conn_path(id)).await
    }
    /// Every connection of `GET /v2/connections[?app_id=]`.
    pub async fn conn_list(&self, app: Option<&str>) -> Vec<Value> {
        match app {
            Some(a) => self.list_all("/v2/connections", &[("app_id", a)]).await,
            None => self.list_all("/v2/connections", &[]).await,
        }
    }

    /// `PUT /v2/webhooks/{name}` with `body`.
    pub async fn wh_put(&self, body: Value) -> Resp {
        let name = body["name"].as_str().unwrap_or("x").to_string();
        self.put(&format!("/v2/webhooks/{}", enc(&name)), body)
            .await
    }
    pub async fn wh_get(&self, name: &str) -> Resp {
        self.get(&format!("/v2/webhooks/{}", enc(name))).await
    }
    pub async fn wh_remove(&self, name: &str) -> Resp {
        self.delete(&format!("/v2/webhooks/{}", enc(name))).await
    }
    pub async fn wh_test(&self, name: &str) -> Resp {
        self.post(&format!("/v2/webhooks/{}:test", enc(name)), json!({}))
            .await
    }
    pub async fn wh_list(&self) -> Vec<Value> {
        self.list_all("/v2/webhooks", &[]).await
    }
    /// Every delivery of a webhook, newest first (panics on a non-2xx page).
    pub async fn wh_deliveries(&self, name: &str) -> Vec<Value> {
        self.list_all(&format!("/v2/webhooks/{}/deliveries", enc(name)), &[])
            .await
    }
    /// One page of deliveries.
    pub async fn wh_deliveries_page(&self, name: &str, limit: u32, token: Option<&str>) -> Resp {
        let lim = limit.to_string();
        let mut q: Vec<(&str, &str)> = vec![("limit", &lim)];
        if let Some(t) = token {
            q.push(("page_token", t));
        }
        self.call("GET", &format!("/v2/webhooks/{}/deliveries", enc(name)))
            .queries(&q)
            .send()
            .await
    }
}

/// The ID a connection declaration has (its name, else `<source>-><target>/<protocol>`).
pub fn derived_connection_id(body: &Value) -> String {
    if let Some(n) = body["name"].as_str() {
        return n.to_string();
    }
    format!(
        "{}->{}/{}",
        body["source"].as_str().unwrap_or(""),
        body["target"].as_str().unwrap_or(""),
        body["protocol"].as_str().unwrap_or("tcp")
    )
}

/// An app declaration with `port` and optionally a `metrics_port`; no `health`, scale `scale`.
pub fn net_app(id: &str, port: u16, metrics: Option<u16>, scale: u32) -> AppJson {
    let mut a = app_json(id).port(port).scale(scale);
    if let Some(m) = metrics {
        a.0["pod_spec"]["metrics_port"] = json!(m);
    }
    a
}

/// The `id` of a `Deployment` answer.
pub fn dep_id(d: &Value) -> String {
    d["id"]
        .as_str()
        .unwrap_or_else(|| panic!("a deployment without id: {d}"))
        .to_string()
}

// ───────────────────────────── pods and the network policy ─────────────────────────────

/// One running pod of an app and the node (machine) it runs on.
#[derive(Clone, Debug)]
pub struct PodAt {
    pub app: String,
    pub id: String,
    pub ip: Ipv4Addr,
    pub node: usize,
    pub ready: bool,
}

/// The app pods of `apps` that run now and have an address (`status` `running` or `ready`).
pub async fn pods_at(env: &Env, apps: &[&str]) -> Vec<PodAt> {
    let api = env.api();
    let mut out = Vec::new();
    for app in apps {
        for p in api.pods(app).await {
            if p["kind"] != "app" {
                continue;
            }
            if !matches!(p["status"].as_str(), Some("running" | "ready")) {
                continue;
            }
            let ip: Option<Ipv4Addr> = p["addresses"][0].as_str().and_then(|s| s.parse().ok());
            let node = p["machine_id"].as_str().and_then(|m| env.node_of(m));
            if let (Some(ip), Some(node)) = (ip, node) {
                out.push(PodAt {
                    app: app.to_string(),
                    id: p["id"].as_str().unwrap_or("").to_string(),
                    ip,
                    node,
                    ready: p["ready"] == json!(true),
                });
            }
        }
    }
    out
}

/// Waits until every `(app, n)` has at least `n` running pods with an address (all `ready` when
/// `ready_only`) and returns them.
pub async fn wait_pods(env: &Env, want: &[(&str, usize)], ready_only: bool) -> Vec<PodAt> {
    let names: Vec<&str> = want.iter().map(|(a, _)| *a).collect();
    let what = format!("running pods {want:?} (ready only: {ready_only})");
    crate::support::wait_until(LONG, &what, || {
        let names = names.clone();
        async move {
            let pods = pods_at(env, &names).await;
            let ok = want.iter().all(|(a, n)| {
                pods.iter()
                    .filter(|p| p.app == *a && (p.ready || !ready_only))
                    .count()
                    >= *n
            });
            ok.then_some(pods)
        }
    })
    .await
}

/// What the app of a policy matrix declares.
#[derive(Clone, Debug)]
pub struct AppNet {
    pub id: String,
    pub port: u16,
    pub metrics: Option<u16>,
}

pub fn netapp(id: &str, port: u16, metrics: Option<u16>) -> AppNet {
    AppNet {
        id: id.to_string(),
        port,
        metrics,
    }
}

/// A deployed connection as the matrix expects it.
#[derive(Clone, Debug)]
pub struct Link {
    pub src: String,
    pub dst: String,
    pub proto: Protocol,
    pub both: bool,
}

pub fn link(src: &str, dst: &str, proto: Protocol, both: bool) -> Link {
    Link {
        src: src.into(),
        dst: dst.into(),
        proto,
        both,
    }
}

/// Whether the declared connections (plus "pods of one app reach each other") admit a flow
/// from a pod of app `s` to port `port` of a pod of app `d` (v2 plan `connections.md`,
/// SEC-205): same app: every port; a connection `s -> d` of this protocol (or the reverse
/// side of a bidirectional one): the target's declared port only.
pub fn expected(
    apps: &[AppNet],
    links: &[Link],
    s: &str,
    d: &str,
    port: u16,
    proto: Protocol,
) -> bool {
    if s == d {
        return true;
    }
    let dport = apps.iter().find(|a| a.id == d).map(|a| a.port);
    links.iter().any(|l| {
        l.proto == proto
            && ((l.src == s && l.dst == d) || (l.both && l.src == d && l.dst == s))
            && Some(port) == dport
    })
}

/// The destination ports probed for `s -> d`: the target's port, its metrics port, the
/// source's own port, and two ports nothing declares.
pub fn probe_ports(apps: &[AppNet], s: &str, d: &str) -> Vec<u16> {
    let mut ports = vec![1234, 5432];
    for a in apps {
        if a.id == d {
            ports.push(a.port);
            ports.extend(a.metrics);
        }
        if a.id == s {
            ports.push(a.port);
        }
    }
    ports.sort_unstable();
    ports.dedup();
    ports
}

/// Whether the rule set admits `from -> to:port` over `proto`.
pub fn admits(p: &PolicySet, from: Ipv4Addr, to: Ipv4Addr, port: u16, proto: Protocol) -> bool {
    p.allow.iter().any(|r| {
        r.protocol == proto
            && r.from.contains(&from)
            && r.to.contains(&to)
            && (r.ports.is_empty() || r.ports.contains(&port))
    })
}

/// The newest rule set machine `node` was told to apply.
pub fn policy_of(c: &Cluster, node: usize) -> Option<PolicySet> {
    c.nodes[node].net.last_policy()
}

/// Every rule set machine `node` was told to apply, oldest first.
pub fn policy_history(c: &Cluster, node: usize) -> Vec<PolicySet> {
    c.nodes[node].net.policies.lock().unwrap().clone()
}

/// The result of probing every ordered pair of pods.
#[derive(Debug, Default)]
pub struct Matrix {
    pub cases: usize,
    pub allowed: usize,
    /// Admitted flows between pods of different apps.
    pub cross_app_allowed: usize,
    /// Admitted flows between pods of different machines.
    pub cross_machine_allowed: usize,
    /// Cases where the machine's policy and the declared connections disagree.
    pub diffs: Vec<String>,
}

/// Probes every ordered pair of distinct pods, every protocol and every [`probe_ports`] port
/// against the newest policy of the source's machine, and compares with [`expected`].
pub fn matrix(c: &Cluster, pods: &[PodAt], apps: &[AppNet], links: &[Link]) -> Matrix {
    let mut m = Matrix::default();
    for s in pods {
        let policy = policy_of(c, s.node);
        for d in pods {
            if s.id == d.id {
                continue;
            }
            for port in probe_ports(apps, &s.app, &d.app) {
                for proto in [Protocol::Tcp, Protocol::Udp] {
                    let want = expected(apps, links, &s.app, &d.app, port, proto);
                    let got = policy
                        .as_ref()
                        .is_some_and(|p| admits(p, s.ip, d.ip, port, proto));
                    m.cases += 1;
                    if got {
                        m.allowed += 1;
                        if s.app != d.app {
                            m.cross_app_allowed += 1;
                        }
                        if s.node != d.node {
                            m.cross_machine_allowed += 1;
                        }
                    }
                    if got != want {
                        m.diffs.push(format!(
                            "{proto:?} {}({}@node{}) -> {}({}@node{}):{port}: policy {}, declared {}",
                            s.app,
                            s.ip,
                            s.node,
                            d.app,
                            d.ip,
                            d.node,
                            if got { "admits" } else { "refuses" },
                            if want { "admits" } else { "refuses" },
                        ));
                    }
                }
            }
        }
    }
    m
}

/// Waits until every machine's policy equals what the declared `links` say for the running
/// pods of `apps`, then holds that for another 700 ms (a policy that flaps fails). Panics with
/// the disagreements. Returns the final matrix.
pub async fn settle_matrix(env: &Env, apps: &[AppNet], links: &[Link], what: &str) -> Matrix {
    let names: Vec<&str> = apps.iter().map(|a| a.id.as_str()).collect();
    let start = Instant::now();
    loop {
        let pods = pods_at(env, &names).await;
        let m = matrix(&env.c, &pods, apps, links);
        if m.diffs.is_empty() && !pods.is_empty() {
            tokio::time::sleep(Duration::from_millis(700)).await;
            let pods = pods_at(env, &names).await;
            let again = matrix(&env.c, &pods, apps, links);
            assert!(
                again.diffs.is_empty(),
                "{what}: the policy did not hold: {:#?}",
                &again.diffs[..again.diffs.len().min(12)]
            );
            return again;
        }
        if start.elapsed() > LONG {
            panic!(
                "{what}: after {LONG:?} the policies still disagree with the connections ({} pods, {} cases): {:#?}",
                pods.len(),
                m.cases,
                &m.diffs[..m.diffs.len().min(12)]
            );
        }
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
}

/// `<app>.internal` -> ready pod addresses, as node `idx`'s resolver table holds them.
pub fn dns_table(c: &Cluster, idx: usize) -> BTreeMap<String, Vec<Ipv4Addr>> {
    c.nodes[idx]
        .cluster()
        .view
        .current()
        .map(|v| nabedra_container_apps::net::dns::table_from_view(&v).records)
        .unwrap_or_default()
}

/// The containers of `apps` the fake runtime holds now: id -> (app, generation).
pub fn live_containers(c: &Cluster, apps: &[&str]) -> BTreeMap<String, (String, u64)> {
    let mut out = BTreeMap::new();
    for app in apps {
        for k in crate::support::v2_secrets_events::running_of(c, app) {
            out.insert(k.id.clone(), (app.to_string(), k.generation().unwrap_or(0)));
        }
    }
    out
}

/// Number of runtime calls so far (a mark for `disturbed_since`).
pub fn call_mark(c: &Cluster) -> u64 {
    c.world.calls().last().map(|k| k.seq).unwrap_or(0)
}

// ───────────────────────────── certificates ─────────────────────────────

/// A certificate authority generated at test start; never written anywhere but to a temp dir.
pub struct TestCa {
    cert_pem: String,
    key_pem: String,
}

impl TestCa {
    pub fn generate(name: &str) -> TestCa {
        let key = rcgen::KeyPair::generate().expect("ca key");
        let mut params = rcgen::CertificateParams::new(Vec::<String>::new()).expect("ca params");
        params
            .distinguished_name
            .push(rcgen::DnType::CommonName, name.to_string());
        params.is_ca = rcgen::IsCa::Ca(rcgen::BasicConstraints::Constrained(0));
        params.key_usages = vec![
            rcgen::KeyUsagePurpose::KeyCertSign,
            rcgen::KeyUsagePurpose::CrlSign,
            rcgen::KeyUsagePurpose::DigitalSignature,
        ];
        let cert = params.self_signed(&key).expect("self-signed ca");
        TestCa {
            cert_pem: cert.pem(),
            key_pem: key.serialize_pem(),
        }
    }

    pub fn pem(&self) -> &str {
        &self.cert_pem
    }

    /// A server certificate for `127.0.0.1` and `localhost` signed by this CA.
    fn server_config(&self) -> Arc<rustls::ServerConfig> {
        use rustls::pki_types::{PrivateKeyDer, PrivatePkcs8KeyDer};
        let ca_key = rcgen::KeyPair::from_pem(&self.key_pem).expect("ca key pem");
        let issuer = rcgen::Issuer::from_ca_cert_pem(&self.cert_pem, ca_key).expect("issuer");
        let key = rcgen::KeyPair::generate_for(&rcgen::PKCS_ECDSA_P256_SHA256).expect("leaf key");
        let mut params =
            rcgen::CertificateParams::new(vec!["localhost".to_string()]).expect("leaf params");
        params
            .subject_alt_names
            .push(rcgen::SanType::IpAddress(std::net::IpAddr::V4(
                Ipv4Addr::LOCALHOST,
            )));
        params.is_ca = rcgen::IsCa::ExplicitNoCa;
        params.key_usages = vec![
            rcgen::KeyUsagePurpose::DigitalSignature,
            rcgen::KeyUsagePurpose::KeyEncipherment,
        ];
        params.extended_key_usages = vec![rcgen::ExtendedKeyUsagePurpose::ServerAuth];
        let cert = params.signed_by(&key, &issuer).expect("leaf cert");
        let chain = vec![cert.der().clone()];
        let private = PrivateKeyDer::Pkcs8(PrivatePkcs8KeyDer::from(key.serialize_der()));
        let cfg = rustls::ServerConfig::builder_with_provider(Arc::new(
            rustls::crypto::ring::default_provider(),
        ))
        .with_safe_default_protocol_versions()
        .expect("protocol versions")
        .with_no_client_auth()
        .with_single_cert(chain, private)
        .expect("server config");
        Arc::new(cfg)
    }
}

struct Trusted {
    ca: TestCa,
    path: PathBuf,
    _dir: tempfile::TempDir,
}

static TRUSTED: OnceLock<Trusted> = OnceLock::new();

fn trusted() -> &'static Trusted {
    TRUSTED.get_or_init(|| {
        let dir = tempfile::Builder::new()
            .prefix("nca-webhook-ca-")
            .tempdir()
            .expect("ca dir");
        let ca = TestCa::generate("nca test webhook receiver CA");
        let path = dir.path().join("ca.pem");
        std::fs::write(&path, ca.pem()).expect("write ca pem");
        Trusted {
            ca,
            path,
            _dir: dir,
        }
    })
}

/// A TLS acceptor presenting a certificate the daemons trust ([`hooks`]); for tests that serve
/// their own receiver.
pub fn trusted_acceptor() -> tokio_rustls::TlsAcceptor {
    tokio_rustls::TlsAcceptor::from(trusted().ca.server_config())
}

/// A `tweak` function: the daemons trust the test CA (`extra_webhook_roots`), may deliver to the
/// loopback receivers of a test (`allow_loopback_webhooks`, DECISIONS 29: off by default, and
/// the daemon's own ports stay refused) and give a receiver 3 s to answer; the retry delays
/// stay at the harness's 100 ms to 800 ms.
pub fn hooks(cfg: &mut NodeConfig) {
    cfg.extra_webhook_roots = vec![trusted().path.clone()];
    cfg.allow_loopback_webhooks = true;
    cfg.webhook_timeout = Duration::from_secs(3);
}

/// Like [`hooks`] with the documented production schedule: first retry after 1 s, delays
/// doubling to 300 s, 10 s per attempt.
pub fn hooks_prod(cfg: &mut NodeConfig) {
    hooks(cfg);
    cfg.webhook_backoff_min = Duration::from_secs(1);
    cfg.webhook_backoff_max = Duration::from_secs(300);
    cfg.webhook_timeout = Duration::from_secs(10);
}

// ───────────────────────────── the HTTPS receiver ─────────────────────────────

/// One request the receiver got.
#[derive(Clone, Debug)]
pub struct Req {
    /// Position among the receiver's requests (1-based).
    pub n: usize,
    pub at: Instant,
    pub at_ms: i64,
    pub method: String,
    pub path: String,
    /// Lower-case header names.
    pub headers: Vec<(String, String)>,
    pub body: Vec<u8>,
}

impl Req {
    pub fn header(&self, name: &str) -> Option<&str> {
        let n = name.to_ascii_lowercase();
        self.headers
            .iter()
            .find(|(k, _)| *k == n)
            .map(|(_, v)| v.as_str())
    }
    pub fn json(&self) -> Value {
        serde_json::from_slice(&self.body)
            .unwrap_or_else(|e| panic!("body is not JSON ({e}): {:?}", self.text()))
    }
    pub fn text(&self) -> String {
        String::from_utf8_lossy(&self.body).into_owned()
    }
    /// `X-NCA-Event-Id` as a number.
    pub fn event_id(&self) -> Option<u64> {
        self.header("x-nca-event-id").and_then(|v| v.parse().ok())
    }
    /// The `t` of `X-NCA-Signature`.
    pub fn signed_at(&self) -> Option<i64> {
        let (t, _) = parse_signature(self.header("x-nca-signature")?).ok()?;
        Some(t)
    }
    /// Whether the signature verifies under `secret` now (SDK rule, 5 minutes of skew).
    pub fn verifies(&self, secret: &str) -> bool {
        verify_signature(
            &self.body,
            self.header("x-nca-signature"),
            secret,
            now_ms(),
            300_000,
        )
        .is_ok()
    }
}

/// What the receiver answers.
#[derive(Clone, Debug)]
pub struct Reply {
    pub status: u16,
    pub delay: Duration,
    pub location: Option<String>,
}

impl Reply {
    pub fn status(status: u16) -> Reply {
        Reply {
            status,
            delay: Duration::ZERO,
            location: None,
        }
    }
    pub fn after(mut self, delay: Duration) -> Reply {
        self.delay = delay;
        self
    }
    pub fn redirect(location: &str) -> Reply {
        Reply {
            status: 302,
            delay: Duration::ZERO,
            location: Some(location.to_string()),
        }
    }
}

/// The receiver's script: the request and its attempt number for that event ID (1-based).
pub type Script = Arc<dyn Fn(&Req, usize) -> Reply + Send + Sync>;

struct St {
    reqs: Mutex<Vec<Req>>,
    script: Mutex<Script>,
    tls_errors: AtomicUsize,
}

/// An HTTPS receiver on `127.0.0.1` in this process. Answers 200 until told otherwise.
pub struct Receiver {
    /// `https://127.0.0.1:<port>/hook`.
    pub url: String,
    pub port: u16,
    st: Arc<St>,
    task: tokio::task::JoinHandle<()>,
}

impl Drop for Receiver {
    fn drop(&mut self) {
        self.task.abort();
    }
}

impl Receiver {
    /// A receiver whose certificate the daemons trust ([`hooks`]).
    pub async fn start() -> Receiver {
        Receiver::start_with(&trusted().ca).await
    }

    /// A receiver with a certificate issued by `ca`.
    pub async fn start_with(ca: &TestCa) -> Receiver {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind receiver");
        let port = listener.local_addr().expect("addr").port();
        let acceptor = tokio_rustls::TlsAcceptor::from(ca.server_config());
        let st = Arc::new(St {
            reqs: Mutex::new(Vec::new()),
            script: Mutex::new(Arc::new(|_, _| Reply::status(200))),
            tls_errors: AtomicUsize::new(0),
        });
        let st2 = st.clone();
        let task = tokio::spawn(async move {
            let mut conns = tokio::task::JoinSet::new();
            loop {
                let Ok((tcp, _)) = listener.accept().await else {
                    continue;
                };
                let acceptor = acceptor.clone();
                let st = st2.clone();
                conns.spawn(async move {
                    let tls = match acceptor.accept(tcp).await {
                        Ok(t) => t,
                        Err(_) => {
                            st.tls_errors.fetch_add(1, Ordering::SeqCst);
                            return;
                        }
                    };
                    let svc = hyper::service::service_fn(move |req| {
                        let st = st.clone();
                        async move { Ok::<_, std::convert::Infallible>(serve(st, req).await) }
                    });
                    let _ = hyper::server::conn::http1::Builder::new()
                        .serve_connection(TokioIo::new(tls), svc)
                        .await;
                });
                while conns.try_join_next().is_some() {}
            }
        });
        Receiver {
            url: format!("https://127.0.0.1:{port}/hook"),
            port,
            st,
            task,
        }
    }

    /// A URL of this receiver with another path.
    pub fn url_at(&self, path: &str) -> String {
        format!("https://127.0.0.1:{}{path}", self.port)
    }

    /// Replaces the script.
    pub fn script(&self, f: impl Fn(&Req, usize) -> Reply + Send + Sync + 'static) {
        *self.st.script.lock().unwrap() = Arc::new(f);
    }

    /// Answers every request with `status` from now on.
    pub fn answer(&self, status: u16) {
        self.script(move |_, _| Reply::status(status));
    }

    pub fn requests(&self) -> Vec<Req> {
        self.st.reqs.lock().unwrap().clone()
    }

    pub fn count(&self) -> usize {
        self.st.reqs.lock().unwrap().len()
    }

    /// Requests that were for event `id`.
    pub fn for_event(&self, id: u64) -> Vec<Req> {
        self.requests()
            .into_iter()
            .filter(|r| r.event_id() == Some(id))
            .collect()
    }

    /// Event IDs in arrival order (one per request).
    pub fn ids(&self) -> Vec<u64> {
        self.requests().iter().filter_map(Req::event_id).collect()
    }

    /// TLS handshakes that failed (a client that does not trust the certificate).
    pub fn tls_errors(&self) -> usize {
        self.st.tls_errors.load(Ordering::SeqCst)
    }

    pub fn clear(&self) {
        self.st.reqs.lock().unwrap().clear();
    }
}

async fn serve(
    st: Arc<St>,
    req: hyper::Request<hyper::body::Incoming>,
) -> hyper::Response<Full<Bytes>> {
    let (parts, body) = req.into_parts();
    let body = body
        .collect()
        .await
        .map(|b| b.to_bytes().to_vec())
        .unwrap_or_default();
    let headers: Vec<(String, String)> = parts
        .headers
        .iter()
        .map(|(k, v)| {
            (
                k.as_str().to_ascii_lowercase(),
                v.to_str().unwrap_or("").to_string(),
            )
        })
        .collect();
    let (request, attempt) = {
        let mut g = st.reqs.lock().unwrap();
        let mut request = Req {
            n: g.len() + 1,
            at: Instant::now(),
            at_ms: now_ms(),
            method: parts.method.to_string(),
            path: parts.uri.path().to_string(),
            headers,
            body,
        };
        let id = request.event_id();
        let attempt = g.iter().filter(|r| r.event_id() == id).count() + 1;
        request.n = g.len() + 1;
        g.push(request.clone());
        (request, attempt)
    };
    let script = st.script.lock().unwrap().clone();
    let reply = script(&request, attempt);
    if !reply.delay.is_zero() {
        tokio::time::sleep(reply.delay).await;
    }
    let mut b = hyper::Response::builder().status(reply.status);
    if let Some(l) = &reply.location {
        b = b.header("location", l);
    }
    b.body(Full::new(Bytes::new())).expect("response")
}

/// A local port nothing listens on.
pub fn closed_port() -> u16 {
    let l = std::net::TcpListener::bind("127.0.0.1:0").expect("bind");
    let p = l.local_addr().expect("addr").port();
    drop(l);
    p
}

/// The address a receiver listens on (for log messages).
pub fn receiver_addr(r: &Receiver) -> SocketAddr {
    SocketAddr::from(([127, 0, 0, 1], r.port))
}

// ───────────────────────────── signatures (v2.md §14) ─────────────────────────────

/// Parses `t=<ms>,v1=<hex>[,v1=<hex>...]` the way the SDK's `webhook.verify` does.
pub fn parse_signature(header: &str) -> Result<(i64, Vec<String>), String> {
    let mut t: Option<i64> = None;
    let mut sigs = Vec::new();
    for part in header.split(',') {
        let part = part.trim();
        if part.is_empty() {
            continue;
        }
        let Some((name, value)) = part.split_once('=') else {
            return Err("the header is malformed".into());
        };
        let (name, value) = (name.trim(), value.trim());
        match name {
            "t" => {
                if t.is_some() || value.is_empty() || !value.bytes().all(|b| b.is_ascii_digit()) {
                    return Err("the timestamp is malformed".into());
                }
                t = Some(value.parse().map_err(|_| "the timestamp is malformed")?);
            }
            "v1" => {
                let v = value.to_ascii_lowercase();
                if v.len() != 64 || !v.bytes().all(|b| b.is_ascii_hexdigit()) {
                    return Err("a v1 signature is malformed".into());
                }
                sigs.push(v);
            }
            _ => {}
        }
    }
    match (t, sigs.is_empty()) {
        (Some(t), false) => Ok((t, sigs)),
        (None, _) => Err("no timestamp".into()),
        (_, true) => Err("no v1 signature".into()),
    }
}

/// `lowercase hex(HMAC-SHA256(secret, "<t>." + body))`.
pub fn sign(secret: &str, t: i64, body: &[u8]) -> String {
    let key = ring::hmac::Key::new(ring::hmac::HMAC_SHA256, secret.as_bytes());
    let mut msg = format!("{t}.").into_bytes();
    msg.extend_from_slice(body);
    hex::encode(ring::hmac::sign(&key, &msg).as_ref())
}

/// The SDK's `webhook.verify` rule: the header exists and parses, `|now - t| <= max_skew`, and
/// some `v1` equals the HMAC of `"<t>." + body` under `secret`.
pub fn verify_signature(
    body: &[u8],
    header: Option<&str>,
    secret: &str,
    now_ms: i64,
    max_skew_ms: i64,
) -> Result<(), String> {
    let header = header.ok_or("no X-NCA-Signature header")?;
    let (t, sigs) = parse_signature(header)?;
    if (now_ms - t).abs() > max_skew_ms {
        return Err(format!("timestamp {t} is outside the allowed skew"));
    }
    let expected = sign(secret, t, body);
    if sigs.iter().any(|s| *s == expected) {
        Ok(())
    } else {
        Err("the signature does not match".into())
    }
}

// ───────────────────────────── events and deliveries ─────────────────────────────

/// Whether event type `ty` matches a subscription entry (exact, or `prefix.*`).
pub fn pattern_matches(pattern: &str, ty: &str) -> bool {
    match pattern.strip_suffix(".*") {
        Some(prefix) => ty.strip_prefix(prefix).is_some_and(|r| r.starts_with('.')),
        None => pattern == ty,
    }
}

/// The IDs of `events` (ascending, as `GET /v2/events` lists them) after `after` whose type
/// matches one of `patterns`.
pub fn matching_ids(events: &[Value], patterns: &[&str], after: u64) -> Vec<u64> {
    events
        .iter()
        .filter(|e| e["id"].as_u64().is_some_and(|i| i > after))
        .filter(|e| {
            let ty = e["type"].as_str().unwrap_or("");
            patterns.iter().any(|p| pattern_matches(p, ty))
        })
        .filter_map(|e| e["id"].as_u64())
        .collect()
}

/// `ids` with later repeats removed (the order of first arrival).
pub fn first_arrivals(ids: &[u64]) -> Vec<u64> {
    let mut seen = std::collections::BTreeSet::new();
    ids.iter().copied().filter(|i| seen.insert(*i)).collect()
}

/// Waits until every event of `ids` is `delivered` in the webhook's delivery log and returns
/// the log. (`ids` may be empty: waits for nothing.)
pub async fn wait_delivered(api: &V2, name: &str, ids: &[u64], within: Duration) -> Vec<Value> {
    let what = format!("webhook {name:?}: events {ids:?} delivered");
    crate::support::wait_until(within, &what, || async {
        let log = api.wh_deliveries(name).await;
        let done = ids.iter().all(|id| {
            log.iter()
                .any(|d| d["event_id"] == json!(id) && d["state"] == json!("delivered"))
        });
        done.then_some(log)
    })
    .await
}

/// The delivery-log entry of an event.
pub fn delivery_of<'a>(log: &'a [Value], event_id: u64) -> Option<&'a Value> {
    log.iter().find(|d| d["event_id"] == json!(event_id))
}

/// Commits `n` events of type `kind` (`data` carries `tag` and the number) and returns their
/// IDs.
pub async fn inject_n(c: &Cluster, kind: &str, tag: &str, n: usize) -> Vec<u64> {
    let mut out = Vec::new();
    for i in 0..n {
        out.push(
            crate::support::v2_secrets_events::inject(c, kind, json!({"tag": tag, "n": i})).await,
        );
    }
    out
}

/// Problems with the gaps between the requests of one event: `gaps[i]` (seconds between
/// attempt i+1 and i+2) must be within `[0.9, 1.1] x nominal[i]` (the documented +-10 %
/// jitter) and at most `slack` seconds more than that (scheduling latency).
pub fn gap_problems(gaps: &[f64], nominal: &[f64], slack: f64) -> Vec<String> {
    let mut out = Vec::new();
    if gaps.len() != nominal.len() {
        out.push(format!(
            "{} gaps, expected {}: {gaps:?}",
            gaps.len(),
            nominal.len()
        ));
    }
    for (i, (g, n)) in gaps.iter().zip(nominal).enumerate() {
        let (lo, hi) = (0.9 * n - 0.03, 1.1 * n + slack);
        if *g < lo || *g > hi {
            out.push(format!(
                "gap {} is {g:.3} s, expected within [{lo:.3}, {hi:.3}] (nominal {n} s)",
                i + 1
            ));
        }
    }
    out
}

/// Seconds between consecutive requests.
pub fn gaps_of(reqs: &[Req]) -> Vec<f64> {
    reqs.windows(2)
        .map(|w| w[1].at.duration_since(w[0].at).as_secs_f64())
        .collect()
}
