//! Owner: P2a (app deploy core). Normalized desired specs and their hashes,
//! computed on the API node before proposal (change-map 2.4).
//!
//! Each function validates its declaration (all state-independent rules; `contract::validate` documents the order in which failures are reported) and returns the
//! canonical declaration: what the daemon stores and returns from get, list and history. Two
//! equivalent declarations give byte-identical [`canonical_bytes`] and the same
//! `hash`; declarations that differ in any effective field do not.
//!
//! What normalization does: every default filled (the default Autoscale rule and
//! a custom rule's `aggregation`/`source`/`max_age` stored explicitly); sizes in bytes and
//! durations in ms (spec strings such as `"512Mi"` or `"5m"` are decoded by `wire`); CPU
//! rounded to whole millicores and written as the nearest double of `milli / 1000`; image
//! references normalized (`validate::normalize_image`); `env`, `labels`, `volumes` and
//! `match` sorted by key, `routes` by `(domain, path)`, `handlers` by `event`, Autoscale
//! `rules` by their canonical JSON, webhook `events` sorted; `command` keeps its order; a
//! cron interval written in its largest exact unit and a cron expression single-spaced.
//! Nothing in it is runtime state.

use crate::contract::validate;
use crate::contract::wire;
use crate::error::Error;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::fmt;

/// A validated, canonical declaration.
#[derive(Clone, PartialEq, Eq)]
pub struct Normalized {
    /// The canonical normalized declaration: what the daemon stores and returns from
    /// get/list/history (the JSON with defaults filled).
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
/// does not fit) names the request's index through [`RequestOrder::path`] (paths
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

    /// A path relative to the app (`handlers[1].pod_spec.cpu`, `routes[0]`) that indexes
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

/// One segment of a path, ordered by where it comes in the request body: a field by its
/// place in its object in the declared field order (an unknown field after
/// the known ones, by name), a list entry by its index, a map entry by its key.
#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub enum PathSeg {
    Field(u8, String),
    Index(usize),
    Key(String),
}

/// The object a path segment is in, for the field order of [`document_position`].
#[derive(Clone, Copy)]
enum Obj {
    App,
    Pod,
    Scale,
    Metric,
    Route,
    Volume,
    Handler,
    Other,
}

/// The rank of field `name` in object `obj` (order) and the object it holds.
fn field_rank(obj: Obj, name: &str) -> (u8, Obj) {
    let fields: &[&str] = match obj {
        // `apps` is the batch root (`apps[i].`), whose entries are apps.
        Obj::App => &[
            "apps", "id", "pod_spec", "scale", "routes", "volumes", "labels", "handlers", "rollout",
        ],
        Obj::Pod => &[
            "image",
            "port",
            "cpu",
            "memory",
            "max_cpu",
            "max_memory",
            "env",
            "command",
            "health",
            "metrics_port",
        ],
        Obj::Scale => &[
            "min",
            "max",
            "rules",
            "scale_up_cooldown",
            "scale_down_cooldown",
        ],
        Obj::Metric => &["type", "name", "target", "aggregation", "source", "max_age"],
        Obj::Route => &["domain", "path", "https"],
        Obj::Volume => &["name", "type", "size", "retain"],
        Obj::Handler => &["event", "pod_spec", "timeout"],
        Obj::Other => &[],
    };
    let holds = match (obj, name) {
        (Obj::App, "apps") => Obj::App,
        (Obj::App | Obj::Handler, "pod_spec") => Obj::Pod,
        (Obj::App, "scale") => Obj::Scale,
        (Obj::App, "routes") => Obj::Route,
        (Obj::App, "volumes") => Obj::Volume,
        (Obj::App, "handlers") => Obj::Handler,
        (Obj::Scale, "rules") => Obj::Metric,
        _ => Obj::Other,
    };
    let rank = fields
        .iter()
        .position(|f| *f == name)
        .and_then(|p| u8::try_from(p).ok())
        .unwrap_or(u8::MAX);
    (rank, holds)
}

