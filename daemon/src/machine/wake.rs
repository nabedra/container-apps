//! (1.2.2) The wake listener of an ingress machine: plain HTTP on `NodeConfig.wake_listen`
//! (loopback only, `127.0.0.1:2054` by default), called by this machine's Caddy only.
//!
//! A request to a route with no ready pod is answered `503` by the route's proxy; the route's
//! error route (`proxy::wake_route`) then calls `GET /wake/{upstream_name}` here and holds the
//! original request. The answer:
//!
//! - `204` once the route has a ready pod in the set this machine's proxy last loaded; Caddy
//!   then proxies the original request to it;
//! - `503` with `Retry-After: 5` and `app is stopped` (a stopped app, or one expired by
//!   `max_runtime`), `no ready upstream` (an app a request does not wake, with no ready pod
//!   within [`READY_WAIT`]), `app is at its quota` (1.2.3: one more pod would take a label group
//!   of the app over its quota, so no pod starts), or `app is starting` (no ready pod within
//!   [`WAKE_WAIT`]; the pod keeps starting, so a retry is served).
//!
//! To start a pod the listener asks a voter (`POST /peer/v1/wake`), which proposes `WakeApp` when
//! there is one to start: one call per app at a time, which later requests join; the apply starts
//! a pod only from zero, so concurrent requests on several ingress machines start one. Then it
//! waits on the routes the feed hands over after each successful `Proxy::load`
//! ([`Wake::loaded`]). Every call is logged
//! at info level (`wake call`) with the route and its outcome. Requests to a route with a ready
//! pod never reach the listener, and keep being served while this daemon is down.

use super::MachineContext;
use crate::types::*;
use axum::extract::{Path, State};
use axum::http::{StatusCode, header};
use axum::response::{IntoResponse, Response};
use std::collections::{HashMap, HashSet};
use std::future::IntoFuture;
use std::sync::{Arc, Mutex};
use std::time::Duration;
use tokio::sync::watch;

/// How long a request waits for its woken pod to be loaded in this machine's proxy.
pub const WAKE_WAIT: Duration = Duration::from_secs(30);
/// How long a request to an app that it does not wake waits for a ready pod. A pod is announced
/// as ready before every ingress machine has loaded it: without the wait, a client that acts on
/// the announcement gets a `503`.
const READY_WAIT: Duration = Duration::from_millis(500);
/// `Retry-After` of every `503` the listener gives.
const RETRY_AFTER: &str = "5";
/// Pause before binding again when the address is taken.
const BIND_RETRY: Duration = Duration::from_secs(5);

/// The outcome of one peer call, shared by every request that joined it.
type CallResult = Option<std::result::Result<WakeResult, String>>;

/// The listener's state, shared with the feed (the loaded routes) and the route activity
/// reporter.
#[derive(Clone)]
pub struct Wake(Arc<Inner>);

struct Inner {
    /// The routes of the last successful `Proxy::load` (and see [`Wake::loading`]).
    loaded: watch::Sender<Arc<Vec<ResolvedRoute>>>,
    /// App -> the peer call in flight for it.
    calls: Mutex<HashMap<String, watch::Receiver<CallResult>>>,
}

impl Default for Wake {
    fn default() -> Self {
        Wake(Arc::new(Inner {
            loaded: watch::channel(Arc::new(Vec::new())).0,
            calls: Mutex::new(HashMap::new()),
        }))
    }
}

impl Wake {
    /// Called after each successful `Proxy::load` with the routes it loaded.
    pub(crate) fn loaded(&self, routes: &[ResolvedRoute]) {
        self.0.loaded.send_replace(Arc::new(routes.to_vec()));
    }

    /// Called before each `Proxy::load`: the proxy may stop sending to the pods it loses while
    /// that runs, so a route `routes` gives no pod has none here from now on. Else a request the
    /// proxy already finds no pod for would be told that one is ready, and wait for it.
    pub(crate) fn loading(&self, routes: &[ResolvedRoute]) {
        let served: HashSet<(&str, &str)> = routes
            .iter()
            .filter(|r| !r.upstreams.is_empty())
            .map(|r| (r.app.as_str(), r.name.as_str()))
            .collect();
        let lost = |r: &ResolvedRoute| {
            !r.upstreams.is_empty() && !served.contains(&(r.app.as_str(), r.name.as_str()))
        };
        self.0.loaded.send_if_modified(|loaded| {
            if !loaded.iter().any(lost) {
                return false;
            }
            for r in Arc::make_mut(loaded).iter_mut().filter(|r| lost(r)) {
                r.upstreams.clear();
            }
            true
        });
    }

