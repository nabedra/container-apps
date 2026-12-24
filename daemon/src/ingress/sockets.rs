//! (1.2.6) What systemd gives the process and hears from it: the sockets of ports 80 and 443
//! (`sd_listen_fds(3)`), and that it is ready (`sd_notify(3)`).

use super::protocol::Port;
use std::collections::BTreeMap;
use std::io;
use std::net::TcpListener;
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
use std::os::linux::net::SocketAddrExt;
use std::os::unix::net::{SocketAddr, UnixDatagram};

/// The first descriptor that systemd passes.
const FIRST: i32 = 3;

/// The ports it was given: one is missing while another program has it. Told apart by the unit's
/// name (`nca-ingress-80.socket`), else by the number. To be called once, before anything else opens a
/// file.
pub fn given() -> io::Result<BTreeMap<Port, TcpListener>> {
    let var = |name| std::env::var(name).unwrap_or_default();
    let for_us = var("LISTEN_PID")
        .parse()
        .map_or(true, |pid: u32| pid == std::process::id());
    let count: i32 = match var("LISTEN_FDS").parse() {
        Ok(count) if for_us => count,
        _ => return Ok(BTreeMap::new()),
    };
    let names = var("LISTEN_FDNAMES");
    let mut names = names.split(':');
    let mut ports = BTreeMap::new();
    for fd in FIRST..FIRST + count {
        // Safety: systemd opened it for this process, and nobody else here knows of it.
        let socket = unsafe { TcpListener::from(OwnedFd::from_raw_fd(fd)) };
        // Safety: a plain system call on an open descriptor.
        if unsafe { libc::fcntl(fd, libc::F_SETFD, libc::FD_CLOEXEC) } < 0 {
            return Err(io::Error::last_os_error());
        }
        let name = names.next().unwrap_or_default();
        let name = name.strip_suffix(".socket").unwrap_or(name);
        let port = socket.local_addr()?.port();
        let port = if name.ends_with("-443") || port == 443 {
            Port::Https
        } else if name.ends_with("-80") || port == 80 {
            Port::Http
        } else {
            tracing::warn!(port, name, "a socket that is not for this program");
            continue;
        };
        prepare(&socket)?;
        ports.insert(port, socket);
    }
    Ok(ports)
}

/// What a connection has from its socket: no delay, and an end when the visitor's machine is
/// gone. Without the second a WebSocket whose visitor lost power would keep its app awake for ever.
fn prepare(socket: &TcpListener) -> io::Result<()> {
    socket.set_nonblocking(true)?;
    // Whoever starts another process with the same socket may clear that for this one too, and then
    // an `accept` that finds nobody would hold its thread for good. Now it returns.
    let soon = libc::timeval {
        tv_sec: 0,
        tv_usec: 10_000,
    };
    set(socket, libc::SOL_SOCKET, libc::SO_RCVTIMEO, soon)?;
    set(socket, libc::IPPROTO_TCP, libc::TCP_NODELAY, 1)?;
    keep_alive(socket)
}

/// Closing it gives its port back at once. A visitor who breaks off a request makes us close the
/// connection to the pod, and the port of one closed in the usual way stays taken for a minute: 470
/// of those a second would use up every port there is to that pod.
pub fn frees_its_port(socket: &impl AsRawFd) -> io::Result<()> {
    let at_once = libc::linger {
        l_onoff: 1,
        l_linger: 0,
    };
    set(socket, libc::SOL_SOCKET, libc::SO_LINGER, at_once)
}

/// Asks after 60 s of silence, every 15 s, and gives up after 4 tries.
pub fn keep_alive(socket: &impl AsRawFd) -> io::Result<()> {
    set(socket, libc::SOL_SOCKET, libc::SO_KEEPALIVE, 1)?;
    set(socket, libc::IPPROTO_TCP, libc::TCP_KEEPIDLE, 60)?;
    set(socket, libc::IPPROTO_TCP, libc::TCP_KEEPINTVL, 15)?;
    set(socket, libc::IPPROTO_TCP, libc::TCP_KEEPCNT, 4)
}

fn set<T>(socket: &impl AsRawFd, level: i32, option: i32, value: T) -> io::Result<()> {
    // Safety: the pointer and the length are those of `value`, which the kernel only reads.
    let done = unsafe {
        libc::setsockopt(
            socket.as_raw_fd(),
            level,
            option,
            (&raw const value).cast(),
            size_of::<T>() as libc::socklen_t,
        )
    };
    if done == 0 {
        Ok(())
    } else {
        Err(io::Error::last_os_error())
    }
}

/// Tells systemd. Nothing happens without it.
pub fn notify(state: &str) {
    let Some(to) = std::env::var_os("NOTIFY_SOCKET") else {
        return;
    };
    let tell = || {
        let bytes = to.as_encoded_bytes();
        let to = match bytes.strip_prefix(b"@") {
            Some(name) => SocketAddr::from_abstract_name(name)?,
            None => SocketAddr::from_pathname(&to)?,
        };
        UnixDatagram::unbound()?.send_to_addr(state.as_bytes(), &to)
    };
    if let Err(e) = tell() {
        tracing::error!(state, error = %e, "cannot tell systemd");
    }
}

/// The bytes of memory that this process may use at most: the machine's, or fewer by the limit of
/// its unit.
pub fn memory() -> usize {
    let read = |path: &str| std::fs::read_to_string(path).unwrap_or_default();
    let machine = read("/proc/meminfo")
        .lines()
        .find_map(|l| {
            l.strip_prefix("MemTotal:")?
                .split_whitespace()
                .next()?
                .parse()
                .ok()
        })
        .map_or(usize::MAX, |kib: usize| kib.saturating_mul(1024));
    let group = read("/proc/self/cgroup")
        .lines()
        .find_map(|l| l.strip_prefix("0::").map(str::to_string))
        .and_then(|group| {
            read(&format!("/sys/fs/cgroup{group}/memory.max"))
                .trim()
                .parse()
                .ok()
        });
    machine.min(group.unwrap_or(usize::MAX))
}

/// How many descriptors this process may open, after taking all it can have.
pub fn descriptors() -> usize {
    let mut limit = libc::rlimit {
        rlim_cur: 0,
        rlim_max: 0,
    };
    // Safety: both calls only read or write `limit`.
    unsafe {
        if libc::getrlimit(libc::RLIMIT_NOFILE, &mut limit) != 0 {
            return 1024;
        }
        let most = libc::rlimit {
            rlim_cur: limit.rlim_max,
            ..limit
        };
        if libc::setrlimit(libc::RLIMIT_NOFILE, &most) == 0 {
            limit = most;
        }
    }
    usize::try_from(limit.rlim_cur).unwrap_or(usize::MAX)
}
