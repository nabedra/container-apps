//! Admission of blueprints and resource specs (EDGE-010, EDGE-012, EDGE-013, EDGE-023,
//! PYCOR-006). `PUT /v1/blueprint`, `POST /v1/blueprint/plan` and every resource write run
//! their document through here before anything is proposed, so a refused document commits
//! nothing and plan refuses exactly what apply refuses.
//!
//! Two passes:
//! - the document alone ([`parse`], [`blueprint`], [`resource`]): unknown fields at any depth,
//!   JSON types, names, durations, sizes, CPU numbers, ports, health checks, cron schedules
//!   and zones, and conflicts inside one entry (duplicate ports, requests above limits,
//!   inverted bounds). Each problem names its JSON path.
//! - the committed state the write would leave ([`references`]): dangling references,
//!   `depends_on` cycles, route claims. Only problems the write introduces are reported, so
//!   an inconsistency committed by an older build never blocks unrelated writes.
//!
//! Replicated `apply` keeps its original grammar, so replaying an older log never refuses an
//! entry an older build accepted.

use crate::error::{Error, Result};
use crate::types::*;
use serde_json::Value;
use std::collections::{BTreeMap, BTreeSet};

pub(crate) type Key = (Kind, String, String);
pub(crate) type Rows = BTreeMap<Key, Value>;

#[derive(Default)]
struct Problems(Vec<String>);

impl Problems {
    fn err(&mut self, path: &str, msg: impl std::fmt::Display) {
        self.0.push(if path.is_empty() {
            msg.to_string()
        } else {
            format!("{path}: {msg}")
        });
    }

    fn into_result(self) -> Result<()> {
        let mut all = self.0;
        match all.len() {
            0 => Ok(()),
            1 => Err(Error::invalid(all.remove(0))),
            n => Err(Error::invalid(format!("{n} problems: {}", all.join("; ")))),
        }
    }
}

fn field(path: &str, name: &str) -> String {
    if path.is_empty() {
        name.to_string()
    } else {
        format!("{path}.{name}")
    }
}

fn index(path: &str, n: usize) -> String {
    format!("{path}[{n}]")
}

// ───────────────────────────── parsing ─────────────────────────────

/// Keys a type leaves out when they hold their default; an input naming them with that
/// default is not an unknown field.
const SKIPPED_WHEN_DEFAULT: &[&str] = &["app", "name", "stopped", "paused"];

/// Deserialises `raw` as `T`. A wrong JSON type and every field `T` does not know, at any
/// depth, is refused with its JSON path (prefixed with `root`).
pub(crate) fn parse<T>(raw: &Value, root: &str) -> Result<T>
where
    T: serde::de::DeserializeOwned + serde::Serialize,
{
    let typed: T = serde_path_to_error::deserialize(raw).map_err(|e| {
        let inner = e.path().to_string();
        let at = match (root.is_empty(), inner.as_str()) {
            (_, ".") => root.to_string(),
            (true, _) => inner,
            (false, s) if s.starts_with('[') => format!("{root}{s}"),
            (false, s) => format!("{root}.{s}"),
        };
        let at = if at.is_empty() { "body".into() } else { at };
        Error::invalid(format!("{at}: {}", e.inner()))
    })?;
    let known = serde_json::to_value(&typed).map_err(Error::internal)?;
    let mut p = Problems::default();
    unknown_fields(raw, &known, root, &mut p);
    p.into_result()?;
    Ok(typed)
}

fn unknown_fields(input: &Value, known: &Value, path: &str, p: &mut Problems) {
    match (input, known) {
        (Value::Object(given), Value::Object(kept)) => {
            for (key, value) in given {
                let at = field(path, key);
                match kept.get(key) {
                    Some(k) => unknown_fields(value, k, &at, p),
                    None if SKIPPED_WHEN_DEFAULT.contains(&key.as_str())
                        && matches!(value, Value::Null | Value::Bool(false)) => {}
                    None => p.err(&at, "unknown field"),
                }
            }
        }
        (Value::Array(given), Value::Array(kept)) => {
            for (n, (g, k)) in given.iter().zip(kept).enumerate() {
                unknown_fields(g, k, &index(path, n), p);
            }
        }
        _ => {}
    }
}

// ───────────────────────────── values ─────────────────────────────

