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
use std::collections::BTreeSet;
use std::path::{Path, PathBuf};

/// `View::extra` key: every committed volume as `app/name` (`/name` for a top-level one).
/// Its presence makes the list authoritative for collecting persistent data; a view from a
/// voter that does not send it deletes nothing.
pub const VOLUME_NAMES_KEY: &str = "volume_names_v1";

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
                    VolumeScope::Pod => base.join(pod).join(&ordinal),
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

/// Create only the daemon-managed child. If an operator removes or unmounts the configured
/// base between validation and creation, this call cannot recreate the base itself.
fn ensure_child_directory(path: &Path) -> Result<()> {
    match std::fs::create_dir(path) {
        Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists && path.is_dir() => Ok(()),
        result => Ok(result?),
    }
}

/// Removes the volume directories that outlived what owns them: an ephemeral directory once
/// its allocation is no longer in the view, and a `local` persistent volume's data once the
/// volume left committed state (see [`collect_persistent`]).
pub fn collect(
    cfg: &crate::NodeConfig,
    view: &View,
    observed: &[ContainerStatus],
    seen: &mut BTreeSet<String>,
) -> crate::Result<()> {
    collect_ephemeral(cfg, view);
    collect_persistent(cfg, view, observed, seen);
    Ok(())
}

fn collect_ephemeral(cfg: &crate::NodeConfig, view: &View) {
    let root = ephemeral_root(cfg);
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
            if matches!(app_name.as_str(), "_ephemeral" | "_cluster") || !app.path().is_dir() {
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
}
