//! Owner: A. Machines: `RegisterMachine`, `SetMachineState`, `RemoveMachine` (token commands
//! moved to `tokens.rs` in 1.1.0). Spec `archive/design-review-2026-12-07:specs/membership` (M02–M08), rules "Join",
//! "Machine state", "Unreachable".

use super::apply::{Ctx, violates};
use super::db;
use crate::error::{Error, Result};
use crate::types::*;
use rusqlite::{Connection, OptionalExtension, params};
use std::collections::{BTreeMap, BTreeSet};

pub(super) const AUTHORIZATION_EPOCH: &str = "authorization_epoch";

/// In `SetMachineState.labels` (a change, merged at apply), the value that removes its key.
/// A label value never holds a control character, so no value set by a caller
/// is mistaken for it.
pub(crate) const LABEL_REMOVED: &str = "\u{0}";

pub(super) fn wake_authorization(ctx: &Ctx<'_>) -> Result<()> {
    let epoch = db::meta_get(ctx.c, AUTHORIZATION_EPOCH)?
        .checked_add(1)
        .ok_or_else(|| Error::conflict("authorization epoch is exhausted"))?;
    db::meta_set(ctx.c, AUTHORIZATION_EPOCH, epoch)
}

fn removed_install(c: &Connection, install_id: uuid::Uuid) -> Result<bool> {
    Ok(c.query_row(
        "SELECT 1 FROM removed_machine WHERE install_id = ?1",
        [install_id.to_string()],
        |_| Ok(()),
    )
    .optional()?
    .is_some())
}

/// The lowest block of the pod CIDR no machine holds (BlocksDisjoint). A removed machine's
/// block is free again.
fn free_block(c: &Connection, s: &ClusterSettings) -> Result<Ipv4Net> {
    let used: BTreeSet<String> = {
        let mut st = c.prepare_cached("SELECT block FROM machine")?;
        let rows = st.query_map([], |r| r.get::<_, String>(0))?;
        rows.collect::<rusqlite::Result<_>>()?
    };
    let subnets = s
        .pod_cidr
        .subnets(s.machine_prefix)
        .map_err(|_| Error::internal("bad machine prefix in cluster settings"))?;
    for b in subnets {
        if !used.contains(&b.to_string()) {
            return Ok(b);
        }
    }
    Err(Error::conflict("the pod CIDR has no free machine block"))
}

/// Setup enrolls the first controller with a single-use invitation and joins immediately.
pub(crate) fn register(
    ctx: &Ctx<'_>,
    install_id: uuid::Uuid,
    token: &TokenId,
    info: &MachineInfo,
    recipient_key: &str,
    automatic: bool,
) -> Response {
    // RemovedStaysRemoved: a removed identity never comes back.
    if removed_install(ctx.c, install_id)? {
        return Err(Error::gone("this machine was removed from the cluster"));
    }
    let existing = db::machines_where(ctx.c, "WHERE install_id = ?1", &[&install_id.to_string()])?;
    if let Some(m) = existing.into_iter().next() {
        // G21_OneIdentityPerInstall: a retry with the same token gets the same identity, even
        // after the token expired or ran out; a revoked token rejects retries too.
        if m.token.as_ref() != Some(token) {
            return Err(Error::unauthenticated(
                "this install_id was registered with another token",
            ));
        }
        if m.joined {
            return Err(Error::conflict("this machine already joined"));
        }
        if super::tokens::get_record(ctx.c, token)?.is_none() {
            return Err(Error::unauthenticated("the join token was revoked"));
        }
        return Ok(Outcome::Machine {
            id: m.id,
            block: m.block,
        });
    }

    if info.hostname.is_empty() || info.hostname.len() > 253 {
        return Err(Error::invalid("bad hostname"));
    }
    let settings = db::settings(ctx.c)?
        .ok_or_else(|| Error::invalid("the cluster settings are not committed yet"))?;
    let first = db::meta_get(ctx.c, "machine_seq")? == 0;
    use crate::contract::wire::Scope;
    let invitation = super::tokens::get_record(ctx.c, token)?
        .filter(|t| t.state == TokenState::Active)
        .ok_or_else(|| Error::unauthenticated("unknown or revoked join token"))?;
    let control_plane = match invitation.scope {
        Scope::JoinAsController if !automatic => true,
        Scope::JoinAsWorker if !first && !automatic => false,
        Scope::JoinAuto if !first => {
            if automatic {
                super::tokens::require_automatic(ctx.c)?;
                if !crate::update::release::compare(&info.daemon_version, "1.2.10")
                    .is_some_and(|o| o.is_ge())
                {
                    return Err(Error::conflict(
                        "automatic enrollment requires nca 1.2.10 or later",
                    ));
                }
            }
            false
        }
        _ => {
            return Err(Error::unauthenticated(
                "invalid invitation for this machine",
            ));
        }
    };
    if invitation.expires_at.is_none_or(|at| at <= ctx.at) {
        return Err(Error::unauthenticated("the join token expired"));
    }
    super::batch::check_reader(ctx.c, info)?;
    super::sandboxes::check_reader(ctx.c, info)?;
    super::steps::check_reader(ctx.c, info, control_plane)?;
    super::disk_slots::check_reader(ctx.c, info)?;
    super::update::check_reader(ctx.c, info)?;
    if !super::zones::configured(ctx.c)?.is_empty() {
        super::zones::require_version(info)?;
    }
    if !control_plane {
        super::zones::check_room(ctx, 0, invitation.scope == Scope::JoinAuto)?;
    }
    // Charge once per install_id, inside the registration transaction.
    let remaining = invitation
        .uses_left
        .and_then(|n| n.checked_sub(1))
        .ok_or_else(|| Error::unauthenticated("the join token has no uses left"))?;
    ctx.c.execute(
        "UPDATE token SET uses_left = ?2 WHERE id = ?1",
        params![token.0, remaining],
    )?;

    let block = free_block(ctx.c, &settings)?;
    let seq = db::meta_get(ctx.c, "machine_seq")? + 1;
    db::meta_set(ctx.c, "machine_seq", seq)?;
    let id = MachineId(db::u(seq));
    super::placements::register(ctx, token, info, id, control_plane)?;
    let mut info = info.clone();
    if info.ingress {
        info.labels.insert("ingress".into(), "true".into());
    }
    // (1.1.0, P6) A joiner that measured itself: capacity is what it measured, allocatable
    // is derived here from it and its reservation overrides, never taken from the claim.
    if info.facts != MachineFacts::default() {
        info.capacity = measured_capacity(&info.facts, &info.capacity);
        info.allocatable = system_allocatable(&info.capacity, &info.reserve);
    }
    if control_plane {
        super::responders::check_fit(
            id,
            &info.allocatable,
            &handler_reserve(ctx.c)?,
            &Quantity::default(),
        )?;
    }
    info.labels.extend(invitation.labels);
    let state = if super::cells::draining(ctx.c, info.cell.as_deref())? {
        "draining"
    } else {
        "active"
    };
    ctx.c.execute(
        "INSERT INTO machine (id, install_id, info, state, reachable, joined, token, block, changed_at)
         VALUES (?1, ?2, ?3, ?4, 1, ?5, ?6, ?7, ?8)",
        params![
            id.to_string(),
            install_id.to_string(),
            serde_json::to_string(&info)?,
            state,
            first as i64,
            token.0,
            block.to_string(),
            db::i(ctx.idx)
        ],
    )?;
    // (1.2.3) A machine that joins here (the first) is metered from here.
    super::usage::meter_machines(ctx)?;
    if !hex::decode(recipient_key).is_ok_and(|bytes| bytes.len() == 32) {
        return Err(Error::invalid("invalid machine recipient key"));
    }
    let taken: bool = ctx.c.query_row(
        "SELECT EXISTS(SELECT 1 FROM machine_identity WHERE recipient_key = ?1
                       UNION ALL SELECT 1 FROM retired_recipient_key WHERE recipient_key = ?1)",
        [recipient_key],
        |r| r.get(0),
    )?;
    if taken {
        return Err(Error::conflict(
            "this recipient key is already registered or retired",
        ));
    }
    ctx.c.execute(
        "INSERT INTO machine_identity (machine, recipient_key, control_plane) VALUES (?1, ?2, ?3)",
        params![id.to_string(), recipient_key, control_plane],
    )?;
    if automatic {
        ctx.c.execute(
            "INSERT INTO machine_automatic (machine) VALUES (?1)",
            [id.to_string()],
        )?;
    }
    if first {
        let data = machine_data(id);
        ctx.event(
            event_type::MACHINE_JOINED,
            joined_data(id, &info, control_plane),
        )?;
        ctx.event(event_type::MACHINE_READY, data)?;
    }
    wake_authorization(ctx)?;
    Ok(Outcome::Machine { id, block })
}

