//! What a release is and when it may be installed (v3.md "A release"): the signature check
//! against the keys compiled into this binary, the content of `release.json`, and the version
//! rules.
//!
//! The trusted keys are the files of `daemon/release-keys`, listed in [`TRUSTED_KEYS`] at build
//! time. Nothing at run time adds one: whoever holds an admin key of a cluster must not be able
//! to run a program of their own as root on its machines.

use base64::Engine as _;
use serde::Deserialize;
use std::cmp::Ordering;
use std::collections::{BTreeMap, BTreeSet};

/// The public keys releases are signed with, as `openssl pkey -pubout` writes them. To replace
/// a key, add the new file here, release that, and remove the old one in a later release.
const TRUSTED_KEYS: &[&str] = &[include_str!("../../release-keys/release-2026-12.pub.pem")];

/// The DER prefix of an Ed25519 public key (RFC 8410): the 32 key bytes follow it.
const ED25519_SPKI: [u8; 12] = [
    0x30, 0x2a, 0x30, 0x05, 0x06, 0x03, 0x2b, 0x65, 0x70, 0x03, 0x21, 0x00,
];

/// A binary of a release.
#[derive(Clone, Debug, PartialEq, Eq, Deserialize)]
pub struct Asset {
    pub name: String,
    /// Lowercase hex.
    pub sha256: String,
    pub size: u64,
}

/// The content of a `release.json` whose signature verified.
#[derive(Clone, Debug, PartialEq, Eq, Deserialize)]
pub struct Release {
    pub version: String,
    pub updates_from: Vec<String>,
    pub assets: BTreeMap<String, Asset>,
    /// Older releases carry only daemon binaries. 1.2 daemons ignore this field.
    #[serde(default)]
    pub sandbox: Option<super::sandbox::Bundle>,
}

impl Release {
    /// Reads `release.json` once `signature` (the content of `release.json.sig`) verifies over
    /// its exact bytes with a compiled-in key. The error says in words what is wrong.
    pub fn verified(manifest: &[u8], signature: &[u8]) -> Result<Release, String> {
        let signature = std::str::from_utf8(signature)
            .ok()
            .and_then(|s| {
                let s: String = s.split_ascii_whitespace().collect();
                base64::engine::general_purpose::STANDARD.decode(s).ok()
            })
            .filter(|s| s.len() == 64)
            .ok_or("release.json.sig is not an Ed25519 signature in base64")?;
        let trusted = TRUSTED_KEYS.iter().any(|pem| {
            public_key(pem).is_some_and(|key| {
                aws_lc_rs::signature::UnparsedPublicKey::new(&aws_lc_rs::signature::ED25519, key)
                    .verify(manifest, &signature)
                    .is_ok()
            })
        });
        if !trusted {
            return Err(
                "the signature of release.json did not verify against any key this nca trusts"
                    .into(),
            );
        }
        let release: Release = serde_json::from_slice(manifest)
            .map_err(|e| format!("release.json is not a release description: {e}"))?;
        release.check()?;
        Ok(release)
    }

    fn check(&self) -> Result<(), String> {
        for v in std::iter::once(&self.version).chain(&self.updates_from) {
            if Version::parse(v).is_none() {
                return Err(format!(
                    "release.json names {v:?}, which is not a version such as 1.2.5"
                ));
            }
        }
        for (platform, a) in &self.assets {
            // The name becomes a path segment of the download URL and nothing else.
            let name = !a.name.is_empty()
                && a.name.len() <= 128
                && !a.name.starts_with('.')
                && a.name
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b"._-".contains(&b));
            let hash = a.sha256.len() == 64
                && a.sha256
                    .bytes()
                    .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b));
            if !name || !hash || a.size == 0 || a.size > super::MAX_BINARY {
                return Err(format!(
                    "release.json has a bad name, sha256 or size for {platform}"
                ));
            }
        }
        Ok(())
    }

    /// The binary for a machine of `architecture` (`amd64`, `arm64`).
    pub fn asset(&self, architecture: &str) -> Result<&Asset, String> {
        self.assets
            .get(&format!("linux-{architecture}"))
            .ok_or_else(|| {
                format!(
                    "release {} has no binary for linux-{architecture}",
                    self.version
                )
            })
    }

    /// Whether a machine on version `from` may move to this release.
    pub fn accepts(&self, from: &str) -> Result<(), String> {
        if compare(&self.version, from) != Some(Ordering::Greater) {
            return Err(format!(
                "release {} is not higher than nca {from}, which runs here",
                self.version
            ));
        }
        if !self.updates_from.iter().any(|v| v == from) {
            return Err(format!(
                "release {} can't take over from nca {from}: its updates_from lists {}",
                self.version,
                if self.updates_from.is_empty() {
                    "no version".to_string()
                } else {
                    self.updates_from.join(", ")
                }
            ));
        }
        Ok(())
    }

    /// What this release means for a cluster whose machines run `versions` on
    /// `architectures`: `Ok(false)` when all of them already run it, `Ok(true)` when every
    /// machine that does not can move to it, and else the reason it is refused.
    pub fn offers(
        &self,
        versions: &BTreeSet<String>,
        architectures: &BTreeSet<String>,
    ) -> Result<bool, String> {
        let mut older = versions.iter().filter(|v| **v != self.version).peekable();
        if older.peek().is_none() {
            return Ok(false);
        }
        for v in older {
            self.accepts(v)?;
        }
        for a in architectures {
            self.asset(a)?;
        }
        Ok(true)
    }
}

