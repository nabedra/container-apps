//! Committed facts about a volume mounted by one exact container and allocation.

use super::{apply::Ctx, db};
use crate::error::{Error, ErrorCode, Result};
use crate::leader::{LeaderContext, LeaderTask};
use crate::types::*;
use rusqlite::{Connection, OptionalExtension, params};
use std::time::Duration;

pub(super) fn active(c: &Connection) -> Result<bool> {
    match db::meta_get(c, "volume_receipts")? {
        0 => Ok(false),
        1 => Ok(true),
        _ => Err(Error::unavailable("unsupported volume receipt protocol")),
    }
}

pub(super) fn validate_snapshot(c: &Connection) -> Result<()> {
    let version = c.query_row(
        "SELECT COALESCE((SELECT value FROM snap.state_meta WHERE key = 'volume_receipts'), 0)",
        [],
        |r| r.get::<_, i64>(0),
    )?;
    if !matches!(version, 0 | 1) || version == 0 && active(c)? {
        return Err(Error::unavailable(
            "incompatible snapshot volume receipt protocol",
        ));
    }
    if version == 1
        && !c.query_row(
            "SELECT EXISTS(SELECT 1 FROM snap.sqlite_master
             WHERE type = 'table' AND name = 'observed_volume')",
            [],
            |r| r.get::<_, bool>(0),
        )?
    {
        return Err(Error::unavailable("snapshot lacks volume receipts"));
    }
    Ok(())
}

pub(super) fn activate(ctx: &Ctx<'_>, membership_idx: LogIndex) -> Response {
    if active(ctx.c)? {
        return Ok(Outcome::Ignored);
    }
    if ctx.membership_idx != Some(membership_idx) {
        return Err(Error::conflict("Raft membership changed before activation"));
    }
    db::meta_set(ctx.c, "volume_receipts", 1)?;
    Ok(Outcome::Done)
}

pub(super) fn record(ctx: &Ctx<'_>, machine: MachineId, receipt: &VolumeReceipt) -> Response {
    if !active(ctx.c)? {
        return Err(Error::unavailable("volume receipts are inactive"));
    }
    let alloc = &receipt.allocation;
    let binding = &receipt.binding;
    let Some(owner) = db::get_machine(ctx.c, machine)? else {
        return Ok(Outcome::Ignored);
    };
    if !owner.joined
        || !binding.resource_app.is_empty() && binding.resource_app != alloc.instance.app
    {
        return Ok(Outcome::Ignored);
    }
    let (Ok(generation), Ok(allocated_at), Ok(version)) = (
        i64::try_from(alloc.generation),
        i64::try_from(alloc.allocated_at),
        i64::try_from(binding.version),
    ) else {
        return Ok(Outcome::Ignored);
    };
    let container = receipt.container.as_deref().unwrap_or("");
    if container.len() > 128 || (container.is_empty() != (receipt.effect == VolumeEffect::Failed)) {
        return Ok(Outcome::Ignored);
    }
    let row = db::get_alloc(ctx.c, &alloc.instance, alloc.generation)?
        .filter(|a| a.machine == machine && a.allocated_at == alloc.allocated_at);
    let job = alloc.instance.pod.contains('.');
    if job
        && (!super::job_mounts::active(ctx.c)?
            || !super::job_mounts::accepts(ctx.c, machine, receipt)?)
    {
        return Ok(Outcome::Ignored);
    }
    let machine = machine.to_string();
    let instance = alloc.instance.to_string();
    let keys = params![
        machine,
        instance,
        generation,
        allocated_at,
        binding.resource_app,
        binding.volume,
        version,
        container
    ];
    let event = match receipt.effect {
        VolumeEffect::Detached => {
            let stopping = row.is_some_and(|a| a.state == AllocationState::Stopping);
            let retired: Option<Option<i64>> = ctx.c.query_row(
                "SELECT retired_at FROM observed_volume
                 WHERE machine = ?1 AND instance = ?2 AND generation = ?3 AND allocated_at = ?4
                 AND resource_app = ?5 AND volume = ?6 AND version = ?7 AND container = ?8 AND effect = 'attached'",
                keys, |r| r.get(0),
            ).optional()?;
            if retired.is_none_or(|at| at.is_none() && !stopping) {
                return Ok(Outcome::Ignored);
            }
            if stopping || job {
                ctx.c.execute(
                    "UPDATE observed_volume SET effect = 'detached'
                     WHERE machine = ?1 AND instance = ?2 AND generation = ?3
                     AND allocated_at = ?4 AND resource_app = ?5 AND volume = ?6 AND version = ?7
                     AND container = ?8 AND effect = 'attached'",
                    keys,
                )?;
            } else {
                ctx.c.execute(
                    "DELETE FROM observed_volume WHERE machine = ?1 AND instance = ?2 AND generation = ?3
                     AND allocated_at = ?4 AND resource_app = ?5 AND volume = ?6 AND version = ?7
                     AND container = ?8 AND effect = 'attached'", keys,
                )?;
            }
            event_type::VOLUME_DETACHED
        }
        VolumeEffect::Attached | VolumeEffect::Failed => {
            if !job
                && !row.as_ref().is_some_and(|a| {
                    a.state == AllocationState::Active || receipt.effect == VolumeEffect::Attached
                })
            {
                return Ok(Outcome::Ignored);
            }
            if !job && !current_pod_binding(ctx.c, alloc, binding)? {
                return Ok(Outcome::Ignored);
            }
            let (effect, event) = if receipt.effect == VolumeEffect::Attached {
                ("attached", event_type::VOLUME_ATTACHED)
            } else {
                ("failed", event_type::VOLUME_FAILED)
            };
            let changed = ctx.c.execute(
                "INSERT OR IGNORE INTO observed_volume (machine, instance, generation, allocated_at,
                    resource_app, volume, version, container, effect, retired_at)
                 SELECT ?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10
                 WHERE NOT EXISTS (SELECT 1 FROM observed_volume WHERE machine = ?1 AND instance = ?2
                    AND generation = ?3 AND allocated_at = ?4 AND resource_app = ?5 AND volume = ?6
                    AND version = ?7 AND container = ?8 AND effect = 'detached')",
                params![machine, instance, generation, allocated_at, binding.resource_app,
                    binding.volume, version, container, effect,
                    (job && row.is_none()).then(|| db::i(ctx.idx))],
            )?;
            if changed == 0 {
                return Ok(Outcome::Ignored);
            }
            event
        }
    };
    ctx.event(
        event,
        serde_json::json!({
            "app": alloc.instance.app, "volume": binding.volume, "instance": instance,
            "machine": machine, "generation": alloc.generation,
        }),
    )?;
    Ok(Outcome::Done)
}

