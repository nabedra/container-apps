//! Reading a release source over HTTPS. Everything read is bounded in size and in time, so a
//! huge, slow or endless answer costs neither memory nor a stuck daemon, and every failure is
//! a sentence an operator can read in the update status.
//!
//! The source is trusted for nothing: `release.json` counts only once its signature verified
//! (`release::Release::verified`) and a binary only with the size and SHA-256 that file names.

use super::release::Asset;
use crate::contract::validate::webhook::TargetPolicy;
use axum::http::{Response, StatusCode, Uri, header};
use bytes::Bytes;
use http_body_util::{BodyExt, Full};
use hyper::body::Incoming;
use std::path::Path;
use std::time::Duration;
use tokio::io::AsyncWriteExt;

/// Largest `release.json`, and largest signature file.
pub(super) const MAX_MANIFEST: usize = 64 * 1024;
pub(super) const MAX_SIGNATURE: usize = 1024;
/// Time for one small file, from the name lookup to its last byte. Both together end well
/// before a client of `POST /v3/update:start` gives up.
const SMALL_TIMEOUT: Duration = Duration::from_secs(10);
/// Time to connect and get the head of an answer.
const HEAD_TIMEOUT: Duration = Duration::from_secs(10);
/// A download that brings nothing for this long has failed.
const STALL_TIMEOUT: Duration = Duration::from_secs(30);
/// A whole download, however steadily it trickles.
const DOWNLOAD_TIMEOUT: Duration = Duration::from_secs(30 * 60);
const MAX_REDIRECTS: usize = 5;

/// Why a source gave no release: it could not be read, or it answered with something that must
/// not be installed.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Problem {
    Unreachable(String),
    Refused(String),
}

impl Problem {
    pub fn message(self) -> String {
        match self {
            Problem::Unreachable(m) | Problem::Refused(m) => m,
        }
    }
}

type Got<T> = Result<T, Problem>;

fn unreachable(m: impl Into<String>) -> Problem {
    Problem::Unreachable(m.into())
}

fn refused(m: impl Into<String>) -> Problem {
    Problem::Refused(m.into())
}

/// Reads one release source.
pub struct Source {
    url: String,
    policy: TargetPolicy,
}

impl Source {
    /// `url` is a declared source (checked when it was deployed) or the default one.
    pub fn new(cfg: &crate::NodeConfig, url: &str) -> Source {
        // The rule for the address a name resolves to is the webhooks' one: never this machine
        // or a port of the daemon.
        let mut policy = crate::webhooks::target::local_policy(cfg);
        policy.allow_loopback = cfg.allow_loopback_webhooks;
        Source {
            url: url.trim_end_matches('/').to_string(),
            policy,
        }
    }

    /// Fetch even the manifest from this daemon's own release. GitHub's
    /// latest release can have moved on while a worker was offline.
    pub(super) fn installed_version(mut self) -> Self {
        self.url = self
            .asset_url(crate::VERSION, "")
            .trim_end_matches('/')
            .to_owned();
        self
    }

    /// The bytes of `release.json` and of its signature file, not verified.
    pub async fn manifest(&self) -> Got<(Vec<u8>, Vec<u8>)> {
        let manifest = self.small("release.json", MAX_MANIFEST).await?;
        let signature = match self.small("release.json.sig", MAX_SIGNATURE).await {
            Ok(Some(s)) => s,
            Ok(None) => {
                return Err(refused(
                    "the source has no signature file (release.json.sig) beside release.json",
                ));
            }
            Err(p) => return Err(p),
        };
        let manifest =
            manifest.ok_or_else(|| unreachable("the source has no release.json (404)"))?;
        Ok((manifest, signature))
    }

    /// A small file; `None` when the source says it does not exist.
    async fn small(&self, name: &str, cap: usize) -> Got<Option<Vec<u8>>> {
        let too_large = || refused(format!("{name} at the source is larger than {cap} bytes"));
        let read = async {
            let response = self.open(&format!("{}/{name}", self.url), name).await?;
            match response.status() {
                StatusCode::OK => {}
                StatusCode::NOT_FOUND => return Ok(None),
                s => {
                    return Err(unreachable(format!(
                        "the source answered {} for {name}",
                        s.as_u16()
                    )));
                }
            }
            if length(&response).is_some_and(|n| n > cap as u64) {
                return Err(too_large());
            }
            let mut body = response.into_body();
            let mut out = Vec::new();
            while let Some(frame) = body.frame().await {
                let frame = frame.map_err(|e| {
                    unreachable(format!("the answer with {name} was cut short: {e}"))
                })?;
                if let Some(data) = frame.data_ref() {
                    if out.len() + data.len() > cap {
                        return Err(too_large());
                    }
                    out.extend_from_slice(data);
                }
            }
            Ok(Some(out))
        };
        tokio::time::timeout(SMALL_TIMEOUT, read)
            .await
            .map_err(|_| {
                unreachable(format!(
                    "the source did not send {name} within {} seconds",
                    SMALL_TIMEOUT.as_secs()
                ))
            })?
    }

