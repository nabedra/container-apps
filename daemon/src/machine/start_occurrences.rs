//! Write-ahead evidence for restarting an existing container.

use super::{
    MachineContext,
    reconciler::{self, AllocKey},
};
use crate::local::LocalHandle;
use crate::types::*;
use crate::{Error, ErrorCode, Result};
use rusqlite::{Connection, OptionalExtension, params};
use std::collections::BTreeMap;
use std::future::Future;
use std::sync::MutexGuard;

const MAX_QUEUED: i64 = 16_384;

fn connection(local: &LocalHandle) -> Result<MutexGuard<'_, Connection>> {
    local
        .conn
        .lock()
        .map_err(|_| Error::internal("local state lock poisoned"))
}

pub(super) fn armed(c: &Connection) -> Result<BTreeMap<ContainerId, PodStartReceipt>> {
    let mut statement = c.prepare_cached("SELECT container, allocation FROM armed_pod_restart")?;
    let mut rows = statement.query([])?;
    let mut starts = BTreeMap::new();
    while let Some(row) = rows.next()? {
        starts.insert(
            ContainerId(row.get(0)?),
            serde_json::from_str(&row.get::<_, String>(1)?)?,
        );
    }
    Ok(starts)
}

pub(super) fn pending(c: &Connection) -> Result<Vec<PodRestartReceipt>> {
    let mut statement = c.prepare_cached("SELECT body FROM pending_pod_restart")?;
    let mut rows = statement.query([])?;
    let mut starts = Vec::new();
    while let Some(row) = rows.next()? {
        starts.push(serde_json::from_str(&row.get::<_, String>(0)?)?);
    }
    Ok(starts)
}

pub(super) fn acknowledge(local: &LocalHandle, receipts: &[PodRestartReceipt]) -> Result<()> {
    if receipts.is_empty() {
        return Ok(());
    }
    let mut conn = connection(local)?;
    let tx = conn.transaction()?;
    {
        let mut delete = tx.prepare_cached("DELETE FROM pending_pod_restart WHERE body = ?1")?;
        for receipt in receipts {
            delete.execute([serde_json::to_string(receipt)?])?;
        }
    }
    tx.commit()?;
    Ok(())
}

#[derive(Clone, Debug)]
struct Armed {
    allocation: PodStartReceipt,
    previous_start: i64,
}

fn load(local: &LocalHandle, id: &ContainerId) -> Result<Option<Armed>> {
    let conn = connection(local)?;
    let row: Option<(String, i64)> = conn
        .prepare_cached(
            "SELECT allocation, previous_start FROM armed_pod_restart WHERE container = ?1",
        )?
        .query_row([&id.0], |r| Ok((r.get(0)?, r.get(1)?)))
        .optional()?;
    row.map(|(allocation, previous_start)| {
        Ok(Armed {
            allocation: serde_json::from_str(&allocation)?,
            previous_start,
        })
    })
    .transpose()
}

fn arm(
    ctx: &MachineContext,
    id: &ContainerId,
    key: &PodStartReceipt,
    previous_start: i64,
) -> Result<()> {
    let mut conn = connection(&ctx.local)?;
    let tx = conn.transaction()?;
    let count: i64 = tx.query_row(
        "SELECT (SELECT COUNT(*) FROM armed_pod_restart) + (SELECT COUNT(*) FROM pending_pod_restart)",
        [], |row| row.get(0),
    )?;
    if count >= MAX_QUEUED {
        return Err(Error::unavailable("pod restart receipt outbox is full"));
    }
    tx.execute(
        "INSERT INTO armed_pod_restart (container, allocation, previous_start) VALUES (?1, ?2, ?3)",
        params![id.0, serde_json::to_string(key)?, previous_start],
    )?;
    tx.commit()?;
    drop(conn);
    ctx.status.arm_restart(id.clone(), key.clone());
    Ok(())
}

fn settle(
    ctx: &MachineContext,
    id: &ContainerId,
    receipt: Option<PodRestartReceipt>,
) -> Result<()> {
    let mut conn = connection(&ctx.local)?;
    let tx = conn.transaction()?;
    if let Some(receipt) = &receipt {
        tx.execute(
            "INSERT OR IGNORE INTO pending_pod_restart (body) VALUES (?1)",
            [serde_json::to_string(receipt)?],
        )?;
    }
    tx.execute(
        "DELETE FROM armed_pod_restart WHERE container = ?1",
        [&id.0],
    )?;
    tx.commit()?;
    drop(conn);
    ctx.status.settle_restart(id, receipt);
    Ok(())
}

fn startable<'a>(view: &'a View, key: &AllocKey) -> Option<&'a ViewAllocation> {
    reconciler::row(view, key).filter(|a| {
        a.record.state == AllocationState::Active && !super::view::expired(view, a, now_ms())
    })
}

fn eligible(ctx: &MachineContext, key: &AllocKey) -> bool {
    (ctx.view.current()).is_some_and(|view| startable(&view, key).is_some())
}

