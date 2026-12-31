//! Owner: P1 (credentials). Token commands: `PutToken`, `RevokeToken` (moved from
//! `machines.rs` by P0), `ConfirmToken`, `ExpirePendingTokens`, the leader's [`TokenGcTask`]
//! that deletes unconfirmed tokens, the token reads of the admin API, and the
//! per-run handler key primitives.
//!
//! ## Token rows (change-map 2.2)
//!
//! Every token has one scope. The hash covers the secret bytes of an API key
//! or the complete inner bearer of a join token. The plaintext is never stored.
//!
//! ## Two-step issuance
//!
//! `POST /v3/tokens` and `POST /v3/machines:invite` write the row `inactive` with
//! `pending_until = now + 5 min`, `created_by` = the caller's token id, and
//! `sealed_response` = the complete issuance answer (value and bootstrap included) sealed
//! with the cluster data key. Nothing accepts an inactive token. `ConfirmToken` by the same
//! caller makes it `active`. The leader's [`TokenGcTask`] proposes `ExpirePendingTokens`,
//! which deletes rows still inactive after `pending_until` and drops the sealed answer once
//! the 24-hour idempotency window of the request has passed. A retry of the issuing request
//! with the same `Idempotency-Key` replays the sealed answer to the same caller
//! (`api/admin/tokens.rs`).
//!
//! ## Per-run handler keys (change-map 2.6)
//!
//! The handlers package calls these; nothing else writes `token.run`:
//!
//! 1. On the leader: `auth::keys::issue_run_key(cluster_id, ca_pem, data_key)` generates the
//!    key and returns a [`HandlerRunKey`] `{token, hash, sealed}`: the complete key sealed with
//!    the cluster data key, so no plaintext enters the Raft log. It goes into
//!    `Command::StartHandlerRun { key, .. }`.
//! 2. In that command's apply: [`put_run_key`]`(ctx, &key, scope, run, expires_at)` writes the
//!    row `active` with `run` set; `scope` is `infrastructure` or `read` (anything else is
//!    refused); `expires_at` = start + timeout + 60 s.
//! 3. On the controller starting an attempt: [`StateReader::run_key_sealed`]`(run)` and
//!    `auth::keys::open_run_key(data_key, &sealed)` give `NCA_API_KEY`.
//! 4. When the run ends, in the apply of the command that ends it (`AckHandler`):
//!    [`revoke_run_keys`]`(ctx, run)` deletes the key. `ExpirePendingTokens` also deletes
//!    expired run keys, so a missed revocation cannot leave a usable key behind.
//!
//! A run key authenticates like any key; `api::admin::scope::caller` names its run. It is not
//! listed by `GET /v3/tokens` and cannot be confirmed.

use super::apply::Ctx;
use super::{StateReader, db};
use crate::contract::wire::Scope;
use crate::error::{Error, Result};
use crate::types::*;
use rusqlite::{Connection, OptionalExtension, Row, params};

/// How long an issued token waits for its confirmation.
pub const PENDING_MS: Millis = 5 * 60_000;
/// How long the sealed issuance answer is kept for an idempotent retry.
pub const REPLAY_WINDOW_MS: Millis = 24 * 60 * 60_000;

/// A token without its sealed issuance response.
#[derive(Clone, Debug, PartialEq)]
pub struct TokenRecord {
    pub id: TokenId,
    pub hash: Vec<u8>,
    pub scope: Scope,
    pub expires_at: Option<Millis>,
    pub uses_left: Option<u32>,
    pub state: TokenState,
    pub labels: Labels,
    pub sandbox: Option<SandboxGrant>,
    pub created_by: Option<TokenId>,
    pub pending_until: Option<Millis>,
    pub run: Option<String>,
}

impl TokenRecord {
    pub fn expired(&self, now: Millis) -> bool {
        self.expires_at.is_some_and(|at| at <= now)
    }

    /// Accepted as an API credential at `now`: active and unexpired.
    pub fn usable(&self, now: Millis) -> bool {
        self.state == TokenState::Active && !self.expired(now)
    }
}

/// A scope from its wire name.
pub fn parse_scope(s: &str) -> Option<Scope> {
    Some(match s {
        "admin" => Scope::Admin,
        "read" => Scope::Read,
        "deploy" => Scope::Deploy,
        "infrastructure" => Scope::Infrastructure,
        "join-as-worker" => Scope::JoinAsWorker,
        "join-as-controller" => Scope::JoinAsController,
        "join-auto" => Scope::JoinAuto,
        "billing" => Scope::Billing,
        "sandbox" => Scope::Sandbox,
        _ => return None,
    })
}

