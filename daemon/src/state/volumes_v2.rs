//! Owner: P7 (volumes). `VolumeRequest` and `VolumeAnswer` on the `volume_v2` table
//! (change-map 2.7): requests emit `volume.*`, answers are matched against `pending_op`.
//! Also the reads of the volumes API (v2.md §11.5), the machine view section `volumes_v2`
//! and the inputs of scheduling rule 3 (plan `cluster/app/volumes.md`, `cluster/app.md`).
//!
//! Where a volume's data lives (plan `cluster/app/volumes.md`, "Types"):
//! - `ephemeral`: a directory per pod on its machine's disk (`machine::volumes`), gone with
//!   the pod. No row here.
//! - `persistent` without a volume handler when it was first declared: a directory per slot
//!   on the machine that first ran the slot (`volumes/<app>/<name>/main/<slot>`), pinned there
//!   by `volume_home` (1.0.0 G14). No row here either; its status is derived on read.
//! - `persistent` with a volume handler (driver `external`): one row per slot. The leader's
//!   `VolumeTask` asks for a disk in the zone of the machine the slot's pod was placed on
//!   (`volume.create`), attaches it where the slot runs next (`volume.attach`), detaches it
//!   when the slot's pod moved, has had no pod for `volume_idle_detach`, or its machine has
//!   been unreachable for `volume_force_detach` (`force`, the fence), grows it
//!   (`volume.resize`) and deletes it after removal without `retain` (`volume.delete`).
//! - `shared` (driver `nfs`, requires a handler): one row per app volume (`slot` NULL).
//!
//! Row states: `pending` (nothing asked yet), `creating`, `attaching`, `available`,
//! `detaching`, `detached`, `resizing`, `deleting`, `failed`. A request in flight is
//! `pending_op` (`create|attach|detach|resize|delete`), its latest event `pending_event`, sent
//! at `pending_since`; an unanswered request is emitted again every `volume_repeat`. An answer
//! that does not match `pending_op` changes nothing (`applied: false`). `failed` keeps
//! `pending_op` (what failed); a redeploy of the app retries ([`retry_failed`]). Removing the
//! volume (or its app) resets earlier failures so the removal proceeds; a request that fails
//! after the removal is final: a row without a disk goes, one with a disk stays `failed` and
//! is shown by the status until a redeploy declares the volume again ([`volume_removed`]).
//! A row of a replica slot that no longer exists (a scale-down) goes if it never got a disk;
//! a disk is kept for the slot (detached once idle) and reused when the app scales up.

use super::apply::Ctx;
use super::db;
/// The pod of an app's replicas (whose slots own persistent volumes).
pub use super::deploy::MAIN_POD;
use crate::error::{Error, Result};
use crate::types::*;
use crate::v2::wire;
use rusqlite::{Connection, OptionalExtension, params};
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};

pub const PENDING: &str = "pending";
pub const CREATING: &str = "creating";
pub const ATTACHING: &str = "attaching";
pub const AVAILABLE: &str = "available";
pub const DETACHING: &str = "detaching";
pub const DETACHED: &str = "detached";
pub const RESIZING: &str = "resizing";
pub const DELETING: &str = "deleting";
pub const FAILED: &str = "failed";

/// Deleted volumes are remembered this long (late answers are `applied: false`).
const GONE_KEEP_MS: i64 = 7 * 86_400_000;
/// Longest handler failure message kept.
const MESSAGE_MAX: usize = 1024;

/// One `volume_v2` row.
#[derive(Clone, Debug, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct VolumeRow {
    pub volume_id: String,
    pub app: String,
    pub incarnation: u64,
    pub name: String,
    /// `None` for a shared volume.
    pub slot: Option<u32>,
    /// `persistent` or `shared`.
    pub kind: String,
    /// Always `external` (local volumes have no row).
    pub backing: String,
    pub size_bytes: Option<u64>,
    pub target_size: Option<u64>,
    pub external_id: Option<String>,
    pub nfs: Option<String>,
    pub device: Option<String>,
    pub zone: Option<String>,
    pub machine: Option<MachineId>,
    pub state: String,
    pub retained: bool,
    pub removed: bool,
    pub pending_op: Option<String>,
    pub pending_event: Option<u64>,
    pub pending_since: Option<Millis>,
    pub force: bool,
    pub message: Option<String>,
    pub labels: Labels,
}

impl VolumeRow {
    pub fn persistent(&self) -> bool {
        self.slot.is_some()
    }
    /// The pod instance of a persistent slot.
    pub fn instance(&self) -> Option<InstanceId> {
        self.slot.map(|s| InstanceId::new(&self.app, MAIN_POD, s))
    }
    /// A request is in flight (not failed).
    pub fn in_flight(&self) -> Option<VolumeOp> {
        if self.state == FAILED {
            return None;
        }
        self.pending_op.as_deref().and_then(parse_op)
    }
}

const COLUMNS: &str =
    "volume_id, app, incarnation, name, slot, type, backing, size_bytes, target_size,
     external_id, nfs, device, zone, machine, state, retained, removed, pending_op, pending_event,
     pending_since, force, message, labels";

fn row_from(r: &rusqlite::Row<'_>) -> rusqlite::Result<VolumeRow> {
    let opt_u = |v: Option<i64>| v.map(db::u);
    let machine: Option<String> = r.get(13)?;
    let labels: String = r.get(22)?;
    Ok(VolumeRow {
        volume_id: r.get(0)?,
        app: r.get(1)?,
        incarnation: db::u(r.get(2)?),
        name: r.get(3)?,
        slot: r
            .get::<_, Option<i64>>(4)?
            .and_then(|s| u32::try_from(s).ok()),
        kind: r.get(5)?,
        backing: r.get(6)?,
        size_bytes: opt_u(r.get(7)?),
        target_size: opt_u(r.get(8)?),
        external_id: r.get(9)?,
        nfs: r.get(10)?,
        device: r.get(11)?,
        zone: r.get(12)?,
        machine: machine.and_then(|m| m.parse().ok()),
        state: r.get(14)?,
        retained: r.get::<_, i64>(15)? != 0,
        removed: r.get::<_, i64>(16)? != 0,
        pending_op: r.get(17)?,
        pending_event: opt_u(r.get(18)?),
        pending_since: r.get(19)?,
        force: r.get::<_, i64>(20)? != 0,
        message: r.get(21)?,
        labels: serde_json::from_str(&labels).unwrap_or_default(),
    })
}

