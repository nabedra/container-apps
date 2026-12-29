//! Owner: P1. Tokens and the issuance behind `POST /v3/machines:invite`
//!.
//!
//! Issuance is two-step: the row is written `inactive` with the complete answer sealed with
//! the cluster data key (`state/tokens.rs`), the caller confirms with
//! `POST /v3/tokens/{id}:confirm`, and an unconfirmed token is deleted by the leader after
//! 5 minutes. A retry with the same `Idempotency-Key` (same caller, same request, within
//! 24 hours) commits nothing and answers the original `201` body again, value and bootstrap
//! included, unsealed for that caller only; it never mints a second token.
//!
//! Values: `admin` / `read` / `infrastructure` get an `nca_v1` key (`auth::keys`), the join
//! scopes the `ncaj_...` join token plus `bootstrap`, a POSIX `sh` script that installs `nca`
//! if absent and joins this cluster ([`bootstrap_script`], DECISIONS.md point 5).
//!
//! Called by other packages: [`issue_join`] (and [`invite`], the body of
//! `machines::invite`), [`validate_labels`].

use super::{Req, scope, voter};
use crate::api::http::{self, ApiResult, ok};
use crate::api::pagination::Pagination;
use crate::auth::keys;
use crate::contract::wire::{InviteRequest, InviteRole, Scope, Token, TokenConfirmed, TokenCreate};
use crate::error::{Error, ErrorCode};
use crate::state::tokens::PENDING_MS;
use crate::types::*;
use axum::body::Body;
use axum::http::{HeaderValue, Response, StatusCode, header};
use serde_json::{Value, json};
use std::net::SocketAddr;

/// Join tokens expire after 15 minutes unless the request says otherwise.
pub const JOIN_DEFAULT_EXPIRES_MS: u64 = 15 * 60_000;
/// Join tokens allow one use unless the request says otherwise.
pub const JOIN_DEFAULT_MAX_USES: u32 = 1;
/// Where `bootstrap` downloads `nca` from unless `NCA_INSTALL_URL` is set (DECISIONS.md 5).
pub const RELEASE_URL: &str = "https://github.com/nabedra/container-apps/releases/download";

// ───────────────────────────── routes ─────────────────────────────

/// `GET /v3/tokens`: active tokens, without their values; handler-run keys are not listed.
pub async fn list(r: Req) -> ApiResult {
    let (cluster, state) = voter(&r.ctx)?;
    let raft = raft_of(cluster)?;
    let pagination = Pagination::new(
        cluster.identity.keys.vault_key()?,
        "cluster",
        cluster.identity.cluster,
        raft.pagination_epoch(),
        ("tokens", r.caller.token_id().0),
        http::page_request(&r.ctx.cfg, &r.query)?,
    )?;
    super::deploy::read_barrier(&r).await?;
    let page = state.api_tokens(&pagination.request, now_ms())?;
    let mut items: Vec<Token> = Vec::new();
    for t in &page.items {
        let scope = t.scope;
        // A deploy key lists the workloads it can still deploy.
        let workloads = if scope == Scope::Deploy {
            Some(state.read(|c| crate::contract::declarations::live_grants(c, &t.labels))?)
        } else {
            None
        };
        items.push(Token {
            id: t.id.0.clone(),
            scope,
            value: None,
            bootstrap: None,
            expires_at: t.expires_at,
            uses_left: t.uses_left,
            workloads,
            sandbox: t.sandbox.clone(),
        });
    }
    ok(&json!({
        "items": items,
        "next_page_token": pagination.next_token(page.next_page_token)?,
    }))
}

/// `POST /v3/tokens` (admin): `201` Token, inactive until confirmed.
pub async fn create(r: Req) -> ApiResult {
    let req: TokenCreate = r.json()?;
    if scope::is_join_scope(req.scope) {
        return Err(Error::invalid_at("scope", "use machines.invite to issue join tokens").into());
    }
    if req.max_uses.is_some() {
        return Err(
            Error::invalid_at("max_uses", "applies to join scopes only; must be null").into(),
        );
    }
    let sandbox = if req.scope == Scope::Sandbox {
        let grant = SandboxGrant {
            labels: req.labels.unwrap_or_default(),
            secrets: req.secrets,
            connects_to: req.connects_to,
        };
        crate::state::tokens::validate_sandbox_grant(&grant)?;
        super::deploy::read_barrier(&r).await?;
        voter(&r.ctx)?.1.ensure_sandbox_support()?;
        Some(grant)
    } else {
        if req.labels.as_ref().is_some_and(|l| !l.is_empty())
            || !req.secrets.is_empty()
            || !req.connects_to.is_empty()
        {
            return Err(
                Error::invalid("labels, secrets and connects_to require sandbox scope").into(),
            );
        }
        None
    };
    let expires_at = req
        .expires_in
        .map(|ms| expiry("expires_in", ms))
        .transpose()?;
    let grants = if req.scope == Scope::Deploy {
        super::deploy::read_barrier(&r).await?;
        let (_, state) = voter(&r.ctx)?;
        state.read(|c| crate::contract::declarations::deployment_grants(c, &req.workloads))?
    } else {
        if !req.workloads.is_empty() {
            return Err(Error::invalid_at("workloads", "only for deploy keys").into());
        }
        Labels::new()
    };
    issue(&r, req.scope, expires_at, None, grants, None, sandbox).await
}

