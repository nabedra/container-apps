//! Physical volume inventory, retained disposal and request-scoped provider callbacks.
use super::apps_read::page_by;
use super::deploy::read_barrier;
use super::{Req, voter};
use crate::api::http::{self, ApiResult};
use crate::contract::wire;
use crate::error::Error;
use crate::state::volumes;
use crate::types::{Command, VolumeReply};
use axum::http::StatusCode;
use std::collections::BTreeMap;

async fn inventory(r: &Req, app: Option<String>) -> crate::Result<Vec<wire::VolumeStatus>> {
    read_barrier(r).await?;
    let (_, state) = voter(&r.ctx)?;
    let reader = state.clone();
    crate::probe::blocking(move || reader.read(|c| volumes::inventory(c, app.as_deref())))
        .await
        .map_err(Error::internal)?
}

pub async fn list(r: Req) -> ApiResult {
    let mut items = inventory(&r, r.query.get("app_id").cloned()).await?;
    if let Some(state) = r.query.get("state") {
        let state: wire::VolumeState =
            serde_json::from_value(serde_json::Value::String(state.clone()))
                .map_err(|_| Error::invalid_at("state", "unknown volume state"))?;
        items.retain(|v| v.state == state);
    }
    http::ok(&page_by(&r, items, |v| v.volume_id.clone())?)
}

pub async fn get(r: Req) -> ApiResult {
    let id = r.id()?;
    let entry = inventory(&r, None)
        .await?
        .into_iter()
        .find(|v| v.volume_id == id)
        .ok_or_else(|| Error::not_found("volume not found"))?;
    http::ok(&entry)
}

async fn propose(r: &Req, command: Command) -> crate::Result<()> {
    let (cluster, _) = voter(&r.ctx)?;
    let raft = cluster
        .raft
        .as_ref()
        .ok_or_else(|| Error::unavailable("this machine is not a voter"))?;
    let key = http::idempotency_key(
        &r.headers,
        &r.caller.token_id(),
        &r.method,
        &r.path,
        &r.body,
    )?;
    raft.propose(command, key).await??;
    Ok(())
}

pub async fn remove(r: Req) -> ApiResult {
    if !r.body.iter().all(u8::is_ascii_whitespace)
        && !r.json::<BTreeMap<String, String>>()?.is_empty()
    {
        return Err(Error::invalid("volume removal accepts no fields").into());
    }
    propose(
        &r,
        Command::RemoveRetainedVolume {
            actor: r.caller.token_id(),
            volume_id: r.id()?.to_owned(),
        },
    )
    .await?;
    Ok(http::json_response(
        StatusCode::ACCEPTED,
        &serde_json::json!({"state":"deleting"}),
    ))
}

pub async fn answer(r: Req) -> ApiResult {
    let answer = match r.verb() {
        Some("done") => {
            let mut fields: BTreeMap<String, String> = if r.body.iter().all(u8::is_ascii_whitespace)
            {
                BTreeMap::new()
            } else {
                r.json()?
            };
            let initialize_ebs = fields.remove("initialize_ebs");
            if let Some(id) = &initialize_ebs
                && id != r.id()?
            {
                return Err(Error::invalid("wrong EBS create request").into());
            }
            let reply = VolumeReply::Done {
                initialize_ebs,
                external_id: fields.remove("external_id"),
                nfs: fields.remove("nfs"),
                device: fields.remove("device"),
            };
            if !fields.is_empty() {
                return Err(Error::invalid("unknown completion field").into());
            }
            reply
        }
        Some("failed") => {
            let b: wire::VolumeFailed = r.json()?;
            if b.message.trim().is_empty() || b.message.len() > 1024 {
                return Err(Error::invalid_at(
                    "message",
                    "expected nonblank text up to 1024 bytes",
                )
                .into());
            }
            VolumeReply::Failed {
                digest: hex::encode(aws_lc_rs::digest::digest(
                    &aws_lc_rs::digest::SHA256,
                    b.message.as_bytes(),
                )),
            }
        }
        _ => return Err(Error::not_found("unknown volume action").into()),
    };
    propose(
        &r,
        Command::AnswerVolumeRequest {
            actor: r.caller.token_id(),
            request_id: r.id()?.to_owned(),
            answer,
        },
    )
    .await?;
    http::ok(&wire::Applied { applied: true })
}
