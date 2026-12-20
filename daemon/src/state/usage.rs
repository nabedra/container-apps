//! Owner: P10 (usage). `RecordUsage` (upsert `usage_days`, max `seq` per machine in
//! `usage_report`) and `TrimUsage` (retention), change-map 2.7; the reads behind
//! `usage.query`, `usage.costs` and `CronRun.usage`.
//!
//! Rows (plan `cluster/usage.md`): `(day, kind, resource_id, machine_id, labels,
//! machine_labels)` with integer core-ms and MiB-ms. `kind` is `app` (an app's pods and its
//! handler runs), `cron` (cron runs), `volume` (`resource_id` `"<app_id>/<name>"`, the
//! sub-resource id of v2.md §10.1; one charge per slot of a persistent volume, provisioned or
//! local; a shared volume declared without a size is charged the bytes one machine running
//! its app measures at every settle, the last measurement while no pod mounts it) or
//! `machine` (allocatable capacity in the reserved columns). Workers report `app`, `cron` and
//! `machine` rows; apply itself writes `volume` rows and the fill of removed machines.
//! Everything here uses the entry's leader-stamped time only.
//!
//! Reads: a machine row is returned as its idle capacity, capacity minus everything reserved
//! on that machine in the same day under the same machine labels, so the rows of a machine
//! add up to its capacity.

use super::apply::Ctx;
use super::db;
use crate::error::{Error, Result};
use crate::types::*;
use crate::usage::{GroupKey, Grouped, Prices, Quantities, UsageQuery, split_days};
use crate::v2::decimal::{Money, Unit};
use crate::v2::wire::PriceBasis;
use rusqlite::{Connection, OptionalExtension, params};
use serde_json::Value;
use std::collections::{BTreeMap, HashMap};

const MIB: u128 = 1 << 20;
/// Volume states that hold storage (charged while the volume exists).
const UNCHARGED_VOLUME_STATES: &[&str] = &["pending", "creating"];

fn labels_json(l: &Labels) -> Result<String> {
    Ok(serde_json::to_string(l)?)
}

fn labels_of(s: &str) -> Labels {
    serde_json::from_str(s).unwrap_or_default()
}

/// One row to add or merge into `usage_days`.
struct DayRow<'a> {
    day: &'a str,
    kind: &'a str,
    resource_id: &'a str,
    machine_id: &'a str,
    labels: &'a str,
    machine_labels: &'a str,
    q: [u64; 8],
}

/// `max`: worker rows are cumulative (keep the larger value of each column); otherwise the
/// quantities are added (volumes and fills).
fn upsert(ctx: &Ctx<'_>, r: &DayRow<'_>, max: bool) -> Result<()> {
    let cols = [
        "pod_ms",
        "cpu_reserved_core_ms",
        "cpu_used_core_ms",
        "cpu_burst_core_ms",
        "memory_reserved_mib_ms",
        "memory_used_mib_ms",
        "memory_burst_mib_ms",
        "disk_mib_ms",
    ];
    let set: Vec<String> = cols
        .iter()
        .map(|c| {
            if max {
                format!("{c} = MAX({c}, excluded.{c})")
            } else {
                format!("{c} = MIN({c} + excluded.{c}, 9223372036854775807)")
            }
        })
        .collect();
    let sql = format!(
        "INSERT INTO usage_days (day, kind, resource_id, machine_id, labels, machine_labels, {}, updated_at_ms)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14, ?15)
         ON CONFLICT(day, kind, resource_id, machine_id, labels, machine_labels) DO UPDATE SET {},
           updated_at_ms = excluded.updated_at_ms",
        cols.join(", "),
        set.join(", ")
    );
    let q: Vec<i64> = r.q.iter().map(|v| db::i(*v)).collect();
    ctx.c.prepare_cached(&sql)?.execute(params![
        r.day,
        r.kind,
        r.resource_id,
        r.machine_id,
        r.labels,
        r.machine_labels,
        q[0],
        q[1],
        q[2],
        q[3],
        q[4],
        q[5],
        q[6],
        q[7],
        ctx.at
    ])?;
    Ok(())
}

fn row_q(r: &UsageRow) -> [u64; 8] {
    [
        r.pod_ms,
        r.cpu_reserved_core_ms,
        r.cpu_used_core_ms,
        r.cpu_burst_core_ms,
        r.memory_reserved_mib_ms,
        r.memory_used_mib_ms,
        r.memory_burst_mib_ms,
        r.disk_mib_ms,
    ]
}

/// Reserved quantities of `ms` milliseconds of one meter (`machine`: capacity, no pod time).
fn reserved_q(kind: &str, cpu_milli: u64, memory_bytes: u64, ms: u64) -> [u64; 8] {
    let cap = |v: u128| u64::try_from(v).unwrap_or(u64::MAX);
    let pod_ms = if kind == "machine" { 0 } else { ms };
    [
        pod_ms,
        cap(u128::from(cpu_milli) * u128::from(ms) / 1000),
        0,
        0,
        cap(u128::from(memory_bytes) * u128::from(ms) / MIB),
        0,
        0,
        0,
    ]
}

// ───────────────────────────── RecordUsage ─────────────────────────────

/// `RecordUsage`: the reports, then the volumes, then the fill of removed machines.
pub(crate) fn record(ctx: &Ctx<'_>, reports: &[UsageReport]) -> Response {
    for r in reports {
        record_one(ctx, r)?;
    }
    meter_volumes(ctx, None)?;
    fill_removed(ctx)?;
    Ok(Outcome::Done)
}

/// Charges volume `name` of `app` up to this entry at the size it has now: called by apply
/// just before the volume's size changes or the volume is removed, so the old size is charged
/// up to the change and the new one from it (plan `cluster/usage.md`, Disk).
pub(crate) fn settle_volume(ctx: &Ctx<'_>, app: &str, name: &str) -> Result<()> {
    meter_volumes(ctx, Some((app, name)))
}

/// A volume is created by this entry: the commit that binds a slot of a local volume to its
/// machine, or the commit of the handler's answer to `volume.create`. It is charged from here
/// (plan `cluster/usage.md`, Disk: "charged while the volume exists"), not from the next
/// metering pass. Nothing held storage under this id before, so a start left by an earlier
/// volume of the same id is replaced.
pub(crate) fn volume_created(ctx: &Ctx<'_>, volume_id: &str) -> Result<()> {
    ctx.c.execute(
        "INSERT INTO usage_volume (volume_id, at) VALUES (?1, ?2)
         ON CONFLICT(volume_id) DO UPDATE SET at = excluded.at",
        params![volume_id, ctx.at],
    )?;
    Ok(())
}

