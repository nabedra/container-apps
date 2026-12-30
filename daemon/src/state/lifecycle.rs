//! Committed application edges. The markers share the transaction with the cause and event.

use super::{apply::Ctx, db, deploy::MAIN_POD, steps::Stage};
use crate::error::{Error, Result};
use crate::types::*;
use rusqlite::{Connection, OptionalExtension, params};
use std::collections::{BTreeMap, BTreeSet};

struct PodTarget {
    generation: u64,
    replicas: u32,
}

type Pods = BTreeMap<String, PodTarget>;

fn desired(c: &Connection, app: &str) -> Result<Option<(bool, Pods)>> {
    let Some((app_spec, _)) = db::get_typed::<App>(c, Kind::App, "", app)? else {
        return Ok(None);
    };
    let mut pods = Pods::new();
    if let Some((pod, generation)) = db::get_typed::<Pod>(c, Kind::Pod, app, MAIN_POD)? {
        pods.insert(
            MAIN_POD.to_owned(),
            PodTarget {
                generation,
                replicas: if app_spec.stopped { 0 } else { pod.replicas },
            },
        );
    }
    Ok(Some((app_spec.stopped, pods)))
}

#[derive(Default)]
struct ObservedPod {
    /// Rows still `active`: not yet given their stop intent.
    running: u64,
    /// Desired slots with a ready copy of any generation.
    serving: BTreeSet<u32>,
    /// Desired slots with a ready copy of the desired generation. Slots, not rows: while a
    /// drain moves a slot (decision 24) it has two copies of one generation, and the app is
    /// ready when every slot has a ready copy, whichever copy that is.
    ready: BTreeSet<u32>,
    /// Desired slots with a copy of any generation committed `ready` or `failed` (on any
    /// machine): a new slot counts for `degraded` from this report on (decision 61).
    reported: BTreeSet<u32>,
}

#[derive(Default)]
struct Observed(BTreeMap<String, ObservedPod>);

impl Observed {
    fn running(&self) -> u64 {
        self.0.values().map(|p| p.running).sum()
    }

    fn ready(&self, desired: &Pods) -> bool {
        desired.values().any(|pod| pod.replicas > 0) && self.ready_for(desired)
    }

    fn ready_for(&self, desired: &Pods) -> bool {
        desired.iter().all(|(name, pod)| {
            pod.replicas == 0
                || self
                    .0
                    .get(name)
                    .is_some_and(|p| p.ready.len() as u64 == u64::from(pod.replicas))
        })
    }

    /// Whether every desired slot has a ready copy on a reachable machine, a new slot that has
    /// not reported ready or failed yet (`fresh`, decision 61) excepted.
    fn serving(&self, desired: &Pods, fresh: &NewSlots) -> bool {
        desired.iter().all(|(name, pod)| {
            let served = self.0.get(name).map(|p| &p.serving);
            let new = fresh.get(name);
            (0..pod.replicas).all(|o| {
                served.is_some_and(|s| s.contains(&o)) || new.is_some_and(|n| n.contains_key(&o))
            })
        })
    }

    /// Desired slots with a ready copy on a reachable machine: of the desired generation
    /// (`current`), or of any generation.
    fn slots(&self, desired: &Pods, current: bool) -> u64 {
        desired
            .keys()
            .filter_map(|name| self.0.get(name))
            .map(|p| {
                if current {
                    p.ready.len() as u64
                } else {
                    p.serving.len() as u64
                }
            })
            .sum()
    }
}

/// Which copies serve while a rollout with steps is not over (1.2.12): the version before has all
/// its pods for the visitors it still has, and serves nobody once it is only kept.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Serves {
    Every,
    UpTo(u64),
    After(u64),
}

