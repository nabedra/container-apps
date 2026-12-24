//! (1.2.6) The strict reader between a visitor's HTTP/1 connection and `hyper`.
//!
//! `hyper` reads HTTP, and repairs some of what is broken in silence: a length beside `chunked`, a
//! bare line feed. Repaired or not, two programs could disagree on where such a request ends, and
//! that is how one request is smuggled inside another. So this reader finds where each request
//! begins and ends by the strict rules alone, and `hyper` sees nothing past that: both have to
//! agree. A refused head reaches `hyper` as an empty request that the service answers with
//! [`Head::refuse`], so the answer comes after those of the requests before it.
//!
//! It also keeps the time limits, because `hyper`'s own runs while a kept connection is idle.

use super::conn::Conn;
use super::wire::{self, AT_ONCE};
use bytes::{Buf, BufMut, BytesMut};
use std::collections::VecDeque;
use std::future::Future;
use std::io;
use std::pin::Pin;
use std::sync::{Arc, Mutex, MutexGuard};
use std::task::{Context, Poll, ready};
use std::time::Duration;
use tokio::io::{AsyncRead, AsyncWrite, ReadBuf};
use tokio::time::{Instant, Sleep};

/// Of a request, over HTTP/1 and HTTP/2, its first line included. A visitor can hold that much memory
/// without ever asking for anything. It is far more than a browser sends.
pub const MAX_HEAD: usize = 64 << 10;
/// `hyper` sets aside a place for each of so many names.
pub const MAX_HEADERS: usize = 1000;
/// Empty lines passed over after a `POST`, as the ingress before this one. Some old clients send one
/// after a body (RFC 9112, section 2.2).
const BREAKS: u8 = 2;
/// For a visitor to send a head.
pub const HEAD_TIME: Duration = Duration::from_secs(60);
/// For a connection without a request.
pub const IDLE_TIME: Duration = Duration::from_secs(300);
/// After an answer to a visitor that is still sending. Closing at once would make the kernel reset
/// the connection, and the reset can overtake the answer.
const LINGER: Duration = Duration::from_secs(1);
/// What is read ahead while a request waits for its answer.
const AHEAD: usize = 64 << 10;
const STAND_IN: &[u8] = b"GET / HTTP/1.1\r\nHost: refused\r\nConnection: close\r\n\r\n";

/// Why a request is refused: the status, and what a person reads.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Refused(pub u16, pub &'static str);

pub const BAD: Refused = Refused(400, "400 Bad Request");
const NO_HOST: Refused = Refused(400, "400 Bad Request: missing required Host header");
const BAD_NAME: Refused = Refused(400, "400 Bad Request: invalid header name");
pub const BAD_HOST: Refused = Refused(400, "400 Bad Request: malformed Host header");
pub const HEADERS: Refused = Refused(431, "431 Request Header Fields Too Large");
const ENCODING: Refused = Refused(501, "Unsupported transfer encoding");
const EXPECTS: Refused = Refused(417, "");
const VERSION: Refused = Refused(
    505,
    "505 HTTP Version Not Supported: unsupported protocol version",
);

/// What the service has to know of a request that `hyper` doesn't say.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Head {
    pub refuse: Option<Refused>,
    /// It asks for another protocol, and the reader waits for [`Link::decide`].
    pub upgrade: bool,
}

/// Between the reader and the service of one connection.
#[derive(Default)]
pub struct Link {
    heads: Mutex<VecDeque<Head>>,
    /// Whether the connection goes over to another protocol, once that is decided.
    upgraded: Mutex<Option<bool>>,
}

impl Link {
    /// The head of the request that the service got. In the order in which they were read.
    pub fn next(&self) -> Head {
        lock(&self.heads).pop_front().unwrap_or_default()
    }

    pub fn decide(&self, upgraded: bool, conn: &Conn) {
        *lock(&self.upgraded) = Some(upgraded);
        conn.wake();
    }
}

fn lock<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    mutex.lock().unwrap_or_else(|e| e.into_inner())
}

