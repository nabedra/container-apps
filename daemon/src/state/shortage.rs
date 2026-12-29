//! Owner: P6 (machines; P6b). The cluster's side of machine autoscaling (plan
//! `cluster/machines/autoscaling.md`): shortage episodes and `capacity.needed`,
//! idle episodes and `machine.idle`, and the leader tasks that propose them. The cluster
//! never creates, drains or removes a machine itself: these two events are the interface.
//!
//! Both kinds of episode are committed state, so a leader change neither restarts a grace
//! or idle clock nor repeats or loses an event (rubric FT-302):
//!
//! - A **shortage episode** (`shortage` row, one open per zone and label requirement) opens with
//!   `ShortageOp::Open` as soon as pods are pending for lack of room; its `opened_at` is the
//!   payload's `pending_since`. After `capacity_grace` the first `capacity.needed` is emitted
//!   (`Emit`); within the episode it is emitted again only when the shortage grows (`Grow`),
//!   when a machine joined and the pods still do not fit (`Join`), and every
//!   `capacity_repeat` (`Repeat`). The episode closes (`Close`) once none of its pods is left
//!   pending for room. `shortage_id` is `sh-<n>`, `n` from `state_meta.shortage_seq`.
//! - An **idle episode** (`machine_idle_episode` row) opens with `EpisodeOp::Open` when a
//!   worker becomes part of the set of machines removable together; its `since` is
//!   `Machine.idle_since`. After `idle_after` one `machine.idle` is emitted (`Emit`). The
//!   episode ends when the machine stops qualifying (`Close`), the moment a pod is placed on
//!   it (`idle_episodes::end` in `apply(Allocate)`), and when it stops being eligible
//!   (draining, unreachable, leaving: `idle_episodes::eligibility_changed`).
//!
//! `apply` re-checks what decides duplicates (an episode emits its first event once, a
//! growth is a growth against the last emission, a join is a machine the last emission did
//! not know, a repeat is `capacity_repeat` after the last emission), so a stale or deposed
//! leader's proposal is a no-op, never a second event.
//!
//! A `MachineScale` (`machine_scale` row, [`MachineBounds`]) bounds the workers:
//!
//! - **Ceiling.** `room = max - (workers + joining)`. At `room == 0` a pending episode still
//!   opens and closes but emits nothing, and a pod pending for room says the cluster is at its
//!   maximum ([`at_maximum`]).
//! - **Floor up.** `below = min - (staying + joining)`, `staying` being the workers eligible
//!   for pods. While `below > 0` the floor episode ([`FLOOR_KEY`]) is open: it emits at once
//!   with `reason: "min"` and `needed: below`, then every `capacity_repeat`.
//! - **Floor down.** Idle episodes open and emit for at most `staying - min` machines, and an
//!   infrastructure key's drain that would leave fewer than `min` staying workers is refused
//!   ([`check_floor_drain`]).
//!
//! `apply` computes `room`, `below` and `staying - min` again from committed state, so a
//! deposed leader's proposal can neither cross a bound nor repeat an event. Without a
//! `MachineScale` the payload carries `room: null` and no floor episode ever opens.
//!
//! (1.2.6) Once it has emitted, the floor episode stays open while `staying < min`. Enough invites
//! (`below == 0`) only make it silent (`Stored::covered`): the machine they are for may still be
//! refused, and that is said about an open episode. When they are not enough any more it emits at
//! once, as the new episode did that 1.2.5 opened then.
//!
//! (1.2.6) Whoever adds the machines may say why it could not (`ShortageFailed`,
//! `shortage_failure`): the pods of the episode and `GET /v3/machine-scale` repeat it, and each
//! new message is one `capacity.failed`. It is forgotten when the episode closes or a machine
//! joins: what was refused then may work now.
//!
//! Timings: `capacity_grace` (30 s), `capacity_repeat` (10 min), `idle_after` (5 min) come
//! from `cluster_config` (milliseconds, committed); a key that is absent takes the leader's
//! `NodeConfig` value, and the first leader of a term writes its values for absent keys, so
//! the settings survive leader changes.

use super::apply::{Ctx, violates};
use super::{ClusterSnapshot, StateReader, db};
use crate::leader::{LeaderContext, LeaderTask};
use crate::types::*;
use crate::{Error, Result};
use rusqlite::{Connection, OptionalExtension, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};
use std::time::Duration;

/// `state_meta` counter of shortage ids.
const SHORTAGE_SEQ: &str = "shortage_seq";

/// ISO-8601 UTC with second precision and a `Z` (`2026-12-09T10:14:03Z`), the form of
/// `pending_since` and `idle_since` in event payloads.
pub fn iso8601(ms: Millis) -> String {
    chrono::DateTime::<chrono::Utc>::from_timestamp_millis(ms)
        .map(|t| t.format("%Y-%m-%dT%H:%M:%SZ").to_string())
        .unwrap_or_default()
}

/// `"sh-<n>"`.
pub fn shortage_id(id: u64) -> String {
    format!("sh-{id}")
}

fn cores(milli: u64) -> f64 {
    milli as f64 / 1000.0
}

fn size(bytes: u64) -> String {
    crate::contract::units::canonical_size(bytes)
}

// ───────────────────────────── timings ─────────────────────────────

/// The three timings in milliseconds.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Timings {
    pub capacity_grace: Millis,
    pub capacity_repeat: Millis,
    pub idle_after: Millis,
}

fn ms(d: Duration) -> Millis {
    Millis::try_from(d.as_millis()).unwrap_or(Millis::MAX)
}

const TIMING_KEYS: [&str; 3] = [
    super::cluster_config::CAPACITY_GRACE,
    super::cluster_config::CAPACITY_REPEAT,
    super::cluster_config::IDLE_AFTER,
];

fn node_value(cfg: &crate::NodeConfig, key: &str) -> Millis {
    match key {
        super::cluster_config::CAPACITY_GRACE => ms(cfg.capacity_grace),
        super::cluster_config::CAPACITY_REPEAT => ms(cfg.capacity_repeat),
        _ => ms(cfg.idle_after),
    }
}

fn committed_ms(c: &Connection, key: &str) -> Result<Option<Millis>> {
    Ok(super::cluster_config::get(c, key)?
        .and_then(|v| v.as_u64())
        .map(|v| Millis::try_from(v).unwrap_or(Millis::MAX)))
}

// ───────────────────────────── why no machine was added (1.2.6) ─────────────────────────────

/// Characters of a [`Command::ShortageFailed`] message.
const FAILURE_MAX: usize = 1000;

/// A message as it is stored: one line that shows as it is written. It comes from a helper that
/// repeats what a cloud answered, and it goes into statuses, terminals and webhooks. So every
/// control character is a space, and what reorders or hides text is left out.
pub(crate) fn failure_message(raw: &str) -> Result<String> {
    let mut message = String::new();
    for c in raw.chars() {
        match c {
            '\u{200b}'..='\u{200f}'
            | '\u{202a}'..='\u{202e}'
            | '\u{2060}'..='\u{206f}'
            | '\u{feff}' => {}
            c if c.is_whitespace() || c.is_control() => {
                if !message.is_empty() && !message.ends_with(' ') {
                    message.push(' ');
                }
            }
            c => message.push(c),
        }
    }
    message.truncate(message.trim_end().len());
    if message.is_empty() || raw.chars().count() > FAILURE_MAX {
        return Err(Error::invalid_at(
            "message",
            format!("expected 1 to {FAILURE_MAX} characters that say why"),
        ));
    }
    Ok(message)
}

