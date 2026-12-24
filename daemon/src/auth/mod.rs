//! Owner: A. Plan: Trust model, Protocol rules ("Join"), Contracts (tokens, errors).
//!
//! Tokens, roles, the control-plane and worker CAs, machine certificates, the data key (secret sealing)
//! and per-machine signatures. Crypto uses `aws-lc-rs`,
//! certificates are `rcgen`, TLS is `rustls` via `tokio-rustls`.
//!
//! The subject common name is the machine ID. Admin and voter clients trust only the
//! control-plane CA. Directed workload RPCs trust both CAs and verify `m<id>.nca`.

use crate::types::*;
use crate::{Error, Result};
use aws_lc_rs::rand::{SecureRandom, SystemRandom};
use base64::Engine;
use pkcs8::der::zeroize::Zeroizing;
use rcgen::PublicKeyData;
use rustls::pki_types::pem::PemObject;
use rustls::pki_types::{CertificateDer, PrivateKeyDer, ServerName, UnixTime};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};

pub mod admin_cert; // P1
pub mod keys; // P1
pub(crate) mod pairs; // 1.2.6
pub(crate) mod signed;

/// TLS server name every machine certificate carries; diallers of the peer port use it.
pub const PEER_SERVER_NAME: &str = "nca-peer";

/// Built-in roles plus custom ones (should-ship).
#[derive(Clone, Debug, PartialEq, Eq, Hash, serde::Serialize, serde::Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Role {
    Deploy,
    Admin,
    Read,
    /// May call only `POST /v3/join`.
    Join,
    /// Enrollment authorized to receive control-plane credentials.
    JoinControlPlane,
    Custom(String),
    /// (1.1.0) Scope `infrastructure` (v2.md §4): machines, worker invites, volume answers.
    Infrastructure,
    /// (1.2.3) Scope `billing`: quotas, the usage webhook's status, the app list, stop, start.
    Billing,
}

impl Role {
    /// The `token.role` column value. A 1.1.0 token keeps the 1.0.0 role name of its scope
    /// here (`join-as-worker` -> `join`, `join-as-controller` -> `join-control-plane`), so the
    /// enrolment rules read it unchanged; its v2 scope is the `token.scope` column.
    pub fn as_str(&self) -> &str {
        match self {
            Role::Admin => "admin",
            Role::Read => "read",
            Role::Join => "join",
            Role::JoinControlPlane => "join-control-plane",
            Role::Custom(s) => s,
            Role::Deploy => "deploy",
            Role::Infrastructure => "infrastructure",
            Role::Billing => "billing",
        }
    }
    pub fn parse(s: &str) -> Role {
        match s {
            "admin" => Role::Admin,
            "read" => Role::Read,
            "join" => Role::Join,
            "join-control-plane" => Role::JoinControlPlane,
            "deploy" => Role::Deploy,
            "infrastructure" => Role::Infrastructure,
            "billing" => Role::Billing,
            other => Role::Custom(other.to_string()),
        }
    }

    /// The role column of a token issued with a v2 scope.
    pub fn of_scope(scope: crate::v2::wire::Scope) -> Role {
        use crate::v2::wire::Scope;
        match scope {
            Scope::Admin => Role::Admin,
            Scope::Read => Role::Read,
            Scope::Deploy => Role::Deploy,
            Scope::Infrastructure => Role::Infrastructure,
            Scope::JoinAsWorker => Role::Join,
            Scope::JoinAsController => Role::JoinControlPlane,
            Scope::Billing => Role::Billing,
        }
    }

    /// The v2 scope of a built-in role; custom roles (removed in 1.1.0) have none.
    pub fn scope(&self) -> Option<crate::v2::wire::Scope> {
        use crate::v2::wire::Scope;
        match self {
            Role::Admin => Some(Scope::Admin),
            Role::Read => Some(Scope::Read),
            Role::Deploy => Some(Scope::Deploy),
            Role::Infrastructure => Some(Scope::Infrastructure),
            Role::Join => Some(Scope::JoinAsWorker),
            Role::JoinControlPlane => Some(Scope::JoinAsController),
            Role::Billing => Some(Scope::Billing),
            Role::Custom(_) => None,
        }
    }

    pub fn is_join(&self) -> bool {
        matches!(self, Self::Join | Self::JoinControlPlane)
    }
}

/// An authenticated caller.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Principal {
    /// Admin API bearer token.
    Token { id: TokenId, role: Role },
    /// Unix socket caller (root): admin.
    Local,
}

impl Principal {
    /// (1.2.5) The id of the cluster link that calls: a link is a [`Principal::Token`] with the
    /// id of its token row (`state::links`), which no API key has.
    pub fn link(&self) -> Option<&str> {
        match self {
            Principal::Token { id, .. } if id.0.starts_with(crate::state::links::ID_PREFIX) => {
                Some(&id.0)
            }
            _ => None,
        }
    }
}

/// The single-use join token of the first controller, for `PutToken`. Nobody presents its
/// bearer, so that is not kept.
pub struct NewToken {
    pub id: TokenId,
    pub hash: Vec<u8>,
}

