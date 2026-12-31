//! Owner: D. Plan: Decisions ("Containers and image pulls"), Contracts (`trait
//! ContainerRuntime`), Protocol rules ("Boot fencing": restart policy `no`).
//!
//! Docker Engine API over `/var/run/docker.sock`, spoken with `hyper` (HTTP/1.1 client
//! connection over a `tokio::net::UnixStream`, `hyper_util::rt::TokioIo`). No `bollard`:
//! the handful of endpoints used (images/create, containers create/start/stop/delete/json,
//! exec, logs, stats, networks, events) are cheaper to call directly than to adapt.
//!
//! Every name that reaches the API is validated ([`valid_name`], [`valid_image`]) and every
//! query value is percent-encoded. Secret values (registry passwords, env) never reach a log
//! line: only the container name and status codes are logged.

use crate::contract::validate::MIN_MEMORY;
use crate::types::*;
use crate::{ContainerRuntime, Error, Result};
use async_trait::async_trait;
use base64::Engine;
use bytes::{Buf, Bytes, BytesMut};
use http_body_util::{BodyExt, Full};
use hyper::body::Incoming;
use hyper::{Request, Response, StatusCode};
use hyper_util::rt::TokioIo;
use serde_json::{Value, json};
use std::collections::BTreeMap;
use std::net::Ipv4Addr;
use std::path::PathBuf;
use std::sync::atomic::Ordering::Relaxed;
use std::time::Duration;
use tokio::time::{Instant, timeout_at};

mod files;
mod pod_runtime;
mod registry;
pub(crate) use pod_runtime::{in_use, unregister};

/// Upper bound of a plain API call.
const CALL_TIMEOUT: Duration = Duration::from_secs(60);
/// Upper bound of an image pull.
const PULL_TIMEOUT: Duration = Duration::from_secs(30 * 60);
/// Maximum time between substantive updates in the Docker pull stream.
const PULL_IDLE_TIMEOUT: Duration = Duration::from_secs(5 * 60);
/// Upper bound of a non-interactive exec (hooks and probes pass their own, shorter).
const EXEC_TIMEOUT: Duration = Duration::from_secs(10 * 60);
/// Captured output of an exec, per stream.
const EXEC_OUTPUT_MAX: usize = 1 << 20;
/// Largest JSON response body read into memory.
const BODY_MAX: usize = 64 << 20;

/// The log of every container `nca` creates, whatever the host's Docker default, is at most
/// 50 MiB on disk so that a workload that prints cannot fill the machine's disk: rotated
/// files, the oldest dropped first ([`LOG_MAX_FILES`] of [`LOG_MAX_SIZE`]; Docker reads
/// `10m` as 10 MB, so 47.7 MiB in all). The driver is named because `nca` reads logs back
/// through the Docker API (`logs`, job log capture), and the host's default may be a driver
/// that cannot be read back or has no size limit.
const LOG_DRIVER: &str = "json-file";
const LOG_MAX_SIZE: &str = "10m";
const LOG_MAX_FILES: &str = "5";

/// The oldest Docker Engine API the daemon works with: 1.42, Docker Engine 23.0. The newest
/// request it relies on is `POST /containers/{id}/stop?signal=SIGTERM`, whose `signal` came
/// in 1.42: an older Engine ignores it and stops a pod with the image's `STOPSIGNAL` instead.
/// Everything else is older: `one-shot` on stats (1.41), `GET /distribution` (1.30),
/// `HostConfig.Mounts` and `NanoCpus` (1.25), `PidsLimit` (1.23). The bridge option
/// `gateway_mode_ipv4` is needed from Docker 28 on and ignored by older Engines.
pub const MIN_API_VERSION: (u32, u32) = (1, 42);
/// Upper bound of the host check's `GET /_ping`.
const PING_TIMEOUT: Duration = Duration::from_secs(5);

/// `"1.45"` -> `(1, 45)`; `None` for anything else.
fn api_version(s: &str) -> Option<(u32, u32)> {
    let (major, minor) = s.trim().split_once('.')?;
    Some((major.parse().ok()?, minor.parse().ok()?))
}

/// Processes and threads of every container `nca` creates: a fork bomb
/// or a runaway process stops here and cannot exhaust the machine's process table.
const PIDS_LIMIT: i64 = 4096;

/// `HostConfig.LogConfig` of a container `nca` creates.
fn log_config() -> Value {
    json!({"Type": LOG_DRIVER, "Config": {"max-size": LOG_MAX_SIZE, "max-file": LOG_MAX_FILES}})
}

/// A pull closes its Engine connection on cancellation, including while waiting for
/// response headers. Other operations retain Hyper's usual detached driver.
struct ConnectionTask(Option<tokio::task::JoinHandle<()>>);

impl Drop for ConnectionTask {
    fn drop(&mut self) {
        if let Some(task) = &self.0 {
            task.abort();
        }
    }
}

#[derive(Default)]
struct PullProgress {
    line: Vec<u8>,
    oversized: bool,
    /// High-water byte count per layer and phase. A repeated status or blank keepalive
    /// does not advance the deadline. The limit bounds memory for malformed streams.
    high_water: BTreeMap<(String, String), u64>,
}

impl PullProgress {
    fn event(&mut self, image: &str) -> Result<bool> {
        let value = (!self.oversized)
            .then(|| serde_json::from_slice::<Value>(&self.line).ok())
            .flatten();
        self.line.clear();
        self.oversized = false;
        let Some(value) = value else { return Ok(false) };
        if let Some(error) = value.get("error").and_then(Value::as_str) {
            return Err(Error::unavailable(format!("pull {image}: {error}")));
        }
        let Some(status) = value.get("status").and_then(Value::as_str) else {
            return Ok(false);
        };
        let layer = value.get("id").and_then(Value::as_str).unwrap_or("");
        if status.is_empty() || status.len() > 256 || layer.len() > 256 {
            return Ok(false);
        }
        let phase = (layer.to_string(), status.to_string());
        let current = value
            .pointer("/progressDetail/current")
            .and_then(Value::as_u64)
            .unwrap_or(0);
        if let Some(high) = self.high_water.get_mut(&phase) {
            let advanced = current > *high;
            *high = (*high).max(current);
            return Ok(advanced);
        }
        if self.high_water.len() >= 4096 {
            return Ok(false);
        }
        self.high_water.insert(phase, current);
        Ok(true)
    }

    fn update(&mut self, image: &str, data: &[u8]) -> Result<bool> {
        let mut advanced = false;
        for &byte in data {
            if byte == b'\n' {
                advanced |= self.event(image)?;
            } else if self.line.len() < 64 * 1024 {
                self.line.push(byte);
            } else {
                self.oversized = true;
            }
        }
        Ok(advanced)
    }
}

pub struct Docker {
    pub socket: PathBuf,
    files: files::Snapshots,
    pods: pod_runtime::PodRuntime,
    slow_registries: registry::SlowRegistries,
    /// The platforms `image_present` read of digest-pinned images, by reference: each is used
    /// once, by the start that follows.
    read_platforms: std::sync::Mutex<BTreeMap<String, Option<String>>>,
    /// [`Docker::mem_total`], once read.
    mem_total: std::sync::OnceLock<u64>,
    /// What `list` read with an inspect, by container id: kept while the listed state and
    /// exit code stay the same, dropped by `start` (a restart of the same container).
    inspected: std::sync::Mutex<std::collections::HashMap<String, Inspected>>,
    /// Counts the starts: an inspect that one overtook tells of the run before it.
    starts: std::sync::atomic::AtomicU64,
}

/// A container's start time, OOM flag, CPU limit and address on our network, read from
/// `GET /containers/{id}/json` (the list carries only the creation time, which a restart of
/// the same container keeps).
#[derive(Clone, Copy)]
struct Inspected {
    state: ContainerState,
    exit_code: Option<i64>,
    started_at: Option<Millis>,
    oom_killed: bool,
    cpu_limited: bool,
    ip: Option<Ipv4Addr>,
}

/// Container ids and names, network and bridge names: `[A-Za-z0-9][A-Za-z0-9_.-]*`, at most
/// 128 bytes.
pub fn valid_name(s: &str) -> bool {
    !s.is_empty()
        && s.len() <= 128
        && s.as_bytes()[0].is_ascii_alphanumeric()
        && s.bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b'-'))
}

/// Image references: registry, path, tag and digest characters only.
pub fn valid_image(s: &str) -> bool {
    !s.is_empty()
        && s.len() <= 512
        && !s.starts_with('-')
        && s.bytes().all(|b| {
            b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b'-' | b'/' | b':' | b'@')
        })
}

fn check_name(s: &str) -> Result<&str> {
    if valid_name(s) {
        Ok(s)
    } else {
        Err(Error::invalid(format!("invalid docker name {s:?}")))
    }
}

/// Percent-encodes a query value (RFC 3986 unreserved characters pass through).
pub fn encode(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for b in s.bytes() {
        if b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.' | b'~') {
            out.push(b as char);
        } else {
            out.push_str(&format!("%{b:02X}"));
        }
    }
    out
}

/// Splits `reg.io/a/b:tag@sha256:..` into the repository and the tag or digest.
pub fn split_image(image: &str) -> (String, Option<String>) {
    if let Some((repo, digest)) = image.split_once('@') {
        return (repo.to_string(), Some(digest.to_string()));
    }
    let last_slash = image.rfind('/').map(|i| i + 1).unwrap_or(0);
    match image[last_slash..].rfind(':') {
        Some(i) => (
            image[..last_slash + i].to_string(),
            Some(image[last_slash + i + 1..].to_string()),
        ),
        None => (image.to_string(), None),
    }
}

/// `Os` and `Architecture` of an image's config as `os/architecture`, `None` when it names
/// neither.
fn config_platform(inspected: &Value) -> Option<String> {
    let field = |key: &str| {
        inspected
            .get(key)
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .map(str::to_ascii_lowercase)
    };
    let (os, architecture) = (field("Os")?, field("Architecture")?);
    Some(format!(
        "{os}/{}",
        crate::machine::facts::architecture(&architecture)
    ))
}