    /// Downloads the binary `asset` of `version` to `path` (replaced), and leaves it there,
    /// synced to disk and executable, only when its size and SHA-256 are the signed ones.
    pub async fn download(&self, version: &str, asset: &Asset, path: &Path) -> Result<(), String> {
        self.download_file(version, asset, path, true).await
    }

    pub(super) async fn download_file(
        &self,
        version: &str,
        asset: &Asset,
        path: &Path,
        executable: bool,
    ) -> Result<(), String> {
        let got = tokio::time::timeout(
            DOWNLOAD_TIMEOUT,
            self.stream(version, asset, path, executable),
        )
        .await
        .unwrap_or_else(|_| {
            Err(format!(
                "{} did not arrive within {} minutes",
                asset.name,
                DOWNLOAD_TIMEOUT.as_secs() / 60
            ))
        });
        if got.is_err() {
            let _ = std::fs::remove_file(path);
        }
        got
    }

    async fn stream(
        &self,
        version: &str,
        asset: &Asset,
        path: &Path,
        executable: bool,
    ) -> Result<(), String> {
        let name = &asset.name;
        let response = self
            .open(&self.asset_url(version, name), name)
            .await
            .map_err(|p| format!("the download of {name} failed: {}", p.message()))?;
        if response.status() != StatusCode::OK {
            return Err(format!(
                "the download of {name} failed: the source answered {}",
                response.status().as_u16()
            ));
        }
        if let Some(n) = length(&response).filter(|n| *n != asset.size) {
            return Err(format!(
                "{name} at the source has {n} bytes and release.json names {}",
                asset.size
            ));
        }
        let write = |e: std::io::Error| format!("cannot write {}: {e}", path.display());
        match std::fs::remove_file(path) {
            Err(e) if e.kind() != std::io::ErrorKind::NotFound => return Err(write(e)),
            _ => {}
        }
        let mut file = tokio::fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(path)
            .await
            .map_err(write)?;
        let mut hash = aws_lc_rs::digest::Context::new(&aws_lc_rs::digest::SHA256);
        let mut got = 0u64;
        let mut body = response.into_body();
        loop {
            let frame = tokio::time::timeout(STALL_TIMEOUT, body.frame())
                .await
                .map_err(|_| {
                    format!(
                        "the download of {name} stalled after {got} of {} bytes",
                        asset.size
                    )
                })?;
            let Some(frame) = frame else { break };
            let frame = frame.map_err(|e| {
                format!(
                    "the download of {name} broke off after {got} of {} bytes: {e}",
                    asset.size
                )
            })?;
            let Some(data) = frame.data_ref() else {
                continue;
            };
            got += data.len() as u64;
            if got > asset.size {
                return Err(format!(
                    "{name} at the source is larger than the {} bytes release.json names",
                    asset.size
                ));
            }
            hash.update(data);
            file.write_all(data).await.map_err(write)?;
        }
        if got != asset.size {
            return Err(format!(
                "{name} is cut short: {got} of the {} bytes release.json names",
                asset.size
            ));
        }
        if hex::encode(hash.finish().as_ref()) != asset.sha256 {
            return Err(format!(
                "the SHA-256 of {name} is not the one release.json names"
            ));
        }
        file.flush().await.map_err(write)?;
        if executable {
            file.set_permissions(std::os::unix::fs::PermissionsExt::from_mode(0o755))
                .await
                .map_err(write)?;
        }
        file.sync_all().await.map_err(write)
    }

