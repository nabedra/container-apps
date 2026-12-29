//! Owner: P6 (machines). Measured machine facts: cgroup caps and cloud metadata (change-map 2.7).
//!
//! A machine measures itself when it joins and every time its daemon starts (plan
//! `cluster/machines.md`, "Detected resources"):
//! - CPU: online cores, capped by the CPU limit of the daemon's own cgroup (v1 or v2);
//! - memory: `MemTotal`, capped by the daemon's cgroup memory limit;
//! - disk: the size of the filesystem holding the data directory;
//! - architecture: `amd64` / `arm64` (else the raw Rust name).
//!
//! On a cloud machine the instance metadata service names the cloud, zone, instance ID and
//! type (AWS IMDSv2 first, then GCP, Azure, Hetzner). It is asked only when the firmware says
//! that the machine is on one of these clouds ([`firmware_cloud`]): elsewhere no packet is sent
//! and the cloud facts stay empty. `NodeConfig.metadata_url` is the operator saying where the
//! service is, so it is then asked whatever the firmware says. Every request has a short
//! timeout and a failed connection ends the probe at once.

use crate::types::*;
use std::path::{Path, PathBuf};
use std::time::Duration;

/// Where every supported cloud serves its instance metadata.
pub const DEFAULT_METADATA_URL: &str = "http://169.254.169.254";
/// TCP connect budget of one metadata request: it bounds the delay when nothing answers.
const CONNECT_TIMEOUT: Duration = Duration::from_millis(400);
/// Whole-request budget of one metadata request.
const REQUEST_TIMEOUT: Duration = Duration::from_millis(1_000);
const BODY_LIMIT: usize = 64 * 1024;

/// The wire architecture name (`x86_64` -> `amd64`, `aarch64` -> `arm64`).
pub fn architecture(raw: &str) -> String {
    match raw {
        "x86_64" | "amd64" | "x64" => "amd64".to_string(),
        "aarch64" | "arm64" => "arm64".to_string(),
        other => other.to_string(),
    }
}

/// The architecture of an image platform string: `linux/arm64/v8` -> `arm64`, `amd64` ->
/// `amd64`.
pub fn platform_architecture(platform: &str) -> String {
    let mut parts = platform.split('/');
    let first = parts.next().unwrap_or("");
    let arch = parts.next().unwrap_or(first);
    architecture(arch)
}

/// This host's architecture.
pub fn host_architecture() -> String {
    architecture(std::env::consts::ARCH)
}

/// An image platform as a machine reports it: `os/architecture`, each part 1 to 32 of
/// `[a-z0-9_-]`.
pub fn valid_platform(platform: &str) -> bool {
    let part = |s: &str| {
        (1..=32).contains(&s.len())
            && s.bytes()
                .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_' || b == b'-')
    };
    platform
        .split_once('/')
        .is_some_and(|(os, arch)| part(os) && part(arch))
}

/// A pod's image whose own platform (read from the pulled image, `ContainerRuntime::
/// image_platform`) is not the machine's: no container is created from it. Its message goes to
/// the voters in the pod's report, and `machine::status::ingest` records the image's platform
/// from it (`RecordImagePlatform`).
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct PlatformMismatch {
    /// The image's `os/architecture`.
    pub image: String,
    /// The machine's `linux/<architecture>`.
    pub machine: String,
}

const PLATFORM_MISMATCH_PREFIX: &str = "image platform ";
const PLATFORM_MISMATCH_INFIX: &str = " is not this machine's ";

impl PlatformMismatch {
    /// The report message: `image platform linux/arm64 is not this machine's linux/amd64;
    /// no container was created`.
    pub fn message(&self) -> String {
        format!(
            "{PLATFORM_MISMATCH_PREFIX}{}{PLATFORM_MISMATCH_INFIX}{}; no container was created",
            self.image, self.machine
        )
    }

    /// The image platform a report message names, if it is such a message (as the pod's
    /// reason, or a run attempt's `start failed: ` one).
    pub fn parse(message: &str) -> Option<String> {
        let (image, _) = message
            .strip_prefix("start failed: ")
            .unwrap_or(message)
            .strip_prefix(PLATFORM_MISMATCH_PREFIX)?
            .split_once(PLATFORM_MISMATCH_INFIX)?;
        valid_platform(image).then(|| image.to_string())
    }
}

/// Cloud instance metadata; every field `None` off a cloud.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Cloud {
    pub cloud: Option<String>,
    pub zone: Option<String>,
    pub instance_id: Option<String>,
    pub instance_type: Option<String>,
}

