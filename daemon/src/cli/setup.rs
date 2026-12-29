//! `nca setup` starts a cluster on this machine and `nca join` adds this machine to one
//! (plans/1.2.5). Both install the daemon first on a machine that has none, and take it away
//! again when they fail before the machine is in a cluster. `nca setup TOKEN` also links the
//! cluster to the website that gave out the token.

use super::*;
use crate::NodeConfig;
use crate::api::admin::local::{cluster_label, init_refused, join_refused};
use crate::install;
use crate::link::token::{self, LinkToken};
use futures_util::FutureExt;
use std::net::SocketAddr;
use tokio::signal::unix::{Signal, SignalKind, signal};

/// How long the daemon of a new installation has to open its socket.
const FRESH_START: Duration = Duration::from_secs(20);
/// The same for a machine in a cluster: its daemon opens the socket last, after its state and
/// its network, and an update may be restarting it.
const MEMBER_START: Duration = Duration::from_secs(60);

// ───────────────────────────── what is here ─────────────────────────────

/// This machine as the command finds it.
struct Found {
    /// The local socket answers.
    daemon: bool,
    /// An older running daemon would ignore the joining host's role restriction.
    supports_join_role: bool,
    /// The cluster the machine is in, as messages name it.
    cluster: Option<String>,
}

impl Found {
    async fn look() -> Result<Found> {
        if socket_answers().await? {
            let status = get(&local_client(), "/v3/local/status").await?;
            return Ok(Found {
                daemon: true,
                supports_join_role: str_of(&status, "/version")
                    .and_then(|v| crate::update::release::compare(v, "1.2.10"))
                    .is_some_and(|order| order.is_ge()),
                cluster: status_cluster(&status),
            });
        }
        // From here on the command reads and changes what only root may.
        install::require_root()?;
        // When this can't be read, the daemon that is started next knows it.
        Ok(Found {
            daemon: false,
            supports_join_role: true, // A new installation runs this executable.
            cluster: cluster_on_disk(),
        })
    }

    /// EDGE-003, EDGE-030: the refusal on a machine that is in a cluster.
    fn refuse(&self, refusal: fn(&str) -> Error) -> Result<()> {
        let Some(cluster) = &self.cluster else {
            return Ok(());
        };
        let mut refused = refusal(cluster);
        if !self.daemon {
            refused.message.push_str(
                " (the daemon of this machine is not running; `nca setup` without options starts it)",
            );
        }
        Err(refused)
    }
}

/// Whether a daemon listens on the local socket.
async fn socket_answers() -> Result<bool> {
    let sock = local_socket();
    match tokio::net::UnixStream::connect(&sock).await {
        Ok(_) => Ok(true),
        Err(e) if e.kind() == std::io::ErrorKind::PermissionDenied => {
            Err(Error::forbidden(format!(
                "permission denied on {}: this command needs root",
                sock.display()
            )))
        }
        Err(_) => Ok(false),
    }
}

/// The cluster in an answer of `GET /v3/local/status`, if the machine is in one.
fn status_cluster(status: &Value) -> Option<String> {
    if status.get("initialised").and_then(Value::as_bool) != Some(true) {
        return None;
    }
    let id = str_of(status, "/cluster_id")?.parse().ok()?;
    Some(cluster_label(str_of(status, "/cluster_name"), id))
}

/// The cluster this machine is in, as far as its files can be read.
fn cluster_on_disk() -> Option<String> {
    let cfg = install::node_config().ok()?;
    enrolled_on_disk(&cfg.data_dir).ok().flatten()
}

/// The answer of a command that needs the daemon's unit on a machine that has none.
pub(super) fn no_daemon() -> Error {
    Error::unavailable(match cluster_on_disk() {
        Some(cluster) => format!(
            "the daemon is not running: it was uninstalled, and this machine is still in \
             {cluster}; `nca setup` without options puts it back"
        ),
        None => "the daemon is not running: this machine has none; `nca setup` installs it and \
                 starts a cluster, `nca join` installs it and joins one"
            .into(),
    })
}

