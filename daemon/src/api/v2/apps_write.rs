//! Owner: P2 (P9: metrics_push). Apps: list, get, put, remove, actions and history (v2.md §11.2).

use super::deploy::{prepare, propose, read_barrier};
use super::{Req, unavailable, voter};
use crate::api::http::{self, ApiResult};
use crate::api::pagination::Pagination;
use crate::error::Error;
use crate::types::*;
use crate::v2::wire;
use axum::extract::Path;
use axum::http::Uri;
use serde_json::{Value, json};

/// `label=key=value` filters of `GET /v2/apps` (repeatable, all must match).
fn label_filters(uri: &Uri) -> crate::Result<Vec<(String, String)>> {
    let mut out = Vec::new();
    for part in uri.query().unwrap_or("").split('&') {
        let decoded = http::query_map(Some(part));
        let Some(raw) = decoded.get("label") else {
            continue;
        };
        let Some((k, v)) = raw.split_once('=') else {
            return Err(Error::invalid_at("label", "expected key=value"));
        };
        let bad = |s: &str| s.chars().any(|c| c.is_control() || c == '"' || c == '\\');
        if k.is_empty() || k.len() > 253 || bad(k) || v.len() > 256 || bad(v) {
            return Err(Error::invalid_at("label", "not a valid label (§1)"));
        }
        out.push((k.to_string(), v.to_string()));
    }
    out.sort();
    out.dedup();
    Ok(out)
}

fn pagination(r: &Req, scope: impl serde::Serialize) -> crate::Result<Pagination> {
    let (cluster, _) = voter(&r.ctx)?;
    let raft = cluster
        .raft
        .as_ref()
        .ok_or_else(|| Error::unavailable("this machine is not a voter"))?;
    Pagination::new(
        cluster.identity.keys.vault_key()?,
        "cluster",
        cluster.identity.cluster,
        raft.pagination_epoch(),
        scope,
        http::page_request(&r.ctx.cfg, &r.query)?,
    )
}

fn not_found(app: &str) -> Error {
    Error::not_found(format!("app {app:?} not found"))
}

/// `GET /v2/apps`.
pub async fn list(uri: Uri, r: Req) -> ApiResult {
    let labels = label_filters(&uri)?;
    let page = pagination(&r, ("apps", &labels))?;
    read_barrier(&r).await?;
    let (_, state) = voter(&r.ctx)?;
    let rows = state.app_decls(&page.request, &labels)?;
    let items: Vec<Value> = rows.items.into_iter().map(|d| d.declared).collect();
    let next = page.next_token(rows.next_page_token)?;
    http::ok(&json!({"items": items, "next_page_token": next}))
}

/// `GET /v2/apps/{app_id}`.
pub async fn get(r: Req) -> ApiResult {
    let id = r.id()?.to_string();
    read_barrier(&r).await?;
    let (_, state) = voter(&r.ctx)?;
    let decl = state.app_decl(&id)?.ok_or_else(|| not_found(&id))?;
    http::ok(&decl.declared)
}

/// `PUT /v2/apps/{app_id}`.
pub async fn put(uri: Uri, r: Req) -> ApiResult {
    let id = r.id()?.to_string();
    let app: wire::App = r.json()?;
    if app.id != id {
        return Err(Error::invalid_at("id", "must equal the app ID in the path").into());
    }
    let refresh = http::flag(&r.query, "refresh_images");
    let decls = prepare(&r, std::slice::from_ref(&app), false, refresh).await?;
    let cmd = Command::DeployApps {
        apps: decls,
        expected_revision: http::if_match(&r.headers)?,
        refresh,
        batch: false,
    };
    http::ok(&propose(&r, &uri, cmd).await?)
}

/// `DELETE /v2/apps/{app_id}`.
pub async fn remove(uri: Uri, r: Req) -> ApiResult {
    let cmd = Command::RemoveDecl {
        kind: DeclKind::App,
        id: r.id()?.to_string(),
        expected_revision: http::if_match(&r.headers)?,
    };
    http::ok(&propose(&r, &uri, cmd).await?)
}

/// `POST /v2/apps/{app_id}:start|stop|restart|rollback`.
pub async fn action(uri: Uri, r: Req) -> ApiResult {
    let id = r.id()?.to_string();
    let verb = r.verb().unwrap_or_default().to_string();
    if verb != "rollback" {
        // `{}` (or nothing) for the other actions.
        if !r.body.iter().all(u8::is_ascii_whitespace) {
            let _: wire::Empty = r.json()?;
        }
    }
    // Only apps deployed through v2 have these actions here (1.0.0 apps keep `/v1`).
    let (_, state) = voter(&r.ctx)?;
    if state.app_decl(&id)?.is_none() {
        return Err(not_found(&id).into());
    }
    let cmd = match verb.as_str() {
        "start" | "stop" => Command::SetStopped {
            app: id,
            pod: None,
            stopped: verb == "stop",
            observed_at: None,
        },
        "restart" => Command::Restart {
            app: id,
            pod: None,
            observed_at: None,
        },
        "rollback" => {
            let body: wire::RollbackRequest = r.json()?;
            Command::RollbackApp {
                app: id,
                revision: body.revision,
                expected_revision: http::if_match(&r.headers)?,
            }
        }
        _ => return Err(Error::not_found(format!("no action {verb:?} on an app")).into()),
    };
    let out = propose(&r, &uri, cmd).await?;
    if matches!(verb.as_str(), "start" | "stop") {
        return http::ok(&json!({}));
    }
    http::ok(&out)
}

/// `GET /v2/apps/{app_id}/history`.
pub async fn history(Path(id): Path<String>, r: Req) -> ApiResult {
    let page = pagination(&r, ("app_history", &id))?;
    read_barrier(&r).await?;
    let (_, state) = voter(&r.ctx)?;
    let rows = state
        .app_history(&id, &page.request)?
        .ok_or_else(|| not_found(&id))?;
    let items: Vec<wire::Revision> = rows
        .items
        .into_iter()
        .map(|row| wire::Revision {
            id: row.revision,
            kind: wire::DeploymentKind::App,
            resource_id: row.resource_id,
            created_at: row.created_at,
            spec: row.spec,
            resolved_images: row
                .resolved_images
                .into_iter()
                .map(|(image, pin)| (image, pin.reference))
                .collect(),
        })
        .collect();
    let next = page.next_token(rows.next_page_token)?;
    http::ok(&json!({"items": items, "next_page_token": next}))
}

/// `POST /v2/apps/{app_id}/metrics`.
pub async fn metrics_push(_r: Req) -> ApiResult {
    unavailable("pushed app metrics (POST /v2/apps/{app_id}/metrics)")
}
