//! (1.2.1) The `certificate` table: `PutCertificate`, `DeleteCertificate` and
//! `CertificateExpiry` (plans/1.2.1/implementation.md, "State"), and the reads the admin
//! API, the view builder, the peer key route and the leader's expiry task share.
//!
//! Every "which certificate does this route get" answer goes through
//! [`crate::certificates::select::select`].

use super::apply::Ctx;
use crate::error::Error;
use crate::types::*;
use rusqlite::{Connection, OptionalExtension, params};
use std::collections::BTreeMap;

/// Most stored certificates.
pub const MAX_CERTIFICATES: i64 = 1000;
/// Day thresholds of `certificate.expiring` (30, 14, 7, 1) and `certificate.expired` (0).
pub const THRESHOLDS: [u32; 5] = [30, 14, 7, 1, 0];
const DAY_MS: i64 = 86_400_000;

const COLS: &str = "id, fingerprint, domains, issuer, key_type, not_before, not_after, created_at, chain, key, warned";

fn row_of(r: &rusqlite::Row<'_>) -> rusqlite::Result<(CertificateRow, String)> {
    let domains: String = r.get(2)?;
    Ok((
        CertificateRow {
            id: r.get(0)?,
            fingerprint: r.get(1)?,
            domains: Vec::new(),
            issuer: r.get(3)?,
            key_type: r.get(4)?,
            not_before: r.get(5)?,
            not_after: r.get(6)?,
            created_at: r.get(7)?,
            chain: r.get(8)?,
            key: r.get(9)?,
            warned: r.get::<_, Option<i64>>(10)?.map(|w| w as u32),
        },
        domains,
    ))
}

fn finish((mut row, domains): (CertificateRow, String)) -> crate::Result<CertificateRow> {
    row.domains = serde_json::from_str(&domains)?;
    Ok(row)
}

/// Every stored certificate, by ID.
pub fn rows(c: &Connection) -> crate::Result<Vec<CertificateRow>> {
    let mut st = c.prepare_cached(&format!("SELECT {COLS} FROM certificate ORDER BY id"))?;
    let rows = st.query_map([], row_of)?;
    rows.map(|r| finish(r?)).collect()
}

/// One stored certificate.
pub fn row(c: &Connection, id: &str) -> crate::Result<Option<CertificateRow>> {
    let mut st = c.prepare_cached(&format!("SELECT {COLS} FROM certificate WHERE id = ?1"))?;
    st.query_row([id], row_of)
        .optional()?
        .map(finish)
        .transpose()
}

/// What every stored certificate is, by ID: the input of `select`.
pub fn metas(c: &Connection) -> crate::Result<Vec<CertificateMeta>> {
    Ok(rows(c)?.iter().map(CertificateRow::meta).collect())
}

pub(crate) fn wildcard(c: &Connection) -> crate::Result<Option<String>> {
    Ok(super::sandboxes::config(c)?
        .domain
        .map(|name| format!("*.{name}")))
}

/// Every `https=true` route as `(route ID, domain)`, the route ID being `domain + path`
/// (`"portal.mapfre.es/"`), deduplicated and sorted.
pub fn https_routes(c: &Connection) -> crate::Result<Vec<(String, String)>> {
    let mut st = c.prepare_cached("SELECT spec FROM resource WHERE kind = 'route'")?;
    let specs = st.query_map([], |r| r.get::<_, String>(0))?;
    let mut out = BTreeMap::new();
    for spec in specs {
        let Ok(route) = serde_json::from_str::<Route>(&spec?) else {
            continue;
        };
        if route.https == Https::Bool(true) {
            out.insert(format!("{}{}", route.domain, route.path), route.domain);
        }
    }
    // The sandbox wildcard is also a consumer for key delivery, expiry and removal.
    if let Some(name) = wildcard(c)? {
        out.insert(format!("{name}/"), name);
    }
    Ok(out.into_iter().collect())
}

/// The selected certificate ID of each `(route ID, domain)`, routes with none left out.
pub fn selections<'a>(
    routes: &'a [(String, String)],
    stored: &[CertificateMeta],
) -> Vec<(&'a str, String)> {
    routes
        .iter()
        .filter_map(|(route, domain)| {
            crate::certificates::select::select(domain, stored)
                .map(|m| (route.as_str(), m.id.clone()))
        })
        .collect()
}

/// The route IDs currently selecting each certificate, by certificate ID.
pub fn routes_by_certificate(c: &Connection) -> crate::Result<BTreeMap<String, Vec<String>>> {
    let stored = metas(c)?;
    let routes = https_routes(c)?;
    let mut out: BTreeMap<String, Vec<String>> = BTreeMap::new();
    for (route, id) in selections(&routes, &stored) {
        out.entry(id).or_default().push(route.to_string());
    }
    Ok(out)
}

