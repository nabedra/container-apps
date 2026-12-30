//! Owner: E. Plan: Networking, Contracts (`trait HostNet`), Tests (live check step 3).
//!
//! [`LinuxNet`] implements [`crate::HostNet`]: the `nca` Docker bridge (via
//! `crate::docker::Docker::ensure_network`), the WireGuard device with one cryptographic
//! peer and one routed prefix per peer in the view ([`overlay`]), and the
//! nftables ruleset in the `inet` forward hook with `br_netfilter` ([`policy`]). [`dns`] is
//! the pod resolver on the bridge gateway. Also the pure functions that turn a view into
//! peers, policy and DNS records, so the machine side only feeds them. (1.2.3) [`meter`]:
//! the per-pod network byte counters, in a table of their own beside the policy.
//!
//! Links, routes and neighbours are changed over [`netlink`], rules through `nft` (the
//! library, not the program). Every name or address that reaches either is validated or typed first (R7).

pub mod dns;
pub(crate) mod egress;
pub mod meter;
pub mod netlink;
mod nft;
pub mod overlay;
pub mod policy;
pub(crate) mod ports;
pub(crate) mod sandboxes;
pub mod service;
pub(crate) mod wireguard;

use crate::types::*;
use crate::{Error, HostNet, Result};
use async_trait::async_trait;
use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::net::{IpAddr, Ipv4Addr, SocketAddr};
use std::sync::Arc;
use std::time::Duration;
use tokio::io::AsyncWriteExt;

/// Upper bound on one `ip`, `nft`, `modprobe` or `iptables` invocation, and on one
/// text handed to `libnftables`.
const COMMAND_TIMEOUT: Duration = Duration::from_secs(15);
/// At most this much of a failing command's stderr goes into an error message.
const STDERR_LIMIT: usize = 512;
/// `br_netfilter`'s knob: present once the module is loaded (or built in).
const BR_NETFILTER_KNOB: &str = "/proc/sys/net/bridge/bridge-nf-call-iptables";

/// (1.2.2) The programs the daemon runs, each with a harmless argument and its package. Not
/// here: `iptables` (the `DOCKER-USER` exception is best effort) and `modprobe` (the daemon
/// goes on when the module is already there).
const PROGRAMS: [(&str, &str, &str); 2] =
    [("nft", "--version", "nftables"), ("ip", "-V", "iproute2")];
/// The host check's temporary WireGuard link, removed again in every case.
const WG_PROBE_DEVICE: &str = "nca-wgprobe";
/// What the host check hands `nft --check`: the kernel validates it and commits nothing.
const INET_PROBE: &str =
    "table inet nca_check { chain forward { type filter hook forward priority 0; }; }\n";

pub struct LinuxNet {
    pub cfg: std::sync::Arc<crate::NodeConfig>,
    overlay_identity: tokio::sync::OnceCell<OverlayIdentity>,
    /// What this run wrote to or accepted from the WireGuard device (guarded by `HOST_LOCK`).
    overlay_memory: std::sync::Mutex<overlay::Memory>,
    /// What the last [`HostNet::ensure`] made sure of, while nothing went wrong since: the
    /// same again is not looked at until the periodic repair.
    ensured: std::sync::Mutex<Option<Ensured>>,
    /// Whether the kernel takes the pod interface guards, checked once.
    ports_supported: tokio::sync::OnceCell<bool>,
    /// The pod interfaces this run guarded ([`ports`]).
    port_memory: std::sync::Mutex<ports::Memory>,
    /// (1.2.3) This machine's block and the pod CIDR of the last policy applied: what the
    /// metering table is rendered from when a read finds it missing.
    meter_inputs: std::sync::Mutex<Option<(Ipv4Net, Ipv4Net)>>,
}

/// The bridge and the overlay device by their indexes (a device made again has a new one),
/// the block they carry and the peers they reach.
#[derive(Clone, PartialEq, Eq)]
struct Ensured {
    block: Ipv4Net,
    devices: [u32; 2],
    peers: Vec<PeerRoute>,
}

impl LinuxNet {
    pub fn new(cfg: std::sync::Arc<crate::NodeConfig>) -> Self {
        Self {
            cfg,
            overlay_identity: tokio::sync::OnceCell::new(),
            overlay_memory: std::sync::Mutex::new(overlay::Memory::default()),
            ensured: std::sync::Mutex::new(None),
            ports_supported: tokio::sync::OnceCell::new(),
            port_memory: std::sync::Mutex::new(ports::Memory::default()),
            meter_inputs: std::sync::Mutex::new(None),
        }
    }

    /// The indexes of the bridge and the overlay device, when both are there and up.
    async fn devices(&self) -> Result<Option<[u32; 2]>> {
        let names = [
            self.cfg.bridge_device.clone(),
            self.cfg.wireguard_device.clone(),
        ];
        netlink::blocking(move || {
            let mut socket = netlink::Socket::route()?;
            let mut indexes = [0; 2];
            for (name, index) in names.iter().zip(&mut indexes) {
                match socket.link(name)? {
                    Some(link) if link.up => *index = link.index,
                    _ => return Ok(None),
                }
            }
            Ok(Some(indexes))
        })
        .await
    }

    /// The overlay's peers and the routes to them, on devices that are there.
    async fn connect_peers(&self, block: Ipv4Net, peers: &[PeerRoute]) -> Result<()> {
        let identity = self.local_overlay_identity().await?;
        overlay::reconcile(&self.cfg, block, identity, peers, &self.overlay_memory).await?;
        self.set_ensured(self.devices().await?.map(|devices| Ensured {
            block,
            devices,
            peers: peers.to_vec(),
        }));
        Ok(())
    }

