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

pub mod acme;
pub mod api;
pub mod auth;
pub mod builtin; // 1.2.6
pub mod certificates;
pub mod cli;
pub mod cluster;
pub mod docker;
pub mod ecr;
pub mod error;
pub mod events;
pub mod handlers;
pub mod ingress; // 1.2.6
pub mod install;
pub mod jobs;
pub mod leader;
pub mod link; // 1.2.5
pub mod machine;
pub mod net;
pub mod probe;
pub mod proxy;
pub mod raft;
pub mod reconciler;
pub mod scaling;
pub mod scheduler;
pub mod state;
pub mod swim;
#[cfg(target_env = "gnu")]
mod trim;
pub mod types;
pub mod update; // 1.2.4
pub mod usage;
pub mod v2;
pub mod v3;
pub mod volumes;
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
    /// (1.2.2) Part of [`check_host`]: refuses, naming the problem and what to do, when the
    /// runtime cannot be reached or is older than the daemon needs. Changes nothing.
    async fn check_host(&self) -> Result<()> {
        Ok(())
    }
    /// Checks the local image store without contacting a registry.
    async fn image_present(&self, _image: &ImageRef) -> Result<bool> {
        Ok(false)
    }
    /// Resolves a registry reference without modifying the local image store.
    /// Runtimes without metadata inspection return an unavailable error.
    async fn resolve_image(
        &self,
        _image: &ImageRef,
        _auth: Option<&RegistryAuth>,
    ) -> Result<ImageDigest> {
        Err(Error::unavailable(
            "this container runtime cannot resolve image metadata",
        ))
    }
    /// (1.1.0, P2) [`Self::resolve_image`] plus the image's platforms, for deploy-time
    /// pinning (v2.md §8). `not_found` for an unknown image, `forbidden` when the registry
    /// refused the credentials, `unavailable` when it cannot be reached.
    async fn inspect_image(
        &self,
        image: &ImageRef,
        auth: Option<&RegistryAuth>,
    ) -> Result<ResolvedImage> {
        Ok(ResolvedImage {
            digest: self.resolve_image(image, auth).await?,
            platforms: Vec::new(),
        })
    }
    /// The architecture of the Linux image whose single manifest is `digest`, read from its
    /// registry, for an image [`ContainerRuntime::inspect_image`] names no platform of. `None`
    /// when the registry does not say in a bounded time.
    async fn manifest_architecture(
        &self,
        _image: &ImageRef,
        _digest: &ImageDigest,
        _auth: Option<&RegistryAuth>,
    ) -> Option<String> {
        None
    }
    async fn pull(&self, image: &ImageRef, auth: Option<&RegistryAuth>) -> Result<ImageDigest>;
    /// The platform of the local image `image`, read from the image itself (its config), as
    /// `os/architecture` with the wire architecture name (`linux/arm64`). `None` when the
    /// runtime cannot tell; then nothing is compared before a container is created.
    async fn image_platform(&self, _image: &ImageRef) -> Result<Option<String>> {
        Ok(None)
    }
    /// (1.2.2) The names the local image store holds for the image `reference` names (its
    /// tags and repository digests), `None` when it has no such image. A runtime without an
    /// image store answers unavailable, and image collection then removes nothing.
    async fn image_names(&self, _reference: &str) -> Result<Option<machine::images::ImageNames>> {
        Err(Error::unavailable(
            "this container runtime cannot read image names",
        ))
    }
    /// (1.2.2) Removes the name `reference`, never forced: the image goes once no other name
    /// is left, and the runtime refuses with `conflict` while a container uses it. `not_found`
    /// when it is gone.
    async fn remove_image(&self, _reference: &str) -> Result<()> {
        Err(Error::unavailable(
            "this container runtime cannot remove images",
        ))
    }
    async fn create(&self, spec: &ContainerSpec) -> Result<ContainerId>;
    /// (1.2.6) The values the container's variables `names` have, without those it has not.
    async fn environment(&self, _id: &ContainerId, _names: &[&str]) -> Result<Vec<String>> {
        Ok(Vec::new())
    }
    async fn start(&self, id: &ContainerId) -> Result<()>;
    /// (1.2.5) The first start of the container `create` just made from `spec`. Returns the
    /// one that runs: another, if that one could not start for a reason that is not the pod's.
    async fn start_new(&self, _spec: &ContainerSpec, id: ContainerId) -> Result<ContainerId> {
        self.start(&id).await?;
        Ok(id)
    }
    /// (1.2.5) Sets the CPU limit of a container created without it ([`labels::CPU_LIMIT`]),
    /// running or not.
    async fn limit_cpu(&self, _id: &ContainerId, _milli: u64) -> Result<()> {
        Ok(())
    }
    async fn stop(&self, id: &ContainerId, grace: Duration) -> Result<()>;
    async fn remove(&self, id: &ContainerId) -> Result<()>;
    /// Only containers labelled `nca.*`.
    async fn list(&self) -> Result<Vec<ContainerStatus>>;
    /// (1.2.5) Follows what happens in the runtime for as long as it can, and tells `news` when
    /// it began to and whenever a workload ended or a network went. What happened, a look says.
    async fn follow(&self, _news: &tokio::sync::Notify) -> Result<()> {
        std::future::pending().await
    }
    /// Recover a confirmed runtime start after the daemon lost its in-memory report.
    async fn container_started(&self, container: &ContainerStatus) -> Result<bool> {
        Ok(matches!(
            container.state,
            ContainerState::Running | ContainerState::Paused | ContainerState::Restarting
        ))
    }
    /// The runtime's exact start identity in nanoseconds since the Unix epoch, when supported.
    /// A runtime that cannot distinguish starts may leave this observation unavailable.
    async fn last_start_identity(&self, _container: &ContainerId) -> Result<Option<i64>> {
        Ok(None)
    }
    async fn exec(&self, id: &ContainerId, cmd: &[String]) -> Result<ExecOutput>;
    /// A container's log, line by line with each line's stream and timestamp, filtered and
    /// tailed as `query` says (`tail` counts lines of the selected streams only).
    async fn logs(&self, id: &ContainerId, query: &LogQuery) -> Result<LogLines>;
    async fn stats(&self, id: &ContainerId) -> Result<Usage>;
    /// (1.1.0, P10) The container's cgroup counters for usage metering: CPU time used since
    /// it started (µs, `cpu.stat usage_usec`) and current memory (bytes, `memory.current`
    /// without the inactive file cache). `None` when the runtime has no counters; metering
    /// then integrates [`Self::stats`] samples.
    async fn usage_counters(&self, _id: &ContainerId) -> Result<Option<(u64, u64)>> {
        Ok(None)
    }
    /// (1.1.0, P3) One readiness, liveness or startup probe of a running container whose pod
    /// address is `ip`: `true` when healthy. The caller bounds it with the check's timeout.
    /// The default is the real probe: `GET <path>` (2xx/3xx healthy) or a TCP connect from
    /// the host to `ip`, and an exec probe through [`Self::exec`] (exit code 0). A test
    /// runtime answers without a reachable pod address.
    async fn probe(&self, id: &ContainerId, ip: std::net::Ipv4Addr, check: &HealthCheck) -> bool {
        match &check.probe {
            Probe::Exec { command } => {
                matches!(self.exec(id, command).await, Ok(out) if out.exit_code == 0)
            }
            network => machine::health::network_probe(ip, network).await,
        }
    }
    /// (1.1.0, P9) One `GET /metrics` on `port` (the pod's `metrics_port`) of a running
    /// container whose pod address is `ip`: the body as text, or `None` when nothing answers,
    /// the answer is not 2xx, or the body is not UTF-8 or exceeds 4 MiB. The caller bounds it
    /// with its scrape timeout. The default is the real request from the host to `ip:port`
    /// (`machine::scrape::fetch`); a test runtime answers without a reachable pod address.
    async fn scrape_metrics(
        &self,
        _id: &ContainerId,
        ip: std::net::Ipv4Addr,
        port: u16,
    ) -> Option<String> {
        machine::scrape::fetch(SocketAddr::from((ip, port))).await
    }
}

