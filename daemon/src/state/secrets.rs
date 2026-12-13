//! Secrets disclosed to a worker must come from the versions pinned to its allocation.
//!
//! (1.1.0, P5) Also: the keyed value digest behind the no-op `set`, `secret_meta`
//! (`updated_at`), the one lookup of every place that references a secret
//! ([`secret_users`], [`declared_secret_refs`]), and registry logins, stored where the 1.0.0
//! pull path finds them: a `Kind::Registry` resource row named by the host whose password is
//! the internal secret [`registry_secret_name`].

use super::{StateReader, apply::Ctx, db};
use crate::types::*;
use crate::{Error, Result};
use rusqlite::{Connection, OptionalExtension, params};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::{BTreeMap, BTreeSet};
use std::fmt;

// ───────────────────────────── v2 secrets (P5) ─────────────────────────────

/// Internal secrets holding registry passwords are named `nca.registry/<host>`: not a DNS
/// label, so no user secret can take the name, and secret listings leave them out.
pub(crate) const REGISTRY_SECRET_PREFIX: &str = "nca.registry/";

/// The internal secret that holds the password of the login for `host` (normalized).
pub(crate) fn registry_secret_name(host: &str) -> String {
    format!("{REGISTRY_SECRET_PREFIX}{host}")
}

/// The host whose login password `secret` is, if it is one.
pub(crate) fn registry_host_of(secret: &str) -> Option<&str> {
    secret.strip_prefix(REGISTRY_SECRET_PREFIX)
}

/// Keyed digest of a secret value: HMAC-SHA256 under a key derived from the cluster data
/// key, over the name and the value. Equal digests mean an identical value; `state.db` never
/// holds an unkeyed hash a dictionary could reverse.
pub(crate) fn value_digest(key: &crate::auth::DataKey, name: &str, value: &[u8]) -> Vec<u8> {
    use ring::hmac;
    let master = hmac::Key::new(hmac::HMAC_SHA256, &key.0);
    let derived = hmac::sign(&master, b"nca/secret-value-digest/v1");
    let key = hmac::Key::new(hmac::HMAC_SHA256, derived.as_ref());
    let mut ctx = hmac::Context::with_key(&key);
    ctx.update(&(name.len() as u64).to_be_bytes());
    ctx.update(name.as_bytes());
    ctx.update(value);
    ctx.sign().as_ref().to_vec()
}

/// v2.md §9 `SecretInfo` as stored.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct SecretInfoRow {
    pub name: String,
    pub version: u64,
    pub updated_at: Millis,
}

/// One registry login as stored (`RegistryInfo` plus what `:test` needs).
#[derive(Clone, PartialEq, Eq)]
pub struct RegistryLoginRecord {
    /// Normalized host.
    pub host: String,
    /// The stored `Registry.url` (`https://<host>` for a v2 login).
    pub url: String,
    pub username: String,
    pub updated_at: Millis,
    /// The password, sealed with the data key; `None` if its secret is missing.
    pub ciphertext: Option<Vec<u8>>,
}

impl fmt::Debug for RegistryLoginRecord {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("RegistryLoginRecord")
            .field("host", &self.host)
            .field("username", &self.username)
            .field("updated_at", &self.updated_at)
            .finish_non_exhaustive()
    }
}

/// `secret_meta` of one secret.
pub(crate) struct SecretMeta {
    pub digest: Option<Vec<u8>>,
    pub username: Option<String>,
    pub updated_at: Millis,
}

pub(super) fn meta(c: &Connection, name: &str) -> Result<Option<SecretMeta>> {
    Ok(
        c.prepare_cached("SELECT digest, username, updated_at FROM secret_meta WHERE name = ?1")?
            .query_row([name], |r| {
                Ok(SecretMeta {
                    digest: r.get(0)?,
                    username: r.get(1)?,
                    updated_at: r.get(2)?,
                })
            })
            .optional()?,
    )
}

