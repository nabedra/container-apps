//! (1.2.3) Label quotas (plan `plans/1.2.3/README.md`, "Spikes: `cluster.quotas`").
//!
//! A quota bounds what the apps and jobs whose labels hold one pair `(key, value)` may hold:
//! `cpu_milli` and `memory_bytes` count every placed pod at its `max_cpu` and `max_memory`
//! (which default to the reservation; a pod without a maximum fits in no limit on it, and one that
//! runs counts with all that its machine had when it was placed), `pods` counts the pods, and
//! (1.3.1) `reserved_cpu_milli` and `reserved_memory_bytes` count what they reserve, each pod with
//! the least of `state/least.rs`. A dimension left `NULL` is unlimited. The value [`ANY`] (`*`) is the
//! quota of every value of the key that has none of its own. Replicated in the `quota` table, the
//! two reserved ones beside it in `quota_reserved`: `SetQuota` and `RemoveQuota`.
//!
//! What a group holds comes from the allocations, never from usage rows: every allocation row
//! (from its placement until its confirmed stop deletes it, rollout extras, drain moves, cron
//! runs and handler runs included) of a workload whose current labels hold the pair. An
//! allocation belongs to a cron when its pod is `<job>.<run>` and a cron with that engine key
//! exists (the cron's labels count), otherwise to its app (the app's labels count), as usage
//! attributes it (`state::usage::attribution`). (1.3.1) While a version is tried in a slot with a
//! disk, the version before may come back: until then the slot holds at least what that one had
//! (`disk_slot.kept`, [`Own`]).
//!
//! Enforcement: the scheduler and the job pass place no pod that would take a group over a
//! limit ([`QuotaBook`], from the snapshot, with the pods of the same pass added as they are
//! placed), and `apply` re-checks every new allocation ([`check`]), so a racing placement is
//! rejected. A pod a quota holds back stays pending; its reason names the group
//! ([`over_reason`]). Lowering a quota stops nothing. Workloads without the key are not limited.

use super::apply::Ctx;
use super::db;
use super::least::at_least;
use super::rows::Rows;
use crate::error::{Error, Result};
use crate::types::*;
use rusqlite::{Connection, OptionalExtension, params};
use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::sync::Arc;

/// The label value of the quota of every value of a key without its own.
pub const ANY: &str = "*";

/// The limits of one quota; `None` is unlimited.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct Limits {
    pub cpu_milli: Option<u64>,
    pub memory_bytes: Option<u64>,
    pub pods: Option<u64>,
    pub reserved_cpu_milli: Option<u64>,
    pub reserved_memory_bytes: Option<u64>,
}

impl Limits {
    /// Whether it has a limit that controllers before 1.3.1 don't know.
    pub(crate) fn on_reserved(&self) -> bool {
        self.reserved_cpu_milli.is_some() || self.reserved_memory_bytes.is_some()
    }
}

/// What a group holds (or what one more pod adds, with `pods` 1). `reserved_*` count each pod
/// with [`at_least`].
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct Held {
    pub pods: u64,
    pub reserved_cpu_milli: u64,
    pub max_cpu_milli: u64,
    pub reserved_memory: u64,
    pub max_memory: u64,
}

impl Held {
    fn add(&mut self, other: &Held) {
        self.pods = self.pods.saturating_add(other.pods);
        self.reserved_cpu_milli = self
            .reserved_cpu_milli
            .saturating_add(other.reserved_cpu_milli);
        self.max_cpu_milli = self.max_cpu_milli.saturating_add(other.max_cpu_milli);
        self.reserved_memory = self.reserved_memory.saturating_add(other.reserved_memory);
        self.max_memory = self.max_memory.saturating_add(other.max_memory);
    }

    fn subtract(&mut self, other: &Held) {
        self.pods = self.pods.saturating_sub(other.pods);
        self.reserved_cpu_milli = self
            .reserved_cpu_milli
            .saturating_sub(other.reserved_cpu_milli);
        self.max_cpu_milli = self.max_cpu_milli.saturating_sub(other.max_cpu_milli);
        self.reserved_memory = self.reserved_memory.saturating_sub(other.reserved_memory);
        self.max_memory = self.max_memory.saturating_sub(other.max_memory);
    }

    fn most(&self, other: &Held) -> Held {
        Held {
            pods: self.pods.max(other.pods),
            reserved_cpu_milli: self.reserved_cpu_milli.max(other.reserved_cpu_milli),
            max_cpu_milli: self.max_cpu_milli.max(other.max_cpu_milli),
            reserved_memory: self.reserved_memory.max(other.reserved_memory),
            max_memory: self.max_memory.max(other.max_memory),
        }
    }
}

/// (1.3.1) What one instance holds in the groups of its workload.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
struct Own {
    /// Its allocations.
    pods: Held,
    /// What is kept for the version before while another one is tried in its slot.
    kept: Held,
}

impl Own {
    fn held(&self) -> Held {
        self.pods.most(&self.kept)
    }

    /// What of it the next pod may take without the group holding more.
    fn free(&self) -> Held {
        let mut free = self.kept;
        free.subtract(&self.pods);
        free
    }

    /// Once its pod has stopped for another version, and its place is kept.
    fn replaced(self) -> Own {
        Own {
            pods: Held::default(),
            kept: self.pods,
        }
    }
}

