//! Owner: D. Plan: Architecture ("Machine reconciler", "Observed state", "Every other
//! machine is a plain member"), Protocol rules ("Machine reconciler order", "Start failure",
//! "Boot fencing", "Status reports", "Secrets"), Tests T4.
//!
//! Everything that runs on every machine: view sync ([`view`]), the machine reconciler
//! ([`reconciler`], an I/O-free planner plus an executor over [`crate::ContainerRuntime`]),
//! health checks ([`health`]), status reports ([`status`]), volumes ([`volumes`]), and the
//! logs / exec / metrics paths the API calls on the machine that hosts an instance.

pub(crate) mod authorization;
mod aws_role; // 1.2.6
pub(crate) mod certificates; // 1.2.1
mod events; // 1.2.5
pub mod facts; // 1.1.0: P6
pub mod health;
pub mod images; // 1.2.2 image collection
pub mod joblogs;
pub mod leave; // 1.1.0: DECISIONS 36
pub mod netmeter; // 1.2.3 network bytes per pod
mod reach; // 1.2.2 unreachable upstreams
pub mod reconciler;
mod route_activity; // 1.2.2 sleep and wake
pub mod scrape; // 1.1.0: P9
pub(crate) mod secrets;
pub(crate) mod start_occurrences;
pub mod status;
mod trials; // 1.2.6 the trials of new versions
pub mod usage; // 1.1.0: P10
pub mod view;
pub(crate) mod volume_observer;
pub mod volumes;
pub mod wake; // 1.2.2 sleep and wake

use crate::types::*;
use crate::{ContainerRuntime, Error, HostNet, Proxy, Result};
use std::net::SocketAddr;
use std::sync::Arc;
use std::time::Duration;

/// `local.db` `identity` key holding the voters' peer endpoints, a JSON array of
/// `"ip:port"` strings, written at init and join and refreshed by the cluster module.
pub const VOTERS_KEY: &str = "voters";

/// Everything the machine side needs; built by `Node::start` after enrolment.
#[derive(Clone)]
pub struct MachineContext {
    pub cfg: Arc<crate::NodeConfig>,
    pub me: MachineId,
    pub runtime: Arc<dyn ContainerRuntime>,
    pub net: Arc<dyn HostNet>,
    pub proxy: Arc<dyn Proxy>,
    pub local: crate::local::LocalHandle,
    pub view: view::ViewCache,
    pub status: status::StatusSender,
    /// (1.2.2) The wake listener's state: the routes of the last successful proxy load.
    pub wake: wake::Wake,
    /// (1.2.6) The automatic domains this machine's ingress answers for.
    pub automatic: certificates::Answering,
    pub secret_cache_key: crate::auth::DataKey,
    pub(crate) authorization: Arc<authorization::Authorizer>,
    /// DNS table updates go to `net::dns`.
    pub dns: crate::net::dns::DnsHandle,
    /// Which machines the gossip knows alive ([`voters`]).
    pub swim: crate::swim::SwimHandle,
    /// (D) Client TLS with this machine's certificate, for peer calls to voters.
    pub peer_tls: Arc<rustls::ClientConfig>,
    /// (D) Set to `true` when a voter answered `gone` and every `nca` container was removed
    /// (rule "Boot fencing"); `Node` watches it and shuts the daemon down.
    pub gone: Arc<tokio::sync::watch::Sender<bool>>,
    /// Amazon ECR tokens: instance-role logins this machine signs, and (on a voter) logins
    /// signed with keys from secrets for the machines it serves.
    pub ecr: Arc<crate::ecr::EcrTokens>,
    /// Bumped after this machine started a container: the health checks of a pod begin at once
    /// (`health::run`), and a log follow waiting for a job attempt looks again
    /// (`joblogs::stream`).
    pub started: Arc<tokio::sync::watch::Sender<u64>>,
    /// (1.2.5) Sent when a container ended or a network went (`events`): the reconciler and the
    /// health checks look at once.
    pub ended: Arc<tokio::sync::watch::Sender<()>>,
    /// (1.2.2) Keeps a start and the removal of its image apart (`images`).
    pub images: images::ImageLocks,
}