pub(crate) fn random_bytes<const N: usize>() -> [u8; N] {
    let mut out = [0u8; N];
    // SystemRandom fails only when the OS RNG is unavailable; that is not recoverable and
    // must not yield a predictable key, so fall back to a fresh attempt and then abort.
    if SystemRandom::new().fill(&mut out).is_err() && SystemRandom::new().fill(&mut out).is_err() {
        tracing::error!("the operating system random number generator failed");
        std::process::abort();
    }
    out
}

/// Generates a token id and secret.
pub fn generate_token() -> NewToken {
    let id = TokenId(format!("tok_{}", hex::encode(random_bytes::<6>())));
    let secret = base64::engine::general_purpose::URL_SAFE_NO_PAD.encode(random_bytes::<32>());
    let bearer = format!("nca_{}_{}", id.0, secret);
    let hash = hash_token(&bearer);
    NewToken { id, hash }
}

/// SHA-256 of the bearer secret (the whole bearer string, id included).
pub fn hash_token(bearer: &str) -> Vec<u8> {
    aws_lc_rs::digest::digest(&aws_lc_rs::digest::SHA256, bearer.as_bytes())
        .as_ref()
        .to_vec()
}

/// The token id inside a bearer string `nca_<id>_<secret>` (`Authorization: Bearer` prefix
/// optional).
pub fn token_id(bearer: &str) -> Result<TokenId> {
    let bearer = bearer.trim();
    let bearer = bearer.strip_prefix("Bearer ").unwrap_or(bearer).trim();
    let rest = bearer
        .strip_prefix("nca_")
        .ok_or_else(|| Error::unauthenticated("malformed token"))?;
    // `nca_tok_<hex>_<secret>`: the secret is base64url and may itself contain `_`, so the
    // id ends at the first `_` after `tok_` (the hex part never contains one).
    let hex_and_secret = rest
        .strip_prefix("tok_")
        .ok_or_else(|| Error::unauthenticated("malformed token"))?;
    let (hex, secret) = hex_and_secret
        .split_once('_')
        .ok_or_else(|| Error::unauthenticated("malformed token"))?;
    if hex.is_empty()
        || hex.len() > 60
        || !hex.bytes().all(|b| b.is_ascii_hexdigit())
        || secret.is_empty()
        || secret.len() > 128
    {
        return Err(Error::unauthenticated("malformed token"));
    }
    Ok(TokenId(format!("tok_{hex}")))
}

/// Constant-time equality.
pub fn ct_eq(a: &[u8], b: &[u8]) -> bool {
    if a.len() != b.len() {
        return false;
    }
    a.iter().zip(b).fold(0u8, |acc, (x, y)| acc | (x ^ y)) == 0
}

/// Looks a bearer up and checks its hash; no expiry or use check. A token still waiting for
/// its confirmation (v2.md §11.6, `state = inactive`) is not usable. Accepts a 1.0.0 bearer
/// `nca_tok_<id>_<secret>` (row `tok_<id>`, or `<id>` for a join bearer issued by 1.1.0) and a
/// 1.1.0 `nca_v1` key.
pub(crate) fn lookup_bearer(
    state: &crate::state::StateReader,
    bearer: &str,
) -> Result<(TokenId, crate::state::TokenRow)> {
    let bearer = raw_bearer(bearer);
    if bearer.starts_with(keys::KEY_PREFIX) {
        return keys::lookup_key(state, bearer);
    }
    for id in keys::bearer_row_ids(bearer)? {
        let Some(record) = state.token_record(&id)? else {
            continue;
        };
        if record.state != TokenState::Active {
            return Err(Error::unauthenticated("unknown or revoked token"));
        }
        let row = record.row();
        check_bearer_hash(bearer, &row)?;
        return Ok((id, row));
    }
    Err(Error::unauthenticated("unknown or revoked token"))
}

fn raw_bearer(bearer: &str) -> &str {
    let bearer = bearer.trim();
    bearer.strip_prefix("Bearer ").unwrap_or(bearer).trim()
}

fn check_bearer_hash(bearer: &str, row: &crate::state::TokenRow) -> Result<()> {
    if !ct_eq(&row.hash, &hash_token(bearer)) {
        return Err(Error::unauthenticated("unknown or revoked token"));
    }
    Ok(())
}

fn check_bearer_lifetime(row: &crate::state::TokenRow, now: Millis) -> Result<()> {
    if row.expires_at.is_some_and(|at| at <= now) {
        return Err(Error::unauthenticated("token expired"));
    }
    if row.uses_left == Some(0) {
        return Err(Error::unauthenticated("token has no uses left"));
    }
    Ok(())
}

