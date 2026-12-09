//! Owner: P2. Image resolution (v2.md §11.3).
//! Stubs from the foundation: each answers `unavailable` naming the feature.

use super::{Req, unavailable};
use crate::api::http::ApiResult;

/// `POST /v2/images:resolve`.
pub async fn resolve(_r: Req) -> ApiResult {
    unavailable("image resolution (POST /v2/images:resolve)")
}