fn query(c: &Connection, filter: &str, args: &[&dyn rusqlite::ToSql]) -> Result<Vec<VolumeRow>> {
    let mut st = c.prepare_cached(&format!("SELECT {COLUMNS} FROM volume_v2 {filter}"))?;
    let rows = st
        .query_map(args, row_from)?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    Ok(rows)
}

pub(crate) fn load(c: &Connection, volume_id: &str) -> Result<Option<VolumeRow>> {
    Ok(query(c, "WHERE volume_id = ?1", &[&volume_id])?.pop())
}

/// Every row, by app, name, slot.
pub(crate) fn all_rows(c: &Connection) -> Result<Vec<VolumeRow>> {
    query(c, "ORDER BY app, name, slot", &[])
}

fn rows_of(c: &Connection, app: &str, name: &str) -> Result<Vec<VolumeRow>> {
    query(
        c,
        "WHERE app = ?1 AND name = ?2 ORDER BY slot",
        &[&app, &name],
    )
}

fn save(c: &Connection, row: &VolumeRow) -> Result<()> {
    let opt_i = |v: Option<u64>| v.map(db::i);
    c.execute(
        &format!(
            "INSERT OR REPLACE INTO volume_v2 ({COLUMNS}) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8,
             ?9, ?10, ?11, ?12, ?13, ?14, ?15, ?16, ?17, ?18, ?19, ?20, ?21, ?22, ?23)"
        ),
        params![
            row.volume_id,
            row.app,
            db::i(row.incarnation),
            row.name,
            row.slot.map(i64::from),
            row.kind,
            row.backing,
            opt_i(row.size_bytes),
            opt_i(row.target_size),
            row.external_id,
            row.nfs,
            row.device,
            row.zone,
            row.machine.map(|m| m.to_string()),
            row.state,
            i64::from(row.retained),
            i64::from(row.removed),
            row.pending_op,
            opt_i(row.pending_event),
            row.pending_since,
            i64::from(row.force),
            row.message,
            serde_json::to_string(&row.labels)?,
        ],
    )?;
    Ok(())
}

fn forget(ctx: &Ctx<'_>, volume_id: &str) -> Result<()> {
    ctx.c
        .execute("DELETE FROM volume_v2 WHERE volume_id = ?1", [volume_id])?;
    ctx.c.execute(
        "INSERT OR REPLACE INTO volume_gone (volume_id, at) VALUES (?1, ?2)",
        params![volume_id, ctx.at],
    )?;
    // Bounded trim: one write never does unbounded work.
    ctx.c.execute(
        "DELETE FROM volume_gone WHERE volume_id IN
           (SELECT volume_id FROM volume_gone WHERE at < ?1 LIMIT 256)",
        [ctx.at.saturating_sub(GONE_KEEP_MS)],
    )?;
    Ok(())
}

pub fn op_str(op: VolumeOp) -> &'static str {
    match op {
        VolumeOp::Create => "create",
        VolumeOp::Attach => "attach",
        VolumeOp::Detach => "detach",
        VolumeOp::Resize => "resize",
        VolumeOp::Delete => "delete",
    }
}

fn parse_op(s: &str) -> Option<VolumeOp> {
    Some(match s {
        "create" => VolumeOp::Create,
        "attach" => VolumeOp::Attach,
        "detach" => VolumeOp::Detach,
        "resize" => VolumeOp::Resize,
        "delete" => VolumeOp::Delete,
        _ => return None,
    })
}

fn in_progress_state(op: VolumeOp) -> &'static str {
    match op {
        VolumeOp::Create => CREATING,
        VolumeOp::Attach => ATTACHING,
        VolumeOp::Detach => DETACHING,
        VolumeOp::Resize => RESIZING,
        VolumeOp::Delete => DELETING,
    }
}

fn event_of(op: VolumeOp) -> &'static str {
    match op {
        VolumeOp::Create => event_type::VOLUME_CREATE,
        VolumeOp::Attach => event_type::VOLUME_ATTACH,
        VolumeOp::Detach => event_type::VOLUME_DETACH,
        VolumeOp::Resize => event_type::VOLUME_RESIZE,
        VolumeOp::Delete => event_type::VOLUME_DELETE,
    }
}

/// `data` of the `volume.*` event for `op` on `row` (v2.md §12.2; sizes are size strings,
/// DECISIONS 8).
fn event_data(c: &Connection, row: &VolumeRow, op: VolumeOp) -> Result<Value> {
    let size = |b: Option<u64>| b.map(crate::v2::units::canonical_size);
    let machine = match row.machine {
        Some(m) => db::get_machine(c, m)?,
        None => None,
    };
    let instance_id = machine
        .as_ref()
        .and_then(|m| m.info.facts.instance_id.clone());
    let machine_id = row.machine.map(|m| m.to_string());
    let mut d = json!({
        "volume_id": row.volume_id,
        "app_id": row.app,
        "name": row.name,
        "slot": row.slot,
        "type": row.kind,
        "labels": row.labels,
    });
    let extra = match op {
        VolumeOp::Create if row.persistent() => json!({
            "size": size(row.size_bytes), "zone": row.zone,
            "machine_id": machine_id, "instance_id": instance_id,
        }),
        VolumeOp::Create => json!({
            "size": size(row.size_bytes), "zone": null, "machine_id": null, "instance_id": null,
        }),
        VolumeOp::Attach => json!({
            "external_id": row.external_id, "zone": row.zone,
            "machine_id": machine_id, "instance_id": instance_id,
        }),
        VolumeOp::Detach => json!({
            "external_id": row.external_id, "machine_id": machine_id,
            "instance_id": instance_id, "force": row.force,
        }),
        VolumeOp::Resize => json!({
            "external_id": row.external_id, "size": size(row.target_size),
        }),
        VolumeOp::Delete => json!({"external_id": row.external_id}),
    };
    if let (Some(d), Value::Object(extra)) = (d.as_object_mut(), extra) {
        d.extend(extra);
    }
    Ok(d)
}

/// Puts `op` in flight on `row` and emits its event.
fn begin(ctx: &Ctx<'_>, row: &mut VolumeRow, op: VolumeOp) -> Response {
    row.state = in_progress_state(op).to_string();
    row.pending_op = Some(op_str(op).to_string());
    row.pending_since = Some(ctx.at);
    row.message = None;
    let data = event_data(ctx.c, row, op)?;
    row.pending_event = Some(ctx.event(event_of(op), data)?);
    save(ctx.c, row)?;
    Ok(Outcome::Done)
}

