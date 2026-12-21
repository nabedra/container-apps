//! Owner: P5b. Cluster webhooks (v2.md §7.4, §11.11, §14; plan `webhooks.md`).
//!
//! `PUT` normalizes on the API node (HTTPS only, events, names) for an early `invalid`, then
//! proposes one `DeployDecl`; the secret-exists check and the commit happen in apply
//! (`state/decl_webhook.rs`). Delivery itself is the leader's task (`webhooks/cluster.rs`).
//! `:test` sends one signed `webhook.test` event from this node and commits nothing.
//!
//! The daemon-local webhooks (§11.13, `nca webhook`) are the 1.0.0 daemon-scope webhooks
//! served under `/v2/local/webhooks` (`local_*` below).

use super::deploy::{propose, read_barrier};
use super::events::{cluster_pagination, local_pagination};
use super::{Req, voter};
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
    let items = state.read(|c| {
        rows.items
            .into_iter()
            .map(|(_, d)| crate::v3::read_decl(c, "webhook", d))
            .collect::<crate::Result<Vec<_>>>()
    })?;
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
    http::ok(&state.read(|c| crate::v3::read_decl(c, "webhook", decl))?)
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
        &mut None,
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

// ───────────────────────────── daemon-local webhooks (§11.13) ─────────────────────────────
//
// The 1.0.0 daemon-scope webhooks, served as they are: stored in this daemon's `local.db`
// (`webhooks::daemon_*`), sent this daemon's own `daemon.*` events by its delivery loop
// (`webhooks::run_daemon_webhooks`, 1.0.0 batched array body, `http://` allowed), attempts
// recorded in `local.db`. Targets follow `webhooks::target::local_policy`.

/// The 1.0.0 body of a daemon-local webhook. `scope`, when sent, is `"daemon"`; `secret` is
/// `{"secret": "<literal>"}`, `null`, or the `"(set)"` a read answers, which keeps the
/// current secret (so a read, edited and written back, keeps it).
#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields)]
struct LocalBody {
    #[serde(default)]
    name: Option<String>,
    url: String,
    #[serde(default)]
    events: Vec<String>,
    #[serde(default)]
    secret: Option<Value>,
    #[serde(default)]
    scope: Option<String>,
}

/// The marker a read answers for a daemon-local webhook's secret (`webhooks::public_json`).
const SECRET_SET: &str = "(set)";

/// The webhook `body` declares, named `path_name` when the path names one.
fn local_spec(r: &Req, path_name: Option<&str>) -> crate::Result<Webhook> {
    let body: LocalBody = http::parse_body(&r.body)?;
    let name = match (body.name, path_name) {
        (Some(n), Some(p)) if n != p => {
            return Err(Error::invalid_at(
                "name",
                "must equal the webhook name in the path",
            ));
        }
        (Some(n), _) => n,
        (None, Some(p)) => p.to_string(),
        (None, None) => return Err(Error::invalid_at("name", "webhook name is required")),
    };
    crate::v2::validate::dns_label("name", &name, "webhook name")?;
    if body.scope.as_deref().is_some_and(|s| s != "daemon") {
        return Err(Error::invalid_at(
            "scope",
            "must be \"daemon\" (cluster webhooks are declared with PUT /v2/webhooks/{name})",
        ));
    }
    crate::webhooks::target::check_local_url(
        &crate::webhooks::target::local_policy(&r.ctx.cfg),
        &body.url,
    )?;
    for (i, e) in body.events.iter().enumerate() {
        if !local_event_filter(e) {
            return Err(Error::invalid_at(
                format!("events[{i}]"),
                format!(
                    "{e:?} is not a daemon event: a daemon-local webhook receives {} (or \"daemon.*\", \"*\")",
                    daemon_event_types().join(", ")
                ),
            ));
        }
    }
    let secret = match body.secret {
        None | Some(Value::Null) => None,
        Some(Value::String(s)) if s == SECRET_SET => {
            let current = crate::webhooks::daemon_get(&r.ctx.local, &name)?;
            match current.and_then(|w| w.secret) {
                Some(s) => Some(s),
                None => {
                    return Err(Error::invalid_at(
                        "secret",
                        "\"(set)\" keeps the current secret, and this webhook has none",
                    ));
                }
            }
        }
        Some(v) => match v.get("secret").and_then(Value::as_str) {
            Some(s) if !s.is_empty() && v.as_object().is_some_and(|o| o.len() == 1) => {
                Some(SecretRef {
                    secret: s.to_string(),
                })
            }
            _ => {
                return Err(Error::invalid_at(
                    "secret",
                    "must be {\"secret\": \"<signing secret>\"}, null, or \"(set)\"",
                ));
            }
        },
    };
    Ok(Webhook {
        name,
        url: body.url,
        events: body.events,
        secret,
        scope: WebhookScope::Daemon,
    })
}

/// The `daemon.*` event types: the only events in this daemon's local log.
fn daemon_event_types() -> Vec<&'static str> {
    event_type::ALL
        .iter()
        .copied()
        .filter(|t| t.starts_with("daemon."))
        .collect()
}

fn local_event_filter(e: &str) -> bool {
    e == "*" || e == "daemon.*" || daemon_event_types().contains(&e)
}