/// `ShortageFailed`.
pub(crate) fn failed(ctx: &Ctx<'_>, id: u64, message: &str) -> Response {
    let Some((row, stored)) = shortage_by_id(ctx.c, id)? else {
        return Err(Error::not_found(format!(
            "shortage {} is closed or was never open",
            shortage_id(id)
        )));
    };
    let current: Option<String> = ctx
        .c
        .prepare_cached("SELECT message FROM shortage_failure WHERE shortage = ?1")?
        .query_row([db::i(id)], |r| r.get(0))
        .optional()?;
    if current.as_deref() == Some(message) {
        return Ok(Outcome::Applied { applied: false });
    }
    ctx.c.execute(
        "INSERT OR REPLACE INTO shortage_failure (shortage, message, idx) VALUES (?1, ?2, ?3)",
        params![db::i(id), message, db::i(ctx.idx)],
    )?;
    // What the last `capacity.needed` said. An admin may write a reason before the first one.
    let said = |field: &str, before: Value| match &stored.data[field] {
        Value::Null => before,
        v => v.clone(),
    };
    let reason = if row.zone_key == FLOOR_KEY {
        "min"
    } else {
        "pending"
    };
    ctx.event(
        event_type::CAPACITY_FAILED,
        json!({
            "shortage_id": shortage_id(id),
            "message": message,
            "reason": reason,
            "pending_pods": said("pending_pods", json!(0)),
            "requires": said("requires", json!({})),
            "required_zone": stored.data["required_zone"],
        }),
    )?;
    Ok(Outcome::Applied { applied: true })
}

/// A machine joined: the reasons of before may no longer hold.
pub(super) fn machine_joined(ctx: &Ctx<'_>) -> Result<()> {
    ctx.c.execute("DELETE FROM shortage_failure", [])?;
    Ok(())
}

/// The newest reason why no machine was added (`problem` of `GET /v3/machine-scale`).
pub(super) fn problem(c: &Connection) -> Result<Option<String>> {
    Ok(
        c.prepare_cached("SELECT message FROM shortage_failure ORDER BY idx DESC LIMIT 1")?
            .query_row([], |r| r.get(0))
            .optional()?,
    )
}

/// Why pods stay short of room, beyond the room itself: what [`crate::scheduler::unplaced`]
/// adds to their reasons.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct NoNewMachine {
    /// The maximum, when the cluster is at it.
    pub at_maximum: Option<u64>,
    /// By [`zone_key`], why no machine was added for these pods.
    pub failures: BTreeMap<String, String>,
}

/// [`NoNewMachine`] of committed state at `now`.
pub(crate) fn no_new_machine(c: &Connection, now: Millis) -> Result<NoNewMachine> {
    let failures = c
        .prepare_cached(
            "SELECT s.zone_key, f.message FROM shortage_failure f JOIN shortage s ON s.id = f.shortage
             WHERE s.closed_at IS NULL",
        )?
        .query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?
        .collect::<rusqlite::Result<_>>()?;
    Ok(NoNewMachine {
        at_maximum: at_maximum(c, now)?,
        failures,
    })
}

/// The `shortage.zone_key` of the pods that need `zone` and `requires`.
pub(crate) fn zone_key(zone: Option<&str>, requires: &Labels) -> String {
    // Preserve the zone-only episode ID when there is no label constraint.
    // A length-independent encoding prevents delimiters in labels colliding.
    if requires.is_empty() {
        zone.unwrap_or_default().to_string()
    } else {
        json!([zone, requires]).to_string()
    }
}

// ───────────────────────────── stored episodes ─────────────────────────────

/// What a shortage's last emission said, in the units the growth rule compares.
#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
#[serde(default)]
pub struct ShortageSummary {
    pub pods: u64,
    pub cpu_milli: u64,
    pub memory_bytes: u64,
    pub disk_bytes: u64,
    pub architectures: BTreeSet<String>,
}

impl ShortageSummary {
    /// The shortage grew against `self` (plan re-emit 1): more pods, a larger `requested`
    /// in any dimension, or an architecture `self` did not name.
    pub fn grown_by(&self, now: &ShortageSummary) -> bool {
        now.pods > self.pods
            || now.cpu_milli > self.cpu_milli
            || now.memory_bytes > self.memory_bytes
            || now.disk_bytes > self.disk_bytes
            || !now.architectures.is_subset(&self.architectures)
    }
}

/// `shortage.last_payload`: the last emitted `data` and what the re-emit rules compare.
#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
#[serde(default)]
struct Stored {
    emitted: bool,
    data: Value,
    raw: ShortageSummary,
    /// Every machine known at the last emission (a machine not in it has joined since).
    seen: Vec<MachineId>,
    /// (1.2.6) Of the floor episode: invites make up for what is missing, or did since the last
    /// emission.
    #[serde(skip_serializing_if = "std::ops::Not::not")]
    covered: bool,
}

/// The payload of the emitting [`ShortageOp`]s.
#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
#[serde(default)]
struct Emission {
    data: Value,
    raw: ShortageSummary,
    seen: Vec<MachineId>,
    repeat_ms: Millis,
}

/// One open shortage episode.
#[derive(Clone, Debug, PartialEq)]
pub struct ShortageRow {
    pub id: u64,
    /// The episode's `required_zone`, or `""` for pods with none.
    pub zone_key: String,
    /// `pending_since`.
    pub opened_at: Millis,
    /// Committed time of the last `capacity.needed`; 0 before the first.
    pub last_emit_at: Millis,
    pub emitted: bool,
    pub summary: ShortageSummary,
    seen: Vec<MachineId>,
    covered: bool,
}

fn shortage_row(r: &rusqlite::Row<'_>) -> rusqlite::Result<(i64, String, Millis, Millis, String)> {
    Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?))
}

fn parse_shortage(raw: (i64, String, Millis, Millis, String)) -> ShortageRow {
    let (id, zone_key, opened_at, last_emit_at, payload) = raw;
    let stored: Stored = serde_json::from_str(&payload).unwrap_or_default();
    ShortageRow {
        id: db::u(id),
        zone_key,
        opened_at,
        last_emit_at,
        emitted: stored.emitted,
        summary: stored.raw,
        seen: stored.seen,
        covered: stored.covered,
    }
}

const SHORTAGE_COLS: &str = "id, zone_key, opened_at, last_emit_at, last_payload";

fn open_shortages(c: &Connection) -> Result<Vec<ShortageRow>> {
    let mut st = c.prepare_cached(&format!(
        "SELECT {SHORTAGE_COLS} FROM shortage WHERE closed_at IS NULL ORDER BY id"
    ))?;
    let rows = st
        .query_map([], shortage_row)?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    Ok(rows.into_iter().map(parse_shortage).collect())
}