/// CPU, memory, disk and architecture of this host (no network).
fn measure_local(data_dir: &Path) -> MachineFacts {
    let cgroups = Cgroups::discover();
    let mut cores = online_cores().unwrap_or_else(|| {
        std::thread::available_parallelism()
            .map(|n| n.get() as u64)
            .unwrap_or(1)
    });
    // A cpuset (`docker --cpuset-cpus`, `taskset`) narrows the cores this daemon may use.
    if let Some(allowed) = affinity_cores() {
        cores = cores.min(allowed);
    }
    let mut cpu_milli = cores.saturating_mul(1000);
    if let Some(limit) = cgroups.cpu_limit_milli() {
        cpu_milli = cpu_milli.min(limit);
    }
    let mut memory = mem_total();
    if let (Some(total), Some(limit)) = (memory, cgroups.memory_limit()) {
        memory = Some(total.min(limit));
    }
    let disk = filesystem_size(data_dir)
        .map_err(|error| {
            tracing::warn!(path = %data_dir.display(), %error, "could not measure the data filesystem");
        })
        .ok();
    MachineFacts {
        cpu_milli: Some(cpu_milli.max(1)),
        memory_bytes: memory,
        disk_bytes: disk,
        arch: Some(host_architecture()),
        cloud: None,
        zone: None,
        instance_id: None,
        instance_type: None,
        sandboxes: None,
    }
}

/// The engine runs as a dynamic user with no capabilities. Only ask systemd
/// for a supplementary group when the device requires one.
pub(crate) fn kvm_group(device: &std::fs::Metadata) -> Result<Option<u32>, &'static str> {
    use std::os::unix::fs::MetadataExt;
    if device.mode() & 0o006 == 0o006 {
        return Ok(None);
    }
    if device.gid() == 0 || device.mode() & 0o060 != 0o060 {
        return Err("give a dedicated non-root group read and write access to /dev/kvm");
    }
    Ok(Some(device.gid()))
}

/// A numeric supplementary group can still require a host group lookup
/// at service start. Large groups may need more space for the member list.
fn group_exists(gid: u32) -> bool {
    let mut buffer = vec![0; 4096];
    loop {
        let mut group = std::mem::MaybeUninit::<libc::group>::uninit();
        let mut result = std::ptr::null_mut();
        // SAFETY: both output slots and the scratch buffer are writable for
        // the call. No pointers into the buffer are retained.
        let rc = unsafe {
            libc::getgrgid_r(
                gid,
                group.as_mut_ptr(),
                buffer.as_mut_ptr(),
                buffer.len(),
                &mut result,
            )
        };
        if rc != libc::ERANGE {
            return rc == 0 && !result.is_null();
        }
        if buffer.try_reserve(buffer.len()).is_err() {
            return false;
        }
        buffer.resize(buffer.len() * 2, 0);
    }
}

/// Check local prerequisites before contacting the release source. Repeat this
/// probe so installing a missing tool does not require restarting the daemon.
pub(crate) fn sandbox_host() -> Result<(), &'static str> {
    use std::os::unix::fs::PermissionsExt;
    if host_architecture() != "amd64" {
        return Err("use an x86_64 machine for sandboxes");
    }
    let kernel = std::fs::read_to_string("/proc/sys/kernel/osrelease").unwrap_or_default();
    let mut parts = kernel.split(|c: char| !c.is_ascii_digit());
    let mut next = || {
        parts
            .next()
            .and_then(|n| n.parse::<u32>().ok())
            .unwrap_or(0)
    };
    if (next(), next()) < (6, 8) {
        return Err("upgrade the host Linux kernel to 6.8 or later");
    }
    let kvm = std::fs::OpenOptions::new()
        .read(true)
        .write(true)
        .open("/dev/kvm")
        .and_then(|file| file.metadata())
        .map_err(|_| "enable nested virtualization and allow access to /dev/kvm")?;
    if let Some(gid) = kvm_group(&kvm)?
        && !group_exists(gid)
    {
        return Err("configure a host group matching the numeric group ID of /dev/kvm");
    }
    let path = std::env::var_os("PATH").unwrap_or_default();
    let has = |tool: &str| {
        std::env::split_paths(&path).any(|dir| {
            dir.join(tool)
                .metadata()
                .is_ok_and(|m| m.is_file() && m.permissions().mode() & 0o111 != 0)
        })
    };
    if !has("mkfs.xfs") {
        return Err("install xfsprogs for mkfs.xfs");
    }
    if !has("mkfs.ext4") {
        return Err("install e2fsprogs for mkfs.ext4");
    }
    Ok(())
}

