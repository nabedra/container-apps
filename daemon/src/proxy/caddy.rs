//! The ingress of 1.0.0 to 1.2.5. A machine that was on one of them has it until it moved to the
//! ingress of nca (`super::takeover`).
//!
//! Owner: E. Plan: Networking ("Caddy runs with host networking on machines labelled
//! ingress=true"), Contracts (`trait Proxy`), live check step 4.
//!
//! [`Caddy`] implements [`crate::Proxy`] with two stock containers on the host network:
//!
//! - Caddy (`nca-caddy`, data in `/var/lib/nca/caddy/`) serves the routes. The daemon posts
//!   the full JSON config to `127.0.0.1:2019/load` with `hyper` over TCP; Caddy skips a
//!   `/load` whose config is unchanged, so posting the same set is cheap.
//! - CoreDNS (`nca-caddy-dns`, listening on the admin address's IP, port [`RESOLVER_PORT`])
//!   answers Caddy's lookups of each route's ready pods from a hosts file the daemon writes
//!   (`/var/lib/nca/caddy/upstreams/hosts`).
//!
//! Why two: every `/load` that changes Caddy's config stops the old servers with Go's
//! `http.Server.Shutdown`, which drops a request it reads while shutting down (DECISIONS 50: an
//! ingress reload never drops a request). So the config depends on the routes alone: each
//! reverse proxy finds its pods with Caddy's dynamic `a` upstream source (looked up through
//! CoreDNS, cached and refreshed every [`refresh`]), and a change of endpoints (a rollout, a
//! scale, a drain) only rewrites the hosts file. CoreDNS keeps answering the last file while
//! the daemon is down or starting, so the data plane does not depend on the daemon process.
//!
//! [`Proxy::load`] returns once CoreDNS answers the new file: a route that had no pod reaches its
//! first one from then on. The proxy sends new connections to exactly the pods it was given one
//! full Caddy refresh later, at [`Proxy::settled_at`]; a caller that waits for that before it
//! reports a view as loaded tells the truth (DECISIONS 55).
//! The one exception only removes pods: [`Proxy::leave_out`] keeps the pods of machines this
//! machine cannot reach out of the file, for each route that keeps another pod
//! (`machine::reach`).
//!
//! The config has two servers: `nca_http` on :80 (plain-HTTP routes, redirects to HTTPS for
//! the rest, and the ACME HTTP-01 challenges Caddy answers there itself) and `nca_https` on
//! :443. `Route.https = true` gets a certificate from ACME, `"internal"` from Caddy's local
//! CA.
//!
//! A pod that a connection or a request just failed on is passed over for [`FAIL_DURATION`]
//! while the route has another pod ([`proxy_route`]).
//!
//! (1.2.2) Every route has an error route: a request its proxy answers `503` (the route has
//! no ready pod) asks this machine's wake listener (`machine::wake`) first, and is proxied to
//! the pod once the listener says one is ready. Such a route has the address [`ABSENT`] in the
//! hosts file, so that requests to it do not slow the other routes down. Caddy counts requests
//! per host, which the daemon reads to know when each app last had a request
//! (`machine::route_activity`).

use super::LoadedCertificate;
use crate::types::*;
use crate::{Error, Proxy, Result};
use async_trait::async_trait;
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};
use std::net::{IpAddr, Ipv4Addr, Ipv6Addr, SocketAddr};
use std::path::Path;
use std::sync::Arc;
use std::time::Duration;
use tokio::time::Instant;

/// The Caddy image, pinned by tag. Changing it recreates the container.
///
/// 2.11.2 is the first version that remembers the failures of a dynamic upstream between tries
/// and requests ([`proxy_route`] needs it), and the first that keeps a request's body for the
/// next try when a connection fails. From 2.11.4 on, Caddy drops every request header with an
/// underscore in its name, and from 2.11.6 on it cuts a body that pauses for a minute: read both
/// against the apps behind the ingress before going further.
pub const CADDY_IMAGE: &str = "caddy:2.11.3";
/// The container's name; it carries label `nca.op = proxy` and no allocation.
pub const CONTAINER_NAME: &str = "nca-caddy";
/// Label value of `nca.op` on the Caddy container.
pub const OP_PROXY: &str = "proxy";
/// Label recording which image (and, for the resolver, which config) a container was created
/// from.
pub const IMAGE_LABEL: &str = "nca.proxy.image";

/// The resolver that answers Caddy's upstream lookups, pinned by tag (stock CoreDNS, `hosts`
/// plugin). Changing it recreates the container.
pub const RESOLVER_IMAGE: &str = "coredns/coredns:1.13.1";
pub(super) const IMAGES: [&str; 2] = [CADDY_IMAGE, RESOLVER_IMAGE];
/// The resolver container's name; it carries label `nca.op = proxy-dns` and no allocation.
pub const RESOLVER_CONTAINER: &str = "nca-caddy-dns";
/// Label value of `nca.op` on the resolver container (not `proxy`: [`Caddy::ensure_running`]
/// removes every `proxy` container but Caddy's).
pub const OP_PROXY_RESOLVER: &str = "proxy-dns";
/// The resolver listens on the IP of the Caddy admin address, this port (UDP and TCP).
pub const RESOLVER_PORT: u16 = 2053;
/// The zone of the names Caddy looks up; the resolver answers nothing else.
pub const UPSTREAM_ZONE: &str = "upstreams.nca";

/// How long Caddy uses a lookup before it asks again (`AUpstreams.Refresh`; Caddy looks up again
/// on the first request after it, so an idle route costs nothing). Caddy makes its lookups one at
/// a time and every request to any route waits for the running one, so the time grows with the
/// routes: at most about 500 lookups a second up to 250 routes, and [`REFRESH_MAX`] from there.
/// A lookup takes longer the more pods it answers, so a route of more than [`MANY_PODS`] has
/// [`REFRESH_MAX`] too. Each lookup over TCP leaves a socket in TIME_WAIT for a minute: `tcp`
/// routes make at most 200 a second, 12,000 sockets, up to 100 such routes.
fn refresh(routes: usize, tcp: usize, most_pods: usize) -> Duration {
    if most_pods > MANY_PODS {
        return REFRESH_MAX;
    }
    let ms = (2 * routes).max(5 * tcp) as u64;
    Duration::from_millis(ms).clamp(REFRESH_MIN, REFRESH_MAX)
}
const MANY_PODS: usize = 250;
const REFRESH_MIN: Duration = Duration::from_millis(50);
/// Also what every config had before 1.2.5.
const REFRESH_MAX: Duration = Duration::from_millis(500);
/// The pods that fit one DNS answer over UDP; a route with more is looked up over TCP.
const UDP_PODS: usize = 74;
/// The pods that fit one answer over TCP (64 KiB).
const TCP_PODS: usize = 4_093;
/// How often CoreDNS checks the hosts file for a change (`hosts` plugin `reload`; a stat).
const RESOLVER_RELOAD: Duration = Duration::from_millis(100);
/// Added to [`refresh`] for a lookup Caddy had in flight when the resolver changed its answer.
const REFRESH_MARGIN: Duration = Duration::from_millis(100);
/// How long requests that began under one config go on making lookups after the next is loaded:
/// one that waits for a pod to wake does for [`WAKE_RESPONSE_TIMEOUT`] and [`WOKEN_TRY_DURATION`].
const OLD_REQUESTS: Duration = Duration::from_secs(60);
/// How long a load waits for a (re)started resolver to serve the current file.
const RESOLVER_WAIT: Duration = Duration::from_secs(15);
const RESOLVER_QUERY_TIMEOUT: Duration = Duration::from_millis(250);
/// A file the resolver answers, but not yet with its serial, after this long is written again
/// (a change of the same size within the file system's timestamp granularity is not seen).
const RESOLVER_REWRITE_AFTER: Duration = Duration::from_secs(1);
/// The directory under `caddy_dir()` that holds the resolver's Corefile and hosts file.
const UPSTREAMS_DIR: &str = "upstreams";
const HOSTS_FILE: &str = "hosts";
const COREFILE: &str = "Corefile";
/// Where the resolver container sees [`UPSTREAMS_DIR`] (read only).
const RESOLVER_MOUNT: &str = "/etc/nca-upstreams";
/// The address of a name with no ready pod, in this hosts file only (`<app>.internal` never
/// answers it). Caddy remembers an address for [`refresh`], but not a failed lookup: without this,
/// every request to such a route makes five lookups, and the requests to all routes wait for them.
///
/// Nothing can answer there: the kernel refuses a TCP connection to the broadcast address
/// (`ENETUNREACH`) before it sends a packet, whatever listens on this machine or its network.
/// Caddy's proxy then fails with [`ABSENT_ERROR`], which only a config made by [`handle_absent`]
/// takes for "no pod", so the file has it only while Caddy has such a config
/// ([`Lookups::absent_from`]).
const ABSENT: Ipv4Addr = Ipv4Addr::BROADCAST;
/// Go's error for a connection to [`ABSENT`], and to no other address.
const ABSENT_ERROR: &str = r"^dial tcp 255\.255\.255\.255:";
const HOSTS_HEADER: &str =
    "# Written by nca: the ready pods of each ingress route, for the proxy's resolver.\n";

