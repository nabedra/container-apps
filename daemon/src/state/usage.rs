//! Owner: P10 (usage). `RecordUsage` (upsert `usage_days`, max `seq` per machine in
//! `usage_report`), change-map 2.7; (1.2.3) `SealUsage`, `AckUsage` and the trim of the
//! accumulator (plan 1.2.3 "Inside the daemon"); the reads behind `CronRun.usage` and
//! `GET /v3/usage-webhook`.
//!
//! Rows (plan `cluster/usage.md`): `(day, kind, resource_id, machine_id, labels,
//! machine_labels)` with integer core-ms, MiB-ms and bytes ([`USAGE_COLUMNS`]). `kind` is
//! `app` (an app's pods and its handler runs), `cron` (cron runs), `volume` (`resource_id`
//! `"<app_id>/<name>"`, the sub-resource id; one charge per slot of a
//! persistent volume, provisioned or local; a shared volume declared without a size is charged
//! the bytes one machine running its app measures at every settle, the last measurement while
//! no pod mounts it) or `machine` (allocatable capacity in the reserved columns). Workers
//! report `app` and `cron` rows; apply itself writes `volume` rows, (1.2.3) `machine` rows
//! (up to every seal exactly, [`meter_machines`]) and the fill of removed machines. Everything
//! here uses the entry's leader-stamped time only.
//!
//! (1.2.3) `usage_days` is the accumulator of a `UsageWebhook` and holds rows only while one is
//! deployed, and only for time from its deploy (`usage_webhook.since`): without one, reports
//! still keep the meters and the run totals (`CronRun.usage`) but add no row. `SealUsage` turns
//! what was not sealed yet into records (`usage::seal`), one per key `(kind, resource_id,
//! labels, machine_labels)` with unsealed usage, for each resource `(kind, resource_id)` none
//! of whose records is in an undelivered batch, from the end of the last record of the key's
//! series (kind, resource id and machine labels; [`series_of`]) to the entry's time (for an
//! app or a job: to where its machines' reports were settled, at most the entry's time). A
//! resource in an undelivered batch gets no record: its usage keeps adding
//! up and goes in one wider record after the acknowledgement. A relabel (`usage_labels`, from
//! [`relabeled`]) cuts the resource's records at the relabel's entry: the record before the cut
//! carries the old labels and ends there, the one after carries the new ones and starts there,
//! and is sealed only once the one before is acknowledged (one seal cuts at most one record per
//! series, so records of one resource arrive in order).
//! A row is deleted once it is sealed, its key acknowledged and its day over on its machine:
//! checked at every seal and at every acknowledgement, so the rows of a day that is over go at
//! the acknowledgement of their last record even while the resource has newer usage.

use super::apply::Ctx;
use super::db;
use crate::error::Result;
use crate::types::*;
use crate::usage::seal::{self, Held, Record};
use crate::usage::split_days;
use rusqlite::{Connection, OptionalExtension, params};
use serde_json::Value;
use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::sync::OnceLock;

const MIB: u128 = 1 << 20;
/// Volume states that hold storage (charged while the volume exists).
const UNCHARGED_VOLUME_STATES: &[&str] = &["pending", "creating"];

/// Every quantity column is a column of `usage_days` (`state/schema.rs`).
const _: () = {
    let mut i = 0;
    while i < USAGE_COLUMNS.len() {
        assert!(
            schema_has(USAGE_COLUMNS[i].as_bytes()),
            "a quantity column of types::USAGE_COLUMNS is missing from usage_days"
        );
        i += 1;
    }
};

/// Whether `STATE_DB` declares `<name> INTEGER NOT NULL DEFAULT 0` (compile time).
const fn schema_has(name: &[u8]) -> bool {
    let s = super::schema::STATE_DB.as_bytes();
    let tail = b" INTEGER NOT NULL DEFAULT 0";
    let n = name.len() + tail.len();
    let mut i = 0;
    while i + n <= s.len() {
        let mut j = 0;
        let mut ok = i == 0 || s[i - 1] == b' ' || s[i - 1] == b',';
        while ok && j < n {
            let want = if j < name.len() {
                name[j]
            } else {
                tail[j - name.len()]
            };
            ok = s[i + j] == want;
            j += 1;
        }
        if ok {
            return true;
        }
        i += 1;
    }
    false
}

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
    q: UsageQuantities,
}

/// The upsert of `usage_days`; `max`: keep the larger value of each column, else add.
fn upsert_sql(max: bool) -> &'static str {
    static SQL: [OnceLock<String>; 2] = [OnceLock::new(), OnceLock::new()];
    SQL[usize::from(max)].get_or_init(|| {
        let set: Vec<String> = USAGE_COLUMNS
            .iter()
            .map(|c| {
                if max {
                    format!("{c} = MAX({c}, excluded.{c})")
                } else {
                    format!("{c} = MIN({c} + excluded.{c}, 9223372036854775807)")
                }
            })
            .collect();
        let values: Vec<String> = (0..USAGE_COLUMN_COUNT + 7)
            .map(|i| format!("?{}", i + 1))
            .collect();
        format!(
            "INSERT INTO usage_days (day, kind, resource_id, machine_id, labels, machine_labels, {}, updated_at_ms)
             VALUES ({})
             ON CONFLICT(day, kind, resource_id, machine_id, labels, machine_labels) DO UPDATE SET {},
               dirty = 1, updated_at_ms = excluded.updated_at_ms",
            USAGE_COLUMNS.join(", "),
            values.join(", "),
            set.join(", ")
        )
    })
}

/// `max`: worker rows are cumulative (keep the larger value of each column); otherwise the
/// quantities are added (volumes and fills).
fn upsert(ctx: &Ctx<'_>, r: &DayRow<'_>, max: bool) -> Result<()> {
    let mut values: Vec<rusqlite::types::Value> = vec![
        r.day.to_string().into(),
        r.kind.to_string().into(),
        r.resource_id.to_string().into(),
        r.machine_id.to_string().into(),
        r.labels.to_string().into(),
        r.machine_labels.to_string().into(),
    ];
    values.extend(r.q.iter().map(|v| rusqlite::types::Value::from(db::i(*v))));
    values.push(ctx.at.into());
    ctx.c
        .prepare_cached(upsert_sql(max))?
        .execute(rusqlite::params_from_iter(values))?;
    Ok(())
}

/// Reserved quantities of `ms` milliseconds of one meter (`machine`: capacity, no pod time).
fn reserved_q(kind: &str, cpu_milli: u64, memory_bytes: u64, ms: u64) -> UsageQuantities {
    let cap = |v: u128| u64::try_from(v).unwrap_or(u64::MAX);
    let row = UsageRow {
        pod_ms: if kind == "machine" { 0 } else { ms },
        cpu_reserved_core_ms: cap(u128::from(cpu_milli) * u128::from(ms) / 1000),
        memory_reserved_mib_ms: cap(u128::from(memory_bytes) * u128::from(ms) / MIB),
        ..UsageRow::default()
    };
    row.quantities()
}

/// (1.2.3) Where metering for delivery starts: the `since` of the deployed `UsageWebhook`,
/// `None` without one (then no row is kept).
fn metered_since(c: &Connection) -> Result<Option<Millis>> {
    Ok(
        c.prepare_cached("SELECT since FROM usage_webhook WHERE id = 1")?
            .query_row([], |r| r.get(0))
            .optional()?,
    )
}

struct SandboxHolding {
    id: String,
    machine: String,
    labels: String,
    machine_labels: String,
    cpu: u64,
    memory: u64,
    disk: u64,
    from: Millis,
}

fn sandbox_holdings(
    c: &Connection,
    id: Option<&str>,
    machine: Option<MachineId>,
    mut visit: impl FnMut(SandboxHolding) -> Result<()>,
) -> Result<()> {
    let (clause, key) = if let Some(id) = id {
        (" WHERE h.id=?1", id.to_owned())
    } else if let Some(machine) = machine {
        (" WHERE h.machine=?1", machine.to_string())
    } else {
        (" WHERE ?1='' ", String::new())
    };
    let mut statement = c.prepare_cached(&format!(
        "SELECT h.id,h.machine,h.labels,json_extract(m.info,'$.labels'),h.cpu_milli,
            h.memory_bytes,h.disk_bytes,h.metered_at
         FROM sandbox_holding h JOIN machine m ON m.id=h.machine{clause} ORDER BY h.id"
    ))?;
    let mut rows = statement.query([key])?;
    while let Some(r) = rows.next()? {
        visit(SandboxHolding {
            id: r.get(0)?,
            machine: r.get(1)?,
            labels: r.get(2)?,
            machine_labels: r
                .get::<_, Option<String>>(3)?
                .unwrap_or_else(|| "{}".into()),
            cpu: db::u(r.get(4)?),
            memory: db::u(r.get(5)?),
            disk: db::u(r.get(6)?),
            from: r.get(7)?,
        })?;
    }
    Ok(())
}

