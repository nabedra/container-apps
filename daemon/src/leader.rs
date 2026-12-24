//! Owner: C (the runner); each task is owned by the module that defines it.
//! Plan: Architecture ("Scheduling runs on the leader"), Protocol rules ("Unreachable",
//! "Cron pass", "Events and webhooks", "Idempotency keys").
//!
//! THE LEADER TASKS SEAM. Every leader-only loop is a [`LeaderTask`] in [`leader_tasks`].
//! The runner starts them when this node becomes leader of a term and stops them when the
//! term ends, so each task starts every timer from zero in a new term (rule "Unreachable").
//! Tasks decide with I/O-free cores (snapshot + clock in, commands out) and propose through
//! [`LeaderContext::propose`], which stamps `Entry.at` and fails if the term moved on.
//!
//! A rejected proposal is normal (stale snapshot, lost race): `apply` re-checks everything,
//! and the task reconsiders the instance on its next pass.

use crate::Result;
use crate::state::DispatchWake;
use crate::types::*;
use async_trait::async_trait;
use futures_util::StreamExt;
use std::sync::Arc;
use std::time::Duration;

/// Entries a task keeps in flight at once (OpenRaft batches them into few log writes).
const PROPOSE_CONCURRENCY: usize = 8;

/// Bound the extra work from bursts of status and allocation changes: the first change starts
/// a pass at once, the ones that arrive during a pass and four times its length after it share
/// the next, which starts at most this long after it. A task may still wake on its ordinary
/// timer even while another committed wake is being coalesced.
const COMMITTED_WAKE_SPACING: Duration = Duration::from_millis(50);

/// Shared by every leader task during one term.
#[derive(Clone)]
pub struct LeaderContext {
    pub cfg: Arc<crate::NodeConfig>,
    pub term: u64,
    pub me: MachineId,
    pub raft: crate::raft::RaftHandle,
    pub state: crate::state::StateReader,
    pub swim: crate::swim::SwimHandle,
    /// The leader's own `local.db` (webhook delivery records).
    pub local: crate::local::LocalHandle,
    /// Last contact per machine, fed by SWIM and peer calls (status, view polls).
    /// Cleared at the start of every term (rule "Unreachable").
    pub contact: Arc<ContactTracker>,
    /// Usage and custom metrics fed by status reports and `metrics_push` (autoscaler input).
    pub metrics: Arc<std::sync::Mutex<crate::scaling::Metrics>>,
    /// (1.2.5) This daemon's own admin API, once it is up: what a cluster link's requests go
    /// through (`link`).
    pub api: ApiSlot,
}

/// Set by the node when it starts its API server, after the leader tasks.
pub type ApiSlot = Arc<std::sync::OnceLock<axum::Router>>;

impl LeaderContext {
    /// Stamps `at = now_ms()` and proposes as leader of `self.term`.
    pub async fn propose(&self, command: Command) -> Result<Response> {
        let entry = Entry {
            at: now_ms(),
            idempotency: None,
            command,
        };
        self.raft.propose_as_leader(self.term, entry).await
    }

    /// Proposes every command and returns each outcome in order. Commands in one call must
    /// not depend on each other's outcome. They are carried [`MAX_BATCH`] to a log entry
    /// ([`Command::Batch`], each still checked by `apply` on its own), up to
    /// [`PROPOSE_CONCURRENCY`] entries in flight: a pass that places 5,000 instances is ~80
    /// entries, not 5,000 transactions and disk syncs on every voter.
    pub async fn propose_each(&self, commands: Vec<Command>) -> Vec<Result<Response>> {
        let mut chunks: Vec<Vec<Command>> = Vec::new();
        let mut commands = commands.into_iter().peekable();
        while commands.peek().is_some() {
            chunks.push(commands.by_ref().take(MAX_BATCH).collect());
        }
        let answers: Vec<Vec<Result<Response>>> = futures_util::stream::iter(chunks)
            .map(|chunk| self.propose_chunk(chunk))
            .buffered(PROPOSE_CONCURRENCY)
            .collect()
            .await;
        answers.into_iter().flatten().collect()
    }

