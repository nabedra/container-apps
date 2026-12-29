//! The voter resolves a name once. From that point a call names a single
//! placement, including the incarnation, even if a later request reuses the name.
mod guest;
mod relay;
pub(crate) mod web;

use super::{ApiContext, admin, http};
use crate::machine::sandboxes::session;
use crate::types::{Command, Outcome, TokenId, now_ms};
use crate::{Error, Result};
use axum::Router;
use axum::body::Body;
use axum::extract::{Path, State};
use axum::http::{Method, Request, Response};
use axum::routing::{delete, get, post};
use http::{ApiResult, Caller};
use std::collections::HashMap;
use std::time::Duration;

pub(super) use relay::to_voter;

pub(super) fn routes() -> Router<ApiContext> {
    Router::new()
        .route("/v3/sandboxes/{name}/commands", get(public).post(public))
        .route("/v3/sandboxes/{name}/commands/{command}", delete(public))
        .route(
            "/v3/sandboxes/{name}/commands/{command}/input",
            post(public),
        )
        .route(
            "/v3/sandboxes/{name}/commands/{command}/output",
            get(public),
        )
        .route(
            "/v3/sandboxes/{name}/files",
            get(public).put(public).patch(public),
        )
        .route("/v3/sandboxes/{name}/connect", get(public))
}

pub(crate) fn is_stream_route(path: &str) -> bool {
    path.strip_prefix("/v3/sandboxes/")
        .and_then(|p| p.split_once('/'))
        .is_some_and(|(_, action)| {
            matches!(action, "files" | "connect" | "commands") || action.starts_with("commands/")
        })
}

#[derive(Clone)]
pub(super) struct Shutdown(pub tokio::sync::watch::Receiver<bool>);

/// HTTP response bodies already have WhileAuthenticated. Also watch the
/// request while a client uploads, and watch upgraded sockets until EOF.
#[derive(Clone, Default)]
struct Lifetime {
    voter: Option<(ApiContext, TokenId)>,
    stop: Option<Shutdown>,
}

impl Lifetime {
    fn new(req: &Request<Body>) -> Self {
        Self {
            voter: None,
            stop: req.extensions().get::<Shutdown>().cloned(),
        }
    }

    async fn ended(&self) -> Error {
        let revoke = async {
            let Some((ctx, actor)) = &self.voter else {
                return std::future::pending().await;
            };
            loop {
                tokio::time::sleep(Duration::from_secs(1)).await;
                let check = admin::voter(ctx).and_then(|(_, state)| {
                    state.read(|c| crate::state::tokens::sandbox_grant(c, actor, now_ms()))
                });
                if let Err(e) = check {
                    return e;
                }
            }
        };
        let shutdown = async {
            match &self.stop {
                Some(Shutdown(stop)) => http::wait_shutdown(stop.clone()).await,
                None => std::future::pending().await,
            }
            Error::unavailable("this machine is shutting down")
        };
        tokio::select! { e = revoke => e, e = shutdown => e }
    }
}

async fn public(
    State(ctx): State<ApiContext>,
    caller: Caller,
    Path(params): Path<HashMap<String, String>>,
    req: Request<Body>,
) -> ApiResult {
    let name = params
        .get("name")
        .ok_or_else(|| Error::invalid("missing sandbox name"))?;
    let mut lifetime = Lifetime::new(&req);
    lifetime.voter = Some((ctx.clone(), caller.token_id()));
    tokio::select! {
        result = dispatch(&ctx, &caller, name, req, lifetime.clone()) => Ok(result?),
        e = lifetime.ended() => Err(e.into()),
    }
}

