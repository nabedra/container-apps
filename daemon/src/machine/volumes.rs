//! Owner: D. Plan: Scope ("local and operator-mounted shared volumes"), SDK reference
//! (`Volume`, `StorageDriver`), live check step 6.
//!
//! Host directories for volumes: `local` driver under `/var/lib/nca/volumes/<app>/<volume>
//! [/<ordinal>]` by scope, `hostpath` driver at its configured path; `memory` as tmpfs.
//! Names are validated before they reach a path (no `..`, no `/`).
//!
//! A persistent volume survives instance replacement on its driver's terms: the path
//! depends only on the app, the volume and (pod scope) the ordinal, never on the generation
//! or the container. [`collect`] deletes a `local` persistent volume's data only once the
//! volume itself left committed state (rule: data lives as long as the volume row; a
//! retained volume's row outlives its app, so only an explicit delete reclaims it).
//! Ephemeral volumes live under `volumes/_ephemeral/<app>/<pod>-<ordinal>.<generation>.
//! <allocated_at>/`: one empty directory per allocation (a new generation or a replacement
//! starts empty, a restart of the same container keeps it), collected once the allocation is
//! no longer in the view.

use super::reconciler::{AllocKey, row};
use crate::types::*;
use crate::{Error, Result};
use std::collections::{BTreeMap, BTreeSet};
use std::path::{Path, PathBuf};

/// `View::extra` key: every committed volume as `app/name` (`/name` for a top-level one).
/// Its presence makes the list authoritative for collecting persistent data; a view from a
/// voter that does not send it deletes nothing.
pub const VOLUME_NAMES_KEY: &str = "volume_names_v1";
pub(super) const LOCAL_CLEANUP_KEY: &str = "local_cleanup";

/// A path component from user input: `[A-Za-z0-9_.-]`, not `.` or `..`, at most 128 bytes.
fn component(s: &str) -> Result<&str> {
    let ok = !s.is_empty()
        && s.len() <= 128
        && s != "."
        && s != ".."
        && s.bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b'-'));
    if ok {
        Ok(s)
    } else {
        Err(Error::invalid(format!(
            "invalid name {s:?} for a volume path"
        )))
    }
}

fn ephemeral_root(cfg: &crate::NodeConfig) -> PathBuf {
    cfg.volumes_dir().join("_ephemeral")
}

/// The directory of one allocation's ephemeral volumes. Resource names never contain `.`,
/// so it never equals the `<pod>-<ordinal>` directory earlier daemons used.
fn ephemeral_dir(instance: &InstanceId, generation: u64, allocated_at: LogIndex) -> String {
    format!(
        "{}-{}.{generation}.{allocated_at}",
        instance.pod, instance.ordinal
    )
}

/// The host path for a volume as seen by one allocation (created if missing).
pub fn host_path(
    cfg: &crate::NodeConfig,
    app: &str,
    volume: &Volume,
    instance: &InstanceId,
    generation: u64,
    allocated_at: LogIndex,
) -> crate::Result<PathBuf> {
    let app = component(app)?;
    let name = component(&volume.name)?;
    let pod = component(&instance.pod)?;
    let ordinal = instance.ordinal.to_string();
    let path = match volume.kind {
        VolumeType::Memory => {
            return Err(Error::invalid(format!(
                "volume {name} is a memory volume (tmpfs), not a host path"
            )));
        }
        VolumeType::Ephemeral => ephemeral_root(cfg)
            .join(app)
            .join(component(&ephemeral_dir(
                instance,
                generation,
                allocated_at,
            ))?)
            .join(name),
        VolumeType::Persistent | VolumeType::Shared => match volume.driver.name.as_str() {
            "local" => {
                let base = match volume.scope {
                    VolumeScope::Cluster => cfg.volumes_dir().join("_cluster").join(name),
                    _ => cfg.volumes_dir().join(app).join(name),
                };
                match volume.scope {
                    VolumeScope::Pod => match volume.driver.config.get("local_disk_id") {
                        Some(id) => base.join(pod).join(format!("{ordinal}.{}", component(id)?)),
                        None if volume
                            .driver
                            .config
                            .contains_key(crate::state::volumes::MOUNT_PATH_KEY) =>
                        {
                            return Err(Error::conflict("local volume identity is unavailable"));
                        }
                        None => base.join(pod).join(&ordinal),
                    },
                    _ => base,
                }
            }
            "hostpath" => {
                let raw = volume.driver.config.get("path").ok_or_else(|| {
                    Error::invalid(format!("hostpath volume {name} needs a path"))
                })?;
                let base = Path::new(raw);
                if !base.is_absolute()
                    || raw.contains(':')
                    || base
                        .components()
                        .any(|c| matches!(c, std::path::Component::ParentDir))
                {
                    return Err(Error::invalid(format!(
                        "hostpath volume {name}: path must be absolute without '..' or ':'"
                    )));
                }
                if !base.is_dir() {
                    return Err(Error::invalid(format!(
                        "hostpath volume {name}: the operator's directory is unavailable"
                    )));
                }
                if volume.scope == VolumeScope::Pod {
                    let pod = base.join(pod);
                    ensure_child_directory(&pod)?;
                    let instance = pod.join(ordinal);
                    ensure_child_directory(&instance)?;
                    return Ok(instance);
                }
                return Ok(base.to_path_buf());
            }
            other => {
                return Err(Error::invalid(format!(
                    "volume {name}: storage driver {other:?} is not available"
                )));
            }
        },
    };
    std::fs::create_dir_all(&path)?;
    Ok(path)
}

/// What one machine holds of a `local` persistent volume and the free space of the filesystem
/// holding it (EDGE-024: a resize below the bytes held, or beyond the free disk, is refused).
/// Answered by `GET /peer/v1/volumes/usage`; every field is additive.
#[derive(Clone, Debug, Default, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct VolumeUsage {
    /// This machine has a directory for the volume.
    #[serde(default)]
    pub present: bool,
    /// Free bytes of the filesystem holding the volume; `None` when it could not be measured.
    #[serde(default)]
    pub free_bytes: Option<u64>,
    /// Copies on this machine: one per pod instance (pod scope), else one.
    #[serde(default)]
    pub copies: u64,
    /// Bytes held by the largest copy.
    #[serde(default)]
    pub largest_bytes: u64,
    /// Bytes held by every copy together.
    #[serde(default)]
    pub total_bytes: u64,
    /// The measurement stopped at its entry bound: the byte counts are lower bounds.
    #[serde(default)]
    pub partial: bool,
}

/// Entries one measurement visits at most; past it the counts are lower bounds.
const USAGE_ENTRY_BOUND: u64 = 4_000_000;

/// Bytes allocated under `dir` (what `du` counts), not following symlinks.
fn held_bytes(dir: &Path, budget: &mut u64) -> (u64, bool) {
    use std::os::unix::fs::MetadataExt;
    let mut total = 0u64;
    let mut stack = vec![dir.to_path_buf()];
    while let Some(d) = stack.pop() {
        let Ok(entries) = std::fs::read_dir(&d) else {
            continue;
        };
        for entry in entries.flatten() {
            if *budget == 0 {
                return (total, true);
            }
            *budget -= 1;
            let Ok(meta) = entry.path().symlink_metadata() else {
                continue;
            };
            total = total.saturating_add(meta.blocks().saturating_mul(512));
            if meta.is_dir() {
                stack.push(entry.path());
            }
        }
    }
    (total, false)
}

