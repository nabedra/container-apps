//! Admin API routes, access checks and version handshake. See `docs/api/v3.md`.
//! Request identifiers and the error envelope are set by `http::request_id`.
//!
//! Gate order for every route: a `/v3/local/...` route (and `GET /v3/events?scope=daemon`)
//! is served on the Unix socket only; then the daemon must be initialised and a
//! control-plane machine (a worker's socket serves `/v3/local/...` only and says so); a
//! controller outside the serving group relays the request to a voter, a keyless call on its
//! Unix socket as its local operator (`admin`),
//! which the voter accepts only from a control-plane certificate on `/peer/v1/admin`;
//! `POST /v3/join` needs a join token and is checked by the join itself; every other route
//! authenticates the bearer (401) and checks the caller's scope against the route's gate
//! (403) before the body is read. A streamed answer authenticates its bearer again while it
//! lasts ([`WhileAuthenticated`]).

pub mod apps_read; // P3 (P8: deliveries, P9: app_metrics)
pub mod apps_write; // P2 (P9: metrics_push)
pub mod batch;
pub mod certificates; // 1.2.1 P2
pub mod crons; // P4
pub mod deploy; // P2
pub mod deployments; // P2
pub mod events; // P5
pub mod info; // P1
pub mod links; // 1.2.5 cluster links
pub mod local; // P0 (unowned routes, see the file)
pub mod machine_scale; // 1.2.2
pub mod machines; // P6 (P9: cluster_metrics, metrics)
mod placements;
pub mod runs; // P4 (P10: run usage)
pub mod sandboxes;
pub mod scope; // P1
pub mod secrets; // P5
pub mod shortages; // 1.2.6
pub mod tokens; // P1
pub mod update; // 1.2.4
pub mod usage_webhook; // 1.2.3
pub mod volumes; // P7
pub mod webhooks; // P5

pub mod quotas; // 1.2.3 label quotas and the billing scope

use super::ApiContext;
use super::http::{self, ApiError, ApiResult, Caller, ConnInfo};
use crate::auth::Principal;
use crate::contract::wire::Scope;
use crate::contract::{
    API_VERSION_HEADER, API_VERSION_STR, CLUSTER_ID_HEADER, DAEMON_VERSION_HEADER,
};
use crate::error::Error;
use crate::types::{TokenId, now_ms};
use axum::Router;
use axum::body::{Body, Bytes};
use axum::extract::{ConnectInfo, DefaultBodyLimit, FromRequest, MatchedPath, State};
use axum::http::{HeaderMap, HeaderValue, Method, Request, Response};
use axum::middleware::Next;
use axum::response::IntoResponse;
use axum::routing::{delete, get, post};
use hyper::body::Body as _;
use std::collections::HashMap;
use std::pin::Pin;
use std::task::{Context, Poll};
use std::time::Duration;

/// Prefix of admin requests relayed by a member to a voter (`api::relay`).
const RELAY_PREFIX: &str = "/peer/v1/admin";
const NOT_INITIALISED: &str = "this daemon is not initialised: run `nca setup` or `nca join`";
/// The answer of a worker's Unix socket to a cluster call. A worker never
/// relays one: anyone who can enrol a worker (an `infrastructure` key can) would otherwise be
/// cluster admin through its socket.
const WORKER_SOCKET: &str = "this machine is a worker: its local socket serves only this \
     machine's commands (`nca status`, `setup`, `join`, `machine leave`, `local-webhook`, `events \
     --daemon`); run cluster commands against a controller with an API key: `nca context add \
     NAME --endpoint https://<controller> --api-key-stdin`, then `nca --context NAME ...`";

// ───────────────────────────── routes ─────────────────────────────

