//! Owner: A. Machine autoscaling requests (should-ship), rule "Capacity requests", spec
//! `archive/design-review-2026-12-07:specs/capacity` (K01–K05). The commands are carried by `Command::Capacity { op }` once
//! the integrator adds that variant (seam request); [`apply`] is the handler for it.

use super::apply::{Ctx, violates};
use super::idle_episodes::{self, IdleObservation};
use super::{alloc, db};
use crate::error::{Error, Result};
use crate::types::*;
use rusqlite::{Connection, OptionalExtension, params};

/// The capacity operations `apply` decides.
#[derive(Clone, Debug, PartialEq, serde::Serialize, serde::Deserialize)]
#[serde(tag = "op", rename_all = "snake_case")]
pub enum CapacityCommand {
    /// An `on_expand` request for one machine covering the shortage `instance`. `token` is
    /// the single-use join token minted with it (stored hashed, role `join`, one use,
    /// expiring at `deadline`); the join that spends it fulfils the request.
    Request {
        id: String,
        autoscaling: String,
        instance: InstanceId,
        token: TokenId,
        token_hash: Vec<u8>,
        deadline: Millis,
    },
    /// The provisioner acknowledged (only from `requested`).
    Acknowledge {
        id: String,
    },
    /// The provisioner failed (only while in flight).
    Fail {
        id: String,
        reason: String,
    },
    /// The expiry timer: in flight and `Entry.at` at or past the deadline.
    Expire {
        id: String,
    },
    /// Scale-down step one: an idle, `Active`, non-voter machine goes `Draining`.
    Shrink {
        autoscaling: String,
        machine: MachineId,
    },
    /// An idle event and, separately, a decision to drain that exact episode.
    ObserveIdle {
        observation: IdleObservation,
    },
    ShrinkObserved {
        observation: IdleObservation,
    },
    /// Scale-down step two: the `on_shrink` request for a `Draining` machine with no
    /// allocation left.
    Terminate {
        id: String,
        autoscaling: String,
        machine: MachineId,
        deadline: Millis,
    },
}

/// A row of `capacity_request`.
#[derive(Clone, Debug, PartialEq, serde::Serialize, serde::Deserialize)]
pub struct CapacityRequestRow {
    pub id: String,
    pub autoscaling: String,
    /// `expand` or `shrink`.
    pub kind: String,
    pub instance: Option<String>,
    pub machine: Option<String>,
    /// `requested`, `acknowledged`, `fulfilled`, `failed` or `expired`.
    pub state: String,
    pub deadline: Millis,
    pub created_at: Millis,
    pub reason: Option<String>,
}

pub(crate) const ROW_COLS: &str =
    "id, autoscaling, kind, instance, machine, state, deadline, created_at, reason";

pub(crate) fn row(r: &rusqlite::Row<'_>) -> rusqlite::Result<CapacityRequestRow> {
    Ok(CapacityRequestRow {
        id: r.get(0)?,
        autoscaling: r.get(1)?,
        kind: r.get(2)?,
        instance: r.get(3)?,
        machine: r.get(4)?,
        state: r.get(5)?,
        deadline: r.get(6)?,
        created_at: r.get(7)?,
        reason: r.get(8)?,
    })
}

const IN_FLIGHT: &str = "state IN ('requested', 'acknowledged')";

fn get(c: &Connection, id: &str) -> Result<Option<CapacityRequestRow>> {
    Ok(c.query_row(
        &format!("SELECT {ROW_COLS} FROM capacity_request WHERE id = ?1"),
        [id],
        row,
    )
    .optional()?)
}

/// Whether `instance` is desired, unallocated, and no eligible machine has room for it.
fn is_shortage(c: &Connection, instance: &InstanceId, machines: &[MachineRecord]) -> Result<bool> {
    if !db::allocs_of_instance(c, instance)?.is_empty() {
        return Ok(false);
    }
    let Some((app, _)) = db::get_typed::<App>(c, Kind::App, "", &instance.app)? else {
        return Ok(false);
    };
    let Some((pod, _)) = db::get_typed::<Pod>(c, Kind::Pod, &instance.app, &instance.pod)? else {
        return Ok(false);
    };
    if app.stopped || pod.stopped || instance.ordinal >= pod.replicas {
        return Ok(false);
    }
    let placement = pod
        .placement
        .clone()
        .unwrap_or_else(|| app.placement.clone());
    let qty = alloc::resources_quantity(pod.resources.as_ref())?;
    // RES-008: an instance held back by its app's quota is not a shortage machines could fix.
    if alloc::check_quota(c, &app, instance, qty).is_err() {
        return Ok(false);
    }
    for m in machines.iter().filter(|m| m.eligible()) {
        if alloc::check_fit(c, m, instance, &placement, qty).is_ok() {
            return Ok(false);
        }
    }
    Ok(true)
}

