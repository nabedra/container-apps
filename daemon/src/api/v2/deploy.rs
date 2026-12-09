//! Owner: P2. Batch deploys (v2.md §7, §11.1).
//! Stubs from the foundation: each answers `unavailable` naming the feature.

use super::{Req, unavailable};
use crate::api::http::ApiResult;

/// `POST /v2/apps:deploy`.
pub async fn deploy_batch(_r: Req) -> ApiResult {
    unavailable("batch deploy (POST /v2/apps:deploy)")
}
