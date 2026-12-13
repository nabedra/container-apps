//! Workload grants arrive on this machine's authenticated TLS session. The cached copy
//! is sealed with a per-installation key that never leaves local storage.

use super::MachineContext;
use crate::auth::DataKey;
use crate::state::secrets::{Assignment, WorkerSecrets};
use crate::types::{AllocationRecord, AllocationState, ImageAuth, View, ViewAllocation};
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

/// Whether a voter must hand this allocation secrets: its own, or the login its image is
/// pulled with (`login`, or an ECR login signed with keys). A role login is made locally.
pub(crate) fn needs_delivery(alloc: &ViewAllocation) -> bool {
    !alloc.app_secrets.is_empty()
        || !alloc.secret_versions.is_empty()
        || matches!(
            alloc.image_auth,
            Some(ImageAuth::Login | ImageAuth::AwsKeys)
        )
}

/// Drops the sealed copy of one allocation's secrets, so the next [`for_assignment`] asks a
/// voter again (the registry refused the login it held).
pub(crate) async fn forget(ctx: &MachineContext, allocation: &AllocationRecord) -> Result<()> {
    let record = Assignment::from(allocation);
    let local = ctx.local.clone();
    crate::probe::blocking(move || -> Result<()> {
        let conn = local.conn.lock().map_err(|_| Error::internal("local.db lock poisoned"))?;
        conn.execute(
            "DELETE FROM worker_secret_cache WHERE instance = ?1 AND generation = ?2 AND allocated_at = ?3",
            params![record.instance.to_string(), record.generation as i64, record.allocated_at as i64],
        )?;
        Ok(())
    })
    .await
    .map_err(Error::internal)?
}

/// Remove the sealed copy together with the view that authorized it. Avoid parsing
/// the serialized view (potentially containing large literal files) in SQLite.
pub(super) fn prune(conn: &rusqlite::Connection, view: &View) -> Result<()> {
    let mut query =
        conn.prepare_cached("SELECT instance, generation, allocated_at FROM worker_secret_cache")?;
    let mut cached = query
        .query_map([], |r| {
            Ok((
                r.get::<_, String>(0)?,
                r.get::<_, i64>(1)?,
                r.get::<_, i64>(2)?,
            ))
        })?
        .collect::<rusqlite::Result<std::collections::BTreeSet<_>>>()?;
    for allocation in &view.allocations {
        if cached.is_empty() {
            return Ok(());
        }
        let rec = &allocation.record;
        if rec.state == AllocationState::Active {
            cached.remove(&(
                rec.instance.to_string(),
                rec.generation as i64,
                rec.allocated_at as i64,
            ));
        }
    }
    for (instance, generation, allocated_at) in cached {
        conn.execute(
            "DELETE FROM worker_secret_cache WHERE instance = ?1 AND generation = ?2 AND allocated_at = ?3",
            params![instance, generation, allocated_at],
        )?;
    }
    Ok(())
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
                let cache = ctx.view.clone();
                crate::probe::blocking(move || -> Result<()> {
                    let conn = local.conn.lock().map_err(|_| Error::internal("local.db lock poisoned"))?;
                    // A release may have committed while the voter request was in flight.
                    let Some(view) = cache.current().filter(|v| v.allocations.iter().any(|a|
                        a.record.state == AllocationState::Active && Assignment::from(&a.record) == assignment
                    )) else { return Ok(()) };
                    conn.execute(
                        "INSERT OR IGNORE INTO worker_secret_cache (instance, generation, allocated_at, ciphertext)
                            SELECT ?1, ?2, ?3, ?4 FROM view WHERE id = 1 AND cursor = ?5",
                        params![assignment.instance.to_string(), assignment.generation as i64, assignment.allocated_at as i64, ciphertext, view.cursor as i64],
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
