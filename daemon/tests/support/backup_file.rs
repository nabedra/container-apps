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
//! [`content`] gives the state database a backup holds, after checking the trailer's magic.

#![allow(dead_code)]

pub const TRAILER_LEN: usize = 64;
pub const MAGIC: &[u8; 16] = b"nca-backup-file\n";

/// The state database a backup holds (the file without its trailer).
pub fn content(backup: &[u8]) -> &[u8] {
    assert!(
        backup.len() > TRAILER_LEN && &backup[backup.len() - TRAILER_LEN..][..16] == MAGIC,
        "fixture: the backup has no trailer"
    );
    &backup[..backup.len() - TRAILER_LEN]
}
