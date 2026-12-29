//! Owner: E. Plan: Networking ("DNS listens on the bridge gateway").
//!
//! Our own resolver (no DNS crate: A/AAAA questions are parsed in-house, everything else is
//! forwarded as raw packets to the host resolver). `<app>.internal` answers the app's ready
//! pods (1.1.0: no per-pod names).
//!
//! Only names under `.internal` are answered here: A records from the table, an empty
//! `NOERROR` for another record type of a known name. Every other query is relayed unchanged
//! to the host resolvers, whose answer the client gets. A malformed packet is answered
//! `FORMERR` when its header is readable and dropped otherwise; nothing here panics on
//! input. Forwarding is bounded by a semaphore; local answers need no permit.
//!
//! For a pod of this machine (found by the source address of its query) the known names are
//! those of its own app and of the apps its workload has a connection to
//! ([`crate::net::name_grants`], the same set the packet filter opens): `<app>.internal` is
//! answered here even with no endpoint (no address, never forwarded), and
//! `<slot>.<app>.internal` of a slot the app does not have is `NXDOMAIN` here. Every other
//! `.internal` name a pod asks for is forwarded. For any other address (the host) the known
//! names are the whole table. The host resolvers never include the gateway itself, so a
//! forwarded query does not come back here.
//!
//! An answer over UDP fits the client's EDNS buffer size (512 bytes without EDNS, at most
//! [`EDNS_PAYLOAD`] bytes); one that does not fit carries as many addresses as fit and the
//! truncation bit, and the client asks again over TCP, where up to 65,535 bytes fit (an app's
//! name answers every ready pod: about 4,000 addresses).

pub(crate) mod challenge;

use crate::Result;
use crate::types::*;
use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::net::{IpAddr, Ipv4Addr, SocketAddr};
use std::sync::Arc;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::Duration;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream, UdpSocket};
use tokio::sync::{Semaphore, watch};

/// The zone this resolver is authoritative for.
pub const ZONE: &str = "internal";
/// TTL of our answers: short, so readiness changes reach clients quickly.
const TTL: u32 = 5;
/// In-flight forwarded queries (UDP and TCP together) and open TCP connections.
const MAX_FORWARDS: usize = 256;
const MAX_TCP_CONNS: usize = 64;
const UPSTREAM_TIMEOUT: Duration = Duration::from_secs(2);
const TCP_IDLE: Duration = Duration::from_secs(10);
/// The UDP payload limit of a client that sends no EDNS option (RFC 1035).
const UDP_LIMIT: usize = 512;
/// The largest UDP answer, whatever buffer size a client offers: the size that avoids IP
/// fragmentation on every path (DNS flag day 2020); advertised in our OPT record.
const EDNS_PAYLOAD: u16 = 1232;
/// The size of the OPT record we add to an answer when the query had one.
const OPT_LEN: usize = 11;

const TYPE_A: u16 = 1;
const TYPE_OPT: u16 = 41;
const CLASS_IN: u16 = 1;
const RCODE_FORMERR: u8 = 1;
const RCODE_SERVFAIL: u8 = 2;
const RCODE_NXDOMAIN: u8 = 3;
const RCODE_NOTIMP: u8 = 4;

/// Name (lower case, without trailing dot) -> addresses.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct DnsTable {
    pub records: BTreeMap<String, Vec<Ipv4Addr>>,
}

/// Builds the table from the view's endpoints.
///
/// (1.1.0, P3; DECISIONS 13) `<app>.internal` holds the app's ready pods (possibly none: the
/// name exists, with no address). Slots have one owner. Run pods (cron and
/// handler runs) are never listed.
pub fn table_from_view(view: &View) -> DnsTable {
    let mut records: BTreeMap<String, Vec<Ipv4Addr>> = BTreeMap::new();
    for e in &view.endpoints {
        if e.instance.pod.contains('.') {
            continue;
        }
        let app = e.instance.app.to_ascii_lowercase();
        let all = records.entry(format!("{app}.{ZONE}")).or_default();
        if e.ready {
            all.push(e.ip);
            records
                .entry(format!("{}.{app}.{ZONE}", e.instance.ordinal))
                .or_insert_with(|| vec![e.ip]);
        }
    }
    for ips in records.values_mut() {
        ips.sort();
        ips.dedup();
    }
    DnsTable { records }
}