/// Settle before growth, sleep, wake or removal. A sleeping disk continues its
/// own clock, and a pending create has no holding from which to accrue usage.
pub(super) fn settle_sandbox(ctx: &Ctx<'_>, id: &str) -> Result<()> {
    meter_boxes(ctx, Some(id), None)
}

pub(super) fn meter_sandboxes(ctx: &Ctx<'_>, machine: Option<MachineId>) -> Result<()> {
    meter_boxes(ctx, None, machine)
}

fn meter_boxes(ctx: &Ctx<'_>, id: Option<&str>, machine: Option<MachineId>) -> Result<()> {
    let Some(since) = metered_since(ctx.c)? else {
        return Ok(());
    };
    sandbox_holdings(ctx.c, id, machine, |h| {
        let from = h.from.max(since);
        if from >= ctx.at {
            return Ok(());
        }
        for (day, ms) in split_days(from, ctx.at) {
            let mut row = UsageRow::default();
            if h.cpu > 0 {
                row.set_quantities(reserved_q("sandbox", h.cpu, h.memory, ms));
            }
            row.disk_mib_ms =
                u64::try_from(u128::from(h.disk) * u128::from(ms) / MIB).unwrap_or(u64::MAX);
            upsert(
                ctx,
                &DayRow {
                    day: &day,
                    kind: "sandbox",
                    resource_id: &h.id,
                    machine_id: &h.machine,
                    labels: &h.labels,
                    machine_labels: &h.machine_labels,
                    q: row.quantities(),
                },
                false,
            )?;
        }
        ctx.c
            .prepare_cached("UPDATE sandbox_holding SET metered_at=?2 WHERE id=?1")?
            .execute(params![h.id, ctx.at])?;
        Ok(())
    })
}

// ───────────────────────────── RecordUsage ─────────────────────────────

/// `RecordUsage`: the reports, then the volumes, then the fill of removed machines.
pub(crate) fn record(ctx: &Ctx<'_>, reports: &[UsageReport]) -> Response {
    let since = metered_since(ctx.c)?;
    for r in reports {
        record_one(ctx, r, since)?;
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
    .unwrap_or_else(|| super::volumes::local_volume_id(app, name, Some(ordinal))))
}

fn committed_seq(c: &Connection, machine: &str) -> Result<Option<i64>> {
    Ok(c.query_row(
        "SELECT seq FROM usage_report WHERE machine = ?1",
        [machine],
        |r| r.get(0),
    )
    .optional()?)
}

fn record_one(ctx: &Ctx<'_>, r: &UsageReport, since: Option<Millis>) -> Result<()> {
    let machine = r.machine.to_string();
    let committed = committed_seq(ctx.c, &machine)?;
    if committed.is_some_and(|s| s >= db::i(r.seq)) {
        return Ok(());
    }
    // FT-307: a released allocation ends its reserved time at the committed stop. A report
    // that has not reconciled its meter to that stop (taken before the stop committed, or
    // counting time after it) is not recorded; the machine reconciles and reports again
    // (`usage::UsageStop`).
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
    // (1.2.3) Rows are kept only while a `UsageWebhook` is deployed, and only from a machine
    // that meters from its `since` (a report taken before the machine saw the deploy, or a
    // redeploy, counts other time). A row already in a committed report is not merged again.
    let rows_wanted = since.is_some() && r.since == since;
    let committed = committed.map_or(0, db::u);
    for row in r.rows.iter().filter(|_| rows_wanted) {
        // (1.2.3) A machine's capacity is metered by apply ([`meter_machines`]), not reported.
        if !matches!(row.kind.as_str(), "app" | "cron" | "sandbox")
            || crate::usage::parse_day(&row.day).is_none()
            || (row.seq != 0 && row.seq <= committed)
            || trimmed(ctx, &machine, row)?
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
                q: if row.kind == "sandbox" {
                    // The worker is authoritative only for measured quantities.
                    UsageRow {
                        pod_ms: 0,
                        cpu_reserved_core_ms: 0,
                        memory_reserved_mib_ms: 0,
                        disk_mib_ms: 0,
                        ..row.clone()
                    }
                    .quantities()
                } else {
                    row.quantities()
                },
            },
            true,
        )?;
    }
    // The report lists every meter the machine still has open: it replaces the stored set
    // (a release time apply recorded is kept; the stops were reconciled above, so their rows
    // go with the closed meters). A meter reported closed while its allocation is still held
    // is kept as closed until the release: the machine's count of it is final, so a later
    // release is no stop to charge up to ([`stop_mark`]).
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
        "INSERT INTO usage_report (machine, seq, settled_ms) VALUES (?1, ?2, ?3)
         ON CONFLICT(machine) DO UPDATE SET seq = excluded.seq,
           settled_ms = MAX(settled_ms, excluded.settled_ms)",
        params![machine, db::i(r.seq), r.settled_ms],
    )?;
    Ok(())
}

/// (1.2.3) Whether a reported row would bring back a row the trim deleted: its day ended
/// before a settle of its machine the cluster already committed, so the machine sent it
/// before and it was sealed, acknowledged and deleted (`seal_usage`).
fn trimmed(ctx: &Ctx<'_>, machine: &str, row: &UsageRow) -> Result<bool> {
    let Some(start) = crate::usage::day_start(&row.day) else {
        return Ok(true);
    };
    let settled: i64 = ctx
        .c
        .prepare_cached("SELECT settled_ms FROM usage_report WHERE machine = ?1")?
        .query_row([machine], |r| r.get(0))
        .optional()?
        .unwrap_or(0);
    if settled < start + crate::usage::DAY_MS {
        return Ok(false);
    }
    let exists: bool = ctx
        .c
        .prepare_cached(
            "SELECT EXISTS (SELECT 1 FROM usage_days WHERE day = ?1 AND kind = ?2 AND resource_id = ?3
               AND machine_id = ?4 AND labels = ?5 AND machine_labels = ?6)",
        )?
        .query_row(
            params![
                row.day,
                row.kind,
                row.resource_id,
                machine,
                labels_json(&row.labels)?,
                labels_json(&row.machine_labels)?
            ],
            |r| r.get(0),
        )?;
    Ok(!exists)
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
    let Some((app, name)) = super::volumes::measurable_by(ctx.c, &m.resource_id, machine)? else {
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
    // A job attempt (`app/<job>.<run>/<attempt>`, `alloc::job_instance`) is metered for its
    // run, as the machine's own meter is (`ViewJob::run`), so `JobRun.usage` counts it.
    let run = match a.instance.pod.split_once('.') {
        Some((_, run)) => ctx
            .c
            .prepare_cached("SELECT EXISTS (SELECT 1 FROM run WHERE id = ?1)")?
            .query_row([run], |r| r.get::<_, bool>(0))?
            .then(|| run.to_string()),
        None => None,
    };
    ctx.c.execute(
        "INSERT OR REPLACE INTO usage_meter (machine, id, kind, resource_id, labels, machine_labels,
           cpu_milli, memory_bytes, run, settled_ms, released_ms, stop_ms, closed)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, 0)",
        params![
            a.machine.to_string(),
            usage_meter_id(&a.instance, a.generation, a.allocated_at),
            kind,
            resource,
            labels_json(&labels)?,
            labels_json(&machine_labels)?,
            db::i(a.cpu_milli),
            db::i(a.memory_bytes),
            run,
            placed,
            ctx.at,
            stop.then_some(ctx.at)
        ],
    )?;
    Ok(())
}

/// Apply's hook when an allocation row goes (`alloc::delete_released`, the terminal state of
/// a job attempt, a fence): this entry marks it stopped, so its reserved time ends here, as it
/// starts at the entry that placed it, whatever the machine reports later (FT-307: also when
/// the machine is unreachable or restarting). The meter row keeps the stop until the machine
/// reports the meter closed at it (`usage::UsageStop`). A meter the machine never reported (a
/// short run between two settles, or it died before it saw the placement) gets a row from the
/// placement: the machine charges from where its own meter stood or, if it has none, from the
/// placement, up to the stop; if it never comes back, the fill of the removed machine does. A
/// meter the machine reported closed while the allocation was held is final: no stop.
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
    /// `provisioned_volume.volume_id`, or the stable id of a local slot (`local_volume_id`).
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
/// provisioned rows (`provisioned_volume`) not waiting for or failing their disk, and every slot of a
/// local persistent volume whose data is on a machine of the cluster (`volume_home`: from its
/// first placement until the volume is deleted, while the app is stopped or scaled down and
/// while it is retained; the data of a slot whose machine was removed is gone and is not
/// metered).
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
             FROM provisioned_volume v LEFT JOIN usage_volume_bytes b ON b.volume_id = v.volume_id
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

