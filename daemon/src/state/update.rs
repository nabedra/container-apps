//! (1.2.4) The update of the cluster's `nca` in the replicated state (v3.md "Updates"): the
//! `updates` declaration, the last check, the target and where each machine is.
//!
//! - `update_target`: the release the cluster moves to, at most one. It stays until every joined
//!   machine runs it.
//! - `update_machine`: the worker waiting for replacements (`preparing`), machines that move
//!   now (`updating`) or failed (`failed`). Any other machine is `waiting` or `updated`, by
//!   its version (`MachineInfo.daemon_version`).
//! - `update_check`: the last check and the start of the check schedule.
//!
//! The leader decides (`update::cluster`), `apply` re-checks: a grant or a report that raced a
//! change of leader changes nothing.

use super::apply::Ctx;
use super::decl::{change, decl_row, write_decl_row};
use super::deploy::{append_revision, bump_cluster_revision, cluster_revision, record_deployment};
use super::{StateReader, db};
use crate::contract::{normalize, wire};
use crate::error::{Error, Result};
use crate::types::*;
use crate::update::machine::GUARD_TIMEOUT;
use crate::update::{Go, SignedRelease, ViewUpdate};
use rusqlite::{Connection, OptionalExtension, params};
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};
use std::time::Duration;

const KIND: &str = "updates";
/// The only id of the declaration.
pub const ID: &str = "updates";

const UPDATING: &str = "updating";
const STOPPED: &str = "stopped";

/// The target of the update that is running or stopped.
#[derive(Clone, Debug)]
pub struct Target {
    pub version: String,
    /// The versions the machines ran when it started.
    pub from: Vec<String>,
    pub release: SignedRelease,
    /// No further machine moves.
    pub stopped: bool,
    pub reason: Option<String>,
    /// The leader when it started.
    pub leader: Option<MachineId>,
}

/// A machine that moves now.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Moving {
    pub machine: MachineId,
    pub attempt: u64,
    pub since: Millis,
}

/// What the leader reads at every tick.
#[derive(Clone, Debug)]
pub struct Plan {
    pub automatic: bool,
    /// The start of the check schedule: the last scheduled check, or the last deployment of the
    /// `updates` declaration, or the cluster's first leader.
    pub base: Option<Millis>,
    pub target: Option<Target>,
    /// With a zone policy, only one worker can prepare or move at a time.
    pub serial_workers: bool,
    /// The zone policy reserves this worker before granting its restart.
    pub preparing: Option<MachineId>,
    pub moving: Vec<Moving>,
}

fn target(c: &Connection) -> Result<Option<Target>> {
    let row = c
        .prepare_cached(
            "SELECT version, versions, source, manifest, signature, state, reason, leader
             FROM update_target WHERE id = 1",
        )?
        .query_row([], |r| {
            Ok((
                r.get::<_, String>(0)?,
                r.get::<_, String>(1)?,
                SignedRelease {
                    source: r.get(2)?,
                    manifest: r.get(3)?,
                    signature: r.get(4)?,
                },
                r.get::<_, String>(5)?,
                r.get::<_, Option<String>>(6)?,
                r.get::<_, Option<String>>(7)?,
            ))
        })
        .optional()?;
    row.map(|(version, from, release, state, reason, leader)| {
        Ok(Target {
            version,
            from: serde_json::from_str(&from)?,
            release,
            stopped: state == STOPPED,
            reason,
            leader: leader.and_then(|l| l.parse().ok()),
        })
    })
    .transpose()
}

fn preparing(c: &Connection) -> Result<Option<MachineId>> {
    let machine: Option<String> = c
        .prepare_cached(
            "SELECT machine FROM update_machine WHERE state = 'preparing' ORDER BY machine LIMIT 1",
        )?
        .query_row([], |r| r.get(0))
        .optional()?;
    machine.map(|id| id.parse()).transpose()
}