pub(super) fn put_meta(
    c: &Connection,
    name: &str,
    digest: Option<&[u8]>,
    username: Option<&str>,
    at: Millis,
) -> Result<()> {
    c.prepare_cached(
        "INSERT INTO secret_meta (name, digest, username, updated_at) VALUES (?1, ?2, ?3, ?4)
         ON CONFLICT(name) DO UPDATE SET digest = excluded.digest, username = excluded.username,
         updated_at = excluded.updated_at",
    )?
    .execute(params![name, digest, username, at])?;
    Ok(())
}

pub(super) fn delete_meta(c: &Connection, name: &str) -> Result<()> {
    c.prepare_cached("DELETE FROM secret_meta WHERE name = ?1")?
        .execute([name])?;
    Ok(())
}

/// Writes `ciphertext` as the next version of `name` (the previous one stays readable for
/// the allocations that pinned it) and returns that version.
pub(super) fn write_version(c: &Connection, name: &str, ciphertext: &[u8]) -> Result<u64> {
    archive_current(c, name)?;
    let version = next_version(c, name)?;
    c.execute(
        "INSERT INTO secret (name, ciphertext, version) VALUES (?1, ?2, ?3)
         ON CONFLICT(name) DO UPDATE SET ciphertext = excluded.ciphertext, version = excluded.version",
        params![name, ciphertext, db::i(version)],
    )?;
    Ok(version)
}

// ───────────────────────────── references (P5) ─────────────────────────────

/// Where a v2 declaration references a secret.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) enum RefSite {
    /// `pod_spec.env` of an app.
    Pod,
    /// `handlers[i].pod_spec.env` of an app.
    Handler { event: String },
    /// `pod_spec.env` of a cron.
    Cron,
    /// `secret` of a webhook (its signing key).
    Webhook,
}

/// One secret reference inside a declaration.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct DeclaredRef {
    /// v2.md §5 error path, e.g. `pod_spec.env["DB_PASSWORD"]`, `handlers[0].pod_spec.env["K"]`.
    pub path: String,
    pub secret: String,
    pub site: RefSite,
}

/// Every secret reference in one v2 declaration as stored in `app_decl.declared` (kind
/// `App`) or `decl.declared` (`Cron`, `Webhook`; connections and price sheets hold none), in
/// document order. Packages that check "the secret must exist at commit" (deploy of apps,
/// crons, webhooks) and the removal check use this one function, so a new place that can hold
/// a reference is added here once.
pub(crate) fn declared_secret_refs(kind: DeclKind, declared: &Value) -> Vec<DeclaredRef> {
    fn bindings(out: &mut Vec<DeclaredRef>, prefix: &str, spec: Option<&Value>, site: RefSite) {
        for field in ["env", "files"] {
            let Some(values) = spec.and_then(|s| s.get(field)).and_then(Value::as_object) else {
                continue;
            };
            for (var, value) in values {
                if let Some(secret) = value.get("secret").and_then(Value::as_str) {
                    out.push(DeclaredRef {
                        path: format!(
                            "{prefix}pod_spec.{field}[{}]",
                            serde_json::to_string(var).unwrap_or_default()
                        ),
                        secret: secret.to_string(),
                        site: site.clone(),
                    });
                }
            }
        }
    }
    let mut out = Vec::new();
    match kind {
        DeclKind::App => {
            bindings(&mut out, "", declared.get("pod_spec"), RefSite::Pod);
            for (i, h) in declared
                .get("handlers")
                .and_then(Value::as_array)
                .into_iter()
                .flatten()
                .enumerate()
            {
                let event = h
                    .get("event")
                    .and_then(Value::as_str)
                    .unwrap_or_default()
                    .to_string();
                bindings(
                    &mut out,
                    &format!("handlers[{i}]."),
                    h.get("pod_spec"),
                    RefSite::Handler { event },
                );
            }
        }
        DeclKind::Cron => bindings(&mut out, "", declared.get("pod_spec"), RefSite::Cron),
        DeclKind::Webhook => {
            if let Some(secret) = declared
                .get("secret")
                .and_then(|s| s.get("secret"))
                .and_then(Value::as_str)
            {
                out.push(DeclaredRef {
                    path: "secret".into(),
                    secret: secret.to_string(),
                    site: RefSite::Webhook,
                });
            }
        }
        DeclKind::Connection | DeclKind::Prices | DeclKind::MachineScale => {}
    }
    out
}

