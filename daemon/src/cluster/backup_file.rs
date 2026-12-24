//! The file `nca cluster backup` writes and `nca setup --restore` reads (DECISIONS 37, rubric
//! EDGE-031).
//!
//! A backup is one file: the cluster's state database (an SQLite file as `VACUUM INTO` writes
//! it, plus the backup-only key table) followed by a 64-byte trailer:
//!
//! | trailer offset | size | field |
//! |---|---|---|
//! | 0 | 16 | magic `nca-backup-file\n` |
//! | 16 | 4 | format: the state format of the content, big-endian ([`STATE_FORMAT`]) |
//! | 20 | 4 | reserved, zero |
//! | 24 | 8 | length of the content in bytes, big-endian |
//! | 32 | 32 | SHA-256 of the content followed by trailer bytes 0 to 31 |
//!
//! The trailer is at the end so the file still opens as an SQLite database for inspection:
//! SQLite takes the page count from its own header and ignores bytes after the last page.
//!
//! A restore checks the trailer, the length and the checksum before it writes anything under
//! the data directory ([`verify`]), then copies exactly the content while hashing it again
//! ([`copy_content`]), so a file that changes between the two reads is refused too. Any
//! changed, missing or extra byte, an empty file, a file of another type, a cut-short copy and
//! a format this daemon cannot read are refused, each with a message that names the reason.
//!
//! The checksum detects damage; it is not a signature. Whoever can write the file can
//! recompute it. What ties a restore to its cluster is the restore authority, pinned by its own
//! SHA-256 on the command line (`recovery`).

use crate::state::STATE_FORMAT;
use crate::{Error, Result};
use std::io::{Read, Seek, SeekFrom, Write};
use std::path::Path;

const MAGIC: &[u8; 16] = b"nca-backup-file\n";
const TRAILER_LEN: u64 = 64;
/// The trailer bytes the checksum covers after the content (magic, format, reserved, length).
const HEAD_LEN: usize = 32;
const SQLITE_MAGIC: &[u8; 16] = b"SQLite format 3\0";
const BUF: usize = 256 * 1024;
/// How far back from the end a misplaced trailer is looked for (bytes appended to a backup).
const TAIL_SEARCH: u64 = 64 * 1024;

/// The format this build writes and reads: the state format of the content.
#[allow(clippy::cast_possible_truncation, clippy::cast_sign_loss)]
const FORMAT: u32 = STATE_FORMAT as u32;

/// What [`verify`] found: the length of the content and its checksum.
pub(super) struct Verified {
    len: u64,
    head: [u8; HEAD_LEN],
    digest: [u8; 32],
}

fn head(format: u32, len: u64) -> [u8; HEAD_LEN] {
    let mut h = [0u8; HEAD_LEN];
    h[..16].copy_from_slice(MAGIC);
    h[16..20].copy_from_slice(&format.to_be_bytes());
    h[24..32].copy_from_slice(&len.to_be_bytes());
    h
}

/// Hashes the first `len` bytes of `r` into `ctx`, writing them to `out` when given. Returns
/// how many bytes there were (fewer than `len` when `r` ends early).
fn hash_prefix(
    r: &mut impl Read,
    len: u64,
    ctx: &mut aws_lc_rs::digest::Context,
    mut out: Option<&mut dyn Write>,
) -> Result<u64> {
    let mut buf = vec![0u8; BUF];
    let mut left = len;
    while left > 0 {
        let want = usize::try_from(left.min(BUF as u64)).unwrap_or(BUF);
        let n = r.read(&mut buf[..want])?;
        if n == 0 {
            break;
        }
        ctx.update(&buf[..n]);
        if let Some(w) = out.as_mut() {
            w.write_all(&buf[..n])?;
        }
        left -= n as u64;
    }
    Ok(len - left)
}