/// (1.2.1) The directory under `caddy_dir()` holding one `<id>/` directory per stored
/// certificate in use (`fullchain.pem` 0644, `key.pem` 0600, the directories 0700).
const CERTS_DIR: &str = "certs";
/// Where the Caddy container sees [`CERTS_DIR`] (read only).
const CERTS_MOUNT: &str = "/certs";
const CHAIN_FILE: &str = "fullchain.pem";
const KEY_FILE: &str = "key.pem";

const LOAD_TIMEOUT: Duration = Duration::from_secs(10);
/// Attempts of one `load` while Caddy is still starting.
const LOAD_ATTEMPTS: u32 = 5;
const LOAD_RETRY: Duration = Duration::from_secs(1);
/// How long Caddy waits for an upstream's TCP handshake before it tries another upstream.
const UPSTREAM_DIAL_TIMEOUT: &str = "1s";
/// How long a pod is passed over after a connection or a request to it failed. It covers the
/// time until the pods of a machine that died leave the resolver's answer (about 3.6 s,
/// `machine::reach`).
const FAIL_DURATION: &str = "10s";

pub struct Caddy {
    pub cfg: Arc<crate::NodeConfig>,
    pub runtime: Arc<dyn crate::ContainerRuntime>,
    /// What the hosts file is made of. Held while it is written and until the resolver
    /// serves it, so a load and a [`Proxy::leave_out`] never interleave.
    hosts: tokio::sync::Mutex<HostsInputs>,
    lookups: std::sync::Mutex<Lookups>,
}

/// What Caddy may still use of the lookups it made.
struct Lookups {
    /// The refresh time of the last config made, and whether Caddy is known to have taken it.
    refresh: Duration,
    loaded: bool,
    /// The longest time Caddy may use a lookup. Its cache outlives a config, and a lookup keeps
    /// the refresh time of the config of the request that made it.
    longest: Duration,
    /// When `longest` is down to `refresh`.
    shorter_at: Option<Instant>,
    /// The hosts file was changed, and the resolver was not seen answering it yet.
    changed: bool,
    /// The resolver was seen by this process, answering the pods that the hosts file lists.
    seen: bool,
    /// When the last lookup made before the resolver answered the current file is out of use.
    settled: Instant,
    /// The number of routes in the last config made.
    routes: usize,
    /// The upstream names in it that are looked up over TCP.
    tcp: BTreeSet<String>,
    /// The config found at the start of this process, while it is what [`render`] makes of the
    /// routes: posting it again would stop the proxy's servers for nothing.
    found: Option<Value>,
    asked: bool,
    /// From when on the hosts file may name [`ABSENT`]: Caddy has a config that handles it, now
    /// and after a restart, and no request that began under an earlier one is left.
    absent_from: Option<Instant>,
}

impl Lookups {
    fn longest(&mut self) -> Duration {
        if self.shorter_at.is_some_and(|at| at <= Instant::now()) {
            self.shorter_at = None;
            self.longest = self.refresh;
        }
        self.longest
    }

    /// A config with `refresh` is about to be posted: Caddy may take it even if the post fails.
    fn posting(&mut self, refresh: Duration) {
        if refresh != self.refresh {
            self.longest = self.longest().max(refresh);
            self.shorter_at = None;
            self.refresh = refresh;
            self.loaded = false;
        }
    }

    fn posted(&mut self) {
        if !std::mem::replace(&mut self.loaded, true) && self.refresh < self.longest {
            self.shorter_at = Some(Instant::now() + OLD_REQUESTS);
        }
    }
}

/// The pods of each upstream name from the last load, and the blocks of the machines whose
/// pods are left out ([`Proxy::leave_out`]).
#[derive(Default)]
struct HostsInputs {
    pods: Option<UpstreamPods>,
    unreachable: BTreeSet<Ipv4Net>,
    /// Whether a name with no pod gets [`ABSENT`].
    absent: bool,
}

/// Upstream name -> the addresses of its ready pods.
type UpstreamPods = BTreeMap<String, BTreeSet<IpAddr>>;

/// Set once this daemon process has checked that the proxy and resolver containers run the
/// images it wants (see [`Caddy::replace_outdated`]).
static IMAGES_CHECKED: std::sync::atomic::AtomicBool = std::sync::atomic::AtomicBool::new(false);

impl Caddy {
    pub fn new(cfg: Arc<crate::NodeConfig>, runtime: Arc<dyn crate::ContainerRuntime>) -> Self {
        Caddy {
            cfg,
            runtime,
            hosts: Default::default(),
            lookups: std::sync::Mutex::new(Lookups {
                refresh: REFRESH_MAX,
                loaded: false,
                longest: REFRESH_MAX,
                shorter_at: None,
                routes: 0,
                tcp: Default::default(),
                changed: false,
                seen: false,
                // A change the previous process made just before it ended counts as well.
                settled: Instant::now() + REFRESH_MAX + REFRESH_MARGIN,
                found: None,
                asked: false,
                absent_from: None,
            }),
        }
    }

    /// (1.2.6) Changes the pods of the routes Caddy has, and nothing else: its config stays, and
    /// with it every connection.
    pub(super) async fn pods_only(&self, routes: &[ResolvedRoute]) -> Result<()> {
        let dir = self.prepare_resolver_dir().await?;
        let mut inputs = self.hosts.lock().await;
        inputs.pods = Some(upstream_pods(routes));
        self.write_hosts(&dir, &inputs).await
    }

    /// Both containers, whatever they were made from.
    async fn containers(&self) -> Result<Vec<ContainerStatus>> {
        let ops = [OP_PROXY, OP_PROXY_RESOLVER];
        Ok(self
            .runtime
            .list()
            .await?
            .into_iter()
            .filter(|c| {
                c.labels
                    .get(labels::OP)
                    .is_some_and(|op| ops.contains(&op.as_str()))
            })
            .collect())
    }

    /// (1.2.6) Stops Caddy, then its resolver. Docker doesn't start them again.
    /// Caddy closes its ports at once and answers what it has for up to `grace`.
    pub(super) async fn stop(&self, grace: Duration) {
        let mut containers = match self.containers().await {
            Ok(containers) => containers,
            Err(e) => return tracing::warn!(error = %e, "cannot stop Caddy"),
        };
        containers.sort_by_key(|c| c.labels.get(labels::OP).map(String::as_str) != Some(OP_PROXY));
        for c in containers {
            if let Err(e) = self.runtime.stop(&c.id, grace).await {
                tracing::warn!(container = %c.name, error = %e, "cannot stop a container of Caddy");
            }
        }
    }

    /// (1.2.6) Removes the containers, their images and everything Caddy kept.
    /// `used`: images that something else needs.
    pub(super) async fn remove(&self, used: &BTreeSet<&str>) -> Result<()> {
        self.stop(Duration::from_secs(10)).await;
        for c in self.containers().await? {
            self.runtime.remove(&c.id).await?;
        }
        for image in IMAGES.into_iter().filter(|image| !used.contains(image)) {
            // A container of someone else may use it: then Docker keeps it.
            if let Err(e) = self.runtime.remove_image(image).await {
                tracing::info!(image, error = %e, "the image stays");
            }
        }
        match tokio::fs::remove_dir_all(self.cfg.caddy_dir()).await {
            Err(e) if e.kind() != std::io::ErrorKind::NotFound => Err(e.into()),
            _ => Ok(()),
        }
    }

