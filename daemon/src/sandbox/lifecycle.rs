//! The worker calls these only with a fresh controller permit. The local
//! identity lock also serializes them with peer calls, copies and fencing.
use super::{
    BootOptions, Phase, Record, Spec, Vm, disk, guest, invalid, run, start_locked, validate,
};
use crate::NodeConfig;
use crate::types::{RegistryAuth, SandboxRecord, SandboxReport, SandboxTask};
use serde::Deserialize;
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::io::{self, Result};
use std::path::{Path, PathBuf};
use std::process::Command;
use std::time::Duration;
use tokio::time::timeout;

pub(crate) fn recovery_file(data: &Path) -> Result<fs::File> {
    use std::os::unix::fs::OpenOptionsExt;
    fs::OpenOptions::new()
        .read(true)
        .write(true)
        .custom_flags(libc::O_TMPFILE)
        .mode(0o600)
        .open(disk::root(data))
}

/// Hold the identity lock only through freeze/reflink/thaw. From here on
/// the transfer reads an open immutable file, even if a wake replaces it.
pub(crate) async fn copy_source(
    data: &Path,
    id: &str,
    incarnation: u64,
    asleep: bool,
    snapshot: Option<&str>,
) -> Result<fs::File> {
    validate(id, incarnation)?;
    let root = disk::root(data);
    let _guard = disk::lock(&root, id).await?;
    let vm = Vm::new(&root, id, incarnation);
    let record = vm
        .read()?
        .filter(|r| r.spec.incarnation == incarnation)
        .ok_or_else(|| invalid("stale sandbox disk"))?;
    if let Some(snapshot) = snapshot {
        return fs::File::open(saved(&root, snapshot)?);
    }
    let path = vm.disk.with_file_name("transfer");
    if asleep && matches!(record.phase, Phase::Sleeping | Phase::Stopped) {
        let disk = vm.disk.clone();
        let copy = path.clone();
        // An engine that ended during a resize may have left a larger disk.
        tokio::task::spawn_blocking(move || {
            let size = fs::metadata(&disk)?.len();
            disk::clone_disk(&disk, &copy, size)
        })
        .await??;
    } else if !asleep && record.phase == Phase::Running {
        vm.freeze_copy(&path, record.spec.disk_bytes).await?;
    } else {
        return Err(invalid("sandbox disk changed state"));
    }
    let file = fs::File::open(&path)?;
    fs::remove_file(path)?;
    Ok(file)
}

pub(crate) async fn launch(
    cfg: &NodeConfig,
    spec: Spec,
    auth: Option<RegistryAuth>,
    options: BootOptions,
    record: SandboxRecord,
    files: BTreeMap<String, String>,
) -> Result<bool> {
    let (_, restarted) =
        start_locked(cfg, spec, auth.as_ref(), &options, Some(&record), files).await?;
    Ok(restarted)
}

fn sequence(id: &str) -> Option<u64> {
    let hex = id.strip_prefix("ss_")?;
    if hex.len() != 12 || !hex.bytes().all(|c| c.is_ascii_hexdigit()) {
        return None;
    }
    u64::from_str_radix(hex, 16).ok()
}

pub(super) fn saved(root: &Path, id: &str) -> Result<PathBuf> {
    sequence(id).ok_or_else(|| invalid("invalid snapshot identity"))?;
    Ok(root.join("saved").join(id))
}

pub(crate) async fn sweep(data: &Path, pins: &Value) -> Result<()> {
    let dir = disk::root(data).join("saved");
    let (through, keep): (u64, BTreeSet<String>) = serde_json::from_value(pins.clone())?;
    tokio::task::spawn_blocking(move || {
        if !dir.try_exists()? {
            return Ok(());
        }
        for item in fs::read_dir(dir)? {
            let item = item?;
            let file = item.file_name();
            if let Some(name) = file.to_str() {
                let id = name
                    .strip_suffix(".partial")
                    .or_else(|| name.strip_suffix(".frozen"))
                    .unwrap_or(name);
                if sequence(id).is_some_and(|seq| seq <= through) && !keep.contains(id) {
                    fs::remove_file(item.path())?;
                }
            }
        }
        Ok(())
    })
    .await?
}

pub(crate) async fn run_task(data: &Path, s: &SandboxRecord) -> Result<Option<SandboxReport>> {
    validate(&s.id, s.incarnation)?;
    let root = disk::root(data);
    let _guard = disk::lock(&root, &s.id).await?;
    let vm = Vm::new(&root, &s.id, s.incarnation);
    let Some(mut record) = vm.read()?.filter(|r| r.spec.incarnation == s.incarnation) else {
        return Ok(None);
    };
    if record.phase == Phase::Sleeping && s.task == Some(SandboxTask::Sleep) {
        vm.halt().await?;
        return Ok(Some(SandboxReport::Asleep));
    }
    if record.phase != Phase::Running || !vm.running().await? {
        return Ok(None);
    }
    let failure = |why: &str| SandboxReport::TaskFailed { reason: why.into() };
    let report = match &s.task {
        Some(SandboxTask::Sleep) => match vm.sleep(&mut record).await {
            Ok(()) => SandboxReport::Asleep,
            Err(e) if record.phase == Phase::Sleeping => return Err(e),
            Err(_) if vm.running().await? => {
                failure("could not save programs, check available storage")
            }
            Err(_) => return Ok(None),
        },
        Some(SandboxTask::Save { id, .. }) => {
            let size = record.spec.disk_bytes;
            let path = saved(&root, id)?;
            if !path.try_exists()? && vm.freeze_copy(&path, size).await.is_err() {
                failure("could not freeze and save the disk, check available storage")
            } else {
                SandboxReport::Saved {
                    size,
                    stored: false,
                    generation: None,
                    bucket: None,
                }
            }
        }
        Some(SandboxTask::Resize { cpu, memory, disk }) => {
            if !vm.can_resize(*cpu, *memory).await? {
                failure("the engine cannot grow this far, check available CPU and memory")
            } else {
                // A failed reply can follow an irreversible hotplug. Retain
                // the larger reservation until all devices acknowledge it.
                vm.grow(&mut record, *cpu, *memory, *disk).await?;
                SandboxReport::Resized
            }
        }
        None => return Err(invalid("missing sandbox task")),
    };
    Ok(Some(report))
}

