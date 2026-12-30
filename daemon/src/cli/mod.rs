//! Owner: F (1.1.0: P11). Plan: CLI reference, Contracts ("The CLI and the SDK are two clients
//! of this one API"); wire and command table: `docs/api/v3.md`, "Command line".
//!
//! One function per command (or per command group, taking its subcommand). [`main`] parses
//! [`args::Cli`] and calls these. Output: human tables by default; `--json` prints the API's
//! response body unchanged (a list gathered over every page is one `{"items", "next_page_token":
//! null}` body; a stream is printed line by line). Exit code 0 on success, 1 on any error,
//! printed as `error: <code>: <message> (request <id>)`.
//!
//! Every command is a thin call to `/v3`. Responses are handled as JSON values, so the CLI
//! prints what the server sends; tables pick known fields and show `-` for the rest. Every
//! write carries a fresh `Idempotency-Key` (32 lowercase hex characters); a write
//! whose outcome is unknown is sent again with the same key, which the daemon deduplicates.
//!
//! Target of admin commands: `--context NAME`, else the current context, else the local Unix
//! socket (`/run/nca/nca.sock`, `Principal::Local` with scope `admin`, no key). Operator
//! commands (`status`, `setup`, `join`, `machine leave`, `local-webhook`, `events --daemon`, local
//! `cluster backup`) always use the socket. `NCA_SOCKET` overrides the socket path (tests).

pub mod args;
#[cfg(feature = "daemon")]
mod cert;
pub mod main;
mod mcp;
mod quota; // 1.2.3
#[cfg(feature = "daemon")]
mod readiness;
pub mod sandbox;
#[cfg(feature = "daemon")]
mod setup; // 1.2.5

#[cfg(feature = "daemon")]
pub use cert::cert;
pub use quota::{quota, quotas};
#[cfg(feature = "daemon")]
pub use setup::{join, setup};

use crate::api::client::{self, ApiKey, Client, Context, Contexts, encode, with_query};
use crate::{Error, ErrorCode, Result};
use args::*;
#[cfg(feature = "daemon")]
use futures_util::StreamExt;
use serde_json::{Map, Value, json};
#[cfg(feature = "daemon")]
use std::collections::BTreeMap;
#[cfg(feature = "daemon")]
use std::io::Write;
use std::io::{IsTerminal, Read};
use std::path::Path;
#[cfg(feature = "daemon")]
use std::path::PathBuf;
use std::time::Duration;
#[cfg(feature = "daemon")]
use tracing_subscriber::filter::Targets;
#[cfg(feature = "daemon")]
use tracing_subscriber::layer::SubscriberExt;
#[cfg(feature = "daemon")]
use tracing_subscriber::util::SubscriberInitExt;

/// Global flags every command receives.
#[derive(Clone, Debug)]
pub struct Global {
    pub json: bool,
    pub context: Option<String>,
}

/// Name of the reserved context that means the local Unix socket.
pub const LOCAL_CONTEXT: &str = "local";
/// Largest value accepted on stdin (tokens, secrets, keys).
const MAX_STDIN: u64 = 1024 * 1024;
/// Largest `-f` file (the admin API's body limit).
#[cfg(feature = "daemon")]
const MAX_SPEC: u64 = 4 * 1024 * 1024;
/// Attempts of one write whose outcome is unknown (same `Idempotency-Key` each time).
const WRITE_ATTEMPTS: u32 = 4;

// ───────────────────────────── clients ─────────────────────────────

/// The local daemon's socket: `NCA_SOCKET`, else `/run/nca/nca.sock`.
#[cfg(feature = "daemon")]
fn local_socket() -> PathBuf {
    std::env::var_os("NCA_SOCKET")
        .filter(|v| !v.is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from(client::LOCAL_SOCKET))
}

#[cfg(feature = "daemon")]
fn local_client() -> Client {
    Client::local(local_socket())
}

/// The context admin commands use: `--context NAME`, else the current one; `None` is the
/// local socket.
fn selected_context(g: &Global) -> Result<Option<(String, Context)>> {
    let wanted = match &g.context {
        Some(name) => Some(name.clone()),
        // No HOME (a bare service environment): no contexts, so the local socket. A
        // contexts file that exists but does not parse is still an error.
        None if Contexts::path().is_err() => None,
        None => Contexts::load()?.current,
    };
    match wanted {
        None => Ok(None),
        Some(name) if name == LOCAL_CONTEXT => Ok(None),
        Some(name) => {
            let all = Contexts::load()?;
            let ctx = all
                .contexts
                .get(&name)
                .cloned()
                .ok_or_else(|| Error::not_found(format!("no context named {name:?}")))?;
            Ok(Some((name, ctx)))
        }
    }
}

async fn admin_client(g: &Global) -> Result<Client> {
    match selected_context(g)? {
        #[cfg(feature = "daemon")]
        None => Ok(local_client()),
        #[cfg(not(feature = "daemon"))]
        None => Err(Error::invalid(
            "choose a remote cluster with nca context add or --context NAME",
        )),
        Some((name, ctx)) => Client::from_context(&name, &ctx).await,
    }
}

/// 32 lowercase hex characters.
fn idem_key() -> String {
    uuid::Uuid::new_v4().simple().to_string()
}

/// How long a command waits for a local daemon that is restarting: the stop (at most 5 s for the
/// requests in flight), systemd's pause (`RestartSec`) and the start.
#[cfg(feature = "daemon")]
const RESTART_WAIT: Duration = Duration::from_secs(15);

/// Waits until the local daemon's socket accepts connections, for as long as systemd says the
/// daemon runs or is on its way (it opens the socket last, and closes it first). `false` at
/// `deadline`, and at once when no daemon is coming or the socket is not this user's to open.
#[cfg(feature = "daemon")]
async fn daemon_back(deadline: std::time::Instant) -> bool {
    let mut stopped = false;
    // Growing pauses: many waiting commands asking systemd at once would hold up the very start
    // they wait for.
    let mut pause = Duration::from_millis(100);
    loop {
        match tokio::net::UnixStream::connect(local_socket()).await {
            Ok(_) => return true,
            Err(e) if socket_closed(&e) => {}
            Err(_) => return false,
        }
        let coming = matches!(
            crate::install::unit_state().as_str(),
            "active" | "activating" | "deactivating" | "reloading"
        );
        // `systemctl restart` passes through `inactive` between its stop and its start.
        if (!coming && stopped) || std::time::Instant::now() >= deadline {
            return false;
        }
        stopped = !coming;
        tokio::time::sleep(pause).await;
        pause = (pause * 2).min(Duration::from_secs(1));
    }
}

/// Nothing listens on the socket: its file is missing, or the daemon that made it is gone.
#[cfg(feature = "daemon")]
fn socket_closed(e: &std::io::Error) -> bool {
    use std::io::ErrorKind::{ConnectionRefused, NotFound};
    matches!(e.kind(), ConnectionRefused | NotFound)
}

/// Runs `send`, one request to `c`, through a restart of the local daemon. A request that never
/// reached the daemon (its socket was closed) is sent once the daemon is back. One that did,
/// and whose answer the restart cut or refused, is sent again only when `repeatable`.
#[cfg(feature = "daemon")]
async fn through_restart<T>(
    c: &Client,
    repeatable: bool,
    send: impl AsyncFn() -> Result<T>,
) -> Result<T> {
    let deadline = std::time::Instant::now() + RESTART_WAIT;
    loop {
        let e = match send().await {
            Err(e) if matches!(c.endpoint, client::Endpoint::Unix(_)) => e,
            r => return r,
        };
        let again = client::is_unreachable_local(&e)
            || (repeatable
                && matches!(e.code, ErrorCode::Unavailable | ErrorCode::UnknownOutcome)
                && (client::is_cut(&e)
                    || tokio::net::UnixStream::connect(local_socket())
                        .await
                        .is_err_and(|e| socket_closed(&e))));
        if !again || std::time::Instant::now() >= deadline || !daemon_back(deadline).await {
            return Err(e);
        }
    }
}

#[cfg(not(feature = "daemon"))]
async fn through_restart<T>(_: &Client, _: bool, send: impl AsyncFn() -> Result<T>) -> Result<T> {
    send().await
}

async fn get(c: &Client, path: &str) -> Result<Value> {
    through_restart(c, true, async || c.request("GET", path, None, &[]).await).await
}

/// A write with a fresh `Idempotency-Key` plus `extra` headers. An `unknown_outcome` is sent
/// again with the same key (the daemon answers a repeat with the original response). Only the
/// first attempt waits for a restarting daemon, so that wait never sends a write twice: the
/// machine's own routes (`/v3/local/...`) keep no keys.
async fn write(
    c: &Client,
    method: &str,
    path: &str,
    body: Option<&Value>,
    extra: &[(&str, &str)],
) -> Result<Value> {
    write_with_key(c, method, path, body, extra, &idem_key(), false).await
}

async fn write_with_key(
    c: &Client,
    method: &str,
    path: &str,
    body: Option<&Value>,
    extra: &[(&str, &str)],
    key: &str,
    retry_unavailable: bool,
) -> Result<Value> {
    let mut headers: Vec<(&str, &str)> = vec![("Idempotency-Key", key)];
    headers.extend_from_slice(extra);
    let mut delay = Duration::from_millis(500);
    let mut attempt = 1;
    loop {
        let send = async || c.request(method, path, body, &headers).await;
        let sent = if attempt == 1 {
            through_restart(c, false, send).await
        } else {
            send().await
        };
        match sent {
            Err(e)
                if attempt < WRITE_ATTEMPTS
                    && (e.code == ErrorCode::UnknownOutcome
                        || (retry_unavailable && e.code == ErrorCode::Unavailable)) =>
            {
                tokio::time::sleep(delay).await;
                delay *= 2;
                attempt += 1;
            }
            r => return r,
        }
    }
}

/// `If-Match: <revision>` when `--expected-revision` is given.
#[cfg(feature = "daemon")]
fn if_match(rev: &Option<String>) -> Vec<(&str, &str)> {
    rev.as_deref()
        .map(|r| vec![("If-Match", r)])
        .unwrap_or_default()
}

/// Every item of a list, following `next_page_token`.
async fn list(c: &Client, path: &str) -> Result<Vec<Value>> {
    Ok(list_n(c, "GET", path, None, None).await?.0)
}

/// [`list`]; with `limit`, at most that many items (also sent as the page size, capped at
/// 1000) and the API's `next_page_token` when the limit cut the list (`None` when nothing is
/// left).
async fn list_n(
    c: &Client,
    method: &str,
    path: &str,
    body: Option<&Value>,
    limit: Option<u32>,
) -> Result<(Vec<Value>, Option<String>)> {
    let mut out: Vec<Value> = Vec::new();
    let mut token: Option<String> = None;
    loop {
        let mut q: Vec<String> = Vec::new();
        if let Some(l) = limit {
            let left = (l as usize).saturating_sub(out.len()).clamp(1, 1000);
            q.push(format!("limit={left}"));
        }
        if let Some(t) = &token {
            q.push(format!("page_token={}", encode(t)));
        }
        let page = with_query(path, &q);
        let send = async || c.request(method, &page, body, &[]).await;
        let v: Value = through_restart(c, method == "GET", send).await?;
        let mut m = match v {
            Value::Object(m) => m,
            Value::Null => return Ok((out, None)),
            other => {
                return Err(Error::unavailable(format!(
                    "{method} {path}: expected a list, got {}",
                    short(&other, 80)
                )));
            }
        };
        if let Some(Value::Array(items)) = m.remove("items") {
            out.extend(items);
        }
        let next = match m.remove("next_page_token") {
            Some(Value::String(next)) if !next.is_empty() => Some(next),
            _ => None,
        };
        match after_page(out.len(), limit, next) {
            Err(why) => return Err(Error::unavailable(format!("{method} {path}: {why}"))),
            Ok(Page::End(next)) => return Ok((out, next)),
            Ok(Page::Next(next)) => {
                if token.as_deref() == Some(next.as_str()) {
                    return Err(Error::unavailable(format!(
                        "{method} {path}: the server repeated a page token"
                    )));
                }
                token = Some(next);
            }
        }
    }
}

#[derive(Debug, PartialEq)]
enum Page {
    /// Read the page this token names.
    Next(String),
    /// The list ends here, with the API's token (`None` when nothing is left).
    End(Option<String>),
}

/// After a page, with `read` items so far: read on while there is a next page and the limit is
/// not reached. The API's token resumes right after the last item read, so more items than the
/// limit (more than was asked) is an error rather than a cut whose token would skip items.
fn after_page(
    read: usize,
    limit: Option<u32>,
    next: Option<String>,
) -> std::result::Result<Page, String> {
    let limit = limit.map(|l| l as usize);
    match (next, limit) {
        (_, Some(l)) if read > l => Err(format!("the server sent {read} items for a limit of {l}")),
        (Some(next), l) if l.is_none_or(|l| read < l) => Ok(Page::Next(next)),
        (next, _) => Ok(Page::End(next)),
    }
}

// ───────────────────────────── output ─────────────────────────────

fn print_json(v: &Value) {
    println!(
        "{}",
        serde_json::to_string_pretty(v).unwrap_or_else(|_| v.to_string())
    );
}

/// Compact one-line form of a value, cut at `max` characters.
fn short(v: &Value, max: usize) -> String {
    let s = match v {
        Value::Null => "-".to_string(),
        Value::String(s) => s.clone(),
        Value::Bool(b) => b.to_string(),
        Value::Number(n) => n.to_string(),
        other => other.to_string(),
    };
    if s.chars().count() > max {
        let cut: String = s.chars().take(max.saturating_sub(1)).collect();
        format!("{cut}…")
    } else if s.is_empty() {
        "-".to_string()
    } else {
        s
    }
}

/// Looks up the first pointer that exists (`/a/b|/c`).
fn field<'a>(v: &'a Value, pointers: &str) -> Option<&'a Value> {
    pointers
        .split('|')
        .find_map(|p| v.pointer(p).filter(|x| !x.is_null()))
}

fn str_of<'a>(v: &'a Value, pointers: &str) -> Option<&'a str> {
    field(v, pointers).and_then(Value::as_str)
}

/// Timestamps on the wire are integer Unix milliseconds.
fn is_time_key(key: &str) -> bool {
    key.ends_with("_at")
        || matches!(
            key,
            "timestamp" | "deadline" | "last_seen" | "last_attempt_at" | "not_before" | "ts"
        )
}

