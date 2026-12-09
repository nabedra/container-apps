//! Owner: F. Plan: CLI reference, Contracts ("The CLI and the SDK are two clients of this one
//! API").
//!
//! One function per command (or per command group, taking its subcommand). `main.rs` parses
//! [`args::Cli`] and calls these. Output: human tables by default, JSON with `--json`.
//! Exit code 0 on success, 1 on any error, printed as `error: <code>: <message>`.
//!
//! Every command is a thin call to the admin API. Responses are handled as JSON values, so
//! the CLI prints what the server sends; tables pick known fields and show `-` for the rest.
//! Every write carries a fresh `Idempotency-Key`.
//!
//! Socket-only routes (served by the admin router on `/run/nca/nca.sock` only, not part of
//! the plan's HTTP list, agreed in F2's report): `POST /v1/local/init`,
//! `POST /v1/local/join`, and the daemon-scope webhooks under `/v1/local/webhooks`.
//! `nca cluster backup` reads `GET /v1/backup` (octet stream).

pub mod args;

use crate::api::client::{self, Client, Context, Contexts, encode, with_query};
use crate::types::LogStream;
use crate::{Error, Result};
use args::*;
use futures_util::StreamExt;
use serde_json::{Value, json};
use std::io::{Read, Write};
use std::path::{Path, PathBuf};

/// Global flags every command receives.
#[derive(Clone, Debug)]
pub struct Global {
    pub json: bool,
    pub context: Option<String>,
}

/// Name of the reserved context that means the local Unix socket.
pub const LOCAL_CONTEXT: &str = "local";
/// Largest value accepted on stdin (tokens, secrets).
const MAX_STDIN: u64 = 1024 * 1024;

// ───────────────────────────── clients ─────────────────────────────

fn local_client() -> Client {
    Client::local(PathBuf::from(client::LOCAL_SOCKET))
}

/// `--context NAME`, else the current context, else the local socket.
async fn admin_client(g: &Global) -> Result<Client> {
    let wanted = match &g.context {
        Some(name) => Some(name.clone()),
        // No HOME (a bare service environment): no contexts, so the local socket. A
        // contexts file that exists but does not parse is still an error.
        None if Contexts::path().is_err() => None,
        None => Contexts::load()?.current,
    };
    match wanted {
        None => Ok(local_client()),
        Some(name) if name == LOCAL_CONTEXT => Ok(local_client()),
        Some(name) => {
            let all = Contexts::load()?;
            let ctx = all
                .contexts
                .get(&name)
                .ok_or_else(|| Error::not_found(format!("no context named {name:?}")))?;
            Client::from_context(ctx).await
        }
    }
}

fn idem_key() -> String {
    uuid::Uuid::new_v4().to_string()
}

async fn get(c: &Client, path: &str) -> Result<Value> {
    c.request("GET", path, None, &[]).await
}

/// After `nca init` / `nca join` the daemon restarts its node enrolled (same process):
/// waits up to 60 s until the local socket answers as enrolled and, with `cluster`, until
/// the cluster status is served, so the next command does not race the restart.
async fn wait_enrolled(cluster: bool) {
    let c = local_client();
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(60);
    while std::time::Instant::now() < deadline {
        let local_ok = matches!(
            get(&c, "/v1/local/status").await,
            Ok(v) if v.get("initialised").and_then(Value::as_bool) == Some(true)
        );
        if local_ok && (!cluster || get(&c, "/v1/status").await.is_ok()) {
            return;
        }
        tokio::time::sleep(std::time::Duration::from_millis(250)).await;
    }
    eprintln!("warning: the daemon did not report itself enrolled within 60 s");
}

/// A write with a fresh `Idempotency-Key` plus `extra` headers.
async fn write(
    c: &Client,
    method: &str,
    path: &str,
    body: Option<&Value>,
    extra: &[(&str, &str)],
) -> Result<Value> {
    let key = idem_key();
    let mut headers: Vec<(&str, &str)> = vec![("Idempotency-Key", key.as_str())];
    headers.extend_from_slice(extra);
    c.request(method, path, body, &headers).await
}

/// Every item of a list. Accepts a `Page` (following `next_page_token`) or a bare array.
async fn list(c: &Client, path: &str) -> Result<Vec<Value>> {
    let mut out = Vec::new();
    let mut token: Option<String> = None;
    loop {
        let q: Vec<String> = token
            .iter()
            .map(|t| format!("page_token={}", encode(t)))
            .collect();
        let v = get(c, &with_query(path, &q)).await?;
        match v {
            Value::Array(items) => {
                out.extend(items);
                return Ok(out);
            }
            Value::Object(mut m) => {
                if let Some(Value::Array(items)) = m.remove("items") {
                    out.extend(items);
                }
                match m.remove("next_page_token") {
                    Some(Value::String(next)) if !next.is_empty() => {
                        if token.as_deref() == Some(next.as_str()) {
                            return Err(Error::unavailable(format!(
                                "GET {path}: the server repeated a page token"
                            )));
                        }
                        token = Some(next);
                    }
                    _ => return Ok(out),
                }
            }
            Value::Null => return Ok(out),
            other => {
                return Err(Error::unavailable(format!(
                    "GET {path}: expected a list, got {}",
                    short(&other, 80)
                )));
            }
        }
    }
}

/// Names of every app (for commands that span apps).
async fn app_names(c: &Client) -> Result<Vec<String>> {
    Ok(list(c, "/v1/apps")
        .await?
        .iter()
        .filter_map(|a| a.get("name").and_then(Value::as_str).map(str::to_string))
        .collect())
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

/// Looks up the first pointer that exists (`/a/b`), for servers that name a field either way.
fn field<'a>(v: &'a Value, pointers: &str) -> Option<&'a Value> {
    pointers
        .split('|')
        .find_map(|p| v.pointer(p).filter(|x| !x.is_null()))
}

fn col(v: &Value, pointers: &str) -> String {
    match field(v, pointers) {
        None => "-".into(),
        Some(x) => {
            if pointers.contains("_at") || pointers.ends_with("/ts") {
                if let Some(ms) = x.as_i64() {
                    return fmt_time(ms);
                }
            }
            short(x, 60)
        }
    }
}