/// Measures the `local` persistent volume `name` of `app` (empty for a top-level volume) on
/// this machine. A top-level volume of app or pod scope lives under each mounting app, so only
/// the free space is measured for it.
pub fn local_usage(
    cfg: &crate::NodeConfig,
    app: &str,
    name: &str,
    scope: VolumeScope,
) -> Result<VolumeUsage> {
    let name = component(name)?;
    let base = match (scope, app) {
        (VolumeScope::Cluster, _) => Some(cfg.volumes_dir().join("_cluster").join(name)),
        (_, "") => None,
        (_, app) => Some(cfg.volumes_dir().join(component(app)?).join(name)),
    };
    let mut usage = VolumeUsage::default();
    let measured_at = [
        base.clone(),
        Some(cfg.volumes_dir()),
        Some(cfg.data_dir.clone()),
    ]
    .into_iter()
    .flatten()
    .find(|p| p.is_dir());
    usage.free_bytes = measured_at.and_then(|p| crate::cluster::filesystem_free(&p).ok());
    let Some(base) = base.filter(|b| b.is_dir()) else {
        return Ok(usage);
    };
    usage.present = true;
    let mut budget = USAGE_ENTRY_BOUND;
    let copies: Vec<PathBuf> = if scope == VolumeScope::Pod {
        let mut out = Vec::new();
        for pod in std::fs::read_dir(&base)?.flatten() {
            if !pod.path().is_dir() {
                continue;
            }
            for ordinal in std::fs::read_dir(pod.path())?.flatten() {
                if ordinal.path().is_dir() {
                    out.push(ordinal.path());
                }
            }
        }
        out
    } else {
        vec![base]
    };
    for copy in &copies {
        let (bytes, partial) = held_bytes(copy, &mut budget);
        usage.copies += 1;
        usage.largest_bytes = usage.largest_bytes.max(bytes);
        usage.total_bytes = usage.total_bytes.saturating_add(bytes);
        usage.partial |= partial;
    }
    Ok(usage)
}

/// Create only the daemon-managed child. If an operator removes or unmounts the configured
/// base between validation and creation, this call cannot recreate the base itself.
fn ensure_child_directory(path: &Path) -> Result<()> {
    match std::fs::create_dir(path) {
        Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists && path.is_dir() => Ok(()),
        result => Ok(result?),
    }
}

/// Removes the volume directories that outlived what owns them: an ephemeral directory once
/// its allocation is no longer in the view and has no container here (the view cached before
/// a full disk may be older than a container that runs), and a `local` persistent volume's
/// data once the volume left committed state (see [`collect_persistent`]).
pub fn collect(
    cfg: &crate::NodeConfig,
    view: &View,
    observed: &[ContainerStatus],
    seen: &mut BTreeSet<String>,
) -> crate::Result<()> {
    collect_ephemeral(cfg, view, observed);
    collect_persistent(cfg, view, observed, seen);
    sweep_mounts(cfg, view, observed);
    Ok(())
}

/// Only remove the physical directory named by a committed claim. A stale
/// view can never erase a new disk with the same app, name and slot.
pub(super) fn clean_local(
    cfg: &crate::NodeConfig,
    view: &View,
    observed: &[ContainerStatus],
) -> Result<Vec<String>> {
    let Some(value) = view.extra.get(LOCAL_CLEANUP_KEY) else {
        return Ok(Vec::new());
    };
    let disks: Vec<crate::state::volumes::LocalDisk> = serde_json::from_value(value.clone())?;
    let mut cleaned = Vec::new();
    for disk in disks {
        if !disk.cleanup
            || observed.iter().any(|c| {
                c.alloc().as_ref() == Some(&disk.instance)
                    && AllocKey::of_container(c)
                        .and_then(|k| row(view, &k))
                        .is_none_or(|a| {
                            a.pod.image.is_empty() || a.volumes.iter().any(|v| v.name == disk.name)
                        })
            })
        {
            continue;
        }
        let path = cfg
            .volumes_dir()
            .join(component(&disk.instance.app)?)
            .join(component(&disk.name)?)
            .join(component(&disk.instance.pod)?)
            .join(format!(
                "{}.{}",
                disk.instance.ordinal,
                component(&disk.id)?
            ));
        match std::fs::remove_dir_all(&path) {
            Ok(()) => cleaned.push(disk.id),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => cleaned.push(disk.id),
            Err(e) => tracing::warn!(volume_id=%disk.id,"pending local cleanup: {e}"),
        }
    }
    Ok(cleaned)
}

// ───────────────────────── provisioned volumes (P7) ─────────────────────────
//
// An external persistent disk (driver `external`) or a shared NFS export (driver `nfs`) is
// mounted at `volumes/_mounts/<volume_id>` and bound into the containers of its slot (or of
// its app) from there. The machine mounts only what its view says is ready for it
// (`ViewVolume::mountable_on`); until then a pod waits and its status says why
// ([`waiting_for`]). A disk is formatted ext4 at its first mount when blank or with a one-shot
// EBS create grant; a disk that holds anything else but no filesystem the host recognizes is
// refused (never formatted). While a disk cannot be mounted (not found, refused, or its
// filesystem does not mount), the pod stays pending with the reason ([`MOUNT_FAILED_PREFIX`])
// and its start is tried again under backoff. A disk is unmounted once no
// container of its slot runs here (before the leader asks for its detach), and grown online
// once its provisioned size grew.
//
// With the `integration-faults` feature and `NodeConfig::fake_block_devices` set, no device,
// filesystem or mount is touched: `<dir>/<external_id>/` stands for an attached disk (made on
// first use), its `.nca-filesystem` file for a filesystem, `<dir>/nfs/<export>/` for an NFS
// export, and `<dir>/journal` records each format, mount, unmount and grow.

/// Directory (under `volumes/`) of the mount points of provisioned volumes.
pub const MOUNTS_DIR: &str = "_mounts";

fn mounts_root(cfg: &crate::NodeConfig) -> PathBuf {
    cfg.volumes_dir().join(MOUNTS_DIR)
}

#[cfg(feature = "integration-faults")]
fn fake_root(cfg: &crate::NodeConfig) -> Option<PathBuf> {
    cfg.fake_block_devices.clone()
}

#[cfg(not(feature = "integration-faults"))]
fn fake_root(_cfg: &crate::NodeConfig) -> Option<PathBuf> {
    None
}

/// The provisioned volume a mount of `alloc` refers to, if `vol` is one.
fn provisioned<'a>(view: &'a View, alloc: &ViewAllocation, vol: &Volume) -> Option<&'a ViewVolume> {
    let slot = match vol.driver.name.as_str() {
        "external" => Some(alloc.record.instance.ordinal),
        "nfs" => None,
        _ => return None,
    };
    view.provisioned_volumes
        .iter()
        .find(|v| v.app == alloc.record.instance.app && v.name == vol.name && v.slot == slot)
}

/// Whether the version of `alloc` mounts the provisioned volume `v` of its app.
fn mounts(alloc: &ViewAllocation, v: &ViewVolume) -> bool {
    (alloc.volumes.iter()).any(|x| x.name == v.name && is_provisioned(x))
}

fn is_provisioned(vol: &Volume) -> bool {
    matches!(vol.driver.name.as_str(), "external" | "nfs")
}

/// Whether the start of `alloc` may have to mount something.
pub fn mounts_any(alloc: &ViewAllocation) -> bool {
    alloc.volumes.iter().any(is_provisioned)
}

/// Why `alloc` cannot start yet: a provisioned volume it mounts is not ready on this
/// machine (`None`: every volume is ready, or it mounts none).
pub fn waiting_for(view: &View, alloc: &ViewAllocation) -> Option<String> {
    for m in &alloc.pod.mounts {
        let Some(vol) = alloc.volumes.iter().find(|v| v.name == m.volume) else {
            continue;
        };
        if !is_provisioned(vol) {
            continue;
        }
        let display = match vol.driver.name.as_str() {
            "external" => format!("{}-{}", vol.name, alloc.record.instance.ordinal),
            _ => vol.name.clone(),
        };
        match provisioned(view, alloc, vol) {
            None => return Some(format!("waiting for volume {display} to be created")),
            Some(v) if !v.mountable_on(view.machine) => return v.waiting_reason(view.machine),
            Some(_) => {}
        }
    }
    None
}

