//! Leader worker for the fenced cluster webhook protocol.

use super::{
    EVENTS_PER_TICK, MAX_ATTEMPTS, backoff, deliver_event, delivery_id, local_data_key,
    queue_attempt,
};
use crate::error::{Error, ErrorCode, Result};
use crate::leader::LeaderContext;
use crate::state::webhook::Work;
use crate::types::*;
use std::collections::{HashMap, HashSet};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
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
    /// More webhooks than worker slots: a busy worker then ends its pass after
    /// [`EVENTS_PER_TICK`] events, so that every webhook gets its turn.
    crowded: Arc<AtomicBool>,
}

#[derive(Clone)]
struct Retry {
    revision: u64,
    seq: u64,
    attempts: u32,
    next_at: Instant,
    /// The grant of a request the receiver accepted whose completion was not committed:
    /// the next pass of this term commits it before it sends anything for the webhook.
    accepted: Option<LogIndex>,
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
        self.crowded
            .store(hooks.len() > MAX_WORKERS, Ordering::Relaxed);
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
            let crowded = self.crowded.clone();
            let worker = self.workers.spawn(async move {
                deliver_webhook(&worker_ctx, &worker_name, pending, &crowded).await
            });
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
///
/// A pass goes on while events wait: the next one is sent as soon as the previous one's
/// completion is committed, with no timer between them. It ends when nothing waits, on a
/// failed attempt, or after [`EVENTS_PER_TICK`] events while the webhooks are `crowded`.
async fn deliver_webhook(
    ctx: &LeaderContext,
    name: &str,
    mut retry: Option<Retry>,
    crowded: &AtomicBool,
) -> Result<Option<Retry>> {
    let cluster_id = ctx
        .state
        .settings()?
        .map(|s| s.id.to_string())
        .unwrap_or_default();
    // Where this pass may send (SEC-040): read when an event is due, and again every
    // `EVENTS_PER_TICK` steps of a long pass.
    let mut targets = None;
    // The connection of the pass's last request, for its next one.
    let mut connection = None;
    // A retry due before the next pass waits out its deadline here, so it is sent when due
    // and not on the first pass after it.
    if let Some(p) = &retry {
        let wait = p.next_at.saturating_duration_since(Instant::now());
        if !wait.is_zero() && wait <= super::tick_period(&ctx.cfg) {
            tokio::time::sleep(wait).await;
        }
    }
    for step in 0usize.. {
        if step > 0 && step % EVENTS_PER_TICK == 0 {
            if crowded.load(Ordering::Relaxed) {
                break;
            }
            targets = None;
        }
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
            // The receiver accepted this event in an earlier pass of this term, but its
            // completion was not committed: commit it now and send nothing.
            Some(Retry {
                revision,
                seq,
                attempts,
                accepted: Some(token),
                ..
            }) if seq == work.seq && revision == position.revision => {
                match complete_accepted(ctx, name, position, token, seq, attempts).await? {
                    Some(left) => return Ok(Some(left)),
                    None => continue,
                }
            }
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
                        accepted: None,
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
            &mut connection,
        )
        .await;
        // The backoff of a failure counts from here, not from when its reason is committed.
        let ended = Instant::now();
        drop(secret);
        let failure = match &result {
            Ok(status) if (200..300).contains(status) => None,
            Ok(status) if (300..400).contains(status) => Some(format!(
                "receiver answered {status} (redirects are not followed)"
            )),
            Ok(status) => Some(format!("receiver answered {status}")),
            Err(error) => Some(error.message.clone()),
        };
        queue_attempt(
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
                    next_at: ended + backoff(&ctx.cfg, attempts),
                    accepted: None,
                }));
            }
        };
        let Some(dead_letter) = dead_letter else {
            let seq = grant.event.seq;
            match complete_accepted(ctx, name, position, grant.token, seq, attempts).await? {
                Some(left) => return Ok(Some(left)),
                None => continue,
            }
        };
        propose(
            ctx,
            WebhookCommand::Complete {
                position,
                token: grant.token,
                event: grant.event.seq,
                dead_letter: Some(dead_letter),
            },
        )
        .await?;
        queue_attempt(
            &ctx.local,
            name,
            "cluster",
            grant.event.seq,
            attempts,
            None,
            Some("dead letter"),
        );
    }
    Ok(None)
}

/// Commits the completion of a request the receiver accepted. When the commit fails without
/// a definite answer (no quorum confirmed this leader, the outcome was lost), the grant is
/// kept: the next pass of this term commits it again before it sends anything, and only a
/// sender that does not know of the request (a new leader, a restarted daemon) sends the
/// event again.
async fn complete_accepted(
    ctx: &LeaderContext,
    name: &str,
    position: WebhookPosition,
    token: LogIndex,
    event: u64,
    attempts: u32,
) -> Result<Option<Retry>> {
    let revision = position.revision;
    let complete = WebhookCommand::Complete {
        position,
        token,
        event,
        dead_letter: None,
    };
    match propose(ctx, complete).await {
        Ok(_) => Ok(None),
        Err(e) if matches!(e.code, ErrorCode::Unavailable | ErrorCode::UnknownOutcome) => {
            tracing::warn!(webhook = %name, event, error = %e, "accepted webhook delivery not committed yet");
            Ok(Some(Retry {
                revision,
                seq: event,
                attempts,
                next_at: Instant::now(),
                accepted: Some(token),
            }))
        }
        Err(e) => Err(e),
    }
}
