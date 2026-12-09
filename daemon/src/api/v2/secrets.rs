//! Owner: P5. Secrets (v2.md §11.7).
//! Stubs from the foundation: each answers `unavailable` naming the feature.

use super::{Req, unavailable};
use crate::api::http::ApiResult;

/// `GET /v2/secrets`.
pub async fn list(_r: Req) -> ApiResult {
    unavailable("listing secrets (GET /v2/secrets)")
}

/// `GET /v2/secrets/{name}`.
pub async fn get(_r: Req) -> ApiResult {
    unavailable("reading a secret (GET /v2/secrets/{name})")
}

/// `PUT /v2/secrets/{name}`.
pub async fn put(_r: Req) -> ApiResult {
    unavailable("writing a secret (PUT /v2/secrets/{name})")
}

/// `DELETE /v2/secrets/{name}`.
pub async fn remove(_r: Req) -> ApiResult {
    unavailable("removing a secret (DELETE /v2/secrets/{name})")
}

/// `POST /v2/secrets/{name}:rotate`.
pub async fn action(_r: Req) -> ApiResult {
    unavailable("secret rotation (POST /v2/secrets/{name}:rotate)")
}