/// The names each pod of this machine may resolve, by the pod's address (see
/// [`crate::net::name_grants`]). An address not listed is not a pod of this machine.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct DnsAskers {
    pub by_ip: HashMap<Ipv4Addr, Arc<BTreeSet<String>>>,
    boxes: BTreeMap<Ipv4Addr, super::sandboxes::Local>,
    /// Per-caller service addresses. Refreshed with the grant section even
    /// when the endpoint digest is unchanged (for instance at zero pods).
    private: HashMap<Ipv4Addr, HashMap<String, Vec<Ipv4Addr>>>,
}

/// Builds the askers from the view: cheap (this machine's pods and the view's connections),
/// so rebuilt for every view, unlike the table.
pub fn askers_from_view(view: &View) -> DnsAskers {
    askers_with_services(view, &super::service::Policy::of(view))
}

pub(crate) fn askers_with_services(view: &View, policy: &super::service::Policy) -> DnsAskers {
    let mut private = HashMap::<_, HashMap<_, _>>::new();
    for ((ip, destination), grant) in &policy.grants {
        private
            .entry(*ip)
            .or_default()
            .insert(grant.app.to_ascii_lowercase(), vec![*destination.ip()]);
    }
    let mut by_ip = crate::net::name_grants(view);
    for ip in policy.boxes.local.keys() {
        let apps = policy
            .boxes
            .grants
            .get(ip)
            .map(|g| g.apps.clone())
            .unwrap_or_default();
        by_ip.insert(*ip, Arc::new(apps));
    }
    DnsAskers {
        by_ip,
        boxes: policy.boxes.local.clone(),
        private,
    }
}

/// What the resolver answers from: replaced as a whole, read without a lock held.
#[derive(Clone, Debug, Default)]
pub struct DnsState {
    pub table: Arc<DnsTable>,
    pub askers: Arc<DnsAskers>,
}

/// Feeds the resolver; cheap to clone.
#[derive(Clone)]
pub struct DnsHandle {
    tx: Arc<watch::Sender<Arc<DnsState>>>,
}

impl DnsHandle {
    /// Replaces the parts given; keeps the others.
    pub fn update(&self, table: Option<DnsTable>, askers: Option<DnsAskers>) {
        if table.is_none() && askers.is_none() {
            return;
        }
        self.tx.send_modify(|state| {
            let old = state.as_ref();
            *state = Arc::new(DnsState {
                table: table.map_or_else(|| old.table.clone(), Arc::new),
                askers: askers.map_or_else(|| old.askers.clone(), Arc::new),
            });
        });
    }

    /// A handle with no server behind it yet, and the receiver of its states: the daemon
    /// keeps running when the bridge gateway cannot be bound (no bridge yet, or
    /// `dns_port: 0` in tests) and relays the states once a server is up.
    pub fn unbound() -> (DnsHandle, watch::Receiver<Arc<DnsState>>) {
        let (tx, rx) = watch::channel(Arc::new(DnsState::default()));
        (DnsHandle { tx: Arc::new(tx) }, rx)
    }

    /// Publishes an already shared state (relaying from an [`DnsHandle::unbound`] handle).
    pub fn update_shared(&self, state: Arc<DnsState>) {
        self.tx.send_replace(state);
    }
}

/// The host's resolvers from `/etc/resolv.conf`, without `skip` (our own address).
/// Falls back to nothing: unknown names are then answered `SERVFAIL`.
pub fn host_resolvers(skip: IpAddr) -> Vec<SocketAddr> {
    let text = std::fs::read_to_string("/etc/resolv.conf").unwrap_or_default();
    let mut out = Vec::new();
    for line in text.lines() {
        let mut words = line.split_whitespace();
        if words.next() != Some("nameserver") {
            continue;
        }
        let Some(ip) = words
            .next()
            .and_then(|w| w.split('%').next())
            .and_then(|w| w.parse::<IpAddr>().ok())
        else {
            continue;
        };
        if ip == skip || ip.is_unspecified() {
            continue;
        }
        let sa = SocketAddr::new(ip, 53);
        if !out.contains(&sa) {
            out.push(sa);
        }
    }
    out
}

struct Server {
    state: watch::Receiver<Arc<DnsState>>,
    upstream: Vec<SocketAddr>,
    forwards: Semaphore,
    rotate: AtomicUsize,
}

