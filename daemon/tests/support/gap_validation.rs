//! Helpers of `gap_validation.rs` (the tests that close the gaps found by comparing the rubric
//! pass criteria of EDGE-20x, IDM-20x, FT-20x, REC-20x, SEC-20x and RES-202 with the existing
//! tests). Included by that file with `#[path = "support/gap_validation.rs"] mod gap;`, next to
//! `mod support;` and the runtime helpers (`support/v2_runtime.rs`).
//!
//! What the shared client cannot do and this file does:
//!
//! - [`Conn`]: one connection that can send a request and then go away without reading the
//!   answer (a lost response), closing with a FIN or with a RST. [`V2`] panics on a transport
//!   failure and on a timeout; [`exchange`] returns them as `Err`.
//! - [`Proxy`]: a TCP relay in front of a node that can be told to carry nothing any more
//!   (a cut network: no FIN, no RST) and later to close.
//! - [`raw_exchange`]: a request whose body is the exact text given (key order of a JSON
//!   object, which `serde_json` sorts away in [`V2`]).
//! - [`client_sockets`]: how many sockets a node's listen address holds for clients on the
//!   loopback address (established, or still held open by the daemon after the client left),
//!   read from `/proc/net/tcp`: the daemon's stream release can be seen without a gauge.

#![allow(dead_code)]

use crate::support::api::tls;
use crate::support::v2::*;
use bytes::Bytes;
use http_body_util::{BodyExt, Full};
use hyper::body::Incoming;
use hyper::client::conn::http1::SendRequest;
use hyper::header::{HeaderName, HeaderValue};
use hyper_util::rt::TokioIo;
use serde_json::Value;
use std::net::SocketAddr;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Duration;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::task::JoinHandle;

// ───────────────────────────── NCA_FULL (decision 58c) ─────────────────────────────

/// Whether `NCA_FULL=1`: every seeded or repeated test then runs the count its record states.
pub fn full() -> bool {
    std::env::var("NCA_FULL").is_ok_and(|v| v == "1")
}

/// `default` normally, `full_count` under `NCA_FULL=1`.
pub fn count(default: usize, full_count: usize) -> usize {
    if full() { full_count } else { default }
}

/// The seeds of part `part` (0-based) of `parts`: seeds `0..count(default, full_count)` dealt
/// round-robin, so the parts together are exactly the seeds.
pub fn seeds(part: usize, parts: usize, default: usize, full_count: usize) -> Vec<u64> {
    (0..count(default, full_count))
        .filter(|s| s % parts == part)
        .map(|s| s as u64)
        .collect()
}

// ───────────────────────────── requests ─────────────────────────────

/// A request with the 2.x headers: version, bearer, `Idempotency-Key` (when `key` is given),
/// JSON content type when there is a body.
pub fn request(
    method: &str,
    path: &str,
    bearer: Option<&str>,
    key: Option<&str>,
    body: Option<Vec<u8>>,
    extra: &[(&str, &str)],
) -> hyper::Request<Full<Bytes>> {
    let has_body = body.is_some();
    let mut req = hyper::Request::builder()
        .method(method)
        .uri(path)
        .body(Full::new(Bytes::from(body.unwrap_or_default())))
        .unwrap_or_else(|e| panic!("bad request {method} {path}: {e}"));
    let h = req.headers_mut();
    let mut put = |k: &str, v: &str| {
        h.insert(
            HeaderName::from_bytes(k.as_bytes()).expect("header name"),
            HeaderValue::from_str(v).expect("header value"),
        );
    };
    put("host", "localhost");
    put("accept", "application/json");
    put("user-agent", "nca-test");
    put(VERSION_HEADER, "2");
    if let Some(b) = bearer {
        put("authorization", &format!("Bearer {b}"));
    }
    if let Some(k) = key {
        put(KEY_HEADER, k);
    }
    if has_body {
        put("content-type", "application/json");
    }
    for (k, v) in extra {
        put(k, v);
    }
    req
}

/// A JSON body as bytes.
pub fn jbody(v: &Value) -> Vec<u8> {
    serde_json::to_vec(v).expect("json")
}

