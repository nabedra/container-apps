//! Owner: P4. Crons (v2.md §7.3, §11.10): list, get, deploy (`PUT`, images pinned on this
//! node as for apps, §8), remove, pause and resume. Everything state-dependent is decided in
//! apply (`state/decl_cron.rs`), so concurrent deploys converge there.

use super::deploy::{Pinner, propose, read_barrier};
use super::events::cluster_pagination;
use super::{Req, voter};
use crate::api::http::{self, ApiResult};
use crate::error::Error;
use crate::types::*;
use crate::v2::{normalize, wire};
use axum::http::Uri;
use serde_json::json;
use std::collections::BTreeMap;

fn not_found(id: &str) -> Error {
    Error::not_found(format!("cron {id:?} not found"))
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

/// `GET /v2/crons`.
pub async fn list(r: Req) -> ApiResult {
    let page = cluster_pagination(&r, "crons")?;
    read_barrier(&r).await?;
    let (_, state) = voter(&r.ctx)?;
    let rows = state.cron_decls(&page.request)?;
    let next = page.next_token(rows.next_page_token)?;
    http::ok(&json!({"items": rows.items, "next_page_token": next}))
}

/// `GET /v2/crons/{cron_id}`.
pub async fn get(r: Req) -> ApiResult {
    let id = r.id()?.to_string();
    read_barrier(&r).await?;
    let (_, state) = voter(&r.ctx)?;
    let (declared, _, _) = state.cron_decl(&id)?.ok_or_else(|| not_found(&id))?;
    http::ok(&declared)
}

/// `PUT /v2/crons/{cron_id}`: normalize, pin the image (reusing the stored pin of an
/// unchanged image string unless `refresh_images`), propose one `DeployDecl`.
pub async fn put(uri: Uri, r: Req) -> ApiResult {
    let id = r.id()?.to_string();
    let cron: wire::Cron = r.json()?;
    if cron.cron_id != id {
        return Err(Error::invalid_at("cron_id", "must equal the cron ID in the path").into());
    }
    let n = normalize::cron(&cron)?;
    let refresh = http::flag(&r.query, "refresh_images");
    let (_, state) = voter(&r.ctx)?;
    let stored = state.cron_decl(&id)?.map(|(_, pins, _)| pins);
    let mut images = BTreeMap::new();
    let mut pinner: Option<Pinner> = None;
    for image in &n.images {
        if !refresh && stored.as_ref().is_some_and(|p| p.contains_key(image)) {
            images.insert(image.clone(), ImagePin::Reuse);
            continue;
        }
        if pinner.is_none() {
            pinner = Some(Pinner::new(&r)?);
        }
        let pin = pinner
            .as_ref()
            .ok_or_else(|| Error::internal("no image resolver"))?
            .pin(image, "pod_spec.image")
            .await?;
        images.insert(
            image.clone(),
            ImagePin::Resolved {
                reference: pin.reference,
                architectures: pin.platforms,
            },
        );
    }
    let cmd = Command::DeployDecl {
        kind: DeclKind::Cron,
        id,
        declared: n.declared,
        normalized_hash: n.hash.to_vec(),
        resolved_images: images,
        expected_revision: http::if_match(&r.headers)?,
    };
    http::ok(&propose(&r, &uri, cmd).await?)
}

/// `DELETE /v2/crons/{cron_id}`.
pub async fn remove(uri: Uri, r: Req) -> ApiResult {
    let cmd = Command::RemoveDecl {
        kind: DeclKind::Cron,
        id: r.id()?.to_string(),
        expected_revision: http::if_match(&r.headers)?,
    };
    http::ok(&propose(&r, &uri, cmd).await?)
}

/// `POST /v2/crons/{cron_id}:pause|resume`: runtime state, kept across deploys. Resuming
/// fires the next occurrence after it; nothing missed while paused is replayed.
pub async fn action(uri: Uri, r: Req) -> ApiResult {
    let id = r.id()?.to_string();
    let verb = r.verb().unwrap_or_default().to_string();
    let paused = match verb.as_str() {
        "pause" => true,
        "resume" => false,
        _ => return Err(Error::not_found(format!("no action {verb:?} on a cron")).into()),
    };
    empty_body(&r)?;
    let cmd = Command::SetCronPaused {
        cron: cron_key(&r, &id)?,
        paused,
    };
    propose(&r, &uri, cmd).await?;
    http::ok(&json!({}))
}
