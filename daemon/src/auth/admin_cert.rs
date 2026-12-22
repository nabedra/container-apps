//! Owner: P1 (credentials). The admin certificate of a controller (v2.md §3.4).
//!
//! The admin API and the peer API share the TLS listener (port 7400). A controller holds the
//! cluster CA key, so it issues its own admin certificate from the cluster CA, separate from
//! its machine (peer) certificate:
//!
//! - SANs: every IP of the machine certificate (the advertise IP and the machine's
//!   addresses, so a peer dialling an IP verifies it exactly as before), plus
//!   [`Identity::admin_sans`]: the cluster-wide list (`nca setup --admin-san`, committed as
//!   `cluster_config.admin_sans` and copied to every controller that joins), the machine's own
//!   `nca join --admin-san` names and the IP the listener is bound to (unless unspecified).
//! - Subject `nca admin <machine>`, server authentication only: it can never authenticate a
//!   peer call. The chain carries the cluster CA, like the machine certificate (a joiner pins
//!   the CA by fingerprint).
//! - Issued once per daemon start, on the first handshake that needs it, with a fresh key.
//!   Rotating the leaf under the same CA changes nothing for clients: an API key carries the
//!   CA, never the leaf.
//!
//! [`AdminCertResolver`] picks the certificate per handshake: a client that names the peer
//! identity by SNI (`nca-peer`, `m<id>.nca`) gets the machine certificate; every other client
//! (SNI with an admin host name, or no SNI because it dialled an IP) gets the admin
//! certificate.

use super::{
    Ca, Identity, MachineCert, PEER_SERVER_NAME, first_cert_der, provider, random_bytes, rcgen_err,
    tls_err,
};
use crate::types::MachineId;
use crate::{Error, Result};
use rustls::pki_types::pem::PemObject;
use rustls::pki_types::{CertificateDer, PrivateKeyDer};
use rustls::sign::CertifiedKey;
use std::net::IpAddr;
use std::sync::{Arc, OnceLock};

/// Validates and normalizes one admin SAN: an IP address (canonical text form) or a
/// lowercase RFC 1123 DNS name, where `*` is allowed only as the whole left-most label of a
/// name with at least two more labels (`*.example.com`). Upper-case input is lowered.
pub fn normalize_san(s: &str) -> Result<String> {
    let s = s.trim();
    let raw = s
        .strip_prefix('[')
        .and_then(|r| r.strip_suffix(']'))
        .unwrap_or(s);
    if let Ok(ip) = raw.parse::<IpAddr>() {
        if ip.is_unspecified() {
            return Err(Error::invalid(format!(
                "admin SAN {s:?}: an unspecified address cannot name a server"
            )));
        }
        return Ok(ip.to_string());
    }
    let name = s.to_ascii_lowercase();
    let bad = |why: &str| Error::invalid(format!("admin SAN {s:?}: {why}"));
    if name.is_empty() || name.len() > 253 {
        return Err(bad("a DNS name is 1 to 253 characters"));
    }
    let labels: Vec<&str> = name.split('.').collect();
    for (i, label) in labels.iter().enumerate() {
        if *label == "*" {
            if i != 0 {
                return Err(bad("a wildcard is allowed only as the left-most label"));
            }
            if labels.len() < 3 {
                return Err(bad("a wildcard needs at least two labels after it"));
            }
            continue;
        }
        let ok = !label.is_empty()
            && label.len() <= 63
            && label
                .bytes()
                .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
            && !label.starts_with('-')
            && !label.ends_with('-');
        if !ok {
            return Err(bad(
                "not an IP address or a lowercase RFC 1123 DNS name ([a-z0-9-] labels of 1 to 63)",
            ));
        }
    }
    Ok(name)
}

/// [`normalize_san`] over a list, keeping the first occurrence of each name.
pub fn normalize_sans(list: &[String]) -> Result<Vec<String>> {
    let mut out: Vec<String> = Vec::with_capacity(list.len());
    for s in list {
        let n = normalize_san(s)?;
        if !out.contains(&n) {
            out.push(n);
        }
    }
    Ok(out)
}

/// The IP SANs of a DER certificate.
fn cert_ips(der: &[u8]) -> Vec<IpAddr> {
    let Ok((_, cert)) = x509_parser::parse_x509_certificate(der) else {
        return Vec::new();
    };
    let Ok(Some(san)) = cert.subject_alternative_name() else {
        return Vec::new();
    };
    san.value
        .general_names
        .iter()
        .filter_map(|n| match n {
            x509_parser::extensions::GeneralName::IPAddress(b) => match b.len() {
                4 => <[u8; 4]>::try_from(*b).ok().map(IpAddr::from),
                16 => <[u8; 16]>::try_from(*b).ok().map(IpAddr::from),
                _ => None,
            },
            _ => None,
        })
        .collect()
}

