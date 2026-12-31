//! Owner: P2a. Validation and normalization of every declaration, one file
//! per kind, plus what other packages need from a normalized declaration without re-parsing
//! it: the secrets it references ([`secret_refs`], [`secret_names`]) and the `Change` records
//! of a deploy ([`app::changes`], [`decl_change`]).
//!
//! Each kind's `normalized(spec)` checks every state-independent rule and returns the
//! canonical declaration (`contract::normalize` hashes it). The first failure is returned as
//! `Error::invalid_at(path, reason)` with the path syntax. Failures are reported in
//! document order: the fields of a spec in declaration order, list items by
//! index, map entries (`env`, `labels`, `volumes`, `match`) in ascending key order, a field
//! before the fields inside it (decision 63). A rule that relates two fields
//! (`min <= max`; a cron expression occurring in its `timezone`) is checked after the own
//! rules of both and reported at the earlier field. A bound on one field
//! (`max_cpu >= cpu`, `max_memory >= memory`, `metrics_port` other than `port`, `timezone` `"UTC"` for a schedule that is not an
//! expression) is that field's own rule, at that field, as the SDK reports it. A duplicate
//! (an autoscaling rule's `type` or `name`, a volume `name`, a handler `event`, a route) is
//! reported at the later item's field, before that item's later fields.
//!
//! A body of the wrong shape (a wrong JSON type, an unknown field or enum value, a missing
//! required field) is refused by `wire::parse` before any of these rules, at the first such
//! place in the body as sent.
//!
//! State-dependent rules (secret existence, shared volumes needing a volume handler, route
//! ownership, controller room for handlers, volume type changes and shrinking, apps named by
//! a cron or grant existing) run inside the state machine, not here.

pub mod app;
pub mod cron;
pub mod webhook;

use crate::contract::units;
use crate::contract::wire::{self, Change, ChangeAction, DiffEntry, EnvValue, Max};
use crate::error::{Error, Result};
use serde_json::{Map, Value};
use std::collections::BTreeMap;

// ───────────────────────────── paths ─────────────────────────────

/// `base.name` (or `name` at the root).
pub(crate) fn field(base: &str, name: &str) -> String {
    if base.is_empty() {
        name.to_string()
    } else {
        format!("{base}.{name}")
    }
}

/// `base[i]`.
pub(crate) fn index(base: &str, i: usize) -> String {
    format!("{base}[{i}]")
}

/// `base["key"]`, the key in JSON string escaping.
pub(crate) fn key(base: &str, k: &str) -> String {
    format!(
        "{base}[{}]",
        serde_json::to_string(k).unwrap_or_else(|_| "\"\"".into())
    )
}

pub(crate) fn bad(path: impl Into<String>, reason: impl std::fmt::Display) -> Error {
    Error::invalid_at(path, reason)
}

// ───────────────────────────── shared value rules ─────────────────────────────

/// Lowercase DNS label, 1-63 chars, `[a-z0-9]([a-z0-9-]*[a-z0-9])?` (IDs).
pub fn is_dns_label(s: &str) -> bool {
    let b = s.as_bytes();
    let alnum = |c: &u8| c.is_ascii_lowercase() || c.is_ascii_digit();
    !b.is_empty()
        && b.len() <= 63
        && alnum(&b[0])
        && alnum(&b[b.len() - 1])
        && b.iter().all(|c| alnum(c) || *c == b'-')
}

pub(crate) fn dns_label(path: &str, s: &str, what: &str) -> Result<()> {
    if s.is_empty() {
        return Err(bad(path, format!("{what} is required")));
    }
    if is_dns_label(s) {
        return Ok(());
    }
    let hint = if s.bytes().any(|b| b.is_ascii_uppercase()) {
        " (use lowercase)"
    } else {
        ""
    };
    Err(bad(
        path,
        format!(
            "{what} {s:?} is not a DNS label: 1-63 lowercase letters, digits and '-', starting and ending with a letter or digit{hint}"
        ),
    ))
}