    fn lookups(&self) -> std::sync::MutexGuard<'_, Lookups> {
        self.lookups.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// Makes the resolver serve the hosts file of `inputs`: writes it when its body changed
    /// and waits until the resolver answers it. It does not wait for a change of [`ABSENT`] alone:
    /// the resolver answers the same pods before and after, and a new route, which has no pod
    /// yet, would reach Caddy up to [`RESOLVER_RELOAD`] later.
    async fn write_hosts(&self, dir: &Path, inputs: &HostsInputs) -> Result<()> {
        let hosts = dir.join(HOSTS_FILE);
        let previous = tokio::fs::read_to_string(&hosts).await.ok();
        let previous = previous.as_deref().and_then(parse_hosts);
        let none = UpstreamPods::new();
        let pods = inputs.pods.as_ref().unwrap_or(&none);
        let mut body = hosts_body(pods, &inputs.unreachable);
        let listed = body.len();
        if inputs.absent {
            for (name, _) in pods.iter().filter(|(_, ips)| ips.is_empty()) {
                body.push_str(&format!("{ABSENT} {name}\n"));
            }
        }
        let serial = match previous {
            Some((serial, old)) if old == body => serial,
            _ => {
                let serial = next_serial(previous.map(|(s, _)| s).unwrap_or(0));
                let same_pods =
                    previous.is_some_and(|(_, old)| without_absent(old) == &body[..listed]);
                if same_pods && self.lookups().seen {
                    return write_atomic(&hosts, hosts_text(serial, &body).as_bytes()).await;
                }
                {
                    let mut lookups = self.lookups();
                    lookups.changed = true;
                    lookups.seen = false;
                }
                write_atomic(&hosts, hosts_text(serial, &body).as_bytes()).await?;
                serial
            }
        };
        self.await_resolver(dir, serial, &body).await?;
        let mut lookups = self.lookups();
        lookups.seen = true;
        if std::mem::take(&mut lookups.changed) {
            lookups.settled = Instant::now() + lookups.longest() + REFRESH_MARGIN;
        }
        Ok(())
    }

    /// The config to post for `routes`, given what [`render`] makes of them. A change of pods
    /// does not change it, but for a route that outgrows [`UDP_PODS`] or [`MANY_PODS`]. A config
    /// an earlier version left in Caddy stays until the routes change or one outgrows
    /// [`UDP_PODS`].
    async fn config(&self, routes: &[ResolvedRoute], mut config: Value) -> Value {
        self.find_config().await;
        let most_pods = routes.iter().map(|r| r.upstreams.len()).max().unwrap_or(0);
        if most_pods > TCP_PODS {
            tracing::warn!("a route has {most_pods} ready pods; the proxy uses {TCP_PODS} of them");
        }
        let mut lookups = self.lookups();
        lookups.asked = true;
        if most_pods <= UDP_PODS && lookups.found.as_ref() == Some(&config) {
            return config;
        }
        lookups.found = None;
        // Nothing goes back when pods leave: that would be another change of the config.
        let tcp: BTreeSet<String> = routes
            .iter()
            .map(|r| (upstream_name(r), r.upstreams.len()))
            .filter(|(name, pods)| *pods > UDP_PODS || lookups.tcp.contains(name))
            .map(|(name, _)| name)
            .collect();
        let mut refresh = refresh(routes.len(), tcp.len(), most_pods);
        if lookups.routes == routes.len() {
            refresh = refresh.max(lookups.refresh);
        }
        lookups.routes = routes.len();
        set_lookups(&mut config, refresh, &tcp, self.resolver_addr());
        handle_absent(&mut config);
        lookups.tcp = tcp;
        lookups.posting(refresh);
        config
    }

    /// Asks Caddy which config it has, until it answered or this process made its first one.
    async fn find_config(&self) {
        if self.lookups().asked {
            return;
        }
        let Ok(body) = self.admin(hyper::Request::get("/config/"), vec![]).await else {
            return;
        };
        let age = match handles_absent(&body) {
            true => self.saved_config_age().await,
            false => None,
        };
        let mut lookups = self.lookups();
        lookups.asked = true;
        lookups.found = serde_json::from_slice(&body).ok();
        lookups.absent_from = age.map(|age| Instant::now() + OLD_REQUESTS.saturating_sub(age));
    }

    /// The age of the config Caddy starts with after a restart, when that one handles [`ABSENT`].
    /// Caddy saves each config it takes, but takes it also when it cannot save it.
    async fn saved_config_age(&self) -> Option<Duration> {
        let path = self.cfg.caddy_dir().join("config/caddy/autosave.json");
        if !handles_absent(&tokio::fs::read(&path).await.ok()?) {
            return None;
        }
        let file = tokio::fs::File::open(&path).await.ok()?;
        // The hosts file must not outlive this one in a power loss.
        file.sync_all().await.ok()?;
        let saved = file.metadata().await.ok()?.modified().ok()?;
        Some(saved.elapsed().unwrap_or_default())
    }

    /// Starts (or adopts) the Caddy container on an ingress machine.
    pub async fn ensure_running(&self) -> Result<()> {
        let spec = self.caddy_spec().await?;
        self.ensure_container(spec).await
    }

    async fn caddy_spec(&self) -> Result<ContainerSpec> {
        let dir = self.cfg.caddy_dir();
        for sub in ["data", "config"] {
            tokio::fs::create_dir_all(dir.join(sub)).await?;
        }
        let certs = dir.join(CERTS_DIR);
        tokio::fs::create_dir_all(&certs).await?;
        set_mode(&certs, 0o700).await?;
        let mut env = Env::new();
        env.insert("XDG_DATA_HOME".into(), "/data".into());
        env.insert("XDG_CONFIG_HOME".into(), "/config".into());
        let binds = vec![
            BindMount {
                source: dir.join("data").to_string_lossy().into_owned(),
                target: "/data".into(),
                read_only: false,
            },
            BindMount {
                source: dir.join("config").to_string_lossy().into_owned(),
                target: "/config".into(),
                read_only: false,
            },
            // (1.2.1) The stored certificates the config loads by path.
            BindMount {
                source: certs.to_string_lossy().into_owned(),
                target: CERTS_MOUNT.into(),
                read_only: true,
            },
        ];
        // The mounts are part of the container's version: a container created with another
        // mount set (one from before 1.2.1) is replaced once by `replace_outdated`.
        let mounts: Vec<String> = binds
            .iter()
            .map(|b| format!("{}\0{}\0{}\0", b.source, b.target, b.read_only))
            .collect();
        let mounts: Vec<&[u8]> = mounts.iter().map(|m| m.as_bytes()).collect();
        let spec = host_container(
            CONTAINER_NAME,
            OP_PROXY,
            CADDY_IMAGE,
            format!("{CADDY_IMAGE} {:016x}", fnv1a(&mounts)),
            // `--resume` reloads the last config Caddy autosaved under /config after a
            // restart, so routes keep serving before the daemon posts again.
            vec!["caddy".into(), "run".into(), "--resume".into()],
            vec![],
            env,
            binds,
        );
        Ok(spec)
    }

    /// Starts (or adopts) the resolver container that answers Caddy's upstream lookups.
    pub async fn ensure_resolver(&self) -> Result<()> {
        self.ensure_container(self.resolver_spec()).await
    }

    fn resolver_spec(&self) -> ContainerSpec {
        let dir = self.cfg.caddy_dir().join(UPSTREAMS_DIR);
        let corefile = corefile(self.cfg.caddy_admin.ip());
        host_container(
            RESOLVER_CONTAINER,
            OP_PROXY_RESOLVER,
            RESOLVER_IMAGE,
            // A changed Corefile (CoreDNS reads it at start only) recreates the container.
            format!("{RESOLVER_IMAGE} {:016x}", fnv1a(&[corefile.as_bytes()])),
            // The image's entrypoint is the `coredns` binary.
            vec![],
            vec!["-conf".into(), format!("{RESOLVER_MOUNT}/{COREFILE}")],
            Env::new(),
            vec![BindMount {
                source: dir.to_string_lossy().into_owned(),
                target: RESOLVER_MOUNT.into(),
                read_only: true,
            }],
        )
    }

    /// Once per daemon process: a resolver or proxy container that exists but was created
    /// from another image (or, for the resolver, another config) than this build wants is
    /// replaced now, resolver first. Before, a new `CADDY_IMAGE` or `RESOLVER_IMAGE` was
    /// applied only once the old container stopped answering. The replacement interrupts
    /// this machine's ingress for the swap (the new image is available before the old container
    /// goes); other ingress machines keep serving, which is why an operator upgrades one
    /// machine at a time. A container that is already current is not touched.
    async fn replace_outdated(&self) -> Result<()> {
        let containers = self.runtime.list().await?;
        let outdated = |spec: &ContainerSpec| {
            let wanted = spec.labels.get(IMAGE_LABEL);
            let op = spec.labels.get(labels::OP);
            containers.iter().any(|c| {
                (c.name.trim_start_matches('/') == spec.name || c.labels.get(labels::OP) == op)
                    && c.labels.get(IMAGE_LABEL) != wanted
            })
        };
        let resolver = self.resolver_spec();
        if outdated(&resolver) {
            tracing::info!(image = %resolver.image.0, "replacing the proxy's resolver: its image or config changed");
            self.ensure_container(resolver).await?;
        }
        let caddy = self.caddy_spec().await?;
        if outdated(&caddy) {
            tracing::info!(image = %caddy.image.0, "replacing the proxy: its image or mounts changed");
            self.ensure_container(caddy).await?;
        }
        Ok(())
    }

