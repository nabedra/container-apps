//! Owner: shared by kind. `DeployDecl` and `RemoveDecl` for the non-app declarations
//! (`decl` table, change-map 2.2): connections and webhooks (P5), crons (P4), the machine
//! scale. App removal goes to P2's `deploy.rs`. Each package edits only its own arm
//! and its own function below.

use super::apply::Ctx;
use crate::types::*;
use serde_json::Value;
use std::collections::BTreeMap;

/// `DeployDecl`: routes to the kind's package.
pub(crate) fn deploy_decl(
    ctx: &Ctx<'_>,
    kind: DeclKind,
    id: &str,
    declared: &Value,
    normalized_hash: &[u8],
    resolved_images: &BTreeMap<String, ImagePin>,
    expected_revision: Option<u64>,
) -> Response {
    match kind {
        DeclKind::App => Err(crate::Error::invalid(
            "apps are deployed with DeployApps, not DeployDecl",
        )),
        // extend here: P5
        DeclKind::Connection => deploy_connection(ctx, id, declared, expected_revision),
        // extend here: P4
        DeclKind::Cron => deploy_cron(
            ctx,
            id,
            declared,
            normalized_hash,
            resolved_images,
            expected_revision,
        ),
        // extend here: P5
        DeclKind::Webhook => deploy_webhook(ctx, id, declared, expected_revision),
        DeclKind::MachineScale => {
            super::decl_machine_scale::deploy(ctx, id, declared, expected_revision)
        }
        DeclKind::UsageWebhook => {
            super::decl_usage_webhook::deploy(ctx, id, declared, expected_revision)
        }
        DeclKind::Updates => super::update::deploy(ctx, id, declared, expected_revision),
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
    let expected_revision = None;
    match kind {
        // extend here: P2
        DeclKind::App => super::deploy::remove_app(ctx, id, expected_revision),
        // extend here: P5
        DeclKind::Connection => super::decl_connection::remove(ctx, id, expected_revision),
        // extend here: P4
        DeclKind::Cron => super::decl_cron::remove(ctx, id, expected_revision),
        // extend here: P5
        DeclKind::Webhook => super::decl_webhook::remove(ctx, id, expected_revision),
        DeclKind::MachineScale => super::decl_machine_scale::remove(ctx, id, expected_revision),
        DeclKind::UsageWebhook => super::decl_usage_webhook::remove(ctx, id, expected_revision),
        DeclKind::Updates => Err(crate::Error::invalid(
            "the updates declaration is not removed; deploy it without fields for the defaults",
        )),
    }
}

// ── P5: connections
fn deploy_connection(
    ctx: &Ctx<'_>,
    id: &str,
    declared: &Value,
    expected_revision: Option<u64>,
) -> Response {
    super::decl_connection::deploy(ctx, id, declared, expected_revision)
}

// ── P4: crons
fn deploy_cron(
    ctx: &Ctx<'_>,
    id: &str,
    declared: &Value,
    normalized_hash: &[u8],
    resolved_images: &BTreeMap<String, ImagePin>,
    expected_revision: Option<u64>,
) -> Response {
    super::decl_cron::deploy(
        ctx,
        id,
        declared,
        normalized_hash,
        resolved_images,
        expected_revision,
    )
}

// ── P5: webhooks
fn deploy_webhook(
    ctx: &Ctx<'_>,
    id: &str,
    declared: &Value,
    expected_revision: Option<u64>,
) -> Response {
    super::decl_webhook::deploy(ctx, id, declared, expected_revision)
}
