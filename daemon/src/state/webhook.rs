//! Replicated authorization, cursor recovery, and retention for cluster webhooks.

use super::{StateReader, apply::Ctx, db};
use crate::error::{Error, Result};
use crate::types::*;
use rusqlite::{Connection, OptionalExtension, params};

const FENCE_KEY: &str = "webhook_term";
const SCAN_LIMIT: i64 = 256;

/// A backup restores the cursor but starts a different Raft term namespace.
pub(crate) fn reset_for_new_group(conn: &Connection) -> Result<()> {
    conn.execute("DELETE FROM webhook_claim", [])?;
    conn.execute("DELETE FROM state_meta WHERE key = ?1", [FENCE_KEY])?;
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

/// Exact names and prefix patterns select events in the current catalog.
pub(crate) fn subscribed(events: &[String], event_type: &str) -> bool {
    !events.is_empty()
        && event_type::is_public(event_type)
        && crate::events::type_matches(events, event_type)
}

fn work(conn: &Connection, webhook: &Webhook, cursor: u64) -> Result<Option<Work>> {
    let mut stmt = conn.prepare_cached(
        "SELECT seq, type, ts, data FROM event WHERE seq > ?1 ORDER BY seq LIMIT ?2",
    )?;
    let mut rows = stmt.query(params![db::i(cursor), SCAN_LIMIT])?;
    let mut end = cursor;
    while let Some(row) = rows.next()? {
        end = db::u(row.get(0)?);
        let event_type: String = row.get(1)?;
        if subscribed(&webhook.events, &event_type) {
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

/// Whether the cursor may pass from `cursor` to `through`: the events between are those of
/// one scan and none of them matches. Events committed after the leader's scan lie past
/// `through` and leave the answer as it is.
fn skippable(conn: &Connection, webhook: &Webhook, cursor: u64, through: u64) -> Result<bool> {
    let mut stmt = conn.prepare_cached(
        "SELECT seq, type FROM event WHERE seq > ?1 AND seq <= ?2 ORDER BY seq LIMIT ?3",
    )?;
    let mut rows = stmt.query(params![db::i(cursor), db::i(through), SCAN_LIMIT])?;
    let mut end = cursor;
    while let Some(row) = rows.next()? {
        end = db::u(row.get(0)?);
        if subscribed(&webhook.events, &row.get::<_, String>(1)?) {
            return Ok(false);
        }
    }
    Ok(end > cursor && end == through)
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
    let secret = webhook
        .secret
        .as_ref()
        .ok_or_else(|| Error::invalid("cluster webhook has no signing secret"))?;
    let encrypted_secret = db::get_secret(ctx.c, &secret.secret)?
        .ok_or_else(|| Error::not_found("cluster webhook secret"))?
        .ciphertext;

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
    // Every grant authorizes one HTTP attempt: the delivery log counts it here, in Raft, so
    // a new leader continues the count (at most `MAX_ATTEMPTS` across failovers).
    ctx.c.execute(
        "INSERT INTO webhook_delivery (webhook, event_seq, attempts, state, last_attempt_at, message)
         VALUES (?1, ?2, 1, 'pending', ?3, NULL)
         ON CONFLICT(webhook, event_seq) DO UPDATE SET attempts = attempts + 1, state = 'pending',
            last_attempt_at = excluded.last_attempt_at",
        params![position.webhook, db::i(event), ctx.at],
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
        if dead_letter.seq != event || dead_letter.attempts < crate::webhooks::MAX_ATTEMPTS {
            return Err(Error::invalid("invalid cluster webhook dead letter"));
        }
        ctx.c.execute(
            "INSERT INTO webhook_dead_letter (webhook, seq, attempts, error, at) VALUES (?1, ?2, ?3, ?4, ?5)
             ON CONFLICT(webhook, seq) DO NOTHING",
            params![position.webhook, db::i(event), dead_letter.attempts, dead_letter.error, ctx.at],
        )?;
    }
    let (state, message, attempts) = match dead_letter {
        None => ("delivered", None, None),
        Some(d) => ("failed", Some(d.error.as_str()), Some(d.attempts)),
    };
    ctx.c.execute(
        "INSERT INTO webhook_delivery (webhook, event_seq, attempts, state, last_attempt_at, message)
         VALUES (?1, ?2, COALESCE(?5, 1), ?3, ?6, ?4)
         ON CONFLICT(webhook, event_seq) DO UPDATE SET state = excluded.state,
            message = excluded.message, attempts = COALESCE(?5, attempts)",
        params![position.webhook, db::i(event), state, message, attempts, ctx.at],
    )?;
    set_cursor(ctx.c, &position.webhook, event)?;
    Ok(Outcome::Done)
}

/// (1.1.0) A granted attempt failed: its reason goes into the delivery log; the claim and the
/// cursor stay (the next attempt claims again).
fn attempt_failed(
    ctx: &Ctx<'_>,
    position: &WebhookPosition,
    token: LogIndex,
    event: u64,
    error: &str,
) -> Response {
    validate_position(ctx, position)?;
    let granted: bool = ctx.c.query_row(
        "SELECT EXISTS(SELECT 1 FROM webhook_claim WHERE webhook = ?1 AND term = ?2 AND revision = ?3
           AND cursor = ?4 AND event = ?5 AND token = ?6)",
        params![position.webhook, db::i(position.term), db::i(position.revision),
            db::i(position.cursor), db::i(event), db::i(token)],
        |r| r.get(0),
    )?;
    if !granted {
        return Err(Error::conflict("cluster webhook claim was superseded"));
    }
    let message: String = error.chars().take(512).collect();
    ctx.c.execute(
        "UPDATE webhook_delivery SET message = ?3 WHERE webhook = ?1 AND event_seq = ?2",
        params![position.webhook, db::i(event), message],
    )?;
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
    // (1.1.0) Delivery records are kept as long as events (7 days); the one a
    // webhook is still working on stays.
    ctx.c.execute(
        "DELETE FROM webhook_delivery WHERE state != 'pending' AND last_attempt_at < ?1",
        [cutoff],
    )?;
    Ok(Outcome::Done)
}

pub(super) fn apply(ctx: &Ctx<'_>, action: &WebhookCommand) -> Response {
    match action {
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
            if !skippable(ctx.c, &webhook, position.cursor, *through)? {
                return Err(Error::conflict("cluster webhook skip range changed"));
            }
            set_cursor(ctx.c, &position.webhook, *through)?;
            Ok(Outcome::Done)
        }
        WebhookCommand::Complete {
            position,
            token,
            event,
            dead_letter,
        } => complete(ctx, position, *token, *event, dead_letter.as_ref()),
        WebhookCommand::Trim { cutoff } => trim(ctx, *cutoff),
        WebhookCommand::Attempt {
            position,
            token,
            event,
            error,
        } => attempt_failed(ctx, position, *token, *event, error),
    }
}

/// (1.1.0) The delivery log of one cluster webhook, newest event first, events below
/// `before` (all when `None`), at most `limit` rows.
pub(crate) fn deliveries(
    conn: &Connection,
    webhook: &str,
    before: Option<u64>,
    limit: u32,
) -> Result<Vec<crate::contract::wire::Delivery>> {
    use crate::contract::wire::{Delivery, DeliveryState};
    let mut stmt = conn.prepare_cached(
        "SELECT event_seq, attempts, state, last_attempt_at, message FROM webhook_delivery
         WHERE webhook = ?1 AND event_seq < ?2 ORDER BY event_seq DESC LIMIT ?3",
    )?;
    let rows = stmt.query_map(
        params![
            webhook,
            before.map(db::i).unwrap_or(i64::MAX),
            i64::from(limit)
        ],
        |r| {
            Ok((
                r.get::<_, i64>(0)?,
                r.get::<_, i64>(1)?,
                r.get::<_, String>(2)?,
                r.get::<_, Option<i64>>(3)?,
                r.get::<_, Option<String>>(4)?,
            ))
        },
    )?;
    let mut out = Vec::new();
    for row in rows {
        let (seq, attempts, state, last_attempt_at, message) = row?;
        let seq = db::u(seq);
        out.push(Delivery {
            id: format!("{webhook}:{seq}"),
            event_id: seq,
            attempts: u32::try_from(attempts).unwrap_or(u32::MAX),
            state: match state.as_str() {
                "delivered" => DeliveryState::Delivered,
                "failed" => DeliveryState::Failed,
                _ => DeliveryState::Pending,
            },
            last_attempt_at,
            pod_id: None,
            message,
        });
    }
    Ok(out)
}

/// (1.1.0) Attempts already made for `(webhook, event)` and when the last one started: the
/// dispatcher of a new leader continues from here.
pub(crate) fn delivery_progress(
    conn: &Connection,
    webhook: &str,
    event: u64,
) -> Result<Option<(u32, Millis)>> {
    Ok(conn
        .query_row(
            "SELECT attempts, last_attempt_at FROM webhook_delivery
             WHERE webhook = ?1 AND event_seq = ?2 AND state = 'pending'",
            params![webhook, db::i(event)],
            |r| Ok((r.get::<_, i64>(0)?, r.get::<_, Option<i64>>(1)?)),
        )
        .optional()?
        .map(|(a, at)| (u32::try_from(a).unwrap_or(u32::MAX), at.unwrap_or(0))))
}

impl StateReader {
    /// (1.1.0) Attempts made for `(webhook, event)` and when the last started, while pending.
    pub(crate) fn webhook_delivery_progress(
        &self,
        webhook: &str,
        event: u64,
    ) -> Result<Option<(u32, Millis)>> {
        self.read(|conn| delivery_progress(conn, webhook, event))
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_skip_holds_when_events_follow_its_scan() {
        let c = Connection::open_in_memory().unwrap();
        c.execute_batch(
            "CREATE TABLE event (seq INTEGER PRIMARY KEY, type TEXT NOT NULL, ts INTEGER NOT NULL, data TEXT NOT NULL)",
        )
        .unwrap();
        let add = |seq: i64, kind: &str| {
            c.execute(
                "INSERT INTO event (seq, type, ts, data) VALUES (?1, ?2, 0, '{}')",
                params![seq, kind],
            )
            .unwrap();
        };
        let webhook = Webhook {
            name: "hook".into(),
            url: "https://192.0.2.1/".into(),
            events: vec!["app.created".into()],
            secret: None,
            scope: WebhookScope::Cluster,
        };
        add(1, "app.updated");
        add(2, "app.updated");
        assert!(matches!(
            work(&c, &webhook, 0).unwrap(),
            Some(Work::Skip(2))
        ));
        // Committed after the leader's scan: a matching event and another one.
        add(3, "app.created");
        add(4, "app.updated");
        assert!(skippable(&c, &webhook, 0, 2).unwrap());
        assert!(!skippable(&c, &webhook, 0, 3).unwrap());
        assert!(skippable(&c, &webhook, 3, 4).unwrap());
        assert!(!skippable(&c, &webhook, 3, 5).unwrap());
        assert!(!skippable(&c, &webhook, 2, 2).unwrap());
    }
}
