//! Classify, pool, chain and check the files of one `POST /v3/certificates`.
//!
//! Every refusal is `invalid` with a message of the checks table of plans/1.2.1/README.md.
//! The daemon receives no file names, so a file is named `file <n>`, counted from 1. No
//! message, `Debug` output or log line carries the private key or the password.

use std::borrow::Cow;
use std::sync::{Arc, OnceLock};

use base64::Engine;
use pkcs8::LineEnding;
use pkcs8::der::pem;
use pkcs8::der::zeroize::Zeroizing;
use rustls::pki_types::pem::PemObject;
use rustls::pki_types::{CertificateDer, PrivateKeyDer, PrivatePkcs8KeyDer};
use rustls::sign::SigningKey;
use x509_parser::asn1_rs::Oid;
use x509_parser::certificate::X509Certificate;
use x509_parser::extensions::GeneralName;
use x509_parser::prelude::FromDer;
use x509_parser::public_key::PublicKey;
use x509_parser::x509::{SubjectPublicKeyInfo, X509Name};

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

const MAX_FILES: usize = 8;
const MAX_FILE_BYTES: usize = 64 * 1024;

/// Key types a stored certificate may use, as `CertificateMeta::key_type` names them.
const SUPPORTED_KEYS: [&str; 6] = [
    "rsa-2048",
    "rsa-3072",
    "rsa-4096",
    "ecdsa-p256",
    "ecdsa-p384",
    "ed25519",
];

// DER bodies (without tag and length) of the object identifiers the parser looks at.
const OID_RSA: &[u8] = &[0x2a, 0x86, 0x48, 0x86, 0xf7, 0x0d, 0x01, 0x01, 0x01];
const OID_RSA_PSS: &[u8] = &[0x2a, 0x86, 0x48, 0x86, 0xf7, 0x0d, 0x01, 0x01, 0x0a];
const OID_EC: &[u8] = &[0x2a, 0x86, 0x48, 0xce, 0x3d, 0x02, 0x01];
const OID_P256: &[u8] = &[0x2a, 0x86, 0x48, 0xce, 0x3d, 0x03, 0x01, 0x07];
const OID_P384: &[u8] = &[0x2b, 0x81, 0x04, 0x00, 0x22];
const OID_P521: &[u8] = &[0x2b, 0x81, 0x04, 0x00, 0x23];
const OID_ED25519: &[u8] = &[0x2b, 0x65, 0x70];
const OID_ED448: &[u8] = &[0x2b, 0x65, 0x71];

const TAG_INTEGER: u8 = 0x02;
const TAG_OCTET_STRING: u8 = 0x04;
const TAG_NULL: u8 = 0x05;
const TAG_OID: u8 = 0x06;
const TAG_SEQUENCE: u8 = 0x30;
const TAG_EXPLICIT_0: u8 = 0xa0;

/// One unencrypted PKCS#8 private key found in the files.
struct Key {
    der: Zeroizing<Vec<u8>>,
    /// `rsa-2048`, `ecdsa-p521`, `ed448`, ... (supported or not).
    kind: String,
}

/// Everything the files hold, before any check across files.
#[derive(Default)]
struct Pool {
    certs: Vec<Vec<u8>>,
    keys: Vec<Key>,
}

impl Pool {
    fn add_cert(&mut self, n: usize, der: Vec<u8>) -> Result<()> {
        match x509_parser::parse_x509_certificate(&der) {
            Ok((rest, _)) if rest.is_empty() => {}
            _ => return Err(not_recognized(n)),
        }
        if !self.certs.contains(&der) {
            self.certs.push(der);
        }
        Ok(())
    }

    fn add_key(&mut self, n: usize, der: Zeroizing<Vec<u8>>) -> Result<()> {
        let kind = pkcs8_kind(&der).ok_or_else(|| not_recognized(n))?;
        self.keys.push(Key { der, kind });
        Ok(())
    }
}

