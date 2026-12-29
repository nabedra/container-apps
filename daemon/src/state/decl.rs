//! Batch writes and conditional removals of declarations.
use super::{apply::Ctx, db};
use crate::contract::validate::{Pinned, decl_change};
use crate::contract::wire;
use crate::error::{Error, Result};
use crate::types::*;
use rusqlite::{OptionalExtension, params};
use serde_json::Value;
use std::collections::BTreeMap;

pub(super) fn deploy_decl(ctx: &Ctx<'_>, kind: DeclKind, d: &AppDecl) -> Response {
    match kind {
        DeclKind::App => Err(Error::internal("app in non-app deployment")),
        DeclKind::Cron => super::decl_cron::deploy(ctx, &d.id, &d.declared, &d.images),
        DeclKind::Webhook => super::decl_webhook::deploy(ctx, &d.id, &d.declared),
        DeclKind::MachineScale => super::decl_machine_scale::deploy(ctx, &d.id, &d.declared),
        DeclKind::UsageWebhook => super::decl_usage_webhook::deploy(ctx, &d.id, &d.declared),
        DeclKind::Updates => super::update::deploy(ctx, &d.id, &d.declared),
        DeclKind::Sandboxes => super::sandboxes::deploy(ctx, &d.id, &d.declared),
    }
}

/// `RemoveDecl`: routes to the kind's package.
pub(crate) fn remove_decl(
    ctx: &Ctx<'_>,
    kind: DeclKind,
    id: &str,
    expected_revision: Option<u64>,
) -> Response {
    super::deploy::check_version(ctx.c, kind.as_str(), id, expected_revision)?;
    match kind {
        DeclKind::App => super::deploy::remove_app(ctx, id),
        DeclKind::Cron => super::decl_cron::remove(ctx, id),
        DeclKind::Webhook => super::decl_webhook::remove(ctx, id),
        DeclKind::MachineScale => super::decl_machine_scale::remove(ctx, id),
        DeclKind::Sandboxes => Err(Error::invalid("deploy Sandboxes() to restore the defaults")),
        DeclKind::UsageWebhook => super::decl_usage_webhook::remove(ctx, id),
        DeclKind::Updates => Err(crate::Error::invalid(
            "the updates declaration is not removed; deploy it without fields for the defaults",
        )),
    }
}

/// One stored non-app declaration.
pub(super) struct DeclRow {
    pub declared: Value,
    pub hash: Vec<u8>,
}

pub(super) fn decl_row(c: &rusqlite::Connection, kind: &str, id: &str) -> Result<Option<DeclRow>> {
    let raw: Option<(String, Vec<u8>)> = c
        .query_row(
            "SELECT declared, normalized_hash FROM decl WHERE kind = ?1 AND id = ?2",
            params![kind, id],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .optional()?;
    raw.map(|(declared, hash)| {
        Ok(DeclRow {
            declared: serde_json::from_str(&declared)
                .map_err(|e| Error::internal(format!("bad stored {kind} declaration: {e}")))?,
            hash,
        })
    })
    .transpose()
}

pub(super) fn write_decl_row(
    c: &rusqlite::Connection,
    kind: &str,
    id: &str,
    declared: &Value,
    hash: &[u8],
    revision: u64,
) -> Result<()> {
    c.execute(
        "INSERT INTO decl (kind, id, declared, normalized_hash, resolved_images, revision)
         VALUES (?1, ?2, ?3, ?4, '{}', ?5)
         ON CONFLICT(kind, id) DO UPDATE SET declared = excluded.declared,
           normalized_hash = excluded.normalized_hash, revision = excluded.revision",
        params![
            kind,
            id,
            serde_json::to_string(declared)?,
            hash,
            db::i(revision)
        ],
    )?;
    Ok(())
}

pub(super) fn delete_decl_row(c: &rusqlite::Connection, kind: &str, id: &str) -> Result<()> {
    c.execute(
        "DELETE FROM decl WHERE kind = ?1 AND id = ?2",
        params![kind, id],
    )?;
    Ok(())
}

/// The stored declaration of `(kind, id)`, as the API returns it.
pub(super) fn declared(c: &rusqlite::Connection, kind: &str, id: &str) -> Result<Option<Value>> {
    Ok(decl_row(c, kind, id)?.map(|d| d.declared))
}

/// The `Change` of a declaration going from `before` to `after` (`None` when equal).
pub(super) fn change(
    kind: &str,
    id: &str,
    before: Option<&Value>,
    after: Option<&Value>,
) -> Vec<wire::Change> {
    let none = BTreeMap::new();
    let before = before.map(|v| Pinned {
        declared: v,
        resolved_images: &none,
    });
    let after = after.map(|v| Pinned {
        declared: v,
        resolved_images: &none,
    });
    decl_change(kind, id, before, after).into_iter().collect()
}