/// Bridge, WireGuard overlay and nftables policy (`net/` in the product).
#[async_trait]
pub trait HostNet: Send + Sync + 'static {
    /// (1.2.2) Part of [`check_host`]: refuses, naming the item and what to do, when the
    /// kernel lacks a feature the network needs, and answers one line per missing program
    /// that the daemon runs. Leaves the host as it was, except for loading a kernel module
    /// the daemon would load anyway.
    async fn check_host(&self) -> Result<Vec<String>> {
        Ok(Vec::new())
    }
    /// Constrain bridge, overlay and upstream traffic before the first view supplies the
    /// policy, where no earlier run left its own rules in place (those keep serving).
    async fn guard_startup(&self, _block: Ipv4Net, _pod_cidr: Option<Ipv4Net>) -> Result<()> {
        Ok(())
    }
    /// Creates the `nca` bridge for `block` and the WireGuard device where they are missing,
    /// and leaves the overlay's peers and routes as they are: a daemon that starts without a
    /// view does not know the current peers, and removing one would lose its session
    /// (DECISIONS 50).
    async fn prepare(&self, block: Ipv4Net) -> Result<()> {
        self.ensure(block, &[]).await
    }
    /// Idempotent: creates the `nca` bridge for `block` and the WireGuard device, and makes the
    /// overlay entries exactly `peers` (adds missing, removes the rest), by difference.
    async fn ensure(&self, block: Ipv4Net, peers: &[PeerRoute]) -> Result<()>;
    /// Restores missing overlay state without rebuilding the bridge or policy.
    async fn repair_overlay(&self, _block: Ipv4Net, _peers: &[PeerRoute]) -> Result<()> {
        Ok(())
    }
    /// Notices (logs) and repairs an overlay session to one of `peers` that has had no
    /// completed handshake for longer than its keys live, while the machine is not in
    /// `unreachable`.
    async fn check_overlay(
        &self,
        _block: Ipv4Net,
        _peers: &[PeerRoute],
        _unreachable: &std::collections::BTreeSet<MachineId>,
    ) -> Result<()> {
        Ok(())
    }
    /// Applies a kernel deadline to the worker prefixes in the current sparse view.
    /// `listeners`: every enrolled machine's gossip and WireGuard endpoint, which this
    /// machine's pods may not send to.
    async fn apply_overlay_authorization(
        &self,
        _prefixes: &[(Ipv4Net, bool)],
        _worker_ms: u64,
        _listeners: &[std::net::SocketAddrV4],
    ) -> Result<()> {
        Ok(())
    }
    /// The public identity for this host's overlay, if the host implementation has one.
    async fn overlay_identity(&self) -> Result<Option<OverlayIdentity>> {
        Ok(None)
    }
    /// Replaces the whole ruleset atomically.
    async fn apply_policy(&self, rules: &PolicySet) -> Result<()>;
    /// Drops the neighbour (ARP) entries the kernel learned on the pod bridge for these
    /// addresses of removed containers; an address without one is not an error.
    async fn forget_pod_addresses(&self, _addrs: &[std::net::Ipv4Addr]) -> Result<()> {
        Ok(())
    }
    /// (1.2.2) Binds the network interface of each running pod of `pods` (its container and
    /// address) to that address: what else the pod sends is dropped. `started`: the
    /// containers were just started. Otherwise this is the reconcile pass, which also restores
    /// a guard the host lost and removes those whose interface is gone. Never fails a start:
    /// problems are logged and retried by the pass.
    async fn guard_pods(&self, _pods: &[(ContainerId, std::net::Ipv4Addr)], _started: bool) {}
    /// (1.2.3) The network byte counters of this machine's pods, by address, read from the
    /// kernel at once (`machine::netmeter`). A host without them has none.
    async fn read_meter(
        &self,
    ) -> Result<std::collections::HashMap<std::net::Ipv4Addr, crate::machine::netmeter::NetCounters>>
    {
        Ok(Default::default())
    }
    /// (1.2.3) Ends the network byte counters of `addr`; an address without any is not an
    /// error.
    async fn forget_meter(&self, _addr: std::net::Ipv4Addr) -> Result<()> {
        Ok(())
    }
}

