//! Nabedra Container Apps: one daemon and CLI (`nca`) on every machine.
//!
//! Owner of this file: M0 (shared; changes go through the integrator). Plan: Contracts,
//! "daemon/src/lib.rs", and Architecture. Ownership of every module is in
//! `docs/ownership.md`.
//!
//! Wiring, from the bottom up:
//! - [`state`] holds `state.db`; [`state::apply`] is the only writer.
//! - [`raft`] replicates [`types::Entry`] values and calls `state::apply`; everyone proposes
//!   through [`raft::RaftHandle`].
//! - [`swim`] gives liveness hints; [`leader`] runs the leader-only loops ([`scheduler`],
//!   [`reconciler`], [`jobs`], [`scaling`], [`webhooks`], [`events`] trimming).
//! - [`machine`] runs this machine's view through [`ContainerRuntime`], [`HostNet`] and
//!   [`Proxy`].
//! - [`api`] serves the admin and peer APIs; [`cli`] is its client.

// Scaffold: most items are declared before they are used. Remove once modules are filled.
#![allow(dead_code, unused)]

pub mod api;
pub mod auth;
pub mod cli;
pub mod cluster;
pub mod docker;
pub mod error;
pub mod events;
pub mod install;
pub mod jobs;
pub mod leader;
pub mod machine;
pub mod net;
pub mod proxy;
pub mod raft;
pub mod reconciler;
pub mod scaling;
pub mod scheduler;
pub mod state;
pub mod swim;
pub mod types;
pub mod webhooks;

pub use error::{Error, ErrorCode, Result};

use async_trait::async_trait;
use std::net::SocketAddr;
use std::path::PathBuf;
use std::sync::Arc;
use std::time::Duration;
use types::*;

/// The daemon's version, reported in `MachineInfo.daemon_version` and `nca version`.
pub const VERSION: &str = env!("CARGO_PKG_VERSION");

// ───────────────────────────── the three host traits ─────────────────────────────

/// Docker Engine in the product (`docker.rs`), a behavioural fake in tests.
#[async_trait]
pub trait ContainerRuntime: Send + Sync + 'static {
    async fn pull(&self, image: &ImageRef, auth: Option<&RegistryAuth>) -> Result<ImageDigest>;
    async fn create(&self, spec: &ContainerSpec) -> Result<ContainerId>;
    async fn start(&self, id: &ContainerId) -> Result<()>;
    async fn stop(&self, id: &ContainerId, grace: Duration) -> Result<()>;
    async fn remove(&self, id: &ContainerId) -> Result<()>;
    /// Only containers labelled `nca.*`.
    async fn list(&self) -> Result<Vec<ContainerStatus>>;
    async fn exec(&self, id: &ContainerId, cmd: &[String]) -> Result<ExecOutput>;
    async fn logs(&self, id: &ContainerId, follow: bool) -> Result<LogStream>;
    async fn stats(&self, id: &ContainerId) -> Result<Usage>;
}

/// Bridge, VXLAN overlay and nftables policy (`net/` in the product).
#[async_trait]
pub trait HostNet: Send + Sync + 'static {
    /// Idempotent: creates the `nca` bridge for `block` and the VXLAN device, and makes the
    /// overlay entries exactly `peers` (adds missing, removes the rest).
    async fn ensure(&self, block: Ipv4Net, peers: &[PeerRoute]) -> Result<()>;
    /// Replaces the whole ruleset atomically.
    async fn apply_policy(&self, rules: &PolicySet) -> Result<()>;
}

/// Caddy in the product (`proxy/`). Loads the full route set each time.
#[async_trait]
pub trait Proxy: Send + Sync + 'static {
    async fn load(&self, routes: &[ResolvedRoute]) -> Result<()>;
}

// ───────────────────────────── configuration ─────────────────────────────

/// Every path, address and timer of a daemon. Production defaults from
/// [`NodeConfig::default`]; tests shrink the timers. Persisted as `/etc/nca/config.json`.
#[derive(Clone, Debug, serde::Serialize, serde::Deserialize)]
#[serde(default)]
pub struct NodeConfig {
    // paths
    /// `/var/lib/nca`: `raft.db`, `state.db`, `local.db`, `tls/`, `volumes/`, `caddy/`.
    pub data_dir: PathBuf,
    /// `/etc/nca/config.json`.
    pub config_path: PathBuf,
    /// `/run/nca/nca.sock`, root, `0600`.
    pub socket_path: PathBuf,
    /// `/var/run/docker.sock`.
    pub docker_socket: PathBuf,

