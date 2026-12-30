//! All desired-state writes for a deployment share the enclosing command savepoint.
//! The first changed declaration advances the revision. The outer call alone records
//! the deployment, including the generations of unchanged apps.

pub(crate) use super::deploy::{LocalGrowth, plain_images};
use super::{StateReader, apply::Ctx, db, decl, decl_cron, deploy, held, volumes};
use crate::contract::{validate, wire};
use crate::types::*;
use crate::{Error, Result};
use rusqlite::{Connection as Db, OptionalExtension, params};
use serde_json::{Value, json};
use std::cell::RefCell;
use std::collections::{BTreeMap, BTreeSet};

pub(super) struct Writes {
    pub base: u64,
    pub targets: RefCell<Vec<DeploymentTarget>>,
    /// EDGE-024: [`DeploymentBatch::measured`].
    pub measured: Vec<MeasuredVolume>,
    /// (1.2.12) [`DeploymentBatch::tokens`].
    pub tokens: BTreeMap<String, PreviewToken>,
    /// (1.2.12) `Redeploy`: its app gets a new version even when nothing differs.
    pub redeploy: bool,
}

fn public(kind: DeclKind) -> &'static str {
    if kind == DeclKind::Cron {
        "job"
    } else {
        kind.as_str()
    }
}

pub(crate) fn name(kind: DeclKind, id: &str) -> String {
    format!("{}/{id}", public(kind))
}

pub(crate) fn at(i: usize, mut e: Error) -> Error {
    if let Some(path) = &e.path {
        let public_path = crate::contract::declarations::field_path(path);
        e.message = e.message.replacen(path, &public_path, 1);
        e.path = Some(public_path);
    }
    let code = e.code;
    let mut error = wire::prefix_path(&format!("resources[{i}]"), e);
    error.code = code;
    error
}

/// An error of a whole deploy body inside `resources[i].spec` (a number out of range, which
/// no `spec` value can hold), named as [`at`] names the errors of item `i`.
pub(crate) fn in_body(e: Error) -> Error {
    let Some(path) = e.path.as_deref() else {
        return e;
    };
    let item = path
        .strip_prefix("resources[")
        .and_then(|p| p.split_once("].spec."))
        .and_then(|(i, field)| Some((i.parse().ok()?, field)));
    let Some((i, field)) = item else {
        return e;
    };
    let reason = e
        .message
        .strip_prefix(&format!("{path}: "))
        .unwrap_or(&e.message);
    at(i, Error::invalid_at(field, reason))
}

fn deploy_scope(c: &Db, actor: &TokenId, adopt: bool, now: Millis) -> Result<Option<wire::Labels>> {
    if actor.0 == "local" {
        return Ok(None);
    }
    let record = super::tokens::get_record(c, actor)?
        .filter(|t| t.usable(now))
        .ok_or_else(|| Error::unauthenticated("invalid or expired credential"))?;
    match record.scope {
        wire::Scope::Admin => Ok(None),
        _ if adopt => Err(Error::forbidden("adoption requires admin")),
        wire::Scope::Deploy => Ok(Some(record.labels)),
        _ => Err(Error::forbidden("deployment exceeds workload scope")),
    }
}

pub(super) fn authorize(c: &Db, batch: &DeploymentBatch, now: Millis) -> Result<()> {
    let scope = deploy_scope(c, &batch.actor, !batch.adopt.is_empty(), now)?;
    if batch.resources.is_empty() || batch.positions.len() != batch.resources.len() {
        return Err(Error::invalid("invalid deployment resources"));
    }
    let mut seen = BTreeSet::new();
    for (kind, d) in &batch.resources {
        if !seen.insert((*kind, &d.id)) {
            return Err(Error::invalid("duplicate deployment resource"));
        }
        if let Some(labels) = &scope {
            crate::contract::declarations::authorize_deploy(
                c,
                labels,
                public(*kind),
                &d.id,
                &d.declared,
            )?;
        }
    }
    Ok(())
}