/// Where the path of an app declaration error (`handlers[1].pod_spec.env["S"]`, with
/// `apps[i].` in a batch) comes in the request body: of two errors the one whose position
/// is smaller comes first in document order. Fields follow declaration order,
/// list entries the request's index, map entries their key; a path comes before the paths
/// inside it.
pub fn document_position(path: &str) -> Vec<PathSeg> {
    let mut out = Vec::new();
    let mut obj = Obj::App;
    let mut rest = path;
    while !rest.is_empty() {
        if let Some(r) = rest.strip_prefix('.') {
            rest = r;
        } else if let Some(r) = rest.strip_prefix("[\"") {
            // A JSON string key: up to the first quote that is not escaped.
            let mut end = None;
            let mut escaped = false;
            for (i, ch) in r.char_indices() {
                match ch {
                    _ if escaped => escaped = false,
                    '\\' => escaped = true,
                    '"' => {
                        end = Some(i);
                        break;
                    }
                    _ => {}
                }
            }
            let Some(end) = end else {
                out.push(PathSeg::Key(r.to_string()));
                break;
            };
            let raw = &r[..end];
            let key = serde_json::from_str::<String>(&format!("\"{raw}\""))
                .unwrap_or_else(|_| raw.to_string());
            out.push(PathSeg::Key(key));
            let tail = &r[end + 1..];
            rest = tail.strip_prefix(']').unwrap_or(tail);
        } else if let Some(r) = rest.strip_prefix('[') {
            let (n, tail) = r.split_once(']').unwrap_or((r, ""));
            out.push(match n.parse::<usize>() {
                Ok(i) => PathSeg::Index(i),
                Err(_) => PathSeg::Key(n.to_string()),
            });
            rest = tail;
        } else {
            let end = rest.find(['.', '[']).unwrap_or(rest.len());
            let (name, tail) = rest.split_at(end);
            let (rank, holds) = field_rank(obj, name);
            out.push(PathSeg::Field(rank, name.to_string()));
            obj = holds;
            rest = tail;
        }
    }
    out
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
        let digest =
            aws_lc_rs::digest::digest(&aws_lc_rs::digest::SHA256, &canonical_bytes(&declared));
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

/// Validates and normalizes an `App`, with the request's order of the lists it
/// sorts.
pub fn app(spec: &wire::App) -> Result<Normalized, Error> {
    let (declared, order) = validate::app::normalized_ordered(spec)?;
    Ok(Normalized::ordered(declared, order))
}

/// (1.2.12) A declaration as the cluster has it: it was normalized when it was deployed.
pub fn stored(declared: Value) -> Normalized {
    Normalized::new(declared)
}

/// Validates and normalizes a `Cron`.
pub fn cron(spec: &wire::Cron) -> Result<Normalized, Error> {
    validate::cron::normalized(spec).map(Normalized::new)
}

/// Validates and normalizes a `Webhook`.
pub fn webhook(spec: &wire::Webhook) -> Result<Normalized, Error> {
    validate::webhook::normalized(spec).map(Normalized::new)
}

pub fn sandboxes(spec: &wire::Sandboxes) -> Result<Normalized, Error> {
    if let Some(domain) = &spec.domain
        && (domain.len() > 206
            || !domain.contains('.')
            || !domain.split('.').all(validate::is_dns_label)
            || domain.parse::<std::net::IpAddr>().is_ok())
    {
        return Err(Error::invalid_at(
            "domain",
            "supply the DNS domain for sandbox addresses without a wildcard",
        ));
    }
    if let Some(store) = &spec.store {
        let b = &store.bucket;
        if !(3..=63).contains(&b.len())
            || !b.split('.').all(validate::is_dns_label)
            || b.parse::<std::net::IpAddr>().is_ok()
        {
            return Err(Error::invalid_at(
                "store.bucket",
                "supply an S3 bucket name",
            ));
        }
    }
    Ok(Normalized::new(serde_json::to_value(spec)?))
}

/// Validates and normalizes a `MachineScale`: `max >= 1`, `min <= max`, both stored as
/// SQLite integers.
pub fn machine_scale(spec: &wire::MachineScale) -> Result<Normalized, Error> {
    let limit = i64::MAX as u64;
    if spec.max < 1 {
        return Err(Error::invalid_at("max", "must be at least 1"));
    }
    if spec.max > limit {
        return Err(Error::invalid_at("max", format!("must be at most {limit}")));
    }
    if spec.min > spec.max {
        return Err(Error::invalid_at("min", "must not exceed max"));
    }
    let mut spec = spec.clone();
    if !spec.zones.is_empty() {
        spec.zones.sort_unstable();
        if spec.zones.len() < 3
            || spec.zones.windows(2).any(|p| p[0] == p[1])
            || spec
                .zones
                .iter()
                .any(|z| z.is_empty() || z.chars().any(|ch| ch.is_whitespace() || ch.is_control()))
        {
            return Err(Error::invalid_at(
                "zones",
                "supply three or more distinct AWS availability zones",
            ));
        }
    }
    Ok(Normalized::new(serde_json::to_value(spec)?))
}

/// (1.2.3) Validates and normalizes a `UsageWebhook`: `url` under the `Webhook` URL rules,
/// `secret` a secret name, `every` 10 s to 1 h in milliseconds, `split_by` a label key or
/// `null`. The secret existing is checked at commit.
pub fn usage_webhook(spec: &wire::UsageWebhook) -> Result<Normalized, Error> {
    let url = validate::webhook::https_url("url", &spec.url)?;
    validate::dns_label("secret.secret", &spec.secret.secret, "secret name")?;
    if !(10_000..=3_600_000).contains(&spec.every) {
        return Err(Error::invalid_at(
            "every",
            "must be from 10000 (10 s) to 3600000 (1 h) milliseconds",
        ));
    }
    if let Some(key) = &spec.split_by
        && !validate::is_label_key(key)
    {
        return Err(Error::invalid_at(
            "split_by",
            format!(
                "label key {key:?} is invalid: 1-63 lowercase letters, digits, '.', '_' and '-', starting and ending with a letter or digit"
            ),
        ));
    }
    Ok(Normalized::new(serde_json::json!({
        "url": url,
        "secret": {"secret": spec.secret.secret},
        "every": spec.every,
        "split_by": spec.split_by,
    })))
}

/// (1.2.4) Validates and normalizes an `Updates`: `source` is an HTTPS URL that carries no
/// credentials (it is shown in the status) and names a directory, or `null`.
pub fn updates(spec: &wire::Updates) -> Result<Normalized, Error> {
    let source = match &spec.source {
        None => None,
        Some(url) => {
            let authority = url.split('/').nth(2).unwrap_or_default();
            if authority.contains('@') {
                return Err(Error::invalid_at(
                    "source",
                    "must not contain a user name or a password",
                ));
            }
            if url.contains('?') {
                return Err(Error::invalid_at("source", "must not have a query ('?')"));
            }
            if url.len() > 2_048 {
                return Err(Error::invalid_at("source", "must be at most 2048 bytes"));
            }
            let url = validate::webhook::https_url("source", url).map_err(update_source)?;
            Some(url.trim_end_matches('/').to_string())
        }
    };
    Ok(Normalized::new(
        serde_json::json!({"automatic": spec.automatic, "source": source}),
    ))
}

/// An error of the webhook URL rules in the words of an update source.
pub(crate) fn update_source(mut e: Error) -> Error {
    e.message = e
        .message
        .replace(
            "a webhook cannot target it",
            "a release source can't be there",
        )
        .replace("(cluster webhooks are HTTPS only)", "")
        .trim_end()
        .to_string();
    e
}

/// The one canonical JSON encoding: object keys sorted by their UTF-8 bytes, no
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
