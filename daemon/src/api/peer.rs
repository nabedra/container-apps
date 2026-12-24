//! Owner: F. The peer API, `/peer/v1/...` on TLS 7400. Every call needs a client
//! certificate from the cluster CA; the certificate names the calling machine. A machine
//! the committed state no longer lists is answered `gone` (rule "Boot fencing"); the first
//! call of a registered, not yet joined machine marks it joined (rule "Join").

use super::ApiContext;
use super::http::{self, ApiError, ApiResult, ConnInfo, ok, parse_body, query_map};
use crate::error::Error;
use crate::raft::net::{CELL_TRANSITIONS_HEADER, CELL_TRANSITIONS_VERSION};
use crate::raft::net::{CONDITIONAL_DELETE_HEADER, CONDITIONAL_DELETE_VERSION};
use crate::raft::net::{GUARDED_SCALE_HEADER, GUARDED_SCALE_VERSION};
use crate::raft::net::{
    JOB_VOLUME_RECEIPTS_HEADER, JOB_VOLUME_RECEIPTS_VERSION, MACHINE_IDLE_HEADER,
    MACHINE_IDLE_VERSION, POD_RESTARTS_HEADER, POD_RESTARTS_VERSION,
};
use crate::raft::net::{SCOPED_ROLE_HEADER, SCOPED_ROLE_VERSION};
use crate::types::*;
use axum::Router;
use axum::body::{Body, Bytes};
use axum::extract::{ConnectInfo, DefaultBodyLimit, Path, RawQuery, State};
use axum::http::{HeaderMap, HeaderValue, Request, Response, header};
use axum::middleware::Next;
use axum::response::IntoResponse;
use axum::routing::{get, post};
use std::collections::HashSet;
use std::sync::{Mutex, OnceLock};

const PEER_BODY_LIMIT: usize = 8 << 20;
pub(crate) const OVERLAY_PATH: &str = "/peer/v1/overlay";
pub(crate) const ASSIGNMENT_SECRETS_PATH: &str = "/peer/v1/assignment-secrets";
/// (1.2.1) An ingress machine fetches the keys of the certificates its view selects.
pub(crate) const INGRESS_CERTIFICATE_KEYS_PATH: &str = "/peer/v1/ingress-certificate-keys";

/// The verified calling machine, set by [`peer_auth`].
#[derive(Clone, Debug)]
pub struct PeerMachine(pub MachineId, String);

/// Whether the calling machine's certificate is a control-plane identity (cluster CA, control
/// flag) rather than a worker's. Set by [`peer_auth`] from the certificate, never from a body.
#[derive(Clone, Copy, Debug)]
struct PeerControl(bool);

pub fn routes(ctx: ApiContext) -> Router {
    Router::new()
        .route("/peer/v1/view", get(view))
        .route("/peer/v1/ping", get(peer_ping))
        .route(
            crate::machine::authorization::PATH,
            post(renew_authorization),
        )
        .route(OVERLAY_PATH, post(publish_overlay))
        .route(ASSIGNMENT_SECRETS_PATH, post(assignment_secrets))
        .route(
            INGRESS_CERTIFICATE_KEYS_PATH,
            post(ingress_certificate_keys),
        )
        .route("/peer/v1/status", post(status))
        .route(
            crate::raft::net::WEBHOOK_PROTOCOL_PATH,
            get(webhook_protocol),
        )
        .route(
            "/peer/v1/raft",
            post(raft).layer(DefaultBodyLimit::max(http::RAFT_BODY_LIMIT)),
        )
        .route("/peer/v1/propose", post(propose))
        .route(CLAIM_EBS_PATH, post(claim_ebs))
        .route(WAKE_PATH, post(wake))
        .route(AUTOMATIC_CERTIFICATES_PATH, post(automatic_certificates))
        .route(
            HAND_OVER_PATH,
            post(hand_over).layer(DefaultBodyLimit::max(http::RAFT_BODY_LIMIT)),
        )
        .route(AUTOMATIC_ANSWERS_PATH, post(automatic_answers))
        .route(TAKEN_PORTS_PATH, post(taken_ports))
        .route(IMAGE_PRESENT_PATH, post(image_present))
        .route(crate::raft::net::USAGE_PATH, post(usage))
        .route(crate::raft::net::METRIC_PATH, post(metric))
        .route(crate::usage::REPORT_PATH, post(usage_report))
        .route(crate::update::REPORT_PATH, post(update_report))
        .route(crate::proxy::REPORT_PATH, post(ingress_report))
        .route(crate::proxy::DECLARED_IMAGES_PATH, post(declared_images))
        .route("/peer/v1/instances/{app}/{pod}/{n}/logs", get(logs))
        .route("/peer/v1/instances/{app}/{pod}/{n}/exec", post(exec))
        .route("/peer/v1/jobs/{app}/{pod}/{n}/logs", get(job_logs))
        .route("/peer/v1/volumes/usage", get(volume_usage))
        .route("/peer/v1/termination", get(termination))
        .nest_service("/peer/v1/admin", super::admin_routes(ctx.clone()))
        .route_layer(axum::middleware::from_fn_with_state(ctx.clone(), peer_auth))
        .layer(DefaultBodyLimit::max(PEER_BODY_LIMIT))
        .with_state(ctx)
}

async fn peer_auth(
    State(ctx): State<ApiContext>,
    mut req: Request<Body>,
    next: Next,
) -> Response<Body> {
    let peer = req
        .extensions()
        .get::<ConnectInfo<ConnInfo>>()
        .and_then(|c| c.0.peer.clone());
    let Some((machine, control, key_id)) = peer else {
        // The only `401` of the peer API: every handler behind this layer has a verified
        // machine. A relayed admin request with a bad key is counted by the controller the
        // client reached (`v2::auth`), never here.
        let remote = req
            .extensions()
            .get::<ConnectInfo<ConnInfo>>()
            .and_then(|c| c.0.remote);
        crate::api::audit::unauthenticated(remote, &peer_route(&req));
        return ApiError(Error::unauthenticated(
            "the peer API requires a client certificate from the cluster CA",
        ))
        .into_response();
    };
    // A peer of another daemon version is refused, Raft included (v2.md §16).
    let version = req
        .headers()
        .get(crate::v2::DAEMON_VERSION_HEADER)
        .and_then(|v| v.to_str().ok());
    if !version.is_some_and(crate::v2::daemon_version_compatible) {
        return ApiError(crate::v2::daemon_version_error(version)).into_response();
    }
    let path = req.uri().path();
    let renewal = path == crate::machine::authorization::PATH;
    // DECISIONS 36: a worker reaches `propose` only to forward its own leave; `propose`
    // refuses every other command from a worker identity.
    if !control
        && !renewal
        && !matches!(
            path,
            "/peer/v1/view"
                | "/peer/v1/status"
                | "/peer/v1/ping"
                | "/peer/v1/propose"
                | CLAIM_EBS_PATH
                | WAKE_PATH
                | OVERLAY_PATH
                | ASSIGNMENT_SECRETS_PATH
                | INGRESS_CERTIFICATE_KEYS_PATH
                | AUTOMATIC_CERTIFICATES_PATH
                | HAND_OVER_PATH
                | crate::usage::REPORT_PATH
                | crate::update::REPORT_PATH
                | crate::proxy::REPORT_PATH
                | crate::proxy::DECLARED_IMAGES_PATH
        )
    {
        return ApiError(Error::forbidden(
            "this peer operation requires a control-plane identity",
        ))
        .into_response();
    }
    // Raft traffic is never gated on this machine's state: a standby that is still catching
    // up would answer it with a read barrier that itself waits for Raft (and time the
    // leader's RPC out). Membership and `gone` are checked on every other peer call.
    if req.uri().path() != "/peer/v1/raft" {
        if let Err(e) = check_member(&ctx, machine).await {
            // A proposal refused here was never looked at: nothing was proposed.
            if req.uri().path() == crate::raft::net::PROPOSE_PATH {
                return proposal_answer(e);
            }
            return ApiError(e).into_response();
        }
    }
    let worker_auth = if !control && !renewal {
        match ctx.machine.as_ref().map(|ctx| ctx.authorization.clone()) {
            Some(auth) if auth.allowed(machine, &key_id, None) => Some(auth),
            _ => return worker_expired(),
        }
    } else {
        None
    };
    if !renewal {
        ctx.contact.touch(machine, now_ms());
    }
    req.extensions_mut()
        .insert(PeerMachine(machine, key_id.clone()));
    req.extensions_mut().insert(PeerControl(control));
    let Some(auth) = worker_auth else {
        return next.run(req).await;
    };
    let mut changes = auth.changed();
    let request = next.run(req);
    tokio::pin!(request);
    loop {
        if !auth.allowed(machine, &key_id, None) {
            return worker_expired();
        }
        tokio::select! {
            response = &mut request => return if auth.allowed(machine, &key_id, None) {
                response
            } else {
                worker_expired()
            },
            _ = changes.changed() => {},
            _ = tokio::time::sleep(std::time::Duration::from_millis(auth.remaining_ms())) => {}
        }
    }
}

