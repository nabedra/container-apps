//! Owner: A. Blueprint storage (one `resource` row per resource), revisions, the plan diff,
//! and the commands that change desired state: `ApplyBlueprint`, `PutResource`,
//! `DeleteResource`, `Rollback`, `ScalePod`, `PutSecret`, `DeleteSecret`, `SetStopped`,
//! `Restart`. Spec: `archive/design-review-2026-12-07:specs/blueprint` (B01–B08).
//!
//! Generations: a pod's generation bumps only when something that needs new containers
//! changes: its spec other than `replicas`, `autoscaling` and `stopped`, its app's `env` or
//! `secrets`, or the version of a secret its app references (rule "Secrets"). Each new
//! generation pins the secret versions current in `apply` (`pinned_secret`).

use super::apply::{Ctx, violates};
use super::db;
use super::{ResourceRow, StateReader};
use crate::error::{Error, Result};
use crate::types::*;
use rusqlite::{Connection, params};
use serde_json::Value;
use std::collections::{BTreeMap, BTreeSet};

pub(crate) type Key = (Kind, String, String);

/// Kinds a blueprint owns (prune and revisions consider only these).
pub(crate) const BLUEPRINT_KINDS: &[Kind] = &[
    Kind::Cell,
    Kind::App,
    Kind::Pod,
    Kind::Registry,
    Kind::Connection,
    Kind::Route,
    Kind::Volume,
    Kind::Job,
    Kind::Cron,
    Kind::Webhook,
    Kind::Autoscaling,
];

/// Names that end up in instance ids, container names and DNS labels.
pub(crate) fn valid_name(s: &str) -> bool {
    !s.is_empty()
        && s.len() <= 63
        && s.chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '-' || c == '_')
}

fn check_name(what: &str, s: &str) -> Result<()> {
    if valid_name(s) {
        Ok(())
    } else {
        Err(Error::invalid(format!(
            "bad {what} name {s:?}: 1-63 characters from [A-Za-z0-9_-]"
        )))
    }
}

fn connection_name(c: &Connection_) -> String {
    c.name
        .clone()
        .unwrap_or_else(|| format!("{}->{}", c.source, c.target))
}
type Connection_ = crate::types::Connection;

fn insert(
    map: &mut BTreeMap<Key, Value>,
    kind: Kind,
    app: &str,
    name: &str,
    v: Value,
) -> Result<()> {
    if map
        .insert((kind, app.to_string(), name.to_string()), v)
        .is_some()
    {
        return Err(Error::invalid(format!(
            "duplicate {} {:?}{}",
            kind.as_str(),
            name,
            if app.is_empty() {
                String::new()
            } else {
                format!(" in app {app:?}")
            }
        )));
    }
    Ok(())
}

/// Checks a pod's own fields that `apply` relies on later.
fn check_pod(app: &App, pod: &Pod) -> Result<()> {
    check_name("pod", &pod.name)?;
    super::alloc::resources_quantity(pod.resources.as_ref())?;
    for d in &pod.depends_on {
        if !app.pods.iter().any(|p| &p.name == d) && !app.pods.is_empty() {
            return Err(Error::invalid(format!(
                "pod {:?} depends on unknown pod {d:?}",
                pod.name
            )));
        }
    }
    Ok(())
}

/// The canonical form of a blueprint: one entry per resource row, children carrying their
/// app in the key and `app: None` in the spec. Also validates names and duplicates.
pub(crate) fn flatten(bp: &Blueprint) -> Result<BTreeMap<Key, Value>> {
    let mut m = BTreeMap::new();
    for c in &bp.cells {
        check_name("cell", &c.name)?;
        insert(&mut m, Kind::Cell, "", &c.name, serde_json::to_value(c)?)?;
    }
    for a in &bp.apps {
        check_name("app", &a.name)?;
        let mut bare = a.clone();
        bare.pods.clear();
        bare.volumes.clear();
        bare.connections.clear();
        bare.routes.clear();
        bare.jobs.clear();
        bare.crons.clear();
        bare.stopped = false;
        insert(&mut m, Kind::App, "", &a.name, serde_json::to_value(&bare)?)?;
        for p in &a.pods {
            check_pod(a, p)?;
            let mut p = p.clone();
            p.stopped = false;
            insert(
                &mut m,
                Kind::Pod,
                &a.name,
                &p.name,
                serde_json::to_value(&p)?,
            )?;
        }
        for v in &a.volumes {
            push_volume(&mut m, &a.name, v)?;
        }
        for c in &a.connections {
            push_connection(&mut m, c)?;
        }
        for r in &a.routes {
            push_route(&mut m, &a.name, r)?;
        }
        for j in &a.jobs {
            push_job(&mut m, &a.name, j)?;
        }
        for c in &a.crons {
            push_cron(&mut m, &a.name, c)?;
        }
    }
    for c in &bp.connections {
        push_connection(&mut m, c)?;
    }
    for r in &bp.routes {
        push_route(&mut m, r.app.as_deref().unwrap_or(""), r)?;
    }
    for v in &bp.volumes {
        push_volume(&mut m, v.app.as_deref().unwrap_or(""), v)?;
    }
    for j in &bp.jobs {
        push_job(&mut m, j.app.as_deref().unwrap_or(""), j)?;
    }
    for c in &bp.crons {
        push_cron(&mut m, c.app.as_deref().unwrap_or(""), c)?;
    }
    for r in &bp.registries {
        check_name("registry", &r.name)?;
        insert(
            &mut m,
            Kind::Registry,
            "",
            &r.name,
            serde_json::to_value(r)?,
        )?;
    }
    for w in &bp.webhooks {
        check_name("webhook", &w.name)?;
        insert(&mut m, Kind::Webhook, "", &w.name, serde_json::to_value(w)?)?;
    }
    for a in &bp.autoscaling {
        check_name("autoscaling", &a.name)?;
        let mut a = a.clone();
        a.paused = false;
        insert(
            &mut m,
            Kind::Autoscaling,
            "",
            &a.name,
            serde_json::to_value(&a)?,
        )?;
    }
    // Crons name a job of their app.
    for ((kind, app, name), v) in &m {
        if *kind == Kind::Cron {
            let job = v.get("job").and_then(Value::as_str).unwrap_or("");
            if !m.contains_key(&(Kind::Job, app.clone(), job.to_string())) {
                return Err(Error::invalid(format!(
                    "cron {name:?} names unknown job {job:?}"
                )));
            }
        }
    }
    Ok(m)
}

fn push_volume(m: &mut BTreeMap<Key, Value>, app: &str, v: &Volume) -> Result<()> {
    check_name("volume", &v.name)?;
    if let Some(s) = &v.size {
        parse_bytes(s)?;
    }
    let mut v = v.clone();
    v.app = None;
    insert(m, Kind::Volume, app, &v.name, serde_json::to_value(&v)?)
}
fn push_connection(m: &mut BTreeMap<Key, Value>, c: &Connection_) -> Result<()> {
    if c.source.is_empty() || c.target.is_empty() {
        return Err(Error::invalid("connection needs a source and a target"));
    }
    let name = connection_name(c);
    insert(m, Kind::Connection, "", &name, serde_json::to_value(c)?)
}
fn push_route(m: &mut BTreeMap<Key, Value>, app: &str, r: &Route) -> Result<()> {
    check_name("route", &r.name)?;
    let mut r = r.clone();
    r.app = None;
    insert(m, Kind::Route, app, &r.name, serde_json::to_value(&r)?)
}
fn push_job(m: &mut BTreeMap<Key, Value>, app: &str, j: &Job) -> Result<()> {
    check_name("job", &j.name)?;
    super::alloc::resources_quantity(j.resources.as_ref())?;
    if let Some(t) = &j.timeout {
        parse_duration(t)?;
    }
    let mut j = j.clone();
    j.app = None;
    insert(m, Kind::Job, app, &j.name, serde_json::to_value(&j)?)
}
fn push_cron(m: &mut BTreeMap<Key, Value>, app: &str, c: &Cron) -> Result<()> {
    check_name("cron", &c.name)?;
    if c.schedule.trim().is_empty() {
        return Err(Error::invalid(format!("cron {:?} has no schedule", c.name)));
    }
    let mut c = c.clone();
    c.app = None;
    insert(m, Kind::Cron, app, &c.name, serde_json::to_value(&c)?)
}

