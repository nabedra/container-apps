//! (1.2.1) The keys of the stored certificates this ingress machine serves.
//!
//! The view carries each selected certificate's chain; the key comes from a voter over
//! [`KEYS_PATH`], the way assignment secrets do ([`super::secrets`]), and is cached in
//! `local.db` sealed with the machine's `secret_cache_key`, so a restart with no reachable
//! voter still serves it. A key never appears in a log line, an error or a `Debug` output.

use super::MachineContext;
use crate::proxy::LoadedCertificate;
use crate::state::automatic::{Delivered, MAX_REQUEST, VIEW_KEY, ViewAutomatic};
use crate::types::{ResolvedRoute, View, ViewCertificate};
use crate::{Error, Result};
use rusqlite::params;
use std::collections::{BTreeMap, BTreeSet};
use std::sync::{Arc, Mutex, MutexGuard};

/// Answered by a voter with `{"keys": {"<id>": "<PKCS#8 PEM>"}}` for `{"ids": [...]}`.
pub(crate) const KEYS_PATH: &str = "/peer/v1/ingress-certificate-keys";

/// What the feed remembers between passes: the IDs whose key was missing, so each is
/// reported once until it arrives.
#[derive(Default)]
pub(crate) struct KeyState {
    missing: BTreeSet<String>,
}

// ───────────────────────────── 1.2.6 automatic certificates ─────────────────────────────

/// What the ID of an automatic certificate starts with in a route and in what the proxy loads, so
/// that it is told from an uploaded one: Caddy gets its own certificates and wants none of these.
const AUTOMATIC: &str = "auto-";

pub(crate) fn is_automatic(id: &str) -> bool {
    id.starts_with(AUTOMATIC)
}

/// The automatic domains of a view, by name.
pub(crate) fn automatic_of(view: &View) -> ViewAutomatic {
    view.extra
        .get(VIEW_KEY)
        .and_then(|v| serde_json::from_value(v.clone()).ok())
        .unwrap_or_default()
}

/// The certificate of `domain` as a route names it.
pub(crate) fn automatic_id(automatic: &ViewAutomatic, domain: &str) -> Option<String> {
    let id = automatic.domains.get(domain)?.id.as_deref()?;
    Some(format!("{AUTOMATIC}{id}"))
}

/// What the ingress of this machine answers the authority: what it is about to load, and what it
/// has loaded.
#[derive(Clone, Default)]
pub struct Answering(Arc<Mutex<(Arc<ViewAutomatic>, Arc<ViewAutomatic>)>>);

impl Answering {
    fn lock(&self) -> MutexGuard<'_, (Arc<ViewAutomatic>, Arc<ViewAutomatic>)> {
        self.0.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// The proxy has loaded what it was given last.
    pub(crate) fn loaded(&self) {
        let mut both = self.lock();
        both.1 = both.0.clone();
    }

    /// Whether the authority gets the right answer here for `domain`: on port 80, or with `token`
    /// on port 443.
    pub(crate) fn answers(&self, domain: &str, token: Option<&str>) -> bool {
        let loaded = self.lock().1.clone();
        !loaded.fingerprint.is_empty()
            && loaded
                .domains
                .get(domain)
                .is_some_and(|d| !d.internal && (token.is_none() || d.token.as_deref() == token))
    }
}