/// Repository without its tag or digest.
pub fn repository(image: &str) -> String {
    let (repo, _) = split_image(image);
    match repo.rsplit_once(':') {
        // `repo:tag@digest`: strip the tag as well.
        Some((r, t)) if !t.contains('/') => r.to_string(),
        _ => repo,
    }
}

fn registry_auth_header(auth: &RegistryAuth) -> Result<String> {
    let credentials = json!({
        "username": auth.username,
        "password": auth.password,
        "serveraddress": auth.server,
    });
    Ok(base64::engine::general_purpose::URL_SAFE.encode(serde_json::to_vec(&credentials)?))
}

fn map_status(status: StatusCode, body: &[u8]) -> Error {
    let message = serde_json::from_slice::<Value>(body)
        .ok()
        .and_then(|v| {
            v.get("message")
                .and_then(|m| m.as_str())
                .map(str::to_string)
        })
        .unwrap_or_else(|| String::from_utf8_lossy(&body[..body.len().min(512)]).into_owned());
    let message = format!("docker: {} {}", status.as_u16(), message);
    match status.as_u16() {
        400 => Error::invalid(message),
        404 => Error::not_found(message),
        409 => Error::conflict(message),
        _ => Error::unavailable(message),
    }
}

/// Texts by which Docker (and containerd under it) reports a registry that refused a request
/// for want of a login, or of a valid one, matched lowercase:
/// - `no basic auth credentials`: distribution's `ErrNoBasicAuthCredentials`, a basic-auth
///   registry asked with no login (containerd: `authorization failed: no basic auth
///   credentials`);
/// - `unauthorized`, `authentication required`: errcode `UNAUTHORIZED` (`unauthorized:
///   authentication required`, or the registry's own text such as `unauthorized: incorrect
///   username or password`), and containerd's `401 Unauthorized` status;
/// - `access denied`: Docker's `pull access denied for <repo>, repository does not exist or
///   may require 'docker login'` and containerd's `pull access denied, repository does not
///   exist or may require authorization`;
/// - `requested access to the resource is denied`: errcode `DENIED`;
/// - `authorization failed`: containerd's `ErrInvalidAuthorization`;
/// - `403 forbidden`, `http 403 response`: a 403 as containerd reports its status, and as
///   distribution reports one whose body it cannot read.
///
/// Not matched, because they mean something else: a bare `denied` (`permission denied` is a
/// local file error), `failed to authorize` alone (also a token server that cannot be reached)
/// and a bare `forbidden`.
const REFUSALS: [&str; 8] = [
    "no basic auth credentials",
    "unauthorized",
    "authentication required",
    "access denied",
    "requested access to the resource is denied",
    "authorization failed",
    "403 forbidden",
    "http 403 response",
];

/// Whether a Docker error text is a registry refusing the login or its absence.
fn registry_refusal(message: &str) -> bool {
    let lower = message.to_ascii_lowercase();
    REFUSALS.iter().any(|r| lower.contains(r))
}

/// The daemon's words for a registry that refused access to `image`, with what to do: check
/// the name (Docker Hub refuses one that does not exist the same way) or declare a login when
/// none was given, check the login when one was. Never Docker's text, which is
/// the registry's, and never a credential.
pub(crate) fn registry_refused(image: &str, login: bool) -> String {
    if login {
        format!(
            "the registry refused access to image {image:?} with the credentials declared on \
             it: check the username and password (or the access keys) of the image's credentials"
        )
    } else {
        format!(
            "the registry refused access to image {image:?}, which was given no credentials: \
             check the image's name, or declare the registry login in its credentials"
        )
    }
}

/// A pull error that is the registry's refusal becomes `forbidden` in the daemon's words (and
/// so asks a cached login again, `machine::reconciler::pull_with`); any other is unchanged.
fn pull_refusal(e: Error, image: &str, login: bool) -> Error {
    let relayed = matches!(
        e.code,
        crate::ErrorCode::Unavailable | crate::ErrorCode::NotFound
    );
    if relayed && registry_refusal(&e.message) {
        Error::forbidden(registry_refused(image, login))
    } else {
        e
    }
}

async fn read_body(body: Incoming, max: usize) -> Result<Bytes> {
    let limited = http_body_util::Limited::new(body, max);
    match limited.collect().await {
        Ok(c) => Ok(c.to_bytes()),
        Err(e) => Err(Error::internal(format!("docker: body: {e}"))),
    }
}

/// Splits Docker's multiplexed stream (8-byte headers: stream, 0, 0, 0, size u32 BE).
#[derive(Default)]
struct Demux {
    buf: BytesMut,
}

impl Demux {
    /// Feeds bytes and returns the complete frames as (stream, payload).
    fn feed(&mut self, data: &[u8]) -> Vec<(u8, Bytes)> {
        self.buf.extend_from_slice(data);
        let mut out = Vec::new();
        loop {
            if self.buf.len() < 8 {
                break;
            }
            let stream = self.buf[0];
            let size =
                u32::from_be_bytes([self.buf[4], self.buf[5], self.buf[6], self.buf[7]]) as usize;
            if self.buf.len() < 8 + size {
                break;
            }
            self.buf.advance(8);
            out.push((stream, self.buf.split_to(size).freeze()));
        }
        out
    }
}

/// A longer run of log bytes without a line break is cut into lines of this size. A line of
/// an exact multiple of this size ends with its last cut piece: its line break adds no empty line.
const LOG_LINE_MAX: usize = 64 * 1024;

/// Turns the frames of `GET /containers/{id}/logs?timestamps=1` into lines. Each frame is
/// one log message of one stream, `<RFC 3339 nano timestamp> <bytes>`; a message without a
/// trailing line break (Docker splits lines longer than 16 KiB) continues in the next
/// message of the same stream, and the line keeps the time of its first part.
#[derive(Default)]
struct LogAssembler {
    demux: Demux,
    /// The unfinished line of stdout and of stderr, with its time (ns).
    partial: [Option<(i64, Vec<u8>)>; 2],
    /// Per stream: the last line went out as a cut piece and no byte has come since.
    at_cut: [bool; 2],
}

/// One assembled line and Docker's time of it in nanoseconds (what `since` takes).
type TimedLine = (i64, LogLine);

impl LogAssembler {
    fn line(nanos: i64, stream: LogSource, bytes: &[u8]) -> TimedLine {
        let text = String::from_utf8_lossy(bytes);
        (
            nanos,
            LogLine {
                timestamp: nanos.div_euclid(1_000_000),
                stream,
                message: text.trim_end_matches(['\n', '\r']).to_string(),
            },
        )
    }

    /// Splits `<timestamp> <message>`; a frame without a readable time gets the current one.
    fn timestamped(payload: &[u8]) -> (i64, &[u8]) {
        if let Some(space) = payload.iter().take(64).position(|b| *b == b' ') {
            let at = std::str::from_utf8(&payload[..space])
                .ok()
                .and_then(|s| chrono::DateTime::parse_from_rfc3339(s).ok())
                .and_then(|at| at.timestamp_nanos_opt());
            if let Some(at) = at {
                return (at, &payload[space + 1..]);
            }
        }
        (now_ms().saturating_mul(1_000_000), payload)
    }

    fn feed(&mut self, data: &[u8], out: &mut Vec<TimedLine>) {
        for (stream, payload) in self.demux.feed(data) {
            // 1 stdout, 2 stderr (0 is stdin, never sent for a log).
            let (slot, source) = match stream {
                2 => (1, LogSource::Stderr),
                _ => (0, LogSource::Stdout),
            };
            let (at, mut rest) = Self::timestamped(&payload);
            while !rest.is_empty() {
                let end = rest.iter().position(|b| *b == b'\n');
                let bytes = &rest[..end.unwrap_or(rest.len())];
                rest = end.map_or(&[][..], |end| &rest[end + 1..]);
                // A line break right after a cut ends the line that was cut: no empty line.
                if std::mem::take(&mut self.at_cut[slot]) && bytes.is_empty() {
                    continue;
                }
                let (time, buf) = self.partial[slot].get_or_insert_with(|| (at, Vec::new()));
                buf.extend_from_slice(bytes);
                while buf.len() >= LOG_LINE_MAX {
                    let head: Vec<u8> = buf.drain(..LOG_LINE_MAX).collect();
                    out.push(Self::line(*time, source, &head));
                    self.at_cut[slot] = buf.is_empty();
                }
                if end.is_some() {
                    if !std::mem::take(&mut self.at_cut[slot]) {
                        out.push(Self::line(*time, source, buf));
                    }
                    self.partial[slot] = None;
                } else if buf.is_empty() {
                    self.partial[slot] = None;
                }
            }
        }
    }

    /// The unfinished lines at the end of the log.
    fn finish(&mut self, out: &mut Vec<TimedLine>) {
        for (slot, source) in [(0, LogSource::Stdout), (1, LogSource::Stderr)] {
            self.at_cut[slot] = false;
            if let Some((time, buf)) = self.partial[slot].take() {
                if !buf.is_empty() {
                    out.push(Self::line(time, source, &buf));
                }
            }
        }
    }
}

