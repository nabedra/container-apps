//! The hot path freezes only long enough to make an XFS clone. The disk
//! walker and network run independently of the VM's usage and idle watch.
//! An upload publishes a fresh immutable manifest last. The controller
//! accepts its generation only for the current placement and version.
mod blocks;
mod transfer;

use super::{Assignment, MachineContext, Report, Target, peer_call, sandbox};
use crate::api::peer::{SANDBOX_REPORT, SANDBOX_STORAGE};
use crate::state::sandboxes::worker::storage::{Action, BATCH, Capability, Object, Reply, Request};
use crate::{Error, Result, types::*};
use blocks::{Manifest, Scan};
use futures_util::{StreamExt, TryStreamExt, stream};
use std::fs::File;
use std::sync::Arc;
use std::time::Duration;
use tokio::sync::{Semaphore, watch};
use tokio::time::sleep;
use transfer::Client;

// Memory and disk bandwidth are shared by all sandbox copies on this host.
// Keep a minute for upload, retries and election delays before five minutes.
static STREAMS: Semaphore = Semaphore::const_new(8);
static READERS: Semaphore = Semaphore::const_new(2);
const PERIOD: Millis = 240_000;
const FAILURE: &str = "sandbox store unavailable, check the bucket and controller role";

fn failed() -> Error {
    Error::unavailable(FAILURE)
}

struct Session<'a> {
    ctx: &'a MachineContext,
    view: &'a watch::Receiver<Assignment>,
    initial: Assignment,
    client: Client,
}

impl<'a> Session<'a> {
    fn new(ctx: &'a MachineContext, view: &'a watch::Receiver<Assignment>) -> Result<Self> {
        Ok(Self {
            ctx,
            view,
            initial: view.borrow().clone(),
            client: Client::new()?,
        })
    }

    // Only a used_at refresh may advance this copy's target. In particular
    // an upload begun while running cannot stand in for the final sleep copy.
    fn target(&self) -> Result<Target> {
        let a = self.view.borrow();
        if self.view.has_changed().is_err()
            || !self.ctx.sandboxes.fenced.try_read().is_ok_and(|f| !*f)
            || !a.store
            || a.state != self.initial.state
            || a.task != self.initial.task
            || a.copied_at != self.initial.copied_at
            || a.evicting
        {
            return Err(failed());
        }
        Ok(a.target.clone())
    }

    async fn grants(&self, action: Action, bucket: Option<&str>) -> Result<Reply> {
        let mut request = Request {
            target: self.target()?,
            action,
        };
        // A usage report can commit between batches, ahead of the watch.
        // Reauthorize against its new version without losing an entire
        // large upload. A task or placement change invalidates the session.
        let reply: Reply = match peer_call(self.ctx, SANDBOX_STORAGE, &request).await {
            Ok(reply) => reply,
            Err(error) if error.code == crate::ErrorCode::Invalid => {
                let mut view = self.view.clone();
                if view.borrow_and_update().target == request.target {
                    let _ = tokio::time::timeout(Duration::from_secs(3), view.changed()).await;
                }
                let target = self.target()?;
                if target == request.target {
                    return Err(error);
                }
                request.target = target;
                peer_call(self.ctx, SANDBOX_STORAGE, &request).await?
            }
            Err(error) => return Err(error),
        };
        if bucket.is_some_and(|b| b != reply.bucket) {
            return Err(failed());
        }
        Ok(reply)
    }

    async fn copy(&self) -> Result<SandboxReport> {
        let mut previous = self.grants(Action::ReadManifest, None).await?;
        let a = &self.initial;
        let snapshot = match &a.task {
            Some(SandboxTask::Save { id, .. }) => Some(id.as_str()),
            None => None,
            _ => return Err(failed()),
        };
        let file = {
            let guard = self.ctx.sandboxes.fenced.try_read().map_err(|_| failed())?;
            if *guard {
                return Err(failed());
            }
            sandbox::copy_source(
                &self.ctx.cfg.data_dir,
                &a.target.id,
                a.target.incarnation,
                a.state == SandboxState::Asleep,
                snapshot,
            )
            .await?
        };
        let size = file.metadata()?.len();
        let old = if let Some(object) = previous.objects.pop() {
            let bytes = self.client.get(object, blocks::limit(size)).await?;
            Some(Manifest::decode(&bytes, size)?)
        } else {
            None
        };
        let bucket = previous.bucket;
        let file = Arc::new(file);
        let mut scan = Scan::new(file.clone(), size, old);
        while !scan.done() {
            self.target()?;
            let changed;
            {
                let _reader = READERS.acquire().await.map_err(|_| failed())?;
                (scan, changed) = tokio::task::spawn_blocking(move || scan.batch())
                    .await
                    .map_err(|_| failed())??;
            }
            if changed.is_empty() {
                continue;
            }
            let count = changed.len();
            let reply = self
                .grants(Action::WriteBlocks { count }, Some(&bucket))
                .await?;
            if reply.objects.len() != count {
                return Err(failed());
            }
            let mut work = Vec::with_capacity(count);
            for (index, object) in changed.into_iter().zip(reply.objects) {
                let block = &mut scan.manifest.blocks[index];
                block.capability = object.capability.ok_or_else(failed)?;
                work.push((*block, object));
            }
            stream::iter(work)
                .map(|(block, object)| {
                    let client = self.client.clone();
                    let file = file.clone();
                    async move {
                        let _slot = STREAMS.acquire().await.map_err(|_| failed())?;
                        let bytes = tokio::task::spawn_blocking(move || block.read(&file, size))
                            .await
                            .map_err(|_| failed())??;
                        client.put(object, &bytes).await
                    }
                })
                .buffer_unordered(BATCH)
                .try_collect::<Vec<()>>()
                .await?;
        }
        let mut reply = self.grants(Action::WriteManifest, Some(&bucket)).await?;
        let generation = reply.generation.ok_or_else(failed)?;
        let read = reply.objects.pop().ok_or_else(failed)?;
        let write = reply.objects.pop().ok_or_else(failed)?;
        let bytes = scan.manifest.encode();
        self.client.put(write, &bytes).await?;
        if self.client.get(read, bytes.len()).await? != bytes {
            return Err(failed());
        }
        self.target()?;
        Ok(if snapshot.is_some() {
            SandboxReport::Saved {
                size,
                stored: true,
                generation: Some(generation),
                bucket: Some(bucket),
            }
        } else {
            SandboxReport::Copied {
                at: previous.at,
                generation,
                bucket,
            }
        })
    }
}