    /// GitHub's `releases/latest/download` moves to the next release the moment that one is
    /// published, possibly while this cluster is still installing `version`: the binaries are
    /// read from the release's own directory.
    fn asset_url(&self, version: &str, name: &str) -> String {
        match self.url.strip_suffix("/releases/latest/download") {
            Some(repo) if repo.starts_with("https://github.com/") => {
                format!("{repo}/releases/download/v{version}/{name}")
            }
            _ => format!("{}/{name}", self.url),
        }
    }

    /// `GET url`, following redirects on the same host only (a `github.com` source also to
    /// GitHub's own file hosts), until an answer that is not a redirect.
    async fn open(&self, url: &str, name: &str) -> Got<Response<Incoming>> {
        let mut uri: Uri = url
            .parse()
            .map_err(|_| refused(format!("the source URL for {name} is not a URL")))?;
        for _ in 0..=MAX_REDIRECTS {
            let response = self.get(&uri).await?;
            if !response.status().is_redirection() {
                return Ok(response);
            }
            let next: Uri = response
                .headers()
                .get(header::LOCATION)
                .and_then(|l| l.to_str().ok())
                .and_then(|l| {
                    if l.starts_with('/') && !l.starts_with("//") {
                        format!("https://{}{l}", uri.authority()?).parse().ok()
                    } else {
                        l.parse().ok()
                    }
                })
                .filter(|u: &Uri| u.host().is_some())
                .ok_or_else(|| {
                    refused(format!(
                        "the source answered with a redirect that names no address for {name}"
                    ))
                })?;
            let (from, to) = (host(&uri), host(&next));
            let github = |h: &str| h == "github.com" || h.ends_with(".githubusercontent.com");
            if next.scheme_str() != Some("https") {
                return Err(refused(format!(
                    "the source redirects {name} to an address that is not https"
                )));
            }
            let same = from == to && port(&uri) == port(&next);
            if !(same || github(&from) && github(&to)) {
                return Err(refused(format!(
                    "the source redirects {name} to another host ({to}), which is not followed"
                )));
            }
            uri = next;
        }
        Err(refused(format!(
            "the source redirects {name} more than {MAX_REDIRECTS} times"
        )))
    }

    /// One `GET`, to the first address of the host that is allowed and answers.
    async fn get(&self, uri: &Uri) -> Got<Response<Incoming>> {
        let host = host(uri);
        let port = port(uri);
        let name = rustls::pki_types::ServerName::try_from(host.clone())
            .map_err(|_| refused(format!("{host} is not a valid host name")))?;
        let tls = crate::webhooks::cluster_tls(&[]).map_err(|e| unreachable(e.message))?;
        let found =
            tokio::time::timeout(HEAD_TIMEOUT, tokio::net::lookup_host((host.as_str(), port)))
                .await
                .map_err(|_| {
                    unreachable(format!("the name {host} could not be looked up in time"))
                })?
                .map_err(|e| unreachable(format!("the name {host} could not be looked up: {e}")))?;
        let mut last = unreachable(format!("the name {host} has no address"));
        for addr in found {
            if let Some(why) = self.policy.refusal(addr.ip(), addr.port()) {
                last = refused(format!("{host} is at {addr}, which {why}"));
                continue;
            }
            let authority = uri.authority().map(|a| a.as_str()).unwrap_or(&host);
            let request = axum::http::Request::builder()
                .uri(uri.path_and_query().map_or("/", |p| p.as_str()))
                .header(header::HOST, authority)
                .header(header::USER_AGENT, format!("nca/{}", crate::VERSION))
                .header(header::ACCEPT_ENCODING, "identity")
                .body(Full::new(Bytes::new()))
                .map_err(|e| refused(format!("the source URL is not usable: {e}")))?;
            match crate::api::http::send(
                addr,
                Some((tls.clone(), name.clone())),
                request,
                HEAD_TIMEOUT,
            )
            .await
            {
                Ok(r) => return Ok(r),
                Err(e) => {
                    last = unreachable(format!("the source could not be read: {}", e.message));
                }
            }
        }
        Err(last)
    }
}

fn length(r: &Response<Incoming>) -> Option<u64> {
    r.headers()
        .get(header::CONTENT_LENGTH)?
        .to_str()
        .ok()?
        .parse()
        .ok()
}

fn host(uri: &Uri) -> String {
    uri.host()
        .unwrap_or_default()
        .trim_start_matches('[')
        .trim_end_matches(']')
        .to_ascii_lowercase()
}

fn port(uri: &Uri) -> u16 {
    uri.port_u16().unwrap_or(443)
}
