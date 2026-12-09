//! Owner: P2 (P9: metrics_push). Apps: list, get, put, remove, actions and history (v2.md §11.2).
//! Stubs from the foundation: each answers `unavailable` naming the feature.

use super::{Req, unavailable};
use crate::api::http::ApiResult;

/// `GET /v2/apps`.
pub async fn list(_r: Req) -> ApiResult {
    unavailable("listing apps (GET /v2/apps)")
}

/// `GET /v2/apps/{app_id}`.
pub async fn get(_r: Req) -> ApiResult {
    unavailable("reading an app (GET /v2/apps/{app_id})")
}

/// `PUT /v2/apps/{app_id}`.
pub async fn put(_r: Req) -> ApiResult {
    unavailable("deploying an app (PUT /v2/apps/{app_id})")
}

/// `DELETE /v2/apps/{app_id}`.
pub async fn remove(_r: Req) -> ApiResult {
    unavailable("removing an app (DELETE /v2/apps/{app_id})")
}

/// `POST /v2/apps/{app_id}:start|stop|restart|rollback`.
pub async fn action(_r: Req) -> ApiResult {
    unavailable("app actions (POST /v2/apps/{app_id}:start|stop|restart|rollback)")
}

/// `GET /v2/apps/{app_id}/history`.
pub async fn history(_r: Req) -> ApiResult {
    unavailable("app history (GET /v2/apps/{app_id}/history)")
}

/// `POST /v2/apps/{app_id}/metrics`.
pub async fn metrics_push(_r: Req) -> ApiResult {
    unavailable("pushed app metrics (POST /v2/apps/{app_id}/metrics)")
}
