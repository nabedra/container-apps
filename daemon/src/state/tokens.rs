//! Owner: P1 (credentials). Token commands: `PutToken`, `RevokeToken` (moved from
//! `machines.rs` by P0), `ConfirmToken`, `ExpirePendingTokens`, the leader's [`TokenGcTask`]
//! that deletes unconfirmed tokens (v2.md §11.6), the token reads of the admin API, and the
//! per-run handler key primitives.
//!
//! ## Token rows (change-map 2.2)
//!
//! `token(id, hash, role, expires_at, uses_left, scope, state, labels, created_by,
//! pending_until, sealed_response, run)`. `hash` is SHA-256 of the key's secret (an `nca_v1`
//! key) or of the whole bearer string (a join token, a 1.0.0 token). `role` keeps the 1.0.0
//! role name of the scope (`auth::Role::of_scope`) so the enrolment rules read it unchanged;
//! `scope` is the v2 scope (`NULL` for rows written by 1.0.0, whose scope is derived from
//! `role`). The complete key or token is never stored.
//!
//! ## Two-step issuance (v2.md §11.6)
//!
//! `POST /v2/tokens` and `POST /v2/machines:invite` write the row `inactive` with
//! `pending_until = now + 5 min`, `created_by` = the caller's token id, and
//! `sealed_response` = the complete issuance answer (value and bootstrap included) sealed
//! with the cluster data key. Nothing accepts an inactive token. `ConfirmToken` by the same
//! caller makes it `active`. The leader's [`TokenGcTask`] proposes `ExpirePendingTokens`,
//! which deletes rows still inactive after `pending_until` and drops the sealed answer once
//! the 24-hour idempotency window of the request has passed. A retry of the issuing request
//! with the same `Idempotency-Key` replays the sealed answer to the same caller
//! (`api/v2/tokens.rs`).
//!
//! ## Per-run handler keys (change-map 2.6, v2.md §15)
//!
//! The handlers package calls these; nothing else writes `token.run`:
//!
//! 1. On the leader: `auth::keys::issue_run_key(cluster_id, ca_pem, data_key)` generates the
//!    key and returns a [`HandlerRunKey`] `{token, hash, sealed}`: the complete key sealed with
//!    the cluster data key, so no plaintext enters the Raft log. It goes into
//!    `Command::StartHandlerRun { key, .. }`.
//! 2. In that command's apply: [`put_run_key`]`(ctx, &key, scope, run, expires_at)` writes the
//!    row `active` with `run` set; `scope` is `infrastructure` or `read` (anything else is
//!    refused); `expires_at` = start + timeout + 60 s (v2.md §15).
//! 3. On the controller starting an attempt: [`StateReader::run_key_sealed`]`(run)` and
//!    `auth::keys::open_run_key(data_key, &sealed)` give `NCA_API_KEY`.
//! 4. When the run ends, in the apply of the command that ends it (`AckHandler`):
//!    [`revoke_run_keys`]`(ctx, run)` deletes the key. `ExpirePendingTokens` also deletes
//!    expired run keys, so a missed revocation cannot leave a usable key behind.
//!
//! A run key authenticates like any key; `api::v2::scope::caller` names its run. It is not
//! listed by `GET /v2/tokens` and cannot be confirmed.

use super::apply::Ctx;
use super::{StateReader, TokenRow, db};
use crate::error::{Error, Result};
use crate::types::*;
use crate::v2::wire::Scope;
use rusqlite::{Connection, OptionalExtension, Row, params};

/// How long an issued token waits for its confirmation (v2.md §11.6).
pub const PENDING_MS: Millis = 5 * 60_000;
/// How long the sealed issuance answer is kept for an idempotent retry (v2.md §6.1).
pub const REPLAY_WINDOW_MS: Millis = 24 * 60 * 60_000;

