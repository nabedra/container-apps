//! Owner: F. Plan: Contracts (HTTP surface, errors, `If-Match`, `Idempotency-Key`,
//! pagination), Trust model (tokens, join token only on `POST /v1/join`, peer certificate),
//! Architecture ("api forwards to the Raft leader").
//!
//! One `axum` router per listener:
//! - [`admin_router`]: `/v3/...` (1.1.0, [`v2`]) on TLS 7400 (bearer) and on
//!   `/run/nca/nca.sock` (local root, `Principal::Local`); `/v1/...` is the 1.0.0 API with
//!   the `legacy-v1` feature and `410 incompatible_api` without it.
//! - [`peer_router`]: `/peer/v1/...` on TLS 7400 with a cluster client certificate:
//!   `view` (D's `machine::view::build_delta`), `status` (D's `machine::status::ingest`),
//!   `raft` and `propose` (A's `RaftHandle::handle_rpc` / `handle_forward`), and the
//!   instance-local paths `logs` / `exec` proxied to the hosting machine.
//!
//! Errors are rendered as [`crate::error::ErrorBody`] with the code's HTTP status.
//!
//! Any machine answers any admin request: a voter serves reads from its applied state and
//! proposes writes through `RaftHandle::propose` (which forwards to the leader); a plain
//! member, which holds no state, relays the whole request to a voter over the peer API
//! (`/peer/v1/admin/...`, authenticated by its machine certificate, bearer passed through).

// The 1.0.0 admin API and the admission and custom-role routing only it uses: compiled for
// the engine regression tests only (feature `legacy-v1`).
#[cfg(feature = "legacy-v1")]
pub mod admin;
#[cfg(feature = "legacy-v1")]
pub(crate) mod admission;
pub(crate) mod audit;
pub mod client;
pub mod http;
mod pagination;
pub mod peer;
pub(crate) mod relay;
#[cfg(feature = "legacy-v1")]
mod role_route;
pub mod v2;

use crate::Result;
use crate::types::*;
use hyper::body::Body as _;
use std::future::Future as _;
use std::sync::Arc;

/// Everything a handler may need. Fields that exist only on voters are `Option`.
#[derive(Clone)]
pub struct ApiContext {
    pub cfg: Arc<crate::NodeConfig>,
    pub local: crate::local::LocalHandle,
    pub cluster: Option<crate::NodeCluster>,
    /// Set on the machine side (logs, exec, metrics of local instances).
    pub machine: Option<crate::machine::MachineContext>,
    /// Leader memory fed by the peer API (contact times, usage).
    pub contact: Arc<crate::leader::ContactTracker>,
    pub metrics: Arc<std::sync::Mutex<crate::scaling::Metrics>>,
    /// `nca init` / `nca join` on the Unix socket of an uninitialised daemon (the `Node`
    /// implements it). After enrolment the node restarts [`serve`] with `cluster` set.
    pub enrol: Option<Arc<dyn Enrol>>,
}

/// Enrolment entry points the Unix socket exposes (`POST /v1/local/init`, `/v1/local/join`).
#[async_trait::async_trait]
pub trait Enrol: Send + Sync + 'static {
    async fn init(&self, opts: crate::cluster::InitOptions) -> Result<crate::cluster::InitResult>;
    async fn join(&self, opts: crate::cluster::JoinOptions) -> Result<MachineId>;
}

/// Body of `POST /peer/v1/propose` (a follower forwarding a proposal to the leader). The
/// answer is the JSON of [`Response`] (`{"Ok": outcome}` or `{"Err": error}`) with 200, or
/// an error body when the forward itself failed.
#[derive(Clone, Debug, serde::Serialize, serde::Deserialize)]
pub struct ForwardRequest {
    pub command: Command,
    pub idempotency: Option<IdempotencyKey>,
}

/// The admin routes: `/v3/...`, plus `/v1/...` (the 1.0.0 API with `legacy-v1`, else a
/// `410 incompatible_api` for every `/v1` path). Also nested under `/peer/v1/admin` for
/// relays.
pub fn admin_routes(ctx: ApiContext) -> axum::Router {
    let routes = v2::router(ctx.clone());
    #[cfg(feature = "legacy-v1")]
    let routes = routes.merge(admin::routes(ctx));
    #[cfg(not(feature = "legacy-v1"))]
    let routes = routes.merge(v2::v1_removed());
    routes
}

/// `/v3/...` and `/v1/...` on the Unix socket.
pub fn admin_router(ctx: ApiContext) -> axum::Router {
    outer_layers(admin_routes(ctx.clone()).fallback(http::fallback), ctx)
}

/// The layers around every router this daemon serves: the `/v2` handshake, then (outermost)
/// the request id and the error envelope (v2.md §5).
fn outer_layers(app: axum::Router, ctx: ApiContext) -> axum::Router {
    app.layer(axum::middleware::from_fn_with_state(ctx, v2::handshake))
        .layer(axum::middleware::from_fn(http::request_id))
}