/// Authenticate an ordinary admin request. A join envelope can establish only the
/// restricted join principal, so authorization rejects it on non-enrollment routes.
pub(crate) fn verify_admin_bearer(
    state: &crate::state::StateReader,
    ca: &Ca,
    bearer: &str,
    now: Millis,
) -> Result<Principal> {
    let envelope = bearer
        .starts_with(JOIN_PREFIX)
        .then(|| JoinToken::decode(bearer))
        .transpose()
        .map_err(|_| Error::unauthenticated("malformed join token"))?;
    let raw = envelope
        .as_ref()
        .map_or(bearer, |token| token.bearer.as_str());
    let (id, row) = lookup_bearer(state, raw)?;
    let role = Role::parse(&row.role);
    if let Some(token) = envelope {
        if !role.is_join() || !token.ca_fingerprint.eq_ignore_ascii_case(&ca.fingerprint()) {
            return Err(Error::unauthenticated("invalid join token"));
        }
    }
    check_bearer_lifetime(&row, now)?;
    Ok(Principal::Token { id, role })
}

/// What a join token carries besides its secret: the CA fingerprint to pin and where to dial.
#[derive(Clone, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct JoinToken {
    pub bearer: String,
    /// SHA-256 of the CA certificate DER, hex.
    pub ca_fingerprint: String,
    pub peers: Vec<std::net::SocketAddr>,
}

impl std::fmt::Debug for JoinToken {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("JoinToken")
            .field("ca_fingerprint", &self.ca_fingerprint)
            .field("peers", &self.peers)
            .finish()
    }
}

const JOIN_PREFIX: &str = "ncaj_";
/// Bound on a decoded join token (it holds a bearer, a fingerprint and a few addresses).
const JOIN_TOKEN_MAX: usize = 16 * 1024;

impl JoinToken {
    /// Base64url of the JSON, prefixed `ncaj_`.
    pub fn encode(&self) -> String {
        let json = serde_json::to_vec(self).unwrap_or_default();
        format!(
            "{JOIN_PREFIX}{}",
            base64::engine::general_purpose::URL_SAFE_NO_PAD.encode(json)
        )
    }
    pub fn decode(s: &str) -> Result<JoinToken> {
        let s = s.trim();
        if s.len() > JOIN_TOKEN_MAX {
            return Err(Error::invalid("join token too long"));
        }
        let body = s
            .strip_prefix(JOIN_PREFIX)
            .ok_or_else(|| Error::invalid("not a join token (expected ncaj_...)"))?;
        let json = base64::engine::general_purpose::URL_SAFE_NO_PAD
            .decode(body)
            .map_err(|_| Error::invalid("malformed join token"))?;
        let t: JoinToken =
            serde_json::from_slice(&json).map_err(|_| Error::invalid("malformed join token"))?;
        if t.ca_fingerprint.len() != 64 || hex::decode(&t.ca_fingerprint).is_err() {
            return Err(Error::invalid("join token has a bad CA fingerprint"));
        }
        token_id(&t.bearer).map_err(|_| Error::invalid("join token has a bad bearer"))?;
        Ok(t)
    }
}

/// Workers hold the CA certificates. Cluster signing and vault secrets
/// are provisioned only to a machine explicitly enrolled for the control plane.
#[derive(Clone)]
pub struct ClusterKeys {
    pub ca: Ca,
    pub worker_ca: Ca,
    pub data_key: Option<DataKey>,
}

impl ClusterKeys {
    pub fn vault_key(&self) -> Result<&DataKey> {
        self.data_key
            .as_ref()
            .ok_or_else(|| Error::forbidden("the worker has no control-plane vault key"))
    }
}

/// The cluster CA (`rcgen`).
#[derive(Clone)]
pub struct Ca {
    pub cert_pem: String,
    pub key_pem: String,
}

fn rcgen_err(e: rcgen::Error) -> Error {
    Error::internal(format!("certificate: {e}"))
}

fn first_cert_der(pem: &str) -> Result<CertificateDer<'static>> {
    CertificateDer::pem_slice_iter(pem.as_bytes())
        .next()
        .ok_or_else(|| Error::invalid("no certificate in PEM"))?
        .map_err(|_| Error::invalid("bad certificate PEM"))
}

/// SHA-256 of a DER certificate, lower-case hex.
pub fn fingerprint_der(der: &[u8]) -> String {
    hex::encode(aws_lc_rs::digest::digest(&aws_lc_rs::digest::SHA256, der).as_ref())
}

impl Ca {
    pub fn generate(cluster_name: &str) -> Result<Ca> {
        let key = rcgen::KeyPair::generate().map_err(rcgen_err)?;
        let mut params = rcgen::CertificateParams::new(Vec::<String>::new()).map_err(rcgen_err)?;
        params.distinguished_name.push(
            rcgen::DnType::CommonName,
            format!("nca cluster CA {cluster_name}"),
        );
        params.is_ca = rcgen::IsCa::Ca(rcgen::BasicConstraints::Constrained(0));
        params.key_usages = vec![
            rcgen::KeyUsagePurpose::KeyCertSign,
            rcgen::KeyUsagePurpose::CrlSign,
            rcgen::KeyUsagePurpose::DigitalSignature,
        ];
        let cert = params.self_signed(&key).map_err(rcgen_err)?;
        Ok(Ca {
            cert_pem: cert.pem(),
            key_pem: key.serialize_pem(),
        })
    }
    pub fn fingerprint(&self) -> String {
        match first_cert_der(&self.cert_pem) {
            Ok(der) => fingerprint_der(der.as_ref()),
            Err(_) => String::new(),
        }
    }
    /// Issues a machine certificate whose subject names the machine id; used for both
    /// server and client auth on the peer API.
    pub fn issue(&self, id: MachineId, sans: &[std::net::IpAddr]) -> Result<MachineCert> {
        let ca_key = rcgen::KeyPair::from_pem(&self.key_pem).map_err(rcgen_err)?;
        let issuer = rcgen::Issuer::from_ca_cert_pem(&self.cert_pem, ca_key).map_err(rcgen_err)?;
        let key =
            rcgen::KeyPair::generate_for(&rcgen::PKCS_ECDSA_P256_SHA256).map_err(rcgen_err)?;
        let cert = machine_params(id, sans, true)?
            .signed_by(&key, &issuer)
            .map_err(rcgen_err)?;
        Ok(MachineCert {
            cert_pem: cert.pem(),
            key_pem: key.serialize_pem(),
        })
    }

