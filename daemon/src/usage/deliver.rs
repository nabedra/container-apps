//! (1.2.3) Delivery of sealed usage batches (plan "Delivery"): a leader task over
//! `usage_outbox`. Up to `usage_parallel` requests in flight, each one batch's exact bytes,
//! signed and sent under the cluster webhooks' target policy and trust roots
//! (`webhooks::post_signed`). Any 2xx acknowledges; anything else is retried with the same
//! bytes after 1 s, doubling to 5 min, forever. Each batch keeps its own next-attempt time,
//! counted from when its failed attempt was collected: nothing else (an acknowledgement of
//! another batch, a new seal, a tick) sends it earlier. Acknowledged batches are committed in
//! one `AckUsage` at most about once per second. A new leader (and a node that leads again in
//! a later term) has no attempt history: it starts from the committed outbox and sends every
//! undelivered batch at once, up to `usage_parallel` at a time, then backs each off from 1 s
//! again (a receiver deduplicates by batch id).
//!
//! `last_error` (committed) follows the attempts of this term: the reason of the newest failed
//! attempt of a batch not delivered since, or `null` once every batch that failed has been
//! delivered. `usage.delivery_failing` is announced once when no batch has been acknowledged
//! for `usage_failing_after` (counted from the last acknowledgement, or from the sealing of the
//! oldest waiting batch when that is later) while an attempt of this term has failed;
//! `usage.delivery_recovered` at the next acknowledgement (apply).

use crate::Result;
use crate::leader::{LeaderContext, LeaderTask};
use crate::types::*;
use std::collections::HashMap;
use std::time::{Duration, Instant};
use tokio::task::{Id, JoinSet};

/// First retry delay; doubles per attempt up to [`BACKOFF_MAX`].
const BACKOFF_MIN: Duration = Duration::from_secs(1);
const BACKOFF_MAX: Duration = Duration::from_secs(300);
/// `AckUsage` is proposed at most this often.
const ACK_EVERY: Duration = Duration::from_secs(1);
/// The longest `last_error` kept.
const ERROR_CHARS: usize = 200;

/// Retry state of one batch in this term.
struct Retry {
    attempts: u32,
    next_at: Instant,
    error: String,
    failed_at: Instant,
}

#[derive(Default)]
pub struct UsageDeliveryTask {
    retry: HashMap<u64, Retry>,
    running: HashMap<Id, u64>,
    workers: JoinSet<(u64, std::result::Result<u16, String>)>,
    /// Acknowledged by the receiver, not yet committed.
    acked: Vec<u64>,
    last_proposal: Option<Instant>,
}

fn backoff(attempts: u32) -> Duration {
    BACKOFF_MIN
        .saturating_mul(1u32 << attempts.saturating_sub(1).min(16))
        .min(BACKOFF_MAX)
}

/// `"503 Service Unavailable"`.
fn status_text(status: u16) -> String {
    let reason = axum::http::StatusCode::from_u16(status)
        .ok()
        .and_then(|s| s.canonical_reason());
    match reason {
        Some(r) => format!("{status} {r}"),
        None => status.to_string(),
    }
}

fn short(s: &str) -> String {
    s.chars().take(ERROR_CHARS).collect()
}

impl UsageDeliveryTask {
    fn reset(&mut self) {
        self.workers.abort_all();
        self.workers = JoinSet::new();
        self.running.clear();
        self.retry.clear();
        self.acked.clear();
        self.last_proposal = None;
    }

    /// Collects finished attempts.
    fn collect(&mut self) {
        let now = Instant::now();
        while let Some(joined) = self.workers.try_join_next_with_id() {
            let (id, (seq, result)) = match joined {
                Ok(done) => done,
                Err(e) => {
                    // An attempt whose task ended without an answer (it panicked) failed:
                    // it backs off like any other failed attempt.
                    let Some(seq) = self.running.remove(&e.id()) else {
                        continue;
                    };
                    (
                        e.id(),
                        (seq, Err("the delivery attempt was interrupted".to_string())),
                    )
                }
            };
            self.running.remove(&id);
            let error = match result {
                Ok(status) if (200..300).contains(&status) => None,
                Ok(status) if (300..400).contains(&status) => Some(format!(
                    "{} (redirects are not followed)",
                    status_text(status)
                )),
                Ok(status) => Some(status_text(status)),
                Err(e) => Some(short(&e)),
            };
            match error {
                None => {
                    // Other batches keep their own next-attempt time.
                    self.retry.remove(&seq);
                    self.acked.push(seq);
                }
                Some(error) => {
                    let attempts = self.retry.get(&seq).map_or(0, |r| r.attempts) + 1;
                    self.retry.insert(
                        seq,
                        Retry {
                            attempts,
                            next_at: now + backoff(attempts),
                            error,
                            failed_at: now,
                        },
                    );
                }
            }
        }
    }

