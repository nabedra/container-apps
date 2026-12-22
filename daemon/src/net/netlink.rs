//! Netlink: the kernel's interface for network settings, the one `ip` uses itself. A request
//! is a function call of tens of microseconds where a program costs milliseconds.
//!
//! [`Socket`] speaks any netlink protocol ([`Message`] builds a request, [`attributes`] reads
//! an answer). The rest is route netlink: links, addresses, routes and neighbours of the
//! namespace the socket was opened in ([`pod_network`] makes a pod's).
//!
//! Every call here blocks for as long as the kernel works on it: run it with [`blocking`].

use crate::types::Ipv4Net;
use crate::{Error, Result};
use std::ffi::c_int;
use std::io;
use std::net::Ipv4Addr;
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
use std::path::Path;

/// Upper bound on the wait for one answer.
const ANSWER_TIMEOUT_SECS: i64 = 15;
/// A dump the kernel marks as interrupted (the table changed meanwhile) is read again.
const DUMP_ATTEMPTS: usize = 10;
/// Larger than any message the kernel puts in one answer.
const RECEIVE_BUFFER: usize = 64 * 1024;
const NLMSG_HEADER: usize = 16;
/// Missing in `libc`: the text of an extended acknowledgement, the peer of a new veth, and
/// how the kernel numbers the network namespaces a namespace knows.
const NLMSGERR_ATTR_MSG: u16 = 1;
const VETH_INFO_PEER: u16 = 1;
const NETNSA_NSID: u16 = 1;
const NETNSA_FD: u16 = 3;

const UP: u32 = libc::IFF_UP as u32;

/// Runs `f` on the blocking pool.
pub(crate) async fn blocking<T: Send + 'static>(
    f: impl FnOnce() -> Result<T> + Send + 'static,
) -> Result<T> {
    crate::probe::blocking(f).await.map_err(Error::internal)?
}

/// What the kernel answered instead of doing it: the operation, the error and its reason.
#[derive(Debug)]
pub(crate) struct Refused {
    pub errno: i32,
    message: String,
}

impl Refused {
    fn new(what: &str, errno: i32, reason: &str) -> Self {
        let error = io::Error::from_raw_os_error(errno);
        let reason = if reason.is_empty() {
            String::new()
        } else {
            format!(": {reason}")
        };
        Self {
            errno,
            message: format!("{what}: {error}{reason}"),
        }
    }

    fn last(what: &str) -> Self {
        Self::new(
            what,
            io::Error::last_os_error().raw_os_error().unwrap_or(0),
            "",
        )
    }
}

impl From<Refused> for Error {
    fn from(refused: Refused) -> Self {
        Error::unavailable(refused.message)
    }
}

type Answer<T> = std::result::Result<T, Refused>;

/// The body of a request: the protocol's fixed header, then attributes.
pub(crate) struct Message(Vec<u8>);

impl Message {
    pub fn new(header: &[u8]) -> Self {
        Self(header.to_vec())
    }

    pub fn attr(mut self, kind: u16, value: &[u8]) -> Self {
        self.0
            .extend_from_slice(&((value.len() + 4) as u16).to_ne_bytes());
        self.0.extend_from_slice(&kind.to_ne_bytes());
        self.0.extend_from_slice(value);
        self.0.resize(self.0.len().next_multiple_of(4), 0);
        self
    }

    pub fn string(self, kind: u16, value: &str) -> Self {
        self.attr(kind, &[value.as_bytes(), b"\0"].concat())
    }

    pub fn nest(self, kind: u16, inner: Message) -> Self {
        self.attr(kind | libc::NLA_F_NESTED as u16, &inner.0)
    }
}

