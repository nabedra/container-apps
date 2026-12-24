//! A certificate from outside: whether it is one that may be served, what names it, and when it
//! is to be renewed.

use crate::state::automatic::{NewCertificate, Renewal, Sealed};
use crate::types::Millis;
use base64::Engine;
use base64::engine::general_purpose::URL_SAFE_NO_PAD as B64;
use rand::RngExt;
use rustls::pki_types::pem::PemObject;
use rustls::pki_types::{CertificateDer, PrivateKeyDer};
use x509_parser::extensions::ParsedExtension;

/// The certificates one chain may hold.
const MAX_CHAIN: usize = 10;
const DAY_MS: Millis = 86_400_000;

/// How the authority names a certificate (RFC 9773, 4.1).
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct CertificateId(pub String);

/// A chain that fits its key and its domain.
pub struct Checked {
    pub id: String,
    pub not_before: Millis,
    pub not_after: Millis,
    /// PEM.
    leaf: String,
    issuer_chain: String,
}

impl Checked {
    pub fn seal(
        self,
        key_pem: &str,
        data_key: &crate::auth::DataKey,
    ) -> crate::Result<NewCertificate> {
        Ok(NewCertificate {
            id: self.id,
            not_before: self.not_before,
            not_after: self.not_after,
            leaf: self.leaf,
            issuer_chain: self.issuer_chain,
            key: Sealed(data_key.seal(key_pem.as_bytes())?),
        })
    }
}

/// Checks `chain_pem`, the leaf first: it is for `domain`, `key_pem` belongs to it, it has not
/// ended at `now`, and each certificate is signed by the next. That it isn't valid *yet* by this
/// machine's clock is no reason to throw it away. The error says what is wrong and holds nothing
/// secret.
pub fn check(chain_pem: &str, domain: &str, key_pem: &str, now: Millis) -> Result<Checked, String> {
    let chain: Vec<CertificateDer<'static>> = CertificateDer::pem_slice_iter(chain_pem.as_bytes())
        .take(MAX_CHAIN + 1)
        .collect::<Result<_, _>>()
        .map_err(|_| "it is not PEM".to_string())?;
    if chain.is_empty() || chain.len() > MAX_CHAIN {
        return Err(format!("it holds {} certificates", chain.len()));
    }
    let parsed = chain
        .iter()
        .map(|der| x509_parser::parse_x509_certificate(der).map(|(_, c)| c))
        .collect::<Result<Vec<_>, _>>()
        .map_err(|_| "it can't be read".to_string())?;
    let leaf = &parsed[0];
    let named = leaf
        .subject_alternative_name()
        .ok()
        .flatten()
        .is_some_and(|names| {
            names.value.general_names.iter().any(|name| {
                matches!(name, x509_parser::extensions::GeneralName::DNSName(name)
                    if name.eq_ignore_ascii_case(domain))
            })
        });
    if !named {
        return Err(format!("it is not for {domain}"));
    }
    let not_before = leaf.validity().not_before.timestamp().saturating_mul(1000);
    let not_after = leaf.validity().not_after.timestamp().saturating_mul(1000);
    if not_after <= now {
        return Err("it has ended".into());
    }
    if parsed.windows(2).any(|pair| {
        pair[0]
            .verify_signature(Some(pair[1].public_key()))
            .is_err()
    }) {
        return Err("a certificate of its chain isn't signed by the next".into());
    }
    let key = PrivateKeyDer::from_pem_slice(key_pem.as_bytes())
        .map_err(|_| "its key can't be read".to_string())?;
    let key = rustls::crypto::aws_lc_rs::sign::any_supported_type(&key)
        .map_err(|_| "its key can't be used".to_string())?;
    if rustls::sign::CertifiedKey::new(chain.clone(), key)
        .keys_match()
        .is_err()
    {
        return Err("its key belongs to another certificate".into());
    }
    let pem = |der: &CertificateDer<'_>| {
        crate::certificates::parse::pem_encode("CERTIFICATE", der)
            .map_err(|_| "it can't be written as PEM".to_string())
    };
    Ok(Checked {
        id: hex::encode(crate::certificates::parse::fingerprint(&chain[0]))[..12].to_string(),
        not_before,
        not_after,
        leaf: pem(&chain[0])?,
        issuer_chain: chain[1..].iter().map(pem).collect::<Result<_, _>>()?,
    })
}