/// Parses and validates `files` (any order, any supported encoding) at time `now`.
pub fn parse(files: &[Vec<u8>], password: Option<&str>, now: Millis) -> Result<Parsed> {
    if files.is_empty() {
        return Err(Error::invalid("no certificate found in the files"));
    }
    if files.len() > MAX_FILES {
        return Err(Error::invalid(format!(
            "at most {MAX_FILES} files are accepted, got {}",
            files.len()
        )));
    }
    if let Some(i) = files.iter().position(|f| f.len() > MAX_FILE_BYTES) {
        return Err(Error::invalid(format!(
            "file {} is larger than 64 KiB",
            i + 1
        )));
    }

    // 1. Classify each file by content and pool what it holds.
    let mut pool = Pool::default();
    for (i, data) in files.iter().enumerate() {
        classify(i + 1, data, password, &mut pool)?;
    }
    if pool.certs.is_empty() {
        return Err(Error::invalid("no certificate found in the files"));
    }
    if pool.keys.is_empty() {
        return Err(Error::invalid(
            "no private key found: a certificate needs the key it was requested with",
        ));
    }
    let two = || {
        Error::invalid("the files hold 2 certificates for different names: add them one at a time")
    };

    // The same key may come twice (a PEM key beside a PFX, PKCS#1 beside PKCS#8).
    let mut signers: Vec<(Key, Option<Arc<dyn SigningKey>>, Vec<u8>)> = Vec::new();
    for key in pool.keys {
        let signer = rustls::crypto::aws_lc_rs::sign::any_supported_type(&PrivateKeyDer::Pkcs8(
            PrivatePkcs8KeyDer::from(&key.der[..]),
        ))
        .ok();
        let identity = signer
            .as_ref()
            .and_then(|s| s.public_key())
            .and_then(|spki| public_key_bits(spki.as_ref()))
            .unwrap_or_else(|| fingerprint(&key.der).to_vec());
        if !signers.iter().any(|(_, _, seen)| *seen == identity) {
            signers.push((key, signer, identity));
        }
    }
    if signers.len() > 1 {
        return Err(two());
    }
    let (key, signer, _) = signers.remove(0);

    // 2. The leaf is the certificate no other pooled certificate names as its issuer.
    let certs = pool
        .certs
        .iter()
        .map(|der| x509_parser::parse_x509_certificate(der).map(|(_, c)| c))
        .collect::<std::result::Result<Vec<_>, _>>()
        .map_err(|_| Error::internal("a pooled certificate no longer parses"))?;
    let leaves: Vec<usize> = (0..certs.len())
        .filter(|&i| {
            !(0..certs.len())
                .any(|j| j != i && certs[j].issuer().as_raw() == certs[i].subject().as_raw())
        })
        .collect();
    let leaf_index = match leaves.as_slice() {
        [one] => *one,
        [] => return Err(Error::invalid("no certificate found in the files")),
        _ => return Err(two()),
    };
    let leaf = &certs[leaf_index];

    let domains = dns_names(leaf);
    let Some(first_name) = domains.first().cloned() else {
        return Err(Error::invalid("the certificate covers no domain names"));
    };
    if !SUPPORTED_KEYS.contains(&key.kind.as_str()) {
        return Err(Error::invalid(format!("unsupported key: {}", key.kind)));
    }
    let mismatch = || {
        Error::invalid(format!(
            "the private key does not match the certificate for {first_name}"
        ))
    };
    let key_bits = signer
        .as_ref()
        .and_then(|s| s.public_key())
        .and_then(|spki| public_key_bits(spki.as_ref()))
        .ok_or_else(mismatch)?;
    if key_bits != leaf_public_key_bits(leaf.public_key()) {
        return Err(mismatch());
    }

    // 3. Order the chain by issuer and subject, verifying each signature.
    let mut path = vec![leaf_index];
    let mut end = leaf_index;
    while !self_signed(&certs[end]) {
        let current = &certs[end];
        let next = (0..certs.len()).find(|&j| {
            !path.contains(&j)
                && certs[j].subject().as_raw() == current.issuer().as_raw()
                && current
                    .verify_signature(Some(certs[j].public_key()))
                    .is_ok()
        });
        match next {
            Some(j) => {
                path.push(j);
                end = j;
            }
            None => break,
        }
    }
    let last = &certs[end];
    let complete =
        self_signed(last) || (end != leaf_index && last.is_ca()) || issued_by_native_root(last);
    if !complete {
        return Err(Error::invalid(format!(
            "the chain is incomplete: missing the certificate of \"{}\". Ask your CA for the full chain file",
            name_label(last.issuer(), true)
        )));
    }

    // 4. Dates.
    let not_before = leaf.validity().not_before.timestamp().saturating_mul(1000);
    let not_after = leaf.validity().not_after.timestamp().saturating_mul(1000);
    if now > not_after {
        return Err(Error::invalid(format!(
            "the certificate expired on {}",
            date(not_after)
        )));
    }
    if now < not_before {
        return Err(Error::invalid(format!(
            "the certificate is not valid until {}",
            date(not_before)
        )));
    }

    // 5. Output.
    let mut chain_pem = String::new();
    for &i in &path {
        if i != leaf_index && self_signed(&certs[i]) {
            continue;
        }
        chain_pem.push_str(&pem_encode("CERTIFICATE", &pool.certs[i])?);
    }
    let key_pkcs8_pem = pem_encode("PRIVATE KEY", &key.der)?;
    let leaf_der = &pool.certs[leaf_index];
    Ok(Parsed {
        chain_pem,
        key_pkcs8_pem,
        meta: CertificateMeta {
            id: hex::encode(fingerprint(leaf_der))[..12].to_string(),
            domains,
            issuer: name_label(leaf.issuer(), false),
            key_type: key.kind.clone(),
            not_before,
            not_after,
            created_at: now,
        },
    })
}