/// One user of a secret, as a removal refusal names it.
#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub(crate) enum SecretUser {
    /// The app's pods (`PodSpec.env`, or a 1.0.0 app-level `secrets` entry).
    App(String),
    Handler {
        app: String,
        event: String,
    },
    Cron(String),
    Webhook(String),
    /// A 1.0.0 registry declaration whose password is this secret.
    Registry(String),
    /// A cron run that is not finished and whose pinned revision (`run.spec`) names this
    /// secret (decision 65): its next attempt reads the secret's current version.
    Run {
        id: String,
        cron: String,
    },
}

impl fmt::Display for SecretUser {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            SecretUser::App(a) => write!(f, "app {a:?}"),
            SecretUser::Handler { app, event } => write!(f, "handler {event:?} of app {app:?}"),
            SecretUser::Cron(c) => write!(f, "cron {c:?}"),
            SecretUser::Webhook(w) => write!(f, "webhook {w:?}"),
            SecretUser::Registry(r) => write!(f, "registry {r:?}"),
            SecretUser::Run { id, cron } => write!(
                f,
                "run {id:?} of cron {cron:?} (pinned to an earlier revision; it can be removed \
                 once the run has finished)"
            ),
        }
    }
}

/// Declarations whose stored JSON mentions `"<name>"` (a cheap filter; the caller parses).
fn declarations_mentioning(c: &Connection, name: &str) -> Result<Vec<(DeclKind, String, Value)>> {
    let needle = serde_json::to_string(name)?;
    let mut out = Vec::new();
    let mut st =
        c.prepare_cached("SELECT app, declared FROM app_decl WHERE instr(declared, ?1) > 0")?;
    for row in st.query_map([&needle], |r| {
        Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?))
    })? {
        let (id, declared) = row?;
        out.push((DeclKind::App, id, serde_json::from_str(&declared)?));
    }
    let mut st = c.prepare_cached(
        "SELECT kind, id, declared FROM decl WHERE kind IN ('cron', 'webhook')
         AND instr(declared, ?1) > 0",
    )?;
    for row in st.query_map([&needle], |r| {
        Ok((
            r.get::<_, String>(0)?,
            r.get::<_, String>(1)?,
            r.get::<_, String>(2)?,
        ))
    })? {
        let (kind, id, declared) = row?;
        let kind = if kind == "cron" {
            DeclKind::Cron
        } else {
            DeclKind::Webhook
        };
        out.push((kind, id, serde_json::from_str(&declared)?));
    }
    Ok(out)
}

fn has_app_decl(c: &Connection, app: &str) -> Result<bool> {
    Ok(
        c.prepare_cached("SELECT EXISTS(SELECT 1 FROM app_decl WHERE app = ?1)")?
            .query_row([app], |r| r.get(0))?,
    )
}

/// Every place that references secret `name`: apps (`PodSpec.env`), handlers, crons and
/// webhooks of the v2 declarations (`app_decl`, `decl`), plus the 1.0.0 internal rows an app
/// without a v2 declaration, a 1.0.0 registry or a 1.0.0 webhook may still hold. Sorted and
/// without duplicates. Empty: nothing references it.
///
/// The one reference lookup: `DeleteSecret` refuses while it is non-empty. Another package
/// that adds a place where a secret can be referenced extends this function (and
/// [`declared_secret_refs`]) instead of keeping its own check.
pub(crate) fn secret_users(c: &Connection, name: &str) -> Result<Vec<SecretUser>> {
    let mut users = BTreeSet::new();
    for (kind, id, declared) in declarations_mentioning(c, name)? {
        for r in declared_secret_refs(kind, &declared) {
            if r.secret != name {
                continue;
            }
            users.insert(match r.site {
                RefSite::Pod => SecretUser::App(id.clone()),
                RefSite::Handler { event } => SecretUser::Handler {
                    app: id.clone(),
                    event,
                },
                RefSite::Cron => SecretUser::Cron(id.clone()),
                RefSite::Webhook => SecretUser::Webhook(id.clone()),
            });
        }
    }
    for row in db::list_kind(c, Kind::App)? {
        let app: App = db::typed(&row)?;
        if app.secrets.values().any(|s| s == name) && !has_app_decl(c, &app.name)? {
            users.insert(SecretUser::App(app.name));
        }
    }
    for row in db::list_kind(c, Kind::Registry)? {
        let r: Registry = db::typed(&row)?;
        if r.auth.is_some_and(|a| a.password.secret == name) {
            users.insert(SecretUser::Registry(r.name));
        }
    }
    for row in db::list_kind(c, Kind::Webhook)? {
        let w: Webhook = db::typed(&row)?;
        if w.secret.is_some_and(|s| s.secret == name) {
            users.insert(SecretUser::Webhook(w.name));
        }
    }
    for (id, cron) in unfinished_runs_naming(c, name)? {
        users.insert(SecretUser::Run { id, cron });
    }
    Ok(users.into_iter().collect())
}

