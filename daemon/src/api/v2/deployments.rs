//! Owner: P2. Deployment records (v2.md §10).

use super::deploy::read_barrier;
use super::{Req, voter};
use crate::api::http::{self, ApiResult};
use crate::error::Error;

/// `GET /v2/deployments/{deployment_id}`: §10.2, computed from one read of the replicated
/// state; `404` for an unknown ID or after the retention. Off the runtime workers: a pending
/// app's reason takes a dry scheduling pass over the cluster (`StateReader::deployment_status`).
pub async fn get(r: Req) -> ApiResult {
    let id = r.id()?.to_string();
    read_barrier(&r).await?;
    let (_, state) = voter(&r.ctx)?;
    let reader = state.clone();
    let lookup = id.clone();
    let status =
        crate::probe::blocking(move || reader.deployment_status(&lookup, crate::types::now_ms()))
            .await
            .map_err(Error::internal)??
            .ok_or_else(|| Error::not_found(format!("deployment {id:?} not found")))?;
    http::ok(&status)
}
