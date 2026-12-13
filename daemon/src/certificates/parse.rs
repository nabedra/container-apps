//! Classify, pool, chain and check the files of one `POST /v3/certificates`.

use crate::error::{Error, Result};
use crate::types::{CertificateMeta, Millis};

/// A checked upload, ready to be sealed and committed.
pub struct Parsed {
    /// Leaf first, then intermediates in order; no self-signed certificate.
    pub chain_pem: String,
    /// Unencrypted PKCS#8; sealed before it leaves the handler.
    pub key_pkcs8_pem: String,
    pub meta: CertificateMeta,
}

/// Parses and validates `files` (any order, any supported encoding) at time `now`.
pub fn parse(_files: &[Vec<u8>], _password: Option<&str>, _now: Millis) -> Result<Parsed> {
    Err(Error::internal("certificate parsing is not implemented"))
}