/// [`volume_created`] for the slot of local volume `name` of `app` that `instance` binds.
pub(crate) fn slot_volume_created(
    ctx: &Ctx<'_>,
    instance: &InstanceId,
    app: &str,
    name: &str,
) -> Result<()> {
    let id = slot_volume_id(ctx.c, &instance.to_string(), instance.ordinal, app, name)?;
    volume_created(ctx, &id)
}

/// The id a slot of a local volume is metered under: its physical disk (`local_disk`), or
/// the stable id of the slot when it has none.
fn slot_volume_id(
    c: &Connection,
    instance: &str,
    ordinal: u32,
    app: &str,
    name: &str,
) -> Result<String> {
    Ok(c.query_row(
        "SELECT volume_id FROM local_disk WHERE instance=?1 AND app=?2 AND name=?3",
        params![instance, app, name],
        |r| r.get(0),
    )
    .optional()?
    .unwrap_or_else(|| super::volumes_v2::local_volume_id(app, name, Some(ordinal))))
}

fn committed_seq(c: &Connection, machine: &str) -> Result<Option<i64>> {
    Ok(c.query_row(
        "SELECT seq FROM usage_report WHERE machine = ?1",
        [machine],
        |r| r.get(0),
    )
    .optional()?)
}

fn record_one(ctx: &Ctx<'_>, r: &UsageReport) -> Result<()> {
    let machine = r.machine.to_string();
    if committed_seq(ctx.c, &machine)?.is_some_and(|s| s >= db::i(r.seq)) {
        return Ok(());
    }
    // FT-307: an allocation released without the machine confirming it ends its reserved
    // time at the committed stop. A report that has not reconciled its meter to that stop
    // (taken before the stop committed, or counting time after it) is not recorded; the
    // machine reconciles and reports again (`usage::UsageStop`).
    if !crate::usage::stops_reconciled(r, &stops(ctx.c, r.machine)?) {
        return Ok(());
    }
    for m in r
        .meters
        .iter()
        .filter(|m| m.kind == USAGE_VOLUME_MEASUREMENT)
    {
        record_volume_bytes(ctx, r.machine, m)?;
    }
    for row in &r.rows {
        if !matches!(row.kind.as_str(), "app" | "cron" | "machine")
            || crate::usage::parse_day(&row.day).is_none()
        {
            continue;
        }
        upsert(
            ctx,
            &DayRow {
                day: &row.day,
                kind: &row.kind,
                resource_id: &row.resource_id,
                machine_id: &machine,
                labels: &labels_json(&row.labels)?,
                machine_labels: &labels_json(&row.machine_labels)?,
                q: row_q(row),
            },
            true,
        )?;
    }
    // The report lists every meter the machine still has open: it replaces the stored set
    // (a release time apply recorded is kept; the stops were reconciled above, so their rows
    // go with the closed meters). A meter reported closed while its allocation is still held
    // is kept as closed until the release: the machine's count of it is final, so a later
    // release without the machine's confirmation is no stop to charge up to ([`stop_mark`]).
    let released: HashMap<String, i64> = {
        let mut st = ctx.c.prepare_cached(
            "SELECT id, released_ms FROM usage_meter WHERE machine = ?1 AND released_ms IS NOT NULL
               AND stop_ms IS NULL AND closed = 0",
        )?;
        let rows = st.query_map([&machine], |row| Ok((row.get(0)?, row.get(1)?)))?;
        rows.collect::<rusqlite::Result<_>>()?
    };
    ctx.c.execute(
        "DELETE FROM usage_meter WHERE machine = ?1 AND closed = 0",
        [&machine],
    )?;
    // A closed meter whose allocation went by a path without the release hook is done too.
    let closed: Vec<String> = {
        let mut st = ctx
            .c
            .prepare_cached("SELECT id FROM usage_meter WHERE machine = ?1 AND closed = 1")?;
        let rows = st.query_map([&machine], |row| row.get(0))?;
        rows.collect::<rusqlite::Result<_>>()?
    };
    for id in closed {
        if !allocation_held(ctx.c, &machine, &id)? {
            ctx.c.execute(
                "DELETE FROM usage_meter WHERE machine = ?1 AND id = ?2",
                params![machine, id],
            )?;
        }
    }
    for m in r
        .meters
        .iter()
        .filter(|m| m.kind != USAGE_VOLUME_MEASUREMENT)
    {
        let closed_held = m.closed && m.stop.is_none() && allocation_held(ctx.c, &machine, &m.id)?;
        if !m.closed || closed_held {
            ctx.c.prepare_cached(
                "INSERT OR REPLACE INTO usage_meter (machine, id, kind, resource_id, labels, machine_labels,
                   cpu_milli, memory_bytes, run, settled_ms, released_ms, closed)
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12)",
            )?
            .execute(params![
                machine,
                m.id,
                m.kind,
                m.resource_id,
                labels_json(&m.labels)?,
                labels_json(&m.machine_labels)?,
                db::i(m.cpu_milli),
                db::i(m.memory_bytes),
                m.run,
                m.settled_ms,
                if m.closed {
                    None
                } else {
                    released.get(&m.id)
                },
                m.closed
            ])?;
        }
        if let Some(run) = &m.run {
            ctx.c.prepare_cached(
                "INSERT INTO usage_run (run, machine, meter, cron, totals, closed, updated_at_ms)
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7)
                 ON CONFLICT(run, machine, meter) DO UPDATE SET totals = excluded.totals,
                   closed = excluded.closed, updated_at_ms = excluded.updated_at_ms",
            )?
            .execute(params![
                run,
                machine,
                m.id,
                m.resource_id,
                serde_json::to_string(&m.totals)?,
                m.closed,
                ctx.at
            ])?;
        }
    }
    ctx.c.execute(
        "INSERT INTO usage_report (machine, seq) VALUES (?1, ?2)
         ON CONFLICT(machine) DO UPDATE SET seq = excluded.seq",
        params![machine, db::i(r.seq)],
    )?;
    Ok(())
}