    fn set_ensured(&self, ensured: Option<Ensured>) {
        *self
            .ensured
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner) = ensured;
    }

    /// (1.2.3) Installs the metering table for `block` in `pod_cidr` where it is missing or
    /// was rendered from other inputs. Never removes a set element: counters survive.
    async fn ensure_meter(&self, block: Ipv4Net, pod_cidr: Ipv4Net) -> Result<()> {
        *self
            .meter_inputs
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner) = Some((block, pod_cidr));
        let _guard = METER_LOCK.lock().await;
        let (text, fingerprint) = meter::render(block, pod_cidr);
        if !installed_as(meter::TABLE, &fingerprint, None).await {
            nft::nft(&text).await?;
        }
        Ok(())
    }

    /// This machine's UDP listeners that pods must not reach: gossip (SWIM, on the `listen`
    /// port) and WireGuard.
    fn listener_ports(&self) -> [u16; 2] {
        [self.cfg.listen.port(), self.cfg.wireguard_port]
    }

    async fn local_overlay_identity(&self) -> Result<&OverlayIdentity> {
        self.overlay_identity
            .get_or_try_init(|| overlay::local_identity(&self.cfg))
            .await
    }

    /// The bridge network, forwarding, the WireGuard device and the Docker filter exception;
    /// the device's peers and routes are not touched.
    async fn ensure_bridge_and_device(&self, block: Ipv4Net) -> Result<()> {
        let cfg = &self.cfg;
        valid_ifname(&cfg.bridge_device)?;
        valid_docker_name(&cfg.bridge_network)?;
        if block.prefix_len() > 30 {
            return Err(Error::invalid(format!("block {block} is too small")));
        }
        overlay::check_config(cfg)?;
        // Docker's network is on a bridge that is ours: Docker leaves it alone when a
        // `docker network prune` removes the network, on which it sees no pod.
        ensure_bridge(cfg.bridge_device.clone(), block).await?;
        // The bridge network: Docker owns it (masquerading off, gateway `.1`).
        crate::docker::Docker::new(cfg.docker_socket.clone())
            .ensure_network(&cfg.bridge_network, &cfg.bridge_device, block)
            .await?;
        set_sysctl("/proc/sys/net/ipv4/ip_forward", "1").await?;
        let identity = self.local_overlay_identity().await?;
        overlay::ensure_device(cfg, identity).await?;
        allow_overlay_in_docker_filter(cfg).await;
        Ok(())
    }

    /// Puts Docker's network and the bridge back when they are gone, and the pods on the
    /// bridge. Without the network, Docker's firewall lets no pod reach another.
    async fn plug_in_again(&self) -> Result<()> {
        let inputs = *self
            .meter_inputs
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        let Some((block, _)) = inputs else {
            return Ok(());
        };
        let (network, bridge) = (&self.cfg.bridge_network, &self.cfg.bridge_device);
        let docker = crate::docker::Docker::new(self.cfg.docker_socket.clone());
        let there = tokio::fs::try_exists(format!("/sys/class/net/{bridge}")).await?
            && docker.has_network(network).await?;
        if !there {
            tracing::warn!("Docker's network {network} is gone; made again");
            let _guard = HOST_LOCK.lock().await;
            let before = self
                .ensured
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner)
                .take();
            self.ensure_bridge_and_device(block.trunc()).await?;
            // The routes to the other machines went with the bridge's address, their source.
            if let Some(before) = before {
                self.connect_peers(before.block, &before.peers).await?;
            }
        }
        for device in ports::unplugged().await {
            let set = argv(&["link", "set", "dev", &device, "master", bridge, "up"]);
            // One whose pod ended meanwhile is no error.
            let _ = run("ip", &set, None).await;
        }
        Ok(())
    }
}

/// Whether the kernel makes a WireGuard link and takes a key for it, with a throwaway key.
fn probe_wireguard() -> Result<()> {
    let mut socket = netlink::Socket::route()?;
    socket.delete_link(WG_PROBE_DEVICE)?;
    socket.create_wireguard(WG_PROBE_DEVICE).map_err(|e| {
        Error::unavailable(format!(
            "the kernel has no WireGuard support ({}): use a kernel with WireGuard built in or \
             as the module wireguard (Linux 5.6 or newer)",
            e.message
        ))
    })?;
    let keyed = wireguard::set_identity(WG_PROBE_DEVICE, &wireguard::Secret::generate(), 0);
    socket.delete_link(WG_PROBE_DEVICE)?;
    keyed.map_err(|e| {
        Error::unavailable(format!(
            "the kernel takes no WireGuard key on this host ({}): if a security profile \
             confines nca, let it change network settings (CAP_NET_ADMIN)",
            e.message
        ))
    })
}

const TABLES: &str = "list tables inet";

/// Whether the kernel holds `table inet TABLE` with exactly the rules of `fingerprint` (and,
/// with `absent`, does not hold that other table): then applying the same text again would
/// change nothing, and is skipped.
async fn installed_as(table: &str, fingerprint: &str, absent: Option<&str>) -> bool {
    let Ok(tables) = nft::nft(TABLES).await else {
        return false;
    };
    if !policy::lists_table(&tables, table)
        || absent.is_some_and(|t| policy::lists_table(&tables, t))
    {
        return false;
    }
    let listing = format!("list chain inet {table} {}", policy::FINGERPRINT_CHAIN);
    match nft::nft(&listing).await {
        Ok(text) => policy::installed_fingerprint(&text) == Some(fingerprint),
        Err(_) => false,
    }
}

/// Serialises updates to host network state.
static HOST_LOCK: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());
/// Authorization changes must not wait for Docker, ingress or the full route reconciliation.
static OVERLAY_AUTH_LOCK: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());
/// (1.2.3) Serialises writes to the metering table; reads take no lock.
static METER_LOCK: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());

/// (1.2.3) Whether `nft` answers and lists no `inet nca_meter` table.
async fn meter_missing() -> bool {
    nft::nft(TABLES)
        .await
        .is_ok_and(|tables| !policy::lists_table(&tables, meter::TABLE))
}

#[async_trait]
impl HostNet for LinuxNet {
    /// Each probe is bounded by [`COMMAND_TIMEOUT`] per command. A probe whose program is
    /// missing is skipped; the missing program is reported instead.
    async fn check_host(&self) -> Result<Vec<String>> {
        let mut missing = Vec::new();
        for (program, arg, package) in PROGRAMS {
            if let Err(e) = run(program, &argv(&[arg]), None).await
                && e.message.starts_with(&format!("{program}: cannot start"))
            {
                missing.push((program, package));
            }
        }
        let has = |program: &str| !missing.iter().any(|(m, _)| *m == program);
        netlink::blocking(probe_wireguard).await?;
        if !br_netfilter_loaded().await {
            return Err(Error::unavailable(format!(
                "the kernel module br_netfilter is not available ({BR_NETFILTER_KNOB} is \
                 missing after modprobe br_netfilter): install the kernel's extra modules \
                 (for example linux-modules-extra-$(uname -r)) or use a kernel with \
                 CONFIG_BRIDGE_NETFILTER"
            )));
        }
        if has("nft") {
            let check = argv(&["--check", "-f", "-"]);
            if let Err(e) = run("nft", &check, Some(INET_PROBE.as_bytes())).await {
                return Err(Error::unavailable(format!(
                    "the kernel's nftables has no inet family ({}): load it \
                     (modprobe nf_tables) or use a kernel with CONFIG_NF_TABLES_INET",
                    first_line(&e.message)
                )));
            }
        }
        Ok(missing
            .into_iter()
            .map(|(program, package)| {
                format!("the program {program} is missing: install the package {package}")
            })
            .collect())
    }

    async fn guard_startup(&self, block: Ipv4Net, pod_cidr: Option<Ipv4Net>) -> Result<()> {
        let _guard = HOST_LOCK.lock().await;
        let _auth = OVERLAY_AUTH_LOCK.lock().await;
        valid_ifname(&self.cfg.bridge_device)?;
        valid_ifname(&self.cfg.wireguard_device)?;
        // DECISIONS 50: tables an earlier run of the daemon installed stay as they are (the
        // feed and the authorization task replace them by the same rules once they run).
        let installed = nft::nft(TABLES).await?;
        let text = policy::render_startup_guards(
            &installed,
            block,
            pod_cidr,
            &self.cfg.bridge_device,
            &self.cfg.wireguard_device,
            self.listener_ports(),
        );
        if !text.is_empty() {
            nft::nft(&text).await?;
        }
        Ok(())
    }