/// Cron runs that are not finished (`run.done = 0`) whose pinned revision names secret `name`
/// in one of its variables (decision 65). A run of a cron whose current declaration names it
/// too is listed as well: the refusal names every user.
fn unfinished_runs_naming(c: &Connection, name: &str) -> Result<Vec<(String, String)>> {
    let needle = serde_json::to_string(name)?;
    let mut st = c.prepare_cached(
        "SELECT r.id, COALESCE(cr.cron_id, r.cron, ''), r.spec FROM run r
         LEFT JOIN cron_run cr ON cr.id = r.id
         WHERE r.done = 0 AND r.spec IS NOT NULL AND instr(r.spec, ?1) > 0 ORDER BY r.id",
    )?;
    let mut out = Vec::new();
    for row in st.query_map([&needle], |r| {
        Ok((
            r.get::<_, String>(0)?,
            r.get::<_, String>(1)?,
            r.get::<_, String>(2)?,
        ))
    })? {
        let (id, cron, spec) = row?;
        let spec: super::RunSpec = serde_json::from_str(&spec)?;
        if spec.secret_versions.contains_key(name) || spec.secrets.values().any(|s| s == name) {
            out.push((id, cron));
        }
    }
    Ok(out)
}

/// The apps whose pods roll out (a new generation pinning the new version) when `name`
/// changes: apps whose v2 `pod_spec.env` references it, and 1.0.0 internal apps without a v2
/// declaration whose app-level `secrets` do. A reference held only by a handler or a cron
/// starts no rollout: their next run reads the current version.
pub(super) fn apps_to_roll_out(c: &Connection, name: &str) -> Result<Vec<String>> {
    let mut apps = BTreeSet::new();
    for (kind, id, declared) in declarations_mentioning(c, name)? {
        if kind == DeclKind::App
            && declared_secret_refs(kind, &declared)
                .iter()
                .any(|r| r.secret == name && r.site == RefSite::Pod)
        {
            apps.insert(id);
        }
    }
    for row in db::list_kind(c, Kind::App)? {
        let app: App = db::typed(&row)?;
        if app.secrets.values().any(|s| s == name) && !has_app_decl(c, &app.name)? {
            apps.insert(app.name);
        }
    }
    Ok(apps.into_iter().collect())
}

// ───────────────────────────── registry logins (P5) ─────────────────────────────

const DOCKER_HUB: &str = "docker.io";
const DOCKER_HUB_ALIASES: [&str; 3] = ["docker.io", "index.docker.io", "registry-1.docker.io"];

