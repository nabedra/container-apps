//! Owner: P10 (usage). `RecordUsage` (upsert `usage_days`, max `seq` per machine in
//! `usage_report`) and `TrimUsage` (retention), change-map 2.7.

use super::apply::{Ctx, not_in_this_build};
use crate::types::*;

/// `RecordUsage` (P10 stub).
pub(crate) fn record(ctx: &Ctx<'_>, reports: &[UsageReport]) -> Response {
    not_in_this_build("usage accounting")
}

/// `TrimUsage` (P10 stub).
pub(crate) fn trim(ctx: &Ctx<'_>, before_day: &str) -> Response {
    not_in_this_build("usage accounting")
}
