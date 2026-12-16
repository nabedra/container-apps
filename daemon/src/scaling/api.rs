//! Owner: P9. The metrics routes of v2.md §11 (called from the named functions in
//! `api/v2/{apps_read,apps_write,machines}.rs`): `GET /v2/apps/{id}/metrics`,
//! `POST /v2/apps/{id}/metrics`, `GET /v2/cluster/metrics`, `GET /v2/machines/{id}/metrics`.
//!
//! Reads answer from this voter's memory ([`super::Metrics`]): usage is the sum of the
//! latest fresh (60 s) samples of the pods counted, `null` when none has one; `custom` is the
//! latest value per name (app metrics only). `timestamp` is the time of the newest sample the
//! reading contains (usage or custom value), the time of the read when it contains none. A
//! push is a repeatable write that never touches the Raft log: the receiving voter keeps it
//! and hands it to every other voter. A push keeps no idempotency receipt (v2.md §6.1): its
//! `Idempotency-Key` is accepted and ignored.

use crate::api::http::{self, ApiResult};
use crate::api::v2::{Req, voter};
use crate::error::Error;
use crate::types::*;
use crate::v2::wire;
use std::collections::BTreeSet;

/// How long a push waits for the other voters to hold it before answering (as 1.0.0).
const SHARE_WAIT: std::time::Duration = std::time::Duration::from_secs(2);
/// A pushed timestamp may be at most this far ahead of the receiving voter's clock.
const MAX_FUTURE_MS: Millis = 60_000;

/// The path segment after `collection` (`/v2/apps/{id}/metrics` -> `{id}`).
fn segment_after<'a>(path: &'a str, collection: &str) -> crate::Result<&'a str> {
    let mut it = path.split('/');
    it.by_ref().find(|s| *s == collection);
    it.next()
        .filter(|s| !s.is_empty())
        .ok_or_else(|| Error::invalid(format!("this route names no {collection} item")))
}

/// `^[A-Za-z_][A-Za-z0-9_:]{0,127}$` (v2.md §11.2).
fn metric_name_ok(s: &str) -> bool {
    let b = s.as_bytes();
    !b.is_empty()
        && b.len() <= 128
        && (b[0].is_ascii_alphabetic() || b[0] == b'_')
        && b.iter()
            .all(|c| c.is_ascii_alphanumeric() || matches!(*c, b'_' | b':'))
}

/// The active pod allocations of an app (not cron or handler run attempts).
fn app_pods(all: Vec<AllocationRecord>) -> Vec<AllocationRecord> {
    all.into_iter()
        .filter(|a| a.state == AllocationState::Active && !a.instance.pod.contains('.'))
        .collect()
}

async fn blocking<T: Send + 'static>(
    f: impl FnOnce() -> crate::Result<T> + Send + 'static,
) -> crate::Result<T> {
    crate::probe::blocking(f).await.map_err(Error::internal)?
}

fn lock(r: &Req) -> crate::Result<std::sync::MutexGuard<'_, super::Metrics>> {
    r.ctx
        .metrics
        .lock()
        .map_err(|_| Error::internal("metrics lock poisoned"))
}

/// `GET /v2/apps/{app_id}/metrics`: usage summed over the app's pods; `custom` = the latest
/// value per name (app-wide pushes and the samples of its current pods).
pub async fn app_metrics(r: Req) -> ApiResult {
    let (_, state) = voter(&r.ctx)?;
    let id = segment_after(&r.path, "apps")?.to_string();
    let reader = state.clone();
    let app = id.clone();
    let (decl, allocations) = blocking(move || {
        Ok((
            reader.app_decl(&app)?.is_some(),
            reader.allocations_of_app(&app)?,
        ))
    })
    .await?;
    if !decl {
        return Err(Error::not_found(format!("app {id:?} not found")).into());
    }
    let pods = app_pods(allocations);
    let ids: BTreeSet<String> = pods.iter().map(super::pod_id).collect();
    let now = now_ms();
    let m = lock(&r)?;
    let (cpu_usage, memory_usage, usage_at) = m.usage_sum(&pods, now);
    let (custom, custom_at) = m.latest_custom(&id, &ids);
    drop(m);
    http::ok(&wire::Metrics {
        timestamp: usage_at.max(custom_at).unwrap_or(now),
        cpu_usage,
        memory_usage,
        custom,
    })
}

