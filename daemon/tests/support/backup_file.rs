//! The backup file as a test sees it (docs/api/v2.md §11.14, rubric EDGE-031): the cluster's
//! state database followed by a 64-byte trailer.
//!
//! | trailer offset | size | field |
//! |---|---|---|
//! | 0 | 16 | magic `nca-backup-file\n` |
//! | 16 | 4 | state format of the content, big-endian |
//! | 20 | 4 | reserved, zero |
//! | 24 | 8 | length of the content in bytes, big-endian |
//! | 32 | 32 | SHA-256 of the content followed by trailer bytes 0 to 31 |
//!
//! Tests that need a backup of another kind build it from this layout, never by editing a
//! backup with SQLite in place (the checksum refuses that as damage):
//!
//! - an older format (1.0.0): [`strip`] the trailer;
//! - a later format: [`with_format`] keeps the checksum of the old trailer (a damaged file that
//!   names a later format); [`sealed_as`] recomputes it (an intact file of a later format);
//! - changed content that must get past the checksum because what the test means to try lies
//!   behind it: [`reseal`] writes the new content with a freshly computed trailer. This is a
//!   test-side stand-in for "whoever can write the file can recompute the checksum".

#![allow(dead_code)]

pub const TRAILER_LEN: usize = 64;
pub const MAGIC: &[u8; 16] = b"nca-backup-file\n";
/// The state format 1.1.0 writes and reads.
pub const FORMAT: u32 = 2;

fn sha256(parts: &[&[u8]]) -> [u8; 32] {
    let all: Vec<u8> = parts.concat();
    let hex = nabedra_container_apps::auth::fingerprint_der(&all);
    let mut out = [0u8; 32];
    out.copy_from_slice(&hex::decode(hex).expect("a SHA-256 in hex"));
    out
}

/// The first 32 bytes of a trailer: magic, format, reserved, content length.
fn head(format: u32, len: u64) -> [u8; 32] {
    let mut h = [0u8; 32];
    h[..16].copy_from_slice(MAGIC);
    h[16..20].copy_from_slice(&format.to_be_bytes());
    h[24..32].copy_from_slice(&len.to_be_bytes());
    h
}

/// The state database a backup holds (the file without its trailer).
pub fn content(backup: &[u8]) -> &[u8] {
    assert!(
        backup.len() > TRAILER_LEN && &backup[backup.len() - TRAILER_LEN..][..16] == MAGIC,
        "fixture: the backup has no trailer"
    );
    &backup[..backup.len() - TRAILER_LEN]
}

/// The trailer of a backup.
pub fn trailer(backup: &[u8]) -> &[u8] {
    content(backup);
    &backup[backup.len() - TRAILER_LEN..]
}

/// A backup of an older format: the database alone, as `nca` 1.0.0 wrote it.
pub fn strip(backup: &[u8]) -> Vec<u8> {
    content(backup).to_vec()
}

/// `content` with a trailer of `format` and a correct checksum.
pub fn sealed_as(content: &[u8], format: u32) -> Vec<u8> {
    let h = head(format, content.len() as u64);
    let digest = sha256(&[content, &h]);
    let mut out = content.to_vec();
    out.extend_from_slice(&h);
    out.extend_from_slice(&digest);
    out
}

/// `content` sealed as an intact backup of this version's format.
pub fn reseal(content: &[u8]) -> Vec<u8> {
    sealed_as(content, FORMAT)
}

/// The backup with the format field of its trailer set to `format` and nothing else changed:
/// the checksum no longer matches.
pub fn with_format(backup: &[u8], format: u32) -> Vec<u8> {
    content(backup);
    let mut out = backup.to_vec();
    let at = out.len() - TRAILER_LEN + 16;
    out[at..at + 4].copy_from_slice(&format.to_be_bytes());
    out
}

/// The backup recomputed as an intact backup of `format`: the same content, a trailer that
/// names `format` and matches.
pub fn as_format(backup: &[u8], format: u32) -> Vec<u8> {
    sealed_as(content(backup), format)
}