/// [`measure_local`] plus the cloud metadata: at `metadata_url` when the operator set one, else
/// at [`DEFAULT_METADATA_URL`] when the firmware names a supported cloud, else none.
pub async fn measure(data_dir: &Path, metadata_url: Option<&str>) -> MachineFacts {
    let dir = data_dir.to_path_buf();
    let (local, firmware) =
        tokio::task::spawn_blocking(move || (measure_local(&dir), firmware_cloud()))
            .await
            .unwrap_or_else(|_| (measure_local(data_dir), None));
    let named = firmware.unwrap_or("none");
    let cloud = match (metadata_url, firmware) {
        (Some(url), _) => {
            tracing::info!(
                firmware_cloud = named,
                "reading the cloud metadata at the configured metadata_url"
            );
            cloud_metadata(url).await
        }
        (None, Some(_)) => {
            tracing::info!(
                firmware_cloud = named,
                "the firmware names a supported cloud: reading its instance metadata"
            );
            cloud_metadata(DEFAULT_METADATA_URL).await
        }
        (None, None) => {
            tracing::info!(
                firmware_cloud = named,
                "the firmware names no supported cloud: no instance metadata is read"
            );
            Cloud::default()
        }
    };
    MachineFacts {
        cloud: cloud.cloud,
        zone: cloud.zone,
        instance_id: cloud.instance_id,
        instance_type: cloud.instance_type,
        ..local
    }
}

// ───────────────────────────── host measurements ─────────────────────────────

/// The CPUs this process may run on (`sched_getaffinity`); `None` when unknown (more CPUs
/// than a `cpu_set_t` holds, or the call failed).
fn affinity_cores() -> Option<u64> {
    // SAFETY: `cpu_set_t` is plain data; the kernel writes at most `size_of` bytes into it.
    let mut set: libc::cpu_set_t = unsafe { std::mem::zeroed() };
    let rc =
        unsafe { libc::sched_getaffinity(0, std::mem::size_of::<libc::cpu_set_t>(), &mut set) };
    if rc != 0 {
        return None;
    }
    let n = unsafe { libc::CPU_COUNT(&set) };
    u64::try_from(n).ok().filter(|n| *n > 0)
}

fn mem_total() -> Option<u64> {
    let s = std::fs::read_to_string("/proc/meminfo").ok()?;
    let kb = s
        .lines()
        .find(|l| l.starts_with("MemTotal:"))?
        .split_whitespace()
        .nth(1)?
        .parse::<u64>()
        .ok()?;
    Some(kb.saturating_mul(1024))
}

/// Counts the CPUs of `/sys/devices/system/cpu/online` (`0-3,6,8-9`).
fn online_cores() -> Option<u64> {
    let s = std::fs::read_to_string("/sys/devices/system/cpu/online").ok()?;
    let mut n = 0u64;
    for part in s.trim().split(',').filter(|p| !p.is_empty()) {
        match part.split_once('-') {
            Some((a, b)) => {
                let (a, b) = (a.parse::<u64>().ok()?, b.parse::<u64>().ok()?);
                n += b.checked_sub(a)? + 1;
            }
            None => {
                part.parse::<u64>().ok()?;
                n += 1;
            }
        }
    }
    (n > 0).then_some(n)
}

/// Size of the filesystem holding `path` (its nearest existing ancestor when `path` does
/// not exist yet).
fn filesystem_size(path: &Path) -> std::io::Result<u64> {
    use std::os::unix::ffi::OsStrExt;
    let mut probe: PathBuf = path.to_path_buf();
    while !probe.exists() {
        match probe.parent() {
            Some(p) if !p.as_os_str().is_empty() => probe = p.to_path_buf(),
            _ => {
                probe = PathBuf::from("/");
                break;
            }
        }
    }
    let c_path = std::ffi::CString::new(probe.as_os_str().as_bytes())?;
    let mut buffer = std::mem::MaybeUninit::<libc::statvfs>::uninit();
    // SAFETY: the path is NUL-terminated and the buffer has space for one statvfs.
    if unsafe { libc::statvfs(c_path.as_ptr(), buffer.as_mut_ptr()) } != 0 {
        return Err(std::io::Error::last_os_error());
    }
    // SAFETY: statvfs succeeded and initialized the buffer.
    let stat = unsafe { buffer.assume_init() };
    let size = u128::from(stat.f_blocks) * u128::from(stat.f_frsize);
    Ok(u64::try_from(size).unwrap_or(u64::MAX))
}

