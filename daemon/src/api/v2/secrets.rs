//! Owner: P5. Secrets (v2.md §11.7).
//!
//! Values are sealed with the cluster data key on the serving voter and committed as
//! `PutSecret` with a keyed digest of the value (`state::secrets::value_digest`), so `apply`
//! can tell an identical `set` (no new version, no rollout) from a change. Plaintext never
//! leaves this handler: answers carry `SecretInfo` (name, version, updated_at) only.

use super::Req;
use crate::api::http::{self, ApiResult};
use crate::error::{Error, ErrorCode};
use crate::state::secrets::{SecretInfoRow, value_digest};
use crate::types::{Command, IdempotencyKey, Outcome, SecretWrite};
use crate::v2::wire::{self, RemovedOnly, SecretInfo, SecretValue};

/// v2.md §7.6: a secret value is 1 byte to 1 MiB of UTF-8.
const VALUE_MAX: usize = 1 << 20;

/// v2.md §1 IDs: a lowercase DNS label, 1-63 chars.
pub(super) fn check_label(name: &str, what: &str) -> crate::Result<()> {
    let b = name.as_bytes();
    let ok = !b.is_empty()
        && b.len() <= 63
        && b.iter()
            .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || *c == b'-')
        && b[0] != b'-'
        && b[b.len() - 1] != b'-';
    if ok {
        Ok(())
    } else {
        Err(Error::invalid(format!(
            "bad {what} {name:?}: a lowercase DNS label of 1-63 letters, digits and '-', starting and ending with a letter or digit"
        )))
    }
}

pub(super) fn idempotency_key(r: &Req) -> crate::Result<Option<IdempotencyKey>> {
    http::idempotency_key(
        &r.headers,
        &r.caller.token_id(),
        &r.method,
        &r.path,
        &r.body,
    )
}

/// Proposes one command on this voter; a command `apply` refused comes back as its error.
pub(super) async fn propose(
    r: &Req,
    command: Command,
    key: Option<IdempotencyKey>,
) -> crate::Result<Outcome> {
    let (cluster, _) = super::voter(&r.ctx)?;
    let raft = cluster
        .raft
        .as_ref()
        .ok_or_else(|| Error::unavailable("this machine is not a voter"))?;
    raft.propose(command, key).await?
}

/// The `Outcome::Secret` of a v2 `PutSecret`, also out of a replayed receipt.
pub(super) fn secret_outcome(o: Outcome) -> crate::Result<(u64, crate::types::Millis)> {
    match o {
        Outcome::Secret {
            version,
            updated_at,
            ..
        } => Ok((version, updated_at)),
        Outcome::Replayed { response } => match serde_json::from_value(response) {
            Ok(Outcome::Secret {
                version,
                updated_at,
                ..
            }) => Ok((version, updated_at)),
            _ => Err(Error::internal(
                "the stored answer of this Idempotency-Key is not a secret write",
            )),
        },
        other => Err(Error::internal(format!(
            "unexpected outcome of a secret write: {}",
            outcome_type(&other)
        ))),
    }
}

/// The outcome's type tag only (never its fields).
fn outcome_type(o: &Outcome) -> String {
    serde_json::to_value(o)
        .ok()
        .and_then(|v| v.get("type").and_then(|t| t.as_str()).map(str::to_string))
        .unwrap_or_default()
}

/// `DeleteSecret` as `{"removed": bool}`: a missing secret is `removed: false`.
pub(super) async fn remove_secret(r: &Req, name: String) -> ApiResult {
    let key = idempotency_key(r)?;
    let subject = format!("secret/{name}");
    let removed = match propose(r, Command::DeleteSecret { name }, key).await {
        Ok(outcome) => {
            if !matches!(outcome, Outcome::Replayed { .. }) {
                r.audit("secret.removed", &subject);
            }
            true
        }
        Err(e) if e.code == ErrorCode::NotFound => false,
        Err(e) => return Err(e.into()),
    };
    http::ok(&RemovedOnly { removed })
}

fn info(row: SecretInfoRow) -> SecretInfo {
    SecretInfo {
        name: row.name,
        version: row.version,
        updated_at: row.updated_at,
    }
}

/// `GET /v2/secrets`.
pub async fn list(r: Req) -> ApiResult {
    let (_, state) = super::voter(&r.ctx)?;
    let paging = super::events::cluster_pagination(&r, ("v2/secrets", r.caller.token_id()))?;
    super::deploy::read_barrier(&r).await?;
    let page = state.secret_infos(&paging.request)?;
    http::ok(&wire::Page {
        items: page.items.into_iter().map(info).collect::<Vec<_>>(),
        next_page_token: paging.next_token(page.next_page_token)?,
    })
}

/// `GET /v2/secrets/{name}`: metadata only.
pub async fn get(r: Req) -> ApiResult {
    let name = r.id()?;
    check_label(name, "secret name")?;
    let (_, state) = super::voter(&r.ctx)?;
    super::deploy::read_barrier(&r).await?;
    let row = state
        .secret_info(name)?
        .ok_or_else(|| Error::not_found(format!("secret {name:?} not found")))?;
    http::ok(&info(row))
}

/// `PUT /v2/secrets/{name}` (`rotate: false`) and `POST /v2/secrets/{name}:rotate`.
async fn write(r: &Req, rotate: bool) -> ApiResult {
    let name = r.id()?.to_string();
    check_label(&name, "secret name")?;
    let body: SecretValue = r.json()?;
    if body.value.is_empty() || body.value.len() > VALUE_MAX {
        return Err(Error::invalid_at("value", "must be 1 byte to 1 MiB of UTF-8").into());
    }
    let key = idempotency_key(r)?;
    let (cluster, _) = super::voter(&r.ctx)?;
    let data_key = cluster.identity.keys.vault_key()?;
    let ciphertext = data_key.seal(body.value.as_bytes())?;
    let digest = value_digest(data_key, &name, body.value.as_bytes());
    drop(body);
    let command = Command::PutSecret {
        name: name.clone(),
        ciphertext,
        v2: Some(SecretWrite { digest, rotate }),
    };
    let outcome = propose(r, command, key).await?;
    // A retry with the same `Idempotency-Key` committed nothing new; an identical value
    // committed and changed nothing.
    if let Outcome::Secret { changed, .. } = &outcome {
        let subject = format!("secret/{name}");
        let result = if *changed { "ok" } else { "unchanged" };
        r.audit_outcome("secret.set", &subject, result);
    }
    let (version, updated_at) = secret_outcome(outcome)?;
    http::ok(&SecretInfo {
        name,
        version,
        updated_at,
    })
}

/// `PUT /v2/secrets/{name}`: an identical value keeps its version and rolls nothing out.
pub async fn put(r: Req) -> ApiResult {
    write(&r, false).await
}

/// `DELETE /v2/secrets/{name}`: `409` while referenced; missing is `removed: false`.
pub async fn remove(r: Req) -> ApiResult {
    let name = r.id()?.to_string();
    check_label(&name, "secret name")?;
    remove_secret(&r, name).await
}

/// `POST /v2/secrets/{name}:rotate`: always a new version; `404` if absent.
pub async fn action(r: Req) -> ApiResult {
    match r.verb() {
        Some("rotate") => write(&r, true).await,
        other => Err(Error::not_found(format!(
            "no action {:?} on /v2/secrets/{{name}}",
            other.unwrap_or("")
        ))
        .into()),
    }
}