/// The method and route template of a peer request, as an audit line names it: an admin
/// request relayed to `/peer/v1/admin` (routed further inside) is `/peer/v1/admin/{*path}`,
/// and the method is named by `audit::method_name`, so the set of routes stays small.
fn peer_route(req: &Request<Body>) -> String {
    let method = crate::api::audit::method_name(req.method());
    let template = req
        .extensions()
        .get::<axum::extract::MatchedPath>()
        .map_or("/peer/v1/admin/{*path}", |m| m.as_str());
    format!("{method} {template}")
}

fn worker_expired() -> Response<Body> {
    ApiError(Error::forbidden(
        "the worker has no current receiver authorization",
    ))
    .into_response()
}

async fn peer_ping() -> ApiResult {
    ok(&())
}

async fn renew_authorization(
    State(ctx): State<ApiContext>,
    axum::Extension(PeerMachine(machine, key_id)): axum::Extension<PeerMachine>,
    body: Bytes,
) -> ApiResult {
    let request: crate::machine::authorization::Request = parse_body(&body)?;
    let (cluster, state) = voter(&ctx)?;
    ok(&cluster
        .authorization_issuer
        .issue(cluster, state, machine, key_id, request)
        .await?)
}

async fn assignment_secrets(
    State(ctx): State<ApiContext>,
    axum::Extension(PeerMachine(machine, key_id)): axum::Extension<PeerMachine>,
    body: Bytes,
) -> ApiResult {
    let assignment: crate::state::secrets::Assignment = parse_body(&body)?;
    let (cluster, state) = voter(&ctx)?;
    let raft = cluster
        .raft
        .as_ref()
        .ok_or_else(|| Error::unavailable("this machine is not a voter"))?;
    raft.read_barrier().await?;
    let key = cluster.identity.keys.vault_key()?.clone();
    let state = state.clone();
    static SECRET_READS: tokio::sync::Semaphore = tokio::sync::Semaphore::const_new(8);
    let (mut values, ecr) = http::blocking_read(&SECRET_READS, move || {
        state.assignment_secrets(machine, &key_id, &assignment, &key)
    })
    .await?;
    // (1.2.2) `aws_iam` keys stay on this voter: the worker receives only the ECR login.
    if let Some(request) = ecr {
        let tokens = ctx
            .machine
            .as_ref()
            .map(|m| m.ecr.clone())
            .ok_or_else(|| Error::unavailable("this voter runs no machine context"))?;
        let auth = tokens
            .with_keys(&request.server, &request.keys, request.region.as_deref())
            .await?;
        values.registry = Some(crate::state::secrets::WorkerRegistryAuth {
            server: auth.server,
            username: auth.username,
            password: auth.password,
        });
    }
    ok(&values)
}

/// `POST /peer/v1/ingress-certificate-keys` `{"ids": [...]}` answers
/// `{"keys": {"<id>": "<PKCS#8 PEM>"}}` (1.2.1): voters only, after a read barrier, for a
/// committed ingress machine and IDs a route selects (`state::certificates::ingress_keys`).
/// No `Debug` on either body: the answer holds private keys.
#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct IngressCertificateKeysRequest {
    pub ids: Vec<String>,
}

#[derive(serde::Serialize, serde::Deserialize)]
pub(crate) struct IngressCertificateKeys {
    pub keys: std::collections::BTreeMap<String, String>,
}

async fn ingress_certificate_keys(
    State(ctx): State<ApiContext>,
    axum::Extension(PeerMachine(machine, key_id)): axum::Extension<PeerMachine>,
    body: Bytes,
) -> ApiResult {
    let request: IngressCertificateKeysRequest = parse_body(&body)?;
    let (cluster, state) = voter(&ctx)?;
    let raft = cluster
        .raft
        .as_ref()
        .ok_or_else(|| Error::unavailable("this machine is not a voter"))?;
    raft.read_barrier().await?;
    let key = cluster.identity.keys.vault_key()?.clone();
    let state = state.clone();
    static KEY_READS: tokio::sync::Semaphore = tokio::sync::Semaphore::const_new(8);
    let keys = http::blocking_read(&KEY_READS, move || {
        state.read(|c| {
            crate::state::certificates::ingress_keys(c, machine, &key_id, &request.ids, &key)
        })
    })
    .await?;
    ok(&IngressCertificateKeys { keys })
}

// ───────────────────────────── 1.2.6 automatic certificates ─────────────────────────────

/// Automatic certificates with their keys, for an ingress machine
/// (`state::automatic::deliver`).
pub(crate) const AUTOMATIC_CERTIFICATES_PATH: &str = "/peer/v1/automatic-certificates";
/// What an ingress machine's Caddy kept (`acme::handover`).
pub(crate) const HAND_OVER_PATH: &str = "/peer/v1/automatic-certificates/hand-over";
/// Asked of an ingress machine by the leader: does it answer the authority for a domain
/// (`acme::machines`)?
pub(crate) const AUTOMATIC_ANSWERS_PATH: &str = "/peer/v1/automatic-certificates/answers";
/// Asked of an ingress machine by the leader: which of ports 80 and 443 has another program?
pub(crate) const TAKEN_PORTS_PATH: &str = "/peer/v1/automatic-certificates/taken-ports";

/// `{"certificates": {"<id>": {"chain": "<PEM>", "key": "<PKCS#8 PEM>"}}}`. No `Debug`.
#[derive(serde::Serialize, serde::Deserialize)]
pub(crate) struct AutomaticCertificates {
    pub certificates: std::collections::BTreeMap<String, crate::state::automatic::Delivered>,
}

async fn automatic_certificates(
    State(ctx): State<ApiContext>,
    axum::Extension(PeerMachine(machine, key_id)): axum::Extension<PeerMachine>,
    body: Bytes,
) -> ApiResult {
    let request: IngressCertificateKeysRequest = parse_body(&body)?;
    let (cluster, state) = voter(&ctx)?;
    let raft = cluster
        .raft
        .as_ref()
        .ok_or_else(|| Error::unavailable("this machine is not a voter"))?;
    raft.read_barrier().await?;
    let key = cluster.identity.keys.vault_key()?.clone();
    let state = state.clone();
    static READS: tokio::sync::Semaphore = tokio::sync::Semaphore::const_new(8);
    let certificates = http::blocking_read(&READS, move || {
        state.read(|c| crate::state::automatic::deliver(c, machine, &key_id, &request.ids, &key))
    })
    .await?;
    ok(&AutomaticCertificates { certificates })
}

async fn hand_over(
    State(ctx): State<ApiContext>,
    axum::Extension(PeerMachine(machine, key_id)): axum::Extension<PeerMachine>,
    body: Bytes,
) -> ApiResult {
    let request: crate::acme::handover::HandOverRequest = parse_body(&body)?;
    let (cluster, state) = voter(&ctx)?;
    let raft = cluster
        .raft
        .as_ref()
        .ok_or_else(|| Error::unavailable("this machine is not a voter"))?;
    raft.read_barrier().await?;
    state.read(|c| crate::state::certificates::admitted_ingress(c, machine, &key_id))?;
    let key = cluster.identity.keys.vault_key()?.clone();
    ok(&crate::acme::handover::take(&ctx.cfg, raft, state, &key, machine, request).await?)
}

async fn automatic_answers(
    State(ctx): State<ApiContext>,
    me: Option<axum::Extension<PeerMachine>>,
    body: Bytes,
) -> ApiResult {
    caller(me)?;
    let request: crate::acme::machines::AnswersRequest = parse_body(&body)?;
    let machine = ctx
        .machine
        .as_ref()
        .ok_or_else(|| Error::unavailable("not initialised"))?;
    ok(&crate::acme::machines::Answers {
        answers: machine
            .automatic
            .answers(&request.domain, request.token.as_deref()),
    })
}

