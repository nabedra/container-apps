//! Single-host sandbox runtime. Only a controller-authorized placement
//! should call start. There is deliberately no externally reachable
//! listener or guest network until the bridge policy is installed.
mod disk;
mod engine;
mod guest;
mod image;
pub use guest::Output;

use crate::{NodeConfig, types::RegistryAuth, update::sandbox::ready};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::fs;
use std::io::{self, Result};
use std::net::Ipv4Addr;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::Duration;

/// One assignment to this host. A restart is a new incarnation. Credentials
/// are passed independently and never reach persistent state or the guest.
#[derive(Clone, Debug, Serialize, Deserialize, PartialEq, Eq)]
pub struct Spec {
    pub id: String,
    pub incarnation: u64,
    pub hostname: String,
    pub cpu: u32,
    pub memory_bytes: u64,
    pub disk_bytes: u64,
    pub image: Option<String>,
}

/// Machine-only boot data, kept out of identity.json. The network planner
/// prepares tap0 and enforces bridge policy before it hands us a network.
/// With no network there is no guest NIC and no access to /dev/net/tun.
#[derive(Default)]
pub struct BootOptions {
    pub env: BTreeMap<String, String>,
    pub network: Option<Network>,
}

pub struct Network {
    pub ip: Ipv4Addr,
    pub prefix: u8,
    pub gateway: Ipv4Addr,
    pub dns: Vec<Ipv4Addr>,
    pub mtu: u16,
    pub mac: [u8; 6],
}

impl Spec {
    pub fn network_namespace(&self) -> Result<PathBuf> {
        validate(&self.id, self.incarnation)?;
        Ok(Path::new("/run/netns").join(format!("nca-{}-{}", self.id, self.incarnation)))
    }
}

#[derive(Clone, Debug)]
pub struct Vm {
    id: String,
    incarnation: u64,
    disk: PathBuf,
}

#[derive(Serialize, Deserialize, PartialEq, Eq)]
enum Phase {
    Starting,
    Running,
    Stopped,
    Removed,
}

#[derive(Serialize, Deserialize)]
struct Record {
    spec: Spec,
    phase: Phase,
}

fn invalid(message: &str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

fn property_path(path: &Path) -> Result<&str> {
    path.to_str()
        .filter(|s| {
            path.is_absolute()
                && s.bytes()
                    .all(|c| c.is_ascii_alphanumeric() || b"/_-.".contains(&c))
        })
        .ok_or_else(|| invalid("sandbox storage needs an absolute, plain systemd path"))
}

fn run(cmd: &mut Command) -> Result<()> {
    let name = cmd.get_program().to_string_lossy().into_owned();
    let status = cmd
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status()?;
    if !status.success() {
        return Err(io::Error::other(format!("{name} failed ({status})")));
    }
    Ok(())
}

pub async fn prepare(cfg: &NodeConfig, image: &str) -> std::result::Result<(), String> {
    let data = cfg.data_dir.clone();
    tokio::task::spawn_blocking(move || disk::provision(&data))
        .await
        .map_err(|e| e.to_string())?
        .map_err(|e| format!("sandbox storage: {e}"))?;
    image::cache(cfg, image, None, true)
        .await
        .map_err(|e| e.to_string())?;
    Ok(())
}

fn validate(id: &str, incarnation: u64) -> Result<()> {
    if incarnation == 0
        || id.len() != 15
        || !id.starts_with("sb_")
        || !id.as_bytes()[3..]
            .iter()
            .all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(c))
    {
        return Err(invalid("invalid sandbox identity or incarnation"));
    }
    Ok(())
}

impl Vm {
    fn new(root: &Path, id: &str, incarnation: u64) -> Self {
        Self {
            id: id.to_owned(),
            incarnation,
            disk: root.join("boxes").join(id).join("root.ext4"),
        }
    }

    fn record(&self) -> PathBuf {
        self.disk.with_file_name("identity.json")
    }

    fn read(&self) -> Result<Option<Record>> {
        match fs::read(self.record()) {
            Ok(bytes) => {
                let record: Record = serde_json::from_slice(&bytes)?;
                if record.spec.id != self.id {
                    return Err(invalid("wrong sandbox disk identity"));
                }
                Ok(Some(record))
            }
            Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(None),
            Err(e) => Err(e),
        }
    }

    async fn persist(&self, record: &Record) -> Result<()> {
        let path = self.record();
        let data = serde_json::to_vec(record)?;
        tokio::task::spawn_blocking(move || {
            let tmp = path.with_extension("tmp");
            fs::write(&tmp, data)?;
            disk::replace(&tmp, &path)
        })
        .await?
    }

    pub fn id(&self) -> &str {
        &self.id
    }
    pub fn incarnation(&self) -> u64 {
        self.incarnation
    }
    pub fn disk_path(&self) -> &Path {
        &self.disk
    }
}

/// Serialise lifecycle changes by durable id, not display name. Once
/// accepted, complete the transaction even if its requesting peer goes away.
pub async fn start(cfg: &NodeConfig, spec: Spec, auth: Option<RegistryAuth>) -> Result<Vm> {
    start_with(cfg, spec, auth, BootOptions::default()).await
}

pub async fn start_with(
    cfg: &NodeConfig,
    spec: Spec,
    auth: Option<RegistryAuth>,
    options: BootOptions,
) -> Result<Vm> {
    let cfg = cfg.clone();
    tokio::spawn(async move { start_locked(&cfg, spec, auth.as_ref(), &options).await }).await?
}