/// The attributes in `bytes`, by kind.
pub(crate) fn attributes(mut bytes: &[u8]) -> impl Iterator<Item = (u16, &[u8])> {
    std::iter::from_fn(move || {
        let len = usize::from(u16_at(bytes, 0)?);
        let kind = u16_at(bytes, 2)? & libc::NLA_TYPE_MASK as u16;
        let value = bytes.get(4..len)?;
        bytes = bytes.get(len.next_multiple_of(4)..).unwrap_or_default();
        Some((kind, value))
    })
}

fn u16_at(bytes: &[u8], at: usize) -> Option<u16> {
    Some(u16::from_ne_bytes(bytes.get(at..at + 2)?.try_into().ok()?))
}

fn u32_at(bytes: &[u8], at: usize) -> Option<u32> {
    Some(u32::from_ne_bytes(bytes.get(at..at + 4)?.try_into().ok()?))
}

fn text(value: &[u8]) -> String {
    let end = value.iter().position(|b| *b == 0).unwrap_or(value.len());
    String::from_utf8_lossy(&value[..end]).into_owned()
}

fn address(value: &[u8]) -> Option<Ipv4Addr> {
    Some(Ipv4Addr::from(<[u8; 4]>::try_from(value).ok()?))
}

/// One netlink socket. It belongs to the network namespace it was opened in.
pub(crate) struct Socket {
    fd: OwnedFd,
    sequence: u32,
}

impl Socket {
    pub fn open(protocol: c_int) -> Result<Self> {
        let flags = libc::SOCK_RAW | libc::SOCK_CLOEXEC;
        // SAFETY: plain system call; the descriptor is owned right after the check.
        let fd = unsafe { libc::socket(libc::AF_NETLINK, flags, protocol) };
        if fd < 0 {
            return Err(Refused::last("open a netlink socket").into());
        }
        // SAFETY: `fd` is a new, open descriptor that nothing else owns.
        let fd = unsafe { OwnedFd::from_raw_fd(fd) };
        let timeout = libc::timeval {
            tv_sec: ANSWER_TIMEOUT_SECS,
            tv_usec: 0,
        };
        set_option(&fd, libc::SOL_SOCKET, libc::SO_RCVTIMEO, &timeout)?;
        // The reason of a refusal in words, and without a copy of the request: both only
        // make an error better, so a kernel without them is fine.
        for option in [libc::NETLINK_EXT_ACK, libc::NETLINK_CAP_ACK] {
            let _ = set_option(&fd, libc::SOL_NETLINK, option, &(1 as c_int));
        }
        Ok(Self { fd, sequence: 0 })
    }

    /// A route netlink socket in this process's network namespace.
    pub fn route() -> Result<Self> {
        Self::open(libc::NETLINK_ROUTE)
    }

    /// Sends one request and returns the payloads of its answer. `what` names the operation
    /// in an error.
    pub fn call(
        &mut self,
        what: &str,
        kind: u16,
        flags: c_int,
        body: &Message,
    ) -> Answer<Vec<Vec<u8>>> {
        for _ in 0..DUMP_ATTEMPTS {
            if let Some(answer) = self.attempt(what, kind, flags, body)? {
                return Ok(answer);
            }
        }
        Err(Refused::new(what, libc::EINTR, "the table keeps changing"))
    }

