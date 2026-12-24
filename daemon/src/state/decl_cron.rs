//! Materialize declarations into executable jobs and optional schedules.
//! Every run pins the job incarnation, revision, execution inputs and trigger.
//! A schedule's pause state and cursor survive a redeploy. Completed runs
//! remain queryable by job and incarnation after removal.

use super::apply::Ctx;
use super::db;
use super::deploy;
use crate::error::{Error, Result};
use crate::types::*;
use crate::v2::wire;
use rusqlite::{Connection, OptionalExtension, params};
use serde_json::{Value, json};
use std::collections::BTreeMap;

/// The engine scope of a cron without `app_id` (not a DNS label, so never an app's name).
pub const NO_APP_SCOPE: &str = "_crons";
/// Finished runs kept per cron (with their attempts); older ones are deleted when a run of
/// the cron finishes.
pub const RUNS_KEPT: i64 = 100;
/// Recorded occurrences (fired or skipped) kept per cron.
pub const OCCURRENCES_KEPT: i64 = 100;

/// One stored cron declaration (`decl` row of kind `cron`).
#[derive(Clone, Debug)]
pub(crate) struct CronDecl {
    pub id: String,
    pub declared: Value,
    pub hash: Vec<u8>,
    pub pins: StoredPins,
    pub revision: u64,
}

impl CronDecl {
    pub fn app_id(&self) -> Option<&str> {
        self.declared.get("app_id").and_then(Value::as_str)
    }
    /// The engine scope: `app_id`, or [`NO_APP_SCOPE`].
    pub fn scope(&self) -> &str {
        scope_of(self.app_id())
    }
    /// The engine key `"scope/cron_id"`.
    pub fn key(&self) -> String {
        format!("{}/{}", self.scope(), self.id)
    }
    pub fn spec(&self) -> Result<wire::Cron> {
        wire::from_value(&self.declared)
    }
}

pub(crate) fn scope_of(app_id: Option<&str>) -> &str {
    app_id.unwrap_or(NO_APP_SCOPE)
}

fn decl_from_row(
    r: &rusqlite::Row<'_>,
) -> rusqlite::Result<(String, String, Vec<u8>, String, i64)> {
    Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?))
}

fn to_decl(raw: (String, String, Vec<u8>, String, i64)) -> Result<CronDecl> {
    let (id, declared, hash, images, revision) = raw;
    Ok(CronDecl {
        id,
        declared: serde_json::from_str(&declared)
            .map_err(|e| Error::internal(format!("bad stored cron declaration: {e}")))?,
        hash,
        pins: serde_json::from_str(&images)
            .map_err(|e| Error::internal(format!("bad stored resolved_images: {e}")))?,
        revision: db::u(revision),
    })
}

const DECL_COLS: &str = "id, declared, normalized_hash, resolved_images, revision";

/// The stored declaration of cron `id`.
pub(crate) fn load(c: &Connection, id: &str) -> Result<Option<CronDecl>> {
    let raw = c
        .query_row(
            &format!("SELECT {DECL_COLS} FROM decl WHERE kind = 'cron' AND id = ?1"),
            [id],
            decl_from_row,
        )
        .optional()?;
    raw.map(to_decl).transpose()
}

/// Stored declarations with an ID after `after`, in ID order, at most `limit`.
pub(crate) fn list(c: &Connection, after: &str, limit: u32) -> Result<Vec<CronDecl>> {
    let mut st = c.prepare_cached(&format!(
        "SELECT {DECL_COLS} FROM decl WHERE kind = 'cron' AND id > ?1 ORDER BY id LIMIT ?2"
    ))?;
    let rows = st.query_map(params![after, i64::from(limit)], decl_from_row)?;
    let mut out = Vec::new();
    for r in rows {
        out.push(to_decl(r?)?);
    }
    Ok(out)
}

/// The v2 cron whose engine key is `key` (`None` for a 1.0.0 cron).
pub(crate) fn by_key(c: &Connection, key: &str) -> Result<Option<CronDecl>> {
    let Some((scope, id)) = key.split_once('/') else {
        return Ok(None);
    };
    Ok(load(c, id)?.filter(|d| d.scope() == scope))
}

/// The v2 cron whose job row is `(job, scope, job)` (`None` for any other job).
pub(crate) fn by_job(c: &Connection, scope: &str, job: &str) -> Result<Option<CronDecl>> {
    Ok(load(c, job)?.filter(|d| d.scope() == scope))
}

