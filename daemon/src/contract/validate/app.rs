//! Owner: P2a. Validation and normalization of `App` (plan `cluster/app.md`
//! and its submodules), and the `Change` records of an app deploy (plan
//! `deployments.md` "Required deployment behavior").
//!
//! Order in which failures are reported (the first one wins):
//! 1. `id`.
//! 2. `pod_spec`: absent with no handlers; else `image`, `port`, `cpu`, `memory`, `max_cpu`,
//!    `max_memory`, `env` (by name), `command`, `health`, `metrics_port`.
//! 3. `scale`: on a handler-only app, any value but absent/`null`; `null` on an app with a
//!    `pod_spec`; else for an Autoscale: `max` (`>= 1`), then `min <= max` (reported at
//!    `scale.min`, decision 63), `rules` (empty), then each `rules[i]` (for cpu/memory/requests:
//!    duplicate `type`, `target` finite and in range, stray
//!    `name`/`aggregation`/`source`/`max_age`; for custom: `name` present, format, duplicate,
//!    then `target`, `source: "app"` without `metrics_port`, `max_age`), then the `min = 0`
//!    rule (primary port or external total rule, reported at `scale.min`), then
//!    `scale_up_cooldown`, `scale_down_cooldown`.
//! 4. `routes`: non-empty on a handler-only app; else each `routes[i]` (`domain`, `path`,
//!    then a duplicate `(domain, path)`).
//! 5. `volumes`: non-empty on a handler-only app; else by path: the path key, `name`
//!    (format, then duplicates), `size`.
//! 6. `labels` (by key).
//! 7. `handlers[i]`: `event` (format, then duplicates), `pod_spec` (as in 2), `timeout`.
//! 8. `rollout`: `steps` (how many, then each one), `wait`, `keep`, `user_header`, then at
//!    `rollout` itself an app without a route or with a volume that two versions can't share.

use super::{
    Pinned, bad, diff_into, diff_pins, dns_label, event_pattern, field, index, key, labels,
    pod_spec, redact,
};
use crate::contract::normalize::RequestOrder;
use crate::contract::wire::{
    self, Aggregation, Change, ChangeAction, DiffEntry, Https, MetricSource, MetricType, Scale,
    VolumeType,
};
use crate::error::Result;
use serde_json::{Map, Value};
use std::collections::{BTreeMap, BTreeSet};

