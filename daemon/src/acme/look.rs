//! What a domain's DNS says, and who answers at an address.
//!
//! A resolver remembers that a name does not exist, for minutes and by the zone's own wish. This
//! module would plant such an answer by looking a new domain up before its record is made, and
//! then see it itself instead of the record. So it asks the machine's resolver only who serves the
//! zone, and asks those servers for the name, as the authority does. The machine's resolver is
//! asked for the name itself only when the zone's servers can't be found or reached.
//!
//! Whoever owns a domain decides what its DNS says, so nothing here may lead into the cluster's
//! network: a server that a zone names is asked only at a public address, and a domain is visited
//! only at one or at an ingress machine's. It is also a stranger's server that answers, or doesn't:
//! no look takes longer than [`LOOK_TIMEOUT`].

use rand::RngExt;
use std::collections::HashMap;
use std::net::{IpAddr, Ipv4Addr, Ipv6Addr, SocketAddr};
use std::sync::Mutex;
use std::time::Duration;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::time::Instant;

const ANSWER_TIMEOUT: Duration = Duration::from_millis(1500);
/// How long the servers of a zone are remembered.
const ZONE_KEPT: Duration = Duration::from_secs(600);
/// Servers of a zone that are asked at most.
const SERVERS: usize = 4;
/// Steps down from zone to zone, and names that point at other names.
const STEPS: usize = 10;
const VISIT_TIMEOUT: Duration = Duration::from_secs(5);
/// For all questions about one domain.
const LOOK_TIMEOUT: Duration = Duration::from_secs(10);

