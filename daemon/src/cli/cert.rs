//! `nca cert` (alias `nca certificate`). Plan: `plans/1.2.1/README.md`; wire: `POST`, `GET`
//! and `DELETE /v3/certificates`. The CLI reads each file, sends it base64-encoded and lets the
//! daemon tell certificates, keys and bundles apart. A password is never taken from argv: it is
//! asked on the terminal with echo off, or read from stdin when stdin is not a terminal, and
//! only after the daemon answered that a file is encrypted.

use super::args::CertCmd;
use super::{
    Global, MAX_STDIN, admin_client, done, get, kv, list, nonempty, print_json, show, show_list,
    write,
};
use crate::api::client::{Client, encode};
use crate::{Error, ErrorCode, Result};
use base64::Engine;
use serde_json::{Value, json};
use std::collections::BTreeMap;
use std::io::{BufRead, Read, Write};
use std::path::{Path, PathBuf};

/// Files one `add` accepts.
const MAX_FILES: usize = 8;
/// Largest file `add` accepts.
const MAX_FILE: u64 = 64 * 1024;
/// Largest password typed on the terminal.
const MAX_PASSWORD: u64 = 64 * 1024;
const DAY_MS: i64 = 86_400_000;

fn cert_path(id: &str) -> Result<String> {
    nonempty(id, "certificate ID")?;
    if id.len() != 12 || !id.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f')) {
        return Err(Error::invalid(format!(
            "{id:?} is not a certificate ID (12 lowercase hex characters)"
        )));
    }
    Ok(format!("/v3/certificates/{}", encode(id)))
}

pub async fn cert(g: &Global, c: CertCmd) -> Result<()> {
    let cl = admin_client(g).await?;
    match c {
        CertCmd::Add { files } => add(g, &cl, &files).await?,
        CertCmd::List => {
            let rows = all(&cl).await?;
            // The reasons are sentences that say what to do: below the table, in full.
            let failing: Vec<String> = rows
                .iter()
                .filter(|row| !str_at(row, "reason").is_empty())
                .map(|row| {
                    let domains = strings(row, "domains").join(", ");
                    format!("{domains}: {}", str_at(row, "reason"))
                })
                .collect();
            show_list(
                g,
                rows,
                &[
                    ("ID", "/id"),
                    ("DOMAINS", "/domains"),
                    ("KIND", "/kind"),
                    ("STATE", "/state"),
                    ("ISSUER", "/issuer"),
                    ("EXPIRES", "/expires"),
                    ("ROUTES", "/routes"),
                ],
                Some(list_row),
            );
            if !g.json {
                for line in failing {
                    println!("{line}");
                }
            }
        }
        CertCmd::Get { id } => {
            show(g, &get(&cl, &cert_path(&id)?).await?, kv);
        }
        CertCmd::Remove { id, force } => {
            let mut path = cert_path(&id)?;
            if force {
                path.push_str("?force=true");
            }
            let v = match write(&cl, "DELETE", &path, None, &[]).await {
                Ok(v) => v,
                Err(e) if e.code == ErrorCode::Conflict => {
                    return Err(conflict_with_routes(&cl, &id, e).await);
                }
                Err(e) => return Err(e),
            };
            let msg = if v.get("removed") == Some(&json!(false)) {
                format!("certificate {id} did not exist")
            } else {
                format!("certificate {id} removed")
            };
            done(g, msg, &v);
        }
    }
    Ok(())
}

/// Every certificate, and every domain that has none yet: those have no ID and no dates.
async fn all(cl: &Client) -> Result<Vec<Value>> {
    let mut rows = Vec::new();
    let mut pending = Vec::new();
    let mut path = "/v3/certificates".to_string();
    loop {
        let mut page = get(cl, &path).await?;
        for (key, to) in [("items", &mut rows), ("pending", &mut pending)] {
            if let Some(Value::Array(found)) = page.get_mut(key).map(Value::take) {
                to.extend(found);
            }
        }
        let next = str_at(&page, "next_page_token");
        if next.is_empty() {
            rows.extend(pending);
            return Ok(rows);
        }
        path = format!("/v3/certificates?page_token={}", encode(&next));
    }
}

