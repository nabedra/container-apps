//! The platform of a single image manifest, read from its registry.
//!
//! `GET /distribution/{image}/json` names the platforms of an image index and of a Docker
//! schema 2 manifest, and `null` for a single OCI image manifest: its platform is only in its
//! config blob. That manifest and that blob are read here, both checked against their digest.
//! The registry is asked as Docker asks it: `GET /v2/` for the scheme and the login it wants,
//! a token from the server it names, redirects followed for the blob. A mirror, an HTTP proxy
//! or a private CA configured in Docker alone is not used.
//!
//! What a registry sends is untrusted: each document is at most [`DOCUMENT_MAX`], a login goes
//! only to the registry and its token server, and a registry reached over TLS cannot send the
//! daemon, or a login, to plain HTTP.

use super::*;
use crate::api::http;
use crate::ecr::Endpoint;
use crate::scheduler::digest::image_host;
use crate::scheduler::pinned_digest;
use hyper::HeaderMap;
use hyper::header::{ACCEPT, AUTHORIZATION, HOST, LOCATION, WWW_AUTHENTICATE};

/// Upper bound of a whole lookup: what it can add to a deploy.
const LOOKUP_TIMEOUT: Duration = Duration::from_secs(5);
/// Upper bound of the first request to a registry over one scheme.
const PING_TIMEOUT: Duration = Duration::from_secs(2);
/// A lookup that failed after this long is not tried again at that registry for
/// [`SLOW_FOR`], so a deploy of many images waits for an unreachable registry once.
const SLOW_AFTER: Duration = Duration::from_secs(1);
const SLOW_FOR: Duration = Duration::from_secs(60);
/// The largest manifest, config or token answer read (Docker's own limit for a manifest).
const DOCUMENT_MAX: usize = 4 << 20;
const REDIRECTS_MAX: usize = 5;
const MANIFEST_TYPES: &str = "application/vnd.oci.image.manifest.v1+json, \
     application/vnd.docker.distribution.manifest.v2+json";

/// Registries whose last lookup failed slowly, and when.
#[derive(Default)]
pub(super) struct SlowRegistries(std::sync::Mutex<BTreeMap<String, Instant>>);

impl SlowRegistries {
    fn contains(&self, host: &str) -> bool {
        self.0
            .lock()
            .is_ok_and(|slow| slow.get(host).is_some_and(|at| at.elapsed() < SLOW_FOR))
    }

    fn insert(&self, host: &str) {
        if let Ok(mut slow) = self.0.lock() {
            slow.retain(|_, at| at.elapsed() < SLOW_FOR);
            slow.insert(host.to_string(), Instant::now());
        }
    }
}

impl Docker {
    /// The architecture of the Linux image whose manifest is `digest` in `image`'s
    /// repository, `None` when its registry does not say within [`LOOKUP_TIMEOUT`].
    pub(super) async fn registry_architecture(
        &self,
        image: &str,
        digest: &ImageDigest,
        auth: Option<&RegistryAuth>,
    ) -> Option<String> {
        let host = image_host(image);
        if self.slow_registries.contains(host) {
            return None;
        }
        let started = Instant::now();
        let found = tokio::time::timeout(LOOKUP_TIMEOUT, self.lookup(image, digest, auth))
            .await
            .unwrap_or_else(|_| Err(Error::unavailable("timed out")));
        found
            .inspect_err(|e| {
                if started.elapsed() >= SLOW_AFTER {
                    self.slow_registries.insert(host);
                }
                tracing::debug!("platform of {image} not read from its registry: {e}");
            })
            .ok()
    }