/// v2.md §7.6: lowercase `host[:port]`; a scheme and a path are dropped, userinfo, query and
/// fragment are refused; `index.docker.io` and `registry-1.docker.io` become `docker.io`.
pub(crate) fn normalize_registry_host(input: &str) -> Result<String> {
    let bad = |why: &str| Error::invalid(format!("registry host {input:?}: {why}"));
    let mut s = input.trim().to_ascii_lowercase();
    for scheme in ["https://", "http://"] {
        if let Some(rest) = s.strip_prefix(scheme) {
            s = rest.to_string();
        }
    }
    if s.contains("://") {
        return Err(bad("only https:// may prefix the host"));
    }
    if s.contains(['@', '?', '#']) {
        return Err(bad("userinfo, query and fragment are not allowed"));
    }
    let host = s.split('/').next().unwrap_or_default().to_string();
    if host.is_empty() || host.len() > 253 {
        return Err(bad("a host name is required"));
    }
    let (name, port) = if let Some(rest) = host.strip_prefix('[') {
        let (addr, tail) = rest
            .split_once(']')
            .ok_or_else(|| bad("unclosed IPv6 literal"))?;
        addr.parse::<std::net::Ipv6Addr>()
            .map_err(|_| bad("invalid IPv6 literal"))?;
        if !tail.is_empty() && !tail.starts_with(':') {
            return Err(bad("unexpected text after the IPv6 literal"));
        }
        (None, tail.strip_prefix(':'))
    } else {
        match host.split_once(':') {
            Some((n, p)) => (Some(n), Some(p)),
            None => (Some(host.as_str()), None),
        }
    };
    if let Some(name) = name {
        let label_ok = |l: &str| {
            !l.is_empty()
                && l.len() <= 63
                && l.bytes()
                    .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
                && !l.starts_with('-')
                && !l.ends_with('-')
        };
        if !name.split('.').all(label_ok) {
            return Err(bad("not a valid host name"));
        }
    }
    if let Some(p) = port {
        if p.is_empty() || !p.bytes().all(|b| b.is_ascii_digit()) || p.len() > 5 {
            return Err(bad("invalid port"));
        }
        if !(1..=65535).contains(&p.parse::<u32>().unwrap_or(0)) {
            return Err(bad("port out of range"));
        }
    }
    if DOCKER_HUB_ALIASES.contains(&host.as_str()) {
        return Ok(DOCKER_HUB.into());
    }
    Ok(host)
}

/// The normalized host of a stored `Registry` (v2 rows are named by it; a 1.0.0 row names
/// it in `url`).
pub(crate) fn registry_row_host(r: &Registry) -> String {
    normalize_registry_host(&r.url).unwrap_or_else(|_| r.url.to_ascii_lowercase())
}

/// Commits the `Kind::Registry` row of a v2 login (named by its host, its password the
/// internal secret) and drops any other row for the same host, so one login per host.
pub(super) fn write_registry_row(c: &Connection, login: &RegistryLoginRow) -> Result<()> {
    for row in db::list_kind(c, Kind::Registry)? {
        let r: Registry = db::typed(&row)?;
        if row.name != login.host && registry_row_host(&r) == login.host {
            db::delete_resource_row(
                c,
                Kind::Registry,
                row.app.as_deref().unwrap_or(""),
                &row.name,
            )?;
        }
    }
    let spec = Registry {
        name: login.host.clone(),
        url: format!("https://{}", login.host),
        auth: Some(RegistryCredentials {
            username: login.username.clone(),
            password: SecretRef {
                secret: registry_secret_name(&login.host),
            },
        }),
    };
    db::write_resource(
        c,
        Kind::Registry,
        "",
        &login.host,
        &serde_json::to_value(&spec)?,
        1,
    )
}

/// Whether any `Kind::Registry` row is for `host`.
pub(super) fn registry_rows_exist(c: &Connection, host: &str) -> Result<bool> {
    for row in db::list_kind(c, Kind::Registry)? {
        let r: Registry = db::typed(&row)?;
        if row.name == host || registry_row_host(&r) == host {
            return Ok(true);
        }
    }
    Ok(false)
}

/// Drops every `Kind::Registry` row for `host`.
pub(super) fn delete_registry_rows(c: &Connection, host: &str) -> Result<()> {
    for row in db::list_kind(c, Kind::Registry)? {
        let r: Registry = db::typed(&row)?;
        if row.name == host || registry_row_host(&r) == host {
            db::delete_resource_row(
                c,
                Kind::Registry,
                row.app.as_deref().unwrap_or(""),
                &row.name,
            )?;
        }
    }
    Ok(())
}

