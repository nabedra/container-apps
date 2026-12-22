//! (1.2.5) A pod's network, made by `nca` and not by Docker.
//!
//! Docker's own bridge network is more than half of a pod's start: a hook program, the rules of
//! its resolver, some twenty syncs of its network databases. So a pod is a container without a
//! network for Docker, run through [`SCRIPT`]: an OCI runtime that is Docker's own `runc` with
//! one step more, the pod's interface, between the making of the container and the start of its
//! program. The interface is a port of the same bridge, with the address, MAC, MTU, routes,
//! `/etc/hosts` and `/etc/resolv.conf` Docker would have given it, and its guard
//! ([`crate::net::ports`]) is there before the program is.
//!
//! Most of that step does not need the container: the daemon makes the network while Docker makes
//! the container ([`Docker::prepare_network`]), and the script only puts the container into it.
//! The script does all of it itself where there is none, as in a start without the daemon.
//!
//! What the script needs to know of a pod is an annotation Docker keeps with the container, and
//! the script does not need this program: a pod starts again after a reboot, and under a daemon
//! of 1.2.4. A later version of the script has to read the annotations of this one.
//!
//! Where any of this cannot be, pods are on Docker's network as before.

use super::*;
use crate::NodeConfig;
use crate::net::netlink::{self, PodCable};
use crate::net::{overlay::MTU, ports};
use crate::types::Ipv4Net;
use std::net::IpAddr;
use std::os::unix::fs::MetadataExt;
use std::path::Path;
use std::process::Command;
use std::sync::atomic::{AtomicU32, Ordering};

const SCRIPT: &str = include_str!("pod_runtime.sh");
/// Its name in Docker's configuration. A container keeps the name of its runtime for life.
const NAME: &str = "nca-runc";
const ANNOTATION: &str = "nca.net";
const DAEMON_JSON: &str = "/etc/docker/daemon.json";
const DOCKER_UNIT: &str = "docker.service";
/// Annotations came with Docker Engine 24.
const API: (u32, u32) = (1, 43);
/// How long Docker may take to read its configuration again.
const RELOAD_TIMEOUT: Duration = Duration::from_secs(10);
/// How often this run asks again a Docker that does not answer.
const RETRY: Duration = Duration::from_secs(5);
/// Pods in a row that started on Docker's network after they had failed on ours: then ours is
/// not used again until the daemon starts.
const MAX_FAILURES: u32 = 3;
/// A network younger than this may belong to a container that a list just missed.
const LISTED_BY_THEN: Duration = Duration::from_secs(60);
/// `StartedAt` of a container that was never started.
const NEVER: &str = "0001-01-01T00:00:00Z";
/// What an error of the script starts with.
const FAILED: &str = "nca: the pod";
/// Where the script finds the network of a container, by its id: a note for one start, with the
/// path, the identity (device and inode), the index of the cable and the address. The path alone
/// is not enough: after this daemon it can lead to another pod's network.
const READY: &str = "/run/nca/network-";

/// Whether pods get their network from us.
#[derive(Default)]
pub(super) struct PodRuntime {
    ready: std::sync::atomic::AtomicBool,
    failures: AtomicU32,
    /// The bridge, and whether pods are bound to their addresses. Set before `ready`.
    host: std::sync::OnceLock<(String, bool)>,
    /// The networks of the containers that were made and not started yet, by container.
    networks: std::sync::Mutex<std::collections::HashMap<String, Network>>,
}

/// A pod on our network.
pub(super) struct OwnNetwork {
    /// What the script has to know of it.
    pub(super) annotation: String,
    cable: PodCable,
}

/// The network of a pod whose container is not started yet. The kernel removes it when this
/// goes, or the daemon does, unless a container is in it by then.
pub(super) struct Network {
    namespace: std::fs::File,
    index: u32,
    cable: PodCable,
    made: Instant,
    /// The file the script finds it by.
    named: Option<PathBuf>,
}

