//! Leader worker for the fenced cluster webhook protocol.

use super::{EVENTS_PER_TICK, MAX_ATTEMPTS, backoff, deliver, local_data_key, record_attempt};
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

async fn deliver_webhook(
    ctx: &LeaderContext,
    name: &str,
    mut retry: Option<Retry>,
) -> Result<Option<Retry>> {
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
        let attempts = match retry.take() {
            Some(p) if p.revision == position.revision && p.seq == work.seq => {
                if p.next_at > Instant::now() {
                    return Ok(Some(p));
                }
                p.attempts + 1
            }
            _ => 1,
        };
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

        // This response authorizes exactly one ordinary HTTP request. A timed-out
        // proposal response authorizes none. We never load reusable grants from disk.
        let secret = match &grant.encrypted_secret {
            Some(ciphertext) => Some(local_data_key(&ctx.local)?.open(ciphertext)?),
            None => None,
        };
        let result = deliver(
            &grant.webhook.url,
            secret.as_deref(),
            std::slice::from_ref(&grant.event),
            ctx.cfg.webhook_timeout,
        )
        .await;
        let failure = match &result {
            Ok(status) if (200..300).contains(status) => None,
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
            Some(_) => {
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
