//! Owner: A. Row helpers shared by `apply` (inside its transaction) and [`super::StateReader`].
//! Every function takes a `&Connection` so it works on a transaction or a plain connection.

use super::{ResourceRow, SecretRow, TokenRow};
use crate::error::{Error, Result};
use crate::types::*;
use rusqlite::{Connection, OptionalExtension, Row, params};
use std::net::Ipv4Addr;

pub(crate) fn i(v: u64) -> i64 {
    i64::try_from(v).unwrap_or(i64::MAX)
}
pub(crate) fn u(v: i64) -> u64 {
    u64::try_from(v).unwrap_or(0)
}

/// `state_meta` counters.
pub(crate) fn meta_get(c: &Connection, key: &str) -> Result<i64> {
    Ok(
        c.query_row("SELECT value FROM state_meta WHERE key = ?1", [key], |r| {
            r.get(0)
        })
        .optional()?
        .unwrap_or(0),
    )
}
pub(crate) fn meta_set(c: &Connection, key: &str, value: i64) -> Result<()> {
    c.execute(
        "INSERT INTO state_meta (key, value) VALUES (?1, ?2)
         ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        params![key, value],
    )?;
    Ok(())
}

pub(crate) const SCOPED_ROLE_PROTOCOL: &str = "scoped_role_protocol";

pub(crate) fn scoped_roles_active(c: &Connection) -> Result<bool> {
    Ok(meta_get(c, SCOPED_ROLE_PROTOCOL)? == 1)
}

pub(crate) fn scoped_role_epoch(c: &Connection, name: &str, version: u64) -> Result<Option<i64>> {
    let active_version = meta_get(c, &format!("scoped_role_version:{name}"))?;
    let epoch = meta_get(c, &format!("scoped_role_epoch:{name}"))?;
    Ok((epoch > 0 && active_version == i(version)).then_some(epoch))
}

pub(crate) fn track_role_version(
    c: &Connection,
    name: &str,
    previous: Option<u64>,
    version: u64,
) -> Result<i64> {
    let epoch = match previous {
        Some(previous) => scoped_role_epoch(c, name, previous)?.unwrap_or(i(version)),
        None => i(version),
    };
    meta_set(c, &format!("scoped_role_epoch:{name}"), epoch)?;
    meta_set(c, &format!("scoped_role_version:{name}"), i(version))?;
    Ok(epoch)
}

pub(crate) fn untrack_role(c: &Connection, name: &str) -> Result<()> {
    c.execute(
        "DELETE FROM state_meta WHERE key IN (?1, ?2)",
        params![
            format!("scoped_role_epoch:{name}"),
            format!("scoped_role_version:{name}")
        ],
    )?;
    Ok(())
}

pub(crate) fn role_token_key(id: &TokenId) -> String {
    format!("scoped_role_token:{}", id.0)
}

pub(super) fn kind_from_str(s: &str) -> Result<Kind> {
    serde_json::from_value(serde_json::Value::String(s.to_string()))
        .map_err(|_| Error::internal(format!("bad kind {s:?} in state.db")))
}

type ResourceRaw = (String, String, String, String, i64, i64);

pub(crate) fn resource_from_row(r: &Row<'_>) -> rusqlite::Result<ResourceRaw> {
    Ok((
        r.get(0)?,
        r.get(1)?,
        r.get(2)?,
        r.get(3)?,
        r.get(4)?,
        r.get(5)?,
    ))
}

pub(crate) fn to_resource(raw: ResourceRaw) -> Result<ResourceRow> {
    let (kind, app, name, spec, generation, version) = raw;
    Ok(ResourceRow {
        kind: kind_from_str(&kind)?,
        app: if app.is_empty() { None } else { Some(app) },
        name,
        spec: serde_json::from_str(&spec)
            .map_err(|e| Error::internal(format!("bad resource spec in state.db: {e}")))?,
        generation: u(generation),
        version: u(version),
    })
}

pub(crate) const RESOURCE_COLS: &str = "kind, app, name, spec, generation, version";