/// What one more pod of a template with `resources` adds to a group: one pod, its reservation,
/// and its `max_cpu` and `max_memory` (each at least the reservation), as `apply` pins them
/// (`rollout::pin_allocation`) and `apps.pods` shows them. A pod without a maximum (1.3.1) needs
/// `u64::MAX`, which no limit has room for.
pub(crate) fn need(resources: Option<&Resources>) -> Held {
    let reserved = super::alloc::resources_quantity(resources).unwrap_or_default();
    let caps = crate::contract::wire::PodResources::from_template(resources);
    let max_cpu = (!caps.unlimited_cpu).then(|| cpu_milli(caps.max_cpu));
    let max_memory = (!caps.unlimited_memory).then_some(caps.max_memory);
    pod_held(
        reserved,
        max_cpu.unwrap_or(u64::MAX),
        max_memory.unwrap_or(u64::MAX),
    )
}

/// What one pod holds that reserves `q` and may take `max_cpu` and `max_memory`.
fn pod_held(q: Quantity, max_cpu: u64, max_memory: u64) -> Held {
    let counted = at_least(q);
    Held {
        pods: 1,
        reserved_cpu_milli: counted.cpu_milli,
        max_cpu_milli: max_cpu.max(q.cpu_milli),
        reserved_memory: counted.memory_bytes,
        max_memory: max_memory.max(q.memory_bytes),
    }
}

/// What one allocation row holds: its reservation and its pinned limits
/// (`allocation_limits`, each at least the reservation; the reservation when none is pinned).
fn row_held(cpu: i64, memory: i64, max_cpu: Option<f64>, max_memory: Option<i64>) -> Held {
    let reserved = Quantity {
        cpu_milli: db::u(cpu),
        memory_bytes: db::u(memory),
        ..Default::default()
    };
    pod_held(
        reserved,
        max_cpu.map_or(0, |m| cpu_milli(m.abs())),
        max_memory.map_or(0, i64::unsigned_abs),
    )
}

/// [`over_reason`] for a pod whose instance has `free` of what the group holds ([`Own::free`]). It
/// may take that in any case, also in a group that is over its quota.
fn over_beyond(
    key: &str,
    value: &str,
    limits: &Limits,
    held: &Held,
    need: &Held,
    free: &Held,
) -> Option<String> {
    let beyond =
        |limit: Option<u64>, need: u64, free: u64| limit.filter(|_| free == 0 || need > free);
    let limits = Limits {
        cpu_milli: beyond(limits.cpu_milli, need.max_cpu_milli, free.max_cpu_milli),
        memory_bytes: beyond(limits.memory_bytes, need.max_memory, free.max_memory),
        pods: beyond(limits.pods, need.pods, free.pods),
        reserved_cpu_milli: beyond(
            limits.reserved_cpu_milli,
            need.reserved_cpu_milli,
            free.reserved_cpu_milli,
        ),
        reserved_memory_bytes: beyond(
            limits.reserved_memory_bytes,
            need.reserved_memory,
            free.reserved_memory,
        ),
    };
    let mut others = *held;
    others.subtract(free);
    over_reason(key, value, &limits, &others, need)
}

/// `"1"`, `"7.5"`: cores of a millicore count.
fn cores(milli: u64) -> String {
    format!("{}", milli as f64 / 1000.0)
}

/// How the reason of a limit on the maximum ends for a pod that needs `n` of it ([`need`]).
fn needs(n: u64, shown: fn(u64) -> String, field: &str) -> String {
    if n == u64::MAX {
        return format!(
            ", which counts the maximum of each pod, and this pod has none: set {field}"
        );
    }
    format!(" and this pod needs {}", shown(n))
}

/// The text a pending pod's reason gains when one more pod `need` would take group
/// `key=value` (limits `limits`, holding `held`) over a limit; `None` when it fits. CPU first,
/// then memory, then both as reserved, then the pod count (plan and CONTRACT.md, "Quotas").
pub(crate) fn over_reason(
    key: &str,
    value: &str,
    limits: &Limits,
    held: &Held,
    need: &Held,
) -> Option<String> {
    let over =
        |limit: Option<u64>, held: u64, need: u64| limit.filter(|l| held.saturating_add(need) > *l);
    let cpu = |verb: &str, limit, held, need| {
        over(limit, held, need).map(|l| {
            format!(
                "{key}={value} {verb} {} of its quota of {} cores{}",
                cores(held),
                cores(l),
                needs(need, cores, "max_cpu")
            )
        })
    };
    let memory = |verb: &str, limit, held, need| {
        let size = crate::contract::units::canonical_size;
        over(limit, held, need).map(|l| {
            format!(
                "{key}={value} {verb} {} of its quota of {}{}",
                size(held),
                size(l),
                needs(need, size, "max_memory")
            )
        })
    };
    let pods = || {
        over(limits.pods, held.pods, need.pods)
            .map(|l| format!("{key}={value} holds {} of its quota of {l} pods", held.pods))
    };
    let (h, n) = (held, need);
    cpu("holds", limits.cpu_milli, h.max_cpu_milli, n.max_cpu_milli)
        .or_else(|| memory("holds", limits.memory_bytes, h.max_memory, n.max_memory))
        .or_else(|| {
            let limit = limits.reserved_cpu_milli;
            cpu(
                "reserves",
                limit,
                h.reserved_cpu_milli,
                n.reserved_cpu_milli,
            )
        })
        .or_else(|| {
            let limit = limits.reserved_memory_bytes;
            memory("reserves", limit, h.reserved_memory, n.reserved_memory)
        })
        .or_else(pods)
}

