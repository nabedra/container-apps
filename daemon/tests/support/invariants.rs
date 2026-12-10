//! Invariant checkers, named exactly as the spec properties (plan, scenario register).
//! Committed state is read through the admin API; physical state (what containers exist)
//! through the shared [`FakeWorld`]. Each returns `Err(description)` on a violation.

use super::api::{Admin, InstanceView};
use super::fakes::{FakeContainer, FakeWorld, Op};
use nabedra_container_apps::types::*;
use std::collections::{BTreeMap, BTreeSet};

/// Committed placement read through the API: every pod's instances, plus the blueprint and
/// the machines they were read against.
#[derive(Clone, Debug)]
pub struct Committed {
    pub blueprint: Blueprint,
    pub machines: Vec<MachineRecord>,
    /// (app, pod) -> instances.
    pub instances: BTreeMap<(String, String), Vec<InstanceView>>,
}

pub async fn read_committed(admin: &Admin) -> Result<Committed, String> {
    let blueprint = admin.blueprint().await.map_err(|e| e.to_string())?;
    let machines = admin.machines().await.map_err(|e| e.to_string())?;
    let mut instances = BTreeMap::new();
    for app in &blueprint.apps {
        for pod in &app.pods {
            let list = admin
                .instances(&app.name, &pod.name)
                .await
                .map_err(|e| e.to_string())?;
            instances.insert((app.name.clone(), pod.name.clone()), list);
        }
    }
    Ok(Committed {
        blueprint,
        machines,
        instances,
    })
}

/// Requested cpu (millicores) and memory (bytes) of a pod: `requests`, else the simple form.
pub fn pod_request(pod: &Pod) -> (u64, u64) {
    let Some(r) = &pod.resources else {
        return (0, 0);
    };
    let cpu = r
        .requests
        .as_ref()
        .and_then(|q| q.cpu)
        .or(r.cpu)
        .map(cpu_milli)
        .unwrap_or(0);
    let mem = r
        .requests
        .as_ref()
        .and_then(|q| q.memory.clone())
        .or(r.memory.clone())
        .and_then(|m| parse_bytes(&m).ok())
        .unwrap_or(0);
    (cpu, mem)
}

fn find_pod<'a>(bp: &'a Blueprint, app: &str, pod: &str) -> Option<(&'a App, &'a Pod)> {
    let a = bp.apps.iter().find(|a| a.name == app)?;
    let p = a.pods.iter().find(|p| p.name == pod)?;
    Some((a, p))
}

fn placement_of(app: &App, pod: &Pod) -> nabedra_container_apps::types::Placement {
    pod.placement
        .clone()
        .unwrap_or_else(|| app.placement.clone())
}

/// G05: on every machine, the requests of the instances placed there fit its allocatable.
pub fn G05_NoOverCapacity(p: &Committed) -> Result<(), String> {
    let mut used: BTreeMap<MachineId, (u64, u64)> = BTreeMap::new();
    for ((app, pod), list) in &p.instances {
        let Some((_, spec)) = find_pod(&p.blueprint, app, pod) else {
            continue;
        };
        let (cpu, mem) = pod_request(spec);
        for i in list {
            if let Some(m) = i.machine {
                let e = used.entry(m).or_default();
                e.0 += cpu;
                e.1 += mem;
            }
        }
    }
    for m in &p.machines {
        let (cpu, mem) = used.get(&m.id).copied().unwrap_or_default();
        let a = m.info.allocatable;
        if cpu > a.cpu_milli || mem > a.memory_bytes {
            return Err(format!(
                "machine {} holds cpu {cpu}m / {}m, memory {mem} / {}",
                m.id, a.cpu_milli, a.memory_bytes
            ));
        }
    }
    Ok(())
}

/// G04: one authoritative owner per allocation. Allocation rows are keyed by (instance,
/// generation): one (instance, generation) has one owner, and an instance has at most two
/// rows (old and new generation during a rolling update).
pub fn G04_SingleOwner(p: &Committed) -> Result<(), String> {
    for ((app, pod), list) in &p.instances {
        let mut seen: BTreeMap<(&str, u64), Option<MachineId>> = BTreeMap::new();
        let mut rows: BTreeMap<&str, usize> = BTreeMap::new();
        for i in list {
            if let Some(prev) = seen.insert((&i.name, i.generation), i.machine) {
                return Err(format!(
                    "{app}/{pod}: {} generation {} listed twice (owners {prev:?} and {:?})",
                    i.name, i.generation, i.machine
                ));
            }
            *rows.entry(&i.name).or_default() += 1;
        }
        if let Some((name, n)) = rows.iter().find(|(_, n)| **n > 2) {
            return Err(format!("{app}/{pod}: {name} has {n} allocation rows"));
        }
    }
    Ok(())
}

