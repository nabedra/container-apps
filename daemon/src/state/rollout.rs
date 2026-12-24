//! Owner: P3 (app runtime). The committed side of rollouts and pod status:
//!
//! - `SetRolloutState`: the `rollout_state` row of a failed generation (change-map 2.2); the
//!   other deployment states are derived on read (`deploy::target_status`).
//! - `RecordPodDetail`: what a machine last said about one pod (`pod_detail`): its status and
//!   message (a pull failure, an exit code, a failing liveness check), when it became ready
//!   and since when it has been waiting, and how often its container exited. The rollout
//!   reads it for the 10-second healthy hold and the 10-minute rule; `apps.pods`,
//!   `apps.status` and the deployment show its message.
//! - The public pod id and the v2 payloads of `pod.*` and `app.*` events (v2.md §12).

use super::apply::Ctx;
use super::db;
use super::deploy::MAIN_POD;
use super::rows::Rows;
use super::trial::{Trial, TrialKey};
use crate::Error;
use crate::types::*;
use rusqlite::{Connection, OptionalExtension, params};
use std::collections::{BTreeMap, BTreeSet};

/// A new pod passes its readiness check and stays healthy this long before an old pod goes
/// (plans/1.1.0/cluster/app.md "Rollouts" 1).
pub const HEALTHY_HOLD_MS: Millis = 10_000;
/// A rollout whose new pods are not healthy this long after they were placed fails (rule 4).
pub const PROGRESS_DEADLINE_MS: Millis = 10 * 60_000;
/// Exits of a new pod's container before it was ever healthy that count as a crash loop.
pub const CRASH_LOOP_EXITS: u32 = 3;

const EXIT_PREFIX: &str = "container exited with code ";

/// The message of a pod's container exit, as the machine reports it (`Failed`).
pub fn exit_message(code: Option<i64>, times: u32) -> String {
    let code = code.map_or_else(|| "unknown".to_string(), |c| c.to_string());
    if times > 1 {
        format!("{EXIT_PREFIX}{code} ({times} exits)")
    } else {
        format!("{EXIT_PREFIX}{code}")
    }
}

/// The exit code in an [`exit_message`].
pub fn exit_code(message: &str) -> Option<i64> {
    let rest = message.strip_prefix(EXIT_PREFIX)?;
    rest.split(' ').next()?.parse().ok()
}

/// Docker saw the container exit but could not read the code. Match only
/// messages made by exit_report, including its optional OOM and exit count.
fn unknown_exit(message: &str) -> bool {
    let Some(rest) = message.strip_prefix(EXIT_PREFIX) else {
        return false;
    };
    let Some(rest) = rest.strip_prefix("unknown") else {
        return false;
    };
    let rest = rest
        .strip_prefix(" (OOM-killed: out of memory)")
        .unwrap_or(rest);
    rest.is_empty()
        || rest
            .strip_prefix(" (")
            .and_then(|n| n.strip_suffix(" exits)"))
            .and_then(|n| n.parse::<u32>().ok())
            .is_some_and(|n| n > 1)
}

/// A job attempt (`app/<job>.<run>/<attempt>`): a cron or handler run, not an app pod.
pub fn is_run(instance: &InstanceId) -> bool {
    instance.pod.contains('.')
}

/// The public pod id (v2.md §1, opaque): `<app>:<slot>:<allocated_at>` for an app's pod
/// (`api:0:4711`), `<app>:<pod>-<n>:<allocated_at>` for a pod of a 1.0.0 blueprint app, and
/// `<app>:<job>.<run>:<attempt>` for a run's attempt. The allocation's log index makes every
/// placement of a slot a distinct pod.
pub fn pod_id(instance: &InstanceId, allocated_at: LogIndex) -> String {
    let i = instance;
    if is_run(i) {
        format!("{}:{}:{}", i.app, i.pod, i.ordinal)
    } else if i.pod == MAIN_POD {
        format!("{}:{}:{allocated_at}", i.app, i.ordinal)
    } else {
        format!("{}:{}-{}:{allocated_at}", i.app, i.pod, i.ordinal)
    }
}

/// The start of the message of a health watcher's report about a pod whose container runs but
/// which is not ready: its readiness check has not passed (yet), or it was pulled from
/// traffic. The machine reports it as `Starting`, which commits as not ready; the pod's status
/// is `running` (v2.md §9: container up, ready probe not passing), while a `Starting` report
/// without it is the container being created and started (`starting`).
pub const UP_PREFIX: &str = "container running";

/// The message of a report about a pod whose container runs and which is not ready (see
/// [`UP_PREFIX`]), with the reason.
pub fn up_message(reason: &str) -> String {
    format!("{UP_PREFIX}: {reason}")
}