    pub(crate) fn issue_csr(
        &self,
        id: MachineId,
        sans: &[std::net::IpAddr],
        control: bool,
        csr: &str,
    ) -> Result<String> {
        let ca_key = rcgen::KeyPair::from_pem(&self.key_pem).map_err(rcgen_err)?;
        let issuer = rcgen::Issuer::from_ca_cert_pem(&self.cert_pem, ca_key).map_err(rcgen_err)?;
        let mut request = parse_machine_csr(csr)?;
        request.params = machine_params(id, sans, control)?;
        Ok(request.signed_by(&issuer).map_err(rcgen_err)?.pem())
    }
}

fn machine_params(
    id: MachineId,
    sans: &[std::net::IpAddr],
    control: bool,
) -> Result<rcgen::CertificateParams> {
    let mut params =
        rcgen::CertificateParams::new(vec![PEER_SERVER_NAME.to_string(), format!("m{id}.nca")])
            .map_err(rcgen_err)?;
    for ip in sans {
        params
            .subject_alt_names
            .push(rcgen::SanType::IpAddress(*ip));
    }
    params
        .distinguished_name
        .push(rcgen::DnType::CommonName, id.to_string());
    if control {
        params
            .distinguished_name
            .push(rcgen::DnType::OrganizationalUnitName, "nca control plane");
    }
    params.is_ca = rcgen::IsCa::ExplicitNoCa;
    params.key_usages = vec![
        rcgen::KeyUsagePurpose::DigitalSignature,
        rcgen::KeyUsagePurpose::KeyEncipherment,
    ];
    params.extended_key_usages = vec![
        rcgen::ExtendedKeyUsagePurpose::ServerAuth,
        rcgen::ExtendedKeyUsagePurpose::ClientAuth,
    ];
    let mut serial = [0u8; 16];
    serial.copy_from_slice(&random_bytes::<16>());
    serial[0] &= 0x7f;
    params.serial_number = Some(rcgen::SerialNumber::from_slice(&serial));
    // RFC 5280 4.2.1.1: a certificate not self-signed carries the Authority Key Identifier.
    // Strict verifiers (Python 3.13+ sets VERIFY_X509_STRICT by default) reject a leaf
    // without it, so the SDK and any `ssl.create_default_context()` client could not
    // talk to the admin API on port 7400.
    params.use_authority_key_identifier_extension = true;
    Ok(params)
}

pub(crate) fn machine_key() -> Result<String> {
    Ok(rcgen::KeyPair::generate_for(&rcgen::PKCS_ECDSA_P256_SHA256)
        .map_err(rcgen_err)?
        .serialize_pem())
}

pub(crate) fn machine_csr(private_key: &str) -> Result<String> {
    let key = rcgen::KeyPair::from_pem(private_key).map_err(rcgen_err)?;
    rcgen::CertificateParams::new(Vec::<String>::new())
        .map_err(rcgen_err)?
        .serialize_request(&key)
        .map_err(rcgen_err)?
        .pem()
        .map_err(rcgen_err)
}

fn parse_machine_csr(csr: &str) -> Result<rcgen::CertificateSigningRequestParams> {
    let request = rcgen::CertificateSigningRequestParams::from_pem(csr)
        .map_err(|_| Error::invalid("invalid machine certificate request"))?;
    let algorithm = request.public_key.algorithm();
    if algorithm != &rcgen::PKCS_ECDSA_P256_SHA256 && algorithm != &rcgen::PKCS_ECDSA_P384_SHA384 {
        return Err(Error::invalid(
            "machine certificate request requires a P-256 or P-384 key",
        ));
    }
    Ok(request)
}

pub(crate) fn csr_key_id(csr: &str) -> Result<String> {
    Ok(fingerprint_der(
        &parse_machine_csr(csr)?.public_key.subject_public_key_info(),
    ))
}

#[derive(Clone)]
pub struct MachineCert {
    pub cert_pem: String,
    pub key_pem: String,
}

impl MachineCert {
    pub(crate) fn key_id(&self) -> Result<String> {
        Ok(machine_subject(&parse_machine_cert(
            first_cert_der(&self.cert_pem)?.as_ref(),
        )?)?
        .2)
    }
}