fn moving(c: &Connection) -> Result<Vec<Moving>> {
    let mut st = c.prepare_cached(
        "SELECT machine, attempt, since FROM update_machine WHERE state = 'updating'
         ORDER BY machine",
    )?;
    let rows = st.query_map([], |r| {
        Ok((
            r.get::<_, String>(0)?,
            r.get::<_, i64>(1)?,
            r.get::<_, i64>(2)?,
        ))
    })?;
    let mut out = Vec::new();
    for row in rows {
        let (machine, attempt, since) = row?;
        out.push(Moving {
            machine: machine.parse()?,
            attempt: db::u(attempt),
            since,
        });
    }
    Ok(out)
}

/// Every state reader (including controllers still booting), worker and accepted
/// update peer understands 1.2.10. Use only committed data, even during log replay.
pub(super) fn supports_1_2_10(c: &Connection) -> Result<bool> {
    supports(c, "1.2.10")
}

pub(super) fn supports(c: &Connection, minimum: &str) -> Result<bool> {
    let mut st = c.prepare_cached(
        "SELECT json_extract(m.info, '$.daemon_version')
         FROM machine m JOIN machine_identity i ON i.machine=m.id
         WHERE m.joined OR i.control_plane
         UNION SELECT version FROM update_target
         UNION SELECT value FROM update_target, json_each(update_target.versions)",
    )?;
    for version in st.query_map([], |r| r.get::<_, Option<String>>(0))? {
        if !version?.is_some_and(|v| {
            crate::update::release::compare(&v, minimum).is_some_and(|o| o.is_ge())
        }) {
            return Ok(false);
        }
    }
    Ok(true)
}

/// `state_meta`: an update was open while every reader ran 1.3.2 or later.
const FORMAT: &str = "update_format_1_3_2";
const FIRST: &str = "1.3.2";

/// Whether `apply` may decide in an open update what no daemon before 1.3.2 does. An earlier
/// entry has to say so: from that one on no older machine joins ([`check_reader`]), so none ever
/// reads such a decision.
pub(super) fn known(c: &Connection) -> Result<bool> {
    Ok(db::meta_get(c, FORMAT)? > 0 && supports(c, FIRST)?)
}

/// A machine that joins must decide as those before it did.
pub(super) fn check_reader(c: &Connection, info: &MachineInfo) -> Result<()> {
    if db::meta_get(c, FORMAT)? > 0
        && !crate::update::release::compare(&info.daemon_version, FIRST).is_some_and(|o| o.is_ge())
    {
        return Err(Error::conflict(format!(
            "this cluster requires nca {FIRST} or later: install it on this machine first"
        )));
    }
    Ok(())
}

/// The versions the joined machines run.
fn versions(c: &Connection) -> Result<BTreeSet<String>> {
    let mut st = c.prepare_cached(
        "SELECT DISTINCT json_extract(info, '$.daemon_version') FROM machine WHERE joined = 1",
    )?;
    let rows = st.query_map([], |r| r.get::<_, String>(0))?;
    Ok(rows.collect::<rusqlite::Result<_>>()?)
}

/// `automatic` and `source` in force.
fn config(c: &Connection) -> Result<(bool, String)> {
    let declared: Option<String> = c
        .prepare_cached("SELECT declared FROM decl WHERE kind = ?1 AND id = ?2")?
        .query_row(params![KIND, ID], |r| r.get(0))
        .optional()?;
    let declared: wire::Updates = match declared {
        Some(d) => serde_json::from_str(&d)?,
        None => wire::Updates::default(),
    };
    Ok((
        declared.automatic,
        declared
            .source
            .unwrap_or_else(|| crate::update::DEFAULT_SOURCE.to_string()),
    ))
}

// ───────────────────────────── apply ─────────────────────────────

pub(super) fn apply(ctx: &Ctx<'_>, op: &UpdateOp) -> Response {
    let outcome = decide(ctx, op)?;
    if db::meta_get(ctx.c, FORMAT)? == 0 && target(ctx.c)?.is_some() && supports(ctx.c, FIRST)? {
        db::meta_set(ctx.c, FORMAT, 1)?;
    }
    Ok(outcome)
}

