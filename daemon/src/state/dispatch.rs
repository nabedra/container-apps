//! Local wake hints for leader tasks. The state machine and the periodic passes remain
//! authoritative. A hint carries no state and is safe to coalesce across committed entries.

use super::automatic::CertificateChange;
use crate::types::{
    Command, InstanceId, JobRunState, Kind, LogIndex, MachineId, Outcome, Response, SandboxOp,
    event_type,
};
use rusqlite::{Connection, OptionalExtension, params};
use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::sync::{Arc, Mutex};
use std::time::Duration;
use tokio::sync::watch;
use tokio::time::Instant;

#[derive(Clone, Copy)]
pub enum DispatchWake {
    Placement,
    Reconciliation,
    Jobs,
    /// (1.2.6) What may change which domains get an automatic certificate.
    Certificates,
}

impl DispatchWake {
    const ALL: [Self; 4] = [
        Self::Placement,
        Self::Reconciliation,
        Self::Jobs,
        Self::Certificates,
    ];
}

pub(super) struct DispatchWatches {
    tasks: [watch::Sender<()>; DispatchWake::ALL.len()],
    views: Mutex<Views>,
}

/// The machines that poll this voter for their view, and what each reaches.
#[derive(Default)]
struct Views {
    wakes: BTreeMap<MachineId, Arc<ViewWake>>,
    /// The apps whose endpoints each machine's last view lists, with their hash.
    reach: HashMap<MachineId, (u64, BTreeSet<String>)>,
    /// `reach` by app.
    machines: HashMap<String, BTreeSet<MachineId>>,
    ingress: BTreeSet<MachineId>,
}

impl Views {
    fn set_reach(&mut self, machine: MachineId, hash: u64, reach: BTreeSet<String>) {
        let (_, old) = self.reach.remove(&machine).unwrap_or_default();
        for app in old.difference(&reach) {
            if let Some(machines) = self.machines.get_mut(app) {
                machines.remove(&machine);
                if machines.is_empty() {
                    self.machines.remove(app);
                }
            }
        }
        for app in reach.difference(&old) {
            self.machines
                .entry(app.clone())
                .or_default()
                .insert(machine);
        }
        if !reach.is_empty() {
            self.reach.insert(machine, (hash, reach));
        }
    }
}

impl Default for DispatchWatches {
    fn default() -> Self {
        Self {
            tasks: std::array::from_fn(|_| watch::channel(()).0),
            views: Mutex::default(),
        }
    }
}

impl DispatchWatches {
    pub(super) fn subscribe(&self, wake: DispatchWake) -> watch::Receiver<()> {
        self.tasks[wake as usize].subscribe()
    }

    pub(super) fn notify(&self, changes: DispatchChanges) {
        for wake in DispatchWake::ALL {
            if changes.tasks & (1 << wake as usize) != 0 {
                self.tasks[wake as usize].send_replace(());
            }
        }
        if changes.allocations.is_empty()
            && changes.endpoints.is_empty()
            && changes.routes == 0
            && changes.removed.is_empty()
        {
            return;
        }
        let mut views = self.lock_views();
        for (machine, change) in changes.allocations {
            views.wakes.entry(machine).or_default().wake(Wanted {
                allocations: change,
                ..Wanted::default()
            });
        }
        for (app, (index, routed)) in changes.endpoints {
            let mut machines = views.machines.get(&app).cloned().unwrap_or_default();
            // An ingress machine may not have built a view with a new route yet.
            if routed {
                machines.extend(&views.ingress);
            }
            let change = Change {
                index,
                machines: machines.len(),
            };
            for wake in machines.iter().filter_map(|m| views.wakes.get(m)) {
                wake.wake(Wanted {
                    endpoints: change,
                    ..Wanted::default()
                });
            }
        }
        if changes.routes > 0 {
            let change = Change {
                index: changes.routes,
                machines: views.ingress.len(),
            };
            for wake in views.ingress.iter().filter_map(|m| views.wakes.get(m)) {
                wake.wake(Wanted {
                    routes: change,
                    ..Wanted::default()
                });
            }
        }
        for machine in changes.removed {
            views.set_reach(machine, 0, BTreeSet::new());
            views.ingress.remove(&machine);
            if let Some(wake) = views.wakes.remove(&machine) {
                wake.wanted.send_replace(Wanted::default());
            }
        }
    }

