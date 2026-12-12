//! The admin API as the tests use it, through the product's own client
//! (`api::client::Client`). Paths are the plan's Contracts. Request and response bodies the
//! Contracts leave open are fixed HERE and only here, with the SDK's field names:
//! - `POST /v1/tokens` `{"scope", "expires_in"?, "max_uses"?}` -> `{"id", "token"}` (`token`
//!   is the bearer; for `scope = join` it is the encoded `JoinToken`, `ncaj_...`).
//! - `PUT /v1/secrets/{name}` `{"value"}` sets or rotates.
//! - `PUT /v1/blueprint` body = blueprint JSON -> `{"revision"}` (also `Outcome::Revision`).
//! - `POST /v1/blueprint/rollback` `{"revision"}`; `If-Match` on both.
//! - `POST …/pods/{pod}:scale` `{"replicas"}`.
//! - `POST /v1/machines/{id}:leave` `{"force"}`; `:label` `{"labels"}`.
//! - `POST /v1/apps/{app}/jobs` body = job spec -> a run `{"id", ...}`.
//! - Instances: objects with the SDK's `PodInstance` fields (`name`, `machine_id`, `ip`,
//!   `status`, `generation`, `image_digest`).
//! - Lists are either a JSON array or a page `{"items", "next_page_token"}`.

use nabedra_container_apps::api::client::{Client, Endpoint};
use nabedra_container_apps::types::*;
use nabedra_container_apps::{Error, ErrorCode, Result};
use serde_json::{Value, json};
use std::net::SocketAddr;
use std::path::PathBuf;
use std::sync::Arc;

/// A client of one node's admin API.
#[derive(Clone)]
pub struct Admin {
    pub client: Client,
}

/// An instance as the API lists it.
#[derive(Clone, Debug, PartialEq)]
pub struct InstanceView {
    pub name: String,
    pub machine: Option<MachineId>,
    pub ip: Option<String>,
    pub status: String,
    pub generation: u64,
    pub digest: Option<String>,
}

impl InstanceView {
    pub fn from_value(v: &Value) -> InstanceView {
        let s = |k: &str| v.get(k).and_then(|x| x.as_str()).map(str::to_string);
        InstanceView {
            name: s("name").or_else(|| s("id")).unwrap_or_default(),
            machine: s("machine_id")
                .or_else(|| s("machine"))
                .and_then(|m| m.parse().ok()),
            ip: s("ip"),
            status: s("status").unwrap_or_default(),
            generation: v.get("generation").and_then(|g| g.as_u64()).unwrap_or(0),
            digest: s("image_digest").or_else(|| s("digest")),
        }
    }
    pub fn is_ready(&self) -> bool {
        matches!(
            self.status.as_str(),
            "Ready" | "Running" | "ready" | "running"
        )
    }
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

    // ── cluster ──

    pub async fn status(&self) -> Result<nabedra_container_apps::api::ClusterStatus> {
        Ok(serde_json::from_value(self.get("/v1/status").await?)?)
    }
    pub async fn machines(&self) -> Result<Vec<MachineRecord>> {
        let mut out = Vec::new();
        for v in self.list_all("/v1/machines").await? {
            out.push(serde_json::from_value(v)?);
        }
        Ok(out)
    }
    pub async fn machine(&self, id: MachineId) -> Result<MachineRecord> {
        Ok(serde_json::from_value(
            self.get(&format!("/v1/machines/{id}")).await?,
        )?)
    }
    pub async fn machine_action(&self, id: MachineId, action: &str, body: Value) -> Result<Value> {
        self.post(&format!("/v1/machines/{id}:{action}"), body)
            .await
    }

    // ── blueprint ──

    pub async fn apply(
        &self,
        bp: &Blueprint,
        expected_revision: Option<u64>,
        idempotency_key: Option<&str>,
    ) -> Result<u64> {
        self.apply_prune(bp, expected_revision, idempotency_key, false)
            .await
    }
    pub async fn apply_prune(
        &self,
        bp: &Blueprint,
        expected_revision: Option<u64>,
        idempotency_key: Option<&str>,
        prune: bool,
    ) -> Result<u64> {
        let rev = expected_revision.map(|r| r.to_string());
        let mut headers: Vec<(&str, &str)> = Vec::new();
        if let Some(r) = &rev {
            headers.push(("If-Match", r));
        }
        if let Some(k) = idempotency_key {
            headers.push(("Idempotency-Key", k));
        }
        let path = if prune {
            "/v1/blueprint?prune=true"
        } else {
            "/v1/blueprint"
        };
        let v = self
            .call("PUT", path, Some(serde_json::to_value(bp)?), &headers)
            .await?;
        revision_of(&v)
    }
    pub async fn blueprint(&self) -> Result<Blueprint> {
        let v = self.get("/v1/blueprint").await?;
        // Either the bare blueprint, or `{"revision", "blueprint"}`.
        let bp = v.get("blueprint").cloned().unwrap_or(v);
        Ok(serde_json::from_value(strip_server_fields(bp))?)
    }
    pub async fn plan(&self, bp: &Blueprint) -> Result<Value> {
        self.post("/v1/blueprint/plan", serde_json::to_value(bp)?)
            .await
    }
    pub async fn history(&self) -> Result<Vec<Value>> {
        self.list_all("/v1/blueprint/history").await
    }
    pub async fn rollback(&self, revision: u64, expected_revision: Option<u64>) -> Result<u64> {
        let rev = expected_revision.map(|r| r.to_string());
        let mut headers: Vec<(&str, &str)> = Vec::new();
        if let Some(r) = &rev {
            headers.push(("If-Match", r));
        }
        let v = self
            .call(
                "POST",
                "/v1/blueprint/rollback",
                Some(json!({ "revision": revision })),
                &headers,
            )
            .await?;
        revision_of(&v)
    }
    pub async fn revision(&self) -> Result<u64> {
        Ok(self.status().await?.revision)
    }

