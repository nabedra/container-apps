//! THROWAWAY in this form; the product gets it as `head.rs`. Stands between a client's HTTP/1
//! connection and hyper: finds where each request begins and ends by the strict rules alone, and
//! lets hyper see nothing else. What hyper repairs in silence (a length beside `chunked`, a bare
//! line feed) is refused here. A refused head reaches hyper as an empty request, and the service
//! answers it with [`Head::refuse`]: so the answer comes after those of the requests before it.
#![allow(clippy::all)]

use bytes::{Buf, BytesMut};
use std::collections::VecDeque;
use std::io;
use std::pin::Pin;
use std::sync::{Arc, Mutex};
use std::task::{Context, Poll, Waker, ready};
use std::time::Duration;
use tokio::io::{AsyncRead, AsyncWrite, ReadBuf};
use tokio::time::Instant;

const MAX_HEAD: usize = (1 << 20) + 4096;
const HEAD_TIME: Duration = Duration::from_secs(60);
const IDLE_TIME: Duration = Duration::from_secs(300);
const STAND_IN: &[u8] = b"GET / HTTP/1.1\r\nHost: refused\r\nConnection: close\r\n\r\n";

#[derive(Clone, Copy, Debug, Default)]
pub struct Head {
    pub refuse: Option<u16>,
}

/// Between the gate and the service of one connection.
#[derive(Default)]
pub struct Shared {
    heads: VecDeque<Head>,
    busy: usize,
    idle_since: Option<Instant>,
    /// After a request to upgrade: `Some(true)` when the connection is no longer HTTP.
    upgraded: Option<bool>,
    waiting: Option<Waker>,
}
pub type Link = Arc<Mutex<Shared>>;

/// The service took a request: its head, and what ends it.
pub fn begin(link: &Link) -> (Head, Busy) {
    let mut s = link.lock().unwrap();
    s.busy += 1;
    (s.heads.pop_front().unwrap_or_default(), Busy(link.clone()))
}
pub struct Busy(Link);
impl Drop for Busy {
    fn drop(&mut self) {
        let mut s = self.0.lock().unwrap();
        s.busy -= 1;
        s.idle_since = Some(Instant::now());
    }
}
pub fn decide(link: &Link, upgraded: bool) {
    let mut s = link.lock().unwrap();
    s.upgraded = Some(upgraded);
    if let Some(w) = s.waiting.take() {
        w.wake();
    }
}

enum Phase {
    Head,
    Length(u64),
    Chunked(Chunk),
    /// Asked to upgrade; nothing more is read as HTTP before the service has decided.
    Hold,
    Open,
}
#[derive(Clone, Copy)]
enum Chunk {
    Size {
        value: u64,
        digits: u8,
        line: u32,
        extension: bool,
        cr: bool,
    },
    Data(u64),
    End(u8),
    Trailer {
        line: u32,
        total: u32,
        cr: bool,
    },
}
const SIZE: Chunk = Chunk::Size {
    value: 0,
    digits: 0,
    line: 0,
    extension: false,
    cr: false,
};

pub struct Gate<I> {
    io: I,
    link: Link,
    buf: BytesMut,
    /// The first bytes of `buf` that hyper may have.
    free: usize,
    /// Where the search for the end of the head goes on.
    seen: usize,
    phase: Phase,
    began: Instant,
    timer: Option<Pin<Box<tokio::time::Sleep>>>,
    over: bool,
}

impl<I> Gate<I> {
    pub fn new(io: I) -> (Self, Link) {
        let link = Link::default();
        let gate = Gate {
            io,
            link: link.clone(),
            buf: BytesMut::new(),
            free: 0,
            seen: 0,
            phase: Phase::Head,
            began: Instant::now(),
            timer: None,
            over: false,
        };
        (gate, link)
    }