/// The canonical declaration of `spec`: defaults filled, CPU canonical, image
/// references normalized, the default Autoscale rule explicit, `routes` sorted by
/// `(domain, path)`, `handlers` by `event`, Autoscale `rules` by their canonical JSON; maps
/// sorted by key. A handler-only app has `pod_spec: null, scale: null, routes: [],
/// volumes: {}`. Also, for the lists it sorts (`routes`, `handlers`), the request's index of
/// each normalized entry (an error found later names the request's index).
pub fn normalized_ordered(spec: &wire::App) -> Result<(Value, RequestOrder)> {
    dns_label("id", &spec.id, "app id")?;

    let handler_only = spec.pod_spec.is_none();
    let pod = match &spec.pod_spec {
        Some(p) => pod_spec("pod_spec", p)?,
        None => {
            if spec.handlers.is_empty() {
                return Err(bad(
                    "pod_spec",
                    "required: an app needs a pod_spec, handlers, or both",
                ));
            }
            Value::Null
        }
    };

    let scale = if handler_only {
        // An omitted `scale` decodes as the default `1`, so `1` cannot be told apart from
        // "absent" and is accepted (decision).
        match &spec.scale {
            None | Some(Scale::Fixed(1)) => Value::Null,
            Some(_) => {
                return Err(bad(
                    "scale",
                    "an app with only handlers (no pod_spec) takes no scale; omit it or set it to null",
                ));
            }
        }
    } else {
        match &spec.scale {
            None => {
                return Err(bad(
                    "scale",
                    "must be a pod count or an Autoscale object (null is only for an app without pod_spec)",
                ));
            }
            Some(Scale::Fixed(n)) => Value::from(*n),
            Some(Scale::Autoscale(a)) => {
                autoscale(a, spec.pod_spec.as_ref(), !spec.routes.is_empty())?
            }
        }
    };

    if handler_only && !spec.routes.is_empty() {
        return Err(bad(
            "routes",
            "an app with only handlers (no pod_spec) takes no routes",
        ));
    }
    let mut routes = Vec::with_capacity(spec.routes.len());
    let mut seen_routes = BTreeMap::new();
    for (i, r) in spec.routes.iter().enumerate() {
        let at = index("routes", i);
        domain(&field(&at, "domain"), &r.domain)?;
        route_path(&field(&at, "path"), &r.path)?;
        if let Some(first) = seen_routes.insert((r.domain.as_str(), r.path.as_str()), i) {
            return Err(bad(
                &at,
                format!(
                    "route {}{} is declared twice: {} and {at}",
                    r.domain,
                    r.path,
                    index("routes", first)
                ),
            ));
        }
        routes.push((route_value(r), i));
    }
    routes.sort_by(|a, b| route_sort_key(&a.0).cmp(&route_sort_key(&b.0)));
    let (routes, route_order): (Vec<Value>, Vec<usize>) = routes.into_iter().unzip();

    if handler_only && !spec.volumes.is_empty() {
        return Err(bad(
            "volumes",
            "an app with only handlers (no pod_spec) takes no volumes",
        ));
    }
    let mut volumes = Map::new();
    let mut names = BTreeMap::new();
    for (path, v) in &spec.volumes {
        let at = key("volumes", path);
        volume_path(&at, path)?;
        dns_label(&field(&at, "name"), &v.name, "volume name")?;
        if let Some(first) = names.insert(v.name.as_str(), path.as_str()) {
            return Err(bad(
                field(&at, "name"),
                format!(
                    "volume name {:?} is already used by {}",
                    v.name,
                    key("volumes", first)
                ),
            ));
        }
        match (v.kind, v.size) {
            (_, Some(0)) => {
                return Err(bad(field(&at, "size"), "must be greater than 0"));
            }
            (VolumeType::Persistent | VolumeType::Local, None) => {
                return Err(bad(
                    field(&at, "size"),
                    "required for a persistent volume (e.g. \"10Gi\")",
                ));
            }
            _ => {}
        }
        let mut m = Map::new();
        m.insert("name".into(), Value::String(v.name.clone()));
        m.insert("type".into(), Value::String(volume_type(v.kind).into()));
        m.insert("size".into(), v.size.map_or(Value::Null, Value::from));
        m.insert("retain".into(), Value::Bool(v.retain));
        volumes.insert(path.clone(), Value::Object(m));
    }

    let labels = labels("labels", &spec.labels)?;

    let mut handlers = Vec::with_capacity(spec.handlers.len());
    let mut events = BTreeMap::new();
    for (i, h) in spec.handlers.iter().enumerate() {
        let at = index("handlers", i);
        event_pattern(&field(&at, "event"), &h.event)?;
        if let Some(first) = events.insert(h.event.as_str(), i) {
            return Err(bad(
                field(&at, "event"),
                format!(
                    "another handler for {:?} is declared at {}; one handler per event or pattern",
                    h.event,
                    index("handlers", first)
                ),
            ));
        }
        let p = pod_spec(&field(&at, "pod_spec"), &h.pod_spec)?;
        if h.timeout == 0 {
            return Err(bad(field(&at, "timeout"), "must be greater than 0"));
        }
        let mut m = Map::new();
        m.insert("event".into(), Value::String(h.event.clone()));
        m.insert("pod_spec".into(), p);
        m.insert("timeout".into(), Value::from(h.timeout));
        handlers.push((Value::Object(m), i));
    }
    handlers.sort_by(|a, b| a.0["event"].as_str().cmp(&b.0["event"].as_str()));
    let (handlers, handler_order): (Vec<Value>, Vec<usize>) = handlers.into_iter().unzip();

    let mut out = Map::new();
    out.insert("id".into(), Value::String(spec.id.clone()));
    if let Some(limit) = spec.max_runtime {
        if limit <= 0 {
            return Err(bad("max_runtime", "must be greater than 0"));
        }
        if handler_only {
            return Err(bad("max_runtime", "requires an application pod"));
        }
    }
    out.insert("max_runtime".into(), Value::from(spec.max_runtime));
    out.insert("pod_spec".into(), pod);
    out.insert("scale".into(), scale);
    out.insert("routes".into(), Value::Array(routes));
    out.insert("volumes".into(), Value::Object(volumes));
    out.insert("labels".into(), labels);
    out.insert("handlers".into(), Value::Array(handlers));
    if let Some(p) = &spec.pod_spec {
        crate::contract::declarations::check_files(
            &p.files,
            &spec.volumes.keys().map(String::as_str).collect::<Vec<_>>(),
        )?;
    }
    out.insert(
        "connects_to".into(),
        serde_json::to_value(&spec.connects_to)?,
    );
    if let Some(r) = &spec.rollout {
        out.insert("rollout".into(), rollout(r, spec)?);
    }
    let order = RequestOrder {
        handlers: handler_order,
        routes: route_order,
    };
    Ok((Value::Object(out), order))
}