/// What the next bytes are.
enum Phase {
    Head,
    Length(u64),
    Chunked(Chunk),
    /// Asked for another protocol. Nothing more is taken for HTTP before that is decided.
    Asked,
    /// Another protocol, or nothing that matters.
    Open,
}

pub struct Reader<I> {
    io: I,
    conn: Arc<Conn>,
    link: Arc<Link>,
    buffer: BytesMut,
    /// The first bytes of `buffer` that `hyper` may have.
    free: usize,
    /// Where the search for the end of the head goes on.
    seen: usize,
    phase: Phase,
    /// The first byte of this head, or the connection.
    began: Instant,
    /// A request was read before.
    kept: bool,
    timer: Option<Pin<Box<Sleep>>>,
    /// A head was refused: nothing after it is read.
    refused: bool,
    /// The text of that refusal, until it is written.
    says: Option<&'static str>,
    /// What `hyper` has handed over and the socket hasn't taken yet.
    out: BytesMut,
    /// An answer that may be about a WebSocket is written.
    names: bool,
    /// Empty lines that may still come before this head.
    breaks: u8,
    /// The visitor sends nothing more.
    ended: bool,
    lingers: Option<Pin<Box<Sleep>>>,
}

impl<I: AsyncRead + Unpin> Reader<I> {
    /// `buffer`: what was read of the connection already.
    pub fn new(io: I, conn: Arc<Conn>, buffer: BytesMut) -> (Self, Arc<Link>) {
        let link = Arc::<Link>::default();
        let reader = Reader {
            io,
            conn,
            link: link.clone(),
            buffer,
            free: 0,
            seen: 0,
            phase: Phase::Head,
            began: Instant::now(),
            kept: false,
            timer: None,
            refused: false,
            says: None,
            out: BytesMut::new(),
            names: false,
            breaks: 0,
            ended: false,
            lingers: None,
        };
        (reader, link)
    }

    /// Takes a head from the buffer. False if it isn't whole yet.
    fn head(&mut self) -> bool {
        while self.breaks > 0 {
            match &self.buffer[..] {
                b"" | b"\r" => return false,
                [b'\r', b'\n', ..] => {
                    self.breaks -= 1;
                    self.buffer.advance(2);
                }
                _ => break,
            }
        }
        if self.buffer.is_empty() {
            return false;
        }
        let end = match end_of_head(&self.buffer, &mut self.seen) {
            Some(end) => end,
            None if self.buffer.len() <= MAX_HEAD => return false,
            None => 0,
        };
        let read = if end == 0 || end > MAX_HEAD {
            Err(HEADERS)
        } else {
            check(&self.buffer[..end]).and_then(|read| {
                // What has come of a body is looked at before the pod sees anything of it.
                if let Phase::Chunked(mut chunk) = read.phase {
                    chunk.read(&self.buffer[end..]).map_err(|_| BAD)?;
                }
                Ok(read)
            })
        };
        self.seen = 0;
        self.kept = true;
        self.breaks = 0;
        let head = match read {
            Ok(read) => {
                if self.buffer.starts_with(b"POST ") {
                    self.breaks = BREAKS;
                }
                self.free = end;
                if read.escape {
                    self.free += self.escape(end);
                }
                let upgrade = matches!(read.phase, Phase::Asked);
                self.names = upgrade;
                self.phase = read.phase;
                Head {
                    refuse: None,
                    upgrade,
                }
            }
            Err(refused) => {
                self.buffer.clear();
                self.buffer.extend_from_slice(STAND_IN);
                self.free = STAND_IN.len();
                self.refused = true;
                self.says = Some(refused.1).filter(|text| !text.is_empty());
                Head {
                    refuse: Some(refused),
                    upgrade: false,
                }
            }
        };
        lock(&self.link.heads).push_back(head);
        true
    }

