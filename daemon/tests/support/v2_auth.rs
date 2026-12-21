//! Helpers kept from the `v2_auth.rs` suite: the id lock of `admin_cert_sans.rs` ([`lock`],
//! cluster ids 44-49) and the byte scanners the `v3` tests use to look for leaked secrets
//! ([`find_needles`], [`scan_tree`], [`answer_bytes`]).

use super::v2::*;
use std::path::Path;
use tokio::sync::{Mutex, MutexGuard};

// ───────────────────────────── one cluster id at a time ─────────────────────────────

static LOCKS: [Mutex<()>; 6] = [const { Mutex::const_new(()) }; 6];

/// Holds the id locks (44..=49) for the length of a test. Several ids are taken in ascending
/// order, so two tests that need two ids cannot deadlock.
pub async fn lock(ids: &[u8]) -> Vec<MutexGuard<'static, ()>> {
    let mut ids = ids.to_vec();
    ids.sort_unstable();
    let mut guards = Vec::new();
    for id in ids {
        assert!((44..=49).contains(&id), "id {id} is not an auth id");
        guards.push(LOCKS[usize::from(id - 44)].lock().await);
    }
    guards
}

// ───────────────────────────── API keys (v2.md §3.1) ─────────────────────────────

/// Labels of the needles found in `haystack` (empty: none).
pub fn find_needles(haystack: &[u8], needles: &[(String, Vec<u8>)]) -> Vec<String> {
    needles
        .iter()
        .filter(|(_, n)| !n.is_empty() && haystack.windows(n.len()).any(|w| w == n.as_slice()))
        .map(|(l, _)| l.clone())
        .collect()
}

/// Every regular file under `root` (recursively) that holds one of the needles.
pub fn scan_tree(root: &Path, needles: &[(String, Vec<u8>)]) -> Vec<String> {
    let mut hits = Vec::new();
    let mut stack = vec![root.to_path_buf()];
    while let Some(dir) = stack.pop() {
        let Ok(rd) = std::fs::read_dir(&dir) else {
            continue;
        };
        for entry in rd.flatten() {
            let path = entry.path();
            let Ok(meta) = std::fs::symlink_metadata(&path) else {
                continue;
            };
            if meta.is_dir() {
                stack.push(path);
            } else if meta.is_file() {
                if let Ok(bytes) = std::fs::read(&path) {
                    for label in find_needles(&bytes, needles) {
                        hits.push(format!("{}: {label}", path.display()));
                    }
                }
            }
        }
    }
    hits
}

/// The answer as one searchable byte string: status line, every header, the body.
pub fn answer_bytes(r: &Resp) -> Vec<u8> {
    let mut out = format!("{} {}\n", r.status, r.path).into_bytes();
    for (k, v) in r.headers.iter() {
        out.extend_from_slice(k.as_str().as_bytes());
        out.extend_from_slice(b": ");
        out.extend_from_slice(v.as_bytes());
        out.push(b'\n');
    }
    out.extend_from_slice(&r.body);
    out
}
