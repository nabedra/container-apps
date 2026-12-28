//! (1.2.6) A pod and the connections kept open to it.

use super::body::Sent;
use super::clock;
use super::wire::{Gate, Wire};
use hyper::client::conn::http1::{self, SendRequest};
use hyper_util::rt::TokioIo;
use std::io;
use std::net::SocketAddr;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex, MutexGuard};
use std::time::Duration;
use tokio::net::TcpStream;

/// For a pod to take a connection.
const CONNECT: Duration = Duration::from_secs(1);
/// (1.2.12) Who wants to know whether a pod takes connections waits so long, for more who do and
/// until the last process of a pod that just went down is gone.
const TOGETHER: Duration = Duration::from_millis(100);
/// How often a request that waits long asks whether its pod is still there.
const STILL_THERE: Duration = Duration::from_secs(3);
/// How long a connection is kept for the next request (ms), unless the pod says less.
const KEPT: u64 = 60_000;
/// Of the head of an answer. Chrome takes no more either.
const MAX_HEAD: usize = 256 << 10;

pub struct Pod {
    address: SocketAddr,
    /// When it last failed; zero for never.
    failed: AtomicU64,
    /// When an answer of it was last no HTTP.
    unread: AtomicU64,
    /// (1.2.12) When it was last asked for a connection only to know whether it takes one, and
    /// whether it did.
    asked: tokio::sync::Mutex<(u64, bool)>,
    /// In no table any more: nothing is kept.
    gone: AtomicBool,
    /// The one used last is used next, so that the others grow old.
    kept: Mutex<Vec<Kept>>,
}

struct Kept {
    connection: Connection,
    until: u64,
}

/// An open connection to a pod, for one request at a time.
pub struct Connection {
    pub send: SendRequest<Sent>,
    pub gate: Arc<Gate>,
    /// It has served a request before, so the pod may have closed it meanwhile.
    pub kept: bool,
    /// How long the pod keeps it without a request (ms).
    pub patience: u64,
    /// The last answer has come to its end.
    whole: bool,
}

impl Drop for Connection {
    fn drop(&mut self) {
        if !self.whole {
            self.gate.give_up();
        }
    }
}

/// Why there is no connection.
pub enum NoConnection {
    Pod(String),
    /// Nothing is wrong with the pod: this machine has no descriptor or memory left.
    Machine(io::Error),
    /// Nor here: this machine has no port left for this one address.
    Ports(io::Error),
}

impl Pod {
    pub fn new(address: SocketAddr) -> Self {
        Pod {
            address,
            failed: AtomicU64::new(0),
            unread: AtomicU64::new(0),
            asked: tokio::sync::Mutex::default(),
            gone: AtomicBool::new(false),
            kept: Mutex::default(),
        }
    }

    fn kept(&self) -> MutexGuard<'_, Vec<Kept>> {
        self.kept.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// The pod left the table.
    pub fn retire(&self) {
        self.gone.store(true, Ordering::Release);
        self.kept().clear();
    }

    pub fn has_failed(&self, why: &str) {
        let now = clock::now();
        let before = self.failed.swap(now, Ordering::Relaxed);
        // Once, not for each request.
        if now.saturating_sub(before) > 10_000 {
            tracing::warn!(pod = %self.address, why, "a pod failed; others are asked first for 10 s");
        }
    }

    /// The pod works, and what it says to one request can't be passed on.
    pub fn was_unreadable(&self, why: &str) {
        let now = clock::now();
        let before = self.unread.swap(now, Ordering::Relaxed);
        if now.saturating_sub(before) > 10_000 {
            tracing::warn!(pod = %self.address, why, "a pod's answer can't be read");
        }
    }

    pub fn failed_since(&self, when: u64) -> bool {
        self.failed.load(Ordering::Relaxed) > when
    }

    /// (1.2.12) Whether it takes a connection [`TOGETHER`] from now. One try is the answer for all
    /// who ask meanwhile.
    pub async fn takes_connections(&self) -> bool {
        let from = clock::now() + TOGETHER.as_millis() as u64;
        let mut asked = self.asked.lock().await;
        if asked.0 < from {
            tokio::time::sleep(TOGETHER).await;
            let now = clock::now();
            *asked = (now, self.open().await.is_ok());
        }
        asked.1
    }

    /// (1.2.12) Returns once it takes no connection any more. One that it doesn't take is not enough:
    /// a single lost packet does that.
    pub async fn has_gone(&self) {
        while self.takes_connections().await || self.takes_connections().await {
            tokio::time::sleep(STILL_THERE).await;
        }
    }

