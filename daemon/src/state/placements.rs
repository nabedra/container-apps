//! Launch decisions and invitation binding live in the same log as membership.
//! The provisioner supplies the approved layout and budget, never a trusted role.
//! An instance ID is a constraint on an owner-delivered bearer, not a credential.
use super::{apply::Ctx, db, decl_machine_scale, machines, shortage, tokens, zones};
use crate::contract::wire::Scope;
use crate::types::*;
use crate::{Error, Result};
use rusqlite::{Connection, OptionalExtension, params};
use serde_json::json;
use std::collections::BTreeSet;
use uuid::Uuid;

const CONTROLLER: &str = "controller";
const INGRESS: &str = "ingress";

fn unavailable() -> Error {
    Error::conflict("the placement is expired, used or not assigned to this caller")
}

fn validate(plan: &PlacementRequest) -> Result<Millis> {
    let count = plan.zones.len();
    let valid = match plan.layout {
        InstallationLayout::Small => count == 1 && plan.predecessor.is_none(),
        InstallationLayout::Resilient => count == 3,
        InstallationLayout::External => count > 0,
    };
    if !valid
        || plan.zones.iter().collect::<BTreeSet<_>>().len() != count
        || plan.zones.iter().any(|z| {
            z.is_empty()
                || z.len() > 255
                || !z
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.'))
        })
    {
        return Err(Error::invalid_at(
            "zones",
            "provide distinct approved zones for the requested layout",
        ));
    }
    let ttl = plan.expires_in.unwrap_or(3_600_000);
    if !(1..=tokens::REPLAY_WINDOW_MS).contains(&ttl) {
        return Err(Error::invalid_at(
            "expires_in",
            "use a positive lifetime of at most 24 hours",
        ));
    }
    Ok(ttl)
}

