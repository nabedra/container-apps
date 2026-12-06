//! Owner: D. Plan: Scope ("local and operator-mounted shared volumes"), SDK reference
//! (`Volume`, `StorageDriver`), live check step 6.
//!
//! Host directories for volumes: `local` driver under `/var/lib/nca/volumes/<app>/<volume>
//! [/<ordinal>]` by scope, `hostpath` driver at its configured path; `memory` as tmpfs.
//! Names are validated before they reach a path (no `..`, no `/`).

use crate::types::*;
use std::path::PathBuf;

/// The host path for a volume as seen by one instance (created if missing).
pub fn host_path(
    cfg: &crate::NodeConfig,
    app: &str,
    volume: &Volume,
    instance: &InstanceId,
) -> crate::Result<PathBuf> {
    todo!("D")
}

/// Removes volume directories no allocation in the view references and that do not retain.
pub fn collect(cfg: &crate::NodeConfig, view: &View) -> crate::Result<()> {
    todo!("D")
}
