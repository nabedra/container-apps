//! Owner: P10. The cluster's price sheet as a declaration (v2.md §7.5, §10, §11.12; plan
//! `usage.md`): one `decl` row (kind `prices`, id `prices`, the normalized §7.5 JSON) with its
//! history in `revision_v2`, and the `price_sheet` row costs are computed from. Deploying the
//! same sheet again is `unchanged`; every deploy appends a `deployment` row.

use super::apply::Ctx;
use super::decl_connection::{change, decl_row, delete_decl_row, write_decl_row};
use super::deploy::{
    append_revision, bump_cluster_revision, check_expected_revision, record_deployment,
};
use crate::error::{Error, Result};
use crate::types::*;
use crate::v2::{normalize, wire};
use rusqlite::params;
use serde_json::Value;

const KIND: &str = "prices";
/// The only id of the price sheet (v2.md §10.1 `resource_id: "prices"`).
pub const ID: &str = "prices";

/// `DeployDecl` of kind `prices`: compare-and-commit inside apply.
pub(super) fn deploy(ctx: &Ctx<'_>, declared: &Value, expected_revision: Option<u64>) -> Response {
    let current = check_expected_revision(ctx.c, expected_revision)?;
    let spec: wire::PriceSheet = wire::from_value(declared)?;
    let n = normalize::prices(&spec)?;
    let stored = decl_row(ctx.c, KIND, ID)?;
    if stored.as_ref().is_some_and(|s| s.hash == n.hash) {
        return deployment(ctx, current, wire::DeploymentAction::Unchanged, Vec::new());
    }
    let revision = bump_cluster_revision(ctx.c)?;
    write_decl_row(ctx.c, KIND, ID, &n.declared, &n.hash, revision)?;
    append_revision(ctx, KIND, ID, revision, &n.declared, &StoredPins::new())?;
    write_sheet(ctx.c, &n.declared)?;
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

/// `RemoveDecl` of kind `prices`: idempotent (`removed: false` when no sheet is deployed).
pub(super) fn remove(ctx: &Ctx<'_>, expected_revision: Option<u64>) -> Response {
    let current = check_expected_revision(ctx.c, expected_revision)?;
    if decl_row(ctx.c, KIND, ID)?.is_none() {
        return Ok(Outcome::Removed {
            revision: current,
            removed: false,
        });
    }
    delete_decl_row(ctx.c, KIND, ID)?;
    ctx.c.execute("DELETE FROM price_sheet WHERE id = 1", [])?;
    let revision = bump_cluster_revision(ctx.c)?;
    Ok(Outcome::Removed {
        revision,
        removed: true,
    })
}

fn write_sheet(c: &rusqlite::Connection, declared: &Value) -> Result<()> {
    c.execute(
        "INSERT INTO price_sheet (id, spec) VALUES (1, ?1)
         ON CONFLICT(id) DO UPDATE SET spec = excluded.spec",
        params![serde_json::to_string(declared)?],
    )?;
    Ok(())
}

fn deployment(
    ctx: &Ctx<'_>,
    revision: u64,
    action: wire::DeploymentAction,
    changes: Vec<wire::Change>,
) -> Response {
    // No targets: `GET /v2/deployments/{id}` answers `ready` once committed (§10.2).
    let id = record_deployment(ctx, KIND, ID, revision, &[])?;
    Ok(Outcome::Deployment {
        deployment: serde_json::to_value(wire::Deployment {
            id,
            kind: wire::DeploymentKind::Prices,
            resource_id: ID.to_string(),
            app_id: None,
            revision,
            action,
            changes,
        })
        .map_err(Error::internal)?,
    })
}