/// One `token` row with its v2 columns. `Debug` shows no secret (the row holds none; the
/// sealed answer is not read here).
#[derive(Clone, Debug, PartialEq)]
pub struct TokenRecord {
    pub id: TokenId,
    pub hash: Vec<u8>,
    pub role: String,
    pub expires_at: Option<Millis>,
    pub uses_left: Option<u32>,
    /// The v2 scope column (`None` on rows written by 1.0.0).
    pub scope_column: Option<String>,
    pub state: TokenState,
    pub labels: Labels,
    pub created_by: Option<TokenId>,
    pub pending_until: Option<Millis>,
    pub run: Option<String>,
}

impl TokenRecord {
    /// The 1.0.0 view of the row.
    pub fn row(&self) -> TokenRow {
        TokenRow {
            id: self.id.clone(),
            hash: self.hash.clone(),
            role: self.role.clone(),
            expires_at: self.expires_at,
            uses_left: self.uses_left,
        }
    }

    /// The v2 scope: the column, else derived from a built-in 1.0.0 role.
    pub fn scope(&self) -> Option<Scope> {
        match self.scope_column.as_deref() {
            Some(s) => parse_scope(s),
            None => crate::auth::Role::parse(&self.role).scope(),
        }
    }

    pub fn expired(&self, now: Millis) -> bool {
        self.expires_at.is_some_and(|at| at <= now)
    }

    /// Accepted as an API credential at `now`: active and unexpired.
    pub fn usable(&self, now: Millis) -> bool {
        self.state == TokenState::Active && !self.expired(now)
    }
}

/// A v2 scope from its wire name.
pub fn parse_scope(s: &str) -> Option<Scope> {
    Some(match s {
        "admin" => Scope::Admin,
        "read" => Scope::Read,
        "infrastructure" => Scope::Infrastructure,
        "join-as-worker" => Scope::JoinAsWorker,
        "join-as-controller" => Scope::JoinAsController,
        _ => return None,
    })
}

fn is_join(scope: Scope) -> bool {
    matches!(scope, Scope::JoinAsWorker | Scope::JoinAsController)
}

const RECORD_COLUMNS: &str =
    "id, hash, role, expires_at, uses_left, scope, state, labels, created_by, pending_until, run";

fn record_from_row(r: &Row<'_>) -> rusqlite::Result<TokenRecord> {
    let uses: Option<i64> = r.get(4)?;
    let state: String = r.get(6)?;
    let labels: String = r.get(7)?;
    let created_by: Option<String> = r.get(8)?;
    Ok(TokenRecord {
        id: TokenId(r.get(0)?),
        hash: r.get(1)?,
        role: r.get(2)?,
        expires_at: r.get(3)?,
        uses_left: uses.map(|v| u32::try_from(v.max(0)).unwrap_or(u32::MAX)),
        scope_column: r.get(5)?,
        // Anything but `inactive` is the default `active` of a 1.0.0 row.
        state: if state == "inactive" {
            TokenState::Inactive
        } else {
            TokenState::Active
        },
        labels: serde_json::from_str(&labels).unwrap_or_default(),
        created_by: created_by.map(TokenId),
        pending_until: r.get(9)?,
        run: r.get(10)?,
    })
}

fn get_record(c: &Connection, id: &TokenId) -> Result<Option<TokenRecord>> {
    Ok(c.query_row(
        &format!("SELECT {RECORD_COLUMNS} FROM token WHERE id = ?1"),
        [&id.0],
        record_from_row,
    )
    .optional()?)
}

fn state_str(s: TokenState) -> &'static str {
    match s {
        TokenState::Active => "active",
        TokenState::Inactive => "inactive",
    }
}

// ───────────────────────────── commands ─────────────────────────────