// ── Order of stdout and stderr lines ──
//
// Docker stamps each log message when its copier reads it from the container's stdout or
// stderr pipe (one copier per stream, nanosecond wall-clock time), then writes it to the
// container's log. The two copiers race for the log writer, so the log's order can differ
// from the order of the timestamps by a message or so, and a line Docker split (longer than
// 16 KiB) is assembled here only after the lines of the other stream that came between its
// parts. When both streams are read, lines therefore go through [`Reorder`]: they come out in
// timestamp order, lines with equal timestamps in the order they were read, and `tail` keeps
// the last lines of that order. What stays undetermined:
//
// - The order in which the container wrote to stdout and to stderr within the time Docker
//   takes to read both pipes: the timestamps are Docker's read times, the two pipes are read
//   independently, and a program's own buffering (stdio buffers stdout but not stderr when it
//   is not a terminal) reorders before Docker sees anything.
// - Lines displaced by more than [`LOG_REORDER`] lines (a line split into very many parts while
//   the other stream writes) keep their place in the log.
// - While following, a line is held back at most [`LOG_REORDER_FLUSH`]; a line that reaches the
//   log later with an earlier timestamp than lines already sent is sent when it comes.
// - A followed tail resumes, per stream, after the newest line read of that stream, and at most
//   [`LOG_FOLLOW_OVERLAP_NS`] before the newest line read of either: a line that reaches the
//   log later than that, or is stamped after the machine's clock stepped back, is not sent.
// - Docker's `tail` counts log messages: a line split into parts counts once per part.

/// Lines held back to be put in timestamp order, and the extra lines a tail of both streams
/// reads for it.
const LOG_REORDER: usize = 128;
/// While following, lines held back for ordering go out after at most this long.
const LOG_REORDER_FLUSH: Duration = Duration::from_millis(50);
/// A followed tail of both streams resumes at most this long (ns) before the newest line read.
const LOG_FOLLOW_OVERLAP_NS: i64 = 5_000_000_000;

/// Puts log lines in timestamp order through a window of [`LOG_REORDER`] lines; equal
/// timestamps keep the order they were read in. Off: lines pass through unchanged (one stream
/// is already in order: one copier stamps it).
struct Reorder {
    on: bool,
    held: BTreeMap<(i64, u64), LogLine>,
    seq: u64,
    /// When the oldest line still held arrived.
    since: Option<Instant>,
}

impl Reorder {
    fn new(on: bool) -> Reorder {
        Reorder {
            on,
            held: BTreeMap::new(),
            seq: 0,
            since: None,
        }
    }

    /// Takes `line`; the lines now due go to `out`, in order.
    fn push(&mut self, (at, line): TimedLine, out: &mut Vec<TimedLine>) {
        if !self.on {
            out.push((at, line));
            return;
        }
        self.held.insert((at, self.seq), line);
        self.seq += 1;
        self.since.get_or_insert_with(Instant::now);
        while self.held.len() > LOG_REORDER {
            if let Some(((at, _), line)) = self.held.pop_first() {
                out.push((at, line));
            }
        }
    }

    /// Every line held, in order.
    fn flush(&mut self, out: &mut Vec<TimedLine>) {
        while let Some(((at, _), line)) = self.held.pop_first() {
            out.push((at, line));
        }
        self.since = None;
    }

    /// When the lines held are due while following.
    fn due(&self) -> Option<Instant> {
        self.since
            .filter(|_| !self.held.is_empty())
            .map(|t| t + LOG_REORDER_FLUSH)
    }
}

fn stream_slot(stream: LogSource) -> usize {
    match stream {
        LogSource::Stdout => 0,
        LogSource::Stderr => 1,
    }
}

/// What a backlog read of each stream: its newest timestamp (ns) and how many lines carry
/// exactly that time. A followed read that resumes after the backlog skips what it covers.
#[derive(Clone, Copy, Debug, Default)]
struct Seen {
    last: [Option<(i64, usize)>; 2],
}

impl Seen {
    fn note(&mut self, at: i64, stream: LogSource) {
        let last = &mut self.last[stream_slot(stream)];
        match last {
            Some((t, n)) if at == *t => *n += 1,
            // The clock stepped back: the newest stays.
            Some((t, _)) if at < *t => {}
            _ => *last = Some((at, 1)),
        }
    }

    /// Whether a followed line was read already: older than its stream's newest line read,
    /// or one of the lines read at exactly that time.
    fn covers(&mut self, at: i64, stream: LogSource) -> bool {
        match &mut self.last[stream_slot(stream)] {
            None => false,
            Some((t, _)) if at < *t => true,
            Some((t, n)) if at == *t && *n > 0 => {
                *n -= 1;
                true
            }
            Some(_) => false,
        }
    }

    /// Where a followed read resumes (Docker's `since`, which keeps lines at that very time):
    /// the oldest of the streams' newest lines, so a line one copier stamped before the other
    /// stream's last line but wrote after the backlog was read still comes; at most
    /// [`LOG_FOLLOW_OVERLAP_NS`] before the newest line, so a stream that has been silent
    /// does not make Docker send the other stream's whole log again. `None`: nothing was read.
    fn since(&self) -> Option<i64> {
        let lasts = self.last.iter().flatten().map(|(t, _)| *t);
        let oldest = lasts.clone().min()?;
        let newest = lasts.max()?;
        Some(oldest.max(newest.saturating_sub(LOG_FOLLOW_OVERLAP_NS)))
    }
}

/// A finished (not followed) log body: its last `keep` lines (every line when `None`), in
/// timestamp order when `reorder`, and what was read of each stream.
async fn read_backlog(
    mut body: Incoming,
    keep: Option<usize>,
    reorder: bool,
) -> Result<(std::collections::VecDeque<LogLine>, Seen)> {
    let mut lines = LogAssembler::default();
    let mut order = Reorder::new(reorder);
    let mut seen = Seen::default();
    let (mut raw, mut due) = (Vec::new(), Vec::new());
    let mut kept = std::collections::VecDeque::new();
    loop {
        let end = match body.frame().await {
            Some(frame) => {
                if let Some(data) = frame.map_err(Error::from)?.data_ref() {
                    lines.feed(data, &mut raw);
                }
                false
            }
            None => {
                lines.finish(&mut raw);
                true
            }
        };
        for line in raw.drain(..) {
            order.push(line, &mut due);
        }
        if end {
            order.flush(&mut due);
        }
        for (at, line) in due.drain(..) {
            seen.note(at, line.stream);
            kept.push_back(line);
            if keep.is_some_and(|n| kept.len() > n) {
                kept.pop_front();
            }
        }
        if end {
            return Ok((kept, seen));
        }
    }
}

/// Sends the lines of a log body to `tx` until it ends (an error is sent last) or the reader
/// goes away, in timestamp order when `reorder`. `seen`: what a backlog already read (those
/// lines are not sent again).
async fn pump_log(
    mut body: Incoming,
    tx: tokio::sync::mpsc::Sender<Result<LogLine>>,
    reorder: bool,
    mut seen: Option<Seen>,
) {
    let mut lines = LogAssembler::default();
    let mut order = Reorder::new(reorder);
    let (mut raw, mut due) = (Vec::new(), Vec::new());
    loop {
        let flush_at = order.due();
        // A reader that went away closes the Engine connection even while a followed
        // container is silent.
        let frame = tokio::select! {
            _ = tx.closed() => return,
            frame = body.frame() => Some(frame),
            // Lines held back for ordering go out once due.
            _ = tokio::time::sleep_until(flush_at.unwrap_or_else(Instant::now)),
                if flush_at.is_some() => None,
        };
        let end = match frame {
            None => {
                order.flush(&mut due);
                None
            }
            Some(Some(Ok(f))) => {
                if let Some(data) = f.data_ref() {
                    lines.feed(data, &mut raw);
                }
                None
            }
            Some(Some(Err(e))) => {
                lines.finish(&mut raw);
                Some(Some(Error::from(e)))
            }
            Some(None) => {
                lines.finish(&mut raw);
                Some(None)
            }
        };
        for line in raw.drain(..) {
            order.push(line, &mut due);
        }
        if end.is_some() {
            order.flush(&mut due);
        }
        for (at, line) in due.drain(..) {
            if seen.as_mut().is_some_and(|s| s.covers(at, line.stream)) {
                continue;
            }
            if tx.send(Ok(line)).await.is_err() {
                return;
            }
        }
        if let Some(error) = end {
            if let Some(e) = error {
                let _ = tx.send(Err(e)).await;
            }
            return;
        }
    }
}

impl Docker {
    pub fn new(socket: PathBuf) -> Docker {
        Docker {
            socket,
            files: Default::default(),
            pods: Default::default(),
            slow_registries: Default::default(),
            read_platforms: Default::default(),
            mem_total: std::sync::OnceLock::new(),
            inspected: std::sync::Mutex::default(),
            starts: Default::default(),
        }
    }

    /// `State.StartedAt` (ms; `None` for a container that never started), `State.OOMKilled`
    /// and whether a CPU limit is set, of a listed container, inspected once per listed state
    /// and exit code. An inspect that fails leaves the creation time as the start and is
    /// retried on the next pass.
    async fn inspected(
        &self,
        id: &str,
        state: ContainerState,
        exit_code: Option<i64>,
        created: Option<Millis>,
    ) -> Inspected {
        let cached = self
            .inspected
            .lock()
            .ok()
            .and_then(|m| m.get(id).copied())
            .filter(|i| i.state == state && i.exit_code == exit_code);
        if let Some(i) = cached {
            return i;
        }
        let starts = self.starts.load(Relaxed);
        let mut read = Inspected {
            state,
            exit_code,
            started_at: created,
            oom_killed: false,
            cpu_limited: true,
            ip: None,
        };
        let info = match self
            .call_json("GET", &format!("/containers/{id}/json"), None)
            .await
        {
            Ok(info) => info,
            Err(_) => return read,
        };
        read.started_at = info
            .pointer("/State/StartedAt")
            .and_then(Value::as_str)
            .and_then(|at| chrono::DateTime::parse_from_rfc3339(at).ok())
            .filter(|at| at.timestamp() > 0)
            .map(|at| at.timestamp_millis());
        read.oom_killed = state == ContainerState::Exited
            && info
                .pointer("/State/OOMKilled")
                .and_then(Value::as_bool)
                .unwrap_or(false);
        read.cpu_limited = info
            .pointer("/HostConfig/NanoCpus")
            .and_then(Value::as_u64)
            .is_some_and(|n| n > 0);
        read.ip = info["Config"]["Labels"][labels::IP]
            .as_str()
            .and_then(|ip| ip.parse().ok());
        if let Ok(mut m) = self.inspected.lock()
            && self.starts.load(Relaxed) == starts
        {
            m.insert(id.to_string(), read);
        }
        read
    }