    /// Keeps exactly one container named `spec.name` created from `spec`'s image label,
    /// running; removes the others of its `nca.op` and older ones of its name. When a new
    /// container is needed, its image must be available before any old one is removed.
    async fn ensure_container(&self, spec: ContainerSpec) -> Result<()> {
        let op = spec.labels.get(labels::OP).cloned().unwrap_or_default();
        let wanted = spec.labels.get(IMAGE_LABEL).cloned().unwrap_or_default();
        let existing: Vec<ContainerStatus> = self
            .runtime
            .list()
            .await?
            .into_iter()
            .filter(|c| {
                c.name.trim_start_matches('/') == spec.name
                    || c.labels.get(labels::OP).map(String::as_str) == Some(op.as_str())
            })
            .collect();
        let mut keep: Option<ContainerStatus> = None;
        let mut outdated = Vec::new();
        for c in existing {
            let current = c.labels.get(IMAGE_LABEL) == Some(&wanted)
                && c.name.trim_start_matches('/') == spec.name;
            if current && keep.is_none() {
                keep = Some(c);
            } else {
                outdated.push(c);
            }
        }
        // These are the daemon's versioned Caddy and CoreDNS images. A machine
        // provisioned with both must be able to start on an offline network.
        // Check before retiring an older proxy, and pull at most once.
        if keep.is_none() && !self.runtime.image_present(&spec.image).await? {
            self.runtime.pull(&spec.image, None).await?;
        }
        for c in outdated {
            tracing::info!(container = %c.id, name = %spec.name, "removing outdated proxy container");
            let _ = self.runtime.stop(&c.id, Duration::from_secs(10)).await;
            self.runtime.remove(&c.id).await?;
        }
        if let Some(c) = keep {
            match c.state {
                ContainerState::Running | ContainerState::Restarting => return Ok(()),
                ContainerState::Created | ContainerState::Exited | ContainerState::Paused => {
                    if self.runtime.start(&c.id).await.is_ok() {
                        return Ok(());
                    }
                    let _ = self.runtime.remove(&c.id).await;
                }
                ContainerState::Removing | ContainerState::Dead => {
                    let _ = self.runtime.remove(&c.id).await;
                }
            }
        }
        let id = self.runtime.create(&spec).await?;
        self.runtime.start(&id).await?;
        tracing::info!(name = %spec.name, image = %spec.image.0, "proxy container started");
        Ok(())
    }

    fn resolver_addr(&self) -> SocketAddr {
        SocketAddr::new(self.cfg.caddy_admin.ip(), RESOLVER_PORT)
    }

    /// Writes the resolver's directory and Corefile (both readable by the image's non-root
    /// user) and returns the directory.
    async fn prepare_resolver_dir(&self) -> Result<std::path::PathBuf> {
        let dir = self.cfg.caddy_dir().join(UPSTREAMS_DIR);
        tokio::fs::create_dir_all(&dir).await?;
        set_mode(&dir, 0o755).await?;
        let corefile = corefile(self.cfg.caddy_admin.ip());
        let path = dir.join(COREFILE);
        if tokio::fs::read_to_string(&path).await.ok().as_deref() != Some(corefile.as_str()) {
            write_atomic(&path, corefile.as_bytes()).await?;
        }
        Ok(dir)
    }

    /// Waits until the resolver answers the file with `serial`: starts the resolver when it
    /// does not answer, and writes the file again (with a new serial) when it answers but has
    /// not taken the change after [`RESOLVER_REWRITE_AFTER`]. Returns the serial it serves.
    async fn await_resolver(&self, dir: &Path, mut serial: u64, body: &str) -> Result<u64> {
        let addr = self.resolver_addr();
        let mut deadline = Instant::now() + RESOLVER_WAIT;
        let mut written = Instant::now();
        let mut started: Option<Instant> = None;
        loop {
            match resolver_answers(addr, &sentinel_name(serial)).await {
                Ok(true) => return Ok(serial),
                Ok(false) => {
                    if written.elapsed() >= RESOLVER_REWRITE_AFTER {
                        serial = next_serial(serial);
                        write_atomic(&dir.join(HOSTS_FILE), hosts_text(serial, body).as_bytes())
                            .await?;
                        written = Instant::now();
                    }
                }
                Err(e) => {
                    if started.is_none_or(|t| t.elapsed() >= Duration::from_secs(5)) {
                        tracing::debug!(error = %e, "the proxy's resolver does not answer; (re)starting it");
                        // Return startup errors to the machine feed. It must be
                        // able to refresh service DNS and policy between retries.
                        self.ensure_resolver().await?;
                        let now = Instant::now();
                        // Allow one full startup interval after the initial pull.
                        // Repeated restarts must not extend the wait forever.
                        if started.is_none() {
                            deadline = now + RESOLVER_WAIT;
                        }
                        started = Some(now);
                    }
                }
            }
            if Instant::now() >= deadline {
                return Err(Error::unavailable(format!(
                    "the proxy's upstream resolver at {addr} does not serve the current pods"
                )));
            }
            tokio::time::sleep(Duration::from_millis(5)).await;
        }
    }

    /// One request to Caddy's admin API: the body of a successful answer.
    async fn admin(
        &self,
        request: hyper::http::request::Builder,
        body: Vec<u8>,
    ) -> Result<bytes::Bytes> {
        use http_body_util::{BodyExt, Full};
        let addr = self.cfg.caddy_admin;
        let attempt = async {
            let stream = tokio::net::TcpStream::connect(addr).await?;
            let (mut sender, conn) =
                hyper::client::conn::http1::handshake(hyper_util::rt::TokioIo::new(stream)).await?;
            let conn_task = tokio::spawn(async move {
                let _ = conn.await;
            });
            let req = request
                .header(hyper::header::HOST, addr.to_string())
                .header(hyper::header::CONTENT_TYPE, "application/json")
                .body(Full::new(bytes::Bytes::from(body)))
                .map_err(|e| Error::internal(format!("caddy request: {e}")))?;
            let resp = sender.send_request(req).await?;
            let status = resp.status();
            let text = resp
                .into_body()
                .collect()
                .await
                .map(|b| b.to_bytes())
                .unwrap_or_default();
            conn_task.abort();
            if status.is_success() {
                Ok(text)
            } else {
                let msg = String::from_utf8_lossy(&text);
                let msg: String = msg.chars().take(512).collect();
                Err(Error::unavailable(format!("caddy admin: {status}: {msg}")))
            }
        };
        tokio::time::timeout(LOAD_TIMEOUT, attempt)
            .await
            .map_err(|_| Error::unavailable("the caddy admin API timed out"))?
    }

    async fn post_config(&self, body: Vec<u8>, routes: usize) -> Result<()> {
        let mut last = Error::unavailable("caddy /load not attempted");
        for attempt in 0..LOAD_ATTEMPTS {
            match self
                .admin(hyper::Request::post("/load"), body.clone())
                .await
            {
                Ok(_) => {
                    tracing::debug!(routes, "Caddy config loaded");
                    return Ok(());
                }
                Err(e) => {
                    tracing::debug!(attempt, error = %e, "Caddy load failed");
                    last = e;
                    if attempt == 0 {
                        // Caddy may be down: (re)start it, then retry.
                        if let Err(e) = self.ensure_running().await {
                            tracing::warn!(error = %e, "cannot start Caddy");
                        }
                    }
                    tokio::time::sleep(LOAD_RETRY).await;
                }
            }
        }
        Err(last)
    }
}

/// The spec of a proxy container on the host network, labelled `nca.op = op` and
/// [`IMAGE_LABEL`] `= version`.
#[allow(clippy::too_many_arguments)]
fn host_container(
    name: &str,
    op: &str,
    image: &str,
    version: String,
    command: Vec<String>,
    args: Vec<String>,
    env: Env,
    binds: Vec<BindMount>,
) -> ContainerSpec {
    let mut lbls = Labels::new();
    lbls.insert(labels::OP.into(), op.into());
    lbls.insert(IMAGE_LABEL.into(), version);
    ContainerSpec {
        name: name.into(),
        image: ImageRef(image.to_string()),
        command,
        args,
        env,
        labels: lbls,
        hostname: String::new(),
        network: "host".into(),
        ip: None,
        block: None,
        dns: vec![],
        cpu_milli: 0,
        memory_bytes: 0,
        cpu_reserved_milli: 0,
        memory_reserved_bytes: 0,
        binds,
        files: Default::default(),
        tmpfs: Default::default(),
    }
}

/// The resolver's config: the hosts file, re-read when its size or modification time changes
/// (checked every [`RESOLVER_RELOAD`]), answering [`UPSTREAM_ZONE`] only. A name it does not
/// list is answered `SERVFAIL`, which Caddy treats as a failed lookup.
fn corefile(listen: IpAddr) -> String {
    format!(
        "{UPSTREAM_ZONE}:{RESOLVER_PORT} {{\n    bind {listen}\n    hosts {RESOLVER_MOUNT}/{HOSTS_FILE} {{\n        reload {}ms\n        ttl 1\n        no_reverse\n    }}\n}}\n",
        RESOLVER_RELOAD.as_millis()
    )
}

