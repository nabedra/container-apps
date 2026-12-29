//! Heterogeneous v3 deployments. No registry I/O occurs while holding a state transaction.

use super::{Req, deploy, voter};
use crate::api::http::{self, ApiResult};
use crate::contract::{normalize, wire};
use crate::scheduler::digest::image_host;
use crate::state::batch;
use crate::types::*;
use crate::{Error, Result};
use axum::http::Uri;
use base64::{Engine as _, engine::general_purpose::URL_SAFE_NO_PAD};
use futures_util::stream::{FuturesOrdered, TryStreamExt};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Request {
    resources: Vec<Resource>,
    #[serde(default)]
    refresh_images: bool,
    #[serde(default)]
    dry_run: bool,
    #[serde(default)]
    adopt: Vec<String>,
    review_token: Option<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Resource {
    kind: String,
    spec: Value,
}

/// Authenticated by the cluster's vault key. Carry only hashes and resolved pins, never
/// copies of declarations, uploaded files or secrets.
#[derive(Serialize, Deserialize)]
struct Review {
    request: String,
    dependencies: BTreeMap<String, Value>,
    pins: Vec<StoredPins>,
}

// Serde may encounter a late shape error before an earlier semantic error.
// For rejected workloads only, rebuild the document in public field order.
// This keeps the successful path to a single normalization. Each prefix is
// checked locally, before consulting a registry or writing any state.
fn workload(kind: &str, value: &Value) -> Result<(DeclKind, String, normalize::Normalized)> {
    let internal = crate::contract::declarations::internal(kind, value.clone())?;
    if kind == "app" {
        let spec: wire::App = wire::from_value(&internal)?;
        Ok((DeclKind::App, spec.id.clone(), normalize::app(&spec)?))
    } else {
        let spec: wire::Cron = wire::from_value(&internal)?;
        Ok((
            DeclKind::Cron,
            spec.cron_id.clone(),
            normalize::cron(&spec)?,
        ))
    }
}

fn first_workload_error(kind: &str, value: &Value, original: Error) -> Error {
    let Some(input) = value.as_object() else {
        return original;
    };
    let mut prefix = json!({});
    let common = [
        "id",
        "image",
        "command",
        "env",
        "reserved_cpu",
        "max_cpu",
        "reserved_memory",
        "max_memory",
        "files",
        "stop_timeout",
        "labels",
        "requires",
        "connects_to",
    ];
    let specific: &[&str] = if kind == "app" {
        &[
            "port",
            "health",
            "metrics_port",
            "routes",
            "volumes",
            "scale",
            "max_runtime",
            "rollout",
        ]
    } else {
        &[
            "schedule",
            "timezone",
            "on",
            "infrastructure",
            "aws_role",
            "timeout",
            "retries",
            "overlap",
        ]
    };
    for &key in common.iter().chain(specific) {
        if let Some(field) = input.get(key) {
            prefix[key] = field.clone();
        } else if key != "image" {
            continue;
        }
        if key == "id" {
            continue;
        }
        if let Err(e) = workload(kind, &prefix) {
            return e;
        }
    }
    if let Some(field) = input.keys().filter(|k| prefix.get(k).is_none()).min() {
        return Error::invalid_at(field, "unknown field");
    }
    original
}

fn normalize_resource(r: &Req, resource: Resource) -> Result<(DeclKind, AppDecl)> {
    if !matches!(
        resource.kind.as_str(),
        "app" | "job" | "webhook" | "machine_scale" | "usage_webhook" | "updates" | "sandboxes"
    ) {
        return Err(Error::invalid_at("kind", "unknown deployment resource"));
    }
    let internal = if matches!(resource.kind.as_str(), "app" | "job") {
        resource.spec
    } else {
        crate::contract::declarations::internal(&resource.kind, resource.spec)?
    };
    let (kind, id, n) = match resource.kind.as_str() {
        "app" | "job" => workload(&resource.kind, &internal)
            .map_err(|e| first_workload_error(&resource.kind, &internal, e))?,
        "webhook" => {
            let spec: wire::Webhook = wire::from_value(&internal)?;
            let normalized = normalize::webhook(&spec)?;
            let (_, state) = voter(&r.ctx)?;
            crate::webhooks::target::check_declared(&r.ctx.cfg, state, &spec.url)?;
            (DeclKind::Webhook, spec.name, normalized)
        }
        "machine_scale" => (DeclKind::MachineScale, "machine_scale".into(), {
            let spec: wire::MachineScale = wire::from_value(&internal)?;
            if internal.get("zones").is_some() && spec.zones.is_empty() {
                return Err(Error::invalid_at(
                    "zones",
                    "supply three or more distinct AWS availability zones",
                ));
            }
            normalize::machine_scale(&spec)?
        }),
        "usage_webhook" => {
            let spec: wire::UsageWebhook = wire::from_value(&internal)?;
            let normalized = normalize::usage_webhook(&spec)?;
            let (_, state) = voter(&r.ctx)?;
            crate::webhooks::target::check_declared(&r.ctx.cfg, state, &spec.url)?;
            (DeclKind::UsageWebhook, "usage_webhook".into(), normalized)
        }
        "sandboxes" => {
            let (_, state) = voter(&r.ctx)?;
            state.ensure_sandbox_support()?;
            let spec: wire::Sandboxes = wire::from_value(&internal)?;
            (
                DeclKind::Sandboxes,
                "sandboxes".into(),
                normalize::sandboxes(&spec)?,
            )
        }
        "updates" => {
            let spec: wire::Updates = wire::from_value(&internal)?;
            let normalized = normalize::updates(&spec)?;
            if let Some(source) = &spec.source {
                let (_, state) = voter(&r.ctx)?;
                crate::webhooks::target::policy(&r.ctx.cfg, state)?
                    .check_url("source", source)
                    .map_err(normalize::update_source)?;
            }
            (DeclKind::Updates, "updates".into(), normalized)
        }
        _ => return Err(Error::invalid_at("kind", "unknown deployment resource")),
    };
    Ok((kind, app_decl(id, n)))
}

fn app_decl(id: String, n: normalize::Normalized) -> AppDecl {
    AppDecl {
        id,
        declared: n.declared,
        normalized_hash: n.hash.to_vec(),
        images: n
            .images
            .into_iter()
            .map(|name| (name, ImagePin::Reuse))
            .collect(),
        order: n.order,
    }
}

/// (1.2.12) What opens the new version of each app that rolls out in steps. Apply reads no
/// randomness, so the proposal brings it.
fn preview_tokens(resources: &[(DeclKind, AppDecl)]) -> BTreeMap<String, PreviewToken> {
    let steps = |(kind, d): &&(DeclKind, AppDecl)| {
        *kind == DeclKind::App && !d.declared["rollout"].is_null()
    };
    let token = || PreviewToken(uuid::Uuid::new_v4().simple().to_string());
    let apps = resources.iter().filter(steps);
    apps.map(|(_, d)| (d.id.clone(), token())).collect()
}

/// Lookups at once in one registry.
const PINS_PER_REGISTRY: usize = 4;

/// Pins every image that is not pinned yet. The images are looked up at the same time; the
/// error of the first in document order is the answer.
async fn resolve(r: &Req, batch: &mut DeploymentBatch, refresh: bool) -> Result<()> {
    let (_, state) = voter(&r.ctx)?;
    // Keyed by the image and its credentials: two resources may pull one image with
    // different logins.
    let mut lookups = Vec::new();
    let mut asked = BTreeMap::<(String, String), usize>::new();
    let mut waiting = Vec::new();
    let mut builtin = Vec::new();
    for (n, ((kind, resource), &pos)) in batch.resources.iter().zip(&batch.positions).enumerate() {
        let stored = match kind {
            DeclKind::App if !refresh => state.app_decl(&resource.id)?.map(|s| s.resolved_images),
            DeclKind::Cron if !refresh => state.cron_decl(&resource.id)?.map(|(_, p, _)| p),
            _ => None,
        };
        for image in resource.images.keys() {
            if stored.as_ref().is_some_and(|p| p.contains_key(image)) {
                continue;
            }
            // (1.2.6) No registry decides what a built-in image is, so `refresh_images` leaves it.
            if let Some(name) = crate::builtin::word(image) {
                let pinned = *kind == DeclKind::Cron
                    && state
                        .cron_decl(&resource.id)?
                        .is_some_and(|(_, p, _)| p.contains_key(image));
                if !pinned {
                    let pin = crate::builtin::pin(name).map_err(|e| batch::at(pos, e))?;
                    builtin.push((n, image.clone(), pin));
                }
                continue;
            }
            let credentials = deploy::image_credentials(&resource.declared, image);
            let key = (
                image.clone(),
                serde_json::to_string(&credentials).unwrap_or_default(),
            );
            let lookup = *asked.entry(key).or_insert_with(|| {
                lookups.push((image.clone(), credentials, pos));
                lookups.len() - 1
            });
            waiting.push((n, image.clone(), lookup));
        }
    }
    let mut pinned = |n: usize, image: String, pin: StoredPin| {
        batch.resources[n].1.images.insert(
            image,
            ImagePin::Resolved {
                reference: pin.reference,
                architectures: pin.platforms,
            },
        );
    };
    for (n, image, pin) in builtin {
        pinned(n, image, pin);
    }
    if lookups.is_empty() {
        return Ok(());
    }
    let pinner = deploy::Pinner::new(r)?;
    let mut registries = BTreeMap::<&str, tokio::sync::Semaphore>::new();
    for (image, ..) in &lookups {
        registries
            .entry(image_host(image))
            .or_insert_with(|| tokio::sync::Semaphore::new(PINS_PER_REGISTRY));
    }
    let (pinner, registries) = (&pinner, &registries);
    let pins: Vec<StoredPin> = lookups
        .iter()
        .map(|(image, credentials, pos)| async move {
            let _turn = registries[image_host(image)]
                .acquire()
                .await
                .map_err(Error::internal)?;
            pinner
                .pin(image, "image", credentials.as_ref())
                .await
                .map_err(|e| batch::at(*pos, e))
        })
        .collect::<FuturesOrdered<_>>()
        .try_collect()
        .await?;
    for (n, image, lookup) in waiting {
        pinned(n, image, pins[lookup].clone());
    }
    Ok(())
}

/// EDGE-024: asks every machine that stores a `local` persistent volume this deploy grows
/// (each slot, running or not) for its free disk and the bytes the volume holds there, at
/// most 32 machines at a time, and records the answers in the batch: apply refuses a growth
/// beyond them at the volume's `size`, in document order with every other refusal. A machine
/// that does not answer, or whose count is incomplete, is left out and held to its accounted
/// disk only. A deploy that grows no `local` volume asks nothing.
async fn measure_growth(r: &Req, batch: &mut DeploymentBatch) -> Result<()> {
    let (cluster, state) = voter(&r.ctx)?;
    let growths = batch::local_growths(state, batch)?;
    let asks: Vec<_> = growths
        .iter()
        .flat_map(|g| g.machines.iter().map(move |m| (g, m)))
        .collect();
    let mut measured = Vec::new();
    for chunk in asks.chunks(32) {
        let answers = futures_util::future::join_all(chunk.iter().map(|(g, m)| {
            crate::api::peer::volume_usage_on(&r.ctx, cluster, m, &g.app, &g.volume, g.scope)
        }))
        .await;
        for ((g, m), usage) in chunk.iter().zip(answers) {
            let Some(u) = usage.filter(|u| !u.partial) else {
                continue;
            };
            let Some(free_bytes) = u.free_bytes else {
                continue;
            };
            measured.push(MeasuredVolume {
                app: g.app.clone(),
                volume: g.volume.clone(),
                machine: m.id,
                copies: u.copies,
                held_bytes: u.total_bytes,
                free_bytes,
            });
        }
    }
    batch.measured = measured;
    Ok(())
}

fn invalid_review() -> Error {
    Error::conflict(
        "review token does not match this cluster, caller or deployment; make the preview again",
    )
}

pub async fn deploy(uri: Uri, r: Req) -> ApiResult {
    let req: Request = r.json().map_err(batch::in_body)?;
    let (cluster, state) = voter(&r.ctx)?;
    let actor = r.caller.token_id();
    // Direct app updates can be linearized by the write itself. Only defer
    // ReadIndex when no preview, external lookup, adoption, scoped preflight or
    // local receipt can influence the response.
    let direct = r.scope == wire::Scope::Admin
        && !req.dry_run
        && !req.refresh_images
        && req.review_token.is_none()
        && req.adopt.is_empty()
        && req.resources.iter().all(|d| d.kind == "app")
        && matches!(deploy::receipt(&r, &uri), Ok(None));
    if !direct {
        deploy::read_barrier(&r).await?;
    }
    if req.resources.is_empty() || (req.dry_run && req.review_token.is_some()) {
        return Err(
            Error::invalid("supply resources and use a review token only on commit").into(),
        );
    }
    let mut seen = BTreeSet::new();
    let mut resources = Vec::new();
    for (i, resource) in req.resources.into_iter().enumerate() {
        let (kind, decl) = normalize_resource(&r, resource).map_err(|e| batch::at(i, e))?;
        // Earlier replicas would omit this responder's reservation and run.
        // Gate only the new declaration, before it can enter the replicated log.
        if kind == DeclKind::Cron
            && decl.declared["on"][0] == event_type::NAT_RECONCILE
            && !state.settled()?
        {
            return Err(Error::conflict(
                "wait for the cluster update to finish before deploying nat.reconcile",
            )
            .into());
        }
        if !seen.insert((kind, decl.id.clone())) {
            return Err(Error::invalid_at(format!("resources[{i}]"), "duplicate resource").into());
        }
        resources.push((kind, decl, i));
    }
    resources.sort_by(|(ka, a, _), (kb, b, _)| (ka, &a.id).cmp(&(kb, &b.id)));
    let (resources, positions): (Vec<_>, Vec<_>) =
        resources.into_iter().map(|(k, d, i)| ((k, d), i)).unzip();
    let mut batch = DeploymentBatch {
        actor,
        tokens: preview_tokens(&resources),
        resources,
        positions,
        adopt: req.adopt,
        expected: None,
        measured: Vec::new(),
        zone_check: None,
    };
    batch.adopt.sort();
    if direct {
        if batch::reusable_apps(state, &batch)? {
            // The state machine authenticates the actor, checks idempotency
            // and requires each image pin still to exist, all in one commit.
            measure_growth(&r, &mut batch).await?;
            return http::ok(&deploy::propose(&r, &uri, Command::DeployResources { batch }).await?);
        }
        deploy::read_barrier(&r).await?;
    }
    // A fresh receipt check precedes all external image resolution.
    let receipt = if req.dry_run {
        None
    } else {
        deploy::receipt(&r, &uri)?
    };
    // A prior receipt authenticates the request bytes, not present-day authority.
    // Recheck the workload incarnation and protected bindings even on a replay.
    batch::preflight(state, &batch)?;
    if let Some(saved) = receipt {
        let outcome: Response = serde_json::from_value(saved).map_err(Error::internal)?;
        return http::ok(&deploy::outcome_value(outcome?)?);
    }
    // Before the preview of a dry run too, so that it answers as the commit would.
    if let Some(check) = state.zone_check(&batch)? {
        if !state.settled()? {
            return Err(Error::conflict(
                "wait for every participant to finish updating before enabling zones",
            )
            .into());
        }
        crate::ecr::verify_subnets(r.ctx.cfg.metadata_url.as_deref(), &check).await?;
        batch.zone_check = Some(check);
    }
    measure_growth(&r, &mut batch).await?;
    let request = || {
        let hashes: Vec<_> = batch
            .resources
            .iter()
            .map(|(k, d)| (k, &d.normalized_hash))
            .collect();
        let value = json!([
            "nca-v3-deploy",
            cluster.identity.cluster,
            batch.actor,
            hashes,
            batch.adopt,
            req.refresh_images
        ]);
        hex::encode(aws_lc_rs::digest::digest(
            &aws_lc_rs::digest::SHA256,
            &normalize::canonical_bytes(&value),
        ))
    };
    let fingerprint = (req.dry_run || req.review_token.is_some()).then(request);
    if let Some(token) = req.review_token {
        let sealed = URL_SAFE_NO_PAD
            .decode(token)
            .map_err(|_| invalid_review())?;
        let bytes = cluster
            .identity
            .keys
            .vault_key()?
            .open(&sealed)
            .map_err(|_| invalid_review())?;
        let review: Review = serde_json::from_slice(&bytes).map_err(|_| invalid_review())?;
        if Some(review.request) != fingerprint || review.pins.len() != batch.resources.len() {
            return Err(invalid_review().into());
        }
        for ((_, decl), pins) in batch.resources.iter_mut().zip(review.pins) {
            if !decl.images.keys().eq(pins.keys()) {
                return Err(invalid_review().into());
            }
            for (image, pin) in pins {
                decl.images.insert(
                    image,
                    ImagePin::Resolved {
                        reference: pin.reference,
                        architectures: pin.platforms,
                    },
                );
            }
        }
        batch.expected = Some(review.dependencies);
    } else {
        resolve(&r, &mut batch, req.refresh_images).await?;
        if let Some(request) = fingerprint {
            let (changes, pins, dependencies) = batch::preview(state, &batch)?;
            let resolved_images: BTreeMap<_, _> = batch
                .resources
                .iter()
                .zip(&pins)
                .filter(|(_, p)| !p.is_empty())
                .map(|((kind, d), p)| (batch::name(*kind, &d.id), batch::plain_images(p)))
                .collect();
            let review = Review {
                request,
                dependencies,
                pins,
            };
            let bytes = serde_json::to_vec(&review).map_err(Error::internal)?;
            let token = URL_SAFE_NO_PAD.encode(cluster.identity.keys.vault_key()?.seal(&bytes)?);
            return http::ok(
                &json!({"changes": changes, "resolved_images": resolved_images, "review_token":token}),
            );
        }
    }
    http::ok(&deploy::propose(&r, &uri, Command::DeployResources { batch }).await?)
}

/// (1.2.12) `POST /v3/apps/{app_id}:redeploy`: a new version of what the app declares, with every
/// tag looked up again, or with another image.
pub(super) async fn redeploy(uri: &Uri, r: &Req, id: &str) -> ApiResult {
    let body: wire::RedeployRequest = r.json_or_default()?;
    let expected = http::if_match(&r.headers)?;
    deploy::read_barrier(r).await?;
    let (_, state) = voter(&r.ctx)?;
    let stored = state.app_decl(id)?;
    if let Some(saved) = deploy::receipt(r, uri)? {
        let outcome: Response = serde_json::from_value(saved).map_err(Error::internal)?;
        return http::ok(&deploy::outcome_value(outcome.map_err(own)?)?);
    }
    let mut stored = stored.ok_or_else(|| Error::not_found(format!("app {id:?} not found")))?;
    if expected.is_some_and(|revision| revision != stored.revision) {
        return Err(Error::conflict(format!("stale app version for {id}")).into());
    }
    if let Some(image) = &body.image {
        with_image(&mut stored.declared, image)?;
    }
    let app = app_decl(id.to_string(), normalize::stored(stored.declared));
    let resources = vec![(DeclKind::App, app)];
    let mut batch = DeploymentBatch {
        actor: r.caller.token_id(),
        tokens: preview_tokens(&resources),
        resources,
        positions: vec![0],
        adopt: Vec::new(),
        expected: None,
        measured: Vec::new(),
        zone_check: None,
    };
    batch::preflight_redeploy(state, &batch)?;
    resolve(r, &mut batch, true).await.map_err(own)?;
    let cmd = Command::Redeploy {
        batch,
        revision: stored.revision,
    };
    http::ok(&deploy::propose(r, uri, cmd).await.map_err(own)?)
}

/// `declared` with `image` as the one that its pods run, pulled with the same login.
fn with_image(declared: &mut Value, image: &str) -> Result<()> {
    crate::contract::declarations::check_reference("image", image)?;
    let image = crate::contract::validate::normalize_image(image)
        .map_err(|why| Error::invalid_at("image", why))?;
    let pod = declared
        .get_mut("pod_spec")
        .and_then(Value::as_object_mut)
        .ok_or_else(|| Error::invalid_at("image", "this app runs no image of its own"))?;
    let before = pod.get("image").and_then(Value::as_str).unwrap_or_default();
    if pod.get("image_credentials").is_some_and(|c| !c.is_null())
        && image_host(before) != image_host(&image)
    {
        return Err(Error::invalid_at(
            "image",
            format!(
                "the app declares credentials for {}, not for {}: deploy it with the image and \
                 its credentials",
                image_host(before),
                image_host(&image)
            ),
        ));
    }
    pod.insert("image".into(), Value::String(image));
    Ok(())
}

/// An error of the only resource of a redeploy, whose body names no `resources`.
fn own(mut e: Error) -> Error {
    const ITEM: &str = "resources[0].";
    if let Some(field) = e.path.as_deref().and_then(|p| p.strip_prefix(ITEM)) {
        e.message = e.message.replacen(ITEM, "", 1);
        e.path = Some(field.to_string());
    }
    e
}