// A historical declaration can be restored by rollback after the app has changed again.
// Keep the reader floor in replicated metadata once the new format is committed.
const SCALING_FORMAT: &str = "scaling_format_1_2_11";

/// (1.3.1) A declared pod without a maximum: neither the word nor its template is known before.
const NO_MAXIMUM_FORMAT: &str = "no_maximum_format_1_3_1";

pub(super) fn check_reader(c: &Db, info: &MachineInfo) -> Result<()> {
    for (format, first, what) in [
        (SCALING_FORMAT, "1.2.11", "this cluster's scaling policies"),
        (
            NO_MAXIMUM_FORMAT,
            "1.3.1",
            "this cluster's pods without a maximum",
        ),
    ] {
        if !crate::update::release::compare(&info.daemon_version, first).is_some_and(|v| v.is_ge())
            && db::meta_get(c, format)? != 0
        {
            return Err(Error::conflict(format!(
                "{what} require nca {first} or later"
            )));
        }
    }
    Ok(())
}

/// Check both proposal paths and apply. A mixed cluster can still deploy every old policy.
fn check_compatibility(c: &Db, batch: &DeploymentBatch) -> Result<bool> {
    super::wake::check_private_deploy(c, batch)?;
    let new_format = batch.resources.iter().any(|(kind, d)| {
        let scale = &d.declared["scale"];
        *kind == DeclKind::App
            && scale.is_object()
            && (scale["max"].is_null()
                || scale["rules"]
                    .as_array()
                    .is_some_and(|rules| rules.iter().any(|r| r["type"] == "requests")))
    });
    if new_format && !super::update::supports(c, "1.2.11")? {
        return Err(Error::conflict(
            "requests and scaling without a maximum require a completed cluster update to 1.2.11 or later",
        ));
    }
    if has_steps(batch) {
        super::steps::require(c, "a deploy with `rollout`")?;
    }
    if has_no_maximum(batch) && !super::update::supports(c, "1.3.1")? {
        return Err(Error::conflict(
            "max_cpu or max_memory \"unlimited\" needs nca 1.3.1 on every machine: try again once \
             the update of the cluster is over",
        ));
    }
    Ok(new_format)
}

fn has_no_maximum(batch: &DeploymentBatch) -> bool {
    batch.resources.iter().any(|(kind, d)| {
        let pod = &d.declared["pod_spec"];
        matches!(kind, DeclKind::App | DeclKind::Cron)
            && (pod["max_cpu"] == wire::UNLIMITED || pod["max_memory"] == wire::UNLIMITED)
    })
}

fn has_steps(batch: &DeploymentBatch) -> bool {
    let app = |(kind, d): &(DeclKind, AppDecl)| {
        *kind == DeclKind::App && !d.declared["rollout"].is_null()
    };
    batch.resources.iter().any(app)
}

/// Only a hint for choosing the direct proposal path. No pin leaves the
/// replica here. Apply resolves every Reuse instruction in committed state.
pub(crate) fn reusable_apps(state: &StateReader, batch: &DeploymentBatch) -> Result<bool> {
    state.read(|c| {
        let mut query = c.prepare_cached("SELECT resolved_images FROM app_decl WHERE app=?1")?;
        for (kind, d) in &batch.resources {
            if *kind != DeclKind::App {
                return Ok(false);
            }
            let Some(images) = query
                .query_row([&d.id], |r| r.get::<_, String>(0))
                .optional()?
            else {
                return Ok(false);
            };
            let pins: StoredPins = serde_json::from_str(&images)?;
            if !d.images.keys().all(|image| pins.contains_key(image)) {
                return Ok(false);
            }
        }
        check_compatibility(c, batch)?;
        Ok(true)
    })
}

pub(crate) fn preflight(state: &StateReader, batch: &DeploymentBatch) -> Result<()> {
    state.read(|c| {
        authorize(c, batch, now_ms())?;
        check_compatibility(c, batch).map(|_| ())
    })
}