// ───────────────────────────── rows ─────────────────────────────

fn opt_u(v: Option<i64>) -> Option<u64> {
    v.map(db::u)
}

/// Every stored quota: its pair, then what [`limits_from_row`] reads.
const QUOTAS: &str = "SELECT label_key, label_value, q.cpu_milli, q.memory_bytes, q.pods, \
     r.cpu_milli, r.memory_bytes \
     FROM quota q LEFT JOIN quota_reserved r USING (label_key, label_value)";

fn limits_from_row(r: &rusqlite::Row<'_>) -> rusqlite::Result<Limits> {
    Ok(Limits {
        cpu_milli: opt_u(r.get(2)?),
        memory_bytes: opt_u(r.get(3)?),
        pods: opt_u(r.get(4)?),
        reserved_cpu_milli: opt_u(r.get(5)?),
        reserved_memory_bytes: opt_u(r.get(6)?),
    })
}

/// The quota of exactly `(key, value)` (`value` may be [`ANY`]).
pub(crate) fn get(c: &Connection, key: &str, value: &str) -> Result<Option<Limits>> {
    Ok(c.prepare_cached(&format!(
        "{QUOTAS} WHERE label_key = ?1 AND label_value = ?2"
    ))?
    .query_row(params![key, value], limits_from_row)
    .optional()?)
}

/// The limits in force for `value` of `key`: its own quota (`explicit`), else the [`ANY`] quota
/// of the key; `None` when neither exists.
pub(crate) fn in_force(c: &Connection, key: &str, value: &str) -> Result<Option<(Limits, bool)>> {
    if let Some(l) = get(c, key, value)? {
        return Ok(Some((l, true)));
    }
    Ok(get(c, key, ANY)?.map(|l| (l, false)))
}

/// One stored quota.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct QuotaRow {
    pub key: String,
    pub value: String,
    pub limits: Limits,
}

/// Quotas after the cursor `after` (key and value joined by `\u{1}`: neither holds a control
/// character; `""` for the first page), in (key, value) order, at most `limit`.
pub(crate) fn list(c: &Connection, after: &str, limit: u32) -> Result<Vec<QuotaRow>> {
    let (key, value) = after.split_once('\u{1}').unwrap_or((after, ""));
    let mut st = c.prepare_cached(&format!(
        "{QUOTAS}
         WHERE ?1 = '' OR label_key > ?1 OR (label_key = ?1 AND label_value > ?2)
         ORDER BY label_key, label_value LIMIT ?3"
    ))?;
    let rows = st.query_map(params![key, value, i64::from(limit)], |r| {
        Ok(QuotaRow {
            key: r.get(0)?,
            value: r.get(1)?,
            limits: limits_from_row(r)?,
        })
    })?;
    Ok(rows.collect::<rusqlite::Result<Vec<_>>>()?)
}

fn any_quota(c: &Connection) -> Result<bool> {
    Ok(c.prepare_cached("SELECT EXISTS(SELECT 1 FROM quota)")?
        .query_row([], |r| r.get(0))?)
}

/// A label pair as a quota names it: the key and value rules of every label;
/// `value` may be [`ANY`].
pub(crate) fn check_pair(key: &str, value: &str) -> Result<()> {
    let labels: Labels = [(key.to_string(), value.to_string())].into();
    crate::contract::validate::labels("selector", &labels).map(drop)
}

// ───────────────────────────── apply ─────────────────────────────

/// Refuses `limits` that a controller before 1.3.1 would apply without what they say of the
/// reservation. The API asks before it proposes `SetQuota`, so such a controller never gets one.
pub(crate) fn require(c: &Connection, limits: &Limits) -> Result<()> {
    if limits.on_reserved() && !super::least::begun(c)? {
        return Err(Error::conflict(
            "a quota with reserved_cpu_milli or reserved_memory_bytes needs nca 1.3.1 on every \
             machine: try again once the update of the cluster is over",
        ));
    }
    Ok(())
}

/// `SetQuota`: replaces the whole quota of `(key, value)`.
pub(crate) fn set(ctx: &Ctx<'_>, key: &str, value: &str, limits: &Limits) -> Response {
    check_pair(key, value)?;
    require(ctx.c, limits)?;
    let i = |v: Option<u64>| v.map(db::i);
    ctx.c.execute(
        "INSERT INTO quota (label_key, label_value, cpu_milli, memory_bytes, pods)
         VALUES (?1, ?2, ?3, ?4, ?5)
         ON CONFLICT(label_key, label_value) DO UPDATE SET cpu_milli = excluded.cpu_milli,
           memory_bytes = excluded.memory_bytes, pods = excluded.pods",
        params![
            key,
            value,
            i(limits.cpu_milli),
            i(limits.memory_bytes),
            i(limits.pods)
        ],
    )?;
    forget_reserved(ctx.c, key, value)?;
    if limits.on_reserved() {
        ctx.c.execute(
            "INSERT INTO quota_reserved (label_key, label_value, cpu_milli, memory_bytes)
             VALUES (?1, ?2, ?3, ?4)",
            params![
                key,
                value,
                i(limits.reserved_cpu_milli),
                i(limits.reserved_memory_bytes)
            ],
        )?;
    }
    Ok(Outcome::Done)
}

