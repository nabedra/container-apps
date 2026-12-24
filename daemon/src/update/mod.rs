//! (1.2.4) `nca` updates itself (v3.md "Updates").
//!
//! - `release`: what a release is, its signature and the version rules.
//! - `source`: reading a release source over HTTPS, bounded in size and time.
//! - `machine`: how one machine moves to a release and how it goes back.
//! - `cluster`: the daily check and the order of the machines (leader only).
//! - `state/update.rs`: the target and each machine's progress in the replicated state.

pub mod cluster;
pub mod machine;
pub mod release;
pub mod source;

use crate::types::View;
use serde::{Deserialize, Serialize};

/// Where a cluster looks for releases when its `updates` declaration names no source.
pub const DEFAULT_SOURCE: &str =
    "https://github.com/nabedra/container-apps/releases/latest/download";
/// Largest binary a release may name (1 GiB): bounds what a download writes to disk.
pub const MAX_BINARY: u64 = 1 << 30;
/// Where a machine reports its version or a failed attempt.
pub const REPORT_PATH: &str = "/peer/v1/update";
/// The view's `extra` key of [`ViewUpdate`].
pub const VIEW_KEY: &str = "update";

/// A release as it was read from a source: every machine verifies it again before it installs
/// it, so the exact text of `release.json` travels with its signature.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct SignedRelease {
    pub source: String,
    pub manifest: String,
    pub signature: String,
}

/// What a machine's view says while the cluster has an update target.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct ViewUpdate {
    /// The target.
    pub version: String,
    /// Every version that takes part in the cluster now, the target included.
    pub versions: Vec<String>,
    /// It is this machine's turn.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub go: Option<Go>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Go {
    /// Names this try: a machine never makes the same one twice.
    pub attempt: u64,
    pub release: SignedRelease,
}

/// Accepts peers of the versions the running update moves between, as this machine's view and,
/// on a member of the Raft group, the applied state name them; only this daemon's own version
/// without an update (v3.md "Daemon versions"). (1.2.6) Once the cluster has a secret for the keys
/// between its machines, it also refuses a machine without the key exchange of 1.2.6.
pub fn accept(view: &crate::machine::view::ViewCache, state: Option<&crate::state::StateReader>) {
    let mut versions = view
        .current()
        .and_then(|v| ViewUpdate::of(&v))
        .map(|u| u.versions)
        .unwrap_or_default();
    for v in state
        .and_then(|s| s.update_versions().ok())
        .unwrap_or_default()
    {
        if !versions.contains(&v) {
            versions.push(v);
        }
    }
    crate::v2::accept_versions(versions);
    let secret = view
        .current()
        .is_some_and(|v| crate::state::pairs::PairView::of(&v).is_some())
        || state.is_some_and(|s| s.has_pair_secret().unwrap_or(false));
    if secret {
        crate::auth::require_quantum_safe();
    }
}

impl ViewUpdate {
    pub fn of(view: &View) -> Option<ViewUpdate> {
        serde_json::from_value(view.extra.get(VIEW_KEY)?.clone()).ok()
    }
}
