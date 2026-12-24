//! 1.2.2 private images (record VIMG-001 of docs/testing/1.2.2/daemon/rubrics/private_images.csv)
//! and the registries half of VDEL-001 (docs/testing/1.2.2/daemon/rubrics/removal.csv).
//!
//! Every cluster is a simulated one: real daemons in one process, the recording container runtime
//! of `support/fakes.rs`, and, written below, a fake ECR endpoint and a fake instance metadata
//! service (small local HTTP servers, one pair per daemon, reached through
//! `NodeConfig.ecr_endpoint` and `NodeConfig.metadata_url`). Nothing here calls AWS and every
//! AWS key, session token and ECR password is made up.
//!
//! The fake ECR endpoint checks every request's AWS Signature Version 4 itself. The check is
//! written from the SigV4 specification (canonical request, string to sign, derived key) and
//! shares nothing with `daemon/src/ecr.rs`.

#![cfg(feature = "integration-faults")]

mod support;

use base64::Engine;
use base64::engine::general_purpose::STANDARD as B64;
use nabedra_container_apps::auth::DataKey;
use nabedra_container_apps::cluster::{InitOptions, init};
use nabedra_container_apps::machine::view::build_view;
use serde_json::{Value, json};
use std::collections::HashMap;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use support::auth::{answer_bytes, find_needles, scan_tree};
use support::http_client::*;
use support::secrets_events::{canary, capture_logs, captured_logs, find_leaks, wait_running};
use support::v3::{credential_v3, invite_v3, scoped_credential_v3, wait_serving_v3};
use support::{Cluster, LONG, NodeOpts, Op, RegistryUse, db, wait_until};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};

const MIB: u64 = 1 << 20;

const LOGIN_HOST: &str = "registry.example.com";
const KEYS_HOST1: &str = "111111111111.dkr.ecr.eu-west-1.amazonaws.com";
const KEYS_HOST2: &str = "222222222222.dkr.ecr.eu-west-2.amazonaws.com";
const ROLE_HOST1: &str = "333333333333.dkr.ecr.us-east-1.amazonaws.com";
const ROLE_HOST2: &str = "444444444444.dkr.ecr.us-east-2.amazonaws.com";

const AKID_K1: &str = "AKIAVIMGKEYSONE00001";
const AKID_K2: &str = "AKIAVIMGKEYSTWO00002";
const AKID_ROLE_CONTROLLER: &str = "ASIAVIMGROLECTRL0001";
const AKID_ROLE_WORKER: &str = "ASIAVIMGROLEWORK0001";

const TWELVE_HOURS: Duration = Duration::from_secs(12 * 3600);
const TWENTY_MINUTES: Duration = Duration::from_secs(20 * 60);

// ─────────────────────────────────── fake ECR and metadata ───────────────────────────────────

/// What the fake ECR endpoint knows about one access key ID.
#[derive(Clone)]
struct Identity {
    secret: String,
    session_token: Option<String>,
    /// The pull password the endpoint hands out for a call signed by this identity.
    password: String,
}

/// What a daemon's instance role gives it from the fake metadata service.
#[derive(Clone)]
struct RoleCreds {
    role: String,
    access_key: String,
    secret: String,
    token: String,
}

/// One `GetAuthorizationToken` call as the fake endpoint received it.
#[derive(Clone, Debug)]
struct EcrCall {
    /// Index of the daemon whose `ecr_endpoint` received the call.
    node: usize,
    at: Instant,
    access_key: String,
    region: String,
    service: String,
    signed_headers: Vec<String>,
    session_token: Option<String>,
    target: String,
    content_type: String,
    body: Vec<u8>,
    /// Whether the signature and the request shape are what AWS requires; the reason when not.
    verdict: Result<(), String>,
}

/// One request to a fake metadata service.
#[derive(Clone, Debug)]
struct MetaCall {
    node: usize,
    at: Instant,
    method: String,
    path: String,
    /// Whether it carried the session token this service issued to that daemon.
    token_ok: bool,
}

struct AwsState {
    identities: HashMap<String, Identity>,
    lifetime: Duration,
    ecr_calls: Vec<EcrCall>,
    meta_calls: Vec<MetaCall>,
    roles: HashMap<usize, RoleCreds>,
}

struct Aws(Mutex<AwsState>);

impl Aws {
    fn new() -> Arc<Aws> {
        Arc::new(Aws(Mutex::new(AwsState {
            identities: HashMap::new(),
            lifetime: TWELVE_HOURS,
            ecr_calls: Vec::new(),
            meta_calls: Vec::new(),
            roles: HashMap::new(),
        })))
    }
    fn set_identity(&self, access_key: &str, secret: &str, token: Option<&str>, password: &str) {
        self.0.lock().unwrap().identities.insert(
            access_key.to_string(),
            Identity {
                secret: secret.to_string(),
                session_token: token.map(str::to_string),
                password: password.to_string(),
            },
        );
    }
    /// The life of the tokens the endpoint hands out from now on.
    fn set_lifetime(&self, lifetime: Duration) {
        self.0.lock().unwrap().lifetime = lifetime;
    }
    fn set_role(&self, node: usize, role: RoleCreds) {
        self.0.lock().unwrap().roles.insert(node, role);
    }
    fn ecr_calls(&self) -> Vec<EcrCall> {
        self.0.lock().unwrap().ecr_calls.clone()
    }
    fn ecr_calls_in(&self, region: &str) -> Vec<EcrCall> {
        self.ecr_calls()
            .into_iter()
            .filter(|c| c.region == region)
            .collect()
    }
    fn meta_calls(&self) -> Vec<MetaCall> {
        self.0.lock().unwrap().meta_calls.clone()
    }

    fn ecr(&self, node: usize, req: &HttpReq) -> (u16, Vec<u8>) {
        let mut st = self.0.lock().unwrap();
        let identities = st.identities.clone();
        let (parsed, mut verdict) =
            verify_sigv4(req, &|akid| identities.get(akid).map(|i| i.secret.clone()));
        let identity = identities.get(&parsed.access_key);
        let session_token = req.header("x-amz-security-token").map(str::to_string);
        let target = req.header("x-amz-target").unwrap_or("").to_string();
        let content_type = req.header("content-type").unwrap_or("").to_string();
        if verdict.is_ok() {
            let wrong_shape = if req.method != "POST" {
                Some("method is not POST")
            } else if req.target != "/" {
                Some("path is not /")
            } else if target != "AmazonEC2ContainerRegistry_V20150921.GetAuthorizationToken" {
                Some("X-Amz-Target is not GetAuthorizationToken")
            } else if content_type != "application/x-amz-json-1.1" {
                Some("Content-Type is not application/x-amz-json-1.1")
            } else if req.body != b"{}" {
                Some("body is not {}")
            } else {
                None
            };
            let want_token = identity.and_then(|i| i.session_token.clone());
            if let Some(why) = wrong_shape {
                verdict = Err(why.to_string());
            } else if session_token != want_token {
                verdict = Err("session token does not match the identity".to_string());
            } else if want_token.is_some()
                && !parsed
                    .signed_headers
                    .iter()
                    .any(|h| h == "x-amz-security-token")
            {
                verdict = Err("x-amz-security-token is not signed".to_string());
            }
        }
        st.ecr_calls.push(EcrCall {
            node,
            at: Instant::now(),
            access_key: parsed.access_key.clone(),
            region: parsed.region.clone(),
            service: parsed.service.clone(),
            signed_headers: parsed.signed_headers.clone(),
            session_token,
            target,
            content_type,
            body: req.body.clone(),
            verdict: verdict.clone(),
        });
        match (verdict, identity) {
            (Ok(()), Some(identity)) => {
                let expires = (chrono::Utc::now()
                    + chrono::Duration::from_std(st.lifetime).unwrap())
                .timestamp() as f64;
                let token = B64.encode(format!("AWS:{}", identity.password));
                let body = json!({"authorizationData": [{
                    "authorizationToken": token,
                    "expiresAt": expires,
                    "proxyEndpoint": "https://registry.invalid",
                }]});
                (200, serde_json::to_vec(&body).unwrap())
            }
            (Err(why), _) => {
                let body = json!({"__type": "InvalidSignatureException", "message": why});
                (403, serde_json::to_vec(&body).unwrap())
            }
            (Ok(()), None) => (500, b"{}".to_vec()),
        }
    }