/// A refused removal names the routes that depend on the certificate. The client keeps only
/// the error's code, message and path, so the routes are read back from the certificate.
async fn conflict_with_routes(cl: &Client, id: &str, mut e: Error) -> Error {
    if let Ok(path) = cert_path(id) {
        if let Ok(v) = get(cl, &path).await {
            let routes = strings(&v, "routes");
            let uploaded = v["kind"] == "uploaded";
            if uploaded && !routes.is_empty() {
                e.message = format!(
                    "{}; routes: {}; pass --force to remove it anyway",
                    e.message,
                    routes.join(", ")
                );
            }
        }
    }
    e
}

async fn add(g: &Global, cl: &Client, files: &[PathBuf]) -> Result<()> {
    if files.is_empty() || files.len() > MAX_FILES {
        return Err(Error::invalid(format!(
            "pass 1 to {MAX_FILES} files (got {})",
            files.len()
        )));
    }
    let mut contents: Vec<Vec<u8>> = Vec::with_capacity(files.len());
    for f in files {
        contents.push(read_file(f)?);
    }
    let b64 = base64::engine::general_purpose::STANDARD;
    let encoded: Vec<String> = contents.iter().map(|c| b64.encode(c)).collect();
    // What each route was served with before, for the "(was ...)" notes and to tell a new
    // certificate from one already stored. A failure only loses the notes.
    let before = list(cl, "/v3/certificates").await.ok().map(|mut rows| {
        // What an automatic certificate served counts as "was ACME".
        rows.retain(|row| row["kind"] == "uploaded");
        rows
    });

    let first = write(
        cl,
        "POST",
        "/v3/certificates",
        Some(&json!({ "files": encoded })),
        &[],
    )
    .await;
    let v = match first {
        Err(e) if e.code == ErrorCode::Invalid && e.path.as_deref() == Some("password") => {
            // No password to read: the daemon's own error stands, so the CLI reports the same
            // kind, path and message as Python and direct HTTP.
            let Some(password) = obtain_password(files, &contents, &e.message)? else {
                return Err(e);
            };
            let body = json!({ "files": encoded, "password": password });
            write(cl, "POST", "/v3/certificates", Some(&body), &[]).await?
        }
        r => r?,
    };
    if g.json {
        print_json(&v);
        return Ok(());
    }

    let id = str_at(&v, "id");
    let already = before
        .as_ref()
        .is_some_and(|rows| rows.iter().any(|r| r.get("id") == v.get("id")));
    // Route ID -> the certificate that served it before (absent: ACME).
    let mut was: BTreeMap<String, String> = BTreeMap::new();
    if let Some(rows) = &before {
        for r in rows {
            let rid = str_at(r, "id");
            for route in strings(r, "routes") {
                was.insert(route, rid.clone());
            }
        }
    }
    if already {
        println!("Certificate {id} is already stored: nothing changed");
    } else {
        println!("Added certificate {id}");
    }
    print_block(&v, &was, before.is_some() && !already);
    let replaced = strings(&v, "replaced");
    if !replaced.is_empty() {
        println!("Replaced certificate {}", replaced.join(", "));
    }
    Ok(())
}

/// `covers`, `issuer`, `expires` and `routes` lines. With `notes`, each route says what served
/// it before: `(was ACME)` or `(was <id>)`, nothing when it already used this certificate.
fn print_block(v: &Value, was: &BTreeMap<String, String>, notes: bool) {
    let id = str_at(v, "id");
    let domains = strings(v, "domains");
    println!("  covers    {}", or_dash(domains.join(", ")));
    println!("  issuer    {}", or_dash(str_at(v, "issuer")));
    println!("  expires   {}", expires_text(v.get("expires_at")));
    let routes: Vec<String> = strings(v, "routes")
        .into_iter()
        .map(|r| {
            if !notes {
                return r;
            }
            match was.get(&r) {
                None => format!("{r} (was ACME)"),
                Some(prev) if *prev == id => r,
                Some(prev) => format!("{r} (was {prev})"),
            }
        })
        .collect();
    println!("  routes    {}", or_dash(routes.join(", ")));
    let kind = str_at(v, "kind");
    if kind != "uploaded" {
        println!("  kind      {kind}");
        println!("  state     {}", or_dash(str_at(v, "state")));
        if v.get("renews_at").is_some_and(Value::is_i64) {
            println!("  renews    {}", expires_text(v.get("renews_at")));
        }
        let reason = str_at(v, "reason");
        if !reason.is_empty() {
            println!("  reason    {reason}");
        }
    }
    let root = str_at(v, "root");
    if !root.is_empty() {
        println!(
            "  root      clients have to trust this one:\n{}",
            root.trim_end()
        );
    }
}

