//! Bearer authentication and authorization beyond the route gate.
//!
//! - [`scope_of`]: the scope of a principal (`admin` for the Unix socket).
//! - [`may_invite`]: the worker-only limit of `infrastructure`.
//!
//! Join scopes never pass a route gate but `POST /v3/join` (`super::Gate::allows`), so a join
//! token can never call the admin API; a worker join token registers a worker only
//! (`state::machines::register` reads the token's scope), so it can never enrol a controller or
//! become a voter.

use crate::auth::Principal;
use crate::contract::wire::{InviteRole, Scope};
use crate::error::Error;

/// The principal of a bearer, checked against this voter's applied state.
pub fn authenticate_bearer(
    cluster: &crate::NodeCluster,
    state: &crate::state::StateReader,
    bearer: &str,
) -> crate::Result<Principal> {
    crate::auth::keys::verify_bearer(
        state,
        cluster.identity.cluster,
        &cluster.identity.keys.ca,
        bearer,
        crate::types::now_ms(),
    )
}

/// The scope of an authenticated caller.
pub fn scope_of(principal: &Principal) -> Scope {
    match principal {
        Principal::Local => Scope::Admin,
        Principal::Token { scope, .. } => *scope,
    }
}

/// Whether `scope` can only be used to enroll a machine.
pub fn is_join_scope(scope: Scope) -> bool {
    scope.is_join()
}

/// `POST /v3/machines:invite`: `admin` invites any role, `infrastructure`
/// workers only; nothing else invites. (1.2.5) A cluster link of either scope invites workers
/// only: a controller would hold the cluster's keys after the link is gone.
pub fn may_invite(caller: &Principal, scope: Scope, role: InviteRole) -> crate::Result<()> {
    if caller.link().is_some() && role != InviteRole::Worker {
        return Err(Error::forbidden("a cluster link can invite workers only"));
    }
    match (scope, role) {
        (Scope::Admin, _) | (Scope::Infrastructure, InviteRole::Worker) => Ok(()),
        (Scope::Infrastructure, _) => Err(Error::forbidden(
            "an infrastructure key can invite workers only",
        )),
        (other, _) => Err(Error::forbidden(format!(
            "scope {} cannot invite machines",
            other.as_str()
        ))),
    }
}
