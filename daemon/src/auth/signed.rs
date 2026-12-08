//! Domain-separated ECDSA signatures using a machine's P-256 or P-384 certificate key.

use super::{Ca, MachineCert, PEER_SERVER_NAME, first_cert_der, provider, tls_err};
use crate::{Error, Result};
use ring::{rand::SystemRandom, signature};
use rustls::client::danger::ServerCertVerifier;
use rustls::pki_types::{PrivatePkcs8KeyDer, ServerName, UnixTime, pem::PemObject};
use std::sync::Arc;
use x509_parser::oid_registry::{OID_EC_P256, OID_KEY_TYPE_EC_PUBLIC_KEY, OID_NIST_EC_P384};
use x509_parser::prelude::{FromDer, SubjectPublicKeyInfo};

pub(crate) const MAX_SIGNATURE_BYTES: usize = 96;
pub(crate) const MAX_PUBLIC_KEY_BYTES: usize = 120;

enum Curve {
    P256,
    P384,
}

impl Curve {
    fn for_key(key: &SubjectPublicKeyInfo<'_>) -> Result<Self> {
        let curve = key
            .algorithm
            .parameters
            .as_ref()
            .and_then(|param| param.as_oid().ok());
        if key.algorithm.algorithm != OID_KEY_TYPE_EC_PUBLIC_KEY {
            return Err(Error::invalid("unsupported machine signing public key"));
        }
        // The supported named curves use uncompressed SEC1 points. Ring also checks
        // the actual point and the named curve in the private PKCS#8 envelope.
        match (curve, key.subject_public_key.data.len()) {
            (Some(curve), 65) if curve == OID_EC_P256 => Ok(Self::P256),
            (Some(curve), 97) if curve == OID_NIST_EC_P384 => Ok(Self::P384),
            _ => Err(Error::invalid("unsupported machine signing public key")),
        }
    }

    fn signing(&self) -> &'static signature::EcdsaSigningAlgorithm {
        match self {
            Self::P256 => &signature::ECDSA_P256_SHA256_FIXED_SIGNING,
            Self::P384 => &signature::ECDSA_P384_SHA384_FIXED_SIGNING,
        }
    }

    fn verification(&self) -> &'static signature::EcdsaVerificationAlgorithm {
        match self {
            Self::P256 => &signature::ECDSA_P256_SHA256_FIXED,
            Self::P384 => &signature::ECDSA_P384_SHA384_FIXED,
        }
    }
}

pub(crate) struct Signer {
    key: signature::EcdsaKeyPair,
    public: Vec<u8>,
}

impl Signer {
    pub(crate) fn new(cert: &MachineCert) -> Result<Self> {
        let pem = PrivatePkcs8KeyDer::from_pem_slice(cert.key_pem.as_bytes())
            .map_err(|_| Error::invalid("invalid machine signing key"))?;
        let der = first_cert_der(&cert.cert_pem)?;
        let (_, cert) = x509_parser::parse_x509_certificate(der.as_ref())
            .map_err(|_| Error::invalid("invalid machine signing certificate"))?;
        let curve = Curve::for_key(cert.public_key())?;
        let key = signature::EcdsaKeyPair::from_pkcs8(
            curve.signing(),
            pem.secret_pkcs8_der(),
            &SystemRandom::new(),
        )
        .map_err(|_| {
            Error::invalid("the machine signing key does not match the certificate curve")
        })?;
        use signature::KeyPair;
        if key.public_key().as_ref() != cert.public_key().subject_public_key.data.as_ref() {
            return Err(Error::invalid(
                "the machine signing key does not match its certificate",
            ));
        }
        Ok(Self {
            key,
            public: cert.public_key().raw.to_vec(),
        })
    }

    pub(crate) fn public(&self) -> &[u8] {
        &self.public
    }

    pub(crate) fn sign(&self, domain: &[u8], data: &[u8]) -> Result<signature::Signature> {
        self.key
            .sign(&SystemRandom::new(), &message(domain, data))
            .map_err(|_| Error::internal("machine signature failed"))
    }
}

fn message(domain: &[u8], payload: &[u8]) -> Vec<u8> {
    [domain, &[0], payload].concat()
}

pub(crate) fn verify(spki: &[u8], domain: &[u8], payload: &[u8], sig: &[u8]) -> Result<()> {
    let (tail, key) = SubjectPublicKeyInfo::from_der(spki)
        .map_err(|_| Error::unauthenticated("invalid signing public key"))?;
    if !tail.is_empty() {
        return Err(Error::unauthenticated("invalid signing public key"));
    }
    signature::UnparsedPublicKey::new(
        Curve::for_key(&key)?.verification(),
        key.subject_public_key.data.as_ref(),
    )
    .verify(&message(domain, payload), sig)
    .map_err(|_| Error::unauthenticated("signature does not verify"))
}

pub(crate) fn control_key(ca: &Ca, cert_pem: &str) -> Result<Vec<u8>> {
    let der = first_cert_der(cert_pem)?;
    let mut roots = rustls::RootCertStore::empty();
    roots.add(first_cert_der(&ca.cert_pem)?).map_err(tls_err)?;
    let verifier =
        rustls::client::WebPkiServerVerifier::builder_with_provider(Arc::new(roots), provider())
            .build()
            .map_err(tls_err)?;
    verifier
        .verify_server_cert(
            &der,
            &[],
            &ServerName::try_from(PEER_SERVER_NAME).map_err(tls_err)?,
            &[],
            UnixTime::now(),
        )
        .map_err(|_| Error::unauthenticated("authorization issuer is not a trusted controller"))?;
    let (_, parsed) = x509_parser::parse_x509_certificate(der.as_ref())
        .map_err(|_| Error::unauthenticated("invalid controller signing certificate"))?;
    Ok(parsed.public_key().raw.to_vec())
}