/// The host path bound for mount `vol` of `alloc`: a provisioned volume's mount (mounted by
/// [`prepare`]), else [`host_path`].
pub fn bind_source(
    cfg: &crate::NodeConfig,
    view: &View,
    alloc: &ViewAllocation,
    vol: &Volume,
) -> Result<PathBuf> {
    if !is_provisioned(vol) {
        let rec = &alloc.record;
        return host_path(
            cfg,
            &rec.instance.app,
            vol,
            &rec.instance,
            rec.generation,
            rec.allocated_at,
        );
    }
    let v = provisioned(view, alloc, vol)
        .filter(|v| v.mountable_on(view.machine))
        .ok_or_else(|| {
            Error::unavailable(format!("volume {} is not ready on this machine", vol.name))
        })?;
    mounted_at(cfg, v)?.ok_or_else(|| {
        Error::unavailable(format!("volume {} is not mounted yet", v.display_name()))
    })
}

/// Start of the error of a start that could not mount a provisioned volume of its pod on this
/// machine (its disk has not appeared, is refused, or its filesystem does not mount): the
/// machine reports the pod pending with it, not failed, and tries the start again under
/// backoff (`reconciler::record_start_error`).
const MOUNT_FAILED_PREFIX: &str = "cannot mount volume ";

/// Whether a start error is a volume that could not be mounted ([`MOUNT_FAILED_PREFIX`]).
pub fn mount_failed(message: &str) -> bool {
    message.starts_with(MOUNT_FAILED_PREFIX)
}

/// Mounts the provisioned volumes `alloc` needs (formatting a blank disk first), off the
/// async workers. Done before its container is created and before each later start: a machine
/// that was off has its containers and none of their mounts. `Err`: one is not mounted, and the
/// container would write to this machine's own disk.
pub async fn prepare(
    ctx: &super::MachineContext,
    view: &View,
    alloc: &ViewAllocation,
) -> Result<()> {
    let mut wanted = Vec::new();
    for m in &alloc.pod.mounts {
        let Some(vol) = alloc.volumes.iter().find(|v| v.name == m.volume) else {
            continue;
        };
        if !is_provisioned(vol) {
            continue;
        }
        let v = provisioned(view, alloc, vol)
            .filter(|v| v.mountable_on(view.machine))
            .ok_or_else(|| {
                let name = &vol.name;
                Error::unavailable(format!("{MOUNT_FAILED_PREFIX}{name}: it is not ready here"))
            })?;
        wanted.push(v.clone());
    }
    if wanted.is_empty() {
        return Ok(());
    }
    let ctx = ctx.clone();
    tokio::task::spawn_blocking(move || {
        for v in &wanted {
            ensure_mounted(&ctx, v).map_err(|e| Error {
                message: format!("{MOUNT_FAILED_PREFIX}{}: {}", v.display_name(), e.message),
                ..e
            })?;
        }
        Ok(())
    })
    .await
    .map_err(|e| Error::internal(format!("mounting volumes stopped: {e}")))?
}

/// A disk of a removed pod that could not be unmounted: the slot's removal is not confirmed
/// while it is mounted (the leader detaches a disk only after the slot's allocation left the
/// machine), and the reason is the volume's status message.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct UnmountFailure {
    pub volume_id: String,
    pub reason: String,
}

/// Start of the message of a `Stopping` report that carries an [`UnmountFailure`] to the
/// voters (`machine::status::ingest` turns it into the volume's status message).
const UNMOUNT_FAILED_PREFIX: &str = "volume still mounted: ";

impl UnmountFailure {
    /// The report message: `volume still mounted: <volume_id>: <reason>`.
    pub fn message(&self) -> String {
        format!("{UNMOUNT_FAILED_PREFIX}{}: {}", self.volume_id, self.reason)
    }

    /// The failure a report message carries, if it is one.
    pub fn parse(message: &str) -> Option<UnmountFailure> {
        let (volume_id, reason) = message
            .strip_prefix(UNMOUNT_FAILED_PREFIX)?
            .split_once(": ")?;
        component(volume_id).ok()?;
        Some(UnmountFailure {
            volume_id: volume_id.to_string(),
            reason: reason.to_string(),
        })
    }
}

/// Unmounts the persistent disks of `instance` that no other active allocation of it here
/// mounts, by its own version (its container was just removed): the leader detaches a disk only
/// after the last allocation that mounts it left this machine. `Err`: a disk is still mounted
/// (the first failure; every disk was tried).
pub async fn release(
    cfg: &std::sync::Arc<crate::NodeConfig>,
    view: Option<&View>,
    key: &AllocKey,
) -> std::result::Result<(), UnmountFailure> {
    let Some(view) = view else {
        return Ok(());
    };
    let i = &key.instance;
    let still_here = |v: &ViewVolume| {
        view.allocations.iter().any(|a| {
            a.record.instance == *i
                && a.record.state == AllocationState::Active
                && AllocKey::of(a) != *key
                && mounts(a, v)
        })
    };
    let disks: Vec<ViewVolume> = view
        .provisioned_volumes
        .iter()
        .filter(|v| v.app == i.app && v.slot == Some(i.ordinal) && i.pod == "main")
        .filter(|v| !still_here(v))
        .cloned()
        .collect();
    if disks.is_empty() {
        return Ok(());
    }
    let cfg = cfg.clone();
    tokio::task::spawn_blocking(move || {
        let mut first = Ok(());
        for v in &disks {
            if let Err(e) = unmount(&cfg, &v.volume_id) {
                tracing::warn!(volume = %v.volume_id, "unmounting a volume failed: {e}");
                if first.is_ok() {
                    first = Err(UnmountFailure {
                        volume_id: v.volume_id.clone(),
                        reason: e.message.chars().take(512).collect(),
                    });
                }
            }
        }
        first
    })
    .await
    .unwrap_or_else(|e| {
        Err(UnmountFailure {
            volume_id: String::new(),
            reason: format!("unmounting stopped: {e}"),
        })
    })
}

fn journal(root: &Path, line: &str) {
    use std::io::Write;
    let _ = std::fs::create_dir_all(root);
    if let Ok(mut f) = std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(root.join("journal"))
    {
        let _ = writeln!(f, "{line}");
    }
}

/// A path component from an id or export: unsafe bytes become `_`.
fn sanitized(s: &str) -> String {
    let out: String = s
        .chars()
        .map(|c| {
            if c.is_ascii_alphanumeric() || matches!(c, '_' | '.' | '-') {
                c
            } else {
                '_'
            }
        })
        .collect();
    if out.is_empty() || out == "." || out == ".." {
        format!("_{out}")
    } else {
        out
    }
}

/// The marker of a mounted volume: `_mounts/<volume_id>.mounted` holding the bound path and
/// the size the filesystem was last grown to.
#[derive(serde::Serialize, serde::Deserialize)]
struct Marker {
    path: PathBuf,
    #[serde(default)]
    device: Option<PathBuf>,
    #[serde(default)]
    size_bytes: Option<u64>,
    /// The boot in which its unmount began: until the marker is gone, something may still use it.
    #[serde(default)]
    unmount_boot: Option<String>,
}

fn marker_path(cfg: &crate::NodeConfig, volume_id: &str) -> Result<PathBuf> {
    Ok(mounts_root(cfg).join(format!("{}.mounted", component(volume_id)?)))
}

fn read_marker(cfg: &crate::NodeConfig, volume_id: &str) -> Option<Marker> {
    let raw = std::fs::read(marker_path(cfg, volume_id).ok()?).ok()?;
    serde_json::from_slice(&raw).ok()
}