/// COR-019: records when (`Entry.at`) a machine entered Draining or Leaving, kept from the
/// first of the two (a drained machine asked to leave keeps its drain start), and cleared
/// when it is neither any more. Called after every committed change of a machine's state.
pub(crate) fn track_vacate(ctx: &Ctx<'_>, m: &MachineRecord) -> Result<()> {
    if matches!(
        m.state,
        OperationalState::Draining | OperationalState::Leaving
    ) {
        ctx.c.execute(
            "INSERT OR IGNORE INTO machine_vacate (machine, since) VALUES (?1, ?2)",
            params![m.id.to_string(), ctx.at],
        )?;
    } else {
        ctx.c.execute(
            "DELETE FROM machine_vacate WHERE machine = ?1",
            [m.id.to_string()],
        )?;
    }
    Ok(())
}

pub(crate) fn set_state(
    ctx: &Ctx<'_>,
    id: MachineId,
    state: Option<OperationalState>,
    reachable: Option<bool>,
    joined: Option<bool>,
    labels: Option<&Labels>,
) -> Response {
    let Some(mut m) = db::get_machine(ctx.c, id)? else {
        return Err(Error::not_found(format!("machine {id}")));
    };
    let before = m.clone();
    let data = machine_data(id);
    if let Some(s) = state {
        if s == OperationalState::Leaving
            && before.state != s
            && super::sandbox_capacity::pinned(ctx.c, id)?
        {
            return Err(Error::conflict(
                "move or remove local sandbox disks before leaving this machine",
            ));
        }
        if m.state == OperationalState::Leaving && s != OperationalState::Leaving {
            return Err(Error::conflict(format!("machine {id} is leaving")));
        }
        if matches!(s, OperationalState::Active | OperationalState::Cordoned)
            && let Some(cell) = m.info.cell.as_deref()
        {
            super::cells::reopen_for_machine(ctx.c, cell, s)?;
        }
        if s != m.state && s == OperationalState::Cordoned {
            ctx.event(event_type::MACHINE_CORDONED, data.clone())?;
        }
        m.state = s;
    }
    if let Some(r) = reachable {
        // `machine.lost` when a joined machine becomes unreachable and
        // `machine.ready` when it is reachable (`active`) again, so the stream never leaves a
        // machine that came back reading lost (a worker whose daemon restarts right after
        // enrolment is unreachable for a moment). A machine that has not joined yet gets
        // `machine.ready` with its join instead.
        if r != m.reachable && before.joined {
            ctx.event(
                if r {
                    event_type::MACHINE_READY
                } else {
                    event_type::MACHINE_LOST
                },
                data.clone(),
            )?;
        }
        if r && !m.reachable {
            super::disk_slots::contact(ctx, id)?;
        }
        m.reachable = r;
    }
    if let Some(j) = joined {
        if !j && m.joined {
            return Err(Error::invalid("a joined machine cannot be un-joined"));
        }
        if j && !m.joined {
            super::batch::check_reader(ctx.c, &m.info)?;
            super::sandboxes::check_reader(ctx.c, &m.info)?;
            super::steps::check_reader(ctx.c, &m.info, is_controller(ctx.c, id)?)?;
            super::disk_slots::check_reader(ctx.c, &m.info)?;
            super::update::check_reader(ctx.c, &m.info)?;
            ctx.event(
                event_type::MACHINE_JOINED,
                joined_data(id, &m.info, is_controller(ctx.c, id)?),
            )?;
            ctx.event(event_type::MACHINE_READY, data.clone())?;
            super::shortage::machine_joined(ctx)?;
        }
        m.joined = m.joined || j;
    }
    if let Some(change) = labels {
        // COR-013: a merge decided here, on the labels as they are at apply: each key named
        // is set, or removed when its value is [`LABEL_REMOVED`]; other keys are kept.
        for (k, v) in change {
            if v == LABEL_REMOVED {
                m.info.labels.remove(k);
            } else {
                m.info.labels.insert(k.clone(), v.clone());
            }
        }
        if m.info.ingress {
            m.info.labels.insert("ingress".into(), "true".into());
        }
    }
    if m == before {
        return Ok(Outcome::Ignored);
    }
    // (1.2.3) Capacity is metered under the old labels up to here (the machine's records are
    // cut here), and a machine that joins is metered from here.
    let metered = m.joined != before.joined || m.info.labels != before.info.labels;
    if metered {
        super::usage::meter_sandboxes(ctx, Some(id))?;
        super::usage::meter_machines(ctx)?;
        super::usage::relabeled(
            ctx,
            "machine",
            &id.to_string(),
            &before.info.labels,
            &m.info.labels,
        )?;
    }
    db::update_machine(ctx.c, &m, ctx.idx)?;
    if before.joined != m.joined
        || before.reachable != m.reachable
        || crate::proxy::is_ingress(&before) != crate::proxy::is_ingress(&m)
    {
        super::zones::require_probe(ctx, &m)?;
    }
    if metered {
        super::usage::meter_machines(ctx)?;
    }
    if m.joined != before.joined {
        wake_authorization(ctx)?;
    }
    track_vacate(ctx, &m)?;
    super::idle_episodes::eligibility_changed(ctx, &before, &m)?;
    if m.state == OperationalState::Draining
        && (before.state != m.state || !before.joined && m.joined)
    {
        super::cell_events::start_machine_drain(ctx, &m)?;
    } else if before.state == OperationalState::Draining && m.state != before.state {
        super::cell_events::clear_machine_drain(ctx, m.id)?;
    }
    super::cell_events::reachability(ctx, &before, Some(&m))?;
    if before.reachable != m.reachable {
        super::route_receipts::machine_targets_changed(ctx, &db::allocs_of_machine(ctx.c, m.id)?)?;
    }
    Ok(Outcome::Done)
}