async fn dispatch(
    ctx: &ApiContext,
    caller: &Caller,
    name: &str,
    mut req: Request<Body>,
    lifetime: Lifetime,
) -> Result<Response<Body>> {
    let action = req
        .uri()
        .path()
        .split_once("/v3/sandboxes/")
        .and_then(|(_, rest)| rest.split_once('/'))
        .map(|(_, action)| action.to_owned())
        .ok_or_else(|| Error::invalid("invalid sandbox route"))?;
    if req.method() == Method::HEAD {
        return Err(Error::invalid("use GET for sandbox data"));
    }
    let linked = req.extensions().get::<admin::LinkCaller>().is_some();
    if linked
        && (action == "connect"
            || http::query_pairs(req.uri().query())
                .iter()
                .any(|(name, value)| name == "follow" && value != "false"))
    {
        return Err(Error::forbidden(
            "a cluster link cannot carry an open stream",
        ));
    }
    let record = admin::sandboxes::wake(ctx, caller, name).await?;
    if linked && req.method() != Method::GET {
        // A link may redeliver the same write across a leader change. Claim
        // its key before dispatch with an empty transaction. Only the digest
        // enters Raft. There is no atomic commit with a guest, so a replay
        // reports uncertainty, never repeats a command or edit.
        let body = http::read_body(std::mem::take(req.body_mut()), http::ADMIN_BODY_LIMIT).await?;
        let key = http::idempotency_key(
            req.headers(),
            &caller.token_id(),
            req.method(),
            req.uri().path_and_query().map_or("", |v| v.as_str()),
            &body,
        )?
        .ok_or_else(|| Error::invalid("missing link request key"))?;
        let raft = admin::voter(ctx)?
            .0
            .raft
            .as_ref()
            .ok_or_else(|| Error::unavailable("not a voter"))?;
        let outcome = raft
            .propose(
                Command::Batch {
                    commands: Vec::new(),
                },
                Some(key),
            )
            .await??;
        if !matches!(outcome, Outcome::Batch { .. }) {
            return Err(Error::unknown_outcome(
                "this guest request was already dispatched or interrupted. Inspect the sandbox before trying again",
            ));
        }
        *req.body_mut() = Body::from(body);
    }
    send(ctx, &record, &action, req, lifetime).await
}

pub(super) async fn web(
    ctx: &ApiContext,
    record: &crate::types::SandboxRecord,
    req: Request<Body>,
) -> Result<Response<Body>> {
    let lifetime = Lifetime::new(&req);
    send(ctx, record, "connect", req, lifetime).await
}

async fn send(
    ctx: &ApiContext,
    record: &crate::types::SandboxRecord,
    action: &str,
    req: Request<Body>,
    lifetime: Lifetime,
) -> Result<Response<Body>> {
    let (cluster, state) = admin::voter(ctx)?;
    let machine = record
        .machine
        .ok_or_else(|| Error::unavailable("sandbox has no machine"))?;
    if machine == cluster.identity.machine {
        return local(ctx, &record.id, record.incarnation, action, req, lifetime).await;
    }
    let host = state
        .machine(machine)?
        .filter(|m| m.joined && m.reachable)
        .ok_or_else(|| Error::unavailable("the sandbox machine is unreachable"))?;
    relay::to_worker(ctx, cluster, &host, record, action, req, lifetime).await
}

pub(super) async fn worker(
    State(ctx): State<ApiContext>,
    Path((id, incarnation, action)): Path<(String, u64, String)>,
    req: Request<Body>,
) -> ApiResult {
    // peer_auth admits only a verified control-plane certificate on this route.
    let lifetime = Lifetime::new(&req);
    Ok(local(&ctx, &id, incarnation, &action, req, lifetime).await?)
}

async fn local(
    ctx: &ApiContext,
    id: &str,
    incarnation: u64,
    action: &str,
    req: Request<Body>,
    lifetime: Lifetime,
) -> Result<Response<Body>> {
    let machine = ctx
        .machine
        .as_ref()
        .ok_or_else(|| Error::unavailable("no machine context"))?;
    let (vm, guard) = session(machine, id, incarnation).await?;
    guest::serve(vm, guard, action, req, lifetime).await
}
