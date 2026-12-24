//! Who gets the new connections of a port that Caddy and our ingress both listen on.
//!
//! Both sockets have `SO_REUSEPORT`, the same address and the same owner, so they form a group in
//! the kernel, and a program of one instruction names the member that gets each connection. The
//! members count from 0 in the order they were opened; when one closes, the last takes its place.
//! Seen in `docs/testing/1.2.6/daemon/helpers/VTAKE-001/kernel.py`.

use crate::{Error, Result};
use std::collections::BTreeSet;
use std::io;
use std::mem::size_of;
use std::net::{IpAddr, Ipv4Addr, Ipv6Addr, SocketAddr};
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
use std::sync::Mutex;
use std::time::Duration;
use tokio::io::{AsyncReadExt, AsyncWriteExt};

/// Without it a connection that was not accepted yet is reset when its socket closes; with it the
/// kernel gives it to another member (Linux 5.14).
const MIGRATE: &str = "/proc/sys/net/ipv4/tcp_migrate_req";
const ANSWER: Duration = Duration::from_secs(5);

/// How many [`Migrate`]s live, and what the host had before the first.
static MIGRATING: Mutex<(usize, Option<String>)> = Mutex::new((0, None));

/// Keeps [`MIGRATE`] on for as long as it lives.
pub(super) struct Migrate(());

impl Migrate {
    pub(super) fn on() -> Migrate {
        let mut migrating = MIGRATING.lock().unwrap_or_else(|e| e.into_inner());
        if migrating.0 == 0 {
            migrating.1 = std::fs::read_to_string(MIGRATE).ok();
            let _ = std::fs::write(MIGRATE, "1");
        }
        migrating.0 += 1;
        Migrate(())
    }
}

impl Drop for Migrate {
    fn drop(&mut self) {
        let mut migrating = MIGRATING.lock().unwrap_or_else(|e| e.into_inner());
        migrating.0 -= 1;
        if migrating.0 == 0
            && let Some(before) = migrating.1.take()
        {
            let _ = std::fs::write(MIGRATE, before);
        }
    }
}

fn set(fd: &OwnedFd, level: i32, option: i32, value: i32) -> io::Result<()> {
    // SAFETY: `value` lives through the call and its size is given.
    let r = unsafe {
        libc::setsockopt(
            fd.as_raw_fd(),
            level,
            option,
            (&raw const value).cast(),
            size_of::<i32>() as u32,
        )
    };
    if r == 0 {
        Ok(())
    } else {
        Err(io::Error::last_os_error())
    }
}

/// Joins the group of `port` as its last member. The address is Caddy's: every address of both
/// families, or of IPv4 on a host without IPv6.
fn join(port: u16) -> io::Result<OwnedFd> {
    let open = |family: i32| -> io::Result<OwnedFd> {
        // SAFETY: no pointers; the result is checked before it is owned.
        let fd = unsafe { libc::socket(family, libc::SOCK_STREAM | libc::SOCK_CLOEXEC, 0) };
        if fd < 0 {
            return Err(io::Error::last_os_error());
        }
        // SAFETY: just opened, and nobody else has it.
        let fd = unsafe { OwnedFd::from_raw_fd(fd) };
        set(&fd, libc::SOL_SOCKET, libc::SO_REUSEADDR, 1)?;
        set(&fd, libc::SOL_SOCKET, libc::SO_REUSEPORT, 1)?;
        Ok(fd)
    };
    let bound = |r: i32| match r {
        0 => Ok(()),
        _ => Err(io::Error::last_os_error()),
    };
    match open(libc::AF_INET6) {
        Ok(fd) => {
            set(&fd, libc::IPPROTO_IPV6, libc::IPV6_V6ONLY, 0)?;
            // SAFETY: all zeros is a valid address: `::`, port 0.
            let mut at: libc::sockaddr_in6 = unsafe { std::mem::zeroed() };
            at.sin6_family = libc::AF_INET6 as u16;
            at.sin6_port = port.to_be();
            // SAFETY: `at` is a socket address of the size given.
            bound(unsafe {
                libc::bind(
                    fd.as_raw_fd(),
                    (&raw const at).cast(),
                    size_of::<libc::sockaddr_in6>() as u32,
                )
            })?;
            Ok(fd)
        }
        Err(e) if e.raw_os_error() == Some(libc::EAFNOSUPPORT) => {
            let fd = open(libc::AF_INET)?;
            // SAFETY: as above, `0.0.0.0`.
            let mut at: libc::sockaddr_in = unsafe { std::mem::zeroed() };
            at.sin_family = libc::AF_INET as u16;
            at.sin_port = port.to_be();
            // SAFETY: as above.
            bound(unsafe {
                libc::bind(
                    fd.as_raw_fd(),
                    (&raw const at).cast(),
                    size_of::<libc::sockaddr_in>() as u32,
                )
            })?;
            Ok(fd)
        }
        Err(e) => Err(e),
    }
}