/// Asked of a controller by the leader ([`crate::builtin`]).
pub(crate) const IMAGE_PRESENT_PATH: &str = "/peer/v1/image-present";

async fn image_present(
    State(ctx): State<ApiContext>,
    me: Option<axum::Extension<PeerMachine>>,
    body: Bytes,
) -> ApiResult {
    caller(me)?;
    let asked: crate::builtin::ImagePresent = parse_body(&body)?;
    let machine = ctx
        .machine
        .as_ref()
        .ok_or_else(|| Error::unavailable("not initialised"))?;
    ok(&machine.runtime.image_present(&asked.image).await?)
}

async fn taken_ports(
    State(ctx): State<ApiContext>,
    me: Option<axum::Extension<PeerMachine>>,
) -> ApiResult {
    caller(me)?;
    let machine = ctx
        .machine
        .as_ref()
        .ok_or_else(|| Error::unavailable("not initialised"))?;
    ok(&machine.proxy.taken_ports().await)
}

pub(crate) const CLAIM_EBS_PATH: &str = "/peer/v1/volumes/claim-ebs";

async fn claim_ebs(
    State(ctx): State<ApiContext>,
    me: Option<axum::Extension<PeerMachine>>,
    body: Bytes,
) -> ApiResult {
    let machine = caller(me)?;
    let (request_id, external_id): (String, String) = parse_body(&body)?;
    if request_id.len() > 64 || external_id.len() != 21 {
        return Err(Error::invalid("invalid EBS claim").into());
    }
    let (cluster, _) = voter(&ctx)?;
    let raft = cluster
        .raft
        .as_ref()
        .ok_or_else(|| Error::unavailable("not a voter"))?;
    // No idempotency key. A lost answer must never be recoverable as another success.
    let leader = raft
        .leader()
        .filter(|l| l.is_self)
        .ok_or_else(|| Error::unavailable("not leader"))?;
    let outcome = raft
        .propose_as_leader(
            leader.term,
            Entry {
                command: Command::ClaimEbs {
                    machine,
                    request_id,
                    external_id,
                },
                at: now_ms(),
                idempotency: None,
            },
        )
        .await??;
    ok(&matches!(outcome, Outcome::Applied { applied: true }))
}

/// (1.2.2) `POST /peer/v1/wake`.
pub(crate) const WAKE_PATH: &str = "/peer/v1/wake";

/// The body of [`WAKE_PATH`].
#[derive(Debug, serde::Serialize, serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct WakeRequest {
    pub app: String,
}

/// `POST /peer/v1/wake {"app": "web"}` answers the `WakeResult` of a `WakeApp`: only for a caller
/// that is an ingress machine in committed state (after a read barrier), so the ingress machines
/// that are not voters can start a request-woken app.
///
/// Visitors cause these calls, so this voter proposes only when it reads that a pod starts, and
/// answers any other result from the read. The apply decides again, by the leader's clock: an app
/// at its `max_runtime` starts only if neither clock says that it is over.
async fn wake(
    State(ctx): State<ApiContext>,
    me: Option<axum::Extension<PeerMachine>>,
    body: Bytes,
) -> ApiResult {
    let from = caller(me)?;
    let request: WakeRequest = parse_body(&body)?;
    let (cluster, state) = voter(&ctx)?;
    let raft = cluster
        .raft
        .as_ref()
        .ok_or_else(|| Error::unavailable("this machine is not a voter"))?;
    raft.read_barrier().await?;
    let (state, app) = (state.clone(), request.app.clone());
    static WAKE_READS: tokio::sync::Semaphore = tokio::sync::Semaphore::const_new(8);
    let (record, result) = http::blocking_read(&WAKE_READS, move || {
        Ok((state.machine(from)?, state.wake_result(&app, now_ms())?))
    })
    .await?;
    if !record.is_some_and(|r| crate::proxy::is_ingress(&r)) {
        return Err(Error::forbidden("only an ingress machine may wake an app").into());
    }
    if result != WakeResult::Started {
        return ok(&result);
    }
    match raft
        .propose(Command::WakeApp { app: request.app }, None)
        .await??
    {
        Outcome::Wake { result } => ok(&result),
        other => Err(Error::internal(format!("unexpected wake outcome {other:?}")).into()),
    }
}

/// Voters only (members hold no state): `gone` for a removed machine, joined on first call.
async fn check_member(ctx: &ApiContext, machine: MachineId) -> crate::Result<()> {
    let Some(cluster) = &ctx.cluster else {
        return Err(Error::unavailable("this daemon is not initialised"));
    };
    let Some(state) = cluster.group_state() else {
        return Ok(());
    };
    // Reads run on the blocking pool: a busy read connection never stalls a runtime worker.
    let lookup = |state: &crate::state::StateReader| {
        let state = state.clone();
        http::blocking_read(&http::PEER_MEMBERSHIP_READS, move || {
            state.peer_joined(machine)
        })
    };
    let record = match lookup(state).await? {
        Some(r) => Some(r),
        None => {
            // A record committed but not yet applied here must not be answered `gone`.
            if let Some(raft) = &cluster.raft {
                raft.read_barrier().await?;
            }
            lookup(state).await?
        }
    };
    match record {
        None => Err(Error::gone(format!(
            "machine {machine} was removed from the cluster"
        ))),
        Some(false) => {
            mark_joined(cluster, machine);
            Ok(())
        }
        Some(true) => Ok(()),
    }
}

fn marking() -> &'static Mutex<HashSet<MachineId>> {
    static M: OnceLock<Mutex<HashSet<MachineId>>> = OnceLock::new();
    M.get_or_init(|| Mutex::new(HashSet::new()))
}

/// Commits `joined = true` once (deduplicated while a proposal is in flight).
fn mark_joined(cluster: &crate::NodeCluster, machine: MachineId) {
    let Some(raft) = cluster.raft.clone() else {
        return;
    };
    {
        let Ok(mut set) = marking().lock() else {
            return;
        };
        if !set.insert(machine) {
            return;
        }
    }
    tokio::spawn(async move {
        let cmd = Command::SetMachineState {
            id: machine,
            state: None,
            reachable: None,
            joined: Some(true),
            labels: None,
        };
        if let Err(e) = raft.propose(cmd, None).await {
            tracing::warn!(%machine, error = %e, "could not mark machine joined");
        }
        if let Ok(mut set) = marking().lock() {
            set.remove(&machine);
        }
    });
}

fn caller(req_machine: Option<axum::Extension<PeerMachine>>) -> crate::Result<MachineId> {
    req_machine
        .map(|e| e.0.0)
        .ok_or_else(|| Error::unauthenticated("no peer machine"))
}

fn enrolled(ctx: &ApiContext) -> crate::Result<&crate::NodeCluster> {
    ctx.cluster
        .as_ref()
        .ok_or_else(|| Error::unavailable("not initialised"))
}

fn voter(ctx: &ApiContext) -> crate::Result<(&crate::NodeCluster, &crate::state::StateReader)> {
    let cluster = ctx
        .cluster
        .as_ref()
        .ok_or_else(|| Error::unavailable("not initialised"))?;
    let state = cluster
        .group_state()
        .ok_or_else(|| Error::unavailable("this machine is not a voter"))?;
    Ok((cluster, state))
}

async fn publish_overlay(
    State(ctx): State<ApiContext>,
    me: Option<axum::Extension<PeerMachine>>,
    body: Bytes,
) -> ApiResult {
    let id = caller(me)?;
    let identity: OverlayIdentity = parse_body(&body)?;
    identity.validate()?;
    let (cluster, _) = voter(&ctx)?;
    let raft = cluster
        .raft
        .as_ref()
        .filter(|raft| raft.membership().voters.contains(&raft.me()))
        .ok_or_else(|| Error::unavailable("this machine is not a voter"))?;
    raft.propose_no_read(Command::SetMachineOverlay { id, identity }, None)
        .await??;
    ok(&())
}