impl Serves {
    fn now(c: &Connection, app: &str, desired: &Pods) -> Result<Self> {
        let current = desired.get(MAIN_POD).map_or(0, |p| p.generation);
        let versions = super::steps::of(c, app, MAIN_POD)?;
        Ok(
            match versions.map(|v| (v.stage(current), v.trial.reserve)) {
                Some((Stage::Steps, reserve)) => Serves::UpTo(reserve),
                Some((Stage::Kept, reserve)) => Serves::After(reserve),
                _ => Serves::Every,
            },
        )
    }

    fn includes(self, generation: u64) -> bool {
        match self {
            Serves::Every => true,
            Serves::UpTo(last) => generation <= last,
            Serves::After(last) => generation > last,
        }
    }

    fn at_a_step(self) -> bool {
        matches!(self, Serves::UpTo(_))
    }
}

fn actual(c: &Connection, app: &str, desired: &Pods, serves: Serves) -> Result<Observed> {
    let prefix = format!("{app}/{MAIN_POD}/");
    let end = format!("{app}/{MAIN_POD}0");
    let mut stmt = c.prepare_cached(
        "SELECT a.instance, a.generation, a.state, a.status, COALESCE(m.reachable, 0)
         FROM allocation a LEFT JOIN machine m ON m.id = a.machine
         WHERE a.instance >= ?1 AND a.instance < ?2",
    )?;
    let mut rows = stmt.query(params![prefix, end])?;
    let mut saw = Observed::default();
    while let Some(row) = rows.next()? {
        let instance = row.get_ref(0)?.as_str().map_err(Error::internal)?;
        let ordinal = instance[prefix.len()..]
            .parse::<u32>()
            .map_err(Error::internal)?;
        let pod = MAIN_POD;
        if !saw.0.contains_key(pod) {
            saw.0.insert(pod.to_owned(), ObservedPod::default());
        }
        let p = saw.0.get_mut(pod).expect("observed pod was inserted");
        let active = row.get_ref(2)?.as_str().map_err(Error::internal)? == "active";
        p.running += u64::from(active);
        let Some(target) = desired.get(pod).filter(|target| ordinal < target.replicas) else {
            continue;
        };
        if !active {
            continue;
        }
        let status = row.get_ref(3)?.as_str().map_err(Error::internal)?;
        if status == "ready" || status == "failed" {
            p.reported.insert(ordinal);
        }
        let ready = status == "ready" && row.get::<_, bool>(4)?;
        let generation = db::u(row.get(1)?);
        if ready && serves.includes(generation) {
            p.serving.insert(ordinal);
        }
        if ready && generation == target.generation {
            p.ready.insert(ordinal);
        }
    }
    Ok(saw)
}

fn scopes(c: &Connection) -> Result<BTreeSet<String>> {
    let mut stmt = c.prepare_cached(
        "SELECT name FROM resource WHERE kind = 'app' AND app = ''
         UNION SELECT substr(instance, 1, instr(instance, '/') - 1) FROM allocation
         UNION SELECT app FROM lifecycle_app",
    )?;
    let names = stmt
        .query_map([], |row| row.get(0))?
        .collect::<rusqlite::Result<_>>()?;
    Ok(names)
}

fn phase(c: &Connection, app: &str) -> Result<Option<String>> {
    Ok(
        c.prepare_cached("SELECT phase FROM lifecycle_app WHERE app = ?1")?
            .query_row([app], |row| row.get(0))
            .optional()?,
    )
}

fn save_phase(c: &Connection, app: &str, phase: &str) -> Result<()> {
    c.prepare_cached(
        "INSERT INTO lifecycle_app (app, phase) VALUES (?1, ?2)
         ON CONFLICT(app) DO UPDATE SET phase = excluded.phase",
    )?
    .execute(params![app, phase])?;
    Ok(())
}