    // addresses
    /// TLS admin API and peer RPC (TCP) and SWIM (UDP) bind address. `0.0.0.0:7400`.
    pub listen: SocketAddr,
    /// What other machines dial. Set by `nca init --advertise` / derived at `nca join`.
    pub advertise: Option<SocketAddr>,
    /// Caddy admin API, `127.0.0.1:2019`.
    pub caddy_admin: SocketAddr,
    /// DNS port on the bridge gateway (53).
    pub dns_port: u16,
    pub vxlan_vni: u32,
    pub vxlan_port: u16,
    /// Docker network and bridge names (`nca`, `nca0`).
    pub bridge_network: String,
    pub bridge_device: String,
    pub vxlan_device: String,

    // identity at join
    pub cell: Option<String>,
    pub ingress: bool,
    pub labels: Labels,

    // SWIM
    pub swim_period: Duration,
    pub swim_probe_timeout: Duration,
    /// Indirect probes per failed direct probe.
    pub swim_indirect_probes: usize,
    /// Suspicion lasts `swim_suspicion_periods` periods before `dead`.
    pub swim_suspicion_periods: u32,
    /// Membership updates piggybacked per message.
    pub swim_piggyback: usize,

    // Raft
    pub raft_heartbeat: Duration,
    pub election_timeout_min: Duration,
    pub election_timeout_max: Duration,
    pub snapshot_logs_since_last: u64,
    /// A learner is "caught up" when its matched index is within this many entries of the
    /// leader's last index, and it has replied within `raft_catch_up_window`.
    pub raft_catch_up_lag: u64,
    pub raft_catch_up_window: Duration,
    /// Upper bound on one proposal round trip before `unknown_outcome`.
    pub propose_timeout: Duration,

    // control plane timers
    /// Rule "Unreachable": 60 s without contact, within one term.
    pub reschedule_delay: Duration,
    /// Full status resync, jittered by +-10 %.
    pub resync_interval: Duration,
    /// Long-poll hold time of `GET /peer/v1/view`.
    pub view_poll_timeout: Duration,
    /// Status report resend while unacknowledged.
    pub status_retry: Duration,
    pub scheduler_interval: Duration,
    pub reconcile_interval: Duration,
    pub machine_reconcile_interval: Duration,
    pub cron_interval: Duration,
    pub autoscale_interval: Duration,
    pub capacity_interval: Duration,
    /// Start retry backoff (rule "Start failure").
    pub start_backoff_min: Duration,
    pub start_backoff_max: Duration,
    pub webhook_backoff_min: Duration,
    pub webhook_backoff_max: Duration,
    pub webhook_timeout: Duration,
    /// Rule "Idempotency keys": 24 h.
    pub idempotency_ttl: Duration,
    /// Events older than this are trimmed (never past the lowest webhook cursor).
    pub event_retention: Duration,
    /// How often the leader proposes `TrimEvents` / `ExpireIdempotency`.
    pub housekeeping_interval: Duration,
    /// Default `Lifecycle.grace_period` when a pod has none.
    pub stop_grace: Duration,

    // admin API
    pub page_limit_default: u32,
    pub page_limit_max: u32,
}

impl Default for NodeConfig {
    fn default() -> Self {
        NodeConfig {
            data_dir: "/var/lib/nca".into(),
            config_path: "/etc/nca/config.json".into(),
            socket_path: "/run/nca/nca.sock".into(),
            docker_socket: "/var/run/docker.sock".into(),
            listen: "0.0.0.0:7400".parse().unwrap(),
            advertise: None,
            caddy_admin: "127.0.0.1:2019".parse().unwrap(),
            dns_port: 53,
            vxlan_vni: 88,
            vxlan_port: 4789,
            bridge_network: "nca".into(),
            bridge_device: "nca0".into(),
            vxlan_device: "nca-vx".into(),
            cell: None,
            ingress: false,
            labels: Labels::new(),
            swim_period: Duration::from_secs(1),
            swim_probe_timeout: Duration::from_millis(500),
            swim_indirect_probes: 3,
            swim_suspicion_periods: 5,
            swim_piggyback: 8,
            raft_heartbeat: Duration::from_millis(250),
            election_timeout_min: Duration::from_millis(1_000),
            election_timeout_max: Duration::from_millis(2_000),
            snapshot_logs_since_last: 10_000,
            raft_catch_up_lag: 100,
            raft_catch_up_window: Duration::from_secs(5),
            propose_timeout: Duration::from_secs(10),
            reschedule_delay: Duration::from_secs(60),
            resync_interval: Duration::from_secs(60),
            view_poll_timeout: Duration::from_secs(30),
            status_retry: Duration::from_secs(1),
            scheduler_interval: Duration::from_secs(1),
            reconcile_interval: Duration::from_secs(1),
            machine_reconcile_interval: Duration::from_secs(5),
            cron_interval: Duration::from_secs(1),
            autoscale_interval: Duration::from_secs(15),
            capacity_interval: Duration::from_secs(10),
            start_backoff_min: Duration::from_secs(1),
            start_backoff_max: Duration::from_secs(300),
            webhook_backoff_min: Duration::from_secs(1),
            webhook_backoff_max: Duration::from_secs(300),
            webhook_timeout: Duration::from_secs(10),
            idempotency_ttl: Duration::from_secs(24 * 3600),
            event_retention: Duration::from_secs(7 * 24 * 3600),
            housekeeping_interval: Duration::from_secs(60),
            stop_grace: Duration::from_secs(60),
            page_limit_default: 100,
            page_limit_max: 1_000,
        }
    }
}