impl Network {
    /// Its name for another process.
    fn path(&self) -> String {
        let fd = std::os::fd::AsRawFd::as_raw_fd(&self.namespace);
        format!("/proc/{}/fd/{fd}", std::process::id())
    }
}

impl Drop for Network {
    fn drop(&mut self) {
        if let Some(named) = &self.named {
            let _ = std::fs::remove_file(named);
        }
    }
}

impl PodRuntime {
    fn networks(&self) -> std::sync::MutexGuard<'_, std::collections::HashMap<String, Network>> {
        self.networks
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
    }

    pub(super) fn take(&self, id: &str) -> Option<Network> {
        self.networks().remove(id)
    }

    /// Lets go of the networks whose containers someone removed before their start.
    pub(super) fn keep(&self, listed: &std::collections::HashSet<String>) {
        self.networks()
            .retain(|id, network| listed.contains(id) || network.made.elapsed() < LISTED_BY_THEN);
    }

    fn ready(&self) -> bool {
        self.ready.load(Ordering::Acquire) && self.failures.load(Ordering::Relaxed) < MAX_FAILURES
    }
}

/// Whether `e` says that our runtime is what failed or is missing, not the pod.
fn ours(e: &Error) -> bool {
    e.message.contains(FAILED) || e.message.contains("unknown or invalid runtime name")
}

/// Whether `e` is Docker's own answer. Without one, after a timeout or on a broken connection,
/// Docker may still be starting the container.
fn answered(e: &Error) -> bool {
    e.message
        .strip_prefix("docker: ")
        .is_some_and(|answer| answer.starts_with(|c: char| c.is_ascii_digit()))
}

impl Docker {
    /// Has Docker know the runtime and uses it from then on. Once for each run of the daemon,
    /// so also after an update.
    pub async fn provide_pod_runtime(&self, cfg: &NodeConfig) {
        let info = loop {
            match self.call_json("GET", "/info", None).await {
                Ok(info) => break info,
                Err(_) => tokio::time::sleep(RETRY).await,
            }
        };
        match self.provide(cfg, &info).await {
            Ok(()) => {
                self.pods.ready.store(true, Ordering::Release);
                if let Err(e) = self.sweep_pod_files(pod_files(cfg)).await {
                    tracing::debug!("files of pods that are gone: {e}");
                }
            }
            Err(e) => tracing::info!("pods use Docker's network, which starts slower: {e}"),
        }
    }

    /// Removes the files of the containers that ended without the runtime being told, as in a
    /// power loss, and are gone since.
    async fn sweep_pod_files(&self, dir: PathBuf) -> Result<()> {
        let from = dir.clone();
        // Read before the containers are: whatever starts meanwhile is not in it.
        let kept: Vec<PathBuf> = blocking(move || match std::fs::read_dir(from) {
            Ok(entries) => Ok(entries.filter_map(|e| Some(e.ok()?.path())).collect()),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(Vec::new()),
            Err(e) => Err(e.into()),
        })
        .await?;
        if kept.is_empty() {
            return Ok(());
        }
        let containers = self
            .call_json("GET", "/containers/json?all=true", None)
            .await?;
        let containers = containers
            .as_array()
            .ok_or_else(|| Error::unavailable("docker: unexpected container list"))?;
        let live: std::collections::HashSet<PathBuf> = containers
            .iter()
            .filter_map(|c| Some(dir.join(c["Id"].as_str()?)))
            .collect();
        blocking(move || {
            for gone in kept.iter().filter(|path| !live.contains(*path)) {
                std::fs::remove_dir_all(gone)?;
            }
            Ok(())
        })
        .await
    }

