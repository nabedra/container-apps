//! A zone policy is opt-in. The API resolves the AWS job's subnets before proposal.
//! Apply checks the exact inputs again and derives health only from committed state.

use super::{StateReader, apply::Ctx, db, decl::decl_row, decl_machine_scale, shortage};
use crate::contract::wire;
use crate::types::*;
use crate::{Error, Result};
use rusqlite::{Connection, params};
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};

pub(super) fn configured(c: &Connection) -> Result<Vec<String>> {
    let Some(row) = decl_row(c, "machine_scale", decl_machine_scale::ID)? else {
        return Ok(Vec::new());
    };
    Ok(wire::from_value::<wire::MachineScale>(&row.declared)?.zones)
}

pub(super) fn require_version(info: &MachineInfo) -> Result<()> {
    if !crate::update::release::compare(&info.daemon_version, "1.2.9").is_some_and(|o| o.is_ge()) {
        return Err(Error::conflict(
            "zone placement requires 1.2.9 or later on every controller and worker",
        ));
    }
    Ok(())
}

fn inputs(c: &Connection, batch: &DeploymentBatch) -> Result<Option<ZoneCheck>> {
    let mut selected = None;
    let mut job = None;
    for (kind, d) in &batch.resources {
        match kind {
            DeclKind::MachineScale if d.declared.get("zones").is_some() => {
                selected = Some(wire::from_value::<wire::MachineScale>(&d.declared)?.zones);
            }
            DeclKind::Cron | DeclKind::Webhook
                if d.declared["infrastructure"] == true
                    && super::responders::actions(&d.declared)
                        .any(|a| a == event_type::CAPACITY_NEEDED) =>
            {
                job = Some(d.declared.clone());
            }
            _ => {}
        }
    }
    if selected.is_none() && job.is_none() {
        return Ok(None);
    }
    let zones = match selected {
        Some(zones) => zones,
        None => configured(c)?,
    };
    if zones.is_empty() {
        return Ok(None);
    }
    let missing = || {
        Error::invalid_at(
            "zones",
            "deploy aws.Machines with explicit subnets for every zone",
        )
    };
    let provider = match job {
        Some(job) => job,
        None => {
            let owner = super::responders::provisioner(c)?.ok_or_else(missing)?;
            let id = owner.strip_prefix("job/").ok_or_else(missing)?;
            decl_row(c, "cron", id)?.ok_or_else(missing)?.declared
        }
    };
    let pod = &provider["pod_spec"];
    if pod["command"] != json!(["nca-aws", "machines"])
        || pod["image"].as_str().and_then(crate::builtin::word) != Some("aws")
        || pod["env"]["NCA_AWS_NAT"] == "true"
    {
        return Err(missing());
    }
    let mut subnets = Vec::new();
    for subnet in pod["env"]["NCA_AWS_SUBNETS"]
        .as_str()
        .ok_or_else(missing)?
        .split(',')
    {
        if !subnet
            .strip_prefix("subnet-")
            .is_some_and(|s| !s.is_empty() && s.bytes().all(|b| b.is_ascii_alphanumeric()))
        {
            return Err(missing());
        }
        subnets.push(subnet.to_owned());
    }
    subnets.sort_unstable();
    subnets.dedup();
    if subnets.len() < zones.len() {
        return Err(missing());
    }
    Ok(Some(ZoneCheck { zones, subnets }))
}

impl StateReader {
    pub(crate) fn zone_check(&self, batch: &DeploymentBatch) -> Result<Option<ZoneCheck>> {
        self.read(|c| inputs(c, batch))
    }
}

/// A concurrent change of worker subnets invalidates the lookup. No AWS request
/// runs in apply, on a replay, or for an ordinary app or bounds-only write.
pub(super) fn check_batch(c: &Connection, batch: &DeploymentBatch) -> Result<()> {
    if batch.zone_check != inputs(c, batch)? {
        return Err(Error::conflict(
            "zone or subnet settings changed during verification, deploy again",
        ));
    }
    if batch.zone_check.is_some() {
        for m in db::all_machines(c)? {
            require_version(&m.info)?;
        }
    }
    Ok(())
}