/// The daemon's own cgroup directories: the unified (v2) one, or the v1 `cpu` and `memory`
/// ones, each with the mount point that bounds the walk up the hierarchy.
#[derive(Debug, Default)]
struct Cgroups {
    unified: Option<(PathBuf, PathBuf)>,
    cpu: Option<(PathBuf, PathBuf)>,
    memory: Option<(PathBuf, PathBuf)>,
}

impl Cgroups {
    fn discover() -> Cgroups {
        let (Ok(cgroup), Ok(mountinfo)) = (
            std::fs::read_to_string("/proc/self/cgroup"),
            std::fs::read_to_string("/proc/self/mountinfo"),
        ) else {
            return Cgroups::default();
        };
        Self::from_files(&cgroup, &mountinfo)
    }

    fn from_files(cgroup: &str, mountinfo: &str) -> Cgroups {
        // `hierarchy-ID:controller-list:path`.
        let mut v2_path = None;
        let mut v1: Vec<(Vec<String>, String)> = Vec::new();
        for line in cgroup.lines() {
            let mut it = line.splitn(3, ':');
            let (Some(_), Some(controllers), Some(path)) = (it.next(), it.next(), it.next()) else {
                continue;
            };
            if controllers.is_empty() {
                v2_path = Some(path.to_string());
            } else {
                v1.push((
                    controllers.split(',').map(str::to_string).collect(),
                    path.to_string(),
                ));
            }
        }
        // Mounts: (fstype, root, mount point, super options).
        let mut mounts = Vec::new();
        for line in mountinfo.lines() {
            let Some((left, right)) = line.split_once(" - ") else {
                continue;
            };
            let fields: Vec<&str> = left.split(' ').collect();
            let rfields: Vec<&str> = right.split(' ').collect();
            let (Some(root), Some(point), Some(fstype)) =
                (fields.get(3), fields.get(4), rfields.first())
            else {
                continue;
            };
            let options = rfields.get(2).copied().unwrap_or("");
            mounts.push((
                fstype.to_string(),
                unescape(root),
                unescape(point),
                options.to_string(),
            ));
        }
        let locate = |mount_root: &str, mount_point: &str, path: &str| -> (PathBuf, PathBuf) {
            let rel = if mount_root == "/" {
                path
            } else {
                path.strip_prefix(mount_root).unwrap_or("/")
            };
            let rel = rel.trim_start_matches('/');
            let point = PathBuf::from(mount_point);
            let dir = if rel.is_empty() {
                point.clone()
            } else {
                point.join(rel)
            };
            // A cgroup namespace may name a path the mount does not show: fall back to the
            // mount itself (inside a container that is the container's own cgroup).
            if dir.is_dir() {
                (dir, point)
            } else {
                (point.clone(), point)
            }
        };
        let mut out = Cgroups::default();
        if let Some(path) = &v2_path
            && let Some((_, root, point, _)) = mounts.iter().find(|m| m.0 == "cgroup2")
        {
            out.unified = Some(locate(root, point, path));
        }
        for (controllers, path) in &v1 {
            for (fstype, root, point, options) in &mounts {
                if fstype != "cgroup" {
                    continue;
                }
                let opts: Vec<&str> = options.split(',').collect();
                if !controllers.iter().all(|c| opts.contains(&c.as_str())) {
                    continue;
                }
                if controllers.iter().any(|c| c == "cpu") && out.cpu.is_none() {
                    out.cpu = Some(locate(root, point, path));
                }
                if controllers.iter().any(|c| c == "memory") && out.memory.is_none() {
                    out.memory = Some(locate(root, point, path));
                }
            }
        }
        out
    }

    /// The smallest value `read` gives for `leaf` and each ancestor up to `top`.
    fn walk(leaf: &Path, top: &Path, read: impl Fn(&Path) -> Option<u64>) -> Option<u64> {
        let mut best: Option<u64> = None;
        let mut dir = leaf.to_path_buf();
        loop {
            if let Some(v) = read(&dir) {
                best = Some(best.map_or(v, |b| b.min(v)));
            }
            if dir == top || !dir.starts_with(top) {
                break;
            }
            match dir.parent() {
                Some(p) => dir = p.to_path_buf(),
                None => break,
            }
        }
        best
    }

