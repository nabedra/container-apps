//! Amazon ECR pull logins: one `GetAuthorizationToken` call signed with AWS Signature
//! Version 4, and a cache that reuses a token until 30 minutes before it expires.
//!
//! The call is `POST https://api.ecr.{region}.amazonaws.com/` with
//! `X-Amz-Target: AmazonEC2ContainerRegistry_V20150921.GetAuthorizationToken`,
//! `Content-Type: application/x-amz-json-1.1` and the body `{}`. The answer's
//! `authorizationData[0].authorizationToken` is base64 of `AWS:<password>`.
//! `NodeConfig.ecr_endpoint` replaces the URL (a fake service in tests).
//!
//! Keys come either from secrets (`with_keys`) or from the instance role over IMDSv2
//! (`with_role`). No error, log line or `Debug` output carries a secret key, a session
//! token or an ECR password.

use crate::types::RegistryAuth;
use crate::{Error, Result};
use aws_lc_rs::{digest, hmac};
use bytes::Bytes;
use http_body_util::Full;
use std::collections::HashMap;
use std::fmt;
use std::sync::Mutex;
use std::time::Duration;

/// A token is reused until this long before it expires.
const REFRESH_BEFORE_MS: i64 = 30 * 60 * 1_000;
/// Lifetime assumed when an answer carries no readable `expiresAt`.
const FALLBACK_LIFETIME_MS: i64 = 60 * 60 * 1_000;
const CALL_TIMEOUT: Duration = Duration::from_secs(10);
const TARGET: &str = "AmazonEC2ContainerRegistry_V20150921.GetAuthorizationToken";
const CONTENT_TYPE: &str = "application/x-amz-json-1.1";
const SERVICE: &str = "ecr";

/// `<account>.dkr.ecr.<region>.amazonaws.com` -> `(account, region)`.
pub fn parse_host(host: &str) -> Option<(&str, &str)> {
    let parts: Vec<&str> = host.split('.').collect();
    let [account, "dkr", "ecr", region, "amazonaws", "com"] = parts[..] else {
        return None;
    };
    let account_ok = account.len() == 12 && account.bytes().all(|b| b.is_ascii_digit());
    let region_ok = !region.is_empty()
        && region.len() <= 32
        && region
            .bytes()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-');
    (account_ok && region_ok).then_some((account, region))
}

/// AWS access keys: a long-lived pair from secrets, or a role's temporary keys.
#[derive(Clone, PartialEq, Eq)]
pub struct AwsKeys {
    pub id: String,
    pub secret: String,
    /// The session token of temporary keys.
    pub token: Option<String>,
}

impl fmt::Debug for AwsKeys {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "AwsKeys {{ id: {:?}, .. }}", self.id)
    }
}

struct Cached {
    auth: RegistryAuth,
    expires_at_ms: i64,
}

/// `(who, host, region)`: `who` is the key ID plus a digest of the secret key, so a
/// rotated secret key gets a new token, or `role` for the instance role.
type CacheKey = (String, String, String);

/// ECR tokens per registry host and identity.
pub struct EcrTokens {
    endpoint: Option<String>,
    metadata_url: Option<String>,
    cache: Mutex<HashMap<CacheKey, Cached>>,
    // Per-controller, never shared across cluster contexts or written to disk.
    store_role: tokio::sync::Mutex<Option<(String, AwsKeys, i64)>>,
}

impl fmt::Debug for EcrTokens {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("EcrTokens")
            .field("endpoint", &self.endpoint)
            .field("metadata_url", &self.metadata_url)
            .finish_non_exhaustive()
    }
}

impl EcrTokens {
    /// `endpoint` replaces `https://api.ecr.{region}.amazonaws.com/`; `metadata_url`
    /// replaces `http://169.254.169.254` for the instance role.
    pub fn new(endpoint: Option<String>, metadata_url: Option<String>) -> Self {
        EcrTokens {
            endpoint,
            metadata_url,
            cache: Mutex::new(HashMap::new()),
            store_role: tokio::sync::Mutex::new(None),
        }
    }

