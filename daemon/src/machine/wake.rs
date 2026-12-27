//! Requests from the ingress share a single wake call per app. The ingress itself
//! waits for the ready pod to appear in the route table before forwarding a request.

use super::MachineContext;
use crate::types::*;
use std::collections::HashMap;
use std::sync::{Arc, Mutex};
use std::time::Duration;
use tokio::sync::watch;

/// Timeout for a wake request to the controllers.
pub const WAKE_WAIT: Duration = Duration::from_secs(30);

/// The outcome of one peer call, shared by every request that joined it.
type CallResult = Option<std::result::Result<WakeResult, String>>;

/// The last loaded routes are shared with reachability and activity reporting.
#[derive(Clone)]
pub struct Wake(Arc<Inner>);

struct Inner {
    loaded: Mutex<Arc<Vec<ResolvedRoute>>>,
    /// App -> the peer call in flight for it.
    calls: Mutex<HashMap<(String, Option<PrivateWake>), watch::Receiver<CallResult>>>,
}

impl Default for Wake {
    fn default() -> Self {
        Wake(Arc::new(Inner {
            loaded: Mutex::default(),
            calls: Mutex::new(HashMap::new()),
        }))
    }
}

impl Wake {
    /// Called after each successful `Proxy::load` with the routes it loaded.
    pub(crate) fn loaded(&self, routes: Vec<ResolvedRoute>) {
        *self.0.loaded.lock().unwrap_or_else(|e| e.into_inner()) = Arc::new(routes);
    }

    pub(crate) fn routes(&self) -> Arc<Vec<ResolvedRoute>> {
        self.0
            .loaded
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .clone()
    }

    /// (1.2.6) What a controller decides for `app`; `None` when none answered.
    pub async fn ask(&self, ctx: &MachineContext, app: &str) -> Option<WakeResult> {
        self.request(ctx, app, None).await
    }

    pub(super) async fn request(
        &self,
        ctx: &MachineContext,
        app: &str,
        private: Option<PrivateWake>,
    ) -> Option<WakeResult> {
        let answer = tokio::time::timeout(WAKE_WAIT, self.call(ctx, app, private)).await;
        match answer {
            Ok(Ok(result)) => {
                tracing::info!(app, ?result, "wake call");
                Some(result)
            }
            Ok(Err(e)) => {
                tracing::warn!(app, error = %e, "wake call: no voter started the app");
                None
            }
            Err(_) => None,
        }
    }

    /// The answer of a voter to `WakeApp` for `app`: joins the call in flight for the app, or
    /// makes one.
    async fn call(
        &self,
        ctx: &MachineContext,
        app: &str,
        private: Option<PrivateWake>,
    ) -> std::result::Result<WakeResult, String> {
        let key = (app.to_owned(), private);
        let mut rx = {
            let mut calls = self.0.calls.lock().unwrap_or_else(|e| e.into_inner());
            match calls.get(&key) {
                Some(rx) => rx.clone(),
                None => {
                    let (tx, rx) = watch::channel(None);
                    calls.insert(key.clone(), rx.clone());
                    let (me, ctx) = (self.clone(), ctx.clone());
                    tokio::spawn(async move {
                        let result = ask(&ctx, &key.0, key.1.as_ref()).await;
                        tx.send_replace(Some(result));
                        me.0.calls
                            .lock()
                            .unwrap_or_else(|e| e.into_inner())
                            .remove(&key);
                    });
                    rx
                }
            }
        };
        match rx.wait_for(Option::is_some).await {
            Ok(result) => result
                .clone()
                .unwrap_or_else(|| Err("no answer".to_string())),
            Err(_) => Err("the wake call ended without an answer".to_string()),
        }
    }
}

/// `POST /peer/v1/wake` to the voters in turn, until one answers.
async fn ask(
    ctx: &MachineContext,
    app: &str,
    private: Option<&PrivateWake>,
) -> std::result::Result<WakeResult, String> {
    let mut body = serde_json::json!({ "app": app });
    if let Some(source) = private {
        body["private"] = serde_json::json!(source);
    }
    let mut last = "no voter is known".to_string();
    for addr in super::voters(ctx) {
        let client = super::peer_client(ctx, addr);
        let call =
            client.request::<WakeResult>("POST", crate::api::peer::WAKE_PATH, Some(&body), &[]);
        match tokio::time::timeout(ctx.cfg.propose_timeout, call).await {
            Ok(Ok(result)) => return Ok(result),
            Ok(Err(e)) => last = format!("voter {addr}: {e}"),
            Err(_) => last = format!("voter {addr} did not answer in time"),
        }
    }
    Err(last)
}