pub(crate) fn get_resource(
    c: &Connection,
    kind: Kind,
    app: &str,
    name: &str,
) -> Result<Option<ResourceRow>> {
    let raw = c
        .query_row(
            &format!(
                "SELECT {RESOURCE_COLS} FROM resource WHERE kind = ?1 AND app = ?2 AND name = ?3"
            ),
            params![kind.as_str(), app, name],
            resource_from_row,
        )
        .optional()?;
    raw.map(to_resource).transpose()
}

/// Every row of `kind` (all apps), ordered by app and name.
pub(crate) fn list_kind(c: &Connection, kind: Kind) -> Result<Vec<ResourceRow>> {
    let mut st = c.prepare_cached(&format!(
        "SELECT {RESOURCE_COLS} FROM resource WHERE kind = ?1 ORDER BY app, name"
    ))?;
    let rows = st.query_map([kind.as_str()], resource_from_row)?;
    let mut out = Vec::new();
    for r in rows {
        out.push(to_resource(r?)?);
    }
    Ok(out)
}

/// (app, generation, spec) of every row of `kind`, or of the row `(app, name)`, ordered by app
/// and name.
pub(super) fn specs<T: serde::de::DeserializeOwned>(
    c: &Connection,
    kind: Kind,
    one: Option<(&str, &str)>,
) -> Result<Vec<(String, u64, T)>> {
    let which = one.map_or("", |_| "AND app = ?2 AND name = ?3");
    let mut st = c.prepare_cached(&format!(
        "SELECT app, generation, spec FROM resource WHERE kind = ?1 {which} ORDER BY app, name"
    ))?;
    let mut rows = match one {
        Some((app, name)) => st.query(params![kind.as_str(), app, name])?,
        None => st.query([kind.as_str()])?,
    };
    let mut out = Vec::new();
    while let Some(r) = rows.next()? {
        let spec = serde_json::from_str(r.get_ref(2)?.as_str().map_err(Error::internal)?)
            .map_err(|e| Error::internal(format!("bad stored {} spec: {e}", kind.as_str())))?;
        out.push((r.get(0)?, u(r.get(1)?), spec));
    }
    Ok(out)
}

pub(crate) fn list_kind_app(c: &Connection, kind: Kind, app: &str) -> Result<Vec<ResourceRow>> {
    let mut st = c.prepare_cached(&format!(
        "SELECT {RESOURCE_COLS} FROM resource WHERE kind = ?1 AND app = ?2 ORDER BY name"
    ))?;
    let rows = st.query_map(params![kind.as_str(), app], resource_from_row)?;
    let mut out = Vec::new();
    for r in rows {
        out.push(to_resource(r?)?);
    }
    Ok(out)
}

pub(crate) fn write_resource(
    c: &Connection,
    kind: Kind,
    app: &str,
    name: &str,
    spec: &serde_json::Value,
    generation: u64,
) -> Result<()> {
    let text = spec.to_string();
    let old: Option<(String, i64)> = c
        .query_row(
            "SELECT spec, generation FROM resource WHERE kind = ?1 AND app = ?2 AND name = ?3",
            params![kind.as_str(), app, name],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .optional()?;
    // A write that changes nothing is no change: the version stays.
    if old.is_some_and(|(s, g)| s == text && g == i(generation)) {
        return Ok(());
    }
    // Rule "Imperative changes": every committed change of a row (spec, generation, a scale,
    // a pause) takes the next value of one cluster-wide counter as the row's `version`. It
    // never goes backwards and is never reused, even by a row deleted and created again, so
    // an `If-Match` read before any change, including a scale, is rejected after it.
    let version = next_resource_version(c)?;
    c.execute(
        "INSERT INTO resource (kind, app, name, spec, generation, version)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6)
         ON CONFLICT(kind, app, name) DO UPDATE SET spec = excluded.spec,
         generation = excluded.generation, version = excluded.version",
        params![kind.as_str(), app, name, text, i(generation), version],
    )?;
    Ok(())
}

pub(crate) fn next_resource_version(c: &Connection) -> Result<i64> {
    let version = meta_get(c, "resource_version")?
        .checked_add(1)
        .ok_or_else(|| Error::internal("resource version exhausted"))?;
    meta_set(c, "resource_version", version)?;
    Ok(version)
}

/// The first and the end of the range of texts that hold the instances of `app`, or of every
/// app. `'/' + 1` is `'0'`, so the range is exact.
pub(super) fn instances_of(app: Option<&str>) -> [String; 2] {
    match app {
        Some(app) => [format!("{app}/"), format!("{app}0")],
        None => [String::new(), "\u{10ffff}".into()],
    }
}

/// G14: (instance, machine) of every `volume_home` row (of `app`), one per instance.
pub(super) fn volume_homes(
    c: &Connection,
    app: Option<&str>,
) -> Result<Vec<(InstanceId, MachineId)>> {
    let mut st = c.prepare_cached(
        "SELECT instance, MIN(machine) FROM volume_home
         WHERE instance >= ?1 AND instance < ?2 GROUP BY instance",
    )?;
    let rows = st.query_map(instances_of(app), |r| {
        Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?))
    })?;
    let mut out = Vec::new();
    for r in rows {
        let (i, m) = r?;
        let i = i
            .parse()
            .map_err(|_| Error::internal("bad instance in volume_home"))?;
        let m = m
            .parse()
            .map_err(|_| Error::internal("bad machine id in volume_home"))?;
        out.push((i, m));
    }
    out.sort_unstable();
    Ok(out)
}

