//! Owner: P8 (handlers). `StartHandlerRun` and `AckHandler` (`handler_cursor`, `run` rows
//! with `event_seq`, per-run token), and `applies(event)` for the retry rule (change-map 2.6).

use super::apply::{Ctx, not_in_this_build};
use crate::types::*;

/// `StartHandlerRun` (P8 stub).
pub(crate) fn start_run(
    ctx: &Ctx<'_>,
    app: &str,
    event_seq: u64,
    job: &str,
    key: &HandlerRunKey,
) -> Response {
    not_in_this_build("event handlers")
}

/// `AckHandler` (P8 stub).
pub(crate) fn ack(ctx: &Ctx<'_>, app: &str, seq: u64, outcome: HandlerOutcome) -> Response {
    not_in_this_build("event handlers")
}