/// A machine's measurement of a shared volume declared without a size (plan
/// `cluster/usage.md`, Disk: "measured bytes if no size is set"). Taken only from a machine
/// that runs a pod of the volume's app. The volume is first charged its previous size up to
/// this entry, then the measured bytes from here on; the bytes are stored once per volume, so
/// a volume mounted on several machines is counted once (the newest measurement holds).
fn record_volume_bytes(ctx: &Ctx<'_>, machine: MachineId, m: &UsageMeter) -> Result<()> {
    let Some(bytes) = m.measured_bytes else {
        return Ok(());
    };
    let Some((app, name)) = super::volumes_v2::measurable_by(ctx.c, &m.resource_id, machine)?
    else {
        return Ok(());
    };
    meter_volumes(ctx, Some((&app, &name)))?;
    ctx.c.execute(
        "INSERT INTO usage_volume_bytes (volume_id, bytes, measured_ms, machine)
         VALUES (?1, ?2, ?3, ?4)
         ON CONFLICT(volume_id) DO UPDATE SET bytes = excluded.bytes,
           measured_ms = excluded.measured_ms, machine = excluded.machine",
        params![
            m.resource_id,
            db::i(bytes),
            m.settled_ms,
            machine.to_string()
        ],
    )?;
    Ok(())
}

/// Apply's hook when an allocation row goes (`alloc::delete_released`): the end of its
/// reserved time if its machine never reports again. Released while its machine is committed
/// unreachable (the machine did not confirm the stop), the release is a committed stop the
/// machine must reconcile its meter to ([`stop_mark`]).
pub(crate) fn allocation_released(ctx: &Ctx<'_>, a: &AllocationRecord) -> Result<()> {
    let unreachable = db::get_machine(ctx.c, a.machine)?.is_some_and(|m| !m.reachable);
    if unreachable {
        return stop_mark(ctx, a);
    }
    let (machine, id) = (
        a.machine.to_string(),
        usage_meter_id(&a.instance, a.generation, a.allocated_at),
    );
    // A meter the machine already reported closed is done with its allocation.
    ctx.c
        .prepare_cached("DELETE FROM usage_meter WHERE machine = ?1 AND id = ?2 AND closed = 1")?
        .execute(params![machine, id])?;
    ctx.c.prepare_cached(
        "UPDATE usage_meter SET released_ms = ?3 WHERE machine = ?1 AND id = ?2 AND released_ms IS NULL",
    )?
    .execute(params![machine, id, ctx.at])?;
    Ok(())
}

/// Whether the allocation a meter of `machine` is named after ([`usage_meter_id`]) is still
/// held.
fn allocation_held(c: &Connection, machine: &str, meter: &str) -> Result<bool> {
    let mut parts = meter.rsplitn(3, '@');
    let (Some(allocated_at), Some(generation), Some(instance)) =
        (parts.next(), parts.next(), parts.next())
    else {
        return Ok(false);
    };
    let (Ok(allocated_at), Ok(generation)) =
        (allocated_at.parse::<i64>(), generation.parse::<i64>())
    else {
        return Ok(false);
    };
    Ok(c.prepare_cached(
        "SELECT EXISTS (SELECT 1 FROM allocation WHERE machine = ?1 AND instance = ?2
           AND generation = ?3 AND allocated_at = ?4)",
    )?
    .query_row(params![machine, instance, generation, allocated_at], |r| {
        r.get(0)
    })?)
}

/// A meter row for allocation `a` that its machine never reported: it starts at the
/// placement (leader time, `pod_detail.created_at`) with the attribution in force now, and
/// ends at `released_ms` (and, with `stop`, at a committed stop the machine reconciles to).
fn insert_unreported(ctx: &Ctx<'_>, a: &AllocationRecord, stop: bool) -> Result<()> {
    let placed = super::rollout::detail_at(ctx.c, &a.instance, a.generation, a.allocated_at)?
        .map_or(ctx.at, |d| d.created_at)
        .min(ctx.at);
    let attributed = attribution(ctx.c, &[(a.instance.clone(), a.generation, a.allocated_at)])?;
    let entry = attributed.get(a.instance.to_string());
    let kind = entry
        .and_then(|e| e.get("kind"))
        .and_then(Value::as_str)
        .unwrap_or("app");
    let resource = entry
        .and_then(|e| e.get("resource_id"))
        .and_then(Value::as_str)
        .unwrap_or(a.instance.app.as_str());
    let labels: Labels = entry
        .and_then(|e| e.get("labels"))
        .and_then(|l| serde_json::from_value(l.clone()).ok())
        .unwrap_or_default();
    let machine_labels = db::get_machine(ctx.c, a.machine)?
        .map(|m| m.info.labels)
        .unwrap_or_default();
    ctx.c.execute(
        "INSERT OR REPLACE INTO usage_meter (machine, id, kind, resource_id, labels, machine_labels,
           cpu_milli, memory_bytes, run, settled_ms, released_ms, stop_ms, closed)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, NULL, ?9, ?10, ?11, 0)",
        params![
            a.machine.to_string(),
            usage_meter_id(&a.instance, a.generation, a.allocated_at),
            kind,
            resource,
            labels_json(&labels)?,
            labels_json(&machine_labels)?,
            db::i(a.cpu_milli),
            db::i(a.memory_bytes),
            placed,
            ctx.at,
            stop.then_some(ctx.at)
        ],
    )?;
    Ok(())
}