    /// Writes the characters of the target that `hyper` refuses and some clients send as they are
    /// as escapes. Returns by how much the head has grown.
    fn escape(&mut self, end: usize) -> usize {
        let line = find(b'\r', &self.buffer[..end]).unwrap_or(end);
        let query = find(b'?', &self.buffer[..line]).unwrap_or(line);
        let mut out = BytesMut::with_capacity(self.buffer.len() + 32);
        for (at, &byte) in self.buffer[..line].iter().enumerate() {
            if escaped(byte, at < query) {
                let digit = |d: u8| b"0123456789ABCDEF"[usize::from(d & 15)];
                out.extend_from_slice(&[b'%', digit(byte >> 4), digit(byte)]);
            } else {
                out.put_u8(byte);
            }
        }
        let grown = out.len() - line;
        out.extend_from_slice(&self.buffer[line..]);
        self.buffer = out;
        grown
    }

    /// The head of an answer as [`wire::usual`] writes it. What follows a `101` is no head.
    fn usual(&mut self, bytes: &[u8]) -> Option<Vec<u8>> {
        if !bytes.starts_with(b"HTTP/1.") {
            return None;
        }
        self.names = !bytes[8..].starts_with(b" 101");
        wire::usual(bytes)
    }

    /// Whether the visitor has had its time, or the connection should end.
    fn over(&mut self, cx: &mut Context<'_>) -> bool {
        self.conn.listen(cx.waker());
        let idle = self.conn.idle();
        if self.buffer.is_empty() && idle.is_some() && self.conn.closing() {
            return true;
        }
        loop {
            let now = Instant::now();
            let end = match idle {
                None => now + IDLE_TIME,
                Some(since) => {
                    let idle = Duration::from_millis(super::clock::now().saturating_sub(since));
                    let since = now.checked_sub(idle).unwrap_or(now);
                    if !self.buffer.is_empty() || !self.kept {
                        // A head that came early waits for the answer before it.
                        self.began.max(since) + HEAD_TIME
                    } else {
                        since + IDLE_TIME
                    }
                }
            };
            if end <= now {
                return true;
            }
            let timer = self
                .timer
                .get_or_insert_with(|| Box::pin(tokio::time::sleep_until(end)));
            // One that rings too early only asks again: to move it for each request costs more.
            if timer.deadline() > end {
                timer.as_mut().reset(end);
            }
            if timer.as_mut().poll(cx).is_pending() {
                return false;
            }
            timer.as_mut().reset(end);
        }
    }

    /// Reads more into the buffer. False at the end of what the visitor sends.
    fn more(&mut self, cx: &mut Context<'_>) -> Poll<io::Result<bool>> {
        let body = matches!(self.phase, Phase::Chunked(_));
        self.buffer.reserve(if body { AT_ONCE } else { 8192 });
        let first = self.buffer.is_empty();
        // Safety: a `ReadBuf` never uninitialises what it is given, and only `filled` bytes, which
        // are initialised, are added to the buffer's length.
        let read = unsafe {
            let mut space = ReadBuf::uninit(self.buffer.chunk_mut().as_uninit_slice_mut());
            ready!(Pin::new(&mut self.io).poll_read(cx, &mut space))?;
            let read = space.filled().len();
            self.buffer.advance_mut(read);
            read
        };
        if first && matches!(self.phase, Phase::Head) {
            self.began = Instant::now();
        }
        self.ended = read == 0;
        Poll::Ready(Ok(read > 0))
    }
}

/// The length of the head, its empty line included, that `buffer` begins with. The empty line
/// counts with and without a carriage return: a head with bare line feeds has to end somewhere to
/// be refused.
fn end_of_head(buffer: &[u8], seen: &mut usize) -> Option<usize> {
    let mut at = *seen;
    while let Some(found) = find(b'\n', &buffer[at..]) {
        let feed = at + found;
        match &buffer[feed + 1..] {
            [b'\n', ..] => return Some(feed + 2),
            [b'\r', b'\n', ..] => return Some(feed + 3),
            [] | [b'\r'] => {
                *seen = feed;
                return None;
            }
            _ => at = feed + 1,
        }
    }
    *seen = buffer.len();
    None
}

