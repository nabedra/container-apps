//! (1.2.6) Automatic certificates in the state (`plans/1.2.6/README.md`, section 2): the
//! cluster's account at the authority, one row for each domain, the certificates, and the root
//! that signs the internal ones. The leader's task (`crate::acme`) proposes every change here;
//! nothing else writes these tables.
//!
//! - A row outlives its route, so that the domain can come back without a new certificate, and
//!   so that its **ledger** does: the times of the last hour at which the authority was asked to
//!   check the domain. It is what keeps a domain below the authority's limit of failed checks,
//!   whichever machine leads.
//! - The authority's certificate of a domain whose route became `"internal"` is **kept** beside the
//!   cluster's own, for the day it becomes `true` again: the authority allows few of them.
//! - The certificates are apart from the rows, and the issuer's part of a chain is stored once
//!   for all: reading every domain must not read every chain.
//! - Every private key is sealed with the cluster's data key by whoever proposes it.
//!
//! **Older daemons** can't read the commands, so none is proposed while one may be in the cluster
//! ([`super::SINCE_126`], asked in `raft::write_entry_at`). That also keeps the tables empty as
//! long as a snapshot may go to a daemon that would leave them out.

use super::apply::Ctx;
use super::{StateReader, db};
use crate::acme::handover::Issuer;
use crate::error::{Error, Result};
use crate::types::*;
use crate::v2::wire::{CertificateKind, RouteCertificate};
use rusqlite::{Connection, OptionalExtension, Row, params};
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet};

/// The most checks of one domain in [`LEDGER_WINDOW`]. The authority allows 5 failures.
pub const MAX_CHECKS: usize = 4;
pub const LEDGER_WINDOW: Millis = 3_600_000;
/// `certificate.failed` is sent again when a failing domain's certificate has this many days left.
const WARN_DAYS: [u32; 3] = [14, 7, 1];
const DAY_MS: Millis = 86_400_000;
/// Most IDs that one request for certificates may name.
pub const MAX_REQUEST: usize = 200;

/// The names under which the state holds an enum's values.
macro_rules! text_enum {
    ($name:ident { $($value:ident = $text:literal),* $(,)? }) => {
        impl $name {
            pub fn as_str(self) -> &'static str {
                match self { $($name::$value => $text),* }
            }
            pub fn parse(text: &str) -> Option<$name> {
                match text { $($text => Some($name::$value),)* _ => None }
            }
        }
    };
}

// ───────────────────────────── what the commands carry ─────────────────────────────

/// A secret as the log and the state hold it: sealed. `Debug` shows nothing of it all the same.
#[derive(Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(transparent)]
pub struct Sealed(#[serde(with = "hex_bytes")] pub Vec<u8>);

impl Sealed {
    pub fn open_bytes(&self, data_key: &crate::auth::DataKey) -> Result<Vec<u8>> {
        data_key.open(&self.0)
    }

    /// A sealed PEM.
    pub fn open(&self, data_key: &crate::auth::DataKey) -> Result<String> {
        String::from_utf8(self.open_bytes(data_key)?)
            .map_err(|_| Error::internal("a sealed key is not text"))
    }
}

impl std::fmt::Debug for Sealed {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("<sealed>")
    }
}

/// A certificate, its key sealed.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct NewCertificate {
    /// First 12 lowercase hex characters of SHA-256 over the leaf.
    pub id: String,
    pub not_before: Millis,
    pub not_after: Millis,
    /// PEM of the leaf alone.
    pub leaf: String,
    /// PEM of what follows it.
    pub issuer_chain: String,
    pub key: Sealed,
}

/// When a certificate is to be renewed, and the authority's window it was drawn from.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Renewal {
    pub at: Millis,
    pub window: Option<(Millis, Millis)>,
}

/// Why a domain has no new certificate. The sentence for people is stored beside it.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Cause {
    /// The domain has no address record.
    NoDns,
    /// It points at something that doesn't answer as this cluster.
    PointsElsewhere,
    PortsClosed,
    PortTaken,
    Caa,
    Limit,
    /// The authority can't be reached.
    Unreachable,
    /// Anything else the authority said.
    Refused,
    /// The cluster itself could not go on.
    Internal,
}

text_enum!(Issuer {
    Acme = "acme",
    Internal = "internal",
});
text_enum!(Cause {
    NoDns = "no_dns",
    PointsElsewhere = "points_elsewhere",
    PortsClosed = "ports_closed",
    PortTaken = "port_taken",
    Caa = "caa",
    Limit = "limit",
    Unreachable = "unreachable",
    Refused = "refused",
    Internal = "internal",
});

/// Where a domain's certificate is.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum CertificateState {
    /// Nothing was tried yet.
    Waiting,
    Issuing,
    Ready,
    /// The last try failed. An earlier certificate, if there is one, is still served.
    Failing,
}

text_enum!(CertificateState {
    Waiting = "waiting",
    Issuing = "issuing",
    Ready = "ready",
    Failing = "failing",
});