const MAX_STEPS: usize = 20;
/// 10 seconds: a version is observed for that long before the next step.
const MIN_WAIT_MS: u64 = 10_000;
/// 30 days.
const MAX_WAIT_MS: u64 = 2_592_000_000;
/// 7 days.
const MAX_KEEP_MS: u64 = 604_800_000;
/// Headers that the ingress writes itself (`ingress::proxy::prepare`), so what a visitor sends
/// in them says nothing about a user.
const NOT_A_USER: &[&str] = &[
    "connection",
    "content-length",
    "cookie",
    "host",
    "te",
    "transfer-encoding",
    "upgrade",
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-proto",
];

fn rollout(r: &wire::Rollout, spec: &wire::App) -> Result<Value> {
    if r.steps.is_empty() {
        return Err(bad(
            "rollout.steps",
            "must have at least one step (e.g. [5, 20, 50]); omit rollout for none",
        ));
    }
    if r.steps.len() > MAX_STEPS {
        return Err(bad(
            "rollout.steps",
            format!("must have at most {MAX_STEPS} steps"),
        ));
    }
    let mut before = None;
    for (i, &share) in r.steps.iter().enumerate() {
        let at = index("rollout.steps", i);
        if share > 99 {
            return Err(bad(
                at,
                "must be from 0 to 99: everybody comes by itself after the last step",
            ));
        }
        if let Some(before) = before.filter(|&before| share <= before) {
            return Err(bad(
                at,
                format!("must be larger than the step before it ({before})"),
            ));
        }
        before = Some(share);
    }
    if r.wait
        .is_some_and(|ms| !(MIN_WAIT_MS..=MAX_WAIT_MS).contains(&ms))
    {
        return Err(bad(
            "rollout.wait",
            "must be from 10 s to 30 days, or null to wait for a promote",
        ));
    }
    if r.keep > MAX_KEEP_MS {
        return Err(bad("rollout.keep", "must be at most 7 days"));
    }
    let user_header = match &r.user_header {
        None => None,
        Some(name) => {
            // Header names are the same in small and capital letters.
            let name = hyper::header::HeaderName::from_bytes(name.as_bytes()).map_err(|_| {
                bad(
                    "rollout.user_header",
                    "must be the name of a request header: letters, digits and '-' (e.g. \"X-User-Id\")",
                )
            })?;
            if NOT_A_USER.contains(&name.as_str()) {
                return Err(bad(
                    "rollout.user_header",
                    format!("cannot be {name:?}: name a header that only says who the user is"),
                ));
            }
            Some(name.as_str().to_string())
        }
    };
    if spec.routes.is_empty() {
        return Err(bad(
            "rollout",
            "requires a public route: without one there are no visitors to split",
        ));
    }
    if let Some((path, v)) = spec
        .volumes
        .iter()
        .find(|(_, v)| matches!(v.kind, VolumeType::Local | VolumeType::Persistent))
    {
        return Err(bad(
            "rollout",
            format!(
                "cannot be used with a {} volume ({}): both versions would need the same disk",
                volume_type(v.kind),
                key("volumes", path)
            ),
        ));
    }
    let mut m = Map::new();
    m.insert("steps".into(), Value::from(r.steps.clone()));
    m.insert("wait".into(), Value::from(r.wait));
    m.insert("keep".into(), Value::from(r.keep));
    m.insert("user_header".into(), Value::from(user_header));
    Ok(Value::Object(m))
}

/// Default `max_age` of a custom rule (plan `scaling.md`: `"60s"`).
const DEFAULT_MAX_AGE_MS: u64 = 60_000;

