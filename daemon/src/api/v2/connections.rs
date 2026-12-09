//! Owner: P5. Connections (v2.md §11.9).
//! Stubs from the foundation: each answers `unavailable` naming the feature.

use super::{Req, unavailable};
use crate::api::http::ApiResult;

/// `GET /v2/connections`.
pub async fn list(_r: Req) -> ApiResult {
    unavailable("listing connections (GET /v2/connections)")
}

/// `GET /v2/connections/{id}`.
pub async fn get(_r: Req) -> ApiResult {
    unavailable("reading a connection (GET /v2/connections/{id})")
}

/// `PUT /v2/connections/{id}`.
pub async fn put(_r: Req) -> ApiResult {
    unavailable("declaring a connection (PUT /v2/connections/{id})")
}

/// `DELETE /v2/connections/{id}`.
pub async fn remove(_r: Req) -> ApiResult {
    unavailable("removing a connection (DELETE /v2/connections/{id})")
}