/// The row beside the one in `quota`, which every change writes too: the copy of the cluster in
/// memory watches that one.
fn forget_reserved(c: &Connection, key: &str, value: &str) -> Result<()> {
    c.execute(
        "DELETE FROM quota_reserved WHERE label_key = ?1 AND label_value = ?2",
        params![key, value],
    )?;
    Ok(())
}

/// `RemoveQuota`: `applied` is whether a quota was removed.
pub(crate) fn remove(ctx: &Ctx<'_>, key: &str, value: &str) -> Response {
    check_pair(key, value)?;
    let n = ctx.c.execute(
        "DELETE FROM quota WHERE label_key = ?1 AND label_value = ?2",
        params![key, value],
    )?;
    forget_reserved(ctx.c, key, value)?;
    Ok(Outcome::Applied { applied: n > 0 })
}

// ───────────────────────────── held, from the database ─────────────────────────────

/// The engine scope of a cron row of `decl`: its `app_id`, else `_crons` (its engine key is
/// `scope/id`, the app part of its runs' instances).
const CRON_SCOPE: &str = "COALESCE(json_extract(declared, '$.app_id'), '_crons')";

/// The key of a `decl` row, in SQL: its kind, [`CRON_SCOPE`] and ID, joined by `\u{1}`.
pub(super) const DECL_KEY: &str = "kind || char(1) || \
     COALESCE(json_extract(declared, '$.app_id'), '_crons') || char(1) || id";

/// The labels of `json` (a JSON object of strings, or `NULL`).
fn parse_labels(json: Option<String>) -> Labels {
    json.and_then(|s| serde_json::from_str(&s).ok())
        .unwrap_or_default()
}

/// The current labels of the workload allocation `i` belongs to: its cron's when its pod is a
/// run of a cron, else its app's; `None` when neither is declared.
fn workload_labels(c: &Connection, i: &InstanceId) -> Result<Option<Labels>> {
    if let Some((job, _)) = i.pod.split_once('.') {
        let cron: Option<Option<String>> = c
            .prepare_cached(&format!(
                "SELECT json_extract(declared, '$.labels') FROM decl
                 WHERE kind = 'cron' AND id = ?1 AND {CRON_SCOPE} = ?2"
            ))?
            .query_row(params![job, i.app], |r| r.get(0))
            .optional()?;
        if let Some(labels) = cron {
            return Ok(Some(parse_labels(labels)));
        }
    }
    let app: Option<Option<String>> = c
        .prepare_cached("SELECT json_extract(declared, '$.labels') FROM app_decl WHERE app = ?1")?
        .query_row([&i.app], |r| r.get(0))
        .optional()?;
    Ok(app.map(parse_labels))
}

fn is_cron(c: &Connection, scope: &str, job: &str) -> Result<bool> {
    Ok(c.prepare_cached(&format!(
        "SELECT EXISTS(SELECT 1 FROM decl WHERE kind = 'cron' AND id = ?1 AND {CRON_SCOPE} = ?2)"
    ))?
    .query_row(params![job, scope], |r| r.get(0))?)
}

const ROWS: &str = "SELECT a.instance, a.cpu_milli, a.memory_bytes, l.max_cpu, l.max_memory
     FROM allocation a LEFT JOIN allocation_limits l
       ON l.instance = a.instance AND l.generation = a.generation AND l.allocated_at = a.allocated_at";

/// What is kept for the slots, in the form of [`ROWS`].
const KEPT: &str = "SELECT instance, kept_cpu, kept_memory, kept_max_cpu, kept_max_memory
     FROM (SELECT *, app || '/' || pod || '/' || ordinal AS instance FROM disk_slot
           WHERE kept IS NOT NULL)";

fn read_row(r: &rusqlite::Row<'_>) -> rusqlite::Result<(String, Held)> {
    let held = row_held(r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?);
    Ok((r.get(0)?, held))
}

/// What each instance from `from` up to `to` holds ([`db::instances_of`]).
fn owns(c: &Connection, [from, to]: &[String; 2]) -> Result<BTreeMap<InstanceId, Own>> {
    let mut out: BTreeMap<InstanceId, Own> = BTreeMap::new();
    let mut st = c.prepare_cached(&format!(
        "{ROWS} WHERE a.instance >= ?1 AND a.instance < ?2"
    ))?;
    for row in st.query_map([from, to], read_row)? {
        let (instance, held) = row?;
        if let Ok(i) = instance.parse::<InstanceId>() {
            out.entry(i).or_default().pods.add(&held);
        }
    }
    let mut st = c.prepare_cached(&format!("{KEPT} WHERE instance >= ?1 AND instance < ?2"))?;
    for row in st.query_map([from, to], read_row)? {
        let (instance, held) = row?;
        if let Ok(i) = instance.parse::<InstanceId>() {
            out.entry(i).or_default().kept = held;
        }
    }
    Ok(out)
}