/// The name of the leaf of `chain_pem` at its authority. `None` when it doesn't say who signed it.
pub fn id_of(chain_pem: &str) -> Option<CertificateId> {
    let der = CertificateDer::from_pem_slice(chain_pem.as_bytes()).ok()?;
    let (_, leaf) = x509_parser::parse_x509_certificate(&der).ok()?;
    let issuer = leaf
        .extensions()
        .iter()
        .find_map(|e| match e.parsed_extension() {
            ParsedExtension::AuthorityKeyIdentifier(a) => {
                a.key_identifier.as_ref().map(|k| B64.encode(k.0))
            }
            _ => None,
        })?;
    Some(CertificateId(format!(
        "{issuer}.{}",
        B64.encode(leaf.raw_serial())
    )))
}

/// Whether a client that trusts what `verifier` does accepts `chain_pem` for `domain` at `now`, or
/// as soon as it is valid. For a chain that passed [`check`].
pub fn trusted(
    chain_pem: &str,
    domain: &str,
    verifier: &rustls::client::WebPkiServerVerifier,
    now: Millis,
) -> Result<(), String> {
    use rustls::client::danger::ServerCertVerifier;
    let chain: Vec<CertificateDer<'static>> = CertificateDer::pem_slice_iter(chain_pem.as_bytes())
        .take(MAX_CHAIN)
        .collect::<Result<_, _>>()
        .map_err(|_| "it is not PEM".to_string())?;
    let (leaf, rest) = chain.split_first().ok_or("it is empty")?;
    let (_, parsed) =
        x509_parser::parse_x509_certificate(leaf).map_err(|_| "it can't be read".to_string())?;
    let from = parsed.validity().not_before.timestamp();
    let at = u64::try_from((now / 1000).max(from)).unwrap_or(0);
    let name = rustls::pki_types::ServerName::try_from(domain)
        .map_err(|_| "its domain is no name".to_string())?;
    verifier
        .verify_server_cert(
            leaf,
            rest,
            &name,
            &[],
            rustls::pki_types::UnixTime::since_unix_epoch(std::time::Duration::from_secs(at)),
        )
        .map(drop)
        .map_err(|_| "no root that this cluster trusts signed it (extra_acme_roots)".to_string())
}

/// [`trusted`] by the roots `store`.
pub fn verifier(
    store: rustls::RootCertStore,
) -> crate::Result<std::sync::Arc<rustls::client::WebPkiServerVerifier>> {
    rustls::client::WebPkiServerVerifier::builder_with_provider(
        std::sync::Arc::new(store),
        crate::auth::provider(),
    )
    .build()
    .map_err(|e| crate::Error::internal(format!("no root can be trusted: {e}")))
}

/// A random moment in the authority's window, but not in the last fifth of the certificate's
/// life: a window may reach to its very end. One that begins only there is no help, and the
/// certificate's own life decides. `drawn` is kept while it still fits.
pub fn in_window(
    window: (Millis, Millis),
    not_before: Millis,
    not_after: Millis,
    drawn: Option<Millis>,
) -> Renewal {
    let last = super::schedule::last_moment(not_before, not_after);
    if window.0 >= last {
        return Renewal {
            window: Some(window),
            ..by_lifetime(not_before, not_after)
        };
    }
    let end = window.1.min(last).max(window.0 + 1);
    let at = drawn
        .filter(|at| (window.0..end).contains(at))
        .unwrap_or_else(|| rand::rng().random_range(window.0..end));
    Renewal {
        at,
        window: Some(window),
    }
}

/// Without a word from the authority: when a third of the life is left, or half of one that is
/// shorter than 10 days. A little earlier for some than for others.
pub fn by_lifetime(not_before: Millis, not_after: Millis) -> Renewal {
    let life = (not_after - not_before).max(1);
    let left = if life < 10 * DAY_MS {
        rand::rng().random_range(0.45..0.50)
    } else {
        rand::rng().random_range(0.30..0.33)
    };
    Renewal {
        at: not_after - (life as f64 * left) as Millis,
        window: None,
    }
}