/// Every state reader, including an enrolled controller still booting, must understand
/// the scope before it enters the log. Check again in apply against committed state.
/// Before 1.3.2 an open update refused it ([`super::update::known`]).
pub(crate) fn automatic_ready(c: &Connection) -> Result<bool> {
    let open = c.query_row("SELECT EXISTS(SELECT 1 FROM update_target)", [], |r| {
        r.get::<_, bool>(0)
    })?;
    if open {
        super::update::known(c)
    } else {
        super::update::supports_1_2_10(c)
    }
}

pub(crate) fn require_automatic(c: &Connection) -> Result<()> {
    if !automatic_ready(c)? {
        return Err(Error::conflict(
            "automatic invitations require a completed cluster update to 1.2.10 or later",
        ));
    }
    Ok(())
}

pub(super) fn check_auto_owner(ctx: &Ctx<'_>, owner: Option<&TokenId>) -> Result<()> {
    require_automatic(ctx.c)?;
    if let Some(id) = owner
        && (id.0 == "local"
            || (!id.0.starts_with(super::links::ID_PREFIX)
                && get_record(ctx.c, id)?.is_some_and(|t| {
                    t.scope == Scope::Admin && t.run.is_none() && t.usable(ctx.at)
                })))
    {
        return Ok(());
    }
    Err(Error::forbidden(
        "only an administrator can issue automatic invitations",
    ))
}

const RECORD_COLUMNS: &str =
    "id, hash, scope, expires_at, uses_left, state, labels, created_by, pending_until, run";

fn record_from_row(r: &Row<'_>) -> rusqlite::Result<TokenRecord> {
    let bad_field = |column, reason: &'static str| {
        rusqlite::Error::FromSqlConversionFailure(
            column,
            rusqlite::types::Type::Text,
            reason.into(),
        )
    };
    let scope: String = r.get(2)?;
    let state: String = r.get(5)?;
    let labels: String = r.get(6)?;
    let scope = parse_scope(&scope).ok_or_else(|| bad_field(2, "unknown token scope"))?;
    // Like deploy grants, the grant occupies token.labels. Older scopes retain
    // their original encoding. Never interpret a missing grant as an empty filter.
    let (labels, sandbox) = if scope == Scope::Sandbox {
        let grant: SandboxGrant =
            serde_json::from_str(&labels).map_err(|_| bad_field(6, "invalid sandbox grant"))?;
        if grant.labels.is_empty() {
            return Err(bad_field(6, "missing sandbox labels"));
        }
        (grant.labels.clone(), Some(grant))
    } else {
        (
            serde_json::from_str(&labels).map_err(|_| bad_field(6, "invalid token labels"))?,
            None,
        )
    };
    Ok(TokenRecord {
        id: TokenId(r.get(0)?),
        hash: r.get(1)?,
        scope,
        expires_at: r.get(3)?,
        uses_left: r.get(4)?,
        state: match state.as_str() {
            "active" => TokenState::Active,
            "inactive" => TokenState::Inactive,
            _ => return Err(bad_field(5, "unknown token state")),
        },
        labels,
        sandbox,
        created_by: r.get::<_, Option<String>>(7)?.map(TokenId),
        pending_until: r.get(8)?,
        run: r.get(9)?,
    })
}

pub(crate) fn get_record(c: &Connection, id: &TokenId) -> Result<Option<TokenRecord>> {
    Ok(
        c.prepare_cached(&format!("SELECT {RECORD_COLUMNS} FROM token WHERE id = ?1"))?
            .query_row([&id.0], record_from_row)
            .optional()?,
    )
}

/// Resolves current rights in both the HTTP read path and committed requests.
pub(crate) fn sandbox_grant(
    c: &Connection,
    actor: &TokenId,
    now: Millis,
) -> Result<Option<SandboxGrant>> {
    if actor.0 == "local" {
        return Ok(None);
    }
    let token = get_record(c, actor)?
        .filter(|t| t.usable(now) && t.run.is_none())
        .ok_or_else(|| Error::unauthenticated("invalid or expired credential"))?;
    match (token.scope, token.sandbox) {
        (Scope::Admin, _) => Ok(None),
        (Scope::Sandbox, Some(grant)) => Ok(Some(grant)),
        _ => Err(Error::forbidden("a sandbox or admin key is required")),
    }
}

pub(crate) fn validate_sandbox_grant(grant: &SandboxGrant) -> Result<()> {
    use crate::contract::validate;
    if grant.labels.is_empty() {
        return Err(Error::invalid_at(
            "labels",
            "give a sandbox key at least one label, e.g. --label team=ml",
        ));
    }
    validate::labels("labels", &grant.labels)?;
    for (field, names) in [
        ("secrets", &grant.secrets),
        ("connects_to", &grant.connects_to),
    ] {
        for (i, name) in names.iter().enumerate() {
            validate::dns_label(&format!("{field}[{i}]"), name, "name")?;
        }
    }
    Ok(())
}