    async fn propose_chunk(&self, mut chunk: Vec<Command>) -> Vec<Result<Response>> {
        let n = chunk.len();
        if n == 1 {
            if let Some(c) = chunk.pop() {
                return vec![self.propose(c).await];
            }
        }
        match self.propose(Command::Batch { commands: chunk }).await {
            Ok(Ok(Outcome::Batch { results })) if results.len() == n => {
                results.into_iter().map(Ok).collect()
            }
            Ok(Ok(other)) => {
                let e = crate::Error::internal(format!("unexpected answer to a batch: {other:?}"));
                vec![Err(e); n]
            }
            // The whole entry was rejected (for example malformed): so was every command.
            Ok(Err(e)) => vec![Ok(Err(e)); n],
            Err(e) => vec![Err(e); n],
        }
    }

    /// As [`Self::propose_each`]; fails with the first transport error (for example
    /// `unavailable` once deposed). Rejections by `apply` are `Ok(Err(..))` entries.
    pub async fn propose_all(&self, commands: Vec<Command>) -> Result<Vec<Response>> {
        self.propose_each(commands).await.into_iter().collect()
    }
}

/// In-memory last-contact times (leader memory only, never replicated). The peer API records
/// every authenticated call here; SWIM `alive` hints too.
#[derive(Default)]
pub struct ContactTracker {
    pub(crate) inner: std::sync::Mutex<std::collections::HashMap<MachineId, Millis>>,
}

impl ContactTracker {
    fn map(&self) -> std::sync::MutexGuard<'_, std::collections::HashMap<MachineId, Millis>> {
        self.inner.lock().unwrap_or_else(|e| e.into_inner())
    }
    /// Records a contact; never moves a machine's time backwards.
    pub fn touch(&self, machine: MachineId, now: Millis) {
        let mut map = self.map();
        let slot = map.entry(machine).or_insert(now);
        if *slot < now {
            *slot = now;
        }
    }
    pub fn last(&self, machine: MachineId) -> Option<Millis> {
        self.map().get(&machine).copied()
    }
    /// Forgets every contact: a new term starts every timer from zero.
    pub fn clear(&self) {
        self.map().clear();
    }
}

/// One leader-only loop.
#[async_trait]
pub trait LeaderTask: Send {
    fn name(&self) -> &'static str;
    /// Tick period.
    fn interval(&self, cfg: &crate::NodeConfig) -> Duration;
    /// State changes that may justify an early pass between ordinary ticks.
    fn wake_on_commit(&self) -> Option<DispatchWake> {
        None
    }
    fn wake_updates(&self, ctx: &LeaderContext) -> Option<tokio::sync::watch::Receiver<()>> {
        self.wake_on_commit()
            .map(|wake| ctx.state.dispatch_changes(wake))
    }
    /// Least time from the end of a pass that took `pass` to the next early one.
    fn wake_spacing(&self, pass: Duration) -> Duration {
        (pass * 4).min(COMMITTED_WAKE_SPACING)
    }
    async fn tick_on_wake(&mut self, ctx: &LeaderContext) -> Result<()> {
        self.tick(ctx).await
    }
    /// Called once when a term starts, before the first tick. Reset in-memory timers here.
    async fn start_term(&mut self, _ctx: &LeaderContext) -> Result<()> {
        Ok(())
    }
    /// One pass. An error is logged and the task ticks again next period.
    async fn tick(&mut self, ctx: &LeaderContext) -> Result<()>;
}

/// The cluster tasks owned by C1: unreachable timers, cluster reconciler, scheduler.
fn c1_leader_tasks() -> Vec<Box<dyn LeaderTask>> {
    vec![
        Box::new(crate::reconciler::UnreachableTask::default()),
        Box::new(crate::reconciler::ReconcilerTask::default()),
        Box::new(crate::scheduler::SchedulerTask::default()),
    ]
}