/// How one held volume is charged now: its size and the labels and machine labels of its rows.
struct VolumeCharge {
    resource: String,
    machine_id: String,
    labels: String,
    machine_labels: String,
    size: u64,
}

/// Resolves sizes and labels of held volumes, caching app declarations and machine labels.
#[derive(Default)]
struct VolumeCharger {
    apps: HashMap<String, Option<Value>>,
    machines: HashMap<String, String>,
}

impl VolumeCharger {
    /// Declared size, or the measured size when none is declared. Charged to the app that
    /// mounts it, with its labels; a volume of a removed app keeps being charged (unlabeled)
    /// while it is retained. `None`: nothing to charge (no size known, or zero).
    fn charge(&mut self, c: &Connection, v: &HeldVolume) -> Result<Option<VolumeCharge>> {
        if !self.apps.contains_key(&v.app) {
            let decl = super::deploy::load_decl(c, &v.app)?.map(|d| d.declared);
            self.apps.insert(v.app.clone(), decl);
        }
        let decl = self.apps.get(&v.app).cloned().flatten();
        let declared_size = decl.as_ref().and_then(|d| {
            d.get("volumes")?
                .as_object()?
                .values()
                .find(|x| x.get("name").and_then(Value::as_str) == Some(v.name.as_str()))?
                .get("size")?
                .as_u64()
        });
        let size = match v.local_size {
            Some(s) => Some(s),
            None => declared_size.or(v.fallback_size),
        };
        let Some(size) = size.filter(|s| *s > 0) else {
            return Ok(None);
        };
        let labels: Labels = decl
            .as_ref()
            .and_then(|d| d.get("labels"))
            .and_then(|l| serde_json::from_value(l.clone()).ok())
            .unwrap_or_default();
        let machine_id = v.machine.clone().unwrap_or_default();
        let machine_labels = if machine_id.is_empty() {
            "{}".to_string()
        } else if let Some(l) = self.machines.get(&machine_id) {
            l.clone()
        } else {
            let l = machine_id
                .parse::<MachineId>()
                .ok()
                .map(|m| db::get_machine(c, m))
                .transpose()?
                .flatten()
                .map(|m| labels_json(&m.info.labels))
                .transpose()?
                .unwrap_or_else(|| "{}".into());
            self.machines.insert(machine_id.clone(), l.clone());
            l
        };
        Ok(Some(VolumeCharge {
            resource: format!("{}/{}", v.app, v.name),
            machine_id,
            labels: labels_json(&labels)?,
            machine_labels,
            size,
        }))
    }
}

