//! A public request or a granted private TCP call can start an app at zero pods.
//! Both paths use the same idempotent wake decision and quota check. The leader's
//! autoscaler (`scaling::sleep`) stops the last pod again after a quiet cooldown.

use super::{StateReader, activation, apply::Ctx, db, deploy, disk_slots, update, workloads};
use crate::types::*;
use crate::{Error, Result};
use rusqlite::{Connection, OptionalExtension, params};
use serde_json::Value;

fn routed(declared: &Value) -> bool {
    declared["routes"].as_array().is_some_and(|r| !r.is_empty())
}

fn woken_only_by_requests(declared: &Value) -> bool {
    declared["scale"]["min"].as_u64() == Some(0)
        && !declared["scale"]["rules"]
            .as_array()
            .into_iter()
            .flatten()
            .any(|r| r["source"] == "external" && r["aggregation"] == "total")
}

/// Run a pod on deploy even before the first caller has a grant. Unrouted apps with
/// an external total rule keep their original zero-pod start, including on log replay.
pub(super) fn request_woken(declared: &Value) -> bool {
    declared["scale"]["min"].as_u64() == Some(0)
        && (routed(declared) || woken_only_by_requests(declared))
}

/// Older daemons only checked this form at the API boundary. Keep it out of the
/// replicated log until every reader can start the deployment pod.
pub(super) fn check_private_deploy(c: &Connection, batch: &DeploymentBatch) -> Result<()> {
    if batch.resources.iter().any(|(kind, d)| {
        *kind == DeclKind::App && !routed(&d.declared) && woken_only_by_requests(&d.declared)
    }) && !update::supports_1_2_10(c)?
    {
        return Err(Error::conflict(
            "private wake requires 1.2.10 or later on every controller and worker",
        ));
    }
    Ok(())
}

pub(super) fn check_grant_target(
    c: &Connection,
    target: &str,
    declared: &Value,
    protocol: Protocol,
) -> Result<()> {
    if !woken_only_by_requests(declared) {
        return Ok(());
    }
    // Apply stores even a rejected command's response for idempotent retries.
    // During a rolling update keep the exact pre-1.2.10 rejection on every voter.
    if !update::supports_1_2_10(c)? {
        return Err(Error::invalid_at(
            "connects_to",
            format!(
                "target {target:?} sleeps at zero pods (Autoscale min 0 with a route) and only a request through its routes wakes it; private traffic does not pass the ingress and cannot wake it"
            ),
        ));
    }
    if protocol == Protocol::Udp {
        return Err(Error::invalid_at(
            "connects_to",
            format!("UDP cannot wake target {target:?} from zero pods, use TCP"),
        ));
    }
    Ok(())
}

/// Check the reverse direction too, including a change to an already referenced app.
pub(super) fn check_incoming(c: &Connection, id: &str, declared: &Value) -> Result<()> {
    if !woken_only_by_requests(declared) {
        return Ok(());
    }
    let supported = update::supports_1_2_10(c)?;
    super::held::give_way(c, id, true)?;
    let source: Option<String> = c
        .query_row(
            "SELECT json_extract(spec,'$.source') FROM resource WHERE kind='connection'
                AND json_extract(spec,'$.target')=?1
                AND (NOT ?2 OR json_extract(spec,'$.protocol')='udp') ORDER BY name LIMIT 1",
            params![id, supported],
            |r| r.get(0),
        )
        .optional()?;
    if let Some(source) = source {
        let source = source.strip_prefix("_job-").unwrap_or(&source);
        if !supported {
            return Err(Error::invalid_at(
                "scale.min",
                format!(
                    "min 0 with a route makes {id:?} sleep at zero pods, and {source:?} connects to it: private traffic does not pass the ingress and cannot wake it"
                ),
            ));
        }
        if let Some(app) = super::held::keeps(c, id, true)? {
            return Err(Error::conflict(format!(
                "UDP cannot wake {id:?} from zero pods, and it is used by {app}"
            )));
        }
        return Err(Error::invalid_at(
            "scale.min",
            format!("UDP from {source:?} cannot wake {id:?} from zero pods, use TCP"),
        ));
    }
    Ok(())
}

/// The apply of `WakeApp`.
pub(super) fn wake(ctx: &Ctx<'_>, app: &str) -> Response {
    let mut result = decide(ctx.c, ctx.at, app)?;
    if result == WakeResult::Started {
        workloads::scale(ctx, app, deploy::MAIN_POD, 1, None)?;
        if disk_slots::switching(ctx.c, app, ctx.at, true)? {
            result = WakeResult::Updating;
        }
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
    let Some((pod, current)) = db::get_typed::<Pod>(c, Kind::Pod, app, deploy::MAIN_POD)? else {
        return Ok(WakeResult::NotWakeable);
    };
    if !pod
        .autoscaling
        .as_ref()
        .is_some_and(|p| p.min_replicas == 0)
    {
        let switching = !a.stopped && disk_slots::switching(c, app, now, false)?;
        return Ok(if switching {
            WakeResult::Switching
        } else {
            WakeResult::NotWakeable
        });
    }
    if let Some(run) = activation::load(c, app)?
        && (run.reason.as_deref() == Some("max_runtime")
            || (!run.stopped && run.expires_at.is_some_and(|end| end <= now)))
    {
        return Ok(WakeResult::Expired);
    }
    if a.stopped {
        return Ok(WakeResult::Stopped);
    }
    if pod.replicas > 0 {
        return Ok(if disk_slots::switching(c, app, now, true)? {
            WakeResult::Updating
        } else {
            WakeResult::Running
        });
    }
    // 1.2.3: a label group of the app at its quota starts no pod (`state::quota`).
    // (1.3.1) A slot with a disk may be for the version before (`state::disk_slots`).
    let first = InstanceId::new(app, deploy::MAIN_POD, 0);
    let due = super::disk_slots::of(c, &first)?.map_or(current, |slot| slot.due(current));
    let starts = super::steps::runs(c, app, deploy::MAIN_POD, due)?.unwrap_or(pod);
    let need = super::quota::need(starts.resources.as_ref());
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