/// (1.2.12) What `:redeploy` of `batch` must pass before the API node asks a registry.
pub(crate) fn preflight_redeploy(state: &StateReader, batch: &DeploymentBatch) -> Result<()> {
    state.read(|c| {
        authorize(c, batch, now_ms())?;
        super::steps::require(c, "a redeploy")
    })
}

/// (1.2.12) The revision that `:rollback` of `app` goes back to: `to`, or the version before. A
/// deploy key may go back to what it may deploy. That was checked against the app's version at
/// this moment, which is then the `expected` one of the commit.
pub(crate) fn rollback_target(
    state: &StateReader,
    app: &str,
    to: Option<u64>,
    actor: &TokenId,
    expected: Option<u64>,
) -> Result<(u64, Option<u64>)> {
    state.read(|c| {
        let scope = deploy_scope(c, actor, false, now_ms())?;
        let decl = deploy::load_decl(c, app)?
            .ok_or_else(|| Error::not_found(format!("app {app:?} not found")))?;
        deploy::check_version(c, "app", app, expected)?;
        let revision = match to {
            Some(revision) => revision,
            None => super::steps::version_before(c, app)?.ok_or_else(|| {
                Error::conflict(format!(
                    "app {app:?} has no earlier version to go back to: every other one failed, \
                     was rolled back or is too old to be kept"
                ))
            })?,
        };
        let Some(labels) = scope else {
            return Ok((revision, expected));
        };
        let old = deploy::revision_row(c, "app", app, revision)?.ok_or_else(|| {
            Error::not_found(format!("revision {revision} of app {app:?} not found"))
        })?;
        crate::contract::declarations::authorize_deploy(c, &labels, "app", app, &old.spec)?;
        Ok((revision, Some(decl.revision)))
    })
}

/// EDGE-024: the `local` persistent volumes the apps of `batch` grow, with the machines that
/// store their slots, for the API node to measure before it proposes the batch. No state is
/// read when no app of the batch declares a `local` volume.
pub(crate) fn local_growths(
    state: &StateReader,
    batch: &DeploymentBatch,
) -> Result<Vec<LocalGrowth>> {
    let apps: Vec<&AppDecl> = batch
        .resources
        .iter()
        .filter(|(k, d)| *k == DeclKind::App && !deploy::local_volumes(&d.declared).is_empty())
        .map(|(_, d)| d)
        .collect();
    if apps.is_empty() {
        return Ok(Vec::new());
    }
    state.read(|c| deploy::local_growths(c, &apps))
}

/// Include the last historical revision for absent resources. A create/delete pair
/// between preview and commit must not turn a reviewed absence back into a match.
fn version(c: &Db, kind: DeclKind, id: &str) -> Result<Value> {
    let last: Option<i64> = c.query_row(
        "SELECT max(revision) FROM declaration_revision WHERE kind=?1 AND resource_id=?2",
        params![kind.as_str(), id],
        |r| r.get(0),
    )?;
    if kind == DeclKind::App {
        let version = c
            .query_row(
                "SELECT revision, incarnation FROM app_decl WHERE app=?1",
                [id],
                |r| Ok((r.get::<_, i64>(0)?, r.get::<_, i64>(1)?)),
            )
            .optional()?;
        Ok(json!([version, last]))
    } else {
        let version: Option<i64> = c
            .query_row(
                "SELECT revision FROM decl WHERE kind=?1 AND id=?2",
                params![kind.as_str(), id],
                |r| r.get(0),
            )
            .optional()?;
        Ok(json!([version, last]))
    }
}

fn grants(spec: &Value) -> impl Iterator<Item = &str> {
    spec["connects_to"]
        .as_array()
        .into_iter()
        .flatten()
        .filter_map(Value::as_str)
}

