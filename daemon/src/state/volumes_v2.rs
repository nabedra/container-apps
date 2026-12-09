//! Owner: P7 (volumes). `VolumeRequest` and `VolumeAnswer` on the `volume_v2` table
//! (change-map 2.7): requests emit `volume.*`, answers are matched against `pending_op`.

use super::apply::{Ctx, not_in_this_build};
use crate::types::*;
use serde_json::Value;

/// `VolumeRequest` (P7 stub).
pub(crate) fn request(ctx: &Ctx<'_>, volume_id: &str, op: VolumeOp, payload: &Value) -> Response {
    not_in_this_build("volume provisioning")
}

/// `VolumeAnswer` (P7 stub).
pub(crate) fn answer(ctx: &Ctx<'_>, volume_id: &str, answer: &VolumeAnswer) -> Response {
    not_in_this_build("volume provisioning")
}