/// Disk usage of every volume that holds storage ([`held_volumes`]; of `only` alone when
/// given), from the last entry to this one ([`VolumeCharger::charge`]). (1.2.3) The volumes'
/// meters always advance; rows are written only for time a `UsageWebhook` meters.
fn meter_volumes(ctx: &Ctx<'_>, only: Option<(&str, &str)>) -> Result<()> {
    let held = held_volumes(ctx.c, only)?;
    let since = metered_since(ctx.c)?;
    let mut charger = VolumeCharger::default();
    let mut metered: std::collections::HashSet<String> = std::collections::HashSet::new();
    for v in held {
        metered.insert(v.id.clone());
        let prev: Option<i64> = ctx
            .c
            .query_row(
                "SELECT at FROM usage_volume WHERE volume_id = ?1",
                [&v.id],
                |r| r.get(0),
            )
            .optional()?;
        ctx.c.execute(
            "INSERT INTO usage_volume (volume_id, at) VALUES (?1, ?2)
             ON CONFLICT(volume_id) DO UPDATE SET at = MAX(at, excluded.at)",
            params![v.id, ctx.at],
        )?;
        let Some(prev) = prev.filter(|p| *p < ctx.at) else {
            continue;
        };
        let Some(since) = since else {
            continue;
        };
        let Some(charge) = charger.charge(ctx.c, &v)? else {
            continue;
        };
        for (day, ms) in split_days(prev.max(since), ctx.at) {
            let disk = u128::from(charge.size) * u128::from(ms) / MIB;
            let row = UsageRow {
                disk_mib_ms: u64::try_from(disk).unwrap_or(u64::MAX),
                ..UsageRow::default()
            };
            upsert(
                ctx,
                &DayRow {
                    day: &day,
                    kind: "volume",
                    resource_id: &charge.resource,
                    machine_id: &charge.machine_id,
                    labels: &charge.labels,
                    machine_labels: &charge.machine_labels,
                    q: row.quantities(),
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
            "DELETE FROM usage_volume_bytes WHERE volume_id NOT IN (SELECT volume_id FROM provisioned_volume)",
            [],
        )?;
    }
    Ok(())
}

/// (1.2.3) The allocatable capacity of every joined machine (as the API and the scheduler count
/// it, `machines::allocatable`), from where it was last metered to this entry, as `machine`
/// rows of apply's own (`machine_id` empty), with the machine's labels now. Called at every
/// seal, so a machine's record holds exactly its capacity times its window, and just before a
/// machine's capacity or labels change, it joins or it is removed. A machine metered for the
/// first time starts here; while a `UsageWebhook` meters, its first record starts here too. The
/// meters always advance; rows are written only for time a `UsageWebhook` meters.
pub(crate) fn meter_machines(ctx: &Ctx<'_>) -> Result<()> {
    let since = metered_since(ctx.c)?;
    let reserve = super::machines::handler_reserve(ctx.c)?;
    for m in db::machines_where(ctx.c, "WHERE joined = 1 ORDER BY id", &[])? {
        let id = m.id.to_string();
        let prev: Option<Millis> = ctx
            .c
            .prepare_cached("SELECT at FROM usage_machine WHERE machine = ?1")?
            .query_row([&id], |r| r.get(0))
            .optional()?;
        ctx.c
            .prepare_cached(
                "INSERT INTO usage_machine (machine, at) VALUES (?1, ?2)
                 ON CONFLICT(machine) DO UPDATE SET at = MAX(at, excluded.at)",
            )?
            .execute(params![id, ctx.at])?;
        let machine_labels = labels_json(&m.info.labels)?;
        let Some(prev) = prev else {
            if since.is_some() {
                ctx.c
                    .prepare_cached(
                        "INSERT OR IGNORE INTO usage_key (kind, resource_id, labels, machine_labels, through)
                         VALUES ('machine', ?1, '{}', ?2, ?3)",
                    )?
                    .execute(params![id, machine_labels, ctx.at])?;
            }
            continue;
        };
        let Some(since) = since else {
            continue;
        };
        let controller = super::machines::is_controller(ctx.c, m.id)?;
        let a = super::machines::allocatable(&m.info, controller, &reserve);
        for (day, ms) in split_days(prev.max(since), ctx.at) {
            upsert(
                ctx,
                &DayRow {
                    day: &day,
                    kind: "machine",
                    resource_id: &id,
                    machine_id: "",
                    labels: "{}",
                    machine_labels: &machine_labels,
                    q: reserved_q("machine", a.cpu_milli, a.memory_bytes, ms),
                },
                false,
            )?;
        }
    }
    ctx.c.execute(
        "DELETE FROM usage_machine WHERE machine NOT IN (SELECT id FROM machine WHERE joined = 1)",
        [],
    )?;
    Ok(())
}

/// A machine removed for good reports nothing more: its reserved usage after its last
/// committed report is filled in from its meters up to each allocation's release (or now),
/// and later reports of it are refused. A meter it reported closed is already complete; one
/// it never reported starts at its placement ([`insert_unreported`]).
fn fill_removed(ctx: &Ctx<'_>) -> Result<()> {
    let since = metered_since(ctx.c)?;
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
            let mut total: UsageQuantities = [0; USAGE_COLUMN_COUNT];
            for (_, ms) in split_days(settled, end) {
                let q = reserved_q(&kind, db::u(cpu), db::u(mem), ms);
                add_q(&mut total, &q);
            }
            // (1.2.3) Rows only for time a `UsageWebhook` meters.
            let since = since.unwrap_or(Millis::MAX);
            for (day, ms) in split_days(settled.max(since), end) {
                let q = reserved_q(&kind, db::u(cpu), db::u(mem), ms);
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
                let mut q = t.quantities();
                add_q(&mut q, &total);
                t.set_quantities(q);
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
        // (1.2.3) Its usage is complete up to this entry: the records it goes in end here.
        ctx.c.execute(
            "INSERT INTO usage_report (machine, seq, settled_ms) VALUES (?1, ?2, ?3)
             ON CONFLICT(machine) DO UPDATE SET seq = excluded.seq,
               settled_ms = MAX(settled_ms, excluded.settled_ms)",
            params![machine, i64::MAX, ctx.at],
        )?;
    }
    Ok(())
}

// ───────────────────────────── SealUsage, AckUsage ─────────────────────────────

/// (1.2.3) The deployed `UsageWebhook` (`usage_webhook`), as sealing, delivery and the status
/// read it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct UsageWebhookRow {
    pub url: String,
    /// The name of the secret that signs deliveries.
    pub secret: String,
    pub every_ms: i64,
    pub split_by: Option<String>,
    /// Metering for delivery starts here (the deploy, or the last restore).
    pub since: Millis,
    pub sealed_at: Option<Millis>,
    pub last_error: Option<String>,
    pub last_ack_at: Option<Millis>,
    pub failing_since: Option<Millis>,
}

pub(crate) fn webhook(c: &Connection) -> Result<Option<UsageWebhookRow>> {
    Ok(c.prepare_cached(
        "SELECT url, secret, every_ms, split_by, since, sealed_at, last_error, last_ack_at,
                failing_since
         FROM usage_webhook WHERE id = 1",
    )?
    .query_row([], |r| {
        Ok(UsageWebhookRow {
            url: r.get(0)?,
            secret: r.get(1)?,
            every_ms: r.get(2)?,
            split_by: r.get(3)?,
            since: r.get(4)?,
            sealed_at: r.get(5)?,
            last_error: r.get(6)?,
            last_ack_at: r.get(7)?,
            failing_since: r.get(8)?,
        })
    })
    .optional()?)
}

/// The batch id series and the next batch sequence, created at `(1, 1)` on first use.
pub(crate) fn ensure_series(c: &Connection) -> Result<(u64, u64)> {
    c.execute(
        "INSERT OR IGNORE INTO usage_series (id, series, next_seq) VALUES (1, 1, 1)",
        [],
    )?;
    let (series, next): (i64, i64) = c.query_row(
        "SELECT series, next_seq FROM usage_series WHERE id = 1",
        [],
        |r| Ok((r.get(0)?, r.get(1)?)),
    )?;
    Ok((db::u(series), db::u(next)))
}

/// A record key: `(kind, resource_id, labels, machine_labels)`, labels as stored (JSON).
type Key = (String, String, String, String);

/// What every resource holds now ([`Held`]), by record key: allocations by their attribution
/// and their machine's labels (and, summed, on their machine's own key), and held volumes by
/// their charged size. A pod counts from the commit that places it until the commit that marks
/// it stopped (its allocation row is deleted then, `alloc::delete_released`, a job attempt's
/// terminal state, a fence, the machine's removal), the same instants its meter starts and
/// ends at; a pod with a stop intent (state `stopping`) still runs and still counts. This is
/// the rule of a quota's `held` (`state::quota::held`), which counts every allocation row and, as
/// nobody uses it, only there what is kept for a version that may come back.
fn held_now(c: &Connection) -> Result<HashMap<Key, Held>> {
    type Alloc = (String, i64, i64, String, i64, i64, Option<f64>, Option<i64>);
    let allocs: Vec<Alloc> = {
        let mut st = c.prepare_cached(
            "SELECT a.instance, a.generation, a.allocated_at, a.machine, a.cpu_milli, a.memory_bytes,
                    l.max_cpu, l.max_memory
             FROM allocation a LEFT JOIN allocation_limits l USING (instance, generation, allocated_at)
             ORDER BY a.instance, a.generation, a.allocated_at",
        )?;
        let it = st.query_map([], |r| {
            Ok((
                r.get(0)?,
                r.get(1)?,
                r.get(2)?,
                r.get(3)?,
                r.get(4)?,
                r.get(5)?,
                r.get(6)?,
                r.get(7)?,
            ))
        })?;
        it.collect::<rusqlite::Result<_>>()?
    };
    let pods: Vec<(InstanceId, u64, LogIndex)> = allocs
        .iter()
        .filter_map(|(i, g, at, ..)| Some((i.parse().ok()?, db::u(*g), db::u(*at))))
        .collect();
    let attributed = attribution(c, &pods)?;
    let mut machines: HashMap<String, String> = HashMap::new();
    let mut out: HashMap<Key, Held> = HashMap::new();
    sandbox_holdings(c, None, None, |h| {
        let held = Held {
            pods: u64::from(h.cpu > 0),
            reserved_cpu_milli: h.cpu,
            max_cpu_milli: h.cpu * 4,
            reserved_memory: h.memory,
            max_memory: h.memory,
            disk: h.disk,
        };
        out.entry((
            "machine".into(),
            h.machine,
            "{}".into(),
            h.machine_labels.clone(),
        ))
        .or_default()
        .add(&held);
        out.entry(("sandbox".into(), h.id, h.labels, h.machine_labels))
            .or_default()
            .add(&held);
        Ok(())
    })?;
    for (instance, _, _, machine, cpu, mem, max_cpu, max_mem) in &allocs {
        if !machines.contains_key(machine) {
            let labels = machine
                .parse::<MachineId>()
                .ok()
                .map(|m| db::get_machine(c, m))
                .transpose()?
                .flatten()
                .map(|m| labels_json(&m.info.labels))
                .transpose()?
                .unwrap_or_else(|| "{}".into());
            machines.insert(machine.clone(), labels);
        }
        let machine_labels = machines[machine].clone();
        let (cpu, mem) = (db::u(*cpu), db::u(*mem));
        let h = Held {
            pods: 1,
            reserved_cpu_milli: cpu,
            max_cpu_milli: max_cpu.map_or(cpu, |m| (m.abs() * 1000.0).round() as u64),
            reserved_memory: mem,
            max_memory: max_mem.map_or(mem, i64::unsigned_abs),
            disk: 0,
        };
        out.entry((
            "machine".into(),
            machine.clone(),
            "{}".into(),
            machine_labels.clone(),
        ))
        .or_default()
        .add(&h);
        let Some(entry) = attributed.get(instance) else {
            continue;
        };
        let kind = entry.get("kind").and_then(Value::as_str).unwrap_or("app");
        let resource = entry
            .get("resource_id")
            .and_then(Value::as_str)
            .unwrap_or_default();
        let labels: Labels = entry
            .get("labels")
            .and_then(|l| serde_json::from_value(l.clone()).ok())
            .unwrap_or_default();
        out.entry((
            kind.into(),
            resource.into(),
            labels_json(&labels)?,
            machine_labels,
        ))
        .or_default()
        .add(&h);
    }
    let mut charger = VolumeCharger::default();
    for v in held_volumes(c, None)? {
        if let Some(charge) = charger.charge(c, &v)? {
            out.entry((
                "volume".into(),
                charge.resource,
                charge.labels,
                charge.machine_labels,
            ))
            .or_default()
            .add(&Held {
                disk: charge.size,
                ..Held::default()
            });
        }
    }
    Ok(out)
}

fn sealed_of(s: &str) -> UsageQuantities {
    let map: BTreeMap<String, u64> = serde_json::from_str(s).unwrap_or_default();
    let mut q = [0; USAGE_COLUMN_COUNT];
    for (v, c) in q.iter_mut().zip(USAGE_COLUMNS) {
        *v = map.get(*c).copied().unwrap_or(0);
    }
    q
}

fn sealed_json(q: &UsageQuantities) -> Result<String> {
    let map: BTreeMap<&str, u64> = USAGE_COLUMNS
        .iter()
        .copied()
        .zip(q.iter().copied())
        .collect();
    Ok(serde_json::to_string(&map)?)
}

/// (1.2.3) How long the records of a resource wait after a relabel of it: what its machines
/// metered under the old labels up to the change (they report it as soon as the change reaches
/// them) is then in, so the record before the cut is complete.
const RELABEL_GRACE_MS: i64 = 2_000;

/// A resource: `(kind, resource_id)`.
type Resource = (String, String);

/// The resource whose label history (`usage_labels`) the records of `kind`/`resource_id`
/// follow: a volume's records carry the labels of its app.
fn history_of(kind: &str, resource_id: &str) -> Resource {
    match kind {
        "volume" => (
            "app".into(),
            resource_id
                .split_once('/')
                .map_or(resource_id, |(app, _)| app)
                .into(),
        ),
        _ => (kind.into(), resource_id.into()),
    }
}

/// The labels of a key that its resource's history tracks (canonical JSON): the machine labels
/// of a machine, else the workload labels.
fn tag_of(key: &Key) -> Result<String> {
    labels_json(&labels_of(if key.0 == "machine" { &key.3 } else { &key.2 }))
}

/// `key` with the tracked labels replaced by `tag`.
fn with_tag(key: &Key, tag: &str) -> Key {
    if key.0 == "machine" {
        (key.0.clone(), key.1.clone(), key.2.clone(), tag.into())
    } else {
        (key.0.clone(), key.1.clone(), tag.into(), key.3.clone())
    }
}

/// The record series of `key` (canonical JSON): the key without the labels its resource's
/// history tracks ([`tag_of`]), so a relabel continues a series and does not start one. For
/// a workload or volume: kind, resource id and machine labels; for a machine: the machine.
/// Every record of a series starts where the one before it ended.
fn series_of(key: &Key) -> Result<Key> {
    Ok(if key.0 == "machine" {
        (
            key.0.clone(),
            key.1.clone(),
            labels_json(&labels_of(&key.2))?,
            String::new(),
        )
    } else {
        (
            key.0.clone(),
            key.1.clone(),
            String::new(),
            labels_json(&labels_of(&key.3))?,
        )
    })
}

/// A part `[from, to)` of a resource's window and the labels in force in it.
type Interval = (Millis, Millis, Option<String>);

/// The parts of the window `[start, end)` of a resource and the labels in force in each
/// (canonical JSON; `None`: the resource was never relabeled while metered, so every key
/// keeps its own). `None` while a relabel inside the window is younger than
/// [`RELABEL_GRACE_MS`].
fn label_intervals(
    c: &Connection,
    resource: &Resource,
    start: Millis,
    end: Millis,
) -> Result<Option<Vec<Interval>>> {
    let (hk, hr) = history_of(&resource.0, &resource.1);
    let history: Vec<(Millis, String)> = {
        let mut st = c.prepare_cached(
            "SELECT at, labels FROM usage_labels WHERE kind = ?1 AND resource_id = ?2 ORDER BY at",
        )?;
        let it = st.query_map(params![hk, hr], |r| Ok((r.get(0)?, r.get::<_, String>(1)?)))?;
        it.collect::<rusqlite::Result<_>>()?
    };
    if history.is_empty() {
        return Ok(Some(vec![(start, end, None)]));
    }
    let cuts: Vec<&(Millis, String)> = history
        .iter()
        .filter(|(at, _)| *at > start && *at <= end)
        .collect();
    if cuts
        .last()
        .is_some_and(|(at, _)| *at > end - RELABEL_GRACE_MS)
    {
        return Ok(None);
    }
    let canonical = |l: &str| labels_json(&labels_of(l));
    let mut tag = canonical(
        &history
            .iter()
            .rev()
            .find(|(at, _)| *at <= start)
            .unwrap_or(&history[0])
            .1,
    )?;
    let mut out = Vec::new();
    let mut lo = start;
    for (at, labels) in cuts {
        out.push((lo, *at, Some(tag)));
        lo = *at;
        tag = canonical(labels)?;
    }
    out.push((lo, end, Some(tag)));
    Ok(Some(out))
}

/// The `labels` of a stored declaration (app or cron).
pub(crate) fn declared_labels(declared: &Value) -> Labels {
    declared
        .get("labels")
        .and_then(|l| serde_json::from_value(l.clone()).ok())
        .unwrap_or_default()
}

/// (1.2.3) Apply's hook just before the labels of an app or cron (`kind` `app` or `cron`), or
/// the machine labels of a machine (`machine`), change from `before` to `after` at this entry:
/// while a `UsageWebhook` meters, its records are cut here ([`seal`]). An app's volumes are
/// charged under the old labels up to here first (their usage after it has the new ones).
pub(crate) fn relabeled(
    ctx: &Ctx<'_>,
    kind: &str,
    resource_id: &str,
    before: &Labels,
    after: &Labels,
) -> Result<()> {
    if before == after || metered_since(ctx.c)?.is_none() {
        return Ok(());
    }
    if kind == "app" {
        meter_volumes(ctx, None)?;
    }
    ctx.c.execute(
        "INSERT INTO usage_labels (kind, resource_id, at, labels)
         SELECT ?1, ?2, 0, ?3
         WHERE NOT EXISTS (SELECT 1 FROM usage_labels WHERE kind = ?1 AND resource_id = ?2)",
        params![kind, resource_id, labels_json(before)?],
    )?;
    ctx.c.execute(
        "INSERT OR REPLACE INTO usage_labels (kind, resource_id, at, labels) VALUES (?1, ?2, ?3, ?4)",
        params![kind, resource_id, ctx.at, labels_json(after)?],
    )?;
    Ok(())
}

/// (1.2.3) Whether the records of `kind` end where their usage was measured ([`seal`]): the
/// workers' rows (`app`, `cron`). Apply's own rows (machines, volumes) are metered up to the
/// seal itself or the `RecordUsage` just before it.
fn measured_kind(kind: &str) -> bool {
    matches!(kind, "app" | "cron")
}

/// (1.2.3) The time through which `machine` has settled the usage in its rows: its last
/// committed report's `settled_ms` (its usage clock at that settle), or, for a removed machine,
/// the entry that filled it ([`fill_removed`]). `None`: nothing committed.
fn settled_through(c: &Connection, machine: &str) -> Result<Option<Millis>> {
    Ok(
        c.prepare_cached("SELECT settled_ms FROM usage_report WHERE machine = ?1")?
            .query_row([machine], |r| r.get::<_, i64>(0))
            .optional()?
            .filter(|at| *at > 0),
    )
}

/// `SealUsage`: what accumulated since the last seal, as records cut into batches
/// (`usage::seal`), into the outbox. Deterministic: reads only the replicated state and the
/// entry's time. For each resource with unsealed usage and no record in an undelivered batch,
/// the window of each of its series ([`series_of`]) runs from where that series' last record
/// ended (a resource that held something at the deploy: the deploy, [`start_metering`]; a
/// series with no record yet: where the resource's last record ended; a resource that appeared
/// later: the boundary of `every` the last seal served, else the deploy) to this entry, cut
/// into parts at every relabel in between (each key in the part with its labels; usage under
/// labels of no part, metered before an earlier cut but reported after it was sealed, goes in
/// the first part after the series' last record). A part with no usage of a series is joined
/// to the next one. Only the resource's first part with usage becomes records, one per key,
/// ending at that part's end: the later parts wait, unsealed, for the seal after the
/// acknowledgement, so one seal cuts at most one record per series and records of one resource
/// arrive in order. (1.2.3) A record of an app or a job in the last part ends where its usage
/// was measured rather than at this entry: at the latest `settled_ms` among the machines whose
/// rows brought usage into it ([`settled_through`]), at most this entry; the workers settle on
/// the boundaries of `every` and the leader seals just after one, so a record holds the usage
/// of its own window, and a seal that comes late distorts nothing. Then the trim.
pub(crate) fn seal(ctx: &Ctx<'_>, batch_records: u32) -> Response {
    let Some(w) = webhook(ctx.c)? else {
        return Ok(Outcome::Done);
    };
    // Machines' capacity up to this entry, so their records end exactly here.
    meter_sandboxes(ctx, None)?;
    meter_machines(ctx)?;
    let (series, mut next_seq) = ensure_series(ctx.c)?;
    let cluster_id = db::settings(ctx.c)?
        .map(|s| s.id.to_string())
        .unwrap_or_default();
    // Per resource: where its last record ended, and whether one of its keys is undelivered.
    // Per series ([`series_of`]): where its own last record ended.
    let mut resources: HashMap<Resource, (Millis, bool)> = HashMap::new();
    let mut series_through: HashMap<Key, Millis> = HashMap::new();
    {
        let mut st = ctx.c.prepare_cached(
            "SELECT kind, resource_id, labels, machine_labels, through, busy_seq IS NOT NULL
             FROM usage_key",
        )?;
        let it = st.query_map([], |r| {
            Ok((
                (r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?),
                r.get::<_, i64>(4)?,
                r.get::<_, bool>(5)?,
            ))
        })?;
        for row in it {
            let (key, at, busy): (Key, Millis, bool) = row?;
            let e = resources
                .entry((key.0.clone(), key.1.clone()))
                .or_insert((at, false));
            e.0 = e.0.max(at);
            e.1 |= busy;
            let s = series_through.entry(series_of(&key)?).or_insert(at);
            *s = (*s).max(at);
        }
    }
    // Unsealed usage per key: the dirty rows of resources not in an undelivered batch, and
    // (workers' rows) the latest time through which a machine that brought some of it has
    // settled ([`measured_through`]).
    let mut pending: BTreeMap<Key, (UsageQuantities, Vec<(i64, UsageQuantities)>, Option<Millis>)> =
        BTreeMap::new();
    let mut settled: HashMap<String, Option<Millis>> = HashMap::new();
    {
        static SQL: OnceLock<String> = OnceLock::new();
        let sql = SQL.get_or_init(|| {
            format!(
                "SELECT rowid, kind, resource_id, labels, machine_labels, sealed, machine_id, {}
                 FROM usage_days WHERE dirty = 1 ORDER BY rowid",
                USAGE_COLUMNS.join(", ")
            )
        });
        let mut st = ctx.c.prepare_cached(sql)?;
        let mut rows = st.query([])?;
        while let Some(r) = rows.next()? {
            let key: Key = (r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?);
            if resources
                .get(&(key.0.clone(), key.1.clone()))
                .is_some_and(|(_, busy)| *busy)
            {
                continue;
            }
            let sealed = sealed_of(&r.get::<_, String>(5)?);
            let machine: String = r.get(6)?;
            let mut cols = [0; USAGE_COLUMN_COUNT];
            for (i, v) in cols.iter_mut().enumerate() {
                *v = db::u(r.get::<_, i64>(7 + i)?);
            }
            let e = pending
                .entry(key.clone())
                .or_insert_with(|| ([0; USAGE_COLUMN_COUNT], Vec::new(), None));
            let mut new = false;
            for i in 0..USAGE_COLUMN_COUNT {
                let d = cols[i].saturating_sub(sealed[i]);
                new |= d > 0;
                e.0[i] = e.0[i].saturating_add(d);
            }
            e.1.push((r.get(0)?, cols));
            if new && measured_kind(&key.0) {
                if !settled.contains_key(&machine) {
                    let at = settled_through(ctx.c, &machine)?;
                    settled.insert(machine.clone(), at);
                }
                if let Some(at) = settled[&machine] {
                    e.2 = Some(e.2.map_or(at, |m: Millis| m.max(at)));
                }
            }
        }
    }
    // A resource with no record yet starts at the boundary of `every` the last seal served (its
    // machines' reports up to it were in by then), else at the deploy.
    let first_start = match w.sealed_at {
        Some(s) => {
            let every = w.every_ms.max(1);
            (s.div_euclid(every) * every).max(w.since)
        }
        None => w.since,
    }
    .min(ctx.at);
    // The keys with unsealed usage, by resource; rows of keys whose usage is all zero are clean.
    type Rows = Vec<(i64, UsageQuantities)>;
    type Measured = Option<Millis>;
    let mut by_resource: BTreeMap<Resource, Vec<(Key, UsageQuantities, Rows, Measured)>> =
        BTreeMap::new();
    for (key, (usage, rows, measured)) in pending {
        if usage.iter().all(|v| *v == 0) {
            for (rowid, _) in rows {
                ctx.c
                    .prepare_cached("UPDATE usage_days SET dirty = 0 WHERE rowid = ?1")?
                    .execute([rowid])?;
            }
            continue;
        }
        by_resource
            .entry((key.0.clone(), key.1.clone()))
            .or_default()
            .push((key, usage, rows, measured));
    }
    let held = if by_resource.is_empty() {
        HashMap::new()
    } else {
        held_now(ctx.c)?
    };
    let mut records = Vec::new();
    // By the key as the record spells it (labels re-encoded): the key the record is stored
    // under, every stored key whose usage it carries, and their rows.
    type Parts = (Key, Vec<Key>, Rows);
    let mut parts_of: HashMap<Key, Parts> = HashMap::new();
    for (resource, keys) in by_resource {
        // A series starts where its own last record ended: a series whose usage was late (its
        // machine's report came after a seal that cut the resource's other series) does not
        // skip the window it missed. A series with no record yet (the resource's first, or one
        // on machine labels it did not run under before) starts where the resource's last
        // record ended, or at the last seal for a resource with no record yet.
        let default_start = resources
            .get(&resource)
            .map_or(first_start, |(at, _)| *at)
            .min(ctx.at);
        let mut keys_from: Vec<(Key, Millis, UsageQuantities, Rows, Measured)> = Vec::new();
        for (key, usage, rows, measured) in keys {
            let from = series_through
                .get(&series_of(&key)?)
                .copied()
                .unwrap_or(default_start)
                .min(ctx.at);
            // An empty window (no entry time has passed since the series' last record): the
            // usage waits for the next seal.
            if from < ctx.at {
                keys_from.push((key, from, usage, rows, measured));
            }
        }
        let Some(lo) = keys_from.iter().map(|(_, from, ..)| *from).min() else {
            continue;
        };
        let Some(intervals) = label_intervals(ctx.c, &resource, lo, ctx.at)? else {
            // A relabel is too recent: wait for what was metered under the old labels.
            continue;
        };
        // Per part: record key -> (start, usage, stored keys, rows, measured through).
        type Part = BTreeMap<Key, (Millis, UsageQuantities, Vec<Key>, Rows, Measured)>;
        let mut per: Vec<Part> = vec![BTreeMap::new(); intervals.len()];
        for (key, from, usage, rows, measured) in keys_from {
            let tag = tag_of(&key)?;
            // Only the parts after the series' last record: its usage is in none before.
            let open = intervals
                .iter()
                .position(|(_, to, _)| *to > from)
                .unwrap_or(intervals.len() - 1);
            let found = intervals[open..]
                .iter()
                .rposition(|(_, _, t)| t.as_ref().is_none_or(|t| *t == tag))
                .map(|i| open + i);
            let (i, record_key) = match (found, &intervals[open].2) {
                (Some(i), _) => (i, key.clone()),
                // Labels of no open part (only when the resource was relabeled): those of the
                // first open part.
                (None, Some(first)) => (
                    intervals[open..]
                        .iter()
                        .rposition(|(_, _, t)| t.as_ref() == Some(first))
                        .map_or(open, |i| open + i),
                    with_tag(&key, first),
                ),
                (None, None) => (open, key.clone()),
            };
            // The record key is of the same series as the stored key: the same start.
            let e = per[i]
                .entry(record_key)
                .or_insert_with(|| (from, [0; USAGE_COLUMN_COUNT], Vec::new(), Vec::new(), None));
            e.0 = e.0.min(from);
            add_q(&mut e.1, &usage);
            e.2.push(key);
            e.3.extend(rows);
            if let Some(m) = measured {
                e.4 = Some(e.4.map_or(m, |x: Millis| x.max(m)));
            }
        }
        // One record per key of the first part that has usage, from where its series' last
        // record ended (a part without usage of the series is joined to the next one that has
        // some) to the part's end. The parts after it stay unsealed: the resource is busy until
        // this batch is acknowledged, and the seal after that starts the next records of these
        // series at this part's end. So one seal cuts at most one record per series, and a
        // record of a resource is never sealed while an earlier one is undelivered: records of
        // one resource arrive in order, whatever batches they fall in and in whatever order
        // parallel deliveries land.
        let Some(first) = per.iter().position(|part| !part.is_empty()) else {
            continue;
        };
        let (part_from, to, _) = intervals[first];
        let last = first + 1 == intervals.len();
        for (key, (start, usage, stored, rows, measured)) in std::mem::take(&mut per[first]) {
            // A part that ends at a relabel ends its records there. The last part ends at this
            // entry for apply's own rows (machines, volumes); a record of an app or a job ends
            // where its usage was measured: the latest time through which a machine whose
            // report brought some of it had settled, never after this entry. When that is not
            // after the record's start (or the relabel the part starts at), the usage was
            // counted before the window it would open: it waits for a later report of its
            // machines and joins that record.
            let end = match measured {
                Some(m) if last && measured_kind(&key.0) => m.min(to),
                _ => to,
            };
            if end <= start || (first > 0 && end <= part_from) {
                tracing::debug!(
                    kind = %key.0, resource = %key.1, start, measured = end,
                    "usage settled no later than the series' last record: it waits"
                );
                continue;
            }
            tracing::debug!(
                kind = %key.0, resource = %key.1, labels = %key.2,
                machine_labels = %key.3, start, end, seal = ctx.at,
                pod_ms = USAGE_COLUMNS
                    .iter()
                    .position(|c| *c == "pod_ms")
                    .map_or(0, |i| usage[i]),
                "usage record"
            );
            records.push(Record {
                kind: key.0.clone(),
                resource_id: key.1.clone(),
                labels: labels_of(&key.2),
                machine_labels: labels_of(&key.3),
                start,
                end,
                usage,
                held: held.get(&key).copied().unwrap_or_default(),
            });
            let spelled: Key = (
                key.0.clone(),
                key.1.clone(),
                labels_json(&labels_of(&key.2))?,
                labels_json(&labels_of(&key.3))?,
            );
            let e = parts_of
                .entry(spelled)
                .or_insert_with(|| (key, Vec::new(), Vec::new()));
            e.1.extend(stored);
            e.2.extend(rows);
        }
    }
    let batch_records = usize::try_from(batch_records).unwrap_or(usize::MAX);
    for (split, recs) in seal::batches(records, w.split_by.as_deref(), batch_records) {
        let seq = next_seq;
        next_seq += 1;
        let id = seal::batch_id(&cluster_id, series, seq);
        let body = seal::body(&id, &cluster_id, split.as_deref(), &recs);
        ctx.c.execute(
            "INSERT INTO usage_outbox (seq, split, body, sealed_at) VALUES (?1, ?2, ?3, ?4)",
            params![db::i(seq), split, body, ctx.at],
        )?;
        for r in &recs {
            let spelled: Key = (
                r.kind.clone(),
                r.resource_id.clone(),
                labels_json(&r.labels)?,
                labels_json(&r.machine_labels)?,
            );
            let Some((key, stored, rows)) = parts_of.remove(&spelled) else {
                continue;
            };
            for (rowid, cols) in rows {
                ctx.c
                    .prepare_cached(
                        "UPDATE usage_days SET sealed = ?2, dirty = 0 WHERE rowid = ?1",
                    )?
                    .execute(params![rowid, sealed_json(&cols)?])?;
            }
            // Every key of the record ends where the record does (the next record of its
            // series starts there), and is busy until this batch is acknowledged.
            let through = r.end;
            for k in std::iter::once(&key).chain(stored.iter()) {
                ctx.c
                    .prepare_cached(
                        "INSERT INTO usage_key (kind, resource_id, labels, machine_labels, through, busy_seq)
                         VALUES (?1, ?2, ?3, ?4, ?5, ?6)
                         ON CONFLICT(kind, resource_id, labels, machine_labels) DO UPDATE SET
                           through = excluded.through, busy_seq = excluded.busy_seq",
                    )?
                    .execute(params![k.0, k.1, k.2, k.3, through, db::i(seq)])?;
            }
        }
    }
    ctx.c.execute(
        "UPDATE usage_series SET next_seq = ?1 WHERE id = 1",
        [db::i(next_seq)],
    )?;
    ctx.c.execute(
        "UPDATE usage_webhook SET sealed_at = ?1 WHERE id = 1",
        [ctx.at],
    )?;
    trim(ctx)?;
    Ok(Outcome::Done)
}

/// Deletes what no batch needs again: a `usage_days` row that is sealed, whose key is not in
/// an undelivered batch, and whose day is over on its machine (its machine committed a settle
/// after the day ended, or was removed and filled; apply's own volume rows once this entry is
/// past the day); and a key with no row, not in a batch, whose resource is gone.
fn trim(ctx: &Ctx<'_>) -> Result<()> {
    ctx.c.prepare_cached(
        "DELETE FROM usage_days WHERE dirty = 0
           AND NOT EXISTS (SELECT 1 FROM usage_key k WHERE k.kind = usage_days.kind
                 AND k.resource_id = usage_days.resource_id AND k.labels = usage_days.labels
                 AND k.machine_labels = usage_days.machine_labels AND k.busy_seq IS NOT NULL)
           AND (
             ((kind = 'volume' OR machine_id = '')
                AND CAST(strftime('%s', day) AS INTEGER) * 1000 + 86400000 <= ?1)
             OR (kind != 'volume' AND machine_id != ''
                AND machine_id NOT IN (SELECT id FROM machine)
                AND NOT EXISTS (SELECT 1 FROM usage_meter m WHERE m.machine = usage_days.machine_id))
             OR (kind != 'volume' AND COALESCE((SELECT r.settled_ms FROM usage_report r
                   WHERE r.machine = usage_days.machine_id), 0)
                 >= CAST(strftime('%s', day) AS INTEGER) * 1000 + 86400000)
           )",
    )?
    .execute([ctx.at])?;
    ctx.c
        .prepare_cached(
            "DELETE FROM usage_key WHERE busy_seq IS NULL
           AND NOT EXISTS (SELECT 1 FROM usage_days d WHERE d.kind = usage_key.kind
                 AND d.resource_id = usage_key.resource_id AND d.labels = usage_key.labels
                 AND d.machine_labels = usage_key.machine_labels)
           AND CASE kind
             WHEN 'app' THEN resource_id NOT IN (SELECT app FROM app_decl)
             WHEN 'cron' THEN resource_id NOT IN (SELECT id FROM decl WHERE kind = 'cron')
             WHEN 'machine' THEN resource_id NOT IN (SELECT id FROM machine)
             WHEN 'volume' THEN resource_id NOT IN (SELECT app || '/' || name FROM provisioned_volume)
               AND resource_id NOT IN (SELECT scope || '/' || volume FROM volume_home)
             ELSE 1 END",
        )?
        .execute([])?;
    // (1.2.3) A key of labels a series no longer uses (a relabel): a later key of the same
    // series ([`series_of`]) holds where the series' last record ends. The last key of a
    // series stays while its resource does, so a series that pauses resumes where it ended.
    ctx.c
        .prepare_cached(
            "DELETE FROM usage_key WHERE busy_seq IS NULL
           AND NOT EXISTS (SELECT 1 FROM usage_days d WHERE d.kind = usage_key.kind
                 AND d.resource_id = usage_key.resource_id AND d.labels = usage_key.labels
                 AND d.machine_labels = usage_key.machine_labels)
           AND through < (SELECT MAX(k.through) FROM usage_key k
                 WHERE k.kind = usage_key.kind AND k.resource_id = usage_key.resource_id
                   AND CASE WHEN k.kind = 'machine' THEN k.labels = usage_key.labels
                            ELSE k.machine_labels = usage_key.machine_labels END)",
        )?
        .execute([])?;
    trim_labels(ctx.c)
}

/// (1.2.3) Keeps of each label history what the next records need: the labels in force where
/// the earliest of its resources' last records ends, or where the earliest last record of a
/// series that still has rows ends (a series whose usage came late starts before its
/// resource's last record, [`seal`]), and every change after; none once its resource is gone
/// and has no key left. A series with no row left has nothing that could be metered under
/// earlier labels: it does not hold the history.
fn trim_labels(c: &Connection) -> Result<()> {
    let histories: Vec<Resource> = {
        let mut st = c.prepare_cached("SELECT DISTINCT kind, resource_id FROM usage_labels")?;
        let it = st.query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?;
        it.collect::<rusqlite::Result<_>>()?
    };
    for (kind, resource) in histories {
        // The resources whose records follow this history: the app or cron or machine itself
        // and, for an app, its volumes (`<app>/<name>`).
        let (keys, through): (i64, Option<Millis>) = c
            .prepare_cached(
                "SELECT COUNT(*), MIN(t) FROM (SELECT MAX(through) AS t FROM usage_key
                   WHERE (kind = ?1 AND resource_id = ?2)
                      OR (?1 = 'app' AND kind = 'volume'
                          AND substr(resource_id, 1, length(?2) + 1) = ?2 || '/')
                   GROUP BY kind, resource_id)",
            )?
            .query_row(params![kind, resource], |r| Ok((r.get(0)?, r.get(1)?)))?;
        if keys == 0 {
            let gone: bool = c
                .prepare_cached(
                    "SELECT CASE ?1
                       WHEN 'app' THEN ?2 NOT IN (SELECT app FROM app_decl)
                       WHEN 'cron' THEN ?2 NOT IN (SELECT id FROM decl WHERE kind = 'cron')
                       WHEN 'machine' THEN ?2 NOT IN (SELECT id FROM machine)
                       ELSE 1 END",
                )?
                .query_row(params![kind, resource], |r| r.get(0))?;
            if gone {
                c.prepare_cached("DELETE FROM usage_labels WHERE kind = ?1 AND resource_id = ?2")?
                    .execute(params![kind, resource])?;
            }
            continue;
        }
        let Some(through) = through else {
            continue;
        };
        let series: Option<Millis> = c
            .prepare_cached(
                "SELECT MIN(t) FROM (SELECT MAX(k.through) AS t FROM usage_key k
                   WHERE ((k.kind = ?1 AND k.resource_id = ?2)
                      OR (?1 = 'app' AND k.kind = 'volume'
                          AND substr(k.resource_id, 1, length(?2) + 1) = ?2 || '/'))
                     AND EXISTS (SELECT 1 FROM usage_days d WHERE d.kind = k.kind
                           AND d.resource_id = k.resource_id
                           AND CASE WHEN k.kind = 'machine' THEN d.labels = k.labels
                                    ELSE d.machine_labels = k.machine_labels END)
                   GROUP BY k.kind, k.resource_id,
                     CASE WHEN k.kind = 'machine' THEN k.labels ELSE k.machine_labels END)",
            )?
            .query_row(params![kind, resource], |r| r.get(0))?;
        let through = series.map_or(through, |s| s.min(through));
        c.prepare_cached(
            "DELETE FROM usage_labels WHERE kind = ?1 AND resource_id = ?2
               AND at < (SELECT MAX(at) FROM usage_labels
                         WHERE kind = ?1 AND resource_id = ?2 AND at <= ?3)",
        )?
        .execute(params![kind, resource, through])?;
    }
    Ok(())
}