impl NodeConfig {
    pub fn raft_db(&self) -> PathBuf {
        self.data_dir.join("raft.db")
    }
    pub fn state_db(&self) -> PathBuf {
        self.data_dir.join("state.db")
    }
    pub fn local_db(&self) -> PathBuf {
        self.data_dir.join("local.db")
    }
    pub fn tls_dir(&self) -> PathBuf {
        self.data_dir.join("tls")
    }
    pub fn volumes_dir(&self) -> PathBuf {
        self.data_dir.join("volumes")
    }
    pub fn caddy_dir(&self) -> PathBuf {
        self.data_dir.join("caddy")
    }
}

// ───────────────────────────── the node ─────────────────────────────

/// A running daemon. Holds the handles every subsystem was started with; dropping the
/// tasks happens in [`Node::shutdown`].
pub struct Node {
    pub cfg: Arc<NodeConfig>,
    pub local: local::LocalHandle,
    /// `None` until the machine is initialised or joined.
    pub cluster: Option<NodeCluster>,
    tasks: Vec<tokio::task::JoinHandle<()>>,
    shutdown: tokio::sync::watch::Sender<bool>,
}

/// The handles of an enrolled machine.
#[derive(Clone)]
pub struct NodeCluster {
    pub identity: auth::Identity,
    /// `Some` on voters and standbys only.
    pub raft: Option<raft::RaftHandle>,
    /// `Some` on voters and standbys only.
    pub state: Option<state::StateReader>,
    pub swim: swim::SwimHandle,
    pub events: events::EventLog,
    pub view: machine::view::ViewCache,
}

