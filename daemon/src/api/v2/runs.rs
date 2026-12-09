//! Owner: P4 (P10: run usage). Runs (v2.md §11.10).
//! Stubs from the foundation: each answers `unavailable` naming the feature.

use super::{Req, unavailable};
use crate::api::http::ApiResult;

/// `POST /v2/crons/{cron_id}/runs`.
pub async fn trigger(_r: Req) -> ApiResult {
    unavailable("triggering a cron run (POST /v2/crons/{cron_id}/runs)")
}

/// `GET /v2/runs`.
pub async fn list(_r: Req) -> ApiResult {
    unavailable("listing runs (GET /v2/runs)")
}

/// `GET /v2/runs/{run_id}`.
pub async fn get(_r: Req) -> ApiResult {
    unavailable("reading a run (GET /v2/runs/{run_id})")
}

/// `POST /v2/runs/{run_id}:cancel`.
pub async fn action(_r: Req) -> ApiResult {
    unavailable("run cancellation (POST /v2/runs/{run_id}:cancel)")
}

/// `GET /v2/runs/{run_id}/logs`.
pub async fn logs(_r: Req) -> ApiResult {
    unavailable("run logs (GET /v2/runs/{run_id}/logs)")
}
