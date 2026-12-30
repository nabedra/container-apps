//! Retirement runs under the start lock. A lost or hostile guest cannot
//! veto a fence by ignoring sync. Ordinary stops still require guest sync.
use super::{Phase, Record, Spec, Vm, disk, invalid, validate};
use std::fs;
use std::io::{self, Result};
use std::path::Path;

pub(crate) async fn local_units(data: &Path) -> Result<Vec<(String, u64)>> {
    let root = disk::root(data);
    tokio::task::spawn_blocking(move || {
        let entries = match fs::read_dir(root.join("boxes")) {
            Ok(entries) => entries,
            Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(Vec::new()),
            Err(e) => return Err(e),
        };
        let mut units = Vec::new();
        for entry in entries {
            let name = entry?.file_name();
            let Some(id) = name.to_str().filter(|id| validate(id, 1).is_ok()) else {
                continue;
            };
            if let Some(record) = Vm::new(&root, id, 1).read()?
                && (matches!(record.phase, Phase::Starting | Phase::Running)
                    || (record.phase == Phase::Sleeping
                        && Vm::new(&root, id, record.spec.incarnation)
                            .socket_path("api.sock")
                            .try_exists()?))
            {
                units.push((id.to_owned(), record.spec.incarnation));
            }
        }
        Ok(units)
    })
    .await?
}

/// A controller-confirmed failed or removed assignment may never have
/// reached boot, or have failed before taking over a previous incarnation.
pub(crate) async fn retire(data: &Path, id: &str, incarnation: u64, remove: bool) -> Result<()> {
    stop(data, id, incarnation, remove, true).await
}

/// After an engine ended or did not start. Says whether the disk is still
/// here. Once the guest `ran`, memory saved earlier no longer fits the disk,
/// so it has to be gone before anyone hears that the sandbox can wake.
pub(crate) async fn park(data: &Path, id: &str, incarnation: u64, ran: bool) -> Result<bool> {
    retire(data, id, incarnation, false).await?;
    let root = disk::root(data);
    let _guard = disk::lock(&root, id).await?;
    let disk = Vm::new(&root, id, incarnation).disk;
    let checkpoint = disk.with_file_name("checkpoint");
    if ran && checkpoint.try_exists()? {
        tokio::fs::remove_dir_all(checkpoint).await?;
        fs::File::open(disk.parent().unwrap())?.sync_all()?;
    }
    disk.try_exists()
}

pub(super) async fn stop(
    data: &Path,
    id: &str,
    incarnation: u64,
    remove: bool,
    forced: bool,
) -> Result<()> {
    validate(id, incarnation)?;
    let root = disk::root(data);
    let vm = Vm::new(&root, id, incarnation);
    tokio::spawn(async move {
        let _guard = disk::lock(&root, &vm.id).await?;
        let mut record = match vm.read()? {
            Some(record) => record,
            None if forced => {
                // start persists its identity before starting the unit. A
                // rejected boot still needs a tombstone against late starts.
                disk::private(vm.disk.parent().unwrap())?;
                Record {
                    spec: Spec {
                        id: vm.id.clone(),
                        incarnation,
                        hostname: String::new(),
                        cpu: 0,
                        memory_bytes: 0,
                        disk_bytes: 0,
                        image: None,
                    },
                    phase: Phase::Stopped,
                    restarted: false,
                }
            }
            None => return Err(invalid("unknown sandbox")),
        };
        if record.spec.incarnation > incarnation
            || (!forced && record.spec.incarnation != incarnation)
        {
            return Err(invalid("sandbox assignment is fenced"));
        }
        if !forced && record.phase == Phase::Running && !remove {
            vm.sync().await?;
        }
        vm.halt().await?;
        if record.phase != Phase::Removed {
            record.spec.incarnation = incarnation;
            record.phase = if remove {
                Phase::Removed
            } else {
                Phase::Stopped
            };
            vm.persist(&record).await?;
        }
        if remove {
            for path in [
                vm.disk.with_file_name("snapshots"),
                vm.disk.with_file_name("restore"),
                vm.disk.with_file_name("checkpoint"),
                vm.devices(),
            ] {
                if path.try_exists()? {
                    tokio::fs::remove_dir_all(path).await?;
                }
            }
            for path in [
                vm.disk.clone(),
                vm.disk.with_extension("partial"),
                vm.disk.with_file_name("transfer"),
                vm.disk.with_file_name("transfer.partial"),
                vm.disk.with_file_name("transfer.frozen"),
            ] {
                if path.try_exists()? {
                    fs::remove_file(path)?;
                }
            }
            fs::File::open(vm.disk.parent().unwrap())?.sync_all()?;
        }
        Ok(())
    })
    .await?
}