const A: u16 = 1;
const NS: u16 = 2;
const CNAME: u16 = 5;
const AAAA: u16 = 28;

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Addresses {
    /// Sorted; never empty.
    Found(Vec<IpAddr>),
    /// The domain has no address record.
    None,
    /// Nobody could be asked.
    Unknown,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Visit {
    /// An ingress machine of this cluster.
    Ours,
    /// Something else, or an address that is not asked.
    Other,
    Silent,
}

/// Whether `address` is one of the internet's: nothing private, of one machine or link, reserved,
/// or that leads to such an address by another protocol. Those for examples lead nowhere, which is
/// no harm.
pub fn is_public(address: IpAddr) -> bool {
    let address = match address {
        IpAddr::V6(v6) => v6.to_ipv4_mapped().map_or(address, IpAddr::V4),
        v4 => v4,
    };
    match address {
        IpAddr::V4(ip) => {
            let [a, b, c, _] = ip.octets();
            !(ip.is_private()
                || ip.is_loopback()
                || ip.is_link_local()
                || ip.is_multicast()
                || a == 0
                || a >= 240
                || (a == 100 && (64..128).contains(&b))
                || (a == 192 && b == 0 && c == 0)
                || (a == 198 && (18..20).contains(&b)))
        }
        // Global unicast, without Teredo and the like (2001::/23) and 6to4.
        IpAddr::V6(ip) => {
            let [a, b, ..] = ip.segments();
            a & 0xe000 == 0x2000 && !(a == 0x2001 && b < 0x200) && a != 0x2002
        }
    }
}

/// Asks at `address` for the answer to a check that nobody ordered: only this cluster's ingress
/// knows it. `own`: the addresses of its ingress machines.
pub async fn visit(address: IpAddr, domain: &str, fingerprint: &str, own: &[IpAddr]) -> Visit {
    // A machine says itself which addresses it has, so those are looked at too: never this machine
    // or a cloud's metadata service.
    let policy = crate::contract::validate::webhook::TargetPolicy::default();
    let allowed =
        (is_public(address) || own.contains(&address)) && policy.refusal(address, 80).is_none();
    if fingerprint.is_empty() || !allowed {
        return Visit::Other;
    }
    let token = format!("nca-{}", hex::encode(rand::rng().random::<[u8; 12]>()));
    let request = hyper::Request::builder()
        .uri(format!("/.well-known/acme-challenge/{token}"))
        .header(hyper::header::HOST, domain)
        .body(http_body_util::Full::new(bytes::Bytes::new()));
    let Ok(request) = request else {
        return Visit::Other;
    };
    let asked =
        crate::api::http::send(SocketAddr::new(address, 80), None, request, VISIT_TIMEOUT).await;
    let Ok(response) = asked else {
        return Visit::Silent;
    };
    let ok = response.status() == hyper::StatusCode::OK;
    let body = tokio::time::timeout(
        VISIT_TIMEOUT,
        http_body_util::BodyExt::collect(http_body_util::Limited::new(response.into_body(), 4096)),
    )
    .await;
    let answer = format!("{token}.{fingerprint}");
    match body {
        Ok(Ok(body)) if ok => match body.to_bytes() == answer.as_bytes() {
            true => Visit::Ours,
            false => Visit::Other,
        },
        _ => Visit::Other,
    }
}

/// Whether something accepts connections there.
pub async fn open(address: IpAddr, port: u16) -> bool {
    let policy = crate::contract::validate::webhook::TargetPolicy::default();
    policy.refusal(address, port).is_none()
        && matches!(
            tokio::time::timeout(
                VISIT_TIMEOUT,
                tokio::net::TcpStream::connect((address, port))
            )
            .await,
            Ok(Ok(_))
        )
}

/// The zones whose servers are known, for everything that looks a domain up.
#[derive(Default)]
pub struct Looker {
    zones: Mutex<HashMap<String, (Vec<IpAddr>, Instant)>>,
}

impl Looker {
    pub async fn addresses(&self, domain: &str) -> Addresses {
        tokio::time::timeout(LOOK_TIMEOUT, self.find(domain))
            .await
            .unwrap_or(Addresses::Unknown)
    }

    async fn find(&self, domain: &str) -> Addresses {
        let resolvers = crate::net::dns::host_resolvers(Ipv4Addr::UNSPECIFIED.into());
        let mut name = domain.to_string();
        for _ in 0..STEPS {
            let servers = self.servers_for(&name, &resolvers).await;
            let asked = match servers.is_empty() {
                true => None,
                false => from_zone(&name, servers).await,
            };
            let (mut found, next) = match asked {
                Some(answer) => answer,
                None => match both(&name, &resolvers, true).await {
                    Some(answer) => answer.split(),
                    None => return Addresses::Unknown,
                },
            };
            if !found.is_empty() {
                found.sort();
                found.dedup();
                return Addresses::Found(found);
            }
            match next {
                Some(next) if next != name => name = next,
                _ => return Addresses::None,
            }
        }
        Addresses::None
    }

    /// The public servers of the zone `name` is in: of the nearest name above it that has some.
    /// Empty when none is known. The machine's resolver answers for a zone with none but private
    /// ones.
    async fn servers_for(&self, name: &str, resolvers: &[SocketAddr]) -> Vec<IpAddr> {
        let mut zone = name;
        while let Some((_, above)) = zone.split_once('.') {
            zone = above;
            let known = lock(&self.zones)
                .get(zone)
                .filter(|(_, at)| at.elapsed() < ZONE_KEPT)
                .map(|(servers, _)| servers.clone());
            let servers = match known {
                Some(servers) => servers,
                None => {
                    let Some(answer) = ask_any(resolvers, zone, NS, true).await else {
                        return Vec::new();
                    };
                    let mut servers = Vec::new();
                    for server in answer.names(&answer.answers, NS, zone).take(SERVERS) {
                        if let Some(answer) = both(server, resolvers, true).await {
                            servers.extend(answer.split().0.into_iter().filter(|a| is_public(*a)));
                        }
                    }
                    let mut zones = lock(&self.zones);
                    zones.retain(|_, (_, at)| at.elapsed() < ZONE_KEPT);
                    zones.insert(zone.to_string(), (servers.clone(), Instant::now()));
                    servers
                }
            };
            if !servers.is_empty() {
                return servers;
            }
        }
        Vec::new()
    }
}

fn lock<T>(mutex: &Mutex<T>) -> std::sync::MutexGuard<'_, T> {
    mutex.lock().unwrap_or_else(|e| e.into_inner())
}

/// The addresses of `name` and the name it points at, from the servers of its zone or of one below
/// that they name. `None`: none of them answered.
async fn from_zone(name: &str, servers: Vec<IpAddr>) -> Option<(Vec<IpAddr>, Option<String>)> {
    let mut servers: Vec<SocketAddr> = at_port(&servers);
    for _ in 0..STEPS {
        let answer = both(name, &servers, false).await?;
        if !answer.answers.is_empty() || answer.authoritative {
            return Some(answer.split());
        }
        // The zone below: its servers' addresses come along, or are looked up like any name.
        let below: Vec<String> = answer
            .authority
            .iter()
            .filter_map(|r| match &r.data {
                Data::Name(server) if r.kind == NS => Some(server.clone()),
                _ => None,
            })
            .collect();
        let mut next: Vec<IpAddr> = answer
            .additional
            .iter()
            .filter(|r| below.contains(&r.name))
            .filter_map(Record::address)
            .collect();
        next.retain(|a| is_public(*a));
        if next.is_empty() {
            let resolvers = crate::net::dns::host_resolvers(Ipv4Addr::UNSPECIFIED.into());
            for server in below.iter().take(SERVERS) {
                if let Some(answer) = both(server, &resolvers, true).await {
                    next.extend(answer.split().0.into_iter().filter(|a| is_public(*a)));
                }
            }
        }
        if next.is_empty() {
            return None;
        }
        servers = at_port(&next);
    }
    None
}

