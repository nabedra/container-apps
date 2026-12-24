//! Owner: D. Plan: SDK reference (`run.logs()`), Tests T8 (`test_09_job`).
//!
//! Job run logs, bounded. When a job attempt's container is removed, the machine first
//! keeps the end of its log (at most [`JOB_LOG_CAP`] bytes, whole lines) in
//! `<data_dir>/job-logs/<app>_<job>.<run>_<attempt>.log`, one JSON [`LogLine`] per line so
//! each line keeps its stream and time. Retention is enforced on every write: files older
//! than `NodeConfig::job_log_retention` (7 days) go, then the oldest beyond
//! [`JOB_LOG_MAX_FILES`]. [`run`] also deletes the files past the age limit once per
//! [`PRUNE_INTERVAL`], so they go on a machine that stores no further log. A failure to
//! read or store a log is logged and ignored: it never delays or changes the attempt's
//! status report (sent before the container is removed).
//!
//! [`stream`] answers `GET /peer/v1/jobs/{app}/{pod}/{n}/logs`: from the container while it
//! exists, else from the stored file; a follow waits for a container not started yet.

use super::MachineContext;
use crate::types::*;
use crate::{ContainerRuntime, Error, ErrorCode, Result};
use std::collections::VecDeque;
use std::path::{Path, PathBuf};
use std::time::Duration;

/// The most of one attempt's log that is kept (its end).
pub const JOB_LOG_CAP: usize = 1 << 20;
/// Stored logs kept at most, over all runs on this machine.
pub const JOB_LOG_MAX_FILES: usize = 256;
/// How often [`run`] deletes the stored logs past the age limit.
const PRUNE_INTERVAL: Duration = Duration::from_secs(30);
/// Reading a finished container's log may take this long before removal goes on.
const CAPTURE_TIMEOUT: Duration = Duration::from_secs(10);

