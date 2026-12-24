//! Committed application edges. The markers share the transaction with the cause and event.

use super::{apply::Ctx, db};
use crate::error::{Error, ErrorCode, Result};
use crate::leader::{LeaderContext, LeaderTask};
use crate::types::*;
use rusqlite::{Connection, OptionalExtension, params};
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet};
use std::time::Duration;

pub(super) fn active(c: &Connection) -> Result<bool> {
    let version = c
        .prepare_cached("SELECT value FROM state_meta WHERE key = 'lifecycle_events'")?
        .query_row([], |row| row.get::<_, i64>(0))
        .optional()?;
    match version {
        None | Some(0) => Ok(false),
        Some(1) => Ok(true),
        Some(_) => Err(Error::unavailable("unsupported lifecycle event protocol")),
    }
}

pub(super) fn activate(ctx: &Ctx<'_>, membership_idx: LogIndex) -> Response {
    if active(ctx.c)? {
        return Ok(Outcome::Ignored);
    }
    if ctx.membership_idx != Some(membership_idx) {
        return Err(Error::conflict("Raft membership changed before activation"));
    }
    // Establish a baseline for existing apps without announcing historical transitions.
    for app in scopes(ctx.c)? {
        let Some((stopped, pods)) = desired(ctx.c, &app)? else {
            continue;
        };
        let status = actual(ctx.c, &app, &pods)?;
        let phase = if stopped && status.running() == 0 {
            "stopped"
        } else if status.ready(&pods) {
            "ready"
        } else {
            "pending"
        };
        save_phase(ctx.c, &app, phase)?;
    }
    db::meta_set(ctx.c, "lifecycle_events", 1)?;
    Ok(Outcome::Done)
}

/// Reuse the authenticated protocol handshake without adding an admin endpoint.
pub(crate) struct ActivationTask;

