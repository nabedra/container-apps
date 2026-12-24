//! (1.2.2) Sleep and wake, the committed half: which apps a request wakes, the apply of
//! `WakeApp`, the `connects_to` rule for such apps and the `sleeping` status message.
//!
//! An app is request-woken when its scale is `Autoscale` with `min == 0` and it declares at
//! least one route. It may run zero pods; a request through one of its routes reaches the
//! ingress machine's wake listener (`machine::wake`), which asks a voter (`POST
//! /peer/v1/wake`). The voter proposes `WakeApp` only for an app that it reads as one to start, so
//! requests to any other app write nothing. The apply raises the count from zero to one, and only
//! from zero: it is idempotent, so any number of concurrent requests start one pod. The leader's
//! autoscaler (`scaling::sleep`) stops the last pod again after a quiet cooldown.

use super::{StateReader, activation, apply::Ctx, blueprint, db, deploy};
use crate::types::*;
use crate::v2::wire;
use crate::{Error, Result};
use rusqlite::{Connection, OptionalExtension, params};
use serde_json::Value;

/// A normalized app declaration with `Autoscale(min=0)` and at least one route.
pub(crate) fn request_woken(declared: &Value) -> bool {
    declared["scale"]["min"].as_u64() == Some(0)
        && declared["routes"].as_array().is_some_and(|r| !r.is_empty())
}

/// [`request_woken`] for a parsed declaration.
pub(crate) fn request_woken_spec(app: &wire::App) -> bool {
    matches!(&app.scale, Some(wire::Scale::Autoscale(a)) if a.min == 0) && !app.routes.is_empty()
}

/// A request-woken declaration with no external total rule: nothing but a request through
/// its routes starts it from zero, so private traffic (`connects_to`) would find no pod.
pub(crate) fn woken_only_by_requests(declared: &Value) -> bool {
    request_woken(declared)
        && !declared["scale"]["rules"]
            .as_array()
            .into_iter()
            .flatten()
            .any(|r| r["source"] == "external" && r["aggregation"] == "total")
}

/// A `connects_to` grant may not name an app that only a request wakes.
pub(super) fn check_grant_target(c: &Connection, target: &str) -> Result<()> {
    if deploy::load_decl(c, target)?.is_some_and(|d| woken_only_by_requests(&d.declared)) {
        return Err(Error::invalid_at(
            "connects_to",
            format!(
                "target {target:?} sleeps at zero pods (Autoscale min 0 with a route) and only a request through its routes wakes it; private traffic does not pass the ingress and cannot wake it"
            ),
        ));
    }
    Ok(())
}

/// An app that only a request wakes may not be the target of a connection.
pub(super) fn check_incoming(c: &Connection, id: &str, declared: &Value) -> Result<()> {
    if !woken_only_by_requests(declared) {
        return Ok(());
    }
    let source: Option<String> = c
        .query_row(
            "SELECT json_extract(spec,'$.source') FROM resource WHERE kind='connection'
                AND json_extract(spec,'$.target')=?1 ORDER BY name LIMIT 1",
            [id],
            |r| r.get(0),
        )
        .optional()?;
    if let Some(source) = source {
        let source = source.strip_prefix("_job-").unwrap_or(&source).to_string();
        return Err(Error::invalid_at(
            "scale.min",
            format!(
                "min 0 with a route makes {id:?} sleep at zero pods, and {source:?} connects to it: private traffic does not pass the ingress and cannot wake it"
            ),
        ));
    }
    Ok(())
}

/// The apply of `WakeApp`.
pub(super) fn wake(ctx: &Ctx<'_>, app: &str) -> Response {
    let result = decide(ctx.c, ctx.at, app)?;
    if result == WakeResult::Started {
        blueprint::scale(ctx, app, deploy::MAIN_POD, 1, true, None)?;
    }
    Ok(Outcome::Wake { result })
}

impl StateReader {
    /// What `WakeApp` for `app` would do at `now`.
    pub(crate) fn wake_result(&self, app: &str, now: Millis) -> Result<WakeResult> {
        self.read(|c| decide(c, now, app))
    }
}

fn decide(c: &Connection, now: Millis, app: &str) -> Result<WakeResult> {
    let Some((a, _)) = db::get_typed::<App>(c, Kind::App, "", app)? else {
        return Ok(WakeResult::NotWakeable);
    };
    let Some((pod, _)) = db::get_typed::<Pod>(c, Kind::Pod, app, deploy::MAIN_POD)? else {
        return Ok(WakeResult::NotWakeable);
    };
    if !pod
        .autoscaling
        .as_ref()
        .is_some_and(|p| p.min_replicas == 0)
    {
        return Ok(WakeResult::NotWakeable);
    }
    if let Some(run) = activation::load(c, app)?
        && (run.reason.as_deref() == Some("max_runtime")
            || (!run.stopped && run.expires_at.is_some_and(|end| end <= now)))
    {
        return Ok(WakeResult::Expired);
    }
    if a.stopped || pod.stopped {
        return Ok(WakeResult::Stopped);
    }
    if pod.replicas > 0 {
        return Ok(WakeResult::Running);
    }
    // 1.2.3: a label group of the app at its quota starts no pod (`state::quota`).
    let first = InstanceId::new(app, deploy::MAIN_POD, 0);
    let need = super::quota::need(pod.resources.as_ref());
    if super::quota::blocked(c, &first, &need)?.is_some() {
        return Ok(WakeResult::OverQuota);
    }
    Ok(WakeResult::Started)
}

/// A request-woken app's deploy that raised its count (a new app, or a changed template at
/// zero pods) starts its idle clock: the time is the autoscaler's last change of the count.
pub(super) fn deployed_awake(ctx: &Ctx<'_>, app: &str) -> Result<()> {
    ctx.c.execute(
        "INSERT INTO pod_scale_clock (app, pod, changed_at) VALUES (?1, ?2, ?3)
         ON CONFLICT(app, pod) DO UPDATE SET changed_at = excluded.changed_at",
        params![app, deploy::MAIN_POD, ctx.at],
    )?;
    Ok(())
}

/// `AppStatus.message` of a request-woken app at zero pods. Its last pod stopped once
/// `scale_down_cooldown` had passed with no request, so no request arrived since that much
/// before the stop (the last change of the count).
pub(super) fn sleeping_message(c: &Connection, app: &str, declared: &Value) -> Result<String> {
    let stopped_at: Option<Millis> = c
        .query_row(
            "SELECT changed_at FROM pod_scale_clock WHERE app = ?1 AND pod = ?2",
            params![app, deploy::MAIN_POD],
            |r| r.get(0),
        )
        .optional()?;
    let cooldown = declared["scale"]["scale_down_cooldown"]
        .as_i64()
        .unwrap_or(0);
    Ok(match stopped_at {
        Some(at) => format!(
            "sleeping: no request since {}",
            super::shortage::iso8601(at.saturating_sub(cooldown))
        ),
        None => "sleeping: no request yet".to_string(),
    })
}
