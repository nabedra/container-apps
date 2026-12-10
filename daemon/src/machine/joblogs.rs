//! Owner: D. Plan: SDK reference (`run.logs()`), Tests T8 (`test_09_job`).
//!
//! Job run logs, bounded. When a job attempt's container is removed, the machine first
//! keeps the end of its log (at most [`JOB_LOG_CAP`] bytes) in
//! `<data_dir>/job-logs/<app>_<job>.<run>_<attempt>.log`. Retention is enforced on every
//! write: files older than [`JOB_LOG_MAX_AGE`] go, then the oldest beyond
//! [`JOB_LOG_MAX_FILES`]. A failure to read or store a log is logged and ignored: it never
//! delays or changes the attempt's status report (sent before the container is removed).
//!
//! [`stream`] answers `GET /peer/v1/jobs/{app}/{pod}/{n}/logs`: from the container while it
//! exists, else from the stored file.

use super::MachineContext;
use crate::types::*;
use crate::{ContainerRuntime, Error, ErrorCode, Result};
use std::path::{Path, PathBuf};
use std::time::Duration;

/// The most of one attempt's log that is kept (its end).
pub const JOB_LOG_CAP: usize = 1 << 20;
/// Stored logs kept at most, over all runs on this machine.
pub const JOB_LOG_MAX_FILES: usize = 256;
/// Stored logs older than this are deleted.
pub const JOB_LOG_MAX_AGE: Duration = Duration::from_secs(7 * 24 * 3600);
/// Reading a finished container's log may take this long before removal goes on.
const CAPTURE_TIMEOUT: Duration = Duration::from_secs(10);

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
    let tail = match tokio::time::timeout(CAPTURE_TIMEOUT, read_tail(runtime, id)).await {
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
    let dir = dir(cfg);
    let result = tokio::task::spawn_blocking(move || store(&dir, &path, &tail)).await;
    match result {
        Ok(Ok(())) => {}
        Ok(Err(e)) => tracing::warn!(instance = %instance, "job log not stored: {e}"),
        Err(e) => tracing::warn!(instance = %instance, "job log not stored: {e}"),
    }
}

async fn read_tail(runtime: &dyn ContainerRuntime, id: &ContainerId) -> Result<Vec<u8>> {
    use futures_util::StreamExt;
    let mut stream = runtime.logs(id, false).await?;
    let mut buf: Vec<u8> = Vec::new();
    while let Some(chunk) = stream.next().await {
        buf.extend_from_slice(&chunk?);
        if buf.len() > 2 * JOB_LOG_CAP {
            buf.drain(..buf.len() - JOB_LOG_CAP);
        }
    }
    if buf.len() > JOB_LOG_CAP {
        buf.drain(..buf.len() - JOB_LOG_CAP);
    }
    Ok(buf)
}

fn store(dir: &Path, path: &Path, data: &[u8]) -> std::io::Result<()> {
    std::fs::create_dir_all(dir)?;
    prune(dir, 1)?;
    let tmp = path.with_extension("log.tmp");
    std::fs::write(&tmp, data)?;
    std::fs::rename(&tmp, path)
}

/// Deletes files past the age limit, then the oldest until `room` more fit the count limit.
fn prune(dir: &Path, room: usize) -> std::io::Result<()> {
    let now = std::time::SystemTime::now();
    let mut files: Vec<(std::time::SystemTime, PathBuf)> = Vec::new();
    for entry in std::fs::read_dir(dir)? {
        let entry = entry?;
        let modified = entry
            .metadata()
            .and_then(|m| m.modified())
            .unwrap_or(std::time::UNIX_EPOCH);
        let old = now
            .duration_since(modified)
            .is_ok_and(|age| age > JOB_LOG_MAX_AGE);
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

/// The attempt's log: from its container while one exists here, else the stored file.
pub async fn stream(
    ctx: &MachineContext,
    instance: &InstanceId,
    follow: bool,
) -> Result<LogStream> {
    match super::logs(ctx, instance, follow).await {
        Err(e) if e.code == ErrorCode::NotFound => {}
        other => return other,
    }
    let path = file_for(&ctx.cfg, instance)
        .ok_or_else(|| Error::not_found(format!("no log kept for {instance}")))?;
    match tokio::fs::read(&path).await {
        Ok(data) => {
            let item: Result<bytes::Bytes> = Ok(bytes::Bytes::from(data));
            Ok(Box::pin(futures_util::stream::iter([item])))
        }
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Err(Error::not_found(format!(
            "no log kept for {instance} on this machine"
        ))),
        Err(e) => Err(e.into()),
    }
}
