//! Owner: P2 (app deploy core). Normalized desired specs and their hashes (v2.md §8),
//! computed on the API node before proposal (change-map 2.4).
//!
//! PLACEHOLDER (P2b, deploy core). The real normalization is written by another package
//! (P2a) against the interface pinned below; the orchestrator replaces this whole file when
//! the branches merge. Nothing here validates, fills §8 image defaults or sorts lists: it
//! only serializes the parsed spec (serde already filled the §7 defaults), sorts object keys
//! and hashes the canonical bytes. No deploy-core logic lives in this file.

use crate::error::Error;
use crate::v2::wire;
use serde_json::Value;

/// A normalized declaration: the §7 `to_dict()` form with every default filled, its hash, and
/// the distinct image strings it names (pod spec and handlers), in the form the deploy pins.
pub struct Normalized {
    pub declared: Value,
    pub hash: [u8; 32],
    pub images: Vec<String>,
}

/// Validates every state-independent rule of §7.1, then normalizes (PLACEHOLDER: no
/// validation).
pub fn app(spec: &wire::App) -> Result<Normalized, Error> {
    let declared = serde_json::to_value(spec).map_err(Error::internal)?;
    let declared: Value = serde_json::from_slice(&canonical_bytes(&declared))
        .map_err(|e| Error::internal(format!("canonical JSON: {e}")))?;
    let digest = ring::digest::digest(&ring::digest::SHA256, &canonical_bytes(&declared));
    let mut hash = [0u8; 32];
    hash.copy_from_slice(digest.as_ref());
    let mut images = Vec::new();
    if let Some(p) = &spec.pod_spec {
        images.push(p.image.clone());
    }
    for h in &spec.handlers {
        images.push(h.pod_spec.image.clone());
    }
    images.sort();
    images.dedup();
    Ok(Normalized {
        declared,
        hash,
        images,
    })
}

/// Canonical JSON: object keys sorted, no whitespace.
pub fn canonical_bytes(value: &Value) -> Vec<u8> {
    fn sorted(v: &Value) -> Value {
        match v {
            Value::Object(m) => {
                let mut keys: Vec<&String> = m.keys().collect();
                keys.sort();
                let mut out = serde_json::Map::new();
                for k in keys {
                    out.insert(k.clone(), sorted(&m[k]));
                }
                Value::Object(out)
            }
            Value::Array(a) => Value::Array(a.iter().map(sorted).collect()),
            other => other.clone(),
        }
    }
    serde_json::to_vec(&sorted(value)).unwrap_or_default()
}
