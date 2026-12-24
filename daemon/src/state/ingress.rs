//! Current problems reported by ingress machines. Healthy machines have no row.

use super::StateReader;
use super::apply::Ctx;
use crate::error::Result;
use crate::types::*;
use rusqlite::{Connection, OptionalExtension, params};

pub(crate) fn report(ctx: &Ctx<'_>, machine: MachineId, reason: Option<&str>) -> Response {
    let applied = match reason {
        Some(reason) => ctx.c.execute(
            "INSERT INTO ingress_problem (machine, reason)
             SELECT id, ?2 FROM machine WHERE id = ?1 AND joined = 1
             ON CONFLICT (machine) DO UPDATE SET reason = excluded.reason
             WHERE reason <> excluded.reason",
            params![machine.to_string(), reason],
        )?,
        None => ctx.c.execute(
            "DELETE FROM ingress_problem WHERE machine = ?1",
            [machine.to_string()],
        )?,
    };
    Ok(Outcome::Applied {
        applied: applied != 0,
    })
}

pub(super) fn remove_machine(c: &Connection, machine: MachineId) -> Result<()> {
    c.execute(
        "DELETE FROM ingress_problem WHERE machine = ?1",
        [machine.to_string()],
    )?;
    Ok(())
}

pub(crate) fn reset_for_restore(c: &Connection) -> Result<()> {
    c.execute_batch("DELETE FROM ingress_problem;")?;
    Ok(())
}

/// Echo the problem in the machine's view so it can stop reporting, or clear it on recovery.
pub(crate) fn view_section(
    state: &StateReader,
    machine: MachineId,
    extra: &mut std::collections::BTreeMap<String, serde_json::Value>,
) -> Result<()> {
    if let Some(reason) = state.ingress_problem(machine)? {
        extra.insert(crate::proxy::VIEW_KEY.into(), reason.into());
    }
    Ok(())
}

impl StateReader {
    pub fn ingress_problem(&self, machine: MachineId) -> Result<Option<String>> {
        self.read(|c| {
            Ok(
                c.prepare_cached("SELECT reason FROM ingress_problem WHERE machine = ?1")?
                    .query_row([machine.to_string()], |row| row.get(0))
                    .optional()?,
            )
        })
    }
}