/// The pod status name (`Pod.status`, v2.md §9) of a machine's report.
fn status_name(s: InstanceStatus, message: Option<&str>) -> &'static str {
    match s {
        InstanceStatus::Pending | InstanceStatus::Scheduled => "pending",
        InstanceStatus::PullingImage => "pulling",
        InstanceStatus::Starting if message.is_some_and(|m| m.starts_with(UP_PREFIX)) => "running",
        InstanceStatus::Starting => "starting",
        InstanceStatus::Running => "running",
        InstanceStatus::Ready => "ready",
        InstanceStatus::Draining | InstanceStatus::Stopping => "draining",
        InstanceStatus::Stopped => "stopped",
        InstanceStatus::Failed => "failed",
        InstanceStatus::Unknown => "unknown",
    }
}

/// What the cluster knows about one placed pod beyond its allocation row.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct PodDetail {
    /// When it was placed (ms).
    pub created_at: Millis,
    /// The last reported status name (`Pod.status`), if any report came.
    pub status: Option<String>,
    /// The last reported reason (a pull failure, an exit, a failing check); never a secret.
    pub message: Option<String>,
    /// Since when it is not ready (placement, or when it last stopped being ready).
    pub waiting_since: Millis,
    /// Since when it is ready, while it is.
    pub ready_since: Option<Millis>,
    /// It has been ready for [`HEALTHY_HOLD_MS`] at least once.
    pub settled: bool,
    /// How often its container exited.
    pub exits: u32,
}

impl PodDetail {
    /// Ready and healthy for the hold at `now` (unknown counts as held: a 1.0.0 row).
    pub fn held(detail: Option<&PodDetail>, now: Millis) -> bool {
        detail.is_none_or(|d| {
            d.ready_since
                .is_some_and(|t| now.saturating_sub(t) >= HEALTHY_HOLD_MS)
        })
    }
}

const DETAIL_COLS: &str = "instance, generation, allocated_at, created_at, status, message, \
     waiting_since, ready_since, settled, exits";

/// One copy: (instance, generation, allocated_at), the allocation's key.
pub type DetailKey = (InstanceId, u64, LogIndex);

/// The [`DetailKey`] of an allocation.
pub fn detail_key(a: &AllocationRecord) -> DetailKey {
    (a.instance.clone(), a.generation, a.allocated_at)
}

/// `state_meta`: a slot with a persistent volume lost its old pod to a rollout and has no new one
/// yet. Rows of 1.2.5: none is written while an older daemon may be in the cluster.
const REPLACED: &str = "replaced/";

/// The slot's old pod is gone before its replacement is placed, so [`hold_traffic`] learns from
/// this that the next pod is one, also in the last slot, when no other old pod is left.
pub(super) fn mark_replaced(ctx: &Ctx<'_>, instance: &InstanceId) -> crate::Result<()> {
    db::meta_set(ctx.c, &format!("{REPLACED}{instance}"), 1)
}

/// Run once per entry, after its command: drops the mark of a slot that has its new pod or wants
/// none any more (its app was stopped, removed or scaled down).
pub(super) fn forget_replaced(ctx: &Ctx<'_>) -> crate::Result<()> {
    let marked: Vec<String> = ctx
        .c
        .prepare_cached(
            "SELECT key FROM state_meta WHERE key >= 'replaced/' AND key < 'replaced0'",
        )?
        .query_map([], |r| r.get(0))?
        .collect::<rusqlite::Result<_>>()?;
    for key in marked {
        if let Some(Ok(i)) = key.strip_prefix(REPLACED).map(str::parse::<InstanceId>)
            && waits_for_replacement(ctx.c, &i)?
        {
            continue;
        }
        ctx.c
            .execute("DELETE FROM state_meta WHERE key = ?1", [key])?;
    }
    Ok(())
}

fn waits_for_replacement(c: &Connection, i: &InstanceId) -> crate::Result<bool> {
    let app = db::get_typed::<App>(c, Kind::App, "", &i.app)?;
    let pod = db::get_typed::<Pod>(c, Kind::Pod, &i.app, &i.pod)?;
    Ok(app.is_some_and(|(app, _)| !app.stopped)
        && pod.is_some_and(|(pod, _)| !pod.stopped && i.ordinal < pod.replicas)
        && !db::allocs_of_instance(c, i)?
            .iter()
            .any(|a| a.state == AllocationState::Active))
}