/// The machine that `command` marked joined, if it did: nothing else is in such a command.
pub(super) fn just_joined(command: &Command, response: &Response) -> Option<MachineId> {
    match (command, response) {
        (
            Command::SetMachineState {
                id,
                joined: Some(true),
                ..
            },
            Ok(Outcome::Done),
        ) => Some(*id),
        _ => None,
    }
}

/// `machines.label`: the change of [`set_state`], answered with `answer` (the machine as the
/// serving controller saw it when it took the request) holding the labels as this entry
/// commits them. The answer is `Replayed` from the first time on, so `apply::run` keeps it as
/// the answer of the key and a repeat answers it again.
pub(crate) fn label(
    ctx: &Ctx<'_>,
    id: MachineId,
    labels: &Labels,
    answer: &serde_json::Value,
) -> Response {
    let mut answer = answer.clone();
    let fields = answer
        .as_object_mut()
        .ok_or_else(|| Error::invalid("the answer of a label write is a machine"))?;
    set_state(ctx, id, None, None, None, Some(labels))?;
    let m = db::get_machine(ctx.c, id)?.ok_or_else(|| Error::not_found(format!("machine {id}")))?;
    fields.insert("labels".into(), serde_json::to_value(&m.info.labels)?);
    Ok(Outcome::Replayed { response: answer })
}

pub(crate) fn set_overlay(ctx: &Ctx<'_>, id: MachineId, identity: &OverlayIdentity) -> Response {
    identity.validate()?;
    let machine = id.to_string();
    let present: bool = ctx.c.query_row(
        "SELECT EXISTS(SELECT 1 FROM machine WHERE id = ?1)",
        [&machine],
        |r| r.get(0),
    )?;
    if !present {
        return Err(Error::gone(format!(
            "machine {id} was removed from the cluster"
        )));
    }
    let taken: bool = ctx.c.query_row(
        "SELECT EXISTS(SELECT 1 FROM machine_overlay WHERE public_key = ?1 AND machine != ?2
                       UNION ALL SELECT 1 FROM retired_overlay_key WHERE public_key = ?1)",
        params![identity.public_key, machine],
        |r| r.get(0),
    )?;
    if taken {
        return Err(Error::conflict(
            "this WireGuard public key belongs to another machine or is retired",
        ));
    }
    ctx.c.execute(
        "INSERT OR IGNORE INTO retired_overlay_key (public_key)
         SELECT public_key FROM machine_overlay WHERE machine = ?1 AND public_key != ?2",
        params![machine, identity.public_key],
    )?;
    let changed = ctx.c.execute(
        "INSERT INTO machine_overlay (machine, public_key, port) VALUES (?1, ?2, ?3)
         ON CONFLICT(machine) DO UPDATE SET public_key = excluded.public_key, port = excluded.port
         WHERE public_key != excluded.public_key OR port != excluded.port",
        params![machine, identity.public_key, identity.port],
    )?;
    if changed != 0 {
        wake_authorization(ctx)?;
    }
    Ok(if changed == 0 {
        Outcome::Ignored
    } else {
        Outcome::Done
    })
}

pub(crate) fn remove(ctx: &Ctx<'_>, id: MachineId, force: bool) -> Response {
    let Some(m) = db::get_machine(ctx.c, id)? else {
        let gone = ctx
            .c
            .query_row(
                "SELECT 1 FROM removed_machine WHERE id = ?1",
                [id.to_string()],
                |_| Ok(()),
            )
            .optional()?
            .is_some();
        // RemovedStaysRemoved: removing again is a no-op.
        return if gone {
            Ok(Outcome::Ignored)
        } else {
            Err(Error::not_found(format!("machine {id}")))
        };
    };
    let allocs = db::allocs_of_machine(ctx.c, id)?;
    super::sandboxes::machine_removed(ctx, id, force)?;
    if !force && !allocs.is_empty() {
        // LeaveOnlyWhenEmpty.
        return Err(violates(
            "LeaveOnlyWhenEmpty",
            format!("machine {id} still holds {} allocations", allocs.len()),
        ));
    }
    // Rule "Release", forced removal: the operator asserts the machine is stopped
    // (ForceOnlyWhenStopped); its rows go without confirmation.
    for a in &allocs {
        db::delete_alloc_copy(ctx.c, a)?;
        super::disk_slots::emptied(ctx, &a.instance)?;
        super::rollout::pod_event(ctx, event_type::POD_STOPPED, a)?;
    }
    // Job attempts placed there are lost with it (a handler run's key is refused now).
    super::handlers::machine_removed(ctx, id)?;
    ctx.c.execute(
        "UPDATE job_run SET state = 'unknown' WHERE state IN ('pending', 'running')
         AND (id, attempt) IN (SELECT id, attempt FROM job_attempt WHERE machine = ?1)",
        [id.to_string()],
    )?;
    ctx.c.execute(
        "INSERT OR REPLACE INTO removed_machine (id, install_id) VALUES (?1, ?2)",
        params![id.to_string(), m.install_id.to_string()],
    )?;
    // (1.1.0, P10) Everything the machine metered ends now (the leader fills up to here).
    super::usage::machine_removed(ctx, id, &allocs)?;
    // (1.2.3) Its capacity is metered up to here.
    super::usage::meter_machines(ctx)?;
    ctx.c.execute(
        "INSERT OR IGNORE INTO retired_overlay_key (public_key) SELECT public_key FROM machine_overlay WHERE machine = ?1",
        [id.to_string()],
    )?;
    ctx.c.execute(
        "INSERT OR IGNORE INTO retired_recipient_key (recipient_key) SELECT recipient_key FROM machine_identity WHERE machine = ?1",
        [id.to_string()],
    )?;
    ctx.c
        .execute("DELETE FROM machine WHERE id = ?1", [id.to_string()])?;
    wake_authorization(ctx)?;
    super::idle_episodes::end(ctx, id)?;
    super::update::remove_machine(ctx.c, id)?;
    super::ingress::remove_machine(ctx.c, id)?;
    ctx.c.execute(
        "DELETE FROM machine_vacate WHERE machine = ?1",
        [id.to_string()],
    )?;
    ctx.c.execute(
        "DELETE FROM machine_suspicion WHERE machine = ?1",
        [id.to_string()],
    )?;
    ctx.c.execute(
        "DELETE FROM drain_episode WHERE machine = ?1",
        [id.to_string()],
    )?;
    super::cell_events::clear_machine_drain(ctx, id)?;
    ctx.c.execute(
        "DELETE FROM observed_volume WHERE machine = ?1",
        [id.to_string()],
    )?;
    ctx.c.execute(
        "DELETE FROM job_mount_configuration WHERE machine = ?1",
        [id.to_string()],
    )?;
    forget_volume_homes(ctx, id)?;
    ctx.event(event_type::MACHINE_LEFT, machine_data(id))?;
    super::cell_events::reachability(ctx, &m, None)?;
    super::route_receipts::machine_targets_changed(ctx, &allocs)?;
    if let Some(cell) = m.info.cell.as_deref() {
        super::cells::complete(ctx, cell)?;
    }
    Ok(Outcome::Done)
}