fn state_str(s: TokenState) -> &'static str {
    match s {
        TokenState::Active => "active",
        TokenState::Inactive => "inactive",
    }
}

// ───────────────────────────── commands ─────────────────────────────

pub(crate) fn put_token(
    ctx: &Ctx<'_>,
    id: &TokenId,
    hash: &[u8],
    expires_at: Option<Millis>,
    uses_left: Option<u32>,
    grant: &TokenGrant,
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
    let scope = grant.scope;
    match (scope, grant.sandbox.as_deref()) {
        (Scope::Sandbox, Some(rights)) => {
            validate_sandbox_grant(rights)?;
            if grant.state == TokenState::Inactive {
                let owner = grant
                    .created_by
                    .as_ref()
                    .ok_or_else(|| Error::forbidden("missing token issuer"))?;
                if owner.0.starts_with(super::links::ID_PREFIX)
                    || sandbox_grant(ctx.c, owner, ctx.at)?.is_some()
                {
                    return Err(Error::forbidden(
                        "only an administrator can issue sandbox keys",
                    ));
                }
            } else if !id.0.starts_with(super::links::ID_PREFIX) {
                return Err(Error::invalid("sandbox keys require confirmation"));
            }
        }
        (Scope::Sandbox, None) | (_, Some(_)) => {
            return Err(Error::invalid("inconsistent sandbox grant"));
        }
        (_, None) => {}
    }
    if scope == Scope::JoinAuto {
        check_auto_owner(ctx, grant.created_by.as_ref())?;
        if uses_left != Some(1) || grant.state != TokenState::Inactive {
            return Err(Error::invalid(
                "automatic invitations require one confirmed use",
            ));
        }
    }
    if scope.is_join() {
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
    if !grant.labels.is_empty() && !matches!(scope, Scope::JoinAsWorker | Scope::Deploy) {
        return Err(Error::invalid("labels apply to join-as-worker tokens only"));
    }
    if grant.state == TokenState::Inactive
        && (grant.pending_until.is_none()
            || grant.created_by.is_none()
            || grant.sealed_response.as_ref().is_none_or(Vec::is_empty))
    {
        return Err(Error::invalid(
            "an unconfirmed token needs its creator, a confirmation deadline and a sealed answer",
        ));
    }
    if get_record(ctx.c, id)?.is_some() {
        return Err(Error::conflict(format!("token {id} exists")));
    }
    if scope.reserves_worker() && grant.state == TokenState::Active {
        super::zones::check_room(ctx, u64::from(uses_left.unwrap_or_default()), false)?;
    }
    insert(
        ctx.c,
        id,
        hash,
        expires_at,
        uses_left,
        scope,
        grant.state,
        &match &grant.sandbox {
            Some(rights) => serde_json::to_string(rights)?,
            None => serde_json::to_string(&grant.labels)?,
        },
        grant.created_by.as_ref(),
        grant.pending_until,
        grant.sealed_response.as_deref(),
        None,
    )?;
    Ok(Outcome::Done)
}

#[allow(clippy::too_many_arguments)]
fn insert(
    c: &Connection,
    id: &TokenId,
    hash: &[u8],
    expires_at: Option<Millis>,
    uses_left: Option<u32>,
    scope: Scope,
    state: TokenState,
    labels: &str,
    created_by: Option<&TokenId>,
    pending_until: Option<Millis>,
    sealed: Option<&[u8]>,
    run: Option<&str>,
) -> Result<()> {
    c.execute(
        "INSERT INTO token (id, hash, scope, expires_at, uses_left, state, labels,
                            created_by, pending_until, sealed_response, run)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11)",
        params![
            id.0,
            hash,
            scope.as_str(),
            expires_at,
            uses_left,
            state_str(state),
            labels,
            created_by.map(|t| t.0.as_str()),
            pending_until,
            sealed,
            run,
        ],
    )?;
    Ok(())
}

