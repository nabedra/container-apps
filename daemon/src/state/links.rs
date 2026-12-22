//! (1.2.5) Cluster links (`plans/1.2.5/README.md`, "The link in the state"): one `link` row for
//! each website that controls this cluster, and beside it a `token` row with the same id.
//!
//! The token row says what the link may do: its scope and, for `deploy`, its workloads, read by
//! the same checks as an API key's. It is no key: its hash is random bytes, not the digest of
//! anything, so no bearer matches it; `GET /v3/tokens` leaves it out and `DELETE
//! /v3/tokens/{id}` does not know it (`state::tokens`). [`put`] writes both rows, [`remove`]
//! deletes both. A backup holds neither (`cluster::strip_credentials`), so a restored cluster is
//! under no website's control.
//!
//! **Older daemons.** A daemon before [`SINCE`] can decode none of the three commands: as a
//! follower it refuses the entry and everything after it, and with the entry in its own log it
//! does not start again. So the leader proposes none of them while such a daemon may be in the
//! cluster ([`StateReader::links_unknown_to`], asked in `raft::write_entry_at`, which every
//! proposal passes).

use super::apply::Ctx;
use super::{StateReader, db, tokens};
use crate::error::{Error, Result};
use crate::types::*;
use crate::v2::wire::Scope;
use rusqlite::{Connection, OptionalExtension, Row, params};
use std::cmp::Ordering;

/// What the id of a link, and of its token row, starts with.
pub const ID_PREFIX: &str = "link_";
/// The first version whose daemons know the link commands.
const SINCE: &str = "1.2.5";

/// One link, its secrets sealed with the cluster data key.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct LinkRow {
    pub id: String,
    /// The website's one route.
    pub url: String,
    /// The website's name for this cluster.
    pub name: Option<String>,
    /// The token's code, sealed; `None` once the website accepted the link's key.
    pub code: Option<Vec<u8>>,
    /// The key the cluster made for the website, sealed: 32 bytes.
    pub key: Vec<u8>,
    pub state: LinkState,
    pub reason: Option<String>,
    pub last_answer_at: Option<Millis>,
    pub created_at: Millis,
}

const COLUMNS: &str = "id, url, name, code, key, state, reason, last_answer_at, created_at";

fn from_row(r: &Row<'_>) -> rusqlite::Result<LinkRow> {
    let state: String = r.get(5)?;
    Ok(LinkRow {
        id: r.get(0)?,
        url: r.get(1)?,
        name: r.get(2)?,
        code: r.get(3)?,
        key: r.get(4)?,
        state: LinkState::parse(&state).ok_or_else(|| {
            rusqlite::Error::FromSqlConversionFailure(
                5,
                rusqlite::types::Type::Text,
                format!("unknown link state {state:?}").into(),
            )
        })?,
        reason: r.get(6)?,
        last_answer_at: r.get(7)?,
        created_at: r.get(8)?,
    })
}

// ───────────────────────────── commands ─────────────────────────────

/// What `PutLink` carries.
pub(crate) struct NewLink<'a> {
    pub id: &'a str,
    pub url: &'a str,
    pub name: Option<&'a str>,
    pub code_hash: &'a [u8],
    pub code: &'a [u8],
    pub key: &'a [u8],
    pub token_hash: &'a [u8],
    pub scope: &'a str,
    pub workloads: &'a [String],
}

/// `PutLink`: the link and its token row. `applied: false` when a link of the same token
/// exists: nothing changes, and [`by_code_hash`] finds it.
pub(crate) fn put(ctx: &Ctx<'_>, link: &NewLink<'_>) -> Response {
    let hex = link.id.strip_prefix(ID_PREFIX).unwrap_or_default();
    let valid = hex.len() == 12
        && hex.bytes().all(|b| b.is_ascii_hexdigit())
        && !link.url.is_empty()
        && link.code_hash.len() == 32
        && !link.code.is_empty()
        && !link.key.is_empty();
    if !valid {
        return Err(Error::invalid("bad link"));
    }
    if by_code_hash(ctx.c, link.code_hash)?.is_some() {
        return Ok(Outcome::Applied { applied: false });
    }
    let scope = tokens::parse_scope(link.scope)
        .filter(|s| !matches!(s, Scope::JoinAsWorker | Scope::JoinAsController))
        .ok_or_else(|| Error::invalid(format!("a link cannot have scope {:?}", link.scope)))?;
    let labels = if scope == Scope::Deploy {
        crate::v3::deployment_grants(ctx.c, link.workloads)?
    } else {
        Labels::new()
    };
    tokens::put_token(
        ctx,
        &TokenId(link.id.to_string()),
        link.token_hash,
        crate::auth::Role::of_scope(scope).as_str(),
        None,
        None,
        None,
        Some(&TokenV2 {
            scope: scope.as_str().to_string(),
            state: TokenState::Active,
            labels,
            created_by: None,
            pending_until: None,
            sealed_response: None,
            run: None,
        }),
    )?;
    ctx.c.execute(
        "INSERT INTO link (id, url, name, code_hash, code, key, state, created_at)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8)",
        params![
            link.id,
            link.url,
            link.name,
            link.code_hash,
            link.code,
            link.key,
            LinkState::Connecting.as_str(),
            ctx.at
        ],
    )?;
    Ok(Outcome::Applied { applied: true })
}