/// The voters to call: the known ones without those the gossip holds suspect, dead or left, so
/// that no call waits for a controller that is gone. All of them when none is left: this
/// machine may be the one that is cut off.
pub fn voters(ctx: &MachineContext) -> Vec<SocketAddr> {
    let known = known_voters(ctx);
    let members = ctx.swim.members();
    // An address can have two members: a removed machine and the one that joined after it.
    let gone = |addr: &SocketAddr| {
        let mut at = members.iter().filter(|m| m.addr == *addr).peekable();
        at.peek().is_some() && at.all(|m| m.liveness != crate::swim::Liveness::Alive)
    };
    let alive: Vec<_> = known.iter().copied().filter(|a| !gone(a)).collect();
    if alive.is_empty() { known } else { alive }
}

/// The voters' peer endpoints from `local.db`, or from the view while it could not be stored
/// there (a full disk).
fn known_voters(ctx: &MachineContext) -> Vec<SocketAddr> {
    if ctx.view.unstored()
        && let Some(listed) = ctx
            .view
            .current()
            .map(|v| view::listed_voters(&v))
            .filter(|v| !v.is_empty())
    {
        return listed;
    }
    match ctx.local.get(VOTERS_KEY) {
        Ok(Some(bytes)) => serde_json::from_slice::<Vec<SocketAddr>>(&bytes).unwrap_or_default(),
        _ => Vec::new(),
    }
}

/// A peer API client for one voter.
pub fn peer_client(ctx: &MachineContext, addr: SocketAddr) -> crate::api::client::Client {
    crate::api::client::Client {
        endpoint: crate::api::client::Endpoint::Tls {
            addr,
            server_name: addr.ip().to_string(),
        },
        token: None,
        tls: Some(ctx.peer_tls.clone()),
        bind: crate::api::client::listen_bind(ctx.cfg.listen),
    }
}

/// How often and for how long a machine that just joined asks again after a refusal: each
/// controller refuses it until it has fetched the roster that lists it, which it does when it
/// applies the join.
const JOIN_RETRY: Duration = Duration::from_millis(100);
const JOIN_RETRY_FOR: Duration = Duration::from_secs(10);

/// The first seconds of a machine that just joined: a daemon that starts without a view.
struct Joining(Option<tokio::time::Instant>);

impl Joining {
    fn new(ctx: &MachineContext) -> Joining {
        let joined = ctx.view.current().is_none();
        Joining(joined.then(|| tokio::time::Instant::now() + JOIN_RETRY_FOR))
    }

    /// Whether `e` is the refusal that ends by itself, within that time.
    fn refused(&self, e: &Error) -> bool {
        e.code == crate::ErrorCode::Forbidden
            && self.0.is_some_and(|end| tokio::time::Instant::now() < end)
    }
}

