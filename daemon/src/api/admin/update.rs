//! (1.2.4) `GET /v3/update` and `POST /v3/update:start` (v3.md "Updates").

use super::deploy::{propose, read_barrier};
use super::{Req, voter};
use crate::api::http::{self, ApiResult};
use crate::api::relay;
use crate::contract::wire;
use crate::types::*;
use axum::body::Bytes;
use axum::http::{HeaderMap, Method, Uri};
use std::time::Duration;

pub async fn get(r: Req) -> ApiResult {
    read_barrier(&r).await?;
    status(&r).await
}

async fn status(r: &Req) -> ApiResult {
    let (cluster, state) = voter(&r.ctx)?;
    // One that stopped says why instead.
    let waits = match state.update_running()? {
        true => waits(r).await?,
        false => None,
    };
    let id = cluster.identity.cluster.to_string();
    http::ok(&state.update_status(&id, now_ms(), waits)?)
}

/// How long another controller waits for the leader's word. Without it the status says nothing.
const LEADER_WORD: Duration = Duration::from_secs(1);

/// (1.3.2) The lost controller of an update that is open or stopped, and what to do, in one
/// sentence ([`crate::state::StateReader::update_waits`]).
/// Only the leader knows whether a controller still copies its log, so the others ask it.
pub(super) async fn waits(r: &Req) -> crate::Result<Option<String>> {
    let (cluster, state) = voter(&r.ctx)?;
    let leader = cluster.raft.as_ref().and_then(|raft| raft.leader());
    let (Some(raft), Some(leader)) = (&cluster.raft, leader) else {
        return Ok(None);
    };
    if state.update_plan()?.target.is_none() {
        return Ok(None);
    }
    if !leader.is_self {
        let word = leader_says(r, cluster, leader.addr);
        let word = tokio::time::timeout(LEADER_WORD, word).await;
        return Ok(word.ok().and_then(|answer| answer.ok()).flatten());
    }
    let now = now_ms();
    let away = |m: &MachineRecord, window: Duration| {
        let seen = cluster.swim.last_seen(m.id).max(r.ctx.contact.last(m.id));
        m.id != raft.me()
            && raft.acked_within(m.id, window) != Some(true)
            && seen.map_or(!m.reachable, |at| now - at >= window.as_millis() as i64)
    };
    state.update_waits(&raft.committed_membership().voters, &away)
}

async fn leader_says(
    r: &Req,
    cluster: &crate::NodeCluster,
    leader: std::net::SocketAddr,
) -> crate::Result<Option<String>> {
    let answer = relay::forward_to(
        &r.ctx,
        cluster,
        leader,
        &Method::GET,
        "/v3/cluster/status",
        &HeaderMap::new(),
        Bytes::new(),
        true,
        Some(&r.request_id),
    )
    .await?;
    let body = http::read_body(answer.into_body(), http::ADMIN_BODY_LIMIT).await?;
    let status: serde_json::Value = serde_json::from_slice(&body)?;
    let says = status["voter_blocker"].as_str().map(str::to_string);
    Ok(says.filter(|says| says.contains(crate::state::update::REMOVE)))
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
    status(&r).await
}
