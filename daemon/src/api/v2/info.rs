//! Owner: P1. Cluster identity and status (v2.md §11.1).
//! Stubs from the foundation: each answers `unavailable` naming the feature.

use super::{Req, unavailable};
use crate::api::http::ApiResult;

/// `GET /v2/info`.
pub async fn info(_r: Req) -> ApiResult {
    unavailable("cluster info (GET /v2/info)")
}

/// `GET /v2/cluster/status`.
pub async fn cluster_status(_r: Req) -> ApiResult {
    unavailable("cluster status (GET /v2/cluster/status)")
}