fn local_get_webhook(r: &Req, name: &str) -> crate::Result<Webhook> {
    crate::webhooks::daemon_get(&r.ctx.local, name)?.ok_or_else(|| not_found(name))
}

/// `GET /v2/local/webhooks`: this daemon's webhooks, by name.
pub async fn local_list(r: Req) -> ApiResult {
    let page = local_pagination(&r, "local_webhooks")?;
    let limit = page.request.limit.unwrap_or(100).clamp(1, 1000) as usize;
    let after = page.request.page_token.as_deref();
    let mut rows: Vec<Webhook> = crate::webhooks::daemon_list(&r.ctx.local)?
        .into_iter()
        .filter(|w| after.is_none_or(|name| w.name.as_str() > name))
        .take(limit + 1)
        .collect();
    let next = if rows.len() > limit {
        rows.truncate(limit);
        rows.last().map(|w| w.name.clone())
    } else {
        None
    };
    let items: Vec<Value> = rows.iter().map(crate::webhooks::public_json).collect();
    let next = page.next_token(next)?;
    http::ok(&json!({"items": items, "next_page_token": next}))
}

/// `POST /v2/local/webhooks`: creates the webhook, or replaces the one of that name (1.0.0).
/// A new webhook receives the events after the newest one already in the local log.
pub async fn local_create(r: Req) -> ApiResult {
    let w = local_spec(&r, None)?;
    local_store(&r, &w)?;
    http::ok(&crate::webhooks::public_json(&w))
}

/// Stores a daemon-local webhook, with an audit line when its signing key changed.
fn local_store(r: &Req, w: &Webhook) -> crate::Result<()> {
    let before = crate::webhooks::daemon_get(&r.ctx.local, &w.name)?.and_then(|w| w.secret);
    crate::webhooks::daemon_put(&r.ctx.local, w)?;
    if before != w.secret {
        let action = match w.secret {
            Some(_) => "webhook-key.set",
            None => "webhook-key.removed",
        };
        r.audit(action, &format!("local-webhook/{}", w.name));
    }
    Ok(())
}

/// `GET /v2/local/webhooks/{name}`.
pub async fn local_get(r: Req) -> ApiResult {
    let w = local_get_webhook(&r, r.id()?)?;
    http::ok(&crate::webhooks::public_json(&w))
}

/// `PUT /v2/local/webhooks/{name}`: creates or replaces it; its delivery position is kept.
pub async fn local_put(r: Req) -> ApiResult {
    let name = r.id()?.to_string();
    let w = local_spec(&r, Some(&name))?;
    local_store(&r, &w)?;
    http::ok(&crate::webhooks::public_json(&w))
}

/// `DELETE /v2/local/webhooks/{name}`.
pub async fn local_remove(r: Req) -> ApiResult {
    let name = r.id()?;
    let keyed =
        crate::webhooks::daemon_get(&r.ctx.local, name)?.is_some_and(|w| w.secret.is_some());
    crate::webhooks::daemon_delete(&r.ctx.local, name)?;
    if keyed {
        r.audit("webhook-key.removed", &format!("local-webhook/{name}"));
    }
    http::ok(&json!({"type": "done"}))
}

/// `POST /v2/local/webhooks/{name}:test`: one signed `webhook.test` event to the webhook's
/// URL, recorded in its delivery attempts (`event` 0). `{"status", "ok"}`, or `{"status":
/// null, "ok": false, "error"}` when no answer came (1.0.0 shape).
pub async fn local_action(r: Req) -> ApiResult {
    let name = r.id()?.to_string();
    let verb = r.verb().unwrap_or_default().to_string();
    if verb != "test" {
        return Err(Error::not_found(format!("no action {verb:?} on a webhook")).into());
    }
    if !r.body.iter().all(u8::is_ascii_whitespace) {
        let _: wire::Empty = r.json()?;
    }
    let w = local_get_webhook(&r, &name)?;
    let secret = crate::webhooks::daemon_secret(&w);
    let event = Event {
        seq: 0,
        event_type: event_type::WEBHOOK_TEST.into(),
        ts: now_ms(),
        data: json!({"webhook": w.name}),
    };
    let targets = crate::webhooks::target::local_policy(&r.ctx.cfg);
    let attempt = crate::webhooks::admit_test(&r.ctx.local, &w.name, true)?;
    let status = crate::webhooks::deliver_local_test(
        &w.url,
        secret.as_deref(),
        &event,
        r.ctx.cfg.webhook_timeout,
        &targets,
    )
    .await;
    crate::webhooks::finish_test(&r.ctx.local, attempt, &status)?;
    match status {
        Ok(code) => http::ok(&json!({"status": code, "ok": (200..300).contains(&code)})),
        Err(e) => http::ok(&json!({"status": null, "ok": false, "error": e.message})),
    }
}

/// `GET /v2/local/webhooks/{name}/deliveries`: this daemon's attempts for the webhook,
/// newest first (1.0.0 rows).
pub async fn local_deliveries(Path(name): Path<String>, r: Req) -> ApiResult {
    local_get_webhook(&r, &name)?;
    let page = local_pagination(&r, ("local_webhook_deliveries", &name))?;
    let rows = crate::webhooks::daemon_delivery_page(&r.ctx.local, &name, &page.request)?;
    let next = page.next_token(rows.next_page_token)?;
    http::ok(&json!({"items": rows.items, "next_page_token": next}))
}