async fn view(
    State(ctx): State<ApiContext>,
    me: Option<axum::Extension<PeerMachine>>,
    RawQuery(q): RawQuery,
) -> ApiResult {
    let from = caller(me)?;
    #[cfg(feature = "integration-faults")]
    crate::probe::view_voter(ctx.cfg.advertise.unwrap_or(ctx.cfg.listen), true);
    let q = query_map(q.as_deref());
    let machine: MachineId = match q.get("machine") {
        Some(s) => s.parse()?,
        None => from,
    };
    if machine != from {
        return Err(Error::forbidden("a machine may only read its own view").into());
    }
    let number = |name: &str| -> crate::Result<u64> {
        match q.get(name).filter(|s| !s.is_empty()) {
            Some(s) => s
                .parse()
                .map_err(|_| Error::invalid(format!("{name} must be a non-negative integer"))),
            None => Ok(0),
        }
    };
    // What the machine holds (see `machine::view`): its view's index, the index its endpoint
    // section is exact at, and the hashes of its sections and reached apps.
    let poll = crate::machine::view::Poll {
        cursor: number("cursor")?,
        base: number("base")?,
        sections: number("sections")?,
        reach: number("reach")?,
    };
    let (cluster, state) = voter(&ctx)?;
    // G07_NoConcurrentStatefulWriter: a machine that has not had its view confirmed since its
    // daemon started says so (`confirm=1`). Such a poll is answered only after a read barrier,
    // so the answer reflects every entry committed before the poll (a removal included),
    // never a lagging voter's applied state. Without a quorum the barrier fails
    // `unavailable`: the machine stays unconfirmed and starts no stateful instance. It is
    // answered at once (no long-poll hold), and ordinary polls are served from applied state.
    let confirm = http::flag(&q, "confirm");
    let hold = if confirm {
        let raft = cluster
            .raft
            .as_ref()
            .ok_or_else(|| Error::unavailable("this machine is not a voter"))?;
        raft.read_barrier().await?;
        let st = state.clone();
        let present = http::blocking_read(&http::PEER_MEMBERSHIP_READS, move || {
            st.peer_present(machine)
        })
        .await?;
        if !present {
            return Err(
                Error::gone(format!("machine {machine} was removed from the cluster")).into(),
            );
        }
        std::time::Duration::ZERO
    } else {
        ctx.cfg.view_poll_timeout
    };
    // The view carries the current voters, so plain members keep `local.db`'s voter list
    // (sync targets, SWIM seeds, admin relays) current (A1/D seam: "voters" in the view).
    // They are part of the view's sections, so a change of voters is sent as one.
    let mut extra = std::collections::BTreeMap::new();
    if let Some(raft) = cluster.raft.as_ref() {
        if raft.worker_receipts_active() {
            extra.insert(
                crate::machine::status::WORKER_RECEIPTS_VIEW_KEY.into(),
                serde_json::Value::Bool(true),
            );
        }
        if raft.route_receipts_active() {
            extra.insert(
                crate::machine::status::ROUTE_RECEIPTS_VIEW_KEY.into(),
                serde_json::Value::Bool(true),
            );
        }
        if raft.volume_receipts_active() {
            extra.insert(
                crate::machine::status::VOLUME_RECEIPTS_VIEW_KEY.into(),
                serde_json::Value::Bool(true),
            );
        }
        if raft.job_volume_receipts_active() {
            extra.insert(
                crate::machine::volume_observer::JOB_RECEIPTS_VIEW_KEY.into(),
                serde_json::Value::Bool(true),
            );
        }
        if raft.pod_restarts_active() {
            extra.insert(
                crate::machine::start_occurrences::VIEW_KEY.into(),
                serde_json::Value::Bool(true),
            );
        }
        let leader = raft.leader();
        if (raft.worker_receipts_active()
            || raft.route_receipts_active()
            || raft.volume_receipts_active())
            && let Some(leader) = &leader
        {
            extra.insert(
                crate::machine::status::WORKER_RECEIPT_LEADER_KEY.into(),
                serde_json::json!(leader.addr),
            );
        }
        // FT-036: the leader this voter knows, by id and address, so a machine outside the
        // group (a worker has no Raft membership to look an address up in) can name it in
        // its local status, now and once cut off.
        if let Some(leader) = &leader {
            extra.insert(
                crate::machine::view::LEADER_KEY.into(),
                serde_json::json!(crate::machine::view::KnownLeader {
                    id: Some(leader.id),
                    addr: serde_json::json!(leader.addr),
                }),
            );
        }
        if let Ok(v) = crate::cluster::voter_addrs(raft, state) {
            if !v.is_empty() {
                extra.insert(crate::machine::VOTERS_KEY.into(), serde_json::json!(v));
            }
        }
    }
    let data_key = cluster.identity.keys.data_key.clone();
    let response = crate::machine::view::build_delta_with(
        state,
        machine,
        poll,
        hold,
        extra,
        data_key,
        |delta| {
            let started = std::time::Instant::now();
            let response = http::json_response(axum::http::StatusCode::OK, &delta);
            crate::probe::VIEW_ENCODE.since(started);
            response
        },
    )
    .await?;
    Ok(response)
}

async fn status(
    State(ctx): State<ApiContext>,
    me: Option<axum::Extension<PeerMachine>>,
    body: Bytes,
) -> ApiResult {
    let from = caller(me)?;
    let request: crate::machine::status::WorkerStatus = parse_body(&body)?;
    let shares_entry = crate::machine::status::shares_entry(&request);
    let crate::machine::status::WorkerStatus {
        report,
        starts,
        restarts,
        routes,
        volumes,
        deleted_disks,
    } = request;
    if report.machine != from {
        return Err(Error::forbidden("a machine may only report its own instances").into());
    }
    let (cluster, _) = voter(&ctx)?;
    let raft = cluster
        .raft
        .as_ref()
        .ok_or_else(|| Error::unavailable("this machine is not a voter"))?;
    // The starts are recorded first: a pod's start is never behind its Ready.
    let with_report: &[_] = if shares_entry { &starts } else { &[] };
    if !shares_entry {
        crate::machine::status::ingest_starts(raft, from, &starts).await?;
    }
    let restarts = crate::machine::status::ingest_restarts(raft, from, &restarts).await?;
    let routes = crate::machine::status::ingest_routes(raft, from, &routes).await?;
    let volumes = crate::machine::status::ingest_volumes(raft, from, &volumes).await?;
    let deleted_disks =
        crate::machine::status::ingest_deleted_disks(raft, from, &deleted_disks).await?;
    let status = crate::machine::status::ingest(raft, &ctx.metrics, with_report, report).await?;
    ok(&crate::machine::status::WorkerAck {
        status,
        starts,
        restarts,
        routes,
        volumes,
        deleted_disks,
    })
}