impl Node {
    /// Opens `local.db`, then, if enrolled, starts Raft (voters/standbys), SWIM, the peer
    /// and admin APIs, the leader tasks runner, view sync and the machine reconciler.
    /// Uninitialised, it serves only the Unix socket for `nca init` / `nca join`.
    /// Owner: A (start order), I (final wiring).
    pub async fn start(
        cfg: NodeConfig,
        rt: Arc<dyn ContainerRuntime>,
        net: Arc<dyn HostNet>,
        proxy: Arc<dyn Proxy>,
    ) -> Result<Node> {
        // Start order (A): local.db and identity, then Raft over state.db, SWIM, the machine
        // side (view sync, reconciler, status, DNS), the leader tasks runner, and last the
        // APIs, so no request arrives before the handles it needs exist.
        //
        // Seams the integrator still has to adjust after the merge (not wireable against the
        // scaffold as declared):
        // - `machine::MachineContext` gains `peer_tls: Arc<rustls::ClientConfig>` (set it to
        //   `tls.client`) and `gone: Arc<watch::Sender<bool>>`; a task here must watch `gone`
        //   and send `shutdown` when it turns true (rule "Boot fencing").
        // - `machine::status::StatusSender::new(local)` returns only the sender and
        //   `machine::start(ctx, shutdown)` spawns `send_loop` itself: drop the explicit
        //   `send_loop` spawn below.
        // - The `nca` voter list in `local.db` (`machine::VOTERS_KEY`) is refreshed here only on
        //   machines in the Raft group; a plain member keeps the list it got at join until a
        //   voter hands it a new one (the view would be the natural carrier).
        // - `init` / `join` do not mutate a running `Node`: after either, restart the node
        //   (`shutdown` + `start`) to come up enrolled.
        let mut cfg = cfg;
        std::fs::create_dir_all(&cfg.data_dir)?;
        let local = local::LocalHandle::open(&cfg.local_db())?;
        if cfg.advertise.is_none() {
            cfg.advertise = cluster::load_advertise(&local)?;
        }
        let cfg = Arc::new(cfg);
        let (shutdown, shutdown_rx) = tokio::sync::watch::channel(false);
        let contact = Arc::new(leader::ContactTracker::default());
        let metrics = Arc::new(std::sync::Mutex::new(scaling::Metrics::default()));
        let mut tasks = Vec::new();

        let Some(identity) = cluster::load_identity(&local)? else {
            // Uninitialised: only the Unix socket matters (`nca init` / `nca join`).
            let ctx = api::ApiContext {
                cfg: cfg.clone(),
                local: local.clone(),
                cluster: None,
                machine: None,
                contact,
                metrics,
            };
            tasks.extend(api::serve(ctx, shutdown_rx).await?);
            tracing::info!("daemon started uninitialised");
            return Ok(Node {
                cfg,
                local,
                cluster: None,
                tasks,
                shutdown,
            });
        };
        let me = identity.machine;
        let advertise = cfg.advertise.unwrap_or(cfg.listen);
        let tls = auth::PeerTls::new(&identity)?;

        // Raft runs on every enrolled machine; it is idle unless this machine is a member of
        // the group (see `raft`), and `state` is exposed only on voters and standbys.
        let store = state::StateStore::open(&cfg.state_db())?;
        let raft =
            raft::RaftHandle::start(cfg.clone(), me, tls.clone(), store.clone(), false).await?;
        let reader = store.reader();
        let in_group = {
            let m = raft.membership();
            m.voters.contains(&me) || m.learners.contains(&me)
        };
        let state = in_group.then(|| reader.clone());

        let swim = swim::SwimHandle::start(
            cfg.clone(),
            swim::Member {
                id: me,
                addr: advertise,
                incarnation: u64::try_from(now_ms()).unwrap_or(0),
                liveness: swim::Liveness::Alive,
            },
            identity.keys.gossip_key.clone(),
        )
        .await?;
        let seeds: Vec<SocketAddr> = local
            .get(cluster::keys::VOTERS)?
            .and_then(|v| serde_json::from_slice::<Vec<String>>(&v).ok())
            .unwrap_or_default()
            .iter()
            .filter_map(|s| s.parse().ok())
            .filter(|a| *a != advertise)
            .collect();
        {
            let swim = swim.clone();
            tasks.push(tokio::spawn(async move {
                if let Err(e) = swim.join(seeds).await {
                    tracing::warn!(error = %e, "SWIM join failed; probing continues");
                }
            }));
        }

        let events = events::EventLog {
            raft: Some(raft.clone()),
            state: state.clone(),
            local: local.clone(),
        };
        let view = machine::view::ViewCache::load(&local)?;
        let node_cluster = NodeCluster {
            identity: identity.clone(),
            raft: Some(raft.clone()),
            state: state.clone(),
            swim: swim.clone(),
            events: events.clone(),
            view: view.clone(),
        };

        // DNS on the bridge gateway of this machine's block.
        let block = cluster::load_block(&local)?
            .ok_or_else(|| Error::internal("local.db lacks this machine's block"))?;
        let gateway = block
            .hosts()
            .next()
            .ok_or_else(|| Error::internal("machine block has no host address"))?;
        // The bridge must exist before DNS binds its gateway; `ensure` is idempotent and the
        // machine reconciler installs the overlay entries on its first pass.
        if let Err(e) = net.ensure(block, &[]).await {
            tracing::warn!(error = %e, "bridge setup failed; the machine reconciler retries");
        }
        let (dns, dns_task) = net::dns::serve(
            SocketAddr::new(std::net::IpAddr::V4(gateway), cfg.dns_port),
            host_resolvers(),
            shutdown_rx.clone(),
        )
        .await?;
        tasks.push(dns_task);

        let (status, status_rx) = machine::status::StatusSender::new(local.clone());
        let mctx = machine::MachineContext {
            cfg: cfg.clone(),
            me,
            runtime: rt,
            net,
            proxy,
            local: local.clone(),
            view,
            status,
            data_key: identity.keys.data_key.clone(),
            dns,
        };
        tasks.extend(machine::start(mctx.clone(), shutdown_rx.clone()).await?);
        tasks.push(tokio::spawn(machine::status::send_loop(
            mctx.clone(),
            status_rx,
            shutdown_rx.clone(),
        )));

        tasks.push(tokio::spawn(leader::run(
            cfg.clone(),
            raft.clone(),
            reader.clone(),
            swim.clone(),
            events,
            local.clone(),
            contact.clone(),
            metrics.clone(),
            shutdown_rx.clone(),
        )));
        tasks.push(tokio::spawn(refresh_voters(
            raft.clone(),
            reader,
            local.clone(),
            shutdown_rx.clone(),
        )));

        let ctx = api::ApiContext {
            cfg: cfg.clone(),
            local: local.clone(),
            cluster: Some(node_cluster.clone()),
            machine: Some(mctx),
            contact,
            metrics,
        };
        tasks.extend(api::serve(ctx, shutdown_rx).await?);
        tracing::info!(machine = %me, "daemon started");
        Ok(Node {
            cfg,
            local,
            cluster: Some(node_cluster),
            tasks,
            shutdown,
        })
    }

