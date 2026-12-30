//! Public declarations, storage conversion and deployment authorization.
use crate::contract::{validate, wire};
use crate::error::{Error, Result};
use crate::types::event_type;
use rusqlite::{Connection, OptionalExtension};
use serde_json::{Map, Value, json};
use std::collections::BTreeSet;

pub fn read_decl(c: &Connection, kind: &str, spec: Value) -> Result<Value> {
    let (storage, key) = if kind == "job" {
        ("cron", "cron_id")
    } else {
        (kind, "name")
    };
    let id = spec[key]
        .as_str()
        .ok_or_else(|| Error::internal("missing declaration id"))?;
    let (raw, rev): (String, i64) = c.query_row(
        "SELECT declared,revision FROM decl WHERE kind=? AND id=?",
        [storage, id],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )?;
    Ok(public(kind, serde_json::from_str(&raw)?, Some(rev as u64)))
}

fn identity(c: &Connection, key: &str) -> Result<Option<(i64, Value)>> {
    let Some((kind, id)) = key.split_once('/') else {
        return Ok(None);
    };
    let sql = match kind {
        "app" => "SELECT incarnation, declared FROM app_decl WHERE app=?",
        "job" => {
            "SELECT incarnation,declared FROM job_identity JOIN decl USING(id) WHERE kind='cron' AND id=?"
        }
        _ => return Ok(None),
    };
    let row: Option<(i64, String)> = c
        .query_row(sql, [id], |r| Ok((r.get(0)?, r.get(1)?)))
        .optional()?;
    row.map(|(i, d)| Ok((i, serde_json::from_str(&d)?)))
        .transpose()
}

pub fn deployment_grants(c: &Connection, workloads: &[String]) -> Result<wire::Labels> {
    if workloads.is_empty() {
        return Err(Error::invalid_at(
            "workloads",
            "supply at least one existing app or ordinary job",
        ));
    }
    let mut grants = wire::Labels::new();
    for (i, key) in workloads.iter().enumerate() {
        let field = format!("workloads[{i}]");
        let (incarnation, spec) = identity(c, key)?.ok_or_else(|| {
            Error::invalid_at(&field, "expected app/id or job/id of an existing workload")
        })?;
        if spec["infrastructure"] == true
            || grants
                .insert(key.clone(), incarnation.to_string())
                .is_some()
        {
            return Err(Error::invalid_at(field, "duplicate or privileged workload"));
        }
    }
    Ok(grants)
}

/// The grants of a deploy token that still give access ([`allowed`]): a workload removed,
/// recreated or made infrastructure since the token was issued is left out.
pub fn live_grants(c: &Connection, grants: &wire::Labels) -> Result<Vec<String>> {
    let mut live = Vec::new();
    for key in grants.keys() {
        match allowed(c, grants, key) {
            Ok(_) => live.push(key.clone()),
            Err(e) if e.code == crate::error::ErrorCode::Forbidden => {}
            Err(e) => return Err(e),
        }
    }
    Ok(live)
}

fn allowed(c: &Connection, grants: &wire::Labels, key: &str) -> Result<Value> {
    let deny = || Error::forbidden("workload outside token scope");
    let expected = grants.get(key).ok_or_else(deny)?;
    let (incarnation, current) = identity(c, key)?.ok_or_else(deny)?;
    if *expected != incarnation.to_string() || current["infrastructure"] == true {
        return Err(deny());
    }
    Ok(current)
}