/// G14: the instances with a `volume_home` row on `machine`: the slots whose local persistent
/// volume keeps its data there, which the scheduler places on that machine only.
pub(crate) fn volume_homes_on(
    c: &Connection,
    machine: MachineId,
) -> Result<std::collections::BTreeSet<InstanceId>> {
    let mut st =
        c.prepare_cached("SELECT DISTINCT instance FROM volume_home WHERE machine = ?1")?;
    let rows = st.query_map([machine.to_string()], |r| r.get::<_, String>(0))?;
    let mut out = std::collections::BTreeSet::new();
    for r in rows {
        out.insert(
            r?.parse()
                .map_err(|_| Error::internal("bad instance in volume_home"))?,
        );
    }
    Ok(out)
}

/// The highest generation a pod (app, pod) has ever had, kept after the pod is deleted so a
/// pod created again under the same name starts above it: a generation number is never used
/// twice, so a recreated pod never inherits the old digest or secret pins (G22).
pub(crate) fn pod_generation_mark(c: &Connection, app: &str, pod: &str) -> Result<u64> {
    Ok(u(meta_get(c, &format!("pod_generation/{app}/{pod}"))?))
}

pub(crate) fn raise_pod_generation_mark(
    c: &Connection,
    app: &str,
    pod: &str,
    generation: u64,
) -> Result<()> {
    if generation > pod_generation_mark(c, app, pod)? {
        meta_set(c, &format!("pod_generation/{app}/{pod}"), i(generation))?;
    }
    Ok(())
}

fn workload_delete_key(kind: Kind, app: &str, name: &str) -> String {
    format!("workload_deleted/{}/{app}/{name}", kind.as_str())
}

/// The last Raft index at which this name was retired, independent of later recreations.
pub(super) fn workload_deleted_at(
    c: &Connection,
    kind: Kind,
    app: &str,
    name: &str,
) -> Result<LogIndex> {
    Ok(u(meta_get(c, &workload_delete_key(kind, app, name))?))
}

pub(super) fn mark_workload_deleted(
    c: &Connection,
    kind: Kind,
    app: &str,
    name: &str,
    index: LogIndex,
) -> Result<()> {
    meta_set(c, &workload_delete_key(kind, app, name), i(index))
}

pub(super) fn retired_pod_generation(c: &Connection, app: &str, pod: &str) -> Result<u64> {
    Ok(u(meta_get(c, &format!("pod_retired/{app}/{pod}"))?))
}

pub(super) fn retire_pod_generation(
    c: &Connection,
    app: &str,
    pod: &str,
    generation: u64,
) -> Result<()> {
    meta_set(c, &format!("pod_retired/{app}/{pod}"), i(generation))
}

pub(super) fn pod_allocation_deleted(
    c: &Connection,
    instance: &InstanceId,
    generation: u64,
) -> Result<bool> {
    // A batch can delete, recreate and allocate again at the same Raft index.
    let retired = retired_pod_generation(c, &instance.app, &instance.pod)?;
    Ok(retired != 0 && generation <= retired)
}