fn decide(ctx: &Ctx<'_>, op: &UpdateOp) -> Response {
    match op {
        UpdateOp::Schedule => {
            ctx.c.execute(
                "INSERT OR IGNORE INTO update_check (id, base) VALUES (1, ?1)",
                [ctx.at],
            )?;
        }
        UpdateOp::Checked { by_hand, found } => checked(ctx, *by_hand, found)?,
        UpdateOp::Go {
            machine,
            version,
            limit,
        } => return go(ctx, *machine, version, *limit),
        UpdateOp::Runs { machine, version } => runs(ctx, *machine, version)?,
        UpdateOp::Failed {
            machine,
            attempt,
            reason,
        } => failed(ctx, *machine, *attempt, reason)?,
        UpdateOp::Settle => settle(ctx)?,
    }
    Ok(Outcome::Done)
}

/// Records a check and starts the update it found.
fn checked(ctx: &Ctx<'_>, by_hand: bool, found: &UpdateFound) -> Result<()> {
    let current = target(ctx.c)?;
    let running = versions(ctx.c)?;
    // The machines may have changed since the release was judged.
    let found = match found {
        UpdateFound::Offer { version, .. } if running.iter().all(|v| v == version) => {
            &UpdateFound::UpToDate {
                version: version.clone(),
            }
        }
        UpdateFound::Offer {
            version,
            updates_from,
            ..
        } if running
            .iter()
            .any(|v| v != version && !updates_from.contains(v)) =>
        {
            &UpdateFound::Refused {
                version: Some(version.clone()),
                message: format!(
                    "release {version} can't take over from every version the machines run"
                ),
            }
        }
        f => f,
    };
    // Machines on their way finish first: a started move is never re-aimed.
    let busy = current
        .as_ref()
        .filter(|t| !t.stopped || !moving(ctx.c).is_ok_and(|m| m.is_empty()));
    let (result, version, message) = match found {
        UpdateFound::Offer { version, .. } => match busy {
            Some(t) if t.version != *version => (
                "refused",
                Some(version.clone()),
                format!(
                    "nca {version} is offered while the cluster is being updated to nca {}; the \
                     next check looks at it again",
                    t.version
                ),
            ),
            _ => (
                "update",
                Some(version.clone()),
                format!("nca {version} is a newer release; the cluster moves to it"),
            ),
        },
        UpdateFound::UpToDate { version } => (
            "up_to_date",
            Some(version.clone()),
            format!(
                "the cluster is up to date: every machine runs nca {version}, the version the \
                 source offers"
            ),
        ),
        UpdateFound::Refused { version, message } => ("refused", version.clone(), message.clone()),
        UpdateFound::Unreachable { message } => ("unreachable", None, message.clone()),
    };
    ctx.c.execute(
        "INSERT INTO update_check (id, base, at, result, version, message) VALUES (1, ?1, ?1, ?2, ?3, ?4)
         ON CONFLICT(id) DO UPDATE SET at = excluded.at, result = excluded.result,
             version = excluded.version, message = excluded.message,
             base = CASE WHEN ?5 THEN base ELSE excluded.base END",
        params![ctx.at, result, version, message, by_hand],
    )?;

    if let (
        "update",
        UpdateFound::Offer {
            version,
            release,
            leader,
            ..
        },
    ) = (result, found)
    {
        let announced: Option<String> =
            ctx.c
                .query_row("SELECT announced FROM update_check WHERE id = 1", [], |r| {
                    r.get(0)
                })?;
        if announced.as_ref() != Some(version) {
            ctx.c.execute(
                "UPDATE update_check SET announced = ?1 WHERE id = 1",
                [version],
            )?;
            ctx.event(
                event_type::UPDATE_AVAILABLE,
                json!({"version": version, "source": release.source}),
            )?;
        }
        if current.as_ref().is_none_or(|t| t.stopped) {
            let from: Vec<&String> = running.iter().filter(|v| *v != version).collect();
            // The versions in the cluster now: those a machine runs, and the target.
            ctx.c.execute(
                "INSERT OR REPLACE INTO update_target
                     (id, version, versions, source, manifest, signature, state, reason, leader)
                 VALUES (1, ?1, ?2, ?3, ?4, ?5, 'updating', NULL, ?6)",
                params![
                    version,
                    serde_json::to_string(&from)?,
                    release.source,
                    release.manifest,
                    release.signature,
                    leader.map(|l| l.to_string()),
                ],
            )?;
            ctx.c
                .execute("DELETE FROM update_machine WHERE state = 'failed'", [])?;
            ctx.event(
                event_type::UPDATE_STARTED,
                json!({"version": version, "from": from}),
            )?;
        }
        return Ok(());
    }
    if busy.is_some_and(|t| !t.stopped) {
        return Ok(());
    }
    // A stopped update no machine finished, whose release the source no longer offers.
    if let Some(t) = &current
        && result != "unreachable"
        && version.as_ref().is_some_and(|v| *v != t.version)
        && busy.is_none()
        && !running.contains(&t.version)
    {
        clear(ctx)?;
    }
    if by_hand || result == "refused" {
        ctx.event(
            event_type::UPDATE_STOPPED,
            json!({"version": version, "machine_id": null, "reason": message}),
        )?;
    }
    Ok(())
}