pub fn router(ctx: ApiContext) -> Router {
    let r: Router<ApiContext> = Router::new()
        // cluster
        .route("/v3/info", get(info::info))
        .route("/v3/cluster/status", get(info::cluster_status))
        .route("/v3/cluster/resources", get(machines::cluster_resources))
        .route("/v3/cluster/metrics", get(machines::cluster_metrics))
        .route("/v3/deploy", post(batch::deploy))
        .route("/v3/deployments/{deployment_id}", get(deployments::get))
        .route("/v3/events", get(events::events))
        .route("/v3/backup", get(local::backup_download))
        .route("/v3/restore-authority", get(local::restore_authority))
        .route(
            "/v3/sandboxes",
            get(sandboxes::list).post(sandboxes::create),
        )
        .route(
            "/v3/sandboxes/{name}",
            get(sandboxes::get)
                .post(sandboxes::action)
                .delete(sandboxes::remove),
        )
        .route("/v3/sandbox-snapshots", get(sandboxes::snapshots))
        .route("/v3/sandboxes/{name}/urls", post(sandboxes::url))
        .merge(super::sandbox::routes())
        .route(
            "/v3/sandbox-snapshots/{name}",
            delete(sandboxes::remove_snapshot),
        )
        // apps
        .route("/v3/apps", get(apps_write::list))
        .route(
            "/v3/apps/{app_id}",
            get(apps_write::get)
                .delete(apps_write::remove)
                .post(apps_write::action),
        )
        .route("/v3/apps/{app_id}/status", get(apps_read::status))
        .route(
            "/v3/apps/{app_id}/metrics",
            get(apps_read::app_metrics).post(apps_write::metrics_push),
        )
        .route("/v3/apps/{app_id}/pods", get(apps_read::pods))
        .route("/v3/apps/{app_id}/logs", get(apps_read::logs))
        .route("/v3/apps/{app_id}/history", get(apps_write::history))
        .route("/v3/apps/{app_id}/sources", get(apps_write::sources))
        // machines
        .route("/v3/machines", get(machines::list))
        .route("/v3/machines:invite", post(machines::invite))
        .route("/v3/machines:plan", post(placements::plan))
        .route("/v3/machines:claim", post(placements::claim))
        .route("/v3/machines:invite-default", get(tokens::invite_default))
        .route(
            "/v3/machines/{id}",
            get(machines::get)
                .post(machines::action)
                .delete(machines::remove),
        )
        .route("/v3/machines/{id}/metrics", get(machines::metrics))
        .route("/v3/machines/{id}/pods", get(machines::pods))
        .route("/v3/machines/{id}/drain", get(machines::drain_status))
        // volumes
        .route("/v3/volumes", get(volumes::list))
        .route(
            "/v3/volumes/{volume_id}",
            get(volumes::get)
                .post(volumes::answer)
                .delete(volumes::remove),
        )
        // tokens
        .route("/v3/tokens", get(tokens::list).post(tokens::create))
        .route(
            "/v3/tokens/{id}",
            post(tokens::confirm).delete(tokens::revoke),
        )
        // secrets
        .route("/v3/secrets", get(secrets::list))
        .route(
            "/v3/secrets/{name}",
            get(secrets::get).put(secrets::put).delete(secrets::remove),
        )
        // The empty name, which `{name}` does not match: refused by the handler's name check.
        .route(
            "/v3/secrets/",
            get(secrets::get).put(secrets::put).delete(secrets::remove),
        )
        // 1.2.1 certificates
        .route(
            "/v3/certificates",
            get(certificates::list).post(certificates::add),
        )
        .route(
            "/v3/certificates/{id}",
            get(certificates::get).delete(certificates::remove),
        )
        // 1.2.3 label quotas
        .route("/v3/quotas", get(quotas::list))
        .route(
            "/v3/quotas/{key}/{value}",
            get(quotas::get).put(quotas::put).delete(quotas::remove),
        )
        // 1.2.5 cluster links
        .route("/v3/links", get(links::list).post(links::add))
        .route("/v3/links/{id}", delete(links::remove))
        // crons and runs
        .route("/v3/jobs", get(crons::list))
        .route(
            "/v3/jobs/{cron_id}",
            get(crons::get).delete(crons::remove).post(crons::action),
        )
        .route("/v3/jobs/{cron_id}/runs", post(runs::trigger))
        .route("/v3/runs", get(runs::list))
        .route("/v3/runs/{run_id}", get(runs::get).post(runs::action))
        .route("/v3/runs/{run_id}/logs", get(runs::logs))
        // webhooks
        .route("/v3/webhooks", get(webhooks::list))
        .route(
            "/v3/webhooks/{name}",
            get(webhooks::get)
                .delete(webhooks::remove)
                .post(webhooks::action),
        )
        .route("/v3/webhooks/{name}/deliveries", get(webhooks::deliveries))
        .route(
            "/v3/machine-scale",
            get(machine_scale::get).delete(machine_scale::remove),
        )
        // 1.2.6
        .route("/v3/shortages/{shortage_id}", post(shortages::failed))
        .route(
            "/v3/usage-webhook",
            get(usage_webhook::get).delete(usage_webhook::remove),
        )
        .route("/v3/usage-webhook:test", post(usage_webhook::test))
        .route("/v3/update", get(update::get))
        .route("/v3/update:start", post(update::start))
        // local socket only
        .route("/v3/local/status", get(local::status))
        .route("/v3/local/init", post(local::init))
        .route("/v3/local/join", post(local::join))
        .route("/v3/local/leave", post(local::leave))
        .route("/v3/local/backup", post(local::backup))
        .route(
            "/v3/local/webhooks",
            get(webhooks::local_list).post(webhooks::local_create),
        )
        .route(
            "/v3/local/webhooks/{name}",
            get(webhooks::local_get)
                .put(webhooks::local_put)
                .delete(webhooks::local_remove)
                .post(webhooks::local_action),
        )
        .route(
            "/v3/local/webhooks/{name}/deliveries",
            get(webhooks::local_deliveries),
        )
        // daemon to daemon
        .route("/v3/join", post(join));
    // extend here: P0 only (new routes go through the foundation's route table)

    r.route_layer(axum::middleware::from_fn_with_state(ctx.clone(), auth))
        .layer(DefaultBodyLimit::max(http::ADMIN_BODY_LIMIT))
        .with_state(ctx)
}

