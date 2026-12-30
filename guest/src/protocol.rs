//! One host request per AF_VSOCK connection. No guest TCP listener.
use base64::{Engine, engine::general_purpose::STANDARD};
use serde::{Deserialize, Serialize};
use std::fs::File;
use std::io::{self, Read, Write};
use std::net::Ipv4Addr;
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
use std::process::{Command, Stdio};

const LIMIT: usize = 65536;
pub const CHUNK: usize = 32768;
pub const MAX_BODY: usize = 16 << 20;
const PORT: u32 = 7401;

#[derive(Deserialize)]
#[serde(tag = "op", rename_all = "lowercase", deny_unknown_fields)]
pub enum Request {
    Configure {
        v: u8,
        id: String,
        hostname: String,
        ip: Option<Ipv4Addr>,
        prefix: Option<u8>,
        gateway: Option<Ipv4Addr>,
        #[serde(default)]
        dns: Vec<Ipv4Addr>,
        mtu: Option<u32>,
        #[serde(default)]
        env: crate::configure::Environment,
        entropy: Option<String>,
        mac: Option<String>,
        #[serde(default)]
        renew: bool,
    },
    Freeze {
        v: u8,
    },
    Trust {
        v: u8,
        pem: String,
    },
    Setup {
        v: u8,
    },
    Exec {
        v: u8,
        argv: Vec<String>,
        cwd: String,
    },
    Sync {
        v: u8,
    },
    Resize {
        v: u8,
        cpu: Option<u32>,
        disk: Option<u64>,
        memory: Option<u64>,
    },
    Start {
        v: u8,
        command: Option<String>,
        cwd: Option<String>,
        timeout: Option<u64>,
        #[serde(default)]
        background: bool,
        shell: Option<String>,
        #[serde(default)]
        python: bool,
    },
    Commands {
        v: u8,
    },
    Output {
        v: u8,
        id: String,
        from: Option<u64>,
        #[serde(default)]
        follow: bool,
        tail: Option<u64>,
    },
    Input {
        v: u8,
        id: String,
        data: String,
    },
    Stop {
        v: u8,
        id: String,
    },
    Activity {
        v: u8,
    },
    Put {
        v: u8,
        path: String,
        #[serde(default)]
        tar: bool,
    },
    Get {
        v: u8,
        path: String,
        tar: Option<bool>,
    },
    Files {
        v: u8,
        path: String,
    },
    Edit {
        v: u8,
        path: String,
        old: Option<String>,
        new: Option<String>,
    },
    Data {
        v: u8,
        data: String,
    },
    Done {
        v: u8,
    },
    Connect {
        v: u8,
        port: u16,
    },
    Ssh {
        v: u8,
    },
}

#[derive(Serialize)]
#[serde(tag = "op", rename_all = "lowercase")]
pub enum Response<'a> {
    Ready,
    Stdout {
        data: String,
    },
    Stderr {
        data: String,
    },
    Exit {
        code: i32,
    },
    Synced,
    Resized,
    Started {
        id: &'a str,
    },
    Command {
        id: &'a str,
        command: &'a str,
        background: bool,
        at: u64,
        first: u64,
        next: u64,
        exit_code: Option<i32>,
        timed_out: bool,
    },
    Chunk {
        stream: &'a str,
        data: String,
        offset: u64,
        at: u64,
    },
    Result {
        data: String,
    },
    End {
        next: u64,
        exit_code: Option<i32>,
        timed_out: bool,
    },
    Active {
        commands: u64,
        connections: u64,
    },
    Entry {
        name: &'a str,
        directory: bool,
        size: u64,
    },
    File {
        tar: bool,
    },
    Data {
        data: String,
    },
    Done,
    Error {
        message: &'a str,
    },
}

#[derive(Serialize)]
struct Frame<'a> {
    v: u8,
    #[serde(flatten)]
    response: Response<'a>,
}

pub struct Listener(OwnedFd);

impl Listener {
    pub fn bind() -> io::Result<Self> {
        // SAFETY: socket returns an exclusively owned fd on success. The
        // sockaddr_vm is fully initialized, and used only during bind.
        unsafe {
            let fd = libc::socket(libc::AF_VSOCK, libc::SOCK_STREAM | libc::SOCK_CLOEXEC, 0);
            if fd < 0 {
                return Err(io::Error::last_os_error());
            }
            let fd = OwnedFd::from_raw_fd(fd);
            let mut addr: libc::sockaddr_vm = std::mem::zeroed();
            addr.svm_family = libc::AF_VSOCK as _;
            addr.svm_cid = libc::VMADDR_CID_ANY;
            addr.svm_port = PORT;
            if libc::bind(
                fd.as_raw_fd(),
                (&raw const addr).cast(),
                size_of_val(&addr) as _,
            ) < 0
                || libc::listen(fd.as_raw_fd(), libc::SOMAXCONN) < 0
            {
                return Err(io::Error::last_os_error());
            }
            Ok(Self(fd))
        }
    }