fn shortage_by_id(c: &Connection, id: u64) -> Result<Option<(ShortageRow, Stored)>> {
    let raw = c
        .prepare_cached(&format!(
            "SELECT {SHORTAGE_COLS} FROM shortage WHERE id = ?1 AND closed_at IS NULL"
        ))?
        .query_row([db::i(id)], shortage_row)
        .optional()?;
    Ok(raw.map(|raw| {
        let stored: Stored = serde_json::from_str(&raw.4).unwrap_or_default();
        (parse_shortage(raw), stored)
    }))
}

/// One open idle episode.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct IdleEpisodeRow {
    /// `Machine.idle_since`.
    pub since: Millis,
    /// Its `machine.idle` was emitted.
    pub emitted: bool,
}

fn idle_episodes(c: &Connection) -> Result<BTreeMap<MachineId, IdleEpisodeRow>> {
    let mut st = c.prepare_cached("SELECT machine, since, emitted FROM machine_idle_episode")?;
    let rows = st
        .query_map([], |r| {
            Ok((
                r.get::<_, String>(0)?,
                r.get::<_, Millis>(1)?,
                r.get::<_, bool>(2)?,
            ))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let mut out = BTreeMap::new();
    for (machine, since, emitted) in rows {
        if let Ok(id) = machine.parse() {
            out.insert(id, IdleEpisodeRow { since, emitted });
        }
    }
    Ok(out)
}

fn idle_episode_of(c: &Connection, machine: MachineId) -> Result<Option<IdleEpisodeRow>> {
    Ok(
        c.prepare_cached("SELECT since, emitted FROM machine_idle_episode WHERE machine = ?1")?
            .query_row([machine.to_string()], |r| {
                Ok(IdleEpisodeRow {
                    since: r.get(0)?,
                    emitted: r.get(1)?,
                })
            })
            .optional()?,
    )
}

/// `machines` of both payloads: workers (not controllers) that are not `left`.
fn worker_count<'a>(
    machines: impl Iterator<Item = &'a MachineRecord>,
    controllers: &BTreeSet<MachineId>,
) -> u64 {
    machines
        .filter(|m| !controllers.contains(&m.id) && m.state != OperationalState::Leaving)
        .count() as u64
}

/// Count an ingress placement before the worker invitation exists and while it
/// is inactive. Confirmation transfers that count to the invitation.
fn joining_invites(c: &Connection, now: Millis) -> Result<u64> {
    let n: i64 = c.query_row(
        "SELECT COALESCE(SUM(uses_left), 0) + (
             SELECT COUNT(*) FROM machine_placement p
             WHERE p.profile='ingress' AND p.machine IS NULL AND p.expires_at > ?1
               AND NOT EXISTS (SELECT 1 FROM token t WHERE t.id=p.token AND t.state='active')
         ) FROM token
         WHERE scope IN ('join-as-worker', 'join-auto') AND state = 'active' AND uses_left > 0
           AND (expires_at IS NULL OR expires_at > ?1)",
        [now],
        |r| r.get(0),
    )?;
    Ok(db::u(n))
}

// ───────────────────────────── machine bounds ─────────────────────────────

/// The deployed `MachineScale`; `None` when there is no `machine_scale` row.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct MachineBounds {
    pub min: u64,
    pub max: u64,
}

/// `shortage.zone_key` of the floor episode. No zone or label key of pending pods starts
/// with a NUL.
pub const FLOOR_KEY: &str = "\u{0}min";

/// `staying`: workers eligible for pods (joined, reachable, active; not controllers).
fn staying(snap: &ClusterSnapshot) -> u64 {
    staying_of(&snap.machines, &snap.controllers)
}

/// `workers`, `staying` and `joining` of committed state at `now`.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub(crate) struct Counts {
    pub workers: u64,
    pub staying: u64,
    pub joining: u64,
}

impl Counts {
    /// Machines that may still be added: `max - (workers + joining)`.
    fn room(&self, b: &MachineBounds) -> u64 {
        b.max
            .saturating_sub(self.workers.saturating_add(self.joining))
    }

    /// Machines the floor misses: `min - (staying + joining)`.
    fn below(&self, b: &MachineBounds) -> u64 {
        b.min
            .saturating_sub(self.staying.saturating_add(self.joining))
    }
}

pub(crate) fn committed_counts(c: &Connection, now: Millis) -> Result<Counts> {
    let controllers = super::machines::controllers(c)?;
    let machines = db::all_machines(c)?;
    let active = !super::zones::configured(c)?.is_empty();
    Ok(Counts {
        workers: if active {
            machines
                .iter()
                .filter(|m| !controllers.contains(&m.id))
                .count() as u64
        } else {
            worker_count(machines.iter(), &controllers)
        },
        staying: staying_of(&machines, &controllers),
        joining: joining_invites(c, now)?,
    })
}

fn staying_of<'a>(
    machines: impl IntoIterator<Item = &'a MachineRecord>,
    controllers: &BTreeSet<MachineId>,
) -> u64 {
    machines
        .into_iter()
        .filter(|m| m.eligible() && !controllers.contains(&m.id))
        .count() as u64
}

/// `staying` of committed state.
fn committed_staying(c: &Connection) -> Result<u64> {
    Ok(staying_of(
        &db::all_machines(c)?,
        &super::machines::controllers(c)?,
    ))
}

/// `max` when the cluster is at its maximum (`workers + joining >= max`): a pod pending for
/// room says so. `None` below the maximum or without a `MachineScale`.
fn at_maximum(c: &Connection, now: Millis) -> Result<Option<u64>> {
    let Some(b) = super::decl_machine_scale::bounds(c)? else {
        return Ok(None);
    };
    Ok((committed_counts(c, now)?.room(&b) == 0).then_some(b.max))
}

/// Refuses an infrastructure key's drain of `machine` when it would leave fewer than `min`
/// staying workers (`conflict`). A machine that is not staying (a controller, or one already
/// draining, unreachable or not joined) changes nothing.
pub(crate) fn check_floor_drain(c: &Connection, machine: MachineId) -> Result<()> {
    let Some(b) = super::decl_machine_scale::bounds(c)? else {
        return Ok(());
    };
    let staying_machine = db::get_machine(c, machine)?.is_some_and(|m| m.eligible())
        && !super::machines::is_controller(c, machine)?;
    if !staying_machine {
        return Ok(());
    }
    let left = committed_staying(c)?.saturating_sub(1);
    if left < b.min {
        return Err(Error::conflict(format!(
            "cannot drain machine {machine}: {left} staying workers would be left, below the \
             cluster's minimum of {} machines (an admin key may still drain it)",
            b.min
        )));
    }
    Ok(())
}

impl StateReader {
    /// Apply the same worker definition used in idle events to a fresh membership
    /// snapshot. A queued idle notification can predate an earlier scale-in.
    pub(crate) fn current_worker_count(&self) -> Result<u64> {
        self.read(|c| {
            Ok(worker_count(
                db::all_machines(c)?.iter(),
                &super::machines::controllers(c)?,
            ))
        })
    }

    /// The open shortage episodes, by id.
    pub fn open_shortages(&self) -> Result<Vec<ShortageRow>> {
        self.read(open_shortages)
    }

