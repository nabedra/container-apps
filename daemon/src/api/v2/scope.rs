//! Owner: P1 (tokens and scopes). Bearer authentication for API v2 and the caller's scope
//! (v2.md §4).
//!
//! Interim (P0): the 1.0.0 token format and roles are accepted and mapped to scopes; a
//! custom role (removed in 1.1.0) is refused. P1 replaces this with the v2 token columns
//! (`token.scope`, `token.state`). extend here: P1

use crate::auth::{Principal, Role};
use crate::error::Error;
use crate::v2::wire::Scope;

/// The principal of a v2 bearer, checked against this voter's applied state.
pub fn authenticate_bearer(
    cluster: &crate::NodeCluster,
    state: &crate::state::StateReader,
    bearer: &str,
) -> crate::Result<Principal> {
    crate::auth::verify_admin_bearer(
        state,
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
            Role::Admin => Ok(Scope::Admin),
            Role::Read => Ok(Scope::Read),
            Role::Join => Ok(Scope::JoinAsWorker),
            Role::JoinControlPlane => Ok(Scope::JoinAsController),
            Role::Custom(_) => Err(Error::forbidden(
                "custom roles were removed in nca 1.1.0; create a token with a v2 scope",
            )),
        },
    }
}