/// Marks a replacement while old allocations of this routed pod are still present, or in a slot
/// that lost its old one to the rollout ([`mark_replaced`]).
/// The hold then belongs to the new allocation, even if those old copies disappear.
pub(crate) fn hold_traffic(
    ctx: &Ctx<'_>,
    instance: &InstanceId,
    generation: u64,
) -> crate::Result<()> {
    ctx.c.execute(
        "INSERT INTO rollout_traffic_hold (instance, generation, allocated_at)
         SELECT ?1, ?2, ?3
         WHERE (EXISTS (SELECT 1 FROM allocation
                        WHERE instance >= ?4 AND instance < ?5 AND generation < ?2)
                OR EXISTS (SELECT 1 FROM rollout_traffic_hold
                           WHERE instance >= ?4 AND instance < ?5 AND generation = ?2)
                OR EXISTS (SELECT 1 FROM state_meta WHERE key = ?8))
         AND EXISTS (SELECT 1 FROM resource
                     WHERE kind = 'route'
                       AND (app = ?6 OR (app = '' AND json_extract(spec, '$.app') = ?6))
                       AND instr(json_extract(spec, '$.target'), ?7) = 1)",
        params![
            instance.to_string(),
            db::i(generation),
            db::i(ctx.idx),
            format!("{}/{}/", instance.app, instance.pod),
            format!("{}/{}0", instance.app, instance.pod),
            instance.app,
            format!("{}:", instance.pod),
            format!("{REPLACED}{instance}"),
        ],
    )?;
    Ok(())
}

pub(super) fn traffic_holds(
    c: &Connection,
    clause: &str,
    p: &[&dyn rusqlite::ToSql],
) -> crate::Result<BTreeMap<DetailKey, Millis>> {
    let mut query = c.prepare_cached(&format!(
        "SELECT instance, generation, allocated_at, reachable_since FROM rollout_traffic_hold {clause}"
    ))?;
    let mut rows = query.query(p)?;
    let mut out = BTreeMap::new();
    while let Some(row) = rows.next()? {
        let instance: String = row.get(0)?;
        let instance = instance
            .parse()
            .map_err(|_| Error::internal("bad rollout instance"))?;
        out.insert(
            (instance, db::u(row.get(1)?), db::u(row.get(2)?)),
            row.get(3)?,
        );
    }
    Ok(out)
}

pub(crate) fn restart_traffic_holds(ctx: &Ctx<'_>, machine: MachineId) -> crate::Result<()> {
    ctx.c.execute(
        "UPDATE rollout_traffic_hold SET reachable_since = ?2
         WHERE (instance, generation, allocated_at) IN (
             SELECT instance, generation, allocated_at FROM allocation WHERE machine = ?1)",
        params![machine.to_string(), ctx.at],
    )?;
    Ok(())
}

pub(crate) fn promote_traffic(
    ctx: &Ctx<'_>,
    instance: &InstanceId,
    generation: u64,
    allocated_at: LogIndex,
) -> Response {
    let changed = ctx.c.execute(
        "DELETE FROM rollout_traffic_hold AS h
         WHERE h.instance = ?1 AND h.generation = ?2 AND h.allocated_at = ?3
           AND h.reachable_since <= ?4
           AND EXISTS (
               SELECT 1 FROM allocation a
                 JOIN pod_detail d USING (instance, generation, allocated_at)
                 JOIN machine m ON m.id = a.machine
               WHERE a.instance = h.instance AND a.generation = h.generation
                 AND a.allocated_at = h.allocated_at
                 AND a.state = 'active' AND a.status = 'ready'
                 AND m.joined = 1 AND m.reachable = 1 AND d.ready_since <= ?4)",
        params![
            instance.to_string(),
            db::i(generation),
            db::i(allocated_at),
            ctx.at.saturating_sub(HEALTHY_HOLD_MS),
        ],
    )?;
    if changed == 0 {
        return Ok(Outcome::Ignored);
    }
    super::route_receipts::target_changed(ctx, &instance.app, &instance.pod)?;
    Ok(Outcome::Done)
}

pub(crate) fn traffic_held(c: &Connection, allocation: &AllocationRecord) -> crate::Result<bool> {
    Ok(c.prepare_cached(
        "SELECT EXISTS(SELECT 1 FROM rollout_traffic_hold
                       WHERE instance = ?1 AND generation = ?2 AND allocated_at = ?3)",
    )?
    .query_row(
        params![
            allocation.instance.to_string(),
            db::i(allocation.generation),
            db::i(allocation.allocated_at),
        ],
        |r| r.get(0),
    )?)
}