/// Older unzoned clusters retain their worker policy until an owner reserves
/// automatic capacity. Concurrent worker requests must respect that reservation.
pub(super) fn automatic_capacity(ctx: &Ctx<'_>) -> Result<bool> {
    use super::cluster_config::{AUTO_INVITES, get};
    Ok(get(ctx.c, AUTO_INVITES)? == Some(Value::Bool(true))
        || ctx.c.query_row(
            "SELECT EXISTS(SELECT 1 FROM token WHERE scope='join-auto' AND state='active'
             AND uses_left > 0 AND expires_at > ?1
             UNION ALL SELECT 1 FROM machine_placement
             WHERE profile='ingress' AND machine IS NULL AND expires_at > ?1)",
            [ctx.at],
            |r| r.get::<_, bool>(0),
        )?)
}

/// Serialize reservations at invitation activation, including concurrent shortage
/// responders. Registering a worker exchanges one existing reservation for a worker.
pub(super) fn check_room(ctx: &Ctx<'_>, additional: u64, automatic: bool) -> Result<()> {
    if let Some(b) = decl_machine_scale::bounds(ctx.c)? {
        if !automatic && configured(ctx.c)?.is_empty() && !automatic_capacity(ctx)? {
            return Ok(());
        }
        let n = shortage::committed_counts(ctx.c, ctx.at)?;
        if n.workers
            .saturating_add(n.joining)
            .saturating_add(additional)
            > b.max
        {
            return Err(Error::conflict(format!(
                "the cluster is at its maximum of {} workers",
                b.max
            )));
        }
    }
    Ok(())
}

pub(super) fn clear_probes(c: &Connection) -> Result<()> {
    c.execute("DELETE FROM zone_probe WHERE 1", [])?;
    Ok(())
}

pub(super) fn require_probe(ctx: &Ctx<'_>, m: &MachineRecord) -> Result<()> {
    if m.joined
        && crate::proxy::is_ingress(m)
        && !super::machines::is_controller(ctx.c, m.id)?
        && !configured(ctx.c)?.is_empty()
    {
        ctx.c.execute(
            "INSERT OR REPLACE INTO zone_probe (machine,epoch,healthy) VALUES (?1,?2,0)",
            params![m.id.to_string(), db::i(ctx.idx)],
        )?;
    } else {
        ctx.c.execute(
            "DELETE FROM zone_probe WHERE machine=?1",
            [m.id.to_string()],
        )?;
    }
    Ok(())
}

#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Policy {
    pub configured: BTreeSet<String>,
    pub healthy: BTreeSet<String>,
    pub ingress: BTreeSet<MachineId>,
    pub updating: BTreeSet<MachineId>,
}

impl Policy {
    pub fn enabled(&self) -> bool {
        !self.configured.is_empty()
    }

    pub(super) fn read<'a>(
        c: &Connection,
        machines: impl IntoIterator<Item = &'a MachineRecord>,
        controllers: &BTreeSet<MachineId>,
    ) -> Result<Self> {
        let configured: BTreeSet<_> = configured(c)?.into_iter().collect();
        if configured.is_empty() {
            return Ok(Self::default());
        }
        let mut policy = Self {
            healthy: configured.clone(),
            configured,
            ..Self::default()
        };
        let mut st = c.prepare_cached(
            "SELECT machine FROM zone_probe AS z WHERE healthy=1
            AND NOT EXISTS (SELECT 1 FROM ingress_problem AS p WHERE p.machine=z.machine)",
        )?;
        let verified = st
            .query_map([], |r| r.get::<_, String>(0))?
            .collect::<rusqlite::Result<BTreeSet<_>>>()?;
        let mut provided = BTreeSet::new();
        let mut ready = BTreeSet::new();
        for m in machines {
            if !m.joined || controllers.contains(&m.id) || !crate::proxy::is_ingress(m) {
                continue;
            }
            let Some(z) = aws_zone(m) else {
                continue;
            };
            if !policy.configured.contains(z) {
                continue;
            }
            provided.insert(z);
            if m.reachable && verified.contains(&m.id.to_string()) {
                ready.insert(z);
                policy.ingress.insert(m.id);
            }
        }
        // A zone with no machines still belongs to the provider's inventory.
        // Once it has ingress, a fresh positive report is required after every loss.
        for zone in provided.difference(&ready) {
            policy.healthy.remove(*zone);
        }
        let mut st = c.prepare_cached(
            "SELECT machine FROM update_machine WHERE state IN ('preparing','updating')",
        )?;
        for id in st.query_map([], |r| r.get::<_, String>(0))? {
            policy.updating.insert(id?.parse()?);
        }
        Ok(policy)
    }

    pub(super) fn current(c: &Connection) -> Result<Self> {
        if configured(c)?.is_empty() {
            return Ok(Self::default());
        }
        Self::read(c, &db::all_machines(c)?, &super::machines::controllers(c)?)
    }

    /// The empty policy deliberately leaves every pre-1.2.9 placement decision alone.
    pub fn allows(&self, m: &MachineRecord, controller: bool) -> bool {
        !self.enabled()
            || (!controller
                && !self.updating.contains(&m.id)
                && aws_zone(m).is_some_and(|z| self.healthy.contains(z))
                && (!crate::proxy::is_ingress(m) || self.ingress.contains(&m.id)))
    }

    pub fn trial_member(&self, m: &MachineRecord) -> bool {
        !self.enabled() || self.ingress.contains(&m.id)
    }
}