/// Every certificate `routes` need: the uploaded ones ([`loaded`]) and the automatic ones, chain
/// and key from the cache or a voter.
pub(crate) async fn all_loaded(
    ctx: &MachineContext,
    view: &View,
    routes: &[ResolvedRoute],
    fetch: Option<&mut KeyState>,
) -> Vec<LoadedCertificate> {
    let online = fetch.is_some();
    let mut certificates = loaded(ctx, view, routes, fetch).await;
    ctx.automatic.lock().0 = Arc::new(automatic_of(view));
    let wanted: BTreeSet<String> = routes
        .iter()
        .filter_map(|r| r.certificate.as_deref()?.strip_prefix(AUTOMATIC))
        .map(str::to_string)
        .collect();
    let mut have = match cached_automatic(ctx, wanted.clone(), online).await {
        Ok(have) => have,
        Err(e) => {
            tracing::warn!(error = %e, "cannot read the cached automatic certificates");
            BTreeMap::new()
        }
    };
    let missing: Vec<String> = wanted
        .iter()
        .filter(|id| !have.contains_key(*id))
        .cloned()
        .collect();
    if online {
        // Without one its domain loads all the same, with the certificate it had; the next pass
        // tries again.
        for ids in missing.chunks(MAX_REQUEST) {
            match fetch_automatic(ctx, ids).await {
                Ok(fetched) => {
                    if let Err(e) = store_automatic(ctx, &fetched).await {
                        tracing::warn!(error = %e, "cannot cache automatic certificates");
                    }
                    have.extend(fetched);
                }
                Err(e) => {
                    tracing::debug!(error = %e, "cannot fetch automatic certificates");
                    break;
                }
            }
        }
    }
    certificates.extend(have.into_iter().map(|(id, d)| LoadedCertificate {
        id: format!("{AUTOMATIC}{id}"),
        chain_pem: d.chain,
        key_pem: d.key,
    }));
    certificates
}

/// The cached ones of `ids`; with `prune`, the others are deleted.
async fn cached_automatic(
    ctx: &MachineContext,
    ids: BTreeSet<String>,
    prune: bool,
) -> Result<BTreeMap<String, Delivered>> {
    let local = ctx.local.clone();
    let cache_key = ctx.secret_cache_key.clone();
    crate::probe::blocking(move || -> Result<BTreeMap<String, Delivered>> {
        let conn = local
            .conn
            .lock()
            .map_err(|_| Error::internal("local.db lock poisoned"))?;
        let mut out = BTreeMap::new();
        let mut gone = Vec::new();
        {
            let mut all = conn.prepare_cached("SELECT id, ciphertext FROM ingress_certificate")?;
            let mut rows = all.query([])?;
            while let Some(row) = rows.next()? {
                let id: String = row.get(0)?;
                if !ids.contains(&id) {
                    gone.push(id);
                    continue;
                }
                let sealed: Vec<u8> = row.get(1)?;
                // A row sealed with an earlier cache key does not open: fetched again.
                if let Some(delivered) = cache_key
                    .open(&sealed)
                    .ok()
                    .and_then(|plain| serde_json::from_slice(&plain).ok())
                {
                    out.insert(id, delivered);
                }
            }
        }
        if prune {
            for id in gone {
                conn.execute("DELETE FROM ingress_certificate WHERE id = ?1", params![id])?;
            }
        }
        Ok(out)
    })
    .await
    .map_err(Error::internal)?
}

async fn store_automatic(
    ctx: &MachineContext,
    certificates: &BTreeMap<String, Delivered>,
) -> Result<()> {
    let mut sealed = Vec::with_capacity(certificates.len());
    for (id, delivered) in certificates {
        let plain = serde_json::to_vec(delivered)?;
        sealed.push((id.clone(), ctx.secret_cache_key.seal(&plain)?));
    }
    let local = ctx.local.clone();
    crate::probe::blocking(move || -> Result<()> {
        let mut conn = local
            .conn
            .lock()
            .map_err(|_| Error::internal("local.db lock poisoned"))?;
        let tx = conn.transaction()?;
        for (id, ciphertext) in sealed {
            tx.execute(
                "INSERT OR REPLACE INTO ingress_certificate (id, ciphertext) VALUES (?1, ?2)",
                params![id, ciphertext],
            )?;
        }
        Ok(tx.commit()?)
    })
    .await
    .map_err(Error::internal)?
}

/// The certificates `ids` from a voter; those that are not current any more are left out.
async fn fetch_automatic(
    ctx: &MachineContext,
    ids: &[String],
) -> Result<BTreeMap<String, Delivered>> {
    let body = serde_json::json!({ "ids": ids });
    let mut last = Error::unavailable("no voter can deliver automatic certificates");
    for addr in super::voters(ctx) {
        let client = super::peer_client(ctx, addr);
        // Decoded as a plain JSON value: a typed decode error could quote a key.
        let path = crate::api::peer::AUTOMATIC_CERTIFICATES_PATH;
        let request = client.request::<serde_json::Value>("POST", path, Some(&body), &[]);
        match tokio::time::timeout(ctx.cfg.propose_timeout, request).await {
            Ok(Ok(mut answer)) => {
                return answer
                    .get_mut("certificates")
                    .map(serde_json::Value::take)
                    .and_then(|v| serde_json::from_value(v).ok())
                    .ok_or_else(|| {
                        Error::unavailable(format!("POST {path}: the answer holds no certificates"))
                    });
            }
            Ok(Err(e)) => last = e,
            Err(_) => last = Error::unavailable("automatic certificate request timed out"),
        }
    }
    Err(last)
}

