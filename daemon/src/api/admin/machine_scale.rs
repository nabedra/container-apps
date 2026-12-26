//! The cluster's `MachineScale` (one per cluster). It is declared through `POST /v3/deploy`
//! (kind `machine_scale`); this file reads and removes it. The removal is a `RemoveDecl`
//! committed in apply (`state/decl_machine_scale.rs`), which refuses it while a responder for
//! `capacity.needed` exists.

use super::deploy::{propose, read_barrier};
use super::{Req, voter};
use crate::api::http::{self, ApiResult};
use crate::error::Error;
use crate::types::*;
use axum::http::Uri;

const ID: &str = "machine_scale";

/// `GET /v3/machine-scale`: `min`, `max`, `workers`, `joining`, `problem` and `version`.
pub async fn get(r: Req) -> ApiResult {
    read_barrier(&r).await?;
    let (cluster, state) = voter(&r.ctx)?;
    let raft = cluster
        .raft
        .as_ref()
        .ok_or_else(|| Error::unavailable("this machine is not a voter"))?;
    let status = state
        .machine_scale_status(now_ms(), &raft.membership().voters)?
        .ok_or_else(|| Error::not_found("no machine scale is deployed"))?;
    http::ok(&status)
}

/// `DELETE /v3/machine-scale`.
pub async fn remove(uri: Uri, r: Req) -> ApiResult {
    let cmd = Command::RemoveDecl {
        kind: DeclKind::MachineScale,
        id: ID.into(),
        expected_revision: http::if_match(&r.headers)?,
    };
    http::ok(&propose(&r, &uri, cmd).await?)
}