fn write_marker(cfg: &crate::NodeConfig, volume_id: &str, m: &Marker) -> Result<()> {
    std::fs::create_dir_all(mounts_root(cfg))?;
    std::fs::write(marker_path(cfg, volume_id)?, serde_json::to_vec(m)?)?;
    Ok(())
}

/// Where `v` is mounted, if it is.
fn mounted_at(cfg: &crate::NodeConfig, v: &ViewVolume) -> Result<Option<PathBuf>> {
    let Some(m) = read_marker(cfg, &v.volume_id) else {
        return Ok(None);
    };
    if fake_root(cfg).is_some() {
        return Ok(m.path.is_dir().then_some(m.path));
    }
    if v.ebs_create.is_some() {
        let target = mounts_root(cfg).join(component(&v.volume_id)?);
        if m.path != target || !is_mountpoint(&target) {
            return Ok(None);
        }
        let disk = EbsDisk::open(
            &find_device(v)?,
            v.external_id.as_deref().unwrap_or_default(),
        )?;
        return Ok(disk.mounted(&target)?.then_some(target));
    }
    Ok(is_mountpoint(&m.path).then_some(m.path))
}

/// (1.1.0, usage) The bytes provisioned volume `v` holds where it is mounted here (what `du`
/// counts, at most [`USAGE_ENTRY_BOUND`] entries: past it a lower bound). `None` when it is
/// not mounted on this machine. Blocking: it walks the volume.
pub fn mounted_bytes(cfg: &crate::NodeConfig, v: &ViewVolume) -> Option<u64> {
    let path = mounted_at(cfg, v).ok().flatten()?;
    let mut budget = USAGE_ENTRY_BOUND;
    Some(held_bytes(&path, &mut budget).0)
}

/// Whether `path` is a mount point (`/proc/self/mountinfo`).
fn is_mountpoint(path: &Path) -> bool {
    let Ok(info) = std::fs::read_to_string("/proc/self/mountinfo") else {
        return false;
    };
    let want = path.to_string_lossy().replace(' ', "\\040");
    info.lines()
        .filter_map(|l| l.split(' ').nth(4))
        .any(|p| p == want)
}

fn run(cmd: &str, args: &[&str]) -> Result<std::process::Output> {
    std::process::Command::new(cmd)
        .args(args)
        // `folder_missing` reads a message.
        .env("LC_ALL", "C")
        .output()
        .map_err(|e| Error::unavailable(format!("{cmd} could not run: {e}")))
}

fn run_ok(cmd: &str, args: &[&str]) -> Result<()> {
    succeeded(cmd, &run(cmd, args)?)
}

fn succeeded(cmd: &str, out: &std::process::Output) -> Result<()> {
    if out.status.success() {
        return Ok(());
    }
    let err = String::from_utf8_lossy(&out.stderr);
    Err(Error::unavailable(format!(
        "{cmd} failed: {}",
        err.trim().chars().take(512).collect::<String>()
    )))
}

/// The block device of an attached disk: the handler's `device` hint, else a
/// `/dev/disk/by-id` link or a `/sys/block/*/serial` naming its external id (with or without
/// dashes: AWS NVMe serials drop the dash of `vol-...`).
fn find_device(v: &ViewVolume) -> Result<PathBuf> {
    let ext = v.external_id.as_deref().unwrap_or_default();
    if let Some(d) = v.device.as_deref() {
        let p = Path::new(d);
        if p.exists() {
            return Ok(std::fs::canonicalize(p)?);
        }
    }
    let plain = ext.replace('-', "");
    let names = |s: &str| !ext.is_empty() && (s.contains(ext) || s.contains(&plain));
    if let Ok(links) = std::fs::read_dir("/dev/disk/by-id") {
        let mut found: Vec<PathBuf> = links
            .flatten()
            .filter(|e| {
                let n = e.file_name().to_string_lossy().into_owned();
                names(&n) && !n.contains("-part")
            })
            .filter_map(|e| std::fs::canonicalize(e.path()).ok())
            .collect();
        found.sort();
        if let Some(d) = found.into_iter().next() {
            return Ok(d);
        }
    }
    if let Ok(blocks) = std::fs::read_dir("/sys/block") {
        for b in blocks.flatten() {
            let serial = std::fs::read_to_string(b.path().join("device").join("serial"))
                .or_else(|_| std::fs::read_to_string(b.path().join("serial")))
                .unwrap_or_default();
            if names(serial.trim()) {
                return Ok(Path::new("/dev").join(b.file_name()));
            }
        }
    }
    Err(Error::unavailable(format!(
        "disk {ext} is not attached to this machine (no device names it)"
    )))
}

/// Bytes [`blank`] reads at the start and at the end of a disk.
const BLANK_EDGE: u64 = 1 << 20;
/// Bytes [`blank`] reads where a filesystem may keep a copy of its superblock.
const BLANK_SPOT: u64 = 4096;

/// The `(offset, length)` ranges [`blank`] reads on a disk of `size` bytes: the first and the
/// last MiB (partition tables, backup GPT, the superblocks and labels of most filesystems,
/// RAID and LVM), the btrfs superblock copies (64 MiB, 256 GiB), and every ext4 backup
/// superblock inside the disk for 1, 2 and 4 KiB blocks (groups 1 and the powers of 3, 5 and
/// 7), which outlive a damaged or zeroed start.
fn blank_spots(size: u64) -> Vec<(u64, u64)> {
    let edge = size.min(BLANK_EDGE);
    let mut spots = vec![(0, edge), (size - edge, edge)];
    for at in [64u64 << 20, 256 << 30] {
        if at + BLANK_SPOT <= size {
            spots.push((at, BLANK_SPOT));
        }
    }
    for block in [1024u64, 2048, 4096] {
        let group = 8 * block * block;
        // With 1 KiB blocks the groups start at block 1.
        let first = if block == 1024 { 1024 } else { 0 };
        for base in [3u64, 5, 7] {
            let mut g = 1u64;
            while let Some(at) = g.checked_mul(group).and_then(|o| o.checked_add(first)) {
                if at.saturating_add(BLANK_SPOT) > size {
                    break;
                }
                spots.push((at, BLANK_SPOT));
                let Some(next) = g.checked_mul(base) else {
                    break;
                };
                g = next;
            }
        }
    }
    spots.sort_unstable();
    spots.dedup();
    spots
}

/// Whether every byte of [`blank_spots`] on `device` is zero: a disk nothing was written to (a
/// disk whose sampled regions read zero). Reads at most a few MiB.
fn blank(device: &Path) -> Result<bool> {
    use std::io::{Seek, SeekFrom};
    use std::os::unix::fs::FileExt;
    let unreadable =
        |e: std::io::Error| Error::unavailable(format!("reading {} failed: {e}", device.display()));
    let mut f = std::fs::File::open(device).map_err(unreadable)?;
    let size = f.seek(SeekFrom::End(0)).map_err(unreadable)?;
    let mut buf = Vec::new();
    for (at, len) in blank_spots(size) {
        buf.resize(len as usize, 0);
        f.read_exact_at(&mut buf, at).map_err(unreadable)?;
        if buf.iter().any(|b| *b != 0) {
            return Ok(false);
        }
    }
    Ok(true)
}

/// Keep the opened block device and its kernel attachment generation across the quorum
/// round trip. A reused NVMe slot or a by-id substring match cannot stand in for the disk.
struct EbsDisk<'a> {
    file: std::fs::File,
    sys: PathBuf,
    sequence: String,
    external: &'a str,
}