/// Every leader task. Owners add theirs inside their region. Called once per term, so every
/// task starts with empty memory.
pub fn leader_tasks() -> Vec<Box<dyn LeaderTask>> {
    let mut tasks: Vec<Box<dyn LeaderTask>> = Vec::new();
    tasks.extend(c1_leader_tasks());
    // A: extend here (voter management: crate::cluster::VoterTask)
    tasks.push(Box::new(crate::cluster::VoterTask::default()));
    // C: extend here (scheduler::SchedulerTask, reconciler::ReconcilerTask,
    //    reconciler::UnreachableTask, jobs::CronTask, jobs::JobTask,
    //    scaling::AutoscaleTask)
    // C (c2): jobs and scaling
    tasks.push(Box::new(crate::jobs::CronTask));
    tasks.push(Box::new(crate::jobs::JobTask::default()));
    tasks.push(Box::new(crate::scaling::AutoscaleTask::default()));
    // F: extend here (webhooks::DeliveryTask, events::HousekeepingTask)
    tasks.push(Box::new(crate::webhooks::DeliveryTask::new()));
    tasks.push(Box::new(crate::events::HousekeepingTask));
    tasks.push(Box::new(crate::state::lifecycle::ActivationTask));
    tasks.push(Box::new(crate::state::activation::ExpiryTask));
    tasks.push(Box::new(crate::state::suspicion::ActivationTask));
    tasks.push(Box::new(crate::state::suspicion::ObservationTask::default()));
    tasks.push(Box::new(crate::state::worker_receipts::ActivationTask));
    tasks.push(Box::new(crate::state::route_receipts::ActivationTask));
    tasks.push(Box::new(crate::state::volume_receipts::ActivationTask));
    tasks.push(Box::new(crate::state::idle_episodes::ActivationTask));
    tasks.push(Box::new(crate::state::job_mounts::ActivationTask));
    tasks.push(Box::new(crate::state::restart_receipts::ActivationTask));
    // 1.1.0: each task lives in its owning package's file (stubs until it lands).
    // extend here: P1
    tasks.push(Box::new(crate::state::tokens::TokenGcTask));
    // extend here: P3
    tasks.push(Box::new(crate::reconciler::rollout::RolloutTask));
    tasks.push(Box::new(crate::reconciler::rollout::TrialTask)); // 1.2.6
    tasks.push(Box::new(crate::state::StopGateTask));
    // extend here: P6
    tasks.push(Box::new(crate::state::shortage::CapacityTask::default()));
    tasks.push(Box::new(crate::state::shortage::IdleTask));
    tasks.push(Box::new(crate::state::drain::DrainTask));
    // extend here: P7
    tasks.push(Box::new(crate::volumes::VolumeTask::default()));
    // extend here: P8
    tasks.push(Box::new(crate::handlers::HandlerTask::default()));
    // extend here: P10
    tasks.push(Box::new(crate::usage::UsageTask::default()));
    tasks.push(Box::new(crate::usage::deliver::UsageDeliveryTask::default()));
    // extend here: 1.2.1 certificates
    tasks.push(Box::new(CertificateExpiryTask));
    // 1.2.4: nca updates itself
    tasks.push(Box::new(crate::update::cluster::UpdateTask::default()));
    // 1.2.5: cluster links
    tasks.push(Box::new(crate::link::LinkTask::default()));
    // 1.2.6: the move from Caddy
    tasks.push(Box::new(crate::proxy::turns::IngressTask::default()));
    // 1.2.6: automatic certificates
    tasks.push(Box::new(crate::acme::CertificateTask::default()));
    // 1.2.6: a preshared key for each two machines
    tasks.push(Box::new(crate::state::pairs::PairTask));
    // 1.2.6: the image of the AWS helpers follows the version
    tasks.push(Box::new(crate::builtin::BuiltinImageTask));
    tasks
}

/// (1.2.1) Hourly, and at the start of every term: proposes `CertificateExpiry` with the
/// smallest threshold of `[30, 14, 7, 1, 0]` days each stored certificate has reached and
/// not yet announced (`state::certificates::due_expiries`). `apply` re-checks against
/// `Entry.at`, so each event fires once across leader changes and restarts.
pub struct CertificateExpiryTask;

#[async_trait]
impl LeaderTask for CertificateExpiryTask {
    fn name(&self) -> &'static str {
        "certificate-expiry"
    }

    fn interval(&self, _cfg: &crate::NodeConfig) -> Duration {
        Duration::from_secs(3600)
    }

    async fn tick(&mut self, ctx: &LeaderContext) -> Result<()> {
        let now = now_ms();
        let commands = ctx.state.due_certificate_expiries(now)?;
        for result in ctx.propose_all(commands).await? {
            result?;
        }
        Ok(())
    }
}

