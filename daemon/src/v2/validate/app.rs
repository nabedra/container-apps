//! Owner: P2. Validation of `App` (v2.md §7.1).
//!
//! PLACEHOLDER (P2b, deploy core). The real file is written by another package (P2a); the
//! orchestrator replaces this whole file when the branches merge. The deploy core calls
//! only the two functions below:
//!
//! - [`secret_refs`]: the secrets a normalized declaration references, with the §5 path of
//!   each reference, in document order (the apply checks that they exist at commit);
//! - [`changes`]: the classification of the change between two normalized app declarations
//!   into the `Change` records of v2.md §10.1.
//!
//! The bodies here are the simplest that work: one `app` change with a top-level diff.

use crate::v2::wire::{self, Change, ChangeAction, DiffEntry, EnvValue};
use serde_json::Value;
use std::collections::BTreeMap;

/// `(path, secret name)` of every `{"secret": name}` env value: `pod_spec.env["X"]`, then
/// `handlers[i].pod_spec.env["X"]`.
pub fn secret_refs(app: &wire::App) -> Vec<(String, String)> {
    let mut out = Vec::new();
    let mut env = |prefix: &str, spec: &wire::PodSpec| {
        for (name, value) in &spec.env {
            if let EnvValue::Secret(r) = value {
                let key = serde_json::to_string(name).unwrap_or_default();
                out.push((format!("{prefix}pod_spec.env[{key}]"), r.secret.clone()));
            }
        }
    };
    if let Some(p) = &app.pod_spec {
        env("", p);
    }
    for (i, h) in app.handlers.iter().enumerate() {
        env(&format!("handlers[{i}]."), &h.pod_spec);
    }
    out
}

/// The `Change` records of a deploy of app `app_id` from `before` (absent: create) to
/// `after`, both normalized declarations, with the plain image -> pinned reference maps.
/// `requires_rollout` is a best guess the deploy core overwrites on the `app` record with
/// what the commit actually did.
pub fn changes(
    app_id: &str,
    before: Option<(&Value, &BTreeMap<String, String>)>,
    after: (&Value, &BTreeMap<String, String>),
) -> Vec<Change> {
    let empty = serde_json::Map::new();
    let (b, b_images) = match before {
        Some((v, i)) => (v.as_object().unwrap_or(&empty), Some(i)),
        None => (&empty, None),
    };
    let a = after.0.as_object().unwrap_or(&empty);
    let mut diff = BTreeMap::new();
    let mut keys: Vec<&String> = b.keys().chain(a.keys()).collect();
    keys.sort();
    keys.dedup();
    for k in keys {
        let (old, new) = (b.get(k), a.get(k));
        if old != new {
            diff.insert(
                k.clone(),
                DiffEntry {
                    before: old.map(redact).unwrap_or(Value::Null),
                    after: new.map(redact).unwrap_or(Value::Null),
                },
            );
        }
    }
    for (image, pinned) in after.1 {
        let old = b_images.and_then(|m| m.get(image));
        if old != Some(pinned) {
            let key = serde_json::to_string(image).unwrap_or_default();
            diff.insert(
                format!("resolved_images[{key}]"),
                DiffEntry {
                    before: old.map(|s| Value::String(s.clone())).unwrap_or(Value::Null),
                    after: Value::String(pinned.clone()),
                },
            );
        }
    }
    if before.is_some() && diff.is_empty() {
        return Vec::new();
    }
    vec![Change {
        action: if before.is_some() {
            ChangeAction::Update
        } else {
            ChangeAction::Create
        },
        kind: "app".into(),
        resource_id: app_id.to_string(),
        requires_rollout: true,
        diff,
    }]
}

/// Plain env values as `sha256:<12 hex>` (v2.md §10.1); everything else as is.
fn redact(v: &Value) -> Value {
    fn walk(v: &Value, in_env: bool) -> Value {
        match v {
            Value::Object(m) => Value::Object(
                m.iter()
                    .map(|(k, x)| {
                        let x = if in_env {
                            match x {
                                Value::String(s) => {
                                    let d =
                                        ring::digest::digest(&ring::digest::SHA256, s.as_bytes());
                                    Value::String(format!("sha256:{}", &hex::encode(d)[..12]))
                                }
                                other => other.clone(),
                            }
                        } else {
                            walk(x, k == "env")
                        };
                        (k.clone(), x)
                    })
                    .collect(),
            ),
            Value::Array(a) => Value::Array(a.iter().map(|x| walk(x, false)).collect()),
            other => other.clone(),
        }
    }
    walk(v, false)
}
