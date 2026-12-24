//! Committed mount configuration and receipt authority for one job attempt.

use super::{StateReader, apply::Ctx, db};
use crate::types::*;
use crate::{Error, Result};
use rusqlite::{Connection, OptionalExtension, params};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

#[derive(Deserialize, Serialize)]
pub(crate) struct JobMounts {
    pub(crate) mounts: Vec<Mount>,
    pub(crate) volumes: BTreeMap<String, (VolumeBindingReceipt, Volume)>,
}

pub(super) fn configure(
    ctx: &Ctx<'_>,
    owner: MachineId,
    instance: &InstanceId,
    spec: &Job,
) -> Result<()> {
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