/// (1.2.2) The host check of `nca setup` and `nca join`, before they change
/// anything: Docker Engine reachable and new enough, then the kernel's WireGuard,
/// `br_netfilter` and nftables `inet` support, then the programs the daemon runs. `Err` is
/// the refusal. A missing program refuses an `enrolment`; otherwise (the daemon of a machine
/// in a cluster is installed again) it comes back as a note. The daemon's own start does not
/// run it.
pub async fn check_host(
    rt: &dyn ContainerRuntime,
    net: &dyn HostNet,
    enrolment: bool,
) -> Result<Vec<String>> {
    rt.check_host().await?;
    let missing = net.check_host().await?;
    if enrolment && !missing.is_empty() {
        return Err(Error::unavailable(missing.join("; ")));
    }
    Ok(missing)
}

/// The ingress of this machine (`proxy/`). Loads the full route set each time, with the stored
/// certificates its routes select (1.2.1).
#[async_trait]
pub trait Proxy: Send + Sync + 'static {
    /// Returns once a new request to each route can reach the pods given.
    async fn load(
        &self,
        routes: &[ResolvedRoute],
        certificates: &[proxy::LoadedCertificate],
    ) -> Result<()>;
    /// (1.2.5) From when on no request goes to a pod the last `load` no longer gave.
    fn settled_at(&self) -> tokio::time::Instant {
        tokio::time::Instant::now()
    }
    /// (1.2.6) Which of the ports 80 and 443 another program has.
    async fn taken_ports(&self) -> Vec<u16> {
        Vec::new()
    }
    /// (1.2.2) From now on gives each loaded route only its pods outside `unreachable` (the
    /// blocks of machines this machine cannot reach), or all of them when none would be left.
    /// Changes neither the routes `load` was given nor the proxy's config.
    async fn leave_out(&self, _unreachable: &std::collections::BTreeSet<Ipv4Net>) -> Result<()> {
        Ok(())
    }
    /// (1.2.6) Called before each `load` with the view its routes come from.
    fn see(&self, _view: &View) {}
    /// (1.2.6) Whether Caddy serves here: its wake calls are answered then and its metrics read.
    fn caddy(&self) -> bool {
        true
    }
    /// (1.2.6) The requests of each domain that something else than Caddy counted.
    async fn activity(
        &self,
    ) -> Result<std::collections::BTreeMap<String, ingress::protocol::Activity>> {
        Ok(Default::default())
    }
    /// (1.2.6) What the ingress counts in the trials of new versions. `None`: it has none.
    fn trials(&self) -> Option<tokio::sync::watch::Receiver<Vec<TrialCount>>> {
        None
    }
    /// (1.2.6) Looks after the ingress, and moves it from Caddy to ours, for as long as this
    /// machine's part of the daemon runs.
    async fn run(&self, _ctx: &machine::MachineContext) {
        std::future::pending().await
    }
    /// (1.2.6) Makes the ingress run this daemon's version. An error leaves the one that served.
    async fn become_current(&self) -> Result<()> {
        Ok(())
    }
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
    /// What other machines dial. Set by `nca setup --advertise` / derived at `nca join`.
    pub advertise: Option<SocketAddr>,
    /// Caddy admin API, `127.0.0.1:2019`.
    pub caddy_admin: SocketAddr,
    /// (1.2.2) The wake listener of an ingress machine, loopback only (`machine::wake`):
    /// `127.0.0.1:2054`.
    pub wake_listen: SocketAddr,
    /// DNS port on the bridge gateway (53).
    pub dns_port: u16,
    /// WireGuard UDP port, kept distinct from the SWIM port.
    pub wireguard_port: u16,
    pub wireguard_device: String,
    /// Docker network and bridge names (`nca`, `nca0`).
    pub bridge_network: String,
    pub bridge_device: String,
    /// Legacy overlay device name to remove during migration.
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
    /// How long a pod's container has between SIGTERM and SIGKILL when its spec sets no
    /// `Lifecycle.grace_period`: app pods, cron run attempts and handler pods (plan
    /// `cluster/app/pod_spec.md`, "Stopping": SIGTERM, 30 s, SIGKILL; decision 44).
    pub stop_grace: Duration,

    // admin API
    pub page_limit_default: u32,
    pub page_limit_max: u32,

    // 1.1.0 (change-map 2.7; each package reads its own fields)
    // extend here: P6 (capacity.needed, machine.idle; cluster_config overrides)
    /// A pod pending for room this long opens a shortage episode.
    pub capacity_grace: Duration,
    /// `capacity.needed` re-emission while the shortage is unresolved.
    pub capacity_repeat: Duration,
    /// A removable set must stay idle this long before `machine.idle`.
    pub idle_after: Duration,
    /// Capacity this machine holds back from pods (`nca join --reserve-*`).
    pub reserve: Reserve,
    /// Base URL of the cloud instance metadata service. When unset it is
    /// `http://169.254.169.254`, asked at a start only on a machine whose firmware names a
    /// supported cloud; when set it is asked on every machine. Tests point it at a fake service.
    pub metadata_url: Option<String>,
    /// Amazon ECR API URL for every region (`https://api.ecr.{region}.amazonaws.com/` when
    /// unset); tests point it at a fake service.
    pub ecr_endpoint: Option<String>,
    // extend here: P10 (usage)
    /// Worker usage settle period (and the leader's batching tick).
    pub usage_settle: Duration,
    /// Added to this machine's wall clock when usage is attributed to UTC days (ms). Zero in
    /// production; tests move a machine's clock near 00:00 UTC with it.
    pub usage_clock_offset_ms: i64,
    /// (1.2.3) At most this many records in one usage delivery batch (100).
    pub usage_batch_records: u32,
    /// (1.2.3) A usage batch unacknowledged this long raises `usage.delivery_failing` (5 min).
    pub usage_failing_after: Duration,
    /// (1.2.3) At most this many usage deliveries in flight (16).
    pub usage_parallel: u32,
    // extend here: P5 (webhooks)
    /// PEM files with extra trust roots for webhook delivery, on top of the system roots.
    pub extra_webhook_roots: Vec<PathBuf>,
    // 1.2.6 automatic certificates (`acme`). Every controller needs the same values.
    /// The directory address of the certificate authority.
    pub acme_directory: String,
    /// The certificate profile that orders ask the authority for. Empty: its default.
    pub acme_profile: String,
    /// PEM files with extra trust roots for the connection to the certificate authority.
    pub extra_acme_roots: Vec<PathBuf>,
    /// Lets cluster webhooks target loopback addresses (`127.0.0.0/8`, `::1`, `localhost`) on
    /// ports other than the daemon's own. Off by default: a webhook never targets the machine
    /// that delivers it (v2.md §7.4, SEC-040). In-process test clusters, whose receivers listen
    /// on loopback, turn it on.
    pub allow_loopback_webhooks: bool,
    // extend here: P1 (admin certificate)
    /// This machine's own admin certificate SANs (`nca join --admin-san`, v2.md §3.4).
    pub admin_sans: Vec<String>,
    // extend here: P7 (volumes, plan `cluster/app/volumes.md`; tests shorten them)
    /// An unanswered `volume.*` request is emitted again this often (10 minutes).
    pub volume_repeat: Duration,
    /// A persistent slot with no pod this long has its external disk detached (5 minutes).
    pub volume_idle_detach: Duration,
    /// A machine unreachable this long has its external disks force-detached (5 minutes).
    pub volume_force_detach: Duration,
    /// (1.2.2) An image this machine pulled itself and that no allocation of its view has used
    /// for this long is removed (1 hour; `machine::images`). Zero turns the removal off: pulls
    /// are still recorded, and no image is removed. Absent: 1 hour.
    pub image_retention: Duration,
    /// (1.2.6) After the move to the ingress of nca: how long Caddy may keep the connections it
    /// has, and how long it stays to go back to (24 hours). Then it is removed.
    pub ingress_caddy_stay: Duration,
    /// A stored job run log older than this is deleted, whether or not another log is
    /// stored (`machine::joblogs`; tests shorten it). Absent: 7 days.
    pub job_log_retention: Duration,
    /// (tests) A directory standing in for this host's block devices and NFS exports:
    /// `<dir>/<external_id>/` is an attached disk, a `.nca-filesystem` file in it a
    /// filesystem, and `<dir>/journal` records every format, mount, unmount and grow.
    #[cfg(feature = "integration-faults")]
    pub fake_block_devices: Option<PathBuf>,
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
            wake_listen: "127.0.0.1:2054".parse().unwrap(),
            dns_port: 53,
            wireguard_port: 51820,
            wireguard_device: "nca-wg".into(),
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
            start_backoff_min: Duration::from_secs(1),
            start_backoff_max: Duration::from_secs(300),
            webhook_backoff_min: Duration::from_secs(1),
            webhook_backoff_max: Duration::from_secs(300),
            webhook_timeout: Duration::from_secs(10),
            idempotency_ttl: Duration::from_secs(24 * 3600),
            event_retention: Duration::from_secs(7 * 24 * 3600),
            housekeeping_interval: Duration::from_secs(60),
            stop_grace: Duration::from_secs(30),
            page_limit_default: 100,
            page_limit_max: 1_000,
            capacity_grace: Duration::from_secs(30),
            capacity_repeat: Duration::from_secs(10 * 60),
            idle_after: Duration::from_secs(5 * 60),
            reserve: Reserve::default(),
            metadata_url: None,
            ecr_endpoint: None,
            usage_settle: Duration::from_secs(5 * 60),
            usage_clock_offset_ms: 0,
            usage_batch_records: 100,
            usage_failing_after: Duration::from_secs(5 * 60),
            usage_parallel: 16,
            extra_webhook_roots: Vec::new(),
            acme_directory: "https://acme-v02.api.letsencrypt.org/directory".into(),
            acme_profile: String::new(),
            extra_acme_roots: Vec::new(),
            allow_loopback_webhooks: false,
            admin_sans: Vec::new(),
            volume_repeat: Duration::from_secs(10 * 60),
            volume_idle_detach: Duration::from_secs(5 * 60),
            volume_force_detach: Duration::from_secs(5 * 60),
            image_retention: Duration::from_secs(60 * 60),
            ingress_caddy_stay: Duration::from_secs(24 * 3600),
            job_log_retention: Duration::from_secs(7 * 24 * 3600),
            #[cfg(feature = "integration-faults")]
            fake_block_devices: None,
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
    shutdown: Arc<tokio::sync::watch::Sender<bool>>,
    lifecycle_tx: Arc<tokio::sync::watch::Sender<Lifecycle>>,
    lifecycle: tokio::sync::watch::Receiver<Lifecycle>,
}