    async fn prepare(&self, block: Ipv4Net) -> Result<()> {
        let _guard = HOST_LOCK.lock().await;
        self.ensure_bridge_and_device(block.trunc()).await
    }

    async fn ensure(&self, block: Ipv4Net, peers: &[PeerRoute]) -> Result<()> {
        let block = block.trunc();
        let _guard = HOST_LOCK.lock().await;
        let devices = self.devices().await?;
        let before = self
            .ensured
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .take()
            .filter(|ensured| ensured.block == block && Some(ensured.devices) == devices);
        if before
            .as_ref()
            .is_some_and(|ensured| ensured.peers == peers)
        {
            self.set_ensured(before);
            return Ok(());
        }
        if before.is_none() {
            self.ensure_bridge_and_device(block).await?;
        }
        self.connect_peers(block, peers).await
    }

    async fn repair_overlay(&self, block: Ipv4Net, peers: &[PeerRoute]) -> Result<()> {
        let _guard = HOST_LOCK.lock().await;
        // Whatever goes wrong here, the next view looks at everything again.
        self.set_ensured(None);
        let identity = self.local_overlay_identity().await?;
        overlay::ensure_device(&self.cfg, identity).await?;
        // Also on this periodic pass: a rule the operator adds after ours is put before it.
        allow_overlay_in_docker_filter(&self.cfg).await;
        self.connect_peers(block.trunc(), peers).await
    }

    async fn check_overlay(
        &self,
        block: Ipv4Net,
        peers: &[PeerRoute],
        unreachable: &BTreeSet<MachineId>,
    ) -> Result<()> {
        let _guard = HOST_LOCK.lock().await;
        let identity = self.local_overlay_identity().await?;
        overlay::check_sessions(
            &self.cfg,
            block.trunc(),
            identity,
            peers,
            unreachable,
            &self.overlay_memory,
        )
        .await
    }

    async fn apply_overlay_authorization(
        &self,
        prefixes: &[(Ipv4Net, bool)],
        worker_ms: u64,
        listeners: &[std::net::SocketAddrV4],
    ) -> Result<()> {
        let _guard = OVERLAY_AUTH_LOCK.lock().await;
        let dev = &self.cfg.wireguard_device;
        valid_ifname(dev)?;
        valid_ifname(&self.cfg.bridge_device)?;
        let (text, fingerprint) = policy::render_overlay_authorization(
            dev,
            &self.cfg.bridge_device,
            self.listener_ports(),
            prefixes,
            worker_ms,
            listeners,
        );
        // DECISIONS 50: the same set again (a restart, a view that did not change it) is
        // left as the kernel holds it.
        if !installed_as(policy::OVERLAY_AUTH_TABLE, &fingerprint, None).await {
            nft::nft(&text).await?;
        }
        Ok(())
    }

    async fn overlay_identity(&self) -> Result<Option<OverlayIdentity>> {
        Ok(Some(self.local_overlay_identity().await?.clone()))
    }

    async fn apply_policy(&self, rules: &PolicySet) -> Result<()> {
        self.apply_service_policy(rules, &service::Policy::default())
            .await
    }

    async fn apply_service_policy(
        &self,
        rules: &PolicySet,
        services: &service::Policy,
    ) -> Result<()> {
        let _guard = HOST_LOCK.lock().await;
        ensure_br_netfilter().await?;
        valid_ifname(&self.cfg.bridge_device)?;
        valid_ifname(&self.cfg.wireguard_device)?;
        // (1.2.3) The metering table sits beside the policy and is never replaced with it.
        // The policy does not depend on it, so its failure is only logged (and retried by
        // the next view and by the next read of the counters).
        if let Err(e) = self.ensure_meter(rules.block, rules.pod_cidr).await {
            tracing::warn!("network metering table not installed: {e}");
        }
        let (text, fingerprint) = policy::render_services(
            rules,
            &self.cfg.bridge_device,
            &self.cfg.wireguard_device,
            services,
        );
        // DECISIONS 50: a ruleset the kernel already holds (after a restart, or a view that
        // changed nothing the policy depends on) is not replaced.
        if !installed_as(policy::TABLE, &fingerprint, Some(policy::STARTUP_TABLE)).await {
            nft::nft(&text).await?;
        }
        Ok(())
    }

    async fn forget_pod_addresses(&self, addrs: &[Ipv4Addr]) -> Result<()> {
        valid_ifname(&self.cfg.bridge_device)?;
        let (bridge, addrs) = (self.cfg.bridge_device.clone(), addrs.to_vec());
        netlink::blocking(move || {
            let mut socket = netlink::Socket::route()?;
            // A bridge that is gone took its entries along.
            let Some(bridge) = socket.link(&bridge)? else {
                return Ok(());
            };
            for addr in addrs {
                socket.delete_neighbour(addr, bridge.index)?;
            }
            Ok(())
        })
        .await
    }

    async fn guard_pods(&self, pods: &[(ContainerId, Ipv4Addr)], started: bool) {
        if (started && pods.is_empty()) || valid_ifname(&self.cfg.bridge_device).is_err() {
            return;
        }
        if !started && let Err(e) = self.plug_in_again().await {
            tracing::warn!("the bridge of the pods could not be made again: {e}");
        }
        if !*self.ports_supported.get_or_init(ports::supported).await {
            return;
        }
        let result = ports::guard(&self.cfg, &self.port_memory, pods, started).await;
        ports::report(&self.port_memory, result);
    }

    /// One JSON listing of the table. A table found missing (deleted by hand) is put back from the
    /// last policy's inputs and reads as no counters.
    async fn read_meter(&self) -> Result<HashMap<Ipv4Addr, crate::machine::netmeter::NetCounters>> {
        match nft::json(&format!("list table inet {}", meter::TABLE)).await {
            Ok(text) => meter::parse(&text),
            Err(e) if meter_missing().await => {
                let inputs = *self
                    .meter_inputs
                    .lock()
                    .unwrap_or_else(std::sync::PoisonError::into_inner);
                if let Some((block, pod_cidr)) = inputs {
                    tracing::warn!("network metering table was missing ({e}); installed again");
                    self.ensure_meter(block, pod_cidr).await?;
                }
                Ok(HashMap::new())
            }
            Err(e) => Err(e),
        }
    }

    async fn forget_meter(&self, addr: Ipv4Addr) -> Result<()> {
        let _guard = METER_LOCK.lock().await;
        let text = meter::render_forget(addr);
        match nft::nft(&text).await {
            Ok(_) => Ok(()),
            // No table, no counters to end.
            Err(_) if meter_missing().await => Ok(()),
            Err(e) => Err(e),
        }
    }
}

// ───────────────────────────── view -> peers, policy, routes ─────────────────────────────