#[allow(clippy::too_many_arguments)]
pub(crate) fn put_token(
    ctx: &Ctx<'_>,
    id: &TokenId,
    hash: &[u8],
    role: &str,
    expires_at: Option<Millis>,
    uses_left: Option<u32>,
    scoped_role: Option<&ScopedRoleBinding>,
    v2: Option<&TokenV2>,
) -> Response {
    if let Some(v2) = v2 {
        return put_v2_token(ctx, id, hash, role, expires_at, uses_left, scoped_role, v2);
    }
    if id.0.is_empty() || id.0.len() > 64 || hash.is_empty() {
        return Err(Error::invalid("bad token"));
    }
    let builtin = matches!(role, "admin" | "read" | "join" | "join-control-plane");
    let role_row = if builtin {
        None
    } else {
        Some(
            db::get_resource(ctx.c, Kind::Role, "", role)?
                .ok_or_else(|| Error::invalid(format!("unknown role {role:?}")))?,
        )
    };
    if db::get_token(ctx.c, id)?.is_some() {
        return Err(Error::conflict(format!("token {id} exists")));
    }
    if let Some(binding) = scoped_role {
        let current =
            role_row.ok_or_else(|| Error::invalid("scoped binding requires a custom role"))?;
        if ctx.membership_idx != Some(binding.membership_idx)
            || current.version != binding.role_version
        {
            return Err(Error::conflict(
                "Raft membership or role changed before token binding",
            ));
        }
        let spec: crate::types::Role = db::typed(&current)?;
        crate::auth::roles::Grants::parse(&spec.permissions)?;
        let epoch = db::track_role_version(ctx.c, role, Some(current.version), current.version)?;
        db::meta_set(ctx.c, &db::role_token_key(id), epoch)?;
        db::meta_set(ctx.c, db::SCOPED_ROLE_PROTOCOL, 1)?;
    }
    ctx.c.execute(
        "INSERT INTO token (id, hash, role, expires_at, uses_left) VALUES (?1, ?2, ?3, ?4, ?5)",
        params![id.0, hash, role, expires_at, uses_left.map(i64::from)],
    )?;
    Ok(Outcome::Done)
}

/// A token issued with a v2 scope: every rule of v2.md §11.6 re-checked here, so a
/// proposal from any node commits only a well-formed row.
#[allow(clippy::too_many_arguments)]
fn put_v2_token(
    ctx: &Ctx<'_>,
    id: &TokenId,
    hash: &[u8],
    role: &str,
    expires_at: Option<Millis>,
    uses_left: Option<u32>,
    scoped_role: Option<&ScopedRoleBinding>,
    v2: &TokenV2,
) -> Response {
    let valid_id = !id.0.is_empty()
        && id.0.len() <= 64
        && id
            .0
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b':' | b'-'));
    if !valid_id || hash.len() != 32 {
        return Err(Error::invalid("bad token"));
    }
    if scoped_role.is_some() {
        return Err(Error::invalid("a v2 token has a scope, not a custom role"));
    }
    let scope = parse_scope(&v2.scope)
        .ok_or_else(|| Error::invalid(format!("unknown token scope {:?}", v2.scope)))?;
    if crate::auth::Role::of_scope(scope).as_str() != role {
        return Err(Error::invalid("the token role does not match its scope"));
    }
    if is_join(scope) {
        if expires_at.is_none() || uses_left.is_none() {
            return Err(Error::invalid(
                "a join token needs an expiry and a use limit",
            ));
        }
        if uses_left == Some(0) {
            return Err(Error::invalid("max_uses must be at least 1"));
        }
    } else if uses_left.is_some() {
        return Err(Error::invalid("max_uses applies to join scopes only"));
    }
    if !v2.labels.is_empty() && scope != Scope::JoinAsWorker {
        return Err(Error::invalid("labels apply to join-as-worker tokens only"));
    }
    if v2.run.is_some() {
        return Err(Error::invalid(
            "a per-run handler key is written by its handler run only",
        ));
    }
    match v2.state {
        TokenState::Inactive if v2.pending_until.is_none() || v2.created_by.is_none() => {
            return Err(Error::invalid(
                "an unconfirmed token needs its creator and a confirmation deadline",
            ));
        }
        _ => {}
    }
    if get_record(ctx.c, id)?.is_some() {
        return Err(Error::conflict(format!("token {id} exists")));
    }
    insert(
        ctx.c,
        id,
        hash,
        role,
        expires_at,
        uses_left,
        scope,
        v2.state,
        &v2.labels,
        v2.created_by.as_ref(),
        v2.pending_until,
        v2.sealed_response.as_deref(),
        None,
    )?;
    Ok(Outcome::Done)
}