    pub fn accept(&self) -> io::Result<Channel> {
        // SAFETY: accept4 writes at most len bytes into addr. The accepted
        // fd is transferred exactly once. Only stream I/O is used on it.
        unsafe {
            let mut addr: libc::sockaddr_vm = std::mem::zeroed();
            let mut len = size_of_val(&addr) as libc::socklen_t;
            let fd = libc::accept4(
                self.0.as_raw_fd(),
                (&raw mut addr).cast(),
                &mut len,
                libc::SOCK_CLOEXEC,
            );
            if fd < 0 {
                return Err(io::Error::last_os_error());
            }
            let stream = File::from_raw_fd(fd);
            if len as usize != size_of_val(&addr)
                || addr.svm_family != libc::AF_VSOCK as libc::sa_family_t
                || addr.svm_cid != libc::VMADDR_CID_HOST
            {
                return Err(io::Error::other("expected host CID"));
            }
            for (option, seconds) in [(libc::SO_RCVTIMEO, 5), (libc::SO_SNDTIMEO, 30)] {
                let timeout = libc::timeval {
                    tv_sec: seconds,
                    tv_usec: 0,
                };
                if libc::setsockopt(
                    fd,
                    libc::SOL_SOCKET,
                    option,
                    (&raw const timeout).cast(),
                    size_of_val(&timeout) as _,
                ) < 0
                {
                    return Err(io::Error::last_os_error());
                }
            }
            Ok(Channel(stream))
        }
    }
}

pub struct Channel(pub(crate) File);

pub fn decode(data: &str) -> io::Result<Vec<u8>> {
    STANDARD
        .decode(data)
        .ok()
        .filter(|b| (1..=CHUNK).contains(&b.len()))
        .ok_or_else(|| io::Error::other("invalid data frame"))
}

pub struct Body<'a> {
    socket: &'a mut Channel,
    packet: io::Cursor<Vec<u8>>,
    done: bool,
}

impl Read for Body<'_> {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        if self.done || buf.is_empty() {
            return Ok(0);
        }
        let n = self.packet.read(buf)?;
        if n != 0 {
            return Ok(n);
        }
        match self.socket.read()? {
            Request::Data { v: 1, data } => {
                self.packet = io::Cursor::new(decode(&data)?);
                self.packet.read(buf)
            }
            Request::Done { v: 1 } => {
                self.done = true;
                Ok(0)
            }
            _ => Err(io::Error::other("expected body frame")),
        }
    }
}

impl Channel {
    pub fn body(&mut self) -> Body<'_> {
        Body {
            socket: self,
            packet: io::Cursor::default(),
            done: false,
        }
    }

    pub fn text(&mut self) -> io::Result<String> {
        let mut text = String::new();
        self.body()
            .take(MAX_BODY as u64 + 1)
            .read_to_string(&mut text)?;
        if text.len() > MAX_BODY {
            return Err(io::Error::other("command or edit exceeds 16 MiB"));
        }
        Ok(text)
    }

    pub fn read(&mut self) -> io::Result<Request> {
        let mut header = [0; 4];
        self.0.read_exact(&mut header)?;
        let len = u32::from_be_bytes(header) as usize;
        if !(1..=LIMIT).contains(&len) {
            return Err(io::Error::other("invalid frame size"));
        }
        let mut payload = vec![0; len];
        self.0.read_exact(&mut payload)?;
        serde_json::from_slice(&payload).map_err(|_| io::Error::other("invalid request"))
    }

    pub fn send(&mut self, response: Response<'_>) -> io::Result<()> {
        let data = serde_json::to_vec(&Frame { v: 1, response })?;
        if data.len() > LIMIT {
            return Err(io::Error::other("response too large"));
        }
        self.0.write_all(&(data.len() as u32).to_be_bytes())?;
        self.0.write_all(&data)
    }

    pub fn error(&mut self, error: io::Error) {
        let message = error.to_string();
        let _ = self.send(Response::Error { message: &message });
    }

    pub fn exec(&mut self, argv: &[String], cwd: &str) -> io::Result<()> {
        use std::os::unix::process::ExitStatusExt;
        let (program, args) = argv
            .split_first()
            .ok_or_else(|| io::Error::other("empty argv"))?;
        let program = if program == "/bin/sh" && !std::path::Path::new(program).exists() {
            "/.nca/bin/sh"
        } else {
            program.as_str()
        };
        let mut child = Command::new(program)
            .args(args)
            .envs(crate::configure::environment()?)
            .current_dir(cwd)
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()?;
        let mut out = child.stdout.take().unwrap();
        let mut err = child.stderr.take().unwrap();
        let result = self.drain(&mut out, &mut err);
        drop((out, err));
        let status = child.wait()?;
        result?;
        self.send(Response::Exit {
            code: status
                .code()
                .unwrap_or_else(|| 128 + status.signal().unwrap_or(0)),
        })
    }

    fn drain(
        &mut self,
        out: &mut std::process::ChildStdout,
        err: &mut std::process::ChildStderr,
    ) -> io::Result<()> {
        // A single poll loop tags both pipes. Keep draining if the caller
        // disconnects so a slow reader cannot strand the child on a full pipe.
        let mut fds = [out.as_raw_fd(), err.as_raw_fd()].map(|fd| libc::pollfd {
            fd,
            events: libc::POLLIN,
            revents: 0,
        });
        let mut data = [0; 32 * 1024];
        let mut connected = true;
        while fds.iter().any(|fd| fd.fd >= 0) {
            // SAFETY: poll writes only to the two provided descriptors.
            if unsafe { libc::poll(fds.as_mut_ptr(), fds.len() as _, -1) } < 0 {
                let error = io::Error::last_os_error();
                if error.kind() == io::ErrorKind::Interrupted {
                    continue;
                }
                return Err(error);
            }
            for (index, fd) in fds.iter_mut().enumerate() {
                if fd.revents == 0 {
                    continue;
                }
                let n = if index == 0 {
                    out.read(&mut data)?
                } else {
                    err.read(&mut data)?
                };
                if n == 0 {
                    fd.fd = -1;
                } else if connected {
                    let data = STANDARD.encode(&data[..n]);
                    connected = self
                        .send(if index == 0 {
                            Response::Stdout { data }
                        } else {
                            Response::Stderr { data }
                        })
                        .is_ok();
                }
            }
        }
        Ok(())
    }
}
