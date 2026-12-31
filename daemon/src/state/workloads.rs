//! Workload generations, cleanup, scaling, secret rotation and suspension.

use super::ResourceRow;
use super::apply::Ctx;
use super::db;
use crate::error::{Error, Result};
use crate::types::*;
use rusqlite::{Connection, params};
use serde_json::Value;

pub(crate) type Key = (Kind, String, String);

/// Only changes to this part of the template require new containers.
pub(super) fn container_view(p: &Pod) -> Result<Value> {
    let mut p = p.clone();
    p.replicas = 0;
    p.autoscaling = None;
    // A pull reads the credentials when it happens: a change starts no new generation.
    p.image_credentials = None;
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
            crate::contract::wire::EnvValue::Secret(binding) => Some(&binding.secret),
            crate::contract::wire::EnvValue::Plain(_) => None,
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
    db::gc_generation_rows(c, &app.name, pod)
}

pub(super) fn load_app(c: &Connection, app: &str) -> Result<Option<App>> {
    Ok(db::get_typed::<App>(c, Kind::App, "", app)?.map(|(a, _)| a))
}

/// A new generation of one pod (restart, secret rotation, app env change).
pub(super) fn bump_pod(ctx: &Ctx<'_>, app: &App, row: &ResourceRow) -> Result<u64> {
    let generation = row.generation + 1;
    if let Some(decl) = super::deploy::load_decl(ctx.c, &app.name)? {
        super::steps::keep_template(ctx, app, row, &decl)?;
        let pod: Pod = db::typed(row)?;
        super::disk_slots::replaced(ctx, app, &pod, row.generation, &pod)?;
    }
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

/// Remove a materialized row and retire its allocations, receipts and pending work.
pub(super) fn delete_key(ctx: &Ctx<'_>, key: &Key) -> Result<()> {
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
            super::steps::forget(ctx.c, app, name)?;
            super::disk_slots::forget(ctx.c, app, name)?;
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
        }
        Kind::Webhook => {
            ctx.c
                .execute("DELETE FROM webhook_cursor WHERE webhook = ?1", [name])?;
            ctx.c
                .execute("DELETE FROM webhook_claim WHERE webhook = ?1", [name])?;
        }
        // EDGE-019: stop active attempts and prevent retries after deletion.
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
            // Stop any outstanding job attempts with their owning app.
            for alloc in db::allocs_with_prefix(ctx.c, &format!("{name}/"))? {
                super::alloc::stop_intent(ctx, &alloc)?;
            }
        }
        Kind::Route => {
            ctx.c.execute(
                "DELETE FROM route_ready_receipt WHERE app = ?1 AND route = ?2",
                params![app, name],
            )?;
        }
        Kind::Volume => {
            // G14: the data of a deleted volume no longer ties an instance to a machine.
            ctx.c.execute(
                "DELETE FROM volume_home WHERE scope = ?1 AND volume = ?2",
                params![app, name],
            )?;
        }
        _ => {}
    }
    Ok(())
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

/// CON014_AtMostOneSurge (WorkloadRollout `CommitScale`, decision 62): the commit that lowers
/// the count of `app/pod` to `replicas` also gives every copy of an ordinal it drops, old or
/// new generation, its stop intent, so no extra copy (a surge included) outlives the scale
/// until the next reconciler pass. Every path that writes a lower count calls it in the same
/// apply: `ScalePod` (autoscaler) and an app deploy, batch deploy or rollback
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
    super::trial::settle(ctx.c, app, pod)?;
    super::disk_slots::dropped(ctx.c, app, pod, replicas)?;
    super::lifecycle::slots_dropped(ctx.c, app, pod, replicas)
}

