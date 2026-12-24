//! (1.2.6) How WebSocket headers are written. `hyper` writes `Sec-Websocket-Key` where everybody
//! else writes `Sec-WebSocket-Key`. The two are the same by the rules, but some programs compare
//! letters.

use std::io;
use std::pin::Pin;
use std::task::{Context, Poll};
use tokio::io::{AsyncRead, AsyncWrite, ReadBuf};

const OURS: &[u8] = b"Sec-Websocket-";
const USUAL: &[u8] = b"Sec-WebSocket-";

/// The head that begins `bytes` with the usual names, if that changes something. As long as before.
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

/// A connection to a pod for one request that asks for another protocol.
pub struct Usual<I> {
    io: I,
    head: bool,
}

impl<I> Usual<I> {
    pub fn new(io: I) -> Self {
        Usual { io, head: true }
    }
}

impl<I: AsyncRead + Unpin> AsyncRead for Usual<I> {
    fn poll_read(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        out: &mut ReadBuf<'_>,
    ) -> Poll<io::Result<()>> {
        Pin::new(&mut self.get_mut().io).poll_read(cx, out)
    }
}

impl<I: AsyncWrite + Unpin> AsyncWrite for Usual<I> {
    fn poll_write(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        bytes: &[u8],
    ) -> Poll<io::Result<usize>> {
        let me = self.get_mut();
        let head = if me.head { usual(bytes) } else { None };
        let wrote = Pin::new(&mut me.io).poll_write(cx, head.as_deref().unwrap_or(bytes));
        if let Poll::Ready(Ok(_)) = wrote {
            me.head = false;
        }
        wrote
    }

    fn poll_flush(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.get_mut().io).poll_flush(cx)
    }

    fn poll_shutdown(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.get_mut().io).poll_shutdown(cx)
    }
}