async fn raft(
    State(ctx): State<ApiContext>,
    me: Option<axum::Extension<PeerMachine>>,
    headers: HeaderMap,
    body: Bytes,
) -> ApiResult {
    let from = caller(me)?;
    // Raft RPCs reach every enrolled machine: one added to the group after its daemon
    // started holds a Raft instance but no exposed state reader yet.
    let cluster = enrolled(&ctx)?;
    let raft = cluster
        .raft
        .as_ref()
        .ok_or_else(|| Error::unavailable("this machine runs no Raft instance"))?;
    // A machine this one's applied state lists as removed takes no part in Raft any more,
    // whatever its certificate says. Only positive evidence counts (a record not applied
    // here yet is no reason to refuse a new leader), and the lookup is local and in memory:
    // Raft traffic never waits on a read barrier or on the shared SQLite read connection.
    if raft.is_removed(from) {
        return Err(Error::gone(format!("machine {from} was removed from the cluster")).into());
    }
    use crate::raft::net::{WEBHOOK_PROTOCOL_HEADER, WEBHOOK_PROTOCOL_VERSION};
    if raft.webhook_protocol_active()
        && headers
            .get(WEBHOOK_PROTOCOL_HEADER)
            .and_then(|v| v.to_str().ok())
            != Some(WEBHOOK_PROTOCOL_VERSION)
    {
        return Err(Error::unavailable("Raft peer lacks active webhook protocol").into());
    }
    use crate::raft::net::{CRON_REPLAY_HEADER, CRON_REPLAY_VERSION};
    if raft.cron_replay_active()
        && headers
            .get(CRON_REPLAY_HEADER)
            .and_then(|v| v.to_str().ok())
            != Some(CRON_REPLAY_VERSION)
    {
        return Err(Error::unavailable("Raft peer lacks active cron replay protocol").into());
    }
    if raft.guarded_scale_active()
        && headers
            .get(GUARDED_SCALE_HEADER)
            .and_then(|value| value.to_str().ok())
            != Some(GUARDED_SCALE_VERSION)
    {
        return Err(Error::unavailable("Raft peer lacks active guarded scale").into());
    }
    if raft.conditional_delete_active()
        && headers
            .get(CONDITIONAL_DELETE_HEADER)
            .and_then(|value| value.to_str().ok())
            != Some(CONDITIONAL_DELETE_VERSION)
    {
        return Err(Error::unavailable("Raft peer lacks active conditional delete").into());
    }
    use crate::raft::net::{CELL_DRAIN_HEADER, CELL_DRAIN_VERSION};
    use crate::raft::net::{LIFECYCLE_EVENTS_HEADER, LIFECYCLE_EVENTS_VERSION};
    use crate::raft::net::{MACHINE_SUSPICION_HEADER, MACHINE_SUSPICION_VERSION};
    use crate::raft::net::{ROUTE_RECEIPTS_HEADER, ROUTE_RECEIPTS_VERSION};
    use crate::raft::net::{VOLUME_RECEIPTS_HEADER, VOLUME_RECEIPTS_VERSION};
    use crate::raft::net::{WORKER_RECEIPTS_HEADER, WORKER_RECEIPTS_VERSION};
    if raft.lifecycle_events_active()
        && headers
            .get(LIFECYCLE_EVENTS_HEADER)
            .and_then(|v| v.to_str().ok())
            != Some(LIFECYCLE_EVENTS_VERSION)
    {
        return Err(Error::unavailable("Raft peer lacks active lifecycle events").into());
    }
    if raft.machine_suspicion_active()
        && headers
            .get(MACHINE_SUSPICION_HEADER)
            .and_then(|v| v.to_str().ok())
            != Some(MACHINE_SUSPICION_VERSION)
    {
        return Err(Error::unavailable("Raft peer lacks active machine suspicion").into());
    }
    if raft.cell_drain_active()
        && headers
            .get(CELL_DRAIN_HEADER)
            .and_then(|value| value.to_str().ok())
            != Some(CELL_DRAIN_VERSION)
    {
        return Err(Error::unavailable("Raft peer lacks active cell drain").into());
    }
    if raft.scoped_roles_active()
        && headers
            .get(SCOPED_ROLE_HEADER)
            .and_then(|value| value.to_str().ok())
            != Some(SCOPED_ROLE_VERSION)
    {
        return Err(Error::unavailable("Raft peer lacks active scoped roles").into());
    }
    if raft.worker_receipts_active()
        && headers
            .get(WORKER_RECEIPTS_HEADER)
            .and_then(|value| value.to_str().ok())
            != Some(WORKER_RECEIPTS_VERSION)
    {
        return Err(Error::unavailable("Raft peer lacks active worker receipts").into());
    }
    if raft.route_receipts_active()
        && headers
            .get(ROUTE_RECEIPTS_HEADER)
            .and_then(|value| value.to_str().ok())
            != Some(ROUTE_RECEIPTS_VERSION)
    {
        return Err(Error::unavailable("Raft peer lacks active route receipts").into());
    }
    if raft.volume_receipts_active()
        && headers
            .get(VOLUME_RECEIPTS_HEADER)
            .and_then(|value| value.to_str().ok())
            != Some(VOLUME_RECEIPTS_VERSION)
    {
        return Err(Error::unavailable("Raft peer lacks active volume receipts").into());
    }
    if raft.machine_idle_active()
        && headers
            .get(MACHINE_IDLE_HEADER)
            .and_then(|v| v.to_str().ok())
            != Some(MACHINE_IDLE_VERSION)
    {
        return Err(Error::unavailable("Raft peer lacks active machine idle episodes").into());
    }
    if raft.job_volume_receipts_active()
        && headers
            .get(JOB_VOLUME_RECEIPTS_HEADER)
            .and_then(|v| v.to_str().ok())
            != Some(JOB_VOLUME_RECEIPTS_VERSION)
    {
        return Err(Error::unavailable("Raft peer lacks active job volume receipts").into());
    }
    if raft.pod_restarts_active()
        && headers
            .get(POD_RESTARTS_HEADER)
            .and_then(|v| v.to_str().ok())
            != Some(POD_RESTARTS_VERSION)
    {
        return Err(Error::unavailable("Raft peer lacks active pod restart receipts").into());
    }
    if raft.cell_transitions_active()
        && headers
            .get(CELL_TRANSITIONS_HEADER)
            .and_then(|v| v.to_str().ok())
            != Some(CELL_TRANSITIONS_VERSION)
    {
        return Err(Error::unavailable("Raft peer lacks active cell transitions").into());
    }
    let out = raft.handle_rpc(from, body).await?;
    let mut r = Response::new(Body::from(out));
    r.headers_mut().insert(
        header::CONTENT_TYPE,
        HeaderValue::from_static("application/json"),
    );
    r.headers_mut().insert(
        WEBHOOK_PROTOCOL_HEADER,
        HeaderValue::from_static(WEBHOOK_PROTOCOL_VERSION),
    );
    r.headers_mut().insert(
        CRON_REPLAY_HEADER,
        HeaderValue::from_static(CRON_REPLAY_VERSION),
    );
    r.headers_mut().insert(
        GUARDED_SCALE_HEADER,
        HeaderValue::from_static(GUARDED_SCALE_VERSION),
    );
    r.headers_mut().insert(
        CONDITIONAL_DELETE_HEADER,
        HeaderValue::from_static(CONDITIONAL_DELETE_VERSION),
    );
    r.headers_mut().insert(
        LIFECYCLE_EVENTS_HEADER,
        HeaderValue::from_static(LIFECYCLE_EVENTS_VERSION),
    );
    r.headers_mut().insert(
        MACHINE_SUSPICION_HEADER,
        HeaderValue::from_static(MACHINE_SUSPICION_VERSION),
    );
    r.headers_mut().insert(
        WORKER_RECEIPTS_HEADER,
        HeaderValue::from_static(WORKER_RECEIPTS_VERSION),
    );
    r.headers_mut().insert(
        ROUTE_RECEIPTS_HEADER,
        HeaderValue::from_static(ROUTE_RECEIPTS_VERSION),
    );
    r.headers_mut().insert(
        VOLUME_RECEIPTS_HEADER,
        HeaderValue::from_static(VOLUME_RECEIPTS_VERSION),
    );
    r.headers_mut().insert(
        MACHINE_IDLE_HEADER,
        HeaderValue::from_static(MACHINE_IDLE_VERSION),
    );
    r.headers_mut().insert(
        JOB_VOLUME_RECEIPTS_HEADER,
        HeaderValue::from_static(JOB_VOLUME_RECEIPTS_VERSION),
    );
    r.headers_mut().insert(
        POD_RESTARTS_HEADER,
        HeaderValue::from_static(POD_RESTARTS_VERSION),
    );
    r.headers_mut().insert(
        CELL_DRAIN_HEADER,
        HeaderValue::from_static(CELL_DRAIN_VERSION),
    );
    r.headers_mut().insert(
        CELL_TRANSITIONS_HEADER,
        HeaderValue::from_static(CELL_TRANSITIONS_VERSION),
    );
    r.headers_mut().insert(
        SCOPED_ROLE_HEADER,
        HeaderValue::from_static(SCOPED_ROLE_VERSION),
    );
    Ok(r)
}

