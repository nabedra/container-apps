//! Owner: P3 (P8: deliveries, P9: app_metrics). App status, pods and logs (v2.md §11.2).
//! Stubs from the foundation: each answers `unavailable` naming the feature.

use super::{Req, unavailable};
use crate::api::http::ApiResult;

/// `GET /v2/apps/{app_id}/status`.
pub async fn status(_r: Req) -> ApiResult {
    unavailable("app status (GET /v2/apps/{app_id}/status)")
}

/// `GET /v2/apps/{app_id}/pods`.
pub async fn pods(_r: Req) -> ApiResult {
    unavailable("app pods (GET /v2/apps/{app_id}/pods)")
}

/// `GET /v2/apps/{app_id}/logs`.
pub async fn logs(_r: Req) -> ApiResult {
    unavailable("app logs (GET /v2/apps/{app_id}/logs)")
}

/// `GET /v2/apps/{app_id}/deliveries`.
pub async fn deliveries(_r: Req) -> ApiResult {
    unavailable("handler deliveries (GET /v2/apps/{app_id}/deliveries)")
}

/// `GET /v2/apps/{app_id}/metrics` (P9: `scaling::api`).
pub async fn app_metrics(r: Req) -> ApiResult {
    crate::scaling::api::app_metrics(r).await
}
