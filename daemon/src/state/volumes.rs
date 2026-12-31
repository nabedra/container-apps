//! Owner: P7 (volumes). `VolumeRequest` and `VolumeAnswer` on the `provisioned_volume` table
//! (change-map 2.7): requests emit `volume.*`, answers are matched against `pending_op`.
//! Also the reads of the volumes API, the machine view section `provisioned_volumes`
//! and the inputs of scheduling rule 3 (plan `cluster/app/volumes.md`, `cluster/app.md`).
//!
//! Where a volume's data lives (plan `cluster/app/volumes.md`, "Types"):
//! - `ephemeral`: a directory per pod on its machine's disk (`machine::volumes`), gone with
//!   the pod. No row here.
//! - `persistent` without a volume handler when it was first declared: a directory per slot
//!   on the machine that first ran the slot (`volumes/<app>/<name>/main/<slot>`), pinned there
//!   by `volume_home` (G14). No row here either; its status is derived on read.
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
/// The pod of an app's replicas (whose slots own persistent volumes).
pub use super::deploy::MAIN_POD;
use super::{db, steps};
use crate::contract::wire;
use crate::error::{Error, Result};
use crate::types::*;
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

/// One `provisioned_volume` row.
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
    /// A failed attach or resize isn't proof of detachment. If removal
    /// races its answer, keep the machine binding until the provider confirms
    /// a distinct detach. A permanent detach/delete failure stays terminal.
    pub(crate) fn needs_cleanup_detach(&self) -> bool {
        self.state == FAILED
            && self.persistent()
            && self.external_id.is_some()
            && self.machine.is_some()
            && matches!(self.pending_op.as_deref(), Some("attach" | "resize"))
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
    let mut st = c.prepare_cached(&format!(
        "SELECT {COLUMNS} FROM provisioned_volume {filter}"
    ))?;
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
            "INSERT OR REPLACE INTO provisioned_volume ({COLUMNS}) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8,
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
    ctx.c.execute(
        "DELETE FROM provisioned_volume WHERE volume_id = ?1",
        [volume_id],
    )?;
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

/// `data` of the `volume.*` event for `op` on `row` (sizes are size strings,
/// DECISIONS 8).
fn event_data(c: &Connection, row: &VolumeRow, op: VolumeOp) -> Result<Value> {
    let size = |b: Option<u64>| b.map(crate::contract::units::canonical_size);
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
    let repeat = row.in_flight() == Some(op);
    row.state = in_progress_state(op).to_string();
    row.pending_op = Some(op_str(op).to_string());
    row.pending_since = Some(ctx.at);
    row.message = None;
    let mut data = event_data(ctx.c, row, op)?;
    if op == VolumeOp::Create && row.persistent() && data["instance_id"].is_string() {
        data["can_initialize_ebs"] = json!(true);
    }
    let request_id = if repeat {
        let (id, original): (String,String) = ctx.c.query_row(
            "SELECT request_id,target FROM volume_operation WHERE volume_id=?1 AND current=1 AND op=?2 AND receipt IS NULL",
            params![row.volume_id, op_str(op)], |r| Ok((r.get(0)?,r.get(1)?)))?;
        // A repeat may escalate to a forced detach. Never silently retarget it
        // because a machine's metadata or the app's labels changed.
        data = serde_json::from_str(&original)?;
        if op == VolumeOp::Detach {
            data["force"] = json!(row.force);
        }
        id
    } else {
        let id = format!("vr-{:016x}-{}", ctx.idx, row.volume_id);
        ctx.c.execute(
            "UPDATE volume_operation SET current=0 WHERE volume_id=?1 AND current=1",
            [&row.volume_id],
        )?;
        ctx.c.execute("INSERT INTO volume_operation(request_id,volume_id,op,target,current) VALUES(?1,?2,?3,?4,1)",
            params![id,row.volume_id,op_str(op),serde_json::to_string(&data)?])?;
        id
    };
    data["request_id"] = json!(request_id);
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

/// Whether the slot has an active pod on `machine` that mounts its volume `name`.
fn active_on(
    c: &Connection,
    instance: &InstanceId,
    machine: MachineId,
    name: &str,
) -> Result<bool> {
    for a in db::allocs_of_instance(c, instance)? {
        if a.machine == machine && a.state == AllocationState::Active && may_mount(c, &a, name)? {
            return Ok(true);
        }
    }
    Ok(false)
}

/// Pods of versions with and without a volume run side by side. Only one whose own version
/// mounts it, or whose version nobody knows any more, could still own the disk.
fn may_mount(c: &Connection, a: &AllocationRecord, name: &str) -> Result<bool> {
    Ok(steps::mounts(c, &a.instance, a.generation, name)?.unwrap_or(true))
}

fn has_writer(c: &Connection, row: &VolumeRow) -> Result<bool> {
    for a in db::allocs_with_prefix(c, &format!("{}/{MAIN_POD}/", row.app))? {
        if row.slot.is_none_or(|slot| a.instance.ordinal == slot)
            && row.machine.is_none_or(|m| a.machine == m)
            && may_mount(c, &a, &row.name)?
        {
            return Ok(true);
        }
    }
    Ok(false)
}

/// Whether a pod of slot `instance` may still write to its local volume `name`, which went at
/// `removed_at`. The next pod of the slot can be placed before that: it is no writer.
fn has_local_writer(
    c: &Connection,
    instance: &InstanceId,
    name: &str,
    removed_at: Option<i64>,
) -> Result<bool> {
    for a in db::allocs_of_instance(c, instance)? {
        let writes = match steps::mounts(c, instance, a.generation, name)? {
            Some(mounts) => mounts,
            None => removed_at.is_some_and(|at| db::i(a.allocated_at) <= at),
        };
        if writes {
            return Ok(true);
        }
    }
    Ok(false)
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
    if op == VolumeOp::Detach
        && (p.force || row.as_ref().is_some_and(|r| r.force && p.repeat))
        && let Some(machine) = row.as_ref().and_then(|r| r.machine)
        && !super::zones::configured(ctx.c)?.is_empty()
        && db::get_machine(ctx.c, machine)?.is_some()
    {
        return ignored();
    }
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
            let policy = super::zones::Policy::current(ctx.c)?;
            if policy.enabled()
                && (!target.reachable
                    || !policy.allows(&target, super::machines::is_controller(ctx.c, m)?))
            {
                return ignored();
            }
            let Some(instance) = row.instance() else {
                return ignored();
            };
            if !active_on(ctx.c, &instance, m, &row.name)? {
                return ignored();
            }
            let zone = target.info.facts.zone.clone();
            if row.zone.is_some() && row.zone != zone {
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
            if row.state != AVAILABLE && !(row.removed && row.needs_cleanup_detach()) {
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
            } else if has_writer(ctx.c, &row)? {
                return ignored();
            }
            row.force = p.force;
            row.target_size = None;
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
                clear_unclaimed_resource(ctx, &row.app, &row.name)?;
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
                row.state == AVAILABLE && !has_writer(ctx.c, &row)?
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
        if row.state != PENDING || row.removed || !active_on(ctx.c, &instance, m, &row.name)? {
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
        "SELECT EXISTS(SELECT 1 FROM provisioned_volume WHERE app = ?1 AND name = ?2 AND slot IS ?3)",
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
    if declared(ctx.c, app, name)?.is_none()
        && !super::held::is_held(ctx.c, app, Kind::Volume, name)?
    {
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
        (Some(instance), Some(m)) if active_on(ctx.c, &instance, m, name)? => {
            create_on(ctx, &mut row, m)
        }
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

/// Check the still-live credential at commit, including replays from a previous leader.
pub(super) fn authorize(c: &Connection, term: u64, now: Millis, command: &Command) -> Result<()> {
    let (actor, callback) = match command {
        Command::AnswerVolumeRequest {
            actor,
            request_id,
            answer,
        } => (actor, Some((request_id, answer))),
        Command::RemoveRetainedVolume { actor, .. } => (actor, None),
        _ => return Ok(()),
    };
    if matches!(
        callback,
        Some((
            _,
            VolumeReply::Done {
                initialize_ebs: Some(_),
                ..
            }
        ))
    ) && !super::tokens::get_record(c, actor)?
        .is_some_and(|t| t.run.is_some() && t.scope == wire::Scope::Infrastructure)
    {
        return Err(Error::forbidden(
            "EBS initialization requires the create responder",
        ));
    }
    if actor.0 == "local" {
        return Ok(());
    }
    let token = super::tokens::get_record(c, actor)?
        .filter(|t| t.usable(now))
        .ok_or_else(|| Error::unauthenticated("invalid or expired credential"))?;
    if token.scope == wire::Scope::Admin {
        return Ok(());
    }
    let Some((id, answer)) = callback else {
        return Err(Error::forbidden("volume disposal requires admin"));
    };
    if token.scope != wire::Scope::Infrastructure {
        return Err(Error::forbidden(
            "a volume reply requires infrastructure authority",
        ));
    }
    let verb = if matches!(answer, VolumeReply::Failed { .. }) {
        "failed"
    } else {
        "done"
    };
    super::handlers::authorize_run_in_term(
        c,
        actor,
        term,
        "POST",
        &format!("/v3/volumes/{id}:{verb}"),
    )
}

fn valid_device(path: &str) -> bool {
    path.len() <= 4096
        && path.strip_prefix("/dev/").is_some_and(|tail| {
            tail.split('/').all(|s| {
                !matches!(s, "" | "." | "..")
                    && s.bytes()
                        .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-'))
            })
        })
}

fn valid_nfs(path: &str) -> bool {
    path.len() <= 4096
        && path.split_once(":/").is_some_and(|(host, tail)| {
            !host.is_empty()
                && host
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-'))
                && !tail
                    .chars()
                    .any(|c| c.is_control() || c.is_whitespace() || c == ',')
                && !tail.split('/').any(|p| matches!(p, "." | ".."))
        })
}

/// A terminal receipt outlives deletion and leader changes. A different answer
/// cannot use it to settle the next operation on the same volume.
pub(super) fn answer(ctx: &Ctx<'_>, request_id: &str, answer: &VolumeReply) -> Response {
    let c = ctx.c;
    let (volume_id, verb, raw, current, receipt): (String, String, String, bool, Option<String>) =
        c.query_row(
            "SELECT volume_id,op,target,current,receipt FROM volume_operation WHERE request_id=?1",
            [request_id],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?, r.get(4)?)),
        )
        .optional()?
        .ok_or_else(|| Error::not_found("unknown volume request"))?;
    let digest = hex::encode(aws_lc_rs::digest::digest(
        &aws_lc_rs::digest::SHA256,
        &serde_json::to_vec(answer)?,
    ));
    let applied = Ok(Outcome::Applied { applied: true });
    if let Some(old) = receipt {
        return if old == digest {
            applied
        } else {
            Err(Error::conflict("volume request was already answered"))
        };
    }
    let stale = || Error::conflict("volume request is no longer current");
    let mut row = load(c, &volume_id)?.ok_or_else(stale)?;
    let op = parse_op(&verb).ok_or_else(stale)?;
    if !current || row.in_flight() != Some(op) || row.state != in_progress_state(op) {
        return Err(stale());
    }
    let target: Value = serde_json::from_str(&raw)?;
    let actual = event_data(c, &row, op)?;
    for key in [
        "volume_id",
        "app_id",
        "name",
        "slot",
        "type",
        "external_id",
        "zone",
        "machine_id",
        "size",
    ] {
        if actual[key] != target[key] {
            return Err(stale());
        }
    }
    if matches!(op, VolumeOp::Create | VolumeOp::Attach)
        && actual["instance_id"] != target["instance_id"]
    {
        return Err(stale());
    }
    let mut deleted = false;
    let mut created = false;
    match answer {
        VolumeReply::Failed { digest } => {
            if digest.len() != 64 || !digest.bytes().all(|b| b.is_ascii_hexdigit()) {
                return Err(Error::invalid("invalid provider failure digest"));
            }
            row.state = FAILED.into();
            row.message = Some(format!(
                "provider reported a permanent {verb} failure (reference {})",
                &digest[..12]
            ));
            for (code, text) in [
                ("aws.EFS_missing", "no EFS file system is configured"),
                (
                    "aws.efs_refused",
                    "AWS refused the EFS request. Check the file system and permissions",
                ),
                (
                    "VolumeLimitExceeded",
                    "EBS volume quota reached. Check AWS Service Quotas",
                ),
                (
                    "MaxIOPSLimitExceeded",
                    "EBS IOPS quota reached. Lower provisioned IOPS or request a quota increase",
                ),
                (
                    "aws.volume_type",
                    "AWS refused the volume type or its settings",
                ),
                ("aws.kms_key", "AWS refused the KMS key for the disk"),
                (
                    "aws.volume_refused",
                    "AWS refused the disk request. Check the volume type and permissions",
                ),
            ] {
                let hash = aws_lc_rs::digest::digest(&aws_lc_rs::digest::SHA256, code.as_bytes());
                if hex::encode(hash) == *digest {
                    row.message = Some(text.into());
                    break;
                }
            }
            row.pending_event = None;
            row.pending_since = None;
            deleted = row.removed && row.external_id.is_none();
        }
        VolumeReply::Done {
            initialize_ebs,
            external_id,
            nfs,
            device,
        } if matches!(op, VolumeOp::Create | VolumeOp::Attach) => {
            let id = external_id
                .as_deref()
                .filter(|s| {
                    !s.trim().is_empty() && s.len() <= 1024 && !s.chars().any(char::is_control)
                })
                .ok_or_else(|| {
                    Error::invalid_at("external_id", "expected a nonblank provider ID")
                })?;
            if (op == VolumeOp::Attach && row.external_id.as_deref() != Some(id))
                || c.query_row(
                    "SELECT EXISTS(SELECT 1 FROM provisioned_volume WHERE external_id=?1 AND volume_id<>?2)",
                    params![id, volume_id],
                    |r| r.get::<_, bool>(0),
                )?
            {
                return Err(Error::conflict("external volume identity mismatch"));
            }
            if row.persistent() {
                if nfs.is_some() {
                    return Err(Error::invalid_at("nfs", "only shared volumes accept NFS"));
                }
                if device.as_deref().is_some_and(|p| !valid_device(p)) {
                    return Err(Error::invalid_at(
                        "device",
                        "expected a normalized device path under /dev",
                    ));
                }
            } else {
                if device.is_some() {
                    return Err(Error::invalid_at(
                        "device",
                        "only block volumes accept a device",
                    ));
                }
                if !nfs.as_deref().is_some_and(valid_nfs) {
                    return Err(Error::invalid_at("nfs", "expected a host:/path export"));
                }
            }
            if let Some(request) = initialize_ebs {
                if request != request_id
                    || op != VolumeOp::Create
                    || !row.persistent()
                    || row.external_id.is_some()
                    || row.removed
                    || row.retained
                    || device.is_some()
                    || target["can_initialize_ebs"] != true
                    || !id.strip_prefix("vol-").is_some_and(|n| {
                        n.len() == 17
                            && n.bytes()
                                .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
                    })
                {
                    return Err(Error::invalid(
                        "expected a new EBS disk for this create request",
                    ));
                }
                if c.execute("INSERT OR IGNORE INTO ebs_create(external_id,request_id,issued,spent) VALUES(?1,?2,?3,0)",
                        params![id, request, ctx.at])? != 1 {
                    return Err(Error::conflict("EBS disk already provisioned"));
                }
            }
            row.external_id = external_id.clone();
            row.nfs = nfs.clone();
            row.device = device.clone();
            settle(&mut row, AVAILABLE);
            created = op == VolumeOp::Create;
        }
        VolumeReply::Done {
            initialize_ebs: None,
            external_id: None,
            nfs: None,
            device: None,
        } => match op {
            VolumeOp::Detach => {
                if row.force {
                    fence(ctx, &row)?;
                }
                row.machine = None;
                row.device = None;
                row.force = false;
                settle(&mut row, DETACHED);
            }
            VolumeOp::Resize => {
                super::usage::settle_volume(ctx, &row.app, &row.name)?;
                row.size_bytes = row.target_size.take().or(row.size_bytes);
                settle(&mut row, AVAILABLE);
            }
            VolumeOp::Delete => {
                super::usage::settle_volume(ctx, &row.app, &row.name)?;
                deleted = true;
            }
            _ => return Err(stale()),
        },
        _ => {
            return Err(Error::invalid(
                "this volume operation accepts no completion fields",
            ));
        }
    }
    if deleted {
        forget(ctx, &volume_id)?;
        clear_unclaimed_resource(ctx, &row.app, &row.name)?;
    } else {
        save(c, &row)?;
        // Usage: the handler's answer to `volume.create` creates the disk or export; it is
        // charged from this commit.
        if created {
            super::usage::volume_created(ctx, &volume_id)?;
        }
    }
    c.execute(
        "UPDATE volume_operation SET receipt=?2 WHERE request_id=?1",
        params![request_id, digest],
    )?;
    applied
}

/// The initiating worker must wait for this commit even if it already has a view.
/// A subsequent operation supersedes create forever, including on the original host.
pub(super) fn claim_ebs(ctx: &Ctx<'_>, machine: MachineId, request: &str, disk: &str) -> Response {
    let denied = || Error::conflict("no current EBS initialization grant");
    let (volume, raw): (String,String) = ctx.c.query_row(
        "SELECT volume_id,target FROM volume_operation WHERE request_id=?1 AND current=1 AND op='create' AND receipt IS NOT NULL",
        [request], |r| Ok((r.get(0)?,r.get(1)?))).optional()?.ok_or_else(denied)?;
    let row = load(ctx.c, &volume)?.ok_or_else(denied)?;
    let target: Value = serde_json::from_str(&raw)?;
    if row.state != AVAILABLE
        || row.removed
        || row.retained
        || row.machine != Some(machine)
        || row.external_id.as_deref() != Some(disk)
        || machine_lost(ctx.c, row.machine)?
        || target["machine_id"] != machine.to_string()
        || target["instance_id"] != event_data(ctx.c, &row, VolumeOp::Create)?["instance_id"]
        || !active_on(
            ctx.c,
            &row.instance().ok_or_else(denied)?,
            machine,
            &row.name,
        )?
    {
        return Err(denied());
    }
    let applied = ctx.c.execute(
        "UPDATE ebs_create SET spent=1 WHERE external_id=?1 AND request_id=?2 AND spent=0 AND issued BETWEEN ?3 AND ?4",
        params![disk, request, ctx.at.saturating_sub(600_000), ctx.at])? == 1;
    Ok(Outcome::Applied { applied })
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
            super::usage::stop_mark(ctx, &a)?;
            super::rollout::pod_event(ctx, event_type::POD_STOPPED, &a)?;
        }
    }
    super::disk_slots::emptied(ctx, &instance)
}

// ───────────────────────────── hooks of the deploy core ─────────────────────────────

/// (deploy) `name` of `app` left its declaration (or the app was removed): with `retain` the
/// disks and exports are kept and reported `retained`; without, they are detached and
/// deleted by the leader. Rows that never got a disk are dropped, and so are the local disks
/// of machines that are gone, whatever `retain` says ([`forget_gone_disks`]).
pub(crate) fn volume_removed(ctx: &Ctx<'_>, app: &str, name: &str, retain: bool) -> Result<()> {
    // Usage: charged up to its removal at the size declared until now (a deleted volume
    // accrues nothing more; a retained one goes on from here).
    super::usage::settle_volume(ctx, app, name)?;
    forget_gone_disks(ctx, app, name)?;
    ctx.c.execute(
        "UPDATE local_disk SET removed_at=?3, deleting=?4 WHERE app=?1 AND name=?2 AND removed_at IS NULL",
        params![app,name,db::i(ctx.idx),!retain],
    )?;
    for mut row in rows_of(ctx.c, app, name)? {
        let never_made = row.external_id.is_none()
            && (row.in_flight().is_none() || row.state == FAILED || row.state == PENDING);
        if never_made && row.in_flight() != Some(VolumeOp::Create) {
            forget(ctx, &row.volume_id)?;
        } else if row.state == FAILED && !row.removed && !row.needs_cleanup_detach() {
            // A disk whose last request failed goes through the removal (detach, then delete
            // unless retained) instead of waiting for a redeploy that will not come.
            reset_failed(ctx, &mut row)?;
        }
    }
    ctx.c.execute(
        "UPDATE provisioned_volume SET removed = 1, retained = ?3 WHERE app = ?1 AND name = ?2 AND removed = 0",
        params![app, name, i64::from(retain)],
    )?;
    // The old declaration is still visible inside the removal transaction. A
    // retained declaration without any disk or in-flight create has no owner
    // left to release it later (for example after a failed shared create).
    if retain {
        clear_unbacked_resource(ctx, app, name)?;
    }
    Ok(())
}

/// FT-304: the local disks of `name` of `app` on machines that are no members any more (a
/// forced removal, a leave, a restore) hold nothing: their data went with the machine, so
/// there is nothing left to keep or to clean up. Their `local_disk` and `volume_home` rows go
/// at once, and declaring the volume again starts it with an empty one. The caller has
/// charged their usage up to here.
pub(super) fn forget_gone_disks(ctx: &Ctx<'_>, app: &str, name: &str) -> Result<()> {
    ctx.c.execute(
        "DELETE FROM local_disk WHERE app=?1 AND name=?2 AND machine NOT IN (SELECT id FROM machine)",
        params![app, name],
    )?;
    ctx.c.execute(
        "DELETE FROM volume_home WHERE scope=?1 AND volume=?2
         AND machine NOT IN (SELECT id FROM machine)",
        params![app, name],
    )?;
    Ok(())
}

/// Disposal binds the physical ID until cleanup is confirmed, even if the
/// provider reported a permanent failure.
pub(crate) fn being_deleted(c: &Connection, app: &str, name: &str) -> Result<bool> {
    Ok(local_cleanup_pending(c,app,name)? || c.query_row(
        "SELECT EXISTS(SELECT 1 FROM provisioned_volume WHERE app=?1 AND name=?2 AND removed=1 AND retained=0)",
        params![app,name],|r|r.get(0))?)
}

pub(super) fn local_cleanup_pending(c: &Connection, app: &str, name: &str) -> Result<bool> {
    Ok(c.query_row(
        "SELECT EXISTS(SELECT 1 FROM local_disk WHERE app=?1 AND name=?2 AND deleting=1)",
        params![app, name],
        |r| r.get(0),
    )?)
}

/// Preserve the original incarnation across an explicit adoption.
pub(crate) fn volume_declared(
    ctx: &Ctx<'_>,
    app: &str,
    name: &str,
    labels: &Labels,
    _incarnation: u64,
) -> Result<()> {
    ctx.c.execute("UPDATE provisioned_volume SET removed=0,retained=0,labels=?3 WHERE app=?1 AND name=?2 AND (removed=0 OR retained=1)",
        params![app,name,serde_json::to_string(labels)?])?;
    Ok(())
}

/// (deploy) A redeploy retries every `failed` volume of `app` (plan: "a redeploy retries"):
/// a failed create starts over, any other failed request goes back to where it started and
/// the leader asks again.
pub(crate) fn retry_failed(ctx: &Ctx<'_>, app: &str) -> Result<()> {
    for mut row in query(
        ctx.c,
        "WHERE app = ?1 AND state = 'failed' AND removed=0 ORDER BY name, slot",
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

/// The slots whose declared external disk is on `machine`.
pub(crate) fn slots_attached_to(
    c: &Connection,
    machine: MachineId,
) -> Result<BTreeSet<InstanceId>> {
    Ok(query(
        c,
        "WHERE machine = ?1 AND slot IS NOT NULL AND removed = 0",
        &[&machine.to_string()],
    )?
    .iter()
    .filter_map(VolumeRow::instance)
    .collect())
}

/// (drain) Whether an external disk is attached to `machine` (or being attached, detached,
/// grown there, or failed while attached). A failed create or attach left no disk attached
/// there (the handler answered that the operation did not happen), so it does not hold a
/// drain; a failed detach or resize did not move the disk, so it still does.
pub(crate) fn attached_to(c: &Connection, machine: MachineId) -> Result<bool> {
    Ok(c.query_row(
        "SELECT EXISTS(SELECT 1 FROM provisioned_volume WHERE machine = ?1 AND slot IS NOT NULL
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
        "SELECT EXISTS(SELECT 1 FROM provisioned_volume)
             OR EXISTS(SELECT 1 FROM resource WHERE kind = 'volume'
                       AND json_extract(spec, '$.driver.name') IN ('external', 'nfs'))",
        [],
        |r| r.get(0),
    )?)
}

/// Rule 3 input: (app, volume, slot, zone) of every declared external disk (of `app`) with a
/// zone.
pub(super) fn volume_zones(
    c: &Connection,
    app: Option<&str>,
) -> Result<Vec<(String, String, u32, String)>> {
    let which = app.map_or("", |_| "AND app = ?1");
    let mut st = c.prepare_cached(&format!(
        "SELECT app, name, slot, zone FROM provisioned_volume
         WHERE slot IS NOT NULL AND zone IS NOT NULL AND zone != '' AND removed = 0 {which}
         ORDER BY app, name, slot"
    ))?;
    let rows = st
        .query_map(rusqlite::params_from_iter(app), |r| {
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

/// A volume that keeps the pods that mount it from running on any machine.
#[derive(Clone, Debug, PartialEq)]
pub struct VolumeWait {
    pub app: String,
    pub volume: String,
    /// `None`: a shared volume, which the pods of every slot mount.
    pub slot: Option<u32>,
    pub why: String,
}

/// Rule 3 input: every declared volume (of `app`) whose handler has not answered a create, attach
/// or resize, or that failed. A volume nothing was asked for yet is not listed (its pod gets a
/// machine first), nor is one being detached (its pod waits for a machine too).
pub(super) fn volume_waits(c: &Connection, app: Option<&str>) -> Result<Vec<VolumeWait>> {
    let which = app.map_or("", |_| "AND app = ?1");
    let rows = query(
        c,
        &format!(
            "WHERE removed = 0 AND state IN ('creating', 'attaching', 'resizing', 'failed') {which}
             ORDER BY app, name, slot"
        ),
        app.as_ref().map(|a| a as &dyn rusqlite::ToSql).as_slice(),
    )?;
    Ok(rows
        .into_iter()
        .map(|row| {
            let name = match row.slot {
                Some(s) => format!("{}-{s}", row.name),
                None => row.name.clone(),
            };
            let why = match row.in_flight() {
                Some(op) => {
                    let event = event_of(op);
                    format!("waiting for volume {name}: {event} sent, no answer yet")
                }
                None => format!(
                    "volume {name} failed: {}",
                    row.message
                        .as_deref()
                        .unwrap_or("the volume handler reported a failure")
                ),
            };
            VolumeWait {
                app: row.app,
                volume: row.name,
                slot: row.slot,
                why,
            }
        })
        .collect())
}

/// (instance, home machine, volume, bytes) of the local persistent volumes (of the instances of
/// `app`) held on their machines (`volume_home`), retained ones of removed apps included: the one
/// source of the disk a stored volume reserves, for the scheduler's fit (the apply-side check reads
/// the same rows, `machines::homed_volume_disk`).
pub(super) fn volume_home_disk(
    c: &Connection,
    app: Option<&str>,
) -> Result<Vec<(InstanceId, MachineId, String, u64)>> {
    let mut st = c.prepare_cached(
        "SELECT instance, scope, volume, machine FROM volume_home
         WHERE instance >= ?1 AND instance < ?2",
    )?;
    let rows = st
        .query_map(db::instances_of(app), |r| {
            Ok((
                r.get::<_, String>(0)?,
                r.get::<_, String>(1)?,
                r.get::<_, String>(2)?,
                r.get::<_, String>(3)?,
            ))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let mut held: BTreeMap<(InstanceId, MachineId, String), u64> = BTreeMap::new();
    for (instance, scope, volume, machine) in rows {
        let (Ok(i), Ok(m)) = (instance.parse::<InstanceId>(), machine.parse::<MachineId>()) else {
            continue;
        };
        let Some((v, _)) = db::get_typed::<Volume>(c, Kind::Volume, &scope, &volume)? else {
            continue;
        };
        let bytes = super::machines::local_volume_size(&v).0;
        let e = held.entry((i, m, volume)).or_default();
        *e = e.saturating_add(bytes);
    }
    Ok(held
        .into_iter()
        .map(|((i, m, v), b)| (i, m, v, b))
        .collect())
}

/// The mount path a volume row was declared at (kept in its driver config, so a retained
/// volume still names it after its app is gone).
pub const MOUNT_PATH_KEY: &str = "mount_path";

fn wire_kind(k: VolumeType) -> wire::VolumeType {
    match k {
        VolumeType::Persistent => wire::VolumeType::Persistent,
        VolumeType::Shared => wire::VolumeType::Shared,
        VolumeType::Ephemeral | VolumeType::Memory => wire::VolumeType::Ephemeral,
    }
}

/// Volume rows of `app` (or of every app) that are no longer declared: the retained ones, and
/// those of an older version that still runs.
fn retained_rows(
    c: &Connection,
    app: &str,
    declared: &BTreeSet<(String, String)>,
) -> Result<Vec<(String, Volume)>> {
    let mut out = Vec::new();
    for row in db::list_kind_app(c, Kind::Volume, app)? {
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
            kind: if v.kind == VolumeType::Persistent && v.driver.name == "local" {
                wire::VolumeType::Local
            } else {
                wire_kind(v.kind)
            },
            size: v.size.as_deref().and_then(|s| parse_bytes(s).ok()),
            retain: v.retain,
        },
    }
}

/// The volumes of `app` as declared, then its retained volumes it declares no more.
fn entries(c: &Connection, app: &str) -> Result<Vec<wire::VolumeEntry>> {
    let mut out = Vec::new();
    let mut seen = BTreeSet::new();
    if let Some(d) = super::deploy::load_decl(c, app)? {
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

/// The volume `name` of `app`, declared or retained.
pub(crate) fn entry(c: &Connection, app: &str, name: &str) -> Result<Option<wire::VolumeEntry>> {
    Ok(entries(c, app)?.into_iter().find(|e| e.volume.name == name))
}

/// The stable id of a local volume slot (it has no row): `v-` + 16 hex.
pub fn local_volume_id(app: &str, name: &str, slot: Option<u32>) -> String {
    let key = format!(
        "local\0{app}\0{name}\0{}",
        slot.map(i64::from).unwrap_or(-1)
    );
    let d = aws_lc_rs::digest::digest(&aws_lc_rs::digest::SHA256, key.as_bytes());
    format!("v-{}", hex::encode(&d.as_ref()[..8]))
}

/// Allocate a physical identity once, in the same commit that pins the slot.
pub(super) fn bind_local(
    ctx: &Ctx<'_>,
    instance: &InstanceId,
    name: &str,
    machine: &MachineRecord,
    fresh: bool,
) -> Result<()> {
    let Some(app) = super::deploy::load_decl(ctx.c, &instance.app)? else {
        return Ok(());
    };
    if !fresh {
        let bound: bool = ctx.c.query_row(
            "SELECT EXISTS(SELECT 1 FROM local_disk WHERE instance=?1 AND app=?2 AND name=?3
             AND machine=?4 AND removed_at IS NULL AND deleting=0)",
            params![
                instance.to_string(),
                instance.app,
                name,
                machine.id.to_string()
            ],
            |r| r.get(0),
        )?;
        if !bound {
            return Err(Error::conflict(
                "missing or unavailable physical binding for pinned local volume",
            ));
        }
        return Ok(());
    }
    let id = local_volume_id(
        &format!("{}:{}", instance.app, ctx.idx),
        name,
        Some(instance.ordinal),
    );
    ctx.c.execute(
        "INSERT INTO local_disk(volume_id,instance,app,name,incarnation,machine,zone) VALUES(?1,?2,?3,?4,?5,?6,?7)",
        params![id,instance.to_string(),instance.app,name,db::i(app.incarnation),machine.id.to_string(),machine.info.facts.zone])?;
    Ok(())
}

fn local_slot(instance: &str) -> Result<InstanceId> {
    (instance.parse()).map_err(|_| Error::internal("invalid local volume slot"))
}

#[derive(Clone, Debug, serde::Serialize, serde::Deserialize)]
pub(crate) struct LocalDisk {
    pub id: String,
    pub instance: InstanceId,
    pub name: String,
    pub cleanup: bool,
}

/// Do not instruct the host to delete until the old writer has committed exit.
pub(crate) fn disks_on(c: &Connection, machine: MachineId) -> Result<Vec<LocalDisk>> {
    let mut st = c.prepare_cached(
        "SELECT volume_id,instance,name,deleting,removed_at
         FROM local_disk WHERE machine=?1 ORDER BY volume_id",
    )?;
    let mut out = Vec::new();
    let mut rows = st.query([machine.to_string()])?;
    while let Some(r) = rows.next()? {
        let instance = local_slot(&r.get::<_, String>(1)?)?;
        let name: String = r.get(2)?;
        out.push(LocalDisk {
            id: r.get(0)?,
            cleanup: r.get(3)? && !has_local_writer(c, &instance, &name, r.get(4)?)?,
            instance,
            name,
        });
    }
    Ok(out)
}

fn clear_unclaimed_resource(ctx: &Ctx<'_>, app: &str, name: &str) -> Result<()> {
    if declared(ctx.c, app, name)?.is_none()
        && !super::held::is_held(ctx.c, app, Kind::Volume, name)?
    {
        clear_unbacked_resource(ctx, app, name)?;
    }
    Ok(())
}

pub(super) fn clear_unbacked_resource(ctx: &Ctx<'_>, app: &str, name: &str) -> Result<()> {
    if !ctx.c.query_row(
        "SELECT EXISTS(SELECT 1 FROM local_disk WHERE app=?1 AND name=?2)
             OR EXISTS(SELECT 1 FROM volume_home WHERE scope=?1 AND volume=?2)
             OR EXISTS(SELECT 1 FROM provisioned_volume WHERE app=?1 AND name=?2)",
        params![app, name],
        |r| r.get::<_, bool>(0),
    )? {
        super::workloads::delete_key(ctx, &(Kind::Volume, app.to_owned(), name.to_owned()))?;
    }
    Ok(())
}

/// Only the authenticated home machine can release a deleting disk.
pub(super) fn cleaned(ctx: &Ctx<'_>, machine: MachineId, id: &str) -> Response {
    let row: Option<(String, String, String, Option<i64>)> = ctx
        .c
        .query_row(
            "SELECT instance,app,name,removed_at FROM local_disk
             WHERE volume_id=?1 AND machine=?2 AND deleting=1",
            params![id, machine.to_string()],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
        )
        .optional()?;
    let Some((instance, app, name, removed_at)) = row else {
        return ignored();
    };
    if has_local_writer(ctx.c, &local_slot(&instance)?, &name, removed_at)? {
        return ignored();
    }
    super::usage::settle_volume(ctx, &app, &name)?;
    ctx.c.execute(
        "DELETE FROM volume_home WHERE instance=?1 AND scope=?2 AND volume=?3 AND machine=?4",
        params![instance, app, name, machine.to_string()],
    )?;
    ctx.c
        .execute("DELETE FROM local_disk WHERE volume_id=?1", [id])?;
    clear_unclaimed_resource(ctx, &app, &name)?;
    Ok(Outcome::Done)
}

pub(super) fn remove(ctx: &Ctx<'_>, id: &str) -> Response {
    let conflict = || Error::conflict("disposal requires an unclaimed, unmounted retained volume");
    if let Some(mut row) = load(ctx.c, id)? {
        if row.removed && !row.retained && row.pending_op.as_deref() == Some("delete") {
            return Ok(Outcome::Done);
        }
        if !row.retained
            || !row.removed
            || row.pending_op.is_some()
            || row.external_id.is_none()
            || row.machine.is_some()
            || row.state
                != if row.persistent() {
                    DETACHED
                } else {
                    AVAILABLE
                }
            || declared(ctx.c, &row.app, &row.name)?.is_some()
            || has_writer(ctx.c, &row)?
        {
            return Err(conflict());
        }
        row.retained = false;
        return begin(ctx, &mut row, VolumeOp::Delete);
    }
    let row: Option<(String, String, Option<i64>, bool)> = ctx
        .c
        .query_row(
            "SELECT instance,name,removed_at,deleting FROM local_disk WHERE volume_id=?1",
            [id],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
        )
        .optional()?;
    let Some((instance, name, removed_at, deleting)) = row else {
        return Err(Error::not_found("volume not found"));
    };
    if removed_at.is_none() || has_local_writer(ctx.c, &local_slot(&instance)?, &name, removed_at)?
    {
        return Err(conflict());
    }
    if !deleting {
        ctx.c
            .execute("UPDATE local_disk SET deleting=1 WHERE volume_id=?1", [id])?;
    }
    Ok(Outcome::Done)
}

fn status_of_row(c: &Connection, row: &VolumeRow) -> Result<wire::VolumeStatus> {
    use wire::VolumeState as S;
    let state = match (row.state.as_str(), row.retained) {
        (_, false) if row.removed => S::Deleting,
        (AVAILABLE | DETACHED, true) if row.machine.is_none() => S::Retained,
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
    let request_id = if row.pending_op.is_some() {
        c.query_row(
            "SELECT request_id FROM volume_operation WHERE volume_id=?1 AND current=1",
            [&row.volume_id],
            |r| r.get(0),
        )
        .optional()?
    } else {
        None
    };
    let size_bytes = match row.size_bytes {
        None if !row.persistent() => c
            .query_row(
                "SELECT bytes FROM usage_volume_bytes WHERE volume_id=?1",
                [&row.volume_id],
                |r| r.get::<_, i64>(0),
            )
            .optional()?
            .map(db::u),
        size => size,
    };
    Ok(wire::VolumeStatus {
        volume_id: row.volume_id.clone(),
        kind: if row.persistent() {
            wire::VolumeType::Persistent
        } else {
            wire::VolumeType::Shared
        },
        app_incarnation: row.incarnation,
        request_id,
        app_id: row.app.clone(),
        name: row.name.clone(),
        slot: row.slot,
        backing: wire::VolumeBacking::External,
        external_id: row.external_id.clone(),
        zone: row.zone.clone(),
        machine_id: row.machine.map(|m| m.to_string()),
        size_bytes,
        state,
        message: row.message.clone(),
    })
}

/// The API and adoption preview use exactly the same physical identities.
pub(crate) fn inventory(c: &Connection, app: Option<&str>) -> Result<Vec<wire::VolumeStatus>> {
    use wire::VolumeState as S;
    let mut out = Vec::new();
    for row in query(c, "WHERE ?1 IS NULL OR app=?1 ORDER BY volume_id", &[&app])? {
        out.push(status_of_row(c, &row)?);
    }
    let mut st = c.prepare_cached(
        "SELECT volume_id,instance,app,name,incarnation,machine,zone,removed_at,deleting
        FROM local_disk WHERE ?1 IS NULL OR app=?1 ORDER BY volume_id",
    )?;
    let mut rows = st.query([app])?;
    while let Some(r) = rows.next()? {
        let instance = r
            .get::<_, String>(1)?
            .parse::<InstanceId>()
            .map_err(|_| Error::internal("invalid local volume slot"))?;
        let owner: String = r.get(2)?;
        let name: String = r.get(3)?;
        let machine: String = r.get(5)?;
        let home = db::get_machine(
            c,
            machine
                .parse()
                .map_err(|_| Error::internal("invalid local volume home"))?,
        )?;
        let removed = r.get::<_, Option<i64>>(7)?.is_some();
        let deleting: bool = r.get(8)?;
        let state = if deleting {
            S::Deleting
        } else if removed {
            S::Retained
        } else if home.is_none() {
            S::Pending
        } else if db::allocs_of_instance(c, &instance)?.is_empty() {
            S::Detached
        } else {
            S::Available
        };
        // A machine that is gone holds only the slots of declared volumes (FT-304, the others
        // went with it); one that is a member but not reachable may come back.
        let message = match &home {
            None => Some(format!(
                "its data was on machine {machine}, which is gone from the cluster; its slot \
                 stays pending until the volume (or its app) is removed and declared again, \
                 which starts it with an empty volume"
            )),
            Some(m) if !m.reachable => Some(if deleting {
                format!("cleanup pending on unavailable machine {machine}")
            } else {
                format!("data pinned to unavailable machine {machine}")
            }),
            Some(_) => None,
        };
        out.push(wire::VolumeStatus {
            volume_id: r.get(0)?,
            kind: wire::VolumeType::Local,
            app_incarnation: db::u(r.get(4)?),
            request_id: None,
            size_bytes: declared_size(c, &owner, &name)?,
            app_id: owner,
            name,
            slot: Some(instance.ordinal),
            backing: wire::VolumeBacking::Local,
            external_id: None,
            zone: r.get(6)?,
            machine_id: Some(machine),
            state,
            message,
        });
    }
    let decls = match app {
        Some(a) => super::deploy::load_decl(c, a)?.into_iter().collect(),
        None => super::deploy::list_decls(c, "", &[], u32::MAX)?,
    };
    for d in decls {
        let spec: wire::App = wire::from_value(&d.declared)?;
        let declared: Vec<(String, Option<u64>)> = spec
            .volumes
            .into_values()
            .filter(|v| v.kind == wire::VolumeType::Ephemeral)
            .map(|v| (v.name, v.size))
            .collect();
        for a in db::allocs_with_prefix(c, &format!("{}/{MAIN_POD}/", d.app))? {
            // (1.2.12) A pod of an older version has the volumes of that version.
            let volumes = match steps::template(c, &d.app, MAIN_POD, a.generation)? {
                Some(before) => ephemeral(c, &d.app, &before.pod)?,
                None => declared.clone(),
            };
            for (name, size_bytes) in volumes {
                let id = local_volume_id(
                    &format!("scratch:{}:{}", d.app, a.allocated_at),
                    &name,
                    Some(a.instance.ordinal),
                );
                out.push(wire::VolumeStatus {
                    volume_id: id,
                    kind: wire::VolumeType::Ephemeral,
                    app_incarnation: d.incarnation,
                    request_id: None,
                    size_bytes,
                    app_id: d.app.clone(),
                    name,
                    slot: Some(a.instance.ordinal),
                    backing: wire::VolumeBacking::Local,
                    external_id: None,
                    zone: None,
                    machine_id: Some(a.machine.to_string()),
                    state: S::Available,
                    message: None,
                });
            }
        }
    }
    Ok(out)
}

/// The ephemeral volumes that `pod` mounts, each with its size.
fn ephemeral(c: &Connection, app: &str, pod: &Pod) -> Result<Vec<(String, Option<u64>)>> {
    let mut out = Vec::new();
    for mount in &pod.mounts {
        if let Some((v, _)) = db::get_typed::<Volume>(c, Kind::Volume, app, &mount.volume)?
            && v.kind == VolumeType::Ephemeral
        {
            out.push((v.name, v.size.and_then(|s| parse_bytes(&s).ok())));
        }
    }
    Ok(out)
}

pub(crate) fn status(
    c: &Connection,
    app: &str,
    name: &str,
) -> Result<Option<Vec<wire::VolumeStatus>>> {
    let mut rows = inventory(c, Some(app))?;
    rows.retain(|v| v.name == name);
    rows.sort_by_key(|v| v.slot);
    Ok((!rows.is_empty() || entry(c, app, name)?.is_some()).then_some(rows))
}

/// View section `provisioned_volumes` of `machine`: the provisioned volumes its pods mount (by app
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
            ebs_create: None,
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
        if let Some(id) = v.external_id.as_deref().filter(|s| s.starts_with("vol-")) {
            v.ebs_create = c.prepare_cached("SELECT CASE WHEN spent=0 AND EXISTS(
                    SELECT 1 FROM volume_operation o WHERE o.request_id=e.request_id AND current=1 AND volume_id=?2)
                    THEN request_id ELSE '' END FROM ebs_create e WHERE external_id=?1")?
                .query_row(params![id, v.volume_id], |r| r.get(0)).optional()?;
        }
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

#[cfg(test)]
mod tests {
    use super::*;

    /// FT-304: removing a local volume (or its app) drops at once, whatever `retain` says, the
    /// disks of machines that are gone; a disk on a member stays `retained` or `deleting`.
    #[test]
    fn removal_forgets_the_disks_of_machines_that_are_gone() {
        let c = Connection::open_in_memory().unwrap();
        c.execute_batch(super::super::schema::STATE_DB).unwrap();
        c.execute(
            "INSERT INTO machine (id, info, state, changed_at) VALUES ('0000000000000002', '{}', 'active', 0)",
            [],
        )
        .unwrap();
        for app in ["keep", "drop"] {
            for (slot, machine) in [(0, "0000000000000002"), (1, "0000000000000003")] {
                let instance = format!("{app}/{MAIN_POD}/{slot}");
                c.execute(
                    "INSERT INTO local_disk (volume_id, instance, app, name, incarnation, machine)
                     VALUES (?1, ?2, ?3, 'data', 1, ?4)",
                    params![format!("v-{app}-{slot}"), instance, app, machine],
                )
                .unwrap();
                c.execute(
                    "INSERT INTO volume_home (instance, scope, volume, machine) VALUES (?1, ?2, 'data', ?3)",
                    params![instance, app, machine],
                )
                .unwrap();
            }
        }
        let ctx = Ctx {
            c: &c,
            idx: 7,
            term: 1,
            membership_idx: None,
            at: 1_000,
            batch: None,
            allocations: Default::default(),
        };
        volume_removed(&ctx, "keep", "data", true).unwrap();
        volume_removed(&ctx, "drop", "data", false).unwrap();
        let rows = |table: &str| -> Vec<String> {
            c.prepare(&format!(
                "SELECT instance || ' ' || machine FROM {table} ORDER BY 1"
            ))
            .unwrap()
            .query_map([], |r| r.get(0))
            .unwrap()
            .collect::<rusqlite::Result<_>>()
            .unwrap()
        };
        let left = vec![
            format!("drop/{MAIN_POD}/0 0000000000000002"),
            format!("keep/{MAIN_POD}/0 0000000000000002"),
        ];
        assert_eq!(rows("local_disk"), left);
        assert_eq!(rows("volume_home"), left);
        let marks: Vec<(String, bool, bool)> = c
            .prepare("SELECT app, removed_at IS NOT NULL, deleting FROM local_disk ORDER BY app")
            .unwrap()
            .query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))
            .unwrap()
            .collect::<rusqlite::Result<_>>()
            .unwrap();
        assert_eq!(
            marks,
            [("drop".into(), true, true), ("keep".into(), true, false)],
            "the disks on the member are deleting and retained"
        );
    }
}