    fn cpu_limit_milli(&self) -> Option<u64> {
        let v2 = self.unified.as_ref().and_then(|(leaf, top)| {
            Self::walk(leaf, top, |d| {
                let s = std::fs::read_to_string(d.join("cpu.max")).ok()?;
                let mut it = s.split_whitespace();
                let quota = it.next()?;
                let period = it.next().and_then(|p| p.parse::<u64>().ok())?;
                if quota == "max" || period == 0 {
                    return None;
                }
                let quota = quota.parse::<u64>().ok()?;
                Some((quota.saturating_mul(1000) / period).max(1))
            })
        });
        let v1 = self.cpu.as_ref().and_then(|(leaf, top)| {
            Self::walk(leaf, top, |d| {
                let quota = std::fs::read_to_string(d.join("cpu.cfs_quota_us"))
                    .ok()?
                    .trim()
                    .parse::<i64>()
                    .ok()?;
                let period = std::fs::read_to_string(d.join("cpu.cfs_period_us"))
                    .ok()?
                    .trim()
                    .parse::<u64>()
                    .ok()?;
                if quota <= 0 || period == 0 {
                    return None;
                }
                Some((u64::try_from(quota).ok()?.saturating_mul(1000) / period).max(1))
            })
        });
        match (v2, v1) {
            (Some(a), Some(b)) => Some(a.min(b)),
            (a, b) => a.or(b),
        }
    }

    fn memory_limit(&self) -> Option<u64> {
        // v1 reports "no limit" as a huge page-aligned number.
        const UNLIMITED: u64 = 1 << 60;
        let v2 = self.unified.as_ref().and_then(|(leaf, top)| {
            Self::walk(leaf, top, |d| {
                let s = std::fs::read_to_string(d.join("memory.max")).ok()?;
                let s = s.trim();
                if s == "max" {
                    return None;
                }
                s.parse::<u64>().ok()
            })
        });
        let v1 = self.memory.as_ref().and_then(|(leaf, top)| {
            Self::walk(leaf, top, |d| {
                let v = std::fs::read_to_string(d.join("memory.limit_in_bytes"))
                    .ok()?
                    .trim()
                    .parse::<u64>()
                    .ok()?;
                (v < UNLIMITED).then_some(v)
            })
        });
        match (v2, v1) {
            (Some(a), Some(b)) => Some(a.min(b)),
            (a, b) => a.or(b),
        }
    }
}

/// `mountinfo` escapes space, tab, newline and backslash as `\ooo`.
fn unescape(s: &str) -> String {
    let b = s.as_bytes();
    let mut out = Vec::with_capacity(b.len());
    let mut i = 0;
    while i < b.len() {
        if b[i] == b'\\'
            && let Some(v) = b
                .get(i + 1..i + 4)
                .and_then(|o| std::str::from_utf8(o).ok())
                .and_then(|o| u8::from_str_radix(o, 8).ok())
        {
            out.push(v);
            i += 4;
            continue;
        }
        out.push(b[i]);
        i += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}

// ───────────────────────────── cloud metadata ─────────────────────────────

/// The supported cloud this machine's firmware names, read from sysfs without any network;
/// `None` elsewhere and when the files cannot be read.
///
/// - `aws`, <https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/identify_ec2_instances.html>:
///   - Nitro: `board_asset_tag` is the instance ID. Nitro and bare metal: the vendor is
///     `Amazon EC2` (systemd `src/basic/virt.c`, which says that it is the same on both).
///   - Xen HVM: the vendor is `Xen`, the BIOS version ends in `.amazon` (Chef Ohai
///     `plugins/ec2.rb`) and the system UUID starts with `ec2`, in either byte order. AWS warns
///     that a UUID can start so by chance (about 1 in 2,000 random ones in the two orders), so
///     it counts only on Xen.
///   - Xen PV has no DMI: `/sys/hypervisor/uuid` starts with `ec2`.
/// - `gcp`, <https://cloud.google.com/compute/docs/instances/detect-compute-engine>: the product
///   is `Google Compute Engine`; Google's own client (`compute/metadata/syscheck_linux.go`) also
///   takes `Google`, and cloud-init a serial number `GoogleCloud-...`. The vendor `Google` alone
///   does not count: Chromebooks have it.
/// - `azure`: the fixed chassis asset tag (cloud-init `sources/azure/identity.py`).
/// - `hetzner`: the vendor is `Hetzner` (cloud-init `sources/DataSourceHetzner.py`).
fn firmware_cloud() -> Option<&'static str> {
    let read = |path: &str| {
        std::fs::read(path)
            .map(|raw| String::from_utf8_lossy(&raw).trim().to_string())
            .unwrap_or_default()
    };
    let dmi = |name: &str| read(&format!("/sys/class/dmi/id/{name}"));
    let vendor = dmi("sys_vendor");
    let aws = vendor.starts_with("Amazon EC2")
        || dmi("bios_vendor").starts_with("Amazon EC2")
        || is_instance_id(&dmi("board_asset_tag"))
        || dmi("bios_version").ends_with(".amazon")
        || (vendor.starts_with("Xen") && is_ec2_uuid(&dmi("product_uuid")))
        || is_ec2_uuid(&read("/sys/hypervisor/uuid"));
    if aws {
        return Some("aws");
    }
    if matches!(
        dmi("product_name").as_str(),
        "Google Compute Engine" | "Google"
    ) || dmi("product_serial").starts_with("GoogleCloud-")
    {
        return Some("gcp");
    }
    if dmi("chassis_asset_tag") == "7783-7084-3265-9085-8269-3286-77" {
        return Some("azure");
    }
    (vendor == "Hetzner").then_some("hetzner")
}