/// What group `key=value` holds now: every allocation of the apps and crons whose labels hold
/// the pair, and what is kept for their slots. A group of [`ANY`] holds nothing (no workload is in
/// the `*` group).
pub(crate) fn held(c: &Connection, key: &str, value: &str) -> Result<Held> {
    let mut out = Held::default();
    if value == ANY {
        return Ok(out);
    }
    // Label keys hold no quote (`check_pair`), so the path is well formed.
    let path = format!("$.labels.\"{key}\"");
    let mut boxes = c.prepare_cached(
        "SELECT cpu_milli,memory_bytes FROM sandbox_holding
         WHERE cpu_milli > 0 AND json_extract(labels,?1)=?2",
    )?;
    for row in boxes.query_map(params![format!("$.\"{key}\""), value], |r| {
        Ok(sandbox_held(db::u(r.get(0)?), db::u(r.get(1)?)))
    })? {
        out.add(&row?);
    }
    let apps: Vec<String> = c
        .prepare_cached("SELECT app FROM app_decl WHERE json_extract(declared, ?1) = ?2")?
        .query_map(params![path, value], |r| r.get(0))?
        .collect::<rusqlite::Result<_>>()?;
    let crons: Vec<(String, String)> = c
        .prepare_cached(&format!(
            "SELECT {CRON_SCOPE}, id FROM decl WHERE kind = 'cron' AND json_extract(declared, ?1) = ?2"
        ))?
        .query_map(params![path, value], |r| Ok((r.get(0)?, r.get(1)?)))?
        .collect::<rusqlite::Result<_>>()?;
    for app in &apps {
        let mut crons_of_app: HashMap<String, bool> = HashMap::new();
        for (i, own) in owns(c, &db::instances_of(Some(app)))? {
            if let Some((job, _)) = i.pod.split_once('.') {
                let cron = match crons_of_app.get(job) {
                    Some(v) => *v,
                    None => {
                        let v = is_cron(c, app, job)?;
                        crons_of_app.insert(job.to_string(), v);
                        v
                    }
                };
                // A run of a cron belongs to the cron, counted below when its labels match.
                if cron {
                    continue;
                }
            }
            out.add(&own.held());
        }
    }
    for (scope, id) in &crons {
        // `scope/id.` up to `scope/id/`: every run of the cron (`/` follows `.`).
        for own in owns(c, &[format!("{scope}/{id}."), format!("{scope}/{id}/")])?.values() {
            out.add(&own.held());
        }
    }
    Ok(out)
}

/// Why one more pod `need` of allocation `instance` may not be placed: the first group of its
/// workload's labels with a quota in force that it would take over a limit. `None`: it fits
/// every one (or no quota applies).
pub(crate) fn blocked(
    c: &Connection,
    instance: &InstanceId,
    need: &Held,
) -> Result<Option<String>> {
    blocked_as(c, instance, need, |own| own)
}

/// (1.3.1) [`blocked`], once the pod that `instance` has now has stopped for another version.
pub(super) fn blocked_without(
    c: &Connection,
    instance: &InstanceId,
    need: &Held,
) -> Result<Option<String>> {
    blocked_as(c, instance, need, Own::replaced)
}

/// [`blocked`], once `instance` holds what `then` makes of what it holds now.
fn blocked_as(
    c: &Connection,
    instance: &InstanceId,
    need: &Held,
    then: fn(Own) -> Own,
) -> Result<Option<String>> {
    if !any_quota(c)? {
        return Ok(None);
    }
    let Some(labels) = workload_labels(c, instance)? else {
        return Ok(None);
    };
    // Only the instance itself: `/` comes before every digit.
    let mut own = owns(c, &[instance.to_string(), format!("{instance}/")])?;
    let now = own.remove(instance).unwrap_or_default();
    let then = then(now);
    for (key, value) in &labels {
        let Some((limits, _)) = in_force(c, key, value)? else {
            continue;
        };
        let mut held = held(c, key, value)?;
        held.subtract(&now.held());
        held.add(&then.held());
        if let Some(why) = over_beyond(key, value, &limits, &held, need, &then.free()) {
            return Ok(Some(why));
        }
    }
    Ok(None)
}

/// (1.2.3) Why run `run`, which holds no allocation, waits when a label quota holds its next
/// attempt back: the reason of a pending pod with the quota's text appended (CONTRACT.md,
/// "Quotas"), as the job pass decides it (`jobs::place_run`). `None` when no quota holds it.
pub(crate) fn run_reason(c: &Connection, run: &str) -> Result<Option<String>> {
    if !any_quota(c)? {
        return Ok(None);
    }
    let row: Option<(String, String)> = c
        .prepare_cached("SELECT app, job FROM run WHERE id = ?1")?
        .query_row([run], |r| Ok((r.get(0)?, r.get(1)?)))
        .optional()?;
    let Some((app, job)) = row else {
        return Ok(None);
    };
    let instance = InstanceId::new(app.clone(), format!("{job}.{run}"), 0);
    // An attempt that holds an allocation is placed: nothing holds it back.
    let prefix = format!("{app}/{job}.{run}/");
    let placed: bool = c
        .prepare_cached(
            "SELECT EXISTS (SELECT 1 FROM allocation WHERE substr(instance, 1, length(?1)) = ?1)",
        )?
        .query_row([&prefix], |r| r.get(0))?;
    if placed {
        return Ok(None);
    }
    let Some(spec) = super::jobs::attempt_job(c, &app, &job, run)? else {
        return Ok(None);
    };
    Ok(blocked(c, &instance, &need(spec.resources.as_ref()))?
        .map(|why| format!("waiting to be placed on a machine; {why}")))
}

/// The apply check of a new allocation: [`blocked`] is a conflict.
pub(crate) fn check(c: &Connection, instance: &InstanceId, need: &Held) -> Result<()> {
    match blocked(c, instance, need)? {
        None => Ok(()),
        Some(why) => Err(super::apply::violates(
            "LabelQuota",
            format!("{instance} is over a quota: {why}"),
        )),
    }
}

