//! (1.2.6) TLS with visitors: the certificate by the name asked for, sessions that a visitor
//! resumes, and the certificate authority's check on port 443 (`acme-tls/1`, RFC 8737).

use super::clock;
use super::table;
use aws_lc_rs::aead::{AES_256_GCM, Aad, NONCE_LEN, Nonce, RandomizedNonceKey};
use rustls::crypto::{CryptoProvider, aws_lc_rs as provider};
use rustls::pki_types::{CertificateDer, PrivateKeyDer, PrivatePkcs8KeyDer, pem::PemObject};
use rustls::server::{ClientHello, NoServerSessionStorage, ProducesTickets, ResolvesServerCert};
use rustls::sign::CertifiedKey;
use std::sync::{Arc, LazyLock, RwLock};

pub const ACME_TLS: &[u8] = b"acme-tls/1";
pub const HTTP2: &[u8] = b"h2";

static PROVIDER: LazyLock<Arc<CryptoProvider>> = LazyLock::new(|| {
    Arc::new(CryptoProvider {
        kx_groups: vec![
            provider::kx_group::X25519MLKEM768,
            provider::kx_group::X25519,
            provider::kx_group::SECP256R1,
            provider::kx_group::SECP384R1,
        ],
        ..provider::default_provider()
    })
});

/// Reads a chain and its key, or says why they can't be served. Never with a part of the key.
pub fn certified(chain: &str, key: &str) -> Result<Arc<CertifiedKey>, String> {
    let chain: Vec<_> = CertificateDer::pem_slice_iter(chain.as_bytes())
        .collect::<Result<_, _>>()
        .map_err(|_| "the chain is not PEM".to_string())?;
    if chain.is_empty() {
        return Err("the chain has no certificate".into());
    }
    let key = PrivateKeyDer::from_pem_slice(key.as_bytes())
        .map_err(|_| "the key is not PEM".to_string())?;
    CertifiedKey::from_der(chain, key, &PROVIDER)
        .map(Arc::new)
        .map_err(|e| match e {
            rustls::Error::InconsistentKeys(_) => "the key is not the certificate's".to_string(),
            e => format!("the certificate or its key can't be used: {e}"),
        })
}

/// The certificate that proves to the authority that this cluster has the domain.
pub fn challenge(
    domain: &str,
    token: &str,
    fingerprint: &str,
) -> Result<Arc<CertifiedKey>, String> {
    let proof = format!("{token}.{fingerprint}");
    let proof = aws_lc_rs::digest::digest(&aws_lc_rs::digest::SHA256, proof.as_bytes());
    let make = || {
        let mut params = rcgen::CertificateParams::new(vec![domain.to_string()])?;
        let proof = rcgen::CustomExtension::new_acme_identifier(proof.as_ref());
        params.custom_extensions.push(proof);
        let key = rcgen::KeyPair::generate()?;
        Ok((params.self_signed(&key)?, key))
    };
    let (certificate, key) = make().map_err(|e: rcgen::Error| e.to_string())?;
    let key = PrivatePkcs8KeyDer::from(key.serialize_der());
    let key = provider::sign::any_supported_type(&key.into()).map_err(|e| e.to_string())?;
    // Not `from_der`: it reads the certificate, and refuses the extension that nobody but the
    // authority knows.
    Ok(Arc::new(CertifiedKey::new(
        vec![certificate.der().clone()],
        key,
    )))
}

// ───────────────────────────── handshakes ─────────────────────────────

/// What a handshake is answered with.
pub struct Configs {
    /// HTTP/2 and HTTP/1.1. A client that offers only something else is refused, and so is one
    /// that names no domain or one that nobody has.
    pub http: Arc<rustls::ServerConfig>,
    /// For a client that offers `acme-tls/1`, and nothing else is ever said on it.
    pub check: Arc<rustls::ServerConfig>,
}

impl Configs {
    pub fn new(tickets: Arc<Tickets>) -> Result<Self, rustls::Error> {
        let with = |certificates: Arc<dyn ResolvesServerCert>| {
            Ok::<_, rustls::Error>(
                rustls::ServerConfig::builder_with_provider(PROVIDER.clone())
                    .with_safe_default_protocol_versions()?
                    .with_no_client_auth()
                    .with_cert_resolver(certificates),
            )
        };
        let mut http = with(Arc::new(ByName))?;
        http.alpn_protocols = vec![HTTP2.to_vec(), b"http/1.1".to_vec()];
        http.session_storage = Arc::new(NoServerSessionStorage {});
        http.ticketer = tickets;
        http.send_tls13_tickets = 1;
        let mut check = with(Arc::new(Checks))?;
        check.alpn_protocols = vec![ACME_TLS.to_vec()];
        check.session_storage = Arc::new(NoServerSessionStorage {});
        check.send_tls13_tickets = 0;
        Ok(Configs {
            http: Arc::new(http),
            check: Arc::new(check),
        })
    }
}

#[derive(Debug)]
struct ByName;

impl ResolvesServerCert for ByName {
    fn resolve(&self, hello: ClientHello<'_>) -> Option<Arc<CertifiedKey>> {
        let domain = table::domain(hello.server_name()?)?;
        Some(domain.certificate.as_ref()?.key.clone())
    }
}