    /// `None`: the kernel marked the dump as interrupted.
    fn attempt(
        &mut self,
        what: &str,
        kind: u16,
        flags: c_int,
        body: &Message,
    ) -> Answer<Option<Vec<Vec<u8>>>> {
        self.sequence = self.sequence.wrapping_add(1);
        let flags = (libc::NLM_F_REQUEST | libc::NLM_F_ACK | flags) as u16;
        let mut request = Vec::with_capacity(NLMSG_HEADER + body.0.len());
        request.extend_from_slice(&((NLMSG_HEADER + body.0.len()) as u32).to_ne_bytes());
        request.extend_from_slice(&kind.to_ne_bytes());
        request.extend_from_slice(&flags.to_ne_bytes());
        request.extend_from_slice(&self.sequence.to_ne_bytes());
        request.extend_from_slice(&0u32.to_ne_bytes());
        request.extend_from_slice(&body.0);
        // SAFETY: the pointer and length describe `request`, which outlives the call.
        let sent = unsafe {
            libc::send(
                self.fd.as_raw_fd(),
                request.as_ptr().cast(),
                request.len(),
                0,
            )
        };
        if sent < 0 {
            return Err(Refused::last(what));
        }
        let mut answer = Vec::new();
        let mut interrupted = false;
        let mut buffer = vec![0u8; RECEIVE_BUFFER];
        loop {
            // SAFETY: the pointer and length describe `buffer`.
            let received = unsafe {
                libc::recv(
                    self.fd.as_raw_fd(),
                    buffer.as_mut_ptr().cast(),
                    buffer.len(),
                    libc::MSG_TRUNC,
                )
            };
            if received < 0 {
                let refused = Refused::last(what);
                if refused.errno == libc::EINTR {
                    continue;
                }
                return Err(refused);
            }
            let Some(mut rest) = buffer.get(..received as usize) else {
                return Err(Refused::new(what, libc::EMSGSIZE, ""));
            };
            while let Some(len) = u32_at(rest, 0).map(|len| len as usize) {
                let Some(payload) = rest.get(NLMSG_HEADER..len) else {
                    return Err(Refused::new(what, libc::EBADMSG, ""));
                };
                let kind = c_int::from(u16_at(rest, 4).unwrap_or(0));
                let flags = c_int::from(u16_at(rest, 6).unwrap_or(0));
                // An answer to a request that timed out earlier is not ours.
                if u32_at(rest, 8) == Some(self.sequence) {
                    interrupted |= flags & libc::NLM_F_DUMP_INTR != 0;
                    if kind == libc::NLMSG_ERROR || kind == libc::NLMSG_DONE {
                        let code = u32_at(payload, 0).map_or(0, |code| code as i32);
                        if code < 0 {
                            return Err(Refused::new(what, -code, &reason(kind, flags, payload)));
                        }
                        return Ok((!interrupted).then_some(answer));
                    }
                    answer.push(payload.to_vec());
                }
                rest = rest.get(len.next_multiple_of(4)..).unwrap_or_default();
            }
        }
    }
}

/// The kernel's words for a refusal, where it gave any.
fn reason(kind: c_int, flags: c_int, payload: &[u8]) -> String {
    if flags & libc::NLM_F_ACK_TLVS == 0 {
        return String::new();
    }
    // An error repeats the header of the request (without its body: `NETLINK_CAP_ACK`).
    let at = if kind == libc::NLMSG_ERROR {
        4 + NLMSG_HEADER
    } else {
        4
    };
    attributes(payload.get(at..).unwrap_or_default())
        .find(|(kind, _)| *kind == NLMSGERR_ATTR_MSG)
        .map_or_else(String::new, |(_, value)| text(value))
}

fn set_option<T>(fd: &OwnedFd, level: c_int, option: c_int, value: &T) -> Result<()> {
    // SAFETY: the pointer and length describe `value`.
    let set = unsafe {
        libc::setsockopt(
            fd.as_raw_fd(),
            level,
            option,
            std::ptr::from_ref(value).cast(),
            size_of::<T>() as libc::socklen_t,
        )
    };
    if set != 0 {
        return Err(Refused::last("set up a netlink socket").into());
    }
    Ok(())
}

// ───────────────────────────── route netlink ─────────────────────────────

/// What `ip link show` tells of a link, as far as `net` asks.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub(crate) struct Link {
    pub index: u32,
    pub name: String,
    /// `veth`, `wireguard`, ...; empty for a physical one.
    pub kind: String,
    pub up: bool,
    pub mtu: u32,
    pub mac: Option<[u8; 6]>,
    /// The bridge it is a port of.
    pub master: Option<u32>,
    /// The index of its other end, and the number of the network namespace that end is in
    /// when it is another one.
    pub peer: Option<u32>,
    pub peer_namespace: Option<i32>,
}