/// The cluster `data_dir/local.db` says this machine is enrolled in; `None` when there is no
/// such file, or the machine is not enrolled or left its cluster.
/// Strictly read-only, for a daemon that is not running: with no `-wal` file the database is
/// opened immutable (no lock, no `-wal` or `-shm` created); with the `-wal` and `-shm` files a
/// daemon that did not stop cleanly leaves, read-only with a read-only `-shm` (SQLite then
/// builds the WAL index in private memory from the `-wal`, so the rows only the `-wal` holds
/// are read, and writes neither file). No checkpoint on close.
fn enrolled_on_disk(data_dir: &Path) -> Result<Option<String>> {
    use crate::cluster::keys;
    use rusqlite::OpenFlags;
    use rusqlite::config::DbConfig;
    let db = data_dir.join("local.db");
    match std::fs::metadata(&db) {
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(None),
        r => r.map_err(|e| Error::internal(format!("{}: {e}", db.display())))?,
    };
    let mut wal = db.clone().into_os_string();
    wal.push("-wal");
    let mode = if Path::new(&wal).exists() {
        "mode=ro&readonly_shm=1"
    } else {
        "mode=ro&immutable=1"
    };
    let conn = rusqlite::Connection::open_with_flags(
        format!("file:{}?{mode}", db.display()),
        OpenFlags::SQLITE_OPEN_READ_ONLY
            | OpenFlags::SQLITE_OPEN_URI
            | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    )?;
    conn.set_db_config(DbConfig::SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, true)?;
    // A daemon that ended while it made the file: nothing was enrolled yet.
    let tables: u32 = conn.query_row(
        "SELECT count(*) FROM sqlite_master WHERE type = 'table' AND name IN ('identity', 'view')",
        [],
        |r| r.get(0),
    )?;
    if tables < 2 {
        return Ok(None);
    }
    let (enrolled, left, id, name) = conn.query_row(
        "SELECT EXISTS(SELECT 1 FROM identity WHERE key = ?1),
                EXISTS(SELECT 1 FROM identity WHERE key = ?2),
                (SELECT CAST(value AS TEXT) FROM identity WHERE key = ?3),
                (SELECT json_extract(body, '$.settings.name') FROM view WHERE id = 1)",
        [keys::MACHINE_ID, keys::LEFT, keys::CLUSTER_ID],
        |r| {
            Ok((
                r.get::<_, bool>(0)?,
                r.get::<_, bool>(1)?,
                r.get::<_, Option<String>>(2)?,
                r.get::<_, Option<String>>(3)?,
            ))
        },
    )?;
    if !enrolled || left {
        return Ok(None);
    }
    let id = id
        .and_then(|id| id.parse().ok())
        .ok_or_else(|| Error::internal(format!("{} names no cluster", db.display())))?;
    Ok(Some(cluster_label(name.as_deref(), id)))
}

// ───────────────────────────── Ctrl-C ─────────────────────────────

/// Ctrl-C from [`Interrupt::listen`] on: it no longer ends the process by itself, so everything
/// that waits after that waits through [`Interrupt::or`]. One that comes in between is not lost.
struct Interrupt(Signal);

impl Interrupt {
    fn listen() -> Result<Interrupt> {
        Ok(Interrupt(signal(SignalKind::interrupt())?))
    }

    /// What `work` comes to; `None` as soon as Ctrl-C is pressed.
    async fn or<T>(&mut self, work: impl Future<Output = T>) -> Option<T> {
        tokio::select! {
            biased;
            _ = self.0.recv() => None,
            done = work => Some(done),
        }
    }

    /// [`Interrupt::or`] for work that runs other programs. Ctrl-C ends those too, so the error
    /// they leave is the interruption.
    async fn or_failed<T>(&mut self, work: impl Future<Output = Result<T>>) -> Option<Result<T>> {
        let done = self.or(work).await?;
        if done.is_err() && self.0.recv().now_or_never().is_some() {
            return None;
        }
        Some(done)
    }
}

/// The error of a command that Ctrl-C ended: what is true now, and what to run next.
fn interrupted(what: impl std::fmt::Display) -> Error {
    Error::unavailable(format!("interrupted: {what}"))
}

// ───────────────────────────── the daemon ─────────────────────────────