/// The machine's identity once enrolled.
#[derive(Clone)]
pub struct Identity {
    pub machine: MachineId,
    pub install_id: uuid::Uuid,
    pub cluster: uuid::Uuid,
    pub cert: MachineCert,
    pub keys: ClusterKeys,
    /// (1.1.0) Extra subject alternative names of this controller's admin certificate
    /// (v2.md §3.4): the cluster-wide list, the machine's own `--admin-san` and the admin
    /// listener's bound IP, as stored in `local.db` at `nca setup` / `nca join`. The advertise
    /// IP and the machine's addresses come from its peer certificate. Empty on workers.
    pub admin_sans: Vec<String>,
}

impl Identity {
    pub fn control_plane(&self) -> bool {
        self.keys.data_key.is_some()
    }
}

/// rustls configs for the TLS listener (admin API: optional client cert; peer API: cluster
/// client cert required) and for dialling peers.
#[derive(Clone)]
pub struct PeerTls {
    pub server: Arc<rustls::ServerConfig>,
    /// The same for a caller that offers only an old key exchange while the cluster requires
    /// the new one: it refuses every machine.
    clients: Arc<rustls::ServerConfig>,
    /// Connections to voters verify against the private control-plane CA only.
    pub client: Arc<rustls::ClientConfig>,
    /// Directed workload RPCs may also use worker server certificates.
    pub member_client: Arc<rustls::ClientConfig>,
    /// The control-plane CA certificate: only a client certificate it signed is a controller.
    control_ca: CertificateDer<'static>,
}

/// The cryptography of every TLS connection, both ways. It offers X25519MLKEM768 first, the key
/// exchange that a future quantum computer can't open either, and the usual ones after it.
pub(crate) fn provider() -> Arc<rustls::crypto::CryptoProvider> {
    Arc::new(rustls::crypto::aws_lc_rs::default_provider())
}

/// The key exchange that machines require of each other once all of them know it.
const QUANTUM_SAFE: rustls::NamedGroup = rustls::NamedGroup::X25519MLKEM768;
static REQUIRE_QUANTUM_SAFE: AtomicBool = AtomicBool::new(false);

/// (1.2.6) From now on a machine is refused that doesn't offer [`QUANTUM_SAFE`]. Every machine
/// of the cluster has run a version that does before its secret exists (`state::pairs`), and the
/// secret never goes away. Only `update::accept` calls this.
pub(crate) fn require_quantum_safe() {
    if !REQUIRE_QUANTUM_SAFE.swap(true, Ordering::Relaxed) {
        tracing::info!(
            "connections between machines require the key exchange against quantum computers"
        );
    }
}

pub(crate) fn quantum_safe_required() -> bool {
    REQUIRE_QUANTUM_SAFE.load(Ordering::Relaxed)
}

/// Refuses a finished handshake with another machine whose keys a quantum computer could compute
/// from what was sent. Asked before the first byte of a request.
pub(crate) fn check_exchange(connection: &rustls::CommonState) -> Result<()> {
    let safe = connection
        .negotiated_key_exchange_group()
        .is_some_and(|group| group.name() == QUANTUM_SAFE);
    if safe || !quantum_safe_required() {
        return Ok(());
    }
    Err(Error::unavailable(format!(
        "the other machine offers only an old key exchange: it runs nca older than {}",
        crate::state::SINCE_126
    )))
}

/// Refuses every client certificate, so a machine is refused in the handshake while the command
/// line and the SDKs, which show none, get in.
#[derive(Debug)]
struct NoMachine(Arc<rustls::crypto::CryptoProvider>);

impl rustls::server::danger::ClientCertVerifier for NoMachine {
    fn client_auth_mandatory(&self) -> bool {
        false
    }

    fn root_hint_subjects(&self) -> &[rustls::DistinguishedName] {
        &[]
    }

    fn verify_client_cert(
        &self,
        _: &CertificateDer<'_>,
        _: &[CertificateDer<'_>],
        _: UnixTime,
    ) -> std::result::Result<rustls::server::danger::ClientCertVerified, rustls::Error> {
        Err(rustls::CertificateError::ApplicationVerificationFailure.into())
    }

    fn verify_tls12_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &rustls::DigitallySignedStruct,
    ) -> std::result::Result<rustls::client::danger::HandshakeSignatureValid, rustls::Error> {
        let algorithms = &self.0.signature_verification_algorithms;
        rustls::crypto::verify_tls12_signature(message, cert, dss, algorithms)
    }

    fn verify_tls13_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &rustls::DigitallySignedStruct,
    ) -> std::result::Result<rustls::client::danger::HandshakeSignatureValid, rustls::Error> {
        let algorithms = &self.0.signature_verification_algorithms;
        rustls::crypto::verify_tls13_signature(message, cert, dss, algorithms)
    }

    fn supported_verify_schemes(&self) -> Vec<rustls::SignatureScheme> {
        self.0.signature_verification_algorithms.supported_schemes()
    }
}

