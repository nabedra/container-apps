//! Owner: E. Plan: Networking ("Caddy runs with host networking on machines labelled
//! ingress=true"), Contracts (`trait Proxy`), live check step 4.
//!
//! [`Caddy`] implements [`crate::Proxy`]: runs the Caddy container (host network, data in
//! `/var/lib/nca/caddy/`) and posts the full JSON config to `127.0.0.1:2019/load` with
//! `hyper` over TCP whenever routes or ready endpoints change.
//!
//! The config has two servers: `nca_http` on :80 (plain-HTTP routes, redirects to HTTPS for
//! the rest, and the ACME HTTP-01 challenges Caddy answers there itself) and `nca_https` on
//! :443. `Route.https = true` gets a certificate from ACME, `"internal"` from Caddy's local
//! CA. Caddy skips a `/load` whose config is unchanged, so posting the same set is cheap.

use crate::types::*;
use crate::{Error, Proxy, Result};
use async_trait::async_trait;
use serde_json::{Value, json};
use std::collections::BTreeMap;
use std::sync::Arc;
use std::time::Duration;

/// The Caddy image, pinned by tag. Changing it recreates the container.
pub const CADDY_IMAGE: &str = "caddy:2.10.2";
/// The container's name; it carries label `nca.op = proxy` and no allocation.
pub const CONTAINER_NAME: &str = "nca-caddy";
/// Label value of `nca.op` on the Caddy container.
pub const OP_PROXY: &str = "proxy";
/// Label recording which image the container was created from.
pub const IMAGE_LABEL: &str = "nca.proxy.image";

const LOAD_TIMEOUT: Duration = Duration::from_secs(10);
/// Attempts of one `load` while Caddy is still starting.
const LOAD_ATTEMPTS: u32 = 5;
const LOAD_RETRY: Duration = Duration::from_secs(1);
/// How long Caddy waits for an upstream's TCP handshake before it tries another upstream.
const UPSTREAM_DIAL_TIMEOUT: &str = "1s";

pub struct Caddy {
    pub cfg: Arc<crate::NodeConfig>,
    pub runtime: Arc<dyn crate::ContainerRuntime>,
}

/// Whether a machine runs the ingress proxy: label `ingress=true` (set by `nca init` and
/// `nca join --ingress`).
pub fn is_ingress(record: &MachineRecord) -> bool {
    record.info.ingress || record.info.labels.get("ingress").map(String::as_str) == Some("true")
}

impl Caddy {
    /// Starts (or adopts) the Caddy container on an ingress machine.
    pub async fn ensure_running(&self) -> Result<()> {
        let existing: Vec<ContainerStatus> = self
            .runtime
            .list()
            .await?
            .into_iter()
            .filter(|c| {
                c.name.trim_start_matches('/') == CONTAINER_NAME
                    || c.labels.get(labels::OP).map(String::as_str) == Some(OP_PROXY)
            })
            .collect();
        let mut keep: Option<ContainerStatus> = None;
        for c in existing {
            let current = c.labels.get(IMAGE_LABEL).map(String::as_str) == Some(CADDY_IMAGE)
                && c.name.trim_start_matches('/') == CONTAINER_NAME;
            if current && keep.is_none() {
                keep = Some(c);
            } else {
                tracing::info!(container = %c.id, "removing outdated Caddy container");
                let _ = self.runtime.stop(&c.id, Duration::from_secs(10)).await;
                self.runtime.remove(&c.id).await?;
            }
        }
        if let Some(c) = keep {
            match c.state {
                ContainerState::Running | ContainerState::Restarting => return Ok(()),
                ContainerState::Created | ContainerState::Exited | ContainerState::Paused => {
                    if self.runtime.start(&c.id).await.is_ok() {
                        return Ok(());
                    }
                    let _ = self.runtime.remove(&c.id).await;
                }
                ContainerState::Removing | ContainerState::Dead => {
                    let _ = self.runtime.remove(&c.id).await;
                }
            }
        }

        let image = ImageRef(CADDY_IMAGE.to_string());
        self.runtime.pull(&image, None).await?;
        let dir = self.cfg.caddy_dir();
        for sub in ["data", "config"] {
            tokio::fs::create_dir_all(dir.join(sub)).await?;
        }
        let mut lbls = Labels::new();
        lbls.insert(labels::OP.into(), OP_PROXY.into());
        lbls.insert(IMAGE_LABEL.into(), CADDY_IMAGE.into());
        let mut env = Env::new();
        env.insert("XDG_DATA_HOME".into(), "/data".into());
        env.insert("XDG_CONFIG_HOME".into(), "/config".into());
        let spec = ContainerSpec {
            name: CONTAINER_NAME.into(),
            image,
            // `--resume` reloads the last config Caddy autosaved under /config after a
            // restart, so routes keep serving before the daemon posts again.
            command: vec!["caddy".into(), "run".into(), "--resume".into()],
            args: vec![],
            env,
            labels: lbls,
            hostname: String::new(),
            network: "host".into(),
            ip: None,
            dns: vec![],
            cpu_milli: 0,
            memory_bytes: 0,
            cpu_reserved_milli: 0,
            memory_reserved_bytes: 0,
            binds: vec![
                BindMount {
                    source: dir.join("data").to_string_lossy().into_owned(),
                    target: "/data".into(),
                    read_only: false,
                },
                BindMount {
                    source: dir.join("config").to_string_lossy().into_owned(),
                    target: "/config".into(),
                    read_only: false,
                },
            ],
            tmpfs: Default::default(),
        };
        let id = self.runtime.create(&spec).await?;
        self.runtime.start(&id).await?;
        tracing::info!(image = CADDY_IMAGE, "Caddy started");
        Ok(())
    }

