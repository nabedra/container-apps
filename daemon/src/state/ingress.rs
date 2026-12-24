//! (1.2.6) Where each ingress machine stands in the move from Caddy to the ingress of nca
//! (`plans/1.2.6/README.md`): one `ingress_machine` row for each machine that has handed over
//! what Caddy kept for it.
//!
//! A machine asks for nothing: it commits [`hand_over`], the leader lets one machine at a time
//! switch and records how that went ([`moved`]). A machine without Caddy is `ours` as soon as it
//! hands over. A row goes with its machine, and a restored cluster has none.
//!
//! A machine that was `ours` once has moved for good, whatever it says later: nothing is taken from
//! it any more ([`still_moves`]) and nothing waits for it.
//!
//! **Older daemons.** One before [`super::SINCE_126`] can decode neither command, so both wait
//! until none is in the cluster (`raft::write_entry_at`), and until then the table is empty.

use super::apply::Ctx;
use super::{StateReader, db};
use crate::error::Result;
use crate::types::*;
use rusqlite::{Connection, OptionalExtension, Row, params};
use std::collections::BTreeSet;

/// One ingress machine that has handed over, or that the leader gave up waiting for.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct IngressMachine {
    pub machine: MachineId,
    /// When it last gave the cluster what Caddy kept.
    pub handed_over: Option<Millis>,
    pub state: IngressState,
    /// The leave to switch that it got last; 0 before the first.
    pub attempt: u64,
    /// When `state` or `attempt` last changed.
    pub since: Millis,
    /// Why it stays with Caddy, or what is wrong with ours.
    pub reason: Option<String>,
    /// It was `ours` once.
    pub moved: bool,
}

impl IngressMachine {
    /// Whether the first orders for certificates need not wait for it: it has moved, or it had its
    /// turn and Caddy, which gets its own certificates, goes on there.
    fn settled(&self) -> bool {
        self.moved
            || match self.state {
                IngressState::Ours | IngressState::Failed => true,
                IngressState::Caddy => self.attempt > 0,
                IngressState::Switching => self.attempt > 1,
            }
    }
}

const COLUMNS: &str = "machine, handed_over, state, attempt, since, reason, moved";

fn from_row(r: &Row<'_>) -> rusqlite::Result<IngressMachine> {
    let text = |column: usize, what: String| {
        rusqlite::Error::FromSqlConversionFailure(column, rusqlite::types::Type::Text, what.into())
    };
    let machine: String = r.get(0)?;
    let state: String = r.get(2)?;
    Ok(IngressMachine {
        machine: machine
            .parse()
            .map_err(|_| text(0, format!("bad machine {machine:?}")))?,
        handed_over: r.get(1)?,
        state: IngressState::parse(&state)
            .ok_or_else(|| text(2, format!("unknown ingress state {state:?}")))?,
        attempt: db::u(r.get(3)?),
        since: r.get(4)?,
        reason: r.get(5)?,
        moved: r.get(6)?,
    })
}

fn row(c: &Connection, machine: MachineId) -> Result<Option<IngressMachine>> {
    Ok(c.prepare_cached(&format!(
        "SELECT {COLUMNS} FROM ingress_machine WHERE machine = ?1"
    ))?
    .query_row([machine.to_string()], from_row)
    .optional()?)
}

fn rows(c: &Connection) -> Result<Vec<IngressMachine>> {
    let mut st = c.prepare_cached(&format!("SELECT {COLUMNS} FROM ingress_machine"))?;
    let rows = st.query_map([], from_row)?;
    let mut rows = rows.collect::<rusqlite::Result<Vec<_>>>()?;
    rows.sort_by_key(|row| row.machine);
    Ok(rows)
}

fn is_member(c: &Connection, machine: MachineId) -> Result<bool> {
    Ok(
        c.prepare_cached("SELECT EXISTS(SELECT 1 FROM machine WHERE id = ?1)")?
            .query_row([machine.to_string()], |r| r.get(0))?,
    )
}