    /// The routes of the last successful `Proxy::load`, without the pods a later load that has
    /// not ended yet takes from a route that keeps none ([`Wake::loading`]).
    pub(crate) fn routes(&self) -> Arc<Vec<ResolvedRoute>> {
        self.0.loaded.borrow().clone()
    }

    /// (1.2.6) What a controller decides for `app`; `None` when none answered.
    pub(crate) async fn ask(&self, ctx: &MachineContext, app: &str) -> Option<WakeResult> {
        let answer = tokio::time::timeout(WAKE_WAIT, self.call(ctx, app)).await;
        match answer {
            Ok(Ok(result)) => {
                tracing::info!(app, ?result, "wake call");
                Some(result)
            }
            Ok(Err(e)) => {
                tracing::warn!(app, error = %e, "wake call: no voter started the app");
                None
            }
            Err(_) => None,
        }
    }

    /// The answer of a voter to `WakeApp` for `app`: joins the call in flight for the app, or
    /// makes one.
    async fn call(
        &self,
        ctx: &MachineContext,
        app: &str,
    ) -> std::result::Result<WakeResult, String> {
        let mut rx = {
            let mut calls = self.0.calls.lock().unwrap_or_else(|e| e.into_inner());
            match calls.get(app) {
                Some(rx) => rx.clone(),
                None => {
                    let (tx, rx) = watch::channel(None);
                    calls.insert(app.to_string(), rx.clone());
                    let (me, ctx, app) = (self.clone(), ctx.clone(), app.to_string());
                    tokio::spawn(async move {
                        let result = ask(&ctx, &app).await;
                        tx.send_replace(Some(result));
                        me.0.calls
                            .lock()
                            .unwrap_or_else(|e| e.into_inner())
                            .remove(&app);
                    });
                    rx
                }
            }
        };
        match rx.wait_for(Option::is_some).await {
            Ok(result) => result
                .clone()
                .unwrap_or_else(|| Err("no answer".to_string())),
            Err(_) => Err("the wake call ended without an answer".to_string()),
        }
    }
}

/// `POST /peer/v1/wake` to the voters in turn, until one answers.
async fn ask(ctx: &MachineContext, app: &str) -> std::result::Result<WakeResult, String> {
    let body = serde_json::json!({ "app": app });
    let mut last = "no voter is known".to_string();
    for addr in super::voters(ctx) {
        let client = super::peer_client(ctx, addr);
        let call =
            client.request::<WakeResult>("POST", crate::api::peer::WAKE_PATH, Some(&body), &[]);
        match tokio::time::timeout(ctx.cfg.propose_timeout, call).await {
            Ok(Ok(result)) => return Ok(result),
            Ok(Err(e)) => last = format!("voter {addr}: {e}"),
            Err(_) => last = format!("voter {addr} did not answer in time"),
        }
    }
    Err(last)
}

/// The route of the loaded set whose upstream name is `name`.
fn find(routes: &[ResolvedRoute], name: &str) -> Option<ResolvedRoute> {
    routes
        .iter()
        .find(|r| crate::proxy::upstream_name(r) == name)
        .cloned()
}

fn unavailable(message: &'static str) -> Response {
    (
        StatusCode::SERVICE_UNAVAILABLE,
        [(header::RETRY_AFTER, RETRY_AFTER)],
        message,
    )
        .into_response()
}