type Slot = (&'static str, String);

/// Existing eligible hosts take precedence. An outage alone never orders a
/// replacement. That requires an explicit predecessor, fenced below.
fn gaps(c: &Connection, plan: &PlacementRequest, at: Millis) -> Result<Vec<Slot>> {
    let mut hosts = db::all_machines(c)?;
    hosts.retain(|m| m.state != OperationalState::Leaving);
    let controllers = machines::controllers(c)?;
    let trusted = |m: &MachineRecord| controllers.contains(&m.id);
    let ingress = |m: &MachineRecord| !trusted(m) && m.info.ingress;
    if let Some(id) = plan.predecessor {
        let old = hosts
            .iter()
            .find(|m| m.id == id && m.joined)
            .ok_or_else(|| Error::conflict("replacement requires an enrolled predecessor"))?;
        let zone = old
            .info
            .facts
            .zone
            .as_ref()
            .filter(|z| plan.zones.contains(z))
            .ok_or_else(|| Error::conflict("predecessor is outside the approved zones"))?;
        let profile = if trusted(old) {
            CONTROLLER
        } else if plan.layout == InstallationLayout::Resilient && ingress(old) {
            INGRESS
        } else {
            return Err(Error::conflict(
                "this host is not part of the requested layout",
            ));
        };
        return Ok(vec![(profile, zone.clone())]);
    }

    match plan.layout {
        InstallationLayout::Small => Ok(vec![]),
        InstallationLayout::Resilient => {
            if !hosts.iter().any(|m| {
                trusted(m)
                    && m.joined
                    && m.info
                        .facts
                        .zone
                        .as_ref()
                        .is_some_and(|z| plan.zones.contains(z))
            }) {
                return Err(Error::conflict(
                    "setup must complete in an approved zone before planning",
                ));
            }
            let mut missing = Vec::new();
            for profile in [CONTROLLER, INGRESS] {
                for zone in &plan.zones {
                    if !hosts.iter().any(|m| {
                        m.info.facts.zone.as_ref() == Some(zone)
                            && if profile == CONTROLLER {
                                trusted(m)
                            } else {
                                ingress(m)
                            }
                    }) {
                        missing.push((profile, zone.clone()));
                    }
                }
            }
            Ok(missing)
        }
        InstallationLayout::External => {
            let target = crate::cluster::voters::target(&hosts);
            if target == 1 {
                return Ok(vec![]);
            }
            let mut needed = target.saturating_sub(hosts.iter().filter(|m| trusted(m)).count());
            let mut occupied: BTreeSet<_> = hosts
                .iter()
                .filter(|m| trusted(m))
                .filter_map(|m| m.info.facts.zone.as_ref())
                .collect();
            if needed > 0 {
                let mut spare = match decl_machine_scale::bounds(c)? {
                    Some(b) => shortage::committed_counts(c, at)?
                        .staying
                        .saturating_sub(b.min),
                    None => u64::MAX,
                };
                let mut st = c.prepare_cached("SELECT machine FROM machine_automatic")?;
                let automatic = st
                    .query_map([], |r| r.get::<_, String>(0))?
                    .collect::<rusqlite::Result<BTreeSet<_>>>()?;
                let reserve = machines::handler_reserve(c)?;
                let policy = zones::Policy::read(c, &hosts, &controllers)?;
                for m in &hosts {
                    if needed == 0 || spare == 0 {
                        break;
                    }
                    if !m.eligible() || trusted(m) || !automatic.contains(&m.id.to_string()) {
                        continue;
                    }
                    if policy.enabled()
                        && (crate::proxy::is_ingress(m)
                            || !zones::aws_zone(m).is_some_and(|z| policy.configured.contains(z))
                            || !db::allocs_of_machine(c, m.id)?.is_empty()
                            || !db::volume_homes_on(c, m.id)?.is_empty()
                            || !super::volumes::slots_attached_to(c, m.id)?.is_empty())
                    {
                        continue;
                    }
                    let used = machines::allocated_on(c, m.id, machines::Volumes::Declared)?;
                    let (cpu, memory, disk) = machines::resources(&m.info, true, &reserve, used).available();
                    if cpu <= 0 || memory <= 0 || disk <= 0 {
                        continue;
                    }
                    if let Some(zone) = &m.info.facts.zone {
                        occupied.insert(zone);
                    }
                    spare -= 1;
                    needed -= 1;
                }
            }
            let mut zones = plan.zones.clone();
            zones.sort_by_key(|zone| occupied.contains(zone));
            Ok(zones
                .into_iter()
                .cycle()
                .take(needed)
                .map(|zone| (CONTROLLER, zone))
                .collect())
        }
    }
}

fn pending(c: &Connection, at: Millis) -> Result<Vec<(TokenId, LaunchPlacement)>> {
    let mut st = c.prepare_cached(
        "SELECT owner,reservation,zone,profile,predecessor,expires_at
         FROM machine_placement WHERE machine IS NULL AND expires_at>?1 ORDER BY reservation",
    )?;
    let mut rows = st.query([at])?;
    let mut pending = Vec::new();
    while let Some(row) = rows.next()? {
        pending.push((
            TokenId(row.get(0)?),
            LaunchPlacement {
                reservation: row.get::<_, String>(1)?.parse().map_err(Error::internal)?,
                zone: row.get(2)?,
                profile: row.get(3)?,
                predecessor: row
                    .get::<_, Option<String>>(4)?
                    .map(|s| s.parse())
                    .transpose()?,
                expires_at: row.get(5)?,
            },
        ));
    }
    Ok(pending)
}

pub(crate) fn verify_pending(
    c: &Connection,
    by: &TokenId,
    placements: &[LaunchPlacement],
    at: Millis,
) -> Result<()> {
    let active = pending(c, at)?;
    if placements
        .iter()
        .any(|p| !active.iter().any(|(owner, row)| owner == by && row == p))
    {
        return Err(unavailable());
    }
    Ok(())
}

pub(super) fn plan(
    ctx: &Ctx<'_>,
    by: &TokenId,
    request: &PlacementRequest,
    nonce: Uuid,
) -> Response {
    tokens::check_auto_owner(ctx, Some(by))?;
    let ttl = validate(request)?;
    let c = ctx.c;
    // A replacement remains fenced after registration until the old identity
    // leaves. An abandoned plan never extends its lifetime by retrying.
    c.execute(
        "DELETE FROM machine_placement WHERE (machine IS NULL AND expires_at<=?1)
         OR (machine IS NOT NULL AND NOT EXISTS (SELECT 1 FROM machine m
             WHERE m.id=machine_placement.machine AND NOT m.joined)
             AND (predecessor IS NULL OR NOT EXISTS (SELECT 1 FROM machine WHERE id=predecessor)))",
        [ctx.at],
    )?;
    let mut placements = Vec::new();
    if request.budget == 0 || request.layout == InstallationLayout::Small {
        return Ok(Outcome::Placements { placements });
    }
    if let Some(old) = request.predecessor
        && c.query_row(
            "SELECT EXISTS(SELECT 1 FROM machine_placement
            WHERE predecessor IS NOT NULL AND (predecessor<>?1 OR machine IS NOT NULL))",
            [old.to_string()],
            |r| r.get::<_, bool>(0),
        )?
    {
        return Err(Error::conflict("finish the current replacement first"));
    }
    let slots = gaps(c, request, ctx.at)?;
    let mut active = pending(c, ctx.at)?;
    let mut remaining = request.budget.saturating_sub(active.len() as u64);
    let outstanding = active
        .iter()
        .filter(|(_, p)| p.profile == CONTROLLER && p.predecessor.is_none())
        .count();
    let mut controller_room = slots
        .iter()
        .filter(|(profile, _)| *profile == CONTROLLER)
        .count();
    if request.predecessor.is_none() {
        controller_room = controller_room.saturating_sub(outstanding);
    }
    for (profile, zone) in slots {
        if placements.len() as u64 >= request.budget {
            break;
        }
        if let Some(index) = active.iter().position(|(_, p)| {
            p.zone == zone && p.profile == profile && p.predecessor == request.predecessor
        }) {
            let (owner, p) = active.remove(index);
            if &owner == by {
                placements.push(p);
            }
            continue;
        }
        if remaining == 0 || (profile == CONTROLLER && controller_room == 0) {
            continue;
        }
        if profile == INGRESS {
            zones::check_room(ctx, 1, true)?;
        } else {
            controller_room -= 1;
        }
        let p = LaunchPlacement {
            // Entropy comes from the proposer. Apply is deterministic across replicas.
            reservation: Uuid::from_u128(nonce.as_u128().wrapping_add(placements.len() as u128)),
            zone,
            profile: profile.to_owned(),
            predecessor: request.predecessor,
            expires_at: ctx.at.saturating_add(ttl),
        };
        c.execute(
            "INSERT INTO machine_placement(reservation,owner,zone,profile,predecessor,expires_at)
             VALUES (?1,?2,?3,?4,?5,?6)",
            params![
                p.reservation.to_string(),
                by.0,
                p.zone,
                p.profile,
                p.predecessor.map(|id| id.to_string()),
                p.expires_at
            ],
        )?;
        placements.push(p);
        remaining -= 1;
    }
    Ok(Outcome::Placements { placements })
}