/// Starts view sync, the reconciler loop, health checks and status sending. `joined_epoch`: see
/// [`authorization::refresh`].
pub async fn start(
    ctx: MachineContext,
    joined_epoch: tokio::sync::watch::Receiver<u64>,
    shutdown: tokio::sync::watch::Receiver<bool>,
) -> Result<Vec<tokio::task::JoinHandle<()>>> {
    if *ctx.gone.borrow() {
        return Err(Error::gone("this machine was removed from the cluster"));
    }
    let mut tasks = Vec::new();
    tasks.push(tokio::spawn(authorization::refresh(
        ctx.clone(),
        joined_epoch,
        shutdown.clone(),
    )));
    tasks.push(tokio::spawn(authorization::enforce_overlay(
        ctx.clone(),
        shutdown.clone(),
    )));
    tasks.push(tokio::spawn(publish_overlay(ctx.clone(), shutdown.clone())));
    tasks.push(tokio::spawn(view::sync(ctx.clone(), shutdown.clone())));
    tasks.push(tokio::spawn(reconciler::run(ctx.clone(), shutdown.clone())));
    tasks.push(tokio::spawn(events::run(ctx.clone(), shutdown.clone())));
    tasks.push(tokio::spawn(status::send_loop(
        ctx.clone(),
        shutdown.clone(),
    )));
    tasks.push(tokio::spawn(health::run(ctx.clone(), shutdown.clone())));
    // (1.1.0, P10) Usage metering of this machine (`usage.db`).
    tasks.push(tokio::spawn(usage::run(ctx.clone(), shutdown.clone())));
    // (1.2.2) Removal of the images this machine pulled and no longer uses.
    tasks.push(tokio::spawn(images::run(ctx.clone(), shutdown.clone())));
    // Deletion of the stored job run logs past the age limit.
    tasks.push(tokio::spawn(joblogs::run(ctx.clone(), shutdown.clone())));
    // (1.2.2) On ingress machines: the wake listener and the route activity reports.
    tasks.push(tokio::spawn(wake::serve(ctx.clone(), shutdown.clone())));
    tasks.push(tokio::spawn(trials::run(ctx.clone(), shutdown.clone())));
    tasks.push(tokio::spawn(route_activity::run(
        ctx.clone(),
        shutdown.clone(),
    )));
    // (1.2.2) On ingress machines: the probes of the machines behind the loaded routes.
    tasks.push(tokio::spawn(reach::run(ctx.clone(), shutdown.clone())));
    // (1.2.6) On ingress machines: the ingress itself, and its move from Caddy.
    tasks.push(tokio::spawn(edge(ctx.clone(), shutdown.clone())));
    tasks.push(tokio::spawn(feed(ctx, shutdown)));
    Ok(tasks)
}

async fn edge(ctx: MachineContext, mut shutdown: tokio::sync::watch::Receiver<bool>) {
    tokio::select! {
        _ = shutdown.changed() => {}
        _ = ctx.proxy.run(&ctx) => {}
    }
}

/// Publish once per daemon start. A restarted machine can rotate its local key without
/// rejoining. Repeated proposals for the same public identity are idempotent.
async fn publish_overlay(ctx: MachineContext, mut shutdown: tokio::sync::watch::Receiver<bool>) {
    let joining = Joining::new(&ctx);
    loop {
        let mut wait = ctx.cfg.machine_reconcile_interval;
        tokio::select! {
            _ = shutdown.changed() => return,
            result = ctx.net.overlay_identity() => match result {
                Ok(None) => return,
                Ok(Some(identity)) => {
                    let body = serde_json::json!(identity);
                    for addr in voters(&ctx) {
                        let client = peer_client(&ctx, addr);
                        let request = client.request::<()>("POST", crate::api::peer::OVERLAY_PATH, Some(&body), &[]);
                        let timeout = ctx.cfg.propose_timeout + Duration::from_secs(5);
                        let result = tokio::select! {
                            _ = shutdown.changed() => return,
                            result = tokio::time::timeout(timeout, request) => result,
                        };
                        match result {
                            Ok(Ok(())) => return,
                            Ok(Err(e)) => {
                                tracing::debug!(voter = %addr, error = %e, "overlay publication failed");
                                if joining.refused(&e) {
                                    wait = JOIN_RETRY;
                                }
                            }
                            Err(_) => tracing::debug!(voter = %addr, "overlay publication timed out"),
                        }
                    }
                }
                Err(e) => tracing::warn!(error = %e, "cannot load the overlay identity"),
            }
        }
        tokio::select! {
            _ = shutdown.changed() => return,
            _ = tokio::time::sleep(wait) => {}
        }
    }
}

struct FeedInputs {
    endpoint_stamp: (usize, u64),
    dns: Option<crate::net::dns::DnsTable>,
    askers: crate::net::dns::DnsAskers,
    peers: Vec<PeerRoute>,
    policy: PolicySet,
    routes: Option<Vec<ResolvedRoute>>,
}

