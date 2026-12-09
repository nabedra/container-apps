//! Owner: P1 (credentials). Token commands: `PutToken`, `RevokeToken` (moved unchanged from
//! `machines.rs` by P0), `ConfirmToken`, `ExpirePendingTokens`, and the leader's
//! [`TokenGcTask`] that deletes unconfirmed tokens (v2.md §11.6).

use super::apply::{Ctx, not_in_this_build};
use super::db;
use crate::error::{Error, Result};
use crate::types::*;
use rusqlite::params;

#[allow(clippy::too_many_arguments)]
pub(crate) fn put_token(
    ctx: &Ctx<'_>,
    id: &TokenId,
    hash: &[u8],
    role: &str,
    expires_at: Option<Millis>,
    uses_left: Option<u32>,
    scoped_role: Option<&ScopedRoleBinding>,
    v2: Option<&TokenV2>,
) -> Response {
    if v2.is_some() {
        return not_in_this_build("v2 token columns");
    }
    if id.0.is_empty() || id.0.len() > 64 || hash.is_empty() {
        return Err(Error::invalid("bad token"));
    }
    let builtin = matches!(role, "admin" | "read" | "join" | "join-control-plane");
    let role_row = if builtin {
        None
    } else {
        Some(
            db::get_resource(ctx.c, Kind::Role, "", role)?
                .ok_or_else(|| Error::invalid(format!("unknown role {role:?}")))?,
        )
    };
    if db::get_token(ctx.c, id)?.is_some() {
        return Err(Error::conflict(format!("token {id} exists")));
    }
    if let Some(binding) = scoped_role {
        let current =
            role_row.ok_or_else(|| Error::invalid("scoped binding requires a custom role"))?;
        if ctx.membership_idx != Some(binding.membership_idx)
            || current.version != binding.role_version
        {
            return Err(Error::conflict(
                "Raft membership or role changed before token binding",
            ));
        }
        let spec: crate::types::Role = db::typed(&current)?;
        crate::auth::roles::Grants::parse(&spec.permissions)?;
        let epoch = db::track_role_version(ctx.c, role, Some(current.version), current.version)?;
        db::meta_set(ctx.c, &db::role_token_key(id), epoch)?;
        db::meta_set(ctx.c, db::SCOPED_ROLE_PROTOCOL, 1)?;
    }
    ctx.c.execute(
        "INSERT INTO token (id, hash, role, expires_at, uses_left) VALUES (?1, ?2, ?3, ?4, ?5)",
        params![id.0, hash, role, expires_at, uses_left.map(i64::from)],
    )?;
    Ok(Outcome::Done)
}

pub(crate) fn revoke_token(ctx: &Ctx<'_>, id: &TokenId) -> Response {
    let n = ctx.c.execute("DELETE FROM token WHERE id = ?1", [&id.0])?;
    if n == 0 {
        return Err(Error::not_found(format!("token {id}")));
    }
    if db::scoped_roles_active(ctx.c)? {
        ctx.c.execute(
            "DELETE FROM state_meta WHERE key = ?1",
            [db::role_token_key(id)],
        )?;
    }
    Ok(Outcome::Done)
}

/// `ConfirmToken` (P1 stub).
pub(crate) fn confirm_token(ctx: &Ctx<'_>, id: &TokenId, by: &TokenId) -> Response {
    not_in_this_build("token confirmation")
}

/// `ExpirePendingTokens` (P1 stub).
pub(crate) fn expire_pending(ctx: &Ctx<'_>, now: Millis) -> Response {
    not_in_this_build("pending token expiry")
}

/// Leader task: deletes tokens left unconfirmed past `pending_until` (P1 stub: does nothing).
#[derive(Default)]
pub struct TokenGcTask;

#[async_trait::async_trait]
impl crate::leader::LeaderTask for TokenGcTask {
    fn name(&self) -> &'static str {
        "token_gc"
    }
    fn interval(&self, _cfg: &crate::NodeConfig) -> std::time::Duration {
        std::time::Duration::from_secs(30)
    }
    async fn tick(&mut self, _ctx: &crate::leader::LeaderContext) -> Result<()> {
        Ok(())
    }
}