    /// Stops the tasks, closes the databases. Containers keep running.
    pub async fn shutdown(self) {
        let _ = self.shutdown.send(true);
        if let Some(c) = &self.cluster {
            c.swim.shutdown().await;
            if let Some(raft) = &c.raft {
                if let Err(e) = raft.shutdown().await {
                    tracing::warn!(error = %e, "raft shutdown");
                }
            }
        }
        for mut t in self.tasks {
            if tokio::time::timeout(Duration::from_secs(5), &mut t)
                .await
                .is_err()
            {
                t.abort();
            }
        }
        // Dropping the handles closes the SQLite connections.
    }
}

/// Nameservers from `/etc/resolv.conf` (port 53), for names outside `.internal`.
fn host_resolvers() -> Vec<SocketAddr> {
    std::fs::read_to_string("/etc/resolv.conf")
        .unwrap_or_default()
        .lines()
        .filter_map(|l| l.trim().strip_prefix("nameserver"))
        .filter_map(|ip| ip.trim().parse::<std::net::IpAddr>().ok())
        .map(|ip| SocketAddr::new(ip, 53))
        .take(3)
        .collect()
}

/// Keeps `local.db`'s voter list current on machines in the Raft group.
async fn refresh_voters(
    raft: raft::RaftHandle,
    state: state::StateReader,
    local: local::LocalHandle,
    mut shutdown: tokio::sync::watch::Receiver<bool>,
) {
    let mut tick = tokio::time::interval(Duration::from_secs(5));
    loop {
        tokio::select! {
            _ = tick.tick() => {}
            _ = shutdown.changed() => return,
        }
        let me = raft.me();
        let m = raft.membership();
        if !(m.voters.contains(&me) || m.learners.contains(&me)) {
            continue;
        }
        match cluster::voter_addrs(&raft, &state) {
            Ok(v) if !v.is_empty() => {
                if let Err(e) = cluster::store_voters(&local, &v) {
                    tracing::warn!(error = %e, "voter list not stored");
                }
            }
            _ => {}
        }
    }
}

/// `local.db`: every machine, never replicated. Owner: D (view cache, reports), A (identity),
/// F (daemon webhooks, deliveries).
pub mod local {
    use crate::Result;
    use std::path::Path;
    use std::sync::{Arc, Mutex};

    /// One connection, WAL, `synchronous=FULL`; schema in [`crate::state::schema::LOCAL_DB`].
    #[derive(Clone)]
    pub struct LocalHandle {
        pub conn: Arc<Mutex<rusqlite::Connection>>,
    }

    impl LocalHandle {
        pub fn open(path: &Path) -> Result<LocalHandle> {
            if let Some(dir) = path.parent() {
                std::fs::create_dir_all(dir)?;
            }
            let conn = rusqlite::Connection::open(path)?;
            conn.execute_batch(crate::state::schema::PRAGMAS)?;
            // Every table (identity, view, pending_report, ...) exists before any reader.
            conn.execute_batch(crate::state::schema::LOCAL_DB)?;
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                // Holds the CA key and the cluster keys.
                let _ = std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o600));
            }
            Ok(LocalHandle {
                conn: Arc::new(Mutex::new(conn)),
            })
        }
        /// `identity` table accessors (`install_id`, `machine_id`, `cluster_id`, keys, certs).
        pub fn get(&self, key: &str) -> Result<Option<Vec<u8>>> {
            use rusqlite::OptionalExtension;
            let c = self
                .conn
                .lock()
                .map_err(|_| crate::Error::internal("local.db lock poisoned"))?;
            Ok(
                c.query_row("SELECT value FROM identity WHERE key = ?1", [key], |r| {
                    r.get::<_, Vec<u8>>(0)
                })
                .optional()?,
            )
        }
        pub fn put(&self, key: &str, value: &[u8]) -> Result<()> {
            let c = self
                .conn
                .lock()
                .map_err(|_| crate::Error::internal("local.db lock poisoned"))?;
            c.execute(
                "INSERT INTO identity (key, value) VALUES (?1, ?2)
                 ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                rusqlite::params![key, value],
            )?;
            Ok(())
        }
    }
}