/// The connection that `grant`, an entry of `connects_to`, gives `source`: the name of its row,
/// the target and the protocol.
fn grant_row<'a>(source: &str, grant: &'a str) -> (String, &'a str, Protocol) {
    let (target, protocol, scheme) = match grant.strip_suffix("/udp") {
        Some(target) => (target, Protocol::Udp, "udp"),
        None => (grant, Protocol::Tcp, "tcp"),
    };
    (
        format!("grant:{source}:{target}:{scheme}"),
        target,
        protocol,
    )
}

/// The names of the connection rows of an app with the declaration `spec`.
pub(super) fn grant_names(app: &str, spec: &Value) -> Vec<String> {
    grants(spec).map(|g| grant_row(app, g).0).collect()
}

/// The app that the connection row `name` leads to.
pub(super) fn grant_target(name: &str) -> Option<&str> {
    name.rsplit(':').nth(1)
}

/// The retained rows of the volume `name`, which `app` declares no more and no version of it uses.
pub(super) fn retained(c: &Db, app: &str, name: &str) -> Result<Vec<wire::VolumeStatus>> {
    if deploy::load_decl(c, app)?.is_some_and(|s| {
        s.declared["volumes"]
            .as_object()
            .is_some_and(|v| v.values().any(|d| d["name"] == name))
    }) || held::is_held(c, app, Kind::Volume, name)?
    {
        return Ok(Vec::new());
    }
    let mut rows = volumes::status(c, app, name)?.unwrap_or_default();
    rows.sort_by(|a, b| a.volume_id.cmp(&b.volume_id));
    Ok(rows)
}

/// Materialization rebinds retained rows by (app, volume, slot). Before it does so,
/// require the exact unclaimed set and reject any volume still in use or in transition.
fn adoption_changes(c: &Db, batch: &DeploymentBatch) -> Result<Vec<wire::Change>> {
    let mut ids = BTreeSet::new();
    let mut changes = Vec::new();
    for (kind, d) in &batch.resources {
        if *kind != DeclKind::App {
            continue;
        }
        for volume in d.declared["volumes"]
            .as_object()
            .into_iter()
            .flat_map(|m| m.values())
        {
            let volume: wire::VolumeDecl = wire::from_value(volume)?;
            let rows = retained(c, &d.id, &volume.name)?;
            if rows.is_empty() {
                continue;
            }
            let matches = volumes::entry(c, &d.id, &volume.name)?
                .is_some_and(|e| e.volume.kind == volume.kind && e.volume.size == volume.size);
            let scale = &d.declared["scale"];
            let max_slots = if scale.is_object() {
                scale["max"].as_u64().unwrap_or(u64::from(u32::MAX))
            } else {
                scale.as_u64().unwrap_or(1)
            };
            let requires = d
                .declared
                .pointer("/pod_spec/requires")
                .and_then(Value::as_object);
            for row in rows {
                if let Some(machine) = &row.machine_id {
                    let id = machine
                        .parse()
                        .map_err(|_| Error::conflict("invalid retained host"))?;
                    let home = db::get_machine(c, id)?
                        .ok_or_else(|| Error::conflict("retained host was removed"))?;
                    if requires.is_some_and(|labels| {
                        labels.iter().any(|(k, v)| {
                            v.as_str().is_none_or(|value| {
                                !crate::scheduler::label_matches(&home, k, value)
                            })
                        })
                    }) {
                        return Err(Error::conflict("retained host does not satisfy placement"));
                    }
                }
                if let Some(zone) = &row.zone
                    && let Some(required) = requires.and_then(|m| m.get("zone"))
                    && required != zone
                {
                    return Err(Error::conflict("retained disk has a different zone"));
                }
                if !matches
                    || row.state != wire::VolumeState::Retained
                    || row.slot.is_some_and(|s| u64::from(s) >= max_slots)
                    || !ids.insert(row.volume_id.clone())
                    || !db::allocs_with_prefix(c, &format!("{}/main/", d.id))?.is_empty()
                    || volumes::load(c, &row.volume_id)?.is_some_and(|v| {
                        !v.removed
                            || !v.retained
                            || v.pending_op.is_some()
                            || (v.persistent() && v.machine.is_some())
                    })
                {
                    return Err(Error::conflict(format!(
                        "volume {} cannot be adopted",
                        row.volume_id
                    )));
                }
                changes.push(wire::Change {
                    kind: "volume".into(),
                    resource_id: row.volume_id,
                    action: wire::ChangeAction::Update,
                    requires_rollout: false,
                    diff: BTreeMap::from([(
                        "adopt".into(),
                        wire::DiffEntry {
                            before: Value::Null,
                            after: json!({"app": d.id, "volume": volume.name, "slot": row.slot}),
                        },
                    )]),
                });
            }
        }
    }
    if !ids.iter().eq(&batch.adopt) {
        return Err(Error::conflict(format!(
            "adopt must name the exact retained volume IDs {ids:?}"
        )));
    }
    Ok(changes)
}

