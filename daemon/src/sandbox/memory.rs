//! A snapshot belongs to exactly one disk generation. The engine may write
//! only its scratch directory. Seal the three files through pinned descriptors
//! into host-owned storage before exposing them read-only to a new engine.
use super::{BootOptions, Phase, Record, Spec, Vm, disk, guest, invalid, validate};
use crate::update::sandbox::Runtime;
use serde_json::{Value, json};
use std::fs::{self, File, OpenOptions};
use std::io::{self, Read, Result};
use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::time::Duration;
use tokio::time::{Instant, sleep};

const PARTS: [&str; 3] = ["config.json", "state.json", "memory-ranges"];

enum Layout {
    Static,
    Growable,
    Grown,
}

fn model() -> Result<String> {
    let text = fs::read_to_string("/proc/cpuinfo")?;
    let cpu = text.split("\n\n").next().unwrap_or_default();
    let mut fields = Vec::new();
    for field in ["vendor_id", "cpu family", "model", "model name", "stepping"] {
        let value = cpu
            .lines()
            .filter_map(|line| line.split_once(':'))
            .find_map(|(k, v)| (k.trim() == field).then_some(v.trim()))
            .ok_or_else(|| invalid("missing CPU model"))?;
        fields.push(value);
    }
    Ok(fields.join("\n"))
}

fn clear(dir: &Path) -> Result<()> {
    for name in PARTS {
        match fs::remove_file(dir.join(name)) {
            Err(e) if e.kind() != io::ErrorKind::NotFound => return Err(e),
            _ => {}
        }
    }
    Ok(())
}

fn seal(scratch: &Path, checkpoint: &Path, spec: &Spec) -> Result<()> {
    disk::private(checkpoint)?;
    for (name, limit) in PARTS
        .into_iter()
        .zip([1 << 20, 128 << 20, spec.memory_bytes])
    {
        let source = OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
            .open(scratch.join(name))?;
        let meta = source.metadata()?;
        if !meta.is_file() || meta.len() == 0 || meta.len() > limit {
            return Err(invalid("invalid snapshot component"));
        }
        let target = checkpoint.join(name);
        disk::clone_from(&source, &target, meta.len())?;
        fs::set_permissions(target, fs::Permissions::from_mode(0o444))?;
    }
    let path = checkpoint.join("cpu");
    fs::write(&path, model()?)?;
    File::open(path)?.sync_all()?;
    fs::set_permissions(checkpoint, fs::Permissions::from_mode(0o555))?;
    File::open(checkpoint)?.sync_all()?;
    File::open(checkpoint.parent().unwrap())?.sync_all()
}

impl Vm {
    fn checkpoint(&self) -> PathBuf {
        self.disk.with_file_name("checkpoint")
    }

    async fn pause_and_snapshot(&self, copy: Option<(&Vm, u64)>) -> Result<()> {
        // v55 refuses snapshots until an OnDemand restore finishes. Its
        // background fetch needs the VM running between attempts. Repeat
        // only that explicit refusal, never an ambiguous snapshot failure.
        let start = Instant::now();
        loop {
            let result = self.try_snapshot(copy).await;
            if !matches!(&result, Err(e) if e.kind() == io::ErrorKind::WouldBlock)
                || start.elapsed() >= crate::api::client::REQUEST_TIMEOUT
            {
                return result;
            }
            sleep(Duration::from_millis(100)).await;
        }
    }

    async fn try_snapshot(&self, copy: Option<(&Vm, u64)>) -> Result<()> {
        clear(&self.snapshot_dir())?;
        self.sync().await?;
        // The guest stands still until save_paused resumes it. A thread and
        // runtime of its own keep that independent of the daemon's other
        // tasks, which may block a worker on the disk for seconds, and of a
        // caller that gives up.
        let vm = self.clone();
        let copy = copy.map(|(child, size)| (child.disk.clone(), size));
        tokio::task::spawn_blocking(move || {
            tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()?
                .block_on(vm.save_paused(copy))
        })
        .await?
    }