    fn head(&mut self) -> bool {
        let from = self.seen.saturating_sub(1);
        let mut at = from;
        // An empty line ends the head, with or without its carriage return: a head that uses bare
        // line feeds has to end somewhere to be refused.
        let end = loop {
            let Some(n) = memchr(b'\n', &self.buf[at..]) else {
                break None;
            };
            let lf = at + n;
            match &self.buf[lf + 1..] {
                [b'\n', ..] => break Some(lf + 2),
                [b'\r', b'\n', ..] => break Some(lf + 3),
                [] | [b'\r'] => {
                    self.seen = lf + 1;
                    break None;
                }
                _ => at = lf + 1,
            }
            self.seen = at;
        };
        let refuse = match end {
            None if self.buf.len() > MAX_HEAD => Some(431),
            None => return false,
            Some(end) => match check(&self.buf[..end]) {
                Ok((phase, escape)) => {
                    self.phase = phase;
                    self.free = end;
                    if escape {
                        self.free = self.escape(end);
                    }
                    None
                }
                Err(status) => Some(status),
            },
        };
        self.seen = 0;
        if refuse.is_some() {
            self.buf.clear();
            self.buf.extend_from_slice(STAND_IN);
            self.free = STAND_IN.len();
            self.over = true;
        }
        self.link.lock().unwrap().heads.push_back(Head { refuse });
        true
    }

    /// Writes the characters of the target that hyper refuses and browsers' lesser cousins send as
    /// escapes, as Caddy does.
    fn escape(&mut self, end: usize) -> usize {
        let line = memchr(b'\r', &self.buf[..end]).unwrap_or(end);
        let mut out = BytesMut::with_capacity(self.buf.len() + 32);
        for &b in &self.buf[..line] {
            match b {
                b'"' | b'<' | b'>' | b'`' => out.extend_from_slice(format!("%{b:02X}").as_bytes()),
                b => out.extend_from_slice(&[b]),
            }
        }
        let grown = out.len() - line;
        out.extend_from_slice(&self.buf[line..]);
        self.buf = out;
        end + grown
    }

    fn late(&mut self, cx: &mut Context<'_>) -> bool {
        loop {
            let now = Instant::now();
            let at = if !self.buf.is_empty() {
                self.began + HEAD_TIME
            } else {
                let s = self.link.lock().unwrap();
                if s.busy > 0 {
                    now + IDLE_TIME
                } else {
                    s.idle_since.unwrap_or(self.began) + IDLE_TIME
                }
            };
            if at <= now {
                return true;
            }
            let timer = self
                .timer
                .get_or_insert_with(|| Box::pin(tokio::time::sleep_until(at)));
            // An earlier one just asks again: moving it for each request would cost more.
            if timer.deadline() > at {
                timer.as_mut().reset(at);
            }
            if timer.as_mut().poll(cx).is_pending() {
                return false;
            }
            timer.as_mut().reset(at);
        }
    }
}
use std::future::Future;

fn memchr(b: u8, s: &[u8]) -> Option<usize> {
    s.iter().position(|x| *x == b)
}

/// What follows a good head, and whether its target needs escapes; or the status that refuses it.
fn check(head: &[u8]) -> Result<(Phase, bool), u16> {
    let mut lines = head.split(|b| *b == b'\n');
    let mut line = || -> Result<&[u8], u16> {
        let l = lines.next().ok_or(400u16)?;
        let l = l.strip_suffix(b"\r").ok_or(400u16)?;
        if l.iter().any(|b| *b == b'\r' || *b == 0) {
            Err(400)
        } else {
            Ok(l)
        }
    };
    let first = line()?;
    let mut parts = first.split(|b| *b == b' ');
    let (method, target, version) = (
        parts.next().ok_or(400u16)?,
        parts.next().ok_or(400u16)?,
        parts.next().ok_or(400u16)?,
    );
    if parts.next().is_some() || method.is_empty() || target.is_empty() {
        return Err(400);
    }
    let one = match version {
        b"HTTP/1.1" => true,
        b"HTTP/1.0" => false,
        v if v.starts_with(b"HTTP/") => return Err(505),
        _ => return Err(400),
    };
    let path = &target[..target
        .iter()
        .position(|b| *b == b'?')
        .unwrap_or(target.len())];
    for (i, b) in path.iter().enumerate() {
        if *b == b'%'
            && !(path.len() > i + 2
                && path[i + 1].is_ascii_hexdigit()
                && path[i + 2].is_ascii_hexdigit())
        {
            return Err(400);
        }
    }
    let escape = target
        .iter()
        .any(|b| matches!(b, b'"' | b'<' | b'>' | b'`'));
    let (mut length, mut chunked, mut hosts, mut upgrade) = (None, false, 0, false);
    loop {
        let l = line()?;
        if l.is_empty() {
            break;
        }
        let colon = memchr(b':', l).ok_or(400u16)?;
        let (name, value) = (&l[..colon], l[colon + 1..].trim_ascii());
        if name.is_empty() || name[0] == b' ' || name[0] == b'\t' || name[name.len() - 1] == b' ' {
            return Err(400);
        }
        // By length first: no other header pays for the comparison.
        match name.len() {
            4 if name.eq_ignore_ascii_case(b"host") => {
                hosts += 1;
                if !host(value) {
                    return Err(400);
                }
            }
            7 if name.eq_ignore_ascii_case(b"upgrade") => upgrade = one,
            14 if name.eq_ignore_ascii_case(b"content-length") => {
                if value.is_empty() || value.len() > 18 || !value.iter().all(u8::is_ascii_digit) {
                    return Err(400);
                }
                let n = value.iter().fold(0u64, |n, b| n * 10 + u64::from(b - b'0'));
                if length.is_some_and(|l| l != n) {
                    return Err(400);
                }
                length = Some(n);
            }
            17 if name.eq_ignore_ascii_case(b"transfer-encoding") => {
                if !one || chunked {
                    return Err(400);
                }
                if !value.eq_ignore_ascii_case(b"chunked") {
                    return Err(501);
                }
                chunked = true;
            }
            _ => {}
        }
    }
    if hosts > 1 || (one && hosts == 0) || (chunked && length.is_some()) {
        return Err(400);
    }
    let phase = match (chunked, length.unwrap_or(0)) {
        (true, _) => Phase::Chunked(SIZE),
        (false, 0) if upgrade || method == b"CONNECT" => Phase::Hold,
        (false, 0) => Phase::Head,
        (false, n) => Phase::Length(n),
    };
    Ok((phase, escape))
}

