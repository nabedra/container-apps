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
fn label_filters(r: &Req) -> crate::Result<Vec<(String, String)>> {
    let mut out = Vec::new();
    for raw in r.query_all("label") {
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

pub async fn sources(Path(id): Path<String>, r: Req) -> ApiResult {
    read_barrier(&r).await?;
    let (_, state) = voter(&r.ctx)?;
    if state.app_decl(&id)?.is_none() {
        return Err(not_found(&id).into());
    }
    let items=state.read(|c|{
        let mut stmt=c.prepare("SELECT json_extract(spec,'$.source'), json_extract(spec,'$.protocol')
            FROM resource WHERE kind='connection' AND json_extract(spec,'$.target')=? ORDER BY name")?;
        let rows=stmt.query_map([&id],|r|{
            let source:String=r.get(0)?;
            let protocol:String=r.get(1)?;
            let (kind,id)=source.strip_prefix("_job-").map(|s|("job",s)).unwrap_or(("app",source.as_str()));
            Ok(json!({"kind":kind,"id":id,"protocol":protocol}))
        })?;
        Ok(rows.collect::<rusqlite::Result<Vec<_>>>()?)
    })?;
    http::ok(&json!({"items":items,"next_page_token":null}))
}

fn not_found(app: &str) -> Error {
    Error::not_found(format!("app {app:?} not found"))
}

/// `GET /v2/apps`.
pub async fn list(r: Req) -> ApiResult {
    let labels = label_filters(&r)?;
    let page = pagination(&r, ("apps", &labels))?;
    read_barrier(&r).await?;
    let (_, state) = voter(&r.ctx)?;
    let rows = state.app_decls(&page.request, &labels)?;
    let items: Vec<Value> = rows
        .items
        .into_iter()
        .map(|d| crate::v3::public("app", d.declared, Some(d.revision)))
        .collect();
    let next = page.next_token(rows.next_page_token)?;
    http::ok(&json!({"items": items, "next_page_token": next}))
}

/// `GET /v2/apps/{app_id}`.
pub async fn get(r: Req) -> ApiResult {
    let id = r.id()?.to_string();
    read_barrier(&r).await?;
    let (_, state) = voter(&r.ctx)?;
    let decl = state.app_decl(&id)?.ok_or_else(|| not_found(&id))?;
    http::ok(&crate::v3::public(
        "app",
        decl.declared,
        Some(decl.revision),
    ))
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
    let cmd = if http::flag(&r.query, "disconnect") {
        Command::DisconnectApp {
            id: r.id()?.to_owned(),
            expected_version: http::if_match(&r.headers)?,
        }
    } else {
        Command::RemoveDecl {
            kind: DeclKind::App,
            id: r.id()?.to_string(),
            expected_revision: http::if_match(&r.headers)?,
        }
    };
    http::ok(&propose(&r, &uri, cmd).await?)
}

/// `POST /v2/apps/{app_id}:start|stop|restart|rollback`.
pub async fn action(uri: Uri, r: Req) -> ApiResult {
    let id = r.id()?.to_string();
    let verb = r.verb().unwrap_or_default().to_string();
    if verb == "set-max-runtime" {
        #[derive(serde::Deserialize)]
        #[serde(deny_unknown_fields)]
        struct RuntimeRequest {
            // Required, including when explicitly clearing a previous limit.
            max_runtime: Value,
        }
        let body: RuntimeRequest = r.json()?;
        let max_runtime = match body.max_runtime {
            Value::Null => None,
            n => Some(n.as_i64().filter(|&v| v > 0).ok_or_else(|| {
                Error::invalid_at(
                    "max_runtime",
                    "expected positive integer milliseconds or null",
                )
            })?),
        };
        read_barrier(&r).await?;
        let (_, state) = voter(&r.ctx)?;
        let cmd = Command::SetMaxRuntime {
            activation: state.app_activation(&id)?.unwrap_or_default(),
            app: id,
            max_runtime,
        };
        return http::ok(&propose(&r, &uri, cmd).await?);
    }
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
            spec: crate::v3::public("app", row.spec, None),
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

/// `POST /v2/apps/{app_id}/metrics` (P9: `scaling::api`).
pub async fn metrics_push(r: Req) -> ApiResult {
    crate::scaling::api::push(r).await
}
