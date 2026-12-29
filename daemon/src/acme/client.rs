//! The authority's protocol (ACME, RFC 8555, and ARI, RFC 9773): signed requests over HTTPS, one
//! account, and what each answer means. It keeps no state of an order; [`super::order`] does.
//!
//! A request that got no answer is sent again a few times: at the authority every request here
//! can be repeated, and a second `newOrder` gives the first one's order back or one that is never
//! used. No key, nonce or signature reaches a log line or an error.

use super::certificate::CertificateId;
use crate::api::http::ClientTls;
use crate::types::{Millis, now_ms};
use aws_lc_rs::rand::SystemRandom;
use aws_lc_rs::signature::{ECDSA_P256_SHA256_FIXED_SIGNING, EcdsaKeyPair, KeyPair};
use base64::Engine;
use base64::engine::general_purpose::URL_SAFE_NO_PAD as B64;
use bytes::Bytes;
use http_body_util::{BodyExt, Full, Limited};
use hyper::client::conn::http1::SendRequest;
use hyper::{HeaderMap, Method, Request};
use serde_json::{Value, json};
use std::net::SocketAddr;
use std::sync::{Arc, Mutex};
use std::time::Duration;
use tokio::time::Instant;

const CONNECT_TIMEOUT: Duration = Duration::from_secs(10);
const REQUEST_TIMEOUT: Duration = Duration::from_secs(30);
/// Between the tries of a request that got no answer.
const AGAIN: [Duration; 2] = [Duration::from_secs(1), Duration::from_secs(3)];
const MAX_ANSWER: usize = 1 << 20;
/// A nonce that the authority no longer knows is told apart, and a fresh one tried.
const NONCE_TRIES: usize = 5;
/// Idle connections and nonces kept for the next request.
const KEPT: usize = 16;
/// An idle connection is not used again after this long: the authority may be closing it.
const IDLE: Duration = Duration::from_secs(20);
/// Requests a second for the whole cluster. The authority allows 20 new nonces a second.
const PACE: Duration = Duration::from_millis(40);
/// The longest `Retry-After` of an authority that is busy for everybody.
const BUSY: Duration = Duration::from_secs(3600);
const DETAIL_CHARS: usize = 300;
const LINK_CHARS: usize = 1000;

/// Why a request brought nothing.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Fault {
    /// No answer, or one that says the authority is out of order.
    Unreachable(String),
    Problem(Problem),
    /// An answer that is not one of this protocol.
    Malformed(String),
}

/// A refusal, as the authority words it.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Problem {
    pub status: u16,
    /// `rateLimited`, `caa`, `dns`, ...
    pub kind: String,
    pub detail: String,
    pub retry_at: Option<Millis>,
    /// A page the authority asks to open.
    pub link: Option<String>,
}

type Result<T> = std::result::Result<T, Fault>;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum OrderState {
    Pending,
    Ready,
    Processing,
    Valid,
    Invalid,
}

#[derive(Clone, Debug)]
pub struct Order {
    pub url: String,
    pub state: OrderState,
    authorization: String,
    finalize: String,
    certificate: Option<String>,
    pub problem: Option<Problem>,
    /// How long the authority wants to be left alone before it is asked again.
    pub wait: Option<Duration>,
}

/// The check of a domain that an order needs.
#[derive(Clone, Debug)]
pub enum Check {
    /// The authority still knows from an earlier one.
    Passed,
    Open {
        url: String,
        token: String,
    },
    /// It is over.
    Failed(Problem),
}

/// The authority's word on when to renew.
#[derive(Clone, Copy, Debug)]
pub struct Suggested {
    pub window: (Millis, Millis),
    /// When to ask again.
    pub again: Duration,
}

/// The key of the cluster's account. No `Debug`.
pub struct AccountKey {
    pair: EcdsaKeyPair,
    jwk: Value,
    /// The second half of every answer to a check (RFC 8555, 8.1).
    pub fingerprint: String,
}