// ───────────────────────────── the scheduler's book ─────────────────────────────

/// key -> value -> what the group holds.
type Groups = BTreeMap<String, BTreeMap<String, Held>>;

/// Adds `held` to every group of a workload with `labels`.
fn add_to(groups: &mut Groups, labels: &Labels, held: &Held) {
    for (k, v) in labels {
        groups
            .entry(k.clone())
            .or_default()
            .entry(v.clone())
            .or_default()
            .add(held);
    }
}

/// What the scheduler and the job pass need to enforce quotas, read with the snapshot: every
/// quota, the labels of the workloads that carry a quota's key, and what each group holds.
/// Empty (and free to read) when no quota exists. A pass places a pod only when
/// [`QuotaBook::admit`] allows it, which adds it, so the pods of one pass add up. A clone
/// shares everything but what its pass added.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct QuotaBook {
    sandbox_holds: Arc<Groups>,
    /// key -> value (or [`ANY`]) -> limits.
    limits: Arc<BTreeMap<String, BTreeMap<String, Limits>>>,
    /// App (engine name) -> its labels whose key has a quota (apps with none are left out).
    apps: Arc<BTreeMap<String, Labels>>,
    /// Every cron, by engine key `scope/id` -> its labels whose key has a quota.
    crons: Arc<BTreeMap<String, Labels>>,
    /// What the committed allocations hold, and what is kept for slots.
    held: Arc<Groups>,
    /// What each instance holds of it.
    own: Rows<(InstanceId, Own)>,
    /// What this pass added.
    added: Groups,
}

/// A [`QuotaBook`] and what each app scope holds of it, so that a change of one app reads that
/// app's allocations only.
#[derive(Debug, Default, PartialEq)]
pub(super) struct Kept {
    pub book: QuotaBook,
    by_app: BTreeMap<String, Groups>,
}

impl Kept {
    pub(super) fn refresh_sandboxes(&mut self, c: &Connection) -> Result<()> {
        if self.book.limits.is_empty() {
            return Ok(());
        }
        let mut groups = Groups::new();
        let mut st = c.prepare_cached(
            "SELECT labels,cpu_milli,memory_bytes FROM sandbox_holding WHERE cpu_milli>0",
        )?;
        let mut rows = st.query([])?;
        while let Some(row) = rows.next()? {
            let labels = bounded(row.get(0)?, &self.book.limits);
            add_to(
                &mut groups,
                &labels,
                &sandbox_held(db::u(row.get(1)?), db::u(row.get(2)?)),
            );
        }
        self.book.sandbox_holds = Arc::new(groups);
        Ok(())
    }
    /// The book of the committed state `c`.
    pub fn read(c: &Connection) -> Result<Kept> {
        let mut limits: BTreeMap<String, BTreeMap<String, Limits>> = BTreeMap::new();
        for row in list(c, "", u32::MAX)? {
            limits
                .entry(row.key)
                .or_default()
                .insert(row.value, row.limits);
        }
        let mut kept = Kept::default();
        if limits.is_empty() {
            return Ok(kept);
        }
        kept.book = QuotaBook {
            apps: Arc::new(app_labels(c, &limits, None)?.into_iter().collect()),
            crons: Arc::new(cron_labels(c, &limits, None)?.into_iter().collect()),
            limits: Arc::new(limits),
            ..QuotaBook::default()
        };
        kept.refresh_sandboxes(c)?;
        kept.book.own = kept.count(owns(c, &db::instances_of(None))?).into();
        let held = Arc::make_mut(&mut kept.book.held);
        for (k, v, h) in kept.by_app.values().flat_map(each) {
            held.entry(k.clone())
                .or_default()
                .entry(v.clone())
                .or_default()
                .add(h);
        }
        Ok(kept)
    }

    /// Adds what the instances hold to what their scopes do, for those with a label that has a quota.
    fn count(&mut self, own: BTreeMap<InstanceId, Own>) -> Vec<(InstanceId, Own)> {
        let mut out = Vec::new();
        for (i, own) in own {
            if let Some(labels) = self.book.labels_of(&i)
                && !labels.is_empty()
            {
                let groups = self.by_app.entry(i.app.clone()).or_default();
                add_to(groups, labels, &own.held());
                out.push((i, own));
            }
        }
        out
    }