    fn meta(&self, node: usize, req: &HttpReq) -> (u16, Vec<u8>) {
        let mut st = self.0.lock().unwrap();
        let session = format!("imds-session-{node}");
        let token_ok = req.header("x-aws-ec2-metadata-token") == Some(session.as_str());
        st.meta_calls.push(MetaCall {
            node,
            at: Instant::now(),
            method: req.method.clone(),
            path: req.target.clone(),
            token_ok,
        });
        let role = st.roles.get(&node).cloned();
        match (req.method.as_str(), req.target.as_str()) {
            ("PUT", "/latest/api/token")
                if req.header("x-aws-ec2-metadata-token-ttl-seconds").is_some() =>
            {
                (200, session.into_bytes())
            }
            ("GET", "/latest/meta-data/iam/security-credentials/") if token_ok => match role {
                Some(r) => (200, format!("{}\n", r.role).into_bytes()),
                None => (404, Vec::new()),
            },
            ("GET", path)
                if token_ok && path.starts_with("/latest/meta-data/iam/security-credentials/") =>
            {
                match role {
                    Some(r) if path.ends_with(&format!("/{}", r.role)) => {
                        let body = json!({
                            "Code": "Success",
                            "Type": "AWS-HMAC",
                            "AccessKeyId": r.access_key,
                            "SecretAccessKey": r.secret,
                            "Token": r.token,
                            "Expiration": "2099-01-01T00:00:00Z",
                        });
                        (200, serde_json::to_vec(&body).unwrap())
                    }
                    _ => (404, Vec::new()),
                }
            }
            _ => (404, Vec::new()),
        }
    }
}

struct HttpReq {
    method: String,
    target: String,
    /// Lowercase names.
    headers: Vec<(String, String)>,
    body: Vec<u8>,
}

impl HttpReq {
    fn header(&self, name: &str) -> Option<&str> {
        self.headers
            .iter()
            .find(|(k, _)| k == name)
            .map(|(_, v)| v.as_str())
    }
}

async fn read_request(stream: &mut TcpStream) -> Option<HttpReq> {
    let mut buf = Vec::new();
    let mut chunk = [0u8; 4096];
    let head_end = loop {
        if let Some(pos) = buf.windows(4).position(|w| w == b"\r\n\r\n") {
            break pos;
        }
        let n = stream.read(&mut chunk).await.ok()?;
        if n == 0 {
            return None;
        }
        buf.extend_from_slice(&chunk[..n]);
    };
    let head = String::from_utf8_lossy(&buf[..head_end]).to_string();
    let mut lines = head.split("\r\n");
    let mut first = lines.next()?.split(' ');
    let method = first.next()?.to_string();
    let target = first.next()?.to_string();
    let headers: Vec<(String, String)> = lines
        .filter_map(|l| {
            l.split_once(':')
                .map(|(k, v)| (k.trim().to_ascii_lowercase(), v.trim().to_string()))
        })
        .collect();
    let len = headers
        .iter()
        .find(|(k, _)| k == "content-length")
        .and_then(|(_, v)| v.parse::<usize>().ok())
        .unwrap_or(0);
    let mut body = buf[head_end + 4..].to_vec();
    while body.len() < len {
        let n = stream.read(&mut chunk).await.ok()?;
        if n == 0 {
            break;
        }
        body.extend_from_slice(&chunk[..n]);
    }
    body.truncate(len);
    Some(HttpReq {
        method,
        target,
        headers,
        body,
    })
}

/// Starts the fake ECR endpoint (`ecr` true) or the fake metadata service of daemon `node` and
/// returns its base URL.
async fn serve(aws: Arc<Aws>, node: usize, ecr: bool) -> String {
    let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind a fake");
    let url = format!("http://{}", listener.local_addr().unwrap());
    tokio::spawn(async move {
        loop {
            let Ok((mut stream, _)) = listener.accept().await else {
                return;
            };
            let aws = aws.clone();
            tokio::spawn(async move {
                let Some(req) = read_request(&mut stream).await else {
                    return;
                };
                let (status, body) = if ecr {
                    aws.ecr(node, &req)
                } else {
                    aws.meta(node, &req)
                };
                let head = format!(
                    "HTTP/1.1 {status} X\r\nContent-Type: application/x-amz-json-1.1\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                    body.len()
                );
                let _ = stream.write_all(head.as_bytes()).await;
                let _ = stream.write_all(&body).await;
                let _ = stream.shutdown().await;
            });
        }
    });
    url
}

// ───────────────────────────── AWS Signature Version 4, from the specification ─────────────────────────────

fn sha256_hex(bytes: &[u8]) -> String {
    hex::encode(aws_lc_rs::digest::digest(&aws_lc_rs::digest::SHA256, bytes).as_ref())
}

fn hmac_sha256(key: &[u8], data: &[u8]) -> Vec<u8> {
    aws_lc_rs::hmac::sign(
        &aws_lc_rs::hmac::Key::new(aws_lc_rs::hmac::HMAC_SHA256, key),
        data,
    )
    .as_ref()
    .to_vec()
}

#[derive(Default)]
struct Parsed {
    access_key: String,
    region: String,
    service: String,
    signed_headers: Vec<String>,
}

/// Recomputes the signature of `req` with the secret key of the access key it names and checks
/// the rules AWS states for the headers: `host` and `x-amz-date` are signed, every `x-amz-*`
/// header of the request is signed, the names are lowercase and sorted, the credential scope
/// matches the date, and the date is within five minutes of now.
fn verify_sigv4(
    req: &HttpReq,
    secret_of: &dyn Fn(&str) -> Option<String>,
) -> (Parsed, Result<(), String>) {
    let mut parsed = Parsed::default();
    let Some(auth) = req.header("authorization") else {
        return (parsed, Err("no Authorization header".into()));
    };
    let Some(rest) = auth.strip_prefix("AWS4-HMAC-SHA256 ") else {
        return (parsed, Err("Authorization is not AWS4-HMAC-SHA256".into()));
    };
    let (mut credential, mut signed, mut signature) = (None, None, None);
    for part in rest.split(',') {
        let part = part.trim();
        if let Some(v) = part.strip_prefix("Credential=") {
            credential = Some(v);
        } else if let Some(v) = part.strip_prefix("SignedHeaders=") {
            signed = Some(v);
        } else if let Some(v) = part.strip_prefix("Signature=") {
            signature = Some(v);
        }
    }
    let (Some(credential), Some(signed), Some(signature)) = (credential, signed, signature) else {
        return (
            parsed,
            Err("Authorization lacks Credential, SignedHeaders or Signature".into()),
        );
    };
    let scope: Vec<&str> = credential.split('/').collect();
    if scope.len() != 5 || scope[4] != "aws4_request" {
        return (
            parsed,
            Err("credential scope is not <akid>/<date>/<region>/<service>/aws4_request".into()),
        );
    }
    parsed.access_key = scope[0].to_string();
    parsed.region = scope[2].to_string();
    parsed.service = scope[3].to_string();
    parsed.signed_headers = signed.split(';').map(str::to_string).collect();
    let Some(amz_date) = req.header("x-amz-date") else {
        return (parsed, Err("no x-amz-date header".into()));
    };
    if amz_date.len() != 16 || !amz_date.is_ascii() || &amz_date[..8] != scope[1] {
        return (
            parsed,
            Err("x-amz-date does not match the credential scope date".into()),
        );
    }
    let number = |range: std::ops::Range<usize>| amz_date[range].parse::<u32>().ok();
    let stamp = (|| {
        chrono::NaiveDate::from_ymd_opt(number(0..4)? as i32, number(4..6)?, number(6..8)?)?
            .and_hms_opt(number(9..11)?, number(11..13)?, number(13..15)?)
            .map(|t| t.and_utc().timestamp())
    })();
    let Some(stamp) = stamp else {
        return (parsed, Err("x-amz-date is not YYYYMMDDTHHMMSSZ".into()));
    };
    if (chrono::Utc::now().timestamp() - stamp).abs() > 300 {
        return (
            parsed,
            Err("x-amz-date is more than five minutes from now".into()),
        );
    }
    let names = parsed.signed_headers.clone();
    let names = &names;
    if !names.iter().any(|n| n == "host") || !names.iter().any(|n| n == "x-amz-date") {
        return (parsed, Err("host and x-amz-date must be signed".into()));
    }
    if names.iter().any(|n| n != &n.to_ascii_lowercase()) || !names.windows(2).all(|w| w[0] < w[1])
    {
        return (
            parsed,
            Err("signed header names must be lowercase and sorted".into()),
        );
    }
    if let Some((name, _)) = req
        .headers
        .iter()
        .find(|(k, _)| k.starts_with("x-amz-") && !names.contains(k))
    {
        return (parsed, Err(format!("header {name} is not signed")));
    }
    let Some(secret) = secret_of(scope[0]) else {
        return (parsed, Err("unknown access key ID".into()));
    };
    let (path, query) = req
        .target
        .split_once('?')
        .unwrap_or((req.target.as_str(), ""));
    let mut pairs: Vec<&str> = query.split('&').filter(|p| !p.is_empty()).collect();
    pairs.sort();
    let mut canonical_headers = String::new();
    for name in names {
        let Some(value) = req.header(name) else {
            return (
                parsed,
                Err(format!("signed header {name} is not in the request")),
            );
        };
        let value = value.split_whitespace().collect::<Vec<_>>().join(" ");
        canonical_headers.push_str(&format!("{name}:{value}\n"));
    }
    let canonical_request = format!(
        "{}\n{}\n{}\n{}\n{}\n{}",
        req.method,
        if path.is_empty() { "/" } else { path },
        pairs.join("&"),
        canonical_headers,
        signed,
        sha256_hex(&req.body)
    );
    let credential_scope = format!("{}/{}/{}/aws4_request", scope[1], scope[2], scope[3]);
    let string_to_sign = format!(
        "AWS4-HMAC-SHA256\n{amz_date}\n{credential_scope}\n{}",
        sha256_hex(canonical_request.as_bytes())
    );
    let k_date = hmac_sha256(format!("AWS4{secret}").as_bytes(), scope[1].as_bytes());
    let k_region = hmac_sha256(&k_date, scope[2].as_bytes());
    let k_service = hmac_sha256(&k_region, scope[3].as_bytes());
    let k_signing = hmac_sha256(&k_service, b"aws4_request");
    let expected = hex::encode(hmac_sha256(&k_signing, string_to_sign.as_bytes()));
    let verdict = if expected == signature {
        Ok(())
    } else {
        Err("the signature does not match the one recomputed from the secret key".to_string())
    };
    (parsed, verdict)
}