fn shortage_count(c: &Connection, machines: &[MachineRecord]) -> Result<u64> {
    let mut n = 0;
    for row in db::list_kind(c, Kind::Pod)? {
        let app = row.app.clone().unwrap_or_default();
        let pod: Pod = db::typed(&row)?;
        for ordinal in 0..pod.replicas {
            if is_shortage(
                c,
                &InstanceId::new(app.clone(), pod.name.clone(), ordinal),
                machines,
            )? {
                n += 1;
            }
        }
    }
    Ok(n)
}

fn in_flight_count(c: &Connection, kind: &str) -> Result<u64> {
    let n: i64 = c.query_row(
        &format!("SELECT COUNT(*) FROM capacity_request WHERE kind = ?1 AND {IN_FLIGHT}"),
        [kind],
        |r| r.get(0),
    )?;
    Ok(db::u(n))
}

pub(super) fn voters(c: &Connection) -> Result<Vec<MachineId>> {
    let blob: Option<Vec<u8>> = c
        .query_row(
            "SELECT value FROM raft_meta WHERE key = 'voters'",
            [],
            |r| r.get(0),
        )
        .optional()?;
    Ok(blob
        .and_then(|b| serde_json::from_slice(&b).ok())
        .unwrap_or_default())
}

fn has_pending(c: &Connection) -> Result<bool> {
    for row in db::list_kind(c, Kind::Pod)? {
        let app = row.app.as_deref().unwrap_or("");
        let pod: Pod = db::typed(&row)?;
        if pod.stopped
            || pod.replicas == 0
            || db::get_typed::<App>(c, Kind::App, "", app)?.is_some_and(|(app, _)| app.stopped)
        {
            continue;
        }
        let covered: std::collections::BTreeSet<_> =
            db::allocs_with_prefix(c, &format!("{app}/{}/", row.name))?
                .into_iter()
                .map(|a| a.instance.ordinal)
                .filter(|&ordinal| ordinal < pod.replicas)
                .collect();
        if covered.len() < pod.replicas as usize {
            return Ok(true);
        }
    }
    Ok(false)
}

fn shrink(
    ctx: &Ctx<'_>,
    autoscaling: &str,
    machine: MachineId,
    observation: Option<&IdleObservation>,
) -> Response {
    let Some((group, _)) =
        db::get_typed::<MachineAutoscaling>(ctx.c, Kind::Autoscaling, "", autoscaling)?
    else {
        return Err(Error::not_found(format!("autoscaling {autoscaling:?}")));
    };
    let mut machine = db::get_machine(ctx.c, machine)?
        .ok_or_else(|| Error::not_found(format!("machine {machine}")))?;
    if idle_episodes::active(ctx.c)? {
        let Some(observation) = observation else {
            return Ok(Outcome::Ignored);
        };
        if group.on_shrink.is_none()
            || !idle_episodes::candidate(ctx, observation, &group, &machine)?
            || in_flight_count(ctx.c, "expand")? != 0
            || has_pending(ctx.c)?
        {
            return Ok(Outcome::Ignored);
        }
    }
    // NoTerminateBeforeDrain: Active, not a voter, idle, and min_machines kept.
    if machine.state != OperationalState::Active {
        return Err(violates("NoTerminateBeforeDrain", "machine is not Active"));
    }
    if voters(ctx.c)?.contains(&machine.id) {
        return Err(violates(
            "NoTerminateBeforeDrain",
            "a voter is never scaled down",
        ));
    }
    if !db::allocs_of_machine(ctx.c, machine.id)?.is_empty() {
        return Err(violates("NoTerminateBeforeDrain", "machine is not idle"));
    }
    let active = db::all_machines(ctx.c)?
        .iter()
        .filter(|x| x.state == OperationalState::Active)
        .filter(|x| group.cell.is_none() || x.info.cell == group.cell)
        .count() as u64;
    if active <= u64::from(group.min_machines) {
        return Err(violates(
            "NoTerminateBeforeDrain",
            "min_machines would be broken",
        ));
    }
    if let Some(observation) = observation {
        idle_episodes::observe(ctx, observation)?;
        idle_episodes::end(ctx, machine.id)?;
    }
    machine.state = OperationalState::Draining;
    db::update_machine(ctx.c, &machine, ctx.idx)?;
    super::machines::track_vacate(ctx, &machine)?;
    super::cell_events::start_machine_drain(ctx, &machine)?;
    Ok(Outcome::Done)
}

