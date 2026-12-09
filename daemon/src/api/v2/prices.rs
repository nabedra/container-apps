//! Owner: P10. Price sheets (v2.md §11.12).
//! Stubs from the foundation: each answers `unavailable` naming the feature.

use super::{Req, unavailable};
use crate::api::http::ApiResult;

/// `GET /v2/prices`.
pub async fn get(_r: Req) -> ApiResult {
    unavailable("reading prices (GET /v2/prices)")
}

/// `PUT /v2/prices`.
pub async fn put(_r: Req) -> ApiResult {
    unavailable("setting prices (PUT /v2/prices)")
}

/// `DELETE /v2/prices`.
pub async fn remove(_r: Req) -> ApiResult {
    unavailable("removing prices (DELETE /v2/prices)")
}
