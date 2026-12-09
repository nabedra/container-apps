//! Owner: P5. Registry logins (v2.md §11.8).
//! Stubs from the foundation: each answers `unavailable` naming the feature.

use super::{Req, unavailable};
use crate::api::http::ApiResult;

/// `GET /v2/registries`.
pub async fn list(_r: Req) -> ApiResult {
    unavailable("listing registries (GET /v2/registries)")
}

/// `GET /v2/registries/{host}`.
pub async fn get(_r: Req) -> ApiResult {
    unavailable("reading a registry (GET /v2/registries/{host})")
}

/// `PUT /v2/registries/{host}`.
pub async fn put(_r: Req) -> ApiResult {
    unavailable("registry login (PUT /v2/registries/{host})")
}

/// `DELETE /v2/registries/{host}`.
pub async fn remove(_r: Req) -> ApiResult {
    unavailable("removing a registry (DELETE /v2/registries/{host})")
}

/// `POST /v2/registries/{host}:test`.
pub async fn action(_r: Req) -> ApiResult {
    unavailable("registry test (POST /v2/registries/{host}:test)")
}