pub(crate) fn aws_zone(m: &MachineRecord) -> Option<&str> {
    (m.info.facts.cloud.as_deref() == Some("aws"))
        .then_some(m.info.facts.zone.as_deref())
        .flatten()
}

/// Recheck a same-generation move in the log. Stateful copies are separately
/// and unconditionally barred by alloc::allocate's one-writer rule.
pub(super) fn can_move(
    c: &Connection,
    old: &AllocationRecord,
    target: &MachineRecord,
    prefix: &str,
) -> Result<bool> {
    let policy = Policy::current(c)?;
    if !policy.enabled() || old.status != CommittedStatus::Ready {
        return Ok(false);
    }
    let Some(source) = db::get_machine(c, old.machine)? else {
        return Ok(false);
    };
    let controller = super::machines::is_controller(c, source.id)?;
    if !policy.allows(&source, controller) {
        return Ok(controller
            || aws_zone(&source) == aws_zone(target)
            || !aws_zone(&source).is_some_and(|z| policy.healthy.contains(z)));
    }
    let mut excess = 0i64;
    for a in db::allocs_with_prefix(c, prefix)? {
        if a.generation != old.generation
            || a.state != AllocationState::Active
            || a.status != CommittedStatus::Ready
        {
            return Ok(false);
        }
        if let Some(m) = db::get_machine(c, a.machine)? {
            excess += i64::from(aws_zone(&m) == aws_zone(&source))
                - i64::from(aws_zone(&m) == aws_zone(target));
        }
    }
    Ok(excess >= 2)
}

/// Every voluntary withdrawal, including an entire trial wave, rechecks
/// replacement readiness and zone coverage in the committing transaction.
/// (1.2.12) A newer version may have its copy in another zone: the zone of `old` was away when it
/// was placed. Two copies would stay for good, and a relocation needs a slot with one.
pub(super) fn can_retire(ctx: &Ctx<'_>, old: &AllocationRecord) -> Result<bool> {
    let c = ctx.c;
    if configured(c)?.is_empty() {
        return Ok(true);
    }
    let i = &old.instance;
    let Some((pod, _)) = db::get_typed::<Pod>(c, Kind::Pod, &i.app, &i.pod)? else {
        return Ok(true);
    };
    let version = super::steps::version_of(c, old)?;
    if i.ordinal >= pod.replicas
        || super::alloc::is_stateful(c, &i.app, version.as_ref().unwrap_or(&pod))?
        || super::steps::only_kept(c, old)?
        // Its slot gets a disk, or had one: nothing may be beside it, whatever its own version has.
        || super::disk_slots::of(c, i)?.is_some()
        || db::get_typed::<App>(c, Kind::App, "", &i.app)?.is_none_or(|(a, _)| a.stopped)
    {
        return Ok(true);
    }
    let Some(source) = db::get_machine(c, old.machine)? else {
        return Ok(true);
    };
    let policy = Policy::current(c)?;
    let source_zone = aws_zone(&source).filter(|z| policy.healthy.contains(*z));
    for a in db::allocs_of_instance(c, i)? {
        if a.allocated_at == old.allocated_at
            || a.state != AllocationState::Active
            || a.status != CommittedStatus::Ready
        {
            continue;
        }
        let Some(m) = db::get_machine(c, a.machine)? else {
            continue;
        };
        if !m.eligible() || !policy.allows(&m, super::machines::is_controller(c, m.id)?) {
            continue;
        }
        let detail = super::rollout::detail_at(c, i, a.generation, a.allocated_at)?;
        if !super::rollout::PodDetail::held(detail.as_ref(), ctx.at) {
            continue;
        }
        if source_zone.is_none()
            || source_zone == aws_zone(&m)
            || super::machines::is_controller(c, source.id)?
            || (a.generation > old.generation && super::steps::known(c)?)
        {
            return Ok(true);
        }
        for other in db::allocs_with_prefix(c, &format!("{}/{}/", i.app, i.pod))? {
            if other.instance != *i
                && other.instance.ordinal < pod.replicas
                && other.state == AllocationState::Active
                && other.status == CommittedStatus::Ready
                && db::get_machine(c, other.machine)?.is_some_and(|m| {
                    m.eligible() && aws_zone(&m) == source_zone && policy.allows(&m, false)
                })
            {
                return Ok(true);
            }
        }
    }
    Ok(false)
}