/// What `Command::AutomaticCertificate` does with the row of its domain. The answer is
/// [`Outcome::Applied`]: `false` when the change no longer fits the row, and then nothing
/// changed.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum CertificateChange {
    /// The domain is to have a certificate of `issuer`. A row of another issuer starts again,
    /// but keeps its ledger.
    Track { issuer: Issuer },
    /// An order of the authority is open, and it is stored before anything is asked of it: a new
    /// leader goes on with it. With `port` the authority is about to be asked to check the
    /// domain there, which goes into the ledger; a full ledger refuses it.
    Ordered {
        order_url: String,
        order_key: Sealed,
        port: Option<u16>,
        /// What an ingress machine answers on port 443, for a check there.
        token: Option<String>,
    },
    Issued {
        /// `None`: signed by the cluster itself.
        order_url: Option<String>,
        /// The authority's directory address, for `replaces` at the next renewal.
        directory: Option<String>,
        certificate: Box<NewCertificate>,
        renewal: Renewal,
    },
    Failed {
        cause: Cause,
        reason: String,
        next_try: Millis,
        /// Whether the order is over. One that is still open is gone on with at the next try.
        over: bool,
    },
    /// The authority suggested another time for the certificate `id`.
    Renew { id: String, renewal: Renewal },
    /// The certificate of a domain that fails, or that was not renewed in time, has at most `days`
    /// left.
    Warn { days: u32 },
    /// The row, its ledger and its certificate go.
    Forget,
}

/// The root that signs the internal certificates, as `Command::AdoptCertificates` brings it.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct NewRoot {
    pub certificate: String,
    pub key: Sealed,
}

/// One certificate that an ingress machine's Caddy had.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Adopted {
    pub domain: String,
    pub issuer: Issuer,
    pub certificate: NewCertificate,
    pub renewal: Renewal,
}

// ───────────────────────────── rows ─────────────────────────────

/// One domain, without anything secret and without its chain.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct DomainRow {
    pub domain: String,
    pub issuer: Issuer,
    pub state: CertificateState,
    pub cause: Option<Cause>,
    pub reason: Option<String>,
    pub directory: Option<String>,
    pub id: Option<String>,
    pub not_before: Option<Millis>,
    pub not_after: Option<Millis>,
    pub renew_at: Option<Millis>,
    pub window: Option<(Millis, Millis)>,
    pub next_try: Option<Millis>,
    pub tries: u32,
    /// The port of the last check.
    pub port: Option<u16>,
    /// The ledger, oldest first.
    pub checks: Vec<Millis>,
    pub warned: Option<u32>,
    /// An order is open.
    pub ordered: bool,
    /// When the domain was first asked for, by its present issuer.
    pub since: Millis,
    /// When the authority last issued a certificate for it.
    pub issued_at: Option<Millis>,
    /// How many in a row it issued long before they were needed.
    pub rushed: u32,
    /// The end of the authority's certificate that is kept while the route is internal.
    pub kept_until: Option<Millis>,
}

impl DomainRow {
    /// Whether it has a certificate that a visitor accepts at `now`.
    pub fn valid(&self, now: Millis) -> bool {
        self.id.is_some() && self.not_after.is_some_and(|end| end > now)
    }

    /// Whether its certificate should have been renewed long ago. A little later than the last
    /// moment for that (`schedule::last_moment`): a renewal that has just begun is no failure.
    pub fn overdue(&self, now: Millis) -> bool {
        self.id.is_some()
            && self
                .not_before
                .zip(self.not_after)
                .is_some_and(|(from, to)| to.saturating_sub(now) < to.saturating_sub(from) / 6)
    }

    /// The [`WARN_DAYS`] that were told of its certificate. Not one that hasn't come yet: a leader
    /// whose clock was wrong told it, and it is told again when it is true.
    pub fn told(&self, now: Millis) -> Option<u32> {
        let left = self.not_after?.saturating_sub(now);
        self.warned
            .filter(|days| left <= Millis::from(*days) * DAY_MS)
    }

    /// The first moment at which a check may be asked for again.
    pub fn ledger_free(&self, now: Millis) -> Millis {
        ledger_free(&self.checks, now)
    }
}

/// Whether a check of the ledger still counts. One that lies further ahead than the ledger reaches
/// back was written by a leader whose clock was wrong.
pub fn counts(check: Millis, now: Millis) -> bool {
    (now.saturating_sub(check)).abs() < LEDGER_WINDOW
}

/// The first moment at or after `now` at which the ledger `checks` has room.
pub fn ledger_free(checks: &[Millis], now: Millis) -> Millis {
    let mut recent: Vec<Millis> = checks
        .iter()
        .copied()
        .filter(|at| counts(*at, now))
        .collect();
    recent.sort_unstable();
    match recent.len().checked_sub(MAX_CHECKS) {
        // With this many gone there is room for one.
        Some(over) => recent
            .get(over)
            .map_or(now, |oldest| oldest + LEDGER_WINDOW),
        None => now,
    }
}

const COLUMNS: &str = "domain, issuer, state, cause, reason, directory, id, not_before, not_after,
     renew_at, window_start, window_end, next_try, tries, port, checks, warned,
     order_url IS NOT NULL, since, issued_at, rushed, json_extract(kept, '$.not_after')";

fn from_row(r: &Row<'_>) -> rusqlite::Result<DomainRow> {
    let bad = |column: usize, what: &str| {
        rusqlite::Error::FromSqlConversionFailure(
            column,
            rusqlite::types::Type::Text,
            format!("unknown {what} of an automatic certificate").into(),
        )
    };
    let issuer: String = r.get(1)?;
    let state: String = r.get(2)?;
    let cause: Option<String> = r.get(3)?;
    let checks: String = r.get(15)?;
    let window: (Option<Millis>, Option<Millis>) = (r.get(10)?, r.get(11)?);
    Ok(DomainRow {
        domain: r.get(0)?,
        issuer: Issuer::parse(&issuer).ok_or_else(|| bad(1, "issuer"))?,
        state: CertificateState::parse(&state).ok_or_else(|| bad(2, "state"))?,
        cause: cause.as_deref().and_then(Cause::parse),
        reason: r.get(4)?,
        directory: r.get(5)?,
        id: r.get(6)?,
        not_before: r.get(7)?,
        not_after: r.get(8)?,
        renew_at: r.get(9)?,
        window: window.0.zip(window.1),
        next_try: r.get(12)?,
        tries: r.get(13)?,
        port: r.get(14)?,
        checks: serde_json::from_str(&checks).map_err(|_| bad(15, "ledger"))?,
        warned: r.get(16)?,
        ordered: r.get(17)?,
        since: r.get(18)?,
        issued_at: r.get(19)?,
        rushed: r.get(20)?,
        kept_until: r.get(21)?,
    })
}

