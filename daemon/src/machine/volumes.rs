//! Owner: D. Plan: Scope ("local and operator-mounted shared volumes"), SDK reference
//! (`Volume`, `StorageDriver`), live check step 6.
//!
//! Host directories for volumes: `local` driver under `/var/lib/nca/volumes/<app>/<volume>
//! [/<ordinal>]` by scope, `hostpath` driver at its configured path; `memory` as tmpfs.
//! Names are validated before they reach a path (no `..`, no `/`).
//!
//! A persistent volume survives instance replacement on its driver's terms: the path
//! depends only on the app, the volume and (pod scope) the ordinal, never on the generation
//! or the container, and [`collect`] never deletes one. Ephemeral volumes live under
//! `volumes/_ephemeral/<app>/<pod>-<ordinal>/` and are collected once their instance is no
//! longer in the view.

use crate::types::*;
use crate::{Error, Result};
use std::path::{Path, PathBuf};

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

/// The host path for a volume as seen by one instance (created if missing).
pub fn host_path(
    cfg: &crate::NodeConfig,
    app: &str,
    volume: &Volume,
    instance: &InstanceId,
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
            .join(format!("{pod}-{ordinal}"))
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

/// Removes volume directories no allocation in the view references and that do not retain.
/// Only ephemeral volumes are collected; persistent data is removed by an operator.
pub fn collect(cfg: &crate::NodeConfig, view: &View) -> crate::Result<()> {
    let root = ephemeral_root(cfg);
    let Ok(apps) = std::fs::read_dir(&root) else {
        return Ok(());
    };
    for app in apps.flatten() {
        let app_name = app.file_name().to_string_lossy().into_owned();
        let Ok(instances) = std::fs::read_dir(app.path()) else {
            continue;
        };
        for inst in instances.flatten() {
            let dir = inst.file_name().to_string_lossy().into_owned();
            let listed = view.allocations.iter().any(|a| {
                a.record.instance.app == app_name
                    && format!("{}-{}", a.record.instance.pod, a.record.instance.ordinal) == dir
            });
            if !listed {
                if let Err(e) = std::fs::remove_dir_all(inst.path()) {
                    tracing::warn!(path = %inst.path().display(), "collecting volume failed: {e}");
                }
            }
        }
    }
    Ok(())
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
            host_path(&cfg, "app", &volume, &instance).is_err(),
            "missing hostpath was silently created"
        );
        assert!(!root.exists());

        std::fs::write(&root, []).unwrap();
        assert!(host_path(&cfg, "app", &volume, &instance).is_err());
        std::fs::remove_file(&root).unwrap();
        std::fs::create_dir(&root).unwrap();
        let child = root.join("pod").join("0");
        assert_eq!(host_path(&cfg, "app", &volume, &instance).unwrap(), child);
        assert_eq!(host_path(&cfg, "app", &volume, &instance).unwrap(), child);
        assert!(child.is_dir());
        volume.scope = VolumeScope::App;
        assert_eq!(host_path(&cfg, "app", &volume, &instance).unwrap(), root);
    }
}