fn observe_app(
    ctx: &Ctx<'_>,
    app: &str,
    stopped: bool,
    pods: &Pods,
    seen: &Observed,
    serves: Serves,
) -> Result<()> {
    let prior = phase(ctx.c, app)?;
    let was_degraded = matches!(prior.as_deref(), Some(DEGRADED | SHORT));
    let desired_replicas = pods.values().any(|pod| pod.replicas > 0);
    // A stopped app is `stopped` once every pod has its committed stop intent (no `active`
    // row left), the moment `apps.status` reports no running pod. Waiting for the machines
    // to confirm the containers gone instead (up to the 30 s SIGTERM grace on a real Docker
    // engine) lost the event whenever the app was started again within that grace.
    // Decision 47: a ready app that loses a slot's ready pod (its container failed, its
    // machine is committed unreachable or was removed) is `degraded`, once, until every slot
    // has a ready pod of the desired generation on a reachable machine again (`app.ready`,
    // once). A drain move or a rollout surge keeps every slot served by one of its copies and
    // causes neither event.
    // Decision 61: a slot a raised count added (`lifecycle_new_slot`) counts from its pod's
    // first `ready` or `failed` report on; until then it neither degrades the app nor emits.
    let mut fresh = new_slots(ctx.c, app)?;
    for (name, slots) in fresh.iter_mut() {
        let Some(reported) = seen.0.get(name).map(|p| &p.reported) else {
            continue;
        };
        let counted: Vec<u32> = slots
            .keys()
            .copied()
            .filter(|o| reported.contains(o))
            .collect();
        for o in counted {
            slots.remove(&o);
            ctx.c
                .prepare_cached(
                    "DELETE FROM lifecycle_new_slot WHERE app = ?1 AND pod = ?2 AND ordinal = ?3",
                )?
                .execute(params![app, name, o])?;
        }
    }
    let (next, event) = if stopped && seen.running() == 0 {
        ("stopped", Some(event_type::APP_STOPPED))
    } else if stopped || !desired_replicas {
        ("pending", None)
    } else if (seen.ready(pods)
        && !(was_degraded && (serves.at_a_step() || failed_trial(ctx.c, app, pods)?)))
        || (prior.as_deref() == Some(SHORT) && serves.at_a_step() && seen.serving(pods, &fresh))
    {
        ("ready", Some(event_type::APP_READY))
    } else if prior.as_deref() == Some("ready") {
        if seen.serving(pods, &fresh) {
            ("ready", None)
        } else if serves.at_a_step() {
            (SHORT, Some(event_type::APP_DEGRADED))
        } else {
            (DEGRADED, Some(event_type::APP_DEGRADED))
        }
    } else if let Some(phase) = prior.as_deref().filter(|_| was_degraded) {
        (phase, None)
    } else {
        ("pending", None)
    };
    if prior.as_deref() != Some(next) {
        save_phase(ctx.c, app, next)?;
        if let Some(event) = event {
            // Reuse the slot counts above. A moving slot may have two ready copies.
            let current = event == event_type::APP_READY && !serves.at_a_step();
            let data = app_event(ctx.c, app, event, pods, seen.slots(pods, current), None)?;
            ctx.event(event, data)?;
        }
    }
    Ok(())
}

/// Whether `app` has been ready with the version it has, whatever is wrong with it now.
pub(super) fn was_ready(c: &Connection, app: &str) -> Result<bool> {
    let phase = phase(c, app)?;
    Ok(matches!(
        phase.as_deref(),
        Some("ready" | "stopped" | DEGRADED | SHORT)
    ))
}

/// (1.2.6) The new version of `app` failed its trial, or where its disk is. The version before
/// serves, and the app is degraded until a version passes: its `app.degraded` says what broke.
pub(super) fn trial_failed(ctx: &Ctx<'_>, app: &str, message: &str) -> Result<()> {
    let event = event_type::APP_DEGRADED;
    let (_, pods) = desired(ctx.c, app)?.unwrap_or_default();
    let seen = actual(ctx.c, app, &pods, Serves::now(ctx.c, app, &pods)?)?;
    let ready = seen.slots(&pods, false);
    let data = app_event(ctx.c, app, event, &pods, ready, Some(message))?;
    save_phase(ctx.c, app, DEGRADED)?;
    ctx.event(event, data)?;
    Ok(())
}