pub(super) async fn save(
    ctx: &MachineContext,
    view: &watch::Receiver<Assignment>,
    size: u64,
) -> SandboxReport {
    let transfer = async {
        let session = Session::new(ctx, view)?;
        session.copy().await
    };
    transfer.await.unwrap_or(SandboxReport::Saved {
        size,
        stored: false,
        bucket: None,
        generation: None,
    })
}

pub(super) async fn periodic(ctx: MachineContext, mut view: watch::Receiver<Assignment>) {
    loop {
        let row = view.borrow_and_update().clone();
        if view.has_changed().is_err() {
            return;
        }
        if !row.store
            || row.task.is_some()
            || row.evicting
            || !(row.state == SandboxState::Running
                || row.state == SandboxState::Asleep && row.copied_at.is_none())
        {
            if view.changed().await.is_err() {
                return;
            }
            continue;
        }
        let delay = row
            .copied_at
            .map_or(0, |t| t.saturating_add(PERIOD).saturating_sub(now_ms()));
        if delay > 0 {
            tokio::select! {
                _=sleep(Duration::from_millis(delay as u64))=>{},
                _=view.changed()=>continue,
            }
        }
        let mut retry = Duration::from_secs(10);
        if let Ok(session) = Session::new(&ctx, &view)
            && session.initial.target == row.target
        {
            let report = session.copy().await.unwrap_or(SandboxReport::CopyFailed);
            if let Ok(target) = session.target() {
                let message = Report { target, report };
                if matches!(
                    peer_call::<bool>(&ctx, SANDBOX_REPORT, &message).await,
                    Ok(true)
                ) {
                    retry = Duration::from_secs(30);
                }
            }
        }
        tokio::select! {
            _=sleep(retry)=>{},
            _=view.changed()=>{},
        }
    }
}

pub(super) async fn restore(
    ctx: &MachineContext,
    view: &watch::Receiver<Assignment>,
    max: u64,
) -> Result<Arc<File>> {
    let session = Session::new(ctx, view)?;
    let mut reply = session.grants(Action::ReadManifest, None).await?;
    let object = reply.objects.pop().ok_or_else(failed)?;
    let bytes = session.client.get(object, blocks::limit(max)).await?;
    let manifest = Manifest::decode(&bytes, max)?;
    let size = manifest.size;
    let file = Arc::new(sandbox::recovery_file(&ctx.cfg.data_dir)?);
    file.set_len(size)?;
    for batch in manifest.blocks.chunks(BATCH) {
        let blocks = batch.iter().map(|b| b.capability).collect();
        let objects = session
            .grants(Action::ReadBlocks { blocks }, Some(&reply.bucket))
            .await?
            .objects;
        if objects.len() != batch.len() {
            return Err(failed());
        }
        stream::iter(batch.iter().copied().zip(objects))
            .map(|(block, object)| {
                let client = session.client.clone();
                let file = file.clone();
                async move {
                    let _slot = STREAMS.acquire().await.map_err(|_| failed())?;
                    if object.capability != Some(block.capability) {
                        return Err(failed());
                    }
                    let bytes = client.get(object, block.len(size)).await?;
                    tokio::task::spawn_blocking(move || block.restore(&file, size, &bytes))
                        .await
                        .map_err(|_| failed())?
                }
            })
            .buffer_unordered(BATCH)
            .try_collect::<Vec<()>>()
            .await?;
    }
    session.target()?;
    Ok(file)
}