/// From now on the member at `index` gets every new connection of `port`.
///
/// Caddy's own socket can't take the program: where Linux has MPTCP, Go's listeners are MPTCP
/// sockets, and the kernel refuses. So a plain socket of ours joins last, attaches it and leaves,
/// and nobody changes place. Before the first program it can get a connection between its two
/// calls (30 to 96 µs); [`Migrate`] gives that one to another member when it closes.
pub(super) fn steer(port: u16, index: u32) -> Result<()> {
    let failed =
        |what: &str, e: io::Error| Error::internal(format!("port {port}: cannot {what}: {e}"));
    let _migrate = Migrate::on();
    let fd = join(port).map_err(|e| failed("listen beside its program", e))?;
    // `return index`
    let mut code = [libc::sock_filter {
        code: (libc::BPF_RET | libc::BPF_K) as u16,
        jt: 0,
        jf: 0,
        k: index,
    }];
    let program = libc::sock_fprog {
        len: 1,
        filter: code.as_mut_ptr(),
    };
    // SAFETY: the descriptor is a bound socket.
    if unsafe { libc::listen(fd.as_raw_fd(), 4096) } != 0 {
        return Err(failed("listen", io::Error::last_os_error()));
    }
    // SAFETY: `program` and the instruction it points at live through the call, and the kernel
    // copies both.
    let attached = unsafe {
        libc::setsockopt(
            fd.as_raw_fd(),
            libc::SOL_SOCKET,
            libc::SO_ATTACH_REUSEPORT_CBPF,
            (&raw const program).cast(),
            size_of::<libc::sock_fprog>() as u32,
        )
    };
    match attached {
        0 => Ok(()),
        _ => Err(failed("choose who answers", io::Error::last_os_error())),
    }
}

/// Whether Caddy answers new connections of `port`: `None` when that can't be told, because
/// nobody answers. `name`: a domain that both have a certificate for, needed for port 443.
/// No app sees the request: it asks for a host that no route has.
pub(super) async fn caddy_answers(port: u16, name: Option<&str>, ip: IpAddr) -> Option<bool> {
    const ASK: &[u8] =
        b"GET / HTTP/1.1\r\nHost: which-ingress.nca.invalid\r\nConnection: close\r\n\r\n";
    let ask = async {
        let mut tcp = tokio::net::TcpStream::connect(SocketAddr::new(ip, port))
            .await
            .ok()?;
        let mut answer = Vec::new();
        if port == 443 {
            let (mut tls, _) = super::handshake::connect(tcp, name?).await.ok()?;
            tls.write_all(ASK).await.ok()?;
            // An end without a goodbye is an answer all the same.
            let _ = tls.read_to_end(&mut answer).await;
        } else {
            tcp.write_all(ASK).await.ok()?;
            let _ = tcp.read_to_end(&mut answer).await;
        }
        Some(answer)
    };
    let answer = tokio::time::timeout(ANSWER, ask).await.ok()??;
    let head = String::from_utf8_lossy(&answer);
    if !head.starts_with("HTTP/1.") {
        return None;
    }
    Some(
        head.lines()
            .take_while(|line| !line.is_empty())
            .any(|line| line.eq_ignore_ascii_case("server: caddy")),
    )
}

