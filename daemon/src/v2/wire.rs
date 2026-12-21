//! Owner: P0 (foundation; packages add fields only in their marked regions). The JSON of
//! admin API v2 (`docs/api/v2.md`): every spec of §7 (strict: unknown fields are
//! `invalid`), the request bodies of §11, the result DTOs of §9 and §10, and the event
//! envelope of §12.
//!
//! [`parse`] reads a request body and reports the first bad field with its JSON path in the
//! §5 syntax (`apps[1].pod_spec.env["X"]`), using `serde_path_to_error`. Specs only check
//! shape and types here; the rules of §7 are the packages' `v2::validate` functions.

use crate::error::Error;
use serde::de::{self, DeserializeOwned, Deserializer, MapAccess, Visitor};
use serde::{Deserialize, Serialize, Serializer};
use serde_json::Value;
use std::collections::BTreeMap;
use std::fmt;

type StdResult<T, E> = std::result::Result<T, E>;
pub type Labels = BTreeMap<String, String>;
/// Unix milliseconds (v2.md §1).
pub type Millis = i64;

// ───────────────────────────── strict parsing with paths (§5) ─────────────────────────────

/// Object fields whose keys are data, not field names: the segment after one of them is
/// rendered `["key"]`.
const MAP_FIELDS: &[&str] = &[
    "env",
    "labels",
    "volumes",
    "match",
    "resolved_images",
    "group",
    "custom",
    "diff",
];

/// Parses a request body strictly. Malformed JSON is `invalid` without a path; a field of
/// the wrong shape, or a number out of range in well-formed JSON, is `invalid` with its path
/// (`"<path>: <reason>"`).
pub fn parse<T: DeserializeOwned>(body: &[u8]) -> crate::Result<T> {
    let mut de = serde_json::Deserializer::from_slice(body);
    let value = serde_path_to_error::deserialize(&mut de).map_err(|e| {
        // serde_json reports a number out of range as a syntax error. Skipping a value checks
        // no range, so a body that skips whole is well-formed and the number is a bad value.
        let path = render_path(e.path());
        if e.inner().is_syntax()
            && !path.is_empty()
            && serde_json::from_slice::<serde::de::IgnoredAny>(body).is_ok()
        {
            return Error::invalid_at(path, reason(e.inner()));
        }
        path_error(e)
    })?;
    de.end()
        .map_err(|e| Error::invalid(format!("invalid JSON: {}", reason(&e))))?;
    Ok(value)
}

/// As [`parse`], from an already decoded value (a batch item, a stored declaration).
pub fn from_value<T: DeserializeOwned>(value: &Value) -> crate::Result<T> {
    serde_path_to_error::deserialize(value).map_err(path_error)
}

/// Prefixes the path of an error from a nested parse (`apps[2].` + `pod_spec.port`).
pub fn prefix_path(prefix: &str, e: Error) -> Error {
    match &e.path {
        Some(p) => {
            let reason = e
                .message
                .strip_prefix(&format!("{p}: "))
                .unwrap_or(&e.message)
                .to_string();
            let joined = if p.starts_with('[') {
                format!("{prefix}{p}")
            } else {
                format!("{prefix}.{p}")
            };
            Error::invalid_at(joined, reason)
        }
        None => e,
    }
}

fn path_error(e: serde_path_to_error::Error<serde_json::Error>) -> Error {
    let inner = e.inner();
    if inner.is_syntax() || inner.is_eof() || inner.is_io() {
        return Error::invalid(format!("invalid JSON: {}", reason(inner)));
    }
    let mut path = render_path(e.path());
    let mut why = reason(inner);
    for (marker, short) in [
        ("unknown field `", "unknown field"),
        ("missing field `", "required"),
    ] {
        let field = why
            .strip_prefix(marker)
            .and_then(|rest| rest.find('`').map(|end| rest[..end].to_string()));
        if let Some(field) = field {
            // `serde_path_to_error` already ends the path of an unknown field with the field
            // itself (`pod_spec.unknown`); a missing field is not in the path yet.
            let named =
                short == "unknown field" && (path == field || path.ends_with(&format!(".{field}")));
            if !named {
                if !path.is_empty() {
                    path.push('.');
                }
                path.push_str(&field);
            }
            why = short.to_string();
        }
    }
    if path.is_empty() {
        Error::invalid(why)
    } else {
        Error::invalid_at(path, why)
    }
}

