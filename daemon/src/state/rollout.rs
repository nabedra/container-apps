//! Owner: P3 (app runtime). `SetRolloutState`: the `rollout_state` row of a failed
//! generation (change-map 2.2); the other deployment states are derived on read.

use super::apply::{Ctx, not_in_this_build};
use crate::types::*;

/// `SetRolloutState` (P3 stub).
pub(crate) fn set_state(
    ctx: &Ctx<'_>,
    app: &str,
    pod: &str,
    generation: u64,
    state: &str,
    message: Option<&str>,
) -> Response {
    not_in_this_build("rollout state")
}