pub fn row(c: &Connection, domain: &str) -> Result<Option<DomainRow>> {
    Ok(c.prepare_cached(&format!(
        "SELECT {COLUMNS} FROM automatic_certificate WHERE domain = ?1"
    ))?
    .query_row([domain], from_row)
    .optional()?)
}

pub fn rows(c: &Connection) -> Result<Vec<DomainRow>> {
    let mut st = c.prepare_cached(&format!(
        "SELECT {COLUMNS} FROM automatic_certificate ORDER BY domain"
    ))?;
    let rows = st.query_map([], from_row)?;
    Ok(rows.collect::<rusqlite::Result<_>>()?)
}

// ───────────────────────────── apply ─────────────────────────────

fn valid_domain(domain: &str) -> Result<()> {
    if domain.is_empty() || domain.len() > 253 || domain != domain.to_ascii_lowercase() {
        return Err(Error::invalid("bad domain of an automatic certificate"));
    }
    Ok(())
}

fn valid_certificate(new: &NewCertificate) -> Result<()> {
    let hex12 = new.id.len() == 12
        && new
            .id
            .bytes()
            .all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'));
    if !hex12 || new.leaf.is_empty() || new.key.0.is_empty() || new.not_after <= new.not_before {
        return Err(Error::invalid("malformed automatic certificate"));
    }
    Ok(())
}

fn applied(n: usize) -> Response {
    Ok(Outcome::Applied { applied: n > 0 })
}

/// `PutAcmeAccount`: a key for an authority that has none, or the address of the account whose
/// key this is. A cluster has one key, whatever the number of its authorities, so that an ingress
/// machine has one answer for all. `applied: false` when another key was first: the caller reads
/// that one.
pub(crate) fn put_account(
    ctx: &Ctx<'_>,
    directory: &str,
    key: &Sealed,
    fingerprint: &str,
    url: Option<&str>,
) -> Response {
    if directory.is_empty() || key.0.is_empty() || fingerprint.is_empty() {
        return Err(Error::invalid("bad ACME account"));
    }
    if account_fingerprint(ctx.c)?.is_some_and(|other| other != fingerprint) {
        return applied(0);
    }
    applied(ctx.c.execute(
        "INSERT INTO acme_account (directory, url, key, fingerprint) VALUES (?1, ?2, ?3, ?4)
         ON CONFLICT (directory) DO UPDATE SET url = COALESCE(excluded.url, url)
         WHERE fingerprint = excluded.fingerprint",
        params![directory, url, key.0, fingerprint],
    )?)
}