impl AccountKey {
    /// A new key, as PKCS#8.
    pub fn generate() -> crate::Result<Vec<u8>> {
        let failed = |_| crate::Error::internal("cannot make an account key");
        let pair = EcdsaKeyPair::generate(&ECDSA_P256_SHA256_FIXED_SIGNING).map_err(failed)?;
        Ok(pair.to_pkcs8v1().map_err(failed)?.as_ref().to_vec())
    }

    pub fn open(pkcs8: &[u8]) -> crate::Result<AccountKey> {
        let pair = EcdsaKeyPair::from_pkcs8(&ECDSA_P256_SHA256_FIXED_SIGNING, pkcs8)
            .map_err(|_| crate::Error::internal("the stored account key is malformed"))?;
        // An uncompressed point: 4, then both coordinates.
        let point = pair.public_key().as_ref();
        let (Some(x), Some(y)) = (point.get(1..33), point.get(33..65)) else {
            return Err(crate::Error::internal(
                "the stored account key is malformed",
            ));
        };
        let (x, y) = (B64.encode(x), B64.encode(y));
        // The members of the thumbprint in the order RFC 7638 gives them.
        let thumbprint = format!(r#"{{"crv":"P-256","kty":"EC","x":"{x}","y":"{y}"}}"#);
        let fingerprint = B64.encode(crate::certificates::parse::fingerprint(
            thumbprint.as_bytes(),
        ));
        Ok(AccountKey {
            pair,
            jwk: json!({"crv": "P-256", "kty": "EC", "x": x, "y": y}),
            fingerprint,
        })
    }
}

/// The longest wait that the authority is believed to want.
const LONGEST_WAIT: Duration = Duration::from_millis(super::schedule::LONGEST_LIMIT.unsigned_abs());

/// When the next request may go: shared by everything that asks the authority.
#[derive(Default)]
struct Pace(Mutex<Option<Instant>>);

impl Pace {
    async fn turn(&self) {
        let at = {
            let mut next = self.0.lock().unwrap_or_else(|e| e.into_inner());
            let now = Instant::now();
            let at = next.map_or(now, |next| next.max(now));
            *next = Some(at + PACE);
            at
        };
        tokio::time::sleep_until(at).await;
    }

    /// The authority asked everybody to wait.
    fn stop(&self, time: Duration) {
        let mut next = self.0.lock().unwrap_or_else(|e| e.into_inner());
        let until = Instant::now() + time.min(BUSY);
        if next.is_none_or(|next| next < until) {
            *next = Some(until);
        }
    }
}

struct Directory {
    nonce: String,
    account: String,
    order: String,
    renewal: Option<String>,
    caa: Vec<String>,
}

struct Kept {
    host: String,
    sender: SendRequest<Full<Bytes>>,
    since: Instant,
}

pub struct Authority {
    /// The address of its directory, as configured.
    pub address: String,
    profile: String,
    tls: Arc<rustls::ClientConfig>,
    key: AccountKey,
    directory: Directory,
    account: Mutex<Option<String>>,
    nonces: Mutex<Vec<String>>,
    connections: Mutex<Vec<Kept>>,
    pace: Pace,
}

struct Answer {
    status: u16,
    headers: HeaderMap,
    body: Bytes,
}

impl Answer {
    fn header(&self, name: &str) -> Option<&str> {
        self.headers.get(name)?.to_str().ok()
    }

    /// `Retry-After`, in seconds or as a date, but not without an end.
    fn wait(&self) -> Option<Duration> {
        let text = self.header("retry-after")?.trim();
        let wait = match text.parse::<u64>() {
            Ok(seconds) => Duration::from_secs(seconds),
            Err(_) => {
                let at = chrono::DateTime::parse_from_rfc2822(text).ok()?;
                let left = at.timestamp_millis() - now_ms();
                Duration::from_millis(u64::try_from(left).unwrap_or(0))
            }
        };
        Some(wait.min(LONGEST_WAIT))
    }

    fn json(&self) -> Result<Value> {
        serde_json::from_slice(&self.body)
            .map_err(|_| Fault::Malformed(format!("its answer ({}) is not JSON", self.status)))
    }

