//! Owner: P2 (app deploy core). `DeployApps`, `RollbackApp`, the app half of `RemoveDecl`
//! (called from `decl.rs`), the `deployment` row of `Restart`, and materialization of the
//! public app declaration into the 1.0.0 resource rows (change-map 2.1, 2.4).

use super::apply::{Ctx, not_in_this_build};
use crate::types::*;

/// `DeployApps` (P2 stub).
pub(crate) fn deploy_apps(
    ctx: &Ctx<'_>,
    apps: &[AppDecl],
    expected_revision: Option<u64>,
    refresh: bool,
    batch: bool,
) -> Response {
    not_in_this_build("app deploy")
}

/// `RollbackApp` (P2 stub).
pub(crate) fn rollback_app(
    ctx: &Ctx<'_>,
    app: &str,
    revision: u64,
    expected_revision: Option<u64>,
) -> Response {
    not_in_this_build("app rollback")
}

/// `RemoveDecl { kind: App }` (P2 stub).
pub(crate) fn remove_app(ctx: &Ctx<'_>, app: &str, expected_revision: Option<u64>) -> Response {
    not_in_this_build("app removal")
}