/// A DNS label: names end up in instance ids, container names and DNS names.
pub(crate) fn valid_name(name: &str) -> bool {
    name.len() <= 63
        && name.as_bytes().first().is_some_and(u8::is_ascii_lowercase)
        && name
            .bytes()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
        && !name.ends_with('-')
}

fn name(p: &mut Problems, path: &str, n: &str) {
    if !valid_name(n) {
        p.err(
            path,
            format!(
                "bad name {n:?}: 1–63 lower-case letters, digits and '-', starting with a letter and ending with a letter or digit"
            ),
        );
    }
}

/// `positive`: zero is refused too (an interval, a timeout).
fn duration(p: &mut Problems, path: &str, s: &str, positive: bool) {
    match parse_duration(s) {
        Ok(d) if positive && d.is_zero() => {
            p.err(path, format!("duration {s:?} must be greater than zero"))
        }
        Ok(_) => {}
        Err(_) => p.err(
            path,
            format!("bad duration {s:?}: a whole number with a unit (ms, s, m, h, d)"),
        ),
    }
}

fn size(p: &mut Problems, path: &str, s: Option<&str>) -> Option<u64> {
    let s = s?;
    match parse_bytes(s) {
        Ok(n) => Some(n),
        Err(_) => {
            p.err(
                path,
                format!(
                    "bad size {s:?}: a byte count or a number with K, M, G, T, Ki, Mi, Gi or Ti"
                ),
            );
            None
        }
    }
}

fn cpu(p: &mut Problems, path: &str, c: Option<f64>) -> Option<f64> {
    let c = c?;
    if c.is_finite() && c >= 0.0 {
        Some(c)
    } else {
        p.err(
            path,
            format!("cpu must be a finite non-negative number of cores, got {c}"),
        );
        None
    }
}

fn port(p: &mut Problems, path: &str, n: u16) {
    if n == 0 {
        p.err(path, "bad port 0: a port is 1 to 65535");
    }
}

fn capacity(p: &mut Problems, path: &str, c: &Capacity) {
    cpu(p, &field(path, "cpu"), c.cpu);
    size(p, &field(path, "memory"), c.memory.as_deref());
    size(p, &field(path, "disk"), c.disk.as_deref());
}

fn resources(p: &mut Problems, path: &str, r: &Resources) {
    let simple_cpu = cpu(p, &field(path, "cpu"), r.cpu);
    let simple_memory = size(p, &field(path, "memory"), r.memory.as_deref());
    size(p, &field(path, "disk"), r.disk.as_deref());
    let mut side = |c: &Option<Capacity>, at: &str| -> (Option<f64>, Option<u64>) {
        let Some(c) = c else {
            return (None, None);
        };
        let at = field(path, at);
        let cores = cpu(p, &field(&at, "cpu"), c.cpu);
        let memory = size(p, &field(&at, "memory"), c.memory.as_deref());
        size(p, &field(&at, "disk"), c.disk.as_deref());
        (cores, memory)
    };
    let (request_cpu, request_memory) = side(&r.requests, "requests");
    let (limit_cpu, limit_memory) = side(&r.limits, "limits");
    let pick = |explicit: Option<f64>, at: &'static str| {
        explicit
            .map(|v| (v, at))
            .or_else(|| simple_cpu.map(|v| (v, "cpu")))
    };
    if let (Some((rq, rp)), Some((lm, lp))) = (
        pick(request_cpu, "requests.cpu"),
        pick(limit_cpu, "limits.cpu"),
    ) && rq > lm
    {
        p.err(
            &field(path, rp),
            format!(
                "cpu requests ({rq}) are above limits ({lm}) at {}",
                field(path, lp)
            ),
        );
    }
    let pick = |explicit: Option<u64>, at: &'static str| {
        explicit
            .map(|v| (v, at))
            .or_else(|| simple_memory.map(|v| (v, "memory")))
    };
    if let (Some((rq, rp)), Some((lm, lp))) = (
        pick(request_memory, "requests.memory"),
        pick(limit_memory, "limits.memory"),
    ) && rq > lm
    {
        p.err(
            &field(path, rp),
            format!(
                "memory requests ({rq} bytes) are above limits ({lm} bytes) at {}",
                field(path, lp)
            ),
        );
    }
}