    pub(crate) async fn store_role(&self) -> Result<(String, AwsKeys)> {
        let metadata = self.metadata_url.as_deref();
        #[cfg(feature = "integration-faults")]
        if std::env::var_os("NCA_TEST_S3_ENDPOINT").is_some() && metadata.is_none() {
            return Err(Error::invalid(
                "the test S3 endpoint requires a metadata fixture",
            ));
        }
        let mut cached = self.store_role.lock().await;
        let now = crate::types::now_ms();
        if let Some((region, keys, until)) = cached.as_ref()
            && now < *until
        {
            return Ok((region.clone(), keys.clone()));
        }
        let missing = || Error::unavailable("check the controller region and instance role");
        let instance = crate::machine::facts::aws_instance(metadata)
            .await
            .ok_or_else(missing)?;
        let region = instance.region.ok_or_else(missing)?;
        let role = instance.role.map_err(|_| missing())?;
        let until = role
            .expires_at
            .map_or(now + 60_000, |t| t.saturating_sub(180_000))
            .min(now + 300_000);
        *cached = Some((region.clone(), role.keys.clone(), until));
        Ok((region, role.keys))
    }

    /// A pull login for `host` signed with `keys`. `region` overrides the host's region.
    pub async fn with_keys(
        &self,
        host: &str,
        keys: &AwsKeys,
        region: Option<&str>,
    ) -> Result<RegistryAuth> {
        let region = call_region(host, region)?;
        let who = format!(
            "keys:{}:{}",
            keys.id,
            hex::encode(&digest::digest(&digest::SHA256, keys.secret.as_bytes()).as_ref()[..8])
        );
        let key = (who, host.to_string(), region.clone());
        if let Some(auth) = self.cached(&key) {
            return Ok(auth);
        }
        let (auth, expires_at_ms) = self.fetch(host, keys, &region).await?;
        self.store(key, &auth, expires_at_ms);
        Ok(auth)
    }

    /// A pull login for `host` signed with the instance role's keys (IMDSv2).
    pub async fn with_role(&self, host: &str, region: Option<&str>) -> Result<RegistryAuth> {
        let region = call_region(host, region)?;
        let key = ("role".to_string(), host.to_string(), region.clone());
        if let Some(auth) = self.cached(&key) {
            return Ok(auth);
        }
        let keys = crate::machine::facts::instance_role_keys(self.metadata_url.as_deref()).await?;
        let (auth, expires_at_ms) = self.fetch(host, &keys.keys, &region).await?;
        self.store(key, &auth, expires_at_ms);
        Ok(auth)
    }

    /// Drops every cached token for `host` (the registry refused one).
    pub fn forget(&self, host: &str) {
        if let Ok(mut c) = self.cache.lock() {
            c.retain(|(_, h, _), _| h != host);
        }
    }

    fn cached(&self, key: &CacheKey) -> Option<RegistryAuth> {
        let now = crate::types::now_ms();
        let c = self.cache.lock().ok()?;
        c.get(key)
            .filter(|t| now < t.expires_at_ms - REFRESH_BEFORE_MS)
            .map(|t| t.auth.clone())
    }

    fn store(&self, key: CacheKey, auth: &RegistryAuth, expires_at_ms: i64) {
        if let Ok(mut c) = self.cache.lock() {
            let now = crate::types::now_ms();
            c.retain(|_, t| t.expires_at_ms > now);
            c.insert(
                key,
                Cached {
                    auth: auth.clone(),
                    expires_at_ms,
                },
            );
        }
    }