    // ── pods and instances ──

    pub async fn scale(&self, app: &str, pod: &str, replicas: u32) -> Result<Value> {
        self.post(
            &format!("/v1/apps/{app}/pods/{pod}:scale"),
            json!({ "replicas": replicas }),
        )
        .await
    }
    pub async fn instances(&self, app: &str, pod: &str) -> Result<Vec<InstanceView>> {
        Ok(self
            .list_all(&format!("/v1/apps/{app}/pods/{pod}/instances"))
            .await?
            .iter()
            .map(InstanceView::from_value)
            .collect())
    }
    pub async fn ready_instances(&self, app: &str, pod: &str) -> Result<Vec<InstanceView>> {
        Ok(self
            .instances(app, pod)
            .await?
            .into_iter()
            .filter(InstanceView::is_ready)
            .collect())
    }

    // ── auth ──

    /// Returns `(id, bearer)`.
    pub async fn create_token(
        &self,
        scope: &str,
        expires_in: Option<&str>,
        max_uses: Option<u32>,
    ) -> Result<(String, String)> {
        let mut body = json!({ "scope": scope });
        if let Some(e) = expires_in {
            body["expires_in"] = json!(e);
        }
        if let Some(m) = max_uses {
            body["max_uses"] = json!(m);
        }
        let v = self.post("/v1/tokens", body).await?;
        let s = |k: &str| v.get(k).and_then(|x| x.as_str()).map(str::to_string);
        let id = s("id").unwrap_or_default();
        let bearer = s("token")
            .or_else(|| s("bearer"))
            .or_else(|| s("secret"))
            .ok_or_else(|| Error::invalid(format!("token response without a token: {v}")))?;
        Ok((id, bearer))
    }
    pub async fn revoke_token(&self, id: &str) -> Result<Value> {
        self.delete(&format!("/v1/tokens/{id}")).await
    }
    pub async fn set_secret(&self, name: &str, value: &str) -> Result<Value> {
        self.put(&format!("/v1/secrets/{name}"), json!({ "value": value }))
            .await
    }

    // ── events ──

    pub async fn events(&self, cursor: u64, types: &[&str]) -> Result<Vec<Event>> {
        let mut path = format!("/v1/events?cursor={cursor}");
        if !types.is_empty() {
            path.push_str(&format!("&types={}", types.join(",")));
        }
        let mut out = Vec::new();
        for v in self.list_all(&path).await? {
            out.push(serde_json::from_value(strip_event(v))?);
        }
        Ok(out)
    }
}

/// The API adds `cluster_id` and `cell` to events; `Event` has neither, and ignores them.
fn strip_event(v: Value) -> Value {
    v
}

/// Server-side additions a blueprint read may carry that the blueprint JSON does not.
fn strip_server_fields(v: Value) -> Value {
    match v {
        Value::Object(mut o) => {
            o.remove("revision");
            Value::Object(o)
        }
        v => v,
    }
}

pub fn revision_of(v: &Value) -> Result<u64> {
    v.get("revision")
        .and_then(|r| r.as_u64())
        .or_else(|| v.get("id").and_then(|r| r.as_u64()))
        .ok_or_else(|| Error::invalid(format!("no revision in {v}")))
}

/// Whether the `data` of a `pod.*` event is about `instance` (`app/pod/ordinal`, the 1.0.0
/// spelling the legacy tests keep using). 1.1.0 events carry `{pod_id, app_id, machine_id,
/// generation}` (docs/api/v2.md §12.2) and no instance: the pod id of a pod of a blueprint
/// app is `<app>:<pod>-<ordinal>:<allocation index>`, of the single pod of a v2 app
/// `<app>:<ordinal>:<allocation index>`.
pub fn pod_event_of(data: &Value, instance: &str) -> bool {
    let mut parts = instance.splitn(3, '/');
    let (Some(app), Some(pod), Some(ordinal)) = (parts.next(), parts.next(), parts.next()) else {
        return false;
    };
    let prefix = if pod == "main" {
        format!("{app}:{ordinal}:")
    } else {
        format!("{app}:{pod}-{ordinal}:")
    };
    data["app_id"] == app
        && data["pod_id"]
            .as_str()
            .is_some_and(|id| id.starts_with(&prefix))
}

/// The error code of a failed call, for assertions.
pub fn code<T: std::fmt::Debug>(r: &Result<T>) -> Option<ErrorCode> {
    r.as_ref().err().map(|e| e.code)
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
        let provider = Arc::new(rustls::crypto::ring::default_provider());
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