    async fn provide(&self, cfg: &NodeConfig, info: &Value) -> Result<()> {
        let version = self.call_json("GET", "/version", None).await?;
        if version["ApiVersion"]
            .as_str()
            .and_then(api_version)
            .is_none_or(|v| v < API)
        {
            return Err(Error::unavailable("Docker Engine is older than 24.0"));
        }
        // An operator's own default runtime (one for GPUs) is there for the pods too.
        if info["DefaultRuntime"] != "runc" {
            return Err(Error::unavailable("Docker's default runtime is not runc"));
        }
        for option in info["SecurityOptions"].as_array().into_iter().flatten() {
            let option = option.as_str().unwrap_or_default();
            if ["name=selinux", "name=userns", "name=rootless"]
                .iter()
                .any(|name| option.starts_with(name))
            {
                return Err(Error::unavailable(format!("Docker runs with {option}")));
            }
        }
        let plain = |p: &&str| {
            p.bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"/._-".contains(&b))
        };
        let runc = info["Runtimes"]["runc"]["path"]
            .as_str()
            .filter(plain)
            .ok_or_else(|| Error::unavailable("Docker does not name its runc"))?;
        let files = pod_files(cfg);
        let files = files
            .to_str()
            .filter(plain)
            .ok_or_else(|| Error::unavailable("the data directory's name has odd characters"))?;
        crate::net::valid_ifname(&cfg.bridge_device)?;
        let guarded = ports::supported().await;
        let guard = if guarded {
            ports::template()
        } else {
            String::new()
        };
        let _ = self.pods.host.set((cfg.bridge_device.clone(), guarded));
        let script = SCRIPT
            .replace("@RUNTIME@", runc)
            .replace("@PODS@", files)
            .replace("@ANNOTATION@", ANNOTATION)
            .replace("@FAILED@", FAILED)
            .replace("@BRIDGE@", &cfg.bridge_device)
            .replace("@MTU@", &MTU.to_string())
            .replace("@GUARD@", guard.trim_end())
            .replace("@RESOLVER@", &resolver("$gateway"))
            .replace("@READY@", READY);
        let path = script_path(cfg);
        let listed = info["Runtimes"][NAME]["path"].as_str() == path.to_str();
        let changed = blocking(move || {
            forget_notes()?;
            std::fs::create_dir_all(path.parent().unwrap_or(Path::new("/")))?;
            crate::install::write_if_changed(&path, script.as_bytes(), 0o755)?;
            // Docker lists one that has left its file until it starts again.
            let (_, settings) = daemon_json()?;
            let kept = settings.get("runtimes").and_then(|r| r.get(NAME)).is_some();
            if listed && kept {
                return Ok(None);
            }
            register(&path).map(Some)
        })
        .await?;
        let Some(before) = changed else {
            return Ok(());
        };
        let deadline = Instant::now() + RELOAD_TIMEOUT;
        while Instant::now() < deadline {
            let info = self.call_json("GET", "/info", None).await?;
            if info["Runtimes"].get(NAME).is_some() {
                return Ok(());
            }
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
        blocking(move || restore(before)).await?;
        Err(Error::unavailable("Docker refused another runtime"))
    }

    /// The pod's network, `None` for a container on Docker's.
    pub(super) fn own_network(&self, spec: &ContainerSpec) -> Option<OwnNetwork> {
        let (ip, block) = (spec.ip?, spec.block?);
        let Some(IpAddr::V4(gateway)) = spec.dns.first() else {
            return None;
        };
        if !self.pods.ready() {
            return None;
        }
        let device = ports::device(ip);
        let [a, b, c, d] = ip.octets();
        let cable = PodCable {
            bridge: self.pods.host.get()?.0.clone(),
            host_device: device.clone(),
            pod_device: "eth0".into(),
            mac: [0x02, 0x42, a, b, c, d],
            address: Ipv4Net::new(ip, block.prefix_len()).ok()?,
            gateway: *gateway,
            mtu: MTU,
        };
        let mac = mac_text(cable.mac);
        let fingerprint = ports::fingerprint(&device, ip, &mac);
        let prefix = block.prefix_len();
        let host = &spec.hostname;
        Some(OwnNetwork {
            annotation: format!("{device} {ip}/{prefix} {gateway} {mac} {fingerprint} {host}"),
            cable,
        })
    }