/// Read only dependency versions, ownership and absence. Never bind a preview to the
/// global revision, placement decisions, autoscaled counts or the wall clock. Keyed by
/// what each input is (`app/web`, `secret/x`), so that a mismatch can be named.
fn dependencies(c: &Db, batch: &DeploymentBatch) -> Result<BTreeMap<String, Value>> {
    let mut inputs = BTreeMap::new();
    inputs.insert(
        "responders".to_owned(),
        super::responders::dependencies(c, batch.resources.iter().map(|(_, d)| &d.declared))?,
    );
    for (kind, d) in &batch.resources {
        inputs.insert(name(*kind, &d.id), version(c, *kind, &d.id)?);
        for secret in validate::secret_names(&d.declared) {
            let version: Option<(i64, i64)> = c
                .query_row(
                    "SELECT version, updated_at FROM secret WHERE name=?1",
                    [&secret],
                    |r| Ok((r.get(0)?, r.get(1)?)),
                )
                .optional()?;
            inputs.insert(format!("secret/{secret}"), json!(version));
        }
        for grant in grants(&d.declared) {
            let target = grant.strip_suffix("/udp").unwrap_or(grant);
            inputs.insert(
                name(DeclKind::App, target),
                version(c, DeclKind::App, target)?,
            );
        }
        for route in d.declared["routes"].as_array().into_iter().flatten() {
            let (domain, path) = (
                route["domain"].as_str().unwrap_or_default(),
                route["path"].as_str().unwrap_or_default(),
            );
            // `+app`: sorted by plain `app`, SQLite would walk every route in the order of the
            // primary key instead of taking `route_by_address`.
            let owner = c
                .prepare_cached(
                    "SELECT app, version FROM resource WHERE kind = 'route'
                     AND json_extract(spec, '$.domain') = ?1 AND json_extract(spec, '$.path') = ?2
                     ORDER BY +app LIMIT 1",
                )?
                .query_row(params![domain, path], |r| {
                    Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?))
                })
                .optional()?;
            inputs.insert(format!("route/{domain}{path}"), json!(owner));
        }
        for volume in d.declared["volumes"]
            .as_object()
            .into_iter()
            .flat_map(|m| m.values())
        {
            let name = volume["name"].as_str().unwrap_or_default();
            let retained = retained(c, &d.id, name)?;
            inputs.insert(format!("retained/{}/{name}", d.id), json!(retained));
        }
    }
    Ok(inputs)
}

/// A reviewed input changed between preview and commit. Name it, with the position of
/// the resource in the request when it is one of the batch.
fn stale(batch: &DeploymentBatch, key: &str) -> Error {
    let message = format!("{key} changed after the preview; make the preview again");
    let at = batch
        .resources
        .iter()
        .position(|(kind, d)| name(*kind, &d.id) == key)
        .and_then(|j| batch.positions.get(j));
    match at {
        Some(i) => {
            let path = format!("resources[{i}]");
            Error::conflict(format!("{path}: {message}")).with_path(path)
        }
        None => Error::conflict(message),
    }
}