/// Removes a registry password secret without touching running pods: versions pinned by an
/// active allocation stay readable (its worker may still need them); every other version
/// goes, and the version floor keeps numbers from being reused.
pub(super) fn forget_registry_password(c: &Connection, name: &str, version: u64) -> Result<()> {
    archive_current(c, name)?;
    c.execute(
        "INSERT INTO secret_version_floor (name, version) VALUES (?1, ?2)
         ON CONFLICT(name) DO UPDATE SET version = MAX(version, excluded.version)",
        params![name, db::i(version)],
    )?;
    c.execute(
        "DELETE FROM secret_version WHERE name = ?1 AND version NOT IN (
            SELECT json_extract(p.spec, '$.registry.password.number')
            FROM allocation_secret_pins p
            JOIN allocation a ON a.instance = p.instance AND a.generation = p.generation
                AND a.allocated_at = p.allocated_at
            WHERE a.state = 'active'
              AND json_extract(p.spec, '$.registry.password.name') = ?1
              AND json_extract(p.spec, '$.registry.password.number') IS NOT NULL)",
        [name],
    )?;
    c.execute("DELETE FROM secret WHERE name = ?1", [name])?;
    Ok(())
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Assignment {
    pub instance: InstanceId,
    pub generation: u64,
    pub allocated_at: LogIndex,
}

impl From<&AllocationRecord> for Assignment {
    fn from(record: &AllocationRecord) -> Self {
        Self {
            instance: record.instance.clone(),
            generation: record.generation,
            allocated_at: record.allocated_at,
        }
    }
}

#[derive(Serialize, Deserialize)]
struct Version {
    name: String,
    number: u64,
}

#[derive(Serialize, Deserialize)]
struct RegistryPin {
    server: String,
    username: String,
    password: Version,
}

#[derive(Default, Serialize, Deserialize)]
struct AssignmentPins {
    environment: BTreeMap<String, Version>,
    /// The current pod row may have changed by the time the worker starts this generation.
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    files: BTreeMap<String, crate::v2::wire::EnvValue>,
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    file_versions: BTreeMap<String, u64>,
    registry: Option<RegistryPin>,
}

/// Kept in memory only on the issuer and in the TLS request/response path. A worker seals
/// this response with its own local storage key before caching it.
#[derive(Default, Serialize, Deserialize)]
pub(crate) struct WorkerSecrets {
    pub environment: Env,
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    pub files: BTreeMap<String, String>,
    pub registry: Option<WorkerRegistryAuth>,
}

#[derive(Serialize, Deserialize)]
pub(crate) struct WorkerRegistryAuth {
    pub server: String,
    pub username: String,
    pub password: String,
    pub secret: String,
    pub version: u64,
}

pub(super) fn archive_current(conn: &Connection, name: &str) -> Result<()> {
    conn.prepare_cached(
        "INSERT OR IGNORE INTO secret_version (name, version, ciphertext)
         SELECT name, version, ciphertext FROM secret WHERE name = ?1",
    )?
    .execute([name])?;
    Ok(())
}

pub(super) fn next_version(conn: &Connection, name: &str) -> Result<u64> {
    let version: i64 = conn.query_row(
        "SELECT MAX(
            COALESCE((SELECT MAX(version) FROM secret_version WHERE name = ?1), 0),
            COALESCE((SELECT version FROM secret_version_floor WHERE name = ?1), 0)
         )",
        [name],
        |r| r.get(0),
    )?;
    version
        .checked_add(1)
        .map(db::u)
        .ok_or_else(|| Error::conflict("secret versions are exhausted"))
}

