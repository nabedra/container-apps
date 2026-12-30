//! Single-host sandbox runtime. Only a controller-authorized placement
//! should call start. There is deliberately no externally reachable
//! listener or guest network until the bridge policy is installed.
mod disk;
mod engine;
pub(crate) mod guest;
mod image;
mod lifecycle;
mod memory;
mod retire;
mod setup;
pub(crate) mod trial;
pub use guest::Output;
pub(crate) use lifecycle::{copy_source, launch, recovery_file, run_task, sweep};
pub(crate) use retire::{local_units, park, retire};
pub(crate) use trial::trial;

use crate::{
    NodeConfig,
    types::{RegistryAuth, SandboxRecord},
    update::sandbox::ready,
};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::fs;
use std::io::{self, Result};
use std::net::Ipv4Addr;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::Duration;
use tokio::task::JoinHandle;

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
    pub(crate) proxy: Option<std::sync::Arc<crate::net::egress::Proxy>>,
    pub(crate) setup_key: Option<crate::auth::DataKey>,
    pub(crate) setup_current: Option<Box<dyn Fn() -> bool + Send + Sync>>,
    pub(crate) recovered: Option<std::sync::Arc<fs::File>>,
}

impl BootOptions {
    // Setup can take longer than an ordinary guest operation. Allow arbitrary
    // runtimes without letting a hung script block removal or a machine fence.
    async fn during_setup<T>(&self, work: impl Future<Output = Result<T>>) -> Result<T> {
        let cancelled = async {
            while self.setup_current.as_ref().is_none_or(|current| current()) {
                tokio::time::sleep(Duration::from_secs(1)).await;
            }
        };
        tokio::select! {
            biased;
            _ = cancelled => Err(io::Error::other("setup assignment ended")),
            result = work => result,
        }
    }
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
    Sleeping,
    Stopped,
    Removed,
}

#[derive(Serialize, Deserialize)]
struct Record {
    spec: Spec,
    phase: Phase,
    #[serde(default)]
    restarted: bool,
}