/// `POST /v3/tokens/{id}:confirm`: activates a token its caller created; a no-op when active.
pub async fn confirm(r: Req) -> ApiResult {
    empty_object(&r.body)?;
    let id = r.id()?.to_string();
    let command = Command::ConfirmToken {
        id: TokenId(id.clone()),
        by: r.caller.token_id(),
    };
    // A confirmation of an active token, or a retry, activates nothing.
    if let Outcome::Applied { applied: true } = propose(&r, command).await? {
        r.audit("token.confirmed", &format!("token/{id}"));
    }
    ok(&TokenConfirmed { id, active: true })
}

/// `DELETE /v3/tokens/{id}`: idempotent; `revoked: false` when there was nothing to revoke.
/// Not retroactive: machines that joined with a join token stay.
pub async fn revoke(r: Req) -> ApiResult {
    let id = TokenId(r.id()?.to_string());
    let subject = format!("token/{}", id.0);
    match propose(&r, Command::RevokeToken { id }).await {
        Ok(outcome) => {
            if !matches!(outcome, Outcome::Replayed { .. }) {
                r.audit("token.revoked", &subject);
            }
            ok(&json!({"revoked": true}))
        }
        Err(e) if e.code == ErrorCode::NotFound => ok(&json!({"revoked": false})),
        Err(e) => Err(e.into()),
    }
}

// ───────────────────────────── issuance ─────────────────────────────

/// Updated clients ask before choosing the role for a single, unlabeled invitation.
/// A v3 request that omits its role still has the historical worker-only meaning.
pub async fn invite_default(r: Req) -> ApiResult {
    let owner = scope::may_invite(&r.caller.0, r.scope, InviteRole::Auto).is_ok();
    let automatic = if owner {
        super::deploy::read_barrier(&r).await?;
        let (_, state) = voter(&r.ctx)?;
        state.read(|c| {
            use crate::state::{cluster_config, tokens};
            Ok(
                cluster_config::get(c, cluster_config::AUTO_INVITES)? == Some(Value::Bool(true))
                    && tokens::automatic_ready(c)?,
            )
        })?
    } else {
        false
    };
    ok(&json!({"role": if automatic { "auto" } else { "worker" }}))
}

/// `POST /v3/machines:invite`: `admin` invites a worker, controller or automatic host,
/// `infrastructure` and any cluster link (1.2.5) workers only; `labels` only for workers. Same
/// two-step path as [`create`].
pub async fn invite(r: &Req, req: InviteRequest<InviteRole>) -> ApiResult {
    scope::may_invite(&r.caller.0, r.scope, req.role)?;
    let scope = match req.role {
        InviteRole::Worker => Scope::JoinAsWorker,
        InviteRole::Controller => Scope::JoinAsController,
        InviteRole::Auto => Scope::JoinAuto,
    };
    issue_join(r, scope, req.expires_in, req.max_uses, req.labels).await
}