pub(crate) fn is_label_key(s: &str) -> bool {
    let b = s.as_bytes();
    let alnum = |c: &u8| c.is_ascii_lowercase() || c.is_ascii_digit();
    !b.is_empty()
        && b.len() <= 63
        && alnum(&b[0])
        && alnum(&b[b.len() - 1])
        && b.iter()
            .all(|c| alnum(c) || matches!(*c, b'.' | b'_' | b'-'))
}

pub(crate) const MAX_LABEL_VALUE_CHARS: usize = 255;

/// A label map (Labels) at `path`, normalized (sorted by key).
pub(crate) fn labels(path: &str, labels: &wire::Labels) -> Result<Value> {
    let mut out = Map::new();
    for (k, v) in labels {
        let at = key(path, k);
        if !is_label_key(k) {
            return Err(bad(
                at,
                format!(
                    "label key {k:?} is invalid: 1-63 lowercase letters, digits, '.', '_' and '-', starting and ending with a letter or digit"
                ),
            ));
        }
        if v.chars().count() > MAX_LABEL_VALUE_CHARS {
            return Err(bad(at, "label value is longer than 255 characters"));
        }
        if v.chars().any(char::is_control) {
            return Err(bad(at, "label value contains a control character"));
        }
        out.insert(k.clone(), Value::String(v.clone()));
    }
    Ok(Value::Object(out))
}

fn port(path: &str, p: u16) -> Result<()> {
    if p == 0 {
        return Err(bad(path, "must be a port number from 1 to 65535"));
    }
    Ok(())
}

/// Cores -> millicores with the reason in `path`.
fn millicores(path: &str, cores: f64) -> Result<u64> {
    units::cpu_to_milli(cores).map_err(|e| {
        bad(
            path,
            format!(
                "{} (cores, e.g. 0.25 or 2)",
                e.message.trim_end_matches('.')
            ),
        )
    })
}

/// The wire number for millicores: the nearest double to `milli / 1000`, so equal millicores
/// always encode identically (`0.5`, `0.25`, `2.0`).
pub(crate) fn cores(milli: u64) -> Value {
    Value::from(units::milli_to_cpu(milli))
}

/// The smallest memory Docker accepts (PodSpec).
pub const MIN_MEMORY: u64 = 6 * 1024 * 1024;

/// The largest string Linux passes to a new process (`MAX_ARG_STRLEN`, 128 KiB), counting its
/// terminating byte. An environment entry `NAME=value` longer than this makes the container
/// fail to start, so a deploy refuses it (rubric EDGE-014). `command` arguments are not
/// limited here: no documented rule names one.
pub const MAX_EXEC_STRING: usize = 131_072;

pub(crate) fn env_name_ok(s: &str) -> bool {
    let b = s.as_bytes();
    !b.is_empty()
        && (b[0].is_ascii_alphabetic() || b[0] == b'_')
        && b.iter().all(|c| c.is_ascii_alphanumeric() || *c == b'_')
}