// ───────────────────────────────────── the simulated cluster ─────────────────────────────────────

/// Node 0 is the one controller and the API node; nodes `1..=workers` are workers labelled
/// `vimg=worker`. Every node's `ecr_endpoint` and `metadata_url` point at its own pair of fakes.
struct Fx {
    cluster: Cluster,
    api: ApiClient,
    admin_key: String,
    /// Every answer this test received, searchable.
    seen: Mutex<Vec<(String, Vec<u8>)>>,
}

impl Fx {
    async fn start(test_id: u8, workers: usize, aws: Arc<Aws>) -> Fx {
        capture_logs();
        let mut cluster = Cluster::new(test_id).await;
        for _ in 0..=workers {
            let idx = cluster.add_node(NodeOpts::default()).await;
            cluster.nodes[idx].cfg.ecr_endpoint = Some(serve(aws.clone(), idx, true).await);
            cluster.nodes[idx].cfg.metadata_url = Some(serve(aws.clone(), idx, false).await);
        }
        cluster.start(0).await;
        let initialised = init(
            cluster.nodes[0].node.as_ref().unwrap(),
            InitOptions {
                name: format!("private-image-{test_id}"),
                advertise: cluster.nodes[0].advertise(),
                pod_cidr: "100.64.0.0/10".parse().unwrap(),
                machine_prefix: 24,
                restore: None,
                restore_authority: None,
                admin_sans: Vec::new(),
                reserve: Default::default(),
            },
        )
        .await
        .expect("init node 0");
        cluster.nodes[0].machine = Some(initialised.machine);
        cluster.admin_token = Some(initialised.api_key.clone());
        cluster.init_result = Some(initialised);
        cluster.kill(0).await;
        cluster.start(0).await;
        wait_serving_v3(&cluster, 0, true).await;
        let admin_key = admin_credential(&cluster);
        let api = ApiClient::node_tls(&cluster, 0, Some(&admin_key));
        for worker in 1..=workers {
            let token = invite_v3(&cluster, 0, "worker").await;
            cluster
                .try_join(worker, 0, &token)
                .await
                .unwrap_or_else(|e| panic!("join worker {worker}: {e}"));
            cluster.kill(worker).await;
            cluster.start(worker).await;
            wait_serving_v3(&cluster, worker, false).await;
            let id = cluster.nodes[worker].id();
            wait_until(LONG, "the worker is joined and reachable", || async {
                let state = cluster.nodes[0].cluster().group_state()?;
                state
                    .machine(id)
                    .ok()
                    .flatten()
                    .filter(|m| m.joined && m.reachable)
                    .map(|_| ())
            })
            .await;
            api.call("POST", &format!("/v3/machines/{id}:label"))
                .version("3")
                .json(json!({"labels": {"vimg": "worker"}}))
                .send()
                .await
                .ok();
        }
        Fx {
            cluster,
            api,
            admin_key,
            seen: Mutex::new(Vec::new()),
        }
    }

    async fn finish(mut self) {
        self.cluster.shutdown_all().await;
    }

    /// The first worker, which pulls everything an app declared `on_worker` runs.
    fn worker(&self) -> usize {
        1
    }

    fn keep(&self, what: &str, resp: &Resp) {
        self.seen
            .lock()
            .unwrap()
            .push((what.to_string(), answer_bytes(resp)));
    }

    async fn call_with(
        &self,
        api: &ApiClient,
        method: &str,
        path: &str,
        body: Option<Value>,
        query: &[(&str, &str)],
    ) -> Resp {
        let mut call = api.call(method, path).version("3").queries(query);
        if let Some(body) = body {
            call = call.json(body);
        }
        let resp = call.send().await;
        self.keep(&format!("{method} {path}"), &resp);
        resp
    }

    /// An admin call on `/v3`, recorded for the leak search.
    async fn call(&self, method: &str, path: &str, body: Option<Value>) -> Resp {
        self.call_with(&self.api, method, path, body, &[]).await
    }

    async fn put_secret(&self, name: &str, value: &str) {
        let resp = self
            .call(
                "PUT",
                &format!("/v3/secrets/{name}"),
                Some(json!({"value": value})),
            )
            .await;
        assert!(resp.is_success(), "set secret {name}: {}", resp.summary());
    }

    async fn deploy_raw(&self, spec: &Value) -> Resp {
        self.call(
            "POST",
            "/v3/deploy",
            Some(json!({"resources": [{"kind": "app", "spec": spec}]})),
        )
        .await
    }

    async fn deploy(&self, spec: &Value) -> Value {
        let resp = self.deploy_raw(spec).await;
        assert!(resp.is_success(), "deploy: {}", resp.summary());
        resp.json
    }

    async fn preview(&self, spec: &Value) -> Value {
        let resp = self
            .call(
                "POST",
                "/v3/deploy",
                Some(json!({"resources": [{"kind": "app", "spec": spec}], "dry_run": true})),
            )
            .await;
        assert!(resp.is_success(), "preview: {}", resp.summary());
        resp.json
    }

    async fn get(&self, path: &str) -> Value {
        let resp = self.call("GET", path, None).await;
        assert!(resp.is_success(), "{}", resp.summary());
        resp.json
    }

    async fn pods(&self, app: &str) -> Vec<Value> {
        let resp = self
            .call_with(
                &self.api,
                "GET",
                &format!("/v3/apps/{app}/pods"),
                None,
                &[("limit", "100")],
            )
            .await;
        assert!(resp.is_success(), "{}", resp.summary());
        resp.json["items"].as_array().cloned().unwrap_or_default()
    }

    async fn history(&self, app: &str) -> Vec<Value> {
        let resp = self
            .call_with(
                &self.api,
                "GET",
                &format!("/v3/apps/{app}/history"),
                None,
                &[("limit", "100")],
            )
            .await;
        assert!(resp.is_success(), "{}", resp.summary());
        resp.json["items"].as_array().cloned().unwrap_or_default()
    }

    async fn events(&self) -> Vec<Value> {
        let resp = self
            .call_with(
                &self.api,
                "GET",
                "/v3/events",
                None,
                &[("cursor", "0"), ("limit", "1000")],
            )
            .await;
        assert!(resp.is_success(), "{}", resp.summary());
        resp.json["items"].as_array().cloned().unwrap_or_default()
    }

    /// Makes the autoscaler run `n` pods of `app` (an external total rule with target 1); no
    /// deploy is involved.
    async fn scale_to(&self, app: &str, n: u32) {
        let resp = self
            .call(
                "POST",
                &format!("/v3/apps/{app}/metrics"),
                Some(json!({"name": "queue", "value": n})),
            )
            .await;
        assert!(
            resp.is_success(),
            "push the queue metric: {}",
            resp.summary()
        );
        wait_running(&self.cluster, &[(app, n as usize)]).await;
    }

    /// Registry accesses of kind `pull` that machine `machine` made for images containing `what`.
    fn pulls_on(&self, machine: usize, what: &str) -> Vec<RegistryUse> {
        self.cluster
            .world
            .registry_uses()
            .into_iter()
            .filter(|u| u.machine == machine && u.call == "pull" && u.image.contains(what))
            .collect()
    }