// ───────────────────────────── scope gate ─────────────────────────────

/// The minimum a route requires.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Gate {
    Sandbox,
    /// `A`.
    Admin,
    /// `R` (admin too).
    Read,
    /// `R I`.
    ReadOrInfra,
    /// `I` (admin too). Worker-only limits of `infrastructure` are the handler's check.
    InfraOrAdmin,
    /// `POST /v3/tokens/{id}:confirm`: a scope that can issue tokens; the handler checks
    /// that the caller created this one.
    TokenCreator,
    /// The Unix socket (`Principal::Local`) only; `403` over TLS.
    Local,
    /// `POST /v3/join`: a join token, checked by the join itself.
    Join,
}

impl Gate {
    pub fn allows(self, scope: Scope) -> bool {
        use Scope::*;
        match self {
            Gate::Admin => scope == Admin,
            Gate::Sandbox => matches!(scope, Admin | Sandbox),
            Gate::Read => matches!(scope, Admin | Read),
            Gate::ReadOrInfra => matches!(scope, Admin | Read | Infrastructure),
            Gate::InfraOrAdmin | Gate::TokenCreator => matches!(scope, Admin | Infrastructure),
            Gate::Local | Gate::Join => false,
        }
    }
}

/// The actions (`POST {item}:{verb}`) of each item route.
const VERBS: &[(&str, &[&str])] = &[
    ("/v3/sandboxes/{name}", &["resize", "sleep", "fork", "save"]),
    (
        "/v3/apps/{app_id}",
        &[
            "start",
            "stop",
            "restart",
            "rollback",
            "promote",
            "redeploy",
            "set-max-runtime",
        ],
    ),
    ("/v3/machines/{id}", &["label", "drain"]),
    ("/v3/volumes/{volume_id}", &["done", "failed"]),
    ("/v3/shortages/{shortage_id}", &["failed"]),
    ("/v3/tokens/{id}", &["confirm"]),
    ("/v3/jobs/{cron_id}", &["pause", "resume"]),
    ("/v3/runs/{run_id}", &["cancel"]),
    ("/v3/webhooks/{name}", &["test"]),
    ("/v3/local/webhooks/{name}", &["test"]),
];

/// The gate of one request: `template` is the matched route.
pub fn gate(
    method: &Method,
    template: &str,
    verb: Option<&str>,
    query: &HashMap<String, String>,
) -> Gate {
    use Gate::*;
    let t = template;
    if matches!(t, "/v3/sandboxes" | "/v3/sandbox-snapshots")
        || t.starts_with("/v3/sandboxes/")
        || t.starts_with("/v3/sandbox-snapshots/")
    {
        return Sandbox;
    }
    if t == "/v3/join" {
        return Join;
    }
    if t.starts_with("/v3/local/")
        || (t == "/v3/events" && query.get("scope").is_some_and(|s| s == "daemon"))
    {
        return Local;
    }
    if *method == Method::GET || *method == Method::HEAD {
        return match t {
            "/v3/tokens" | "/v3/backup" | "/v3/restore-authority" | "/v3/update" => Admin,
            "/v3/info"
            | "/v3/machines:invite-default"
            | "/v3/cluster/status"
            | "/v3/cluster/resources"
            | "/v3/volumes"
            | "/v3/volumes/{volume_id}"
            | "/v3/machine-scale" => ReadOrInfra,
            _ if t == "/v3/machines" || t.starts_with("/v3/machines/") => ReadOrInfra,
            _ => Read,
        };
    }
    match (t, verb) {
        ("/v3/machines:invite", _) => InfraOrAdmin,
        ("/v3/machines/{id}", Some("drain")) => InfraOrAdmin,
        ("/v3/machines/{id}", None) if *method == Method::DELETE => InfraOrAdmin,
        ("/v3/volumes/{volume_id}", Some(_)) => InfraOrAdmin,
        ("/v3/shortages/{shortage_id}", Some(_)) => InfraOrAdmin,
        ("/v3/tokens/{id}", Some("confirm")) => TokenCreator,
        _ => Admin,
    }
}