#[derive(Deserialize)]
#[serde(tag = "op", rename_all = "lowercase", deny_unknown_fields)]
enum Reply {
    Ready { v: u8 },
    Done { v: u8 },
    Resized { v: u8 },
    Exit { v: u8, code: i32 },
}

impl Vm {
    pub(super) async fn clone_root(&self, source: &Path, size: u64) -> Result<()> {
        let path = self.disk.clone();
        let base = source.to_owned();
        tokio::task::spawn_blocking(move || disk::place(&base, &path, size)).await?
    }

    pub(super) async fn setup(&self, script: &str) -> Result<()> {
        let mut channel = guest::connect(self).await?;
        guest::send(&mut channel, json!({"op":"setup","v":1})).await?;
        guest::data(&mut channel, script.as_bytes()).await?;
        guest::send(&mut channel, json!({"op":"done","v":1})).await?;
        match guest::frame(&mut channel).await? {
            Reply::Exit { v: 1, code: 0 } => Ok(()),
            _ => Err(io::Error::new(io::ErrorKind::InvalidInput, "setup failed")),
        }
    }

    pub(super) async fn freeze_copy(&self, path: &Path, size: u64) -> Result<()> {
        let mut channel = timeout(Duration::from_secs(30), async {
            let mut channel = guest::connect(self).await?;
            guest::send(&mut channel, json!({"op":"freeze","v":1})).await?;
            match guest::frame(&mut channel).await? {
                Reply::Ready { v: 1 } => Ok(channel),
                _ => Err(invalid("disk did not freeze")),
            }
        })
        .await??;
        // Publication requires the thaw acknowledgement. An expired
        // freeze lease cannot publish a potentially inconsistent clone.
        let root = self.disk.clone();
        let temp = path.with_extension("frozen");
        let target = temp.clone();
        let result =
            tokio::task::spawn_blocking(move || disk::clone_disk(&root, &target, size)).await?;
        let thaw = timeout(Duration::from_secs(30), async {
            guest::send(&mut channel, json!({"op":"done","v":1})).await?;
            match guest::frame(&mut channel).await? {
                Reply::Done { v: 1 } => Ok(()),
                _ => Err(invalid("disk did not thaw")),
            }
        })
        .await?;
        if let Err(e) = result.and(thaw) {
            let _ = fs::remove_file(temp);
            return Err(e);
        }
        let output = path.to_owned();
        tokio::task::spawn_blocking(move || disk::replace(&temp, &output)).await?
    }

    async fn can_resize(&self, cpu: u32, memory: u64) -> Result<bool> {
        let info = self.request("GET", "vm.info", None).await?;
        let cfg = &info["config"];
        let max = cfg["cpus"]["max_vcpus"].as_u64().unwrap_or_default();
        let base = cfg["memory"]["size"].as_u64().unwrap_or_default();
        let extra = cfg["memory"]["hotplug_size"].as_u64().unwrap_or_default();
        Ok(u64::from(cpu) <= max
            && memory <= base.saturating_add(extra)
            && memory.saturating_sub(base).is_multiple_of(2 << 20))
    }

    async fn grow(&self, record: &mut Record, cpu: u32, memory: u64, disk: u64) -> Result<()> {
        let spec = &mut record.spec;
        if (cpu, memory, disk) == (spec.cpu, spec.memory_bytes, spec.disk_bytes) {
            return Ok(());
        }
        let unit = self.unit();
        let [high, max] = super::engine::memory_limits(memory, cpu)?;
        tokio::task::spawn_blocking(move || {
            run(Command::new("systemctl").args([
                "set-property",
                "--runtime",
                &unit,
                &format!("CPUQuota={}%", u64::from(cpu) * 100),
                &high,
                &max,
            ]))
        })
        .await??;
        let mut changes = json!({});
        if cpu > spec.cpu {
            changes["desired_vcpus"] = json!(cpu);
        }
        if memory > spec.memory_bytes {
            changes["desired_ram"] = json!(memory);
        }
        if changes != json!({}) {
            self.request("PUT", "vm.resize", Some(&changes)).await?;
        }
        if disk > spec.disk_bytes {
            self.request(
                "PUT",
                "vm.resize-disk",
                Some(&json!({
                    "id":"root", "desired_size":disk
                })),
            )
            .await?;
        }
        timeout(Duration::from_secs(30), async {
            let mut channel = guest::connect(self).await?;
            guest::send(
                &mut channel,
                json!({
                    "op":"resize","v":1,"cpu":cpu,"memory":memory,"disk":disk
                }),
            )
            .await?;
            match guest::frame(&mut channel).await? {
                Reply::Resized { v: 1 } => Ok(()),
                _ => Err(invalid("guest has not onlined new resources")),
            }
        })
        .await??;
        spec.cpu = cpu;
        spec.memory_bytes = memory;
        spec.disk_bytes = disk;
        self.persist(record).await
    }
}