    /// `GET /containers/{id}/logs` with timestamps: the selected streams, `tail` (`all` or a
    /// count), `follow`, and `since` (ns) when given.
    async fn log_body(
        &self,
        id: &str,
        query: &LogQuery,
        tail: &str,
        follow: bool,
        since: Option<i64>,
    ) -> Result<Incoming> {
        let mut path = format!(
            "/containers/{id}/logs?stdout={}&stderr={}&timestamps=1&tail={tail}&follow={}",
            u8::from(query.stdout),
            u8::from(query.stderr),
            u8::from(follow),
        );
        if let Some(at) = since {
            path.push_str(&format!(
                "&since={}.{:09}",
                at.div_euclid(1_000_000_000),
                at.rem_euclid(1_000_000_000)
            ));
        }
        let resp = tokio::time::timeout(CALL_TIMEOUT, self.send("GET", &path, None, &[]))
            .await
            .map_err(|_| Error::unavailable("docker: logs timed out"))??;
        let status = resp.status();
        if !status.is_success() {
            let bytes = read_body(resp.into_body(), BODY_MAX).await?;
            return Err(map_status(status, &bytes));
        }
        Ok(resp.into_body())
    }

    /// The memory of the machine Docker runs on (`MemTotal` of `GET /info`), read once.
    async fn mem_total(&self) -> Result<u64> {
        if let Some(total) = self.mem_total.get() {
            return Ok(*total);
        }
        let info = self.call_json("GET", "/info", None).await?;
        let total = info
            .get("MemTotal")
            .and_then(Value::as_u64)
            .filter(|t| *t > 0)
            .ok_or_else(|| Error::unavailable("docker: /info has no MemTotal"))?;
        Ok(*self.mem_total.get_or_init(|| total))
    }

    async fn send(
        &self,
        method: &str,
        path: &str,
        body: Option<Value>,
        headers: &[(&str, String)],
    ) -> Result<Response<Incoming>> {
        let (response, mut connection) = self
            .send_with_connection(method, path, body, headers)
            .await?;
        drop(connection.0.take());
        Ok(response)
    }

    async fn send_with_connection(
        &self,
        method: &str,
        path: &str,
        body: Option<Value>,
        headers: &[(&str, String)],
    ) -> Result<(Response<Incoming>, ConnectionTask)> {
        let stream = tokio::net::UnixStream::connect(&self.socket)
            .await
            .map_err(|e| Error::unavailable(format!("docker socket: {e}")))?;
        let (mut sender, conn) = hyper::client::conn::http1::handshake(TokioIo::new(stream))
            .await
            .map_err(Error::from)?;
        let connection = ConnectionTask(Some(tokio::spawn(async move {
            if let Err(e) = conn.await {
                tracing::debug!("docker connection closed: {e}");
            }
        })));
        let mut req = Request::builder()
            .method(method)
            .uri(path)
            .header(hyper::header::HOST, "docker");
        for (k, v) in headers {
            req = req.header(*k, v.as_str());
        }
        let bytes = match body {
            Some(v) => {
                req = req.header(hyper::header::CONTENT_TYPE, "application/json");
                Bytes::from(serde_json::to_vec(&v)?)
            }
            None => Bytes::new(),
        };
        let req = req
            .body(Full::new(bytes))
            .map_err(|e| Error::internal(format!("docker request: {e}")))?;
        let response = sender.send_request(req).await.map_err(Error::from)?;
        Ok((response, connection))
    }

    /// One call with the default timeout; returns the status and the body, mapping errors.
    async fn call(
        &self,
        method: &str,
        path: &str,
        body: Option<Value>,
        ok: &[u16],
    ) -> Result<(StatusCode, Bytes)> {
        let fut = async {
            let resp = self.send(method, path, body, &[]).await?;
            let status = resp.status();
            let bytes = read_body(resp.into_body(), BODY_MAX).await?;
            if status.is_success() || ok.contains(&status.as_u16()) {
                Ok((status, bytes))
            } else {
                Err(map_status(status, &bytes))
            }
        };
        tokio::time::timeout(CALL_TIMEOUT, fut)
            .await
            .map_err(|_| Error::unavailable(format!("docker: {method} timed out")))?
    }

    async fn call_json(&self, method: &str, path: &str, body: Option<Value>) -> Result<Value> {
        let (_, bytes) = self.call(method, path, body, &[]).await?;
        if bytes.is_empty() {
            return Ok(Value::Null);
        }
        serde_json::from_slice(&bytes).map_err(|e| Error::internal(format!("docker json: {e}")))
    }

    /// (1.2.2) The host process id of a running container's first process (`State.Pid`), for
    /// `net` to find the host end of its network interface.
    pub async fn pid(&self, id: &str) -> Result<u32> {
        let id = check_name(id)?;
        let info = self
            .call_json("GET", &format!("/containers/{id}/json"), None)
            .await?;
        info.pointer("/State/Pid")
            .and_then(Value::as_u64)
            .and_then(|pid| u32::try_from(pid).ok())
            .filter(|pid| *pid > 0)
            .ok_or_else(|| Error::unavailable(format!("container {id} is not running")))
    }

    /// Whether Docker knows the network `name`.
    pub async fn has_network(&self, name: &str) -> Result<bool> {
        let path = format!("/networks/{}", check_name(name)?);
        match self.call_json("GET", &path, None).await {
            Ok(_) => Ok(true),
            Err(e) if e.code == crate::ErrorCode::NotFound => Ok(false),
            Err(e) => Err(e),
        }
    }

    /// Creates the `nca` bridge network for this machine's block (bridge `nca0`, gateway
    /// `.1`, masquerade off) if missing. Called by `net` before `HostNet::ensure` routes.
    pub async fn ensure_network(&self, name: &str, bridge: &str, block: Ipv4Net) -> Result<()> {
        let name = check_name(name)?;
        let bridge = check_name(bridge)?;
        let subnet = block.trunc();
        let gateway = subnet
            .hosts()
            .next()
            .ok_or_else(|| Error::invalid(format!("block {block} has no host address")))?;
        match self
            .call_json("GET", &format!("/networks/{name}"), None)
            .await
        {
            Ok(v) => {
                let existing = v
                    .pointer("/IPAM/Config/0/Subnet")
                    .and_then(|s| s.as_str())
                    .unwrap_or_default();
                if existing != subnet.to_string() {
                    return Err(Error::conflict(format!(
                        "docker network {name} has subnet {existing:?}, want {subnet}"
                    )));
                }
                Ok(())
            }
            Err(e) if e.code == crate::ErrorCode::NotFound => {
                let body = json!({
                    "Name": name,
                    "Driver": "bridge",
                    "CheckDuplicate": true,
                    "IPAM": {"Config": [{"Subnet": subnet.to_string(), "Gateway": gateway.to_string()}]},
                    "Options": {
                        "com.docker.network.bridge.name": bridge,
                        "com.docker.network.bridge.enable_ip_masquerade": "false",
                        // Docker 28 otherwise drops traffic arriving from the overlay.
                        "com.docker.network.bridge.gateway_mode_ipv4": "nat-unprotected",
                        // The overlay's MTU: a pod packet that fits the pod interface
                        // also fits the WireGuard device to another machine.
                        "com.docker.network.driver.mtu": crate::net::overlay::MTU.to_string(),
                    },
                });
                match self.call("POST", "/networks/create", Some(body), &[]).await {
                    Ok(_) => Ok(()),
                    Err(e) if e.code == crate::ErrorCode::Conflict => Ok(()),
                    Err(e) => Err(e),
                }
            }
            Err(e) => Err(e),
        }
    }

    /// `GET /distribution/{image}/json`: the manifest digest and the Linux architectures the
    /// image supports, without pulling. With `auth_errors`, a registry that refuses the
    /// credentials (HTTP 401/403) is `forbidden`; otherwise every failure other than 404 is
    /// `unavailable` (the 1.0.0 answer of `resolve_image`).
    async fn distribution(
        &self,
        image: &str,
        auth: Option<&RegistryAuth>,
        auth_errors: bool,
    ) -> Result<ResolvedImage> {
        let path = format!("/distribution/{}/json", encode(image));
        let mut headers = Vec::new();
        if let Some(auth) = auth {
            headers.push(("X-Registry-Auth", registry_auth_header(auth)?));
        }
        let inspect = async {
            let response = self.send("GET", &path, None, &headers).await?;
            let status = response.status();
            if status == StatusCode::NOT_FOUND {
                return Err(Error::not_found("registry image not found"));
            }
            if auth_errors
                && (status == StatusCode::UNAUTHORIZED || status == StatusCode::FORBIDDEN)
            {
                return Err(Error::forbidden(registry_refused(image, auth.is_some())));
            }
            if !status.is_success() {
                // Docker answers 500 for registry errors it relays, unauthorised pulls
                // included; its message says which.
                let bytes = read_body(response.into_body(), BODY_MAX)
                    .await
                    .unwrap_or_default();
                let message = serde_json::from_slice::<Value>(&bytes)
                    .ok()
                    .and_then(|v| v.get("message").and_then(Value::as_str).map(str::to_string))
                    .unwrap_or_default();
                let lower = message.to_ascii_lowercase();
                if auth_errors && registry_refusal(&message) {
                    return Err(Error::forbidden(registry_refused(image, auth.is_some())));
                }
                if auth_errors
                    && (lower.contains("manifest unknown") || lower.contains("not found"))
                {
                    return Err(Error::not_found("registry image not found"));
                }
                return Err(Error::unavailable(format!(
                    "Docker registry inspection failed with HTTP {status}"
                )));
            }
            let bytes = read_body(response.into_body(), BODY_MAX).await?;
            let result: Value = serde_json::from_slice(&bytes).map_err(|_| {
                Error::unavailable("Docker returned an invalid distribution descriptor")
            })?;
            let digest = result
                .pointer("/Descriptor/digest")
                .and_then(Value::as_str)
                .ok_or_else(|| {
                    Error::unavailable("Docker distribution descriptor has no digest")
                })?;
            let mut platforms: Vec<String> = result
                .get("Platforms")
                .and_then(Value::as_array)
                .map(|list| {
                    list.iter()
                        .filter(|p| {
                            p.get("os")
                                .and_then(Value::as_str)
                                .is_none_or(|os| os.is_empty() || os == "linux")
                        })
                        .filter_map(|p| p.get("architecture").and_then(Value::as_str))
                        .filter(|a| !a.is_empty() && *a != "unknown")
                        .map(str::to_string)
                        .collect()
                })
                .unwrap_or_default();
            platforms.sort();
            platforms.dedup();
            Ok(ResolvedImage {
                digest: ImageDigest(digest.to_string()),
                platforms,
            })
        };
        tokio::time::timeout(CALL_TIMEOUT, inspect)
            .await
            .map_err(|_| Error::unavailable("Docker registry inspection timed out"))?
    }