/// The no-op hash (v2.md §8 step 7), as for apps: the canonical declaration plus the
/// canonical image -> pinned reference map.
fn effective_hash(declared: &Value, pins: &StoredPins) -> Vec<u8> {
    let images = serde_json::to_value(deploy::plain_images(pins)).unwrap_or(Value::Null);
    let mut ctx = aws_lc_rs::digest::Context::new(&aws_lc_rs::digest::SHA256);
    ctx.update(&crate::v2::normalize::canonical_bytes(declared));
    ctx.update(b"\n");
    ctx.update(&crate::v2::normalize::canonical_bytes(&images));
    ctx.finish().as_ref().to_vec()
}

/// Whether a run of the cron with key `key` is still pending or running.
fn active_run(c: &Connection, key: &str) -> Result<Option<String>> {
    Ok(super::jobs::busy_runs(c, key)?.into_iter().next())
}

// ───────────────────────────── DeployDecl ─────────────────────────────

/// `DeployDecl { kind: cron }` (v2.md §11.10, change-map 2.4): idempotent; one revision and
/// one `deployment` row per changed declaration, the `deployment` row only for a no-op.
pub(crate) fn deploy(
    ctx: &Ctx<'_>,
    id: &str,
    declared: &Value,
    _normalized_hash: &[u8],
    resolved_images: &BTreeMap<String, ImagePin>,
    expected_revision: Option<u64>,
) -> Response {
    let current = deploy::check_expected_revision(ctx.c, expected_revision)?;
    let spec: wire::Cron = wire::from_value(declared)?;
    if spec.cron_id != id {
        return Err(Error::invalid_at(
            "cron_id",
            "does not match the cron being deployed",
        ));
    }
    let stored = load(ctx.c, id)?;
    let mut pins = StoredPins::new();
    for (image, pin) in resolved_images {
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
                .and_then(|s| s.pins.get(image))
                .cloned()
                .ok_or_else(|| {
                    Error::conflict(format!(
                        "the pinned digest of image {image:?} changed concurrently; retry"
                    ))
                })?,
        };
        // (1.2.6) Only `MoveBuiltinImage` changes a pinned built-in image: a preview or a controller
        // of before an update can't take it back.
        let kept = stored
            .as_ref()
            .filter(|_| crate::builtin::word(image).is_some())
            .and_then(|s| s.pins.get(image));
        pins.insert(image.clone(), kept.cloned().unwrap_or(p));
    }
    if !pins.contains_key(&spec.pod_spec.image) {
        return Err(Error::invalid_at(
            "pod_spec.image",
            "the image was not pinned",
        ));
    }
    let hash = effective_hash(declared, &pins);
    if let Some(s) = stored.as_ref().filter(|s| s.hash == hash) {
        let dep = deploy::record_deployment(ctx, "cron", id, current, &[])?;
        return outcome(wire::Deployment {
            id: dep,
            kind: wire::DeploymentKind::Cron,
            resource_id: id.to_string(),
            app_id: s.app_id().map(str::to_string),
            revision: current,
            action: wire::DeploymentAction::Unchanged,
            changes: Vec::new(),
        });
    }

    // State-dependent checks: the app, the secrets, no run in flight across a scope move.
    if let Some(app) = &spec.app_id {
        let exists = deploy::load_decl(ctx.c, app)?.is_some()
            || db::get_resource(ctx.c, Kind::App, "", app)?.is_some();
        if !exists {
            return Err(Error::invalid_at(
                "app_id",
                format!("app {app:?} does not exist"),
            ));
        }
    }
    for (path, secret) in crate::v2::validate::secret_refs(declared) {
        if db::get_secret(ctx.c, &secret)?.is_none() {
            return Err(Error::invalid_at(
                path,
                format!("secret {secret:?} does not exist"),
            ));
        }
    }
    let new_key = format!("{}/{id}", scope_of(spec.app_id.as_deref()));
    if let Some(s) = &stored {
        let old_key = s.key();
        if old_key != new_key {
            if let Some(run) = active_run(ctx.c, &old_key)? {
                return Err(Error::conflict(format!(
                    "cron {id:?} cannot move to another app while run {run} is pending or running; cancel it or wait"
                )));
            }
        }
    }

    let revision = deploy::bump_cluster_revision(ctx)?;
    // (1.2.3) A relabel cuts the cron's usage records here.
    if let Some(s) = &stored {
        super::usage::relabeled(
            ctx,
            "cron",
            id,
            &super::usage::declared_labels(&s.declared),
            &super::usage::declared_labels(declared),
        )?;
    }
    ctx.c.execute(
        "INSERT INTO decl (kind, id, declared, normalized_hash, resolved_images, revision)
         VALUES ('cron', ?1, ?2, ?3, ?4, ?5)
         ON CONFLICT(kind, id) DO UPDATE SET declared = excluded.declared,
           normalized_hash = excluded.normalized_hash, resolved_images = excluded.resolved_images,
           revision = excluded.revision",
        params![
            id,
            serde_json::to_string(declared)?,
            hash,
            serde_json::to_string(&pins)?,
            db::i(revision)
        ],
    )?;
    materialize(ctx, id, &spec, declared, &pins, stored.as_ref())?;
    ctx.c.execute(
        "INSERT OR IGNORE INTO job_identity(id,incarnation) VALUES(?1,?2)",
        rusqlite::params![id, db::i(revision)],
    )?;
    deploy::append_revision(ctx, "cron", id, revision, declared, &pins)?;

    let after_images = deploy::plain_images(&pins);
    let before_images = stored.as_ref().map(|s| deploy::plain_images(&s.pins));
    let change = crate::v2::validate::decl_change(
        "cron",
        id,
        stored
            .as_ref()
            .zip(before_images.as_ref())
            .map(|(s, i)| crate::v2::validate::Pinned {
                declared: &s.declared,
                resolved_images: i,
            }),
        Some(crate::v2::validate::Pinned {
            declared,
            resolved_images: &after_images,
        }),
    );
    let dep = deploy::record_deployment(ctx, "cron", id, revision, &[])?;
    outcome(wire::Deployment {
        id: dep,
        kind: wire::DeploymentKind::Cron,
        resource_id: id.to_string(),
        app_id: spec.app_id.clone(),
        revision,
        action: if stored.is_some() {
            wire::DeploymentAction::Updated
        } else {
            wire::DeploymentAction::Created
        },
        changes: change.into_iter().collect(),
    })
}