    async fn post_load(&self, body: Vec<u8>) -> Result<()> {
        use http_body_util::{BodyExt, Full};
        let addr = self.cfg.caddy_admin;
        let attempt = async {
            let stream = tokio::net::TcpStream::connect(addr).await?;
            let (mut sender, conn) =
                hyper::client::conn::http1::handshake(hyper_util::rt::TokioIo::new(stream)).await?;
            let conn_task = tokio::spawn(async move {
                let _ = conn.await;
            });
            let req = hyper::Request::post("/load")
                .header(hyper::header::HOST, addr.to_string())
                .header(hyper::header::CONTENT_TYPE, "application/json")
                .body(Full::new(bytes::Bytes::from(body)))
                .map_err(|e| Error::internal(format!("caddy request: {e}")))?;
            let resp = sender.send_request(req).await?;
            let status = resp.status();
            let text = resp
                .into_body()
                .collect()
                .await
                .map(|b| b.to_bytes())
                .unwrap_or_default();
            conn_task.abort();
            if status.is_success() {
                Ok(())
            } else {
                let msg = String::from_utf8_lossy(&text);
                let msg: String = msg.chars().take(512).collect();
                Err(Error::unavailable(format!("caddy /load: {status}: {msg}")))
            }
        };
        tokio::time::timeout(LOAD_TIMEOUT, attempt)
            .await
            .map_err(|_| Error::unavailable("caddy /load timed out"))?
    }
}

/// `/api` -> `["/api", "/api/*"]`; `/` -> no path matcher.
fn path_matcher(path: &str) -> Option<Vec<String>> {
    let p = path.trim().trim_end_matches('/');
    if p.is_empty() {
        return None;
    }
    let p = if p.starts_with('/') {
        p.to_string()
    } else {
        format!("/{p}")
    };
    Some(vec![p.clone(), format!("{p}/*")])
}

fn proxy_route(r: &ResolvedRoute) -> Value {
    let mut m = serde_json::Map::new();
    m.insert("host".into(), json!([r.domain]));
    if let Some(p) = path_matcher(&r.path) {
        m.insert("path".into(), json!(p));
    }
    let handle = if r.upstreams.is_empty() {
        json!({"handler": "static_response", "status_code": 503, "body": "no ready upstream"})
    } else {
        let ups: Vec<Value> = r
            .upstreams
            .iter()
            .map(|u| json!({"dial": u.to_string()}))
            .collect();
        // An ingress whose view lags can still list a pod whose container the hosting machine
        // already removed; a SYN to that vanished address gets no answer until ARP gives up
        // (about 3 s, Caddy's default dial timeout). A short dial timeout turns it into a
        // dial error, which `retries` sends to another upstream.
        json!({
            "handler": "reverse_proxy",
            "transport": {"protocol": "http", "dial_timeout": UPSTREAM_DIAL_TIMEOUT},
            "upstreams": ups,
            "load_balancing": {
                "selection_policy": {"policy": "round_robin"},
                "retries": 2,
            },
            "health_checks": {"passive": {"fail_duration": "10s", "max_fails": 2}},
        })
    };
    json!({"match": [Value::Object(m)], "handle": [handle], "terminal": true})
}

/// The Caddy JSON config for `routes` (`https`: `true` ACME, `false` HTTP only, `"internal"`
/// Caddy's local CA).
pub fn render(routes: &[ResolvedRoute]) -> serde_json::Value {
    render_with_admin(routes, "127.0.0.1:2019")
}