fn app_event(
    c: &Connection,
    app: &str,
    event: &str,
    pods: &Pods,
    ready: u64,
    failure: Option<&str>,
) -> Result<serde_json::Value> {
    if event == event_type::APP_STOPPED {
        return Ok(serde_json::json!({ "app_id": app }));
    }
    let generation = pods.get(MAIN_POD).map_or(0, |p| p.generation);
    let mut data = serde_json::json!({
        "app_id": app, "generation": generation, "ready_pods": ready
    });
    if event == event_type::APP_DEGRADED {
        let desired = pods.get(MAIN_POD).map_or(0, |p| u64::from(p.replicas));
        data["desired_pods"] = serde_json::json!(desired);
        data["message"] = serde_json::Value::String(match failure {
            Some(message) => message.to_owned(),
            None => degraded_message(c, app, ready, desired)?,
        });
    }
    Ok(data)
}

/// Whether the wanted version of a pod failed its trial: its pods may well be ready.
fn failed_trial(c: &Connection, app: &str, pods: &Pods) -> Result<bool> {
    for (name, target) in pods {
        let trial = super::trial::trials(c, Some((app, name)))?.pop();
        if trial.is_some_and(|(_, t)| t.failed >= target.generation) {
            return Ok(true);
        }
    }
    Ok(false)
}

/// The committed phase of an app that emitted `app.degraded` and not yet `app.ready`.
const DEGRADED: &str = "degraded";

/// (1.2.12) The same, when the version before lost a pod at a step of a rollout: the app is ready
/// again with that pod, days before the rollout may be over.
const SHORT: &str = "degraded at a step";

/// Pod name -> the new slots of that pod (ordinal -> added by the autoscaler).
type NewSlots = BTreeMap<String, BTreeMap<u32, bool>>;

/// The slots of `app` that a raised count added and whose pod has not reported `ready` or
/// `failed` yet (decision 61). Committed state, so a new leader reads the same.
fn new_slots(c: &Connection, app: &str) -> Result<NewSlots> {
    let mut st = c.prepare_cached(
        "SELECT pod, ordinal, autoscaled FROM lifecycle_new_slot WHERE app = ?1 ORDER BY pod, ordinal",
    )?;
    let mut out = NewSlots::new();
    for row in st.query_map([app], |r| {
        Ok((
            r.get::<_, String>(0)?,
            r.get::<_, i64>(1)?,
            r.get::<_, bool>(2)?,
        ))
    })? {
        let (pod, ordinal, autoscaled) = row?;
        let ordinal = u32::try_from(ordinal).map_err(Error::internal)?;
        out.entry(pod).or_default().insert(ordinal, autoscaled);
    }
    Ok(out)
}

/// Decision 61: the count of `app/pod` was raised from `from` to `to` on an existing pod row:
/// the slots `from..to` are new until their pod first reports `ready` or `failed`.
/// `autoscaled`: the autoscaler raised it (the app keeps its state); else a deploy or a
/// rollback did (the app reads `rolling_out` until the generation has rolled out).
pub(super) fn slots_added(
    c: &Connection,
    app: &str,
    pod: &str,
    from: u32,
    to: u32,
    autoscaled: bool,
) -> Result<()> {
    let mut st = c.prepare_cached(
        "INSERT INTO lifecycle_new_slot (app, pod, ordinal, autoscaled) VALUES (?1, ?2, ?3, ?4)
         ON CONFLICT(app, pod, ordinal) DO UPDATE SET autoscaled = excluded.autoscaled",
    )?;
    for ordinal in from..to {
        st.execute(params![app, pod, ordinal, autoscaled])?;
    }
    Ok(())
}