/// A route of the main table.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct Route {
    pub to: Ipv4Net,
    pub source: Option<Ipv4Addr>,
    pub gateway: Option<Ipv4Addr>,
}

/// `struct ifinfomsg`.
fn link_header(index: u32, flags: u32, change: u32) -> Vec<u8> {
    let mut header = vec![0u8; 4];
    for field in [index, flags, change] {
        header.extend_from_slice(&field.to_ne_bytes());
    }
    header
}

/// `struct rtmsg` for the IPv4 main table.
fn route_header(prefix: u8, protocol: u8, scope: u8, kind: u8) -> [u8; 12] {
    let (family, table) = (libc::AF_INET as u8, libc::RT_TABLE_MAIN);
    [
        family, prefix, 0, 0, table, protocol, scope, kind, 0, 0, 0, 0,
    ]
}

fn parse_link(payload: &[u8]) -> Option<Link> {
    let mut link = Link {
        index: u32_at(payload, 4)?,
        up: u32_at(payload, 8)? & UP != 0,
        ..Link::default()
    };
    for (kind, value) in attributes(payload.get(16..)?) {
        match kind {
            libc::IFLA_IFNAME => link.name = text(value),
            libc::IFLA_MTU => link.mtu = u32_at(value, 0)?,
            libc::IFLA_ADDRESS => link.mac = value.try_into().ok(),
            libc::IFLA_MASTER => link.master = u32_at(value, 0),
            libc::IFLA_LINK => link.peer = u32_at(value, 0),
            libc::IFLA_LINK_NETNSID => link.peer_namespace = u32_at(value, 0).map(|id| id as i32),
            libc::IFLA_LINKINFO => {
                link.kind = attributes(value)
                    .find(|(kind, _)| *kind == libc::IFLA_INFO_KIND)
                    .map_or_else(String::new, |(_, value)| text(value));
            }
            _ => {}
        }
    }
    Some(link)
}

impl Socket {
    /// The links of another network namespace, by its number ([`Socket::namespace`]).
    pub fn links_of(&mut self, namespace: i32) -> Result<Vec<Link>> {
        let all = Message::new(&link_header(0, 0, 0))
            .attr(libc::IFLA_TARGET_NETNSID, &namespace.to_ne_bytes());
        let answer = self.call(
            "list a pod's links",
            libc::RTM_GETLINK,
            libc::NLM_F_DUMP,
            &all,
        )?;
        Ok(answer.iter().filter_map(|link| parse_link(link)).collect())
    }

    /// The number by which this namespace knows the one of `file` (`/proc/PID/ns/net`), as in
    /// [`Link::peer_namespace`]. It has one once a veth pair connects the two.
    pub fn namespace(&mut self, file: &std::fs::File) -> Result<i32> {
        // `struct rtgenmsg`, padded.
        let of = Message::new(&[0; 4]).attr(NETNSA_FD, &file.as_raw_fd().to_ne_bytes());
        let answer = self.call("number a network namespace", libc::RTM_GETNSID, 0, &of)?;
        answer
            .first()
            .and_then(|payload| {
                attributes(payload.get(4..)?).find(|(kind, _)| *kind == NETNSA_NSID)
            })
            .and_then(|(_, value)| Some(u32_at(value, 0)? as i32))
            .filter(|number| *number >= 0)
            .ok_or_else(|| Error::unavailable("no veth pair leads to the network namespace"))
    }

    /// The link called `name`, `None` when there is none.
    pub fn link(&mut self, name: &str) -> Result<Option<Link>> {
        let named = Message::new(&link_header(0, 0, 0)).string(libc::IFLA_IFNAME, name);
        self.read_link(&format!("read link {name}"), &named)
    }

    pub fn link_at(&mut self, index: u32) -> Result<Option<Link>> {
        let numbered = Message::new(&link_header(index, 0, 0));
        self.read_link(&format!("read link {index}"), &numbered)
    }