/// A `PodSpec` at `path` (`pod_spec`, `handlers[i].pod_spec`), normalized: defaults filled,
/// CPU canonical, image reference normalized, `env` sorted by name, `command` in order.
/// The same rules apply to app, handler and cron pod specs: the fields a handler or cron
/// ignores (`port`, `health`, `metrics_port`) must still be well formed.
pub(crate) fn pod_spec(path: &str, p: &wire::PodSpec) -> Result<Value> {
    let at = |f: &str| field(path, f);
    let image = if crate::builtin::word(&p.image).is_some() {
        p.image.clone()
    } else {
        normalize_image(&p.image).map_err(|why| bad(at("image"), why))?
    };
    if p.port != 0 {
        port(&at("port"), p.port)?;
    }
    if p.stop_timeout == 0 || p.stop_timeout > i64::MAX as u64 {
        return Err(bad(&at("stop_timeout"), "expected a positive duration"));
    }
    crate::contract::declarations::check_files(&p.files, &[])?;
    let cpu = millicores(&at("cpu"), p.cpu)?;
    if p.memory < MIN_MEMORY {
        return Err(bad(
            at("memory"),
            format!(
                "must be at least 6Mi (got {})",
                units::canonical_size(p.memory)
            ),
        ));
    }
    let max_cpu = match p.max_cpu {
        None => Value::Null,
        Some(Max::Unlimited) => Value::from(wire::UNLIMITED),
        Some(Max::At(m)) => {
            let m = millicores(&at("max_cpu"), m)?;
            if m < cpu {
                return Err(bad(
                    at("max_cpu"),
                    format!(
                        "must be at least reserved_cpu ({}); omit it to make reserved_cpu the hard cap",
                        units::milli_to_cpu(cpu)
                    ),
                ));
            }
            if m == cpu { Value::Null } else { cores(m) }
        }
    };
    if let Some(Max::At(m)) = p.max_memory
        && m < p.memory
    {
        return Err(bad(
            at("max_memory"),
            format!(
                "must be at least reserved_memory ({}); omit it to make reserved_memory the hard cap",
                units::canonical_size(p.memory)
            ),
        ));
    }
    let mut env = Map::new();
    for (name, value) in &p.env {
        let ep = key(&at("env"), name);
        if !env_name_ok(name) {
            return Err(bad(
                ep,
                "environment variable names are letters, digits and '_', not starting with a digit",
            ));
        }
        // `NCA_AWS_*` are the settings of the AWS helpers: the daemon sets none of them.
        if name == "PORT"
            || name == "METRICS_PORT"
            || (name.starts_with("NCA_") && !name.starts_with("NCA_AWS_"))
        {
            return Err(bad(
                ep,
                format!(
                    "{name} is reserved: the daemon sets PORT, METRICS_PORT and NCA_* itself \
                     (NCA_AWS_* are free)"
                ),
            ));
        }
        let v = match value {
            EnvValue::Plain(s) => {
                if s.contains('\0') {
                    // Never quote the value: it may be sensitive.
                    return Err(bad(ep, "the value contains a NUL character"));
                }
                // `NAME=value` plus the terminating byte, in UTF-8 bytes.
                let entry = name.len() + 1 + s.len() + 1;
                if entry > MAX_EXEC_STRING {
                    return Err(bad(
                        ep,
                        format!(
                            "the entry NAME=value with its terminating byte is {entry} bytes; at most {MAX_EXEC_STRING} (128 KiB)"
                        ),
                    ));
                }
                Value::String(s.clone())
            }
            EnvValue::Secret(r) => {
                dns_label(&field(&ep, "secret"), &r.secret, "secret name")?;
                secret_ref(&r.secret)
            }
        };
        env.insert(name.clone(), v);
    }
    let command = match &p.command {
        None => Value::Null,
        Some(argv) => {
            if argv.is_empty() {
                return Err(bad(
                    at("command"),
                    "must not be empty; use null to keep the image's entrypoint",
                ));
            }
            for (i, a) in argv.iter().enumerate() {
                if a.contains('\0') {
                    return Err(bad(index(&at("command"), i), "contains a NUL character"));
                }
            }
            Value::from(argv.clone())
        }
    };
    if let Some(h) = &p.health {
        let hp = at("health");
        if !h.starts_with('/') {
            return Err(bad(hp, "must be an HTTP path starting with '/'"));
        }
        if h.contains('?') || h.contains('#') {
            return Err(bad(
                hp,
                "must not contain '?' or '#' (the daemon adds ?probe=ready|live)",
            ));
        }
        if h.chars().count() > 1024 {
            return Err(bad(hp, "must be at most 1024 characters"));
        }
        if h.chars().any(|c| c.is_whitespace() || c.is_control()) {
            return Err(bad(hp, "must not contain spaces or control characters"));
        }
    }
    if let Some(mp) = p.metrics_port {
        port(&at("metrics_port"), mp)?;
        if mp == p.port {
            return Err(bad(
                at("metrics_port"),
                format!("must differ from port ({})", p.port),
            ));
        }
    }
    let mut out = Map::new();
    if let Some(credentials) = &p.image_credentials {
        out.insert(
            "image_credentials".into(),
            image_credentials(&at("image_credentials"), &image, credentials)?,
        );
    }
    out.insert("image".into(), Value::String(image));
    out.insert("port".into(), Value::from(p.port));
    out.insert("cpu".into(), cores(cpu));
    out.insert("memory".into(), Value::from(p.memory));
    out.insert("stop_timeout".into(), Value::from(p.stop_timeout));
    out.insert("requires".into(), labels(&at("requires"), &p.requires)?);
    out.insert("files".into(), serde_json::to_value(&p.files)?);
    out.insert("max_cpu".into(), max_cpu);
    out.insert(
        "max_memory".into(),
        match p.max_memory {
            Some(Max::Unlimited) => Value::from(wire::UNLIMITED),
            Some(Max::At(m)) if m != p.memory => Value::from(m),
            _ => Value::Null,
        },
    );
    out.insert("env".into(), Value::Object(env));
    out.insert("command".into(), command);
    out.insert(
        "health".into(),
        p.health.clone().map_or(Value::Null, Value::String),
    );
    out.insert(
        "metrics_port".into(),
        p.metrics_port.map_or(Value::Null, Value::from),
    );
    Ok(Value::Object(out))
}

