//! One inetd-mode server per authenticated vsock. There is no SSH listener
//! and the image's sshd_config and authorized_keys are never consulted.
use crate::protocol::{Channel, Response};
use crate::tunnel;
use base64::{Engine as _, engine::general_purpose::STANDARD};
use std::fs::{self, File};
use std::io::{self, Read, Write};
use std::os::fd::{AsRawFd, OwnedFd, RawFd};
use std::os::unix::fs::OpenOptionsExt;
use std::os::unix::net::UnixStream;
use std::process::{ChildStderr, Command, Stdio};
use std::sync::atomic::Ordering;

const HOST: &str = "/run/nca/ssh_host_ed25519_key";
const ED25519: &[u8] = b"\0\0\0\x0bssh-ed25519\0\0\0\x20";
const P256: &[u8] = b"\0\0\0\x13ecdsa-sha2-nistp256\0\0\0\x08nistp256\0\0\0\x41";

struct Authorized(String);

impl Drop for Authorized {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.0);
    }
}

// Keep the daemon's diagnostics private. This notification only shortens
// the lifetime of the temporary files. OpenSSH itself checks both keys.
pub struct Login {
    log: Option<ChildStderr>,
    key: Option<Authorized>,
    line: Vec<u8>,
}

impl Login {
    pub fn fd(&self) -> RawFd {
        self.log.as_ref().map_or(-1, AsRawFd::as_raw_fd)
    }

    pub fn pending(&self) -> bool {
        self.key.is_some()
    }

    pub fn accepted(&mut self) -> io::Result<bool> {
        let mut data = [0; 4096];
        let n = self.log.as_mut().unwrap().read(&mut data)?;
        if n == 0 {
            self.log = None;
        }
        if self.pending() {
            for byte in &data[..n] {
                if *byte == b'\n' {
                    if self.line.starts_with(b"Accepted publickey for root ") {
                        self.key = None;
                        return Ok(true);
                    }
                    self.line.clear();
                } else if self.line.len() < 64 {
                    self.line.push(*byte);
                }
            }
        }
        Ok(false)
    }
}

pub fn connect(socket: &mut Channel) -> io::Result<()> {
    let mut public = String::new();
    File::open(format!("{HOST}.pub"))?
        .take(512)
        .read_to_string(&mut public)?;
    let host = public
        .split_ascii_whitespace()
        .nth(1)
        .and_then(|s| STANDARD.decode(s).ok())
        .filter(|b| b.starts_with(ED25519) && b.len() == ED25519.len() + 32)
        .ok_or_else(|| io::Error::other("invalid guest SSH host key"))?;
    socket.send(Response::Ready)?;
    tunnel::CONNECTIONS.fetch_add(1, Ordering::Relaxed);
    // From here on a failure closes the transport, with no JSON on the wire.
    let _ = session(&mut socket.0, &host[ED25519.len()..]);
    tunnel::CONNECTIONS.fetch_sub(1, Ordering::Relaxed);
    Ok(())
}

fn session(vm: &mut File, host: &[u8]) -> io::Result<()> {
    vm.write_all(host)?;
    let mut point = [0; 65];
    vm.read_exact(&mut point)?;
    if point[0] != 4 {
        return Err(io::Error::other("invalid session public key"));
    }
    let id = fs::read_to_string("/proc/sys/kernel/random/uuid")?;
    let path = format!("/run/nca/authorized-{}", id.trim());
    let mut file = File::options()
        .create_new(true)
        .write(true)
        .mode(0o600)
        .open(&path)?;
    let key = Authorized(path);
    writeln!(
        file,
        "ecdsa-sha2-nistp256 {}",
        STANDARD.encode([P256, &point].concat())
    )?;
    drop(file);
    let (parent, child) = UnixStream::pair()?;
    parent.set_nonblocking(true)?;
    let mut server = Command::new("/.nca/bin/sshd")
        .args(["-i", "-e", "-f", "/dev/null", "-h", HOST])
        .arg("-o")
        .arg(format!("AuthorizedKeysFile={}", key.0))
        .args([
            "-o",
            "AllowUsers=root",
            "-o",
            "AuthenticationMethods=publickey",
            "-o",
            "PermitRootLogin=prohibit-password",
            "-o",
            "PasswordAuthentication=no",
            "-o",
            "KbdInteractiveAuthentication=no",
            "-o",
            "AllowAgentForwarding=no",
            "-o",
            "AllowTcpForwarding=local",
            "-o",
            "AllowStreamLocalForwarding=local",
            "-o",
            "Subsystem sftp /.nca/bin/sftp-server",
        ])
        .stdin(OwnedFd::from(child.try_clone()?))
        .stdout(OwnedFd::from(child))
        .stderr(Stdio::piped())
        .spawn()?;
    let login = Login {
        log: server.stderr.take(),
        key: Some(key),
        line: Vec::new(),
    };
    let result = tunnel::relay(vm, &parent, Some(login));
    drop(parent);
    let _ = server.kill();
    let _ = server.wait();
    result
}