pub(super) fn forget_unassigned(conn: &Connection, name: &str, version: u64) -> Result<()> {
    let assigned: bool = conn
        .prepare_cached(
            "SELECT EXISTS (
            SELECT 1 FROM allocation_secret_pins p
            JOIN allocation a ON a.instance = p.instance AND a.generation = p.generation
                AND a.allocated_at = p.allocated_at
            WHERE a.state = 'active' AND (
                json_extract(p.spec, '$.registry.password.name') = ?1
                OR EXISTS (SELECT 1 FROM json_each(p.spec, '$.file_versions') f WHERE f.key = ?1)
                OR EXISTS (
                    SELECT 1 FROM json_each(p.spec, '$.environment') e
                    WHERE json_extract(e.value, '$.name') = ?1
                )
            )
        )",
        )?
        .query_row([name], |row| row.get(0))?;
    if assigned {
        return Err(Error::conflict(format!(
            "secret {name:?} is still pinned to an active allocation"
        )));
    }
    conn.execute(
        "INSERT INTO secret_version_floor (name, version) VALUES (?1, ?2)
         ON CONFLICT(name) DO UPDATE SET version = MAX(version, excluded.version)",
        params![name, db::i(version)],
    )?;
    conn.execute("DELETE FROM secret_version WHERE name = ?1", [name])?;
    Ok(())
}

fn current_version(conn: &Connection, name: &str) -> Result<Option<Version>> {
    Ok(db::get_secret(conn, name)?.map(|row| Version {
        name: row.name,
        number: row.version,
    }))
}

fn pod_version(
    conn: &Connection,
    instance: &InstanceId,
    generation: u64,
    name: &str,
) -> Result<Option<Version>> {
    let version = conn.prepare_cached(
        "SELECT version FROM pinned_secret WHERE app = ?1 AND pod = ?2 AND generation = ?3 AND secret = ?4",
    )?.query_row(params![instance.app, instance.pod, db::i(generation), name], |row| row.get::<_, i64>(0)).optional()?;
    Ok(version.map(|number| Version {
        name: name.into(),
        number: db::u(number),
    }))
}

pub(super) fn pin_assignment(
    ctx: &Ctx<'_>,
    instance: &InstanceId,
    generation: u64,
    app: Option<&App>,
    image: &str,
    files: &BTreeMap<String, crate::v2::wire::EnvValue>,
    job: bool,
) -> Result<()> {
    let mut pins = AssignmentPins::default();
    let run_spec = if job && let Some((_, run)) = instance.pod.split_once('.') {
        super::jobs::run_spec(ctx.c, run)?
    } else {
        None
    };
    for (variable, name) in app.into_iter().flat_map(|app| &app.secrets) {
        let version = if let Some(number) = run_spec
            .as_ref()
            .and_then(|spec| spec.secret_versions.get(name))
        {
            Some(Version {
                name: name.clone(),
                number: *number,
            })
        } else if job {
            current_version(ctx.c, name)?
        } else {
            pod_version(ctx.c, instance, generation, name)?
        };
        if let Some(version) = version {
            pins.environment.insert(variable.clone(), version);
        }
    }
    pins.files = files.clone();
    for value in files.values() {
        let crate::v2::wire::EnvValue::Secret(binding) = value else {
            continue;
        };
        let name = &binding.secret;
        let number = if job {
            run_spec
                .as_ref()
                .and_then(|spec| spec.secret_versions.get(name))
                .copied()
        } else {
            pod_version(ctx.c, instance, generation, name)?.map(|v| v.number)
        }
        .ok_or_else(|| Error::invalid("missing file secret version for allocation"))?;
        pins.file_versions.insert(name.clone(), number);
    }
    for row in db::list_kind(ctx.c, Kind::Registry)? {
        let registry: Registry = db::typed(&row)?;
        if crate::scheduler::digest::image_uses_registry(image, &registry.url) {
            if let Some(creds) = registry.auth
                && let Some(password) = current_version(ctx.c, &creds.password.secret)?
            {
                pins.registry = Some(RegistryPin {
                    server: crate::scheduler::digest::image_host(image).into(),
                    username: creds.username,
                    password,
                });
            }
            break;
        }
    }
    if pins.environment.is_empty() && pins.files.is_empty() && pins.registry.is_none() {
        return Ok(());
    }
    ctx.c.prepare_cached(
        "INSERT INTO allocation_secret_pins (instance, generation, allocated_at, spec) VALUES (?1, ?2, ?3, ?4)",
    )?.execute(params![instance.to_string(), db::i(generation), db::i(ctx.idx), serde_json::to_string(&pins)?])?;
    Ok(())
}

