//! (1.2.5) Cluster links (v3.md "Cluster links"): `POST /v3/links`, `GET /v3/links`, `DELETE
//! /v3/links/{id}`, and what a link itself may call ([`check_allowed`]).
//!
//! The token, the code and the key are write-only: no answer, error or log line carries them.
//! A link's scope is that of its token row (`state::links`), so a request of a link runs with
//! the checks of an API key of that scope, less the calls [`check_allowed`] refuses.

use super::deploy::{path_and_query, read_barrier, receipt};
use super::events::cluster_pagination;
use super::{Gate, Req, voter};
use crate::api::http::{self, ApiResult};
use crate::error::{Error, ErrorCode};
use crate::link::token::{LinkToken, check};
use crate::state::StateReader;
use crate::state::links::{ID_PREFIX, LinkRow};
use crate::types::*;
use crate::v2::wire;
use axum::http::{Method, StatusCode, Uri};
use base64::Engine;
use serde::{Deserialize, Serialize};
use serde_json::json;

/// The body of `POST /v3/links`. No `Debug`: the token holds a secret.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct AddBody {
    token: String,
}

/// One link as every route answers it.
#[derive(Serialize)]
struct LinkInfo {
    id: String,
    url: String,
    name: Option<String>,
    scope: wire::Scope,
    /// Of a `deploy` link only: the workloads it can still deploy.
    #[serde(skip_serializing_if = "Option::is_none")]
    workloads: Option<Vec<String>>,
    state: LinkState,
    reason: Option<String>,
    last_answer_at: Option<Millis>,
    created_at: Millis,
}

/// `None` when the link was removed since `row` was read.
fn info(state: &StateReader, row: LinkRow) -> crate::Result<Option<LinkInfo>> {
    let Some(record) = state.token_record(&TokenId(row.id.clone()))? else {
        return Ok(None);
    };
    let scope = record
        .scope()
        .ok_or_else(|| Error::internal(format!("link {} has no scope", row.id)))?;
    let workloads = match scope {
        wire::Scope::Deploy => Some(state.read(|c| crate::v3::live_grants(c, &record.labels))?),
        _ => None,
    };
    Ok(Some(LinkInfo {
        id: row.id,
        url: row.url,
        name: row.name,
        scope,
        workloads,
        state: row.state,
        reason: row.reason,
        last_answer_at: row.last_answer_at,
        created_at: row.created_at,
    }))
}

/// Proposes `cmd` with the request's idempotency key: whether it changed anything, and whether
/// this request did it (not an earlier one with the same key).
async fn propose(r: &Req, uri: &Uri, cmd: Command) -> crate::Result<(bool, bool)> {
    let (cluster, _) = voter(&r.ctx)?;
    let raft = cluster
        .raft
        .as_ref()
        .ok_or_else(|| Error::unavailable("this machine is not a voter"))?;
    let key = http::idempotency_key(
        &r.headers,
        &r.caller.token_id(),
        &r.method,
        &path_and_query(r, uri),
        &r.body,
    )?;
    let (outcome, now) = match raft.propose(cmd, key).await?? {
        Outcome::Replayed { response } => (
            serde_json::from_value(response)
                .map_err(|e| Error::internal(format!("bad stored response: {e}")))?,
            false,
        ),
        outcome => (outcome, true),
    };
    match outcome {
        Outcome::Applied { applied } => Ok((applied, now)),
        _ => Err(Error::internal("unexpected outcome of a link write")),
    }
}

/// `503` while an update is running or a machine runs a version without links: the command
/// would reach a daemon that cannot read it (`state::links`). Asked before the website is; the
/// leader asks again before it proposes.
fn check_versions(state: &StateReader) -> crate::Result<()> {
    if state.update_running()? {
        return Err(Error::unavailable(
            "an update of the cluster is running; add the link when it is over",
        ));
    }
    match state.older_daemon(crate::state::links::SINCE)? {
        Some(old) => Err(Error::unavailable(format!(
            "a machine of this cluster runs nca {old}, which does not know cluster links; add \
             the link when every machine is updated"
        ))),
        None => Ok(()),
    }
}