/// FT-304 (plan `cluster/app/volumes.md`, Types: "if the machine is gone the slot stays
/// pending rather than starting with empty data"): the local persistent data that lived on
/// the removed `machine` is gone with it, but a slot of a volume that is still declared, or that
/// only the version before has (`held`), keeps its `volume_home` row naming the machine. A
/// removed machine never comes back (its ID is never reused), so the scheduler and the placement
/// check (G14) keep that slot pending, and its volume status says why. It starts again, with an empty volume, only once the volume
/// (or its app) is removed and declared again (`volumes::volume_removed` drops the rows of
/// machines that are gone). The rows of volumes no version has any more (`retained` or
/// `deleting`) pin nothing and hold nothing to clean up: they go now, charged up to here.
fn forget_volume_homes(ctx: &Ctx<'_>, machine: MachineId) -> Result<()> {
    let rows: Vec<(String, String)> = {
        let mut st = ctx.c.prepare_cached(
            "SELECT scope, volume FROM volume_home WHERE machine = ?1
             UNION SELECT app, name FROM local_disk WHERE machine = ?1 ORDER BY 1, 2",
        )?;
        st.query_map([machine.to_string()], |r| Ok((r.get(0)?, r.get(1)?)))?
            .collect::<rusqlite::Result<_>>()?
    };
    for (scope, volume) in rows {
        let declared = super::deploy::load_decl(ctx.c, &scope)?.is_some_and(|d| {
            d.declared
                .get("volumes")
                .and_then(serde_json::Value::as_object)
                .is_some_and(|vs| {
                    vs.values().any(|v| {
                        v.get("name").and_then(serde_json::Value::as_str) == Some(volume.as_str())
                    })
                })
        });
        if !declared && !super::held::is_held(ctx.c, &scope, Kind::Volume, &volume)? {
            super::usage::settle_volume(ctx, &scope, &volume)?;
            super::volumes::forget_gone_disks(ctx, &scope, &volume)?;
            super::volumes::clear_unbacked_resource(ctx, &scope, &volume)?;
        }
    }
    Ok(())
}

/// (1.1.0) `UpdateMachineFacts`: a machine measured itself at start and its numbers (or its
/// reservation overrides) differ from the record. Capacity and allocatable follow; nothing
/// is evicted, so a host that came back smaller reports negative availability until pods
/// leave (plan `cluster/machines.md`).
pub(crate) fn update_facts(
    ctx: &Ctx<'_>,
    machine: MachineId,
    facts: &MachineFacts,
    reserve: &Reserve,
) -> Response {
    let Some(mut m) = db::get_machine(ctx.c, machine)? else {
        return Err(Error::not_found(format!("machine {machine}")));
    };
    let before = m.clone();
    m.info.facts = facts.clone();
    m.info.reserve = reserve.clone();
    m.info.capacity = measured_capacity(facts, &before.info.capacity);
    m.info.allocatable = system_allocatable(&m.info.capacity, reserve);
    if m == before {
        return Ok(Outcome::Ignored);
    }
    // (1.2.3) The old capacity is metered up to here.
    super::usage::meter_machines(ctx)?;
    db::update_machine(ctx.c, &m, ctx.idx)?;
    Ok(Outcome::Done)
}

// ───────────────────────────── 1.1.0 measured resources (P6) ─────────────────────────────

/// Default system reservation (plan `cluster/machines.md`): 0.25 cores ...
pub const DEFAULT_RESERVE_CPU_MILLI: u64 = 250;
/// ... 512Mi plus 5 % of memory ...
pub const DEFAULT_RESERVE_MEMORY_BYTES: u64 = 512 << 20;
/// ... and 10 % of disk.
pub const DEFAULT_RESERVE_DISK_PERCENT: u64 = 10;

/// What the OS and the daemon keep: each override of `reserve`, else the default.
pub fn system_reserve(capacity: &Quantity, reserve: &Reserve) -> Quantity {
    Quantity {
        cpu_milli: reserve.cpu_milli.unwrap_or(DEFAULT_RESERVE_CPU_MILLI),
        memory_bytes: reserve.memory_bytes.unwrap_or_else(|| {
            DEFAULT_RESERVE_MEMORY_BYTES.saturating_add(capacity.memory_bytes / 20)
        }),
        disk_bytes: reserve.disk_bytes.unwrap_or_else(|| {
            capacity
                .disk_bytes
                .saturating_mul(DEFAULT_RESERVE_DISK_PERCENT)
                .div_ceil(100)
        }),
        gpu: 0,
    }
}

