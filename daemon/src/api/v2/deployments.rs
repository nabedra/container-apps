//! Owner: P2. Deployment records (v2.md §10).
//! Stubs from the foundation: each answers `unavailable` naming the feature.

use super::{Req, unavailable};
use crate::api::http::ApiResult;

/// `GET /v2/deployments/{deployment_id}`.
pub async fn get(_r: Req) -> ApiResult {
    unavailable("deployment status (GET /v2/deployments/{deployment_id})")
}