/// Waits for the daemon that was just started to open its socket.
async fn wait_for_daemon(limit: Duration) -> Result<()> {
    let deadline = tokio::time::Instant::now() + limit;
    while !socket_answers().await? {
        if tokio::time::Instant::now() >= deadline {
            return Err(Error::unavailable(format!(
                "the daemon did not open {} within {} s (unit: {}); `nca logs` shows why",
                local_socket().display(),
                limit.as_secs(),
                install::unit_state()
            )));
        }
        tokio::time::sleep(Duration::from_millis(250)).await;
    }
    Ok(())
}

/// Puts this machine in a cluster: `POST path` to its daemon, which is installed first when
/// there is none. If that fails (or Ctrl-C ends it), the machine is left as it was.
async fn enrol(found: &Found, path: &str, body: &Value, stop: &mut Interrupt) -> Result<Value> {
    let client = local_client();
    if found.daemon {
        return stop
            .or(write(&client, "POST", path, Some(body), &[]))
            .await
            .unwrap_or_else(|| {
                Err(interrupted(
                    "the daemon may go on with it; `nca status` shows whether this machine is in \
                     a cluster now",
                ))
            });
    }
    let cfg = install::node_config()?;
    let added = install::Added::ahead(&cfg);
    let work = async {
        install::install_async(true).await?;
        wait_for_daemon(FRESH_START).await?;
        write(&client, "POST", path, Some(body), &[]).await
    };
    let result = stop
        .or_failed(work)
        .await
        .unwrap_or_else(|| Err(Error::unavailable("interrupted")));
    result.map_err(|why| match added {
        Some(added) => undo(added, &cfg, why),
        None => why,
    })
}

/// Removes what a failed [`enrol`] added; its error, with what could not be undone.
fn undo(added: install::Added, cfg: &NodeConfig, mut why: Error) -> Error {
    if install::has_unit() {
        // From here on nothing can enrol this machine, so what the disk says is final.
        let _ = install::stop();
    }
    let kept = match enrolled_on_disk(&cfg.data_dir) {
        Ok(None) => match added.remove() {
            Ok(()) => return why,
            Err(e) => format!(
                "not everything this command added could be removed: {}",
                e.message
            ),
        },
        // Only the answer was lost.
        Ok(Some(cluster)) => match install::start() {
            Ok(()) => format!(
                "this machine is in {cluster} all the same and its daemon runs; `nca status` \
                 shows it, and `nca token create --scope admin` makes an admin key on a controller"
            ),
            Err(e) => format!("this machine is in {cluster} all the same: {}", e.message),
        },
        Err(e) => {
            let _ = install::start();
            format!(
                "what this command added stays, because it could not be read whether this machine \
             is in a cluster now ({})",
                e.message
            )
        }
    };
    why.message.push_str("; ");
    why.message.push_str(&kept);
    why
}

/// After `nca setup` / `nca join` the daemon restarts its node enrolled (same process): waits
/// up to 60 s until the local socket answers as enrolled and, with `leader`, until it knows a
/// leader, so the next command does not race the restart. The last status it answered.
async fn wait_enrolled(leader: bool) -> Value {
    let c = local_client();
    let deadline = std::time::Instant::now() + Duration::from_secs(60);
    while std::time::Instant::now() < deadline {
        // Not `get`: it would look for the restarting daemon in growing pauses.
        let status = c.request::<Value>("GET", "/v3/local/status", None, &[]);
        if let Ok(v) = status.await {
            let enrolled = v.get("initialised").and_then(Value::as_bool) == Some(true);
            if enrolled && (!leader || field(&v, "/leader").is_some()) {
                return v;
            }
        }
        tokio::time::sleep(Duration::from_millis(250)).await;
    }
    eprintln!("warning: the daemon did not report itself enrolled within 60 s");
    Value::Null
}

// ───────────────────────────── nca setup ─────────────────────────────