fn col(v: &Value, pointers: &str) -> String {
    match field(v, pointers) {
        None => "-".into(),
        // The last machines column can carry the full remedy, including paths like /dev/kvm.
        Some(Value::String(status)) if pointers == "/sandboxes" => {
            status.replace(char::is_control, " ")
        }
        Some(x) => {
            let last = pointers.rsplit('/').next().unwrap_or("");
            if is_time_key(last) {
                if let Some(ms) = x.as_i64() {
                    return fmt_time(ms);
                }
            }
            // An address cut short is no address.
            short(x, if last == "url" { usize::MAX } else { 60 })
        }
    }
}

fn fmt_time(ms: i64) -> String {
    chrono::DateTime::from_timestamp_millis(ms)
        .map(|t| t.to_rfc3339_opts(chrono::SecondsFormat::Secs, true))
        .unwrap_or_else(|| ms.to_string())
}

/// Bytes as `512Mi`, `1.5Gi`; `-` when absent.
fn fmt_bytes(v: Option<&Value>) -> String {
    let Some(n) = v.and_then(Value::as_f64) else {
        return "-".into();
    };
    let neg = n < 0.0;
    let mut x = n.abs();
    let mut unit = "";
    for u in ["Ki", "Mi", "Gi", "Ti", "Pi"] {
        if x < 1024.0 {
            break;
        }
        x /= 1024.0;
        unit = u;
    }
    let s = if unit.is_empty() || (x.fract() == 0.0) {
        format!("{x:.0}{unit}")
    } else {
        format!("{:.1}{unit}", (x * 10.0).floor() / 10.0)
    };
    if neg { format!("-{s}") } else { s }
}

/// CPU cores, three decimals at most.
fn fmt_cpu(v: Option<&Value>) -> String {
    match v.and_then(Value::as_f64) {
        Some(c) => {
            let s = format!("{c:.3}");
            s.trim_end_matches('0').trim_end_matches('.').to_string()
        }
        None => "-".into(),
    }
}

/// A compact table: `cols` are `(HEADER, "/pointer|/alternative")`.
fn table(rows: &[Value], cols: &[(&str, &str)]) {
    let cells: Vec<Vec<String>> = rows
        .iter()
        .map(|r| cols.iter().map(|(_, p)| col(r, p)).collect())
        .collect();
    let mut widths: Vec<usize> = cols.iter().map(|(h, _)| h.chars().count()).collect();
    for row in &cells {
        for (i, c) in row.iter().enumerate() {
            widths[i] = widths[i].max(c.chars().count());
        }
    }
    let line = |vals: Vec<&str>| {
        let mut s = String::new();
        for (i, v) in vals.iter().enumerate() {
            s.push_str(v);
            if i + 1 < vals.len() {
                let pad = widths[i] + 2 - v.chars().count();
                s.push_str(&" ".repeat(pad));
            }
        }
        println!("{}", s.trim_end());
    };
    line(cols.iter().map(|(h, _)| *h).collect());
    for row in &cells {
        line(row.iter().map(String::as_str).collect());
    }
}

/// Key: value lines for one object; nested values compact and whole.
fn kv(v: &Value) {
    match v {
        Value::Object(m) => {
            let w = m.keys().map(|k| k.len()).max().unwrap_or(0);
            for (k, x) in m {
                let val = if is_time_key(k) {
                    x.as_i64()
                        .map(fmt_time)
                        .unwrap_or_else(|| short(x, usize::MAX))
                } else {
                    short(x, usize::MAX)
                };
                println!("{k:<w$}  {val}");
            }
        }
        other => println!("{}", short(other, 10_000)),
    }
}

/// [`kv`] of the cluster status, with the voters' addresses as `nca setup` prints one.
#[cfg(feature = "daemon")]
fn cluster_kv(v: &Value) {
    let mut v = v.clone();
    if v.get("voters_target").is_some() {
        let accepting = if v["quorum_available"] == true {
            "accepting changes"
        } else {
            "changes paused"
        };
        let detail = v["voter_blocker"]
            .as_str()
            .map_or_else(String::new, |s| format!("   {s}"));
        println!(
            "Voters      {}/{} ready   target {}   {accepting}   {} zones   {}{detail}",
            v["voters_ready"],
            v["voters_current"],
            v["voters_target"],
            v["voter_zones"],
            v["voter_action"].as_str().unwrap_or("-")
        );
        if let Some(fields) = v.as_object_mut() {
            for name in [
                "voters_ready",
                "voters_current",
                "voters_target",
                "voter_zones",
                "voter_action",
                "voter_blocker",
            ] {
                fields.remove(name);
            }
        }
    }
    if let Some(Value::Object(addresses)) = v.get("voter_addresses") {
        let lines: Vec<String> = addresses
            .iter()
            .map(|(id, address)| format!("{id} at {}", address.as_str().unwrap_or("-")))
            .collect();
        v["voter_addresses"] = json!(lines.join(", "));
    }
    kv(&v);
}

/// How far the new version of `app` is on its way to all visitors, in one sentence.
#[cfg(feature = "daemon")]
fn rollout_text(app: &str, rollout: &Value) -> String {
    if str_of(rollout, "/state") == Some("starting") {
        return "the pods of this step are not ready yet".to_string();
    }
    let time = |key: &str| rollout.get(key).and_then(Value::as_i64).map(fmt_time);
    let share = &rollout["share"];
    let mut text = if *share == 100 {
        "everybody has the new version".to_string()
    } else {
        format!("{}% of visitors have the new version", short(share, 10))
    };
    if let Some(next) = field(rollout, "/next") {
        let next = if *next == 100 {
            "everybody".to_string()
        } else {
            format!("{}%", short(next, 10))
        };
        text += &match time("next_at") {
            Some(at) => format!(", {next} at {at}"),
            None => format!(", {next} with `nca app promote {app}`"),
        };
    }
    if let Some(until) = time("kept_until") {
        text += &format!(", the version before stays ready until {until}");
    }
    text
}

/// The `rollout` of an app's status, while there is one: how far it is, how both versions do and
/// the link to the new one.
#[cfg(feature = "daemon")]
fn print_rollout(app: &str, rollout: &Value) {
    println!("rollout: {}", rollout_text(app, rollout));
    for (name, key) in [("new version", "/new"), ("version before", "/old")] {
        let Some(version) = field(rollout, key) else {
            continue;
        };
        let images: Vec<&str> = version["images"]
            .as_array()
            .map_or(&[][..], Vec::as_slice)
            .iter()
            .filter_map(Value::as_str)
            .collect();
        println!(
            "  {name:<14}  revision {}, {} of {} pods ready, {} of {} requests broke, {}",
            col(version, "/revision"),
            col(version, "/ready_pods"),
            col(version, "/pods"),
            col(version, "/errors"),
            col(version, "/requests"),
            images.join(", ")
        );
    }
    if let Some(link) = str_of(rollout, "/preview") {
        println!("  {:<14}  {link}", "try it");
    }
}

/// [`kv`] of an app's status, then its rollout, then each certificate on a line of its own with
/// what to do about it.
#[cfg(feature = "daemon")]
fn app_status_kv(v: &Value) {
    let mut v = v.clone();
    let mut take = |key: &str| v.as_object_mut().and_then(|m| m.remove(key));
    let certificates = take("certificates")
        .and_then(|c| c.as_array().cloned())
        .unwrap_or_default();
    let rollout = take("rollout").filter(|r| !r.is_null());
    kv(&v);
    if let Some(rollout) = &rollout {
        print_rollout(str_of(&v, "/app_id").unwrap_or("ID"), rollout);
    }
    for certificate in &certificates {
        let text = |key: &str| certificate.get(key).and_then(Value::as_str).unwrap_or("-");
        print!(
            "certificate of {}  {}, {}",
            text("route"),
            text("kind"),
            text("state")
        );
        if let Some(end) = certificate.get("expires_at").and_then(Value::as_i64) {
            print!(", expires {}", fmt_time(end));
        }
        match certificate.get("reason").and_then(Value::as_str) {
            Some(reason) => println!(": {reason}"),
            None => println!(),
        }
    }
}

/// `--json`: the value; otherwise `human`.
fn show(g: &Global, v: &Value, human: impl FnOnce(&Value)) {
    if g.json {
        print_json(v);
    } else {
        human(v);
    }
}

/// A list: with `--json` the API's list shape with every page gathered; otherwise a table of
/// `to_row(item)` (or of the items themselves when `to_row` is `None`).
fn show_list(
    g: &Global,
    rows: Vec<Value>,
    cols: &[(&str, &str)],
    to_row: Option<fn(&Value) -> Value>,
) {
    show_page(g, rows, None, cols, to_row);
}

/// [`show_list`] of a list that `--limit` may have cut: `next` is the API's token where it
/// goes on (a note for a person).
fn show_page(
    g: &Global,
    rows: Vec<Value>,
    next: Option<String>,
    cols: &[(&str, &str)],
    to_row: Option<fn(&Value) -> Value>,
) {
    if g.json {
        print_json(&json!({ "items": rows, "next_page_token": next }));
    } else {
        let rows: Vec<Value> = match to_row {
            Some(f) => rows.iter().map(f).collect(),
            None => rows,
        };
        table(&rows, cols);
        if next.is_some() {
            note(g, "more items exist: raise --limit to see them");
        }
    }
}

/// A one-line result, or the response body with `--json` (`{"ok": true, "message"}` when the
/// command has no body).
fn done(g: &Global, msg: String, v: &Value) {
    if g.json {
        let out = if v.is_null() {
            json!({ "ok": true, "message": msg })
        } else {
            v.clone()
        };
        print_json(&out);
    } else {
        println!("{msg}");
    }
}

/// A note for a person watching a command that goes as asked: on stderr only when stderr is a
/// terminal and `--json` is not given, so a script sees an empty stderr on success. Warnings
/// (something did not go as asked) are printed always, with `eprintln!`.
fn note(g: &Global, msg: impl std::fmt::Display) {
    if !g.json && std::io::stderr().is_terminal() {
        eprintln!("{msg}");
    }
}

/// `why` with what a failed event stream had reached in front of its message, so the failure
/// stays the one `error:` line (the one error body with `--json`) on stderr.
#[cfg(feature = "daemon")]
fn stream_failed(why: Error, reached: String) -> Error {
    Error {
        message: format!("{reached}: {}", why.message),
        ..why
    }
}

/// `k=v, k=v` of a string map.
fn labels_text(v: Option<&Value>) -> String {
    match v.and_then(Value::as_object) {
        Some(m) if !m.is_empty() => m
            .iter()
            .map(|(k, v)| format!("{k}={}", v.as_str().unwrap_or("")))
            .collect::<Vec<_>>()
            .join(","),
        _ => "-".into(),
    }
}

// ───────────────────────────── input ─────────────────────────────

/// Reads stdin (bounded), dropping one trailing newline.
fn read_stdin(what: &str) -> Result<String> {
    let mut s = String::new();
    std::io::stdin()
        .take(MAX_STDIN + 1)
        .read_to_string(&mut s)
        .map_err(|e| Error::invalid(format!("reading {what} from stdin: {e}")))?;
    if s.len() as u64 > MAX_STDIN {
        return Err(Error::invalid(format!(
            "{what} on stdin is larger than 1 MiB"
        )));
    }
    if s.ends_with('\n') {
        s.pop();
        if s.ends_with('\r') {
            s.pop();
        }
    }
    if s.is_empty() {
        return Err(Error::invalid(format!("no {what} on stdin")));
    }
    Ok(s)
}

/// A `-f` file (`-`: stdin): exactly the spec's `to_dict()` JSON object.
#[cfg(feature = "daemon")]
fn read_spec(path: &Path) -> Result<Value> {
    let name = path.display().to_string();
    let mut bytes = Vec::new();
    let read = if name == "-" {
        std::io::stdin().take(MAX_SPEC + 1).read_to_end(&mut bytes)
    } else {
        std::fs::File::open(path).and_then(|f| f.take(MAX_SPEC + 1).read_to_end(&mut bytes))
    };
    read.map_err(|e| Error::invalid(format!("{name}: {e}")))?;
    if bytes.len() as u64 > MAX_SPEC {
        return Err(Error::invalid(format!("{name}: larger than 4 MiB")));
    }
    // A number out of range in well-formed JSON is refused at its field, as the daemon does.
    let v: Value =
        serde_json::from_slice(&bytes).map_err(|e| {
            match crate::contract::wire::parse::<Value>(&bytes) {
                Err(at) if at.path.is_some() => at,
                _ => Error::invalid(format!("{name}: {e}")),
            }
        })?;
    if !v.is_object() {
        return Err(Error::invalid(format!("{name}: expected a JSON object")));
    }
    Ok(v)
}

fn nonempty(s: &str, what: &str) -> Result<()> {
    if s.trim().is_empty() {
        Err(Error::invalid(format!("empty {what}")))
    } else {
        Ok(())
    }
}

/// `k=v` pairs to a label map.
fn parse_labels(labels: &[String]) -> Result<Map<String, Value>> {
    let mut m = Map::new();
    for l in labels {
        let (k, v) = l
            .split_once('=')
            .ok_or_else(|| Error::invalid(format!("expected k=v, got {l:?}")))?;
        nonempty(k, "label key")?;
        m.insert(k.into(), json!(v));
    }
    Ok(m)
}

/// `<int><unit>` with units `ms s m h d` (a plain integer is seconds) to milliseconds.
fn parse_duration_ms(s: &str) -> Result<u64> {
    let t = s.trim();
    let bad = || {
        Error::invalid(format!(
            "bad duration {s:?}: use e.g. 500ms, 30s, 15m, 2h, 1d"
        ))
    };
    let split = t.find(|c: char| !c.is_ascii_digit()).unwrap_or(t.len());
    let (num, unit) = t.split_at(split);
    let n: u64 = num.parse().map_err(|_| bad())?;
    let mult = match unit {
        "ms" => 1,
        "" | "s" => 1_000,
        "m" => 60_000,
        "h" => 3_600_000,
        "d" => 86_400_000,
        _ => return Err(bad()),
    };
    n.checked_mul(mult).filter(|ms| *ms > 0).ok_or_else(bad)
}