fn autoscale(a: &wire::Autoscale, pod: Option<&wire::PodSpec>, routed: bool) -> Result<Value> {
    // Decision 63: `min`'s own rule (`>= 0`, the type), then `max`'s (`>= 1`), then the rule
    // relating them, reported at the earlier field.
    if a.max == Some(0) {
        return Err(bad("scale.max", "must be at least 1"));
    }
    if let Some(max) = a.max.filter(|&max| a.min > max) {
        return Err(bad("scale.min", format!("must be at most max ({max})")));
    }
    if a.rules.is_empty() {
        return Err(bad(
            "scale.rules",
            "must not be empty; omit it for the default CPU rule (target 70)",
        ));
    }
    let mut rules = Vec::with_capacity(a.rules.len());
    let mut seen_cpu = None;
    let mut seen_memory = None;
    let mut seen_requests = None;
    let mut custom_names = BTreeMap::new();
    let mut wakes_from_zero = pod.is_some_and(|p| p.port != 0);
    for (i, r) in a.rules.iter().enumerate() {
        let at = index("scale.rules", i);
        let finite_target = || {
            r.target
                .as_f64()
                .filter(|t| t.is_finite())
                .ok_or_else(|| bad(field(&at, "target"), "must be a finite number"))
        };
        let mut m = Map::new();
        // Document order of a rule (`Metric`): `type`, then `name` (custom),
        // `target`, `aggregation`, `source`, `max_age`. A duplicate built-in `type` or
        // `name` (custom) is reported at that field, before the rule's later fields, as the
        // SDK does.
        match r.kind {
            MetricType::Cpu | MetricType::Memory | MetricType::Requests => {
                let (word, seen) = match r.kind {
                    MetricType::Cpu => ("cpu", &mut seen_cpu),
                    MetricType::Memory => ("memory", &mut seen_memory),
                    MetricType::Requests => ("requests", &mut seen_requests),
                    MetricType::Custom => unreachable!(),
                };
                if let Some(first) = seen.replace(i) {
                    return Err(bad(
                        field(&at, "type"),
                        format!(
                            "only one {word} rule is allowed; another is at {}",
                            index("scale.rules", first)
                        ),
                    ));
                }
                let target = if r.kind == MetricType::Requests {
                    if !routed {
                        return Err(bad(field(&at, "type"), "requests requires a public route"));
                    }
                    let count = r.target.as_u64().filter(|&n| n > 0).ok_or_else(|| {
                        bad(
                            field(&at, "target"),
                            "requests target must be a positive integer",
                        )
                    })?;
                    Value::from(count)
                } else {
                    let percent = finite_target()?;
                    if !(percent > 0.0 && percent <= 100.0) {
                        return Err(bad(
                            field(&at, "target"),
                            format!(
                                "a {word} target is a percentage of the pod maximum: greater than 0 and at most 100"
                            ),
                        ));
                    }
                    Value::from(percent)
                };
                for (f, set) in [
                    ("name", r.name.is_some()),
                    ("aggregation", r.aggregation.is_some()),
                    ("source", r.source.is_some()),
                    ("max_age", r.max_age.is_some()),
                ] {
                    if set {
                        return Err(bad(
                            field(&at, f),
                            format!("only custom rules take {f}; remove it from this {word} rule"),
                        ));
                    }
                }
                m.insert("type".into(), Value::String(word.into()));
                m.insert("target".into(), target);
            }
            MetricType::Custom => {
                let name = match &r.name {
                    None => {
                        return Err(bad(field(&at, "name"), "required for a custom rule"));
                    }
                    Some(n) => n,
                };
                if !metric_name_ok(name) {
                    return Err(bad(
                        field(&at, "name"),
                        format!(
                            "metric name {name:?} is invalid: 1-128 letters, digits, '_' and ':', not starting with a digit"
                        ),
                    ));
                }
                if let Some(first) = custom_names.insert(name.as_str(), i) {
                    return Err(bad(
                        field(&at, "name"),
                        format!(
                            "custom metric {name:?} already has a rule at {}",
                            index("scale.rules", first)
                        ),
                    ));
                }
                let target = finite_target()?;
                if target <= 0.0 {
                    return Err(bad(field(&at, "target"), "must be greater than 0"));
                }
                let aggregation = r.aggregation.unwrap_or(Aggregation::Total);
                let source = r.source.unwrap_or(MetricSource::App);
                if source == MetricSource::App && pod.and_then(|p| p.metrics_port).is_none() {
                    return Err(bad(
                        field(&at, "source"),
                        "source \"app\" scrapes pod_spec.metrics_port, which is not set; set metrics_port or use source \"external\"",
                    ));
                }
                let max_age = r.max_age.unwrap_or(DEFAULT_MAX_AGE_MS);
                if max_age == 0 {
                    return Err(bad(field(&at, "max_age"), "must be greater than 0"));
                }
                if source == MetricSource::External && aggregation == Aggregation::Total {
                    wakes_from_zero = true;
                }
                m.insert("type".into(), Value::String("custom".into()));
                m.insert("name".into(), Value::String(name.clone()));
                m.insert("target".into(), Value::from(target));
                m.insert(
                    "aggregation".into(),
                    Value::String(
                        match aggregation {
                            Aggregation::Total => "total",
                            Aggregation::Mean => "mean",
                        }
                        .into(),
                    ),
                );
                m.insert(
                    "source".into(),
                    Value::String(
                        match source {
                            MetricSource::App => "app",
                            MetricSource::External => "external",
                        }
                        .into(),
                    ),
                );
                m.insert("max_age".into(), Value::from(max_age));
            }
        }
        rules.push(Value::Object(m));
    }
    if a.min == 0 && !wakes_from_zero {
        return Err(bad(
            "scale.min",
            "min=0 needs a primary port or a custom rule with source=\"external\" and aggregation=\"total\"",
        ));
    }
    if a.scale_up_cooldown == 0 {
        return Err(bad("scale.scale_up_cooldown", "must be greater than 0"));
    }
    if a.scale_down_cooldown == 0 {
        return Err(bad("scale.scale_down_cooldown", "must be greater than 0"));
    }
    // The policy takes the maximum recommendation, so rule order is not meaningful.
    rules.sort_by_cached_key(crate::contract::normalize::canonical_bytes);
    let mut m = Map::new();
    m.insert("min".into(), Value::from(a.min));
    if let Some(max) = a.max {
        m.insert("max".into(), Value::from(max));
    }
    m.insert("rules".into(), Value::Array(rules));
    m.insert("scale_up_cooldown".into(), Value::from(a.scale_up_cooldown));
    m.insert(
        "scale_down_cooldown".into(),
        Value::from(a.scale_down_cooldown),
    );
    Ok(Value::Object(m))
}