/// `AckUsage`: the receiver acknowledged batches `seqs` (any 2xx). They leave the outbox and
/// their keys are free for a new record. The first acknowledgement after
/// `usage.delivery_failing` announces `usage.delivery_recovered`. `set_error` replaces
/// `last_error`; `failing` announces `usage.delivery_failing` once (until the next
/// acknowledgement).
pub(crate) fn ack(
    ctx: &Ctx<'_>,
    seqs: &[u64],
    set_error: bool,
    last_error: Option<&str>,
    failing: Option<&UsageFailing>,
) -> Response {
    let Some(w) = webhook(ctx.c)? else {
        return Ok(Outcome::Done);
    };
    let mut acked = 0usize;
    for seq in seqs {
        let n = ctx
            .c
            .prepare_cached("DELETE FROM usage_outbox WHERE seq = ?1")?
            .execute([db::i(*seq)])?;
        if n > 0 {
            acked += n;
            ctx.c
                .prepare_cached("UPDATE usage_key SET busy_seq = NULL WHERE busy_seq = ?1")?
                .execute([db::i(*seq)])?;
        }
    }
    let mut failing_since = w.failing_since;
    if acked > 0 {
        // The acknowledged keys are free until the next seal: the rows of theirs that are
        // sealed and whose day is over on their machine go now. At the end of a seal they
        // would not: a resource with newer usage is busy again by then, and its rows of an
        // earlier day would stay for as long as it runs.
        trim(ctx)?;
        ctx.c.execute(
            "UPDATE usage_webhook SET last_ack_at = ?1 WHERE id = 1",
            [ctx.at],
        )?;
        if failing_since.take().is_some() {
            ctx.c.execute(
                "UPDATE usage_webhook SET failing_since = NULL WHERE id = 1",
                [],
            )?;
            ctx.event(event_type::USAGE_DELIVERY_RECOVERED, serde_json::json!({}))?;
        }
    }
    if set_error {
        ctx.c.execute(
            "UPDATE usage_webhook SET last_error = ?1 WHERE id = 1",
            [last_error],
        )?;
    }
    if let Some(f) = failing
        && failing_since.is_none()
    {
        let waiting: bool =
            ctx.c
                .query_row("SELECT EXISTS (SELECT 1 FROM usage_outbox)", [], |r| {
                    r.get(0)
                })?;
        if waiting {
            ctx.c.execute(
                "UPDATE usage_webhook SET failing_since = ?1 WHERE id = 1",
                [f.since],
            )?;
            ctx.event(
                event_type::USAGE_DELIVERY_FAILING,
                serde_json::json!({"batch": f.batch, "since": f.since, "error": f.error}),
            )?;
        }
    }
    Ok(Outcome::Done)
}