/// `AutomaticCertificate`.
pub(crate) fn change(ctx: &Ctx<'_>, domain: &str, change: &CertificateChange) -> Response {
    valid_domain(domain)?;
    let c = ctx.c;
    if let CertificateChange::Track { issuer } = change {
        let Some(row) = row(c, domain)? else {
            return applied(c.execute(
                "INSERT INTO automatic_certificate
                     (domain, issuer, state, next_try, tries, checks, since)
                 VALUES (?1, ?2, 'waiting', ?3, 0, '[]', ?3)",
                params![domain, issuer.as_str(), ctx.at],
            )?);
        };
        if row.issuer == *issuer {
            return applied(0);
        }
        let before = kept(c, domain)?;
        let (keep, back) = match issuer {
            Issuer::Internal => (Kept::of(&row).filter(|k| k.not_after > ctx.at), None),
            Issuer::Acme => (None, before.clone().filter(|k| k.not_after > ctx.at)),
        };
        let state = match back {
            Some(_) => CertificateState::Ready,
            None => CertificateState::Waiting,
        };
        let window = back.as_ref().and_then(|b| b.renewal.window);
        c.execute(
            "UPDATE automatic_certificate SET issuer = ?2, state = ?3, cause = NULL,
                 reason = NULL, directory = ?4, id = ?5, not_before = ?6, not_after = ?7,
                 renew_at = ?8, window_start = ?9, window_end = ?10, next_try = ?11, tries = 0,
                 port = NULL, warned = NULL, order_url = NULL, order_key = NULL,
                 order_token = NULL, since = ?12, kept_id = ?13, kept = ?14
             WHERE domain = ?1",
            params![
                domain,
                issuer.as_str(),
                state.as_str(),
                back.as_ref().and_then(|b| b.directory.as_deref()),
                back.as_ref().map(|b| &b.id),
                back.as_ref().map(|b| b.not_before),
                back.as_ref().map(|b| b.not_after),
                back.as_ref().map(|b| b.renewal.at),
                window.map(|w| w.0),
                window.map(|w| w.1),
                back.is_none().then_some(ctx.at),
                ctx.at,
                keep.as_ref().map(|k| &k.id),
                keep.as_ref().map(serde_json::to_string).transpose()?,
            ],
        )?;
        drop_unused(c, row.id.as_deref())?;
        drop_unused(c, before.as_ref().map(|b| b.id.as_str()))?;
        return applied(1);
    }
    let Some(row) = row(c, domain)? else {
        return applied(0);
    };
    match change {
        CertificateChange::Track { .. } => applied(0),
        CertificateChange::Ordered {
            order_url,
            order_key,
            port,
            token,
        } => {
            if order_url.is_empty() || order_key.0.is_empty() {
                return Err(Error::invalid("bad order"));
            }
            let mut checks = row.checks.clone();
            if port.is_some() {
                if row.ledger_free(ctx.at) > ctx.at {
                    return applied(0);
                }
                checks.retain(|at| counts(*at, ctx.at));
                checks.push(ctx.at);
            }
            applied(c.execute(
                "UPDATE automatic_certificate SET order_url = ?2, order_key = ?3, order_token = ?4,
                     port = COALESCE(?5, port), checks = ?6,
                     state = CASE state WHEN 'waiting' THEN 'issuing' ELSE state END
                 WHERE domain = ?1",
                params![
                    domain,
                    order_url,
                    order_key.0,
                    token,
                    port,
                    serde_json::to_string(&checks)?
                ],
            )?)
        }
        CertificateChange::Issued {
            order_url,
            directory,
            certificate,
            renewal,
        } => {
            let open: Option<String> = c.query_row(
                "SELECT order_url FROM automatic_certificate WHERE domain = ?1",
                [domain],
                |r| r.get(0),
            )?;
            // Another leader's order took its place meanwhile, or this one is done already.
            if open != *order_url || row.id.as_ref() == Some(&certificate.id) {
                return applied(0);
            }
            if order_url.is_none() != (row.issuer == Issuer::Internal) {
                return applied(0);
            }
            put_certificate(c, domain, certificate, renewal, directory.as_deref())?;
            // Only failed checks count at the authority: the one that passed is taken back.
            let mut checks = row.checks.clone();
            if order_url.is_some() {
                checks.pop();
            }
            c.execute(
                "UPDATE automatic_certificate SET checks = ?2 WHERE domain = ?1",
                params![domain, serde_json::to_string(&checks)?],
            )?;
            if order_url.is_none() {
                c.execute("UPDATE internal_root SET used = 1", [])?;
                if row.kept_until.is_some_and(|end| end <= ctx.at) {
                    let ended = kept(c, domain)?;
                    c.execute(
                        "UPDATE automatic_certificate SET kept_id = NULL, kept = NULL
                         WHERE domain = ?1",
                        [domain],
                    )?;
                    drop_unused(c, ended.as_ref().map(|k| k.id.as_str()))?;
                }
            } else {
                let life = certificate.not_after.saturating_sub(certificate.not_before);
                c.execute(
                    "UPDATE automatic_certificate SET issued_at = ?2, rushed = ?3
                     WHERE domain = ?1",
                    params![
                        domain,
                        ctx.at,
                        crate::acme::schedule::rushed(&row, ctx.at, life)
                    ],
                )?;
            }
            drop_unused(c, row.id.as_deref())?;
            ctx.event(
                event_type::CERTIFICATE_ISSUED,
                serde_json::json!({
                    "domain": domain,
                    "expires_at": certificate.not_after,
                    "renewed": row.id.is_some(),
                }),
            )?;
            applied(1)
        }
        CertificateChange::Failed {
            cause,
            reason,
            next_try,
            over,
        } => {
            // Those that have passed already are told with this event.
            let reached = warn_day(&row, ctx.at);
            let starts = row.state != CertificateState::Failing;
            let told = row.told(ctx.at);
            let again = reached.filter(|days| told.is_none_or(|w| *days < w));
            let warned = again.or(told);
            c.execute(
                "UPDATE automatic_certificate SET state = 'failing', cause = ?2, reason = ?3,
                     next_try = ?4, tries = tries + 1, warned = ?5,
                     order_url = CASE WHEN ?6 THEN NULL ELSE order_url END,
                     order_key = CASE WHEN ?6 THEN NULL ELSE order_key END,
                     order_token = CASE WHEN ?6 THEN NULL ELSE order_token END
                 WHERE domain = ?1",
                params![domain, cause.as_str(), reason, next_try, warned, over],
            )?;
            if starts || again.is_some() {
                failed_event(ctx, domain, reason, *next_try)?;
            }
            applied(1)
        }
        // The answer may be about the certificate that this one has replaced meanwhile.
        CertificateChange::Renew { id, renewal } => applied(c.execute(
            "UPDATE automatic_certificate SET renew_at = ?2, window_start = ?3, window_end = ?4
             WHERE domain = ?1 AND id = ?5",
            params![
                domain,
                renewal.at,
                renewal.window.map(|w| w.0),
                renewal.window.map(|w| w.1),
                id
            ],
        )?),
        CertificateChange::Warn { days } => {
            let due = (row.state == CertificateState::Failing || row.overdue(ctx.at))
                && WARN_DAYS.contains(days)
                && row.told(ctx.at).is_none_or(|w| *days < w)
                && warn_day(&row, ctx.at).is_some_and(|reached| reached <= *days);
            if !due {
                return applied(0);
            }
            c.execute(
                "UPDATE automatic_certificate SET warned = ?2 WHERE domain = ?1",
                params![domain, days],
            )?;
            let late = || format!("the certificate of {domain} was not renewed in time");
            failed_event(
                ctx,
                domain,
                &row.reason.clone().unwrap_or_else(late),
                row.next_try.unwrap_or(ctx.at),
            )?;
            applied(1)
        }
        CertificateChange::Forget => {
            let kept = kept(c, domain)?;
            let n = c.execute(
                "DELETE FROM automatic_certificate WHERE domain = ?1",
                [domain],
            )?;
            drop_unused(c, row.id.as_deref())?;
            drop_unused(c, kept.as_ref().map(|k| k.id.as_str()))?;
            applied(n)
        }
    }
}