/// The item a request names (last path segment, percent-decoded) and its action verb.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Target {
    pub id: Option<String>,
    pub verb: Option<String>,
}

/// The caller's scope, set by [`auth`] (`admin` for the Unix socket).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct CallerScope(pub Scope);

fn strip_relay(p: &str) -> &str {
    p.strip_prefix(RELAY_PREFIX).unwrap_or(p)
}

/// Splits `POST {item}:{verb}` for routes with actions; an unknown verb is `404`. A route
/// ending in `/` names the empty item.
fn target(method: &Method, template: &str, path: &str) -> crate::Result<Target> {
    if !template.ends_with('}') && !template.ends_with('/') {
        return Ok(Target::default());
    }
    let raw = path.rsplit('/').next().unwrap_or("");
    let verbs = VERBS.iter().find(|(t, _)| *t == template).map(|(_, v)| *v);
    match verbs {
        Some(verbs) if *method == Method::POST => {
            let Some((id, verb)) = raw.rsplit_once(':') else {
                return Err(Error::not_found(format!(
                    "POST {template} needs an action (one of: {})",
                    verbs.join(", ")
                )));
            };
            if !verbs.contains(&verb) {
                return Err(Error::not_found(format!(
                    "no action {verb:?} on {template} (one of: {})",
                    verbs.join(", ")
                )));
            }
            Ok(Target {
                id: Some(percent_decode(id)),
                verb: Some(verb.to_string()),
            })
        }
        _ => Ok(Target {
            id: Some(percent_decode(raw)),
            verb: None,
        }),
    }
}