/// Capacity minus the system reservation (never below zero). This is the machine record's
/// `allocatable`; [`allocatable`] subtracts the handler reservation of controllers from it.
pub fn system_allocatable(capacity: &Quantity, reserve: &Reserve) -> Quantity {
    #[cfg(feature = "integration-faults")]
    if std::env::var_os("NCA_FIXTURE_NO_MACHINE_RESERVE").is_some() {
        return *capacity;
    }
    let r = system_reserve(capacity, reserve);
    Quantity {
        cpu_milli: capacity.cpu_milli.saturating_sub(r.cpu_milli),
        memory_bytes: capacity.memory_bytes.saturating_sub(r.memory_bytes),
        disk_bytes: capacity.disk_bytes.saturating_sub(r.disk_bytes),
        gpu: capacity.gpu,
    }
}

/// The measured totals; a dimension that could not be measured keeps `fallback`'s value.
pub fn measured_capacity(facts: &MachineFacts, fallback: &Quantity) -> Quantity {
    Quantity {
        cpu_milli: facts.cpu_milli.unwrap_or(fallback.cpu_milli),
        memory_bytes: facts.memory_bytes.unwrap_or(fallback.memory_bytes),
        disk_bytes: facts.disk_bytes.unwrap_or(fallback.disk_bytes),
        gpu: fallback.gpu,
    }
}

/// The handler reservation every controller holds back: per app with handlers, the largest
/// handler `cpu` and `memory`, summed over apps (plan `cluster/machines.md`).
/// (P8) Read from the `handler` table (`state::handlers::reserve`).
pub(crate) fn handler_reserve(c: &Connection) -> Result<Quantity> {
    let mut room = super::handlers::reserve(c)?;
    let pool = super::responders::reserve(c)?;
    room.cpu_milli = room.cpu_milli.saturating_add(pool.cpu_milli);
    room.memory_bytes = room.memory_bytes.saturating_add(pool.memory_bytes);
    Ok(room)
}

/// THE allocatable of a machine, used by the scheduler, the apply-side placement check and
/// the API: capacity minus the system reservation (the record's `allocatable`, see
/// [`system_allocatable`]) and, on controllers, minus the handler reservation
/// (`handler_reserve`, from [`handler_reserve`]).
pub fn allocatable(info: &MachineInfo, controller: bool, handler_reserve: &Quantity) -> Quantity {
    let mut a = info.allocatable;
    // extend here: P8 (handler reservation on controllers; P8 fills `handler_reserve`)
    if controller {
        a.cpu_milli = a.cpu_milli.saturating_sub(handler_reserve.cpu_milli);
        a.memory_bytes = a.memory_bytes.saturating_sub(handler_reserve.memory_bytes);
    }
    a
}

/// Capacity, allocatable and allocated of one machine; available may be negative.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct MachineResources {
    pub capacity: Quantity,
    pub allocatable: Quantity,
    pub allocated: Quantity,
    pub responder_reserved: Quantity,
    pub responder_allocated: Quantity,
}

impl MachineResources {
    /// Allocatable minus allocated, per dimension: (millicores, bytes, bytes).
    pub fn available(&self) -> (i128, i128, i128) {
        let d = |a: u64, b: u64| i128::from(a) - i128::from(b);
        (
            d(self.allocatable.cpu_milli, self.allocated.cpu_milli),
            d(self.allocatable.memory_bytes, self.allocated.memory_bytes),
            d(self.allocatable.disk_bytes, self.allocated.disk_bytes),
        )
    }
}

/// The four quantities of one machine (the one place they are derived).
pub fn resources(
    info: &MachineInfo,
    controller: bool,
    handler_reserve: &Quantity,
    allocated: Quantity,
) -> MachineResources {
    MachineResources {
        capacity: info.capacity,
        allocatable: allocatable(info, controller, handler_reserve),
        allocated,
        responder_reserved: if controller {
            *handler_reserve
        } else {
            Quantity::default()
        },
        responder_allocated: Quantity::default(),
    }
}

/// The slots whose local volume or external disk is on machine `m` of `snap`, if it has less
/// than nothing available in some dimension, as the API reports it.
pub(super) fn overcommitted(
    c: &Connection,
    snap: &super::ClusterSnapshot,
    m: &MachineRecord,
) -> Result<Option<BTreeSet<InstanceId>>> {
    let controller = snap.controllers.contains(&m.id);
    let pool = &snap.handler_reserve;
    let (cpu, memory, disk) =
        resources_with_pool(c, m, controller, pool, Volumes::Running)?.available();
    if cpu.min(memory).min(disk) >= 0 {
        return Ok(None);
    }
    let mut slots = db::volume_homes_on(c, m.id)?;
    slots.extend(super::volumes::slots_attached_to(c, m.id)?);
    Ok(Some(slots))
}

impl super::StateReader {
    /// The original grant persists through promotion and ends with this enrollment.
    pub fn automatic_machines(&self) -> Result<BTreeSet<MachineId>> {
        self.read(|c| {
            let mut st = c.prepare_cached("SELECT machine FROM machine_automatic")?;
            st.query_map([], |r| r.get::<_, String>(0))?
                .map(|m| m?.parse())
                .collect()
        })
    }

    pub(crate) fn is_automatic(&self, id: MachineId) -> Result<bool> {
        self.read(|c| {
            Ok(c.query_row(
                "SELECT EXISTS(SELECT 1 FROM machine_automatic WHERE machine=?1)",
                [id.to_string()],
                |r| r.get(0),
            )?)
        })
    }
}

/// Whether `id` is a controller (`machine_identity.control_plane`).
pub(crate) fn is_controller(c: &Connection, id: MachineId) -> Result<bool> {
    Ok(c.query_row(
        "SELECT control_plane FROM machine_identity WHERE machine = ?1",
        [id.to_string()],
        |r| r.get::<_, bool>(0),
    )
    .optional()?
    .unwrap_or(false))
}

/// Every controller (`machine_identity.control_plane`).
pub(crate) fn controllers(c: &Connection) -> Result<BTreeSet<MachineId>> {
    let mut st = c.prepare_cached("SELECT machine FROM machine_identity WHERE control_plane")?;
    let rows = st.query_map([], |r| r.get::<_, String>(0))?;
    let mut out = BTreeSet::new();
    for row in rows {
        if let Ok(id) = row?.parse() {
            out.insert(id);
        }
    }
    Ok(out)
}

/// Disk the declared `size` of `volume` (of `scope`) reserves on its machine: local
/// storage only (ephemeral, and persistent on the `local` driver).
pub(crate) fn local_volume_size(v: &Volume) -> (u64, bool) {
    let local = match v.kind {
        VolumeType::Ephemeral => true,
        VolumeType::Persistent => v.scope == VolumeScope::Pod && v.driver.name == "local",
        VolumeType::Memory | VolumeType::Shared => false,
    };
    if !local {
        return (0, false);
    }
    let size = v
        .size
        .as_deref()
        .and_then(|s| parse_bytes(s).ok())
        .unwrap_or(0);
    (size, v.kind == VolumeType::Persistent)
}

