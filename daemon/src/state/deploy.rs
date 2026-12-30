//! App declarations, materialized workloads, deployment history and rollback.
//!
//! Compare-and-commit (change-map 2.4), all inside one apply transaction:
//! 1. A deploy carries no precondition. A removal or rollback with `If-Match` (the SDK's
//!    `if_version`) is compared with that resource's own version ([`check_version`]): a
//!    mismatch is `conflict` and nothing is written.
//! 2. `ImagePin::Reuse` takes the stored pin of the same image string; missing is `conflict`.
//! 3. Per app, `sha256(canonical(declared) || canonical(image -> pinned ref))` against
//!    `app_decl.normalized_hash`: equal is `unchanged` (no revision, no rollout), so two
//!    identical deploys racing converge on one revision.
//! 4. State-dependent validation of the changed apps (secrets exist, routes not owned by
//!    another app, volume type/size against the current declaration, and the marked hooks of
//!    the volumes and handlers packages). Any failure rejects the whole command.
//! 5. Changed apps: `app_decl`, materialized rows ([`materialize_app`]), `declaration_revision`
//!    (newest 100 kept), `app.created`/`app.updated` events.
//! 6. One `cluster_revision` bump per command when anything changed (a batch is one revision).
//! 7. Always one `deployment` row ([`record_deployment`]) naming each app's generation.
//!
//! The idempotency receipt is written by `apply::run` (same transaction).
//!
//! Materialization: the declaration is stored once and written into the rows the engine
//! already reads: `(app, X, X)`, `(pod, X, "main")`, `(route, X, r-<12 hex>)`,
//! `(volume, X, <name>)`, `(job, X, H-<12 hex>)` plus `handler` rows. A pod's generation
//! bumps only when its container view changes, so labels,
//! routes, scale, the autoscale policy, `retain`, volume growth and handler-only changes never
//! restart the app's pods. The `stopped` flag and the autoscaled count are runtime state and
//! survive every deploy.

use super::ResourceRow;
use super::apply::Ctx;
use super::workloads;
use super::{db, disk_slots, steps};
use crate::contract::normalize::RequestOrder;
use crate::contract::wire;
use crate::error::{Error, Result};
use crate::types::*;
use rusqlite::{Connection, OptionalExtension, params};
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};

/// The one internal pod of a public app (change-map 2.1; the name is reserved).
pub const MAIN_POD: &str = "main";
/// Revisions kept per resource in `declaration_revision`.
const HISTORY_KEEP: i64 = 100;
/// `deployment` rows are kept this long (the event retention, 7 days).
pub const DEPLOYMENT_RETENTION_MS: i64 = 7 * 86_400_000;
/// Rows trimmed per write, so one write never does unbounded work.
const DEPLOYMENT_TRIM_BATCH: i64 = 256;

// ───────────────────────────── counters ─────────────────────────────

/// `state_meta.cluster_revision`: bumped once per committed declarative change.
pub(crate) fn cluster_revision(c: &Connection) -> Result<u64> {
    Ok(db::u(db::meta_get(c, "cluster_revision")?))
}

/// Bumps the cluster revision and returns the new value. Packages committing other
/// declarative changes (crons, webhooks, machine scale, usage webhook, updates) call this
/// once per command.
pub(crate) fn bump_cluster_revision(ctx: &Ctx<'_>) -> Result<u64> {
    if let Some(batch) = &ctx.batch {
        let current = cluster_revision(ctx.c)?;
        if current > batch.base {
            return Ok(current);
        }
    }
    next_meta(ctx.c, "cluster_revision")
}

fn next_meta(c: &Connection, key: &str) -> Result<u64> {
    let next = db::meta_get(c, key)?
        .checked_add(1)
        .ok_or_else(|| Error::internal(format!("{key} exhausted")))?;
    db::meta_set(c, key, next)?;
    Ok(db::u(next))
}

// ───────────────────────────── rows ─────────────────────────────

fn pins_from_text(text: &str) -> Result<StoredPins> {
    serde_json::from_str(text)
        .map_err(|e| Error::internal(format!("bad stored resolved_images: {e}")))
}

/// The image string -> pinned reference map of the API (`Revision.resolved_images`).
pub(crate) fn plain_images(pins: &StoredPins) -> BTreeMap<String, String> {
    pins.iter()
        .map(|(k, v)| (k.clone(), v.reference.clone()))
        .collect()
}

const DECL_COLS: &str = "app, incarnation, declared, normalized_hash, resolved_images, revision";

fn decl_from_row(
    r: &rusqlite::Row<'_>,
) -> rusqlite::Result<(String, i64, String, Vec<u8>, String, i64)> {
    Ok((
        r.get(0)?,
        r.get(1)?,
        r.get(2)?,
        r.get(3)?,
        r.get(4)?,
        r.get(5)?,
    ))
}

fn to_decl(raw: (String, i64, String, Vec<u8>, String, i64)) -> Result<AppDeclRow> {
    let (app, incarnation, declared, hash, images, revision) = raw;
    Ok(AppDeclRow {
        app,
        incarnation: db::u(incarnation),
        declared: serde_json::from_str(&declared)
            .map_err(|e| Error::internal(format!("bad stored app declaration: {e}")))?,
        normalized_hash: hash,
        resolved_images: pins_from_text(&images)?,
        revision: db::u(revision),
    })
}

/// The stored declaration of `app`.
pub(crate) fn load_decl(c: &Connection, app: &str) -> Result<Option<AppDeclRow>> {
    let raw = c
        .query_row(
            &format!("SELECT {DECL_COLS} FROM app_decl WHERE app = ?1"),
            [app],
            decl_from_row,
        )
        .optional()?;
    raw.map(to_decl).transpose()
}

/// Stored declarations with an ID after `after`, every `(key, value)` label matching, in ID
/// order, at most `limit`.
pub(crate) fn list_decls(
    c: &Connection,
    after: &str,
    labels: &[(String, String)],
    limit: u32,
) -> Result<Vec<AppDeclRow>> {
    let mut sql = format!("SELECT {DECL_COLS} FROM app_decl WHERE app > ?1");
    let mut args: Vec<rusqlite::types::Value> = vec![after.to_string().into()];
    for (k, v) in labels {
        // Label keys are validated before they get here (no quotes inside).
        args.push(format!("$.labels.\"{k}\"").into());
        let path = args.len();
        args.push(v.clone().into());
        let value = args.len();
        sql.push_str(&format!(" AND json_extract(declared, ?{path}) = ?{value}"));
    }
    args.push(i64::from(limit).into());
    sql.push_str(&format!(" ORDER BY app LIMIT ?{}", args.len()));
    let mut st = c.prepare(&sql)?;
    let rows = st.query_map(rusqlite::params_from_iter(args), decl_from_row)?;
    let mut out = Vec::new();
    for r in rows {
        out.push(to_decl(r?)?);
    }
    Ok(out)
}

pub(super) fn write_decl(c: &Connection, row: &AppDeclRow) -> Result<()> {
    c.execute(
        "INSERT INTO app_decl (app, incarnation, declared, normalized_hash, resolved_images, revision)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6)
         ON CONFLICT(app) DO UPDATE SET incarnation = excluded.incarnation,
           declared = excluded.declared, normalized_hash = excluded.normalized_hash,
           resolved_images = excluded.resolved_images, revision = excluded.revision",
        params![
            row.app,
            db::i(row.incarnation),
            serde_json::to_string(&row.declared)?,
            row.normalized_hash,
            serde_json::to_string(&row.resolved_images)?,
            db::i(row.revision)
        ],
    )?;
    Ok(())
}

fn revision_from_row(
    r: &rusqlite::Row<'_>,
) -> rusqlite::Result<(String, String, i64, String, String, i64)> {
    Ok((
        r.get(0)?,
        r.get(1)?,
        r.get(2)?,
        r.get(3)?,
        r.get(4)?,
        r.get(5)?,
    ))
}

fn to_revision(raw: (String, String, i64, String, String, i64)) -> Result<DeclRevisionRow> {
    let (kind, resource_id, revision, spec, images, created_at) = raw;
    Ok(DeclRevisionRow {
        kind,
        resource_id,
        revision: db::u(revision),
        spec: serde_json::from_str(&spec)
            .map_err(|e| Error::internal(format!("bad stored revision: {e}")))?,
        resolved_images: pins_from_text(&images)?,
        created_at,
    })
}

/// History of one resource, newest first: revisions below `before` (all when `None`).
pub(crate) fn history(
    c: &Connection,
    kind: &str,
    resource_id: &str,
    before: Option<u64>,
    limit: u32,
) -> Result<Vec<DeclRevisionRow>> {
    let mut st = c.prepare_cached(
        "SELECT kind, resource_id, revision, spec, resolved_images, created_at FROM declaration_revision
         WHERE kind = ?1 AND resource_id = ?2 AND revision < ?3 ORDER BY revision DESC LIMIT ?4",
    )?;
    let rows = st.query_map(
        params![
            kind,
            resource_id,
            before.map(db::i).unwrap_or(i64::MAX),
            i64::from(limit)
        ],
        revision_from_row,
    )?;
    let mut out = Vec::new();
    for r in rows {
        out.push(to_revision(r?)?);
    }
    Ok(out)
}

pub(super) fn revision_row(
    c: &Connection,
    kind: &str,
    id: &str,
    revision: u64,
) -> Result<Option<DeclRevisionRow>> {
    let raw = c
        .query_row(
            "SELECT kind, resource_id, revision, spec, resolved_images, created_at FROM declaration_revision
             WHERE kind = ?1 AND resource_id = ?2 AND revision = ?3",
            params![kind, id, db::i(revision)],
            revision_from_row,
        )
        .optional()?;
    raw.map(to_revision).transpose()
}

/// The declaration of `app` in force at `at`, while the history holds it.
pub(super) fn declared_at(c: &Connection, app: &str, at: Millis) -> Result<Option<Value>> {
    let spec: Option<String> = c
        .prepare_cached(
            "SELECT spec FROM declaration_revision WHERE kind = 'app' AND resource_id = ?1
             AND created_at <= ?2 ORDER BY revision DESC LIMIT 1",
        )?
        .query_row(params![app, at], |r| r.get(0))
        .optional()?;
    Ok(spec.map(|s| serde_json::from_str(&s)).transpose()?)
}

/// Appends one history entry of a declaration and keeps the newest [`HISTORY_KEEP`]. Other
/// declaration packages (crons, webhooks, machine scale, usage webhook, updates) record
/// their history here too.
pub(crate) fn append_revision(
    ctx: &Ctx<'_>,
    kind: &str,
    resource_id: &str,
    revision: u64,
    spec: &Value,
    pins: &StoredPins,
) -> Result<()> {
    ctx.c.execute(
        "INSERT OR REPLACE INTO declaration_revision (kind, resource_id, revision, spec, resolved_images, created_at)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6)",
        params![
            kind,
            resource_id,
            db::i(revision),
            serde_json::to_string(spec)?,
            serde_json::to_string(pins)?,
            ctx.at
        ],
    )?;
    ctx.c.execute(
        "DELETE FROM declaration_revision WHERE kind = ?1 AND resource_id = ?2 AND revision <= (
           SELECT revision FROM declaration_revision WHERE kind = ?1 AND resource_id = ?2
           ORDER BY revision DESC LIMIT 1 OFFSET ?3)",
        params![kind, resource_id, HISTORY_KEEP],
    )?;
    Ok(())
}

// ───────────────────────────── deployments ─────────────────────────────

/// The public ID of a `deployment` row (`"d-<n>"`, opaque to clients).
pub fn deployment_id(seq: u64) -> String {
    format!("d-{seq}")
}

