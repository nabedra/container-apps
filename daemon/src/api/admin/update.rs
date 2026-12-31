//! (1.2.4) `GET /v3/update` and `POST /v3/update:start` (v3.md "Updates").

use super::deploy::{propose, read_barrier};
use super::{Req, voter};
use crate::api::http::{self, ApiResult};
use crate::contract::wire;
use crate::types::*;
use axum::http::Uri;

pub async fn get(r: Req) -> ApiResult {
    read_barrier(&r).await?;
    status(&r)
}

fn status(r: &Req) -> ApiResult {
    let (cluster, state) = voter(&r.ctx)?;
    let raft = cluster.raft.as_ref();
    let voters = raft.map_or_else(Vec::new, |raft| raft.committed_membership().voters);
    let id = cluster.identity.cluster.to_string();
    http::ok(&state.update_status(&id, now_ms(), &voters, &cluster.swim)?)
}

/// Asks the source on the controller that got the call, commits what it found (which starts the
/// update when there is one) and answers with the status.
pub async fn start(uri: Uri, r: Req) -> ApiResult {
    if !r.body.iter().all(u8::is_ascii_whitespace) {
        let _: wire::Empty = r.json()?;
    }
    read_barrier(&r).await?;
    let (cluster, state) = voter(&r.ctx)?;
    let leader = cluster.raft.as_ref().and_then(|raft| raft.leader());
    let found =
        crate::update::cluster::check(&r.ctx.cfg, state, leader.map(|leader| leader.id)).await?;
    let op = UpdateOp::Checked {
        by_hand: true,
        found,
    };
    propose(&r, &uri, Command::Update { op }).await?;
    status(&r)
}