/// Disk the local volumes of `pod` (of `app`) reserve on the machine it runs on:
/// (all local volumes, the persistent ones alone).
pub(crate) fn pod_volume_disk(c: &Connection, app: &str, pod: &Pod) -> Result<(u64, u64)> {
    let (mut all, mut persistent) = (0u64, 0u64);
    for (_, _, v) in mounted_volumes(c, app, pod)? {
        let (size, durable) = local_volume_size(&v);
        all = all.saturating_add(size);
        if durable {
            persistent = persistent.saturating_add(size);
        }
    }
    Ok((all, persistent))
}

/// THE need of a slot on one machine, for the scheduler's fit and the apply-side check: its
/// `request` (its own requests and the declared size of every local volume it mounts) less
/// `stored`, the size of those volumes whose data is on that machine already while the slot
/// has no allocation there. [`homed_volume_disk`] counts them as used, at their size now.
pub(crate) fn slot_need(request: Quantity, stored: u64) -> Quantity {
    Quantity {
        disk_bytes: request.disk_bytes.saturating_sub(stored),
        ..request
    }
}

/// The volume rows `pod` (of `app`) mounts, as (scope, name, row): each mount's volume is
/// found by name in the pod's app, then at the top level.
fn mounted_volumes(c: &Connection, app: &str, pod: &Pod) -> Result<Vec<(String, String, Volume)>> {
    let mut out = Vec::new();
    for m in &pod.mounts {
        for scope in [app, ""] {
            if let Some((v, _)) = db::get_typed::<Volume>(c, Kind::Volume, scope, &m.volume)? {
                out.push((scope.to_string(), m.volume.clone(), v));
                break;
            }
        }
    }
    Ok(out)
}

/// Whose volumes a slot's allocation counts with while a rollout has yet to replace its pod.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Volumes {
    /// Those of the pod that runs: what the machine holds, and what the API reports.
    Running,
    /// Those of the app's declaration, so the replacement's room is held for it before the old
    /// pod is gone. What `apply` decides by: controllers of two versions apply the same log
    /// while a cluster updates, so what this gives must not change.
    Declared,
}

/// Disk held on `machine` by local persistent volumes beyond what its allocation rows
/// recorded when they were placed: the volumes of instances that have no allocation there
/// (stopped or moved slots keep their data where it is), and for slots with an allocation
/// there what [`beyond_running`] or [`beyond_allocation`] finds (growth since placement,
/// COR-315, and the volumes the pod no longer mounts). Each local persistent volume with data
/// here is so charged once until its data is deleted (`volumes::cleaned` drops its
/// `volume_home` row). Read by [`allocated_on`] and by the apply-side fit
/// (`alloc::Reservations::read`), so neither double-books nor forgets a volume's disk.
pub(crate) fn homed_volume_disk(
    c: &Connection,
    machine: MachineId,
    volumes: Volumes,
) -> Result<u64> {
    let mut st = c.prepare_cached(
        "SELECT h.instance, h.scope, h.volume,
                EXISTS (SELECT 1 FROM allocation a WHERE a.instance = h.instance AND a.machine = ?1)
         FROM volume_home h WHERE h.machine = ?1",
    )?;
    let rows: Vec<(String, String, String, bool)> = st
        .query_map([machine.to_string()], |r| {
            Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?))
        })?
        .collect::<rusqlite::Result<_>>()?;
    let mut total = 0u64;
    let mut placed: BTreeMap<String, Vec<(String, String)>> = BTreeMap::new();
    for (instance, scope, volume, allocated_here) in rows {
        if allocated_here {
            placed.entry(instance).or_default().push((scope, volume));
        } else if let Some((v, _)) = db::get_typed::<Volume>(c, Kind::Volume, &scope, &volume)? {
            total = total.saturating_add(local_volume_size(&v).0);
        }
    }
    for (instance, homed) in &placed {
        let beyond = match volumes {
            Volumes::Running => beyond_running(c, machine, instance, homed)?,
            Volumes::Declared => None,
        };
        total = total.saturating_add(match beyond {
            Some(bytes) => bytes,
            None => beyond_allocation(c, machine, instance, homed)?,
        });
    }
    Ok(total)
}

/// [`beyond_allocation`] for a slot whose pod on `machine` is of an older generation than the
/// app's: the size of each homed volume now, less the size it was placed with. A volume that
/// only the new declaration has is on no pod yet and counts nothing. `None`: the pod is of the
/// current generation, so the declaration names its volumes, or the history no longer holds
/// the declaration it was placed with.
fn beyond_running(
    c: &Connection,
    machine: MachineId,
    instance: &str,
    homed: &[(String, String)],
) -> Result<Option<u64>> {
    let Ok(i) = instance.parse::<InstanceId>() else {
        return Ok(None);
    };
    let current = db::get_resource(c, Kind::Pod, &i.app, &i.pod)?.map(|r| r.generation);
    let mut st = c.prepare_cached(
        "SELECT a.generation, d.created_at
         FROM allocation a JOIN pod_detail d USING (instance, generation, allocated_at)
         WHERE a.instance = ?1 AND a.machine = ?2",
    )?;
    let rows: Vec<(i64, Millis)> = st
        .query_map(params![instance, machine.to_string()], |r| {
            Ok((r.get(0)?, r.get(1)?))
        })?
        .collect::<rusqlite::Result<_>>()?;
    if rows.iter().all(|(g, _)| Some(db::u(*g)) == current) {
        return Ok(None);
    }
    let mut placed: BTreeMap<String, u64> = BTreeMap::new();
    for (_, at) in rows {
        let Some(declared) = super::deploy::declared_at(c, &i.app, at)? else {
            return Ok(None);
        };
        for (name, size) in super::deploy::local_volumes(&declared) {
            let held = placed.entry(name).or_default();
            *held = size.max(*held);
        }
    }
    let mut beyond = 0u64;
    for (scope, volume) in homed {
        if let Some((v, _)) = db::get_typed::<Volume>(c, Kind::Volume, scope, volume)? {
            let held = placed.get(volume).copied().unwrap_or(0);
            beyond = beyond.saturating_add(local_volume_size(&v).0.saturating_sub(held));
        }
    }
    Ok(Some(beyond))
}