pub fn authorize_route(
    c: &Connection,
    token: &crate::types::TokenId,
    method: &str,
    path: &str,
) -> Result<()> {
    let deny = || Error::forbidden("outside deploy scope");
    let record = crate::state::tokens::get_record(c, token)?.ok_or_else(deny)?;
    let parts: Vec<_> = path.trim_matches('/').split('/').collect();
    match (method, parts.as_slice()) {
        ("GET", ["v3", "info"]) | ("POST", ["v3", "deploy"]) => Ok(()),
        ("GET", ["v3", "apps", id] | ["v3", "apps", id, "status"]) => {
            allowed(c, &record.labels, &format!("app/{id}")).map(drop)
        }
        ("GET", ["v3", "jobs", id]) => allowed(c, &record.labels, &format!("job/{id}")).map(drop),
        // (1.2.12) What a rollback or a redeploy results in is checked where it is made.
        ("POST", ["v3", "apps", action]) => match action.rsplit_once(':') {
            Some((id, "promote" | "redeploy" | "rollback")) => {
                allowed(c, &record.labels, &format!("app/{id}")).map(drop)
            }
            _ => Err(deny()),
        },
        ("GET", ["v3", "deployments", id]) => {
            let seq = id
                .strip_prefix("d-")
                .and_then(|v| v.parse::<i64>().ok())
                .ok_or_else(deny)?;
            let (kind, resources): (String, String) = c
                .query_row(
                    "SELECT kind, resource_id FROM deployment
                     WHERE seq=? AND kind IN ('app', 'batch')",
                    [seq],
                    |r| Ok((r.get(0)?, r.get(1)?)),
                )
                .optional()?
                .ok_or_else(deny)?;
            for item in resources.split(',') {
                match kind.as_str() {
                    // A rollback or a redeploy names its app alone.
                    "app" => allowed(c, &record.labels, &format!("app/{item}"))?,
                    _ => allowed(c, &record.labels, item)?,
                };
            }
            Ok(())
        }
        _ => Err(deny()),
    }
}

pub fn authorize_deploy(
    c: &Connection,
    labels: &wire::Labels,
    kind: &str,
    id: &str,
    spec: &Value,
) -> Result<()> {
    let deny = || Error::forbidden("deployment exceeds workload scope");
    let old = allowed(c, labels, &format!("{kind}/{id}"))?;
    if validate::secret_refs(&old) != validate::secret_refs(spec) {
        return Err(deny());
    }
    // `image_credentials` stays: a deploy token may change the reference, not how it is pulled.
    let restricted = |mut v: Value| {
        if let Some(pod) = v["pod_spec"].as_object_mut() {
            for field in ["image", "command", "env", "files"] {
                pod.remove(field);
            }
        }
        v
    };
    if restricted(old) != restricted(spec.clone()) {
        return Err(deny());
    }
    Ok(())
}

pub fn field_path(path: &str) -> String {
    path.replace("pod_spec.image_credentials", "image.credentials")
        .replace("pod_spec.cpu", "reserved_cpu")
        .replace("pod_spec.memory", "reserved_memory")
        .replace("pod_spec.", "")
        .replace("cron_id", "id")
}

fn rename(m: &mut Map<String, Value>, old: &str, new: &str) {
    if let Some(v) = m.remove(old) {
        m.insert(new.into(), v);
    }
}

