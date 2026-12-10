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
        #[cfg(feature = "integration-faults")]
        if crate::api::peer::fixture_lifecycle_activation_deferred() {
            return Ok(());
        }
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

    fn serving(&self, desired: &Pods) -> bool {
        desired.iter().all(|(name, pod)| {
            pod.replicas == 0
                || self
                    .0
                    .get(name)
                    .is_some_and(|p| p.serving.len() as u64 == u64::from(pod.replicas))
        })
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
    let (next, event) = if stopped && seen.running() == 0 {
        ("stopped", Some(event_type::APP_STOPPED))
    } else if stopped || !desired_replicas {
        ("pending", None)
    } else if seen.ready(pods) {
        ("ready", Some(event_type::APP_READY))
    } else if prior.as_deref() == Some("ready") {
        if seen.serving(pods) {
            ("ready", None)
        } else {
            ("pending", Some(event_type::APP_DEGRADED))
        }
    } else {
        ("pending", None)
    };
    if prior.as_deref() != Some(next) {
        save_phase(ctx.c, app, next)?;
        if let Some(event) = event {
            ctx.event(event, super::rollout::app_event_data(ctx.c, event, app)?)?;
        }
    }
    Ok(())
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
            | Command::SetStopped { app, .. }
            | Command::Restart { app, .. } => {
                self.apps.insert(app.clone());
            }
            Command::Allocate { instance, .. }
            | Command::Release { instance, .. }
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
