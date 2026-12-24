//! First successful ingress load and subsequent committed upstream losses.

use super::{apply::Ctx, db};
use crate::Result;
use crate::types::*;
use rusqlite::{Connection, params};
use std::collections::BTreeSet;

fn ready(c: &Connection, app: &str, pod: &str) -> Result<bool> {
    // '/' to '0' is the exact lexicographic range for this literal app/pod prefix.
    Ok(c.prepare_cached(
        "SELECT EXISTS(SELECT 1 FROM allocation a JOIN machine m ON m.id = a.machine
         WHERE a.instance >= ?1 AND a.instance < ?2 AND a.state = 'active' AND a.status = 'ready'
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

/// The `data` of `route.ready` and, with a `message`, `route.failed`:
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