    /// The open idle episodes by machine (`Machine.idle_since`).
    pub fn idle_episodes(&self) -> Result<BTreeMap<MachineId, IdleEpisodeRow>> {
        self.read(idle_episodes)
    }

    /// `Machine.idle_since` of one machine.
    pub fn idle_since(&self, machine: MachineId) -> Result<Option<Millis>> {
        self.read(|c| Ok(idle_episode_of(c, machine)?.map(|e| e.since)))
    }

    /// `joining` of `capacity.needed` at `now`.
    pub fn joining_invites(&self, now: Millis) -> Result<u64> {
        self.read(|c| joining_invites(c, now))
    }

    /// The effective timings: committed `cluster_config` values, else `cfg`'s.
    pub fn capacity_timings(&self, cfg: &crate::NodeConfig) -> Result<Timings> {
        self.read(|c| {
            let get = |key: &str| -> Result<Millis> {
                Ok(committed_ms(c, key)?.unwrap_or_else(|| node_value(cfg, key)))
            };
            Ok(Timings {
                capacity_grace: get(super::cluster_config::CAPACITY_GRACE)?,
                capacity_repeat: get(super::cluster_config::CAPACITY_REPEAT)?,
                idle_after: get(super::cluster_config::IDLE_AFTER)?,
            })
        })
    }

    /// The (app, job) of every handler: their runs go on controllers against the handler
    /// reservation and never wait for a new machine.
    pub fn handler_jobs(&self) -> Result<BTreeSet<(String, String)>> {
        self.read(|c| {
            let mut st = c.prepare_cached("SELECT app, job FROM handler")?;
            let rows = st
                .query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?
                .collect::<rusqlite::Result<BTreeSet<(String, String)>>>()?;
            Ok(rows)
        })
    }

    /// Whether `event` still applies, for handler retries: a `capacity.needed`
    /// while its `shortage_id` episode is open; a `machine.idle` while the machine's idle
    /// episode that emitted it (same `idle_since`) is open. `None` for other types.
    pub fn event_applies(&self, event_type: &str, data: &Value) -> Result<Option<bool>> {
        match event_type {
            event_type::CAPACITY_NEEDED => {
                let id = data
                    .get("shortage_id")
                    .and_then(Value::as_str)
                    .and_then(|s| s.strip_prefix("sh-"))
                    .and_then(|n| n.parse::<u64>().ok());
                let Some(id) = id else {
                    return Ok(Some(false));
                };
                self.read(|c| Ok(Some(shortage_by_id(c, id)?.is_some())))
            }
            event_type::MACHINE_IDLE => {
                let machine = data
                    .get("machine_id")
                    .and_then(Value::as_str)
                    .and_then(|s| s.parse::<MachineId>().ok());
                let (Some(machine), Some(since)) =
                    (machine, data.get("idle_since").and_then(Value::as_str))
                else {
                    return Ok(Some(false));
                };
                self.read(|c| {
                    Ok(Some(
                        idle_episode_of(c, machine)?.is_some_and(|e| iso8601(e.since) == since),
                    ))
                })
            }
            _ => Ok(None),
        }
    }
}

// ───────────────────────────── apply: shortages ─────────────────────────────

/// Whether a machine joined since `seen` was recorded and is now eligible for pods.
fn joined_since(c: &Connection, seen: &[MachineId]) -> Result<bool> {
    let seen: BTreeSet<MachineId> = seen.iter().copied().collect();
    Ok(db::all_machines(c)?
        .iter()
        .any(|m| m.eligible() && !seen.contains(&m.id)))
}

/// `below` of committed state at the entry's time; 0 without a `MachineScale`.
fn floor_below(ctx: &Ctx<'_>) -> Result<u64> {
    Ok(match super::decl_machine_scale::bounds(ctx.c)? {
        Some(b) => committed_counts(ctx.c, ctx.at)?.below(&b),
        None => 0,
    })
}

/// Whether fewer workers stay than `min`, whatever the invites.
fn floor_missed(c: &Connection) -> Result<bool> {
    Ok(match super::decl_machine_scale::bounds(c)? {
        Some(b) => committed_staying(c)? < b.min,
        None => false,
    })
}

/// `Shortage`.
pub(crate) fn apply(ctx: &Ctx<'_>, op: ShortageOp, id: Option<u64>, payload: &Value) -> Response {
    match op {
        ShortageOp::Open => {
            let zone_key = payload
                .get("zone_key")
                .and_then(Value::as_str)
                .ok_or_else(|| Error::invalid("Shortage Open needs payload.zone_key"))?;
            let open: bool = ctx.c.query_row(
                "SELECT EXISTS(SELECT 1 FROM shortage WHERE zone_key = ?1 AND closed_at IS NULL)",
                [zone_key],
                |r| r.get(0),
            )?;
            if open {
                return Ok(Outcome::Ignored);
            }
            if zone_key == FLOOR_KEY && floor_below(ctx)? == 0 {
                return Ok(Outcome::Ignored);
            }
            let id = db::meta_get(ctx.c, SHORTAGE_SEQ)?.saturating_add(1);
            db::meta_set(ctx.c, SHORTAGE_SEQ, id)?;
            ctx.c.execute(
                "INSERT INTO shortage (id, zone_key, opened_at, last_emit_at, last_payload, closed_at)
                 VALUES (?1, ?2, ?3, 0, ?4, NULL)",
                params![
                    id,
                    zone_key,
                    ctx.at,
                    serde_json::to_string(&Stored::default())?
                ],
            )?;
            Ok(Outcome::Done)
        }
        ShortageOp::Close => {
            let id = id.ok_or_else(|| Error::invalid("Shortage Close needs an id"))?;
            // The floor episode stays open while the floor is not met.
            if let Some((row, stored)) = shortage_by_id(ctx.c, id)?
                && row.zone_key == FLOOR_KEY
            {
                if floor_below(ctx)? > 0 {
                    return Ok(Outcome::Ignored);
                }
                if row.emitted && floor_missed(ctx.c)? {
                    if row.covered {
                        return Ok(Outcome::Ignored);
                    }
                    let stored = Stored {
                        covered: true,
                        ..stored
                    };
                    ctx.c.execute(
                        "UPDATE shortage SET last_payload = ?2 WHERE id = ?1",
                        params![db::i(id), serde_json::to_string(&stored)?],
                    )?;
                    return Ok(Outcome::Done);
                }
            }
            // A closed episode is forgotten: only open ones are ever read.
            let n = ctx
                .c
                .execute("DELETE FROM shortage WHERE id = ?1", [db::i(id)])?;
            ctx.c.execute(
                "DELETE FROM shortage_failure WHERE shortage = ?1",
                [db::i(id)],
            )?;
            Ok(if n == 0 {
                Outcome::Ignored
            } else {
                Outcome::Done
            })
        }
        ShortageOp::Emit | ShortageOp::Grow | ShortageOp::Join | ShortageOp::Repeat => {
            let id = id.ok_or_else(|| Error::invalid("a Shortage emission needs an id"))?;
            let Some((row, stored)) = shortage_by_id(ctx.c, id)? else {
                return Ok(Outcome::Ignored);
            };
            let new: Emission = serde_json::from_value(payload.clone())
                .map_err(|e| Error::invalid(format!("Shortage payload: {e}")))?;
            if !new.data.is_object() {
                return Err(violates(
                    "ShortagePayload",
                    "a Shortage emission carries the event data",
                ));
            }
            let due = match op {
                ShortageOp::Emit => !stored.emitted,
                ShortageOp::Grow => stored.emitted && stored.raw.grown_by(&new.raw),
                ShortageOp::Join => stored.emitted && joined_since(ctx.c, &stored.seen)?,
                _ => {
                    stored.emitted
                        && (stored.covered
                            || ctx.at.saturating_sub(row.last_emit_at) >= new.repeat_ms.max(1))
                }
            };
            if !due {
                return Ok(Outcome::Ignored);
            }
            let mut data = new.data;
            let policy = super::zones::Policy::current(ctx.c)?;
            if policy.enabled() {
                if policy.healthy.is_empty()
                    || data["required_zone"]
                        .as_str()
                        .is_some_and(|z| !policy.healthy.contains(z))
                {
                    return Ok(Outcome::Ignored);
                }
                data["eligible_zones"] = json!(policy.healthy);
                if data["preferred_zone"]
                    .as_str()
                    .is_none_or(|z| !policy.healthy.contains(z))
                {
                    data["preferred_zone"] = json!(policy.healthy.first());
                }
            }
            // The bounds, from committed state: no emission at the ceiling, a floor emission
            // only while the floor is not met, with the counts as of this entry.
            let floor = row.zone_key == FLOOR_KEY;
            let bounds = super::decl_machine_scale::bounds(ctx.c)?;
            if let Some(b) = &bounds {
                let counts = committed_counts(ctx.c, ctx.at)?;
                let room = counts.room(b);
                let below = counts.below(b);
                if room == 0
                    || (floor
                        && (below == 0 || !matches!(op, ShortageOp::Emit | ShortageOp::Repeat)))
                {
                    return Ok(Outcome::Ignored);
                }
                if let Some(map) = data.as_object_mut() {
                    map.insert("room".into(), json!(room));
                    map.insert("joining".into(), json!(counts.joining));
                    map.insert("machines".into(), json!(counts.workers));
                    if floor {
                        map.insert("needed".into(), json!(below));
                    }
                }
            } else if floor {
                return Ok(Outcome::Ignored);
            }
            if let Some(map) = data.as_object_mut() {
                map.insert("shortage_id".into(), json!(shortage_id(id)));
                map.insert("pending_since".into(), json!(iso8601(row.opened_at)));
            }
            let stored = Stored {
                emitted: true,
                data: data.clone(),
                raw: new.raw,
                seen: new.seen,
                covered: false,
            };
            ctx.c.execute(
                "UPDATE shortage SET last_emit_at = ?2, last_payload = ?3 WHERE id = ?1",
                params![db::i(id), ctx.at, serde_json::to_string(&stored)?],
            )?;
            ctx.event(event_type::CAPACITY_NEEDED, data)?;
            Ok(Outcome::Done)
        }
    }
}