/// The blueprint-kind rows as a canonical map (server-side flags stripped).
pub(super) fn committed_map(c: &Connection) -> Result<BTreeMap<Key, ResourceRow>> {
    let mut out = BTreeMap::new();
    for k in BLUEPRINT_KINDS {
        for row in db::list_kind(c, *k)? {
            out.insert(
                (*k, row.app.clone().unwrap_or_default(), row.name.clone()),
                row,
            );
        }
    }
    Ok(out)
}

/// Reassembles the current blueprint from the resource rows.
pub(crate) fn assemble(c: &Connection) -> Result<Blueprint> {
    let rows = committed_map(c)?;
    let mut bp = Blueprint::default();
    let mut apps: BTreeMap<String, App> = BTreeMap::new();
    for ((kind, _, _), row) in &rows {
        if *kind == Kind::App {
            let mut a: App = db::typed(row)?;
            a.stopped = false;
            apps.insert(row.name.clone(), a);
        }
    }
    for ((kind, app, _), row) in &rows {
        let nested = apps.contains_key(app);
        match kind {
            Kind::Cell => bp.cells.push(db::typed(row)?),
            Kind::App => {}
            Kind::Pod => {
                let mut p: Pod = db::typed(row)?;
                p.stopped = false;
                if let Some(a) = apps.get_mut(app) {
                    a.pods.push(p);
                }
            }
            Kind::Registry => bp.registries.push(db::typed(row)?),
            Kind::Connection => bp.connections.push(db::typed(row)?),
            Kind::Route => {
                let mut r: Route = db::typed(row)?;
                match apps.get_mut(app) {
                    Some(a) if nested => a.routes.push(r),
                    _ => {
                        r.app = (!app.is_empty()).then(|| app.clone());
                        bp.routes.push(r)
                    }
                }
            }
            Kind::Volume => {
                let mut v: Volume = db::typed(row)?;
                match apps.get_mut(app) {
                    Some(a) if nested => a.volumes.push(v),
                    _ => {
                        v.app = (!app.is_empty()).then(|| app.clone());
                        bp.volumes.push(v)
                    }
                }
            }
            Kind::Job => {
                let mut j: Job = db::typed(row)?;
                match apps.get_mut(app) {
                    Some(a) if nested => a.jobs.push(j),
                    _ => {
                        j.app = (!app.is_empty()).then(|| app.clone());
                        bp.jobs.push(j)
                    }
                }
            }
            Kind::Cron => {
                let mut cr: Cron = db::typed(row)?;
                match apps.get_mut(app) {
                    Some(a) if nested => a.crons.push(cr),
                    _ => {
                        cr.app = (!app.is_empty()).then(|| app.clone());
                        bp.crons.push(cr)
                    }
                }
            }
            Kind::Webhook => bp.webhooks.push(db::typed(row)?),
            Kind::Autoscaling => {
                let mut a: MachineAutoscaling = db::typed(row)?;
                a.paused = false;
                bp.autoscaling.push(a)
            }
            Kind::Role | Kind::Cluster => {}
        }
    }
    bp.apps = apps.into_values().collect();
    Ok(bp)
}

pub(super) fn revision_blueprint(c: &Connection, id: u64) -> Result<Option<Blueprint>> {
    use rusqlite::OptionalExtension;
    let raw: Option<String> = c
        .query_row(
            "SELECT blueprint FROM revision WHERE id = ?1",
            [db::i(id)],
            |r| r.get(0),
        )
        .optional()?;
    raw.map(|s| {
        serde_json::from_str(&s).map_err(|e| Error::internal(format!("bad stored revision: {e}")))
    })
    .transpose()
}

fn add_revision(ctx: &Ctx<'_>, bp: &Blueprint) -> Result<u64> {
    let id = db::current_revision(ctx.c)? + 1;
    ctx.c.execute(
        "INSERT INTO revision (id, blueprint, created_at) VALUES (?1, ?2, ?3)",
        params![db::i(id), serde_json::to_string(bp)?, ctx.at],
    )?;
    Ok(id)
}

/// After a single-resource change: a new revision holding the reassembled blueprint, unless
/// its content equals the latest revision's.
pub(super) fn revision_after_change(ctx: &Ctx<'_>) -> Result<u64> {
    let cur = db::current_revision(ctx.c)?;
    let now = assemble(ctx.c)?;
    if cur > 0 {
        if let Some(latest) = revision_blueprint(ctx.c, cur)? {
            if flatten(&latest)? == flatten(&now)? {
                return Ok(cur);
            }
        }
    }
    add_revision(ctx, &now)
}

// ───────────── generations and secrets ─────────────

/// What of a pod needs new containers when it changes (exported for the v2 materialization,
/// `state/deploy.rs`, which applies the same generation rule).
pub(super) fn container_view(p: &Pod) -> Result<Value> {
    let mut p = p.clone();
    p.replicas = 0;
    p.autoscaling = None;
    p.stopped = false;
    Ok(serde_json::to_value(&p)?)
}

/// Pins the current versions of the secrets `app` references for `generation`, and drops
/// pins and digests of older generations no allocation holds any more.
pub(crate) fn pin_generation(c: &Connection, app: &App, pod: &str, generation: u64) -> Result<()> {
    let template = db::get_typed::<Pod>(c, Kind::Pod, &app.name, pod)?;
    let file_secrets = template
        .iter()
        .flat_map(|(p, _)| p.files.values())
        .filter_map(|v| match v {
            crate::v2::wire::EnvValue::Secret(binding) => Some(&binding.secret),
            crate::v2::wire::EnvValue::Plain(_) => None,
        });
    for secret in app.secrets.values().chain(file_secrets) {
        if let Some(s) = db::get_secret(c, secret)? {
            c.execute(
                "INSERT OR REPLACE INTO pinned_secret (app, pod, generation, secret, version)
                 VALUES (?1, ?2, ?3, ?4, ?5)",
                params![app.name, pod, db::i(generation), secret, db::i(s.version)],
            )?;
        }
    }
    let held: BTreeSet<u64> = db::allocs_with_prefix(c, &format!("{}/{}/", app.name, pod))?
        .into_iter()
        .map(|a| a.generation)
        .collect();
    let old: Vec<i64> = {
        let mut st = c.prepare_cached(
            "SELECT generation FROM generation_digest WHERE app = ?1 AND pod = ?2 AND generation < ?3
             UNION SELECT generation FROM pinned_secret WHERE app = ?1 AND pod = ?2 AND generation < ?3",
        )?;
        let rows = st.query_map(params![app.name, pod, db::i(generation)], |r| r.get(0))?;
        rows.collect::<rusqlite::Result<Vec<i64>>>()?
    };
    for g in old {
        if !held.contains(&db::u(g)) {
            c.execute(
                "DELETE FROM generation_digest WHERE app = ?1 AND pod = ?2 AND generation = ?3",
                params![app.name, pod, g],
            )?;
            c.execute(
                "DELETE FROM pinned_secret WHERE app = ?1 AND pod = ?2 AND generation = ?3",
                params![app.name, pod, g],
            )?;
        }
    }
    Ok(())
}