    /// The `last_error` this term's attempts call for: the newest failure of a batch still
    /// failing, `None` when none is.
    fn wanted_error(&self) -> Option<String> {
        self.retry
            .values()
            .max_by_key(|r| r.failed_at)
            .map(|r| r.error.clone())
    }
}

#[async_trait::async_trait]
impl LeaderTask for UsageDeliveryTask {
    fn name(&self) -> &'static str {
        "usage-delivery"
    }
    fn interval(&self, _cfg: &crate::NodeConfig) -> Duration {
        Duration::from_millis(200)
    }
    async fn start_term(&mut self, _ctx: &LeaderContext) -> Result<()> {
        // A new term sends every batch of the committed outbox again.
        self.reset();
        Ok(())
    }
    async fn tick(&mut self, ctx: &LeaderContext) -> Result<()> {
        self.collect();
        let Some(w) = ctx.state.usage_webhook()? else {
            self.reset();
            return Ok(());
        };
        let outbox = ctx.state.usage_outbox()?;
        self.retry
            .retain(|seq, _| outbox.iter().any(|e| e.seq == *seq));
        let now = Instant::now();
        // Start what is due, oldest first.
        let limit = usize::try_from(ctx.cfg.usage_parallel.max(1)).unwrap_or(1);
        let due: Vec<u64> = outbox
            .iter()
            .map(|e| e.seq)
            .filter(|seq| {
                !self.acked.contains(seq)
                    && !self.running.values().any(|s| s == seq)
                    && self.retry.get(seq).is_none_or(|r| r.next_at <= now)
            })
            .take(limit.saturating_sub(self.running.len()))
            .collect();
        if !due.is_empty() {
            let targets = crate::webhooks::target::policy(&ctx.cfg, &ctx.state)?;
            let secret = ctx
                .state
                .secret(&w.secret)?
                .ok_or_else(|| format!("the signing secret {:?} is missing", w.secret))
                .and_then(|s| {
                    crate::webhooks::local_data_key(&ctx.local)
                        .and_then(|k| k.open(&s.ciphertext))
                        .map_err(|e| format!("the signing secret cannot be opened: {}", e.message))
                });
            let targets = std::sync::Arc::new(targets);
            for seq in due {
                let Some(body) = ctx.state.usage_outbox_body(seq)? else {
                    continue;
                };
                let cfg = ctx.cfg.clone();
                let targets = targets.clone();
                let url = w.url.clone();
                let secret = secret.clone();
                let worker = self.workers.spawn(async move {
                    let secret = match secret {
                        Ok(s) => s,
                        Err(e) => return (seq, Err(e)),
                    };
                    let result = crate::webhooks::post_signed(
                        &cfg,
                        &targets,
                        &url,
                        Some(&secret),
                        body,
                        &[],
                        &mut None,
                    )
                    .await
                    .map_err(|e| e.message);
                    (seq, result)
                });
                self.running.insert(worker.id(), seq);
            }
        }
        // Commit acknowledgements, a changed `last_error` and the failing announcement, at
        // most about once per second.
        if self
            .last_proposal
            .is_some_and(|at| at.elapsed() < ACK_EVERY)
        {
            return Ok(());
        }
        let wanted = self.wanted_error();
        // `last_error` changes only on this term's attempts: one has failed, or every batch
        // that failed has been delivered since.
        let attempted = !self.retry.is_empty() || !self.acked.is_empty();
        let set_error = attempted && wanted != w.last_error;
        let failing = if self.acked.is_empty() && w.failing_since.is_none() {
            outbox.first().and_then(|oldest| {
                let since = w.last_ack_at.unwrap_or(0).max(oldest.sealed_at);
                let after =
                    i64::try_from(ctx.cfg.usage_failing_after.as_millis()).unwrap_or(i64::MAX);
                let waiting = outbox.iter().any(|e| self.retry.contains_key(&e.seq));
                (waiting && now_ms().saturating_sub(since) >= after).then(|| UsageFailing {
                    batch: oldest.id.clone(),
                    since,
                    error: wanted.clone().unwrap_or_default(),
                })
            })
        } else {
            None
        };
        if self.acked.is_empty() && !set_error && failing.is_none() {
            return Ok(());
        }
        let seqs = std::mem::take(&mut self.acked);
        self.last_proposal = Some(Instant::now());
        let cmd = Command::AckUsage {
            seqs: seqs.clone(),
            set_error,
            last_error: wanted,
            failing,
        };
        match ctx.propose(cmd).await {
            Ok(Ok(_)) => Ok(()),
            Ok(Err(e)) => {
                tracing::warn!(error = %e, "usage acknowledgement rejected");
                Ok(())
            }
            Err(e) => {
                // Not committed: acknowledged again with the next proposal.
                self.acked.extend(seqs);
                Err(e)
            }
        }
    }
}