/// On a machine in no cluster: installs the daemon if needed and creates the cluster. On one
/// that is in a cluster: without options, makes sure its daemon is there and runs, and says
/// which cluster it is; an option describes a new cluster and is refused. Either way a `token`
/// then links the cluster, so the same command run again finishes what an interrupted one left.
pub async fn setup(g: &Global, token: Option<String>, a: SetupArgs) -> Result<()> {
    let token = token.as_deref().map(Given::read).transpose()?;
    let found = Found::look().await?;
    if let Some(cluster) = &found.cluster
        && a == SetupArgs::default()
    {
        let mut stop = Interrupt::listen()?;
        let resumed = stop.or_failed(resume(&found)).await;
        let (cluster, status, did) = resumed.unwrap_or_else(|| {
            Err(interrupted(format!(
                "this machine is in {cluster}; the same command run again goes on"
            )))
        })?;
        let here = format!("this machine is in {cluster}{did}");
        let Some(token) = token else {
            done(g, here, &status);
            return Ok(());
        };
        let link = token
            .link(!found.daemon, &mut stop)
            .await
            .map_err(|mut why| {
                why.message.push_str(did);
                why
            })?;
        show(g, &link, |link| {
            if !did.is_empty() {
                println!("{here}");
            }
            token.print(link)
        });
        return Ok(());
    }
    found.refuse(init_refused).map_err(|mut why| {
        if token.is_some() {
            why.message.push_str(&format!("; to link it, run {FINISH}"));
        }
        why
    })?;
    create(g, &found, a, token).await
}

/// IDM-001: nothing changes on a machine whose daemon runs. The unit is written only when it is
/// missing: an update may be replacing the binary and restarting the daemon right now, and it
/// counts on the unit as it is.
/// Which cluster it is, the answer of `GET /v3/local/status`, and what was done to the daemon,
/// to put behind a message (empty: nothing).
async fn resume(found: &Found) -> Result<(String, Value, &'static str)> {
    let did = match (install::has_unit(), found.daemon) {
        (true, true) => "",
        (true, false) => {
            install::start()?;
            "; the daemon was not running and has been started"
        }
        (false, running) => {
            install::install_async(false).await?;
            if running {
                "; the unit of the daemon was missing and has been written again"
            } else {
                "; the daemon was missing and has been installed again and started"
            }
        }
    };
    if !found.daemon {
        wait_for_daemon(MEMBER_START).await?;
    }
    let status = get(&local_client(), "/v3/local/status").await?;
    let cluster = status_cluster(&status).ok_or_else(|| {
        Error::conflict("this machine is no longer in a cluster; see `nca status`")
    })?;
    Ok((cluster, status, did))
}

// ───────────────────────────── the link ─────────────────────────────

/// How long a new link has to connect.
const CONNECT: Duration = Duration::from_secs(30);

/// The command that links a machine that is in a cluster, whatever became of an earlier one.
const FINISH: &str = "`nca setup` with the token and no other option";

/// The token on the command line: as it was given, and what it says.
struct Given<'a> {
    text: &'a str,
    token: LinkToken,
}