/// The count of `app/pod` is now `replicas`: the slots it dropped are no longer new slots.
pub(super) fn slots_dropped(c: &Connection, app: &str, pod: &str, replicas: u32) -> Result<()> {
    c.prepare_cached(
        "DELETE FROM lifecycle_new_slot WHERE app = ?1 AND pod = ?2 AND ordinal >= ?3",
    )?
    .execute(params![app, pod, replicas])?;
    Ok(())
}

/// `app` has no pod row of its own (created or removed): no slot of it is new.
pub(super) fn forget_new_slots(c: &Connection, app: &str) -> Result<()> {
    c.prepare_cached("DELETE FROM lifecycle_new_slot WHERE app = ?1")?
        .execute([app])?;
    Ok(())
}

/// The new slots of `app/pod` the autoscaler added (decision 61): while only they lack a
/// ready pod, the app keeps its state.
pub(super) fn autoscaled_new_slots(c: &Connection, app: &str, pod: &str) -> Result<BTreeSet<u32>> {
    Ok(new_slots(c, app)?
        .remove(pod)
        .unwrap_or_default()
        .into_iter()
        .filter_map(|(o, autoscaled)| autoscaled.then_some(o))
        .collect())
}

/// Whether `app` is degraded (decision 47): it was ready, lost the ready pod of a slot, and
/// has not had a ready pod of its desired generation on a reachable machine in every slot
/// since.
pub(super) fn degraded(c: &Connection, app: &str) -> Result<bool> {
    Ok(matches!(phase(c, app)?.as_deref(), Some(DEGRADED | SHORT)))
}

/// The `message` of a degraded app (`apps.status` and `app.degraded`, decision 47): how many
/// of its desired pods are ready on reachable machines, and why the others are not: the
/// machines committed unreachable that hold its pods, else the reported reason of a pod of
/// the desired generation that is not ready, else the pods waiting for a machine.
pub(super) fn degraded_message(
    c: &Connection,
    app: &str,
    ready: u64,
    desired: u64,
) -> Result<String> {
    let counts = format!("{ready} of {desired} pods ready");
    Ok(match degraded_cause(c, app)? {
        Some(cause) => format!("{counts}; {cause}"),
        None => counts,
    })
}

fn degraded_cause(c: &Connection, app: &str) -> Result<Option<String>> {
    let allocs: Vec<AllocationRecord> = db::allocs_with_prefix(c, &format!("{app}/"))?
        .into_iter()
        .filter(|a| !a.instance.pod.contains('.') && a.state == AllocationState::Active)
        .collect();
    let mut lost = BTreeSet::new();
    for m in allocs.iter().map(|a| a.machine).collect::<BTreeSet<_>>() {
        if db::get_machine(c, m)?.is_none_or(|rec| !rec.reachable) {
            lost.insert(m.to_string());
        }
    }
    if !lost.is_empty() {
        let names: Vec<String> = lost.into_iter().collect();
        return Ok(Some(if names.len() == 1 {
            format!("machine {} is unreachable", names[0])
        } else {
            format!("machines {} are unreachable", names.join(", "))
        }));
    }
    let Some((stopped, pods)) = desired(c, app)? else {
        return Ok(None);
    };
    if stopped {
        return Ok(None);
    }
    for (name, target) in &pods {
        if let Some(problem) = super::rollout::problem(c, app, name, target.generation)? {
            return Ok(Some(problem));
        }
    }
    let empty: u64 = pods
        .iter()
        .map(|(name, target)| {
            (0..target.replicas)
                .filter(|n| {
                    !allocs
                        .iter()
                        .any(|a| a.instance.pod == *name && a.instance.ordinal == *n)
                })
                .count() as u64
        })
        .sum();
    Ok(match empty {
        0 => None,
        1 => Some("1 pod is waiting for a machine".to_string()),
        n => Some(format!("{n} pods are waiting for a machine")),
    })
}

