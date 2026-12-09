//! A registry login probe restricted to the configured HTTPS authority (and, for Docker
//! Hub, its fixed token service). (1.1.0, P5) [`login_url`] maps a v2 login host to the
//! registry API origin the probe talks to.

use super::{client, http};
use crate::{Error, Result};
use axum::http::{HeaderValue, Request, StatusCode, Uri, header, uri::Authority};
use base64::Engine;
use bytes::Bytes;
use http_body_util::{BodyExt, Full, Limited};
use hyper::body::Incoming;
use std::net::SocketAddr;
use std::time::Duration;

const TIMEOUT: Duration = Duration::from_secs(10);
/// Docker Hub's registry API host (images named `docker.io/...` are pulled from it).
const DOCKER_HUB_REGISTRY: &str = "registry-1.docker.io";
/// Docker Hub's token service, the realm its registry challenges with.
const DOCKER_HUB_AUTH: &str = "auth.docker.io";

/// The HTTPS origin of the registry API for a normalized v2 login host.
pub(super) fn login_url(host: &str) -> String {
    if host == "docker.io" {
        format!("https://{DOCKER_HUB_REGISTRY}")
    } else {
        format!("https://{host}")
    }
}
const MAX_TOKEN_BODY: usize = 64 * 1024;
const MAX_CHALLENGE: usize = 8 * 1024;

fn authority(uri: &Uri) -> Result<&Authority> {
    uri.authority()
        .filter(|value| uri.scheme_str() == Some("https") && !value.as_str().contains('@'))
        .ok_or_else(|| Error::invalid("registry test requires HTTPS without URL credentials"))
}

fn host(value: &Authority) -> &str {
    value.host().trim_start_matches('[').trim_end_matches(']')
}

fn port(value: &Authority) -> u16 {
    value.port_u16().unwrap_or(443)
}

struct Peer {
    authority: Authority,
    addr: SocketAddr,
    tls: http::ClientTls,
}

impl Peer {
    async fn get(
        &self,
        path: &str,
        auth: Option<&HeaderValue>,
    ) -> Result<hyper::Response<Incoming>> {
        let mut request = Request::builder()
            .method("GET")
            .uri(path)
            .header(header::HOST, self.authority.as_str());
        if let Some(auth) = auth {
            request = request.header(header::AUTHORIZATION, auth.clone());
        }
        let req = request
            .body(Full::new(Bytes::new()))
            .map_err(|_| Error::invalid("registry authentication target is invalid"))?;
        // send performs exactly one request and never follows Location.
        http::send(self.addr, Some(self.tls.clone()), req, TIMEOUT)
            .await
            .map_err(|_| Error::unavailable("registry HTTPS request failed"))
    }

    async fn verify(&self, credentials: Option<(&str, &[u8])>) -> Result<()> {
        let first = self.get("/v2/", None).await?;
        if first.status().is_success() {
            return if credentials.is_none() {
                Ok(())
            } else {
                Err(Error::invalid(
                    "registry did not request authentication for this probe",
                ))
            };
        }
        if first.status() != StatusCode::UNAUTHORIZED {
            return Err(Error::unavailable(
                "registry did not accept the HTTPS probe",
            ));
        }
        let basic = credentials
            .map(|(username, password)| {
                if username.contains(':') {
                    return Err(Error::invalid("registry username cannot contain ':'"));
                }
                let mut value = username.as_bytes().to_vec();
                value.push(b':');
                value.extend_from_slice(password);
                let encoded = base64::engine::general_purpose::STANDARD.encode(value);
                auth_header("Basic", &encoded)
            })
            .transpose()?;
        let mut bearer = None;
        for value in first.headers().get_all(header::WWW_AUTHENTICATE) {
            if value.as_bytes().len() > MAX_CHALLENGE {
                return Err(Error::invalid(
                    "registry authentication challenge is too large",
                ));
            }
            let Ok(value) = value.to_str() else { continue };
            let (scheme, parameters) = value.split_once(' ').unwrap_or((value, ""));
            if scheme.eq_ignore_ascii_case("basic") && basic.is_some() {
                return validate_status(self.get("/v2/", basic.as_ref()).await?.status());
            }
            if scheme.eq_ignore_ascii_case("bearer") {
                bearer = Some(parameters);
            }
        }
        let parameters = bearer
            .ok_or_else(|| Error::invalid("registry has no supported authentication challenge"))?;
        let token = self.registry_token(parameters, basic.as_ref()).await?;
        validate_status(self.get("/v2/", Some(&token)).await?.status())
    }

