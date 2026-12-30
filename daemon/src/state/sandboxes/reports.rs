//! Placement decisions and authenticated machine acknowledgements.
use super::super::{alloc, quota, sandbox_capacity};
use super::*;
use SandboxState::*;

const NO_STORE: &str = "sandbox store unavailable, check the bucket and controller role";

fn valid_generation(id: &str) -> bool {
    id.len() == 32 && id.bytes().all(|c| c.is_ascii_hexdigit())
}

fn reason(text: &str) -> Result<String> {
    if text.is_empty() || text.len() > 2048 || text.chars().any(char::is_control) {
        return Err(Error::invalid("supply a concise sandbox status reason"));
    }
    Ok(text.to_owned())
}

fn wait(ctx: &Ctx<'_>, mut s: SandboxRecord, why: &str) -> Response {
    if s.state != Pending || s.reason.as_deref() == Some(why) {
        return Ok(Outcome::Ignored);
    }
    s.reason = Some(reason(why)?);
    store(ctx, s, Some(event_type::SANDBOX_WAITING))
}

pub(super) fn place(ctx: &Ctx<'_>, mut s: SandboxRecord, machine: MachineId) -> Response {
    if s.state != Pending || s.machine.is_some_and(|m| m != machine) {
        return Ok(Outcome::Ignored);
    }
    let Some(host) = db::get_machine(ctx.c, machine)? else {
        return Ok(Outcome::Ignored);
    };
    if !host.eligible() || host.info.facts.sandboxes.as_deref() != Some("ready") {
        return Ok(Outcome::Ignored);
    }
    if let Some(id) = &s.fork_of {
        let Some(source) = by_id(ctx.c, id)? else {
            return Err(Error::not_found("sandbox"));
        };
        if source.machine != Some(machine) || source.state != Running || source.task.is_some() {
            return Err(Error::conflict(
                "the source must be running on the destination machine",
            ));
        }
    }
    if let Some(id) = &s.snapshot_id {
        let Some(saved) = snapshot_by_id(ctx.c, id)? else {
            return Err(Error::not_found("sandbox snapshot"));
        };
        if !saved.has_copy() && !saved.machines.contains(&machine) {
            return Err(Error::conflict("choose a machine that holds this snapshot"));
        }
    }
    let previous = s.machine;
    s.machine = Some(machine);
    s.state = Starting;
    if let Some(why) = quota::sandbox_blocked(ctx.c, &s, None)? {
        s.machine = previous;
        s.state = Pending;
        return wait(ctx, s, &why);
    }
    sandbox_capacity::check(ctx.c, &s, machine)?;
    s.incarnation = s
        .incarnation
        .checked_add(1)
        .ok_or_else(|| Error::conflict("sandbox incarnation exhausted"))?;
    s.ip = Some(alloc::pick_address(ctx, machine)?);
    s.reason = None;
    super::super::idle_episodes::end(ctx, machine)?;
    store(ctx, s, Some(event_type::SANDBOX_STARTING))
}

pub(super) fn evict(ctx: &Ctx<'_>, mut s: SandboxRecord) -> Response {
    if !s.can_release() || s.machine.is_none() || s.evicting || config(ctx.c)?.store.is_none() {
        return Ok(Outcome::Ignored);
    }
    // Keep the reservation until the worker has deleted this incarnation.
    s.evicting = true;
    store(ctx, s, Some(event_type::SANDBOX_EVICTING))
}