    fn lock_views(&self) -> std::sync::MutexGuard<'_, Views> {
        self.views.lock().unwrap_or_else(|e| e.into_inner())
    }

    pub(super) fn view_wake(&self, machine: MachineId) -> Arc<ViewWake> {
        self.lock_views().wakes.entry(machine).or_default().clone()
    }

    /// A view of `machine` is about to list the endpoints of the apps `reach` (whose hash is
    /// `hash`): from now on a change of their readiness wakes its poll. The ones it did not
    /// reach before may have changed since the endpoints the view is made of were read, up to
    /// `applied`.
    pub(super) fn reaches(
        &self,
        machine: MachineId,
        ingress: bool,
        hash: u64,
        reach: &BTreeSet<String>,
        applied: impl Fn() -> LogIndex,
    ) {
        let mut views = self.lock_views();
        if ingress {
            views.ingress.insert(machine);
        } else {
            views.ingress.remove(&machine);
        }
        if views.reach.get(&machine).is_some_and(|(h, _)| *h == hash) {
            return;
        }
        views.set_reach(machine, hash, reach.clone());
        let change = Change {
            index: applied(),
            machines: 1,
        };
        if let Some(wake) = views.wakes.get(&machine) {
            wake.wake(Wanted {
                endpoints: change,
                ..Wanted::default()
            });
        }
    }

    pub(super) fn reset_views(&self) {
        let mut views = self.lock_views();
        for wake in views.wakes.values() {
            wake.wanted.send_replace(Wanted::default());
        }
        *views = Views::default();
    }
}

#[derive(Default)]
pub(super) struct DispatchChanges {
    tasks: u8,
    /// Machines whose own allocations or stop gates changed.
    allocations: BTreeMap<MachineId, Change>,
    /// Apps of which a pod became ready or stopped being it: the newest index, and whether
    /// the app has a route.
    endpoints: BTreeMap<String, (LogIndex, bool)>,
    /// The newest deploy of an app with a route (0: none).
    routes: LogIndex,
    removed: BTreeSet<MachineId>,
}

impl DispatchChanges {
    pub(super) const ALL: Self = Self {
        tasks: 0b1111,
        allocations: BTreeMap::new(),
        endpoints: BTreeMap::new(),
        routes: 0,
        removed: BTreeSet::new(),
    };

    pub(super) fn include(
        &mut self,
        c: &Connection,
        index: LogIndex,
        command: &Command,
        response: &Response,
    ) {
        // This skips what changed nothing, and knows that a label write answers `Replayed` also
        // when it commits. Nothing that answers so opens or passes a stop gate.
        self.include_command(c, index, command, response);
        if !matches!(
            response,
            Err(_) | Ok(Outcome::Ignored | Outcome::Replayed { .. })
        ) {
            // Once for the entry: a batch may stop many pods.
            if let Err(error) = self.include_stop_gates(c, index) {
                tracing::debug!(%error, "cannot prioritize stop gate view builds");
            }
        }
    }