    async fn open(&self) -> Result<TcpStream, NoConnection> {
        match tokio::time::timeout(CONNECT, TcpStream::connect(self.address)).await {
            Ok(Ok(stream)) => Ok(stream),
            Ok(Err(e)) if is_ours(&e) => Err(NoConnection::Machine(e)),
            Ok(Err(e)) if e.kind() == io::ErrorKind::AddrNotAvailable => {
                Err(NoConnection::Ports(e))
            }
            Ok(Err(e)) => Err(NoConnection::Pod(e.to_string())),
            Err(_) => Err(NoConnection::Pod("no connection within 1 s".into())),
        }
    }

    /// A kept connection, or a new one.
    pub async fn connection(&self) -> Result<Connection, NoConnection> {
        loop {
            // Not in the condition of the loop: the lock would be held during its body.
            let kept = self.kept().pop();
            match kept {
                Some(mut kept) if kept.until > clock::now() && kept.connection.send.is_ready() => {
                    kept.connection.whole = false;
                    return Ok(kept.connection);
                }
                Some(_) => {}
                None => return self.connect(false).await,
            }
        }
    }

    /// `upgrade`: it is for one request that may go over to another protocol.
    pub async fn connect(&self, upgrade: bool) -> Result<Connection, NoConnection> {
        let stream = self.open().await?;
        let pod = |e: &dyn std::fmt::Display| NoConnection::Pod(e.to_string());
        let gate = Arc::<Gate>::default();
        let wire = Wire::new(stream, gate.clone(), upgrade).map_err(|e| pod(&e))?;
        let (send, connection) = http1::Builder::new()
            .title_case_headers(true)
            .allow_obsolete_multiline_headers_in_responses(true)
            .max_headers(super::head::MAX_HEADERS)
            .max_buf_size(MAX_HEAD)
            .handshake(TokioIo::new(wire))
            .await
            .map_err(|e| pod(&e))?;
        // Ends with the connection. What went wrong, the request hears too.
        if upgrade {
            tokio::spawn(connection.with_upgrades());
        } else {
            tokio::spawn(connection);
        }
        let mut connection = Connection {
            send,
            gate,
            kept: false,
            patience: KEPT,
            whole: false,
        };
        connection.send.ready().await.map_err(|e| pod(&e))?;
        Ok(connection)
    }

    /// For the next request, once the pod has all of this one.
    pub fn take_back(self: &Arc<Self>, mut connection: Connection) {
        connection.whole = true;
        if self.gone.load(Ordering::Acquire) || connection.patience == 0 {
            return;
        }
        if connection.send.is_ready() {
            return self.keep(connection);
        }
        // The answer can come before the end of the request.
        let pod = self.clone();
        tokio::spawn(async move {
            if connection.send.ready().await.is_ok() {
                pod.keep(connection);
            }
        });
    }

    fn keep(&self, mut connection: Connection) {
        connection.kept = true;
        connection.gate.listen();
        let until = clock::now() + connection.patience;
        let mut kept = self.kept();
        // Looked at under the lock that `retire` takes after it has said so.
        if !self.gone.load(Ordering::Acquire) {
            kept.push(Kept { connection, until });
        }
    }

    /// Closes the connections whose time is over, or every one that is idle.
    pub fn tidy(&self, all: bool) {
        let now = clock::now();
        let closed: Vec<_> = {
            let mut kept = self.kept();
            kept.extract_if(.., |k| {
                all || k.until <= now || k.connection.send.is_closed()
            })
            .collect()
        };
        drop(closed);
    }
}

/// How long a pod keeps a connection, from its `Keep-Alive: timeout=5`. We let go earlier: a
/// request that is on its way while the pod closes is lost, and only a `GET` can be sent again.
pub fn patience(keep_alive: Option<&hyper::header::HeaderValue>) -> u64 {
    let timeout = keep_alive.and_then(|v| {
        let mut parts = v.to_str().ok()?.split(',');
        parts.find_map(|part| {
            let (name, value) = part.split_once('=')?;
            let named = name.trim().eq_ignore_ascii_case("timeout");
            named.then(|| value.trim().parse::<u64>().ok())?
        })
    });
    match timeout {
        Some(seconds) => {
            let pods = seconds.saturating_mul(1000);
            pods.saturating_sub(1000).max(pods / 2).min(KEPT)
        }
        None => KEPT,
    }
}

/// Errors of `connect` that say nothing about the pod.
fn is_ours(e: &io::Error) -> bool {
    matches!(
        e.raw_os_error(),
        Some(libc::EMFILE | libc::ENFILE | libc::ENOBUFS | libc::ENOMEM | libc::EAGAIN)
    )
}
