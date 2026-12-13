//! Owner: P10. Price sheets (v2.md §7.5, §11.12): one per cluster, declared like any other
//! resource. `PUT` validates and normalizes on the API node for an early `invalid`, then
//! proposes one `DeployDecl` (kind `prices`, id `prices`); the cluster-revision compare, the
//! no-op check and the commit happen in apply (`state/decl_prices.rs`).

use super::deploy::{propose, read_barrier};
use super::{Req, voter};
use crate::api::http::{self, ApiResult};
use crate::error::Error;
use crate::types::*;
use crate::v2::{normalize, wire};
use axum::http::Uri;
use rusqlite::OptionalExtension;

const ID: &str = "prices";

/// `GET /v2/prices`.
pub async fn get(r: Req) -> ApiResult {
    read_barrier(&r).await?;
    let (_, state) = voter(&r.ctx)?;
    let (raw, version): (String, i64) = state.read(|c| {
        Ok(c.query_row(
            "SELECT declared,revision FROM decl WHERE kind='prices' AND id='prices'",
            [],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?
        .ok_or_else(|| Error::not_found("no price sheet is deployed"))?)
    })?;
    http::ok(&crate::v3::public(
        "prices",
        serde_json::from_str(&raw).map_err(Error::internal)?,
        Some(version as u64),
    ))
}

/// `PUT /v2/prices`.
pub async fn put(uri: Uri, r: Req) -> ApiResult {
    let spec: wire::PriceSheet = r.json()?;
    let n = normalize::prices(&spec)?;
    let cmd = Command::DeployDecl {
        kind: DeclKind::Prices,
        id: ID.into(),
        declared: n.declared,
        normalized_hash: n.hash.to_vec(),
        resolved_images: Default::default(),
        expected_revision: http::if_match(&r.headers)?,
    };
    http::ok(&propose(&r, &uri, cmd).await?)
}

/// `DELETE /v2/prices`.
pub async fn remove(uri: Uri, r: Req) -> ApiResult {
    let cmd = Command::RemoveDecl {
        kind: DeclKind::Prices,
        id: ID.into(),
        expected_revision: http::if_match(&r.headers)?,
    };
    http::ok(&propose(&r, &uri, cmd).await?)
}