/// `POST /v2/apps/{app_id}/metrics` (`apps.metrics_push`): one custom sample, app-wide or for
/// one pod of the app, at `timestamp` (default: now). The newest sample per (app, name, pod)
/// wins; one with the same timestamp replaces it.
///
/// Idempotency (decision, v2.md §6.1 and §11.2): a push is latest-value-wins, so repeating it
/// leaves the same state and needs no receipt. The handler never reads `Idempotency-Key`: a
/// key is accepted and ignored, a retry with the same key is applied again (harmlessly), and
/// the same key with another body is applied too, never `409 conflict`. Keeping receipts
/// would put every push into the replicated state machine, which pushes deliberately avoid.
pub async fn push(r: Req) -> ApiResult {
    let (cluster, state) = voter(&r.ctx)?;
    let id = segment_after(&r.path, "apps")?.to_string();
    let body: wire::MetricsPush = r.json()?;
    if !metric_name_ok(&body.name) {
        return Err(Error::invalid_at(
            "name",
            format!(
                "metric name {:?} is invalid: 1-128 letters, digits, '_' and ':', not starting \
                 with a digit",
                body.name
            ),
        )
        .into());
    }
    if !body.value.is_finite() {
        return Err(Error::invalid_at("value", "must be a finite number").into());
    }
    let now = now_ms();
    let at = match body.timestamp {
        None => now,
        Some(t) if t < 0 => {
            return Err(Error::invalid_at("timestamp", "must be Unix milliseconds").into());
        }
        Some(t) if t > now.saturating_add(MAX_FUTURE_MS) => {
            return Err(Error::invalid_at(
                "timestamp",
                "is more than 60 s ahead of the cluster's clock",
            )
            .into());
        }
        Some(t) => t,
    };
    let reader = state.clone();
    let app = id.clone();
    let (decl, allocations) = blocking(move || {
        Ok((
            reader.app_decl(&app)?.is_some(),
            reader.allocations_of_app(&app)?,
        ))
    })
    .await?;
    if !decl {
        return Err(Error::not_found(format!("app {id:?} not found")).into());
    }
    let key = match &body.pod_id {
        None => super::MAIN_POD.to_string(),
        Some(pod) => {
            if !app_pods(allocations)
                .iter()
                .any(|a| super::pod_id(a) == *pod)
            {
                return Err(Error::invalid_at(
                    "pod_id",
                    format!("{pod:?} is not a pod of app {id:?}"),
                )
                .into());
            }
            pod.clone()
        }
    };
    let raft = cluster
        .raft
        .as_ref()
        .ok_or_else(|| Error::unavailable("this machine is not a voter"))?
        .clone();
    if raft.leader().is_none() {
        return Err(Error::unavailable("no leader").into());
    }
    let metric = super::CustomMetric {
        app: id,
        pod: key,
        name: body.name,
        value: body.value,
        at,
    };
    // No receipt, no fingerprint check: the `Idempotency-Key` of a push is ignored (above).
    lock(&r)?.record_custom(metric.clone());
    // Every voter holds every push, so the next leader's autoscaler has it (COR-127).
    let share = tokio::spawn(async move { raft.share_metric(&metric).await });
    let _ = tokio::time::timeout(SHARE_WAIT, share).await;
    http::ok(&serde_json::json!({}))
}

/// `GET /v2/cluster/metrics`: usage summed over every running pod (app pods and run
/// attempts); no custom metrics.
pub async fn cluster_metrics(r: Req) -> ApiResult {
    let (_, state) = voter(&r.ctx)?;
    let reader = state.clone();
    let allocations = blocking(move || reader.active_allocations()).await?;
    let now = now_ms();
    let (cpu_usage, memory_usage, at) = lock(&r)?.usage_sum(&allocations, now);
    http::ok(&wire::Metrics {
        timestamp: at.unwrap_or(now),
        cpu_usage,
        memory_usage,
        custom: Default::default(),
    })
}

/// `GET /v2/machines/{id}/metrics`: usage summed over the pods on the machine.
pub async fn machine_metrics(r: Req) -> ApiResult {
    let (_, state) = voter(&r.ctx)?;
    let raw = segment_after(&r.path, "machines")?;
    let id: MachineId = raw
        .parse()
        .map_err(|_| Error::not_found(format!("machine {raw:?} not found")))?;
    let reader = state.clone();
    let (machine, allocations) = blocking(move || {
        Ok((
            reader.machine(id)?.is_some(),
            reader.allocations_of_machine(id)?,
        ))
    })
    .await?;
    if !machine {
        return Err(Error::not_found(format!("machine {id} not found")).into());
    }
    let now = now_ms();
    let (cpu_usage, memory_usage, at) = lock(&r)?.usage_sum(&allocations, now);
    http::ok(&wire::Metrics {
        timestamp: at.unwrap_or(now),
        cpu_usage,
        memory_usage,
        custom: Default::default(),
    })
}
