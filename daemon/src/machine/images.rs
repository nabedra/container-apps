//! (1.2.2) Image collection (RES-014): a machine removes an image it pulled itself once no
//! allocation of its view has used it for `NodeConfig::image_retention` (1 hour).
//!
//! - Whose image. `local.db` `pulled_image` lists each reference this machine pulled because
//!   the image was missing: the machine reconciler's pulls and a controller's handler
//!   pre-pulls, always `repo@sha256:..` (a pinned image is pulled by its digest), kept in
//!   Docker's short form. An image already on the machine when the daemon wanted it is not
//!   recorded. Pulls by tag for leader tag resolution also stay outside this collection.
//! - Shared with the operator. Right before a removal the image's names are read. A tag, or a
//!   repository digest this machine did not record, means the operator has the image too (a
//!   `docker tag` on it, a pull of it by tag before or after the daemon's): the machine forgets
//!   the image for good and never removes it. An operator's pull by digest of exactly the
//!   reference the daemon pulled leaves no trace in Docker and cannot be told apart.
//! - Use. Every allocation the view lists, whatever its state and whatever its container's
//!   (running, restarting, pulling, stopped, a job run), uses its pinned image, and so does every
//!   handler image the view asks a controller to pre-pull. A start since the collector's last
//!   tick is a use too (a short job run comes and goes between two ticks of the view). A
//!   container of any kind, `nca`'s or
//!   not, keeps its image as well: a removal is never forced, Docker refuses it while a
//!   container uses the image, and the refusal counts as a use.
//! - Clock. Unused time runs on the monotonic clock, only between two collector ticks that both
//!   saw a fresh view (`ViewCache::fresh`: confirmed by a voter in this run and answered
//!   recently). It never runs while the daemon starts or is down, nor while a worker is cut off
//!   from the voters, and a wall clock that jumps changes nothing. The time is kept in
//!   `local.db`, so a restart goes on from it (at most one tick is lost). An image is due one
//!   tick after the retention: a use is seen only at a tick. Before it removes anything, the
//!   collector also asks a voter for the view through a read barrier (a quorum read, as at boot
//!   confirmation): a controller cut off from the others answers its own polls from a stale
//!   state, so its time may run on, and only a quorum says that nothing new uses the image. Such
//!   a controller removes nothing until the cut ends.
//! - Races. A start holds its image reference from the image check until its container exists
//!   ([`ImageLocks::hold`]); a removal begins only while no start holds the reference and the
//!   newest view does not list it, and a start that finds its image being removed is retried
//!   by the next pass. A removed image is pulled again by the next start that needs it.
//! - Cost. One removal at a time, in this module's own task: the reconcile pass never waits for
//!   Docker here. A tick reads the view and `local.db` only; Docker is asked about an image only
//!   once it is due. A Docker that hangs or refuses is tried again later, with one warning
//!   until a removal succeeds again.

use crate::state::disk_slots;
use crate::types::*;
use crate::{Error, ErrorCode, Result};
use std::collections::{BTreeMap, BTreeSet};
use std::sync::{Arc, Mutex, MutexGuard};
use std::time::{Duration, Instant};

/// The names Docker holds for one image, in its short form (`docker image inspect`'s
/// `RepoTags` and `RepoDigests`).
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct ImageNames {
    pub tags: Vec<String>,
    pub digests: Vec<String>,
}

/// Docker's short form of a repository: `docker.io/` (or `index.docker.io/`) and then
/// `library/` before a single path component dropped (`docker.io/library/busybox` is
/// `busybox`).
pub(crate) fn short_repository(repo: &str) -> &str {
    let (hub, path) = match repo.split_once('/') {
        Some((domain, path)) if domain == "docker.io" || domain == "index.docker.io" => {
            (true, path)
        }
        Some((domain, _))
            if domain.contains('.') || domain.contains(':') || domain == "localhost" =>
        {
            (false, repo)
        }
        _ => (true, repo),
    };
    if hub
        && let Some(name) = path.strip_prefix("library/")
        && !name.contains('/')
    {
        return name;
    }
    path
}