fn failed_event(ctx: &Ctx<'_>, domain: &str, reason: &str, next_try: Millis) -> Result<()> {
    ctx.event(
        event_type::CERTIFICATE_FAILED,
        serde_json::json!({ "domain": domain, "reason": reason, "next_try": next_try }),
    )?;
    Ok(())
}

/// The smallest of [`WARN_DAYS`] that the certificate has reached at `now`.
pub fn warn_day(row: &DomainRow, now: Millis) -> Option<u32> {
    let left = row.not_after? - now;
    WARN_DAYS
        .iter()
        .copied()
        .filter(|days| left <= Millis::from(*days) * DAY_MS)
        .min()
}

/// What the row says of the authority's certificate while the cluster signs the domain's.
#[derive(Clone, Serialize, Deserialize)]
struct Kept {
    id: String,
    directory: Option<String>,
    not_before: Millis,
    not_after: Millis,
    renewal: Renewal,
}

impl Kept {
    fn of(row: &DomainRow) -> Option<Kept> {
        Some(Kept {
            id: row.id.clone()?,
            directory: row.directory.clone(),
            not_before: row.not_before?,
            not_after: row.not_after?,
            renewal: Renewal {
                at: row.renew_at?,
                window: row.window,
            },
        })
    }
}

fn kept(c: &Connection, domain: &str) -> Result<Option<Kept>> {
    let text: Option<String> = c
        .prepare_cached("SELECT kept FROM automatic_certificate WHERE domain = ?1")?
        .query_row([domain], |r| r.get(0))
        .optional()?
        .flatten();
    Ok(text.as_deref().map(serde_json::from_str).transpose()?)
}

/// Stores `new` as the certificate of the row that is there.
fn put_certificate(
    c: &Connection,
    domain: &str,
    new: &NewCertificate,
    renewal: &Renewal,
    directory: Option<&str>,
) -> Result<()> {
    valid_certificate(new)?;
    let issuer = &hex::encode(crate::certificates::parse::fingerprint(
        new.issuer_chain.as_bytes(),
    ))[..32];
    c.execute(
        "INSERT OR IGNORE INTO issuer_chain (id, pem) VALUES (?1, ?2)",
        params![issuer, new.issuer_chain],
    )?;
    c.execute(
        "INSERT OR REPLACE INTO automatic_certificate_pem (id, leaf, issuer_chain, key)
         VALUES (?1, ?2, ?3, ?4)",
        params![new.id, new.leaf, issuer, new.key.0],
    )?;
    c.execute(
        "UPDATE automatic_certificate SET state = 'ready', cause = NULL, reason = NULL,
             directory = ?2, id = ?3, not_before = ?4, not_after = ?5, renew_at = ?6,
             window_start = ?7, window_end = ?8, next_try = NULL, tries = 0, warned = NULL,
             order_url = NULL, order_key = NULL, order_token = NULL
         WHERE domain = ?1",
        params![
            domain,
            directory,
            new.id,
            new.not_before,
            new.not_after,
            renewal.at,
            renewal.window.map(|w| w.0),
            renewal.window.map(|w| w.1)
        ],
    )?;
    Ok(())
}

/// Deletes the certificate `id` when no domain has or keeps it any more, and its issuer's chain when
/// no other certificate needs that.
fn drop_unused(c: &Connection, id: Option<&str>) -> Result<()> {
    let Some(id) = id else { return Ok(()) };
    let issuer: Option<String> = c
        .prepare_cached(
            "DELETE FROM automatic_certificate_pem WHERE id = ?1
                 AND NOT EXISTS (SELECT 1 FROM automatic_certificate WHERE id = ?1)
                 AND NOT EXISTS (SELECT 1 FROM automatic_certificate WHERE kept_id = ?1)
             RETURNING issuer_chain",
        )?
        .query_map([id], |r| r.get(0))?
        .next()
        .transpose()?;
    if let Some(issuer) = issuer {
        c.prepare_cached(
            "DELETE FROM issuer_chain WHERE id = ?1
                 AND NOT EXISTS (SELECT 1 FROM automatic_certificate_pem WHERE issuer_chain = ?1)",
        )?
        .execute([issuer])?;
    }
    Ok(())
}

