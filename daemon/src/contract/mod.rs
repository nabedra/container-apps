//! Admin API declarations, validation, wire types and handshake constants (`docs/api/v3.md`).

#[cfg(feature = "daemon")]
pub mod declarations;
#[cfg(feature = "daemon")]
pub mod normalize; // P2
#[cfg(feature = "daemon")]
pub mod units; // P0
#[cfg(feature = "daemon")]
pub mod validate; // P2, P4, P5, P10 (one file each)
#[cfg(feature = "daemon")]
pub mod wire; // P0

/// The admin API version.
pub const API_VERSION: u32 = 3;
/// The same, as the `X-NCA-API-Version` header value.
pub const API_VERSION_STR: &str = "3";

/// Request and response header naming the admin API version.
pub const API_VERSION_HEADER: &str = "x-nca-api-version";
/// Response header naming the cluster once initialised.
pub const CLUSTER_ID_HEADER: &str = "x-nca-cluster-id";
/// Peer and Raft request header naming the caller's daemon version.
pub const DAEMON_VERSION_HEADER: &str = "x-nca-daemon-version";
/// Follow-mode event stream header.
pub const EVENT_CURSOR_HEADER: &str = "x-nca-event-cursor";

/// Whether a peer's daemon version may talk to this one: the identical version string, and
/// while the cluster updates itself also the versions it moves between (v3.md "Daemon
/// versions").
pub fn daemon_version_compatible(peer: &str) -> bool {
    let peer = peer.trim();
    peer == crate::VERSION
        || UPDATING
            .read()
            .is_ok_and(|versions| versions.iter().any(|v| v == peer))
}

/// The versions of the running update; empty without one.
static UPDATING: std::sync::RwLock<Vec<String>> = std::sync::RwLock::new(Vec::new());

/// Sets the versions accepted beside this daemon's own: `versions` of the update target the
/// cluster's state names, none without a target. Only `update::accept` calls this.
#[cfg(feature = "daemon")]
pub(crate) fn accept_versions(versions: Vec<String>) {
    if let Ok(mut accepted) = UPDATING.write()
        && *accepted != versions
    {
        tracing::info!(?versions, "accepting peers of the versions of the update");
        *accepted = versions;
    }
}

/// The `incompatible_api` error for a peer whose daemon version is absent or differs.
pub fn daemon_version_error(peer: Option<&str>) -> crate::Error {
    crate::Error::incompatible_api(format!(
        "daemon version {} cannot talk to nca {} (same version required, except between the \
         versions of a running update)",
        peer.unwrap_or("(none)"),
        crate::VERSION
    ))
}
