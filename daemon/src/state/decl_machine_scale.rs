//! The cluster's bounds on its workers as a declaration (`MachineScale`): one `decl` row (kind
//! and id `machine_scale`, bounds and optional zones) with its history in `declaration_revision`, and the
//! `machine_scale` row the leader's shortage and idle passes read (`state::shortage`).
//! Deploying the same bounds again is `unchanged`.
//!
//! A responder for `capacity.needed` (a `provision` responder, `state::responders`) needs the
//! bounds: a deployment that leaves one without a `MachineScale` is `invalid`, and removing the
//! `MachineScale` while one exists is a `conflict`.

use super::apply::Ctx;
use super::decl::{change, decl_row, delete_decl_row, write_decl_row};
use super::deploy::{append_revision, bump_cluster_revision, cluster_revision, record_deployment};
use super::shortage::MachineBounds;
use super::{StateReader, db};
use crate::contract::{normalize, wire};
use crate::error::{Error, Result};
use crate::types::*;
use rusqlite::{Connection, OptionalExtension, params};
use serde_json::{Value, json};

const KIND: &str = "machine_scale";
/// The only id of the declaration.
pub const ID: &str = "machine_scale";

/// The deployed bounds, `None` without a `MachineScale`.
pub(crate) fn bounds(c: &Connection) -> Result<Option<MachineBounds>> {
    Ok(
        c.prepare_cached("SELECT min, max FROM machine_scale WHERE id = 1")?
            .query_row([], |r| {
                Ok(MachineBounds {
                    min: db::u(r.get(0)?),
                    max: db::u(r.get(1)?),
                })
            })
            .optional()?,
    )
}