async fn webhook_protocol() -> ApiResult {
    use crate::raft::net::{CELL_DRAIN_HEADER, CELL_DRAIN_VERSION};
    use crate::raft::net::{CRON_REPLAY_HEADER, CRON_REPLAY_VERSION};
    use crate::raft::net::{LIFECYCLE_EVENTS_HEADER, LIFECYCLE_EVENTS_VERSION};
    use crate::raft::net::{MACHINE_SUSPICION_HEADER, MACHINE_SUSPICION_VERSION};
    use crate::raft::net::{ROUTE_RECEIPTS_HEADER, ROUTE_RECEIPTS_VERSION};
    use crate::raft::net::{VOLUME_RECEIPTS_HEADER, VOLUME_RECEIPTS_VERSION};
    use crate::raft::net::{WEBHOOK_PROTOCOL_HEADER, WEBHOOK_PROTOCOL_VERSION};
    use crate::raft::net::{WORKER_RECEIPTS_HEADER, WORKER_RECEIPTS_VERSION};
    let mut response = Response::new(Body::empty());
    response.headers_mut().insert(
        MACHINE_IDLE_HEADER,
        HeaderValue::from_static(MACHINE_IDLE_VERSION),
    );
    response.headers_mut().insert(
        JOB_VOLUME_RECEIPTS_HEADER,
        HeaderValue::from_static(JOB_VOLUME_RECEIPTS_VERSION),
    );
    response.headers_mut().insert(
        POD_RESTARTS_HEADER,
        HeaderValue::from_static(POD_RESTARTS_VERSION),
    );
    response.headers_mut().insert(
        VOLUME_RECEIPTS_HEADER,
        HeaderValue::from_static(VOLUME_RECEIPTS_VERSION),
    );
    response.headers_mut().insert(
        ROUTE_RECEIPTS_HEADER,
        HeaderValue::from_static(ROUTE_RECEIPTS_VERSION),
    );
    response.headers_mut().insert(
        WORKER_RECEIPTS_HEADER,
        HeaderValue::from_static(WORKER_RECEIPTS_VERSION),
    );
    response.headers_mut().insert(
        SCOPED_ROLE_HEADER,
        HeaderValue::from_static(SCOPED_ROLE_VERSION),
    );
    response.headers_mut().insert(
        CELL_DRAIN_HEADER,
        HeaderValue::from_static(CELL_DRAIN_VERSION),
    );
    response.headers_mut().insert(
        CELL_TRANSITIONS_HEADER,
        HeaderValue::from_static(CELL_TRANSITIONS_VERSION),
    );
    response.headers_mut().insert(
        MACHINE_SUSPICION_HEADER,
        HeaderValue::from_static(MACHINE_SUSPICION_VERSION),
    );
    response.headers_mut().insert(
        CRON_REPLAY_HEADER,
        HeaderValue::from_static(CRON_REPLAY_VERSION),
    );
    response.headers_mut().insert(
        WEBHOOK_PROTOCOL_HEADER,
        HeaderValue::from_static(WEBHOOK_PROTOCOL_VERSION),
    );
    response.headers_mut().insert(
        CONDITIONAL_DELETE_HEADER,
        HeaderValue::from_static(CONDITIONAL_DELETE_VERSION),
    );
    response.headers_mut().insert(
        LIFECYCLE_EVENTS_HEADER,
        HeaderValue::from_static(LIFECYCLE_EVENTS_VERSION),
    );
    response.headers_mut().insert(
        GUARDED_SCALE_HEADER,
        HeaderValue::from_static(GUARDED_SCALE_VERSION),
    );
    Ok(response)
}

/// `POST /peer/v1/propose`. An error answer says whether nothing was proposed
/// ([`proposal_answer`]), so the forwarding follower answers its own caller `503` for a refusal
/// and `504` only when the proposal may have been made.
async fn propose(
    state: State<ApiContext>,
    me: Option<axum::Extension<PeerMachine>>,
    control: Option<axum::Extension<PeerControl>>,
    request_id: Option<axum::Extension<http::RequestId>>,
    body: Bytes,
) -> Response<Body> {
    let request_id = request_id.map(|r| r.0.0).unwrap_or_default();
    match take_proposal(state, me, control, &request_id, body).await {
        Ok(r) => r,
        Err(e) => proposal_answer(e.0),
    }
}

/// The error answer of the propose route, marked ([`crate::raft::net::PROPOSAL_HEADER`]) when
/// nothing was proposed: every error but `unknown_outcome` is answered before the leader
/// appends anything ([`crate::raft::proposal_refusal`]).
fn proposal_answer(e: Error) -> Response<Body> {
    let refusal = crate::raft::proposal_refusal(&e);
    let mut r = ApiError(e).into_response();
    if let Some(refusal) = refusal {
        r.headers_mut().insert(
            crate::raft::net::PROPOSAL_HEADER,
            HeaderValue::from_static(refusal),
        );
    }
    r
}

async fn take_proposal(
    State(ctx): State<ApiContext>,
    me: Option<axum::Extension<PeerMachine>>,
    control: Option<axum::Extension<PeerControl>>,
    request_id: &str,
    body: Bytes,
) -> ApiResult {
    let from = caller(me)?;
    let req: ForwardBody = parse_body(&body)?;
    let own_leave = is_own_leave(from, &req);
    // DECISIONS 36: a worker identity (from its certificate) forwards exactly one command,
    // setting its own machine to leaving with every other field empty.
    if !control.is_some_and(|c| c.0.0) && !own_leave {
        return Err(Error::forbidden(
            "a worker may forward only its own leave (its own machine to leaving, nothing else)",
        )
        .into());
    }
    let cluster = enrolled(&ctx)?;
    let raft = cluster
        .raft
        .as_ref()
        .ok_or_else(|| Error::unavailable("this machine is not a voter"))?;
    if forwards_overlay(&req.command) && !raft.membership().voters.contains(&from) {
        return Err(Error::forbidden("only a voter may forward a machine overlay identity").into());
    }
    // (1.2.2) A wake is proposed by the voter that checked its ingress caller.
    if forwards_wake(&req.command) && !raft.membership().voters.contains(&from) {
        return Err(Error::forbidden("only a voter may forward a wake").into());
    }
    if own_leave {
        // A leave drains the machine: refused as a drain is when its data cannot move, with
        // the one message of `state::drain` that names each app and volume (decision 46,
        // EDGE-302). This is where the leave of a worker and of a standby controller is
        // decided, so the read is linearizable: a volume committed before the leave was asked
        // is seen here.
        let state = cluster
            .group_state()
            .ok_or_else(|| Error::unavailable("this machine is not a voter"))?
            .clone();
        raft.read_barrier().await?;
        let refusal = http::blocking_read(&http::PEER_MEMBERSHIP_READS, move || {
            state.local_volume_refusal(from, crate::state::drain::Vacate::Leave)
        })
        .await?;
        if let Some(refusal) = refusal {
            return Err(refusal.into());
        }
    }
    // A voter's own leave comes here too, as Raft forwards its proposal to the leader: that
    // voter writes the audit line itself (`v2::local::leave`).
    let voter = raft.membership().voters.contains(&from);
    let resp: crate::raft::ForwardAnswer =
        raft.handle_forward(req.command, req.idempotency).await?;
    if own_leave && !voter && resp.response.is_ok() {
        // The leave a worker or a standby controller was asked on its own Unix socket: this
        // voter decided it, for that machine's local operator.
        crate::api::audit::record(
            "machine.left",
            &format!("machine/{from}"),
            "local",
            "ok",
            request_id,
        );
    }
    ok(&resp)
}

/// `req` is the calling machine's own leave and nothing more: `SetMachineState` of `from` to
/// `Leaving`, every other field of the command empty, no idempotency key, not in a batch.
fn is_own_leave(from: MachineId, req: &ForwardBody) -> bool {
    req.idempotency.is_none()
        && matches!(
            &req.command,
            Command::SetMachineState {
                id,
                state: Some(OperationalState::Leaving),
                reachable: None,
                joined: None,
                labels: None,
            } if *id == from
        )
}

fn forwards_overlay(command: &Command) -> bool {
    match command {
        Command::SetMachineOverlay { .. } => true,
        Command::Batch { commands } => commands.iter().any(forwards_overlay),
        _ => false,
    }
}

fn forwards_wake(command: &Command) -> bool {
    match command {
        Command::WakeApp { .. } => true,
        Command::Batch { commands } => commands.iter().any(forwards_wake),
        _ => false,
    }
}

type ForwardBody = super::ForwardRequest;

/// `POST /peer/v1/usage`: instance usage another voter received in status reports.
/// The sending voter verified the identity of the machine that measured it.
async fn usage(
    State(ctx): State<ApiContext>,
    me: Option<axum::Extension<PeerMachine>>,
    headers: HeaderMap,
    body: Bytes,
) -> ApiResult {
    let from = caller(me)?;
    let (cluster, _) = voter(&ctx)?;
    let raft = cluster
        .raft
        .as_ref()
        .ok_or_else(|| Error::unavailable("this machine is not a voter"))?;
    if !raft.membership().voters.contains(&from) {
        return Err(Error::forbidden("only a voter hands usage on").into());
    }
    let machine = headers
        .get("x-nca-usage-machine")
        .and_then(|value| value.to_str().ok())
        .and_then(|value| value.parse::<MachineId>().ok());
    let usage: Vec<(InstanceId, Usage)> = parse_body(&body)?;
    if let Ok(mut m) = ctx.metrics.lock() {
        for (i, u) in usage {
            m.record_usage(i, u, machine);
        }
    }
    ok(&serde_json::json!({}))
}

