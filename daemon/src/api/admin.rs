//! Owner: F. The admin API, `/v1/...` (plan: Contracts). Auth on every route
//! ([`admin_auth`]): the Unix socket is `Principal::Local`; TLS needs a bearer token checked
//! by `auth::verify_bearer` and `auth::authorize` (a join token may only call
//! `POST /v1/join`). Every write is one or more commands through `RaftHandle::propose`,
//! with the request's `Idempotency-Key` in the entry. Secret values are sealed with the data
//! key before they are proposed and are never echoed, logged or put in an event.

use super::ApiContext;
use super::admission;
use super::http::{
    self, ApiError, ApiResult, Caller, ConnInfo, derived_key, flag, if_match, ok, page_request,
    parse_body, query_map,
};
use super::pagination::Pagination;
use super::peer::PeerMachine;
use super::role_route;
use crate::auth::roles::{Collection, Grants};
use crate::auth::{Access, Principal, Role as AuthRole};
use crate::error::Error;
use crate::state::{CellView, ResourceRow, StateReader};
use crate::types::*;
use axum::Router;
use axum::body::{Body, Bytes};
use axum::extract::{ConnectInfo, DefaultBodyLimit, FromRequest, Path, State};
use axum::http::{HeaderMap, HeaderValue, Method, Request, Response, StatusCode, header};
use axum::middleware::Next;
use axum::response::IntoResponse;
use axum::routing::{get, post};
use serde_json::{Value, json};
use std::collections::{BTreeMap, HashMap};
#[cfg(feature = "integration-faults")]
use std::sync::atomic::{AtomicUsize, Ordering};

// ───────────────────────────── routes ─────────────────────────────

pub fn routes(ctx: ApiContext) -> Router {
    let mut r: Router<ApiContext> = Router::new()
        .route("/v1/status", get(status))
        .route("/v1/cluster/cron-replay", get(cron_replay_status))
        .route(
            "/v1/cluster/cron-replay:activate",
            post(cron_replay_activate),
        )
        .route("/v1/cluster/webhook-protocol", get(webhook_protocol_status))
        .route(
            "/v1/cluster/webhook-protocol:activate",
            post(webhook_protocol_activate),
        )
        .route("/v1/resources", get(resources))
        .route("/v1/metrics", get(metrics))
        .route("/v1/cells/{name}/{view}", get(cell_read))
        .route("/v1/join", post(join))
        .route("/v1/blueprint", get(blueprint_get).put(blueprint_put))
        .route("/v1/blueprint/plan", post(blueprint_plan))
        .route("/v1/blueprint/diff/{rev}", get(blueprint_diff))
        .route("/v1/blueprint/rollback", post(blueprint_rollback))
        .route("/v1/blueprint/history", get(blueprint_history))
        .route("/v1/machines", get(machines_list).post(machines_create))
        .route(
            "/v1/machines/{id}",
            get(machine_get).post(machine_action).delete(machine_delete),
        )
        .route("/v1/secrets", get(secrets_list).post(secrets_create))
        .route(
            "/v1/secrets/{name}",
            get(secret_get).put(secret_put).delete(secret_delete),
        )
        .route("/v1/tokens", get(tokens_list).post(tokens_create))
        .route("/v1/tokens/{id}", get(token_get).delete(token_delete))
        .route("/v1/webhooks", get(webhooks_list).post(webhooks_create))
        .route(
            "/v1/webhooks/{name}",
            get(webhook_get)
                .put(webhook_put)
                .delete(webhook_delete)
                .post(webhook_action),
        )
        .route("/v1/webhooks/{name}/deliveries", get(webhook_deliveries))
        .route("/v1/events", get(events))
        .route("/v1/apps/{app}/job-runs", get(app_job_runs))
        .route("/v1/volumes", get(volumes_list))
        .route("/v1/networks", get(networks).post(networks))
        .route(
            "/v1/networks/{name}",
            get(networks).put(networks).delete(networks),
        )
        .route("/v1/apps/{app}/{kind}", get(child_list).post(child_create))
        .route(
            "/v1/apps/{app}/{kind}/{name}",
            get(child_get)
                .put(child_put)
                .delete(child_delete)
                .post(child_action),
        )
        .route("/v1/blueprint/history/{rev}", get(blueprint_revision))
        .route("/v1/images:resolve", post(image_resolve))
        .route("/v1/autoscaling/requests", get(capacity_requests_list))
        .route(
            "/v1/autoscaling/requests/{id}",
            get(capacity_request_get).post(capacity_request_action),
        )
        .route(
            "/v1/apps/{app}/{kind}/{name}/{sub}",
            get(child_sub).post(child_sub_post),
        )
        .route(
            "/v1/apps/{app}/{kind}/{name}/{sub}/{n}",
            post(instance_action),
        )
        .route(
            "/v1/apps/{app}/{kind}/{name}/{sub}/{n}/{op}",
            get(instance_logs).post(instance_exec),
        )
        .route("/v1/local/status", get(local_status))
        .route("/v1/local/init", post(local_init))
        .route("/v1/local/join", post(local_join))
        .route("/v1/local/backup", post(local_backup))
        .route(
            "/v1/local/webhooks",
            get(webhooks_list).post(webhooks_create),
        )
        .route(
            "/v1/local/webhooks/{name}",
            get(webhook_get)
                .put(webhook_put)
                .delete(webhook_delete)
                .post(webhook_action),
        )
        .route(
            "/v1/local/webhooks/{name}/deliveries",
            get(webhook_deliveries),
        )
        .route("/v1/backup", get(backup_download))
        .route("/v1/restore-authority", get(restore_authority));

    for (seg, kind) in TOP_KINDS {
        let kind = *kind;
        r = r
            .route(
                &format!("/v1/{seg}"),
                get(move |s: State<ApiContext>, q: Req| top_list(s, kind, q))
                    .post(move |s: State<ApiContext>, q: Req| top_create(s, kind, q)),
            )
            .route(
                &format!("/v1/{seg}/{{name}}"),
                get(move |s: State<ApiContext>, p: Path<String>, q: Req| top_get(s, kind, p, q))
                    .put(move |s: State<ApiContext>, p: Path<String>, q: Req| {
                        top_put(s, kind, p, q)
                    })
                    .delete(move |s: State<ApiContext>, p: Path<String>, q: Req| {
                        top_delete(s, kind, p, q)
                    })
                    .post(move |s: State<ApiContext>, p: Path<String>, q: Req| {
                        top_action(s, kind, p, q)
                    }),
            );
    }

    r.route_layer(axum::middleware::from_fn_with_state(
        ctx.clone(),
        admin_auth,
    ))
    .layer(DefaultBodyLimit::max(http::ADMIN_BODY_LIMIT))
    .with_state(ctx)
}

/// Top-level resources served by the generic path. `webhooks` has its own handlers (daemon
/// scope); `machines`, `secrets` and `tokens` are not blueprint resources.
const TOP_KINDS: &[(&str, Kind)] = &[
    ("cells", Kind::Cell),
    ("apps", Kind::App),
    ("registries", Kind::Registry),
    ("connections", Kind::Connection),
    ("autoscaling", Kind::Autoscaling),
    ("roles", Kind::Role),
];

fn child_kind(seg: &str) -> crate::Result<Kind> {
    Ok(match seg {
        "pods" => Kind::Pod,
        "jobs" => Kind::Job,
        "crons" => Kind::Cron,
        "routes" => Kind::Route,
        "volumes" => Kind::Volume,
        _ => return Err(Error::not_found(format!("no resource collection {seg:?}"))),
    })
}

// ───────────────────────────── auth middleware ─────────────────────────────

const KEEPALIVE: std::time::Duration = std::time::Duration::from_secs(15);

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

async fn admin_auth(
    State(ctx): State<ApiContext>,
    req: Request<Body>,
    next: Next,
) -> Response<Body> {
    match authenticate(&ctx, req).await {
        Ok(Ok(req)) => next.run(req).await,
        Ok(Err(relayed)) => relayed,
        Err(e) => ApiError(e).into_response(),
    }
}

/// `Ok(Ok(req))`: serve here with a [`Caller`]; `Ok(Err(resp))`: relayed from a voter.
async fn authenticate(
    ctx: &ApiContext,
    mut req: Request<Body>,
) -> crate::Result<std::result::Result<Request<Body>, Response<Body>>> {
    let conn = req
        .extensions()
        .get::<ConnectInfo<ConnInfo>>()
        .map(|c| c.0.clone());
    let forwarded = req.extensions().get::<PeerMachine>().is_some();
    let local = !forwarded && conn.as_ref().is_some_and(|c| c.is_local_socket());
    let path = req.uri().path().to_string();
    let bearer = http::bearer(req.headers())?;

    if path.starts_with("/v1/local/") {
        if !local {
            return Err(Error::forbidden("only on the local Unix socket"));
        }
        req.extensions_mut().insert(Caller(Principal::Local));
        if path.starts_with("/v1/local/webhooks") {
            req.extensions_mut().insert(DaemonScope);
        }
        return Ok(Ok(req));
    }
    if path == "/v1/events"
        && query_map(req.uri().query())
            .get("scope")
            .is_some_and(|scope| scope == "daemon")
    {
        if !local {
            return Err(Error::forbidden(
                "daemon events are read on the local socket",
            ));
        }
        req.extensions_mut().insert(Caller(Principal::Local));
        return Ok(Ok(req));
    }
    // Daemon-scope webhooks live in this daemon's local.db: served here, never forwarded.
    if local && path.starts_with("/v1/webhooks") {
        let (parts, body) = req.into_parts();
        let bytes = http::read_body(body, http::ADMIN_BODY_LIMIT).await?;
        let q = query_map(parts.uri.query());
        let daemon = q.get("scope").is_some_and(|s| s == "daemon")
            || serde_json::from_slice::<Value>(&bytes)
                .ok()
                .and_then(|v| {
                    v.get("scope")
                        .and_then(|s| s.as_str())
                        .map(|s| s == "daemon")
                })
                .unwrap_or(false)
            || (parts.method != Method::POST || path != "/v1/webhooks")
                && daemon_webhook_named(ctx, &path);
        req = Request::from_parts(parts, Body::from(bytes));
        if daemon || ctx.cluster.is_none() {
            req.extensions_mut().insert(Caller(Principal::Local));
            req.extensions_mut().insert(DaemonScope);
            return Ok(Ok(req));
        }
    }
    let Some(cluster) = &ctx.cluster else {
        return Err(Error::unavailable(
            "this daemon is not initialised: run `nca init` or `nca join`",
        ));
    };
    if !cluster.identity.control_plane() {
        return Err(Error::forbidden(
            "cluster administration requires a control-plane endpoint",
        ));
    }
    if cluster.group_state().is_none() {
        // A trusted controller outside the serving group can relay an authenticated request.
        if forwarded {
            return Err(Error::unavailable("this machine is not a voter"));
        }
        if bearer.is_none() {
            return Err(Error::unauthenticated("a bearer token is required"));
        }
        return Ok(Err(relay_to_voter(ctx, cluster, req).await?));
    }
    let state = cluster
        .state
        .as_ref()
        .ok_or_else(|| Error::unavailable("no state"))?;
    if path == "/v1/join" {
        // The join handler checks and charges the token itself (rule "Join": a retry with
        // an expired or used-up token still gets its identity back).
        if bearer.is_none() {
            return Err(Error::unauthenticated("a join token is required"));
        }
        req.extensions_mut().insert(Caller(Principal::Token {
            id: TokenId("join".into()),
            role: AuthRole::Join,
        }));
        return Ok(Ok(req));
    }
    let principal = match bearer.as_deref() {
        Some(b) => crate::auth::verify_admin_bearer(state, &cluster.identity.keys.ca, b, now_ms())?,
        None if local => Principal::Local,
        None => return Err(Error::unauthenticated("a bearer token is required")),
    };
    if matches!(
        &principal,
        Principal::Token {
            role: AuthRole::Custom(_),
            ..
        }
    ) {
        static ROLE_READS: tokio::sync::Semaphore = tokio::sync::Semaphore::const_new(8);
        let current = voter(ctx)?;
        current.raft.read_barrier().await?;
        let state = current.state.clone();
        let bearer = bearer.ok_or_else(|| Error::unauthenticated("a bearer token is required"))?;
        let (principal, grants) = http::blocking_read(&ROLE_READS, move || {
            crate::auth::verify_custom_bearer(&state, &bearer, now_ms())
        })
        .await?;
        role_route::operation(&req)?.check(&grants)?;
        req.extensions_mut().insert(grants);
        req.extensions_mut().insert(Caller(principal));
        return Ok(Ok(req));
    }
    let read_only =
        matches!(*req.method(), Method::GET | Method::HEAD) || path == "/v1/blueprint/plan";
    let access = if read_only {
        Access::Read
    } else {
        Access::Write
    };
    crate::auth::authorize(&principal, access)?;
    req.extensions_mut().insert(Caller(principal));
    Ok(Ok(req))
}

#[derive(Clone, Copy, Debug)]
struct DaemonScope;

fn daemon_webhook_named(ctx: &ApiContext, path: &str) -> bool {
    let name = path
        .trim_start_matches("/v1/webhooks/")
        .split(['/', ':'])
        .next()
        .unwrap_or("");
    !name.is_empty()
        && path.starts_with("/v1/webhooks/")
        && crate::webhooks::daemon_get(&ctx.local, name)
            .ok()
            .flatten()
            .is_some()
}

/// Voters a member may relay to: `local.db` identity key `voters`, JSON list of addresses.
fn voter_addrs(ctx: &ApiContext) -> Vec<std::net::SocketAddr> {
    ctx.local
        .get("voters")
        .ok()
        .flatten()
        .and_then(|b| serde_json::from_slice(&b).ok())
        .unwrap_or_default()
}