    fn include_command(
        &mut self,
        c: &Connection,
        index: LogIndex,
        command: &Command,
        response: &Response,
    ) {
        let Ok(outcome) = response else { return };
        if let Command::InfrastructureAction { command, .. } = command {
            return self.include_command(c, index, command, response);
        }
        // A label write answers `Replayed` when it commits too: it changed the machine when
        // the machine's row changed at this entry.
        let relabelled = match command {
            Command::LabelMachine { id, .. } => super::db::get_machine(c, *id)
                .is_ok_and(|m| m.is_some_and(|m| m.changed_at == index)),
            _ => false,
        };
        if matches!(outcome, Outcome::Ignored | Outcome::Replayed { .. }) && !relabelled {
            return;
        }

        use DispatchWake::{Certificates, Jobs, Placement, Reconciliation};
        let wakes: &[DispatchWake] = match (command, outcome) {
            (Command::Batch { commands }, Outcome::Batch { results }) => {
                for (command, response) in commands.iter().zip(results) {
                    self.include_command(c, index, command, response);
                }
                return;
            }
            (
                Command::DeployResources { .. }
                | Command::Redeploy { .. }
                | Command::ReportIngress { .. }
                | Command::Update { .. }
                | Command::RollbackApp { .. }
                | Command::RemoveDecl { .. }
                | Command::DisconnectApp { .. }
                | Command::RegisterMachine { .. }
                | Command::RegisterAutomaticMachine { .. }
                | Command::ClaimController { .. }
                | Command::ConfirmController { .. }
                | Command::SetMachineState { .. }
                | Command::LabelMachine { .. }
                | Command::RemoveMachine { .. }
                // A drain that starts makes move copies wanted at once (decision 24); one
                // that completes, fails or is cancelled frees or returns a machine. A leave is
                // a `SetMachineState` (above).
                | Command::StartDrain { .. }
                | Command::FinishDrain { .. }
                | Command::DrainCell { .. }
                | Command::Release {
                    confirmed: true, ..
                }
                | Command::ReleaseUnacknowledged { .. }
                // An image's platform became known: copies elsewhere go, pods and runs wait
                // for a machine of it.
                | Command::RecordImagePlatform { .. },
                _,
            ) => &DispatchWake::ALL,
            (
                Command::Sandbox { .. } | Command::ScalePod { .. }
                | Command::WakeApp { .. }
                | Command::SetStopped { .. }
                | Command::SetMaxRuntime { .. }
                | Command::ExpireApp { .. }
                | Command::Restart { .. }
                | Command::PutSecret { .. }
                // 1.2.12: a step has pods of its own, and the version before leaves its room.
                | Command::SetShare { .. }
                | Command::EndKept { .. }
                // 1.3.1: another version has the slot.
                | Command::DiskSlot { .. },
                _,
            ) => &[Placement, Reconciliation],
            // 1.3.1: the image is on the machine with the disk, so its old pod can stop. Or the new
            // one has exited once more, and nothing serves meanwhile.
            (
                Command::RecordPodDetail {
                    instance,
                    allocated_at,
                    ..
                },
                _,
            ) if super::disk_slots::matters(c, instance, *allocated_at).unwrap_or(true) => {
                &[Reconciliation]
            }
            (
                Command::PutCertificate { .. }
                | Command::DeleteCertificate { .. }
                | Command::SetInternalRoot { .. },
                _,
            ) => &[Certificates],
            (
                Command::RecordStatus { .. }
                // 1.2.6: what a failed trial leaves goes at once.
                | Command::JudgeTrial { .. }
                | Command::SetRolloutState { .. },
                _,
            ) => &[Reconciliation],
            // An answered volume no longer holds its pod back: a pod with no machine is a
            // shortage from this entry on (`volumes::volume_waits`).
            (Command::AnswerVolumeRequest { .. }, _) => &[Placement],
            // 1.2.3: a raised or removed quota may let pending pods and runs be placed.
            (Command::SetQuota { .. } | Command::RemoveQuota { .. }, _) => &[Placement, Jobs],
            (Command::AppendEvent { event_type, .. }, _)
                if event_type == event_type::NAT_RECONCILE =>
            {
                &[Jobs]
            }
            (
                Command::RecordJobAttempt {
                    machine: None,
                    state: JobRunState::Pending,
                    ..
                }
                | Command::CancelRun { .. }
                | Command::FenceResponders
                | Command::RecordCronOccurrence { .. },
                _,
            ) => &[Jobs],
            (
                Command::RecordJobAttempt {
                    state: JobRunState::Succeeded | JobRunState::Failed | JobRunState::Cancelled,
                    ..
                },
                _,
            ) => &DispatchWake::ALL,
            _ => &[],
        };
        for wake in wakes {
            self.tasks |= 1 << *wake as usize;
        }
        // The authority may visit any ingress machine as soon as it is asked to, and visitors wait
        // for a certificate.
        if matches!(
            command,
            Command::AutomaticCertificate {
                change: CertificateChange::Ordered { token: Some(_), .. }
                    | CertificateChange::Issued { .. },
                ..
            } | Command::PutAcmeAccount { .. }
        ) {
            self.routes = index;
        }
        // The proxies must have a new route before its first pod is ready, which takes less
        // than `VIEW_COALESCE`.
        match deploys_route(c, command) {
            Ok(true) => self.routes = index,
            Ok(false) => {}
            Err(error) => tracing::debug!(%error, "cannot prioritize ingress view builds"),
        }
        match command {
            Command::DispatchEventJob {
                machine: Some(machine),
                ..
            }
            | Command::RecordJobAttempt {
                machine: Some(machine),
                state: JobRunState::Pending,
                ..
            } => {
                self.wake_machine(*machine, index, 1);
            }
            Command::ReportIngress { machine, .. } => {
                self.wake_machine(*machine, index, 1);
            }
            Command::Sandbox { op } => {
                // Starts, wakes and stops should not wait behind ordinary view coalescing.
                let target = match (op.as_ref(), outcome) {
                    (SandboxOp::Place { machine, .. } | SandboxOp::Report { machine, .. }, _) => {
                        Some(*machine)
                    }
                    (_, Outcome::Sandbox { sandbox }) => sandbox.machine,
                    (SandboxOp::Expire { id, .. } | SandboxOp::Evict { id, .. }, _) => {
                        super::sandboxes::by_id(c, id)
                            .ok()
                            .flatten()
                            .and_then(|s| s.machine)
                    }
                    _ => None,
                };
                if let Some(machine) = target {
                    self.wake_machine(machine, index, 1);
                }
            }
            Command::RemoveMachine { id, .. } => {
                self.removed.insert(*id);
            }
            // Only the machine the pod was placed on: it starts the pod from this view.
            Command::Allocate { machine, .. } | Command::AllocateSurge { machine, .. } => {
                self.wake_machine(*machine, index, 1);
            }
            Command::Release {
                instance,
                generation,
                confirmed: false,
                ..
            }
            | Command::ReplaceSlot {
                instance,
                generation,
                ..
            } => match stopping_machine(c, instance, *generation, index) {
                Ok(Some(machine)) => {
                    self.wake_machine(machine, index, 1);
                }
                Ok(None) => {}
                Err(error) => tracing::debug!(%error, "cannot prioritize a stop's view build"),
            },
            // 1.3.1: the machine with the disk downloads the image from this view on.
            Command::DiskSlot { instance, .. } => match super::disk_slots::of(c, instance) {
                Ok(slot) => {
                    if let Some(machine) = slot.and_then(|s| s.machine) {
                        self.wake_machine(machine, index, 1);
                    }
                }
                Err(error) => tracing::debug!(%error, "cannot prioritize a download's view build"),
            },
            Command::JudgeTrial { app, .. }
            | Command::SetShare { app, .. }
            | Command::EndKept { app, .. } => {
                self.endpoints.insert(app.clone(), (index, true));
                if let Ok(machines) = stopping_machines(c, index) {
                    for machine in machines {
                        self.wake_machine(machine, index, 1);
                    }
                }
            }
            // The commands that withdraw pods themselves.
            Command::DeployResources { .. }
            | Command::Redeploy { .. }
            | Command::RollbackApp { .. }
            | Command::RemoveDecl { .. }
            | Command::DisconnectApp { .. }
            | Command::ScalePod { .. }
            | Command::SetStopped { .. }
            | Command::ExpireApp { .. } => match stopping_machines(c, index) {
                Ok(machines) => {
                    for machine in machines {
                        self.wake_machine(machine, index, 1);
                    }
                }
                Err(error) => tracing::debug!(%error, "cannot prioritize the stops' view builds"),
            },
            Command::RecordStatus { instance, .. } => {
                let app = crate::net::network_owner(instance).into_owned();
                let routed = has_route(c, &app).unwrap_or_else(|error| {
                    tracing::debug!(%error, "cannot prioritize ingress view builds");
                    false
                });
                self.endpoints.insert(app, (index, routed));
            }
            // 1.2.6: the requests go back to the version before.
            Command::SetRolloutState { app, .. } => {
                self.endpoints.insert(app.clone(), (index, true));
            }
            _ => {}
        }
    }

