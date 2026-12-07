//! Replicated authorization, cursor recovery, and retention for cluster webhooks.

use super::{StateReader, apply::Ctx, blueprint, db};
use crate::error::{Error, Result};
use crate::types::*;
use rusqlite::{Connection, OptionalExtension, params};
use std::collections::{BTreeMap, BTreeSet};

const PROTOCOL_KEY: &str = "webhook_protocol";
const FENCE_KEY: &str = "webhook_term";
const SCAN_LIMIT: i64 = 256;
// Old leaders committed a dead letter after eight attempts. Applying those
// entries must keep producing the same result during replay or an upgrade.
const LEGACY_DEAD_LETTER_ATTEMPTS: u32 = 8;

pub(super) fn protocol_active(conn: &Connection) -> Result<bool> {
    match db::meta_get(conn, PROTOCOL_KEY)? {
        0 => Ok(false),
        1 => Ok(true),
        version => Err(Error::unavailable(format!(
            "unsupported webhook protocol {version}"
        ))),
    }
}

pub(super) fn require_legacy(conn: &Connection) -> Result<()> {
    if protocol_active(conn)? {
        return Err(Error::conflict("legacy webhook commands are disabled"));
    }
    Ok(())
}

/// A backup restores the cursor but starts a different Raft term namespace.
pub(crate) fn reset_for_new_group(conn: &Connection) -> Result<()> {
    if protocol_active(conn)? {
        conn.execute("DELETE FROM webhook_claim", [])?;
        conn.execute("DELETE FROM state_meta WHERE key = ?1", [FENCE_KEY])?;
    }
    Ok(())
}

pub(super) fn validate_subscription(conn: &Connection, webhook: &Webhook) -> Result<()> {
    if protocol_active(conn)? {
        if webhook.scope != WebhookScope::Cluster {
            return Err(Error::invalid("blueprint webhooks have cluster scope"));
        }
        if webhook.events.iter().any(|event| event.contains('*')) {
            return Err(Error::invalid(
                "cluster webhook event filters must use exact names",
            ));
        }
    }
    Ok(())
}

fn cursor(conn: &Connection, webhook: &str) -> Result<Option<u64>> {
    let cursor = conn
        .query_row(
            "SELECT seq FROM webhook_cursor WHERE webhook = ?1",
            [webhook],
            |r| r.get::<_, i64>(0),
        )
        .optional()?;
    cursor
        .map(|seq| {
            u64::try_from(seq)
                .map_err(|_| Error::internal(format!("negative cursor for webhook {webhook}")))
        })
        .transpose()
}

fn set_cursor(conn: &Connection, name: &str, position: u64) -> Result<()> {
    conn.execute(
        "INSERT INTO webhook_cursor (webhook, seq) VALUES (?1, ?2)
         ON CONFLICT(webhook) DO UPDATE SET seq = excluded.seq",
        params![name, db::i(position)],
    )?;
    Ok(())
}

fn catalog(conn: &Connection) -> Result<BTreeSet<String>> {
    let mut names: BTreeSet<String> = event_type::ALL
        .iter()
        .map(|name| (*name).to_owned())
        .collect();
    let mut stmt = conn.prepare("SELECT DISTINCT type FROM event")?;
    for name in stmt.query_map([], |row| row.get::<_, String>(0))? {
        names.insert(name?);
    }
    Ok(names)
}

fn normalize_events(webhook: &Webhook, known: &BTreeSet<String>) -> Vec<String> {
    if webhook.events.iter().any(|event| event == "*") {
        return Vec::new();
    }
    let mut normalized = BTreeSet::new();
    for filter in &webhook.events {
        if filter.ends_with(".*") {
            normalized.extend(
                known
                    .iter()
                    .filter(|name| crate::events::type_matches(std::slice::from_ref(filter), name))
                    .cloned(),
            );
        } else {
            normalized.insert(filter.to_owned());
        }
    }
    normalized.into_iter().collect()
}