/// Makes sure that Caddy (`caddy`) or our ingress gets every new connection of `port`: tries the
/// two places in the group and looks who answers, on both families.
pub(super) async fn direct(port: u16, caddy: bool, name: Option<&str>) -> Result<()> {
    let first = u32::from(!caddy);
    for index in [first, 1 - first] {
        tokio::task::spawn_blocking(move || steer(port, index))
            .await
            .map_err(Error::internal)??;
        if port == 443 && name.is_none() {
            // Nobody has a certificate, so nobody is served there.
            return Ok(());
        }
        let mut right = true;
        let mut seen = false;
        'look: for ip in [
            IpAddr::V4(Ipv4Addr::LOCALHOST),
            IpAddr::V6(Ipv6Addr::LOCALHOST),
        ] {
            for _ in 0..5 {
                match caddy_answers(port, name, ip).await {
                    Some(answered) if answered == caddy => seen = true,
                    // A host without IPv6.
                    None if ip.is_ipv6() => break,
                    _ => {
                        right = false;
                        break 'look;
                    }
                }
            }
        }
        if right && seen {
            return Ok(());
        }
    }
    Err(Error::internal(format!(
        "port {port}: new connections can't be given to {}",
        if caddy { "Caddy" } else { "the new ingress" }
    )))
}

// ───────────────────────────── who has a port ─────────────────────────────

const LISTEN: &str = "0A";
const ESTABLISHED: &str = "01";

/// The inodes of the TCP sockets of `ports` on this side, in the state `state`.
fn sockets(ports: &[u16], state: &str) -> BTreeSet<u64> {
    let mut inodes = BTreeSet::new();
    for file in ["/proc/net/tcp", "/proc/net/tcp6"] {
        let Ok(text) = std::fs::read_to_string(file) else {
            continue;
        };
        for line in text.lines().skip(1) {
            // sl local_address rem_address st tx:rx tr:when retrnsmt uid timeout inode
            let fields: Vec<&str> = line.split_whitespace().take(10).collect();
            let (Some(local), Some(st), Some(inode)) =
                (fields.get(1), fields.get(3), fields.get(9))
            else {
                continue;
            };
            let port = local
                .rsplit_once(':')
                .and_then(|(_, port)| u16::from_str_radix(port, 16).ok());
            if *st == state && port.is_some_and(|p| ports.contains(&p)) {
                inodes.extend(inode.parse::<u64>().ok().filter(|i| *i != 0));
            }
        }
    }
    inodes
}

fn sockets_of(pid: u32) -> BTreeSet<u64> {
    let mut inodes = BTreeSet::new();
    let Ok(entries) = std::fs::read_dir(format!("/proc/{pid}/fd")) else {
        return inodes;
    };
    for entry in entries.flatten() {
        let link = std::fs::read_link(entry.path()).unwrap_or_default();
        inodes.extend::<Option<u64>>(
            link.to_str()
                .and_then(|l| l.strip_prefix("socket:[")?.strip_suffix(']')?.parse().ok()),
        );
    }
    inodes
}

/// Every process with its name.
fn programs() -> Vec<(u32, String)> {
    let Ok(entries) = std::fs::read_dir("/proc") else {
        return Vec::new();
    };
    entries
        .flatten()
        .filter_map(|e| e.file_name().to_str()?.parse::<u32>().ok())
        .filter_map(|pid| {
            let name = std::fs::read_to_string(format!("/proc/{pid}/comm")).ok()?;
            Some((pid, name.trim().to_string()))
        })
        .collect()
}

/// The program that listens on `port`.
pub(super) fn holder(port: u16) -> Option<String> {
    let listening = sockets(&[port], LISTEN);
    if listening.is_empty() {
        return None;
    }
    // systemd holds sockets for others: the program that uses it is the better answer.
    let mut programs = programs();
    programs.sort_by_key(|(pid, _)| *pid == 1);
    programs
        .into_iter()
        .find(|(pid, _)| !sockets_of(*pid).is_disjoint(&listening))
        .map(|(_, name)| name)
}

/// How many connections of `ports` the programs called `name` have open.
pub(super) fn connections(ports: &[u16], name: &str) -> usize {
    let open = sockets(ports, ESTABLISHED);
    if open.is_empty() {
        return 0;
    }
    programs()
        .into_iter()
        .filter(|(_, program)| program == name)
        .map(|(pid, _)| sockets_of(pid).intersection(&open).count())
        .sum()
}