fn render_with_admin(routes: &[ResolvedRoute], admin: &str) -> Value {
    // Longest path first within a domain, so the most specific route wins.
    let mut sorted: Vec<&ResolvedRoute> = routes.iter().filter(|r| !r.domain.is_empty()).collect();
    sorted.sort_by(|a, b| {
        a.domain
            .cmp(&b.domain)
            .then(
                b.path
                    .trim_end_matches('/')
                    .len()
                    .cmp(&a.path.trim_end_matches('/').len()),
            )
            .then(a.name.cmp(&b.name))
    });

    let mut http_routes: Vec<Value> = Vec::new();
    let mut https_routes: Vec<Value> = Vec::new();
    // Domain -> issuer for the HTTPS ones (a domain with both kinds of routes takes the
    // stronger: ACME over internal).
    let mut tls: BTreeMap<String, Https> = BTreeMap::new();
    for r in &sorted {
        match r.https {
            Https::Bool(false) => http_routes.push(proxy_route(r)),
            h => {
                https_routes.push(proxy_route(r));
                let e = tls.entry(r.domain.clone()).or_insert(h);
                if h == Https::Bool(true) {
                    *e = h;
                }
            }
        }
    }
    // Plain-HTTP requests for HTTPS domains are redirected (Caddy's automatic redirects are
    // off so this order is ours: HTTP routes first, then redirects, then 404).
    let redirect_hosts: Vec<&String> = tls
        .keys()
        .filter(|d| {
            !sorted
                .iter()
                .any(|r| &r.domain == *d && r.https == Https::Bool(false))
        })
        .collect();
    if !redirect_hosts.is_empty() {
        http_routes.push(json!({
            "match": [{"host": redirect_hosts}],
            "handle": [{
                "handler": "static_response",
                "status_code": 308,
                "headers": {"Location": ["https://{http.request.host}{http.request.uri}"]},
            }],
            "terminal": true,
        }));
    }
    let not_found = json!({"handle": [{"handler": "static_response", "status_code": 404}]});
    http_routes.push(not_found.clone());

    let mut servers = serde_json::Map::new();
    servers.insert(
        "nca_http".into(),
        json!({
            "listen": [":80"],
            "routes": http_routes,
            "automatic_https": {"disable": true},
        }),
    );
    if !https_routes.is_empty() {
        https_routes.push(not_found);
        servers.insert(
            "nca_https".into(),
            json!({
                "listen": [":443"],
                "routes": https_routes,
                "automatic_https": {"disable_redirects": true},
            }),
        );
    }

    let internal: Vec<&String> = tls
        .iter()
        .filter(|(_, h)| **h == Https::Named(HttpsNamed::Internal))
        .map(|(d, _)| d)
        .collect();
    let acme: Vec<&String> = tls
        .iter()
        .filter(|(_, h)| **h == Https::Bool(true))
        .map(|(d, _)| d)
        .collect();
    let mut policies = Vec::new();
    if !internal.is_empty() {
        policies.push(json!({"subjects": internal, "issuers": [{"module": "internal"}]}));
    }
    if !acme.is_empty() {
        policies.push(json!({"subjects": acme, "issuers": [{"module": "acme"}]}));
    }

    let mut apps = serde_json::Map::new();
    apps.insert("http".into(), json!({"servers": servers}));
    if !policies.is_empty() {
        apps.insert("tls".into(), json!({"automation": {"policies": policies}}));
    }
    json!({
        "admin": {"listen": admin},
        "apps": apps,
    })
}

#[async_trait]
impl Proxy for Caddy {
    async fn load(&self, routes: &[ResolvedRoute]) -> Result<()> {
        let admin = self.cfg.caddy_admin.to_string();
        let body = serde_json::to_vec(&render_with_admin(routes, &admin))?;
        let mut last = Error::unavailable("caddy /load not attempted");
        for attempt in 0..LOAD_ATTEMPTS {
            match self.post_load(body.clone()).await {
                Ok(()) => {
                    tracing::debug!(routes = routes.len(), "Caddy config loaded");
                    return Ok(());
                }
                Err(e) => {
                    tracing::debug!(attempt, error = %e, "Caddy load failed");
                    last = e;
                    if attempt == 0 {
                        // Caddy may be down: (re)start it, then retry.
                        if let Err(e) = self.ensure_running().await {
                            tracing::warn!(error = %e, "cannot start Caddy");
                        }
                    }
                    tokio::time::sleep(LOAD_RETRY).await;
                }
            }
        }
        Err(last)
    }
}