/// `2027-06-28 (in 197 days)`; `(expired N days ago)` once past.
fn expires_text(v: Option<&Value>) -> String {
    let Some(ms) = v.and_then(Value::as_i64) else {
        return "-".into();
    };
    let Some(at) = chrono::DateTime::from_timestamp_millis(ms) else {
        return ms.to_string();
    };
    let date = at.format("%Y-%m-%d");
    let left = ms - chrono::Utc::now().timestamp_millis();
    let plural = |n: i64| if n == 1 { "day" } else { "days" };
    if left >= 0 {
        let n = left / DAY_MS;
        format!("{date} (in {n} {})", plural(n))
    } else {
        let n = (-left + DAY_MS - 1) / DAY_MS;
        format!("{date} (expired {n} {} ago)", plural(n))
    }
}

fn list_row(v: &Value) -> Value {
    let expires = v
        .get("expires_at")
        .and_then(Value::as_i64)
        .and_then(chrono::DateTime::from_timestamp_millis)
        .map(|t| t.format("%Y-%m-%d").to_string());
    json!({
        "id": v.get("id"),
        "domains": strings(v, "domains").join(","),
        "kind": v.get("kind"),
        "state": v.get("state"),
        "issuer": v.get("issuer"),
        "expires": expires,
        "routes": strings(v, "routes").join(","),
    })
}

fn str_at(v: &Value, key: &str) -> String {
    v.get(key)
        .and_then(Value::as_str)
        .unwrap_or_default()
        .to_string()
}

fn strings(v: &Value, key: &str) -> Vec<String> {
    v.get(key)
        .and_then(Value::as_array)
        .map(|a| {
            a.iter()
                .filter_map(Value::as_str)
                .map(str::to_string)
                .collect()
        })
        .unwrap_or_default()
}

fn or_dash(s: String) -> String {
    if s.is_empty() { "-".into() } else { s }
}

/// One file, 1 byte to 64 KiB.
fn read_file(path: &Path) -> Result<Vec<u8>> {
    let shown = path.display();
    let f = std::fs::File::open(path)
        .map_err(|e| Error::invalid(format!("cannot read {shown}: {e}")))?;
    let mut out = Vec::new();
    f.take(MAX_FILE + 1)
        .read_to_end(&mut out)
        .map_err(|e| Error::invalid(format!("cannot read {shown}: {e}")))?;
    if out.is_empty() {
        return Err(Error::invalid(format!("{shown} is empty")));
    }
    if out.len() as u64 > MAX_FILE {
        return Err(Error::invalid(format!("{shown} is larger than 64 KiB")));
    }
    Ok(out)
}

/// The file the daemon found encrypted: one whose name its message mentions, else one holding
/// an encrypted PEM key, else `file <n>` of the message, else the first binary (PFX) file.
fn encrypted_file<'a>(files: &'a [PathBuf], contents: &[Vec<u8>], message: &str) -> &'a Path {
    let name = |p: &'a PathBuf| p.file_name().map(Path::new).unwrap_or(p.as_path());
    if let Some(p) = files.iter().find(|p| {
        let n = name(p).to_string_lossy();
        !n.is_empty() && message.contains(n.as_ref())
    }) {
        return name(p);
    }
    let has = |c: &[u8], needle: &[u8]| c.windows(needle.len()).any(|w| w == needle);
    if let Some(i) = contents
        .iter()
        .position(|c| has(c, b"ENCRYPTED PRIVATE KEY") || has(c, b"Proc-Type: 4,ENCRYPTED"))
    {
        return name(&files[i]);
    }
    if let Some(n) = message
        .split("file ")
        .nth(1)
        .and_then(|rest| rest.split(|c: char| !c.is_ascii_digit()).next())
        .and_then(|d| d.parse::<usize>().ok())
        .filter(|n| (1..=files.len()).contains(n))
    {
        return name(&files[n - 1]);
    }
    let i = contents
        .iter()
        .position(|c| !c.starts_with(b"-----BEGIN"))
        .unwrap_or(0);
    name(&files[i])
}