/// Peers this machine needs overlay entries for: machines hosting endpoints in the view, and
/// machines still running a withdrawn pod of a reached app (on an ingress machine: of any app)
/// until that pod is gone.
///
/// The view builder already restricts `view.peers` to machines whose pods this machine's
/// pods may reach (and that may reach them, for the reply path); this keeps that set,
/// drops ourselves and duplicates, and orders it.
pub fn peers_from_view(view: &View) -> Vec<PeerRoute> {
    let own = view.record.block.trunc();
    let mut out: BTreeMap<Ipv4Net, PeerRoute> = BTreeMap::new();
    for p in &view.peers {
        let pb = p.block.trunc();
        if p.machine == view.machine || pb == own {
            continue;
        }
        out.insert(
            pb,
            PeerRoute {
                block: pb,
                ..p.clone()
            },
        );
    }
    out.into_values().collect()
}

/// `"app"` or `"app/pod"` -> (app, pod).
fn selector(s: &str) -> Option<(&str, Option<&str>)> {
    let s = s.trim();
    match s.split_once('/') {
        Some((a, p)) if !a.is_empty() && !p.is_empty() && !p.contains('/') => Some((a, Some(p))),
        Some(_) => None,
        None if !s.is_empty() => Some((s, None)),
        None => None,
    }
}

#[derive(Default)]
struct AppAddresses<'a> {
    all: Vec<Ipv4Addr>,
    pods: HashMap<&'a str, Vec<Ipv4Addr>>,
}

type Addresses<'a> = BTreeMap<std::borrow::Cow<'a, str>, AppAddresses<'a>>;

/// Jobs share a storage scope, never a network identity. Only ordinary runs use
/// their job's declared grants. Infrastructure runs cannot inherit those grants.
pub(crate) fn network_owner(instance: &InstanceId) -> std::borrow::Cow<'_, str> {
    if instance.app == "_crons"
        && !crate::state::handlers::is_handler_run(instance)
        && let Some((job, _)) = instance.pod.split_once('.')
    {
        return format!("_job-{job}").into();
    }
    instance.app.as_str().into()
}

fn group_addresses(instances: HashMap<Ipv4Addr, &InstanceId>) -> Addresses<'_> {
    let mut groups = Addresses::new();
    for (ip, instance) in instances {
        let app = groups.entry(network_owner(instance)).or_default();
        app.all.push(ip);
        app.pods.entry(instance.pod.as_str()).or_default().push(ip);
    }
    for app in groups.values_mut() {
        for addresses in std::iter::once(&mut app.all).chain(app.pods.values_mut()) {
            addresses.sort_unstable();
            addresses.dedup();
        }
    }
    groups
}

fn pick<'a>(groups: &'a Addresses<'_>, selector: (&str, Option<&str>)) -> &'a [Ipv4Addr] {
    let Some(app) = groups.get(selector.0) else {
        return &[];
    };
    match selector.1 {
        Some(pod) => app.pods.get(pod).map_or(&[], Vec::as_slice),
        None => &app.all,
    }
}

/// This machine's pods by address: the active allocations placed here and the endpoints the
/// view lists here. The sources of the packet filter's rules and the pods the resolver
/// answers per asker are both this set, so names and traffic agree.
///
/// A surge has two copies with the same logical slot. Keyed by the address currently
/// assigned to each copy, both retain their outgoing grants. Stop intents must not inherit
/// the grants of a new source incarnation with the same name.
fn local_pods(view: &View) -> HashMap<Ipv4Addr, &InstanceId> {
    let block = view.record.block.trunc();
    let mut local = HashMap::new();
    for a in &view.allocations {
        if a.record.state == AllocationState::Active
            && a.record.machine == view.machine
            && block.contains(&a.record.ip)
        {
            local.insert(a.record.ip, &a.record.instance);
        }
    }
    for e in &view.endpoints {
        if e.machine == view.machine && block.contains(&e.ip) {
            local.insert(e.ip, &e.instance);
        }
    }
    local
}

/// The apps (lower case) whose `.internal` names each pod of this machine may resolve, by
/// the pod's address: its own app, and every app its workload has a connection to as
/// [`policy_from_view`] opens it (source to target, and target to source when
/// `bidirectional`). A job's runs use their job's `connects_to` and have no name of their
/// own; handler and infrastructure runs resolve no `.internal` name.
pub fn name_grants(view: &View) -> HashMap<Ipv4Addr, Arc<BTreeSet<String>>> {
    let local = local_pods(view);
    // (network owner, pod) -> names. Few groups per machine; a connection side naming a pod
    // (`app/pod`) grants that pod's addresses only, as the filter's `from` does.
    let mut groups: HashMap<std::borrow::Cow<'_, str>, Vec<(&str, BTreeSet<String>)>> =
        HashMap::new();
    for instance in local.values() {
        let owner = network_owner(instance);
        let pods = groups.entry(owner.clone()).or_default();
        if !pods.iter().any(|(pod, _)| *pod == instance.pod) {
            let mut names = BTreeSet::new();
            if !owner.starts_with('_') {
                names.insert(owner.to_ascii_lowercase());
            }
            pods.push((instance.pod.as_str(), names));
        }
    }
    let mut grant = |from: (&str, Option<&str>), to: &str| {
        for (pod, names) in groups.get_mut(from.0).into_iter().flatten() {
            if from.1.is_none_or(|p| p == *pod) {
                names.insert(to.to_ascii_lowercase());
            }
        }
    };
    for c in &view.connections {
        let (Some(src), Some(dst)) = (selector(&c.source), selector(&c.target)) else {
            continue;
        };
        grant(src, dst.0);
        if c.bidirectional {
            grant(dst, src.0);
        }
    }
    let shared: HashMap<(&str, &str), Arc<BTreeSet<String>>> = groups
        .iter()
        .flat_map(|(owner, pods)| {
            pods.iter()
                .map(|(pod, names)| ((owner.as_ref(), *pod), Arc::new(names.clone())))
        })
        .collect();
    local
        .into_iter()
        .filter_map(|(ip, instance)| {
            let owner = network_owner(instance);
            let names = shared.get(&(owner.as_ref(), instance.pod.as_str()))?;
            Some((ip, names.clone()))
        })
        .collect()
}

fn push_rule(
    rules: &mut Vec<PolicyRule>,
    id: u32,
    from: &[Ipv4Addr],
    to: &[Ipv4Addr],
    ports: &[u16],
    protocol: Protocol,
) {
    if from.is_empty() || to.is_empty() {
        return;
    }
    let ports: BTreeSet<u16> = ports.iter().copied().filter(|p| *p != 0).collect();
    let rule = PolicyRule {
        from: from.to_vec(),
        to: to.to_vec(),
        ports: ports.into_iter().collect(),
        protocol,
        id,
    };
    if !rules.contains(&rule) {
        rules.push(rule);
    }
}

