//! Owner: A. Machines and tokens: `RegisterMachine`, `SetMachineState`, `RemoveMachine`,
//! `PutToken`, `RevokeToken`. Spec `archive/design-review-2026-12-07:specs/membership` (M02–M08), rules "Join",
//! "Machine state", "Unreachable".

use super::apply::{Ctx, violates};
use super::db;
use crate::error::{Error, Result};
use crate::types::*;
use rusqlite::{Connection, OptionalExtension, params};
use std::collections::BTreeSet;

pub(super) const AUTHORIZATION_EPOCH: &str = "authorization_epoch";

fn wake_authorization(ctx: &Ctx<'_>) -> Result<()> {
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

/// Rule "Join". The first machine ever registered is the `nca init` machine: it needs no
/// token (none exists yet) and is joined at once.
pub(crate) fn register(
    ctx: &Ctx<'_>,
    install_id: uuid::Uuid,
    token: &TokenId,
    info: &MachineInfo,
    recipient_key: Option<&str>,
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
        if db::get_token(ctx.c, token)?.is_none() {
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
    let mut control_plane = first;
    let mut token_used = None;
    if !first {
        // NoJoinWithoutValidToken.
        let t = db::get_token(ctx.c, token)?
            .ok_or_else(|| Error::unauthenticated("unknown or revoked join token"))?;
        if !crate::auth::Role::parse(&t.role).is_join() {
            return Err(Error::unauthenticated("not a join token"));
        }
        control_plane = t.role == "join-control-plane";
        if t.expires_at.map(|e| e <= ctx.at).unwrap_or(false) {
            return Err(Error::unauthenticated("the join token expired"));
        }
        // TokenUsesBounded: charged once per install_id, here, when the record commits.
        match t.uses_left {
            Some(0) => return Err(Error::unauthenticated("the join token has no uses left")),
            Some(n) => {
                ctx.c.execute(
                    "UPDATE token SET uses_left = ?2 WHERE id = ?1",
                    params![token.0, i64::from(n - 1)],
                )?;
            }
            None => {}
        }
        token_used = Some(token.clone());
    }

    let block = free_block(ctx.c, &settings)?;
    let seq = db::meta_get(ctx.c, "machine_seq")? + 1;
    db::meta_set(ctx.c, "machine_seq", seq)?;
    let id = MachineId(db::u(seq));
    let mut info = info.clone();
    if info.ingress {
        info.labels.insert("ingress".into(), "true".into());
    }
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
    if let Some(key) = recipient_key {
        if hex::decode(key).is_ok_and(|bytes| bytes.len() == 32) {
            let taken: bool = ctx.c.query_row(
                "SELECT EXISTS(SELECT 1 FROM machine_identity WHERE recipient_key = ?1
                               UNION ALL SELECT 1 FROM retired_recipient_key WHERE recipient_key = ?1)",
                [key],
                |r| r.get(0),
            )?;
            if taken {
                return Err(Error::conflict(
                    "this recipient key is already registered or retired",
                ));
            }
        } else {
            return Err(Error::invalid("invalid machine recipient key"));
        }
        ctx.c.execute(
            "INSERT INTO machine_identity (machine, recipient_key, control_plane) VALUES (?1, ?2, ?3)",
            params![id.to_string(), key, control_plane],
        )?;
    }
    if first {
        let data = serde_json::json!({ "machine": id.to_string(), "hostname": info.hostname });
        ctx.event(event_type::MACHINE_JOINED, data.clone())?;
        if super::cells::active(ctx.c)? {
            ctx.event(event_type::MACHINE_READY, data)?;
        }
    }
    // Rule "Capacity requests": the join that spends a request's token fulfils it.
    if let Some(t) = token_used {
        super::capacity::fulfil_by_token(ctx, &t, id)?;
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
    let lifecycle = super::cells::active(ctx.c)?;
    let data = serde_json::json!({ "machine": id.to_string(), "hostname": m.info.hostname });
    if let Some(s) = state {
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
        if r != m.reachable && (!lifecycle || (!r && before.joined)) {
            ctx.event(
                if r {
                    event_type::MACHINE_READY
                } else {
                    event_type::MACHINE_LOST
                },
                data.clone(),
            )?;
        }
        m.reachable = r;
    }
    if let Some(j) = joined {
        if !j && m.joined {
            return Err(Error::invalid("a joined machine cannot be un-joined"));
        }
        if j && !m.joined {
            ctx.event(event_type::MACHINE_JOINED, data.clone())?;
            if lifecycle {
                ctx.event(event_type::MACHINE_READY, data.clone())?;
            }
        }
        m.joined = m.joined || j;
    }
    if let Some(l) = labels {
        let mut l = l.clone();
        if m.info.ingress {
            l.insert("ingress".into(), "true".into());
        }
        m.info.labels = l;
    }
    if m == before {
        return Ok(Outcome::Ignored);
    }
    db::update_machine(ctx.c, &m, ctx.idx)?;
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
    if before.reachable != m.reachable && super::route_receipts::active(ctx.c)? {
        super::route_receipts::machine_targets_changed(ctx, &db::allocs_of_machine(ctx.c, m.id)?)?;
    }
    Ok(Outcome::Done)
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
        db::delete_alloc(ctx.c, &a.instance, a.generation)?;
        ctx.event(
            event_type::POD_STOPPED,
            serde_json::json!({
                "instance": a.instance.to_string(), "machine": id.to_string(), "generation": a.generation
            }),
        )?;
    }
    // Job attempts placed there are lost with it.
    ctx.c.execute(
        "UPDATE job_run SET state = 'unknown' WHERE state IN ('pending', 'running')
         AND (id, attempt) IN (SELECT id, attempt FROM job_attempt WHERE machine = ?1)",
        [id.to_string()],
    )?;
    ctx.c.execute(
        "INSERT OR REPLACE INTO removed_machine (id, install_id) VALUES (?1, ?2)",
        params![id.to_string(), m.install_id.to_string()],
    )?;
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
    ctx.c.execute(
        "DELETE FROM machine_vacate WHERE machine = ?1",
        [id.to_string()],
    )?;
    ctx.c.execute(
        "DELETE FROM machine_suspicion WHERE machine = ?1",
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
    // G14: the volume data that lived on this machine is gone with it; its instances may be
    // placed anywhere again (with empty volumes).
    ctx.c.execute(
        "DELETE FROM volume_home WHERE machine = ?1",
        [id.to_string()],
    )?;
    ctx.event(
        event_type::MACHINE_LEFT,
        serde_json::json!({ "machine": id.to_string(), "hostname": m.info.hostname, "force": force }),
    )?;
    super::cell_events::reachability(ctx, &m, None)?;
    super::route_receipts::machine_targets_changed(ctx, &allocs)?;
    if let Some(cell) = m.info.cell.as_deref() {
        super::cells::complete(ctx, cell)?;
    }
    Ok(Outcome::Done)
}

pub(crate) fn put_token(
    ctx: &Ctx<'_>,
    id: &TokenId,
    hash: &[u8],
    role: &str,
    expires_at: Option<Millis>,
    uses_left: Option<u32>,
    scoped_role: Option<&ScopedRoleBinding>,
) -> Response {
    if id.0.is_empty() || id.0.len() > 64 || hash.is_empty() {
        return Err(Error::invalid("bad token"));
    }
    let builtin = matches!(role, "admin" | "read" | "join" | "join-control-plane");
    let role_row = if builtin {
        None
    } else {
        Some(
            db::get_resource(ctx.c, Kind::Role, "", role)?
                .ok_or_else(|| Error::invalid(format!("unknown role {role:?}")))?,
        )
    };
    if db::get_token(ctx.c, id)?.is_some() {
        return Err(Error::conflict(format!("token {id} exists")));
    }
    if let Some(binding) = scoped_role {
        let current =
            role_row.ok_or_else(|| Error::invalid("scoped binding requires a custom role"))?;
        if ctx.membership_idx != Some(binding.membership_idx)
            || current.version != binding.role_version
        {
            return Err(Error::conflict(
                "Raft membership or role changed before token binding",
            ));
        }
        let spec: crate::types::Role = db::typed(&current)?;
        crate::auth::roles::Grants::parse(&spec.permissions)?;
        let epoch = db::track_role_version(ctx.c, role, Some(current.version), current.version)?;
        db::meta_set(ctx.c, &db::role_token_key(id), epoch)?;
        db::meta_set(ctx.c, db::SCOPED_ROLE_PROTOCOL, 1)?;
    }
    ctx.c.execute(
        "INSERT INTO token (id, hash, role, expires_at, uses_left) VALUES (?1, ?2, ?3, ?4, ?5)",
        params![id.0, hash, role, expires_at, uses_left.map(i64::from)],
    )?;
    Ok(Outcome::Done)
}

pub(crate) fn revoke_token(ctx: &Ctx<'_>, id: &TokenId) -> Response {
    let n = ctx.c.execute("DELETE FROM token WHERE id = ?1", [&id.0])?;
    if n == 0 {
        return Err(Error::not_found(format!("token {id}")));
    }
    if db::scoped_roles_active(ctx.c)? {
        ctx.c.execute(
            "DELETE FROM state_meta WHERE key = ?1",
            [db::role_token_key(id)],
        )?;
    }
    Ok(Outcome::Done)
}