/// `AdoptCertificates`: what the Caddy of `machine` had, or (without a machine) the root that the
/// leader made because no machine had one. For each domain the certificate that ends last is
/// kept. The root of the lowest machine is the cluster's until something was signed with it; the
/// leader's own stays for good. Answers [`Outcome::Applied`]: whether the root is now the cluster's.
///
/// Whatever a machine gives reaches every client of the cluster, so it is taken only while the
/// machine moves from Caddy; `acme::handover::take` has looked at the certificates themselves.
pub(crate) fn adopt(
    ctx: &Ctx<'_>,
    machine: Option<MachineId>,
    certificates: &[Adopted],
    root: Option<&NewRoot>,
) -> Response {
    let c = ctx.c;
    if let Some(machine) = machine
        && !super::ingress::still_moves(c, machine)?
    {
        return Ok(Outcome::Applied { applied: false });
    }
    let has: Option<(Option<String>, String, bool)> = c
        .query_row(
            "SELECT machine, certificate, used FROM internal_root",
            [],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
        )
        .optional()?;
    let mut ours = false;
    if let Some(new) = root {
        if new.certificate.is_empty() || new.key.0.is_empty() {
            return Err(Error::invalid("bad internal root"));
        }
        let from = machine.map(|m| m.to_string());
        ours = match &has {
            None => true,
            Some((_, certificate, _)) if *certificate == new.certificate => true,
            Some((_, _, true)) => false,
            // IDs are of one length, so the text's order is the number's.
            Some((old, _, false)) => match (&from, old) {
                (Some(from), Some(old)) => from < old,
                (Some(_), None) | (None, _) => false,
            },
        };
        let same = has.as_ref().is_some_and(|h| h.1 == new.certificate);
        if ours && !same {
            c.execute("DELETE FROM internal_root", [])?;
            c.execute(
                "INSERT INTO internal_root (id, machine, certificate, key, used)
                 VALUES (1, ?1, ?2, ?3, 0)",
                params![from, new.certificate, new.key.0],
            )?;
            // What another machine's root signed would be a second authority to trust.
            let signed: Vec<String> = c
                .prepare_cached(
                    "SELECT id FROM automatic_certificate
                     WHERE issuer = 'internal' AND id IS NOT NULL ORDER BY domain",
                )?
                .query_map([], |r| r.get(0))?
                .collect::<rusqlite::Result<_>>()?;
            c.execute(
                "UPDATE automatic_certificate SET state = 'waiting', id = NULL, not_before = NULL,
                     not_after = NULL, renew_at = NULL, next_try = ?1
                 WHERE issuer = 'internal'",
                [ctx.at],
            )?;
            for id in &signed {
                drop_unused(c, Some(id))?;
            }
        }
    }
    for adopted in certificates {
        valid_domain(&adopted.domain)?;
        let new = &adopted.certificate;
        if new.not_after <= ctx.at || (adopted.issuer == Issuer::Internal && !ours) {
            continue;
        }
        let row = row(c, &adopted.domain)?;
        let keep = row.as_ref().is_some_and(|r| {
            r.issuer != adopted.issuer || r.not_after.is_some_and(|end| end >= new.not_after)
        });
        if keep {
            continue;
        }
        if row.is_none() {
            c.execute(
                "INSERT INTO automatic_certificate (domain, issuer, state, tries, checks, since)
                 VALUES (?1, ?2, 'ready', 0, '[]', ?3)",
                params![adopted.domain, adopted.issuer.as_str(), ctx.at],
            )?;
        }
        // Without a directory: the authority takes `replaces` only from the account that ordered
        // the certificate, and that was the machine's.
        put_certificate(c, &adopted.domain, new, &adopted.renewal, None)?;
        drop_unused(c, row.and_then(|r| r.id).as_deref())?;
    }
    Ok(Outcome::Applied { applied: ours })
}

// ───────────────────────────── reads ─────────────────────────────

/// The domains that HTTPS routes name, and what signs each: `true` wins over `"internal"` when a
/// domain has both. The names as the table of the ingress has them.
pub fn https_domains(c: &Connection) -> Result<BTreeMap<String, Issuer>> {
    let mut st = c.prepare_cached("SELECT spec FROM resource WHERE kind = 'route'")?;
    let specs = st.query_map([], |r| r.get::<_, String>(0))?;
    let mut out = BTreeMap::new();
    for spec in specs {
        let Ok(route) = serde_json::from_str::<Route>(&spec?) else {
            continue;
        };
        let domain = normal(&route.domain);
        if domain.is_empty() {
            continue;
        }
        match route.https {
            Https::Bool(true) => {
                out.insert(domain, Issuer::Acme);
            }
            Https::Named(HttpsNamed::Internal) => {
                out.entry(domain).or_insert(Issuer::Internal);
            }
            Https::Bool(false) => {}
        }
    }
    Ok(out)
}

/// A domain as rows and tables name it.
pub fn normal(domain: &str) -> String {
    domain.trim().trim_end_matches('.').to_ascii_lowercase()
}

/// The domains that are to have an automatic certificate now: every HTTPS domain but those that
/// an uploaded certificate covers.
pub fn wanted(c: &Connection) -> Result<BTreeMap<String, Issuer>> {
    let mut domains = https_domains(c)?;
    let uploaded = super::certificates::metas(c)?;
    if !uploaded.is_empty() {
        domains.retain(|domain, issuer| {
            *issuer == Issuer::Internal
                || crate::certificates::select::select(domain, &uploaded).is_none()
        });
    }
    Ok(domains)
}

/// What an ingress machine's view says of automatic certificates (`extra`, [`VIEW_KEY`]).
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct ViewAutomatic {
    /// Of the account's key: the second half of every answer to the authority.
    #[serde(default)]
    pub fingerprint: String,
    #[serde(default)]
    pub domains: BTreeMap<String, ViewDomain>,
}

#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct ViewDomain {
    /// Its certificate, if it has one.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub id: Option<String>,
    /// What the authority wants to see on port 443 during a check.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub token: Option<String>,
    /// Signed by the cluster itself: the authority never asks for it.
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub internal: bool,
}

pub const VIEW_KEY: &str = "automatic";

pub fn view(c: &Connection) -> Result<Option<ViewAutomatic>> {
    let wanted = wanted(c)?;
    if wanted.is_empty() {
        return Ok(None);
    }
    let mut out = ViewAutomatic {
        fingerprint: account_fingerprint(c)?.unwrap_or_default(),
        domains: BTreeMap::new(),
    };
    let mut st =
        c.prepare_cached("SELECT domain, issuer, id, order_token FROM automatic_certificate")?;
    let mut rows = st.query([])?;
    while let Some(r) = rows.next()? {
        let domain: String = r.get(0)?;
        let issuer: String = r.get(1)?;
        let Some(issuer) = wanted.get(&domain).filter(|i| i.as_str() == issuer) else {
            continue;
        };
        out.domains.insert(
            domain,
            ViewDomain {
                id: r.get(2)?,
                token: r.get(3)?,
                internal: *issuer == Issuer::Internal,
            },
        );
    }
    Ok(Some(out))
}

