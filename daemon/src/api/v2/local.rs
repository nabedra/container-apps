//! Owner: P0. `/v2/local/...` (Unix socket only, v2.md §11.13), and the cluster backup and
//! restore-authority routes. Status, init and join are the 1.0.0 behaviour through
//! `ApiContext::enrol`; the rest answer `unavailable` until their package lands.
//! extend here: P11 (leave, backup, restore-authority)

use super::{Req, unavailable};
use crate::api::http::{ApiResult, ok};
use crate::error::Error;
use serde_json::json;

/// `GET /v2/local/status`: answered from this daemon's memory only.
pub async fn status(r: Req) -> ApiResult {
    let body = match &r.ctx.cluster {
        None => json!({
            "initialised": false,
            "version": crate::VERSION,
            "api_version": crate::v2::API_VERSION,
        }),
        Some(c) => {
            let leader = c.raft.as_ref().and_then(|raft| raft.leader());
            let role = match &c.raft {
                Some(raft) => {
                    let m = raft.membership();
                    if m.voters.contains(&raft.me()) {
                        "voter"
                    } else if m.learners.contains(&raft.me()) {
                        "standby"
                    } else {
                        "member"
                    }
                }
                None => "member",
            };
            json!({
                "initialised": true,
                "version": crate::VERSION,
                "api_version": crate::v2::API_VERSION,
                "machine": c.identity.machine,
                "cluster_id": c.identity.cluster,
                "voter": c.group_state().is_some(),
                "role": role,
                "leader": leader.as_ref().map(|l| l.id),
                "view_cursor": c.view.current().map(|v| v.cursor),
                "view_age_ms": c.view.age_ms(),
            })
        }
    };
    ok(&body)
}

/// `POST /v2/local/init`.
pub async fn init(r: Req) -> ApiResult {
    if let Some(c) = &r.ctx.cluster {
        return Err(Error::conflict(format!(
            "this machine already belongs to cluster {}; nca init does not start another cluster here",
            c.identity.cluster
        ))
        .into());
    }
    let enrol = r
        .ctx
        .enrol
        .as_ref()
        .ok_or_else(|| Error::unavailable("enrolment is not available on this daemon"))?;
    let opts: crate::cluster::InitOptions = crate::api::http::parse_body(&r.body)?;
    ok(&enrol.init(opts).await?)
}

/// `POST /v2/local/join`.
pub async fn join(r: Req) -> ApiResult {
    if let Some(c) = &r.ctx.cluster {
        return Err(Error::conflict(format!(
            "this machine is already enrolled in cluster {}",
            c.identity.cluster
        ))
        .into());
    }
    let enrol = r
        .ctx
        .enrol
        .as_ref()
        .ok_or_else(|| Error::unavailable("enrolment is not available on this daemon"))?;
    let opts: crate::cluster::JoinOptions = crate::api::http::parse_body(&r.body)?;
    let id = enrol.join(opts).await?;
    ok(&json!({"machine": id}))
}

/// `POST /v2/local/leave`.
pub async fn leave(_r: Req) -> ApiResult {
    unavailable("leaving the cluster (POST /v2/local/leave)")
}

/// `POST /v2/local/backup`.
pub async fn backup(_r: Req) -> ApiResult {
    unavailable("local backup (POST /v2/local/backup)")
}

/// `GET /v2/backup`.
pub async fn backup_download(_r: Req) -> ApiResult {
    unavailable("cluster backup download (GET /v2/backup)")
}

/// `GET /v2/restore-authority`.
pub async fn restore_authority(_r: Req) -> ApiResult {
    unavailable("restore authority export (GET /v2/restore-authority)")
}