fn env(p: &mut Problems, path: &str, env: &Env) {
    // Linux limits each execve string. The separator and terminating NUL count.
    const ENTRY_BYTES: usize = 131_072;
    for (k, v) in env {
        let at = format!("{}[{k:?}]", field(path, "env"));
        if k.is_empty() || k.contains('=') || k.contains('\0') {
            p.err(&at, "invalid environment variable name");
        } else if v.contains('\0') {
            p.err(&at, "environment value must be text without NUL");
        } else if k.len() + v.len() + 2 > ENTRY_BYTES {
            p.err(
                &at,
                format!("environment entry exceeds {ENTRY_BYTES} bytes including separator and terminator"),
            );
        }
    }
}

fn health(p: &mut Problems, path: &str, h: &HealthCheck) {
    match &h.probe {
        Probe::Http {
            path: http,
            port: n,
        } => {
            if !http.starts_with('/') {
                p.err(
                    &field(path, "path"),
                    format!("http check path must start with '/', got {http:?}"),
                );
            }
            if let Some(n) = n {
                port(p, &field(path, "port"), *n);
            }
        }
        Probe::Tcp { port: n } => port(p, &field(path, "port"), *n),
        Probe::Exec { command } => {
            if command.is_empty() {
                p.err(&field(path, "command"), "an exec check needs a command");
            }
        }
    }
    duration(p, &field(path, "interval"), &h.interval, true);
    duration(p, &field(path, "timeout"), &h.timeout, true);
    if h.retries == 0 {
        p.err(&field(path, "retries"), "retries must be at least 1");
    }
}

fn mounts(p: &mut Problems, path: &str, mounts: &[Mount]) {
    for (n, m) in mounts.iter().enumerate() {
        let at = index(&field(path, "mounts"), n);
        if m.volume.is_empty() {
            p.err(&field(&at, "volume"), "a mount names a volume");
        }
        if !m.path.starts_with('/') {
            p.err(
                &field(&at, "path"),
                format!("mount path must be absolute, got {:?}", m.path),
            );
        }
    }
}

fn placement(p: &mut Problems, path: &str, pl: &Placement) {
    for (n, c) in pl.cells.iter().flatten().enumerate() {
        if c.is_empty() {
            p.err(&index(&field(path, "cells"), n), "a cell name is required");
        }
    }
}

// ───────────────────────────── entries ─────────────────────────────

fn pod(p: &mut Problems, path: &str, pod: &Pod) {
    name(p, &field(path, "name"), &pod.name);
    if pod.image.trim().is_empty() {
        p.err(&field(path, "image"), "image is required");
    }
    let replicas = pod
        .autoscaling
        .as_ref()
        .map_or(pod.replicas, |policy| pod.replicas.max(policy.max_replicas));
    if valid_name(&pod.name)
        && let Err(e) = check_replica_names(&pod.name, replicas)
    {
        p.err(&field(path, "replicas"), e.message);
    }
    env(p, path, &pod.env);
    if let Some(r) = &pod.resources {
        resources(p, &field(path, "resources"), r);
    }
    if let Some(pl) = &pod.placement {
        placement(p, &field(path, "placement"), pl);
    }
    let mut seen: BTreeMap<u16, usize> = BTreeMap::new();
    for (n, port_number) in pod.ports.iter().enumerate() {
        let at = index(&field(path, "ports"), n);
        port(p, &at, *port_number);
        if let Some(first) = seen.insert(*port_number, n) {
            p.err(
                &at,
                format!(
                    "port {port_number}/tcp is declared twice: {} and {at}",
                    index(&field(path, "ports"), first)
                ),
            );
        }
    }
    mounts(p, path, &pod.mounts);
    for (n, d) in pod.depends_on.iter().enumerate() {
        if d == &pod.name {
            p.err(
                &index(&field(path, "depends_on"), n),
                format!("depends_on cycle: pod {d:?} depends on itself"),
            );
        }
    }
    for (what, check) in [
        ("startup", &pod.startup),
        ("readiness", &pod.readiness),
        ("liveness", &pod.liveness),
    ] {
        if let Some(h) = check {
            health(p, &field(path, what), h);
        }
    }
    if let Some(l) = &pod.lifecycle {
        let at = field(path, "lifecycle");
        duration(p, &field(&at, "grace_period"), &l.grace_period, false);
        duration(p, &field(&at, "drain_timeout"), &l.drain_timeout, false);
    }
    if let Some(a) = &pod.autoscaling {
        let at = field(path, "autoscaling");
        if a.min_replicas > a.max_replicas {
            p.err(
                &field(&at, "min_replicas"),
                format!(
                    "min_replicas {} is above {} {}",
                    a.min_replicas,
                    field(&at, "max_replicas"),
                    a.max_replicas
                ),
            );
        }
        duration(p, &field(&at, "cooldown"), &a.cooldown, false);
        if let Some(t) = &a.idle_timeout {
            duration(p, &field(&at, "idle_timeout"), t, false);
        }
        for (n, m) in a.metrics.iter().enumerate() {
            if let Metric::Custom { name: metric, .. } = m
                && metric.is_empty()
            {
                p.err(
                    &field(&index(&field(&at, "metrics"), n), "name"),
                    "a custom metric needs a name",
                );
            }
        }
    }
}