/// The leader's `VolumeRequest` payload (all fields optional, see [`request`]).
#[derive(Clone, Debug, Default, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
#[serde(default)]
pub struct RequestPayload {
    /// Create of a new row: its app, volume name and slot.
    pub app: Option<String>,
    pub name: Option<String>,
    pub slot: Option<u32>,
    /// Create or attach: the machine the slot's pod was placed on.
    pub machine: Option<MachineId>,
    /// Detach: forced (the machine has been unreachable for `volume_force_detach`).
    pub force: bool,
    /// Emit the pending request again (it was not answered for `volume_repeat`).
    pub repeat: bool,
    /// Delete of a row that never got a disk: drop the row, no event.
    pub forget: bool,
    /// Detach not possible yet: `machine` could not unmount the disk after its slot's pod
    /// was removed there (the reason). The row keeps its state and shows the reason as its
    /// message; the machine does not confirm the removal until the unmount succeeds.
    pub unmount_failed: Option<String>,
}

fn ignored() -> Response {
    Ok(Outcome::Ignored)
}

/// Whether the slot instance has an allocation (any state) on `machine`: its container may
/// still run there, so the disk may still be mounted.
fn slot_on(c: &Connection, instance: &InstanceId, machine: MachineId) -> Result<bool> {
    Ok(db::allocs_of_instance(c, instance)?
        .iter()
        .any(|a| a.machine == machine))
}

fn active_on(c: &Connection, instance: &InstanceId, machine: MachineId) -> Result<bool> {
    Ok(db::allocs_of_instance(c, instance)?
        .iter()
        .any(|a| a.machine == machine && a.state == AllocationState::Active))
}

/// The declared volume `name` of `app`: its mount path and declaration.
fn declared(c: &Connection, app: &str, name: &str) -> Result<Option<(String, wire::VolumeDecl)>> {
    let Some(decl) = super::deploy::load_decl(c, app)? else {
        return Ok(None);
    };
    let spec: wire::App = wire::from_value(&decl.declared)?;
    Ok(spec.volumes.into_iter().find(|(_, v)| v.name == name))
}

fn declared_size(c: &Connection, app: &str, name: &str) -> Result<Option<u64>> {
    Ok(db::get_typed::<Volume>(c, Kind::Volume, app, name)?
        .and_then(|(v, _)| v.size)
        .and_then(|s| parse_bytes(&s).ok()))
}

/// `VolumeRequest`: the leader's decision, checked against committed state (a stale one is
/// ignored). `op` with [`RequestPayload`]:
/// - `Create`: a row for `(app, name, slot)` that has none yet (`pending`), and with
///   `machine` (persistent: an active allocation of the slot there) or for a shared volume,
///   `volume.create` at once. On an existing `pending` row, `volume.create` for `machine`.
/// - `Attach`: a `detached` disk to `machine` (an active allocation of the slot, in its zone).
/// - `Detach`: an `available` disk whose slot has no pod on its machine any more, or with
///   `force` whose machine is unreachable or gone. With `unmount_failed` (from `machine`,
///   where its slot's pod is stopping): no detach, the reason becomes the row's message.
/// - `Resize`: an `available` volume whose declared size grew.
/// - `Delete`: a removed, unretained volume (a detached disk or a shared export no pod of
///   the app uses); with `forget`, a row that never got a disk is dropped without an event.
/// - `repeat`: the request in flight is emitted again (a detach may become forced).
pub(crate) fn request(ctx: &Ctx<'_>, volume_id: &str, op: VolumeOp, payload: &Value) -> Response {
    let p: RequestPayload = serde_json::from_value(payload.clone())
        .map_err(|e| Error::invalid(format!("bad volume request payload: {e}")))?;
    let row = load(ctx.c, volume_id)?;
    if p.repeat {
        let Some(mut row) = row else {
            return ignored();
        };
        if row.in_flight() != Some(op) {
            return ignored();
        }
        if op == VolumeOp::Detach && p.force && !row.force {
            if !machine_lost(ctx.c, row.machine)? {
                return ignored();
            }
            row.force = true;
        }
        return begin(ctx, &mut row, op);
    }
    match op {
        VolumeOp::Create => create(ctx, volume_id, row, &p),
        VolumeOp::Attach => {
            let (Some(mut row), Some(m)) = (row, p.machine) else {
                return ignored();
            };
            if row.state != DETACHED || row.removed || !row.persistent() {
                return ignored();
            }
            let Some(target) = db::get_machine(ctx.c, m)? else {
                return ignored();
            };
            let Some(instance) = row.instance() else {
                return ignored();
            };
            if !active_on(ctx.c, &instance, m)? {
                return ignored();
            }
            let zone = target.info.facts.zone.clone();
            if row.zone.is_some() && zone.is_some() && row.zone != zone {
                return ignored();
            }
            row.zone = row.zone.take().or(zone);
            row.machine = Some(m);
            row.force = false;
            begin(ctx, &mut row, VolumeOp::Attach)
        }
        VolumeOp::Detach => {
            let Some(mut row) = row else {
                return ignored();
            };
            let (Some(m), Some(instance)) = (row.machine, row.instance()) else {
                return ignored();
            };
            if row.state != AVAILABLE {
                return ignored();
            }
            if let Some(reason) = &p.unmount_failed {
                if !row.persistent() || p.machine != Some(m) || !slot_on(ctx.c, &instance, m)? {
                    return ignored();
                }
                let message = format!("the disk could not be unmounted on machine {m}: {reason}");
                let message: String = message.chars().take(MESSAGE_MAX).collect();
                if row.message.as_deref() == Some(message.as_str()) {
                    return ignored();
                }
                row.message = Some(message);
                save(ctx.c, &row)?;
                return Ok(Outcome::Done);
            }
            if p.force {
                if !machine_lost(ctx.c, Some(m))? {
                    return ignored();
                }
            } else if slot_on(ctx.c, &instance, m)? {
                return ignored();
            }
            row.force = p.force;
            begin(ctx, &mut row, VolumeOp::Detach)
        }
        VolumeOp::Resize => {
            let Some(mut row) = row else {
                return ignored();
            };
            if row.state != AVAILABLE || row.removed {
                return ignored();
            }
            let Some(target) = declared_size(ctx.c, &row.app, &row.name)? else {
                return ignored();
            };
            if row.size_bytes.is_some_and(|s| target <= s) {
                return ignored();
            }
            row.target_size = Some(target);
            begin(ctx, &mut row, VolumeOp::Resize)
        }
        VolumeOp::Delete => {
            let Some(mut row) = row else {
                return ignored();
            };
            if p.forget {
                // A row that never got a disk: of a removed volume, or of a replica slot that
                // no longer exists (a scale-down).
                if row.external_id.is_some()
                    || row.in_flight().is_some()
                    || !((row.removed && !row.retained) || slot_gone(ctx.c, &row)?)
                {
                    return ignored();
                }
                forget(ctx, &row.volume_id)?;
                return Ok(Outcome::Done);
            }
            if !row.removed || row.retained {
                return ignored();
            }
            if row.external_id.is_none() {
                return ignored();
            }
            let ready = if row.persistent() {
                row.state == DETACHED && row.machine.is_none()
            } else {
                row.state == AVAILABLE
                    && db::allocs_with_prefix(ctx.c, &format!("{}/", row.app))?.is_empty()
            };
            if !ready {
                return ignored();
            }
            begin(ctx, &mut row, VolumeOp::Delete)
        }
    }
}

