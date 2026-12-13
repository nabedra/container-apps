//! Owner: P8 (handlers). The leader's [`HandlerTask`]: for each app with handlers and no run
//! in flight, the next matching event after its cursor becomes a `StartHandlerRun`
//! (change-map 2.6, v2.md §15).
//!
//! Everything the task decides comes from committed state (`state::handlers`): the app's
//! cursor, its run in flight and that run's latest attempt. Per app, one pass does one of:
//!
//! - no run in flight, app not stopped: find the next event after the cursor that one of the
//!   app's handlers selects and propose `StartHandlerRun` with a fresh key sealed with the
//!   data key (runs go one at a time, in event order);
//! - the run's latest attempt exited 0: `AckHandler { succeeded }`;
//! - it failed (non-zero exit, crash, `timeout`, lost machine): if the event still applies
//!   (`capacity.needed`, `machine.idle`, `volume.*`) or fewer than 10 attempts were made
//!   (other types), the next attempt after [`crate::jobs::next_attempt_delay`] (another
//!   `StartHandlerRun`, which also replaces the key); else `AckHandler { gave_up }`;
//! - it was preempted (its controller drained or left, COR-019): the next attempt at once,
//!   with a new key (`StartHandlerRun`; the job pass never starts a handler run's attempt
//!   with the key of the one before, v2.md §15);
//! - the app was stopped: `AckHandler { stopped }` (the event goes again after a start);
//! - the handler was removed or the run cancelled: `AckHandler { gave_up }`.
//!
//! A new leader keeps every committed decision: the cursor never moves back and a run in
//! flight is driven on, so a leader change neither skips nor repeats an event (beyond the
//! at-least-once of a run whose last attempt was still going). Its backoff memory starts
//! empty: a failed attempt waits one full delay from when the new leader first sees it.

use crate::leader::{LeaderContext, LeaderTask};
use crate::state::handlers::{HandlerApp, HandlerRunState, MAX_ATTEMPTS};
use crate::types::*;
use crate::{Error, Result};
use std::collections::HashMap;
use std::time::{Duration, Instant};

/// Events read per database read while looking for an app's next event.
const SCAN_PAGE: u32 = 1000;
/// Reads per app per pass (a long stretch of events no handler wants is passed in steps).
const SCAN_PAGES: usize = 10;

/// What a key is made of: the cluster id, the CA certificate (both inside the key) and the
/// data key that seals it for the log.
pub(crate) struct KeyMaterial {
    cluster: uuid::Uuid,
    ca_pem: String,
    data_key: crate::auth::DataKey,
}

impl KeyMaterial {
    pub(crate) fn load(ctx: &LeaderContext) -> Result<KeyMaterial> {
        let cluster = ctx
            .state
            .settings()?
            .ok_or_else(|| Error::unavailable("the cluster has no settings yet"))?
            .id;
        let ca = ctx
            .local
            .get("ca.pem")?
            .ok_or_else(|| Error::unavailable("cluster CA not in local.db"))?;
        Ok(KeyMaterial {
            cluster,
            ca_pem: String::from_utf8(ca).map_err(Error::internal)?,
            data_key: crate::webhooks::local_data_key(&ctx.local)?,
        })
    }

    pub(crate) fn issue(&self) -> Result<HandlerRunKey> {
        crate::auth::keys::issue_run_key(self.cluster, &self.ca_pem, &self.data_key)
    }
}

#[derive(Default)]
pub struct HandlerTask {
    /// Per app: the last event this term read without finding one for the app.
    scanned: HashMap<String, u64>,
    /// Per run whose latest attempt failed: (that attempt, when the next one may start).
    retry: HashMap<String, (u32, Instant)>,
    key: Option<KeyMaterial>,
}

#[async_trait::async_trait]
impl LeaderTask for HandlerTask {
    fn name(&self) -> &'static str {
        "handlers"
    }
    fn interval(&self, cfg: &crate::NodeConfig) -> Duration {
        cfg.cron_interval
    }
    fn wake_on_commit(&self) -> Option<crate::state::DispatchWake> {
        Some(crate::state::DispatchWake::Jobs)
    }
    async fn tick(&mut self, ctx: &LeaderContext) -> Result<()> {
        let reader = ctx.state.clone();
        let apps = crate::probe::blocking(move || reader.handler_apps())
            .await
            .map_err(Error::internal)??;
        self.scanned
            .retain(|app, _| apps.iter().any(|a| &a.app == app));
        self.retry.retain(|run, _| {
            apps.iter()
                .any(|a| a.run.as_ref().is_some_and(|r| &r.run == run))
        });
        for app in &apps {
            match &app.run {
                Some(run) => self.drive(ctx, app, run).await?,
                None if app.stopped || app.handlers.is_empty() => {}
                None => self.dispatch(ctx, app).await?,
            }
        }
        Ok(())
    }
}