/// An EC2 instance ID: `i-` and 8 or 17 hexadecimal digits.
fn is_instance_id(tag: &str) -> bool {
    tag.strip_prefix("i-")
        .is_some_and(|id| matches!(id.len(), 8 | 17) && id.bytes().all(|b| b.is_ascii_hexdigit()))
}

/// A system UUID that starts with `ec2`, as it is (`EC2E1916-...`) or with its first field in
/// little-endian order (`45E12AEC-...`, SMBIOS 2.4).
fn is_ec2_uuid(uuid: &str) -> bool {
    let first = uuid.split('-').next().unwrap_or("").to_ascii_lowercase();
    let b = first.as_bytes();
    b.starts_with(b"ec2") || (b.len() == 8 && b[4] == b'2' && b.ends_with(b"ec"))
}

/// A parsed `http://host[:port][/prefix]` metadata base.
struct Base {
    host: String,
    port: u16,
    prefix: String,
}

impl Base {
    fn parse(url: &str) -> Option<Base> {
        let rest = url.strip_prefix("http://")?;
        let (authority, prefix) = match rest.find('/') {
            Some(i) => (&rest[..i], rest[i..].trim_end_matches('/').to_string()),
            None => (rest, String::new()),
        };
        if authority.is_empty() || authority.contains('@') {
            return None;
        }
        let (host, port) = match authority.strip_prefix('[') {
            Some(v6) => {
                let (h, after) = v6.split_once(']')?;
                let port = match after.strip_prefix(':') {
                    Some(p) => p.parse().ok()?,
                    None => 80,
                };
                (h.to_string(), port)
            }
            None => match authority.rsplit_once(':') {
                Some((h, p)) => (h.to_string(), p.parse().ok()?),
                None => (authority.to_string(), 80),
            },
        };
        Some(Base { host, port, prefix })
    }
}

/// Why a metadata request gave no answer.
enum Miss {
    /// Nothing listens (or the address is unroutable): no provider can answer either.
    Unreachable,
    /// Something answered, but not this provider.
    Other,
}

struct Answer {
    status: u16,
    headers: hyper::HeaderMap,
    body: String,
}

async fn request(
    base: &Base,
    method: &str,
    path: &str,
    headers: &[(&str, &str)],
) -> std::result::Result<Answer, Miss> {
    use http_body_util::BodyExt;
    let connect = async {
        let addrs: Vec<std::net::SocketAddr> =
            tokio::net::lookup_host((base.host.as_str(), base.port))
                .await
                .map_err(|_| Miss::Unreachable)?
                .collect();
        let addr = addrs.first().copied().ok_or(Miss::Unreachable)?;
        tokio::net::TcpStream::connect(addr)
            .await
            .map_err(|_| Miss::Unreachable)
    };
    let stream = tokio::time::timeout(CONNECT_TIMEOUT, connect)
        .await
        .map_err(|_| Miss::Unreachable)??;
    let exchange = async {
        let (mut sender, conn) =
            hyper::client::conn::http1::handshake(hyper_util::rt::TokioIo::new(stream))
                .await
                .map_err(|_| Miss::Other)?;
        tokio::spawn(async move {
            let _ = conn.await;
        });
        let mut req = hyper::Request::builder()
            .method(method)
            .uri(format!("{}{path}", base.prefix))
            .header(hyper::header::HOST, base.host.as_str())
            .header(
                hyper::header::USER_AGENT,
                concat!("nca/", env!("CARGO_PKG_VERSION")),
            );
        for (k, v) in headers {
            req = req.header(*k, *v);
        }
        let req = req
            .body(http_body_util::Empty::<bytes::Bytes>::new())
            .map_err(|_| Miss::Other)?;
        let resp = sender.send_request(req).await.map_err(|_| Miss::Other)?;
        let status = resp.status().as_u16();
        let headers = resp.headers().clone();
        let body = http_body_util::Limited::new(resp.into_body(), BODY_LIMIT)
            .collect()
            .await
            .map_err(|_| Miss::Other)?
            .to_bytes();
        Ok(Answer {
            status,
            headers,
            body: String::from_utf8_lossy(&body).into_owned(),
        })
    };
    tokio::time::timeout(REQUEST_TIMEOUT, exchange)
        .await
        .map_err(|_| Miss::Other)?
}