pub(super) fn load_app(c: &Connection, app: &str) -> Result<Option<App>> {
    Ok(db::get_typed::<App>(c, Kind::App, "", app)?.map(|(a, _)| a))
}

/// A new generation of one pod (restart, secret rotation, app env change).
pub(super) fn bump_pod(ctx: &Ctx<'_>, app: &App, row: &ResourceRow) -> Result<u64> {
    let generation = row.generation + 1;
    db::write_resource(
        ctx.c,
        Kind::Pod,
        &app.name,
        &row.name,
        &row.spec,
        generation,
    )?;
    db::raise_pod_generation_mark(ctx.c, &app.name, &row.name, generation)?;
    pin_generation(ctx.c, app, &row.name, generation)?;
    Ok(generation)
}

/// Upserts one resource with the generation rule; returns whether a pod generation bumped
/// (for pods) and whether an app's env or secrets changed (for apps).
fn upsert(
    ctx: &Ctx<'_>,
    key: &Key,
    spec: &Value,
    existing: Option<&ResourceRow>,
) -> Result<(bool, bool)> {
    let (kind, app, name) = key;
    if *kind == Kind::Webhook {
        super::webhook::validate_subscription(ctx.c, &serde_json::from_value(spec.clone())?)?;
    }
    match kind {
        Kind::Pod => {
            let mut pod: Pod = serde_json::from_value(spec.clone())?;
            let app_spec = load_app(ctx.c, app)?
                .ok_or_else(|| Error::invalid(format!("pod {name:?} names unknown app {app:?}")))?;
            let (generation, bumped) = match existing {
                // G22: a pod created again under an old name starts above every generation
                // the name ever had, so it never inherits that generation's digest or pins.
                None => (db::pod_generation_mark(ctx.c, app, name)? + 1, true),
                Some(old) => {
                    let old_pod: Pod = db::typed(old)?;
                    pod.stopped = old_pod.stopped;
                    if container_view(&old_pod)? != container_view(&pod)? {
                        (old.generation + 1, true)
                    } else {
                        (old.generation, false)
                    }
                }
            };
            let v = serde_json::to_value(&pod)?;
            if existing
                .map(|o| o.spec != v || o.generation != generation)
                .unwrap_or(true)
            {
                db::write_resource(ctx.c, *kind, app, name, &v, generation)?;
            }
            if bumped {
                db::raise_pod_generation_mark(ctx.c, app, name, generation)?;
                pin_generation(ctx.c, &app_spec, name, generation)?;
            }
            Ok((bumped, false))
        }
        Kind::App => {
            let mut a: App = serde_json::from_value(spec.clone())?;
            let mut env_changed = false;
            let generation = match existing {
                None => 1,
                Some(old) => {
                    let old_app: App = db::typed(old)?;
                    a.stopped = old_app.stopped;
                    env_changed = old_app.env != a.env || old_app.secrets != a.secrets;
                    if serde_json::to_value(&old_app)? != serde_json::to_value(&a)? {
                        old.generation + 1
                    } else {
                        old.generation
                    }
                }
            };
            let v = serde_json::to_value(&a)?;
            db::write_resource(ctx.c, *kind, app, name, &v, generation)?;
            if existing.is_none() {
                // EDGE-019: an app created again under an old name shows no finished run of
                // the deleted one (a run still being cancelled keeps its rows until it ends).
                for sql in [
                    "DELETE FROM job_run WHERE id IN (SELECT id FROM run WHERE app = ?1 AND done = 1)",
                    "DELETE FROM job_attempt WHERE id IN (SELECT id FROM run WHERE app = ?1 AND done = 1)",
                    "DELETE FROM run WHERE app = ?1 AND done = 1",
                ] {
                    ctx.c.execute(sql, [name])?;
                }
                // v2.md §12.2 payloads on this 1.0.0 path too.
                let revision = super::deploy::cluster_revision(ctx.c)?;
                ctx.event(
                    event_type::APP_CREATED,
                    serde_json::json!({
                        "app_id": name, "revision": revision, "generation": generation,
                    }),
                )?;
            } else if existing.map(|o| o.generation) != Some(generation) {
                let revision = super::deploy::cluster_revision(ctx.c)?;
                ctx.event(
                    event_type::APP_UPDATED,
                    serde_json::json!({
                        "app_id": name, "revision": revision, "generation": generation,
                        "requires_rollout": env_changed,
                    }),
                )?;
            }
            Ok((false, env_changed))
        }
        _ => {
            let mut v = spec.clone();
            if *kind == Kind::Autoscaling {
                if let Some(old) = existing {
                    let mut a: MachineAutoscaling = serde_json::from_value(v)?;
                    a.paused = db::typed::<MachineAutoscaling>(old)?.paused;
                    v = serde_json::to_value(&a)?;
                }
            }
            let generation = match existing {
                None => 1,
                Some(old) if old.spec != v => old.generation + 1,
                Some(old) => old.generation,
            };
            db::write_resource(ctx.c, *kind, app, name, &v, generation)?;
            if *kind == Kind::Autoscaling {
                super::idle_episodes::sync_policy(ctx, name)?;
            }
            if existing.is_none() {
                created_side_effects(ctx, *kind, app, name)?;
            }
            Ok((false, false))
        }
    }
}

fn created_side_effects(ctx: &Ctx<'_>, kind: Kind, app: &str, name: &str) -> Result<()> {
    match kind {
        // A new cron fires nothing at or before its creation.
        Kind::Cron => {
            ctx.c.execute(
                "INSERT OR IGNORE INTO cron_state (cron, paused, cursor) VALUES (?1, 0, ?2)",
                params![format!("{app}/{name}"), ctx.at],
            )?;
        }
        // A new cluster webhook starts at the current end of the event log.
        Kind::Webhook => {
            let seq = db::meta_get(ctx.c, "event_seq")?;
            ctx.c.execute(
                "INSERT OR IGNORE INTO webhook_cursor (webhook, seq) VALUES (?1, ?2)",
                params![name, seq],
            )?;
        }
        Kind::Route => {
            ctx.event(
                event_type::ROUTE_CREATED,
                serde_json::json!({ "app": app, "route": name }),
            )?;
        }
        Kind::Volume if super::volume_receipts::active(ctx.c)? => {
            ctx.event(
                event_type::VOLUME_CREATED,
                serde_json::json!({ "app": app, "volume": name }),
            )?;
        }
        Kind::Cell => {
            ctx.event(
                event_type::CELL_CREATED,
                serde_json::json!({ "cell": name }),
            )?;
        }
        _ => {}
    }
    Ok(())
}

fn delete_key(ctx: &Ctx<'_>, key: &Key) -> Result<()> {
    delete_key_with(ctx, key, true)
}