/// Rule "Imperative changes": the replica count is merged into the committed spec here, so
/// a concurrent apply is never partly undone (AppliedAtomically).
pub(crate) fn scale(
    ctx: &Ctx<'_>,
    app: &str,
    pod: &str,
    replicas: u32,
    observed_at: Option<LogIndex>,
) -> Response {
    check_pod_workload_fence(ctx, app, Some(pod), observed_at)?;
    let Some(row) = db::get_resource(ctx.c, Kind::Pod, app, pod)? else {
        return Err(Error::not_found(format!("pod {app}/{pod}")));
    };
    let mut p: Pod = db::typed(&row)?;
    let replicas = p
        .autoscaling
        .as_ref()
        .map_or(replicas, |policy| policy.clamp_replicas(replicas));
    check_replica_names(pod, replicas)?;
    if p.replicas == replicas {
        return Ok(Outcome::Done);
    }
    // An app does not go to sleep before the version before is gone: the autoscaler asked for this
    // before it knew of the rollout.
    if replicas == 0
        && (super::steps::load(ctx.c, app, pod)?.is_some()
            || super::disk_slots::updating(ctx.c, app, pod)?)
    {
        return Ok(Outcome::Ignored);
    }
    // Decision 61: slots the autoscaler adds do not degrade the app before their pod reports.
    if replicas > p.replicas {
        super::lifecycle::slots_added(ctx.c, app, pod, p.replicas, replicas, true)?;
        super::disk_slots::added(ctx, app, pod, p.replicas, replicas)?;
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
    if p.autoscaling.is_some() {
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
fn roll_out_secret(ctx: &Ctx<'_>, name: &str, token: Option<&PreviewToken>) -> Result<()> {
    for app in super::secrets::apps_to_roll_out(ctx.c, name)? {
        let Some(a) = load_app(ctx.c, &app)? else {
            continue;
        };
        if let Some(row) = db::get_resource(ctx.c, Kind::Pod, &app, super::deploy::MAIN_POD)? {
            let token = token.map(|t| super::steps::derived(t, &app));
            super::steps::restart(ctx, &a, &row, token.as_ref())?;
        }
    }
    Ok(())
}

/// An identical keyed digest leaves the version and the running pods unchanged.
pub(crate) fn put_secret(
    ctx: &Ctx<'_>,
    name: &str,
    ciphertext: &[u8],
    digest: &[u8],
    token: Option<&PreviewToken>,
) -> Response {
    use super::secrets as s;
    if name.is_empty() || name.len() > 253 {
        return Err(Error::invalid("bad secret name"));
    }
    if digest.len() != 32 || ciphertext.is_empty() {
        return Err(Error::invalid("bad secret"));
    }
    if let Some(current) = s::unchanged(ctx.c, name, digest)? {
        return Ok(Outcome::Secret {
            version: current.version,
            updated_at: current.updated_at,
            changed: false,
            old_value_in: super::steps::old_value_in(ctx.c, name, current.version)?,
        });
    }
    let version = s::write_version(ctx.c, name, ciphertext, digest, ctx.at)?;
    // Before the restarts: after a failure the version before stays at least until the new pods
    // have passed, with or without steps.
    let old_value_in = super::steps::old_value_in(ctx.c, name, version)?;
    roll_out_secret(ctx, name, token)?;
    Ok(Outcome::Secret {
        version,
        updated_at: ctx.at,
        changed: true,
        old_value_in,
    })
}

/// `DeleteSecret`. Refused (`conflict`, naming every user) while anything references the
/// secret ([`super::secrets::secret_users`]); `not_found` when absent.
pub(crate) fn delete_secret(ctx: &Ctx<'_>, name: &str) -> Response {
    let Some(secret) = db::get_secret(ctx.c, name)? else {
        return Err(Error::not_found(format!("secret {name:?} not found")));
    };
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
    Ok(Outcome::Done)
}

/// Stops `app`, or starts it without a `halt`.
pub(crate) fn set_stopped(
    ctx: &Ctx<'_>,
    app: &str,
    halt: Option<super::steps::Halt>,
    observed_at: Option<LogIndex>,
) -> Response {
    let stopped = halt.is_some();
    check_pod_workload_fence(ctx, app, None, observed_at)?;
    let Some(row) = db::get_resource(ctx.c, Kind::App, "", app)? else {
        return Err(Error::not_found(format!("app {app:?}")));
    };
    let mut spec: App = db::typed(&row)?;
    if spec.stopped != stopped {
        spec.stopped = stopped;
        db::write_resource(
            ctx.c,
            Kind::App,
            "",
            app,
            &serde_json::to_value(&spec)?,
            row.generation,
        )?;
        super::activation::suspension(ctx, app, stopped)?;
        if let Some(halt) = halt {
            super::steps::halted(ctx, app, super::deploy::MAIN_POD, halt)?;
            super::disk_slots::halted(ctx, app, super::deploy::MAIN_POD, halt)?;
        } else {
            super::disk_slots::started(ctx, app)?;
        }
    }
    Ok(Outcome::Done)
}