/// Whether a failed handshake is one that [`NoMachine`] refused.
pub(crate) fn refused_machine(e: &std::io::Error) -> bool {
    use rustls::{CertificateError, Error};
    matches!(
        e.get_ref().and_then(|e| e.downcast_ref()),
        Some(Error::InvalidCertificate(
            CertificateError::ApplicationVerificationFailure
        ))
    )
}

fn tls_err(e: impl std::fmt::Display) -> Error {
    Error::internal(format!("tls: {e}"))
}

impl PeerTls {
    pub fn new(identity: &Identity) -> Result<PeerTls> {
        let ca_der = first_cert_der(&identity.keys.ca.cert_pem)?;
        let worker_ca_der = first_cert_der(&identity.keys.worker_ca.cert_pem)?;
        let mut roots = rustls::RootCertStore::empty();
        roots.add(ca_der.clone()).map_err(tls_err)?;
        let control_ca = ca_der.clone();
        let control_roots = Arc::new(roots.clone());
        roots.add(worker_ca_der.clone()).map_err(tls_err)?;
        let roots = Arc::new(roots);
        let leaf = first_cert_der(&identity.cert.cert_pem)?;
        // The CA goes in the chain too: a joiner pins it by fingerprint.
        let chain = vec![
            leaf,
            if identity.control_plane() {
                ca_der
            } else {
                worker_ca_der
            },
        ];
        let key = PrivateKeyDer::from_pem_slice(identity.cert.key_pem.as_bytes())
            .map_err(|_| Error::invalid("bad machine key PEM"))?;

        // Peer routes require a verified client certificate; the admin API on the same port
        // does not, so the verifier accepts anonymous clients and the router checks.
        let client_verifier =
            rustls::server::WebPkiClientVerifier::builder_with_provider(roots.clone(), provider())
                .allow_unauthenticated()
                .build()
                .map_err(tls_err)?;
        // (1.1.0) A controller presents its admin certificate to admin clients and its
        // machine certificate to peers that name it (v2.md §3.4, `admin_cert`).
        let resolver = if identity.control_plane() && !identity.keys.ca.key_pem.is_empty() {
            let resolver =
                admin_cert::AdminCertResolver::new(identity, chain.clone(), key.clone_key())?;
            Some(Arc::new(resolver))
        } else {
            None
        };
        // Each has its own memory of sessions, so one that a machine opened with the first can't
        // be resumed with the second.
        let server = |verifier: Arc<dyn rustls::server::danger::ClientCertVerifier>| {
            let builder = rustls::ServerConfig::builder_with_provider(provider())
                .with_safe_default_protocol_versions()
                .map_err(tls_err)?
                .with_client_cert_verifier(verifier);
            let mut server = match &resolver {
                Some(resolver) => builder.with_cert_resolver(resolver.clone()),
                None => builder
                    .with_single_cert(chain.clone(), key.clone_key())
                    .map_err(tls_err)?,
            };
            server.alpn_protocols = vec![b"http/1.1".to_vec()];
            Ok::<_, Error>(Arc::new(server))
        };

        let client = |roots| -> Result<Arc<rustls::ClientConfig>> {
            let mut cfg = rustls::ClientConfig::builder_with_provider(provider())
                .with_safe_default_protocol_versions()
                .map_err(tls_err)?
                .with_root_certificates(roots)
                .with_client_auth_cert(chain.clone(), key.clone_key())
                .map_err(tls_err)?;
            cfg.alpn_protocols = vec![b"http/1.1".to_vec()];
            Ok(Arc::new(cfg))
        };
        Ok(PeerTls {
            server: server(client_verifier)?,
            clients: server(Arc::new(NoMachine(provider())))?,
            client: client(control_roots)?,
            member_client: client(roots)?,
            control_ca,
        })
    }

    /// The configuration for a caller, by the first message it sent. `None` refuses it: it calls
    /// us as a machine, and offers only a key exchange that machines no longer accept.
    pub(crate) fn server_for(
        &self,
        hello: &rustls::server::ClientHello<'_>,
    ) -> Option<&Arc<rustls::ServerConfig>> {
        let offered = hello
            .named_groups()
            .is_some_and(|groups| groups.contains(&QUANTUM_SAFE));
        if offered || !quantum_safe_required() {
            return Some(&self.server);
        }
        let machine = hello
            .server_name()
            .is_some_and(|name| name == PEER_SERVER_NAME || name.ends_with(".nca"));
        (!machine).then_some(&self.clients)
    }

    /// Machine id, control-plane role and public-key fingerprint of a client certificate
    /// that [`PeerTls::server`] verified. That verifier trusts both CAs, so the control unit
    /// alone does not make a controller: the certificate must also carry the control-plane
    /// CA's signature. The signature is checked against that CA's key, not matched by issuer
    /// name, so a chain through the worker CA cannot borrow the control CA's name. Once per
    /// connection, and only for a certificate with the unit.
    pub(crate) fn peer_identity(&self, cert_der: &[u8]) -> Result<(MachineId, bool, String)> {
        let cert = parse_machine_cert(cert_der)?;
        let (id, unit, key_id) = machine_subject(&cert)?;
        let control = unit
            && x509_parser::parse_x509_certificate(self.control_ca.as_ref())
                .is_ok_and(|(_, ca)| cert.verify_signature(Some(ca.public_key())).is_ok());
        Ok((id, control, key_id))
    }
}