/// `GET /wake/{upstream_name}`.
async fn wake(State(ctx): State<MachineContext>, Path(name): Path<String>) -> Response {
    let started = tokio::time::Instant::now();
    let deadline = started + WAKE_WAIT;
    let mut loaded = ctx.wake.0.loaded.subscribe();
    let Some(route) = find(&loaded.borrow_and_update(), &name) else {
        tracing::info!(upstream = %name, outcome = "unknown route", "wake call");
        return unavailable("no ready upstream");
    };
    let (app, route_name) = (route.app.as_str(), route.name.as_str());
    if !route.upstreams.is_empty() {
        tracing::info!(app, route = route_name, outcome = "ready", "wake call");
        return StatusCode::NO_CONTENT.into_response();
    }
    let result = match tokio::time::timeout_at(deadline, ctx.wake.call(&ctx, app)).await {
        Ok(result) => result,
        Err(_) => Err("no voter answered in time".to_string()),
    };
    match &result {
        Ok(WakeResult::Stopped) => {
            tracing::info!(app, route = route_name, outcome = "stopped", "wake call");
            return unavailable("app is stopped");
        }
        Ok(WakeResult::Expired) => {
            tracing::info!(app, route = route_name, outcome = "expired", "wake call");
            return unavailable("app is stopped");
        }
        Ok(WakeResult::OverQuota) => {
            tracing::info!(app, route = route_name, outcome = "over quota", "wake call");
            return unavailable("app is at its quota");
        }
        Ok(WakeResult::Started | WakeResult::Running | WakeResult::NotWakeable) => {}
        Err(e) => {
            tracing::warn!(app, route = route_name, error = %e, "wake call: no voter started the app; waiting for a ready pod");
        }
    }
    let (deadline, in_time, late, answer) = match &result {
        Ok(WakeResult::NotWakeable) => (
            started + READY_WAIT,
            "came in time",
            "not wakeable",
            "no ready upstream",
        ),
        _ => (deadline, "woken", "not ready in time", "app is starting"),
    };
    let asked = match &result {
        Ok(WakeResult::Started) => "started",
        Ok(WakeResult::NotWakeable) => "not wakeable",
        Ok(_) => "running",
        Err(_) => "unanswered",
    };
    loop {
        if find(&loaded.borrow_and_update(), &name).is_some_and(|r| !r.upstreams.is_empty()) {
            tracing::info!(
                app,
                route = route_name,
                outcome = in_time,
                wake = asked,
                waited_ms = started.elapsed().as_millis() as u64,
                "wake call"
            );
            return StatusCode::NO_CONTENT.into_response();
        }
        tokio::select! {
            changed = loaded.changed() => if changed.is_err() { break },
            _ = tokio::time::sleep_until(deadline) => break,
        }
    }
    tracing::info!(
        app,
        route = route_name,
        outcome = late,
        wake = asked,
        "wake call"
    );
    unavailable(answer)
}

/// Serves the listener once this machine is an ingress machine, until shutdown.
pub(super) async fn serve(ctx: MachineContext, mut shutdown: watch::Receiver<bool>) {
    let addr = ctx.cfg.wake_listen;
    if !addr.ip().is_loopback() {
        tracing::error!(%addr, "the wake listener listens on loopback only; requests to an app at zero pods are answered 503");
        return;
    }
    let mut views = ctx.view.subscribe();
    loop {
        if ctx
            .view
            .current()
            .is_some_and(|v| crate::proxy::is_ingress(&v.record))
            && ctx.proxy.caddy()
        {
            break;
        }
        tokio::select! {
            changed = views.changed() => if changed.is_err() { return },
            // Which ingress the machine has is known a moment after its view.
            _ = tokio::time::sleep(BIND_RETRY) => {}
            _ = shutdown.changed() => return,
        }
        if *shutdown.borrow() {
            return;
        }
    }
    let listener = loop {
        match tokio::net::TcpListener::bind(addr).await {
            Ok(listener) => break listener,
            Err(e) => {
                tracing::warn!(%addr, error = %e, "cannot bind the wake listener; retrying");
                tokio::select! {
                    _ = tokio::time::sleep(BIND_RETRY) => {}
                    _ = shutdown.changed() => return,
                }
                if *shutdown.borrow() {
                    return;
                }
            }
        }
    };
    tracing::info!(%addr, "wake listener started");
    let router = axum::Router::new()
        .route("/wake/{name}", axum::routing::get(wake))
        .with_state(ctx.clone());
    tokio::select! {
        result = axum::serve(listener, router).into_future() => {
            if let Err(e) = result {
                tracing::warn!(%addr, error = %e, "the wake listener stopped");
            }
        }
        _ = async { while !*shutdown.borrow_and_update() { if shutdown.changed().await.is_err() { break } } } => {}
    }
}
