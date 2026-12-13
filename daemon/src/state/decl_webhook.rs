//! Owner: P5b. Cluster webhooks as declarations (v2.md §7.4, §14; plan `webhooks.md`).
//!
//! A webhook is stored once in `decl` (kind `webhook`, its normalized §7.4 JSON) and
//! materialized into the `(webhook, "", <name>)` resource row the fenced delivery protocol
//! (`state/webhook.rs`, `webhooks/cluster.rs`) already works from. The row's `version` is the
//! fencing revision: an edit (URL, events, secret) bumps it, so a grant of the old form can
//! no longer complete. A new webhook starts at the current end of the event log; an edited
//! one keeps its cursor and its delivery log.
//!
//! The signing secret is held by reference only (`secret.secret`); its value never enters
//! this file. `DeleteSecret` refuses while a webhook references it (`secrets::secret_users`
//! reads `decl`).

use super::apply::Ctx;
use super::decl_connection::{
    change, decl_row, delete_decl_row, deployment, upsert_row, write_decl_row,
};
use super::deploy::{append_revision, bump_cluster_revision, check_expected_revision};
use super::{blueprint, db};
use crate::error::{Error, Result};
use crate::types::*;
use crate::v2::{normalize, wire};
use rusqlite::params;
use serde_json::Value;

const KIND: &str = "webhook";

/// `DeployDecl` of kind `webhook`.
pub(super) fn deploy(
    ctx: &Ctx<'_>,
    id: &str,
    declared: &Value,
    expected_revision: Option<u64>,
) -> Response {
    let current = check_expected_revision(ctx.c, expected_revision)?;
    let spec: wire::Webhook = wire::from_value(declared)?;
    let n = normalize::webhook(&spec)?;
    if spec.name != id {
        return Err(Error::invalid(format!(
            "the webhook name is {:?}, not {id:?}",
            spec.name
        )));
    }
    if db::get_secret(ctx.c, &spec.secret.secret)?.is_none() {
        return Err(Error::invalid_at(
            "secret.secret",
            format!("secret {:?} does not exist", spec.secret.secret),
        ));
    }
    let stored = decl_row(ctx.c, KIND, id)?;
    if stored.as_ref().is_some_and(|s| s.hash == n.hash) {
        return deployment(
            ctx,
            wire::DeploymentKind::Webhook,
            id,
            current,
            wire::DeploymentAction::Unchanged,
            Vec::new(),
        );
    }
    let revision = bump_cluster_revision(ctx)?;
    write_decl_row(ctx.c, KIND, id, &n.declared, &n.hash, revision)?;
    append_revision(ctx, KIND, id, revision, &n.declared, &StoredPins::new())?;
    let row: wire::Webhook = wire::from_value(&n.declared)?;
    let internal = Webhook {
        name: row.name,
        url: row.url,
        events: row.events,
        secret: Some(SecretRef {
            secret: row.secret.secret,
        }),
        scope: WebhookScope::Cluster,
    };
    let created = upsert_row(ctx, Kind::Webhook, id, &serde_json::to_value(&internal)?)?;
    if created {
        // Starts at the current end of the event log (v2.md §14: events committed before the
        // webhook existed are not delivered); a stale log of an earlier webhook of this name
        // is dropped.
        let seq = db::meta_get(ctx.c, "event_seq")?;
        ctx.c.execute(
            "INSERT INTO webhook_cursor (webhook, seq) VALUES (?1, ?2)
             ON CONFLICT(webhook) DO UPDATE SET seq = excluded.seq",
            params![id, seq],
        )?;
        clear_log(ctx.c, id)?;
    }
    let changes = change(
        KIND,
        id,
        stored.as_ref().map(|s| &s.declared),
        Some(&n.declared),
    );
    let action = if stored.is_none() {
        wire::DeploymentAction::Created
    } else {
        wire::DeploymentAction::Updated
    };
    deployment(
        ctx,
        wire::DeploymentKind::Webhook,
        id,
        revision,
        action,
        changes,
    )
}

/// `RemoveDecl` of kind `webhook`: idempotent; drops the cursor, any grant and the delivery
/// log, so an attempt in flight can no longer complete.
pub(super) fn remove(ctx: &Ctx<'_>, id: &str, expected_revision: Option<u64>) -> Response {
    let current = check_expected_revision(ctx.c, expected_revision)?;
    if decl_row(ctx.c, KIND, id)?.is_none() {
        return Ok(Outcome::Removed {
            revision: current,
            removed: false,
        });
    }
    delete_decl_row(ctx.c, KIND, id)?;
    super::responders::validate(ctx.c)?;
    if db::get_resource(ctx.c, Kind::Webhook, "", id)?.is_some() {
        blueprint::delete_key_with(ctx, &(Kind::Webhook, String::new(), id.to_string()), false)?;
    }
    clear_log(ctx.c, id)?;
    let revision = bump_cluster_revision(ctx)?;
    Ok(Outcome::Removed {
        revision,
        removed: true,
    })
}

fn clear_log(c: &rusqlite::Connection, id: &str) -> Result<()> {
    c.execute("DELETE FROM webhook_delivery WHERE webhook = ?1", [id])?;
    c.execute("DELETE FROM webhook_dead_letter WHERE webhook = ?1", [id])?;
    Ok(())
}

/// Stored webhooks with a name after `after`, in name order, at most `limit`.
pub(super) fn list(
    c: &rusqlite::Connection,
    after: &str,
    limit: u32,
) -> Result<Vec<(String, Value)>> {
    let mut st = c.prepare_cached(
        "SELECT id, declared FROM decl WHERE kind = 'webhook' AND id > ?1 ORDER BY id LIMIT ?2",
    )?;
    let rows = st.query_map(params![after, i64::from(limit)], |r| {
        Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?))
    })?;
    let mut out = Vec::new();
    for row in rows {
        let (id, declared) = row?;
        let v = serde_json::from_str(&declared)
            .map_err(|e| Error::internal(format!("bad stored webhook declaration: {e}")))?;
        out.push((id, v));
    }
    Ok(out)
}