    fn problem(&self) -> Problem {
        let mut problem = self
            .json()
            .map(|v| Problem::of(&v))
            .unwrap_or_else(|_| Problem::default());
        problem.status = self.status;
        if problem.detail.is_empty() {
            problem.detail = format!("it answered {}", self.status);
        }
        problem.retry_at = self
            .wait()
            .map(|wait| now_ms() + Millis::try_from(wait.as_millis()).unwrap_or(Millis::MAX / 2));
        problem
    }
}

impl Problem {
    fn of(v: &Value) -> Problem {
        // One that is made of others says nothing itself; a domain has only one.
        let v = v
            .get("subproblems")
            .and_then(|s| s.get(0))
            .filter(|_| v.get("detail").is_none())
            .unwrap_or(v);
        let text = |key: &str| v.get(key).and_then(Value::as_str).unwrap_or_default();
        let detail = text("detail");
        Problem {
            status: 0,
            kind: clean(
                text("type")
                    .rsplit_once(':')
                    .map_or(text("type"), |(_, kind)| kind),
                64,
            ),
            detail: clean(detail, DETAIL_CHARS),
            retry_at: None,
            link: detail
                .split_whitespace()
                .find(|word| word.starts_with("https://"))
                .map(|link| clean(link, LINK_CHARS)),
        }
    }

    pub fn is(&self, kind: &str) -> bool {
        self.kind == kind
    }
}

/// Text from outside as a person may be shown it.
pub fn clean(text: &str, chars: usize) -> String {
    text.chars()
        .map(|c| if c.is_control() { ' ' } else { c })
        .take(chars)
        .collect()
}

/// The host and port of an `https` address.
fn host_of(url: &str) -> Result<(String, u16)> {
    let uri: hyper::Uri = url
        .parse()
        .map_err(|_| Fault::Malformed("it gave an address that is none".into()))?;
    if uri.scheme_str() != Some("https") {
        return Err(Fault::Malformed(
            "it gave an address that is not https".into(),
        ));
    }
    let host = uri
        .host()
        .ok_or_else(|| Fault::Malformed("it gave an address without a host".into()))?;
    let host = host.trim_start_matches('[').trim_end_matches(']');
    Ok((host.to_string(), uri.port_u16().unwrap_or(443)))
}

impl Authority {
    /// Reads the directory at `address`. `profile` may be empty.
    pub async fn open(
        address: &str,
        profile: &str,
        roots: &[std::path::PathBuf],
        key: AccountKey,
        account: Option<String>,
    ) -> Result<Authority> {
        let tls = crate::webhooks::cluster_tls(roots).map_err(|e| Fault::Unreachable(e.message))?;
        let mut authority = Authority {
            address: address.to_string(),
            profile: profile.to_string(),
            tls,
            key,
            directory: Directory {
                nonce: String::new(),
                account: String::new(),
                order: String::new(),
                renewal: None,
                caa: Vec::new(),
            },
            account: Mutex::new(account),
            nonces: Mutex::default(),
            connections: Mutex::default(),
            pace: Pace::default(),
        };
        let answer = authority.exchange(Method::GET, address, None).await?;
        if answer.status != 200 {
            return Err(Fault::Unreachable(format!(
                "its directory answered {}",
                answer.status
            )));
        }
        let v = answer.json()?;
        let url = |key: &str| v.get(key).and_then(Value::as_str).map(str::to_string);
        let (Some(nonce), Some(account), Some(order)) =
            (url("newNonce"), url("newAccount"), url("newOrder"))
        else {
            return Err(Fault::Malformed(
                "its directory lacks an address this protocol needs".into(),
            ));
        };
        authority.directory = Directory {
            nonce,
            account,
            order,
            renewal: url("renewalInfo"),
            caa: v
                .pointer("/meta/caaIdentities")
                .and_then(Value::as_array)
                .into_iter()
                .flatten()
                .filter_map(Value::as_str)
                .map(|name| clean(name, 100))
                .collect(),
        };
        Ok(authority)
    }

    pub fn fingerprint(&self) -> &str {
        &self.key.fingerprint
    }

    /// The name a CAA record has to allow.
    pub fn caa_name(&self) -> Option<&str> {
        self.directory.caa.first().map(String::as_str)
    }