/// The reference the daemon pulls for `image` when it is pinned to a digest (`repo:tag@sha256:..`
/// and `repo@sha256:..` both pull `repo@sha256:..`), in Docker's short form. `None` for a
/// reference without a digest: such an image is never the collector's.
pub fn owned_reference(image: &str) -> Option<String> {
    let digest = crate::scheduler::pinned_digest(image)?;
    let repo = crate::docker::repository(image);
    Some(format!("{}@{}", short_repository(&repo), digest.0))
}

/// The references a view uses: the pinned image of every listed allocation, whatever its state,
/// every handler image it asks this machine to pre-pull, and (1.3.1) the images of the versions
/// before and after an update of a pod whose disk is here.
pub(crate) fn used(view: &View) -> BTreeSet<String> {
    view.allocations
        .iter()
        .filter_map(|a| owned_reference(&super::reconciler::pinned_image(a).0))
        .chain(view.prepull.iter().filter_map(|i| owned_reference(&i.0)))
        .chain((disk_slots::of_view(view).images.iter()).filter_map(|i| owned_reference(&i.0)))
        .collect()
}

// ───────────────────────────── starts and removals ─────────────────────────────

/// Keeps a start and a removal of the same image apart (shared by the reconciler and the
/// collector through `MachineContext::images`).
#[derive(Clone, Default)]
pub struct ImageLocks(Arc<Mutex<Locks>>);

#[derive(Default)]
struct Locks {
    /// References a start holds, with how many starts hold each.
    held: BTreeMap<String, usize>,
    /// The reference being removed, if any (one removal at a time).
    removing: Option<String>,
    /// References a start held since the collector's last tick: a job run that comes and goes
    /// between two ticks is a use too.
    started: BTreeSet<String>,
}

/// A start's hold on its image reference; released when dropped.
pub struct ImageHold {
    locks: ImageLocks,
    reference: Option<String>,
}

/// The removal in progress; ends when dropped.
struct Removal(ImageLocks);

impl ImageLocks {
    fn lock(&self) -> MutexGuard<'_, Locks> {
        self.0
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
    }

    /// Holds `image` for a start, from its image check until its container exists. `None`
    /// while the image is being removed: the start waits for the next pass, which pulls it
    /// again if it is gone. An image without a digest is never removed and always held.
    pub fn hold(&self, image: &ImageRef) -> Option<ImageHold> {
        let reference = owned_reference(&image.0);
        if let Some(r) = &reference {
            let mut locks = self.lock();
            if locks.removing.as_ref() == Some(r) {
                return None;
            }
            *locks.held.entry(r.clone()).or_default() += 1;
            locks.started.insert(r.clone());
        }
        Some(ImageHold {
            locks: self.clone(),
            reference,
        })
    }

    /// The references started since the last call (the collector's tick).
    fn take_started(&self) -> BTreeSet<String> {
        std::mem::take(&mut self.lock().started)
    }

    /// Begins the removal of `reference` when no start holds it or held it since the last
    /// tick and `unused` (the newest view does not list it) says so, all under the lock a
    /// start takes.
    fn begin_removal(&self, reference: &str, unused: impl FnOnce() -> bool) -> Option<Removal> {
        let mut locks = self.lock();
        if locks.removing.is_some()
            || locks.held.contains_key(reference)
            || locks.started.contains(reference)
            || !unused()
        {
            return None;
        }
        locks.removing = Some(reference.to_string());
        Some(Removal(self.clone()))
    }
}

impl Drop for ImageHold {
    fn drop(&mut self) {
        let Some(r) = self.reference.take() else {
            return;
        };
        let mut locks = self.locks.lock();
        if let Some(n) = locks.held.get_mut(&r) {
            *n -= 1;
            if *n == 0 {
                locks.held.remove(&r);
            }
        }
    }
}