/// Where `byte` is. In blocks that the compiler turns into wide instructions: heads with large
/// cookies are read here.
fn find(byte: u8, bytes: &[u8]) -> Option<usize> {
    let mut blocks = bytes.chunks_exact(32);
    let mut at = 0;
    for block in &mut blocks {
        if block.iter().fold(false, |found, b| found | (*b == byte)) {
            return block.iter().position(|b| *b == byte).map(|n| at + n);
        }
        at += block.len();
    }
    let rest = blocks.remainder().iter().position(|b| *b == byte);
    rest.map(|n| at + n)
}

struct Read {
    phase: Phase,
    /// The target has characters to escape.
    escape: bool,
}

fn escaped(byte: u8, path: bool) -> bool {
    // `hyper` would leave out what follows a `#`.
    matches!(byte, b'"' | b'<' | b'>' | b'`' | b'#')
        || (path && matches!(byte, b'{' | b'}' | b'|' | b'\\' | b'^' | 128..))
}

/// A character of a method or a header's name (RFC 9110, section 5.6.2).
const TOKEN: [bool; 256] = {
    let mut token = [false; 256];
    let mut byte = 0;
    while byte < 128 {
        token[byte] = (byte as u8).is_ascii_alphanumeric();
        byte += 1;
    }
    let others = b"!#$%&'*+-.^_`|~";
    let mut at = 0;
    while at < others.len() {
        token[others[at] as usize] = true;
        at += 1;
    }
    token
};

fn is_token(bytes: &[u8]) -> bool {
    !bytes.is_empty() && bytes.iter().all(|b| TOKEN[usize::from(*b)])
}