    fn wake_machine(&mut self, machine: MachineId, index: LogIndex, machines: usize) {
        let change = self.allocations.entry(machine).or_default();
        change.index = index;
        change.machines = change.machines.max(machines);
    }

    /// Decision 55: a stop gate that opened at `index` waits until every other reachable
    /// machine loaded a view past it, so each is answered without waiting out its coalescing;
    /// a gate that passed at `index` lets its pod's machine stop the container.
    fn include_stop_gates(&mut self, c: &Connection, index: LogIndex) -> rusqlite::Result<()> {
        let i = super::db::i(index);
        let opened: bool = c
            .prepare_cached(
                "SELECT EXISTS(SELECT 1 FROM stop_gate
                               WHERE withdrawn_at = ?1 AND passed_at IS NULL)",
            )?
            .query_row([i], |r| r.get(0))?;
        let sql = if opened {
            "SELECT id FROM machine WHERE joined = 1 AND reachable = 1"
        } else {
            "SELECT DISTINCT machine FROM stop_gate WHERE passed_at = ?1"
        };
        let mut st = c.prepare_cached(sql)?;
        let mut rows = if opened {
            st.query([])?
        } else {
            st.query([i])?
        };
        let mut machines = Vec::new();
        while let Some(row) = rows.next()? {
            machines.extend(row.get::<_, String>(0)?.parse::<MachineId>());
        }
        for machine in &machines {
            self.wake_machine(*machine, index, machines.len());
        }
        Ok(())
    }
}