/// Reject private fields before converting the public declaration to its stored form.
pub fn internal(kind: &str, spec: Value) -> Result<Value> {
    let Value::Object(mut m) = spec else {
        return Err(Error::invalid_at("spec", "expected an object"));
    };
    if matches!(
        kind,
        "machine_scale" | "usage_webhook" | "updates" | "sandboxes"
    ) {
        return Ok(Value::Object(m));
    }
    let id = m
        .get("id")
        .and_then(Value::as_str)
        .filter(|v| validate::is_dns_label(v))
        .ok_or_else(|| Error::invalid_at("id", "expected a DNS label"))?
        .to_owned();
    if kind == "webhook" {
        if m.contains_key("name") {
            return Err(Error::invalid_at("name", "use id"));
        }
        rename(&mut m, "id", "name");
        return Ok(Value::Object(m));
    }
    let app = kind == "app";
    if !app && kind != "job" {
        return Err(Error::invalid_at("kind", "unknown deployment kind"));
    }
    if !m.contains_key("image") {
        return Err(Error::invalid_at("image", "required"));
    }
    for key in ["cpu", "memory", "pod_spec", "handlers", "cron_id", "app_id"] {
        if m.contains_key(key) {
            return Err(Error::invalid_at(key, "unsupported field"));
        }
    }
    let mut pod = Map::new();
    for key in [
        "image",
        "command",
        "env",
        "reserved_cpu",
        "max_cpu",
        "reserved_memory",
        "max_memory",
        "files",
        "stop_timeout",
        "requires",
    ] {
        if let Some(v) = m.remove(key) {
            pod.insert(key.into(), v);
        }
    }
    split_image(&mut pod)?;
    if pod
        .get("image")
        .and_then(Value::as_str)
        .is_some_and(|image| crate::builtin::word(image).is_some())
        && (app || m.get("infrastructure") != Some(&Value::Bool(true)))
    {
        return Err(Error::invalid_at(
            "image.builtin",
            "only for a job with infrastructure=true",
        ));
    }
    rename(&mut pod, "reserved_cpu", "cpu");
    rename(&mut pod, "reserved_memory", "memory");
    if app {
        for key in ["port", "health", "metrics_port"] {
            if let Some(v) = m.remove(key) {
                pod.insert(key.into(), v);
            }
        }
        if let Some(v) = pod.get_mut("port") {
            if v.is_null() {
                *v = json!(0);
                if pod.get("health").is_some_and(|v| !v.is_null()) {
                    return Err(Error::invalid_at("health", "requires a listener"));
                }
                if m.get("routes")
                    .and_then(Value::as_array)
                    .is_some_and(|v| !v.is_empty())
                {
                    return Err(Error::invalid_at("routes", "requires a listener"));
                }
            } else if v.as_u64() == Some(0) {
                return Err(Error::invalid_at("port", "expected 1..65535 or null"));
            }
        }
        if let Some(routes) = m.get_mut("routes").and_then(Value::as_array_mut) {
            for route in routes {
                if route.is_string() {
                    *route = json!({"domain":route});
                }
            }
        }
        if let Some(vols) = m.get("volumes").and_then(Value::as_object) {
            for (path, v) in vols {
                if v.get("type").and_then(Value::as_str).unwrap_or("ephemeral") == "ephemeral"
                    && v.get("retain").is_some()
                {
                    return Err(Error::invalid_at(
                        format!("volumes[{path:?}].retain"),
                        "ephemeral data cannot be retained",
                    ));
                }
            }
        }
    } else {
        rename(&mut m, "id", "cron_id");
        let event = m.contains_key("on");
        let schedule = m.get("schedule").is_some_and(|v| !v.is_null());
        if event {
            let pats = m["on"]
                .as_array()
                .filter(|v| !v.is_empty())
                .ok_or_else(|| Error::invalid_at("on", "provide one or more event patterns"))?;
            if schedule || m.contains_key("retries") {
                return Err(Error::invalid_at(
                    if schedule { "schedule" } else { "retries" },
                    "not applicable to event jobs",
                ));
            }
            let infra = m.get("infrastructure") == Some(&Value::Bool(true));
            // This timer belongs only to a controller job. It is not a public event
            // pattern that a webhook or another workload can subscribe to.
            if pats.iter().any(|p| p == event_type::NAT_RECONCILE) {
                if !infra || pats.len() != 1 {
                    return Err(Error::invalid_at(
                        "on",
                        "nat.reconcile must be the sole trigger of a job with infrastructure=true",
                    ));
                }
            } else {
                validate_patterns(pats, infra)?;
            }
        }
        if !schedule && m.contains_key("overlap") {
            return Err(Error::invalid_at("overlap", "only for scheduled jobs"));
        }
        if m.contains_key("timezone")
            && !m
                .get("schedule")
                .and_then(Value::as_str)
                .is_some_and(|s| s.split_whitespace().count() == 5)
        {
            return Err(Error::invalid_at(
                "timezone",
                "requires a calendar schedule",
            ));
        }
        if m.get("infrastructure") != Some(&Value::Bool(true))
            && m.get("aws_role") == Some(&Value::Bool(true))
        {
            return Err(Error::invalid_at(
                "aws_role",
                "only for a job with infrastructure=true, which runs on a controller",
            ));
        }
        if m.get("infrastructure") == Some(&Value::Bool(true)) {
            if !event {
                return Err(Error::invalid_at(
                    "infrastructure",
                    "requires an event trigger",
                ));
            }
            if pod
                .get("requires")
                .and_then(Value::as_object)
                .is_some_and(|v| !v.is_empty())
            {
                return Err(Error::invalid_at("requires", "responders use controllers"));
            }
            if m.get("connects_to")
                .and_then(Value::as_array)
                .is_some_and(|v| !v.is_empty())
            {
                return Err(Error::invalid_at(
                    "connects_to",
                    "responders cannot declare grants",
                ));
            }
        }
        if m.entry("timeout").or_insert(json!(3_600_000)).is_null() {
            return Err(Error::invalid_at("timeout", "positive duration required"));
        }
    }
    if let Some(targets) = m.get_mut("connects_to").and_then(Value::as_array_mut) {
        let mut unique = BTreeSet::new();
        for (i, t) in targets.iter().enumerate() {
            let name = t.as_str().unwrap_or("");
            let target = name.strip_suffix("/udp").unwrap_or(name);
            if !validate::is_dns_label(target) || (app && target == id) || !unique.insert(name) {
                return Err(Error::invalid_at(
                    format!("connects_to[{i}]"),
                    "expected a distinct destination or destination/udp",
                ));
            }
        }
        targets.sort_by(|a, b| a.as_str().cmp(&b.as_str()));
    }
    m.insert("pod_spec".into(), Value::Object(pod));
    Ok(Value::Object(m))
}