fn account_fingerprint(c: &Connection) -> Result<Option<String>> {
    Ok(
        c.prepare_cached("SELECT fingerprint FROM acme_account ORDER BY directory LIMIT 1")?
            .query_row([], |r| r.get(0))
            .optional()?,
    )
}

/// The key of the cluster's accounts, sealed, with its fingerprint.
pub fn account_key(c: &Connection) -> Result<Option<(Sealed, String)>> {
    Ok(
        c.prepare_cached("SELECT key, fingerprint FROM acme_account ORDER BY directory LIMIT 1")?
            .query_row([], |r| Ok((Sealed(r.get(0)?), r.get(1)?)))
            .optional()?,
    )
}

/// The cluster's account at one authority.
#[derive(Clone)]
pub struct AccountRow {
    pub url: Option<String>,
    pub key: Sealed,
    pub fingerprint: String,
}

pub fn account(c: &Connection, directory: &str) -> Result<Option<AccountRow>> {
    Ok(
        c.prepare_cached("SELECT url, key, fingerprint FROM acme_account WHERE directory = ?1")?
            .query_row([directory], |r| {
                Ok(AccountRow {
                    url: r.get(0)?,
                    key: Sealed(r.get(1)?),
                    fingerprint: r.get(2)?,
                })
            })
            .optional()?,
    )
}

/// An open order as it was stored.
#[derive(Clone)]
pub struct OrderRow {
    pub url: String,
    pub key: Sealed,
    pub token: Option<String>,
}

pub fn order(c: &Connection, domain: &str) -> Result<Option<OrderRow>> {
    Ok(c.prepare_cached(
        "SELECT order_url, order_key, order_token FROM automatic_certificate
         WHERE domain = ?1 AND order_url IS NOT NULL AND order_key IS NOT NULL",
    )?
    .query_row([domain], |r| {
        Ok(OrderRow {
            url: r.get(0)?,
            key: Sealed(r.get(1)?),
            token: r.get(2)?,
        })
    })
    .optional()?)
}

pub struct RootRow {
    pub certificate: String,
    pub key: Sealed,
}

pub fn root(c: &Connection) -> Result<Option<RootRow>> {
    Ok(
        c.prepare_cached("SELECT certificate, key FROM internal_root")?
            .query_row([], |r| {
                Ok(RootRow {
                    certificate: r.get(0)?,
                    key: Sealed(r.get(1)?),
                })
            })
            .optional()?,
    )
}

/// The PEM of a certificate, the leaf first.
pub fn chain(c: &Connection, id: &str) -> Result<Option<String>> {
    Ok(c.prepare_cached(
        "SELECT p.leaf || COALESCE(i.pem, '') FROM automatic_certificate_pem p
             LEFT JOIN issuer_chain i ON i.id = p.issuer_chain WHERE p.id = ?1",
    )?
    .query_row([id], |r| r.get(0))
    .optional()?)
}

/// One certificate as an ingress machine gets it. No `Debug`: it holds the private key.
#[derive(Serialize, Deserialize)]
pub struct Delivered {
    pub chain: String,
    pub key: String,
}

/// `/peer/v1/automatic-certificates` on a voter after a read barrier: the certificates `ids`,
/// under the rule of [`super::certificates::ingress_keys`]: only for a joined ingress machine that
/// calls with its committed TLS key. An ID that no route uses any more is left out: a view can be
/// older than the certificate that took its place.
pub(crate) fn deliver(
    c: &Connection,
    machine: MachineId,
    key_id: &str,
    ids: &[String],
    data_key: &crate::auth::DataKey,
) -> Result<BTreeMap<String, Delivered>> {
    super::certificates::admitted_ingress(c, machine, key_id)?;
    if ids.len() > MAX_REQUEST {
        return Err(Error::forbidden("too many certificate IDs"));
    }
    let wanted = wanted(c)?;
    let mut out = BTreeMap::new();
    for id in ids {
        let mut st = c.prepare_cached(
            "SELECT d.domain, d.issuer, p.leaf || COALESCE(i.pem, ''), p.key
             FROM automatic_certificate d JOIN automatic_certificate_pem p ON p.id = d.id
             LEFT JOIN issuer_chain i ON i.id = p.issuer_chain WHERE d.id = ?1",
        )?;
        let found: Option<(String, String, String, Vec<u8>)> = st
            .query_row([id], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)))
            .optional()?;
        let Some((domain, issuer, chain, sealed)) = found else {
            continue;
        };
        if wanted.get(&domain).is_none_or(|i| i.as_str() != issuer) {
            continue;
        }
        let key = Sealed(sealed).open(data_key)?;
        out.insert(id.clone(), Delivered { chain, key });
    }
    Ok(out)
}

/// The domains among `rows` that a deploy still names, for the reads that show them.
pub fn shown(c: &Connection) -> Result<Vec<DomainRow>> {
    let wanted = wanted(c)?;
    let mut rows = rows(c)?;
    let known: BTreeSet<&str> = rows.iter().map(|r| r.domain.as_str()).collect();
    // A domain is asked for before the leader has looked at it once.
    let new: Vec<DomainRow> = wanted
        .iter()
        .filter(|(domain, _)| !known.contains(domain.as_str()))
        .map(|(domain, issuer)| DomainRow {
            domain: domain.clone(),
            issuer: *issuer,
            state: CertificateState::Waiting,
            cause: None,
            reason: None,
            directory: None,
            id: None,
            not_before: None,
            not_after: None,
            renew_at: None,
            window: None,
            next_try: None,
            tries: 0,
            port: None,
            checks: Vec::new(),
            warned: None,
            ordered: false,
            since: now_ms(),
            issued_at: None,
            rushed: 0,
            kept_until: None,
        })
        .collect();
    rows.retain(|r| wanted.get(&r.domain).is_some_and(|i| *i == r.issuer));
    rows.extend(new);
    rows.sort_by(|a, b| a.domain.cmp(&b.domain));
    Ok(rows)
}