/// Binds UDP (and TCP) on `listen` and serves until shutdown.
pub async fn serve(
    listen: SocketAddr,
    upstream: Vec<SocketAddr>,
    shutdown: watch::Receiver<bool>,
) -> Result<(DnsHandle, tokio::task::JoinHandle<()>)> {
    let udp = Arc::new(UdpSocket::bind(listen).await?);
    let tcp = TcpListener::bind(listen).await?;
    let upstream: Vec<SocketAddr> = upstream
        .into_iter()
        .filter(|u| u.ip() != listen.ip())
        .collect();
    let (tx, rx) = watch::channel(Arc::new(DnsState::default()));
    let server = Arc::new(Server {
        state: rx,
        upstream,
        forwards: Semaphore::new(MAX_FORWARDS),
        rotate: AtomicUsize::new(0),
    });
    tracing::info!(%listen, upstreams = server.upstream.len(), "pod DNS listening");

    let task = tokio::spawn(async move {
        let mut shutdown = shutdown;
        let tcp_slots = Arc::new(Semaphore::new(MAX_TCP_CONNS));
        let mut buf = vec![0u8; 4096];
        loop {
            if *shutdown.borrow() {
                break;
            }
            tokio::select! {
                r = shutdown.changed() => {
                    // A dropped sender means the node is gone: stop as well.
                    if r.is_err() || *shutdown.borrow() { break; }
                }
                r = udp.recv_from(&mut buf) => {
                    let (n, peer) = match r {
                        Ok(x) => x,
                        Err(e) => {
                            tracing::debug!(error = %e, "dns udp receive");
                            continue;
                        }
                    };
                    let query = buf.get(..n).unwrap_or_default().to_vec();
                    server.clone().udp_query(udp.clone(), query, peer);
                }
                r = tcp.accept() => {
                    let (stream, peer) = match r {
                        Ok(x) => x,
                        Err(e) => {
                            tracing::debug!(error = %e, "dns tcp accept");
                            continue;
                        }
                    };
                    let Ok(slot) = tcp_slots.clone().try_acquire_owned() else {
                        continue; // over the limit: drop the connection
                    };
                    let server = server.clone();
                    tokio::spawn(async move {
                        let _slot = slot;
                        server.tcp_conn(stream, peer.ip()).await;
                    });
                }
            }
        }
        tracing::info!("pod DNS stopped");
    });
    Ok((DnsHandle { tx: Arc::new(tx) }, task))
}

impl Server {
    fn udp_query(self: Arc<Self>, sock: Arc<UdpSocket>, query: Vec<u8>, peer: SocketAddr) {
        match self.local_answer(&query, true, peer.ip()) {
            Some(Some(resp)) => {
                // A non-blocking best effort: a full socket buffer drops the answer.
                let _ = sock.try_send_to(&resp, peer);
            }
            Some(None) => {}
            None => {
                let Ok(permit) = self.forwards.try_acquire() else {
                    return; // overloaded: the client retries
                };
                permit.forget();
                tokio::spawn(async move {
                    let resp = self.forward_udp(&query).await;
                    self.forwards.add_permits(1);
                    let resp = resp.or_else(|| servfail(&query));
                    if let Some(r) = resp {
                        let _ = sock.send_to(&r, peer).await;
                    }
                });
            }
        }
    }

    async fn tcp_conn(&self, mut stream: TcpStream, peer: IpAddr) {
        loop {
            let mut len = [0u8; 2];
            match tokio::time::timeout(TCP_IDLE, stream.read_exact(&mut len)).await {
                Ok(Ok(_)) => {}
                _ => return,
            }
            let n = usize::from(u16::from_be_bytes(len));
            let mut query = vec![0u8; n];
            match tokio::time::timeout(TCP_IDLE, stream.read_exact(&mut query)).await {
                Ok(Ok(_)) => {}
                _ => return,
            }
            let resp = match self.local_answer(&query, false, peer) {
                Some(Some(r)) => Some(r),
                Some(None) => return,
                None => match self.forwards.try_acquire() {
                    Ok(_permit) => self.forward_tcp(&query).await.or_else(|| servfail(&query)),
                    Err(_) => servfail(&query),
                },
            };
            let Some(resp) = resp else { return };
            let Ok(rlen) = u16::try_from(resp.len()) else {
                return;
            };
            let mut framed = Vec::with_capacity(resp.len() + 2);
            framed.extend_from_slice(&rlen.to_be_bytes());
            framed.extend_from_slice(&resp);
            match tokio::time::timeout(TCP_IDLE, stream.write_all(&framed)).await {
                Ok(Ok(())) => {}
                _ => return,
            }
        }
    }