/// The allocation `a` was released at this entry without its machine confirming the stop
/// (FT-307): its reserved time ends here, whatever the machine reports later. The meter row
/// keeps the stop until the machine reports the meter closed at it (`usage::UsageStop`). A
/// meter the machine never reported (it died before it saw or reported the placement) gets a
/// row from the placement: the machine charges from where its own meter stood or, if it has
/// none, from the placement, up to the stop; if it never comes back, the fill of the removed
/// machine does. A meter the machine reported closed while the allocation was held is final:
/// no stop.
pub(crate) fn stop_mark(ctx: &Ctx<'_>, a: &AllocationRecord) -> Result<()> {
    let machine = a.machine.to_string();
    let id = usage_meter_id(&a.instance, a.generation, a.allocated_at);
    let row: Option<(Option<i64>, bool)> = ctx
        .c
        .query_row(
            "SELECT released_ms, closed FROM usage_meter WHERE machine = ?1 AND id = ?2",
            params![machine, id],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .optional()?;
    match row {
        Some((_, true)) => {
            ctx.c.execute(
                "DELETE FROM usage_meter WHERE machine = ?1 AND id = ?2",
                params![machine, id],
            )?;
        }
        Some((Some(_), false)) => {}
        Some((None, false)) => {
            ctx.c.execute(
                "UPDATE usage_meter SET released_ms = ?3, stop_ms = ?3 WHERE machine = ?1 AND id = ?2",
                params![machine, id, ctx.at],
            )?;
        }
        None => insert_unreported(ctx, a, true)?,
    }
    Ok(())
}

/// The committed stops `machine` has not reconciled yet, each with where the cluster's
/// charge of its meter stands (`usage::UsageStop`).
pub(crate) fn stops(c: &Connection, machine: MachineId) -> Result<Vec<crate::usage::UsageStop>> {
    let mut st = c.prepare_cached(
        "SELECT id, stop_ms, settled_ms, kind, resource_id, labels, machine_labels, cpu_milli,
                memory_bytes, run
         FROM usage_meter WHERE machine = ?1 AND stop_ms IS NOT NULL ORDER BY id",
    )?;
    let rows = st.query_map([machine.to_string()], |r| {
        Ok(crate::usage::UsageStop {
            id: r.get(0)?,
            stop_ms: r.get(1)?,
            from_ms: Some(r.get(2)?),
            kind: r.get(3)?,
            resource_id: r.get(4)?,
            labels: labels_of(&r.get::<_, String>(5)?),
            machine_labels: labels_of(&r.get::<_, String>(6)?),
            cpu_milli: db::u(r.get(7)?),
            memory_bytes: db::u(r.get(8)?),
            run: r.get(9)?,
        })
    })?;
    Ok(rows.collect::<rusqlite::Result<_>>()?)
}

/// Apply's hook when a machine is removed (`machines::remove`, `allocs` the allocations it
/// still held): every meter of it ends now unless its allocation was released earlier; an
/// allocation it never reported is charged from its placement.
pub(crate) fn machine_removed(
    ctx: &Ctx<'_>,
    machine: MachineId,
    allocs: &[AllocationRecord],
) -> Result<()> {
    for a in allocs {
        let known: bool = ctx.c.query_row(
            "SELECT EXISTS (SELECT 1 FROM usage_meter WHERE machine = ?1 AND id = ?2)",
            params![
                machine.to_string(),
                usage_meter_id(&a.instance, a.generation, a.allocated_at)
            ],
            |r| r.get(0),
        )?;
        if !known {
            insert_unreported(ctx, a, false)?;
        }
    }
    ctx.c.execute(
        "UPDATE usage_meter SET released_ms = ?2 WHERE machine = ?1 AND released_ms IS NULL",
        params![machine.to_string(), ctx.at],
    )?;
    Ok(())
}

/// One volume (one slot of a persistent volume, or a shared volume) that holds storage.
struct HeldVolume {
    /// `volume_v2.volume_id`, or the stable id of a local slot (`local_volume_id`).
    id: String,
    app: String,
    name: String,
    /// The size to charge when the declaration names none (measured or provisioned).
    fallback_size: Option<u64>,
    /// Local slots: the size declared on the stored volume row (also while retained).
    local_size: Option<u64>,
    machine: Option<String>,
}

/// Every volume that holds storage now, or only those of `only` = (app, name): the
/// provisioned rows (`volume_v2`) not waiting for or failing their disk, and every slot of a
/// local persistent volume whose data is on a machine of the cluster (`volume_home`: from its
/// first placement until the volume is deleted, while the app is stopped or scaled down and
/// while it is retained; the data of a slot whose machine was removed is gone and costs
/// nothing).
fn held_volumes(c: &Connection, only: Option<(&str, &str)>) -> Result<Vec<HeldVolume>> {
    let (app_filter, name_filter) = only.unwrap_or(("", ""));
    let all = only.is_none();
    let mut out = Vec::new();
    {
        // A shared volume declared without a size: its last measured bytes.
        let mut st = c.prepare_cached(
            "SELECT v.volume_id, v.app, v.name,
                    COALESCE(v.size_bytes, CASE WHEN v.slot IS NULL THEN b.bytes END),
                    v.machine, v.state
             FROM volume_v2 v LEFT JOIN usage_volume_bytes b ON b.volume_id = v.volume_id
             WHERE (?1 OR (v.app = ?2 AND v.name = ?3)) AND v.external_id IS NOT NULL ORDER BY v.volume_id",
        )?;
        let rows = st.query_map(params![all, app_filter, name_filter], |r| {
            Ok((
                r.get::<_, String>(0)?,
                r.get::<_, String>(1)?,
                r.get::<_, String>(2)?,
                r.get::<_, Option<i64>>(3)?,
                r.get::<_, Option<String>>(4)?,
                r.get::<_, String>(5)?,
            ))
        })?;
        for row in rows {
            let (id, app, name, size_bytes, machine, state) = row?;
            if UNCHARGED_VOLUME_STATES.contains(&state.as_str()) {
                continue;
            }
            out.push(HeldVolume {
                id,
                app,
                name,
                fallback_size: size_bytes.map(db::u),
                local_size: None,
                machine,
            });
        }
    }
    let homes: Vec<(String, String, String, String)> = {
        let mut st = c.prepare_cached(
            "SELECT instance, scope, volume, machine FROM volume_home
             WHERE scope != '' AND (machine IN (SELECT id FROM machine)
                 OR EXISTS(SELECT 1 FROM local_disk d WHERE d.instance=volume_home.instance
                    AND d.name=volume_home.volume AND d.app=volume_home.scope))
               AND (?1 OR (scope = ?2 AND volume = ?3))
             ORDER BY scope, volume, instance",
        )?;
        let rows = st.query_map(params![all, app_filter, name_filter], |r| {
            Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?))
        })?;
        rows.collect::<rusqlite::Result<_>>()?
    };
    let mut sizes: HashMap<(String, String), Option<u64>> = HashMap::new();
    for (instance, app, name, machine) in homes {
        let Ok(i) = instance.parse::<InstanceId>() else {
            continue;
        };
        let key = (app.clone(), name.clone());
        if !sizes.contains_key(&key) {
            let size = db::get_typed::<Volume>(c, Kind::Volume, &app, &name)?
                .map(|(v, _)| super::machines::local_volume_size(&v))
                .filter(|(_, persistent)| *persistent)
                .map(|(size, _)| size);
            sizes.insert(key.clone(), size);
        }
        let Some(size) = sizes[&key] else {
            continue;
        };
        out.push(HeldVolume {
            id: slot_volume_id(c, &instance, i.ordinal, &app, &name)?,
            app,
            name,
            fallback_size: None,
            local_size: Some(size),
            machine: Some(machine),
        });
    }
    Ok(out)
}