/// G06: `app` isolation: machines hosting the app host no other app; `pod` isolation:
/// machines hosting the pod host no other pod.
pub fn G06_IsolationHeld(p: &Committed) -> Result<(), String> {
    let mut on: BTreeMap<MachineId, BTreeSet<(String, String)>> = BTreeMap::new();
    for ((app, pod), list) in &p.instances {
        for i in list {
            if let Some(m) = i.machine {
                on.entry(m).or_default().insert((app.clone(), pod.clone()));
            }
        }
    }
    for (m, pods) in &on {
        for (app, pod) in pods {
            let Some((a, s)) = find_pod(&p.blueprint, app, pod) else {
                continue;
            };
            match placement_of(a, s).isolation {
                Isolation::Shared => {}
                Isolation::App => {
                    if let Some(o) = pods.iter().find(|(oa, _)| oa != app) {
                        return Err(format!(
                            "machine {m}: app {app} is app-isolated but {}/{} runs there",
                            o.0, o.1
                        ));
                    }
                }
                Isolation::Pod => {
                    if let Some(o) = pods.iter().find(|o| (&o.0, &o.1) != (app, pod)) {
                        return Err(format!(
                            "machine {m}: {app}/{pod} is pod-isolated but {}/{} runs there",
                            o.0, o.1
                        ));
                    }
                }
            }
        }
    }
    Ok(())
}

/// G22: every instance of a pod at one generation runs the same image digest, in committed
/// state and in the containers that exist.
pub fn G22_OneDigestPerGeneration(p: &Committed, world: &FakeWorld) -> Result<(), String> {
    for ((app, pod), list) in &p.instances {
        let mut by_gen: BTreeMap<u64, BTreeSet<String>> = BTreeMap::new();
        for i in list {
            if let Some(d) = &i.digest {
                by_gen.entry(i.generation).or_default().insert(d.clone());
            }
        }
        for (g, ds) in &by_gen {
            if ds.len() > 1 {
                return Err(format!("{app}/{pod} generation {g} has digests {ds:?}"));
            }
        }
    }
    physical_one_digest_per_generation(world)
}

/// The containers half of G22: (app, pod, generation) -> one digest across every machine.
pub fn physical_one_digest_per_generation(world: &FakeWorld) -> Result<(), String> {
    let mut by: BTreeMap<(String, u64), BTreeSet<String>> = BTreeMap::new();
    for c in world.containers() {
        if c.op().as_deref() != Some("instance") {
            continue;
        }
        let (Some(alloc), Some(g), Some(d)) = (c.alloc(), c.generation(), c.digest.clone()) else {
            continue;
        };
        let pod = alloc
            .rsplit_once('/')
            .map(|(p, _)| p.to_string())
            .unwrap_or(alloc);
        by.entry((pod, g)).or_default().insert(d.0);
    }
    for ((pod, g), ds) in by {
        if ds.len() > 1 {
            return Err(format!(
                "containers of {pod} generation {g} use digests {ds:?}"
            ));
        }
    }
    Ok(())
}

/// G08: no machine ever holds two live containers for one (allocation, generation).
pub fn G08_NoDuplicateContainer(world: &FakeWorld) -> Result<(), String> {
    let mut live: BTreeMap<(usize, String, u64), Vec<String>> = BTreeMap::new();
    for c in world.live_containers() {
        if let (Some(a), Some(g)) = (c.alloc(), c.generation()) {
            live.entry((c.machine, a, g))
                .or_default()
                .push(c.id.clone());
        }
    }
    for ((m, a, g), ids) in live {
        if ids.len() > 1 {
            return Err(format!("machine {m} holds {ids:?} for {a} generation {g}"));
        }
    }
    Ok(())
}

/// G07: a stateful ordinal never ran on two machines at once (`instances` are `app/pod/n`).
pub fn G07_NoConcurrentStatefulWriter(
    world: &FakeWorld,
    instances: &[String],
) -> Result<(), String> {
    for i in instances {
        let n = world.max_running(i);
        if n > 1 {
            return Err(format!("{i} ran {n} copies at once"));
        }
    }
    Ok(())
}

