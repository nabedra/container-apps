//! (1.2.3) The cluster's `UsageWebhook` (one per cluster). It is declared through
//! `POST /v3/deploy` (kind `usage_webhook`); this file reads, removes and tests it. The
//! removal is a `RemoveDecl` committed in apply (`state/decl_usage_webhook.rs`), which also
//! discards the undelivered batches.

use super::deploy::{propose, read_barrier};
use super::{Req, voter};
use crate::api::http::{self, ApiResult};
use crate::error::Error;
use crate::types::*;
use crate::v2::wire;
use axum::http::Uri;

const ID: &str = "usage_webhook";

fn not_deployed() -> Error {
    Error::not_found("no usage webhook is deployed")
}

/// `GET /v3/usage-webhook`: the declaration, `undelivered`, `oldest_undelivered`,
/// `last_error` and `version`.
pub async fn get(r: Req) -> ApiResult {
    read_barrier(&r).await?;
    let (_, state) = voter(&r.ctx)?;
    let status = state.usage_webhook_status()?.ok_or_else(not_deployed)?;
    http::ok(&status)
}

/// `DELETE /v3/usage-webhook`.
pub async fn remove(uri: Uri, r: Req) -> ApiResult {
    let cmd = Command::RemoveDecl {
        kind: DeclKind::UsageWebhook,
        id: ID.into(),
        expected_revision: http::if_match(&r.headers)?,
    };
    http::ok(&propose(&r, &uri, cmd).await?)
}

/// `POST /v3/usage-webhook:test`: one signed batch with no records (`split` null, id
/// `<cluster_id>.test.<unix ms>`) to the URL; `ok` iff the receiver answers 2xx within the
/// timeout. Not committed and not in the outbox.
pub async fn test(r: Req) -> ApiResult {
    if !r.body.iter().all(u8::is_ascii_whitespace) {
        let _: wire::Empty = r.json()?;
    }
    read_barrier(&r).await?;
    let (cluster, state) = voter(&r.ctx)?;
    let w = state.usage_webhook()?.ok_or_else(not_deployed)?;
    let stored = state
        .secret(&w.secret)?
        .ok_or_else(|| Error::unavailable("the usage webhook's signing secret is missing"))?;
    let secret = cluster
        .identity
        .keys
        .vault_key()?
        .open(&stored.ciphertext)?;
    let body = crate::usage::seal::test_body(&cluster.identity.cluster.to_string(), now_ms());
    let targets = crate::webhooks::target::policy(&r.ctx.cfg, state)?;
    let result = crate::webhooks::post_signed(
        &r.ctx.cfg,
        &targets,
        &w.url,
        Some(&secret),
        body,
        &[],
        &mut None,
    )
    .await;
    drop(secret);
    let check = match result {
        Ok(status) if (200..300).contains(&status) => wire::CheckResult {
            ok: true,
            message: Some(format!("receiver answered {status}")),
        },
        Ok(status) if (300..400).contains(&status) => wire::CheckResult {
            ok: false,
            message: Some(format!(
                "receiver answered {status} (redirects are not followed)"
            )),
        },
        Ok(status) => wire::CheckResult {
            ok: false,
            message: Some(format!("receiver answered {status}")),
        },
        Err(e) => wire::CheckResult {
            ok: false,
            message: Some(e.message),
        },
    };
    http::ok(&check)
}