/// The row of a public deployment ID.
pub fn parse_deployment_id(id: &str) -> Option<u64> {
    let n = id.strip_prefix("d-")?;
    if n.is_empty() || n.len() > 19 || !n.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    n.parse().ok()
}

/// Appends one row to the replicated `deployment` table and returns its public ID (`d-<n>`).
///
/// Every deploy, rollback and restart command appends exactly one row, a no-op included
///. Callers: this file for apps (`kind` `"app"` or `"batch"`, one target per
/// app, `generation` = the app's pod generation after the commit), and the packages of the
/// other declarations through `DeployResources` (`kind` `"cron"`, `"webhook"`,
/// `"machine_scale"` or `"usage_webhook"`, `resource_id`, `targets` empty:
/// `GET /v3/deployments/{id}` then answers `ready` with `apps: []`). `revision` is the cluster
/// revision after the command (unchanged on a no-op). Rows older than
/// [`DEPLOYMENT_RETENTION_MS`] are trimmed here.
pub(crate) fn record_deployment(
    ctx: &Ctx<'_>,
    kind: &str,
    resource_id: &str,
    revision: u64,
    targets: &[DeploymentTarget],
) -> Result<String> {
    if let Some(batch) = &ctx.batch {
        batch.targets.borrow_mut().extend_from_slice(targets);
        // This sub-result is consumed only by the batch. The outer call allocates the ID.
        return Ok(String::new());
    }
    let seq = next_meta(ctx.c, "deployment_seq")?;
    ctx.c.execute(
        "INSERT INTO deployment (seq, kind, resource_id, revision, targets, created_at)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6)",
        params![
            db::i(seq),
            kind,
            resource_id,
            db::i(revision),
            serde_json::to_string(targets)?,
            ctx.at
        ],
    )?;
    // `+seq`: with a plain `seq` SQLite walks every kept row in that order, on every deploy.
    ctx.c.execute(
        "DELETE FROM deployment WHERE seq IN (
           SELECT seq FROM deployment WHERE created_at < ?1 ORDER BY +seq LIMIT ?2)",
        params![
            ctx.at.saturating_sub(DEPLOYMENT_RETENTION_MS),
            DEPLOYMENT_TRIM_BATCH
        ],
    )?;
    Ok(deployment_id(seq))
}

fn stopped_flag(row: &ResourceRow) -> bool {
    row.spec
        .get("stopped")
        .and_then(Value::as_bool)
        .unwrap_or(false)
}

/// `AppStatus.pending_pods`: the pods of the app's current generation `generation` that are
/// wanted now and have no allocation. While the version before has slots of its own (1.2.12,
/// `versions`), these are the slots of either version that have none. Else a slot with no
/// allocation at all is wanted now. A slot that still runs only an older generation waits for the
/// rollout's replacement, which is placed when there is room, so the slots waiting for one add one
/// pending pod while no replacement is under way, and none while one is; a stateful slot is
/// replaced in place (stop, then start) and waits for its old copy to be gone, after which it has
/// no allocation and counts like any empty slot.
pub(super) fn pending_pods(
    allocs: &[AllocationRecord],
    generation: u64,
    wanted: u32,
    stateful: bool,
    versions: Option<&steps::Versions>,
) -> u32 {
    if let Some(v) = versions
        && let Some(new) = v.new_pods(generation, wanted)
    {
        let works = |a: &AllocationRecord| {
            a.state == AllocationState::Active && a.status == CommittedStatus::Ready
        };
        let failed = v.stage(generation) == steps::Stage::Failed;
        let missing = |slots: u32, new: bool| {
            let has = |n: &u32| {
                allocs.iter().any(|a| {
                    let its = (a.generation == generation) == new;
                    a.instance.ordinal == *n && (its || (failed && works(a)))
                })
            };
            u32::try_from((0..slots).filter(|n| !has(n)).count()).unwrap_or(u32::MAX)
        };
        return missing(new, true).saturating_add(missing(wanted, false));
    }
    let mut rows: BTreeMap<u32, Vec<&AllocationRecord>> = BTreeMap::new();
    for a in allocs {
        rows.entry(a.instance.ordinal).or_default().push(a);
    }
    let surging = rows.values().any(|r| r.len() > 1);
    let (mut empty, mut replacing) = (0u32, false);
    for ordinal in 0..wanted {
        match rows.get(&ordinal) {
            None => empty = empty.saturating_add(1),
            Some(r) if r.iter().any(|a| a.generation == generation) => {}
            Some(_) => replacing |= !stateful,
        }
    }
    empty.saturating_add(u32::from(replacing && !surging))
}

