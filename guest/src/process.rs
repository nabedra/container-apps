//! Each session owns a child process. The private pipe on fd 3 carries the
//! completion record, so binary stdout cannot manufacture a shell delimiter.
use crate::commands::Job;
use crate::protocol::MAX_BODY;
use std::collections::BTreeMap;
use std::fs::File;
use std::io::{self, Read, Write};
use std::os::fd::{AsRawFd, FromRawFd, RawFd};
use std::os::unix::net::UnixStream;
use std::os::unix::process::{CommandExt, ExitStatusExt};
use std::path::Path;
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::Mutex;
use std::time::{Duration, Instant};

#[derive(Clone, Ord, PartialOrd, Eq, PartialEq)]
enum Session {
    Python,
    Shell(String),
}

// None reserves the session until its current invocation completes.
static SESSIONS: Mutex<BTreeMap<Session, Option<ChildProcess>>> = Mutex::new(BTreeMap::new());

pub struct Process {
    session: Option<Session>,
    process: Option<ChildProcess>,
}

struct ChildProcess {
    child: Child,
    output: Output,
    result: File,
    exited: File,
}

// Register both pipes before the child can write. The kernel queues readiness
// in arrival order. Rearm each pipe only after reading a packet, so pending
// writes to the other stream keep their place even when both are readable.
struct Output {
    queue: File,
    pipes: [File; 2],
}

impl Output {
    fn new(pipes: [File; 2]) -> io::Result<Self> {
        // SAFETY: epoll_create1 returns a fresh descriptor on success.
        let queue = file(unsafe { libc::epoll_create1(libc::EPOLL_CLOEXEC) })?;
        let output = Self { queue, pipes };
        output.arm(0, libc::EPOLL_CTL_ADD)?;
        output.arm(1, libc::EPOLL_CTL_ADD)?;
        Ok(output)
    }

    fn arm(&self, stream: usize, op: i32) -> io::Result<()> {
        let mut event = libc::epoll_event {
            events: (libc::EPOLLIN | libc::EPOLLONESHOT) as u32,
            u64: stream as u64,
        };
        // SAFETY: both descriptors and event remain valid through the call.
        if unsafe {
            libc::epoll_ctl(
                self.queue.as_raw_fd(),
                op,
                self.pipes[stream].as_raw_fd(),
                &mut event,
            )
        } < 0
        {
            return Err(io::Error::last_os_error());
        }
        Ok(())
    }

    fn read(&mut self, job: &Job, buf: &mut [u8]) -> io::Result<()> {
        let mut event = libc::epoll_event { events: 0, u64: 0 };
        // SAFETY: event points to one writable record. The queue contains
        // only the two pipes registered above.
        match unsafe { libc::epoll_wait(self.queue.as_raw_fd(), &mut event, 1, 0) } {
            -1 => return Err(io::Error::last_os_error()),
            0 => return Ok(()),
            _ => (),
        }
        let stream = event.u64 as usize;
        match self.pipes[stream].read(buf) {
            Ok(0) => return Ok(()),
            Ok(n) => job.record(stream == 1, &buf[..n])?,
            Err(e) if e.kind() == io::ErrorKind::WouldBlock => (),
            Err(e) => return Err(e),
        }
        self.arm(stream, libc::EPOLL_CTL_MOD)
    }
}

impl Drop for ChildProcess {
    fn drop(&mut self) {
        // Only this owner reaps the child, protecting its process group ID
        // from reuse until after the signal.
        if self.child.try_wait().is_ok_and(|s| s.is_none()) {
            self.kill();
            let _ = self.child.wait();
        }
    }
}

impl ChildProcess {
    fn kill(&self) {
        // SAFETY: the un-reaped child is a new process group leader.
        unsafe {
            libc::kill(-(self.child.id() as i32), libc::SIGKILL);
        }
    }
}

impl Drop for Process {
    fn drop(&mut self) {
        if let Some(key) = self.session.take() {
            SESSIONS.lock().unwrap().remove(&key);
        }
    }
}

fn file(fd: i32) -> io::Result<File> {
    if fd < 0 {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: the caller passes a newly created descriptor once.
    Ok(unsafe { File::from_raw_fd(fd) })
}

fn nonblocking(fd: RawFd) -> io::Result<()> {
    // SAFETY: fcntl only changes status flags for the supplied pipe end.
    if unsafe { libc::fcntl(fd, libc::F_SETFL, libc::O_NONBLOCK) } < 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(())
}

fn pipe(packet: bool) -> io::Result<(File, File)> {
    let mut fds = [-1; 2];
    let flags = libc::O_CLOEXEC | if packet { libc::O_DIRECT } else { 0 };
    // SAFETY: fds has room for both ends. O_DIRECT preserves write packets,
    // including flushed alternating stdout and stderr lines.
    if unsafe { libc::pipe2(fds.as_mut_ptr(), flags) } < 0 {
        return Err(io::Error::last_os_error());
    }
    let pair = (file(fds[0])?, file(fds[1])?);
    nonblocking(pair.0.as_raw_fd())?;
    Ok(pair)
}

fn shell() -> &'static str {
    ["/bin/bash", "/bin/sh"]
        .into_iter()
        .find(|p| Path::new(p).is_file())
        .unwrap_or("/.nca/bin/sh")
}