/// 64-bit FNV-1a over the parts (stable across versions and machines).
fn fnv1a(parts: &[&[u8]]) -> u64 {
    let mut h: u64 = 0xcbf2_9ce4_8422_2325;
    for part in parts {
        for b in *part {
            h ^= u64::from(*b);
            h = h.wrapping_mul(0x0100_0000_01b3);
        }
    }
    h
}

/// The name (without the root dot) under which Caddy looks up the ready pods of `route`:
/// stable for the route's lifetime, a valid DNS name whatever the app and route are called.
pub fn upstream_name(route: &ResolvedRoute) -> String {
    let app: String = route
        .app
        .chars()
        .map(|c| c.to_ascii_lowercase())
        .filter(|c| c.is_ascii_alphanumeric() || *c == '-')
        .take(40)
        .collect();
    let app = app.trim_matches('-');
    let app = if app.is_empty() { "r" } else { app };
    let hash = fnv1a(&[route.app.as_bytes(), b"\0", route.name.as_bytes()]);
    format!("{app}-{hash:016x}.{UPSTREAM_ZONE}")
}

fn sentinel_name(serial: u64) -> String {
    format!("v{serial}.{UPSTREAM_ZONE}")
}

/// A serial greater than `previous`, from the clock when it can be.
fn next_serial(previous: u64) -> u64 {
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or(0);
    now.max(previous.saturating_add(1))
}

/// The ready pods of each route, by upstream name.
fn upstream_pods(routes: &[ResolvedRoute]) -> UpstreamPods {
    let mut names = UpstreamPods::new();
    for r in routes.iter().filter(|r| !r.domain.is_empty()) {
        let ips = names.entry(upstream_name(r)).or_default();
        ips.extend(
            r.upstreams
                .iter()
                .filter(|address| address.port() == r.port)
                .map(SocketAddr::ip)
                .filter(IpAddr::is_ipv4),
        );
    }
    names
}

/// The pods of one upstream name the proxy is given: those outside `unreachable`, or all of
/// them when none would be left (the proxy then behaves as without the probes).
fn reachable_pods<'a>(
    ips: &'a BTreeSet<IpAddr>,
    unreachable: &BTreeSet<Ipv4Net>,
) -> Vec<&'a IpAddr> {
    let left_out = |ip: &IpAddr| match ip {
        IpAddr::V4(ip) => unreachable.iter().any(|block| block.contains(ip)),
        IpAddr::V6(_) => false,
    };
    let kept: Vec<&IpAddr> = ips.iter().filter(|ip| !left_out(ip)).collect();
    if kept.is_empty() {
        ips.iter().collect()
    } else {
        kept
    }
}

/// The hosts file's content without its serial: one `IP NAME` line per ready pod of a route,
/// without the pods [`reachable_pods`] leaves out.
fn hosts_body(pods: &UpstreamPods, unreachable: &BTreeSet<Ipv4Net>) -> String {
    let mut out = String::new();
    for (name, ips) in pods {
        for ip in reachable_pods(ips, unreachable) {
            out.push_str(&format!("{ip} {name}\n"));
        }
    }
    out
}

/// The part of a file's body that lists pods; the lines of [`ABSENT`] follow it.
fn without_absent(body: &str) -> &str {
    body.find(&format!("{ABSENT} "))
        .map_or(body, |end| &body[..end])
}

/// The whole file: the header, the serial, the serial's own name (how the daemon sees that
/// the resolver serves this file) and the body.
fn hosts_text(serial: u64, body: &str) -> String {
    format!(
        "{HOSTS_HEADER}# serial {serial}\n127.0.0.1 {}\n{body}",
        sentinel_name(serial)
    )
}

/// `(serial, body)` of a file written by [`hosts_text`]; `None` for anything else.
fn parse_hosts(text: &str) -> Option<(u64, &str)> {
    let rest = text.strip_prefix(HOSTS_HEADER)?;
    let (serial_line, rest) = rest.split_once('\n')?;
    let serial: u64 = serial_line.strip_prefix("# serial ")?.parse().ok()?;
    let (sentinel, body) = rest.split_once('\n')?;
    (sentinel == format!("127.0.0.1 {}", sentinel_name(serial))).then_some((serial, body))
}

async fn set_mode(path: &Path, mode: u32) -> Result<()> {
    use std::os::unix::fs::PermissionsExt;
    tokio::fs::set_permissions(path, std::fs::Permissions::from_mode(mode)).await?;
    Ok(())
}

/// Replaces `path` by a complete new file (world-readable: the resolver runs as a non-root
/// user), so a reader never sees a partial one.
async fn write_atomic(path: &Path, content: &[u8]) -> Result<()> {
    let tmp = path.with_extension("tmp");
    tokio::fs::write(&tmp, content).await?;
    set_mode(&tmp, 0o644).await?;
    tokio::fs::rename(&tmp, path).await?;
    Ok(())
}

/// (1.2.1) Writes `dir/<id>/fullchain.pem` (0644) and `key.pem` (0600) in a 0700 directory,
/// each by a temporary file and a rename; a file that already holds the same bytes is left
/// alone. Errors name paths only, never the content.
async fn write_certificate(dir: &Path, cert: &LoadedCertificate) -> Result<()> {
    tokio::fs::create_dir_all(dir).await?;
    set_mode(dir, 0o700).await?;
    let own = dir.join(&cert.id);
    tokio::fs::create_dir_all(&own).await?;
    set_mode(&own, 0o700).await?;
    write_if_changed(&own.join(CHAIN_FILE), cert.chain_pem.as_bytes(), 0o644).await?;
    write_if_changed(&own.join(KEY_FILE), cert.key_pem.as_bytes(), 0o600).await
}

async fn write_if_changed(path: &Path, content: &[u8], mode: u32) -> Result<()> {
    use tokio::io::AsyncWriteExt;
    if tokio::fs::read(path).await.ok().as_deref() == Some(content) {
        return Ok(());
    }
    let tmp = path.with_extension("tmp");
    let _ = tokio::fs::remove_file(&tmp).await;
    // Created with its final mode, so the key is never readable by others, even briefly.
    let mut file = tokio::fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(mode)
        .open(&tmp)
        .await?;
    file.write_all(content).await?;
    file.sync_all().await?;
    drop(file);
    set_mode(&tmp, mode).await?;
    tokio::fs::rename(&tmp, path).await?;
    Ok(())
}

/// (1.2.1) Removes every entry of `dir` but the directories of `used`.
async fn remove_unused_certificates<T>(dir: &Path, used: &BTreeMap<&str, T>) {
    let Ok(mut entries) = tokio::fs::read_dir(dir).await else {
        return;
    };
    while let Ok(Some(entry)) = entries.next_entry().await {
        let name = entry.file_name();
        if used.contains_key(name.to_string_lossy().as_ref()) {
            continue;
        }
        let path = entry.path();
        let removed = match entry.file_type().await {
            Ok(t) if t.is_dir() => tokio::fs::remove_dir_all(&path).await,
            _ => tokio::fs::remove_file(&path).await,
        };
        if let Err(e) = removed {
            tracing::warn!(path = %path.display(), error = %e, "cannot remove an unused stored certificate");
        }
    }
}

/// Whether the resolver at `addr` answers `name` with an address (`Ok(false)`: it answers,
/// without one); an error when nothing answers.
async fn resolver_answers(addr: SocketAddr, name: &str) -> Result<bool> {
    let bind: SocketAddr = if addr.is_ipv4() {
        (Ipv4Addr::UNSPECIFIED, 0).into()
    } else {
        (Ipv6Addr::UNSPECIFIED, 0).into()
    };
    let sock = tokio::net::UdpSocket::bind(bind).await?;
    sock.connect(addr).await?;
    let id = (std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.subsec_nanos())
        .unwrap_or(0)
        & 0xffff) as u16;
    let mut query = Vec::with_capacity(16 + name.len());
    query.extend_from_slice(&id.to_be_bytes());
    // Flags 0 (a standard query), one question, nothing else.
    query.extend_from_slice(&[0, 0, 0, 1, 0, 0, 0, 0, 0, 0]);
    for label in name.split('.').filter(|l| !l.is_empty()) {
        let len = u8::try_from(label.len())
            .ok()
            .filter(|l| *l <= 63)
            .ok_or_else(|| Error::internal(format!("invalid DNS label in {name}")))?;
        query.push(len);
        query.extend_from_slice(label.as_bytes());
    }
    query.push(0);
    query.extend_from_slice(&[0, 1, 0, 1]); // A, IN
    sock.send(&query).await?;
    let mut buf = [0u8; 512];
    let deadline = Instant::now() + RESOLVER_QUERY_TIMEOUT;
    loop {
        let n = tokio::time::timeout_at(deadline, sock.recv(&mut buf))
            .await
            .map_err(|_| Error::unavailable(format!("no answer from {addr}")))??;
        let Some(r) = buf.get(..n).filter(|r| r.len() >= 12) else {
            continue;
        };
        if r[..2] != id.to_be_bytes() || r[2] & 0x80 == 0 {
            continue; // not the answer to this query
        }
        let rcode = r[3] & 0x0f;
        let answers = u16::from_be_bytes([r[6], r[7]]);
        return Ok(rcode == 0 && answers > 0);
    }
}