/// Never persist or forward an API key accidentally printed by a responder.
/// The metadata and secret are unpadded base64url separated by a period.
fn redact(mut line: LogLine, hidden: &[String]) -> LogLine {
    for value in hidden {
        if line.message.contains(value) {
            line.message = line.message.replace(value, "[redacted]");
        }
    }
    while let Some(at) = line.message.find("nca_v1.") {
        let len = line.message[at..]
            .bytes()
            .take_while(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-' | b'.'))
            .count();
        line.message
            .replace_range(at..at + len, "[redacted API key]");
    }
    line
}

/// A job attempt's instance: pod `"<job>.<run>"` (`state::alloc::job_instance`).
pub fn is_job(instance: &InstanceId) -> bool {
    instance.pod.contains('.')
}

fn dir(cfg: &crate::NodeConfig) -> PathBuf {
    cfg.data_dir.join("job-logs")
}

/// The file of one attempt; `None` for a name that is not a plain file name.
fn file_for(cfg: &crate::NodeConfig, instance: &InstanceId) -> Option<PathBuf> {
    // An app name may hold `_` (1.1.0: the `_crons` scope of crons without an app); a pod
    // name never does, so `<app>_<pod>_<n>` still names one attempt.
    let ok = |s: &str, underscore: bool| {
        !s.is_empty()
            && s.len() <= 200
            && s.bytes().all(|b| {
                b.is_ascii_alphanumeric() || matches!(b, b'-' | b'.') || (underscore && b == b'_')
            })
            && !s.starts_with('.')
    };
    if !ok(&instance.app, true) || !ok(&instance.pod, false) {
        return None;
    }
    Some(dir(cfg).join(format!(
        "{}_{}_{}.log",
        instance.app, instance.pod, instance.ordinal
    )))
}

/// (1.2.6) What the log of `instance` must not show besides API keys: the keys a responder got
/// from its controller's role. Its log is read with a `read` key, which has no rights at AWS.
async fn hidden(
    runtime: &dyn ContainerRuntime,
    id: &ContainerId,
    instance: &InstanceId,
) -> Result<Vec<String>> {
    if !crate::state::event_jobs::is_responder(instance) {
        return Ok(Vec::new());
    }
    runtime.environment(id, &super::aws_role::HIDDEN).await
}

/// Keeps the end of container `id`'s log for `instance`. Best effort, bounded in time.
pub async fn capture(
    runtime: &dyn ContainerRuntime,
    cfg: &crate::NodeConfig,
    id: &ContainerId,
    instance: &InstanceId,
) {
    let Some(path) = file_for(cfg, instance) else {
        return;
    };
    let tail = match tokio::time::timeout(CAPTURE_TIMEOUT, read_tail(runtime, id, instance)).await {
        Ok(Ok(t)) => t,
        Ok(Err(e)) => {
            tracing::debug!(instance = %instance, "job log not read: {e}");
            return;
        }
        Err(_) => {
            tracing::debug!(instance = %instance, "job log read timed out");
            return;
        }
    };
    let (dir, max_age) = (dir(cfg), cfg.job_log_retention);
    let result = tokio::task::spawn_blocking(move || store(&dir, &path, &tail, max_age)).await;
    match result {
        Ok(Ok(())) => {}
        Ok(Err(e)) => tracing::warn!(instance = %instance, "job log not stored: {e}"),
        Err(e) => tracing::warn!(instance = %instance, "job log not stored: {e}"),
    }
}

/// The last whole lines of the container's log that fit in [`JOB_LOG_CAP`] bytes, one JSON
/// [`LogLine`] per line.
async fn read_tail(
    runtime: &dyn ContainerRuntime,
    id: &ContainerId,
    instance: &InstanceId,
) -> Result<Vec<u8>> {
    use futures_util::StreamExt;
    let hidden = hidden(runtime, id, instance).await?;
    let mut lines = runtime.logs(id, &LogQuery::default()).await?;
    let mut kept: VecDeque<Vec<u8>> = VecDeque::new();
    let mut size = 0usize;
    while let Some(line) = lines.next().await {
        let mut encoded = serde_json::to_vec(&redact(line?, &hidden))?;
        encoded.push(b'\n');
        if encoded.len() > JOB_LOG_CAP {
            continue;
        }
        size += encoded.len();
        kept.push_back(encoded);
        while size > JOB_LOG_CAP {
            match kept.pop_front() {
                Some(old) => size -= old.len(),
                None => break,
            }
        }
    }
    Ok(kept.into_iter().flatten().collect())
}

fn store(dir: &Path, path: &Path, data: &[u8], max_age: Duration) -> std::io::Result<()> {
    std::fs::create_dir_all(dir)?;
    prune(dir, 1, max_age)?;
    let tmp = path.with_extension("log.tmp");
    std::fs::write(&tmp, data)?;
    std::fs::rename(&tmp, path)
}

/// Deletes the stored logs past the age limit once per [`PRUNE_INTERVAL`], whether or not
/// another log is stored.
pub(super) async fn run(ctx: MachineContext, mut shutdown: tokio::sync::watch::Receiver<bool>) {
    let mut timer = tokio::time::interval(PRUNE_INTERVAL);
    timer.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
    loop {
        tokio::select! {
            _ = timer.tick() => {}
            _ = shutdown.changed() => return,
        }
        if *shutdown.borrow() || *ctx.gone.borrow() {
            return;
        }
        let (dir, max_age) = (dir(&ctx.cfg), ctx.cfg.job_log_retention);
        match tokio::task::spawn_blocking(move || prune(&dir, 0, max_age)).await {
            Ok(Ok(())) => {}
            Ok(Err(e)) => tracing::debug!("job logs not pruned: {e}"),
            Err(e) => tracing::debug!("job logs not pruned: {e}"),
        }
    }
}

/// Deletes files older than `max_age`, then the oldest until `room` more fit the count
/// limit. A directory that does not exist yet holds nothing to delete.
fn prune(dir: &Path, room: usize, max_age: Duration) -> std::io::Result<()> {
    let now = std::time::SystemTime::now();
    let mut files: Vec<(std::time::SystemTime, PathBuf)> = Vec::new();
    let entries = match std::fs::read_dir(dir) {
        Ok(entries) => entries,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(()),
        Err(e) => return Err(e),
    };
    for entry in entries {
        let entry = entry?;
        let modified = entry
            .metadata()
            .and_then(|m| m.modified())
            .unwrap_or(std::time::UNIX_EPOCH);
        let old = now.duration_since(modified).is_ok_and(|age| age > max_age);
        if old {
            let _ = std::fs::remove_file(entry.path());
        } else {
            files.push((modified, entry.path()));
        }
    }
    files.sort();
    let excess = (files.len() + room).saturating_sub(JOB_LOG_MAX_FILES);
    for (_, p) in files.into_iter().take(excess) {
        let _ = std::fs::remove_file(p);
    }
    Ok(())
}

/// The lines of a stored log that `query` selects (`follow` has nothing to wait for).
fn stored_lines(data: &[u8], query: &LogQuery) -> Vec<Result<LogLine>> {
    let lines: Vec<LogLine> = data
        .split(|b| *b == b'\n')
        .filter(|l| !l.is_empty())
        .filter_map(|l| serde_json::from_slice::<LogLine>(l).ok())
        .filter(|l| query.wants(l.stream))
        .map(|line| redact(line, &[]))
        .collect();
    let skip = query.tail.map_or(0, |n| lines.len().saturating_sub(n));
    lines.into_iter().skip(skip).map(Ok).collect()
}

/// The attempt's log: from its container while one exists here, else the stored file. With
/// `follow`, an attempt that has neither yet is waited for (the image pull, its secrets, the
/// start): the lines stream from the container's first once it started, and end without a
/// line when the attempt leaves this machine without one.
pub async fn stream(
    ctx: &MachineContext,
    instance: &InstanceId,
    query: &LogQuery,
) -> Result<LogLines> {
    if let Some(lines) = open(ctx, instance, query).await? {
        return Ok(lines);
    }
    if !query.follow {
        return Err(Error::not_found(format!(
            "no log kept for {instance} on this machine"
        )));
    }
    let (ctx, instance, query) = (ctx.clone(), instance.clone(), *query);
    let lines = async move {
        match wait(&ctx, &instance, &query).await {
            Ok(Some(lines)) => lines,
            Ok(None) => Box::pin(futures_util::stream::empty()) as LogLines,
            Err(e) => Box::pin(futures_util::stream::iter([Err(e)])),
        }
    };
    use futures_util::StreamExt;
    Ok(Box::pin(futures_util::stream::once(lines).flatten()))
}

/// A follow that this machine's view does not list as placed here waits this long for it
/// (the view can trail the placement the caller read) before it ends.
const UNLISTED_WAIT: Duration = Duration::from_secs(30);

/// Waits for [`open`] to find the attempt's lines: on each container start here
/// (`MachineContext::started`) and each new view. `None` once the view no longer lists
/// the attempt here and it left neither a container nor a stored log.
async fn wait(
    ctx: &MachineContext,
    instance: &InstanceId,
    query: &LogQuery,
) -> Result<Option<LogLines>> {
    let mut started = ctx.started.subscribe();
    let mut views = ctx.view.subscribe();
    let unlisted = tokio::time::sleep(UNLISTED_WAIT);
    tokio::pin!(unlisted);
    let mut listed = false;
    loop {
        started.borrow_and_update();
        // Read before the container: an attempt that left the view had its log stored
        // before its container was removed.
        let here = views.borrow_and_update().as_ref().is_some_and(|v| {
            v.allocations.iter().any(|a| {
                &a.record.instance == instance && a.record.state == AllocationState::Active
            })
        });
        listed |= here;
        if let Some(lines) = open(ctx, instance, query).await? {
            return Ok(Some(lines));
        }
        if !here && (listed || unlisted.is_elapsed()) {
            return Ok(None);
        }
        tokio::select! {
            changed = started.changed() => changed.map_err(|_| Error::unavailable("the machine stopped"))?,
            changed = views.changed() => changed.map_err(|_| Error::unavailable("the machine stopped"))?,
            () = &mut unlisted, if !listed => {}
        }
    }
}

/// The attempt's lines from its container, else from the stored file; `None` while neither
/// exists here. With `follow`, a container created and not started yet counts as none:
/// Docker ends a follow of it at once.
async fn open(
    ctx: &MachineContext,
    instance: &InstanceId,
    query: &LogQuery,
) -> Result<Option<LogLines>> {
    match super::container_of(ctx, instance).await {
        Ok(c) if query.follow && c.state == ContainerState::Created => {}
        Ok(c) => match async {
            let hidden = hidden(&*ctx.runtime, &c.id, instance).await?;
            Ok::<_, Error>((hidden, ctx.runtime.logs(&c.id, query).await?))
        }
        .await
        {
            Ok((hidden, lines)) => {
                use futures_util::TryStreamExt;
                return Ok(Some(Box::pin(
                    lines.map_ok(move |line| redact(line, &hidden)),
                )));
            }
            // Docker answers 409 for a container that is dead or being removed. Its log was
            // captured before the removal began, and `store` renames a whole file into
            // place, so the file below is the whole log or absent, never a part.
            Err(e) if matches!(e.code, ErrorCode::NotFound | ErrorCode::Conflict) => {}
            Err(e) => return Err(e),
        },
        Err(e) if e.code == ErrorCode::NotFound => {}
        Err(e) => return Err(e),
    }
    let path = file_for(&ctx.cfg, instance)
        .ok_or_else(|| Error::not_found(format!("no log kept for {instance}")))?;
    match tokio::fs::read(&path).await {
        Ok(data) => Ok(Some(Box::pin(futures_util::stream::iter(stored_lines(
            &data, query,
        ))))),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(None),
        Err(e) => Err(e.into()),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn prune_deletes_files_past_the_age_limit_without_a_new_log() {
        let tmp = tempfile::tempdir().unwrap();
        let dir = tmp.path().join("job-logs");
        let max_age = Duration::from_secs(60);
        prune(&dir, 0, max_age).unwrap();
        std::fs::create_dir(&dir).unwrap();
        let (old, fresh) = (dir.join("a_j.r-1_1.log"), dir.join("a_j.r-2_1.log"));
        std::fs::write(&old, b"").unwrap();
        std::fs::write(&fresh, b"").unwrap();
        let past = std::time::SystemTime::now() - Duration::from_secs(61);
        let file = std::fs::File::options().write(true).open(&old).unwrap();
        file.set_modified(past).unwrap();
        prune(&dir, 0, max_age).unwrap();
        assert!(!old.exists());
        assert!(fresh.exists());
    }
}