/// (1.2.2) The pull credentials of the normalized `image`, at `path`
/// (`pod_spec.image_credentials`): secret names are DNS labels, `aws_iam` needs an Amazon
/// ECR host, and keys come as a pair (none: the pulling machine's instance role).
pub(crate) fn image_credentials(
    path: &str,
    image: &str,
    c: &wire::ImageCredentials,
) -> Result<Value> {
    let at = |f: &str| field(path, f);
    match c {
        wire::ImageCredentials::Login { username, password } => {
            if username.is_empty()
                || username.len() > 255
                || username.contains(':')
                || username.chars().any(char::is_control)
            {
                return Err(bad(
                    at("username"),
                    "expected 1-255 characters without ':' or control characters",
                ));
            }
            dns_label(&at("password"), &password.secret, "secret name")?;
        }
        wire::ImageCredentials::AwsIam {
            access_key,
            secret_key,
            region,
        } => {
            let host = crate::scheduler::digest::image_host(image);
            if crate::ecr::parse_host(host).is_none() {
                return Err(bad(
                    path,
                    format!(
                        "aws_iam credentials need an Amazon ECR image \
                         (<account>.dkr.ecr.<region>.amazonaws.com/...), not one on {host:?}"
                    ),
                ));
            }
            match (access_key, secret_key) {
                (Some(id), Some(key)) => {
                    if !(16..=128).contains(&id.len())
                        || !id.bytes().all(|b| b.is_ascii_alphanumeric())
                    {
                        return Err(bad(
                            at("access_key"),
                            "expected an AWS access key ID: 16-128 letters and digits",
                        ));
                    }
                    dns_label(&at("secret_key"), &key.secret, "secret name")?;
                }
                (None, None) => {}
                (Some(_), None) => {
                    return Err(bad(at("secret_key"), "required with access_key"));
                }
                (None, Some(_)) => {
                    return Err(bad(at("access_key"), "required with secret_key"));
                }
            }
            if let Some(r) = region
                && (r.is_empty()
                    || r.len() > 32
                    || !r
                        .bytes()
                        .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-'))
            {
                return Err(bad(
                    at("region"),
                    "expected an AWS region such as \"eu-west-1\"",
                ));
            }
        }
    }
    Ok(serde_json::to_value(c)?)
}

/// (1.2.2) The secrets the `image_credentials` of a normalized pod spec names, with their
/// path inside the pod spec: `image_credentials.password` or `image_credentials.secret_key`.
pub(crate) fn image_credential_refs(pod: Option<&Value>) -> Vec<(String, String)> {
    let mut out = Vec::new();
    if let Some(c) = pod.and_then(|p| p.get("image_credentials")) {
        for f in ["password", "secret_key"] {
            if let Some(name) = c
                .get(f)
                .and_then(|v| v.get("secret"))
                .and_then(Value::as_str)
            {
                out.push((format!("image_credentials.{f}"), name.to_string()));
            }
        }
    }
    out
}

/// `{"secret": name}`.
pub(crate) fn secret_ref(name: &str) -> Value {
    let mut m = Map::new();
    m.insert("secret".into(), Value::String(name.to_string()));
    Value::Object(m)
}

// ───────────────────────────── image references ─────────────────────────────

fn repo_component_ok(c: &str) -> bool {
    // [a-z0-9]+((\.|_|__|-+)[a-z0-9]+)*
    let b = c.as_bytes();
    let alnum = |x: u8| x.is_ascii_lowercase() || x.is_ascii_digit();
    if b.is_empty() || !alnum(b[0]) || !alnum(b[b.len() - 1]) {
        return false;
    }
    let mut i = 0;
    while i < b.len() {
        if alnum(b[i]) {
            i += 1;
            continue;
        }
        let start = i;
        while i < b.len() && !alnum(b[i]) {
            i += 1;
        }
        let sep = &c[start..i];
        if !(sep == "." || sep == "_" || sep == "__" || sep.bytes().all(|x| x == b'-')) {
            return false;
        }
    }
    true
}

fn host_label_ok(l: &str) -> bool {
    let b = l.as_bytes();
    !b.is_empty()
        && b.len() <= 63
        && b[0].is_ascii_alphanumeric()
        && b[b.len() - 1].is_ascii_alphanumeric()
        && b.iter().all(|c| c.is_ascii_alphanumeric() || *c == b'-')
}

/// `host[:port]` or `[ipv6][:port]`; `Err` with the reason.
fn host_port_ok(hp: &str) -> std::result::Result<(), String> {
    let (host, port) = if let Some(rest) = hp.strip_prefix('[') {
        let (inner, after) = rest
            .split_once(']')
            .ok_or_else(|| format!("bad host {hp:?}: unclosed '['"))?;
        if inner.parse::<std::net::Ipv6Addr>().is_err() {
            return Err(format!("bad host {hp:?}: not an IPv6 address"));
        }
        match after {
            "" => ("", None),
            p => (
                "",
                Some(
                    p.strip_prefix(':')
                        .ok_or_else(|| format!("bad host {hp:?}"))?,
                ),
            ),
        }
    } else {
        match hp.split_once(':') {
            Some((h, p)) => (h, Some(p)),
            None => (hp, None),
        }
    };
    if !host.is_empty() && (host.len() > 253 || !host.split('.').all(host_label_ok)) {
        return Err(format!("bad host {hp:?}"));
    }
    if let Some(p) = port
        && (p.is_empty()
            || !p.bytes().all(|b| b.is_ascii_digit())
            || p.parse::<u16>().map_or(true, |n| n == 0))
    {
        return Err(format!("bad port in {hp:?}"));
    }
    Ok(())
}

/// Normalizes an OCI image reference: `docker.io/` for references without a
/// registry host, `library/` for single-segment Docker Hub repositories, `:latest` when
/// neither tag nor digest is given, host lowercase, and `index.docker.io` /
/// `registry-1.docker.io` written `docker.io`. `postgres` ->
/// `docker.io/library/postgres:latest`. `Err` carries the reason for the user.
pub fn normalize_image(s: &str) -> std::result::Result<String, String> {
    const FORM: &str = "expected [registry[:port]/]repository[:tag][@sha256:<64 hex>]";
    if s.is_empty() {
        return Err("an image reference is required".into());
    }
    if s.len() > 1024 {
        return Err("image reference is too long".into());
    }
    if s.chars().any(|c| c.is_whitespace() || c.is_control()) {
        return Err(format!(
            "image reference {s:?} contains whitespace or control characters"
        ));
    }
    let (name_tag, digest) = match s.split_once('@') {
        Some((n, d)) => (n, Some(d)),
        None => (s, None),
    };
    if let Some(d) = digest {
        let hex = d.strip_prefix("sha256:").unwrap_or("");
        if hex.len() != 64
            || !hex
                .bytes()
                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
        {
            return Err(format!(
                "bad digest in {s:?}: expected @sha256: and 64 lowercase hex characters"
            ));
        }
    }
    let last_slash = name_tag.rfind('/');
    let (name, tag) = match name_tag.rfind(':') {
        Some(i) if last_slash.is_none_or(|j| i > j) => (&name_tag[..i], Some(&name_tag[i + 1..])),
        _ => (name_tag, None),
    };
    if let Some(t) = tag {
        let b = t.as_bytes();
        let ok = !b.is_empty()
            && b.len() <= 128
            && (b[0].is_ascii_alphanumeric() || b[0] == b'_')
            && b.iter()
                .all(|c| c.is_ascii_alphanumeric() || matches!(*c, b'_' | b'.' | b'-'));
        if !ok {
            return Err(format!(
                "bad tag in {s:?}: 1-128 letters, digits, '_', '.' and '-', not starting with '.' or '-'"
            ));
        }
    }
    // The first component names a registry only when it has a dot or a port or is
    // `localhost`. Anything else is part of the repository, so `UPPER/case` is a repository
    // with upper-case letters (refused below), never a registry host lower-cased in silence.
    let (host, repo) = match name.split_once('/') {
        Some((first, rest))
            if first.contains('.') || first.contains(':') || first == "localhost" =>
        {
            (Some(first), rest)
        }
        _ => (None, name),
    };
    let host = match host {
        None => "docker.io".to_string(),
        Some(h) => {
            host_port_ok(h).map_err(|why| format!("{why}; {FORM}"))?;
            match h.to_ascii_lowercase().as_str() {
                "index.docker.io" | "registry-1.docker.io" => "docker.io".to_string(),
                other => other.to_string(),
            }
        }
    };
    if repo.is_empty() {
        return Err(format!("image reference {s:?} has no repository; {FORM}"));
    }
    if repo.bytes().any(|b| b.is_ascii_uppercase()) {
        return Err(format!("image repository in {s:?} must be lowercase"));
    }
    if !repo.split('/').all(repo_component_ok) {
        return Err(format!("bad repository in {s:?}; {FORM}"));
    }
    let repo = if host == "docker.io" && !repo.contains('/') {
        format!("library/{repo}")
    } else {
        repo.to_string()
    };
    if host.len() + 1 + repo.len() > 255 {
        return Err(format!("image name in {s:?} is longer than 255 characters"));
    }
    let mut out = format!("{host}/{repo}");
    match (tag, digest) {
        (Some(t), _) => {
            out.push(':');
            out.push_str(t);
        }
        (None, None) => out.push_str(":latest"),
        (None, Some(_)) => {}
    }
    if let Some(d) = digest {
        out.push('@');
        out.push_str(d);
    }
    Ok(out)
}

// ───────────────────────────── event types ─────────────────────────────

/// Prefixes a `"<prefix>.*"` pattern may use (`handlers[i]`).
pub const EVENT_PREFIXES: &[&str] = &[
    "app",
    "pod",
    "machine",
    "capacity",
    "volume",
    "route",
    "run",
    "certificate",
    "usage",
    "sandbox",
];

/// A committed event type (not `daemon.*`, which are daemon-local, nor `webhook.test`,
/// which `:test` sends without committing) or a `"<prefix>.*"` pattern.
pub fn is_event_pattern(s: &str) -> bool {
    match s.strip_suffix(".*") {
        Some(prefix) => EVENT_PREFIXES.contains(&prefix),
        None => {
            crate::types::event_type::is_public(s)
                && EVENT_PREFIXES
                    .iter()
                    .any(|p| s.strip_prefix(p).is_some_and(|rest| rest.starts_with('.')))
        }
    }
}

pub(crate) fn event_pattern(path: &str, s: &str) -> Result<()> {
    if is_event_pattern(s) {
        return Ok(());
    }
    Err(bad(
        path,
        format!(
            "unknown event type {s:?}: use an event type such as \"capacity.needed\" or \"<prefix>.*\" with prefix {}",
            EVENT_PREFIXES.join(", ")
        ),
    ))
}

// ───────────────────────────── references ─────────────────────────────

/// Every secret a normalized declaration references, in document order of the normalized
/// declaration, with its path: `pod_spec.env["X"]`, `handlers[i].pod_spec.env["X"]`
/// (indices of the normalized `handlers`, sorted by event), `pod_spec.image_credentials.password`
/// and `.secret_key` (1.2.2), and a webhook's `secret`. For the
/// state machine's existence check (`invalid` at that path when missing) and for the
/// "referenced by" check of `secrets.remove`. An error about a deploy's request rewrites the
/// path to the request's own index first (`normalize::RequestOrder::path`).
pub fn secret_refs(declared: &Value) -> Vec<(String, String)> {
    let mut out = Vec::new();
    let mut from_env = |base: &str, pod: Option<&Value>| {
        for (path, name) in image_credential_refs(pod) {
            out.push((field(base, &path), name));
        }
        for group in ["env", "files"] {
            if let Some(env) = pod.and_then(|p| p.get(group)).and_then(Value::as_object) {
                for (k, v) in env {
                    if let Some(name) = v.get("secret").and_then(Value::as_str) {
                        out.push((key(&field(base, group), k), name.to_string()));
                    }
                }
            }
        }
    };
    from_env("pod_spec", declared.get("pod_spec"));
    if let Some(hs) = declared.get("handlers").and_then(Value::as_array) {
        for (i, h) in hs.iter().enumerate() {
            from_env(&format!("handlers[{i}].pod_spec"), h.get("pod_spec"));
        }
    }
    if let Some(name) = declared
        .get("secret")
        .and_then(|s| s.get("secret"))
        .and_then(Value::as_str)
    {
        out.push(("secret".into(), name.to_string()));
    }
    out
}

/// The distinct secret names a normalized declaration references, sorted.
pub fn secret_names(declared: &Value) -> Vec<String> {
    let mut names: Vec<String> = secret_refs(declared).into_iter().map(|(_, n)| n).collect();
    names.sort();
    names.dedup();
    names
}

// ───────────────────────────── diffs and changes ─────────────────────────────

/// A normalized declaration and the image pins that go with it (`resolved_images`, empty
/// for kinds without images).
#[derive(Clone, Copy, Debug)]
pub struct Pinned<'a> {
    pub declared: &'a Value,
    pub resolved_images: &'a BTreeMap<String, String>,
}