/// Issues an admin certificate for `machine` from the cluster CA (`ca` must hold its key),
/// covering `ips` and `names` (IPs given as text become IP SANs).
pub fn issue(ca: &Ca, machine: MachineId, ips: &[IpAddr], names: &[String]) -> Result<MachineCert> {
    if ca.key_pem.is_empty() {
        return Err(Error::forbidden(
            "only a controller holds the cluster CA key to issue an admin certificate",
        ));
    }
    let ca_key = rcgen::KeyPair::from_pem(&ca.key_pem).map_err(rcgen_err)?;
    let issuer = rcgen::Issuer::from_ca_cert_pem(&ca.cert_pem, ca_key).map_err(rcgen_err)?;
    let key = rcgen::KeyPair::generate_for(&rcgen::PKCS_ECDSA_P256_SHA256).map_err(rcgen_err)?;
    let mut params = rcgen::CertificateParams::default();
    let mut seen_ips: Vec<IpAddr> = Vec::new();
    let mut seen_names: Vec<String> = Vec::new();
    let mut add_ip = |ip: IpAddr, params: &mut rcgen::CertificateParams| {
        if !ip.is_unspecified() && !seen_ips.contains(&ip) {
            seen_ips.push(ip);
            params.subject_alt_names.push(rcgen::SanType::IpAddress(ip));
        }
    };
    for ip in ips {
        add_ip(*ip, &mut params);
    }
    for name in names {
        match name.parse::<IpAddr>() {
            Ok(ip) => add_ip(ip, &mut params),
            Err(_) => {
                if seen_names.contains(name) {
                    continue;
                }
                seen_names.push(name.clone());
                let dns = rcgen::string::Ia5String::try_from(name.as_str()).map_err(rcgen_err)?;
                params.subject_alt_names.push(rcgen::SanType::DnsName(dns));
            }
        }
    }
    if params.subject_alt_names.is_empty() {
        return Err(Error::invalid(
            "an admin certificate needs at least one name",
        ));
    }
    params
        .distinguished_name
        .push(rcgen::DnType::CommonName, format!("nca admin {machine}"));
    params.is_ca = rcgen::IsCa::ExplicitNoCa;
    params.key_usages = vec![
        rcgen::KeyUsagePurpose::DigitalSignature,
        rcgen::KeyUsagePurpose::KeyEncipherment,
    ];
    // Server authentication only: the admin certificate never authenticates a peer call.
    params.extended_key_usages = vec![rcgen::ExtendedKeyUsagePurpose::ServerAuth];
    let mut serial = random_bytes::<16>();
    serial[0] &= 0x7f;
    params.serial_number = Some(rcgen::SerialNumber::from_slice(&serial));
    // Strict verifiers (Python 3.13+) require the Authority Key Identifier.
    params.use_authority_key_identifier_extension = true;
    let cert = params.signed_by(&key, &issuer).map_err(rcgen_err)?;
    Ok(MachineCert {
        cert_pem: cert.pem(),
        key_pem: key.serialize_pem(),
    })
}

/// What the admin certificate is issued from. `Debug` never shows the CA key.
struct AdminSource {
    ca: Ca,
    machine: MachineId,
    ips: Vec<IpAddr>,
    names: Vec<String>,
}

impl AdminSource {
    fn certified(&self) -> Result<CertifiedKey> {
        let cert = issue(&self.ca, self.machine, &self.ips, &self.names)?;
        let chain = vec![
            first_cert_der(&cert.cert_pem)?,
            first_cert_der(&self.ca.cert_pem)?,
        ];
        let key = PrivateKeyDer::from_pem_slice(cert.key_pem.as_bytes())
            .map_err(|_| Error::internal("admin certificate key is not PEM"))?;
        CertifiedKey::from_der(chain, key, &provider()).map_err(tls_err)
    }
}

/// Chooses the machine or the admin certificate per TLS handshake (see the module docs).
pub(crate) struct AdminCertResolver {
    peer: Arc<CertifiedKey>,
    peer_names: [String; 2],
    source: AdminSource,
    /// Issued on first use; `None` if issuance failed (the machine certificate is served).
    admin: OnceLock<Option<Arc<CertifiedKey>>>,
}

impl std::fmt::Debug for AdminCertResolver {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("AdminCertResolver")
            .field("machine", &self.source.machine)
            .field("ips", &self.source.ips)
            .field("names", &self.source.names)
            .finish_non_exhaustive()
    }
}

impl AdminCertResolver {
    pub(crate) fn new(
        identity: &Identity,
        chain: Vec<CertificateDer<'static>>,
        key: PrivateKeyDer<'static>,
    ) -> Result<Self> {
        let ips = chain
            .first()
            .map(|c| cert_ips(c.as_ref()))
            .unwrap_or_default();
        let peer = Arc::new(CertifiedKey::from_der(chain, key, &provider()).map_err(tls_err)?);
        Ok(AdminCertResolver {
            peer,
            peer_names: [
                PEER_SERVER_NAME.to_string(),
                format!("m{}.nca", identity.machine),
            ],
            source: AdminSource {
                ca: identity.keys.ca.clone(),
                machine: identity.machine,
                ips,
                names: identity.admin_sans.clone(),
            },
            admin: OnceLock::new(),
        })
    }

    fn admin(&self) -> Option<Arc<CertifiedKey>> {
        self.admin
            .get_or_init(|| match self.source.certified() {
                Ok(k) => {
                    tracing::info!(
                        machine = %self.source.machine,
                        names = ?self.source.names,
                        "issued the admin certificate"
                    );
                    Some(Arc::new(k))
                }
                Err(e) => {
                    tracing::warn!(error = %e, "admin certificate issuance failed; serving the machine certificate");
                    None
                }
            })
            .clone()
    }
}

impl rustls::server::ResolvesServerCert for AdminCertResolver {
    fn resolve(&self, hello: rustls::server::ClientHello<'_>) -> Option<Arc<CertifiedKey>> {
        match hello.server_name() {
            Some(name) if self.peer_names.iter().any(|n| n.eq_ignore_ascii_case(name)) => {
                Some(self.peer.clone())
            }
            _ => Some(self.admin().unwrap_or_else(|| self.peer.clone())),
        }
    }
}