    /// `None`: not ours, forward it. `Some(None)`: drop it. `Some(Some(r))`: answer `r`
    /// (`udp`: sized to the client's UDP buffer, else to a TCP message; `peer`: the source
    /// address of the query).
    fn local_answer(&self, query: &[u8], udp: bool, peer: IpAddr) -> Option<Option<Vec<u8>>> {
        let Some(h) = Header::parse(query) else {
            return Some(None); // not even a header: drop
        };
        if h.qr {
            return Some(None); // a response sent to us: drop
        }
        let q = match Question::parse(query) {
            Ok(q) => q,
            Err(()) => return Some(Some(error_reply(query, &h, RCODE_FORMERR))),
        };
        // The watch's lock is held for the clone of an `Arc` only.
        let state = self.state.borrow().clone();
        let found = state.table.records.get(&q.name);
        let ip = match peer {
            IpAddr::V4(ip) => Some(ip),
            IpAddr::V6(ip) => ip.to_ipv4_mapped(),
        };
        let grants = ip.and_then(|ip| state.askers.by_ip.get(&ip));
        if let Some(policy) = ip.and_then(|ip| state.askers.boxes.get(&ip)) {
            let allowed = if in_zone(&q.name) {
                name_app(&q.name)
                    .is_some_and(|(app, bare)| bare && grants.is_some_and(|g| g.contains(app)))
            } else {
                policy.dns(&q.name)
            };
            if !allowed || h.opcode != 0 || q.qclass != CLASS_IN || q.name.contains('?') {
                return Some(Some(error_reply(query, &h, RCODE_NXDOMAIN)));
            }
        }
        if !in_zone(&q.name) {
            return None;
        }
        let private = ip.and_then(|ip| state.askers.private.get(&ip));
        // `None`: not answered here, forwarded unchanged like any other name.
        let found = match grants {
            // Not a pod of this machine: the names of the table.
            None => found.map(Some),
            Some(names) => match name_app(&q.name) {
                Some((app, bare)) if names.contains(app) => match private
                    .filter(|_| bare)
                    .and_then(|services| services.get(app))
                    .or(found)
                {
                    Some(ips) => Some(Some(ips)),
                    // The pod's own app or one it connects to, with no endpoint (yet):
                    // the name exists, with no address.
                    None if bare => Some(Some(&NO_ADDRESS)),
                    // A slot the granted app does not have.
                    None => Some(None),
                },
                _ => None,
            },
        };
        let found = found?;
        if h.opcode != 0 {
            return Some(Some(error_reply(query, &h, RCODE_NOTIMP)));
        }
        let edns = edns_payload(query, q.end);
        let limit = match (udp, edns) {
            (false, _) => usize::from(u16::MAX),
            (true, None) => UDP_LIMIT,
            (true, Some(size)) => usize::from(size.clamp(UDP_LIMIT as u16, EDNS_PAYLOAD)),
        };
        let edns = edns.is_some();
        let Some(ips) = found else {
            return Some(Some(reply(query, &h, &q, RCODE_NXDOMAIN, &[], limit, edns)));
        };
        if q.qtype != TYPE_A || q.qclass != CLASS_IN {
            return Some(Some(reply(query, &h, &q, 0, &[], limit, edns)));
        }
        // Rotate the order so clients that take the first address spread their load.
        let mut ips = ips.clone();
        if !ips.is_empty() {
            let k = self.rotate.fetch_add(1, Ordering::Relaxed) % ips.len();
            ips.rotate_left(k);
        }
        Some(Some(reply(query, &h, &q, 0, &ips, limit, edns)))
    }

