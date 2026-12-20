//! (1.2.3) The cluster's `UsageWebhook` as a declaration: one `decl` row (kind and id
//! `usage_webhook`, `{"url", "secret": {"secret"}, "every", "split_by"}`) with its history in
//! `revision_v2`, and the `usage_webhook` row sealing and delivery read (`state::usage`).
//! Deploying the same declaration again is `unchanged`; an edit keeps where metering started
//! and the undelivered batches (a new URL or secret applies to the next attempt).
//!
//! Metering for delivery starts at the commit that creates it (`usage_webhook.since`).
//! Removing it discards the undelivered batches and everything not sealed yet.

use super::apply::Ctx;
use super::db;
use super::decl_connection::{change, decl_row, delete_decl_row, write_decl_row};
use super::deploy::{
    append_revision, bump_cluster_revision, check_expected_revision, record_deployment,
};
use crate::error::{Error, Result};
use crate::types::*;
use crate::v2::{normalize, wire};
use rusqlite::{Connection, OptionalExtension, params};
use serde_json::{Value, json};

const KIND: &str = "usage_webhook";
/// The only id of the declaration.
pub const ID: &str = "usage_webhook";

/// `DeployDecl` of kind `usage_webhook`: compare-and-commit inside apply.
pub(super) fn deploy(
    ctx: &Ctx<'_>,
    id: &str,
    declared: &Value,
    expected_revision: Option<u64>,
) -> Response {
    if id != ID {
        return Err(Error::invalid(
            "the usage webhook's id is \"usage_webhook\"",
        ));
    }
    let current = check_expected_revision(ctx.c, expected_revision)?;
    let spec: wire::UsageWebhook = wire::from_value(declared)?;
    let n = normalize::usage_webhook(&spec)?;
    if db::get_secret(ctx.c, &spec.secret.secret)?.is_none() {
        return Err(Error::invalid_at(
            "secret.secret",
            format!("secret {:?} does not exist", spec.secret.secret),
        ));
    }
    let stored = decl_row(ctx.c, KIND, ID)?;
    if stored.as_ref().is_some_and(|s| s.hash == n.hash) {
        return deployment(ctx, current, wire::DeploymentAction::Unchanged, Vec::new());
    }
    let revision = bump_cluster_revision(ctx)?;
    write_decl_row(ctx.c, KIND, ID, &n.declared, &n.hash, revision)?;
    append_revision(ctx, KIND, ID, revision, &n.declared, &StoredPins::new())?;
    let url = n
        .declared
        .get("url")
        .and_then(Value::as_str)
        .unwrap_or_default()
        .to_string();
    let existed: bool = ctx.c.query_row(
        "SELECT EXISTS (SELECT 1 FROM usage_webhook WHERE id = 1)",
        [],
        |r| r.get(0),
    )?;
    if !existed {
        super::usage::start_metering(ctx.c, ctx.at)?;
    }
    ctx.c.execute(
        "INSERT INTO usage_webhook (id, url, secret, every_ms, split_by, since)
         VALUES (1, ?1, ?2, ?3, ?4, ?5)
         ON CONFLICT(id) DO UPDATE SET url = excluded.url, secret = excluded.secret,
           every_ms = excluded.every_ms, split_by = excluded.split_by",
        params![
            url,
            spec.secret.secret,
            db::i(spec.every),
            spec.split_by,
            ctx.at
        ],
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

/// `RemoveDecl` of kind `usage_webhook`: idempotent (`removed: false` when none is deployed).
/// Undelivered batches are discarded.
pub(super) fn remove(ctx: &Ctx<'_>, id: &str, expected_revision: Option<u64>) -> Response {
    if id != ID {
        return Err(Error::invalid(
            "the usage webhook's id is \"usage_webhook\"",
        ));
    }
    let current = check_expected_revision(ctx.c, expected_revision)?;
    if decl_row(ctx.c, KIND, ID)?.is_none() {
        return Ok(Outcome::Removed {
            revision: current,
            removed: false,
        });
    }
    delete_decl_row(ctx.c, KIND, ID)?;
    super::usage::stop_metering(ctx.c)?;
    let revision = bump_cluster_revision(ctx)?;
    Ok(Outcome::Removed {
        revision,
        removed: true,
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
            kind: wire::DeploymentKind::UsageWebhook,
            resource_id: ID.to_string(),
            app_id: None,
            revision,
            action,
            changes,
        })
        .map_err(Error::internal)?,
    })
}

/// `GET /v3/usage-webhook`: the declaration, `undelivered`, `oldest_undelivered`,
/// `last_error` and `version`; `None` without a `UsageWebhook`.
pub(crate) fn status(c: &Connection) -> Result<Option<Value>> {
    let version: Option<i64> = c
        .query_row(
            "SELECT revision FROM decl WHERE kind = ?1 AND id = ?2",
            params![KIND, ID],
            |r| r.get(0),
        )
        .optional()?;
    let (Some(version), Some(w)) = (version, super::usage::webhook(c)?) else {
        return Ok(None);
    };
    let (undelivered, oldest) = super::usage::outbox_summary(c)?;
    Ok(Some(json!({
        "url": w.url,
        "secret": {"secret": w.secret},
        "every": w.every_ms,
        "split_by": w.split_by,
        "undelivered": undelivered,
        "oldest_undelivered": oldest,
        "last_error": w.last_error,
        "version": db::u(version),
    })))
}