fn detail_from_row(r: &rusqlite::Row<'_>) -> rusqlite::Result<(String, i64, i64, PodDetail)> {
    Ok((
        r.get(0)?,
        r.get(1)?,
        r.get(2)?,
        PodDetail {
            created_at: r.get(3)?,
            status: r.get(4)?,
            message: r.get(5)?,
            waiting_since: r.get(6)?,
            ready_since: r.get(7)?,
            settled: r.get::<_, i64>(8)? != 0,
            exits: u32::try_from(r.get::<_, i64>(9)?).unwrap_or(u32::MAX),
        },
    ))
}

pub(super) fn details_where(
    c: &Connection,
    clause: &str,
    p: &[&dyn rusqlite::ToSql],
) -> crate::Result<BTreeMap<DetailKey, PodDetail>> {
    let mut st = c.prepare_cached(&format!("SELECT {DETAIL_COLS} FROM pod_detail {clause}"))?;
    let rows = st.query_map(p, detail_from_row)?;
    let mut out = BTreeMap::new();
    for row in rows {
        let (instance, generation, allocated_at, d) = row?;
        if let Ok(i) = instance.parse::<InstanceId>() {
            out.insert((i, db::u(generation), db::u(allocated_at)), d);
        }
    }
    Ok(out)
}

/// The detail of the newest copy of (instance, generation): a run's attempt has one copy;
/// for an app pod's own copy use [`detail_at`].
pub fn detail(
    c: &Connection,
    instance: &InstanceId,
    generation: u64,
) -> crate::Result<Option<PodDetail>> {
    Ok(details_where(
        c,
        "WHERE instance = ?1 AND generation = ?2",
        &[&instance.to_string(), &db::i(generation)],
    )?
    .into_values()
    .next_back())
}

/// The detail of one allocation (one copy).
pub fn detail_at(
    c: &Connection,
    instance: &InstanceId,
    generation: u64,
    allocated_at: LogIndex,
) -> crate::Result<Option<PodDetail>> {
    Ok(details_where(
        c,
        "WHERE instance = ?1 AND generation = ?2 AND allocated_at = ?3",
        &[
            &instance.to_string(),
            &db::i(generation),
            &db::i(allocated_at),
        ],
    )?
    .into_values()
    .next())
}

/// The details of an app's pods (`app/` prefix, the same exact range as
/// `db::allocs_with_prefix`).
pub fn details_of_app(c: &Connection, app: &str) -> crate::Result<BTreeMap<DetailKey, PodDetail>> {
    let (start, end) = (format!("{app}/"), format!("{app}0"));
    details_where(c, "WHERE instance >= ?1 AND instance < ?2", &[&start, &end])
}

/// The details of every pod.
pub fn all_details(c: &Connection) -> crate::Result<BTreeMap<DetailKey, PodDetail>> {
    details_where(c, "", &[])
}

/// Capture the ports and resource limits of the template that owns this copy.
/// [`allocated`] (the hook of `alloc::insert_alloc`) calls this when a pod is placed.
pub(super) fn pin_allocation(
    c: &Connection,
    instance: &InstanceId,
    generation: u64,
    allocated_at: LogIndex,
) -> crate::Result<()> {
    // Pin limits to the allocation. A rollout may already have changed the desired template.
    let template = if let Some((job, run)) = instance.pod.split_once('.') {
        super::jobs::attempt_job(c, &instance.app, job, run)?.and_then(|j| j.resources)
    } else {
        let pod = db::get_typed::<Pod>(c, Kind::Pod, &instance.app, &instance.pod)?.map(|(p, _)| p);
        if let Some(p) = &pod {
            c.execute(
                "INSERT OR REPLACE INTO allocation_ports VALUES (?1,?2,?3,?4)",
                params![
                    instance.to_string(),
                    db::i(generation),
                    db::i(allocated_at),
                    serde_json::to_string(&p.ports)?
                ],
            )?;
        }
        pod.and_then(|p| p.resources)
    };
    let caps = crate::v2::wire::PodResources::from_template(template.as_ref());
    c.execute(
        "INSERT OR REPLACE INTO allocation_limits VALUES (?1,?2,?3,?4,?5)",
        params![
            instance.to_string(),
            db::i(generation),
            db::i(allocated_at),
            caps.max_cpu,
            db::i(caps.max_memory)
        ],
    )?;
    Ok(())
}

/// Hook of `alloc::insert_alloc`: a placed pod starts waiting now.
pub(crate) fn allocated(
    ctx: &Ctx<'_>,
    instance: &InstanceId,
    generation: u64,
    allocated_at: LogIndex,
) -> crate::Result<()> {
    pin_allocation(ctx.c, instance, generation, allocated_at)?;
    ctx.c.execute(
        "INSERT OR REPLACE INTO pod_detail (instance, generation, allocated_at, created_at,
         waiting_since) VALUES (?1, ?2, ?3, ?4, ?4)",
        params![
            instance.to_string(),
            db::i(generation),
            db::i(allocated_at),
            ctx.at
        ],
    )?;
    Ok(())
}

