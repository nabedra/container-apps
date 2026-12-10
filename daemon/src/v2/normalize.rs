//! Owner: P2a (app deploy core). Normalized desired specs and their hashes (v2.md §8),
//! computed on the API node before proposal (change-map 2.4).
//!
//! Each function validates its declaration (every state-independent rule of v2.md §7 and the
//! plan; `v2::validate` documents the order in which failures are reported) and returns the
//! canonical declaration: what the daemon stores and returns from get, list and history. Two
//! declarations §8 calls the same give byte-identical [`canonical_bytes`] and the same
//! `hash`; declarations that differ in any effective field do not.
//!
//! What normalization does (v2.md §8): every default filled (the default Autoscale rule and
//! a custom rule's `aggregation`/`source`/`max_age` stored explicitly); sizes in bytes and
//! durations in ms (spec strings such as `"512Mi"` or `"5m"` are decoded by `wire`); CPU
//! rounded to whole millicores and written as the nearest double of `milli / 1000`; image
//! references normalized (`validate::normalize_image`); `env`, `labels`, `volumes` and
//! `match` sorted by key, `routes` by `(domain, path)`, `handlers` by `event`, Autoscale
//! `rules` by their canonical JSON, webhook `events` sorted; `command` and price `rules`
//! keep their order; a cron interval written in its largest exact unit and a cron
//! expression single-spaced; prices without leading or trailing zeros. Nothing in it is
//! runtime state.

use crate::error::Error;
use crate::v2::validate;
use crate::v2::wire;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::fmt;

/// A validated, canonical declaration.
#[derive(Clone, PartialEq, Eq)]
pub struct Normalized {
    /// The canonical normalized declaration: what the daemon stores and returns from
    /// get/list/history (the §7 JSON with defaults filled).
    pub declared: Value,
    /// SHA-256 over [`canonical_bytes`] of `declared`.
    pub hash: [u8; 32],
    /// The distinct (normalized) image strings the declaration names, sorted: the app's
    /// `pod_spec.image` and every handler's, or a cron's. Empty for other kinds.
    pub images: Vec<String>,
    /// Where each entry of a list this normalization sorted came from in the request.
    pub order: RequestOrder,
}

/// The request's own position of every entry of an app's lists that normalization sorts
/// (`handlers` by event, `routes` by `(domain, path)`): entry `n` of the normalized list is
/// entry `handlers[n]` (or `routes[n]`) of the request. An error found after normalization
/// (in the state machine: a missing secret, a route owned by another app, a handler that
/// does not fit) names the request's index through [`RequestOrder::path`] (v2.md §5: paths
/// index the request body). Empty lists mean "as normalized" (a rollback has no request).
/// The other lists normalization sorts (Autoscale `rules`, webhook `events`) are never named
/// by an error found after normalization; maps (`env`, `labels`, `volumes`) are named by key.
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct RequestOrder {
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub handlers: Vec<usize>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub routes: Vec<usize>,
}

impl RequestOrder {
    /// The request's index of normalized handler `n`.
    pub fn handler(&self, n: usize) -> usize {
        self.handlers.get(n).copied().unwrap_or(n)
    }

    /// The request's index of normalized route `n`.
    pub fn route(&self, n: usize) -> usize {
        self.routes.get(n).copied().unwrap_or(n)
    }

    /// A §5 path relative to the app (`handlers[1].pod_spec.cpu`, `routes[0]`) that indexes
    /// the normalized lists, rewritten to index the request's. Other paths are returned as
    /// they are.
    pub fn path(&self, path: &str) -> String {
        for (list, map) in [("handlers[", &self.handlers), ("routes[", &self.routes)] {
            let Some(rest) = path.strip_prefix(list) else {
                continue;
            };
            let Some((n, tail)) = rest.split_once(']') else {
                return path.to_string();
            };
            let Ok(n) = n.parse::<usize>() else {
                return path.to_string();
            };
            let i = map.get(n).copied().unwrap_or(n);
            return format!("{list}{i}]{tail}");
        }
        path.to_string()
    }
}