/// `<number><unit>` with `Ki Mi Gi Ti Pi` (binary) or `K M G T P`/`k` (decimal), or plain
/// bytes, to a whole number of bytes.
fn parse_size(s: &str) -> Result<u64> {
    let t = s.trim();
    let bad = || {
        Error::invalid(format!(
            "bad size {s:?}: use e.g. 512Mi, 1.5Gi, 10G or bytes"
        ))
    };
    let split = t
        .find(|c: char| !(c.is_ascii_digit() || c == '.'))
        .unwrap_or(t.len());
    let (num, unit) = t.split_at(split);
    let mult: u128 = match unit {
        "" => 1,
        "Ki" => 1 << 10,
        "Mi" => 1 << 20,
        "Gi" => 1 << 30,
        "Ti" => 1 << 40,
        "Pi" => 1 << 50,
        "K" | "k" => 1_000,
        "M" => 1_000_000,
        "G" => 1_000_000_000,
        "T" => 1_000_000_000_000,
        "P" => 1_000_000_000_000_000,
        _ => return Err(bad()),
    };
    let (int, frac) = num.split_once('.').unwrap_or((num, ""));
    if int.is_empty() || frac.len() > 18 || frac.contains('.') {
        return Err(bad());
    }
    let int: u128 = int.parse().map_err(|_| bad())?;
    let scale = 10u128.pow(frac.len() as u32);
    let frac_n: u128 = if frac.is_empty() {
        0
    } else {
        frac.parse().map_err(|_| bad())?
    };
    let total = int
        .checked_mul(scale)
        .and_then(|v| v.checked_add(frac_n))
        .and_then(|v| v.checked_mul(mult))
        .ok_or_else(bad)?;
    if total % scale != 0 {
        return Err(Error::invalid(format!(
            "size {s:?} is not a whole number of bytes"
        )));
    }
    u64::try_from(total / scale).map_err(|_| bad())
}

/// `{"cpu", "memory", "disk"}` from `--reserve-*`, `None` when no flag is given.
#[cfg(feature = "daemon")]
fn reserve_json(r: &ReserveArgs) -> Result<Option<Value>> {
    if r.reserve_cpu.is_none() && r.reserve_memory.is_none() && r.reserve_disk.is_none() {
        return Ok(None);
    }
    if let Some(c) = r.reserve_cpu {
        if !c.is_finite() || c < 0.0 {
            return Err(Error::invalid(
                "--reserve-cpu must be a number of cores >= 0",
            ));
        }
    }
    let memory = r.reserve_memory.as_deref().map(parse_size).transpose()?;
    let disk = r.reserve_disk.as_deref().map(parse_size).transpose()?;
    Ok(Some(
        json!({ "cpu": r.reserve_cpu, "memory": memory, "disk": disk }),
    ))
}

#[cfg(feature = "daemon")]
fn admin_sans(sans: &[String]) -> Result<Vec<String>> {
    // Validate before installation, keeping the local request identical for older daemons.
    sans.iter()
        .map(|s| {
            crate::auth::admin_cert::normalize_san(s)
                .map_err(|e| Error::invalid_at("--api-name", e.message))?;
            Ok(s.trim().to_ascii_lowercase())
        })
        .collect()
}

#[cfg(feature = "daemon")]
fn sha256_hex(bytes: &[u8]) -> String {
    hex::encode(aws_lc_rs::digest::digest(&aws_lc_rs::digest::SHA256, bytes).as_ref())
}

/// Writes `bytes` to a new file `path` with `mode` (never over an existing file).
#[cfg(feature = "daemon")]
fn write_new_file(path: &Path, bytes: &[u8], mode: u32) -> Result<()> {
    use std::os::unix::fs::OpenOptionsExt;
    let mut f = std::fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(mode)
        .open(path)
        .map_err(|e| Error::invalid(format!("{}: {e}", path.display())))?;
    f.write_all(bytes)?;
    f.sync_all()?;
    Ok(())
}

// ───────────────────────────── daemon (local socket) ─────────────────────────────

#[cfg(feature = "daemon")]
pub async fn uninstall(g: &Global, purge: bool) -> Result<()> {
    let removed = crate::install::uninstall_async(purge).await?;
    if g.json {
        print_json(&json!({ "purged": purge, "removed": removed }));
        return Ok(());
    }
    for r in &removed {
        println!("removed {r}");
    }
    if purge {
        println!("uninstalled and purged: this machine can be set up or join a cluster again");
    } else {
        println!(
            "uninstalled: unit removed; /etc/nca, /var/lib/nca and the containers kept (`nca setup` starts the daemon again, --purge removes them)"
        );
    }
    Ok(())
}

#[cfg(feature = "daemon")]
pub async fn status(g: &Global) -> Result<()> {
    let sock = local_socket();
    if let Err(e) = tokio::net::UnixStream::connect(&sock).await {
        if e.kind() == std::io::ErrorKind::PermissionDenied {
            return Err(Error::forbidden(format!(
                "permission denied on {}: this command needs root",
                sock.display()
            )));
        }
        if !crate::install::has_unit() {
            return Err(setup::no_daemon());
        }
        if !daemon_back(std::time::Instant::now() + RESTART_WAIT).await {
            return Err(Error::unavailable(format!(
                "the daemon is not running (unit: {}); start it with `nca start`",
                crate::install::unit_state()
            )));
        }
    }
    let unit = crate::install::unit_state();
    let c = local_client();
    // FT-036: the machine's own view comes from the local daemon alone; the cluster status
    // is bounded so `nca status` answers within 2 s while the quorum is lost.
    let local = get(&c, "/v3/local/status").await?;
    let initialised = local.get("initialised").and_then(Value::as_bool) == Some(true);
    let left = local.get("left").filter(|v| v.is_object());
    let cluster = if initialised {
        match tokio::time::timeout(Duration::from_millis(1500), get(&c, "/v3/cluster/status")).await
        {
            Ok(result) => result,
            Err(_) => Err(Error::unavailable(
                "the cluster status did not answer within 1.5 s",
            )),
        }
    } else if left.is_some() {
        // DECISIONS 36: the machine left; the daemon says how to join again or uninstall.
        Err(Error::gone(
            str_of(&local, "/message").unwrap_or("this machine left its cluster"),
        ))
    } else {
        Err(Error::unavailable(
            "this daemon is not initialised: run `nca setup` or `nca join`",
        ))
    };
    if g.json {
        let (cluster, error) = match cluster {
            Ok(v) => (v, Value::Null),
            Err(e) => (Value::Null, json!({ "code": e.code, "message": e.message })),
        };
        print_json(&json!({
            "daemon": "running", "unit": unit, "local": local, "cluster": cluster, "error": error,
        }));
        return Ok(());
    }
    println!("daemon      running (unit: {unit})");
    println!("version     {}", col(&local, "/version"));
    println!("api         v{}", col(&local, "/api_version"));
    if initialised {
        println!("state       initialised");
        println!("machine     {}", col(&local, "/machine"));
        println!("cluster id  {}", col(&local, "/cluster_id"));
        println!("role        {}", col(&local, "/role"));
        // `voter` is also true on a standby: the machine holds the cluster's state.
        let controller = local.get("voter").and_then(Value::as_bool) == Some(true);
        println!("controller  {}", if controller { "yes" } else { "no" });
        println!("leader      {}", col(&local, "/leader"));
        println!("leader at   {}", col(&local, "/leader_addr"));
        println!("view index  {}", col(&local, "/view_cursor"));
        println!(
            "view age    {}",
            field(&local, "/view_age_ms").map_or_else(|| "-".into(), |ms| format!("{ms} ms"))
        );
    } else if let Some(left) = left {
        println!("state       left the cluster");
        println!("machine     {} (no longer a member)", col(left, "/machine"));
        println!("cluster id  {}", col(left, "/cluster_id"));
        println!("left at     {}", col(left, "/left_at"));
        println!();
        println!("{}", col(&local, "/message"));
        return Ok(());
    } else {
        println!("state       not initialised");
    }
    match cluster {
        Ok(v) => {
            println!();
            cluster_kv(&v);
        }
        Err(e) => println!("cluster     {e}"),
    }
    Ok(())
}

#[cfg(feature = "daemon")]
fn systemctl_action(g: &Global, action: &str) -> Result<()> {
    let out = std::process::Command::new("systemctl")
        .args([action, crate::install::UNIT_NAME])
        .output()
        .map_err(|e| Error::unavailable(format!("systemctl: {e}")))?;
    if !out.status.success() {
        if action != "stop" && !crate::install::has_unit() {
            return Err(setup::no_daemon());
        }
        return Err(Error::unavailable(format!(
            "systemctl {action} nca: {}",
            String::from_utf8_lossy(&out.stderr).trim()
        )));
    }
    let state = crate::install::unit_state();
    done(
        g,
        format!("nca.service: {state}"),
        &json!({ "action": action, "state": state }),
    );
    Ok(())
}

#[cfg(feature = "daemon")]
pub async fn start(g: &Global) -> Result<()> {
    systemctl_action(g, "start")
}
#[cfg(feature = "daemon")]
pub async fn stop(g: &Global) -> Result<()> {
    systemctl_action(g, "stop")
}
#[cfg(feature = "daemon")]
pub async fn restart(g: &Global) -> Result<()> {
    systemctl_action(g, "restart")
}

/// `journalctl -u nca`; exits with journalctl's status.
#[cfg(feature = "daemon")]
pub async fn logs(g: &Global, follow: bool) -> Result<()> {
    let mut args = vec!["-u", "nca", "--no-pager"];
    if follow {
        args.push("-f");
    }
    if g.json {
        args.extend(["-o", "json"]);
    }
    let status = std::process::Command::new("journalctl")
        .args(&args)
        .status()
        .map_err(|e| Error::unavailable(format!("journalctl: {e}")))?;
    if !status.success() {
        std::process::exit(status.code().unwrap_or(1));
    }
    Ok(())
}

pub async fn version(g: &Global) -> Result<()> {
    done(
        g,
        format!(
            "nca {} (admin API v{})",
            crate::VERSION,
            crate::contract::API_VERSION
        ),
        &json!({ "version": crate::VERSION, "api_version": crate::contract::API_VERSION }),
    );
    Ok(())
}

/// The daemon itself: loads the config, builds `Docker`, `LinuxNet`, `Edge`, runs
/// `Node::start` until SIGTERM, then `Node::shutdown`.
#[cfg(feature = "daemon")]
pub async fn daemon(_g: &Global, config: Option<std::path::PathBuf>) -> Result<()> {
    use std::sync::Arc;
    init_tracing();
    let _ = crate::update::machine::installed_binary();
    let path = config.unwrap_or_else(|| PathBuf::from("/etc/nca/config.json"));
    let mut cfg: crate::NodeConfig = match std::fs::read(&path) {
        Ok(b) => serde_json::from_slice(&b)
            .map_err(|e| Error::invalid(format!("{}: {e}", path.display())))?,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
            tracing::warn!(path = %path.display(), "no config file; using defaults");
            crate::NodeConfig::default()
        }
        Err(e) => return Err(Error::internal(format!("{}: {e}", path.display()))),
    };
    cfg.config_path = path;
    let shared = Arc::new(cfg.clone());
    let docker = Arc::new(crate::docker::Docker::new(cfg.docker_socket.clone()));
    let rt: Arc<dyn crate::ContainerRuntime> = docker.clone();
    {
        let cfg = shared.clone();
        tokio::spawn(async move { docker.provide_pod_runtime(&cfg).await });
    }
    let net: Arc<dyn crate::HostNet> = Arc::new(crate::net::LinuxNet::new(shared.clone()));
    let proxy = Arc::new(crate::proxy::Edge::new(shared));
    use tokio::signal::unix::{SignalKind, signal};
    let mut term = signal(SignalKind::terminate())?;
    let mut int = signal(SignalKind::interrupt())?;
    tracing::info!(version = crate::VERSION, "nca daemon starting");
    release_left_host(&cfg, rt.as_ref()).await;
    let mut node = crate::Node::start(cfg.clone(), rt.clone(), net.clone(), proxy.clone()).await?;
    tracing::info!("nca daemon started");
    loop {
        let address = readiness::address(&node)?;
        let next = tokio::select! {
            _ = readiness::serve(address, proxy.clone()) => unreachable!(),
            _ = term.recv() => None,
            _ = int.recv() => None,
            l = node.wait_lifecycle() => Some(l),
        };
        match next {
            None => break,
            Some(crate::Lifecycle::Enrolled) => {
                // `nca setup` / `nca join` completed: come up enrolled in the same process.
                tracing::info!("enrolled; restarting the node");
                node.shutdown().await;
                node =
                    crate::Node::start(cfg.clone(), rt.clone(), net.clone(), proxy.clone()).await?;
                tracing::info!("nca daemon started (enrolled)");
            }
            Some(crate::Lifecycle::Gone) => {
                // DECISIONS 36: the machine left (or was removed). The node already stopped
                // every member task and removed its containers; remove the rest of what it
                // ran for the cluster, then come back answering only the Unix socket (`nca
                // status` says it left, `nca join` enrols it again). That start forgets the
                // old identity, so this daemon never contacts the cluster with it again.
                tracing::info!("this machine left the cluster; releasing its host resources");
                node.shutdown().await;
                release_left_host(&cfg, rt.as_ref()).await;
                // Under systemd (`Restart=always`), exit so the unit starts a fresh process:
                // connections the old node accepted (a followed event stream, for one) are
                // tasks of this process that its shutdown does not end, and they would keep
                // answering for the cluster. The next start comes up in left mode.
                if std::env::var_os("INVOCATION_ID").is_some() {
                    tracing::info!("exiting so systemd starts the daemon again in left mode");
                    return Ok(());
                }
                node =
                    crate::Node::start(cfg.clone(), rt.clone(), net.clone(), proxy.clone()).await?;
                tracing::info!("nca daemon started (left the cluster)");
            }
            Some(crate::Lifecycle::Failed) => {
                // The Raft core died: exit non-zero so systemd restarts the daemon from disk.
                node.shutdown().await;
                return Err(crate::Error::internal(
                    "the raft core stopped on a fatal error; exiting for a restart",
                ));
            }
            Some(crate::Lifecycle::Running) => {}
        }
    }
    tracing::info!("nca daemon stopping; containers keep running");
    node.shutdown().await;
    Ok(())
}

/// (1.2.6) One ingress process, until it has finished; without a number the switch to the next
/// one (`proxy::units`).
#[cfg(feature = "daemon")]
pub async fn ingress(number: Option<u64>) -> Result<()> {
    init_tracing();
    let Some(number) = number else {
        return crate::proxy::units::switch().await;
    };
    if crate::proxy::units::is_over(number) {
        tracing::info!(number, "a newer ingress process serves; nothing to do");
        crate::ingress::ready();
        return Ok(());
    }
    crate::ingress::run(number).await
}

