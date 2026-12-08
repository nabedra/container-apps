//! Secrets disclosed to a worker must come from the versions pinned to its allocation.

use super::{StateReader, apply::Ctx, db};
use crate::types::*;
use crate::{Error, Result};
use rusqlite::{Connection, OptionalExtension, params};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Assignment {
    pub instance: InstanceId,
    pub generation: u64,
    pub allocated_at: LogIndex,
}

impl From<&AllocationRecord> for Assignment {
    fn from(record: &AllocationRecord) -> Self {
        Self {
            instance: record.instance.clone(),
            generation: record.generation,
            allocated_at: record.allocated_at,
        }
    }
}

#[derive(Serialize, Deserialize)]
struct Version {
    name: String,
    number: u64,
}

#[derive(Serialize, Deserialize)]
struct RegistryPin {
    server: String,
    username: String,
    password: Version,
}

#[derive(Default, Serialize, Deserialize)]
struct AssignmentPins {
    environment: BTreeMap<String, Version>,
    registry: Option<RegistryPin>,
}

/// Kept in memory only on the issuer and in the TLS request/response path. A worker seals
/// this response with its own local storage key before caching it.
#[derive(Default, Serialize, Deserialize)]
pub(crate) struct WorkerSecrets {
    pub environment: Env,
    pub registry: Option<WorkerRegistryAuth>,
}

#[derive(Serialize, Deserialize)]
pub(crate) struct WorkerRegistryAuth {
    pub server: String,
    pub username: String,
    pub password: String,
    pub secret: String,
    pub version: u64,
}

pub(super) fn archive_current(conn: &Connection, name: &str) -> Result<()> {
    conn.prepare_cached(
        "INSERT OR IGNORE INTO secret_version (name, version, ciphertext)
         SELECT name, version, ciphertext FROM secret WHERE name = ?1",
    )?
    .execute([name])?;
    Ok(())
}

pub(super) fn next_version(conn: &Connection, name: &str) -> Result<u64> {
    let version: i64 = conn.query_row(
        "SELECT MAX(
            COALESCE((SELECT MAX(version) FROM secret_version WHERE name = ?1), 0),
            COALESCE((SELECT version FROM secret_version_floor WHERE name = ?1), 0)
         )",
        [name],
        |r| r.get(0),
    )?;
    version
        .checked_add(1)
        .map(db::u)
        .ok_or_else(|| Error::conflict("secret versions are exhausted"))
}

pub(super) fn forget_unassigned(conn: &Connection, name: &str, version: u64) -> Result<()> {
    let assigned: bool = conn
        .prepare_cached(
            "SELECT EXISTS (
            SELECT 1 FROM allocation_secret_pins p
            JOIN allocation a ON a.instance = p.instance AND a.generation = p.generation
            WHERE a.state = 'active' AND (
                json_extract(p.spec, '$.registry.password.name') = ?1
                OR EXISTS (
                    SELECT 1 FROM json_each(p.spec, '$.environment') e
                    WHERE json_extract(e.value, '$.name') = ?1
                )
            )
        )",
        )?
        .query_row([name], |row| row.get(0))?;
    if assigned {
        return Err(Error::conflict(format!(
            "secret {name:?} is still pinned to an active allocation"
        )));
    }
    conn.execute(
        "INSERT INTO secret_version_floor (name, version) VALUES (?1, ?2)
         ON CONFLICT(name) DO UPDATE SET version = MAX(version, excluded.version)",
        params![name, db::i(version)],
    )?;
    conn.execute("DELETE FROM secret_version WHERE name = ?1", [name])?;
    Ok(())
}

fn current_version(conn: &Connection, name: &str) -> Result<Option<Version>> {
    Ok(db::get_secret(conn, name)?.map(|row| Version {
        name: row.name,
        number: row.version,
    }))
}

fn pod_version(
    conn: &Connection,
    instance: &InstanceId,
    generation: u64,
    name: &str,
) -> Result<Option<Version>> {
    let version = conn.prepare_cached(
        "SELECT version FROM pinned_secret WHERE app = ?1 AND pod = ?2 AND generation = ?3 AND secret = ?4",
    )?.query_row(params![instance.app, instance.pod, db::i(generation), name], |row| row.get::<_, i64>(0)).optional()?;
    Ok(version.map(|number| Version {
        name: name.into(),
        number: db::u(number),
    }))
}

