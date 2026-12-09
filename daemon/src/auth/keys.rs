//! Owner: P1 (credentials). The values the daemon issues as credentials (v2.md §3, §11.6, §15)
//! and the admin API v2 bearer check.
//!
//! - **API keys** `nca_v1.<base64url(metadata_json)>.<base64url(secret)>` for the scopes
//!   `admin`, `read` and `infrastructure` ([`issue_key`], [`ApiKey::decode`]). The server keeps
//!   `SHA-256(secret)` and the token metadata, never the key or the secret. The complete key
//!   leaves the daemon once: in the answer of `nca init`, of the issuing request, or (sealed) as
//!   a handler run's `NCA_API_KEY`.
//! - **Join tokens** for `join-as-worker` / `join-as-controller`: the 1.0.0 `ncaj_...` envelope
//!   (v2.md §11.6, kept) around a bearer `nca_tok_<id>_<secret>`. A 1.1.0 join token's row id is
//!   the 12 hex characters of the bearer (`<id>`), a 1.0.0 one keeps `tok_<id>`
//!   ([`bearer_row_ids`]); the stored hash is SHA-256 of the whole bearer string (1.0.0).
//! - **Per-run handler keys** (change-map 2.6, v2.md §15): [`issue_run_key`] on the leader
//!   seals the complete key with the cluster data key, so no plaintext enters the Raft log;
//!   [`open_run_key`] unseals it on the controller that starts the attempt. The state side is
//!   `state::tokens::{put_run_key, revoke_run_keys}` and `StateReader::run_key_sealed`.
//! - **Migration** (change-map 2.9): [`convert_v1_bearer`] turns a surviving 1.0.0 admin/read
//!   bearer into an `nca_v1` key without re-issuing (secret = the old bearer's ASCII bytes, whose
//!   SHA-256 is the stored 1.0.0 hash); `state::tokens::convert_v1_rows` renames the rows.
//!
//! No value issued here reaches a log line, an event, an error message or a `Debug` output.

use super::{Ca, DataKey, JoinToken, Principal, Role, ct_eq, random_bytes};
use crate::types::*;
use crate::{Error, Result};
use base64::Engine;
use base64::engine::DecodePaddingMode;
use base64::engine::general_purpose::{GeneralPurpose, GeneralPurposeConfig, URL_SAFE_NO_PAD};

/// The first part of every API key.
pub const KEY_PREFIX: &str = "nca_v1";
/// `metadata.version` of the keys this daemon issues and accepts.
pub const KEY_VERSION: u32 = 1;
/// Bytes of the random secret of a key issued by 1.1.0.
pub const SECRET_LEN: usize = 32;
/// The one answer to every failed credential check (v2.md §3.2: no oracle).
pub const INVALID_CREDENTIAL: &str = "invalid or expired credential";

/// Bound on a presented key (the CA certificate dominates its size).
const MAX_KEY_LEN: usize = 16 * 1024;
/// Secrets of converted 1.0.0 bearers are their ASCII bytes (about 63); 1.1.0 secrets are 32.
const MIN_SECRET_LEN: usize = 16;
const MAX_SECRET_LEN: usize = 512;
/// Prefix of the 1.0.0 bearer inside a join token, and of the 1.0.0 token id.
const LEGACY_BEARER_PREFIX: &str = "nca_tok_";
const LEGACY_ID_PREFIX: &str = "tok_";

/// base64url that accepts padding (decoders accept it, v2.md §3.1); issuers never pad.
const URL_SAFE_LENIENT: GeneralPurpose = GeneralPurpose::new(
    &base64::alphabet::URL_SAFE,
    GeneralPurposeConfig::new().with_decode_padding_mode(DecodePaddingMode::Indifferent),
);
const STANDARD_LENIENT: GeneralPurpose = GeneralPurpose::new(
    &base64::alphabet::STANDARD,
    GeneralPurposeConfig::new().with_decode_padding_mode(DecodePaddingMode::Indifferent),
);

fn invalid() -> Error {
    Error::unauthenticated(INVALID_CREDENTIAL)
}

// ───────────────────────────── API keys ─────────────────────────────

/// The metadata part of an API key (v2.md §3.1). Issuers write the keys in this order.
#[derive(Clone, Debug, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct KeyMetadata {
    pub version: u32,
    /// The cluster UUID, lowercase and hyphenated.
    pub cluster_id: String,
    /// The token id (12 lowercase hex characters for keys issued by 1.1.0).
    pub token_id: String,
    /// The cluster CA certificate: PEM, or standard base64 of DER. A client trust anchor, not
    /// a claim: the server never checks it.
    pub ca_certificate: String,
}