/// Whether `machine` still moves from Caddy, or has not begun: only then may it give the cluster
/// certificates and a root.
pub(crate) fn still_moves(c: &Connection, machine: MachineId) -> Result<bool> {
    Ok(row(c, machine)?.is_none_or(|row| !row.moved))
}

// ───────────────────────────── commands ─────────────────────────────

/// `IngressHandedOver`. `caddy`: whether Caddy serves the machine's ports. `applied: false` for a
/// machine that is not in the cluster.
pub(crate) fn hand_over(ctx: &Ctx<'_>, machine: MachineId, caddy: bool) -> Response {
    if !is_member(ctx.c, machine)? {
        return Ok(Outcome::Applied { applied: false });
    }
    let state = if caddy {
        IngressState::Caddy
    } else {
        IngressState::Ours
    };
    // A machine with Caddy repeats it right before it switches: its state stays then.
    ctx.c.execute(
        "INSERT INTO ingress_machine (machine, handed_over, state, attempt, since)
         VALUES (?1, ?2, ?3, 0, ?2)
         ON CONFLICT (machine) DO UPDATE SET handed_over = excluded.handed_over",
        params![machine.to_string(), ctx.at, state.as_str()],
    )?;
    if !caddy {
        ctx.c.execute(
            "UPDATE ingress_machine SET state = ?2, since = ?3, reason = NULL
             WHERE machine = ?1 AND state <> ?2",
            params![machine.to_string(), IngressState::Ours.as_str(), ctx.at],
        )?;
        ctx.c.execute(
            "UPDATE ingress_machine SET moved = 1 WHERE machine = ?1",
            [machine.to_string()],
        )?;
    }
    Ok(Outcome::Applied { applied: true })
}

/// `IngressMove`: the leader's leave to switch, or what came of it. `applied: false` when the
/// machine moved on meanwhile, so a leader that decided on an older state changes nothing.
pub(crate) fn moved(
    ctx: &Ctx<'_>,
    machine: MachineId,
    state: IngressState,
    attempt: u64,
    reason: Option<&str>,
) -> Response {
    let applied = match (row(ctx.c, machine)?, state) {
        // Leave to switch: the next attempt of a machine that handed over, one machine at a time.
        (Some(now), IngressState::Switching) => {
            matches!(now.state, IngressState::Caddy | IngressState::Failed)
                && now.handed_over.is_some()
                && attempt == now.attempt + 1
                && !rows(ctx.c)?
                    .iter()
                    .any(|row| row.state == IngressState::Switching)
        }
        // How an attempt went, and what is wrong since. It may be corrected later: a machine that
        // took too long and then finished, one that went back to Caddy, a port that another
        // program took.
        (Some(now), IngressState::Ours | IngressState::Failed) => {
            attempt == now.attempt && (now.state != state || now.reason.as_deref() != reason)
        }
        // Its daemon started again: it is in the line once more. One that has moved before gets
        // its turn like any that failed, or it could take the turn of the others for ever.
        (Some(now), IngressState::Caddy) => {
            attempt == now.attempt && now.state == IngressState::Failed && !now.moved
        }
        // A machine that cannot hand over must not hold up the others.
        (None, IngressState::Failed) => attempt == 0 && is_member(ctx.c, machine)?,
        (None, _) => false,
    };
    if applied {
        ctx.c.execute(
            "INSERT INTO ingress_machine (machine, state, attempt, since, reason, moved)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6)
             ON CONFLICT (machine) DO UPDATE SET state = excluded.state,
                 attempt = excluded.attempt, since = excluded.since, reason = excluded.reason,
                 moved = MAX(moved, excluded.moved)",
            params![
                machine.to_string(),
                state.as_str(),
                db::i(attempt),
                ctx.at,
                reason,
                state == IngressState::Ours
            ],
        )?;
    }
    Ok(Outcome::Applied { applied })
}

/// A removed machine has no ingress.
pub(super) fn remove_machine(c: &Connection, machine: MachineId) -> Result<()> {
    c.execute(
        "DELETE FROM ingress_machine WHERE machine = ?1",
        [machine.to_string()],
    )?;
    Ok(())
}

