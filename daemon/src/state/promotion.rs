//! A reservation alone confers no authority. Claiming it consumes the generation
//! and irreversibly marks the recipient trusted, before any key bytes may leave.
//! A lost response can be recovered with the next generation until the first
//! authenticated controller renewal. No certificate or secret enters this log.
use super::{StateReader, apply::Ctx, db, machines, zones};
use crate::types::*;
use crate::{Error, Result};
use rusqlite::{Connection, OptionalExtension, params};
use std::collections::BTreeSet;
use uuid::Uuid;

const RESERVATION_MS: Millis = 30_000;

fn denied() -> Error {
    Error::forbidden("no current controller promotion for this installation")
}

pub(super) fn reserved(c: &Connection, id: MachineId, at: Millis) -> Result<bool> {
    Ok(c.query_row(
        "SELECT EXISTS(SELECT 1 FROM machine_promotion WHERE machine=?1 AND expires_at>?2)",
        params![id.to_string(), at],
        |r| r.get(0),
    )?)
}

pub(super) fn awaiting_confirmation(c: &Connection, id: MachineId) -> Result<bool> {
    Ok(c.query_row(
        "SELECT EXISTS(SELECT 1 FROM machine_promotion WHERE machine=?1 AND claimed_generation IS NOT NULL)",
        [id.to_string()], |r| r.get(0),
    )?)
}

/// Zoned layouts use dedicated controllers. A replacement needs its own
/// positive ingress observation before the original machine can leave.
pub(super) fn protect_zones(c: &Connection, id: MachineId) -> Result<()> {
    let policy = zones::Policy::current(c)?;
    if !policy.enabled() {
        return Ok(());
    }
    let mut uncovered = policy.configured.clone();
    for m in db::all_machines(c)? {
        if m.id != id
            && m.eligible()
            && policy.ingress.contains(&m.id)
            && !policy.updating.contains(&m.id)
            && let Some(zone) = zones::aws_zone(&m)
        {
            uncovered.remove(zone);
        }
    }
    if !uncovered.is_empty() {
        return Err(Error::conflict(
            "replacement ingress must be ready in every required zone",
        ));
    }
    Ok(())
}

pub(super) fn eligible(c: &Connection, id: MachineId, disk_bytes: u64) -> Result<MachineRecord> {
    super::tokens::require_automatic(c)?;
    let m = db::get_machine(c, id)?.ok_or_else(denied)?;
    if !m.eligible() || !c.query_row(
        "SELECT EXISTS(SELECT 1 FROM machine_automatic WHERE machine=?1)
           AND NOT EXISTS(SELECT 1 FROM update_machine WHERE machine=?1 AND state IN ('preparing','updating'))",
        [id.to_string()], |r| r.get::<_,bool>(0),
    )? {
        return Err(denied());
    }
    // A retry only recovers the committed role. It takes no further worker
    // capacity and must survive unrelated changes of bounds or membership.
    if machines::is_controller(c, id)? {
        return Ok(m);
    }
    if !c.query_row(
        "SELECT COUNT(*)>=3 FROM machine WHERE joined AND state!='leaving'",
        [],
        |r| r.get::<_, bool>(0),
    )? {
        return Err(Error::conflict("too few joined machines for a promotion"));
    }
    super::shortage::check_floor_drain(c, id)?;
    let required = zones::configured(c)?;
    if !required.is_empty() {
        protect_zones(c, id)?;
        if crate::proxy::is_ingress(&m)
            || !zones::aws_zone(&m).is_some_and(|zone| required.iter().any(|z| z == zone))
            || !db::allocs_of_machine(c, id)?.is_empty()
            || !db::volume_homes_on(c, id)?.is_empty()
            || !super::volumes::slots_attached_to(c, id)?.is_empty()
        {
            return Err(Error::conflict(
                "a dedicated controller needs an empty machine without attached disks",
            ));
        }
    }
    let used = machines::allocated_on(c, id, machines::Volumes::Running)?;
    let capacity = m.info.allocatable;
    super::responders::check_fit(id, &capacity, &machines::handler_reserve(c)?, &used)?;
    if capacity.cpu_milli == 0
        || capacity.memory_bytes == 0
        || capacity.disk_bytes.saturating_sub(used.disk_bytes) < disk_bytes
    {
        return Err(Error::conflict(
            "insufficient room for controller state and existing workloads",
        ));
    }
    Ok(m)
}