/// Drops the `generation_digest` and `pinned_secret` rows of a pod that no allocation row
/// holds any more: every generation of a deleted pod, and the generations below the current
/// one of a live pod. A generation still held (a row still stopping) keeps its rows.
pub(crate) fn gc_generation_rows(c: &Connection, app: &str, pod: &str) -> Result<()> {
    let current: Option<i64> = c
        .query_row(
            "SELECT generation FROM resource WHERE kind = 'pod' AND app = ?1 AND name = ?2",
            params![app, pod],
            |r| r.get(0),
        )
        .optional()?;
    let held: std::collections::BTreeSet<u64> = allocs_with_prefix(c, &format!("{app}/{pod}/"))?
        .into_iter()
        .map(|a| a.generation)
        .collect();
    let gens: Vec<i64> = {
        let mut st = c.prepare_cached(
            "SELECT generation FROM generation_digest WHERE app = ?1 AND pod = ?2
             UNION SELECT generation FROM pinned_secret WHERE app = ?1 AND pod = ?2",
        )?;
        let rows = st.query_map(params![app, pod], |r| r.get(0))?;
        rows.collect::<rusqlite::Result<Vec<i64>>>()?
    };
    for g in gens {
        if held.contains(&u(g)) || current.is_some_and(|cur| g >= cur) {
            continue;
        }
        c.execute(
            "DELETE FROM generation_digest WHERE app = ?1 AND pod = ?2 AND generation = ?3",
            params![app, pod, g],
        )?;
        c.execute(
            "DELETE FROM pinned_secret WHERE app = ?1 AND pod = ?2 AND generation = ?3",
            params![app, pod, g],
        )?;
    }
    Ok(())
}

pub(crate) fn delete_resource_row(c: &Connection, kind: Kind, app: &str, name: &str) -> Result<()> {
    c.execute(
        "DELETE FROM resource WHERE kind = ?1 AND app = ?2 AND name = ?3",
        params![kind.as_str(), app, name],
    )?;
    Ok(())
}

pub(crate) fn typed<T: serde::de::DeserializeOwned>(row: &ResourceRow) -> Result<T> {
    serde_json::from_value(row.spec.clone())
        .map_err(|e| Error::internal(format!("bad stored {} spec: {e}", row.kind.as_str())))
}

pub(crate) fn get_typed<T: serde::de::DeserializeOwned>(
    c: &Connection,
    kind: Kind,
    app: &str,
    name: &str,
) -> Result<Option<(T, u64)>> {
    match get_resource(c, kind, app, name)? {
        Some(row) => Ok(Some((typed(&row)?, row.generation))),
        None => Ok(None),
    }
}

pub(crate) fn settings(c: &Connection) -> Result<Option<ClusterSettings>> {
    Ok(get_typed::<ClusterSettings>(c, Kind::Cluster, "", "cluster")?.map(|(s, _)| s))
}

pub(crate) fn current_revision(c: &Connection) -> Result<u64> {
    let v: Option<i64> = c.query_row("SELECT MAX(id) FROM revision", [], |r| r.get(0))?;
    Ok(v.map(u).unwrap_or(0))
}

// ───────────── machines ─────────────

pub(crate) const MACHINE_COLS: &str =
    "id, install_id, info, state, reachable, joined, token, block, changed_at";

type MachineRaw = (
    String,
    String,
    String,
    String,
    i64,
    i64,
    Option<String>,
    String,
    i64,
);

pub(crate) fn machine_from_row(r: &Row<'_>) -> rusqlite::Result<MachineRaw> {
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
    ))
}

pub(crate) fn state_str(s: OperationalState) -> &'static str {
    match s {
        OperationalState::Active => "active",
        OperationalState::Cordoned => "cordoned",
        OperationalState::Draining => "draining",
        OperationalState::Leaving => "leaving",
    }
}

fn state_parse(s: &str) -> Result<OperationalState> {
    Ok(match s {
        "active" => OperationalState::Active,
        "cordoned" => OperationalState::Cordoned,
        "draining" => OperationalState::Draining,
        "leaving" => OperationalState::Leaving,
        _ => return Err(Error::internal(format!("bad machine state {s:?}"))),
    })
}