/// The routes `id` serves and no other stored certificate covers: what its removal would
/// leave on ACME.
fn dependent_routes(c: &Connection, id: &str) -> crate::Result<Vec<String>> {
    let stored = metas(c)?;
    let others: Vec<CertificateMeta> = stored.iter().filter(|m| m.id != id).cloned().collect();
    let select = crate::certificates::select::select;
    Ok(https_routes(c)?
        .into_iter()
        .filter(|(_, domain)| {
            select(domain, &stored).is_some_and(|m| m.id == id) && select(domain, &others).is_none()
        })
        .map(|(route, _)| route)
        .collect())
}

fn event_data(row: &CertificateRow) -> serde_json::Value {
    serde_json::json!({
        "id": row.id,
        "domains": row.domains,
        "expires_at": row.not_after,
    })
}

fn valid_row(row: &CertificateRow) -> crate::Result<()> {
    let hex12 = row.id.len() == 12
        && row
            .id
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b));
    let sorted = row.domains.windows(2).all(|w| w[0] < w[1]);
    if !hex12
        || row.fingerprint.len() != 32
        || row.domains.is_empty()
        || !sorted
        || row.chain.is_empty()
        || row.key.is_empty()
    {
        return Err(Error::invalid("malformed certificate row"));
    }
    Ok(())
}

/// `PutCertificate`: answers [`Outcome::Certificate`].
pub(crate) fn put(ctx: &Ctx<'_>, row: &CertificateRow) -> Response {
    let c = ctx.c;
    valid_row(row)?;
    let stored: Option<String> = c
        .query_row(
            "SELECT id FROM certificate WHERE fingerprint = ?1",
            [&row.fingerprint],
            |r| r.get(0),
        )
        .optional()?;
    if let Some(id) = stored {
        return Ok(Outcome::Certificate {
            id,
            created: false,
            replaced: Vec::new(),
        });
    }
    if row.not_after <= ctx.at {
        return Err(Error::invalid("the certificate has expired"));
    }
    let taken: bool = c.query_row(
        "SELECT EXISTS(SELECT 1 FROM certificate WHERE id = ?1)",
        [&row.id],
        |r| r.get(0),
    )?;
    if taken {
        return Err(Error::invalid("another stored certificate has the same ID"));
    }
    let domains = serde_json::to_string(&row.domains)?;
    let replaced: Vec<String> = {
        let mut st =
            c.prepare_cached("SELECT id FROM certificate WHERE domains = ?1 ORDER BY id")?;
        let ids = st.query_map([&domains], |r| r.get(0))?;
        ids.collect::<rusqlite::Result<_>>()?
    };
    let count: i64 = c.query_row("SELECT COUNT(*) FROM certificate", [], |r| r.get(0))?;
    if count - replaced.len() as i64 + 1 > MAX_CERTIFICATES {
        return Err(Error::invalid(format!(
            "the cluster already stores {MAX_CERTIFICATES} certificates: remove one first"
        )));
    }
    c.execute("DELETE FROM certificate WHERE domains = ?1", [&domains])?;
    c.execute(
        &format!("INSERT INTO certificate ({COLS}) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, NULL)"),
        params![
            row.id,
            row.fingerprint,
            domains,
            row.issuer,
            row.key_type,
            row.not_before,
            row.not_after,
            ctx.at,
            row.chain,
            row.key,
        ],
    )?;
    let mut data = event_data(row);
    data["replaced"] = serde_json::json!(replaced);
    ctx.event(event_type::CERTIFICATE_ADDED, data)?;
    Ok(Outcome::Certificate {
        id: row.id.clone(),
        created: true,
        replaced,
    })
}

/// `DeleteCertificate`.
pub(crate) fn delete(ctx: &Ctx<'_>, id: &str, force: bool) -> Response {
    let c = ctx.c;
    let Some(row) = row(c, id)? else {
        return Err(Error::not_found(format!("no certificate {id:?}")));
    };
    if !force {
        let routes = dependent_routes(c, id)?;
        if !routes.is_empty() {
            return Err(Error::conflict(format!(
                "certificate {id} is the only stored certificate for routes {}; \
                 they would fall back to ACME: remove with force to do it anyway",
                routes.join(", ")
            ))
            .with_details(serde_json::json!({ "routes": routes })));
        }
    }
    c.execute("DELETE FROM certificate WHERE id = ?1", [id])?;
    ctx.event(event_type::CERTIFICATE_REMOVED, event_data(&row))?;
    Ok(Outcome::Done)
}

