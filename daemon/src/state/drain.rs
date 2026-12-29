//! Owner: P6 (machines). Drain episodes: `StartDrain`, `FinishDrain` (`drain_episode` table)
//! and the leader's [`DrainTask`] that completes, fails or times them out.
//! P7 adds only the `detach_external` call in the marked place.
//!
//! An episode is durable: `running` from `StartDrain` until `FinishDrain`. A `completed`
//! machine stays `draining` (accepting no pods) until it is removed; a `failed` one (unsafe
//! evacuation, deadline passed, drain cancelled) is back to `active`. A new `StartDrain` on a
//! machine whose last episode failed starts a new episode.
//!
//! The pods leave by surge, then retire (decision 24, COR-016): once the machine is
//! `draining`, the scheduler places a move copy of each stateless slot there on another
//! machine (one per pod at a time; `scheduler::model::needs_alloc`),
//! and the reconciler retires the draining copy once that copy is ready and held healthy
//! (`reconciler::rollout::retire_moved`). The invariant, enforced by `alloc::allocate`: at
//! most one copy of a slot and generation that is not being retired (stopping, or on a
//! draining or leaving machine); [`finish_drain`] restores it when a drain fails or is
//! cancelled mid-move. A slot with a persistent volume stops, then starts (its disk moves).
//! `SetMachineState{Draining}` also preempts cron runs there (`machines::track_vacate`): a
//! run attempt still on the machine at the drain's
//! deadline (10 minutes after it began without one) is stopped and its run starts its next
//! attempt elsewhere (COR-019, `jobs::drain_pass`).

use super::apply::Ctx;
use super::db;
use crate::Result;
use crate::error::Error;
use crate::state::ClusterSnapshot;
use crate::types::*;
use rusqlite::{Connection, OptionalExtension, params};
use std::collections::BTreeSet;

/// `drain_episode.state`.
pub const RUNNING: &str = "running";
pub const COMPLETED: &str = "completed";
pub const FAILED: &str = "failed";

/// `drain_episode.reason` of a failed episode (decision 30).
pub const REASON_TIMEOUT: &str = "timeout";
pub const REASON_UNSAFE: &str = "unsafe";
pub const REASON_CANCELLED: &str = "cancelled";

/// One machine's last drain episode.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct DrainEpisode {
    pub machine: MachineId,
    pub started_at: Millis,
    /// `None`: no deadline.
    pub deadline: Option<Millis>,
    /// [`RUNNING`], [`COMPLETED`] or [`FAILED`].
    pub state: String,
    /// Why a failed episode failed.
    pub message: Option<String>,
    pub finished_at: Option<Millis>,
    /// [`REASON_TIMEOUT`], [`REASON_UNSAFE`] or [`REASON_CANCELLED`] on a failed episode;
    /// `None` otherwise (also one failed by a restore).
    pub reason: Option<String>,
}

impl DrainEpisode {
    pub fn running(&self) -> bool {
        self.state == RUNNING
    }
}

fn episode_row(r: &rusqlite::Row<'_>) -> rusqlite::Result<(String, DrainEpisode)> {
    let machine: String = r.get(0)?;
    Ok((
        machine,
        DrainEpisode {
            machine: MachineId(0),
            started_at: r.get(1)?,
            deadline: r.get(2)?,
            state: r.get(3)?,
            message: r.get(4)?,
            finished_at: r.get(5)?,
            reason: r.get(6)?,
        },
    ))
}

fn parse(rows: Vec<(String, DrainEpisode)>) -> Result<Vec<DrainEpisode>> {
    rows.into_iter()
        .map(|(id, mut e)| {
            e.machine = id
                .parse()
                .map_err(|_| Error::internal(format!("bad machine id {id:?} in drain_episode")))?;
            Ok(e)
        })
        .collect()
}

const COLUMNS: &str = "machine, started_at, deadline, state, message, finished_at, reason";

/// The drain episode of `machine`, if it ever had one (removal forgets it).
pub(crate) fn episode(c: &Connection, machine: MachineId) -> Result<Option<DrainEpisode>> {
    let row = c
        .prepare_cached(&format!(
            "SELECT {COLUMNS} FROM drain_episode WHERE machine = ?1"
        ))?
        .query_row([machine.to_string()], episode_row)
        .optional()?;
    Ok(parse(row.into_iter().collect())?.pop())
}

