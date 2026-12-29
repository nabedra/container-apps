//! Privileged provisioning is separate from the workload capacity responder.
//! Only the second request returns a secret, through ordinary token confirmation.
use super::{Req, deploy, scope, tokens, voter};
use crate::api::http::{ApiResult, ok};
use crate::contract::wire::InviteRole;
use crate::state::{self, placements};
use crate::types::*;
use crate::{Error, Result};
use serde_json::json;
use uuid::Uuid;

async fn owner(r: &Req) -> Result<&state::StateReader> {
    scope::may_invite(&r.caller.0, r.scope, InviteRole::Controller)?;
    deploy::read_barrier(r).await?;
    let (_, state) = voter(&r.ctx)?;
    // Older readers must never see either new command.
    state.read(state::tokens::require_automatic)?;
    Ok(state)
}

pub(super) async fn plan(r: Req) -> ApiResult {
    let state = owner(&r).await?;
    let by = r.caller.token_id();
    let command = Command::PlanMachines {
        by: by.clone(),
        plan: r.json()?,
        nonce: Uuid::new_v4(),
    };
    let placements = match tokens::propose(&r, command).await? {
        Outcome::Placements { placements } => placements,
        Outcome::Replayed { response } => {
            let placements: Vec<LaunchPlacement> =
                serde_json::from_value(response["placements"].clone())?;
            state.read(|c| placements::verify_pending(c, &by, &placements, now_ms()))?;
            placements
        }
        _ => return Err(Error::unavailable("missing placement decision").into()),
    };
    ok(&json!({"placements": placements}))
}

pub(super) async fn claim(r: Req) -> ApiResult {
    let state = owner(&r).await?;
    let claim: PlacementClaim = r.json()?;
    let (scope, expires_at, _) =
        state.read(|c| placements::binding(c, &r.caller.token_id(), &claim, now_ms()))?;
    tokens::issue(
        &r,
        scope,
        Some(expires_at),
        Some(1),
        Labels::new(),
        Some(claim),
        None,
    )
    .await
}