/// Preserve historical revisions while restoring their legacy wildcard subscriptions
/// as exact subscriptions in the active protocol.
pub(super) fn normalize_rollback(conn: &Connection, bp: &mut Blueprint) -> Result<()> {
    if protocol_active(conn)? && bp.webhooks.iter().any(has_wildcard) {
        let known = catalog(conn)?;
        for webhook in bp
            .webhooks
            .iter_mut()
            .filter(|webhook| has_wildcard(webhook))
        {
            webhook.events = normalized_filter(webhook, &known)?;
        }
    }
    Ok(())
}

fn has_wildcard(webhook: &Webhook) -> bool {
    webhook.events.iter().any(|event| event.contains('*'))
}

fn normalized_filter(webhook: &Webhook, known: &BTreeSet<String>) -> Result<Vec<String>> {
    let normalized = normalize_events(webhook, known);
    if normalized.is_empty() && !webhook.events.iter().any(|event| event == "*") {
        return Err(Error::conflict(format!(
            "webhook {} has a legacy filter with no exact expansion",
            webhook.name
        )));
    }
    if normalized.iter().any(|event| event.contains('*')) {
        return Err(Error::conflict(format!(
            "webhook {} has an invalid legacy filter",
            webhook.name
        )));
    }
    Ok(normalized)
}

fn migrations(conn: &Connection) -> Result<Vec<(super::ResourceRow, Webhook)>> {
    let mut result = Vec::new();
    let mut known = None;
    for row in db::list_kind_app(conn, Kind::Webhook, "")? {
        let mut webhook: Webhook = db::typed(&row)?;
        if webhook.scope == WebhookScope::Cluster && has_wildcard(&webhook) {
            let known = match &known {
                Some(known) => known,
                None => known.insert(catalog(conn)?),
            };
            webhook.events = normalized_filter(&webhook, known)?;
            result.push((row, webhook));
        }
    }
    Ok(result)
}

fn activate(ctx: &Ctx<'_>, membership_idx: LogIndex) -> Response {
    if protocol_active(ctx.c)? {
        return Ok(Outcome::Done);
    }
    if ctx.membership_idx != Some(membership_idx) {
        return Err(Error::conflict(
            "Raft membership changed before webhook activation",
        ));
    }

    let floor = db::u(db::meta_get(ctx.c, "event_floor")?).saturating_sub(1);
    let high = db::u(db::meta_get(ctx.c, "event_seq")?);
    for row in db::list_kind_app(ctx.c, Kind::Webhook, "")? {
        let webhook: Webhook = db::typed(&row)?;
        if webhook.scope != WebhookScope::Cluster {
            continue;
        }
        match cursor(ctx.c, &row.name)? {
            Some(seq) if seq >= floor && seq <= high => {}
            Some(_) => {
                return Err(Error::conflict(format!(
                    "unsafe legacy cursor for webhook {}",
                    row.name
                )));
            }
            None => {
                set_cursor(ctx.c, &row.name, floor)?;
                tracing::warn!(webhook = %row.name, cursor = floor, "restored missing cluster webhook cursor");
            }
        }
    }
    let changed = migrations(ctx.c)?;
    for (row, webhook) in &changed {
        db::write_resource(
            ctx.c,
            Kind::Webhook,
            "",
            &row.name,
            &serde_json::to_value(webhook)?,
            row.generation.saturating_add(1),
        )?;
    }
    if !changed.is_empty() {
        blueprint::revision_after_change(ctx)?;
    }
    db::meta_set(ctx.c, PROTOCOL_KEY, 1)?;
    Ok(Outcome::Done)
}

fn fenced(ctx: &Ctx<'_>, term: u64) -> Result<()> {
    if term == 0 || ctx.term != term || db::u(db::meta_get(ctx.c, FENCE_KEY)?) != term {
        return Err(Error::conflict("stale cluster webhook dispatch term"));
    }
    Ok(())
}

fn subscription(conn: &Connection, name: &str) -> Result<Option<(super::ResourceRow, Webhook)>> {
    let Some(row) = db::get_resource(conn, Kind::Webhook, "", name)? else {
        return Ok(None);
    };
    let webhook: Webhook = db::typed(&row)?;
    Ok((webhook.scope == WebhookScope::Cluster).then_some((row, webhook)))
}