impl KeyMetadata {
    /// The cluster CA as DER, from either encoding readers accept.
    pub fn ca_der(&self) -> Result<Vec<u8>> {
        let ca = self.ca_certificate.trim();
        if ca.starts_with("-----BEGIN") {
            use rustls::pki_types::pem::PemObject;
            let der = rustls::pki_types::CertificateDer::from_pem_slice(ca.as_bytes())
                .map_err(|_| Error::invalid("the key's CA certificate is not valid PEM"))?;
            Ok(der.as_ref().to_vec())
        } else {
            STANDARD_LENIENT
                .decode(ca)
                .map_err(|_| Error::invalid("the key's CA certificate is not valid base64"))
        }
    }
}

/// A decoded API key. `Debug` shows the metadata ids only, never the secret.
#[derive(Clone)]
pub struct ApiKey {
    pub metadata: KeyMetadata,
    secret: Vec<u8>,
}

impl std::fmt::Debug for ApiKey {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("ApiKey")
            .field("cluster_id", &self.metadata.cluster_id)
            .field("token_id", &self.metadata.token_id)
            .finish_non_exhaustive()
    }
}

impl ApiKey {
    /// Parses `nca_v1.<metadata>.<secret>` (an `Authorization: Bearer ` prefix is tolerated).
    /// Every failure is the same `unauthenticated` "invalid or expired credential".
    pub fn decode(s: &str) -> Result<ApiKey> {
        let s = s.trim();
        let s = s.strip_prefix("Bearer ").unwrap_or(s).trim();
        if s.len() > MAX_KEY_LEN {
            return Err(invalid());
        }
        let mut parts = s.split('.');
        let (Some(prefix), Some(meta), Some(secret), None) =
            (parts.next(), parts.next(), parts.next(), parts.next())
        else {
            return Err(invalid());
        };
        if prefix != KEY_PREFIX || meta.is_empty() || secret.is_empty() {
            return Err(invalid());
        }
        let meta = URL_SAFE_LENIENT.decode(meta).map_err(|_| invalid())?;
        let metadata: KeyMetadata = serde_json::from_slice(&meta).map_err(|_| invalid())?;
        if metadata.version != KEY_VERSION || metadata.token_id.is_empty() {
            return Err(invalid());
        }
        let secret = URL_SAFE_LENIENT.decode(secret).map_err(|_| invalid())?;
        if !(MIN_SECRET_LEN..=MAX_SECRET_LEN).contains(&secret.len()) {
            return Err(invalid());
        }
        Ok(ApiKey { metadata, secret })
    }

    pub fn secret(&self) -> &[u8] {
        &self.secret
    }

    pub fn token_id(&self) -> TokenId {
        TokenId(self.metadata.token_id.clone())
    }

    /// The cluster the key names, if its metadata holds a valid UUID.
    pub fn cluster_id(&self) -> Option<uuid::Uuid> {
        self.metadata.cluster_id.parse().ok()
    }
}

/// `nca_v1.<base64url(metadata)>.<base64url(secret)>`, unpadded.
pub fn encode(metadata: &KeyMetadata, secret: &[u8]) -> String {
    let meta = serde_json::to_vec(metadata).unwrap_or_default();
    format!(
        "{KEY_PREFIX}.{}.{}",
        URL_SAFE_NO_PAD.encode(meta),
        URL_SAFE_NO_PAD.encode(secret)
    )
}

/// What a key may show in a log line or an error: `nca_v1.<metadata>.***`.
pub fn redact(key: &str) -> String {
    let key = key.trim();
    match key
        .strip_prefix(KEY_PREFIX)
        .and_then(|r| r.strip_prefix('.'))
    {
        Some(rest) => match rest.split_once('.') {
            Some((meta, _)) => format!("{KEY_PREFIX}.{meta}.***"),
            None => format!("{KEY_PREFIX}.***"),
        },
        None => "***".to_string(),
    }
}

/// SHA-256 of a key's secret bytes: the `token.hash` of a key.
pub fn hash_secret(secret: &[u8]) -> Vec<u8> {
    ring::digest::digest(&ring::digest::SHA256, secret)
        .as_ref()
        .to_vec()
}

/// A fresh token id: 12 lowercase hex characters (v2.md §3.1).
pub fn new_token_id() -> TokenId {
    TokenId(hex::encode(random_bytes::<6>()))
}

/// A freshly issued API key: `hash` and `id` go into `PutToken`, `value` to the caller once.
pub struct IssuedKey {
    pub id: TokenId,
    pub hash: Vec<u8>,
    value: String,
}

impl IssuedKey {
    pub fn value(&self) -> &str {
        &self.value
    }
    pub fn into_value(self) -> String {
        self.value
    }
}