/// The 1.0.0 delete path of one resource row (stop intents, run stops, generation marks,
/// receipts). `legacy_events = false` (the v2 paths, `state/deploy.rs`) leaves out the 1.0.0
/// `app.deleted`/`route.deleted`/`volume.deleted` events: v2 emits its own catalog (v2.md §12).
pub(super) fn delete_key_with(ctx: &Ctx<'_>, key: &Key, legacy_events: bool) -> Result<()> {
    let (kind, app, name) = key;
    if *kind == Kind::Pod {
        if let Some(row) = db::get_resource(ctx.c, *kind, app, name)? {
            db::raise_pod_generation_mark(ctx.c, app, name, row.generation)?;
            db::retire_pod_generation(ctx.c, app, name, row.generation)?;
        }
    }
    db::delete_resource_row(ctx.c, *kind, app, name)?;
    if matches!(kind, Kind::App | Kind::Pod) {
        db::mark_workload_deleted(ctx.c, *kind, app, name, ctx.idx)?;
    }
    match kind {
        // G22: the deleted pod's digests and secret pins go once no allocation row holds
        // their generation; rows still stopping keep theirs (dropped with the last row).
        Kind::Pod => {
            for alloc in db::allocs_with_prefix(ctx.c, &format!("{app}/{name}/"))? {
                super::alloc::stop_intent(ctx, &alloc)?;
            }
            db::gc_generation_rows(ctx.c, app, name)?;
            ctx.c.execute(
                "DELETE FROM pod_scale_clock WHERE app = ?1 AND pod = ?2",
                params![app, name],
            )?;
        }
        Kind::Cron => {
            ctx.c.execute(
                "DELETE FROM cron_state WHERE cron = ?1",
                [format!("{app}/{name}")],
            )?;
            ctx.c.execute(
                "DELETE FROM cron_cutoff WHERE cron = ?1",
                [format!("{app}/{name}")],
            )?;
        }
        Kind::Webhook => {
            ctx.c
                .execute("DELETE FROM webhook_cursor WHERE webhook = ?1", [name])?;
            ctx.c
                .execute("DELETE FROM webhook_claim WHERE webhook = ?1", [name])?;
        }
        // EDGE-019: a run of a deleted job (its app deleted, or the job itself) is stopped
        // like a `replace` stop: the job task puts a stop intent on its attempt's
        // allocation, the machine removes the container, and the run ends `cancelled`.
        // No attempt starts under a stop intent (`ReplaceStopsBeforeStart` in `apply`).
        Kind::Job => {
            ctx.c.execute(
                "UPDATE run SET stop = 1 WHERE app = ?1 AND job = ?2 AND done = 0",
                params![app, name],
            )?;
        }
        Kind::App => {
            ctx.c.execute(
                "UPDATE run SET stop = 1 WHERE app = ?1 AND done = 0",
                [name],
            )?;
            // Its pods have already been retired. Include job attempts and any rows left
            // by an earlier pod deletion from before stop intents were written atomically.
            for alloc in db::allocs_with_prefix(ctx.c, &format!("{name}/"))? {
                super::alloc::stop_intent(ctx, &alloc)?;
            }
            if legacy_events {
                ctx.event(
                    event_type::APP_DELETED,
                    serde_json::json!({
                        "app_id": name,
                        "revision": super::deploy::cluster_revision(ctx.c)?,
                    }),
                )?;
            }
        }
        Kind::Route => {
            ctx.c.execute(
                "DELETE FROM route_ready_receipt WHERE app = ?1 AND route = ?2",
                params![app, name],
            )?;
            if legacy_events {
                ctx.event(
                    event_type::ROUTE_DELETED,
                    serde_json::json!({ "app": app, "route": name }),
                )?;
            }
        }
        Kind::Volume => {
            // G14: the data of a deleted volume no longer ties an instance to a machine.
            ctx.c.execute(
                "DELETE FROM volume_home WHERE scope = ?1 AND volume = ?2",
                params![app, name],
            )?;
            if legacy_events {
                ctx.event(
                    event_type::VOLUME_DELETED,
                    serde_json::json!({ "app": app, "volume": name }),
                )?;
            }
        }
        Kind::Cell => {
            ctx.c
                .execute("DELETE FROM cell_drain WHERE cell = ?1", [name])?;
            ctx.event(
                event_type::CELL_DELETED,
                serde_json::json!({ "cell": name }),
            )?;
        }
        Kind::Autoscaling => super::idle_episodes::delete_policy(ctx, name)?,
        _ => {}
    }
    Ok(())
}

pub(super) fn retained_volume(row: &ResourceRow) -> bool {
    row.kind == Kind::Volume && db::typed::<Volume>(row).map(|v| v.retain).unwrap_or(true)
}

/// Writes `desired` over the committed rows. Prune deletes omitted rows only with the flag,
/// and never a retained volume.
fn reconcile(ctx: &Ctx<'_>, desired: &BTreeMap<Key, Value>, prune: bool) -> Result<()> {
    let existing = committed_map(ctx.c)?;
    let mut bumped: BTreeSet<(String, String)> = BTreeSet::new();
    let mut env_changed: BTreeSet<String> = BTreeSet::new();
    // Key order puts apps before their pods (Kind::App < Kind::Pod).
    for (key, spec) in desired {
        let (b, e) = upsert(ctx, key, spec, existing.get(key))?;
        if b {
            bumped.insert((key.1.clone(), key.2.clone()));
        }
        if e {
            env_changed.insert(key.2.clone());
        }
    }
    for app in &env_changed {
        let Some(a) = load_app(ctx.c, app)? else {
            continue;
        };
        for row in db::list_kind_app(ctx.c, Kind::Pod, app)? {
            if !bumped.contains(&(app.clone(), row.name.clone())) {
                bump_pod(ctx, &a, &row)?;
            }
        }
    }
    // NoPruneWithoutFlag: without the flag an omitted resource stays.
    if prune {
        for (key, row) in existing.iter().rev() {
            if desired.contains_key(key) {
                continue;
            }
            // NoVolumeDeleteWithoutFlag: a volume is deleted only when its committed spec
            // has `retain = false`.
            if retained_volume(row) {
                continue;
            }
            delete_key(ctx, key)?;
        }
    }
    Ok(())
}

// ───────────── commands ─────────────

fn check_expected_revision(c: &Connection, expected: Option<u64>) -> Result<u64> {
    let cur = db::current_revision(c)?;
    // G20_NoLostUpdate: a conditional write based on an older revision is rejected.
    if let Some(e) = expected {
        if e != cur {
            return Err(violates(
                "G20_NoLostUpdate",
                format!("expected revision {e}, current is {cur}"),
            ));
        }
    }
    Ok(cur)
}

pub(crate) fn apply_blueprint(
    ctx: &Ctx<'_>,
    bp: &Blueprint,
    expected_revision: Option<u64>,
    prune: bool,
) -> Response {
    let cur = check_expected_revision(ctx.c, expected_revision)?;
    let desired = flatten(bp)?;
    // IdenticalApplyAddsNoRevision: same content as the latest revision adds none, but the
    // resources are still written (it resets an imperative scale).
    let same = cur > 0
        && match revision_blueprint(ctx.c, cur)? {
            Some(latest) => flatten(&latest)? == desired,
            None => false,
        };
    let revision = if same { cur } else { add_revision(ctx, bp)? };
    // AppliedAtomically: the whole blueprint is written inside this one entry.
    reconcile(ctx, &desired, prune)?;
    if !same || !super::lifecycle::active(ctx.c)? {
        ctx.event(
            event_type::BLUEPRINT_APPLIED,
            serde_json::json!({ "revision": revision }),
        )?;
    }
    if !same {
        super::lifecycle::set_revision(ctx, revision)?;
    }
    Ok(Outcome::Revision {
        revision,
        resource_version: None,
    })
}