impl Drop for Removal {
    fn drop(&mut self) {
        self.0.lock().removing = None;
    }
}

// ───────────────────────────── the record ─────────────────────────────

/// Records that this machine pulled `image` because it was missing; its unused time starts at
/// zero. A reference without a digest is not recorded.
pub fn record_pull(local: &crate::local::LocalHandle, image: &ImageRef) {
    let Some(reference) = owned_reference(&image.0) else {
        return;
    };
    let Ok(conn) = local.conn.lock() else {
        return;
    };
    if let Err(e) = conn.execute(
        "INSERT INTO pulled_image (reference, unused_ms) VALUES (?1, 0)
         ON CONFLICT (reference) DO UPDATE SET unused_ms = 0",
        [&reference],
    ) {
        tracing::warn!(image = %reference, "could not record a pulled image: {e}");
    }
}

fn forget(local: &crate::local::LocalHandle, reference: &str) {
    if let Ok(conn) = local.conn.lock() {
        let _ = conn.execute("DELETE FROM pulled_image WHERE reference = ?1", [reference]);
    }
}

fn mark_used(local: &crate::local::LocalHandle, reference: &str) {
    if let Ok(conn) = local.conn.lock() {
        let _ = conn.execute(
            "UPDATE pulled_image SET unused_ms = 0 WHERE reference = ?1",
            [reference],
        );
    }
}

fn recorded(local: &crate::local::LocalHandle) -> Result<BTreeSet<String>> {
    let conn = local
        .conn
        .lock()
        .map_err(|_| Error::internal("local.db lock poisoned"))?;
    let mut st = conn.prepare_cached("SELECT reference FROM pulled_image")?;
    let rows = st
        .query_map([], |r| r.get::<_, String>(0))?
        .collect::<rusqlite::Result<_>>()?;
    Ok(rows)
}

// ───────────────────────────── the clock and the decision ─────────────────────────────

/// The collector's clock: how much unused time a tick adds. Time counts only between two ticks
/// that both saw a fresh view, and at most `cap` per tick (a stalled task adds no more).
#[derive(Default)]
pub(crate) struct Clock {
    last_fresh: Option<Instant>,
}

impl Clock {
    pub(crate) fn tick(&mut self, now: Instant, fresh: bool, cap: Duration) -> Option<Duration> {
        if !fresh {
            self.last_fresh = None;
            return None;
        }
        let elapsed = self
            .last_fresh
            .map(|at| now.saturating_duration_since(at).min(cap));
        self.last_fresh = Some(now);
        elapsed
    }
}

/// One tick over the recorded images (reference -> unused time), I/O-free. A used reference
/// goes back to zero; with `elapsed` every other one gains it. Returns the references unused
/// for `retention` (none when `retention` is zero, or without `elapsed`).
pub(crate) fn plan(
    recorded: &mut BTreeMap<String, Duration>,
    used: &BTreeSet<String>,
    elapsed: Option<Duration>,
    retention: Duration,
) -> Vec<String> {
    let mut due = Vec::new();
    for (reference, unused) in recorded.iter_mut() {
        if used.contains(reference) {
            *unused = Duration::ZERO;
            continue;
        }
        let Some(elapsed) = elapsed else {
            continue;
        };
        *unused = unused.saturating_add(elapsed);
        if !retention.is_zero() && *unused >= retention {
            due.push(reference.clone());
        }
    }
    due
}

