//! (1.2.6) The ingress: `nca ingress`, the process that answers ports 80 and 443 of a machine.
//!
//! It is its own process because apps have to answer while the daemon restarts, and because what
//! faces the internet should not run as root. The daemon sends it the whole table over
//! [`protocol`]'s socket ([`client`] is that end); everything else here is the process's own.
//!
//! systemd holds the ports and gives the same sockets to every process, so a new version starts
//! beside the running one: it takes over what the old one knows, serves, and then the old one is
//! told to finish. No connection is lost, whichever of the two accepts it.

mod body;
pub mod client;
mod clock;
mod conn;
mod control;
mod disk;
mod frame;
mod head;
mod path;
mod pool;
pub mod protocol;
mod proxy;
mod serve;
mod sockets;
mod table;
mod tls;
mod trial;
mod wire;

use crate::{Error, Result};
use protocol::{Port, RUN_DIR};
use serve::Door;
use std::collections::BTreeSet;
use std::io;
use std::path::PathBuf;
use std::sync::Arc;
use std::sync::atomic::{AtomicU8, AtomicU64, Ordering};
use std::time::Duration;
use tokio::net::{TcpListener, UnixListener};
use tokio::signal::unix::{SignalKind, signal};
use tokio::sync::{Notify, watch};

/// How long a process that finishes keeps open what is still in use.
const FINISH: Duration = Duration::from_secs(24 * 3600);
/// How long requests get when the process has to end now.
const END: Duration = Duration::from_secs(5);
/// One window, an overlapping wave admitted just before the pause,
/// and its final silence timer (10 + 10 + 3 s), plus transfer.
/// Still below the service's 30 s start limit, leaving time for disk restore.
const TAKE_OVER: Duration = Duration::from_secs(26);

const TIDY: Duration = Duration::from_secs(10);

/// How often the process asks itself whether it still answers. systemd starts it again after
/// `WatchdogSec=` without that (`proxy::units`), with or without the daemon.
const ASK_MYSELF: Duration = Duration::from_secs(15);

/// What a process knows of itself.
pub struct Ingress {
    number: u64,
    ports: BTreeSet<Port>,
    life: Life,
    tables: table::Tables,
    tickets: Arc<tls::Tickets>,
    daemons: Arc<control::Daemons>,
    conns: Arc<conn::Conns>,
    /// When this machine last had no descriptor or port left for a pod.
    short: AtomicU64,
    /// Closes the idle connections to pods now.
    tidy: Notify,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub enum Stage {
    Serving,
    /// Accepts nothing more; what is open goes on.
    Finishing,
    /// Has seconds.
    Ending,
}

/// Only goes forward.
pub struct Life {
    /// The same as in `changed`, for each request to read.
    stage: AtomicU8,
    changed: watch::Sender<Stage>,
    /// The loops that accept connections.
    accepting: watch::Sender<usize>,
}

impl Life {
    fn new() -> Self {
        Life {
            stage: AtomicU8::new(Stage::Serving as u8),
            changed: watch::Sender::new(Stage::Serving),
            accepting: watch::Sender::new(0),
        }
    }

    pub fn stage(&self) -> Stage {
        match self.stage.load(Ordering::Acquire) {
            0 => Stage::Serving,
            1 => Stage::Finishing,
            _ => Stage::Ending,
        }
    }

    fn go_to(&self, stage: Stage) {
        self.changed.send_if_modified(|now| {
            let later = stage > *now;
            if later {
                *now = stage;
                self.stage.store(stage as u8, Ordering::Release);
            }
            later
        });
    }

    /// Returns once the process is at least there.
    pub async fn reached(&self, stage: Stage) {
        let mut changed = self.changed.subscribe();
        // The sender lives as long as `self`.
        let _ = changed.wait_for(|now| *now >= stage).await;
    }
}

impl Ingress {
    /// Returns when nothing more is accepted and the next process may write to disk.
    async fn finish(self: &Arc<Self>) {
        self.tables.trials.retire();
        self.life.go_to(Stage::Finishing);
        let mut accepting = self.life.accepting.subscribe();
        let _ = accepting.wait_for(|loops| *loops == 0).await;
        let me = self.clone();
        let _ = tokio::task::spawn_blocking(move || me.tables.stop_writing()).await;
    }