impl std::fmt::Debug for IssuedKey {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("IssuedKey")
            .field("id", &self.id)
            .finish_non_exhaustive()
    }
}

fn metadata(cluster: uuid::Uuid, id: &TokenId, ca_pem: &str) -> KeyMetadata {
    KeyMetadata {
        version: KEY_VERSION,
        cluster_id: cluster.hyphenated().to_string(),
        token_id: id.0.clone(),
        ca_certificate: ca_pem.to_string(),
    }
}

/// A new API key of this cluster: fresh id, 32 random secret bytes, the CA in the metadata.
pub fn issue_key(cluster: uuid::Uuid, ca_pem: &str) -> IssuedKey {
    let id = new_token_id();
    let secret = random_bytes::<SECRET_LEN>();
    IssuedKey {
        hash: hash_secret(&secret),
        value: encode(&metadata(cluster, &id, ca_pem), &secret),
        id,
    }
}

// ───────────────────────────── migration ─────────────────────────────

/// A 1.0.0 admin/read token converted to an API key (change-map 2.9, v2.md §3.2).
pub struct ConvertedKey {
    /// The row id in 1.0.0 (`tok_<12 hex>`).
    pub old_id: TokenId,
    /// The row id in 1.1.0 (`<12 hex>`, the key's `token_id`).
    pub id: TokenId,
    value: String,
}

impl ConvertedKey {
    pub fn value(&self) -> &str {
        &self.value
    }
    pub fn into_value(self) -> String {
        self.value
    }
}

impl std::fmt::Debug for ConvertedKey {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("ConvertedKey")
            .field("old_id", &self.old_id)
            .field("id", &self.id)
            .finish_non_exhaustive()
    }
}

/// Turns a 1.0.0 bearer `nca_tok_<hex>_<secret>` into an `nca_v1` key of `cluster` without
/// re-issuing: the key's secret is the bearer's ASCII bytes, so its SHA-256 is exactly the
/// hash 1.0.0 stored, and its `token_id` is `<hex>`. The token row must carry the new id
/// (`state::tokens::convert_v1_rows` renames it); nothing else about the row changes.
pub fn convert_v1_bearer(bearer: &str, cluster: uuid::Uuid, ca_pem: &str) -> Result<ConvertedKey> {
    let bearer = bearer.trim();
    let old_id = super::token_id(bearer)
        .map_err(|_| Error::invalid("not a 1.0.0 bearer token (nca_tok_...)"))?;
    let id = v2_row_id(&old_id);
    let value = encode(&metadata(cluster, &id, ca_pem), bearer.as_bytes());
    Ok(ConvertedKey { old_id, id, value })
}

/// The 1.1.0 id of a 1.0.0 token id (`tok_<hex>` -> `<hex>`); any other id is unchanged.
pub fn v2_row_id(old: &TokenId) -> TokenId {
    TokenId(
        old.0
            .strip_prefix(LEGACY_ID_PREFIX)
            .unwrap_or(&old.0)
            .to_string(),
    )
}

// ───────────────────────────── join tokens ─────────────────────────────

/// A fresh join credential: the row id, the hash of the bearer, and the bearer itself.
pub struct IssuedJoin {
    pub id: TokenId,
    pub hash: Vec<u8>,
    bearer: String,
}

impl std::fmt::Debug for IssuedJoin {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("IssuedJoin")
            .field("id", &self.id)
            .finish_non_exhaustive()
    }
}

impl IssuedJoin {
    /// The `ncaj_...` value a joiner presents: the bearer, the CA fingerprint to pin and the
    /// peers to dial.
    pub fn token(&self, ca_fingerprint: &str, peers: Vec<std::net::SocketAddr>) -> String {
        JoinToken {
            bearer: self.bearer.clone(),
            ca_fingerprint: ca_fingerprint.to_string(),
            peers,
        }
        .encode()
    }
}

/// A new join bearer `nca_tok_<hex>_<secret>` (the 1.0.0 shape every joiner understands) whose
/// row id is `<hex>` (v2.md §1: token ids are `[A-Za-z0-9._:-]`).
pub fn issue_join_bearer() -> IssuedJoin {
    let id = new_token_id();
    let secret = URL_SAFE_NO_PAD.encode(random_bytes::<SECRET_LEN>());
    let bearer = format!("{LEGACY_BEARER_PREFIX}{}_{secret}", id.0);
    IssuedJoin {
        hash: super::hash_token(&bearer),
        bearer,
        id,
    }
}