/// `/api` -> `^/api(?:/|\z)`: the path itself or the path followed by `/` and anything,
/// compared case sensitively; `/` -> no path matcher. Caddy's `path` matcher lowercases both
/// sides, so the route uses `path_regexp`, which reads the same form of the request path
/// (decoded, dot segments resolved, repeated slashes merged) without changing its case. Every
/// character the regular expression treats as special is escaped, so the route's path is
/// compared literally (`*`, `[` and `{` included; a `%` is a percent sign, not an escape).
fn path_regexp(path: &str) -> Option<String> {
    let p = path.trim().trim_end_matches('/');
    if p.is_empty() {
        return None;
    }
    let mut re = String::with_capacity(p.len() + 12);
    re.push('^');
    if !p.starts_with('/') {
        re.push('/');
    }
    for c in p.chars() {
        if r"\.+*?()|[]{}^$".contains(c) {
            re.push('\\');
        }
        re.push(c);
    }
    re.push_str(r"(?:/|\z)");
    Some(re)
}

/// The host and path matcher of a route.
fn route_matcher(r: &ResolvedRoute) -> serde_json::Map<String, Value> {
    let mut m = serde_json::Map::new();
    m.insert("host".into(), json!([r.domain]));
    if let Some(re) = path_regexp(&r.path) {
        m.insert("path_regexp".into(), json!({ "pattern": re }));
    }
    m
}

/// A reverse proxy to the route's ready pods. The upstreams come from the resolver (Caddy
/// `AUpstreams`: cached for `refresh`, looked up again by the first request after it), so a
/// change of pods never changes this config. A route with no ready pod fails the lookup and
/// the proxy answers the error `503 no upstreams available`, which the error route of
/// [`wake_route`] handles.
fn upstream_proxy(r: &ResolvedRoute, resolver: SocketAddr, load_balancing: Value) -> Value {
    json!({
        "handler": "reverse_proxy",
        "transport": {"protocol": "http", "dial_timeout": UPSTREAM_DIAL_TIMEOUT},
        "dynamic_upstreams": {
            "source": "a",
            "name": format!("{}.", upstream_name(r)),
            "port": r.port.to_string(),
            "refresh": format!("{}ms", REFRESH_MAX.as_millis()),
            "resolver": {"addresses": [format!("udp/{resolver}")]},
            "dial_timeout": "1s",
            "versions": {"ipv4": true},
        },
        "load_balancing": load_balancing,
    })
}

/// Makes every [`upstream_proxy`] of a config look its pods up every `refresh`, and those of the
/// names in `tcp` over TCP.
fn set_lookups(
    config: &mut Value,
    refresh: Duration,
    tcp: &BTreeSet<String>,
    resolver: SocketAddr,
) {
    match config {
        Value::Object(fields) => {
            if let Some(source) = fields.get_mut("dynamic_upstreams") {
                source["refresh"] = json!(format!("{}ms", refresh.as_millis()));
                let name = source["name"].as_str().unwrap_or_default();
                if tcp.contains(&name.trim_end_matches('.').to_ascii_lowercase()) {
                    source["resolver"]["addresses"] = json!([format!("tcp/{resolver}")]);
                }
            }
            fields
                .values_mut()
                .for_each(|v| set_lookups(v, refresh, tcp, resolver));
        }
        Value::Array(items) => items
            .iter_mut()
            .for_each(|v| set_lookups(v, refresh, tcp, resolver)),
        _ => {}
    }
}

/// Makes every proxy of a config answer the same `503` for [`ABSENT`] as for a lookup that found no
/// pod, so that what follows ([`wake_route`], or the client when the daemon is down) is the same.
fn handle_absent(config: &mut Value) {
    let answer = |route: &mut Value| {
        let proxies = route["handle"].take();
        route["handle"] = json!([{
            "handler": "subroute",
            "routes": [{"handle": proxies}],
            "errors": {"routes": [{
                "match": [{"vars_regexp": {"{http.error.message}": {"pattern": ABSENT_ERROR}}}],
                "handle": [{
                    "handler": "error",
                    "status_code": 503,
                    "error": "no upstreams available",
                }],
                "terminal": true,
            }, same_error()]},
        }]);
    };
    for server in ["nca_http", "nca_https"] {
        let Some(server) = config.pointer_mut(&format!("/apps/http/servers/{server}")) else {
            continue;
        };
        if let Some(routes) = server.get_mut("routes").and_then(Value::as_array_mut) {
            // Not the redirects and the final 404.
            let proxies = |r: &&mut Value| r["handle"][0]["handler"] == "subroute";
            routes.iter_mut().filter(proxies).for_each(answer);
        }
        if let Some(woken) = server
            .get_mut("named_routes")
            .and_then(Value::as_object_mut)
        {
            woken.values_mut().for_each(answer);
        }
    }
}

/// Whether [`handle_absent`] made this config (JSON text).
fn handles_absent(config: &[u8]) -> bool {
    String::from_utf8_lossy(config).contains(&Value::from(ABSENT_ERROR).to_string())
}

/// The route of `r`: a proxy to its ready pods that passes over a pod that just failed, and a
/// second one for when that leaves none.
///
/// An ingress can list a pod that is gone: its machine died, or the hosting machine already
/// removed the container and this one's view lags. A SYN to that address gets no answer until
/// ARP gives up (about 3 s, Caddy's default dial timeout), so a short dial timeout turns it into
/// a dial error, which `retries` sends to another pod. One failure makes the passive health
/// check pass over the pod for [`FAIL_DURATION`], for the retry of that request and for the
/// requests after it: round robin alone gives the retry the same pod again whenever another
/// request took the turn in between. The pods of a machine that stops answering then leave the
/// resolver's answer (`machine::reach`).
///
/// When every pod of the route failed that recently (the only pod of an app closed one
/// connection, say), the first proxy has none to choose. The failures are a preference, not the
/// cluster's word on which pods are ready, so the second proxy, without the health check, tries
/// the pods anyway, on this machine alone (the wake listener needs the daemon). It gets a
/// request that reached no pod, whose body is then unread, and a `GET` that failed on one, which
/// Caddy retries in any case; any other request that may have reached a pod is not sent again.
/// With no ready pod at all it answers the same `503`, which goes on to [`wake_route`].
fn proxy_route(r: &ResolvedRoute, resolver: SocketAddr) -> Value {
    let round_robin =
        |retries: u32| json!({"selection_policy": {"policy": "round_robin"}, "retries": retries});
    let mut first = upstream_proxy(r, resolver, round_robin(2));
    first["health_checks"] = json!({"passive": {"fail_duration": FAIL_DURATION, "max_fails": 1}});
    // One retry: with the first proxy's try, an app of one pod gets three tries in all.
    let any = upstream_proxy(r, resolver, round_robin(1));
    let handle = json!({
        "handler": "subroute",
        "routes": [{"handle": [first]}],
        "errors": {"routes": [{
            "match": [
                // Caddy's text for no upstream to choose, and Go's for a failed connection.
                {"vars_regexp": {"{http.error.message}": {"pattern": "^(?:no upstreams available|dial )"}}},
                {"method": ["GET"], "vars": {"{http.error.status_code}": ["502", "504"]}},
            ],
            "handle": [any],
        }, same_error()]},
    });
    json!({"match": [Value::Object(route_matcher(r))], "handle": [handle], "terminal": true})
}

/// The last error route of a subroute: any other error stays one. Without it, a subroute's
/// unmatched error ends as an empty `200`.
fn same_error() -> Value {
    json!({"handle": [{
        "handler": "error",
        "status_code": "{http.error.status_code}",
        "error": "{http.error.message}",
    }]})
}

/// (1.2.2) How long the error route's second proxy keeps looking for the pod the wake
/// listener answered for (the resolver serves it before the listener answers).
const WOKEN_TRY_DURATION: &str = "5s";
/// The wake listener answers within 30 s; this is Caddy's bound on waiting for it.
const WAKE_RESPONSE_TIMEOUT: &str = "35s";