/// Fields whose object keys are data (rendered `["key"]`).
const MAP_FIELDS: &[&str] = &[
    "env",
    "files",
    "labels",
    "volumes",
    "match",
    "resolved_images",
];

fn last_field(path: &str) -> &str {
    path.rsplit('.').next().unwrap_or(path)
}

/// `"sha256:<first 12 hex of SHA-256(value)>"`: how a plain env value appears in a diff.
pub fn redact_env_value(v: &str) -> String {
    let d = aws_lc_rs::digest::digest(&aws_lc_rs::digest::SHA256, v.as_bytes());
    format!("sha256:{}", &hex::encode(d.as_ref())[..12])
}

/// A declaration subtree as a diff shows it: every plain value of an `env` map is replaced by
/// [`redact_env_value`]; secret references stay `{"secret": name}`.
pub(crate) fn redact(v: &Value, in_env: bool) -> Value {
    match v {
        Value::String(s) if in_env => Value::String(redact_env_value(s)),
        Value::Object(m) => {
            let mut out = Map::new();
            for (k, child) in m {
                let child_is_env = !in_env && (k == "env" || k == "files") && child.is_object();
                let red = if child_is_env {
                    let mut env = Map::new();
                    for (n, ev) in child.as_object().into_iter().flatten() {
                        env.insert(n.clone(), redact(ev, true));
                    }
                    Value::Object(env)
                } else if in_env {
                    // `{"secret": name}` inside env: unchanged.
                    child.clone()
                } else {
                    redact(child, false)
                };
                out.insert(k.clone(), red);
            }
            Value::Object(out)
        }
        Value::Array(a) if !in_env => Value::Array(a.iter().map(|x| redact(x, false)).collect()),
        other => other.clone(),
    }
}