fn at_port(servers: &[IpAddr]) -> Vec<SocketAddr> {
    // IPv4 first: many machines have no way out over IPv6.
    let mut servers: Vec<SocketAddr> = servers.iter().map(|ip| SocketAddr::new(*ip, 53)).collect();
    servers.sort();
    servers.dedup();
    servers.truncate(2 * SERVERS);
    servers
}

// ───────────────────────────── questions and answers ─────────────────────────────

enum Data {
    Address(IpAddr),
    Name(String),
    Other,
}

struct Record {
    name: String,
    kind: u16,
    data: Data,
}

impl Record {
    fn address(&self) -> Option<IpAddr> {
        match self.data {
            Data::Address(ip) => Some(ip),
            _ => None,
        }
    }
}

struct Answer {
    authoritative: bool,
    answers: Vec<Record>,
    authority: Vec<Record>,
    additional: Vec<Record>,
}

impl Answer {
    fn names<'a>(
        &self,
        records: &'a [Record],
        kind: u16,
        of: &'a str,
    ) -> impl Iterator<Item = &'a str> + use<'a> {
        records.iter().filter_map(move |r| match &r.data {
            Data::Name(name) if r.kind == kind && r.name == of => Some(name.as_str()),
            _ => None,
        })
    }

    /// The addresses, and the last name the asked one points at.
    fn split(self) -> (Vec<IpAddr>, Option<String>) {
        let found = self.answers.iter().filter_map(Record::address).collect();
        let next = self.answers.into_iter().rev().find_map(|r| match r.data {
            Data::Name(name) if r.kind == CNAME => Some(name),
            _ => None,
        });
        (found, next)
    }
}

/// The IPv4 and IPv6 addresses of `name` in one answer. `None` unless both questions were
/// answered: half an answer could say that a domain has no address.
async fn both(name: &str, servers: &[SocketAddr], recursive: bool) -> Option<Answer> {
    let (v4, v6) = tokio::join!(
        ask_any(servers, name, A, recursive),
        ask_any(servers, name, AAAA, recursive)
    );
    match (v4, v6) {
        (Some(mut v4), Some(v6)) => {
            v4.authoritative &= v6.authoritative || !v4.answers.is_empty();
            v4.answers.extend(v6.answers);
            v4.authority.extend(v6.authority);
            v4.additional.extend(v6.additional);
            Some(v4)
        }
        (Some(one), None) | (None, Some(one)) if !one.answers.is_empty() => Some(one),
        _ => None,
    }
}

/// The first usable answer of `servers`, asked one after the other.
async fn ask_any(servers: &[SocketAddr], name: &str, kind: u16, recursive: bool) -> Option<Answer> {
    for server in servers.iter().take(SERVERS) {
        if let Some(answer) = ask(*server, name, kind, recursive).await {
            return Some(answer);
        }
    }
    None
}

async fn ask(server: SocketAddr, name: &str, kind: u16, recursive: bool) -> Option<Answer> {
    let id: u16 = rand::rng().random();
    let question = question(id, name, kind, recursive)?;
    let udp = async {
        let local: SocketAddr = match server {
            SocketAddr::V4(_) => (Ipv4Addr::UNSPECIFIED, 0).into(),
            SocketAddr::V6(_) => (Ipv6Addr::UNSPECIFIED, 0).into(),
        };
        let socket = tokio::net::UdpSocket::bind(local).await.ok()?;
        socket.connect(server).await.ok()?;
        socket.send(&question).await.ok()?;
        let mut buffer = vec![0u8; 4096];
        loop {
            let n = socket.recv(&mut buffer).await.ok()?;
            if let Some(reply) = Reply::parse(&buffer[..n], id, name) {
                return Some(reply);
            }
        }
    };
    let reply = tokio::time::timeout(ANSWER_TIMEOUT, udp).await.ok()??;
    let reply = if reply.truncated {
        let tcp = async {
            let mut stream = tokio::net::TcpStream::connect(server).await.ok()?;
            let mut framed = u16::try_from(question.len()).ok()?.to_be_bytes().to_vec();
            framed.extend_from_slice(&question);
            stream.write_all(&framed).await.ok()?;
            let length = stream.read_u16().await.ok()?;
            let mut buffer = vec![0u8; usize::from(length)];
            stream.read_exact(&mut buffer).await.ok()?;
            Reply::parse(&buffer, id, name)
        };
        tokio::time::timeout(ANSWER_TIMEOUT, tcp).await.ok()??
    } else {
        reply
    };
    // 0: answered. 3: the name does not exist. Anything else says nothing about the name.
    matches!(reply.code, 0 | 3).then_some(reply.answer)
}