/// Validate before minting the sealed response and again at the log position
/// that commits the binding. A different owner cannot collect the invitation.
pub(crate) fn binding(
    c: &Connection,
    by: &TokenId,
    claim: &PlacementClaim,
    now: Millis,
) -> Result<(Scope, Millis, Option<TokenId>)> {
    if claim.instance_id.is_empty()
        || claim.instance_id.len() > 255
        || !claim
            .instance_id
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.'))
    {
        return Err(Error::invalid_at(
            "instance_id",
            "expected a provider instance ID",
        ));
    }
    let (profile, expires_at, previous) = c.query_row(
        "SELECT profile, expires_at, token FROM machine_placement
         WHERE reservation=?1 AND owner=?2 AND expires_at>?3 AND machine IS NULL
         AND (instance IS NULL OR instance=?4)
         AND (predecessor IS NULL OR EXISTS (SELECT 1 FROM machine WHERE id=predecessor AND state!='leaving'))
         AND NOT EXISTS (SELECT 1 FROM machine WHERE json_extract(info,'$.facts.instance_id')=?4)
         AND NOT EXISTS (SELECT 1 FROM machine_placement WHERE instance=?4 AND reservation<>?1)",
        params![claim.reservation.to_string(), by.0, now, claim.instance_id],
        |r| Ok((r.get::<_, String>(0)?, r.get(1)?, r.get::<_, Option<String>>(2)?.map(TokenId)))
    ).optional()?.ok_or_else(unavailable)?;
    if let Some(id) = &previous {
        let t = tokens::get_record(c, id)?.ok_or_else(unavailable)?;
        if t.uses_left != Some(1)
            || t.expired(now)
            || (t.state == TokenState::Inactive && t.pending_until.is_none_or(|at| at <= now))
        {
            return Err(unavailable());
        }
    }
    let scope = if profile == CONTROLLER {
        Scope::JoinAsController
    } else {
        Scope::JoinAsWorker
    };
    Ok((scope, expires_at, previous))
}