/// The 32 key bytes of a PEM public key.
fn public_key(pem: &str) -> Option<Vec<u8>> {
    let body: String = pem
        .lines()
        .map(str::trim)
        .filter(|l| !l.starts_with("-----"))
        .collect();
    let der = base64::engine::general_purpose::STANDARD
        .decode(body)
        .ok()?;
    der.strip_prefix(&ED25519_SPKI)
        .filter(|k| k.len() == 32)
        .map(<[u8]>::to_vec)
}

/// `MAJOR.MINOR.PATCH` with an optional `-prerelease` (Semantic Versioning 2.0). Build metadata
/// (`+...`) is not a version of a release: it has no order.
#[derive(Debug, PartialEq, Eq)]
struct Version<'a> {
    core: [u64; 3],
    pre: Vec<&'a str>,
}

impl<'a> Version<'a> {
    fn parse(v: &'a str) -> Option<Version<'a>> {
        if v.len() > 64 {
            return None;
        }
        let (core, pre) = match v.split_once('-') {
            Some((c, p)) => (c, p.split('.').collect()),
            None => (v, Vec::new()),
        };
        let number = |s: &str| {
            let plain = !s.is_empty()
                && s.bytes().all(|b| b.is_ascii_digit())
                && (s.len() == 1 || !s.starts_with('0'));
            plain.then(|| s.parse::<u64>().ok()).flatten()
        };
        let mut parts = core.split('.');
        let core = [
            number(parts.next()?)?,
            number(parts.next()?)?,
            number(parts.next()?)?,
        ];
        let named = pre.iter().all(|p: &&str| {
            !p.is_empty() && p.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-')
        });
        (parts.next().is_none() && named).then_some(Version { core, pre })
    }

    fn order(&self, other: &Version) -> Ordering {
        self.core.cmp(&other.core).then_with(|| {
            match (self.pre.is_empty(), other.pre.is_empty()) {
                (true, true) => return Ordering::Equal,
                (true, false) => return Ordering::Greater,
                (false, true) => return Ordering::Less,
                (false, false) => {}
            }
            for (a, b) in self.pre.iter().zip(&other.pre) {
                let o = match (a.parse::<u64>(), b.parse::<u64>()) {
                    (Ok(x), Ok(y)) => x.cmp(&y),
                    (Ok(_), Err(_)) => Ordering::Less,
                    (Err(_), Ok(_)) => Ordering::Greater,
                    (Err(_), Err(_)) => a.cmp(b),
                };
                if o != Ordering::Equal {
                    return o;
                }
            }
            self.pre.len().cmp(&other.pre.len())
        })
    }
}

/// The order of two versions; `None` when one of them is not a version.
pub fn compare(a: &str, b: &str) -> Option<Ordering> {
    Some(Version::parse(a)?.order(&Version::parse(b)?))
}

/// The lowest of `versions` in version order.
pub fn lowest<'a>(versions: impl IntoIterator<Item = &'a str>) -> Option<&'a str> {
    versions
        .into_iter()
        .min_by(|a, b| compare(a, b).unwrap_or_else(|| a.cmp(b)))
}
