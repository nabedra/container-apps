//! The service manager owns the engine. A daemon restart leaves the unit,
//! the serialised identity and the guest's sockets intact.
use super::{BootOptions, Spec, Vm, disk, invalid, property_path, run, step};
use crate::{api::client::Client, update::sandbox::Runtime};
use serde_json::{Value, json};
use std::fs;
use std::io::{self, Result};
use std::os::fd::AsRawFd;
use std::os::unix::fs::{FileTypeExt, MetadataExt, OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::process::Command;
use std::time::Duration;
use tokio::net::UnixStream;
use tokio::sync::Semaphore;
use tokio::time::{Instant, sleep, timeout};

/// Room for file pages above the limit that slows the engine down.
const FILE_ROOM: u64 = 256 << 20;

/// systemd starts no unit while requests wait, so without a limit the first of
/// many sandboxes would wait for the request of the last.
static REQUESTS: Semaphore = Semaphore::const_new(2);

/// The service cgroup also pays for the VMM, vCPU threads and host/KVM
/// page tables. This bounded overhead comes from the machine system reserve.
/// The engine's guest RAM configuration always uses the unmodified request.
///
/// The kernel charges the engine for the file pages of its disk and of its
/// memory file too, and can't reclaim them before they are on disk. With one
/// hard limit, a guest that uses all of its RAM gets killed for writing to its
/// disk. So the first limit only slows the engine until pages are written, and
/// the hard one is `FILE_ROOM` above it. The bound is fixed because the first
/// limit holds the engine near itself whatever the guest's size. The guest
/// can't use this room as RAM.
pub(super) fn memory_limits(memory: u64, cpu: u32) -> Result<[String; 2]> {
    // At most the proportional part of the default system reserve, rounded
    // down to a host page. This also bounds a fleet of very small guests.
    let overhead =
        ((32 << 20) + (u64::from(cpu) << 20) + memory / 128).min(memory / 20) / 4096 * 4096;
    let high = memory.checked_add(overhead);
    match (high, high.and_then(|h| h.checked_add(FILE_ROOM))) {
        (Some(high), Some(max)) => Ok([format!("MemoryHigh={high}"), format!("MemoryMax={max}")]),
        _ => Err(invalid("sandbox memory limit overflows")),
    }
}

// v55 returns a JSON array of error messages, outermost first. Only the
// specific CPU and saved-format failures permit a disk restart. Keep engine
// diagnostics (which can include guest input) out of daemon responses.
fn engine_error(op: &str, message: &str) -> io::Error {
    let messages = message
        .split_once(": ")
        .and_then(|(_, body)| serde_json::from_str::<Vec<String>>(body).ok())
        .unwrap_or_default();
    if op == "vm.restore"
        && messages.iter().any(|m| {
            matches!(
                m.as_str(),
                "Error checking cpu feature compatibility"
                    | "Error deserialising VM config snapshot"
                    | "Error deserialising VM state snapshot"
                    | "Could not find VM config snapshot section"
            ) || m.starts_with("Error deserialising: ")
        })
    {
        return io::Error::new(io::ErrorKind::Unsupported, "incompatible VM checkpoint");
    }
    if op == "vm.snapshot"
        && messages
            .iter()
            .any(|m| m == "VM on-demand memory restore is still in progress")
    {
        return io::Error::new(
            io::ErrorKind::WouldBlock,
            "sandbox memory restore in progress",
        );
    }
    // Before the first instruction of a guest there is no input of it to quote.
    // The last messages name the resource that the host refused.
    if matches!(op, "vm.create" | "vm.boot") && !messages.is_empty() {
        let cause = messages[messages.len().saturating_sub(3)..].join(": ");
        return io::Error::other(format!("sandbox engine rejected {op}: {cause}"));
    }
    io::Error::other(format!("sandbox engine rejected {op}"))
}

const CMDLINE: &str = "root=/dev/vdb ro rootfstype=ext4 rootwait init=/nca-guest quiet loglevel=0 tsc=reliable i8042.noaux i8042.nomux i8042.nopnp i8042.nokbd net.ifnames=0 systemd.show_status=false";

impl Vm {
    pub(super) fn unit(&self) -> String {
        format!("nca-sandbox@{}.service", self.id)
    }

    /// One directory per sandbox, outside the data volume and /run, which can
    /// be nodev.
    pub(super) fn devices(&self) -> PathBuf {
        Path::new("/dev/nca-sandbox").join(&self.id)
    }

    fn own_devices(&self, hosts: &[&'static str]) -> Result<Devices> {
        use std::os::unix::ffi::OsStrExt;
        let dir = self.devices();
        if dir.try_exists()? {
            fs::remove_dir_all(&dir)?;
        }
        disk::private(&dir)?;
        let mut devices = Devices(dir, Vec::new());
        let meta = devices.0.symlink_metadata()?;
        if !meta.is_dir() || meta.uid() != 0 || meta.mode() & 0o077 != 0 {
            return Err(invalid("expected a root-private device directory"));
        }
        for host in hosts {
            let node = fs::metadata(host)?;
            if !node.file_type().is_char_device() {
                return Err(invalid("expected a character device"));
            }
            let path = devices.0.join(host.rsplit('/').next().unwrap());
            let name = std::ffi::CString::new(path.as_os_str().as_bytes())?;
            // SAFETY: name is a valid C string in a host-only directory and
            // the device number is from the kernel's own node.
            if unsafe { libc::mknod(name.as_ptr(), libc::S_IFCHR | 0o600, node.rdev()) } < 0 {
                return Err(io::Error::last_os_error());
            }
            if *host == "/dev/kvm" {
                fs::set_permissions(&path, fs::Permissions::from_mode(0o666))?;
            }
            devices.1.push((host, path));
        }
        Ok(devices)
    }

    fn runtime(&self) -> String {
        format!("nca-{}-{}", self.id, self.incarnation)
    }

    /// Only this VM's snapshot workspace is visible in the jail.
    pub fn snapshot_dir(&self) -> PathBuf {
        self.disk.with_file_name("snapshots")
    }

    pub(super) fn socket_path(&self, name: &str) -> PathBuf {
        Path::new("/run").join(self.runtime()).join(name)
    }

    /// The engine owns its socket directory. Pin the inode, never follow a
    /// substituted symlink when connecting as the host daemon.
    fn pinned_socket(&self, name: &str) -> Result<fs::File> {
        let file = fs::OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_PATH | libc::O_NOFOLLOW)
            .open(self.socket_path(name))?;
        if !file.metadata()?.file_type().is_socket() {
            return Err(invalid("invalid VM socket"));
        }
        Ok(file)
    }

    pub(super) async fn socket(&self, name: &str) -> Result<UnixStream> {
        let file = self.pinned_socket(name)?;
        UnixStream::connect(format!("/proc/self/fd/{}", file.as_raw_fd())).await
    }

    pub(super) async fn request(
        &self,
        method: &str,
        op: &str,
        body: Option<&Value>,
    ) -> Result<Value> {
        let file = self.pinned_socket("api.sock")?;
        let client = Client::local(PathBuf::from(format!("/proc/self/fd/{}", file.as_raw_fd())));
        client
            .request(method, &format!("/api/v1/{op}"), body, &[])
            .await
            .map_err(|e| engine_error(op, &e.message))
    }

    pub(super) async fn running(&self) -> Result<bool> {
        if !self.socket_path("api.sock").try_exists()? {
            return Ok(false);
        }
        let info = timeout(Duration::from_secs(5), self.request("GET", "vm.info", None)).await??;
        if info["state"] == "Paused" {
            // Only called with the lifecycle lock held and a Running
            // identity. A daemon can exit between pause and resume.
            self.request("PUT", "vm.resume", None).await?;
            return Ok(true);
        }
        Ok(info["state"] == "Running")
    }

    /// Adds how systemd saw the engine end. A unit it refuses to start (for
    /// example 216/GROUP or 226/NAMESPACE) has no other trace: it is collected
    /// at once. Only systemd's own exit code and name are read from the journal.
    pub(super) async fn explain(&self, e: io::Error) -> io::Error {
        let unit = format!("UNIT={}", self.unit());
        let ended = tokio::task::spawn_blocking(move || {
            let log = Command::new("journalctl")
                .args(["_PID=1", &unit, "-n", "20", "-o", "cat", "--no-pager", "-q"])
                .stdin(std::process::Stdio::null())
                .output()
                .ok()?;
            String::from_utf8_lossy(&log.stdout)
                .lines()
                .rev()
                // Only the last start of this unit counts.
                .take_while(|line| !line.starts_with("Starting "))
                .find_map(|line| {
                    let status = line.split_once(" process exited, ")?.1;
                    status
                        .bytes()
                        .all(|c| c.is_ascii_alphanumeric() || b"=/, -".contains(&c))
                        .then(|| status.to_owned())
                })
        });
        match ended.await {
            Ok(Some(status)) => io::Error::new(e.kind(), format!("{e} (systemd: engine {status})")),
            _ => e,
        }
    }

    /// Whether the engine's service runs or its start is still queued.
    async fn alive(&self) -> Result<bool> {
        let unit = self.unit();
        let shown = tokio::task::spawn_blocking(move || {
            Command::new("systemctl")
                .args(["show", "-p", "ActiveState", "-p", "Job", &unit])
                .output()
        })
        .await??;
        let shown = String::from_utf8_lossy(&shown.stdout);
        let value = |key| shown.lines().find_map(|line| line.strip_prefix(key));
        match value("ActiveState=") {
            // systemd leaves the job out when there is none.
            Some("inactive" | "failed") => Ok(value("Job=").is_some_and(|job| !job.is_empty())),
            Some("active" | "activating" | "deactivating" | "reloading") => Ok(true),
            _ => Err(io::Error::other(
                "could not determine sandbox service state",
            )),
        }
    }

    pub(super) async fn halt(&self) -> Result<()> {
        if !self.alive().await? {
            return Ok(());
        }
        let unit = self.unit();
        tokio::task::spawn_blocking(move || run(Command::new("systemctl").args(["stop", &unit])))
            .await?
    }

    pub(super) async fn engine(
        &self,
        spec: &Spec,
        runtime: &Runtime,
        options: &BootOptions,
        restore: Option<&str>,
    ) -> Result<()> {
        let dir = self.disk.parent().unwrap();
        let jail = dir.join("jail");
        let snapshots = self.snapshot_dir();
        disk::private(&snapshots)?;
        if !jail.try_exists()? {
            fs::create_dir(&jail)?;
            fs::set_permissions(&jail, fs::Permissions::from_mode(0o755))?;
        }
        // systemd can derive one user for every instance of nca-sandbox@.
        // Pick a fresh short name per launch, independent of the sandbox ID,
        // since DynamicUser reuses an existing account of the same name.
        let account = format!("nca-{}", hex::encode(rand::random::<[u8; 13]>()));
        let mut unit = Command::new("systemd-run");
        unit.args([
            "--collect",
            "--quiet",
            // systemd has one thread and tells every client that waits about
            // every change of every unit. Twenty starts at once would spend
            // most of their time on that. The socket below says when it runs.
            "--no-block",
            "--service-type=exec",
            "--unit",
            &self.unit(),
            "-p",
            "DynamicUser=yes",
            "-p",
            "PrivateDevices=yes",
            "-p",
            "DevicePolicy=closed",
            "-p",
            "DeviceAllow=/dev/kvm rw",
            "-p",
            "MountAPIVFS=yes",
            "-p",
            "ProtectSystem=strict",
            "-p",
            "ProtectHome=yes",
            "-p",
            "ProtectKernelTunables=yes",
            "-p",
            "ProtectKernelModules=yes",
            "-p",
            "ProtectControlGroups=yes",
            "-p",
            "ProtectProc=invisible",
            "-p",
            "NoNewPrivileges=yes",
            "-p",
            "CapabilityBoundingSet=",
            "-p",
            "RestrictNamespaces=yes",
            "-p",
            "RestrictSUIDSGID=yes",
            "-p",
            "LimitCORE=0",
            "-p",
            "MemorySwapMax=0",
            "-p",
            "RuntimeDirectoryMode=0700",
            "-p",
            "UMask=0077",
            "-p",
            "TimeoutStopSec=10s",
            "-p",
            "StandardOutput=null",
            "-p",
            "StandardError=null",
        ]);
        let mut binds = format!(
            "BindPaths={}:/root.ext4 {}:/snapshots",
            property_path(&self.disk)?,
            property_path(&snapshots)?
        );
        let mut devices = vec!["/dev/kvm"];
        if restore == Some("OnDemand") && Path::new("/dev/userfaultfd").try_exists()? {
            unit.args(["-p", "DeviceAllow=/dev/userfaultfd rw"]);
            devices.push("/dev/userfaultfd");
        }
        let restore_bind = if restore.is_some() {
            format!(" {}:/restore", property_path(&dir.join("restore"))?)
        } else {
            String::new()
        };
        if options.network.is_some() {
            let ns = spec.network_namespace()?;
            if !ns.try_exists()?
                || fs::metadata(&ns)?.ino() == fs::metadata("/proc/self/ns/net")?.ino()
            {
                return Err(invalid("missing private sandbox network namespace"));
            }
            devices.push("/dev/net/tun");
            unit.arg("-p")
                .arg(format!("NetworkNamespacePath={}", property_path(&ns)?))
                .args([
                    "-p",
                    "DeviceAllow=/dev/net/tun rw",
                    "-p",
                    "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6",
                ]);
        } else {
            unit.args([
                "-p",
                "PrivateNetwork=yes",
                "-p",
                "RestrictAddressFamilies=AF_UNIX",
            ]);
        }
        // Who may open the host's nodes is up to the host: a group its database
        // does not name, or no udev to open /dev/net/tun to everyone. Give the
        // engine nodes of its own. It opens KVM as it starts, before anyone can
        // know its user, so that node is open to all until then. Only this unit
        // sees it: on the host it lies in a directory of root.
        let devices = self.own_devices(&devices)?;
        for (host, node) in &devices.1 {
            binds.push_str(&format!(" {}:{host}", property_path(node)?));
        }
        let [high, max] = memory_limits(spec.memory_bytes, spec.cpu)?;
        for prop in [
            format!("User={account}"),
            format!("Group={account}"),
            format!("RootDirectory={}", property_path(&jail)?),
            format!(
                "BindReadOnlyPaths={}:/engine {}:/kernel {}:/tools.ext4{restore_bind}",
                property_path(&runtime.engine)?,
                property_path(&runtime.kernel)?,
                property_path(&runtime.tools)?
            ),
            binds,
            "ReadWritePaths=+/root.ext4 +/snapshots".to_string(),
            format!("RuntimeDirectory={}", self.runtime()),
            format!("CPUQuota={}%", u64::from(spec.cpu) * 100),
            high,
            max,
        ] {
            unit.arg("-p").arg(prop);
        }
        // Boot the VMM without a VM. Until we learn its actual service uid
        // through SO_PEERCRED it has no access to the writable disk.
        unit.args(["/engine", "--seccomp", "true", "--api-socket"])
            .arg(self.socket_path("api.sock"));
        let turn = REQUESTS.acquire().await.map_err(io::Error::other)?;
        tokio::task::spawn_blocking(move || run(&mut unit))
            .await?
            .map_err(step("the machine could not start the sandbox engine"))?;
        drop(turn);
        let peer = timeout(Duration::from_secs(30), async {
            let mut check = Instant::now() + Duration::from_secs(1);
            loop {
                match self.socket("api.sock").await {
                    Ok(s) => break Ok(s.peer_cred()?),
                    Err(e)
                        if matches!(
                            e.kind(),
                            io::ErrorKind::NotFound | io::ErrorKind::ConnectionRefused
                        ) =>
                    {
                        if Instant::now() >= check {
                            if !self.alive().await? {
                                break Err(io::Error::other("its service ended"));
                            }
                            check = Instant::now() + Duration::from_secs(1);
                        }
                        sleep(Duration::from_millis(2)).await
                    }
                    Err(e) => break Err(e),
                }
            }
        })
        .await
        .unwrap_or_else(|_| Err(io::ErrorKind::TimedOut.into()))
        .map_err(step("the sandbox engine did not answer"))?;
        if peer.uid() == 0 || peer.uid() != peer.gid() {
            return Err(invalid("expected matching non-root sandbox UID and GID"));
        }
        if options.network.is_some() {
            crate::net::sandboxes::attach_tap(spec, peer.uid()).await?;
        }
        for (_, node) in &devices.1 {
            std::os::unix::fs::chown(node, Some(peer.uid()), Some(peer.gid()))?;
            fs::set_permissions(node, fs::Permissions::from_mode(0o600))?;
        }
        std::os::unix::fs::chown(&self.disk, Some(peer.uid()), None)?;
        std::os::unix::fs::chown(&snapshots, Some(peer.uid()), None)?;
        Ok(())
    }

    pub(super) async fn boot(
        &self,
        spec: &Spec,
        runtime: &Runtime,
        options: &BootOptions,
    ) -> Result<()> {
        self.power_on(spec, runtime, options).await?;
        super::guest::configure(self, &spec.hostname, options).await
    }

    /// Returns once the virtual processors run.
    pub(super) async fn power_on(
        &self,
        spec: &Spec,
        runtime: &Runtime,
        options: &BootOptions,
    ) -> Result<()> {
        self.engine(spec, runtime, options, None).await?;
        let max_cpu = std::thread::available_parallelism()
            .map(|n| n.get())
            .unwrap_or_default()
            .max(spec.cpu as usize);
        let mut memory = json!({"size":spec.memory_bytes});
        let extra = host_memory().saturating_sub(spec.memory_bytes) / (128 << 20) * (128 << 20);
        if extra != 0 {
            memory["hotplug_method"] = json!("VirtioMem");
            memory["hotplug_size"] = json!(extra);
        }
        let mut config = json!({
            "cpus":{"boot_vcpus":spec.cpu,"max_vcpus":max_cpu},
            "memory":memory,
            "payload":{"kernel":"/kernel","cmdline":CMDLINE},
            "serial":{"mode":"Off"},"console":{"mode":"Off"},
            "disks":[{"path":"/root.ext4","image_type":"Raw","id":"root"},
                {"path":"/tools.ext4","image_type":"Raw","readonly":true,"id":"tools"}],
            "vsock":{"cid":3,"socket":self.socket_path("guest.sock")}
        });
        if let Some(net) = &options.network {
            let mac = net.mac.map(|b| format!("{b:02x}")).join(":");
            config["net"] = json!([{"id":"eth0","tap":"tap0","mac":mac,"num_queues":2}]);
        }
        self.request("PUT", "vm.create", Some(&config)).await?;
        self.request("PUT", "vm.boot", None).await.map(drop)
    }
}

fn host_memory() -> u64 {
    fs::read_to_string("/proc/meminfo")
        .ok()
        .and_then(|s| {
            s.lines().find_map(|line| {
                line.strip_prefix("MemTotal:")?
                    .split_whitespace()
                    .next()?
                    .parse::<u64>()
                    .ok()
            })
        })
        .unwrap_or_default()
        .saturating_mul(1024)
}

// The directory of a sandbox and its nodes, with the host path each stands for.
// Needs no host group, changed vm.unprivileged_userfaultfd or capability.
struct Devices(PathBuf, Vec<(&'static str, PathBuf)>);

impl Drop for Devices {
    fn drop(&mut self) {
        // Even a cancelled launch leaves no named device. Only the private
        // bind mounts survive, until systemd tears down this unit.
        let _ = fs::remove_dir_all(&self.0);
    }
}