/// (1.2.2) The error route of `r` and the named route it invokes, `(name, route)`: a request
/// the route's proxy answered `503` (no ready pod) goes to the wake listener as
/// `GET /wake/<upstream name>` (no body; the original request is kept). A `2xx` answer (the
/// route has a ready pod loaded) lets the original request, method, headers and body
/// unchanged, through a second proxy to that pod; any other answer (`503` with
/// `Retry-After: 5`) is the client's answer. A request to a route with a ready pod never
/// reaches this route.
///
/// The second proxy is a named route reached with `invoke`: Caddy counts named routes in its
/// per-host metrics but not error routes, and a woken request held open must show in
/// `caddy_http_requests_in_flight` to keep its app awake (`machine::route_activity`).
fn wake_route(
    r: &ResolvedRoute,
    resolver: SocketAddr,
    wake: SocketAddr,
) -> (Value, (String, Value)) {
    let name = upstream_name(r);
    let named = format!("wake:{name}");
    let mut m = route_matcher(r);
    m.insert(
        "expression".into(),
        json!("{http.error.status_code} == 503"),
    );
    let error_route = json!({
        "match": [Value::Object(m)],
        "handle": [
            {
                "handler": "reverse_proxy",
                "upstreams": [{"dial": wake.to_string()}],
                "rewrite": {"method": "GET", "uri": format!("/wake/{name}")},
                "transport": {"protocol": "http", "response_header_timeout": WAKE_RESPONSE_TIMEOUT},
                "handle_response": [{
                    "match": {"status_code": [2]},
                    "routes": [{"handle": [{"handler": "vars"}]}],
                }],
            },
            {"handler": "invoke", "name": named},
        ],
        "terminal": true,
    });
    let mut proxy = upstream_proxy(
        r,
        resolver,
        json!({
            "selection_policy": {"policy": "round_robin"},
            "try_duration": WOKEN_TRY_DURATION,
            "try_interval": "100ms",
        }),
    );
    // Caddy caches lookups by the name as written, and the resolver ignores case: in capitals
    // the first lookup is not the route's cached "no pod". The next would be 100 ms later, or
    // never, with a 503, if another config was loaded since the request began.
    proxy["dynamic_upstreams"]["name"] = json!(format!("{}.", name.to_ascii_uppercase()));
    let woken = json!({"handle": [proxy]});
    (error_route, (named, woken))
}

/// The Caddy JSON config for `routes` (`https`: `true` ACME, `false` HTTP only, `"internal"`
/// Caddy's local CA), with the resolver and the wake listener on their default addresses. It
/// depends on the routes and their ports, never on which pods are ready: those are in the
/// resolver's hosts file. The lookups are the ones before 1.2.5; [`Caddy`] posts the config
/// with those of [`set_lookups`].
#[cfg(feature = "integration-faults")]
pub fn render(routes: &[ResolvedRoute]) -> serde_json::Value {
    render_with_certificates(routes, &[])
}

/// The default wake listener (`NodeConfig.wake_listen`).
#[cfg(feature = "integration-faults")]
const DEFAULT_WAKE: SocketAddr = SocketAddr::new(IpAddr::V4(Ipv4Addr::LOCALHOST), 2054);

/// (1.2.1) [`render`] with the stored certificates given to a load: a route whose selected
/// certificate (`ResolvedRoute::certificate`) is among them is served with it; one whose
/// certificate is missing renders as without one. The keys never enter the config, only the
/// paths of the files [`Caddy`] writes.
#[cfg(feature = "integration-faults")]
pub fn render_with_certificates(
    routes: &[ResolvedRoute],
    certificates: &[LoadedCertificate],
) -> serde_json::Value {
    render_with(
        routes,
        "127.0.0.1:2019",
        SocketAddr::new(Ipv4Addr::LOCALHOST.into(), RESOLVER_PORT),
        DEFAULT_WAKE,
        &usable_certificates(certificates),
    )
}

/// The given certificates by ID, without one whose ID cannot name a directory.
fn usable_certificates(certificates: &[LoadedCertificate]) -> BTreeMap<&str, &LoadedCertificate> {
    certificates
        .iter()
        .filter(|c| !c.id.is_empty() && c.id.bytes().all(|b| b.is_ascii_alphanumeric()))
        .map(|c| (c.id.as_str(), c))
        .collect()
}

/// (1.2.1) Domain -> ID of the stored certificate serving it: a domain with an ACME route
/// whose selected certificate is `loaded`. Empty when no stored certificate is in use.
fn stored_certificates<T>(
    routes: &[ResolvedRoute],
    loaded: &BTreeMap<&str, T>,
) -> BTreeMap<String, String> {
    let mut out = BTreeMap::new();
    for r in routes
        .iter()
        .filter(|r| !r.domain.is_empty() && r.https == Https::Bool(true))
    {
        if let Some(id) = r
            .certificate
            .as_deref()
            .filter(|id| loaded.contains_key(id))
        {
            out.entry(r.domain.clone())
                .or_insert_with(|| id.to_string());
        }
    }
    out
}

fn certificate_tag(id: &str) -> String {
    format!("nca:{id}")
}

fn render_with<T>(
    routes: &[ResolvedRoute],
    admin: &str,
    resolver: SocketAddr,
    wake: SocketAddr,
    loaded: &BTreeMap<&str, T>,
) -> Value {
    // (1.2.1) Domain -> stored certificate. When it is empty every `stored` branch below is
    // skipped and the config is byte for byte the 1.2.0 one.
    let stored = stored_certificates(routes, loaded);
    // Longest path first within a domain, so the most specific route wins.
    let mut sorted: Vec<&ResolvedRoute> = routes.iter().filter(|r| !r.domain.is_empty()).collect();
    sorted.sort_by(|a, b| {
        a.domain
            .cmp(&b.domain)
            .then(
                b.path
                    .trim_end_matches('/')
                    .len()
                    .cmp(&a.path.trim_end_matches('/').len()),
            )
            .then(a.name.cmp(&b.name))
    });
    let route = |r: &ResolvedRoute| proxy_route(r, resolver);

    let mut http_routes: Vec<Value> = Vec::new();
    let mut https_routes: Vec<Value> = Vec::new();
    // (1.2.2) The error routes, in the same order, and the named routes they invoke.
    let mut http_errors: Vec<Value> = Vec::new();
    let mut https_errors: Vec<Value> = Vec::new();
    let mut http_named = serde_json::Map::new();
    let mut https_named = serde_json::Map::new();
    // Domain -> issuer for the HTTPS ones (a domain with both kinds of routes takes the
    // stronger: ACME over internal).
    let mut tls: BTreeMap<String, Https> = BTreeMap::new();
    for r in &sorted {
        let (error_route, (name, named)) = wake_route(r, resolver, wake);
        match r.https {
            Https::Bool(false) => {
                http_routes.push(route(r));
                http_errors.push(error_route);
                http_named.insert(name, named);
            }
            h => {
                https_routes.push(route(r));
                https_errors.push(error_route);
                https_named.insert(name, named);
                let e = tls.entry(r.domain.clone()).or_insert(h);
                if h == Https::Bool(true) {
                    *e = h;
                }
            }
        }
    }
    // Plain-HTTP requests for HTTPS domains are redirected (Caddy's automatic redirects are
    // off so this order is ours: HTTP routes first, then redirects, then 404).
    let redirect_hosts: Vec<&String> = tls
        .keys()
        .filter(|d| {
            !sorted
                .iter()
                .any(|r| &r.domain == *d && r.https == Https::Bool(false))
        })
        .collect();
    if !redirect_hosts.is_empty() {
        http_routes.push(json!({
            "match": [{"host": redirect_hosts}],
            "handle": [{
                "handler": "static_response",
                "status_code": 308,
                "headers": {"Location": ["https://{http.request.host}{http.request.uri}"]},
            }],
            "terminal": true,
        }));
    }
    let not_found = json!({"handle": [{"handler": "static_response", "status_code": 404}]});
    http_routes.push(not_found.clone());

    let mut servers = serde_json::Map::new();
    let mut http = json!({
        "listen": [":80"],
        "routes": http_routes,
        "automatic_https": {"disable": true},
    });
    if !http_errors.is_empty() {
        http["errors"] = json!({"routes": http_errors});
        http["named_routes"] = Value::Object(http_named);
    }
    servers.insert("nca_http".into(), http);
    if !https_routes.is_empty() {
        https_routes.push(not_found);
        let mut https = json!({
            "listen": [":443"],
            "routes": https_routes,
            "automatic_https": {"disable_redirects": true},
            "errors": {"routes": https_errors},
            "named_routes": https_named,
        });
        if !stored.is_empty() {
            // Caddy manages no certificate for these domains; their handshakes take the
            // loaded file tagged with the certificate's ID. The catch-all `{}` keeps Caddy's
            // default selection for every other name (see `automate` below).
            https["automatic_https"]["skip_certificates"] =
                json!(stored.keys().collect::<Vec<_>>());
            let mut by_id: BTreeMap<&str, Vec<&str>> = BTreeMap::new();
            for (domain, id) in &stored {
                by_id.entry(id.as_str()).or_default().push(domain.as_str());
            }
            let mut policies: Vec<Value> = by_id
                .iter()
                .map(|(id, domains)| {
                    json!({
                        "match": {"sni": domains},
                        "certificate_selection": {"any_tag": [certificate_tag(id)]},
                    })
                })
                .collect();
            policies.push(json!({}));
            https["tls_connection_policies"] = json!(policies);
        }
        servers.insert("nca_https".into(), https);
    }

    let internal: Vec<&String> = tls
        .iter()
        .filter(|(_, h)| **h == Https::Named(HttpsNamed::Internal))
        .map(|(d, _)| d)
        .collect();
    // A domain served by a stored certificate is not an ACME subject.
    let acme: Vec<&String> = tls
        .iter()
        .filter(|(d, h)| **h == Https::Bool(true) && !stored.contains_key(d.as_str()))
        .map(|(d, _)| d)
        .collect();
    let mut policies = Vec::new();
    if !internal.is_empty() {
        policies.push(json!({"subjects": internal, "issuers": [{"module": "internal"}]}));
    }
    if !acme.is_empty() {
        policies.push(json!({"subjects": acme, "issuers": [{"module": "acme"}]}));
    }

    let mut apps = serde_json::Map::new();
    // (1.2.2) Per-host request counters: each ingress daemon reads them to report when the
    // apps of each route domain last had a request (`machine::route_activity`). Without
    // `observe_catchall_hosts`, Caddy counts a `Host` with a port under `_other`, and an app
    // whose clients send one would look idle and go to sleep.
    apps.insert(
        "http".into(),
        json!({
            "metrics": {"per_host": true, "observe_catchall_hosts": true},
            "servers": servers,
        }),
    );
    if stored.is_empty() {
        // 1.2.0.
        if !policies.is_empty() {
            apps.insert("tls".into(), json!({"automation": {"policies": policies}}));
        }
    } else {
        let ids: BTreeSet<&String> = stored.values().collect();
        let load_files: Vec<Value> = ids
            .iter()
            .map(|id| {
                json!({
                    "certificate": format!("{CERTS_MOUNT}/{id}/{CHAIN_FILE}"),
                    "key": format!("{CERTS_MOUNT}/{id}/{KEY_FILE}"),
                    "tags": [certificate_tag(id)],
                })
            })
            .collect();
        // Every other HTTPS domain is named for management: Caddy's automatic HTTPS skips a
        // name that a loaded certificate (a stored wildcard) already covers, and the catch-all
        // connection policy would then serve that stored leaf. Its own managed certificate
        // is an exact match, which wins over the wildcard.
        let managed: Vec<&String> = tls
            .keys()
            .filter(|d| !stored.contains_key(d.as_str()))
            .collect();
        let mut tls = json!({"certificates": {"load_files": load_files}});
        if !managed.is_empty() {
            tls["certificates"]["automate"] = json!(managed);
        }
        if !policies.is_empty() {
            tls["automation"] = json!({"policies": policies});
        }
        apps.insert("tls".into(), tls);
    }
    json!({
        "admin": {"listen": admin},
        "apps": apps,
    })
}