// ───────────────────────────── apply: idle episodes ─────────────────────────────

/// `machine.idle` data (plan example).
pub(super) fn idle_data(c: &Connection, m: &MachineRecord, since: Millis) -> Result<Value> {
    let pods: i64 = c.query_row(
        "SELECT COUNT(*) FROM allocation WHERE machine = ?1 AND state = 'active'",
        [m.id.to_string()],
        |r| r.get(0),
    )?;
    let controllers = super::machines::controllers(c)?;
    let machines = worker_count(db::all_machines(c)?.iter(), &controllers);
    let f = &m.info.facts;
    Ok(json!({
        "machine_id": m.id.to_string(),
        "instance_id": f.instance_id,
        "instance_type": f.instance_type,
        "zone": f.zone,
        "idle_since": iso8601(since),
        "pods": db::u(pods),
        "labels": m.info.labels,
        "machines": machines,
    }))
}

/// Whether `m` may hold an idle episode at all: an eligible worker, not a voter, holding no
/// local persistent volume.
fn may_idle(c: &Connection, m: &MachineRecord, at: Millis) -> Result<bool> {
    Ok(m.eligible()
        && (!crate::proxy::is_ingress(m) || super::zones::configured(c)?.is_empty())
        && !super::machines::is_controller(c, m.id)?
        && !super::promotion::reserved(c, m.id, at)?
        && !voters(c)?.contains(&m.id)
        && !super::machines::holds_local_persistent(c, m.id)?)
}

/// The committed Raft voter set (`raft_meta.voters`).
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

/// `IdleEpisode`.
pub(crate) fn idle_episode(ctx: &Ctx<'_>, machines: &[MachineId], op: EpisodeOp) -> Response {
    // Floor down: at most `staying - min` machines hold an episode, and at most that many
    // have had their `machine.idle`, counted in committed state.
    let spare = match (op, super::decl_machine_scale::bounds(ctx.c)?) {
        (EpisodeOp::Open | EpisodeOp::Emit, Some(b)) => {
            Some(committed_staying(ctx.c)?.saturating_sub(b.min))
        }
        _ => None,
    };
    let held = |emitted_only: bool| -> Result<u64> {
        let n: i64 = ctx.c.query_row(
            "SELECT COUNT(*) FROM machine_idle_episode WHERE ?1 = 0 OR emitted = 1",
            [emitted_only],
            |r| r.get(0),
        )?;
        Ok(db::u(n))
    };
    let mut changed = false;
    for &machine in machines {
        match op {
            EpisodeOp::Close => {
                changed |= ctx.c.execute(
                    "DELETE FROM machine_idle_episode WHERE machine = ?1",
                    [machine.to_string()],
                )? > 0;
            }
            EpisodeOp::Open => {
                let Some(m) = db::get_machine(ctx.c, machine)? else {
                    continue;
                };
                if idle_episode_of(ctx.c, machine)?.is_some() || !may_idle(ctx.c, &m, ctx.at)? {
                    continue;
                }
                if let Some(s) = spare
                    && held(false)? >= s
                {
                    continue;
                }
                ctx.c.execute(
                    "INSERT INTO machine_idle_episode (machine, episode, since, emitted)
                     VALUES (?1, ?2, ?3, 0)",
                    params![machine.to_string(), db::i(ctx.idx), ctx.at],
                )?;
                changed = true;
            }
            EpisodeOp::Emit => {
                let Some(e) = idle_episode_of(ctx.c, machine)? else {
                    continue;
                };
                let Some(m) = db::get_machine(ctx.c, machine)? else {
                    continue;
                };
                if e.emitted || !may_idle(ctx.c, &m, ctx.at)? {
                    continue;
                }
                if let Some(s) = spare
                    && held(true)? >= s
                {
                    continue;
                }
                ctx.c.execute(
                    "UPDATE machine_idle_episode SET emitted = 1 WHERE machine = ?1",
                    [machine.to_string()],
                )?;
                ctx.event(event_type::MACHINE_IDLE, idle_data(ctx.c, &m, e.since)?)?;
                changed = true;
            }
        }
    }
    Ok(if changed {
        Outcome::Done
    } else {
        Outcome::Ignored
    })
}

// ───────────────────────────── the shortage pass ─────────────────────────────

