//! Helpers of `v2_auth.rs`: API keys, scopes, tokens, join tokens, `/v2/info`, the admin
//! certificate (v2.md §2 to §4, §11.1, §11.4, §11.6, §16). Owner: the auth tester (test ids
//! 44-49). Everything here goes through the public `/v2` API of the in-process clusters, or
//! through the public `cluster::join` / `cluster::init` entry points the CLI also calls.
//!
//! - Ids 44-49 are the only cluster ids of `v2_auth.rs`. Tests of one file run in parallel,
//!   and two clusters of one id must never run together, so [`lock`] serialises the tests that
//!   share an id.
//! - Key parsing here is independent of `auth::keys`: the format of v2.md §3.1 is checked, not
//!   mirrored.

use super::cluster::{Cluster, LONG, join_csr};
use super::v2::*;
use super::wait_until;
use base64::Engine;
use base64::engine::general_purpose::{STANDARD, STANDARD_NO_PAD, URL_SAFE, URL_SAFE_NO_PAD};
use bytes::Bytes;
use http_body_util::{BodyExt, Full};
use hyper_util::rt::TokioIo;
use nabedra_container_apps::cluster::JoinOptions;
use nabedra_container_apps::types::{Command, MachineId};
use serde_json::{Value, json};
use std::net::{IpAddr, SocketAddr};
use std::path::Path;
use std::sync::Arc;
use std::time::{Duration, Instant};
use tokio::sync::{Mutex, MutexGuard};

// ───────────────────────────── one cluster id at a time ─────────────────────────────

static LOCKS: [Mutex<()>; 6] = [const { Mutex::const_new(()) }; 6];

/// Holds the id locks (44..=49) for the length of a test. Several ids are taken in ascending
/// order, so two tests that need two ids cannot deadlock.
pub async fn lock(ids: &[u8]) -> Vec<MutexGuard<'static, ()>> {
    let mut ids = ids.to_vec();
    ids.sort_unstable();
    let mut guards = Vec::new();
    for id in ids {
        assert!((44..=49).contains(&id), "id {id} is not an auth id");
        guards.push(LOCKS[usize::from(id - 44)].lock().await);
    }
    guards
}

// ───────────────────────────── API keys (v2.md §3.1) ─────────────────────────────

/// A decoded `nca_v1.<metadata>.<secret>` key.
#[derive(Clone, Debug)]
pub struct KeyParts {
    pub meta_text: String,
    pub meta: Value,
    pub secret_text: String,
    pub secret: Vec<u8>,
}

/// Splits a key and decodes both parts, asserting the layout on the way: three parts, prefix
/// `nca_v1`, base64url without padding.
#[track_caller]
pub fn parse_key(key: &str) -> KeyParts {
    let parts: Vec<&str> = key.split('.').collect();
    assert_eq!(parts.len(), 3, "a key has three parts separated by '.'");
    assert_eq!(parts[0], "nca_v1", "a key starts with nca_v1");
    assert!(
        !parts[1].contains('=') && !parts[2].contains('='),
        "an issued key is base64url without padding"
    );
    let meta_bytes = URL_SAFE_NO_PAD
        .decode(parts[1])
        .expect("metadata is base64url");
    let secret = URL_SAFE_NO_PAD
        .decode(parts[2])
        .expect("secret is base64url");
    let meta_text = String::from_utf8(meta_bytes).expect("metadata is UTF-8");
    let meta: Value = serde_json::from_str(&meta_text).expect("metadata is JSON");
    KeyParts {
        meta_text,
        meta,
        secret_text: parts[2].to_string(),
        secret,
    }
}

/// A key from a metadata object and secret bytes.
pub fn make_key(meta: &Value, secret: &[u8]) -> String {
    format!(
        "nca_v1.{}.{}",
        URL_SAFE_NO_PAD.encode(serde_json::to_vec(meta).expect("meta")),
        URL_SAFE_NO_PAD.encode(secret)
    )
}

/// The key with one metadata field replaced (the secret stays).
pub fn key_with_meta(key: &str, field: &str, value: Value) -> String {
    let mut p = parse_key(key);
    p.meta[field] = value;
    make_key(&p.meta, &p.secret)
}

/// The key with one bit of its secret flipped (the metadata stays).
pub fn key_with_flipped_secret(key: &str) -> String {
    let mut p = parse_key(key);
    let last = p.secret.len() - 1;
    p.secret[last] ^= 0x01;
    make_key(&p.meta, &p.secret)
}