fn volume(p: &mut Problems, path: &str, v: &Volume) {
    name(p, &field(path, "name"), &v.name);
    size(p, &field(path, "size"), v.size.as_deref());
    if v.driver.name == "hostpath"
        && !v
            .driver
            .config
            .get("path")
            .is_some_and(|x| x.starts_with('/'))
    {
        p.err(
            &field(path, "driver"),
            "the hostpath driver needs an absolute path",
        );
    }
}

/// `"pod:port"`.
fn route_target(target: &str) -> Option<(&str, u16)> {
    let (pod, n) = target.rsplit_once(':')?;
    if !valid_name(pod) || n.is_empty() || n.len() > 5 || !n.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    let n: u16 = n.parse().ok()?;
    (n > 0).then_some((pod, n))
}

fn route(p: &mut Problems, path: &str, r: &Route) {
    name(p, &field(path, "name"), &r.name);
    if r.domain.trim().is_empty() {
        p.err(&field(path, "domain"), "a route needs a domain");
    }
    if route_target(&r.target).is_none() {
        p.err(
            &field(path, "target"),
            format!(
                "target {:?} is not \"pod:port\" with a port from 1 to 65535",
                r.target
            ),
        );
    }
    if !r.path.starts_with('/') {
        p.err(
            &field(path, "path"),
            format!("path must start with '/', got {:?}", r.path),
        );
    }
}

fn job(p: &mut Problems, path: &str, j: &Job) {
    name(p, &field(path, "name"), &j.name);
    if j.image.trim().is_empty() {
        p.err(&field(path, "image"), "image is required");
    }
    if let Some(t) = &j.timeout {
        duration(p, &field(path, "timeout"), t, true);
    }
    if let Some(r) = &j.resources {
        resources(p, &field(path, "resources"), r);
    }
    env(p, path, &j.env);
    mounts(p, path, &j.mounts);
}

fn cron(p: &mut Problems, path: &str, c: &Cron) {
    name(p, &field(path, "name"), &c.name);
    if c.job.is_empty() {
        p.err(&field(path, "job"), "a cron names a job");
    }
    let tz = if c.timezone.is_empty() {
        "UTC"
    } else {
        &c.timezone
    };
    if tz.parse::<chrono_tz::Tz>().is_err() {
        p.err(
            &field(path, "timezone"),
            format!("unknown IANA time zone {:?}", c.timezone),
        );
        return;
    }
    match crate::jobs::next_after(&c.schedule, tz, now_ms()) {
        Ok(Some(_)) => {}
        Ok(None) => p.err(
            &field(path, "schedule"),
            format!("cron schedule {:?} never occurs", c.schedule),
        ),
        Err(e) => p.err(&field(path, "schedule"), e.message),
    }
}

fn connection_end(p: &mut Problems, path: &str, end: &str) {
    let (app, pod) = match end.split_once('/') {
        Some((a, b)) => (a, Some(b)),
        None => (end, None),
    };
    if !valid_name(app) || pod.is_some_and(|x| !valid_name(x)) {
        p.err(path, format!("{end:?} is not \"app\" or \"app/pod\""));
    }
}

