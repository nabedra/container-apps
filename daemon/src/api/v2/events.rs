//! Owner: P5. The event stream (v2.md §12, §13.1): `GET /v2/events`.
//!
//! Page mode (`follow` false or absent) answers `{"items": [Event], "next_page_token"}`, from
//! `cursor` or, without one, from the oldest retained event. Follow mode streams NDJSON §12.1
//! envelopes after `cursor` or, without one, after the newest committed event ("from now"),
//! names that starting cursor in `X-NCA-Event-Cursor`, sends an empty line after 15 s of
//! silence, and ends with an `{"error": ...}` line if trimming overtakes the reader. A cursor
//! below the retained floor is `410 cursor_expired` before any stream starts: never a silent
//! gap. `types` takes catalog types and `prefix.*` patterns (`events::parse_v2_types`).
//!
//! Every voter and standby serves the stream from its own applied copy of the replicated
//! event log, so it is as complete as the leader's; a controller outside the group relays to
//! a voter, and the relay keeps the cursor header (`http::relay`).

use super::Req;
use crate::api::http::{self, ApiResult, RequestId};
use crate::api::pagination::Pagination;
use crate::error::Error;
use crate::events::{EventLog, envelope, parse_v2_types};
use crate::v2::EVENT_CURSOR_HEADER;
use crate::v2::wire;
use axum::Extension;
use axum::body::{Body, Bytes};
use axum::http::{HeaderValue, Response, header};
use std::time::Duration;

/// An empty line after this much silence keeps idle connections and proxies open (§13).
const KEEPALIVE: Duration = Duration::from_secs(15);

/// Pagination of a cluster-wide v2 list, bound to the cluster and the log's epoch.
pub(super) fn cluster_pagination(
    r: &Req,
    scope: impl serde::Serialize,
) -> crate::Result<Pagination> {
    let (cluster, _) = super::voter(&r.ctx)?;
    let raft = cluster
        .raft
        .as_ref()
        .ok_or_else(|| Error::unavailable("this machine is not a voter"))?;
    Pagination::new(
        cluster.identity.keys.vault_key()?,
        "cluster",
        cluster.identity.cluster,
        raft.pagination_epoch(),
        scope,
        http::page_request(&r.ctx.cfg, &r.query)?,
    )
}

/// Pagination of daemon-scope events, keyed by this install's own pagination key (the one
/// the 1.0.0 local lists use). Also the daemon-local webhook lists (`webhooks::local_*`).
pub(super) fn local_pagination(r: &Req, scope: impl serde::Serialize) -> crate::Result<Pagination> {
    use rusqlite::OptionalExtension;
    const KEY: &str = "admin_pagination_local_key";
    let request = http::page_request(&r.ctx.cfg, &r.query)?;
    let identity = crate::cluster::install_id(&r.ctx.local)?;
    let key = {
        let conn = r
            .ctx
            .local
            .conn
            .lock()
            .map_err(|_| Error::internal("local.db lock poisoned"))?;
        let existing: Option<Vec<u8>> = conn
            .query_row("SELECT value FROM identity WHERE key = ?1", [KEY], |row| {
                row.get(0)
            })
            .optional()?;
        match existing {
            Some(bytes) => crate::auth::DataKey(
                bytes
                    .try_into()
                    .map_err(|_| Error::internal("invalid local pagination key"))?,
            ),
            None => {
                let key = crate::auth::DataKey::generate();
                conn.execute(
                    "INSERT INTO identity (key, value) VALUES (?1, ?2)",
                    rusqlite::params![KEY, &key.0[..]],
                )?;
                key
            }
        }
    };
    Pagination::new(&key, "daemon", identity, 0, scope, request)
}

fn parse_cursor(s: &str, what: &str) -> crate::Result<u64> {
    if s.is_empty() || !s.bytes().all(|b| b.is_ascii_digit()) {
        return Err(Error::invalid_at(what, "must be an event id"));
    }
    s.parse()
        .map_err(|_| Error::invalid_at(what, "must be an event id"))
}