/// [`plan`] over `local.db` in one transaction (a pull recorded meanwhile waits for it).
fn tick_db(
    local: &crate::local::LocalHandle,
    used: &BTreeSet<String>,
    elapsed: Option<Duration>,
    retention: Duration,
) -> Result<Vec<String>> {
    let mut conn = local
        .conn
        .lock()
        .map_err(|_| Error::internal("local.db lock poisoned"))?;
    let tx = conn.transaction()?;
    let before: BTreeMap<String, Duration> = {
        let mut st = tx.prepare_cached("SELECT reference, unused_ms FROM pulled_image")?;
        st.query_map([], |r| {
            let ms: i64 = r.get(1)?;
            Ok((
                r.get::<_, String>(0)?,
                Duration::from_millis(u64::try_from(ms).unwrap_or(0)),
            ))
        })?
        .collect::<rusqlite::Result<_>>()?
    };
    let mut after = before.clone();
    let due = plan(&mut after, used, elapsed, retention);
    {
        let mut st =
            tx.prepare_cached("UPDATE pulled_image SET unused_ms = ?2 WHERE reference = ?1")?;
        for (reference, unused) in &after {
            if before.get(reference) != Some(unused) {
                let ms = i64::try_from(unused.as_millis()).unwrap_or(i64::MAX);
                st.execute(rusqlite::params![reference, ms])?;
            }
        }
    }
    tx.commit()?;
    Ok(due)
}

// ───────────────────────────── the collector ─────────────────────────────

/// How often the collector looks: an eighth of the retention, within 1 to 30 seconds.
fn tick_every(retention: Duration) -> Duration {
    (retention / 8).clamp(Duration::from_secs(1), Duration::from_secs(30))
}

/// What one removal attempt found.
enum Outcome {
    Removed,
    /// Docker has no such image any more (removed by someone else).
    Gone,
    /// The image has a name the daemon did not pull: it is the operator's too.
    Operator,
}

/// The collector task: one tick every [`tick_every`], at most one removal at a time.
pub async fn run(ctx: super::MachineContext, mut shutdown: tokio::sync::watch::Receiver<bool>) {
    let retention = ctx.cfg.image_retention;
    if retention.is_zero() {
        // Turned off: pulls are still recorded, nothing is removed.
        return;
    }
    let every = tick_every(retention);
    // A voter answers an idle long poll every `view_poll_timeout`; two missed answers in a row
    // make the view stale.
    let fresh_within = (ctx.cfg.view_poll_timeout + Duration::from_secs(15)) * 2;
    let mut clock = Clock::default();
    let mut failures: BTreeMap<String, (Instant, u32)> = BTreeMap::new();
    let mut warned = false;
    loop {
        tokio::select! {
            _ = shutdown.changed() => return,
            _ = tokio::time::sleep(every) => {}
        }
        if *shutdown.borrow() || *ctx.gone.borrow() {
            return;
        }
        let view = ctx.view.current();
        let fresh = view.is_some() && ctx.view.fresh(fresh_within);
        let elapsed = clock.tick(Instant::now(), fresh, every * 2);
        let mut in_use = view.as_deref().map(used).unwrap_or_default();
        in_use.extend(ctx.images.take_started());
        // A use is seen only at a tick, and the tick that first misses it adds a whole tick:
        // an image is due one tick after the retention, never before it.
        let due = match tick_db(&ctx.local, &in_use, elapsed, retention + every) {
            Ok(due) => due,
            Err(e) => {
                tracing::debug!("image collection: local.db: {e}");
                continue;
            }
        };
        failures.retain(|r, _| due.contains(r));
        let now = Instant::now();
        let due: Vec<String> = due
            .into_iter()
            .filter(|r| failures.get(r).is_none_or(|(next, _)| *next <= now))
            .collect();
        if due.is_empty() {
            continue;
        }
        // A voter that answers from its own applied state may have lost its quorum (a cut-off
        // controller answers its own polls): before removing, a voter confirms through a
        // quorum read that nothing this machine has not seen yet uses the image.
        let confirmed = tokio::select! {
            _ = shutdown.changed() => return,
            c = confirmed_uses(&ctx, Duration::from_secs(15)) => c,
        };
        let Some(newly_used) = confirmed else {
            continue;
        };
        for reference in due {
            if *shutdown.borrow() {
                return;
            }
            if newly_used.contains(&reference) {
                continue;
            }
            let still_unused = || {
                ctx.view.fresh(fresh_within)
                    && ctx
                        .view
                        .current()
                        .is_some_and(|v| !used(&v).contains(&reference))
            };
            let Some(_removal) = ctx.images.begin_removal(&reference, still_unused) else {
                continue;
            };
            match remove(&ctx, &reference).await {
                Ok(outcome) => {
                    failures.remove(&reference);
                    warned = false;
                    forget(&ctx.local, &reference);
                    match outcome {
                        Outcome::Removed => tracing::info!(
                            image = %reference,
                            "removed an image this machine pulled: no allocation used it for {}s",
                            retention.as_secs()
                        ),
                        Outcome::Gone => {
                            tracing::debug!(image = %reference, "pulled image already gone")
                        }
                        Outcome::Operator => tracing::info!(
                            image = %reference,
                            "an image this machine pulled also has a name it did not give it: it is kept and never removed"
                        ),
                    }
                }
                Err(e) if e.code == ErrorCode::NotFound => {
                    failures.remove(&reference);
                    forget(&ctx.local, &reference);
                }
                Err(e) if e.code == ErrorCode::Conflict => {
                    // A container uses it: a use like any other.
                    failures.remove(&reference);
                    tracing::debug!(image = %reference, "image kept, a container uses it: {e}");
                    mark_used(&ctx.local, &reference);
                }
                Err(e) => {
                    let n = failures.get(&reference).map_or(1, |(_, n)| n + 1);
                    let wait = Duration::from_secs(60)
                        .saturating_mul(1 << (n - 1).min(5))
                        .min(Duration::from_secs(30 * 60));
                    failures.insert(reference.clone(), (Instant::now() + wait, n));
                    if warned {
                        tracing::debug!(image = %reference, "image removal failed: {e}");
                    } else {
                        warned = true;
                        tracing::warn!(image = %reference, "image removal failed, tried again later: {e}");
                    }
                }
            }
        }
    }
}