fn connection(p: &mut Problems, path: &str, c: &Connection) {
    connection_end(p, &field(path, "source"), &c.source);
    connection_end(p, &field(path, "target"), &c.target);
    for (n, x) in c.ports.iter().enumerate() {
        port(p, &index(&field(path, "ports"), n), *x);
    }
    if let Some(n) = &c.name
        && (n.is_empty()
            || n.len() > 300
            || n.chars().any(|ch| ch.is_control() || ch.is_whitespace()))
    {
        p.err(&field(path, "name"), "bad connection name");
    }
}

fn registry(p: &mut Problems, path: &str, r: &Registry) {
    name(p, &field(path, "name"), &r.name);
    if r.url.trim().is_empty() {
        p.err(&field(path, "url"), "a registry needs a url");
    }
    if let Some(a) = &r.auth
        && a.password.secret.is_empty()
    {
        p.err(
            &field(path, "auth.password.secret"),
            "a secret name is required",
        );
    }
}

fn webhook(p: &mut Problems, path: &str, w: &Webhook) {
    name(p, &field(path, "name"), &w.name);
    if let Err(e) = super::admin::check_webhook(&mut w.clone()) {
        p.err(path, e.message);
    }
}

fn machine_autoscaling(p: &mut Problems, path: &str, a: &MachineAutoscaling) {
    name(p, &field(path, "name"), &a.name);
    // `max_machines: 0` (the default) sets no upper bound (`state::capacity`).
    if a.max_machines > 0 && a.min_machines > a.max_machines {
        p.err(
            &field(path, "min_machines"),
            format!(
                "min_machines {} is above {} {}",
                a.min_machines,
                field(path, "max_machines"),
                a.max_machines
            ),
        );
    }
    duration(p, &field(path, "idle_timeout"), &a.idle_timeout, false);
    for (what, hook) in [("on_expand", &a.on_expand), ("on_shrink", &a.on_shrink)] {
        if let Some(w) = hook
            && let Err(e) = super::admin::check_webhook(&mut w.clone())
        {
            p.err(&field(path, what), e.message);
        }
    }
}

fn app_fields(p: &mut Problems, path: &str, a: &App) {
    name(p, &field(path, "name"), &a.name);
    env(p, path, &a.env);
    for (k, s) in &a.secrets {
        let at = format!("{}[{k:?}]", field(path, "secrets"));
        if k.is_empty() || k.contains('=') || k.contains('\0') {
            p.err(&at, "invalid environment variable name");
        }
        if s.is_empty() {
            p.err(&at, "a secret name is required");
        }
    }
    placement(p, &field(path, "placement"), &a.placement);
    if let Some(q) = &a.resources {
        capacity(p, &field(path, "resources"), q);
    }
}

fn app(p: &mut Problems, path: &str, a: &App) {
    app_fields(p, path, a);
    for (n, x) in a.pods.iter().enumerate() {
        pod(p, &index(&field(path, "pods"), n), x);
    }
    for (n, x) in a.volumes.iter().enumerate() {
        volume(p, &index(&field(path, "volumes"), n), x);
    }
    for (n, x) in a.connections.iter().enumerate() {
        connection(p, &index(&field(path, "connections"), n), x);
    }
    for (n, x) in a.routes.iter().enumerate() {
        route(p, &index(&field(path, "routes"), n), x);
    }
    for (n, x) in a.jobs.iter().enumerate() {
        job(p, &index(&field(path, "jobs"), n), x);
    }
    for (n, x) in a.crons.iter().enumerate() {
        cron(p, &index(&field(path, "crons"), n), x);
    }
}

fn top_app(p: &mut Problems, path: &str, app: &Option<String>) {
    if let Some(a) = app {
        name(p, &field(path, "app"), a);
    }
}