/// One undelivered batch, without its bytes.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct OutboxEntry {
    pub seq: u64,
    /// The batch id (`<cluster_id>.<series>.<seq>`).
    pub id: String,
    pub sealed_at: Millis,
}

/// The outbox in sealing order.
pub(crate) fn outbox(c: &Connection) -> Result<Vec<OutboxEntry>> {
    let cluster_id = db::settings(c)?
        .map(|s| s.id.to_string())
        .unwrap_or_default();
    let series: i64 = c
        .query_row("SELECT series FROM usage_series WHERE id = 1", [], |r| {
            r.get(0)
        })
        .optional()?
        .unwrap_or(1);
    let mut st = c.prepare_cached("SELECT seq, sealed_at FROM usage_outbox ORDER BY seq")?;
    let rows = st.query_map([], |r| Ok((db::u(r.get(0)?), r.get(1)?)))?;
    let mut out = Vec::new();
    for row in rows {
        let (seq, sealed_at) = row?;
        out.push(OutboxEntry {
            seq,
            id: seal::batch_id(&cluster_id, db::u(series), seq),
            sealed_at,
        });
    }
    Ok(out)
}

/// The exact bytes of undelivered batch `seq` (`None` once acknowledged or discarded).
pub(crate) fn outbox_body(c: &Connection, seq: u64) -> Result<Option<Vec<u8>>> {
    Ok(
        c.prepare_cached("SELECT body FROM usage_outbox WHERE seq = ?1")?
            .query_row([db::i(seq)], |r| r.get(0))
            .optional()?,
    )
}

