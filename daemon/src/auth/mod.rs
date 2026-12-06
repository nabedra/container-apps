//! Owner: A. Plan: Trust model, Protocol rules ("Join"), Contracts (tokens, errors).
//!
//! Tokens, roles, the cluster CA and machine certificates, the data key (secret sealing)
//! and the gossip key (SWIM HMAC). Crypto is `ring` (SHA-256, HMAC-SHA256, AES-256-GCM),
//! certificates are `rcgen`, TLS is `rustls` via `tokio-rustls`.

use crate::Result;
use crate::types::*;
use std::sync::Arc;

/// Built-in roles plus custom ones (should-ship).
#[derive(Clone, Debug, PartialEq, Eq, Hash, serde::Serialize, serde::Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Role {
    Admin,
    Read,
    /// May call only `POST /v1/join`.
    Join,
    Custom(String),
}

/// An authenticated caller.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Principal {
    /// Admin API bearer token.
    Token { id: TokenId, role: Role },
    /// Unix socket caller (root): admin.
    Local,
    /// Peer API caller with a cluster certificate.
    Machine(MachineId),
}

/// What `RequiredAccess` the API asks of [`authorize`].
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Access {
    Read,
    Write,
    Join,
}

/// A fresh token: `secret` is shown once (`nca_<id>_<secret>` as the bearer string),
/// `hash` goes into `PutToken`.
#[derive(Clone)]
pub struct NewToken {
    pub id: TokenId,
    pub bearer: String,
    pub hash: Vec<u8>,
}

/// Generates a token id and secret.
pub fn generate_token() -> NewToken {
    todo!("A")
}

/// SHA-256 of the bearer secret.
pub fn hash_token(bearer: &str) -> Vec<u8> {
    todo!("A")
}

/// Parses `Authorization: Bearer ...`, looks the token up, checks hash (constant time),
/// expiry against `now`, revocation, and returns the principal.
pub fn verify_bearer(
    state: &crate::state::StateReader,
    bearer: &str,
    now: Millis,
) -> Result<Principal> {
    todo!("A")
}

/// `forbidden` unless the principal may do `access` (a join token only `Access::Join`).
pub fn authorize(principal: &Principal, access: Access) -> Result<()> {
    todo!("A")
}

/// What a join token carries besides its secret: the CA fingerprint to pin and where to dial.
#[derive(Clone, Debug, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct JoinToken {
    pub bearer: String,
    /// SHA-256 of the CA certificate DER, hex.
    pub ca_fingerprint: String,
    pub peers: Vec<std::net::SocketAddr>,
}

impl JoinToken {
    /// Base64url of the JSON, prefixed `ncaj_`.
    pub fn encode(&self) -> String {
        todo!("A")
    }
    pub fn decode(s: &str) -> Result<JoinToken> {
        todo!("A")
    }
}

/// The three cluster keys every enrolled machine holds (persisted in `local.db`).
#[derive(Clone)]
pub struct ClusterKeys {
    pub ca: Ca,
    pub data_key: DataKey,
    pub gossip_key: GossipKey,
}

/// The cluster CA (`rcgen`).
#[derive(Clone)]
pub struct Ca {
    pub cert_pem: String,
    pub key_pem: String,
}

impl Ca {
    pub fn generate(cluster_name: &str) -> Result<Ca> {
        todo!("A")
    }
    pub fn fingerprint(&self) -> String {
        todo!("A")
    }
    /// Issues a machine certificate whose subject names the machine id; used for both
    /// server and client auth on the peer API.
    pub fn issue(&self, id: MachineId, sans: &[std::net::IpAddr]) -> Result<MachineCert> {
        todo!("A")
    }
}

#[derive(Clone)]
pub struct MachineCert {
    pub cert_pem: String,
    pub key_pem: String,
}

/// The machine's identity once enrolled.
#[derive(Clone)]
pub struct Identity {
    pub machine: MachineId,
    pub install_id: uuid::Uuid,
    pub cluster: uuid::Uuid,
    pub cert: MachineCert,
    pub keys: ClusterKeys,
}

/// rustls configs for the TLS listener (admin API: optional client cert; peer API: cluster
/// client cert required) and for dialling peers.
#[derive(Clone)]
pub struct PeerTls {
    pub server: Arc<rustls::ServerConfig>,
    pub client: Arc<rustls::ClientConfig>,
}

impl PeerTls {
    pub fn new(identity: &Identity) -> Result<PeerTls> {
        todo!("A")
    }
    /// The machine id in a verified peer certificate.
    pub fn peer_machine(cert_der: &[u8]) -> Result<MachineId> {
        todo!("A")
    }
}

/// 32-byte data key; AES-256-GCM, random 96-bit nonce prefixed to the ciphertext.
#[derive(Clone)]
pub struct DataKey(pub [u8; 32]);

impl DataKey {
    pub fn generate() -> DataKey {
        todo!("A")
    }
    pub fn seal(&self, plaintext: &[u8]) -> Result<Vec<u8>> {
        todo!("A")
    }
    pub fn open(&self, ciphertext: &[u8]) -> Result<Vec<u8>> {
        todo!("A")
    }
}

/// 32-byte gossip key; HMAC-SHA256 over SWIM packets.
#[derive(Clone)]
pub struct GossipKey(pub [u8; 32]);

impl GossipKey {
    pub fn generate() -> GossipKey {
        todo!("A")
    }
    /// 32-byte tag.
    pub fn sign(&self, packet: &[u8]) -> [u8; 32] {
        todo!("A")
    }
    pub fn verify(&self, packet: &[u8], tag: &[u8]) -> bool {
        todo!("A")
    }
}
