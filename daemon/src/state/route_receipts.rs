//! First successful ingress load and subsequent committed upstream losses.

use super::{apply::Ctx, db};
use crate::error::{Error, ErrorCode, Result};
use crate::leader::{LeaderContext, LeaderTask};
use crate::types::*;
use rusqlite::{Connection, params};
use std::collections::BTreeSet;
use std::time::Duration;

pub(super) fn active(c: &Connection) -> Result<bool> {
    match db::meta_get(c, "route_receipts")? {
        0 => Ok(false),
        1 => Ok(true),
        _ => Err(Error::unavailable("unsupported route receipt protocol")),
    }
}

pub(super) fn validate_snapshot(c: &Connection) -> Result<()> {
    let version = c.query_row(
        "SELECT COALESCE((SELECT value FROM snap.state_meta WHERE key = 'route_receipts'), 0)",
        [],
        |r| r.get::<_, i64>(0),
    )?;
    if !matches!(version, 0 | 1) || version == 0 && active(c)? {
        return Err(Error::unavailable(
            "incompatible snapshot route receipt protocol",
        ));
    }
    if version == 1
        && !c.query_row(
            "SELECT EXISTS(SELECT 1 FROM snap.sqlite_master
         WHERE type = 'table' AND name = 'route_ready_receipt')",
            [],
            |r| r.get::<_, bool>(0),
        )?
    {
        return Err(Error::unavailable("snapshot lacks route receipts"));
    }
    Ok(())
}

pub(super) fn activate(ctx: &Ctx<'_>, membership_idx: LogIndex) -> Response {
    if active(ctx.c)? {
        return Ok(Outcome::Ignored);
    }
    if ctx.membership_idx != Some(membership_idx) {
        return Err(Error::conflict("Raft membership changed before activation"));
    }
    db::meta_set(ctx.c, "route_receipts", 1)?;
    Ok(Outcome::Done)
}

fn ready(c: &Connection, app: &str, pod: &str) -> Result<bool> {
    // '/' to '0' is the exact lexicographic range for this literal app/pod prefix.
    Ok(c.prepare_cached(
        "SELECT EXISTS(SELECT 1 FROM allocation a JOIN machine m ON m.id = a.machine
         WHERE a.instance >= ?1 AND a.instance < ?2 AND a.state = 'active' AND a.status = 'ready'
         AND NOT EXISTS (SELECT 1 FROM rollout_traffic_hold h WHERE h.instance = a.instance
             AND h.generation = a.generation AND h.allocated_at = a.allocated_at)
         AND m.joined = 1 AND m.reachable = 1)",
    )?
    .query_row(
        params![format!("{app}/{pod}/"), format!("{app}/{pod}0")],
        |row| row.get(0),
    )?)
}

pub(super) fn record_ready(
    ctx: &Ctx<'_>,
    machine: MachineId,
    receipt: &RouteReadyReceipt,
) -> Response {
    if !active(ctx.c)? {
        return Err(Error::unavailable("route receipts are inactive"));
    }
    let Some(ingress) = db::get_machine(ctx.c, machine)? else {
        return Ok(Outcome::Ignored);
    };
    if !ingress.joined
        || !ingress.reachable
        || !(ingress.info.ingress
            || ingress
                .info
                .labels
                .get("ingress")
                .is_some_and(|v| v == "true"))
    {
        return Ok(Outcome::Ignored);
    }
    let Some(row) = db::get_resource(ctx.c, Kind::Route, &receipt.app, &receipt.route)? else {
        return Ok(Outcome::Ignored);
    };
    if row.version != receipt.version {
        return Ok(Outcome::Ignored);
    }
    let route = db::typed::<Route>(&row)?;
    let Some((pod, _)) = route
        .target
        .rsplit_once(':')
        .filter(|(pod, port)| !pod.is_empty() && port.parse::<u16>().is_ok_and(|port| port != 0))
    else {
        return Ok(Outcome::Ignored);
    };
    if !ready(ctx.c, &receipt.app, pod)? {
        return Ok(Outcome::Ignored);
    }
    let changed = ctx.c.execute(
        "INSERT INTO route_ready_receipt (app, route, version, pod, has_upstreams)
         VALUES (?1, ?2, ?3, ?4, 1)
         ON CONFLICT(app, route) DO UPDATE SET version = excluded.version, pod = excluded.pod,
         has_upstreams = 1 WHERE route_ready_receipt.version != excluded.version",
        params![receipt.app, receipt.route, db::i(row.version), pod],
    )?;
    if changed == 0 {
        return Ok(Outcome::Ignored);
    }
    ctx.event(
        event_type::ROUTE_READY,
        route_data(&receipt.app, &receipt.route, &route, None),
    )?;
    Ok(Outcome::Done)
}