/// What follows a good head.
fn check(head: &[u8]) -> Result<Read, Refused> {
    let mut rest = head;
    let mut line = || -> Result<&[u8], Refused> {
        let feed = find(b'\n', rest).ok_or(BAD)?;
        let (line, after) = (&rest[..feed], &rest[feed + 1..]);
        rest = after;
        let line = line.strip_suffix(b"\r").ok_or(BAD)?;
        // No control character but a tab, which a value may have.
        let control = |b: &u8| (*b < b' ' && *b != b'\t') || *b == 127;
        if line.iter().fold(false, |bad, b| bad | control(b)) {
            return Err(BAD);
        }
        Ok(line)
    };
    let mut parts = line()?.split(|b| *b == b' ');
    let (Some(method), Some(target), Some(version), None) =
        (parts.next(), parts.next(), parts.next(), parts.next())
    else {
        return Err(BAD);
    };
    if !is_token(method) || target.is_empty() {
        return Err(BAD);
    }
    // A path, or an address with its scheme. `hyper` takes `9http://` for one.
    let good = match target {
        [b'/', ..] | b"*" => true,
        [a, ..] if a.is_ascii_alphabetic() => target.windows(3).any(|w| w == b"://"),
        _ => false,
    };
    if !good && method != b"CONNECT" {
        return Err(BAD);
    }
    let eleven = match version {
        b"HTTP/1.1" => true,
        b"HTTP/1.0" => false,
        [b'H', b'T', b'T', b'P', b'/', a, b'.', b] if a.is_ascii_digit() && b.is_ascii_digit() => {
            return Err(VERSION);
        }
        _ => return Err(BAD),
    };
    let path = target.split(|b| *b == b'?').next().unwrap_or(target);
    if !escapes_are_whole(path) {
        return Err(BAD);
    }
    let query = path.len();
    let escape = (target.iter().enumerate()).any(|(at, b)| escaped(*b, at < query));

    let (mut length, mut chunked, mut hosts, mut upgrade) = (None, false, 0, false);
    let mut switches = false;
    // What is refused only once the rest is known to be whole.
    let (mut encoding, mut host, mut spaced, mut expects, mut trailer) =
        (true, true, false, false, false);
    let mut headers = 0;
    loop {
        let line = line()?;
        if line.is_empty() {
            break;
        }
        headers += 1;
        if headers > MAX_HEADERS {
            return Err(HEADERS);
        }
        let colon = line.iter().position(|b| *b == b':').ok_or(BAD)?;
        let (name, value) = (&line[..colon], line[colon + 1..].trim_ascii());
        if !is_token(name) {
            // A folded line, or a character that no name has.
            if name.first().is_none_or(|b| *b == b' ')
                || !name.iter().all(|b| *b == b' ' || TOKEN[usize::from(*b)])
            {
                return Err(BAD);
            }
            spaced = true;
            continue;
        }
        // The length first: no other header pays for the comparison.
        match name.len() {
            4 if name.eq_ignore_ascii_case(b"host") => {
                hosts += 1;
                if hosts > 1 {
                    return Err(BAD);
                }
                // An empty one is allowed, and names no app.
                host = value.is_empty() || is_host(value);
            }
            6 if name.eq_ignore_ascii_case(b"expect") => {
                expects |= !value.eq_ignore_ascii_case(b"100-continue");
            }
            7 if name.eq_ignore_ascii_case(b"trailer") => {
                // They say where the message ends, which a trailer can't (RFC 9110, section 6.5.1).
                trailer |= value.split(|b| *b == b',').any(|t| {
                    let t = t.trim_ascii();
                    t.eq_ignore_ascii_case(b"content-length")
                        || t.eq_ignore_ascii_case(b"transfer-encoding")
                        || t.eq_ignore_ascii_case(b"trailer")
                });
            }
            7 if name.eq_ignore_ascii_case(b"upgrade") => upgrade = eleven,
            10 if name.eq_ignore_ascii_case(b"connection") => {
                switches |= value
                    .split(|b| *b == b',')
                    .any(|token| token.trim_ascii().eq_ignore_ascii_case(b"upgrade"));
            }
            14 if name.eq_ignore_ascii_case(b"content-length") => {
                let this = number(value).ok_or(BAD)?;
                // The same twice is allowed (RFC 9110, section 8.6).
                if length.is_some_and(|before| before != this) {
                    return Err(BAD);
                }
                length = Some(this);
            }
            17 if name.eq_ignore_ascii_case(b"transfer-encoding") => {
                if !eleven {
                    return Err(BAD);
                }
                encoding &= !chunked && value.eq_ignore_ascii_case(b"chunked");
                chunked = true;
            }
            _ => {}
        }
    }
    if !encoding {
        return Err(ENCODING);
    }
    if chunked && (length.is_some() || trailer) {
        return Err(BAD);
    }
    if eleven && hosts == 0 {
        return Err(NO_HOST);
    }
    if !host {
        return Err(BAD_HOST);
    }
    if spaced {
        return Err(BAD_NAME);
    }
    if expects {
        return Err(EXPECTS);
    }
    let phase = match (chunked, length.unwrap_or(0)) {
        (true, _) => Phase::Chunked(Chunk::new()),
        (false, 0) if upgrade && switches => Phase::Asked,
        (false, 0) => Phase::Head,
        (false, length) => Phase::Length(length),
    };
    Ok(Read { phase, escape })
}

/// Digits only, and few enough that nobody's number overflows.
fn number(value: &[u8]) -> Option<u64> {
    let digits = !value.is_empty() && value.len() <= 18 && value.iter().all(u8::is_ascii_digit);
    digits.then(|| {
        value
            .iter()
            .fold(0, |n, digit| n * 10 + u64::from(digit - b'0'))
    })
}

fn escapes_are_whole(path: &[u8]) -> bool {
    let mut rest = path;
    while let Some(at) = find(b'%', rest) {
        match &rest[at + 1..] {
            [a, b, after @ ..] if a.is_ascii_hexdigit() && b.is_ascii_hexdigit() => rest = after,
            _ => return false,
        }
    }
    true
}