/// `^[A-Za-z_][A-Za-z0-9_:]{0,127}$` (metrics push).
fn metric_name_ok(s: &str) -> bool {
    let b = s.as_bytes();
    !b.is_empty()
        && b.len() <= 128
        && (b[0].is_ascii_alphabetic() || b[0] == b'_')
        && b.iter()
            .all(|c| c.is_ascii_alphanumeric() || matches!(*c, b'_' | b':'))
}

fn domain(path: &str, d: &str) -> Result<()> {
    let fail = |why: &str| Err(bad(path, format!("domain {d:?} {why}")));
    if d.is_empty() {
        return Err(bad(
            path,
            "required (a host name such as \"api.example.com\")",
        ));
    }
    if d.contains("://") || d.contains('/') {
        return fail("must be a host name without scheme or path");
    }
    if d.contains('*') {
        return fail("cannot be a wildcard");
    }
    if d.ends_with('.') {
        return fail("must not end with '.'");
    }
    if d.parse::<std::net::IpAddr>().is_ok() || d.starts_with('[') {
        return fail("must be a host name, not an IP address");
    }
    if d.bytes().any(|b| b.is_ascii_uppercase()) {
        return fail("must be lowercase");
    }
    if d.len() > 253 {
        return fail("is longer than 253 characters");
    }
    let parts: Vec<&str> = d.split('.').collect();
    if parts.len() < 2 {
        return fail("needs at least two labels (e.g. \"example.com\")");
    }
    if !parts.iter().all(|l| super::is_dns_label(l)) {
        return fail(
            "is not a valid host name: labels of 1-63 lowercase letters, digits and '-', not starting or ending with '-'",
        );
    }
    if parts
        .last()
        .is_some_and(|l| l.bytes().all(|b| b.is_ascii_digit()))
    {
        return fail("must not end in a numeric label");
    }
    Ok(())
}

