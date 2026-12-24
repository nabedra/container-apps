//! Where this machine stands between Caddy and our ingress, on its own disk: a machine that is
//! alone, or whose cluster was restored from a backup, still knows it.

use crate::types::{Millis, now_ms};
use crate::{NodeConfig, Result};
use serde::{Deserialize, Serialize};
use std::path::PathBuf;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum Phase {
    /// Caddy serves.
    Caddy,
    /// Caddy serves and the move is under way. It can stop anywhere and starts again.
    Taking,
    /// Our ingress serves, also after a restart of the machine.
    Ours,
}

/// What is left of Caddy once ours serves.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum CaddyIs {
    /// With the connections it had.
    Running,
    /// Ready to come back.
    Stopped,
    Gone,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub(super) struct Place {
    pub phase: Phase,
    pub caddy: CaddyIs,
    /// Of `phase`.
    pub since: Millis,
    /// The leave to switch that was used last.
    #[serde(default)]
    pub attempt: u64,
    /// Why this machine stays with Caddy.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub note: Option<String>,
    /// The routes and certificates Caddy has ([`super::Wanted::config`]).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub config: Option<String>,
    /// The run of the machine in which ours took over: Docker starts Caddy in the next one.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub boot: Option<String>,
}

fn path(cfg: &NodeConfig) -> PathBuf {
    cfg.data_dir.join("ingress.json")
}

pub(super) fn boot() -> Option<String> {
    let id = std::fs::read_to_string("/proc/sys/kernel/random/boot_id").ok()?;
    Some(id.trim().to_string())
}

impl Place {
    fn new(phase: Phase, caddy: CaddyIs) -> Place {
        Place {
            phase,
            caddy,
            since: now_ms(),
            attempt: 0,
            note: None,
            config: None,
            boot: None,
        }
    }

    pub(super) fn caddy() -> Place {
        Self::new(Phase::Caddy, CaddyIs::Running)
    }

    pub(super) fn ours(caddy: CaddyIs) -> Place {
        Self::new(Phase::Ours, caddy)
    }

    pub(super) fn read(cfg: &NodeConfig) -> Option<Place> {
        let path = path(cfg);
        let text = std::fs::read(&path).ok()?;
        serde_json::from_slice(&text)
            .inspect_err(|e| tracing::error!(path = %path.display(), error = %e, "cannot read which ingress this machine has"))
            .ok()
    }

    pub(super) fn write(&self, cfg: &NodeConfig) -> Result<()> {
        crate::install::write_if_changed(&path(cfg), &serde_json::to_vec(self)?, 0o600).map(drop)
    }
}

/// The machine left its cluster or gave up the role.
pub(crate) fn remove_file(cfg: &NodeConfig) -> std::io::Result<()> {
    match std::fs::remove_file(path(cfg)) {
        Err(e) if e.kind() != std::io::ErrorKind::NotFound => Err(e),
        _ => Ok(()),
    }
}