/// A name or an address, and a port or none. A `%` is no error, but no app's domain has one.
pub fn is_host(host: &[u8]) -> bool {
    let (name, port) = match host.iter().rposition(|b| *b == b':') {
        Some(colon) if !host.ends_with(b"]") => (&host[..colon], &host[colon + 1..]),
        _ => (host, &b""[..]),
    };
    let six = |name: &[u8]| {
        !name.is_empty()
            && name
                .iter()
                .all(|b| b.is_ascii_hexdigit() || matches!(b, b':' | b'.'))
    };
    let plain = |name: &[u8]| {
        !name.is_empty()
            && name
                .iter()
                .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'-' | b'_' | b'%'))
    };
    port.len() <= 5
        && port.iter().all(u8::is_ascii_digit)
        && match name.strip_prefix(b"[").and_then(|n| n.strip_suffix(b"]")) {
            Some(name) => six(name),
            None => plain(name),
        }
}

/// Where a chunked body is (RFC 9112, section 7.1).
#[derive(Clone, Copy)]
enum Chunk {
    Size {
        value: u64,
        digits: u8,
        /// Of the line, its extensions included.
        length: u32,
        extension: bool,
        /// After the carriage return.
        end: bool,
    },
    Data(u64),
    /// After the data: before the carriage return, or before the line feed.
    AfterData {
        end: bool,
    },
    Trailer {
        /// Of all lines.
        total: u32,
        part: Part,
    },
}

/// Of a line with a trailer.
#[derive(Clone, Copy)]
enum Part {
    /// At its beginning: a name, or the empty line that ends all.
    First,
    Name,
    Value,
    /// After the carriage return, and whether the line was empty.
    End(bool),
}

struct BadChunk;

impl Chunk {
    const LONGEST_LINE: u32 = 16 << 10;
    const LONGEST_TRAILERS: u32 = 64 << 10;

    fn new() -> Self {
        Chunk::Size {
            value: 0,
            digits: 0,
            length: 0,
            extension: false,
            end: false,
        }
    }

    /// How many of the bytes belong to the body, and whether it ended there.
    fn read(&mut self, bytes: &[u8]) -> Result<(usize, bool), BadChunk> {
        let mut at = 0;
        while let Some(&byte) = bytes.get(at) {
            match self {
                Chunk::Data(left) => {
                    let part = (*left).min((bytes.len() - at) as u64);
                    *left -= part;
                    at += part as usize;
                    if *left == 0 {
                        *self = Chunk::AfterData { end: false };
                    }
                    continue;
                }
                Chunk::AfterData { end } => match (*end, byte) {
                    (false, b'\r') => *end = true,
                    (true, b'\n') => *self = Chunk::new(),
                    _ => return Err(BadChunk),
                },
                Chunk::Size {
                    value,
                    digits,
                    length,
                    extension,
                    end,
                } => {
                    *length += 1;
                    match byte {
                        b'\n' if *end && *value > 0 => *self = Chunk::Data(*value),
                        b'\n' if *end => {
                            *self = Chunk::Trailer {
                                total: 0,
                                part: Part::First,
                            }
                        }
                        _ if *end || *length > Self::LONGEST_LINE => return Err(BadChunk),
                        b'\r' if *digits > 0 => *end = true,
                        b'\t' | b' '..=b'~' | 128.. if *extension => {}
                        b';' | b' ' | b'\t' if *digits > 0 => *extension = true,
                        _ => {
                            let digit = char::from(byte).to_digit(16).ok_or(BadChunk)?;
                            *digits += 1;
                            if *digits > 15 {
                                return Err(BadChunk);
                            }
                            *value = *value << 4 | u64::from(digit);
                        }
                    }
                }
                Chunk::Trailer { total, part } => {
                    *total += 1;
                    if *total > Self::LONGEST_TRAILERS {
                        return Err(BadChunk);
                    }
                    *part = match (*part, byte) {
                        (Part::End(true), b'\n') => return Ok((at + 1, true)),
                        (Part::End(false), b'\n') => Part::First,
                        (Part::First, b'\r') => Part::End(true),
                        (Part::Value, b'\r') => Part::End(false),
                        (Part::Name, b':') => Part::Value,
                        (Part::Value, b'\t' | b' '..=b'~' | 128..) => Part::Value,
                        (Part::First | Part::Name, _) if TOKEN[usize::from(byte)] => Part::Name,
                        _ => return Err(BadChunk),
                    };
                }
            }
            at += 1;
        }
        Ok((at, false))
    }
}

