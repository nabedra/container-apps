//! A tunnel never dials a host supplied address. Only the guest port varies.
use crate::protocol::{CHUNK, Channel, Response};
use std::io::{self, Read, Write};
use std::net::{Ipv4Addr, SocketAddr, TcpStream};
use std::os::fd::{AsRawFd, RawFd};
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::Duration;

pub static CONNECTIONS: AtomicU64 = AtomicU64::new(0);

pub fn connect(socket: &mut Channel, port: u16) -> io::Result<()> {
    if port == 0 {
        return Err(io::Error::other("invalid TCP port"));
    }
    let addr = SocketAddr::from((Ipv4Addr::LOCALHOST, port));
    let tcp = TcpStream::connect_timeout(&addr, Duration::from_secs(5))?;
    tcp.set_nodelay(true)?;
    tcp.set_nonblocking(true)?;
    socket.send(Response::Ready)?;
    CONNECTIONS.fetch_add(1, Ordering::Relaxed);
    // Once upgraded, a framed error would corrupt the application protocol.
    let _ = relay(&socket.0, &tcp, None);
    CONNECTIONS.fetch_sub(1, Ordering::Relaxed);
    Ok(())
}

#[derive(Default)]
struct Direction {
    bytes: Vec<u8>,
    start: usize,
    eof: bool,
}

impl Direction {
    fn events(&self, reverse: &Self) -> i16 {
        let mut events = 0;
        if !self.eof && self.bytes.is_empty() {
            events |= libc::POLLIN;
        }
        if !reverse.bytes.is_empty() {
            events |= libc::POLLOUT;
        }
        events
    }

    fn pump(
        &mut self,
        mut src: impl Read,
        mut dst: impl Write,
        fd: RawFd,
        incoming: i16,
        outgoing: i16,
    ) -> io::Result<()> {
        if self.bytes.is_empty() && !self.eof && incoming != 0 {
            self.bytes.resize(CHUNK, 0);
            let n = src.read(&mut self.bytes)?;
            self.bytes.truncate(n);
            self.start = 0;
            if n == 0 {
                self.eof = true;
                // SAFETY: fd is borrowed for this pump operation.
                unsafe {
                    libc::shutdown(fd, libc::SHUT_WR);
                }
            }
        } else if !self.bytes.is_empty() && outgoing != 0 {
            let n = dst.write(&self.bytes[self.start..])?;
            if n == 0 {
                return Err(io::ErrorKind::WriteZero.into());
            }
            self.start += n;
            if self.start == self.bytes.len() {
                self.bytes.clear();
                self.start = 0;
            }
        }
        Ok(())
    }
}

pub fn relay<'a, T: AsRawFd>(
    vm: &std::fs::File,
    stream: &'a T,
    mut ssh: Option<crate::ssh::Login>,
) -> io::Result<()>
where
    // Both loopback TCP and the private sshd socket pair are full duplex.
    &'a T: Read + Write,
{
    let (a, b) = (vm.as_raw_fd(), stream.as_raw_fd());
    let (mut up, mut down) = (Direction::default(), Direction::default());
    while !up.eof || !down.eof {
        let log = ssh.as_ref().map_or(-1, |login| login.fd());
        let mut fds = [
            (a, up.events(&down)),
            (b, down.events(&up)),
            (log, libc::POLLIN),
        ]
        .map(|(fd, events)| libc::pollfd {
            fd: if events == 0 { -1 } else { fd },
            events,
            revents: 0,
        });
        // SAFETY: poll writes only to the descriptors above.
        if unsafe { libc::poll(fds.as_mut_ptr(), fds.len() as _, -1) } < 0 {
            let e = io::Error::last_os_error();
            if e.kind() == io::ErrorKind::Interrupted {
                continue;
            }
            return Err(e);
        }
        let [left, right, logged] = fds.map(|p| p.revents);
        up.pump(vm, stream, b, left & !libc::POLLOUT, right & !libc::POLLIN)?;
        let reading = down.bytes.is_empty();
        down.pump(stream, vm, a, right & !libc::POLLOUT, left & !libc::POLLIN)?;
        if let Some(login) = &mut ssh {
            if up.eof || down.eof {
                break;
            }
            if reading && !down.bytes.is_empty() && login.pending() {
                let n = down.bytes.len() as u16;
                down.bytes.splice(..0, n.to_be_bytes());
            }
            if logged != 0 && login.accepted()? {
                // End framing after the last in-flight packet.
                down.bytes.extend_from_slice(&[0, 0]);
            }
        }
    }
    Ok(())
}
