//! Committed facts about a distinct restart of an existing pod container.

use super::{apply::Ctx, db};
use crate::types::*;
use rusqlite::params;

pub(super) fn record(ctx: &Ctx<'_>, machine: MachineId, receipt: &PodRestartReceipt) -> Response {
    let allocation = &receipt.allocation;
    let (Ok(generation), Ok(allocated_at)) = (
        i64::try_from(allocation.generation),
        i64::try_from(allocation.allocated_at),
    ) else {
        return Ok(Outcome::Ignored);
    };
    if allocation.instance.pod.contains('.')
        || receipt.container.0.is_empty()
        || receipt.container.0.len() > 128
        || receipt.started_at_nanos <= 0
        || db::pod_allocation_deleted(ctx.c, &allocation.instance, allocation.generation)?
    {
        return Ok(Outcome::Ignored);
    }
    let machine = machine.to_string();
    let instance = allocation.instance.to_string();
    let inserted = ctx.c.prepare_cached(
        "INSERT OR IGNORE INTO pod_restart_receipt (instance, generation, allocated_at, container, started_at_nanos)
         SELECT a.instance, a.generation, a.allocated_at, ?5, ?6
         FROM allocation a JOIN machine m ON m.id = a.machine
         WHERE a.instance = ?1 AND a.generation = ?2 AND a.allocated_at = ?3 AND m.id = ?4
         AND m.joined = 1",
    )?.execute(params![instance, generation, allocated_at, machine, receipt.container.0, receipt.started_at_nanos])?;
    if inserted == 0 {
        return Ok(Outcome::Ignored);
    }
    if let Some(a) = db::get_alloc_at(
        ctx.c,
        &allocation.instance,
        allocation.generation,
        allocation.allocated_at,
    )? {
        super::rollout::pod_event(ctx, event_type::POD_STARTED, &a)?;
    }
    Ok(Outcome::Done)
}