/// A pod (or a cron run's pod) pending for lack of room.
#[derive(Clone, Debug, PartialEq)]
pub struct PendingPod {
    pub sandbox: bool,
    pub app: String,
    pub request: Quantity,
    /// Architectures its image runs on; empty: unknown (any).
    pub architectures: Vec<String>,
    pub required_zone: Option<String>,
    pub requires: Labels,
}

/// Every pod a new machine could place (plan: "Only pods that a new machine could fix are
/// counted"): app pods the scheduler finds no room for ([`crate::scheduler::pending_for_room`],
/// which already leaves out stopped apps, a local volume's slot waiting for its machine,
/// volumes that wait for their handler or failed, quotas and unresolved images; a surge pod of
/// a rollout counts like any other pod), plus cron runs waiting for a machine with room.
/// Handler runs never count: they run on controllers against the handler reservation, which no
/// new worker changes.
pub fn pending_pods(
    snap: &ClusterSnapshot,
    handler_jobs: &BTreeSet<(String, String)>,
) -> Vec<PendingPod> {
    let mut out: Vec<PendingPod> = crate::scheduler::pending_for_room(snap)
        .into_iter()
        .map(|p| PendingPod {
            sandbox: false,
            app: p.app,
            request: p.request,
            architectures: p.architectures,
            required_zone: p.required_zone,
            requires: p.requires,
        })
        .collect();
    out.extend(crate::scheduler::sandbox_demand(snap));
    let placements: BTreeMap<&str, &Placement> = snap
        .apps
        .iter()
        .map(|a| (a.name.as_str(), &a.placement))
        .collect();
    let usage = crate::jobs::MachineUsage::of(snap);
    let default_placement = Placement::default();
    for r in &snap.active_runs {
        // A run waiting for a machine (never placed, or preempted by a drain).
        let waiting = matches!(
            (r.state, r.machine),
            (
                JobRunState::Pending | JobRunState::Running | JobRunState::Unknown,
                None
            ) | (JobRunState::Cancelled, _)
        );
        if !waiting
            || r.spec.as_ref().is_some_and(|p| p.infrastructure)
            || handler_jobs.contains(&(r.app.clone(), r.job.clone()))
        {
            continue;
        }
        // COR-217: a cron run waits with the spec it pinned at its creation.
        let Some(job) = r.spec.as_ref().map(|s| &s.job) else {
            continue;
        };
        // 1.2.3: a run a label quota holds back is no shortage: no machine would place it.
        if !snap.quotas.is_empty() {
            let instance = InstanceId::new(r.app.clone(), format!("{}.{}", r.job, r.run.0), 0);
            let need = super::quota::need(job.resources.as_ref());
            if snap.quotas.blocked(&instance, &need).is_some() {
                continue;
            }
        }
        let (cpu, memory) = crate::jobs::resources_request(job.resources.as_ref());
        let mut placement = placements
            .get(r.app.as_str())
            .copied()
            .unwrap_or(&default_placement)
            .clone();
        if !job.requires.is_empty() {
            placement.selector = Some(MachineSelector {
                labels: job.requires.clone(),
                ..Default::default()
            });
        }
        let architectures = crate::jobs::run_architectures(snap, r, job).to_vec();
        if crate::jobs::best_machine_with(
            snap,
            &usage,
            &r.app,
            &placement,
            (cpu, memory),
            &architectures,
            false,
        )
        .is_some()
        {
            continue;
        }
        out.push(PendingPod {
            sandbox: false,
            app: r.app.clone(),
            request: Quantity {
                cpu_milli: cpu,
                memory_bytes: memory,
                disk_bytes: 0,
                gpu: 0,
            },
            architectures,
            required_zone: None,
            requires: placement.selector.map(|s| s.labels).unwrap_or_default(),
        });
    }
    out
}

/// `preferred_zone`: the zone with the fewest pods of `apps` (ties: the lowest name), among
/// the zones machines report; `None` when none reports one.
fn preferred_zone(snap: &ClusterSnapshot, apps: &BTreeSet<&str>) -> Option<String> {
    let mut zone_of: BTreeMap<MachineId, &str> = BTreeMap::new();
    let mut counts: BTreeMap<&str, u64> =
        snap.zones.healthy.iter().map(|z| (z.as_str(), 0)).collect();
    for m in &snap.machines {
        if !snap.zones.allows(m, snap.controllers.contains(&m.id)) {
            continue;
        }
        if !m.joined || m.state == OperationalState::Leaving {
            continue;
        }
        if let Some(z) = m.info.facts.zone.as_deref().filter(|z| !z.is_empty()) {
            zone_of.insert(m.id, z);
            counts.entry(z).or_default();
        }
    }
    for a in &snap.allocations {
        if a.state != AllocationState::Active || !apps.contains(a.instance.app.as_str()) {
            continue;
        }
        if let Some(z) = zone_of.get(&a.machine) {
            *counts.entry(z).or_default() += 1;
        }
    }
    counts
        .into_iter()
        .min_by(|a, b| a.1.cmp(&b.1).then_with(|| a.0.cmp(b.0)))
        .map(|(z, _)| z.to_string())
}

/// The emission payload for the pods of one episode.
fn emission(
    snap: &ClusterSnapshot,
    pods: &[&PendingPod],
    required_zone: Option<&str>,
    joining: u64,
    room: Option<u64>,
    repeat_ms: Millis,
) -> (ShortageSummary, Value) {
    let mut raw = ShortageSummary::default();
    let mut largest = Quantity::default();
    let mut apps = BTreeSet::new();
    for p in pods {
        raw.pods += 1;
        raw.cpu_milli = raw.cpu_milli.saturating_add(p.request.cpu_milli);
        raw.memory_bytes = raw.memory_bytes.saturating_add(p.request.memory_bytes);
        raw.disk_bytes = raw.disk_bytes.saturating_add(p.request.disk_bytes);
        largest.cpu_milli = largest.cpu_milli.max(p.request.cpu_milli);
        largest.memory_bytes = largest.memory_bytes.max(p.request.memory_bytes);
        largest.disk_bytes = largest.disk_bytes.max(p.request.disk_bytes);
        raw.architectures.extend(p.architectures.iter().cloned());
        apps.insert(p.app.as_str());
    }
    // With a zone requirement the new machine must go there: that is the preferred zone too.
    let preferred = match required_zone {
        Some(z) => Some(z.to_string()),
        None => preferred_zone(snap, &apps),
    };
    let mut data = json!({
        "shortage_id": Value::Null,
        "pending_since": Value::Null,
        "pending_pods": raw.pods,
        "requested": {
            "cpu": cores(raw.cpu_milli),
            "memory": size(raw.memory_bytes),
            "disk": size(raw.disk_bytes),
        },
        "largest_pod": {
            "cpu": cores(largest.cpu_milli),
            "memory": size(largest.memory_bytes),
            "disk": size(largest.disk_bytes),
        },
        "architectures": raw.architectures.iter().collect::<Vec<_>>(),
        "preferred_zone": preferred,
        "required_zone": required_zone,
        "requires": pods.first().map(|p| &p.requires),
        "joining": joining,
        "machines": worker_count(snap.machines.iter(), &snap.controllers),
        "reason": "pending",
        "room": room,
        "needed": Value::Null,
    });
    if pods.first().is_some_and(|p| p.sandbox) {
        data["sandbox"] = json!(true);
    }
    let payload = json!({
        "data": data,
        "raw": raw,
        "seen": snap.machines.iter().map(|m| m.id).collect::<Vec<_>>(),
        "repeat_ms": repeat_ms,
    });
    (raw, payload)
}

