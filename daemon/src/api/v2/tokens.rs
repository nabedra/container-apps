//! Owner: P1. Tokens (v2.md §11.6).
//! Stubs from the foundation: each answers `unavailable` naming the feature.

use super::{Req, unavailable};
use crate::api::http::ApiResult;

/// `GET /v2/tokens`.
pub async fn list(_r: Req) -> ApiResult {
    unavailable("listing tokens (GET /v2/tokens)")
}

/// `POST /v2/tokens`.
pub async fn create(_r: Req) -> ApiResult {
    unavailable("token creation (POST /v2/tokens)")
}

/// `POST /v2/tokens/{id}:confirm`.
pub async fn confirm(_r: Req) -> ApiResult {
    unavailable("token confirmation (POST /v2/tokens/{id}:confirm)")
}

/// `DELETE /v2/tokens/{id}`.
pub async fn revoke(_r: Req) -> ApiResult {
    unavailable("token revocation (DELETE /v2/tokens/{id})")
}