fn host(v: &[u8]) -> bool {
    let (name, port) = match v.iter().rposition(|b| *b == b':') {
        Some(i) if v[i + 1..].iter().all(u8::is_ascii_digit) => (&v[..i], &v[i + 1..]),
        _ => (v, &v[..0]),
    };
    let plain = |s: &[u8]| {
        s.iter()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'-' | b'_'))
    };
    let six = |s: &[u8]| {
        s.iter()
            .all(|b| b.is_ascii_hexdigit() || matches!(b, b':' | b'.'))
    };
    !name.is_empty()
        && port.len() <= 5
        && match name.strip_prefix(b"[").and_then(|n| n.strip_suffix(b"]")) {
            Some(n) => six(n),
            None => plain(name),
        }
}

/// How many bytes of `b` belong to the body, and whether it ended there.
fn chunks(c: &mut Chunk, b: &[u8]) -> io::Result<(usize, bool)> {
    let bad = || io::Error::new(io::ErrorKind::InvalidData, "a chunk is malformed");
    let mut i = 0;
    while i < b.len() {
        let x = b[i];
        match c {
            Chunk::Data(n) => {
                let take = (*n).min((b.len() - i) as u64);
                *n -= take;
                i += take as usize;
                if *n == 0 {
                    *c = Chunk::End(0);
                }
                continue;
            }
            Chunk::End(at) => match (*at, x) {
                (0, b'\r') => *at = 1,
                (1, b'\n') => *c = SIZE,
                _ => return Err(bad()),
            },
            Chunk::Size {
                value,
                digits,
                line,
                extension,
                cr,
            } => {
                *line += 1;
                match x {
                    b'\n' if *cr && *digits > 0 => {
                        *c = if *value == 0 {
                            Chunk::Trailer {
                                line: 0,
                                total: 0,
                                cr: false,
                            }
                        } else {
                            Chunk::Data(*value)
                        }
                    }
                    _ if *cr || *line > 16384 => return Err(bad()),
                    b'\r' => *cr = true,
                    b'\n' | 0 => return Err(bad()),
                    _ if *extension => {}
                    b';' | b' ' | b'\t' if *digits > 0 => *extension = true,
                    _ => {
                        let d = (x as char).to_digit(16).ok_or_else(bad)?;
                        *digits += 1;
                        if *digits > 15 {
                            return Err(bad());
                        }
                        *value = *value << 4 | u64::from(d);
                    }
                }
            }
            Chunk::Trailer { line, total, cr } => {
                *total += 1;
                match x {
                    b'\n' if *cr && *line == 0 => return Ok((i + 1, true)),
                    b'\n' if *cr => (*line, *cr) = (0, false),
                    _ if *cr || *total > 65536 => return Err(bad()),
                    b'\r' => *cr = true,
                    b'\n' | 0 => return Err(bad()),
                    _ => *line += 1,
                }
            }
        }
        i += 1;
    }
    Ok((i, false))
}