/// A10: no container was stopped or removed among `calls` (taken while quorum was lost).
pub fn NoStopWithoutCommit(calls: &[super::fakes::Call]) -> Result<(), String> {
    match calls
        .iter()
        .find(|c| matches!(c.op, Op::Stop | Op::Remove) && c.alloc.is_some())
    {
        Some(c) => Err(format!(
            "machine {} {:?} {:?} without a committed release",
            c.machine, c.op, c.container
        )),
        None => Ok(()),
    }
}

/// A03: no instance sits on a machine that is not eligible, unless it was there before the
/// machine became ineligible (`before`: instance names per machine when it changed).
pub fn NoAllocationOnIneligibleMachine(
    p: &Committed,
    machine: MachineId,
    before: &BTreeSet<String>,
) -> Result<(), String> {
    for ((app, _), list) in &p.instances {
        for i in list {
            if i.machine == Some(machine) && !before.contains(&format!("{app}/{}", i.name)) {
                return Err(format!(
                    "{app}/{} was placed on ineligible machine {machine}",
                    i.name
                ));
            }
        }
    }
    Ok(())
}

/// A13: during a rolling update the surge is one allocation: ordinals never exceed
/// `replicas`, at most one instance of the pod has two rows (old and new generation) at a
/// time, so the rows never exceed `replicas + 1`.
pub fn AtMostOneSurge(p: &Committed, app: &str, pod: &str) -> Result<(), String> {
    let Some((_, spec)) = find_pod(&p.blueprint, app, pod) else {
        return Ok(());
    };
    let empty = Vec::new();
    let list = p
        .instances
        .get(&(app.to_string(), pod.to_string()))
        .unwrap_or(&empty);
    let mut rows: BTreeMap<&str, usize> = BTreeMap::new();
    for i in list {
        *rows.entry(&i.name).or_default() += 1;
    }
    let ordinals = rows.len();
    let doubled = rows.values().filter(|n| **n > 1).count();
    if ordinals > spec.replicas as usize {
        return Err(format!(
            "{app}/{pod} has {ordinals} ordinals for {} replicas",
            spec.replicas
        ));
    }
    if doubled > 1 || list.len() > spec.replicas as usize + 1 {
        return Err(format!(
            "{app}/{pod} surges {doubled} instances ({} rows for {} replicas)",
            list.len(),
            spec.replicas
        ));
    }
    Ok(())
}

/// A12 (1.1.0): one shortage episode of `pending_pods` pods is announced by exactly one
/// `capacity.needed` event in `events` (docs/api/v2.md §12.2: it names the pending pods in
/// aggregate, not by instance, and is only repeated on growth, on a join with the shortage
/// unresolved and every `capacity_repeat`).
pub fn OneCapacityEventPerShortage(events: &[Event], pending_pods: u64) -> Result<(), String> {
    let needed: Vec<_> = events
        .iter()
        .filter(|e| e.event_type == event_type::CAPACITY_NEEDED)
        .collect();
    if needed.len() != 1 {
        return Err(format!("{} capacity.needed events", needed.len()));
    }
    if needed[0].data["pending_pods"] != pending_pods {
        return Err(format!(
            "capacity.needed names {} pending pods, expected {pending_pods}: {}",
            needed[0].data["pending_pods"], needed[0].data
        ));
    }
    Ok(())
}

/// A14: no container of a dependent pod started before a container of its dependency did.
pub fn DependsOnOrder(world: &FakeWorld, dependency: &str, dependent: &str) -> Result<(), String> {
    let calls = world.calls();
    let first = |prefix: &str| {
        calls
            .iter()
            .find(|c| {
                c.op == Op::Start && c.alloc.as_deref().is_some_and(|a| a.starts_with(prefix))
            })
            .map(|c| c.seq)
    };
    match (first(dependency), first(dependent)) {
        (_, None) => Ok(()),
        (None, Some(_)) => Err(format!("{dependent} started and {dependency} never did")),
        (Some(a), Some(b)) if b < a => Err(format!("{dependent} started before {dependency}")),
        _ => Ok(()),
    }
}

/// Containers of `prefix` that are running anywhere.
pub fn running_of(world: &FakeWorld, prefix: &str) -> Vec<FakeContainer> {
    world.running_of(prefix)
}