    /// What a worker holds in the sealed cache of the secrets its voter gave it, opened with the
    /// worker's own cache key: `(instance, WorkerSecrets as JSON)`.
    fn worker_cache(&self, node: usize) -> Vec<(String, Value)> {
        let conn = db::open(&self.cluster.nodes[node].cfg.local_db()).expect("open local.db");
        let key: Vec<u8> = conn
            .query_row(
                "SELECT value FROM identity WHERE key = 'worker_secret_cache_key'",
                [],
                |r| r.get(0),
            )
            .expect("the worker has a cache key");
        let key = DataKey(key.try_into().expect("a 32-byte cache key"));
        let mut st = conn
            .prepare("SELECT instance, ciphertext FROM worker_secret_cache")
            .unwrap();
        let rows: Vec<(String, Vec<u8>)> = st
            .query_map([], |r| Ok((r.get(0)?, r.get(1)?)))
            .unwrap()
            .collect::<Result<_, _>>()
            .unwrap();
        rows.into_iter()
            .map(|(instance, sealed)| {
                let plain = key.open(&sealed).expect("open a cached row");
                (
                    instance,
                    serde_json::from_slice(&plain).expect("cached JSON"),
                )
            })
            .collect()
    }

    /// The view a worker stored (its `view` and `view_endpoint` rows in local.db).
    fn worker_stored_view(&self, node: usize) -> Vec<u8> {
        let conn = db::open(&self.cluster.nodes[node].cfg.local_db()).expect("open local.db");
        let mut out: Vec<u8> = conn
            .query_row("SELECT body FROM view WHERE id = 1", [], |r| {
                r.get::<_, String>(0)
            })
            .unwrap_or_default()
            .into_bytes();
        let mut st = conn.prepare("SELECT body FROM view_endpoint").unwrap();
        for body in st
            .query_map([], |r| r.get::<_, String>(0))
            .unwrap()
            .flatten()
        {
            out.extend_from_slice(body.as_bytes());
        }
        out
    }

    /// The view the cluster builds for `node` (what its voters hand it), serialized and `Debug`.
    fn built_view(&self, node: usize) -> Vec<u8> {
        let state = self.cluster.nodes[0]
            .cluster()
            .group_state()
            .expect("a voter");
        let view = build_view(state, self.cluster.nodes[node].id()).expect("build the view");
        let mut out = serde_json::to_vec(&view).unwrap();
        out.extend_from_slice(format!("{view:?}").as_bytes());
        out
    }
}

fn app_spec(id: &str, image: Value, on_worker: bool) -> Value {
    let mut spec = json!({
        "id": id, "image": image, "port": null,
        "reserved_cpu": 0.1, "reserved_memory": 32 * MIB,
        "scale": {"min": 1, "max": 4, "scale_up_cooldown": 1, "scale_down_cooldown": 3_600_000,
                  "rules": [{"type": "custom", "name": "queue", "target": 1,
                             "aggregation": "total", "source": "external"}]},
    });
    if on_worker {
        spec["requires"] = json!({"vimg": "worker"});
    }
    spec
}

fn login_image(reference: &str, secret: &str, username: &str) -> Value {
    json!({"ref": reference, "credentials": {
        "type": "login", "username": username, "password": {"secret": secret}}})
}

fn keys_image(reference: &str, access_key: &str, secret: &str) -> Value {
    json!({"ref": reference, "credentials": {
        "type": "aws_iam", "access_key": access_key, "secret_key": {"secret": secret}}})
}

fn role_image(reference: &str) -> Value {
    json!({"ref": reference, "credentials": {"type": "aws_iam"}})
}

fn pod_keys(items: &[Value]) -> Vec<(String, u64)> {
    let mut keys: Vec<(String, u64)> = items
        .iter()
        .map(|p| {
            (
                p["id"].as_str().expect("pod id").to_string(),
                p["generation"].as_u64().expect("pod generation"),
            )
        })
        .collect();
    keys.sort();
    keys
}

/// Container creations, stops and removals of containers of `app` after runtime call `seq`.
fn container_ops_since(fx: &Fx, seq: u64, app: &str) -> (usize, usize, usize) {
    let prefix = format!("{app}/");
    let calls: Vec<_> = fx
        .cluster
        .world
        .calls_since(seq)
        .into_iter()
        .filter(|c| c.alloc.as_deref().is_some_and(|a| a.starts_with(&prefix)))
        .collect();
    let count = |op: Op| calls.iter().filter(|c| c.op == op).count();
    (count(Op::Create), count(Op::Stop), count(Op::Remove))
}

fn checked_call(call: &EcrCall, access_key: &str, region: &str, what: &str) {
    assert_eq!(
        call.verdict,
        Ok(()),
        "{what}: the SigV4 signature or the request shape is wrong"
    );
    assert_eq!(
        call.access_key, access_key,
        "{what}: signed with this access key"
    );
    assert_eq!(call.region, region, "{what}: signed for this region");
    assert_eq!(call.service, "ecr", "{what}: signed for the ecr service");
    assert_eq!(
        call.target, "AmazonEC2ContainerRegistry_V20150921.GetAuthorizationToken",
        "{what}: X-Amz-Target"
    );
    assert_eq!(
        call.content_type, "application/x-amz-json-1.1",
        "{what}: Content-Type"
    );
    assert_eq!(call.body, b"{}", "{what}: body");
    for header in ["host", "x-amz-date", "x-amz-target", "content-type"] {
        assert!(
            call.signed_headers.iter().any(|h| h == header),
            "{what}: {header} is signed ({:?})",
            call.signed_headers
        );
    }
}

fn assert_all_pulls(pulls: &[RegistryUse], expected: (&str, &str, &str), what: &str) {
    assert!(!pulls.is_empty(), "{what}: the worker pulled the image");
    for pull in pulls {
        assert_eq!(
            pull.auth,
            Some((expected.0.into(), expected.1.into(), expected.2.into())),
            "{what}: the pull carries this login (server, username, password)"
        );
        assert!(pull.accepted, "{what}: the registry accepted the pull");
    }
}

// ─────────────────────────────── 1. login credentials and rotation ───────────────────────────────

/// `login`: the pull on a worker carries the username and the secret's value; a new value for the
/// secret is used by the next pod's pull with no deploy and no restart of the existing pod
/// (VIMG-001: login, "Pulls use the secret's current value").
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn login_pull_and_rotation() {
    let fx = Fx::start(232, 1, Aws::new()).await;
    let w = fx.worker();
    let (pw1, pw2) = (canary("login-one"), canary("login-two"));
    fx.cluster.world.require_login(LOGIN_HOST, "acme-bot", &pw1);
    fx.put_secret("registry-password", &pw1).await;
    let image = login_image(
        "registry.example.com/acme/web:3",
        "registry-password",
        "acme-bot",
    );
    fx.deploy(&app_spec("acme", image.clone(), true)).await;
    wait_running(&fx.cluster, &[("acme", 1)]).await;

    // Sentence: "deploy an app with login credentials; the pull on a worker carries that
    // username and the secret's value".
    let pulls = fx.pulls_on(w, "acme/web");
    assert_all_pulls(
        &pulls,
        (LOGIN_HOST, "acme-bot", &pw1),
        "login pull on the worker",
    );
    let app = fx.get("/v3/apps/acme").await;
    assert_eq!(
        app["image"], image,
        "reads return the image as declared, with the secret reference"
    );
    // The controller's own access at deploy (pinning the image) used the same login.
    let pinned = fx
        .cluster
        .world
        .registry_uses()
        .into_iter()
        .filter(|u| u.machine == 0 && u.image.contains("acme/web"))
        .collect::<Vec<_>>();
    assert!(
        !pinned.is_empty(),
        "the API node resolved the image at deploy"
    );
    for u in &pinned {
        assert_eq!(
            u.auth,
            Some((LOGIN_HOST.into(), "acme-bot".into(), pw1.clone())),
            "the deploy-time resolution used the login"
        );
    }

    // Sentence: "Set a new value for the login secret ..., then place a new pod: its pull uses the
    // new values, no deploy ran, and the existing pods keep their IDs and restart counts."
    let pods_before = pod_keys(&fx.pods("acme").await);
    let history_before = fx.history("acme").await.len();
    let version_before = fx.get("/v3/apps/acme").await["version"].clone();
    let events_before = fx.events().await;
    let seq = fx.cluster.world.last_seq();
    let first_container = fx.cluster.world.running_of("acme/")[0].id.clone();

    fx.put_secret("registry-password", &pw2).await;
    fx.cluster.world.require_login(LOGIN_HOST, "acme-bot", &pw2);
    assert_eq!(
        fx.cluster.world.evict_images(w, LOGIN_HOST),
        1,
        "the worker's image store was emptied"
    );
    fx.scale_to("acme", 2).await;

    let pulls = fx.pulls_on(w, "acme/web");
    assert_eq!(pulls.len(), 2, "the new pod made one more pull");
    assert_all_pulls(
        &pulls[1..],
        (LOGIN_HOST, "acme-bot", &pw2),
        "pull after the new value",
    );
    assert_eq!(
        pulls[0].auth.as_ref().unwrap().2,
        pw1,
        "the first pull used the first value"
    );
    let pods_after = pod_keys(&fx.pods("acme").await);
    assert_eq!(pods_after.len(), 2, "two pods now");
    assert!(
        pods_before.iter().all(|p| pods_after.contains(p)),
        "the existing pod keeps its ID and generation: {pods_before:?} vs {pods_after:?}"
    );
    assert_eq!(
        container_ops_since(&fx, seq, "acme"),
        (1, 0, 0),
        "one container created (the new pod), none stopped or removed"
    );
    assert!(
        fx.cluster
            .world
            .running_of("acme/")
            .iter()
            .any(|c| c.id == first_container),
        "the first pod's container still runs"
    );
    assert_eq!(
        fx.history("acme").await.len(),
        history_before,
        "no deploy: history is unchanged"
    );
    assert_eq!(
        fx.get("/v3/apps/acme").await["version"],
        version_before,
        "no deploy: version unchanged"
    );
    let new_events: Vec<Value> = fx.events().await[events_before.len()..].to_vec();
    let types: Vec<&str> = new_events
        .iter()
        .filter_map(|e| e["type"].as_str())
        .collect();
    println!("events after the new value: {types:?}");
    assert!(
        types
            .iter()
            .all(|t| !t.contains("deploy") && !t.contains("rollout")),
        "no deploy or rollout event after the new value: {types:?}"
    );
    fx.finish().await;
}