/// Asks the voters, one after the other, for this machine's view through a read barrier (a
/// quorum read, answered at once): the references that the answer adds to what this machine
/// holds, `None` when no voter answers within `limit` (no quorum, cut off) or the answer is
/// older than the view held.
async fn confirmed_uses(ctx: &super::MachineContext, limit: Duration) -> Option<BTreeSet<String>> {
    let held = ctx.view.current()?;
    let path = format!(
        "/peer/v1/view?machine={}&cursor={}&base={}&sections={}&reach={}&confirm=1",
        ctx.me, held.cursor, held.endpoints_at, held.sections_hash, held.reach_hash
    );
    for addr in super::voters(ctx) {
        let client = super::peer_client(ctx, addr);
        let Ok(Ok(delta)) = tokio::time::timeout(limit, client.request_view(&path)).await else {
            continue;
        };
        if delta.to < held.cursor {
            continue;
        }
        let mut uses: BTreeSet<String> = delta
            .upsert_allocations
            .iter()
            .filter_map(|a| owned_reference(&super::reconciler::pinned_image(a).0))
            .collect();
        for whole in [&delta.full, &delta.sections].into_iter().flatten() {
            uses.extend(used(whole));
        }
        return Some(uses);
    }
    None
}

/// One removal: the image's names first (another name keeps it), then a removal that is never
/// forced.
async fn remove(ctx: &super::MachineContext, reference: &str) -> Result<Outcome> {
    let Some(names) = ctx.runtime.image_names(reference).await? else {
        return Ok(Outcome::Gone);
    };
    let ours = recorded(&ctx.local)?;
    let foreign = !names.tags.is_empty()
        || names.digests.iter().any(|d| {
            let (repo, digest) = d.split_once('@').unwrap_or((d.as_str(), ""));
            !ours.contains(&format!("{}@{digest}", short_repository(repo)))
        });
    if foreign {
        return Ok(Outcome::Operator);
    }
    ctx.runtime.remove_image(reference).await?;
    Ok(Outcome::Removed)
}

#[cfg(test)]
mod tests {
    use super::*;

    const A: &str = "reg.local:5000/live/a@sha256:aaaa";
    const B: &str = "reg.local:5000/live/b@sha256:bbbb";