/// What the allocation rows of `instance` on `machine` hold less than the disk it keeps
/// there now (`homed`: the (scope, volume) of its local persistent volumes with data here).
///
/// Growth: per row, the request and the local volume sizes the pod declares now (the
/// scheduler's request of the pod, `scheduler::model`) minus the disk recorded at placement.
/// A local volume only grows while declared (a shrink is refused), so this is the growth
/// since the placement.
///
/// Unmounted: the homed volumes the pod does not mount now (declaration dropped and the
/// volume retained or waiting for cleanup, or the pod gone while its row stops). Their data
/// stays here, but no request now holds it. A row placed while they were mounted still holds
/// them in its recorded disk, beyond the request now: the most any row holds beyond it is
/// taken off, so they are not charged twice while that row stops, and the replacement is
/// placed against the same reservation as before.
fn beyond_allocation(
    c: &Connection,
    machine: MachineId,
    instance: &str,
    homed: &[(String, String)],
) -> Result<u64> {
    let Ok(i) = instance.parse::<InstanceId>() else {
        return Ok(0);
    };
    let (now, mounted) = match db::get_typed::<Pod>(c, Kind::Pod, &i.app, &i.pod)? {
        Some((pod, _)) => {
            let mounted = mounted_volumes(c, &i.app, &pod)?;
            let volumes = mounted
                .iter()
                .map(|(_, _, v)| local_volume_size(v).0)
                .fold(0u64, u64::saturating_add);
            let request = super::alloc::resources_quantity(pod.resources.as_ref())?.disk_bytes;
            (request.saturating_add(volumes), mounted)
        }
        None => (0, Vec::new()),
    };
    let mut unmounted = 0u64;
    for (scope, volume) in homed {
        if mounted.iter().any(|(s, n, _)| s == scope && n == volume) {
            continue;
        }
        if let Some((v, _)) = db::get_typed::<Volume>(c, Kind::Volume, scope, volume)? {
            unmounted = unmounted.saturating_add(local_volume_size(&v).0);
        }
    }
    let mut st = c.prepare_cached(
        "SELECT COALESCE(e.disk_bytes, 0)
         FROM allocation a LEFT JOIN allocation_extra e
           ON e.instance = a.instance AND e.generation = a.generation
         WHERE a.instance = ?1 AND a.machine = ?2",
    )?;
    let held: Vec<i64> = st
        .query_map(params![instance, machine.to_string()], |r| r.get(0))?
        .collect::<rusqlite::Result<_>>()?;
    let (mut growth, mut beyond) = (0u64, 0u64);
    for h in held.into_iter().map(db::u) {
        growth = growth.saturating_add(now.saturating_sub(h));
        beyond = beyond.max(h.saturating_sub(now));
    }
    Ok(growth.saturating_add(unmounted.saturating_sub(beyond)))
}

/// What is reserved on `machine`: the requests of every allocation row there (stopping
/// ones keep theirs until deleted) plus the local persistent volumes it stores, at their
/// declared size now ([`homed_volume_disk`]). As they reserve it, without the least that a pod
/// counts for ([`resources_with_pool`] has it).
pub(crate) fn allocated_on(
    c: &Connection,
    machine: MachineId,
    volumes: Volumes,
) -> Result<Quantity> {
    let (cpu, memory, disk): (i64, i64, i64) = c
        .prepare_cached(
            "SELECT COALESCE(SUM(a.cpu_milli), 0), COALESCE(SUM(a.memory_bytes), 0),
                COALESCE(SUM(COALESCE(e.disk_bytes, 0)), 0)
         FROM allocation a LEFT JOIN allocation_extra e
           ON e.instance = a.instance AND e.generation = a.generation
         WHERE a.machine = ?1 AND a.instance NOT GLOB '*/*.hr-*/*'",
        )?
        .query_row([machine.to_string()], |r| {
            Ok((r.get(0)?, r.get(1)?, r.get(2)?))
        })?;
    let mut used = Quantity {
        cpu_milli: db::u(cpu),
        memory_bytes: db::u(memory),
        disk_bytes: db::u(disk).saturating_add(homed_volume_disk(c, machine, volumes)?),
        gpu: 0,
    };
    super::sandbox_capacity::include(c, machine, &mut used)?;
    Ok(used)
}

/// The resources of `m` from committed state.
pub(crate) fn machine_resources(
    c: &Connection,
    m: &MachineRecord,
    volumes: Volumes,
) -> Result<MachineResources> {
    let controller = is_controller(c, m.id)?;
    resources_with_pool(c, m, controller, &handler_reserve(c)?, volumes)
}

/// A live or stopping responder consumes the controller pool, never ordinary
/// allocatable capacity. Return both sides of that accounting from the same read.
pub(crate) fn resources_with_pool(
    c: &Connection,
    m: &MachineRecord,
    controller: bool,
    pool: &Quantity,
    volumes: Volumes,
) -> Result<MachineResources> {
    let mut held = allocated_on(c, m.id, volumes)?;
    super::least::count(c, m.id, &mut held)?;
    for (_, left) in super::disk_slots::kept_on(c, m.id)? {
        held.cpu_milli = held.cpu_milli.saturating_add(left.cpu_milli);
        held.memory_bytes = held.memory_bytes.saturating_add(left.memory_bytes);
    }
    let mut res = resources(&m.info, controller, pool, held);
    if controller {
        res.responder_allocated = c
            .prepare_cached(
                "SELECT COALESCE(SUM(cpu_milli),0), COALESCE(SUM(memory_bytes),0)
             FROM allocation WHERE machine=?1 AND instance GLOB '*/*.hr-*/*'",
            )?
            .query_row([m.id.to_string()], |r| {
                Ok(Quantity {
                    cpu_milli: db::u(r.get(0)?),
                    memory_bytes: db::u(r.get(1)?),
                    ..Default::default()
                })
            })?;
    }
    Ok(res)
}

/// Whether `machine` stores a local persistent volume (retained ones included): such a
/// machine cannot be drained and is never idle (plan `cluster/app/volumes.md`).
pub(crate) fn holds_local_persistent(c: &Connection, machine: MachineId) -> Result<bool> {
    if super::sandbox_capacity::pinned(c, machine)? {
        return Ok(true);
    }
    let homed: bool = c.query_row(
        "SELECT EXISTS(SELECT 1 FROM volume_home WHERE machine = ?1)",
        [machine.to_string()],
        |r| r.get(0),
    )?;
    if homed {
        return Ok(true);
    }
    Ok(c.query_row(
        "SELECT EXISTS(SELECT 1 FROM provisioned_volume WHERE machine = ?1 AND backing = 'local'
                       AND type = 'persistent' AND state != 'deleting')",
        [machine.to_string()],
        |r| r.get(0),
    )?)
}