/// Whether the persistent slot of `row` no longer exists: its volume is still declared, the
/// slot is at or above the declared replica count (a stopped app keeps its count) and no pod
/// of the slot is placed. A disk of such a slot is kept (plan: "Scaling down stops the
/// highest slots but keeps their volumes; scaling back up reuses them"); a row that never got
/// a disk names nothing and goes.
fn slot_gone(c: &Connection, row: &VolumeRow) -> Result<bool> {
    let (Some(slot), Some(instance)) = (row.slot, row.instance()) else {
        return Ok(false);
    };
    if row.removed {
        return Ok(false);
    }
    let replicas = db::get_typed::<Pod>(c, Kind::Pod, &row.app, MAIN_POD)?
        .map(|(p, _)| p.replicas)
        .unwrap_or(0);
    Ok(slot >= replicas && db::allocs_of_instance(c, &instance)?.is_empty())
}

/// A machine that is gone, or committed unreachable.
fn machine_lost(c: &Connection, machine: Option<MachineId>) -> Result<bool> {
    let Some(m) = machine else {
        return Ok(false);
    };
    Ok(db::get_machine(c, m)?.is_none_or(|m| !m.reachable))
}

fn create(ctx: &Ctx<'_>, volume_id: &str, row: Option<VolumeRow>, p: &RequestPayload) -> Response {
    if let Some(mut row) = row {
        // `pending` -> `creating` once the slot's pod has a machine.
        let (Some(m), Some(instance)) = (p.machine, row.instance()) else {
            return ignored();
        };
        if row.state != PENDING || row.removed || !active_on(ctx.c, &instance, m)? {
            return ignored();
        }
        return create_on(ctx, &mut row, m);
    }
    let (Some(app), Some(name)) = (p.app.as_deref(), p.name.as_deref()) else {
        return Err(Error::invalid("a volume create names its app and volume"));
    };
    if !volume_id.starts_with("v-") || volume_id.len() != 18 {
        return Err(Error::invalid("a volume id is v-<16 hex>"));
    }
    let taken: bool = ctx.c.query_row(
        "SELECT EXISTS(SELECT 1 FROM volume_v2 WHERE app = ?1 AND name = ?2 AND slot IS ?3)",
        params![app, name, p.slot.map(i64::from)],
        |r| r.get(0),
    )?;
    if taken {
        return ignored();
    }
    let Some((v, _)) = db::get_typed::<Volume>(ctx.c, Kind::Volume, app, name)? else {
        return ignored();
    };
    let kind = match (v.kind, v.driver.name.as_str(), p.slot) {
        (VolumeType::Persistent, "external", Some(_)) => "persistent",
        (VolumeType::Shared, "nfs", None) => "shared",
        _ => return ignored(),
    };
    let Some(decl) = super::deploy::load_decl(ctx.c, app)? else {
        return ignored();
    };
    if declared(ctx.c, app, name)?.is_none() {
        return ignored();
    }
    let spec: wire::App = wire::from_value(&decl.declared)?;
    let mut row = VolumeRow {
        volume_id: volume_id.to_string(),
        app: app.to_string(),
        incarnation: decl.incarnation,
        name: name.to_string(),
        slot: p.slot,
        kind: kind.to_string(),
        backing: "external".into(),
        size_bytes: v.size.as_deref().and_then(|s| parse_bytes(s).ok()),
        target_size: None,
        external_id: None,
        nfs: None,
        device: None,
        zone: None,
        machine: None,
        state: PENDING.into(),
        retained: false,
        removed: false,
        pending_op: None,
        pending_event: None,
        pending_since: None,
        force: false,
        message: None,
        labels: spec.labels,
    };
    match (row.instance(), p.machine) {
        (None, _) => begin(ctx, &mut row, VolumeOp::Create),
        (Some(instance), Some(m)) if active_on(ctx.c, &instance, m)? => create_on(ctx, &mut row, m),
        _ => {
            save(ctx.c, &row)?;
            Ok(Outcome::Done)
        }
    }
}

fn create_on(ctx: &Ctx<'_>, row: &mut VolumeRow, machine: MachineId) -> Response {
    let Some(m) = db::get_machine(ctx.c, machine)? else {
        return ignored();
    };
    row.machine = Some(machine);
    row.zone = m.info.facts.zone.clone();
    begin(ctx, row, VolumeOp::Create)
}