/// `Batch deployment` of kind `machine_scale`: compare-and-commit inside apply.
pub(super) fn deploy(ctx: &Ctx<'_>, id: &str, declared: &Value) -> Response {
    if id != ID {
        return Err(Error::invalid(
            "the machine scale's id is \"machine_scale\"",
        ));
    }
    let current = cluster_revision(ctx.c)?;
    let stored = decl_row(ctx.c, KIND, ID)?;
    let mut spec: wire::MachineScale = wire::from_value(declared)?;
    let previous = super::zones::configured(ctx.c)?;
    // Omission means "change the bounds only", including writes by a 1.2.8 client.
    if spec.zones.is_empty() {
        spec.zones.clone_from(&previous);
    }
    if !spec.zones.is_empty() || super::zones::automatic_capacity(ctx)? {
        let counts = super::shortage::committed_counts(ctx.c, ctx.at)?;
        if counts.workers.saturating_add(counts.joining) > spec.max {
            return Err(Error::conflict(
                "max is below the number of existing and invited workers",
            ));
        }
    }
    let n = normalize::machine_scale(&spec)?;
    if stored.as_ref().is_some_and(|s| s.hash == n.hash) {
        return deployment(ctx, current, wire::DeploymentAction::Unchanged, Vec::new());
    }
    let revision = bump_cluster_revision(ctx)?;
    write_decl_row(ctx.c, KIND, ID, &n.declared, &n.hash, revision)?;
    if spec.zones != previous {
        for m in db::all_machines(ctx.c)? {
            super::zones::require_probe(ctx, &m)?;
        }
    }
    append_revision(ctx, KIND, ID, revision, &n.declared, &StoredPins::new())?;
    ctx.c.execute(
        "INSERT INTO machine_scale (id, min, max) VALUES (1, ?1, ?2)
         ON CONFLICT(id) DO UPDATE SET min = excluded.min, max = excluded.max",
        params![db::i(spec.min), db::i(spec.max)],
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

/// `RemoveDecl` of kind `machine_scale`: idempotent (`removed: false` when none is deployed),
/// refused while a responder for `capacity.needed` exists.
pub(super) fn remove(ctx: &Ctx<'_>, id: &str) -> Response {
    if id != ID {
        return Err(Error::invalid(
            "the machine scale's id is \"machine_scale\"",
        ));
    }
    let current = cluster_revision(ctx.c)?;
    if decl_row(ctx.c, KIND, ID)?.is_none() {
        return Ok(Outcome::Removed {
            revision: current,
            removed: false,
        });
    }
    if let Some(owner) = super::responders::provisioner(ctx.c)? {
        return Err(Error::conflict(format!(
            "{owner} handles capacity.needed, which requires a machine_scale declaration: \
             remove {owner} first"
        )));
    }
    delete_decl_row(ctx.c, KIND, ID)?;
    super::zones::clear_probes(ctx.c)?;
    ctx.c
        .execute("DELETE FROM machine_scale WHERE id = 1", [])?;
    let revision = bump_cluster_revision(ctx)?;
    Ok(Outcome::Removed {
        revision,
        removed: true,
    })
}

/// After every member of a deployment is staged: a responder for `capacity.needed` without a
/// `MachineScale` is `invalid`, at the responder's `on` (job) or `events` (webhook) when the
/// deployment holds it.
pub(super) fn check_provisioner(c: &Connection, batch: &DeploymentBatch) -> Result<()> {
    let Some(owner) = super::responders::provisioner(c)? else {
        return Ok(());
    };
    if bounds(c)?.is_some() {
        return Ok(());
    }
    let message = format!(
        "{owner} handles capacity.needed, which requires a machine_scale declaration \
         (MachineScale(min=..., max=...)) in this deployment or already deployed"
    );
    let (kind, field) = match owner.split_once('/') {
        Some(("job", id)) => ((DeclKind::Cron, id), "on"),
        Some((_, id)) => ((DeclKind::Webhook, id), "events"),
        None => return Err(Error::invalid(message)),
    };
    let position = batch
        .resources
        .iter()
        .zip(&batch.positions)
        .find(|((k, d), _)| *k == kind.0 && d.id == kind.1)
        .map(|(_, &pos)| pos);
    Err(match position {
        Some(pos) => super::batch::at(pos, Error::invalid_at(field, message)),
        None => Error::invalid(message),
    })
}

fn deployment(
    ctx: &Ctx<'_>,
    revision: u64,
    action: wire::DeploymentAction,
    changes: Vec<wire::Change>,
) -> Response {
    // No targets: `GET /v3/deployments/{id}` answers `ready` once committed.
    let id = record_deployment(ctx, KIND, ID, revision, &[])?;
    Ok(Outcome::Deployment {
        deployment: serde_json::to_value(wire::Deployment {
            id,
            kind: wire::DeploymentKind::MachineScale,
            resource_id: ID.to_string(),
            app_id: None,
            revision,
            action,
            changes,
        })
        .map_err(Error::internal)?,
    })
}

impl StateReader {
    /// The deployed bounds, `None` without a `MachineScale`.
    pub fn machine_bounds(&self) -> Result<Option<MachineBounds>> {
        self.read(bounds)
    }

    /// `GET /v3/machine-scale`: `min`, `max`, `workers` and `joining` at `now`, why no machine
    /// was added (`problem`, 1.2.6), and the declaration's `version`; `None` without a `MachineScale`.
    pub fn machine_scale_status(&self, now: Millis, voters: &[MachineId]) -> Result<Option<Value>> {
        self.copied_with(|copy, c| {
            let version: Option<i64> = c
                .query_row(
                    "SELECT revision FROM decl WHERE kind = ?1 AND id = ?2",
                    params![KIND, ID],
                    |r| r.get(0),
                )
                .optional()?;
            let (Some(version), Some(b)) = (version, bounds(c)?) else {
                return Ok(None);
            };
            let counts = super::shortage::committed_counts(c, now)?;
            let mut status = json!({
                "min": b.min,
                "max": b.max,
                "workers": counts.workers,
                "joining": counts.joining,
                "problem": super::shortage::problem(c)?,
                "version": db::u(version),
            });
            super::zones::status(voters, &copy.snap, &mut status, counts)?;
            Ok(Some(status))
        })
    }
}