// ─────────────────────────────── 2. aws_iam with keys ───────────────────────────────

/// `aws_iam` with keys: one signed `GetAuthorizationToken`, the worker gets only `AWS` and the
/// password; reuse within the token's life, a new call for a token 20 minutes from expiry, and a
/// rotated secret key (VIMG-001: keys, token reuse, rotation).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn aws_keys_pull() {
    let aws = Aws::new();
    let fx = Fx::start(233, 1, aws.clone()).await;
    let w = fx.worker();
    let (sk1, sk2, sk3) = (
        canary("aws-sk-one"),
        canary("aws-sk-two"),
        canary("aws-sk-three"),
    );
    let (p1, p2, p3) = (canary("ecr-one"), canary("ecr-two"), canary("ecr-three"));
    aws.set_identity(AKID_K1, &sk1, None, &p1);
    fx.cluster.world.require_login(KEYS_HOST1, "AWS", &p1);
    fx.put_secret("aws-secret-key", &sk1).await;
    let reference = format!("{KEYS_HOST1}/web:3");
    fx.deploy(&app_spec(
        "keyed",
        keys_image(&reference, AKID_K1, "aws-secret-key"),
        true,
    ))
    .await;
    wait_running(&fx.cluster, &[("keyed", 1)]).await;

    // Sentence: "the fake ECR endpoint receives one GetAuthorizationToken call whose SigV4
    // signature the test verifies with the secret key".
    let calls = aws.ecr_calls();
    assert_eq!(
        calls.len(),
        1,
        "one GetAuthorizationToken call for the deploy and the pull: {calls:?}"
    );
    checked_call(&calls[0], AKID_K1, "eu-west-1", "keys call");
    assert_eq!(
        calls[0].session_token, None,
        "long-lived keys send no session token"
    );
    println!(
        "keys: the single ECR call came from node {} (controller is node 0, worker is node {w})",
        calls[0].node
    );
    assert_eq!(
        calls[0].node, 0,
        "the call came from the controller, not from the worker"
    );

    // Sentence: "the worker's pull carries username AWS and the password inside the returned
    // token".
    let pulls = fx.pulls_on(w, KEYS_HOST1);
    assert_all_pulls(&pulls, (KEYS_HOST1, "AWS", &p1), "keys pull on the worker");

    // Sentence: "what the worker received and stored holds no AWS key".
    let cache = fx.worker_cache(w);
    let (_, received) = cache
        .iter()
        .find(|(instance, _)| instance.starts_with("keyed/"))
        .expect("the worker cached what its voter gave it for the pod");
    assert_eq!(
        received["registry"]["username"], "AWS",
        "the worker received username AWS"
    );
    assert_eq!(
        received["registry"]["password"],
        p1.as_str(),
        "the worker received the ECR password"
    );
    assert_eq!(received["registry"]["server"], KEYS_HOST1);
    let received_text = received.to_string();
    assert!(
        !received_text.contains(&sk1),
        "what the worker received holds no AWS secret key"
    );
    assert!(
        !received_text.contains(AKID_K1),
        "what the worker received holds no AWS access key ID"
    );
    let needles = vec![
        ("AWS secret key".to_string(), sk1.clone().into_bytes()),
        ("AWS access key ID".to_string(), AKID_K1.as_bytes().to_vec()),
    ];
    assert_eq!(
        scan_tree(&fx.cluster.nodes[w].cfg.data_dir, &needles),
        Vec::<String>::new(),
        "no file in the worker's data directory holds an AWS key"
    );
    assert_eq!(
        find_needles(&fx.worker_stored_view(w), &needles),
        Vec::<String>::new(),
        "the view the worker stored holds no AWS key"
    );
    assert_eq!(
        find_needles(&fx.built_view(w), &needles),
        Vec::<String>::new(),
        "the view built for the worker holds no AWS key"
    );

    // Sentence: "A second pull within the token's life makes no new ECR call."
    assert_eq!(
        fx.cluster.world.evict_images(w, KEYS_HOST1),
        1,
        "the worker's image store was emptied"
    );
    fx.scale_to("keyed", 2).await;
    assert_eq!(
        aws.ecr_calls().len(),
        1,
        "the second pull made no new ECR call"
    );
    let pulls = fx.pulls_on(w, KEYS_HOST1);
    assert_eq!(pulls.len(), 2, "the second pod pulled");
    assert_all_pulls(&pulls, (KEYS_HOST1, "AWS", &p1), "second keys pull");

    // Sentence: "Set a new value ... for the secret key, then place a new pod: its pull uses the
    // new values, no deploy ran, and the existing pods keep their IDs and restart counts."
    let pods_before = pod_keys(&fx.pods("keyed").await);
    let history_before = fx.history("keyed").await.len();
    let version_before = fx.get("/v3/apps/keyed").await["version"].clone();
    let seq = fx.cluster.world.last_seq();
    fx.put_secret("aws-secret-key", &sk2).await;
    aws.set_identity(AKID_K1, &sk2, None, &p2);
    fx.cluster.world.require_login(KEYS_HOST1, "AWS", &p2);
    assert_eq!(fx.cluster.world.evict_images(w, KEYS_HOST1), 1);
    fx.scale_to("keyed", 3).await;
    let calls = aws.ecr_calls();
    assert_eq!(calls.len(), 2, "the new secret key made one new ECR call");
    checked_call(
        &calls[1],
        AKID_K1,
        "eu-west-1",
        "call after the new secret key (verified with the new key)",
    );
    let pulls = fx.pulls_on(w, KEYS_HOST1);
    assert_eq!(pulls.len(), 3);
    assert_all_pulls(
        &pulls[2..],
        (KEYS_HOST1, "AWS", &p2),
        "pull after the new secret key",
    );
    let pods_after = pod_keys(&fx.pods("keyed").await);
    assert_eq!(pods_after.len(), 3);
    assert!(
        pods_before.iter().all(|p| pods_after.contains(p)),
        "existing pods keep their IDs and generation: {pods_before:?} vs {pods_after:?}"
    );
    assert_eq!(
        container_ops_since(&fx, seq, "keyed"),
        (1, 0, 0),
        "one new container, no stop or removal"
    );
    assert_eq!(
        fx.history("keyed").await.len(),
        history_before,
        "no deploy ran: history is unchanged"
    );
    assert_eq!(
        fx.get("/v3/apps/keyed").await["version"],
        version_before,
        "no deploy ran: version unchanged"
    );

    // Sentence: "with a token 20 minutes from expiry a new call is made".
    aws.set_identity(AKID_K2, &sk3, None, &p3);
    aws.set_lifetime(TWENTY_MINUTES);
    fx.cluster.world.require_login(KEYS_HOST2, "AWS", &p3);
    fx.put_secret("aws-secret-key-two", &sk3).await;
    let reference = format!("{KEYS_HOST2}/web:3");
    fx.deploy(&app_spec(
        "short",
        keys_image(&reference, AKID_K2, "aws-secret-key-two"),
        true,
    ))
    .await;
    wait_running(&fx.cluster, &[("short", 1)]).await;
    let first = aws.ecr_calls_in("eu-west-2");
    println!(
        "short-lived token: {} calls after the first pod",
        first.len()
    );
    assert!(
        first.len() >= 2,
        "the token the deploy fetched had 20 minutes left, so the pull fetched another: {first:?}"
    );
    for call in &first {
        checked_call(call, AKID_K2, "eu-west-2", "short-lived token call");
    }
    assert_eq!(fx.cluster.world.evict_images(w, KEYS_HOST2), 1);
    fx.scale_to("short", 2).await;
    let second = aws.ecr_calls_in("eu-west-2");
    assert!(
        second.len() > first.len(),
        "a second pull with a token 20 minutes from expiry made a new call: {} then {}",
        first.len(),
        second.len()
    );
    assert_all_pulls(
        &fx.pulls_on(w, KEYS_HOST2),
        (KEYS_HOST2, "AWS", &p3),
        "short-lived token pulls",
    );
    // The twelve-hour calls of the first app were all there was in eu-west-1.
    assert_eq!(
        aws.ecr_calls_in("eu-west-1").len(),
        2,
        "twelve-hour tokens: one call per secret key value"
    );
    fx.finish().await;
}