pub(crate) fn pin_versions(spec: &str, pod: &mut Pod) -> Result<BTreeMap<String, u64>> {
    let pins: AssignmentPins = serde_json::from_str(spec)?;
    pod.files = pins.files;
    let mut versions: BTreeMap<_, _> = pins
        .environment
        .into_values()
        .map(|version| (version.name, version.number))
        .collect();
    versions.extend(pins.file_versions);
    if let Some(registry) = pins.registry {
        versions
            .entry(registry.password.name)
            .or_insert(registry.password.number);
    }
    Ok(versions)
}

impl StateReader {
    pub(crate) fn assignment_secrets(
        &self,
        worker: MachineId,
        key_id: &str,
        assignment: &Assignment,
        key: &crate::auth::DataKey,
    ) -> Result<WorkerSecrets> {
        self.read(|tx| {
            let Some(machine) = db::get_machine(tx, worker)?.filter(|machine| machine.joined) else {
                return Err(Error::forbidden("the worker is not admitted"));
            };
            let authorized: bool = tx.query_row(
                "SELECT EXISTS(SELECT 1 FROM machine_identity WHERE machine = ?1 AND recipient_key = ?2)",
                params![worker.to_string(), key_id], |row| row.get(0),
            )?;
            if !authorized {
                return Err(Error::forbidden("the TLS key is not the committed recipient"));
            }
            let current = db::get_alloc_at(
                tx,
                &assignment.instance,
                assignment.generation,
                assignment.allocated_at,
            )?;
            if !current.is_some_and(|rec| rec.machine == worker && rec.state == AllocationState::Active) {
                return Err(Error::forbidden("the allocation is not assigned to this worker"));
            }
            let pins = tx.query_row(
                "SELECT spec FROM allocation_secret_pins WHERE instance = ?1 AND generation = ?2 AND allocated_at = ?3",
                params![assignment.instance.to_string(), db::i(assignment.generation), db::i(assignment.allocated_at)],
                |row| row.get::<_, String>(0),
            ).optional()?;
            // P8: a handler attempt's NCA_EVENT, NCA_ENDPOINT and NCA_API_KEY.
            let mut secrets = WorkerSecrets {
                environment: super::handlers::run_environment(tx, &assignment.instance, &machine, key)?,
                files: BTreeMap::new(),
                registry: None,
            };
            let Some(pins) = pins else { return Ok(secrets); };
            let pins: AssignmentPins = serde_json::from_str(&pins)?;
            for (name, number) in pins.file_versions {
                let value = open(tx, key, &Version { name: name.clone(), number })?;
                secrets.files.insert(name, value);
            }
            for (variable, version) in pins.environment {
                // P8: the NCA_* variables of a handler attempt win over its own secret env.
                if !secrets.environment.contains_key(&variable) {
                    secrets.environment.insert(variable, open(tx, key, &version)?);
                }
            }
            if let Some(registry) = pins.registry {
                secrets.registry = Some(WorkerRegistryAuth {
                    server: registry.server,
                    username: registry.username,
                    password: open(tx, key, &registry.password)?,
                    secret: registry.password.name,
                    version: registry.password.number,
                });
            }
            Ok(secrets)
        })
    }
}

fn open(conn: &Connection, key: &crate::auth::DataKey, version: &Version) -> Result<String> {
    let ciphertext = conn
        .query_row(
            "SELECT ciphertext FROM secret_version WHERE name = ?1 AND version = ?2
         UNION ALL SELECT ciphertext FROM secret WHERE name = ?1 AND version = ?2 LIMIT 1",
            params![version.name, db::i(version.number)],
            |row| row.get::<_, Vec<u8>>(0),
        )
        .optional()?
        .ok_or_else(|| Error::unavailable("the pinned secret version is missing"))?;
    String::from_utf8(key.open(&ciphertext)?)
        .map_err(|_| Error::invalid("the pinned secret is not UTF-8"))
}
