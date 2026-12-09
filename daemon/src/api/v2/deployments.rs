//! Owner: P2. Deployment records (v2.md §10).

use super::deploy::read_barrier;
use super::{Req, voter};
use crate::api::http::{self, ApiResult};
use crate::error::Error;

/// `GET /v2/deployments/{deployment_id}`: §10.2, computed from one read of the replicated
/// state; `404` for an unknown ID or after the retention.
pub async fn get(r: Req) -> ApiResult {
    let id = r.id()?.to_string();
    read_barrier(&r).await?;
    let (_, state) = voter(&r.ctx)?;
    let status = state
        .deployment_status(&id, crate::types::now_ms())?
        .ok_or_else(|| Error::not_found(format!("deployment {id:?} not found")))?;
    http::ok(&status)
}