/// DECISIONS 36: when this machine left a cluster and the host's cluster resources are not
/// removed yet (`local.db`'s left record), removes them (`machine::leave::release_host`) and
/// records it. Runs before each node start of the real daemon; a failure is logged and tried
/// again at the next start.
#[cfg(feature = "daemon")]
async fn release_left_host(cfg: &crate::NodeConfig, rt: &dyn crate::ContainerRuntime) {
    let local = match crate::local::LocalHandle::open(&cfg.local_db()) {
        Ok(l) => l,
        Err(e) => {
            tracing::warn!("cannot open local.db to check for a left cluster: {e}");
            return;
        }
    };
    match crate::cluster::left_record(&local) {
        Ok(Some(left)) if !left.host_released => {}
        Ok(_) => return,
        Err(e) => {
            tracing::warn!("cannot read the left record: {e}");
            return;
        }
    }
    match crate::machine::leave::release_host(cfg, rt).await {
        Ok(removed) => {
            tracing::info!(removed = ?removed, "removed the host resources of the cluster left");
            if let Err(e) = crate::cluster::mark_host_released(&local) {
                tracing::warn!("cannot record the released host resources: {e}");
            }
        }
        Err(e) => tracing::warn!("{e}; retried at the next daemon start"),
    }
}

/// Logs to stderr (journald). Level from `NCA_LOG` (`error`..`trace`), default `info`.
#[cfg(feature = "daemon")]
fn init_tracing() {
    let level = std::env::var("NCA_LOG")
        .ok()
        .and_then(|s| s.parse::<tracing::Level>().ok())
        .unwrap_or(tracing::Level::INFO);
    // `h2` warns of each visitor that it ends for flooding: whoever floods would fill the journal.
    let targets = Targets::new()
        .with_default(level)
        .with_target("h2", level.min(tracing::Level::ERROR));
    let _ = tracing_subscriber::fmt()
        .with_max_level(level)
        .with_writer(std::io::stderr)
        .finish()
        .with(targets)
        .try_init();
}

// ───────────────────────────── contexts ─────────────────────────────

pub async fn context(g: &Global, c: ContextCmd) -> Result<()> {
    match c {
        ContextCmd::Add {
            name,
            endpoint,
            api_key_stdin,
        } => {
            nonempty(&name, "context name")?;
            if name == LOCAL_CONTEXT {
                return Err(Error::invalid(
                    "\"local\" is reserved for the local daemon socket",
                ));
            }
            let endpoint = client::normalize_endpoint(&endpoint)?;
            if !api_key_stdin {
                return Err(Error::invalid(
                    "pass --api-key-stdin and the nca_v1 API key on stdin (keys never go on the command line)",
                ));
            }
            let raw = read_stdin("API key")?.trim().to_string();
            let key = ApiKey::parse(&raw)?;
            verify_endpoint(&endpoint, &key).await?;
            let mut all = Contexts::load()?;
            all.contexts.insert(
                name.clone(),
                Context::new(endpoint.clone(), key.raw.clone()),
            );
            if all.current.is_none() {
                all.current = Some(name.clone());
            }
            all.save()?;
            done(
                g,
                format!(
                    "context {name} added ({endpoint}, cluster {})",
                    key.cluster_id
                ),
                &json!({ "name": name, "endpoint": endpoint, "cluster_id": key.cluster_id }),
            );
        }
        ContextCmd::Use { name } => {
            let mut all = Contexts::load()?;
            #[cfg(not(feature = "daemon"))]
            if name == LOCAL_CONTEXT {
                return Err(Error::invalid(
                    "this build has no local daemon. Choose a remote context",
                ));
            }
            if name != LOCAL_CONTEXT && !all.contexts.contains_key(&name) {
                return Err(Error::not_found(format!("no context named {name:?}")));
            }
            all.current = if name == LOCAL_CONTEXT {
                None
            } else {
                Some(name.clone())
            };
            all.save()?;
            done(
                g,
                format!("using context {name}"),
                &json!({ "current": name }),
            );
        }
        ContextCmd::List => {
            let all = Contexts::load()?;
            let current = all.current.clone().unwrap_or_else(|| LOCAL_CONTEXT.into());
            #[cfg(not(feature = "daemon"))]
            let mut rows = Vec::new();
            #[cfg(feature = "daemon")]
            let mut rows = vec![json!({
                "name": LOCAL_CONTEXT, "endpoint": local_socket(),
                "current": current == LOCAL_CONTEXT, "cluster_id": null, "token_id": null,
            })];
            for (n, c) in &all.contexts {
                // Never the key itself.
                let key = ApiKey::parse(&c.api_key).ok();
                rows.push(json!({
                    "name": n, "endpoint": c.endpoint, "current": *n == current,
                    "cluster_id": key.as_ref().map(|k| k.cluster_id.clone()),
                    "token_id": key.as_ref().map(|k| k.token_id.clone()),
                }));
            }
            show_list(
                g,
                rows,
                &[
                    ("CURRENT", "/current"),
                    ("NAME", "/name"),
                    ("ENDPOINT", "/endpoint"),
                    ("CLUSTER", "/cluster_id"),
                    ("KEY", "/token_id"),
                ],
                Some(|r| {
                    let mut r = r.clone();
                    r["current"] = json!(if r["current"] == json!(true) { "*" } else { "" });
                    r
                }),
            );
        }
    }
    Ok(())
}

/// The handshake against a new context: `GET /v3/info` must answer API version 3
/// and the key's cluster ID. An endpoint that cannot answer now (unreachable or no quorum) is accepted with a warning; a wrong cluster, a refused
/// key or a daemon of another API version is an error and nothing is saved.
async fn verify_endpoint(endpoint: &str, key: &ApiKey) -> Result<()> {
    let probe = async {
        let c = Client::with_key(endpoint, key).await?;
        get(&c, "/v3/info").await
    };
    match tokio::time::timeout(Duration::from_secs(15), probe).await {
        Ok(Ok(info)) => {
            if info.get("api_version").and_then(Value::as_u64)
                != Some(u64::from(crate::contract::API_VERSION))
            {
                return Err(Error::incompatible_api(format!(
                    "{endpoint} serves admin API version {}, this nca speaks {}",
                    col(&info, "/api_version"),
                    crate::contract::API_VERSION
                )));
            }
            if str_of(&info, "/cluster_id") != Some(key.cluster_id.as_str()) {
                return Err(Error::unauthenticated(format!(
                    "{endpoint} belongs to cluster {}, the key to cluster {}",
                    col(&info, "/cluster_id"),
                    key.cluster_id
                )));
            }
            Ok(())
        }
        Ok(Err(e)) if e.code == ErrorCode::NotFound => Err(Error::incompatible_api(format!(
            "{endpoint}: the daemon does not serve admin API v{}",
            crate::contract::API_VERSION
        ))),
        Ok(Err(e)) if e.code == ErrorCode::Unavailable => {
            eprintln!("warning: could not verify {endpoint} now ({e}); saved anyway");
            Ok(())
        }
        Ok(Err(e)) => Err(e),
        Err(_) => {
            eprintln!("warning: {endpoint} did not answer within 15 s; saved anyway");
            Ok(())
        }
    }
}

// ───────────────────────────── cluster ─────────────────────────────

#[cfg(feature = "daemon")]
pub async fn cluster(g: &Global, c: ClusterCmd) -> Result<()> {
    match c {
        ClusterCmd::Status => {
            let cl = admin_client(g).await?;
            let v = get(&cl, "/v3/cluster/status").await?;
            show(g, &v, cluster_kv);
        }
        ClusterCmd::Resources => {
            let cl = admin_client(g).await?;
            let v = get(&cl, "/v3/cluster/resources").await?;
            show(g, &v, resources_table);
        }
        ClusterCmd::Backup { out } => {
            let file = match out {
                Some(f) => f,
                None => PathBuf::from(format!(
                    "nca-backup-{}.db",
                    chrono::Utc::now().format("%Y%m%dT%H%M%SZ")
                )),
            };
            let file = if file.is_absolute() {
                file
            } else {
                std::env::current_dir()?.join(file)
            };
            if file.exists() {
                return Err(Error::conflict(format!(
                    "{} already exists",
                    file.display()
                )));
            }
            let n = match selected_context(g)? {
                // On the machine: the daemon writes the file itself.
                None => {
                    write(
                        &local_client(),
                        "POST",
                        "/v3/local/backup",
                        Some(&json!({ "path": file })),
                        &[],
                    )
                    .await?;
                    std::fs::metadata(&file).map(|m| m.len()).unwrap_or(0)
                }
                Some((name, ctx)) => {
                    let cl = Client::from_context(&name, &ctx).await?;
                    backup_download(&cl, &file).await?
                }
            };
            done(
                g,
                format!("backup written to {} ({n} bytes)", file.display()),
                &json!({ "file": file, "bytes": n }),
            );
        }
        ClusterCmd::RestoreAuthority { out } => {
            let cl = admin_client(g).await?;
            let authority = get(&cl, "/v3/restore-authority").await?;
            let body = serde_json::to_vec_pretty(&authority)?;
            write_new_file(&out, &body, 0o600)?;
            let sha256 = sha256_hex(&body);
            done(
                g,
                format!(
                    "restore authority written to {}\nSHA-256 {sha256}",
                    out.display()
                ),
                &json!({ "file": out, "sha256": sha256 }),
            );
        }
    }
    Ok(())
}

/// The resource blocks of `ClusterResources` (a cluster's or one machine's), one row each.
#[cfg(feature = "daemon")]
fn resources_table(v: &Value) {
    let rows: Vec<Value> = [
        "capacity",
        "allocatable",
        "allocated",
        "available",
        "responder_reserved",
        "responder_allocated",
    ]
    .iter()
    .map(|k| quantity_row(k, v.get(*k)))
    .collect();
    table(
        &rows,
        &[
            ("", "/_"),
            ("CPU", "/cpu"),
            ("MEMORY", "/memory"),
            ("DISK", "/disk"),
        ],
    );
}

#[cfg(feature = "daemon")]
fn quantity_row(name: &str, q: Option<&Value>) -> Value {
    json!({
        "_": name,
        "cpu": fmt_cpu(q.and_then(|q| q.get("cpu"))),
        "memory": fmt_bytes(q.and_then(|q| q.get("memory"))),
        "disk": fmt_bytes(q.and_then(|q| q.get("disk"))),
    })
}

/// Streams `GET /v3/backup` into `file` (`0600`, written beside it then renamed).
#[cfg(feature = "daemon")]
async fn backup_download(cl: &Client, file: &Path) -> Result<u64> {
    use std::os::unix::fs::OpenOptionsExt;
    let mut s = cl.stream("/v3/backup").await?;
    let name = file
        .file_name()
        .ok_or_else(|| Error::invalid(format!("{}: not a file name", file.display())))?;
    let tmp = file.with_file_name(format!(".{}.tmp", name.to_string_lossy()));
    let _ = std::fs::remove_file(&tmp);
    let mut f = std::fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(&tmp)
        .map_err(|e| Error::invalid(format!("{}: {e}", tmp.display())))?;
    let mut n = 0u64;
    let result: Result<()> = async {
        while let Some(chunk) = s.next().await {
            let chunk = chunk?;
            f.write_all(&chunk)?;
            n += chunk.len() as u64;
        }
        f.sync_all()?;
        Ok(())
    }
    .await;
    if let Err(e) = result {
        let _ = std::fs::remove_file(&tmp);
        return Err(e);
    }
    drop(f);
    std::fs::rename(&tmp, file)?;
    crate::install::sync_dir(file)?;
    Ok(n)
}

// ───────────────────────────── events ─────────────────────────────

#[cfg(feature = "daemon")]
const EVENT_COLS: &[(&str, &str)] = &[
    ("ID", "/id|/seq"),
    ("TIME", "/timestamp"),
    ("TYPE", "/type"),
    ("APP", "/app_id"),
    ("MACHINE", "/machine_id"),
    ("DATA", "/data"),
];

/// `GET /v3/events`: one page set, or `--follow` as an NDJSON stream.
#[cfg(feature = "daemon")]
pub async fn events(g: &Global, a: EventsArgs) -> Result<()> {
    let cl = if a.daemon {
        local_client()
    } else {
        admin_client(g).await?
    };
    let mut q = Vec::new();
    if a.daemon {
        q.push("scope=daemon".to_string());
    }
    if !a.types.is_empty() {
        let joined: Vec<String> = a.types.iter().map(|t| encode(t.trim())).collect();
        q.push(format!("types={}", joined.join(",")));
    }
    if a.follow {
        return follow_events(g, &cl, q, a.cursor, a.daemon).await;
    }
    if let Some(c) = a.cursor {
        q.push(format!("cursor={c}"));
    }
    let (rows, next) = list_n(&cl, "GET", &with_query("/v3/events", &q), None, a.limit).await?;
    show_page(
        g,
        rows,
        next,
        EVENT_COLS,
        Some(|r| {
            let mut r = r.clone();
            if let Some(ts) = r.get("ts").cloned() {
                r.as_object_mut()
                    .map(|m| m.entry("timestamp").or_insert(ts));
            }
            r
        }),
    );
    Ok(())
}

/// a stream with no data at all (the server sends an empty keepalive line after
/// 5 s of silence) for this long is a broken connection.
#[cfg(feature = "daemon")]
const EVENT_SILENCE: Duration = Duration::from_secs(45);
/// DECISIONS 41 (the SDK watch's budget too): `nca events --follow` gives up after this many
/// consecutive failed attempts, waiting these delays (plus 0-20 % jitter) before each retry,
/// all within [`EVENT_RETRY_WINDOW`] of the first failure. An attempt failed when its stream
/// did not open, or ended before it delivered an event and before it stayed open
/// [`EVENT_SILENCE`]; a stream that did either starts the budget again.
#[cfg(feature = "daemon")]
const EVENT_ATTEMPTS: usize = 5;
#[cfg(feature = "daemon")]
const EVENT_RETRY_DELAYS_MS: [u64; EVENT_ATTEMPTS] = [500, 1_000, 2_000, 4_000, 8_000];
#[cfg(feature = "daemon")]
const EVENT_RETRY_WINDOW: Duration = Duration::from_secs(300);

