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
use crate::contract::wire::{MachineRole, Scope};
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

/// Whether `scope` is one of the join scopes (`join-as-worker`, `join-as-controller`).
pub fn is_join_scope(scope: Scope) -> bool {
    matches!(scope, Scope::JoinAsWorker | Scope::JoinAsController)
}

/// `POST /v3/machines:invite`: `admin` invites either role, `infrastructure`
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