/// `GET /v2/events`.
pub async fn events(rid: Option<Extension<RequestId>>, r: Req) -> ApiResult {
    let request_id = rid.map(|Extension(RequestId(id))| id).unwrap_or_default();
    let daemon = match r.query.get("scope").map(String::as_str) {
        None | Some("cluster") => false,
        Some("daemon") => true,
        Some(_) => return Err(Error::invalid_at("scope", "must be cluster or daemon").into()),
    };
    let follow = match r.query.get("follow").map(String::as_str) {
        None | Some("false") | Some("0") => false,
        Some("true") | Some("1") => true,
        Some(_) => return Err(Error::invalid_at("follow", "must be true or false").into()),
    };
    let types = parse_v2_types(r.query.get("types").map(String::as_str))?;
    let cursor = r
        .query
        .get("cursor")
        .map(|s| parse_cursor(s, "cursor"))
        .transpose()?;

    let (log, cluster_id) = if daemon {
        let cluster_id = r
            .ctx
            .cluster
            .as_ref()
            .map(|c| c.identity.cluster.to_string())
            .unwrap_or_default();
        let log = EventLog {
            raft: None,
            state: None,
            local: r.ctx.local.clone(),
        };
        (log, cluster_id)
    } else {
        let (cluster, _) = super::voter(&r.ctx)?;
        // COR-013: a page, and the "from now" start of a follow, read the log as committed,
        // not as this voter has applied it so far (an event of a write the caller already
        // saw acknowledged is never missing). A follow from a cursor needs no barrier: it
        // streams every event after it as it is applied.
        if !follow || cursor.is_none() {
            super::deploy::read_barrier(&r).await?;
        }
        (cluster.events.clone(), cluster.identity.cluster.to_string())
    };

    if !follow {
        // The token is bound to the listing (scope, types, caller), not to the request's
        // `cursor`: a request with a page token is decided by the token alone (EDGE-009).
        let scope = ("v2/events", daemon, &types, r.caller.token_id());
        let paging = if daemon {
            local_pagination(&r, scope)?
        } else {
            cluster_pagination(&r, scope)?
        };
        let limit = paging.request.limit.unwrap_or(100);
        let page = match &paging.request.page_token {
            // A continuation resumes exactly after the last event of the previous page. It is
            // never `cursor_expired`: if trimming overtook it, the traversal must restart,
            // which is what an `invalid` page token says (§1).
            Some(t) => {
                let from = parse_cursor(t, "page_token")?;
                log.page_v2(Some(from), &types, limit, daemon)
                    .map_err(|e| match e.code {
                        crate::error::ErrorCode::CursorExpired => Error::invalid_at(
                            "page_token",
                            "the events after this page token were trimmed (retention); \
                             restart the traversal",
                        ),
                        _ => e,
                    })?
            }
            None => log.page_v2(cursor, &types, limit, daemon)?,
        };
        let items: Vec<wire::Event> = page
            .items
            .iter()
            .map(|e| envelope(&cluster_id, e))
            .collect();
        return http::ok(&wire::Page {
            items,
            next_page_token: paging.next_token(page.next_page_token)?,
        });
    }

    for q in ["limit", "page_token"] {
        if r.query.contains_key(q) {
            return Err(Error::invalid_at(q, "is for page mode only (follow=false)").into());
        }
    }
    // An expired cursor is refused before the stream opens (410, never a silent gap).
    let start = match cursor {
        Some(c) => {
            log.check_cursor_v2(c, daemon)?;
            c
        }
        None => log.head(daemon)?,
    };
    let rx = log.watch_v2(start, types, daemon);
    let stream = futures_util::stream::unfold(Some(rx), move |rx| {
        let cluster_id = cluster_id.clone();
        let request_id = request_id.clone();
        async move {
            let mut rx = rx?;
            let item = match tokio::time::timeout(KEEPALIVE, rx.recv()).await {
                Err(_) => {
                    return Some((Ok::<_, std::io::Error>(Bytes::from_static(b"\n")), Some(rx)));
                }
                Ok(item) => item?,
            };
            let (line, next) = match item {
                Ok(e) => (serde_json::to_vec(&envelope(&cluster_id, &e)), Some(rx)),
                // The error line ends the stream (§13).
                Err(e) => (serde_json::to_vec(&e.body(&request_id)), None),
            };
            let mut bytes = line.unwrap_or_default();
            bytes.push(b'\n');
            Some((Ok::<_, std::io::Error>(Bytes::from(bytes)), next))
        }
    });
    let mut resp = Response::new(Body::from_stream(stream));
    resp.headers_mut().insert(
        header::CONTENT_TYPE,
        HeaderValue::from_static("application/x-ndjson"),
    );
    resp.headers_mut().insert(
        EVENT_CURSOR_HEADER,
        HeaderValue::from_str(&start.to_string()).map_err(Error::internal)?,
    );
    Ok(resp)
}