/// Adds the changed leaves between `before` and `after` under `path` (`null` stands for an
/// absent side). Objects recurse by field (or by `["key"]` in a map field); lists of equal
/// length recurse by index; anything else is one leaf. Env values are redacted.
pub(crate) fn diff_into(
    out: &mut BTreeMap<String, DiffEntry>,
    path: &str,
    before: &Value,
    after: &Value,
    in_env: bool,
) {
    if before == after {
        return;
    }
    match (before, after) {
        (Value::Object(b), Value::Object(a)) if !in_env => {
            let is_map = MAP_FIELDS.contains(&last_field(path)) && !path.ends_with(']');
            let is_env = is_map && matches!(last_field(path), "env" | "files");
            let mut keys: Vec<&String> = b.keys().chain(a.keys()).collect();
            keys.sort();
            keys.dedup();
            for k in keys {
                let child = if is_map { key(path, k) } else { field(path, k) };
                diff_into(
                    out,
                    &child,
                    b.get(k).unwrap_or(&Value::Null),
                    a.get(k).unwrap_or(&Value::Null),
                    is_env,
                );
            }
        }
        (Value::Array(b), Value::Array(a)) if b.len() == a.len() && !in_env => {
            for (i, (x, y)) in b.iter().zip(a).enumerate() {
                diff_into(out, &index(path, i), x, y, false);
            }
        }
        _ => {
            out.insert(
                path.to_string(),
                DiffEntry {
                    before: redact(before, in_env),
                    after: redact(after, in_env),
                },
            );
        }
    }
}