fn has_route(c: &Connection, app: &str) -> rusqlite::Result<bool> {
    c.prepare_cached("SELECT EXISTS(SELECT 1 FROM resource WHERE kind = ?1 AND app = ?2)")?
        .query_row(params![Kind::Route.as_str(), app], |r| r.get(0))
}

/// Whether `command` wrote an app that has a route, or a route itself.
fn deploys_route(c: &Connection, command: &Command) -> rusqlite::Result<bool> {
    match command {
        Command::DeployResources { batch } => {
            for (_, app) in &batch.resources {
                if has_route(c, &app.id)? {
                    return Ok(true);
                }
            }
            Ok(false)
        }
        Command::RollbackApp { app, .. } => has_route(c, app),
        _ => Ok(false),
    }
}

/// A committed change that machines are waiting for: its index, and how many wait for it.
#[derive(Clone, Copy, Default, Debug, PartialEq)]
struct Change {
    index: LogIndex,
    machines: usize,
}

/// The newest changes a machine's view is wanted for before its ordinary time.
#[derive(Clone, Copy, Default)]
struct Wanted {
    /// Of its own allocations and of the stop gates.
    allocations: Change,
    /// Of the routes, on an ingress machine.
    routes: Change,
    /// Of the readiness of a pod it reaches.
    endpoints: Change,
}

/// What the machine's view was last built for, when, and how long that took.
#[derive(Default)]
struct Built {
    /// The index its sections were read at. Its cursor may be a later one, of its endpoints.
    sections: LogIndex,
    allocations: LogIndex,
    routes: LogIndex,
    endpoints: LogIndex,
    at: Option<Instant>,
    took: Duration,
    /// When the pauses after all these views are over.
    rested: Option<Instant>,
}

/// Expedites the views of one machine: the first change is answered at once, the ones that
/// arrive meanwhile go together in the next view. It is advisory: a regular poll still catches
/// every change, including after a snapshot or daemon restart.
#[derive(Default)]
pub(crate) struct ViewWake {
    wanted: watch::Sender<Wanted>,
    built: Mutex<Built>,
}

/// The longest wait between two views expedited for a machine's own allocations or stop gates.
const ALLOCATION_SPACING: Duration = Duration::from_millis(250);