#[allow(clippy::too_many_arguments)]
fn insert(
    c: &Connection,
    id: &TokenId,
    hash: &[u8],
    role: &str,
    expires_at: Option<Millis>,
    uses_left: Option<u32>,
    scope: Scope,
    state: TokenState,
    labels: &Labels,
    created_by: Option<&TokenId>,
    pending_until: Option<Millis>,
    sealed: Option<&[u8]>,
    run: Option<&str>,
) -> Result<()> {
    c.execute(
        "INSERT INTO token (id, hash, role, expires_at, uses_left, scope, state, labels,
                            created_by, pending_until, sealed_response, run)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12)",
        params![
            id.0,
            hash,
            role,
            expires_at,
            uses_left.map(i64::from),
            scope.as_str(),
            state_str(state),
            serde_json::to_string(labels)?,
            created_by.map(|t| t.0.as_str()),
            pending_until,
            sealed,
            run,
        ],
    )?;
    Ok(())
}

pub(crate) fn revoke_token(ctx: &Ctx<'_>, id: &TokenId) -> Response {
    let n = ctx.c.execute("DELETE FROM token WHERE id = ?1", [&id.0])?;
    if n == 0 {
        return Err(Error::not_found(format!("token {id}")));
    }
    if db::scoped_roles_active(ctx.c)? {
        ctx.c.execute(
            "DELETE FROM state_meta WHERE key = ?1",
            [db::role_token_key(id)],
        )?;
    }
    Ok(Outcome::Done)
}

/// `ConfirmToken`: the second step of issuance. Unknown, expired or past its confirmation
/// deadline: `not_found` (as if already collected); confirmed by another caller than the one
/// that created it: `forbidden`; already active: a no-op.
pub(crate) fn confirm_token(ctx: &Ctx<'_>, id: &TokenId, by: &TokenId) -> Response {
    let gone = || Error::not_found(format!("token {id} not found or expired"));
    let record = get_record(ctx.c, id)?.ok_or_else(gone)?;
    if record.run.is_some() || record.expired(ctx.at) {
        return Err(gone());
    }
    if record.state == TokenState::Inactive && record.pending_until.is_some_and(|t| t <= ctx.at) {
        return Err(gone());
    }
    if record.created_by.as_ref() != Some(by) {
        return Err(Error::forbidden(
            "only the caller that created a token can confirm it",
        ));
    }
    if record.state == TokenState::Inactive {
        ctx.c
            .execute("UPDATE token SET state = 'active' WHERE id = ?1", [&id.0])?;
    }
    Ok(Outcome::Done)
}

/// `ExpirePendingTokens`: deletes tokens left unconfirmed past their deadline and expired
/// per-run keys, and drops sealed issuance answers older than the replay window.
pub(crate) fn expire_pending(ctx: &Ctx<'_>, now: Millis) -> Response {
    ctx.c.execute(
        "DELETE FROM token WHERE state = 'inactive' AND pending_until IS NOT NULL
                                 AND pending_until <= ?1",
        [now],
    )?;
    ctx.c.execute(
        "DELETE FROM token WHERE run IS NOT NULL AND expires_at IS NOT NULL AND expires_at <= ?1",
        [now],
    )?;
    ctx.c.execute(
        "UPDATE token SET sealed_response = NULL
         WHERE run IS NULL AND sealed_response IS NOT NULL AND pending_until IS NOT NULL
               AND pending_until <= ?1",
        [now.saturating_sub(REPLAY_WINDOW_MS)],
    )?;
    Ok(Outcome::Done)
}

