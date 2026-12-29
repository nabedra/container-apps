//! One replicated clock per app, independent of pod generations and replica counts.
//! The Raft index of deployment or explicit resume fences receipts from earlier runs.

use super::{alloc, apply::Ctx, db, deploy, workloads};
use crate::leader::{LeaderContext, LeaderTask};
use crate::types::*;
use crate::{Error, Result};
use rusqlite::{Connection, OptionalExtension, params};
use std::time::Duration;

#[derive(Default)]
pub(super) struct Activation {
    pub id: LogIndex,
    pub max_runtime: Option<Millis>,
    pub started_at: Option<Millis>,
    pub expires_at: Option<Millis>,
    pub stopped: bool,
    pub reason: Option<String>,
    overridden: bool,
}

pub(super) fn load(c: &Connection, app: &str) -> Result<Option<Activation>> {
    Ok(c.prepare_cached(
        "SELECT activation, max_runtime, started_at, expires_at, stopped, reason, overridden
         FROM app_activation WHERE app = ?1",
    )?
    .query_row([app], |row| {
        Ok(Activation {
            id: db::u(row.get(0)?),
            max_runtime: row.get(1)?,
            started_at: row.get(2)?,
            expires_at: row.get(3)?,
            stopped: row.get(4)?,
            reason: row.get(5)?,
            overridden: row.get(6)?,
        })
    })
    .optional()?)
}

impl Activation {
    fn save(&self, ctx: &Ctx<'_>, app: &str) -> Result<()> {
        let expires_at = match self.max_runtime {
            None => None,
            Some(limit) => {
                let base = self.started_at.unwrap_or(ctx.at);
                let Some(end) = base.checked_add(limit).filter(|_| limit > 0) else {
                    return Err(Error::invalid_at(
                        "max_runtime",
                        "invalid duration or deadline overflow",
                    ));
                };
                self.started_at.map(|_| end)
            }
        };
        ctx.c.execute(
            "INSERT OR REPLACE INTO app_activation
             (app, activation, max_runtime, overridden, started_at, expires_at, stopped, reason)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8)",
            params![
                app,
                db::i(self.id),
                self.max_runtime,
                self.overridden,
                self.started_at,
                expires_at,
                self.stopped,
                self.reason
            ],
        )?;
        // A shorter default or override, or a late start receipt, can already be overdue.
        if !self.stopped
            && let Some(end) = expires_at.filter(|&end| end <= ctx.at)
        {
            expire(ctx, app, self.id, end)?;
        }
        Ok(())
    }
}

pub(super) fn deploy(
    ctx: &Ctx<'_>,
    app: &str,
    max_runtime: Option<Millis>,
    stopped: bool,
) -> Result<()> {
    let mut run = load(ctx.c, app)?.unwrap_or_else(|| Activation {
        id: ctx.idx,
        stopped,
        ..Default::default()
    });
    if run.overridden || run.stopped && run.reason.is_some() {
        return Ok(());
    }
    run.max_runtime = max_runtime;
    run.save(ctx, app)
}

/// Called only on a real change to the whole app's suspension flag. Withdraw the old
/// copies in this entry, even if a subsequent start beats the next reconciliation.
pub(super) fn suspension(ctx: &Ctx<'_>, app: &str, stopped: bool) -> Result<()> {
    let Some(decl) = deploy::load_decl(ctx.c, app)? else {
        return Ok(());
    };
    if stopped {
        ctx.c.execute(
            "UPDATE app_activation SET stopped = 1 WHERE app = ?1",
            [app],
        )?;
        for allocation in db::allocs_with_prefix(ctx.c, &format!("{app}/{}/", deploy::MAIN_POD))? {
            alloc::stop_intent(ctx, &allocation)?;
        }
        Ok(())
    } else {
        Activation {
            id: ctx.idx,
            max_runtime: decl.declared["max_runtime"].as_i64(),
            ..Default::default()
        }
        .save(ctx, app)
    }
}

/// Only after the allocation, generation, owner and physical start were verified.
/// A slower worker may deliver evidence of an earlier start; never move the clock later.
/// Whether the clock was set or moved.
pub(super) fn started(ctx: &Ctx<'_>, a: &AllocationRecord, at: Option<Millis>) -> Result<bool> {
    if a.instance.pod != deploy::MAIN_POD {
        return Ok(false);
    }
    let app = &a.instance.app;
    let Some(mut run) = load(ctx.c, app)? else {
        return Ok(false);
    };
    let at = at.filter(|&t| t > 0).unwrap_or(ctx.at).min(ctx.at);
    if run.stopped || a.allocated_at < run.id || run.started_at.is_some_and(|first| first <= at) {
        return Ok(false);
    }
    run.started_at = Some(at);
    run.save(ctx, app)?;
    Ok(true)
}

impl super::StateReader {
    pub(crate) fn app_activation(&self, app: &str) -> Result<Option<LogIndex>> {
        self.read(|c| Ok(load(c, app)?.map(|run| run.id)))
    }
}

pub(super) fn set_limit(
    ctx: &Ctx<'_>,
    app: &str,
    activation: LogIndex,
    max_runtime: Option<Millis>,
) -> Response {
    let Some(mut run) = load(ctx.c, app)? else {
        return Err(Error::not_found(format!("app {app:?} not found")));
    };
    if run.id != activation || run.stopped {
        return Err(Error::conflict("app stopped or activation changed"));
    }
    run.max_runtime = max_runtime;
    run.overridden = true;
    run.save(ctx, app)?;
    Ok(Outcome::Done)
}

pub(super) fn expire(
    ctx: &Ctx<'_>,
    app: &str,
    activation: LogIndex,
    expires_at: Millis,
) -> Response {
    let Some(run) = load(ctx.c, app)? else {
        return Ok(Outcome::Ignored);
    };
    if run.stopped
        || run.id != activation
        || run.expires_at != Some(expires_at)
        || ctx.at < expires_at
    {
        return Ok(Outcome::Ignored);
    }
    workloads::set_stopped(ctx, app, Some(super::steps::Halt::MaxRuntime), None)?;
    ctx.c.execute(
        "UPDATE app_activation SET reason = 'max_runtime' WHERE app = ?1",
        [app],
    )?;
    Ok(Outcome::Done)
}

/// Scanning the partial deadline index on every tick also covers recovery after a
/// leader change or quorum outage. No volatile timer queue has to survive election.
pub(crate) struct ExpiryTask;

#[async_trait::async_trait]
impl LeaderTask for ExpiryTask {
    fn name(&self) -> &'static str {
        "app-expiry"
    }

    fn interval(&self, cfg: &crate::NodeConfig) -> Duration {
        cfg.reconcile_interval
    }

    async fn tick(&mut self, ctx: &LeaderContext) -> Result<()> {
        let commands = ctx.state.read(|c| {
            let mut query = c.prepare_cached(
                "SELECT app, activation, expires_at FROM app_activation
                 WHERE stopped = 0 AND expires_at <= ?1 ORDER BY expires_at, app",
            )?;
            let rows = query.query_map([now_ms()], |row| {
                Ok(Command::ExpireApp {
                    app: row.get(0)?,
                    activation: db::u(row.get(1)?),
                    expires_at: row.get(2)?,
                })
            })?;
            Ok(rows.collect::<rusqlite::Result<Vec<_>>>()?)
        })?;
        for result in ctx.propose_all(commands).await? {
            result?;
        }
        Ok(())
    }
}
