"""Reintroduce the FT-014 blocking, no-time-limit fault in a disposable CI checkout."""

from pathlib import Path


def replace_once(source, old, new):
    assert source.count(old) == 1, old
    return source.replace(old, new)


reconciler = Path("daemon/src/machine/reconciler.rs")
reconciler.write_text(replace_once(
    reconciler.read_text(),
    "                            continue;\n                        }\n                        Err(e) => {\n                            start_failed",
    "                            if let Some(outcome) = pulls.workers.join_next_with_id().await {\n"
    "                                pulls.complete(ctx, memory, outcome);\n"
    "                            }\n"
    "                            continue;\n                        }\n                        Err(e) => {\n                            start_failed",
))

docker = Path("daemon/src/docker.rs")
source = replace_once(
    docker.read_text(),
    "use tokio::time::{Instant, timeout_at};",
    """use tokio::time::Instant;

async fn timeout_at<F: std::future::Future>(
    _: Instant, future: F,
) -> std::result::Result<F::Output, tokio::time::error::Elapsed> {
    Ok(future.await)
}""",
)
docker.write_text(replace_once(
    source,
    """tokio::time::timeout(PULL_TIMEOUT, self.pull_inner(&image.0, auth))
            .await
            .map_err(|_| Error::unavailable(format!("pull {} timed out", image.0)))?""",
    "self.pull_inner(&image.0, auth).await",
))