/// The machine of a copy that `index` began to stop. It learns it at once, ready or not: a pod
/// withdrawn before it started must not be started any more.
fn stopping_machine(
    c: &Connection,
    instance: &InstanceId,
    generation: u64,
    index: LogIndex,
) -> rusqlite::Result<Option<MachineId>> {
    let machine: Option<String> = c
        .prepare_cached(
            "SELECT machine FROM allocation
             WHERE instance = ?1 AND generation = ?2 AND changed_at = ?3 AND state = 'stopping'",
        )?
        .query_row(
            params![
                instance.to_string(),
                super::db::i(generation),
                super::db::i(index)
            ],
            |row| row.get(0),
        )
        .optional()?;
    Ok(machine.and_then(|id| id.parse().ok()))
}

/// The machines of every copy that `index` began to stop: one index lookup per machine.
fn stopping_machines(c: &Connection, index: LogIndex) -> rusqlite::Result<Vec<MachineId>> {
    let ids = c
        .prepare_cached(
            "SELECT id FROM machine WHERE EXISTS (
                 SELECT 1 FROM allocation a
                 WHERE a.machine = machine.id AND a.changed_at = ?1 AND a.state = 'stopping')",
        )?
        .query_map([super::db::i(index)], |row| row.get::<_, String>(0))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    Ok(ids.iter().filter_map(|id| id.parse().ok()).collect())
}

impl ViewWake {
    fn wake(&self, changes: Wanted) {
        self.wanted.send_if_modified(|wanted| {
            let mut newer = false;
            for (last, new) in [
                (&mut wanted.allocations, changes.allocations),
                (&mut wanted.routes, changes.routes),
                (&mut wanted.endpoints, changes.endpoints),
            ] {
                if last.index < new.index {
                    *last = new;
                    newer = true;
                }
            }
            newer
        });
    }

    /// The machine's view was built, in `took`, from the `sections` of that index.
    pub(crate) fn built(&self, took: Duration, sections: LogIndex) {
        let mut built = self.built.lock().unwrap_or_else(|e| e.into_inner());
        let (now, pause) = (Instant::now(), took * 4);
        let rested = built.rested.map_or(now, |at| at.clamp(now, now + pause));
        built.sections = sections;
        built.at = Some(now);
        built.took = took;
        built.rested = Some(rested + pause);
    }

