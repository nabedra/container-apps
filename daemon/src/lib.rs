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
        todo!("A/I: Node::start")
    }

    /// Stops the tasks, closes the databases. Containers keep running.
    pub async fn shutdown(self) {
        todo!("A/I: Node::shutdown")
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
            todo!("A: open local.db and create the schema")
        }
        /// `identity` table accessors (`install_id`, `machine_id`, `cluster_id`, keys, certs).
        pub fn get(&self, key: &str) -> Result<Option<Vec<u8>>> {
            todo!("A")
        }
        pub fn put(&self, key: &str, value: &[u8]) -> Result<()> {
            todo!("A")
        }
    }
}