pub(crate) fn rollback(ctx: &Ctx<'_>, revision: u64, expected_revision: Option<u64>) -> Response {
    check_expected_revision(ctx.c, expected_revision)?;
    let mut old = revision_blueprint(ctx.c, revision)?
        .ok_or_else(|| Error::not_found(format!("revision {revision}")))?;
    super::webhook::normalize_rollback(ctx.c, &mut old)?;
    let desired = flatten(&old)?;
    // HistoryAppendOnly: rollback commits a new revision with the old content.
    let new = add_revision(ctx, &old)?;
    // The live resources become the old content: what it lacks is pruned, exactly like an
    // apply with prune (NoVolumeDeleteWithoutFlag still keeps a retained volume).
    reconcile(ctx, &desired, true)?;
    ctx.event(
        event_type::BLUEPRINT_APPLIED,
        serde_json::json!({ "revision": new, "rollback_of": revision }),
    )?;
    super::lifecycle::set_revision(ctx, new)?;
    Ok(Outcome::Revision {
        revision: new,
        resource_version: None,
    })
}

/// The canonical rows one `PutResource` writes (an app may carry nested children).
pub(crate) fn put_rows(
    kind: Kind,
    app: Option<&str>,
    name: &str,
    spec: &Value,
) -> Result<BTreeMap<Key, Value>> {
    let mismatch = || Error::invalid(format!("spec name does not match {name:?}"));
    let need_app = || {
        app.filter(|a| !a.is_empty())
            .ok_or_else(|| Error::invalid(format!("a {} needs an app", kind.as_str())))
    };
    let mut bp = Blueprint::default();
    match kind {
        Kind::Cell => bp.cells.push(serde_json::from_value(spec.clone())?),
        Kind::App => bp.apps.push(serde_json::from_value(spec.clone())?),
        Kind::Registry => bp.registries.push(serde_json::from_value(spec.clone())?),
        Kind::Connection => {
            let mut c: Connection_ = serde_json::from_value(spec.clone())?;
            c.name.get_or_insert_with(|| name.to_string());
            bp.connections.push(c)
        }
        Kind::Webhook => bp.webhooks.push(serde_json::from_value(spec.clone())?),
        Kind::Autoscaling => bp.autoscaling.push(serde_json::from_value(spec.clone())?),
        Kind::Pod => {
            let p: Pod = serde_json::from_value(spec.clone())?;
            check_name("pod", &p.name)?;
            super::alloc::resources_quantity(p.resources.as_ref())?;
            if p.name != name {
                return Err(mismatch());
            }
            let mut m = BTreeMap::new();
            let mut p = p;
            p.stopped = false;
            insert(
                &mut m,
                Kind::Pod,
                need_app()?,
                name,
                serde_json::to_value(&p)?,
            )?;
            return Ok(m);
        }
        Kind::Volume => {
            let mut v: Volume = serde_json::from_value(spec.clone())?;
            v.app = Some(need_app()?.to_string());
            bp.volumes.push(v)
        }
        Kind::Route => {
            let mut r: Route = serde_json::from_value(spec.clone())?;
            r.app = Some(need_app()?.to_string());
            bp.routes.push(r)
        }
        Kind::Job => {
            let mut j: Job = serde_json::from_value(spec.clone())?;
            j.app = Some(need_app()?.to_string());
            bp.jobs.push(j)
        }
        Kind::Cron => {
            let mut c: Cron = serde_json::from_value(spec.clone())?;
            c.app = Some(need_app()?.to_string());
            if c.name != name {
                return Err(mismatch());
            }
            // The job is checked against committed state by the caller.
            let mut m = BTreeMap::new();
            push_cron(&mut m, need_app()?, &c)?;
            return Ok(m);
        }
        Kind::Role | Kind::Cluster => return Err(Error::invalid("not a blueprint kind")),
    }
    let m = flatten(&bp)?;
    let top = (
        kind,
        app.filter(|_| kind_is_child(kind))
            .unwrap_or("")
            .to_string(),
        name.to_string(),
    );
    if !m.contains_key(&top) {
        return Err(mismatch());
    }
    Ok(m)
}

fn kind_is_child(k: Kind) -> bool {
    matches!(
        k,
        Kind::Pod | Kind::Volume | Kind::Route | Kind::Job | Kind::Cron
    )
}

/// A request admitted before a deletion cannot affect a later resource under the same name.
/// Ordinary writes and rollouts do not advance this fence, so concurrent scales still merge.
fn check_workload_fence(
    ctx: &Ctx<'_>,
    kind: Kind,
    app: &str,
    name: &str,
    observed_at: Option<LogIndex>,
) -> Result<()> {
    if let Some(observed_at) = observed_at
        && matches!(kind, Kind::App | Kind::Pod)
        && db::workload_deleted_at(ctx.c, kind, app, name)? > observed_at
    {
        let target = if app.is_empty() {
            name.into()
        } else {
            format!("{app}/{name}")
        };
        return Err(Error::not_found(format!("{} {target:?}", kind.as_str())));
    }
    Ok(())
}

pub(super) fn check_pod_workload_fence(
    ctx: &Ctx<'_>,
    app: &str,
    pod: Option<&str>,
    observed_at: Option<LogIndex>,
) -> Result<()> {
    // Missing at admission, even if a create committed before this action reached the log.
    // Apply checks idempotency before this guard so a replay still gets its original result.
    if observed_at == Some(0) {
        return Err(Error::not_found(match pod {
            Some(pod) => format!("pod {app}/{pod}"),
            None => format!("app {app:?}"),
        }));
    }
    check_workload_fence(ctx, Kind::App, "", app, observed_at)?;
    if let Some(pod) = pod {
        check_workload_fence(ctx, Kind::Pod, app, pod, observed_at)?;
    }
    Ok(())
}