    /// One signed `GetAuthorizationToken` call.
    async fn fetch(&self, host: &str, keys: &AwsKeys, region: &str) -> Result<(RegistryAuth, i64)> {
        let url = match &self.endpoint {
            Some(u) => u.clone(),
            None => format!("https://api.ecr.{region}.amazonaws.com/"),
        };
        let target = Endpoint::parse(&url)?;
        let now = chrono::Utc::now();
        let amz_date = now.format("%Y%m%dT%H%M%SZ").to_string();
        let body: &[u8] = b"{}";
        let authorization = authorization(keys, region, &target.authority, &amz_date, body);
        let mut req = hyper::Request::builder()
            .method(hyper::Method::POST)
            .uri(target.path.as_str())
            .header(hyper::header::HOST, target.authority.as_str())
            .header(hyper::header::CONTENT_TYPE, CONTENT_TYPE)
            .header("x-amz-date", amz_date.as_str())
            .header("x-amz-target", TARGET)
            .header(hyper::header::AUTHORIZATION, authorization);
        if let Some(t) = &keys.token {
            req = req.header("x-amz-security-token", t.as_str());
        }
        let req = req
            .body(Full::new(Bytes::from_static(b"{}")))
            .map_err(|_| Error::internal("ECR request could not be built"))?;
        let (addr, tls) = target.resolve().await?;
        let resp = crate::api::http::send(addr, tls, req, CALL_TIMEOUT)
            .await
            .map_err(|e| Error::unavailable(format!("ECR GetAuthorizationToken: {e}")))?;
        let (status, bytes) = crate::api::http::collect(resp, CALL_TIMEOUT).await?;
        if !status.is_success() {
            let kind = serde_json::from_slice::<serde_json::Value>(&bytes)
                .ok()
                .and_then(|v| v.get("__type").and_then(|t| t.as_str()).map(str::to_string))
                .map(|t| t.rsplit('#').next().unwrap_or("").to_string())
                .unwrap_or_default();
            let msg = format!(
                "ECR GetAuthorizationToken in {region} answered {}{}",
                status.as_u16(),
                if kind.is_empty() {
                    String::new()
                } else {
                    format!(" ({kind})")
                }
            );
            return Err(if status.is_client_error() {
                Error::forbidden(msg)
            } else {
                Error::unavailable(msg)
            });
        }
        let (password, expires_at_ms) = parse_answer(&bytes)?;
        Ok((
            RegistryAuth {
                server: host.to_string(),
                username: "AWS".to_string(),
                password,
            },
            expires_at_ms,
        ))
    }
}

/// The region of the call: the explicit one, else the host's.
fn call_region(host: &str, region: Option<&str>) -> Result<String> {
    match region {
        Some(r) => Ok(r.to_string()),
        None => parse_host(host).map(|(_, r)| r.to_string()).ok_or_else(|| {
            Error::invalid(format!(
                "{host:?} is not an Amazon ECR registry (<account>.dkr.ecr.<region>.amazonaws.com)"
            ))
        }),
    }
}

/// A parsed `http[s]://host[:port][/path]` endpoint.
pub(crate) struct Endpoint {
    pub(crate) tls: bool,
    host: String,
    port: u16,
    /// `host` or `host:port`, as sent in `Host` and signed.
    pub(crate) authority: String,
    pub(crate) path: String,
}

impl Endpoint {
    /// The address to connect to, and the TLS that verifies the host when the URL asks for it.
    pub(crate) async fn resolve(
        &self,
    ) -> Result<(std::net::SocketAddr, Option<crate::api::http::ClientTls>)> {
        let addr = tokio::net::lookup_host((self.host.as_str(), self.port))
            .await
            .map_err(|e| Error::unavailable(format!("resolve {}: {e}", self.host)))?
            .next()
            .ok_or_else(|| Error::unavailable(format!("resolve {}: no address", self.host)))?;
        if !self.tls {
            return Ok((addr, None));
        }
        let name = rustls::pki_types::ServerName::try_from(self.host.clone())
            .map_err(|e| Error::invalid(format!("endpoint host {:?}: {e}", self.host)))?;
        Ok((addr, Some((crate::api::client::native_tls()?, name))))
    }

    pub(crate) fn parse(url: &str) -> Result<Endpoint> {
        let bad = || {
            Error::invalid(format!(
                "ECR endpoint {url:?} is not http[s]://host[:port][/path]"
            ))
        };
        let (tls, rest) = match (url.strip_prefix("https://"), url.strip_prefix("http://")) {
            (Some(r), _) => (true, r),
            (None, Some(r)) => (false, r),
            _ => return Err(bad()),
        };
        let (authority, path) = match rest.find('/') {
            Some(i) => (&rest[..i], rest[i..].to_string()),
            None => (rest, "/".to_string()),
        };
        if authority.is_empty() || authority.contains('@') {
            return Err(bad());
        }
        let default_port = if tls { 443 } else { 80 };
        let (host, port) = match authority.strip_prefix('[') {
            Some(v6) => {
                let (h, after) = v6.split_once(']').ok_or_else(bad)?;
                let port = match after.strip_prefix(':') {
                    Some(p) => p.parse().map_err(|_| bad())?,
                    None => default_port,
                };
                (h.to_string(), port)
            }
            None => match authority.rsplit_once(':') {
                Some((h, p)) => (h.to_string(), p.parse().map_err(|_| bad())?),
                None => (authority.to_string(), default_port),
            },
        };
        Ok(Endpoint {
            tls,
            host,
            port,
            authority: authority.to_string(),
            path,
        })
    }
}