/// Use the same state transitions and diff generation as apply. The private transaction
/// is always rolled back, including on early return. Never propose a preview to Raft.
pub(crate) fn preview(
    state: &StateReader,
    batch: &DeploymentBatch,
) -> Result<(Vec<wire::Change>, Vec<StoredPins>, BTreeMap<String, Value>)> {
    let mut conn = super::lock(&state.conn)?;
    let tx = conn.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
    let ctx = Ctx {
        c: &tx,
        idx: super::read_applied(&tx)?.saturating_add(1),
        term: 0,
        membership_idx: None,
        at: now_ms(),
        batch: None,
        allocations: Default::default(),
    };
    let fingerprint = dependencies(&tx, batch)?;
    let outcome = run(&ctx, batch, false)?;
    let mut pins = Vec::new();
    for (kind, d) in &batch.resources {
        pins.push(
            match kind {
                DeclKind::App => deploy::load_decl(&tx, &d.id)?.map(|s| s.resolved_images),
                DeclKind::Cron => decl_cron::load(&tx, &d.id)?.map(|s| s.pins),
                _ => None,
            }
            .unwrap_or_default(),
        );
    }
    drop(ctx);
    tx.rollback()?;
    Ok((outcome.changes, pins, fingerprint))
}

pub(super) fn apply(ctx: &Ctx<'_>, batch: &DeploymentBatch) -> Response {
    let deployment = run(ctx, batch, false)?;
    Ok(Outcome::Deployment {
        deployment: serde_json::to_value(deployment)?,
    })
}

/// `Redeploy` (1.2.12): the declaration of one app as it is, with the images it names now.
pub(super) fn redeploy(ctx: &Ctx<'_>, batch: &DeploymentBatch, revision: u64) -> Response {
    super::steps::commit_format(ctx.c, "a redeploy")?;
    let [(DeclKind::App, app)] = batch.resources.as_slice() else {
        return Err(Error::invalid("a redeploy is about one app"));
    };
    deploy::check_version(ctx.c, "app", &app.id, Some(revision))?;
    let deployment = run(ctx, batch, true)?;
    Ok(Outcome::Deployment {
        deployment: serde_json::to_value(wire::Deployment {
            kind: wire::DeploymentKind::App,
            resource_id: app.id.clone(),
            app_id: Some(app.id.clone()),
            ..deployment
        })?,
    })
}