pub(crate) fn put_resource(
    ctx: &Ctx<'_>,
    kind: Kind,
    app: Option<&str>,
    name: &str,
    spec: &Value,
    expected_version: Option<u64>,
    observed_at: Option<LogIndex>,
) -> Response {
    let app_key = if kind_is_child(kind) {
        app.unwrap_or("")
    } else {
        ""
    };
    let existing = db::get_resource(ctx.c, kind, app_key, name)?;
    // Rule "Imperative changes": a partial change carries the version it read; any change
    // committed since (a scale, a pause, an apply) moved the version, so it is rejected
    // instead of writing back a spec read before that commit.
    if let Some(want) = expected_version {
        let cur = existing.as_ref().map(|r| r.version).unwrap_or(0);
        if cur != want {
            return Err(violates(
                "AppliedAtomically",
                format!("{} {name:?} is at version {cur}, not {want}", kind.as_str()),
            ));
        }
    }
    match kind {
        Kind::Cluster => {
            let s: ClusterSettings = serde_json::from_value(spec.clone())?;
            if name != "cluster" {
                return Err(Error::invalid(
                    "the cluster settings row is named \"cluster\"",
                ));
            }
            if s.machine_prefix < s.pod_cidr.prefix_len() || s.machine_prefix > 30 {
                return Err(Error::invalid(
                    "machine prefix must be inside the pod CIDR, at most /30",
                ));
            }
            let v = serde_json::to_value(&s)?;
            match existing {
                Some(old) if old.spec != v => {
                    return Err(Error::conflict("cluster settings are fixed at init"));
                }
                Some(_) => {}
                None => db::write_resource(ctx.c, Kind::Cluster, "", "cluster", &v, 1)?,
            }
            Ok(Outcome::Done)
        }
        Kind::Role => {
            let r: Role = serde_json::from_value(spec.clone())?;
            check_name("role", &r.name)?;
            if r.name != name {
                return Err(Error::invalid("spec name does not match"));
            }
            if matches!(name, "admin" | "read" | "join") {
                return Err(Error::invalid("built-in roles cannot be changed"));
            }
            let v = serde_json::to_value(&r)?;
            let previous_version = existing.as_ref().map(|old| old.version);
            let generation = existing.map(|o| o.generation + 1).unwrap_or(1);
            db::write_resource(ctx.c, Kind::Role, "", name, &v, generation)?;
            if db::scoped_roles_active(ctx.c)? {
                let version = db::get_resource(ctx.c, Kind::Role, "", name)?
                    .ok_or_else(|| Error::internal("updated role is missing"))?
                    .version;
                db::track_role_version(ctx.c, name, previous_version, version)?;
            }
            Ok(Outcome::Done)
        }
        _ => {
            let rows = put_rows(kind, app, name, spec)?;
            if kind == Kind::Pod {
                check_workload_fence(ctx, Kind::App, "", app_key, observed_at)?;
            }
            for (kind, app, name) in rows.keys() {
                check_workload_fence(ctx, *kind, app, name, observed_at)?;
            }
            if kind_is_child(kind) && load_app(ctx.c, app_key)?.is_none() {
                return Err(Error::not_found(format!("app {app_key:?}")));
            }
            if kind == Kind::Cron {
                let job = spec.get("job").and_then(Value::as_str).unwrap_or("");
                let in_put = rows.contains_key(&(Kind::Job, app_key.to_string(), job.to_string()));
                if !in_put && db::get_resource(ctx.c, Kind::Job, app_key, job)?.is_none() {
                    return Err(Error::invalid(format!("cron names unknown job {job:?}")));
                }
            }
            reconcile(ctx, &rows, false)?;
            // `paused` is a server-side flag a blueprint never carries (and `upsert` keeps);
            // a put that names it (pause, resume) sets it.
            if kind == Kind::Autoscaling {
                if let Some(paused) = spec.get("paused").and_then(Value::as_bool) {
                    if let Some(row) = db::get_resource(ctx.c, kind, "", name)? {
                        let mut a: MachineAutoscaling = db::typed(&row)?;
                        if a.paused != paused {
                            a.paused = paused;
                            let v = serde_json::to_value(&a)?;
                            db::write_resource(ctx.c, kind, "", name, &v, row.generation)?;
                            super::idle_episodes::sync_policy(ctx, name)?;
                        }
                    }
                }
            }
            let revision = revision_after_change(ctx)?;
            let resource_version =
                db::get_resource(ctx.c, kind, app_key, name)?.map(|row| row.version);
            Ok(Outcome::Revision {
                revision,
                resource_version,
            })
        }
    }
}

pub(crate) fn delete_resource(
    ctx: &Ctx<'_>,
    kind: Kind,
    app: Option<&str>,
    name: &str,
    expected_version: Option<u64>,
) -> Response {
    let app_key = if kind_is_child(kind) {
        app.unwrap_or("")
    } else {
        ""
    };
    let Some(row) = db::get_resource(ctx.c, kind, app_key, name)? else {
        if expected_version.is_some() {
            return Err(Error::conflict("the resource changed"));
        }
        return Err(Error::not_found(format!("{} {name:?}", kind.as_str())));
    };
    if expected_version.is_some_and(|version| version != row.version) {
        return Err(Error::conflict("the resource changed"));
    }
    let outcome = match kind {
        Kind::Cluster => Err(Error::invalid("the cluster settings cannot be deleted")),
        Kind::Role => {
            db::delete_resource_row(ctx.c, kind, "", name)?;
            db::untrack_role(ctx.c, name)?;
            Ok(Outcome::Done)
        }
        _ => {
            let users = referrers(ctx.c, kind, app_key, name)?;
            if !users.is_empty() {
                return Err(Error::conflict(format!(
                    "{} {:?} is still used by {}",
                    kind.as_str(),
                    if app_key.is_empty() {
                        name.to_string()
                    } else {
                        format!("{app_key}/{name}")
                    },
                    users.join(", ")
                )));
            }
            if kind == Kind::App {
                for k in [Kind::Pod, Kind::Route, Kind::Cron, Kind::Job, Kind::Volume] {
                    for child in db::list_kind_app(ctx.c, k, name)? {
                        // A retained volume outlives its app.
                        if retained_volume(&child) {
                            continue;
                        }
                        delete_key(ctx, &(k, name.to_string(), child.name.clone()))?;
                    }
                }
            }
            if kind == Kind::Job {
                let crons = db::list_kind_app(ctx.c, Kind::Cron, app_key)?;
                if crons
                    .iter()
                    .any(|c| c.spec.get("job").and_then(Value::as_str) == Some(name))
                {
                    return Err(Error::conflict(format!("job {name:?} is used by a cron")));
                }
            }
            delete_key(ctx, &(kind, app_key.to_string(), row.name.clone()))?;
            let revision = revision_after_change(ctx)?;
            Ok(Outcome::Revision {
                revision,
                resource_version: None,
            })
        }
    }?;
    if expected_version.is_none() {
        return Ok(outcome);
    }
    let revision = match outcome {
        Outcome::Revision { revision, .. } => Some(revision),
        Outcome::Done => None,
        _ => return Err(Error::internal("unexpected resource delete result")),
    };
    Ok(Outcome::ResourceDeleted {
        revision,
        resource_version: db::u(db::next_resource_version(ctx.c)?),
    })
}