/// `nca events --follow`: prints each event once, in order. Without `--cursor`
/// it follows from now: the first stream is opened without a cursor and its
/// `X-NCA-Event-Cursor` header names where it starts (one request). On a transport break, a
/// `503`/`504`, a stream that ends, or [`EVENT_SILENCE`] without data, it reconnects with
/// `cursor` = the last printed id (or the header's cursor) within the DECISIONS 41 budget, and
/// never prints an id twice. `cursor_expired` ends it with what was missed; any other error
/// ends it; so does the machine it follows through the local socket leaving the cluster.
#[cfg(feature = "daemon")]
async fn follow_events(
    g: &Global,
    cl: &Client,
    base: Vec<String>,
    cursor: Option<u64>,
    daemon: bool,
) -> Result<()> {
    let mut last: Option<u64> = cursor;
    // Consecutive failed attempts, retries made, and when the current failure run started.
    let mut failed = 0usize;
    let mut retries = 0usize;
    let mut since: Option<std::time::Instant> = None;
    loop {
        let mut q = base.clone();
        if let Some(c) = last {
            q.push(format!("cursor={c}"));
        }
        q.push("follow=true".into());
        let opened_at = std::time::Instant::now();
        let mut delivered = false;
        let why = match cl.stream_with_headers(&with_query("/v3/events", &q)).await {
            Err(e) => e,
            Ok((headers, s)) => {
                if last.is_none() {
                    let start = headers
                        .get(crate::contract::EVENT_CURSOR_HEADER)
                        .and_then(|v| v.to_str().ok())
                        .and_then(|v| v.trim().parse::<u64>().ok())
                        .ok_or_else(|| {
                            Error::unavailable(format!(
                                "the event stream did not name its start cursor ({})",
                                crate::contract::EVENT_CURSOR_HEADER
                            ))
                        })?;
                    last = Some(start);
                }
                let mut at = last.unwrap_or(0);
                if since.is_some() {
                    eprintln!("reconnected; following the events after {at}");
                }
                let mut lines = Box::pin(client::ndjson(silence_limited(s)));
                loop {
                    let ev = match lines.next().await {
                        None => break Error::unavailable("the server closed the event stream"),
                        Some(Err(e)) => break e,
                        Some(Ok(ev)) => ev,
                    };
                    if let Err(e) = stream_error(&ev) {
                        break e;
                    }
                    let id = ev
                        .get("id")
                        .or_else(|| ev.get("seq"))
                        .and_then(Value::as_u64);
                    if id.is_some_and(|id| id <= at) {
                        continue;
                    }
                    let line = if g.json {
                        ev.to_string()
                    } else {
                        EVENT_COLS
                            .iter()
                            .map(|(_, p)| col(&ev, p))
                            .collect::<Vec<_>>()
                            .join("  ")
                    };
                    let mut out = std::io::stdout().lock();
                    if writeln!(out, "{line}").and_then(|_| out.flush()).is_err() {
                        return Ok(());
                    }
                    if let Some(id) = id {
                        at = id;
                        last = Some(id);
                    }
                    delivered = true;
                }
            }
        };
        let after = last.map_or_else(|| "the start".to_string(), |c| format!("event {c}"));
        let resume = last.map_or_else(String::new, |c| format!("; resume with --cursor {c}"));
        if why.code == ErrorCode::CursorExpired {
            return Err(Error::cursor_expired(format!(
                "the events after {after} were trimmed (retention) before they could be read, \
                 so some events were missed; run nca events --follow again without --cursor to \
                 follow from now ({})",
                why.message
            )));
        }
        if !matches!(why.code, ErrorCode::Unavailable | ErrorCode::UnknownOutcome) {
            return Err(stream_failed(
                why,
                format!("the event stream stopped after {after}"),
            ));
        }
        // A stream that delivered events or stayed open starts the budget again.
        if delivered || opened_at.elapsed() >= EVENT_SILENCE {
            failed = 0;
            retries = 0;
            since = None;
        } else {
            failed += 1;
        }
        let started = *since.get_or_insert_with(std::time::Instant::now);
        // Cluster events through the local socket: the machine may have left the cluster
        // (DECISIONS 36). Its daemon-scope events go on.
        if let Some(message) = if daemon { None } else { left_here(cl).await } {
            return Err(stream_failed(
                Error::gone(format!(
                    "{message}. Follow the cluster's events from a controller or a context{resume}"
                )),
                format!("the event stream ended after {after}: this machine left the cluster"),
            ));
        }
        if failed >= EVENT_ATTEMPTS {
            return Err(stream_failed(
                why,
                format!(
                    "the event stream could not be resumed after {EVENT_ATTEMPTS} attempts{resume}"
                ),
            ));
        }
        let base_ms = EVENT_RETRY_DELAYS_MS[retries.min(EVENT_ATTEMPTS - 1)];
        let jitter = u64::from(
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap_or_default()
                .subsec_nanos(),
        ) % 21;
        let delay = Duration::from_millis(base_ms + base_ms * jitter / 100);
        if started.elapsed() + delay > EVENT_RETRY_WINDOW {
            return Err(stream_failed(
                why,
                format!(
                    "the event stream could not be resumed within {} s{resume}",
                    EVENT_RETRY_WINDOW.as_secs()
                ),
            ));
        }
        retries += 1;
        eprintln!(
            "the event stream broke after {after} ({why}); reconnecting in {:.1} s \
             (attempt {}/{EVENT_ATTEMPTS})",
            delay.as_secs_f64(),
            failed + 1,
        );
        tokio::time::sleep(delay).await;
    }
}

/// When `cl` is this machine's socket and its daemon says the machine left its cluster
/// (DECISIONS 36), the daemon's message about it.
#[cfg(feature = "daemon")]
async fn left_here(cl: &Client) -> Option<String> {
    if !matches!(cl.endpoint, client::Endpoint::Unix(_)) {
        return None;
    }
    // Not `get`: a follower has its own budget for a daemon that is away.
    let status: Value = cl
        .request("GET", "/v3/local/status", None, &[])
        .await
        .ok()?;
    status.get("left").filter(|l| l.is_object())?;
    Some(
        str_of(&status, "/message")
            .unwrap_or("this machine left its cluster")
            .to_string(),
    )
}

/// Ends `s` with `unavailable` after [`EVENT_SILENCE`] without a chunk.
#[cfg(feature = "daemon")]
fn silence_limited(s: crate::types::LogStream) -> crate::types::LogStream {
    Box::pin(futures_util::stream::unfold(Some(s), |s| async move {
        let mut s = s?;
        match tokio::time::timeout(EVENT_SILENCE, s.next()).await {
            Ok(Some(chunk)) => Some((chunk, Some(s))),
            Ok(None) => None,
            Err(_) => Some((
                Err(Error::unavailable(format!(
                    "no data, not even a keepalive, for {} s",
                    EVENT_SILENCE.as_secs()
                ))),
                None,
            )),
        }
    }))
}

/// A stream line `{"error": {...}}` ends the stream with that error.
fn stream_error(line: &Value) -> Result<()> {
    let Some(err) = line.get("error") else {
        return Ok(());
    };
    let code = err
        .get("code")
        .cloned()
        .and_then(|c| serde_json::from_value(c).ok())
        .unwrap_or(ErrorCode::Unavailable);
    let mut msg = err
        .get("message")
        .and_then(Value::as_str)
        .unwrap_or("the stream failed")
        .to_string();
    if let Some(id) = err.get("request_id").and_then(Value::as_str) {
        msg = format!("{msg} (request {id})");
    }
    Err(Error::new(code, msg))
}

/// Log lines (`Log`, NDJSON): `--json` prints each line unchanged; otherwise
/// `TIME POD [stderr] MESSAGE`. A daemon that stops ends its streams as it ends one whose pod
/// is gone, so after the last line the daemon must still answer, else the stream was cut.
#[cfg(feature = "daemon")]
async fn stream_logs(g: &Global, cl: &Client, path: &str) -> Result<()> {
    let s = through_restart(cl, true, async || cl.stream(path).await).await?;
    let mut lines = Box::pin(client::ndjson(s));
    while let Some(line) = lines.next().await {
        let line = line?;
        stream_error(&line)?;
        let text = if g.json {
            line.to_string()
        } else {
            let stream = match str_of(&line, "/stream") {
                Some("stderr") => " [stderr]",
                _ => "",
            };
            format!(
                "{} {}{stream} {}",
                col(&line, "/timestamp"),
                col(&line, "/pod_id"),
                str_of(&line, "/message").unwrap_or("")
            )
        };
        let mut out = std::io::stdout().lock();
        if writeln!(out, "{text}").and_then(|_| out.flush()).is_err() {
            // stdout closed (e.g. piped into `head`): stop quietly.
            return Ok(());
        }
    }
    // Not `get`: it would wait for a daemon that restarts, and the stream is lost by then.
    match cl.request::<Value>("GET", "/v3/info", None, &[]).await {
        Err(e) if e.code == ErrorCode::Unavailable => Err(stream_failed(
            e,
            "the log stream ended and the daemon no longer answers".into(),
        )),
        _ => Ok(()),
    }
}

// ───────────────────────────── daemon-local webhooks ─────────────────────────────

#[cfg(feature = "daemon")]
pub async fn cluster_webhook(g: &Global, c: ClusterWebhookCmd) -> Result<()> {
    let cl = admin_client(g).await?;
    let path = |id: &str| format!("/v3/webhooks/{}", encode(id));
    match c {
        ClusterWebhookCmd::List => {
            let rows = list(&cl, "/v3/webhooks").await?;
            show_list(
                g,
                rows,
                &[
                    ("ID", "/id"),
                    ("URL", "/url"),
                    ("EVENTS", "/events"),
                    ("SECRET", "/secret/secret"),
                    ("INFRA", "/infrastructure"),
                    ("VERSION", "/version"),
                ],
                None,
            );
        }
        ClusterWebhookCmd::Get { id } => show(g, &get(&cl, &path(&id)).await?, kv),
        ClusterWebhookCmd::Remove { id, if_version } => {
            let v = write(
                &cl,
                "DELETE",
                &path(&id),
                None,
                &if_match(&if_version.map(|v| v.to_string())),
            )
            .await?;
            let msg = if v.get("removed") == Some(&json!(true)) {
                format!("webhook {id} removed (revision {})", col(&v, "/revision"))
            } else {
                format!("webhook {id} did not exist")
            };
            done(g, msg, &v);
        }
        ClusterWebhookCmd::Test { id } => {
            let v = write(
                &cl,
                "POST",
                &format!("{}:test", path(&id)),
                Some(&json!({})),
                &[],
            )
            .await?;
            let outcome = if v.get("ok") == Some(&json!(true)) {
                "delivered"
            } else {
                "failed"
            };
            done(
                g,
                format!(
                    "webhook {id} test {outcome} ({})",
                    str_of(&v, "/message").unwrap_or("-")
                ),
                &v,
            );
        }
        ClusterWebhookCmd::Deliveries { id } => {
            let rows = list(&cl, &format!("{}/deliveries", path(&id))).await?;
            show_list(
                g,
                rows,
                &[
                    ("EVENT", "/event_id"),
                    ("STATE", "/state"),
                    ("ATTEMPTS", "/attempts"),
                    ("LAST_ATTEMPT", "/last_attempt_at"),
                    ("POD", "/pod_id"),
                    ("MESSAGE", "/message"),
                ],
                None,
            );
        }
    }
    Ok(())
}

#[cfg(feature = "daemon")]
const LOCAL_WEBHOOKS: &str = "/v3/local/webhooks";

/// Daemon-local webhooks: shapes over the local socket.
#[cfg(feature = "daemon")]
pub async fn webhook(g: &Global, c: WebhookCmd) -> Result<()> {
    let cl = local_client();
    match c {
        WebhookCmd::Create { name, url, events } => {
            nonempty(&name, "webhook name")?;
            nonempty(&url, "--url")?;
            let body = json!({ "name": name, "url": url, "events": events, "scope": "daemon" });
            let v = write(&cl, "POST", LOCAL_WEBHOOKS, Some(&body), &[]).await?;
            done(g, format!("webhook {name} created"), &v);
        }
        WebhookCmd::List => {
            let rows = list(&cl, LOCAL_WEBHOOKS).await?;
            show_list(
                g,
                rows,
                &[("NAME", "/name"), ("URL", "/url"), ("EVENTS", "/events")],
                None,
            );
        }
        WebhookCmd::Update { name, url, events } => {
            nonempty(&name, "webhook name")?;
            let path = format!("{LOCAL_WEBHOOKS}/{}", encode(&name));
            let mut current = get(&cl, &path).await?;
            // `If-Match` carries the row's version (its ETag).
            let version = field(&current, "/version")
                .and_then(Value::as_u64)
                .map(|n| n.to_string());
            let target = match current.get_mut("spec").filter(|s| s.is_object()) {
                Some(s) => s,
                None => &mut current,
            };
            let obj = target
                .as_object_mut()
                .ok_or_else(|| Error::unavailable("webhook: unexpected response"))?;
            if let Some(u) = url {
                obj.insert("url".into(), json!(u));
            }
            if let Some(e) = events {
                obj.insert("events".into(), json!(e));
            }
            let body = Value::Object(obj.clone());
            let v = write(&cl, "PUT", &path, Some(&body), &if_match(&version)).await?;
            done(g, format!("webhook {name} updated"), &v);
        }
        WebhookCmd::Delete { name } => {
            nonempty(&name, "webhook name")?;
            let path = format!("{LOCAL_WEBHOOKS}/{}", encode(&name));
            let v = write(&cl, "DELETE", &path, None, &[]).await?;
            done(g, format!("webhook {name} deleted"), &v);
        }
        WebhookCmd::Test { name } => {
            nonempty(&name, "webhook name")?;
            let path = format!("{LOCAL_WEBHOOKS}/{}:test", encode(&name));
            let v = write(&cl, "POST", &path, None, &[]).await?;
            let message = if let Some(status) = v["status"].as_u64() {
                format!("webhook {name} received HTTP {status}")
            } else if let Some(error) = v["error"].as_str() {
                format!("webhook {name} test failed ({error})")
            } else {
                format!("webhook {name} test finished without a receiver status")
            };
            done(g, message, &v);
        }
        WebhookCmd::Deliveries { name } => {
            nonempty(&name, "webhook name")?;
            let path = format!("{LOCAL_WEBHOOKS}/{}/deliveries", encode(&name));
            let rows = list(&cl, &path).await?;
            show_list(
                g,
                rows,
                &[
                    ("EVENT", "/event|/event_id|/seq"),
                    ("ATTEMPT", "/attempt|/attempts"),
                    ("STATE", "/state|/status"),
                    ("AT", "/at|/last_attempt_at|/delivered_at"),
                    ("ERROR", "/error|/message"),
                ],
                None,
            );
        }
    }
    Ok(())
}

// ───────────────────────────── machines ─────────────────────────────

#[cfg(feature = "daemon")]
const MACHINE_COLS: &[(&str, &str)] = &[
    ("ID", "/id"),
    ("ROLE", "/role"),
    ("RAFT", "/raft_role"),
    ("STATE", "/state"),
    ("ADDRESS", "/address"),
    ("ZONE", "/zone"),
    ("ARCH", "/architecture"),
    ("VERSION", "/daemon_version"),
    ("INGRESS", "/ingress"),
    ("LAST_SEEN", "/last_seen"),
    ("SANDBOXES", "/sandboxes"),
];