/// Issues a join token for the caller of `r`
/// through the two-step path: `expires_in` (ms) defaults to 15 minutes and `max_uses` to 1,
/// neither can be unlimited; `labels` (applied to every machine that joins with it) only for
/// `join-as-worker`. An `infrastructure` caller can issue `join-as-worker` only. Answers `201`
/// Token with `value` (`ncaj_...`) and `bootstrap`.
pub async fn issue_join(
    r: &Req,
    scope: Scope,
    expires_in: Option<u64>,
    max_uses: Option<u32>,
    labels: Option<Labels>,
) -> ApiResult {
    if !scope::is_join_scope(scope) {
        return Err(Error::invalid_at("scope", "not a join scope").into());
    }
    if r.scope != Scope::Admin
        && !(r.scope == Scope::Infrastructure && scope == Scope::JoinAsWorker)
    {
        return Err(Error::forbidden(format!(
            "scope {} cannot issue {} tokens",
            r.scope.as_str(),
            scope.as_str()
        ))
        .into());
    }
    let labels = labels.unwrap_or_default();
    if !labels.is_empty() && scope != Scope::JoinAsWorker {
        return Err(
            Error::invalid_at("labels", "apply to worker invites (join-as-worker) only").into(),
        );
    }
    validate_labels("labels", &labels)?;
    let expires_at = expiry("expires_in", expires_in.unwrap_or(JOIN_DEFAULT_EXPIRES_MS))?;
    let max_uses = max_uses.unwrap_or(JOIN_DEFAULT_MAX_USES);
    if max_uses == 0 {
        return Err(Error::invalid_at("max_uses", "must be at least 1").into());
    }
    if scope == Scope::JoinAuto {
        if max_uses != 1 {
            return Err(
                Error::invalid_at("max_uses", "automatic invitations are single-use").into(),
            );
        }
        super::deploy::read_barrier(r).await?;
        let (_, state) = voter(&r.ctx)?;
        state.read(crate::state::tokens::require_automatic)?;
    }
    issue(
        r,
        scope,
        Some(expires_at),
        Some(max_uses),
        labels,
        None,
        None,
    )
    .await
}

/// Mints the value, seals the complete answer, proposes the inactive row, and answers `201`;
/// on an idempotent retry answers the sealed original instead.
pub(super) async fn issue(
    r: &Req,
    scope: Scope,
    expires_at: Option<Millis>,
    uses_left: Option<u32>,
    labels: Labels,
    placement: Option<PlacementClaim>,
    sandbox: Option<SandboxGrant>,
) -> ApiResult {
    let (cluster, state) = voter(&r.ctx)?;
    let raft = raft_of(cluster)?;
    let data_key = cluster.identity.keys.vault_key()?;
    let ca = &cluster.identity.keys.ca;
    let owner = r.caller.token_id();
    let (id, hash, value, bootstrap) = if scope::is_join_scope(scope) {
        let join = keys::issue_join_bearer();
        let peers = voter_peers(raft, state)?;
        let fingerprint = ca.fingerprint();
        let token = join.token(&fingerprint, peers.clone());
        let peer = bootstrap_peer(r, &peers)?;
        let script = bootstrap_script(cluster.identity.cluster, &fingerprint, peer, scope, &token);
        (join.id.clone(), join.hash.clone(), token, Some(script))
    } else {
        let key = keys::issue_key(cluster.identity.cluster, &ca.cert_pem);
        (key.id.clone(), key.hash.clone(), key.into_value(), None)
    };
    let answer = Token {
        id: id.0.clone(),
        scope,
        value: Some(value),
        bootstrap,
        expires_at,
        uses_left,
        workloads: (scope == Scope::Deploy).then(|| labels.keys().cloned().collect()),
        sandbox: sandbox.clone(),
    };
    let body = serde_json::to_vec(&answer).map_err(Error::internal)?;
    let subject = format!("token/{}", answer.id);
    drop(answer);
    let sealed = data_key.seal(&body)?;
    let grant = TokenGrant {
        scope,
        state: TokenState::Inactive,
        labels,
        sandbox: sandbox.map(Box::new),
        created_by: Some(owner.clone()),
        pending_until: Some(now_ms().saturating_add(PENDING_MS)),
        sealed_response: Some(sealed),
    };
    let command = match placement {
        Some(claim) => Command::ClaimPlacement {
            claim,
            id,
            hash,
            grant,
        },
        None => Command::PutToken {
            id,
            hash,
            expires_at,
            uses_left,
            grant,
        },
    };
    match propose(r, command).await? {
        Outcome::Replayed { response } => replay(state, data_key, &owner, &response),
        _ => {
            r.audit("token.created", &subject);
            Ok(raw_json(StatusCode::CREATED, body))
        }
    }
}

/// The original answer of an issuance whose retry was deduplicated, for its caller only.
fn replay(
    state: &crate::state::StateReader,
    data_key: &crate::auth::DataKey,
    owner: &TokenId,
    response: &Value,
) -> ApiResult {
    let gone = || {
        Error::conflict(
            "the token this request issued no longer exists (revoked, or never confirmed and \
             collected); send the request again with a new Idempotency-Key",
        )
    };
    let id = response
        .get("id")
        .and_then(Value::as_str)
        .map(|s| TokenId(s.to_string()))
        .ok_or_else(gone)?;
    let record = state.token_record(&id)?.ok_or_else(gone)?;
    if record.created_by.as_ref() != Some(owner) {
        return Err(Error::forbidden("this request was made by another caller").into());
    }
    let sealed = state.token_sealed_response(&id)?.ok_or_else(gone)?;
    let body = data_key.open(&sealed)?;
    Ok(raw_json(StatusCode::CREATED, body))
}