/// The stored certificates `routes` use, with their keys: the chain from the view, the key
/// from the cache or, when `fetch` is given, from a voter (then cached, and the cached keys of
/// certificates that left the view are deleted). A certificate whose key cannot be had yet is
/// left out: its routes load without it, and the next pass tries again.
pub(crate) async fn loaded(
    ctx: &MachineContext,
    view: &View,
    routes: &[ResolvedRoute],
    fetch: Option<&mut KeyState>,
) -> Vec<LoadedCertificate> {
    let used: BTreeSet<&str> = routes
        .iter()
        .filter_map(|r| r.certificate.as_deref())
        .collect();
    let wanted: BTreeMap<String, &ViewCertificate> = view
        .certificates
        .iter()
        .filter(|c| used.contains(c.id.as_str()))
        .map(|c| (c.id.clone(), c))
        .collect();
    let in_view: Vec<String> = view.certificates.iter().map(|c| c.id.clone()).collect();
    let prune = fetch.is_some();
    let mut keys = match cached(ctx, wanted.keys().cloned().collect(), in_view, prune).await {
        Ok(keys) => keys,
        Err(e) => {
            tracing::warn!(error = %e, "cannot read the cached keys of stored certificates");
            BTreeMap::new()
        }
    };
    if let Some(state) = fetch {
        let missing: Vec<String> = wanted
            .keys()
            .filter(|id| !keys.contains_key(*id))
            .cloned()
            .collect();
        if !missing.is_empty() {
            match fetch_keys(ctx, &missing).await {
                Ok(fetched) => {
                    if let Err(e) = store(ctx, &fetched).await {
                        tracing::warn!(error = %e, "cannot cache the keys of stored certificates");
                    }
                    keys.extend(fetched);
                }
                Err(e) => {
                    tracing::debug!(error = %e, "cannot fetch the keys of stored certificates")
                }
            }
        }
        state.missing.retain(|id| wanted.contains_key(id));
        for id in wanted.keys() {
            if keys.contains_key(id) {
                state.missing.remove(id);
            } else if state.missing.insert(id.clone()) {
                tracing::warn!(certificate = %id, "the key of a stored certificate is not available yet; its routes load without it until it is");
            }
        }
    }
    wanted
        .into_iter()
        .filter_map(|(id, cert)| {
            let key_pem = keys.remove(&id)?;
            Some(LoadedCertificate {
                id,
                chain_pem: cert.chain.clone(),
                key_pem,
            })
        })
        .collect()
}

/// The cached keys of `ids` that open; with `prune`, first deletes the rows of IDs not in
/// `in_view`.
async fn cached(
    ctx: &MachineContext,
    ids: Vec<String>,
    in_view: Vec<String>,
    prune: bool,
) -> Result<BTreeMap<String, String>> {
    let local = ctx.local.clone();
    let cache_key = ctx.secret_cache_key.clone();
    crate::probe::blocking(move || -> Result<BTreeMap<String, String>> {
        let conn = local
            .conn
            .lock()
            .map_err(|_| Error::internal("local.db lock poisoned"))?;
        if prune {
            let stored: Vec<String> = conn
                .prepare_cached("SELECT id FROM ingress_certificate_key")?
                .query_map([], |r| r.get::<_, String>(0))?
                .collect::<rusqlite::Result<_>>()?;
            for id in stored.iter().filter(|id| !in_view.contains(id)) {
                conn.execute(
                    "DELETE FROM ingress_certificate_key WHERE id = ?1",
                    params![id],
                )?;
            }
        }
        let mut out = BTreeMap::new();
        let mut query =
            conn.prepare_cached("SELECT ciphertext FROM ingress_certificate_key WHERE id = ?1")?;
        for id in ids {
            let mut rows = query.query(params![id])?;
            let Some(row) = rows.next()? else { continue };
            let sealed: Vec<u8> = row.get(0)?;
            // A row sealed with an earlier cache key does not open: fetched again.
            if let Some(key) = cache_key
                .open(&sealed)
                .ok()
                .and_then(|plain| String::from_utf8(plain).ok())
            {
                out.insert(id, key);
            }
        }
        Ok(out)
    })
    .await
    .map_err(Error::internal)?
}

