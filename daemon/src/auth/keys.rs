//! Cluster credentials and admin API authentication.
//!
//! - **API keys** `nca_v1.<base64url(metadata_json)>.<base64url(secret)>` for the scopes
//!   `admin`, `read` and `infrastructure` ([`issue_key`], [`ApiKey::decode`]). The server keeps
//!   `SHA-256(secret)` and the token metadata, never the key or the secret. The complete key
//!   leaves the daemon once: in the answer of `nca setup`, of the issuing request, or (sealed) as
//!   a handler run's `NCA_API_KEY`.
//! - **Join tokens** wrap a bearer, the CA fingerprint and voter addresses in an
//!   `ncaj_` envelope. Only a join may present the inner bearer.
//! - **Per-run handler keys** (change-map 2.6): [`issue_run_key`] on the leader
//!   seals the complete key with the cluster data key, so no plaintext enters the Raft log;
//!   [`open_run_key`] unseals it on the controller that starts the attempt. The state side is
//!   `state::tokens::{put_run_key, revoke_run_keys}` and `StateReader::run_key_sealed`.
//!
//! No value issued here reaches a log line, an event, an error message or a `Debug` output.

use super::{Ca, DataKey, JoinToken, Principal, ct_eq, random_bytes};
use crate::contract::wire::Scope;
use crate::types::*;
use crate::{Error, Result};
use base64::Engine;
use base64::engine::DecodePaddingMode;
use base64::engine::general_purpose::{GeneralPurpose, GeneralPurposeConfig, URL_SAFE_NO_PAD};

/// The first part of every API key.
pub const KEY_PREFIX: &str = "nca_v1";
/// `metadata.version` of the keys this daemon issues and accepts.
pub const KEY_VERSION: u32 = 1;
/// Bytes of the random secret in each key.
pub const SECRET_LEN: usize = 32;
/// The one answer to every failed credential check (no oracle).
pub const INVALID_CREDENTIAL: &str = "invalid or expired credential";

/// Bound on a presented key (the CA certificate dominates its size).
const MAX_KEY_LEN: usize = 16 * 1024;
const JOIN_BEARER_PREFIX: &str = "nca_tok_";

/// base64url that accepts padding (decoders accept it); issuers never pad.
const URL_SAFE_LENIENT: GeneralPurpose = GeneralPurpose::new(
    &base64::alphabet::URL_SAFE,
    GeneralPurposeConfig::new().with_decode_padding_mode(DecodePaddingMode::Indifferent),
);

fn invalid() -> Error {
    Error::unauthenticated(INVALID_CREDENTIAL)
}

// ───────────────────────────── API keys ─────────────────────────────

/// The metadata part of an API key. Issuers write the keys in this order.
#[derive(Clone, Debug, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct KeyMetadata {
    pub version: u32,
    /// The cluster UUID, lowercase and hyphenated.
    pub cluster_id: String,
    /// The token id (12 lowercase hex characters).
    pub token_id: String,
    /// The cluster CA certificate: PEM, or standard base64 of DER. A client trust anchor, not
    /// a claim: the server never checks it.
    pub ca_certificate: String,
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
        if secret.len() != SECRET_LEN {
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
    aws_lc_rs::digest::digest(&aws_lc_rs::digest::SHA256, secret)
        .as_ref()
        .to_vec()
}

/// A fresh token id: 12 lowercase hex characters.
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

/// A join bearer with a random id and secret. Hash the entire bearer, including its id.
pub fn issue_join_bearer() -> IssuedJoin {
    let id = new_token_id();
    let secret = URL_SAFE_NO_PAD.encode(random_bytes::<SECRET_LEN>());
    let bearer = format!("{JOIN_BEARER_PREFIX}{}_{secret}", id.0);
    IssuedJoin {
        hash: hash_secret(bearer.as_bytes()),
        bearer,
        id,
    }
}

/// Split once because the base64url secret itself can contain underscores.
pub(super) fn join_id(bearer: &str) -> Result<TokenId> {
    let (id, secret) = bearer
        .strip_prefix(JOIN_BEARER_PREFIX)
        .and_then(|s| s.split_once('_'))
        .ok_or_else(invalid)?;
    if id.len() != 12
        || !id
            .bytes()
            .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
        || secret.len() != 43
        || !secret
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_'))
    {
        return Err(invalid());
    }
    Ok(TokenId(id.to_owned()))
}

/// Enrollment checks expiry and uses at registration, so a retry can recover a
/// committed identity even after its last use. Revocation still takes effect.
pub(crate) fn lookup_join(
    state: &crate::state::StateReader,
    bearer: &str,
) -> Result<crate::state::tokens::TokenRecord> {
    let id = join_id(bearer)?;
    let record = state.token_record(&id)?.ok_or_else(invalid)?;
    if record.state != TokenState::Active
        || !matches!(record.scope, Scope::JoinAsWorker | Scope::JoinAsController)
        || !ct_eq(&record.hash, &hash_secret(bearer.as_bytes()))
    {
        return Err(invalid());
    }
    Ok(record)
}

// ───────────────────────────── per-run handler keys ─────────────────────────────

/// A per-run key for a handler run, generated by the leader: the row id, the hash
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

/// Verify the key against this cluster. A join envelope authenticates only as a
/// join scope, so a valid invitation gets a forbidden response on admin routes.
pub fn verify_bearer(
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
    if bearer.starts_with(super::JOIN_PREFIX) {
        let join = JoinToken::decode(bearer).map_err(|_| invalid())?;
        if !join.ca_fingerprint.eq_ignore_ascii_case(&ca.fingerprint()) {
            return Err(invalid());
        }
        let row = lookup_join(state, &join.bearer)?;
        if row.expired(now) || row.uses_left.unwrap_or_default() == 0 {
            return Err(invalid());
        }
        return Ok(Principal::Token {
            id: row.id,
            scope: row.scope,
        });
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
        scope: record.scope,
    })
}