impl<'a> EbsDisk<'a> {
    fn open(dev: &Path, external: &'a str) -> Result<Self> {
        let name = dev
            .file_name()
            .filter(|s| s.as_encoded_bytes().starts_with(b"nvme"))
            .ok_or_else(|| Error::unavailable("expected a whole NVMe EBS disk"))?;
        let sys = Path::new("/sys/block").join(name);
        let sequence = std::fs::read_to_string(sys.join("diskseq"))?;
        let file = std::fs::File::open(dev)?;
        let disk = EbsDisk {
            file,
            sys,
            sequence,
            external,
        };
        disk.verify()?;
        Ok(disk)
    }

    fn lock(&self) -> Result<()> {
        self.file
            .try_lock()
            .map_err(|_| Error::unavailable("EBS disk is busy"))?;
        self.verify()
    }

    // EC2 can confirm growth before this kernel sees the new capacity. Growing
    // to the old device size would succeed without enlarging the filesystem.
    fn require_size(&self, want: u64) -> Result<u64> {
        use std::io::{Seek, SeekFrom};
        let bytes = (&self.file).seek(SeekFrom::End(0))?;
        if bytes < want {
            return Err(Error::unavailable("waiting for the new EBS disk size"));
        }
        Ok(bytes)
    }

    // The source in the mount table names the fd held at mount time. Once it closes,
    // resize2fs can miss the mount. Use its online ext4 operation on the mounted
    // directory itself, under the disk lock. Other filesystems can still be mounted.
    fn grow_ext4(&self, target: &Path, want: u64) -> Result<bool> {
        use std::os::fd::AsRawFd;
        use std::os::unix::fs::{MetadataExt, OpenOptionsExt};

        let root = std::fs::File::options()
            .read(true)
            .custom_flags(libc::O_DIRECTORY | libc::O_NOFOLLOW)
            .open(target)?;
        if !self.mounted(target)? || root.metadata()?.dev() != self.file.metadata()?.rdev() {
            return Err(Error::unavailable(
                "EBS disk not mounted at the expected path",
            ));
        }
        let bytes = self.require_size(want)?;
        let kind = run(
            "blkid",
            &["-p", "-s", "TYPE", "-o", "value", &self.source()],
        )?;
        if !kind.status.success() {
            return Err(Error::unavailable("cannot identify mounted EBS filesystem"));
        }
        if kind.stdout.trim_ascii() != b"ext4" {
            return Ok(false);
        }

        let mut stat = std::mem::MaybeUninit::<libc::statfs>::uninit();
        // SAFETY: root stays open, and fstatfs writes into storage for one statfs.
        if unsafe { libc::fstatfs(root.as_raw_fd(), stat.as_mut_ptr()) } != 0 {
            return Err(std::io::Error::last_os_error().into());
        }
        // SAFETY: fstatfs initialized stat on success.
        let stat = unsafe { stat.assume_init() };
        if stat.f_type != libc::EXT4_SUPER_MAGIC {
            return Err(Error::unavailable("expected a mounted ext4 filesystem"));
        }
        // Fill the whole device as resize2fs does. ext4 accepts its current size
        // unchanged. f_blocks excludes metadata and cannot tell us that size.
        let blocks = u64::try_from(stat.f_bsize)
            .ok()
            .and_then(|block_size| bytes.checked_div(block_size))
            .filter(|&n| n != 0)
            .ok_or_else(|| Error::unavailable("invalid ext4 block size"))?;
        let resize = libc::_IOW::<u64>(u32::from(b'f'), 16); // EXT4_IOC_RESIZE_FS
        self.verify()?;
        // SAFETY: the ioctl reads one u64 from a live pointer on the verified root fd.
        if unsafe { libc::ioctl(root.as_raw_fd(), resize, &raw const blocks) } != 0 {
            let err = std::io::Error::last_os_error();
            return Err(Error::unavailable(format!(
                "growing mounted ext4 failed: {err}"
            )));
        }
        self.verify()?;
        Ok(true)
    }

    fn source(&self) -> String {
        use std::os::fd::AsRawFd;
        format!("/proc/{}/fd/{}", std::process::id(), self.file.as_raw_fd())
    }

    // A prior mount may have succeeded before the marker was written. Recover only the
    // expected filesystem root. An unreadable table or another mount is never "absent".
    fn mounted(&self, target: &Path) -> Result<bool> {
        use std::os::unix::fs::MetadataExt;
        self.verify()?;
        let wrong = || Error::unavailable("unexpected EBS mount target");
        if std::fs::canonicalize(target)? != target {
            return Err(wrong());
        }
        let mount = target
            .to_string_lossy()
            .replace('\\', "\\134")
            .replace(' ', "\\040")
            .replace('\t', "\\011")
            .replace('\n', "\\012");
        let mut found = false;
        for line in std::fs::read_to_string("/proc/self/mountinfo")?.lines() {
            let mut fields = line.split(' ').skip(3);
            let root = fields.next();
            if fields.next() == Some(mount.as_str()) {
                if found
                    || root != Some("/")
                    || std::fs::metadata(target)?.dev() != self.file.metadata()?.rdev()
                {
                    return Err(wrong());
                }
                found = true;
            }
        }
        Ok(found)
    }

    fn verify(&self) -> Result<()> {
        use std::os::unix::fs::{FileTypeExt, MetadataExt};
        let m = self.file.metadata()?;
        let read = |field: &str| std::fs::read_to_string(self.sys.join(field));
        if !m.file_type().is_block_device()
            || read("dev")?.trim() != format!("{}:{}", libc::major(m.rdev()), libc::minor(m.rdev()))
            || read("device/model")?.trim() != "Amazon Elastic Block Store"
            || read("device/serial")?.trim() != self.external.replace('-', "")
            || self.sequence.trim().parse::<u64>().unwrap_or_default() == 0
            || read("diskseq")? != self.sequence
        {
            return Err(Error::unavailable(
                "EBS disk identity changed or could not be verified",
            ));
        }
        Ok(())
    }
}

fn mount_ebs(
    ctx: &super::MachineContext,
    v: &ViewVolume,
    dev: PathBuf,
    external: &str,
    request: &str,
    target: PathBuf,
) -> Result<PathBuf> {
    let disk = EbsDisk::open(&dev, external)?;
    disk.lock()?;
    if let Some(want) = v.size_bytes {
        disk.require_size(want)?;
    }
    let path = disk.source();
    let record = || {
        // Unmount removes the old marker. A spent grant may now be on a different
        // machine, with an ext4 filesystem smaller than its provisioned disk. Keep
        // the mount tracked but its size unknown until growth succeeds. A failure
        // leaves the sweep able to retry after this lock is released.
        if request.is_empty()
            && let Some(want) = v.size_bytes
        {
            write_marker(
                &ctx.cfg,
                &v.volume_id,
                &Marker {
                    path: target.clone(),
                    device: Some(dev.clone()),
                    size_bytes: None,
                    unmount_boot: None,
                },
            )?;
            disk.grow_ext4(&target, want)?;
        }
        record_mount(&ctx.cfg, v, target.clone(), Some(dev.clone()))
    };
    if disk.mounted(&target)? {
        return record();
    }
    let claimed = if request.is_empty() {
        false
    } else {
        tokio::runtime::Handle::current().block_on(async {
            let body = serde_json::json!([request, external]);
            for addr in super::voters(ctx) {
                let client = super::peer_client(ctx, addr);
                let claim = client.request::<bool>(
                    "POST",
                    crate::api::peer::CLAIM_EBS_PATH,
                    Some(&body),
                    &[],
                );
                if let Ok(Ok(applied)) =
                    tokio::time::timeout(std::time::Duration::from_secs(10), claim).await
                {
                    return Ok::<bool, Error>(applied);
                }
            }
            Err(Error::unavailable("no confirmed EBS initialization claim"))
        })?
    };
    if !disk.mounted(&target)? {
        ensure_filesystem(Path::new(&path), Some((&disk, claimed)))?;
        if !disk.mounted(&target)? {
            // Keep the fd source intact. No helper may re-resolve it via a reused /dev path.
            run_ok(
                "mount",
                &[
                    "--no-canonicalize",
                    "--internal-only",
                    "-o",
                    "noatime",
                    &path,
                    &target.to_string_lossy(),
                ],
            )?;
        }
    }
    if !disk.mounted(&target)? {
        return Err(Error::unavailable("EBS mount not visible"));
    }
    record()
}