fn label_query(labels: &[String]) -> Result<Vec<String>> {
    labels
        .iter()
        .map(|l| {
            let (k, _) = l
                .split_once('=')
                .ok_or_else(|| Error::invalid(format!("expected --label k=v, got {l:?}")))?;
            nonempty(k, "label key")?;
            Ok(format!("label={}", encode(l)))
        })
        .collect()
}

#[cfg(feature = "daemon")]
pub async fn machines(g: &Global, a: MachinesArgs) -> Result<()> {
    let cl = admin_client(g).await?;
    let mut q = label_query(&a.labels.labels)?;
    if let Some(s) = &a.state {
        q.push(format!("state={}", encode(s)));
    }
    let rows = list(&cl, &with_query("/v3/machines", &q)).await?;
    show_list(
        g,
        rows,
        MACHINE_COLS,
        Some(|machine| {
            let mut row = machine.clone();
            let value = match str_of(machine, "/sandboxes") {
                Some("ready") => "yes".to_string(),
                Some(reason) => format!("no: {reason}"),
                None => "no: waiting for the cluster update or machine facts".to_string(),
            };
            row["sandboxes"] = Value::String(value);
            row
        }),
    );
    Ok(())
}

#[cfg(feature = "daemon")]
fn machine_path(id: &str) -> Result<String> {
    nonempty(id, "machine id")?;
    Ok(format!("/v3/machines/{}", encode(id)))
}

/// How long `nca machine leave` waits for the machine to be removed before it returns with
/// the leave still running (it goes on without the CLI).
#[cfg(feature = "daemon")]
const LEAVE_WAIT: Duration = Duration::from_secs(15 * 60);

/// `nca machine leave` (`POST /v3/local/leave`), over this machine's socket whatever the
/// context. Waits until the daemon reports that the machine left (its pods moved, its seat
/// handed over, it is gone from `nca machines`) and ends with that, never with the connection
/// error of the daemon's restart into the left state. A machine that already left answers so
/// again. A repeat while the leave is under way starts nothing: it waits for that leave the
/// same way and ends as a leave of a machine that already left. After [`LEAVE_WAIT`] it
/// returns, saying the leave goes on.
#[cfg(feature = "daemon")]
async fn leave(g: &Global) -> Result<()> {
    let cl = local_client();
    // A leave can be sent again whatever became of the first: the daemon answers a repeat with
    // the leave under way, or with the cluster it left.
    let v = through_restart(&cl, true, async || {
        write(&cl, "POST", "/v3/local/leave", Some(&json!({})), &[]).await
    })
    .await?;
    let id = col(&v, "/machine_id");
    let already_left = |cluster_id: String, body: &Value| {
        done(
            g,
            format!(
                "machine {id} already left cluster {cluster_id}; nca status shows how to join again"
            ),
            body,
        );
    };
    if str_of(&v, "/state") == Some("left") {
        already_left(col(&v, "/cluster_id"), &v);
        return Ok(());
    }
    let repeat = v.get("already_leaving").and_then(Value::as_bool) == Some(true);
    if repeat {
        note(
            g,
            format!(
                "machine {id} is leaving the cluster already: this call starts nothing new and \
                 waits for that leave to finish..."
            ),
        );
    } else {
        note(
            g,
            format!(
                "machine {id} is leaving the cluster: its pods move to other machines, a \
                 controller gives up its Raft seat, then the machine is removed from nca \
                 machines; waiting..."
            ),
        );
    }
    let deadline = std::time::Instant::now() + LEAVE_WAIT;
    while std::time::Instant::now() < deadline {
        tokio::time::sleep(Duration::from_secs(2)).await;
        // The socket goes away for a moment while the daemon restarts into the left state.
        let Ok(status) = get(&cl, "/v3/local/status").await else {
            continue;
        };
        let Some(left) = status.get("left").filter(|l| l.is_object()) else {
            continue;
        };
        let body = json!({
            "machine_id": id,
            "state": "left",
            "cluster_id": left.get("cluster_id"),
        });
        if repeat {
            already_left(col(left, "/cluster_id"), &body);
            return Ok(());
        }
        done(
            g,
            format!(
                "machine {id} left cluster {}: it is no longer in nca machines, its containers \
                 and cluster network are removed, and this daemon now answers only nca status \
                 and nca join",
                col(left, "/cluster_id")
            ),
            &body,
        );
        return Ok(());
    }
    done(
        g,
        format!(
            "machine {id} is still leaving after {} minutes (its pods may have nowhere to go \
             yet); the leave goes on, and nca status on this machine says when it has left",
            LEAVE_WAIT.as_secs() / 60
        ),
        &v,
    );
    Ok(())
}

#[cfg(feature = "daemon")]
pub async fn machine(g: &Global, c: MachineCmd) -> Result<()> {
    if let MachineCmd::Leave = c {
        return leave(g).await;
    }
    let cl = admin_client(g).await?;
    match c {
        MachineCmd::Leave => unreachable!("handled above"),
        MachineCmd::Get { id } => {
            let v = get(&cl, &machine_path(&id)?).await?;
            // The resource blocks do not fit one line: a table of their own, as `cluster
            // resources` prints them, instead of a cut `resources` line.
            show(g, &v, |v| {
                let mut rest = v.clone();
                let resources = rest.as_object_mut().and_then(|o| o.remove("resources"));
                kv(&rest);
                if let Some(resources) = resources {
                    println!();
                    resources_table(&resources);
                }
            });
        }
        MachineCmd::Label { id, labels } => {
            let mut m = Map::new();
            for l in &labels {
                if let Some((k, v)) = l.split_once('=') {
                    nonempty(k, "label key")?;
                    m.insert(k.to_string(), json!(v));
                } else if let Some(k) = l.strip_suffix('-') {
                    nonempty(k, "label key")?;
                    m.insert(k.to_string(), Value::Null);
                } else {
                    return Err(Error::invalid(format!(
                        "expected k=v or k- (remove), got {l:?}"
                    )));
                }
            }
            let path = format!("{}:label", machine_path(&id)?);
            let v = write(&cl, "POST", &path, Some(&json!({ "labels": m })), &[]).await?;
            done(
                g,
                format!("machine {id} labels: {}", labels_text(v.get("labels"))),
                &v,
            );
        }
        MachineCmd::Drain { id, timeout } => {
            let timeout_ms = timeout.as_deref().map(parse_duration_ms).transpose()?;
            let path = machine_path(&id)?;
            let started = write(
                &cl,
                "POST",
                &format!("{path}:drain"),
                Some(&json!({ "timeout": timeout_ms })),
                &[],
            )
            .await?;
            note(g, format!("draining machine {id}..."));
            let mut state = started;
            loop {
                match str_of(&state, "/state") {
                    Some("completed") => break,
                    Some("failed") => {
                        return Err(Error::conflict(format!(
                            "drain of machine {id} failed: {}",
                            col(&state, "/message")
                        )));
                    }
                    Some("none") => {
                        return Err(Error::conflict(format!(
                            "machine {id} reports no drain in progress"
                        )));
                    }
                    _ => {}
                }
                tokio::time::sleep(Duration::from_secs(2)).await;
                state = get(&cl, &format!("{path}/drain")).await?;
            }
            done(
                g,
                format!("machine {id} drained (it stays draining until removed)"),
                &state,
            );
        }
        MachineCmd::Remove { id, force } => {
            let mut path = machine_path(&id)?;
            if force {
                path.push_str("?force=true");
            }
            let v = write(&cl, "DELETE", &path, None, &[]).await?;
            let msg = if v.get("removed") == Some(&json!(false)) {
                format!("machine {id} was not a member")
            } else {
                format!("machine {id} removed")
            };
            done(g, msg, &v);
        }
        MachineCmd::Plan {
            layout,
            zones,
            budget,
            predecessor,
            expires_in,
        } => {
            let body = json!({
                "layout": layout, "zones": zones, "budget": budget,
                "predecessor": predecessor, "expires_in": parse_duration_ms(&expires_in)?,
            });
            let v = write(&cl, "POST", "/v3/machines:plan", Some(&body), &[]).await?;
            show(g, &v, kv);
        }
        MachineCmd::Claim {
            reservation,
            instance_id,
        } => {
            let body = json!({"reservation": reservation, "instance_id": instance_id});
            let token = issue_token(&cl, "/v3/machines:claim", &body).await?;
            print_token(g, &token, None)?;
        }
        MachineCmd::Invite {
            role,
            labels,
            expires_in,
            max_uses,
            bootstrap_out,
        } => {
            if matches!(role, Some(MachineRole::Controller | MachineRole::Auto))
                && !labels.is_empty()
            {
                return Err(Error::invalid("--label is only for --role worker"));
            }
            if max_uses == 0 {
                return Err(Error::invalid("--max-uses must be at least 1"));
            }
            if matches!(role, Some(MachineRole::Auto)) && max_uses != 1 {
                return Err(Error::invalid("--role auto requires --max-uses 1"));
            }
            let labels = parse_labels(&labels)?;
            let lifetime = parse_duration_ms(&expires_in)?;
            let role = match role {
                Some(MachineRole::Worker) => "worker",
                Some(MachineRole::Controller) => "controller",
                Some(MachineRole::Auto) => "auto",
                None if labels.is_empty() && max_uses == 1 => invite_default(&cl).await?,
                None => "worker",
            };
            let body = json!({
                "role": role,
                "labels": labels,
                "expires_in": lifetime,
                "max_uses": max_uses,
            });
            let token = issue_token(&cl, "/v3/machines:invite", &body).await?;
            if role == "auto" {
                eprintln!(
                    "warning: this automatic invitation allows the machine to become a controller and hold cluster secrets"
                );
            }
            print_token(g, &token, bootstrap_out.as_deref())?;
        }
    }
    Ok(())
}

/// Only older servers without this endpoint fall back to the original worker default.
#[cfg(feature = "daemon")]
async fn invite_default(cl: &Client) -> Result<&'static str> {
    match get(cl, "/v3/machines:invite-default").await {
        Err(e) if e.code == ErrorCode::NotFound => Ok("worker"),
        Err(e) => Err(e),
        Ok(v) => match str_of(&v, "/role") {
            Some("auto") => Ok("auto"),
            Some("worker") => Ok("worker"),
            _ => Err(Error::unavailable(
                "invalid invitation default from the controller",
            )),
        },
    }
}

/// Two-step token issuance: create (inactive), then `:confirm` right away
/// (retried with the same key while the daemon cannot answer; an unconfirmed token is
/// collected after 5 minutes and is never usable).
async fn issue_token(cl: &Client, path: &str, body: &Value) -> Result<Value> {
    let token = write(cl, "POST", path, Some(body), &[]).await?;
    if str_of(&token, "/value").is_none_or(str::is_empty) {
        return Err(Error::unavailable("the token answer has no value"));
    }
    let id = str_of(&token, "/id")
        .ok_or_else(|| Error::unavailable("the token answer has no id"))?
        .to_string();
    let confirm = format!("/v3/tokens/{}:confirm", encode(&id));
    write_with_key(
        cl,
        "POST",
        &confirm,
        Some(&json!({})),
        &[],
        &idem_key(),
        true,
    )
    .await
    .map_err(|e| {
        Error::new(
            e.code,
            format!(
                "token {id} was issued but not confirmed, so it never becomes usable: {}",
                e.message
            ),
        )
    })?;
    Ok(token)
}

/// The value alone on stdout (pipeable into `nca join` or `context add
/// --api-key-stdin`), and a note of its id, scope and limits for a person (stderr, terminal
/// only); `--json`: the issuance body, every field. The bootstrap script goes to
/// `bootstrap_out` (0700) when asked.
fn print_token(g: &Global, token: &Value, bootstrap_out: Option<&Path>) -> Result<()> {
    #[cfg(feature = "daemon")]
    if let Some(file) = bootstrap_out {
        let script = str_of(token, "/bootstrap").ok_or_else(|| {
            Error::unavailable("the daemon returned no bootstrap script for this token")
        })?;
        write_new_file(file, script.as_bytes(), 0o700)?;
    }
    if g.json {
        print_json(token);
    } else {
        match str_of(token, "/value") {
            Some(t) => println!("{t}"),
            None => return Err(Error::unavailable("the daemon returned no token value")),
        }
    }
    let mut text = format!(
        "token {} ({}); expires {}; uses left {}; shown once, store it now",
        col(token, "/id"),
        col(token, "/scope"),
        col(token, "/expires_at"),
        col(token, "/uses_left")
    );
    if let Some(file) = bootstrap_out {
        text.push_str(&format!(
            "\nbootstrap script written to {} (run it with sh on the new machine)",
            file.display()
        ));
    }
    note(g, text);
    Ok(())
}

// ───────────────────────────── apps ─────────────────────────────

#[cfg(feature = "daemon")]
fn app_path(id: &str) -> Result<String> {
    nonempty(id, "app id")?;
    Ok(format!("/v3/apps/{}", encode(id)))
}

#[cfg(feature = "daemon")]
fn scale_text(v: Option<&Value>) -> String {
    match v {
        Some(Value::Number(n)) => n.to_string(),
        Some(Value::Object(a)) => format!(
            "{}-{} (auto)",
            a.get("min").map_or("-".into(), |x| short(x, 10)),
            a.get("max").map_or("-".into(), |x| short(x, 10))
        ),
        _ => "-".into(),
    }
}

#[cfg(feature = "daemon")]
fn app_row(a: &Value) -> Value {
    let count = |k: &str| match a.get(k) {
        Some(Value::Array(v)) => v.len(),
        Some(Value::Object(m)) => m.len(),
        _ => 0,
    };
    json!({
        "id": a.get("id"),
        "image": a.get("image"),
        "scale": scale_text(a.get("scale")),
        "routes": count("routes"),
        "volumes": count("volumes"),
        "connects_to": count("connects_to"),
        "labels": labels_text(a.get("labels")),
    })
}

/// A `Deployment`: the action, revision and the changes.
#[cfg(feature = "daemon")]
fn print_deployment(d: &Value) {
    println!(
        "{} {}: {} (revision {}, deployment {})",
        col(d, "/kind"),
        col(d, "/resource_id"),
        col(d, "/action"),
        col(d, "/revision"),
        col(d, "/id")
    );
    print_changes(d);
}

#[cfg(feature = "daemon")]
fn print_changes(d: &Value) {
    let changes: Vec<Value> = d
        .get("changes")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    if !changes.is_empty() {
        table(
            &changes,
            &[
                ("CHANGE", "/action"),
                ("KIND", "/kind"),
                ("RESOURCE", "/resource_id"),
                ("ROLLOUT", "/requires_rollout"),
            ],
        );
    }
}

