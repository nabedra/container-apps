//! Leader worker for the fenced cluster webhook protocol.

use super::{
    EVENTS_PER_TICK, MAX_ATTEMPTS, backoff, deliver_event, delivery_id, local_data_key,
    record_attempt,
};
use crate::error::{Error, Result};
use crate::leader::LeaderContext;
use crate::state::webhook::Work;
use crate::types::*;
use std::collections::{HashMap, HashSet};
use std::time::Instant;
use tokio::task::{Id, JoinSet};

const MAX_WORKERS: usize = 32;

#[derive(Default)]
pub(super) struct ClusterDelivery {
    fenced: bool,
    running: HashMap<Id, String>,
    workers: JoinSet<Result<Option<Retry>>>,
    retry: HashMap<String, Retry>,
    last_started: Option<String>,
}

#[derive(Clone)]
struct Retry {
    revision: u64,
    seq: u64,
    attempts: u32,
    next_at: Instant,
}

async fn propose(ctx: &LeaderContext, action: WebhookCommand) -> Result<Outcome> {
    ctx.propose(Command::WebhookProtocol { action }).await?
}

impl ClusterDelivery {
    pub(super) async fn tick(&mut self, ctx: &LeaderContext) -> Result<()> {
        if !self.fenced {
            propose(ctx, WebhookCommand::Fence { term: ctx.term }).await?;
            self.fenced = true;
        }

        while let Some(joined) = self.workers.try_join_next_with_id() {
            match joined {
                Ok((id, result)) => {
                    let Some(name) = self.running.remove(&id) else {
                        continue;
                    };
                    match result {
                        Ok(Some(retry)) => {
                            self.retry.insert(name, retry);
                        }
                        Ok(None) => {}
                        Err(e) => {
                            tracing::warn!(webhook = %name, error = %e, "webhook delivery pass failed")
                        }
                    }
                }
                Err(e) => {
                    self.running.remove(&e.id());
                    tracing::warn!(error = %e, "cluster webhook worker stopped");
                }
            }
        }
        let hooks = super::cluster_webhooks(&ctx.state)?;
        let names: HashSet<_> = hooks.iter().map(|webhook| &webhook.name).collect();
        self.retry.retain(|name, _| names.contains(name));
        let offset = self.last_started.as_ref().map_or(0, |name| {
            hooks.partition_point(|webhook| &webhook.name <= name)
        });
        for hook in hooks.iter().cycle().skip(offset).take(hooks.len()) {
            if self.running.len() == MAX_WORKERS {
                break;
            }
            if self.running.values().any(|name| name == &hook.name) {
                continue;
            }
            // The worker compares retry state to the committed revision before
            // honoring its deadline, so an edit immediately gets a clean attempt.
            let name = hook.name.clone();
            let pending = self.retry.remove(&name);
            let worker_ctx = ctx.clone();
            let worker_name = name.clone();
            let worker = self
                .workers
                .spawn(async move { deliver_webhook(&worker_ctx, &worker_name, pending).await });
            self.running.insert(worker.id(), name.clone());
            self.last_started = Some(name);
        }
        Ok(())
    }
}