/// `SetLinkState`: what the leader learnt from the website. `connected` clears the code, which
/// the website has taken. `last_answer_at` never goes back. A link removed meanwhile stays
/// removed (`applied: false`).
pub(crate) fn set_state(
    ctx: &Ctx<'_>,
    id: &str,
    state: LinkState,
    reason: Option<&str>,
    last_answer_at: Option<Millis>,
    connected: bool,
) -> Response {
    let n = ctx.c.execute(
        "UPDATE link SET state = ?2, reason = ?3,
             last_answer_at = CASE WHEN ?4 IS NULL OR last_answer_at > ?4
                                   THEN last_answer_at ELSE ?4 END,
             code = CASE WHEN ?5 THEN NULL ELSE code END
         WHERE id = ?1",
        params![id, state.as_str(), reason, last_answer_at, connected],
    )?;
    Ok(Outcome::Applied { applied: n > 0 })
}

/// `RemoveLink`: the link and its token row. `applied` is whether there was one.
pub(crate) fn remove(ctx: &Ctx<'_>, id: &str) -> Response {
    let n = ctx.c.execute("DELETE FROM link WHERE id = ?1", [id])?;
    if n > 0 {
        ctx.c.execute("DELETE FROM token WHERE id = ?1", [id])?;
    }
    Ok(Outcome::Applied { applied: n > 0 })
}

// ───────────────────────────── reads ─────────────────────────────

fn by_code_hash(c: &Connection, code_hash: &[u8]) -> Result<Option<LinkRow>> {
    Ok(
        c.prepare_cached(&format!("SELECT {COLUMNS} FROM link WHERE code_hash = ?1"))?
            .query_row([code_hash], from_row)
            .optional()?,
    )
}

impl StateReader {
    /// Every link, by id: what the leader keeps a loop for.
    pub fn links(&self) -> Result<Vec<LinkRow>> {
        self.read(|c| {
            let mut st = c.prepare_cached(&format!("SELECT {COLUMNS} FROM link ORDER BY id"))?;
            let rows = st.query_map([], from_row)?;
            Ok(rows.collect::<rusqlite::Result<_>>()?)
        })
    }

    pub fn link(&self, id: &str) -> Result<Option<LinkRow>> {
        self.read(|c| {
            Ok(
                c.prepare_cached(&format!("SELECT {COLUMNS} FROM link WHERE id = ?1"))?
                    .query_row([id], from_row)
                    .optional()?,
            )
        })
    }

    /// The link of a token, by `link::token::LinkToken::code_hash`.
    pub fn link_by_code_hash(&self, code_hash: &[u8]) -> Result<Option<LinkRow>> {
        self.read(|c| by_code_hash(c, code_hash))
    }

    /// `GET /v3/links`: by id; `page_token` is the last id served.
    pub fn links_page(&self, page: &PageRequest) -> Result<Page<LinkRow>> {
        let limit = db::limit(page);
        let after = page.page_token.clone().unwrap_or_default();
        self.read(|c| {
            let mut st = c.prepare_cached(&format!(
                "SELECT {COLUMNS} FROM link WHERE id > ?1 ORDER BY id LIMIT ?2"
            ))?;
            let rows = st.query_map(params![after, i64::from(limit + 1)], from_row)?;
            let mut items = rows.collect::<rusqlite::Result<Vec<_>>>()?;
            let next_page_token = if items.len() > limit as usize {
                items.truncate(limit as usize);
                items.last().map(|l| l.id.clone())
            } else {
                None
            };
            Ok(Page {
                items,
                next_page_token,
            })
        })
    }

    /// A version that a daemon of this cluster may run now and that does not know the link
    /// commands; `None` when every daemon knows them. The versions are those the joined
    /// machines reported and, until an update is over, those it started from (a machine that
    /// moved may have gone back). Versions only go up, so a state read a moment ago can only
    /// refuse too much.
    pub fn links_unknown_to(&self) -> Result<Option<String>> {
        Ok(self.daemon_versions()?.into_iter().find(|v| {
            v != crate::VERSION
                && !matches!(
                    crate::update::release::compare(v, SINCE),
                    Some(Ordering::Equal | Ordering::Greater)
                )
        }))
    }
}