impl<I: AsyncRead + Unpin> AsyncRead for Reader<I> {
    fn poll_read(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        out: &mut ReadBuf<'_>,
    ) -> Poll<io::Result<()>> {
        let me = self.get_mut();
        loop {
            if me.free > 0 {
                let part = me.free.min(out.remaining());
                out.put_slice(&me.buffer[..part]);
                me.buffer.advance(part);
                me.free -= part;
                // An idle connection keeps no buffer.
                if me.buffer.is_empty() {
                    me.buffer = BytesMut::new();
                }
                return Poll::Ready(Ok(()));
            }
            // Not the end of what the visitor sends: `hyper` would drop an answer that it has not
            // written yet. It closes the connection itself after this one.
            if me.refused {
                return Poll::Pending;
            }
            if me.ended {
                return Poll::Ready(Ok(()));
            }
            match &mut me.phase {
                Phase::Head => {
                    if !me.buffer.is_empty() && me.head() {
                        continue;
                    }
                    if me.over(cx) {
                        me.ended = true;
                        return Poll::Ready(Ok(()));
                    }
                }
                Phase::Length(left) if !me.buffer.is_empty() => {
                    let part = (*left).min(me.buffer.len() as u64);
                    *left -= part;
                    me.free = part as usize;
                    if *left == 0 {
                        me.phase = Phase::Head;
                    }
                    continue;
                }
                Phase::Length(left) => {
                    // Straight to `hyper`: a large body is not copied twice.
                    let most = usize::try_from(*left).unwrap_or(usize::MAX);
                    let most = most.min(AT_ONCE);
                    let mut read = ready!(wire::read(&mut me.io, cx, out, most))?;
                    me.ended = read == 0;
                    // TLS gives one record at a time, and each part costs `hyper` the same. An error
                    // or the end comes again.
                    while read > 0
                        && read < most
                        && let Poll::Ready(Ok(more @ 1..)) =
                            wire::read(&mut me.io, cx, out, most - read)
                    {
                        read += more;
                    }
                    *left -= read as u64;
                    if *left == 0 {
                        me.phase = Phase::Head;
                    }
                    return Poll::Ready(Ok(()));
                }
                Phase::Chunked(chunk) if !me.buffer.is_empty() => {
                    let Ok((part, end)) = chunk.read(&me.buffer) else {
                        return Poll::Ready(Err(io::ErrorKind::InvalidData.into()));
                    };
                    me.free = part;
                    if end {
                        me.phase = Phase::Head;
                    }
                    continue;
                }
                Phase::Chunked(_) => {}
                Phase::Asked => {
                    me.conn.listen(cx.waker());
                    let decided = lock(&me.link.upgraded).take();
                    match decided {
                        Some(true) => {
                            me.phase = Phase::Open;
                            continue;
                        }
                        Some(false) => {
                            me.phase = Phase::Head;
                            continue;
                        }
                        // Reads on, so that a visitor who goes away is noticed.
                        None if me.buffer.len() >= AHEAD => return Poll::Pending,
                        None => {}
                    }
                }
                Phase::Open if !me.buffer.is_empty() => {
                    me.free = me.buffer.len();
                    continue;
                }
                Phase::Open => return Pin::new(&mut me.io).poll_read(cx, out),
            }
            if !ready!(me.more(cx))? {
                return Poll::Ready(Ok(()));
            }
        }
    }
}