/// Read every usual probe range even under a grant. Refuse surviving ext and btrfs
/// backups and partition headers if the primary signature is damaged.
fn check_ebs_metadata(mut f: &std::fs::File) -> Result<()> {
    use std::io::{Seek, SeekFrom};
    use std::os::unix::fs::FileExt;
    let size = f.seek(SeekFrom::End(0))?;
    if size < BLANK_EDGE {
        return Err(Error::unavailable("unknown EBS size"));
    }
    let mut buf = Vec::new();
    for (at, len) in blank_spots(size) {
        buf.resize(len as usize, 0);
        f.read_exact_at(&mut buf, at)?;
        if buf.chunks_exact(1024).any(|b| {
            (b[56..58] == [0x53, 0xef] && b[25..28] == [0; 3])
                || &b[64..72] == b"_BHRfS_M"
                || &b[..8] == b"EFI PART"
                || &b[512..520] == b"EFI PART"
        }) {
            return Err(Error::unavailable("EBS disk has surviving metadata"));
        }
    }
    Ok(())
}

/// Formats a blank device ext4; refuses one that holds anything but a filesystem. `mkfs.ext4`
/// writes the primary superblock at its end, so a format cut short (the daemon or the host
/// stopped during it) leaves a disk with no filesystem `blkid` sees that is not blank: it is
/// refused like any other until an operator clears it, never formatted over.
fn ensure_filesystem(device: &Path, ebs: Option<(&EbsDisk, bool)>) -> Result<()> {
    let dev = device.to_string_lossy().into_owned();
    let out = run("blkid", &["-p", "-s", "TYPE", "-o", "value", &dev])?;
    match out.status.code() {
        // No filesystem the host recognizes: a new disk only if nothing was ever written to it.
        Some(2) => {
            if let Some((disk, claimed)) = ebs {
                if !claimed || !out.stderr.is_empty() || !out.stdout.is_empty() {
                    return Err(Error::unavailable(
                        "no filesystem and no safe EBS initialization",
                    ));
                }
                check_ebs_metadata(&disk.file)?;
                disk.verify()?;
                return run_ok("mkfs.ext4", &["-q", "-L", "nca", &dev]);
            }
            if !blank(device)? {
                return Err(Error::unavailable(format!(
                    "device {dev} holds data but no filesystem this machine recognizes; it is \
                     not formatted. If its data is not needed, zero it (`blkdiscard -z {dev}`) \
                     or make a filesystem on it (`mkfs.ext4 {dev}`)"
                )));
            }
            run_ok("mkfs.ext4", &["-q", "-F", "-L", "nca", &dev])?;
            tracing::info!(device = %dev, "formatted a new volume disk (ext4)");
            Ok(())
        }
        Some(0) if !String::from_utf8_lossy(&out.stdout).trim().is_empty() => Ok(()),
        Some(0) => Err(Error::unavailable(format!(
            "device {dev} has a partition table but no filesystem; it is not formatted"
        ))),
        _ => Err(Error::unavailable(format!(
            "blkid could not read device {dev}: {}",
            String::from_utf8_lossy(&out.stderr).trim()
        ))),
    }
}

/// Mounts `v` (formatting a blank disk first) unless it is mounted; grows it when its size
/// grew.
fn ensure_mounted(ctx: &super::MachineContext, v: &ViewVolume) -> Result<PathBuf> {
    let cfg = &ctx.cfg;
    if let Some(path) = mounted_at(cfg, v)? {
        grow_if_needed(cfg, v)?;
        return Ok(path);
    }
    let ext = v
        .external_id
        .as_deref()
        .ok_or_else(|| Error::unavailable(format!("volume {} has no disk yet", v.volume_id)))?;
    if let Some(root) = fake_root(cfg) {
        let (path, device) = match &v.nfs {
            Some(nfs) => (root.join("nfs").join(sanitized(nfs)), None),
            None => {
                let dev = root.join(component(ext)?);
                std::fs::create_dir_all(&dev)?;
                if !dev.join(".nca-filesystem").exists() {
                    std::fs::write(dev.join(".nca-filesystem"), b"ext4\n")?;
                    journal(&root, &format!("format {ext}"));
                }
                (dev.clone(), Some(dev))
            }
        };
        std::fs::create_dir_all(&path)?;
        journal(&root, &format!("mount {} {ext}", v.volume_id));
        write_marker(
            cfg,
            &v.volume_id,
            &Marker {
                path: path.clone(),
                device,
                size_bytes: v.size_bytes,
                unmount_boot: None,
            },
        )?;
        return Ok(path);
    }
    let target = mounts_root(cfg).join(component(&v.volume_id)?);
    std::fs::create_dir_all(&target)?;
    // Before 1.2.12 a container could start without its volume and write here.
    let hides = !is_mountpoint(&target) && std::fs::read_dir(&target)?.next().is_some();
    let path = mount(ctx, v, ext, target)?;
    if hides {
        tracing::warn!(volume = %v.volume_id, path = %path.display(),
            "this folder has files from before its volume was mounted: hidden by it, not deleted");
    }
    Ok(path)
}

fn mount(
    ctx: &super::MachineContext,
    v: &ViewVolume,
    ext: &str,
    target: PathBuf,
) -> Result<PathBuf> {
    let cfg = &ctx.cfg;
    let t = target.to_string_lossy().into_owned();
    let device = match &v.nfs {
        Some(nfs) => {
            match mount_nfs(nfs, &target) {
                Err(e) if folder_missing(&e) => {
                    make_folder(cfg, nfs)?;
                    mount_nfs(nfs, &target)?;
                }
                other => other?,
            }
            None
        }
        None => {
            let dev = find_device(v)?;
            if let Some(request) = &v.ebs_create {
                return mount_ebs(ctx, v, dev, ext, request, target);
            }
            ensure_filesystem(&dev, None)?;
            let d = dev.to_string_lossy().into_owned();
            run_ok("mount", &["-o", "noatime", &d, &t])?;
            Some(dev)
        }
    };
    record_mount(cfg, v, target, device)
}

fn record_mount(
    cfg: &crate::NodeConfig,
    v: &ViewVolume,
    target: PathBuf,
    device: Option<PathBuf>,
) -> Result<PathBuf> {
    tracing::info!(volume = %v.volume_id, path = %target.display(), "mounted a provisioned volume");
    write_marker(
        cfg,
        &v.volume_id,
        &Marker {
            path: target.clone(),
            device,
            size_bytes: v.size_bytes,
            unmount_boot: None,
        },
    )?;
    Ok(target)
}

/// `mount` waits three minutes for a server that does not answer, and the other starts and stops
/// of this machine wait with it.
const NFS_SECONDS: &str = "15";
/// How long such a server is not asked again, for any of its folders.
const NFS_SILENCE: std::time::Duration = std::time::Duration::from_secs(60);

