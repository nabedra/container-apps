//! Owner: P0 (moved unchanged from `admin.rs` in 1.1.0, so the v2 router and the legacy
//! `/v1` router share it). A control-plane machine outside the serving group relays a whole
//! admin request to a voter over the peer API (`/peer/v1/admin{path}`), sticky per voter;
//! a relayed write is never retried, and a lost one is `unknown_outcome`.

use super::ApiContext;
use super::http;
use crate::error::Error;
use axum::body::{Body, Bytes};
use axum::http::{HeaderMap, Method, Request, Response, header};
#[cfg(feature = "integration-faults")]
use std::sync::atomic::{AtomicUsize, Ordering};

#[cfg(feature = "integration-faults")]
static RELAY_DELAY_TARGET: std::sync::Mutex<Option<std::net::SocketAddr>> =
    std::sync::Mutex::new(None);
#[cfg(feature = "integration-faults")]
static DELAYED_RELAYS: AtomicUsize = AtomicUsize::new(0);

/// Arm the SCA-007 negative control on the current sticky destination for one member.
#[cfg(feature = "integration-faults")]
pub fn fixture_delay_voter_relay(
    raft: &crate::raft::RaftHandle,
    voters: &[std::net::SocketAddr],
) -> std::net::SocketAddr {
    let target = fixture_voter_relay_target(raft, voters);
    *RELAY_DELAY_TARGET.lock().unwrap() = Some(target);
    DELAYED_RELAYS.store(0, Ordering::Relaxed);
    target
}

#[cfg(feature = "integration-faults")]
pub fn fixture_voter_relay_target(
    raft: &crate::raft::RaftHandle,
    voters: &[std::net::SocketAddr],
) -> std::net::SocketAddr {
    raft.admin_relays(voters.to_vec()).unwrap()[0]
}

#[cfg(feature = "integration-faults")]
pub fn fixture_end_voter_relay_delay() -> usize {
    *RELAY_DELAY_TARGET.lock().unwrap() = None;
    DELAYED_RELAYS.load(Ordering::Relaxed)
}

/// Voters a member may relay to: `local.db` identity key `voters`, JSON list of addresses.
pub(crate) fn voter_addrs(ctx: &ApiContext) -> Vec<std::net::SocketAddr> {
    ctx.local
        .get("voters")
        .ok()
        .flatten()
        .and_then(|b| serde_json::from_slice(&b).ok())
        .unwrap_or_default()
}

/// (1.1.0) Marks a request relayed for the local operator of the relaying controller (a call
/// on its Unix socket, which carries no key: v2.md §4, "the Unix socket caller is admin").
/// The relaying daemon sets it itself, never copies it from a request, and a voter honours it
/// only on `/peer/v1/admin`, whose caller is authenticated by its machine certificate and
/// must be a control-plane machine (`peer::peer_auth`); a request that carries a bearer is
/// authenticated by the bearer.
pub(crate) const LOCAL_OPERATOR_HEADER: &str = "x-nca-local-operator";

pub(crate) async fn relay_to_voter(
    ctx: &ApiContext,
    cluster: &crate::NodeCluster,
    req: Request<Body>,
) -> crate::Result<Response<Body>> {
    relay_to_voter_as(ctx, cluster, req, false).await
}