/// The leader's grant: `machine` moves now, while at most `limit` machines do.
fn go(ctx: &Ctx<'_>, machine: MachineId, version: &str, limit: u64) -> Response {
    let current = target(ctx.c)?.filter(|t| !t.stopped && t.version == version);
    let m = db::get_machine(ctx.c, machine)?.filter(|m| m.joined);
    let (Some(_), Some(m)) = (current, m) else {
        return Ok(Outcome::Ignored);
    };
    let moving = moving(ctx.c)?;
    let controller = super::machines::is_controller(ctx.c, machine)?;
    let mut alone = controller;
    for other in &moving {
        alone = alone || super::machines::is_controller(ctx.c, other.machine)?;
    }
    let full = if alone {
        !moving.is_empty()
    } else {
        moving.len() as u64 >= limit
    };
    if full || m.info.daemon_version == version || moving.iter().any(|o| o.machine == machine) {
        return Ok(Outcome::Ignored);
    }
    if !controller && !super::zones::configured(ctx.c)?.is_empty() {
        // Do not hand out an upgrade grant until the worker has been evacuated.
        // During preparation it still serves and appears in no new placements.
        // Disks and singleton containers stay running across the daemon handoff.
        let preparing = preparing(ctx.c)?;
        if !moving.is_empty() || preparing.is_some_and(|id| id != machine) || !m.reachable {
            return Ok(Outcome::Ignored);
        }
        for a in db::allocs_of_machine(ctx.c, machine)? {
            let i = &a.instance;
            if !super::rollout::is_run(i)
                && let Some((pod, _)) = db::get_typed::<Pod>(ctx.c, Kind::Pod, &i.app, &i.pod)?
                && pod.replicas > 1
                // A slot that gets its first disk: its pod stays, whatever its own version has.
                && super::disk_slots::of(ctx.c, i)?.is_none()
                && let Some(version) = super::steps::version_of(ctx.c, &a)?
                && !super::alloc::is_stateful(ctx.c, &i.app, &version)?
            {
                if preparing.is_some() {
                    return Ok(Outcome::Ignored);
                }
                ctx.c.execute(
                    "INSERT OR REPLACE INTO update_machine(machine,state,attempt,since,reason)
                     VALUES(?1,'preparing',?2,?3,'waiting for ready replacements in the same zone')",
                    params![machine.to_string(),db::i(ctx.idx),ctx.at])?;
                return Ok(Outcome::Done);
            }
        }
    }
    ctx.c.execute(
        "INSERT OR REPLACE INTO update_machine (machine, state, attempt, since, reason)
         VALUES (?1, 'updating', ?2, ?3, NULL)",
        params![machine.to_string(), db::i(ctx.idx), ctx.at],
    )?;
    Ok(Outcome::Done)
}