fn validate_position(ctx: &Ctx<'_>, position: &WebhookPosition) -> Result<Webhook> {
    fenced(ctx, position.term)?;
    let Some((row, webhook)) = subscription(ctx.c, &position.webhook)? else {
        return Err(Error::conflict("cluster webhook was deleted"));
    };
    if row.version != position.revision
        || cursor(ctx.c, &position.webhook)? != Some(position.cursor)
    {
        return Err(Error::conflict(
            "cluster webhook configuration or cursor changed",
        ));
    }
    Ok(webhook)
}

#[derive(Debug)]
pub(crate) enum Work {
    Deliver(Event),
    Skip(u64),
}

fn work(conn: &Connection, webhook: &Webhook, cursor: u64) -> Result<Option<Work>> {
    let mut stmt = conn.prepare_cached(
        "SELECT seq, type, ts, data FROM event WHERE seq > ?1 ORDER BY seq LIMIT ?2",
    )?;
    let mut rows = stmt.query(params![db::i(cursor), SCAN_LIMIT])?;
    let mut end = cursor;
    while let Some(row) = rows.next()? {
        end = db::u(row.get(0)?);
        let event_type = row.get(1)?;
        if webhook.events.is_empty() || webhook.events.contains(&event_type) {
            return Ok(Some(Work::Deliver(Event {
                seq: end,
                event_type,
                ts: row.get(2)?,
                data: serde_json::from_str(&row.get::<_, String>(3)?)?,
            })));
        }
    }
    Ok((end > cursor).then_some(Work::Skip(end)))
}

fn claim(ctx: &Ctx<'_>, position: &WebhookPosition, event: u64) -> Response {
    let webhook = validate_position(ctx, position)?;
    let Some(Work::Deliver(selected)) = work(ctx.c, &webhook, position.cursor)? else {
        return Err(Error::conflict(
            "cluster webhook has no matching event in this scan",
        ));
    };
    if selected.seq != event {
        return Err(Error::conflict("cluster webhook event changed"));
    }
    let encrypted_secret = webhook
        .secret
        .as_ref()
        .map(|secret| {
            db::get_secret(ctx.c, &secret.secret)?
                .map(|row| row.ciphertext)
                .ok_or_else(|| Error::not_found("cluster webhook secret"))
        })
        .transpose()?;

    ctx.c.execute(
        "INSERT INTO webhook_claim (webhook, term, revision, cursor, event, token)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6)
         ON CONFLICT(webhook) DO UPDATE SET term = excluded.term, revision = excluded.revision,
            cursor = excluded.cursor, event = excluded.event, token = excluded.token",
        params![
            position.webhook,
            db::i(position.term),
            db::i(position.revision),
            db::i(position.cursor),
            db::i(event),
            db::i(ctx.idx)
        ],
    )?;
    Ok(Outcome::WebhookGranted {
        grant: Box::new(WebhookGrant {
            token: ctx.idx,
            webhook,
            event: selected,
            encrypted_secret,
        }),
    })
}

fn complete(
    ctx: &Ctx<'_>,
    position: &WebhookPosition,
    token: LogIndex,
    event: u64,
    dead_letter: Option<&DeadLetter>,
) -> Response {
    validate_position(ctx, position)?;
    // The global fence is advanced only after this entry if it belongs to
    // an inherited old-term prefix. An old acknowledgement there stays valid.
    let matched = ctx.c.execute(
        "DELETE FROM webhook_claim
         WHERE webhook = ?1 AND term = ?2 AND revision = ?3 AND cursor = ?4 AND event = ?5 AND token = ?6",
        params![position.webhook, db::i(position.term), db::i(position.revision), db::i(position.cursor),
            db::i(event), db::i(token)],
    )?;
    if matched != 1 {
        return Err(Error::conflict("cluster webhook claim was superseded"));
    }
    if let Some(dead_letter) = dead_letter {
        if dead_letter.seq != event || dead_letter.attempts < LEGACY_DEAD_LETTER_ATTEMPTS {
            return Err(Error::invalid("invalid cluster webhook dead letter"));
        }
        ctx.c.execute(
            "INSERT INTO webhook_dead_letter (webhook, seq, attempts, error, at) VALUES (?1, ?2, ?3, ?4, ?5)
             ON CONFLICT(webhook, seq) DO NOTHING",
            params![position.webhook, db::i(event), dead_letter.attempts, dead_letter.error, ctx.at],
        )?;
    }
    set_cursor(ctx.c, &position.webhook, event)?;
    Ok(Outcome::Done)
}