/// A metadata value worth recording: trimmed, printable, at most 255 bytes.
fn clean(s: &str) -> Option<String> {
    let s = s.trim();
    (!s.is_empty() && s.len() <= 255 && !s.chars().any(char::is_control)).then(|| s.to_string())
}

/// The last `/` segment (`projects/1/zones/europe-west1-b` -> `europe-west1-b`).
fn last_segment(s: &str) -> Option<String> {
    clean(s.trim().rsplit('/').next().unwrap_or(""))
}

async fn get_text(base: &Base, path: &str, headers: &[(&str, &str)]) -> Option<String> {
    match request(base, "GET", path, headers).await {
        Ok(a) if a.status == 200 => clean(&a.body),
        _ => None,
    }
}

/// The keys of the instance role and when they end.
pub(crate) struct RoleKeys {
    pub keys: crate::ecr::AwsKeys,
    pub expires_at: Option<Millis>,
}

/// (1.2.6) What a run with `aws_role` gets of this instance.
pub(crate) struct AwsInstance {
    pub region: Option<String>,
    pub instance_id: Option<String>,
    pub role: crate::Result<RoleKeys>,
}

async fn aws_session(url: Option<&str>) -> Option<(Base, String)> {
    let base = Base::parse(url.unwrap_or(DEFAULT_METADATA_URL))?;
    let token = match request(
        &base,
        "PUT",
        "/latest/api/token",
        &[("X-aws-ec2-metadata-token-ttl-seconds", "60")],
    )
    .await
    {
        Ok(a) if a.status == 200 => clean(&a.body)?,
        _ => return None,
    };
    Some((base, token))
}

/// Read the region without requesting any role credentials on a worker.
pub(crate) async fn aws_region(url: Option<&str>) -> Option<String> {
    let (base, token) = aws_session(url).await?;
    get_text(
        &base,
        "/latest/meta-data/placement/region",
        &[("X-aws-ec2-metadata-token", token.as_str())],
    )
    .await
}

/// `None` when nothing answers like the metadata service of AWS at `url`.
pub(crate) async fn aws_instance(url: Option<&str>) -> Option<AwsInstance> {
    let (base, token) = aws_session(url).await?;
    let h = [("X-aws-ec2-metadata-token", token.as_str())];
    Some(AwsInstance {
        region: get_text(&base, "/latest/meta-data/placement/region", &h).await,
        instance_id: get_text(&base, "/latest/meta-data/instance-id", &h).await,
        role: instance_role_keys(url).await,
    })
}

/// The temporary keys of the instance role, read over AWS IMDSv2 at `url` (default
/// `http://169.254.169.254`): a session token, the role name, then the role's keys.
/// No error names a key.
pub(crate) async fn instance_role_keys(url: Option<&str>) -> crate::Result<RoleKeys> {
    let url = url.unwrap_or(DEFAULT_METADATA_URL);
    let base = Base::parse(url).ok_or_else(|| {
        crate::Error::invalid(format!(
            "metadata URL {url:?} is not http://host[:port][/path]"
        ))
    })?;
    let miss = |what: &str| {
        crate::Error::unavailable(format!(
            "the instance metadata service at {url} gave no {what}; the machine needs an \
             instance role"
        ))
    };
    let token = match request(
        &base,
        "PUT",
        "/latest/api/token",
        &[("X-aws-ec2-metadata-token-ttl-seconds", "60")],
    )
    .await
    {
        Ok(a) if a.status == 200 && !a.body.trim().is_empty() => a.body.trim().to_string(),
        _ => return Err(miss("session token")),
    };
    let h = [("X-aws-ec2-metadata-token", token.as_str())];
    let role = match request(
        &base,
        "GET",
        "/latest/meta-data/iam/security-credentials/",
        &h,
    )
    .await
    {
        Ok(a) if a.status == 200 => a
            .body
            .lines()
            .map(str::trim)
            .find(|l| !l.is_empty())
            .map(str::to_string)
            .ok_or_else(|| miss("instance role"))?,
        _ => return Err(miss("instance role")),
    };
    if role.contains('/') || role.chars().any(char::is_control) {
        return Err(miss("usable instance role name"));
    }
    let a = request(
        &base,
        "GET",
        &format!("/latest/meta-data/iam/security-credentials/{role}"),
        &h,
    )
    .await
    .map_err(|_| miss("role credentials"))?;
    if a.status != 200 {
        return Err(miss("role credentials"));
    }
    #[derive(serde::Deserialize)]
    #[serde(rename_all = "PascalCase")]
    struct Body {
        access_key_id: String,
        secret_access_key: String,
        #[serde(default)]
        token: Option<String>,
        #[serde(default)]
        expiration: Option<chrono::DateTime<chrono::Utc>>,
    }
    let k: Body = serde_json::from_str(&a.body).map_err(|_| miss("readable role credentials"))?;
    Ok(RoleKeys {
        keys: crate::ecr::AwsKeys {
            id: k.access_key_id,
            secret: k.secret_access_key,
            token: k.token,
        },
        expires_at: k.expiration.map(|t| t.timestamp_millis()),
    })
}