/// serde_json's message without its position, and without any string value it quotes (a
/// value in the wrong place may be a secret, v2.md §5).
fn reason(e: &serde_json::Error) -> String {
    let mut s = e.to_string();
    if let Some(i) = s.rfind(" at line ") {
        s.truncate(i);
    }
    if let Some(i) = s.find("string \"") {
        if let Some(j) = s[i..].rfind("\", expected").map(|j| i + j) {
            s = format!("{}string{}", &s[..i], &s[j + 1..]);
        }
    }
    s
}

/// v2.md §5 path syntax: dotted fields, `[i]` for list items, `["key"]` for map keys.
pub fn render_path(path: &serde_path_to_error::Path) -> String {
    use serde_path_to_error::Segment;
    let mut out = String::new();
    let mut key_next = false;
    for seg in path.iter() {
        match seg {
            Segment::Seq { index } => {
                out.push_str(&format!("[{index}]"));
                key_next = false;
            }
            Segment::Map { key } if key_next => {
                out.push('[');
                out.push_str(&serde_json::to_string(key).unwrap_or_default());
                out.push(']');
                key_next = false;
            }
            Segment::Map { key } => {
                if !out.is_empty() {
                    out.push('.');
                }
                out.push_str(key);
                key_next = MAP_FIELDS.contains(&key.as_str());
            }
            Segment::Enum { .. } | Segment::Unknown => {}
        }
    }
    out
}

/// `{}`: the body of actions that take none. Anything else in it is `invalid`.
#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Empty {}

// ───────────────────────────── §7 specs ─────────────────────────────

fn default_stop_timeout() -> u64 {
    30_000
}
fn default_overlap() -> String {
    "skip".into()
}
fn default_port() -> u16 {
    8080
}
fn default_cpu() -> f64 {
    0.25
}
fn default_memory() -> u64 {
    268_435_456
}
fn default_scale() -> Option<Scale> {
    Some(Scale::Fixed(1))
}
fn default_min() -> u32 {
    1
}
fn default_rules() -> Vec<Metric> {
    vec![Metric {
        kind: MetricType::Cpu,
        target: 70.0,
        name: None,
        aggregation: None,
        source: None,
        max_age: None,
    }]
}
fn default_up_cooldown() -> u64 {
    30_000
}
fn default_down_cooldown() -> u64 {
    300_000
}
fn default_route_path() -> String {
    "/".into()
}
fn default_true() -> bool {
    true
}
fn default_handler_timeout() -> u64 {
    300_000
}
fn default_timezone() -> String {
    "UTC".into()
}
fn default_group_by() -> Vec<String> {
    vec!["app_id".into()]
}

/// §7.1 `App`.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct App {
    #[serde(default)]
    pub connects_to: Vec<String>,
    pub id: String,
    /// Application-wide execution budget in milliseconds.
    #[serde(default)]
    pub max_runtime: Option<Millis>,
    /// `null` for a handler-only app.
    #[serde(default)]
    pub pod_spec: Option<PodSpec>,
    /// Omitted: `1`. `null`: handler-only app.
    #[serde(default = "default_scale")]
    pub scale: Option<Scale>,
    #[serde(default)]
    pub routes: Vec<Route>,
    /// Container path -> volume.
    #[serde(default)]
    pub volumes: BTreeMap<String, VolumeDecl>,
    #[serde(default)]
    pub labels: Labels,
    #[serde(default)]
    pub handlers: Vec<HandlerDecl>,
    // extend here: P2
}

/// §7.1 PodSpec, also used by handlers and crons.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PodSpec {
    #[serde(default)]
    pub requires: Labels,
    #[serde(default)]
    pub files: BTreeMap<String, EnvValue>,
    #[serde(
        default = "default_stop_timeout",
        deserialize_with = "crate::v2::units::de_duration"
    )]
    pub stop_timeout: u64,
    pub image: String,
    /// (1.2.2) The pull credentials of `image`: the `credentials` of the public
    /// `{"ref", "credentials"}` form, split off by `v3::internal`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub image_credentials: Option<ImageCredentials>,
    #[serde(default = "default_port")]
    pub port: u16,
    /// Cores, a positive multiple of 0.001.
    #[serde(default = "default_cpu")]
    pub cpu: f64,
    /// Bytes (a size string such as `"512Mi"` is accepted too).
    #[serde(
        default = "default_memory",
        deserialize_with = "crate::v2::units::de_size"
    )]
    pub memory: u64,
    #[serde(default)]
    pub max_cpu: Option<f64>,
    #[serde(default, deserialize_with = "crate::v2::units::de_opt_size")]
    pub max_memory: Option<u64>,
    #[serde(default)]
    pub env: BTreeMap<String, EnvValue>,
    #[serde(default)]
    pub command: Option<Vec<String>>,
    #[serde(default)]
    pub health: Option<String>,
    #[serde(default)]
    pub metrics_port: Option<u16>,
}

