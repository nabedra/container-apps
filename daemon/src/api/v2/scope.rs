//! Owner: P1 (tokens and scopes). Bearer authentication for API v2 and the caller's scope
//! (v2.md §3.2, §4), plus the scope decisions handlers make beyond the route gate.
//!
//! - [`authenticate_bearer`]: `nca_v1` keys (and join tokens, which only ever get the join
//!   scopes); every failure is `401` "invalid or expired credential". A 1.0.0 bearer
//!   `nca_tok_...` is refused on `/v2`.
//! - [`scope_of`]: the scope of a principal (`admin` for the Unix socket).
//! - [`may_invite`]: the worker-only limit of `infrastructure`.
//!
//! Join scopes never pass a route gate but `POST /v2/join` (`super::Gate::allows`), so a join
//! token can never call the admin API; a worker join token registers a worker only
//! (`state::machines::register` reads the token's role), so it can never enrol a controller or
//! become a voter.

use crate::auth::{Principal, Role};
use crate::error::Error;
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

/// `POST /v2/machines:invite` (v2.md §4): `admin` invites either role, `infrastructure`
/// workers only; nothing else invites. (1.2.5) A cluster link of either scope invites workers
/// only: a controller would hold the cluster's keys after the link is gone.
pub fn may_invite(caller: &Principal, scope: Scope, role: MachineRole) -> crate::Result<()> {
    if caller.link().is_some() && role == MachineRole::Controller {
        return Err(Error::forbidden("a cluster link can invite workers only"));
    }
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