impl<'a> Given<'a> {
    fn read(text: &'a str) -> Result<Given<'a>> {
        let token = LinkToken::decode(text)?;
        Ok(Given { text, token })
    }

    /// Adds the link, or finds the one this token already made, and waits until the website has
    /// taken the cluster's own key. The cluster keeps trying when that takes longer. `started`:
    /// the daemon has just started, and may not take a write yet. An error says what became of
    /// the link and which command goes on.
    async fn link(&self, started: bool, stop: &mut Interrupt) -> Result<Value> {
        let added = match stop.or(self.add(started)).await {
            Some(added) => added?,
            None => {
                return Err(interrupted(format!(
                    "this machine is in its cluster, and the link may not be there yet; {FINISH} \
                     finishes it"
                )));
            }
        };
        let id = str_of(&added, "/id")
            .ok_or_else(|| Error::unavailable("the daemon returned no link"))?
            .to_string();
        match stop.or(self.connected(&id, added)).await {
            Some(link) => link,
            None => Err(interrupted(format!(
                "link {id} was added and the cluster goes on connecting it; `nca link list` shows \
                 how it goes"
            ))),
        }
    }

    /// `POST /v3/links`.
    async fn add(&self, started: bool) -> Result<Value> {
        let client = local_client();
        let body = json!({ "token": self.text });
        write_with_key(
            &client,
            "POST",
            "/v3/links",
            Some(&body),
            &[],
            &idem_key(),
            started,
        )
        .await
        .map_err(|mut e| match e.code {
            // The socket is the cluster's admin on every machine but a worker.
            ErrorCode::Forbidden => Error::forbidden(
                "this machine is a worker, and a worker cannot link its cluster: run \
                     `nca setup` with this token on a controller",
            ),
            // The token: it expired, was revoked, or another cluster used it.
            ErrorCode::Invalid => {
                e.message.push_str(
                    "; no link was added: run `nca setup` with a new token and no other option",
                );
                e
            }
            _ => {
                let next = format!("; if `nca link list` shows no link, run {FINISH}");
                e.message.push_str(&next);
                e
            }
        })
    }

    /// Waits until the link `id` is connected.
    async fn connected(&self, id: &str, added: Value) -> Result<Value> {
        let client = local_client();
        let deadline = tokio::time::Instant::now() + CONNECT;
        let mut last = added;
        loop {
            if str_of(&last, "/state") == Some("connected") {
                return Ok(last);
            }
            if tokio::time::Instant::now() >= deadline {
                let host = self.token.host();
                let why = str_of(&last, "/reason").unwrap_or("it has not answered yet");
                return Err(Error::unavailable(format!(
                    "link {id} was added, but {host} has not taken this cluster's key within {} s: \
                     {why}. The cluster keeps trying: `nca link list` shows how it goes, and \
                     {FINISH} waits for it again",
                    CONNECT.as_secs()
                )));
            }
            tokio::time::sleep(Duration::from_millis(250)).await;
            // A read that fails is read again until the deadline.
            if let Ok(links) = list(&client, "/v3/links").await {
                last = links
                    .into_iter()
                    .find(|link| str_of(link, "/id") == Some(id))
                    .ok_or_else(|| Error::conflict(format!("link {id} was removed meanwhile")))?;
            }
        }
    }

    fn print(&self, link: &Value) {
        let named =
            str_of(link, "/name").map(|name| format!(", which calls this cluster {name:?}"));
        println!(
            "website         {}{}",
            self.token.host(),
            named.unwrap_or_default()
        );
        println!("link            {}", col(link, "/id"));
        println!("scope           {}", self.may());
    }

    /// What the website may do, for the person who allows it.
    fn may(&self) -> String {
        use crate::contract::wire::Scope;
        let scope = self.token.scope;
        let what = match scope {
            Scope::Admin => {
                "everything except backups, API keys, inviting controllers and other links".into()
            }
            Scope::Read => "read everything except secret values, and change nothing".into(),
            Scope::Infrastructure => "add, drain and remove workers, and answer for volumes".into(),
            Scope::Billing => "set quotas, and list, stop and start apps".into(),
            Scope::Sandbox => self
                .token
                .sandbox
                .as_ref()
                .map(|g| {
                    format!(
                        "use sandboxes matching {:?}, secrets {:?}, apps {:?}",
                        g.labels, g.secrets, g.connects_to
                    )
                })
                .unwrap_or_default(),
            _ => self.token.workloads.join(", "),
        };
        format!("{} ({what})", scope.as_str())
    }
}

// ───────────────────────────── a new cluster ─────────────────────────────

/// `POST /v3/local/init`. Everything that can be checked without the daemon is checked before
/// it is installed. The `api_key` of the answer is printed once and saved as the current context.
async fn create(
    g: &Global,
    found: &Found,
    a: SetupArgs,
    link_with: Option<Given<'_>>,
) -> Result<()> {
    if let Some(name) = &a.name {
        nonempty(name, "--name")?;
    }
    let names = admin_sans(&a.api_name)?;
    let advertise = match a.advertise {
        Some(address) => address,
        None => own_address(&install::node_config()?)?,
    };
    let pod_cidr: crate::types::Ipv4Net = a
        .pod_cidr
        .as_deref()
        .unwrap_or("100.64.0.0/10")
        .parse()
        .map_err(|_| Error::invalid(format!("bad --pod-cidr {:?}", a.pod_cidr)))?;
    let machine_prefix = a.machine_prefix.unwrap_or(24);
    if machine_prefix <= pod_cidr.prefix_len() || machine_prefix > 30 {
        return Err(Error::invalid(format!(
            "--machine-prefix must be longer than the pod CIDR's /{} and at most 30",
            pod_cidr.prefix_len()
        )));
    }
    let restore = match &a.restore {
        Some(p) => Some(
            std::fs::canonicalize(p)
                .map_err(|e| Error::invalid(format!("{}: {e}", p.display())))?,
        ),
        None => None,
    };
    let restore_authority = match (&a.restore_authority, &a.restore_authority_sha256) {
        (Some(file), Some(sha256)) => json!({
            "file": std::fs::canonicalize(file)
                .map_err(|e| Error::invalid(format!("{}: {e}", file.display())))?,
            "sha256": sha256,
        }),
        (None, None) if restore.is_none() => Value::Null,
        _ => {
            return Err(Error::invalid(
                "restore requires --restore-authority and --restore-authority-sha256",
            ));
        }
    };
    // Last, and only a question: it uses up nothing, and nothing was changed yet.
    let website_name = match &link_with {
        Some(given) => {
            install::require_root()?;
            let cfg = install::node_config()?;
            install::check_host(&cfg, true).await?;
            token::check(&cfg, None, &given.token).await?
        }
        None => None,
    };
    let name = match a.name.clone().or(website_name) {
        Some(name) => name,
        None => host_name()?,
    };
    let mut body = json!({
        "name": name,
        "advertise": advertise,
        "pod_cidr": pod_cidr.to_string(),
        "machine_prefix": machine_prefix,
        "restore": restore,
        "restore_authority": restore_authority,
        "admin_sans": names,
    });
    if let Some(r) = reserve_json(&a.reserve)? {
        body["reserve"] = r;
    }
    let mut stop = Interrupt::listen()?;
    let mut v = enrol(found, "/v3/local/init", &body, &mut stop).await?;
    // The answer holds the only copy of the admin key: it is shown even when Ctrl-C ends the wait.
    let status = stop.or(wait_enrolled(true)).await;
    let ended = status.is_none();
    let status = status.unwrap_or_default();
    // A restored cluster keeps the name it had.
    let name = str_of(&status, "/cluster_name").unwrap_or(&name);
    let context_name = a.save_context.as_deref().unwrap_or(name);
    let key = str_of(&v, "/api_key");
    let has_key = key.is_some();
    let saved = match key {
        Some(k) => save_admin_context(context_name, &advertise.to_string(), k),
        None => Err(Error::unavailable(
            "the daemon returned no api_key; no context was saved",
        )),
    };
    match key {
        Some(k) if !g.json => {
            println!("cluster         {name} (id {})", col(&v, "/cluster_id"));
            println!("machine         {} at {advertise}", col(&v, "/machine"));
            // Whole: a cut fingerprint can't be compared with anything.
            println!(
                "ca fingerprint  {}",
                str_of(&v, "/ca_fingerprint").unwrap_or("-")
            );
            println!("api key         {k}");
        }
        // Without an `api_key` (a daemon that answers another shape) the whole answer is the
        // only copy of the one-time credential, so it is printed rather than lost.
        // With a link still to come, it is printed with it below.
        _ if link_with.is_none() || !has_key => print_json(&v),
        _ => {}
    }
    match saved {
        Ok(endpoint) => note(
            g,
            format!(
                "The API key is shown once. It is saved as context {context_name:?} ({endpoint}), now the current context; \
                 copy it to other machines with `nca context add {context_name} --endpoint {endpoint} --api-key-stdin`."
            ),
        ),
        Err(e) => eprintln!(
            "warning: {}; store the API key now (`nca context add NAME --endpoint URL --api-key-stdin`)",
            e.message
        ),
    }
    let Some(given) = link_with else {
        return if ended {
            Err(interrupted(
                "the cluster was created and its daemon goes on starting; `nca status` shows it",
            ))
        } else {
            Ok(())
        };
    };
    // The cluster stays whatever comes of the link, and its key was handed out.
    let link = if ended {
        Err(interrupted(format!(
            "the cluster was created and has no link yet; {FINISH} adds it"
        )))
    } else {
        given.link(true, &mut stop).await
    };
    if !g.json {
        return link.map(|link| given.print(&link));
    }
    if has_key {
        v["link"] = link.as_ref().ok().cloned().unwrap_or(Value::Null);
        print_json(&v);
    }
    link.map(drop)
}

/// The machine's host name, which a cluster is called by default.
fn host_name() -> Result<String> {
    std::fs::read_to_string("/proc/sys/kernel/hostname")
        .ok()
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty() && s != "(none)")
        .ok_or_else(|| {
            Error::invalid("this machine has no host name: name the cluster with --name")
        })
}