/// An env value: a plain string or `{"secret": name}`.
#[derive(Clone, PartialEq, Eq, Serialize)]
#[serde(untagged)]
pub enum EnvValue {
    Plain(String),
    Secret(SecretRef),
}

/// Plain values may be sensitive: never printed.
impl fmt::Debug for EnvValue {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            EnvValue::Plain(_) => f.write_str("Plain(***)"),
            EnvValue::Secret(r) => write!(f, "Secret({:?})", r.secret),
        }
    }
}

impl<'de> Deserialize<'de> for EnvValue {
    fn deserialize<D: Deserializer<'de>>(d: D) -> StdResult<Self, D::Error> {
        struct V;
        impl<'de> Visitor<'de> for V {
            type Value = EnvValue;
            fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
                f.write_str("a string or {\"secret\": name}")
            }
            fn visit_str<E: de::Error>(self, v: &str) -> StdResult<EnvValue, E> {
                Ok(EnvValue::Plain(v.to_string()))
            }
            fn visit_string<E: de::Error>(self, v: String) -> StdResult<EnvValue, E> {
                Ok(EnvValue::Plain(v))
            }
            fn visit_map<A: MapAccess<'de>>(self, map: A) -> StdResult<EnvValue, A::Error> {
                SecretRef::deserialize(de::value::MapAccessDeserializer::new(map))
                    .map(EnvValue::Secret)
            }
        }
        d.deserialize_any(V)
    }
}

/// `{"secret": "<name>"}` (1.0.0 form).
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SecretRef {
    pub secret: String,
}

/// (1.2.2) How a private image is pulled. Secrets are named, never held: a pull opens the
/// secret's current value. `{"type": "login", "username": "u", "password": {"secret": "s"}}`
/// or `{"type": "aws_iam", "access_key": "AKIA...", "secret_key": {"secret": "s"},
/// "region": "eu-west-1"}`; `aws_iam` without keys uses the pulling machine's instance role.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
pub enum ImageCredentials {
    Login {
        username: String,
        password: SecretRef,
    },
    AwsIam {
        #[serde(default, skip_serializing_if = "Option::is_none")]
        access_key: Option<String>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        secret_key: Option<SecretRef>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        region: Option<String>,
    },
}

/// `scale`: a fixed count or an [`Autoscale`] policy.
#[derive(Clone, Debug, PartialEq, Serialize)]
#[serde(untagged)]
pub enum Scale {
    Fixed(u32),
    Autoscale(Autoscale),
}

impl<'de> Deserialize<'de> for Scale {
    fn deserialize<D: Deserializer<'de>>(d: D) -> StdResult<Self, D::Error> {
        struct V;
        impl<'de> Visitor<'de> for V {
            type Value = Scale;
            fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
                f.write_str("an integer pod count or an Autoscale object")
            }
            fn visit_u64<E: de::Error>(self, v: u64) -> StdResult<Scale, E> {
                u32::try_from(v)
                    .map(Scale::Fixed)
                    .map_err(|_| E::custom("pod count is too large"))
            }
            fn visit_i64<E: de::Error>(self, v: i64) -> StdResult<Scale, E> {
                u64::try_from(v)
                    .map_err(|_| E::custom("must be >= 0"))
                    .and_then(|v| self.visit_u64(v))
            }
            fn visit_map<A: MapAccess<'de>>(self, map: A) -> StdResult<Scale, A::Error> {
                Autoscale::deserialize(de::value::MapAccessDeserializer::new(map))
                    .map(Scale::Autoscale)
            }
        }
        d.deserialize_any(V)
    }
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Autoscale {
    #[serde(default = "default_min")]
    pub min: u32,
    pub max: u32,
    #[serde(default = "default_rules")]
    pub rules: Vec<Metric>,
    /// Milliseconds (a duration string such as `"30s"` is accepted too).
    #[serde(
        default = "default_up_cooldown",
        deserialize_with = "crate::v2::units::de_duration"
    )]
    pub scale_up_cooldown: u64,
    #[serde(
        default = "default_down_cooldown",
        deserialize_with = "crate::v2::units::de_duration"
    )]
    pub scale_down_cooldown: u64,
}