    async fn save_paused(&self, copy: Option<(PathBuf, u64)>) -> Result<()> {
        let result = async {
            self.request("PUT", "vm.pause", None).await?;
            if let Some((path, size)) = &copy {
                // The pause finished every disk request. Copy the disk before
                // the engine writes its memory: the reflink writes back what
                // is still dirty, and must not wait behind gigabytes.
                disk::reflink(&disk::open(&self.disk)?, path, *size)?;
            }
            self.request(
                "PUT",
                "vm.snapshot",
                Some(&json!({
                    "destination_url": "file:///snapshots",
                    // Only a fork's original waits to go on.
                    "direct": copy.is_some()
                })),
            )
            .await?;
            Ok(())
        }
        .await;
        // Never hold the source paused for an fsync or the child's boot.
        // On an ambiguous pause failure running() also probes and resumes.
        if (copy.is_some() || result.is_err())
            && self.request("PUT", "vm.resume", None).await.is_err()
            && !self.running().await?
        {
            return Err(invalid("could not resume source VM"));
        }
        result
    }

    /// `settle` makes the target's disk durable, a fork's under its own name.
    async fn seal_for(
        &self,
        target: &Vm,
        spec: &Spec,
        settle: fn(&Path) -> Result<()>,
    ) -> Result<()> {
        let scratch = self.snapshot_dir();
        let checkpoint = target.checkpoint();
        let disk = target.disk.clone();
        let spec = spec.clone();
        tokio::task::spawn_blocking(move || {
            let result = (|| {
                // One left by an earlier try belongs to another disk.
                if checkpoint.try_exists()? {
                    fs::remove_dir_all(&checkpoint)?;
                }
                settle(&disk)?;
                seal(&scratch, &checkpoint, &spec)
            })();
            clear(&scratch)?;
            result
        })
        .await?
    }

    pub(super) async fn fork_from(&self, root: &Path, id: &str, spec: &Spec) -> Result<()> {
        validate(id, 1)?;
        if id == self.id {
            return Err(invalid("cannot fork onto the same disk"));
        }
        let _guard = disk::lock(root, id).await?;
        let mut source = Vm::new(root, id, 1);
        let old = source
            .read()?
            .ok_or_else(|| invalid("missing fork source"))?;
        source.incarnation = old.spec.incarnation;
        if old.phase != Phase::Running
            || spec.disk_bytes != old.spec.disk_bytes
            || spec.cpu != old.spec.cpu
            || spec.memory_bytes != old.spec.memory_bytes
            || !source.running().await?
        {
            return Err(invalid("fork source changed"));
        }
        source
            .pause_and_snapshot(Some((self, spec.disk_bytes)))
            .await?;
        source.seal_for(self, spec, disk::publish).await
    }

    pub(super) async fn sleep(&self, record: &mut Record) -> Result<()> {
        if record.phase != Phase::Sleeping {
            self.pause_and_snapshot(None).await?;
            let saved = async {
                self.seal_for(self, &record.spec, |disk| File::open(disk)?.sync_all())
                    .await?;
                record.phase = Phase::Sleeping;
                self.persist(record).await
            }
            .await;
            if let Err(e) = saved {
                // The record can say Sleeping although its write failed. The
                // guest goes on only once it says Running again.
                if self.read()?.is_some_and(|r| r.phase == Phase::Sleeping) {
                    record.phase = Phase::Running;
                    if let Err(e) = self.persist(record).await {
                        record.phase = Phase::Sleeping;
                        return Err(e);
                    }
                }
                record.phase = Phase::Running;
                self.request("PUT", "vm.resume", None).await?;
                return Err(e);
            }
        }
        // Persist Sleeping before halt. If the machine agent exits here,
        // the next attempt finishes the stop without resuming the guest.
        self.halt().await
    }

