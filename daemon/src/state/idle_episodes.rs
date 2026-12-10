//! Machine idle episodes (`machine_idle_episode`). 1.1.0 (P6b): an episode is opened only by
//! the leader's set-based check (`state::shortage::IdleTask`, `IdleEpisode{Open}`), never by
//! a machine merely becoming empty; it ends here the moment a pod is placed on the machine
//! ([`end`] from `apply(Allocate)`), when the machine is removed, and when it stops being
//! eligible ([`eligibility_changed`]). The 1.0.0 policy-coupled observation below
//! (`MachineAutoscaling`) stays reachable only through the legacy `Capacity` command.

use super::{StateReader, apply::Ctx, db, lock};
use crate::leader::{LeaderContext, LeaderTask};
use crate::types::*;
use crate::{Error, ErrorCode, Result};
use rusqlite::{Connection, OptionalExtension, params};
use std::collections::BTreeMap;
use std::time::Duration;

const FEATURE: &str = "machine_idle_episodes";

#[derive(Clone, Debug, PartialEq, serde::Serialize, serde::Deserialize)]
pub struct IdleObservation {
    pub autoscaling: String,
    pub machine: MachineId,
    pub policy_version: u64,
    pub episode: LogIndex,
}

#[derive(Clone, Copy)]
struct Episode {
    index: LogIndex,
    since: Millis,
    emitted: bool,
}

#[derive(Default)]
pub(crate) struct IdleInputs {
    episodes: BTreeMap<MachineId, Episode>,
    policies: BTreeMap<String, (u64, Millis)>,
}

fn due(now: Millis, since: Millis, policy_since: Millis, group: &MachineAutoscaling) -> bool {
    let wait = parse_duration(&group.idle_timeout)
        .map(|duration| i64::try_from(duration.as_millis()).unwrap_or(i64::MAX))
        .unwrap_or(600_000);
    now.saturating_sub(since.max(policy_since)) >= wait
}

impl IdleInputs {
    pub(crate) fn qualified(
        &self,
        group: &MachineAutoscaling,
        machine: MachineId,
        now: Millis,
    ) -> Option<(IdleObservation, bool)> {
        let window = self.episodes.get(&machine)?;
        let &(policy_version, policy_since) = self.policies.get(&group.name)?;
        (!group.paused && due(now, window.since, policy_since, group)).then(|| {
            (
                IdleObservation {
                    autoscaling: group.name.clone(),
                    machine,
                    policy_version,
                    episode: window.index,
                },
                window.emitted,
            )
        })
    }
}

impl StateReader {
    pub(crate) fn idle_inputs(&self) -> Result<IdleInputs> {
        let conn = lock(&self.conn)?;
        let mut episodes = conn
            .prepare_cached("SELECT machine, episode, since, emitted FROM machine_idle_episode")?;
        let mut window = BTreeMap::new();
        let mut rows = episodes.query([])?;
        while let Some(row) = rows.next()? {
            let machine: String = row.get(0)?;
            let id = machine.parse().map_err(Error::internal)?;
            window.insert(
                id,
                Episode {
                    index: db::u(row.get(1)?),
                    since: row.get(2)?,
                    emitted: row.get(3)?,
                },
            );
        }
        let mut policies =
            conn.prepare_cached("SELECT name, version, since FROM machine_idle_policy")?;
        let policies = policies
            .query_map([], |row| {
                Ok((row.get(0)?, (db::u(row.get(1)?), row.get(2)?)))
            })?
            .collect::<rusqlite::Result<_>>()?;
        Ok(IdleInputs {
            episodes: window,
            policies,
        })
    }
}

pub(super) fn active(c: &Connection) -> Result<bool> {
    match db::meta_get(c, FEATURE)? {
        0 => Ok(false),
        1 => Ok(true),
        _ => Err(Error::unavailable(
            "unsupported machine idle episode protocol",
        )),
    }
}

pub(super) fn validate_snapshot(c: &Connection) -> Result<()> {
    let version = c.query_row(
        "SELECT COALESCE((SELECT value FROM snap.state_meta WHERE key = ?1), 0)",
        [FEATURE],
        |r| r.get::<_, i64>(0),
    )?;
    if !matches!(version, 0 | 1) || version == 0 && active(c)? {
        return Err(Error::unavailable(
            "incompatible snapshot machine idle episode protocol",
        ));
    }
    if version == 1
        && c.query_row(
            "SELECT COUNT(*) FROM snap.sqlite_master WHERE type = 'table'
             AND name IN ('machine_idle_episode', 'machine_idle_policy')",
            [],
            |r| r.get::<_, i64>(0),
        )? != 2
    {
        return Err(Error::unavailable("snapshot lacks machine idle episodes"));
    }
    Ok(())
}

pub(super) fn activate(ctx: &Ctx<'_>, membership_idx: LogIndex) -> Response {
    if active(ctx.c)? {
        return Ok(Outcome::Ignored);
    }
    if ctx.membership_idx != Some(membership_idx) {
        return Err(Error::conflict("Raft membership changed before activation"));
    }
    // Episodes are opened by the leader's set-based idle check only (P6b).
    ctx.c.execute(
        "INSERT INTO machine_idle_policy (name, version, since)
         SELECT name, version, ?1 FROM resource WHERE kind = 'autoscaling' AND app = ''",
        [ctx.at],
    )?;
    db::meta_set(ctx.c, FEATURE, 1)?;
    Ok(Outcome::Done)
}