fn mount_nfs(nfs: &str, target: &Path) -> Result<()> {
    use std::time::Instant;
    static SILENT: std::sync::Mutex<BTreeMap<String, Instant>> =
        std::sync::Mutex::new(BTreeMap::new());
    let silent = || {
        SILENT
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
    };
    let server = nfs.split(":/").next().unwrap_or(nfs);
    let no_answer = || {
        Error::unavailable(format!(
            "file server {server} did not answer in {NFS_SECONDS} s"
        ))
    };
    if (silent().get(server)).is_some_and(|since| since.elapsed() < NFS_SILENCE) {
        return Err(no_answer());
    }
    let t = target.to_string_lossy();
    let mount = ["mount", "-t", "nfs4", "-o", "hard,noatime", nfs, &t];
    let out = run("timeout", &[&[NFS_SECONDS], &mount[..]].concat())?;
    // Stopped as it ended, `mount` may have done its work.
    if out.status.code() == Some(124) && !is_mountpoint(target) {
        silent().insert(server.to_string(), Instant::now());
        return Err(no_answer());
    }
    silent().remove(server);
    if out.status.code() == Some(124) {
        return Ok(());
    }
    succeeded("mount", &out)
}

/// Whether [`mount_nfs`] failed because the server has no such folder. Only the server's own
/// answer counts: `mount` has other messages for a missing mount point or program.
fn folder_missing(e: &Error) -> bool {
    e.message
        .contains("reason given by server: No such file or directory")
}

/// (1.2.6) Makes the folder of a shared volume, `server:/path`. Nothing else would: what a
/// provider creates, on Amazon EFS for example, is an empty file system.
///
/// Mounts the nearest folder above that exists and makes what is missing below it. Another
/// machine may do the same at the same time, so a folder that is there by now is as good.
fn make_folder(cfg: &crate::NodeConfig, nfs: &str) -> Result<()> {
    // One at a time: they share the mount point.
    static ONE: std::sync::Mutex<()> = std::sync::Mutex::new(());
    let _one = ONE
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner);
    let (server, path) = nfs
        .split_once(":/")
        .ok_or_else(|| Error::invalid(format!("{nfs:?} is not server:/path")))?;
    let names: Vec<&str> = path.split('/').filter(|n| !n.is_empty()).collect();
    let above = mounts_root(cfg).join(".above");
    std::fs::create_dir_all(&above)?;
    let release = || {
        while is_mountpoint(&above) {
            let a = above.to_string_lossy();
            if run_ok("umount", &[&a]).is_err() && run_ok("umount", &["-l", &a]).is_err() {
                break;
            }
        }
    };
    // What a daemon that was killed here left behind.
    release();
    let made = (0..names.len()).rev().find_map(|existing| {
        match mount_nfs(
            &format!("{server}:/{}", names[..existing].join("/")),
            &above,
        ) {
            Ok(()) => Some(make_below(&above, &names[existing..])),
            Err(e) if folder_missing(&e) => None,
            Err(e) => Some(Err(e)),
        }
    });
    release();
    let _ = std::fs::remove_dir(&above);
    made.unwrap_or_else(|| Err(Error::unavailable(format!("{server} exports no folder"))))?;
    tracing::info!(folder = %nfs, "made the folder of a shared volume");
    Ok(())
}

/// Makes `names`, each in the one before, below the mounted `above`. The last one is the
/// volume's: any user of a pod may write there.
fn make_below(above: &Path, names: &[&str]) -> Result<()> {
    let mut path = above.to_path_buf();
    for (n, name) in names.iter().enumerate() {
        path.push(name);
        let mode = if n + 1 == names.len() { "0777" } else { "0755" };
        // The program sets the mode in the same call, whatever the daemon's umask is: a machine
        // that finds the folder finds it with its mode.
        let made = run_ok("mkdir", &["-m", mode, "--", &path.to_string_lossy()]);
        // A link on the server could lead to this machine's own files.
        let folder = std::fs::symlink_metadata(&path).is_ok_and(|m| m.is_dir());
        if !folder {
            made?;
            return Err(Error::unavailable(format!(
                "/{} on the file server is not a folder",
                names[..=n].join("/")
            )));
        }
    }
    Ok(())
}

/// Grows the filesystem of a mounted persistent disk whose provisioned size grew.
fn grow_if_needed(cfg: &crate::NodeConfig, v: &ViewVolume) -> Result<()> {
    if v.nfs.is_some() {
        return Ok(());
    }
    let Some(mut m) = read_marker(cfg, &v.volume_id) else {
        return Ok(());
    };
    let Some(want) = v.size_bytes else {
        return Ok(());
    };
    if m.size_bytes.is_some_and(|had| had >= want) {
        return Ok(());
    }
    if let Some(root) = fake_root(cfg) {
        journal(&root, &format!("grow {} {want}", v.volume_id));
    } else if let Some(dev) = &m.device {
        if v.ebs_create.is_some() {
            let disk = EbsDisk::open(dev, v.external_id.as_deref().unwrap_or_default())?;
            disk.lock()?;
            let target = mounts_root(cfg).join(component(&v.volume_id)?);
            if m.path != target || !disk.grow_ext4(&target, want)? {
                return Err(Error::unavailable(
                    "expected the volume's mounted EBS ext4 filesystem",
                ));
            }
        } else {
            run_ok("resize2fs", &[&dev.to_string_lossy()])?;
        }
        tracing::info!(volume = %v.volume_id, bytes = want, "grew a volume's filesystem");
    }
    m.size_bytes = Some(want);
    write_marker(cfg, &v.volume_id, &m)
}

/// Whether the disk `device` is still mounted somewhere, such as in another container. The last
/// mounts of a container that was just removed may take a moment to go.
fn claimed(device: &Path) -> bool {
    use std::os::unix::fs::OpenOptionsExt;
    let busy = || {
        let open = std::fs::OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_EXCL)
            .open(device);
        open.is_err_and(|e| e.raw_os_error() == Some(libc::EBUSY))
    };
    (0..10).all(|n| {
        std::thread::sleep(std::time::Duration::from_millis(if n == 0 {
            0
        } else {
            100
        }));
        busy()
    })
}

/// Unmounts volume `volume_id` if it is mounted here. `Err`: it is still in use.
fn unmount(cfg: &crate::NodeConfig, volume_id: &str) -> Result<()> {
    // One at a time: the task that stopped the container and the pass after it may both be here.
    static ONE: std::sync::Mutex<()> = std::sync::Mutex::new(());
    let _one = ONE
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner);
    let Some(mut m) = read_marker(cfg, volume_id) else {
        return Ok(());
    };
    if let Some(root) = fake_root(cfg) {
        journal(&root, &format!("unmount {volume_id}"));
    } else {
        let boot = std::fs::read_to_string("/proc/sys/kernel/random/boot_id")?;
        if is_mountpoint(&m.path) {
            if m.unmount_boot.as_ref() != Some(&boot) {
                m.unmount_boot = Some(boot.clone());
                write_marker(cfg, volume_id, &m)?;
            }
            run_ok("umount", &[&m.path.to_string_lossy()])?;
        }
        // A marker from before a reboot says nothing: its device may be another disk now.
        if m.unmount_boot == Some(boot) && m.device.as_deref().is_some_and(claimed) {
            return Err(Error::unavailable(
                "another container or program on this machine still has it mounted",
            ));
        }
        let _ = std::fs::remove_dir(&m.path);
        tracing::info!(volume = %volume_id, "unmounted a provisioned volume");
    }
    std::fs::remove_file(marker_path(cfg, volume_id)?)?;
    Ok(())
}