/// The conntrack mark of a grant: 32-bit FNV-1a of its name, never 0 (0 is an unmarked flow).
fn grant_id(name: &str) -> u32 {
    let mut h: u32 = 0x811c_9dc5;
    for b in name.bytes() {
        h ^= u32::from(b);
        h = h.wrapping_mul(0x0100_0193);
    }
    h.max(1)
}

/// A route's `pod:port` target.
pub(crate) fn route_target(target: &str) -> Option<(&str, u16)> {
    target
        .rsplit_once(':')
        .and_then(|(p, port)| Some((p, port.parse::<u16>().ok()?)))
        .filter(|(p, port)| !p.is_empty() && *port != 0)
}

/// A deploy's main pod publishes exactly one port. Its older copies retain
/// their own published port. Other pods must explicitly publish the route's
/// target. A probe or metrics listener is never an alternative.
fn route_port(pod: &str, target: u16, ports: &[u16]) -> Option<u16> {
    match ports {
        [only] if pod == "main" && *only != 0 => Some(*only),
        _ => ports.contains(&target).then_some(target),
    }
}

/// The policy set for this machine: same-app allowed, cross-app only through `Connection`s.
///
/// Both ends decide. `allow` holds the new connections this machine's own pods may open
/// (`from` is local). `inbound` holds the new connections from other machines that its pods
/// may accept (`to` is local), from the same view: its endpoints list every pod of the apps
/// at either end of a connection of this machine's apps. A machine with a stale view keeps
/// its last rules, so neither end alone admits a flow the other's current view forbids.
///
/// Every rule carries the id of its grant, the mark of the flows it admits. `established`
/// lists each grant with every pod on its sides, the withdrawn local pods that still run
/// included: an established flow keeps passing while its grant exists and its ends are on
/// the grant's sides (or no longer named by the view, as a remote withdrawn pod is). A
/// withdrawn pod keeps the grants of its routes until it is gone, also when the routes went
/// before it (`apps.remove`), so a request a proxy sent it gets its answer.
pub fn policy_from_view(view: &View) -> PolicySet {
    let block = view.record.block.trunc();
    let local = local_pods(view);
    let mut all = local.clone();
    for e in &view.endpoints {
        all.insert(e.ip, &e.instance);
    }
    // Destinations of `inbound`: the local pods, and the withdrawn ones that still run. A
    // sender that has not loaded the withdrawal may still open a connection to one, and its
    // stop gate keeps it serving until then (decision 55).
    let mut served = local.clone();
    for a in &view.allocations {
        if a.record.machine == view.machine && block.contains(&a.record.ip) {
            served.entry(a.record.ip).or_insert(&a.record.instance);
        }
    }
    let mut every = all.clone();
    for (ip, instance) in &served {
        every.entry(*ip).or_insert(instance);
    }
    // Ingress proxies run on the host: a request to a pod on another machine leaves through
    // the overlay from the bridge gateway of the proxy's machine.
    let mut gateways: Vec<Ipv4Addr> = view
        .peers
        .iter()
        .filter(|p| p.machine != view.machine)
        .map(|p| gateway(p.block))
        .collect();
    gateways.sort_unstable();
    gateways.dedup();
    let mut known: Vec<Ipv4Addr> = every.keys().copied().chain(gateways.clone()).collect();
    let boxes = sandboxes::Projection::of(view);
    known.extend(boxes.grants.keys().copied());
    known.sort_unstable();
    known.dedup();
    let local = group_addresses(local);
    let all = group_addresses(all);
    let served = group_addresses(served);
    let every = group_addresses(every);

    let mut allow: Vec<PolicyRule> = Vec::new();
    let mut inbound: Vec<PolicyRule> = Vec::new();
    let mut established: Vec<PolicyRule> = Vec::new();

    // Same app: every protocol, every port. Jobs (including runs of the same
    // declaration) have no implicit peer access.
    for app in local.keys().filter(|name| !name.starts_with('_')) {
        let (id, from, to) = (
            grant_id(&format!("app {app}")),
            pick(&local, (app, None)),
            pick(&all, (app, None)),
        );
        push_rule(&mut allow, id, from, to, &[], Protocol::Tcp);
        push_rule(&mut allow, id, from, to, &[], Protocol::Udp);
    }
    for app in served.keys().filter(|name| !name.starts_with('_')) {
        let id = grant_id(&format!("app {app}"));
        let (from, to) = (pick(&all, (app, None)), pick(&served, (app, None)));
        push_rule(&mut inbound, id, from, to, &[], Protocol::Tcp);
        push_rule(&mut inbound, id, from, to, &[], Protocol::Udp);
        let pods = pick(&every, (app, None));
        push_rule(&mut established, id, pods, pods, &[], Protocol::Tcp);
    }

    // Connections: source may open to target; `bidirectional` also the other way. A
    // connection without `ports` opens each destination's own
    // declared `PodSpec.port` (its endpoint's ports) and nothing else: never `metrics_port`,
    // never an address whose endpoint declares no port (job and handler runs). A withdrawn
    // local pod has no endpoint: its allocation's spec declares its ports.
    let mut declared: HashMap<Ipv4Addr, &[u16]> = HashMap::new();
    for a in &view.allocations {
        if a.record.machine == view.machine && a.record.state != AllocationState::Active {
            declared.insert(a.record.ip, &a.pod.ports);
        }
    }
    for e in &view.endpoints {
        declared.insert(e.ip, &e.ports);
    }
    let open = |rules: &mut Vec<PolicyRule>,
                id: u32,
                from: &[Ipv4Addr],
                to: &[Ipv4Addr],
                ports: &[u16],
                protocol: Protocol| {
        if !ports.is_empty() {
            push_rule(rules, id, from, to, ports, protocol);
            return;
        }
        let mut by_ports: BTreeMap<Vec<u16>, Vec<Ipv4Addr>> = BTreeMap::new();
        for ip in to {
            let mut own: Vec<u16> = declared
                .get(ip)
                .map(|p| p.iter().copied().filter(|p| *p != 0).collect())
                .unwrap_or_default();
            if own.is_empty() {
                continue;
            }
            own.sort_unstable();
            own.dedup();
            by_ports.entry(own).or_default().push(*ip);
        }
        for (ports, to) in by_ports {
            push_rule(rules, id, from, &to, &ports, protocol);
        }
    };
    // Sandboxes are callers only. Never synthesize a pod or give one a
    // same-app rule. Both ends check the same grant and declared ports.
    for (ip, grant) in &boxes.grants {
        let caller = [*ip];
        for app in &grant.apps {
            let id = grant_id(&format!("sandbox {} {} {app}", grant.id, grant.incarnation));
            let main = (app.as_str(), Some("main"));
            if block.contains(ip) {
                open(
                    &mut allow,
                    id,
                    &caller,
                    pick(&all, main),
                    &[],
                    Protocol::Tcp,
                );
            } else {
                open(
                    &mut inbound,
                    id,
                    &caller,
                    pick(&served, main),
                    &[],
                    Protocol::Tcp,
                );
            }
            push_rule(
                &mut established,
                id,
                &caller,
                pick(&every, main),
                &[],
                Protocol::Tcp,
            );
        }
    }
    let services = service::services(view);
    for c in &view.connections {
        let (Some(src), Some(dst)) = (selector(&c.source), selector(&c.target)) else {
            tracing::warn!(source = %c.source, target = %c.target, "ignoring malformed connection");
            continue;
        };
        let back = c.bidirectional.then_some((dst, src));
        // A private relay comes over the overlay from the gateway of a
        // machine hosting a caller of this specific grant. Limit it to
        // primary ports, including a serving older generation's own port.
        if let Some(service) = services.get(&c.target)
            && service::permits(c, &c.source, &c.target, service.port)
            && !pick(&served, (dst.0, Some("main"))).is_empty()
        {
            let sources = pick(&all, src);
            let relays: Vec<_> = view
                .peers
                .iter()
                .filter(|peer| {
                    peer.machine != view.machine && sources.iter().any(|ip| peer.block.contains(ip))
                })
                .map(|peer| gateway(peer.block))
                .collect();
            let id = service::relay_mark(grant_id(&format!("private {} {}", c.source, c.target)));
            let destinations = pick(&served, (dst.0, Some("main")));
            open(&mut inbound, id, &relays, destinations, &[], Protocol::Tcp);
            push_rule(
                &mut established,
                id,
                &relays,
                destinations,
                &[],
                Protocol::Tcp,
            );
        }
        for (s, d) in std::iter::once((src, dst)).chain(back) {
            let id = grant_id(&format!("connection {s:?} {d:?} {:?}", c.protocol));
            let (ports, protocol) = (&c.ports, c.protocol);
            open(
                &mut allow,
                id,
                pick(&local, s),
                pick(&all, d),
                ports,
                protocol,
            );
            open(
                &mut inbound,
                id,
                pick(&all, s),
                pick(&served, d),
                ports,
                protocol,
            );
            push_rule(
                &mut established,
                id,
                pick(&every, s),
                pick(&every, d),
                &[],
                protocol,
            );
        }
    }

    // A peer's gateway may open connections to this machine's pods of a route, on the
    // route's port.
    for r in &view.routes {
        let app = r.app.as_deref().unwrap_or_default();
        if let Some((pod, port)) = route_target(&r.target) {
            let mut by_port: BTreeMap<u16, Vec<Ipv4Addr>> = BTreeMap::new();
            for ip in pick(&served, (app, Some(pod))) {
                if let Some(port) = declared.get(ip).and_then(|p| route_port(pod, port, p)) {
                    by_port.entry(port).or_default().push(*ip);
                }
            }
            for (port, to) in by_port {
                let old = grant_id(&format!("route {app} {pod} {port}"));
                let id = service::public_mark(old);
                push_rule(&mut inbound, id, &gateways, &to, &[port], Protocol::Tcp);
                push_rule(&mut established, id, &gateways, &to, &[], Protocol::Tcp);
                if old != id {
                    // A connection admitted before relay marks were reserved.
                    push_rule(&mut established, old, &gateways, &to, &[], Protocol::Tcp);
                }
            }
        }
    }
    // The same grants for each withdrawn pod here, whose route the view may no longer list. A
    // route targets a port its pod declares.
    for a in &view.allocations {
        let (r, to) = (&a.record, [a.record.ip]);
        if r.state == AllocationState::Active || r.machine != view.machine || !block.contains(&r.ip)
        {
            continue;
        }
        for port in &a.pod.ports {
            let old = grant_id(&format!(
                "route {} {} {port}",
                r.instance.app, r.instance.pod
            ));
            let id = service::public_mark(old);
            push_rule(&mut inbound, id, &gateways, &to, &[*port], Protocol::Tcp);
            push_rule(&mut established, id, &gateways, &to, &[], Protocol::Tcp);
            if old != id {
                push_rule(&mut established, old, &gateways, &to, &[], Protocol::Tcp);
            }
        }
    }

    // P8: handler runs on this machine may reach the instance metadata service.
    let mut imds: Vec<Ipv4Addr> = view
        .allocations
        .iter()
        .filter(|a| {
            a.record.machine == view.machine
                && block.contains(&a.record.ip)
                && crate::state::handlers::is_handler_run(&a.record.instance)
        })
        .map(|a| a.record.ip)
        .collect();
    imds.sort_unstable();
    imds.dedup();

    PolicySet {
        pod_cidr: view.settings.pod_cidr.trunc(),
        block,
        allow,
        imds,
        inbound,
        established,
        known,
    }
}