#[async_trait]
impl Proxy for Caddy {
    /// Makes the proxy serve `routes` with their ready pods, and returns once it does:
    ///
    /// 1. the resolver's hosts file gets the routes' pods (rewritten only when they changed), and
    ///    [`ABSENT`] for a route without one if Caddy has had a config that handles it for
    ///    [`OLD_REQUESTS`], which is never so in the first load after an update;
    /// 2. the resolver answers that file (it is started when it does not answer);
    /// 3. Caddy gets the config of the routes (a no-op when they did not change; Caddy is
    ///    started when it does not answer), after the file, so a new route's first lookup
    ///    finds its pods;
    ///
    /// One full Caddy refresh after step 2 every lookup Caddy uses was answered from the new
    /// file ([`Proxy::settled_at`]).
    ///
    /// (1.2.1) Before the config is posted, the files of each stored certificate a route uses
    /// are written under `caddy_dir()/certs/<id>/`; after it loaded, the directories of the
    /// others are removed. A certificate whose files cannot be written is left out (its
    /// routes render as without one) and the load goes on.
    async fn load(
        &self,
        routes: &[ResolvedRoute],
        certificates: &[LoadedCertificate],
    ) -> Result<()> {
        let dir = self.prepare_resolver_dir().await?;
        if !IMAGES_CHECKED.load(std::sync::atomic::Ordering::Acquire) {
            match self.replace_outdated().await {
                Ok(()) => IMAGES_CHECKED.store(true, std::sync::atomic::Ordering::Release),
                Err(e) => tracing::warn!(error = %e, "cannot replace an outdated proxy container"),
            }
        }
        self.find_config().await;
        {
            let mut inputs = self.hosts.lock().await;
            inputs.pods = Some(upstream_pods(routes));
            let from = self.lookups().absent_from;
            inputs.absent = from.is_some_and(|from| from <= Instant::now());
            self.write_hosts(&dir, &inputs).await?;
        }

        let mut loaded = usable_certificates(certificates);
        let used: BTreeSet<String> = stored_certificates(routes, &loaded).into_values().collect();
        loaded.retain(|id, _| used.contains(*id));
        let certs_dir = self.cfg.caddy_dir().join(CERTS_DIR);
        let mut written = BTreeMap::new();
        for (id, cert) in loaded {
            match write_certificate(&certs_dir, cert).await {
                Ok(()) => {
                    written.insert(id, ());
                }
                Err(e) => {
                    tracing::warn!(certificate = %id, error = %e, "cannot write a stored certificate's files; its routes are loaded without it")
                }
            }
        }

        let admin = self.cfg.caddy_admin.to_string();
        let config = render_with(
            routes,
            &admin,
            self.resolver_addr(),
            self.cfg.wake_listen,
            &written,
        );
        let config = self.config(routes, config).await;
        let config = serde_json::to_vec(&config)?;
        let handled = handles_absent(&config);
        self.post_config(config, routes.len()).await?;
        self.lookups().posted();
        let unknown = self.lookups().absent_from.is_none();
        if handled && unknown && self.saved_config_age().await.is_some() {
            self.lookups().absent_from = Some(Instant::now() + OLD_REQUESTS);
        }
        remove_unused_certificates(&certs_dir, &written).await;
        Ok(())
    }

    fn settled_at(&self) -> Instant {
        self.lookups().settled
    }

    /// Rewrites the hosts file of the last load without the pods in `unreachable` (each
    /// route keeps them when it has no other), and returns once the resolver serves it. The
    /// config is not touched. Before the first load of this process it only keeps the set.
    async fn leave_out(&self, unreachable: &BTreeSet<Ipv4Net>) -> Result<()> {
        let mut inputs = self.hosts.lock().await;
        inputs.unreachable = unreachable.clone();
        if inputs.pods.is_some() {
            let dir = self.prepare_resolver_dir().await?;
            self.write_hosts(&dir, &inputs).await?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn unreachable_pods_are_left_out_while_the_route_keeps_another() {
        let ip = |s: &str| s.parse::<IpAddr>().unwrap();
        let mut pods = UpstreamPods::new();
        // Pods on this machine (10.0.1.0/24) and on machines 2 and 3.
        pods.insert("a".into(), [ip("10.0.2.5"), ip("10.0.3.5")].into());
        pods.insert("b".into(), [ip("10.0.3.6"), ip("10.0.3.7")].into());
        pods.insert("c".into(), [ip("10.0.1.4"), ip("10.0.3.8")].into());
        let none = BTreeSet::new();
        let m3: BTreeSet<Ipv4Net> = ["10.0.3.0/24".parse().unwrap()].into();
        let m2_m3: BTreeSet<Ipv4Net> =
            ["10.0.2.0/24".parse().unwrap(), m3.first().copied().unwrap()].into();
        assert_eq!(
            hosts_body(&pods, &none),
            "10.0.2.5 a\n10.0.3.5 a\n10.0.3.6 b\n10.0.3.7 b\n10.0.1.4 c\n10.0.3.8 c\n"
        );
        // Machine 3 is left out where another pod stays; route `b` has only its pods: kept.
        assert_eq!(
            hosts_body(&pods, &m3),
            "10.0.2.5 a\n10.0.3.6 b\n10.0.3.7 b\n10.0.1.4 c\n"
        );
        // Both remote machines: `a` keeps both, `c` keeps its local pod.
        assert_eq!(
            hosts_body(&pods, &m2_m3),
            "10.0.2.5 a\n10.0.3.5 a\n10.0.3.6 b\n10.0.3.7 b\n10.0.1.4 c\n"
        );
    }
}