    /// Reads a streaming body to its end, invoking `on_chunk` for each data frame.
    async fn drain(
        mut body: Incoming,
        mut on_chunk: impl FnMut(&[u8]) -> Result<()>,
    ) -> Result<()> {
        while let Some(frame) = body.frame().await {
            let frame = frame.map_err(Error::from)?;
            if let Some(data) = frame.data_ref() {
                on_chunk(data)?;
            }
        }
        Ok(())
    }

    async fn pull_inner(&self, image: &str, auth: Option<&RegistryAuth>) -> Result<ImageDigest> {
        self.pull_stream(image, auth)
            .await
            .map_err(|e| pull_refusal(e, image, auth.is_some()))
    }

    async fn pull_stream(&self, image: &str, auth: Option<&RegistryAuth>) -> Result<ImageDigest> {
        // A `repo:tag@digest` reference pulls the digest; a bare repository pulls `latest`.
        let from_image_repo = repository(image);
        let tag = Some(split_image(image).1.unwrap_or_else(|| "latest".to_string()));
        let mut path = format!("/images/create?fromImage={}", encode(&from_image_repo));
        if let Some(t) = &tag {
            path.push_str(&format!("&tag={}", encode(t)));
        }
        let mut headers = Vec::new();
        if let Some(a) = auth {
            headers.push(("X-Registry-Auth", registry_auth_header(a)?));
        }
        let mut deadline = Instant::now() + PULL_IDLE_TIMEOUT;
        let idle = |_| Error::unavailable(format!("pull {image}: no progress for 5 minutes"));
        let (resp, connection) = timeout_at(
            deadline,
            self.send_with_connection("POST", &path, None, &headers),
        )
        .await
        .map_err(idle)??;
        let status = resp.status();
        if !status.is_success() {
            let bytes = timeout_at(deadline, read_body(resp.into_body(), BODY_MAX))
                .await
                .map_err(idle)??;
            return Err(map_status(status, &bytes));
        }
        // The progress stream reports failures as `{"error": ...}` lines.
        let mut body = resp.into_body();
        let mut progress = PullProgress::default();
        while let Some(frame) = timeout_at(deadline, body.frame()).await.map_err(idle)? {
            let frame = frame.map_err(Error::from)?;
            if let Some(chunk) = frame.data_ref() {
                if progress.update(image, chunk)? {
                    deadline = Instant::now() + PULL_IDLE_TIMEOUT;
                }
            }
        }
        progress.event(image)?;
        drop(connection);
        if let Some(d) = tag.as_deref().filter(|t| t.starts_with("sha256:")) {
            return Ok(ImageDigest(d.to_string()));
        }
        // Resolve the tag to the repository digest.
        let reference = match &tag {
            Some(t) => format!("{from_image_repo}:{t}"),
            None => from_image_repo.clone(),
        };
        let v = self
            .call_json("GET", &format!("/images/{}/json", encode(&reference)), None)
            .await?;
        let digests = v
            .get("RepoDigests")
            .and_then(|d| d.as_array())
            .cloned()
            .unwrap_or_default();
        let mut first = None;
        for d in digests.iter().filter_map(|d| d.as_str()) {
            if let Some((r, digest)) = d.split_once('@') {
                if r == from_image_repo || r.ends_with(&format!("/{from_image_repo}")) {
                    return Ok(ImageDigest(digest.to_string()));
                }
                first.get_or_insert_with(|| digest.to_string());
            }
        }
        if let Some(d) = first {
            return Ok(ImageDigest(d));
        }
        v.get("Id")
            .and_then(|i| i.as_str())
            .map(|s| ImageDigest(s.to_string()))
            .ok_or_else(|| Error::unavailable(format!("pull {image}: no digest")))
    }

    async fn exec_inner(&self, id: &str, cmd: &[String]) -> Result<ExecOutput> {
        let v = self
            .call_json(
                "POST",
                &format!("/containers/{id}/exec"),
                Some(json!({"AttachStdout": true, "AttachStderr": true, "Tty": false, "Cmd": cmd})),
            )
            .await?;
        let exec_id = v
            .get("Id")
            .and_then(|i| i.as_str())
            .filter(|i| valid_name(i))
            .ok_or_else(|| Error::unavailable("docker exec: no id"))?
            .to_string();
        let resp = self
            .send(
                "POST",
                &format!("/exec/{exec_id}/start"),
                Some(json!({"Detach": false, "Tty": false})),
                &[],
            )
            .await?;
        let status = resp.status();
        if !status.is_success() {
            let bytes = read_body(resp.into_body(), BODY_MAX).await?;
            return Err(map_status(status, &bytes));
        }
        let mut demux = Demux::default();
        let mut stdout = Vec::new();
        let mut stderr = Vec::new();
        Self::drain(resp.into_body(), |chunk| {
            for (stream, data) in demux.feed(chunk) {
                let out = if stream == 2 {
                    &mut stderr
                } else {
                    &mut stdout
                };
                let room = EXEC_OUTPUT_MAX.saturating_sub(out.len());
                out.extend_from_slice(&data[..data.len().min(room)]);
            }
            Ok(())
        })
        .await?;
        let v = self
            .call_json("GET", &format!("/exec/{exec_id}/json"), None)
            .await?;
        let exit_code = v.get("ExitCode").and_then(|c| c.as_i64()).unwrap_or(-1);
        Ok(ExecOutput {
            exit_code,
            stdout,
            stderr,
        })
    }
}

/// Whether one of Docker's events says that a workload ended or a network went.
fn concerns_us(event: &[u8]) -> bool {
    let Ok(event) = serde_json::from_slice::<Value>(event) else {
        return false;
    };
    match event["Type"].as_str() {
        Some("network") => true,
        Some("container") => {
            event["Action"] == "die" && event["Actor"]["Attributes"].get(labels::ALLOC).is_some()
        }
        _ => false,
    }
}

fn container_state(s: &str) -> ContainerState {
    match s {
        "created" => ContainerState::Created,
        "running" => ContainerState::Running,
        "paused" => ContainerState::Paused,
        "restarting" => ContainerState::Restarting,
        "removing" => ContainerState::Removing,
        "dead" => ContainerState::Dead,
        _ => ContainerState::Exited,
    }
}

// ── Reservations and burst limits (plans/1.1.0/cluster/app/pod_spec.md) ──
//
// A pod reserves `cpu` and `memory`; `max_cpu`/`max_memory` (else the reservation) are hard
// caps. A pod declared without one (1.3.1) has no `NanoCpus` or no `Memory` and all the other
// options. The scheduler keeps the reservations of a machine's pods within its allocatable
// resources. Docker options used, and what each does and does not guarantee:
//
// - `NanoCpus` = the CPU cap. CFS quota: the container never runs more than that many CPUs'
//   worth per 100 ms period, whatever is idle. A pod gets it when it is ready, at the latest
//   at the end of its start-up tolerance ([`labels::CPU_LIMIT`], [`Docker::limit_cpu`]): a
//   program does most of its work while it starts, and a quota would stretch that over many
//   periods. Until then its weight, that of a running pod, keeps it from its neighbours' CPU.
// - `CpuShares` = 1024 per reserved core ([`cpu_shares`]). Under contention CFS divides CPU
//   time among sibling cgroups in proportion to their weight, so a busy pod gets at least
//   its reservation and pods bursting above theirs are throttled back toward it. Not
//   guaranteed: the split is among the containers' sibling cgroups only (with the systemd
//   cgroup driver other services of `system.slice` share it too, at their own weights);
//   on cgroup v2 runc maps shares to `cpu.weight` (1-10000) with rounding, so reservations
//   below about 0.03 cores all get weight 1; an idle machine lets every pod burst to its cap.
// - `Memory` = `MemorySwap` = the hard limit: above it the kernel reclaims the container's
//   own page cache and then OOM-kills inside the container. No swap is added on top. Without
//   it the machine's memory is the limit, swap included if the machine has any.
// - `MemoryReservation` = the reservation (`memory.low` on cgroup v2, the soft limit on v1).
//   Under machine-wide memory pressure the kernel reclaims (page cache, swap) from cgroups
//   above their protection first. Not guaranteed: on cgroup v2 the protection only counts
//   as far as every ancestor cgroup grants it too (Docker leaves `system.slice` and
//   `/docker` unprotected unless the host configures them), and anonymous memory without
//   swap cannot be reclaimed at all, so this is best effort.
// - `OomScoreAdj` ([`burst_oom_score_adj`]) on pods that may burst (limit above the
//   reservation, or none): when the machine runs out of memory, the OOM killer picks the
//   process with the highest `rss + adj * total / 1000`; with `adj = 1000 * (1 - reserved
//   / total)` that is `total + (rss - reserved)`, so a process above its pod's reservation
//   outranks every process within one (pods without a burst keep adj 0 and can never pass
//   their reservation), and among those above, the largest overshoot goes first. Not
//   guaranteed: the kernel scores processes, not containers, so the rule is exact for a
//   one-process container and approximate for one with many processes (a container above
//   its reservation in sum whose processes are each small ranks lower); the OOM killer
//   kills one process, and the container survives if that was not its main process;
//   `total` is the machine's RAM while the kernel also counts swap; the daemon itself does
//   not pick or kill pods. For a pod without a memory maximum, which nothing else bounds,
//   `machine/memory_order.rs` makes the rule hold for many processes too.

