//! A TLS handshake that takes any certificate and shows it: how the move compares what Caddy
//! serves with what the new ingress would.

use crate::types::{Millis, now_ms};
use crate::{Error, Result};
use rustls::pki_types::{CertificateDer, ServerName, UnixTime};
use std::sync::Arc;
use std::time::Duration;
use tokio::io::{AsyncRead, AsyncWrite};
use tokio_rustls::client::TlsStream;

const TIMEOUT: Duration = Duration::from_secs(10);

/// Trusts everything: it compares, and sends nothing worth protecting.
#[derive(Debug)]
struct Any(Arc<rustls::crypto::CryptoProvider>);

impl rustls::client::danger::ServerCertVerifier for Any {
    fn verify_server_cert(
        &self,
        _: &CertificateDer<'_>,
        _: &[CertificateDer<'_>],
        _: &ServerName<'_>,
        _: &[u8],
        _: UnixTime,
    ) -> std::result::Result<rustls::client::danger::ServerCertVerified, rustls::Error> {
        Ok(rustls::client::danger::ServerCertVerified::assertion())
    }
    // The server has to have the key all the same: that is half of what is compared.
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

/// The connection, and what is wrong with the certificate it was given, if anything is.
pub(super) async fn connect<S: AsyncRead + AsyncWrite + Unpin>(
    stream: S,
    domain: &str,
) -> Result<(TlsStream<S>, Option<String>)> {
    let provider = crate::auth::provider();
    let failed = |e: &dyn std::fmt::Display| Error::unavailable(format!("no TLS handshake: {e}"));
    let mut config = rustls::ClientConfig::builder_with_provider(provider.clone())
        .with_safe_default_protocol_versions()
        .map_err(|e| failed(&e))?
        .dangerous()
        .with_custom_certificate_verifier(Arc::new(Any(provider)))
        .with_no_client_auth();
    config.alpn_protocols = vec![b"http/1.1".to_vec()];
    let name = ServerName::try_from(domain.to_string()).map_err(|e| failed(&e))?;
    let connector = tokio_rustls::TlsConnector::from(Arc::new(config));
    let tls = tokio::time::timeout(TIMEOUT, connector.connect(name, stream))
        .await
        .map_err(|_| failed(&"no answer"))?
        .map_err(|e| failed(&e))?;
    let leaf = tls
        .get_ref()
        .1
        .peer_certificates()
        .and_then(|chain| chain.first())
        .cloned()
        .ok_or_else(|| failed(&"no certificate"))?;
    let wrong = fault(&leaf, domain, now_ms());
    Ok((tls, wrong))
}

/// Why `leaf` is no good for `domain` now.
fn fault(leaf: &CertificateDer<'_>, domain: &str, now: Millis) -> Option<String> {
    let Ok((_, cert)) = x509_parser::parse_x509_certificate(leaf.as_ref()) else {
        return Some("it can't be read".into());
    };
    let named = cert
        .subject_alternative_name()
        .ok()
        .flatten()
        .is_some_and(|names| {
            names.value.general_names.iter().any(|name| match name {
                x509_parser::extensions::GeneralName::DNSName(name) => {
                    crate::certificates::select::covers(&name.to_ascii_lowercase(), domain)
                }
                _ => false,
            })
        });
    if !named {
        return Some("it is for another name".into());
    }
    let seconds = now / 1_000;
    if seconds < cert.validity().not_before.timestamp() {
        return Some("it is not valid yet".into());
    }
    if seconds >= cert.validity().not_after.timestamp() {
        return Some("it has expired".into());
    }
    None
}
