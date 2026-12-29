//! The saved machine view contains only the placement, policy timers and meter
//! attribution. A live TLS request selects ONE current assignment for that peer.
use super::{StateReader, by_id, db};
use crate::auth::DataKey;
use crate::state::secrets::{self, EcrKeysRequest, ImagePull, WorkerSecrets};
use crate::types::*;
use crate::{Error, Result};
use rusqlite::{Connection, params};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::net::Ipv4Addr;

const VIEW: &str = "sandboxes";

#[derive(Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub(crate) struct Target {
    pub id: String,
    pub incarnation: u64,
    pub version: LogIndex,
}

#[derive(Clone, Serialize, Deserialize)]
pub(crate) struct Assignment {
    pub target: Target,
    pub state: SandboxState,
    pub task: Option<SandboxTask>,
    pub used_at: Millis,
    pub sleep_after: Option<Millis>,
    pub labels: Labels,
    pub ip: Option<Ipv4Addr>,
    pub cpu_milli: u64,
    pub memory_bytes: u64,
}

pub(crate) fn view_section(
    state: &StateReader,
    machine: MachineId,
    extra: &mut BTreeMap<String, serde_json::Value>,
) -> Result<()> {
    let (rows, disks) = state.read(|c| {
        let mut query = c.prepare_cached(
            "SELECT s.record FROM sandbox_holding h JOIN sandbox s ON s.id=h.id
             WHERE h.machine=?1 ORDER BY h.id",
        )?;
        let rows = query.query_map([machine.to_string()], |row| row.get::<_, String>(0))?;
        let mut out = Vec::new();
        for row in rows {
            let s: SandboxRecord = serde_json::from_str(&row?)?;
            if s.machine != Some(machine) {
                return Err(Error::internal("inconsistent sandbox placement"));
            }
            let q = s.reservation();
            out.push(Assignment {
                target: Target {
                    id: s.id,
                    incarnation: s.incarnation,
                    version: s.version,
                },
                state: s.state,
                task: s.task,
                used_at: s.used_at,
                sleep_after: s.spec.sleep_after,
                labels: s.spec.labels,
                ip: s.ip,
                cpu_milli: q.cpu_milli,
                memory_bytes: q.memory_bytes,
            });
        }
        // Never collect a save that began after this view was built.
        // Both the allocation sequence and pins come from this same read.
        let sequence = db::meta_get(c, "sandbox_sequence")?;
        let mut pins: Vec<_> = super::snapshots(c)?
            .into_iter()
            .filter(|s| s.machines.contains(&machine))
            .map(|s| s.id)
            .collect();
        for a in &out {
            if let Some(SandboxTask::Save { id, .. }) = &a.task {
                pins.push(id.clone());
            }
        }
        Ok((out, (sequence, pins)))
    })?;
    if disks.0 > 0 {
        extra.insert("sandbox_disks".into(), serde_json::to_value(disks)?);
    }
    if !rows.is_empty() {
        extra.insert(VIEW.into(), serde_json::to_value(rows)?);
    }
    Ok(())
}

pub(crate) fn assignments(view: &View) -> Result<Vec<Assignment>> {
    match view.extra.get(VIEW) {
        Some(rows) => Ok(serde_json::from_value(rows.clone())?),
        None => Ok(Vec::new()),
    }
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Report {
    pub target: Target,
    pub report: SandboxReport,
}

// No Debug or disk cache. AWS signing keys remain on the voter.
#[derive(Serialize, Deserialize)]
pub(crate) struct Permit {
    pub record: SandboxRecord,
    pub values: WorkerSecrets,
    pub image_auth: Option<ImageAuth>,
}

fn current(
    c: &Connection,
    machine: MachineId,
    key_id: &str,
    target: &Target,
) -> Result<Option<SandboxRecord>> {
    if !db::get_machine(c, machine)?.is_some_and(|m| m.joined)
        || !c.query_row(
            "SELECT EXISTS(SELECT 1 FROM machine_identity WHERE machine=?1 AND recipient_key=?2)",
            params![machine.to_string(), key_id],
            |r| r.get::<_, bool>(0),
        )?
    {
        return Err(Error::forbidden(
            "the TLS key is not the committed sandbox worker",
        ));
    }
    Ok(by_id(c, &target.id)?.filter(|s| {
        s.machine == Some(machine)
            && s.incarnation == target.incarnation
            && s.version == target.version
    }))
}

impl StateReader {
    pub(crate) fn sandbox_current(
        &self,
        machine: MachineId,
        key_id: &str,
        target: &Target,
    ) -> Result<bool> {
        self.read(|c| Ok(current(c, machine, key_id, target)?.is_some()))
    }

    pub(crate) fn sandbox_permit(
        &self,
        machine: MachineId,
        key_id: &str,
        target: &Target,
        key: &DataKey,
    ) -> Result<(Option<Permit>, Option<EcrKeysRequest>)> {
        self.read(|c| {
            let Some(mut record) = current(c, machine, key_id, target)? else {
                return Ok((None, None));
            };
            let credentials = record.spec.image_credentials.take();
            let mut permit = Permit {
                record,
                values: WorkerSecrets::default(),
                image_auth: None,
            };
            if permit.record.state != SandboxState::Starting {
                return Ok((Some(permit), None));
            }
            let spec = &permit.record.spec;
            let granted = &permit.record.requires;
            let open = |v: &SandboxValue| match v {
                SandboxValue::Plain(value) => Ok(value.clone()),
                SandboxValue::Secret {
                    secret,
                    only_for: None,
                } if granted.secrets.contains(secret) => secrets::open_current(c, key, secret)
                    .map_err(|_| Error::invalid("sandbox secret unavailable")),
                // WP6 will deliver a stand-in and a separate proxy-only binding.
                _ => Err(Error::invalid(
                    "sandbox secret requires an authorized destination proxy",
                )),
            };
            for (name, value) in &spec.env {
                permit.values.environment.insert(name.clone(), open(value)?);
            }
            for (path, value) in &spec.files {
                permit.values.files.insert(path.clone(), open(value)?);
            }
            // Cloning a disk or restoring memory never requires a registry login.
            if permit.record.incarnation != 1
                || permit.record.fork_of.is_some()
                || permit.record.snapshot_id.is_some()
            {
                return Ok((Some(permit), None));
            }
            let pull = spec
                .image
                .as_ref()
                .and_then(|image| ImagePull::of(image, credentials.as_ref()));
            if let Some(pull) = &pull {
                let allowed = match pull {
                    ImagePull::Login { password, .. } => granted.secrets.contains(password),
                    ImagePull::AwsKeys { secret_key, .. } => granted.secrets.contains(secret_key),
                    ImagePull::AwsRole { .. } => granted.machine_role,
                };
                if !allowed {
                    return Err(Error::invalid("sandbox registry login unavailable"));
                }
                permit.image_auth = Some(pull.auth());
            }
            let ecr = secrets::registry(c, key, pull, &mut permit.values)
                .map_err(|_| Error::invalid("sandbox registry login unavailable"))?;
            Ok((Some(permit), ecr))
        })
    }
}