/// `/peer/v1/...`
pub fn peer_router(ctx: ApiContext) -> axum::Router {
    peer::routes(ctx)
        .fallback(http::fallback)
        .layer(axum::middleware::from_fn(http::request_id))
}

/// Serves both routers on the TLS listener (peer paths require a cluster certificate) and
/// the admin router on the Unix socket (`0600`, root).
pub async fn serve(
    ctx: ApiContext,
    shutdown: tokio::sync::watch::Receiver<bool>,
) -> Result<Vec<tokio::task::JoinHandle<()>>> {
    let mut handles = Vec::new();

    let unix = http::UnixSocketListener::bind(&ctx.cfg.socket_path)?;
    let app = admin_routes(ctx.clone()).fallback(http::fallback);
    handles.push(spawn_server(unix, app, ctx.clone(), shutdown.clone()));

    if let Some(cluster) = &ctx.cluster {
        let tls = crate::auth::PeerTls::new(&cluster.identity)?;
        let listener =
            http::TlsListener::bind(ctx.cfg.listen, tls.server, shutdown.clone()).await?;
        let mut app = peer::routes(ctx.clone());
        let control_plane = cluster.identity.control_plane();
        if control_plane {
            app = app.merge(admin_routes(ctx.clone()));
        } else {
            // Workers serve no admin API; `/v1` still answers 410 in a release build.
            #[cfg(not(feature = "legacy-v1"))]
            {
                app = app.merge(v2::v1_removed());
            }
        }
        let app = if control_plane {
            app.fallback(http::fallback)
        } else {
            app.fallback(worker_tls_fallback)
        };
        handles.push(spawn_server(listener, app, ctx.clone(), shutdown.clone()));
    }
    Ok(handles)
}

/// What a worker's TLS listener says to a `/v2` call (v2.md §11.13).
const WORKER_TLS: &str = "this machine is a worker: it serves no admin API; call a controller's \
                          endpoint";

/// The fallback of a worker's TLS listener: every `/v2` path and method is `403 forbidden`
/// (v2.md §11.13, decision 49), with or without a key and before any key is looked at (a
/// worker holds no cluster state to check one against); anything else is `404`.
async fn worker_tls_fallback(uri: axum::http::Uri) -> http::ApiError {
    let path = uri.path();
    if path == "/v3" || path.starts_with("/v3/") || path.starts_with("/v3:") {
        http::ApiError(crate::Error::forbidden(WORKER_TLS))
    } else {
        http::fallback().await
    }
}

/// Serves `app` (its routes and fallback, without [`outer_layers`]) on `listener` until the
/// shutdown.
fn spawn_server<L>(
    listener: L,
    app: axum::Router,
    ctx: ApiContext,
    shutdown: tokio::sync::watch::Receiver<bool>,
) -> tokio::task::JoinHandle<()>
where
    L: axum::serve::Listener<Addr = http::ConnInfo>,
    for<'a> http::ConnInfo:
        axum::extract::connect_info::Connected<axum::serve::IncomingStream<'a, L>>,
{
    // Each accepted connection is served by its own task, which outlives this one: dropping
    // the server future only stops accepting. So every request and every response body
    // watches `stop` (sent at the hard stop, and seen as well when this task ends or is
    // aborted, its sender dropped) and ends with it, which ends its connection. The stop
    // layer sits inside the request id layer, so the answer it gives a request it ends has
    // the error envelope and the request id like every other error (v2.md §5).
    let (stop_tx, stop_rx) = tokio::sync::watch::channel(false);
    let app = app.layer(axum::middleware::from_fn_with_state(
        Stops {
            hard: stop_rx,
            begun: shutdown.clone(),
        },
        until_stop,
    ));
    let app = outer_layers(app, ctx);
    tokio::spawn(async move {
        let graceful = http::wait_shutdown(shutdown.clone());
        let server = axum::serve(
            listener,
            app.into_make_service_with_connect_info::<http::ConnInfo>(),
        )
        .with_graceful_shutdown(graceful);
        // Long-polls and followed streams never end on their own: give them a grace period.
        let hard_stop = async {
            http::wait_shutdown(shutdown).await;
            tokio::time::sleep(std::time::Duration::from_secs(5)).await;
        };
        tokio::select! {
            r = server => {
                if let Err(e) = r {
                    tracing::warn!(error = %e, "api server stopped");
                }
            }
            _ = hard_stop => {}
        }
        let _ = stop_tx.send(true);
    })
}

/// The two moments of a server's stop ([`spawn_server`]): `begun`, the node's shutdown
/// signal; `hard`, its hard stop 5 s later.
#[derive(Clone)]
struct Stops {
    hard: tokio::sync::watch::Receiver<bool>,
    begun: tokio::sync::watch::Receiver<bool>,
}

