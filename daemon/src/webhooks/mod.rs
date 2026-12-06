//! Owner: F. Plan: Protocol rules ("Events and webhooks"), Scope (should-ship: cluster
//! webhooks), Tests T6 (signed, retried with backoff, at least once across a leader kill).
//!
//! Cluster webhooks: one committed cursor each (`AckWebhook`), delivered by the leader's
//! [`DeliveryTask`]. Daemon webhooks: cursor in `local.db`, delivered by their own daemon.
//! Requests are signed `X-NCA-Signature: t=<ts>,v1=<hex HMAC-SHA256(secret, "<ts>.<body>")>`
//! with `ring::hmac`. HTTPS through `tokio-rustls` with the native roots.

use crate::Result;
use crate::types::*;

/// The signature header value.
pub fn sign(secret: &[u8], ts: Millis, body: &[u8]) -> String {
    todo!("F")
}

/// One delivery attempt: POSTs `events` (JSON array) to `url`. Returns the HTTP status.
pub async fn deliver(
    url: &str,
    secret: Option<&[u8]>,
    events: &[Event],
    timeout: std::time::Duration,
) -> Result<u16> {
    todo!("F")
}

/// Leader task delivering cluster webhooks.
pub struct DeliveryTask;

/// Daemon-scope delivery loop (every daemon).
pub async fn run_daemon_webhooks(
    local: crate::local::LocalHandle,
    cfg: std::sync::Arc<crate::NodeConfig>,
    shutdown: tokio::sync::watch::Receiver<bool>,
) {
    todo!("F")
}