fn fmt_time(ms: i64) -> String {
    chrono::DateTime::from_timestamp_millis(ms)
        .map(|t| t.to_rfc3339_opts(chrono::SecondsFormat::Secs, true))
        .unwrap_or_else(|| ms.to_string())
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
            if i + 1 == vals.len() {
                s.push_str(v);
            } else {
                s.push_str(v);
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

/// Key: value lines for one object; nested values compact.
fn kv(v: &Value) {
    match v {
        Value::Object(m) => {
            let w = m.keys().map(|k| k.len()).max().unwrap_or(0);
            for (k, x) in m {
                let val = if k.ends_with("_at") || k == "ts" || k == "last_seen" {
                    x.as_i64().map(fmt_time).unwrap_or_else(|| short(x, 200))
                } else {
                    short(x, 200)
                };
                println!("{k:<w$}  {val}");
            }
        }
        other => println!("{}", short(other, 10_000)),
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

fn show_list(g: &Global, rows: Vec<Value>, cols: &[(&str, &str)]) {
    if g.json {
        // The API's list shape, with every page gathered.
        print_json(&json!({ "items": rows, "next_page_token": null }));
    } else {
        table(&rows, cols);
    }
}

/// A one-line result, or `{"ok": true, ...}` with `--json`.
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

fn revision_of(v: &Value) -> Option<u64> {
    field(v, "/revision|/id|/response/revision").and_then(Value::as_u64)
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

fn read_json_file(path: &Path) -> Result<Value> {
    let bytes =
        std::fs::read(path).map_err(|e| Error::invalid(format!("{}: {e}", path.display())))?;
    let v: Value = serde_json::from_slice(&bytes)
        .map_err(|e| Error::invalid(format!("{}: {e}", path.display())))?;
    if !v.is_object() {
        return Err(Error::invalid(format!(
            "{}: expected a JSON object",
            path.display()
        )));
    }
    Ok(v)
}

fn nonempty(s: &str, what: &str) -> Result<()> {
    if s.is_empty() {
        Err(Error::invalid(format!("empty {what}")))
    } else {
        Ok(())
    }
}

/// `APP/POD`.
fn pod_ref(s: &str) -> Result<(String, String)> {
    match s.split('/').collect::<Vec<_>>().as_slice() {
        [app, pod] if !app.is_empty() && !pod.is_empty() => Ok((app.to_string(), pod.to_string())),
        _ => Err(Error::invalid(format!("expected APP/POD, got {s:?}"))),
    }
}

/// `APP/POD/N` (also `APP/POD-N` is not accepted: ordinals are explicit).
fn instance_ref(s: &str) -> Result<(String, String, u32)> {
    match s.split('/').collect::<Vec<_>>().as_slice() {
        [app, pod, n] if !app.is_empty() && !pod.is_empty() => {
            let n = n
                .parse()
                .map_err(|_| Error::invalid(format!("expected APP/POD/N, got {s:?}")))?;
            Ok((app.to_string(), pod.to_string(), n))
        }
        _ => Err(Error::invalid(format!("expected APP/POD/N, got {s:?}"))),
    }
}

fn pod_path(app: &str, pod: &str) -> String {
    format!("/v1/apps/{}/pods/{}", encode(app), encode(pod))
}

fn instance_path(app: &str, pod: &str, n: u32) -> String {
    format!("{}/instances/{n}", pod_path(app, pod))
}

// ───────────────────────────── daemon (local socket) ─────────────────────────────

pub async fn install(g: &Global) -> Result<()> {
    crate::install::install_async().await?;
    // The unit is started; wait (bounded) for the daemon to open its socket.
    let sock = PathBuf::from(client::LOCAL_SOCKET);
    let deadline = tokio::time::Instant::now() + std::time::Duration::from_secs(20);
    loop {
        if tokio::net::UnixStream::connect(&sock).await.is_ok() {
            break;
        }
        if tokio::time::Instant::now() >= deadline {
            return Err(Error::unavailable(format!(
                "the unit is installed but the daemon has not opened {} after 20s (state: {}); see `nca logs`",
                sock.display(),
                crate::install::unit_state()
            )));
        }
        tokio::time::sleep(std::time::Duration::from_millis(250)).await;
    }
    let v = json!({ "unit": crate::install::UNIT_PATH, "state": crate::install::unit_state() });
    done(
        g,
        "installed: nca.service is enabled and running (uninitialised until `nca init` or `nca join`)"
            .into(),
        &v,
    );
    Ok(())
}

pub async fn uninstall(g: &Global, purge: bool) -> Result<()> {
    crate::install::uninstall(purge)?;
    let msg = if purge {
        "uninstalled: unit removed, /etc/nca and /var/lib/nca deleted (containers untouched)"
    } else {
        "uninstalled: unit removed; /etc/nca and /var/lib/nca kept (use --purge to delete)"
    };
    done(g, msg.into(), &json!({ "purged": purge }));
    Ok(())
}

pub async fn status(g: &Global) -> Result<()> {
    let sock = PathBuf::from(client::LOCAL_SOCKET);
    let unit = crate::install::unit_state();
    if tokio::net::UnixStream::connect(&sock).await.is_err() {
        return Err(Error::unavailable(format!(
            "the daemon is not running (unit: {unit}); start it with `nca start`"
        )));
    }
    let c = local_client();
    // FT-036: the machine's own view (role, last known leader, cached view age) comes from
    // the local daemon alone; the cluster status is bounded so `nca status` answers within
    // 2 s while the quorum is lost.
    let local = get(&c, "/v1/local/status").await.ok();
    let cluster = match tokio::time::timeout(
        std::time::Duration::from_millis(1500),
        get(&c, "/v1/status"),
    )
    .await
    {
        Ok(result) => result,
        Err(_) => Err(Error::unavailable(
            "the cluster status did not answer within 1.5 s",
        )),
    };
    if !g.json {
        println!("daemon   running (unit: {unit})");
        if let Some(l) = &local {
            let field = |k: &str| l.get(k).filter(|v| !v.is_null()).map(|v| v.to_string());
            println!(
                "role     {}",
                l.get("role").and_then(Value::as_str).unwrap_or("-")
            );
            println!(
                "leader   {}",
                field("leader")
                    .or_else(|| field("leader_addr"))
                    .unwrap_or_else(|| "-".into())
            );
            println!(
                "view age {}",
                field("view_age_ms").map_or_else(|| "-".into(), |ms| format!("{ms} ms"))
            );
        }
    }
    match cluster {
        Ok(v) => {
            if g.json {
                print_json(
                    &json!({ "daemon": "running", "unit": unit, "local": local, "cluster": v }),
                );
            } else {
                kv(&v);
            }
        }
        Err(e) => {
            if g.json {
                print_json(
                    &json!({ "daemon": "running", "unit": unit, "local": local, "cluster": null,
                    "error": { "code": e.code, "message": e.message } }),
                );
            } else {
                println!("cluster  {e}");
            }
        }
    }
    Ok(())
}

fn systemctl_action(g: &Global, action: &str) -> Result<()> {
    let out = std::process::Command::new("systemctl")
        .args([action, crate::install::UNIT_NAME])
        .output()
        .map_err(|e| Error::unavailable(format!("systemctl: {e}")))?;
    if !out.status.success() {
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

pub async fn start(g: &Global) -> Result<()> {
    systemctl_action(g, "start")
}
pub async fn stop(g: &Global) -> Result<()> {
    systemctl_action(g, "stop")
}
pub async fn restart(g: &Global) -> Result<()> {
    systemctl_action(g, "restart")
}

/// `journalctl -u nca`; exits with journalctl's status.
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
        format!("nca {}", crate::VERSION),
        &json!({ "version": crate::VERSION }),
    );
    Ok(())
}

/// The daemon itself: loads the config, builds `Docker`, `LinuxNet`, `Caddy`, runs
/// `Node::start` until SIGTERM, then `Node::shutdown`.
pub async fn daemon(_g: &Global, config: Option<std::path::PathBuf>) -> Result<()> {
    use std::sync::Arc;
    init_tracing();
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
    let rt: Arc<dyn crate::ContainerRuntime> =
        Arc::new(crate::docker::Docker::new(cfg.docker_socket.clone()));
    let net: Arc<dyn crate::HostNet> = Arc::new(crate::net::LinuxNet::new(shared.clone()));
    let proxy: Arc<dyn crate::Proxy> = Arc::new(crate::proxy::Caddy {
        cfg: shared,
        runtime: rt.clone(),
    });
    use tokio::signal::unix::{SignalKind, signal};
    let mut term = signal(SignalKind::terminate())?;
    let mut int = signal(SignalKind::interrupt())?;
    tracing::info!(version = crate::VERSION, "nca daemon starting");
    let mut node = crate::Node::start(cfg.clone(), rt.clone(), net.clone(), proxy.clone()).await?;
    tracing::info!("nca daemon started");
    loop {
        let next = tokio::select! {
            _ = term.recv() => None,
            _ = int.recv() => None,
            l = node.wait_lifecycle() => Some(l),
        };
        match next {
            None => break,
            Some(crate::Lifecycle::Enrolled) => {
                // `nca init` / `nca join` completed: come up enrolled in the same process.
                tracing::info!("enrolled; restarting the node");
                node.shutdown().await;
                node =
                    crate::Node::start(cfg.clone(), rt.clone(), net.clone(), proxy.clone()).await?;
                tracing::info!("nca daemon started (enrolled)");
            }
            Some(crate::Lifecycle::Gone) => {
                // The node already stopped its tasks; stay idle (systemd would otherwise
                // restart into the same fence) until stopped or reinstalled.
                node.shutdown().await;
                tokio::select! {
                    _ = term.recv() => {}
                    _ = int.recv() => {}
                }
                return Ok(());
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

/// Logs to stderr (journald). Level from `NCA_LOG` (`error`..`trace`), default `info`.
fn init_tracing() {
    let level = std::env::var("NCA_LOG")
        .ok()
        .and_then(|s| s.parse::<tracing::Level>().ok())
        .unwrap_or(tracing::Level::INFO);
    let _ = tracing_subscriber::fmt()
        .with_max_level(level)
        .with_writer(std::io::stderr)
        .try_init();
}

pub async fn init(g: &Global, a: InitArgs) -> Result<()> {
    nonempty(&a.name, "--name")?;
    let pod_cidr: crate::types::Ipv4Net = a
        .pod_cidr
        .parse()
        .map_err(|_| Error::invalid(format!("bad --pod-cidr {:?}", a.pod_cidr)))?;
    if a.machine_prefix <= pod_cidr.prefix_len() || a.machine_prefix > 30 {
        return Err(Error::invalid(format!(
            "--machine-prefix must be longer than the pod CIDR's /{} and at most 30",
            pod_cidr.prefix_len()
        )));
    }
    let restore = match a.restore {
        Some(p) => Some(
            std::fs::canonicalize(&p)
                .map_err(|e| Error::invalid(format!("{}: {e}", p.display())))?,
        ),
        None => None,
    };
    let restore_authority = match (a.restore_authority, a.restore_authority_sha256) {
        (Some(file), Some(sha256)) => Some(crate::cluster::RestoreAuthorityInput {
            file: std::fs::canonicalize(&file)
                .map_err(|e| Error::invalid(format!("{}: {e}", file.display())))?,
            sha256,
        }),
        (None, None) if restore.is_none() => None,
        _ => {
            return Err(Error::invalid(
                "restore requires --restore-authority and --restore-authority-sha256",
            ));
        }
    };
    let opts = crate::cluster::InitOptions {
        name: a.name,
        advertise: a.advertise,
        pod_cidr,
        machine_prefix: a.machine_prefix,
        restore,
        restore_authority,
        admin_sans: Vec::new(),
        reserve: Default::default(),
    };
    let body = serde_json::to_value(&opts)?;
    let v = write(&local_client(), "POST", "/v1/local/init", Some(&body), &[]).await?;
    wait_enrolled(true).await;
    if g.json {
        print_json(&v);
        return Ok(());
    }
    println!("initialised cluster {}", col(&v, "/cluster_id"));
    println!("machine         {}", col(&v, "/machine"));
    println!("ca fingerprint  {}", col(&v, "/ca_fingerprint"));
    if let Some(t) = field(&v, "/admin_token").and_then(Value::as_str) {
        println!("admin token     {t}");
        eprintln!(
            "The admin token is shown once. Store it now (for example with `nca context add`)."
        );
    }
    Ok(())
}

pub async fn join(g: &Global, a: JoinArgs) -> Result<()> {
    if !a.token_stdin {
        return Err(Error::invalid(
            "pass --token-stdin and the join token on stdin (tokens never go on the command line)",
        ));
    }
    let token = read_stdin("join token")?.trim().to_string();
    let opts = crate::cluster::JoinOptions {
        peer: a.peer,
        token,
        cell: a.cell,
        ingress: a.ingress,
        advertise: a.advertise,
        admin_sans: Vec::new(),
        reserve: Default::default(),
    };
    let body = serde_json::to_value(&opts)?;
    let v = write(&local_client(), "POST", "/v1/local/join", Some(&body), &[]).await?;
    wait_enrolled(false).await;
    let id = match &v {
        Value::String(s) => s.clone(),
        other => col(other, "/machine|/id"),
    };
    done(g, format!("joined as machine {id}"), &v);
    Ok(())
}

// ───────────────────────────── contexts ─────────────────────────────

pub async fn context(g: &Global, c: ContextCmd) -> Result<()> {
    match c {
        ContextCmd::Add {
            name,
            endpoint,
            token_stdin,
            ca,
        } => {
            nonempty(&name, "context name")?;
            if name == LOCAL_CONTEXT {
                return Err(Error::invalid(
                    "\"local\" is reserved for the local daemon socket",
                ));
            }
            client::split_endpoint(&endpoint)?;
            let token = if token_stdin {
                Some(read_stdin("token")?.trim().to_string())
            } else {
                None
            };
            let ca_pem = match ca {
                Some(p) => {
                    let pem = std::fs::read_to_string(&p)
                        .map_err(|e| Error::invalid(format!("{}: {e}", p.display())))?;
                    client::pinned_tls(pem.as_bytes())?;
                    Some(pem)
                }
                None => None,
            };
            let mut all = Contexts::load()?;
            all.contexts.insert(
                name.clone(),
                Context {
                    endpoint: endpoint.clone(),
                    token,
                    ca_pem,
                },
            );
            if all.current.is_none() {
                all.current = Some(name.clone());
            }
            all.save()?;
            done(
                g,
                format!("context {name} added ({endpoint})"),
                &json!({ "name": name, "endpoint": endpoint }),
            );
        }
        ContextCmd::Use { name } => {
            let mut all = Contexts::load()?;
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
            let mut rows = vec![json!({
                "name": LOCAL_CONTEXT, "endpoint": client::LOCAL_SOCKET,
                "current": current == LOCAL_CONTEXT, "token": false, "ca": false,
            })];
            for (n, c) in &all.contexts {
                // Never the token itself.
                rows.push(json!({
                    "name": n, "endpoint": c.endpoint, "current": *n == current,
                    "token": c.token.is_some(), "ca": c.ca_pem.is_some(),
                }));
            }
            show_list(
                g,
                rows,
                &[
                    ("CURRENT", "/current"),
                    ("NAME", "/name"),
                    ("ENDPOINT", "/endpoint"),
                    ("TOKEN", "/token"),
                    ("CA", "/ca"),
                ],
            );
        }
    }
    Ok(())
}

// ───────────────────────────── cluster ─────────────────────────────

pub async fn cluster(g: &Global, c: ClusterCmd) -> Result<()> {
    let cl = admin_client(g).await?;
    match c {
        ClusterCmd::Status => {
            let v = get(&cl, "/v1/status").await?;
            show(g, &v, kv);
        }
        ClusterCmd::Resources => {
            let v = get(&cl, "/v1/resources").await?;
            show(g, &v, |v| {
                let rows: Vec<Value> = ["capacity", "allocatable", "allocated", "available"]
                    .iter()
                    .map(|k| {
                        let mut r = v.get(*k).cloned().unwrap_or(Value::Null);
                        if let Some(m) = r.as_object_mut() {
                            m.insert("_".into(), json!(k));
                        }
                        r
                    })
                    .collect();
                table(
                    &rows,
                    &[
                        ("", "/_"),
                        ("CPU_MILLI", "/cpu_milli"),
                        ("MEMORY_BYTES", "/memory_bytes"),
                        ("DISK_BYTES", "/disk_bytes"),
                        ("GPU", "/gpu"),
                    ],
                );
            });
        }
        ClusterCmd::Backup { file } => {
            let n = backup(&cl, &file).await?;
            done(
                g,
                format!("backup written to {} ({n} bytes)", file.display()),
                &json!({ "file": file, "bytes": n }),
            );
        }
        ClusterCmd::RestoreAuthority { file } => {
            use std::os::unix::fs::OpenOptionsExt;
            let authority = get(&cl, "/v1/restore-authority").await?;
            let body = serde_json::to_vec_pretty(&authority)?;
            let mut output = std::fs::OpenOptions::new()
                .write(true)
                .create_new(true)
                .mode(0o600)
                .open(&file)?;
            output.write_all(&body)?;
            output.sync_all()?;
            let sha256 = crate::auth::fingerprint_der(&body);
            done(
                g,
                format!(
                    "restore authority written to {}\nSHA-256 {sha256}",
                    file.display()
                ),
                &json!({"file": file, "sha256": sha256}),
            );
        }
    }
    Ok(())
}

/// Streams `GET /v1/backup` into `file` (`0600`, written beside it then renamed).
async fn backup(cl: &Client, file: &Path) -> Result<u64> {
    use std::os::unix::fs::OpenOptionsExt;
    let mut s = cl.stream("/v1/backup").await?;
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
    Ok(n)
}

// ───────────────────────────── machines ─────────────────────────────

const MACHINE_COLS: &[(&str, &str)] = &[
    ("ID", "/id"),
    ("HOSTNAME", "/info/hostname|/hostname"),
    ("STATUS", "/status"),
    ("STATE", "/state"),
    ("REACHABLE", "/reachable"),
    ("JOINED", "/joined"),
    ("BLOCK", "/block"),
    ("ADVERTISE", "/info/advertise|/advertise"),
    ("CELL", "/info/cell|/cell"),
];

pub async fn machines(g: &Global, c: MachinesCmd) -> Result<()> {
    let cl = admin_client(g).await?;
    match c {
        MachinesCmd::List => {
            let rows = list(&cl, "/v1/machines").await?;
            show_list(g, rows, MACHINE_COLS);
        }
        MachinesCmd::Get { id } => {
            nonempty(&id, "machine id")?;
            let v = get(&cl, &format!("/v1/machines/{}", encode(&id))).await?;
            show(g, &v, kv);
        }
    }
    Ok(())
}

pub async fn machine(g: &Global, c: MachineCmd) -> Result<()> {
    let cl = admin_client(g).await?;
    let (id, action, body) = match c {
        MachineCmd::Label { id, labels } => {
            let mut m = serde_json::Map::new();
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
            (id, "label", Some(json!({ "labels": m })))
        }
        MachineCmd::Cordon { id } => (id, "cordon", None),
        MachineCmd::Uncordon { id } => (id, "uncordon", None),
        MachineCmd::Drain { id } => (id, "drain", None),
        MachineCmd::Leave { id, force } => (id, "leave", Some(json!({ "force": force }))),
    };
    nonempty(&id, "machine id")?;
    let path = format!("/v1/machines/{}:{action}", encode(&id));
    let v = write(&cl, "POST", &path, body.as_ref(), &[]).await?;
    done(g, format!("machine {id}: {action} accepted"), &v);
    Ok(())
}

// ───────────────────────────── apps and pods ─────────────────────────────

pub async fn apps(g: &Global, c: ListCmd) -> Result<()> {
    let ListCmd::List = c;
    let cl = admin_client(g).await?;
    let rows = list(&cl, "/v1/apps").await?;
    show_list(
        g,
        rows,
        &[
            ("NAME", "/name"),
            ("STATUS", "/status"),
            ("STOPPED", "/stopped"),
            ("GENERATION", "/generation"),
        ],
    );
    Ok(())
}

pub async fn app(g: &Global, c: AppCmd) -> Result<()> {
    let cl = admin_client(g).await?;
    match c {
        AppCmd::Get { app } => {
            nonempty(&app, "app")?;
            let v = get(&cl, &format!("/v1/apps/{}", encode(&app))).await?;
            show(g, &v, kv);
        }
        AppCmd::Delete { app } => {
            nonempty(&app, "app")?;
            let v = write(
                &cl,
                "DELETE",
                &format!("/v1/apps/{}", encode(&app)),
                None,
                &[],
            )
            .await?;
            done(g, format!("app {app} deleted"), &v);
        }
        AppCmd::Start { app } => app_action(g, &cl, &app, "start").await?,
        AppCmd::Stop { app } => app_action(g, &cl, &app, "stop").await?,
        AppCmd::Restart { app } => app_action(g, &cl, &app, "restart").await?,
    }
    Ok(())
}

async fn app_action(g: &Global, cl: &Client, app: &str, action: &str) -> Result<()> {
    nonempty(app, "app")?;
    let v = write(
        cl,
        "POST",
        &format!("/v1/apps/{}:{action}", encode(app)),
        None,
        &[],
    )
    .await?;
    done(g, format!("app {app}: {action} accepted"), &v);
    Ok(())
}

const POD_COLS: &[(&str, &str)] = &[
    ("APP", "/app"),
    ("NAME", "/name"),
    ("IMAGE", "/image|/spec/image"),
    ("REPLICAS", "/replicas|/spec/replicas"),
    ("READY", "/ready"),
    ("GENERATION", "/generation"),
];

pub async fn pods(g: &Global, c: ListCmd) -> Result<()> {
    let ListCmd::List = c;
    let cl = admin_client(g).await?;
    let mut rows = Vec::new();
    for app in app_names(&cl).await? {
        for mut p in list(&cl, &format!("/v1/apps/{}/pods", encode(&app))).await? {
            // READY: instances the server reports Ready (the pod row carries the spec only).
            let name = p
                .get("name")
                .and_then(Value::as_str)
                .unwrap_or_default()
                .to_string();
            let ready = match list(&cl, &format!("{}/instances", pod_path(&app, &name))).await {
                Ok(items) => json!(
                    items
                        .iter()
                        .filter(|i| i.get("status").and_then(Value::as_str) == Some("Ready"))
                        .count()
                ),
                Err(_) => Value::Null,
            };
            if let Some(m) = p.as_object_mut() {
                m.entry("app").or_insert_with(|| json!(app));
                m.entry("ready").or_insert(ready);
            }
            rows.push(p);
        }
    }
    show_list(g, rows, POD_COLS);
    Ok(())
}

pub async fn pod(g: &Global, c: PodCmd) -> Result<()> {
    let cl = admin_client(g).await?;
    match c {
        PodCmd::Get { pod } => {
            let (app, pod) = pod_ref(&pod)?;
            let base = pod_path(&app, &pod);
            let spec = get(&cl, &base).await?;
            let instances = list(&cl, &format!("{base}/instances")).await?;
            if g.json {
                print_json(&json!({ "pod": spec, "instances": instances }));
            } else {
                kv(&spec);
                println!();
                table(
                    &instances,
                    &[
                        ("INSTANCE", "/name|/id"),
                        ("MACHINE", "/machine_id|/machine"),
                        ("IP", "/ip"),
                        ("STATUS", "/status"),
                        ("GENERATION", "/generation"),
                        ("DIGEST", "/image_digest|/digest"),
                    ],
                );
            }
        }
        PodCmd::Restart { pod } => {
            let (app, p) = pod_ref(&pod)?;
            let v = write(
                &cl,
                "POST",
                &format!("{}:restart", pod_path(&app, &p)),
                None,
                &[],
            )
            .await?;
            done(g, format!("pod {pod}: restart accepted"), &v);
        }
        PodCmd::Scale { pod, replicas } => {
            let (app, p) = pod_ref(&pod)?;
            let v = write(
                &cl,
                "POST",
                &format!("{}:scale", pod_path(&app, &p)),
                Some(&json!({ "replicas": replicas })),
                &[],
            )
            .await?;
            done(g, format!("pod {pod}: scaled to {replicas}"), &v);
        }
        PodCmd::Logs { instance, follow } => {
            let (app, p, n) = instance_ref(&instance)?;
            let mut path = format!("{}/logs", instance_path(&app, &p, n));
            if follow {
                path.push_str("?follow=1");
            }
            let mut s = cl.stream(&path).await?;
            let mut out = std::io::stdout().lock();
            if g.json {
                return print_pod_log_json(s, follow, &mut out).await;
            }
            while let Some(chunk) = s.next().await {
                let chunk = chunk?;
                if out.write_all(&chunk).and_then(|_| out.flush()).is_err() {
                    // stdout closed (e.g. piped into `head`): stop quietly.
                    return Ok(());
                }
            }
        }
        PodCmd::Exec { instance, command } => {
            let (app, p, n) = instance_ref(&instance)?;
            if command.is_empty() {
                return Err(Error::invalid("nothing to run: pass `-- CMD...`"));
            }
            let v = write(
                &cl,
                "POST",
                &format!("{}/exec", instance_path(&app, &p, n)),
                Some(&json!({ "command": command })),
                &[],
            )
            .await?;
            if g.json {
                print_json(&v);
            } else {
                let _ = std::io::stdout().write_all(&bytes_of(v.get("stdout")));
                let _ = std::io::stderr().write_all(&bytes_of(v.get("stderr")));
            }
            let _ = std::io::stdout().flush();
            let code = v.get("exit_code").and_then(Value::as_i64).unwrap_or(0);
            if code != 0 {
                std::process::exit(i32::try_from(code).unwrap_or(1).clamp(1, 255));
            }
        }
    }
    Ok(())
}

async fn print_pod_log_json(
    mut stream: LogStream,
    follow: bool,
    out: &mut impl Write,
) -> Result<()> {
    if !follow && out.write_all(b"{\"logs\":[").is_err() {
        return Ok(());
    }
    let mut pending = Vec::new();
    let mut first = true;
    let mut write_line = |line: &[u8]| -> std::io::Result<()> {
        if !follow && !first {
            out.write_all(b",")?;
        }
        let record = match std::str::from_utf8(line) {
            Ok(text) => json!({ "line": text }),
            Err(_) => json!({ "line": line }),
        };
        serde_json::to_writer(&mut *out, &record)?;
        if follow {
            out.write_all(b"\n")?;
            out.flush()?;
        }
        first = false;
        Ok(())
    };
    while let Some(chunk) = stream.next().await {
        for part in chunk?.split_inclusive(|byte| *byte == b'\n') {
            if let Some(line) = part.strip_suffix(b"\n") {
                pending.extend_from_slice(line);
                if write_line(&pending).is_err() {
                    return Ok(());
                }
                pending.clear();
            } else {
                pending.extend_from_slice(part);
            }
        }
    }
    if !pending.is_empty() && write_line(&pending).is_err() {
        return Ok(());
    }
    if !follow {
        let _ = out.write_all(b"]}\n");
    }
    Ok(())
}

/// Exec output as bytes: a JSON byte array or a string.
fn bytes_of(v: Option<&Value>) -> Vec<u8> {
    match v {
        Some(Value::Array(a)) => a
            .iter()
            .filter_map(|b| b.as_u64().and_then(|b| u8::try_from(b).ok()))
            .collect(),
        Some(Value::String(s)) => s.as_bytes().to_vec(),
        _ => Vec::new(),
    }
}

// ───────────────────────────── blueprint ─────────────────────────────

pub async fn blueprint(g: &Global, c: BlueprintCmd) -> Result<()> {
    let cl = admin_client(g).await?;
    match c {
        BlueprintCmd::Get => {
            // The blueprint JSON is the format in both modes.
            let v = get(&cl, "/v1/blueprint").await?;
            print_json(&v);
        }
        BlueprintCmd::Plan { file } => {
            let bp = read_json_file(&file)?;
            let v = cl
                .request::<Value>("POST", "/v1/blueprint/plan", Some(&bp), &[])
                .await?;
            show(g, &v, |v| {
                let changes = v
                    .get("changes")
                    .and_then(Value::as_array)
                    .cloned()
                    .unwrap_or_default();
                if changes.is_empty() {
                    println!("no changes");
                } else {
                    table(
                        &changes,
                        &[("ACTION", "/action"), ("KIND", "/kind"), ("NAME", "/name")],
                    );
                }
            });
        }
        BlueprintCmd::Apply {
            file,
            expected_revision,
            prune,
        } => {
            let bp = read_json_file(&file)?;
            let path = if prune {
                "/v1/blueprint?prune=1"
            } else {
                "/v1/blueprint"
            };
            let rev = expected_revision.map(|r| r.to_string());
            let mut extra = Vec::new();
            if let Some(r) = &rev {
                extra.push(("If-Match", r.as_str()));
            }
            let v = write(&cl, "PUT", path, Some(&bp), &extra).await?;
            let msg = match revision_of(&v) {
                Some(r) => format!("applied: revision {r}"),
                None => format!("applied: {}", short(&v, 200)),
            };
            done(g, msg, &v);
        }
        BlueprintCmd::History => {
            let rows = list(&cl, "/v1/blueprint/history").await?;
            show_list(
                g,
                rows,
                &[("REVISION", "/revision|/id"), ("CREATED", "/created_at")],
            );
        }
        BlueprintCmd::Rollback {
            revision,
            expected_revision,
        } => {
            let rev = expected_revision.map(|r| r.to_string());
            let mut extra = Vec::new();
            if let Some(r) = &rev {
                extra.push(("If-Match", r.as_str()));
            }
            let v = write(
                &cl,
                "POST",
                "/v1/blueprint/rollback",
                Some(&json!({ "revision": revision })),
                &extra,
            )
            .await?;
            let msg = match revision_of(&v) {
                Some(r) => {
                    format!("rolled back to the content of revision {revision}: revision {r}")
                }
                None => format!("rolled back to revision {revision}"),
            };
            done(g, msg, &v);
        }
    }
    Ok(())
}

// ───────────────────────────── cells (should-ship) ─────────────────────────────

pub async fn cells(g: &Global, c: ListCmd) -> Result<()> {
    let ListCmd::List = c;
    let cl = admin_client(g).await?;
    let rows = list(&cl, "/v1/cells").await?;
    show_list(g, rows, &[("NAME", "/name"), ("LABELS", "/labels")]);
    Ok(())
}

fn parse_labels(labels: &[String]) -> Result<serde_json::Map<String, Value>> {
    let mut m = serde_json::Map::new();
    for l in labels {
        let (k, v) = l
            .split_once('=')
            .ok_or_else(|| Error::invalid(format!("expected k=v, got {l:?}")))?;
        nonempty(k, "label key")?;
        m.insert(k.into(), json!(v));
    }
    Ok(m)
}

pub async fn cell(g: &Global, c: CellCmd) -> Result<()> {
    let cl = admin_client(g).await?;
    match c {
        CellCmd::Create { name, label } => {
            nonempty(&name, "cell")?;
            let labels = parse_labels(&label)?;
            let v = write(
                &cl,
                "POST",
                "/v1/cells",
                Some(&json!({ "name": name, "labels": labels })),
                &[],
            )
            .await?;
            done(g, format!("cell {name} created"), &v);
        }
        CellCmd::Status { name } => {
            nonempty(&name, "cell")?;
            let v = get(&cl, &format!("/v1/cells/{}/status", encode(&name))).await?;
            show(g, &v, kv);
        }
        CellCmd::Drain { name } => {
            nonempty(&name, "cell")?;
            let v = write(
                &cl,
                "POST",
                &format!("/v1/cells/{}:drain", encode(&name)),
                None,
                &[],
            )
            .await?;
            done(g, format!("cell {name}: drain accepted"), &v);
        }
        CellCmd::Delete { name } => {
            nonempty(&name, "cell")?;
            let v = write(
                &cl,
                "DELETE",
                &format!("/v1/cells/{}", encode(&name)),
                None,
                &[],
            )
            .await?;
            done(g, format!("cell {name} deleted"), &v);
        }
    }
    Ok(())
}

// ───────────────────────────── auth ─────────────────────────────

pub async fn token(g: &Global, c: TokenCmd) -> Result<()> {
    let cl = admin_client(g).await?;
    match c {
        TokenCmd::Create {
            scope,
            ttl,
            max_uses,
        } => {
            if let Some(t) = &ttl {
                crate::types::parse_duration(t)?;
            }
            if max_uses == Some(0) {
                return Err(Error::invalid("--max-uses must be at least 1"));
            }
            let scope = match scope {
                TokenScope::Admin => "admin",
                TokenScope::Read => "read",
                TokenScope::Join => "join",
                TokenScope::JoinControlPlane => "join-control-plane",
            };
            let v = write(
                &cl,
                "POST",
                "/v1/tokens",
                Some(&json!({ "scope": scope, "expires_in": ttl, "max_uses": max_uses })),
                &[],
            )
            .await?;
            if g.json {
                print_json(&v);
                return Ok(());
            }
            // The token alone on stdout, so it can be piped into `nca join --token-stdin`.
            match field(&v, "/token|/value|/bearer").and_then(Value::as_str) {
                Some(t) => println!("{t}"),
                None => println!("{}", short(&v, 10_000)),
            }
            eprintln!(
                "token {} ({scope}); shown once, store it now",
                col(&v, "/id")
            );
        }
        TokenCmd::List => {
            let rows = list(&cl, "/v1/tokens").await?;
            show_list(
                g,
                rows,
                &[
                    ("ID", "/id"),
                    ("ROLE", "/role|/scope"),
                    ("EXPIRES", "/expires_at"),
                    ("USES_LEFT", "/uses_left|/max_uses"),
                ],
            );
        }
        TokenCmd::Revoke { id } => {
            nonempty(&id, "token id")?;
            let v = write(
                &cl,
                "DELETE",
                &format!("/v1/tokens/{}", encode(&id)),
                None,
                &[],
            )
            .await?;
            done(g, format!("token {id} revoked"), &v);
        }
    }
    Ok(())
}

pub async fn secret(g: &Global, c: SecretCmd) -> Result<()> {
    let cl = admin_client(g).await?;
    match c {
        SecretCmd::Set { name } => {
            nonempty(&name, "secret name")?;
            // From stdin only: a value on the command line would land in shell history and ps.
            let value = read_stdin("secret value")?;
            let v = write(
                &cl,
                "PUT",
                &format!("/v1/secrets/{}", encode(&name)),
                Some(&json!({ "name": name, "value": value })),
                &[],
            )
            .await?;
            let msg = match field(&v, "/version").and_then(Value::as_u64) {
                Some(n) => format!("secret {name} set (version {n})"),
                None => format!("secret {name} set"),
            };
            done(g, msg, &v);
        }
        SecretCmd::List => {
            let rows = list(&cl, "/v1/secrets").await?;
            show_list(g, rows, &[("NAME", "/name|/0"), ("VERSION", "/version|/1")]);
        }
        SecretCmd::Delete { name } => {
            nonempty(&name, "secret name")?;
            let v = write(
                &cl,
                "DELETE",
                &format!("/v1/secrets/{}", encode(&name)),
                None,
                &[],
            )
            .await?;
            done(g, format!("secret {name} deleted"), &v);
        }
    }
    Ok(())
}

pub async fn role(g: &Global, c: RoleCmd) -> Result<()> {
    let cl = admin_client(g).await?;
    match c {
        RoleCmd::Create { name, permissions } => {
            nonempty(&name, "role")?;
            let v = write(
                &cl,
                "POST",
                "/v1/roles",
                Some(&json!({ "name": name, "permissions": permissions })),
                &[],
            )
            .await?;
            done(g, format!("role {name} created"), &v);
        }
        RoleCmd::List => {
            let rows = list(&cl, "/v1/roles").await?;
            show_list(
                g,
                rows,
                &[("NAME", "/name"), ("PERMISSIONS", "/permissions")],
            );
        }
        RoleCmd::Update { name, permissions } => {
            nonempty(&name, "role")?;
            let v = write(
                &cl,
                "PUT",
                &format!("/v1/roles/{}", encode(&name)),
                Some(&json!({ "name": name, "permissions": permissions })),
                &[],
            )
            .await?;
            done(g, format!("role {name} updated"), &v);
        }
        RoleCmd::Delete { name } => {
            nonempty(&name, "role")?;
            let v = write(
                &cl,
                "DELETE",
                &format!("/v1/roles/{}", encode(&name)),
                None,
                &[],
            )
            .await?;
            done(g, format!("role {name} deleted"), &v);
        }
    }
    Ok(())
}

// ───────────────────────────── events ─────────────────────────────

fn events_path(cursor: Option<u64>, types: &[String], follow: bool) -> String {
    let mut q = Vec::new();
    if let Some(c) = cursor {
        q.push(format!("cursor={c}"));
    }
    if !types.is_empty() {
        let joined: Vec<String> = types.iter().map(|t| encode(t)).collect();
        q.push(format!("types={}", joined.join(",")));
    }
    if follow {
        q.push("follow=1".into());
    }
    with_query("/v1/events", &q)
}

const EVENT_COLS: &[(&str, &str)] = &[
    ("SEQ", "/seq|/cursor|/id"),
    ("TIME", "/ts|/timestamp"),
    ("TYPE", "/type"),
    ("DATA", "/data"),
];

pub async fn events(g: &Global, c: EventsCmd) -> Result<()> {
    let cl = admin_client(g).await?;
    match c {
        EventsCmd::List { cursor, types } => {
            let rows = list(&cl, &events_path(cursor, &types, false)).await?;
            show_list(g, rows, EVENT_COLS);
        }
        EventsCmd::Watch { cursor, types } => {
            let s = cl.stream(&events_path(cursor, &types, true)).await?;
            let mut lines = Box::pin(client::ndjson(s));
            let mut last: Option<Value> = None;
            while let Some(ev) = lines.next().await {
                let ev = match ev {
                    Ok(ev) => ev,
                    Err(e) => {
                        if let Some(l) = &last {
                            eprintln!("watch stopped after event {}", col(l, "/seq|/cursor"));
                        }
                        return Err(e);
                    }
                };
                // A server-side error line ends the watch (e.g. cursor older than the log).
                if let Some(err) = ev.get("error") {
                    let code = err
                        .get("code")
                        .cloned()
                        .and_then(|c| serde_json::from_value(c).ok())
                        .unwrap_or(crate::ErrorCode::Unavailable);
                    let msg = err
                        .get("message")
                        .and_then(Value::as_str)
                        .unwrap_or("watch failed");
                    return Err(Error::new(code, msg));
                }
                let mut out = std::io::stdout().lock();
                let line = if g.json {
                    ev.to_string()
                } else {
                    EVENT_COLS
                        .iter()
                        .map(|(_, p)| col(&ev, p))
                        .collect::<Vec<_>>()
                        .join("  ")
                };
                if writeln!(out, "{line}").and_then(|_| out.flush()).is_err() {
                    return Ok(());
                }
                last = Some(ev);
            }
            if let Some(l) = &last {
                eprintln!(
                    "the server closed the watch after event {}",
                    col(l, "/seq|/cursor")
                );
            }
            return Err(Error::unavailable("the event stream ended"));
        }
    }
    Ok(())
}

// ───────────────────────────── webhooks (should-ship) ─────────────────────────────

/// Daemon scope goes to the local socket, cluster scope to the admin API.
pub async fn webhook(g: &Global, c: WebhookCmd) -> Result<()> {
    async fn target(g: &Global, scope: Option<WebhookScopeArg>) -> Result<(Client, &'static str)> {
        match scope {
            Some(WebhookScopeArg::Daemon) => Ok((local_client(), "/v1/local/webhooks")),
            _ => Ok((admin_client(g).await?, "/v1/webhooks")),
        }
    }
    match c {
        WebhookCmd::Create {
            scope,
            name,
            url,
            events,
        } => {
            nonempty(&name, "webhook name")?;
            nonempty(&url, "--url")?;
            let scope_name = match scope {
                WebhookScopeArg::Daemon => "daemon",
                WebhookScopeArg::Cluster => "cluster",
            };
            let (cl, base) = target(g, Some(scope)).await?;
            let body = json!({ "name": name, "url": url, "events": events, "scope": scope_name });
            let v = write(&cl, "POST", base, Some(&body), &[]).await?;
            done(g, format!("webhook {name} created ({scope_name})"), &v);
        }
        WebhookCmd::List { scope } => {
            let cols: &[(&str, &str)] = &[
                ("NAME", "/name"),
                ("SCOPE", "/scope"),
                ("URL", "/url"),
                ("EVENTS", "/events"),
            ];
            let rows = match scope {
                Some(s) => {
                    let (cl, base) = target(g, Some(s)).await?;
                    list(&cl, base).await?
                }
                None => {
                    let (cl, base) = target(g, None).await?;
                    let mut rows = list(&cl, base).await?;
                    // Daemon webhooks too, when the local daemon is reachable.
                    if let Ok(more) = list(&local_client(), "/v1/local/webhooks").await {
                        rows.extend(more);
                    }
                    rows
                }
            };
            show_list(g, rows, cols);
        }
        WebhookCmd::Update {
            name,
            scope,
            url,
            events,
        } => {
            nonempty(&name, "webhook name")?;
            let (cl, base) = target(g, scope).await?;
            let path = format!("{base}/{}", encode(&name));
            let mut current = get(&cl, &path).await?;
            // `If-Match` carries the row's version (its ETag), not the generation.
            let generation = field(&current, "/version")
                .and_then(Value::as_u64)
                .map(|n| n.to_string());
            let spec = current.get_mut("spec").filter(|s| s.is_object());
            let target_obj = match spec {
                Some(s) => s,
                None => &mut current,
            };
            let obj = target_obj
                .as_object_mut()
                .ok_or_else(|| Error::unavailable("webhook: unexpected response"))?;
            if let Some(u) = url {
                obj.insert("url".into(), json!(u));
            }
            if let Some(e) = events {
                obj.insert("events".into(), json!(e));
            }
            let body = Value::Object(obj.clone());
            let mut extra = Vec::new();
            if let Some(gen_) = &generation {
                extra.push(("If-Match", gen_.as_str()));
            }
            let v = write(&cl, "PUT", &path, Some(&body), &extra).await?;
            done(g, format!("webhook {name} updated"), &v);
        }
        WebhookCmd::Delete { name, scope } => {
            nonempty(&name, "webhook name")?;
            let (cl, base) = target(g, scope).await?;
            let v = write(
                &cl,
                "DELETE",
                &format!("{base}/{}", encode(&name)),
                None,
                &[],
            )
            .await?;
            done(g, format!("webhook {name} deleted"), &v);
        }
        WebhookCmd::Test { name, scope } => {
            nonempty(&name, "webhook name")?;
            let (cl, base) = target(g, scope).await?;
            let v = write(
                &cl,
                "POST",
                &format!("{base}/{}:test", encode(&name)),
                None,
                &[],
            )
            .await?;
            let message = if let Some(status) = v["status"].as_u64() {
                format!("webhook {name} received HTTP {status}")
            } else if let Some(error) = v["error"].as_str() {
                format!("webhook {name} test failed ({error})")
            } else {
                format!("webhook {name} test finished without a receiver status")
            };
            done(g, message, &v);
        }
        WebhookCmd::Deliveries { name, scope } => {
            nonempty(&name, "webhook name")?;
            let (cl, base) = target(g, scope).await?;
            let rows = list(&cl, &format!("{base}/{}/deliveries", encode(&name))).await?;
            show_list(
                g,
                rows,
                &[
                    ("EVENT", "/event|/seq"),
                    ("ATTEMPT", "/attempt|/attempts"),
                    ("STATUS", "/status|/state"),
                    ("AT", "/at|/delivered_at"),
                    ("ERROR", "/error"),
                ],
            );
        }
    }
    Ok(())
}

// ───────────────────────────── generic resources ─────────────────────────────

/// Kinds served by `nca <kind> list|get|create|delete`.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ResourceKind {
    Volumes,
    Registries,
    Connections,
    Routes,
    Jobs,
    Crons,
    Autoscaling,
}

impl ResourceKind {
    /// The collection segment of the URL.
    pub fn segment(self) -> &'static str {
        match self {
            ResourceKind::Volumes => "volumes",
            ResourceKind::Registries => "registries",
            ResourceKind::Connections => "connections",
            ResourceKind::Routes => "routes",
            ResourceKind::Jobs => "jobs",
            ResourceKind::Crons => "crons",
            ResourceKind::Autoscaling => "autoscaling",
        }
    }

    /// Under `/v1/apps/{app}/...` (plan, Contracts).
    pub fn app_scoped(self) -> bool {
        matches!(
            self,
            ResourceKind::Volumes | ResourceKind::Routes | ResourceKind::Jobs | ResourceKind::Crons
        )
    }

    fn singular(self) -> &'static str {
        match self {
            ResourceKind::Volumes => "volume",
            ResourceKind::Registries => "registry",
            ResourceKind::Connections => "connection",
            ResourceKind::Routes => "route",
            ResourceKind::Jobs => "job",
            ResourceKind::Crons => "cron",
            ResourceKind::Autoscaling => "autoscaling policy",
        }
    }

    fn collection(self, app: Option<&str>) -> Result<String> {
        if self.app_scoped() {
            let app = app.ok_or_else(|| {
                Error::invalid(format!("{} belong to an app: name it", self.segment()))
            })?;
            nonempty(app, "app")?;
            Ok(format!("/v1/apps/{}/{}", encode(app), self.segment()))
        } else {
            Ok(format!("/v1/{}", self.segment()))
        }
    }

    /// `NAME` (cluster kinds; may contain `/`, e.g. a connection id) or `APP/NAME`.
    fn item(self, name: &str) -> Result<String> {
        if self.app_scoped() {
            let (app, n) = name.split_once('/').ok_or_else(|| {
                Error::invalid(format!(
                    "expected APP/NAME for {}, got {name:?}",
                    self.segment()
                ))
            })?;
            nonempty(n, "name")?;
            Ok(format!("{}/{}", self.collection(Some(app))?, encode(n)))
        } else {
            nonempty(name, "name")?;
            Ok(format!("{}/{}", self.collection(None)?, encode(name)))
        }
    }

    fn columns(self) -> &'static [(&'static str, &'static str)] {
        match self {
            ResourceKind::Volumes => &[
                ("APP", "/app"),
                ("NAME", "/name"),
                // A list answers resource rows; the volume's fields are under `spec`.
                ("TYPE", "/spec/type|/type"),
                ("SCOPE", "/spec/scope|/scope"),
                ("SIZE", "/spec/size|/size"),
                ("HOME", "/homes/0/machine"),
            ],
            ResourceKind::Registries => &[("NAME", "/name"), ("URL", "/url")],
            ResourceKind::Connections => &[
                ("NAME", "/name"),
                ("SOURCE", "/source"),
                ("TARGET", "/target"),
                ("PORTS", "/ports"),
                ("PROTOCOL", "/protocol"),
            ],
            ResourceKind::Routes => &[
                ("APP", "/app"),
                ("NAME", "/name"),
                ("DOMAIN", "/domain"),
                ("PATH", "/path"),
                ("TARGET", "/target"),
                ("HTTPS", "/https"),
            ],
            ResourceKind::Jobs => &[
                ("APP", "/app"),
                ("NAME", "/name|/id"),
                ("IMAGE", "/image"),
                ("STATE", "/state|/status"),
            ],
            ResourceKind::Crons => &[
                ("APP", "/app"),
                ("NAME", "/name"),
                ("SCHEDULE", "/schedule"),
                ("JOB", "/job"),
                ("CONCURRENCY", "/concurrency"),
            ],
            ResourceKind::Autoscaling => &[
                ("NAME", "/name"),
                ("CELL", "/cell"),
                ("MIN", "/min_machines"),
                ("MAX", "/max_machines"),
                ("PAUSED", "/paused"),
            ],
        }
    }
}

pub async fn cron(g: &Global, command: CronCmd) -> Result<()> {
    if let CronCmd::Resource(command) = command {
        return resource(g, ResourceKind::Crons, command).await;
    }
    let cl = admin_client(g).await?;
    let result = match command {
        CronCmd::Resource(_) => unreachable!(),
        CronCmd::Recovery {
            name,
            version,
            cutoff,
        } => {
            let path = format!("{}/recovery", ResourceKind::Crons.item(&name)?);
            let path = match (version, cutoff) {
                (Some(version), Some(cutoff)) => {
                    format!("{path}?version={version}&cutoff={cutoff}")
                }
                _ => path,
            };
            get(&cl, &path).await?
        }
        CronCmd::Recover {
            name,
            cutoff,
            version,
            resume_cursor,
            floor,
        } => {
            let path = format!("{}:recover", ResourceKind::Crons.item(&name)?);
            let body = json!({ "cutoff": cutoff, "fence": { "version": version, "resume_cursor": resume_cursor, "floor": floor } });
            write(&cl, "POST", &path, Some(&body), &[]).await?
        }
        CronCmd::ReplayStatus => get(&cl, "/v1/cluster/cron-replay").await?,
        CronCmd::ActivateReplay { membership_idx } => {
            let body = json!({ "membership_idx": membership_idx });
            write(
                &cl,
                "POST",
                "/v1/cluster/cron-replay:activate",
                Some(&body),
                &[],
            )
            .await?
        }
    };
    show(g, &result, kv);
    Ok(())
}

pub async fn resource(g: &Global, kind: ResourceKind, c: ResourceCmd) -> Result<()> {
    let cl = admin_client(g).await?;
    match c {
        ResourceCmd::List { app } => {
            let mut rows = Vec::new();
            // Every volume, also the retained volumes of deleted apps; a daemon without
            // `/v1/volumes` is listed app by app.
            let every_volume = if kind == ResourceKind::Volumes && app.is_none() {
                match list(&cl, "/v1/volumes").await {
                    Ok(all) => Some(all),
                    Err(e) if e.code == crate::ErrorCode::NotFound => None,
                    Err(e) => return Err(e),
                }
            } else {
                None
            };
            if let Some(all) = every_volume {
                rows = all;
            } else if kind.app_scoped() {
                let apps = match app {
                    Some(a) => vec![a],
                    None => app_names(&cl).await?,
                };
                for a in apps {
                    for mut r in list(&cl, &kind.collection(Some(&a))?).await? {
                        if let Some(m) = r.as_object_mut() {
                            m.entry("app").or_insert_with(|| json!(a));
                        }
                        rows.push(r);
                    }
                }
            } else {
                rows = list(&cl, &kind.collection(None)?).await?;
            }
            show_list(g, rows, kind.columns());
        }
        ResourceCmd::Get { name } => {
            let v = get(&cl, &kind.item(&name)?).await?;
            show(g, &v, kv);
        }
        ResourceCmd::Create { file, app } => {
            let body = read_json_file(&file)?;
            let app = app.or_else(|| body.get("app").and_then(Value::as_str).map(str::to_string));
            let path = kind.collection(app.as_deref())?;
            let v = write(&cl, "POST", &path, Some(&body), &[]).await?;
            if kind == ResourceKind::Jobs {
                // Creating a job runs it: the answer is the run `{id, job, state}`.
                let msg = format!(
                    "job run {} started for {} ({})",
                    col(&v, "/id"),
                    col(&v, "/job|/name"),
                    col(&v, "/state")
                );
                done(g, msg, &v);
                return Ok(());
            }
            let name = field(&body, "/name")
                .or_else(|| field(&v, "/name|/id"))
                .map(|n| short(n, 100))
                .unwrap_or_default();
            done(g, format!("{} {name} created", kind.singular()), &v);
        }
        ResourceCmd::Delete { name } => {
            let v = write(&cl, "DELETE", &kind.item(&name)?, None, &[]).await?;
            done(g, format!("{} {name} deleted", kind.singular()), &v);
        }
    }
    Ok(())
}
