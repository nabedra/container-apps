//! Owner: P5. Webhooks, cluster and local (v2.md §11.11, §11.13).
//! Stubs from the foundation: each answers `unavailable` naming the feature.

use super::{Req, unavailable};
use crate::api::http::ApiResult;

/// `GET /v2/webhooks`.
pub async fn list(_r: Req) -> ApiResult {
    unavailable("listing webhooks (GET /v2/webhooks)")
}

/// `GET /v2/webhooks/{name}`.
pub async fn get(_r: Req) -> ApiResult {
    unavailable("reading a webhook (GET /v2/webhooks/{name})")
}

/// `PUT /v2/webhooks/{name}`.
pub async fn put(_r: Req) -> ApiResult {
    unavailable("declaring a webhook (PUT /v2/webhooks/{name})")
}

/// `DELETE /v2/webhooks/{name}`.
pub async fn remove(_r: Req) -> ApiResult {
    unavailable("removing a webhook (DELETE /v2/webhooks/{name})")
}

/// `POST /v2/webhooks/{name}:test`.
pub async fn action(_r: Req) -> ApiResult {
    unavailable("webhook test (POST /v2/webhooks/{name}:test)")
}

/// `GET /v2/webhooks/{name}/deliveries`.
pub async fn deliveries(_r: Req) -> ApiResult {
    unavailable("webhook deliveries (GET /v2/webhooks/{name}/deliveries)")
}

/// `GET /v2/local/webhooks`.
pub async fn local_list(_r: Req) -> ApiResult {
    unavailable("listing local webhooks (GET /v2/local/webhooks)")
}

/// `POST /v2/local/webhooks`.
pub async fn local_create(_r: Req) -> ApiResult {
    unavailable("creating a local webhook (POST /v2/local/webhooks)")
}

/// `GET /v2/local/webhooks/{name}`.
pub async fn local_get(_r: Req) -> ApiResult {
    unavailable("reading a local webhook (GET /v2/local/webhooks/{name})")
}

/// `PUT /v2/local/webhooks/{name}`.
pub async fn local_put(_r: Req) -> ApiResult {
    unavailable("writing a local webhook (PUT /v2/local/webhooks/{name})")
}

/// `DELETE /v2/local/webhooks/{name}`.
pub async fn local_remove(_r: Req) -> ApiResult {
    unavailable("removing a local webhook (DELETE /v2/local/webhooks/{name})")
}

/// `POST /v2/local/webhooks/{name}:test`.
pub async fn local_action(_r: Req) -> ApiResult {
    unavailable("local webhook test (POST /v2/local/webhooks/{name}:test)")
}

/// `GET /v2/local/webhooks/{name}/deliveries`.
pub async fn local_deliveries(_r: Req) -> ApiResult {
    unavailable("local webhook deliveries (GET /v2/local/webhooks/{name}/deliveries)")
}
