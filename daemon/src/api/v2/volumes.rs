//! Owner: P7. Volumes and volume answers (v2.md §11.5).
//! Stubs from the foundation: each answers `unavailable` naming the feature.

use super::{Req, unavailable};
use crate::api::http::ApiResult;

/// `GET /v2/volumes`.
pub async fn list(_r: Req) -> ApiResult {
    unavailable("listing volumes (GET /v2/volumes)")
}

/// `POST /v2/volumes/{volume_id}:ready|detached|resized|deleted|failed`.
pub async fn answer(_r: Req) -> ApiResult {
    unavailable(
        "volume answers (POST /v2/volumes/{volume_id}:ready|detached|resized|deleted|failed)",
    )
}

/// `GET /v2/apps/{app_id}/volumes/{name}`.
pub async fn get(_r: Req) -> ApiResult {
    unavailable("reading a volume (GET /v2/apps/{app_id}/volumes/{name})")
}

/// `GET /v2/apps/{app_id}/volumes/{name}/status`.
pub async fn status(_r: Req) -> ApiResult {
    unavailable("volume status (GET /v2/apps/{app_id}/volumes/{name}/status)")
}