#[async_trait::async_trait]
impl LeaderTask for ActivationTask {
    fn name(&self) -> &'static str {
        "lifecycle-event-activation"
    }

    fn interval(&self, _cfg: &crate::NodeConfig) -> Duration {
        Duration::from_secs(3)
    }

    async fn tick(&mut self, ctx: &LeaderContext) -> Result<()> {
        if ctx.raft.lifecycle_events_active() {
            return Ok(());
        }
        let Some(membership_idx) = ctx.raft.membership_index() else {
            return Ok(());
        };
        match ctx
            .propose(Command::ActivateLifecycleEvents { membership_idx })
            .await
        {
            Ok(Ok(_)) => Ok(()),
            Ok(Err(e)) | Err(e)
                if matches!(e.code, ErrorCode::Conflict | ErrorCode::Unavailable) =>
            {
                tracing::debug!(error = %e, "lifecycle event activation deferred");
                Ok(())
            }
            Ok(Err(e)) | Err(e) => Err(e),
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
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
    for row in db::list_kind_app(c, Kind::Pod, app)? {
        let pod = db::typed::<Pod>(&row)?;
        pods.insert(
            row.name,
            PodTarget {
                generation: row.generation,
                replicas: if app_spec.stopped || pod.stopped {
                    0
                } else {
                    pod.replicas
                },
            },
        );
    }
    Ok(Some((app_spec.stopped, pods)))
}

#[derive(Default)]
struct ObservedPod {
    rows: u64,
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
    failed: bool,
}

#[derive(Default)]
struct Observed(BTreeMap<String, ObservedPod>);

impl Observed {
    fn rows(&self) -> u64 {
        self.0.values().map(|p| p.rows).sum()
    }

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

fn actual(c: &Connection, app: &str, desired: &Pods) -> Result<Observed> {
    let prefix = format!("{app}/");
    let end = format!("{app}0");
    let mut stmt = c.prepare_cached(
        "SELECT a.instance, a.generation, a.state, a.status, COALESCE(m.reachable, 0)
         FROM allocation a LEFT JOIN machine m ON m.id = a.machine
         WHERE a.instance >= ?1 AND a.instance < ?2",
    )?;
    let mut rows = stmt.query(params![prefix, end])?;
    let mut saw = Observed::default();
    while let Some(row) = rows.next()? {
        let instance = row.get_ref(0)?.as_str().map_err(Error::internal)?;
        let Some((pod, ordinal)) = instance[prefix.len()..].rsplit_once('/') else {
            return Err(Error::internal("bad instance in state.db"));
        };
        // Job attempts use pod names with a dot and are a separate lifecycle.
        if pod.contains('.') {
            continue;
        }
        let ordinal = ordinal.parse::<u32>().map_err(Error::internal)?;
        if !saw.0.contains_key(pod) {
            saw.0.insert(pod.to_owned(), ObservedPod::default());
        }
        let p = saw.0.get_mut(pod).expect("observed pod was inserted");
        p.rows += 1;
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
        if ready {
            p.serving.insert(ordinal);
        }
        if db::u(row.get(1)?) == target.generation {
            if ready {
                p.ready.insert(ordinal);
            }
            p.failed |= status == "failed";
        }
    }
    Ok(saw)
}

fn scopes(c: &Connection) -> Result<BTreeSet<String>> {
    let mut stmt = c.prepare_cached(
        "SELECT name FROM resource WHERE kind = 'app' AND app = ''
         UNION SELECT substr(instance, 1, instr(instance, '/') - 1) FROM allocation
         UNION SELECT app FROM lifecycle_app
         UNION SELECT app FROM lifecycle_target",
    )?;
    let names = stmt
        .query_map([], |row| row.get(0))?
        .collect::<rusqlite::Result<_>>()?;
    Ok(names)
}

/// Capture the effective desired generations of a new immutable revision. A later imperative
/// change cannot make some other generation reconcile this revision.
pub(super) fn set_revision(ctx: &Ctx<'_>, revision: u64) -> Result<()> {
    if !active(ctx.c)? {
        return Ok(());
    }
    let apps = scopes(ctx.c)?;
    ctx.c.execute("DELETE FROM lifecycle_target", [])?;
    ctx.c.execute(
        "INSERT INTO lifecycle_revision (id, revision) VALUES (1, ?1)
         ON CONFLICT(id) DO UPDATE SET revision = excluded.revision, failed = 0, reconciled = 0",
        [db::i(revision)],
    )?;
    let mut insert = ctx
        .c
        .prepare_cached("INSERT INTO lifecycle_target (app, pods) VALUES (?1, ?2)")?;
    for app in apps {
        let pods = desired(ctx.c, &app)?
            .map(|(_, pods)| pods)
            .unwrap_or_default();
        insert.execute(params![app, serde_json::to_string(&pods)?])?;
    }
    Ok(())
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
) -> Result<()> {
    let prior = phase(ctx.c, app)?;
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
    } else if seen.ready(pods)
        && !(prior.as_deref() == Some(DEGRADED) && failed_trial(ctx.c, app, pods)?)
    {
        ("ready", Some(event_type::APP_READY))
    } else if prior.as_deref() == Some("ready") {
        if seen.serving(pods, &fresh) {
            ("ready", None)
        } else {
            (DEGRADED, Some(event_type::APP_DEGRADED))
        }
    } else if prior.as_deref() == Some(DEGRADED) {
        (DEGRADED, None)
    } else {
        ("pending", None)
    };
    if prior.as_deref() != Some(next) {
        save_phase(ctx.c, app, next)?;
        if let Some(event) = event {
            let mut data = super::rollout::app_event_data(ctx.c, event, app)?;
            // The counts of v2.md §12.2 as `apps.status` gives them: ready pods on reachable
            // machines, one per desired slot (a slot being moved has two copies).
            if event == event_type::APP_READY {
                data["ready_pods"] = serde_json::json!(seen.slots(pods, true));
            } else if event == event_type::APP_DEGRADED {
                let ready = seen.slots(pods, false);
                let desired: u64 = pods.values().map(|p| u64::from(p.replicas)).sum();
                data["ready_pods"] = serde_json::json!(ready);
                data["desired_pods"] = serde_json::json!(desired);
                data["message"] = serde_json::json!(degraded_message(ctx.c, app, ready, desired)?);
            }
            ctx.event(event, data)?;
        }
    }
    Ok(())
}

/// (1.2.6) The new version of `app` failed its trial. The version before serves, and the app is
/// degraded until a version passes: its `app.degraded` says what broke.
pub(super) fn trial_failed(ctx: &Ctx<'_>, app: &str, message: &str) -> Result<()> {
    if !active(ctx.c)? {
        return Ok(());
    }
    let event = event_type::APP_DEGRADED;
    let mut data = super::rollout::app_event_data(ctx.c, event, app)?;
    if let Some((_, pods)) = desired(ctx.c, app)? {
        data["ready_pods"] = serde_json::json!(actual(ctx.c, app, &pods)?.slots(&pods, false));
    }
    data["message"] = serde_json::json!(message);
    save_phase(ctx.c, app, DEGRADED)?;
    ctx.event(event, data)?;
    Ok(())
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
/// since. `false` before lifecycle events are active.
pub(super) fn degraded(c: &Connection, app: &str) -> Result<bool> {
    Ok(phase(c, app)?.as_deref() == Some(DEGRADED))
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
            Command::DeployResources { batch } => {
                for (kind, d) in &batch.resources {
                    if *kind == crate::types::DeclKind::App {
                        self.apps.insert(d.id.clone());
                    }
                }
            }
            Command::ApplyBlueprint { .. }
            | Command::Rollback { .. }
            | Command::RemoveMachine { .. }
            | Command::PutSecret { .. } => self.all = true,
            Command::PutResource {
                kind: Kind::App,
                name,
                ..
            }
            | Command::DeleteResource {
                kind: Kind::App,
                name,
                ..
            }
            | Command::DeleteResourceIfMatch {
                kind: Kind::App,
                name,
                ..
            } => {
                self.apps.insert(name.clone());
            }
            Command::PutResource {
                kind: Kind::Pod | Kind::Volume,
                app: Some(app),
                ..
            }
            | Command::DeleteResource {
                kind: Kind::Pod | Kind::Volume,
                app: Some(app),
                ..
            }
            | Command::DeleteResourceIfMatch {
                kind: Kind::Pod | Kind::Volume,
                app: Some(app),
                ..
            }
            | Command::ScalePod { app, .. }
            | Command::ScalePodBounded { app, .. }
            | Command::WakeApp { app }
            | Command::SetStopped { app, .. }
            | Command::SetMaxRuntime { app, .. }
            | Command::ExpireApp { app, .. }
            | Command::JudgeTrial { app, .. }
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
    if (!dirty.all && dirty.apps.is_empty() && dirty.machines.is_empty()) || !active(ctx.c)? {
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
    let revision: Option<(u64, bool)> = ctx
        .c
        .prepare_cached(
            "SELECT revision, failed FROM lifecycle_revision WHERE id = 1 AND reconciled = 0",
        )?
        .query_row([], |r| Ok((db::u(r.get(0)?), r.get(1)?)))
        .optional()?;
    let mut failed = false;
    for app in &dirty.apps {
        let spec = desired(ctx.c, app)?;
        let exists = spec.is_some();
        let (stopped, pods) = spec.unwrap_or_default();
        let seen = actual(ctx.c, app, &pods)?;
        if exists {
            observe_app(ctx, app, stopped, &pods, &seen)?;
        } else {
            ctx.c
                .prepare_cached("DELETE FROM lifecycle_app WHERE app = ?1")?
                .execute([app])?;
            forget_new_slots(ctx.c, app)?;
        }
        if revision.is_some() {
            let stored: Option<String> = ctx
                .c
                .prepare_cached("SELECT pods FROM lifecycle_target WHERE app = ?1")?
                .query_row([app], |r| r.get(0))
                .optional()?;
            let matching = match stored {
                Some(ref raw) => serde_json::from_str::<Pods>(raw)? == pods,
                None => pods.is_empty(),
            };
            failed |= matching && seen.0.values().any(|p| p.failed);
            let expected_rows: u64 = pods.values().map(|p| u64::from(p.replicas)).sum();
            let complete = matching && seen.rows() == expected_rows && seen.ready_for(&pods);
            if stored.is_some() {
                ctx.c.prepare_cached("UPDATE lifecycle_target SET complete = ?2 WHERE app = ?1 AND complete != ?2")?
                    .execute(params![app, complete])?;
            } else if !complete {
                ctx.c
                    .prepare_cached("INSERT INTO lifecycle_target (app, pods) VALUES (?1, '{}')")?
                    .execute([app])?;
            }
        }
    }
    if let Some((revision, was_failed)) = revision {
        if failed && !was_failed {
            ctx.c
                .execute("UPDATE lifecycle_revision SET failed = 1 WHERE id = 1", [])?;
            ctx.event(
                event_type::BLUEPRINT_FAILED,
                serde_json::json!({"revision": revision}),
            )?;
        }
        let pending: bool = ctx
            .c
            .prepare_cached("SELECT EXISTS(SELECT 1 FROM lifecycle_target WHERE complete = 0)")?
            .query_row([], |r| r.get(0))?;
        if !pending {
            ctx.c.execute(
                "UPDATE lifecycle_revision SET reconciled = 1 WHERE id = 1",
                [],
            )?;
            ctx.event(
                event_type::BLUEPRINT_RECONCILED,
                serde_json::json!({"revision": revision}),
            )?;
        }
    }
    Ok(())
}