impl StateReader {
    /// Fetch any notice with the existing recipient check on the membership
    /// connection. A large view read must not hold up lease renewal.
    pub(crate) fn renewal_notice(
        &self,
        id: MachineId,
        key: &str,
    ) -> Result<Option<(LogIndex, u64)>> {
        let c = super::lock(&self.membership_conn)?;
        c.prepare_cached(
            "SELECT p.generation,p.disk_bytes FROM machine_identity i
             LEFT JOIN machine_promotion p ON p.machine=i.machine
               AND (p.expires_at>?3 OR p.claimed_generation IS NOT NULL)
             WHERE i.machine=?1 AND i.recipient_key=?2",
        )?
        .query_row(params![id.to_string(), key, now_ms()], |r| {
            Ok(r.get::<_, Option<i64>>(0)?
                .zip(r.get::<_, Option<i64>>(1)?)
                .map(|(generation, disk)| (db::u(generation), db::u(disk))))
        })
        .optional()?
        .ok_or_else(|| Error::gone("this machine's recipient identity was removed"))
    }

    pub(crate) fn check_promotion(&self, id: MachineId, disk_bytes: u64) -> Result<()> {
        self.read(|c| {
            if machines::is_controller(c, id)? {
                return Err(denied());
            }
            eligible(c, id, disk_bytes).map(|_| ())
        })
    }

    pub(crate) fn pending_promotions(&self) -> Result<BTreeSet<MachineId>> {
        self.read(|c| {
            let mut st =
                c.prepare_cached("SELECT machine FROM machine_promotion WHERE expires_at>?1")?;
            st.query_map([now_ms()], |r| r.get::<_, String>(0))?
                .map(|row| row?.parse())
                .collect()
        })
    }

    /// The notice is only a hint. Every condition is checked again on claim.
    pub(crate) fn promotion_notice(&self, id: MachineId) -> Result<Option<(LogIndex, u64)>> {
        self.read(|c| {
            Ok(c.prepare_cached(
                "SELECT generation, disk_bytes FROM machine_promotion
                 WHERE machine=?1 AND (expires_at>?2 OR claimed_generation IS NOT NULL)",
            )?
            .query_row(params![id.to_string(), now_ms()], |r| {
                Ok((db::u(r.get(0)?), db::u(r.get(1)?)))
            })
            .optional()?)
        })
    }

    /// Recheck a specific successful delivery after a read barrier and immediately
    /// before returning key material. Removed, replaced and closed grants fail.
    pub(crate) fn verify_delivery(
        &self,
        id: MachineId,
        install: Uuid,
        key: &str,
        generation: LogIndex,
    ) -> Result<MachineRecord> {
        self.read(|c| {
            let m = eligible(c, id, 0)?;
            if m.install_id != install || !c.query_row(
                "SELECT EXISTS(SELECT 1 FROM machine_promotion p JOIN machine_identity i USING(machine)
                 WHERE p.machine=?1 AND p.claimed_generation=?2 AND p.install_id=?3
                 AND i.control_plane AND p.recipient_key=?4 AND i.recipient_key=?4)",
                params![id.to_string(), db::i(generation), install.to_string(), key], |r| r.get::<_, bool>(0),
            )? {
                return Err(denied());
            }
            Ok(m)
        })
    }
}

