//! Gives the memory a burst of work freed back to the system once the burst is over. glibc keeps
//! what a thread freed for that thread: of the 32 MB that 1,000 idle apps added, 24 were free.
//! Fewer arenas would keep less, but make a burst of deploys 6 to 11 % slower.

use crate::types::{LogIndex, View};
use std::sync::Arc;
use std::time::Duration;
use tokio::sync::watch;

/// How long nothing happened when a burst counts as over (at most twice as long).
const QUIET: Duration = Duration::from_secs(10);

/// Less growth than this since the last time is not worth a call.
const WORTH: usize = 8 << 20;

/// Until the daemon stops. A machine works when an entry is applied (a member of the group) or
/// when its view changes (every machine); without either nothing wakes this.
pub(crate) async fn run(
    mut applied: watch::Receiver<LogIndex>,
    mut view: watch::Receiver<Option<Arc<View>>>,
    mut stop: watch::Receiver<bool>,
) {
    let mut kept = resident();
    loop {
        tokio::select! {
            r = applied.changed() => if r.is_err() { return },
            r = view.changed() => if r.is_err() { return },
            _ = stop.changed() => return,
        }
        loop {
            applied.mark_unchanged();
            view.mark_unchanged();
            tokio::select! {
                _ = tokio::time::sleep(QUIET) => {}
                _ = stop.changed() => return,
            }
            if !applied.has_changed().unwrap_or(false) && !view.has_changed().unwrap_or(false) {
                break;
            }
        }
        let trimmed = crate::probe::blocking(move || {
            let before = resident();
            if before < kept + WORTH {
                return kept;
            }
            let started = std::time::Instant::now();
            // SAFETY: `malloc_trim` takes the allocator's own locks and moves nothing in use.
            unsafe { libc::malloc_trim(0) };
            let after = resident();
            tracing::debug!(before, after, took = ?started.elapsed(), "gave freed memory back");
            after
        });
        kept = trimmed.await.unwrap_or(kept);
    }
}

/// The daemon's own memory in RAM, in bytes, without the pages of files.
fn resident() -> usize {
    let pages = |statm: String| {
        let mut n = statm.split(' ').skip(1).map(|n| n.parse::<usize>().ok());
        n.next()??.checked_sub(n.next()??)
    };
    // SAFETY: `sysconf` only reads a setting.
    let page = usize::try_from(unsafe { libc::sysconf(libc::_SC_PAGESIZE) }).unwrap_or(4096);
    std::fs::read_to_string("/proc/self/statm")
        .ok()
        .and_then(pages)
        .unwrap_or(0)
        * page
}