/// `VolumeAnswer` (v2.md §11.5): idempotent; an answer that does not match the pending
/// request is `applied: false`; an unknown volume is `not_found` (a deleted one is
/// `applied: false`).
pub(crate) fn answer(ctx: &Ctx<'_>, volume_id: &str, answer: &VolumeAnswer) -> Response {
    let stale = Ok(Outcome::Applied { applied: false });
    let Some(mut row) = load(ctx.c, volume_id)? else {
        let gone: bool = ctx.c.query_row(
            "SELECT EXISTS(SELECT 1 FROM volume_gone WHERE volume_id = ?1)",
            [volume_id],
            |r| r.get(0),
        )?;
        return if gone {
            stale
        } else {
            Err(Error::not_found(format!("volume {volume_id:?} not found")))
        };
    };
    let pending = row.in_flight();
    match answer {
        VolumeAnswer::Ready {
            external_id,
            nfs,
            device,
        } => {
            let Some(external_id) = external_id.as_deref().filter(|s| !s.is_empty()) else {
                return Err(Error::invalid_at("external_id", "is required"));
            };
            if row.persistent() && nfs.is_some() {
                return Err(Error::invalid_at(
                    "nfs",
                    "only a shared volume is mounted from an NFS export",
                ));
            }
            if !row.persistent() {
                if device.is_some() {
                    return Err(Error::invalid_at(
                        "device",
                        "only a persistent volume has a device",
                    ));
                }
                if nfs.is_none() {
                    return Err(Error::invalid_at(
                        "nfs",
                        "a shared volume needs the NFS export to mount (\"host:/path\")",
                    ));
                }
            }
            if !matches!(pending, Some(VolumeOp::Create | VolumeOp::Attach)) {
                return stale;
            }
            row.external_id = Some(external_id.to_string());
            row.nfs = nfs.clone();
            row.device = device.clone();
            settle(&mut row, AVAILABLE);
        }
        VolumeAnswer::Detached => {
            if pending != Some(VolumeOp::Detach) {
                return stale;
            }
            if row.force {
                fence(ctx, &row)?;
            }
            row.machine = None;
            row.device = None;
            row.force = false;
            settle(&mut row, DETACHED);
        }
        VolumeAnswer::Resized => {
            if pending != Some(VolumeOp::Resize) {
                return stale;
            }
            row.size_bytes = row.target_size.take().or(row.size_bytes);
            settle(&mut row, AVAILABLE);
        }
        VolumeAnswer::Deleted => {
            if pending != Some(VolumeOp::Delete) {
                return stale;
            }
            // Charged until it is deleted (plan `cluster/usage.md`, Disk).
            super::usage::settle_volume(ctx, &row.app, &row.name)?;
            forget(ctx, &row.volume_id)?;
            return Ok(Outcome::Applied { applied: true });
        }
        VolumeAnswer::Failed { message } => {
            if pending.is_none() {
                return stale;
            }
            if row.removed && row.external_id.is_none() {
                // A removed volume that never got a disk: nothing exists and no redeploy will
                // ask again, so the row ends here.
                forget(ctx, &row.volume_id)?;
                return Ok(Outcome::Applied { applied: true });
            }
            // On a removed volume `failed` is final: the leader asks nothing more (the removal
            // already reset the failures before it, `volume_removed`), the status shows it,
            // and a redeploy that declares the volume again takes it back and retries.
            row.state = FAILED.into();
            row.message = Some(message.chars().take(MESSAGE_MAX).collect());
            row.pending_event = None;
            row.pending_since = None;
        }
    }
    save(ctx.c, &row)?;
    Ok(Outcome::Applied { applied: true })
}

fn settle(row: &mut VolumeRow, state: &str) {
    row.state = state.to_string();
    row.pending_op = None;
    row.pending_event = None;
    row.pending_since = None;
    row.message = None;
}

/// The fence of a forced detach (plan: "the old host can no longer write to the disk, so the
/// slot can safely start elsewhere"): the slot's allocations on the lost machine are deleted
/// without its report, so the scheduler places the slot again in the disk's zone.
fn fence(ctx: &Ctx<'_>, row: &VolumeRow) -> Result<()> {
    let (Some(m), Some(instance)) = (row.machine, row.instance()) else {
        return Ok(());
    };
    if !machine_lost(ctx.c, Some(m))? {
        return Ok(());
    }
    for a in db::allocs_of_instance(ctx.c, &instance)? {
        if a.machine == m {
            db::delete_alloc(ctx.c, &a.instance, a.generation)?;
            super::rollout::pod_event(ctx, event_type::POD_STOPPED, &a)?;
        }
    }
    Ok(())
}

// ───────────────────────────── hooks of the deploy core ─────────────────────────────

/// (deploy) `name` of `app` left its declaration (or the app was removed): with `retain` the
/// disks and exports are kept and reported `retained`; without, they are detached and
/// deleted by the leader. Rows that never got a disk are dropped.
pub(crate) fn volume_removed(ctx: &Ctx<'_>, app: &str, name: &str, retain: bool) -> Result<()> {
    // Usage: charged up to its removal at the size declared until now (a deleted volume
    // accrues nothing more; a retained one goes on from here).
    super::usage::settle_volume(ctx, app, name)?;
    // FT-304: a local slot whose machine was removed holds no data anywhere and stayed
    // pending (`machines::forget_volume_homes`); once its volume leaves the declaration
    // nothing pins it any more, and a declaration of the volume again starts it with an empty
    // volume (v2.md §11.5).
    ctx.c.execute(
        "DELETE FROM volume_home WHERE scope = ?1 AND volume = ?2
           AND machine NOT IN (SELECT id FROM machine)",
        params![app, name],
    )?;
    for mut row in rows_of(ctx.c, app, name)? {
        let never_made = row.external_id.is_none()
            && (row.in_flight().is_none() || row.state == FAILED || row.state == PENDING);
        if never_made && row.in_flight() != Some(VolumeOp::Create) {
            forget(ctx, &row.volume_id)?;
        } else if row.state == FAILED && !row.removed {
            // A disk whose last request failed goes through the removal (detach, then delete
            // unless retained) instead of waiting for a redeploy that will not come.
            reset_failed(ctx, &mut row)?;
        }
    }
    ctx.c.execute(
        "UPDATE volume_v2 SET removed = 1, retained = ?3 WHERE app = ?1 AND name = ?2",
        params![app, name, i64::from(retain)],
    )?;
    Ok(())
}

/// (deploy) Whether volume `name` of `app` was removed without `retain` and its disks are
/// still being detached or deleted (plan `cluster/app/volumes.md`, "With `retain=False`,
/// external volumes get `volume.delete`"): declaring it again must wait, its data does not
/// come back. A `failed` deletion is final and is taken back like a retained row.
pub(crate) fn being_deleted(c: &Connection, app: &str, name: &str) -> Result<bool> {
    Ok(c.query_row(
        "SELECT EXISTS(SELECT 1 FROM volume_v2 WHERE app = ?1 AND name = ?2
                       AND removed = 1 AND retained = 0 AND state != 'failed')",
        params![app, name],
        |r| r.get(0),
    )?)
}