/// One autoscaling rule. One flat object for all three types so a bad field keeps its path;
/// the fields a type does not use must be absent or `null` (checked by validation).
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Metric {
    #[serde(rename = "type")]
    pub kind: MetricType,
    pub target: f64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub name: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub aggregation: Option<Aggregation>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub source: Option<MetricSource>,
    /// Milliseconds.
    #[serde(
        default,
        skip_serializing_if = "Option::is_none",
        deserialize_with = "crate::v2::units::de_opt_duration"
    )]
    pub max_age: Option<u64>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum MetricType {
    Cpu,
    Memory,
    Custom,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Aggregation {
    Total,
    Mean,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum MetricSource {
    App,
    External,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Route {
    pub domain: String,
    #[serde(default = "default_route_path")]
    pub path: String,
    #[serde(default)]
    pub https: Https,
}

/// `true`, `false` or `"internal"`.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Hash)]
pub enum Https {
    #[default]
    On,
    Off,
    Internal,
}

impl Serialize for Https {
    fn serialize<S: Serializer>(&self, s: S) -> StdResult<S::Ok, S::Error> {
        match self {
            Https::On => s.serialize_bool(true),
            Https::Off => s.serialize_bool(false),
            Https::Internal => s.serialize_str("internal"),
        }
    }
}

impl<'de> Deserialize<'de> for Https {
    fn deserialize<D: Deserializer<'de>>(d: D) -> StdResult<Self, D::Error> {
        struct V;
        impl Visitor<'_> for V {
            type Value = Https;
            fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
                f.write_str("true, false or \"internal\"")
            }
            fn visit_bool<E: de::Error>(self, v: bool) -> StdResult<Https, E> {
                Ok(if v { Https::On } else { Https::Off })
            }
            fn visit_str<E: de::Error>(self, v: &str) -> StdResult<Https, E> {
                match v {
                    "internal" => Ok(Https::Internal),
                    _ => Err(E::custom("must be true, false or \"internal\"")),
                }
            }
        }
        d.deserialize_any(V)
    }
}

/// `volumes["<path>"]`.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct VolumeDecl {
    pub name: String,
    #[serde(rename = "type", default)]
    pub kind: VolumeType,
    /// Bytes.
    #[serde(default, deserialize_with = "crate::v2::units::de_opt_size")]
    pub size: Option<u64>,
    #[serde(default = "default_true")]
    pub retain: bool,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum VolumeType {
    Local,
    #[default]
    Ephemeral,
    Persistent,
    Shared,
}

/// `handlers[i]`.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct HandlerDecl {
    /// A §12 type or `"<prefix>.*"`.
    pub event: String,
    pub pod_spec: PodSpec,
    /// Milliseconds.
    #[serde(
        default = "default_handler_timeout",
        deserialize_with = "crate::v2::units::de_duration"
    )]
    pub timeout: u64,
}

/// §7.2 `Connection`.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Connection {
    pub source: String,
    pub target: String,
    #[serde(default)]
    pub protocol: Protocol,
    #[serde(default)]
    pub bidirectional: bool,
    #[serde(default)]
    pub name: Option<String>,
}

impl Connection {
    /// `name` if set, else `"<source>-><target>/<protocol>"`.
    pub fn id(&self) -> String {
        match &self.name {
            Some(n) => n.clone(),
            None => format!(
                "{}->{}/{}",
                self.source,
                self.target,
                match self.protocol {
                    Protocol::Tcp => "tcp",
                    Protocol::Udp => "udp",
                }
            ),
        }
    }
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Protocol {
    #[default]
    Tcp,
    Udp,
}

/// §7.3 `Cron`.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Cron {
    #[serde(default)]
    pub connects_to: Vec<String>,
    #[serde(default)]
    pub on: Vec<String>,
    #[serde(default)]
    pub infrastructure: bool,
    #[serde(default = "default_overlap")]
    pub overlap: String,
    pub cron_id: String,
    pub pod_spec: PodSpec,
    /// `null`: manual only.
    #[serde(default)]
    pub schedule: Option<String>,
    #[serde(default = "default_timezone")]
    pub timezone: String,
    #[serde(default)]
    pub app_id: Option<String>,
    #[serde(default)]
    pub retries: u32,
    /// Milliseconds.
    #[serde(default, deserialize_with = "crate::v2::units::de_opt_duration")]
    pub timeout: Option<u64>,
    #[serde(default)]
    pub labels: Labels,
    // extend here: P4
}