/// Every check of a blueprint that needs no committed state. `root` prefixes each path.
pub(crate) fn blueprint(bp: &Blueprint, root: &str) -> Result<()> {
    let mut p = Problems::default();
    let at = |what: &str, n: usize| index(&field(root, what), n);
    for (n, x) in bp.cells.iter().enumerate() {
        name(&mut p, &field(&at("cells", n), "name"), &x.name);
    }
    for (n, x) in bp.apps.iter().enumerate() {
        app(&mut p, &at("apps", n), x);
    }
    for (n, x) in bp.connections.iter().enumerate() {
        connection(&mut p, &at("connections", n), x);
    }
    for (n, x) in bp.routes.iter().enumerate() {
        top_app(&mut p, &at("routes", n), &x.app);
        route(&mut p, &at("routes", n), x);
    }
    for (n, x) in bp.volumes.iter().enumerate() {
        top_app(&mut p, &at("volumes", n), &x.app);
        volume(&mut p, &at("volumes", n), x);
    }
    for (n, x) in bp.registries.iter().enumerate() {
        registry(&mut p, &at("registries", n), x);
    }
    for (n, x) in bp.webhooks.iter().enumerate() {
        webhook(&mut p, &at("webhooks", n), x);
    }
    for (n, x) in bp.autoscaling.iter().enumerate() {
        machine_autoscaling(&mut p, &at("autoscaling", n), x);
    }
    for (n, x) in bp.jobs.iter().enumerate() {
        top_app(&mut p, &at("jobs", n), &x.app);
        job(&mut p, &at("jobs", n), x);
    }
    for (n, x) in bp.crons.iter().enumerate() {
        top_app(&mut p, &at("crons", n), &x.app);
        cron(&mut p, &at("crons", n), x);
    }
    p.into_result()?;
    // Duplicate entries and crons naming a job missing from the document.
    crate::state::flatten_blueprint(bp).map(|_| ())
}

/// Parses and checks one resource body of `kind` (the body of a resource `PUT` or `POST`).
/// `path_name` fills an omitted name, as the route does.
pub(crate) fn resource(kind: Kind, path_name: Option<&str>, raw: &Value) -> Result<()> {
    let mut p = Problems::default();
    let fill = |n: &mut String| {
        if n.is_empty()
            && let Some(x) = path_name
        {
            *n = x.to_string();
        }
    };
    match kind {
        Kind::Cell => {
            let mut c: Cell = parse(raw, "")?;
            fill(&mut c.name);
            name(&mut p, "name", &c.name);
        }
        Kind::App => {
            let mut a: App = parse(raw, "")?;
            fill(&mut a.name);
            app(&mut p, "", &a);
        }
        Kind::Pod => {
            let mut x: Pod = parse(raw, "")?;
            fill(&mut x.name);
            pod(&mut p, "", &x);
        }
        Kind::Volume => {
            let mut x: Volume = parse(raw, "")?;
            fill(&mut x.name);
            volume(&mut p, "", &x);
        }
        Kind::Route => {
            let mut x: Route = parse(raw, "")?;
            fill(&mut x.name);
            route(&mut p, "", &x);
        }
        Kind::Job => {
            let mut x: Job = parse(raw, "")?;
            fill(&mut x.name);
            job(&mut p, "", &x);
        }
        Kind::Cron => {
            let mut x: Cron = parse(raw, "")?;
            fill(&mut x.name);
            cron(&mut p, "", &x);
        }
        Kind::Connection => {
            let x: Connection = parse(raw, "")?;
            connection(&mut p, "", &x);
        }
        Kind::Registry => {
            let mut x: Registry = parse(raw, "")?;
            fill(&mut x.name);
            registry(&mut p, "", &x);
        }
        Kind::Webhook => {
            let mut x: Webhook = parse(raw, "")?;
            fill(&mut x.name);
            webhook(&mut p, "", &x);
        }
        Kind::Autoscaling => {
            let mut x: MachineAutoscaling = parse(raw, "")?;
            fill(&mut x.name);
            machine_autoscaling(&mut p, "", &x);
        }
        Kind::Role | Kind::Cluster => {}
    }
    p.into_result()
}

// ───────────────────────────── references ─────────────────────────────

/// The committed rows `desired` would leave: `desired` written over `committed`, and with
/// `prune` every omitted row removed except a retained volume (as `apply` does).
pub(crate) fn merged(committed: &Rows, desired: &Rows, prune: bool) -> Rows {
    let mut out = committed.clone();
    if prune {
        out.retain(|k, v| {
            desired.contains_key(k)
                || (k.0 == Kind::Volume && v.get("retain").and_then(Value::as_bool).unwrap_or(true))
        });
    }
    for (k, v) in desired {
        out.insert(k.clone(), v.clone());
    }
    out
}