    /// The account's address: made at the first call, and found again by the key after that.
    pub async fn register(&self) -> Result<String> {
        let answer = self
            .signed_once(
                &self.directory.account,
                &json!({"termsOfServiceAgreed": true}).to_string(),
                None,
            )
            .await?;
        if !matches!(answer.status, 200 | 201) {
            return Err(Fault::Problem(answer.problem()));
        }
        let url = answer
            .header("location")
            .ok_or_else(|| Fault::Malformed("it gave the account no address".into()))?
            .to_string();
        host_of(&url)?;
        *lock(&self.account) = Some(url.clone());
        Ok(url)
    }

    pub fn account(&self) -> Option<String> {
        lock(&self.account).clone()
    }

    pub async fn order(&self, domain: &str, replaces: Option<&str>) -> Result<Order> {
        let mut body = json!({"identifiers": [{"type": "dns", "value": domain}]});
        if !self.profile.is_empty() {
            body["profile"] = json!(self.profile);
        }
        if let Some(replaces) = replaces {
            body["replaces"] = json!(replaces);
        }
        let answer = self
            .signed(&self.directory.order, &body.to_string())
            .await?;
        if !matches!(answer.status, 200 | 201) {
            return Err(Fault::Problem(answer.problem()));
        }
        let url = answer
            .header("location")
            .ok_or_else(|| Fault::Malformed("it gave the order no address".into()))?
            .to_string();
        Self::order_of(url, &answer)
    }

    pub async fn read(&self, url: &str) -> Result<Order> {
        let answer = self.get(url).await?;
        Self::order_of(url.to_string(), &answer)
    }

    fn order_of(url: String, answer: &Answer) -> Result<Order> {
        let v = answer.json()?;
        let text = |pointer: &str| {
            v.pointer(pointer)
                .and_then(Value::as_str)
                .map(str::to_string)
        };
        let state = match text("/status").as_deref() {
            Some("pending") => OrderState::Pending,
            Some("ready") => OrderState::Ready,
            Some("processing") => OrderState::Processing,
            Some("valid") => OrderState::Valid,
            Some("invalid") => OrderState::Invalid,
            _ => {
                return Err(Fault::Malformed(
                    "it gave an order without a known status".into(),
                ));
            }
        };
        let (Some(authorization), Some(finalize)) = (text("/authorizations/0"), text("/finalize"))
        else {
            return Err(Fault::Malformed("it gave an incomplete order".into()));
        };
        for url in [&url, &authorization, &finalize] {
            host_of(url)?;
        }
        Ok(Order {
            url,
            state,
            authorization,
            finalize,
            certificate: text("/certificate"),
            problem: v.get("error").map(Problem::of),
            wait: answer.wait(),
        })
    }

    /// The order's web check on port 80 or 443.
    pub async fn check(&self, order: &Order, port: u16) -> Result<Check> {
        self.check_for(order, port, "").await
    }

    /// An ACME wildcard authorization names the suffix without the leading '*.'.
    pub(crate) async fn check_for(&self, order: &Order, port: u16, domain: &str) -> Result<Check> {
        let v = self.get(&order.authorization).await?.json()?;
        if port == 53
            && (v["wildcard"] != true
                || v["identifier"]["type"] != "dns"
                || !domain.strip_prefix("*.").is_some_and(|suffix| {
                    v["identifier"]["value"]
                        .as_str()
                        .is_some_and(|name| name.eq_ignore_ascii_case(suffix))
                }))
        {
            return Err(Fault::Malformed("wrong wildcard authorization".into()));
        }
        let status = |v: &Value| {
            v.get("status")
                .and_then(Value::as_str)
                .unwrap_or_default()
                .to_string()
        };
        if status(&v) == "valid" {
            return Ok(Check::Passed);
        }
        let challenges = v.get("challenges").and_then(Value::as_array);
        // The one that failed is told, whichever was asked for: the others are gone.
        if let Some(problem) = challenges
            .into_iter()
            .flatten()
            .find(|c| status(c) == "invalid")
            .and_then(|c| c.get("error"))
        {
            return Ok(Check::Failed(Problem::of(problem)));
        }
        if status(&v) != "pending" {
            return Ok(Check::Failed(Problem {
                detail: format!("the check of the domain is {}", clean(&status(&v), 40)),
                ..Problem::default()
            }));
        }
        let kind = match port {
            53 => "dns-01",
            443 => "tls-alpn-01",
            _ => "http-01",
        };
        let challenge = challenges
            .into_iter()
            .flatten()
            .find(|c| c.get("type").and_then(Value::as_str) == Some(kind))
            .ok_or_else(|| {
                Fault::Problem(Problem {
                    detail: format!("it offers no check on port {port}"),
                    ..Problem::default()
                })
            })?;
        let text = |key: &str| challenge.get(key).and_then(Value::as_str);
        let (Some(url), Some(token)) = (text("url"), text("token")) else {
            return Err(Fault::Malformed("it gave an incomplete check".into()));
        };
        host_of(url)?;
        // It becomes part of an address and of an answer to visitors.
        let plain = !token.is_empty()
            && token.len() <= 128
            && token
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_');
        if !plain {
            return Err(Fault::Malformed("it gave a token that is none".into()));
        }
        Ok(Check::Open {
            url: url.to_string(),
            token: token.to_string(),
        })
    }