/// Appends the trailer to the finished database at `path` and syncs it.
pub(super) fn seal(path: &Path) -> Result<()> {
    let mut f = std::fs::OpenOptions::new()
        .read(true)
        .write(true)
        .open(path)?;
    let len = f.metadata()?.len();
    let mut ctx = aws_lc_rs::digest::Context::new(&aws_lc_rs::digest::SHA256);
    if hash_prefix(&mut f, len, &mut ctx, None)? != len {
        return Err(Error::internal(
            "the backup database changed while it was sealed",
        ));
    }
    let head = head(FORMAT, len);
    ctx.update(&head);
    f.seek(SeekFrom::Start(len))?;
    f.write_all(&head)?;
    f.write_all(ctx.finish().as_ref())?;
    f.sync_all()?;
    Ok(())
}

fn refused(reason: impl std::fmt::Display) -> Error {
    Error::invalid(format!(
        "the backup is refused and nothing was restored: {reason}"
    ))
}

/// The remedy of a backup this version cannot read.
const OTHER_VERSION: &str = "restore it with the nca version that wrote it, or create a new \
     cluster with this version and deploy your apps again";

/// Checks the backup in `file` (at its start or not): its trailer, its length and the SHA-256
/// of its content. Nothing is written. The error names what is wrong with the file.
pub(super) fn verify(file: &mut std::fs::File) -> Result<Verified> {
    let total = file.metadata()?.len();
    if total == 0 {
        return Err(refused("the file is empty"));
    }
    let mut start = [0u8; 100];
    file.seek(SeekFrom::Start(0))?;
    let got = read_up_to(file, &mut start)?;
    let start = &start[..got];
    if total < TRAILER_LEN {
        return Err(no_trailer(file, start, total));
    }
    let mut trailer = [0u8; TRAILER_LEN as usize];
    file.seek(SeekFrom::Start(total - TRAILER_LEN))?;
    file.read_exact(&mut trailer)?;
    if &trailer[..16] != MAGIC {
        return Err(no_trailer(file, start, total));
    }
    let mut h = [0u8; HEAD_LEN];
    h.copy_from_slice(&trailer[..HEAD_LEN]);
    let format = u32::from_be_bytes(h[16..20].try_into().unwrap_or_default());
    let len = u64::from_be_bytes(h[24..32].try_into().unwrap_or_default());
    let content = total - TRAILER_LEN;
    let mut want = [0u8; 32];
    want.copy_from_slice(&trailer[HEAD_LEN..]);
    // The checksum is computed before the format is judged: a format this build cannot read
    // is reported as such only when the trailer is intact.
    let intact = len == content && {
        let mut ctx = aws_lc_rs::digest::Context::new(&aws_lc_rs::digest::SHA256);
        file.seek(SeekFrom::Start(0))?;
        let n = hash_prefix(file, len, &mut ctx, None)?;
        ctx.update(&h);
        n == len && ctx.finish().as_ref() == want
    };
    if format != FORMAT {
        let found = i64::from(format);
        let msg = crate::state::state_format_refusal("this backup", found, OTHER_VERSION);
        return Err(if intact {
            refused(msg)
        } else {
            refused(format!(
                "{msg}. Its checksum does not match its content either, so the file may also be \
                 damaged"
            ))
        });
    }
    if h[20..24] != [0; 4] {
        return Err(refused(
            "its trailer is damaged (a reserved field is not zero); restore from an intact copy",
        ));
    }
    if len != content {
        let (more, diff) = if content > len {
            ("added", content - len)
        } else {
            ("lost", len - content)
        };
        let were = if diff == 1 { "was" } else { "were" };
        return Err(refused(format!(
            "it is damaged: its trailer records {} of content but the file holds {content}, so \
             {} {were} {more}; restore from an intact copy",
            bytes(len),
            bytes(diff)
        )));
    }
    if !intact {
        return Err(refused(
            "it is damaged: the SHA-256 checksum in its trailer does not match its content (a \
             byte was changed); restore from an intact copy",
        ));
    }
    if !start.starts_with(SQLITE_MAGIC) {
        return Err(refused(
            "its content is not a state database, although its checksum matches; it was not \
             written by `nca cluster backup`",
        ));
    }
    Ok(Verified {
        len,
        head: h,
        digest: want,
    })
}

