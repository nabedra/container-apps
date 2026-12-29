//! Owner: P2. The deploy of apps: normalize, pin images on the API node,
//! propose one `DeployResources`. Everything state-dependent is decided in apply
//! (`state/deploy.rs`), so a deploy racing another converges there.

use super::{Req, voter};
use crate::api::http;
use crate::contract::wire;
use crate::error::{Error, Result};
use crate::types::*;
use axum::http::Uri;
use serde_json::{Value, json};

/// The fingerprint path of `r`: path and query.
pub(super) fn path_and_query(r: &Req, uri: &Uri) -> String {
    match uri.query() {
        Some(q) if !q.is_empty() => format!("{}?{q}", r.path),
        _ => r.path.clone(),
    }
}

/// Proposes one command with the request's idempotency key; the committed outcome (or the
/// replayed one) as the JSON answer.
pub(super) async fn propose(r: &Req, uri: &Uri, cmd: Command) -> Result<Value> {
    let (cluster, _) = voter(&r.ctx)?;
    let raft = cluster
        .raft
        .as_ref()
        .ok_or_else(|| Error::unavailable("this machine is not a voter"))?;
    let key = http::idempotency_key(
        &r.headers,
        &r.caller.token_id(),
        &r.method,
        &path_and_query(r, uri),
        &r.body,
    )?;
    outcome_value(raft.propose(cmd, key).await??)
}

/// The answer body of a P2 command outcome.
pub(super) fn outcome_value(o: Outcome) -> Result<Value> {
    let o = match o {
        Outcome::Replayed { response } => serde_json::from_value(response)
            .map_err(|e| Error::internal(format!("bad stored response: {e}")))?,
        o => o,
    };
    match o {
        Outcome::Deployment { deployment } => Ok(deployment),
        Outcome::Rollout { rollout } => Ok(rollout),
        Outcome::Removed { revision, removed } => {
            Ok(serde_json::to_value(wire::Removed { revision, removed })?)
        }
        _ => Ok(json!({})),
    }
}

/// Look up a committed request after the read barrier, before resolving a tag
/// or creating a fresh run. The caller must still check resource-level rights.
pub(super) fn receipt(r: &Req, uri: &Uri) -> Result<Option<Value>> {
    let key = http::idempotency_key(
        &r.headers,
        &r.caller.token_id(),
        &r.method,
        &path_and_query(r, uri),
        &r.body,
    )?;
    receipt_of(r, key.as_ref())
}

/// [`receipt`] for the key a route fingerprints itself.
pub(super) fn receipt_of(r: &Req, key: Option<&IdempotencyKey>) -> Result<Option<Value>> {
    let Some(key) = key else {
        return Ok(None);
    };
    let actor = r.caller.token_id();
    let (_, state) = voter(&r.ctx)?;
    let Some(saved) = state.idempotency(&key.key)? else {
        return Ok(None);
    };
    if actor.0 != "local"
        && !state.read(|c| {
            Ok(crate::state::tokens::get_record(c, &actor)?.is_some_and(|t| t.usable(now_ms())))
        })?
    {
        return Err(Error::unauthenticated("invalid or expired credential"));
    }
    if saved.token != actor || saved.request_hash != key.request_hash {
        return Err(Error::conflict(
            "Idempotency-Key was already used for a different request",
        ));
    }
    Ok(Some(saved.response))
}

/// A linearizable read point on this voter.
pub(super) async fn read_barrier(r: &Req) -> Result<()> {
    let (cluster, _) = voter(&r.ctx)?;
    cluster
        .raft
        .as_ref()
        .ok_or_else(|| Error::unavailable("this machine is not a voter"))?
        .read_barrier()
        .await
}

/// Resolves images through this voter's runtime with the credentials declared on them.
pub(super) struct Pinner {
    resolver: crate::scheduler::RuntimeResolver,
}

impl Pinner {
    pub(super) fn new(r: &Req) -> Result<Pinner> {
        let m = r
            .ctx
            .machine
            .as_ref()
            .ok_or_else(|| Error::unavailable("this daemon runs no container runtime"))?;
        let (cluster, state) = voter(&r.ctx)?;
        Ok(Pinner {
            resolver: crate::scheduler::RuntimeResolver {
                rt: m.runtime.clone(),
                state: state.clone(),
                data_key: cluster.identity.keys.vault_key()?.clone(),
                ecr: m.ecr.clone(),
            },
        })
    }

    /// The pin of one normalized image string; resolution errors at `path`.
    pub(super) async fn pin(
        &self,
        image: &str,
        path: &str,
        credentials: Option<&wire::ImageCredentials>,
    ) -> Result<StoredPin> {
        // A digest-pinned reference never needs the registry: without a login it is used as is.
        let login = credentials.is_some();
        let auth = match self.resolver.auth_for(image, credentials).await {
            Ok(auth) => auth,
            Err(_) if crate::scheduler::pinned_digest(image).is_some() => None,
            Err(e) => return Err(image_error(e, image, path, login)),
        };
        crate::scheduler::digest::pin_image(
            self.resolver.rt.as_ref(),
            &self.resolver.state,
            auth.as_ref(),
            image,
        )
        .await
        .map_err(|e| image_error(e, image, path, login))
    }
}

/// The credentials declared for `image` in a normalized declaration: those of its first use
/// (`pod_spec`, then the handlers in order).
pub(super) fn image_credentials(declared: &Value, image: &str) -> Option<wire::ImageCredentials> {
    let main = declared.get("pod_spec").into_iter();
    let handlers = declared
        .get("handlers")
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
        .filter_map(|h| h.get("pod_spec"));
    main.chain(handlers)
        .find(|p| p.get("image").and_then(Value::as_str) == Some(image))
        .and_then(|p| p.get("image_credentials"))
        .and_then(|c| serde_json::from_value(c.clone()).ok())
}

/// "not found" and authentication failures are `invalid` at the image's path; anything
/// else (registry unreachable) is `unavailable`. The message never carries credentials; a
/// refusal says what to do, whether the image declared credentials (`login`) or not.
fn image_error(e: Error, image: &str, path: &str, login: bool) -> Error {
    use crate::error::ErrorCode as C;
    match e.code {
        C::NotFound => Error::invalid_at(path, format!("image {image:?} was not found")),
        C::Forbidden | C::Unauthenticated => {
            Error::invalid_at(path, crate::docker::registry_refused(image, login))
        }
        C::Invalid => Error::invalid_at(path, format!("image {image:?} cannot be resolved")),
        _ => Error::unavailable(format!(
            "could not resolve image {image:?}: the registry is unreachable"
        )),
    }
}