/// Where other machines reach this one by default: the address its default route sends from,
/// with the port the daemon listens on. A config that says where the daemon is reached, or
/// that it listens on one address only, is followed.
fn own_address(cfg: &NodeConfig) -> Result<SocketAddr> {
    if let Some(address) = cfg.advertise {
        return Ok(address);
    }
    if !cfg.listen.ip().is_unspecified() {
        return Ok(cfg.listen);
    }
    // Nothing is sent: to connect a UDP socket only looks up the route, and no route but the
    // default one leads to this address (RFC 5737, reserved for documentation).
    let source = || -> std::io::Result<SocketAddr> {
        let socket = std::net::UdpSocket::bind("0.0.0.0:0")?;
        socket.connect("192.0.2.1:9")?;
        socket.local_addr()
    };
    match source() {
        Ok(a) if !a.ip().is_loopback() && !a.ip().is_unspecified() => {
            Ok(SocketAddr::new(a.ip(), cfg.listen.port()))
        }
        _ => Err(Error::invalid(
            "this machine has no default route to take its address from: give the address other \
             machines reach it at with --advertise HOST:PORT",
        )),
    }
}

/// Saves `key` for `advertise` as context `name` and makes it current; the endpoint saved.
fn save_admin_context(name: &str, advertise: &str, key: &str) -> Result<String> {
    ApiKey::parse(key)?;
    let endpoint = client::normalize_endpoint(advertise)?;
    let mut all = Contexts::load()?;
    all.contexts.insert(
        name.to_string(),
        Context::new(endpoint.clone(), key.to_string()),
    );
    all.current = Some(name.to_string());
    all.save()?;
    Ok(endpoint)
}

