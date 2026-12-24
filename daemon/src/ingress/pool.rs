//! (1.2.6) A pod and the connections kept open to it.

use super::body::Sent;
use super::names::Usual;
use super::{clock, sockets};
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
/// How long a connection is kept for the next request (ms), unless the pod says less.
const KEPT: u64 = 60_000;
/// Of one answer, for the pod's name and values.
const MAX_HEAD: usize = 1 << 20;

pub struct Pod {
    address: SocketAddr,
    /// When it last failed; zero for never.
    failed: AtomicU64,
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
    /// It has served a request before, so the pod may have closed it meanwhile.
    pub kept: bool,
    /// How long the pod keeps it without a request (ms).
    pub patience: u64,
}

/// Why there is no connection.
pub enum NoConnection {
    Pod(String),
    /// Nothing is wrong with the pod: this machine has no descriptor, port or memory left.
    Machine(io::Error),
}

impl Pod {
    pub fn new(address: SocketAddr) -> Self {
        Pod {
            address,
            failed: AtomicU64::new(0),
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

    pub fn failed_since(&self, when: u64) -> bool {
        self.failed.load(Ordering::Relaxed) > when
    }

    /// A kept connection, or a new one.
    pub async fn connection(&self) -> Result<Connection, NoConnection> {
        loop {
            // Not in the condition of the loop: the lock would be held during its body.
            let kept = self.kept().pop();
            match kept {
                Some(kept) if kept.until > clock::now() && kept.connection.send.is_ready() => {
                    return Ok(kept.connection);
                }
                Some(_) => {}
                None => return self.connect(false).await,
            }
        }
    }

    /// `upgrade`: it is for one request that may go over to another protocol.
    pub async fn connect(&self, upgrade: bool) -> Result<Connection, NoConnection> {
        let stream = match tokio::time::timeout(CONNECT, TcpStream::connect(self.address)).await {
            Ok(Ok(stream)) => stream,
            Ok(Err(e)) if is_ours(&e) => return Err(NoConnection::Machine(e)),
            Ok(Err(e)) => return Err(NoConnection::Pod(e.to_string())),
            Err(_) => return Err(NoConnection::Pod("no connection within 1 s".into())),
        };
        let pod = |e: &dyn std::fmt::Display| NoConnection::Pod(e.to_string());
        stream.set_nodelay(true).map_err(|e| pod(&e))?;
        let mut http = http1::Builder::new();
        http.title_case_headers(true)
            .allow_obsolete_multiline_headers_in_responses(true)
            .max_headers(super::head::MAX_HEADERS)
            .max_buf_size(MAX_HEAD);
        // The task ends with the connection. What went wrong, the request hears too.
        let send = if upgrade {
            sockets::keep_alive(&stream).map_err(|e| pod(&e))?;
            let stream = TokioIo::new(Usual::new(stream));
            let (send, connection) = http.handshake(stream).await.map_err(|e| pod(&e))?;
            tokio::spawn(connection.with_upgrades());
            send
        } else {
            let stream = TokioIo::new(stream);
            let (send, connection) = http.handshake(stream).await.map_err(|e| pod(&e))?;
            tokio::spawn(connection);
            send
        };
        let mut connection = Connection {
            send,
            kept: false,
            patience: KEPT,
        };
        connection.send.ready().await.map_err(|e| pod(&e))?;
        Ok(connection)
    }

    /// For the next request, once the pod has all of this one.
    pub fn take_back(self: &Arc<Self>, mut connection: Connection) {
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
        Some(
            libc::EMFILE
                | libc::ENFILE
                | libc::ENOBUFS
                | libc::ENOMEM
                | libc::EADDRNOTAVAIL
                | libc::EAGAIN
        )
    )
}