/// Disk usage of every volume that holds storage ([`held_volumes`]; of `only` alone when
/// given), from the last entry to this one: declared size, or the measured size when none is
/// declared. Charged to the app that mounts it, with its labels; a volume of a removed app
/// keeps being charged (unlabeled) while it is retained.
fn meter_volumes(ctx: &Ctx<'_>, only: Option<(&str, &str)>) -> Result<()> {
    let held = held_volumes(ctx.c, only)?;
    let mut apps: HashMap<String, Option<Value>> = HashMap::new();
    let mut machines: HashMap<String, String> = HashMap::new();
    let mut metered: std::collections::HashSet<String> = std::collections::HashSet::new();
    for v in held {
        let HeldVolume {
            id: volume_id,
            app,
            name,
            fallback_size,
            local_size,
            machine,
        } = v;
        metered.insert(volume_id.clone());
        let prev: Option<i64> = ctx
            .c
            .query_row(
                "SELECT at FROM usage_volume WHERE volume_id = ?1",
                [&volume_id],
                |r| r.get(0),
            )
            .optional()?;
        ctx.c.execute(
            "INSERT INTO usage_volume (volume_id, at) VALUES (?1, ?2)
             ON CONFLICT(volume_id) DO UPDATE SET at = MAX(at, excluded.at)",
            params![volume_id, ctx.at],
        )?;
        let Some(prev) = prev.filter(|p| *p < ctx.at) else {
            continue;
        };
        if !apps.contains_key(&app) {
            let decl = super::deploy::load_decl(ctx.c, &app)?.map(|d| d.declared);
            apps.insert(app.clone(), decl);
        }
        let decl = apps.get(&app).cloned().flatten();
        let declared_size = decl.as_ref().and_then(|d| {
            d.get("volumes")?
                .as_object()?
                .values()
                .find(|v| v.get("name").and_then(Value::as_str) == Some(name.as_str()))?
                .get("size")?
                .as_u64()
        });
        let size = match local_size {
            Some(s) => Some(s),
            None => declared_size.or(fallback_size),
        };
        let Some(size) = size.filter(|s| *s > 0) else {
            continue;
        };
        let labels: Labels = decl
            .as_ref()
            .and_then(|d| d.get("labels"))
            .and_then(|l| serde_json::from_value(l.clone()).ok())
            .unwrap_or_default();
        let machine_id = machine.unwrap_or_default();
        let machine_labels = if machine_id.is_empty() {
            "{}".to_string()
        } else if let Some(l) = machines.get(&machine_id) {
            l.clone()
        } else {
            let l = machine_id
                .parse::<MachineId>()
                .ok()
                .map(|m| db::get_machine(ctx.c, m))
                .transpose()?
                .flatten()
                .map(|m| labels_json(&m.info.labels))
                .transpose()?
                .unwrap_or_else(|| "{}".into());
            machines.insert(machine_id.clone(), l.clone());
            l
        };
        let resource = format!("{app}/{name}");
        let labels = labels_json(&labels)?;
        for (day, ms) in split_days(prev, ctx.at) {
            let disk = u128::from(size) * u128::from(ms) / MIB;
            upsert(
                ctx,
                &DayRow {
                    day: &day,
                    kind: "volume",
                    resource_id: &resource,
                    machine_id: &machine_id,
                    labels: &labels,
                    machine_labels: &machine_labels,
                    q: [0, 0, 0, 0, 0, 0, 0, u64::try_from(disk).unwrap_or(u64::MAX)],
                },
                false,
            )?;
        }
    }
    if only.is_none() {
        // A volume that holds nothing now (deleted, its machine removed, or a provisioned
        // row waiting for or failing its disk) is charged again only from when it holds
        // storage again.
        let ids: Vec<String> = {
            let mut st = ctx.c.prepare_cached("SELECT volume_id FROM usage_volume")?;
            let it = st.query_map([], |r| r.get(0))?;
            it.collect::<rusqlite::Result<_>>()?
        };
        for id in ids.iter().filter(|id| !metered.contains(*id)) {
            ctx.c
                .execute("DELETE FROM usage_volume WHERE volume_id = ?1", [id])?;
        }
        // The measurement of a volume that is gone goes with it.
        ctx.c.execute(
            "DELETE FROM usage_volume_bytes WHERE volume_id NOT IN (SELECT volume_id FROM volume_v2)",
            [],
        )?;
    }
    Ok(())
}