pub(super) fn claim(
    ctx: &Ctx<'_>,
    claim: &PlacementClaim,
    id: &TokenId,
    hash: &[u8],
    grant: &TokenGrant,
) -> Response {
    let by = grant.created_by.as_ref().ok_or_else(unavailable)?;
    tokens::check_auto_owner(ctx, Some(by))?;
    let (scope, expires_at, previous) = binding(ctx.c, by, claim, ctx.at)?;
    if grant.scope != scope || grant.state != TokenState::Inactive || !grant.labels.is_empty() {
        return Err(unavailable());
    }
    if let Some(token) = previous {
        return Ok(Outcome::Replayed {
            response: json!({"id": token}),
        });
    }
    tokens::put_token(ctx, id, hash, Some(expires_at), Some(1), grant)?;
    ctx.c.execute(
        "UPDATE machine_placement SET instance=?1, token=?2 WHERE reservation=?3",
        params![claim.instance_id, id.0, claim.reservation.to_string()],
    )?;
    Ok(Outcome::Done)
}

pub(super) fn bound(c: &Connection, token: &TokenId) -> Result<bool> {
    Ok(c.query_row(
        "SELECT EXISTS(SELECT 1 FROM machine_placement WHERE token=?1)",
        [&token.0],
        |r| r.get(0),
    )?)
}

/// A private invitation, the intended instance, its zone, and its launch profile
/// must all match before registration can spend a use or obtain controller keys.
pub(super) fn register(
    ctx: &Ctx<'_>,
    token: &TokenId,
    info: &MachineInfo,
    id: MachineId,
    trusted: bool,
) -> Result<()> {
    if !bound(ctx.c, token)? {
        return Ok(());
    }
    tokens::require_automatic(ctx.c)?;
    if !crate::update::release::compare(&info.daemon_version, "1.2.10").is_some_and(|o| o.is_ge()) {
        return Err(Error::conflict("placement requires nca 1.2.10 or later"));
    }
    let changed = ctx.c.execute(
        "UPDATE machine_placement SET machine=?1
         WHERE token=?2 AND expires_at>?3 AND machine IS NULL AND instance=?4 AND zone=?5
         AND ((profile='controller' AND ?6) OR (profile='ingress' AND NOT ?6 AND ?7))
         AND (predecessor IS NULL OR EXISTS (SELECT 1 FROM machine WHERE id=predecessor AND state!='leaving'))
         AND NOT EXISTS (SELECT 1 FROM machine WHERE json_extract(info,'$.facts.instance_id')=?4)",
        params![id.to_string(), token.0, ctx.at, info.facts.instance_id, info.facts.zone, trusted, info.ingress],
    )?;
    if changed != 1 {
        return Err(Error::forbidden(
            "the machine does not match the reserved placement",
        ));
    }
    Ok(())
}

/// Registration retries can bypass apply. Recheck the committed binding before
/// returning the original identity, including on the retry path.
pub(crate) fn verify_join(
    c: &Connection,
    token: &TokenId,
    info: &MachineInfo,
    id: MachineId,
    now: Millis,
) -> Result<()> {
    let mismatch = c.query_row(
        "SELECT EXISTS(SELECT 1 FROM machine_placement WHERE token=?1
         AND (machine IS NOT ?2 OR instance IS NOT ?3 OR zone IS NOT ?4 OR expires_at<=?5))",
        params![
            token.0,
            id.to_string(),
            info.facts.instance_id,
            info.facts.zone,
            now
        ],
        |r| r.get::<_, bool>(0),
    )?;
    if mismatch {
        return Err(unavailable());
    }
    Ok(())
}