pub type Pending = std::pin::Pin<
    Box<dyn std::future::Future<Output = Result<hyper::Response<Incoming>, hyper::Error>> + Send>,
>;

// ───────────────────────────── connections ─────────────────────────────

/// One TLS connection to a node. Dropping it (or [`Conn::close`]) ends the connection at once,
/// with no TLS `close_notify`: with `reset` set, with a TCP RST instead of a FIN.
pub struct Conn {
    sender: SendRequest<Full<Bytes>>,
    task: JoinHandle<()>,
    /// The local TCP port of this connection (what the daemon sees as the peer port).
    port: u16,
}

impl Conn {
    pub async fn open(addr: SocketAddr, reset: bool) -> Result<Conn, String> {
        let tcp = tokio::time::timeout(
            Duration::from_secs(10),
            tokio::net::TcpStream::connect(addr),
        )
        .await
        .map_err(|_| format!("connect {addr}: timeout"))?
        .map_err(|e| format!("connect {addr}: {e}"))?;
        let port = tcp.local_addr().map(|a| a.port()).unwrap_or(0);
        if reset {
            #[allow(deprecated)]
            tcp.set_linger(Some(Duration::ZERO))
                .map_err(|e| format!("linger: {e}"))?;
        }
        let name = rustls::pki_types::ServerName::try_from("localhost".to_string()).expect("name");
        let io = tokio::time::timeout(
            Duration::from_secs(10),
            tokio_rustls::TlsConnector::from(tls::client_config(None)).connect(name, tcp),
        )
        .await
        .map_err(|_| format!("TLS handshake with {addr}: timeout"))?
        .map_err(|e| format!("TLS handshake with {addr}: {e}"))?;
        let (sender, conn) = hyper::client::conn::http1::handshake(TokioIo::new(io))
            .await
            .map_err(|e| format!("HTTP/1 handshake: {e}"))?;
        let task = tokio::spawn(async move {
            let _ = conn.await;
        });
        Ok(Conn { sender, task, port })
    }

    /// The local port of this connection: the peer port the daemon's socket shows.
    pub fn port(&self) -> u16 {
        self.port
    }

    /// Sends the request and returns the answer's future without awaiting it: the request is
    /// written by the connection task whether or not anybody ever waits for the answer.
    pub async fn start(&mut self, req: hyper::Request<Full<Bytes>>) -> Result<Pending, String> {
        self.sender
            .ready()
            .await
            .map_err(|e| format!("connection not ready: {e}"))?;
        Ok(Box::pin(self.sender.send_request(req)))
    }

    /// Sends the request and reads the whole answer.
    pub async fn exchange(
        &mut self,
        req: hyper::Request<Full<Bytes>>,
        limit: Duration,
    ) -> Result<Resp, String> {
        let method = req.method().to_string();
        let path = req
            .uri()
            .path_and_query()
            .map(|p| p.to_string())
            .unwrap_or_default();
        let fut = self.start(req).await?;
        read_answer(fut, &method, &path, limit).await
    }

    /// Opens a stream (`GET path`) and returns once the answer's head arrived.
    pub async fn stream(
        mut self,
        bearer: &str,
        path: &str,
        limit: Duration,
    ) -> Result<Stream, String> {
        let req = request("GET", path, Some(bearer), None, None, &[]);
        let fut = self.start(req).await?;
        let resp = tokio::time::timeout(limit, fut)
            .await
            .map_err(|_| format!("GET {path}: no answer head within {limit:?}"))?
            .map_err(|e| format!("GET {path}: {e}"))?;
        let status = resp.status().as_u16();
        Ok(Stream {
            conn: self,
            body: resp.into_body(),
            status,
            buf: Vec::new(),
        })
    }

    /// Ends the connection now.
    pub fn close(self) {
        self.task.abort();
    }
}

impl Drop for Conn {
    fn drop(&mut self) {
        self.task.abort();
    }
}

/// An open NDJSON stream.
pub struct Stream {
    conn: Conn,
    body: Incoming,
    pub status: u16,
    buf: Vec<u8>,
}