    /// Returns at `ordinary_at`, or before it once the view is wanted for a change after the
    /// ones the machine holds (its allocations and routes as of the last view built here, or
    /// `cursor` without one, its endpoints at `base`). Returns the index the view's endpoints
    /// must be read at (0: any).
    ///
    /// Two expedited views are apart by four times what a build takes, and by 1 ms for each
    /// other machine that waits for the same change: an app that 1,000 machines reach costs the
    /// voters about 1,000 builds a second however fast its pods change, and so do 1,000 ingress
    /// machines however many routes are deployed. For a route, two may follow each other when
    /// there was time enough before them: the certificate of a new domain comes right after it.
    pub(crate) async fn wait(
        &self,
        cursor: LogIndex,
        base: LogIndex,
        ordinary_at: Instant,
    ) -> LogIndex {
        let mut updates = self.wanted.subscribe();
        loop {
            let wanted = *updates.borrow_and_update();
            let now = Instant::now();
            let at = {
                let mut built = self.built.lock().unwrap_or_else(|e| e.into_inner());
                let after = |change: Change, longest: Duration| {
                    let others = change.machines.saturating_sub(1) as u64;
                    let spacing = (built.took * 4).max(Duration::from_millis(others));
                    built.at.map_or(now, |at| at + spacing.min(longest))
                };
                let mut at = ordinary_at;
                let held = built.at.map_or(cursor, |_| built.sections);
                if wanted.allocations.index > held.max(built.allocations) {
                    at = at.min(after(wanted.allocations, ALLOCATION_SPACING));
                }
                if wanted.routes.index > held.max(built.routes) {
                    let others = wanted.routes.machines.saturating_sub(1) as u64;
                    at = at.min(match (built.at, built.rested) {
                        (Some(last), Some(rested)) => {
                            (rested - built.took * 4).max(last + Duration::from_millis(others))
                        }
                        _ => now,
                    });
                }
                if wanted.endpoints.index > base.max(built.endpoints) {
                    at = at.min(after(wanted.endpoints, Duration::MAX));
                }
                if now >= at {
                    built.allocations = wanted.allocations.index;
                    built.routes = wanted.routes.index;
                    built.endpoints = wanted.endpoints.index;
                    return if wanted.endpoints.index > base {
                        wanted.endpoints.index
                    } else {
                        0
                    };
                }
                at
            };
            tokio::select! {
                _ = tokio::time::sleep_until(at) => {}
                _ = updates.changed() => {}
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::types::JobRunId;
    use futures_util::FutureExt;

    #[tokio::test]
    async fn job_placement_expediting_stays_on_its_machine_and_is_consumed_once() {
        let watches = DispatchWatches::default();
        let c = Connection::open_in_memory().unwrap();
        let assigned = MachineId(1);
        let other = MachineId(2);
        let command = Command::RecordJobAttempt {
            app: "app".into(),
            job: "batch".into(),
            run: JobRunId("id".into()),
            attempt: 1,
            state: JobRunState::Pending,
            machine: Some(assigned),
            cron: None,
        };
        let deadline = Instant::now() + Duration::from_secs(60);
        let target_view = watches.view_wake(assigned);
        let other_view = watches.view_wake(other);
        let mut target_poll = Box::pin(target_view.wait(9, 9, deadline));
        let mut other_poll = Box::pin(other_view.wait(9, 9, deadline));
        assert!(target_poll.as_mut().now_or_never().is_none());
        assert!(other_poll.as_mut().now_or_never().is_none());

        let mut ignored = DispatchChanges::default();
        ignored.include(&c, 10, &command, &Ok(Outcome::Ignored));
        watches.notify(ignored);
        assert!(target_poll.as_mut().now_or_never().is_none());

        let mut placed = DispatchChanges::default();
        placed.include(&c, 10, &command, &Ok(Outcome::Done));
        watches.notify(placed);
        assert!(target_view.wait(10, 10, deadline).now_or_never().is_none());
        assert_eq!(target_poll.as_mut().now_or_never(), Some(0));
        assert!(other_poll.as_mut().now_or_never().is_none());
        assert!(target_view.wait(9, 9, deadline).now_or_never().is_none());

        let mut next = DispatchChanges::default();
        next.include(&c, 11, &command, &Ok(Outcome::Done));
        watches.notify(next);
        target_view.built(Duration::from_secs(60), 10);
        assert!(target_view.wait(10, 10, deadline).now_or_never().is_none());
        watches.reset_views();
        assert_eq!(target_view.wanted.borrow().allocations.index, 0);
    }

    #[test]
    fn a_stop_is_expedited_whether_or_not_the_pod_was_ready() {
        let c = Connection::open_in_memory().unwrap();
        c.execute_batch(
            "CREATE TABLE machine (id TEXT);
             INSERT INTO machine VALUES ('0000000000000001'), ('0000000000000002');
             CREATE TABLE allocation (
                 instance TEXT, generation INTEGER, changed_at INTEGER,
                 machine TEXT, state TEXT, status TEXT);
             INSERT INTO allocation VALUES ('app/web/0', 2, 15, '0000000000000002', 'active', 'scheduled');
             INSERT INTO allocation VALUES ('app/web/0', 1, 15, '0000000000000001', 'stopping', 'scheduled');",
        ).unwrap();
        let instance = InstanceId::new("app", "web", 0);
        assert_eq!(
            stopping_machine(&c, &instance, 1, 15).unwrap(),
            Some(MachineId(1))
        );
        assert_eq!(stopping_machine(&c, &instance, 2, 15).unwrap(), None);
        assert_eq!(stopping_machine(&c, &instance, 1, 14).unwrap(), None);
        assert_eq!(stopping_machines(&c, 15).unwrap(), vec![MachineId(1)]);
        assert_eq!(stopping_machines(&c, 14).unwrap(), vec![]);
    }
}