/// 1.1.0 (v2.md §14): one event per request, in event order per webhook (stop-and-wait on the
/// committed cursor), at least once. Every attempt is granted by a committed `Claim`, which
/// also counts it in the replicated delivery log, so a new leader continues the count and the
/// backoff: at most [`MAX_ATTEMPTS`] attempts in all, then the delivery is `failed` (dead
/// letter) and the webhook moves on. A failed attempt's reason is committed (`Attempt`).
async fn deliver_webhook(
    ctx: &LeaderContext,
    name: &str,
    mut retry: Option<Retry>,
) -> Result<Option<Retry>> {
    let cluster_id = ctx
        .state
        .settings()?
        .map(|s| s.id.to_string())
        .unwrap_or_default();
    // Where this pass may send (SEC-040): read once per pass, and only when an event is due.
    let mut targets = None;
    for _ in 0..EVENTS_PER_TICK {
        let Some((position, work)) = ctx.state.cluster_webhook_work(name, ctx.term)? else {
            return Ok(None);
        };
        let work = match work {
            Work::Skip(through) => {
                propose(ctx, WebhookCommand::Skip { position, through }).await?;
                retry = None;
                continue;
            }
            Work::Deliver(event) => event,
        };
        let (done, last_at) = ctx
            .state
            .webhook_delivery_progress(name, work.seq)?
            .unwrap_or((0, 0));
        match retry.take() {
            // This term already waits on this event: honor its deadline unless the webhook
            // was edited since (an edit gets an immediate attempt).
            Some(p) if p.seq == work.seq => {
                if p.revision == position.revision && p.next_at > Instant::now() {
                    return Ok(Some(p));
                }
            }
            // A new leader (or a new term): the committed log says when the last attempt
            // started; wait out its backoff before the next one.
            _ if done > 0 && done < MAX_ATTEMPTS => {
                let due = last_at.saturating_add(
                    i64::try_from(backoff(&ctx.cfg, done).as_millis()).unwrap_or(i64::MAX),
                );
                let wait = due.saturating_sub(now_ms());
                if wait > 0 {
                    return Ok(Some(Retry {
                        revision: position.revision,
                        seq: work.seq,
                        attempts: done,
                        next_at: Instant::now()
                            + std::time::Duration::from_millis(u64::try_from(wait).unwrap_or(0)),
                    }));
                }
            }
            _ => {}
        }
        // Read before the claim, so a failed read never spends a granted attempt.
        if targets.is_none() {
            targets = Some(super::target::policy(&ctx.cfg, &ctx.state)?);
        }
        let attempts = done.saturating_add(1);
        let outcome = propose(
            ctx,
            WebhookCommand::Claim {
                position: position.clone(),
                event: work.seq,
            },
        )
        .await?;
        let Outcome::WebhookGranted { grant } = outcome else {
            return Err(Error::conflict(
                "cluster webhook claim has no authorization",
            ));
        };

        // A crash after the last allowed attempt failed: give up without another request.
        if done >= MAX_ATTEMPTS {
            propose(
                ctx,
                WebhookCommand::Complete {
                    position,
                    token: grant.token,
                    event: grant.event.seq,
                    dead_letter: Some(DeadLetter {
                        seq: grant.event.seq,
                        attempts: done,
                        error: "gave up after the last allowed attempt".into(),
                    }),
                },
            )
            .await?;
            continue;
        }

        // This response authorizes exactly one ordinary HTTP request. A timed-out
        // proposal response authorizes none. We never load reusable grants from disk.
        let secret = match &grant.encrypted_secret {
            Some(ciphertext) => Some(local_data_key(&ctx.local)?.open(ciphertext)?),
            None => None,
        };
        let envelope = crate::events::envelope(&cluster_id, &grant.event);
        let policy = targets
            .as_ref()
            .ok_or_else(|| Error::internal("no webhook target policy"))?;
        let result = deliver_event(
            &ctx.cfg,
            policy,
            &grant.webhook.url,
            secret.as_deref(),
            &envelope,
            &delivery_id(name, grant.event.seq),
        )
        .await;
        drop(secret);
        let failure = match &result {
            Ok(status) if (200..300).contains(status) => None,
            Ok(status) if (300..400).contains(status) => Some(format!(
                "receiver answered {status} (redirects are not followed)"
            )),
            Ok(status) => Some(format!("receiver answered {status}")),
            Err(error) => Some(error.message.clone()),
        };
        record_attempt(
            &ctx.local,
            name,
            "cluster",
            grant.event.seq,
            attempts,
            result.as_ref().ok().copied(),
            failure.as_deref(),
        );

        let dead_letter = match failure {
            None => None,
            Some(error) if attempts >= MAX_ATTEMPTS => Some(DeadLetter {
                seq: grant.event.seq,
                attempts,
                error: error.chars().take(512).collect(),
            }),
            Some(error) => {
                // The reason goes into the replicated delivery log; a refused record (the
                // webhook was edited or removed meanwhile) changes nothing to retry.
                if let Err(e) = propose(
                    ctx,
                    WebhookCommand::Attempt {
                        position: position.clone(),
                        token: grant.token,
                        event: grant.event.seq,
                        error,
                    },
                )
                .await
                {
                    tracing::debug!(webhook = %name, error = %e, "webhook attempt not recorded");
                }
                return Ok(Some(Retry {
                    revision: position.revision,
                    seq: grant.event.seq,
                    attempts,
                    next_at: Instant::now() + backoff(&ctx.cfg, attempts),
                }));
            }
        };
        let terminal = dead_letter.is_some();
        propose(
            ctx,
            WebhookCommand::Complete {
                position,
                token: grant.token,
                event: grant.event.seq,
                dead_letter,
            },
        )
        .await?;
        if terminal {
            record_attempt(
                &ctx.local,
                name,
                "cluster",
                grant.event.seq,
                attempts,
                None,
                Some("dead letter"),
            );
        }
    }
    Ok(None)
}