    fn prepare_restore(&self, options: &BootOptions) -> Result<Option<Layout>> {
        let checkpoint = self.checkpoint();
        let restore = self.disk.with_file_name("restore");
        if restore.try_exists()? {
            fs::remove_dir_all(&restore)?;
        }
        // A wake that was cut short has used it up, or a part of it.
        if PARTS
            .iter()
            .chain(&["cpu"])
            .any(|name| !checkpoint.join(name).is_file())
        {
            return Ok(None);
        }
        if fs::read_to_string(checkpoint.join("cpu"))? != model()? {
            return Ok(None);
        }
        let mut data = Vec::new();
        File::open(checkpoint.join("config.json"))?
            .take((1 << 20) + 1)
            .read_to_end(&mut data)?;
        let mut cfg: Value = serde_json::from_slice(&data)?;
        if cfg["disks"][0]["path"] != "/root.ext4"
            || cfg["disks"][1]["path"] != "/tools.ext4"
            || cfg["vsock"]["cid"] != 3
            || !cfg["vsock"].is_object()
        {
            return Ok(None);
        }
        cfg["vsock"]["socket"] = json!(self.socket_path("guest.sock"));
        if let Some(net) = &options.network {
            if cfg["net"][0]["tap"] != "tap0" {
                return Err(invalid("missing saved network device"));
            }
            cfg["net"][0]["mac"] = json!(net.mac.map(|b| format!("{b:02x}")).join(":"));
            // The caller's TAP belongs to another namespace. Let the
            // unprivileged engine discover this host end again.
            cfg["net"][0]["host_mac"] = Value::Null;
        } else if cfg["net"].as_array().is_some_and(|n| !n.is_empty()) {
            return Err(invalid("missing network policy"));
        }
        let grown = cfg["memory"]["hotplugged_size"].as_u64().unwrap_or(0) > 0;
        if grown {
            // This memory comes back page by page. With io_uring the engine's
            // disk thread doesn't sleep on a missing page: it tries again
            // without end and takes the CPU from the thread that brings the
            // page. Linux AIO sleeps.
            for disk in cfg["disks"].as_array_mut().into_iter().flatten() {
                disk["disable_io_uring"] = json!(true);
            }
        }
        // Keep the sealed checkpoint retryable through launch and restore
        // failures. Only the config needs an incarnation-specific copy.
        disk::private(&restore)?;
        for name in ["cpu", "state.json", "memory-ranges"] {
            fs::hard_link(checkpoint.join(name), restore.join(name))?;
        }
        let path = restore.join("config.json");
        fs::write(&path, serde_json::to_vec(&cfg)?)?;
        fs::set_permissions(path, fs::Permissions::from_mode(0o444))?;
        fs::set_permissions(&restore, fs::Permissions::from_mode(0o555))?;
        let memory = &cfg["memory"];
        Ok(Some(if grown {
            Layout::Grown
        } else if memory["hotplug_size"].is_null() {
            Layout::Static
        } else {
            Layout::Growable
        }))
    }

    pub(super) async fn restore(
        &self,
        spec: &Spec,
        runtime: &Runtime,
        options: &BootOptions,
        fork: bool,
    ) -> Result<bool> {
        let restored = if let Some(layout) = self.prepare_restore(options)? {
            // Unmodified v55 silently switches CopyOnWrite to a full copy
            // for any hotplug device. Use its strict demand pager instead.
            let mut mode = if matches!(layout, Layout::Grown) {
                "OnDemand"
            } else {
                "CopyOnWrite"
            };
            self.engine(spec, runtime, options, Some(mode)).await?;
            if matches!(layout, Layout::Growable)
                && !self.request("GET", "vmm.ping", None).await?["build_version"]
                    .as_str()
                    .is_some_and(|v| v.ends_with("-nca-cow"))
            {
                self.halt().await?;
                mode = "OnDemand";
                self.engine(spec, runtime, options, Some(mode)).await?;
            }
            match self
                .request(
                    "PUT",
                    "vm.restore",
                    Some(&json!({
                        "source_url": "file:///restore",
                        "memory_restore_mode": mode,
                        "resume": false
                    })),
                )
                .await
            {
                Ok(_) => true,
                Err(e) if e.kind() == io::ErrorKind::Unsupported => {
                    self.halt().await?;
                    false
                }
                Err(e) => return Err(e),
            }
        } else {
            false
        };
        if !restored && fork {
            return Err(invalid("cannot restore programs in the fork"));
        }
        // Invalidate before any vCPU can change the matching disk.
        let checkpoint = self.checkpoint();
        if checkpoint.try_exists()? {
            fs::remove_dir_all(checkpoint)?;
        }
        File::open(self.disk.parent().unwrap())?.sync_all()?;
        if restored {
            let answered = async {
                self.request("PUT", "vm.resume", None).await?;
                guest::configure(self, &spec.hostname, options).await
            };
            match answered.await {
                Ok(()) => return Ok(false),
                Err(e) if fork => return Err(e),
                // The guest may have written to its disk, so its saved
                // programs can't be used twice. Its files can.
                Err(_) => self.halt().await?,
            }
        }
        self.boot(spec, runtime, options).await?;
        Ok(true)
    }
}
