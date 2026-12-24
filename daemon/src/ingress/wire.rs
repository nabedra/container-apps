//! (1.2.6) What lies between `hyper` and a socket: [`Gate`] holds back a body whose reader is slow,
//! and [`Wire`] is the connection to a pod.

use super::{clock, sockets};
use futures_util::task::AtomicWaker;
use std::io;
use std::pin::Pin;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::task::{Context, Poll, ready};
use tokio::io::{AsyncRead, AsyncWrite, ReadBuf};
use tokio::net::TcpStream;

/// What is read of a body at once. `hyper` doubles its buffer after a read that fills it, up to the
/// longest head it takes, and that times the visitors who stop reading would be all the memory. One
/// byte less than a buffer never fills it. A smaller buffer makes large files slower.
pub const AT_ONCE: usize = (64 << 10) - 1;

/// Shut while the socket takes nothing more. `hyper` would go on and collect up to a megabyte of
/// the body for a reader that doesn't read.
#[derive(Default)]
pub struct Gate {
    shut: AtomicBool,
    waker: AtomicWaker,
    /// Something of an answer has come, so the pod has the request.
    heard: AtomicBool,
    /// Nobody waits for the rest of the answer.
    given_up: AtomicBool,
    /// When the pod's side had all of the request ([`clock::now`]); zero for not yet.
    sent: AtomicU64,
}

impl Gate {
    /// Ready when the next part of the body may come.
    pub fn poll(&self, cx: &mut Context<'_>) -> Poll<()> {
        if !self.shut.load(Ordering::Acquire) {
            return Poll::Ready(());
        }
        self.waker.register(cx.waker());
        if self.shut.load(Ordering::Acquire) {
            Poll::Pending
        } else {
            Poll::Ready(())
        }
    }

    pub fn heard(&self) -> bool {
        self.heard.load(Ordering::Acquire)
    }

    /// For the next request on the same connection.
    pub fn listen(&self) {
        self.heard.store(false, Ordering::Release);
        self.sent.store(0, Ordering::Release);
    }

    /// The last of the body went out.
    pub fn sent_all(&self) {
        self.sent.store(clock::now(), Ordering::Release);
    }

    pub fn sent(&self) -> Option<u64> {
        Some(self.sent.load(Ordering::Acquire)).filter(|at| *at > 0)
    }

    pub fn give_up(&self) {
        self.given_up.store(true, Ordering::Release);
    }

    /// To be told of the result of each write.
    pub fn wrote<T>(&self, result: Poll<T>) -> Poll<T> {
        let shut = result.is_pending();
        if self.shut.load(Ordering::Relaxed) != shut {
            self.shut.store(shut, Ordering::Release);
            if !shut {
                self.waker.wake();
            }
        }
        result
    }
}

/// Reads at most `most` bytes into `out`, and says how many.
pub fn read(
    io: impl AsyncRead + Unpin,
    cx: &mut Context<'_>,
    out: &mut ReadBuf<'_>,
    most: usize,
) -> Poll<io::Result<usize>> {
    let mut io = io;
    let mut part = out.take(most);
    match Pin::new(&mut io).poll_read(cx, &mut part) {
        Poll::Ready(Ok(())) => {}
        Poll::Ready(Err(e)) => return Poll::Ready(Err(e)),
        Poll::Pending => return Poll::Pending,
    }
    let read = part.filled().len();
    // Safety: `part` is the unfilled rest of `out`, and its first `read` bytes are filled.
    unsafe { out.assume_init(read) };
    out.advance(read);
    Poll::Ready(Ok(read))
}

const OURS: &[u8] = b"Sec-Websocket-";
const USUAL: &[u8] = b"Sec-WebSocket-";

/// The head that begins `bytes` with WebSocket headers as everybody writes them, if `hyper` wrote
/// them in another way. The two are the same by the rules, but some programs compare letters.
pub fn usual(bytes: &[u8]) -> Option<Vec<u8>> {
    let mut head = None;
    let mut at = 0;
    while let Some(line) = bytes[at..].iter().position(|b| *b == b'\n') {
        at += line + 1;
        if bytes[at..].starts_with(b"\r\n") {
            break;
        }
        if bytes[at..].starts_with(OURS) {
            head.get_or_insert_with(|| bytes.to_vec())[at..at + USUAL.len()].copy_from_slice(USUAL);
        }
    }
    head
}

/// A connection to a pod.
pub struct Wire {
    io: TcpStream,
    gate: Arc<Gate>,
    /// For one request that asks for another protocol, and whether its head is still to come.
    upgrade: bool,
    head: bool,
    /// The pod takes nothing more. That is no failure yet: it may have answered before it closed,
    /// as one does that refuses an upload. What it has said is still to be read, and after that
    /// comes the end, or the error.
    deaf: bool,
}

impl Wire {
    pub fn new(io: TcpStream, gate: Arc<Gate>, upgrade: bool) -> io::Result<Self> {
        io.set_nodelay(true)?;
        if upgrade {
            sockets::keep_alive(&io)?;
        }
        Ok(Wire {
            io,
            gate,
            upgrade,
            head: upgrade,
            deaf: false,
        })
    }

    fn wrote(&mut self, result: Poll<io::Result<usize>>, all: usize) -> Poll<io::Result<usize>> {
        self.head &= result.is_pending();
        match self.gate.wrote(result) {
            Poll::Ready(Err(_)) if !self.upgrade => {
                self.deaf = true;
                Poll::Ready(Ok(all))
            }
            result => result,
        }
    }
}

impl Drop for Wire {
    /// One that ends in the middle of a request gives its port back. All others say goodbye: some
    /// servers log an error when a connection doesn't.
    fn drop(&mut self) {
        if !self.upgrade && self.gate.given_up.load(Ordering::Acquire) {
            let _ = sockets::frees_its_port(&self.io);
        }
    }
}

impl AsyncRead for Wire {
    fn poll_read(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        out: &mut ReadBuf<'_>,
    ) -> Poll<io::Result<()>> {
        let me = self.get_mut();
        let read = ready!(read(&mut me.io, cx, out, AT_ONCE))?;
        if read > 0 && !me.gate.heard() {
            me.gate.heard.store(true, Ordering::Release);
        }
        Poll::Ready(Ok(()))
    }
}

impl AsyncWrite for Wire {
    fn poll_write(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        bytes: &[u8],
    ) -> Poll<io::Result<usize>> {
        let me = self.get_mut();
        if me.deaf {
            return Poll::Ready(Ok(bytes.len()));
        }
        let head = if me.head { usual(bytes) } else { None };
        let result = Pin::new(&mut me.io).poll_write(cx, head.as_deref().unwrap_or(bytes));
        me.wrote(result, bytes.len())
    }

    fn poll_write_vectored(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        bytes: &[io::IoSlice<'_>],
    ) -> Poll<io::Result<usize>> {
        let me = self.get_mut();
        let all = bytes.iter().map(|b| b.len()).sum();
        if me.deaf {
            return Poll::Ready(Ok(all));
        }
        let result = Pin::new(&mut me.io).poll_write_vectored(cx, bytes);
        me.wrote(result, all)
    }

    fn is_write_vectored(&self) -> bool {
        // Its head has to come in one piece.
        !self.upgrade
    }

    fn poll_flush(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.get_mut().io).poll_flush(cx)
    }

    fn poll_shutdown(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        let me = self.get_mut();
        if me.deaf {
            return Poll::Ready(Ok(()));
        }
        Pin::new(&mut me.io).poll_shutdown(cx)
    }
}