fn outcome(d: wire::Deployment) -> Response {
    Ok(Outcome::Deployment {
        deployment: serde_json::to_value(d)?,
    })
}

/// Plain env of a job's pod spec. Secret references are pinned per run.
fn plain_env(spec: &wire::PodSpec) -> Env {
    let mut env = Env::new();
    for (k, v) in &spec.env {
        if let wire::EnvValue::Plain(s) = v {
            env.insert(k.clone(), s.clone());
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

fn resources(spec: &wire::PodSpec) -> Resources {
    Resources {
        requests: Some(Capacity {
            cpu: Some(spec.cpu),
            memory: Some(spec.memory.to_string()),
            gpu: 0,
            disk: None,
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

/// Writes one resource row with the 1.0.0 generation rule for non-pod rows (+1 on change).
fn upsert_row(ctx: &Ctx<'_>, kind: Kind, app: &str, name: &str, spec: &Value) -> Result<bool> {
    let (generation, changed) = match db::get_resource(ctx.c, kind, app, name)? {
        None => (1, true),
        Some(old) if &old.spec != spec => (old.generation + 1, true),
        Some(old) => (old.generation, false),
    };
    db::write_resource(ctx.c, kind, app, name, spec, generation)?;
    Ok(changed)
}

/// The engine job of cron `id` as declared in `spec` with the image pins `pins`: what each
/// attempt of a run runs (its job row, and the spec a run pins at its creation).
pub(super) fn job_of(id: &str, spec: &wire::Cron, pins: &StoredPins) -> Job {
    let image = pins
        .get(&spec.pod_spec.image)
        .map(|p| p.reference.clone())
        .unwrap_or_else(|| spec.pod_spec.image.clone());
    Job {
        name: id.to_string(),
        app: None,
        image,
        image_credentials: spec.pod_spec.image_credentials.clone(),
        command: spec.pod_spec.command.clone().unwrap_or_default(),
        args: Vec::new(),
        env: plain_env(&spec.pod_spec),
        resources: Some(resources(&spec.pod_spec)),
        mounts: Vec::new(),
        retries: if spec.infrastructure {
            u32::MAX - 1
        } else if spec.on.is_empty() {
            spec.retries
        } else {
            super::handlers::MAX_ATTEMPTS - 1
        },
        timeout: Some(format!("{}ms", spec.timeout.unwrap_or(3_600_000))),
        stop_timeout: spec.pod_spec.stop_timeout,
        files: spec.pod_spec.files.clone(),
        requires: spec.pod_spec.requires.clone(),
        aws_role: spec.aws_role,
    }
}

/// Writes the job and cron rows of a declaration and moves the runtime state when the
/// cron changes app (no run is in flight then: [`deploy`] refuses it).
fn materialize(
    ctx: &Ctx<'_>,
    id: &str,
    spec: &wire::Cron,
    declared: &Value,
    pins: &StoredPins,
    before: Option<&CronDecl>,
) -> Result<()> {
    let scope = scope_of(spec.app_id.as_deref()).to_string();
    let key = format!("{scope}/{id}");
    if let Some(b) = before {
        let old_scope = b.scope().to_string();
        let old_key = b.key();
        if old_key != key {
            db::delete_resource_row(ctx.c, Kind::Job, &old_scope, id)?;
            db::delete_resource_row(ctx.c, Kind::Cron, &old_scope, id)?;
            ctx.c
                .execute("DELETE FROM cron_state WHERE cron = ?1", [&key])?;
            ctx.c.execute(
                "UPDATE cron_state SET cron = ?2 WHERE cron = ?1",
                params![old_key, key],
            )?;
            ctx.c
                .execute("DELETE FROM cron_occurrence WHERE cron = ?1", [&key])?;
            ctx.c.execute(
                "UPDATE cron_occurrence SET cron = ?2 WHERE cron = ?1",
                params![old_key, key],
            )?;
            ctx.c.execute(
                "UPDATE run SET cron = ?2 WHERE cron = ?1",
                params![old_key, key],
            )?;
        }
    }
    let job = job_of(id, spec, pins);
    upsert_row(ctx, Kind::Job, &scope, id, &serde_json::to_value(&job)?)?;
    let schedule = declared.get("schedule").and_then(Value::as_str);
    match schedule {
        Some(schedule) => {
            let cron = Cron {
                name: id.to_string(),
                app: None,
                schedule: schedule.to_string(),
                job: id.to_string(),
                timezone: spec.timezone.clone(),
                concurrency: if spec.overlap == "allow" {
                    Concurrency::Allow
                } else {
                    Concurrency::Forbid
                },
            };
            let changed = upsert_row(ctx, Kind::Cron, &scope, id, &serde_json::to_value(&cron)?)?;
            // A new or rescheduled cron fires nothing at or before this commit.
            ctx.c.execute(
                "INSERT INTO cron_state (cron, paused, cursor) VALUES (?1, 0, ?2)
                 ON CONFLICT(cron) DO UPDATE SET cursor = MAX(cursor, excluded.cursor)
                 WHERE ?3",
                params![key, ctx.at, changed],
            )?;
        }
        None => {
            // Manual only: no cron row. The paused flag stays for a later schedule.
            db::delete_resource_row(ctx.c, Kind::Cron, &scope, id)?;
        }
    }
    Ok(())
}

// ───────────────────────────── built-in images (1.2.6) ─────────────────────────────

/// Whether a job has the built-in image `image`, pinned to something other than `not`.
pub(crate) fn has_builtin(c: &Connection, image: &str, not: Option<&str>) -> Result<bool> {
    let mut st = c.prepare_cached(
        "SELECT resolved_images FROM decl
         WHERE kind = 'cron' AND json_extract(declared, '$.pod_spec.image') = ?1",
    )?;
    let mut rows = st.query([image])?;
    while let Some(row) = rows.next()? {
        let pins: StoredPins = serde_json::from_str(&row.get::<_, String>(0)?)?;
        if not.is_none() || pins.get(image).map(|p| p.reference.as_str()) != not {
            return Ok(true);
        }
    }
    Ok(false)
}

/// `MoveBuiltinImage`. No deployment: the declaration, its revision and its history stay, so a
/// client that holds the job's version can still change it. The hash follows, or the same
/// deploy again would look like a change.
pub(crate) fn move_builtin(ctx: &Ctx<'_>, image: &str, reference: &str) -> Response {
    let ids: Vec<String> = ctx
        .c
        .prepare_cached(
            "SELECT id FROM decl
             WHERE kind = 'cron' AND json_extract(declared, '$.pod_spec.image') = ?1 ORDER BY id",
        )?
        .query_map([image], |r| r.get(0))?
        .collect::<rusqlite::Result<_>>()?;
    let mut applied = false;
    for id in ids {
        let Some(mut decl) = load(ctx.c, &id)? else {
            continue;
        };
        if decl
            .pins
            .get(image)
            .is_some_and(|p| p.reference == reference)
        {
            continue;
        }
        decl.pins.insert(
            image.to_string(),
            StoredPin {
                reference: reference.to_string(),
                platforms: None,
            },
        );
        ctx.c.execute(
            "UPDATE decl SET normalized_hash = ?2, resolved_images = ?3
             WHERE kind = 'cron' AND id = ?1",
            params![
                id,
                effective_hash(&decl.declared, &decl.pins),
                serde_json::to_string(&decl.pins)?
            ],
        )?;
        let job = job_of(&id, &decl.spec()?, &decl.pins);
        upsert_row(
            ctx,
            Kind::Job,
            decl.scope(),
            &id,
            &serde_json::to_value(&job)?,
        )?;
        applied = true;
    }
    Ok(Outcome::Applied { applied })
}

/// The image of the next attempt of a run of `job`, when its built-in image moved meanwhile.
pub(super) fn follow_builtin(c: &Connection, run: &mut super::RunSpec) -> Result<bool> {
    let Some(image) = &run.builtin else {
        return Ok(false);
    };
    let Some(pin) = load(c, &run.job.name)?.and_then(|mut d| d.pins.remove(image)) else {
        return Ok(false);
    };
    let moved = pin.reference != run.job.image;
    run.job.image = pin.reference;
    Ok(moved)
}

// ───────────────────────────── RemoveDecl ─────────────────────────────

/// `RemoveDecl { kind: cron }`: idempotent; `conflict` while a run is pending or running.
/// Drops the schedule and runtime state. Completed runs retain their incarnation.
pub(crate) fn remove(ctx: &Ctx<'_>, id: &str, expected_revision: Option<u64>) -> Response {
    let current = deploy::check_expected_revision(ctx.c, expected_revision)?;
    let Some(stored) = load(ctx.c, id)? else {
        return Ok(Outcome::Removed {
            revision: current,
            removed: false,
        });
    };
    let key = stored.key();
    if let Some(run) = active_run(ctx.c, &key)? {
        return Err(Error::conflict(format!(
            "cron {id:?} has a pending or running run {run}; cancel it or wait for it to finish"
        )));
    }
    let scope = stored.scope().to_string();
    for kind in [Kind::Cron, Kind::Job] {
        if db::get_resource(ctx.c, kind, &scope, id)?.is_some() {
            super::blueprint::delete_key_with(ctx, &(kind, scope.clone(), id.to_string()), false)?;
        }
    }
    ctx.c
        .execute("DELETE FROM cron_state WHERE cron = ?1", [&key])?;
    ctx.c
        .execute("DELETE FROM cron_occurrence WHERE cron = ?1", [&key])?;
    ctx.c
        .execute("DELETE FROM decl WHERE kind = 'cron' AND id = ?1", [id])?;
    ctx.c
        .execute("DELETE FROM job_identity WHERE id=?1", [id])?;
    super::batch::replace_grants(ctx.c, "job", id, &Value::Null)?;
    super::responders::validate(ctx.c)?;
    let revision = deploy::bump_cluster_revision(ctx)?;
    Ok(Outcome::Removed {
        revision,
        removed: true,
    })
}

fn delete_run(c: &Connection, run: &str) -> Result<()> {
    for sql in [
        "DELETE FROM cron_run WHERE id = ?1",
        "DELETE FROM job_run WHERE id = ?1",
        "DELETE FROM job_attempt WHERE id = ?1",
        "DELETE FROM run WHERE id = ?1 AND done = 1",
    ] {
        c.execute(sql, [run])?;
    }
    Ok(())
}

// ───────────────────────────── runs ─────────────────────────────

/// The run id of a scheduled occurrence (the form of [`crate::jobs::new_run_id`]): decided in apply from the occurrence, so two
/// leaders can never create two runs for one occurrence.
pub fn occurrence_run_id(key: &str, scheduled_at: Millis) -> JobRunId {
    let d = aws_lc_rs::digest::digest(
        &aws_lc_rs::digest::SHA256,
        format!("{key}\0{scheduled_at}").as_bytes(),
    );
    JobRunId(format!("r-{}", hex::encode(&d.as_ref()[..8])))
}

/// Records the `cron_run` row of a new run of `decl` (its `run` row exists) and pins the run
/// to `decl` as it is now (COR-217, plan `cluster/crons.md`: "Each run is pinned to the cron
/// revision and image digest"): the run's `spec` is what every attempt runs, whatever is
/// deployed afterwards.
pub(crate) fn run_created(ctx: &Ctx<'_>, run: &JobRunId, decl: &CronDecl) -> Result<()> {
    ctx.c.execute(
        "INSERT INTO run_trigger(id,job,incarnation) VALUES (?1,?2,COALESCE((SELECT incarnation FROM job_identity WHERE id=?2),?3))",
        params![run.0,decl.id,db::i(decl.revision)])?;
    ctx.c.execute(
        "INSERT INTO cron_run (id, cron_id, revision, state, attempt, created_at)
         VALUES (?1, ?2, ?3, 'pending', 1, ?4)",
        params![run.0, decl.id, db::i(decl.revision), ctx.at],
    )?;
    let spec = decl.spec()?;
    let mut secret_versions = BTreeMap::new();
    for (path, name) in crate::v2::validate::secret_refs(&decl.declared) {
        let secret = db::get_secret(ctx.c, &name)?
            .ok_or_else(|| Error::invalid_at(path, "secret no longer exists"))?;
        secret_versions.insert(name, secret.version);
    }
    let pinned = super::RunSpec {
        secret_versions,
        infrastructure: spec.infrastructure,
        family: None,
        job: job_of(&decl.id, &spec, &decl.pins),
        builtin: crate::builtin::word(&spec.pod_spec.image).map(|_| spec.pod_spec.image.clone()),
        architectures: image_architectures(ctx.c, decl)?,
        secrets: secret_env(&spec.pod_spec),
    };
    let written = ctx.c.execute(
        "UPDATE run SET spec = ?2 WHERE id = ?1",
        params![run.0, serde_json::to_string(&pinned)?],
    )?;
    if written != 1 {
        return Err(Error::internal(format!("run {run} has no run row")));
    }
    Ok(())
}

/// Keeps the newest [`RUNS_KEPT`] finished runs of cron `cron_id` (newest by creation, as
/// `runs.list` orders them); a pending or running run is never trimmed. Called when a run
/// finishes, so the count holds as soon as it ends.
pub(super) fn trim_runs(c: &Connection, cron_id: &str) -> Result<()> {
    let old: Vec<String> = {
        let mut st = c.prepare_cached(
            "SELECT id FROM cron_run WHERE cron_id = ?1
               AND state IN ('succeeded', 'failed', 'cancelled', 'skipped')
               AND NOT EXISTS (SELECT 1 FROM allocation a
                 WHERE a.instance = '_crons/' || cron_id || '.' || cron_run.id || '/' || cron_run.attempt)
             ORDER BY created_at DESC, id DESC LIMIT -1 OFFSET ?2",
        )?;
        st.query_map(params![cron_id, RUNS_KEPT], |r| r.get(0))?
            .collect::<rusqlite::Result<_>>()?
    };
    for id in &old {
        delete_run(c, id)?;
    }
    Ok(())
}

/// Keeps the newest [`OCCURRENCES_KEPT`] recorded occurrences of the cron `key`.
pub(crate) fn trim_occurrences(ctx: &Ctx<'_>, key: &str) -> Result<()> {
    ctx.c.execute(
        "DELETE FROM cron_occurrence WHERE cron = ?1 AND scheduled_at <= (
           SELECT scheduled_at FROM cron_occurrence WHERE cron = ?1
           ORDER BY scheduled_at DESC LIMIT 1 OFFSET ?2)",
        params![key, OCCURRENCES_KEPT],
    )?;
    Ok(())
}

/// Whether `run` is a run of a v2 cron (it has a `cron_run` row).
pub(crate) fn is_cron_run(c: &Connection, run: &JobRunId) -> Result<bool> {
    Ok(
        c.query_row("SELECT 1 FROM cron_run WHERE id = ?1", [&run.0], |_| Ok(()))
            .optional()?
            .is_some(),
    )
}

/// The app whose `secrets` are a cron run's own secret env, as its run pinned it (handed to
/// the secret pins of an attempt in place of the app's: an app's secrets never reach its
/// crons, and the current versions of those secrets are taken when each attempt is placed).
pub(crate) fn secrets_app(scope: &str, run: &super::RunSpec) -> App {
    App {
        name: scope.to_string(),
        secrets: run.secrets.clone(),
        ..Default::default()
    }
}

/// The architectures the cron's image supports, `[]` for any: as the registry named them,
/// else as a machine read them from the image (`read::learned_architectures`).
pub(crate) fn image_architectures(c: &Connection, decl: &CronDecl) -> Result<Vec<String>> {
    let image = decl
        .declared
        .pointer("/pod_spec/image")
        .and_then(Value::as_str)
        .unwrap_or_default();
    let Some(pin) = decl.pins.get(image) else {
        return Ok(Vec::new());
    };
    let mut v: Vec<String> = match &pin.platforms {
        Some(platforms) => platforms
            .iter()
            .map(|x| crate::machine::facts::platform_architecture(x))
            .collect(),
        None => super::read::learned_architectures(c, &pin.reference)?.unwrap_or_default(),
    };
    v.sort();
    v.dedup();
    Ok(v)
}

/// The scope -> image (as declared and pinned) -> architectures of every v2 cron, merged into
/// the snapshot the job pass places attempts with.
pub(crate) fn image_platforms(
    c: &Connection,
) -> Result<BTreeMap<String, BTreeMap<String, Vec<String>>>> {
    let mut out: BTreeMap<String, BTreeMap<String, Vec<String>>> = BTreeMap::new();
    let mut after = String::new();
    loop {
        let page = list(c, &after, 500)?;
        let Some(last) = page.last() else {
            break;
        };
        after = last.id.clone();
        for d in &page {
            let archs = image_architectures(c, d)?;
            if archs.is_empty() {
                continue;
            }
            let entry = out.entry(d.scope().to_string()).or_default();
            for (image, pin) in &d.pins {
                entry.insert(image.clone(), archs.clone());
                entry.insert(pin.reference.clone(), archs.clone());
            }
        }
    }
    Ok(out)
}

fn finished(state: &str) -> bool {
    matches!(state, "succeeded" | "failed" | "cancelled" | "skipped")
}

/// Brings the `cron_run` row of `run` (if it is a run of a v2 cron) up to date with its
/// attempts and emits `run.started` (an attempt starts running) and `run.succeeded`,
/// `run.failed` or `run.cancelled` (the run ends) with the v2.md §12 data. `message`
/// explains a failure and `exit_code` is the failed attempt's (a success is 0). A finished
/// run never changes.
pub(crate) fn sync_run(
    ctx: &Ctx<'_>,
    run: &JobRunId,
    message: Option<String>,
    exit_code: Option<i64>,
) -> Result<()> {
    let row: Option<(String, String, i64, Option<i64>)> = ctx
        .c
        .query_row(
            "SELECT cron_id, state, attempt, started_at FROM cron_run WHERE id = ?1",
            [&run.0],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
        )
        .optional()?;
    let Some((cron_id, old_state, old_attempt, started_at)) = row else {
        return Ok(());
    };
    if finished(&old_state) {
        return Ok(());
    }
    let done: bool = ctx
        .c
        .query_row("SELECT done FROM run WHERE id = ?1", [&run.0], |r| {
            Ok(r.get::<_, i64>(0)? != 0)
        })
        .optional()?
        .unwrap_or(false);
    let latest: Option<(i64, String)> = ctx
        .c
        .query_row(
            "SELECT attempt, state FROM job_run WHERE id = ?1 ORDER BY attempt DESC LIMIT 1",
            [&run.0],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .optional()?;
    let (attempt, attempt_state) = latest
        .map(|(n, s)| (n, super::jobs::state_parse(&s)))
        .unwrap_or((0, JobRunState::Pending));
    let cancelled: bool = ctx
        .c
        .query_row("SELECT stop FROM run WHERE id=?1", [&run.0], |r| r.get(0))?;
    let state = if done && cancelled {
        "cancelled"
    } else if done {
        match attempt_state {
            JobRunState::Succeeded => "succeeded",
            JobRunState::Cancelled => "cancelled",
            _ => "failed",
        }
    } else if attempt_state == JobRunState::Unknown {
        "unknown"
    } else if attempt_state == JobRunState::Running {
        "running"
    } else {
        "pending"
    };
    let started_at = match started_at {
        Some(at) => Some(at),
        None => ctx.c.query_row(
            "SELECT MIN(started_at) FROM job_attempt WHERE id=?1",
            [&run.0],
            |r| r.get(0),
        )?,
    };
    let end = finished(state);
    let exit_code = match state {
        "succeeded" => Some(0i64),
        "failed" => exit_code,
        _ => None,
    };
    let message = match state {
        "failed" => Some(message.unwrap_or_else(|| "the run failed".to_string())),
        "cancelled" => Some(message.unwrap_or_else(|| "the run was cancelled".to_string())),
        _ => None,
    };
    ctx.c.execute(
        "UPDATE cron_run SET state = ?2, attempt = ?3, started_at = ?4, finished_at = ?5,
           exit_code = ?6, message = ?7 WHERE id = ?1",
        params![
            run.0,
            state,
            attempt,
            started_at,
            end.then_some(ctx.at),
            exit_code,
            message
        ],
    )?;
    // v2.md §12.1: the envelope names the cron's app (if any) and the machine of the attempt
    // (once placed); neither is a §12.2 `data` key of `run.*`.
    let app: Option<String> = ctx
        .c
        .query_row("SELECT app FROM run WHERE id = ?1", [&run.0], |r| r.get(0))
        .optional()?;
    let app = app.filter(|a| a != NO_APP_SCOPE);
    let machine: Option<String> = ctx
        .c
        .query_row(
            "SELECT machine FROM job_attempt WHERE id = ?1 AND attempt = ?2",
            params![run.0, attempt],
            |r| r.get(0),
        )
        .optional()?
        .flatten();
    let data = |exit_code: Option<i64>, message: Option<&str>| {
        crate::events::with_subject(
            json!({
                "run_id": run.0, "job_id": cron_id, "attempt": attempt,
                "exit_code": exit_code, "message": message,
            }),
            app.as_deref(),
            machine.as_deref(),
        )
    };
    if state == "running" && (old_state != "running" || old_attempt != attempt) {
        ctx.event(event_type::RUN_STARTED, data(None, None))?;
    }
    if end {
        let t = match state {
            "succeeded" => event_type::RUN_SUCCEEDED,
            "cancelled" => event_type::RUN_CANCELLED,
            _ => event_type::RUN_FAILED,
        };
        ctx.event(t, data(exit_code, message.as_deref()))?;
        trim_runs(ctx.c, &cron_id)?;
    }
    Ok(())
}

// ───────────────────────────── reads ─────────────────────────────

/// One `cron_run` row as the public `CronRun` (`usage` is filled by the API).
pub(crate) fn run_from_row(r: &rusqlite::Row<'_>) -> rusqlite::Result<wire::CronRun> {
    let state: String = r.get(3)?;
    Ok(wire::CronRun {
        id: r.get(0)?,
        cron_id: r.get(1)?,
        revision: db::u(r.get(2)?),
        attempt: u32::try_from(r.get::<_, i64>(4)?).unwrap_or_default(),
        state: match state.as_str() {
            "running" => wire::CronRunState::Running,
            "unknown" => wire::CronRunState::Unknown,
            "skipped" => wire::CronRunState::Skipped,
            "succeeded" => wire::CronRunState::Succeeded,
            "failed" => wire::CronRunState::Failed,
            "cancelled" => wire::CronRunState::Cancelled,
            _ => wire::CronRunState::Pending,
        },
        created_at: r.get(5)?,
        started_at: r.get(6)?,
        finished_at: r.get(7)?,
        exit_code: r.get(8)?,
        message: r.get(9)?,
        usage: None,
    })
}

pub(crate) const RUN_COLS: &str = "id, cron_id, revision, state, attempt, created_at, started_at, finished_at, exit_code, message";

pub(crate) fn get_run(c: &Connection, id: &str) -> Result<Option<wire::CronRun>> {
    Ok(c.query_row(
        &format!("SELECT {RUN_COLS} FROM cron_run WHERE id = ?1"),
        [id],
        run_from_row,
    )
    .optional()?)
}