/// `preferred_zone` of a floor event: the zone with the fewest workers (ties: the lowest
/// name), among the zones machines report; `None` when none reports one.
fn emptiest_zone(snap: &ClusterSnapshot) -> Option<String> {
    let mut counts: BTreeMap<&str, u64> =
        snap.zones.healthy.iter().map(|z| (z.as_str(), 0)).collect();
    for m in &snap.machines {
        if !snap.zones.allows(m, snap.controllers.contains(&m.id)) {
            continue;
        }
        if !m.joined || m.state == OperationalState::Leaving {
            continue;
        }
        if let Some(z) = m.info.facts.zone.as_deref().filter(|z| !z.is_empty()) {
            let n = counts.entry(z).or_default();
            if !snap.controllers.contains(&m.id) {
                *n += 1;
            }
        }
    }
    counts
        .into_iter()
        .min_by(|a, b| a.1.cmp(&b.1).then_with(|| a.0.cmp(b.0)))
        .map(|(z, _)| z.to_string())
}

/// The emission payload of the floor episode: no pod, `needed` machines to reach `min`.
fn floor_emission(
    snap: &ClusterSnapshot,
    joining: u64,
    room: Option<u64>,
    needed: u64,
    repeat_ms: Millis,
) -> Value {
    let none = json!({"cpu": cores(0), "memory": size(0), "disk": size(0)});
    let data = json!({
        "shortage_id": Value::Null,
        "pending_since": Value::Null,
        "pending_pods": 0,
        "requested": none,
        "largest_pod": none,
        "architectures": Vec::<String>::new(),
        "preferred_zone": emptiest_zone(snap),
        "required_zone": Value::Null,
        "requires": Labels::new(),
        "joining": joining,
        "machines": worker_count(snap.machines.iter(), &snap.controllers),
        "reason": "min",
        "room": room,
        "needed": needed,
    });
    json!({
        "data": data,
        "raw": ShortageSummary::default(),
        "seen": snap.machines.iter().map(|m| m.id).collect::<Vec<_>>(),
        "repeat_ms": repeat_ms,
    })
}

/// The shortage pass (I/O-free): open shortage episodes, pending pods and the bounds in,
/// `Shortage` commands out (at most one per episode). At the ceiling (`room == 0`) episodes
/// open and close but emit nothing; while the floor is not met (`below > 0`) the floor
/// episode is open and emits at once, then every `capacity_repeat`.
pub fn shortage_pass(
    snap: &ClusterSnapshot,
    open: &[ShortageRow],
    pending: &[PendingPod],
    joining: u64,
    bounds: Option<&MachineBounds>,
    t: &Timings,
    now: Millis,
) -> Vec<Command> {
    let counts = Counts {
        workers: worker_count(snap.machines.iter(), &snap.controllers),
        staying: staying(snap),
        joining,
    };
    let room = bounds.map(|b| counts.room(b));
    let below = bounds.map_or(0, |b| counts.below(b));
    let mut groups: BTreeMap<String, Vec<&PendingPod>> = BTreeMap::new();
    for p in pending {
        let key = if p.sandbox {
            "@sandbox".to_owned()
        } else {
            zone_key(p.required_zone.as_deref(), &p.requires)
        };
        groups.entry(key).or_default().push(p);
    }
    let mut out = Vec::new();
    for row in open {
        let wanted = if row.zone_key == FLOOR_KEY {
            below > 0 || (row.covered && bounds.is_some_and(|b| counts.staying < b.min))
        } else {
            groups.contains_key(&row.zone_key)
        };
        if !wanted {
            out.push(Command::Shortage {
                op: ShortageOp::Close,
                id: Some(row.id),
                payload: Value::Null,
            });
        }
    }
    let eligible_now: BTreeSet<MachineId> = snap
        .machines
        .iter()
        .filter(|m| m.eligible())
        .map(|m| m.id)
        .collect();
    for (zone_key, pods) in &groups {
        let Some(row) = open.iter().find(|r| &r.zone_key == zone_key) else {
            out.push(Command::Shortage {
                op: ShortageOp::Open,
                id: None,
                payload: json!({"zone_key": zone_key}),
            });
            continue;
        };
        if room == Some(0) {
            continue;
        }
        let required = pods.first().and_then(|p| p.required_zone.as_deref());
        let (raw, payload) = emission(snap, pods, required, joining, room, t.capacity_repeat);
        let op = if !row.emitted {
            (now.saturating_sub(row.opened_at) >= t.capacity_grace).then_some(ShortageOp::Emit)
        } else if row.summary.grown_by(&raw) {
            Some(ShortageOp::Grow)
        } else if eligible_now.iter().any(|m| !row.seen.contains(m)) {
            Some(ShortageOp::Join)
        } else if now.saturating_sub(row.last_emit_at) >= t.capacity_repeat {
            Some(ShortageOp::Repeat)
        } else {
            None
        };
        if let Some(op) = op {
            out.push(Command::Shortage {
                op,
                id: Some(row.id),
                payload,
            });
        }
    }
    if below > 0 {
        match open.iter().find(|r| r.zone_key == FLOOR_KEY) {
            None => out.push(Command::Shortage {
                op: ShortageOp::Open,
                id: None,
                payload: json!({"zone_key": FLOOR_KEY}),
            }),
            Some(row) if room != Some(0) => {
                let op = if !row.emitted {
                    Some(ShortageOp::Emit)
                } else if row.covered || now.saturating_sub(row.last_emit_at) >= t.capacity_repeat {
                    Some(ShortageOp::Repeat)
                } else {
                    None
                };
                if let Some(op) = op {
                    out.push(Command::Shortage {
                        op,
                        id: Some(row.id),
                        payload: floor_emission(snap, joining, room, below, t.capacity_repeat),
                    });
                }
            }
            Some(_) => {}
        }
    }
    out
}

// ───────────────────────────── the idle pass ─────────────────────────────

