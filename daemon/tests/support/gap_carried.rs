//! Helpers of `gap_carried.rs` (gap tests of the carried-over launch-blocker records, tester
//! U6). Included with `#[path = "support/gap_carried.rs"] mod gc;` so `support/mod.rs` stays
//! untouched. Nothing here changes product code; it only reads what the fakes recorded.

#![allow(dead_code)]

use serde_json::Value;
use std::collections::BTreeMap;
use std::path::Path;
use std::process::Stdio;
use std::time::{Duration, Instant};

// ───────────────────────────── NCA_FULL (decision 58c) ─────────────────────────────

/// True when the environment variable `NCA_FULL` is `1`: every seeded or repeated test then
/// runs the count its record states; without it a test runs its smaller default count.
pub fn full() -> bool {
    std::env::var("NCA_FULL").is_ok_and(|v| v == "1")
}

/// `default` normally, `record` under `NCA_FULL=1`.
pub fn count(default: usize, record: usize) -> usize {
    if full() { record } else { default }
}

/// The seeds `0..n` of one part of a seeded test that is split into `parts` parts so each part
/// runs under about 25 minutes (`part` counts from 0). Under `NCA_FULL=1` the record's `total`
/// seeds are divided evenly; without it part 0 runs `default` seeds and the other parts run
/// none (they report that they were not run: the campaign runs them with `NCA_FULL=1`).
pub fn part_range(default: u64, total: u64, parts: u64, part: u64) -> std::ops::Range<u64> {
    if !full() {
        return if part == 0 { 0..default } else { 0..0 };
    }
    let chunk = total.div_ceil(parts);
    let start = (part * chunk).min(total);
    start..(start + chunk).min(total)
}

/// Prints why a part ran no seed.
pub fn not_run(name: &str) {
    eprintln!("{name}: NOT RUN (the default run covers part 0 only; set NCA_FULL=1 for this part)");
}

// ───────────────────────────── the real CLI against an in-process node ─────────────────────────────

/// What one `nca` process printed and returned.
#[derive(Debug)]
pub struct CliRun {
    pub code: i32,
    pub out: String,
    pub err: String,
    pub took: Duration,
}

/// Runs the real `nca` binary against the local socket of an in-process node: `NCA_SOCKET`
/// names the socket and `home` is an empty directory, so there are no contexts and the command
/// takes the local socket (admin scope, as on a machine). `stdin` is what the command reads
/// (a join token).
pub async fn nca(socket: &Path, home: &Path, args: &[&str], stdin: Option<&str>) -> CliRun {
    use tokio::io::AsyncWriteExt;
    let started = Instant::now();
    let mut cmd = tokio::process::Command::new(env!("CARGO_BIN_EXE_nca"));
    cmd.args(args)
        .env("NCA_SOCKET", socket)
        .env("HOME", home)
        .env_remove("XDG_CONFIG_HOME")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .kill_on_drop(true);
    let mut child = cmd.spawn().expect("spawn nca");
    let mut sin = child.stdin.take().expect("stdin");
    if let Some(s) = stdin {
        sin.write_all(s.as_bytes()).await.expect("write stdin");
    }
    drop(sin);
    let out = tokio::time::timeout(Duration::from_secs(90), child.wait_with_output())
        .await
        .expect("nca did not finish within 90 s")
        .expect("wait nca");
    CliRun {
        code: out.status.code().unwrap_or(-1),
        out: String::from_utf8_lossy(&out.stdout).into_owned(),
        err: String::from_utf8_lossy(&out.stderr).into_owned(),
        took: started.elapsed(),
    }
}

// ───────────────────────────── file digests ─────────────────────────────

/// SHA-256 (hex) of every regular file under `dir` (path relative to `dir` -> digest), for the
/// comparison of the files a refused command must leave as they were.
pub fn file_digests(dir: &Path) -> BTreeMap<String, String> {
    let mut out = BTreeMap::new();
    let mut stack = vec![dir.to_path_buf()];
    while let Some(d) = stack.pop() {
        let Ok(rd) = std::fs::read_dir(&d) else {
            continue;
        };
        for e in rd.flatten() {
            let p = e.path();
            if p.is_dir() {
                stack.push(p);
            } else if let Ok(bytes) = std::fs::read(&p) {
                let h = ring::digest::digest(&ring::digest::SHA256, &bytes);
                let rel = p
                    .strip_prefix(dir)
                    .unwrap_or(&p)
                    .to_string_lossy()
                    .into_owned();
                out.insert(rel, hex::encode(h.as_ref()));
            }
        }
    }
    out
}

/// SHA-256 (hex) of one file, `None` when it does not exist.
pub fn file_digest(path: &Path) -> Option<String> {
    let bytes = std::fs::read(path).ok()?;
    Some(hex::encode(
        ring::digest::digest(&ring::digest::SHA256, &bytes).as_ref(),
    ))
}