    /// Asks the authority to make the check now.
    pub async fn ask(&self, url: &str) -> Result<()> {
        let answer = self.signed(url, "{}").await?;
        match answer.status {
            200 | 202 => Ok(()),
            // Asked for before, by this leader or the last one: the order says how it went.
            400 if answer.problem().is("malformed") => Ok(()),
            _ => Err(Fault::Problem(answer.problem())),
        }
    }

    pub async fn finalize(&self, order: &Order, csr: &[u8]) -> Result<()> {
        let body = json!({"csr": B64.encode(csr)}).to_string();
        let answer = self.signed(&order.finalize, &body).await?;
        match answer.status {
            200 | 202 => Ok(()),
            // The request of a leader that is gone may have arrived: the order says so.
            403 if answer.problem().is("orderNotReady") => Ok(()),
            _ => Err(Fault::Problem(answer.problem())),
        }
    }

    /// The chain of a finished order, PEM.
    pub async fn download(&self, order: &Order) -> Result<String> {
        let url = order
            .certificate
            .as_deref()
            .ok_or_else(|| Fault::Malformed("its finished order has no certificate".into()))?;
        let answer = self.get(url).await?;
        String::from_utf8(answer.body.to_vec())
            .map_err(|_| Fault::Malformed("it gave a certificate that is no text".into()))
    }

    /// When `certificate` should be renewed. `None`: it doesn't say.
    pub async fn renewal(&self, certificate: &CertificateId) -> Result<Option<Suggested>> {
        let Some(base) = &self.directory.renewal else {
            return Ok(None);
        };
        let url = format!("{}/{}", base.trim_end_matches('/'), certificate.0);
        self.pace.turn().await;
        let answer = self.exchange(Method::GET, &url, None).await?;
        if answer.status != 200 {
            return Err(Fault::Problem(answer.problem()));
        }
        let v = answer.json()?;
        let time = |pointer: &str| {
            v.pointer(pointer)
                .and_then(Value::as_str)
                .and_then(|t| chrono::DateTime::parse_from_rfc3339(t).ok())
                .map(|t| t.timestamp_millis())
        };
        let window = time("/suggestedWindow/start").zip(time("/suggestedWindow/end"));
        let Some(window) = window.filter(|(start, end)| start < end) else {
            return Err(Fault::Malformed("it suggests no time to renew".into()));
        };
        Ok(Some(Suggested {
            window,
            again: answer.wait().unwrap_or(Duration::from_secs(6 * 3600)),
        }))
    }

    // ───────────────────────────── signed requests ─────────────────────────────

    /// A `POST` without a body, which is how this protocol reads.
    async fn get(&self, url: &str) -> Result<Answer> {
        let answer = self.signed(url, "").await?;
        if answer.status != 200 {
            return Err(Fault::Problem(answer.problem()));
        }
        Ok(answer)
    }