async fn start_locked(
    cfg: &NodeConfig,
    spec: Spec,
    auth: Option<&RegistryAuth>,
    options: &BootOptions,
) -> Result<Vm> {
    validate(&spec.id, spec.incarnation)?;
    let name = spec.hostname.as_bytes();
    if name.is_empty()
        || name.len() > 40
        || name.first() == Some(&b'-')
        || name.last() == Some(&b'-')
        || !name
            .iter()
            .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || *c == b'-')
    {
        return Err(invalid("invalid sandbox hostname"));
    }
    if spec.cpu == 0
        || spec.memory_bytes == 0
        || spec.disk_bytes == 0
        || !spec.memory_bytes.is_multiple_of(1 << 20)
        || !spec.disk_bytes.is_multiple_of(4096)
    {
        return Err(invalid(
            "expected a positive CPU count, whole MiB of memory and a block-aligned disk",
        ));
    }
    let root = disk::root(&cfg.data_dir);
    let _guard = disk::lock(&root, &spec.id).await?;
    let vm = Vm::new(&root, &spec.id, spec.incarnation);
    let mut resume_disk = false;
    if let Some(old) = vm.read()? {
        if old.phase == Phase::Removed
            || old.spec.incarnation > spec.incarnation
            || (old.spec.incarnation == spec.incarnation
                && (old.spec != spec || old.phase == Phase::Stopped))
        {
            return Err(invalid("sandbox assignment is fenced"));
        }
        if old.spec.incarnation == spec.incarnation && old.phase == Phase::Running {
            if vm.running().await? {
                return Ok(vm);
            }
            return Err(invalid("sandbox stopped; assign a new incarnation"));
        }
        if old.spec.image != spec.image || old.spec.disk_bytes != spec.disk_bytes {
            return Err(invalid(
                "cannot replace an existing sandbox disk during start",
            ));
        }
        resume_disk = vm.disk.try_exists()?;
        if !resume_disk && old.phase != Phase::Starting {
            return Err(invalid("sandbox disk is missing"));
        }
        vm.halt().await?;
    } else {
        disk::private(vm.disk.parent().unwrap())?;
        if vm.disk.try_exists()? {
            return Err(invalid("orphaned sandbox disk"));
        }
    }
    let runtime = ready(&cfg.data_dir).map_err(io::Error::other)?;
    let mut record = Record {
        spec,
        phase: Phase::Starting,
    };
    vm.persist(&record).await?;
    if !resume_disk {
        let image = record
            .spec
            .image
            .as_deref()
            .unwrap_or(&runtime.default_image);
        let base = image::cache(cfg, image, auth, record.spec.image.is_none()).await?;
        let path = vm.disk.clone();
        let bytes = record.spec.disk_bytes;
        tokio::task::spawn_blocking(move || disk::clone_disk(&base, &path, bytes)).await??;
    }
    let boot = tokio::time::timeout(
        Duration::from_secs(60),
        vm.boot(&record.spec, &runtime, options),
    )
    .await
    .unwrap_or_else(|_| {
        Err(io::Error::new(
            io::ErrorKind::TimedOut,
            "sandbox boot timed out",
        ))
    });
    if let Err(e) = boot {
        vm.halt().await?;
        return Err(e);
    }
    record.phase = Phase::Running;
    if let Err(e) = vm.persist(&record).await {
        vm.halt().await?;
        return Err(e);
    }
    Ok(vm)
}

/// Reconnect after a daemon restart. This read never boots or wakes a VM.
pub async fn inspect(data: &Path, id: &str, incarnation: u64) -> Result<Option<Vm>> {
    validate(id, incarnation)?;
    let root = disk::root(data);
    let _guard = disk::lock(&root, id).await?;
    let vm = Vm::new(&root, id, incarnation);
    if vm
        .read()?
        .is_some_and(|r| r.spec.incarnation == incarnation && r.phase == Phase::Running)
        && vm.running().await?
    {
        return Ok(Some(vm));
    }
    Ok(None)
}

/// Preserve the disk, or permanently retire this identity. A tombstone
/// remains after removal so a delayed start cannot recreate a deleted VM.
pub async fn stop(data: &Path, id: &str, incarnation: u64, remove: bool) -> Result<()> {
    validate(id, incarnation)?;
    let root = disk::root(data);
    let vm = Vm::new(&root, id, incarnation);
    tokio::spawn(async move {
        let _guard = disk::lock(&root, &vm.id).await?;
        let mut record = vm.read()?.ok_or_else(|| invalid("unknown sandbox"))?;
        if record.spec.incarnation != incarnation {
            return Err(invalid("sandbox assignment is fenced"));
        }
        if record.phase == Phase::Running && !remove {
            vm.sync().await?;
        }
        vm.halt().await?;
        if record.phase != Phase::Removed {
            record.phase = if remove {
                Phase::Removed
            } else {
                Phase::Stopped
            };
            vm.persist(&record).await?;
        }
        if remove {
            let snapshots = vm.snapshot_dir();
            if snapshots.try_exists()? {
                tokio::fs::remove_dir_all(snapshots).await?;
            }
            for path in [vm.disk.clone(), vm.disk.with_extension("partial")] {
                if path.try_exists()? {
                    fs::remove_file(path)?;
                }
            }
        }
        Ok(())
    })
    .await?
}