pub(crate) fn to_machine(raw: MachineRaw) -> Result<MachineRecord> {
    let (id, install_id, info, state, reachable, joined, token, block, changed_at) = raw;
    Ok(MachineRecord {
        id: id
            .parse()
            .map_err(|_| Error::internal("bad machine id in state.db"))?,
        install_id: install_id
            .parse()
            .map_err(|_| Error::internal("bad install_id in state.db"))?,
        info: serde_json::from_str(&info)
            .map_err(|e| Error::internal(format!("bad machine info: {e}")))?,
        state: state_parse(&state)?,
        reachable: reachable != 0,
        joined: joined != 0,
        token: token.map(TokenId),
        block: block
            .parse()
            .map_err(|_| Error::internal("bad block in state.db"))?,
        changed_at: u(changed_at),
    })
}

pub(crate) fn get_machine(c: &Connection, id: MachineId) -> Result<Option<MachineRecord>> {
    let raw = c
        .query_row(
            &format!("SELECT {MACHINE_COLS} FROM machine WHERE id = ?1"),
            [id.to_string()],
            machine_from_row,
        )
        .optional()?;
    raw.map(to_machine).transpose()
}

pub(crate) fn machines_where(
    c: &Connection,
    clause: &str,
    p: &[&dyn rusqlite::ToSql],
) -> Result<Vec<MachineRecord>> {
    let mut st = c.prepare_cached(&format!("SELECT {MACHINE_COLS} FROM machine {clause}"))?;
    let rows = st.query_map(p, machine_from_row)?;
    let mut out = Vec::new();
    for r in rows {
        out.push(to_machine(r?)?);
    }
    Ok(out)
}

pub(crate) fn all_machines(c: &Connection) -> Result<Vec<MachineRecord>> {
    machines_where(c, "ORDER BY id", &[])
}

pub(crate) fn update_machine(c: &Connection, m: &MachineRecord, log_idx: LogIndex) -> Result<()> {
    c.execute(
        "UPDATE machine SET info = ?2, state = ?3, reachable = ?4, joined = ?5, changed_at = ?6
         WHERE id = ?1",
        params![
            m.id.to_string(),
            serde_json::to_string(&m.info)?,
            state_str(m.state),
            m.reachable as i64,
            m.joined as i64,
            i(log_idx)
        ],
    )?;
    Ok(())
}

// ───────────── allocations ─────────────

pub(crate) const ALLOC_COLS: &str = "instance, machine, generation, state, status, cpu_milli, \
     memory_bytes, digest, ip, changed_at, allocated_at";

type AllocRaw = (
    String,
    String,
    i64,
    String,
    String,
    i64,
    i64,
    String,
    String,
    i64,
    i64,
);

pub(crate) fn alloc_from_row(r: &Row<'_>) -> rusqlite::Result<AllocRaw> {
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
        r.get(10)?,
    ))
}

pub(crate) fn committed_status_str(s: CommittedStatus) -> &'static str {
    match s {
        CommittedStatus::Scheduled => "scheduled",
        CommittedStatus::Ready => "ready",
        CommittedStatus::Failed => "failed",
    }
}

pub(crate) fn to_alloc(raw: AllocRaw) -> Result<AllocationRecord> {
    let (instance, machine, generation, state, status, cpu, mem, digest, ip, changed_at, at) = raw;
    Ok(AllocationRecord {
        instance: instance
            .parse()
            .map_err(|_| Error::internal("bad instance in state.db"))?,
        machine: machine
            .parse()
            .map_err(|_| Error::internal("bad machine id in state.db"))?,
        generation: u(generation),
        state: match state.as_str() {
            "stopping" => AllocationState::Stopping,
            _ => AllocationState::Active,
        },
        status: match status.as_str() {
            "ready" => CommittedStatus::Ready,
            "failed" => CommittedStatus::Failed,
            _ => CommittedStatus::Scheduled,
        },
        cpu_milli: u(cpu),
        memory_bytes: u(mem),
        digest: ImageDigest(digest),
        ip: ip
            .parse::<Ipv4Addr>()
            .map_err(|_| Error::internal("bad allocation ip in state.db"))?,
        changed_at: u(changed_at),
        allocated_at: u(at),
    })
}