    /// The decision with an injected monotonic clock: unused time runs only between fresh ticks
    /// (a start or a cut from the voters stops it and removes nothing), a use resets it, a gap
    /// counts at most the cap, and an image is due once unused for the retention.
    #[test]
    fn unused_time_runs_only_between_fresh_ticks() {
        let retention = Duration::from_secs(120);
        let cap = Duration::from_secs(30);
        let t0 = Instant::now();
        let at = |s: u64| t0 + Duration::from_secs(s);
        let mut clock = Clock::default();
        let mut recorded: BTreeMap<String, Duration> = [
            (A.to_string(), Duration::ZERO),
            (B.to_string(), Duration::from_secs(100)),
        ]
        .into();
        let uses_b: BTreeSet<String> = [B.to_string()].into();
        let none = BTreeSet::new();

        // Daemon start: the first fresh tick only starts the clock.
        assert_eq!(clock.tick(at(0), true, cap), None);
        assert!(plan(&mut recorded, &uses_b, None, retention).is_empty());
        assert_eq!(recorded[B], Duration::ZERO, "a listed allocation resets B");
        // Fresh ticks every 15 s: A gains 15 s each.
        for s in [15, 30, 45, 60, 75, 90, 105] {
            let e = clock.tick(at(s), true, cap);
            assert_eq!(e, Some(Duration::from_secs(15)));
            assert!(plan(&mut recorded, &uses_b, e, retention).is_empty());
        }
        assert_eq!(recorded[A], Duration::from_secs(105));
        // Cut from the voters for ten minutes: no time runs and nothing is due, whatever the
        // (stale or empty) listing says.
        for s in [120, 300, 700] {
            let e = clock.tick(at(s), false, cap);
            assert_eq!(e, None);
            assert!(plan(&mut recorded, &none, e, retention).is_empty());
        }
        assert_eq!(recorded[A], Duration::from_secs(105));
        // Back: the first fresh tick adds nothing, a long stall counts at most the cap.
        assert_eq!(clock.tick(at(705), true, cap), None);
        let e = clock.tick(at(1_000), true, cap);
        assert_eq!(e, Some(cap));
        assert_eq!(
            plan(&mut recorded, &uses_b, e, retention),
            vec![A.to_string()]
        );
        assert_eq!(recorded[B], Duration::ZERO, "B stays in use");
        // Zero retention: nothing is ever due.
        assert!(plan(&mut recorded, &none, e, Duration::ZERO).is_empty());
    }

    #[test]
    fn references_in_docker_short_form() {
        let d = format!("sha256:{}", "ab".repeat(32));
        assert_eq!(
            owned_reference(&format!("docker.io/library/busybox:1.36@{d}")),
            Some(format!("busybox@{d}"))
        );
        assert_eq!(
            owned_reference(&format!("172.31.238.29:5000/live/rollapp:01@{d}")),
            Some(format!("172.31.238.29:5000/live/rollapp@{d}"))
        );
        assert_eq!(
            owned_reference(&format!("acme/web@{d}")),
            Some(format!("acme/web@{d}"))
        );
        assert_eq!(owned_reference("busybox:1.36"), None);
        let locks = ImageLocks::default();
        let image = ImageRef(format!("busybox:1.36@{d}"));
        let hold = locks.hold(&image).expect("no removal runs");
        assert!(
            locks
                .begin_removal(&format!("busybox@{d}"), || true)
                .is_none()
        );
        drop(hold);
        assert!(
            locks
                .begin_removal(&format!("busybox@{d}"), || true)
                .is_none(),
            "a start since the last tick is a use"
        );
        assert!(locks.take_started().contains(&format!("busybox@{d}")));
        let removal = locks.begin_removal(&format!("busybox@{d}"), || true);
        assert!(removal.is_some());
        assert!(
            locks.hold(&image).is_none(),
            "a start waits while its image is removed"
        );
    }
}