/// `machine` is an active member on `version`.
fn runs(ctx: &Ctx<'_>, machine: MachineId, version: &str) -> Result<()> {
    let Some(mut m) = db::get_machine(ctx.c, machine)? else {
        return Ok(());
    };
    if m.info.daemon_version == version {
        return Ok(());
    }
    m.info.daemon_version = version.to_string();
    super::sandboxes::check_reader(ctx.c, &m.info)?;
    check_reader(ctx.c, &m.info)?;
    db::update_machine(ctx.c, &m, ctx.idx)?;
    if target(ctx.c)?.is_some_and(|t| t.version == version) {
        remove_machine(ctx.c, machine)?;
        let mut data = super::machines::machine_data(machine);
        data["version"] = json!(version);
        ctx.event(event_type::UPDATE_MACHINE_UPDATED, data)?;
        settle(ctx)?;
    }
    Ok(())
}

/// The try `attempt` of `machine` failed: the update stops. (1.3.2) Without a try (0) it is a
/// controller that already ran the target and leaves none behind that does.
fn failed(ctx: &Ctx<'_>, machine: MachineId, attempt: u64, reason: &str) -> Result<()> {
    let changed = ctx.c.execute(
        "UPDATE update_machine SET state = 'failed', reason = ?3
         WHERE machine = ?1 AND attempt = ?2 AND state = 'updating'",
        params![machine.to_string(), db::i(attempt), reason],
    )?;
    let Some(t) = target(ctx.c)? else {
        return Ok(());
    };
    if changed != 1 {
        let m = db::get_machine(ctx.c, machine)?;
        if attempt == 0
            && !t.stopped
            && m.is_some_and(|m| m.info.daemon_version == t.version)
            && super::machines::is_controller(ctx.c, machine)?
            && known(ctx.c)?
        {
            stop(ctx, &t, machine, &format!("machine {machine} {reason}"))?;
        }
        return Ok(());
    }
    let mut data = super::machines::machine_data(machine);
    data["version"] = json!(t.version);
    data["reason"] = json!(reason);
    ctx.event(event_type::UPDATE_MACHINE_FAILED, data)?;
    if !t.stopped {
        let why = format!("machine {machine} could not be updated: {reason}");
        stop(ctx, &t, machine, &why)?;
    }
    Ok(())
}

fn stop(ctx: &Ctx<'_>, t: &Target, machine: MachineId, why: &str) -> Result<()> {
    ctx.c
        .execute("DELETE FROM update_machine WHERE state='preparing'", [])?;
    ctx.c.execute(
        "UPDATE update_target SET state = 'stopped', reason = ?1 WHERE id = 1",
        [why],
    )?;
    ctx.event(
        event_type::UPDATE_STOPPED,
        json!({"version": t.version, "machine_id": machine.to_string(), "reason": why}),
    )?;
    Ok(())
}

/// Ends the update once every joined machine runs the target.
fn settle(ctx: &Ctx<'_>) -> Result<()> {
    if let Some(t) = target(ctx.c)?
        && versions(ctx.c)?.iter().all(|v| *v == t.version)
    {
        clear(ctx)?;
        ctx.event(event_type::UPDATE_FINISHED, json!({"version": t.version}))?;
    }
    Ok(())
}

fn clear(ctx: &Ctx<'_>) -> Result<()> {
    ctx.c
        .execute_batch("DELETE FROM update_target; DELETE FROM update_machine;")?;
    Ok(())
}

/// A removed machine no longer takes part.
pub(super) fn remove_machine(c: &Connection, machine: MachineId) -> Result<()> {
    c.execute(
        "DELETE FROM update_machine WHERE machine = ?1",
        [machine.to_string()],
    )?;
    Ok(())
}

/// A restored cluster has none of the machines an update was moving.
pub(crate) fn reset_for_restore(c: &Connection) -> Result<()> {
    c.execute_batch(
        "DELETE FROM update_target; DELETE FROM update_machine; DELETE FROM update_check;",
    )?;
    Ok(())
}