/// The one private key in `pem` as PKCS#8 PEM, whatever form it has there.
pub fn pkcs8_pem(pem: &str) -> Result<String> {
    let mut pool = Pool::default();
    classify(1, pem.as_bytes(), None, &mut pool)?;
    match pool.keys.as_slice() {
        [key] => pem_encode("PRIVATE KEY", &key.der),
        _ => Err(Error::invalid("not one private key")),
    }
}

/// SHA-256 of a certificate's DER.
pub fn fingerprint(der: &[u8]) -> [u8; 32] {
    let digest = aws_lc_rs::digest::digest(&aws_lc_rs::digest::SHA256, der);
    let mut out = [0u8; 32];
    out.copy_from_slice(digest.as_ref());
    out
}

fn not_recognized(n: usize) -> Error {
    Error::invalid(format!("file {n} is not a certificate, key or PFX bundle"))
}

fn password_required(n: usize) -> Error {
    Error::invalid(format!("file {n} is encrypted: a password is required")).with_path("password")
}

fn wrong_password(n: usize) -> Error {
    Error::invalid(format!("wrong password for file {n}")).with_path("password")
}

fn legacy_encryption() -> Error {
    Error::invalid(
        "this key uses legacy OpenSSL encryption: convert it with \"openssl pkcs8 -topk8\"",
    )
}