/// §7.4 `Webhook`.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Webhook {
    #[serde(default)]
    pub infrastructure: bool,
    pub name: String,
    pub url: String,
    pub events: Vec<String>,
    pub secret: SecretRef,
}

fn default_currency() -> String {
    "USD".into()
}
fn default_price() -> String {
    "0".into()
}

/// `MachineScale`: the bounds on the cluster's workers. `min` defaults to 0; `max` is
/// required (`normalize::machine_scale` checks `min <= max` and `max >= 1`).
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct MachineScale {
    #[serde(default)]
    pub min: u64,
    pub max: u64,
}

/// §7.5 `PriceSheet`. Prices are decimal strings (`v2::decimal`). `currency`, `basis` and
/// each price are optional with the plan's defaults (`usage.md`: `"USD"`, `reserved+burst`,
/// `"0"`).
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PriceSheet {
    #[serde(default = "default_currency")]
    pub currency: String,
    #[serde(default)]
    pub basis: PriceBasis,
    pub rules: Vec<PriceRule>,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum PriceBasis {
    #[serde(rename = "reserved")]
    Reserved,
    #[serde(rename = "used")]
    Used,
    #[default]
    #[serde(rename = "reserved+burst")]
    ReservedBurst,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PriceRule {
    /// `{}` or `null` matches every machine.
    #[serde(rename = "match", default)]
    pub match_labels: Option<Labels>,
    #[serde(default = "default_price")]
    pub cpu_core_hour: String,
    #[serde(default = "default_price")]
    pub memory_gib_hour: String,
    #[serde(default = "default_price")]
    pub disk_gib_month: String,
}

// ───────────────────────────── §7.6 and §11 request bodies ─────────────────────────────

/// `PUT /v2/secrets/{name}`, `POST /v2/secrets/{name}:rotate`. Never printed.
#[derive(Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SecretValue {
    pub value: String,
}

impl fmt::Debug for SecretValue {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("SecretValue { value: *** }")
    }
}

/// `POST /v2/apps:deploy`.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DeployBatch {
    pub apps: Vec<App>,
}

/// `POST /v2/apps/{app_id}:rollback`.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RollbackRequest {
    pub revision: u64,
}

/// `POST /v2/apps/{app_id}/metrics`.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct MetricsPush {
    pub name: String,
    pub value: f64,
    #[serde(default)]
    pub pod_id: Option<String>,
    #[serde(default)]
    pub timestamp: Option<Millis>,
}

/// `POST /v2/images:resolve`.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ImageResolveRequest {
    pub image: String,
}

/// `POST /v2/images:resolve` answer.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct ImageResolved {
    pub image: String,
    pub architectures: Vec<String>,
}

/// `POST /v2/machines:invite`.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct InviteRequest {
    #[serde(default)]
    pub role: MachineRole,
    #[serde(default)]
    pub labels: Option<Labels>,
    /// Milliseconds.
    #[serde(default)]
    pub expires_in: Option<u64>,
    #[serde(default)]
    pub max_uses: Option<u32>,
}

/// `POST /v2/machines/{id}:label`: `null` deletes a label.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct LabelRequest {
    pub labels: BTreeMap<String, Option<String>>,
}

/// `POST /v2/machines/{id}:drain`: `timeout` ms, `null` = no deadline.
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DrainRequest {
    #[serde(default)]
    pub timeout: Option<u64>,
}

/// `GET /v2/machines/{id}/drain` and the `:drain` answer.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct DrainStatus {
    pub machine_id: String,
    pub state: DrainState,
    pub deadline: Option<Millis>,
    #[serde(default)]
    pub message: Option<String>,
    /// Why a `failed` drain failed (decision 30); `null` otherwise.
    #[serde(default)]
    pub reason: Option<DrainReason>,
}

/// `DrainStatus.reason`.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum DrainReason {
    Timeout,
    Unsafe,
    Cancelled,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum DrainState {
    None,
    Running,
    Completed,
    Failed,
}

