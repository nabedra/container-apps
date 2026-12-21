//! Owner: P2. Batch deploys (v2.md §7, §11.1) and the deploy path shared with
//! `PUT /v2/apps/{app_id}` (`apps_write.rs`): normalize, pin images on the API node (§8),
//! propose one `DeployApps`. Everything state-dependent is decided in apply
//! (`state/deploy.rs`), so a deploy racing another converges there.

use super::{Req, voter};
use crate::api::http::{self, ApiResult};
use crate::error::{Error, Result};
use crate::types::*;
use crate::v2::{normalize, wire};
use axum::http::Uri;
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};

/// `POST /v2/apps:deploy`.
pub async fn deploy_batch(uri: Uri, r: Req) -> ApiResult {
    let batch: wire::DeployBatch = r.json()?;
    if batch.apps.is_empty() {
        return Err(Error::invalid_at("apps", "at least one app is required").into());
    }
    let mut seen = BTreeSet::new();
    for (i, a) in batch.apps.iter().enumerate() {
        if !seen.insert(a.id.as_str()) {
            return Err(Error::invalid_at(
                format!("apps[{i}].id"),
                format!("app {:?} appears more than once in this deploy", a.id),
            )
            .into());
        }
    }
    let refresh = http::flag(&r.query, "refresh_images");
    let decls = prepare(&r, &batch.apps, true, refresh).await?;
    let cmd = Command::DeployApps {
        apps: decls,
        expected_revision: http::if_match(&r.headers)?,
        refresh,
        batch: true,
    };
    http::ok(&propose(&r, &uri, cmd).await?)
}

/// The fingerprint path of `r`: path and query (v2.md §6.1).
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

    /// The pin of one normalized image string; resolution errors as v2.md §8 at `path`.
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
        crate::scheduler::digest::pin_image(self.resolver.rt.as_ref(), auth.as_ref(), image)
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

/// §8: "not found" and authentication failures are `invalid` at the image's path; anything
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

/// Image string -> the §5 path of its first use in the request: `pod_spec.image`, else the
/// handler the request lists first (`order` maps the normalized handlers, sorted by event,
/// back to the request's indices).
fn image_paths(declared: &Value, order: &normalize::RequestOrder) -> BTreeMap<String, String> {
    let mut first: BTreeMap<String, Option<usize>> = BTreeMap::new();
    if let Some(i) = declared.pointer("/pod_spec/image").and_then(Value::as_str) {
        first.insert(i.to_string(), None);
    }
    if let Some(hs) = declared.get("handlers").and_then(Value::as_array) {
        for (n, h) in hs.iter().enumerate() {
            if let Some(i) = h.pointer("/pod_spec/image").and_then(Value::as_str) {
                let j = order.handler(n);
                first
                    .entry(i.to_string())
                    .and_modify(|at| {
                        if at.is_some_and(|k| j < k) {
                            *at = Some(j);
                        }
                    })
                    .or_insert(Some(j));
            }
        }
    }
    first
        .into_iter()
        .map(|(image, at)| {
            let path = match at {
                None => "pod_spec.image".to_string(),
                Some(j) => format!("handlers[{j}].pod_spec.image"),
            };
            (image, path)
        })
        .collect()
}

/// Normalizes each app and settles its image pins (§8): an image string already pinned in
/// the stored declaration is `Reuse` unless `refresh`; any other is resolved now (once per
/// distinct string in the request). Errors carry `apps[i].` in a batch.
pub(super) async fn prepare(
    r: &Req,
    apps: &[wire::App],
    batch: bool,
    refresh: bool,
) -> Result<Vec<AppDecl>> {
    let (_, state) = voter(&r.ctx)?;
    let at = |i: usize, e: Error| {
        if batch {
            wire::prefix_path(&format!("apps[{i}]"), e)
        } else {
            e
        }
    };
    let mut normalized = Vec::with_capacity(apps.len());
    for (i, a) in apps.iter().enumerate() {
        normalized.push(normalize::app(a).map_err(|e| at(i, e))?);
    }
    let mut pinner: Option<Pinner> = None;
    // Keyed by the image and its credentials: two apps may pull one image with different logins.
    let mut resolved: BTreeMap<(String, String), StoredPin> = BTreeMap::new();
    let mut out = Vec::with_capacity(apps.len());
    for (i, (a, n)) in apps.iter().zip(normalized).enumerate() {
        let stored = state.app_decl(&a.id)?;
        let paths = image_paths(&n.declared, &n.order);
        // Resolved in the order of their first use in the request, so the first image that
        // cannot be resolved is the first in document order (v2.md §5), not the first by name.
        let mut ordered: Vec<&String> = n.images.iter().collect();
        ordered.sort_by_cached_key(|image| {
            paths
                .get(*image)
                .map(|p| normalize::document_position(p))
                .unwrap_or_default()
        });
        let mut images = BTreeMap::new();
        for image in ordered {
            let reuse = !refresh
                && stored
                    .as_ref()
                    .is_some_and(|s| s.resolved_images.contains_key(image));
            if reuse {
                images.insert(image.clone(), ImagePin::Reuse);
                continue;
            }
            let credentials = image_credentials(&n.declared, image);
            let key = (
                image.clone(),
                serde_json::to_string(&credentials).unwrap_or_default(),
            );
            let pin = match resolved.get(&key) {
                Some(p) => p.clone(),
                None => {
                    if pinner.is_none() {
                        pinner = Some(Pinner::new(r)?);
                    }
                    let path = paths
                        .get(image)
                        .cloned()
                        .unwrap_or_else(|| "pod_spec.image".to_string());
                    let p = pinner
                        .as_ref()
                        .ok_or_else(|| Error::internal("no image resolver"))?
                        .pin(image, &path, credentials.as_ref())
                        .await
                        .map_err(|e| at(i, e))?;
                    resolved.insert(key, p.clone());
                    p
                }
            };
            images.insert(
                image.clone(),
                ImagePin::Resolved {
                    reference: pin.reference,
                    architectures: pin.platforms,
                },
            );
        }
        out.push(AppDecl {
            id: a.id.clone(),
            declared: n.declared,
            normalized_hash: n.hash.to_vec(),
            images,
            order: n.order,
        });
    }
    Ok(out)
}