/// A machine removed for good reports nothing more: its reserved usage after its last
/// committed report is filled in from its meters up to each allocation's release (or now),
/// and later reports of it are refused. A meter it reported closed is already complete; one
/// it never reported starts at its placement ([`insert_unreported`]).
fn fill_removed(ctx: &Ctx<'_>) -> Result<()> {
    let gone: Vec<String> = {
        let mut st = ctx.c.prepare_cached(
            "SELECT DISTINCT machine FROM usage_meter WHERE machine NOT IN (SELECT id FROM machine)
             ORDER BY machine",
        )?;
        let it = st.query_map([], |r| r.get(0))?;
        it.collect::<rusqlite::Result<_>>()?
    };
    for machine in gone {
        type Meter = (
            String,
            String,
            String,
            String,
            String,
            i64,
            i64,
            Option<String>,
            i64,
            Option<i64>,
        );
        let meters: Vec<Meter> = {
            let mut st = ctx.c.prepare_cached(
                "SELECT id, kind, resource_id, labels, machine_labels, cpu_milli, memory_bytes, run,
                        settled_ms, released_ms
                 FROM usage_meter WHERE machine = ?1 AND closed = 0 ORDER BY id",
            )?;
            let it = st.query_map([&machine], |r| {
                Ok((
                    r.get(0)?,
                    r.get(1)?,
                    r.get(2)?,
                    r.get(3)?,
                    r.get(4)?,
                    r.get(5)?,
                    r.get(6)?,
                    r.get(7)?,
                    r.get(8)?,
                    r.get(9)?,
                ))
            })?;
            it.collect::<rusqlite::Result<_>>()?
        };
        for (id, kind, resource, labels, machine_labels, cpu, mem, run, settled, released) in meters
        {
            let end = released.unwrap_or(ctx.at).min(ctx.at);
            let mut total = UsageRow::default();
            for (day, ms) in split_days(settled, end) {
                let q = reserved_q(&kind, db::u(cpu), db::u(mem), ms);
                total.pod_ms += q[0];
                total.cpu_reserved_core_ms += q[1];
                total.memory_reserved_mib_ms += q[4];
                upsert(
                    ctx,
                    &DayRow {
                        day: &day,
                        kind: &kind,
                        resource_id: &resource,
                        machine_id: &machine,
                        labels: &labels,
                        machine_labels: &machine_labels,
                        q,
                    },
                    false,
                )?;
            }
            if let Some(run) = run {
                let prior: Option<String> = ctx
                    .c
                    .query_row(
                        "SELECT totals FROM usage_run WHERE run = ?1 AND machine = ?2 AND meter = ?3",
                        params![run, machine, id],
                        |r| r.get(0),
                    )
                    .optional()?;
                let mut t: UsageRow = prior
                    .and_then(|p| serde_json::from_str(&p).ok())
                    .unwrap_or_default();
                t.pod_ms += total.pod_ms;
                t.cpu_reserved_core_ms += total.cpu_reserved_core_ms;
                t.memory_reserved_mib_ms += total.memory_reserved_mib_ms;
                ctx.c.execute(
                    "INSERT INTO usage_run (run, machine, meter, cron, totals, closed, updated_at_ms)
                     VALUES (?1, ?2, ?3, ?4, ?5, 1, ?6)
                     ON CONFLICT(run, machine, meter) DO UPDATE SET totals = excluded.totals,
                       closed = 1, updated_at_ms = excluded.updated_at_ms",
                    params![run, machine, id, resource, serde_json::to_string(&t)?, ctx.at],
                )?;
            }
        }
        ctx.c
            .execute("DELETE FROM usage_meter WHERE machine = ?1", [&machine])?;
        ctx.c.execute(
            "INSERT INTO usage_report (machine, seq) VALUES (?1, ?2)
             ON CONFLICT(machine) DO UPDATE SET seq = excluded.seq",
            params![machine, i64::MAX],
        )?;
    }
    Ok(())
}

// ───────────────────────────── TrimUsage ─────────────────────────────

/// `TrimUsage`: drops the rows of days before `before_day`, the run totals last updated
/// before it, and the report sequence of machines that are gone with nothing left to fill.
pub(crate) fn trim(ctx: &Ctx<'_>, before_day: &str) -> Response {
    let Some(start) = crate::usage::day_start(before_day) else {
        return Err(Error::invalid(format!(
            "{before_day:?} is not a YYYY-MM-DD day"
        )));
    };
    ctx.c
        .execute("DELETE FROM usage_days WHERE day < ?1", [before_day])?;
    ctx.c
        .execute("DELETE FROM usage_run WHERE updated_at_ms < ?1", [start])?;
    ctx.c.execute(
        "DELETE FROM usage_report WHERE machine NOT IN (SELECT id FROM machine)
           AND machine NOT IN (SELECT machine FROM usage_meter)",
        [],
    )?;
    Ok(Outcome::Done)
}

// ───────────────────────────── reads ─────────────────────────────

/// The sequence committed for `machine` (0 before its first report).
pub(crate) fn report_seq(c: &Connection, machine: MachineId) -> Result<u64> {
    Ok(committed_seq(c, &machine.to_string())?.map_or(0, db::u))
}

/// Every machine's committed sequence.
pub(crate) fn report_seqs(c: &Connection) -> Result<Vec<(MachineId, u64)>> {
    let mut st = c.prepare_cached("SELECT machine, seq FROM usage_report")?;
    let rows = st.query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?)))?;
    let mut out = Vec::new();
    for row in rows {
        let (m, s) = row?;
        if let Ok(m) = m.parse() {
            out.push((m, db::u(s)));
        }
    }
    Ok(out)
}

/// Whether a `RecordUsage` without reports still has work: a volume to meter or a removed
/// machine to fill.
pub(crate) fn leader_work(c: &Connection) -> Result<bool> {
    let volumes: bool = c.query_row(
        "SELECT EXISTS (SELECT 1 FROM volume_v2) OR EXISTS (SELECT 1 FROM volume_home)",
        [],
        |r| r.get(0),
    )?;
    let gone: bool = c.query_row(
        "SELECT EXISTS (SELECT 1 FROM usage_meter WHERE machine NOT IN (SELECT id FROM machine))",
        [],
        |r| r.get(0),
    )?;
    Ok(volumes || gone)
}

pub(crate) fn oldest_day(c: &Connection) -> Result<Option<String>> {
    Ok(c.query_row("SELECT MIN(day) FROM usage_days", [], |r| r.get(0))?)
}