impl Stream {
    /// Every complete line that arrives within `window` (parsed JSON).
    pub async fn read_for(&mut self, window: Duration) -> Vec<Value> {
        self.read_chunk(window).await.0
    }

    /// Like [`Stream::read_for`], and whether the stream ended (the daemon closed it).
    pub async fn read_chunk(&mut self, window: Duration) -> (Vec<Value>, bool) {
        let deadline = tokio::time::Instant::now() + window;
        let mut out = Vec::new();
        let mut eof = false;
        loop {
            match tokio::time::timeout_at(deadline, self.body.frame()).await {
                Err(_) => break,
                Ok(None) | Ok(Some(Err(_))) => {
                    eof = true;
                    break;
                }
                Ok(Some(Ok(frame))) => {
                    if let Ok(data) = frame.into_data() {
                        self.buf.extend_from_slice(&data);
                    }
                }
            }
        }
        while let Some(pos) = self.buf.iter().position(|b| *b == b'\n') {
            let line: Vec<u8> = self.buf.drain(..=pos).collect();
            if let Ok(v) = serde_json::from_slice::<Value>(&line) {
                out.push(v);
            }
        }
        (out, eof)
    }

    /// Every line that arrives within `window`, empty lines (the keepalives) included, each with
    /// the instant it was completed, and how the stream ended if it did: [`End::Clean`] (the
    /// daemon finished the body: the chunked terminator arrived, so the last bytes were a whole
    /// frame) or [`End::Broken`] (the connection failed mid-body). Bytes after the last newline
    /// stay in the buffer ([`Stream::partial`]).
    pub async fn read_timed(&mut self, window: Duration) -> Timed {
        let deadline = tokio::time::Instant::now() + window;
        let mut lines = Vec::new();
        let mut end = None;
        loop {
            match tokio::time::timeout_at(deadline, self.body.frame()).await {
                Err(_) => break,
                Ok(None) => {
                    end = Some(End::Clean);
                    break;
                }
                Ok(Some(Err(_))) => {
                    end = Some(End::Broken);
                    break;
                }
                Ok(Some(Ok(frame))) => {
                    if let Ok(data) = frame.into_data() {
                        self.buf.extend_from_slice(&data);
                        let at = std::time::Instant::now();
                        while let Some(pos) = self.buf.iter().position(|b| *b == b'\n') {
                            let line: Vec<u8> = self.buf.drain(..=pos).collect();
                            lines.push((
                                at,
                                String::from_utf8_lossy(&line[..line.len() - 1]).into_owned(),
                            ));
                        }
                    }
                }
            }
        }
        Timed { lines, end }
    }

    /// The bytes read after the last newline (a frame that is not whole).
    pub fn partial(&self) -> &[u8] {
        &self.buf
    }

    /// The local TCP port of this stream's connection (the peer port the daemon's socket shows).
    pub fn port(&self) -> u16 {
        self.conn.port()
    }

    /// Ends the connection now.
    pub fn close(self) {
        self.conn.close();
    }
}

/// How a stream ended ([`Stream::read_timed`]).
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum End {
    Clean,
    Broken,
}

/// What [`Stream::read_timed`] read.
#[derive(Debug)]
pub struct Timed {
    pub lines: Vec<(std::time::Instant, String)>,
    pub end: Option<End>,
}

/// Waits for the answer of a request sent with [`Conn::start`] and reads all of it.
pub async fn read_answer(
    fut: Pending,
    method: &str,
    path: &str,
    limit: Duration,
) -> Result<Resp, String> {
    let work = async {
        let resp = fut.await.map_err(|e| format!("{method} {path}: {e}"))?;
        let (parts, body) = resp.into_parts();
        let bytes = body
            .collect()
            .await
            .map_err(|e| format!("{method} {path}: reading the body: {e}"))?
            .to_bytes();
        Ok::<_, String>((parts, bytes))
    };
    let (parts, bytes) = tokio::time::timeout(limit, work)
        .await
        .map_err(|_| format!("{method} {path}: no answer within {limit:?}"))??;
    let json = serde_json::from_slice(&bytes).unwrap_or(Value::Null);
    Ok(Resp {
        method: method.to_string(),
        path: path.to_string(),
        status: parts.status.as_u16(),
        headers: parts.headers,
        body: bytes.to_vec(),
        json,
    })
}