impl<I: AsyncWrite + Unpin> Reader<I> {
    /// Writes a refusal without the length and the date that `hyper` gives it: the ingress before
    /// this one said neither. False if `bytes` have nothing of it.
    fn refusal(&mut self, bytes: &[io::IoSlice<'_>]) -> bool {
        let Some(says) = self.says else { return false };
        let all: Vec<u8> = bytes.iter().flat_map(|b| b.iter().copied()).collect();
        let head = all.windows(7).rposition(|w| w == b"HTTP/1.");
        // It is the last answer, and its text is in the same write.
        let (Some(head), true) = (head, all.ends_with(says.as_bytes())) else {
            return false;
        };
        self.says = None;
        self.out.extend_from_slice(&all[..head]);
        let text = all.len() - says.len();
        for line in all[head..text].split_inclusive(|b| *b == b'\n') {
            let begins = |name: &[u8]| {
                (line.get(..name.len())).is_some_and(|this| this.eq_ignore_ascii_case(name))
            };
            if !begins(b"date:") && !begins(b"content-length:") {
                self.out.extend_from_slice(line);
            }
        }
        self.out.extend_from_slice(&all[text..]);
        true
    }

    fn poll_out(&mut self, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        while !self.out.is_empty() {
            let written = ready!(Pin::new(&mut self.io).poll_write(cx, &self.out))?;
            if written == 0 {
                return Poll::Ready(Err(io::ErrorKind::WriteZero.into()));
            }
            self.out.advance(written);
        }
        Poll::Ready(Ok(()))
    }
}

impl<I: AsyncRead + AsyncWrite + Unpin> AsyncWrite for Reader<I> {
    fn poll_write(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        bytes: &[u8],
    ) -> Poll<io::Result<usize>> {
        let me = self.get_mut();
        if me.says.is_some() && me.refusal(&[io::IoSlice::new(bytes)]) {
            return Poll::Ready(Ok(bytes.len()));
        }
        let head = if me.names { me.usual(bytes) } else { None };
        let result = Pin::new(&mut me.io).poll_write(cx, head.as_deref().unwrap_or(bytes));
        me.conn.gate.wrote(result)
    }

    fn poll_write_vectored(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        bytes: &[io::IoSlice<'_>],
    ) -> Poll<io::Result<usize>> {
        let me = self.get_mut();
        if me.says.is_some() && me.refusal(bytes) {
            return Poll::Ready(Ok(bytes.iter().map(|b| b.len()).sum()));
        }
        if me.names
            && let Some(first) = bytes.iter().find(|b| !b.is_empty())
            && let Some(head) = me.usual(first)
        {
            let result = Pin::new(&mut me.io).poll_write(cx, &head);
            return me.conn.gate.wrote(result);
        }
        let result = Pin::new(&mut me.io).poll_write_vectored(cx, bytes);
        me.conn.gate.wrote(result)
    }

    fn is_write_vectored(&self) -> bool {
        self.io.is_write_vectored()
    }

    fn poll_flush(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        let me = self.get_mut();
        ready!(me.poll_out(cx))?;
        Pin::new(&mut me.io).poll_flush(cx)
    }

    /// Ends our side. If the visitor is still sending, reads and throws away what comes for a
    /// moment, so that the answer arrives.
    fn poll_shutdown(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        let me = self.get_mut();
        if me.lingers.is_none() {
            ready!(me.poll_out(cx))?;
            ready!(Pin::new(&mut me.io).poll_shutdown(cx))?;
            let sending = match me.phase {
                Phase::Head => me.refused || !me.buffer.is_empty(),
                Phase::Open => false,
                _ => true,
            };
            if !sending || me.ended {
                return Poll::Ready(Ok(()));
            }
            me.buffer = BytesMut::new();
        }
        let timer = me
            .lingers
            .get_or_insert_with(|| Box::pin(tokio::time::sleep(LINGER)));
        while timer.as_mut().poll(cx).is_pending() {
            let mut away = [0; 4096];
            let mut away = ReadBuf::new(&mut away);
            match Pin::new(&mut me.io).poll_read(cx, &mut away) {
                Poll::Pending => return Poll::Pending,
                Poll::Ready(Ok(())) if !away.filled().is_empty() => {}
                Poll::Ready(_) => break,
            }
        }
        Poll::Ready(Ok(()))
    }
}