/// the status of one target, rules in order. Also `apps.status` (P3) for the
/// current generation.
///
/// The `AppStatus` counts describe the app as it runs now: `desired_pods` is the
/// declared (or autoscaled) count, also while the app is stopped; `ready_pods` and
/// `running_pods` count every pod of the app that serves or runs, an older generation's pod
/// included until it is retired (one that is only kept for a rollback runs and does not serve);
/// `pending_pods` is [`pending_pods`]. The deployment state
/// keeps its own stricter rule, about the target's generation only: `ready` once every
/// desired slot runs a ready pod of that generation and no older pod is left.
pub(crate) fn target_status(
    c: &Connection,
    t: &DeploymentTarget,
    now: Millis,
) -> Result<(wire::AppStatus, wire::DeploymentState, Option<String>)> {
    use wire::DeploymentState as S;
    let decl = load_decl(c, &t.app)?;
    let app_row = db::get_resource(c, Kind::App, "", &t.app)?;
    let pod_row = db::get_resource(c, Kind::Pod, &t.app, MAIN_POD)?;
    let stopped = app_row.as_ref().is_some_and(stopped_flag);
    let generation = pod_row.as_ref().map(|r| r.generation).unwrap_or(0);
    let pod = pod_row.as_ref().map(db::typed::<Pod>).transpose()?;
    let replicas = pod.as_ref().map_or(0, |p| p.replicas);
    // The pods wanted now: none while the app is stopped.
    let wanted = if stopped { 0 } else { replicas };
    let stateful = match &pod {
        Some(p) => super::alloc::is_stateful(c, &t.app, p)?,
        None => false,
    };
    let allocs = db::allocs_with_prefix(c, &format!("{}/{MAIN_POD}/", t.app))?;
    // Decision 43: a pod on a machine committed unreachable is `unknown`; it neither runs nor
    // serves as far as the counts go (it gets no traffic either).
    let mut unreachable = BTreeSet::new();
    for m in allocs.iter().map(|a| a.machine).collect::<BTreeSet<_>>() {
        if db::get_machine(c, m)?.is_none_or(|rec| !rec.reachable) {
            unreachable.insert(m);
        }
    }
    let counted = |a: &&AllocationRecord| {
        a.state == AllocationState::Active && !unreachable.contains(&a.machine)
    };
    let versions = steps::of(c, &t.app, MAIN_POD)?;
    // Of a rollout that passed, only the pods that are kept for a rollback are left.
    let kept = versions
        .as_ref()
        .filter(|v| {
            let step = v.step.as_ref();
            step.is_some_and(|s| s.passed.is_some() && s.generation == generation)
        })
        .map_or(0, |v| v.trial.reserve);
    let running = allocs.iter().filter(counted).count();
    let serving = allocs
        .iter()
        .filter(counted)
        .filter(|a| a.status == CommittedStatus::Ready && a.generation > kept)
        .count();
    // Portless replicas have no probe to distinguish a running worker from a
    // crash loop between exits. Keep the process visible as running, but wait
    // for the same continuous healthy interval used for a surge hand-off.
    let stabilize = pod.as_ref().is_some_and(|p| p.ports.is_empty());
    let mut ready_slots = BTreeSet::new();
    let mut placed_slots = BTreeSet::new();
    let mut older_left = false;
    // Decision 47: the wanted slots with a ready pod on a reachable machine, of the target
    // generation and of any generation.
    let mut live_slots = BTreeSet::new();
    let mut live_any = BTreeSet::new();
    // (1.3.1) Until the version has passed in every slot with a disk, or what is there instead.
    let ready = allocs.iter().filter(counted);
    let ready = ready.filter(|a| a.status == CommittedStatus::Ready);
    let ready: Vec<&AllocationRecord> = ready.filter(|a| a.instance.ordinal < wanted).collect();
    let disks = disk_slots::sentence(c, &t.app, MAIN_POD, generation, wanted, &ready)?;
    older_left |= disks.is_some();
    let restarts = disks.clone().filter(|_| t.renewed.is_some());
    for a in allocs.iter().filter(|a| a.generation > kept) {
        if a.generation < t.generation {
            older_left = true;
        }
        let live = counted(&a) && a.status == CommittedStatus::Ready && a.instance.ordinal < wanted;
        if live {
            live_any.insert(a.instance.ordinal);
        }
        if a.generation == t.generation && a.state == AllocationState::Active {
            placed_slots.insert(a.instance.ordinal);
            if a.status == CommittedStatus::Ready && a.instance.ordinal < wanted {
                if stabilize {
                    let detail =
                        super::rollout::detail_at(c, &a.instance, a.generation, a.allocated_at)?;
                    if !super::rollout::PodDetail::held(detail.as_ref(), now) {
                        continue;
                    }
                }
                ready_slots.insert(a.instance.ordinal);
                if live {
                    live_slots.insert(a.instance.ordinal);
                }
            }
        }
    }
    let count = |n: usize| u32::try_from(n).unwrap_or(u32::MAX);
    let activation = super::activation::load(c, &t.app)?.unwrap_or_default();
    let mut status = wire::AppStatus {
        app_id: t.app.clone(),
        max_runtime: activation.max_runtime,
        started_at: activation.started_at,
        expires_at: activation.expires_at,
        reason: activation.reason,
        revision: decl.as_ref().map(|d| d.revision).unwrap_or(0),
        // The deployment's own generation; for `apps.status` the current one.
        generation: t.generation,
        desired_pods: replicas,
        ready_pods: count(serving),
        running_pods: count(running),
        pending_pods: pending_pods(&allocs, generation, wanted, stateful, versions.as_ref()),
        stopped,
        state: S::Pending,
        message: None,
        certificates: Vec::new(),
        rollout: match generation == t.generation {
            true => steps::status(c, &t.app, versions.as_ref())?,
            false => None,
        },
    };
    let sentence = match (&status.rollout, &versions) {
        (Some(rollout), Some(v)) => Some(steps::sentence(c, &t.app, v, rollout, now)?),
        _ => None,
    };
    let failed: Option<(String, Option<String>)> = c
        .query_row(
            "SELECT state, message FROM rollout_state WHERE app = ?1 AND pod = ?2 AND generation = ?3",
            params![t.app, MAIN_POD, db::i(t.generation)],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .optional()?;
    // (1.2.12) The version before of an app with `rollout` starts again after a stop, and the
    // deployment stays the one that failed.
    let stays_failed = failed.is_some()
        && (steps::comes_back(c, &t.app, MAIN_POD)? || disk_slots::went_back(c, &t.app, MAIN_POD)?);
    let (state, message) = if decl.as_ref().is_none_or(|d| d.incarnation != t.incarnation) {
        (S::Superseded, Some("app was removed".to_string()))
    } else if generation > t.generation {
        (
            S::Superseded,
            Some(format!(
                "generation {generation} replaced generation {}",
                t.generation
            )),
        )
    } else if !stays_failed && (stopped || t.activation.is_some_and(|id| id != activation.id)) {
        (S::Stopped, Some("app activation stopped".to_string()))
    } else if let Some((_, message)) = failed.filter(|(s, _)| s == "failed") {
        let message = message.unwrap_or_else(|| "rollout failed".to_string());
        let both = std::iter::once(message).chain(disks).collect::<Vec<_>>();
        (S::Failed, Some(both.join("; ")))
    } else if pod_row.is_none()
        || wanted == 0
        || (count(ready_slots.len()) >= wanted && !older_left)
    {
        (S::Ready, None)
    } else if !placed_slots.is_empty() {
        // (P3) Why it is not ready yet: a new pod's reported reason (a pull failure, an exit).
        let problem = super::rollout::problem(c, &t.app, MAIN_POD, t.generation)?;
        let said = sentence.iter().cloned().chain(disks);
        let both = said.chain(problem).collect::<Vec<_>>();
        (S::RollingOut, (!both.is_empty()).then(|| both.join("; ")))
    } else {
        (S::Pending, disks)
    };
    // Decision 61: while the autoscaler adds pods the app keeps its state. When the only
    // desired slots without a ready pod of the generation are new slots the autoscaler added
    // (their pod has not reported yet) and no older pod is left, the app reads as if they were
    // not there: `ready`, with `ready_pods` below `desired_pods`. Slots a deploy added leave
    // it `rolling_out` until the generation has rolled out.
    let grown: BTreeSet<u32> = if wanted > 0 && !older_left {
        super::lifecycle::autoscaled_new_slots(c, &t.app, MAIN_POD)?
            .into_iter()
            .filter(|o| *o < wanted)
            .collect()
    } else {
        BTreeSet::new()
    };
    let growing = matches!(state, S::RollingOut | S::Pending)
        && !grown.is_empty()
        && (0..wanted).all(|o| ready_slots.contains(&o) || grown.contains(&o));
    let (base_state, base_message) = if growing {
        (S::Ready, None)
    } else {
        (state, message.clone())
    };
    // Decision 47: the app's own state follows its counts. Once its generation rolled out,
    // an app with fewer ready pods on reachable machines than desired is `degraded`, with
    // the cause in `message`: by the counts when a slot's only ready pod is on a machine
    // committed unreachable, and while lifecycle events say so (it emitted `app.degraded`
    // and not yet `app.ready`: a pod that failed or a slot left with no pod; a new slot whose
    // pod has not reported yet does not count, decision 61). The deployment's own state
    // (rules 1-6, returned beside) keeps its rule: a pod's committed readiness, so a finished
    // deployment does not turn back to `rolling_out` because a machine stopped answering;
    // `apps.status` and each `DeploymentStatus.apps` entry tell.
    let degraded = match base_state {
        S::Ready if growing => {
            (0..wanted).any(|o| !live_slots.contains(&o) && !grown.contains(&o))
                || super::lifecycle::degraded(c, &t.app)?
        }
        S::Ready => pod_row.is_some() && wanted > 0 && count(live_slots.len()) < wanted,
        S::RollingOut | S::Pending => !older_left && super::lifecycle::degraded(c, &t.app)?,
        _ => false,
    };
    let (app_state, app_message) = if degraded {
        (
            S::Degraded,
            Some(super::lifecycle::degraded_message(
                c,
                &t.app,
                live_any.len() as u64,
                u64::from(wanted),
            )?),
        )
    } else if base_state == S::Ready {
        (S::Ready, base_message.or(sentence))
    } else if stopped && base_state == S::Failed {
        (S::Stopped, base_message)
    } else {
        (base_state, base_message)
    };
    // The `AppStatus` entry is never `superseded` (rules 3-6 for the app's
    // current generation): a superseded deployment's entry keeps its own generation and the
    // counts, with the state and message `apps.status` gives now. An app that is gone wants
    // no pod (rule 5: `ready`), and its message says it was removed.
    (status.state, status.message) = if state != S::Superseded {
        (app_state, app_message)
    } else {
        match &decl {
            Some(d) => {
                let current = DeploymentTarget {
                    app: t.app.clone(),
                    incarnation: d.incarnation,
                    activation: None,
                    generation,
                    renewed: None,
                };
                let (now, _, _) = target_status(c, &current, now)?;
                (now.state, now.message)
            }
            None => (S::Ready, Some("app was removed".to_string())),
        }
    };
    // (1.2.2) A request-woken app at zero pods is asleep, not missing pods.
    if !stopped
        && replicas == 0
        && status.state == S::Ready
        && status.message.is_none()
        && let Some(d) = decl
            .as_ref()
            .filter(|d| super::wake::request_woken(&d.declared))
    {
        status.message = Some(super::wake::sleeping_message(c, &t.app, &d.declared)?);
    }
    if let Some(at) = t.renewed.filter(|_| state == S::Failed) {
        // This one only started the pods again. What failed is said of the app.
        let again = ready.iter().filter(|a| a.allocated_at >= at).count();
        let (state, message) = if stopped {
            (S::Stopped, None)
        } else if count(again) >= wanted {
            (S::Ready, None)
        } else {
            match disk_slots::restart_failed(c, &t.app, MAIN_POD, at, now)? {
                Some(why) => (S::Failed, Some(why)),
                None => (S::RollingOut, restarts),
            }
        };
        return Ok((status, state, message));
    }
    Ok((status, state, message))
}

/// `GET /v3/deployments/{id}` from one read transaction; `None` when the row
/// does not exist or was written before `not_before` (retention).
pub(crate) fn deployment_status(
    c: &Connection,
    seq: u64,
    not_before: Millis,
    now: Millis,
) -> Result<Option<wire::DeploymentStatus>> {
    use wire::DeploymentState as S;
    let row: Option<(String, i64, String, i64)> = c
        .query_row(
            "SELECT kind, revision, targets, created_at FROM deployment WHERE seq = ?1",
            [db::i(seq)],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
        )
        .optional()?;
    let Some((kind, revision, targets, created_at)) = row else {
        return Ok(None);
    };
    if created_at < not_before {
        return Ok(None);
    }
    let targets: Vec<DeploymentTarget> = serde_json::from_str(&targets)
        .map_err(|e| Error::internal(format!("bad stored deployment targets: {e}")))?;
    let mut apps = Vec::with_capacity(targets.len());
    let mut states = Vec::with_capacity(targets.len());
    for t in &targets {
        let (status, state, message) = target_status(c, t, now)?;
        apps.push(status);
        states.push((t.app.clone(), state, message));
    }
    let (state, message) = if !matches!(kind.as_str(), "app" | "batch") {
        (S::Ready, None)
    } else {
        // batch rule (for one app it is that app's state).
        let first = |s: S| states.iter().find(|(_, x, _)| *x == s);
        let named = |hit: &(String, S, Option<String>)| {
            Some(match &hit.2 {
                Some(m) if states.len() > 1 => format!("{}: {m}", hit.0),
                Some(m) => m.clone(),
                None => hit.0.clone(),
            })
        };
        if let Some(hit) = first(S::Failed) {
            (S::Failed, named(hit))
        } else if let Some(hit) = first(S::Superseded) {
            (S::Superseded, named(hit))
        } else if let Some(hit) = first(S::Stopped) {
            (S::Stopped, named(hit))
        } else if states.iter().all(|(_, s, _)| *s == S::Ready) {
            (S::Ready, None)
        } else if states
            .iter()
            .any(|(_, s, _)| matches!(s, S::RollingOut | S::Ready))
        {
            (S::RollingOut, None)
        } else {
            (S::Pending, None)
        }
    };
    Ok(Some(wire::DeploymentStatus {
        deployment_id: deployment_id(seq),
        revision: db::u(revision),
        state,
        apps,
        message,
    }))
}

// ───────────────────────────── DeployResources ─────────────────────────────

/// One app of a deploy or rollback, after its pins are settled.
struct Candidate {
    id: String,
    /// `apps[i].` for a batch, `""` otherwise: the path prefix of its errors.
    prefix: String,
    declared: Value,
    spec: wire::App,
    pins: StoredPins,
    hash: Vec<u8>,
    stored: Option<AppDeclRow>,
    /// The request's index of each sorted `handlers` / `routes` entry (empty: a rollback).
    order: RequestOrder,
    why: steps::Why,
    /// A new version whether or not anything differs.
    forced: bool,
}

impl Candidate {
    fn changed(&self) -> bool {
        self.forced
            || self
                .stored
                .as_ref()
                .is_none_or(|s| s.normalized_hash != self.hash)
    }
    /// The path of an error about this app: the batch prefix, and the request's own index
    /// in place of a normalized (sorted) `handlers[n]` or `routes[n]`.
    fn path(&self, p: &str) -> String {
        format!("{}{}", self.prefix, self.order.path(p))
    }
}

/// The no-op hash: the canonical normalized declaration plus the canonical
/// image -> pinned reference map. Platforms are registry facts of the digest, not part of it.
pub(super) fn effective_hash(declared: &Value, pins: &StoredPins) -> Vec<u8> {
    let images = serde_json::to_value(plain_images(pins)).unwrap_or(Value::Null);
    let mut ctx = aws_lc_rs::digest::Context::new(&aws_lc_rs::digest::SHA256);
    ctx.update(&crate::contract::normalize::canonical_bytes(declared));
    ctx.update(b"\n");
    ctx.update(&crate::contract::normalize::canonical_bytes(&images));
    ctx.finish().as_ref().to_vec()
}

fn parse_declared(prefix: &str, declared: &Value) -> Result<wire::App> {
    wire::from_value(declared).map_err(|e| {
        if prefix.is_empty() {
            e
        } else {
            wire::prefix_path(prefix.trim_end_matches('.'), e)
        }
    })
}

pub(super) fn deploy_apps(ctx: &Ctx<'_>, apps: &[&AppDecl]) -> Response {
    let current = cluster_revision(ctx.c)?;
    if apps.is_empty() {
        return Err(Error::invalid_at("apps", "at least one app is required"));
    }
    let mut candidates = Vec::with_capacity(apps.len());
    for (i, d) in apps.iter().enumerate() {
        let prefix = format!("apps[{i}].");
        let spec = parse_declared(&prefix, &d.declared)?;
        if spec.id != d.id {
            return Err(Error::invalid_at(
                format!("{prefix}id"),
                "does not match the app being deployed",
            ));
        }
        let stored = load_decl(ctx.c, &d.id)?;
        let mut pins = StoredPins::new();
        for (image, pin) in &d.images {
            let p = match pin {
                ImagePin::Resolved {
                    reference,
                    architectures,
                } => StoredPin {
                    reference: reference.clone(),
                    platforms: architectures.clone(),
                },
                ImagePin::Reuse => stored
                    .as_ref()
                    .and_then(|s| s.resolved_images.get(image))
                    .cloned()
                    .ok_or_else(|| {
                        Error::conflict(format!(
                            "the pinned digest of image {image:?} changed concurrently; retry"
                        ))
                    })?,
            };
            pins.insert(image.clone(), p);
        }
        let hash = effective_hash(&d.declared, &pins);
        candidates.push(Candidate {
            id: d.id.clone(),
            prefix,
            declared: d.declared.clone(),
            spec,
            pins,
            hash,
            stored,
            order: d.order.clone(),
            why: steps::Why::Deploy,
            forced: ctx.batch.as_ref().is_some_and(|b| b.redeploy),
        });
    }
    commit(ctx, "batch", current, candidates)
}

/// Steps 3-7 of change-map 2.4 for settled candidates (deploy and rollback).
fn commit(ctx: &Ctx<'_>, kind: &str, current: u64, candidates: Vec<Candidate>) -> Response {
    validate_state(ctx, &candidates)?;
    let any_changed = candidates.iter().any(Candidate::changed);
    let revision = if any_changed {
        bump_cluster_revision(ctx)?
    } else {
        current
    };
    let mut targets = Vec::with_capacity(candidates.len());
    let mut changes = Vec::new();
    let mut actions = Vec::with_capacity(candidates.len());
    for cand in &candidates {
        if !cand.changed() {
            let stored = cand
                .stored
                .as_ref()
                .ok_or_else(|| Error::internal("no stored app"))?;
            // P7: a redeploy, even an unchanged one, retries the app's failed volumes.
            if ctx.batch.is_none() {
                super::volumes::retry_failed(ctx, &cand.id)?;
            }
            targets.push(DeploymentTarget {
                app: cand.id.clone(),
                incarnation: stored.incarnation,
                activation: super::activation::load(ctx.c, &cand.id)?.map(|a| a.id),
                generation: pod_generation(ctx.c, &cand.id)?,
                renewed: None,
            });
            actions.push(wire::DeploymentAction::Unchanged);
            continue;
        }
        let incarnation = match &cand.stored {
            Some(s) => s.incarnation,
            None => {
                steps::created(ctx, &cand.id)?;
                next_meta(ctx.c, "incarnation_seq")?
            }
        };
        // (1.2.3) A relabel cuts the app's usage records here.
        if let Some(s) = &cand.stored {
            super::usage::relabeled(
                ctx,
                "app",
                &cand.id,
                &super::usage::declared_labels(&s.declared),
                &super::usage::declared_labels(&cand.declared),
            )?;
        }
        write_decl(
            ctx.c,
            &AppDeclRow {
                app: cand.id.clone(),
                incarnation,
                declared: cand.declared.clone(),
                normalized_hash: cand.hash.clone(),
                resolved_images: cand.pins.clone(),
                revision,
            },
        )?;
        let m = materialize_app(ctx, cand, incarnation)?;
        append_revision(ctx, "app", &cand.id, revision, &cand.declared, &cand.pins)?;
        let after_images = plain_images(&cand.pins);
        let before_images = cand
            .stored
            .as_ref()
            .map(|s| plain_images(&s.resolved_images));
        let mut app_changes = crate::contract::validate::app::changes(
            &cand.id,
            cand.stored
                .as_ref()
                .zip(before_images.as_ref())
                .map(|(s, i)| crate::contract::validate::Pinned {
                    declared: &s.declared,
                    resolved_images: i,
                }),
            Some(crate::contract::validate::Pinned {
                declared: &cand.declared,
                resolved_images: &after_images,
            }),
        );
        for c in &mut app_changes {
            if c.kind == "app" {
                c.requires_rollout = m.requires_rollout;
            }
        }
        changes.extend(app_changes);
        if cand.stored.is_none() {
            ctx.event(
                event_type::APP_CREATED,
                json!({"app_id": cand.id, "revision": revision, "generation": m.generation}),
            )?;
            actions.push(wire::DeploymentAction::Created);
        } else {
            ctx.event(
                event_type::APP_UPDATED,
                json!({
                    "app_id": cand.id, "revision": revision, "generation": m.generation,
                    "requires_rollout": m.requires_rollout,
                }),
            )?;
            actions.push(wire::DeploymentAction::Updated);
        }
        targets.push(DeploymentTarget {
            app: cand.id.clone(),
            incarnation,
            activation: super::activation::load(ctx.c, &cand.id)?.map(|a| a.id),
            generation: m.generation,
            renewed: None,
        });
    }
    let (resource_id, app_id, action) = if kind == "app" {
        let id = candidates[0].id.clone();
        (id.clone(), Some(id), actions[0])
    } else {
        let mut ids: Vec<&str> = candidates.iter().map(|c| c.id.as_str()).collect();
        ids.sort_unstable();
        let action = if !any_changed {
            wire::DeploymentAction::Unchanged
        } else if actions
            .iter()
            .all(|a| *a == wire::DeploymentAction::Created)
        {
            wire::DeploymentAction::Created
        } else {
            wire::DeploymentAction::Updated
        };
        (ids.join(","), None, action)
    };
    // P8: new handlers start after this deploy's own events.
    super::handlers::handlers_deployed(ctx)?;
    if ctx.batch.is_none() {
        super::batch::public_changes(&mut changes);
    }
    let id = record_deployment(ctx, kind, &resource_id, revision, &targets)?;
    deployment_outcome(wire::Deployment {
        id,
        kind: if kind == "app" {
            wire::DeploymentKind::App
        } else {
            wire::DeploymentKind::Batch
        },
        resource_id,
        app_id,
        revision,
        action,
        changes,
    })
}

fn deployment_outcome(d: wire::Deployment) -> Response {
    Ok(Outcome::Deployment {
        deployment: serde_json::to_value(d)?,
    })
}

fn pod_generation(c: &Connection, app: &str) -> Result<u64> {
    Ok(db::get_resource(c, Kind::Pod, app, MAIN_POD)?
        .map(|r| r.generation)
        .unwrap_or(0))
}

/// The failure of a commit-time check that comes first in the request body ("the
/// first error in document order", decision 42). The checks look at the normalized (sorted)
/// declaration, so each failure is offered here with its request path and the one with the
/// smallest [`document_position`](crate::contract::normalize::document_position) wins, whatever
/// check found it; between equal positions the one offered first. A failure without a path
/// comes after every failure with one.
#[derive(Default)]
struct FirstError(Option<((bool, Vec<crate::contract::normalize::PathSeg>), Error)>);

impl FirstError {
    fn offer(&mut self, e: Error) {
        let at = (
            e.path.is_none(),
            e.path
                .as_deref()
                .map(crate::contract::normalize::document_position)
                .unwrap_or_default(),
        );
        if self.0.as_ref().is_none_or(|(first, _)| at < *first) {
            self.0 = Some((at, e));
        }
    }

    fn result(self) -> Result<()> {
        match self.0 {
            Some((_, e)) => Err(e),
            None => Ok(()),
        }
    }
}

/// Change-map 2.4 step 3 for the changed candidates. Any failure rejects the command; the one
/// reported is the first in document order ([`FirstError`]).
fn validate_state(ctx: &Ctx<'_>, candidates: &[Candidate]) -> Result<()> {
    let mut first = FirstError::default();
    let in_batch: BTreeSet<&str> = candidates.iter().map(|c| c.id.as_str()).collect();
    // Routes: one owner per (domain, path) across the batch and the committed apps. The
    // first app of the batch that declares a pair owns it.
    let mut claimed: BTreeMap<(String, String), &str> = BTreeMap::new();
    for cand in candidates {
        for (j, r) in cand.spec.routes.iter().enumerate() {
            let key = (r.domain.clone(), r.path.clone());
            match claimed.get(&key) {
                Some(owner) if *owner != cand.id => first.offer(route_taken(cand, j, r, owner)),
                Some(_) => {}
                None => {
                    claimed.insert(key, &cand.id);
                }
            }
        }
    }
    for cand in candidates.iter().filter(|c| c.changed()) {
        for (path, secret) in crate::contract::validate::secret_refs(&cand.declared) {
            if db::get_secret(ctx.c, &secret)?.is_none() {
                first.offer(Error::invalid_at(
                    cand.path(&path),
                    format!("secret {secret:?} does not exist"),
                ));
            }
        }
        for (j, r) in cand.spec.routes.iter().enumerate() {
            let mut st = ctx.c.prepare_cached(
                "SELECT app FROM resource WHERE kind = 'route'
                 AND json_extract(spec, '$.domain') = ?1 AND json_extract(spec, '$.path') = ?2",
            )?;
            let owners = st
                .query_map(params![r.domain, r.path], |row| row.get::<_, String>(0))?
                .collect::<rusqlite::Result<Vec<String>>>()?;
            if let Some(owner) = owners
                .iter()
                .find(|o| o.as_str() != cand.id && !in_batch.contains(o.as_str()))
            {
                first.offer(route_taken(cand, j, r, owner));
            }
        }
        // A volume removed without `retain` is deleted, not taken back by a redeploy.
        for (path, v) in &cand.spec.volumes {
            if super::volumes::being_deleted(ctx.c, &cand.id, &v.name)? {
                let key = serde_json::to_string(path).unwrap_or_default();
                let path = cand.path(&format!("volumes[{key}]"));
                first.offer(
                    Error::conflict(format!(
                        "{path}: volume {:?} was removed without retain and is still being \
                         deleted; declare it again once its deletion is done",
                        v.name
                    ))
                    .with_path(path),
                );
            }
        }
        if let Some(stored) = &cand.stored {
            let before = parse_declared("", &stored.declared)?;
            let old: BTreeMap<&str, &wire::VolumeDecl> = before
                .volumes
                .values()
                .map(|v| (v.name.as_str(), v))
                .collect();
            for (path, v) in &cand.spec.volumes {
                let Some(prev) = old.get(v.name.as_str()) else {
                    continue;
                };
                let key = serde_json::to_string(path).unwrap_or_default();
                if prev.kind != v.kind {
                    first.offer(Error::invalid_at(
                        cand.path(&format!("volumes[{key}].type")),
                        format!(
                            "volume {:?} exists with another type; remove it first",
                            v.name
                        ),
                    ));
                }
                if let (Some(was), Some(now)) = (prev.size, v.size) {
                    if now < was {
                        first.offer(Error::invalid_at(
                            cand.path(&format!("volumes[{key}].size")),
                            format!("cannot shrink volume {:?} from {was} bytes", v.name),
                        ));
                    }
                }
            }
        }
    }
    let changed: Vec<(&str, &wire::App)> = candidates
        .iter()
        .filter(|c| c.changed())
        .map(|c| (c.id.as_str(), &c.spec))
        .collect();
    let prefixes: Vec<&str> = candidates
        .iter()
        .filter(|c| c.changed())
        .map(|c| c.prefix.as_str())
        .collect();
    check_shared_volume_handlers(ctx, &changed, &prefixes, &mut first)?;
    let orders: Vec<&RequestOrder> = candidates
        .iter()
        .filter(|c| c.changed())
        .map(|c| &c.order)
        .collect();
    check_handler_room(ctx, &changed, &prefixes, &orders, &mut first)?;
    first.result()
}

fn route_taken(cand: &Candidate, j: usize, r: &wire::Route, owner: &str) -> Error {
    let path = cand.path(&format!("routes[{j}]"));
    Error::conflict(format!(
        "{path}: route {}{} is owned by app {owner:?}",
        r.domain, r.path
    ))
    .with_path(path)
}

/// External coverage is checked against the entire final graph in responders.rs.
/// Against the stored volume rows (declared or retained): the same type, never smaller, and a
/// local persistent volume grows only if every machine storing one of its slots has the
/// growth free (EDGE-024, `conflict` naming the machine, the needed and the free size): in
/// its accounted disk and, for a v3 deploy, on the file system it measured before the proposal.
/// extend here: P7
fn check_shared_volume_handlers(
    ctx: &Ctx<'_>,
    apps: &[(&str, &wire::App)],
    prefixes: &[&str],
    first: &mut FirstError,
) -> Result<()> {
    let at = |i: usize, path: &str, field: &str| {
        let key = serde_json::to_string(path).unwrap_or_default();
        format!(
            "{}volumes[{key}].{field}",
            prefixes.get(i).copied().unwrap_or("")
        )
    };
    // A volume declared again over a retained one (its app removed it, or the app itself
    // was removed) takes its data back: the same type, never smaller.
    // EDGE-024: a local persistent volume that grows needs the difference free on every
    // machine storing one of its slots (`volume_home`; a slot not placed yet needs no room
    // now): machine -> (bytes needed, path and volume of the first growth there).
    let mut growth: BTreeMap<MachineId, (u64, String, String)> = BTreeMap::new();
    // And the real free disk those machines reported before a v3 deploy was proposed
    // (`DeploymentBatch::measured`; a machine that did not answer is not in it): machine ->
    // (bytes needed, bytes free, path and volume of the first growth there).
    let measured = ctx.batch.as_ref().map_or(&[][..], |w| &w.measured[..]);
    let mut on_disk: BTreeMap<MachineId, (u128, u64, String, String)> = BTreeMap::new();
    for (i, (id, app)) in apps.iter().enumerate() {
        for (path, v) in &app.volumes {
            let Some((kept, _)) = db::get_typed::<Volume>(ctx.c, Kind::Volume, id, &v.name)? else {
                continue;
            };
            let kept_kind = match kept.kind {
                VolumeType::Persistent if kept.driver.name == "local" => wire::VolumeType::Local,
                VolumeType::Persistent => wire::VolumeType::Persistent,
                VolumeType::Shared => wire::VolumeType::Shared,
                VolumeType::Ephemeral | VolumeType::Memory => wire::VolumeType::Ephemeral,
            };
            if kept_kind != v.kind {
                first.offer(Error::invalid_at(
                    at(i, path, "type"),
                    format!(
                        "volume {:?} exists with another type; remove it first",
                        v.name
                    ),
                ));
                continue;
            }
            let was = kept.size.as_deref().and_then(|s| parse_bytes(s).ok());
            if was != v.size && v.kind != wire::VolumeType::Ephemeral {
                // Usage (plan `cluster/usage.md`, Disk): the old size is charged up to this
                // change, the new one from it (rolled back with the command if it fails).
                super::usage::settle_volume(ctx, id, &v.name)?;
            }
            if let (Some(was), Some(now)) = (was, v.size) {
                if now < was {
                    first.offer(Error::invalid_at(
                        at(i, path, "size"),
                        format!("cannot shrink volume {:?} from {was} bytes", v.name),
                    ));
                }
                if grows_locally(&kept, now) {
                    let homes = volume_homes(ctx.c, id, &v.name)?;
                    for m in &homes {
                        let e = growth
                            .entry(*m)
                            .or_insert_with(|| (0, at(i, path, "size"), v.name.clone()));
                        e.0 = e.0.saturating_add(now - was);
                    }
                    // The same growth against what each storing machine measured on its disk
                    // before the proposal: every slot there needs the new size, less the bytes
                    // the copies there already hold.
                    let mut slots: BTreeMap<MachineId, u64> = BTreeMap::new();
                    for m in homes {
                        *slots.entry(m).or_default() += 1;
                    }
                    for (m, n) in slots {
                        let Some(u) = measured
                            .iter()
                            .find(|u| u.machine == m && u.app == *id && u.volume == v.name)
                        else {
                            continue;
                        };
                        let need = (u128::from(now) * u128::from(n.max(u.copies)))
                            .saturating_sub(u128::from(u.held_bytes));
                        let e = on_disk.entry(m).or_insert_with(|| {
                            (0, u.free_bytes, at(i, path, "size"), v.name.clone())
                        });
                        e.0 = e.0.saturating_add(need);
                        e.1 = e.1.min(u.free_bytes);
                    }
                }
            }
        }
    }
    let size = crate::contract::units::canonical_size;
    for (m, (needed, path, name)) in growth {
        // A slot whose machine is gone holds no data anywhere and stays pending (FT-304).
        let Some(rec) = db::get_machine(ctx.c, m)? else {
            continue;
        };
        let free =
            super::machines::machine_resources(ctx.c, &rec, super::machines::Volumes::Declared)?
                .available()
                .2;
        if i128::from(needed) > free {
            first.offer(
                Error::conflict(format!(
                    "{path}: growing volume {name:?} needs {} more disk on machine {m}, which has {} free",
                    size(needed),
                    size(u64::try_from(free.max(0)).unwrap_or(u64::MAX)),
                ))
                .with_path(path),
            );
        }
    }
    for (m, (needed, free, path, name)) in on_disk {
        if needed > u128::from(free) {
            first.offer(
                Error::conflict(format!(
                    "{path}: growing volume {name:?} needs {} more disk on machine {m}, whose \
                     file system has {} free",
                    size(u64::try_from(needed).unwrap_or(u64::MAX)),
                    size(free),
                ))
                .with_path(path),
            );
        }
    }
    Ok(())
}

/// The name and size of every `local` volume with a size in a normalized app declaration.
pub(super) fn local_volumes(declared: &Value) -> Vec<(String, u64)> {
    declared["volumes"]
        .as_object()
        .into_iter()
        .flat_map(|m| m.values())
        .filter_map(|v| wire::from_value::<wire::VolumeDecl>(v).ok())
        .filter(|v| v.kind == wire::VolumeType::Local)
        .filter_map(|v| Some((v.name, v.size?)))
        .collect()
}

/// Whether `now` grows the stored volume `kept`, a `local` persistent volume whose slots
/// keep their data on the machines that store them (EDGE-024).
fn grows_locally(kept: &Volume, now: u64) -> bool {
    let was = kept.size.as_deref().and_then(|s| parse_bytes(s).ok());
    was.is_some_and(|was| now > was) && super::machines::local_volume_size(kept).1
}

/// The machine of every slot of volume `name` of `app` that stores its data (`volume_home`),
/// one entry per slot.
fn volume_homes(c: &Connection, app: &str, name: &str) -> Result<Vec<MachineId>> {
    let mut st =
        c.prepare_cached("SELECT machine FROM volume_home WHERE scope = ?1 AND volume = ?2")?;
    let homes = st
        .query_map(params![app, name], |r| r.get::<_, String>(0))?
        .collect::<rusqlite::Result<Vec<String>>>()?;
    Ok(homes.iter().filter_map(|m| m.parse().ok()).collect())
}

/// EDGE-024: a `local` persistent volume that a deploy grows, and the machines storing its
/// slots, which the API node asks for their disk before it proposes the deploy.
pub(crate) struct LocalGrowth {
    pub app: String,
    pub volume: String,
    pub scope: VolumeScope,
    pub machines: Vec<MachineRecord>,
}

/// The [`LocalGrowth`]s of `apps` against the committed volume rows; the same growths
/// [`check_shared_volume_handlers`] checks in apply.
pub(super) fn local_growths(c: &Connection, apps: &[&AppDecl]) -> Result<Vec<LocalGrowth>> {
    let mut out = Vec::new();
    for d in apps {
        for (name, now) in local_volumes(&d.declared) {
            let Some((kept, _)) = db::get_typed::<Volume>(c, Kind::Volume, &d.id, &name)? else {
                continue;
            };
            if !grows_locally(&kept, now) {
                continue;
            }
            let ids: BTreeSet<MachineId> = volume_homes(c, &d.id, &name)?.into_iter().collect();
            let mut machines = Vec::with_capacity(ids.len());
            for id in ids {
                machines.extend(db::get_machine(c, id)?);
            }
            out.push(LocalGrowth {
                app: d.id.clone(),
                volume: name,
                scope: kept.scope,
                machines,
            });
        }
    }
    Ok(out)
}

/// Call site for the handlers package (P8): the app's largest handler `cpu`/`memory` plus the
/// handler reservations of every other app must fit each controller, else `invalid` at `<prefix>handlers[i].pod_spec.cpu` / `.memory`.
/// (P8) Apps are added in command order to the reservation of the unchanged apps; the first
/// app that makes it exceed some controller's allocatable (capacity minus the system
/// reservation; pods placed there do not count) is refused at its largest handler, named by
/// its index in the request (`orders`), the first one the request lists among equal
/// handlers. A controller that has not measured its resources yet (all zero) is not checked.
fn check_handler_room(
    ctx: &Ctx<'_>,
    apps: &[(&str, &wire::App)],
    prefixes: &[&str],
    orders: &[&RequestOrder],
    first: &mut FirstError,
) -> Result<()> {
    if apps.iter().all(|(_, a)| a.handlers.is_empty()) {
        return Ok(());
    }
    let mut controllers = Vec::new();
    for m in db::all_machines(ctx.c)? {
        let a = m.info.allocatable;
        if (a.cpu_milli > 0 || a.memory_bytes > 0) && super::machines::is_controller(ctx.c, m.id)? {
            controllers.push((m.id, a));
        }
    }
    // The reservation of every app this command leaves as it is.
    let (mut cpu, mut memory): (i64, i64) = {
        let mut st = ctx.c.prepare_cached(
            "SELECT app, MAX(cpu_milli), MAX(memory_bytes) FROM handler GROUP BY app",
        )?;
        let rows = st.query_map([], |r| {
            Ok((
                r.get::<_, String>(0)?,
                r.get::<_, i64>(1)?,
                r.get::<_, i64>(2)?,
            ))
        })?;
        let mut sum = (0i64, 0i64);
        for row in rows {
            let (app, c, m) = row?;
            if !apps.iter().any(|(id, _)| *id == app) {
                sum = (sum.0.saturating_add(c), sum.1.saturating_add(m));
            }
        }
        sum
    };
    let none = RequestOrder::default();
    for (k, ((id, app), prefix)) in apps.iter().zip(prefixes).enumerate() {
        let order = orders.get(k).copied().unwrap_or(&none);
        // (index in the request, value) of the largest; ties go to the one listed first.
        let largest = |f: &dyn Fn(&wire::HandlerDecl) -> u64| {
            app.handlers
                .iter()
                .enumerate()
                .map(|(n, h)| (order.handler(n), f(h)))
                .max_by_key(|(i, v)| (*v, std::cmp::Reverse(*i)))
        };
        let Some((ci, c)) = largest(&|h| cpu_milli(h.pod_spec.cpu)) else {
            continue;
        };
        let Some((mi, m)) = largest(&|h| h.pod_spec.memory) else {
            continue;
        };
        cpu = cpu.saturating_add(db::i(c));
        memory = memory.saturating_add(db::i(m));
        let refuse = |machine: &MachineId, path: String, need: String, have: String, what| {
            Error::invalid_at(
                format!("{prefix}{path}"),
                format!(
                    "the handlers of app {id:?} do not fit on controller {machine}: the handler \
                     reservation of every app would need {need} of {what}, the controller has \
                     {have} after its system reservation"
                ),
            )
        };
        // CPU and memory are offered separately: the one whose handler the request lists
        // first is reported, each at the first controller it does not fit.
        if let Some((machine, a)) = controllers.iter().find(|(_, a)| db::u(cpu) > a.cpu_milli) {
            first.offer(refuse(
                machine,
                format!("handlers[{ci}].pod_spec.cpu"),
                format!("{} cores", db::u(cpu) as f64 / 1000.0),
                format!("{} cores", a.cpu_milli as f64 / 1000.0),
                "CPU",
            ));
        }
        if let Some((machine, a)) = controllers
            .iter()
            .find(|(_, a)| db::u(memory) > a.memory_bytes)
        {
            first.offer(refuse(
                machine,
                format!("handlers[{mi}].pod_spec.memory"),
                format!("{} bytes", db::u(memory)),
                format!("{} bytes", a.memory_bytes),
                "memory",
            ));
        }
    }
    Ok(())
}

// ───────────────────────────── materialization ─────────────────────────────

/// What [`materialize_app`] did to the app's pods.
pub(crate) struct Materialized {
    /// The `main` pod's generation after the commit (0 for a handler-only app).
    pub generation: u64,
    /// The pod generation bumped: the change starts a rollout.
    pub requires_rollout: bool,
}

fn sha12(s: &str) -> String {
    hex::encode(aws_lc_rs::digest::digest(
        &aws_lc_rs::digest::SHA256,
        s.as_bytes(),
    ))[..12]
        .to_string()
}

/// Internal route row name of the public route `<domain><path>` (change-map 2.1).
pub fn route_row_name(domain: &str, path: &str) -> String {
    format!("r-{}", sha12(&format!("{domain}{path}")))
}

/// Internal job row name of the handler for `event` (change-map 2.1): `H-<12 hex>`. A cron
/// of the same app has a job row named by its `cron_id`, a lowercase DNS label, so the
/// upper-case `H` keeps the two apart for every valid cron id (`h-<12 hex>` included).
pub fn handler_job_name(event: &str) -> String {
    format!("H-{}", sha12(event))
}

/// (P8) Env name -> secret name of handler `job` of `app`, from the stored declaration (a
/// handler attempt gets these at their current versions, never the app's own).
pub(crate) fn handler_secret_env(
    c: &Connection,
    app: &str,
    job: &str,
) -> Result<BTreeMap<String, String>> {
    let Some(decl) = load_decl(c, app)? else {
        return Ok(BTreeMap::new());
    };
    let spec = parse_declared("", &decl.declared)?;
    Ok(spec
        .handlers
        .iter()
        .find(|h| handler_job_name(&h.event) == job)
        .map(|h| secret_env(&h.pod_spec))
        .unwrap_or_default())
}

/// The pinned reference of an image string (the image as declared when no pin exists, which
/// the scheduler then resolves itself).
fn pinned(pins: &StoredPins, image: &str) -> String {
    pins.get(image)
        .map(|p| p.reference.clone())
        .unwrap_or_else(|| image.to_string())
}

/// Plain env of a pod spec plus `PORT` / `METRICS_PORT` (both reserved).
fn plain_env(spec: &wire::PodSpec, with_ports: bool) -> Env {
    let mut env = Env::new();
    for (k, v) in &spec.env {
        if let wire::EnvValue::Plain(s) = v {
            env.insert(k.clone(), s.clone());
        }
    }
    if with_ports {
        if spec.port != 0 {
            env.insert("PORT".into(), spec.port.to_string());
        }
        if let Some(m) = spec.metrics_port {
            env.insert("METRICS_PORT".into(), m.to_string());
        }
    }
    env
}

/// Env name -> secret name of a pod spec's secret references.
fn secret_env(spec: &wire::PodSpec) -> BTreeMap<String, String> {
    spec.env
        .iter()
        .filter_map(|(k, v)| match v {
            wire::EnvValue::Secret(r) => Some((k.clone(), r.secret.clone())),
            wire::EnvValue::Plain(_) => None,
        })
        .collect()
}

fn resources(spec: &wire::PodSpec, disk: u64) -> Resources {
    Resources {
        requests: Some(Capacity {
            cpu: Some(spec.cpu),
            memory: Some(spec.memory.to_string()),
            gpu: 0,
            disk: (disk > 0).then(|| disk.to_string()),
        }),
        limits: Some(Capacity {
            cpu: Some(spec.max_cpu.unwrap_or(spec.cpu)),
            memory: Some(spec.max_memory.unwrap_or(spec.memory).to_string()),
            gpu: 0,
            disk: None,
        }),
        ..Default::default()
    }
}

fn check(probe: Probe, interval: &str, retries: u32) -> HealthCheck {
    HealthCheck {
        probe,
        interval: interval.into(),
        timeout: "2s".into(),
        retries,
    }
}

/// `health` -> startup, readiness and liveness (change-map 2.1): `GET <health>?probe=ready`
/// and `?probe=live`, else a TCP connect to `port`. The startup check is the readiness probe
/// tolerated for 5 minutes (2 s x 150), DECISIONS 11 ("first minutes" = 5 minutes).
fn probes(spec: &wire::PodSpec) -> (HealthCheck, HealthCheck, HealthCheck) {
    let (ready, live) = match &spec.health {
        Some(path) => (
            Probe::Http {
                path: format!("{path}?probe=ready"),
                port: Some(spec.port),
            },
            Probe::Http {
                path: format!("{path}?probe=live"),
                port: Some(spec.port),
            },
        ),
        None => (
            Probe::Tcp { port: spec.port },
            Probe::Tcp { port: spec.port },
        ),
    };
    (
        check(ready.clone(), "2s", 150),
        check(ready, "5s", 3),
        check(live, "10s", 3),
    )
}

/// `Autoscale` -> the internal pod autoscaling policy (P9, `scaling`): `min`/`max`, the
/// rules (CPU and memory targets turned from percent into a fraction of the pod maximum;
/// custom rules with their aggregation, source and `max_age`, defaults filled in),
/// the scale-down cooldown (`cooldown`) and the scale-up cooldown, both in ms.
pub(crate) fn materialize_autoscale(a: &wire::Autoscale) -> Result<Autoscaling> {
    let mut metrics = Vec::with_capacity(a.rules.len());
    for m in &a.rules {
        let target = || {
            m.target
                .as_f64()
                .ok_or_else(|| Error::invalid("invalid scaling target"))
        };
        metrics.push(match m.kind {
            wire::MetricType::Cpu => Metric::Cpu {
                target: target()? / 100.0,
            },
            wire::MetricType::Memory => Metric::Memory {
                target: target()? / 100.0,
            },
            wire::MetricType::Requests => {
                Metric::Requests {
                    target: m.target.as_u64().filter(|&n| n > 0).ok_or_else(|| {
                        Error::invalid("requests target must be a positive integer")
                    })?,
                }
            }
            wire::MetricType::Custom => Metric::Custom {
                name: m.name.clone().unwrap_or_default(),
                target: target()?,
                aggregation: match m.aggregation {
                    Some(wire::Aggregation::Mean) => ScaleAggregation::Mean,
                    Some(wire::Aggregation::Total) | None => ScaleAggregation::Total,
                },
                source: match m.source {
                    Some(wire::MetricSource::External) => ScaleSource::External,
                    Some(wire::MetricSource::App) | None => ScaleSource::App,
                },
                max_age: Some(
                    m.max_age
                        .map_or(60_000, |ms| Millis::try_from(ms).unwrap_or(Millis::MAX)),
                ),
            },
        });
    }
    Ok(Autoscaling {
        min_replicas: a.min,
        max_replicas: a.max.unwrap_or(u32::MAX),
        metrics,
        cooldown: format!("{}ms", a.scale_down_cooldown),
        scale_up_cooldown: Some(format!("{}ms", a.scale_up_cooldown)),
        idle_timeout: None,
        paused: false,
    })
}

/// The replica count to commit: a fixed `scale`, or for `Autoscale` the current (autoscaled)
/// count clamped to the new bounds (`min` for a new app).
fn replicas(scale: Option<&wire::Scale>, current: Option<u32>) -> u32 {
    match scale {
        Some(wire::Scale::Fixed(n)) => *n,
        Some(wire::Scale::Autoscale(a)) => match current {
            Some(n) => n.clamp(a.min, a.max.unwrap_or(u32::MAX).max(a.min)),
            None => a.min,
        },
        None => 0,
    }
}

/// What the pods of `app` run, without their number.
fn pod_template(app: &wire::App, spec: &wire::PodSpec, pins: &StoredPins) -> Pod {
    let (startup, readiness, liveness) = probes(spec);
    let mounts = app.volumes.iter().map(|(path, v)| Mount {
        volume: v.name.clone(),
        path: path.clone(),
        read_only: false,
    });
    Pod {
        files: spec.files.clone(),
        name: MAIN_POD.into(),
        image: pinned(pins, &spec.image),
        image_credentials: spec.image_credentials.clone(),
        replicas: 0,
        resources: Some(resources(spec, 0)),
        placement: (!spec.requires.is_empty()).then(|| Placement {
            selector: Some(MachineSelector {
                labels: spec.requires.clone(),
                architecture: None,
            }),
            ..Default::default()
        }),
        command: spec.command.clone().unwrap_or_default(),
        args: Vec::new(),
        env: plain_env(spec, true),
        ports: (spec.port != 0).then_some(spec.port).into_iter().collect(),
        mounts: mounts.collect(),
        startup: (spec.port != 0).then_some(startup),
        readiness: (spec.port != 0).then_some(readiness),
        liveness: (spec.port != 0).then_some(liveness),
        lifecycle: Some(Lifecycle {
            grace_period: format!("{}ms", spec.stop_timeout),
            ..Default::default()
        }),
        autoscaling: None,
    }
}

/// The containers that a declaration asks for: two that differ here are two versions. `None`: the
/// declaration has no pods, or this daemon cannot read it.
pub(super) fn containers(declared: &Value, pins: &StoredPins) -> Option<Value> {
    let app = parse_declared("", declared).ok()?;
    let spec = app.pod_spec.as_ref()?;
    containers_of(&pod_template(&app, spec, pins), &secret_env(spec)).ok()
}

/// See [`containers`].
pub(super) fn containers_of(pod: &Pod, secrets: &BTreeMap<String, String>) -> Result<Value> {
    Ok(json!({"pod": workloads::container_view(pod)?, "secrets": secrets}))
}

/// Writes one resource row with the generation rule for non-pod rows (+1 on change).
fn upsert_row(ctx: &Ctx<'_>, kind: Kind, app: &str, name: &str, spec: &Value) -> Result<()> {
    let generation = match db::get_resource(ctx.c, kind, app, name)? {
        None => 1,
        Some(old) if &old.spec != spec => old.generation + 1,
        Some(old) => old.generation,
    };
    db::write_resource(ctx.c, kind, app, name, spec, generation)
}

/// Materializes the declaration of `id` into the internal rows (change-map 2.1). Called in
/// the apply of `DeployResources`/`RollbackApp` after `app_decl` is written. `pins` maps each image
/// string of `app` to its pinned reference. Runtime state (the `stopped` flags, the autoscaled
/// count) is kept from the existing rows.
fn materialize_app(ctx: &Ctx<'_>, cand: &Candidate, incarnation: u64) -> Result<Materialized> {
    let (id, app, pins) = (cand.id.as_str(), &cand.spec, &cand.pins);
    let c = ctx.c;
    // ── (app, X, X)
    let existing_app = db::get_resource(c, Kind::App, "", id)?;
    let old_app: Option<App> = existing_app.as_ref().map(db::typed).transpose()?;
    let mut a = App {
        name: id.to_string(),
        secrets: app.pod_spec.as_ref().map(secret_env).unwrap_or_default(),
        ..Default::default()
    };
    a.stopped = old_app.as_ref().is_some_and(|o| o.stopped);
    let secrets_changed = old_app.as_ref().is_some_and(|o| o.secrets != a.secrets);
    let app_value = serde_json::to_value(&a)?;
    let app_generation = match &existing_app {
        None => 1,
        Some(row) if row.spec != app_value => row.generation + 1,
        Some(row) => row.generation,
    };
    db::write_resource(c, Kind::App, "", id, &app_value, app_generation)?;
    super::activation::deploy(ctx, id, app.max_runtime, a.stopped)?;
    if existing_app.is_none() {
        // EDGE-019: an app created again under an old name shows
        // no finished run of the removed one.
        for sql in [
            "DELETE FROM job_run WHERE id IN (SELECT id FROM run WHERE app = ?1 AND done = 1 AND id NOT IN (SELECT id FROM run_trigger))",
            "DELETE FROM job_attempt WHERE id IN (SELECT id FROM run WHERE app = ?1 AND done = 1 AND id NOT IN (SELECT id FROM run_trigger))",
            "DELETE FROM run WHERE app = ?1 AND done = 1 AND id NOT IN (SELECT id FROM run_trigger)",
        ] {
            c.execute(sql, [id])?;
        }
    }

    // ── (volume, X, <name>)
    let mut wanted_volumes = BTreeSet::new();
    for (path, v) in &app.volumes {
        wanted_volumes.insert(v.name.clone());
        super::held::declared(c, id, Kind::Volume, &v.name)?;
        let (kind, scope, driver) = match v.kind {
            wire::VolumeType::Ephemeral => (VolumeType::Ephemeral, VolumeScope::Pod, "local"),
            wire::VolumeType::Local => (VolumeType::Persistent, VolumeScope::Pod, "local"),
            wire::VolumeType::Persistent => (VolumeType::Persistent, VolumeScope::Pod, "external"),
            wire::VolumeType::Shared => (VolumeType::Shared, VolumeScope::App, "nfs"),
        };
        // Disk: a local volume's `size` is reserved once, by the scheduler's and the apply's
        // volume accounting (`machines::pod_volume_disk`, `volume_home` for stored data), so
        // it is not part of the pod's own requests (P7, the double count of 1.1.0).
        let row = Volume {
            name: v.name.clone(),
            app: None,
            kind,
            scope,
            size: v.size.map(|s| s.to_string()),
            driver: StorageDriver {
                name: driver.into(),
                // The mount path stays with the row: a retained volume still names it.
                config: BTreeMap::from([(
                    super::volumes::MOUNT_PATH_KEY.to_string(),
                    path.clone(),
                )]),
            },
            retain: v.retain,
        };
        upsert_row(ctx, Kind::Volume, id, &v.name, &serde_json::to_value(&row)?)?;
        if driver != "local" {
            super::volumes::volume_declared(ctx, id, &v.name, &app.labels, incarnation)?;
        } else if v.kind == wire::VolumeType::Local {
            ctx.c.execute(
                "UPDATE local_disk SET removed_at=NULL WHERE app=?1 AND name=?2 AND deleting=0",
                params![id, v.name],
            )?;
        }
    }
    for row in db::list_kind_app(c, Kind::Volume, id)? {
        if !wanted_volumes.contains(&row.name)
            && !super::held::hold(c, id, Kind::Volume, &row.name)?
        {
            drop_volume(ctx, id, row)?;
        }
    }
    // A redeploy retries the app's failed volume requests (plan `cluster/app/volumes.md`).
    super::volumes::retry_failed(ctx, id)?;

    // ── (route, X, r-<12 hex>)
    // Before the pod: a route this deploy drops goes with its receipt before any pod it served
    // stops, so the drop commits `app.updated` and no `route.failed`.
    let mut wanted_routes = BTreeSet::new();
    if let Some(spec) = &app.pod_spec {
        let sandbox_domain = if app.routes.is_empty() {
            None
        } else {
            super::sandboxes::config(c)?.domain
        };
        for r in &app.routes {
            if let Some(domain) = &sandbox_domain {
                super::sandboxes::check_route(domain, &r.domain)?;
            }
            let name = route_row_name(&r.domain, &r.path);
            let route = Route {
                name: name.clone(),
                app: None,
                domain: r.domain.clone(),
                target: format!("{MAIN_POD}:{}", spec.port),
                https: match r.https {
                    wire::Https::On => Https::Bool(true),
                    wire::Https::Off => Https::Bool(false),
                    wire::Https::Internal => Https::Named(HttpsNamed::Internal),
                },
                path: r.path.clone(),
            };
            upsert_row(ctx, Kind::Route, id, &name, &serde_json::to_value(&route)?)?;
            wanted_routes.insert(name);
        }
    }
    for row in db::list_kind_app(c, Kind::Route, id)? {
        if !wanted_routes.contains(&row.name) {
            workloads::delete_key(ctx, &(Kind::Route, id.to_string(), row.name))?;
        }
    }

    // ── (pod, X, "main")
    let pod_row = db::get_resource(c, Kind::Pod, id, MAIN_POD)?;
    let mut generation = 0;
    let mut requires_rollout = false;
    match &app.pod_spec {
        Some(spec) => {
            let old_pod: Option<Pod> = pod_row.as_ref().map(db::typed).transpose()?;
            let mut pod = Pod {
                replicas: replicas(app.scale.as_ref(), old_pod.as_ref().map(|p| p.replicas)),
                autoscaling: match &app.scale {
                    Some(wire::Scale::Autoscale(policy)) => Some(materialize_autoscale(policy)?),
                    _ => None,
                },
                ..pod_template(app, spec, pins)
            };
            check_replica_names(MAIN_POD, pod.replicas)?;
            let (g, bumped) = match (&pod_row, &old_pod) {
                (Some(row), Some(old)) => {
                    // With steps, other secrets are a new version like any other.
                    if cand.forced
                        || (secrets_changed && app.rollout.is_some())
                        || workloads::container_view(old)? != workloads::container_view(&pod)?
                    {
                        (row.generation + 1, true)
                    } else {
                        (row.generation, false)
                    }
                }
                // G22: a pod created again starts above every generation the name had.
                _ => (db::pod_generation_mark(c, id, MAIN_POD)? + 1, true),
            };
            // (1.2.2) A request-woken app runs one pod when this deploy creates it or changes
            // its pod template, so the rollout is observed; it sleeps again after the
            // cooldown, counted from now.
            let woken = (bumped || secrets_changed)
                && pod.replicas == 0
                && super::wake::request_woken(&cand.declared);
            if woken {
                pod.replicas = pod
                    .autoscaling
                    .as_ref()
                    .map_or(1, |p| p.min_replicas.max(1));
            }
            if let (Some(row), Some(old), Some(decl)) = (&pod_row, &old_app, &cand.stored)
                && (bumped || secrets_changed)
            {
                steps::keep_template(ctx, old, row, decl)?;
                steps::replaced(ctx, decl, MAIN_POD, cand.why)?;
                if let Some(old) = old_pod.as_ref().filter(|_| bumped) {
                    disk_slots::replaced(ctx, &a, old, row.generation, &pod)?;
                }
            }
            if let Some(p) = &mut pod.autoscaling {
                p.paused = old_pod
                    .as_ref()
                    .and_then(|o| o.autoscaling.as_ref())
                    .is_some_and(|o| o.paused);
            }
            db::write_resource(c, Kind::Pod, id, MAIN_POD, &serde_json::to_value(&pod)?, g)?;
            if woken {
                super::wake::deployed_awake(ctx, id)?;
            }
            // Before the slots that this deploy drops go: they may be the last of the version
            // before, which stays the one to go back to.
            if bumped
                && let Some(policy) = &app.rollout
                && let Some(token) = ctx.batch.as_ref().and_then(|b| b.tokens.get(id))
            {
                steps::begin(ctx, id, &pod, g, policy, token)?;
            }
            // Decision 62 (CON-014): a lower count releases the dropped slots in this commit,
            // also in the middle of a rollout and when this deploy changes the image.
            // No copy at or above the count is left active, whatever the count was before.
            workloads::release_dropped_slots(ctx, id, MAIN_POD, pod.replicas)?;
            // Decision 61: the slots a raised count adds to a running app do not degrade it
            // before their pod first reports; the app reads `rolling_out` meanwhile.
            match &old_pod {
                Some(old) if pod.replicas > old.replicas => {
                    let (from, to) = (old.replicas, pod.replicas);
                    super::lifecycle::slots_added(c, id, MAIN_POD, from, to, false)?;
                    disk_slots::added(ctx, id, MAIN_POD, from, to)?;
                }
                Some(_) => {}
                None => super::lifecycle::forget_new_slots(c, id)?,
            }
            generation = g;
            if bumped {
                db::raise_pod_generation_mark(c, id, MAIN_POD, g)?;
                workloads::pin_generation(c, &a, MAIN_POD, g)?;
                requires_rollout = true;
            } else if secrets_changed {
                // Rule "Secrets": a changed set of secret references needs new containers.
                let row = db::get_resource(c, Kind::Pod, id, MAIN_POD)?
                    .ok_or_else(|| Error::internal("materialized pod vanished"))?;
                generation = workloads::bump_pod(ctx, &a, &row)?;
                requires_rollout = true;
            }
            if !requires_rollout {
                let routed = !app.routes.is_empty();
                steps::declared(ctx, id, &pod, app.rollout.as_ref(), routed)?;
            }
        }
        None => {
            super::lifecycle::forget_new_slots(c, id)?;
            if pod_row.is_some() {
                workloads::delete_key(ctx, &(Kind::Pod, id.to_string(), MAIN_POD.to_string()))?;
            }
        }
    }

    // ── (job, X, H-<12 hex>) + handler rows
    let mut wanted_jobs = BTreeMap::new();
    let mut new_jobs = Vec::new();
    for h in &app.handlers {
        let name = handler_job_name(&h.event);
        if !c
            .prepare_cached("SELECT EXISTS(SELECT 1 FROM handler WHERE app = ?1 AND job = ?2)")?
            .query_row(params![id, name], |r| r.get::<_, bool>(0))?
        {
            new_jobs.push(name.clone());
        }
        let job = Job {
            name: name.clone(),
            app: None,
            image: pinned(pins, &h.pod_spec.image),
            image_credentials: h.pod_spec.image_credentials.clone(),
            command: h.pod_spec.command.clone().unwrap_or_default(),
            args: Vec::new(),
            // Secret references of handler pods are pinned per attempt from the declaration
            // ([`handler_secret_env`]): app-level secrets would reach the app's own pods.
            env: plain_env(&h.pod_spec, false),
            resources: Some(resources(&h.pod_spec, 0)),
            mounts: Vec::new(),
            retries: 0,
            timeout: Some(format!("{}ms", h.timeout)),
            ..Job::default()
        };
        upsert_row(ctx, Kind::Job, id, &name, &serde_json::to_value(&job)?)?;
        c.execute(
            "INSERT INTO handler (app, job, event, cpu_milli, memory_bytes) VALUES (?1, ?2, ?3, ?4, ?5)
             ON CONFLICT(app, job) DO UPDATE SET event = excluded.event,
               cpu_milli = excluded.cpu_milli, memory_bytes = excluded.memory_bytes",
            params![
                id,
                name,
                h.event,
                db::i(cpu_milli(h.pod_spec.cpu)),
                db::i(h.pod_spec.memory)
            ],
        )?;
        wanted_jobs.insert(name, ());
    }
    if !app.handlers.is_empty() {
        super::handlers::handlers_written(ctx, id, &new_jobs)?;
    }
    let old_handlers: Vec<String> = {
        let mut st = c.prepare_cached("SELECT job FROM handler WHERE app = ?1 ORDER BY job")?;
        st.query_map([id], |r| r.get::<_, String>(0))?
            .collect::<rusqlite::Result<_>>()?
    };
    for job in old_handlers {
        if wanted_jobs.contains_key(&job) {
            continue;
        }
        super::handlers::handlers_removed(ctx, id, Some(&job))?;
        c.execute(
            "DELETE FROM handler WHERE app = ?1 AND job = ?2",
            params![id, job],
        )?;
        if db::get_resource(c, Kind::Job, id, &job)?.is_some() {
            // Deleting a job stops its runs (EDGE-019).
            workloads::delete_key(ctx, &(Kind::Job, id.to_string(), job))?;
        }
    }
    Ok(Materialized {
        generation,
        requires_rollout,
    })
}

/// No version of `app` uses the volume `row` any more: it goes, or its data stays if it was
/// declared so.
pub(super) fn drop_volume(ctx: &Ctx<'_>, app: &str, row: ResourceRow) -> Result<()> {
    let v: Volume = db::typed(&row)?;
    if v.retain && keeps_data(&v) {
        // The data outlives the declaration: the row stays, unmounted.
        return retain_volume(ctx, app, &row.name);
    }
    super::volumes::volume_removed(ctx, app, &row.name, false)?;
    if super::volumes::local_cleanup_pending(ctx.c, app, &row.name)? {
        return Ok(());
    }
    workloads::delete_key(ctx, &(Kind::Volume, app.to_string(), row.name))
}

/// Call site for the volumes package (P7): a persistent or shared volume of `app` with
/// `retain` lost its declaration (removed from the app, or the app removed). Its row and its
/// data stay; P7 records it as `retained` in `provisioned_volume`. extend here: P7
fn retain_volume(ctx: &Ctx<'_>, app: &str, name: &str) -> Result<()> {
    // A local persistent volume has no `provisioned_volume` row: its `Volume` row and `volume_home`
    // stay, so its data, its machine pin and its disk (counted once, as stored data) stay.
    super::volumes::volume_removed(ctx, app, name, true)
}

/// Whether a volume's data outlives its pods (`retain` applies): persistent and shared
/// volumes. (`Volume::is_persistent` is about pinning pods, which a shared NFS volume does
/// not do.)
fn keeps_data(v: &Volume) -> bool {
    matches!(v.kind, VolumeType::Persistent | VolumeType::Shared)
}

// ───────────────────────────── RollbackApp ─────────────────────────────

pub(crate) fn rollback_app(
    ctx: &Ctx<'_>,
    app: &str,
    revision: u64,
    expected_revision: Option<u64>,
) -> Response {
    check_version(ctx.c, "app", app, expected_revision)?;
    let current = cluster_revision(ctx.c)?;
    let Some(stored) = load_decl(ctx.c, app)? else {
        return Err(Error::not_found(format!("app {app:?} not found")));
    };
    let Some(old) = revision_row(ctx.c, "app", app, revision)? else {
        return Err(Error::not_found(format!(
            "revision {revision} of app {app:?} not found"
        )));
    };
    // History is never mutated: the old spec and its digests become a new revision.
    let spec = parse_declared("", &old.spec)?;
    for v in spec.volumes.values() {
        if !super::batch::retained(ctx.c, app, &v.name)?.is_empty() {
            return Err(Error::conflict(
                "rollback cannot implicitly adopt retained volumes",
            ));
        }
    }
    super::batch::validate_incoming(ctx.c, app, &old.spec)?;
    super::batch::replace_grants(ctx.c, "app", app, &old.spec)?;
    let hash = effective_hash(&old.spec, &old.resolved_images);
    let (mut why, mut forced) = (steps::Why::Rollback, false);
    if let Some(v) = steps::of(ctx.c, app, MAIN_POD)?
        && let Some(before) = &v.before
        && Some(before.containers()?) == containers(&old.spec, &old.resolved_images)
    {
        why = steps::Why::Back;
        forced = v.stage(pod_generation(ctx.c, app)?) != steps::Stage::Replaced;
    }
    if let Some(before) = disk_slots::before(ctx.c, app, MAIN_POD)?
        && Some(before.containers()?) == containers(&old.spec, &old.resolved_images)
    {
        (why, forced) = (steps::Why::Back, true);
    }
    let result = commit(
        ctx,
        "app",
        current,
        vec![Candidate {
            id: app.to_string(),
            prefix: String::new(),
            declared: old.spec,
            spec,
            pins: old.resolved_images,
            hash,
            stored: Some(stored),
            order: RequestOrder::default(),
            why,
            forced,
        }],
    )?;
    super::held::release(ctx, app)?;
    super::responders::validate(ctx.c)?;
    Ok(result)
}

// ───────────────────────────── RemoveDecl (app) ─────────────────────────────

/// Check the version of the resource in the committing transaction.
pub(super) fn check_version(
    c: &Connection,
    kind: &str,
    id: &str,
    version: Option<u64>,
) -> Result<()> {
    let Some(expected) = version else {
        return Ok(());
    };
    let actual = if kind == "app" {
        c.query_row("SELECT revision FROM app_decl WHERE app=?", [id], |r| {
            r.get::<_, i64>(0)
        })
        .optional()?
    } else {
        c.query_row(
            "SELECT revision FROM decl WHERE kind=? AND id=?",
            [kind, id],
            |r| r.get::<_, i64>(0),
        )
        .optional()?
    };
    if actual.map(db::u) != Some(expected) {
        let kind = if kind == "cron" { "job" } else { kind };
        return Err(Error::conflict(format!("stale {kind} version for {id}")));
    }
    Ok(())
}

/// Revoke incoming grants, rewrite their owning declarations and delete the target
/// in one replicated transaction. No source container generation is changed.
pub(super) fn disconnect_app(ctx: &Ctx<'_>, id: &str, version: Option<u64>) -> Response {
    check_version(ctx.c, "app", id, version)?;
    let c = ctx.c;
    super::held::disconnect(c, id)?;
    let sources = grant_sources(c, id)?;
    let revision = cluster_revision(c)? + 1;
    let mut changes = Vec::new();
    for source in sources {
        let (kind, key) = source
            .strip_prefix("_job-")
            .map(|s| ("cron", s))
            .unwrap_or(("app", source.as_str()));
        let mut spec;
        let pins;
        if kind == "app" {
            let row = load_decl(c, key)?.ok_or_else(|| Error::conflict("grant source missing"))?;
            spec = row.declared;
            pins = row.resolved_images;
        } else {
            let row = super::decl_cron::load(c, key)?
                .ok_or_else(|| Error::conflict("grant source missing"))?;
            spec = row.declared;
            pins = row.pins;
        }
        let grants = spec["connects_to"]
            .as_array_mut()
            .ok_or_else(|| Error::conflict("grant has no declaration"))?;
        let before = grants.clone();
        grants.retain(|v| v.as_str().and_then(|v| v.split('/').next()) != Some(id));
        let public_kind = if kind == "cron" { "job" } else { kind };
        changes.push(json!({"kind":public_kind,"resource_id":key,"action":"update","requires_rollout":false,"diff":{"connects_to":{"before":before,"after":grants}}}));
        let hash = effective_hash(&spec, &pins);
        let sql = if kind == "app" {
            "UPDATE app_decl SET declared=?, normalized_hash=?, revision=? WHERE app=?"
        } else {
            "UPDATE decl SET declared=?, normalized_hash=?, revision=? WHERE kind='cron' AND id=?"
        };
        c.execute(sql, params![spec.to_string(), hash, db::i(revision), key])?;
        append_revision(ctx, kind, key, revision, &spec, &pins)?;
        super::batch::replace_grants(c, public_kind, key, &spec)?;
        if kind == "app" {
            super::held::release(ctx, key)?;
        }
    }
    let outcome = remove_app(ctx, id)?;
    let Outcome::Removed { revision, removed } = outcome else {
        return Ok(outcome);
    };
    Ok(Outcome::Deployment {
        deployment: json!({"revision":revision,"removed":removed,"changes":changes}),
    })
}

/// Use the grant_by_target index to visit only incoming grants. A source may
/// grant both UDP and TCP access. Rewrite its declaration just once.
fn grant_sources(c: &Connection, app: &str) -> Result<Vec<String>> {
    let mut stmt = c.prepare_cached(
        "SELECT DISTINCT json_extract(spec, '$.source') FROM resource
         WHERE kind = 'connection' AND json_extract(spec, '$.target') = ?1 ORDER BY 1",
    )?;
    Ok(stmt
        .query_map([app], |r| r.get(0))?
        .collect::<rusqlite::Result<_>>()?)
}

fn referrers(c: &Connection, app: &str) -> Result<Vec<String>> {
    let mut users = BTreeSet::new();
    let mut st = c.prepare_cached(
        "SELECT id FROM decl WHERE kind = 'cron' AND json_extract(declared, '$.app_id') = ?1",
    )?;
    for id in st.query_map([app], |r| r.get::<_, String>(0))? {
        users.insert(format!("job {:?}", id?));
    }
    for source in grant_sources(c, app)? {
        users.insert(match source.strip_prefix("_job-") {
            Some(job) => format!("job {job:?}"),
            None if super::held::only_before(c, &source, app)? => super::held::before(&source),
            None => format!("app {source:?}"),
        });
    }
    Ok(users.into_iter().collect())
}

pub(super) fn remove_app(ctx: &Ctx<'_>, app: &str) -> Response {
    let current = cluster_revision(ctx.c)?;
    if load_decl(ctx.c, app)?.is_none() {
        // Idempotent: a missing app is not an error and changes nothing.
        return Ok(Outcome::Removed {
            revision: current,
            removed: false,
        });
    }
    super::batch::replace_grants(ctx.c, "app", app, &Value::Null)?;
    super::held::give_way(ctx.c, app, false)?;
    let users = referrers(ctx.c, app)?;
    if !users.is_empty() {
        return Err(Error::conflict(format!(
            "app {app:?} is still referenced by {}",
            users.join(", ")
        )));
    }
    // Retire each child: stop intents for pods and handler/cron runs,
    // generation marks, receipts. Retained volumes outlive the app. Routes go before the pods
    // that serve them: a route removed with its app commits `app.deleted`, never `route.failed`.
    for kind in [Kind::Route, Kind::Pod, Kind::Cron, Kind::Job, Kind::Volume] {
        for child in db::list_kind_app(ctx.c, kind, app)? {
            if kind == Kind::Volume {
                let v: Volume = db::typed(&child)?;
                if v.retain && keeps_data(&v) {
                    retain_volume(ctx, app, &child.name)?;
                    continue;
                }
                super::volumes::volume_removed(ctx, app, &child.name, false)?;
                if super::volumes::local_cleanup_pending(ctx.c, app, &child.name)? {
                    continue;
                }
            }
            workloads::delete_key(ctx, &(kind, app.to_string(), child.name))?;
        }
    }
    super::handlers::handlers_removed(ctx, app, None)?;
    ctx.c.execute("DELETE FROM handler WHERE app = ?1", [app])?;
    ctx.c
        .execute("DELETE FROM handler_cursor WHERE app = ?1", [app])?;
    if db::get_resource(ctx.c, Kind::App, "", app)?.is_some() {
        workloads::delete_key(ctx, &(Kind::App, String::new(), app.to_string()))?;
    }
    ctx.c
        .execute("DELETE FROM app_decl WHERE app = ?1", [app])?;
    ctx.c
        .execute("DELETE FROM app_activation WHERE app = ?1", [app])?;
    steps::removed(ctx.c, app)?;
    super::held::removed(ctx.c, app)?;
    let revision = bump_cluster_revision(ctx)?;
    ctx.event(
        event_type::APP_DELETED,
        json!({"app_id": app, "revision": revision}),
    )?;
    Ok(Outcome::Removed {
        revision,
        removed: true,
    })
}

// ───────────────────────────── Restart ─────────────────────────────

/// Restart at the current revision, recording the new generation as a deployment.
pub(crate) fn restart(
    ctx: &Ctx<'_>,
    app: &str,
    observed_at: Option<LogIndex>,
    token: Option<&PreviewToken>,
) -> Response {
    let decl = load_decl(ctx.c, app)?.ok_or_else(|| Error::not_found(format!("app {app:?}")))?;
    workloads::check_pod_workload_fence(ctx, app, None, observed_at)?;
    let Some(pod_row) = db::get_resource(ctx.c, Kind::Pod, app, MAIN_POD)? else {
        return Err(Error::conflict(format!(
            "app {app:?} has only handlers: there are no pods to restart"
        )));
    };
    let spec = workloads::load_app(ctx.c, app)?
        .ok_or_else(|| Error::internal("app declaration has no workload"))?;
    if spec.stopped {
        return Err(Error::conflict(format!(
            "app {app:?} is stopped: start it instead of restarting it"
        )));
    }
    if let Some(at) = observed_at
        && db::workload_deleted_at(ctx.c, Kind::Pod, app, MAIN_POD)? > at
    {
        return Err(Error::not_found(format!("pod {app}/{MAIN_POD}")));
    }
    let renewed = disk_slots::restart(ctx, app, &pod_row)?;
    let generation = match renewed {
        true => pod_row.generation,
        false => steps::restart(ctx, &spec, &pod_row, token)?,
    };
    let revision = cluster_revision(ctx.c)?;
    let target = DeploymentTarget {
        app: app.to_string(),
        incarnation: decl.incarnation,
        activation: super::activation::load(ctx.c, app)?.map(|a| a.id),
        generation,
        renewed: renewed.then_some(ctx.idx),
    };
    let id = record_deployment(ctx, "app", app, revision, &[target])?;
    deployment_outcome(wire::Deployment {
        id,
        kind: wire::DeploymentKind::App,
        resource_id: app.to_string(),
        app_id: Some(app.to_string()),
        revision,
        action: wire::DeploymentAction::Restarted,
        changes: Vec::new(),
    })
}
