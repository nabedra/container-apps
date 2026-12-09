//! Owner: P5. The event stream (v2.md §12).
//! Stubs from the foundation: each answers `unavailable` naming the feature.

use super::{Req, unavailable};
use crate::api::http::ApiResult;

/// `GET /v2/events`.
pub async fn events(_r: Req) -> ApiResult {
    unavailable("the event stream (GET /v2/events)")
}