/// Ready upstreams for each route (ingress machines).
pub fn routes_from_view(view: &View) -> Vec<ResolvedRoute> {
    // (1.2.1) The stored certificates the view carries, in the shape `select` takes; the
    // fields the view leaves out are empty.
    let stored: Vec<CertificateMeta> = view
        .certificates
        .iter()
        .map(|c| CertificateMeta {
            id: c.id.clone(),
            domains: c.domains.clone(),
            issuer: String::new(),
            key_type: String::new(),
            not_before: 0,
            not_after: c.not_after,
            created_at: 0,
        })
        .collect();
    let automatic = crate::machine::certificates::automatic_of(view);
    let mut out = Vec::new();
    for r in &view.routes {
        let Some(app) = r.app.as_deref().filter(|a| !a.is_empty()) else {
            tracing::warn!(route = %r.name, "route without an app; skipped");
            continue;
        };
        let Some((pod, port)) = route_target(&r.target) else {
            tracing::warn!(route = %r.name, target = %r.target, "route target is not pod:port; skipped");
            continue;
        };
        let of_pod = || {
            let mine = |e: &&Endpoint| e.instance.app == app && e.instance.pod == pod;
            view.endpoints.iter().filter(mine)
        };
        let addresses = |on_trial: Option<&OnTrial>| {
            let mut out: Vec<SocketAddr> = of_pod()
                .filter(|e| e.trial.as_ref() == on_trial && (e.ready || on_trial.is_some()))
                .filter_map(|e| {
                    Some(SocketAddr::new(
                        IpAddr::V4(e.ip),
                        route_port(pod, port, &e.ports)?,
                    ))
                })
                .collect();
            out.sort();
            out.dedup();
            out
        };
        let mut upstreams = addresses(None);
        let mut trial = of_pod()
            .find_map(|e| e.trial.as_ref())
            .map(|t| (t.clone(), addresses(Some(t))))
            // (1.2.12) A rollout with steps is one before a pod of it is ready, too.
            .or_else(|| {
                Some((
                    crate::machine::view::rollout_of(view, app, pod)?,
                    Vec::new(),
                ))
            });
        let judged = |(t, _): &(OnTrial, _)| t.steps.is_some() || t.in_place;
        if upstreams.is_empty() && !trial.as_ref().is_some_and(judged) {
            // Nobody to turn back to.
            upstreams = trial.take().map(|(_, pods)| pods).unwrap_or_default();
        }
        let domain = r.domain.trim().trim_end_matches('.').to_ascii_lowercase();
        // An uploaded certificate that covers the domain (`https=True` only), else the automatic
        // one of the cluster. The voter names an automatic one only where no uploaded one covers.
        let certificate = (r.https == Https::Bool(true) && !domain.is_empty())
            .then(|| crate::certificates::select::select(&domain, &stored))
            .flatten()
            .map(|c| c.id.clone())
            .or_else(|| {
                (r.https != Https::Bool(false))
                    .then(|| crate::machine::certificates::automatic_id(&automatic, &domain))
                    .flatten()
            });
        out.push(ResolvedRoute {
            app: app.to_string(),
            name: r.name.clone(),
            domain,
            path: if r.path.is_empty() {
                "/".into()
            } else {
                r.path.clone()
            },
            https: r.https,
            upstreams,
            trial,
            certificate,
            until: crate::machine::view::app_runtime(view, app).and_then(|run| run.expires_at),
        });
    }
    out.sort_by(|a, b| {
        (&a.domain, &a.path, &a.app, &a.name).cmp(&(&b.domain, &b.path, &b.app, &b.name))
    });
    out
}