/// Copies the content of the backup verified as `v` from `file` into `out`, hashing it again:
/// a file that changed since [`verify`] is refused.
pub(super) fn copy_content(
    file: &mut std::fs::File,
    v: &Verified,
    out: &mut std::fs::File,
) -> Result<()> {
    file.seek(SeekFrom::Start(0))?;
    let mut ctx = aws_lc_rs::digest::Context::new(&aws_lc_rs::digest::SHA256);
    let n = hash_prefix(file, v.len, &mut ctx, Some(out))?;
    ctx.update(&v.head);
    if n != v.len || ctx.finish().as_ref() != v.digest {
        return Err(refused(
            "the file changed while it was read; restore again from a copy that nothing is \
             writing to",
        ));
    }
    out.sync_all()?;
    Ok(())
}

fn read_up_to(r: &mut impl Read, buf: &mut [u8]) -> Result<usize> {
    let mut got = 0;
    while got < buf.len() {
        let n = r.read(&mut buf[got..])?;
        if n == 0 {
            break;
        }
        got += n;
    }
    Ok(got)
}

/// The size an SQLite file's header declares (page size times page count), when its header
/// carries a valid page count.
fn sqlite_size(start: &[u8]) -> Option<u64> {
    if start.len() < 100 || !start.starts_with(SQLITE_MAGIC) {
        return None;
    }
    let page = match u16::from_be_bytes([start[16], start[17]]) {
        1 => 65_536u64,
        p if p >= 512 && p.is_power_of_two() => u64::from(p),
        _ => return None,
    };
    let count = u32::from_be_bytes(start[28..32].try_into().ok()?);
    // The page count is valid when "version-valid-for" equals the change counter.
    (count > 0 && start[92..96] == start[24..28]).then(|| page * u64::from(count))
}

/// `1 byte`, `2 bytes`.
fn bytes(n: u64) -> String {
    if n == 1 {
        "1 byte".into()
    } else {
        format!("{n} bytes")
    }
}

/// Why a file that does not end with a trailer is refused.
fn no_trailer(file: &mut std::fs::File, start: &[u8], total: u64) -> Error {
    // A trailer earlier in the file: bytes were appended, or the trailer is cut short.
    let from = total.saturating_sub(TAIL_SEARCH + TRAILER_LEN);
    let mut tail = Vec::new();
    let found = file
        .seek(SeekFrom::Start(from))
        .and_then(|_| {
            (&mut *file)
                .take(TAIL_SEARCH + TRAILER_LEN)
                .read_to_end(&mut tail)
        })
        .ok()
        .and_then(|_| tail.windows(MAGIC.len()).rposition(|w| w == MAGIC));
    if let Some(at) = found {
        let end = from + at as u64 + TRAILER_LEN;
        return refused(if end < total {
            format!(
                "it is damaged: it holds {} after the end of the backup; restore from an intact \
                 copy",
                bytes(total - end)
            )
        } else {
            format!(
                "it is cut short: its trailer is missing its last {} (an interrupted copy or \
                 download); restore from a complete copy",
                bytes(end - total)
            )
        });
    }
    if !start.starts_with(SQLITE_MAGIC) {
        return refused(
            "this file is not an nca backup (it is neither a backup written by `nca cluster \
             backup` nor a database)",
        );
    }
    match sqlite_size(start) {
        Some(size) if size > total => refused(format!(
            "it is cut short: it holds {total} of the at least {size} bytes of its database and \
             no trailer (an interrupted copy or download); restore from a complete copy"
        )),
        Some(size) if size == total => refused(format!(
            "this file is a database without the trailer of an nca {} backup: a backup of nca \
             1.0.0 (state format 1) or a copied state database. nca {} restores only backups \
             written by `nca cluster backup` of state format {STATE_FORMAT} and does not migrate \
             1.0.0 state: {OTHER_VERSION}",
            crate::VERSION,
            crate::VERSION,
        )),
        _ => refused(
            "it is damaged: the file does not end with the backup trailer (a cut-short or \
             altered copy); restore from an intact copy",
        ),
    }
}