/// (1.1.0, P10) `POST /peer/v1/usage-report`: a machine's usage report (`crate::usage`). Only
/// the leader takes it; the answer is the sequence committed for the machine.
async fn usage_report(
    State(ctx): State<ApiContext>,
    me: Option<axum::Extension<PeerMachine>>,
    body: Bytes,
) -> ApiResult {
    let from = caller(me)?;
    let report: UsageReport = parse_body(&body)?;
    let (cluster, state) = voter(&ctx)?;
    let raft = cluster
        .raft
        .as_ref()
        .ok_or_else(|| Error::unavailable("this machine is not a voter"))?;
    ok(&crate::usage::accept_report(raft, state, from, report)?)
}

/// (1.2.4) `POST /peer/v1/update`: the version a machine runs as an active member, or its try to
/// move to the target that failed (`update::machine`). Repeated until answered, so a repeat
/// changes nothing.
async fn update_report(
    State(ctx): State<ApiContext>,
    me: Option<axum::Extension<PeerMachine>>,
    body: Bytes,
) -> ApiResult {
    let machine = caller(me)?;
    let report: crate::update::machine::Report = parse_body(&body)?;
    let (cluster, state) = voter(&ctx)?;
    let raft = cluster
        .raft
        .as_ref()
        .ok_or_else(|| Error::unavailable("this machine is not a voter"))?;
    if !crate::v2::daemon_version_compatible(&report.version) {
        return Err(crate::v2::daemon_version_error(Some(&report.version)).into());
    }
    let op = match report.failed {
        Some(f) => UpdateOp::Failed {
            machine,
            attempt: f.attempt,
            reason: f.reason.chars().take(1_000).collect(),
        },
        None => {
            let known = state.machine(machine)?;
            if known.is_some_and(|m| m.info.daemon_version == report.version) {
                return ok(&serde_json::json!({}));
            }
            UpdateOp::Runs {
                machine,
                version: report.version,
            }
        }
    };
    raft.propose_no_read(Command::Update { op }, None).await??;
    ok(&serde_json::json!({}))
}

/// (1.2.6) `POST /peer/v1/ingress`: how a machine's move from Caddy went, or what is wrong with its
/// ingress now (`proxy::Report`). Repeated until the machine's view says the same.
async fn ingress_report(
    State(ctx): State<ApiContext>,
    me: Option<axum::Extension<PeerMachine>>,
    body: Bytes,
) -> ApiResult {
    let machine = caller(me)?;
    let report: crate::proxy::Report = parse_body(&body)?;
    if report.state == IngressState::Switching {
        return Err(Error::forbidden("the leader decides which ingress machine moves").into());
    }
    let (cluster, state) = voter(&ctx)?;
    let raft = cluster
        .raft
        .as_ref()
        .ok_or_else(|| Error::unavailable("this machine is not a voter"))?;
    let reason = report
        .reason
        .map(|reason| reason.chars().take(1_000).collect::<String>());
    let known = state.ingress_machine(machine)?.is_some_and(|row| {
        (row.state, row.attempt, &row.reason) == (report.state, report.attempt, &reason)
    });
    if !known {
        let command = Command::IngressMove {
            machine,
            state: report.state,
            attempt: report.attempt,
            reason,
        };
        raft.propose_no_read(command, None).await??;
    }
    ok(&serde_json::json!({}))
}

/// (1.2.6) `POST /peer/v1/declared-images`: which of these images a declaration names. A machine asks
/// before it removes one.
async fn declared_images(
    State(ctx): State<ApiContext>,
    me: Option<axum::Extension<PeerMachine>>,
    body: Bytes,
) -> ApiResult {
    caller(me)?;
    let asked: crate::proxy::Images = parse_body(&body)?;
    let (_, state) = voter(&ctx)?;
    ok(&crate::proxy::Images {
        names: state.declared_images(&asked.names)?,
    })
}

/// `POST /peer/v1/metric`: a custom metric another voter received (`RaftHandle::share_metric`),
/// kept in this voter's memory like a push it received itself (COR-127). Only a voter hands
/// metrics on; a repeated or older push changes nothing.
async fn metric(
    State(ctx): State<ApiContext>,
    me: Option<axum::Extension<PeerMachine>>,
    body: Bytes,
) -> ApiResult {
    let from = caller(me)?;
    let (cluster, _) = voter(&ctx)?;
    let raft = cluster
        .raft
        .as_ref()
        .ok_or_else(|| Error::unavailable("this machine is not a voter"))?;
    if !raft.membership().voters.contains(&from) {
        return Err(Error::forbidden("only a voter hands custom metrics on").into());
    }
    let metric: crate::scaling::CustomMetric = parse_body(&body)?;
    if !metric.value.is_finite() || metric.name.is_empty() || metric.name.len() > 128 {
        return Err(Error::invalid("metric needs a name and a finite value").into());
    }
    if let Ok(mut m) = ctx.metrics.lock() {
        m.record_custom(metric);
    }
    ok(&serde_json::json!({}))
}

fn instance_of(app: &str, pod: &str, n: &str) -> crate::Result<InstanceId> {
    let ordinal = parse_ordinal(pod, n)?;
    Ok(InstanceId::new(app, pod, ordinal))
}

/// `{n}` is the ordinal (`0`) or the instance name (`worker-0`).
pub fn parse_ordinal(pod: &str, n: &str) -> crate::Result<u32> {
    if let Ok(v) = n.parse::<u32>() {
        return Ok(v);
    }
    n.strip_prefix(pod)
        .and_then(|r| r.strip_prefix('-'))
        .and_then(|r| r.parse::<u32>().ok())
        .ok_or_else(|| Error::invalid(format!("bad instance {n:?}")))
}

/// The log selection of a peer log request: `follow`, `tail=<n>` and
/// `stream=stdout|stderr|all` (default all).
pub fn log_query(q: &std::collections::HashMap<String, String>) -> crate::Result<LogQuery> {
    let tail = match q.get("tail").filter(|t| !t.is_empty()) {
        Some(t) => Some(
            t.parse::<usize>()
                .map_err(|_| Error::invalid("tail must be a whole number of lines"))?,
        ),
        None => None,
    };
    let (stdout, stderr) = match q.get("stream").map(String::as_str) {
        None | Some("") | Some("all") => (true, true),
        Some("stdout") => (true, false),
        Some("stderr") => (false, true),
        Some(_) => return Err(Error::invalid("stream must be stdout, stderr or all")),
    };
    Ok(LogQuery {
        follow: http::flag(q, "follow"),
        tail,
        stdout,
        stderr,
    })
}

/// The query string of a peer log request for `query` (`?` included).
pub fn log_query_string(query: &LogQuery) -> String {
    let mut s = format!("?follow={}", u8::from(query.follow));
    if let Some(n) = query.tail {
        s.push_str(&format!("&tail={n}"));
    }
    match (query.stdout, query.stderr) {
        (true, false) => s.push_str("&stream=stdout"),
        (false, true) => s.push_str("&stream=stderr"),
        _ => {}
    }
    s
}

/// A peer log answer: one JSON [`LogLine`] per line (NDJSON). A read error ends the body
/// (logs are best effort).
fn log_response(lines: LogLines) -> ApiResult {
    use futures_util::StreamExt;
    let body = lines
        .take_while(|line| {
            if let Err(e) = line {
                tracing::debug!("log stream ended: {e}");
            }
            std::future::ready(line.is_ok())
        })
        .filter_map(|line| {
            std::future::ready(line.ok().and_then(|l| serde_json::to_vec(&l).ok()).map(
                |mut bytes| {
                    bytes.push(b'\n');
                    Ok::<_, std::io::Error>(Bytes::from(bytes))
                },
            ))
        });
    let mut r = Response::new(Body::from_stream(body));
    r.headers_mut().insert(
        header::CONTENT_TYPE,
        HeaderValue::from_static("application/x-ndjson"),
    );
    Ok(r)
}