// ───────────────────────────── nca join ─────────────────────────────

/// Read from the actual stdin terminal, including a pseudo-terminal without a controlling
/// tty. Reopen it so nonblocking mode never affects the parent shell. An async read can be
/// cancelled without leaving a background reader waiting for another line after Ctrl-C.
async fn prompt_invitation(stop: &mut Interrupt) -> Result<String> {
    use std::os::fd::AsRawFd;
    use std::os::unix::fs::OpenOptionsExt;
    use tokio::io::unix::AsyncFd;

    let tty = std::fs::OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NONBLOCK | libc::O_NOCTTY)
        .open("/proc/self/fd/0")?;
    // SAFETY: File owns the open descriptor and stays inside AsyncFd. We only read
    // through shared borrows, so the descriptor cannot be closed or replaced.
    let tty = unsafe { AsyncFd::register(tty) }.map_err(|_| {
        Error::invalid("cannot read the terminal: use --invite-file PATH or pipe the invitation")
    })?;
    let mut term = signal(SignalKind::terminate())?;
    let mut hangup = signal(SignalKind::hangup())?;
    let _guard = cert::EchoOff::start(tty.as_raw_fd(), false)?;
    eprintln!(
        "Paste the invitation from nca machine invite and press Enter. Your input is hidden."
    );
    let cancelled = || interrupted("join cancelled before installation");
    let mut line = Vec::new();
    let mut buf = [0; 1024];
    loop {
        let n = tokio::select! {
            biased;
            _ = stop.0.recv() => return Err(cancelled()),
            _ = term.recv() => return Err(cancelled()),
            _ = hangup.recv() => return Err(cancelled()),
            read = tty.async_io(tokio::io::Interest::READABLE, |mut file| file.read(&mut buf)) => read?,
        };
        if n == 0 {
            return Err(cancelled());
        }
        for &byte in &buf[..n] {
            match byte {
                b'\n' | b'\r' => {
                    return String::from_utf8(line).map_err(|_| {
                        Error::invalid("paste a text invitation from nca machine invite")
                    });
                }
                3 | 4 | 26 | 28 => return Err(cancelled()), // Ctrl-C, D, Z, backslash
                8 | 127 => {
                    line.pop();
                }
                21 => line.clear(), // Ctrl-U
                _ if line.len() as u64 >= MAX_STDIN => {
                    return Err(Error::invalid("paste only one invitation"));
                }
                _ => line.push(byte),
            }
        }
    }
}