/// How usage of each listed pod is attributed (the view's usage section): `kind`,
/// `resource_id` and the workload labels in force now. A cron run is attributed to its cron;
/// every other pod (app pods and handler runs) to its app. `placed` holds, per listed
/// generation, when its current allocation was placed (leader time): the meter starts there.
/// `pods` are one machine's allocations (instance, generation, allocated_at): a machine holds
/// one copy of a slot and generation, so `placed` is that copy's (decision 24).
pub(crate) fn attribution(c: &Connection, pods: &[(InstanceId, u64, LogIndex)]) -> Result<Value> {
    let mut apps: HashMap<String, Option<Labels>> = HashMap::new();
    let mut out = serde_json::Map::new();
    let mut placed: HashMap<String, serde_json::Map<String, Value>> = HashMap::new();
    for (i, generation, allocated_at) in pods {
        if let Some(d) = super::rollout::detail_at(c, i, *generation, *allocated_at)? {
            placed
                .entry(i.to_string())
                .or_default()
                .insert(generation.to_string(), Value::from(d.created_at));
        }
    }
    for (i, _, _) in pods {
        if out.contains_key(&i.to_string()) {
            continue;
        }
        let mut entry = None;
        if let Some((job, _)) = i.pod.split_once('.') {
            if let Some(cron) = super::decl_cron::by_key(c, &format!("{}/{job}", i.app))? {
                let labels: Labels = cron
                    .declared
                    .get("labels")
                    .and_then(|l| serde_json::from_value(l.clone()).ok())
                    .unwrap_or_default();
                entry = Some(("cron", cron.id.clone(), labels));
            }
        }
        let (kind, resource, labels) = match entry {
            Some(e) => e,
            None => {
                if !apps.contains_key(&i.app) {
                    let labels = super::deploy::load_decl(c, &i.app)?.map(|d| {
                        d.declared
                            .get("labels")
                            .cloned()
                            .and_then(|l| serde_json::from_value(l).ok())
                            .unwrap_or_default()
                    });
                    apps.insert(i.app.clone(), labels);
                }
                // The app was removed while its pod stops: the meter keeps the labels it has.
                let Some(labels) = apps[&i.app].clone() else {
                    continue;
                };
                ("app", i.app.clone(), labels)
            }
        };
        out.insert(
            i.to_string(),
            serde_json::json!({
                "kind": kind,
                "resource_id": resource,
                "labels": labels,
                "placed": placed.remove(&i.to_string()).unwrap_or_default(),
            }),
        );
    }
    Ok(Value::Object(out))
}

/// The totals of a cron run (every attempt) and whether every attempt's meter is closed.
pub(crate) fn run_totals(c: &Connection, run: &str) -> Result<Option<(UsageRow, bool)>> {
    let mut st = c.prepare_cached("SELECT totals, closed FROM usage_run WHERE run = ?1")?;
    let rows = st.query_map([run], |r| {
        Ok((r.get::<_, String>(0)?, r.get::<_, bool>(1)?))
    })?;
    let mut sum = UsageRow::default();
    let mut all_closed = true;
    let mut any = false;
    for row in rows {
        let (totals, closed) = row?;
        let t: UsageRow = serde_json::from_str(&totals).unwrap_or_default();
        any = true;
        all_closed &= closed;
        sum.pod_ms += t.pod_ms;
        sum.cpu_reserved_core_ms += t.cpu_reserved_core_ms;
        sum.cpu_used_core_ms += t.cpu_used_core_ms;
        sum.cpu_burst_core_ms += t.cpu_burst_core_ms;
        sum.memory_reserved_mib_ms += t.memory_reserved_mib_ms;
        sum.memory_used_mib_ms += t.memory_used_mib_ms;
        sum.memory_burst_mib_ms += t.memory_burst_mib_ms;
        sum.disk_mib_ms += t.disk_mib_ms;
    }
    Ok(any.then_some((sum, all_closed)))
}

/// The stored price sheet's normalized declaration.
pub(crate) fn price_sheet(c: &Connection) -> Result<Option<Value>> {
    let raw: Option<String> = c
        .query_row("SELECT spec FROM price_sheet WHERE id = 1", [], |r| {
            r.get(0)
        })
        .optional()?;
    raw.map(|s| serde_json::from_str(&s).map_err(Error::internal))
        .transpose()
}

/// One stored row as read for a query.
struct Raw {
    day: String,
    kind: String,
    resource_id: String,
    machine_id: String,
    labels: Labels,
    machine_labels_text: String,
    machine_labels: Labels,
    q: Quantities,
}

/// `usage.query` (`prices: None`) and `usage.costs`: the rows of the range, machine rows
/// turned into idle capacity, filtered by workload labels, priced row by row with the first
/// matching rule, then summed per group (and day).
pub(crate) fn query(
    c: &Connection,
    q: &UsageQuery,
    prices: Option<&Prices>,
) -> Result<Vec<Grouped>> {
    let mut raws: Vec<Raw> = Vec::new();
    {
        let mut st = c.prepare_cached(
            "SELECT day, kind, resource_id, machine_id, labels, machine_labels, pod_ms,
                    cpu_reserved_core_ms, cpu_used_core_ms, cpu_burst_core_ms, memory_reserved_mib_ms,
                    memory_used_mib_ms, memory_burst_mib_ms, disk_mib_ms
             FROM usage_days WHERE day >= ?1 AND day <= ?2",
        )?;
        let rows = st.query_map(params![q.start, q.end], |r| {
            let n =
                |i: usize| -> rusqlite::Result<u128> { Ok(u128::from(db::u(r.get::<_, i64>(i)?))) };
            Ok((
                r.get::<_, String>(0)?,
                r.get::<_, String>(1)?,
                r.get::<_, String>(2)?,
                r.get::<_, String>(3)?,
                r.get::<_, String>(4)?,
                r.get::<_, String>(5)?,
                Quantities {
                    pod_ms: n(6)?,
                    cpu_reserved_core_ms: n(7)?,
                    cpu_used_core_ms: n(8)?,
                    cpu_burst_core_ms: n(9)?,
                    memory_reserved_mib_ms: n(10)?,
                    memory_used_mib_ms: n(11)?,
                    memory_burst_mib_ms: n(12)?,
                    disk_mib_ms: n(13)?,
                },
            ))
        })?;
        for row in rows {
            let (day, kind, resource_id, machine_id, labels, machine_labels_text, q) = row?;
            raws.push(Raw {
                day,
                kind,
                resource_id,
                machine_id,
                labels: labels_of(&labels),
                machine_labels: labels_of(&machine_labels_text),
                machine_labels_text,
                q,
            });
        }
    }
    // Idle capacity: capacity minus what pods reserved on the machine that day.
    let mut reserved: HashMap<(String, String, String), (u128, u128)> = HashMap::new();
    for r in raws.iter().filter(|r| r.kind == "app" || r.kind == "cron") {
        let e = reserved
            .entry((
                r.day.clone(),
                r.machine_id.clone(),
                r.machine_labels_text.clone(),
            ))
            .or_default();
        e.0 += r.q.cpu_reserved_core_ms;
        e.1 += r.q.memory_reserved_mib_ms;
    }
    for r in raws.iter_mut().filter(|r| r.kind == "machine") {
        let (cpu, mem) = reserved
            .get(&(
                r.day.clone(),
                r.machine_id.clone(),
                r.machine_labels_text.clone(),
            ))
            .copied()
            .unwrap_or_default();
        r.q = Quantities {
            cpu_reserved_core_ms: r.q.cpu_reserved_core_ms.saturating_sub(cpu),
            memory_reserved_mib_ms: r.q.memory_reserved_mib_ms.saturating_sub(mem),
            ..Quantities::default()
        };
    }
    let instance_types: HashMap<String, Option<String>> =
        if q.group_by.contains(&GroupKey::InstanceType) {
            db::all_machines(c)?
                .into_iter()
                .map(|m| (m.id.to_string(), m.info.facts.instance_type.clone()))
                .collect()
        } else {
            HashMap::new()
        };
    let mut groups: BTreeMap<(Option<String>, Vec<Option<String>>), Grouped> = BTreeMap::new();
    for r in &raws {
        if !q.labels.iter().all(|(k, v)| r.labels.get(k) == Some(v)) {
            continue;
        }
        let values: Vec<Option<String>> = q
            .group_by
            .iter()
            .map(|k| group_value(k, r, &instance_types))
            .collect();
        let day = q.daily.then(|| r.day.clone());
        let cost = match prices {
            Some(p) => price(p, r),
            None => [Money::ZERO; 3],
        };
        let complete = match &day {
            Some(d) => *d < q.today,
            None => q.end < q.today,
        };
        let g = groups
            .entry((day.clone(), values.clone()))
            .or_insert_with(|| Grouped {
                day,
                group: q
                    .group_by
                    .iter()
                    .zip(values)
                    .map(|(k, v)| (k.name(), v))
                    .collect(),
                sums: Quantities::default(),
                cost: [Money::ZERO; 3],
                complete,
            });
        g.sums.add(&r.q);
        for (i, m) in cost.iter().enumerate() {
            g.cost[i] = g.cost[i].add(*m);
        }
    }
    Ok(groups.into_values().collect())
}

