//! Owner: P5b. Connections (v2.md §7.2, §11.9; plan `connections.md`).
//!
//! `PUT` normalizes on the API node for an early `invalid`, then proposes one `DeployDecl`;
//! the app-existence check, the no-op compare and the commit happen in apply
//! (`state/decl_connection.rs`).

use super::Req;
use super::deploy::{propose, read_barrier};
use super::events::cluster_pagination;
use super::voter;
use crate::api::http::{self, ApiResult};
use crate::error::Error;
use crate::types::*;
use crate::v2::{normalize, wire};
use axum::http::Uri;
use serde_json::{Value, json};

fn not_found(id: &str) -> Error {
    Error::not_found(format!("connection {id:?} not found"))
}

/// `GET /v2/connections[?app_id=A]`.
pub async fn list(r: Req) -> ApiResult {
    let app = r.query.get("app_id").cloned().filter(|a| !a.is_empty());
    let page = cluster_pagination(&r, ("connections", &app))?;
    read_barrier(&r).await?;
    let (_, state) = voter(&r.ctx)?;
    let rows = state.connection_decls(&page.request, app.as_deref())?;
    let items: Vec<Value> = rows.items.into_iter().map(|(_, d)| d).collect();
    let next = page.next_token(rows.next_page_token)?;
    http::ok(&json!({"items": items, "next_page_token": next}))
}

/// `GET /v2/connections/{id}`.
pub async fn get(r: Req) -> ApiResult {
    let id = r.id()?.to_string();
    read_barrier(&r).await?;
    let (_, state) = voter(&r.ctx)?;
    let decl = state
        .decl_declared("connection", &id)?
        .ok_or_else(|| not_found(&id))?;
    http::ok(&decl)
}

/// `PUT /v2/connections/{id}`.
pub async fn put(uri: Uri, r: Req) -> ApiResult {
    let id = r.id()?.to_string();
    let spec: wire::Connection = r.json()?;
    let n = normalize::connection(&spec)?;
    if spec.id() != id {
        return Err(Error::invalid(format!(
            "the path ID {id:?} must equal the connection's ID {:?} (its name, else \
             \"<source>-><target>/<protocol>\")",
            spec.id()
        ))
        .into());
    }
    let cmd = Command::DeployDecl {
        kind: DeclKind::Connection,
        id,
        declared: n.declared,
        normalized_hash: n.hash.to_vec(),
        resolved_images: Default::default(),
        expected_revision: http::if_match(&r.headers)?,
    };
    http::ok(&propose(&r, &uri, cmd).await?)
}

/// `DELETE /v2/connections/{id}`.
pub async fn remove(uri: Uri, r: Req) -> ApiResult {
    let cmd = Command::RemoveDecl {
        kind: DeclKind::Connection,
        id: r.id()?.to_string(),
        expected_revision: http::if_match(&r.headers)?,
    };
    http::ok(&propose(&r, &uri, cmd).await?)
}