/// The idle pass (I/O-free): which machines' episodes open, emit or close. `candidates`
/// are the workers that may be idle at all (eligible, not a controller or voter, no local
/// persistent volume). Open episodes come first in the greedy order (oldest first) so a set
/// that qualifies stays stable while its clock runs; then the emptiest machines. Of the
/// removable set only the first `staying - min` machines in that order hold an episode, so
/// `machine.idle` never names a machine the floor needs (`min` is 0 without a
/// `MachineScale`).
pub fn idle_pass(
    snap: &ClusterSnapshot,
    candidates: &BTreeSet<MachineId>,
    episodes: &BTreeMap<MachineId, IdleEpisodeRow>,
    idle_after: Millis,
    min: u64,
    now: Millis,
) -> Vec<Command> {
    let mut load: BTreeMap<MachineId, (u64, u64)> = BTreeMap::new();
    for a in &snap.allocations {
        let l = load.entry(a.machine).or_default();
        l.0 += 1;
        l.1 = l.1.saturating_add(a.cpu_milli);
    }
    let mut order: Vec<MachineId> = candidates.iter().copied().collect();
    order.sort_by_key(|m| {
        let (n, cpu) = load.get(m).copied().unwrap_or_default();
        match episodes.get(m) {
            Some(e) => (0u8, e.since, 0u64, 0u64, *m),
            None => (1u8, 0, n, cpu, *m),
        }
    });
    let removable = crate::scheduler::removable_set(snap, &order);
    let spare = usize::try_from(staying(snap).saturating_sub(min)).unwrap_or(usize::MAX);
    let removable: BTreeSet<MachineId> = order
        .iter()
        .filter(|m| removable.contains(m))
        .take(spare)
        .copied()
        .collect();
    let close: Vec<MachineId> = episodes
        .keys()
        .filter(|m| !removable.contains(m))
        .copied()
        .collect();
    let open: Vec<MachineId> = removable
        .iter()
        .filter(|m| !episodes.contains_key(m))
        .copied()
        .collect();
    let emit: Vec<MachineId> = episodes
        .iter()
        .filter(|(m, e)| {
            removable.contains(m) && !e.emitted && now.saturating_sub(e.since) >= idle_after
        })
        .map(|(m, _)| *m)
        .collect();
    let mut out = Vec::new();
    for (machines, op) in [
        (close, EpisodeOp::Close),
        (open, EpisodeOp::Open),
        (emit, EpisodeOp::Emit),
    ] {
        if !machines.is_empty() {
            out.push(Command::IdleEpisode { machines, op });
        }
    }
    out
}

// ───────────────────────────── leader tasks ─────────────────────────────

/// A pass at least this often, and more often when the timings are short (tests).
fn period(shortest: Duration, cap: Duration) -> Duration {
    (shortest / 4).clamp(Duration::from_millis(100), cap)
}

async fn propose_logged(ctx: &LeaderContext, task: &str, commands: Vec<Command>) -> Result<()> {
    for command in commands {
        match ctx.propose(command).await? {
            Ok(_) => {}
            // Stale snapshot or lost race: reconsidered next pass.
            Err(e) => tracing::debug!(task, "proposal rejected: {e}"),
        }
    }
    Ok(())
}

/// Leader task proposing shortage episodes (`capacity.needed`).
#[derive(Default)]
pub struct CapacityTask {
    /// No pod waited for room.
    quiet: super::Quiet,
}

#[async_trait::async_trait]
impl LeaderTask for CapacityTask {
    fn name(&self) -> &'static str {
        "capacity"
    }
    fn interval(&self, cfg: &crate::NodeConfig) -> Duration {
        period(
            cfg.capacity_grace.min(cfg.capacity_repeat),
            Duration::from_secs(2),
        )
    }
    fn wake_on_commit(&self) -> Option<crate::state::DispatchWake> {
        Some(crate::state::DispatchWake::Placement)
    }
    fn wake_spacing(&self, _pass: Duration) -> Duration {
        Duration::from_secs(1)
    }
    /// Writes this node's timings for the keys `cluster_config` does not hold yet, so they
    /// survive leader changes.
    async fn start_term(&mut self, ctx: &LeaderContext) -> Result<()> {
        let state = ctx.state.clone();
        let missing = tokio::task::spawn_blocking(move || {
            state.read(|c| {
                let mut out = Vec::new();
                for key in TIMING_KEYS {
                    if committed_ms(c, key)?.is_none() {
                        out.push(key);
                    }
                }
                Ok(out)
            })
        })
        .await
        .map_err(Error::internal)??;
        for key in missing {
            let value = node_value(&ctx.cfg, key);
            if value <= 0 {
                continue;
            }
            let command = Command::SetClusterConfig {
                key: key.to_string(),
                value: json!(value),
            };
            if let Err(e) = ctx.propose(command).await? {
                tracing::debug!(key, "timing not recorded: {e}");
            }
        }
        Ok(())
    }
    async fn tick(&mut self, ctx: &LeaderContext) -> Result<()> {
        let state = ctx.state.clone();
        let cfg = ctx.cfg.clone();
        let mut quiet = self.quiet.clone();
        let work = move || -> Result<(Vec<Command>, super::Quiet)> {
            let now = now_ms();
            let snap = state.snapshot()?;
            let open = state.open_shortages()?;
            let mut pending = Vec::new();
            if !quiet.covers(&snap) {
                pending = pending_pods(&snap, &state.handler_jobs()?);
                if pending.is_empty() {
                    quiet.note(&snap);
                }
            }
            let bounds = state.machine_bounds()?;
            if pending.is_empty() && open.is_empty() && bounds.is_none_or(|b| b.min == 0) {
                return Ok((Vec::new(), quiet));
            }
            let joining = state.joining_invites(now)?;
            let t = state.capacity_timings(&cfg)?;
            let commands = shortage_pass(&snap, &open, &pending, joining, bounds.as_ref(), &t, now);
            Ok((commands, quiet))
        };
        let (commands, quiet) = crate::scheduler::placement_work(work).await??;
        self.quiet = quiet;
        propose_logged(ctx, "capacity", commands).await
    }
}

/// Leader task proposing idle episodes (`machine.idle`, `Machine.idle_since`).
#[derive(Default)]
pub struct IdleTask;

#[async_trait::async_trait]
impl LeaderTask for IdleTask {
    fn name(&self) -> &'static str {
        "idle"
    }
    fn interval(&self, cfg: &crate::NodeConfig) -> Duration {
        period(cfg.idle_after, Duration::from_secs(5))
    }
    fn wake_on_commit(&self) -> Option<crate::state::DispatchWake> {
        Some(crate::state::DispatchWake::Placement)
    }
    fn wake_spacing(&self, _pass: Duration) -> Duration {
        Duration::from_secs(1)
    }
    async fn tick(&mut self, ctx: &LeaderContext) -> Result<()> {
        let state = ctx.state.clone();
        let cfg = ctx.cfg.clone();
        let membership = ctx.raft.membership();
        let commands = crate::scheduler::placement_work(move || -> Result<Vec<Command>> {
            let now = now_ms();
            let snap = state.snapshot()?;
            let episodes = state.idle_episodes()?;
            let mut candidates = BTreeSet::new();
            for m in &snap.machines {
                if m.eligible()
                    && (!snap.zones.enabled()
                        || !crate::proxy::is_ingress(m) && snap.zones.allows(m, false))
                    && !snap.controllers.contains(&m.id)
                    && !membership.voters.contains(&m.id)
                    && !state.holds_local_persistent(m.id)?
                {
                    candidates.insert(m.id);
                }
            }
            if candidates.is_empty() && episodes.is_empty() {
                return Ok(Vec::new());
            }
            let t = state.capacity_timings(&cfg)?;
            let min = state.machine_bounds()?.map_or(0, |b| b.min);
            Ok(idle_pass(
                &snap,
                &candidates,
                &episodes,
                t.idle_after,
                min,
                now,
            ))
        })
        .await??;
        propose_logged(ctx, "idle", commands).await
    }
}