/// `CertificateExpiry`.
pub(crate) fn expiry(ctx: &Ctx<'_>, id: &str, days: u32) -> Response {
    if !THRESHOLDS.contains(&days) {
        return Err(Error::invalid("days must be one of 30, 14, 7, 1 or 0"));
    }
    let c = ctx.c;
    let Some(row) = row(c, id)? else {
        return Ok(Outcome::Done);
    };
    let due =
        row.warned.is_none_or(|w| days < w) && row.not_after - ctx.at <= i64::from(days) * DAY_MS;
    if !due {
        return Ok(Outcome::Done);
    }
    c.execute(
        "UPDATE certificate SET warned = ?2 WHERE id = ?1",
        params![id, i64::from(days)],
    )?;
    let mut data = event_data(&row);
    if days == 0 {
        ctx.event(event_type::CERTIFICATE_EXPIRED, data)?;
    } else {
        let left = (row.not_after - ctx.at).max(0);
        data["days_left"] = serde_json::json!((left + DAY_MS - 1) / DAY_MS);
        ctx.event(event_type::CERTIFICATE_EXPIRING, data)?;
    }
    Ok(Outcome::Done)
}

/// The leader's expiry pass at `now`: for each certificate, the smallest threshold it has
/// reached and not yet announced, as `CertificateExpiry`. `apply` re-checks each one
/// against `Entry.at`.
pub fn due_expiries(c: &Connection, now: Millis) -> crate::Result<Vec<Command>> {
    let mut st = c.prepare_cached("SELECT id, not_after, warned FROM certificate ORDER BY id")?;
    let rows = st.query_map([], |r| {
        Ok((
            r.get::<_, String>(0)?,
            r.get::<_, i64>(1)?,
            r.get::<_, Option<i64>>(2)?,
        ))
    })?;
    let mut out = Vec::new();
    for r in rows {
        let (id, not_after, warned) = r?;
        let reached = THRESHOLDS
            .iter()
            .copied()
            .filter(|d| not_after - now <= i64::from(*d) * DAY_MS)
            .min();
        if let Some(days) = reached.filter(|d| warned.is_none_or(|w| i64::from(*d) < w)) {
            out.push(Command::CertificateExpiry { id, days });
        }
    }
    Ok(out)
}

/// Most IDs one `/peer/v1/ingress-certificate-keys` call may ask for.
pub const MAX_KEY_REQUEST: usize = MAX_CERTIFICATES as usize;

/// Whether `machine`, calling with the TLS key `key_id`, may be given what an ingress machine
/// needs to answer for a domain: a joined ingress machine with its committed key.
pub(crate) fn admitted_ingress(
    c: &Connection,
    machine: MachineId,
    key_id: &str,
) -> crate::Result<()> {
    let Some(record) = super::db::get_machine(c, machine)?.filter(|m| m.joined) else {
        return Err(Error::forbidden("the machine is not admitted"));
    };
    let authorized: bool = c.query_row(
        "SELECT EXISTS(SELECT 1 FROM machine_identity WHERE machine = ?1 AND recipient_key = ?2)",
        params![machine.to_string(), key_id],
        |r| r.get(0),
    )?;
    if !authorized {
        return Err(Error::forbidden(
            "the TLS key is not the committed recipient",
        ));
    }
    if !crate::machine::view::is_ingress(&record) {
        return Err(Error::forbidden("the machine is not an ingress machine"));
    }
    Ok(())
}

/// `/peer/v1/ingress-certificate-keys` on a voter after a read barrier: the opened PKCS#8
/// PEM of each requested certificate, only for a joined ingress machine calling with its
/// committed TLS key, and only when a route selects every requested ID. Anything else is
/// `forbidden`, with no key.
pub(crate) fn ingress_keys(
    c: &Connection,
    machine: MachineId,
    key_id: &str,
    ids: &[String],
    data_key: &crate::auth::DataKey,
) -> crate::Result<BTreeMap<String, String>> {
    admitted_ingress(c, machine, key_id)?;
    if ids.len() > MAX_KEY_REQUEST {
        return Err(Error::forbidden("too many certificate IDs"));
    }
    let stored = metas(c)?;
    let routes = https_routes(c)?;
    let selected: std::collections::BTreeSet<String> = selections(&routes, &stored)
        .into_iter()
        .map(|(_, id)| id)
        .collect();
    if let Some(id) = ids.iter().find(|id| !selected.contains(*id)) {
        return Err(Error::forbidden(format!(
            "certificate {id:?} is not selected by a route of this machine"
        )));
    }
    let mut keys = BTreeMap::new();
    for id in ids {
        let Some(row) = row(c, id)? else {
            return Err(Error::forbidden(format!("no certificate {id:?}")));
        };
        let plain = data_key.open(&row.key)?;
        let pem = String::from_utf8(plain)
            .map_err(|_| Error::internal("a sealed certificate key is not text"))?;
        keys.insert(row.id, pem);
    }
    Ok(keys)
}
