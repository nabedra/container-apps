//! Owner: P0 (foundation). Shared types of admin API v2 (`docs/api/v2.md`): the wire DTOs
//! ([`wire`]), units ([`units`]), the API and daemon version handshake constants. Packages
//! own the submodules named below.

pub mod decimal; // P10
pub mod normalize; // P2
pub mod units; // P0
pub mod validate; // P2, P4, P5, P10 (one file each)
pub mod wire; // P0

/// The admin API version (v2.md §2).
pub const API_VERSION: u32 = 2;
/// The same, as the `X-NCA-API-Version` header value.
pub const API_VERSION_STR: &str = "2";

/// Request and response header naming the admin API version (v2.md §2).
pub const API_VERSION_HEADER: &str = "x-nca-api-version";
/// Response header naming the cluster once initialised (v2.md §2).
pub const CLUSTER_ID_HEADER: &str = "x-nca-cluster-id";
/// Peer and Raft request header naming the caller's daemon version (v2.md §16).
pub const DAEMON_VERSION_HEADER: &str = "x-nca-daemon-version";
/// Follow-mode event stream header (v2.md §13.1).
pub const EVENT_CURSOR_HEADER: &str = "x-nca-event-cursor";

/// The `/v1` answer of a build without `legacy-v1` (v2.md §2).
pub const V1_REMOVED: &str = "admin API v1 was removed in nca 1.1.0; use a client for API v2 (nabedra-container-apps >= 1.1.0)";

/// `major.minor` of a `x.y.z[-pre]` version string.
fn major_minor(v: &str) -> Option<(u64, u64)> {
    let mut it = v.trim().split(['.', '-', '+']);
    let major = it.next()?.parse().ok()?;
    let minor = it.next()?.parse().ok()?;
    Some((major, minor))
}

/// Whether a peer's daemon version may talk to this one: same major.minor (v2.md §16;
/// mixed-version operation is deferred).
pub fn daemon_version_compatible(peer: &str) -> bool {
    match (major_minor(peer), major_minor(crate::VERSION)) {
        (Some(a), Some(b)) => a == b,
        _ => false,
    }
}

/// The `incompatible_api` error for a peer whose daemon version is absent or differs.
pub fn daemon_version_error(peer: Option<&str>) -> crate::Error {
    crate::Error::incompatible_api(format!(
        "daemon version {} cannot talk to nca {} (same major.minor required)",
        peer.unwrap_or("(none)"),
        crate::VERSION
    ))
}