#[allow(dead_code)]
pub(crate) fn apply(ctx: &Ctx<'_>, cmd: &CapacityCommand) -> Response {
    match cmd {
        CapacityCommand::Request {
            id,
            autoscaling,
            instance,
            token,
            token_hash,
            deadline,
        } => {
            let Some((group, _)) =
                db::get_typed::<MachineAutoscaling>(ctx.c, Kind::Autoscaling, "", autoscaling)?
            else {
                return Err(Error::not_found(format!("autoscaling {autoscaling:?}")));
            };
            if group.paused {
                return Err(Error::conflict(format!(
                    "autoscaling {autoscaling:?} is paused"
                )));
            }
            if get(ctx.c, id)?.is_some() {
                return Err(Error::conflict(format!("capacity request {id:?} exists")));
            }
            let machines = db::all_machines(ctx.c)?;
            // RequestOnlyForUncoveredDemand: the instance is still a shortage.
            if !is_shortage(ctx.c, instance, &machines)? {
                return Ok(Outcome::Ignored);
            }
            // G18_NoDuplicateRequest: no request in flight names it.
            let named: i64 = ctx.c.query_row(
                &format!(
                    "SELECT COUNT(*) FROM capacity_request WHERE instance = ?1 AND {IN_FLIGHT}"
                ),
                [instance.to_string()],
                |r| r.get(0),
            )?;
            if named > 0 {
                return Ok(Outcome::Ignored);
            }
            // RequestOnlyForUncoveredDemand: shortages outnumber the requests in flight.
            let in_flight = in_flight_count(ctx.c, "expand")?;
            if shortage_count(ctx.c, &machines)? <= in_flight {
                return Ok(Outcome::Ignored);
            }
            if group.max_machines > 0
                && machines.len() as u64 + in_flight >= u64::from(group.max_machines)
            {
                return Ok(Outcome::Ignored);
            }
            super::tokens::put_token(
                ctx,
                token,
                token_hash,
                "join",
                Some(*deadline),
                Some(1),
                None,
                None,
            )?;
            ctx.c.execute(
                "INSERT INTO capacity_request (id, autoscaling, kind, instance, machine, state, token,
                 deadline, created_at) VALUES (?1, ?2, 'expand', ?3, NULL, 'requested', ?4, ?5, ?6)",
                params![id, autoscaling, instance.to_string(), token.0, deadline, ctx.at],
            )?;
            ctx.event(
                event_type::CAPACITY_REQUESTED,
                serde_json::json!({ "request": id, "autoscaling": autoscaling, "instance": instance.to_string() }),
            )?;
            Ok(Outcome::Done)
        }
        CapacityCommand::Acknowledge { id } => {
            let r = get(ctx.c, id)?.ok_or_else(|| Error::not_found(format!("request {id:?}")))?;
            // AckIdempotent (IDM-013): only `requested` moves; a repeat on `acknowledged` is a
            // successful no-op; a terminal state never changes and answers `conflict`.
            match r.state.as_str() {
                "requested" => {}
                "acknowledged" => return Ok(Outcome::Ignored),
                state => {
                    return Err(Error::conflict(format!(
                        "capacity request {id:?} is already {state}"
                    )));
                }
            }
            ctx.c.execute(
                "UPDATE capacity_request SET state = 'acknowledged' WHERE id = ?1",
                [id],
            )?;
            Ok(Outcome::Done)
        }
        CapacityCommand::Fail { id, reason } => {
            let r = get(ctx.c, id)?.ok_or_else(|| Error::not_found(format!("request {id:?}")))?;
            // IDM-013: failing is terminal; a repeat (or a fail after `fulfilled` or
            // `expired`) answers `conflict` and keeps the state and first reason.
            if !matches!(r.state.as_str(), "requested" | "acknowledged") {
                return Err(Error::conflict(format!(
                    "capacity request {id:?} is already {}",
                    r.state
                )));
            }
            ctx.c.execute(
                "UPDATE capacity_request SET state = 'failed', reason = ?2 WHERE id = ?1",
                params![id, reason],
            )?;
            ctx.event(
                event_type::CAPACITY_FAILED,
                serde_json::json!({ "request": id, "reason": reason }),
            )?;
            Ok(Outcome::Done)
        }
        CapacityCommand::Expire { id } => {
            let r = get(ctx.c, id)?.ok_or_else(|| Error::not_found(format!("request {id:?}")))?;
            if !matches!(r.state.as_str(), "requested" | "acknowledged") || ctx.at < r.deadline {
                return Ok(Outcome::Ignored);
            }
            ctx.c.execute(
                "UPDATE capacity_request SET state = 'expired' WHERE id = ?1",
                [id],
            )?;
            ctx.event(
                event_type::CAPACITY_FAILED,
                serde_json::json!({ "request": id, "reason": "expired" }),
            )?;
            Ok(Outcome::Done)
        }
        CapacityCommand::Shrink {
            autoscaling,
            machine,
        } => shrink(ctx, autoscaling, *machine, None),
        CapacityCommand::ObserveIdle { observation } => idle_episodes::observe(ctx, observation),
        CapacityCommand::ShrinkObserved { observation } => {
            if !idle_episodes::active(ctx.c)? {
                return Ok(Outcome::Ignored);
            }
            shrink(
                ctx,
                &observation.autoscaling,
                observation.machine,
                Some(observation),
            )
        }
        CapacityCommand::Terminate {
            id,
            autoscaling,
            machine,
            deadline,
        } => {
            let m = db::get_machine(ctx.c, *machine)?
                .ok_or_else(|| Error::not_found(format!("machine {machine}")))?;
            // NoTerminateBeforeDrain: Draining and no allocation row left.
            if m.state != OperationalState::Draining
                || !db::allocs_of_machine(ctx.c, *machine)?.is_empty()
            {
                return Err(violates("NoTerminateBeforeDrain", "machine is not drained"));
            }
            let dup: i64 = ctx.c.query_row(
                &format!(
                    "SELECT COUNT(*) FROM capacity_request WHERE kind = 'shrink' AND machine = ?1 AND {IN_FLIGHT}"
                ),
                [machine.to_string()],
                |r| r.get(0),
            )?;
            if dup > 0 || get(ctx.c, id)?.is_some() {
                return Ok(Outcome::Ignored);
            }
            ctx.c.execute(
                "INSERT INTO capacity_request (id, autoscaling, kind, instance, machine, state, token,
                 deadline, created_at) VALUES (?1, ?2, 'shrink', NULL, ?3, 'requested', NULL, ?4, ?5)",
                params![id, autoscaling, machine.to_string(), deadline, ctx.at],
            )?;
            if super::cells::active(ctx.c)? {
                super::cell_events::complete_machine_drain(ctx, *machine)?;
                ctx.event(
                    event_type::CAPACITY_REQUESTED,
                    serde_json::json!({ "machine": machine.to_string(), "request": id, "autoscaling": autoscaling }),
                )?;
            } else {
                ctx.event(
                    event_type::MACHINE_DRAINED,
                    serde_json::json!({ "machine": machine.to_string(), "request": id }),
                )?;
            }
            Ok(Outcome::Done)
        }
    }
}

/// Called by `RegisterMachine` when a join token is charged: the expand request minted with
/// it is fulfilled (a duplicate delivery yields at most one machine, since the token has one
/// use). A lapsed request stays lapsed.
pub(crate) fn fulfil_by_token(ctx: &Ctx<'_>, token: &TokenId, machine: MachineId) -> Result<()> {
    let id: Option<String> = ctx
        .c
        .query_row(
            &format!(
                "SELECT id FROM capacity_request WHERE token = ?1 AND kind = 'expand' AND {IN_FLIGHT}"
            ),
            [&token.0],
            |r| r.get(0),
        )
        .optional()?;
    if let Some(id) = id {
        ctx.c.execute(
            "UPDATE capacity_request SET state = 'fulfilled', machine = ?2 WHERE id = ?1",
            params![id, machine.to_string()],
        )?;
        ctx.event(
            event_type::CAPACITY_AVAILABLE,
            serde_json::json!({ "request": id, "machine": machine.to_string() }),
        )?;
    }
    Ok(())
}