fn run(outer: &Ctx<'_>, batch: &DeploymentBatch, redeploy: bool) -> Result<wire::Deployment> {
    let c = outer.c;
    authorize(c, batch, outer.at)?;
    if check_compatibility(c, batch)? && db::meta_get(c, SCALING_FORMAT)? == 0 {
        db::meta_set(c, SCALING_FORMAT, 1)?;
    }
    if has_steps(batch) {
        super::steps::commit_format(c, "a deploy with `rollout`")?;
    }
    if has_no_maximum(batch) && db::meta_get(c, NO_MAXIMUM_FORMAT)? == 0 {
        db::meta_set(c, NO_MAXIMUM_FORMAT, 1)?;
    }
    super::zones::check_batch(c, batch)?;
    if let Some(expected) = &batch.expected {
        let now = dependencies(c, batch)?;
        if let Some(key) = expected
            .keys()
            .chain(now.keys())
            .find(|k| expected.get(*k) != now.get(*k))
        {
            return Err(stale(batch, key));
        }
    }
    let mut changes = adoption_changes(c, batch)?;
    let base = deploy::cluster_revision(c)?;
    let ctx = Ctx {
        c,
        idx: outer.idx,
        term: outer.term,
        membership_idx: outer.membership_idx,
        at: outer.at,
        batch: Some(Writes {
            base,
            targets: RefCell::default(),
            measured: batch.measured.clone(),
            tokens: batch.tokens.clone(),
            redeploy,
        }),
        allocations: Default::default(),
    };
    let mut created = true;
    let mut merge = |outcome| -> Result<()> {
        let Outcome::Deployment { deployment } = outcome else {
            return Err(Error::internal("missing deployment outcome"));
        };
        let part: wire::Deployment = serde_json::from_value(deployment)?;
        created &= part.action == wire::DeploymentAction::Created;
        changes.extend(part.changes);
        Ok(())
    };
    let apps: Vec<_> = batch
        .resources
        .iter()
        .filter(|(k, _)| *k == DeclKind::App)
        .map(|(_, d)| d)
        .collect();
    if !apps.is_empty() {
        merge(deploy::deploy_apps(&ctx, &apps).map_err(|mut e| {
            if let Some((i, field)) = e
                .path
                .as_deref()
                .and_then(|p| p.strip_prefix("apps["))
                .and_then(|p| p.split_once("]."))
                .and_then(|(i, f)| Some((i.parse::<usize>().ok()?, f.to_owned())))
                && let Some(&pos) = batch.positions.get(i)
            {
                if let Some(path) = &e.path {
                    e.message = e.message.replacen(path, &field, 1);
                }
                e.path = Some(field);
                return at(pos, e);
            }
            e
        })?)?;
    }
    for ((kind, d), &pos) in batch.resources.iter().zip(&batch.positions) {
        if *kind != DeclKind::App {
            merge(decl::deploy_decl(&ctx, *kind, d).map_err(|e| at(pos, e))?)?;
        }
        if matches!(kind, DeclKind::App | DeclKind::Cron) {
            replace_grants(c, public(*kind), &d.id, &d.declared).map_err(|e| at(pos, e))?;
        }
    }
    for d in &apps {
        held::release(&ctx, &d.id)?;
    }
    super::responders::validate(c)?;
    super::decl_machine_scale::check_provisioner(c, batch)?;
    for d in &apps {
        validate_incoming(c, &d.id, &d.declared)?;
    }
    public_changes(&mut changes);
    let revision = deploy::cluster_revision(c)?;
    let resource_id = batch
        .resources
        .iter()
        .map(|(k, d)| name(*k, &d.id))
        .collect::<Vec<_>>()
        .join(",");
    let targets = ctx
        .batch
        .ok_or_else(|| Error::internal("missing deployment batch"))?
        .targets
        .into_inner();
    let id = if redeploy {
        let app = targets.first().map_or("", |t| t.app.as_str());
        deploy::record_deployment(outer, "app", app, revision, &targets)?
    } else {
        deploy::record_deployment(outer, "batch", &resource_id, revision, &targets)?
    };
    Ok(wire::Deployment {
        id,
        kind: wire::DeploymentKind::Batch,
        resource_id,
        app_id: None,
        revision,
        changes,
        action: if revision == base {
            wire::DeploymentAction::Unchanged
        } else if created {
            wire::DeploymentAction::Created
        } else {
            wire::DeploymentAction::Updated
        },
    })
}

pub(super) fn validate_incoming(c: &Db, id: &str, declared: &Value) -> Result<()> {
    super::wake::check_incoming(c, id, declared)?;
    if declared
        .pointer("/pod_spec/port")
        .and_then(Value::as_u64)
        .unwrap_or_default()
        == 0
    {
        held::give_way(c, id, false)?;
        if c.query_row(
            "SELECT EXISTS(SELECT 1 FROM resource WHERE kind='connection'
                AND json_extract(spec,'$.target')=?1)",
            [id],
            |r| r.get::<_, bool>(0),
        )? {
            return Err(Error::conflict(match held::keeps(c, id, false)? {
                Some(app) => {
                    format!("cannot remove the primary port of app {id:?}: it is used by {app}")
                }
                None => "cannot remove the primary port of a referenced app".into(),
            }));
        }
    }
    Ok(())
}

pub(super) fn public_changes(changes: &mut [wire::Change]) {
    for change in changes {
        if change.kind == "cron" {
            change.kind = "job".into();
        }
        change.diff = std::mem::take(&mut change.diff)
            .into_iter()
            .map(|(path, mut diff)| {
                redact(&path, &mut diff.before);
                redact(&path, &mut diff.after);
                if path == "pod_spec.image" {
                    crate::contract::declarations::public_image(&mut diff.before);
                    crate::contract::declarations::public_image(&mut diff.after);
                }
                (crate::contract::declarations::field_path(&path), diff)
            })
            .collect();
    }
}

