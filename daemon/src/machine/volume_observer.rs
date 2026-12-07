//! Durable mount outcomes and recovery of a confirmed runtime removal.

use super::{MachineContext, reconciler::AllocKey, status};
use crate::local::LocalHandle;
use crate::types::*;
use crate::{Error, Result};
use rusqlite::{Connection, params};
use std::collections::{BTreeMap, BTreeSet};

pub(super) const LABEL: &str = "nca.volume_refs";
pub(crate) const JOB_RECEIPTS_VIEW_KEY: &str = "job_volume_receipts_v1";
const OUTBOX_LIMIT: usize = 16_384;

fn enabled(view: &View) -> bool {
    view.extra
        .get(status::VOLUME_RECEIPTS_VIEW_KEY)
        .and_then(serde_json::Value::as_bool)
        == Some(true)
}

pub(super) fn bindings(
    view: &View,
    alloc: &ViewAllocation,
) -> BTreeMap<String, VolumeBindingReceipt> {
    if !enabled(view)
        || alloc.job.is_some()
            && view
                .extra
                .get(JOB_RECEIPTS_VIEW_KEY)
                .and_then(serde_json::Value::as_bool)
                != Some(true)
    {
        return BTreeMap::new();
    }
    let record = &alloc.record;
    let key =
        status::volume_allocation_key(&record.instance, record.generation, record.allocated_at);
    view.extra
        .get(status::VOLUME_VERSIONS_KEY)
        .and_then(|versions| versions.get(&key))
        .and_then(|mounts| serde_json::from_value(mounts.clone()).ok())
        .unwrap_or_default()
}

fn receipt(
    key: &AllocKey,
    binding: VolumeBindingReceipt,
    container: Option<String>,
    effect: VolumeEffect,
) -> VolumeReceipt {
    VolumeReceipt {
        allocation: PodStartReceipt {
            instance: key.instance.clone(),
            generation: key.generation,
            allocated_at: key.allocated_at,
        },
        binding,
        container,
        effect,
    }
}

pub(super) fn failed(ctx: &MachineContext, key: &AllocKey, binding: &VolumeBindingReceipt) {
    let volumes = vec![receipt(key, binding.clone(), None, VolumeEffect::Failed)];
    if let Err(e) = enqueue(ctx, volumes) {
        tracing::warn!(error = %e, "could not record volume preparation failure");
    }
}

pub(super) fn pending(c: &Connection) -> Result<Vec<VolumeReceipt>> {
    let mut statement = c.prepare_cached("SELECT body FROM pending_volume_receipt")?;
    let mut rows = statement.query([])?;
    let mut results = Vec::new();
    while let Some(row) = rows.next()? {
        results.push(serde_json::from_str::<VolumeReceipt>(
            &row.get::<_, String>(0)?,
        )?);
    }
    Ok(results)
}

pub(super) fn acknowledge(local: &LocalHandle, receipts: &[VolumeReceipt]) -> Result<()> {
    if receipts.is_empty() {
        return Ok(());
    }
    let mut conn = local
        .conn
        .lock()
        .map_err(|_| Error::internal("local state lock poisoned"))?;
    let tx = conn.transaction()?;
    {
        let mut statement =
            tx.prepare_cached("DELETE FROM pending_volume_receipt WHERE body = ?1")?;
        for receipt in receipts {
            statement.execute([serde_json::to_string(receipt)?])?;
        }
    }
    tx.commit()?;
    Ok(())
}

fn persist_outbox(c: &Connection, receipts: &[VolumeReceipt]) -> Result<()> {
    let mut statement =
        c.prepare_cached("INSERT OR IGNORE INTO pending_volume_receipt (body) VALUES (?1)")?;
    for receipt in receipts {
        statement.execute([serde_json::to_string(receipt)?])?;
    }
    let pending = c.query_row("SELECT COUNT(*) FROM pending_volume_receipt", [], |row| {
        row.get::<_, i64>(0)
    })?;
    if usize::try_from(pending).unwrap_or(OUTBOX_LIMIT) > OUTBOX_LIMIT {
        return Err(Error::unavailable("volume receipt outbox is full"));
    }
    Ok(())
}

pub(super) fn persist(local: &LocalHandle, receipts: &[VolumeReceipt]) -> Result<()> {
    if receipts.is_empty() {
        return Ok(());
    }
    let mut conn = local
        .conn
        .lock()
        .map_err(|_| Error::internal("local state lock poisoned"))?;
    let tx = conn.transaction()?;
    persist_outbox(&tx, receipts)?;
    tx.commit()?;
    Ok(())
}