async fn relay_to_voter(
    ctx: &ApiContext,
    cluster: &crate::NodeCluster,
    req: Request<Body>,
) -> crate::Result<Response<Body>> {
    let relay = cluster
        .raft
        .as_ref()
        .ok_or_else(|| Error::unavailable("this machine runs no Raft instance"))?;
    let voters = relay.admin_relays(voter_addrs(ctx))?;
    let (parts, body) = req.into_parts();
    let body = http::read_body(body, http::ADMIN_BODY_LIMIT).await?;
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
async fn forward_to(
    ctx: &ApiContext,
    cluster: &crate::NodeCluster,
    addr: std::net::SocketAddr,
    method: &Method,
    path_and_query: &str,
    headers: &HeaderMap,
    body: Bytes,
) -> crate::Result<Response<Body>> {
    let uri = format!("/peer/v1/admin{path_and_query}");
    let timeout = ctx.cfg.propose_timeout + ctx.cfg.view_poll_timeout;
    if !is_stream(path_and_query) {
        if let Some(raft) = cluster.raft.as_ref() {
            return relay_pooled(raft, addr, method, &uri, headers, body, timeout).await;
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
fn is_stream(path_and_query: &str) -> bool {
    let (path, query) = path_and_query
        .split_once('?')
        .unwrap_or((path_and_query, ""));
    path.ends_with("/logs")
        || path.starts_with("/v1/backup")
        || query
            .split('&')
            .any(|kv| kv.split('=').next() == Some("follow"))
}

/// [`forward_to`] over this daemon's keep-alive peer connections: a member relaying admin
/// requests does not pay a mutual-TLS handshake per request. The voter's answer (status,
/// content type, entity tag, body) is passed on as it is. A request that was never sent is
/// `unavailable` (the caller may try another voter); a write sent and not answered is
/// `unknown_outcome`, never retried.
async fn relay_pooled(
    raft: &crate::raft::RaftHandle,
    addr: std::net::SocketAddr,
    method: &Method,
    uri: &str,
    headers: &HeaderMap,
    body: Bytes,
    timeout: std::time::Duration,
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

// ───────────────────────────── request extractor ─────────────────────────────

/// One admin request: caller, headers, query and the whole body (size-limited).
pub struct Req {
    pub caller: Caller,
    pub method: Method,
    pub path: String,
    pub headers: HeaderMap,
    pub q: HashMap<String, String>,
    pub body: Bytes,
    daemon_scope: bool,
    role_grants: Option<Grants>,
}

impl FromRequest<ApiContext> for Req {
    type Rejection = ApiError;
    async fn from_request(req: Request<Body>, _s: &ApiContext) -> Result<Self, ApiError> {
        let (parts, body) = req.into_parts();
        let caller = parts
            .extensions
            .get::<Caller>()
            .cloned()
            .ok_or_else(|| Error::unauthenticated("no caller"))?;
        let daemon_scope = parts.extensions.get::<DaemonScope>().is_some();
        let role_grants = parts.extensions.get::<Grants>().cloned();
        let body = http::read_body(body, http::ADMIN_BODY_LIMIT).await?;
        Ok(Req {
            caller,
            method: parts.method,
            path: parts.uri.path().to_string(),
            q: query_map(parts.uri.query()),
            headers: parts.headers,
            body,
            daemon_scope,
            role_grants,
        })
    }
}

impl Req {
    fn key(&self) -> crate::Result<Option<IdempotencyKey>> {
        http::idempotency_key(
            &self.headers,
            &self.caller.token_id(),
            &self.method,
            &self.path,
            &self.body,
        )
    }
    fn json<T: serde::de::DeserializeOwned>(&self) -> crate::Result<T> {
        parse_body(&self.body)
    }
    /// The body as JSON, or `{}` when empty.
    fn json_or_empty(&self) -> crate::Result<Value> {
        if self.body.iter().all(|b| b.is_ascii_whitespace()) {
            Ok(json!({}))
        } else {
            parse_body(&self.body)
        }
    }
}

// ───────────────────────────── shared helpers ─────────────────────────────

struct Voter<'a> {
    cluster: &'a crate::NodeCluster,
    state: &'a StateReader,
    raft: &'a crate::raft::RaftHandle,
}

fn voter(ctx: &ApiContext) -> crate::Result<Voter<'_>> {
    let cluster = ctx
        .cluster
        .as_ref()
        .ok_or_else(|| Error::unavailable("this daemon is not initialised"))?;
    match (cluster.group_state(), &cluster.raft) {
        (Some(state), Some(raft)) => Ok(Voter {
            cluster,
            state,
            raft,
        }),
        _ => Err(Error::unavailable("this machine is not a voter")),
    }
}

/// Proposes one command; a command `apply` rejected comes back as its error.
async fn propose(
    v: &Voter<'_>,
    command: Command,
    key: Option<IdempotencyKey>,
) -> crate::Result<Value> {
    let outcome = v.raft.propose(command, key).await??;
    outcome_json(outcome)
}

fn outcome_json(o: Outcome) -> crate::Result<Value> {
    Ok(outcome_parts(o)?.0)
}

fn outcome_parts(o: Outcome) -> crate::Result<(Value, Option<u64>)> {
    let mut body = match o {
        Outcome::Replayed { response } => {
            // The stored response of the first commit of this key.
            if let Some(e) = response.get("Err") {
                let e: Error = serde_json::from_value(e.clone())
                    .unwrap_or_else(|_| Error::conflict("replayed request failed"));
                return Err(e);
            }
            if let Some(o) = response.get("Ok") {
                o.clone()
            } else {
                response
            }
        }
        o => serde_json::to_value(o).map_err(Error::internal)?,
    };
    let response_type = body.get("type").and_then(Value::as_str);
    if response_type == Some("resource_deleted") {
        let version = body.get("resource_version").and_then(Value::as_u64);
        let result = match body.get("revision").and_then(Value::as_u64) {
            Some(revision) => json!({"type": "revision", "revision": revision}),
            None => json!({"type": "done"}),
        };
        return Ok((result, version));
    }
    let resource_version = if response_type == Some("revision") {
        body.as_object_mut()
            .and_then(|object| object.remove("resource_version"))
            .and_then(|version| version.as_u64())
    } else {
        None
    };
    Ok((body, resource_version))
}

async fn propose_resource_write(
    v: &Voter<'_>,
    command: Command,
    key: Option<IdempotencyKey>,
) -> crate::Result<(Value, Option<u64>)> {
    outcome_parts(v.raft.propose(command, key).await??)
}

fn resource_write_response(body: &Value, version: Option<u64>) -> ApiResult {
    let mut response = ok(body)?;
    if let Some(value) =
        version.and_then(|version| HeaderValue::from_str(&format!("\"{version}\"")).ok())
    {
        response.headers_mut().insert(header::ETAG, value);
    }
    Ok(response)
}

fn pagination(
    ctx: &ApiContext,
    v: &Voter<'_>,
    r: &Req,
    scope: impl serde::Serialize,
) -> crate::Result<Pagination> {
    Pagination::new(
        v.cluster.identity.keys.vault_key()?,
        "cluster",
        v.cluster.identity.cluster,
        v.raft.pagination_epoch(),
        scope,
        page_request(&ctx.cfg, &r.q)?,
    )
}

fn local_pagination(
    ctx: &ApiContext,
    r: &Req,
    scope: impl serde::Serialize,
) -> crate::Result<Pagination> {
    let request = page_request(&ctx.cfg, &r.q)?;
    let identity = crate::cluster::install_id(&ctx.local)?;
    let key = {
        use rusqlite::OptionalExtension;
        const KEY: &str = "admin_pagination_local_key";
        let conn = ctx
            .local
            .conn
            .lock()
            .map_err(|_| Error::internal("local.db lock poisoned"))?;
        let existing: Option<Vec<u8>> = conn
            .query_row("SELECT value FROM identity WHERE key = ?1", [KEY], |r| {
                r.get(0)
            })
            .optional()?;
        match existing {
            Some(bytes) => crate::auth::DataKey(
                bytes
                    .try_into()
                    .map_err(|_| Error::internal("invalid local pagination key"))?,
            ),
            None => {
                let key = crate::auth::DataKey::generate();
                conn.execute(
                    "INSERT INTO identity (key, value) VALUES (?1, ?2)",
                    rusqlite::params![KEY, &key.0[..]],
                )?;
                key
            }
        }
    };
    Pagination::new(&key, "daemon", identity, 0, scope, request)
}

fn page_response<T: serde::Serialize>(
    pagination: &Pagination,
    items: T,
    next_page_token: Option<String>,
) -> ApiResult {
    let next = pagination.next_token(next_page_token)?;
    ok(&json!({"items": items, "next_page_token": next}))
}

fn split_action(seg: &str) -> (&str, Option<&str>) {
    match seg.rsplit_once(':') {
        Some((n, a)) => (n, Some(a)),
        None => (seg, None),
    }
}

/// Validate name admission at the API boundary. Replicated application keeps its
/// original grammar so replay, snapshots and backups retain existing resource names.
fn check_name(name: &str) -> crate::Result<()> {
    let ok = name.len() <= 63
        && name.as_bytes().first().is_some_and(u8::is_ascii_lowercase)
        && name
            .bytes()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
        && !name.ends_with('-');
    if ok {
        Ok(())
    } else {
        Err(Error::invalid(format!(
            "bad name {name:?}: 1–63 lower-case letters, digits and '-', starting with a letter and ending with a letter or digit"
        )))
    }
}

fn check_env_lengths(env: &Env) -> crate::Result<()> {
    // Linux limits each execve string. The separator and terminating NUL count.
    const ENTRY_BYTES: usize = 131_072;
    for (name, value) in env {
        if name.len() + value.len() + 2 > ENTRY_BYTES {
            return Err(Error::invalid(format!(
                "environment entry {name:?} exceeds {ENTRY_BYTES} bytes including separator and terminator"
            )));
        }
    }
    Ok(())
}

fn check_pod_spec_bounds(pod: &Pod) -> crate::Result<()> {
    // Admission also limits names of future ordinals requested by this policy.
    let replicas = pod
        .autoscaling
        .as_ref()
        .map_or(pod.replicas, |policy| pod.replicas.max(policy.max_replicas));
    check_replica_names(&pod.name, replicas)?;
    check_env_lengths(&pod.env)
}

/// Validates a resource spec and normalises it into the stored form. Returns its name.
fn validate_spec(
    kind: Kind,
    app: Option<&str>,
    path_name: Option<&str>,
    spec: Value,
) -> crate::Result<(String, Value)> {
    fn named(n: &mut String, path_name: Option<&str>) -> crate::Result<()> {
        match path_name {
            Some(p) if n.is_empty() => *n = p.to_string(),
            Some(p) if n != p => {
                return Err(Error::invalid(format!(
                    "the body names {n:?} but the path names {p:?}"
                )));
            }
            _ => {}
        }
        Ok(())
    }
    macro_rules! typed {
        ($t:ty, $fix:expr) => {{
            let mut s: $t = serde_json::from_value(spec)
                .map_err(|e| Error::invalid(format!("{} spec: {e}", kind.as_str())))?;
            named(&mut s.name, path_name)?;
            check_name(&s.name)?;
            $fix(&mut s)?;
            let name = s.name.clone();
            (name, serde_json::to_value(&s).map_err(Error::internal)?)
        }};
    }
    fn none<T>(_: &mut T) -> crate::Result<()> {
        Ok(())
    }
    admission::resource(kind, path_name, &spec)?;
    let out = match kind {
        Kind::Cell => typed!(Cell, none),
        Kind::App => typed!(App, |a: &mut App| -> crate::Result<()> {
            check_env_lengths(&a.env)?;
            a.stopped = false;
            Ok(())
        }),
        Kind::Pod => typed!(Pod, |p: &mut Pod| -> crate::Result<()> {
            if p.image.trim().is_empty() {
                return Err(Error::invalid("pod image is required"));
            }
            if p.replicas > 100_000 {
                return Err(Error::invalid("replicas too large"));
            }
            check_pod_spec_bounds(p)?;
            p.stopped = false;
            Ok(())
        }),
        Kind::Registry => typed!(Registry, |r: &mut Registry| -> crate::Result<()> {
            if r.url.trim().is_empty() {
                return Err(Error::invalid("registry url is required"));
            }
            Ok(())
        }),
        Kind::Route => typed!(Route, |r: &mut Route| -> crate::Result<()> {
            r.app = None;
            if r.domain.is_empty() || r.target.is_empty() {
                return Err(Error::invalid("route domain and target are required"));
            }
            Ok(())
        }),
        Kind::Volume => typed!(Volume, |v: &mut Volume| -> crate::Result<()> {
            v.app = None;
            if let Some(s) = &v.size {
                parse_bytes(s)?;
            }
            Ok(())
        }),
        Kind::Job => typed!(Job, |j: &mut Job| -> crate::Result<()> {
            j.app = None;
            if j.image.trim().is_empty() {
                return Err(Error::invalid("job image is required"));
            }
            if let Some(t) = &j.timeout {
                parse_duration(t)?;
            }
            check_env_lengths(&j.env)
        }),
        Kind::Cron => typed!(Cron, |c: &mut Cron| -> crate::Result<()> {
            c.app = None;
            if c.schedule.trim().is_empty() || c.job.is_empty() {
                return Err(Error::invalid("cron schedule and job are required"));
            }
            Ok(())
        }),
        Kind::Webhook => typed!(Webhook, |w: &mut Webhook| -> crate::Result<()> {
            check_webhook(w)
        }),
        Kind::Autoscaling => typed!(MachineAutoscaling, none),
        Kind::Role => typed!(AuthRoleSpec, |role: &mut AuthRoleSpec| {
            Grants::parse(&role.permissions).map(|_| ())
        }),
        Kind::Connection => {
            let mut c: Connection = serde_json::from_value(spec)
                .map_err(|e| Error::invalid(format!("connection spec: {e}")))?;
            if c.source.is_empty() || c.target.is_empty() {
                return Err(Error::invalid("connection source and target are required"));
            }
            let name = c
                .name
                .clone()
                .unwrap_or_else(|| format!("{}->{}", c.source, c.target));
            if let Some(p) = path_name {
                if p != name {
                    return Err(Error::invalid(
                        "the body and the path name different connections",
                    ));
                }
            }
            if name.len() > 300 || name.chars().any(|ch| ch.is_control() || ch.is_whitespace()) {
                return Err(Error::invalid("bad connection name"));
            }
            c.name = Some(name.clone());
            (name, serde_json::to_value(&c).map_err(Error::internal)?)
        }
        Kind::Cluster => return Err(Error::forbidden("cluster settings are written by nca init")),
    };
    let _ = app;
    Ok(out)
}

type AuthRoleSpec = crate::types::Role;

pub fn check_webhook(w: &mut Webhook) -> crate::Result<()> {
    let uri: axum::http::Uri = w
        .url
        .parse()
        .map_err(|_| Error::invalid("webhook url is not a URL"))?;
    if !matches!(uri.scheme_str(), Some("http") | Some("https")) || uri.host().is_none() {
        return Err(Error::invalid(
            "webhook url must be http:// or https:// with a host",
        ));
    }
    for e in &w.events {
        // A retained legacy event can have a type outside this build's
        // catalog. Its migrated exact filter must remain editable.
        let exact_cluster_type = w.scope == WebhookScope::Cluster
            && e.contains('.')
            && e.split('.').all(|part| {
                !part.is_empty()
                    && part
                        .bytes()
                        .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-'))
            });
        let known = event_type::ALL.contains(&e.as_str())
            || e.strip_suffix(".*").is_some_and(|s| {
                event_type::ALL
                    .iter()
                    .any(|t| t.starts_with(&format!("{s}.")))
            })
            || e == "*"
            || exact_cluster_type;
        if !known {
            return Err(Error::invalid(format!("unknown event type {e:?}")));
        }
    }
    Ok(())
}

/// An app with nested children is written as one entry: the app row and each child row it
/// carries (`PutResource` of an app flattens its children), nothing else. It never writes
/// back the rest of a blueprint read before the commit (rule "Imperative changes": a scale
/// of another pod committed in between stays), and it checks the app's version when the
/// caller sent `If-Match`.
async fn put_app_with_children(
    v: &Voter<'_>,
    app: App,
    expected_version: Option<u64>,
    observed_at: Option<LogIndex>,
    key: Option<IdempotencyKey>,
) -> crate::Result<(Value, Option<u64>)> {
    let name = app.name.clone();
    let spec = serde_json::to_value(&app).map_err(Error::internal)?;
    propose_resource_write(
        v,
        Command::PutResource {
            kind: Kind::App,
            app: None,
            name,
            spec,
            expected_version,
            observed_at,
        },
        key,
    )
    .await
}

/// A resource as the API shows it. `version` is the row's `ETag`: the value a conditional
/// write sends back in `If-Match` (rule "Imperative changes"); `generation` is the rollout
/// counter and moves only when new containers are needed.
fn row_json(r: &ResourceRow) -> Value {
    json!({
        "kind": r.kind, "app": r.app, "name": r.name,
        "generation": r.generation, "version": r.version, "spec": r.spec,
    })
}

/// One resource, with its version as the `ETag` header.
fn row_response(r: &ResourceRow) -> ApiResult {
    let mut resp = ok(&row_json(r))?;
    if let Ok(v) = HeaderValue::from_str(&format!("\"{}\"", r.version)) {
        resp.headers_mut().insert(header::ETAG, v);
    }
    Ok(resp)
}

// ───────────────────────────── cluster ─────────────────────────────

async fn status(State(ctx): State<ApiContext>, _r: Req) -> ApiResult {
    let v = voter(&ctx)?;
    let snap = v.state.snapshot()?;
    let settings = snap
        .settings
        .clone()
        .ok_or_else(|| Error::unavailable("cluster settings not committed yet"))?;
    let body = super::ClusterStatus {
        id: settings.id,
        name: settings.name,
        revision: snap.revision,
        leader: v.raft.leader().map(|l| l.id),
        voters: v.raft.membership().voters,
        machines: snap.machines.len() as u64,
        pods: snap.pods.len() as u64,
        instances: snap.allocations.len() as u64,
    };
    ok(&body)
}

fn add(a: &mut Quantity, b: &Quantity) {
    a.cpu_milli = a.cpu_milli.saturating_add(b.cpu_milli);
    a.memory_bytes = a.memory_bytes.saturating_add(b.memory_bytes);
    a.disk_bytes = a.disk_bytes.saturating_add(b.disk_bytes);
    a.gpu = a.gpu.saturating_add(b.gpu);
}

fn available(allocatable: &Quantity, allocated: &Quantity) -> Quantity {
    Quantity {
        cpu_milli: allocatable.cpu_milli.saturating_sub(allocated.cpu_milli),
        memory_bytes: allocatable
            .memory_bytes
            .saturating_sub(allocated.memory_bytes),
        disk_bytes: allocatable.disk_bytes.saturating_sub(allocated.disk_bytes),
        gpu: allocatable.gpu.saturating_sub(allocated.gpu),
    }
}

fn allocated(allocations: &[AllocationRecord]) -> Quantity {
    let mut total = Quantity::default();
    for allocation in allocations {
        total.cpu_milli = total.cpu_milli.saturating_add(allocation.cpu_milli);
        total.memory_bytes = total.memory_bytes.saturating_add(allocation.memory_bytes);
    }
    total
}

fn cell_resources(view: &CellView) -> super::ClusterResources {
    let mut total = super::ClusterResources::default();
    for machine in &view.machines {
        let held = allocated(&view.allocations[&machine.id]);
        add(&mut total.capacity, &machine.info.capacity);
        add(&mut total.allocatable, &machine.info.allocatable);
        add(&mut total.allocated, &held);
        add(
            &mut total.available,
            &available(&machine.info.allocatable, &held),
        );
    }
    total
}

fn require_cell_reads(r: &Req, collections: &[Collection]) -> crate::Result<()> {
    if let Some(grants) = &r.role_grants {
        grants.require(Collection::Cells, Access::Read)?;
        for collection in collections {
            grants.require(*collection, Access::Read)?;
        }
    }
    Ok(())
}

fn cell_resource_list(
    ctx: &ApiContext,
    v: &Voter<'_>,
    r: &Req,
    name: &str,
    kind: Kind,
) -> ApiResult {
    let (page, result) = v.state.cell_resource_page(name, kind, |version| {
        let page = pagination(ctx, v, r, ("cell", name, version, kind))?;
        let request = page.request.clone();
        Ok((page, request))
    })?;
    page_response(
        &page,
        result.items.iter().map(row_json).collect::<Vec<_>>(),
        result.next_page_token,
    )
}

async fn cell_read(
    State(ctx): State<ApiContext>,
    Path((name, view)): Path<(String, String)>,
    r: Req,
) -> ApiResult {
    let v = voter(&ctx)?;
    match view.as_str() {
        "apps" => return cell_resource_list(&ctx, &v, &r, &name, Kind::App),
        "pods" => return cell_resource_list(&ctx, &v, &r, &name, Kind::Pod),
        "metrics" => return metrics_response(&ctx, &v, &r, Some(&name)),
        "status" | "resources" => (),
        _ => return Err(Error::not_found("no such cell view").into()),
    }
    let snapshot = v.state.cell_view(&name)?;
    match view.as_str() {
        "resources" => ok(&cell_resources(&snapshot)),
        _ => {
            let mut status = row_json(&snapshot.cell);
            let resources =
                serde_json::to_value(cell_resources(&snapshot)).map_err(Error::internal)?;
            let object = status.as_object_mut().expect("resource row is an object");
            object.extend(
                resources
                    .as_object()
                    .expect("resource totals are an object")
                    .clone(),
            );
            object.insert(
                "machines".into(),
                json!(snapshot.machines.iter().map(|m| m.id).collect::<Vec<_>>()),
            );
            object.insert("apps".into(), json!(snapshot.apps));
            object.insert(
                "pods".into(),
                json!(
                    snapshot
                        .pods
                        .iter()
                        .map(|(app, name)| json!({"app":app,"name":name}))
                        .collect::<Vec<_>>()
                ),
            );
            ok(&status)
        }
    }
}

async fn resources(State(ctx): State<ApiContext>, r: Req) -> ApiResult {
    let v = voter(&ctx)?;
    if let Some(cell) = r.q.get("cell") {
        require_cell_reads(&r, &[Collection::Machines])?;
        return ok(&cell_resources(&v.state.cell_view(cell)?));
    }
    let snap = v.state.snapshot()?;
    let mut out = super::ClusterResources::default();
    for m in &snap.machines {
        add(&mut out.capacity, &m.info.capacity);
        add(&mut out.allocatable, &m.info.allocatable);
    }
    for a in &snap.allocations {
        add(
            &mut out.allocated,
            &Quantity {
                cpu_milli: a.cpu_milli,
                memory_bytes: a.memory_bytes,
                disk_bytes: 0,
                gpu: 0,
            },
        );
    }
    out.available = Quantity {
        cpu_milli: out
            .allocatable
            .cpu_milli
            .saturating_sub(out.allocated.cpu_milli),
        memory_bytes: out
            .allocatable
            .memory_bytes
            .saturating_sub(out.allocated.memory_bytes),
        disk_bytes: out
            .allocatable
            .disk_bytes
            .saturating_sub(out.allocated.disk_bytes),
        gpu: out.allocatable.gpu.saturating_sub(out.allocated.gpu),
    };
    ok(&out)
}

async fn metrics(State(ctx): State<ApiContext>, r: Req) -> ApiResult {
    let v = voter(&ctx)?;
    let cell = r.q.get("cell").map(String::as_str);
    if cell.is_some() {
        require_cell_reads(&r, &[Collection::Machines, Collection::Pods])?;
    }
    metrics_response(&ctx, &v, &r, cell)
}

fn metrics_response(ctx: &ApiContext, v: &Voter<'_>, r: &Req, cell: Option<&str>) -> ApiResult {
    const MAX_AGE_MS: Millis = 60_000;
    let machine =
        r.q.get("machine")
            .map(|id| id.parse::<MachineId>())
            .transpose()?;
    let instance =
        r.q.get("instance")
            .map(|id| id.parse::<InstanceId>())
            .transpose()?;
    let app = r.q.get("app");
    let pod = r.q.get("pod");
    let matches_pod =
        |a: &str, p: &str| app.is_none_or(|app| app == a) && pod.is_none_or(|pod| pod == p);
    let view = v.state.metrics_view(cell)?;
    let now = now_ms();
    let autoscale_age = MAX_AGE_MS
        .min(Millis::try_from(ctx.cfg.autoscale_interval.as_millis()).unwrap_or(Millis::MAX));
    let (usage, custom) = {
        let mut m = ctx
            .metrics
            .lock()
            .map_err(|_| Error::internal("metrics lock poisoned"))?;
        if cell.is_none() {
            // An unapplied allocation can still have a recent sample. Keep it until it
            // expires, so reads cannot evict telemetry that arrived ahead of Raft.
            let gone: Vec<_> = m
                .usage
                .iter()
                .filter(|(i, u)| {
                    !view.active.contains_key(*i) && now.saturating_sub(u.at) > MAX_AGE_MS
                })
                .map(|(i, _)| i.clone())
                .collect();
            for i in &gone {
                m.usage.remove(i);
                m.usage_machines.remove(i);
            }
        }
        let usage: Vec<Value> = m
            .usage
            .iter()
            .filter(|(i, u)| {
                let Some(owners) = view.active.get(*i) else {
                    return false;
                };
                let origin = m.usage_machines.get(*i);
                let max_age = if view
                    .autoscaled
                    .get(&i.app)
                    .is_some_and(|pods| pods.contains(&i.pod))
                {
                    autoscale_age
                } else {
                    MAX_AGE_MS
                };
                matches_pod(&i.app, &i.pod)
                    && instance.as_ref().is_none_or(|id| id == *i)
                    && machine.is_none_or(|id| origin == Some(&id))
                    && cell.is_none_or(|_| !i.pod.contains('.') && origin.is_some())
                    && origin.is_none_or(|id| owners.contains(id))
                    && now.saturating_sub(u.at) <= max_age
            })
            .map(|(i, u)| json!({"instance": i, "usage": u}))
            .collect();
        // A push describes the whole pod and has no machine or instance identity.
        let custom: Vec<Value> = m
            .custom
            .iter()
            .filter(|((a, p, _), _)| {
                cell.is_none() && machine.is_none() && instance.is_none() && matches_pod(a, p)
            })
            .map(|((a, p, n), (val, at))| json!({"app": a, "pod": p, "name": n, "value": val, "at": at}))
            .collect();
        (usage, custom)
    };
    if cell.is_some() {
        return ok(&json!({"applied": view.applied, "instances": usage, "custom": custom}));
    }
    ok(&json!({
        "applied": view.applied,
        "leader": v.raft.leader().map(|l| l.id),
        "instances": usage,
        "custom": custom,
    }))
}

async fn join(State(ctx): State<ApiContext>, r: Req) -> ApiResult {
    let v = voter(&ctx)?;
    let bearer = http::bearer(&r.headers)?
        .ok_or_else(|| Error::unauthenticated("a join token is required"))?;
    let req: crate::cluster::JoinRequest = r.json()?;
    let resp = crate::cluster::handle_join(v.cluster, &bearer, req).await?;
    ok(&resp)
}

// ───────────────────────────── blueprint ─────────────────────────────

#[derive(serde::Deserialize)]
struct ApplyWrapper {
    blueprint: Blueprint,
    #[serde(default)]
    prune: bool,
    #[serde(default)]
    expected_revision: Option<u64>,
}

/// The body is the blueprint JSON itself (with `?prune=1`), or
/// `{"blueprint": ..., "prune": bool, "expected_revision": n}`. The blueprint passes every
/// document check of [`admission`] (EDGE-010).
fn parse_apply(r: &Req) -> crate::Result<(Blueprint, bool, Option<u64>)> {
    let v: Value = r.json()?;
    let (bp, prune, expected) = if let Some(raw) = v.get("blueprint") {
        let w: ApplyWrapper =
            serde_json::from_value(v.clone()).map_err(|e| Error::invalid(format!("body: {e}")))?;
        let bp: Blueprint = admission::parse(raw, "blueprint")?;
        admission::blueprint(&bp, "blueprint")?;
        (bp, w.prune, w.expected_revision)
    } else {
        let bp: Blueprint = admission::parse(&v, "")?;
        admission::blueprint(&bp, "")?;
        (bp, false, None)
    };
    let prune = prune || flag(&r.q, "prune");
    let expected = if_match(&r.headers)?.or(expected);
    Ok((bp, prune, expected))
}

/// Refuses a write whose result, merged into the committed state, holds a dangling
/// reference, a `depends_on` cycle or a conflicting route claim (EDGE-012, EDGE-013).
async fn admit_rows(
    ctx: &ApiContext,
    v: &Voter<'_>,
    desired: &admission::Rows,
    prune: bool,
) -> crate::Result<()> {
    let (committed, secrets) = v.state.admission_rows()?;
    let after = admission::merged(&committed, desired, prune);
    admission::references(&committed, &after, &secrets)?;
    // EDGE-024: every write that changes a committed volume's size is a resize.
    for ((kind, app, name), spec) in desired {
        if *kind != Kind::Volume {
            continue;
        }
        let Some(before) = committed.get(&(*kind, app.clone(), name.clone())) else {
            continue;
        };
        let size = |spec: &Value| {
            spec.get("size")
                .and_then(Value::as_str)
                .and_then(|s| parse_bytes(s).ok())
        };
        let (Some(new), old) = (size(spec), size(before)) else {
            continue;
        };
        if old == Some(new) {
            continue;
        }
        let Ok(volume) = serde_json::from_value::<Volume>(spec.clone()) else {
            continue;
        };
        volume_fits(ctx, v, app, name, &volume, new).await?;
    }
    Ok(())
}

async fn admit_blueprint(
    ctx: &ApiContext,
    v: &Voter<'_>,
    bp: &Blueprint,
    prune: bool,
) -> crate::Result<()> {
    admit_rows(ctx, v, &crate::state::flatten_blueprint(bp)?, prune).await
}

async fn blueprint_get(State(ctx): State<ApiContext>, _r: Req) -> ApiResult {
    let v = voter(&ctx)?;
    let (rev, bp) = v.state.blueprint()?;
    let mut resp = http::json_response(StatusCode::OK, &bp);
    if let Ok(h) = HeaderValue::from_str(&format!("\"{rev}\"")) {
        resp.headers_mut().insert(header::ETAG, h);
    }
    if let Ok(h) = HeaderValue::from_str(&rev.to_string()) {
        resp.headers_mut().insert("x-nca-revision", h);
    }
    Ok(resp)
}

async fn blueprint_put(State(ctx): State<ApiContext>, r: Req) -> ApiResult {
    let v = voter(&ctx)?;
    let (blueprint, prune, expected_revision) = parse_apply(&r)?;
    admit_blueprint(&ctx, &v, &blueprint, prune).await?;
    let out = propose(
        &v,
        Command::ApplyBlueprint {
            blueprint,
            expected_revision,
            prune,
        },
        r.key()?,
    )
    .await?;
    ok(&out)
}

/// Every resource of a blueprint, keyed `(kind, app, name)`, in its stored form.
fn flatten(bp: &Blueprint) -> crate::Result<BTreeMap<(Kind, String, String), Value>> {
    let mut m = BTreeMap::new();
    let mut put =
        |k: Kind, app: &str, name: String, v: Value| match m.entry((k, app.to_string(), name)) {
            std::collections::btree_map::Entry::Vacant(slot) => {
                slot.insert(v);
                Ok(())
            }
            std::collections::btree_map::Entry::Occupied(slot) => Err(Error::invalid(format!(
                "duplicate {} {:?}",
                k.as_str(),
                slot.key().2
            ))),
        };
    let val = |x: &dyn erased::Ser| x.value();
    for c in &bp.cells {
        put(Kind::Cell, "", c.name.clone(), val(c))?;
    }
    for a in &bp.apps {
        let mut bare = a.clone();
        bare.pods.clear();
        bare.volumes.clear();
        bare.connections.clear();
        bare.routes.clear();
        bare.jobs.clear();
        bare.crons.clear();
        put(Kind::App, "", a.name.clone(), val(&bare))?;
        for p in &a.pods {
            put(Kind::Pod, &a.name, p.name.clone(), val(p))?;
        }
        for x in &a.volumes {
            put(Kind::Volume, &a.name, x.name.clone(), val(x))?;
        }
        for x in &a.routes {
            put(Kind::Route, &a.name, x.name.clone(), val(x))?;
        }
        for x in &a.jobs {
            put(Kind::Job, &a.name, x.name.clone(), val(x))?;
        }
        for x in &a.crons {
            put(Kind::Cron, &a.name, x.name.clone(), val(x))?;
        }
        for c in &a.connections {
            let n = c
                .name
                .clone()
                .unwrap_or_else(|| format!("{}->{}", c.source, c.target));
            put(Kind::Connection, "", n, val(c))?;
        }
    }
    for c in &bp.connections {
        let n = c
            .name
            .clone()
            .unwrap_or_else(|| format!("{}->{}", c.source, c.target));
        put(Kind::Connection, "", n, val(c))?;
    }
    let app_of = |a: &Option<String>| a.clone().unwrap_or_default();
    for x in &bp.routes {
        put(Kind::Route, &app_of(&x.app), x.name.clone(), val(x))?;
    }
    for x in &bp.volumes {
        put(Kind::Volume, &app_of(&x.app), x.name.clone(), val(x))?;
    }
    for x in &bp.jobs {
        put(Kind::Job, &app_of(&x.app), x.name.clone(), val(x))?;
    }
    for x in &bp.crons {
        put(Kind::Cron, &app_of(&x.app), x.name.clone(), val(x))?;
    }
    for x in &bp.registries {
        put(Kind::Registry, "", x.name.clone(), val(x))?;
    }
    for x in &bp.webhooks {
        put(Kind::Webhook, "", x.name.clone(), val(x))?;
    }
    for x in &bp.autoscaling {
        put(Kind::Autoscaling, "", x.name.clone(), val(x))?;
    }
    Ok(m)
}

mod erased {
    pub trait Ser {
        fn value(&self) -> serde_json::Value;
    }
    impl<T: serde::Serialize> Ser for T {
        fn value(&self) -> serde_json::Value {
            serde_json::to_value(self).unwrap_or(serde_json::Value::Null)
        }
    }
}

async fn blueprint_plan(State(ctx): State<ApiContext>, r: Req) -> ApiResult {
    let v = voter(&ctx)?;
    let (bp, prune, _) = parse_apply(&r)?;
    admit_blueprint(&ctx, &v, &bp, prune).await?;
    let (rev, current) = v.state.blueprint()?;
    blueprint_changes(rev, &current, &bp, prune)
}

async fn blueprint_diff(
    State(ctx): State<ApiContext>,
    Path(target): Path<u64>,
    _r: Req,
) -> ApiResult {
    let v = voter(&ctx)?;
    let (revision, current, historical) = v.state.blueprints_for_diff(target)?;
    blueprint_changes(revision, &current, &historical, false)
}

fn blueprint_changes(rev: u64, current: &Blueprint, target: &Blueprint, prune: bool) -> ApiResult {
    let old = flatten(current)?;
    let new = flatten(target)?;
    let mut changes = Vec::new();
    for (k, nv) in &new {
        let name = if k.1.is_empty() {
            k.2.clone()
        } else {
            format!("{}/{}", k.1, k.2)
        };
        match old.get(k) {
            None => changes.push(json!({"action": "create", "kind": k.0, "name": name, "diff": {"after": nv}})),
            Some(ov) if ov != nv => changes.push(
                json!({"action": "update", "kind": k.0, "name": name, "diff": {"before": ov, "after": nv}}),
            ),
            Some(_) => {}
        }
    }
    for (k, ov) in &old {
        if new.contains_key(k) {
            continue;
        }
        let name = if k.1.is_empty() {
            k.2.clone()
        } else {
            format!("{}/{}", k.1, k.2)
        };
        let retained_volume =
            k.0 == Kind::Volume && ov.get("retain").and_then(Value::as_bool).unwrap_or(true);
        let action = if !prune {
            "keep"
        } else if retained_volume {
            "retain"
        } else {
            "delete"
        };
        changes.push(json!({"action": action, "kind": k.0, "name": name, "diff": {"before": ov}}));
    }
    ok(&json!({"revision": rev, "prune": prune, "changes": changes}))
}

#[derive(serde::Deserialize)]
struct RollbackBody {
    revision: u64,
    #[serde(default)]
    expected_revision: Option<u64>,
}

async fn blueprint_rollback(State(ctx): State<ApiContext>, r: Req) -> ApiResult {
    let v = voter(&ctx)?;
    let b: RollbackBody = r.json()?;
    let expected_revision = if_match(&r.headers)?.or(b.expected_revision);
    let out = propose(
        &v,
        Command::Rollback {
            revision: b.revision,
            expected_revision,
        },
        r.key()?,
    )
    .await?;
    ok(&out)
}

async fn blueprint_history(State(ctx): State<ApiContext>, r: Req) -> ApiResult {
    let v = voter(&ctx)?;
    let paging = pagination(&ctx, &v, &r, "blueprint_history")?;
    let page = v.state.revisions(&paging.request)?;
    let items: Vec<Value> = page
        .items
        .iter()
        .map(|x| json!({"revision": x.id, "created_at": x.created_at, "blueprint": x.blueprint}))
        .collect();
    page_response(&paging, items, page.next_page_token)
}

// ───────────────────────────── generic top-level resources ─────────────────────────────

async fn top_list(State(ctx): State<ApiContext>, kind: Kind, r: Req) -> ApiResult {
    let v = voter(&ctx)?;
    if kind == Kind::App
        && let Some(cell) = r.q.get("cell")
    {
        require_cell_reads(&r, &[Collection::Apps])?;
        return cell_resource_list(&ctx, &v, &r, cell, kind);
    }
    let paging = pagination(&ctx, &v, &r, ("resource", kind.as_str(), ""))?;
    let page = v.state.resources(kind, None, &paging.request)?;
    let items: Vec<Value> = page.items.iter().map(row_json).collect();
    page_response(&paging, items, page.next_page_token)
}

async fn top_get(
    State(ctx): State<ApiContext>,
    kind: Kind,
    Path(name): Path<String>,
    _r: Req,
) -> ApiResult {
    let v = voter(&ctx)?;
    let row = v
        .state
        .resource(kind, None, &name)?
        .ok_or_else(|| Error::not_found(format!("{} {name:?} not found", kind.as_str())))?;
    row_response(&row)
}

async fn top_create(State(ctx): State<ApiContext>, kind: Kind, r: Req) -> ApiResult {
    write_resource(&ctx, kind, None, None, &r).await
}

async fn top_put(
    State(ctx): State<ApiContext>,
    kind: Kind,
    Path(name): Path<String>,
    r: Req,
) -> ApiResult {
    write_resource(&ctx, kind, None, Some(&name), &r).await
}

fn resource_write_guard(
    kind: Kind,
    path_name: Option<&str>,
    r: &Req,
) -> crate::Result<Option<u64>> {
    match (path_name, kind) {
        (Some(_), _) => if_match(&r.headers),
        // A job collection POST can start another run under an existing definition.
        (None, Kind::Job) => Ok(None),
        // Committed resources start at version 1. Guard against the absent version at
        // apply time so two collection POSTs cannot both create the same name.
        (None, _) => Ok(Some(0)),
    }
}

/// Capture the committed position before admission or forwarding can delay the request.
async fn observe_workload(v: &Voter<'_>, workload: bool) -> crate::Result<Option<LogIndex>> {
    if !workload {
        return Ok(None);
    }
    v.raft.read_barrier().await?;
    Ok(Some(v.state.applied()))
}

async fn observe_workload_action(
    v: &Voter<'_>,
    app: &str,
    pod: Option<&str>,
) -> crate::Result<Option<LogIndex>> {
    v.raft.read_barrier().await?;
    Ok(Some(v.state.observe_workload(app, pod)?))
}

async fn write_resource(
    ctx: &ApiContext,
    kind: Kind,
    app: Option<&str>,
    path_name: Option<&str>,
    r: &Req,
) -> ApiResult {
    let v = voter(ctx)?;
    let body: Value = r.json()?;
    let observed_at = observe_workload(&v, matches!(kind, Kind::App | Kind::Pod)).await?;
    let mut scoped_app_version = None;
    if kind == Kind::App {
        let full: App = serde_json::from_value(body.clone())
            .map_err(|e| Error::invalid(format!("app spec: {e}")))?;
        if let Some(grants) = &r.role_grants {
            scoped_app_version = Some(authorize_app_write(grants, v.state, path_name, &full, r)?);
        }
        let has_children = !(full.pods.is_empty()
            && full.volumes.is_empty()
            && full.connections.is_empty()
            && full.routes.is_empty()
            && full.jobs.is_empty()
            && full.crons.is_empty());
        if has_children {
            let mut full = full;
            if let Some(p) = path_name {
                if full.name.is_empty() {
                    full.name = p.to_string();
                } else if full.name != p {
                    return Err(Error::invalid("the body and the path name different apps").into());
                }
            }
            let doc = Blueprint {
                apps: vec![full.clone()],
                ..Default::default()
            };
            admission::resource(Kind::App, path_name, &body)?;
            admission::blueprint(&doc, "")?;
            admit_rows(ctx, &v, &crate::state::flatten_blueprint(&doc)?, false).await?;
            let expected_version = if scoped_app_version.is_some() {
                scoped_app_version
            } else {
                resource_write_guard(kind, path_name, r)?
            };
            let (out, version) =
                put_app_with_children(&v, full, expected_version, observed_at, r.key()?).await?;
            return resource_write_response(&out, version);
        }
    }
    if let Some(a) = app
        && v.state.resource(Kind::App, None, a)?.is_none()
    {
        // A standby or newly elected voter can be catching up with a prior
        // create. Resolve an apparent miss against the committed state.
        v.raft.read_barrier().await?;
        if v.state.resource(Kind::App, None, a)?.is_none() {
            return Err(Error::not_found(format!("app {a:?} not found")).into());
        }
    }
    let (name, spec) = validate_spec(kind, app, path_name, body)?;
    if !matches!(kind, Kind::Role | Kind::Cluster) {
        admit_rows(
            ctx,
            &v,
            &crate::state::put_rows(kind, app, &name, &spec)?,
            false,
        )
        .await?;
    }
    let expected_version = if scoped_app_version.is_some() {
        scoped_app_version
    } else {
        resource_write_guard(kind, path_name, r)?
    };
    let key = r.key()?;
    let (out, version) = propose_resource_write(
        &v,
        Command::PutResource {
            kind,
            app: app.map(str::to_string),
            name: name.clone(),
            spec,
            expected_version,
            observed_at,
        },
        key.clone(),
    )
    .await?;
    // `app.jobs.create(job)` defines the job and starts a run of it.
    if kind == Kind::Job && r.method == Method::POST {
        if let Some(a) = app {
            let (run, job) = start_run(&v, a, &name, derived_key(&key, "run")).await?;
            return resource_write_response(
                &json!({"id": run, "job": job, "state": "pending", "result": out}),
                version,
            );
        }
    }
    resource_write_response(&out, version)
}

fn authorize_app_write(
    grants: &Grants,
    state: &StateReader,
    path_name: Option<&str>,
    app: &App,
    req: &Req,
) -> crate::Result<u64> {
    for (has_children, collection) in [
        (!app.pods.is_empty(), Collection::Pods),
        (!app.volumes.is_empty(), Collection::Volumes),
        (!app.connections.is_empty(), Collection::Connections),
        (!app.routes.is_empty(), Collection::Routes),
        (
            !(app.jobs.is_empty() && app.crons.is_empty()),
            Collection::Jobs,
        ),
        (!app.crons.is_empty(), Collection::Crons),
    ] {
        if has_children {
            grants.require(collection, Access::Write)?;
        }
    }
    let Some(name) = path_name else {
        // A custom POST creates a new row. The committed zero-version check prevents turning
        // it into an update if another caller creates that app concurrently.
        return Ok(0);
    };
    let current = state.resource(Kind::App, None, name)?;
    let version = current.as_ref().map_or(0, |row| row.version);
    if if_match(&req.headers)?.is_some_and(|requested| requested != version) {
        return Err(Error::conflict("the app changed"));
    }
    if let Some(current) = current {
        let previous: App = serde_json::from_value(current.spec).map_err(Error::internal)?;
        if previous.env != app.env
            || previous.secrets != app.secrets
            || previous.placement != app.placement
            || previous.resources != app.resources
        {
            grants.require(Collection::Pods, Access::Write)?;
            grants.require(Collection::Jobs, Access::Write)?;
        }
    }
    // The effect check and the write are tied by this version. We require inherited grants
    // even if there are no children in the current snapshot.
    Ok(version)
}

async fn start_run(
    v: &Voter<'_>,
    app: &str,
    job: &str,
    key: Option<IdempotencyKey>,
) -> crate::Result<(String, String)> {
    start_run_as(v, app, job, JobRunId(uuid::Uuid::new_v4().to_string()), key).await
}

/// Starts run `run` of `app/job` now: attempt 1, pending.
async fn start_run_as(
    v: &Voter<'_>,
    app: &str,
    job: &str,
    run: JobRunId,
    key: Option<IdempotencyKey>,
) -> crate::Result<(String, String)> {
    let response = v
        .raft
        .propose(
            Command::RecordJobAttempt {
                app: app.to_string(),
                job: job.to_string(),
                run: run.clone(),
                attempt: 1,
                state: JobRunState::Pending,
                machine: None,
                cron: None,
            },
            key,
        )
        .await??;
    if let Outcome::Replayed { response } = response {
        let run = response.get("run_id").and_then(Value::as_str);
        let job = response.get("job").and_then(Value::as_str);
        return run
            .zip(job)
            .map(|(run, job)| (run.into(), job.into()))
            .ok_or_else(|| {
                Error::unknown_outcome(
                    "the prior request created a run but did not retain its identifier",
                )
            });
    }
    Ok((run.0, job.to_string()))
}

async fn top_delete(
    State(ctx): State<ApiContext>,
    kind: Kind,
    Path(name): Path<String>,
    r: Req,
) -> ApiResult {
    delete_resource(&ctx, kind, None, name, &r).await
}

async fn delete_resource(
    ctx: &ApiContext,
    kind: Kind,
    app: Option<String>,
    name: String,
    request: &Req,
) -> ApiResult {
    let v = voter(ctx)?;
    let mut key = request.key()?;
    let command = match if_match(&request.headers)? {
        Some(expected_version) => {
            if let Some(key) = &mut key {
                let mut digest = ring::digest::Context::new(&ring::digest::SHA256);
                digest.update(b"nca conditional delete\0");
                digest.update(&key.request_hash);
                digest.update(&expected_version.to_be_bytes());
                key.request_hash = digest.finish().as_ref().to_vec();
            }
            Command::DeleteResourceIfMatch {
                kind,
                app,
                name,
                expected_version,
            }
        }
        None => Command::DeleteResource { kind, app, name },
    };
    let (body, version) = propose_resource_write(&v, command, key).await?;
    resource_write_response(&body, version)
}

async fn top_action(
    State(ctx): State<ApiContext>,
    kind: Kind,
    Path(seg): Path<String>,
    r: Req,
) -> ApiResult {
    let v = voter(&ctx)?;
    let (name, action) = split_action(&seg);
    let key = r.key()?;
    let observed_at = if kind == Kind::App && matches!(action, Some("start" | "stop" | "restart")) {
        observe_workload_action(&v, name, None).await?
    } else {
        None
    };
    let cmd = match (kind, action) {
        (Kind::App, Some(a @ ("start" | "stop"))) => Command::SetStopped {
            app: name.to_string(),
            pod: None,
            stopped: a == "stop",
            observed_at,
        },
        (Kind::App, Some("restart")) => Command::Restart {
            app: name.to_string(),
            pod: None,
            observed_at,
        },
        (Kind::Autoscaling, Some(a @ ("pause" | "resume"))) => {
            let row = v
                .state
                .resource(kind, None, name)?
                .ok_or_else(|| Error::not_found(format!("autoscaling {name:?} not found")))?;
            let mut spec = row.spec.clone();
            if let Some(o) = spec.as_object_mut() {
                o.insert("paused".into(), Value::Bool(a == "pause"));
            }
            Command::PutResource {
                kind,
                app: None,
                name: name.to_string(),
                spec,
                expected_version: Some(row.version),
                observed_at: None,
            }
        }
        (Kind::Registry, Some("test")) => {
            return registry_test(&v, name).await;
        }
        (Kind::Cell, Some("drain")) => Command::DrainCell {
            name: name.to_string(),
            membership_idx: v
                .raft
                .membership_index()
                .ok_or_else(|| Error::unavailable("Raft membership is not available"))?,
        },
        _ => {
            return Err(Error::not_found(format!("no action {seg:?} on {}", kind.as_str())).into());
        }
    };
    ok(&propose(&v, cmd, key).await?)
}

async fn registry_test(v: &Voter<'_>, name: &str) -> ApiResult {
    let (registry, encrypted) = v.state.registry_for_test(name)?;
    let password = match encrypted {
        Some(ciphertext) => Some(v.cluster.identity.keys.vault_key()?.open(&ciphertext)?),
        None => None,
    };
    let credentials = registry
        .auth
        .as_ref()
        .zip(password.as_deref())
        .map(|(auth, password)| (auth.username.as_str(), password));
    super::registries::verify(&registry.url, credentials).await?;
    ok(&json!({"ok": true}))
}

// Machine autoscaling requests (C2's capacity pass, A2's `capacity_request` table).

async fn capacity_requests_list(State(ctx): State<ApiContext>, r: Req) -> ApiResult {
    let v = voter(&ctx)?;
    let paging = pagination(&ctx, &v, &r, "capacity_requests")?;
    let page = v.state.capacity_requests(&paging.request)?;
    page_response(&paging, page.items, page.next_page_token)
}

fn find_capacity_request(
    state: &crate::state::StateReader,
    id: &str,
) -> crate::Result<crate::state::CapacityRequestRow> {
    let mut page = PageRequest {
        limit: Some(1000),
        page_token: None,
    };
    loop {
        let p = state.capacity_requests(&page)?;
        if let Some(row) = p.items.into_iter().find(|x| x.id == id) {
            return Ok(row);
        }
        match p.next_page_token {
            Some(t) if !t.is_empty() => page.page_token = Some(t),
            _ => {
                return Err(Error::not_found(format!(
                    "autoscaling request {id:?} not found"
                )));
            }
        }
    }
}

async fn capacity_request_get(
    State(ctx): State<ApiContext>,
    Path(id): Path<String>,
    _r: Req,
) -> ApiResult {
    let v = voter(&ctx)?;
    ok(&find_capacity_request(&v.state, &id)?)
}

/// `POST /v1/autoscaling/requests/{id}:acknowledge` and `{id}:fail` (`{"reason"}`).
async fn capacity_request_action(
    State(ctx): State<ApiContext>,
    Path(seg): Path<String>,
    r: Req,
) -> ApiResult {
    let v = voter(&ctx)?;
    let (id, action) = split_action(&seg);
    let op = match action {
        Some("acknowledge") => crate::state::CapacityCommand::Acknowledge { id: id.to_string() },
        Some("fail") => {
            let reason = r
                .json::<Value>()
                .ok()
                .and_then(|b| b.get("reason").and_then(Value::as_str).map(str::to_string))
                .unwrap_or_else(|| "failed by the provisioner".to_string());
            crate::state::CapacityCommand::Fail {
                id: id.to_string(),
                reason,
            }
        }
        _ => {
            return Err(
                Error::not_found(format!("no action {seg:?} on an autoscaling request")).into(),
            );
        }
    };
    let key = r.key()?;
    ok(&propose(&v, Command::Capacity { op }, key).await?)
}

async fn blueprint_revision(
    State(ctx): State<ApiContext>,
    Path(rev): Path<u64>,
    _r: Req,
) -> ApiResult {
    let v = voter(&ctx)?;
    let row = v
        .state
        .revision(rev)?
        .ok_or_else(|| Error::not_found(format!("revision {rev} not found")))?;
    ok(&row.blueprint)
}

/// `cluster.images.resolve(image)`: pulls on this machine and returns the digest.
async fn image_resolve(State(ctx): State<ApiContext>, r: Req) -> ApiResult {
    #[derive(serde::Deserialize)]
    struct ImageBody {
        image: String,
    }
    let b: ImageBody = r.json()?;
    if b.image.trim().is_empty()
        || b.image.len() > 512
        || b.image.chars().any(|c| c.is_whitespace() || c.is_control())
    {
        return Err(Error::invalid("bad image reference").into());
    }
    let m = ctx
        .machine
        .as_ref()
        .ok_or_else(|| Error::unavailable("this daemon runs no container runtime"))?;
    let v = voter(&ctx)?;
    let resolver = crate::scheduler::RuntimeResolver {
        rt: m.runtime.clone(),
        state: v.state.clone(),
        data_key: v.cluster.identity.keys.vault_key()?.clone(),
    };
    let digest = if let Some(digest) = crate::scheduler::pinned_digest(&b.image) {
        digest
    } else {
        let auth = resolver.auth_for(&b.image)?;
        resolver
            .rt
            .resolve_image(&ImageRef(b.image.clone()), auth.as_ref())
            .await?
    };
    ok(&json!({"image": b.image, "digest": digest}))
}

/// `POST …/pods/{pod}/metrics` (`pod.metrics_push`).
async fn child_sub_post(
    State(ctx): State<ApiContext>,
    Path((app, kind, name, sub)): Path<(String, String, String, String)>,
    r: Req,
) -> ApiResult {
    if kind != "pods" || sub != "metrics" {
        return Err(Error::not_found(format!("no route {kind}/{name}/{sub}")).into());
    }
    let v = voter(&ctx)?;
    push_metric(&ctx, &v, &app, &name, &r).await
}

async fn push_metric(ctx: &ApiContext, v: &Voter<'_>, app: &str, pod: &str, r: &Req) -> ApiResult {
    let b: MetricBody = r.json()?;
    if !b.value.is_finite() || b.name.is_empty() || b.name.len() > 128 {
        return Err(Error::invalid("metric needs a name and a finite value").into());
    }
    if v.raft.leader().is_none() {
        return Err(Error::unavailable("no leader").into());
    }
    // COR-127: every voter's metrics hold every push, and so does whichever voter leads
    // next (its autoscaler reads its own memory). The receiving voter stamps the push time,
    // keeps it, and hands it to every other voter (memory only, no log entry). The answer
    // waits a bounded time for that, so a read right after the push finds it on any
    // reachable voter; a slower voter still gets it in the background.
    let metric = crate::scaling::CustomMetric {
        app: app.to_string(),
        pod: pod.to_string(),
        name: b.name,
        value: b.value,
        at: now_ms(),
    };
    ctx.metrics
        .lock()
        .map_err(|_| Error::internal("metrics lock poisoned"))?
        .record_custom(metric.clone());
    let raft = v.raft.clone();
    let share = tokio::spawn(async move { raft.share_metric(&metric).await });
    let _ = tokio::time::timeout(SHARE_METRIC_WAIT, share).await;
    ok(&json!({"type": "done"}))
}

/// How long a custom metric push waits for the other voters to hold it before answering.
const SHARE_METRIC_WAIT: std::time::Duration = std::time::Duration::from_secs(2);

/// `…/instances/{n}:restart` and `:drain`: commits a stop intent on the allocation
/// (rule "Release"); the scheduler places the ordinal again once the machine confirmed.
async fn instance_action(
    State(ctx): State<ApiContext>,
    Path((app, kind, pod, sub, seg)): Path<(String, String, String, String, String)>,
    r: Req,
) -> ApiResult {
    if kind != "pods" || sub != "instances" {
        return Err(Error::not_found("no such route").into());
    }
    let (n, action) = split_action(&seg);
    if !matches!(action, Some("restart") | Some("drain")) {
        return Err(Error::not_found(format!("no instance action {seg:?}")).into());
    }
    let v = voter(&ctx)?;
    let instance = InstanceId::new(&app, &pod, super::peer::parse_ordinal(&pod, n)?);
    let (alloc, _) = host_of(&v, &instance)?;
    let cmd = Command::Release {
        instance,
        generation: alloc.generation,
        confirmed: false,
        allocated_at: None,
    };
    ok(&propose(&v, cmd, r.key()?).await?)
}

async fn networks(_r: Req) -> ApiResult {
    Err(Error::unavailable(
        "named networks are deferred past 1.0.0: the app is the network boundary",
    )
    .into())
}

// ───────────────────────────── per-app resources ─────────────────────────────

async fn app_job_runs(State(ctx): State<ApiContext>, Path(app): Path<String>, r: Req) -> ApiResult {
    let v = voter(&ctx)?;
    let paging = pagination(&ctx, &v, &r, ("app_job_runs", &app))?;
    let page = v.state.latest_job_runs(&app, &paging.request)?;
    page_response(&paging, page.items, page.next_page_token)
}

async fn child_list(
    State(ctx): State<ApiContext>,
    Path((app, kind)): Path<(String, String)>,
    r: Req,
) -> ApiResult {
    let kind = child_kind(&kind)?;
    let v = voter(&ctx)?;
    let paging = pagination(&ctx, &v, &r, ("resource", kind.as_str(), &app))?;
    let page = v.state.resources(kind, Some(&app), &paging.request)?;
    let items = page
        .items
        .iter()
        .map(|row| child_json(&v, row))
        .collect::<crate::Result<Vec<Value>>>()?;
    page_response(&paging, items, page.next_page_token)
}

/// `GET /v1/volumes`: every committed volume of every app, in `app/name` order, also the
/// retained volumes of deleted apps, each with its `app` and `homes` as in an app's list.
async fn volumes_list(State(ctx): State<ApiContext>, r: Req) -> ApiResult {
    let v = voter(&ctx)?;
    let paging = pagination(&ctx, &v, &r, ("volumes", "all"))?;
    let page = v.state.resources(Kind::Volume, None, &paging.request)?;
    let items = page
        .items
        .iter()
        .map(|row| child_json(&v, row))
        .collect::<crate::Result<Vec<Value>>>()?;
    page_response(&paging, items, page.next_page_token)
}

/// A child resource as the API shows it. A volume also lists `homes`: the machine that
/// holds each instance's pod-scoped `local` data. A retained volume that outlived its app
/// is found with its home machine and reclaimed with an explicit delete.
fn child_json(v: &Voter<'_>, row: &ResourceRow) -> crate::Result<Value> {
    let mut out = row_json(row);
    if row.kind == Kind::Volume {
        let homes: Vec<Value> = v
            .state
            .volume_homes_of(row.app.as_deref().unwrap_or(""), &row.name)?
            .into_iter()
            .map(|(instance, machine)| json!({ "instance": instance, "machine": machine }))
            .collect();
        out["homes"] = json!(homes);
    }
    Ok(out)
}

async fn child_get(
    State(ctx): State<ApiContext>,
    Path((app, kind, name)): Path<(String, String, String)>,
    _r: Req,
) -> ApiResult {
    let kind = child_kind(&kind)?;
    let v = voter(&ctx)?;
    let row = v.state.resource(kind, Some(&app), &name)?;
    if let (None, Kind::Job) = (&row, kind) {
        // `app.jobs.get(id)` / `run.status()`: `{name}` is a run id, as for `:cancel`.
        if let Some((job, run)) = v.state.job_run(&app, &name)? {
            return ok(&json!({
                "id": run.id, "job": job, "attempt": run.attempt, "state": run.state,
            }));
        }
    }
    let row =
        row.ok_or_else(|| Error::not_found(format!("{} {app}/{name} not found", kind.as_str())))?;
    if kind == Kind::Volume {
        let mut resp = ok(&child_json(&v, &row)?)?;
        if let Ok(etag) = HeaderValue::from_str(&format!("\"{}\"", row.version)) {
            resp.headers_mut().insert(header::ETAG, etag);
        }
        return Ok(resp);
    }
    row_response(&row)
}

async fn child_create(
    State(ctx): State<ApiContext>,
    Path((app, kind)): Path<(String, String)>,
    r: Req,
) -> ApiResult {
    let kind = child_kind(&kind)?;
    write_resource(&ctx, kind, Some(&app), None, &r).await
}

async fn child_put(
    State(ctx): State<ApiContext>,
    Path((app, kind, name)): Path<(String, String, String)>,
    r: Req,
) -> ApiResult {
    let kind = child_kind(&kind)?;
    write_resource(&ctx, kind, Some(&app), Some(&name), &r).await
}

async fn child_delete(
    State(ctx): State<ApiContext>,
    Path((app, kind, name)): Path<(String, String, String)>,
    r: Req,
) -> ApiResult {
    let kind = child_kind(&kind)?;
    delete_resource(&ctx, kind, Some(app), name, &r).await
}

#[derive(serde::Deserialize)]
struct ScaleBody {
    replicas: u32,
}

#[derive(serde::Deserialize, Default)]
#[serde(default)]
struct PodRollbackBody {
    revision: Option<u64>,
}

#[derive(serde::Deserialize)]
struct MetricBody {
    name: String,
    value: f64,
}

#[derive(serde::Deserialize)]
struct CronRecoveryBody {
    cutoff: Millis,
    fence: CronFence,
}

#[derive(serde::Deserialize)]
struct CronReplayActivation {
    membership_idx: LogIndex,
}

async fn cron_replay_status(State(ctx): State<ApiContext>) -> ApiResult {
    let v = voter(&ctx)?;
    v.raft.read_barrier().await?;
    ok(&json!({
        "membership_idx": v.raft.membership_index(),
        "membership": v.raft.membership(),
        "active": v.state.cron_replay_active()?,
    }))
}

async fn cron_replay_activate(State(ctx): State<ApiContext>, r: Req) -> ApiResult {
    let v = voter(&ctx)?;
    let b: CronReplayActivation = r.json()?;
    let result = propose(
        &v,
        Command::ActivateCronReplay {
            membership_idx: b.membership_idx,
        },
        r.key()?,
    )
    .await?;
    ok(&result)
}

#[derive(serde::Deserialize)]
struct WebhookProtocolActivation {
    membership_idx: LogIndex,
}

async fn webhook_protocol_status(State(ctx): State<ApiContext>) -> ApiResult {
    let v = voter(&ctx)?;
    v.raft.read_barrier().await?;
    ok(&json!({
        "membership_idx": v.raft.membership_index(),
        "membership": v.raft.membership(),
        "active": v.state.webhook_protocol_active()?,
        "filter_migrations": v.state.webhook_filter_migrations()?,
    }))
}

async fn webhook_protocol_activate(State(ctx): State<ApiContext>, r: Req) -> ApiResult {
    let v = voter(&ctx)?;
    let request: WebhookProtocolActivation = r.json()?;
    let result = propose(
        &v,
        Command::WebhookProtocol {
            action: WebhookCommand::Activate {
                membership_idx: request.membership_idx,
            },
        },
        r.key()?,
    )
    .await?;
    ok(&result)
}

async fn child_action(
    State(ctx): State<ApiContext>,
    Path((app, kind, seg)): Path<(String, String, String)>,
    r: Req,
) -> ApiResult {
    let kind = child_kind(&kind)?;
    let v = voter(&ctx)?;
    let (name, action) = split_action(&seg);
    let Some(action) = action else {
        return Err(Error::invalid(format!("POST needs an action: {seg}:<action>")).into());
    };
    let key = r.key()?;
    let observed_at =
        if kind == Kind::Pod && matches!(action, "scale" | "start" | "stop" | "restart") {
            observe_workload_action(&v, &app, Some(name)).await?
        } else {
            observe_workload(&v, kind == Kind::Pod && action == "rollback").await?
        };
    let cmd = match (kind, action) {
        (Kind::Pod, "scale") => {
            let b: ScaleBody = r.json()?;
            if b.replicas > 100_000 {
                return Err(Error::invalid("replicas too large").into());
            }
            // An older leader may still receive a legacy scale during rollout.
            if check_replica_names(name, b.replicas).is_err() {
                let row = v.state.resource(Kind::Pod, Some(&app), name)?;
                let admitted = row
                    .map(|r| serde_json::from_value::<Pod>(r.spec))
                    .transpose()
                    .map_err(Error::internal)?
                    .and_then(|pod| pod.autoscaling)
                    .map_or(b.replicas, |policy| policy.clamp_replicas(b.replicas));
                check_replica_names(name, admitted)?;
            }
            Command::ScalePod {
                app,
                pod: name.to_string(),
                replicas: b.replicas,
                observed_at,
            }
        }
        (Kind::Pod, a @ ("start" | "stop")) => Command::SetStopped {
            app,
            pod: Some(name.to_string()),
            stopped: a == "stop",
            observed_at,
        },
        (Kind::Pod, "restart") => Command::Restart {
            app,
            pod: Some(name.to_string()),
            observed_at,
        },
        (Kind::Pod, "rollback") => {
            let b: PodRollbackBody = serde_json::from_value(r.json_or_empty()?)?;
            pod_rollback(&v, &app, name, b.revision, observed_at)?
        }
        (Kind::Pod, "metrics") => return push_metric(&ctx, &v, &app, name, &r).await,
        (Kind::Cron, a @ ("pause" | "resume")) => Command::SetCronPaused {
            cron: format!("{app}/{name}"),
            paused: a == "pause",
        },
        (Kind::Cron, "recover") => {
            let b: CronRecoveryBody = r.json()?;
            v.raft.read_barrier().await?;
            if !v.state.cron_replay_active()? {
                return Err(Error::conflict("cron replay is inactive").into());
            }
            Command::RecoverCron {
                cron: format!("{app}/{name}"),
                cutoff: b.cutoff,
                fence: b.fence,
            }
        }
        (Kind::Cron, "run") => {
            let row = v
                .state
                .resource(Kind::Cron, Some(&app), name)?
                .ok_or_else(|| Error::not_found(format!("cron {app}/{name} not found")))?;
            let cron: Cron = serde_json::from_value(row.spec)
                .map_err(|e| Error::internal(format!("stored cron: {e}")))?;
            // COR-101: an ordinary run of the cron's job (no occurrence, the schedule is
            // untouched) whose id ties it to the cron, so `history` lists it.
            let run = crate::state::manual_run_id(&format!("{app}/{name}"));
            let (run, job) = start_run_as(&v, &app, &cron.job, run, key).await?;
            return ok(&json!({"id": run, "job": job, "state": "pending"}));
        }
        (Kind::Job, "run") => {
            if v.state.resource(Kind::Job, Some(&app), name)?.is_none() {
                return Err(Error::not_found(format!("job {app}/{name} not found")).into());
            }
            let (run, job) = start_run(&v, &app, name, key).await?;
            return ok(&json!({"id": run, "job": job, "state": "pending"}));
        }
        (Kind::Job, "cancel") => {
            // `app.jobs.cancel(id)`: `{id}` is the run id.
            let snap = v.state.snapshot()?;
            let latest = snap
                .active_runs
                .iter()
                .filter(|x| x.app == app && x.run.0 == name)
                .max_by_key(|x| x.attempt)
                .ok_or_else(|| Error::not_found(format!("no active run {name:?}")))?;
            Command::RecordJobAttempt {
                app,
                job: latest.job.clone(),
                run: latest.run.clone(),
                attempt: latest.attempt,
                state: JobRunState::Cancelled,
                machine: None,
                cron: None,
            }
        }
        (Kind::Volume, "resize") => {
            #[derive(serde::Deserialize)]
            struct ResizeBody {
                size: String,
            }
            let b: ResizeBody = r.json()?;
            let size = parse_bytes(&b.size)?;
            let row = v
                .state
                .resource(Kind::Volume, Some(&app), name)?
                .ok_or_else(|| Error::not_found(format!("volume {app}/{name} not found")))?;
            let mut spec = row.spec.clone();
            if let Some(o) = spec.as_object_mut() {
                o.insert("size".into(), Value::String(b.size));
            }
            let volume: Volume = serde_json::from_value(spec.clone())
                .map_err(|e| Error::internal(format!("volume {app}/{name}: {e}")))?;
            volume_fits(&ctx, &v, &app, name, &volume, size).await?;
            Command::PutResource {
                kind,
                app: Some(app),
                name: name.to_string(),
                spec,
                expected_version: Some(row.version),
                observed_at: None,
            }
        }
        _ => {
            return Err(
                Error::not_found(format!("no action {action:?} on {}", kind.as_str())).into(),
            );
        }
    };
    ok(&propose(&v, cmd, key).await?)
}

/// EDGE-024: a resize larger than the disk of a machine that stores the volume is refused
/// with `conflict`. A volume no machine stores yet must fit on some joined machine. A machine
/// that could not measure its disk (0 bytes) does not bound the size.
fn resize_fits(v: &Voter<'_>, app: &str, name: &str, size: u64) -> crate::Result<()> {
    let stores = v.state.volume_machines(app, name)?;
    let (machines, every) = if stores.is_empty() {
        let joined = v.state.all_machines()?.into_iter().filter(|m| m.joined);
        (joined.collect::<Vec<_>>(), false)
    } else {
        (stores, true)
    };
    let disk = |m: &MachineRecord| m.info.allocatable.disk_bytes;
    let measured: Vec<&MachineRecord> = machines.iter().filter(|m| disk(m) > 0).collect();
    if measured.is_empty() {
        return Ok(());
    }
    let too_small: Vec<String> = measured
        .iter()
        .filter(|m| disk(m) < size)
        .map(|m| format!("machine {} ({} bytes of disk)", m.id, disk(m)))
        .collect();
    let refused = if every {
        !too_small.is_empty()
    } else {
        too_small.len() == measured.len()
    };
    if refused {
        return Err(Error::conflict(format!(
            "volume {app}/{name}: {size} bytes do not fit on {}",
            too_small.join(", ")
        )));
    }
    Ok(())
}

/// EDGE-024: asks machine `m` what it holds of a `local` persistent volume and how much disk
/// is free there. `None` when it cannot tell: an older daemon (no such route), a daemon that
/// runs no workloads, or an unreachable machine.
async fn measure_volume(
    ctx: &ApiContext,
    v: &Voter<'_>,
    m: &MachineRecord,
    app: &str,
    name: &str,
    scope: VolumeScope,
) -> Option<crate::machine::volumes::VolumeUsage> {
    if m.id == v.cluster.identity.machine && ctx.machine.is_some() {
        return super::peer::local_volume_usage(ctx, app.into(), name.into(), scope)
            .await
            .ok();
    }
    if !m.joined || !m.reachable {
        return None;
    }
    let scope = serde_json::to_value(scope).ok()?;
    let path = format!(
        "/peer/v1/volumes/usage?app={app}&name={name}&scope={}",
        scope.as_str()?
    );
    let addr = m.info.advertise;
    let req = Request::builder()
        .method(Method::GET)
        .uri(path)
        .header(header::HOST, addr.to_string())
        .body(http_body_util::Full::new(Bytes::new()))
        .ok()?;
    let tls = http::member_tls(v.cluster, m.id).ok()?;
    let resp = http::send_from(
        crate::api::client::listen_bind(ctx.cfg.listen),
        addr,
        Some(tls),
        req,
        std::time::Duration::from_secs(15),
    )
    .await
    .ok()?;
    if !resp.status().is_success() {
        return None;
    }
    use http_body_util::BodyExt;
    let body = http_body_util::Limited::new(resp.into_body(), 64 * 1024)
        .collect()
        .await
        .ok()?
        .to_bytes();
    serde_json::from_slice(&body).ok()
}

/// EDGE-024: a resize of a `local` persistent volume is refused with `conflict` when the size
/// is below the bytes a copy already holds, or when the copies on a machine would need more
/// than that machine's current free disk. Each machine is asked at the time of the request:
/// the homes of a pod-scoped volume, else every joined machine (an app-scoped volume scaled
/// to 0 keeps its data where it ran). A storing machine that cannot answer is bounded by its
/// allocatable disk only. Other volumes keep the allocatable bound of [`resize_fits`].
async fn volume_fits(
    ctx: &ApiContext,
    v: &Voter<'_>,
    app: &str,
    name: &str,
    volume: &Volume,
    size: u64,
) -> crate::Result<()> {
    if volume.kind != VolumeType::Persistent || volume.driver.name != "local" {
        return resize_fits(v, app, name, size);
    }
    let stores = v.state.volume_machines(app, name)?;
    let stored: std::collections::BTreeSet<MachineId> = stores.iter().map(|m| m.id).collect();
    let candidates = if volume.scope == VolumeScope::Pod && !stores.is_empty() {
        stores
    } else {
        v.state
            .all_machines()?
            .into_iter()
            .filter(|m| m.joined || stored.contains(&m.id))
            .collect()
    };
    // Asked 32 machines at a time.
    let mut measured = Vec::with_capacity(candidates.len());
    for chunk in candidates.chunks(32) {
        let mut asks = Vec::with_capacity(chunk.len());
        for m in chunk {
            asks.push(measure_volume(ctx, v, m, app, name, volume.scope));
        }
        let answers = futures_util::future::join_all(asks).await;
        measured.extend(chunk.iter().zip(answers));
    }
    let mut problems = Vec::new();
    let mut holders = 0usize;
    for (m, usage) in &measured {
        match usage {
            Some(u) if u.present => {
                holders += 1;
                if size < u.largest_bytes {
                    problems.push(format!(
                        "machine {} holds {} bytes of it, more than {size}",
                        m.id, u.largest_bytes
                    ));
                } else if let Some(free) = u.free_bytes {
                    let need = (u128::from(size) * u128::from(u.copies.max(1)))
                        .saturating_sub(u128::from(u.total_bytes));
                    if need > u128::from(free) {
                        problems.push(format!(
                            "machine {} needs {need} more bytes for it but has {free} bytes free",
                            m.id
                        ));
                    }
                }
            }
            Some(_) => {}
            None if stored.contains(&m.id) => {
                holders += 1;
                let disk = m.info.allocatable.disk_bytes;
                if disk > 0 && disk < size {
                    problems.push(format!("machine {} has {disk} bytes of disk", m.id));
                }
            }
            None => {}
        }
    }
    if holders == 0 {
        let bounds: Vec<u64> = measured
            .iter()
            .filter_map(|(m, u)| match u {
                Some(u) => u.free_bytes,
                None => Some(m.info.allocatable.disk_bytes).filter(|d| *d > 0),
            })
            .collect();
        if !bounds.is_empty() && bounds.iter().all(|b| *b < size) {
            problems.push(format!(
                "no machine has that much free disk (at most {} bytes)",
                bounds.iter().max().copied().unwrap_or(0)
            ));
        }
    }
    if problems.is_empty() {
        Ok(())
    } else {
        Err(Error::conflict(format!(
            "volume {}{name}: a size of {size} bytes does not fit: {}",
            if app.is_empty() {
                String::new()
            } else {
                format!("{app}/")
            },
            problems.join("; ")
        )))
    }
}

/// EDGE-005: a leave that would take the cluster's last voter is refused. A forced leave
/// removes the machine at once, so no remaining voter could commit it; a plain leave of the
/// only voter is refused unless another enrolled machine can be promoted first.
fn guard_last_voter(v: &Voter<'_>, id: MachineId, force: bool) -> crate::Result<()> {
    if v.raft.membership().voters.as_slice() != [id] {
        return Ok(());
    }
    let successor = !force
        && v.state.trusted_machines()?.iter().any(|m| {
            m.id != id
                && m.joined
                && matches!(
                    m.state,
                    OperationalState::Active | OperationalState::Cordoned
                )
        });
    if successor {
        return Ok(());
    }
    Err(Error::conflict(format!(
        "machine {id} is the only voter: the cluster would lose its last voter"
    )))
}

/// `pod.rollback(revision=None)`: the pod's spec from `revision`, or from the newest earlier
/// revision where it differs, committed conditional on the generation read (rule
/// "Imperative changes"). The current replica count is kept.
fn pod_rollback(
    v: &Voter<'_>,
    app: &str,
    pod: &str,
    revision: Option<u64>,
    observed_at: Option<LogIndex>,
) -> crate::Result<Command> {
    let row = v
        .state
        .resource(Kind::Pod, Some(app), pod)?
        .ok_or_else(|| Error::not_found(format!("pod {app}/{pod} not found")))?;
    let current: Pod = serde_json::from_value(row.spec.clone())
        .map_err(|e| Error::internal(format!("stored pod: {e}")))?;
    let find = |bp: &Blueprint| -> Option<Pod> {
        bp.apps
            .iter()
            .find(|a| a.name == app)
            .and_then(|a| a.pods.iter().find(|p| p.name == pod))
            .cloned()
    };
    let same = |a: &Pod, b: &Pod| {
        let (mut a, mut b) = (a.clone(), b.clone());
        a.replicas = 0;
        b.replicas = 0;
        a.stopped = false;
        b.stopped = false;
        a == b
    };
    let target = match revision {
        Some(rev) => {
            let r = v
                .state
                .revision(rev)?
                .ok_or_else(|| Error::not_found(format!("revision {rev} not found")))?;
            find(&r.blueprint).ok_or_else(|| {
                Error::not_found(format!("pod {app}/{pod} is not in revision {rev}"))
            })?
        }
        None => {
            let (head, _) = v.state.blueprint()?;
            let mut found = None;
            let mut rev = head;
            let floor = head.saturating_sub(100);
            while rev > floor && rev > 1 {
                rev -= 1;
                if let Some(r) = v.state.revision(rev)? {
                    if let Some(p) = find(&r.blueprint) {
                        if !same(&p, &current) {
                            found = Some(p);
                            break;
                        }
                    }
                }
            }
            found
                .ok_or_else(|| Error::not_found(format!("no earlier version of pod {app}/{pod}")))?
        }
    };
    let mut spec = target;
    spec.replicas = current.replicas;
    spec.stopped = current.stopped;
    Ok(Command::PutResource {
        kind: Kind::Pod,
        app: Some(app.to_string()),
        name: pod.to_string(),
        spec: serde_json::to_value(&spec).map_err(Error::internal)?,
        expected_version: Some(row.version),
        observed_at,
    })
}

async fn child_sub(
    State(ctx): State<ApiContext>,
    Path((app, kind, name, sub)): Path<(String, String, String, String)>,
    r: Req,
) -> ApiResult {
    let v = voter(&ctx)?;
    match (kind.as_str(), sub.as_str()) {
        ("pods", "instances") => {
            static READS: tokio::sync::Semaphore = tokio::sync::Semaphore::const_new(1);
            let paging = pagination(&ctx, &v, &r, ("instances", &app, &name))?;
            let state = v.state.clone();
            http::blocking_read(&READS, move || {
                let page = instances(&state, &app, &name, &paging.request)?;
                let next = paging.next_token(page.next_page_token)?;
                Ok(http::json_response(
                    StatusCode::OK,
                    &json!({"items": page.items, "next_page_token": next}),
                ))
            })
            .await
            .map_err(Into::into)
        }
        ("crons", "recovery") => {
            let lookup = match (r.q.get("version"), r.q.get("cutoff")) {
                (Some(version), Some(cutoff)) => Some((
                    version
                        .parse()
                        .map_err(|_| Error::invalid("invalid recovery version"))?,
                    cutoff
                        .parse()
                        .map_err(|_| Error::invalid("invalid recovery cutoff"))?,
                )),
                (None, None) => None,
                _ => {
                    return Err(Error::invalid("receipt lookup requires version and cutoff").into());
                }
            };
            v.raft.read_barrier().await?;
            ok(&v.state.cron_recovery(&app, &name, lookup)?)
        }
        ("crons", "history") => {
            let paging = pagination(&ctx, &v, &r, ("cron_history", &app, &name))?;
            let p = v
                .state
                .cron_history(&format!("{app}/{name}"), &paging.request)?;
            let items: Vec<Value> = p
                .items
                .iter()
                .map(|(at, run, manual)| {
                    if *manual {
                        // A manual run: `scheduled_at` is when it was started.
                        json!({"scheduled_at": at, "run": run, "skipped": false, "manual": true})
                    } else {
                        json!({"scheduled_at": at, "run": run, "skipped": run.is_none()})
                    }
                })
                .collect();
            page_response(&paging, items, p.next_page_token)
        }
        ("jobs", "runs") => {
            let paging = pagination(&ctx, &v, &r, ("job_runs", &app, &name))?;
            let page = v.state.job_runs(&app, Some(&name), &paging.request)?;
            page_response(&paging, page.items, page.next_page_token)
        }
        ("jobs", "logs") => job_run_logs(&ctx, &v, &app, &name, &r).await,
        _ => Err(Error::not_found(format!("no route {kind}/{name}/{sub}")).into()),
    }
}

/// Instances of a pod: allocated ones with their committed status, plus, for each desired
/// ordinal without an allocation, `Stopped` while the pod or its app is stopped (`:stop`
/// keeps the replica count) and `Pending` otherwise.
fn instances(
    state: &StateReader,
    app: &str,
    pod: &str,
    page: &PageRequest,
) -> crate::Result<Page<Value>> {
    let after = page
        .page_token
        .as_deref()
        .map(|cursor| {
            let (ordinal, generation) = cursor
                .split_once(':')
                .ok_or_else(|| Error::invalid("bad instance page_token"))?;
            let ordinal = ordinal
                .parse::<u32>()
                .map_err(|_| Error::invalid("bad instance page_token"))?;
            let generation = generation
                .parse::<u64>()
                .map_err(|_| Error::invalid("bad instance page_token"))?;
            Ok::<_, Error>((ordinal, generation))
        })
        .transpose()?;
    let limit = page.limit.unwrap_or(100) as usize;
    let (spec, stopped, mut allocs) = state.pod_instances(app, pod)?;
    let unallocated = if stopped { "Stopped" } else { "Pending" };
    let replicas = spec
        .spec
        .get("replicas")
        .and_then(Value::as_u64)
        .unwrap_or(0);
    // Rows are keyed by (instance, generation): a rolling update shows both.
    allocs.sort_by_key(|row| (row.allocation.instance.ordinal, row.allocation.generation));
    let mut keys = Vec::with_capacity(allocs.len());
    for row in &allocs {
        keys.push((
            (row.allocation.instance.ordinal, row.allocation.generation),
            Some(row),
        ));
    }
    for ordinal in 0..replicas.min(100_000) as u32 {
        if allocs
            .binary_search_by_key(&ordinal, |row| row.allocation.instance.ordinal)
            .is_err()
        {
            keys.push(((ordinal, spec.generation), None));
        }
    }
    keys.sort_unstable_by_key(|(key, _)| *key);
    let start = keys.partition_point(|(key, _)| after.is_some_and(|after| *key <= after));
    let end = (start + limit).min(keys.len());
    let mut out = Vec::with_capacity(end - start);
    for &((ordinal, generation), row) in &keys[start..end] {
        let Some(row) = row else {
            let id = InstanceId::new(app, pod, ordinal);
            out.push(json!({
                "instance": id, "id": id, "name": id.name(), "machine_id": null, "cell": null, "ip": null,
                "status": unallocated, "generation": generation, "image_digest": null,
            }));
            continue;
        };
        let a = &row.allocation;
        let status = if !row.reachable {
            "Unknown"
        } else if a.state == AllocationState::Stopping {
            "Stopping"
        } else {
            match a.status {
                // `apply` commits `Starting` as `scheduled` (machine/health.rs reports it when
                // the readiness check fails `retries` times, or on a restart), and a status
                // change is the only write that moves `changed_at` of an active row past
                // `allocated_at`: back at `scheduled` after that, the machine runs the
                // container and it is not Ready (COR-054).
                CommittedStatus::Scheduled if a.changed_at > a.allocated_at => "Starting",
                CommittedStatus::Scheduled => "Scheduled",
                CommittedStatus::Ready => "Ready",
                CommittedStatus::Failed => "Failed",
            }
        };
        out.push(json!({
            "instance": a.instance, "id": a.instance, "name": a.instance.name(), "machine_id": a.machine, "cell": row.cell,
            "ip": a.ip, "status": status, "generation": a.generation, "image_digest": a.digest,
        }));
    }
    let next_page_token = (end < keys.len() && end > start).then(|| {
        let (ordinal, generation) = keys[end - 1].0;
        format!("{ordinal}:{generation}")
    });
    Ok(Page {
        items: out,
        next_page_token,
    })
}

/// The allocation of `app/pod/n` and the address of the machine hosting it.
fn host_of(
    v: &Voter<'_>,
    instance: &InstanceId,
) -> crate::Result<(AllocationRecord, std::net::SocketAddr)> {
    let alloc = v
        .state
        .allocations_of_app(&instance.app)?
        .into_iter()
        .filter(|a| &a.instance == instance)
        // During a rolling update: the active row of the newest generation.
        .max_by_key(|a| (a.state == AllocationState::Active, a.generation))
        .ok_or_else(|| Error::not_found(format!("instance {instance} is not allocated")))?;
    let rec = v
        .state
        .machine(alloc.machine)?
        .ok_or_else(|| Error::not_found(format!("machine {} not found", alloc.machine)))?;
    Ok((alloc, rec.info.advertise))
}

async fn instance_logs(
    State(ctx): State<ApiContext>,
    Path((app, kind, pod, sub, n, op)): Path<(String, String, String, String, String, String)>,
    r: Req,
) -> ApiResult {
    if kind != "pods" || sub != "instances" || op != "logs" {
        return Err(Error::not_found("no such route").into());
    }
    let v = voter(&ctx)?;
    let instance = InstanceId::new(&app, &pod, super::peer::parse_ordinal(&pod, &n)?);
    let follow = flag(&r.q, "follow");
    let (alloc, addr) = host_of(&v, &instance)?;
    if alloc.machine == v.cluster.identity.machine && ctx.machine.is_some() {
        return super::peer::local_logs(&ctx, &instance, follow).await;
    }
    let path = format!(
        "/peer/v1/instances/{app}/{pod}/{}/logs{}",
        instance.ordinal,
        if follow { "?follow=1" } else { "" }
    );
    peer_call(
        &ctx,
        &v,
        (alloc.machine, addr),
        Method::GET,
        &path,
        Bytes::new(),
    )
    .await
}

async fn instance_exec(
    State(ctx): State<ApiContext>,
    Path((app, kind, pod, sub, n, op)): Path<(String, String, String, String, String, String)>,
    r: Req,
) -> ApiResult {
    if kind != "pods" || sub != "instances" || op != "exec" {
        return Err(Error::not_found("no such route").into());
    }
    let v = voter(&ctx)?;
    let instance = InstanceId::new(&app, &pod, super::peer::parse_ordinal(&pod, &n)?);
    let body: super::peer::ExecBody = r.json()?;
    let (alloc, addr) = host_of(&v, &instance)?;
    if alloc.machine == v.cluster.identity.machine && ctx.machine.is_some() {
        return super::peer::local_exec(&ctx, &instance, &body.command).await;
    }
    let path = format!("/peer/v1/instances/{app}/{pod}/{}/exec", instance.ordinal);
    let bytes = serde_json::to_vec(&json!({"command": body.command})).map_err(Error::internal)?;
    peer_call(
        &ctx,
        &v,
        (alloc.machine, addr),
        Method::POST,
        &path,
        Bytes::from(bytes),
    )
    .await
}

/// `GET /v1/apps/{app}/jobs/{run}/logs[?attempt=N][&follow=1]` (`run.logs()`): proxied to the
/// machine of the attempt (the latest unless named), which answers from the container or
/// from the end of the log it kept when the container was removed.
async fn job_run_logs(ctx: &ApiContext, v: &Voter<'_>, app: &str, run: &str, r: &Req) -> ApiResult {
    let (job, latest) = v
        .state
        .job_run(app, run)?
        .ok_or_else(|| Error::not_found(format!("job run {app}/{run} not found")))?;
    let attempt = match r.q.get("attempt") {
        Some(a) => a
            .parse::<u32>()
            .map_err(|_| Error::invalid(format!("bad attempt {a:?}")))?,
        None => latest.attempt,
    };
    let machine = v
        .state
        .job_attempt_machine(run, attempt)?
        .ok_or_else(|| Error::not_found(format!("run {run} has no attempt {attempt}")))?
        .ok_or_else(|| Error::not_found(format!("attempt {attempt} of {run} was never placed")))?;
    let rec = v.state.machine(machine)?.ok_or_else(|| {
        Error::not_found(format!(
            "machine {machine} was removed: the logs of attempt {attempt} of {run} went with it"
        ))
    })?;
    // The attempt's instance, named as `state::alloc::job_instance` names it.
    let instance = InstanceId::new(app, format!("{job}.{run}"), attempt);
    let follow = flag(&r.q, "follow");
    if machine == v.cluster.identity.machine && ctx.machine.is_some() {
        return super::peer::local_job_logs(ctx, &instance, follow).await;
    }
    if !rec.reachable {
        return Err(Error::unavailable(format!("machine {machine} is unreachable")).into());
    }
    let path = format!(
        "/peer/v1/jobs/{}/{}/{}/logs{}",
        instance.app,
        instance.pod,
        instance.ordinal,
        if follow { "?follow=1" } else { "" }
    );
    peer_call(
        ctx,
        v,
        (machine, rec.info.advertise),
        Method::GET,
        &path,
        Bytes::new(),
    )
    .await
}

async fn peer_call(
    ctx: &ApiContext,
    v: &Voter<'_>,
    (machine, addr): (MachineId, std::net::SocketAddr),
    method: Method,
    path: &str,
    body: Bytes,
) -> ApiResult {
    let req = Request::builder()
        .method(method)
        .uri(path)
        .header(header::HOST, addr.to_string())
        .header(header::CONTENT_TYPE, "application/json")
        .body(http_body_util::Full::new(body))
        .map_err(|e| Error::invalid(format!("request: {e}")))?;
    let tls = http::member_tls(v.cluster, machine)?;
    let resp = http::send_from(
        crate::api::client::listen_bind(ctx.cfg.listen),
        addr,
        Some(tls),
        req,
        ctx.cfg
            .webhook_timeout
            .max(std::time::Duration::from_secs(30)),
    )
    .await?;
    Ok(http::relay(resp))
}

// ───────────────────────────── machines ─────────────────────────────

fn machine_status(m: &MachineRecord) -> &'static str {
    if !m.joined {
        "joining"
    } else if !m.reachable {
        "unreachable"
    } else {
        match m.state {
            OperationalState::Active => "ready",
            OperationalState::Cordoned => "cordoned",
            OperationalState::Draining => "draining",
            OperationalState::Leaving => "leaving",
        }
    }
}

fn machine_json(
    ctx: &ApiContext,
    v: &Voter<'_>,
    m: &MachineRecord,
    voters: &[MachineId],
) -> crate::Result<Value> {
    let mut out = serde_json::to_value(m).map_err(Error::internal)?;
    let allocs = v.state.allocations_of_machine(m.id)?;
    let allocated = allocated(&allocs);
    let available = available(&m.info.allocatable, &allocated);
    if let Some(o) = out.as_object_mut() {
        o.insert("status".into(), json!(machine_status(m)));
        o.insert("voter".into(), Value::Bool(voters.contains(&m.id)));
        o.insert("allocated".into(), json!(allocated));
        o.insert("available".into(), json!(available));
        o.insert("last_seen".into(), json!(ctx.contact.last(m.id)));
        o.insert("cell".into(), json!(m.info.cell));
        o.insert("labels".into(), json!(m.info.labels));
        o.insert(
            "instances".into(),
            json!(
                allocs
                    .iter()
                    .map(|a| a.instance.to_string())
                    .collect::<Vec<_>>()
            ),
        );
    }
    Ok(out)
}

/// `labels=k=v,k2=v2`.
fn label_filter(q: &HashMap<String, String>) -> Vec<(String, String)> {
    q.get("labels")
        .map(|s| {
            s.split(',')
                .filter_map(|kv| kv.split_once('='))
                .map(|(k, v)| (k.trim().to_string(), v.trim().to_string()))
                .collect()
        })
        .unwrap_or_default()
}

async fn machines_list(State(ctx): State<ApiContext>, r: Req) -> ApiResult {
    let v = voter(&ctx)?;
    let voters = v.raft.membership().voters;
    let mut labels = label_filter(&r.q);
    labels.sort_unstable();
    labels.dedup();
    let cell = r.q.get("cell");
    let status = r.q.get("status");
    let paging = pagination(&ctx, &v, &r, ("machines", cell, status, &labels))?;
    let page = if cell.is_none() && status.is_none() && labels.is_empty() {
        v.state.machines(&paging.request)?
    } else {
        v.state.machines_matching(&paging.request, |m| {
            cell.is_none_or(|cell| m.info.cell.as_ref() == Some(cell))
                && status.is_none_or(|status| machine_status(m) == status.as_str())
                && labels
                    .iter()
                    .all(|(k, val)| m.info.labels.get(k) == Some(val))
        })?
    };
    let mut items = Vec::new();
    for m in &page.items {
        items.push(machine_json(&ctx, &v, m, &voters)?);
    }
    page_response(&paging, items, page.next_page_token)
}

async fn machines_create(_r: Req) -> ApiResult {
    Err(
        Error::invalid("machines are enrolled with `nca join`, never created through the API")
            .into(),
    )
}

async fn machine_get(State(ctx): State<ApiContext>, Path(id): Path<String>, _r: Req) -> ApiResult {
    let v = voter(&ctx)?;
    let id: MachineId = id.parse()?;
    let m = v
        .state
        .machine(id)?
        .ok_or_else(|| Error::not_found(format!("machine {id} not found")))?;
    ok(&machine_json(&ctx, &v, &m, &v.raft.membership().voters)?)
}

fn set_state(id: MachineId, state: OperationalState) -> Command {
    Command::SetMachineState {
        id,
        state: Some(state),
        reachable: None,
        joined: None,
        labels: None,
    }
}

async fn machine_action(
    State(ctx): State<ApiContext>,
    Path(seg): Path<String>,
    r: Req,
) -> ApiResult {
    let v = voter(&ctx)?;
    let (id, action) = split_action(&seg);
    let id: MachineId = id.parse()?;
    let key = r.key()?;
    let cmd = match action {
        Some("cordon") => set_state(id, OperationalState::Cordoned),
        Some("uncordon") => set_state(id, OperationalState::Active),
        Some("drain") => set_state(id, OperationalState::Draining),
        Some("leave") => {
            let b = r.json_or_empty()?;
            let force =
                b.get("force").and_then(Value::as_bool).unwrap_or(false) || flag(&r.q, "force");
            guard_last_voter(&v, id, force)?;
            if force {
                Command::RemoveMachine { id, force: true }
            } else {
                set_state(id, OperationalState::Leaving)
            }
        }
        Some("label") => {
            #[derive(serde::Deserialize)]
            struct LabelBody {
                labels: BTreeMap<String, Option<String>>,
            }
            let b: LabelBody = r.json()?;
            let rec = v
                .state
                .machine(id)?
                .ok_or_else(|| Error::not_found(format!("machine {id} not found")))?;
            let mut labels = rec.info.labels.clone();
            for (k, val) in b.labels {
                if k.is_empty() || k.len() > 253 || k.chars().any(|c| c.is_control() || c == '=') {
                    return Err(Error::invalid(format!("bad label key {k:?}")).into());
                }
                match val {
                    Some(val) if val.len() <= 253 && !val.chars().any(char::is_control) => {
                        labels.insert(k, val);
                    }
                    Some(_) => return Err(Error::invalid("bad label value").into()),
                    None => {
                        labels.remove(&k);
                    }
                }
            }
            Command::SetMachineState {
                id,
                state: None,
                reachable: None,
                joined: None,
                labels: Some(labels),
            }
        }
        _ => return Err(Error::not_found(format!("no machine action {seg:?}")).into()),
    };
    ok(&propose(&v, cmd, key).await?)
}

async fn machine_delete(
    State(ctx): State<ApiContext>,
    Path(id): Path<String>,
    r: Req,
) -> ApiResult {
    let v = voter(&ctx)?;
    let id: MachineId = id.parse()?;
    guard_last_voter(&v, id, flag(&r.q, "force"))?;
    let cmd = if flag(&r.q, "force") {
        Command::RemoveMachine { id, force: true }
    } else {
        set_state(id, OperationalState::Leaving)
    };
    ok(&propose(&v, cmd, r.key()?).await?)
}

// ───────────────────────────── secrets ─────────────────────────────

/// Never `Debug`: the value must not reach a log line.
#[derive(serde::Deserialize)]
struct SecretBody {
    #[serde(default)]
    name: String,
    value: String,
}

const SECRET_MAX: usize = 1 << 20;

async fn secret_write(ctx: &ApiContext, path_name: Option<&str>, r: &Req) -> ApiResult {
    let v = voter(ctx)?;
    let mut b: SecretBody = r.json()?;
    if let Some(p) = path_name {
        if b.name.is_empty() {
            b.name = p.to_string();
        } else if b.name != p {
            return Err(Error::invalid("the body and the path name different secrets").into());
        }
    }
    check_name(&b.name)?;
    if b.value.len() > SECRET_MAX {
        return Err(Error::invalid("secret value larger than 1 MiB").into());
    }
    let ciphertext = v
        .cluster
        .identity
        .keys
        .vault_key()?
        .seal(b.value.as_bytes())?;
    let out = propose(
        &v,
        Command::PutSecret {
            name: b.name.clone(),
            ciphertext,
        },
        r.key()?,
    )
    .await?;
    // CON-019: the version this request committed, never a later rotation's read after the
    // proposal. A replay's retained answer is `done` without a version (apply.rs), so it
    // reads the stored one. The `result` stays `done` either way.
    let version = match out.get("type").and_then(Value::as_str) {
        Some("secret_version") => out.get("version").and_then(Value::as_u64),
        _ => v.state.secret(&b.name)?.map(|s| s.version),
    };
    ok(&json!({"name": b.name, "version": version, "result": {"type": "done"}}))
}

async fn secrets_create(State(ctx): State<ApiContext>, r: Req) -> ApiResult {
    secret_write(&ctx, None, &r).await
}

async fn secret_put(State(ctx): State<ApiContext>, Path(name): Path<String>, r: Req) -> ApiResult {
    secret_write(&ctx, Some(&name), &r).await
}

async fn secrets_list(State(ctx): State<ApiContext>, r: Req) -> ApiResult {
    let v = voter(&ctx)?;
    let paging = pagination(&ctx, &v, &r, "secrets")?;
    let page = v.state.secrets(&paging.request)?;
    let items: Vec<Value> = page
        .items
        .iter()
        .map(|(n, ver)| json!({"name": n, "version": ver}))
        .collect();
    page_response(&paging, items, page.next_page_token)
}

async fn secret_get(State(ctx): State<ApiContext>, Path(name): Path<String>, _r: Req) -> ApiResult {
    let v = voter(&ctx)?;
    let s = v
        .state
        .secret(&name)?
        .ok_or_else(|| Error::not_found(format!("secret {name:?} not found")))?;
    ok(&json!({"name": s.name, "version": s.version}))
}

async fn secret_delete(
    State(ctx): State<ApiContext>,
    Path(name): Path<String>,
    r: Req,
) -> ApiResult {
    let v = voter(&ctx)?;
    ok(&propose(&v, Command::DeleteSecret { name }, r.key()?).await?)
}

// ───────────────────────────── tokens ─────────────────────────────

#[derive(serde::Deserialize, Default)]
#[serde(default)]
struct TokenBody {
    scope: Option<String>,
    role: Option<String>,
    ttl: Option<String>,
    expires_in: Option<String>,
    max_uses: Option<Value>,
}

async fn tokens_create(State(ctx): State<ApiContext>, r: Req) -> ApiResult {
    let v = voter(&ctx)?;
    let b: TokenBody = serde_json::from_value(r.json_or_empty()?)?;
    let max_uses = b
        .max_uses
        .map(|value| {
            serde_json::from_value::<u32>(value)
                .ok()
                .filter(|uses| *uses > 0)
                .ok_or_else(|| Error::invalid("max_uses must be a positive integer"))
        })
        .transpose()?;
    let role = b.scope.or(b.role).unwrap_or_else(|| "read".into());
    if role == "join-control-plane"
        && !matches!(
            &r.caller.0,
            Principal::Local
                | Principal::Token {
                    role: AuthRole::Admin,
                    ..
                }
        )
    {
        return Err(
            Error::forbidden("only an administrator can enroll a control-plane machine").into(),
        );
    }
    let scoped_role = match role.as_str() {
        "admin" | "read" | "join" | "join-control-plane" => None,
        custom => {
            v.raft.read_barrier().await?;
            let role_row = v
                .state
                .resource(Kind::Role, None, custom)?
                .ok_or_else(|| Error::invalid(format!("unknown role {custom:?}")))?;
            let spec: AuthRoleSpec =
                serde_json::from_value(role_row.spec).map_err(Error::internal)?;
            Grants::parse(&spec.permissions)?;
            Some(ScopedRoleBinding {
                role_version: role_row.version,
                membership_idx: v
                    .raft
                    .membership_index()
                    .ok_or_else(|| Error::unavailable("Raft membership is unavailable"))?,
            })
        }
    };
    let expires_at = match b.ttl.or(b.expires_in) {
        Some(duration) => {
            let invalid_ttl = || Error::invalid("ttl must be a positive duration with a unit");
            let duration = duration.trim();
            if duration.as_bytes().last().is_some_and(u8::is_ascii_digit) {
                return Err(invalid_ttl().into());
            }
            let ttl = parse_duration(duration).map_err(|_| invalid_ttl())?;
            if ttl.is_zero() {
                return Err(invalid_ttl().into());
            }
            Some(now_ms().saturating_add(i64::try_from(ttl.as_millis()).unwrap_or(i64::MAX)))
        }
        None => None,
    };
    let t = crate::auth::generate_token();
    let outcome = v
        .raft
        .propose(
            Command::PutToken {
                id: t.id.clone(),
                hash: t.hash.clone(),
                role: role.clone(),
                expires_at,
                uses_left: max_uses,
                scoped_role: scoped_role.clone(),
                v2: None,
            },
            r.key()?,
        )
        .await??;
    if let Outcome::Replayed { response } = outcome {
        // Old records retained only Done and have no ID to recover. A replay never
        // returns a bearer, including when its original response was lost.
        let expiry = response
            .get("expires_at")
            .cloned()
            .unwrap_or_else(|| json!(expires_at));
        return ok(&json!({
            "id": response["id"], "replayed": true, "token": null,
            "scope": response["role"].as_str().unwrap_or(&role),
            "role": response["role"].as_str().unwrap_or(&role),
            "expires_at": expiry, "uses_left": max_uses,
        }));
    }
    if scoped_role.is_some()
        && v.state
            .token_with_role(&t.id)?
            .is_none_or(|(_, role)| role.is_none())
    {
        return Err(
            Error::unavailable("token binding is unavailable at the current role version").into(),
        );
    }
    outcome_json(outcome)?;
    let token = if AuthRole::parse(&role).is_join() {
        let snap_voters = v.raft.membership().voters;
        let mut peers = Vec::new();
        for id in snap_voters {
            if let Some(m) = v.state.machine(id)? {
                peers.push(m.info.advertise);
            }
        }
        crate::auth::JoinToken {
            bearer: t.bearer.clone(),
            ca_fingerprint: v.cluster.identity.keys.ca.fingerprint(),
            peers,
        }
        .encode()
    } else {
        t.bearer.clone()
    };
    ok(&json!({
        "id": t.id, "replayed": false, "token": token, "scope": role, "role": role,
        "expires_at": expires_at, "uses_left": max_uses,
    }))
}

fn token_json(t: &crate::state::TokenRow) -> Value {
    json!({"id": t.id, "scope": t.role, "role": t.role, "expires_at": t.expires_at, "uses_left": t.uses_left})
}

async fn tokens_list(State(ctx): State<ApiContext>, r: Req) -> ApiResult {
    let v = voter(&ctx)?;
    let paging = pagination(&ctx, &v, &r, "tokens")?;
    let page = v.state.tokens(&paging.request)?;
    let items: Vec<Value> = page.items.iter().map(token_json).collect();
    page_response(&paging, items, page.next_page_token)
}

async fn token_get(State(ctx): State<ApiContext>, Path(id): Path<String>, _r: Req) -> ApiResult {
    let v = voter(&ctx)?;
    let t = v
        .state
        .token(&TokenId(id.clone()))?
        .ok_or_else(|| Error::not_found(format!("token {id:?} not found")))?;
    ok(&token_json(&t))
}

async fn token_delete(State(ctx): State<ApiContext>, Path(id): Path<String>, r: Req) -> ApiResult {
    let v = voter(&ctx)?;
    ok(&propose(&v, Command::RevokeToken { id: TokenId(id) }, r.key()?).await?)
}

// ───────────────────────────── webhooks ─────────────────────────────

async fn webhooks_list(State(ctx): State<ApiContext>, r: Req) -> ApiResult {
    if r.daemon_scope {
        let paging = local_pagination(&ctx, &r, "webhooks")?;
        let limit = paging.request.limit.unwrap_or(100) as usize;
        let after = paging.request.page_token.as_deref();
        let mut rows: Vec<_> = crate::webhooks::daemon_list(&ctx.local)?
            .into_iter()
            .filter(|w| after.is_none_or(|name| w.name.as_str() > name))
            .take(limit + 1)
            .collect();
        let next = if rows.len() > limit {
            rows.truncate(limit);
            rows.last().map(|w| w.name.clone())
        } else {
            None
        };
        let items: Vec<_> = rows.iter().map(crate::webhooks::public_json).collect();
        return page_response(&paging, items, next);
    }
    voter(&ctx)?.raft.read_barrier().await?;
    top_list(State(ctx), Kind::Webhook, r).await
}

async fn webhooks_create(State(ctx): State<ApiContext>, r: Req) -> ApiResult {
    if r.daemon_scope {
        let mut w: Webhook = r.json()?;
        w.scope = WebhookScope::Daemon;
        check_name(&w.name)?;
        check_webhook(&mut w)?;
        crate::webhooks::daemon_put(&ctx.local, &w)?;
        return ok(&crate::webhooks::public_json(&w));
    }
    let mut body: Value = r.json()?;
    if let Some(o) = body.as_object_mut() {
        o.insert("scope".into(), json!("cluster"));
    }
    write_value(&ctx, Kind::Webhook, None, body, &r).await
}

async fn write_value(
    ctx: &ApiContext,
    kind: Kind,
    path_name: Option<&str>,
    body: Value,
    r: &Req,
) -> ApiResult {
    let v = voter(ctx)?;
    let (name, spec) = validate_spec(kind, None, path_name, body)?;
    admit_rows(
        ctx,
        &v,
        &crate::state::put_rows(kind, None, &name, &spec)?,
        false,
    )
    .await?;
    let expected_version = resource_write_guard(kind, path_name, r)?;
    let out = propose(
        &v,
        Command::PutResource {
            kind,
            app: None,
            name,
            spec,
            expected_version,
            observed_at: None,
        },
        r.key()?,
    )
    .await?;
    ok(&out)
}

async fn webhook_get(State(ctx): State<ApiContext>, Path(name): Path<String>, r: Req) -> ApiResult {
    if r.daemon_scope {
        let w = crate::webhooks::daemon_get(&ctx.local, &name)?
            .ok_or_else(|| Error::not_found(format!("webhook {name:?} not found")))?;
        return ok(&crate::webhooks::public_json(&w));
    }
    top_get(State(ctx), Kind::Webhook, Path(name), r).await
}

async fn webhook_put(State(ctx): State<ApiContext>, Path(name): Path<String>, r: Req) -> ApiResult {
    if r.daemon_scope {
        let mut w: Webhook = r.json()?;
        if w.name.is_empty() {
            w.name = name.clone();
        }
        if w.name != name {
            return Err(Error::invalid("the body and the path name different webhooks").into());
        }
        check_name(&w.name)?;
        w.scope = WebhookScope::Daemon;
        check_webhook(&mut w)?;
        crate::webhooks::daemon_put(&ctx.local, &w)?;
        return ok(&crate::webhooks::public_json(&w));
    }
    let mut body: Value = r.json()?;
    if let Some(o) = body.as_object_mut() {
        o.insert("scope".into(), json!("cluster"));
    }
    write_value(&ctx, Kind::Webhook, Some(&name), body, &r).await
}

async fn webhook_delete(
    State(ctx): State<ApiContext>,
    Path(name): Path<String>,
    r: Req,
) -> ApiResult {
    if r.daemon_scope {
        crate::webhooks::daemon_delete(&ctx.local, &name)?;
        return ok(&json!({"type": "done"}));
    }
    top_delete(State(ctx), Kind::Webhook, Path(name), r).await
}

async fn webhook_action(
    State(ctx): State<ApiContext>,
    Path(seg): Path<String>,
    r: Req,
) -> ApiResult {
    let (name, action) = split_action(&seg);
    if action != Some("test") {
        return Err(Error::not_found(format!("no webhook action {seg:?}")).into());
    }
    let (w, secret) = if r.daemon_scope {
        let w = crate::webhooks::daemon_get(&ctx.local, name)?
            .ok_or_else(|| Error::not_found(format!("webhook {name:?} not found")))?;
        let s = crate::webhooks::daemon_secret(&w);
        (w, s)
    } else {
        let v = voter(&ctx)?;
        let row = v
            .state
            .resource(Kind::Webhook, None, name)?
            .ok_or_else(|| Error::not_found(format!("webhook {name:?} not found")))?;
        let w: Webhook = serde_json::from_value(row.spec)
            .map_err(|e| Error::internal(format!("stored webhook: {e}")))?;
        let s = crate::webhooks::cluster_secret(v.state, v.cluster.identity.keys.vault_key()?, &w)?;
        (w, s)
    };
    let event = Event {
        seq: 0,
        event_type: "webhook.test".into(),
        ts: now_ms(),
        data: json!({"webhook": w.name}),
    };
    let attempt = crate::webhooks::admit_test(&ctx.local, &w.name, r.daemon_scope)?;
    let status =
        crate::webhooks::deliver_test(&w.url, secret.as_deref(), &event, ctx.cfg.webhook_timeout)
            .await;
    crate::webhooks::finish_test(&ctx.local, attempt, &status)?;
    match status {
        Ok(code) => ok(&json!({"status": code, "ok": (200..300).contains(&code)})),
        Err(e) => ok(&json!({"status": null, "ok": false, "error": e.message})),
    }
}

async fn webhook_deliveries(
    State(ctx): State<ApiContext>,
    Path(name): Path<String>,
    r: Req,
) -> ApiResult {
    let paging = local_pagination(&ctx, &r, ("webhook_deliveries", r.daemon_scope, &name))?;
    let page = crate::webhooks::delivery_page(&ctx.local, &name, &paging.request)?;
    page_response(&paging, page.items, page.next_page_token)
}

// ───────────────────────────── events ─────────────────────────────

async fn events(State(ctx): State<ApiContext>, r: Req) -> ApiResult {
    let mut types: Vec<String> =
        r.q.get("types")
            .map(|s| {
                s.split(',')
                    .map(|t| t.trim().to_string())
                    .filter(|t| !t.is_empty())
                    .collect()
            })
            .unwrap_or_default();
    if types.len() > 64 {
        return Err(Error::invalid("at most 64 event types").into());
    }
    types.sort_unstable();
    types.dedup();
    let daemon = r.q.get("scope").is_some_and(|s| s == "daemon");
    let follow = flag(&r.q, "follow") && r.q.contains_key("follow");
    let paging = if !follow || r.q.contains_key("page_token") {
        let scope = ("events", &types);
        Some(if daemon {
            local_pagination(&ctx, &r, scope)?
        } else {
            pagination(&ctx, &voter(&ctx)?, &r, scope)?
        })
    } else {
        None
    };
    // Authenticate continuation before considering the alternate explicit cursor.
    let cursor: u64 = match paging
        .as_ref()
        .and_then(|page| page.request.page_token.as_ref())
        .or_else(|| r.q.get("cursor").filter(|s| !s.is_empty()))
    {
        Some(s) => s
            .parse()
            .map_err(|_| Error::invalid("cursor must be an event sequence number"))?,
        None => 0,
    };
    let (log, cluster_id) = match &ctx.cluster {
        Some(c) => (c.events.clone(), Some(c.identity.cluster)),
        None if daemon => (
            crate::events::EventLog {
                raft: None,
                state: None,
                local: ctx.local.clone(),
            },
            None,
        ),
        None => return Err(Error::unavailable("this daemon is not initialised").into()),
    };
    if daemon && !matches!(r.caller.0, Principal::Local) {
        return Err(Error::forbidden("daemon events are read on the local socket").into());
    }
    let render = move |e: &Event| -> Value {
        json!({
            "id": e.seq, "seq": e.seq, "cursor": e.seq, "type": e.event_type,
            "ts": e.ts, "timestamp": e.ts, "data": e.data,
            "cluster_id": cluster_id, "cell": null,
        })
    };
    if !follow {
        let paging = paging.as_ref().expect("list always initializes pagination");
        let limit = paging.request.limit.unwrap_or(100);
        let page = log.page(cursor, &types, limit, daemon)?;
        let items: Vec<Value> = page.items.iter().map(&render).collect();
        return page_response(paging, items, page.next_page_token);
    }
    // Check the cursor up front so an old one is a 404, not a stream that ends at once.
    if daemon {
        log.list_local(cursor, &types, 1)?;
    } else {
        log.list(cursor, &types, 1)?;
    }
    let rx = if daemon {
        log.watch_local(cursor, types)
    } else {
        log.watch(cursor, types)
    };
    let stream = futures_util::stream::unfold(rx, move |mut rx| {
        let render = render.clone();
        async move {
            // An empty line every 15 s keeps idle connections and proxies open.
            let item = match tokio::time::timeout(KEEPALIVE, rx.recv()).await {
                Err(_) => return Some((Ok::<_, std::io::Error>(Bytes::from_static(b"\n")), rx)),
                Ok(item) => item?,
            };
            let line = match item {
                Ok(e) => render(&e),
                Err(e) => serde_json::to_value(e.body("stream")).unwrap_or(Value::Null),
            };
            let mut bytes = serde_json::to_vec(&line).unwrap_or_default();
            bytes.push(b'\n');
            Some((Ok::<_, std::io::Error>(Bytes::from(bytes)), rx))
        }
    });
    let mut resp = Response::new(Body::from_stream(stream));
    resp.headers_mut().insert(
        header::CONTENT_TYPE,
        HeaderValue::from_static("application/x-ndjson"),
    );
    Ok(resp)
}

// ───────────────────────────── local socket only ─────────────────────────────

async fn local_status(State(ctx): State<ApiContext>, _r: Req) -> ApiResult {
    let body = match &ctx.cluster {
        None => json!({"initialised": false, "version": crate::VERSION}),
        Some(c) => {
            let leader = c.raft.as_ref().and_then(|r| r.leader());
            // FT-036: answered from this daemon's memory only, never through the log or
            // another machine. `view_age_ms`: time since a voter last answered this
            // machine's view poll.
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
            // FT-036: the last leader this machine knew of, on every call: its own Raft's
            // now, else the one its cached view names, else the last one recorded (a view a
            // leaderless voter builds names none).
            use crate::machine::view::KnownLeader;
            if let Some(l) = &leader {
                c.view.note_leader(
                    &ctx.local,
                    KnownLeader {
                        id: Some(l.id),
                        addr: json!(l.addr),
                    },
                );
            }
            let known = c.view.last_leader();
            let known_id = known.as_ref().and_then(|k| {
                k.id.or_else(|| {
                    let addr: std::net::SocketAddr = k.addr.as_str()?.parse().ok()?;
                    leader_at(c, addr)
                })
            });
            json!({
                "initialised": true,
                "version": crate::VERSION,
                "machine": c.identity.machine,
                "cluster_id": c.identity.cluster,
                "voter": c.group_state().is_some(),
                "role": role,
                "leader": leader.as_ref().map(|l| l.id).or(known_id),
                "leader_addr": leader
                    .as_ref()
                    .map(|l| json!(l.addr))
                    .or_else(|| known.map(|k| k.addr)),
                "view_cursor": c.view.current().map(|v| v.cursor),
                "view_age_ms": c.view.age_ms(),
            })
        }
    };
    ok(&body)
}

/// The machine advertising `addr`, for a last known leader recorded without its id: a Raft
/// member's address or this machine's own. (A peer route carries a host IP only, which
/// several machines may share, so it names no leader.)
fn leader_at(c: &crate::NodeCluster, addr: std::net::SocketAddr) -> Option<MachineId> {
    if let Some(raft) = &c.raft {
        let m = raft.membership();
        if let Some(id) = m
            .voters
            .iter()
            .chain(m.learners.iter())
            .find(|id| raft.node_addr(**id) == Some(addr))
        {
            return Some(*id);
        }
    }
    let view = c.view.current()?;
    (view.record.info.advertise == addr).then_some(view.record.id)
}

/// EDGE-003: the cluster this daemon is enrolled in, by name when known, always by id.
fn enrolled_cluster(c: &crate::NodeCluster) -> String {
    let name = c
        .group_state()
        .and_then(|s| s.settings().ok().flatten())
        .map(|s| s.name)
        .or_else(|| c.view.current().map(|v| v.settings.name.clone()));
    match name {
        Some(n) => format!("cluster {n:?} (id {})", c.identity.cluster),
        None => format!("cluster {}", c.identity.cluster),
    }
}

async fn local_init(State(ctx): State<ApiContext>, r: Req) -> ApiResult {
    if let Some(c) = &ctx.cluster {
        return Err(Error::conflict(format!(
            "this machine already belongs to {}; nca init does not start another cluster here",
            enrolled_cluster(c)
        ))
        .into());
    }
    let enrol = ctx
        .enrol
        .as_ref()
        .ok_or_else(|| Error::unavailable("enrolment is not available on this daemon"))?;
    let opts: crate::cluster::InitOptions = r.json()?;
    ok(&enrol.init(opts).await?)
}

async fn local_join(State(ctx): State<ApiContext>, r: Req) -> ApiResult {
    if let Some(c) = &ctx.cluster {
        return Err(Error::conflict(format!(
            "this machine is already enrolled in {}",
            enrolled_cluster(c)
        ))
        .into());
    }
    let enrol = ctx
        .enrol
        .as_ref()
        .ok_or_else(|| Error::unavailable("enrolment is not available on this daemon"))?;
    let opts: crate::cluster::JoinOptions = r.json()?;
    let id = enrol.join(opts).await?;
    ok(&json!({"machine": id}))
}

/// `GET /v1/backup`: `cluster::backup` into a private temporary file, streamed back as raw
/// bytes. The file is unlinked as soon as it is open.
async fn backup_download(State(ctx): State<ApiContext>, r: Req) -> ApiResult {
    if !matches!(
        r.caller.0,
        Principal::Local
            | Principal::Token {
                role: AuthRole::Admin,
                ..
            }
    ) {
        return Err(Error::forbidden("a backup needs an admin token").into());
    }
    let v = voter(&ctx)?;
    let path = ctx
        .cfg
        .data_dir
        .join(format!("backup-{}.tmp", uuid::Uuid::new_v4().simple()));
    let res = crate::cluster::backup(v.cluster, &path).await;
    let file = match res {
        Ok(()) => tokio::fs::File::open(&path).await,
        Err(e) => {
            let _ = tokio::fs::remove_file(&path).await;
            return Err(e.into());
        }
    };
    let _ = tokio::fs::remove_file(&path).await;
    let file = file.map_err(|e| Error::internal(format!("backup file: {e}")))?;
    let stream = futures_util::stream::unfold(file, |mut f| async move {
        use tokio::io::AsyncReadExt;
        let mut buf = vec![0u8; 64 * 1024];
        match f.read(&mut buf).await {
            Ok(0) => None,
            Ok(n) => {
                buf.truncate(n);
                Some((Ok::<_, std::io::Error>(Bytes::from(buf)), f))
            }
            Err(e) => Some((Err(e), f)),
        }
    });
    let mut resp = Response::new(Body::from_stream(stream));
    resp.headers_mut().insert(
        header::CONTENT_TYPE,
        HeaderValue::from_static("application/octet-stream"),
    );
    Ok(resp)
}

async fn local_backup(State(ctx): State<ApiContext>, r: Req) -> ApiResult {
    #[derive(serde::Deserialize)]
    struct BackupBody {
        path: std::path::PathBuf,
    }
    let b: BackupBody = r.json()?;
    if !b.path.is_absolute() {
        return Err(Error::invalid("backup path must be absolute").into());
    }
    let cluster = ctx
        .cluster
        .as_ref()
        .ok_or_else(|| Error::unavailable("this daemon is not initialised"))?;
    if cluster.group_state().is_none() {
        return Err(Error::unavailable("run the backup on a voter").into());
    }
    crate::cluster::backup(cluster, &b.path).await?;
    ok(&json!({"path": b.path}))
}

async fn restore_authority(State(ctx): State<ApiContext>, r: Req) -> ApiResult {
    if !matches!(
        r.caller.0,
        Principal::Local
            | Principal::Token {
                role: AuthRole::Admin,
                ..
            }
    ) {
        return Err(Error::forbidden("restore authority requires an administrator").into());
    }
    let voter = voter(&ctx)?;
    ok(&crate::cluster::export_restore_authority(voter.cluster).await?)
}
