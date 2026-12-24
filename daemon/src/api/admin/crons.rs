//! Job declarations and runtime controls. Deployments use the batch endpoint.
use super::deploy::{propose, read_barrier};
use super::events::cluster_pagination;
use super::{Req, voter};
use crate::api::http::{self, ApiResult};
use crate::contract::wire;
use crate::error::Error;
use crate::types::*;
use axum::http::Uri;
use serde_json::json;

fn not_found(id: &str) -> Error {
    Error::not_found(format!("job {id:?} not found"))
}

/// An action body: `{}` or nothing.
pub(super) fn empty_body(r: &Req) -> crate::Result<()> {
    if !r.body.iter().all(u8::is_ascii_whitespace) {
        let _: wire::Empty = r.json()?;
    }
    Ok(())
}

/// The engine key (`"scope/cron_id"`) of a declared cron, or `404`.
pub(super) fn cron_key(r: &Req, id: &str) -> crate::Result<String> {
    let (_, state) = voter(&r.ctx)?;
    state
        .cron_decl(id)?
        .map(|(_, _, key)| key)
        .ok_or_else(|| not_found(id))
}

fn job_dto(
    c: &rusqlite::Connection,
    declared: serde_json::Value,
) -> crate::Result<serde_json::Value> {
    let mut dto = crate::contract::declarations::read_decl(c, "job", declared)?;
    let (paused, incarnation): (bool, i64) = c.query_row(
        "SELECT COALESCE(s.paused,0),i.incarnation FROM job_identity i
        LEFT JOIN cron_state s ON s.cron='_crons/'||i.id WHERE i.id=?1",
        [dto["id"].as_str()],
        |r| Ok((r.get(0)?, r.get(1)?)),
    )?;
    // (1.2.6) A built-in image is declared by a word: what it stands for now.
    let builtin = dto["image"]["builtin"]
        .as_str()
        .and_then(crate::builtin::stored);
    if let Some(image) = builtin
        && let Some(id) = dto["id"].as_str()
        && let Some(pin) =
            crate::state::decl_cron::load(c, id)?.and_then(|d| d.pins.get(&image).cloned())
    {
        dto["resolved_image"] = json!(pin.reference);
    }
    dto["paused"] = json!(paused);
    dto["incarnation"] = json!(incarnation);
    Ok(dto)
}

/// `GET /v3/jobs`.
pub async fn list(r: Req) -> ApiResult {
    let page = cluster_pagination(&r, "jobs")?;
    read_barrier(&r).await?;
    let (_, state) = voter(&r.ctx)?;
    let rows = state.cron_decls(&page.request)?;
    let next = page.next_token(rows.next_page_token)?;
    let items = state.read(|c| {
        rows.items
            .into_iter()
            .map(|d| job_dto(c, d))
            .collect::<crate::Result<Vec<_>>>()
    })?;
    http::ok(&json!({"items": items, "next_page_token": next}))
}

/// `GET /v3/jobs/{id}`.
pub async fn get(r: Req) -> ApiResult {
    let id = r.id()?.to_string();
    read_barrier(&r).await?;
    let (_, state) = voter(&r.ctx)?;
    let (declared, _, _) = state.cron_decl(&id)?.ok_or_else(|| not_found(&id))?;
    http::ok(&state.read(|c| job_dto(c, declared))?)
}

/// `DELETE /v3/jobs/{id}`.
pub async fn remove(uri: Uri, r: Req) -> ApiResult {
    let cmd = Command::RemoveDecl {
        kind: DeclKind::Cron,
        id: r.id()?.to_string(),
        expected_revision: http::if_match(&r.headers)?,
    };
    http::ok(&propose(&r, &uri, cmd).await?)
}

/// `POST /v3/jobs/{id}:pause|resume`. Runtime state is kept across deploys. Resuming
/// fires the next occurrence after it; nothing missed while paused is replayed.
pub async fn action(uri: Uri, r: Req) -> ApiResult {
    let id = r.id()?.to_string();
    let verb = r.verb().unwrap_or_default().to_string();
    let paused = match verb.as_str() {
        "pause" => true,
        "resume" => false,
        _ => return Err(Error::not_found(format!("no action {verb:?} on a job")).into()),
    };
    empty_body(&r)?;
    read_barrier(&r).await?;
    let cmd = Command::SetCronPaused {
        cron: cron_key(&r, &id)?,
        paused,
    };
    propose(&r, &uri, cmd).await?;
    http::ok(&json!({}))
}