/// A restored cluster has none of the machines of the old one.
pub(crate) fn reset_for_restore(c: &Connection) -> Result<()> {
    c.execute_batch("DELETE FROM ingress_machine;")?;
    Ok(())
}

/// What an ingress machine's view says about its own move, once every daemon has 1.2.6.
pub(crate) fn view_section(
    state: &StateReader,
    machine: MachineId,
    extra: &mut std::collections::BTreeMap<String, serde_json::Value>,
) -> Result<()> {
    if !state.knows_126() {
        return Ok(());
    }
    let section = match state.ingress_machine(machine)? {
        Some(row) => crate::proxy::Section {
            handed_over: row.handed_over.is_some(),
            state: Some(row.state),
            attempt: row.attempt,
            reason: row.reason,
            moved: row.moved,
        },
        None => crate::proxy::Section::default(),
    };
    extra.insert(
        crate::proxy::VIEW_KEY.into(),
        serde_json::to_value(section)?,
    );
    Ok(())
}

// ───────────────────────────── reads ─────────────────────────────

impl StateReader {
    /// Whether every daemon knows what came with 1.2.6. While one may not, or that is not known,
    /// the cluster works as in 1.2.5.
    pub fn knows_126(&self) -> bool {
        matches!(self.older_daemon(super::SINCE_126), Ok(None))
    }

    /// Every row, by machine.
    pub fn ingress_machines(&self) -> Result<Vec<IngressMachine>> {
        self.read(rows)
    }

    /// The row of one machine; `None` before it handed over.
    pub fn ingress_machine(&self, machine: MachineId) -> Result<Option<IngressMachine>> {
        self.read(|c| row(c, machine))
    }

    /// Those of `names` (an image, or its digest) that a declaration names or was resolved to. A
    /// name inside a longer one counts too: nothing is removed by mistake.
    pub fn declared_images(&self, names: &BTreeSet<String>) -> Result<BTreeSet<String>> {
        self.read(|c| {
            let mut st = c.prepare_cached(
                "SELECT EXISTS(SELECT 1 FROM app_decl
                               WHERE instr(declared, ?1) OR instr(resolved_images, ?1))
                     OR EXISTS(SELECT 1 FROM decl
                               WHERE instr(declared, ?1) OR instr(resolved_images, ?1))",
            )?;
            let mut declared = BTreeSet::new();
            for name in names.iter().filter(|name| !name.is_empty()) {
                if st.query_row([name], |r| r.get(0))? {
                    declared.insert(name.clone());
                }
            }
            Ok(declared)
        })
    }

    /// Whether every reachable ingress machine has given what Caddy kept, or can't: internal
    /// certificates are signed from then on.
    pub fn ingress_handed_over(&self) -> Result<bool> {
        if !self.knows_126() {
            return Ok(false);
        }
        self.read(|c| {
            let rows = rows(c)?;
            Ok(
                db::machines_where(c, "WHERE joined = 1 AND reachable = 1", &[])?
                    .iter()
                    .filter(|machine| crate::proxy::is_ingress(machine))
                    .all(|machine| rows.iter().any(|row| row.machine == machine.id)),
            )
        })
    }

    /// Whether the leader may order a first certificate for a domain: every reachable ingress
    /// machine has handed over and none still waits for its first switch. One whose switch failed
    /// holds nothing up: its Caddy gets its own certificates. A renewal waits for none of this.
    pub fn ingress_settled(&self) -> Result<bool> {
        if !self.knows_126() {
            return Ok(false);
        }
        self.read(|c| {
            let rows = rows(c)?;
            Ok(
                db::machines_where(c, "WHERE joined = 1 AND reachable = 1", &[])?
                    .iter()
                    .filter(|machine| crate::proxy::is_ingress(machine))
                    .all(|machine| {
                        rows.iter()
                            .any(|row| row.machine == machine.id && row.settled())
                    }),
            )
        })
    }
}