// ─────────────────────────────── 3. aws_iam without keys ───────────────────────────────

/// `aws_iam` with no keys: the worker reads its role from the metadata service and signs the ECR
/// call itself; no controller makes an ECR call for that pull (VIMG-001: role).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn aws_role_pull() {
    let aws = Aws::new();
    let fx = Fx::start(234, 1, aws.clone()).await;
    let w = fx.worker();
    let pr = canary("ecr-role");
    let controller_role = RoleCreds {
        role: "vimg-controller-role".into(),
        access_key: AKID_ROLE_CONTROLLER.into(),
        secret: canary("role-secret-controller"),
        token: canary("session-controller"),
    };
    let worker_role = RoleCreds {
        role: "vimg-worker-role".into(),
        access_key: AKID_ROLE_WORKER.into(),
        secret: canary("role-secret-worker"),
        token: canary("session-worker"),
    };
    for (node, role) in [(0, &controller_role), (w, &worker_role)] {
        aws.set_role(node, role.clone());
        aws.set_identity(&role.access_key, &role.secret, Some(&role.token), &pr);
    }
    fx.cluster.world.require_login(ROLE_HOST1, "AWS", &pr);

    let started = Instant::now();
    let reference = format!("{ROLE_HOST1}/web:3");
    fx.deploy(&app_spec("roled", role_image(&reference), true))
        .await;
    let deployed = Instant::now();
    let at_deploy = aws.ecr_calls();
    wait_running(&fx.cluster, &[("roled", 1)]).await;
    let calls = aws.ecr_calls();

    // What was seen at deploy time (reported in the evidence note).
    println!(
        "role deploy: {} ECR call(s) during the deploy, from nodes {:?}; controller is node 0",
        at_deploy.len(),
        at_deploy.iter().map(|c| c.node).collect::<Vec<_>>()
    );
    println!(
        "role: all ECR calls: nodes {:?}",
        calls.iter().map(|c| c.node).collect::<Vec<_>>()
    );
    let controller_calls: Vec<&EcrCall> = calls.iter().filter(|c| c.node == 0).collect();
    let worker_calls: Vec<&EcrCall> = calls.iter().filter(|c| c.node == w).collect();
    assert_eq!(
        calls.len(),
        controller_calls.len() + worker_calls.len(),
        "only the two daemons called ECR"
    );

    // Sentence: "the worker asks the metadata service for role credentials, the ECR call is
    // signed with them".
    assert_eq!(
        worker_calls.len(),
        1,
        "the worker made one ECR call: {calls:?}"
    );
    checked_call(
        worker_calls[0],
        AKID_ROLE_WORKER,
        "us-east-1",
        "worker role call",
    );
    assert_eq!(
        worker_calls[0].session_token.as_deref(),
        Some(worker_role.token.as_str()),
        "the worker's call carries its role's session token"
    );
    assert!(
        worker_calls[0]
            .signed_headers
            .iter()
            .any(|h| h == "x-amz-security-token"),
        "the session token header is signed"
    );
    let meta: Vec<MetaCall> = aws
        .meta_calls()
        .into_iter()
        .filter(|m| m.node == w && m.at >= started)
        .collect();
    let steps: Vec<(String, String, bool)> = meta
        .iter()
        .map(|m| (m.method.clone(), m.path.clone(), m.token_ok))
        .collect();
    println!("worker metadata calls since the deploy began: {steps:?}");
    let position = |method: &str, path: &str| {
        meta.iter()
            .position(|m| m.method == method && m.path == path)
    };
    let token = position("PUT", "/latest/api/token").expect("IMDSv2 session token requested");
    let listing = position("GET", "/latest/meta-data/iam/security-credentials/")
        .expect("role name requested");
    let creds = position(
        "GET",
        &format!(
            "/latest/meta-data/iam/security-credentials/{}",
            worker_role.role
        ),
    )
    .expect("role credentials requested");
    assert!(
        token < listing && listing < creds,
        "IMDSv2 order: token, role name, credentials"
    );
    assert!(
        meta[listing].token_ok && meta[creds].token_ok,
        "the role requests carried the session token"
    );
    let pulls = fx.pulls_on(w, ROLE_HOST1);
    assert_all_pulls(&pulls, (ROLE_HOST1, "AWS", &pr), "role pull on the worker");
    let pull_call = fx
        .cluster
        .world
        .calls()
        .into_iter()
        .find(|c| c.machine == w && matches!(&c.op, Op::Pull(image) if image.contains(ROLE_HOST1)))
        .expect("the worker's pull is in the runtime log");

    // Sentence: "no controller makes an ECR call for that pull". The controller's calls are the
    // deploy-time image pin; none is made once the deploy returned or around the pull.
    assert!(
        !controller_calls.is_empty() && controller_calls.iter().all(|c| c.at <= deployed),
        "every controller ECR call happened during the deploy (image pin), none after it: {controller_calls:?}"
    );
    assert!(
        controller_calls
            .iter()
            .all(|c| c.at < worker_calls[0].at && c.at < pull_call.at),
        "no controller ECR call at or after the worker's call and pull"
    );
    for c in &controller_calls {
        checked_call(
            c,
            AKID_ROLE_CONTROLLER,
            "us-east-1",
            "controller deploy-time call",
        );
    }
    assert!(
        worker_calls[0].at < pull_call.at,
        "the worker's ECR call precedes its pull"
    );

    // Nothing is stored: no role secret or session token in the worker's files or views, and no
    // delivered login for the allocation.
    let needles = vec![
        (
            "role secret key".to_string(),
            worker_role.secret.clone().into_bytes(),
        ),
        (
            "role session token".to_string(),
            worker_role.token.clone().into_bytes(),
        ),
        (
            "role access key ID".to_string(),
            AKID_ROLE_WORKER.as_bytes().to_vec(),
        ),
    ];
    assert_eq!(
        scan_tree(&fx.cluster.nodes[w].cfg.data_dir, &needles),
        Vec::<String>::new(),
        "nothing of the role's keys is stored on the worker"
    );
    assert_eq!(
        find_needles(&fx.worker_stored_view(w), &needles),
        Vec::<String>::new()
    );
    assert_eq!(
        find_needles(&fx.built_view(w), &needles),
        Vec::<String>::new()
    );
    for (instance, cached) in fx.worker_cache(w) {
        if instance.starts_with("roled/") {
            assert!(
                cached["registry"].is_null(),
                "no login was delivered for a role pull"
            );
        }
    }

    // Sentence: "A second pull within the token's life makes no new ECR call".
    assert_eq!(fx.cluster.world.evict_images(w, ROLE_HOST1), 1);
    fx.scale_to("roled", 2).await;
    assert_eq!(
        aws.ecr_calls_in("us-east-1").len(),
        calls.len(),
        "the second pull made no new ECR call, from the worker or from a controller"
    );
    assert_eq!(fx.pulls_on(w, ROLE_HOST1).len(), 2);

    // Sentence: "with a token 20 minutes from expiry a new call is made".
    aws.set_lifetime(TWENTY_MINUTES);
    fx.cluster.world.require_login(ROLE_HOST2, "AWS", &pr);
    let reference = format!("{ROLE_HOST2}/web:3");
    fx.deploy(&app_spec("roled-short", role_image(&reference), true))
        .await;
    wait_running(&fx.cluster, &[("roled-short", 1)]).await;
    let first: Vec<EcrCall> = aws
        .ecr_calls_in("us-east-2")
        .into_iter()
        .filter(|c| c.node == w)
        .collect();
    assert!(
        !first.is_empty(),
        "the worker made a call for the first pull"
    );
    assert_eq!(fx.cluster.world.evict_images(w, ROLE_HOST2), 1);
    fx.scale_to("roled-short", 2).await;
    let second: Vec<EcrCall> = aws
        .ecr_calls_in("us-east-2")
        .into_iter()
        .filter(|c| c.node == w)
        .collect();
    assert!(
        second.len() > first.len(),
        "a second pull with a token 20 minutes from expiry made a new call: {} then {}",
        first.len(),
        second.len()
    );
    for call in &second {
        checked_call(call, AKID_ROLE_WORKER, "us-east-2", "short-lived role call");
    }
    assert_all_pulls(
        &fx.pulls_on(w, ROLE_HOST2),
        (ROLE_HOST2, "AWS", &pr),
        "short-lived role pulls",
    );
    fx.finish().await;
}