impl<I: AsyncRead + Unpin> AsyncRead for Gate<I> {
    fn poll_read(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        out: &mut ReadBuf<'_>,
    ) -> Poll<io::Result<()>> {
        let me = &mut *self;
        loop {
            if me.free > 0 {
                let n = me.free.min(out.remaining());
                out.put_slice(&me.buf[..n]);
                me.buf.advance(n);
                me.free -= n;
                if me.buf.is_empty() && me.buf.capacity() > 16384 {
                    me.buf = BytesMut::new();
                }
                return Poll::Ready(Ok(()));
            }
            // Not the end of the input: hyper would drop the answer it has not written yet. It closes
            // the connection itself after an answer with `Connection: close`.
            if me.over {
                return Poll::Pending;
            }
            match &mut me.phase {
                Phase::Head => {
                    if !me.buf.is_empty() && me.head() {
                        continue;
                    }
                    if me.late(cx) {
                        return Poll::Ready(Ok(()));
                    }
                }
                Phase::Length(n) if !me.buf.is_empty() => {
                    me.free = (*n).min(me.buf.len() as u64) as usize;
                    *n -= me.free as u64;
                    if *n == 0 {
                        me.phase = Phase::Head;
                    }
                    continue;
                }
                Phase::Length(n) => {
                    // Straight to hyper: a large body is not copied twice.
                    let mut part = out.take(usize::try_from(*n).unwrap_or(usize::MAX));
                    ready!(Pin::new(&mut me.io).poll_read(cx, &mut part))?;
                    let got = part.filled().len();
                    // Safety: `part` is the unfilled rest of `out`, and its first `got` bytes are filled.
                    unsafe { out.assume_init(got) };
                    out.advance(got);
                    *n -= got as u64;
                    if *n == 0 {
                        me.phase = Phase::Head;
                    }
                    return Poll::Ready(Ok(()));
                }
                Phase::Chunked(c) if !me.buf.is_empty() => {
                    let (n, end) = chunks(c, &me.buf)?;
                    me.free = n;
                    if end {
                        me.phase = Phase::Head;
                    }
                    continue;
                }
                Phase::Chunked(_) => {}
                Phase::Hold => {
                    let mut s = me.link.lock().unwrap();
                    match s.upgraded.take() {
                        Some(true) => me.phase = Phase::Open,
                        Some(false) => me.phase = Phase::Head,
                        None => {
                            s.waiting = Some(cx.waker().clone());
                            return Poll::Pending;
                        }
                    }
                    continue;
                }
                Phase::Open if !me.buf.is_empty() => {
                    me.free = me.buf.len();
                    continue;
                }
                Phase::Open => return Pin::new(&mut me.io).poll_read(cx, out),
            }
            me.buf.reserve(8192);
            let was_empty = me.buf.is_empty();
            let n = ready!(tokio_util_read(Pin::new(&mut me.io), cx, &mut me.buf))?;
            if n == 0 {
                return Poll::Ready(Ok(()));
            }
            if was_empty {
                me.began = Instant::now();
            }
        }
    }
}

fn tokio_util_read<I: AsyncRead>(
    io: Pin<&mut I>,
    cx: &mut Context<'_>,
    buf: &mut BytesMut,
) -> Poll<io::Result<usize>> {
    use bytes::BufMut;
    let n = {
        let dst = buf.chunk_mut();
        let dst = unsafe { dst.as_uninit_slice_mut() };
        let mut r = ReadBuf::uninit(dst);
        ready!(io.poll_read(cx, &mut r))?;
        r.filled().len()
    };
    unsafe { buf.advance_mut(n) };
    Poll::Ready(Ok(n))
}

impl<I: AsyncWrite + Unpin> AsyncWrite for Gate<I> {
    fn poll_write(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        b: &[u8],
    ) -> Poll<io::Result<usize>> {
        Pin::new(&mut self.io).poll_write(cx, b)
    }
    fn poll_write_vectored(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        b: &[io::IoSlice<'_>],
    ) -> Poll<io::Result<usize>> {
        Pin::new(&mut self.io).poll_write_vectored(cx, b)
    }
    fn is_write_vectored(&self) -> bool {
        self.io.is_write_vectored()
    }
    fn poll_flush(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.io).poll_flush(cx)
    }
    fn poll_shutdown(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.io).poll_shutdown(cx)
    }
}