/// The `data` of `machine.ready`, `machine.suspected`, `machine.lost`, `machine.drained` and
/// `machine.left`: `{"machine_id"}` and nothing else.
// ───────────────────── decision 56 (1.1.0): the leader's liveness view ─────────────────────

/// What the leader's failure detection knows of the machines now (leader memory, never
/// committed): see [`super::ClusterSnapshot::not_alive`].
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub(crate) struct Liveness {
    pub not_alive: BTreeSet<MachineId>,
    pub suspected: BTreeSet<MachineId>,
}

/// The leader's liveness probe over the committed machines (`scheduler::liveness`).
pub(crate) type LivenessProbe =
    std::sync::Arc<dyn Fn(&super::Rows<MachineRecord>) -> Liveness + Send + Sync>;

type NodeConn = std::sync::Mutex<rusqlite::Connection>;

/// One probe per node (keyed by its state connection, as the usage inbox): the leader term
/// that runs on the node registers it; it answers empty once the term is over.
fn liveness_probes() -> &'static std::sync::Mutex<
    std::collections::HashMap<usize, (std::sync::Weak<NodeConn>, LivenessProbe)>,
> {
    static PROBES: std::sync::OnceLock<
        std::sync::Mutex<
            std::collections::HashMap<usize, (std::sync::Weak<NodeConn>, LivenessProbe)>,
        >,
    > = std::sync::OnceLock::new();
    PROBES.get_or_init(Default::default)
}

/// Registers this node's liveness probe (a new leader term replaces the previous one).
pub(crate) fn register_liveness(state: &super::StateReader, probe: LivenessProbe) {
    if let Ok(mut all) = liveness_probes().lock() {
        all.retain(|_, (node, _)| node.strong_count() > 0);
        all.insert(
            std::sync::Arc::as_ptr(&state.conn) as usize,
            (std::sync::Arc::downgrade(&state.conn), probe),
        );
    }
}

/// Fills the leader's liveness view into `snap` (nothing off the leader).
pub(crate) fn fill_liveness(state: &super::StateReader, snap: &mut super::ClusterSnapshot) {
    let probe = liveness_probes().lock().ok().and_then(|all| {
        all.get(&(std::sync::Arc::as_ptr(&state.conn) as usize))
            .map(|(_, p)| p.clone())
    });
    if let Some(probe) = probe {
        let l = probe(&snap.machines);
        snap.not_alive = l.not_alive;
        snap.suspected = l.suspected;
    }
}

impl super::ClusterSnapshot {
    /// Whether `m` may receive a new placement now: eligible (committed) and known alive by
    /// the leader (decision 56).
    pub fn placeable(&self, m: &MachineRecord) -> bool {
        m.eligible() && !self.not_alive.contains(&m.id)
    }
}

impl super::StateReader {
    /// Of `allocations`, the ones whose machine sent their start receipt.
    pub(crate) fn started(
        &self,
        allocations: &[(InstanceId, u64, LogIndex)],
    ) -> Result<BTreeSet<(InstanceId, u64, LogIndex)>> {
        if allocations.is_empty() {
            return Ok(BTreeSet::new());
        }
        self.read(|c| {
            let mut st = c.prepare_cached(
                "SELECT EXISTS(SELECT 1 FROM pod_start_receipt
                 WHERE instance = ?1 AND generation = ?2 AND allocated_at = ?3)",
            )?;
            let mut out = BTreeSet::new();
            for (i, g, at) in allocations {
                if st.query_row(params![i.to_string(), db::i(*g), db::i(*at)], |r| {
                    r.get::<_, bool>(0)
                })? {
                    out.insert((i.clone(), *g, *at));
                }
            }
            Ok(out)
        })
    }
}

pub(crate) fn machine_data(id: MachineId) -> serde_json::Value {
    serde_json::json!({ "machine_id": id.to_string() })
}

/// `machine.joined` data, exactly the documented keys.
fn joined_data(id: MachineId, info: &MachineInfo, controller: bool) -> serde_json::Value {
    serde_json::json!({
        "machine_id": id.to_string(),
        "role": if controller { "controller" } else { "worker" },
        "address": info.advertise.to_string(),
        "architecture": info
            .facts
            .arch
            .clone()
            .unwrap_or_else(|| crate::machine::facts::architecture(&info.architecture)),
        "zone": info.facts.zone,
        "cloud": info.facts.cloud,
        "instance_id": info.facts.instance_id,
        "instance_type": info.facts.instance_type,
        "labels": info.labels,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A label write answers the labels it committed (merged with a write on another key that
    /// committed first), and a repeat of its key answers that again after a later write.
    #[test]
    fn a_label_write_and_its_repeat_answer_what_it_committed() {
        let c = Connection::open_in_memory().unwrap();
        c.execute_batch(super::super::schema::STATE_DB).unwrap();
        let info = serde_json::json!({
            "hostname": "m", "addresses": [], "advertise": "10.0.0.1:7400",
            "architecture": "amd64", "operating_system": "linux", "daemon_version": "t",
            "capacity": Quantity::default(), "allocatable": Quantity::default(),
            "labels": {}, "cell": null, "ingress": false,
        });
        c.execute(
            "INSERT INTO machine (id, install_id, info, state, reachable, joined, block, changed_at)
             VALUES ('0000000000000002', ?1, ?2, 'active', 1, 1, '10.1.0.0/24', 0)",
            params![uuid::Uuid::nil().to_string(), info.to_string()],
        )
        .unwrap();
        let id = MachineId(2);
        let write = |idx: LogIndex, key: &str, k: &str, v: &str, seen: i64| {
            let entry = Entry {
                at: 1_000,
                idempotency: Some(IdempotencyKey {
                    key: key.into(),
                    token: TokenId("t".into()),
                    request_hash: format!("{k}={v}").into_bytes(),
                }),
                command: Command::LabelMachine {
                    id,
                    labels: [(k.to_string(), v.to_string())].into(),
                    answer: serde_json::json!({"labels": {}, "last_seen": seen}),
                },
            };
            super::super::apply::run(&c, idx, 1, None, &entry).unwrap()
        };
        write(5, "b", "y", "one", 1);
        let first = write(6, "a", "x", "one", 2);
        let answer = serde_json::json!({"labels": {"x": "one", "y": "one"}, "last_seen": 2});
        assert_eq!(first, Outcome::Replayed { response: answer });
        write(7, "c", "x", "two", 3);
        assert_eq!(write(8, "a", "x", "one", 4), first);
        let m = db::get_machine(&c, id).unwrap().unwrap();
        assert_eq!((m.info.labels["x"].as_str(), m.changed_at), ("two", 7));
    }
}