/// Per-run handler key, step 2 (module docs): writes the key of `run` inside the apply of the
/// command that starts the run. `scope` is `infrastructure` or `read`.
pub(crate) fn put_run_key(
    ctx: &Ctx<'_>,
    key: &HandlerRunKey,
    scope: Scope,
    run: &str,
    expires_at: Millis,
) -> Result<()> {
    if !matches!(scope, Scope::Infrastructure | Scope::Read) {
        return Err(Error::invalid(
            "a handler run key is infrastructure or read, never another scope",
        ));
    }
    if run.is_empty() || key.hash.len() != 32 || key.sealed.is_empty() || key.token.0.is_empty() {
        return Err(Error::invalid("bad handler run key"));
    }
    if get_record(ctx.c, &key.token)?.is_some() {
        return Err(Error::conflict(format!("token {} exists", key.token)));
    }
    insert(
        ctx.c,
        &key.token,
        &key.hash,
        crate::auth::Role::of_scope(scope).as_str(),
        Some(expires_at),
        None,
        scope,
        TokenState::Active,
        &Labels::new(),
        None,
        None,
        Some(&key.sealed),
        Some(run),
    )
}

/// Per-run handler key, step 4 (module docs): revokes every key of `run`. Idempotent; the
/// number of keys deleted.
pub(crate) fn revoke_run_keys(ctx: &Ctx<'_>, run: &str) -> Result<usize> {
    Ok(ctx.c.execute("DELETE FROM token WHERE run = ?1", [run])?)
}

/// Migration (change-map 2.9), on the staged 1.0.0 database: keeps `admin` and `read` tokens
/// under their 1.1.0 id (`tok_<hex>` -> `<hex>`, so `auth::keys::convert_v1_bearer` of the old
/// bearer authenticates) with their scope set, and deletes custom-role and join tokens.
/// Returns `(old id, new id)` of every kept token.
pub fn convert_v1_rows(c: &Connection) -> Result<Vec<(TokenId, TokenId)>> {
    let rows: Vec<(String, String)> = {
        let mut st = c.prepare("SELECT id, role FROM token WHERE scope IS NULL ORDER BY id")?;
        st.query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?
            .collect::<rusqlite::Result<_>>()?
    };
    let mut kept = Vec::new();
    for (id, role) in rows {
        let old = TokenId(id);
        match role.as_str() {
            "admin" | "read" => {
                let new = crate::auth::keys::v2_row_id(&old);
                c.execute(
                    "UPDATE token SET id = ?2, scope = ?3, state = 'active' WHERE id = ?1",
                    params![old.0, new.0, role],
                )?;
                kept.push((old, new));
            }
            _ => {
                c.execute("DELETE FROM token WHERE id = ?1", [&old.0])?;
            }
        }
    }
    Ok(kept)
}

// ───────────────────────────── reads ─────────────────────────────

/// Counts behind `GET /v2/cluster/status` (`api/v2/info.rs`).
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct ClusterCounts {
    pub revision: u64,
    pub machines: u64,
    pub apps: u64,
    pub pods: u64,
}

impl StateReader {
    /// One token row with its v2 columns.
    pub fn token_record(&self, id: &TokenId) -> Result<Option<TokenRecord>> {
        self.read(|c| get_record(c, id))
    }

    /// The sealed issuance answer of a token, while it is kept (v2.md §6.1).
    pub fn token_sealed_response(&self, id: &TokenId) -> Result<Option<Vec<u8>>> {
        self.read(|c| {
            Ok(c.query_row(
                "SELECT sealed_response FROM token WHERE id = ?1 AND run IS NULL",
                [&id.0],
                |r| r.get::<_, Option<Vec<u8>>>(0),
            )
            .optional()?
            .flatten())
        })
    }

    /// Per-run handler key, step 3 (module docs): the key id and the sealed complete key of
    /// `run`, while the run holds one.
    pub fn run_key_sealed(&self, run: &str) -> Result<Option<(TokenId, Vec<u8>)>> {
        self.read(|c| {
            Ok(c.query_row(
                "SELECT id, sealed_response FROM token WHERE run = ?1 AND sealed_response IS NOT NULL
                 ORDER BY id LIMIT 1",
                [run],
                |r| Ok((TokenId(r.get(0)?), r.get(1)?)),
            )
            .optional()?)
        })
    }