fn invitation_file(path: &Path) -> Result<String> {
    let unreadable = |e| {
        Error::invalid(format!(
            "check --invite-file PATH: cannot read the invitation: {e}"
        ))
    };
    let file = std::fs::File::open(path).map_err(unreadable)?;
    if file.is_terminal() {
        return Err(Error::invalid(
            "use --invite-file with a private file or omit it to paste the invitation",
        ));
    }
    let mut s = String::new();
    file.take(MAX_STDIN + 1)
        .read_to_string(&mut s)
        .map_err(unreadable)?;
    if s.len() as u64 > MAX_STDIN {
        return Err(Error::invalid(
            "--invite-file must contain only one invitation",
        ));
    }
    Ok(s)
}

/// Submit the machine’s join options over the local Unix socket.
pub async fn join(g: &Global, a: JoinArgs) -> Result<()> {
    let names = admin_sans(&a.api_name)?;
    if let Some(addr) = a.ingress_ready {
        crate::cluster::validate_ready_address(addr)?;
    }
    let reserve = reserve_json(&a.reserve)?
        .unwrap_or_else(|| json!({ "cpu": null, "memory": null, "disk": null }));
    let found = Found::look().await?;
    found.refuse(join_refused)?;
    if a.role.is_some() && !found.supports_join_role {
        return Err(Error::invalid(
            "join --role requires a local daemon running 1.2.10 or later",
        ));
    }
    // Keep normal signal handling through any blocking pipe or file read.
    let input = match a.invite_file.as_deref() {
        Some(path) => Some(invitation_file(path)?),
        None if std::io::stdin().is_terminal() => None,
        None => Some(read_stdin("invitation from nca machine invite")?),
    };
    let mut stop = Interrupt::listen()?;
    let input = match input {
        Some(text) => text,
        None => prompt_invitation(&mut stop).await?,
    };
    let token = input.trim();
    if token.is_empty() {
        return Err(Error::invalid(
            "provide an invitation from nca machine invite",
        ));
    }
    let invite = crate::auth::JoinToken::decode(token).map_err(|_| {
        Error::invalid("invalid invitation: use the full text from nca machine invite")
    })?;
    let peer = a
        .peer
        .or_else(|| invite.peers.first().copied())
        .ok_or_else(|| {
            Error::invalid("this invitation has no address: provide --peer HOST:PORT")
        })?;
    let mut body = json!({
        "peer": peer,
        "token": token,
        "ingress": a.ingress,
        "advertise": a.advertise,
        "reserve": reserve,
        "admin_sans": names,
    });
    if let Some(addr) = a.ingress_ready {
        body["ingress_ready"] = json!(addr);
    }
    if let Some(role) = a.role {
        body["expected_role"] = json!(role);
    }
    let v = enrol(&found, "/v3/local/join", &body, &mut stop)
        .await
        .map_err(|mut error| {
            // A peer's refusal can be relayed verbatim, including its JSON error path.
            for secret in [token, &invite.bearer] {
                error.message = error.message.replace(secret, "***");
                error.path = error.path.map(|p| p.replace(secret, "***"));
            }
            error
        })?;
    let ended = stop.or(wait_enrolled(false)).await.is_none();
    let id = match &v {
        Value::String(s) => s.clone(),
        other => col(other, "/machine|/machine_id|/id"),
    };
    if ended {
        return Err(interrupted(format!(
            "this machine joined as machine {id} and its daemon goes on starting; `nca status` \
             shows it"
        )));
    }
    done(g, format!("joined as machine {id}"), &v);
    Ok(())
}