/// The cgroup that Docker made for a container (cgroup v2; with the systemd or the cgroupfs
/// driver).
pub(crate) fn cgroup(id: &str) -> Option<PathBuf> {
    [
        format!("/sys/fs/cgroup/system.slice/docker-{id}.scope"),
        format!("/sys/fs/cgroup/docker/{id}"),
    ]
    .into_iter()
    .map(PathBuf::from)
    .find(|group| group.is_dir())
}

/// CPU weight for a reservation: Docker's 1024 shares per core, within 2..=262144.
fn cpu_shares(reserved_milli: u64) -> Option<u64> {
    (reserved_milli > 0).then(|| (reserved_milli.saturating_mul(1024) / 1000).clamp(2, 262_144))
}

/// OOM score adjustment of a pod that may use memory above `reserved` on a machine with
/// `total` bytes: `1000 - 1000 * reserved / total`, within 1..=1000.
pub(crate) fn burst_oom_score_adj(reserved: u64, total: u64) -> i64 {
    let share = (u128::from(reserved) * 1000 / u128::from(total.max(1))).min(1000) as i64;
    (1000 - share).clamp(1, 1000)
}

/// `"Exited (137) 2 minutes ago"` -> 137.
fn exit_code_of(status: &str) -> Option<i64> {
    let rest = status.strip_prefix("Exited (")?;
    rest.split(')').next()?.parse().ok()
}

#[async_trait]
impl ContainerRuntime for Docker {
    /// `GET /_ping` answers, and its `Api-Version` header is at least [`MIN_API_VERSION`].
    async fn check_host(&self) -> Result<()> {
        let socket = self.socket.display();
        let ping = async {
            let resp = self.send("GET", "/_ping", None, &[]).await?;
            let status = resp.status();
            let version = resp
                .headers()
                .get("api-version")
                .and_then(|v| v.to_str().ok())
                .map(str::to_string);
            let bytes = read_body(resp.into_body(), BODY_MAX).await?;
            if !status.is_success() {
                return Err(map_status(status, &bytes));
            }
            Ok(version)
        };
        let version = tokio::time::timeout(PING_TIMEOUT, ping)
            .await
            .map_err(|_| Error::unavailable("no answer within 5 s".to_string()))
            .and_then(|r| r)
            .map_err(|e| {
                Error::unavailable(format!(
                    "Docker Engine is not reachable at {socket} ({}): start it \
                     (systemctl start docker) or set docker_socket in /etc/nca/config.json",
                    e.message
                ))
            })?
            .unwrap_or_default();
        let (major, minor) = MIN_API_VERSION;
        if api_version(&version).is_none_or(|v| v < MIN_API_VERSION) {
            let found = if version.is_empty() {
                "no API version".to_string()
            } else {
                format!("API {version}")
            };
            return Err(Error::unavailable(format!(
                "Docker Engine at {socket} reports {found}, and nca needs API {major}.{minor} \
                 or newer (Docker Engine 23.0 or newer): upgrade Docker Engine"
            )));
        }
        Ok(())
    }

    async fn resolve_image(
        &self,
        image: &ImageRef,
        auth: Option<&RegistryAuth>,
    ) -> Result<ImageDigest> {
        if !valid_image(&image.0) {
            return Err(Error::invalid("invalid image reference"));
        }
        if let Some(digest) = crate::scheduler::pinned_digest(&image.0) {
            return Ok(digest);
        }
        Ok(self.distribution(&image.0, auth, false).await?.digest)
    }

    async fn inspect_image(
        &self,
        image: &ImageRef,
        auth: Option<&RegistryAuth>,
    ) -> Result<ResolvedImage> {
        if !valid_image(&image.0) {
            return Err(Error::invalid("invalid image reference"));
        }
        self.distribution(&image.0, auth, true).await
    }

    async fn manifest_architecture(
        &self,
        image: &ImageRef,
        digest: &ImageDigest,
        auth: Option<&RegistryAuth>,
    ) -> Option<String> {
        self.registry_architecture(&image.0, digest, auth).await
    }

    async fn image_present(&self, image: &ImageRef) -> Result<bool> {
        if !valid_image(&image.0) {
            return Err(Error::invalid(format!("invalid image {:?}", image.0)));
        }
        let path = format!("/images/{}/json", encode(&image.0));
        let (status, body) = self.call("GET", &path, None, &[404]).await?;
        if status == StatusCode::NOT_FOUND {
            return Ok(false);
        }
        // The start that follows asks for the platform: this answer has it.
        if crate::scheduler::pinned_digest(&image.0).is_some()
            && let Ok(v) = serde_json::from_slice::<Value>(&body)
            && let Ok(mut read) = self.read_platforms.lock()
        {
            read.insert(image.0.clone(), config_platform(&v));
        }
        Ok(true)
    }

    async fn pull(&self, image: &ImageRef, auth: Option<&RegistryAuth>) -> Result<ImageDigest> {
        if !valid_image(&image.0) {
            return Err(Error::invalid(format!("invalid image {:?}", image.0)));
        }
        if let Ok(mut read) = self.read_platforms.lock() {
            read.remove(&image.0);
        }
        tokio::time::timeout(PULL_TIMEOUT, self.pull_inner(&image.0, auth))
            .await
            .map_err(|_| Error::unavailable(format!("pull {} timed out", image.0)))?
    }

    /// `GET /images/{image}/json`: `Os` and `Architecture` of the image's config. An image
    /// whose config names neither is `None`.
    async fn image_platform(&self, image: &ImageRef) -> Result<Option<String>> {
        if !valid_image(&image.0) {
            return Err(Error::invalid(format!("invalid image {:?}", image.0)));
        }
        let read = self
            .read_platforms
            .lock()
            .ok()
            .and_then(|mut read| read.remove(&image.0));
        if let Some(platform) = read {
            return Ok(platform);
        }
        let v = self
            .call_json("GET", &format!("/images/{}/json", encode(&image.0)), None)
            .await?;
        Ok(config_platform(&v))
    }

    async fn image_names(
        &self,
        reference: &str,
    ) -> Result<Option<crate::machine::images::ImageNames>> {
        if !valid_image(reference) {
            return Err(Error::invalid(format!("invalid image {reference:?}")));
        }
        let path = format!("/images/{}/json", encode(reference));
        let (status, bytes) = self.call("GET", &path, None, &[404]).await?;
        if status == StatusCode::NOT_FOUND {
            return Ok(None);
        }
        let v: Value = serde_json::from_slice(&bytes)
            .map_err(|e| Error::unavailable(format!("docker: image inspect: {e}")))?;
        let names = |key: &str| -> Vec<String> {
            v.get(key)
                .and_then(Value::as_array)
                .map(|list| {
                    list.iter()
                        .filter_map(Value::as_str)
                        .filter(|n| !n.starts_with("<none>"))
                        .map(str::to_string)
                        .collect()
                })
                .unwrap_or_default()
        };
        Ok(Some(crate::machine::images::ImageNames {
            tags: names("RepoTags"),
            digests: names("RepoDigests"),
        }))
    }

    async fn remove_image(&self, reference: &str) -> Result<()> {
        if !valid_image(reference) {
            return Err(Error::invalid(format!("invalid image {reference:?}")));
        }
        // Never forced: Docker refuses (409) while a container uses the image, and keeps the
        // layers another image shares.
        let path = format!("/images/{}?force=false&noprune=false", encode(reference));
        self.call("DELETE", &path, None, &[]).await.map(|_| ())
    }