/// EDGE-016: the committed resources that still use the resource a delete names, whether
/// they run, are stopped or are scaled to 0. Deleting an app takes its own children with it,
/// so only references from outside count there (none are listed for an app).
fn referrers(c: &Connection, kind: Kind, app: &str, name: &str) -> Result<Vec<String>> {
    let mut users = Vec::new();
    let label = |k: Kind, a: &str, n: &str| {
        if a.is_empty() {
            format!("{} {n:?}", k.as_str())
        } else {
            format!("{} {:?}", k.as_str(), format!("{a}/{n}"))
        }
    };
    match kind {
        Kind::Volume => {
            // A pod-level mount resolves to its app's volume first, then a top-level one.
            for k in [Kind::Pod, Kind::Job] {
                for row in db::list_kind(c, k)? {
                    let owner = row.app.clone().unwrap_or_default();
                    if !app.is_empty() && owner != app {
                        continue;
                    }
                    if app.is_empty() && db::get_resource(c, Kind::Volume, &owner, name)?.is_some()
                    {
                        continue;
                    }
                    let mounts: Vec<Mount> = match k {
                        Kind::Pod => db::typed::<Pod>(&row)?.mounts,
                        _ => db::typed::<Job>(&row)?.mounts,
                    };
                    if mounts.iter().any(|m| m.volume == name) {
                        users.push(label(k, &owner, &row.name));
                    }
                }
            }
        }
        Kind::Registry => {
            let Some(row) = db::get_resource(c, Kind::Registry, "", name)? else {
                return Ok(users);
            };
            let registry: Registry = db::typed(&row)?;
            for k in [Kind::Pod, Kind::Job] {
                for row in db::list_kind(c, k)? {
                    let image = match k {
                        Kind::Pod => db::typed::<Pod>(&row)?.image,
                        _ => db::typed::<Job>(&row)?.image,
                    };
                    if crate::scheduler::digest::image_uses_registry(&image, &registry.url) {
                        users.push(label(k, &row.app.clone().unwrap_or_default(), &row.name));
                    }
                }
            }
        }
        Kind::Cell => {
            for m in db::all_machines(c)? {
                if m.info.cell.as_deref() == Some(name) {
                    users.push(format!("machine {}", m.id));
                }
            }
            let names = |p: Option<&Placement>| {
                p.and_then(|p| p.cells.as_ref())
                    .is_some_and(|cells| cells.iter().any(|x| x == name))
            };
            for row in db::list_kind(c, Kind::App)? {
                if names(Some(&db::typed::<App>(&row)?.placement)) {
                    users.push(label(Kind::App, "", &row.name));
                }
            }
            for row in db::list_kind(c, Kind::Pod)? {
                if names(db::typed::<Pod>(&row)?.placement.as_ref()) {
                    users.push(label(
                        Kind::Pod,
                        &row.app.clone().unwrap_or_default(),
                        &row.name,
                    ));
                }
            }
            for row in db::list_kind(c, Kind::Autoscaling)? {
                if db::typed::<MachineAutoscaling>(&row)?.cell.as_deref() == Some(name) {
                    users.push(label(Kind::Autoscaling, "", &row.name));
                }
            }
        }
        Kind::Pod => {
            for row in db::list_kind_app(c, Kind::Pod, app)? {
                if row.name != name && db::typed::<Pod>(&row)?.depends_on.iter().any(|d| d == name)
                {
                    users.push(label(Kind::Pod, app, &row.name));
                }
            }
            for row in db::list_kind_app(c, Kind::Route, app)? {
                let route: Route = db::typed(&row)?;
                if route.target.rsplit_once(':').map(|(p, _)| p) == Some(name) {
                    users.push(label(Kind::Route, app, &row.name));
                }
            }
            let end = format!("{app}/{name}");
            for row in db::list_kind(c, Kind::Connection)? {
                let x: Connection_ = db::typed(&row)?;
                if x.source == end || x.target == end {
                    users.push(label(Kind::Connection, "", &row.name));
                }
            }
        }
        _ => {}
    }
    Ok(users)
}

/// CON014_AtMostOneSurge (WorkloadRollout `CommitScale`, decision 62): the commit that lowers
/// the count of `app/pod` to `replicas` also gives every copy of an ordinal it drops, old or
/// new generation, its stop intent, so no extra copy (a surge included) outlives the scale
/// until the next reconciler pass. Every path that writes a lower count calls it in the same
/// apply: `ScalePod` (legacy API, autoscaler) and an app deploy, batch deploy or rollback
/// (`deploy::materialize_app`). A dropped copy stops like any other ([`super::alloc::release`]:
/// the stop gate for a ready pod; a stateful copy's row stays until its machine confirms).
pub(crate) fn release_dropped_slots(
    ctx: &Ctx<'_>,
    app: &str,
    pod: &str,
    replicas: u32,
) -> Result<()> {
    for a in db::allocs_with_prefix(ctx.c, &format!("{app}/{pod}/"))? {
        if a.instance.ordinal >= replicas && a.state == AllocationState::Active {
            super::alloc::release(ctx, &a.instance, a.generation, false, None)?;
        }
    }
    super::lifecycle::slots_dropped(ctx.c, app, pod, replicas)
}

/// Rule "Imperative changes": the replica count is merged into the committed spec here, so
/// a concurrent apply is never partly undone (AppliedAtomically).
pub(crate) fn scale(
    ctx: &Ctx<'_>,
    app: &str,
    pod: &str,
    replicas: u32,
    bounded: bool,
    observed_at: Option<LogIndex>,
) -> Response {
    check_pod_workload_fence(ctx, app, Some(pod), observed_at)?;
    let Some(row) = db::get_resource(ctx.c, Kind::Pod, app, pod)? else {
        return Err(Error::not_found(format!("pod {app}/{pod}")));
    };
    let mut p: Pod = db::typed(&row)?;
    let replicas = if bounded {
        let effective = p
            .autoscaling
            .as_ref()
            .map_or(replicas, |policy| policy.clamp_replicas(replicas));
        check_replica_names(pod, effective)?;
        effective
    } else {
        replicas
    };
    if p.replicas == replicas {
        return Ok(Outcome::Done);
    }
    // Decision 61: slots the autoscaler adds do not degrade the app before their pod reports.
    if replicas > p.replicas {
        super::lifecycle::slots_added(ctx.c, app, pod, p.replicas, replicas, true)?;
    }
    p.replicas = replicas;
    db::write_resource(
        ctx.c,
        Kind::Pod,
        app,
        pod,
        &serde_json::to_value(&p)?,
        row.generation,
    )?;
    release_dropped_slots(ctx, app, pod, replicas)?;
    if bounded && p.autoscaling.is_some() {
        ctx.c.execute(
            "INSERT INTO pod_scale_clock (app, pod, changed_at) VALUES (?1, ?2, ?3)
             ON CONFLICT(app, pod) DO UPDATE SET changed_at = excluded.changed_at",
            params![app, pod, ctx.at],
        )?;
    }
    Ok(Outcome::Done)
}

/// Rule "Secrets": a new version commits a new generation of every pod that references the
/// secret (OneSecretVersionPerGeneration): exactly the apps of
/// [`super::secrets::apps_to_roll_out`]. Handlers and crons read the current version at
/// their next run.
fn roll_out_secret(ctx: &Ctx<'_>, name: &str) -> Result<()> {
    for app in super::secrets::apps_to_roll_out(ctx.c, name)? {
        let Some(a) = load_app(ctx.c, &app)? else {
            continue;
        };
        for row in db::list_kind_app(ctx.c, Kind::Pod, &app)? {
            bump_pod(ctx, &a, &row)?;
        }
    }
    Ok(())
}

/// `PutSecret`. Without `v2` (1.0.0 `/v1`): always a new version. With `v2` (P5):
/// `set` of an identical value (same keyed digest) changes nothing and rolls nothing out;
/// `rotate` always writes a new version and needs the secret to exist; a registry login
/// writes its `Kind::Registry` row and never restarts a pod.
pub(crate) fn put_secret(
    ctx: &Ctx<'_>,
    name: &str,
    ciphertext: &[u8],
    v2: Option<&SecretWrite>,
) -> Response {
    use super::secrets as s;
    if name.is_empty() || name.len() > 253 {
        return Err(Error::invalid("bad secret name"));
    }
    let Some(w) = v2 else {
        let version = s::write_version(ctx.c, name, ciphertext)?;
        s::put_meta(ctx.c, name, None, None, ctx.at)?;
        roll_out_secret(ctx, name)?;
        return Ok(Outcome::SecretVersion { version });
    };
    match (&w.registry, s::registry_host_of(name)) {
        (Some(login), Some(host)) if host == login.host => {}
        (None, None) => {}
        _ => return Err(Error::invalid("registry login and secret name disagree")),
    }
    let current = db::get_secret(ctx.c, name)?;
    if w.rotate && current.is_none() {
        return Err(Error::not_found(format!("secret {name:?} not found")));
    }
    let meta = s::meta(ctx.c, name)?;
    if let (Some(current), Some(meta), false) = (&current, &meta, w.rotate) {
        let same_value = meta.digest.as_deref() == Some(w.digest.as_slice());
        let same_login = match &w.registry {
            None => true,
            Some(login) => {
                meta.username.as_deref() == Some(login.username.as_str())
                    && db::get_resource(ctx.c, Kind::Registry, "", &login.host)?.is_some()
            }
        };
        if same_value && same_login {
            return Ok(Outcome::Secret {
                version: current.version,
                updated_at: meta.updated_at,
                changed: false,
            });
        }
    }
    let version = s::write_version(ctx.c, name, ciphertext)?;
    let username = w.registry.as_ref().map(|l| l.username.as_str());
    s::put_meta(ctx.c, name, Some(&w.digest), username, ctx.at)?;
    match &w.registry {
        Some(login) => s::write_registry_row(ctx.c, login)?,
        None => roll_out_secret(ctx, name)?,
    }
    Ok(Outcome::Secret {
        version,
        updated_at: ctx.at,
        changed: true,
    })
}