fn spawn(
    session: Option<&Session>,
    cwd: &str,
    background: bool,
    code: &str,
) -> io::Result<ChildProcess> {
    let (out, stdout) = pipe(true)?;
    let (err, stderr) = pipe(true)?;
    let output = Output::new([out, err])?;
    let (result, mut control) = pipe(false)?;
    let mut command = match session {
        Some(Session::Python) => {
            let mut py = Command::new("python3");
            py.args(["-u", "-c", include_str!("python.py")]);
            py
        }
        Some(Session::Shell(_)) => Command::new(shell()),
        None => {
            let mut sh = Command::new(shell());
            if code.len() < 128 * 1024 {
                sh.arg("-c").arg(code);
            } else {
                // Linux limits each argv element to 32 pages. Pass larger
                // scripts on a separate seekable fd, leaving stdin available.
                // SAFETY: the name is a static, terminated string.
                control =
                    file(unsafe { libc::memfd_create(c"command".as_ptr(), libc::MFD_CLOEXEC) })?;
                control.write_all(code.as_bytes())?;
                sh.arg("/proc/self/fd/3");
            }
            sh
        }
    };
    let fd = control.as_raw_fd();
    command
        .current_dir(cwd)
        .envs(crate::configure::environment()?)
        .stdin(if background || session.is_some() {
            Stdio::piped()
        } else {
            Stdio::null()
        })
        .stdout(stdout)
        .stderr(stderr)
        .process_group(0);
    if session.is_some() || code.len() >= 128 * 1024 {
        // SAFETY: between fork and exec only dup2 and fcntl run, using the
        // inherited descriptor. CLOEXEC remains set on the original end.
        unsafe {
            command.pre_exec(move || {
                if libc::dup2(fd, 3) < 0 || libc::fcntl(3, libc::F_SETFD, 0) < 0 {
                    return Err(io::Error::last_os_error());
                }
                Ok(())
            });
        }
    }
    let mut child = command.spawn().map_err(|e| {
        if matches!(session, Some(Session::Python)) && e.kind() == io::ErrorKind::NotFound {
            io::Error::other("python3 unavailable")
        } else {
            e
        }
    })?;
    // SAFETY: the live child remains owned until wait, with no external reaper.
    let pid = unsafe { libc::syscall(libc::SYS_pidfd_open, child.id(), 0) };
    let setup = file(pid as i32).and_then(|exited| {
        if let Some(stdin) = &child.stdin {
            nonblocking(stdin.as_raw_fd())?;
        }
        Ok(exited)
    });
    let exited = match setup {
        Ok(exited) => exited,
        Err(e) => {
            let _ = child.kill();
            let _ = child.wait();
            return Err(e);
        }
    };
    Ok(ChildProcess {
        child,
        output,
        result,
        exited,
    })
}

impl Process {
    pub fn acquire(
        shell: Option<String>,
        python: bool,
        cwd: Option<&str>,
        background: bool,
        code: &str,
    ) -> io::Result<Self> {
        let session = if python {
            Some(Session::Python)
        } else {
            shell.map(Session::Shell)
        };
        let mut process = None;
        if let Some(key) = &session {
            let mut sessions = SESSIONS.lock().unwrap();
            if let Some(slot) = sessions.get_mut(key) {
                process = Some(
                    slot.take()
                        .ok_or_else(|| io::Error::other("session busy"))?,
                );
            } else {
                sessions.insert(key.clone(), None);
            }
        }
        let mut this = Self { session, process };
        if this.process.is_none() {
            this.process = Some(spawn(
                this.session.as_ref(),
                cwd.unwrap_or("/"),
                background,
                code,
            )?);
        }
        Ok(this)
    }

    pub fn input(&mut self, background: bool) -> Option<ChildStdin> {
        if background {
            self.process.as_mut()?.child.stdin.take()
        } else {
            None
        }
    }

