//! Owner: P2a. Validation and normalization of `Connection` (v2.md §7.2; plan
//! `connections.md`).
//!
//! Order in which failures are reported: `source`, `target` (format, then equal to
//! `source`), `name`. Both apps existing is checked at commit by the state machine.

use super::{bad, dns_label};
use crate::error::Result;
use crate::v2::wire::{self, Protocol};
use serde_json::{Map, Value};

/// Checks every state-independent rule of `spec`.
pub fn validate(spec: &wire::Connection) -> Result<()> {
    normalized(spec).map(|_| ())
}

/// The canonical declaration: `{"source", "target", "protocol", "bidirectional", "name"}`
/// with defaults filled. The connection's ID is `wire::Connection::id`.
pub fn normalized(spec: &wire::Connection) -> Result<Value> {
    dns_label("source", &spec.source, "source app id")?;
    dns_label("target", &spec.target, "target app id")?;
    if spec.source == spec.target {
        return Err(bad(
            "target",
            "must differ from source (a connection joins two different apps)",
        ));
    }
    if let Some(n) = &spec.name {
        dns_label("name", n, "connection name")?;
    }
    let mut m = Map::new();
    m.insert("source".into(), Value::String(spec.source.clone()));
    m.insert("target".into(), Value::String(spec.target.clone()));
    m.insert(
        "protocol".into(),
        Value::String(
            match spec.protocol {
                Protocol::Tcp => "tcp",
                Protocol::Udp => "udp",
            }
            .into(),
        ),
    );
    m.insert("bidirectional".into(), Value::Bool(spec.bidirectional));
    m.insert(
        "name".into(),
        spec.name.clone().map_or(Value::Null, Value::String),
    );
    Ok(Value::Object(m))
}
