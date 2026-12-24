//! Infrastructure ownership and controller reservations are derived from the committed
//! declarations. Validation runs after every member of the batch has been staged.

use super::{db, machines};
use crate::types::{MachineId, Quantity, cpu_milli};
use crate::{Error, Result};
use rusqlite::{Connection, OptionalExtension};
use serde_json::Value;
use std::collections::{BTreeMap, BTreeSet};

const ACTIONS: [&str; 7] = [
    "capacity.needed",
    "machine.idle",
    "volume.create",
    "volume.attach",
    "volume.detach",
    "volume.resize",
    "volume.delete",
];

/// (1.2.6) The family of `machine.lost`. It is no action: nothing in the cluster waits for it, so
/// several declarations may listen, and none has to. It reaches a job that names it
/// ([`names_lost`]), never one with a pattern from before 1.2.6.
pub(super) const LOST: &str = "lost";

fn family(action: &str) -> &'static str {
    match action {
        "capacity.needed" => "provision",
        "machine.idle" => "drain",
        _ => "volume",
    }
}

fn patterns(spec: &Value) -> impl Iterator<Item = &str> {
    spec["on"]
        .as_array()
        .or_else(|| spec["events"].as_array())
        .into_iter()
        .flatten()
        .filter_map(Value::as_str)
}

fn actions(spec: &Value) -> impl Iterator<Item = &'static str> + '_ {
    ACTIONS
        .into_iter()
        .filter(move |action| patterns(spec).any(|p| crate::v3::matches_event(p, action)))
}

pub(super) fn names_lost(spec: &Value) -> bool {
    patterns(spec).any(|p| p == "machine.lost")
}

/// (1.2.6) What of this declaration of a job or webhook a daemon before [`super::SINCE_126`]
/// does not know, for the message that says so.
pub(crate) fn since_126(declared: &Value) -> Option<&'static str> {
    if declared["aws_role"] == true {
        return Some("aws_role");
    }
    if declared["pod_spec"]["image"]
        .as_str()
        .is_some_and(|image| crate::builtin::word(image).is_some())
    {
        return Some("a built-in image");
    }
    (declared["infrastructure"] == true && names_lost(declared))
        .then_some("machine.lost with infrastructure=true")
}

type Owners = BTreeMap<&'static str, (String, i64, bool)>;
type Pool = BTreeMap<(String, String), Quantity>;

fn configured(c: &Connection) -> Result<(Owners, Pool)> {
    let mut owners = Owners::new();
    let mut pool = Pool::new();
    let mut stmt = c.prepare_cached(
        "SELECT kind,id,revision,json_object(
            'events', json_extract(declared,'$.events'), 'on', json_extract(declared,'$.on'),
            'pod_spec', json_object('cpu',json_extract(declared,'$.pod_spec.cpu'),
                                    'memory',json_extract(declared,'$.pod_spec.memory'))),
            COALESCE(paused,0)
         FROM decl LEFT JOIN cron_state ON kind='cron' AND cron='_crons/'||id
         WHERE json_extract(declared,'$.infrastructure')=1 ORDER BY kind,id",
    )?;
    let mut rows = stmt.query([])?;
    while let Some(row) = rows.next()? {
        let kind: String = row.get(0)?;
        let id: String = row.get(1)?;
        let revision: i64 = row.get(2)?;
        let spec: Value = serde_json::from_str(&row.get::<_, String>(3)?)?;
        let paused: bool = row.get(4)?;
        let label = if kind == "cron" { "job" } else { "webhook" };
        let owner = format!("{label}/{id}");
        let mut families = BTreeSet::new();
        for action in actions(&spec) {
            if let Some((other, _, _)) = owners.insert(action, (owner.clone(), revision, paused)) {
                return Err(Error::conflict(format!(
                    "{owner} and {other} both handle {action}"
                )));
            }
            families.insert(family(action));
        }
        if names_lost(&spec) {
            families.insert(LOST);
        }
        if kind == "cron" {
            let pod = &spec["pod_spec"];
            for family in families {
                pool.insert(
                    (id.clone(), family.to_owned()),
                    Quantity {
                        cpu_milli: cpu_milli(pod["cpu"].as_f64().unwrap_or_default()),
                        memory_bytes: pod["memory"].as_u64().unwrap_or_default(),
                        ..Default::default()
                    },
                );
            }
        }
    }
    Ok((owners, pool))
}