fn group_value(
    k: &GroupKey,
    r: &Raw,
    instance_types: &HashMap<String, Option<String>>,
) -> Option<String> {
    match k {
        GroupKey::Kind => Some(if r.kind == "cron" {
            "job".into()
        } else {
            r.kind.clone()
        }),
        GroupKey::AppId => match r.kind.as_str() {
            "app" => Some(r.resource_id.clone()),
            "volume" => r.resource_id.split_once('/').map(|(a, _)| a.to_string()),
            _ => None,
        },
        GroupKey::Cron => (r.kind == "cron").then(|| r.resource_id.clone()),
        GroupKey::Volume => (r.kind == "volume").then(|| r.resource_id.clone()),
        GroupKey::MachineId => (!r.machine_id.is_empty()).then(|| r.machine_id.clone()),
        GroupKey::InstanceType => instance_types.get(&r.machine_id).cloned().flatten(),
        GroupKey::Label(l) => r.labels.get(l).cloned(),
        GroupKey::MachineLabel(l) => r.machine_labels.get(l).cloned(),
    }
}

/// Exact `[cpu, memory, disk]` cost of one row under the first matching rule. Idle capacity
/// rows are always priced on capacity minus reservations.
fn price(p: &Prices, r: &Raw) -> [Money; 3] {
    let Some(rule) = p.rule_for(&r.machine_labels) else {
        return [Money::ZERO; 3];
    };
    let c = |v: u128| u64::try_from(v).unwrap_or(u64::MAX);
    let (cpu, mem) = if r.kind == "machine" {
        (r.q.cpu_reserved_core_ms, r.q.memory_reserved_mib_ms)
    } else {
        match p.basis {
            PriceBasis::Reserved => (r.q.cpu_reserved_core_ms, r.q.memory_reserved_mib_ms),
            PriceBasis::Used => (r.q.cpu_used_core_ms, r.q.memory_used_mib_ms),
            PriceBasis::ReservedBurst => (
                r.q.cpu_reserved_core_ms + r.q.cpu_burst_core_ms,
                r.q.memory_reserved_mib_ms + r.q.memory_burst_mib_ms,
            ),
        }
    };
    [
        Money::cost(c(cpu), rule.cpu_core_hour, Unit::CoreHour),
        Money::cost(c(mem), rule.memory_gib_hour, Unit::GibHour),
        Money::cost(c(r.q.disk_mib_ms), rule.disk_gib_month, Unit::GibMonth),
    ]
}

#[cfg(test)]
mod tests {
    use super::*;

    /// COR-321: a slot of a local volume is charged from the commit that binds it to its
    /// machine, not from the first metering pass after it, and each millisecond once.
    #[test]
    fn a_local_volume_is_charged_from_its_creation() {
        let c = Connection::open_in_memory().unwrap();
        c.execute_batch(super::super::schema::STATE_DB).unwrap();
        let volume = Volume {
            name: "data".into(),
            kind: VolumeType::Persistent,
            size: Some("10485760".into()),
            ..Volume::default()
        };
        db::write_resource(
            &c,
            Kind::Volume,
            "a",
            "data",
            &serde_json::to_value(&volume).unwrap(),
            1,
        )
        .unwrap();
        let instance: InstanceId = "a/main/0".parse().unwrap();
        c.execute(
            "INSERT INTO volume_home (instance, scope, volume, machine) VALUES ('a/main/0', 'a', 'data', 'm1')",
            [],
        )
        .unwrap();
        c.execute(
            "INSERT INTO local_disk (volume_id, instance, app, name, incarnation, machine)
             VALUES ('v-a-0', 'a/main/0', 'a', 'data', 1, 'm1')",
            [],
        )
        .unwrap();
        let ctx = |at: i64| Ctx {
            c: &c,
            idx: 7,
            term: 1,
            membership_idx: None,
            at,
            batch: None,
            allocations: Default::default(),
        };
        slot_volume_created(&ctx(1_000), &instance, "a", "data").unwrap();
        let disk = || -> i64 {
            c.query_row(
                "SELECT COALESCE(SUM(disk_mib_ms), 0) FROM usage_days WHERE kind = 'volume'",
                [],
                |r| r.get(0),
            )
            .unwrap()
        };
        record(&ctx(1_600), &[]).unwrap();
        assert_eq!(
            disk(),
            10 * 600,
            "10 MiB from the binding at 1000 to the pass at 1600"
        );
        record(&ctx(2_000), &[]).unwrap();
        settle_volume(&ctx(2_000), "a", "data").unwrap();
        assert_eq!(disk(), 10 * 1_000, "each millisecond is charged once");
    }
}