/// `(undelivered, oldest_undelivered)` for `GET /v3/usage-webhook`.
pub(crate) fn outbox_summary(c: &Connection) -> Result<(u64, Option<Millis>)> {
    Ok(c.query_row(
        "SELECT COUNT(*), MIN(sealed_at) FROM usage_outbox",
        [],
        |r| Ok((db::u(r.get(0)?), r.get(1)?)),
    )?)
}

/// (1.2.3) Restore: the backup's usage rows and outbox are discarded and the batch id series
/// grows by one, so no batch id of the backup's timeline is sent again with other content;
/// metering for delivery starts again at `now`.
pub(crate) fn reset_for_restore(c: &Connection, now: Millis) -> Result<()> {
    c.execute_batch(
        "DELETE FROM usage_days; DELETE FROM usage_key; DELETE FROM usage_outbox;
         DELETE FROM usage_labels;",
    )?;
    c.execute(
        "INSERT INTO usage_series (id, series, next_seq) VALUES (1, 2, 1)
         ON CONFLICT(id) DO UPDATE SET series = series + 1",
        [],
    )?;
    c.execute(
        "UPDATE usage_webhook SET since = ?1, sealed_at = NULL, last_error = NULL,
           last_ack_at = NULL, failing_since = NULL WHERE id = 1",
        [now],
    )?;
    c.execute("UPDATE usage_volume SET at = MAX(at, ?1)", [now])?;
    c.execute("UPDATE usage_machine SET at = MAX(at, ?1)", [now])?;
    Ok(())
}