/// The declaration that handles `capacity.needed` (`job/<id>` or `webhook/<id>`), paused or
/// not: the `provision` responder a `MachineScale` must accompany.
pub(super) fn provisioner(c: &Connection) -> Result<Option<String>> {
    let (owners, _) = configured(c)?;
    Ok(owners
        .into_iter()
        .find(|(action, _)| family(action) == "provision")
        .map(|(_, (owner, _, _))| owner))
}

/// Include only actions the request claims or needs. An unrelated responder edit cannot
/// invalidate the review of a different family.
pub(super) fn dependencies<'a>(
    c: &Connection,
    specs: impl Iterator<Item = &'a Value>,
) -> Result<Value> {
    let mut required = BTreeSet::new();
    for spec in specs {
        if spec["infrastructure"] == true {
            required.extend(actions(spec));
        }
        if spec["volumes"].as_object().is_some_and(|volumes| {
            volumes
                .values()
                .any(|v| matches!(v["type"].as_str(), Some("shared" | "persistent")))
        }) {
            required.extend(ACTIONS.into_iter().filter(|a| family(a) == "volume"));
        }
    }
    if required.is_empty() {
        return Ok(Value::Null);
    }
    let (mut owners, _) = configured(c)?;
    owners.retain(|action, _| required.contains(action));
    Ok(serde_json::to_value(owners)?)
}

/// A family is serialized across updates. Hold the larger of the declared and still
/// allocated attempts in each dimension until the old allocation has been released.
fn with_live(c: &Connection, mut pool: Pool) -> Result<Quantity> {
    let mut statement = c.prepare_cached(
        "SELECT instance, cpu_milli, memory_bytes FROM allocation
         WHERE instance GLOB '_crons/*.hr-*/*' ORDER BY instance",
    )?;
    let mut rows = statement.query([])?;
    while let Some(row) = rows.next()? {
        let instance: String = row.get(0)?;
        let Some((id, run)) = instance
            .split('/')
            .nth(1)
            .and_then(|pod| pod.split_once('.'))
        else {
            continue;
        };
        let which: Option<String> = c
            .query_row(
                "SELECT json_extract(spec,'$.family') FROM run WHERE id=?1",
                [run],
                |r| r.get(0),
            )
            .optional()?
            .flatten();
        let q = pool
            .entry((id.into(), which.unwrap_or_else(|| run.into())))
            .or_default();
        q.cpu_milli = q.cpu_milli.max(db::u(row.get(1)?));
        q.memory_bytes = q.memory_bytes.max(db::u(row.get(2)?));
    }
    let mut total = Quantity::default();
    for q in pool.values() {
        total.cpu_milli = total.cpu_milli.saturating_add(q.cpu_milli);
        total.memory_bytes = total.memory_bytes.saturating_add(q.memory_bytes);
    }
    Ok(total)
}

pub(super) fn reserve(c: &Connection) -> Result<Quantity> {
    with_live(c, configured(c)?.1)
}

pub(super) fn check_fit(
    id: MachineId,
    capacity: &Quantity,
    reserved: &Quantity,
    used: &Quantity,
) -> Result<()> {
    let cpu = reserved
        .cpu_milli
        .saturating_add(used.cpu_milli)
        .saturating_sub(capacity.cpu_milli);
    let memory = reserved
        .memory_bytes
        .saturating_add(used.memory_bytes)
        .saturating_sub(capacity.memory_bytes);
    if cpu > 0 || memory > 0 {
        return Err(Error::conflict(format!(
            "controller {id} needs {cpu} more millicores and {memory} more memory bytes for responders"
        )));
    }
    Ok(())
}

pub(super) fn validate(c: &Connection) -> Result<()> {
    let (owners, pool) = configured(c)?;
    let external: bool = c.query_row(
        "SELECT EXISTS(SELECT 1 FROM volume_v2 WHERE backing = 'external'
            UNION ALL SELECT 1 FROM resource WHERE kind='volume'
            AND json_extract(spec,'$.driver.name') IN ('external','nfs'))",
        [],
        |r| r.get(0),
    )?;
    if external {
        for action in ACTIONS.into_iter().filter(|a| family(a) == "volume") {
            if !owners.get(action).is_some_and(|(_, _, paused)| !paused) {
                return Err(Error::conflict(format!(
                    "external storage requires an active responder for {action}"
                )));
            }
        }
    }
    let room = with_live(c, pool)?;
    if room != Quantity::default() {
        for id in machines::controllers(c)? {
            if let Some(m) = db::get_machine(c, id)? {
                check_fit(
                    id,
                    &m.info.allocatable,
                    &room,
                    &machines::allocated_on(c, id, machines::Volumes::Declared)?,
                )?;
            }
        }
    }
    Ok(())
}