fn trim(ctx: &Ctx<'_>, cutoff: Millis) -> Response {
    // All bounds are exclusive. A prefix can end at high-water + 1 even
    // if the events table is already empty. Never remove a fresh hole.
    let high = db::meta_get(ctx.c, "event_seq")?;
    let floor = db::meta_get(ctx.c, "event_floor")?;
    let max = high.saturating_add(1);
    let fresh: Option<i64> = ctx.c.query_row(
        "SELECT MIN(seq) FROM event WHERE ts >= ?1",
        [cutoff],
        |row| row.get(0),
    )?;
    let mut bound = max.min(fresh.unwrap_or(max));
    for row in db::list_kind_app(ctx.c, Kind::Webhook, "")? {
        let webhook: Webhook = db::typed(&row)?;
        if webhook.scope == WebhookScope::Cluster {
            let seq = cursor(ctx.c, &row.name)?.ok_or_else(|| {
                Error::conflict(format!("cluster webhook {} has no cursor", row.name))
            })?;
            bound = bound.min(db::i(seq.saturating_add(1)));
        }
    }
    if bound > floor {
        ctx.c.execute("DELETE FROM event WHERE seq < ?1", [bound])?;
        db::meta_set(ctx.c, "event_floor", bound)?;
    }
    Ok(Outcome::Done)
}

pub(super) fn apply(ctx: &Ctx<'_>, action: &WebhookCommand) -> Response {
    if let WebhookCommand::Activate { membership_idx } = action {
        return activate(ctx, *membership_idx);
    }
    if !protocol_active(ctx.c)? {
        return Err(Error::conflict("cluster webhook protocol is inactive"));
    }
    match action {
        WebhookCommand::Activate { .. } => unreachable!(),
        WebhookCommand::Fence { term } => {
            if *term == 0 || ctx.term != *term || db::u(db::meta_get(ctx.c, FENCE_KEY)?) > *term {
                return Err(Error::conflict("invalid cluster webhook dispatch fence"));
            }
            db::meta_set(ctx.c, FENCE_KEY, db::i(*term))?;
            Ok(Outcome::Done)
        }
        WebhookCommand::Claim { position, event } => claim(ctx, position, *event),
        WebhookCommand::Skip { position, through } => {
            let webhook = validate_position(ctx, position)?;
            match work(ctx.c, &webhook, position.cursor)? {
                Some(Work::Skip(end)) if end == *through => {
                    set_cursor(ctx.c, &position.webhook, end)?;
                    Ok(Outcome::Done)
                }
                _ => Err(Error::conflict("cluster webhook skip range changed")),
            }
        }
        WebhookCommand::Complete {
            position,
            token,
            event,
            dead_letter,
        } => complete(ctx, position, *token, *event, dead_letter.as_ref()),
        WebhookCommand::Trim { cutoff } => trim(ctx, *cutoff),
    }
}

impl StateReader {
    pub fn webhook_protocol_active(&self) -> Result<bool> {
        self.read(protocol_active)
    }

    pub(crate) fn webhook_filter_migrations(&self) -> Result<BTreeMap<String, Vec<String>>> {
        self.read(|conn| {
            Ok(migrations(conn)?
                .into_iter()
                .map(|(row, webhook)| (row.name, webhook.events))
                .collect())
        })
    }

    pub(crate) fn cluster_webhook_work(
        &self,
        name: &str,
        term: u64,
    ) -> Result<Option<(WebhookPosition, Work)>> {
        self.read(|conn| {
            let Some((row, webhook)) = subscription(conn, name)? else {
                return Ok(None);
            };
            let cursor = cursor(conn, name)?
                .ok_or_else(|| Error::conflict(format!("cluster webhook {name} has no cursor")))?;
            Ok(work(conn, &webhook, cursor)?.map(|work| {
                (
                    WebhookPosition {
                        webhook: name.to_owned(),
                        revision: row.version,
                        cursor,
                        term,
                    },
                    work,
                )
            }))
        })
    }
}