    /// Reads again the labels and what the instances hold of `apps`, and of the crons among the
    /// `decls` ([`DECL_KEY`]). Every quota is unchanged. Whether anything differs.
    pub fn refresh<'a>(
        &mut self,
        c: &Connection,
        mut apps: BTreeSet<&'a str>,
        decls: impl Iterator<Item = &'a str>,
    ) -> Result<bool> {
        let limits = self.book.limits.clone();
        if limits.is_empty() {
            return Ok(false);
        }
        let mut changed = false;
        for key in decls {
            let mut parts = key.splitn(3, '\u{1}');
            if let (Some("cron"), Some(scope), Some(id)) =
                (parts.next(), parts.next(), parts.next())
            {
                let now = cron_labels(c, &limits, Some((scope, id)))?.pop();
                changed |= set_labels(&mut self.book.crons, format!("{scope}/{id}"), now);
                apps.insert(scope);
            }
        }
        for app in apps {
            let now = app_labels(c, &limits, Some(app))?.pop();
            changed |= set_labels(&mut self.book.apps, app.to_string(), now);
            let was = self.by_app.remove(app);
            let own = self.count(owns(c, &db::instances_of(Some(app)))?);
            changed |= (self.book.own).put(|(i, _)| i.app.as_str().cmp(app), own);
            let now = self.by_app.get(app);
            if was.as_ref() == now {
                continue;
            }
            changed = true;
            let held = Arc::make_mut(&mut self.book.held);
            // Add first, so a group both hold does not vanish in between.
            for (k, v, h) in now.into_iter().flat_map(each) {
                held.entry(k.clone())
                    .or_default()
                    .entry(v.clone())
                    .or_default()
                    .add(h);
            }
            for (k, v, h) in was.iter().flat_map(each) {
                if let Some(values) = held.get_mut(k)
                    && let Some(group) = values.get_mut(v)
                {
                    group.subtract(h);
                    if group.pods == 0 {
                        values.remove(v);
                    }
                    if values.is_empty() {
                        held.remove(k);
                    }
                }
            }
        }
        Ok(changed)
    }
}

fn each(groups: &Groups) -> impl Iterator<Item = (&String, &String, &Held)> {
    groups
        .iter()
        .flat_map(|(k, values)| values.iter().map(move |(v, h)| (k, v, h)))
}

fn set_labels(
    all: &mut Arc<BTreeMap<String, Labels>>,
    workload: String,
    now: Option<(String, Labels)>,
) -> bool {
    let now = now.map(|(_, labels)| labels);
    if all.get(&workload) == now.as_ref() {
        return false;
    }
    let all = Arc::make_mut(all);
    match now {
        Some(labels) => all.insert(workload, labels),
        None => all.remove(&workload),
    };
    true
}

/// The labels of `json` whose key has a quota.
fn bounded(json: Option<String>, limits: &BTreeMap<String, BTreeMap<String, Limits>>) -> Labels {
    let mut labels = parse_labels(json);
    labels.retain(|k, _| limits.contains_key(k));
    labels
}

/// App -> its labels whose key has a quota, for every app (or `one`) that has any.
fn app_labels(
    c: &Connection,
    limits: &BTreeMap<String, BTreeMap<String, Limits>>,
    one: Option<&str>,
) -> Result<Vec<(String, Labels)>> {
    let which = one.map_or("", |_| "WHERE app = ?1");
    let mut st = c.prepare_cached(&format!(
        "SELECT app, json_extract(declared, '$.labels') FROM app_decl {which}"
    ))?;
    let mut rows = st.query(rusqlite::params_from_iter(one))?;
    let mut out = Vec::new();
    while let Some(r) = rows.next()? {
        let labels = bounded(r.get(1)?, limits);
        if !labels.is_empty() {
            out.push((r.get(0)?, labels));
        }
    }
    Ok(out)
}

/// `scope/id` -> its labels whose key has a quota, for every cron (or the cron `(scope, id)`).
fn cron_labels(
    c: &Connection,
    limits: &BTreeMap<String, BTreeMap<String, Limits>>,
    one: Option<(&str, &str)>,
) -> Result<Vec<(String, Labels)>> {
    let which = one.map_or(String::new(), |_| {
        format!("AND {CRON_SCOPE} = ?1 AND id = ?2")
    });
    let mut st = c.prepare_cached(&format!(
        "SELECT {CRON_SCOPE} || '/' || id, json_extract(declared, '$.labels') FROM decl
         WHERE kind = 'cron' {which}"
    ))?;
    let mut rows = match one {
        Some((scope, id)) => st.query([scope, id])?,
        None => st.query([])?,
    };
    let mut out = Vec::new();
    while let Some(r) = rows.next()? {
        out.push((r.get(0)?, bounded(r.get(1)?, limits)));
    }
    Ok(out)
}

impl QuotaBook {
    pub(crate) fn add_sandbox(&mut self, s: &SandboxRecord) {
        if !self.is_empty() {
            add_to(
                &mut self.added,
                &s.spec.labels,
                &sandbox_held(u64::from(s.spec.cpu) * 250, s.spec.memory),
            );
        }
    }
    /// No quota exists.
    pub fn is_empty(&self) -> bool {
        self.limits.is_empty()
    }

    /// The labels (with a quota'd key) of the workload allocation `i` belongs to.
    pub(crate) fn labels_of(&self, i: &InstanceId) -> Option<&Labels> {
        if let Some((job, _)) = i.pod.split_once('.')
            && let Some(labels) = self.crons.get(&format!("{}/{job}", i.app))
        {
            return Some(labels);
        }
        self.apps.get(&i.app)
    }

    /// The limits in force for `value` of `key`.
    fn in_force(&self, key: &str, value: &str) -> Option<&Limits> {
        let values = self.limits.get(key)?;
        values.get(value).or_else(|| values.get(ANY))
    }

    /// What group `key=value` holds, as of the snapshot plus the pods this pass added.
    pub fn held(&self, key: &str, value: &str) -> Held {
        if value == ANY {
            return Held::default();
        }
        let mut out = Held::default();
        for groups in [&*self.held, &*self.sandbox_holds, &self.added] {
            if let Some(held) = groups.get(key).and_then(|v| v.get(value)) {
                out.add(held);
            }
        }
        out
    }