    fn read_link(&mut self, what: &str, which: &Message) -> Result<Option<Link>> {
        match self.call(what, libc::RTM_GETLINK, 0, which) {
            Ok(answer) => Ok(answer.first().and_then(|link| parse_link(link))),
            Err(refused) if refused.errno == libc::ENODEV => Ok(None),
            Err(refused) => Err(refused.into()),
        }
    }

    /// Deletes the link called `name`; whether there was one.
    pub fn delete_link(&mut self, name: &str) -> Result<bool> {
        let named = Message::new(&link_header(0, 0, 0)).string(libc::IFLA_IFNAME, name);
        self.delete(&format!("delete link {name}"), libc::RTM_DELLINK, &named)
    }

    /// Brings the link up with `mtu`.
    pub fn set_link_up(&mut self, index: u32, mtu: u32) -> Result<()> {
        let link =
            Message::new(&link_header(index, UP, UP)).attr(libc::IFLA_MTU, &mtu.to_ne_bytes());
        self.call("set link up", libc::RTM_NEWLINK, 0, &link)?;
        Ok(())
    }

    /// Makes a bridge that is up, with a MAC address of its own: without one it takes a port's,
    /// and the pods' neighbour entries for it go stale when that port ends.
    pub fn create_bridge(&mut self, name: &str, mac: [u8; 6], mtu: u32) -> Result<()> {
        let bridge = Message::new(&link_header(0, UP, UP))
            .string(libc::IFLA_IFNAME, name)
            .attr(libc::IFLA_ADDRESS, &mac)
            .attr(libc::IFLA_MTU, &mtu.to_ne_bytes())
            .nest(
                libc::IFLA_LINKINFO,
                Message::new(&[]).string(libc::IFLA_INFO_KIND, "bridge"),
            );
        self.create(&format!("make bridge {name}"), libc::RTM_NEWLINK, &bridge)
    }

    pub fn add_address(&mut self, link: u32, addr: Ipv4Net) -> Result<()> {
        // `struct ifaddrmsg`: family, prefix, flags, scope (universe), index.
        let mut header = vec![libc::AF_INET as u8, addr.prefix_len(), 0, 0];
        header.extend_from_slice(&link.to_ne_bytes());
        let message = Message::new(&header)
            .attr(libc::IFA_LOCAL, &addr.addr().octets())
            .attr(libc::IFA_ADDRESS, &addr.addr().octets())
            .attr(libc::IFA_BROADCAST, &addr.broadcast().octets());
        self.create(&format!("add address {addr}"), libc::RTM_NEWADDR, &message)
    }

    /// The IPv4 routes of the main table through `link`.
    pub fn routes(&mut self, link: u32) -> Result<Vec<Route>> {
        let all = Message::new(&route_header(0, 0, 0, 0));
        let answer = self.call("list routes", libc::RTM_GETROUTE, libc::NLM_F_DUMP, &all)?;
        let parse = |payload: &Vec<u8>| {
            let (prefix, table) = (*payload.get(1)?, *payload.get(4)?);
            let (mut to, mut out) = (Ipv4Addr::UNSPECIFIED, None);
            let (mut source, mut gateway) = (None, None);
            for (kind, value) in attributes(payload.get(12..)?) {
                match kind {
                    libc::RTA_DST => to = address(value)?,
                    libc::RTA_OIF => out = u32_at(value, 0),
                    libc::RTA_PREFSRC => source = address(value),
                    libc::RTA_GATEWAY => gateway = address(value),
                    _ => {}
                }
            }
            (table == libc::RT_TABLE_MAIN && out == Some(link)).then_some(Route {
                to: Ipv4Net::new(to, prefix).ok()?,
                source,
                gateway,
            })
        };
        Ok(answer.iter().filter_map(parse).collect())
    }