fn route_path(path: &str, p: &str) -> Result<()> {
    if !p.starts_with('/') {
        return Err(bad(path, "must start with '/'"));
    }
    if p.contains('?') || p.contains('#') {
        return Err(bad(path, "must not contain '?' or '#'"));
    }
    if p.contains("//") {
        return Err(bad(path, "must not contain '//'"));
    }
    if p.len() > 1 && p.ends_with('/') {
        return Err(bad(
            path,
            "must not end with '/' (a path is a prefix: \"/api\" covers \"/api/...\")",
        ));
    }
    if p.chars().any(|c| c.is_whitespace() || c.is_control()) {
        return Err(bad(path, "must not contain spaces or control characters"));
    }
    Ok(())
}

fn route_value(r: &wire::Route) -> Value {
    let mut m = Map::new();
    m.insert("domain".into(), Value::String(r.domain.clone()));
    m.insert("path".into(), Value::String(r.path.clone()));
    m.insert(
        "https".into(),
        match r.https {
            Https::On => Value::Bool(true),
            Https::Off => Value::Bool(false),
            Https::Internal => Value::String("internal".into()),
        },
    );
    Value::Object(m)
}

fn route_sort_key(v: &Value) -> (String, String) {
    (
        v["domain"].as_str().unwrap_or_default().to_string(),
        v["path"].as_str().unwrap_or_default().to_string(),
    )
}

fn volume_path(at: &str, p: &str) -> Result<()> {
    if !p.starts_with('/') {
        return Err(bad(at, "the key must be an absolute container path"));
    }
    if p == "/" {
        return Err(bad(at, "cannot mount a volume at '/'"));
    }
    if p.ends_with('/') {
        return Err(bad(at, "the path must not end with '/'"));
    }
    if p[1..].split('/').any(|s| s.is_empty()) {
        return Err(bad(at, "the path must not contain '//'"));
    }
    if p[1..].split('/').any(|s| s == "..") {
        return Err(bad(at, "the path must not contain a '..' segment"));
    }
    if p.chars().any(char::is_control) {
        return Err(bad(at, "the path must not contain control characters"));
    }
    Ok(())
}

fn volume_type(t: VolumeType) -> &'static str {
    match t {
        VolumeType::Ephemeral => "ephemeral",
        VolumeType::Persistent => "persistent",
        VolumeType::Local => "local",
        VolumeType::Shared => "shared",
    }
}

// ───────────────────────────── changes ─────────────────────────────

/// Fields of the app record itself; `routes`, `volumes` and `handlers` are sub-resources
/// with their own `Change` records.
const SUB_RESOURCES: &[&str] = &["routes", "volumes", "handlers"];

fn own_fields(v: &Value) -> Value {
    let mut m = v.as_object().cloned().unwrap_or_default();
    for f in SUB_RESOURCES {
        m.remove(*f);
    }
    Value::Object(m)
}

/// The reference that runs for the app's own pods: the pin of `pod_spec.image`, else the
/// image string.
fn pod_image(p: &Pinned<'_>) -> Option<String> {
    let image = p.declared.get("pod_spec")?.get("image")?.as_str()?;
    Some(
        p.resolved_images
            .get(image)
            .cloned()
            .unwrap_or_else(|| image.to_string()),
    )
}

/// Whether the change from `before` to `after` starts a new generation of the app's own
/// pods ("What a non-no-op change does"; plan `deployments.md`): the pinned image,
/// any other `pod_spec` field, or the volume set (paths, names, types). `scale`, Autoscale
/// policy, `labels`, `routes`, handlers, `retain` and `size` growth do not. A new app with a
/// `pod_spec` starts its first generation (`true`); a removed app starts none (`false`).
pub fn requires_rollout(before: Option<Pinned<'_>>, after: Option<Pinned<'_>>) -> bool {
    let Some(a) = after else {
        return false;
    };
    let after_pod = a.declared.get("pod_spec").filter(|p| !p.is_null());
    let Some(after_pod) = after_pod else {
        return false;
    };
    let Some(b) = before else {
        return true;
    };
    let Some(before_pod) = b.declared.get("pod_spec").filter(|p| !p.is_null()) else {
        return true;
    };
    let strip = |p: &Value| {
        let mut m = p.as_object().cloned().unwrap_or_default();
        m.remove("image");
        // A pull reads the credentials when it happens: running pods keep running.
        m.remove("image_credentials");
        m
    };
    if strip(before_pod) != strip(after_pod) || pod_image(&b) != pod_image(&a) {
        return true;
    }
    volume_shape(b.declared) != volume_shape(a.declared)
}