/// The only start of a container that was not just created. Docker would start it on this
/// machine's own disk if a volume it binds were not mounted.
async fn start_mounted(ctx: &MachineContext, key: &AllocKey, id: &ContainerId) -> Result<bool> {
    let Some(view) = ctx.view.current() else {
        return Ok(false);
    };
    let Some(alloc) = startable(&view, key) else {
        return Ok(false);
    };
    super::volumes::prepare(ctx, &view, alloc).await?;
    if !eligible(ctx, key) {
        return Ok(false);
    }
    ctx.runtime.start(id).await.map(|()| true)
}

async fn inspect(
    ctx: &MachineContext,
    id: &ContainerId,
    armed: &Armed,
) -> Result<Option<PodRestartReceipt>> {
    Ok(ctx
        .runtime
        .last_start_identity(id)
        .await?
        .filter(|&identity| identity != armed.previous_start)
        .map(|started_at_nanos| PodRestartReceipt {
            allocation: armed.allocation.clone(),
            container: id.clone(),
            started_at_nanos,
        }))
}

/// Starts a container that exists, with its volumes mounted. `false`: its allocation left.
///
/// A successful retry must first settle a known earlier physical start. The original intent
/// remains armed after an ambiguous error until inspection proves a new start or disappearance.
pub(super) async fn start_existing(
    ctx: &MachineContext,
    key: &AllocKey,
    id: &ContainerId,
    prepare: impl Future<Output = ()>,
) -> Result<bool> {
    if super::joblogs::is_job(&key.instance) {
        prepare.await;
        return start_mounted(ctx, key, id).await;
    }
    let Some(_guard) = ctx.status.lock_restart(id) else {
        return Ok(false);
    };
    let key_id = PodStartReceipt {
        instance: key.instance.clone(),
        generation: key.generation,
        allocated_at: key.allocated_at,
    };
    let mut previous = load(&ctx.local, id)?;
    if let Some(armed) = &previous {
        if armed.allocation != key_id {
            return Err(Error::conflict(
                "container restart journal belongs to another allocation",
            ));
        }
        if let Some(receipt) = inspect(ctx, id, armed).await? {
            settle(ctx, id, Some(receipt))?;
            previous = None;
        }
    }
    if !eligible(ctx, key) {
        return Ok(false);
    }
    if previous.is_none()
        && let Some(previous_start) = ctx.runtime.last_start_identity(id).await?
    {
        arm(ctx, id, &key_id, previous_start)?;
        previous = Some(Armed {
            allocation: key_id,
            previous_start,
        });
    }
    prepare.await;
    let result = start_mounted(ctx, key, id).await;
    if let Some(armed) = &previous {
        match inspect(ctx, id, armed).await {
            Ok(Some(receipt)) => settle(ctx, id, Some(receipt))?,
            Ok(None) if result.is_ok() => settle(ctx, id, None)?,
            Err(error) if error.code == ErrorCode::NotFound => settle(ctx, id, None)?,
            // A transport error may hide a completed runtime start. Retry observation.
            Ok(None) | Err(_) => {}
        }
    }
    result
}

/// Only inspect containers with an armed start. A pre-existing Ready container supplies no
/// evidence of a new start by itself. Read the runtime before any destructive cleanup runs.
pub(super) async fn recover(ctx: &MachineContext, containers: &[ContainerStatus]) -> Result<()> {
    for id in ctx.status.armed_restarts() {
        let Some(_guard) = ctx.status.lock_restart(&id) else {
            continue;
        };
        let Some(armed) = load(&ctx.local, &id)? else {
            continue;
        };
        if let Some(container) = containers.iter().find(|c| c.id == id) {
            let exact = AllocKey::of_container(container).is_some_and(|key| {
                key.instance == armed.allocation.instance
                    && key.generation == armed.allocation.generation
                    && key.allocated_at == armed.allocation.allocated_at
            });
            if !exact {
                settle(ctx, &id, None)?;
            } else if let Some(receipt) = inspect(ctx, &id, &armed).await? {
                settle(ctx, &id, Some(receipt))?;
            }
        } else {
            match ctx.runtime.last_start_identity(&id).await {
                Err(error) if error.code == ErrorCode::NotFound => settle(ctx, &id, None)?,
                _ => {}
            }
        }
    }
    Ok(())
}

/// Keep the engine from racing removal with a restart that can still produce evidence.
pub(super) async fn before_removal(
    ctx: &MachineContext,
    id: &ContainerId,
) -> Result<Option<super::status::RestartLock>> {
    let Some(guard) = ctx.status.lock_restart(id) else {
        return Ok(None);
    };
    if ctx.status.is_restart_armed(id)
        && let Some(armed) = load(&ctx.local, id)?
    {
        match inspect(ctx, id, &armed).await {
            Ok(Some(receipt)) => settle(ctx, id, Some(receipt))?,
            Err(error) if error.code == ErrorCode::NotFound => settle(ctx, id, None)?,
            Err(error) => return Err(error),
            Ok(None) => {}
        }
    }
    Ok(Some(guard))
}