/// What the process running a [`Node`] must do next (see [`Node::wait_lifecycle`]).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Lifecycle {
    /// Keep running.
    Running,
    /// `nca setup` or `nca join` completed through the Unix socket: shut this node down and
    /// start it again, now enrolled (same process).
    Enrolled,
    /// A voter answered `gone` (the machine left or was removed) and every `nca` container
    /// was removed (rule "Boot fencing"): the node has stopped every member task (Raft, SWIM,
    /// peer and admin listeners, the machine agent). The process shuts it down and starts the
    /// node again: that start forgets the old identity (`cluster::forget_left_cluster`) and
    /// serves only the Unix socket, where `nca status` says the machine left and `nca join`
    /// enrols it again (DECISIONS 36).
    Gone,
    /// The Raft core stopped on a fatal error (storage or apply): the node has stopped its
    /// tasks; the process exits with an error so its supervisor restarts it from disk.
    Failed,
}

/// The handles of an enrolled machine.
#[derive(Clone)]
pub struct NodeCluster {
    pub identity: auth::Identity,
    /// `Some` on voters and standbys only.
    pub raft: Option<raft::RaftHandle>,
    /// This machine's `state.db` reader (`Some` on every enrolled machine started by
    /// `Node::start`). It holds replicated state only while the machine is in the Raft group:
    /// read it through [`NodeCluster::group_state`].
    pub state: Option<state::StateReader>,
    pub swim: swim::SwimHandle,
    pub events: events::EventLog,
    pub view: machine::view::ViewCache,
    pub(crate) signer: Arc<auth::signed::Signer>,
    pub(crate) authorization_issuer: Arc<machine::authorization::Issuer>,
    /// `nca machine leave` of this machine, one at a time (`api::v2::local::leave`).
    pub(crate) leave: Arc<tokio::sync::Mutex<()>>,
}