async fn prepare_feed(
    view: Arc<View>,
    dns_of: Option<(usize, u64)>,
    ingress: bool,
) -> Result<FeedInputs> {
    // View preparation on many members must leave executor threads available for peer traffic.
    static PREPARING: tokio::sync::Semaphore = tokio::sync::Semaphore::const_new(2);
    let queued = std::time::Instant::now();
    let permit = PREPARING
        .acquire()
        .await
        .map_err(|e| Error::internal(format!("network feed queue: {e}")))?;
    crate::probe::blocking(move || {
        let _permit = permit;
        crate::probe::FEED_QUEUE.since(queued);
        let preparing = std::time::Instant::now();
        let endpoint_stamp = (
            view.endpoints.len(),
            view::endpoints_digest(&view.endpoints),
        );
        let dns = (dns_of != Some(endpoint_stamp)).then(|| crate::net::dns::table_from_view(&view));
        let inputs = FeedInputs {
            endpoint_stamp,
            dns,
            askers: crate::net::dns::askers_from_view(&view),
            peers: crate::net::peers_from_view(&view),
            policy: crate::net::policy_from_view(&view),
            routes: ingress.then(|| crate::net::routes_from_view(&view)),
        };
        crate::probe::FEED_ENDPOINTS.add(endpoint_stamp.0 as u64);
        crate::probe::FEED_PREP.since(preparing);
        inputs
    })
    .await
    .map_err(Error::internal)
}

/// The peers of the view this machine installs: those its authorization lease admits.
fn authorized_peers(ctx: &MachineContext, peers: &[PeerRoute]) -> Result<Vec<PeerRoute>> {
    // DECISIONS 50: a daemon that starts without a lease (its cached one expired while it
    // was down) leaves the installed peers alone until the first renewal answers: filtering
    // every keyed peer out would remove them and lose their WireGuard sessions, and the
    // kernel authorization table bounds their traffic meanwhile. A renewal wakes the feed.
    if !ctx.authorization.held() && peers.iter().any(|peer| peer.overlay.is_some()) {
        return Err(Error::unavailable(
            "the overlay waits for this machine's first authorization lease",
        ));
    }
    let mut desired = Vec::new();
    for peer in peers {
        if ctx.authorization.peer_flags(peer).is_some() {
            desired.push(peer.clone());
        } else if peer.overlay.is_none() {
            // Fake host implementations still receive topology. The Linux driver never
            // installs an unkeyed peer.
            desired.push(peer.clone());
        }
    }
    Ok(desired)
}

async fn apply_authorized_overlay(
    ctx: &MachineContext,
    block: Ipv4Net,
    peers: &[PeerRoute],
    repair: bool,
) -> Result<()> {
    let desired = authorized_peers(ctx, peers)?;
    if repair {
        ctx.net.repair_overlay(block, &desired).await
    } else {
        ctx.net.ensure(block, &desired).await
    }
}

/// Machines the view shows unreachable: every pod it lists on them reads not ready, which is
/// what a committed unreachable machine's pods read (decision 43).
fn unreachable_machines(view: &View) -> std::collections::BTreeSet<MachineId> {
    let mut ready: std::collections::BTreeMap<MachineId, bool> = Default::default();
    for e in &view.endpoints {
        *ready.entry(e.machine).or_default() |= e.ready || e.trial.is_some();
    }
    ready
        .into_iter()
        .filter(|(_, any_ready)| !any_ready)
        .map(|(machine, _)| machine)
        .collect()
}

/// Notices and repairs an authorized peer whose WireGuard session cannot be used (no
/// handshake for longer than its keys live; see `HostNet::check_overlay`).
async fn check_overlay_sessions(ctx: &MachineContext, view: &View, peers: &[PeerRoute]) {
    if !peers.iter().any(|peer| peer.overlay.is_some()) {
        return;
    }
    let Ok(desired) = authorized_peers(ctx, peers) else {
        return;
    };
    let unreachable = unreachable_machines(view);
    if let Err(e) = ctx
        .net
        .check_overlay(view.record.block, &desired, &unreachable)
        .await
    {
        tracing::warn!("overlay session check failed: {e}");
    }
}