    async fn lookup(
        &self,
        image: &str,
        digest: &ImageDigest,
        auth: Option<&RegistryAuth>,
    ) -> Result<String> {
        let repo = repository(image);
        let (host, name) = match image_host(image) {
            "docker.io" | "index.docker.io" => {
                let name = repo.strip_prefix("index.").unwrap_or(&repo);
                let name = name.strip_prefix("docker.io/").unwrap_or(&repo);
                let library = if name.contains('/') { "" } else { "library/" };
                ("registry-1.docker.io", format!("{library}{name}"))
            }
            host => (host, repo[host.len() + 1..].to_string()),
        };
        // Verified TLS first; plain HTTP only where Docker itself would use it.
        let https = format!("https://{host}/v2/");
        let (base, ping) = match ping(&https).await {
            Ok(answer) => (https, answer),
            Err(e) if !self.insecure_registry(host).await? => return Err(e),
            Err(_) => {
                let http = format!("http://{host}/v2/");
                let answer = ping(&http).await?;
                (http, answer)
            }
        };
        let login = authorization(&base, &ping, &name, auth).await?;
        let base = format!("{base}{name}");
        let manifest = document(&base, "manifests", &digest.0, login.as_deref()).await?;
        let config = manifest
            .pointer("/config/digest")
            .and_then(Value::as_str)
            .and_then(|d| pinned_digest(&format!("{name}@{d}")))
            .ok_or_else(|| Error::unavailable("the manifest names no config"))?;
        let config = document(&base, "blobs", &config.0, login.as_deref()).await?;
        let field = |key: &str| config.get(key).and_then(Value::as_str).unwrap_or_default();
        let architecture = crate::machine::facts::architecture(field("architecture"));
        if field("os") != "linux"
            || !crate::machine::facts::valid_platform(&format!("linux/{architecture}"))
        {
            return Err(Error::unavailable("the config names no Linux platform"));
        }
        Ok(architecture)
    }

    /// Whether Docker talks to the registry `host` without verified TLS: `Secure` of its
    /// entry in Docker's `insecure-registries`, else an address in one of the listed networks
    /// (the loopback ones by default).
    async fn insecure_registry(&self, host: &str) -> Result<bool> {
        let info = self.call_json("GET", "/info", None).await?;
        let config = &info["RegistryConfig"];
        if let Some(secure) = config["IndexConfigs"][host]["Secure"].as_bool() {
            return Ok(!secure);
        }
        let networks: Vec<ipnet::IpNet> = config["InsecureRegistryCIDRs"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|n| n.as_str()?.parse().ok())
            .collect();
        let name = host.split_once(':').map_or(host, |(name, _)| name);
        Ok(tokio::net::lookup_host((name, 0))
            .await?
            .any(|a| networks.iter().any(|n| n.contains(&a.ip()))))
    }
}

struct Answer {
    status: StatusCode,
    headers: HeaderMap,
    body: Bytes,
}

impl Answer {
    fn success(self) -> Result<Bytes> {
        if self.status.is_success() {
            return Ok(self.body);
        }
        Err(Error::unavailable(format!("HTTP {}", self.status.as_u16())))
    }
}

async fn ping(url: &str) -> Result<Answer> {
    tokio::time::timeout(PING_TIMEOUT, get(url, None))
        .await
        .map_err(|_| Error::unavailable("the registry did not answer in time"))?
}

/// The JSON document `digest` of a repository, refused when its bytes are not that digest's.
async fn document(base: &str, kind: &str, digest: &str, login: Option<&str>) -> Result<Value> {
    let body = get(&format!("{base}/{kind}/{digest}"), login)
        .await?
        .success()?;
    let sum = aws_lc_rs::digest::digest(&aws_lc_rs::digest::SHA256, &body);
    if digest.strip_prefix("sha256:") != Some(hex::encode(sum).as_str()) {
        return Err(Error::unavailable(format!("{kind} do not match {digest}")));
    }
    Ok(serde_json::from_slice(&body)?)
}