    /// Makes a pod's network ahead of its container's start. `None` leaves it to the script.
    pub(super) async fn prepare_network(&self, own: Option<OwnNetwork>) -> Option<Network> {
        let cable = own?.cable;
        let device = &cable.host_device;
        // Of a container with this address that was made and has gone without a start.
        self.pods
            .networks()
            .retain(|_, network| network.cable.host_device != *device);
        // The pod before this one may still run: its cable goes when the script says so.
        if Path::new("/sys/class/net").join(device).exists() {
            return None;
        }
        let made = async {
            let (namespace, index) = netlink::pod_network(cable.clone()).await?;
            let network = Network {
                namespace,
                index,
                cable,
                made: Instant::now(),
                named: None,
            };
            let net = format!("--net={}", network.path());
            let resolver = resolver(&network.cable.gateway.to_string());
            let args = [&net, "nft", "-f", "-"].map(String::from);
            crate::net::run("nsenter", &args, Some(resolver.as_bytes())).await?;
            Ok::<_, Error>(network)
        };
        made.await
            .inspect_err(|e| tracing::debug!("a pod's network is not made ahead: {e}"))
            .ok()
    }

    /// Lets the script find the network of the container `id`, bound to its address by then.
    pub(super) async fn hand_over(&self, id: &ContainerId, mut network: Network) {
        let cable = &network.cable;
        let (ip, mac) = (cable.address.addr(), mac_text(cable.mac));
        let bound = if self.pods.host.get().is_some_and(|(_, guarded)| *guarded) {
            ports::bind(&id.0, cable.host_device.clone(), network.index, ip, mac).await
        } else {
            Ok(())
        };
        let named = PathBuf::from(format!("{READY}{}", id.0));
        network.named = Some(named.clone());
        let noted = bound.and_then(|()| {
            let is = network.namespace.metadata()?;
            let (path, address) = (network.path(), network.cable.address);
            let note = format!(
                "{path} {}:{} {} {address}\n",
                is.dev(),
                is.ino(),
                network.index
            );
            Ok(std::fs::write(named, note)?)
        });
        match noted {
            Ok(()) => drop(self.pods.networks().insert(id.0.clone(), network)),
            Err(e) => tracing::debug!(container = %id.0, "its network is made at its start: {e}"),
        }
    }

    /// Starts a container this daemon just created. One that Docker refuses to start on our
    /// network gets one try on Docker's: if that starts it, ours was at fault; if not, the pod
    /// is, in Docker's words. Only one whose program never ran: a job runs once.
    pub(super) async fn start_pod(
        &self,
        spec: &ContainerSpec,
        id: ContainerId,
    ) -> Result<ContainerId> {
        let Err(e) = self.start(&id).await else {
            self.pods.failures.store(0, Ordering::Relaxed);
            return Ok(id);
        };
        if !ours(&e) {
            let inspect = format!("/containers/{}/json", check_name(&id.0)?);
            let info = self.call_json("GET", &inspect, None).await?;
            let state = &info["State"];
            let never_ran = state["Status"] == "created" && state["StartedAt"] == NEVER;
            if info["HostConfig"]["Runtime"] != NAME || !answered(&e) || !never_ran {
                return Err(e);
            }
        }
        self.remove(&id).await?;
        let id = self.create(&on_docker_network(spec)).await?;
        self.start(&id).await?;
        let failures = self.pods.failures.fetch_add(1, Ordering::Relaxed) + 1;
        tracing::warn!(
            container = %spec.name, failures,
            "the pod started only on Docker's network, which is slower: {}", e.message
        );
        Ok(id)
    }

    /// Whether creating a container failed because the operator took our runtime out of
    /// Docker's configuration. Then it is not used again until the daemon starts.
    pub(super) fn runtime_is_gone(&self, e: &Error) -> bool {
        let gone = ours(e);
        if gone {
            self.pods.ready.store(false, Ordering::Release);
            tracing::warn!("pods use Docker's network from here on: {}", e.message);
        }
        gone
    }