/// The `data` of `route.ready` and, with a `message`, `route.failed` (v2.md §12.2):
/// `{"app_id", "route_id", "domain", "path"[, "message"]}`. `route_id` is the route's
/// internal row name (opaque, stable for one `(domain, path)` of the app).
fn route_data(
    app: &str,
    route_id: &str,
    route: &Route,
    message: Option<&str>,
) -> serde_json::Value {
    let mut data = serde_json::json!({
        "app_id": app,
        "route_id": route_id,
        "domain": route.domain,
        "path": route.path,
    });
    if let Some(m) = message {
        data["message"] = serde_json::json!(m);
    }
    data
}

/// Scope the health update to routes that have actually served this pod/version. Only a
/// committed Ready transition can rearm a route after loss, never a repeated proxy receipt.
pub(super) fn target_changed(ctx: &Ctx<'_>, app: &str, pod: &str) -> Result<()> {
    if !active(ctx.c)? {
        return Ok(());
    }
    let existing: Vec<(String, bool)> = {
        let mut query = ctx.c.prepare_cached(
            "SELECT w.route, w.has_upstreams FROM route_ready_receipt w JOIN resource r
              ON r.kind = 'route' AND r.app = w.app AND r.name = w.route AND r.version = w.version
             WHERE w.app = ?1 AND w.pod = ?2 ORDER BY w.route",
        )?;
        query
            .query_map(params![app, pod], |r| Ok((r.get(0)?, r.get(1)?)))?
            .collect::<rusqlite::Result<_>>()?
    };
    if existing.is_empty() {
        return Ok(());
    }
    let available = ready(ctx.c, app, pod)?;
    for (route, was_available) in existing {
        if available == was_available {
            continue;
        }
        ctx.c.execute(
            "UPDATE route_ready_receipt SET has_upstreams = ?3 WHERE app = ?1 AND route = ?2",
            params![app, route, available],
        )?;
        if !available {
            let spec = match db::get_resource(ctx.c, Kind::Route, app, &route)? {
                Some(row) => db::typed::<Route>(&row)?,
                None => Route::default(),
            };
            ctx.event(
                event_type::ROUTE_FAILED,
                route_data(
                    app,
                    &route,
                    &spec,
                    Some("no ready pod serves this route any more"),
                ),
            )?;
        }
    }
    Ok(())
}

pub(super) fn machine_targets_changed(
    ctx: &Ctx<'_>,
    allocations: &[AllocationRecord],
) -> Result<()> {
    if !active(ctx.c)? {
        return Ok(());
    }
    let affected: BTreeSet<_> = allocations
        .iter()
        .filter(|a| a.status == CommittedStatus::Ready && a.state == AllocationState::Active)
        .map(|a| (a.instance.app.as_str(), a.instance.pod.as_str()))
        .collect();
    for (app, pod) in affected {
        target_changed(ctx, app, pod)?;
    }
    Ok(())
}

pub(crate) struct ActivationTask;

#[async_trait::async_trait]
impl LeaderTask for ActivationTask {
    fn name(&self) -> &'static str {
        "route-receipt-activation"
    }

    fn interval(&self, _cfg: &crate::NodeConfig) -> Duration {
        Duration::from_secs(3)
    }

    async fn tick(&mut self, ctx: &LeaderContext) -> Result<()> {
        if ctx.raft.route_receipts_active() {
            return Ok(());
        }
        let Some(membership_idx) = ctx.raft.membership_index() else {
            return Ok(());
        };
        match ctx
            .propose(Command::ActivateRouteReceipts { membership_idx })
            .await
        {
            Ok(Ok(_)) => Ok(()),
            Ok(Err(e)) | Err(e)
                if matches!(e.code, ErrorCode::Conflict | ErrorCode::Unavailable) =>
            {
                tracing::debug!(error = %e, "route receipt activation deferred");
                Ok(())
            }
            Ok(Err(e)) | Err(e) => Err(e),
        }
    }
}
