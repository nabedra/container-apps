//! Workload grants arrive on this machine's authenticated TLS session. The cached copy
//! is sealed with a per-installation key that never leaves local storage.

use super::MachineContext;
use crate::auth::DataKey;
use crate::state::secrets::{Assignment, WorkerSecrets};
use crate::types::{AllocationRecord, View, ViewAllocation};
use crate::{Error, Result};
use rusqlite::{OptionalExtension, params};

const CACHE_KEY: &str = "worker_secret_cache_key";

pub(crate) fn local_key(local: &crate::local::LocalHandle) -> Result<DataKey> {
    if let Some(key) = local.get(CACHE_KEY)? {
        return Ok(DataKey(
            key.try_into()
                .map_err(|_| Error::invalid("invalid local secret cache key"))?,
        ));
    }
    let key = DataKey::generate();
    local.put(CACHE_KEY, &key.0)?;
    Ok(key)
}

pub(crate) fn needs_delivery(view: &View, alloc: &ViewAllocation) -> bool {
    !alloc.app_secrets.is_empty()
        || !alloc.secret_versions.is_empty()
        || view.registries.iter().any(|registry| {
            registry.auth.is_some()
                && crate::scheduler::digest::image_uses_registry(&alloc.pod.image, &registry.url)
        })
}

pub(crate) async fn for_assignment(
    ctx: &MachineContext,
    allocation: &AllocationRecord,
) -> Result<WorkerSecrets> {
    let assignment = Assignment::from(allocation);
    let cache_key = ctx.secret_cache_key.clone();
    let local = ctx.local.clone();
    let record = assignment.clone();
    let cached = crate::probe::blocking(move || -> Result<Option<WorkerSecrets>> {
        let conn = local.conn.lock().map_err(|_| Error::internal("local.db lock poisoned"))?;
        let sealed = conn.prepare_cached(
            "SELECT ciphertext FROM worker_secret_cache WHERE instance = ?1 AND generation = ?2 AND allocated_at = ?3",
        )?.query_row(params![record.instance.to_string(), record.generation as i64, record.allocated_at as i64], |row| row.get::<_, Vec<u8>>(0)).optional()?;
        drop(conn);
        sealed.map(|bytes| serde_json::from_slice(&cache_key.open(&bytes)?).map_err(Error::from)).transpose()
    }).await.map_err(Error::internal)??;
    if let Some(cached) = cached {
        return Ok(cached);
    }

    let body = serde_json::to_value(&assignment)?;
    let mut last = Error::unavailable("no voter can issue the allocation's secrets");
    for addr in super::voters(ctx) {
        let client = super::peer_client(ctx, addr);
        let request = client.request::<WorkerSecrets>(
            "POST",
            crate::api::peer::ASSIGNMENT_SECRETS_PATH,
            Some(&body),
            &[],
        );
        match tokio::time::timeout(ctx.cfg.propose_timeout, request).await {
            Ok(Ok(secrets)) => {
                let ciphertext = ctx.secret_cache_key.seal(&serde_json::to_vec(&secrets)?)?;
                let local = ctx.local.clone();
                crate::probe::blocking(move || -> Result<()> {
                    let conn = local.conn.lock().map_err(|_| Error::internal("local.db lock poisoned"))?;
                    conn.execute(
                        "INSERT OR IGNORE INTO worker_secret_cache (instance, generation, allocated_at, ciphertext) VALUES (?1, ?2, ?3, ?4)",
                        params![assignment.instance.to_string(), assignment.generation as i64, assignment.allocated_at as i64, ciphertext],
                    )?;
                    Ok(())
                }).await.map_err(Error::internal)??;
                return Ok(secrets);
            }
            Ok(Err(e)) => last = e,
            Err(_) => last = Error::unavailable("assignment secret request timed out"),
        }
    }
    Err(last)
}