#[derive(Default)]
struct Dirty {
    apps: BTreeSet<String>,
    machines: BTreeSet<MachineId>,
    all: bool,
}

impl Dirty {
    fn touch(&mut self, command: &Command, outcome: &Outcome) {
        if matches!(outcome, Outcome::Ignored) {
            return;
        }
        match command {
            Command::DeployResources { batch } | Command::Redeploy { batch, .. } => {
                for (kind, d) in &batch.resources {
                    if *kind == crate::types::DeclKind::App {
                        self.apps.insert(d.id.clone());
                    }
                }
            }
            Command::RemoveMachine { .. } | Command::PutSecret { .. } => self.all = true,
            Command::RollbackApp { app, .. }
            | Command::RemoveDecl {
                kind: DeclKind::App,
                id: app,
                ..
            }
            | Command::DisconnectApp { id: app, .. }
            | Command::ScalePod { app, .. }
            | Command::WakeApp { app, .. }
            | Command::SetStopped { app, .. }
            | Command::SetMaxRuntime { app, .. }
            | Command::ExpireApp { app, .. }
            | Command::JudgeTrial { app, .. }
            | Command::SetShare { app, .. }
            | Command::EndKept { app, .. }
            | Command::Restart { app, .. } => {
                self.apps.insert(app.clone());
            }
            Command::RecordPodStart {
                start: PodStartReceipt { instance, .. },
                ..
            }
            | Command::Allocate { instance, .. }
            | Command::AllocateSurge { instance, .. }
            | Command::Release { instance, .. }
            | Command::ReplaceSlot { instance, .. }
            | Command::DiskSlot { instance, .. }
            | Command::ReleaseUnacknowledged { instance, .. }
            | Command::RecordStatus { instance, .. } => {
                if !instance.pod.contains('.') {
                    self.apps.insert(instance.app.clone());
                }
            }
            Command::SetMachineState {
                id,
                reachable: Some(_),
                ..
            } => {
                self.machines.insert(*id);
            }
            _ => {}
        }
    }
}

/// All accepted commands in one Raft entry become visible together. Each dirty app is
/// projected once using an indexed allocation range and one committed read transaction.
pub(super) fn observe(ctx: &Ctx<'_>, command: &Command, outcome: &Outcome) -> Result<()> {
    let mut dirty = Dirty::default();
    if let (Command::Batch { commands }, Outcome::Batch { results }) = (command, outcome) {
        for (command, result) in commands.iter().zip(results) {
            if let Ok(outcome) = result {
                dirty.touch(command, outcome);
            }
        }
    } else {
        dirty.touch(command, outcome);
    }
    if !dirty.all && dirty.apps.is_empty() && dirty.machines.is_empty() {
        return Ok(());
    }
    if dirty.all {
        dirty.apps.extend(scopes(ctx.c)?);
    } else if !dirty.machines.is_empty() {
        let mut statement = ctx.c.prepare_cached(
            "SELECT DISTINCT substr(instance, 1, instr(instance, '/') - 1)
             FROM allocation WHERE machine = ?1",
        )?;
        for id in dirty.machines {
            for app in statement.query_map([id.to_string()], |row| row.get::<_, String>(0))? {
                dirty.apps.insert(app?);
            }
        }
    }
    for app in &dirty.apps {
        if let Some((stopped, pods)) = desired(ctx.c, app)? {
            let serves = Serves::now(ctx.c, app, &pods)?;
            let seen = actual(ctx.c, app, &pods, serves)?;
            observe_app(ctx, app, stopped, &pods, &seen, serves)?;
            super::steps::observe(ctx, app, MAIN_POD)?;
            super::held::release(ctx, app)?;
        } else {
            ctx.c
                .prepare_cached("DELETE FROM lifecycle_app WHERE app = ?1")?
                .execute([app])?;
            forget_new_slots(ctx.c, app)?;
        }
    }
    Ok(())
}