fn question(id: u16, name: &str, kind: u16, recursive: bool) -> Option<Vec<u8>> {
    let mut out = Vec::with_capacity(name.len() + 18);
    out.extend_from_slice(&id.to_be_bytes());
    out.extend_from_slice(&if recursive { 0x0100u16 } else { 0 }.to_be_bytes());
    out.extend_from_slice(&[0, 1, 0, 0, 0, 0, 0, 0]);
    for label in name.split('.').filter(|label| !label.is_empty()) {
        let length = u8::try_from(label.len()).ok().filter(|n| *n < 64)?;
        out.push(length);
        out.extend_from_slice(label.as_bytes());
    }
    out.push(0);
    out.extend_from_slice(&kind.to_be_bytes());
    out.extend_from_slice(&1u16.to_be_bytes());
    Some(out)
}

struct Reply {
    code: u8,
    truncated: bool,
    answer: Answer,
}

impl Reply {
    /// `None` for what is no answer to this question.
    fn parse(b: &[u8], id: u16, name: &str) -> Option<Reply> {
        let u16_at = |at: usize| Some(u16::from_be_bytes([*b.get(at)?, *b.get(at + 1)?]));
        let flags = u16_at(2)?;
        if u16_at(0)? != id || flags & 0x8000 == 0 {
            return None;
        }
        let mut at = 12;
        for _ in 0..u16_at(4)? {
            let (asked, next) = name_at(b, at)?;
            if asked != name {
                return None;
            }
            at = next + 4;
        }
        let truncated = flags & 0x0200 != 0;
        let mut answer = Answer {
            authoritative: flags & 0x0400 != 0,
            answers: Vec::new(),
            authority: Vec::new(),
            additional: Vec::new(),
        };
        for (count, list) in [
            (u16_at(6)?, &mut answer.answers),
            (u16_at(8)?, &mut answer.authority),
            (u16_at(10)?, &mut answer.additional),
        ] {
            for _ in 0..count {
                let Some((record, next)) = record_at(b, at) else {
                    // What was cut off is asked for again over TCP.
                    if truncated {
                        break;
                    }
                    return None;
                };
                list.push(record);
                at = next;
            }
        }
        Some(Reply {
            code: (flags & 0x000f) as u8,
            truncated,
            answer,
        })
    }
}

fn record_at(b: &[u8], at: usize) -> Option<(Record, usize)> {
    let (name, at) = name_at(b, at)?;
    let head = b.get(at..at + 10)?;
    let kind = u16::from_be_bytes([head[0], head[1]]);
    let length = usize::from(u16::from_be_bytes([head[8], head[9]]));
    let start = at + 10;
    let bytes = b.get(start..start + length)?;
    let data = match kind {
        A => Data::Address(<[u8; 4]>::try_from(bytes).ok()?.into()),
        AAAA => Data::Address(<[u8; 16]>::try_from(bytes).ok()?.into()),
        NS | CNAME => Data::Name(name_at(b, start)?.0),
        _ => Data::Other,
    };
    Some((Record { name, kind, data }, start + length))
}

/// The name at `at`, in lower case and without its last dot, and where what follows it starts.
fn name_at(b: &[u8], at: usize) -> Option<(String, usize)> {
    let mut out = String::new();
    let mut at = at;
    let mut end = None;
    // Each jump goes back to an earlier name; a loop of them ends here.
    for _ in 0..128 {
        let length = *b.get(at)?;
        if length == 0 {
            return Some((out, end.unwrap_or(at + 1)));
        }
        if length & 0xc0 == 0xc0 {
            end = end.or(Some(at + 2));
            at = usize::from(u16::from_be_bytes([length & 0x3f, *b.get(at + 1)?]));
            continue;
        }
        if length > 63 {
            return None;
        }
        let label = b.get(at + 1..at + 1 + usize::from(length))?;
        if !out.is_empty() {
            out.push('.');
        }
        out.extend(label.iter().map(|c| char::from(c.to_ascii_lowercase())));
        if out.len() > 255 {
            return None;
        }
        at += 1 + usize::from(length);
    }
    None
}