pub(super) fn apply(ctx: &Ctx<'_>, mut s: SandboxRecord, op: &SandboxOp) -> Response {
    match op {
        SandboxOp::Place { machine, .. } => place(ctx, s, *machine),
        SandboxOp::Waiting { reason, .. } => wait(ctx, s, reason),
        SandboxOp::Evict { .. } => evict(ctx, s),
        SandboxOp::Expire { .. } => {
            if s.spec
                .remove_after
                .is_some_and(|after| ctx.at.saturating_sub(s.used_at) >= after)
            {
                remove(ctx, s)
            } else {
                Ok(Outcome::Ignored)
            }
        }
        SandboxOp::Report {
            machine,
            incarnation,
            report,
            ..
        } => {
            if s.machine != Some(*machine)
                || s.incarnation != *incarnation
                || db::get_machine(ctx.c, *machine)?.is_none()
            {
                return Ok(Outcome::Ignored);
            }
            let kind = match report {
                SandboxReport::Running { ip, restarted } if s.state == Starting => {
                    if ip.is_some() && *ip != s.ip {
                        return Err(Error::conflict("use the assigned sandbox address"));
                    }
                    s.state = Running;
                    if *restarted || s.restore {
                        s.restarted_at = Some(ctx.at);
                    }
                    s.restore = false;
                    s.slept_at = None;
                    s.fork_of = None;
                    s.snapshot_id = None;
                    s.used_at = s.used_at.max(ctx.at);
                    event_type::SANDBOX_RUNNING
                }
                // The time of the use, not of this report. Otherwise each use
                // would move the sleep and removal deadlines by up to a minute.
                SandboxReport::Used { at }
                    if s.state == Running
                        && s.task.is_none()
                        && (*at).min(ctx.at) > s.used_at
                        && ctx.at.saturating_sub(s.used_at) >= 60_000 =>
                {
                    s.used_at = (*at).min(ctx.at);
                    return store(ctx, s, None);
                }
                SandboxReport::Idle
                    if s.state == Running
                        && s.task.is_none()
                        && s.spec
                            .sleep_after
                            .is_some_and(|after| ctx.at.saturating_sub(s.used_at) >= after)
                        && !forking(ctx.c, &s.id)? =>
                {
                    s.task = Some(SandboxTask::Sleep);
                    event_type::SANDBOX_SLEEPING
                }
                SandboxReport::Asleep
                    if s.state == Running && s.task == Some(SandboxTask::Sleep) =>
                {
                    s.state = Asleep;
                    s.slept_at = Some(ctx.at);
                    s.ip = None;
                    s.task = None;
                    // A periodic copy taken while the VM ran never proves that
                    // the final writes are durable. A final Copied acknowledgement
                    // must name the new sleeping version before it can leave.
                    s.copied_at = None;
                    event_type::SANDBOX_ASLEEP
                }
                SandboxReport::Resized if s.state == Running => {
                    let Some(SandboxTask::Resize { cpu, memory, disk }) = s.task.take() else {
                        return Ok(Outcome::Ignored);
                    };
                    s.spec.cpu = cpu;
                    s.spec.memory = memory;
                    s.spec.disk = disk;
                    event_type::SANDBOX_RESIZED
                }
                SandboxReport::Saved {
                    size,
                    stored,
                    generation,
                    bucket,
                } if s.state == Running => {
                    let Some(SandboxTask::Save { id, name }) = s.task.take() else {
                        return Ok(Outcome::Ignored);
                    };
                    let configured = config(ctx.c)?.store.map(|store| store.bucket);
                    if *size == 0
                        || *size > s.spec.disk
                        || *stored != generation.is_some()
                        || generation
                            .as_deref()
                            .is_some_and(|id| !valid_generation(id))
                        || *stored != bucket.is_some()
                        || (*stored && *bucket != configured)
                    {
                        return Err(Error::invalid(
                            "incorrect saved disk size or storage status",
                        ));
                    }
                    let saved = SandboxSnapshot {
                        id,
                        name,
                        requires: s.requires.clone(),
                        labels: s.spec.labels.clone(),
                        size: *size,
                        machines: vec![*machine],
                        stored: *stored,
                        generation: generation.clone(),
                        created_at: ctx.at,
                    };
                    ctx.c.execute(
                        "INSERT INTO sandbox_snapshot(id,name,record) VALUES(?1,?2,?3)",
                        params![saved.id, saved.name, serde_json::to_string(&saved)?],
                    )?;
                    ctx.event(
                        event_type::SANDBOX_SAVED,
                        json!({"id":s.id,"name":s.name,"labels":s.spec.labels,
                        "snapshot":saved.name,"snapshot_id":saved.id,"size":size}),
                    )?;
                    s.reason = (!*stored && configured.is_some()).then(|| {
                        "snapshot saved locally only, check the bucket and controller role".into()
                    });
                    return store(ctx, s, None);
                }
                SandboxReport::Copied {
                    at,
                    generation,
                    bucket,
                } if matches!(s.state, Running | Asleep)
                    && !s.evicting
                    && s.task.is_none()
                    && valid_generation(generation)
                    && *at <= ctx.at
                    && *at >= s.created_at
                    && s.copied_at.is_none_or(|old| old < *at)
                    && config(ctx.c)?
                        .store
                        .is_some_and(|store| store.bucket == *bucket) =>
                {
                    s.copied_at = Some(*at);
                    s.generation = Some(generation.clone());
                    // Keep saying why it sleeps.
                    if s.state == Asleep && s.reason.as_deref() != Some(NO_STORE) {
                        return store(ctx, s, Some(event_type::SANDBOX_COPIED));
                    }
                    event_type::SANDBOX_COPIED
                }
                SandboxReport::CopyFailed
                    if (s.state == Running || (s.state == Asleep && !s.has_copy()))
                        && !s.evicting
                        && s.task.is_none()
                        && config(ctx.c)?.store.is_some() =>
                {
                    if s.reason.as_deref() == Some(NO_STORE) {
                        return Ok(Outcome::Ignored);
                    }
                    s.reason = Some(NO_STORE.into());
                    return store(ctx, s, Some(event_type::SANDBOX_COPY_FAILED));
                }
                SandboxReport::Failed { reason: why, disk }
                    if matches!(s.state, Starting | Running) =>
                {
                    s.reason = Some(reason(why)?);
                    s.ip = None;
                    s.fork_of = None;
                    s.snapshot_id = None;
                    let task = s.task.take();
                    let ran = s.state == Running;
                    // A first start leaves nothing to come back to. After it,
                    // the disk counts. A start from the store has none here yet.
                    if !*disk || s.restore || (!ran && s.incarnation == 1) {
                        s.state = Failed;
                        return store(ctx, s, Some(event_type::SANDBOX_FAILED));
                    }
                    // The disk may have grown already, and it can't shrink.
                    if let Some(SandboxTask::Resize { cpu, memory, disk }) = task {
                        s.spec.cpu = cpu;
                        s.spec.memory = memory;
                        s.spec.disk = disk;
                    }
                    s.slept_at = Some(ctx.at);
                    // The last copy is older than the disk.
                    s.copied_at = None;
                    // One that never sleeps comes back by itself, unless it
                    // ends again within a minute of its last restart.
                    let again = ran
                        && s.spec.sleep_after.is_none()
                        && task != Some(SandboxTask::Sleep)
                        && s.restarted_at
                            .is_none_or(|at| ctx.at.saturating_sub(at) >= 60_000);
                    let kind = if again {
                        s.state = Pending;
                        event_type::SANDBOX_WAKING
                    } else {
                        s.state = Asleep;
                        event_type::SANDBOX_ASLEEP
                    };
                    return store(ctx, s, Some(kind));
                }
                SandboxReport::TaskFailed { reason: why }
                    if s.state == Running && s.task.is_some() =>
                {
                    s.task = None;
                    s.reason = Some(reason(why)?);
                    return store(ctx, s, Some(event_type::SANDBOX_OPERATION_FAILED));
                }
                SandboxReport::Removed if s.state == Removing => return delete(ctx, &s),
                SandboxReport::Removed if s.evicting && s.can_release() => {
                    s.machine = None;
                    s.evicting = false;
                    s.restore = true;
                    event_type::SANDBOX_DETACHED
                }
                _ => return Ok(Outcome::Ignored),
            };
            s.reason = None;
            store(ctx, s, Some(kind))
        }
        SandboxOp::Request { .. } => Err(Error::invalid("expected a sandbox decision")),
    }
}