    /// A container that cannot start because our runtime is at fault never will: it goes, and
    /// the pod gets a new one.
    pub(super) async fn drop_unstartable(&self, id: &str, e: &Error) {
        if ours(e) {
            tracing::warn!(container = %id, "the container is made again: {}", e.message);
            let _ = self.remove(&ContainerId(id.into())).await;
        }
    }
}

/// The settings that make a container a pod on our network.
pub(super) fn use_own_network(spec: &ContainerSpec, network: &str, body: &mut Value) {
    body["NetworkDisabled"] = json!(true);
    body["Labels"][labels::IP] = json!(spec.ip);
    let host = &mut body["HostConfig"];
    host["NetworkMode"] = json!("none");
    host["Runtime"] = json!(NAME);
    host["Annotations"] = json!({ (ANNOTATION): network });
}

/// The same container, on Docker's network.
pub(super) fn on_docker_network(spec: &ContainerSpec) -> ContainerSpec {
    ContainerSpec {
        block: None,
        ..spec.clone()
    }
}

/// Bytes received and sent by the pod at `ip`, from the host's end of its cable.
pub(super) fn traffic(ip: Ipv4Addr) -> (u64, u64) {
    let read = |counter: &str| {
        let path = format!(
            "/sys/class/net/{}/statistics/{counter}_bytes",
            ports::device(ip)
        );
        let text = std::fs::read_to_string(path).unwrap_or_default();
        text.trim().parse().unwrap_or(0)
    };
    // What the pod receives, its host's end sends.
    (read("tx"), read("rx"))
}

/// Removes the notes a daemon before this one left.
fn forget_notes() -> Result<()> {
    let (dir, prefix) = READY.rsplit_once('/').unwrap_or_default();
    let entries = match std::fs::read_dir(dir) {
        Ok(entries) => entries,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(()),
        Err(e) => return Err(e.into()),
    };
    for entry in entries {
        let entry = entry?;
        if entry.file_name().to_string_lossy().starts_with(prefix) {
            std::fs::remove_file(entry.path())?;
        }
    }
    Ok(())
}

fn mac_text(mac: [u8; 6]) -> String {
    mac.map(|byte| format!("{byte:02x}")).join(":")
}

/// The resolver Docker gives a container, in the pod's namespace: some programs have its
/// address in their settings.
fn resolver(gateway: &str) -> String {
    format!(
        "\
table ip nca_dns {{
    # What lets the answers in would let the pod's neighbours at its localhost.
    chain in {{
        type filter hook prerouting priority raw;
        iifname eth0 ip daddr 127.0.0.0/8 drop
    }}
    chain out {{
        type nat hook output priority -100;
        ip daddr 127.0.0.11 meta l4proto {{ tcp, udp }} th dport 53 dnat to {gateway}
    }}
    chain post {{
        type nat hook postrouting priority 100;
        ip saddr 127.0.0.0/8 ip daddr {gateway} masquerade
    }}
}}"
    )
}

async fn blocking<T: Send + 'static>(f: impl FnOnce() -> Result<T> + Send + 'static) -> Result<T> {
    crate::probe::blocking(f).await.map_err(Error::internal)?
}

fn script_path(cfg: &NodeConfig) -> PathBuf {
    cfg.data_dir.join("runtime").join(NAME)
}

/// Each pod's `/etc/hosts`, `/etc/hostname` and `/etc/resolv.conf`, by container.
fn pod_files(cfg: &NodeConfig) -> PathBuf {
    cfg.data_dir.join("runtime").join("pods")
}

/// The configuration of Docker, `None` without a file.
type DaemonJson = Option<Vec<u8>>;