/// The row ids a bearer `nca_tok_<hex>_<secret>` may have: `tok_<hex>` (1.0.0) and `<hex>`
/// (1.1.0), in that order.
pub fn bearer_row_ids(bearer: &str) -> Result<[TokenId; 2]> {
    let legacy = super::token_id(bearer)?;
    let v2 = v2_row_id(&legacy);
    Ok([legacy, v2])
}

// ───────────────────────────── per-run handler keys ─────────────────────────────

/// A per-run key for a handler run (v2.md §15), generated by the leader: the row id, the hash
/// of its secret and the complete key sealed with the cluster data key. Only `sealed` and
/// `hash` enter the Raft log ([`HandlerRunKey`]'s `Debug` prints the id only).
pub fn issue_run_key(
    cluster: uuid::Uuid,
    ca_pem: &str,
    data_key: &DataKey,
) -> Result<HandlerRunKey> {
    let key = issue_key(cluster, ca_pem);
    let sealed = data_key.seal(key.value().as_bytes())?;
    Ok(HandlerRunKey {
        token: key.id.clone(),
        hash: key.hash.clone(),
        sealed,
    })
}

/// The complete `nca_v1` key of a run, unsealed with the data key (controllers only): the
/// value of `NCA_API_KEY`. Never log it.
pub fn open_run_key(data_key: &DataKey, sealed: &[u8]) -> Result<String> {
    let plain = data_key.open(sealed)?;
    let key =
        String::from_utf8(plain).map_err(|_| Error::internal("a sealed run key is not text"))?;
    if !key.starts_with(KEY_PREFIX) {
        return Err(Error::internal("a sealed run key is not an API key"));
    }
    Ok(key)
}

// ───────────────────────────── the v2 bearer check ─────────────────────────────

/// Admin API v2 authentication (v2.md §3.2). The order of checks: parse the three parts,
/// decode the metadata, `version == 1`, `cluster_id` is this cluster's, the token row exists,
/// is `active` and unexpired, then the constant-time compare of `SHA-256(secret)` with the
/// stored hash. Every failure is `401` "invalid or expired credential".
///
/// A join token (`ncaj_...`) authenticates as its join principal (scopes `join-as-*`), which
/// the route gate answers `403` on every route but `POST /v2/join`. A 1.0.0 bearer
/// `nca_tok_...` is not accepted (v2.md §3.2).
pub fn verify_v2_bearer(
    state: &crate::state::StateReader,
    cluster: uuid::Uuid,
    ca: &Ca,
    bearer: &str,
    now: Millis,
) -> Result<Principal> {
    let bearer = bearer.trim();
    let bearer = bearer.strip_prefix("Bearer ").unwrap_or(bearer).trim();
    if bearer.starts_with(KEY_PREFIX) {
        return verify_key(state, cluster, bearer, now);
    }
    if bearer.starts_with("ncaj_") {
        // Join principals only; scope checks turn them away from the admin API.
        return match super::verify_admin_bearer(state, ca, bearer, now) {
            Ok(p) if matches!(&p, Principal::Token { role, .. } if role.is_join()) => Ok(p),
            // A storage fault is not the caller's fault: keep it visible.
            Err(e) if e.code == crate::ErrorCode::Unavailable => Err(e),
            _ => Err(invalid()),
        };
    }
    Err(invalid())
}

fn verify_key(
    state: &crate::state::StateReader,
    cluster: uuid::Uuid,
    bearer: &str,
    now: Millis,
) -> Result<Principal> {
    let key = ApiKey::decode(bearer)?;
    if key.cluster_id() != Some(cluster) {
        return Err(invalid());
    }
    let id = key.token_id();
    let Some(record) = state.token_record(&id)? else {
        return Err(invalid());
    };
    if !record.usable(now) {
        return Err(invalid());
    }
    if !ct_eq(&record.hash, &hash_secret(key.secret())) {
        return Err(invalid());
    }
    Ok(Principal::Token {
        id,
        role: Role::parse(&record.role),
    })
}

/// A 1.1.0 API key presented to the `/v1` surface of a `legacy-v1` build: the row and the
/// hash check of [`verify_v2_bearer`], without the cluster check the legacy path has no
/// cluster for (it reads the same state, so a foreign key finds no row with its hash).
pub(crate) fn lookup_key(
    state: &crate::state::StateReader,
    bearer: &str,
) -> Result<(TokenId, crate::state::TokenRow)> {
    let key = ApiKey::decode(bearer)?;
    let id = key.token_id();
    let record = state.token_record(&id)?.ok_or_else(invalid)?;
    if record.state != TokenState::Active || !ct_eq(&record.hash, &hash_secret(key.secret())) {
        return Err(invalid());
    }
    Ok((id, record.row()))
}
