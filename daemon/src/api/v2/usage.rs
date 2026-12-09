//! Owner: P10. Usage and costs (v2.md §11.12).
//! Stubs from the foundation: each answers `unavailable` naming the feature.

use super::{Req, unavailable};
use crate::api::http::ApiResult;

/// `GET /v2/usage`.
pub async fn usage(_r: Req) -> ApiResult {
    unavailable("usage reports (GET /v2/usage)")
}

/// `POST /v2/usage:costs`.
pub async fn costs(_r: Req) -> ApiResult {
    unavailable("cost reports (POST /v2/usage:costs)")
}