/// RFC 3986 percent-decoding of one path segment (`+` stays `+`).
fn percent_decode(s: &str) -> String {
    let b = s.as_bytes();
    let mut out = Vec::with_capacity(b.len());
    let mut i = 0;
    while i < b.len() {
        if b[i] == b'%' {
            let hex = b
                .get(i + 1..i + 3)
                .and_then(|h| std::str::from_utf8(h).ok())
                .and_then(|h| u8::from_str_radix(h, 16).ok());
            if let Some(v) = hex {
                out.push(v);
                i += 3;
                continue;
            }
        }
        out.push(b[i]);
        i += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}

// ───────────────────────────── authentication ─────────────────────────────

/// (1.2.5) A request of a cluster link, by the link's id: the leader's loop puts it on the
/// requests a website gave it and serves them with this router. It is an extension of the
/// request, so nothing that arrives on a socket can carry it. Such a request has no other
/// identity: its bearer and every other credential on it are ignored.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct LinkCaller(pub String);

/// What [`authenticate`] learnt of a request before it answered.
#[derive(Default)]
struct Seen {
    /// `METHOD template[:verb]`, once the route is known.
    route: Option<String>,
    /// The caller, once known.
    principal: Option<Principal>,
    /// A key that is not valid, refused with `403` (a socket-only route over TCP).
    bad_key: bool,
    /// The bearer this machine authenticated the caller with, once the request is let in.
    bearer: Option<String>,
}

/// Authenticates and serves one request. A `403` to a caller whose key was verified (or to
/// the Unix socket) writes an audit line on the machine that decided it: a request relayed
/// to a voter is refused, and written, by the voter. A `401` is counted against the TCP
/// peer's address (`audit::unauthenticated`) by the daemon the client reached: a voter does
/// not count a request another controller relayed to it, the relaying controller counts the
/// voter's `401` against its own client. A key that is not valid on a socket-only route is
/// answered `403` like any other key and counted as a `401` would be.
async fn auth(State(ctx): State<ApiContext>, req: Request<Body>, next: Next) -> Response<Body> {
    let request_id = req
        .extensions()
        .get::<http::RequestId>()
        .map(|r| r.0.clone())
        .unwrap_or_default();
    let client = if req.extensions().get::<super::peer::PeerMachine>().is_some() {
        None
    } else {
        req.extensions()
            .get::<ConnectInfo<ConnInfo>>()
            .and_then(|c| c.0.remote)
    };
    let mut seen = Seen::default();
    let resp = match authenticate(&ctx, req, &mut seen).await {
        Ok(Ok(req)) => {
            let resp = next.run(req).await;
            match seen.bearer.take() {
                Some(bearer) => WhileAuthenticated::wrap(resp, &ctx, bearer, &request_id),
                None => resp,
            }
        }
        // The voter that serves a relayed stream ends it.
        Ok(Err(relayed)) => relayed,
        Err(e) => ApiError(e).into_response(),
    };
    match resp.status() {
        axum::http::StatusCode::FORBIDDEN => {
            if resp.extensions().get::<http::Relayed>().is_none() {
                match seen {
                    Seen {
                        route: Some(route),
                        principal: Some(principal),
                        ..
                    } => crate::api::audit::refused(&principal, &route, &request_id),
                    Seen {
                        route: Some(route),
                        bad_key: true,
                        ..
                    } => crate::api::audit::unauthenticated(client, &route),
                    _ => {}
                }
            }
        }
        axum::http::StatusCode::UNAUTHORIZED => {
            if let Some(route) = seen.route {
                crate::api::audit::unauthenticated(client, &route);
            }
        }
        _ => {}
    }
    resp
}

/// `Ok(Ok(req))`: serve here; `Ok(Err(resp))`: relayed from a voter. `seen` gets the route
/// (`METHOD template[:verb]`) before the bearer is read, and the caller once known.
async fn authenticate(
    ctx: &ApiContext,
    mut req: Request<Body>,
    seen: &mut Seen,
) -> crate::Result<std::result::Result<Request<Body>, Response<Body>>> {
    let template = req
        .extensions()
        .get::<MatchedPath>()
        .map(|m| strip_relay(m.as_str()).to_string())
        .ok_or_else(|| Error::not_found("no such route"))?;
    let path = strip_relay(req.uri().path()).to_string();
    let query = http::query_map(req.uri().query());
    let target = target(req.method(), &template, &path)?;
    let gate = gate(req.method(), &template, target.verb.as_deref(), &query);
    let link = req.extensions().get::<LinkCaller>().cloned();
    let forwarded = req.extensions().get::<super::peer::PeerMachine>().is_some();
    let local = !forwarded
        && req
            .extensions()
            .get::<ConnectInfo<ConnInfo>>()
            .is_some_and(|c| c.0.is_local_socket());
    let method = crate::api::audit::method_name(req.method());
    seen.route = Some(match &target.verb {
        Some(verb) => format!("{method} {template}:{verb}"),
        None => format!("{method} {template}"),
    });
    if let Some(LinkCaller(id)) = link {
        let (_, state) = voter(ctx)?;
        // The link's token row, by its id: gone with the link.
        let id = TokenId(id);
        let scope = state
            .token_record(&id)?
            .filter(|t| t.usable(now_ms()))
            .map(|t| t.scope)
            .ok_or_else(|| Error::unauthenticated("this cluster link was removed"))?;
        let principal = Principal::Token { id, scope };
        seen.principal = Some(principal.clone());
        links::check_allowed(req.method(), &template, target.verb.as_deref(), gate)?;
        req.headers_mut().remove(axum::http::header::AUTHORIZATION);
        return authorize(state, req, principal, gate, &template, target).map(Ok);
    }
    let bearer = http::bearer(req.headers())?;

    if gate == Gate::Local {
        if !local {
            // The same answer for any key, or none. A machine that holds the cluster's state
            // checks the key only to name a valid one in the refusal line and to count one
            // that is not valid as a `401` would be; the others hold no keys to check.
            if let Some(b) = bearer.as_deref()
                && let Some(cluster) = &ctx.cluster
                && let Some(state) = cluster.group_state()
            {
                match scope::authenticate_bearer(cluster, state, b) {
                    Ok(principal) => seen.principal = Some(principal),
                    Err(e) => seen.bad_key = e.code == crate::error::ErrorCode::Unauthenticated,
                }
            }
            return Err(Error::forbidden("only on the local Unix socket"));
        }
        seen.principal = Some(Principal::Local);
        req.extensions_mut().insert(target);
        req.extensions_mut().insert(Caller(Principal::Local));
        req.extensions_mut().insert(CallerScope(Scope::Admin));
        return Ok(Ok(req));
    }
    let Some(cluster) = &ctx.cluster else {
        return Err(Error::unavailable(NOT_INITIALISED));
    };
    if !cluster.identity.control_plane() {
        if local {
            seen.principal = Some(Principal::Local);
            return Err(Error::forbidden(WORKER_SOCKET));
        }
        return Err(Error::forbidden(
            "cluster administration requires a control-plane endpoint",
        ));
    }
    // The local operator of a controller outside the serving group, relayed by it: the
    // relaying machine is authenticated by its control-plane certificate (`peer_auth`), the
    // marker is set only by `relay::relay_to_voter_as` for a keyless call on its Unix socket.
    let operator = forwarded
        && bearer.is_none()
        && req
            .headers()
            .get(super::relay::LOCAL_OPERATOR_HEADER)
            .is_some_and(|v| v.as_bytes() == b"1");
    let Some(state) = cluster.group_state() else {
        // A trusted controller outside the serving group relays the request: one with a
        // bearer as it is, a keyless one from its Unix socket as its local operator.
        if forwarded {
            return Err(Error::unavailable("this machine is not a voter"));
        }
        if bearer.is_none() && !local {
            return Err(Error::unauthenticated("a bearer token is required"));
        }
        let as_operator = local && bearer.is_none();
        return Ok(Err(super::relay::relay_to_voter_as(
            ctx,
            cluster,
            req,
            as_operator,
        )
        .await?));
    };
    if gate == Gate::Join {
        // The join checks and charges the token itself (rule "Join": a retry with an
        // expired or used-up token still gets its identity back).
        if bearer.is_none() {
            return Err(Error::unauthenticated("a join token is required"));
        }
        req.extensions_mut().insert(target);
        req.extensions_mut().insert(Caller(Principal::Token {
            id: TokenId("join".into()),
            scope: Scope::JoinAsWorker,
        }));
        req.extensions_mut()
            .insert(CallerScope(Scope::JoinAsWorker));
        return Ok(Ok(req));
    }
    let principal = match bearer.as_deref() {
        Some(b) => scope::authenticate_bearer(cluster, state, b)?,
        None if local || operator => Principal::Local,
        None => return Err(Error::unauthenticated("a bearer token is required")),
    };
    seen.principal = Some(principal.clone());
    let req = authorize(state, req, principal, gate, &template, target)?;
    seen.bearer = bearer;
    Ok(Ok(req))
}

/// What the scope of a verified caller allows: an API key's, the operator's, or (1.2.5) a cluster
/// link's. The request then carries its caller, scope and target.
fn authorize(
    state: &crate::state::StateReader,
    mut req: Request<Body>,
    principal: Principal,
    gate: Gate,
    template: &str,
    target: Target,
) -> crate::Result<Request<Body>> {
    let path = strip_relay(req.uri().path()).to_string();
    let caller_scope = scope::scope_of(&principal);
    if caller_scope == Scope::Deploy {
        let caller = Caller(principal.clone());
        state.read(|c| {
            crate::contract::declarations::authorize_route(
                c,
                &caller.token_id(),
                req.method().as_str(),
                &path,
            )
        })?;
    } else if caller_scope == Scope::Billing {
        // 1.2.3: a billing key calls the routes of its own list only, whatever their gate.
        if !quotas::billing_allows(req.method(), template, target.verb.as_deref()) {
            return Err(Error::forbidden(format!(
                "scope billing cannot call {} {template}",
                req.method()
            )));
        }
    } else if !gate.allows(caller_scope)
        && !(caller_scope == Scope::Sandbox
            && template == "/v3/info"
            && req.method() == Method::GET)
    {
        return Err(Error::forbidden(format!(
            "scope {} cannot call {} {template}",
            caller_scope.as_str(),
            req.method()
        )));
    }
    if caller_scope == Scope::Infrastructure {
        let caller = Caller(principal.clone());
        state.read(|c| {
            crate::state::handlers::authorize_run(
                c,
                &caller.token_id(),
                req.method().as_str(),
                &path,
            )
        })?;
    }
    req.extensions_mut().insert(target);
    req.extensions_mut().insert(Caller(principal));
    req.extensions_mut().insert(CallerScope(caller_scope));
    Ok(req)
}

/// How often the bearer of an open stream is authenticated again.
const STREAM_RECHECK: Duration = Duration::from_secs(1);

/// A streamed answer (followed events and logs, a backup) that lasts only while its bearer
/// would still be let in: the lookup of [`authenticate`] is made again when the stream starts
/// and every [`STREAM_RECHECK`], so a key that was revoked, removed or expired ends it within
/// that time of this machine applying the change. An NDJSON stream ends with its
/// `{"error": ...}` line, any other body is cut. A machine that left the serving
/// group no longer sees revocations: its streams end `unavailable`.
struct WhileAuthenticated {
    body: Body,
    recheck: tokio::time::Interval,
    ctx: ApiContext,
    bearer: String,
    request_id: String,
    ndjson: bool,
    ended: bool,
}

impl WhileAuthenticated {
    /// `resp` as it is when its whole body is already there.
    fn wrap(
        resp: Response<Body>,
        ctx: &ApiContext,
        bearer: String,
        request_id: &str,
    ) -> Response<Body> {
        if resp.body().size_hint().exact().is_some() {
            return resp;
        }
        let ndjson = resp
            .headers()
            .get(axum::http::header::CONTENT_TYPE)
            .is_some_and(|v| v.as_bytes().starts_with(b"application/x-ndjson"));
        let mut recheck = tokio::time::interval(STREAM_RECHECK);
        recheck.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
        resp.map(|body| {
            Body::new(WhileAuthenticated {
                body,
                recheck,
                ctx: ctx.clone(),
                bearer,
                request_id: request_id.to_string(),
                ndjson,
                ended: false,
            })
        })
    }

    fn check(&self) -> crate::Result<()> {
        let (cluster, state) = voter(&self.ctx)?;
        scope::authenticate_bearer(cluster, state, &self.bearer).map(drop)
    }
}

impl hyper::body::Body for WhileAuthenticated {
    type Data = Bytes;
    type Error = axum::Error;

    fn poll_frame(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
    ) -> Poll<Option<Result<hyper::body::Frame<Bytes>, axum::Error>>> {
        let this = self.get_mut();
        if this.ended {
            return Poll::Ready(None);
        }
        while this.recheck.poll_tick(cx).is_ready() {
            if let Err(e) = this.check() {
                this.ended = true;
                // Releases what fed the stream (the event watch, the containers' logs).
                this.body = Body::empty();
                return Poll::Ready(Some(if this.ndjson {
                    let line = runs::error_line(e, &this.request_id);
                    Ok(hyper::body::Frame::data(line))
                } else {
                    Err(axum::Error::new(e))
                }));
            }
        }
        Pin::new(&mut this.body).poll_frame(cx)
    }

    fn is_end_stream(&self) -> bool {
        self.ended || self.body.is_end_stream()
    }

    fn size_hint(&self) -> hyper::body::SizeHint {
        self.body.size_hint()
    }
}

// ───────────────────────────── handshake ─────────────────────────────

pub(super) fn is_admin_path(p: &str) -> bool {
    p == "/v3" || p.starts_with("/v3/") || p.starts_with("/v3:")
}

/// Refuses a `/v3` request asking for another API version (`410 incompatible_api`) and
/// names the API version and the cluster on every `/v3` answer.
pub async fn handshake(
    State(ctx): State<ApiContext>,
    req: Request<Body>,
    next: Next,
) -> Response<Body> {
    if !is_admin_path(strip_relay(req.uri().path())) {
        return next.run(req).await;
    }
    let asked = req
        .headers()
        .get(API_VERSION_HEADER)
        .map(|v| v.as_bytes() != API_VERSION_STR.as_bytes());
    let mut resp = if asked == Some(true) {
        ApiError(Error::incompatible_api(format!(
            "this daemon serves admin API version {}; the request asked for another version",
            crate::contract::API_VERSION
        )))
        .into_response()
    } else {
        next.run(req).await
    };
    let headers = resp.headers_mut();
    headers.insert(
        API_VERSION_HEADER,
        HeaderValue::from_static(API_VERSION_STR),
    );
    if let Some(cluster) = &ctx.cluster {
        if let Ok(v) = HeaderValue::from_str(&cluster.identity.cluster.to_string()) {
            headers.insert(CLUSTER_ID_HEADER, v);
        }
    }
    resp
}

// ───────────────────────────── request extractor and helpers ─────────────────────────────

/// One admin request, after [`auth`]: caller, scope, target, headers, query and the whole body
/// (size-limited by `ADMIN_BODY_LIMIT`).
pub struct Req {
    pub ctx: ApiContext,
    pub caller: Caller,
    pub scope: Scope,
    pub target: Target,
    pub method: Method,
    pub path: String,
    pub headers: HeaderMap,
    /// The last value of each query parameter.
    pub query: HashMap<String, String>,
    /// Every query parameter in request order, repeated names included ([`Req::query_all`]).
    pub query_pairs: Vec<(String, String)>,
    pub body: Bytes,
    /// The request id (`req_...`), as the answer and the audit line name it.
    pub request_id: String,
}

impl FromRequest<ApiContext> for Req {
    type Rejection = ApiError;
    async fn from_request(req: Request<Body>, ctx: &ApiContext) -> Result<Self, ApiError> {
        let (parts, body) = req.into_parts();
        let caller = parts
            .extensions
            .get::<Caller>()
            .cloned()
            .ok_or_else(|| ApiError(Error::unauthenticated("no caller")))?;
        let scope = parts
            .extensions
            .get::<CallerScope>()
            .map(|s| s.0)
            .ok_or_else(|| ApiError(Error::unauthenticated("no caller scope")))?;
        let target = parts
            .extensions
            .get::<Target>()
            .cloned()
            .unwrap_or_default();
        let request_id = parts
            .extensions
            .get::<http::RequestId>()
            .map(|r| r.0.clone())
            .unwrap_or_default();
        let body = http::read_body(body, http::ADMIN_BODY_LIMIT).await?;
        Ok(Req {
            request_id,
            ctx: ctx.clone(),
            caller,
            scope,
            target,
            method: parts.method,
            path: strip_relay(parts.uri.path()).to_string(),
            headers: parts.headers,
            query: http::query_map(parts.uri.query()),
            query_pairs: http::query_pairs(parts.uri.query()),
            body,
        })
    }
}

impl Req {
    /// The body as a strict request body; a bad field is `invalid` with its path.
    pub fn json<T: serde::de::DeserializeOwned>(&self) -> crate::Result<T> {
        crate::contract::wire::parse(&self.body)
    }
    /// The body of an action whose fields all have a default: `{}`, or nothing, is one too.
    pub fn json_or_default<T: Default + serde::de::DeserializeOwned>(&self) -> crate::Result<T> {
        if self.body.iter().all(u8::is_ascii_whitespace) {
            return Ok(T::default());
        }
        self.json()
    }
    /// The item id of an item route (`/v3/apps/{app_id}`), without its action verb.
    pub fn id(&self) -> crate::Result<&str> {
        self.target
            .id
            .as_deref()
            .ok_or_else(|| Error::invalid("this route names no item"))
    }
    /// The action verb of `POST {item}:{verb}`.
    pub fn verb(&self) -> Option<&str> {
        self.target.verb.as_deref()
    }
    /// Every value of a repeatable query parameter, in request order
    /// (`label=a=b&label=c=d`). `query` keeps the last value of each name.
    pub fn query_all(&self, name: &str) -> Vec<&str> {
        self.query_pairs
            .iter()
            .filter(|(k, _)| k == name)
            .map(|(_, v)| v.as_str())
            .collect()
    }
    /// The audit line of a security action this request committed, its caller the actor
    /// (`crate::api::audit`).
    pub fn audit(&self, action: &str, subject: &str) {
        self.audit_outcome(action, subject, "ok");
    }
    /// [`Req::audit`] with another outcome (`unchanged`).
    pub fn audit_outcome(&self, action: &str, subject: &str, outcome: &str) {
        let actor = crate::api::audit::actor(&self.caller.0);
        crate::api::audit::record(action, subject, &actor, outcome, &self.request_id);
    }
}

/// Refuse unsupported features explicitly.
pub fn unavailable(feature: &str) -> ApiResult {
    Err(ApiError(Error::unavailable(format!(
        "{feature} is not available in this build of nca {}",
        crate::VERSION
    ))))
}

/// This voter's cluster and state, or `unavailable`.
pub fn voter(ctx: &ApiContext) -> crate::Result<(&crate::NodeCluster, &crate::state::StateReader)> {
    let cluster = ctx
        .cluster
        .as_ref()
        .ok_or_else(|| Error::unavailable(NOT_INITIALISED))?;
    let state = cluster
        .group_state()
        .ok_or_else(|| Error::unavailable("this machine is not a voter"))?;
    Ok((cluster, state))
}

// ───────────────────────────── join ─────────────────────────────

#[derive(serde::Deserialize)]
struct JoinRequest {
    #[serde(flatten)]
    request: crate::cluster::JoinRequest,
    #[serde(default)]
    expected_role: Option<crate::contract::wire::MachineRole>,
}

/// Joining machines must run this daemon version or a version in the active update.
async fn join(r: Req) -> ApiResult {
    let (cluster, _) = voter(&r.ctx)?;
    let bearer = http::bearer(&r.headers)?
        .ok_or_else(|| Error::unauthenticated("a join token is required"))?;
    let header = r
        .headers
        .get(DAEMON_VERSION_HEADER)
        .and_then(|v| v.to_str().ok());
    if !header.is_some_and(crate::contract::daemon_version_compatible) {
        return Err(crate::contract::daemon_version_error(header).into());
    }
    let req: JoinRequest = http::parse_body(&r.body)?;
    let version = &req.request.info.daemon_version;
    if !crate::contract::daemon_version_compatible(version) {
        return Err(crate::contract::daemon_version_error(Some(version)).into());
    }
    let (joined, registered) =
        crate::cluster::handle_join_for_role(cluster, &bearer, req.request, req.expected_role)
            .await?;
    // The machine was registered by this request (a retry registers nothing): the join token
    // is the actor.
    if let Some(token) = registered {
        crate::api::audit::record(
            "machine.joined",
            &format!("machine/{}", joined.machine),
            &format!("token/{}", token.0),
            "ok",
            &r.request_id,
        );
    }
    http::ok(&joined)
}
