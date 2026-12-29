use super::{denied, unavailable};
use crate::Result;
use aws_lc_rs::signature::Ed25519KeyPair;
use rcgen::{CertificateParams, DnType, Issuer, KeyPair, KeyUsagePurpose};
use rustls::pki_types::PrivatePkcs8KeyDer;
use rustls::server::{Accepted, Acceptor};
use std::sync::Arc;
use std::time::{Duration, SystemTime};
use tokio::io::AsyncReadExt;
use tokio::net::TcpStream;
use tokio_rustls::server::{StartHandshake, TlsStream};

/// Let rustls handle fragmented records and duplicate extensions. Preserve
/// the prefix so unrelated public sites can keep their end-to-end TLS.
pub(super) async fn hello(stream: &mut TcpStream, prefix: &mut Vec<u8>) -> Result<Accepted> {
    let mut acceptor = Acceptor::default();
    let mut bytes = [0; 4096];
    while prefix.len() < 65536 {
        let n = stream.read(&mut bytes).await?;
        prefix.extend_from_slice(&bytes[..n]);
        if n == 0 || prefix[0] != 22 {
            return Err(denied());
        }
        let mut part = &bytes[..n];
        while !part.is_empty() {
            if acceptor.read_tls(&mut part)? == 0 {
                return Err(denied());
            }
            if let Some(hello) = acceptor.accept().map_err(|_| denied())? {
                if !part.is_empty() {
                    return Err(denied());
                }
                return Ok(hello);
            }
        }
    }
    Err(denied())
}

pub(super) struct Authority {
    pub(super) pem: String,
    issuer: Issuer<'static, KeyPair>,
}

impl Authority {
    pub(super) fn new(seed: &[u8; 32], id: &str) -> Result<Self> {
        let pair = Ed25519KeyPair::from_seed_unchecked(seed).map_err(|_| unavailable())?;
        let document = pair.to_pkcs8().map_err(|_| unavailable())?;
        let key = KeyPair::from_pkcs8_der_and_sign_algo(
            &PrivatePkcs8KeyDer::from(document.as_ref()),
            &rcgen::PKCS_ED25519,
        )
        .map_err(|_| unavailable())?;
        let mut root = CertificateParams::default();
        root.distinguished_name
            .push(DnType::CommonName, format!("NCA proxy {id}"));
        root.is_ca = rcgen::IsCa::Ca(rcgen::BasicConstraints::Constrained(0));
        root.key_usages = vec![KeyUsagePurpose::KeyCertSign, KeyUsagePurpose::CrlSign];
        let pem = root.self_signed(&key).map_err(|_| unavailable())?.pem();
        Ok(Self {
            pem,
            issuer: Issuer::new(root, key),
        })
    }

    pub(super) async fn accept(
        &self,
        stream: TcpStream,
        hello: Accepted,
        host: &str,
    ) -> Result<TlsStream<TcpStream>> {
        let key = KeyPair::generate().map_err(|_| unavailable())?;
        let mut params = CertificateParams::new(vec![host.to_owned()]).map_err(|_| denied())?;
        let now = rcgen::date_time_ymd(1970, 1, 1)
            + SystemTime::now()
                .duration_since(SystemTime::UNIX_EPOCH)
                .map_err(|_| unavailable())?;
        params.not_before = now - Duration::from_secs(3600);
        params.not_after = now + Duration::from_secs(86400);
        params.distinguished_name = rcgen::DistinguishedName::new();
        params.extended_key_usages = vec![rcgen::ExtendedKeyUsagePurpose::ServerAuth];
        params.key_usages = vec![KeyUsagePurpose::DigitalSignature];
        let certificate = params
            .signed_by(&key, &self.issuer)
            .map_err(|_| unavailable())?;
        let mut server = rustls::ServerConfig::builder_with_provider(crate::auth::provider())
            .with_safe_default_protocol_versions()
            .map_err(|_| unavailable())?
            .with_no_client_auth()
            .with_single_cert(
                vec![certificate.der().clone()],
                PrivatePkcs8KeyDer::from(key.serialize_der()).into(),
            )
            .map_err(|_| unavailable())?;
        server.alpn_protocols.push(b"http/1.1".to_vec());
        StartHandshake::from_parts(hello, stream)
            .into_stream(Arc::new(server))
            .await
            .map_err(|_| denied())
    }
}