impl NodeCluster {
    /// The replicated state while this machine is a voter or standby, `None` on a plain
    /// member. Checked on every call, so a machine promoted after its daemon started serves
    /// as a voter (views, status, admin reads, join) without a restart.
    pub fn group_state(&self) -> Option<&state::StateReader> {
        if !self.identity.control_plane() {
            return None;
        }
        let raft = self.raft.as_ref()?;
        let me = raft.me();
        let m = raft.membership();
        if m.voters.contains(&me) || m.learners.contains(&me) {
            self.state.as_ref()
        } else {
            None
        }
    }
}

/// `api::Enrol` for an uninitialised daemon: runs `cluster::init` / `cluster::join` against
/// this node's config and `local.db`, then tells the process to restart the node enrolled.
struct NodeEnrol {
    cfg: Arc<NodeConfig>,
    local: local::LocalHandle,
    lifecycle: Arc<tokio::sync::watch::Sender<Lifecycle>>,
    /// One enrolment at a time.
    busy: tokio::sync::Mutex<()>,
    /// For [`check_host`] before an enrolment.
    rt: Arc<dyn ContainerRuntime>,
    net: Arc<dyn HostNet>,
}

impl NodeEnrol {
    /// A `Node` value carrying only what `cluster::init` / `join` read (config, `local.db`).
    fn view(&self) -> Node {
        let (shutdown, _) = tokio::sync::watch::channel(false);
        Node {
            cfg: self.cfg.clone(),
            local: self.local.clone(),
            cluster: None,
            tasks: Vec::new(),
            shutdown: Arc::new(shutdown),
            lifecycle_tx: self.lifecycle.clone(),
            lifecycle: self.lifecycle.subscribe(),
        }
    }

    fn enrolled(&self) {
        let tx = self.lifecycle.clone();
        // Let the HTTP answer leave before the API server is shut down (it drains in-flight
        // requests, this only orders the restart after the response is written).
        tokio::spawn(async move {
            tokio::time::sleep(Duration::from_millis(200)).await;
            tx.send_replace(Lifecycle::Enrolled);
        });
    }
}

#[async_trait]
impl api::Enrol for NodeEnrol {
    async fn init(&self, opts: cluster::InitOptions) -> Result<cluster::InitResult> {
        let _g = self.busy.lock().await;
        check_host(self.rt.as_ref(), self.net.as_ref(), true).await?;
        let r = cluster::init(&self.view(), opts).await?;
        self.enrolled();
        Ok(r)
    }
    async fn join(&self, opts: cluster::JoinOptions) -> Result<MachineId> {
        let _g = self.busy.lock().await;
        check_host(self.rt.as_ref(), self.net.as_ref(), true).await?;
        let id = cluster::join(&self.view(), opts).await?;
        self.enrolled();
        Ok(id)
    }
}

impl Node {
    /// Opens `local.db`, then, if enrolled, starts Raft (voters/standbys), SWIM, the peer
    /// and admin APIs, the leader tasks runner, view sync and the machine reconciler.
    /// Uninitialised, it serves only the Unix socket for `nca setup` / `nca join`; when one
    /// of them completes, [`Node::wait_lifecycle`] answers [`Lifecycle::Enrolled`] and the
    /// caller restarts the node (`shutdown` then `start`) in the same process.
    /// Owner: A (start order), I (final wiring).
    pub async fn start(
        cfg: NodeConfig,
        rt: Arc<dyn ContainerRuntime>,
        net: Arc<dyn HostNet>,
        proxy: Arc<dyn Proxy>,
    ) -> Result<Node> {
        crate::probe::start();
        std::fs::create_dir_all(&cfg.data_dir)?;
        let local = local::LocalHandle::open(&cfg.local_db())?;
        record_daemon_lifecycle(&local, types::event_type::DAEMON_STARTED);
        let result = Self::start_inner(cfg, rt, net, proxy, local.clone()).await;
        if result.is_err() {
            record_daemon_lifecycle(&local, types::event_type::DAEMON_FAILED);
        }
        result
    }