/// Every running episode, by machine.
pub(crate) fn running(c: &Connection) -> Result<Vec<DrainEpisode>> {
    let mut st = c.prepare_cached(&format!(
        "SELECT {COLUMNS} FROM drain_episode WHERE state = ?1 ORDER BY machine"
    ))?;
    let rows = st
        .query_map([RUNNING], episode_row)?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    parse(rows)
}

/// Allocations (any state) still on `machine`.
fn allocations_on(c: &Connection, machine: MachineId) -> Result<u64> {
    let n: i64 = c.query_row(
        "SELECT COUNT(*) FROM allocation WHERE machine = ?1",
        [machine.to_string()],
        |r| r.get(0),
    )?;
    Ok(db::u(n))
}

/// Detaches the external volumes attached to `machine` so their pods can move (P6 stub:
/// none exist before P7). extend here: P7 (detach_external)
fn detach_external(ctx: &Ctx<'_>, machine: MachineId) -> Result<()> {
    // Disks whose slot has no pod there any more are detached now; the leader's volume task
    // detaches the others as their pods stop (a draining machine keeps no disk).
    super::volumes::detach_idle_on(ctx, machine)
}

/// Whether an external volume is still attached to `machine`: a drain completes only once
/// none is (P6 stub: none exist before P7). extend here: P7 (external volumes attached)
pub(crate) fn external_attached(c: &Connection, machine: MachineId) -> Result<bool> {
    super::volumes::attached_to(c, machine)
}

/// What a machine holding a local persistent volume is refused (decision 46, EDGE-302).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Vacate {
    /// `machines.drain`.
    Drain,
    /// `nca machine leave` (a leave drains the machine).
    Leave,
}

/// The local persistent volumes stored on `machine`, retained ones included, as sorted
/// (app, volume) pairs: what keeps the machine from being drained or leaving (plan
/// `cluster/machines.md`: their data cannot move). The same rows as
/// [`super::machines::holds_local_persistent`].
pub(crate) fn local_volumes_on(
    c: &Connection,
    machine: MachineId,
) -> Result<BTreeSet<(String, String)>> {
    let mut out = BTreeSet::new();
    let mut st = c.prepare_cached(
        "SELECT app, name FROM provisioned_volume WHERE machine = ?1 AND backing = 'local'
         AND type = 'persistent' AND state != 'deleting'",
    )?;
    for row in st.query_map([machine.to_string()], |r| Ok((r.get(0)?, r.get(1)?)))? {
        out.insert(row?);
    }
    // local volumes (`volume_home`): the app is the instance's first segment.
    let mut st = c.prepare_cached("SELECT h.instance, h.volume || COALESCE(' ('||d.volume_id||')','')
        FROM volume_home h LEFT JOIN local_disk d ON d.instance=h.instance AND d.app=h.scope AND d.name=h.volume
        WHERE h.machine = ?1")?;
    for row in st.query_map([machine.to_string()], |r| {
        Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?))
    })? {
        let (instance, volume) = row?;
        let app = instance.split('/').next().unwrap_or_default().to_string();
        out.insert((app, volume));
    }
    Ok(out)
}

/// The `409 conflict` refusing to drain `machine`, or to let it leave, because it stores the
/// local persistent `volumes` (app, volume), each named (decision 46); `None` when there is
/// none. The one message of `machines.drain`, `StartDrain`, and every leave: a voter's own,
/// a standby's and a worker's (decided on a voter, `api::peer::propose`).
///
/// The advice says what frees the machine. A retained volume keeps refusing after its app is
/// removed (plan `cluster/app/volumes.md`: the daemon never erases retained
/// data), so "remove the app" alone frees nothing: the data must be deleted, which only a
/// removal with `retain=false` does.
pub(crate) fn local_volume_refusal<'a>(
    machine: MachineId,
    vacate: Vacate,
    volumes: impl IntoIterator<Item = (&'a str, &'a str)>,
) -> Option<Error> {
    let named: Vec<String> = volumes
        .into_iter()
        .map(|(app, volume)| format!("volume {volume:?} of app {app:?}"))
        .collect();
    if named.is_empty() {
        return None;
    }
    let what = match vacate {
        Vacate::Drain => "be drained",
        Vacate::Leave => "leave the cluster",
    };
    let (noun, each) = if named.len() == 1 {
        ("the local persistent volume", "that volume")
    } else {
        ("the local persistent volumes", "each of those volumes")
    };
    Some(Error::conflict(format!(
        "machine {machine} cannot {what}: it stores {noun} {}, whose data cannot move to another \
         machine. To release this machine after backing up the data, remove {each} from \
         its app and use volumes.remove(id) for retained disks. Wait for cleanup to finish.",
        named.join(", ")
    )))
}