/// PEM blocks, else DER X.509, else DER PKCS#8 (plain or encrypted), else PKCS#12.
fn classify(n: usize, data: &[u8], password: Option<&str>, pool: &mut Pool) -> Result<()> {
    if let Some(text) = std::str::from_utf8(data)
        .ok()
        .filter(|t| t.contains("-----BEGIN "))
    {
        let blocks = pem_blocks(text).ok_or_else(|| not_recognized(n))?;
        let mut found = 0;
        for block in blocks {
            match block.label.as_str() {
                "CERTIFICATE" => pool.add_cert(n, block.der.to_vec())?,
                "PRIVATE KEY" => pool.add_key(n, block.der)?,
                "RSA PRIVATE KEY" | "EC PRIVATE KEY" if block.legacy_encrypted => {
                    return Err(legacy_encryption());
                }
                "RSA PRIVATE KEY" => {
                    let der = wrap_pkcs1(&block.der).ok_or_else(|| not_recognized(n))?;
                    pool.add_key(n, der)?;
                }
                "EC PRIVATE KEY" => {
                    let der = wrap_sec1(&block.der).ok_or_else(|| not_recognized(n))?;
                    pool.add_key(n, der)?;
                }
                "ENCRYPTED PRIVATE KEY" => {
                    let der = decrypt_pkcs8(n, &block.der, password)?;
                    pool.add_key(n, der)?;
                }
                _ => continue,
            }
            found += 1;
        }
        return if found == 0 {
            Err(not_recognized(n))
        } else {
            Ok(())
        };
    }
    if matches!(x509_parser::parse_x509_certificate(data), Ok((rest, _)) if rest.is_empty()) {
        return pool.add_cert(n, data.to_vec());
    }
    if pkcs8_kind(data).is_some() {
        return pool.add_key(n, Zeroizing::new(data.to_vec()));
    }
    if pkcs8::EncryptedPrivateKeyInfoRef::try_from(data).is_ok() {
        let der = decrypt_pkcs8(n, data, password)?;
        return pool.add_key(n, der);
    }
    if looks_like_pfx(data) {
        return read_pfx(n, data, password, pool);
    }
    Err(not_recognized(n))
}

fn decrypt_pkcs8(n: usize, der: &[u8], password: Option<&str>) -> Result<Zeroizing<Vec<u8>>> {
    let info = pkcs8::EncryptedPrivateKeyInfoRef::try_from(der).map_err(|_| not_recognized(n))?;
    let Some(password) = password else {
        return Err(password_required(n));
    };
    let plain = info.decrypt(password).map_err(|_| wrong_password(n))?;
    let der = plain.to_bytes();
    if pkcs8_kind(&der).is_none() {
        return Err(wrong_password(n));
    }
    Ok(der)
}

fn read_pfx(n: usize, data: &[u8], password: Option<&str>, pool: &mut Pool) -> Result<()> {
    use p12_keystore::error::Error as P12;
    // A bundle exported with an empty password opens without one.
    let archive = match p12_keystore::Pkcs12Archive::from_pkcs12(data, password.unwrap_or("")) {
        Ok(archive) => archive,
        Err(P12::UnsupportedEncryptionScheme | P12::UnsupportedMacAlgorithm) => {
            return Err(Error::invalid(format!(
                "file {n} uses a PFX encryption that is not supported: export it again with AES-256"
            )));
        }
        Err(P12::DerError(_) | P12::InvalidVersion | P12::UnsupportedContentType)
            if password.is_none() =>
        {
            return Err(not_recognized(n));
        }
        Err(_) if password.is_none() => return Err(password_required(n)),
        Err(_) => return Err(wrong_password(n)),
    };
    let mut found = 0;
    for bag in archive.certs {
        pool.add_cert(n, bag.cert.as_der().to_vec())?;
        found += 1;
    }
    for bag in archive.keys {
        pool.add_key(n, Zeroizing::new(bag.key.as_der().to_vec()))?;
        found += 1;
    }
    if found == 0 {
        return Err(not_recognized(n));
    }
    Ok(())
}

/// One PEM block; `der` is zeroized on drop since it may be a key.
struct PemBlock {
    label: String,
    legacy_encrypted: bool,
    der: Zeroizing<Vec<u8>>,
}

