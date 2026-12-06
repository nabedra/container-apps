//! Owner: F. Plan: Protocol rules ("Events and webhooks"), Contracts (`GET /v1/events`),
//! SDK reference (events), Tests T6.
//!
//! Cluster events are committed (`AppendEvent`) and read from `state.db`; daemon events
//! (`daemon.*`) live in `local.db`. [`EventLog`] is the one handle for both. The leader's
//! [`HousekeepingTask`] proposes `TrimEvents` (never past the lowest webhook cursor) and
//! `ExpireIdempotency`.

use crate::Result;
use crate::types::*;

/// The command that appends a cluster event (for proposers and leader tasks).
pub fn event(event_type: &str, data: serde_json::Value) -> Command {
    Command::AppendEvent {
        event_type: event_type.to_string(),
        data,
    }
}

/// Append, read and stream events. Cheap to clone.
#[derive(Clone)]
pub struct EventLog {
    pub raft: Option<crate::raft::RaftHandle>,
    pub state: Option<crate::state::StateReader>,
    pub local: crate::local::LocalHandle,
}

impl EventLog {
    /// Commits a cluster event through Raft.
    pub async fn append(&self, event_type: &str, data: serde_json::Value) -> Result<u64> {
        todo!("F")
    }
    /// Records a daemon-scope event in `local.db`.
    pub fn append_local(&self, event_type: &str, data: serde_json::Value) -> Result<u64> {
        todo!("F")
    }
    /// Events after `cursor` (`not_found` if the cursor is older than the kept log).
    pub fn list(&self, cursor: u64, types: &[String], limit: u32) -> Result<Vec<Event>> {
        todo!("F")
    }
    /// Stream from `cursor`, waiting on `state.changes()` for more.
    pub fn watch(
        &self,
        cursor: u64,
        types: Vec<String>,
    ) -> tokio::sync::mpsc::Receiver<Result<Event>> {
        todo!("F")
    }
}

/// Leader task: `TrimEvents` and `ExpireIdempotency` every `housekeeping_interval`.
pub struct HousekeepingTask;
