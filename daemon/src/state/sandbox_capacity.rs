//! Capacity seen by scheduling, app and job admission, and the machine API.
use super::{alloc, db, machines, zones};
use crate::types::*;
use crate::{Error, Result};
use rusqlite::Connection;

pub(super) fn include(c: &Connection, machine: MachineId, used: &mut Quantity) -> Result<()> {
    let extra = c
        .prepare_cached(
            "SELECT COALESCE(SUM(cpu_milli),0),COALESCE(SUM(memory_bytes),0),
        COALESCE(SUM(disk_bytes),0) FROM sandbox_holding WHERE machine=?1",
        )?
        .query_row([machine.to_string()], |r| {
            Ok((db::u(r.get(0)?), db::u(r.get(1)?), db::u(r.get(2)?)))
        })?;
    used.cpu_milli = used.cpu_milli.saturating_add(extra.0);
    used.memory_bytes = used.memory_bytes.saturating_add(extra.1);
    used.disk_bytes = used.disk_bytes.saturating_add(extra.2);
    let snapshots: i64 = c
        .prepare_cached(
            "SELECT COALESCE(SUM(json_extract(s.record,'$.size')),0)
         FROM sandbox_snapshot s,json_each(s.record,'$.machines') m WHERE m.value=?1",
        )?
        .query_row([machine.to_string()], |r| r.get(0))?;
    used.disk_bytes = used.disk_bytes.saturating_add(db::u(snapshots));
    let saves: i64 = c
        .prepare_cached(
            "SELECT COALESCE(SUM(h.disk_bytes),0)
        FROM sandbox_holding h JOIN sandbox s USING(id)
        WHERE h.machine=?1 AND json_extract(s.record,'$.task.kind')='save'",
        )?
        .query_row([machine.to_string()], |r| r.get(0))?;
    used.disk_bytes = used.disk_bytes.saturating_add(db::u(saves));
    Ok(())
}

pub(super) fn check(c: &Connection, s: &SandboxRecord, machine: MachineId) -> Result<()> {
    let host = alloc::eligible_machine(c, machine)?;
    if host.info.facts.sandboxes.as_deref() != Some("ready")
        || !zones::Policy::current(c)?.allows(&host, machines::is_controller(c, machine)?)
    {
        return Err(Error::conflict(
            "choose a ready sandbox machine in an available zone",
        ));
    }
    alloc::check_sandbox(c, &host, s)
}

pub(super) fn pinned(c: &Connection, machine: MachineId) -> Result<bool> {
    Ok(c.prepare_cached(
        "SELECT EXISTS(
        SELECT 1 FROM sandbox_holding h JOIN sandbox s USING(id)
        WHERE h.machine=?1 AND (json_extract(s.record,'$.state')!='asleep'
            OR json_extract(s.record,'$.copied_at') IS NULL
            OR json_extract(s.record,'$.generation') IS NULL))
        OR EXISTS(SELECT 1 FROM sandbox_snapshot s,json_each(s.record,'$.machines') m
            WHERE m.value=?1 AND (NOT json_extract(s.record,'$.stored')
                OR json_extract(s.record,'$.generation') IS NULL))",
    )?
    .query_row([machine.to_string()], |r| r.get(0))?)
}