// ─────────────────────────────── 4. refusals and the deploy token ───────────────────────────────

/// `aws_iam` on a non-ECR host, literal secrets, deleting a named secret, and the deploy token's
/// reach (VIMG-001).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn refusals_and_scope() {
    let fx = Fx::start(235, 0, Aws::new()).await;

    // Sentence: "aws_iam on ghcr.io is invalid".
    let ghcr = app_spec(
        "ghcr-app",
        json!({"ref": "ghcr.io/acme/web:1", "credentials": {"type": "aws_iam"}}),
        false,
    );
    let resp = fx.deploy_raw(&ghcr).await;
    let err = resp.expect_error(400, "invalid");
    println!("aws_iam on ghcr.io: {} at path {:?}", err.message, err.path);
    assert!(
        err.path.as_deref().is_some_and(|p| p.contains("image")),
        "the path names the image: {:?}",
        err.path
    );
    // Sentence: "a literal secret_key or password is invalid at its path".
    let literal_key = "literal-secret-key-value-01";
    let resp = fx
        .deploy_raw(&app_spec(
            "literal-key",
            json!({"ref": format!("{KEYS_HOST1}/web:3"), "credentials": {
                "type": "aws_iam", "access_key": AKID_K1, "secret_key": literal_key}}),
            false,
        ))
        .await;
    let err = resp.expect_error(400, "invalid");
    assert!(
        err.path
            .as_deref()
            .is_some_and(|p| p.ends_with("image.credentials.secret_key")),
        "a literal secret_key is invalid at image.credentials.secret_key: {:?}",
        err.path
    );
    assert!(
        !resp.text().contains(literal_key),
        "the refusal does not echo the literal"
    );
    let literal_password = "literal-password-value-02";
    let resp = fx
        .deploy_raw(&app_spec(
            "literal-password",
            json!({"ref": "registry.example.com/acme/web:3", "credentials": {
                "type": "login", "username": "acme-bot", "password": literal_password}}),
            false,
        ))
        .await;
    let err = resp.expect_error(400, "invalid");
    assert!(
        err.path
            .as_deref()
            .is_some_and(|p| p.ends_with("image.credentials.password")),
        "a literal password is invalid at image.credentials.password: {:?}",
        err.path
    );
    assert!(
        !resp.text().contains(literal_password),
        "the refusal does not echo the literal"
    );
    let apps = fx.get("/v3/apps").await;
    assert_eq!(
        apps["items"].as_array().map(Vec::len),
        Some(0),
        "none of the refused declarations was stored: {apps}"
    );

    // Sentence: "deleting a secret that a declaration's credentials name is conflict".
    let pw = canary("scope-login");
    fx.cluster.world.require_login(LOGIN_HOST, "acme-bot", &pw);
    fx.put_secret("registry-password", &pw).await;
    fx.put_secret("unused-secret", "an unused value").await;
    let image = login_image(
        "registry.example.com/acme/web:3",
        "registry-password",
        "acme-bot",
    );
    let spec = app_spec("acme", image.clone(), false);
    fx.deploy(&spec).await;
    let resp = fx
        .call("DELETE", "/v3/secrets/registry-password", None)
        .await;
    let err = resp.expect_error(409, "conflict");
    println!("delete of a named secret: {}", err.message);
    assert_eq!(
        fx.call("GET", "/v3/secrets/registry-password", None)
            .await
            .status,
        200,
        "the named secret is still there"
    );
    let resp = fx.call("DELETE", "/v3/secrets/unused-secret", None).await;
    assert!(
        resp.is_success(),
        "control: an unreferenced secret is deleted: {}",
        resp.summary()
    );

    // Sentence: "With a deploy token for the app, a deploy that changes only ref succeeds and one
    // that changes credentials is 403."
    fx.put_secret("other-secret", "another value").await;
    let token = credential_v3(
        &fx.cluster,
        0,
        json!({"scope": "deploy", "workloads": ["app/acme"]}),
    )
    .await;
    let deploy_key = fx.api.with_bearer(Some(&token));
    let send = |spec: Value| {
        let deploy_key = deploy_key.clone();
        let fx = &fx;
        async move {
            fx.call_with(
                &deploy_key,
                "POST",
                "/v3/deploy",
                Some(json!({"resources": [{"kind": "app", "spec": spec}]})),
                &[],
            )
            .await
        }
    };
    let mut changed_ref = spec.clone();
    changed_ref["image"]["ref"] = json!("registry.example.com/acme/web:4");
    let resp = send(changed_ref).await;
    assert!(
        resp.is_success(),
        "a deploy token changes only ref: {}",
        resp.summary()
    );
    let app = fx.get("/v3/apps/acme").await;
    assert_eq!(
        app["image"]["ref"], "registry.example.com/acme/web:4",
        "the new ref is deployed"
    );
    assert_eq!(
        app["image"]["credentials"], image["credentials"],
        "the credentials are unchanged"
    );
    for (what, edit) in [
        (
            "another username",
            json!({"type": "login", "username": "someone-else", "password": {"secret": "registry-password"}}),
        ),
        (
            "another secret",
            json!({"type": "login", "username": "acme-bot", "password": {"secret": "other-secret"}}),
        ),
    ] {
        let mut spec = app_spec("acme", image.clone(), false);
        spec["image"]["ref"] = json!("registry.example.com/acme/web:4");
        spec["image"]["credentials"] = edit;
        let resp = send(spec).await;
        resp.expect_error(403, "forbidden");
        println!(
            "deploy token, credentials changed ({what}): {}",
            resp.status
        );
        let unchanged = fx.get("/v3/apps/acme").await;
        assert_eq!(
            unchanged["image"]["credentials"], image["credentials"],
            "{what}: nothing was stored"
        );
    }
    let mut dropped = app_spec("acme", image.clone(), false);
    dropped["image"] = json!({"ref": "registry.example.com/acme/web:4"});
    send(dropped).await.expect_error(403, "forbidden");
    let mut both = app_spec("acme", image.clone(), false);
    both["image"]["ref"] = json!("registry.example.com/acme/web:5");
    both["image"]["credentials"]["username"] = json!("someone-else");
    send(both).await.expect_error(403, "forbidden");
    assert_eq!(
        fx.get("/v3/apps/acme").await["image"]["ref"],
        "registry.example.com/acme/web:4",
        "the refused deploys changed nothing"
    );
    fx.finish().await;
}

// ─────────────────────────────── 5. no secret appears anywhere ───────────────────────────────

