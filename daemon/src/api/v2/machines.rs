//! Owner: P6 (P9: cluster_metrics, metrics). Machines, resources and drains (v2.md §11.4).
//! Stubs from the foundation: each answers `unavailable` naming the feature.

use super::{Req, unavailable};
use crate::api::http::ApiResult;

/// `GET /v2/cluster/resources`.
pub async fn cluster_resources(_r: Req) -> ApiResult {
    unavailable("cluster resources (GET /v2/cluster/resources)")
}

/// `GET /v2/cluster/metrics`.
pub async fn cluster_metrics(_r: Req) -> ApiResult {
    unavailable("cluster metrics (GET /v2/cluster/metrics)")
}

/// `GET /v2/machines`.
pub async fn list(_r: Req) -> ApiResult {
    unavailable("listing machines (GET /v2/machines)")
}

/// `POST /v2/machines:invite` (owner of this function: P1). `201` Token (inactive, `value` +
/// `bootstrap`), confirmed by the SDK through `POST /v2/tokens/{id}:confirm`.
pub async fn invite(r: Req) -> ApiResult {
    let req: crate::v2::wire::InviteRequest = r.json()?;
    super::tokens::invite(&r, req).await
}

/// `GET /v2/machines/{id}`.
pub async fn get(_r: Req) -> ApiResult {
    unavailable("reading a machine (GET /v2/machines/{id})")
}

/// `POST /v2/machines/{id}:label|drain`.
pub async fn action(_r: Req) -> ApiResult {
    unavailable("machine actions (POST /v2/machines/{id}:label|drain)")
}

/// `DELETE /v2/machines/{id}`.
pub async fn remove(_r: Req) -> ApiResult {
    unavailable("removing a machine (DELETE /v2/machines/{id})")
}

/// `GET /v2/machines/{id}/resources`.
pub async fn resources(_r: Req) -> ApiResult {
    unavailable("machine resources (GET /v2/machines/{id}/resources)")
}

/// `GET /v2/machines/{id}/metrics`.
pub async fn metrics(_r: Req) -> ApiResult {
    unavailable("machine metrics (GET /v2/machines/{id}/metrics)")
}

/// `GET /v2/machines/{id}/pods`.
pub async fn pods(_r: Req) -> ApiResult {
    unavailable("machine pods (GET /v2/machines/{id}/pods)")
}

/// `GET /v2/machines/{id}/drain`.
pub async fn drain_status(_r: Req) -> ApiResult {
    unavailable("drain status (GET /v2/machines/{id}/drain)")
}