    async fn create(&self, spec: &ContainerSpec) -> Result<ContainerId> {
        let name = check_name(&spec.name)?;
        if !valid_image(&spec.image.0) {
            return Err(Error::invalid(format!("invalid image {:?}", spec.image.0)));
        }
        let network = check_name(&spec.network)?;
        let own_network = self.own_network(spec);
        let mut env = Vec::with_capacity(spec.env.len());
        for (k, v) in &spec.env {
            if k.is_empty() || k.contains('=') || k.contains('\0') || v.contains('\0') {
                return Err(Error::invalid(format!("invalid env name {k:?}")));
            }
            env.push(format!("{k}={v}"));
        }
        let mut binds = Vec::with_capacity(spec.binds.len());
        for b in &spec.binds {
            for p in [&b.source, &b.target] {
                if !p.starts_with('/') || p.contains(':') || p.split('/').any(|c| c == "..") {
                    return Err(Error::invalid(format!("invalid mount path {p:?}")));
                }
            }
            binds.push(if b.read_only {
                format!("{}:{}:ro", b.source, b.target)
            } else {
                format!("{}:{}", b.source, b.target)
            });
        }
        let mut tmpfs = serde_json::Map::new();
        for (path, size) in &spec.tmpfs {
            if !path.starts_with('/') || path.contains(':') || path.contains(',') {
                return Err(Error::invalid(format!("invalid tmpfs path {path:?}")));
            }
            tmpfs.insert(path.clone(), Value::String(format!("size={size}")));
        }
        if network == "host" {
            return Err(Error::invalid("workloads require an isolated network"));
        }
        let mut host = json!({
            "RestartPolicy": {"Name": "no"},
            "LogConfig": log_config(),
            "PidsLimit": PIDS_LIMIT,
            "NetworkMode": network,
            "Binds": binds,
            "Tmpfs": tmpfs,
        });
        if own_network.is_none() && !spec.dns.is_empty() {
            host["Dns"] = json!(spec.dns.iter().map(|d| d.to_string()).collect::<Vec<_>>());
        }
        // 0 means unlimited.
        if spec.cpu_milli > 0 && !spec.labels.contains_key(labels::CPU_LIMIT) {
            host["NanoCpus"] = json!(spec.cpu_milli.saturating_mul(1_000_000));
        }
        if let Some(shares) = cpu_shares(spec.cpu_reserved_milli) {
            host["CpuShares"] = json!(shares);
        }
        let limited = spec.memory_bytes > 0;
        let reserved = if limited {
            host["Memory"] = json!(spec.memory_bytes);
            // The limit is hard: no swap on top of it.
            host["MemorySwap"] = json!(spec.memory_bytes);
            spec.memory_reserved_bytes.min(spec.memory_bytes)
        } else {
            spec.memory_reserved_bytes.max(MIN_MEMORY)
        };
        if reserved > 0 {
            host["MemoryReservation"] = json!(reserved);
        }
        if reserved > 0 && (reserved < spec.memory_bytes || !limited) {
            match self.mem_total().await {
                Ok(total) => host["OomScoreAdj"] = json!(burst_oom_score_adj(reserved, total)),
                // Nothing else protects the others from it: the pod starts when Docker answers.
                Err(e) if !limited => return Err(e),
                Err(e) => tracing::warn!(
                    container = %name,
                    "no OOM preference for a pod that may burst above its memory: {e}"
                ),
            }
        }
        let mut body = json!({
            "Image": spec.image.0,
            "Env": env,
            "Labels": spec.labels,
            "HostConfig": host,
        });
        if let Some(own) = &own_network {
            pod_runtime::use_own_network(spec, own, &mut body);
        } else {
            let mut endpoint = json!({});
            if let Some(ip) = spec.ip {
                endpoint["IPAMConfig"] = json!({"IPv4Address": ip.to_string()});
            }
            body["NetworkingConfig"] = json!({"EndpointsConfig": {network: endpoint}});
        }
        if !spec.hostname.is_empty() {
            body["Hostname"] = json!(spec.hostname);
        }
        if !spec.command.is_empty() {
            body["Entrypoint"] = json!(spec.command);
            body["Cmd"] = json!(spec.args);
        } else if !spec.args.is_empty() {
            body["Cmd"] = json!(spec.args);
        }
        let snapshot = self.prepare_files(spec, &mut body).await?;
        let v = match self
            .call_json(
                "POST",
                &format!("/containers/create?name={}", encode(name)),
                Some(body),
            )
            .await
        {
            Err(e) if own_network.is_some() && self.runtime_is_gone(&e) => {
                drop(snapshot);
                return self.create(&pod_runtime::on_docker_network(spec)).await;
            }
            answer => answer?,
        };
        let id = v
            .get("Id")
            .and_then(|i| i.as_str())
            .filter(|i| valid_name(i))
            .map(|i| ContainerId(i.to_string()))
            .ok_or_else(|| Error::unavailable("docker create: no id"))?;
        if let Some(snapshot) = snapshot {
            snapshot.commit(&id);
        }
        Ok(id)
    }

    async fn start(&self, id: &ContainerId) -> Result<()> {
        let id = check_name(&id.0)?;
        let started = self
            .call("POST", &format!("/containers/{id}/start"), None, &[304])
            .await;
        // A restart of the same container: its next listing is inspected again.
        if let Ok(mut m) = self.inspected.lock() {
            self.starts.fetch_add(1, Relaxed);
            m.remove(id);
        }
        if let Err(e) = &started {
            self.drop_unstartable(id, e).await;
        }
        started.map(|_| ())
    }

    async fn start_new(&self, spec: &ContainerSpec, id: ContainerId) -> Result<ContainerId> {
        self.start_pod(spec, id).await
    }

    async fn limit_cpu(&self, id: &ContainerId, milli: u64) -> Result<()> {
        let id = check_name(&id.0)?;
        let info = self
            .call_json("GET", &format!("/containers/{id}/json"), None)
            .await?;
        // With the memory limits it has: an update that does not name them lifts the one on swap.
        let host = &info["HostConfig"];
        let limit = json!({
            "NanoCpus": milli.saturating_mul(1_000_000),
            "Memory": host["Memory"],
            "MemorySwap": host["MemorySwap"],
            "MemoryReservation": host["MemoryReservation"],
        });
        self.call(
            "POST",
            &format!("/containers/{id}/update"),
            Some(limit),
            &[],
        )
        .await?;
        if let Ok(mut m) = self.inspected.lock()
            && let Some(read) = m.get_mut(id)
        {
            read.cpu_limited = true;
        }
        Ok(())
    }

    async fn stop(&self, id: &ContainerId, grace: Duration) -> Result<()> {
        let id = check_name(&id.0)?;
        // Docker accepts whole seconds. Never shorten a fractional grace.
        let secs = grace.as_secs() + u64::from(grace.subsec_nanos() != 0);
        let fut = async {
            let resp = self
                .send(
                    "POST",
                    &format!("/containers/{id}/stop?t={secs}&signal=SIGTERM"),
                    None,
                    &[],
                )
                .await?;
            let status = resp.status();
            let bytes = read_body(resp.into_body(), BODY_MAX).await?;
            if status.is_success() || status.as_u16() == 304 {
                Ok(())
            } else {
                Err(map_status(status, &bytes))
            }
        };
        tokio::time::timeout(grace + CALL_TIMEOUT, fut)
            .await
            .map_err(|_| Error::unavailable("docker: stop timed out"))?
    }

    async fn remove(&self, id: &ContainerId) -> Result<()> {
        let id = check_name(&id.0)?;
        match self
            .call(
                "DELETE",
                &format!("/containers/{id}?force=true&v=true"),
                None,
                &[],
            )
            .await
        {
            Ok(_) => self.files.release(id),
            // Already gone: removal is idempotent.
            Err(e) if e.code == crate::ErrorCode::NotFound => self.files.release(id),
            Err(e) => Err(e),
        }
    }

    async fn list(&self) -> Result<Vec<ContainerStatus>> {
        // Docker ANDs label filters and has no prefix match: list all, keep `nca.*` below
        let sweep = self.files.gate.try_write().ok();
        let v = self
            .call_json("GET", "/containers/json?all=true", None)
            .await?;
        let containers = v
            .as_array()
            .ok_or_else(|| Error::unavailable("docker: invalid list"))?;
        if sweep.is_some()
            && let Err(e) = self.sweep_files(containers).await
        {
            // Retry next pass. An unavailable tmpfs must not block unrelated pods.
            tracing::warn!("workload file cleanup failed: {e}");
        }
        drop(sweep);
        let mut out = Vec::new();
        let mut listed = std::collections::HashSet::new();
        for c in containers {
            if files::is_probe(c) {
                continue;
            }
            let Some(id) = c.get("Id").and_then(|i| i.as_str()) else {
                continue;
            };
            let labels: Labels = c
                .get("Labels")
                .and_then(|l| serde_json::from_value(l.clone()).ok())
                .unwrap_or_default();
            if !labels.keys().any(|k| k.starts_with("nca.")) {
                continue;
            }
            let name = c
                .get("Names")
                .and_then(|n| n.get(0))
                .and_then(|n| n.as_str())
                .unwrap_or_default()
                .trim_start_matches('/')
                .to_string();
            let state = container_state(c.get("State").and_then(|s| s.as_str()).unwrap_or(""));
            let exit_code = c
                .get("Status")
                .and_then(|s| s.as_str())
                .and_then(exit_code_of);
            let ip = c
                .pointer("/NetworkSettings/Networks")
                .and_then(|n| n.as_object())
                .and_then(|n| {
                    n.values()
                        .filter_map(|e| e.get("IPAddress").and_then(|a| a.as_str()))
                        .find_map(|a| a.parse().ok())
                })
                .or_else(|| labels.get(labels::IP)?.parse().ok());
            let image_digest = c
                .get("Image")
                .and_then(|i| i.as_str())
                .and_then(|i| i.split_once('@'))
                .map(|(_, d)| ImageDigest(d.to_string()));
            let created = c.get("Created").and_then(|t| t.as_i64()).map(|t| t * 1000);
            // The list carries neither the start time (`Created` stays the same when the
            // container is started again, so each exit after the first would look like the
            // first) nor why a container ended (an OOM kill): both come from an inspect.
            if !valid_name(id) {
                continue;
            }
            listed.insert(id.to_string());
            let read = self.inspected(id, state, exit_code, created).await;
            let missing_cpu_limit = labels
                .get(labels::CPU_LIMIT)
                .and_then(|milli| milli.parse().ok())
                .filter(|milli| *milli > 0 && !read.cpu_limited);
            out.push(ContainerStatus {
                id: ContainerId(id.to_string()),
                name,
                labels,
                state,
                exit_code,
                oom_killed: read.oom_killed,
                started_at: read.started_at,
                ip,
                image_digest,
                missing_cpu_limit,
            });
        }
        if let Ok(mut m) = self.inspected.lock() {
            m.retain(|id, _| listed.contains(id));
        }
        Ok(out)
    }

