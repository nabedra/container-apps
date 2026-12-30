//! (1.3.1) An update of a pod with a disk: the machine that has the disk downloads the new image
//! while the old pod serves (`state::disk_slots`), so that the pause between the two is short.
//!
//! The view says what to download, and what is said about it goes to the voters like the status of a
//! pod that was placed with that entry: `starting` once the image is there, `failed` with the reason
//! before another try.

use super::MachineContext;
use super::reconciler::{AllocKey, pull_with, report};
use crate::Result;
use crate::state::disk_slots::{self, ViewFetch};
use crate::state::secrets::Assignment;
use crate::types::InstanceStatus;
use std::collections::BTreeMap;
use std::time::Duration;
use tokio::task::{AbortHandle, JoinSet};

/// How long after a failure the next try begins.
const AGAIN: Duration = Duration::from_secs(30);

pub(crate) async fn run(ctx: MachineContext, mut shutdown: tokio::sync::watch::Receiver<bool>) {
    let mut changes = ctx.view.subscribe();
    let mut downloads = JoinSet::new();
    let mut known: BTreeMap<AllocKey, AbortHandle> = BTreeMap::new();
    while !*shutdown.borrow() {
        let wanted: BTreeMap<AllocKey, ViewFetch> = (changes.borrow_and_update().as_ref())
            .map(|view| disk_slots::of_view(view).fetch)
            .unwrap_or_default()
            .into_iter()
            .map(|fetch| (key(&fetch), fetch))
            .collect();
        known.retain(|key, download| {
            let wanted = wanted.contains_key(key);
            if !wanted {
                download.abort();
            }
            wanted
        });
        for (key, fetch) in wanted {
            known.entry(key).or_insert_with_key(|key| {
                downloads.spawn(download(ctx.clone(), key.clone(), fetch))
            });
        }
        tokio::select! {
            _ = shutdown.changed() => return,
            changed = changes.changed() => if changed.is_err() { return },
            Some(_) = downloads.join_next() => {}
        }
    }
}

/// Names a download in the reports.
pub(super) fn key(fetch: &ViewFetch) -> AllocKey {
    AllocKey {
        instance: fetch.instance.clone(),
        generation: fetch.generation,
        allocated_at: fetch.at,
    }
}

async fn download(ctx: MachineContext, key: AllocKey, fetch: ViewFetch) {
    while let Err(error) = once(&ctx, &key, &fetch).await {
        tracing::warn!(image = %fetch.image, "download ahead of an update failed: {error}");
        let mut failed = report(&key, InstanceStatus::Failed);
        failed.message = Some(format!("pull failed: {}", error.message));
        ctx.status.report(failed);
        tokio::time::sleep(AGAIN).await;
    }
    ctx.status.report(report(&key, InstanceStatus::Starting));
}

async fn once(ctx: &MachineContext, key: &AllocKey, fetch: &ViewFetch) -> Result<()> {
    if ctx.runtime.image_present(&fetch.image).await? {
        return Ok(());
    }
    let assignment = Assignment {
        instance: key.instance.clone(),
        generation: key.generation,
        allocated_at: key.allocated_at,
    };
    let auth = super::reconciler::pull_auth(ctx, fetch.auth.as_ref(), &assignment, &fetch.image);
    let auth = auth.await?;
    pull_with(ctx.clone(), assignment, fetch.image.clone(), auth).await?;
    Ok(())
}