/// `POST /v3/links`: `201` with the new link; `200` with the link this token already made, and
/// then the website is not called.
pub async fn add(uri: Uri, r: Req) -> ApiResult {
    let body: AddBody = r.json()?;
    let token = LinkToken::decode(&body.token)?;
    drop(body);
    let code_hash = token.code_hash();
    read_barrier(&r).await?;
    let (cluster, state) = voter(&r.ctx)?;
    let retried = receipt(&r, &uri)?.is_some();
    if let Some(row) = state.link_by_code_hash(&code_hash)?
        && let Some(link) = info(state, row)?
    {
        return Ok(http::json_response(StatusCode::OK, &link));
    }
    if retried {
        return Err(Error::conflict(
            "this Idempotency-Key belongs to an earlier request and there is no link of its \
             token; send the request again with a new Idempotency-Key",
        )
        .into());
    }
    check_versions(state)?;
    if token.scope == wire::Scope::Deploy {
        state
            .read(|c| crate::v3::deployment_grants(c, &token.workloads))
            .map_err(|e| match e.code {
                ErrorCode::Invalid => Error::invalid_at("token", e.message),
                _ => e,
            })?;
    }
    let name = check(&r.ctx.cfg, Some(state), &token).await?;
    let vault = cluster.identity.keys.vault_key()?;
    let id = format!("{ID_PREFIX}{}", crate::auth::keys::new_token_id().0);
    let command = Command::PutLink {
        id: id.clone(),
        url: token.url.clone(),
        name,
        code_hash: code_hash.clone(),
        code: vault.seal(token.code.as_bytes())?,
        key: vault.seal(&crate::auth::random_bytes::<32>())?,
        token_hash: crate::auth::random_bytes::<32>().to_vec(),
        scope: token.scope.as_str().to_string(),
        workloads: token.workloads.clone(),
    };
    // Another request may have added the link of this token meanwhile: that one is the answer.
    let added = propose(&r, &uri, command).await? == (true, true);
    if added {
        r.audit("link.added", &format!("link/{id}"));
    }
    read_barrier(&r).await?;
    let link = match state.link_by_code_hash(&code_hash)? {
        Some(row) => info(state, row)?,
        None => None,
    }
    .ok_or_else(|| Error::conflict("the link was removed while it was added"))?;
    let status = if added {
        StatusCode::CREATED
    } else {
        StatusCode::OK
    };
    Ok(http::json_response(status, &link))
}

/// `GET /v3/links`: by id.
pub async fn list(r: Req) -> ApiResult {
    let page = cluster_pagination(&r, ("v3/links", r.caller.token_id().0))?;
    read_barrier(&r).await?;
    let (_, state) = voter(&r.ctx)?;
    let rows = state.links_page(&page.request)?;
    let mut items = Vec::new();
    for row in rows.items {
        items.extend(info(state, row)?);
    }
    http::ok(&wire::Page {
        items,
        next_page_token: page.next_token(rows.next_page_token)?,
    })
}

/// `DELETE /v3/links/{id}`: `{"removed": true|false}`. The website is not told.
pub async fn remove(uri: Uri, r: Req) -> ApiResult {
    let id = r.id()?.to_string();
    read_barrier(&r).await?;
    let (_, state) = voter(&r.ctx)?;
    // Nothing is proposed for an unknown link: while no link was ever added, a daemon that does
    // not know `RemoveLink` may be in the cluster. A link that exists says there is none.
    if receipt(&r, &uri)?.is_none() && state.link(&id)?.is_none() {
        return http::ok(&json!({ "removed": false }));
    }
    let (removed, now) = propose(&r, &uri, Command::RemoveLink { id: id.clone() }).await?;
    if removed && now {
        r.audit("link.removed", &format!("link/{id}"));
    }
    http::ok(&json!({ "removed": removed }))
}

/// The calls no link may make, whatever its scope, so that access that comes through a website
/// cannot outlive the link or widen itself: the routes of the machine itself and of joining, the
/// backup and the restore authority, making and revoking API keys (the confirmation of a worker
/// invite stays), and adding and removing links. `machines:invite` is refused for a controller
/// where the role is known (`scope::may_invite`).
pub(super) fn check_allowed(
    method: &Method,
    template: &str,
    verb: Option<&str>,
    gate: Gate,
) -> crate::Result<()> {
    let read = *method == Method::GET || *method == Method::HEAD;
    let refused = matches!(gate, Gate::Local | Gate::Join)
        || match template {
            "/v3/backup" | "/v3/restore-authority" => true,
            "/v3/tokens" | "/v3/links" | "/v3/links/{id}" => !read,
            "/v3/tokens/{id}" => verb != Some("confirm"),
            _ => false,
        };
    if refused {
        return Err(Error::forbidden(format!(
            "a cluster link cannot call {method} {template}"
        )));
    }
    Ok(())
}