    /// `ip route replace TO dev LINK src SOURCE`.
    pub fn replace_route(&mut self, to: Ipv4Net, link: u32, source: Ipv4Addr) -> Result<()> {
        let header = route_header(
            to.prefix_len(),
            libc::RTPROT_BOOT,
            libc::RT_SCOPE_LINK,
            libc::RTN_UNICAST,
        );
        let route = Message::new(&header)
            .attr(libc::RTA_DST, &to.network().octets())
            .attr(libc::RTA_PREFSRC, &source.octets())
            .attr(libc::RTA_OIF, &link.to_ne_bytes());
        let flags = libc::NLM_F_CREATE | libc::NLM_F_REPLACE;
        self.call(
            &format!("set the route to {to}"),
            libc::RTM_NEWROUTE,
            flags,
            &route,
        )?;
        Ok(())
    }

    pub fn add_default_route(&mut self, link: u32, gateway: Ipv4Addr) -> Result<()> {
        let header = route_header(
            0,
            libc::RTPROT_BOOT,
            libc::RT_SCOPE_UNIVERSE,
            libc::RTN_UNICAST,
        );
        let route = Message::new(&header)
            .attr(libc::RTA_GATEWAY, &gateway.octets())
            .attr(libc::RTA_OIF, &link.to_ne_bytes());
        self.create("add the default route", libc::RTM_NEWROUTE, &route)
    }

    /// Deletes the route to `to` through `link`; whether there was one.
    pub fn delete_route(&mut self, to: Ipv4Net, link: u32) -> Result<bool> {
        let route = Message::new(&route_header(to.prefix_len(), 0, libc::RT_SCOPE_NOWHERE, 0))
            .attr(libc::RTA_DST, &to.network().octets())
            .attr(libc::RTA_OIF, &link.to_ne_bytes());
        self.delete(
            &format!("delete the route to {to}"),
            libc::RTM_DELROUTE,
            &route,
        )
    }

    /// Forgets what the kernel learned about `addr` on `link`; whether it knew anything.
    pub fn delete_neighbour(&mut self, addr: Ipv4Addr, link: u32) -> Result<bool> {
        // `struct ndmsg`: family, padding, index, state, flags, type.
        let mut header = vec![libc::AF_INET as u8, 0, 0, 0];
        header.extend_from_slice(&link.to_ne_bytes());
        header.extend_from_slice(&[0; 4]);
        let entry = Message::new(&header).attr(libc::NDA_DST, &addr.octets());
        self.delete(
            &format!("forget neighbour {addr}"),
            libc::RTM_DELNEIGH,
            &entry,
        )
    }

    fn create(&mut self, what: &str, kind: u16, message: &Message) -> Result<()> {
        self.call(what, kind, libc::NLM_F_CREATE | libc::NLM_F_EXCL, message)?;
        Ok(())
    }

    fn delete(&mut self, what: &str, kind: u16, message: &Message) -> Result<bool> {
        match self.call(what, kind, 0, message) {
            Ok(_) => Ok(true),
            // The errors of a link, a route and a neighbour that is not there.
            Err(e) if [libc::ENODEV, libc::ESRCH, libc::ENOENT].contains(&e.errno) => Ok(false),
            Err(refused) => Err(refused.into()),
        }
    }
}

/// A pod's cable: what [`pod_network`] makes.
#[derive(Clone, Debug)]
pub struct PodCable {
    /// The bridge the host end becomes a port of.
    pub bridge: String,
    /// The name of the host end: unique on the machine, at most 15 bytes.
    pub host_device: String,
    /// The name of the pod's end, `eth0`.
    pub pod_device: String,
    pub mac: [u8; 6],
    /// The pod's address with the prefix of its network.
    pub address: Ipv4Net,
    pub gateway: Ipv4Addr,
    pub mtu: u32,
}