/// `RecordPodDetail`: a machine's report about the current allocation of one pod (the same
/// staleness rule as `RecordStatus`). Applied before the report's `RecordStatus`, so the
/// `pod.failed` event that one emits carries this message.
pub(crate) fn record_detail(
    ctx: &Ctx<'_>,
    instance: &InstanceId,
    generation: u64,
    machine: MachineId,
    allocated_at: LogIndex,
    status: InstanceStatus,
    message: Option<&str>,
) -> Response {
    let Some(a) = db::get_alloc_at(ctx.c, instance, generation, allocated_at)? else {
        return Ok(Outcome::Ignored);
    };
    if a.state != AllocationState::Active || a.machine != machine {
        return Ok(Outcome::Ignored);
    }
    let old = detail_at(ctx.c, instance, generation, allocated_at)?.unwrap_or(PodDetail {
        created_at: ctx.at,
        waiting_since: ctx.at,
        ..PodDetail::default()
    });
    let ready = matches!(status, InstanceStatus::Ready | InstanceStatus::Running);
    let mut next = old.clone();
    next.status = Some(status_name(status, message).to_string());
    // A secret never reaches a report's message (the machine writes it); bound its size.
    next.message = if ready {
        None
    } else {
        message.map(|m| m.chars().take(1024).collect())
    };
    if ready {
        next.ready_since = old.ready_since.or(Some(ctx.at));
    } else if let Some(since) = old.ready_since {
        next.ready_since = None;
        next.waiting_since = ctx.at;
        next.settled |= ctx.at.saturating_sub(since) >= HEALTHY_HOLD_MS;
    }
    if status == InstanceStatus::Failed
        && next
            .message
            .as_deref()
            .is_some_and(|m| exit_code(m).is_some())
        && next.message != old.message
    {
        next.exits = next.exits.saturating_add(1);
    }
    if next == old {
        return Ok(Outcome::Ignored);
    }
    // It was ready at some time: since then it has been waiting from another time on.
    let served = old.ready_since.is_some() || old.waiting_since != old.created_at;
    // Keep crash-loop accounting identical on mixed clusters. A ready
    // container exiting without a code still vetoes its own active trial.
    if served
        && let Some(message) = next.message.as_deref()
        && (next.exits > old.exits
            || (status == InstanceStatus::Failed
                && next.message != old.message
                && unknown_exit(message)))
    {
        super::trial::exited(ctx, &a, message)?;
    }
    ctx.c.execute(
        "INSERT OR REPLACE INTO pod_detail (instance, generation, allocated_at, created_at, status,
         message, waiting_since, ready_since, settled, exits)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10)",
        params![
            instance.to_string(),
            db::i(generation),
            db::i(allocated_at),
            next.created_at,
            next.status,
            next.message,
            next.waiting_since,
            next.ready_since,
            i64::from(next.settled),
            i64::from(next.exits)
        ],
    )?;
    Ok(Outcome::Done)
}

/// Of several active copies of one slot and generation that are all kept (a drain that ended
/// while it moved the slot: decision 24), the one that stays: a ready one first, then the
/// oldest. The others are retired; the slot keeps serving whenever any copy served.
pub fn keeper<'a>(
    copies: impl IntoIterator<Item = &'a AllocationRecord>,
) -> Option<&'a AllocationRecord> {
    copies
        .into_iter()
        .min_by_key(|a| (a.status != CommittedStatus::Ready, a.allocated_at))
}

/// `SetRolloutState`: `failed` records that the rollout of this generation stopped (the
/// rollout task's 10-minute and crash-loop rules); `cleared` drops the row of a pod that is
/// gone. Rows of earlier generations of the pod go with a new failure: a later deploy
/// supersedes them.
pub(crate) fn set_state(
    ctx: &Ctx<'_>,
    app: &str,
    pod: &str,
    generation: u64,
    state: &str,
    message: Option<&str>,
) -> Response {
    match state {
        "failed" => {
            let current: Option<String> = ctx
                .c
                .query_row(
                    "SELECT state FROM rollout_state WHERE app = ?1 AND pod = ?2 AND generation = ?3",
                    params![app, pod, db::i(generation)],
                    |r| r.get(0),
                )
                .optional()?;
            if current.as_deref() == Some("failed") {
                return Ok(Outcome::Ignored);
            }
            ctx.c.execute(
                "DELETE FROM rollout_state WHERE app = ?1 AND pod = ?2 AND generation < ?3",
                params![app, pod, db::i(generation)],
            )?;
            ctx.c.execute(
                "INSERT OR REPLACE INTO rollout_state (app, pod, generation, state, message, since)
                 VALUES (?1, ?2, ?3, 'failed', ?4, ?5)",
                params![app, pod, db::i(generation), message, ctx.at],
            )?;
            if super::trial::failed(ctx, app, pod, generation, message)? {
                super::lifecycle::trial_failed(ctx, app, message.unwrap_or_default())?;
            }
            Ok(Outcome::Done)
        }
        "cleared" => {
            let n = ctx.c.execute(
                "DELETE FROM rollout_state WHERE app = ?1 AND pod = ?2 AND generation = ?3",
                params![app, pod, db::i(generation)],
            )?;
            Ok(if n == 0 {
                Outcome::Ignored
            } else {
                Outcome::Done
            })
        }
        other => Err(Error::invalid(format!(
            "rollout state must be failed or cleared, not {other:?}"
        ))),
    }
}