    pub fn run(
        mut self,
        job: &Job,
        stop: UnixStream,
        code: String,
        timeout: Option<Duration>,
    ) -> io::Result<(i32, bool)> {
        let command = match &self.session {
            Some(Session::Python) => format!("{}\n", serde_json::to_string(&code)?),
            Some(Session::Shell(_)) => format!(
                "eval '{}' </dev/null; printf '%s\\n' \"$?\" >&3\n",
                code.replace('\'', "'\\''")
            ),
            None => String::new(),
        };
        let process = self.process.as_mut().unwrap();
        let outcome = process.capture(job, stop, command.as_bytes(), timeout)?;
        match outcome {
            Outcome::Exit(code, expired) => Ok((code, expired)),
            Outcome::Answer(reply) => {
                let code = if self.session == Some(Session::Python) {
                    let Some((&status, body)) = reply
                        .split_first()
                        .filter(|(s, _)| **s == b'0' || **s == b'1')
                    else {
                        return Err(io::Error::other("invalid Python response"));
                    };
                    job.result(body)?;
                    i32::from(status - b'0')
                } else {
                    std::str::from_utf8(&reply)
                        .ok()
                        .and_then(|s| s.parse::<u8>().ok())
                        .ok_or_else(|| io::Error::other("invalid shell return status"))?
                        as i32
                };
                let key = self.session.take().unwrap();
                SESSIONS.lock().unwrap().insert(key, self.process.take());
                Ok((code, false))
            }
        }
    }
}

enum Outcome {
    Exit(i32, bool),
    Answer(Vec<u8>),
}

impl ChildProcess {
    fn capture(
        &mut self,
        job: &Job,
        stop: UnixStream,
        mut send: &[u8],
        timeout: Option<Duration>,
    ) -> io::Result<Outcome> {
        let began = Instant::now();
        let mut answer = Vec::new();
        let mut fds = [
            self.output.queue.as_raw_fd(),
            if send.is_empty() {
                -1
            } else {
                self.result.as_raw_fd()
            },
            self.exited.as_raw_fd(),
            stop.as_raw_fd(),
            self.child.stdin.as_ref().map_or(-1, AsRawFd::as_raw_fd),
        ]
        .map(|fd| libc::pollfd {
            fd,
            events: libc::POLLIN,
            revents: 0,
        });
        fds[4].events = libc::POLLOUT;
        let mut expired = false;
        let mut stopped = false;
        let mut drain = None;
        let mut data = [0; 8192];
        loop {
            let wait = if drain.is_some() {
                0
            } else {
                timeout.map_or(-1, |d| {
                    d.saturating_sub(began.elapsed())
                        .as_millis()
                        .min(i32::MAX as u128) as i32
                })
            };
            // SAFETY: all descriptors are held by this instance or stop.
            let n = unsafe { libc::poll(fds.as_mut_ptr(), fds.len() as _, wait) };
            if n < 0 {
                let e = io::Error::last_os_error();
                if e.kind() == io::ErrorKind::Interrupted {
                    continue;
                }
                return Err(e);
            }
            if drain.is_none() {
                expired = timeout.is_some_and(|d| began.elapsed() >= d);
                stopped = fds[3].revents != 0;
                if expired || stopped {
                    self.kill();
                    drain = Some(Instant::now());
                } else if fds[2].revents != 0 {
                    drain = Some(Instant::now());
                }
            }
            if fds[4].revents != 0 && drain.is_none() {
                let count = self.child.stdin.as_mut().unwrap().write(send)?;
                send = &send[count..];
                if send.is_empty() {
                    fds[4].fd = -1;
                }
            }
            let mut received = fds[0].revents != 0;
            if received {
                self.output.read(job, &mut data)?;
            }
            if fds[1].revents != 0 {
                match self.result.read(&mut data) {
                    Ok(0) => fds[1].fd = -1,
                    Ok(n) => {
                        answer.extend_from_slice(&data[..n]);
                        if answer.len() > MAX_BODY + 2 {
                            return Err(io::Error::other("invalid session response"));
                        }
                        if answer.last() == Some(&b'\n') {
                            drain.get_or_insert_with(Instant::now);
                            fds[1].fd = -1;
                        }
                        received = true;
                    }
                    Err(e) if e.kind() == io::ErrorKind::WouldBlock => (),
                    Err(e) => return Err(e),
                }
            }
            if let Some(since) = drain
                && (!received || since.elapsed() >= Duration::from_secs(1))
            {
                if !stopped && !expired && answer.last() == Some(&b'\n') {
                    answer.pop();
                    return Ok(Outcome::Answer(answer));
                }
                let status = self.child.wait()?;
                let code = status
                    .code()
                    .unwrap_or_else(|| 128 + status.signal().unwrap_or(0));
                return Ok(Outcome::Exit(if expired { 124 } else { code }, expired));
            }
        }
    }
}