fn redact(path: &str, value: &mut Value) {
    if value.is_null() {
        return;
    }
    if path
        .split('.')
        .any(|p| p == "files" || p.starts_with("files["))
    {
        *value = Value::String("[redacted]".into());
    } else if let Some(fields) = value.as_object_mut() {
        for (k, v) in fields {
            redact(k, v);
        }
    } else if let Some(items) = value.as_array_mut() {
        for v in items {
            redact("", v);
        }
    }
}

/// Derived rows are owned by the source. They do not have a second independent lifecycle. The caller
/// ends with [`held::release`] for an app: an older version of it may still use one of them.
pub(crate) fn replace_grants(c: &Db, kind: &str, id: &str, spec: &Value) -> Result<()> {
    let source = if kind == "job" {
        format!("_job-{id}")
    } else {
        id.to_owned()
    };
    let prefix = format!("grant:{source}:");
    let mut wanted = BTreeSet::new();
    for grant in grants(spec) {
        let (name, target, protocol) = grant_row(&source, grant);
        if target == source
            || target.contains('/')
            || !wanted.insert(name.clone())
            || spec["infrastructure"].as_bool() == Some(true)
        {
            return Err(Error::invalid_at(
                "connects_to",
                "invalid, duplicate or self grant",
            ));
        }
        let target_decl = deploy::load_decl(c, target)?;
        let Some(target_decl) = target_decl.filter(|s| {
            s.declared
                .pointer("/pod_spec/port")
                .and_then(Value::as_u64)
                .is_some_and(|p| p > 0)
        }) else {
            return Err(Error::invalid_at(
                "connects_to",
                format!("target {target:?} needs an app with a primary port"),
            ));
        };
        super::wake::check_grant_target(c, target, &target_decl.declared, protocol)?;
        let row = crate::types::Connection {
            name: Some(name.clone()),
            source: source.clone(),
            target: target.into(),
            protocol,
            ..Default::default()
        };
        let spec = serde_json::to_value(row)?;
        let generation = db::get_resource(c, Kind::Connection, "", &name)?
            .map_or(1, |r| r.generation + u64::from(r.spec != spec));
        db::write_resource(c, Kind::Connection, "", &name, &spec, generation)?;
    }
    let mut statement = c.prepare_cached(
        "SELECT name FROM resource WHERE kind='connection' AND app='' AND name>=?1 AND name<?2 ORDER BY name"
    )?;
    let existing = statement
        .query_map(params![prefix, format!("grant:{source};")], |r| {
            r.get::<_, String>(0)
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let app = kind == "app" && !spec.is_null();
    for name in existing {
        if wanted.contains(&name) {
            held::declared(c, id, Kind::Connection, &name)?;
        } else if !app || !held::hold(c, id, Kind::Connection, &name)? {
            db::delete_resource_row(c, Kind::Connection, "", &name)?;
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A number out of range in a well-formed deploy body is refused at the field of its item;
    /// a body that is not JSON keeps an answer without a path.
    #[test]
    fn a_number_out_of_range_names_its_item_field() {
        let body = br#"{"resources":[{"kind":"app","spec":{"id":"a"}},
            {"kind":"app","spec":{"id":"b","image":"x","reserved_cpu":1e999}}]}"#;
        let e = wire::parse::<Value>(body).map_err(in_body).unwrap_err();
        assert_eq!(e.path.as_deref(), Some("resources[1].reserved_cpu"));
        assert_eq!(e.message, "resources[1].reserved_cpu: number out of range");
        let e = wire::parse::<Value>(&body[..body.len() - 3]).unwrap_err();
        assert_eq!(e.path, None);
        assert!(e.message.starts_with("invalid JSON: "), "{}", e.message);
    }
}