/// `POST /v2/volumes/{volume_id}:ready`.
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct VolumeReady {
    #[serde(default)]
    pub external_id: Option<String>,
    #[serde(default)]
    pub nfs: Option<String>,
    #[serde(default)]
    pub device: Option<String>,
}

/// `POST /v2/volumes/{volume_id}:failed`.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct VolumeFailed {
    pub message: String,
}

/// `POST /v2/tokens`.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct TokenCreate {
    #[serde(default)]
    pub workloads: Vec<String>,
    pub scope: Scope,
    #[serde(default)]
    pub expires_in: Option<u64>,
    #[serde(default)]
    pub max_uses: Option<u32>,
    #[serde(default)]
    pub labels: Option<Labels>,
}

/// `POST /v2/usage:costs`.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CostsRequest {
    pub start: String,
    pub end: String,
    #[serde(default = "default_group_by")]
    pub group_by: Vec<String>,
    #[serde(default)]
    pub labels: Labels,
    #[serde(default)]
    pub daily: bool,
    #[serde(default)]
    pub prices: Option<PriceSheet>,
}

// ───────────────────────────── §4 scopes ─────────────────────────────

/// A credential's scope (v2.md §4).
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "kebab-case")]
pub enum Scope {
    Deploy,
    Admin,
    Read,
    Infrastructure,
    JoinAsWorker,
    JoinAsController,
}

impl Scope {
    pub fn as_str(self) -> &'static str {
        match self {
            Scope::Admin => "admin",
            Scope::Deploy => "deploy",
            Scope::Read => "read",
            Scope::Infrastructure => "infrastructure",
            Scope::JoinAsWorker => "join-as-worker",
            Scope::JoinAsController => "join-as-controller",
        }
    }
}

// ───────────────────────────── §9 result DTOs ─────────────────────────────

/// `GET /v2/info` (§2).
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Info {
    pub api_version: u32,
    pub cluster_id: String,
    pub cluster_name: String,
    pub daemon_version: String,
    pub machine_id: String,
    pub scope: Scope,
}

/// Every list answer.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Page<T> {
    pub items: Vec<T>,
    pub next_page_token: Option<String>,
}

/// CPU in cores; memory and disk in bytes (may be negative in `available`).
#[derive(Clone, Copy, Debug, Default, PartialEq, Serialize, Deserialize)]
pub struct Quantity {
    pub cpu: f64,
    pub memory: i64,
    pub disk: i64,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Serialize, Deserialize)]