    async fn forward_udp(&self, query: &[u8]) -> Option<Vec<u8>> {
        let id = query.get(..2)?;
        for up in &self.upstream {
            let bind: SocketAddr = if up.is_ipv4() {
                (Ipv4Addr::UNSPECIFIED, 0).into()
            } else {
                (std::net::Ipv6Addr::UNSPECIFIED, 0).into()
            };
            let Ok(sock) = UdpSocket::bind(bind).await else {
                continue;
            };
            if sock.connect(up).await.is_err() || sock.send(query).await.is_err() {
                continue;
            }
            let mut buf = vec![0u8; 8192];
            let deadline = tokio::time::Instant::now() + UPSTREAM_TIMEOUT;
            loop {
                match tokio::time::timeout_at(deadline, sock.recv(&mut buf)).await {
                    Ok(Ok(n)) if n >= 12 && buf.get(..2) == Some(id) => {
                        return buf.get(..n).map(<[u8]>::to_vec);
                    }
                    Ok(Ok(_)) => continue, // wrong id or runt: keep waiting
                    _ => break,
                }
            }
        }
        None
    }

    async fn forward_tcp(&self, query: &[u8]) -> Option<Vec<u8>> {
        let qlen = u16::try_from(query.len()).ok()?;
        for up in &self.upstream {
            let attempt = async {
                let mut s = TcpStream::connect(up).await.ok()?;
                let mut framed = Vec::with_capacity(query.len() + 2);
                framed.extend_from_slice(&qlen.to_be_bytes());
                framed.extend_from_slice(query);
                s.write_all(&framed).await.ok()?;
                let mut len = [0u8; 2];
                s.read_exact(&mut len).await.ok()?;
                let mut resp = vec![0u8; usize::from(u16::from_be_bytes(len))];
                s.read_exact(&mut resp).await.ok()?;
                Some(resp)
            };
            if let Ok(Some(r)) = tokio::time::timeout(UPSTREAM_TIMEOUT, attempt).await {
                return Some(r);
            }
        }
        None
    }
}

fn in_zone(name: &str) -> bool {
    name == ZONE || name.ends_with(".internal")
}

/// The app a table name belongs to (`<app>.internal`, `<ordinal>.<app>.internal`; app ids
/// are single labels), and whether the name is the app's own (no ordinal).
fn name_app(name: &str) -> Option<(&str, bool)> {
    let rest = name.strip_suffix(".internal")?;
    match rest.rsplit_once('.') {
        Some((_, app)) => Some((app, false)),
        None => Some((rest, true)),
    }
}

static NO_ADDRESS: Vec<Ipv4Addr> = Vec::new();

// ───────────────────────────── wire format ─────────────────────────────

struct Header {
    id: u16,
    qr: bool,
    opcode: u8,
    rd: bool,
}

impl Header {
    fn parse(b: &[u8]) -> Option<Header> {
        let h = b.get(..12)?;
        let flags = u16::from_be_bytes([h[2], h[3]]);
        Some(Header {
            id: u16::from_be_bytes([h[0], h[1]]),
            qr: flags & 0x8000 != 0,
            opcode: ((flags >> 11) & 0x0f) as u8,
            rd: flags & 0x0100 != 0,
        })
    }
}

struct Question {
    /// Lower case, no trailing dot.
    name: String,
    qtype: u16,
    qclass: u16,
    /// Byte range of the question in the query, copied into the answer.
    end: usize,
}

impl Question {
    /// Exactly one question with an uncompressed name, as every stub resolver sends.
    fn parse(b: &[u8]) -> std::result::Result<Question, ()> {
        let qd = u16::from_be_bytes([*b.get(4).ok_or(())?, *b.get(5).ok_or(())?]);
        if qd != 1 {
            return Err(());
        }
        let mut i = 12usize;
        let mut name = String::new();
        loop {
            let len = usize::from(*b.get(i).ok_or(())?);
            i += 1;
            if len == 0 {
                break;
            }
            if len > 63 {
                return Err(()); // compression pointer or reserved label type
            }
            let label = b.get(i..i + len).ok_or(())?;
            i += len;
            if !name.is_empty() {
                name.push('.');
            }
            for &c in label {
                // Anything outside host-name characters (a dot inside a label included)
                // becomes '?', which no table name contains: such a name is never matched.
                if c.is_ascii_alphanumeric() || c == b'-' || c == b'_' {
                    name.push(char::from(c.to_ascii_lowercase()));
                } else {
                    name.push('?');
                }
            }
            if name.len() > 253 {
                return Err(());
            }
        }
        let t = b.get(i..i + 4).ok_or(())?;
        Ok(Question {
            name,
            qtype: u16::from_be_bytes([t[0], t[1]]),
            qclass: u16::from_be_bytes([t[2], t[3]]),
            end: i + 4,
        })
    }
}