/// The key with its first secret character replaced by another one of the alphabet (always a
/// different byte: the first character carries six data bits).
pub fn key_with_changed_secret_char(key: &str) -> String {
    let (head, secret) = key.rsplit_once('.').expect("three parts");
    let mut chars: Vec<char> = secret.chars().collect();
    chars[0] = if chars[0] == 'A' { 'B' } else { 'A' };
    format!("{head}.{}", chars.into_iter().collect::<String>())
}

/// The key cut short by `n` characters (inside the secret).
pub fn key_truncated(key: &str, n: usize) -> String {
    key[..key.len() - n].to_string()
}

/// Strings and byte strings under which the secret of a credential could leak: the whole
/// credential, and every part of it in plain text, hex, base64 and base64url. `label` of each
/// is for assertion messages.
pub fn credential_needles(value: &str) -> Vec<(String, Vec<u8>)> {
    let mut out: Vec<(String, Vec<u8>)> =
        vec![("whole credential".into(), value.as_bytes().to_vec())];
    fn add(out: &mut Vec<(String, Vec<u8>)>, label: &str, bytes: &[u8]) {
        out.push((format!("{label} (raw)"), bytes.to_vec()));
        out.push((format!("{label} (hex)"), hex::encode(bytes).into_bytes()));
        for (name, enc) in [
            ("base64", STANDARD.encode(bytes)),
            ("base64 unpadded", STANDARD_NO_PAD.encode(bytes)),
            ("base64url", URL_SAFE_NO_PAD.encode(bytes)),
            ("base64url padded", URL_SAFE.encode(bytes)),
        ] {
            out.push((format!("{label} ({name})"), enc.into_bytes()));
        }
    }
    if value.starts_with("nca_v1.") {
        let p = parse_key(value);
        out.push(("secret part".into(), p.secret_text.clone().into_bytes()));
        add(&mut out, "secret bytes", &p.secret);
    } else if let Some(body) = value.strip_prefix("ncaj_") {
        out.push(("join token body".into(), body.as_bytes().to_vec()));
        let inner = inner_bearer(value);
        out.push(("inner bearer".into(), inner.clone().into_bytes()));
        // `nca_tok_<12 hex>_<secret>`: the secret is base64url and may itself hold `_`, so it
        // is what follows the third `_`, never what follows the last one (a short tail of the
        // secret is a needle that any listing holds by chance).
        if let Some(secret) = inner.splitn(4, '_').nth(3) {
            out.push(("inner bearer secret".into(), secret.as_bytes().to_vec()));
            if let Ok(bytes) = URL_SAFE_NO_PAD.decode(secret) {
                add(&mut out, "inner secret bytes", &bytes);
            }
        }
    }
    // Raw, hex and base64 of the whole credential text too (a store may keep it encoded).
    add(&mut out, "credential text", value.as_bytes());
    out
}

/// Labels of the needles found in `haystack` (empty: none).
pub fn find_needles(haystack: &[u8], needles: &[(String, Vec<u8>)]) -> Vec<String> {
    needles
        .iter()
        .filter(|(_, n)| !n.is_empty() && haystack.windows(n.len()).any(|w| w == n.as_slice()))
        .map(|(l, _)| l.clone())
        .collect()
}

/// Every regular file under `root` (recursively) that holds one of the needles.
pub fn scan_tree(root: &Path, needles: &[(String, Vec<u8>)]) -> Vec<String> {
    let mut hits = Vec::new();
    let mut stack = vec![root.to_path_buf()];
    while let Some(dir) = stack.pop() {
        let Ok(rd) = std::fs::read_dir(&dir) else {
            continue;
        };
        for entry in rd.flatten() {
            let path = entry.path();
            let Ok(meta) = std::fs::symlink_metadata(&path) else {
                continue;
            };
            if meta.is_dir() {
                stack.push(path);
            } else if meta.is_file() {
                if let Ok(bytes) = std::fs::read(&path) {
                    for label in find_needles(&bytes, needles) {
                        hits.push(format!("{}: {label}", path.display()));
                    }
                }
            }
        }
    }
    hits
}

/// The answer as one searchable byte string: status line, every header, the body.
pub fn answer_bytes(r: &Resp) -> Vec<u8> {
    let mut out = format!("{} {}\n", r.status, r.path).into_bytes();
    for (k, v) in r.headers.iter() {
        out.extend_from_slice(k.as_str().as_bytes());
        out.extend_from_slice(b": ");
        out.extend_from_slice(v.as_bytes());
        out.push(b'\n');
    }
    out.extend_from_slice(&r.body);
    out
}