    async fn registry_token(
        &self,
        challenge: &str,
        basic: Option<&HeaderValue>,
    ) -> Result<HeaderValue> {
        let parameters = challenge_parameters(challenge)?;
        let realm = parameters
            .iter()
            .find_map(|&(key, value)| (key == "realm").then_some(value))
            .ok_or_else(|| Error::invalid("registry bearer challenge has no realm"))?;
        let realm: Uri = realm
            .parse()
            .map_err(|_| Error::invalid("registry bearer realm is not a valid URL"))?;
        let target = authority(&realm)?;
        let same = host(target).eq_ignore_ascii_case(host(&self.authority))
            && port(target) == port(&self.authority);
        // Docker Hub's registry hands out tokens from its own fixed token service.
        let hub = host(&self.authority).eq_ignore_ascii_case(DOCKER_HUB_REGISTRY)
            && host(target).eq_ignore_ascii_case(DOCKER_HUB_AUTH)
            && port(target) == 443;
        if !same && !hub {
            return Err(Error::invalid(
                "registry bearer realm is outside the configured authority",
            ));
        }
        let mut path = realm
            .path_and_query()
            .map_or("/", |path| path.as_str())
            .to_string();
        let mut has_query = realm.query().is_some();
        for (key, value) in parameters {
            if matches!(key, "service" | "scope") {
                path.push(if has_query { '&' } else { '?' });
                path.push_str(key);
                path.push('=');
                path.push_str(&crate::docker::encode(value));
                has_query = true;
            }
        }
        let response = self.get(&path, basic).await?;
        validate_status(response.status())?;
        let bytes = Limited::new(response.into_body(), MAX_TOKEN_BODY)
            .collect()
            .await
            .map_err(|_| Error::unavailable("registry token response is incomplete"))?
            .to_bytes();
        let body: serde_json::Value = serde_json::from_slice(&bytes)
            .map_err(|_| Error::unavailable("registry token response is invalid"))?;
        let token = body
            .get("token")
            .or_else(|| body.get("access_token"))
            .and_then(serde_json::Value::as_str)
            .filter(|value| !value.is_empty() && !value.contains(char::is_whitespace))
            .ok_or_else(|| Error::unavailable("registry did not supply a usable token"))?;
        auth_header("Bearer", token)
    }
}

fn challenge_parameters(mut input: &str) -> Result<Vec<(&str, &str)>> {
    let mut result = Vec::new();
    while !input.trim().is_empty() {
        let invalid = || Error::invalid("invalid registry bearer challenge");
        let (key, value) = input.trim().split_once('=').ok_or_else(invalid)?;
        let value = value.trim().strip_prefix('"').ok_or_else(invalid)?;
        let (value, rest) = value.split_once('"').ok_or_else(invalid)?;
        if value.contains('\\') || result.iter().any(|(known, _)| *known == key.trim()) {
            return Err(invalid());
        }
        result.push((key.trim(), value));
        input = if rest.trim().is_empty() {
            ""
        } else {
            rest.trim_start().strip_prefix(',').ok_or_else(invalid)?
        };
    }
    Ok(result)
}

fn auth_header(scheme: &str, token: &str) -> Result<HeaderValue> {
    let mut value = HeaderValue::from_str(&format!("{scheme} {token}"))
        .map_err(|_| Error::invalid("invalid registry authorization value"))?;
    value.set_sensitive(true);
    Ok(value)
}

fn validate_status(status: StatusCode) -> Result<()> {
    if status.is_success() {
        Ok(())
    } else if matches!(status, StatusCode::UNAUTHORIZED | StatusCode::FORBIDDEN) {
        Err(Error::invalid(
            "the registry rejected the configured credentials",
        ))
    } else {
        Err(Error::unavailable(
            "the registry authentication check failed",
        ))
    }
}

pub(super) async fn verify(url: &str, credentials: Option<(&str, &[u8])>) -> Result<()> {
    let uri: Uri = url
        .parse()
        .map_err(|_| Error::invalid("registry test requires a valid HTTPS registry URL"))?;
    let authority = authority(&uri)?.clone();
    if uri.query().is_some() || !matches!(uri.path(), "/" | "/v2/" | "/v2") {
        return Err(Error::invalid(
            "registry test requires a registry origin URL",
        ));
    }
    tokio::time::timeout(TIMEOUT, async {
        let host = host(&authority);
        let addr = tokio::net::lookup_host((host, port(&authority)))
            .await
            .map_err(|_| Error::unavailable("registry address lookup failed"))?
            .next()
            .ok_or_else(|| Error::unavailable("registry host has no address"))?;
        let name = rustls::pki_types::ServerName::try_from(host.to_string())
            .map_err(|_| Error::invalid("registry has no valid TLS server name"))?;
        let peer = Peer {
            authority,
            addr,
            tls: (client::native_tls()?, name),
        };
        peer.verify(credentials).await
    })
    .await
    .map_err(|_| Error::unavailable("registry authentication check timed out"))?
}