    pub fn sandbox_blocked(&self, s: &SandboxRecord) -> Option<String> {
        let need = sandbox_held(u64::from(s.spec.cpu) * 250, s.spec.memory);
        s.spec
            .labels
            .iter()
            .find_map(|(k, v)| sandbox_reason(k, v, self.in_force(k, v)?, &self.held(k, v), &need))
    }

    /// Why one more pod `need` of `i` may not be placed (see [`blocked`]); `None`: it fits.
    pub(crate) fn blocked(&self, i: &InstanceId, need: &Held) -> Option<String> {
        if self.is_empty() {
            return None;
        }
        let labels = self.labels_of(i)?;
        let free = self.free(i);
        labels.iter().find_map(|(k, v)| {
            let limits = self.in_force(k, v)?;
            over_beyond(k, v, limits, &self.held(k, v), need, &free)
        })
    }

    /// (1.3.1) The pod that `i` has now stops for another version, and its place is kept.
    pub(super) fn keep(&mut self, i: &InstanceId) {
        let Some(now) = self.own.get(i).copied() else {
            return;
        };
        let Some(labels) = self.labels_of(i).cloned() else {
            return;
        };
        let then = now.replaced();
        let held = Arc::make_mut(&mut self.held);
        for (key, value) in &labels {
            if let Some(its) = held.get_mut(key).and_then(|values| values.get_mut(value)) {
                its.subtract(&now.held());
                its.add(&then.held());
            }
        }
        (self.own).put(|(of, _)| of.cmp(i), [(i.clone(), then)]);
    }

    /// What of its groups' `held` the next pod of `i` may take in any case ([`Own::free`]).
    fn free(&self, i: &InstanceId) -> Held {
        self.own.get(i).map(Own::free).unwrap_or_default()
    }

    /// Counts one more pod `need` of `i` in every group of its workload.
    pub(crate) fn add(&mut self, i: &InstanceId, need: &Held) {
        if self.is_empty() {
            return;
        }
        let Some(labels) = self.labels_of(i).cloned() else {
            return;
        };
        let mut more = *need;
        more.subtract(&self.free(i));
        add_to(&mut self.added, &labels, &more);
    }
}

fn sandbox_held(cpu: u64, memory: u64) -> Held {
    Held {
        pods: u64::from(cpu > 0),
        reserved_cpu_milli: cpu,
        max_cpu_milli: cpu.saturating_mul(4),
        reserved_memory: memory,
        max_memory: memory,
    }
}

fn sandbox_reason(
    key: &str,
    value: &str,
    limits: &Limits,
    held: &Held,
    need: &Held,
) -> Option<String> {
    let why = over_reason(key, value, limits, held, need)?;
    Some(if why.ends_with(" pods") {
        format!("{why} and this sandbox needs {}", need.pods)
    } else {
        why.replace("this pod", "this sandbox")
    })
}

/// During growth only the increase is new demand. Apply reads the current holdings
/// inside the same transaction that will reserve the additional capacity.
pub(super) fn sandbox_blocked(
    c: &Connection,
    s: &SandboxRecord,
    previous: Option<Quantity>,
) -> Result<Option<String>> {
    let q = s.reservation();
    let mut need = sandbox_held(q.cpu_milli, q.memory_bytes);
    if let Some(old) = previous {
        need.subtract(&sandbox_held(old.cpu_milli, old.memory_bytes));
    }
    for (k, v) in &s.spec.labels {
        if let Some((limit, _)) = in_force(c, k, v)?
            && let Some(reason) = sandbox_reason(k, v, &limit, &held(c, k, v)?, &need)
        {
            return Ok(Some(reason));
        }
    }
    Ok(None)
}

/// A quota the API answers with: the limits in force for `(key, value)` and what it holds.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct QuotaView {
    pub key: String,
    pub value: String,
    pub limits: Limits,
    pub explicit: bool,
    pub held: Held,
}

/// `GET /v3/quotas/{key}/{value}`: the quota of the value, else the [`ANY`] quota of the key
/// (`explicit: false`), else no limit (`explicit: false`); never absent.
pub(crate) fn view(c: &Connection, key: &str, value: &str) -> Result<QuotaView> {
    let (limits, explicit) = in_force(c, key, value)?.unwrap_or_default();
    Ok(QuotaView {
        key: key.to_string(),
        value: value.to_string(),
        limits,
        explicit,
        held: held(c, key, value)?,
    })
}

/// `GET /v3/quotas`: the page `request` asks for, in (key, value) order.
pub(crate) fn list_page(c: &Connection, request: &PageRequest) -> Result<Page<QuotaView>> {
    let limit = db::limit(request);
    let after = db::after(request)?;
    let items = page(c, &after, limit.saturating_add(1))?;
    Ok(db::page(items, limit, |v| {
        format!("{}\u{1}{}", v.key, v.value)
    }))
}

/// One page of the stored quotas with what each holds (a [`ANY`] quota holds nothing). One
/// pass over the allocations for the whole page.
fn page(c: &Connection, after: &str, limit: u32) -> Result<Vec<QuotaView>> {
    let rows = list(c, after, limit)?;
    if rows.is_empty() {
        return Ok(Vec::new());
    }
    let book = Kept::read(c)?.book;
    Ok(rows
        .into_iter()
        .map(|r| QuotaView {
            held: book.held(&r.key, &r.value),
            key: r.key,
            value: r.value,
            limits: r.limits,
            explicit: true,
        })
        .collect())
}