/// The password for an encrypted file: asked on the terminal when stdin is one, otherwise read
/// from stdin. It is never printed. `None`: no password was given (an empty answer, or nothing
/// on stdin), so no retry is sent.
fn obtain_password(
    files: &[PathBuf],
    contents: &[Vec<u8>],
    message: &str,
) -> Result<Option<String>> {
    let file = encrypted_file(files, contents, message);
    // SAFETY: isatty only inspects the descriptor.
    let interactive = unsafe { libc::isatty(libc::STDIN_FILENO) } == 1;
    if interactive {
        prompt_password(&format!("Password for {}: ", file.display()))
    } else {
        stdin_password()
    }
}

/// The password on stdin, as `read_stdin` reads it (one trailing newline dropped); `None` when
/// stdin holds nothing else.
fn stdin_password() -> Result<Option<String>> {
    let mut s = String::new();
    std::io::stdin()
        .take(MAX_STDIN + 1)
        .read_to_string(&mut s)
        .map_err(|e| Error::invalid(format!("reading certificate password from stdin: {e}")))?;
    if s.len() as u64 > MAX_STDIN {
        return Err(Error::invalid(
            "certificate password on stdin is larger than 1 MiB",
        ));
    }
    if s.ends_with('\n') {
        s.pop();
        if s.ends_with('\r') {
            s.pop();
        }
    }
    Ok((!s.is_empty()).then_some(s))
}

/// Restores the terminal's settings when dropped (also on an error while reading).
pub(super) struct EchoOff {
    fd: libc::c_int,
    saved: libc::termios,
}

impl EchoOff {
    /// Keep normal line editing for passwords. For invitations, process control keys
    /// directly so a cancellation works even on a terminal with no foreground group.
    pub(super) fn start(fd: libc::c_int, line_editing: bool) -> std::io::Result<Self> {
        // SAFETY: termios is plain data and tcgetattr fills it for an open descriptor.
        let mut saved: libc::termios = unsafe { std::mem::zeroed() };
        if unsafe { libc::tcgetattr(fd, &mut saved) } != 0 {
            return Err(std::io::Error::last_os_error());
        }
        let mut quiet = saved;
        quiet.c_lflag &= !libc::ECHO;
        if line_editing {
            quiet.c_lflag |= libc::ECHONL;
        } else {
            quiet.c_lflag &= !(libc::ECHONL | libc::ICANON | libc::ISIG | libc::IEXTEN);
            quiet.c_cc[libc::VMIN] = 1;
            quiet.c_cc[libc::VTIME] = 0;
        }
        // SAFETY: as above. The guard restores the original settings.
        if unsafe { libc::tcsetattr(fd, libc::TCSANOW, &quiet) } != 0 {
            return Err(std::io::Error::last_os_error());
        }
        Ok(Self { fd, saved })
    }
}

impl Drop for EchoOff {
    fn drop(&mut self) {
        // SAFETY: `fd` is open for the guard's lifetime and `saved` came from tcgetattr.
        unsafe {
            libc::tcsetattr(self.fd, libc::TCSANOW, &self.saved);
        }
    }
}

/// Prompts on `/dev/tty` with echo off and reads one line; `None` for an empty answer.
fn prompt_password(prompt: &str) -> Result<Option<String>> {
    use std::os::fd::AsRawFd;
    let tty_err = |e: std::io::Error| Error::invalid(format!("reading the password: {e}"));
    let mut tty = std::fs::OpenOptions::new()
        .read(true)
        .write(true)
        .open("/dev/tty")
        .map_err(tty_err)?;
    let guard = EchoOff::start(tty.as_raw_fd(), true).map_err(tty_err)?;
    tty.write_all(prompt.as_bytes()).map_err(tty_err)?;
    tty.flush().map_err(tty_err)?;
    let mut line = String::new();
    let read = std::io::BufReader::new((&tty).take(MAX_PASSWORD + 1)).read_line(&mut line);
    drop(guard);
    read.map_err(tty_err)?;
    if line.len() as u64 > MAX_PASSWORD {
        return Err(Error::invalid("the password is larger than 64 KiB"));
    }
    let password = line.trim_end_matches(['\n', '\r']).to_string();
    Ok((!password.is_empty()).then_some(password))
}