/// The UDP payload size of the query's EDNS option (the OPT record's class, RFC 6891), if it
/// has one. `question_end` is where the records after the question start.
fn edns_payload(b: &[u8], question_end: usize) -> Option<u16> {
    let count = |at: usize| {
        b.get(at..at + 2)
            .map_or(0, |c| usize::from(u16::from_be_bytes([c[0], c[1]])))
    };
    // Answer, authority and additional records; a query carries the OPT in the last.
    let records = count(6) + count(8) + count(10);
    let mut i = question_end;
    for _ in 0..records {
        loop {
            let len = *b.get(i)?;
            if len == 0 {
                i += 1;
                break;
            }
            if len & 0xc0 == 0xc0 {
                i += 2; // a compression pointer ends the name
                break;
            }
            if len > 63 {
                return None;
            }
            i += 1 + usize::from(len);
        }
        let f = b.get(i..i + 10)?;
        if u16::from_be_bytes([f[0], f[1]]) == TYPE_OPT {
            return Some(u16::from_be_bytes([f[2], f[3]]));
        }
        i += 10 + usize::from(u16::from_be_bytes([f[8], f[9]]));
    }
    None
}

fn flags(h: &Header, rcode: u8, aa: bool, tc: bool) -> [u8; 2] {
    let mut f: u16 = 0x8000 | (u16::from(h.opcode & 0x0f) << 11) | 0x0080; // QR, RA
    if aa {
        f |= 0x0400;
    }
    if tc {
        f |= 0x0200;
    }
    if h.rd {
        f |= 0x0100;
    }
    f |= u16::from(rcode & 0x0f);
    f.to_be_bytes()
}

/// Header-only error reply (no question echoed).
fn error_reply(_query: &[u8], h: &Header, rcode: u8) -> Vec<u8> {
    let mut out = Vec::with_capacity(12);
    out.extend_from_slice(&h.id.to_be_bytes());
    out.extend_from_slice(&flags(h, rcode, false, false));
    out.extend_from_slice(&[0, 0, 0, 0, 0, 0, 0, 0]);
    out
}

fn servfail(query: &[u8]) -> Option<Vec<u8>> {
    let h = Header::parse(query)?;
    Some(error_reply(query, &h, RCODE_SERVFAIL))
}

/// An answer of at most `limit` bytes: as many of `ips` as fit, with the truncation bit when
/// some do not; `edns`: the query had an OPT record, so the answer has ours.
fn reply(
    query: &[u8],
    h: &Header,
    q: &Question,
    rcode: u8,
    ips: &[Ipv4Addr],
    limit: usize,
    edns: bool,
) -> Vec<u8> {
    let question = query.get(12..q.end).unwrap_or_default();
    let opt = if edns { OPT_LEN } else { 0 };
    let room = limit.saturating_sub(12 + question.len() + opt) / 16;
    let n = ips.len().min(room).min(usize::from(u16::MAX));
    let mut out = Vec::with_capacity(12 + question.len() + n * 16 + opt);
    out.extend_from_slice(&h.id.to_be_bytes());
    out.extend_from_slice(&flags(h, rcode, true, n < ips.len()));
    out.extend_from_slice(&1u16.to_be_bytes()); // QDCOUNT
    out.extend_from_slice(&(n as u16).to_be_bytes()); // ANCOUNT
    out.extend_from_slice(&[0, 0]); // NSCOUNT
    out.extend_from_slice(&u16::from(edns).to_be_bytes()); // ARCOUNT
    out.extend_from_slice(question);
    for ip in ips.iter().take(n) {
        out.extend_from_slice(&[0xc0, 0x0c]); // pointer to the question name
        out.extend_from_slice(&TYPE_A.to_be_bytes());
        out.extend_from_slice(&CLASS_IN.to_be_bytes());
        out.extend_from_slice(&TTL.to_be_bytes());
        out.extend_from_slice(&4u16.to_be_bytes());
        out.extend_from_slice(&ip.octets());
    }
    if edns {
        // OPT: root name, type 41, our UDP payload size as class, extended rcode 0, version
        // 0, no flags, no options.
        out.push(0);
        out.extend_from_slice(&TYPE_OPT.to_be_bytes());
        out.extend_from_slice(&EDNS_PAYLOAD.to_be_bytes());
        out.extend_from_slice(&[0, 0, 0, 0, 0, 0]);
    }
    out
}
