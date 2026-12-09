//! Owner: P1 (tokens and scopes). Bearer authentication for API v2 and the caller's scope
//! (v2.md §3.2, §4), plus the scope decisions handlers make beyond the route gate.
//!
//! - [`authenticate_bearer`]: `nca_v1` keys (and join tokens, which only ever get the join
//!   scopes); every failure is `401` "invalid or expired credential". A 1.0.0 bearer
//!   `nca_tok_...` is refused on `/v2`.
//! - [`scope_of`]: the scope of a principal (`admin` for the Unix socket).
//! - [`caller`]: what a handler may ask about its caller: scope, token id, and the handler
//!   run a per-run key belongs to.
//! - [`may_invite`], [`may_manage_machine`]: the worker-only limits of `infrastructure`.
//!
//! Join scopes never pass a route gate but `POST /v2/join` (`super::Gate::allows`), so a join
//! token can never call the admin API; a worker join token registers a worker only
//! (`state::machines::register` reads the token's role), so it can never enrol a controller or
//! become a voter.

use super::Req;
use crate::auth::{Principal, Role};
use crate::error::Error;
use crate::types::TokenId;
use crate::v2::wire::{MachineRole, Scope};

/// The principal of a v2 bearer, checked against this voter's applied state.
pub fn authenticate_bearer(
    cluster: &crate::NodeCluster,
    state: &crate::state::StateReader,
    bearer: &str,
) -> crate::Result<Principal> {
    crate::auth::keys::verify_v2_bearer(
        state,
        cluster.identity.cluster,
        &cluster.identity.keys.ca,
        bearer,
        crate::types::now_ms(),
    )
}

/// The scope of an authenticated caller.
pub fn scope_of(principal: &Principal) -> crate::Result<Scope> {
    match principal {
        Principal::Local => Ok(Scope::Admin),
        Principal::Machine(_) => Err(Error::forbidden(
            "a machine certificate does not authorise admin API calls",
        )),
        Principal::Token { role, .. } => match role {
            Role::Custom(_) => Err(Error::forbidden(
                "custom roles were removed in nca 1.1.0; create a token with a v2 scope",
            )),
            other => other
                .scope()
                .ok_or_else(|| Error::forbidden("this credential has no API scope")),
        },
    }
}

/// Whether `scope` is one of the join scopes (`join-as-worker`, `join-as-controller`).
pub fn is_join_scope(scope: Scope) -> bool {
    matches!(scope, Scope::JoinAsWorker | Scope::JoinAsController)
}

/// What a handler knows about its caller.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct CallerInfo {
    pub scope: Scope,
    /// The caller's token id (`None` for the Unix socket).
    pub token_id: Option<TokenId>,
    /// For a per-run handler key (v2.md §15): the run it belongs to.
    pub run: Option<String>,
}

impl CallerInfo {
    /// The id idempotency receipts and token ownership are bound to (`local` for the socket).
    pub fn owner(&self) -> TokenId {
        self.token_id
            .clone()
            .unwrap_or_else(|| TokenId("local".into()))
    }
}

/// The caller of a request: scope, token id and, for a per-run key, its run.
pub fn caller(r: &Req) -> crate::Result<CallerInfo> {
    let token_id = match &r.caller.0 {
        Principal::Token { id, .. } => Some(id.clone()),
        Principal::Local | Principal::Machine(_) => None,
    };
    let run = match (
        &token_id,
        r.ctx.cluster.as_ref().and_then(|c| c.group_state()),
    ) {
        (Some(id), Some(state)) => state.token_record(id)?.and_then(|t| t.run),
        _ => None,
    };
    Ok(CallerInfo {
        scope: r.scope,
        token_id,
        run,
    })
}

/// `POST /v2/machines:invite` (v2.md §4): `admin` invites either role, `infrastructure`
/// workers only; nothing else invites.
pub fn may_invite(scope: Scope, role: MachineRole) -> crate::Result<()> {
    match (scope, role) {
        (Scope::Admin, _) | (Scope::Infrastructure, MachineRole::Worker) => Ok(()),
        (Scope::Infrastructure, MachineRole::Controller) => Err(Error::forbidden(
            "an infrastructure key can invite workers only",
        )),
        (other, _) => Err(Error::forbidden(format!(
            "scope {} cannot invite machines",
            other.as_str()
        ))),
    }
}

/// Drain and removal of a machine (v2.md §4, §11.4): `admin` for any machine,
/// `infrastructure` for workers only (never a controller or a voter).
pub fn may_manage_machine(scope: Scope, controller: bool) -> crate::Result<()> {
    match scope {
        Scope::Admin => Ok(()),
        Scope::Infrastructure if !controller => Ok(()),
        Scope::Infrastructure => Err(Error::forbidden(
            "an infrastructure key can drain and remove workers only",
        )),
        other => Err(Error::forbidden(format!(
            "scope {} cannot drain or remove machines",
            other.as_str()
        ))),
    }
}