/// The inner bearer (`nca_tok_<id>_<secret>`) of a join token `ncaj_...`: what a joiner puts in
/// `Authorization` on `POST /v2/join` (v2.md §16).
pub fn inner_bearer(join_token: &str) -> String {
    nabedra_container_apps::auth::JoinToken::decode(join_token)
        .expect("a join token decodes")
        .bearer
}

// ───────────────────────────── issuance helpers ─────────────────────────────

impl V2 {
    /// `POST /v2/machines:invite` without confirming.
    pub async fn invite_resp(&self, body: Value) -> Resp {
        self.post("/v2/machines:invite", body).await
    }

    /// An invite (`worker` or `controller`) issued and confirmed.
    pub async fn invite(
        &self,
        role: &str,
        labels: Option<Value>,
        expires_in_ms: Option<u64>,
        max_uses: Option<u32>,
    ) -> Issued {
        let body = json!({"role": role, "labels": labels, "expires_in": expires_in_ms,
                          "max_uses": max_uses});
        let t = self.invite_resp(body).await.ok();
        let id = t["id"].as_str().expect("token id").to_string();
        let value = t["value"].as_str().expect("token value").to_string();
        self.confirm_token(&id).await.ok();
        Issued {
            id,
            scope: t["scope"].as_str().unwrap_or("").to_string(),
            value,
            json: t,
        }
    }

    /// Ids of every token `GET /v2/tokens` lists (admin only), sorted.
    pub async fn token_ids(&self) -> Vec<String> {
        let mut ids: Vec<String> = self
            .list_all("/v2/tokens", &[])
            .await
            .iter()
            .map(|t| t["id"].as_str().expect("token id").to_string())
            .collect();
        ids.sort();
        ids
    }

    /// The listed token with this id.
    pub async fn token_row(&self, id: &str) -> Option<Value> {
        self.list_all("/v2/tokens", &[])
            .await
            .into_iter()
            .find(|t| t["id"] == id)
    }

    /// Ids of every machine `GET /v2/machines` lists, sorted.
    pub async fn machine_ids(&self) -> Vec<String> {
        let mut ids: Vec<String> = self
            .list_all("/v2/machines", &[])
            .await
            .iter()
            .map(|m| m["id"].as_str().expect("machine id").to_string())
            .collect();
        ids.sort();
        ids
    }

    /// What a refused call must leave alone: cluster revision, tokens, machines, apps and the
    /// event log. This client must be admin.
    pub async fn state_digest(&self) -> Value {
        let events = self.events_after(0, &[]).await;
        let mut apps: Vec<String> = self
            .list_apps()
            .await
            .iter()
            .map(|a| a["id"].as_str().unwrap_or("").to_string())
            .collect();
        apps.sort();
        json!({
            "revision": self.revision().await,
            "tokens": self.token_ids().await,
            "machines": self.machine_ids().await,
            "apps": apps,
            "events": events.len(),
            "last_event": events.last().map(|e| e["id"].clone()),
        })
    }
}