/// Watches `raft.leader_watch()`; for each term this node leads, builds a [`LeaderContext`],
/// calls `start_term` on every task and ticks each on its interval until the term ends.
/// Everything a term owns (tasks, their memory, in-flight proposals) is dropped the moment
/// this node is deposed or the term changes.
#[allow(clippy::too_many_arguments)]
pub async fn run(
    cfg: Arc<crate::NodeConfig>,
    raft: crate::raft::RaftHandle,
    state: crate::state::StateReader,
    swim: crate::swim::SwimHandle,
    local: crate::local::LocalHandle,
    contact: Arc<ContactTracker>,
    metrics: Arc<std::sync::Mutex<crate::scaling::Metrics>>,
    api: ApiSlot,
    mut shutdown: tokio::sync::watch::Receiver<bool>,
) {
    let mut leader_rx = raft.leader_watch();
    // (term, the term's supervisor) while this node leads.
    let mut current: Option<(u64, tokio::task::JoinHandle<()>)> = None;
    loop {
        if *shutdown.borrow() {
            break;
        }
        let info = leader_rx.borrow_and_update().clone();
        let lead = info.as_ref().filter(|i| i.is_self).map(|i| (i.id, i.term));
        let same_term = matches!((&lead, &current), (Some((_, t)), Some((r, _))) if t == r);
        if !same_term {
            if let Some((term, handle)) = current.take() {
                handle.abort();
                tracing::info!(term, "leader term ended; leader tasks stopped");
            }
            if let Some((me, term)) = lead {
                // Rule "Unreachable": a new leader starts every timer from zero.
                contact.clear();
                let ctx = LeaderContext {
                    cfg: cfg.clone(),
                    term,
                    me,
                    raft: raft.clone(),
                    state: state.clone(),
                    swim: swim.clone(),
                    local: local.clone(),
                    contact: contact.clone(),
                    metrics: metrics.clone(),
                    api: api.clone(),
                };
                tracing::info!(term, "became leader; starting leader tasks");
                current = Some((term, tokio::spawn(run_term(ctx))));
            }
        }
        tokio::select! {
            changed = leader_rx.changed() => {
                if changed.is_err() {
                    break; // Raft is gone.
                }
            }
            _ = shutdown.changed() => {}
        }
    }
    if let Some((_, handle)) = current.take() {
        handle.abort();
    }
}

/// Runs every task of one term, each on its own interval in its own Tokio task, so a slow
/// pass never delays another task. Aborting this future drops the set, which aborts them all.
async fn run_term(ctx: LeaderContext) {
    let mut set = tokio::task::JoinSet::new();
    for task in leader_tasks() {
        set.spawn(run_task(ctx.clone(), task));
    }
    while let Some(res) = set.join_next().await {
        if let Err(e) = res {
            if e.is_panic() {
                tracing::error!(term = ctx.term, "a leader task panicked: {e}");
            }
        }
    }
}

async fn run_task(ctx: LeaderContext, mut task: Box<dyn LeaderTask>) {
    let name = task.name();
    let mut changes = task.wake_updates(&ctx);
    if let Err(e) = task.start_term(&ctx).await {
        tracing::warn!(task = name, term = ctx.term, "start_term failed: {e}");
    }
    let period = task.interval(&ctx.cfg).max(Duration::from_millis(10));
    let mut timer = tokio::time::interval(period);
    timer.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
    let mut eligible = tokio::time::Instant::now();
    loop {
        let early = if let Some(changes) = &mut changes {
            let early = tokio::select! {
                _ = timer.tick() => false,
                _ = wait_for_update(changes, eligible) => true,
            };
            // Updates observed here are already available to the pass. An update made
            // while the pass is running remains pending.
            changes.borrow_and_update();
            early
        } else {
            timer.tick().await;
            false
        };
        let began = tokio::time::Instant::now();
        let result = if early {
            task.tick_on_wake(&ctx).await
        } else {
            task.tick(&ctx).await
        };
        if let Err(e) = result {
            tracing::warn!(task = name, term = ctx.term, "leader task pass failed: {e}");
        }
        let ended = tokio::time::Instant::now();
        eligible = ended + task.wake_spacing(ended - began);
    }
}

async fn wait_for_update(
    changes: &mut tokio::sync::watch::Receiver<()>,
    eligible: tokio::time::Instant,
) {
    tokio::time::sleep_until(eligible).await;
    if changes.changed().await.is_err() {
        std::future::pending::<()>().await;
    }
}