/// Every `rollout_state` row: (app, pod, generation).
pub fn failed_rollouts(c: &Connection) -> crate::Result<BTreeSet<(String, String, u64)>> {
    let mut st =
        c.prepare_cached("SELECT app, pod, generation FROM rollout_state WHERE state = 'failed'")?;
    let rows = st.query_map([], |r| {
        Ok((
            r.get::<_, String>(0)?,
            r.get::<_, String>(1)?,
            r.get::<_, i64>(2)?,
        ))
    })?;
    let mut out = BTreeSet::new();
    for row in rows {
        let (app, pod, g) = row?;
        out.insert((app, pod, db::u(g)));
    }
    Ok(out)
}

/// The pods whose failure stopped a rollout, by the id their `rollout_state` message starts with
/// (`reconciler::rollout::plan` writes it: `pod <id> ...`).
pub(super) fn failed_pods(c: &Connection) -> crate::Result<BTreeSet<String>> {
    let mut st = c.prepare_cached(
        "SELECT message FROM rollout_state WHERE state = 'failed' AND message IS NOT NULL",
    )?;
    let rows = st.query_map([], |r| r.get::<_, String>(0))?;
    let mut out = BTreeSet::new();
    for message in rows {
        let message = message?;
        let id = message
            .strip_prefix("pod ")
            .and_then(|m| m.split(' ').next());
        out.extend(id.map(str::to_string));
    }
    Ok(out)
}

/// Why a generation of a pod is not ready yet, for a user to act on: the first placed pod of
/// it that is not ready and has a reported reason.
pub fn problem(
    c: &Connection,
    app: &str,
    pod: &str,
    generation: u64,
) -> crate::Result<Option<String>> {
    let allocs = db::allocs_with_prefix(c, &format!("{app}/{pod}/"))?;
    let details = details_of_app(c, app)?;
    Ok(allocs
        .iter()
        .filter(|a| {
            a.generation == generation
                && a.state == AllocationState::Active
                && a.status != CommittedStatus::Ready
        })
        .find_map(|a| {
            let m = details.get(&detail_key(a))?.message.as_deref()?;
            Some(format!("pod {}: {m}", pod_id(&a.instance, a.allocated_at)))
        }))
}

/// What the reconciler and the rollout task read beside the cluster snapshot.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct RolloutInputs {
    /// Failed rollouts: (app, pod, generation).
    pub failed: BTreeSet<(String, String, u64)>,
    /// The ids of the pods they failed for.
    pub failed_pods: BTreeSet<String>,
    /// Every pod's detail, by copy ([`detail_key`]).
    pub details: Rows<(DetailKey, PodDetail)>,
    /// Pending admission, with the most recent recovery time of the replacement's host.
    pub traffic_holds: Rows<(DetailKey, Millis)>,
    /// (1.2.6) New versions beside the version before, whether or not they get requests.
    pub trials: Rows<(TrialKey, Trial)>,
}

/// [`RolloutInputs`] from one read transaction.
pub fn inputs(c: &Connection) -> crate::Result<RolloutInputs> {
    Ok(RolloutInputs {
        failed: failed_rollouts(c)?,
        failed_pods: failed_pods(c)?,
        details: all_details(c)?.into_iter().collect(),
        traffic_holds: traffic_holds(c, "", &[])?.into_iter().collect(),
        trials: super::trial::trials(c, None)?.into(),
    })
}