fn current_pod_binding(
    c: &Connection,
    alloc: &PodStartReceipt,
    binding: &VolumeBindingReceipt,
) -> Result<bool> {
    let current = db::get_typed::<Pod>(c, Kind::Pod, &alloc.instance.app, &alloc.instance.pod)?;
    if !current.is_some_and(|(pod, generation)| {
        generation == alloc.generation && pod.mounts.iter().any(|m| m.volume == binding.volume)
    }) {
        return Ok(false);
    }
    let resource = match db::get_resource(c, Kind::Volume, &alloc.instance.app, &binding.volume)? {
        Some(row) => Some(row),
        None => db::get_resource(c, Kind::Volume, "", &binding.volume)?,
    };
    Ok(resource.is_some_and(|row| {
        row.version == binding.version && row.app.as_deref().unwrap_or("") == binding.resource_app
    }))
}

pub(super) fn retire(ctx: &Ctx<'_>, allocation: &AllocationRecord) -> Result<()> {
    if !active(ctx.c)? {
        return Ok(());
    }
    let machine = allocation.machine.to_string();
    let instance = allocation.instance.to_string();
    let at = db::i(allocation.allocated_at);
    ctx.c
        .prepare_cached(
            "UPDATE observed_volume SET retired_at = ?4
         WHERE machine = ?1 AND instance = ?2 AND allocated_at = ?3 AND effect = 'attached'",
        )?
        .execute(params![machine, instance, at, db::i(ctx.idx)])?;
    // A retired job attempt may still deliver its armed receipt after its terminal status.
    // Keep settled markers with its mount configuration so retry cannot reopen it.
    if !allocation.instance.pod.contains('.') {
        ctx.c.prepare_cached(
            "DELETE FROM observed_volume
             WHERE machine = ?1 AND instance = ?2 AND allocated_at = ?3 AND effect IN ('failed', 'detached')",
        )?.execute(params![machine, instance, at])?;
    }
    Ok(())
}

pub(crate) struct ActivationTask;

#[async_trait::async_trait]
impl LeaderTask for ActivationTask {
    fn name(&self) -> &'static str {
        "volume-receipt-activation"
    }

    fn interval(&self, _cfg: &crate::NodeConfig) -> Duration {
        Duration::from_secs(3)
    }

    async fn tick(&mut self, ctx: &LeaderContext) -> Result<()> {
        if ctx.raft.volume_receipts_active() {
            return Ok(());
        }
        let Some(membership_idx) = ctx.raft.membership_index() else {
            return Ok(());
        };
        match ctx
            .propose(Command::ActivateVolumeReceipts { membership_idx })
            .await
        {
            Ok(Ok(_)) => Ok(()),
            Ok(Err(e)) | Err(e)
                if matches!(e.code, ErrorCode::Conflict | ErrorCode::Unavailable) =>
            {
                tracing::debug!(error = %e, "volume receipt activation deferred");
                Ok(())
            }
            Ok(Err(e)) | Err(e) => Err(e),
        }
    }
}