    async fn start_inner(
        mut cfg: NodeConfig,
        rt: Arc<dyn ContainerRuntime>,
        net: Arc<dyn HostNet>,
        proxy: Arc<dyn Proxy>,
        local: local::LocalHandle,
    ) -> Result<Node> {
        // Start order: local.db and identity, Raft over state.db, SWIM, events, the view
        // cache, the network (bridge, DNS), the machine side (view sync, reconciler, status,
        // health, DNS/overlay/policy/proxy feeder), the leader tasks runner, and last the
        // APIs, so no request arrives before the handles it needs exist.
        if cfg.advertise.is_none() {
            cfg.advertise = cluster::load_advertise(&local)?;
        }
        let cfg = Arc::new(cfg);
        let (shutdown, shutdown_rx) = tokio::sync::watch::channel(false);
        let shutdown = Arc::new(shutdown);
        let (lifecycle_tx, lifecycle) = tokio::sync::watch::channel(Lifecycle::Running);
        let lifecycle_tx = Arc::new(lifecycle_tx);
        let contact = Arc::new(leader::ContactTracker::default());
        let metrics = Arc::new(std::sync::Mutex::new(scaling::Metrics::default()));
        let mut tasks = Vec::new();

        // Daemon-scope webhooks run on every daemon, enrolled or not.
        tasks.push(tokio::spawn(webhooks::run_daemon_webhooks(
            local.clone(),
            cfg.clone(),
            shutdown_rx.clone(),
        )));

        // DECISIONS 36: a machine that left never acts for that cluster again, whatever
        // point of its teardown the daemon stopped at.
        cluster::forget_left_cluster(&cfg, &local)?;
        refuse_foreign_data_dir(&cfg, &local)?;
        let Some(identity) = cluster::load_identity(&local)? else {
            // Uninitialised: only the Unix socket matters (`nca setup` / `nca join`).
            let enrol: Arc<dyn api::Enrol> = Arc::new(NodeEnrol {
                cfg: cfg.clone(),
                local: local.clone(),
                lifecycle: lifecycle_tx.clone(),
                busy: tokio::sync::Mutex::new(()),
                rt,
                net,
            });
            let ctx = api::ApiContext {
                cfg: cfg.clone(),
                local: local.clone(),
                cluster: None,
                machine: None,
                contact,
                metrics,
                enrol: Some(enrol),
            };
            tasks.extend(api::serve(ctx, shutdown_rx).await?);
            record_daemon_lifecycle(&local, types::event_type::DAEMON_READY);
            match cluster::left_record(&local)? {
                Some(left) => tracing::info!(
                    machine = %left.machine,
                    cluster = %left.cluster_id,
                    "daemon started: this machine left its cluster and serves only its Unix socket"
                ),
                None => tracing::info!("daemon started uninitialised"),
            }
            return Ok(Node {
                cfg,
                local,
                cluster: None,
                tasks,
                shutdown,
                lifecycle_tx,
                lifecycle,
            });
        };
        let me = identity.machine;
        let advertise = cfg.advertise.unwrap_or(cfg.listen);
        // 1.1.0 (P6): measure this machine's facts at every start (CPU, memory, disk, cloud
        // metadata); the status sender reports them while they differ from the cluster's, from
        // the moment they are stored (the send loop would otherwise see them at its resync).
        let status = machine::status::StatusSender::new(local.clone());
        {
            let (cfg, local, status) = (cfg.clone(), local.clone(), status.clone());
            tasks.push(tokio::spawn(async move {
                let facts =
                    machine::facts::measure(&cfg.data_dir, cfg.metadata_url.as_deref()).await;
                let reserve = cluster::effective_reserve(&cfg, &local);
                let report = types::FactsReport { facts, reserve };
                match serde_json::to_vec(&report) {
                    Ok(raw) => {
                        if let Err(e) = local.put(cluster::keys::FACTS, &raw) {
                            tracing::warn!("cannot store this machine's facts: {e}");
                        }
                    }
                    Err(e) => tracing::warn!("cannot encode this machine's facts: {e}"),
                }
                status.facts_measured();
            }));
        }
        let tls = auth::PeerTls::new(&identity)?;
        let signer = Arc::new(auth::signed::Signer::new(&identity.cert)?);
        let authorization = Arc::new(machine::authorization::Authorizer::load(&identity, &local)?);
        let view = machine::view::ViewCache::load(&local)?;
        let block = cluster::load_block(&local)?
            .ok_or_else(|| Error::internal("local.db lacks this machine's block"))?;
        // DECISIONS 50: a restart does not touch the data plane. The overlay authorization
        // and the policy a previous run installed keep serving; the start-up guards (overlay
        // closed, bridge-only policy) go only where nothing is installed (first start, host
        // reboot). A cold joiner learns the cluster CIDR in its first view and uses the
        // bridge-only policy until the feed atomically installs the full ruleset.
        net.guard_startup(block, machine::view::saved_pod_cidr(&local)?)
            .await?;
        if let Some(cached) = view.current() {
            let policy = crate::probe::blocking(move || net::policy_from_view(&cached))
                .await
                .map_err(Error::internal)?;
            net.apply_policy(&policy).await?;
        }

        // Raft runs on every enrolled machine; it is idle unless this machine is a member of
        // the group (see `raft`), and `state` is exposed only on voters and standbys.
        let store = state::StateStore::open(&cfg.state_db())?;
        // (1.2.4) In the middle of an update the peers may run its other version: known before
        // the first of them is answered.
        update::accept(&view, Some(&store.reader()));
        let raft =
            raft::RaftHandle::start(cfg.clone(), me, tls.clone(), store.clone(), false).await?;
        let reader = store.reader();
        // The Raft core publishes the membership it loaded from `raft.db` shortly after it
        // starts. On recovery, give it time to publish so group-only reads answer from the
        // first request. With no local Raft history, membership can only arrive later over
        // the peer listener, so that listener must start without waiting for it.
        if raft.recovering_membership() {
            let deadline = tokio::time::Instant::now() + Duration::from_secs(2);
            loop {
                let m = raft.membership();
                if m.voters.contains(&me) || m.learners.contains(&me) {
                    break;
                }
                if tokio::time::Instant::now() >= deadline {
                    break;
                }
                tokio::time::sleep(Duration::from_millis(25)).await;
            }
        }

        let swim = swim::SwimHandle::start_signed(
            cfg.clone(),
            swim::Member {
                id: me,
                addr: advertise,
                incarnation: u64::try_from(now_ms()).unwrap_or(0),
                liveness: swim::Liveness::Alive,
            },
            signer.clone(),
            authorization.clone(),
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

        // The reader is always handed over: `EventLog` checks the Raft membership on every
        // call, so a member promoted later reads events without a restart.
        let events = events::EventLog {
            raft: Some(raft.clone()),
            state: Some(reader.clone()),
            local: local.clone(),
        };
        let node_cluster = NodeCluster {
            identity: identity.clone(),
            raft: Some(raft.clone()),
            state: Some(reader.clone()),
            swim: swim.clone(),
            events,
            view: view.clone(),
            signer,
            authorization_issuer: Arc::new(Default::default()),
            leave: Default::default(),
        };

        // Network: the bridge for this machine's block, then DNS on its gateway. A machine
        // whose bridge cannot be made yet (or a test node with `dns_port: 0`) still starts:
        // the feeder retries `ensure` on every view, and DNS binds once the gateway exists.
        // With a cached view the feeder's first pass (right after `machine::start`) ensures
        // the bridge and the authorized WireGuard peers by difference (DECISIONS 50). Without
        // one, only the bridge and the device are made: an `ensure` with no peers here would
        // remove every peer an earlier run installed and lose its session, and a remote
        // machine keeps sending on the lost session until its own rekey timeout.
        if view.current().is_none()
            && let Err(e) = net.prepare(block).await
        {
            tracing::warn!(error = %e, "bridge setup failed; the machine reconciler retries");
        }
        let (dns, dns_tables) = net::dns::DnsHandle::unbound();
        if cfg.dns_port != 0 {
            tasks.push(tokio::spawn(serve_dns(
                SocketAddr::new(net::gateway(block).into(), cfg.dns_port),
                dns_tables,
                shutdown_rx.clone(),
            )));
        }

        let (gone_tx, mut gone_rx) = tokio::sync::watch::channel(false);
        let mctx = machine::MachineContext {
            cfg: cfg.clone(),
            me,
            runtime: rt.clone(),
            net,
            proxy,
            local: local.clone(),
            view,
            status,
            wake: machine::wake::Wake::default(),
            automatic: machine::certificates::Answering::default(),
            secret_cache_key: machine::secrets::local_key(&local)?,
            authorization,
            dns,
            swim: swim.clone(),
            peer_tls: tls.client.clone(),
            gone: Arc::new(gone_tx),
            ecr: Arc::new(ecr::EcrTokens::new(
                cfg.ecr_endpoint.clone(),
                cfg.metadata_url.clone(),
            )),
            started: Arc::new(tokio::sync::watch::channel(0).0),
            ended: Arc::new(tokio::sync::watch::channel(()).0),
            images: Default::default(),
        };
        tasks.extend(
            machine::start(
                mctx.clone(),
                reader.joined_epoch.clone(),
                shutdown_rx.clone(),
            )
            .await?,
        );
        // (1.2.4) Moves this machine when an update reaches it.
        tasks.push(tokio::spawn(update::machine::agent(
            mctx.clone(),
            raft.clone(),
            reader.clone(),
            shutdown_rx.clone(),
        )));
        {
            // Rule "Boot fencing": once the machine side has removed every container after a
            // `gone`, the whole node stops.
            let shutdown = shutdown.clone();
            let lifecycle = lifecycle_tx.clone();
            let mut stop = shutdown_rx.clone();
            tasks.push(tokio::spawn(async move {
                loop {
                    if *gone_rx.borrow_and_update() {
                        tracing::error!(
                            "this machine was removed from the cluster; its containers are gone and the daemon stops"
                        );
                        if request_node_shutdown(&shutdown) {
                            lifecycle.send_replace(Lifecycle::Gone);
                        }
                        return;
                    }
                    tokio::select! {
                        r = gone_rx.changed() => if r.is_err() { return; },
                        _ = stop.changed() => return,
                    }
                }
            }));
        }

        // Start watching only after the listeners are set up and readiness is recorded.
        let failed_state = raft.failed();
        let watch_raft_failure = {
            let shutdown = shutdown.clone();
            let lifecycle = lifecycle_tx.clone();
            let local = local.clone();
            let mut failed = failed_state.clone();
            let mut stop = shutdown_rx.clone();
            async move {
                loop {
                    if *failed.borrow_and_update() {
                        tracing::error!("the raft core stopped; the daemon stops");
                        if request_node_shutdown(&shutdown) {
                            record_daemon_lifecycle(&local, types::event_type::DAEMON_FAILED);
                            lifecycle.send_replace(Lifecycle::Failed);
                        }
                        return;
                    }
                    tokio::select! {
                        r = failed.changed() => if r.is_err() { return; },
                        _ = stop.changed() => return,
                    }
                }
            }
        };

        let api_slot = leader::ApiSlot::default();
        if let Some(key) = &identity.keys.data_key {
            let resolver = Arc::new(scheduler::RuntimeResolver {
                rt,
                state: reader.clone(),
                data_key: key.clone(),
                ecr: mctx.ecr.clone(),
            });
            tasks.push(tokio::spawn(machine::reconciler::prepull(
                me,
                mctx.view.clone(),
                mctx.local.clone(),
                resolver,
                shutdown_rx.clone(),
            )));
            tasks.push(tokio::spawn(leader::run(
                cfg.clone(),
                raft.clone(),
                reader.clone(),
                swim.clone(),
                local.clone(),
                contact.clone(),
                metrics.clone(),
                api_slot.clone(),
                shutdown_rx.clone(),
            )));
        }
        #[cfg(target_env = "gnu")]
        tasks.push(tokio::spawn(trim::run(
            reader.changes(),
            node_cluster.view.subscribe(),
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
            enrol: None,
        };
        let _ = api_slot.set(api::in_process(ctx.clone()));
        tasks.extend(api::serve(ctx, shutdown_rx).await?);
        {
            let stopping = shutdown.borrow();
            let raft_failed = failed_state.borrow();
            if !*stopping && !*raft_failed {
                record_daemon_lifecycle(&local, types::event_type::DAEMON_READY);
            }
        }
        tasks.push(tokio::spawn(watch_raft_failure));
        tracing::info!(machine = %me, "daemon started");
        Ok(Node {
            cfg,
            local,
            cluster: Some(node_cluster),
            tasks,
            shutdown,
            lifecycle_tx,
            lifecycle,
        })
    }

    /// Resolves when the process must act: [`Lifecycle::Enrolled`] (restart the node) or
    /// [`Lifecycle::Gone`] (the node stopped itself). Pending while the node just runs.
    pub async fn wait_lifecycle(&mut self) -> Lifecycle {
        loop {
            let v = *self.lifecycle.borrow_and_update();
            if v != Lifecycle::Running {
                return v;
            }
            if self.lifecycle.changed().await.is_err() {
                std::future::pending::<()>().await;
            }
        }
    }

    /// Stops the tasks, closes the databases. Containers keep running.
    pub async fn shutdown(self) {
        let running = *self.lifecycle.borrow() == Lifecycle::Running;
        if request_node_shutdown(&self.shutdown) && running {
            record_daemon_lifecycle(&self.local, types::event_type::DAEMON_STOPPING);
        }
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
        drop(self.lifecycle_tx);
    }
}

/// Returns true for the path that first starts shutdown. The winner records the terminal
/// event, so a fatal Raft error followed by task cleanup doesn't record a second event.
fn request_node_shutdown(shutdown: &tokio::sync::watch::Sender<bool>) -> bool {
    shutdown.send_if_modified(|stopping| {
        if *stopping {
            return false;
        }
        *stopping = true;
        true
    })
}

fn record_daemon_lifecycle(local: &local::LocalHandle, event_type: &str) {
    let machine = local
        .get(cluster::keys::MACHINE_ID)
        .ok()
        .flatten()
        .and_then(|bytes| String::from_utf8(bytes).ok())
        .and_then(|id| id.parse::<types::MachineId>().ok())
        .map(|id| id.to_string());
    let log = events::EventLog {
        raft: None,
        state: None,
        local: local.clone(),
    };
    if let Err(e) = log.append_local(event_type, serde_json::json!({"machine": machine})) {
        tracing::warn!(
            event_type,
            code = e.code.as_str(),
            "could not record daemon lifecycle"
        );
    }
}

/// Serves DNS on the bridge gateway once it can be bound (the bridge may not exist yet),
/// relaying the states the machine side publishes on its [`net::dns::DnsHandle`].
async fn serve_dns(
    listen: SocketAddr,
    mut tables: tokio::sync::watch::Receiver<Arc<net::dns::DnsState>>,
    mut shutdown: tokio::sync::watch::Receiver<bool>,
) {
    let mut warned = false;
    let (server, task) = loop {
        match net::dns::serve(
            listen,
            net::dns::host_resolvers(listen.ip()),
            shutdown.clone(),
        )
        .await
        {
            Ok(s) => break s,
            Err(e) => {
                if !warned {
                    tracing::warn!(%listen, error = %e, "DNS not served yet; retrying");
                    warned = true;
                }
                tokio::select! {
                    _ = tokio::time::sleep(Duration::from_secs(5)) => {}
                    _ = shutdown.changed() => return,
                }
            }
        }
    };
    tracing::info!(%listen, "DNS serving");
    loop {
        let t = tables.borrow_and_update().clone();
        server.update_shared(t);
        tokio::select! {
            r = tables.changed() => if r.is_err() { break; },
            _ = shutdown.changed() => break,
        }
    }
    let _ = tokio::time::timeout(Duration::from_secs(5), task).await;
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

/// No migration (DECISIONS 22): an enrolled data directory of another format, nca 1.0.0's
/// (format 1, no mark) above all, is refused before anything in it is used. Workers hold no
/// cluster state, so `local.db`'s mark is what tells; on a controller `state.db` is checked
/// again when it is opened.
fn refuse_foreign_data_dir(cfg: &NodeConfig, local: &local::LocalHandle) -> Result<()> {
    if local.get(cluster::keys::MACHINE_ID)?.is_none() {
        return Ok(());
    }
    let found = match local.get(cluster::keys::DATA_FORMAT)? {
        None => 1,
        Some(raw) => std::str::from_utf8(&raw)
            .ok()
            .and_then(|s| s.trim().parse::<i64>().ok())
            .unwrap_or(0),
    };
    if found == state::STATE_FORMAT {
        return Ok(());
    }
    Err(Error::invalid(state::state_format_refusal(
        &format!("the data directory {}", cfg.data_dir.display()),
        found,
        "preserve the source directory and use the matching daemon or an offline converted copy",
    )))
}

/// `local.db`: every machine, never replicated. Owner: D (view cache, reports), A (identity),
/// F (daemon webhooks, deliveries).
pub mod local {
    use crate::Result;
    use std::collections::BTreeSet;
    use std::path::{Path, PathBuf};
    use std::sync::{Arc, Mutex};

    /// Opens a database of the data directory with [`crate::state::schema::PRAGMAS`].
    ///
    /// SQLite reads a WAL database only with its index in a `-shm` file of 32 KiB, which the
    /// last close deletes: on a full disk it cannot be made again, and the daemon could not
    /// start. Then the index is kept in memory (SQLite's `unix-excl`): no other process can
    /// open the database until this one ends, and what is stored can be read. All connections
    /// of this process to one database keep the index in the same place, because a mix would
    /// give up the lock that keeps other processes out.
    pub(crate) fn open_database(path: &Path) -> rusqlite::Result<rusqlite::Connection> {
        static IN_MEMORY: Mutex<BTreeSet<PathBuf>> = Mutex::new(BTreeSet::new());
        let mut in_memory = IN_MEMORY.lock().unwrap_or_else(|e| e.into_inner());
        if !in_memory.contains(path) {
            let conn = rusqlite::Connection::open(path)?;
            match conn.execute_batch(crate::state::schema::PRAGMAS) {
                Err(e)
                    if e.sqlite_extended_error_code()
                        == Some(rusqlite::ffi::SQLITE_IOERR_SHMSIZE) => {}
                result => return result.map(|()| conn),
            }
            tracing::warn!(path = %path.display(),
                "the disk is full: keeping the index of this database in memory");
            in_memory.insert(path.to_path_buf());
        }
        let flags = rusqlite::OpenFlags::default();
        let conn = rusqlite::Connection::open_with_flags_and_vfs(path, flags, c"unix-excl")?;
        conn.execute_batch(crate::state::schema::PRAGMAS)?;
        Ok(conn)
    }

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
            let conn = open_database(path)?;
            // Every table (identity, view, pending_report, ...) exists before any reader.
            conn.execute_batch(crate::state::schema::LOCAL_DB)?;
            if !conn.query_row(
                "SELECT EXISTS(SELECT 1 FROM pragma_table_info('pending_pod_start') WHERE name = 'started_at')",
                [],
                |r| r.get::<_, bool>(0),
            )? {
                conn.execute_batch("ALTER TABLE pending_pod_start ADD COLUMN started_at INTEGER")?;
            }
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