/// `apps.status`: the app's current generation by the rules of v2.md §10.2; `None` when the
/// app is not declared.
pub fn app_status(c: &Connection, app: &str) -> crate::Result<Option<crate::v2::wire::AppStatus>> {
    let Some(decl) = super::deploy::load_decl(c, app)? else {
        return Ok(None);
    };
    let generation = db::get_resource(c, Kind::Pod, app, MAIN_POD)?
        .map(|r| r.generation)
        .unwrap_or(0);
    let target = DeploymentTarget {
        app: app.to_string(),
        incarnation: decl.incarnation,
        activation: None,
        generation,
    };
    Ok(Some(
        super::deploy::target_status(c, &target, crate::types::now_ms())?.0,
    ))
}

/// One placed pod as `apps.pods` shows it.
#[derive(Clone, Debug)]
pub struct PodRow {
    pub resources: crate::v2::wire::PodResources,
    pub alloc: AllocationRecord,
    pub detail: Option<PodDetail>,
    /// The digest-pinned reference it runs (`repository@sha256:...`).
    pub image: String,
}

/// `repository@digest` of an allocation, the repository from its pod's image. A run's
/// attempt (a cron or handler run) has no digest of its own: it runs its job row's image,
/// pinned when the cron or handler was deployed (what `machine::view` hands its machine).
fn pinned_image(c: &Connection, a: &AllocationRecord) -> crate::Result<String> {
    let digest = &a.digest.0;
    if digest.contains('@') {
        return Ok(digest.clone());
    }
    if let Some((job, run)) = a.instance.pod.split_once('.') {
        // COR-217: a cron run's attempt runs the image its run pinned.
        return Ok(super::jobs::attempt_job(c, &a.instance.app, job, run)?
            .map(|job| job.image)
            .unwrap_or_default());
    }
    Ok(
        match db::get_typed::<Pod>(c, Kind::Pod, &a.instance.app, &a.instance.pod)? {
            Some((pod, _)) => format!("{}@{digest}", crate::docker::repository(&pod.image)),
            None => digest.clone(),
        },
    )
}

fn allocation_resources(
    c: &Connection,
    a: &AllocationRecord,
) -> crate::Result<crate::v2::wire::PodResources> {
    let reserved_cpu = a.cpu_milli as f64 / 1000.;
    let reserved_memory = a.memory_bytes;
    let (max_cpu,max_memory):(f64,u64) = c.prepare_cached(
        "SELECT max_cpu,max_memory FROM allocation_limits WHERE instance=?1 AND generation=?2 AND allocated_at=?3")?
        .query_row(params![a.instance.to_string(),db::i(a.generation),db::i(a.allocated_at)],
            |r| Ok((r.get(0)?,r.get::<_,i64>(1)? as u64))).optional()?.unwrap_or((reserved_cpu,reserved_memory));
    Ok(crate::v2::wire::PodResources {
        reserved_cpu,
        reserved_memory,
        max_cpu: max_cpu.max(reserved_cpu),
        max_memory: max_memory.max(reserved_memory),
    })
}

/// An app's allocations (app pods and runs) with their details.
pub fn pods_of_app(c: &Connection, app: &str) -> crate::Result<Vec<PodRow>> {
    let mut details = details_of_app(c, app)?;
    db::allocs_with_prefix(c, &format!("{app}/"))?
        .into_iter()
        .map(|a| {
            Ok(PodRow {
                detail: details.remove(&detail_key(&a)),
                image: pinned_image(c, &a)?,
                resources: allocation_resources(c, &a)?,
                alloc: a,
            })
        })
        .collect()
}

/// Whether `apps.pods` lists the allocation of `instance` (one of [`pods_of_app`]): an app's
/// own pods and its handler runs' attempts; a cron run's attempt is listed by `machines.pods`
/// only (v2.md §9).
pub fn listed_by_app_pods(instance: &InstanceId) -> bool {
    !is_run(instance)
}