/// A deploy preview (v3.md, Declarations): the changes, each workload's resolved images and
/// the review token to submit with the same file.
#[cfg(feature = "daemon")]
fn print_review(v: &Value) {
    if v.get("changes")
        .and_then(Value::as_array)
        .is_none_or(Vec::is_empty)
    {
        println!("no changes");
    }
    print_changes(v);
    let images = v.get("resolved_images").and_then(Value::as_object);
    for (workload, refs) in images.into_iter().flatten() {
        for (image, resolved) in refs.as_object().into_iter().flatten() {
            println!("{workload}: {image} -> {}", short(resolved, usize::MAX));
        }
    }
    println!(
        "review token: {}",
        str_of(v, "/review_token").unwrap_or("-")
    );
}

/// How long the first step of a rollout has to go well before `--wait` is over, as in the SDK.
#[cfg(feature = "daemon")]
const FIRST_STEP_HOLDS: Duration = Duration::from_secs(10);

/// Whether an app of a deployment is as far as `--wait` waits for: ready, or with a rollout in
/// steps once its share has been in effect for [`FIRST_STEP_HOLDS`]. `since` has when each app
/// was first seen like that.
#[cfg(feature = "daemon")]
fn app_settled(app: &Value, since: &mut BTreeMap<String, tokio::time::Instant>) -> bool {
    let id = str_of(app, "/app_id").unwrap_or_default();
    let state = str_of(app, "/rollout/state");
    if matches!(state, None | Some("kept")) {
        return matches!(str_of(app, "/state"), Some("ready" | "degraded"));
    }
    // The cluster says itself when a version that everybody has is through.
    if state == Some("starting") || app["rollout"]["share"] == 100 {
        since.remove(id);
        return false;
    }
    let now = tokio::time::Instant::now();
    now - *since.entry(id.to_string()).or_insert(now) >= FIRST_STEP_HOLDS
}

/// Polls `GET /v3/deployments/{id}` every second until `ready` or, for a rollout in steps, until
/// the first one went well (Ok), `failed`, `superseded` or `stopped` (errors), or `deadline_ms`
/// passes.
#[cfg(feature = "daemon")]
async fn wait_deployment(cl: &Client, id: &str, deadline_ms: u64) -> Result<Value> {
    let path = format!("/v3/deployments/{}", encode(id));
    let deadline = tokio::time::Instant::now() + Duration::from_millis(deadline_ms);
    let mut since = BTreeMap::new();
    loop {
        let status = get(cl, &path).await?;
        let msg = || col(&status, "/message");
        match str_of(&status, "/state") {
            Some("ready") => return Ok(status),
            Some("failed") => {
                return Err(Error::conflict(format!(
                    "deployment {id} failed: {}",
                    msg()
                )));
            }
            Some("superseded") => {
                return Err(Error::conflict(format!(
                    "deployment {id} was superseded: {}",
                    msg()
                )));
            }
            Some("stopped") => {
                return Err(Error::conflict(format!(
                    "deployment {id} stopped: the app is stopped"
                )));
            }
            _ => {}
        }
        let apps = status["apps"].as_array().map_or(&[][..], Vec::as_slice);
        let mut steps = false;
        let mut settled = true;
        for app in apps {
            steps |= field(app, "/rollout").is_some();
            settled &= app_settled(app, &mut since);
        }
        if steps && settled {
            return Ok(status);
        }
        if tokio::time::Instant::now() >= deadline {
            return Err(Error::unavailable(format!(
                "deployment {id} is still {} after the --wait deadline",
                col(&status, "/state")
            )));
        }
        tokio::time::sleep(Duration::from_secs(1)).await;
    }
}

/// A deploy-like answer: the Deployment, or with `wait` also its final status (`--json`:
/// `{"deployment", "status"}`).
#[cfg(feature = "daemon")]
async fn finish_deployment(g: &Global, cl: &Client, d: Value, wait: Option<&str>) -> Result<()> {
    let Some(wait) = wait else {
        show(g, &d, print_deployment);
        return Ok(());
    };
    let deadline = parse_duration_ms(wait)?;
    if !g.json {
        print_deployment(&d);
    }
    let id = str_of(&d, "/id")
        .ok_or_else(|| Error::unavailable("the deployment answer has no id"))?
        .to_string();
    let status = wait_deployment(cl, &id, deadline).await?;
    if g.json {
        print_json(&json!({ "deployment": d, "status": status }));
    } else if str_of(&status, "/state") == Some("ready") {
        println!("deployment {id}: ready");
    } else {
        for app in status["apps"].as_array().into_iter().flatten() {
            let name = col(app, "/app_id");
            match field(app, "/rollout") {
                Some(rollout) => println!("app {name}: {}", rollout_text(&name, rollout)),
                None => println!("app {name}: ready"),
            }
        }
    }
    Ok(())
}

/// After a deploy that changed nothing: how to get the newest image behind a tag. A deploy pins a
/// tag to the image behind it, so the same declaration means the same image.
#[cfg(feature = "daemon")]
fn print_unchanged_tags(resources: &Value) {
    for resource in resources.as_array().into_iter().flatten() {
        let image = str_of(resource, "/spec/image/ref|/spec/image").unwrap_or("@");
        if resource["kind"] == "app" && !image.contains('@') {
            let id = col(resource, "/spec/id");
            println!(
                "app {id} keeps the image it was deployed with. For the newest behind {image}: \
                 nca app redeploy {id}"
            );
        }
    }
}

#[cfg(feature = "daemon")]
pub async fn apps(g: &Global, a: LabelArgs) -> Result<()> {
    let cl = admin_client(g).await?;
    let q = label_query(&a.labels)?;
    let rows = list(&cl, &with_query("/v3/apps", &q)).await?;
    show_list(
        g,
        rows,
        &[
            ("ID", "/id"),
            ("IMAGE", "/image"),
            ("SCALE", "/scale"),
            ("ROUTES", "/routes"),
            ("VOLUMES", "/volumes"),
            ("GRANTS", "/connects_to"),
            ("LABELS", "/labels"),
        ],
        Some(app_row),
    );
    Ok(())
}

#[cfg(feature = "daemon")]
pub async fn app(g: &Global, c: AppCmd) -> Result<()> {
    let cl = admin_client(g).await?;
    match c {
        AppCmd::Get { id } => {
            // Include read metadata. A deploy file wraps specs in a resources array.
            show(g, &get(&cl, &app_path(&id)?).await?, kv);
        }
        AppCmd::Status { id } => {
            let v = get(&cl, &format!("{}/status", app_path(&id)?)).await?;
            show(g, &v, app_status_kv);
        }
        AppCmd::Pods { id } => {
            let rows = list(&cl, &format!("{}/pods", app_path(&id)?)).await?;
            show_list(
                g,
                rows,
                &[
                    ("ID", "/id"),
                    ("SLOT", "/slot"),
                    ("MACHINE", "/machine_id"),
                    ("STATE", "/state"),
                    ("READY", "/ready"),
                    ("GEN", "/generation"),
                    ("ADDRESSES", "/addresses"),
                    ("CPU", "/cpu_usage"),
                    ("MESSAGE", "/message"),
                ],
                None,
            );
        }
        AppCmd::Logs {
            id,
            follow,
            pod,
            tail,
            stream,
        } => {
            let mut q = Vec::new();
            if follow {
                q.push("follow=true".to_string());
            }
            if let Some(p) = &pod {
                q.push(format!("pod_id={}", encode(p)));
            }
            if let Some(n) = tail {
                q.push(format!("tail={n}"));
            }
            if let Some(s) = stream {
                let s = match s {
                    LogStreamArg::Stdout => "stdout",
                    LogStreamArg::Stderr => "stderr",
                    LogStreamArg::All => "all",
                };
                q.push(format!("stream={s}"));
            }
            let path = with_query(&format!("{}/logs", app_path(&id)?), &q);
            stream_logs(g, &cl, &path).await?;
        }
        AppCmd::Start { id } => {
            let path = format!("{}:start", app_path(&id)?);
            let v = write(&cl, "POST", &path, Some(&json!({})), &[]).await?;
            done(g, format!("app {id} started"), &v);
        }
        AppCmd::Stop { id } => {
            let path = format!("{}:stop", app_path(&id)?);
            let v = write(&cl, "POST", &path, Some(&json!({})), &[]).await?;
            done(
                g,
                format!("app {id} stopped (deploys keep it stopped until `nca app start`)"),
                &v,
            );
        }
        AppCmd::Restart { id } => {
            let path = format!("{}:restart", app_path(&id)?);
            let d = write(&cl, "POST", &path, Some(&json!({})), &[]).await?;
            show(g, &d, print_deployment);
        }
        AppCmd::Remove {
            id,
            if_version,
            disconnect,
        } => {
            let rev = if_version.map(|r| r.to_string());
            let mut path = app_path(&id)?;
            if disconnect {
                path.push_str("?disconnect=true");
            }
            let v = write(&cl, "DELETE", &path, None, &if_match(&rev)).await?;
            let msg = if v.get("removed") == Some(&json!(true)) {
                format!("app {id} removed (revision {})", col(&v, "/revision"))
            } else {
                format!("app {id} did not exist")
            };
            done(g, msg, &v);
        }
        AppCmd::History { id } => {
            let rows = list(&cl, &format!("{}/history", app_path(&id)?)).await?;
            show_list(
                g,
                rows,
                &[
                    ("REVISION", "/id"),
                    ("CREATED", "/created_at"),
                    ("IMAGE", "/spec/image"),
                    ("SCALE", "/scale"),
                ],
                Some(|r| {
                    let mut r = r.clone();
                    r["scale"] = json!(scale_text(r.pointer("/spec/scale")));
                    r
                }),
            );
        }
        AppCmd::Promote { id, to } => {
            let path = format!("{}:promote", app_path(&id)?);
            let body = to.map_or(json!({}), |to| json!({ "to": to }));
            let v = write(&cl, "POST", &path, Some(&body), &[]).await?;
            show(g, &v, |v| println!("app {id}: {}", rollout_text(&id, v)));
        }
        AppCmd::Rollback {
            id,
            revision,
            if_version,
        } => {
            let rev = if_version.map(|r| r.to_string());
            let path = format!("{}:rollback", app_path(&id)?);
            let body = revision.map_or(json!({}), |revision| json!({ "revision": revision }));
            let d = write(&cl, "POST", &path, Some(&body), &if_match(&rev)).await?;
            show(g, &d, print_deployment);
        }
        AppCmd::Redeploy {
            id,
            image,
            if_version,
        } => {
            let rev = if_version.map(|r| r.to_string());
            let path = format!("{}:redeploy", app_path(&id)?);
            let body = image.map_or(json!({}), |image| json!({ "image": image }));
            let d = write(&cl, "POST", &path, Some(&body), &if_match(&rev)).await?;
            show(g, &d, print_deployment);
        }
        AppCmd::SetMaxRuntime { id, duration } => {
            let value = if duration == "none" {
                Value::Null
            } else {
                json!(parse_duration_ms(&duration)?)
            };
            let path = format!("{}:set-max-runtime", app_path(&id)?);
            let msg = if value.is_null() {
                format!("app {id}: max runtime cleared")
            } else {
                format!("app {id}: max runtime {duration}")
            };
            let v = write(&cl, "POST", &path, Some(&json!({"max_runtime":value})), &[]).await?;
            done(g, msg, &v);
        }
        AppCmd::Sources { id } => {
            let rows = list(&cl, &format!("{}/sources", app_path(&id)?)).await?;
            show_list(
                g,
                rows,
                &[("KIND", "/kind"), ("ID", "/id"), ("PROTOCOL", "/protocol")],
                None,
            );
        }
    }
    Ok(())
}

// ───────────────────────────── jobs and runs ─────────────────────────────

#[cfg(feature = "daemon")]
fn job_path(id: &str) -> Result<String> {
    nonempty(id, "job id")?;
    Ok(format!("/v3/jobs/{}", encode(id)))
}

#[cfg(feature = "daemon")]
fn run_path(id: &str) -> Result<String> {
    nonempty(id, "run id")?;
    Ok(format!("/v3/runs/{}", encode(id)))
}

#[cfg(feature = "daemon")]
const RUN_COLS: &[(&str, &str)] = &[
    ("ID", "/id"),
    ("JOB", "/job_id"),
    ("STATE", "/state"),
    ("ATTEMPT", "/attempt"),
    ("CREATED", "/created_at"),
    ("FINISHED", "/finished_at"),
    ("EXIT", "/exit_code"),
    ("MESSAGE", "/message"),
];

#[cfg(feature = "daemon")]
pub async fn jobs(g: &Global) -> Result<()> {
    let cl = admin_client(g).await?;
    let rows = list(&cl, "/v3/jobs").await?;
    show_list(
        g,
        rows,
        &[
            ("ID", "/id"),
            ("SCHEDULE", "/schedule"),
            ("TIMEZONE", "/timezone"),
            ("EVENTS", "/on"),
            ("IMAGE", "/image"),
            ("RETRIES", "/retries"),
        ],
        Some(|r| {
            let mut r = r.clone();
            if r.get("schedule").is_none_or(Value::is_null) {
                r["schedule"] = json!("(manual)");
            }
            r
        }),
    );
    Ok(())
}

