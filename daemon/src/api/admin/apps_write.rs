//! Owner: P2 (P9: metrics_push). Apps: list, get, remove, actions and history.

use super::deploy::{outcome_value, propose, read_barrier, receipt};
use super::events::cluster_pagination;
use super::{Req, voter};
use crate::api::http::{self, ApiResult};
use crate::contract::{validate, wire};
use crate::error::Error;
use crate::state::volumes::MAIN_POD;
use crate::types::*;
use axum::extract::Path;
use axum::http::Uri;
use serde_json::{Value, json};

/// `label=key=value` filters of `GET /v3/apps` (repeatable, all must match).
fn label_filters(r: &Req) -> crate::Result<Vec<(String, String)>> {
    let mut out = Vec::new();
    for raw in r.query_all("label") {
        let Some((k, v)) = raw.split_once('=') else {
            return Err(Error::invalid_at("label", "expected key=value"));
        };
        // Only the key enters a JSON path. SQLite binds the value as plain text.
        let bad_key = k.is_empty()
            || k.len() > 253
            || k.chars().any(|c| c.is_control() || c == '"' || c == '\\');
        // Keep accepting legacy filters up to 256 bytes as well as every declared value.
        let too_long = v.len() > 256 && v.chars().count() > validate::MAX_LABEL_VALUE_CHARS;
        if bad_key || too_long || v.chars().any(char::is_control) {
            return Err(Error::invalid_at("label", "invalid label key or value"));
        }
        out.push((k.to_string(), v.to_string()));
    }
    out.sort();
    out.dedup();
    Ok(out)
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

/// `GET /v3/apps`.
pub async fn list(r: Req) -> ApiResult {
    let labels = label_filters(&r)?;
    let page = cluster_pagination(&r, ("apps", &labels))?;
    read_barrier(&r).await?;
    let (_, state) = voter(&r.ctx)?;
    let rows = state.app_decls(&page.request, &labels)?;
    let items: Vec<Value> = rows
        .items
        .into_iter()
        .map(|d| crate::contract::declarations::public("app", d.declared, Some(d.revision)))
        .collect();
    let next = page.next_token(rows.next_page_token)?;
    http::ok(&json!({"items": items, "next_page_token": next}))
}

/// `GET /v3/apps/{app_id}`.
pub async fn get(r: Req) -> ApiResult {
    let id = r.id()?.to_string();
    read_barrier(&r).await?;
    let (_, state) = voter(&r.ctx)?;
    let decl = state.app_decl(&id)?.ok_or_else(|| not_found(&id))?;
    http::ok(&crate::contract::declarations::public(
        "app",
        decl.declared,
        Some(decl.revision),
    ))
}

/// `DELETE /v3/apps/{app_id}`.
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

/// `POST /v3/apps/{app_id}:start|stop|restart|rollback|promote|redeploy|set-max-runtime`.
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
    match verb.as_str() {
        "rollback" => return rollback(&uri, &r, &id).await,
        "promote" => return promote(&uri, &r, &id).await,
        "redeploy" => return super::batch::redeploy(&uri, &r, &id).await,
        _ => {}
    }
    // `{}` (or nothing) for the other actions.
    let _: wire::Empty = r.json_or_default()?;
    // Only declared apps have these actions.
    let (_, state) = voter(&r.ctx)?;
    if state.app_decl(&id)?.is_none() {
        return Err(not_found(&id).into());
    }
    let cmd = match verb.as_str() {
        "start" | "stop" => Command::SetStopped {
            app: id,
            stopped: verb == "stop",
            observed_at: None,
        },
        "restart" => Command::Restart {
            app: id,
            observed_at: None,
            token: state.read(|c| Ok(crate::state::steps::new_token(c)))?,
        },
        _ => return Err(Error::not_found(format!("no action {verb:?} on an app")).into()),
    };
    let out = propose(&r, &uri, cmd).await?;
    if matches!(verb.as_str(), "start" | "stop") {
        return http::ok(&json!({}));
    }
    http::ok(&out)
}

/// The answer that the key of `r` has already, for an action that reads the state before it is
/// proposed: after its commit that says something else. So the state is read first, and the
/// answer looked up before the reading counts.
fn answered(r: &Req, uri: &Uri) -> crate::Result<Option<Value>> {
    let Some(saved) = receipt(r, uri)? else {
        return Ok(None);
    };
    let outcome: Response = serde_json::from_value(saved).map_err(Error::internal)?;
    outcome_value(outcome?).map(Some)
}

/// `:rollback`: to a revision, or (1.2.12) to the version before.
async fn rollback(uri: &Uri, r: &Req, id: &str) -> ApiResult {
    let body: wire::RollbackRequest = r.json_or_default()?;
    let expected = http::if_match(&r.headers)?;
    read_barrier(r).await?;
    let (_, state) = voter(&r.ctx)?;
    let actor = r.caller.token_id();
    let target = crate::state::batch::rollback_target(state, id, body.revision, &actor, expected);
    if let Some(answer) = answered(r, uri)? {
        return http::ok(&answer);
    }
    let (revision, expected_revision) = target?;
    let cmd = Command::RollbackApp {
        app: id.to_string(),
        revision,
        expected_revision,
    };
    http::ok(&propose(r, uri, cmd).await?)
}

/// (1.2.12) `:promote`: the next step of a rollout, or the share `to`.
async fn promote(uri: &Uri, r: &Req, id: &str) -> ApiResult {
    let wire::PromoteRequest { to, from } = r.json_or_default()?;
    read_barrier(r).await?;
    let (_, state) = voter(&r.ctx)?;
    // Before it is proposed: only an app with a rollout proves that every controller knows the
    // command.
    let known = match state.app_decl(id)? {
        Some(_) => state.read(|c| crate::state::steps::promote(c, id, MAIN_POD, to, from)),
        None => Err(not_found(id)),
    };
    let rollout = match answered(r, uri)? {
        Some(answer) => answer,
        None => {
            known?;
            let cmd = Command::SetShare {
                app: id.to_string(),
                pod: MAIN_POD.to_string(),
                change: ShareChange::Promote { to, from },
            };
            propose(r, uri, cmd).await?
        }
    };
    let mut rollout = serde_json::from_value(rollout).map_err(Error::internal)?;
    let counted = state.read(|c| crate::state::steps::counted(c, id))?;
    super::apps_read::complete_rollout(r, counted.as_ref(), &mut rollout).await;
    http::ok(&rollout)
}

/// `GET /v3/apps/{app_id}/history`.
pub async fn history(Path(id): Path<String>, r: Req) -> ApiResult {
    let page = cluster_pagination(&r, ("app_history", &id))?;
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
            spec: crate::contract::declarations::public("app", row.spec, None),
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

/// `POST /v3/apps/{app_id}/metrics` (P9: `scaling::api`).
pub async fn metrics_push(r: Req) -> ApiResult {
    crate::scaling::api::push(r).await
}