impl super::StateReader {
    /// [`local_volume_refusal`] for `machine` from committed state.
    pub(crate) fn local_volume_refusal(
        &self,
        machine: MachineId,
        vacate: Vacate,
    ) -> Result<Option<Error>> {
        if self.read(|c| super::sandbox_capacity::pinned(c, machine))? {
            return Ok(Some(Error::conflict(
                "move or remove local sandbox disks before leaving or draining this machine",
            )));
        }
        let volumes = self.read(|c| local_volumes_on(c, machine))?;
        Ok(local_volume_refusal(
            machine,
            vacate,
            volumes.iter().map(|(a, v)| (a.as_str(), v.as_str())),
        ))
    }
}

/// `StartDrain`: opens a running episode and moves the machine to `draining`. Idempotent
/// while an episode runs, and on a machine already drained (still `draining`).
pub(crate) fn start_drain(ctx: &Ctx<'_>, machine: MachineId, deadline: Option<Millis>) -> Response {
    let Some(m) = db::get_machine(ctx.c, machine)? else {
        return Err(Error::not_found(format!("machine {machine}")));
    };
    if m.state == OperationalState::Leaving {
        return Err(Error::conflict(format!("machine {machine} is leaving")));
    }
    if let Some(e) = episode(ctx.c, machine)? {
        if e.running() || (e.state == COMPLETED && m.state == OperationalState::Draining) {
            return Ok(Outcome::Ignored);
        }
    }
    if super::sandbox_capacity::pinned(ctx.c, machine)? {
        return Err(Error::conflict(
            "move or remove local sandbox disks before draining this machine",
        ));
    }
    let volumes = local_volumes_on(ctx.c, machine)?;
    if let Some(refusal) = local_volume_refusal(
        machine,
        Vacate::Drain,
        volumes.iter().map(|(a, v)| (a.as_str(), v.as_str())),
    ) {
        return Err(refusal);
    }
    if deadline.is_some_and(|d| d <= ctx.at) {
        return Err(Error::invalid("the drain deadline has already passed"));
    }
    ctx.c.execute(
        "INSERT INTO drain_episode (machine, started_at, deadline, state, message, finished_at)
         VALUES (?1, ?2, ?3, ?4, NULL, NULL)
         ON CONFLICT (machine) DO UPDATE SET started_at = excluded.started_at,
             deadline = excluded.deadline, state = excluded.state, message = NULL,
             finished_at = NULL, reason = NULL",
        params![machine.to_string(), ctx.at, deadline, RUNNING],
    )?;
    // Draining: the reconciler moves the pods away and cron runs there are preempted
    // (machinery, `track_vacate`).
    super::machines::set_state(
        ctx,
        machine,
        Some(OperationalState::Draining),
        None,
        None,
        None,
    )?;
    detach_external(ctx, machine)?;
    Ok(Outcome::Done)
}