/// The blocks of a PEM text, encapsulated headers allowed (to recognise `Proc-Type`).
/// `None` when a block is unterminated or its body is not base64.
fn pem_blocks(text: &str) -> Option<Vec<PemBlock>> {
    let mut blocks = Vec::new();
    let mut lines = text.lines().map(str::trim);
    while let Some(line) = lines.next() {
        let Some(label) = line
            .strip_prefix("-----BEGIN ")
            .and_then(|l| l.strip_suffix("-----"))
        else {
            continue;
        };
        let end = format!("-----END {label}-----");
        let mut body = Zeroizing::new(String::new());
        let mut legacy_encrypted = false;
        let mut closed = false;
        for line in lines.by_ref() {
            if line == end {
                closed = true;
                break;
            }
            if let Some((name, value)) = line.split_once(':') {
                if name.trim() == "Proc-Type" && value.contains("ENCRYPTED") {
                    legacy_encrypted = true;
                }
                continue;
            }
            body.push_str(line);
        }
        if !closed {
            return None;
        }
        let der = if legacy_encrypted {
            Zeroizing::new(Vec::new())
        } else {
            Zeroizing::new(
                base64::engine::general_purpose::STANDARD
                    .decode(body.as_bytes())
                    .ok()?,
            )
        };
        blocks.push(PemBlock {
            label: label.to_string(),
            legacy_encrypted,
            der,
        });
    }
    Some(blocks)
}

pub(crate) fn pem_encode(label: &str, der: &[u8]) -> Result<String> {
    let mut out = pem::encode_string(label, LineEnding::LF, der)
        .map_err(|_| Error::internal("PEM encoding failed"))?;
    if !out.ends_with('\n') {
        out.push('\n');
    }
    Ok(out)
}

/// Splits one DER TLV off `input`: `(tag, content, rest)`.
fn tlv(input: &[u8]) -> Option<(u8, &[u8], &[u8])> {
    let (&tag, rest) = input.split_first()?;
    let (&first, rest) = rest.split_first()?;
    let (len, rest) = if first < 0x80 {
        (usize::from(first), rest)
    } else {
        let width = usize::from(first & 0x7f);
        if width == 0 || width > 4 || rest.len() < width {
            return None;
        }
        let len = rest[..width]
            .iter()
            .fold(0usize, |acc, &b| (acc << 8) | usize::from(b));
        (len, &rest[width..])
    };
    if rest.len() < len {
        return None;
    }
    Some((tag, &rest[..len], &rest[len..]))
}

/// Appends a DER TLV.
fn put(out: &mut Vec<u8>, tag: u8, content: &[u8]) {
    out.push(tag);
    let len = content.len();
    if len < 0x80 {
        out.push(len as u8);
    } else {
        let bytes = len.to_be_bytes();
        let skip = bytes.iter().take_while(|&&b| b == 0).count();
        out.push(0x80 | (bytes.len() - skip) as u8);
        out.extend_from_slice(&bytes[skip..]);
    }
    out.extend_from_slice(content);
}

/// `PrivateKeyInfo` around a raw private key, built in a buffer that is wiped on drop.
fn pkcs8_wrap(algorithm: &[u8], private_key: &[u8]) -> Zeroizing<Vec<u8>> {
    let capacity = private_key.len() + algorithm.len() + 32;
    let mut octets = Zeroizing::new(Vec::with_capacity(capacity));
    put(&mut octets, TAG_OCTET_STRING, private_key);
    let mut body = Zeroizing::new(Vec::with_capacity(capacity));
    put(&mut body, TAG_INTEGER, &[0]);
    put(&mut body, TAG_SEQUENCE, algorithm);
    body.extend_from_slice(&octets);
    let mut out = Zeroizing::new(Vec::with_capacity(capacity + 8));
    put(&mut out, TAG_SEQUENCE, &body);
    out
}

/// PKCS#1 `RSAPrivateKey` to PKCS#8.
fn wrap_pkcs1(der: &[u8]) -> Option<Zeroizing<Vec<u8>>> {
    rsa_bits(der)?;
    let mut algorithm = Vec::new();
    put(&mut algorithm, TAG_OID, OID_RSA);
    put(&mut algorithm, TAG_NULL, &[]);
    Some(pkcs8_wrap(&algorithm, der))
}