/// Polls `check` until it answers true within `within`; returns how long it took.
pub async fn eventually<F, Fut>(within: Duration, what: &str, mut check: F) -> Duration
where
    F: FnMut() -> Fut,
    Fut: std::future::Future<Output = bool>,
{
    let start = Instant::now();
    loop {
        if check().await {
            return start.elapsed();
        }
        assert!(start.elapsed() < within, "not within {within:?}: {what}");
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
}

// ───────────────────────────── enrolment helpers ─────────────────────────────

/// `nca join` of node `idx` through the first other enrolled node with `token`, then restart
/// into the enrolled state and wait until the machine is joined (the same steps as
/// `Cluster::join`, with a token the caller issued through `/v2`). `admin_sans` are the
/// machine's own `--admin-san` names.
pub async fn enrol(c: &mut Cluster, idx: usize, token: &str, admin_sans: &[&str]) -> MachineId {
    if !c.nodes[idx].up() {
        c.start(idx).await;
    }
    let peer = c.any_up_except(idx);
    let opts = JoinOptions {
        peer: c.nodes[peer].advertise(),
        token: token.to_string(),
        cell: None,
        advertise: c.nodes[idx].cfg.advertise,
        ingress: false,
        admin_sans: admin_sans.iter().map(|s| s.to_string()).collect(),
        reserve: Default::default(),
    };
    let id = nabedra_container_apps::cluster::join(c.nodes[idx].node.as_ref().expect("up"), opts)
        .await
        .unwrap_or_else(|e| panic!("join node {idx}: {e}"));
    c.nodes[idx].machine = Some(id);
    // `Cluster::restart` waits for `/v1/status`, which only a voter or learner serves: a worker
    // is restarted without that wait and found through the machine list.
    c.kill(idx).await;
    c.start(idx).await;
    let role = V2::node_local(c, peer)
        .get(&format!("/v2/machines/{id}"))
        .await
        .ok()["role"]
        .clone();
    if role == "controller" {
        c.wait_serving(idx).await;
    }
    c.wait_joined(id).await;
    id
}

/// A cluster of `n` controllers (ids 1..n joined with `join-as-controller` invites issued
/// through `/v2`), all voters.
pub async fn controllers(test_id: u8, n: usize) -> Cluster {
    let mut c = Cluster::new(test_id).await;
    for _ in 0..n {
        c.add_node(Default::default()).await;
    }
    c.init(0).await;
    for idx in 1..n {
        let admin = V2::node_local(&c, 0);
        let invite = admin
            .invite("controller", None, Some(600_000), Some(1))
            .await;
        enrol(&mut c, idx, &invite.value, &[]).await;
    }
    c.wait_voters(n).await;
    c
}

/// Machine ids of the voters, as `GET /v2/cluster/status` of node `idx` reports them.
pub async fn voter_ids(v2: &V2) -> Vec<String> {
    let mut v: Vec<String> = v2.cluster_status().await.ok()["voter_ids"]
        .as_array()
        .expect("voter_ids")
        .iter()
        .map(|x| x.as_str().expect("id").to_string())
        .collect();
    v.sort();
    v
}

/// Waits until `GET /v2/machines/{id}` of `v2` answers 200 with this status.
pub async fn wait_machine_status(v2: &V2, id: &str, status: &str) {
    wait_until(LONG, &format!("machine {id} is {status}"), || async {
        let r = v2.get(&format!("/v2/machines/{}", enc(id))).await;
        (r.status == 200 && r.json["status"] == status).then_some(())
    })
    .await;
}

// ───────────────────────────── raw joins (POST /v2/join, v2.md §16) ─────────────────────────────

/// One machine asking to join: a persisted `install_id`, a key pair's CSR and what it says
/// about itself. The same `Joiner` sent twice is a retry.
#[derive(Clone)]
pub struct Joiner {
    pub install_id: uuid::Uuid,
    pub csr_pem: String,
    pub info: Value,
}

/// A new joiner; `n` makes its hostname and advertise address unique (127.<id>.9.<n>).
pub fn joiner(c: &Cluster, n: u8) -> Joiner {
    let advertise = SocketAddr::new(
        IpAddr::V4(std::net::Ipv4Addr::new(127, c.test_id, 9, n)),
        c.port,
    );
    let mut info = nabedra_container_apps::cluster::machine_info(&c.nodes[0].cfg, advertise);
    info.hostname = format!("raw-joiner-{n}");
    info.addresses = vec![advertise.ip()];
    Joiner {
        install_id: uuid::Uuid::new_v4(),
        csr_pem: join_csr(),
        info: serde_json::to_value(&info).expect("machine info"),
    }
}

/// `POST /v2/join` with `bearer` exactly as given in `Authorization: Bearer`.
pub async fn raw_join_bearer(v2: &V2, bearer: Option<impl AsRef<str>>, j: &Joiner) -> Resp {
    raw_join_bearer_for_role(v2, bearer, j, None).await
}

/// Submit a join request with the optional role precondition.
pub async fn raw_join_bearer_for_role(
    v2: &V2,
    bearer: Option<impl AsRef<str>>,
    j: &Joiner,
    expected_role: Option<&str>,
) -> Resp {
    let mut body = json!({"install_id": j.install_id, "info": j.info, "csr_pem": j.csr_pem});
    if let Some(role) = expected_role {
        body["expected_role"] = json!(role);
    }
    let auth = bearer.map(|b| format!("Bearer {}", b.as_ref()));
    let mut headers: Vec<(&str, &str)> = vec![(
        nabedra_container_apps::v2::DAEMON_VERSION_HEADER,
        nabedra_container_apps::VERSION,
    )];
    if let Some(a) = &auth {
        headers.push(("authorization", a));
    }
    v2.with_bearer(None)
        .raw("POST", "/v2/join", &[], Some(&body), &headers)
        .await
}

/// `POST /v2/join` with the inner bearer of a join token `ncaj_...`, as a real joiner does.
pub async fn raw_join(v2: &V2, join_token: &str, j: &Joiner) -> Resp {
    raw_join_bearer(v2, Some(&inner_bearer(join_token)), j).await
}

// ───────────────────────────── 1.0.0 credentials and the replicated log ─────────────────────────────

/// A well-formed 1.0.0 bearer (`nca_tok_<id>_<secret>`) of role `admin`, written straight into
/// the replicated state, so the credential is valid for everything 1.0.0 ever checked.
pub async fn legacy_admin_bearer(cluster: &Cluster, idx: usize) -> String {
    let t = nabedra_container_apps::auth::generate_token();
    let command: Command = serde_json::from_value(json!({
        "type": "put_token",
        "id": serde_json::to_value(&t.id).expect("token id"),
        "hash": t.hash,
        "role": "admin",
        "expires_at": null,
        "uses_left": null,
    }))
    .expect("put_token command");
    propose(cluster, idx, command).await;
    t.bearer
}

/// Proposes `command` on node `idx` (a voter) and waits for its apply.
pub async fn propose(cluster: &Cluster, idx: usize, command: Command) {
    let raft = cluster.nodes[idx]
        .cluster()
        .raft
        .as_ref()
        .expect("node is a voter");
    raft.propose(command, None)
        .await
        .unwrap_or_else(|e| panic!("propose: {e}"))
        .unwrap_or_else(|e| panic!("apply: {e}"));
}

/// The command the leader's token collector proposes every 15 seconds, with a clock of our
/// choice: the daemon has no injectable clock, and the real wait is 5 minutes (v2.md §11.6).
pub async fn collect_unconfirmed(cluster: &Cluster, idx: usize, now_ms: i64) {
    propose(cluster, idx, Command::ExpirePendingTokens { now: now_ms }).await;
}

/// Wall clock in Unix milliseconds, the clock the daemon stamps entries with.
pub fn now_ms() -> i64 {
    nabedra_container_apps::types::now_ms()
}

// ───────────────────────────── verified TLS (the admin certificate) ─────────────────────────────

/// The CA certificate (PEM) of an API key's metadata.
pub fn ca_of_key(key: &str) -> String {
    parse_key(key).meta["ca_certificate"]
        .as_str()
        .expect("ca_certificate")
        .to_string()
}

/// DER of the first certificate of a PEM text.
pub fn pem_der(pem: &str) -> Vec<u8> {
    use rustls::pki_types::CertificateDer;
    use rustls::pki_types::pem::PemObject;
    CertificateDer::from_pem_slice(pem.as_bytes())
        .expect("PEM certificate")
        .as_ref()
        .to_vec()
}

/// SHA-256 of `bytes`.
pub fn sha256(bytes: &[u8]) -> Vec<u8> {
    ring::digest::digest(&ring::digest::SHA256, bytes)
        .as_ref()
        .to_vec()
}

/// What a verified request got.
#[derive(Debug)]
pub struct TlsAnswer {
    pub status: u16,
    pub body: String,
    /// The certificate chain the server presented (DER, leaf first).
    pub chain: Vec<Vec<u8>>,
}

fn client_config(ca_pem: &str) -> Arc<rustls::ClientConfig> {
    use rustls::pki_types::CertificateDer;
    use rustls::pki_types::pem::PemObject;
    let mut roots = rustls::RootCertStore::empty();
    for cert in CertificateDer::pem_slice_iter(ca_pem.as_bytes()) {
        roots.add(cert.expect("CA PEM")).expect("CA certificate");
    }
    let provider = Arc::new(rustls::crypto::ring::default_provider());
    Arc::new(
        rustls::ClientConfig::builder_with_provider(provider)
            .with_safe_default_protocol_versions()
            .expect("TLS versions")
            .with_root_certificates(roots)
            .with_no_client_auth()
            .into(),
    )
}

/// `GET path` over TLS to `addr`, trusting only `ca_pem` and verifying the certificate for
/// `name` (an IP, which sends no SNI, or a DNS name, which is the SNI). A handshake that fails
/// is `Err` with the debug text of the TLS error (it names the certificate error).
pub async fn verified_get(
    addr: SocketAddr,
    name: &str,
    ca_pem: &str,
    bearer: Option<&str>,
    path: &str,
) -> Result<TlsAnswer, String> {
    let tcp = tokio::net::TcpStream::connect(addr)
        .await
        .map_err(|e| format!("connect {addr}: {e}"))?;
    let server_name =
        rustls::pki_types::ServerName::try_from(name.to_string()).map_err(|e| format!("{e}"))?;
    let tls = tokio_rustls::TlsConnector::from(client_config(ca_pem))
        .connect(server_name, tcp)
        .await
        .map_err(|e| format!("TLS handshake: {e} / {e:?} / {:?}", e.get_ref()))?;
    let chain: Vec<Vec<u8>> = tls
        .get_ref()
        .1
        .peer_certificates()
        .map(|c| c.iter().map(|d| d.as_ref().to_vec()).collect())
        .unwrap_or_default();
    let (mut sender, conn) = hyper::client::conn::http1::handshake(TokioIo::new(tls))
        .await
        .map_err(|e| format!("HTTP handshake: {e}"))?;
    tokio::spawn(async move {
        let _ = conn.await;
    });
    let mut req = hyper::Request::builder()
        .method("GET")
        .uri(path)
        .header("host", "localhost")
        .header(VERSION_HEADER, "2");
    if let Some(b) = bearer {
        req = req.header("authorization", format!("Bearer {b}"));
    }
    let req = req.body(Full::new(Bytes::new())).expect("request");
    let resp = tokio::time::timeout(Duration::from_secs(30), sender.send_request(req))
        .await
        .map_err(|_| "no answer within 30 s".to_string())?
        .map_err(|e| format!("send: {e}"))?;
    let status = resp.status().as_u16();
    let body = resp
        .into_body()
        .collect()
        .await
        .map_err(|e| format!("body: {e}"))?
        .to_bytes();
    Ok(TlsAnswer {
        status,
        body: String::from_utf8_lossy(&body).into_owned(),
        chain,
    })
}

/// What the tests read of one certificate.
#[derive(Debug, Clone)]
pub struct CertInfo {
    pub dns: Vec<String>,
    pub ips: Vec<IpAddr>,
    pub server_auth: bool,
    pub client_auth: bool,
    pub is_ca: bool,
    pub subject_cn: String,
    pub issuer_cn: String,
    pub not_before: i64,
    pub not_after: i64,
}

pub fn cert_info(der: &[u8]) -> CertInfo {
    use x509_parser::extensions::GeneralName;
    let (_, cert) = x509_parser::parse_x509_certificate(der).expect("X.509");
    let mut dns = Vec::new();
    let mut ips = Vec::new();
    if let Ok(Some(san)) = cert.subject_alternative_name() {
        for n in &san.value.general_names {
            match n {
                GeneralName::DNSName(d) => dns.push(d.to_string()),
                GeneralName::IPAddress(b) => match b.len() {
                    4 => ips.push(IpAddr::from(<[u8; 4]>::try_from(*b).expect("v4"))),
                    16 => ips.push(IpAddr::from(<[u8; 16]>::try_from(*b).expect("v6"))),
                    _ => {}
                },
                _ => {}
            }
        }
    }
    let (server_auth, client_auth) = match cert.extended_key_usage() {
        Ok(Some(eku)) => (eku.value.server_auth, eku.value.client_auth),
        _ => (false, false),
    };
    let cn = |name: &x509_parser::x509::X509Name| {
        name.iter_common_name()
            .next()
            .and_then(|c| c.as_str().ok())
            .unwrap_or("")
            .to_string()
    };
    CertInfo {
        dns,
        ips,
        server_auth,
        client_auth,
        is_ca: cert.is_ca(),
        subject_cn: cn(cert.subject()),
        issuer_cn: cn(cert.issuer()),
        not_before: cert.validity().not_before.timestamp(),
        not_after: cert.validity().not_after.timestamp(),
    }
}

/// A self-signed CA nobody trusts: the control that a verified handshake can fail.
pub fn unrelated_ca_pem() -> String {
    let key = rcgen::KeyPair::generate().expect("key");
    let mut params = rcgen::CertificateParams::new(Vec::<String>::new()).expect("params");
    params.is_ca = rcgen::IsCa::Ca(rcgen::BasicConstraints::Constrained(0));
    params
        .distinguished_name
        .push(rcgen::DnType::CommonName, "unrelated test CA");
    params.self_signed(&key).expect("self-signed").pem()
}