/// The answer without its `request_id` (the one field a replay may not repeat).
pub fn without_request_id(r: &Resp) -> Value {
    let mut v = r.json.clone();
    if let Some(o) = v.as_object_mut() {
        o.remove("request_id");
    }
    v
}

/// One request on a fresh connection, answered or a described failure (never a panic).
pub async fn exchange(
    addr: SocketAddr,
    bearer: Option<&str>,
    method: &str,
    path: &str,
    key: Option<&str>,
    body: Option<Vec<u8>>,
    limit: Duration,
) -> Result<Resp, String> {
    let mut c = Conn::open(addr, false).await?;
    let r = c
        .exchange(request(method, path, bearer, key, body, &[]), limit)
        .await;
    c.close();
    r
}

/// `PUT`/`POST` with the body text exactly as given.
pub async fn raw_exchange(
    addr: SocketAddr,
    bearer: &str,
    method: &str,
    path: &str,
    key: &str,
    text: &str,
) -> Resp {
    exchange(
        addr,
        Some(bearer),
        method,
        path,
        Some(key),
        Some(text.as_bytes().to_vec()),
        Duration::from_secs(60),
    )
    .await
    .unwrap_or_else(|e| panic!("{method} {path}: {e}"))
}

// ───────────────────────────── a relay that can be cut ─────────────────────────────

/// A TCP relay on a free loopback port in front of `target`. [`Proxy::cut`] makes it carry
/// nothing in either direction and leaves every socket open (a network that disappeared: no
/// FIN, no RST); [`Proxy::close`] closes the node side of every relayed connection.
pub struct Proxy {
    pub addr: SocketAddr,
    cut: Arc<AtomicBool>,
    closed: Arc<AtomicBool>,
    accept: JoinHandle<()>,
    /// The local ports of the relay's connections to the node: what the node sees as the peer
    /// port of each relayed client.
    upstream: Arc<std::sync::Mutex<Vec<u16>>>,
}

impl Proxy {
    pub async fn start(target: SocketAddr) -> Proxy {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind relay");
        let addr = listener.local_addr().expect("relay address");
        let cut = Arc::new(AtomicBool::new(false));
        let closed = Arc::new(AtomicBool::new(false));
        let (c2, k2) = (cut.clone(), closed.clone());
        let upstream: Arc<std::sync::Mutex<Vec<u16>>> = Default::default();
        let ports = upstream.clone();
        let accept = tokio::spawn(async move {
            loop {
                let Ok((down, _)) = listener.accept().await else {
                    return;
                };
                let Ok(up) = tokio::net::TcpStream::connect(target).await else {
                    continue;
                };
                if let Ok(a) = up.local_addr() {
                    ports.lock().unwrap().push(a.port());
                }
                let (c3, k3) = (c2.clone(), k2.clone());
                tokio::spawn(relay(down, up, c3, k3));
            }
        });
        Proxy {
            addr,
            cut,
            closed,
            accept,
            upstream,
        }
    }

    /// The local ports of the connections this relay opened to the node so far (the peer ports
    /// the node's sockets for the relayed clients show).
    pub fn upstream_ports(&self) -> Vec<u16> {
        self.upstream.lock().unwrap().clone()
    }

    /// From now on nothing is carried.
    pub fn cut(&self) {
        self.cut.store(true, Ordering::SeqCst);
    }

    /// Closes the node side of every connection (the cut network's far end finally gives up).
    pub fn close(&self) {
        self.closed.store(true, Ordering::SeqCst);
    }
}

impl Drop for Proxy {
    fn drop(&mut self) {
        self.closed.store(true, Ordering::SeqCst);
        self.accept.abort();
    }
}