fn sha256_hex(bytes: &[u8]) -> String {
    hex::encode(digest::digest(&digest::SHA256, bytes).as_ref())
}

fn hmac_sha256(key: &[u8], msg: &[u8]) -> hmac::Tag {
    hmac::sign(&hmac::Key::new(hmac::HMAC_SHA256, key), msg)
}

/// The SigV4 `Authorization` header of a `POST /` with the headers this module sends.
fn authorization(keys: &AwsKeys, region: &str, host: &str, amz_date: &str, body: &[u8]) -> String {
    sign(
        keys,
        region,
        host,
        amz_date,
        body,
        SERVICE,
        vec![("content-type", CONTENT_TYPE), ("x-amz-target", TARGET)],
    )
}

fn sign<'a>(
    keys: &'a AwsKeys,
    region: &str,
    host: &'a str,
    amz_date: &'a str,
    body: &[u8],
    service: &str,
    mut headers: Vec<(&'a str, &'a str)>,
) -> String {
    let date = &amz_date[..8];
    headers.extend([("host", host), ("x-amz-date", amz_date)]);
    if let Some(t) = &keys.token {
        headers.push(("x-amz-security-token", t.as_str()));
    }
    headers.sort_by(|a, b| a.0.cmp(b.0));
    let canonical_headers: String = headers
        .iter()
        .map(|(k, v)| format!("{k}:{}\n", v.trim()))
        .collect();
    let signed_headers = headers
        .iter()
        .map(|(k, _)| *k)
        .collect::<Vec<_>>()
        .join(";");
    let canonical_request = format!(
        "POST\n/\n\n{canonical_headers}\n{signed_headers}\n{}",
        sha256_hex(body)
    );
    let scope = format!("{date}/{region}/{service}/aws4_request");
    let string_to_sign = format!(
        "AWS4-HMAC-SHA256\n{amz_date}\n{scope}\n{}",
        sha256_hex(canonical_request.as_bytes())
    );
    let signature = signature(keys, date, region, service, &string_to_sign);
    format!(
        "AWS4-HMAC-SHA256 Credential={}/{scope}, SignedHeaders={signed_headers}, Signature={signature}",
        keys.id
    )
}

fn signature(
    keys: &AwsKeys,
    date: &str,
    region: &str,
    service: &str,
    string_to_sign: &str,
) -> String {
    let k_date = hmac_sha256(format!("AWS4{}", keys.secret).as_bytes(), date.as_bytes());
    let k_region = hmac_sha256(k_date.as_ref(), region.as_bytes());
    let k_service = hmac_sha256(k_region.as_ref(), service.as_bytes());
    let k_signing = hmac_sha256(k_service.as_ref(), b"aws4_request");
    hex::encode(hmac_sha256(k_signing.as_ref(), string_to_sign.as_bytes()).as_ref())
}

fn query_value(value: &str) -> String {
    use std::fmt::Write;
    let mut encoded = String::new();
    for c in value.bytes() {
        if c.is_ascii_alphanumeric() || b"-_.~".contains(&c) {
            encoded.push(c as char);
        } else {
            let _ = write!(encoded, "%{c:02X}");
        }
    }
    encoded
}