/// Makes a network namespace that is connected to the bridge: a veth pair with one end in it
/// (name, MAC, address, default route) and the other a port of the bridge, both up. Returns the
/// namespace and the index of the host end. The namespace has no name: the kernel removes it,
/// and the cable with it, once its file is closed and no process is in it, however that comes
/// about. The caller stays responsible for the pod's guard (`net::ports`).
pub async fn pod_network(cable: PodCable) -> Result<(std::fs::File, u32)> {
    super::valid_ifname(&cable.host_device)?;
    super::valid_ifname(&cable.pod_device)?;
    blocking(move || {
        let host = Socket::route()?;
        // The thread leaves this process's namespace for the new one, and ends there.
        std::thread::Builder::new()
            .name("nca-netns".into())
            .spawn(move || {
                // SAFETY: plain system call; changes this thread only.
                if unsafe { libc::unshare(libc::CLONE_NEWNET) } != 0 {
                    return Err(Refused::last("make a network namespace").into());
                }
                let namespace = std::fs::File::open("/proc/thread-self/ns/net")?;
                let index = plug(host, &namespace, &cable)?;
                Ok((namespace, index))
            })?
            .join()
            .map_err(|_| Error::internal("the network namespace thread panicked"))?
    })
    .await
}

/// Connects `namespace`, in which this thread is, to the bridge in the namespace of `host`.
fn plug(mut host: Socket, namespace: &std::fs::File, cable: &PodCable) -> Result<u32> {
    let mut pod = Socket::route()?;
    let bridge = host
        .link(&cable.bridge)?
        .ok_or_else(|| Error::unavailable(format!("no bridge {}", cable.bridge)))?;
    if let Some(lo) = pod.link("lo")? {
        pod.set_link_up(lo.index, lo.mtu)?;
    }
    let mtu = cable.mtu.to_ne_bytes();
    // The pod's end is born in the pod with its final name: it never shows on the host. The
    // kernel cannot bring it up in the same message.
    let pod_end = Message::new(&link_header(0, 0, 0))
        .string(libc::IFLA_IFNAME, &cable.pod_device)
        .attr(libc::IFLA_ADDRESS, &cable.mac)
        .attr(libc::IFLA_MTU, &mtu)
        .attr(libc::IFLA_NET_NS_FD, &namespace.as_raw_fd().to_ne_bytes());
    let info = Message::new(&[]).string(libc::IFLA_INFO_KIND, "veth").nest(
        libc::IFLA_INFO_DATA,
        Message::new(&[]).nest(VETH_INFO_PEER, pod_end),
    );
    let host_end = Message::new(&link_header(0, UP, UP))
        .string(libc::IFLA_IFNAME, &cable.host_device)
        .attr(libc::IFLA_MTU, &mtu)
        .attr(libc::IFLA_MASTER, &bridge.index.to_ne_bytes())
        .nest(libc::IFLA_LINKINFO, info);
    host.create("plug a pod", libc::RTM_NEWLINK, &host_end)?;
    let end = pod
        .link(&cable.pod_device)?
        .ok_or_else(|| Error::unavailable("the pod's end of its veth is gone"))?;
    // As `docker/pod_runtime.sh` has them, and before the interface says anything.
    for setting in [
        format!("ipv6/conf/{}/disable_ipv6", cable.pod_device),
        format!("ipv4/conf/{}/route_localnet", cable.pod_device),
        format!("ipv4/conf/{}/arp_notify", cable.pod_device),
    ] {
        let written = std::fs::write(Path::new("/proc/sys/net").join(&setting), "1");
        // A kernel without IPv6 has nothing to switch off.
        if let Err(e) = written
            && !(setting.starts_with("ipv6") && e.kind() == io::ErrorKind::NotFound)
        {
            return Err(Error::unavailable(format!("{setting}: {e}")));
        }
    }
    pod.add_address(end.index, cable.address)?;
    pod.set_link_up(end.index, cable.mtu)?;
    pod.add_default_route(end.index, cable.gateway)?;
    end.peer
        .ok_or_else(|| Error::unavailable("the pod's end of its veth has no other end"))
}