/// `now + ms`, refusing zero and overflow.
fn expiry(path: &str, ms: u64) -> crate::Result<Millis> {
    if ms == 0 {
        return Err(Error::invalid_at(
            path,
            "must be a positive number of milliseconds",
        ));
    }
    i64::try_from(ms)
        .ok()
        .and_then(|ms| now_ms().checked_add(ms))
        .ok_or_else(|| Error::invalid_at(path, "is too large"))
}

/// Labels: keys of 1 to 63 characters `[a-z0-9]([a-z0-9._-]*[a-z0-9])?`, values of
/// 0 to 255 characters without control characters. The error path is `<path>["<key>"]`.
pub fn validate_labels(path: &str, labels: &Labels) -> crate::Result<()> {
    for (k, v) in labels {
        let at = || format!("{path}[{}]", serde_json::to_string(k).unwrap_or_default());
        let kb = k.as_bytes();
        let key_ok = (1..=63).contains(&kb.len())
            && kb.iter().all(|b| {
                b.is_ascii_lowercase() || b.is_ascii_digit() || matches!(b, b'.' | b'_' | b'-')
            })
            && kb.first().is_some_and(u8::is_ascii_alphanumeric)
            && kb.last().is_some_and(u8::is_ascii_alphanumeric);
        if !key_ok {
            return Err(Error::invalid_at(
                at(),
                "a label key is 1 to 63 characters [a-z0-9._-], starting and ending with [a-z0-9]",
            ));
        }
        if v.chars().count() > 255 || v.chars().any(char::is_control) {
            return Err(Error::invalid_at(
                at(),
                "a label value is at most 255 characters without control characters",
            ));
        }
    }
    Ok(())
}

// ───────────────────────────── bootstrap ─────────────────────────────

/// `Token.bootstrap` (DECISIONS.md point 5): a POSIX `sh` script, for cloud-init user-data,
/// that uses `nca` if the host has it, else downloads the release binary of this daemon's
/// version for the host architecture from
/// `${NCA_INSTALL_URL:-https://github.com/nabedra/container-apps/releases/download/v<version>}/nca-linux-<amd64|arm64>`
/// and verifies it against `SHA256SUMS` from the same place (failing closed: no checksum
/// file, no entry or a mismatch installs nothing), then runs
/// `nca join --peer <peer> --token-stdin`, which installs the daemon, with the token on stdin.
/// The join token is the only secret it holds.
pub fn bootstrap_script(
    cluster: uuid::Uuid,
    ca_fingerprint: &str,
    peer: SocketAddr,
    scope: Scope,
    token: &str,
) -> String {
    let role = match scope {
        Scope::JoinAsController => "controller",
        Scope::JoinAuto => "worker that may later become a controller",
        _ => "worker",
    };
    let version = crate::VERSION;
    format!(
        r#"#!/bin/sh
# nca bootstrap: joins this host to cluster {cluster} as a {role}.
# The join token below pins the cluster CA (SHA-256 {ca_fingerprint}).
# Run as root (cloud-init user-data, or `sh` on the host). NCA_INSTALL_URL overrides where nca
# is downloaded from when the host has none.
set -eu
NCA_VERSION='{version}'
NCA_PEER='{peer}'
NCA_JOIN_TOKEN='{token}'
if ! command -v nca >/dev/null 2>&1; then
  case "$(uname -m)" in
    x86_64|amd64) nca_arch=amd64 ;;
    aarch64|arm64) nca_arch=arm64 ;;
    *) echo "nca bootstrap: unsupported architecture $(uname -m)" >&2; exit 1 ;;
  esac
  nca_base="${{NCA_INSTALL_URL:-{RELEASE_URL}/v$NCA_VERSION}}"
  nca_file="nca-linux-$nca_arch"
  nca_tmp="$(mktemp -d)"
  trap 'rm -rf "$nca_tmp"' EXIT
  nca_fetch() {{
    if command -v curl >/dev/null 2>&1; then
      curl -fsSL --retry 5 -o "$2" "$1"
    elif command -v wget >/dev/null 2>&1; then
      wget -q -O "$2" "$1"
    else
      echo "nca bootstrap: curl or wget is needed to install nca" >&2; exit 1
    fi
  }}
  nca_fetch "$nca_base/$nca_file" "$nca_tmp/$nca_file"
  if ! nca_fetch "$nca_base/SHA256SUMS" "$nca_tmp/SHA256SUMS"; then
    echo "nca bootstrap: cannot download $nca_base/SHA256SUMS; not installing an unverified nca" >&2; exit 1
  fi
  nca_want="$(awk -v f="$nca_file" '$2 == f || $2 == "*" f {{ print $1; exit }}' "$nca_tmp/SHA256SUMS")"
  if [ -z "$nca_want" ]; then
    echo "nca bootstrap: SHA256SUMS lists no checksum for $nca_file; not installing an unverified nca" >&2; exit 1
  fi
  if command -v sha256sum >/dev/null 2>&1; then
    nca_got="$(sha256sum "$nca_tmp/$nca_file" | awk '{{ print $1 }}')"
  elif command -v shasum >/dev/null 2>&1; then
    nca_got="$(shasum -a 256 "$nca_tmp/$nca_file" | awk '{{ print $1 }}')"
  else
    echo "nca bootstrap: sha256sum or shasum is needed to verify nca" >&2; exit 1
  fi
  if [ "$nca_got" != "$nca_want" ]; then
    echo "nca bootstrap: checksum mismatch for $nca_file (expected $nca_want, got $nca_got); not installing" >&2; exit 1
  fi
  install -m 0755 "$nca_tmp/$nca_file" /usr/local/bin/nca