/// CoreDNS and Caddy outlive a graceful daemon shutdown (our own ingress knows the deadlines:
/// `ResolvedRoute::until`). Their static hosts file cannot enforce future deadlines. Drain only time-limited routes here
/// and let the next feed restore any that are still live after restart.
async fn withdraw_timed_routes(ctx: &MachineContext) {
    let Some(v) = ctx.view.current() else {
        return;
    };
    if *ctx.gone.borrow() || !crate::proxy::is_ingress(&v.record) || !ctx.proxy.caddy() {
        return;
    }
    let mut routes = crate::net::routes_from_view(&v);
    let mut changed = false;
    for route in &mut routes {
        if view::app_runtime(&v, &route.app).is_some() {
            route.upstreams.clear();
            route.trial = None;
            changed = true;
        }
    }
    if !changed {
        return;
    }
    // The cached keys only: no voter call on the way out.
    let certs = certificates::all_loaded(ctx, &v, &routes, None).await;
    if let Err(e) = ctx.proxy.load(&routes, &certs).await {
        tracing::warn!("unable to withdraw temporary routes on shutdown: {e}");
    }
}

/// Feeds DNS, the overlay and policy, and (on ingress machines) the proxy from each new
/// view; retries a failed host call on the next change or every reconcile interval.
async fn feed(ctx: MachineContext, mut shutdown: tokio::sync::watch::Receiver<bool>) {
    // The views the proxy of an ingress machine loaded, reported in order and each once the
    // proxy is past it (decision 55), while the next view is already fed.
    type Loaded = (tokio::time::Instant, Arc<View>, Option<Vec<ResolvedRoute>>);
    let (proxied, mut settling) = tokio::sync::mpsc::unbounded_channel::<Loaded>();
    let status = ctx.status.clone();
    tokio::spawn(async move {
        while let Some((at, view, routes)) = settling.recv().await {
            tokio::time::sleep_until(at).await;
            match routes {
                Some(routes) => status.routes_loaded(&view, &routes),
                None => status.view_loaded(&view),
            }
        }
    });
    let proxied = |view: &Arc<View>, routes: Option<Vec<ResolvedRoute>>| {
        let _ = proxied.send((ctx.proxy.settled_at(), view.clone(), routes));
    };
    const OVERLAY_REPAIR_INTERVAL: Duration = Duration::from_secs(15);
    let mut maintenance = tokio::time::interval_at(
        tokio::time::Instant::now() + OVERLAY_REPAIR_INTERVAL,
        OVERLAY_REPAIR_INTERVAL,
    );
    maintenance.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
    let mut repair_overlay = false;
    let mut authorization_changed = false;
    let mut authorization_updates = ctx.authorization.changed();
    let mut views = ctx.view.subscribe();
    let mut last_ok: Option<((LogIndex, u64, u64, usize), Vec<PeerRoute>)> = None;
    // The DNS table depends on the endpoints alone: rebuilt only when they change (count and
    // content digest), not for every new view. A machine whose apps reach thousands of
    // endpoints otherwise rebuilds thousands of names on a runtime worker per status change.
    let mut dns_of: Option<(usize, u64)> = None;
    // Who may resolve which names follows this machine's pods and the connections: cheap,
    // built for every view and published when it changed.
    let mut askers_of: Option<crate::net::dns::DnsAskers> = None;
    // (1.2.1) Stored certificates whose key is still missing (tried again every pass).
    let mut keys = certificates::KeyState::default();
    loop {
        let current = views.borrow_and_update().clone();
        let mut next_deadline = None;
        if let Some(v) = current {
            let (v, elapsed, next) = view::service_view(v, now_ms());
            next_deadline = next;
            let ingress = crate::proxy::is_ingress(&v.record);
            if ingress {
                ctx.proxy.see(&v);
            }
            // The voter can advance the endpoint book after the rest of the same view.
            let stamp = (v.cursor, v.sections_hash, v.endpoints_digest, elapsed);
            if let Some((_, peers)) = last_ok.as_ref().filter(|(loaded, _)| *loaded == stamp) {
                if (repair_overlay || authorization_changed)
                    && peers.iter().any(|peer| peer.overlay.is_some())
                    && let Err(e) =
                        apply_authorized_overlay(&ctx, v.record.block, peers, true).await
                {
                    tracing::warn!("overlay repair failed: {e}");
                }
                if ingress {
                    // Start the ingress again after an exit, even if its route config has not changed.
                    let routes = crate::net::routes_from_view(&v);
                    let certs = certificates::all_loaded(&ctx, &v, &routes, Some(&mut keys)).await;
                    match ctx.proxy.load(&routes, &certs).await {
                        Ok(()) => {
                            ctx.automatic.loaded();
                            ctx.wake.loaded(&routes);
                            proxied(&v, Some(routes));
                        }
                        Err(e) => tracing::warn!("proxy load failed: {e}"),
                    }
                }
            } else {
                let block = v.record.block;
                let began = std::time::Instant::now();
                match prepare_feed(v.clone(), dns_of, ingress).await {
                    Ok(inputs) => {
                        let askers = (askers_of.as_ref() != Some(&inputs.askers))
                            .then(|| inputs.askers.clone());
                        if inputs.dns.is_some() {
                            dns_of = Some(inputs.endpoint_stamp);
                        }
                        ctx.dns.update(inputs.dns, askers);
                        askers_of = Some(inputs.askers);
                        let mut ok = true;
                        if let Err(e) = ctx.net.apply_policy(&inputs.policy).await {
                            tracing::warn!("policy update failed: {e}");
                            ok = false;
                        }
                        if ok {
                            if let Err(e) =
                                apply_authorized_overlay(&ctx, block, &inputs.peers, false).await
                            {
                                tracing::warn!("overlay update failed: {e}");
                                ok = false;
                            }
                        }
                        let network = began.elapsed();
                        if let Some(routes) = inputs.routes {
                            let certs =
                                certificates::all_loaded(&ctx, &v, &routes, Some(&mut keys)).await;
                            ctx.wake.loading(&routes);
                            match ctx.proxy.load(&routes, &certs).await {
                                Ok(()) => {
                                    ctx.automatic.loaded();
                                    ctx.wake.loaded(&routes);
                                    proxied(&v, ok.then_some(routes));
                                }
                                Err(e) => {
                                    tracing::warn!("proxy load failed: {e}");
                                    ok = false;
                                }
                            }
                        } else {
                            // No proxy here: the resolver is past this view (decision 55).
                            ctx.status.view_loaded(&v);
                        }
                        tracing::debug!(
                            cursor = v.cursor,
                            endpoints_at = v.endpoints_at,
                            ?network,
                            took = ?began.elapsed(),
                            "view fed to the network"
                        );
                        if ok {
                            last_ok = Some((stamp, inputs.peers));
                        }
                    }
                    Err(e) => tracing::warn!("network feed preparation failed: {e}"),
                }
            }
            if repair_overlay && let Some((_, peers)) = &last_ok {
                check_overlay_sessions(&ctx, &v, peers).await;
            }
        }
        repair_overlay = false;
        authorization_changed = false;
        let interval = ctx.cfg.machine_reconcile_interval;
        let wait = next_deadline.map_or(interval, |end| {
            interval.min(Duration::from_millis(
                end.saturating_sub(now_ms()).max(0) as u64
            ))
        });
        tokio::select! {
            r = views.changed() => if r.is_err() { return },
            _ = tokio::time::sleep(wait) => {}
            _ = maintenance.tick() => repair_overlay = true,
            _ = authorization_updates.changed() => authorization_changed = true,
            _ = shutdown.changed() => break,
        }
        if *shutdown.borrow() {
            break;
        }
    }
    withdraw_timed_routes(&ctx).await;
}

