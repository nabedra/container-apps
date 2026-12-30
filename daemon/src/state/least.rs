//! (1.3.1) What a pod counts for when room is counted: what it reserves, and never less than
//! 0.05 CPU and 64 MiB (plan `plans/1.3.1/limits.md`). [`at_least`] is the only place that says
//! so.
//!
//! It is used where a machine is chosen, where `apply` checks the room again, where the cluster
//! decides that it needs another machine, in what a machine has left, and in what a label quota
//! says its group reserves. An allocation, what Docker gets, what a pod shows and usage keep
//! what the pod reserves. Sandboxes and the pool for handler runs count as before.
//!
//! Controllers of 1.3.0 judge a placement by what the pods reserve. So the least starts for all
//! of them with one entry of the log, the one after which every machine runs 1.3.1 ([`begin`]):
//! the table `pod_least` has a row from there on. Whoever applies a later entry reads it.

use super::apply::Ctx;
use super::db;
use crate::error::Result;
use crate::types::{Command, MachineId, Quantity};
use rusqlite::{Connection, params};

const CPU_MILLI: u64 = 50;
const MEMORY_BYTES: u64 = 64 << 20;

/// What a pod that reserves `q` counts for.
pub(crate) fn at_least(q: Quantity) -> Quantity {
    Quantity {
        cpu_milli: q.cpu_milli.max(CPU_MILLI),
        memory_bytes: q.memory_bytes.max(MEMORY_BYTES),
        ..q
    }
}

/// How the pods on a machine are counted now: with [`at_least`], or as they reserve while a
/// machine may still run 1.3.0.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Counting {
    least: bool,
}

impl Counting {
    pub(crate) fn read(c: &Connection) -> Result<Counting> {
        let least = c
            .prepare_cached("SELECT EXISTS(SELECT 1 FROM pod_least)")?
            .query_row([], |r| r.get(0))?;
        Ok(Counting { least })
    }

    /// What a pod that reserves `q` counts for on its machine. Not for handler runs.
    pub(crate) fn of(self, q: Quantity) -> Quantity {
        if self.least { at_least(q) } else { q }
    }
}

/// Adds to `held`, the reservations on `machine`, what its pods count for beyond them.
pub(super) fn count(c: &Connection, machine: MachineId, held: &mut Quantity) -> Result<()> {
    let counting = Counting::read(c)?;
    if counting == Counting::default() {
        return Ok(());
    }
    let mut st = c.prepare_cached(
        "SELECT cpu_milli, memory_bytes FROM allocation
         WHERE machine = ?1 AND instance NOT GLOB '*/*.hr-*/*'",
    )?;
    let mut rows = st.query([machine.to_string()])?;
    while let Some(r) = rows.next()? {
        let own = Quantity {
            cpu_milli: db::u(r.get(0)?),
            memory_bytes: db::u(r.get(1)?),
            ..Default::default()
        };
        let q = counting.of(own);
        held.cpu_milli = (held.cpu_milli).saturating_add(q.cpu_milli - own.cpu_milli);
        held.memory_bytes = (held.memory_bytes).saturating_add(q.memory_bytes - own.memory_bytes);
    }
    Ok(())
}

/// The first version that counts this way.
const FIRST: &str = "1.3.1";

/// Whether the least has started: from the entry that started it on.
pub(crate) fn begun(c: &Connection) -> Result<bool> {
    Ok(Counting::read(c)?.least)
}

/// After every command that can change which versions the machines run: starts the least once
/// they all run [`FIRST`]. A controller says that it runs a version when it does, so from this
/// entry on only controllers that know the least apply the log, and it never stops again.
pub(super) fn begin(ctx: &Ctx<'_>, command: &Command) -> Result<()> {
    let versions = matches!(
        command,
        Command::RegisterMachine { .. }
            | Command::RegisterAutomaticMachine { .. }
            | Command::SetMachineState { .. }
            | Command::RemoveMachine { .. }
            | Command::ConfirmController { .. }
            | Command::Update { .. }
    );
    if versions && !begun(ctx.c)? && super::update::supports(ctx.c, FIRST)? {
        ctx.c.execute(
            "INSERT INTO pod_least (id, since) VALUES (1, ?1)",
            params![db::i(ctx.idx)],
        )?;
    }
    Ok(())
}