/// Seals and caches `keys`.
async fn store(ctx: &MachineContext, keys: &BTreeMap<String, String>) -> Result<()> {
    let mut sealed = Vec::with_capacity(keys.len());
    for (id, key) in keys {
        sealed.push((id.clone(), ctx.secret_cache_key.seal(key.as_bytes())?));
    }
    let local = ctx.local.clone();
    crate::probe::blocking(move || -> Result<()> {
        let conn = local
            .conn
            .lock()
            .map_err(|_| Error::internal("local.db lock poisoned"))?;
        for (id, ciphertext) in sealed {
            conn.execute(
                "INSERT OR REPLACE INTO ingress_certificate_key (id, ciphertext) VALUES (?1, ?2)",
                params![id, ciphertext],
            )?;
        }
        Ok(())
    })
    .await
    .map_err(Error::internal)?
}

/// Asks the voters for the keys of `ids`, all at once, then (when that fails and there are
/// several) one at a time, so one certificate a voter refuses does not hold back the others.
/// A voter that is itself this machine answers like any other.
async fn fetch_keys(ctx: &MachineContext, ids: &[String]) -> Result<BTreeMap<String, String>> {
    let all = tokio::time::timeout(ctx.cfg.propose_timeout * 2, async {
        match ask_voters(ctx, ids).await {
            Ok(keys) => Ok(keys),
            Err(e) if ids.len() < 2 => Err(e),
            Err(_) => {
                let mut keys = BTreeMap::new();
                let mut last = None;
                for id in ids {
                    match ask_voters(ctx, std::slice::from_ref(id)).await {
                        Ok(k) => keys.extend(k),
                        Err(e) => last = Some(e),
                    }
                }
                match last {
                    Some(e) if keys.is_empty() => Err(e),
                    _ => Ok(keys),
                }
            }
        }
    });
    all.await
        .map_err(|_| Error::unavailable("ingress certificate key request timed out"))?
}

async fn ask_voters(ctx: &MachineContext, ids: &[String]) -> Result<BTreeMap<String, String>> {
    let body = serde_json::json!({ "ids": ids });
    let mut last = Error::unavailable("no voter can deliver the stored certificates' keys");
    for addr in super::voters(ctx) {
        let client = super::peer_client(ctx, addr);
        // Decoded as a plain JSON value: a typed decode error could quote the key.
        let request = client.request::<serde_json::Value>("POST", KEYS_PATH, Some(&body), &[]);
        match tokio::time::timeout(ctx.cfg.propose_timeout, request).await {
            Ok(Ok(answer)) => return keys_of(answer, ids),
            Ok(Err(e)) => last = e,
            Err(_) => last = Error::unavailable("ingress certificate key request timed out"),
        }
    }
    Err(last)
}

/// The requested keys in a voter's answer; an answer without all of them is an error that
/// names no key.
fn keys_of(mut answer: serde_json::Value, ids: &[String]) -> Result<BTreeMap<String, String>> {
    let Some(serde_json::Value::Object(mut keys)) = answer.get_mut("keys").map(|k| k.take()) else {
        return Err(Error::unavailable(format!(
            "POST {KEYS_PATH}: the answer holds no keys"
        )));
    };
    let mut out = BTreeMap::new();
    for id in ids {
        match keys.remove(id) {
            Some(serde_json::Value::String(key)) => {
                out.insert(id.clone(), key);
            }
            _ => {
                return Err(Error::unavailable(format!(
                    "POST {KEYS_PATH}: the answer holds no key for {id}"
                )));
            }
        }
    }
    Ok(out)
}