    /// Docker lists a container as exited before it says `die`. It says `oom` while the container
    /// still runs, and `die` after it if that ended it: there is nothing to look at before.
    async fn follow(&self, news: &tokio::sync::Notify) -> Result<()> {
        use tokio::io::{AsyncReadExt, AsyncWriteExt};
        // Docker 24 and later stops its containers and then waits up to 5 s for open requests,
        // this one included. An idle connection it closes first, so the end of one says when to
        // let go.
        let gone = |e: std::io::Error| Error::unavailable(format!("docker socket: {e}"));
        let mut idle = tokio::net::UnixStream::connect(&self.socket)
            .await
            .map_err(gone)?;
        idle.write_all(b"GET /_ping HTTP/1.1\r\nHost: docker\r\n\r\n")
            .await
            .map_err(gone)?;
        let stopping = async {
            let mut answer = [0; 1024];
            while matches!(idle.read(&mut answer).await, Ok(n) if n > 0) {}
        };
        let filter = json!({"type": ["container", "network"], "event": ["die", "destroy"]});
        // Docker answers a moment before it listens: `since` has it repeat that moment.
        let now = now_ms();
        let path = format!(
            "/events?since={}.{:03}&filters={}",
            now / 1000,
            now % 1000,
            encode(&filter.to_string())
        );
        let sent = self.send_with_connection("GET", &path, None, &[]);
        let (resp, _connection) = tokio::time::timeout(CALL_TIMEOUT, sent)
            .await
            .map_err(|_| Error::unavailable("docker: events timed out"))??;
        let status = resp.status();
        if !status.is_success() {
            let bytes = read_body(resp.into_body(), BODY_MAX).await?;
            return Err(map_status(status, &bytes));
        }
        news.notify_one();
        let mut event = Vec::new();
        let events = Self::drain(resp.into_body(), |chunk| {
            for part in chunk.split_inclusive(|b| *b == b'\n') {
                event.extend_from_slice(part);
                if part.ends_with(b"\n") {
                    if concerns_us(&event) {
                        news.notify_one();
                    }
                    event.clear();
                }
            }
            Ok(())
        });
        tokio::select! {
            end = events => end,
            () = stopping => Ok(()),
        }
    }

    async fn container_started(&self, container: &ContainerStatus) -> Result<bool> {
        match container.state {
            ContainerState::Running | ContainerState::Paused | ContainerState::Restarting => {
                Ok(true)
            }
            ContainerState::Exited => {
                let id = check_name(&container.id.0)?;
                let info = self
                    .call_json("GET", &format!("/containers/{id}/json"), None)
                    .await?;
                // Docker's list Created timestamp does not prove a container started.
                Ok(info
                    .pointer("/State/StartedAt")
                    .and_then(Value::as_str)
                    .and_then(|at| chrono::DateTime::parse_from_rfc3339(at).ok())
                    .is_some_and(|at| at.timestamp() > 0))
            }
            _ => Ok(false),
        }
    }

    async fn last_start_identity(&self, container: &ContainerId) -> Result<Option<i64>> {
        let id = check_name(&container.0)?;
        let info = self
            .call_json("GET", &format!("/containers/{id}/json"), None)
            .await?;
        let observed = info
            .pointer("/State/StartedAt")
            .and_then(Value::as_str)
            .and_then(|at| chrono::DateTime::parse_from_rfc3339(at).ok())
            .ok_or_else(|| Error::unavailable("docker: missing container start timestamp"))?;
        if observed.timestamp() <= 0 {
            return Ok(None);
        }
        observed
            .timestamp_nanos_opt()
            .map(Some)
            .ok_or_else(|| Error::unavailable("docker: container start timestamp out of range"))
    }

    async fn exec(&self, id: &ContainerId, cmd: &[String]) -> Result<ExecOutput> {
        let id = check_name(&id.0)?.to_string();
        if cmd.is_empty() {
            return Err(Error::invalid("exec: empty command"));
        }
        tokio::time::timeout(EXEC_TIMEOUT, self.exec_inner(&id, cmd))
            .await
            .map_err(|_| Error::unavailable("docker: exec timed out"))?
    }

    async fn environment(&self, id: &ContainerId, names: &[&str]) -> Result<Vec<String>> {
        let id = check_name(&id.0)?;
        let v = self
            .call_json("GET", &format!("/containers/{id}/json"), None)
            .await?;
        Ok(v["Config"]["Env"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|entry| entry.as_str()?.split_once('='))
            .filter(|(name, value)| names.contains(name) && !value.is_empty())
            .map(|(_, value)| value.to_string())
            .collect())
    }

    async fn logs(&self, id: &ContainerId, query: &LogQuery) -> Result<LogLines> {
        let id = check_name(&id.0)?;
        if !query.stdout && !query.stderr {
            return Ok(Box::pin(futures_util::stream::empty()));
        }
        let (tx, rx) = tokio::sync::mpsc::channel::<Result<LogLine>>(256);
        let stream = futures_util::stream::unfold(rx, |mut rx| async move {
            rx.recv().await.map(|item| (item, rx))
        });
        // Both streams: their lines in timestamp order (see "Order of stdout and stderr lines").
        let both = query.stdout && query.stderr;
        let Some(n) = query.tail else {
            // Everything retained (and, following, what comes): one read.
            let body = self.log_body(id, query, "all", query.follow, None).await?;
            tokio::spawn(pump_log(body, tx, both, None));
            return Ok(Box::pin(stream));
        };
        // The last `n` lines of the selected streams. Docker counts `tail` over both streams
        // before it drops an unselected one, so one stream reads every retained line; both
        // streams read `n` and [`LOG_REORDER`] more, put them in order and keep the last `n`.
        let tail = if both {
            n.checked_add(LOG_REORDER)
                .filter(|t| i64::try_from(*t).is_ok())
                .map_or_else(|| "all".to_string(), |t| t.to_string())
        } else {
            "all".to_string()
        };
        let body = self.log_body(id, query, &tail, false, None).await?;
        let (kept, seen) = tokio::time::timeout(CALL_TIMEOUT, read_backlog(body, Some(n), both))
            .await
            .map_err(|_| Error::unavailable("docker: logs timed out"))??;
        if !query.follow {
            return Ok(Box::pin(futures_util::stream::iter(
                kept.into_iter().map(Ok),
            )));
        }
        // Then follow from where the backlog ended ([`Seen::since`]), skipping what it read.
        let body = self.log_body(id, query, "all", true, seen.since()).await?;
        tokio::spawn(async move {
            for line in kept {
                if tx.send(Ok(line)).await.is_err() {
                    return;
                }
            }
            pump_log(body, tx, both, Some(seen)).await;
        });
        Ok(Box::pin(stream))
    }

    async fn stats(&self, id: &ContainerId) -> Result<Usage> {
        let id = check_name(&id.0)?;
        let v = self
            .call_json("GET", &format!("/containers/{id}/stats?stream=false"), None)
            .await?;
        let u = |p: &str| v.pointer(p).and_then(|x| x.as_u64()).unwrap_or(0);
        let cpu_delta = u("/cpu_stats/cpu_usage/total_usage")
            .saturating_sub(u("/precpu_stats/cpu_usage/total_usage"));
        let sys_delta =
            u("/cpu_stats/system_cpu_usage").saturating_sub(u("/precpu_stats/system_cpu_usage"));
        let cpus = u("/cpu_stats/online_cpus").max(1);
        let cpu_milli = if sys_delta > 0 {
            ((cpu_delta as f64 / sys_delta as f64) * cpus as f64 * 1000.0).round() as u64
        } else {
            0
        };
        let cache = v
            .pointer("/memory_stats/stats/inactive_file")
            .or_else(|| v.pointer("/memory_stats/stats/total_inactive_file"))
            .and_then(|x| x.as_u64())
            .unwrap_or(0);
        let memory_bytes = u("/memory_stats/usage").saturating_sub(cache);
        let (mut rx, mut tx) = (0u64, 0u64);
        if let Some(nets) = v.get("networks").and_then(|n| n.as_object()) {
            for n in nets.values() {
                rx += n.get("rx_bytes").and_then(|x| x.as_u64()).unwrap_or(0);
                tx += n.get("tx_bytes").and_then(|x| x.as_u64()).unwrap_or(0);
            }
        }
        let ours = self.inspected.lock().ok().and_then(|m| m.get(id)?.ip);
        if let Some(ip) = ours {
            (rx, tx) = pod_runtime::traffic(ip);
        }
        Ok(Usage {
            at: now_ms(),
            cpu_milli,
            memory_bytes,
            rx_bytes: rx,
            tx_bytes: tx,
            pod: 0,
        })
    }

    /// (1.1.0, P10) One-shot stats (no second sample): the cgroup's cumulative CPU time
    /// (`cpu_usage.total_usage`, ns, from `cpu.stat usage_usec`) and current memory.
    async fn usage_counters(&self, id: &ContainerId) -> Result<Option<(u64, u64)>> {
        let id = check_name(&id.0)?;
        let v = self
            .call_json(
                "GET",
                &format!("/containers/{id}/stats?stream=false&one-shot=true"),
                None,
            )
            .await?;
        let Some(cpu_ns) = v
            .pointer("/cpu_stats/cpu_usage/total_usage")
            .and_then(|x| x.as_u64())
        else {
            return Ok(None);
        };
        let cache = v
            .pointer("/memory_stats/stats/inactive_file")
            .or_else(|| v.pointer("/memory_stats/stats/total_inactive_file"))
            .and_then(|x| x.as_u64())
            .unwrap_or(0);
        let memory = v
            .pointer("/memory_stats/usage")
            .and_then(|x| x.as_u64())
            .unwrap_or(0)
            .saturating_sub(cache);
        Ok(Some((cpu_ns / 1000, memory)))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn api_version_is_compared_by_number() {
        let at_least = |s: &str| api_version(s).is_some_and(|v| v >= MIN_API_VERSION);
        assert!(at_least("1.42"));
        assert!(at_least("1.45"));
        assert!(at_least("1.100"));
        assert!(at_least("2.0"));
        assert!(!at_least("1.41"));
        assert!(!at_least("1.24"));
        assert!(!at_least("1.9"));
        assert_eq!(api_version(" 1.45 "), Some((1, 45)));
        assert_eq!(api_version(""), None);
        assert_eq!(api_version("1"), None);
        assert_eq!(api_version("1.x"), None);
    }
}