pub(super) fn reserve(
    ctx: &Ctx<'_>,
    id: MachineId,
    install: Uuid,
    key: &str,
    membership: Option<LogIndex>,
    disk_bytes: u64,
) -> Response {
    let c = ctx.c;
    if membership.is_none() || membership != ctx.membership_idx || disk_bytes == 0 {
        return Err(Error::conflict(
            "membership or controller requirements changed",
        ));
    }
    let m = eligible(c, id, disk_bytes)?;
    if m.install_id != install || !c.query_row(
        "SELECT EXISTS(SELECT 1 FROM machine_identity WHERE machine=?1 AND recipient_key=?2 AND NOT control_plane)",
        params![id.to_string(),key], |r| r.get::<_,bool>(0),
    )? {
        return Err(denied());
    }
    if c.query_row(
        "SELECT EXISTS(SELECT 1 FROM machine_promotion WHERE expires_at>?1)",
        [ctx.at],
        |r| r.get::<_, bool>(0),
    )? {
        return Err(Error::conflict(
            "a controller promotion is already in progress",
        ));
    }
    c.execute(
        "DELETE FROM machine_promotion WHERE claimed_generation IS NULL AND expires_at<=?1",
        [ctx.at],
    )?;
    c.execute(
        "INSERT INTO machine_promotion(machine,install_id,recipient_key,generation,membership_idx,expires_at,disk_bytes)
         VALUES(?1,?2,?3,?4,?5,?6,?7)",
        params![id.to_string(), install.to_string(), key, db::i(ctx.idx), membership.map(db::i), ctx.at.saturating_add(RESERVATION_MS), db::i(disk_bytes)],
    )?;
    super::idle_episodes::end(ctx, id)?;
    Ok(Outcome::Done)
}

pub(super) fn claim(
    ctx: &Ctx<'_>,
    id: MachineId,
    install: Uuid,
    key: &str,
    generation: LogIndex,
) -> Response {
    let c = ctx.c;
    let (disk, trusted): (u64, bool) = c.query_row(
        "SELECT p.disk_bytes,i.control_plane FROM machine_promotion p JOIN machine_identity i USING(machine)
         WHERE p.machine=?1 AND p.generation=?2 AND p.install_id=?3 AND p.recipient_key=?4 AND i.recipient_key=?4
         AND ((i.control_plane AND p.claimed_generation IS NOT NULL)
           OR (NOT i.control_plane AND p.expires_at>?5 AND p.membership_idx=?6))",
        params![id.to_string(), db::i(generation), install.to_string(), key, ctx.at, ctx.membership_idx.map(db::i)],
        |r| Ok((db::u(r.get(0)?), r.get(1)?)),
    ).optional()?.ok_or_else(denied)?;
    let m = eligible(c, id, disk)?;
    if m.install_id != install || ctx.idx <= generation {
        return Err(denied());
    }
    c.execute(
        "UPDATE machine_promotion SET claimed_generation=generation,generation=?2 WHERE machine=?1",
        params![id.to_string(), db::i(ctx.idx)],
    )?;
    if !trusted {
        c.execute(
            "UPDATE machine_identity SET control_plane=1 WHERE machine=?1",
            [id.to_string()],
        )?;
        c.execute(
            "UPDATE machine SET changed_at=?2 WHERE id=?1",
            params![id.to_string(), db::i(ctx.idx)],
        )?;
        machines::wake_authorization(ctx)?;
        zones::require_probe(ctx, &m)?;
        super::idle_episodes::end(ctx, id)?;
    }
    Ok(Outcome::Done)
}

pub(super) fn confirm(ctx: &Ctx<'_>, id: MachineId, key: &str, generation: LogIndex) -> Response {
    if ctx.c.execute(
        "DELETE FROM machine_promotion WHERE machine=?1 AND recipient_key=?2 AND generation=?3
         AND claimed_generation IS NOT NULL AND EXISTS
         (SELECT 1 FROM machine_identity WHERE machine=?1 AND recipient_key=?2 AND control_plane)",
        params![id.to_string(), key, db::i(generation)],
    )? == 0
    {
        return Err(denied());
    }
    Ok(Outcome::Done)
}