/// Path-style S3 also supports bucket names containing dots over TLS.
/// Only controller-constructed, unreserved ASCII paths reach this function.
pub(crate) fn s3_url(keys: &AwsKeys, region: &str, path: &str, put: bool) -> Result<String> {
    let token = keys
        .token
        .as_deref()
        .filter(|s| !s.is_empty())
        .ok_or_else(|| Error::unavailable("missing controller role session"))?;
    if region.is_empty()
        || !region
            .bytes()
            .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == b'-')
    {
        return Err(Error::invalid("invalid AWS region"));
    }
    let domain = if region.starts_with("cn-") {
        "amazonaws.com.cn"
    } else {
        "amazonaws.com"
    };
    let endpoint = format!("https://s3.{region}.{domain}");
    #[cfg(feature = "integration-faults")]
    let endpoint = std::env::var("NCA_TEST_S3_ENDPOINT")
        .map(|s| s.trim_end_matches('/').to_owned())
        .unwrap_or(endpoint);
    let host = Endpoint::parse(&endpoint)?.authority;
    let stamp = chrono::Utc::now().format("%Y%m%dT%H%M%SZ").to_string();
    let date = &stamp[..8];
    let scope = format!("{date}/{region}/s3/aws4_request");
    let (method, headers, signed) = if put {
        (
            "PUT",
            format!("host:{host}\nif-none-match:*\n"),
            "host;if-none-match",
        )
    } else {
        ("GET", format!("host:{host}\n"), "host")
    };
    let query = format!(
        "X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Credential={}&X-Amz-Date={stamp}&X-Amz-Expires=120&X-Amz-Security-Token={}&X-Amz-SignedHeaders={}",
        query_value(&format!("{}/{scope}", keys.id)),
        query_value(token),
        query_value(signed)
    );
    let canonical = format!("{method}\n{path}\n{query}\n{headers}\n{signed}\nUNSIGNED-PAYLOAD");
    let message = format!(
        "AWS4-HMAC-SHA256\n{stamp}\n{scope}\n{}",
        sha256_hex(canonical.as_bytes())
    );
    let sig = signature(keys, date, region, "s3", &message);
    Ok(format!("{endpoint}{path}?{query}&X-Amz-Signature={sig}"))
}

/// Keep the signing credentials on the controller. Only the exact set of zones and
/// subnet ids that passed this lookup enters the log. EC2 Query returns XML.
pub(crate) async fn verify_subnets(
    metadata: Option<&str>,
    check: &crate::types::ZoneCheck,
) -> Result<()> {
    #[cfg(feature = "integration-faults")]
    if std::env::var_os("NCA_TEST_EC2_ENDPOINT").is_some() && metadata.is_none() {
        return Err(Error::invalid(
            "the test EC2 endpoint requires a metadata fixture",
        ));
    }
    let instance = crate::machine::facts::aws_instance(metadata)
        .await
        .ok_or_else(|| Error::unavailable("cannot read AWS controller metadata to verify zones"))?;
    let region = instance
        .region
        .ok_or_else(|| Error::unavailable("AWS region is missing"))?;
    let keys = instance.role?.keys;
    let endpoint = regional("ec2", &region)?;
    let mut found = std::collections::BTreeMap::new();
    let mut network = None;
    let bad = || {
        Error::invalid_at(
            "zones",
            "AWS subnets must be available in one VPC and match the requested zones",
        )
    };
    for subnets in check.subnets.chunks(100) {
        let mut query = String::from("Action=DescribeSubnets&Version=2016-11-15");
        for (i, id) in subnets.iter().enumerate() {
            query.push_str(&format!("&SubnetId.{}={id}", i + 1));
        }
        let date = chrono::Utc::now().format("%Y%m%dT%H%M%SZ").to_string();
        let mime = "application/x-www-form-urlencoded; charset=utf-8";
        let auth = sign(
            &keys,
            &region,
            &endpoint.authority,
            &date,
            query.as_bytes(),
            "ec2",
            vec![("content-type", mime)],
        );
        let mut req = hyper::Request::post("/")
            .header(hyper::header::HOST, &endpoint.authority)
            .header(hyper::header::CONTENT_TYPE, mime)
            .header("x-amz-date", date)
            .header(hyper::header::AUTHORIZATION, auth);
        if let Some(token) = &keys.token {
            req = req.header("x-amz-security-token", token);
        }
        let req = req
            .body(Full::new(Bytes::from(query)))
            .map_err(|_| Error::internal("cannot build DescribeSubnets request"))?;
        let (status, bytes) = tokio::time::timeout(CALL_TIMEOUT, async {
            let (addr, tls) = endpoint.resolve().await?;
            let resp = crate::api::http::send(addr, tls, req, CALL_TIMEOUT).await?;
            crate::api::http::collect(resp, CALL_TIMEOUT).await
        })
        .await
        .map_err(|_| Error::unavailable("DescribeSubnets timed out"))??;
        if !status.is_success() {
            return Err(Error::unavailable(format!(
                "EC2 DescribeSubnets in {region} answered {}",
                status.as_u16()
            )));
        }
        let xml = std::str::from_utf8(&bytes).map_err(|_| bad())?;
        let doc = roxmltree::Document::parse(xml).map_err(|_| bad())?;
        let set = doc
            .root_element()
            .children()
            .find(|n| n.has_tag_name("subnetSet"))
            .ok_or_else(bad)?;
        for item in set.children().filter(|n| n.has_tag_name("item")) {
            let field = |key: &str| {
                item.children()
                    .find(|n| n.has_tag_name(key))
                    .and_then(|n| n.text())
                    .filter(|s| !s.is_empty())
                    .ok_or_else(bad)
            };
            let id = field("subnetId")?;
            let vpc = field("vpcId")?;
            if field("state")? != "available"
                || network.get_or_insert_with(|| vpc.to_owned()) != vpc
                || !subnets.iter().any(|s| s == id)
                || found
                    .insert(id.to_owned(), field("availabilityZone")?.to_owned())
                    .is_some()
            {
                return Err(bad());
            }
        }
    }
    if found.len() != check.subnets.len()
        || !found
            .values()
            .collect::<std::collections::BTreeSet<_>>()
            .into_iter()
            .eq(check.zones.iter())
    {
        return Err(bad());
    }
    Ok(())
}