#[derive(Debug)]
struct Checks;

impl ResolvesServerCert for Checks {
    fn resolve(&self, hello: ClientHello<'_>) -> Option<Arc<CertifiedKey>> {
        let domain = table::domain(hello.server_name()?)?;
        Some(domain.challenge.as_ref()?.certificate.clone())
    }
}

// ───────────────────────────── tickets ─────────────────────────────

/// A new key this often (ms).
const KEY_AGE: u64 = 6 * 3600 * 1000;
/// The newest, and those whose tickets are still taken: a ticket lives 12 to 18 hours.
const KEYS: usize = 3;
const NAME: usize = 16;

/// The keys that seal a visitor's session, which the visitor keeps. The next process gets them, so
/// that nobody notices an update; the disk never does. `rustls`'s own can't be handed over.
pub struct Tickets(RwLock<Vec<Key>>);

struct Key {
    name: [u8; NAME],
    secret: [u8; 32],
    sealer: RandomizedNonceKey,
    made: u64,
}

impl Key {
    fn new(name: [u8; NAME], secret: [u8; 32], made: u64) -> Option<Self> {
        Some(Key {
            name,
            secret,
            sealer: RandomizedNonceKey::new(&AES_256_GCM, &secret).ok()?,
            made,
        })
    }

    fn random() -> Option<Self> {
        let (mut name, mut secret) = ([0; NAME], [0; 32]);
        aws_lc_rs::rand::fill(&mut name).ok()?;
        aws_lc_rs::rand::fill(&mut secret).ok()?;
        Key::new(name, secret, clock::now())
    }
}

impl std::fmt::Debug for Tickets {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("Tickets")
    }
}

impl Tickets {
    pub fn new() -> Self {
        Tickets(RwLock::new(Key::random().into_iter().collect()))
    }

    /// For the next process, newest first: the name, the key and the age in ms.
    pub fn hand_over(&self) -> Vec<String> {
        let now = clock::now();
        let keys = self.0.read().unwrap_or_else(|e| e.into_inner());
        keys.iter()
            .map(|k| {
                let (name, secret) = (hex::encode(k.name), hex::encode(k.secret));
                format!("{name}.{secret}.{}", now.saturating_sub(k.made))
            })
            .collect()
    }

    pub fn take_over(&self, keys: &[String]) {
        let now = clock::now();
        let read = |key: &String| {
            let mut parts = key.split('.');
            let (mut name, mut secret) = ([0; NAME], [0; 32]);
            hex::decode_to_slice(parts.next()?, &mut name).ok()?;
            hex::decode_to_slice(parts.next()?, &mut secret).ok()?;
            Key::new(name, secret, now.checked_sub(parts.next()?.parse().ok()?)?)
        };
        let keys: Vec<_> = keys.iter().filter_map(read).take(KEYS).collect();
        if !keys.is_empty() {
            *self.0.write().unwrap_or_else(|e| e.into_inner()) = keys;
        }
    }

    /// Makes the next key when it is time.
    fn turn(&self) {
        let old = |keys: &[Key]| {
            keys.first()
                .is_none_or(|k| clock::now().saturating_sub(k.made) >= KEY_AGE)
        };
        if !old(&self.0.read().unwrap_or_else(|e| e.into_inner())) {
            return;
        }
        let mut keys = self.0.write().unwrap_or_else(|e| e.into_inner());
        if old(&keys)
            && let Some(key) = Key::random()
        {
            keys.insert(0, key);
            keys.truncate(KEYS);
        }
    }
}

impl ProducesTickets for Tickets {
    fn enabled(&self) -> bool {
        true
    }

    fn lifetime(&self) -> u32 {
        (KEY_AGE / 1000) as u32 * (KEYS as u32 - 1)
    }

    /// The key's name, the nonce, then what is sealed.
    fn encrypt(&self, plain: &[u8]) -> Option<Vec<u8>> {
        self.turn();
        let keys = self.0.read().unwrap_or_else(|e| e.into_inner());
        let key = keys.first()?;
        let mut sealed = plain.to_vec();
        let nonce = key
            .sealer
            .seal_in_place_append_tag(Aad::from(key.name), &mut sealed)
            .ok()?;
        Some([&key.name[..], nonce.as_ref(), &sealed].concat())
    }

    fn decrypt(&self, ticket: &[u8]) -> Option<Vec<u8>> {
        let (name, rest) = ticket.split_at_checked(NAME)?;
        let (nonce, sealed) = rest.split_at_checked(NONCE_LEN)?;
        let keys = self.0.read().unwrap_or_else(|e| e.into_inner());
        let old = |k: &&Key| clock::now().saturating_sub(k.made) < KEY_AGE * KEYS as u64;
        let key = keys.iter().filter(old).find(|k| k.name == name)?;
        let nonce = Nonce::try_assume_unique_for_key(nonce).ok()?;
        let mut plain = sealed.to_vec();
        let length = key
            .sealer
            .open_in_place(nonce, Aad::from(key.name), &mut plain)
            .ok()?
            .len();
        plain.truncate(length);
        Some(plain)
    }
}