pub(super) fn pin_assignment(
    ctx: &Ctx<'_>,
    instance: &InstanceId,
    generation: u64,
    app: Option<&App>,
    image: &str,
    job: bool,
) -> Result<()> {
    let mut pins = AssignmentPins::default();
    for (variable, name) in app.into_iter().flat_map(|app| &app.secrets) {
        let version = if job {
            current_version(ctx.c, name)?
        } else {
            pod_version(ctx.c, instance, generation, name)?
        };
        if let Some(version) = version {
            pins.environment.insert(variable.clone(), version);
        }
    }
    for row in db::list_kind(ctx.c, Kind::Registry)? {
        let registry: Registry = db::typed(&row)?;
        if crate::scheduler::digest::image_uses_registry(image, &registry.url) {
            if let Some(creds) = registry.auth
                && let Some(password) = current_version(ctx.c, &creds.password.secret)?
            {
                pins.registry = Some(RegistryPin {
                    server: crate::scheduler::digest::image_host(image).into(),
                    username: creds.username,
                    password,
                });
            }
            break;
        }
    }
    if pins.environment.is_empty() && pins.registry.is_none() {
        return Ok(());
    }
    ctx.c.prepare_cached(
        "INSERT INTO allocation_secret_pins (instance, generation, allocated_at, spec) VALUES (?1, ?2, ?3, ?4)",
    )?.execute(params![instance.to_string(), db::i(generation), db::i(ctx.idx), serde_json::to_string(&pins)?])?;
    Ok(())
}

pub(crate) fn pin_versions(spec: &str) -> Result<BTreeMap<String, u64>> {
    let pins: AssignmentPins = serde_json::from_str(spec)?;
    let mut versions: BTreeMap<_, _> = pins
        .environment
        .into_values()
        .map(|version| (version.name, version.number))
        .collect();
    if let Some(registry) = pins.registry {
        versions
            .entry(registry.password.name)
            .or_insert(registry.password.number);
    }
    Ok(versions)
}

impl StateReader {
    pub(crate) fn assignment_secrets(
        &self,
        worker: MachineId,
        key_id: &str,
        assignment: &Assignment,
        key: &crate::auth::DataKey,
    ) -> Result<WorkerSecrets> {
        self.read(|tx| {
            if !db::get_machine(tx, worker)?.is_some_and(|machine| machine.joined) {
                return Err(Error::forbidden("the worker is not admitted"));
            }
            let authorized: bool = tx.query_row(
                "SELECT EXISTS(SELECT 1 FROM machine_identity WHERE machine = ?1 AND recipient_key = ?2)",
                params![worker.to_string(), key_id], |row| row.get(0),
            )?;
            if !authorized {
                return Err(Error::forbidden("the TLS key is not the committed recipient"));
            }
            let current = db::get_alloc(tx, &assignment.instance, assignment.generation)?;
            if !current.is_some_and(|rec| {
                rec.generation == assignment.generation && rec.allocated_at == assignment.allocated_at
                    && rec.machine == worker && rec.state == AllocationState::Active
            }) {
                return Err(Error::forbidden("the allocation is not assigned to this worker"));
            }
            let pins = tx.query_row(
                "SELECT spec FROM allocation_secret_pins WHERE instance = ?1 AND generation = ?2 AND allocated_at = ?3",
                params![assignment.instance.to_string(), db::i(assignment.generation), db::i(assignment.allocated_at)],
                |row| row.get::<_, String>(0),
            ).optional()?;
            let Some(pins) = pins else { return Ok(WorkerSecrets::default()); };
            let pins: AssignmentPins = serde_json::from_str(&pins)?;
            let mut secrets = WorkerSecrets::default();
            for (variable, version) in pins.environment {
                secrets.environment.insert(variable, open(tx, key, &version)?);
            }
            if let Some(registry) = pins.registry {
                secrets.registry = Some(WorkerRegistryAuth {
                    server: registry.server,
                    username: registry.username,
                    password: open(tx, key, &registry.password)?,
                    secret: registry.password.name,
                    version: registry.password.number,
                });
            }
            Ok(secrets)
        })
    }
}

fn open(conn: &Connection, key: &crate::auth::DataKey, version: &Version) -> Result<String> {
    let ciphertext = conn
        .query_row(
            "SELECT ciphertext FROM secret_version WHERE name = ?1 AND version = ?2
         UNION ALL SELECT ciphertext FROM secret WHERE name = ?1 AND version = ?2 LIMIT 1",
            params![version.name, db::i(version.number)],
            |row| row.get::<_, Vec<u8>>(0),
        )
        .optional()?
        .ok_or_else(|| Error::unavailable("the pinned secret version is missing"))?;
    String::from_utf8(key.open(&ciphertext)?)
        .map_err(|_| Error::invalid("the pinned secret is not UTF-8"))
}
