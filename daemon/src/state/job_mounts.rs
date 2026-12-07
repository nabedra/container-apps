//! Committed mount configuration and receipt authority for one job attempt.

use super::{StateReader, apply::Ctx, db};
use crate::leader::{LeaderContext, LeaderTask};
use crate::types::*;
use crate::{Error, ErrorCode, Result};
use rusqlite::{Connection, OptionalExtension, params};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::time::Duration;

const FEATURE: &str = "job_volume_receipts";

#[derive(Deserialize, Serialize)]
pub(crate) struct JobMounts {
    pub(crate) mounts: Vec<Mount>,
    pub(crate) volumes: BTreeMap<String, (VolumeBindingReceipt, Volume)>,
}

pub(super) fn active(c: &Connection) -> Result<bool> {
    match db::meta_get(c, FEATURE)? {
        0 => Ok(false),
        1 => Ok(true),
        _ => Err(Error::unavailable(
            "unsupported job volume receipt protocol",
        )),
    }
}

pub(super) fn validate_snapshot(c: &Connection) -> Result<()> {
    let version = c.query_row(
        "SELECT COALESCE((SELECT value FROM snap.state_meta WHERE key = ?1), 0)",
        [FEATURE],
        |r| r.get::<_, i64>(0),
    )?;
    if !matches!(version, 0 | 1) || version == 0 && active(c)? {
        return Err(Error::unavailable(
            "incompatible snapshot job volume receipt protocol",
        ));
    }
    if version == 1
        && !c.query_row(
            "SELECT EXISTS(SELECT 1 FROM snap.sqlite_master
             WHERE type = 'table' AND name = 'job_mount_configuration')",
            [],
            |r| r.get::<_, bool>(0),
        )?
    {
        return Err(Error::unavailable(
            "snapshot lacks job mount configurations",
        ));
    }
    Ok(())
}

pub(super) fn activate(ctx: &Ctx<'_>, membership_idx: LogIndex) -> Response {
    if active(ctx.c)? {
        return Ok(Outcome::Ignored);
    }
    if ctx.membership_idx != Some(membership_idx) || !super::volume_receipts::active(ctx.c)? {
        return Err(Error::conflict(
            "job volume activation prerequisites changed",
        ));
    }
    db::meta_set(ctx.c, FEATURE, 1)?;
    Ok(Outcome::Done)
}

pub(super) fn configure(
    ctx: &Ctx<'_>,
    owner: MachineId,
    instance: &InstanceId,
    spec: &Job,
) -> Result<()> {
    if !active(ctx.c)? {
        return Ok(());
    }
    let mut volumes = BTreeMap::new();
    for mount in &spec.mounts {
        if volumes.contains_key(&mount.volume) {
            continue;
        }
        let row = match db::get_resource(ctx.c, Kind::Volume, &instance.app, &mount.volume)? {
            Some(row) => Some(row),
            None => db::get_resource(ctx.c, Kind::Volume, "", &mount.volume)?,
        };
        let Some(row) = row else { continue };
        let volume: Volume = db::typed(&row)?;
        if row.app.is_none() && volume.app.as_ref().is_some_and(|app| app != &instance.app) {
            continue;
        }
        volumes.insert(
            mount.volume.clone(),
            (
                VolumeBindingReceipt {
                    resource_app: row.app.unwrap_or_default(),
                    volume: mount.volume.clone(),
                    version: row.version,
                },
                volume,
            ),
        );
    }
    let configuration = JobMounts {
        mounts: spec.mounts.clone(),
        volumes,
    };
    ctx.c.prepare_cached(
        "INSERT INTO job_mount_configuration (machine, instance, generation, allocated_at, spec)
         VALUES (?1, ?2, ?3, ?4, ?5)",
    )?.execute(params![
        owner.to_string(), instance.to_string(), i64::from(instance.ordinal),
        db::i(ctx.idx), serde_json::to_string(&configuration)?,
    ])?;
    Ok(())
}

fn configuration(
    c: &Connection,
    owner: MachineId,
    instance: &InstanceId,
    generation: u64,
    allocated_at: LogIndex,
) -> Result<Option<JobMounts>> {
    let spec: Option<String> = c
        .prepare_cached(
            "SELECT spec FROM job_mount_configuration
         WHERE machine = ?1 AND instance = ?2 AND generation = ?3 AND allocated_at = ?4",
        )?
        .query_row(
            params![
                owner.to_string(),
                instance.to_string(),
                db::i(generation),
                db::i(allocated_at)
            ],
            |r| r.get(0),
        )
        .optional()?;
    spec.map(|spec| serde_json::from_str(&spec).map_err(Error::internal))
        .transpose()
}

pub(super) fn accepts(c: &Connection, owner: MachineId, receipt: &VolumeReceipt) -> Result<bool> {
    let alloc = &receipt.allocation;
    let binding = &receipt.binding;
    Ok(alloc.generation == u64::from(alloc.instance.ordinal)
        && configuration(
            c,
            owner,
            &alloc.instance,
            alloc.generation,
            alloc.allocated_at,
        )?
        .and_then(|mounts| {
            mounts
                .volumes
                .get(&binding.volume)
                .map(|(grant, _)| grant == binding)
        }) == Some(true))
}

impl StateReader {
    pub(crate) fn job_mounts(&self, allocation: &AllocationRecord) -> Result<Option<JobMounts>> {
        self.read(|c| {
            configuration(
                c,
                allocation.machine,
                &allocation.instance,
                allocation.generation,
                allocation.allocated_at,
            )
        })
    }
}

pub(crate) struct ActivationTask;

#[async_trait::async_trait]
impl LeaderTask for ActivationTask {
    fn name(&self) -> &'static str {
        "job-volume-receipt-activation"
    }

    fn interval(&self, _cfg: &crate::NodeConfig) -> Duration {
        Duration::from_secs(3)
    }

    async fn tick(&mut self, ctx: &LeaderContext) -> Result<()> {
        if ctx.raft.job_volume_receipts_active() || !ctx.raft.volume_receipts_active() {
            return Ok(());
        }
        let Some(membership_idx) = ctx.raft.membership_index() else {
            return Ok(());
        };
        match ctx
            .propose(Command::ActivateJobVolumeReceipts { membership_idx })
            .await
        {
            Ok(Ok(_)) => Ok(()),
            Ok(Err(e)) | Err(e)
                if matches!(e.code, ErrorCode::Conflict | ErrorCode::Unavailable) =>
            {
                tracing::debug!(error = %e, "job volume receipt activation deferred");
                Ok(())
            }
            Ok(Err(e)) | Err(e) => Err(e),
        }
    }
}
