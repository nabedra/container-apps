//! Owner: P7. Volumes and volume answers (v2.md §11.5).
//!
//! - `list`, `get`: the volumes as declared (and the retained ones no app declares any more).
//! - `status`: one entry per replica slot (persistent), one for a shared volume, one per
//!   running pod (ephemeral), with backing, external id, zone, machine and state.
//! - `answer`: a volume handler's `:ready|:detached|:resized|:deleted|:failed`, matched
//!   against the volume's pending request in `apply` (`{"applied": false}` when it does not
//!   match). Idempotent; an `Idempotency-Key` replays the first answer.

use super::apps_read::page_by;
use super::deploy::read_barrier;
use super::{Req, voter};
use crate::api::http::{self, ApiResult};
use crate::error::Error;
use crate::types::{Command, IdempotencyKey, Outcome, VolumeAnswer};
use crate::v2::wire;
use axum::extract::Path;

/// Longest failure message accepted (a handler's error text, shown on the pods).
const MESSAGE_MAX: usize = 1024;
/// Longest external id, NFS export or device path accepted.
const FIELD_MAX: usize = 1024;

async fn blocking<T: Send + 'static>(
    f: impl FnOnce() -> crate::Result<T> + Send + 'static,
) -> crate::Result<T> {
    crate::probe::blocking(f).await.map_err(Error::internal)?
}

fn not_found(app: &str, name: &str) -> Error {
    Error::not_found(format!("volume {name:?} of app {app:?} not found"))
}

/// `GET /v2/volumes`: query `app_id`.
pub async fn list(r: Req) -> ApiResult {
    read_barrier(&r).await?;
    let (_, state) = voter(&r.ctx)?;
    let reader = state.clone();
    let app = r.query.get("app_id").cloned();
    let items = blocking(move || reader.volume_entries(app.as_deref())).await?;
    http::ok(&page_by(&r, items, |e| {
        format!("{}\0{}", e.app_id, e.volume.name)
    })?)
}

/// `GET /v2/apps/{app_id}/volumes/{name}`.
pub async fn get(Path((app, name)): Path<(String, String)>, r: Req) -> ApiResult {
    read_barrier(&r).await?;
    let (_, state) = voter(&r.ctx)?;
    let reader = state.clone();
    let a = app.clone();
    let entry = blocking(move || reader.volume_entries(Some(&a)))
        .await?
        .into_iter()
        .find(|e| e.volume.name == name)
        .ok_or_else(|| not_found(&app, &name))?;
    http::ok(&entry)
}

/// `GET /v2/apps/{app_id}/volumes/{name}/status`.
pub async fn status(Path((app, name)): Path<(String, String)>, r: Req) -> ApiResult {
    read_barrier(&r).await?;
    let (_, state) = voter(&r.ctx)?;
    let reader = state.clone();
    let (a, n) = (app.clone(), name.clone());
    let items = blocking(move || reader.volume_status(&a, &n))
        .await?
        .ok_or_else(|| not_found(&app, &name))?;
    http::ok(&page_by(&r, items, |s| {
        format!("{:011}", s.slot.map_or(0, |x| u64::from(x) + 1))
    })?)
}

/// `Idempotency-Key` over method, path and body.
fn key(r: &Req) -> crate::Result<Option<IdempotencyKey>> {
    http::idempotency_key(
        &r.headers,
        &r.caller.token_id(),
        &r.method,
        &r.path,
        &r.body,
    )
}

fn bounded(field: &str, value: Option<String>) -> crate::Result<Option<String>> {
    match value {
        Some(v) if v.len() > FIELD_MAX => Err(Error::invalid_at(
            field,
            format!("longer than {FIELD_MAX} bytes"),
        )),
        Some(v) if v.chars().any(char::is_control) => {
            Err(Error::invalid_at(field, "contains control characters"))
        }
        other => Ok(other),
    }
}

/// The body of an answer without fields (`{}` or empty).
fn empty_body(r: &Req) -> crate::Result<()> {
    if r.body.iter().all(u8::is_ascii_whitespace) {
        return Ok(());
    }
    let v: serde_json::Map<String, serde_json::Value> = r.json()?;
    match v.keys().next() {
        None => Ok(()),
        Some(k) => Err(Error::invalid_at(k.as_str(), "unknown field")),
    }
}

fn parse_answer(r: &Req) -> crate::Result<VolumeAnswer> {
    Ok(match r.verb() {
        Some("ready") => {
            let b: wire::VolumeReady = r.json()?;
            let external_id = bounded("external_id", b.external_id)?;
            if external_id.as_deref().is_none_or(str::is_empty) {
                return Err(Error::invalid_at("external_id", "is required"));
            }
            let nfs = bounded("nfs", b.nfs)?;
            if let Some(n) = &nfs {
                let ok = n
                    .split_once(":/")
                    .is_some_and(|(host, _)| !host.is_empty() && !host.contains(' '));
                if !ok {
                    return Err(Error::invalid_at("nfs", "an NFS export is \"host:/path\""));
                }
            }
            let device = bounded("device", b.device)?;
            if device.as_deref().is_some_and(|d| !d.starts_with('/')) {
                return Err(Error::invalid_at("device", "a device is an absolute path"));
            }
            VolumeAnswer::Ready {
                external_id,
                nfs,
                device,
            }
        }
        Some("detached") => {
            empty_body(r)?;
            VolumeAnswer::Detached
        }
        Some("resized") => {
            empty_body(r)?;
            VolumeAnswer::Resized
        }
        Some("deleted") => {
            empty_body(r)?;
            VolumeAnswer::Deleted
        }
        Some("failed") => {
            let b: wire::VolumeFailed = r.json()?;
            if b.message.len() > MESSAGE_MAX {
                return Err(Error::invalid_at(
                    "message",
                    format!("longer than {MESSAGE_MAX} bytes"),
                ));
            }
            VolumeAnswer::Failed { message: b.message }
        }
        other => {
            return Err(Error::not_found(format!("no volume action {other:?}")));
        }
    })
}

/// `POST /v2/volumes/{volume_id}:ready|detached|resized|deleted|failed`.
pub async fn answer(r: Req) -> ApiResult {
    let (cluster, _) = voter(&r.ctx)?;
    let volume_id = r.id()?.to_string();
    let answer = parse_answer(&r)?;
    let raft = cluster
        .raft
        .as_ref()
        .ok_or_else(|| Error::unavailable("this machine is not a voter"))?;
    let outcome = raft
        .propose(Command::VolumeAnswer { volume_id, answer }, key(&r)?)
        .await??;
    let applied = match outcome {
        Outcome::Applied { applied } => applied,
        Outcome::Replayed { response } => {
            if let Some(e) = response.get("Err") {
                return Err(serde_json::from_value::<Error>(e.clone())
                    .unwrap_or_else(|_| Error::conflict("replayed request failed"))
                    .into());
            }
            // The first answer's `Outcome::Applied` (tagged `type`).
            response
                .pointer("/Ok/applied")
                .and_then(serde_json::Value::as_bool)
                .unwrap_or(false)
        }
        _ => false,
    };
    http::ok(&wire::Applied { applied })
}