async fn relay(
    mut down: tokio::net::TcpStream,
    mut up: tokio::net::TcpStream,
    cut: Arc<AtomicBool>,
    closed: Arc<AtomicBool>,
) {
    let mut a = [0u8; 16 * 1024];
    let mut b = [0u8; 16 * 1024];
    loop {
        if closed.load(Ordering::SeqCst) {
            return;
        }
        let blackhole = cut.load(Ordering::SeqCst);
        tokio::select! {
            n = down.read(&mut a), if !blackhole => match n {
                Ok(0) | Err(_) => return,
                Ok(n) => if up.write_all(&a[..n]).await.is_err() { return },
            },
            n = up.read(&mut b), if !blackhole => match n {
                Ok(0) | Err(_) => return,
                Ok(n) => if down.write_all(&b[..n]).await.is_err() { return },
            },
            _ = tokio::time::sleep(Duration::from_millis(25)) => {}
        }
    }
}

// ───────────────────────────── sockets ─────────────────────────────

/// How many TCP sockets of `node` (its listen address) have a peer on `127.0.0.1` and are not
/// in `LISTEN` or `TIME_WAIT`: connections of a client on the loopback address, and the ones
/// the daemon still holds after that client left (`CLOSE_WAIT` and the like). Peers of the
/// cluster (other nodes, other loopback addresses) are not counted.
pub fn client_sockets(node: SocketAddr) -> usize {
    let std::net::IpAddr::V4(ip) = node.ip() else {
        panic!("IPv4 only");
    };
    let o = ip.octets();
    let local = format!(
        "{:02X}{:02X}{:02X}{:02X}:{:04X}",
        o[3],
        o[2],
        o[1],
        o[0],
        node.port()
    );
    let text = std::fs::read_to_string("/proc/net/tcp").expect("/proc/net/tcp");
    text.lines()
        .skip(1)
        .filter(|l| {
            let f: Vec<&str> = l.split_whitespace().collect();
            f.len() > 3
                && f[1] == local
                && f[2].starts_with("0100007F:")
                && !matches!(f[3], "0A" | "06")
        })
        .count()
}

/// The sockets [`client_sockets`] counts, by TCP state name.
pub fn client_socket_states(node: SocketAddr) -> std::collections::BTreeMap<&'static str, usize> {
    let std::net::IpAddr::V4(ip) = node.ip() else {
        panic!("IPv4 only");
    };
    let o = ip.octets();
    let local = format!(
        "{:02X}{:02X}{:02X}{:02X}:{:04X}",
        o[3],
        o[2],
        o[1],
        o[0],
        node.port()
    );
    let text = std::fs::read_to_string("/proc/net/tcp").expect("/proc/net/tcp");
    let mut out = std::collections::BTreeMap::new();
    for l in text.lines().skip(1) {
        let f: Vec<&str> = l.split_whitespace().collect();
        if f.len() > 3 && f[1] == local && f[2].starts_with("0100007F:") {
            let name = match f[3] {
                "01" => "ESTABLISHED",
                "02" => "SYN_SENT",
                "03" => "SYN_RECV",
                "04" => "FIN_WAIT1",
                "05" => "FIN_WAIT2",
                "06" => "TIME_WAIT",
                "07" => "CLOSE",
                "08" => "CLOSE_WAIT",
                "09" => "LAST_ACK",
                "0A" => "LISTEN",
                _ => "OTHER",
            };
            *out.entry(name).or_default() += 1;
        }
    }
    out
}

/// The node's listen address with the loopback address a client binds to: only meaningful when
/// the node listens on `127.x.y.z` (every test cluster does).
pub fn is_loopback(addr: SocketAddr) -> bool {
    addr.ip().is_loopback()
}

/// The sockets [`client_sockets`] counts that are not one of `mine` (the local ports of the
/// connections the harness itself opened, directly to the node): "port/state/queue" of each, so a
/// count that is above what the harness holds says which sockets are somebody else's (a proxy's
/// relay connection, another node's call from the loopback address).
pub fn foreign_sockets(node: SocketAddr, mine: &std::collections::BTreeSet<u16>) -> Vec<String> {
    client_socket_peers(node)
        .into_iter()
        .filter(|p| {
            p.split('/')
                .next()
                .and_then(|n| n.parse::<u16>().ok())
                .is_none_or(|n| !mine.contains(&n))
        })
        .collect()
}