/// The bridge gateway, where DNS listens: the block's first host address (`.1`).
pub fn gateway(block: Ipv4Net) -> Ipv4Addr {
    let n = u32::from(block.trunc().network());
    Ipv4Addr::from(n.wrapping_add(1))
}

// ───────────────────────────── host helpers ─────────────────────────────

/// Linux interface names: 1..=15 bytes of `[A-Za-z0-9_.-]`, not starting with `-`.
pub(crate) fn valid_ifname(s: &str) -> Result<()> {
    let ok = !s.is_empty()
        && s.len() <= 15
        && !s.starts_with('-')
        && s != "."
        && s != ".."
        && s.bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-' || b == b'.');
    if ok {
        Ok(())
    } else {
        Err(Error::invalid(format!("bad interface name {s:?}")))
    }
}

fn valid_docker_name(s: &str) -> Result<()> {
    let ok = !s.is_empty()
        && s.len() <= 64
        && s.bytes().next().is_some_and(|b| b.is_ascii_alphanumeric())
        && s.bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-' || b == b'.');
    if ok {
        Ok(())
    } else {
        Err(Error::invalid(format!("bad network name {s:?}")))
    }
}

/// Runs `program args` without a shell, with a timeout, optional stdin. Returns stdout.
pub(crate) async fn run(program: &str, args: &[String], stdin: Option<&[u8]>) -> Result<String> {
    let mut cmd = tokio::process::Command::new(program);
    cmd.args(args)
        .stdin(if stdin.is_some() {
            std::process::Stdio::piped()
        } else {
            std::process::Stdio::null()
        })
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .kill_on_drop(true);
    let fut = async {
        let mut child = cmd
            .spawn()
            .map_err(|e| Error::unavailable(format!("{program}: cannot start: {e}")))?;
        let mut written = Ok(());
        if let (Some(input), Some(mut pipe)) = (stdin, child.stdin.take()) {
            written = pipe.write_all(input).await;
            pipe.shutdown().await.ok();
            drop(pipe);
        }
        let out = child
            .wait_with_output()
            .await
            .map_err(|e| Error::unavailable(format!("{program}: {e}")))?;
        // A program that failed before it read its input says why on stderr: that counts,
        // not the broken pipe.
        match written {
            Err(e) if out.status.success() => {
                Err(Error::unavailable(format!("{program}: stdin: {e}")))
            }
            _ => Ok(out),
        }
    };
    let out = tokio::time::timeout(COMMAND_TIMEOUT, fut)
        .await
        .map_err(|_| Error::unavailable(format!("{program}: timed out")))??;
    if out.status.success() {
        Ok(String::from_utf8_lossy(&out.stdout).into_owned())
    } else {
        let mut err = String::from_utf8_lossy(&out.stderr).trim().to_string();
        if err.len() > STDERR_LIMIT {
            let mut cut = STDERR_LIMIT;
            while !err.is_char_boundary(cut) {
                cut -= 1;
            }
            err.truncate(cut);
        }
        Err(Error::unavailable(format!(
            "{program} {}: exit {}: {err}",
            args.first().map(String::as_str).unwrap_or(""),
            out.status
                .code()
                .map_or("signal".to_string(), |c| c.to_string()),
        )))
    }
}

/// A failing command's message up to its first line break, so a refusal stays one line.
fn first_line(message: &str) -> &str {
    message.lines().next().unwrap_or_default()
}

pub(crate) fn argv(parts: &[&str]) -> Vec<String> {
    parts.iter().map(|s| s.to_string()).collect()
}

/// The bridge of the pods with the gateway's address, when there is none.
async fn ensure_bridge(name: String, block: Ipv4Net) -> Result<()> {
    let gateway = block
        .hosts()
        .next()
        .ok_or_else(|| Error::invalid(format!("block {block} has no host address")))?;
    netlink::blocking(move || {
        let mut socket = netlink::Socket::route()?;
        if socket.link(&name)?.is_some() {
            return Ok(());
        }
        // The same for the same block, so pods that outlive a bridge find the next one.
        let [a, b, c, d] = gateway.octets();
        socket.create_bridge(&name, [0x02, 0x42, a, b, c, d], overlay::MTU)?;
        let address = Ipv4Net::new(gateway, block.prefix_len()).map_err(Error::internal)?;
        let link = socket.link(&name)?;
        let link = link.ok_or_else(|| Error::unavailable(format!("bridge {name} is gone")))?;
        socket.add_address(link.index, address)
    })
    .await
}

async fn set_sysctl(path: &str, value: &str) -> Result<()> {
    match tokio::fs::read_to_string(path).await {
        Ok(v) if v.trim() == value => Ok(()),
        _ => tokio::fs::write(path, value)
            .await
            .map_err(|e| Error::unavailable(format!("cannot set {path}: {e}"))),
    }
}

/// Loads `br_netfilter` so bridged pod-to-pod traffic on this machine passes the `inet`
/// forward hook. Without it same-machine cross-app traffic would bypass the policy (G13),
/// so its absence is an error.
async fn ensure_br_netfilter() -> Result<()> {
    if !br_netfilter_loaded().await {
        return Err(Error::unavailable(
            "br_netfilter is not available: pod policy cannot be enforced",
        ));
    }
    set_sysctl(BR_NETFILTER_KNOB, "1").await
}

/// Whether `br_netfilter` is there, after `modprobe br_netfilter` where it was not.
async fn br_netfilter_loaded() -> bool {
    if tokio::fs::metadata(BR_NETFILTER_KNOB).await.is_err()
        && let Err(e) = run("modprobe", &argv(&["br_netfilter"]), None).await
    {
        tracing::debug!(error = %e, "modprobe br_netfilter failed");
    }
    tokio::fs::metadata(BR_NETFILTER_KNOB).await.is_ok()
}