/// `DeleteSecret`. Refused (`conflict`, naming every user) while anything references the
/// secret ([`super::secrets::secret_users`]); `not_found` when absent. A registry login's
/// password secret takes its `Kind::Registry` row with it and never stops a running pod.
pub(crate) fn delete_secret(ctx: &Ctx<'_>, name: &str) -> Response {
    let Some(secret) = db::get_secret(ctx.c, name)? else {
        // A login a 1.0.0 `Registry` resource declared (its password a user secret, kept):
        // removing the login for its host drops the row.
        if let Some(host) = super::secrets::registry_host_of(name) {
            if super::secrets::registry_rows_exist(ctx.c, host)? {
                super::secrets::delete_registry_rows(ctx.c, host)?;
                super::secrets::delete_meta(ctx.c, name)?;
                return Ok(Outcome::Done);
            }
        }
        return Err(Error::not_found(format!("secret {name:?} not found")));
    };
    if let Some(host) = super::secrets::registry_host_of(name) {
        super::secrets::delete_registry_rows(ctx.c, host)?;
        super::secrets::forget_registry_password(ctx.c, name, secret.version)?;
        super::secrets::delete_meta(ctx.c, name)?;
        return Ok(Outcome::Done);
    }
    let users = super::secrets::secret_users(ctx.c, name)?;
    if !users.is_empty() {
        let users: Vec<String> = users.iter().map(ToString::to_string).collect();
        return Err(Error::conflict(format!(
            "secret {name:?} is referenced by {}",
            users.join(", ")
        )));
    }
    super::secrets::forget_unassigned(ctx.c, name, secret.version)?;
    ctx.c
        .execute("DELETE FROM secret WHERE name = ?1", [name])?;
    super::secrets::delete_meta(ctx.c, name)?;
    Ok(Outcome::Done)
}

pub(crate) fn set_stopped(
    ctx: &Ctx<'_>,
    app: &str,
    pod: Option<&str>,
    stopped: bool,
    observed_at: Option<LogIndex>,
) -> Response {
    check_pod_workload_fence(ctx, app, pod, observed_at)?;
    match pod {
        Some(p) => {
            let Some(row) = db::get_resource(ctx.c, Kind::Pod, app, p)? else {
                return Err(Error::not_found(format!("pod {app}/{p}")));
            };
            let mut spec: Pod = db::typed(&row)?;
            spec.stopped = stopped;
            db::write_resource(
                ctx.c,
                Kind::Pod,
                app,
                p,
                &serde_json::to_value(&spec)?,
                row.generation,
            )?;
        }
        None => {
            let Some(row) = db::get_resource(ctx.c, Kind::App, "", app)? else {
                return Err(Error::not_found(format!("app {app:?}")));
            };
            let mut spec: App = db::typed(&row)?;
            let was_stopped = spec.stopped;
            spec.stopped = stopped;
            db::write_resource(
                ctx.c,
                Kind::App,
                "",
                app,
                &serde_json::to_value(&spec)?,
                row.generation,
            )?;
            if was_stopped != stopped {
                super::activation::suspension(ctx, app, stopped)?;
            }
            // Before the lifecycle protocol is active (`lifecycle::observe` emits it then),
            // once per stop: a repeated stop of a stopped app announces nothing.
            if stopped && !was_stopped && !super::lifecycle::active(ctx.c)? {
                ctx.event(
                    event_type::APP_STOPPED,
                    serde_json::json!({ "app_id": app }),
                )?;
            }
        }
    }
    Ok(Outcome::Done)
}

pub(crate) fn restart(
    ctx: &Ctx<'_>,
    app: &str,
    pod: Option<&str>,
    observed_at: Option<LogIndex>,
) -> Response {
    check_pod_workload_fence(ctx, app, pod, observed_at)?;
    let a = load_app(ctx.c, app)?.ok_or_else(|| Error::not_found(format!("app {app:?}")))?;
    let rows = match pod {
        Some(p) => vec![
            db::get_resource(ctx.c, Kind::Pod, app, p)?
                .ok_or_else(|| Error::not_found(format!("pod {app}/{p}")))?,
        ],
        None => db::list_kind_app(ctx.c, Kind::Pod, app)?,
    };
    for row in rows {
        // Restart the app's original pods. A deleted child may have a replacement by now.
        if pod.is_none()
            && let Some(observed_at) = observed_at
            && db::workload_deleted_at(ctx.c, Kind::Pod, app, &row.name)? > observed_at
        {
            continue;
        }
        bump_pod(ctx, &a, &row)?;
    }
    Ok(Outcome::Done)
}

// ───────────── plan ─────────────

/// One line of `cluster.plan(blueprint)`: `action` is `create`, `update` or `delete`.
#[derive(Clone, Debug, PartialEq, serde::Serialize, serde::Deserialize)]
pub struct PlanChange {
    pub action: String,
    pub kind: Kind,
    pub app: Option<String>,
    pub name: String,
    /// `{"before": .., "after": ..}` (either may be null).
    pub diff: Value,
}

/// The changes `ApplyBlueprint { blueprint, prune }` would make against the reader's
/// applied state. Mutates nothing (B01).
pub fn plan_blueprint(
    reader: &StateReader,
    bp: &Blueprint,
    prune: bool,
) -> Result<Vec<PlanChange>> {
    let desired = flatten(bp)?;
    let conn = super::lock(&reader.conn)?;
    let existing = committed_map(&conn)?;
    let mut out = Vec::new();
    let change = |action: &str, key: &Key, before: Value, after: Value| PlanChange {
        action: action.to_string(),
        kind: key.0,
        app: (!key.1.is_empty()).then(|| key.1.clone()),
        name: key.2.clone(),
        diff: serde_json::json!({ "before": before, "after": after }),
    };
    for (key, spec) in &desired {
        match existing.get(key) {
            None => out.push(change("create", key, Value::Null, spec.clone())),
            Some(row) => {
                let mut old = row.spec.clone();
                if let Some(o) = old.as_object_mut() {
                    o.remove("stopped");
                }
                if &old != spec {
                    out.push(change("update", key, old, spec.clone()));
                }
            }
        }
    }
    if prune {
        for (key, row) in &existing {
            if !desired.contains_key(key) && !retained_volume(row) {
                out.push(change("delete", key, row.spec.clone(), Value::Null));
            }
        }
    }
    Ok(out)
}