/// `Batch deployment` of kind `updates`: compare-and-commit inside apply.
pub(super) fn deploy(ctx: &Ctx<'_>, id: &str, declared: &Value) -> Response {
    if id != ID {
        return Err(Error::invalid(
            "the id of the updates declaration is \"updates\"",
        ));
    }
    let current = cluster_revision(ctx.c)?;
    let spec: wire::Updates = wire::from_value(declared)?;
    let n = normalize::updates(&spec)?;
    let stored = decl_row(ctx.c, KIND, ID)?;
    if stored.as_ref().is_some_and(|s| s.hash == n.hash) {
        return deployment(ctx, current, wire::DeploymentAction::Unchanged, Vec::new());
    }
    let revision = bump_cluster_revision(ctx)?;
    write_decl_row(ctx.c, KIND, ID, &n.declared, &n.hash, revision)?;
    append_revision(ctx, KIND, ID, revision, &n.declared, &StoredPins::new())?;
    // The schedule starts here: turning the daily update on again never owes an old check.
    ctx.c.execute(
        "INSERT INTO update_check (id, base) VALUES (1, ?1)
         ON CONFLICT(id) DO UPDATE SET base = excluded.base",
        [ctx.at],
    )?;
    let changes = change(
        KIND,
        ID,
        stored.as_ref().map(|s| &s.declared),
        Some(&n.declared),
    );
    let action = if stored.is_none() {
        wire::DeploymentAction::Created
    } else {
        wire::DeploymentAction::Updated
    };
    deployment(ctx, revision, action, changes)
}

fn deployment(
    ctx: &Ctx<'_>,
    revision: u64,
    action: wire::DeploymentAction,
    changes: Vec<wire::Change>,
) -> Response {
    let id = record_deployment(ctx, KIND, ID, revision, &[])?;
    Ok(Outcome::Deployment {
        deployment: serde_json::to_value(wire::Deployment {
            id,
            kind: wire::DeploymentKind::Updates,
            resource_id: ID.to_string(),
            app_id: None,
            revision,
            action,
            changes,
        })
        .map_err(Error::internal)?,
    })
}

// ───────────────────────────── reads ─────────────────────────────

/// What a machine's view says about the update; nothing without a target.
pub(crate) fn view_section(
    state: &StateReader,
    machine: MachineId,
    extra: &mut BTreeMap<String, Value>,
) -> Result<()> {
    let section = state.read(|c| {
        let Some(t) = target(c)? else {
            // Workers have no replicated declarations. Include the effective
            // source only once the upgrade has settled, even if it is the
            // default. An old controller's view has no such key.
            extra.insert(
                crate::update::sandbox::SOURCE_KEY.into(),
                Value::String(config(c)?.1),
            );
            return Ok(None);
        };
        let attempt: Option<i64> = c
            .prepare_cached(
                "SELECT attempt FROM update_machine WHERE machine = ?1 AND state = 'updating'",
            )?
            .query_row([machine.to_string()], |r| r.get(0))
            .optional()?;
        Ok(Some(ViewUpdate {
            versions: t.versions(),
            version: t.version,
            go: attempt.map(|a| Go {
                attempt: db::u(a),
                release: t.release,
            }),
        }))
    })?;
    if let Some(section) = section {
        extra.insert(
            crate::update::VIEW_KEY.into(),
            serde_json::to_value(section)?,
        );
    }
    Ok(())
}

impl Target {
    /// Every version a daemon accepts as a peer while this is the target, itself last.
    pub fn versions(&self) -> Vec<String> {
        let mut all = self.from.clone();
        all.push(self.version.clone());
        all
    }
}

/// How long a controller is away before the status calls it lost: longer than it takes to start
/// again, and for one that moves longer than the guard needs to put the old version back.
const AWAY: Duration = Duration::from_secs(60);
const AWAY_MOVING: Duration = Duration::from_secs(30).saturating_add(GUARD_TIMEOUT);

/// What every sentence about a lost controller has, and nothing else that the status says.
pub(crate) const REMOVE: &str = "remove it with `nca machine remove";