/// [`relay_to_voter`]; `local_operator`: the request came on this machine's Unix socket
/// without a key and is relayed as its local operator ([`LOCAL_OPERATOR_HEADER`]).
pub(crate) async fn relay_to_voter_as(
    ctx: &ApiContext,
    cluster: &crate::NodeCluster,
    req: Request<Body>,
    local_operator: bool,
) -> crate::Result<Response<Body>> {
    let relay = cluster
        .raft
        .as_ref()
        .ok_or_else(|| Error::unavailable("this machine runs no Raft instance"))?;
    let voters = relay.admin_relays(voter_addrs(ctx))?;
    let (parts, body) = req.into_parts();
    let body = http::read_body(body, http::ADMIN_BODY_LIMIT).await?;
    // The voter answers and logs under the id this daemon gave the request (v2.md §1, §5).
    let request_id = parts
        .extensions
        .get::<http::RequestId>()
        .map(|r| r.0.as_str());
    // Sticky: every request goes to the same voter until it fails, so a read relayed after
    // a write reaches the voter that answered the write (rule "read your writes": that voter
    // answered only once its own state showed the write).
    // Reads may try every voter; a write goes to one, so it is never sent twice.
    let tries = if parts.method == Method::GET {
        voters.len()
    } else {
        1
    };
    let mut last = Error::unavailable("no voter reachable");
    for (i, &addr) in voters.iter().take(tries).enumerate() {
        let next = voters[(i + 1) % voters.len()];
        #[cfg(feature = "integration-faults")]
        {
            let delay = *RELAY_DELAY_TARGET.lock().unwrap() == Some(addr);
            if delay {
                DELAYED_RELAYS.fetch_add(1, Ordering::Relaxed);
                tokio::time::sleep(std::time::Duration::from_secs(2)).await;
            }
        }
        let pq = parts
            .uri
            .path_and_query()
            .map(|p| p.as_str())
            .unwrap_or("/");
        match forward_to(
            ctx,
            cluster,
            addr,
            &parts.method,
            pq,
            &parts.headers,
            body.clone(),
            local_operator,
            request_id,
        )
        .await
        {
            Ok(r) => {
                if r.status() == axum::http::StatusCode::SERVICE_UNAVAILABLE {
                    // This voter cannot serve now (no quorum, lagging): the next request
                    // tries another one.
                    relay.admin_relay_failed(addr, next)?;
                }
                return Ok(r);
            }
            Err(e) => {
                relay.admin_relay_failed(addr, next)?;
                last = e;
            }
        }
    }
    Err(last)
}

/// Sends an admin request to another daemon's `/peer/v1/admin` and relays the answer.
/// `request_id`: the id this daemon gave the request; the other daemon answers and logs
/// under it (`http::request_id`).
#[allow(clippy::too_many_arguments)]
pub(crate) async fn forward_to(
    ctx: &ApiContext,
    cluster: &crate::NodeCluster,
    addr: std::net::SocketAddr,
    method: &Method,
    path_and_query: &str,
    headers: &HeaderMap,
    body: Bytes,
    local_operator: bool,
    request_id: Option<&str>,
) -> crate::Result<Response<Body>> {
    let uri = format!("/peer/v1/admin{path_and_query}");
    let timeout = ctx.cfg.propose_timeout + ctx.cfg.view_poll_timeout;
    if !is_stream(path_and_query) {
        if let Some(raft) = cluster.raft.as_ref() {
            return relay_pooled(
                raft,
                addr,
                method,
                &uri,
                headers,
                body,
                timeout,
                local_operator,
                request_id,
            )
            .await;
        }
    }
    let mut b = Request::builder()
        .method(method.clone())
        .uri(uri)
        .header(header::HOST, addr.to_string());
    for name in [
        header::AUTHORIZATION,
        header::IF_MATCH,
        header::CONTENT_TYPE,
        header::ACCEPT,
    ] {
        if let Some(v) = headers.get(&name) {
            b = b.header(name, v.clone());
        }
    }
    if let Some(v) = headers.get("idempotency-key") {
        b = b.header("idempotency-key", v.clone());
    }
    if local_operator {
        b = b.header(LOCAL_OPERATOR_HEADER, "1");
    }
    if let Some(id) = request_id {
        b = b.header(http::REQUEST_ID_HEADER, id);
    }
    let req = b
        .body(http_body_util::Full::new(body))
        .map_err(|e| Error::invalid(format!("request: {e}")))?;
    let tls = http::peer_tls(cluster, addr)?;
    let bind = crate::api::client::listen_bind(ctx.cfg.listen);
    let resp = http::send_from(bind, addr, Some(tls), req, timeout).await?;
    Ok(http::relay(resp))
}