fn regional(service: &str, region: &str) -> Result<Endpoint> {
    if region.is_empty()
        || !region
            .bytes()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
    {
        return Err(Error::invalid("invalid AWS region"));
    }
    #[cfg(feature = "integration-faults")]
    if let Ok(url) = std::env::var("NCA_TEST_EC2_ENDPOINT") {
        return Endpoint::parse(&url);
    }
    let domain = if region.starts_with("cn-") {
        "amazonaws.com.cn"
    } else {
        "amazonaws.com"
    };
    Endpoint::parse(&format!("https://{service}.{region}.{domain}/"))
}

/// A TLS-authenticated response (including a refusal of an unsigned request)
/// demonstrates outbound connectivity without a credential or a billable action.
pub(crate) async fn egress(region: &str) -> Result<bool> {
    let endpoint = regional("ssm", region)?;
    let req = hyper::Request::get("/")
        .header(hyper::header::HOST, &endpoint.authority)
        .body(Full::new(Bytes::new()))
        .map_err(Error::internal)?;
    let (addr, tls) = endpoint.resolve().await?;
    let resp = crate::api::http::send(addr, tls, req, Duration::from_secs(2)).await?;
    Ok(!resp.status().is_server_error())
}

/// `authorizationData[0]` -> (password, expiry in ms). `expiresAt` is epoch seconds on the
/// wire; an RFC 3339 string is accepted too.
fn parse_answer(bytes: &[u8]) -> Result<(String, i64)> {
    let unreadable = || Error::unavailable("ECR GetAuthorizationToken gave an unreadable answer");
    let v: serde_json::Value = serde_json::from_slice(bytes).map_err(|_| unreadable())?;
    let data = v
        .get("authorizationData")
        .and_then(|d| d.as_array())
        .and_then(|d| d.first())
        .ok_or_else(unreadable)?;
    let token = data
        .get("authorizationToken")
        .and_then(|t| t.as_str())
        .ok_or_else(unreadable)?;
    use base64::Engine;
    let decoded = base64::engine::general_purpose::STANDARD
        .decode(token.trim())
        .map_err(|_| unreadable())?;
    let decoded = String::from_utf8(decoded).map_err(|_| unreadable())?;
    let password = decoded
        .strip_prefix("AWS:")
        .filter(|p| !p.is_empty())
        .ok_or_else(unreadable)?
        .to_string();
    let expires_at_ms = match data.get("expiresAt") {
        Some(serde_json::Value::Number(n)) => n.as_f64().map(|s| (s * 1_000.0) as i64),
        Some(serde_json::Value::String(s)) => chrono::DateTime::parse_from_rfc3339(s)
            .ok()
            .map(|t| t.timestamp_millis()),
        _ => None,
    }
    .unwrap_or_else(|| crate::types::now_ms() + FALLBACK_LIFETIME_MS);
    Ok((password, expires_at_ms))
}