/// Diff of the image pins: `resolved_images["<image>"]`.
pub(crate) fn diff_pins(
    out: &mut BTreeMap<String, DiffEntry>,
    before: &BTreeMap<String, String>,
    after: &BTreeMap<String, String>,
) {
    let mut keys: Vec<&String> = before.keys().chain(after.keys()).collect();
    keys.sort();
    keys.dedup();
    for k in keys {
        let b = before.get(k);
        let a = after.get(k);
        if b != a {
            out.insert(
                key("resolved_images", k),
                DiffEntry {
                    before: b.map_or(Value::Null, |s| Value::String(s.clone())),
                    after: a.map_or(Value::Null, |s| Value::String(s.clone())),
                },
            );
        }
    }
}

/// On create or remove: each top-level field of `v` with the other side `null`.
pub(crate) fn whole_fields(out: &mut BTreeMap<String, DiffEntry>, v: &Value, created: bool) {
    if let Some(m) = v.as_object() {
        for (k, child) in m {
            let red = redact(child, false);
            let (before, after) = if created {
                (Value::Null, red)
            } else {
                (red, Value::Null)
            };
            out.insert(k.clone(), DiffEntry { before, after });
        }
    }
}

fn action_of(before: bool, after: bool) -> Option<ChangeAction> {
    match (before, after) {
        (false, true) => Some(ChangeAction::Create),
        (true, true) => Some(ChangeAction::Update),
        (true, false) => Some(ChangeAction::Delete),
        (false, false) => None,
    }
}

