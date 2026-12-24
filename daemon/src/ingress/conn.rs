//! (1.2.6) The connections of visitors: how many there may be, which ones are idle, and how one is
//! told to end.
//!
//! There is no limit to configure. The process may open so many descriptors, and each visitor may
//! need one more for a pod: so visitors get half, less a few for everything else. And idle visitors
//! get half of the memory. At that point
//! the connections that have been idle longest are closed, and while none is, new ones wait in the
//! socket.

use super::clock;
use super::wire::Gate;
use futures_util::task::AtomicWaker;
use std::collections::HashMap;
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex, MutexGuard, Weak};
use std::task::{Context, Waker};
use std::time::Duration;
use tokio::sync::watch;

/// Descriptors for sockets, files and the daemon.
const OTHERS: usize = 200;
/// The memory of an idle connection over TLS, rounded up.
const IDLE: usize = 48 << 10;

pub struct Conns {
    open: Mutex<HashMap<u64, Weak<Conn>>>,
    most: usize,
    /// The most that were open at once since [`Conns::fallen`] last said yes.
    peak: AtomicUsize,
    next: AtomicU64,
    /// One has ended.
    ended: watch::Sender<()>,
}

/// One connection. It is open until the last holder drops it: after an upgrade that is whoever
/// copies its bytes.
pub struct Conn {
    id: u64,
    conns: Arc<Conns>,
    /// Requests in progress.
    busy: AtomicUsize,
    /// Since when there are none ([`clock::now`]).
    idle_since: AtomicU64,
    closing: AtomicBool,
    reader: AtomicWaker,
    /// Of the answer to an HTTP/1 visitor.
    pub gate: Gate,
}

/// A request in progress on a connection.
pub struct Busy(Arc<Conn>);

impl Conns {
    pub fn new(descriptors: usize, memory: usize) -> Arc<Self> {
        Arc::new(Conns {
            open: Mutex::default(),
            most: (descriptors / 2)
                .saturating_sub(OTHERS)
                .min(memory / 2 / IDLE)
                .max(64),
            peak: AtomicUsize::new(0),
            next: AtomicU64::new(0),
            ended: watch::Sender::new(()),
        })
    }

    fn open(&self) -> MutexGuard<'_, HashMap<u64, Weak<Conn>>> {
        self.open.lock().unwrap_or_else(|e| e.into_inner())
    }

    pub fn enter(self: &Arc<Self>) -> Arc<Conn> {
        let conn = Arc::new(Conn {
            id: self.next.fetch_add(1, Ordering::Relaxed),
            conns: self.clone(),
            busy: AtomicUsize::new(0),
            idle_since: AtomicU64::new(clock::now()),
            closing: AtomicBool::new(false),
            reader: AtomicWaker::new(),
            gate: Gate::default(),
        });
        let mut open = self.open();
        open.insert(conn.id, Arc::downgrade(&conn));
        self.peak.fetch_max(open.len(), Ordering::Relaxed);
        drop(open);
        conn
    }

    /// Whether most of many connections have ended since this was last true.
    pub fn fallen(&self) -> bool {
        let open = self.open().len();
        let fallen = self.peak.load(Ordering::Relaxed) > 2 * open + 1000;
        if fallen {
            self.peak.store(open, Ordering::Relaxed);
        }
        fallen
    }

    /// Returns when there is room for one more.
    pub async fn room(&self) {
        let mut ended = self.ended.subscribe();
        while self.open().len() >= self.most {
            ended.borrow_and_update();
            self.close_idle(self.most / 64 + 1);
            // A connection that becomes idle doesn't tell.
            let _ = tokio::time::timeout(Duration::from_millis(100), ended.changed()).await;
        }
    }

    /// Ends the `count` connections that have been idle longest.
    pub fn close_idle(&self, count: usize) {
        let mut idle = self.all();
        idle.retain(|c| c.idle().is_some());
        if count < idle.len() {
            idle.select_nth_unstable_by_key(count, |c| c.idle_since.load(Ordering::Relaxed));
            idle.truncate(count);
        }
        for conn in idle {
            conn.close();
        }
    }

    /// Asks every connection to end: an idle one now, another with its next answer.
    pub fn close_all(&self) {
        for conn in self.all() {
            conn.close();
        }
    }

    /// To be dropped without the lock: the last holder of a connection takes it.
    fn all(&self) -> Vec<Arc<Conn>> {
        self.open().values().filter_map(Weak::upgrade).collect()
    }

    pub async fn all_ended(&self) {
        let mut ended = self.ended.subscribe();
        while !self.open().is_empty() {
            let _ = ended.changed().await;
        }
    }
}

impl Drop for Conn {
    fn drop(&mut self) {
        self.conns.open().remove(&self.id);
        self.conns.ended.send_replace(());
    }
}

impl Conn {
    pub fn busy(self: &Arc<Self>) -> Busy {
        self.busy.fetch_add(1, Ordering::Relaxed);
        Busy(self.clone())
    }

    /// Since when no request is in progress.
    pub fn idle(&self) -> Option<u64> {
        (self.busy.load(Ordering::Acquire) == 0).then(|| self.idle_since.load(Ordering::Relaxed))
    }

    fn close(&self) {
        self.closing.store(true, Ordering::Release);
        self.wake();
    }

    /// Lets the task that reads look again.
    pub fn wake(&self) {
        self.reader.wake();
    }

    pub fn closing(&self) -> bool {
        self.closing.load(Ordering::Acquire)
    }

    /// Wakes the task that reads when the connection should end. Look at [`Self::closing`] after
    /// this.
    pub fn listen(&self, waker: &Waker) {
        self.reader.register(waker);
    }

    pub async fn closed(&self) {
        std::future::poll_fn(|cx: &mut Context<'_>| {
            self.listen(cx.waker());
            if self.closing() {
                std::task::Poll::Ready(())
            } else {
                std::task::Poll::Pending
            }
        })
        .await;
    }
}

impl Busy {
    pub fn gate(&self) -> &Gate {
        &self.0.gate
    }
}

impl Drop for Busy {
    fn drop(&mut self) {
        self.0.idle_since.store(clock::now(), Ordering::Relaxed);
        self.0.busy.fetch_sub(1, Ordering::Release);
    }
}