/// The newest copy of (instance, generation). A job attempt always has one copy; a slot of an
/// app has two only while a drain moves it (decision 24), so callers about an app pod's own
/// allocation use [`get_alloc_at`].
pub(crate) fn get_alloc(
    c: &Connection,
    instance: &InstanceId,
    generation: u64,
) -> Result<Option<AllocationRecord>> {
    Ok(allocs_of_generation(c, instance, generation)?.pop())
}

/// The allocation (instance, generation, allocated_at): one copy, the key of the table.
pub(crate) fn get_alloc_at(
    c: &Connection,
    instance: &InstanceId,
    generation: u64,
    allocated_at: LogIndex,
) -> Result<Option<AllocationRecord>> {
    let raw = c
        .query_row(
            &format!(
                "SELECT {ALLOC_COLS} FROM allocation
                 WHERE instance = ?1 AND generation = ?2 AND allocated_at = ?3"
            ),
            params![instance.to_string(), i(generation), i(allocated_at)],
            alloc_from_row,
        )
        .optional()?;
    raw.map(to_alloc).transpose()
}

/// Every copy of (instance, generation), oldest first (two while a drain moves the slot).
pub(crate) fn allocs_of_generation(
    c: &Connection,
    instance: &InstanceId,
    generation: u64,
) -> Result<Vec<AllocationRecord>> {
    allocs_where(
        c,
        "WHERE instance = ?1 AND generation = ?2 ORDER BY allocated_at",
        &[&instance.to_string(), &i(generation)],
    )
}

/// Every row of an instance (two during a stateless surge or a drain move), oldest
/// generation first, then oldest copy.
pub(crate) fn allocs_of_instance(
    c: &Connection,
    instance: &InstanceId,
) -> Result<Vec<AllocationRecord>> {
    allocs_where(
        c,
        "WHERE instance = ?1 ORDER BY generation, allocated_at",
        &[&instance.to_string()],
    )
}

pub(crate) fn allocs_where(
    c: &Connection,
    clause: &str,
    p: &[&dyn rusqlite::ToSql],
) -> Result<Vec<AllocationRecord>> {
    let mut st = c.prepare_cached(&format!("SELECT {ALLOC_COLS} FROM allocation {clause}"))?;
    let rows = st.query_map(p, alloc_from_row)?;
    let mut out = Vec::new();
    for r in rows {
        out.push(to_alloc(r?)?);
    }
    Ok(out)
}

pub(crate) fn allocs_of_machine(c: &Connection, m: MachineId) -> Result<Vec<AllocationRecord>> {
    allocs_where(
        c,
        "WHERE machine = ?1 ORDER BY instance, generation, allocated_at",
        &[&m.to_string()],
    )
}

/// Allocations whose instance id starts with `prefix`, which ends in `/` (`"app/"` or
/// `"app/pod/"`). `'/' + 1` is `'0'`, so the range is exact without LIKE escaping.
pub(crate) fn allocs_with_prefix(c: &Connection, prefix: &str) -> Result<Vec<AllocationRecord>> {
    let end = format!("{}0", prefix.strip_suffix('/').unwrap_or(prefix));
    allocs_where(
        c,
        "WHERE instance >= ?1 AND instance < ?2 ORDER BY instance, generation, allocated_at",
        &[&prefix, &end],
    )
}

/// Deletes every copy of (instance, generation): a job attempt (one copy), or a slot whose
/// copies all go (a fenced stateful slot never has two).
pub(crate) fn delete_alloc(c: &Connection, instance: &InstanceId, generation: u64) -> Result<()> {
    for a in allocs_of_generation(c, instance, generation)? {
        delete_alloc_copy(c, &a)?;
    }
    Ok(())
}