/// The controller that is lost while the update needs it: without its vote no other controller
/// moves (`update::cluster`), and without its version, or its removal, the update does not end.
/// Once the update has stopped: the one that is lost and still votes.
/// `away`: whether a machine was neither reachable nor copying the log for that long.
fn waits(
    c: &Connection,
    t: &Target,
    voters: &[MachineId],
    away: &dyn Fn(&MachineRecord, Duration) -> bool,
) -> Result<Option<String>> {
    let controllers = super::machines::controllers(c)?;
    let moving = moving(c)?;
    let mut machines = db::machines_where(c, "WHERE joined = 1 ORDER BY id", &[])?;
    machines.retain(|m| controllers.contains(&m.id));
    let older = |m: &MachineRecord| m.info.daemon_version != t.version;
    let (lost, up): (Vec<_>, Vec<_>) = machines.iter().partition(|m| {
        let moves = moving.iter().any(|o| o.machine == m.id);
        away(m, if moves { AWAY_MOVING } else { AWAY })
    });
    let held = up.iter().any(|m| older(m));
    let proven = up.iter().any(|m| !older(m));
    let voter = |m: &MachineRecord| voters.contains(&m.id);
    let Some(m) = lost
        .into_iter()
        .filter(|m| match t.stopped {
            true => voter(m),
            false => older(m) || held && (voter(m) || !proven),
        })
        .min_by_key(|m| !voter(m))
    else {
        return Ok(None);
    };
    let (id, first) = match voter(m) {
        true => (m.id, "let another controller join and "),
        false => (m.id, ""),
    };
    let what = match t.stopped {
        true => format!("controller {id} is not reachable"),
        false => format!("the update waits for controller {id}, which is not reachable"),
    };
    Ok(Some(format!(
        "{what}: start it again or, if it won't come back, {first}{REMOVE} {id} --force`"
    )))
}

impl StateReader {
    pub fn update_plan(&self) -> Result<Plan> {
        self.read(|c| {
            let target = target(c)?;
            let serial_workers = target.is_some() && !super::zones::configured(c)?.is_empty();
            Ok(Plan {
                automatic: config(c)?.0,
                base: c
                    .prepare_cached("SELECT base FROM update_check WHERE id = 1")?
                    .query_row([], |r| r.get(0))
                    .optional()?,
                target,
                serial_workers,
                preparing: if serial_workers { preparing(c)? } else { None },
                moving: moving(c)?,
            })
        })
    }

    /// The versions daemons of this cluster accept, or none without a target.
    pub fn update_versions(&self) -> Result<Vec<String>> {
        self.read(|c| Ok(target(c)?.map(|t| t.versions()).unwrap_or_default()))
    }

    /// (1.3.2) The versions a voter can run now, the one the cluster moves to last.
    pub(crate) fn voter_versions(&self) -> Result<Vec<String>> {
        let mut all = vec![crate::VERSION.to_string()];
        all.extend(self.update_versions()?);
        Ok(all)
    }

    /// (1.3.2) The controller that was told to move to the target and has not reported it.
    pub(crate) fn controller_moving(&self) -> Result<Option<MachineId>> {
        self.read(|c| {
            let controllers = super::machines::controllers(c)?;
            let mut moving = moving(c)?.into_iter().map(|m| m.machine);
            Ok(moving.find(|id| controllers.contains(id)))
        })
    }

    /// (1.3.2) The controller that an update waits for, or that is lost and still votes after the
    /// update stopped, and what to do, in one sentence.
    pub(crate) fn update_waits(
        &self,
        voters: &[MachineId],
        away: &dyn Fn(&MachineRecord, Duration) -> bool,
    ) -> Result<Option<String>> {
        self.read(|c| match target(c)? {
            Some(t) => waits(c, &t, voters, away),
            None => Ok(None),
        })
    }

    /// (1.2.5) Whether an update is running: machines still move to its target.
    pub(crate) fn update_running(&self) -> Result<bool> {
        self.read(|c| Ok(target(c)?.is_some_and(|t| !t.stopped)))
    }

    /// (1.2.6) Whether the cluster settled on this daemon's version: no update runs, and every
    /// joined controller and worker has it.
    pub(crate) fn settled(&self) -> Result<bool> {
        self.read(|c| {
            if target(c)?.is_some_and(|t| !t.stopped) {
                return Ok(false);
            }
            Ok(db::machines_where(c, "WHERE joined = 1", &[])?
                .iter()
                .all(|m| m.info.daemon_version == crate::VERSION))
        })
    }