fi
printf '%s\n' "$NCA_JOIN_TOKEN" | nca join --peer "$NCA_PEER" --token-stdin
"#
    )
}

// ───────────────────────────── helpers ─────────────────────────────

fn raft_of(cluster: &crate::NodeCluster) -> crate::Result<&crate::raft::RaftHandle> {
    cluster
        .raft
        .as_ref()
        .ok_or_else(|| Error::unavailable("this machine is not a voter"))
}

pub(super) fn guard_infrastructure(r: &Req, command: Command) -> Command {
    if r.scope == Scope::Infrastructure {
        Command::InfrastructureAction {
            caller: r.caller.token_id(),
            command: Box::new(command),
        }
    } else {
        command
    }
}

/// Proposes `command` with the request's `Idempotency-Key`; a rejection is its error.
pub(super) async fn propose(r: &Req, command: Command) -> crate::Result<Outcome> {
    let (cluster, _) = voter(&r.ctx)?;
    let key = idempotency(r)?;
    raft_of(cluster)?
        .propose(guard_infrastructure(r, command), key)
        .await?
}

/// The request's `Idempotency-Key`, bound to the caller and to
/// `SHA-256(METHOD "\n" path-and-query "\n" body)`.
fn idempotency(r: &Req) -> crate::Result<Option<IdempotencyKey>> {
    let mut target = r.path.clone();
    if !r.query.is_empty() {
        let mut q: Vec<String> = r.query.iter().map(|(k, v)| format!("{k}={v}")).collect();
        q.sort();
        target.push('?');
        target.push_str(&q.join("&"));
    }
    http::idempotency_key(
        &r.headers,
        &r.caller.token_id(),
        &r.method,
        &target,
        &r.body,
    )
}

/// A body that must be empty or `{}`.
fn empty_object(body: &[u8]) -> crate::Result<()> {
    if body.iter().all(u8::is_ascii_whitespace) {
        return Ok(());
    }
    let v: serde_json::Map<String, Value> = crate::contract::wire::parse(body)?;
    match v.keys().next() {
        None => Ok(()),
        Some(k) => Err(Error::invalid_at(k.as_str(), "unknown field")),
    }
}

/// The voters' advertise addresses: the peers a join token dials.
fn voter_peers(
    raft: &crate::raft::RaftHandle,
    state: &crate::state::StateReader,
) -> crate::Result<Vec<SocketAddr>> {
    let mut peers = Vec::new();
    for id in raft.membership().voters {
        if let Some(m) = state.machine(id)? {
            peers.push(m.info.advertise);
        }
    }
    Ok(peers)
}

/// The address `bootstrap` joins through: this controller's advertise address.
fn bootstrap_peer(r: &Req, peers: &[SocketAddr]) -> crate::Result<SocketAddr> {
    if let Some(a) = crate::cluster::load_advertise(&r.ctx.local)?.or(r.ctx.cfg.advertise) {
        return Ok(a);
    }
    Ok(peers.first().copied().unwrap_or(r.ctx.cfg.listen))
}

fn raw_json(status: StatusCode, body: Vec<u8>) -> Response<Body> {
    let mut resp = Response::new(Body::from(body));
    *resp.status_mut() = status;
    resp.headers_mut().insert(
        header::CONTENT_TYPE,
        HeaderValue::from_static("application/json"),
    );
    resp
}