pub struct ClusterResources {
    pub capacity: Quantity,
    pub allocatable: Quantity,
    pub allocated: Quantity,
    pub available: Quantity,
    #[serde(default)]
    pub responder_reserved: Quantity,
    #[serde(default)]
    pub responder_allocated: Quantity,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct ClusterStatus {
    pub id: String,
    pub name: String,
    pub revision: u64,
    pub leader_id: Option<String>,
    pub voter_ids: Vec<String>,
    pub quorum_available: bool,
    pub machine_count: u64,
    pub app_count: u64,
    pub pod_count: u64,
}

#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
pub struct Metrics {
    pub timestamp: Millis,
    /// Cores; `null` without a recent observation (plan `Metrics.cpu_usage: float | None`).
    pub cpu_usage: Option<f64>,
    /// Bytes; `null` without a recent observation.
    pub memory_usage: Option<i64>,
    pub custom: BTreeMap<String, f64>,
}

/// One NDJSON log line.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Log {
    pub timestamp: Millis,
    pub app_id: String,
    pub pod_id: String,
    pub stream: LogStream,
    pub message: String,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum LogStream {
    Stdout,
    Stderr,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct CheckResult {
    pub ok: bool,
    pub message: Option<String>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct AppStatus {
    pub app_id: String,
    pub max_runtime: Option<Millis>,
    pub started_at: Option<Millis>,
    pub expires_at: Option<Millis>,
    pub reason: Option<String>,
    pub revision: u64,
    pub generation: u64,
    pub desired_pods: u32,
    pub ready_pods: u32,
    pub running_pods: u32,
    pub pending_pods: u32,
    pub stopped: bool,
    pub state: DeploymentState,
    pub message: Option<String>,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Pod {
    pub id: String,
    pub app_id: Option<String>,
    pub slot: Option<u32>,
    pub job_id: Option<String>,
    pub run_id: Option<String>,
    #[serde(flatten)]
    pub resources: PodResources,
    pub machine_id: Option<String>,
    pub generation: u64,
    pub image: String,
    #[serde(rename = "state")]
    pub status: PodStatus,
    pub ready: bool,
    pub addresses: Vec<String>,
    pub created_at: Millis,
    pub message: Option<String>,
    pub cpu_usage: Option<f64>,
    pub memory_usage: Option<i64>,
}

#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
pub struct PodResources {
    pub reserved_cpu: f64,
    pub reserved_memory: u64,
    pub max_cpu: f64,
    pub max_memory: u64,
}

impl PodResources {
    pub fn from_template(resources: Option<&crate::types::Resources>) -> Self {
        let request = resources.and_then(|r| r.requests.as_ref());
        let limit = resources.and_then(|r| r.limits.as_ref());
        let memory = |cap: &crate::types::Capacity| {
            cap.memory
                .as_deref()
                .and_then(|v| crate::types::parse_bytes(v).ok())
        };
        let reserved_cpu = request.and_then(|r| r.cpu).unwrap_or_default();
        let reserved_memory = request.and_then(memory).unwrap_or_default();
        Self {
            reserved_cpu,
            reserved_memory,
            max_cpu: limit.and_then(|r| r.cpu).unwrap_or(reserved_cpu),
            max_memory: limit.and_then(memory).unwrap_or(reserved_memory),
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum PodStatus {
    Pending,
    Pulling,
    Starting,
    Running,
    Ready,
    Draining,
    Stopped,
    Failed,
    Unknown,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Machine {
    pub id: String,
    pub address: String,
    pub role: MachineRole,
    pub raft_role: Option<RaftRole>,
    pub ingress: bool,
    pub zone: Option<String>,
    pub cloud: Option<String>,
    pub instance_id: Option<String>,
    pub instance_type: Option<String>,
    pub labels: Labels,
    pub architecture: String,
    pub daemon_version: String,
    #[serde(rename = "state")]
    pub status: MachineStatus,
    pub idle_since: Option<Millis>,
    pub last_seen: Option<Millis>,
    pub resources: ClusterResources,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum MachineRole {
    #[default]
    Worker,
    Controller,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RaftRole {
    Leader,
    Follower,
    Learner,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum MachineStatus {
    Joining,
    Active,
    Suspect,
    Unreachable,
    Draining,
    Left,
}

/// §10.3: one committed change of a resource.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Revision {
    pub id: u64,
    pub kind: DeploymentKind,
    pub resource_id: String,
    pub created_at: Millis,
    pub spec: Value,
    pub resolved_images: BTreeMap<String, String>,
}

/// §9 Token. `value` and `bootstrap` are set only in the issuance answer and never printed.
#[derive(Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Token {
    pub id: String,
    pub scope: Scope,
    pub value: Option<String>,
    pub bootstrap: Option<String>,
    pub expires_at: Option<Millis>,
    pub uses_left: Option<u32>,
    /// A deploy token's workloads (`app/web`, `job/report`); absent for other scopes.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub workloads: Option<Vec<String>>,
}

impl fmt::Debug for Token {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Token")
            .field("id", &self.id)
            .field("scope", &self.scope)
            .field("expires_at", &self.expires_at)
            .field("uses_left", &self.uses_left)
            .finish_non_exhaustive()
    }
}

/// `POST /v2/tokens/{id}:confirm`.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct TokenConfirmed {
    pub id: String,
    pub active: bool,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct SecretInfo {
    pub name: String,
    pub version: u64,
    pub updated_at: Millis,
}

/// `GET /v2/volumes` item and `GET /v2/apps/{app_id}/volumes/{name}`.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct VolumeEntry {
    pub app_id: String,
    pub path: String,
    pub volume: VolumeDecl,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct VolumeStatus {
    pub volume_id: String,
    #[serde(rename = "type")]
    pub kind: VolumeType,
    pub app_incarnation: u64,
    pub request_id: Option<String>,
    pub app_id: String,
    pub name: String,
    pub slot: Option<u32>,
    pub backing: VolumeBacking,
    pub external_id: Option<String>,
    pub zone: Option<String>,
    pub machine_id: Option<String>,
    pub size_bytes: Option<u64>,
    pub state: VolumeState,
    pub message: Option<String>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum VolumeBacking {
    Local,
    External,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum VolumeState {
    Pending,
    Creating,
    Attaching,
    Available,
    Detaching,
    Detached,
    Resizing,
    Retained,
    Deleting,
    Failed,
    Unknown,
}

/// Answer of a volume handler call (`:ready`, `:detached`, ...).
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Applied {
    pub applied: bool,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct CronRun {
    pub id: String,
    pub cron_id: String,
    pub revision: u64,
    pub attempt: u32,
    pub state: CronRunState,
    pub created_at: Millis,
    pub started_at: Option<Millis>,
    pub finished_at: Option<Millis>,
    pub exit_code: Option<i64>,
    pub message: Option<String>,
    // extend here: P10 (usage)
    pub usage: Option<UsageRow>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum CronRunState {
    Skipped,
    Unknown,
    Pending,
    Running,
    Succeeded,
    Failed,
    Cancelled,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Delivery {
    pub id: String,
    pub event_id: u64,
    pub attempts: u32,
    pub state: DeliveryState,
    pub last_attempt_at: Option<Millis>,
    pub pod_id: Option<String>,
    pub message: Option<String>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum DeliveryState {
    Pending,
    Delivered,
    Failed,
}

#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct UsageRow {
    pub day: Option<String>,
    /// (P10) A group value a row does not have is `null` (plan `usage.md`).
    pub group: BTreeMap<String, Option<String>>,
    pub pod_ms: u64,
    pub cpu_reserved_core_ms: u64,
    pub cpu_used_core_ms: u64,
    pub cpu_burst_core_ms: u64,
    pub memory_reserved_mib_ms: u64,
    pub memory_used_mib_ms: u64,
    pub memory_burst_mib_ms: u64,
    pub disk_mib_ms: u64,
    pub complete: bool,
}

/// Money as decimal strings, rounded once to the currency's minor unit.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct CostRow {
    pub day: Option<String>,
    pub group: BTreeMap<String, Option<String>>,
    pub currency: String,
    pub cpu: String,
    pub memory: String,
    pub disk: String,
    pub total: String,
    pub complete: bool,
}

/// `DELETE` answers of declarations: `{"revision", "removed"}`.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Removed {
    pub revision: u64,
    pub removed: bool,
}

/// `DELETE` answers without a revision (secrets, machines).
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct RemovedOnly {
    pub removed: bool,
}

/// `DELETE /v2/tokens/{id}`.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Revoked {
    pub revoked: bool,
}

// ───────────────────────────── §10 deployments ─────────────────────────────

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Deployment {
    pub id: String,
    pub kind: DeploymentKind,
    pub resource_id: String,
    pub app_id: Option<String>,
    pub revision: u64,
    pub action: DeploymentAction,
    pub changes: Vec<Change>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum DeploymentKind {
    App,
    Batch,
    Connection,
    Cron,
    Webhook,
    Prices,
    MachineScale,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum DeploymentAction {
    Created,
    Updated,
    Unchanged,
    Restarted,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Change {
    pub action: ChangeAction,
    /// `app`, `connection`, `cron`, `webhook`, `prices`, `route`, `volume`, `handler`.
    pub kind: String,
    pub resource_id: String,
    pub requires_rollout: bool,
    /// Changed leaf path (§5 syntax) -> before and after.
    pub diff: BTreeMap<String, DiffEntry>,
}

/// `create`, `update`, `remove` (plan `deployments.md` "`Change`").
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ChangeAction {
    Create,
    Update,
    /// On the wire `"remove"` (the plan's name); the variant keeps its name for callers.
    #[serde(rename = "remove")]
    Delete,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct DiffEntry {
    pub before: Value,
    pub after: Value,
}

/// `GET /v2/deployments/{id}`.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct DeploymentStatus {
    pub deployment_id: String,
    pub revision: u64,
    pub state: DeploymentState,
    pub apps: Vec<AppStatus>,
    pub message: Option<String>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum DeploymentState {
    Pending,
    RollingOut,
    Ready,
    Failed,
    Superseded,
    Stopped,
    /// `AppStatus.state` only (decision 47): the app rolled out and has fewer ready pods on
    /// reachable machines than desired. Never a deployment's own state.
    Degraded,
}

// ───────────────────────────── §12 events ─────────────────────────────

/// §12.1: one object, identical in `watch`, webhooks and `NCA_EVENT`.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct Event {
    pub id: u64,
    pub cursor: u64,
    #[serde(rename = "type")]
    pub event_type: String,
    pub timestamp: Millis,
    pub cluster_id: String,
    pub app_id: Option<String>,
    pub machine_id: Option<String>,
    pub data: Value,
}