/// The `Change` of a cron, webhook or machine scale deploy or remove:
/// `None` when nothing changed. `kind` is `cron`, `webhook` or `machine_scale`.
/// These never roll out an app's pods (`requires_rollout: false`).
pub fn decl_change(
    kind: &str,
    resource_id: &str,
    before: Option<Pinned<'_>>,
    after: Option<Pinned<'_>>,
) -> Option<Change> {
    let action = action_of(before.is_some(), after.is_some())?;
    let mut diff = BTreeMap::new();
    match (before, after) {
        (None, Some(a)) => {
            whole_fields(&mut diff, a.declared, true);
            diff_pins(&mut diff, &BTreeMap::new(), a.resolved_images);
        }
        (Some(b), None) => {
            whole_fields(&mut diff, b.declared, false);
            diff_pins(&mut diff, b.resolved_images, &BTreeMap::new());
        }
        (Some(b), Some(a)) => {
            diff_into(&mut diff, "", b.declared, a.declared, false);
            diff_pins(&mut diff, b.resolved_images, a.resolved_images);
        }
        (None, None) => {}
    }
    if diff.is_empty() {
        return None;
    }
    Some(Change {
        action,
        kind: kind.to_string(),
        resource_id: resource_id.to_string(),
        requires_rollout: false,
        diff,
    })
}