/// Refuses `after` when it holds a dangling reference, a `depends_on` cycle or a route claim
/// conflict that `before` (the committed state) does not already hold.
pub(crate) fn references(before: &Rows, after: &Rows, secrets: &BTreeSet<String>) -> Result<()> {
    let old: BTreeSet<String> = reference_problems(before, secrets).into_iter().collect();
    let mut p = Problems::default();
    for e in reference_problems(after, secrets) {
        if !old.contains(&e) {
            p.0.push(e);
        }
    }
    p.into_result()
}

fn who(kind: Kind, app: &str, name: &str) -> String {
    if app.is_empty() {
        format!("{} {name:?}", kind.as_str())
    } else {
        format!("{} {:?}", kind.as_str(), format!("{app}/{name}"))
    }
}

fn reference_problems(rows: &Rows, secrets: &BTreeSet<String>) -> Vec<String> {
    let has =
        |k: Kind, app: &str, name: &str| rows.contains_key(&(k, app.to_string(), name.to_string()));
    let mut out = Vec::new();
    let cells = |out: &mut Vec<String>, at: &str, pl: Option<&Placement>| {
        for c in pl.and_then(|pl| pl.cells.as_ref()).into_iter().flatten() {
            if !has(Kind::Cell, "", c) {
                out.push(format!("{at}: cell {c:?} does not exist"));
            }
        }
    };
    let volume_mounts = |out: &mut Vec<String>, at: &str, app: &str, mounts: &[Mount]| {
        for (n, m) in mounts.iter().enumerate() {
            if !has(Kind::Volume, app, &m.volume) && !has(Kind::Volume, "", &m.volume) {
                out.push(format!(
                    "{at} mounts[{n}].volume: volume {:?} does not exist in app {app:?}",
                    m.volume
                ));
            }
        }
    };
    let pod_spec = |app: &str, pod: &str| -> Option<Pod> {
        rows.get(&(Kind::Pod, app.to_string(), pod.to_string()))
            .and_then(|v| serde_json::from_value(v.clone()).ok())
    };
    let mut graph: BTreeMap<&str, BTreeMap<&str, Vec<String>>> = BTreeMap::new();
    let mut claims: BTreeMap<(String, String), String> = BTreeMap::new();
    for ((kind, app, name), spec) in rows {
        let spec = spec.clone();
        let at = who(*kind, app, name);
        match kind {
            Kind::App => {
                let Ok(a) = serde_json::from_value::<App>(spec) else {
                    continue;
                };
                for (env, s) in &a.secrets {
                    if !secrets.contains(s) {
                        out.push(format!("{at} secrets[{env:?}]: secret {s:?} is not set"));
                    }
                }
                cells(
                    &mut out,
                    &format!("{at} placement.cells"),
                    Some(&a.placement),
                );
            }
            Kind::Pod => {
                let Ok(x) = serde_json::from_value::<Pod>(spec) else {
                    continue;
                };
                if !has(Kind::App, "", app) {
                    out.push(format!("{at}: app {app:?} does not exist"));
                }
                volume_mounts(&mut out, &at, app, &x.mounts);
                for (n, d) in x.depends_on.iter().enumerate() {
                    if d != name && !has(Kind::Pod, app, d) {
                        out.push(format!(
                            "{at} depends_on[{n}]: pod {d:?} does not exist in app {app:?}"
                        ));
                    }
                }
                cells(
                    &mut out,
                    &format!("{at} placement.cells"),
                    x.placement.as_ref(),
                );
                graph
                    .entry(app.as_str())
                    .or_default()
                    .insert(name.as_str(), x.depends_on.clone());
            }
            Kind::Job => {
                let Ok(x) = serde_json::from_value::<Job>(spec) else {
                    continue;
                };
                volume_mounts(&mut out, &at, app, &x.mounts);
            }
            Kind::Cron => {
                let Ok(x) = serde_json::from_value::<Cron>(spec) else {
                    continue;
                };
                if !has(Kind::Job, app, &x.job) {
                    out.push(format!(
                        "{at} job: job {:?} does not exist in app {app:?}",
                        x.job
                    ));
                }
            }
            Kind::Route => {
                let Ok(x) = serde_json::from_value::<Route>(spec) else {
                    continue;
                };
                if let Some((pod, n)) = route_target(&x.target) {
                    match pod_spec(app, pod) {
                        None => out.push(format!(
                            "{at} target: pod {pod:?} does not exist in app {app:?}"
                        )),
                        Some(target) if !target.ports.contains(&n) => out.push(format!(
                            "{at} target: pod {:?} does not declare port {n} (ports {:?})",
                            format!("{app}/{pod}"),
                            target.ports
                        )),
                        Some(_) => {}
                    }
                }
                let claim = (x.domain.to_ascii_lowercase(), x.path.clone());
                match claims.get(&claim) {
                    Some(first) => out.push(format!(
                        "{first} and {at} both claim domain {:?} path {:?}",
                        claim.0, claim.1
                    )),
                    None => {
                        claims.insert(claim, at.clone());
                    }
                }
            }
            Kind::Connection => {
                let Ok(x) = serde_json::from_value::<Connection>(spec) else {
                    continue;
                };
                for (what, end) in [("source", &x.source), ("target", &x.target)] {
                    let (a, pod) = match end.split_once('/') {
                        Some((a, b)) => (a, Some(b)),
                        None => (end.as_str(), None),
                    };
                    if !has(Kind::App, "", a) {
                        out.push(format!("{at} {what}: app {a:?} does not exist"));
                    } else if let Some(pod) = pod
                        && !has(Kind::Pod, a, pod)
                    {
                        out.push(format!("{at} {what}: pod {end:?} does not exist"));
                    }
                }
            }
            Kind::Registry => {
                let Ok(x) = serde_json::from_value::<Registry>(spec) else {
                    continue;
                };
                if let Some(a) = &x.auth
                    && !secrets.contains(&a.password.secret)
                {
                    out.push(format!(
                        "{at} auth.password.secret: secret {:?} is not set",
                        a.password.secret
                    ));
                }
            }
            Kind::Webhook => {
                let Ok(x) = serde_json::from_value::<Webhook>(spec) else {
                    continue;
                };
                if let Some(s) = &x.secret
                    && !secrets.contains(&s.secret)
                {
                    out.push(format!("{at} secret: secret {:?} is not set", s.secret));
                }
            }
            Kind::Autoscaling => {
                let Ok(x) = serde_json::from_value::<MachineAutoscaling>(spec) else {
                    continue;
                };
                if let Some(c) = &x.cell
                    && !has(Kind::Cell, "", c)
                {
                    out.push(format!("{at} cell: cell {c:?} does not exist"));
                }
            }
            _ => {}
        }
    }
    for (app, pods) in &graph {
        for cycle in cycles(pods) {
            let names: Vec<String> = cycle.iter().map(|x| format!("{x:?}")).collect();
            out.push(format!(
                "app {app:?}: depends_on cycle between pods {}",
                names.join(", ")
            ));
        }
    }
    out
}