    /// `payload` signed by the account, which is registered first when it isn't yet.
    async fn signed(&self, url: &str, payload: &str) -> Result<Answer> {
        let account = match self.account() {
            Some(account) => account,
            None => self.register().await?,
        };
        let answer = self.signed_once(url, payload, Some(&account)).await?;
        // Another authority at the same address, or one that lost its memory: the same key makes
        // the account again.
        if matches!(answer.status, 400 | 401 | 403) && answer.problem().is("accountDoesNotExist") {
            let account = self.register().await?;
            return self.signed_once(url, payload, Some(&account)).await;
        }
        Ok(answer)
    }

    async fn signed_once(&self, url: &str, payload: &str, account: Option<&str>) -> Result<Answer> {
        let mut tried = 0;
        loop {
            let nonce = self.nonce().await?;
            let mut head = json!({"alg": "ES256", "nonce": nonce, "url": url});
            match account {
                Some(account) => head["kid"] = json!(account),
                None => head["jwk"] = self.key.jwk.clone(),
            }
            let protected = B64.encode(head.to_string());
            let payload = B64.encode(payload);
            let signature = self
                .key
                .pair
                .sign(
                    &SystemRandom::new(),
                    format!("{protected}.{payload}").as_bytes(),
                )
                .map_err(|_| Fault::Malformed("cannot sign a request".into()))?;
            let body = json!({
                "protected": protected,
                "payload": payload,
                "signature": B64.encode(signature.as_ref()),
            });
            self.pace.turn().await;
            let answer = self
                .exchange(Method::POST, url, Some(Bytes::from(body.to_string())))
                .await?;
            tried += 1;
            if answer.status == 400 && answer.problem().is("badNonce") && tried < NONCE_TRIES {
                continue;
            }
            // Busy for everybody, unlike a `429`, which is about one domain or limit.
            if answer.status == 503 {
                self.pace
                    .stop(answer.wait().unwrap_or(Duration::from_secs(10)));
            }
            if answer.status >= 500 && !answer.problem().is("rateLimited") {
                return Err(Fault::Problem(answer.problem()));
            }
            return Ok(answer);
        }
    }

    async fn nonce(&self) -> Result<String> {
        if let Some(nonce) = lock(&self.nonces).pop() {
            return Ok(nonce);
        }
        self.pace.turn().await;
        let answer = self
            .exchange(Method::HEAD, &self.directory.nonce, None)
            .await?;
        // `exchange` kept it.
        match lock(&self.nonces).pop() {
            Some(nonce) => Ok(nonce),
            None if answer.status == 503 => Err(Fault::Unreachable("it is busy".into())),
            None => Err(Fault::Malformed("it gave no nonce".into())),
        }
    }

    // ───────────────────────────── connections ─────────────────────────────

    /// One request, sent again when no answer came.
    async fn exchange(&self, method: Method, url: &str, body: Option<Bytes>) -> Result<Answer> {
        let mut pauses = AGAIN.iter();
        loop {
            let tried = tokio::time::timeout(
                REQUEST_TIMEOUT,
                self.exchange_once(&method, url, body.as_ref()),
            )
            .await
            .unwrap_or_else(|_| Err(Fault::Unreachable("it didn't answer in time".into())));
            match (tried, pauses.next()) {
                (Err(Fault::Unreachable(_)), Some(pause)) => tokio::time::sleep(*pause).await,
                (tried, _) => return tried,
            }
        }
    }