fn invalid(message: &str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

/// Names the step that failed in front of its cause and keeps the kind. The
/// causes in this module never quote a guest, so the owner can read the result.
fn step(what: impl std::fmt::Display) -> impl FnOnce(io::Error) -> io::Error {
    move |e| io::Error::new(e.kind(), format!("{what}: {e}"))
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

    /// Writes the record that a new sandbox gets once it runs, and makes it and
    /// the disk durable. Nothing reads it until `reveal`, and any `persist`
    /// before that takes its place.
    fn settle(&self, spec: &Spec) -> Result<JoinHandle<Result<()>>> {
        let data = serde_json::to_vec(&Record {
            spec: spec.clone(),
            phase: Phase::Running,
            restarted: false,
        })?;
        let (tmp, disk) = (self.record().with_extension("tmp"), self.disk.clone());
        Ok(tokio::task::spawn_blocking(move || {
            fs::write(&tmp, data)?;
            fs::File::open(&disk)?.sync_all()?;
            fs::File::open(&tmp)?.sync_all()
        }))
    }

    /// One wait for the disk instead of two. The folder holds both names, the
    /// disk's and the record's.
    async fn reveal(&self) -> Result<()> {
        let path = self.record();
        tokio::task::spawn_blocking(move || {
            fs::rename(path.with_extension("tmp"), &path)?;
            fs::File::open(path.parent().unwrap())?.sync_all()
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
    tokio::spawn(async move {
        start_locked(&cfg, spec, auth.as_ref(), &options, None, BTreeMap::new())
            .await
            .map(|(vm, _)| vm)
    })
    .await?
}

async fn start_locked(
    cfg: &NodeConfig,
    spec: Spec,
    auth: Option<&RegistryAuth>,
    options: &BootOptions,
    assignment: Option<&SandboxRecord>,
    files: BTreeMap<String, String>,
) -> Result<(Vm, bool)> {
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
    let remote = options.recovered.is_some();
    let wake = spec.incarnation > 1;
    let mut resume_disk = false;
    if let Some(old) = vm.read()? {
        if (old.phase == Phase::Removed && !(remote && old.spec.incarnation < spec.incarnation))
            || old.spec.incarnation > spec.incarnation
            || (old.spec.incarnation == spec.incarnation
                && (old.spec != spec || matches!(old.phase, Phase::Stopped | Phase::Sleeping)))
        {
            return Err(invalid("sandbox assignment is fenced"));
        }
        if old.spec.incarnation == spec.incarnation && old.phase == Phase::Running {
            if vm.running().await? {
                return Ok((vm, old.restarted));
            }
            return Err(invalid("sandbox stopped; assign a new incarnation"));
        }
        // A resize that the engine didn't survive ends here.
        if !remote && (old.spec.image != spec.image || old.spec.disk_bytes > spec.disk_bytes) {
            return Err(invalid(
                "cannot replace an existing sandbox disk during start",
            ));
        }
        resume_disk = vm.disk.try_exists()? && (wake || assignment.is_none());
        if !remote && !resume_disk && old.phase != Phase::Starting {
            return Err(invalid("sandbox disk is missing"));
        }
        vm.halt().await?;
        if old.phase == Phase::Running {
            vm.forget().await?;
        }
    } else {
        if !remote && wake && assignment.is_some() {
            return Err(invalid("missing sandbox disk for wake"));
        }
        disk::private(vm.disk.parent().unwrap())?;
        if vm.disk.try_exists()? {
            return Err(invalid("orphaned sandbox disk"));
        }
    }
    let runtime = ready(&cfg.data_dir).map_err(io::Error::other)?;
    let mut record = Record {
        spec,
        phase: Phase::Starting,
        restarted: false,
    };
    vm.persist(&record).await?;
    let spec = &record.spec;
    let fork = assignment.and_then(|s| s.fork_of.as_deref());
    let mut script = assignment.and_then(|s| s.spec.setup.as_deref());
    let mut preparation = None;
    let mut placed = true;
    if !remote && wake && assignment.is_some() && !resume_disk {
        return Err(invalid("sandbox disk is missing"));
    }
    if let Some(source) = options.recovered.clone() {
        // The entire authenticated disk was rebuilt in an anonymous XFS
        // file. The atomic clone publishes it only under the incarnation lock.
        let target = vm.disk.clone();
        let bytes = spec.disk_bytes;
        tokio::task::spawn_blocking(move || disk::clone_from(&source, &target, bytes)).await??;
        placed = false;
    } else if let Some(id) = fork {
        vm.fork_from(&root, id, spec).await?;
        placed = false;
    } else if let Some(id) = assignment.and_then(|s| s.snapshot_id.as_deref()) {
        vm.clone_root(&lifecycle::saved(&root, id)?, spec.disk_bytes)
            .await
            .map_err(step("could not copy the snapshot"))?;
    } else if !resume_disk {
        let image = spec.image.as_deref().unwrap_or(&runtime.default_image);
        if let Some(s) = assignment.filter(|_| script.is_some()) {
            let prepared = options
                .during_setup(setup::prepare(cfg, spec, auth, options, s, &files, image))
                .await?;
            vm.clone_root(&prepared.base, spec.disk_bytes)
                .await
                .map_err(step("could not make the disk"))?;
            preparation = Some(prepared);
            script = preparation.as_ref().and_then(|p| p.script.as_deref());
        } else {
            let base = image::cache(cfg, image, auth, spec.image.is_none())
                .await
                .map_err(step(format_args!("could not prepare image {image}")))?;
            vm.clone_root(&base, spec.disk_bytes)
                .await
                .map_err(step("could not make the disk"))?;
        }
    } else {
        let disk = fs::OpenOptions::new().write(true).open(&vm.disk)?;
        if disk.metadata()?.len() < spec.disk_bytes {
            disk.set_len(spec.disk_bytes)?;
        }
        placed = false;
    }
    // A new disk becomes durable beside the boot, but before anyone hears
    // that the sandbox runs.
    let settled = placed.then(|| vm.settle(spec)).transpose()?;
    let boot = tokio::time::timeout(Duration::from_secs(60), async {
        if !remote && (fork.is_some() || (wake && assignment.is_some())) {
            return vm.restore(spec, &runtime, options, fork.is_some()).await;
        }
        vm.boot(spec, &runtime, options).await?;
        Ok(remote && wake)
    })
    .await
    .unwrap_or_else(|_| {
        Err(io::Error::new(
            io::ErrorKind::TimedOut,
            "sandbox boot timed out",
        ))
    });
    let configured = async {
        record.restarted = match boot {
            Ok(restarted) => restarted,
            Err(e) => return Err(vm.explain(e).await),
        };
        if let Some(proxy) = &options.proxy {
            proxy
                .trust(&vm)
                .await
                .map_err(|_| invalid("sandbox trust installation failed"))?;
        }
        if options.network.is_some() {
            crate::net::sandboxes::enable(&spec.id, spec.incarnation)
                .await
                .map_err(|_| invalid("sandbox network unavailable"))?;
        }
        if !wake && fork.is_none() && (preparation.is_none() || script.is_some()) {
            for (path, value) in files {
                vm.put_file(&path, value.as_bytes()).await?;
            }
            if let Some(script) = script {
                options.during_setup(vm.setup(script)).await?;
                if let Some(path) = preparation.as_ref().and_then(|p| p.publish.as_ref()) {
                    vm.freeze_copy(path, spec.disk_bytes).await?;
                }
            }
        }
        Ok(())
    }
    .await;
    // Also after a failure: the next to write the record must be the last.
    let settled = match settled {
        Some(task) => task.await.map_err(io::Error::from).and_then(|kept| kept),
        None => Ok(()),
    };
    if let Err(e) = configured.and(settled.map_err(step("could not keep the disk"))) {
        vm.halt().await?;
        return Err(e);
    }
    record.phase = Phase::Running;
    let saved = if placed && !record.restarted {
        vm.reveal().await
    } else {
        vm.persist(&record).await
    };
    if let Err(e) = saved {
        vm.halt().await?;
        return Err(e);
    }
    Ok((vm, record.restarted))
}

/// Reconnect after a daemon restart. This never boots or wakes a sleeping VM.
/// A Running identity may still be paused by an interrupted snapshot.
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
    retire::stop(data, id, incarnation, remove, false).await
}
