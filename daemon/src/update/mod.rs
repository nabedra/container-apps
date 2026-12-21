//! (1.2.4) `nca` updates itself (v3.md "Updates").
//!
//! - `release`: what a release is, its signature and the version rules.
//! - `source`: reading a release source over HTTPS, bounded in size and time.

pub mod release;
pub mod source;

/// Where a cluster looks for releases when its `updates` declaration names no source.
pub const DEFAULT_SOURCE: &str =
    "https://github.com/nabedra/container-apps/releases/latest/download";
/// Largest binary a release may name (1 GiB): bounds what a download writes to disk.
pub const MAX_BINARY: u64 = 1 << 30;