    /// What a release is judged against: the source, the versions and the architectures of the
    /// joined machines.
    pub fn update_inputs(&self) -> Result<(String, BTreeSet<String>, BTreeSet<String>)> {
        self.read(|c| {
            let architectures = db::machines_where(c, "WHERE joined = 1", &[])?
                .iter()
                .map(|m| crate::scheduler::model::machine_architecture(&m.info))
                .collect();
            Ok((config(c)?.1, versions(c)?, architectures))
        })
    }

    /// The joined machines, and which of them are controllers.
    pub fn update_machines(&self) -> Result<(Vec<MachineRecord>, BTreeSet<MachineId>)> {
        self.read(|c| {
            Ok((
                db::machines_where(c, "WHERE joined = 1 ORDER BY id", &[])?,
                super::machines::controllers(c)?,
            ))
        })
    }

    /// `GET /v3/update`. `waits`: what [`StateReader::update_waits`] says on the leader.
    pub fn update_status(
        &self,
        cluster_id: &str,
        now: Millis,
        waits: Option<String>,
    ) -> Result<Value> {
        self.read(|c| {
            let (automatic, source) = config(c)?;
            let target = target(c)?;
            let reason = match &target {
                Some(t) if !t.stopped => waits,
                stopped => stopped.as_ref().and_then(|t| t.reason.clone()),
            };
            let machines = db::machines_where(c, "WHERE joined = 1 ORDER BY id", &[])?;
            let controllers = super::machines::controllers(c)?;
            let mut rows: BTreeMap<String, (String, Option<String>)> = BTreeMap::new();
            {
                let mut st = c.prepare("SELECT machine, state, reason FROM update_machine")?;
                let found = st.query_map([], |r| Ok((r.get(0)?, (r.get(1)?, r.get(2)?))))?;
                for row in found {
                    let (machine, state) = row?;
                    rows.insert(machine, state);
                }
            }
            let (base, last): (Option<Millis>, Value) = c
                .query_row(
                    "SELECT base, at, result, version, message FROM update_check WHERE id = 1",
                    [],
                    |r| {
                        let at: Option<i64> = r.get(1)?;
                        Ok((
                            r.get(0)?,
                            match at {
                                Some(at) => json!({
                                    "at": at,
                                    "result": r.get::<_, Option<String>>(2)?,
                                    "version": r.get::<_, Option<String>>(3)?,
                                    "message": r.get::<_, Option<String>>(4)?,
                                }),
                                None => Value::Null,
                            },
                        ))
                    },
                )
                .optional()?
                .unwrap_or((None, Value::Null));
            let machines: Vec<Value> = machines
                .iter()
                .map(|m| {
                    let id = m.id.to_string();
                    let on_target = target
                        .as_ref()
                        .is_none_or(|t| t.version == m.info.daemon_version);
                    let (state, reason) = match rows.remove(&id) {
                        _ if on_target => ("updated".to_string(), None),
                        Some((s, reason)) if s == "preparing" => ("waiting".to_string(), reason),
                        Some((state, reason)) => (state, reason),
                        None if !m.reachable => (
                            "waiting".to_string(),
                            Some(
                                "the machine is not reachable; it is updated when it is back"
                                    .into(),
                            ),
                        ),
                        None => ("waiting".to_string(), None),
                    };
                    json!({
                        "machine_id": id,
                        "role": if controllers.contains(&m.id) { "controller" } else { "worker" },
                        "version": m.info.daemon_version,
                        "state": state,
                        "reason": reason,
                    })
                })
                .collect();
            let versions = versions(c)?;
            Ok(json!({
                "version": crate::update::release::lowest(versions.iter().map(String::as_str))
                    .unwrap_or(crate::VERSION),
                "target": target.as_ref().map(|t| &t.version),
                "state": match &target {
                    None => "idle",
                    Some(t) if t.stopped => STOPPED,
                    Some(_) => UPDATING,
                },
                "reason": reason,
                "automatic": automatic,
                "source": source,
                "last_check": last,
                "next_check": automatic
                    .then(|| crate::update::cluster::next_check(cluster_id, base.unwrap_or(now))),
                "machines": machines,
            }))
        })
    }
}