/// A temporary loss of contact does not transfer a disk. Forced retirement is the
/// existing operator assertion that a machine is stopped. Ordinary retirement may
/// detach an asleep disk only when its final copy has been confirmed.
pub(crate) fn machine_removed(ctx: &Ctx<'_>, machine: MachineId, force: bool) -> Result<()> {
    let ids = ctx
        .c
        .prepare_cached("SELECT id FROM sandbox_holding WHERE machine=?1 ORDER BY id")?
        .query_map([machine.to_string()], |r| r.get::<_, String>(0))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    for id in ids {
        let Some(mut s) = by_id(ctx.c, &id)? else {
            continue;
        };
        if s.state == Removing && (force || !s.stopping_vm) {
            delete(ctx, &s)?;
            continue;
        }
        let can_restore = s.has_copy() && config(ctx.c)?.store.is_some();
        if !force && (s.state != Asleep || !can_restore) {
            return Err(Error::conflict("machine still holds sandbox disks"));
        }
        s.machine = None;
        s.evicting = false;
        s.restore = can_restore;
        s.ip = None;
        s.task = None;
        s.fork_of = None;
        s.snapshot_id = None;
        if can_restore {
            if s.state != Asleep {
                s.state = Pending;
            }
            s.reason = None;
            store(ctx, s, Some(event_type::SANDBOX_DETACHED))?;
        } else {
            s.state = Failed;
            s.reason = Some("the machine was removed without a stored sandbox disk".into());
            store(ctx, s, Some(event_type::SANDBOX_FAILED))?;
        }
    }
    for mut saved in snapshots(ctx.c)? {
        if !saved.machines.contains(&machine) {
            continue;
        }
        saved.machines.retain(|m| *m != machine);
        if !saved.has_copy() && !force {
            return Err(Error::conflict(
                "machine still holds a local sandbox snapshot",
            ));
        }
        if !saved.has_copy() && saved.machines.is_empty() {
            ctx.c
                .execute("DELETE FROM sandbox_snapshot WHERE id=?1", [&saved.id])?;
            ctx.event(
                event_type::SANDBOX_SNAPSHOT_LOST,
                json!({"id":saved.id,"name":saved.name,"labels":saved.labels}),
            )?;
        } else {
            ctx.c.execute(
                "UPDATE sandbox_snapshot SET record=?2 WHERE id=?1",
                params![saved.id, serde_json::to_string(&saved)?],
            )?;
        }
    }
    Ok(())
}
