//! (1.2.6) `POST /v3/shortages/{shortage_id}:failed`: whoever adds the machines of the cluster
//! says why it could not add one for a `capacity.needed` (`state/shortage.rs`).

use super::tokens::guard_infrastructure;
use super::{Req, voter};
use crate::api::http::{self, ApiResult};
use crate::contract::wire;
use crate::error::Error;
use crate::state::shortage;
use crate::types::{Command, Outcome};

pub async fn failed(r: Req) -> ApiResult {
    let body: wire::ShortageFailed = r.json()?;
    let message = shortage::failure_message(&body.message)?;
    let name = r.id()?;
    // The canonical name only: the run's key is good for exactly the path of its event.
    let id = name
        .strip_prefix("sh-")
        .and_then(|n| n.parse::<u64>().ok())
        .filter(|id| shortage::shortage_id(*id) == name)
        .ok_or_else(|| Error::not_found("there is no such shortage"))?;
    let (cluster, _) = voter(&r.ctx)?;
    let raft = cluster
        .raft
        .as_ref()
        .ok_or_else(|| Error::unavailable("this machine is not a voter"))?;
    let key = http::idempotency_key(
        &r.headers,
        &r.caller.token_id(),
        &r.method,
        &r.path,
        &r.body,
    )?;
    let command = guard_infrastructure(&r, Command::ShortageFailed { id, message });
    match raft.propose(command, key).await?? {
        Outcome::Applied { applied } => http::ok(&wire::Applied { applied }),
        _ => Err(Error::internal("unexpected answer").into()),
    }
}