/// (1.2.2) `image` is a reference or `{"ref": "...", "credentials": {...}}`, or (1.2.6)
/// `{"builtin": "aws"}`, which is stored as [`crate::builtin::stored`]. The object with `ref`
/// becomes `image` and `image_credentials` of the stored pod spec. A secret in `credentials`
/// is named (`{"secret": name}`), never written: a value would stay in the history and show
/// in previews.
fn split_image(pod: &mut Map<String, Value>) -> Result<()> {
    let mut image = match pod.remove("image") {
        None => return Ok(()),
        Some(Value::String(reference)) => {
            check_reference("image", &reference)?;
            pod.insert("image".into(), Value::String(reference));
            return Ok(());
        }
        Some(Value::Object(image)) if image.contains_key("builtin") => {
            if let Some(key) = image.keys().find(|k| *k != "builtin") {
                return Err(Error::invalid_at(
                    format!("image.{key}"),
                    "not beside builtin, which names a whole image",
                ));
            }
            let stored = image["builtin"]
                .as_str()
                .and_then(crate::builtin::stored)
                .ok_or_else(|| Error::invalid_at("image.builtin", "expected \"aws\""))?;
            pod.insert("image".into(), Value::String(stored));
            return Ok(());
        }
        Some(Value::Object(image)) => image,
        Some(_) => {
            return Err(Error::invalid_at(
                "image",
                "expected an image reference string, {\"ref\": ..., \"credentials\": ...} or \
                 {\"builtin\": \"aws\"}",
            ));
        }
    };
    if let Some(key) = image.keys().find(|k| *k != "ref" && *k != "credentials") {
        return Err(Error::invalid_at(format!("image.{key}"), "unknown field"));
    }
    let reference = match image.remove("ref") {
        Some(Value::String(s)) => s,
        Some(_) => {
            return Err(Error::invalid_at(
                "image.ref",
                "expected an image reference string",
            ));
        }
        None => return Err(Error::invalid_at("image.ref", "required")),
    };
    check_reference("image.ref", &reference)?;
    pod.insert("image".into(), Value::String(reference));
    let credentials = match image.remove("credentials") {
        None | Some(Value::Null) => return Ok(()),
        Some(Value::Object(c)) => c,
        Some(_) => {
            return Err(Error::invalid_at(
                "image.credentials",
                "expected {\"type\": \"login\" | \"aws_iam\", ...}",
            ));
        }
    };
    match credentials.get("type").and_then(Value::as_str) {
        Some("login" | "aws_iam") => {}
        _ => {
            return Err(Error::invalid_at(
                "image.credentials.type",
                "expected \"login\" or \"aws_iam\"",
            ));
        }
    }
    for secret in ["password", "secret_key"] {
        if credentials
            .get(secret)
            .is_some_and(|v| !v.is_null() && !v.is_object())
        {
            return Err(Error::invalid_at(
                format!("image.credentials.{secret}"),
                "must be a secret reference {\"secret\": name}, never the value itself",
            ));
        }
    }
    pod.insert("image_credentials".into(), Value::Object(credentials));
    Ok(())
}

/// The stored form of a built-in image is not a reference anybody may write.
pub(crate) fn check_reference(path: &str, reference: &str) -> Result<()> {
    if crate::builtin::word(reference).is_some() {
        return Err(Error::invalid_at(
            path,
            "expected an image reference; a built-in image is {\"builtin\": \"aws\"}",
        ));
    }
    Ok(())
}