/// Answers that stream (instance and job logs, `follow` watches, backups) keep a connection
/// of their own; every other relayed request is answered whole.
pub(crate) fn is_stream(path_and_query: &str) -> bool {
    let (path, query) = path_and_query
        .split_once('?')
        .unwrap_or((path_and_query, ""));
    path.ends_with("/logs")
        || path.starts_with("/v1/backup")
        || path.starts_with("/v2/backup")
        || query
            .split('&')
            .any(|kv| kv.split('=').next() == Some("follow"))
}

/// [`forward_to`] over this daemon's keep-alive peer connections: a member relaying admin
/// requests does not pay a mutual-TLS handshake per request. The voter's answer (status,
/// content type, entity tag, body) is passed on as it is. A request that was never sent is
/// `unavailable` (the caller may try another voter); a write sent and not answered is
/// `unknown_outcome`, never retried.
#[allow(clippy::too_many_arguments)]
async fn relay_pooled(
    raft: &crate::raft::RaftHandle,
    addr: std::net::SocketAddr,
    method: &Method,
    uri: &str,
    headers: &HeaderMap,
    body: Bytes,
    timeout: std::time::Duration,
    local_operator: bool,
    request_id: Option<&str>,
) -> crate::Result<Response<Body>> {
    use crate::raft::net::CallError;
    #[cfg(feature = "integration-faults")]
    let _time = crate::probe::observe(&crate::probe::ADMIN_RELAY_CALL);
    // `Host` and `Accept` are set by the pool.
    let mut hs: Vec<(&str, &str)> = Vec::new();
    for name in ["authorization", "if-match", "content-type"] {
        if let Some(v) = headers.get(name).and_then(|v| v.to_str().ok()) {
            hs.push((name, v));
        }
    }
    if let Some(v) = headers.get("idempotency-key").and_then(|v| v.to_str().ok()) {
        hs.push(("idempotency-key", v));
    }
    if local_operator {
        hs.push((LOCAL_OPERATOR_HEADER, "1"));
    }
    if let Some(id) = request_id {
        hs.push((http::REQUEST_ID_HEADER, id));
    }
    let write = *method != Method::GET && *method != Method::HEAD;
    let lost = |e: Error| {
        if write {
            Error::unknown_outcome(format!(
                "{method} relayed to {addr}: {}; the write may or may not have happened",
                e.message
            ))
        } else {
            e
        }
    };
    let pool = raft.peer_pool();
    let call = pool.exchange(addr, method.clone(), uri, &hs, body);
    let (status, rh, bytes) = match tokio::time::timeout(timeout, call).await {
        Err(_) => {
            return Err(lost(Error::unavailable(format!(
                "request to {addr} timed out"
            ))));
        }
        Ok(Err(CallError::NotSent(e) | CallError::Answered(e))) => return Err(e),
        Ok(Err(CallError::Lost(e))) => return Err(lost(e)),
        Ok(Ok(answer)) => answer,
    };
    if status == axum::http::StatusCode::GONE && fenced(&bytes) {
        // The voter refused the call because this relaying machine is no longer a member
        // (it has just left, its daemon has not stopped yet): nothing was done. The caller
        // gets the same answer as for a controller that cannot serve now, so its retry goes
        // to another controller (COR-018/EDGE-006), not a `410` that no `/v2` route defines.
        return Err(Error::unavailable(
            "this machine has left the cluster: send the request to another controller",
        ));
    }
    let mut r = Response::new(Body::from(bytes));
    *r.status_mut() = status;
    for name in [header::CONTENT_TYPE, header::ETAG] {
        if let Some(v) = rh.get(&name) {
            r.headers_mut().insert(name, v.clone());
        }
    }
    r.extensions_mut().insert(http::Relayed);
    Ok(r)
}

/// A voter's `410` with code `gone` on `/peer/v1/admin` is its peer authentication fencing
/// the calling machine (removed from the cluster); `410 incompatible_api` and
/// `410 cursor_expired` are answers to the request itself and are passed on.
fn fenced(body: &[u8]) -> bool {
    serde_json::from_slice::<serde_json::Value>(body)
        .ok()
        .and_then(|v| v["error"]["code"].as_str().map(|c| c == "gone"))
        .unwrap_or(false)
}