/// A domain with the HTTPS routes that its automatic certificate serves.
pub struct Shown {
    pub row: DomainRow,
    /// `domain + path`, sorted.
    pub routes: Vec<String>,
}

/// [`shown`] with the routes.
pub fn shown_with_routes(c: &Connection) -> Result<Vec<Shown>> {
    let uploaded = super::certificates::metas(c)?;
    let mut routes: BTreeMap<String, Vec<String>> = BTreeMap::new();
    let mut st = c.prepare_cached("SELECT spec FROM resource WHERE kind = 'route'")?;
    for spec in st.query_map([], |r| r.get::<_, String>(0))? {
        let Ok(route) = serde_json::from_str::<Route>(&spec?) else {
            continue;
        };
        if served_by(&route, &uploaded).is_some_and(|by| by.is_none()) {
            routes
                .entry(normal(&route.domain))
                .or_default()
                .push(format!("{}{}", route.domain, route.path));
        }
    }
    Ok(shown(c)?
        .into_iter()
        .map(|row| {
            let mut routes = routes.remove(&row.domain).unwrap_or_default();
            routes.sort();
            routes.dedup();
            Shown { row, routes }
        })
        .collect())
}

/// The uploaded certificate that serves `route`, `Some(None)` when an automatic one does, and
/// `None` without HTTPS.
fn served_by<'a>(
    route: &Route,
    uploaded: &'a [CertificateMeta],
) -> Option<Option<&'a CertificateMeta>> {
    match route.https {
        Https::Bool(false) => None,
        Https::Bool(true) => Some(crate::certificates::select::select(&route.domain, uploaded)),
        Https::Named(HttpsNamed::Internal) => Some(None),
    }
}

/// The certificate of each HTTPS route of `app`, for its status.
pub fn of_app(c: &Connection, app: &str, now: Millis) -> Result<Vec<RouteCertificate>> {
    let mut st = c.prepare_cached("SELECT spec FROM resource WHERE kind = 'route' AND app = ?1")?;
    let specs: Vec<String> = st
        .query_map([app], |r| r.get(0))?
        .collect::<rusqlite::Result<_>>()?;
    if specs.is_empty() {
        return Ok(Vec::new());
    }
    let uploaded = super::certificates::metas(c)?;
    let mut out = BTreeMap::new();
    for spec in specs {
        let Ok(route) = serde_json::from_str::<Route>(&spec) else {
            continue;
        };
        let Some(by) = served_by(&route, &uploaded) else {
            continue;
        };
        let id = format!("{}{}", route.domain, route.path);
        let shown = match by {
            Some(meta) => RouteCertificate {
                route: id.clone(),
                kind: CertificateKind::Uploaded,
                state: if meta.not_after > now {
                    "ready"
                } else {
                    "expired"
                }
                .into(),
                reason: None,
                expires_at: Some(meta.not_after),
                next_try: None,
            },
            None => {
                let row = row(c, &normal(&route.domain))?;
                // The certificate of the authority serves an internal route of the same domain too.
                let kind = match row.as_ref().map(|row| row.issuer) {
                    Some(issuer) => issuer.kind(),
                    None if route.https == Https::Bool(true) => CertificateKind::Automatic,
                    None => CertificateKind::Internal,
                };
                RouteCertificate {
                    route: id.clone(),
                    kind,
                    state: row
                        .as_ref()
                        .map_or(CertificateState::Waiting, |row| row.state)
                        .as_str()
                        .into(),
                    reason: row.as_ref().and_then(|row| row.reason.clone()),
                    expires_at: row.as_ref().and_then(|row| row.not_after),
                    next_try: row.as_ref().and_then(|row| row.next_try),
                }
            }
        };
        out.insert(id, shown);
    }
    Ok(out.into_values().collect())
}

impl StateReader {
    /// [`of_app`]; nothing while an older daemon may be in the cluster: Caddy has them then.
    pub fn app_certificates(&self, app: &str) -> Result<Vec<RouteCertificate>> {
        if !self.knows_126() {
            return Ok(Vec::new());
        }
        self.read(|c| of_app(c, app, now_ms()))
    }
    pub fn acme_account(&self, directory: &str) -> Result<Option<AccountRow>> {
        self.read(|c| account(c, directory))
    }
    pub fn certificate_order(&self, domain: &str) -> Result<Option<OrderRow>> {
        self.read(|c| order(c, domain))
    }
    pub fn internal_root(&self) -> Result<Option<RootRow>> {
        self.read(root)
    }
    pub fn automatic_certificate(&self, domain: &str) -> Result<Option<DomainRow>> {
        self.read(|c| row(c, domain))
    }
    pub(crate) fn automatic_chain(&self, id: &str) -> Result<Option<String>> {
        self.read(|c| chain(c, id))
    }
    /// The joined machines that run an ingress.
    pub(crate) fn ingress_records(&self) -> Result<Vec<MachineRecord>> {
        self.read(|c| {
            let mut machines = db::machines_where(c, "WHERE joined = 1 ORDER BY id", &[])?;
            machines.retain(crate::machine::view::is_ingress);
            Ok(machines)
        })
    }
}