/// The container of `instance` for the API: during a rolling update two allocations of one
/// instance may be listed here; prefer a container whose labels name a listed active
/// allocation (exact key, A16), then a running one, then the newest generation.
async fn container_of(ctx: &MachineContext, instance: &InstanceId) -> Result<ContainerStatus> {
    let listed: std::collections::BTreeSet<reconciler::AllocKey> = ctx
        .view
        .current()
        .map(|v| {
            v.allocations
                .iter()
                .filter(|a| {
                    &a.record.instance == instance && a.record.state == AllocationState::Active
                })
                .map(reconciler::AllocKey::of)
                .collect()
        })
        .unwrap_or_default();
    let mut matching: Vec<ContainerStatus> = ctx
        .runtime
        .list()
        .await?
        .into_iter()
        .filter(|c| c.alloc().as_ref() == Some(instance))
        .collect();
    matching.sort_by_key(|c| {
        (
            reconciler::AllocKey::of_container(c).is_some_and(|k| listed.contains(&k)),
            c.state == ContainerState::Running,
            c.generation(),
        )
    });
    matching
        .pop()
        .ok_or_else(|| Error::not_found(format!("no container for {instance} on this machine")))
}

/// The container of the allocation of `instance` placed at log index `allocated_at` (its
/// `nca.allocated_at` label), whatever the view lists now: a replaced pod's container is
/// still found while the machine keeps it.
async fn placed_container(
    ctx: &MachineContext,
    instance: &InstanceId,
    allocated_at: LogIndex,
) -> Result<ContainerStatus> {
    let at = allocated_at.to_string();
    let mut matching: Vec<ContainerStatus> = ctx
        .runtime
        .list()
        .await?
        .into_iter()
        .filter(|c| {
            c.alloc().as_ref() == Some(instance) && c.labels.get(labels::ALLOCATED_AT) == Some(&at)
        })
        .collect();
    matching.sort_by_key(|c| (c.state == ContainerState::Running, c.generation()));
    matching.pop().ok_or_else(|| {
        Error::not_found(format!(
            "the container of {instance} placed at {allocated_at} is not on this machine"
        ))
    })
}