/// `declared` may hold plain env values, which can be sensitive: never printed.
impl fmt::Debug for Normalized {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Normalized")
            .field("hash", &hex::encode(self.hash))
            .field("images", &self.images)
            .finish_non_exhaustive()
    }
}

impl Normalized {
    fn new(declared: Value) -> Self {
        Self::ordered(declared, RequestOrder::default())
    }

    fn ordered(declared: Value, order: RequestOrder) -> Self {
        let digest = ring::digest::digest(&ring::digest::SHA256, &canonical_bytes(&declared));
        let mut hash = [0u8; 32];
        hash.copy_from_slice(digest.as_ref());
        let mut images: Vec<String> = Vec::new();
        let mut take = |pod: Option<&Value>| {
            if let Some(i) = pod.and_then(|p| p.get("image")).and_then(Value::as_str) {
                images.push(i.to_string());
            }
        };
        take(declared.get("pod_spec"));
        for h in declared
            .get("handlers")
            .and_then(Value::as_array)
            .into_iter()
            .flatten()
        {
            take(h.get("pod_spec"));
        }
        images.sort();
        images.dedup();
        Normalized {
            declared,
            hash,
            images,
            order,
        }
    }
}

/// Validates and normalizes an `App` (v2.md §7.1), with the request's order of the lists it
/// sorts.
pub fn app(spec: &wire::App) -> Result<Normalized, Error> {
    validate::app::normalized_ordered(spec).map(|(v, order)| Normalized::ordered(v, order))
}

/// Validates and normalizes a `Cron` (v2.md §7.3).
pub fn cron(spec: &wire::Cron) -> Result<Normalized, Error> {
    validate::cron::normalized(spec).map(Normalized::new)
}

/// Validates and normalizes a `Connection` (v2.md §7.2).
pub fn connection(spec: &wire::Connection) -> Result<Normalized, Error> {
    validate::connection::normalized(spec).map(Normalized::new)
}

/// Validates and normalizes a `Webhook` (v2.md §7.4).
pub fn webhook(spec: &wire::Webhook) -> Result<Normalized, Error> {
    validate::webhook::normalized(spec).map(Normalized::new)
}

/// Validates and normalizes a `PriceSheet` (v2.md §7.5).
pub fn prices(spec: &wire::PriceSheet) -> Result<Normalized, Error> {
    validate::prices::normalized(spec).map(Normalized::new)
}

/// The one canonical JSON encoding (v2.md §8.7): object keys sorted by their UTF-8 bytes, no
/// insignificant whitespace, strings escaped as `serde_json` escapes them, numbers as
/// `serde_json` prints them. Independent of `serde_json`'s map ordering features.
pub fn canonical_bytes(value: &Value) -> Vec<u8> {
    let mut out = Vec::new();
    write(&mut out, value);
    out
}

fn write(out: &mut Vec<u8>, v: &Value) {
    match v {
        Value::Null => out.extend_from_slice(b"null"),
        Value::Bool(true) => out.extend_from_slice(b"true"),
        Value::Bool(false) => out.extend_from_slice(b"false"),
        Value::Number(n) => out.extend_from_slice(n.to_string().as_bytes()),
        Value::String(s) => string(out, s),
        Value::Array(items) => {
            out.push(b'[');
            for (i, item) in items.iter().enumerate() {
                if i > 0 {
                    out.push(b',');
                }
                write(out, item);
            }
            out.push(b']');
        }
        Value::Object(m) => {
            let mut entries: Vec<(&String, &Value)> = m.iter().collect();
            entries.sort_by(|a, b| a.0.as_bytes().cmp(b.0.as_bytes()));
            out.push(b'{');
            for (i, (k, child)) in entries.into_iter().enumerate() {
                if i > 0 {
                    out.push(b',');
                }
                string(out, k);
                out.push(b':');
                write(out, child);
            }
            out.push(b'}');
        }
    }
}

fn string(out: &mut Vec<u8>, s: &str) {
    // Writing a `str` into a `Vec` cannot fail.
    let _ = serde_json::to_writer(&mut *out, s);
}
