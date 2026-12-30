//! (1.2.3) Label quotas (CONTRACT.md "Quotas"): `GET /v3/quotas`, `PUT | GET | DELETE
//! /v3/quotas/{key}/{value}`, and the routes of the `billing` scope ([`billing_allows`]).
//!
//! `PUT` proposes `SetQuota` (the whole quota), `DELETE` `RemoveQuota`; both are applied
//! through Raft (`state/quota.rs`). `GET` of a value answers the limits in force for it (its
//! own quota, else the `*` quota of the key, else no limit) and is never `404`.

use super::deploy::{path_and_query, read_barrier};
use super::events::cluster_pagination;
use super::{Req, voter};
use crate::api::http::{self, ApiResult};
use crate::error::Error;
use crate::state::quota::{self, Limits, QuotaView};
use crate::types::*;
use axum::extract::Path;
use axum::http::{Method, Uri};
use serde_json::{Value, json};

/// Whether a key of scope `billing` may call `method template[:verb]`: every quota route,
/// `GET /v3/usage-webhook`, `GET /v3/apps` (with its label filter), `POST
/// /v3/apps/{app_id}:stop` and `:start`, and `GET /v3/info`, the handshake every client makes
/// first (a deploy key may call it too, `contract::declarations::authorize_route`). Everything else is `403`.
pub fn billing_allows(method: &Method, template: &str, verb: Option<&str>) -> bool {
    let read = *method == Method::GET || *method == Method::HEAD;
    match template {
        "/v3/info" | "/v3/usage-webhook" | "/v3/apps" | "/v3/quotas" => read,
        "/v3/quotas/{key}/{value}" => read || *method == Method::PUT || *method == Method::DELETE,
        "/v3/apps/{app_id}" => *method == Method::POST && matches!(verb, Some("start" | "stop")),
        _ => false,
    }
}

/// The `Quota` answer.
fn dto(v: &QuotaView) -> Value {
    let h = &v.held;
    json!({
        "key": v.key,
        "value": v.value,
        "cpu_milli": v.limits.cpu_milli,
        "memory_bytes": v.limits.memory_bytes,
        "pods": v.limits.pods,
        "reserved_cpu_milli": v.limits.reserved_cpu_milli,
        "reserved_memory_bytes": v.limits.reserved_memory_bytes,
        "explicit": v.explicit,
        "held": {
            "pods": h.pods,
            "reserved_cpu": h.reserved_cpu_milli as f64 / 1000.0,
            "max_cpu": h.max_cpu_milli as f64 / 1000.0,
            "reserved_memory": h.reserved_memory,
            "max_memory": h.max_memory,
            "disk": 0,
        },
    })
}

/// The body of `PUT`: each limit optional or `null` (unlimited).
#[derive(Debug, Default, serde::Deserialize)]
#[serde(deny_unknown_fields)]
struct QuotaBody {
    #[serde(default)]
    cpu_milli: Option<u64>,
    #[serde(default)]
    memory_bytes: Option<u64>,
    #[serde(default)]
    pods: Option<u64>,
    #[serde(default)]
    reserved_cpu_milli: Option<u64>,
    #[serde(default)]
    reserved_memory_bytes: Option<u64>,
}

/// Proposes `cmd` with the request's idempotency key; the committed (or replayed) outcome.
async fn propose(r: &Req, uri: &Uri, cmd: Command) -> crate::Result<Outcome> {
    let (cluster, _) = voter(&r.ctx)?;
    let raft = cluster
        .raft
        .as_ref()
        .ok_or_else(|| Error::unavailable("this machine is not a voter"))?;
    let key = http::idempotency_key(
        &r.headers,
        &r.caller.token_id(),
        &r.method,
        &path_and_query(r, uri),
        &r.body,
    )?;
    match raft.propose(cmd, key).await?? {
        Outcome::Replayed { response } => serde_json::from_value(response)
            .map_err(|e| Error::internal(format!("bad stored response: {e}"))),
        o => Ok(o),
    }
}

fn subject(key: &str, value: &str) -> String {
    format!("quota/{key}={value}")
}

/// `GET /v3/quotas`: the stored quotas, `*` quotas included (they hold nothing).
pub async fn list(r: Req) -> ApiResult {
    let page = cluster_pagination(&r, "quotas")?;
    read_barrier(&r).await?;
    let (_, state) = voter(&r.ctx)?;
    let rows = state.read(|c| quota::list_page(c, &page.request))?;
    let items: Vec<Value> = rows.items.iter().map(dto).collect();
    let next = page.next_token(rows.next_page_token)?;
    http::ok(&json!({"items": items, "next_page_token": next}))
}

/// `GET /v3/quotas/{key}/{value}`: the limits in force for the value and what it holds.
pub async fn get(Path((key, value)): Path<(String, String)>, r: Req) -> ApiResult {
    quota::check_pair(&key, &value)?;
    read_barrier(&r).await?;
    let (_, state) = voter(&r.ctx)?;
    let v = state.read(|c| quota::view(c, &key, &value))?;
    http::ok(&dto(&v))
}

/// `PUT /v3/quotas/{key}/{value}`: replaces the whole quota; answers it.
pub async fn put(Path((key, value)): Path<(String, String)>, uri: Uri, r: Req) -> ApiResult {
    quota::check_pair(&key, &value)?;
    let body: QuotaBody = if r.body.iter().all(u8::is_ascii_whitespace) {
        QuotaBody::default()
    } else {
        r.json()?
    };
    let limits = Limits {
        reserved_cpu_milli: body.reserved_cpu_milli,
        reserved_memory_bytes: body.reserved_memory_bytes,
        ..Limits::default()
    };
    if limits.on_reserved() {
        read_barrier(&r).await?;
        let (_, state) = voter(&r.ctx)?;
        state.read(|c| quota::require(c, &limits))?;
    }
    let cmd = Command::SetQuota {
        key: key.clone(),
        value: value.clone(),
        cpu_milli: body.cpu_milli,
        memory_bytes: body.memory_bytes,
        pods: body.pods,
        reserved_cpu_milli: body.reserved_cpu_milli,
        reserved_memory_bytes: body.reserved_memory_bytes,
    };
    propose(&r, &uri, cmd).await?;
    r.audit("quota.set", &subject(&key, &value));
    read_barrier(&r).await?;
    let (_, state) = voter(&r.ctx)?;
    let v = state.read(|c| quota::view(c, &key, &value))?;
    http::ok(&dto(&v))
}

/// `DELETE /v3/quotas/{key}/{value}`: `{"removed": true|false}`.
pub async fn remove(Path((key, value)): Path<(String, String)>, uri: Uri, r: Req) -> ApiResult {
    quota::check_pair(&key, &value)?;
    let cmd = Command::RemoveQuota {
        key: key.clone(),
        value: value.clone(),
    };
    let removed = matches!(
        propose(&r, &uri, cmd).await?,
        Outcome::Applied { applied: true }
    );
    if removed {
        r.audit("quota.removed", &subject(&key, &value));
    }
    http::ok(&json!({ "removed": removed }))
}