/// Deletes one copy (the row `a` names, by its `allocated_at`). The slot generation's
/// `allocation_extra` row goes with its last copy.
pub(crate) fn delete_alloc_copy(c: &Connection, a: &AllocationRecord) -> Result<()> {
    let k = a.instance.to_string();
    c.execute(
        "DELETE FROM allocation WHERE instance = ?1 AND generation = ?2 AND allocated_at = ?3",
        params![k, i(a.generation), i(a.allocated_at)],
    )?;
    // Decision 57: the address waits 60 s before it is handed out again. The entry stamps its
    // time on the row when it commits (`alloc::stamp_released`).
    c.execute(
        "INSERT INTO released_address (machine, ip, released_ms) VALUES (?1, ?2, NULL)
         ON CONFLICT (machine, ip) DO UPDATE SET released_ms = NULL",
        params![a.machine.to_string(), a.ip.to_string()],
    )?;
    c.execute(
        "DELETE FROM allocation_extra WHERE instance = ?1 AND generation = ?2
         AND NOT EXISTS (SELECT 1 FROM allocation WHERE instance = ?1 AND generation = ?2)",
        params![k, i(a.generation)],
    )?;
    // The last row of a generation gone: its digest and secret pins go too, unless it is
    // still the pod's current generation (G22; a job attempt's pod name holds a `.`).
    if !a.instance.pod.contains('.') {
        gc_generation_rows(c, &a.instance.app, &a.instance.pod)?;
    }
    Ok(())
}

// ───────────── tokens, secrets ─────────────

pub(crate) fn token_from_row(r: &Row<'_>) -> rusqlite::Result<TokenRow> {
    let uses: Option<i64> = r.get(4)?;
    Ok(TokenRow {
        id: TokenId(r.get(0)?),
        hash: r.get(1)?,
        role: r.get(2)?,
        expires_at: r.get(3)?,
        uses_left: uses.map(|v| u32::try_from(v.max(0)).unwrap_or(u32::MAX)),
    })
}

pub(crate) fn get_token(c: &Connection, id: &TokenId) -> Result<Option<TokenRow>> {
    Ok(c.query_row(
        "SELECT id, hash, role, expires_at, uses_left FROM token WHERE id = ?1",
        [&id.0],
        token_from_row,
    )
    .optional()?)
}

pub(crate) fn get_secret(c: &Connection, name: &str) -> Result<Option<SecretRow>> {
    Ok(c.query_row(
        "SELECT name, ciphertext, version FROM secret WHERE name = ?1",
        [name],
        |r| {
            Ok(SecretRow {
                name: r.get(0)?,
                ciphertext: r.get(1)?,
                version: u(r.get(2)?),
            })
        },
    )
    .optional()?)
}

// ───────────── events ─────────────

/// Appends one event with the next sequence number (never reused, even after a trim).
pub(crate) fn append_event(
    c: &Connection,
    at: Millis,
    event_type: &str,
    data: serde_json::Value,
) -> Result<u64> {
    let seq = meta_get(c, "event_seq")? + 1;
    c.execute(
        "INSERT INTO event (seq, type, ts, data) VALUES (?1, ?2, ?3, ?4)",
        params![seq, event_type, at, data.to_string()],
    )?;
    meta_set(c, "event_seq", seq)?;
    Ok(u(seq))
}

// ───────────── paging ─────────────

pub(crate) const DEFAULT_LIMIT: u32 = 100;
pub(crate) const MAX_LIMIT: u32 = 1000;

pub(crate) fn limit(p: &PageRequest) -> u32 {
    p.limit.unwrap_or(DEFAULT_LIMIT).clamp(1, MAX_LIMIT)
}

/// The key after which the page starts (`page_token` is the hex of the last key served).
pub(crate) fn after(p: &PageRequest) -> Result<String> {
    match &p.page_token {
        None => Ok(String::new()),
        Some(t) => hex::decode(t)
            .ok()
            .and_then(|b| String::from_utf8(b).ok())
            .ok_or_else(|| Error::invalid("bad page_token")),
    }
}

/// Builds a page from up to `limit + 1` fetched items.
pub(crate) fn page<T>(mut items: Vec<T>, limit: u32, key: impl Fn(&T) -> String) -> Page<T> {
    let limit = limit as usize;
    if items.len() > limit {
        items.truncate(limit);
        let next = items.last().map(|t| hex::encode(key(t).as_bytes()));
        Page {
            items,
            next_page_token: next,
        }
    } else {
        Page {
            items,
            next_page_token: None,
        }
    }
}