/// `GET .../instances/{n}/logs` on the hosting machine: the container's lines with their
/// stream and time, as `query` selects them. With `allocated_at`, the container of exactly
/// that allocation (a pod id names one, and during a rolling update two allocations of one
/// slot can share a machine); without, the slot's current container.
pub async fn logs(
    ctx: &MachineContext,
    instance: &InstanceId,
    allocated_at: Option<LogIndex>,
    query: &LogQuery,
) -> Result<LogLines> {
    let c = match allocated_at {
        Some(at) => placed_container(ctx, instance, at).await?,
        None => container_of(ctx, instance).await?,
    };
    ctx.runtime.logs(&c.id, query).await
}

/// `POST .../instances/{n}/exec` on the hosting machine (should-ship).
pub async fn exec(
    ctx: &MachineContext,
    instance: &InstanceId,
    cmd: &[String],
) -> Result<ExecOutput> {
    if cmd.is_empty() {
        return Err(Error::invalid("exec needs a command"));
    }
    let c = container_of(ctx, instance).await?;
    if c.state != ContainerState::Running {
        return Err(Error::conflict(format!("{instance} is not running")));
    }
    tokio::time::timeout(Duration::from_secs(300), ctx.runtime.exec(&c.id, cmd))
        .await
        .map_err(|_| Error::unavailable("exec timed out"))?
}

/// Usage of this machine's instances (autoscaling input).
pub async fn metrics(ctx: &MachineContext) -> Result<Vec<(InstanceId, Usage)>> {
    let mut out = Vec::new();
    for c in ctx.runtime.list().await? {
        if c.state != ContainerState::Running {
            continue;
        }
        let Some(instance) = c.alloc() else { continue };
        match tokio::time::timeout(Duration::from_secs(10), ctx.runtime.stats(&c.id)).await {
            Ok(Ok(u)) => out.push((instance, u)),
            Ok(Err(e)) => tracing::debug!(container = %c.name, "stats failed: {e}"),
            Err(_) => tracing::debug!(container = %c.name, "stats timed out"),
        }
    }
    Ok(out)
}