pub(super) fn status(
    voters: &[MachineId],
    snap: &super::ClusterSnapshot,
    status: &mut Value,
    counts: shortage::Counts,
) -> Result<()> {
    if !snap.zones.enabled() {
        return Ok(());
    }
    let policy = &snap.zones;
    let voting: Vec<_> = snap
        .machines
        .iter()
        .filter(|m| voters.contains(&m.id) && m.joined && m.reachable)
        .collect();
    let domains: BTreeSet<_> = voting
        .iter()
        .filter_map(|m| aws_zone(m))
        .filter(|z| policy.configured.contains(*z))
        .collect();
    let ingress_zones: BTreeSet<_> = snap
        .machines
        .iter()
        .filter(|m| policy.ingress.contains(&m.id))
        .filter_map(aws_zone)
        .collect();
    let mut covered = policy.healthy == policy.configured
        && domains.len() >= 3
        && voting.len() == voters.len()
        && ingress_zones.len() == policy.configured.len();
    let mut apps = json!({});
    let model = crate::scheduler::model::Model::build(snap);
    for p in model.all_pods() {
        let mut ready: BTreeMap<&str, u32> =
            policy.configured.iter().map(|z| (z.as_str(), 0)).collect();
        for ordinal in 0..p.replicas {
            let i = InstanceId::new(p.app, &p.pod.name, ordinal);
            let one = model
                .rows_of(&i)
                .iter()
                .rev()
                .filter(|a| {
                    a.state == AllocationState::Active && a.status == CommittedStatus::Ready
                })
                .filter_map(|a| model.machines.get(&a.machine))
                .filter(|m| m.joined && m.reachable && !snap.controllers.contains(&m.id))
                .find_map(|m| aws_zone(m).filter(|z| policy.healthy.contains(*z)));
            if let Some(z) = one.and_then(|z| ready.get_mut(z)) {
                *z += 1;
            }
        }
        let spread = if p.stateful {
            "disk"
        } else if p.replicas == 0 {
            "sleeping"
        } else if p.replicas == 1 {
            "singleton"
        } else if policy.healthy != policy.configured
            || ready.values().sum::<u32>() != p.replicas
            || ready.values().max().copied().unwrap_or_default()
                > ready.values().min().copied().unwrap_or_default() + 1
        {
            covered = false;
            "degraded"
        } else {
            "covered"
        };
        apps[p.app][&p.pod.name] = json!({"ready":ready,"spread":spread});
    }
    status["zones"] = json!(policy.configured);
    status["impaired_zones"] = json!(
        policy
            .configured
            .difference(&policy.healthy)
            .collect::<Vec<_>>()
    );
    status["votes"] = json!({"available":voting.len(),"total":voters.len()});
    status["capacity"] = json!("unverified");
    status["spread"] = json!(if covered { "covered" } else { "degraded" });
    status["apps"] = apps;
    if counts.workers.saturating_add(counts.joining) >= status["max"].as_u64().unwrap_or(u64::MAX)
        && !crate::scheduler::pending_for_room(snap).is_empty()
    {
        status["problem"] = json!(format!(
            "the cluster is at its maximum of {} workers",
            status["max"]
        ));
    }
    Ok(())
}