/// SEC1 `ECPrivateKey` to PKCS#8, the curve taken from its parameters (else its size).
fn wrap_sec1(der: &[u8]) -> Option<Zeroizing<Vec<u8>>> {
    let curve = sec1_curve(der)?;
    let mut algorithm = Vec::new();
    put(&mut algorithm, TAG_OID, OID_EC);
    put(&mut algorithm, TAG_OID, curve);
    Some(pkcs8_wrap(&algorithm, der))
}

fn sec1_curve(der: &[u8]) -> Option<&[u8]> {
    let (TAG_SEQUENCE, body, []) = tlv(der)? else {
        return None;
    };
    let (TAG_INTEGER, _, rest) = tlv(body)? else {
        return None;
    };
    let (TAG_OCTET_STRING, scalar, rest) = tlv(rest)? else {
        return None;
    };
    if let Some((TAG_EXPLICIT_0, params, _)) = tlv(rest) {
        let (TAG_OID, curve, _) = tlv(params)? else {
            return None;
        };
        return Some(curve);
    }
    match scalar.len() {
        32 => Some(OID_P256),
        48 => Some(OID_P384),
        66 => Some(OID_P521),
        _ => None,
    }
}

/// Modulus size of a PKCS#1 `RSAPrivateKey`.
fn rsa_bits(der: &[u8]) -> Option<usize> {
    let (TAG_SEQUENCE, body, []) = tlv(der)? else {
        return None;
    };
    let (TAG_INTEGER, _, rest) = tlv(body)? else {
        return None;
    };
    let (TAG_INTEGER, modulus, _) = tlv(rest)? else {
        return None;
    };
    let modulus = match modulus.iter().position(|&b| b != 0) {
        Some(i) => &modulus[i..],
        None => return None,
    };
    Some(modulus.len() * 8 - modulus[0].leading_zeros() as usize)
}

/// The key type of an unencrypted PKCS#8 `PrivateKeyInfo`; `None` when it is not one.
fn pkcs8_kind(der: &[u8]) -> Option<String> {
    let (TAG_SEQUENCE, body, []) = tlv(der)? else {
        return None;
    };
    let (TAG_INTEGER, version, rest) = tlv(body)? else {
        return None;
    };
    if version != [0] && version != [1] {
        return None;
    }
    let (TAG_SEQUENCE, algorithm, rest) = tlv(rest)? else {
        return None;
    };
    let (TAG_OCTET_STRING, private_key, _) = tlv(rest)? else {
        return None;
    };
    let (TAG_OID, oid, params) = tlv(algorithm)? else {
        return None;
    };
    Some(match oid {
        OID_RSA => format!("rsa-{}", rsa_bits(private_key)?),
        OID_RSA_PSS => "rsa-pss".to_string(),
        OID_EC => {
            let curve = match tlv(params) {
                Some((TAG_OID, curve, _)) => curve,
                _ => sec1_curve(private_key)?,
            };
            match curve {
                OID_P256 => "ecdsa-p256".to_string(),
                OID_P384 => "ecdsa-p384".to_string(),
                OID_P521 => "ecdsa-p521".to_string(),
                other => format!("ecdsa-{}", oid_string(other)),
            }
        }
        OID_ED25519 => "ed25519".to_string(),
        OID_ED448 => "ed448".to_string(),
        other => oid_string(other),
    })
}

fn oid_string(body: &[u8]) -> String {
    Oid::new(Cow::Borrowed(body)).to_id_string()
}

/// A PFX: `SEQUENCE { INTEGER 3, ContentInfo SEQUENCE, ... }`.
fn looks_like_pfx(data: &[u8]) -> bool {
    let Some((TAG_SEQUENCE, body, [])) = tlv(data) else {
        return false;
    };
    let Some((TAG_INTEGER, [3], rest)) = tlv(body) else {
        return false;
    };
    matches!(tlv(rest), Some((TAG_SEQUENCE, _, _)))
}

