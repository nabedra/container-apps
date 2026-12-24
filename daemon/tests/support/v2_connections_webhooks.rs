//! Helpers of the webhook and usage-delivery tests. Included by the `v3` test files that need
//! them with `#[path = "support/v2_connections_webhooks.rs"] mod cw;` (so `support/mod.rs`
//! stays untouched).
//!
//! # Webhooks
//!
//! [`Receiver`] is an HTTPS receiver inside the test: a certificate issued at test start by a CA
//! generated at test start ([`TestCa`]); the CA's PEM goes to a temp file the daemon trusts
//! through `NodeConfig::extra_webhook_roots` ([`hooks`] is the `tweak` function that sets it).
//! No key material is committed. [`verify_signature`] is the SDK's `webhook.verify` rule
//! recomputed with `aws-lc-rs`.

#![allow(dead_code)]

use bytes::Bytes;
use http_body_util::{BodyExt, Full};
use hyper_util::rt::TokioIo;
use nabedra_container_apps::NodeConfig;
use nabedra_container_apps::types::now_ms;
use serde_json::Value;
use std::net::Ipv4Addr;
use std::path::PathBuf;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::{Duration, Instant};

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
            rustls::crypto::aws_lc_rs::default_provider(),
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

    pub fn requests(&self) -> Vec<Req> {
        self.st.reqs.lock().unwrap().clone()
    }

    /// Requests that were for event `id`.
    pub fn for_event(&self, id: u64) -> Vec<Req> {
        self.requests()
            .into_iter()
            .filter(|r| r.event_id() == Some(id))
            .collect()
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
    let key = aws_lc_rs::hmac::Key::new(aws_lc_rs::hmac::HMAC_SHA256, secret.as_bytes());
    let mut msg = format!("{t}.").into_bytes();
    msg.extend_from_slice(body);
    hex::encode(aws_lc_rs::hmac::sign(&key, &msg).as_ref())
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