/// How many pods `apps.pods` of `app` lists (decision 54, COR-125): its allocations that
/// [`listed_by_app_pods`] keeps, plus the pods it should run that have no machine yet
/// (`AppStatus.pending_pods`, the pods `scheduler::unplaced` lists). `0` for an app that is
/// not declared (its list is `404`).
pub fn listed_pod_count(c: &Connection, app: &str) -> crate::Result<u64> {
    // A count needs neither a deployment verdict nor readiness, probes, machine
    // reachability or activation details. Use the same live replica count and
    // pending-slot rule as target_status, including terminating copies.
    let target = c
        .prepare_cached(
            "SELECT coalesce(p.generation, 0),
                CASE WHEN json_extract(a.spec, '$.stopped') OR json_extract(p.spec, '$.stopped')
                     THEN 0 ELSE coalesce(json_extract(p.spec, '$.replicas'), 0) END
         FROM app_decl d
         LEFT JOIN resource a ON a.kind='app' AND a.app='' AND a.name=d.app
         LEFT JOIN resource p ON p.kind='pod' AND p.app=d.app AND p.name=?2
         WHERE d.app=?1",
        )?
        .query_row(params![app, MAIN_POD], |r| {
            Ok((db::u(r.get(0)?), r.get::<_, u32>(1)?))
        })
        .optional()?;
    let Some((generation, wanted)) = target else {
        return Ok(0);
    };
    let mut allocs = db::allocs_with_prefix(c, &format!("{app}/"))?;
    let placed = allocs
        .iter()
        .filter(|a| listed_by_app_pods(&a.instance))
        .count() as u64;
    if wanted == 0 || placed == 0 {
        return Ok(placed + u64::from(wanted));
    }
    allocs.retain(|a| a.instance.pod == MAIN_POD);
    let stateful = if allocs.iter().any(|a| a.generation != generation) {
        match db::get_typed::<Pod>(c, Kind::Pod, app, MAIN_POD)? {
            Some((pod, _)) => super::alloc::is_stateful(c, app, &pod)?,
            None => false,
        }
    } else {
        false
    };
    let pending = super::deploy::pending_pods(&allocs, generation, wanted, stateful);
    Ok(placed.saturating_add(u64::from(pending)))
}

/// A machine's allocations with their details.
pub fn pods_of_machine(c: &Connection, machine: MachineId) -> crate::Result<Vec<PodRow>> {
    db::allocs_of_machine(c, machine)?
        .into_iter()
        .map(|a| {
            Ok(PodRow {
                detail: detail_at(c, &a.instance, a.generation, a.allocated_at)?,
                image: pinned_image(c, &a)?,
                resources: allocation_resources(c, &a)?,
                alloc: a,
            })
        })
        .collect()
}

/// Emits a `pod.*` event with its v2 payload (v2.md §12.2). Run attempts (cron and handler
/// runs) emit none: they have `run.*` events, and a handler-run pod's own event would start
/// handlers again (decision: no self-triggering loops).
pub(crate) fn pod_event(ctx: &Ctx<'_>, event: &str, a: &AllocationRecord) -> crate::Result<()> {
    if is_run(&a.instance) {
        return Ok(());
    }
    let mut data = serde_json::json!({
        "pod_id": pod_id(&a.instance, a.allocated_at),
        "app_id": a.instance.app,
        "machine_id": a.machine.to_string(),
        "generation": a.generation,
    });
    if event == event_type::POD_FAILED {
        let message =
            detail_at(ctx.c, &a.instance, a.generation, a.allocated_at)?.and_then(|d| d.message);
        data["exit_code"] = serde_json::json!(message.as_deref().and_then(exit_code));
        data["message"] = serde_json::json!(message);
    }
    ctx.event(event, data)?;
    Ok(())
}

/// The v2 payload of an `app.ready`, `app.degraded` or `app.stopped` event (v2.md §12.2).
pub(crate) fn app_event_data(
    c: &Connection,
    event: &str,
    app: &str,
) -> crate::Result<serde_json::Value> {
    if event == event_type::APP_STOPPED {
        return Ok(serde_json::json!({ "app_id": app }));
    }
    let pods = db::list_kind_app(c, Kind::Pod, app)?;
    let main = pods
        .iter()
        .find(|p| p.name == MAIN_POD)
        .or_else(|| pods.iter().max_by_key(|p| p.generation));
    let generation = main.map(|p| p.generation).unwrap_or(0);
    let mut desired: u64 = 0;
    let mut current: BTreeMap<&str, u64> = BTreeMap::new();
    for p in &pods {
        let replicas = db::typed::<Pod>(p).map(|x| x.replicas).unwrap_or(0);
        desired += u64::from(replicas);
        current.insert(p.name.as_str(), p.generation);
    }
    let ready = db::allocs_with_prefix(c, &format!("{app}/"))?
        .iter()
        .filter(|a| {
            !is_run(&a.instance)
                && a.state == AllocationState::Active
                && a.status == CommittedStatus::Ready
                && current.get(a.instance.pod.as_str()) == Some(&a.generation)
        })
        .count() as u64;
    if event == event_type::APP_READY {
        return Ok(serde_json::json!({
            "app_id": app, "generation": generation, "ready_pods": ready
        }));
    }
    let reason = match main {
        Some(p) => problem(c, app, &p.name, p.generation)?,
        None => None,
    };
    let message = match reason {
        Some(r) => format!("{ready} of {desired} pods ready; {r}"),
        None => format!("{ready} of {desired} pods ready"),
    };
    Ok(serde_json::json!({
        "app_id": app, "generation": generation, "ready_pods": ready,
        "desired_pods": desired, "message": message
    }))
}