fn daemon_json() -> Result<(DaemonJson, serde_json::Map<String, Value>)> {
    let bytes = match std::fs::read(DAEMON_JSON) {
        Ok(bytes) => Some(bytes),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => None,
        Err(e) => return Err(Error::unavailable(format!("{DAEMON_JSON}: {e}"))),
    };
    let text = bytes.as_deref().unwrap_or(b"{}");
    let settings = if text.trim_ascii().is_empty() {
        Default::default()
    } else {
        serde_json::from_slice(text)
            .map_err(|e| Error::unavailable(format!("{DAEMON_JSON}: {e}")))?
    };
    Ok((bytes, settings))
}

/// Writes Docker's configuration (`None`: removes the file) and has Docker read it. Docker
/// keeps running, and so does every container.
fn restore(content: DaemonJson) -> Result<()> {
    // Through a link: the file an operator's tools manage stays where it is.
    let path = std::fs::canonicalize(DAEMON_JSON).unwrap_or_else(|_| DAEMON_JSON.into());
    match content {
        Some(bytes) => {
            let mode = std::fs::metadata(&path).map_or(0o644, |m| {
                std::os::unix::fs::PermissionsExt::mode(&m.permissions()) & 0o777
            });
            std::fs::create_dir_all(path.parent().unwrap_or(Path::new("/")))?;
            crate::install::write_if_changed(&path, &bytes, mode)?;
        }
        None => std::fs::remove_file(&path)?,
    }
    crate::install::systemctl(&["reload", DOCKER_UNIT])
}

/// Adds the runtime to Docker's configuration and returns what the file held before.
fn register(script: &Path) -> Result<DaemonJson> {
    // Docker does not start again with a runtime in its file and one among its arguments, or
    // reads another file: found out before the file changes, whatever happens after.
    let show = Command::new("systemctl")
        .args(["show", "--property=MainPID", "--value", DOCKER_UNIT])
        .output()?;
    let pid = String::from_utf8_lossy(&show.stdout).trim().to_string();
    let arguments = match pid.as_str() {
        "" | "0" => return Err(Error::unavailable("Docker is not the unit docker.service")),
        pid => std::fs::read(format!("/proc/{pid}/cmdline"))?,
    };
    let arguments = String::from_utf8_lossy(&arguments).replace('\0', " ");
    if ["--add-runtime", "--config-file"]
        .iter()
        .any(|flag| arguments.contains(flag))
    {
        return Err(Error::unavailable(
            "Docker takes its runtimes from its command line",
        ));
    }
    let (before, mut settings) = daemon_json()?;
    settings
        .entry("runtimes")
        .or_insert_with(|| json!({}))
        .as_object_mut()
        .ok_or_else(|| Error::unavailable(format!("{DAEMON_JSON}: runtimes is not an object")))?
        .insert(NAME.into(), json!({"path": script}));
    restore(Some(serde_json::to_vec_pretty(&settings)?))?;
    Ok(before)
}

/// Takes the runtime out of Docker's configuration, for a machine whose daemon goes and that has
/// no pod. Returns whether it was there.
pub(crate) fn unregister(cfg: &NodeConfig) -> Result<bool> {
    let (_, mut settings) = daemon_json()?;
    let runtimes = settings.get_mut("runtimes").and_then(Value::as_object_mut);
    let Some(runtimes) = runtimes.filter(|r| r.contains_key(NAME)) else {
        return Ok(false);
    };
    runtimes.remove(NAME);
    if runtimes.is_empty() {
        settings.remove("runtimes");
    }
    let content = (!settings.is_empty()).then(|| serde_json::to_vec_pretty(&settings));
    restore(content.transpose()?)?;
    let _ = std::fs::remove_file(script_path(cfg));
    Ok(true)
}

/// Whether a container still has our runtime: it could not be stopped without it.
pub(crate) async fn in_use(cfg: &NodeConfig) -> Result<bool> {
    let docker = Docker::new(cfg.docker_socket.clone());
    let filter = encode(&json!({"label": [labels::IP]}).to_string());
    let path = format!("/containers/json?all=true&filters={filter}");
    let found = docker.call_json("GET", &path, None).await?;
    Ok(found.as_array().is_some_and(|c| !c.is_empty()))
}
