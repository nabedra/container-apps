//! Owner: P5b. Cluster webhooks (v2.md §7.4, §11.11, §14; plan `webhooks.md`).
//!
//! `PUT` normalizes on the API node (HTTPS only, events, names) for an early `invalid`, then
//! proposes one `DeployDecl`; the secret-exists check and the commit happen in apply
//! (`state/decl_webhook.rs`). Delivery itself is the leader's task (`webhooks/cluster.rs`).
//! `:test` sends one signed `webhook.test` event from this node and commits nothing.
//!
//! The daemon-local webhooks (§11.13) are not part of this package and still answer
//! `unavailable` here; the 1.0.0 routes keep serving them.

use super::deploy::{propose, read_barrier};
use super::events::cluster_pagination;
use super::{Req, unavailable, voter};
use crate::api::http::{self, ApiResult};
use crate::error::Error;
use crate::types::*;
use crate::v2::{normalize, wire};
use axum::extract::Path;
use axum::http::Uri;
use serde_json::{Value, json};

fn not_found(name: &str) -> Error {
    Error::not_found(format!("webhook {name:?} not found"))
}

/// `GET /v2/webhooks`.
pub async fn list(r: Req) -> ApiResult {
    let page = cluster_pagination(&r, "webhooks")?;
    read_barrier(&r).await?;
    let (_, state) = voter(&r.ctx)?;
    let rows = state.webhook_decls(&page.request)?;
    let items: Vec<Value> = rows.items.into_iter().map(|(_, d)| d).collect();
    let next = page.next_token(rows.next_page_token)?;
    http::ok(&json!({"items": items, "next_page_token": next}))
}

/// `GET /v2/webhooks/{name}`.
pub async fn get(r: Req) -> ApiResult {
    let name = r.id()?.to_string();
    read_barrier(&r).await?;
    let (_, state) = voter(&r.ctx)?;
    let decl = state
        .decl_declared("webhook", &name)?
        .ok_or_else(|| not_found(&name))?;
    http::ok(&decl)
}

/// `PUT /v2/webhooks/{name}`.
pub async fn put(uri: Uri, r: Req) -> ApiResult {
    let name = r.id()?.to_string();
    let spec: wire::Webhook = r.json()?;
    let n = normalize::webhook(&spec)?;
    if spec.name != name {
        return Err(Error::invalid_at("name", "must equal the webhook name in the path").into());
    }
    // Not this machine, not the daemon's own ports on a cluster machine (SEC-040).
    let (_, state) = voter(&r.ctx)?;
    crate::webhooks::target::check_declared(&r.ctx.cfg, state, &spec.url)?;
    let cmd = Command::DeployDecl {
        kind: DeclKind::Webhook,
        id: name,
        declared: n.declared,
        normalized_hash: n.hash.to_vec(),
        resolved_images: Default::default(),
        expected_revision: http::if_match(&r.headers)?,
    };
    http::ok(&propose(&r, &uri, cmd).await?)
}

/// `DELETE /v2/webhooks/{name}`.
pub async fn remove(uri: Uri, r: Req) -> ApiResult {
    let cmd = Command::RemoveDecl {
        kind: DeclKind::Webhook,
        id: r.id()?.to_string(),
        expected_revision: http::if_match(&r.headers)?,
    };
    http::ok(&propose(&r, &uri, cmd).await?)
}

/// `POST /v2/webhooks/{name}:test`: one signed `webhook.test` event (id 0) to this webhook's
/// URL only; `ok` iff the receiver answers 2xx within the timeout. Not committed, not in the
/// delivery log.
pub async fn action(r: Req) -> ApiResult {
    let name = r.id()?.to_string();
    let verb = r.verb().unwrap_or_default().to_string();
    if verb != "test" {
        return Err(Error::not_found(format!("no action {verb:?} on a webhook")).into());
    }
    if !r.body.iter().all(u8::is_ascii_whitespace) {
        let _: wire::Empty = r.json()?;
    }
    read_barrier(&r).await?;
    let (cluster, state) = voter(&r.ctx)?;
    let declared = state
        .decl_declared("webhook", &name)?
        .ok_or_else(|| not_found(&name))?;
    let spec: wire::Webhook = wire::from_value(&declared)?;
    let stored = state
        .secret(&spec.secret.secret)?
        .ok_or_else(|| Error::unavailable("the webhook's signing secret is missing"))?;
    let secret = cluster
        .identity
        .keys
        .vault_key()?
        .open(&stored.ciphertext)?;
    let event = crate::webhooks::test_event(&cluster.identity.cluster.to_string(), &name);
    let delivery = crate::webhooks::delivery_id(&name, 0);
    let targets = crate::webhooks::target::policy(&r.ctx.cfg, state)?;
    let result = crate::webhooks::deliver_event(
        &r.ctx.cfg,
        &targets,
        &spec.url,
        Some(&secret),
        &event,
        &delivery,
    )
    .await;
    drop(secret);
    let check = match result {
        Ok(status) if (200..300).contains(&status) => wire::CheckResult {
            ok: true,
            message: Some(format!("receiver answered {status}")),
        },
        Ok(status) if (300..400).contains(&status) => wire::CheckResult {
            ok: false,
            message: Some(format!(
                "receiver answered {status} (redirects are not followed)"
            )),
        },
        Ok(status) => wire::CheckResult {
            ok: false,
            message: Some(format!("receiver answered {status}")),
        },
        Err(e) => wire::CheckResult {
            ok: false,
            message: Some(e.message),
        },
    };
    http::ok(&check)
}

/// `GET /v2/webhooks/{name}/deliveries`: the replicated delivery log, newest event first.
pub async fn deliveries(Path(name): Path<String>, r: Req) -> ApiResult {
    let page = cluster_pagination(&r, ("webhook_deliveries", &name))?;
    read_barrier(&r).await?;
    let (_, state) = voter(&r.ctx)?;
    let rows = state
        .webhook_deliveries(&name, &page.request)?
        .ok_or_else(|| not_found(&name))?;
    let next = page.next_token(rows.next_page_token)?;
    http::ok(&json!({"items": rows.items, "next_page_token": next}))
}

/// `GET /v2/local/webhooks`.
pub async fn local_list(_r: Req) -> ApiResult {
    unavailable("listing local webhooks (GET /v2/local/webhooks)")
}

/// `POST /v2/local/webhooks`.
pub async fn local_create(_r: Req) -> ApiResult {
    unavailable("creating a local webhook (POST /v2/local/webhooks)")
}

/// `GET /v2/local/webhooks/{name}`.
pub async fn local_get(_r: Req) -> ApiResult {
    unavailable("reading a local webhook (GET /v2/local/webhooks/{name})")
}

/// `PUT /v2/local/webhooks/{name}`.
pub async fn local_put(_r: Req) -> ApiResult {
    unavailable("writing a local webhook (PUT /v2/local/webhooks/{name})")
}

/// `DELETE /v2/local/webhooks/{name}`.
pub async fn local_remove(_r: Req) -> ApiResult {
    unavailable("removing a local webhook (DELETE /v2/local/webhooks/{name})")
}

/// `POST /v2/local/webhooks/{name}:test`.
pub async fn local_action(_r: Req) -> ApiResult {
    unavailable("local webhook test (POST /v2/local/webhooks/{name}:test)")
}

/// `GET /v2/local/webhooks/{name}/deliveries`.
pub async fn local_deliveries(_r: Req) -> ApiResult {
    unavailable("local webhook deliveries (GET /v2/local/webhooks/{name}/deliveries)")
}