pub fn validate_patterns(patterns: &[Value], infra: bool) -> Result<()> {
    let mut seen = BTreeSet::new();
    for (i, p) in patterns.iter().enumerate() {
        let pattern = p.as_str().unwrap_or("");
        let path = format!("on[{i}]");
        validate::event_pattern(&path, pattern)?;
        if infra
            && !matches!(
                pattern,
                "capacity.*"
                    | "capacity.needed"
                    | "machine.idle"
                    | "machine.lost"
                    | "volume.*"
                    | "volume.create"
                    | "volume.attach"
                    | "volume.detach"
                    | "volume.delete"
                    | "volume.resize"
            )
        {
            return Err(Error::invalid_at(
                path,
                "not an actionable infrastructure event",
            ));
        }
        if seen
            .iter()
            .any(|prev: &&str| matches_event(prev, pattern) || matches_event(pattern, prev))
        {
            return Err(Error::invalid_at(path, "overlaps another event pattern"));
        }
        seen.insert(pattern);
    }
    Ok(())
}

pub fn matches_event(pattern: &str, event: &str) -> bool {
    pattern == event
        || pattern
            .strip_suffix('*')
            .is_some_and(|p| event.starts_with(p))
}

pub fn public(kind: &str, mut spec: Value, version: Option<u64>) -> Value {
    let Some(m) = spec.as_object_mut() else {
        return spec;
    };
    if let Some(v) = version {
        m.insert("version".into(), json!(v));
    }
    if kind == "webhook" {
        rename(m, "name", "id");
        return spec;
    }
    if let Some(Value::Object(mut pod)) = m.remove("pod_spec") {
        if let Some(credentials) = pod.remove("image_credentials").filter(|c| !c.is_null())
            && let Some(reference) = pod.remove("image")
        {
            pod.insert(
                "image".into(),
                json!({"ref": reference, "credentials": credentials}),
            );
        }
        if let Some(image) = pod.get_mut("image") {
            public_image(image);
        }
        rename(&mut pod, "cpu", "reserved_cpu");
        rename(&mut pod, "memory", "reserved_memory");
        if kind == "job" {
            for f in ["port", "metrics_port", "health"] {
                pod.remove(f);
            }
            rename(m, "cron_id", "id");
            m.remove("app_id");
            if m.get("on")
                .and_then(Value::as_array)
                .is_none_or(|v| v.is_empty())
            {
                m.remove("on");
            } else {
                m.remove("retries");
            }
            if m.get("schedule").is_none_or(Value::is_null) {
                m.remove("overlap");
            }
            if !m
                .get("schedule")
                .and_then(Value::as_str)
                .is_some_and(|s| s.split_whitespace().count() == 5)
            {
                m.remove("timezone");
            }
        } else if pod.get("port").and_then(Value::as_u64) == Some(0) {
            pod.insert("port".into(), Value::Null);
        }
        m.extend(pod);
    }
    m.remove("handlers");
    if let Some(vs) = m.get_mut("volumes").and_then(Value::as_object_mut) {
        for v in vs.values_mut() {
            if v["type"] == "ephemeral"
                && let Some(obj) = v.as_object_mut()
            {
                obj.remove("retain");
            }
        }
    }
    spec
}

/// A stored built-in image as it was declared; any other value stays.
pub(crate) fn public_image(image: &mut Value) {
    if let Some(name) = image.as_str().and_then(crate::builtin::word) {
        *image = json!({"builtin": name});
    }
}

pub fn check_files(
    files: &std::collections::BTreeMap<String, wire::EnvValue>,
    mounts: &[&str],
) -> Result<()> {
    let mut size = 0;
    let mut paths = mounts.to_vec();
    for (path, value) in files {
        let field = format!("files[{path:?}]");
        if !path.starts_with('/')
            || path.contains('\\')
            || path.chars().any(char::is_control)
            || path
                .split('/')
                .skip(1)
                .any(|s| matches!(s, "" | "." | ".."))
            || [
                "/dev",
                "/proc",
                "/sys",
                "/etc/hosts",
                "/etc/hostname",
                "/etc/resolv.conf",
            ]
            .into_iter()
            .chain(paths.iter().copied())
            .any(|base| {
                std::path::Path::new(path).starts_with(base)
                    || std::path::Path::new(base).starts_with(path)
            })
        {
            return Err(Error::invalid_at(
                field,
                "invalid, reserved or overlapping mount path",
            ));
        }
        match value {
            wire::EnvValue::Plain(s) => size += s.len(),
            wire::EnvValue::Secret(s) => validate::dns_label(&field, &s.secret, "secret name")?,
        }
        if size > 1_048_576 {
            return Err(Error::invalid_at(field, "embedded files exceed 1 MiB"));
        }
        paths.push(path.as_str());
    }
    Ok(())
}