#[cfg(feature = "daemon")]
pub async fn job(g: &Global, c: JobCmd) -> Result<()> {
    let cl = admin_client(g).await?;
    match c {
        JobCmd::Get { id } => {
            show(g, &get(&cl, &job_path(&id)?).await?, kv);
        }
        JobCmd::Remove { id, if_version } => {
            let rev = if_version.map(|r| r.to_string());
            let v = write(&cl, "DELETE", &job_path(&id)?, None, &if_match(&rev)).await?;
            let msg = if v.get("removed") == Some(&json!(true)) {
                format!("job {id} removed")
            } else {
                format!("job {id} did not exist")
            };
            done(g, msg, &v);
        }
        JobCmd::Pause { id } => {
            let path = format!("{}:pause", job_path(&id)?);
            let v = write(&cl, "POST", &path, Some(&json!({})), &[]).await?;
            done(g, format!("job {id} paused"), &v);
        }
        JobCmd::Resume { id } => {
            let path = format!("{}:resume", job_path(&id)?);
            let v = write(&cl, "POST", &path, Some(&json!({})), &[]).await?;
            done(g, format!("job {id} resumed at its next occurrence"), &v);
        }
        JobCmd::Trigger { id } => {
            let path = format!("{}/runs", job_path(&id)?);
            let v = write(&cl, "POST", &path, Some(&json!({})), &[]).await?;
            done(
                g,
                format!("run {} of job {id}: {}", col(&v, "/id"), col(&v, "/state")),
                &v,
            );
        }
        JobCmd::Runs { id, state, limit } => {
            let mut q = Vec::new();
            if let Some(i) = &id {
                nonempty(i, "job id")?;
                q.push(format!("job_id={}", encode(i)));
            }
            if let Some(s) = &state {
                q.push(format!("state={}", encode(s)));
            }
            let (rows, next) = list_n(&cl, "GET", &with_query("/v3/runs", &q), None, limit).await?;
            show_page(g, rows, next, RUN_COLS, None);
        }
        JobCmd::Run(RunCmd::Get { run }) => {
            let v = get(&cl, &run_path(&run)?).await?;
            show(g, &v, kv);
        }
        JobCmd::Run(RunCmd::Cancel { run }) => {
            let path = format!("{}:cancel", run_path(&run)?);
            let v = write(&cl, "POST", &path, Some(&json!({})), &[]).await?;
            done(g, format!("run {run}: {}", col(&v, "/state")), &v);
        }
        JobCmd::Run(RunCmd::Logs {
            run,
            follow,
            tail,
            attempt,
        }) => {
            let mut q = Vec::new();
            if let Some(attempt) = attempt {
                q.push(format!("attempt={attempt}"));
            }
            if follow {
                q.push("follow=true".to_string());
            }
            if let Some(n) = tail {
                q.push(format!("tail={n}"));
            }
            let path = with_query(&format!("{}/logs", run_path(&run)?), &q);
            stream_logs(g, &cl, &path).await?;
        }
    }
    Ok(())
}

// ───────────────────────────── tokens and secrets ─────────────────────────────

pub async fn token(g: &Global, c: TokenCmd) -> Result<()> {
    let cl = admin_client(g).await?;
    match c {
        TokenCmd::Create {
            scope,
            expires_in,
            workloads,
            labels,
            secrets,
            connects_to,
        } => {
            let expires_in = expires_in.as_deref().map(parse_duration_ms).transpose()?;
            let mut body =
                json!({"scope":scope.as_str(),"expires_in":expires_in,"workloads":workloads});
            if scope == TokenScope::Sandbox {
                let parsed = parse_labels(&labels)?;
                if parsed.is_empty() || parsed.len() != labels.len() {
                    return Err(Error::invalid(
                        "give at least one --label team=ml and use each label key once",
                    ));
                }
                body["labels"] = Value::Object(parsed);
                body["secrets"] = json!(secrets);
                body["connects_to"] = json!(connects_to);
            } else if !labels.is_empty() || !secrets.is_empty() || !connects_to.is_empty() {
                return Err(Error::invalid(
                    "--label, --secret and --connects-to require --scope sandbox",
                ));
            }
            let token = issue_token(&cl, "/v3/tokens", &body).await?;
            print_token(g, &token, None)?;
        }
        TokenCmd::List => {
            let rows = list(&cl, "/v3/tokens").await?;
            show_list(
                g,
                rows,
                &[
                    ("ID", "/id"),
                    ("SCOPE", "/scope"),
                    ("EXPIRES", "/expires_at"),
                    ("USES_LEFT", "/uses_left"),
                ],
                None,
            );
        }
        TokenCmd::Revoke { id } => {
            nonempty(&id, "token id")?;
            let path = format!("/v3/tokens/{}", encode(&id));
            let v = write(&cl, "DELETE", &path, None, &[]).await?;
            let msg = if v.get("revoked") == Some(&json!(false)) {
                format!("token {id} was not active")
            } else {
                format!("token {id} revoked")
            };
            done(g, msg, &v);
        }
    }
    Ok(())
}

#[cfg(feature = "daemon")]
pub async fn link(g: &Global, c: LinkCmd) -> Result<()> {
    let cl = admin_client(g).await?;
    match c {
        LinkCmd::List => {
            let rows = list(&cl, "/v3/links").await?;
            let failing: Vec<String> = rows
                .iter()
                .filter_map(|l| Some(format!("{}: {}", col(l, "/id"), str_of(l, "/reason")?)))
                .collect();
            show_list(
                g,
                rows,
                &[
                    ("ID", "/id"),
                    ("URL", "/url"),
                    ("SCOPE", "/scope"),
                    ("STATE", "/state"),
                    ("LAST ANSWER", "/last_answer_at"),
                ],
                None,
            );
            // Whole, below the table: a reason is a sentence.
            if !g.json {
                for line in failing {
                    println!("{line}");
                }
            }
        }
        LinkCmd::Remove { id } => {
            nonempty(&id, "link id")?;
            let path = format!("/v3/links/{}", encode(&id));
            let v = write(&cl, "DELETE", &path, None, &[]).await?;
            let msg = if v.get("removed") == Some(&json!(false)) {
                format!("there is no link {id}")
            } else {
                format!("link {id} removed")
            };
            done(g, msg, &v);
        }
    }
    Ok(())
}

#[cfg(feature = "daemon")]
fn secret_path(name: &str) -> Result<String> {
    nonempty(name, "secret name")?;
    Ok(format!("/v3/secrets/{}", encode(name)))
}

#[cfg(feature = "daemon")]
const SECRET_COLS: &[(&str, &str)] = &[
    ("NAME", "/name"),
    ("VERSION", "/version"),
    ("UPDATED", "/updated_at"),
];

#[cfg(feature = "daemon")]
pub async fn secret(g: &Global, c: SecretCmd) -> Result<()> {
    let cl = admin_client(g).await?;
    let need_stdin = |flag: bool| {
        if flag {
            Ok(())
        } else {
            Err(Error::invalid(
                "pass --value-stdin and the value on stdin (secret values never go on the command line)",
            ))
        }
    };
    match c {
        SecretCmd::Set { name, value_stdin } => {
            need_stdin(value_stdin)?;
            let path = secret_path(&name)?;
            let value = read_stdin("secret value")?;
            let v = write(&cl, "PUT", &path, Some(&json!({ "value": value })), &[]).await?;
            done(
                g,
                format!("secret {name}: version {}", col(&v, "/version")),
                &v,
            );
            for app in v["old_value_in"].as_array().into_iter().flatten() {
                let app = app.as_str().unwrap_or_default();
                if !g.json {
                    eprintln!(
                        "warning: the version before of app {app:?} goes on with the old value \
                         until its rollout is over; `nca app rollback {app}` brings it back with \
                         the new one"
                    );
                }
            }
        }
        SecretCmd::List => {
            let rows = list(&cl, "/v3/secrets").await?;
            show_list(g, rows, SECRET_COLS, None);
        }
        SecretCmd::Get { name } => {
            let v = get(&cl, &secret_path(&name)?).await?;
            show(g, &v, kv);
        }
        SecretCmd::Remove { name } => {
            let v = write(&cl, "DELETE", &secret_path(&name)?, None, &[]).await?;
            let msg = if v.get("removed") == Some(&json!(false)) {
                format!("secret {name} did not exist")
            } else {
                format!("secret {name} removed")
            };
            done(g, msg, &v);
        }
    }
    Ok(())
}

/// Submit the same mixed batch as the SDK. Review and apply must use the same file.
#[cfg(feature = "daemon")]
pub async fn deploy(g: &Global, args: DeployArgs) -> Result<()> {
    if let Some(wait) = &args.wait {
        parse_duration_ms(wait)?;
    }
    let mut body = read_spec(&args.file).map_err(crate::state::batch::in_body)?;
    if body.get("resources").is_none_or(|v| !v.is_array()) || body.as_object().unwrap().len() != 1 {
        return Err(Error::invalid(
            "expected a JSON object with a resources array of {kind, spec} entries",
        ));
    }
    body["dry_run"] = json!(args.dry_run);
    body["refresh_images"] = json!(args.refresh_images);
    body["review_token"] = json!(args.review_token);
    body["adopt"] = json!(args.adopt);
    let cl = admin_client(g).await?;
    let reply = write(&cl, "POST", "/v3/deploy", Some(&body), &[]).await?;
    let unchanged = reply["changes"].as_array().is_some_and(Vec::is_empty);
    if args.dry_run {
        show(g, &reply, print_review);
    } else {
        finish_deployment(g, &cl, reply, args.wait.as_deref()).await?;
    }
    if unchanged && !args.refresh_images && !g.json {
        print_unchanged_tags(&body["resources"]);
    }
    Ok(())
}

// ───────────────────────────── volumes ─────────────────────────────

#[cfg(feature = "daemon")]
pub async fn volumes(g: &Global, a: VolumesArgs) -> Result<()> {
    let cl = admin_client(g).await?;
    let mut q = Vec::new();
    if let Some(app) = &a.app {
        q.push(format!("app_id={}", encode(app)));
    }
    if let Some(state) = a.state {
        q.push(format!("state={}", encode(&state)));
    }
    let rows = list(&cl, &with_query("/v3/volumes", &q)).await?;
    show_list(
        g,
        rows,
        &[
            ("ID", "/volume_id"),
            ("APP", "/app_id"),
            ("NAME", "/name"),
            ("SLOT", "/slot"),
            ("STATE", "/state"),
            ("BACKING", "/backing"),
            ("SIZE", "/size_bytes"),
        ],
        None,
    );
    Ok(())
}

#[cfg(feature = "daemon")]
pub async fn volume(g: &Global, c: VolumeCmd) -> Result<()> {
    let cl = admin_client(g).await?;
    let (id, remove) = match c {
        VolumeCmd::Get { id } => (id, false),
        VolumeCmd::Remove { id } => (id, true),
    };
    nonempty(&id, "volume id")?;
    let path = format!("/v3/volumes/{}", encode(&id));
    if remove {
        let v = write(&cl, "DELETE", &path, None, &[]).await?;
        done(g, format!("volume {id}: {}", col(&v, "/state")), &v);
    } else {
        show(g, &get(&cl, &path).await?, kv);
    }
    Ok(())
}

#[cfg(feature = "daemon")]
pub async fn machine_scale(g: &Global, c: MachineScaleCmd) -> Result<()> {
    let cl = admin_client(g).await?;
    match c {
        MachineScaleCmd::Get => show(g, &get(&cl, "/v3/machine-scale").await?, kv),
        MachineScaleCmd::Remove { if_version } => {
            let rev = if_version.map(|r| r.to_string());
            let v = write(&cl, "DELETE", "/v3/machine-scale", None, &if_match(&rev)).await?;
            let msg = if v.get("removed") == Some(&json!(true)) {
                "machine scale removed".to_string()
            } else {
                "no machine scale was deployed".to_string()
            };
            done(g, msg, &v);
        }
    }
    Ok(())
}

/// `nca update` and `nca update status` (1.2.4): both print the status.
#[cfg(feature = "daemon")]
pub async fn update(g: &Global, c: Option<UpdateCmd>) -> Result<()> {
    let cl = admin_client(g).await?;
    let v = match c {
        Some(UpdateCmd::Status) => get(&cl, "/v3/update").await?,
        None => write(&cl, "POST", "/v3/update:start", Some(&json!({})), &[]).await?,
    };
    show(g, &v, update_status);
    Ok(())
}

#[cfg(feature = "daemon")]
fn update_status(v: &Value) {
    let text = |p: &str| field(v, p).map_or("-".to_string(), |x| short(x, usize::MAX));
    let time = |p: &str| {
        let ms = field(v, p).and_then(Value::as_i64);
        ms.map_or("-".to_string(), fmt_time)
    };
    let mut rows = vec![
        ("version", text("/version")),
        ("target", text("/target")),
        ("state", text("/state")),
        ("automatic", text("/automatic")),
        ("source", text("/source")),
        ("last check", time("/last_check/at")),
        ("next check", time("/next_check")),
    ];
    if field(v, "/last_check/message").is_some() {
        rows.insert(6, ("result", text("/last_check/message")));
    }
    if field(v, "/reason").is_some() {
        rows.insert(3, ("reason", text("/reason")));
    }
    for (key, value) in rows {
        println!("{key:<10}  {value}");
    }
    println!();
    let machines = v.get("machines").and_then(Value::as_array);
    table(
        machines.map_or(&[], Vec::as_slice),
        &[
            ("MACHINE", "/machine_id"),
            ("ROLE", "/role"),
            ("VERSION", "/version"),
            ("STATE", "/state"),
        ],
    );
    for m in machines.into_iter().flatten() {
        if let Some(reason) = str_of(m, "/reason") {
            println!("{}: {reason}", col(m, "/machine_id"));
        }
    }
}

/// `nca update-guard` (1.2.4): run by the unit `nca-update-guard` only.
#[cfg(feature = "daemon")]
pub fn update_guard(data_dir: &Path) -> Result<()> {
    init_tracing();
    crate::update::machine::guard(data_dir)
}

/// `nca usage status` and `nca usage test` (1.2.3).
#[cfg(feature = "daemon")]
pub async fn usage(g: &Global, c: UsageCmd) -> Result<()> {
    let cl = admin_client(g).await?;
    match c {
        UsageCmd::Status => show(g, &get(&cl, "/v3/usage-webhook").await?, kv),
        UsageCmd::Test => {
            let v = write(&cl, "POST", "/v3/usage-webhook:test", Some(&json!({})), &[]).await?;
            let outcome = if v.get("ok") == Some(&json!(true)) {
                "delivered"
            } else {
                "failed"
            };
            done(
                g,
                format!(
                    "usage webhook test {outcome} ({})",
                    str_of(&v, "/message").unwrap_or("-")
                ),
                &v,
            );
        }
    }
    Ok(())
}

#[cfg(test)]
#[cfg(feature = "daemon")]
mod tests {
    use super::*;

    #[test]
    fn a_limit_ends_the_list_with_the_api_token() {
        let t = || Some("t".to_string());
        // Without a limit: every page.
        assert_eq!(after_page(100, None, t()), Ok(Page::Next("t".into())));
        assert_eq!(after_page(100, None, None), Ok(Page::End(None)));
        // Under the limit: on while there is a next page.
        assert_eq!(after_page(2, Some(3), t()), Ok(Page::Next("t".into())));
        assert_eq!(after_page(2, Some(3), None), Ok(Page::End(None)));
        // At the limit: the API's token when more items exist, none when nothing is left.
        assert_eq!(after_page(3, Some(3), t()), Ok(Page::End(t())));
        assert_eq!(after_page(3, Some(3), None), Ok(Page::End(None)));
        // Past it: no token resumes right after a cut.
        assert!(after_page(4, Some(3), t()).is_err());
    }
}