    /// Closes the connections to pods that nobody has used for a while.
    async fn care(self: Arc<Self>) {
        loop {
            let every = tokio::time::timeout(TIDY, self.tidy.notified());
            let all = every.await.is_ok();
            let me = self.clone();
            let tidy = move || {
                for pod in me.tables.pods() {
                    pod.tidy(all);
                }
                if me.conns.fallen() {
                    give_back_memory();
                }
            };
            let _ = tokio::task::spawn_blocking(tidy).await;
        }
    }
}

/// Tells systemd that the process works, as long as it answers on its own socket as it would
/// answer the daemon.
async fn watch_myself(number: u64) {
    loop {
        tokio::time::sleep(ASK_MYSELF).await;
        match client::hello(number).await {
            Ok(_) => sockets::notify("WATCHDOG=1"),
            Err(e) => tracing::warn!(error = %e, "this process does not answer itself"),
        }
    }
}

/// Tells systemd that the process has started.
pub fn ready() {
    sockets::notify("READY=1");
}

/// The allocator keeps what is freed, for each thread apart: after a crowd has left, the process
/// would stay as large as the crowd made it.
fn give_back_memory() {
    // Safety: it takes no pointer, and may run beside everything else that allocates.
    #[cfg(target_env = "gnu")]
    unsafe {
        libc::malloc_trim(0);
    }
}

/// `nca ingress --number N`. Returns when it has finished what was open, or an error if it can't
/// start: then the process before it was never disturbed.
pub async fn run(number: u64) -> Result<()> {
    let descriptors = sockets::descriptors();
    let ports = sockets::given()?;
    let mut term = signal(SignalKind::terminate())?;
    let mut int = signal(SignalKind::interrupt())?;
    let ingress = Arc::new(Ingress {
        number,
        ports: ports.keys().copied().collect(),
        life: Life::new(),
        tables: table::Tables::new(disk::Disk::new(number)),
        tickets: Arc::new(tls::Tickets::new()),
        daemons: Arc::default(),
        conns: conn::Conns::new(descriptors, sockets::memory()),
        short: AtomicU64::new(0),
        tidy: Notify::new(),
    });
    let configs = tls::Configs::new(ingress.tickets.clone());
    let configs = Arc::new(configs.map_err(|e| Error::internal(e.to_string()))?);
    // A live control connection keeps the predecessor off new trials.
    let _predecessor = take_over(&ingress).await?;
    let me = ingress.clone();
    tokio::task::spawn_blocking(move || {
        if let (Some(table), certificates) = disk::read() {
            let loaded = me.tables.restore(table, certificates);
            tracing::info!(table = loaded.number, "the last table is in use");
        }
    })
    .await
    .map_err(|e| Error::internal(e.to_string()))?;

    let control = listen(protocol::control_socket(number))?;
    let check = listen(protocol::https_socket(number))?;
    tokio::spawn(control::serve(ingress.clone(), control));
    tokio::spawn(control::tell_trials(ingress.clone()));
    tokio::spawn(ingress.clone().care());
    serve::open(&ingress, configs.clone(), Door::Check(check));
    for (port, socket) in ports {
        let door = Door::Port(port, TcpListener::from_std(socket)?);
        serve::open(&ingress, configs.clone(), door);
    }
    ingress.tables.trials.installed(true);
    tracing::info!(number, version = crate::VERSION, ports = ?ingress.ports, "nca ingress started");
    sockets::notify("READY=1");
    tokio::spawn(watch_myself(number));

    tokio::select! {
        _ = term.recv() => {}
        _ = int.recv() => {}
        _ = async {
            ingress.life.reached(Stage::Finishing).await;
            tracing::info!(number, "finishing: a newer process serves");
            let _ = tokio::time::timeout(FINISH, ingress.conns.all_ended()).await;
        } => {}
    }
    sockets::notify("STOPPING=1");
    ingress.finish().await;
    ingress.life.go_to(Stage::Ending);
    ingress.conns.close_all();
    let _ = tokio::time::timeout(END, ingress.conns.all_ended()).await;
    for socket in [
        protocol::control_socket(number),
        protocol::https_socket(number),
    ] {
        let _ = std::fs::remove_file(socket);
    }
    tracing::info!(number, "nca ingress ended");
    Ok(())
}

/// Asks the newest process before this one that answers, and removes the sockets of those that
/// are gone.
async fn take_over(ingress: &Ingress) -> Result<Option<client::Client>> {
    for number in client::processes().unwrap_or_default().into_iter().rev() {
        if number >= ingress.number {
            continue;
        }
        let socket = protocol::control_socket(number);
        if let Err(e) = std::os::unix::net::UnixStream::connect(&socket)
            && e.kind() == io::ErrorKind::ConnectionRefused
        {
            let _ = std::fs::remove_file(socket);
            let _ = std::fs::remove_file(protocol::https_socket(number));
            continue;
        }
        // A live predecessor can hold the only copy of a veto. If it
        // cannot hand off, leave it serving and let the switch retry.
        let (client, taken) = tokio::time::timeout(TAKE_OVER, client::Client::take_over(number))
            .await
            .map_err(|_| Error::unavailable("ingress handover timed out"))??;
        ingress.tickets.take_over(&taken.ticket_keys);
        ingress.tables.take_over(taken.activity);
        ingress.tables.trials.take_over(taken.trials, taken.history);
        return Ok(Some(client));
    }
    Ok(None)
}

fn listen(path: PathBuf) -> Result<UnixListener> {
    // systemd makes it; elsewhere nobody else may have.
    use std::os::unix::fs::DirBuilderExt;
    std::fs::DirBuilder::new()
        .recursive(true)
        .mode(0o700)
        .create(RUN_DIR)?;
    match std::fs::remove_file(&path) {
        Err(e) if e.kind() != io::ErrorKind::NotFound => return Err(e.into()),
        _ => {}
    }
    UnixListener::bind(&path)
        .map_err(|e| Error::internal(format!("cannot listen on {}: {e}", path.display())))
}