pub(super) fn end(ctx: &Ctx<'_>, machine: MachineId) -> Result<()> {
    ctx.c
        .prepare_cached("DELETE FROM machine_idle_episode WHERE machine = ?1")?
        .execute([machine.to_string()])?;
    Ok(())
}

/// A pod left `machine`. Whether that makes it idle is the leader's set-based check (an
/// empty machine is not idle on its own if the set it belongs to is not removable), so
/// nothing opens here (P6b).
pub(super) fn after_release(_ctx: &Ctx<'_>, _machine: MachineId) -> Result<()> {
    Ok(())
}

/// A machine that stops being eligible (draining, unreachable, leaving) ends its episode in
/// the same entry. Becoming eligible opens nothing: the leader's check decides.
pub(super) fn eligibility_changed(
    ctx: &Ctx<'_>,
    before: &MachineRecord,
    after: &MachineRecord,
) -> Result<()> {
    if before.eligible() && !after.eligible() {
        end(ctx, after.id)?;
    }
    Ok(())
}

pub(super) fn sync_policy(ctx: &Ctx<'_>, name: &str) -> Result<()> {
    if !active(ctx.c)? {
        return Ok(());
    }
    ctx.c.execute(
        "INSERT INTO machine_idle_policy (name, version, since)
         SELECT name, version, ?2 FROM resource WHERE kind = 'autoscaling' AND app = '' AND name = ?1
         ON CONFLICT(name) DO UPDATE SET version = excluded.version, since = excluded.since
         WHERE machine_idle_policy.version != excluded.version",
        params![name, ctx.at],
    )?;
    Ok(())
}

pub(super) fn delete_policy(ctx: &Ctx<'_>, name: &str) -> Result<()> {
    ctx.c
        .execute("DELETE FROM machine_idle_policy WHERE name = ?1", [name])?;
    Ok(())
}

pub(super) fn candidate(
    ctx: &Ctx<'_>,
    observation: &IdleObservation,
    group: &MachineAutoscaling,
    machine: &MachineRecord,
) -> Result<bool> {
    if group.paused
        || !machine.eligible()
        || group.cell.is_some() && group.cell != machine.info.cell
    {
        return Ok(false);
    }
    let witness = ctx.c.query_row(
        "SELECT e.since, p.since
         FROM machine_idle_episode e JOIN machine_idle_policy p ON p.name = ?3
         JOIN resource r ON r.kind = 'autoscaling' AND r.app = '' AND r.name = p.name AND r.version = p.version
         WHERE e.machine = ?1 AND e.episode = ?2 AND p.version = ?4
         AND NOT EXISTS (SELECT 1 FROM allocation WHERE machine = e.machine)",
        params![machine.id.to_string(), db::i(observation.episode), group.name, db::i(observation.policy_version)],
        |row| Ok((row.get(0)?, row.get(1)?)),
    ).optional()?;
    Ok(witness.is_some_and(|(start, policy)| due(ctx.at, start, policy, group)))
}

pub(super) fn observe(ctx: &Ctx<'_>, observation: &IdleObservation) -> Response {
    if !active(ctx.c)? {
        return Ok(Outcome::Ignored);
    }
    let Some((group, _)) = db::get_typed::<MachineAutoscaling>(
        ctx.c,
        Kind::Autoscaling,
        "",
        &observation.autoscaling,
    )?
    else {
        return Ok(Outcome::Ignored);
    };
    let Some(machine) = db::get_machine(ctx.c, observation.machine)? else {
        return Ok(Outcome::Ignored);
    };
    if super::capacity::voters(ctx.c)?.contains(&machine.id)
        || !candidate(ctx, observation, &group, &machine)?
    {
        return Ok(Outcome::Ignored);
    }
    if ctx.c.execute(
        "UPDATE machine_idle_episode SET emitted = 1 WHERE machine = ?1 AND episode = ?2 AND emitted = 0",
        params![machine.id.to_string(), db::i(observation.episode)],
    )? == 0 {
        return Ok(Outcome::Ignored);
    }
    // One `machine.idle` payload on every path (v2.md §12.2).
    let since: Millis = ctx.c.query_row(
        "SELECT since FROM machine_idle_episode WHERE machine = ?1",
        [machine.id.to_string()],
        |r| r.get(0),
    )?;
    ctx.event(
        event_type::MACHINE_IDLE,
        super::shortage::idle_data(ctx.c, &machine, since)?,
    )?;
    Ok(Outcome::Done)
}

pub(crate) struct ActivationTask;

#[async_trait::async_trait]
impl LeaderTask for ActivationTask {
    fn name(&self) -> &'static str {
        "machine-idle-activation"
    }

    fn interval(&self, _cfg: &crate::NodeConfig) -> Duration {
        Duration::from_secs(3)
    }

    async fn tick(&mut self, ctx: &LeaderContext) -> Result<()> {
        if ctx.raft.machine_idle_active() {
            return Ok(());
        }
        let Some(membership_idx) = ctx.raft.membership_index() else {
            return Ok(());
        };
        match ctx
            .propose(Command::ActivateMachineIdle { membership_idx })
            .await
        {
            Ok(Ok(_)) => Ok(()),
            Ok(Err(e)) | Err(e)
                if matches!(e.code, ErrorCode::Conflict | ErrorCode::Unavailable) =>
            {
                tracing::debug!(error = %e, "machine idle activation deferred");
                Ok(())
            }
            Ok(Err(e)) | Err(e) => Err(e),
        }
    }
}