/// (deploy) `name` of `app` is declared by this commit: a retained (or failed removed) row
/// is the app's again (its data comes back), and the app's labels and incarnation follow.
/// A row being deleted is not taken back ([`being_deleted`]; the deploy refuses it first).
pub(crate) fn volume_declared(
    ctx: &Ctx<'_>,
    app: &str,
    name: &str,
    labels: &Labels,
    incarnation: u64,
) -> Result<()> {
    ctx.c.execute(
        "UPDATE volume_v2 SET removed = 0, retained = 0, labels = ?3, incarnation = ?4
         WHERE app = ?1 AND name = ?2
           AND NOT (removed = 1 AND retained = 0 AND state != 'failed')",
        params![
            app,
            name,
            serde_json::to_string(labels)?,
            db::i(incarnation)
        ],
    )?;
    Ok(())
}

/// (deploy) A redeploy retries every `failed` volume of `app` (plan: "a redeploy retries"):
/// a failed create starts over, any other failed request goes back to where it started and
/// the leader asks again.
pub(crate) fn retry_failed(ctx: &Ctx<'_>, app: &str) -> Result<()> {
    for mut row in query(
        ctx.c,
        "WHERE app = ?1 AND state = 'failed' ORDER BY name, slot",
        &[&app],
    )? {
        reset_failed(ctx, &mut row)?;
    }
    Ok(())
}

/// A `failed` row back to where its failed request started (a failed create that made no
/// disk is dropped), so the leader asks again.
fn reset_failed(ctx: &Ctx<'_>, row: &mut VolumeRow) -> Result<()> {
    let back = match row.pending_op.as_deref().and_then(parse_op) {
        Some(VolumeOp::Create) if row.external_id.is_none() => {
            return forget(ctx, &row.volume_id);
        }
        Some(VolumeOp::Create | VolumeOp::Attach) => {
            row.machine = None;
            DETACHED
        }
        Some(VolumeOp::Detach | VolumeOp::Resize) => AVAILABLE,
        Some(VolumeOp::Delete) => {
            if row.persistent() {
                DETACHED
            } else {
                AVAILABLE
            }
        }
        None => PENDING,
    };
    row.target_size = None;
    row.force = false;
    settle(row, back);
    save(ctx.c, row)
}

/// (drain) Starts the detach of every external disk attached to `machine` whose slot has no
/// pod there any more; the others are detached by the leader as their pods leave.
pub(crate) fn detach_idle_on(ctx: &Ctx<'_>, machine: MachineId) -> Result<()> {
    for mut row in query(
        ctx.c,
        "WHERE machine = ?1 AND slot IS NOT NULL AND state = 'available' ORDER BY volume_id",
        &[&machine.to_string()],
    )? {
        let Some(instance) = row.instance() else {
            continue;
        };
        if slot_on(ctx.c, &instance, machine)? {
            continue;
        }
        row.force = false;
        begin(ctx, &mut row, VolumeOp::Detach)?;
    }
    Ok(())
}

/// (drain) Whether an external disk is attached to `machine` (or being attached, detached,
/// grown there, or failed while attached). A failed create or attach left no disk attached
/// there (the handler answered that the operation did not happen), so it does not hold a
/// drain; a failed detach or resize did not move the disk, so it still does.
pub(crate) fn attached_to(c: &Connection, machine: MachineId) -> Result<bool> {
    Ok(c.query_row(
        "SELECT EXISTS(SELECT 1 FROM volume_v2 WHERE machine = ?1 AND slot IS NOT NULL
                       AND state != 'pending'
                       AND NOT (state = 'failed'
                                AND (external_id IS NULL
                                     OR pending_op IN ('create', 'attach'))))",
        [machine.to_string()],
        |r| r.get(0),
    )?)
}

// ───────────────────────────── reads ─────────────────────────────

/// Whether there is anything for the leader's volume task: a row, or a declared volume
/// provisioned by a handler.
pub(crate) fn any_provisioned(c: &Connection) -> Result<bool> {
    Ok(c.query_row(
        "SELECT EXISTS(SELECT 1 FROM volume_v2)
             OR EXISTS(SELECT 1 FROM resource WHERE kind = 'volume'
                       AND json_extract(spec, '$.driver.name') IN ('external', 'nfs'))",
        [],
        |r| r.get(0),
    )?)
}

