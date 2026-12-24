//! The cluster's own authority, for `https="internal"`: one root for all machines, which clients
//! are told to trust. No network is needed, so the leader signs at once.

use super::certificate;
use crate::state::automatic::{NewCertificate, NewRoot, Renewal, RootRow, Sealed};
use crate::types::Millis;
use crate::{Error, Result};
use rustls::pki_types::CertificateDer;
use rustls::pki_types::pem::PemObject;

const DAY_MS: Millis = 86_400_000;
const ROOT_LIFE: Millis = 3650 * DAY_MS;
/// A root is never made again, so one that was made while the leader's clock was ahead has to be
/// valid all the same.
const ROOT_BACKDATED: Millis = 365 * DAY_MS;
const LEAF_LIFE: Millis = 30 * DAY_MS;
/// Machines whose clocks are behind accept a new certificate too.
const BACKDATED: Millis = 3_600_000;

fn failed(e: rcgen::Error) -> Error {
    Error::internal(format!("cannot sign an internal certificate: {e}"))
}

fn dates(params: &mut rcgen::CertificateParams, start: Millis, end: Millis) {
    let at = |at: Millis| {
        let since = std::time::Duration::from_secs(u64::try_from(at / 1000).unwrap_or(0));
        rcgen::date_time_ymd(1970, 1, 1) + since
    };
    params.not_before = at(start);
    params.not_after = at(end);
}

/// A new root, its key sealed.
pub fn root(now: Millis, data_key: &crate::auth::DataKey) -> Result<NewRoot> {
    let key = rcgen::KeyPair::generate_for(&rcgen::PKCS_ECDSA_P256_SHA256).map_err(failed)?;
    let mut params = rcgen::CertificateParams::default();
    let mut name = rcgen::DistinguishedName::new();
    name.push(
        rcgen::DnType::CommonName,
        format!(
            "Nabedra Container Apps internal root {}",
            super::explain::time(now).get(..10).unwrap_or_default()
        ),
    );
    params.distinguished_name = name;
    params.is_ca = rcgen::IsCa::Ca(rcgen::BasicConstraints::Constrained(1));
    params.key_usages = vec![
        rcgen::KeyUsagePurpose::KeyCertSign,
        rcgen::KeyUsagePurpose::CrlSign,
    ];
    dates(&mut params, now - ROOT_BACKDATED, now + ROOT_LIFE);
    let certificate = params.self_signed(&key).map_err(failed)?;
    Ok(NewRoot {
        certificate: certificate.pem(),
        key: Sealed(data_key.seal(key.serialize_pem().as_bytes())?),
    })
}

/// The root ready to sign. It is opened once for all the domains of a pass.
pub struct Signer {
    certificate: String,
    issuer: rcgen::Issuer<'static, rcgen::KeyPair>,
    not_after: Millis,
}

impl Signer {
    pub fn open(root: &RootRow, data_key: &crate::auth::DataKey) -> Result<Signer> {
        let key = rcgen::KeyPair::from_pem(&root.key.open(data_key)?).map_err(failed)?;
        let der = CertificateDer::from_pem_slice(root.certificate.as_bytes())
            .map_err(|_| Error::internal("the internal root can't be read"))?;
        let (_, parsed) = x509_parser::parse_x509_certificate(&der)
            .map_err(|_| Error::internal("the internal root can't be read"))?;
        let not_after = parsed.validity().not_after.timestamp().saturating_mul(1000);
        let issuer = rcgen::Issuer::from_ca_cert_der(&der, key).map_err(failed)?;
        Ok(Signer {
            certificate: root.certificate.clone(),
            issuer,
            not_after,
        })
    }

    pub fn sign(
        &self,
        domain: &str,
        now: Millis,
        data_key: &crate::auth::DataKey,
    ) -> Result<(NewCertificate, Renewal)> {
        let key = rcgen::KeyPair::generate_for(&rcgen::PKCS_ECDSA_P256_SHA256).map_err(failed)?;
        let mut params = rcgen::CertificateParams::new(vec![domain.to_string()]).map_err(failed)?;
        params.distinguished_name = rcgen::DistinguishedName::new();
        params.key_usages = vec![rcgen::KeyUsagePurpose::DigitalSignature];
        params.extended_key_usages = vec![rcgen::ExtendedKeyUsagePurpose::ServerAuth];
        params.use_authority_key_identifier_extension = true;
        dates(
            &mut params,
            now - BACKDATED,
            (now + LEAF_LIFE).min(self.not_after),
        );
        let leaf = params.signed_by(&key, &self.issuer).map_err(failed)?;
        let key = key.serialize_pem();
        let chain = format!("{}{}", leaf.pem(), self.certificate);
        let checked = certificate::check(&chain, domain, &key, now)
            .map_err(|why| Error::internal(format!("the internal root can't sign: {why}")))?;
        let renewal = certificate::by_lifetime(checked.not_before, checked.not_after);
        Ok((checked.seal(&key, data_key)?, renewal))
    }
}