/// The strongly connected sets of the `depends_on` graph that form a cycle (a pod that
/// depends on itself included), each sorted by name.
fn cycles(pods: &BTreeMap<&str, Vec<String>>) -> Vec<Vec<String>> {
    let reach = |from: &str| -> BTreeSet<String> {
        let mut seen = BTreeSet::new();
        let mut stack: Vec<&str> = pods
            .get(from)
            .map(|d| d.iter().map(String::as_str).collect())
            .unwrap_or_default();
        while let Some(n) = stack.pop() {
            if seen.insert(n.to_string())
                && let Some(next) = pods.get(n)
            {
                stack.extend(next.iter().map(String::as_str));
            }
        }
        seen
    };
    let reachable: BTreeMap<&str, BTreeSet<String>> = pods.keys().map(|p| (*p, reach(p))).collect();
    let mut out: Vec<Vec<String>> = Vec::new();
    let mut placed: BTreeSet<&str> = BTreeSet::new();
    for (p, r) in &reachable {
        if placed.contains(p) || !r.contains(*p) {
            continue;
        }
        let set: Vec<String> = reachable
            .iter()
            .filter(|(q, rq)| r.contains(**q) && rq.contains(*p))
            .map(|(q, _)| q.to_string())
            .collect();
        for q in &set {
            if let Some((k, _)) = reachable.get_key_value(q.as_str()) {
                placed.insert(k);
            }
        }
        out.push(set);
    }
    out
}