/// `FinishDrain`: `Completed` once the machine holds nothing (it stays `draining`);
/// `Failed`/`TimedOut`/`Reverted` put it back to `active` with the message and the reason
/// (`unsafe`/`timeout`/`cancelled`, decision 30).
pub(crate) fn finish_drain(
    ctx: &Ctx<'_>,
    machine: MachineId,
    outcome: DrainOutcome,
    message: Option<&str>,
) -> Response {
    let Some(e) = episode(ctx.c, machine)? else {
        return Ok(Outcome::Ignored);
    };
    if !e.running() {
        return Ok(Outcome::Ignored);
    }
    let Some(m) = db::get_machine(ctx.c, machine)? else {
        return Ok(Outcome::Ignored);
    };
    match outcome {
        DrainOutcome::Completed => {
            let left = allocations_on(ctx.c, machine)?;
            if left > 0 {
                return Err(Error::conflict(format!(
                    "machine {machine} still holds {left} pod(s)"
                )));
            }
            // extend here: P7 (detach_external: completion waits for every detach)
            if external_attached(ctx.c, machine)? {
                return Err(Error::conflict(format!(
                    "machine {machine} still has an external volume attached"
                )));
            }
            if m.state != OperationalState::Draining {
                return Err(Error::conflict(format!(
                    "machine {machine} is no longer draining"
                )));
            }
            ctx.c.execute(
                "UPDATE drain_episode SET state = ?2, message = NULL, finished_at = ?3
                 WHERE machine = ?1",
                params![machine.to_string(), COMPLETED, ctx.at],
            )?;
            // `machine.drained` once per episode: the cell drain receipt may have
            // emitted it already when the last allocation left.
            let emitted: bool = ctx.c.query_row(
                "SELECT EXISTS(SELECT 1 FROM machine_drain_receipt
                               WHERE machine = ?1 AND completed_at IS NOT NULL)",
                [machine.to_string()],
                |r| r.get(0),
            )?;
            if !emitted {
                ctx.event(
                    event_type::MACHINE_DRAINED,
                    super::machines::machine_data(machine),
                )?;
            }
        }
        DrainOutcome::Failed | DrainOutcome::Reverted | DrainOutcome::TimedOut => {
            let message = message.unwrap_or("the drain failed");
            let reason = match outcome {
                DrainOutcome::TimedOut => REASON_TIMEOUT,
                DrainOutcome::Reverted => REASON_CANCELLED,
                _ => REASON_UNSAFE,
            };
            ctx.c.execute(
                "UPDATE drain_episode SET state = ?2, message = ?3, finished_at = ?4, reason = ?5
                 WHERE machine = ?1",
                params![machine.to_string(), FAILED, message, ctx.at, reason],
            )?;
            if m.state == OperationalState::Draining {
                super::machines::set_state(
                    ctx,
                    machine,
                    Some(OperationalState::Active),
                    None,
                    None,
                    None,
                )?;
            }
            retire_extra_copies(ctx, machine)?;
        }
    }
    Ok(Outcome::Done)
}

/// Decision 24: a drain that fails or is cancelled while it moves a slot leaves two copies of
/// it on machines that keep them (the machine's own, now `active` again, and the move copy).
/// Every one but [`super::rollout::keeper`] (a ready one first, so the slot keeps serving)
/// gets its stop intent in the same entry: at most one copy of a slot and generation is ever
/// not being retired. (The reconciler's `retire_duplicate` does the same for a machine set
/// back to `active` some other way.)
fn retire_extra_copies(ctx: &Ctx<'_>, machine: MachineId) -> Result<()> {
    for r in db::allocs_of_machine(ctx.c, machine)? {
        if r.state != AllocationState::Active || super::rollout::is_run(&r.instance) {
            continue;
        }
        let mut kept = Vec::new();
        for q in db::allocs_of_generation(ctx.c, &r.instance, r.generation)? {
            if q.state == AllocationState::Active && !super::alloc::vacating(ctx.c, q.machine)? {
                kept.push(q);
            }
        }
        if kept.len() < 2 {
            continue;
        }
        let keep = super::rollout::keeper(&kept).map(|k| k.allocated_at);
        for q in &kept {
            if Some(q.allocated_at) != keep {
                super::alloc::stop_intent(ctx, q)?;
            }
        }
    }
    Ok(())
}

