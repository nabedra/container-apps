//! Secrets disclosed to a worker must come from the versions pinned to its allocation.
//!
//! (1.1.0, P5) Also: the keyed value digest behind the no-op `set`, `secret_meta`
//! (`updated_at`), and the one lookup of every place that references a secret
//! ([`secret_users`], [`declared_secret_refs`]).
//!
//! (1.2.2) An allocation of a private image records the image's pull credentials
//! ([`ImagePull`]) without a secret version: a pull always opens the secret's current value.

use super::{StateReader, apply::Ctx, db};
use crate::types::*;
use crate::{Error, Result};
use rusqlite::{Connection, OptionalExtension, params};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::{BTreeMap, BTreeSet};
use std::fmt;

// ───────────────────────────── v2 secrets (P5) ─────────────────────────────

/// Keyed digest of a secret value: HMAC-SHA256 under a key derived from the cluster data
/// key, over the name and the value. Equal digests mean an identical value; `state.db` never
/// holds an unkeyed hash a dictionary could reverse.
pub(crate) fn value_digest(key: &crate::auth::DataKey, name: &str, value: &[u8]) -> Vec<u8> {
    use aws_lc_rs::hmac;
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

/// `secret_meta` of one secret.
pub(crate) struct SecretMeta {
    pub digest: Option<Vec<u8>>,
    pub updated_at: Millis,
}

pub(super) fn meta(c: &Connection, name: &str) -> Result<Option<SecretMeta>> {
    Ok(
        c.prepare_cached("SELECT digest, updated_at FROM secret_meta WHERE name = ?1")?
            .query_row([name], |r| {
                Ok(SecretMeta {
                    digest: r.get(0)?,
                    updated_at: r.get(1)?,
                })
            })
            .optional()?,
    )
}

pub(super) fn put_meta(
    c: &Connection,
    name: &str,
    digest: Option<&[u8]>,
    at: Millis,
) -> Result<()> {
    c.prepare_cached(
        "INSERT INTO secret_meta (name, digest, updated_at) VALUES (?1, ?2, ?3)
         ON CONFLICT(name) DO UPDATE SET digest = excluded.digest,
         updated_at = excluded.updated_at",
    )?
    .execute(params![name, digest, at])?;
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
    /// (1.2.2) `pod_spec.image_credentials` of an app or a cron: a pull opens the current
    /// value, so a change rolls nothing out.
    Image,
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
/// `App`) or `decl.declared` (`Cron`, `Webhook`, `UsageWebhook`; connections, machine scale
/// and updates hold none), in document order. Packages that check "the secret must exist at commit" (deploy
/// of apps, crons, webhooks, the usage webhook) and the removal check use this one function, so
/// a new place that can hold a reference is added here once.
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
    fn image(out: &mut Vec<DeclaredRef>, prefix: &str, pod: Option<&Value>) {
        for (path, secret) in crate::v2::validate::image_credential_refs(pod) {
            out.push(DeclaredRef {
                path: format!("{prefix}pod_spec.{path}"),
                secret,
                site: RefSite::Image,
            });
        }
    }
    let mut out = Vec::new();
    match kind {
        DeclKind::App => {
            image(&mut out, "", declared.get("pod_spec"));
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
                image(&mut out, &format!("handlers[{i}]."), h.get("pod_spec"));
                bindings(
                    &mut out,
                    &format!("handlers[{i}]."),
                    h.get("pod_spec"),
                    RefSite::Handler { event },
                );
            }
        }
        DeclKind::Cron => {
            image(&mut out, "", declared.get("pod_spec"));
            bindings(&mut out, "", declared.get("pod_spec"), RefSite::Cron);
        }
        DeclKind::Webhook | DeclKind::UsageWebhook => {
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
        DeclKind::Connection | DeclKind::MachineScale | DeclKind::Updates => {}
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
    /// (1.2.2) The pull credentials of an app's or a cron's image (`kind` is `app` or `job`).
    Image {
        kind: &'static str,
        id: String,
    },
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
            SecretUser::Image { kind, id } => write!(f, "the image credentials of {kind} {id:?}"),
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
        "SELECT kind, id, declared FROM decl WHERE kind IN ('cron', 'webhook', 'usage_webhook')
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
        let kind = match kind.as_str() {
            "cron" => DeclKind::Cron,
            "usage_webhook" => DeclKind::UsageWebhook,
            _ => DeclKind::Webhook,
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

/// Every place that references secret `name`: apps (`PodSpec.env` and the image credentials),
/// handlers, crons and webhooks of the v2 declarations (`app_decl`, `decl`), plus the 1.0.0
/// internal rows an app without a v2 declaration or a 1.0.0 webhook may still hold. Sorted and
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
                RefSite::Image => SecretUser::Image {
                    kind: if kind == DeclKind::Cron { "job" } else { "app" },
                    id: id.clone(),
                },
            });
        }
    }
    for row in db::list_kind(c, Kind::App)? {
        let app: App = db::typed(&row)?;
        if app.secrets.values().any(|s| s == name) && !has_app_decl(c, &app.name)? {
            users.insert(SecretUser::App(app.name));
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

#[derive(Default, Serialize, Deserialize)]
struct AssignmentPins {
    environment: BTreeMap<String, Version>,
    /// The current pod row may have changed by the time the worker starts this generation.
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    files: BTreeMap<String, crate::v2::wire::EnvValue>,
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    file_versions: BTreeMap<String, u64>,
    /// (1.2.2) How the image of this allocation is pulled.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    image: Option<ImagePull>,
}

/// (1.2.2) The pull credentials of an allocation's image as placement recorded them: the
/// registry host and the names of the secrets, never a value and no secret version (a pull
/// opens the current value).
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub(crate) enum ImagePull {
    Login {
        server: String,
        username: String,
        password: String,
    },
    AwsKeys {
        server: String,
        access_key: String,
        secret_key: String,
        region: Option<String>,
    },
    AwsRole {
        server: String,
        region: Option<String>,
    },
}

impl ImagePull {
    /// What an allocation of `image` (as it runs) declared with `credentials` records.
    pub(crate) fn of(
        image: &str,
        credentials: Option<&crate::v2::wire::ImageCredentials>,
    ) -> Option<ImagePull> {
        use crate::v2::wire::ImageCredentials as C;
        let server = crate::scheduler::digest::image_host(image).to_string();
        Some(match credentials? {
            C::Login { username, password } => ImagePull::Login {
                server,
                username: username.clone(),
                password: password.secret.clone(),
            },
            C::AwsIam {
                access_key: Some(access_key),
                secret_key: Some(secret_key),
                region,
            } => ImagePull::AwsKeys {
                server,
                access_key: access_key.clone(),
                secret_key: secret_key.secret.clone(),
                region: region.clone(),
            },
            C::AwsIam { region, .. } => ImagePull::AwsRole {
                server,
                region: region.clone(),
            },
        })
    }

    /// The kind a worker's view names.
    fn auth(&self) -> ImageAuth {
        match self {
            ImagePull::Login { .. } => ImageAuth::Login,
            ImagePull::AwsKeys { .. } => ImageAuth::AwsKeys,
            ImagePull::AwsRole { region, .. } => ImageAuth::AwsRole {
                region: region.clone(),
            },
        }
    }
}

/// (1.2.2) An ECR password a voter still has to fetch for a worker, with keys opened from
/// the declared secret. Never serialized and never printed with its key.
pub(crate) struct EcrKeysRequest {
    pub server: String,
    pub keys: crate::ecr::AwsKeys,
    pub region: Option<String>,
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

/// The login a worker pulls the allocation's image with: a user name and the current
/// password, or `AWS` and an ECR password. Never an AWS key.
#[derive(Serialize, Deserialize)]
pub(crate) struct WorkerRegistryAuth {
    pub server: String,
    pub username: String,
    pub password: String,
}

impl fmt::Debug for WorkerRegistryAuth {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("WorkerRegistryAuth")
            .field("server", &self.server)
            .field("username", &self.username)
            .finish_non_exhaustive()
    }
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
                EXISTS (SELECT 1 FROM json_each(p.spec, '$.file_versions') f WHERE f.key = ?1)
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
    image_credentials: Option<&crate::v2::wire::ImageCredentials>,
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
    pins.image = ImagePull::of(image, image_credentials);
    if pins.environment.is_empty() && pins.files.is_empty() && pins.image.is_none() {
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
    Ok(versions)
}

/// (1.2.2) The kind of pull credentials an allocation's pins record, as its view names it.
pub(crate) fn image_auth(spec: &str) -> Result<Option<ImageAuth>> {
    let pins: AssignmentPins = serde_json::from_str(spec)?;
    Ok(pins.image.as_ref().map(ImagePull::auth))
}

/// The current value of secret `name`, opened with the data key.
fn open_current(conn: &Connection, key: &crate::auth::DataKey, name: &str) -> Result<String> {
    let secret = db::get_secret(conn, name)?.ok_or_else(|| {
        Error::unavailable(format!(
            "secret {name:?} of the image credentials is missing"
        ))
    })?;
    String::from_utf8(key.open(&secret.ciphertext)?)
        .map_err(|_| Error::invalid(format!("secret {name:?} is not UTF-8")))
}

impl StateReader {
    /// The secrets of one allocation for its worker. A `login` image credential comes with
    /// the secret's current value; for `aws_iam` keys the caller still has to turn the
    /// returned keys into an ECR password (outside this read); a role credential needs
    /// nothing here.
    pub(crate) fn assignment_secrets(
        &self,
        worker: MachineId,
        key_id: &str,
        assignment: &Assignment,
        key: &crate::auth::DataKey,
    ) -> Result<(WorkerSecrets, Option<EcrKeysRequest>)> {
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
            let Some(pins) = pins else { return Ok((secrets, None)); };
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
            let ecr = match pins.image {
                Some(ImagePull::Login { server, username, password }) => {
                    secrets.registry = Some(WorkerRegistryAuth {
                        server,
                        username,
                        password: open_current(tx, key, &password)?,
                    });
                    None
                }
                Some(ImagePull::AwsKeys { server, access_key, secret_key, region }) => {
                    Some(EcrKeysRequest {
                        server,
                        keys: crate::ecr::AwsKeys {
                            id: access_key,
                            secret: open_current(tx, key, &secret_key)?,
                            token: None,
                        },
                        region,
                    })
                }
                Some(ImagePull::AwsRole { .. }) | None => None,
            };
            Ok((secrets, ecr))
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