/// Rule 3 input: (app, volume, slot, zone) of every declared external disk with a zone.
pub(crate) fn volume_zones(c: &Connection) -> Result<Vec<(String, String, u32, String)>> {
    let mut st = c.prepare_cached(
        "SELECT app, name, slot, zone FROM volume_v2
         WHERE slot IS NOT NULL AND zone IS NOT NULL AND zone != '' AND removed = 0
         ORDER BY app, name, slot",
    )?;
    let rows = st
        .query_map([], |r| {
            Ok((
                r.get::<_, String>(0)?,
                r.get::<_, String>(1)?,
                r.get::<_, i64>(2)?,
                r.get::<_, String>(3)?,
            ))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    Ok(rows
        .into_iter()
        .filter_map(|(a, n, s, z)| Some((a, n, u32::try_from(s).ok()?, z)))
        .collect())
}

/// (instance, home machine, bytes) of the local persistent volumes held on their machines
/// (`volume_home`), retained ones of removed apps included: the one source of the disk a
/// stored volume reserves, for the scheduler's fit (the apply-side check reads the same rows,
/// `machines::homed_volume_disk`).
pub(crate) fn volume_home_disk(c: &Connection) -> Result<Vec<(InstanceId, MachineId, u64)>> {
    let mut st = c.prepare_cached(
        "SELECT instance, scope, volume, machine FROM volume_home ORDER BY instance, machine",
    )?;
    let rows = st
        .query_map([], |r| {
            Ok((
                r.get::<_, String>(0)?,
                r.get::<_, String>(1)?,
                r.get::<_, String>(2)?,
                r.get::<_, String>(3)?,
            ))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let mut held: BTreeMap<(InstanceId, MachineId), u64> = BTreeMap::new();
    for (instance, scope, volume, machine) in rows {
        let (Ok(i), Ok(m)) = (instance.parse::<InstanceId>(), machine.parse::<MachineId>()) else {
            continue;
        };
        let Some((v, _)) = db::get_typed::<Volume>(c, Kind::Volume, &scope, &volume)? else {
            continue;
        };
        let bytes = super::machines::local_volume_size(&v).0;
        let e = held.entry((i, m)).or_default();
        *e = e.saturating_add(bytes);
    }
    Ok(held.into_iter().map(|((i, m), b)| (i, m, b)).collect())
}

/// The mount path a v2 volume row was declared at (kept in its driver config, so a retained
/// volume still names it after its app is gone).
pub const MOUNT_PATH_KEY: &str = "mount_path";

fn wire_kind(k: VolumeType) -> wire::VolumeType {
    match k {
        VolumeType::Persistent => wire::VolumeType::Persistent,
        VolumeType::Shared => wire::VolumeType::Shared,
        VolumeType::Ephemeral | VolumeType::Memory => wire::VolumeType::Ephemeral,
    }
}

/// Retained volumes: v2 volume rows of `app` (or of every app) that are no longer declared.
fn retained_rows(
    c: &Connection,
    app: Option<&str>,
    declared: &BTreeSet<(String, String)>,
) -> Result<Vec<(String, Volume)>> {
    let rows = match app {
        Some(a) => db::list_kind_app(c, Kind::Volume, a)?,
        None => db::list_kind(c, Kind::Volume)?,
    };
    let mut out = Vec::new();
    for row in rows {
        let owner = row.app.clone().unwrap_or_default();
        if owner.is_empty() || declared.contains(&(owner.clone(), row.name.clone())) {
            continue;
        }
        let v: Volume = db::typed(&row)?;
        if v.driver.config.contains_key(MOUNT_PATH_KEY) {
            out.push((owner, v));
        }
    }
    Ok(out)
}

fn retained_entry(app: &str, v: &Volume) -> wire::VolumeEntry {
    wire::VolumeEntry {
        app_id: app.to_string(),
        path: v
            .driver
            .config
            .get(MOUNT_PATH_KEY)
            .cloned()
            .unwrap_or_default(),
        volume: wire::VolumeDecl {
            name: v.name.clone(),
            kind: wire_kind(v.kind),
            size: v.size.as_deref().and_then(|s| parse_bytes(s).ok()),
            retain: v.retain,
        },
    }
}

/// `GET /v2/volumes`: the declared volumes of every app (or of `app`) as declared, then the
/// retained volumes no app declares any more.
pub(crate) fn entries(c: &Connection, app: Option<&str>) -> Result<Vec<wire::VolumeEntry>> {
    let decls = match app {
        Some(a) => super::deploy::load_decl(c, a)?.into_iter().collect(),
        None => super::deploy::list_decls(c, "", &[], u32::MAX)?,
    };
    let mut out = Vec::new();
    let mut seen = BTreeSet::new();
    for d in decls {
        let spec: wire::App = wire::from_value(&d.declared)?;
        for (path, v) in spec.volumes {
            seen.insert((d.app.clone(), v.name.clone()));
            out.push(wire::VolumeEntry {
                app_id: d.app.clone(),
                path,
                volume: v,
            });
        }
    }
    for (owner, v) in retained_rows(c, app, &seen)? {
        out.push(retained_entry(&owner, &v));
    }
    out.sort_by(|a, b| (&a.app_id, &a.volume.name).cmp(&(&b.app_id, &b.volume.name)));
    Ok(out)
}

/// `GET /v2/apps/{app}/volumes/{name}`.
pub(crate) fn entry(c: &Connection, app: &str, name: &str) -> Result<Option<wire::VolumeEntry>> {
    Ok(entries(c, Some(app))?
        .into_iter()
        .find(|e| e.volume.name == name))
}

/// The stable id of a local volume slot (it has no row): `v-` + 16 hex.
pub fn local_volume_id(app: &str, name: &str, slot: Option<u32>) -> String {
    let key = format!(
        "local\0{app}\0{name}\0{}",
        slot.map(i64::from).unwrap_or(-1)
    );
    let d = ring::digest::digest(&ring::digest::SHA256, key.as_bytes());
    format!("v-{}", hex::encode(&d.as_ref()[..8]))
}

fn status_of_row(row: &VolumeRow) -> wire::VolumeStatus {
    use wire::VolumeState as S;
    let state = match (row.state.as_str(), row.retained) {
        (AVAILABLE | DETACHED, true) => S::Retained,
        (PENDING, _) => S::Pending,
        (CREATING, _) => S::Creating,
        (ATTACHING, _) => S::Attaching,
        (AVAILABLE, _) => S::Available,
        (DETACHING, _) => S::Detaching,
        (DETACHED, _) => S::Detached,
        (RESIZING, _) => S::Resizing,
        (DELETING, _) => S::Deleting,
        (FAILED, _) => S::Failed,
        _ => S::Unknown,
    };
    wire::VolumeStatus {
        volume_id: row.volume_id.clone(),
        app_id: row.app.clone(),
        name: row.name.clone(),
        slot: row.slot,
        backing: wire::VolumeBacking::External,
        external_id: row.external_id.clone(),
        zone: if row.persistent() {
            row.zone.clone()
        } else {
            None
        },
        machine_id: if row.persistent() {
            row.machine.map(|m| m.to_string())
        } else {
            None
        },
        // Measured usage is not reported for provisioned volumes (v2.md §9: `null` when
        // unknown).
        size_bytes: None,
        state,
        message: row.message.clone(),
    }
}

/// `GET /v2/apps/{app}/volumes/{name}/status`: one entry per replica slot of a persistent
/// volume, one for a shared volume, one per running pod of an ephemeral volume. `None`: the
/// app has no such volume (declared or retained).
pub(crate) fn status(
    c: &Connection,
    app: &str,
    name: &str,
) -> Result<Option<Vec<wire::VolumeStatus>>> {
    let Some(entry) = entry(c, app, name)? else {
        // A volume removed without `retain` has no declaration left, but its disks still go
        // through the removal (detach, delete) or ended `failed` there: they are shown until
        // their rows go.
        let rows = rows_of(c, app, name)?;
        if rows.is_empty() {
            return Ok(None);
        }
        return Ok(Some(rows.iter().map(status_of_row).collect()));
    };
    let is_declared = declared(c, app, name)?.is_some();
    let row = db::get_typed::<Volume>(c, Kind::Volume, app, name)?.map(|(v, _)| v);
    let driver = row
        .as_ref()
        .map(|v| v.driver.name.clone())
        .unwrap_or_else(|| "local".into());
    let local = |slot: Option<u32>, machine: Option<MachineId>, state| wire::VolumeStatus {
        volume_id: local_volume_id(app, name, slot),
        app_id: app.to_string(),
        name: name.to_string(),
        slot,
        backing: wire::VolumeBacking::Local,
        external_id: None,
        zone: None,
        machine_id: machine.map(|m| m.to_string()),
        size_bytes: None,
        state,
        message: None,
    };
    let replicas = if is_declared {
        let pod = db::get_typed::<Pod>(c, Kind::Pod, app, MAIN_POD)?.map(|(p, _)| p);
        let stopped = db::get_typed::<App>(c, Kind::App, "", app)?.is_some_and(|(a, _)| a.stopped);
        pod.map_or(0, |p| if stopped || p.stopped { 0 } else { p.replicas })
    } else {
        0
    };
    let mut out = Vec::new();
    match entry.volume.kind {
        wire::VolumeType::Ephemeral => {
            for a in db::allocs_with_prefix(c, &format!("{app}/{MAIN_POD}/"))? {
                if a.state == AllocationState::Active {
                    out.push(local(
                        Some(a.instance.ordinal),
                        Some(a.machine),
                        wire::VolumeState::Available,
                    ));
                }
            }
            out.dedup_by_key(|s| s.slot);
        }
        wire::VolumeType::Persistent if driver == "local" => {
            let mut homes: BTreeMap<u32, MachineId> = BTreeMap::new();
            let mut st = c.prepare_cached(
                "SELECT instance, machine FROM volume_home WHERE scope = ?1 AND volume = ?2",
            )?;
            let rows = st
                .query_map(params![app, name], |r| {
                    Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?))
                })?
                .collect::<rusqlite::Result<Vec<_>>>()?;
            for (i, m) in rows {
                if let (Ok(i), Ok(m)) = (i.parse::<InstanceId>(), m.parse::<MachineId>()) {
                    if i.pod == MAIN_POD {
                        homes.insert(i.ordinal, m);
                    }
                }
            }
            let slots: BTreeSet<u32> = (0..replicas).chain(homes.keys().copied()).collect();
            for slot in slots {
                let home = homes.get(&slot).copied();
                // FT-304: the slot's data was on a machine that was removed: it stays pending
                // until the volume (or the app) is removed and declared again.
                if let Some(gone) = home {
                    if db::get_machine(c, gone)?.is_none() {
                        let mut s = local(Some(slot), None, wire::VolumeState::Pending);
                        s.message = Some(format!(
                            "the data of this slot was on machine {gone}, which was removed from \
                             the cluster; the slot stays pending until the volume (or its app) \
                             is removed and declared again, which starts it with an empty volume"
                        ));
                        out.push(s);
                        continue;
                    }
                }
                let state = match (is_declared, home) {
                    (false, _) => wire::VolumeState::Retained,
                    (true, Some(_)) => wire::VolumeState::Available,
                    (true, None) => wire::VolumeState::Pending,
                };
                out.push(local(Some(slot), home, state));
            }
        }
        _ => {
            for row in rows_of(c, app, name)? {
                out.push(status_of_row(&row));
            }
        }
    }
    let _ = &entry;
    Ok(Some(out))
}

/// View section `volumes_v2` of `machine`: the provisioned volumes its pods mount (by app
/// and slot) and the disks attached to it.
pub(crate) fn view_section(c: &Connection, machine: MachineId) -> Result<Vec<ViewVolume>> {
    let mut slots: BTreeMap<String, BTreeSet<u32>> = BTreeMap::new();
    for a in db::allocs_of_machine(c, machine)? {
        if a.instance.pod == MAIN_POD {
            slots
                .entry(a.instance.app.clone())
                .or_default()
                .insert(a.instance.ordinal);
        }
    }
    let mut out: BTreeMap<String, ViewVolume> = BTreeMap::new();
    let mut add = |row: VolumeRow| {
        out.entry(row.volume_id.clone()).or_insert(ViewVolume {
            volume_id: row.volume_id,
            app: row.app,
            name: row.name,
            slot: row.slot,
            kind: row.kind,
            backing: row.backing,
            size_bytes: row.size_bytes,
            external_id: row.external_id,
            nfs: row.nfs,
            device: row.device,
            state: row.state,
            machine: row.machine,
            message: row.message,
            measure: false,
        });
    };
    for row in query(c, "WHERE machine = ?1", &[&machine.to_string()])? {
        add(row);
    }
    for (app, ordinals) in &slots {
        for row in query(c, "WHERE app = ?1", &[app])? {
            if row.slot.is_none_or(|s| ordinals.contains(&s)) {
                add(row);
            }
        }
    }
    // (1.1.0, usage) A shared volume without a size is charged its measured bytes (plan
    // `cluster/usage.md`, Disk). One machine measures it: the lowest-id machine running an
    // active pod of its app, so a volume mounted on several machines is counted once.
    for v in out.values_mut() {
        if v.slot.is_none() && v.kind == "shared" && v.size_bytes.is_none() {
            v.measure = measuring_machine(c, &v.app)? == Some(machine);
        }
    }
    Ok(out.into_values().collect())
}

/// The machine that measures the shared volumes of `app` declared without a size: the
/// lowest-id machine with an active pod of the app (`None`: no pod of it runs).
fn measuring_machine(c: &Connection, app: &str) -> Result<Option<MachineId>> {
    Ok(db::allocs_with_prefix(c, &format!("{app}/"))?
        .into_iter()
        .filter(|a| a.instance.app == app && a.instance.pod == MAIN_POD)
        .filter(|a| a.state == AllocationState::Active)
        .map(|a| a.machine)
        .min())
}

/// (1.1.0, usage) The shared volume `volume_id` declared without a size, as `(app, name)`,
/// when machine `machine` may measure it (it runs a pod of the app): the only volume a
/// reported measurement is accepted for.
pub(crate) fn measurable_by(
    c: &Connection,
    volume_id: &str,
    machine: MachineId,
) -> Result<Option<(String, String)>> {
    let Some(row) = load(c, volume_id)? else {
        return Ok(None);
    };
    if row.slot.is_some() || row.kind != "shared" || row.size_bytes.is_some() {
        return Ok(None);
    }
    let runs_there = db::allocs_with_prefix(c, &format!("{}/", row.app))?
        .iter()
        .any(|a| a.instance.app == row.app && a.machine == machine);
    Ok(runs_there.then_some((row.app, row.name)))
}

/// The external rows a test or the API can read by id.
pub(crate) fn exists(c: &Connection, volume_id: &str) -> Result<bool> {
    Ok(c.query_row(
        "SELECT 1 FROM volume_v2 WHERE volume_id = ?1",
        [volume_id],
        |_| Ok(()),
    )
    .optional()?
    .is_some())
}