// ───────────────────────────── a model of Caddy's route matching ─────────────────────────────

/// What the ingress proxy does with one plain-HTTP request.
#[derive(Clone, Debug, PartialEq)]
pub enum Served {
    /// A reverse proxy to one of these `host:port` upstreams, the request forwarded as it is.
    Upstream(Vec<String>),
    /// A static answer (404 when nothing matched).
    Status(u64),
    /// No proxy configuration was loaded at all: nothing listens on port 80.
    Nothing,
}

/// What the resolver's hosts file the daemon writes for the proxy (`proxy::hosts_body`) holds:
/// for each route's upstream name (`proxy::upstream_name`, without the root dot) the addresses of
/// the ready pods of the route, one `IP NAME` line each. The rendered configuration has no pod in
/// it any more: Caddy asks the resolver for the name and dials `<ip>:<port>` of each answer.
pub type Hosts = BTreeMap<String, Vec<String>>;

/// The hosts file's lines for `routes`, as the daemon writes them for the proxy (the fake proxy
/// records the routes the daemon handed it; the file is a function of them: one line per ready
/// pod of every route that has a domain, IPv4 only, nothing else).
pub fn hosts_of(routes: &[nabedra_container_apps::types::ResolvedRoute]) -> Hosts {
    let mut out: BTreeMap<String, std::collections::BTreeSet<std::net::IpAddr>> = BTreeMap::new();
    for r in routes.iter().filter(|r| !r.domain.is_empty()) {
        let ips = out
            .entry(nabedra_container_apps::proxy::upstream_name(r))
            .or_default();
        ips.extend(r.upstreams.iter().map(|u| u.ip()).filter(|ip| ip.is_ipv4()));
    }
    out.into_iter()
        .map(|(n, ips)| (n, ips.into_iter().map(|ip| ip.to_string()).collect()))
        .collect()
}

/// Evaluates a rendered Caddy configuration (`proxy::render`) for `GET http://host path` on
/// port 80 the way Caddy does: the routes of the `:80` server in order, the first whose
/// matcher set matches wins (`host` equal ignoring case, `path_regexp` the daemon's
/// `^<quoted path>(?:/|\z)`: the path itself or the path, `/` and anything, case sensitive). A
/// reverse proxy route with any other handler in front of it (a `rewrite`, a
/// `strip_path_prefix`) is reported as a static status 599 so a changed path cannot pass. The
/// pods of a reverse proxy route are what `hosts` lists under the route's dynamic upstream name,
/// each dialled on the route's `port`.
pub fn serve(cfg: &Value, hosts: &Hosts, host: &str, path: &str) -> Served {
    let Some(routes) = cfg["apps"]["http"]["servers"]["nca_http"]["routes"].as_array() else {
        return Served::Nothing;
    };
    for r in routes {
        let matched = match r["match"].as_array() {
            None => true,
            Some(sets) => sets.iter().any(|set| {
                let host_ok = match set["host"].as_array() {
                    None => true,
                    Some(hosts) => hosts
                        .iter()
                        .any(|h| h.as_str().is_some_and(|h| h.eq_ignore_ascii_case(host))),
                };
                let path_ok = match set["path_regexp"]["pattern"].as_str() {
                    None => true,
                    Some(re) => {
                        let quoted = re
                            .strip_prefix('^')
                            .and_then(|r| r.strip_suffix(r"(?:/|\z)"))
                            .unwrap_or_else(|| panic!("unexpected path_regexp {re:?}"));
                        let mut prefix = String::new();
                        let mut chars = quoted.chars();
                        while let Some(c) = chars.next() {
                            prefix.push(if c == '\\' { chars.next().unwrap() } else { c });
                        }
                        path == prefix || path.starts_with(&format!("{prefix}/"))
                    }
                };
                host_ok && path_ok
            }),
        };
        if !matched {
            continue;
        }
        let handles = r["handle"].as_array().cloned().unwrap_or_default();
        if handles.len() != 1 {
            return Served::Status(599);
        }
        let h = &handles[0];
        return match h["handler"].as_str() {
            Some("reverse_proxy") => {
                let dynamic = &h["dynamic_upstreams"];
                let (Some(name), Some(port)) = (dynamic["name"].as_str(), dynamic["port"].as_str())
                else {
                    return Served::Status(599);
                };
                let pods = hosts.get(name.trim_end_matches('.')).cloned();
                Served::Upstream(
                    pods.unwrap_or_default()
                        .into_iter()
                        .map(|ip| format!("{ip}:{port}"))
                        .collect(),
                )
            }
            Some("static_response") => Served::Status(h["status_code"].as_u64().unwrap_or(200)),
            _ => Served::Status(599),
        };
    }
    Served::Status(404)
}