/// Algorithm and key bits of a DER `SubjectPublicKeyInfo`, for comparing keys.
fn public_key_bits(spki_der: &[u8]) -> Option<Vec<u8>> {
    let (_, spki) = SubjectPublicKeyInfo::from_der(spki_der).ok()?;
    Some(leaf_public_key_bits(&spki))
}

fn leaf_public_key_bits(spki: &SubjectPublicKeyInfo<'_>) -> Vec<u8> {
    let mut out = spki.algorithm.algorithm.as_bytes().to_vec();
    out.push(0);
    out.extend_from_slice(&spki.subject_public_key.data);
    out
}

fn self_signed(cert: &X509Certificate<'_>) -> bool {
    cert.subject().as_raw() == cert.issuer().as_raw() && cert.verify_signature(None).is_ok()
}

/// DNS subject alternative names, lowercased, deduplicated and sorted.
fn dns_names(cert: &X509Certificate<'_>) -> Vec<String> {
    let mut names: Vec<String> = match cert.subject_alternative_name() {
        Ok(Some(san)) => san
            .value
            .general_names
            .iter()
            .filter_map(|name| match name {
                GeneralName::DNSName(dns) => Some(dns.to_ascii_lowercase()),
                _ => None,
            })
            .filter(|dns| !dns.is_empty())
            .collect(),
        _ => Vec::new(),
    };
    names.sort();
    names.dedup();
    names
}

/// The organization (or, with `common_name_first`, the common name) of a name, falling
/// back to the other and then to the whole name.
/// Who issued a stored certificate and the type of its key, as [`CertificateMeta`] names them.
/// Empty for what can't be read.
pub(crate) fn issuer_and_key(chain_pem: &str) -> (String, String) {
    let leaf = CertificateDer::pem_slice_iter(chain_pem.as_bytes()).next();
    let Some(Ok(leaf)) = leaf else {
        return Default::default();
    };
    let Ok((_, leaf)) = x509_parser::parse_x509_certificate(&leaf) else {
        return Default::default();
    };
    let key = leaf.public_key();
    let kind = match key.parsed() {
        Ok(PublicKey::RSA(rsa)) => format!("rsa-{}", rsa.key_size()),
        Ok(PublicKey::EC(point)) => format!("ecdsa-p{}", point.key_size()),
        _ if key.algorithm.algorithm.as_bytes() == OID_ED25519 => "ed25519".to_string(),
        _ => String::new(),
    };
    (name_label(leaf.issuer(), false), kind)
}

fn name_label(name: &X509Name<'_>, common_name_first: bool) -> String {
    let organization = name.iter_organization().find_map(|a| a.as_str().ok());
    let common_name = name.iter_common_name().find_map(|a| a.as_str().ok());
    let picked = if common_name_first {
        common_name.or(organization)
    } else {
        organization.or(common_name)
    };
    picked.map_or_else(|| name.to_string(), str::to_string)
}

/// Whether `cert`'s issuer is a root of the host's trust store and signed it.
fn issued_by_native_root(cert: &X509Certificate<'_>) -> bool {
    native_roots()
        .iter()
        .any(|root| match x509_parser::parse_x509_certificate(root) {
            Ok((_, root)) => {
                root.subject().as_raw() == cert.issuer().as_raw()
                    && cert.verify_signature(Some(root.public_key())).is_ok()
            }
            Err(_) => false,
        })
}

/// The host's trusted roots (DER), loaded once.
fn native_roots() -> &'static [Vec<u8>] {
    static ROOTS: OnceLock<Vec<Vec<u8>>> = OnceLock::new();
    ROOTS.get_or_init(|| {
        rustls_native_certs::load_native_certs()
            .certs
            .into_iter()
            .map(|der| der.as_ref().to_vec())
            .collect()
    })
}

fn date(millis: Millis) -> String {
    chrono::DateTime::from_timestamp_millis(millis)
        .map_or_else(|| millis.to_string(), |d| d.format("%Y-%m-%d").to_string())
}