    /// `GET /v2/tokens`: active, unexpired tokens with a v2 scope, without handler-run keys,
    /// by id. `page_token` is the last id served. A token without a v2 scope was not created
    /// by a user (the join token `nca init` enrols its own machine with): never listed.
    pub fn api_tokens(&self, page: &PageRequest, now: Millis) -> Result<Page<TokenRecord>> {
        let limit = db::limit(page);
        let after = page.page_token.clone().unwrap_or_default();
        self.read(|c| {
            let mut st = c.prepare_cached(&format!(
                "SELECT {RECORD_COLUMNS} FROM token
                 WHERE id > ?1 AND state = 'active' AND run IS NULL
                       AND (expires_at IS NULL OR expires_at > ?2)
                       AND scope IS NOT NULL
                 ORDER BY id LIMIT ?3"
            ))?;
            let rows = st.query_map(params![after, now, i64::from(limit + 1)], record_from_row)?;
            let mut items = rows.collect::<rusqlite::Result<Vec<_>>>()?;
            let next = if items.len() > limit as usize {
                items.truncate(limit as usize);
                items.last().map(|t| t.id.0.clone())
            } else {
                None
            };
            Ok(Page {
                items,
                next_page_token: next,
            })
        })
    }

    /// Whether [`TokenGcTask`] has anything to collect at `now`.
    pub fn token_gc_due(&self, now: Millis) -> Result<bool> {
        self.read(|c| {
            Ok(c.query_row(
                "SELECT EXISTS(
                   SELECT 1 FROM token WHERE state = 'inactive' AND pending_until IS NOT NULL
                                             AND pending_until <= ?1
                   UNION ALL
                   SELECT 1 FROM token WHERE run IS NOT NULL AND expires_at IS NOT NULL
                                             AND expires_at <= ?1
                   UNION ALL
                   SELECT 1 FROM token WHERE run IS NULL AND sealed_response IS NOT NULL
                                             AND pending_until IS NOT NULL AND pending_until <= ?2)",
                params![now, now.saturating_sub(REPLAY_WINDOW_MS)],
                |r| r.get(0),
            )?)
        })
    }

    /// The cluster-wide admin SANs (`cluster_config.admin_sans`, v2.md §3.4).
    pub fn admin_sans(&self) -> Result<Vec<String>> {
        self.read(|c| {
            Ok(
                match super::cluster_config::get(c, super::cluster_config::ADMIN_SANS)? {
                    Some(v) => serde_json::from_value(v).unwrap_or_default(),
                    None => Vec::new(),
                },
            )
        })
    }

    /// The counts of `GET /v2/cluster/status`, read in one transaction.
    pub fn cluster_counts(&self) -> Result<ClusterCounts> {
        self.read(|c| {
            let count = |sql: &str| -> Result<u64> {
                Ok(db::u(c.query_row(sql, [], |r| r.get::<_, i64>(0))?))
            };
            Ok(ClusterCounts {
                revision: db::u(db::meta_get(c, "cluster_revision")?),
                machines: count("SELECT COUNT(*) FROM machine")?,
                apps: count("SELECT COUNT(*) FROM app_decl")?,
                pods: count("SELECT COUNT(*) FROM allocation")?,
            })
        })
    }
}

// ───────────────────────────── leader task ─────────────────────────────

/// Leader task: collects tokens left unconfirmed past `pending_until` (v2.md §11.6), expired
/// per-run keys and sealed issuance answers past the replay window, through
/// `ExpirePendingTokens`.
#[derive(Default)]
pub struct TokenGcTask;

#[async_trait::async_trait]
impl crate::leader::LeaderTask for TokenGcTask {
    fn name(&self) -> &'static str {
        "token_gc"
    }
    fn interval(&self, _cfg: &crate::NodeConfig) -> std::time::Duration {
        std::time::Duration::from_secs(15)
    }
    async fn tick(&mut self, ctx: &crate::leader::LeaderContext) -> Result<()> {
        let now = now_ms();
        if !ctx.state.token_gc_due(now)? {
            return Ok(());
        }
        match ctx.propose(Command::ExpirePendingTokens { now }).await? {
            Ok(_) => Ok(()),
            Err(e) => {
                tracing::debug!(error = %e, "token collection was rejected; retrying next pass");
                Ok(())
            }
        }
    }
}