/// After each pass: unmounts every provisioned volume no listed allocation or container here
/// uses any more, and grows the mounted disks whose size grew.
fn sweep_mounts(cfg: &crate::NodeConfig, view: &View, observed: &[ContainerStatus]) {
    let Ok(entries) = std::fs::read_dir(mounts_root(cfg)) else {
        return;
    };
    for e in entries.flatten() {
        let name = e.file_name().to_string_lossy().into_owned();
        let Some(volume_id) = name.strip_suffix(".mounted") else {
            continue;
        };
        let v = view
            .provisioned_volumes
            .iter()
            .find(|v| v.volume_id == volume_id);
        let used = v.is_some_and(|v| {
            let uses = |i: &InstanceId| {
                i.app == v.app && v.slot.is_none_or(|s| i.pod == "main" && i.ordinal == s)
            };
            view.allocations
                .iter()
                .any(|a| uses(&a.record.instance) && mounts(a, v))
                || observed.iter().any(|c| {
                    c.alloc().is_some_and(|i| uses(&i))
                        && super::volume_observer::mounts(c, &v.name)
                })
        });
        match (used, v) {
            (true, Some(v)) => {
                if let Err(err) = grow_if_needed(cfg, v) {
                    tracing::warn!(volume = %volume_id, "growing a volume failed: {err}");
                }
            }
            _ => {
                if let Err(err) = unmount(cfg, volume_id) {
                    tracing::warn!(volume = %volume_id, "unmounting a volume failed: {err}");
                }
            }
        }
    }
}

fn collect_ephemeral(cfg: &crate::NodeConfig, view: &View, observed: &[ContainerStatus]) {
    let root = ephemeral_root(cfg);
    let held: Vec<AllocKey> = observed.iter().filter_map(AllocKey::of_container).collect();
    let Ok(apps) = std::fs::read_dir(&root) else {
        return;
    };
    for app in apps.flatten() {
        let app_name = app.file_name().to_string_lossy().into_owned();
        let Ok(instances) = std::fs::read_dir(app.path()) else {
            continue;
        };
        for inst in instances.flatten() {
            let dir = inst.file_name().to_string_lossy().into_owned();
            // An earlier daemon's `<pod>-<ordinal>` directory may still be mounted by a
            // container it started: it stays while its instance is listed.
            let listed = view.allocations.iter().any(|a| {
                let i = &a.record.instance;
                i.app == app_name
                    && (ephemeral_dir(i, a.record.generation, a.record.allocated_at) == dir
                        || format!("{}-{}", i.pod, i.ordinal) == dir)
            }) || held.iter().any(|k| {
                k.instance.app == app_name
                    && ephemeral_dir(&k.instance, k.generation, k.allocated_at) == dir
            });
            if !listed {
                if let Err(e) = std::fs::remove_dir_all(inst.path()) {
                    tracing::warn!(path = %inst.path().display(), "collecting volume failed: {e}");
                }
            }
        }
    }
}

/// Deletes `volumes/<app>/<volume>` (the `local` driver's data of an app, pod or machine
/// scoped volume) once the volume is no longer committed: with `retain = false` that is the
/// delete of the volume or its app, with `retain = true` only an explicit delete of the
/// volume. Data is deleted only for a volume this daemon saw committed before (`seen`, the
/// names of earlier views), never for a directory it cannot name, and only once neither a
/// listed allocation nor a container of the app may still mount it.
/// Cluster-scoped data (`_cluster`) is shared across apps and never collected here.
fn collect_persistent(
    cfg: &crate::NodeConfig,
    view: &View,
    observed: &[ContainerStatus],
    seen: &mut BTreeSet<String>,
) {
    let Some(committed) = view
        .extra
        .get(VOLUME_NAMES_KEY)
        .and_then(serde_json::Value::as_array)
        .map(|names| {
            names
                .iter()
                .filter_map(|n| n.as_str().map(str::to_owned))
                .collect::<BTreeSet<_>>()
        })
    else {
        return;
    };
    let covered = |names: &BTreeSet<String>, app: &str, volume: &str| {
        names.contains(&format!("{app}/{volume}")) || names.contains(&format!("/{volume}"))
    };
    let mut deferred = Vec::new();
    if let Ok(apps) = std::fs::read_dir(cfg.volumes_dir()) {
        for app in apps.flatten() {
            let app_name = app.file_name().to_string_lossy().into_owned();
            if matches!(app_name.as_str(), "_ephemeral" | "_cluster" | MOUNTS_DIR)
                || !app.path().is_dir()
            {
                continue;
            }
            let Ok(volumes) = std::fs::read_dir(app.path()) else {
                continue;
            };
            for volume in volumes.flatten() {
                let name = volume.file_name().to_string_lossy().into_owned();
                if covered(&committed, &app_name, &name) || !covered(seen, &app_name, &name) {
                    continue;
                }
                let mounts = |a: &ViewAllocation| {
                    a.pod.mounts.iter().any(|m| m.volume == name)
                        || a.volumes.iter().any(|v| v.name == name)
                };
                // Any container of the app may still mount it unless its listed row says it
                // does not: an unlisted one is being removed, and a deleted pod's row has
                // no spec left to tell.
                let in_use = observed.iter().any(|c| {
                    c.alloc().is_some_and(|i| i.app == app_name)
                        && AllocKey::of_container(c)
                            .and_then(|k| row(view, &k))
                            .is_none_or(|a| {
                                (a.pod.image.is_empty() && a.job.is_none()) || mounts(a)
                            })
                }) || view
                    .allocations
                    .iter()
                    .any(|a| a.record.instance.app == app_name && mounts(a));
                if in_use {
                    deferred.push(format!("{app_name}/{name}"));
                    continue;
                }
                match std::fs::remove_dir_all(volume.path()) {
                    Ok(()) => tracing::info!(app = %app_name, volume = %name,
                        "deleted the data of a volume that left committed state"),
                    Err(e) => {
                        tracing::warn!(path = %volume.path().display(), "collecting volume failed: {e}");
                        deferred.push(format!("{app_name}/{name}"));
                    }
                }
            }
            // The app directory goes with its last volume (fails harmlessly otherwise).
            let _ = std::fs::remove_dir(app.path());
        }
    }
    *seen = committed;
    seen.extend(deferred);
}

#[cfg(all(test, unix))]
mod tests {
    use super::*;

    #[test]
    fn hostpath_requires_an_existing_operator_directory() {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path().join("operator-volume");
        let mut volume = Volume {
            name: "fixture".into(),
            kind: VolumeType::Persistent,
            scope: VolumeScope::Pod,
            driver: StorageDriver {
                name: "hostpath".into(),
                config: [("path".into(), root.to_str().unwrap().into())].into(),
            },
            ..Volume::default()
        };
        let cfg = crate::NodeConfig::default();
        let instance = InstanceId::new("app", "pod", 0);
        assert!(
            host_path(&cfg, "app", &volume, &instance, 1, 1).is_err(),
            "missing hostpath was silently created"
        );
        assert!(!root.exists());

        std::fs::write(&root, []).unwrap();
        assert!(host_path(&cfg, "app", &volume, &instance, 1, 1).is_err());
        std::fs::remove_file(&root).unwrap();
        std::fs::create_dir(&root).unwrap();
        let child = root.join("pod").join("0");
        assert_eq!(
            host_path(&cfg, "app", &volume, &instance, 1, 1).unwrap(),
            child
        );
        assert_eq!(
            host_path(&cfg, "app", &volume, &instance, 1, 1).unwrap(),
            child
        );
        assert!(child.is_dir());
        volume.scope = VolumeScope::App;
        assert_eq!(
            host_path(&cfg, "app", &volume, &instance, 1, 1).unwrap(),
            root
        );
    }

    #[test]
    fn a_disk_is_blank_only_when_its_metadata_spots_are_zero() {
        use std::os::unix::fs::FileExt;
        let tmp = tempfile::tempdir().unwrap();
        let disk = tmp.path().join("disk");
        let f = std::fs::File::create(&disk).unwrap();
        f.set_len(256 << 20).unwrap();
        assert!(blank(&disk).unwrap());
        // An ext4 magic in the first backup superblock (4 KiB blocks), the start all zeros.
        f.write_all_at(&[0x53, 0xef], (128 << 20) + 0x38).unwrap();
        assert!(!blank(&disk).unwrap());
    }
}