fn enqueue(ctx: &MachineContext, receipts: Vec<VolumeReceipt>) -> Result<()> {
    persist(&ctx.local, &receipts)?;
    ctx.status.volume_observations(receipts);
    Ok(())
}

#[derive(Default)]
pub(super) struct Observer {
    attached: BTreeMap<String, Vec<VolumeReceipt>>,
    closing: BTreeMap<String, Vec<VolumeReceipt>>,
}

impl Observer {
    pub(super) fn open(local: &LocalHandle) -> Result<Self> {
        let conn = local
            .conn
            .lock()
            .map_err(|_| Error::internal("local state lock poisoned"))?;
        let mut query = conn.prepare_cached("SELECT id, body FROM closing_volume_container")?;
        let mut rows = query.query([])?;
        let mut closing = BTreeMap::new();
        while let Some(row) = rows.next()? {
            closing.insert(
                row.get(0)?,
                serde_json::from_str(&row.get::<_, String>(1)?)?,
            );
        }
        Ok(Self {
            closing,
            ..Self::default()
        })
    }

    async fn observe_start(
        &mut self,
        ctx: &MachineContext,
        container: &ContainerStatus,
    ) -> Result<()> {
        if self.attached.contains_key(&container.id.0) || self.closing.contains_key(&container.id.0)
        {
            return Ok(());
        }
        let Some(key) = AllocKey::of_container(container) else {
            return Ok(());
        };
        let Some(raw) = container.labels.get(LABEL) else {
            return Ok(());
        };
        let refs: Vec<VolumeBindingReceipt> = serde_json::from_str(raw)?;
        if refs.is_empty() || !ctx.runtime.container_started(container).await? {
            return Ok(());
        }
        let receipts: Vec<_> = refs
            .into_iter()
            .map(|binding| {
                receipt(
                    &key,
                    binding,
                    Some(container.id.0.clone()),
                    VolumeEffect::Attached,
                )
            })
            .collect();
        enqueue(ctx, receipts.clone())?;
        self.attached.insert(container.id.0.clone(), receipts);
        Ok(())
    }

    pub(super) async fn reconcile(
        &mut self,
        ctx: &MachineContext,
        view: &View,
        observed: &[ContainerStatus],
    ) {
        if !enabled(view) && self.closing.is_empty() {
            return;
        }
        let live: BTreeSet<_> = observed
            .iter()
            .map(|container| container.id.0.as_str())
            .collect();
        let completed: Vec<_> = self
            .closing
            .keys()
            .filter(|id| !live.contains(id.as_str()))
            .cloned()
            .collect();
        for id in completed {
            self.removed(ctx, &id);
        }
        self.attached.retain(|id, _| live.contains(id.as_str()));
        for container in observed.iter().filter(|c| c.labels.contains_key(LABEL)) {
            if let Err(e) = self.observe_start(ctx, container).await {
                tracing::warn!(error = %e, "could not record mounted volume");
            }
        }
    }

    /// Record the closing intent before the first destructive runtime action.
    pub(super) async fn before_removal(
        &mut self,
        ctx: &MachineContext,
        container: &ContainerStatus,
    ) -> Result<()> {
        if self.closing.contains_key(&container.id.0) {
            return Ok(());
        }
        self.observe_start(ctx, container).await?;
        let Some(attached) = self.attached.get(&container.id.0) else {
            return Ok(());
        };
        let closing: Vec<_> = attached
            .iter()
            .cloned()
            .map(|mut receipt| {
                receipt.effect = VolumeEffect::Detached;
                receipt
            })
            .collect();
        let conn = ctx
            .local
            .conn
            .lock()
            .map_err(|_| Error::internal("local state lock poisoned"))?;
        conn.execute(
            "INSERT OR IGNORE INTO closing_volume_container (id, body) VALUES (?1, ?2)",
            params![container.id.0, serde_json::to_string(&closing)?],
        )?;
        self.closing.insert(container.id.0.clone(), closing);
        Ok(())
    }

    pub(super) fn removed(&mut self, ctx: &MachineContext, id: &str) {
        let Some(closing) = self.closing.get(id).cloned() else {
            return;
        };
        let result = (|| -> Result<()> {
            let mut conn = ctx
                .local
                .conn
                .lock()
                .map_err(|_| Error::internal("local state lock poisoned"))?;
            let tx = conn.transaction()?;
            persist_outbox(&tx, &closing)?;
            tx.execute("DELETE FROM closing_volume_container WHERE id = ?1", [id])?;
            tx.commit()?;
            Ok(())
        })();
        match result {
            Ok(()) => {
                self.closing.remove(id);
                self.attached.remove(id);
                ctx.status.volume_observations(closing);
            }
            Err(e) => tracing::warn!(error = %e, "could not finalize volume removal receipt"),
        }
    }
}