/// Reads the instance metadata at `url`: AWS IMDSv2, then GCP, Azure, Hetzner. A base that
/// does not answer at all ends the probe after one short connect attempt.
pub async fn cloud_metadata(url: &str) -> Cloud {
    let Some(base) = Base::parse(url) else {
        tracing::warn!(
            url,
            "ignoring a metadata URL that is not http://host[:port][/path]"
        );
        return Cloud::default();
    };
    // AWS IMDSv2: a session token first.
    match request(
        &base,
        "PUT",
        "/latest/api/token",
        &[("X-aws-ec2-metadata-token-ttl-seconds", "60")],
    )
    .await
    {
        Err(Miss::Unreachable) => return Cloud::default(),
        Ok(a) if a.status == 200 && clean(&a.body).is_some() => {
            let token = a.body.trim().to_string();
            let h = [("X-aws-ec2-metadata-token", token.as_str())];
            return Cloud {
                cloud: Some("aws".into()),
                zone: get_text(&base, "/latest/meta-data/placement/availability-zone", &h).await,
                instance_id: get_text(&base, "/latest/meta-data/instance-id", &h).await,
                instance_type: get_text(&base, "/latest/meta-data/instance-type", &h).await,
            };
        }
        _ => {}
    }
    // GCP: the answer must carry `Metadata-Flavor: Google`.
    let google = [("Metadata-Flavor", "Google")];
    if let Ok(a) = request(&base, "GET", "/computeMetadata/v1/instance/id", &google).await
        && a.status == 200
        && a.headers
            .get("metadata-flavor")
            .is_some_and(|v| v.as_bytes() == b"Google")
    {
        let zone = get_text(&base, "/computeMetadata/v1/instance/zone", &google).await;
        let kind = get_text(&base, "/computeMetadata/v1/instance/machine-type", &google).await;
        return Cloud {
            cloud: Some("gcp".into()),
            zone: zone.as_deref().and_then(last_segment),
            instance_id: clean(&a.body),
            instance_type: kind.as_deref().and_then(last_segment),
        };
    }
    // Azure IMDS.
    if let Ok(a) = request(
        &base,
        "GET",
        "/metadata/instance/compute?api-version=2021-02-01",
        &[("Metadata", "true")],
    )
    .await
        && a.status == 200
        && let Ok(v) = serde_json::from_str::<serde_json::Value>(&a.body)
    {
        let field = |k: &str| v.get(k).and_then(|x| x.as_str()).and_then(clean);
        // Azure zones are numbers within a region: `westeurope-1` names one domain.
        let zone = match (field("location"), field("zone")) {
            (Some(l), Some(z)) => Some(format!("{l}-{z}")),
            _ => None,
        };
        if field("vmId").is_some() {
            return Cloud {
                cloud: Some("azure".into()),
                zone,
                instance_id: field("vmId"),
                instance_type: field("vmSize"),
            };
        }
    }
    // Hetzner Cloud (its metadata does not name the server type).
    if let Some(id) = get_text(&base, "/hetzner/v1/metadata/instance-id", &[]).await
        && id.chars().all(|c| c.is_ascii_digit())
    {
        return Cloud {
            cloud: Some("hetzner".into()),
            zone: get_text(&base, "/hetzner/v1/metadata/availability-zone", &[]).await,
            instance_id: Some(id),
            instance_type: None,
        };
    }
    Cloud::default()
}
