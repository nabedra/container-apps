//! Owner: P4. Crons (v2.md §11.10).
//! Stubs from the foundation: each answers `unavailable` naming the feature.

use super::{Req, unavailable};
use crate::api::http::ApiResult;

/// `GET /v2/crons`.
pub async fn list(_r: Req) -> ApiResult {
    unavailable("listing crons (GET /v2/crons)")
}

/// `GET /v2/crons/{cron_id}`.
pub async fn get(_r: Req) -> ApiResult {
    unavailable("reading a cron (GET /v2/crons/{cron_id})")
}

/// `PUT /v2/crons/{cron_id}`.
pub async fn put(_r: Req) -> ApiResult {
    unavailable("declaring a cron (PUT /v2/crons/{cron_id})")
}

/// `DELETE /v2/crons/{cron_id}`.
pub async fn remove(_r: Req) -> ApiResult {
    unavailable("removing a cron (DELETE /v2/crons/{cron_id})")
}

/// `POST /v2/crons/{cron_id}:pause|resume`.
pub async fn action(_r: Req) -> ApiResult {
    unavailable("cron pause and resume (POST /v2/crons/{cron_id}:pause|resume)")
}