/// `(path, name, type)` of every volume.
fn volume_shape(v: &Value) -> BTreeSet<(String, String, String)> {
    v.get("volumes")
        .and_then(Value::as_object)
        .into_iter()
        .flatten()
        .map(|(p, vol)| {
            (
                p.clone(),
                vol["name"].as_str().unwrap_or_default().to_string(),
                vol["type"].as_str().unwrap_or_default().to_string(),
            )
        })
        .collect()
}

fn change(
    action: ChangeAction,
    kind: &str,
    resource_id: String,
    requires_rollout: bool,
    diff: BTreeMap<String, DiffEntry>,
) -> Change {
    Change {
        action,
        kind: kind.to_string(),
        resource_id,
        requires_rollout,
        diff,
    }
}

fn entry(before: Value, after: Value) -> DiffEntry {
    DiffEntry {
        before: redact(&before, false),
        after: redact(&after, false),
    }
}

fn list<'a>(v: Option<&'a Value>, f: &str) -> &'a [Value] {
    v.and_then(|d| d.get(f))
        .and_then(Value::as_array)
        .map_or(&[], Vec::as_slice)
}

/// The `Change` records of deploying (`after: Some`) or removing (`after: None`) app
/// `app_id`, from two normalized declarations with their pins: first the app
/// record (its own fields: `id`, `pod_spec`, `scale`, `labels`, and `resolved_images`), then
/// one record per created, updated or removed route (`"<domain><path>"`), volume
/// (`"<app_id>/<name>"`) and handler (`"<app_id>/<event>"`), each group by resource ID.
/// Diff paths index the normalized lists (sorted). Plain env values are redacted
/// (`"sha256:<12 hex>"`), secret references stay `{"secret": name}`. Empty when nothing
/// changed. `requires_rollout` is set on the app record and on volume records that change
/// the volume set (path, name or type); route, handler, label, scale, `retain` and `size`
/// changes never set it.
pub fn changes(app_id: &str, before: Option<Pinned<'_>>, after: Option<Pinned<'_>>) -> Vec<Change> {
    let mut out = Vec::new();
    let removed = after.is_none();
    let empty = BTreeMap::new();

    // The app record.
    let mut diff = BTreeMap::new();
    let action = match (before, after) {
        (None, Some(a)) => {
            for (k, v) in own_fields(a.declared).as_object().into_iter().flatten() {
                diff.insert(k.clone(), entry(Value::Null, v.clone()));
            }
            diff_pins(&mut diff, &empty, a.resolved_images);
            Some(ChangeAction::Create)
        }
        (Some(b), None) => {
            for (k, v) in own_fields(b.declared).as_object().into_iter().flatten() {
                diff.insert(k.clone(), entry(v.clone(), Value::Null));
            }
            diff_pins(&mut diff, b.resolved_images, &empty);
            Some(ChangeAction::Delete)
        }
        (Some(b), Some(a)) => {
            diff_into(
                &mut diff,
                "",
                &own_fields(b.declared),
                &own_fields(a.declared),
                false,
            );
            diff_pins(&mut diff, b.resolved_images, a.resolved_images);
            Some(ChangeAction::Update)
        }
        (None, None) => None,
    };
    if let Some(action) = action
        && !diff.is_empty()
    {
        out.push(change(
            action,
            "app",
            app_id.to_string(),
            requires_rollout(before, after),
            diff,
        ));
    }

    let bd = before.map(|p| p.declared);
    let ad = after.map(|p| p.declared);

    // Routes, by (domain, path).
    let route_id = |r: &Value| {
        format!(
            "{}{}",
            r["domain"].as_str().unwrap_or_default(),
            r["path"].as_str().unwrap_or_default()
        )
    };
    let index_by = |items: &[Value], id: &dyn Fn(&Value) -> String| -> BTreeMap<String, usize> {
        items.iter().enumerate().map(|(i, r)| (id(r), i)).collect()
    };
    let (br, ar) = (list(bd, "routes"), list(ad, "routes"));
    let (bi, ai) = (index_by(br, &route_id), index_by(ar, &route_id));
    for id in bi.keys().chain(ai.keys()).collect::<BTreeSet<_>>() {
        let mut diff = BTreeMap::new();
        let action = match (bi.get(id), ai.get(id)) {
            (None, Some(&i)) => {
                diff.insert(index("routes", i), entry(Value::Null, ar[i].clone()));
                ChangeAction::Create
            }
            (Some(&i), None) => {
                diff.insert(index("routes", i), entry(br[i].clone(), Value::Null));
                ChangeAction::Delete
            }
            (Some(&j), Some(&i)) => {
                diff_into(&mut diff, &index("routes", i), &br[j], &ar[i], false);
                ChangeAction::Update
            }
            (None, None) => continue,
        };
        if !diff.is_empty() {
            out.push(change(action, "route", id.clone(), false, diff));
        }
    }

    // Volumes, by name.
    let volumes = |d: Option<&Value>| -> BTreeMap<String, (String, Value)> {
        d.and_then(|d| d.get("volumes"))
            .and_then(Value::as_object)
            .into_iter()
            .flatten()
            .map(|(p, v)| {
                (
                    v["name"].as_str().unwrap_or_default().to_string(),
                    (p.clone(), v.clone()),
                )
            })
            .collect()
    };
    let (bv, av) = (volumes(bd), volumes(ad));
    for name in bv.keys().chain(av.keys()).collect::<BTreeSet<_>>() {
        let mut diff = BTreeMap::new();
        let (action, rollout) = match (bv.get(name), av.get(name)) {
            (None, Some((p, v))) => {
                diff.insert(key("volumes", p), entry(Value::Null, v.clone()));
                (ChangeAction::Create, true)
            }
            (Some((p, v)), None) => {
                diff.insert(key("volumes", p), entry(v.clone(), Value::Null));
                (ChangeAction::Delete, true)
            }
            (Some((bp, b)), Some((ap, a))) if bp == ap => {
                diff_into(&mut diff, &key("volumes", ap), b, a, false);
                (ChangeAction::Update, b["type"] != a["type"])
            }
            (Some((bp, b)), Some((ap, a))) => {
                diff.insert(key("volumes", bp), entry(b.clone(), Value::Null));
                diff.insert(key("volumes", ap), entry(Value::Null, a.clone()));
                (ChangeAction::Update, true)
            }
            (None, None) => continue,
        };
        if !diff.is_empty() {
            out.push(change(
                action,
                "volume",
                format!("{app_id}/{name}"),
                rollout && !removed,
                diff,
            ));
        }
    }

    // Handlers, by event.
    let event_id = |h: &Value| h["event"].as_str().unwrap_or_default().to_string();
    let (bh, ah) = (list(bd, "handlers"), list(ad, "handlers"));
    let (bi, ai) = (index_by(bh, &event_id), index_by(ah, &event_id));
    for ev in bi.keys().chain(ai.keys()).collect::<BTreeSet<_>>() {
        let mut diff = BTreeMap::new();
        let action = match (bi.get(ev), ai.get(ev)) {
            (None, Some(&i)) => {
                diff.insert(index("handlers", i), entry(Value::Null, ah[i].clone()));
                ChangeAction::Create
            }
            (Some(&i), None) => {
                diff.insert(index("handlers", i), entry(bh[i].clone(), Value::Null));
                ChangeAction::Delete
            }
            (Some(&j), Some(&i)) => {
                diff_into(&mut diff, &index("handlers", i), &bh[j], &ah[i], false);
                ChangeAction::Update
            }
            (None, None) => continue,
        };
        if !diff.is_empty() {
            out.push(change(
                action,
                "handler",
                format!("{app_id}/{ev}"),
                false,
                diff,
            ));
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A route declared twice in one app is refused at the second entry, and the message names
    /// the route and both entries.
    #[test]
    fn a_route_declared_twice_names_both_entries() {
        let spec: wire::App = serde_json::from_value(serde_json::json!({
            "id": "web",
            "pod_spec": {"image": "busybox"},
            "routes": [{"domain": "a.test"}, {"domain": "b.test"}, {"domain": "a.test", "path": "/"}],
        }))
        .unwrap();
        let e = normalized_ordered(&spec).map(|_| ()).unwrap_err();
        assert_eq!(e.path.as_deref(), Some("routes[2]"));
        assert_eq!(
            e.message,
            "routes[2]: route a.test/ is declared twice: routes[0] and routes[2]"
        );
    }
}
