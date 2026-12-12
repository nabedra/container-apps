//! Owner: P5b. Connections as declarations (v2.md §7.2, §10, §11.9; plan `connections.md`).
//!
//! A connection is stored once in `decl` (kind `connection`, its normalized §7.2 JSON) and
//! materialized into the 1.0.0 `(connection, "", <id>)` resource row the engine already
//! reads: every machine's view lists the connections touching its apps, the endpoints of both
//! apps follow (`machine/view.rs`), and `net::policy_from_view` turns them into nftables
//! allow rules at the source. The materialized row has no `ports`: the source may open the
//! target's declared `PodSpec.port` only (the port its endpoints carry), never `metrics_port`
//! nor another port, and a changed target port is followed without touching the connection.
//! Adding or removing a connection writes no pod row, so no pod restarts; machines re-render
//! their policy from the next view.
//!
//! The helpers for `decl` rows below are shared with `decl_webhook.rs`.

use super::apply::Ctx;
use super::deploy::{
    append_revision, bump_cluster_revision, check_expected_revision, record_deployment,
};
use super::{blueprint, db};
use crate::error::{Error, Result};
use crate::types::*;
use crate::v2::validate::{Pinned, decl_change};
use crate::v2::{normalize, wire};
use rusqlite::{OptionalExtension, params};
use serde_json::Value;
use std::collections::BTreeMap;

const KIND: &str = "connection";

// ───────────────────────────── `decl` rows (shared) ─────────────────────────────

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

/// Writes one resource row with the 1.0.0 rule for non-pod rows (generation +1 on change).
/// Answers whether the row is new.
pub(super) fn upsert_row(ctx: &Ctx<'_>, kind: Kind, name: &str, spec: &Value) -> Result<bool> {
    let (generation, created) = match db::get_resource(ctx.c, kind, "", name)? {
        None => (1, true),
        Some(old) if &old.spec != spec => (old.generation + 1, false),
        Some(old) => (old.generation, false),
    };
    db::write_resource(ctx.c, kind, "", name, spec, generation)?;
    Ok(created)
}

/// The `Deployment` answer of a connection or webhook deploy (v2.md §10.1).
pub(super) fn deployment(
    ctx: &Ctx<'_>,
    kind: wire::DeploymentKind,
    id: &str,
    revision: u64,
    action: wire::DeploymentAction,
    changes: Vec<wire::Change>,
) -> Response {
    let name = match kind {
        wire::DeploymentKind::Connection => "connection",
        wire::DeploymentKind::Webhook => "webhook",
        _ => return Err(Error::internal("not a connection or webhook deployment")),
    };
    // No targets: `GET /v2/deployments/{id}` answers `ready` once committed (§10.2).
    let deployment_id = record_deployment(ctx, name, id, revision, &[])?;
    Ok(Outcome::Deployment {
        deployment: serde_json::to_value(wire::Deployment {
            id: deployment_id,
            kind,
            resource_id: id.to_string(),
            app_id: None,
            revision,
            action,
            changes,
        })?,
    })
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

// ───────────────────────────── connections ─────────────────────────────

fn protocol(p: wire::Protocol) -> Protocol {
    match p {
        wire::Protocol::Tcp => Protocol::Tcp,
        wire::Protocol::Udp => Protocol::Udp,
    }
}

/// The internal row a connection materializes to. App-level ends; `ports` empty: the target
/// endpoints' own declared port (see the module doc and `net::policy_from_view`).
fn materialized(id: &str, spec: &wire::Connection) -> Connection {
    Connection {
        name: Some(id.to_string()),
        source: spec.source.clone(),
        target: spec.target.clone(),
        ports: Vec::new(),
        protocol: protocol(spec.protocol),
        bidirectional: spec.bidirectional,
    }
}

/// `DeployDecl` of kind `connection`: compare-and-commit inside apply (change-map 2.4).
pub(super) fn deploy(
    ctx: &Ctx<'_>,
    id: &str,
    declared: &Value,
    expected_revision: Option<u64>,
) -> Response {
    let current = check_expected_revision(ctx.c, expected_revision)?;
    let spec: wire::Connection = wire::from_value(declared)?;
    // Normalized again here so the stored form and the no-op hash never depend on the
    // proposer.
    let n = normalize::connection(&spec)?;
    if spec.id() != id {
        return Err(Error::invalid(format!(
            "the connection ID is {:?}, not {id:?}",
            spec.id()
        )));
    }
    for (path, app) in [("source", &spec.source), ("target", &spec.target)] {
        if super::deploy::load_decl(ctx.c, app)?.is_none() {
            return Err(Error::invalid_at(
                path,
                format!("app {app:?} does not exist"),
            ));
        }
    }
    let stored = decl_row(ctx.c, KIND, id)?;
    if stored.as_ref().is_some_and(|s| s.hash == n.hash) {
        return deployment(
            ctx,
            wire::DeploymentKind::Connection,
            id,
            current,
            wire::DeploymentAction::Unchanged,
            Vec::new(),
        );
    }
    let revision = bump_cluster_revision(ctx.c)?;
    write_decl_row(ctx.c, KIND, id, &n.declared, &n.hash, revision)?;
    append_revision(ctx, KIND, id, revision, &n.declared, &StoredPins::new())?;
    upsert_row(
        ctx,
        Kind::Connection,
        id,
        &serde_json::to_value(materialized(id, &spec))?,
    )?;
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
        wire::DeploymentKind::Connection,
        id,
        revision,
        action,
        changes,
    )
}

/// `RemoveDecl` of kind `connection`: idempotent; new traffic on that path is refused from
/// the next view on, running pods are not touched.
pub(super) fn remove(ctx: &Ctx<'_>, id: &str, expected_revision: Option<u64>) -> Response {
    let current = check_expected_revision(ctx.c, expected_revision)?;
    if decl_row(ctx.c, KIND, id)?.is_none() {
        return Ok(Outcome::Removed {
            revision: current,
            removed: false,
        });
    }
    delete_decl_row(ctx.c, KIND, id)?;
    if db::get_resource(ctx.c, Kind::Connection, "", id)?.is_some() {
        blueprint::delete_key_with(
            ctx,
            &(Kind::Connection, String::new(), id.to_string()),
            false,
        )?;
    }
    let revision = bump_cluster_revision(ctx.c)?;
    Ok(Outcome::Removed {
        revision,
        removed: true,
    })
}

/// Stored connections with an ID after `after`, in ID order, at most `limit`; with `app`,
/// only those whose source or target is that app.
pub(super) fn list(
    c: &rusqlite::Connection,
    after: &str,
    app: Option<&str>,
    limit: u32,
) -> Result<Vec<(String, Value)>> {
    let mut st = c.prepare_cached(
        "SELECT id, declared FROM decl WHERE kind = 'connection' AND id > ?1
           AND (?2 IS NULL OR json_extract(declared, '$.source') = ?2
                OR json_extract(declared, '$.target') = ?2)
         ORDER BY id LIMIT ?3",
    )?;
    let rows = st.query_map(params![after, app, i64::from(limit)], |r| {
        Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?))
    })?;
    let mut out = Vec::new();
    for row in rows {
        let (id, declared) = row?;
        let v = serde_json::from_str(&declared)
            .map_err(|e| Error::internal(format!("bad stored connection declaration: {e}")))?;
        out.push((id, v));
    }
    Ok(out)
}