/// The lines of a peer log answer ([`log_response`]). A broken transfer ends the lines with
/// its error; a line that does not parse is skipped.
pub fn log_lines_of(
    body: impl futures_util::Stream<Item = crate::Result<Bytes>> + Send + 'static,
) -> LogLines {
    use futures_util::StreamExt;
    struct S<B> {
        body: std::pin::Pin<Box<B>>,
        buf: Vec<u8>,
        ready: std::collections::VecDeque<crate::Result<LogLine>>,
        done: bool,
    }
    let s = S {
        body: Box::pin(body),
        buf: Vec::new(),
        ready: std::collections::VecDeque::new(),
        done: false,
    };
    let parse = |line: &[u8]| serde_json::from_slice::<LogLine>(line).ok();
    Box::pin(futures_util::stream::unfold(s, move |mut s| async move {
        loop {
            if let Some(item) = s.ready.pop_front() {
                return Some((item, s));
            }
            if s.done {
                return None;
            }
            match s.body.next().await {
                Some(Ok(chunk)) => {
                    s.buf.extend_from_slice(&chunk);
                    while let Some(p) = s.buf.iter().position(|b| *b == b'\n') {
                        let line: Vec<u8> = s.buf.drain(..=p).collect();
                        s.ready.extend(parse(&line[..p]).map(Ok));
                    }
                }
                Some(Err(e)) => {
                    s.done = true;
                    s.ready.push_back(Err(e));
                }
                None => {
                    s.done = true;
                    let rest = std::mem::take(&mut s.buf);
                    s.ready.extend(parse(&rest).map(Ok));
                }
            }
        }
    }))
}

async fn logs(
    State(ctx): State<ApiContext>,
    me: Option<axum::Extension<PeerMachine>>,
    Path((app, pod, n)): Path<(String, String, String)>,
    RawQuery(q): RawQuery,
) -> ApiResult {
    caller(me)?;
    let instance = instance_of(&app, &pod, &n)?;
    let q = query_map(q.as_deref());
    let query = log_query(&q)?;
    // `allocated_at`: the pod (one allocation of the slot) whose container is read.
    let allocated_at = match q.get("allocated_at") {
        Some(at) => Some(
            at.parse::<LogIndex>()
                .map_err(|_| Error::invalid(format!("bad allocated_at {at:?}")))?,
        ),
        None => None,
    };
    local_logs(&ctx, &instance, allocated_at, &query).await
}

/// Logs of an instance this machine hosts (of its allocation placed at `allocated_at` when
/// given), streamed as NDJSON [`LogLine`]s.
pub async fn local_logs(
    ctx: &ApiContext,
    instance: &InstanceId,
    allocated_at: Option<LogIndex>,
    query: &LogQuery,
) -> ApiResult {
    let m = ctx
        .machine
        .as_ref()
        .ok_or_else(|| Error::unavailable("this daemon runs no workloads"))?;
    log_response(crate::machine::logs(m, instance, allocated_at, query).await?)
}

/// `GET /peer/v1/volumes/usage?app=&name=&scope=`: what this machine holds of a `local`
/// persistent volume and its free disk (EDGE-024 resize admission). Old daemons answer 404.
async fn termination(
    State(ctx): State<ApiContext>,
    me: Option<axum::Extension<PeerMachine>>,
) -> ApiResult {
    caller(me)?;
    ok(&local_termination(&ctx)?)
}

/// Longest remaining stop grace as observed by the machine delivering the signal.
/// Do not count time waiting for route withdrawal or volume detachment.
pub(crate) fn local_termination(ctx: &ApiContext) -> crate::Result<Millis> {
    let c = ctx
        .local
        .conn
        .lock()
        .map_err(|_| Error::internal("local store unavailable"))?;
    Ok(c.query_row(
        "SELECT COALESCE(MAX(MAX(0,duration_ms-MAX(0,?1-at))),0)
         FROM stop_began JOIN stop_grace USING(container)",
        [now_ms()],
        |r| r.get(0),
    )?)
}

async fn volume_usage(
    State(ctx): State<ApiContext>,
    me: Option<axum::Extension<PeerMachine>>,
    RawQuery(q): RawQuery,
) -> ApiResult {
    caller(me)?;
    let q = query_map(q.as_deref());
    let app = q.get("app").cloned().unwrap_or_default();
    let name = q
        .get("name")
        .cloned()
        .ok_or_else(|| Error::invalid("name is required"))?;
    let scope: VolumeScope = serde_json::from_value(serde_json::Value::String(
        q.get("scope").cloned().unwrap_or_default(),
    ))
    .map_err(|e| Error::invalid(format!("scope: {e}")))?;
    ok(&local_volume_usage(&ctx, app, name, scope).await?)
}

/// [`volume_usage`] on this machine, off the async workers (it walks the volume).
pub async fn local_volume_usage(
    ctx: &ApiContext,
    app: String,
    name: String,
    scope: VolumeScope,
) -> crate::Result<crate::machine::volumes::VolumeUsage> {
    if ctx.machine.is_none() {
        return Err(Error::unavailable("this daemon runs no workloads"));
    }
    let cfg = ctx.cfg.clone();
    tokio::task::spawn_blocking(move || {
        crate::machine::volumes::local_usage(&cfg, &app, &name, scope)
    })
    .await
    .map_err(|e| Error::internal(format!("volume usage: {e}")))?
}

/// EDGE-024: asks machine `m` what it holds of a `local` persistent volume and how much disk
/// is free there ([`volume_usage`]; this machine is measured in place). `None` when it cannot
/// tell within 15 seconds: a daemon that runs no workloads, or an unreachable or stopped
/// machine.
pub(crate) async fn volume_usage_on(
    ctx: &ApiContext,
    cluster: &crate::NodeCluster,
    m: &MachineRecord,
    app: &str,
    name: &str,
    scope: VolumeScope,
) -> Option<crate::machine::volumes::VolumeUsage> {
    if m.id == cluster.identity.machine && ctx.machine.is_some() {
        return local_volume_usage(ctx, app.into(), name.into(), scope)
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
        .method(axum::http::Method::GET)
        .uri(path)
        .header(header::HOST, addr.to_string())
        .body(http_body_util::Full::new(Bytes::new()))
        .ok()?;
    let tls = http::member_tls(cluster, m.id).ok()?;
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

/// `GET /peer/v1/jobs/{app}/{job}.{run}/{attempt}/logs`: a job attempt's log on this machine,
/// from its container while it exists, else the end kept when it was removed.
async fn job_logs(
    State(ctx): State<ApiContext>,
    me: Option<axum::Extension<PeerMachine>>,
    Path((app, pod, n)): Path<(String, String, String)>,
    RawQuery(q): RawQuery,
) -> ApiResult {
    caller(me)?;
    let attempt = n
        .parse::<u32>()
        .map_err(|_| Error::invalid(format!("bad attempt {n:?}")))?;
    let query = log_query(&query_map(q.as_deref()))?;
    local_job_logs(&ctx, &InstanceId::new(&app, &pod, attempt), &query).await
}

/// A job attempt's log on this machine (see [`crate::machine::joblogs::stream`]), as NDJSON
/// [`LogLine`]s.
pub async fn local_job_logs(
    ctx: &ApiContext,
    instance: &InstanceId,
    query: &LogQuery,
) -> ApiResult {
    let m = ctx
        .machine
        .as_ref()
        .ok_or_else(|| Error::unavailable("this daemon runs no workloads"))?;
    log_response(crate::machine::joblogs::stream(m, instance, query).await?)
}

#[derive(serde::Deserialize)]
pub struct ExecBody {
    pub command: Vec<String>,
}

async fn exec(
    State(ctx): State<ApiContext>,
    me: Option<axum::Extension<PeerMachine>>,
    Path((app, pod, n)): Path<(String, String, String)>,
    body: Bytes,
) -> ApiResult {
    caller(me)?;
    let instance = instance_of(&app, &pod, &n)?;
    let req: ExecBody = parse_body(&body)?;
    local_exec(&ctx, &instance, &req.command).await
}

pub async fn local_exec(ctx: &ApiContext, instance: &InstanceId, cmd: &[String]) -> ApiResult {
    if cmd.is_empty() || cmd.len() > 256 {
        return Err(Error::invalid("command must have 1 to 256 arguments").into());
    }
    let m = ctx
        .machine
        .as_ref()
        .ok_or_else(|| Error::unavailable("this daemon runs no workloads"))?;
    let out = crate::machine::exec(m, instance, cmd).await?;
    ok(&serde_json::json!({
        "exit_code": out.exit_code,
        "stdout": String::from_utf8_lossy(&out.stdout),
        "stderr": String::from_utf8_lossy(&out.stderr),
    }))
}