/// `RevokeToken`. The token row of a cluster link is no token (`state::links`): it goes with its
/// link only.
pub(crate) fn revoke_token(ctx: &Ctx<'_>, id: &TokenId) -> Response {
    let n = ctx.c.execute(
        "DELETE FROM token WHERE id = ?1 AND NOT EXISTS (SELECT 1 FROM link WHERE id = ?1)",
        [&id.0],
    )?;
    if n == 0 {
        return Err(Error::not_found(format!("token {id}")));
    }
    // A revoked claim can never be reissued. Release its pending worker slot.
    ctx.c.execute(
        "DELETE FROM machine_placement WHERE token=?1 AND machine IS NULL",
        [&id.0],
    )?;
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
    let applied = record.state == TokenState::Inactive;
    if applied {
        let placement = super::placements::bound(ctx.c, id)?;
        if record.scope == Scope::JoinAuto || placement {
            check_auto_owner(ctx, Some(by))?;
        }
        if record.scope.reserves_worker() {
            super::zones::check_room(
                ctx,
                if placement {
                    0
                } else {
                    u64::from(record.uses_left.unwrap_or_default())
                },
                record.scope == Scope::JoinAuto || placement,
            )?;
        }
        ctx.c
            .execute("UPDATE token SET state = 'active' WHERE id = ?1", [&id.0])?;
    }
    // `applied: false`: the token was active already, nothing changed.
    Ok(Outcome::Applied { applied })
}

/// `ExpirePendingTokens`: deletes tokens left unconfirmed past their deadline and expired
/// per-run keys, and drops sealed issuance answers older than the replay window.
pub(crate) fn expire_pending(ctx: &Ctx<'_>, now: Millis) -> Response {
    ctx.c.execute(
        "DELETE FROM machine_placement WHERE machine IS NULL AND (expires_at<=?2
         OR token IN (SELECT id FROM token WHERE state='inactive' AND pending_until<=?1))",
        [now, ctx.at],
    )?;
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
        Some(expires_at),
        None,
        scope,
        TokenState::Active,
        "{}",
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

// ───────────────────────────── reads ─────────────────────────────

/// Counts behind `GET /v3/cluster/status` (`api/admin/info.rs`).
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct ClusterCounts {
    pub revision: u64,
    pub machines: u64,
    pub apps: u64,
    pub pods: u64,
}

impl StateReader {
    /// One token with its scope and labels.
    pub fn token_record(&self, id: &TokenId) -> Result<Option<TokenRecord>> {
        self.read(|c| get_record(c, id))
    }

    /// The sealed issuance answer of a token, while it is kept.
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

    /// Active, unexpired tokens by id. Exclude handler keys, cluster links, and the
    /// setup invitation (the only credential with a use limit and no issuing caller).
    pub fn api_tokens(&self, page: &PageRequest, now: Millis) -> Result<Page<TokenRecord>> {
        let limit = db::limit(page);
        let after = page.page_token.clone().unwrap_or_default();
        self.read(|c| {
            let mut st = c.prepare_cached(&format!(
                "SELECT {RECORD_COLUMNS} FROM token
                 WHERE id > ?1 AND state = 'active' AND run IS NULL
                       AND (expires_at IS NULL OR expires_at > ?2)
                       AND (uses_left IS NULL OR created_by IS NOT NULL)
                       AND NOT EXISTS (SELECT 1 FROM link WHERE link.id = token.id)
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

    /// The cluster-wide admin SANs (`cluster_config.admin_sans`).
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

    /// Settings and counts from one committed snapshot for GET /v3/cluster/status.
    pub(crate) fn cluster_overview(&self) -> Result<(ClusterSettings, ClusterCounts)> {
        self.read(|c| {
            let settings = db::settings(c)?
                .ok_or_else(|| Error::unavailable("the cluster settings are not committed yet"))?;
            Ok((settings, counts(c)?))
        })
    }
}

/// Each count matches the full list, including pending pods and excluding removed machines.
fn counts(c: &Connection) -> Result<ClusterCounts> {
    let count = |sql: &str| -> Result<u64> {
        Ok(db::u(
            c.prepare_cached(sql)?
                .query_row([], |r| r.get::<_, i64>(0))?,
        ))
    };
    let apps: Vec<String> = {
        let mut st = c.prepare_cached("SELECT app FROM app_decl ORDER BY app")?;
        st.query_map([], |r| r.get(0))?
            .collect::<rusqlite::Result<_>>()?
    };
    let mut pods = 0u64;
    for app in &apps {
        pods = pods.saturating_add(super::rollout::listed_pod_count(c, app)?);
    }
    Ok(ClusterCounts {
        revision: db::u(db::meta_get(c, "cluster_revision")?),
        machines: count(
            "SELECT COUNT(*) FROM machine
                     WHERE id NOT IN (SELECT id FROM removed_machine)",
        )?,
        apps: apps.len() as u64,
        pods,
    })
}

// ───────────────────────────── leader task ─────────────────────────────

/// Leader task: collects tokens left unconfirmed past `pending_until`, expired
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