/// `GET url`, redirects followed: from TLS only to TLS, and `authorization` never to another
/// server than the one of `url`.
async fn get(url: &str, authorization: Option<&str>) -> Result<Answer> {
    let parse = |url: &str| {
        Endpoint::parse(url).map_err(|_| Error::unavailable("the registry sent no usable URL"))
    };
    let first = parse(url)?;
    let mut target = parse(url)?;
    for _ in 0..=REDIRECTS_MAX {
        let same_server = (target.tls, &target.authority) == (first.tls, &first.authority);
        let mut req = Request::get(target.path.as_str())
            .header(HOST, target.authority.as_str())
            .header(ACCEPT, format!("{MANIFEST_TYPES}, */*"));
        if let Some(login) = authorization.filter(|_| same_server) {
            req = req.header(AUTHORIZATION, login);
        }
        let req = req
            .body(Full::new(Bytes::new()))
            .map_err(|_| Error::unavailable("the registry sent no usable URL"))?;
        let (addr, tls) = target.resolve().await?;
        let (head, body) = http::send(addr, tls, req, LOOKUP_TIMEOUT)
            .await?
            .into_parts();
        let location = head.headers.get(LOCATION).and_then(|l| l.to_str().ok());
        if let Some(location) = location.filter(|_| head.status.is_redirection()) {
            let next = if location.starts_with('/') {
                let scheme = if target.tls { "https" } else { "http" };
                parse(&format!("{scheme}://{}{location}", target.authority))?
            } else {
                parse(location)?
            };
            if target.tls && !next.tls {
                return Err(Error::unavailable("redirected from TLS to plain HTTP"));
            }
            target = next;
            continue;
        }
        return Ok(Answer {
            status: head.status,
            headers: head.headers,
            body: read_body(body, DOCUMENT_MAX).await?,
        });
    }
    Err(Error::unavailable("too many redirects"))
}

/// The `Authorization` for pulling `name`, as the registry's answer to `GET /v2/` asks for
/// it: a token of the server it names, or the login itself; `None` when it asks for none.
async fn authorization(
    base: &str,
    ping: &Answer,
    name: &str,
    auth: Option<&RegistryAuth>,
) -> Result<Option<String>> {
    if ping.status != StatusCode::UNAUTHORIZED {
        return Ok(None);
    }
    let basic = auth.map(|a| {
        let login = format!("{}:{}", a.username, a.password);
        let login = base64::engine::general_purpose::STANDARD.encode(login);
        format!("Basic {login}")
    });
    let bearer = ping
        .headers
        .get_all(WWW_AUTHENTICATE)
        .iter()
        .filter_map(|v| v.to_str().ok())
        .find(|v| v.to_ascii_lowercase().starts_with("bearer "));
    let Some(challenge) = bearer else {
        return Ok(basic);
    };
    let realm = parameter(challenge, "realm")
        .filter(|realm| realm.starts_with("https://") || base.starts_with("http://"))
        .ok_or_else(|| Error::unavailable("the registry names no usable token server"))?;
    let query = if realm.contains('?') { '&' } else { '?' };
    let scope = encode(&format!("repository:{name}:pull"));
    let mut url = format!("{realm}{query}scope={scope}");
    if let Some(service) = parameter(challenge, "service") {
        url.push_str(&format!("&service={}", encode(service)));
    }
    let answer: Value = serde_json::from_slice(&get(&url, basic.as_deref()).await?.success()?)?;
    let token = answer["token"]
        .as_str()
        .or(answer["access_token"].as_str())
        .ok_or_else(|| Error::unavailable("the token server sent no token"))?;
    Ok(Some(format!("Bearer {token}")))
}

/// The value of `name` in a `WWW-Authenticate` challenge, quoted or not.
fn parameter<'a>(challenge: &'a str, name: &str) -> Option<&'a str> {
    let lower = challenge.to_ascii_lowercase();
    let key = format!("{name}=");
    let (at, _) = lower
        .match_indices(&key)
        .find(|(at, _)| lower[..*at].ends_with([' ', ',']))?;
    let value = &challenge[at + key.len()..];
    match value.strip_prefix('"') {
        Some(quoted) => quoted.split_once('"').map(|(v, _)| v),
        None => value.split(',').next().map(str::trim),
    }
}