/// The leak search over every answer, the event stream, the logs and every machine's view, with
/// a login app, a keys app and a role app running, plus its two controls (VIMG-001).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn no_secret_leaks() {
    let aws = Aws::new();
    let fx = Fx::start(236, 1, aws.clone()).await;
    let w = fx.worker();
    let login_pw = canary("leak-login");
    let aws_sk = canary("leak-aws-sk");
    let ecr_keys = canary("leak-ecr-keys");
    let ecr_role = canary("leak-ecr-role");
    let role_controller = RoleCreds {
        role: "leak-controller-role".into(),
        access_key: AKID_ROLE_CONTROLLER.into(),
        secret: canary("leak-role-secret-c"),
        token: canary("leak-session-c"),
    };
    let role_worker = RoleCreds {
        role: "leak-worker-role".into(),
        access_key: AKID_ROLE_WORKER.into(),
        secret: canary("leak-role-secret-w"),
        token: canary("leak-session-w"),
    };
    for (node, role) in [(0, &role_controller), (w, &role_worker)] {
        aws.set_role(node, role.clone());
        aws.set_identity(&role.access_key, &role.secret, Some(&role.token), &ecr_role);
    }
    aws.set_identity(AKID_K1, &aws_sk, None, &ecr_keys);
    fx.cluster
        .world
        .require_login(LOGIN_HOST, "acme-bot", &login_pw);
    fx.cluster.world.require_login(KEYS_HOST1, "AWS", &ecr_keys);
    fx.cluster.world.require_login(ROLE_HOST1, "AWS", &ecr_role);
    fx.put_secret("registry-password", &login_pw).await;
    fx.put_secret("aws-secret-key", &aws_sk).await;

    let specs = [
        app_spec(
            "acme",
            login_image(
                "registry.example.com/acme/web:3",
                "registry-password",
                "acme-bot",
            ),
            true,
        ),
        app_spec(
            "keyed",
            keys_image(&format!("{KEYS_HOST1}/web:3"), AKID_K1, "aws-secret-key"),
            true,
        ),
        app_spec("roled", role_image(&format!("{ROLE_HOST1}/web:3")), true),
    ];
    let mut deployments = Vec::new();
    for spec in &specs {
        let answer = fx.deploy(spec).await;
        deployments.push(answer["id"].as_str().map(str::to_string));
    }
    wait_running(&fx.cluster, &[("acme", 1), ("keyed", 1), ("roled", 1)]).await;
    // A preview that changes the ref contacts the registry again, with the credentials.
    for spec in &specs[..3] {
        let mut changed = spec.clone();
        let reference = changed["image"]["ref"]
            .as_str()
            .unwrap()
            .replace(":3", ":5");
        changed["image"]["ref"] = json!(reference);
        let preview = fx.preview(&changed).await;
        assert!(
            preview["review_token"].is_string(),
            "a preview answers a review token: {preview}"
        );
    }
    for app in ["acme", "keyed", "roled"] {
        fx.get(&format!("/v3/apps/{app}")).await;
        fx.get(&format!("/v3/apps/{app}/status")).await;
        fx.pods(app).await;
        fx.history(app).await;
    }
    for id in deployments.iter().flatten() {
        fx.get(&format!("/v3/deployments/{id}")).await;
    }
    for path in [
        "/v3/apps",
        "/v3/secrets",
        "/v3/machines",
        "/v3/cluster/status",
    ] {
        fx.get(path).await;
    }
    let events = fx.events().await;
    assert!(!events.is_empty(), "the event stream has events to search");
    let stream = fx
        .api
        .raw_stream(
            "/v3/events",
            &[("follow", "true"), ("cursor", "0")],
            1_000_000,
            Duration::from_secs(2),
        )
        .await;
    assert_eq!(
        stream.status,
        200,
        "the event stream answers: {}",
        stream.summary()
    );
    assert!(
        !stream.lines().is_empty(),
        "the event stream carried events"
    );
    fx.keep("event stream", &stream);

    // Controls that the pulls are real: the secret-bearing apps authenticated, the plain one did not.
    assert_all_pulls(
        &fx.pulls_on(w, "acme/web"),
        (LOGIN_HOST, "acme-bot", &login_pw),
        "login app",
    );
    assert_all_pulls(
        &fx.pulls_on(w, KEYS_HOST1),
        (KEYS_HOST1, "AWS", &ecr_keys),
        "keys app",
    );
    assert_all_pulls(
        &fx.pulls_on(w, ROLE_HOST1),
        (ROLE_HOST1, "AWS", &ecr_role),
        "role app",
    );

    // The leak search.
    let needles: Vec<(&str, &str)> = vec![
        ("login password", &login_pw),
        ("AWS secret key", &aws_sk),
        ("ECR password (keys)", &ecr_keys),
        ("ECR password (role)", &ecr_role),
        ("role secret key (controller)", &role_controller.secret),
        ("role session token (controller)", &role_controller.token),
        ("role secret key (worker)", &role_worker.secret),
        ("role session token (worker)", &role_worker.token),
    ];
    let mut answers = Vec::new();
    for (what, bytes) in fx.seen.lock().unwrap().iter() {
        answers.extend_from_slice(what.as_bytes());
        answers.push(b'\n');
        answers.extend_from_slice(bytes);
        answers.push(b'\n');
    }
    let search = |answers: &[u8]| -> Vec<(String, Vec<String>)> {
        let haystacks: Vec<(String, Vec<u8>)> = vec![
            ("API answers (deploy, preview, app get, pods, history, status, lists, event stream)".into(), answers.to_vec()),
            ("event page".into(), serde_json::to_vec(&events).unwrap()),
            ("daemon logs".into(), captured_logs().into_bytes()),
            ("view of the controller".into(), fx.built_view(0)),
            ("view of the worker".into(), fx.built_view(w)),
            ("view stored by the worker".into(), fx.worker_stored_view(w)),
        ];
        haystacks
            .into_iter()
            .map(|(name, bytes)| (name, find_leaks(&bytes, &needles)))
            .collect()
    };
    let sizes: Vec<usize> = vec![answers.len(), captured_logs().len()];
    println!(
        "leak search over {} bytes of answers and {} bytes of daemon log",
        sizes[0], sizes[1]
    );
    assert!(
        sizes[0] > 10_000 && sizes[1] > 10_000,
        "the haystacks are not empty: {sizes:?}"
    );
    for (name, hits) in search(&answers) {
        assert!(hits.is_empty(), "secret values found in {name}: {hits:?}");
    }

    // Control: the same search finds a planted copy of the password.
    let mut planted_answers = answers.clone();
    planted_answers.extend_from_slice(format!("planted {login_pw}").as_bytes());
    let found = search(&planted_answers);
    assert!(
        found[0].1.iter().any(|h| h.starts_with("login password")),
        "the search finds a planted copy of the password in the answers: {found:?}"
    );
    tracing::info!("planted {login_pw}");
    let found = search(&answers);
    assert!(
        found.iter().any(|(name, hits)| name == "daemon logs"
            && hits.iter().any(|h| h.starts_with("login password"))),
        "the search finds a planted copy of the password in the log: {found:?}"
    );

    // Sentence: "an app with a plain string image pulls with no credentials". Placed last so a
    // refusal of the plain declaration cannot hide the observations above.
    let resp = fx
        .deploy_raw(&app_spec("plain", json!("fixtures/plain:1"), true))
        .await;
    assert!(
        resp.is_success(),
        "control: an app with a plain string image is accepted: {}",
        resp.summary()
    );
    wait_running(&fx.cluster, &[("plain", 1)]).await;
    let plain = fx.pulls_on(w, "fixtures/plain");
    assert!(!plain.is_empty(), "the plain app was pulled by the worker");
    for pull in &plain {
        assert_eq!(
            pull.auth, None,
            "control: a plain string image pulls with no credentials"
        );
        assert!(pull.accepted);
    }
    fx.finish().await;
}

// ─────────────────────────────── 6. the registries collection is gone ───────────────────────────────

/// VDEL-001: `GET`, `PUT` and `DELETE` on `/v3/registries` and `/v3/registries/x` answer 404.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn registries_collection_is_gone() {
    let fx = Fx::start(237, 0, Aws::new()).await;
    let read = scoped_credential_v3(&fx.cluster, 0, "read").await;
    fx.put_secret("some-secret", "value").await;
    fx.deploy(&app_spec("acme", json!("fixtures/plain:1"), false))
        .await;
    let deploy = credential_v3(
        &fx.cluster,
        0,
        json!({"scope": "deploy", "workloads": ["app/acme"]}),
    )
    .await;
    let callers: Vec<(&str, Option<String>)> = vec![
        ("admin key", Some(fx.admin_key.clone())),
        ("read key", Some(read)),
        ("deploy key", Some(deploy)),
        ("no key", None),
    ];
    for (who, key) in &callers {
        let api = fx.api.with_bearer(key.as_deref());
        let mut statuses = Vec::new();
        for path in ["/v3/registries", "/v3/registries/x"] {
            for method in ["GET", "PUT", "DELETE"] {
                let body = (method == "PUT").then(|| json!({"username": "u", "password": "p"}));
                let resp = fx.call_with(&api, method, path, body, &[]).await;
                statuses.push((method, path, resp.status));
                if *who == "admin key" {
                    assert_eq!(
                        resp.status,
                        404,
                        "{who}: {method} {path}: {}",
                        resp.summary()
                    );
                }
            }
        }
        println!("registries with the {who}: {statuses:?}");
    }
    // Controls: the neighbouring collections still answer.
    assert_eq!(fx.call("GET", "/v3/secrets", None).await.status, 200);
    assert_eq!(fx.call("GET", "/v3/apps", None).await.status, 200);
    fx.finish().await;
}
