//! The admin API as the tests use it, through the product's own client
//! (`api::client::Client`): the transport only (`call`, `get`, `post`, `put`, `delete`,
//! `list_all`), over the Unix socket or TLS. Every route is named by the test that calls it.
//! - Lists are either a JSON array or a page `{"items", "next_page_token"}`.

use nabedra_container_apps::Result;
use nabedra_container_apps::api::client::{Client, Endpoint};
use serde_json::Value;
use std::net::SocketAddr;
use std::path::PathBuf;

/// A client of one node's admin API.
#[derive(Clone)]
pub struct Admin {
    pub client: Client,
}

pub fn items(v: Value) -> (Vec<Value>, Option<String>) {
    match v {
        Value::Array(a) => (a, None),
        Value::Object(mut o) => {
            let next = o
                .get("next_page_token")
                .and_then(|t| t.as_str())
                .map(str::to_string);
            let items = match o.remove("items") {
                Some(Value::Array(a)) => a,
                _ => Vec::new(),
            };
            (items, next)
        }
        _ => (Vec::new(), None),
    }
}

impl Admin {
    /// Over the node's Unix socket (`Principal::Local`, admin).
    pub fn local(socket: PathBuf) -> Admin {
        Admin {
            client: Client::local(socket),
        }
    }

    /// Over TLS with a bearer token (or none). The server certificate is not checked: these
    /// tests are about the token, not the server's identity.
    pub fn tls(addr: SocketAddr, token: Option<&str>) -> Admin {
        Admin {
            client: Client {
                endpoint: Endpoint::Tls {
                    addr,
                    server_name: "localhost".into(),
                },
                token: token.map(str::to_string),
                tls: Some(tls::client_config(None)),
                bind: None,
            },
        }
    }

    /// Over TLS presenting a client certificate (peer API).
    pub fn tls_with_cert(addr: SocketAddr, cert_pem: &str, key_pem: &str) -> Admin {
        Admin {
            client: Client {
                endpoint: Endpoint::Tls {
                    addr,
                    server_name: "localhost".into(),
                },
                token: None,
                tls: Some(tls::client_config(Some((cert_pem, key_pem)))),
                bind: None,
            },
        }
    }

    pub async fn call(
        &self,
        method: &str,
        path: &str,
        body: Option<Value>,
        headers: &[(&str, &str)],
    ) -> Result<Value> {
        self.client
            .request::<Value>(method, path, body.as_ref(), headers)
            .await
    }
    pub async fn get(&self, path: &str) -> Result<Value> {
        self.call("GET", path, None, &[]).await
    }
    pub async fn post(&self, path: &str, body: Value) -> Result<Value> {
        self.call("POST", path, Some(body), &[]).await
    }
    pub async fn put(&self, path: &str, body: Value) -> Result<Value> {
        self.call("PUT", path, Some(body), &[]).await
    }
    pub async fn delete(&self, path: &str) -> Result<Value> {
        self.call("DELETE", path, None, &[]).await
    }

    /// Every item of a paginated list.
    pub async fn list_all(&self, path: &str) -> Result<Vec<Value>> {
        let mut out = Vec::new();
        let mut token: Option<String> = None;
        let sep = if path.contains('?') { '&' } else { '?' };
        for _ in 0..10_000 {
            let p = match &token {
                Some(t) => format!("{path}{sep}limit=1000&page_token={t}"),
                None => format!("{path}{sep}limit=1000"),
            };
            let (mut page, next) = items(self.get(&p).await?);
            out.append(&mut page);
            match next {
                Some(t) if !t.is_empty() => token = Some(t),
                _ => return Ok(out),
            }
        }
        Ok(out)
    }
}

pub mod tls {
    //! rustls client configs for the tests: no server verification (the tests check tokens
    //! and client certificates, not the server's name), optional client certificate.
    use base64::Engine;
    use rustls::DigitallySignedStruct;
    use rustls::client::danger::{HandshakeSignatureValid, ServerCertVerified, ServerCertVerifier};
    use rustls::pki_types::{
        CertificateDer, PrivateKeyDer, PrivatePkcs8KeyDer, ServerName, UnixTime,
    };
    use std::sync::Arc;

    #[derive(Debug)]
    struct AcceptAny(Arc<rustls::crypto::CryptoProvider>);

    impl ServerCertVerifier for AcceptAny {
        fn verify_server_cert(
            &self,
            _end_entity: &CertificateDer<'_>,
            _intermediates: &[CertificateDer<'_>],
            _server_name: &ServerName<'_>,
            _ocsp: &[u8],
            _now: UnixTime,
        ) -> Result<ServerCertVerified, rustls::Error> {
            Ok(ServerCertVerified::assertion())
        }
        fn verify_tls12_signature(
            &self,
            message: &[u8],
            cert: &CertificateDer<'_>,
            dss: &DigitallySignedStruct,
        ) -> Result<HandshakeSignatureValid, rustls::Error> {
            rustls::crypto::verify_tls12_signature(
                message,
                cert,
                dss,
                &self.0.signature_verification_algorithms,
            )
        }
        fn verify_tls13_signature(
            &self,
            message: &[u8],
            cert: &CertificateDer<'_>,
            dss: &DigitallySignedStruct,
        ) -> Result<HandshakeSignatureValid, rustls::Error> {
            rustls::crypto::verify_tls13_signature(
                message,
                cert,
                dss,
                &self.0.signature_verification_algorithms,
            )
        }
        fn supported_verify_schemes(&self) -> Vec<rustls::SignatureScheme> {
            self.0.signature_verification_algorithms.supported_schemes()
        }
    }

    /// DER blocks of every PEM section labelled `label`.
    pub fn pem_blocks(pem: &str, label: &str) -> Vec<Vec<u8>> {
        let begin = format!("-----BEGIN {label}-----");
        let end = format!("-----END {label}-----");
        let mut out = Vec::new();
        let mut rest = pem;
        while let Some(b) = rest.find(&begin) {
            let after = &rest[b + begin.len()..];
            let Some(e) = after.find(&end) else { break };
            let body: String = after[..e].chars().filter(|c| !c.is_whitespace()).collect();
            if let Ok(der) = base64::engine::general_purpose::STANDARD.decode(body) {
                out.push(der);
            }
            rest = &after[e + end.len()..];
        }
        out
    }

    pub fn client_config(cert: Option<(&str, &str)>) -> Arc<rustls::ClientConfig> {
        let provider = Arc::new(rustls::crypto::aws_lc_rs::default_provider());
        let builder = rustls::ClientConfig::builder_with_provider(provider.clone())
            .with_safe_default_protocol_versions()
            .expect("tls versions")
            .dangerous()
            .with_custom_certificate_verifier(Arc::new(AcceptAny(provider)));
        let cfg = match cert {
            None => builder.with_no_client_auth(),
            Some((cert_pem, key_pem)) => {
                let certs: Vec<CertificateDer<'static>> = pem_blocks(cert_pem, "CERTIFICATE")
                    .into_iter()
                    .map(CertificateDer::from)
                    .collect();
                let key = pem_blocks(key_pem, "PRIVATE KEY")
                    .into_iter()
                    .next()
                    .expect("PKCS#8 private key in PEM");
                builder
                    .with_client_auth_cert(
                        certs,
                        PrivateKeyDer::Pkcs8(PrivatePkcs8KeyDer::from(key)),
                    )
                    .expect("client certificate")
            }
        };
        Arc::new(cfg)
    }
}