/// Why evacuating `machine` now would leave a pod without a machine, if it would: one of
/// its running pods has no room on any other eligible machine, or a pod waiting for room
/// would fit only on it (rules of `scheduler`, [`crate::scheduler::Fit`]).
///
/// A cron or handler run's attempt there is no pod to evacuate (COR-019): it keeps running
/// until the drain's deadline, then it is stopped and its run starts its next attempt on
/// another eligible machine (`jobs::drain_pass`, `jobs::job_pass`), so it never makes a drain
/// unsafe.
pub fn evacuation_unsafe(snap: &ClusterSnapshot, machine: MachineId) -> Option<String> {
    let none = BTreeSet::new();
    let this: BTreeSet<MachineId> = [machine].into_iter().collect();
    let mut elsewhere = crate::scheduler::Fit::new(snap, &this, &none);
    let mut seen = BTreeSet::new();
    for r in &snap.allocations {
        if r.machine != machine
            || r.state != AllocationState::Active
            || super::rollout::is_run(&r.instance)
        {
            continue;
        }
        let version = elsewhere.version(r);
        if !seen.insert((r.instance.clone(), version)) {
            continue;
        }
        // An instance already running on a machine that keeps it (a surge or move copy)
        // needs no new room.
        let keeps = |id: MachineId| {
            snap.machines.iter().any(|m| {
                m.id == id
                    && !matches!(
                        m.state,
                        OperationalState::Draining | OperationalState::Leaving
                    )
            })
        };
        if snap.allocations.iter().any(|o| {
            o.instance == r.instance
                && o.machine != machine
                && o.state == AllocationState::Active
                && keeps(o.machine)
                && elsewhere.version(o) == version
        }) {
            continue;
        }
        if elsewhere.place(&r.instance, r.generation).is_none() {
            return Some(format!(
                "pod {} has no room on any other machine",
                r.instance.name()
            ));
        }
    }
    let here = crate::scheduler::Fit::new(snap, &none, &this);
    for p in crate::scheduler::pending_for_room(snap) {
        if here.fits(&p.instance, p.generation, machine) {
            return Some(format!(
                "pod {} is waiting for room that only this machine has",
                p.instance.name()
            ));
        }
    }
    None
}

/// How long past its deadline a drain waits for the run attempts stopped at that deadline:
/// the stop grace period (SIGTERM, SIGKILL after 30 s) plus 60 s (COR-019).
pub const RUN_STOP_MARGIN_MS: Millis = 90_000;

/// What the drain task decides for one running episode at `now`, if anything.
fn decide(snap: &ClusterSnapshot, e: &DrainEpisode, now: Millis) -> Option<Command> {
    let finish = |outcome, message: Option<String>| Command::FinishDrain {
        machine: e.machine,
        outcome,
        message,
    };
    let m = snap.machines.iter().find(|m| m.id == e.machine)?;
    if m.state != OperationalState::Draining {
        return Some(finish(
            DrainOutcome::Reverted,
            Some(format!("the drain was cancelled: the machine is {:?}", m.state).to_lowercase()),
        ));
    }
    let left: Vec<&AllocationRecord> = snap
        .allocations
        .iter()
        .filter(|r| r.machine == e.machine)
        .collect();
    if left.is_empty() {
        return Some(finish(DrainOutcome::Completed, None));
    }
    if let Some(deadline) = e.deadline.filter(|d| now >= *d) {
        // COR-019: run attempts still there are stopped at the deadline (`jobs::drain_pass`)
        // and their runs go on elsewhere; the drain waits for them for the stop grace period
        // and a margin. Any pod still there makes it a timeout at once.
        let runs_only = left.iter().all(|r| super::rollout::is_run(&r.instance));
        if !runs_only || now >= deadline.saturating_add(RUN_STOP_MARGIN_MS) {
            return Some(finish(DrainOutcome::TimedOut, Some("timed out".into())));
        }
        return None;
    }
    evacuation_unsafe(snap, e.machine).map(|why| {
        finish(
            DrainOutcome::Failed,
            Some(format!("evacuation is unsafe: {why}")),
        )
    })
}

/// Leader task driving drain episodes: completes one once its machine is empty, fails it
/// (machine back to `active`) once its deadline passes or its evacuation turns unsafe.
#[derive(Default)]
pub struct DrainTask;

#[async_trait::async_trait]
impl crate::leader::LeaderTask for DrainTask {
    fn name(&self) -> &'static str {
        "drain"
    }
    fn interval(&self, _cfg: &crate::NodeConfig) -> std::time::Duration {
        std::time::Duration::from_secs(2)
    }
    async fn tick(&mut self, ctx: &crate::leader::LeaderContext) -> Result<()> {
        let state = ctx.state.clone();
        let now = now_ms();
        let commands = crate::scheduler::placement_work(move || -> Result<Vec<Command>> {
            let running = state.running_drains()?;
            if running.is_empty() {
                return Ok(Vec::new());
            }
            let snap = state.snapshot()?;
            Ok(running
                .iter()
                .filter_map(|e| decide(&snap, e, now))
                .collect())
        })
        .await??;
        for command in commands {
            match ctx.propose(command).await? {
                Ok(_) => {}
                // Not yet (a pod still leaving, a volume still attached): next tick.
                Err(e) => tracing::debug!("drain step rejected: {e}"),
            }
        }
        Ok(())
    }
}