fn parse_machine_cert(cert_der: &[u8]) -> Result<x509_parser::certificate::X509Certificate<'_>> {
    x509_parser::parse_x509_certificate(cert_der)
        .map(|(_, cert)| cert)
        .map_err(|_| Error::unauthenticated("bad peer certificate"))
}

/// Machine id, whether the subject carries the control-plane unit, and the public-key
/// fingerprint. The unit is the controller role only with [`PeerTls::peer_identity`]'s check.
fn machine_subject(
    cert: &x509_parser::certificate::X509Certificate<'_>,
) -> Result<(MachineId, bool, String)> {
    let cn = cert
        .subject()
        .iter_common_name()
        .next()
        .and_then(|cn| cn.as_str().ok())
        .ok_or_else(|| Error::unauthenticated("peer certificate names no machine"))?;
    let id = cn
        .parse()
        .map_err(|_| Error::unauthenticated("peer certificate names no machine"))?;
    let unit = cert
        .subject()
        .iter_organizational_unit()
        .any(|value| value.as_str().ok() == Some("nca control plane"));
    Ok((id, unit, fingerprint_der(cert.public_key().raw)))
}

/// Client config for a joiner: no client certificate, and the server chain must contain the
/// CA whose SHA-256 is `ca_fingerprint` and be signed by it.
pub fn pinned_client_config(ca_fingerprint: &str) -> Result<Arc<rustls::ClientConfig>> {
    let verifier = Arc::new(PinnedCa {
        fingerprint: ca_fingerprint.to_ascii_lowercase(),
        provider: provider(),
    });
    let mut client = rustls::ClientConfig::builder_with_provider(provider())
        .with_safe_default_protocol_versions()
        .map_err(tls_err)?
        .dangerous()
        .with_custom_certificate_verifier(verifier)
        .with_no_client_auth();
    client.alpn_protocols = vec![b"http/1.1".to_vec()];
    Ok(Arc::new(client))
}

#[derive(Debug)]
struct PinnedCa {
    fingerprint: String,
    provider: Arc<rustls::crypto::CryptoProvider>,
}

impl rustls::client::danger::ServerCertVerifier for PinnedCa {
    fn verify_server_cert(
        &self,
        end_entity: &CertificateDer<'_>,
        intermediates: &[CertificateDer<'_>],
        server_name: &ServerName<'_>,
        ocsp_response: &[u8],
        now: UnixTime,
    ) -> std::result::Result<rustls::client::danger::ServerCertVerified, rustls::Error> {
        let ca = intermediates
            .iter()
            .find(|c| {
                ct_eq(
                    fingerprint_der(c.as_ref()).as_bytes(),
                    self.fingerprint.as_bytes(),
                )
            })
            .ok_or(rustls::Error::InvalidCertificate(
                rustls::CertificateError::UnknownIssuer,
            ))?;
        let mut roots = rustls::RootCertStore::empty();
        roots.add(ca.clone().into_owned()).map_err(|_| {
            rustls::Error::InvalidCertificate(rustls::CertificateError::BadEncoding)
        })?;
        let inner = rustls::client::WebPkiServerVerifier::builder_with_provider(
            Arc::new(roots),
            self.provider.clone(),
        )
        .build()
        .map_err(|e| rustls::Error::General(e.to_string()))?;
        inner.verify_server_cert(end_entity, &[], server_name, ocsp_response, now)
    }
    fn verify_tls12_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &rustls::DigitallySignedStruct,
    ) -> std::result::Result<rustls::client::danger::HandshakeSignatureValid, rustls::Error> {
        rustls::crypto::verify_tls12_signature(
            message,
            cert,
            dss,
            &self.provider.signature_verification_algorithms,
        )
    }
    fn verify_tls13_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &rustls::DigitallySignedStruct,
    ) -> std::result::Result<rustls::client::danger::HandshakeSignatureValid, rustls::Error> {
        rustls::crypto::verify_tls13_signature(
            message,
            cert,
            dss,
            &self.provider.signature_verification_algorithms,
        )
    }
    fn supported_verify_schemes(&self) -> Vec<rustls::SignatureScheme> {
        self.provider
            .signature_verification_algorithms
            .supported_schemes()
    }
}

/// 32-byte data key; AES-256-GCM, random 96-bit nonce prefixed to the ciphertext.
#[derive(Clone)]
pub struct DataKey(pub [u8; 32]);

impl std::fmt::Debug for DataKey {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("DataKey(..)")
    }
}

const NONCE_LEN: usize = 12;