/// Ends a request at the hard stop of the server that accepted it ([`spawn_server`]): a
/// handler still running is answered `504 unknown_outcome` (a read's handler `503
/// unavailable`, as soon as the shutdown begins), and a response body still being sent is cut,
/// which closes its
/// connection. An NDJSON stream (events, followed logs,
/// run logs) never ends by itself, so it ends cleanly, after its last whole frame, as soon as
/// the shutdown begins: the node stops without waiting out the hard stop, and a client that
/// follows reconnects (to another controller) from the last cursor it read.
async fn until_stop(
    axum::extract::State(stops): axum::extract::State<Stops>,
    req: axum::extract::Request,
    next: axum::middleware::Next,
) -> axum::response::Response {
    use axum::response::IntoResponse;
    let stop = stops.hard;
    // A read still running when the shutdown begins (a held long-poll such as a machine's
    // view poll) changes nothing: it is answered `503` then, and its caller asks another
    // controller. A write keeps until the hard stop, which lets it end with its outcome.
    let read = matches!(
        *req.method(),
        axum::http::Method::GET | axum::http::Method::HEAD
    );
    let cut = if read {
        stops.begun.clone()
    } else {
        stop.clone()
    };
    let response = tokio::select! {
        r = next.run(req) => r,
        () = http::wait_shutdown(cut) => {
            // v2.md §5: `503` says nothing was done, which holds for a read. A write ended at
            // the hard stop may already have been proposed: its outcome is unknown.
            let e = if read {
                crate::Error::unavailable(SHUTTING_DOWN)
            } else {
                crate::Error::unknown_outcome(format!(
                    "{SHUTTING_DOWN}: the request may or may not have taken effect"
                ))
            };
            return http::ApiError(e).into_response();
        }
    };
    let (parts, body) = response.into_parts();
    let ndjson = parts
        .headers
        .get(axum::http::header::CONTENT_TYPE)
        .is_some_and(|v| v.as_bytes().starts_with(b"application/x-ndjson"));
    let body = UntilStop {
        body,
        stop: Box::pin(http::wait_shutdown(stop)),
        stopped: false,
        ending: ndjson.then(|| Box::pin(http::wait_shutdown(stops.begun)) as StopFuture),
        ended: false,
    };
    axum::response::Response::from_parts(parts, axum::body::Body::new(body))
}

const SHUTTING_DOWN: &str = "this node is shutting down";

type StopFuture = std::pin::Pin<Box<dyn std::future::Future<Output = ()> + Send>>;

/// A response body that fails once its server stops ([`until_stop`]), or, for a stream
/// (`ending`), ends cleanly once the shutdown begins.
struct UntilStop {
    body: axum::body::Body,
    stop: StopFuture,
    stopped: bool,
    ending: Option<StopFuture>,
    ended: bool,
}

impl hyper::body::Body for UntilStop {
    type Data = bytes::Bytes;
    type Error = axum::Error;

    fn poll_frame(
        self: std::pin::Pin<&mut Self>,
        cx: &mut std::task::Context<'_>,
    ) -> std::task::Poll<Option<std::result::Result<hyper::body::Frame<bytes::Bytes>, axum::Error>>>
    {
        use std::task::Poll;
        let this = self.get_mut();
        if !this.stopped && this.stop.as_mut().poll(cx).is_ready() {
            this.stopped = true;
        }
        if this.stopped {
            return Poll::Ready(Some(Err(axum::Error::new(SHUTTING_DOWN))));
        }
        if !this.ended
            && let Some(ending) = this.ending.as_mut()
            && ending.as_mut().poll(cx).is_ready()
        {
            this.ended = true;
        }
        if this.ended {
            return Poll::Ready(None);
        }
        std::pin::Pin::new(&mut this.body).poll_frame(cx)
    }

    fn is_end_stream(&self) -> bool {
        self.ended || self.body.is_end_stream()
    }

    fn size_hint(&self) -> hyper::body::SizeHint {
        self.body.size_hint()
    }
}

/// `GET /v1/status` body.
#[derive(Clone, Debug, serde::Serialize, serde::Deserialize)]
pub struct ClusterStatus {
    pub id: uuid::Uuid,
    pub name: String,
    pub revision: u64,
    pub leader: Option<MachineId>,
    pub voters: Vec<MachineId>,
    pub machines: u64,
    pub pods: u64,
    pub instances: u64,
}

/// `GET /v1/resources` body.
#[derive(Clone, Debug, Default, serde::Serialize, serde::Deserialize)]
pub struct ClusterResources {
    pub capacity: Quantity,
    pub allocatable: Quantity,
    pub allocated: Quantity,
    pub available: Quantity,
}