/// Docker's chain for the operator's own `FORWARD` rules, and for our one exception.
const DOCKER_USER: &str = "DOCKER-USER";
/// The comment that tells our rule there from the operator's. A rule without it is theirs,
/// whatever it says: the documentation tells them to add the same accept before a rule that
/// drops everything.
const DOCKER_USER_MARK: &str = "nca-overlay";
/// Set while a `DOCKER-USER` failure has been logged: a failure that persists warns once.
static DOCKER_USER_WARNED: std::sync::atomic::AtomicBool =
    std::sync::atomic::AtomicBool::new(false);

/// Docker's own iptables `FORWARD` chain drops new connections into a bridge network that
/// arrive from another interface. `DOCKER-USER` is Docker's documented hook for exceptions:
/// accept traffic from the overlay into the pod bridge there; our `inet nca` table still
/// decides (a packet must pass every base chain). The chain also holds the operator's rules:
/// ours stays after all of them ([`docker_user_plan`]), so a packet they drop stays dropped.
/// Runs on every new view and every overlay repair pass. Best effort: without Docker's
/// iptables integration there is nothing to open.
async fn allow_overlay_in_docker_filter(cfg: &crate::NodeConfig) {
    let spec = docker_user_spec(cfg);
    let result = async {
        let listing = docker_user(&["-S"], "").await?;
        let own = format!("-A {DOCKER_USER} {spec}");
        let (insert, deletes) = docker_user_plan(&listing, &own);
        // The new copy first, then the earlier ones: overlay traffic is never without it.
        if let Some(at) = insert {
            docker_user(&["-I", &at.to_string()], &spec).await?;
        }
        for _ in 0..deletes {
            docker_user(&["-D"], &spec).await?;
        }
        Ok::<_, Error>(())
    }
    .await;
    use std::sync::atomic::Ordering::Relaxed;
    match result {
        Ok(()) => DOCKER_USER_WARNED.store(false, Relaxed),
        Err(e) if DOCKER_USER_WARNED.swap(true, Relaxed) => {
            tracing::debug!(error = %e, "cannot open DOCKER-USER for overlay traffic");
        }
        Err(e) => tracing::warn!(error = %e, "cannot open DOCKER-USER for overlay traffic"),
    }
}

/// Identify the overlay rule explicitly so operator rules are never modified.
fn docker_user_spec(cfg: &crate::NodeConfig) -> String {
    format!(
        "-i {} -o {} -m comment --comment {DOCKER_USER_MARK} -j ACCEPT",
        cfg.wireguard_device, cfg.bridge_device
    )
}

/// `iptables OPERATION DOCKER-USER [NUMBER] SPEC`; the answer without the quotes that some
/// versions put around a comment.
async fn docker_user(operation: &[&str], spec: &str) -> Result<String> {
    let mut args = argv(&["-w", "5", operation[0], DOCKER_USER]);
    args.extend(argv(&operation[1..]));
    args.extend(spec.split_whitespace().map(String::from));
    Ok(run("iptables", &args, None).await?.replace('"', ""))
}

/// Remove only overlay rules carrying the nca marker.
pub(crate) async fn remove_docker_user_rule(cfg: &crate::NodeConfig) -> usize {
    let spec = docker_user_spec(cfg);
    let mut removed = 0;
    while removed < 16 && docker_user(&["-D"], &spec).await.is_ok() {
        removed += 1;
    }
    removed
}

/// The rules of the `DOCKER-USER` `listing` up to its first bare `-j RETURN`: those a packet
/// can reach.
fn docker_user_rules(listing: &str) -> Vec<&str> {
    let bare_return = format!("-A {DOCKER_USER} -j RETURN");
    listing
        .lines()
        .map(str::trim_end)
        .filter(|l| l.starts_with("-A "))
        .take_while(|l| *l != bare_return)
        .collect()
}

/// Where our rule `own` (as `iptables -S` prints it) belongs in the `DOCKER-USER` `listing`:
/// once, after every other rule, directly before the chain's first bare `-j RETURN` (Docker
/// up to 27 ends the chain with one) or last. Returns the rule number at which to insert a
/// new copy (`None`: the rule right before that point is already `own`) and how many copies
/// to delete after that. Each delete is by spec, so it removes the earliest copy and never
/// another line. A copy after the bare `RETURN` is never reached and is left to leave/purge.
fn docker_user_plan(listing: &str, own: &str) -> (Option<usize>, usize) {
    let rules = docker_user_rules(listing);
    let end = rules.len();
    let copies = rules.iter().filter(|r| **r == own).count();
    if end > 0 && rules[end - 1] == own {
        (None, copies - 1)
    } else {
        (Some(end + 1), copies)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Our rule goes after every operator rule and before the first bare `RETURN`, is moved
    /// (insert, then delete the old copy) when an operator rule follows it, is left alone in
    /// place, and loses its duplicates.
    #[test]
    fn docker_user_rule_follows_operator_rules() {
        const OWN: &str = "-A DOCKER-USER -i nca-wg -o nca0 -j ACCEPT";
        const DROP: &str = "-A DOCKER-USER -i nca-wg -o nca0 -p tcp --dport 8081 -j DROP";
        const RET: &str = "-A DOCKER-USER -j RETURN";
        let plan = |rules: &[&str]| {
            let listing = std::iter::once("-N DOCKER-USER")
                .chain(rules.iter().copied())
                .collect::<Vec<_>>()
                .join("\n");
            docker_user_plan(&listing, OWN)
        };
        // Docker 28 and later: an empty chain; Docker up to 27: a bare RETURN at the end.
        assert_eq!(plan(&[]), (Some(1), 0));
        assert_eq!(plan(&[RET]), (Some(1), 0));
        assert_eq!(plan(&[DROP]), (Some(2), 0));
        assert_eq!(plan(&[DROP, RET]), (Some(2), 0));
        // In place: nothing is written.
        assert_eq!(plan(&[DROP, OWN]), (None, 0));
        assert_eq!(plan(&[DROP, OWN, RET]), (None, 0));
        // An operator rule after ours (also the place an older nca put it): moved.
        assert_eq!(plan(&[OWN, DROP, RET]), (Some(3), 1));
        assert_eq!(plan(&[OWN, DROP]), (Some(3), 1));
        // Duplicates are reduced to one.
        assert_eq!(plan(&[OWN, OWN, RET]), (None, 1));
        assert_eq!(plan(&[OWN, DROP, OWN, OWN]), (None, 2));
        assert_eq!(plan(&[OWN, OWN, DROP, RET]), (Some(4), 2));
        // A line that is not exactly ours is the operator's; a copy after RETURN is not counted.
        let similar = "-A DOCKER-USER -i nca-wg -o nca0 -m comment --comment x -j ACCEPT";
        assert_eq!(plan(&[OWN, similar]), (Some(3), 1));
        assert_eq!(plan(&[DROP, RET, OWN]), (Some(2), 0));
        assert_eq!(plan(&[DROP, RET, DROP, RET]), (Some(2), 0));
    }
}
