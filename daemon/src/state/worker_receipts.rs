//! Committed facts from the enrolled worker that owns a precise allocation.

use super::{apply::Ctx, db};
use crate::Result;
use crate::types::*;
use rusqlite::params;

pub(super) fn record_pod_start(
    ctx: &Ctx<'_>,
    machine: MachineId,
    start: &PodStartReceipt,
    started_at: Option<Millis>,
) -> Response {
    if db::pod_allocation_deleted(ctx.c, &start.instance, start.generation)? {
        return Ok(Outcome::Ignored);
    }
    // The certificate is checked at the receiving leader. Only the exact committed row
    // can consume this claim, even when another worker has since replaced the allocation.
    let Some(a) = db::get_alloc_at(ctx.c, &start.instance, start.generation, start.allocated_at)?
        .filter(|a| a.machine == machine)
    else {
        return Ok(Outcome::Ignored);
    };
    if !db::get_machine(ctx.c, machine)?.is_some_and(|m| m.joined) {
        return Ok(Outcome::Ignored);
    }
    let first = first_start(ctx, &a)?;
    // Also when the ready report came first: only the receipt has the measured start time.
    let earlier = super::activation::started(ctx, &a, started_at)?;
    Ok(if first || earlier {
        Outcome::Done
    } else {
        Outcome::Ignored
    })
}

/// Emits `pod.started` for the first start of allocation `a`, once. The start receipt and the
/// first ready report travel separately and may commit in either order; whichever is first
/// brings the event, so it always precedes the `pod.ready` of that start.
pub(super) fn first_start(ctx: &Ctx<'_>, a: &AllocationRecord) -> Result<bool> {
    let first = ctx
        .c
        .prepare_cached(
            "INSERT OR IGNORE INTO pod_start_receipt (instance, generation, allocated_at)
             VALUES (?1, ?2, ?3)",
        )?
        .execute(params![
            a.instance.to_string(),
            db::i(a.generation),
            db::i(a.allocated_at)
        ])?
        > 0;
    if first {
        super::rollout::pod_event(ctx, event_type::POD_STARTED, a)?;
    }
    Ok(first)
}