/// (1.2.3) A deploy of the `UsageWebhook` where there was none: metering for delivery starts
/// at this entry (`at`), from empty. Every resource that holds something now (the keys of
/// [`held_now`]: placed pods of apps and crons, their machines, charged volumes) gets a key
/// whose last record ends at `at`, so its first record starts at the deploy, where its
/// machines start metering it, even when the first seals come before its machines' first
/// reports. A resource that appears later has no key: its first record starts at the seal
/// before it, or at the deploy when there was none ([`seal`]).
pub(crate) fn start_metering(c: &Connection, at: Millis) -> Result<()> {
    c.execute_batch(
        "DELETE FROM usage_days; DELETE FROM usage_key; DELETE FROM usage_outbox;
         DELETE FROM usage_labels;",
    )?;
    ensure_series(c)?;
    let mut running: Vec<Key> = held_now(c)?.into_keys().collect();
    running.sort();
    for k in running {
        c.prepare_cached(
            "INSERT OR IGNORE INTO usage_key (kind, resource_id, labels, machine_labels, through, busy_seq)
             VALUES (?1, ?2, ?3, ?4, ?5, NULL)",
        )?
        .execute(params![k.0, k.1, k.2, k.3, at])?;
    }
    Ok(())
}

/// (1.2.3) `DELETE /v3/usage-webhook`: undelivered batches and everything not yet sealed are
/// discarded; nothing is metered for delivery until the next deploy.
pub(crate) fn stop_metering(c: &Connection) -> Result<()> {
    c.execute_batch(
        "DELETE FROM usage_days; DELETE FROM usage_key; DELETE FROM usage_outbox;
         DELETE FROM usage_labels; DELETE FROM usage_webhook;",
    )?;
    Ok(())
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

/// The machines with a committed stop that no committed report of theirs carries yet.
pub(crate) fn machines_with_stops(c: &Connection) -> Result<BTreeSet<MachineId>> {
    let mut st =
        c.prepare_cached("SELECT DISTINCT machine FROM usage_meter WHERE stop_ms IS NOT NULL")?;
    let rows = st.query_map([], |r| r.get::<_, String>(0))?;
    let mut out = BTreeSet::new();
    for m in rows {
        out.extend(m?.parse::<MachineId>().ok());
    }
    Ok(out)
}

/// Whether a `RecordUsage` without reports still has work: a volume to meter or a removed
/// machine to fill.
pub(crate) fn leader_work(c: &Connection) -> Result<bool> {
    let volumes: bool = c.query_row(
        "SELECT EXISTS (SELECT 1 FROM provisioned_volume) OR EXISTS (SELECT 1 FROM volume_home)",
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
    let mut sum: UsageQuantities = [0; USAGE_COLUMN_COUNT];
    let mut all_closed = true;
    let mut any = false;
    for row in rows {
        let (totals, closed) = row?;
        let t: UsageRow = serde_json::from_str(&totals).unwrap_or_default();
        any = true;
        all_closed &= closed;
        add_q(&mut sum, &t.quantities());
    }
    let mut out = UsageRow::default();
    out.set_quantities(sum);
    Ok(any.then_some((out, all_closed)))
}

fn add_q(to: &mut UsageQuantities, q: &UsageQuantities) {
    for (a, b) in to.iter_mut().zip(q) {
        *a = a.saturating_add(*b);
    }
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
        // (1.2.3) Rows are kept only while a `UsageWebhook` meters.
        c.execute(
            "INSERT INTO usage_webhook (id, url, secret, every_ms, since)
             VALUES (1, 'https://usage.invalid/', 'key', 60000, 0)",
            [],
        )
        .unwrap();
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