/// The peer (client) port and the receive and send queue sizes of every socket
/// [`client_sockets`] counts, for a failure message that says which sockets stayed.
pub fn client_socket_peers(node: SocketAddr) -> Vec<String> {
    let std::net::IpAddr::V4(ip) = node.ip() else {
        panic!("IPv4 only");
    };
    let o = ip.octets();
    let local = format!(
        "{:02X}{:02X}{:02X}{:02X}:{:04X}",
        o[3],
        o[2],
        o[1],
        o[0],
        node.port()
    );
    let text = std::fs::read_to_string("/proc/net/tcp").expect("/proc/net/tcp");
    let mut out = Vec::new();
    for l in text.lines().skip(1) {
        let f: Vec<&str> = l.split_whitespace().collect();
        if f.len() > 4
            && f[1] == local
            && f[2].starts_with("0100007F:")
            && !matches!(f[3], "0A" | "06")
        {
            let port = u16::from_str_radix(f[2].rsplit(':').next().unwrap_or("0"), 16).unwrap_or(0);
            out.push(format!("{port}/{}/q{}", f[3], f[4]));
        }
    }
    out.sort();
    out
}

// ───────────────────────────── the test's own sockets ─────────────────────────────

/// What `/proc/net/tcp` shows for one socket of the daemon whose peer is on the loopback address.
#[derive(Clone, Debug)]
pub struct SockInfo {
    /// The peer (client) port.
    pub peer_port: u16,
    /// The TCP state code (`01` ESTABLISHED, `08` CLOSE_WAIT, ...).
    pub state: String,
    /// The timer the kernel runs on it: 0 none, 1 retransmit, 2 keepalive, 3 time-wait, 4 zero
    /// window probe.
    pub timer: u8,
    /// Milliseconds until that timer fires.
    pub timer_ms: u64,
}

/// The sockets of `node` (its listen address) whose peer port is one of `ports` and whose peer is
/// on the loopback address, in any state but `LISTEN` and `TIME_WAIT`: the daemon's side of the
/// connections the test itself opened (directly, or through its relay), and nothing else. The
/// peer-pool connections other daemons of the cluster hold to the node come from the same
/// loopback address (the harness's advertise proxy, `tests/support/cluster.rs`), so counting
/// every socket of the address counts them too.
pub fn sockets_of(node: SocketAddr, ports: &std::collections::BTreeSet<u16>) -> Vec<SockInfo> {
    let std::net::IpAddr::V4(ip) = node.ip() else {
        panic!("IPv4 only");
    };
    let o = ip.octets();
    let local = format!(
        "{:02X}{:02X}{:02X}{:02X}:{:04X}",
        o[3],
        o[2],
        o[1],
        o[0],
        node.port()
    );
    let text = std::fs::read_to_string("/proc/net/tcp").expect("/proc/net/tcp");
    let mut out = Vec::new();
    for l in text.lines().skip(1) {
        let f: Vec<&str> = l.split_whitespace().collect();
        if f.len() < 6 || f[1] != local || !f[2].starts_with("0100007F:") {
            continue;
        }
        if matches!(f[3], "0A" | "06") {
            continue;
        }
        let peer_port =
            u16::from_str_radix(f[2].rsplit(':').next().unwrap_or("0"), 16).unwrap_or(0);
        if !ports.contains(&peer_port) {
            continue;
        }
        let (timer, when) = f[5].split_once(':').unwrap_or(("0", "0"));
        out.push(SockInfo {
            peer_port,
            state: f[3].to_string(),
            timer: u8::from_str_radix(timer, 16).unwrap_or(0),
            // `tm->when` is in clock ticks of 10 ms
            timer_ms: u64::from_str_radix(when, 16).unwrap_or(0) * 10,
        });
    }
    out
}