impl DataKey {
    pub fn generate() -> DataKey {
        DataKey(random_bytes::<32>())
    }
    fn key(&self) -> Result<aws_lc_rs::aead::LessSafeKey> {
        let unbound = aws_lc_rs::aead::UnboundKey::new(&aws_lc_rs::aead::AES_256_GCM, &self.0)
            .map_err(|_| Error::internal("data key rejected"))?;
        Ok(aws_lc_rs::aead::LessSafeKey::new(unbound))
    }
    pub fn seal(&self, plaintext: &[u8]) -> Result<Vec<u8>> {
        let nonce_bytes = random_bytes::<NONCE_LEN>();
        let nonce = aws_lc_rs::aead::Nonce::assume_unique_for_key(nonce_bytes);
        let mut buf = plaintext.to_vec();
        self.key()?
            .seal_in_place_append_tag(nonce, aws_lc_rs::aead::Aad::empty(), &mut buf)
            .map_err(|_| Error::internal("seal failed"))?;
        let mut out = Vec::with_capacity(NONCE_LEN + buf.len());
        out.extend_from_slice(&nonce_bytes);
        out.extend_from_slice(&buf);
        Ok(out)
    }
    pub fn open(&self, ciphertext: &[u8]) -> Result<Vec<u8>> {
        if ciphertext.len() < NONCE_LEN + aws_lc_rs::aead::AES_256_GCM.tag_len() {
            return Err(Error::invalid("sealed value too short"));
        }
        let (nonce_bytes, body) = ciphertext.split_at(NONCE_LEN);
        let mut n = [0u8; NONCE_LEN];
        n.copy_from_slice(nonce_bytes);
        let nonce = aws_lc_rs::aead::Nonce::assume_unique_for_key(n);
        let mut buf = body.to_vec();
        let plain = self
            .key()?
            .open_in_place(nonce, aws_lc_rs::aead::Aad::empty(), &mut buf)
            .map_err(|_| Error::invalid("sealed value does not open with the data key"))?;
        Ok(plain.to_vec())
    }
}

/// The key of the wire tests' packet framing (`swim::encode`).
#[cfg(feature = "integration-faults")]
#[derive(Clone)]
pub struct GossipKey(pub [u8; 32]);

#[cfg(feature = "integration-faults")]
impl std::fmt::Debug for GossipKey {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("GossipKey(..)")
    }
}

#[cfg(feature = "integration-faults")]
impl GossipKey {
    pub fn generate() -> GossipKey {
        GossipKey(random_bytes::<32>())
    }
    /// 32-byte tag.
    pub fn sign(&self, packet: &[u8]) -> [u8; 32] {
        let key = aws_lc_rs::hmac::Key::new(aws_lc_rs::hmac::HMAC_SHA256, &self.0);
        let tag = aws_lc_rs::hmac::sign(&key, packet);
        let mut out = [0u8; 32];
        out.copy_from_slice(tag.as_ref());
        out
    }
    pub fn verify(&self, packet: &[u8], tag: &[u8]) -> bool {
        let key = aws_lc_rs::hmac::Key::new(aws_lc_rs::hmac::HMAC_SHA256, &self.0);
        aws_lc_rs::hmac::verify(&key, packet, tag).is_ok()
    }
}

/// 32 raw bytes from base64 (keys in `JoinResponse` and `local.db`).
pub(crate) fn key32_from_b64(s: &str) -> Result<[u8; 32]> {
    let v = base64::engine::general_purpose::STANDARD
        .decode(s.trim())
        .map(Zeroizing::new)
        .map_err(|_| Error::invalid("bad key encoding"))?;
    <[u8; 32]>::try_from(v.as_slice()).map_err(|_| Error::invalid("key is not 32 bytes"))
}

pub(crate) fn b64(bytes: &[u8]) -> String {
    base64::engine::general_purpose::STANDARD.encode(bytes)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_the_control_plane_ca_grants_the_controller_role() {
        // Both CAs under one name: the role must not depend on the issuer name.
        let keys = ClusterKeys {
            ca: Ca::generate("c").unwrap(),
            worker_ca: Ca::generate("c").unwrap(),
            data_key: None,
        };
        let tls = PeerTls::new(&Identity {
            machine: MachineId(1),
            install_id: uuid::Uuid::nil(),
            cluster: uuid::Uuid::nil(),
            cert: keys.ca.issue(MachineId(1), &[]).unwrap(),
            keys: keys.clone(),
            admin_sans: Vec::new(),
        })
        .unwrap();
        let identity = |pem: &str| {
            tls.peer_identity(first_cert_der(pem).unwrap().as_ref())
                .unwrap()
        };
        // `Ca::issue` always writes the control unit.
        let controller = keys.ca.issue(MachineId(2), &[]).unwrap().cert_pem;
        assert_eq!(identity(&controller).0, MachineId(2));
        assert!(identity(&controller).1);
        let forged = keys.worker_ca.issue(MachineId(2), &[]).unwrap().cert_pem;
        assert_eq!(identity(&forged).0, MachineId(2));
        assert!(!identity(&forged).1);
        let csr = machine_csr(&machine_key().unwrap()).unwrap();
        let worker = keys
            .worker_ca
            .issue_csr(MachineId(3), &[], false, &csr)
            .unwrap();
        assert_eq!(identity(&worker).0, MachineId(3));
        assert!(!identity(&worker).1);
    }
}