    async fn exchange_once(
        &self,
        method: &Method,
        url: &str,
        body: Option<&Bytes>,
    ) -> Result<Answer> {
        let (name, port) = host_of(url)?;
        let host = match port {
            443 => name.clone(),
            port => format!("{name}:{port}"),
        };
        let uri: hyper::Uri = url
            .parse()
            .map_err(|_| Fault::Malformed("it gave an address that is none".into()))?;
        let path = uri.path_and_query().map_or("/", |p| p.as_str());
        let mut request = Request::builder()
            .method(method.clone())
            .uri(path)
            .header(hyper::header::HOST, &host)
            .header(
                hyper::header::USER_AGENT,
                concat!("nabedra-container-apps/", env!("CARGO_PKG_VERSION")),
            );
        if body.is_some() {
            request = request.header(hyper::header::CONTENT_TYPE, "application/jose+json");
        }
        let mut request = request
            .body(Full::new(body.cloned().unwrap_or_default()))
            .map_err(|_| Fault::Malformed("it gave an address that is none".into()))?;
        let lost = |e: String| Fault::Unreachable(clean(&e, DETAIL_CHARS));
        loop {
            let (mut sender, reused) = match self.idle(&host) {
                Some(sender) => (sender, true),
                None => (self.connect(&name, port).await?, false),
            };
            let response = match sender.try_send_request(request).await {
                Ok(response) => response,
                Err(mut e) => match e.take_message() {
                    // Closed while it was idle: nothing was sent.
                    Some(unsent) if reused => {
                        request = unsent;
                        continue;
                    }
                    _ => return Err(lost(format!("the connection ended ({})", e.error()))),
                },
            };
            let (parts, body) = response.into_parts();
            let body = Limited::new(body, MAX_ANSWER)
                .collect()
                .await
                .map_err(|e| lost(format!("its answer could not be read ({e})")))?
                .to_bytes();
            if sender.is_ready() {
                let mut kept = lock(&self.connections);
                if kept.len() < KEPT {
                    kept.push(Kept {
                        host,
                        sender,
                        since: Instant::now(),
                    });
                }
            }
            let answer = Answer {
                status: parts.status.as_u16(),
                headers: parts.headers,
                body,
            };
            if let Some(nonce) = answer.header("replay-nonce") {
                let mut nonces = lock(&self.nonces);
                if nonces.len() >= KEPT {
                    nonces.remove(0);
                }
                nonces.push(nonce.to_string());
            }
            return Ok(answer);
        }
    }

    fn idle(&self, host: &str) -> Option<SendRequest<Full<Bytes>>> {
        let mut kept = lock(&self.connections);
        kept.retain(|k| k.since.elapsed() < IDLE && k.sender.is_ready());
        let at = kept.iter().rposition(|k| k.host == host)?;
        Some(kept.remove(at).sender)
    }

    /// A connection to the first address of `name` that answers.
    async fn connect(&self, name: &str, port: u16) -> Result<SendRequest<Full<Bytes>>> {
        let server = rustls::pki_types::ServerName::try_from(name.to_string())
            .map_err(|_| Fault::Malformed("it gave an address without a host".into()))?;
        let addresses: Vec<SocketAddr> =
            tokio::time::timeout(CONNECT_TIMEOUT, tokio::net::lookup_host((name, port)))
                .await
                .map_err(|_| Fault::Unreachable(format!("looking up {name} took too long")))?
                .map_err(|e| Fault::Unreachable(format!("looking up {name}: {e}")))?
                .collect();
        let mut last = Fault::Unreachable(format!("{name} has no address"));
        for addr in addresses {
            let connected = tokio::time::timeout(
                CONNECT_TIMEOUT,
                connect_to(addr, (self.tls.clone(), server.clone())),
            )
            .await
            .unwrap_or_else(|_| Err(format!("{addr} doesn't answer")));
            match connected {
                Ok(sender) => return Ok(sender),
                Err(e) => last = Fault::Unreachable(clean(&e, DETAIL_CHARS)),
            }
        }
        Err(last)
    }
}

async fn connect_to(
    addr: SocketAddr,
    (tls, server): ClientTls,
) -> std::result::Result<SendRequest<Full<Bytes>>, String> {
    let tcp = tokio::net::TcpStream::connect(addr)
        .await
        .map_err(|e| format!("connect to {addr}: {e}"))?;
    let _ = tcp.set_nodelay(true);
    let stream = tokio_rustls::TlsConnector::from(tls)
        .connect(server, tcp)
        .await
        .map_err(|e| format!("tls to {addr}: {}", crate::api::http::tls_failure(&e)))?;
    let (sender, connection) =
        hyper::client::conn::http1::handshake(hyper_util::rt::TokioIo::new(stream))
            .await
            .map_err(|e| format!("connect to {addr}: {e}"))?;
    tokio::spawn(async move {
        let _ = connection.await;
    });
    Ok(sender)
}

fn lock<T>(mutex: &Mutex<T>) -> std::sync::MutexGuard<'_, T> {
    mutex.lock().unwrap_or_else(|e| e.into_inner())
}