impl HandlerTask {
    fn key(&mut self, ctx: &LeaderContext) -> Result<HandlerRunKey> {
        if self.key.is_none() {
            self.key = Some(KeyMaterial::load(ctx)?);
        }
        match &self.key {
            Some(k) => k.issue(),
            None => Err(Error::internal("no key material")),
        }
    }

    /// Proposes `command`; a rejection by `apply` is logged (the next pass reconsiders), a
    /// transport error (deposed, no quorum) ends the pass.
    async fn propose(ctx: &LeaderContext, app: &str, command: Command) -> Result<bool> {
        match ctx.propose(command).await? {
            Ok(_) => Ok(true),
            Err(e) => {
                tracing::debug!(app, error = %e, "handler proposal rejected by apply");
                Ok(false)
            }
        }
    }

    async fn ack(
        ctx: &LeaderContext,
        app: &HandlerApp,
        run: &HandlerRunState,
        outcome: HandlerOutcome,
    ) -> Result<()> {
        Self::propose(
            ctx,
            &app.app,
            Command::AckHandler {
                app: app.app.clone(),
                seq: run.event_seq,
                outcome,
            },
        )
        .await
        .map(|_| ())
    }

    /// No run in flight: the next event after the cursor one of the app's handlers gets.
    async fn dispatch(&mut self, ctx: &LeaderContext, app: &HandlerApp) -> Result<()> {
        let mut from = app
            .cursor
            .max(self.scanned.get(&app.app).copied().unwrap_or(0));
        let mut found = None;
        for _ in 0..SCAN_PAGES {
            let reader = ctx.state.clone();
            let handlers = app.handlers.clone();
            let (hit, end) = crate::probe::blocking(move || {
                reader.handler_next_event(&handlers, from, SCAN_PAGE)
            })
            .await
            .map_err(Error::internal)??;
            if hit.is_some() || end == from {
                found = hit;
                break;
            }
            from = end;
        }
        let Some((event_seq, job)) = found else {
            self.scanned.insert(app.app.clone(), from);
            return Ok(());
        };
        let key = self.key(ctx)?;
        let started = Self::propose(
            ctx,
            &app.app,
            Command::StartHandlerRun {
                app: app.app.clone(),
                event_seq,
                job,
                key,
            },
        )
        .await?;
        if started {
            self.scanned.remove(&app.app);
        }
        Ok(())
    }

    /// The run in flight: end it, retry it, or let the job pass drive its attempt.
    async fn drive(
        &mut self,
        ctx: &LeaderContext,
        app: &HandlerApp,
        run: &HandlerRunState,
    ) -> Result<()> {
        if app.stopped {
            return Self::ack(ctx, app, run, HandlerOutcome::Stopped).await;
        }
        if !app.handlers.iter().any(|h| h.job == run.job) {
            return Self::ack(ctx, app, run, HandlerOutcome::GaveUp).await;
        }
        // A preempted attempt (its controller drained or left, COR-019) is not a failure: the
        // next attempt starts at once, with no backoff and no attempt counted.
        let preempted = match run.state {
            Some(JobRunState::Succeeded) => {
                return Self::ack(ctx, app, run, HandlerOutcome::Succeeded).await;
            }
            _ if run.done => return Self::ack(ctx, app, run, HandlerOutcome::GaveUp).await,
            Some(JobRunState::Failed) if !run.stop => false,
            Some(JobRunState::Cancelled) if !run.stop => true,
            // Pending, running or unknown: the job pass places and times it out.
            _ => return Ok(()),
        };
        let reader = ctx.state.clone();
        let seq = run.event_seq;
        let applies = crate::probe::blocking(move || {
            Ok::<_, Error>(match reader.handler_event(seq)? {
                Some(e) => Some(reader.handler_event_applies(&e)?),
                None => None,
            })
        })
        .await
        .map_err(Error::internal)??;
        let give_up = match applies {
            // The event is no longer retained: nothing to hand the next attempt.
            None => true,
            Some(Some(applies)) => !applies,
            Some(None) => !preempted && run.counted >= MAX_ATTEMPTS,
        };
        if give_up {
            return Self::ack(ctx, app, run, HandlerOutcome::GaveUp).await;
        }
        let now = Instant::now();
        if preempted {
            let key = self.key(ctx)?;
            return Self::propose(
                ctx,
                &app.app,
                Command::StartHandlerRun {
                    app: app.app.clone(),
                    event_seq: run.event_seq,
                    job: run.job.clone(),
                    key,
                },
            )
            .await
            .map(|_| ());
        }
        let due = match self.retry.get(&run.run) {
            Some((attempt, due)) if *attempt == run.attempt => *due,
            _ => {
                let due = now + crate::jobs::next_attempt_delay(run.counted);
                self.retry.insert(run.run.clone(), (run.attempt, due));
                due
            }
        };
        if now < due {
            return Ok(());
        }
        let key = self.key(ctx)?;
        Self::propose(
            ctx,
            &app.app,
            Command::StartHandlerRun {
                app: app.app.clone(),
                event_seq: run.event_seq,
                job: run.job.clone(),
                key,
            },
        )
        .await
        .map(|_| ())
    }
}
