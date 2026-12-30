//! A request only creates or observes a job. The pipe reader belongs to the
//! job, so socket backpressure and disconnects cannot stop the child.
use crate::history::{History, now};
use crate::process::Process;
use crate::protocol::{Channel, Request, Response};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use std::collections::BTreeMap;
use std::io::{self, Write};
use std::os::fd::AsRawFd;
use std::os::unix::net::UnixStream;
use std::process::ChildStdin;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::time::Duration;

static JOBS: Mutex<BTreeMap<String, Arc<Job>>> = Mutex::new(BTreeMap::new());
static ACTIVE: AtomicU64 = AtomicU64::new(0);

pub struct Job {
    at: u64,
    command: String,
    background: bool,
    input: Mutex<Option<ChildStdin>>,
    stop: Mutex<Option<UnixStream>>,
    log: Mutex<History>,
    changed: Condvar,
}

impl Job {
    pub fn record(&self, stderr: bool, bytes: &[u8]) -> io::Result<()> {
        self.log.lock().unwrap().append(stderr, bytes)?;
        self.changed.notify_all();
        Ok(())
    }

    pub fn result(&self, bytes: &[u8]) -> io::Result<()> {
        self.log.lock().unwrap().result(bytes)
    }

    fn finish(&self, status: io::Result<(i32, bool)>) {
        self.stop.lock().unwrap().take();
        self.input.lock().unwrap().take();
        let mut log = self.log.lock().unwrap();
        log.failed = status.is_err();
        let (code, timed_out) = status.unwrap_or((125, false));
        log.exit_code = Some(code);
        log.timed_out = timed_out;
        if !self.background {
            ACTIVE.fetch_sub(1, Ordering::Relaxed);
        }
        self.changed.notify_all();
    }
}

pub fn start(socket: &mut Channel, request: Request) -> io::Result<()> {
    let Request::Start {
        command,
        cwd,
        timeout,
        background,
        shell,
        python,
        ..
    } = request
    else {
        unreachable!();
    };
    if (background as u8 + shell.is_some() as u8 + python as u8) > 1
        || shell.as_deref() == Some("")
        || timeout == Some(0)
    {
        return Err(io::Error::other("invalid command options"));
    }
    let command = match command {
        Some(text) => text,
        None => socket.text()?,
    };
    if command.is_empty() || command.contains('\0') {
        return Err(io::Error::other("invalid command"));
    }
    let id = format!(
        "cmd_{}",
        std::fs::read_to_string("/proc/sys/kernel/random/uuid")?
            .trim()
            .replace('-', "")
    );
    let (writer, reader) = UnixStream::pair()?;
    let log = History::new()?;
    let mut process = Process::acquire(shell, python, cwd.as_deref(), background, &command)?;
    let job = Arc::new(Job {
        at: now(),
        command: command[..command.floor_char_boundary(4096)].to_owned(),
        background,
        input: Mutex::new(process.input(background)),
        stop: Mutex::new(Some(writer)),
        log: Mutex::new(log),
        changed: Condvar::new(),
    });
    if !background {
        ACTIVE.fetch_add(1, Ordering::Relaxed);
    }
    let run = std::thread::Builder::new().spawn({
        let job = job.clone();
        move || {
            let status = process.run(&job, reader, command, timeout.map(Duration::from_millis));
            job.finish(status);
        }
    });
    if let Err(e) = run {
        if !background {
            ACTIVE.fetch_sub(1, Ordering::Relaxed);
        }
        return Err(e);
    }
    JOBS.lock().unwrap().insert(id.clone(), job);
    socket.send(Response::Started { id: &id })
}

pub fn list(socket: &mut Channel) -> io::Result<()> {
    let mut jobs: Vec<_> = JOBS
        .lock()
        .unwrap()
        .iter()
        .map(|(id, job)| (id.clone(), job.clone()))
        .collect();
    jobs.sort_by_key(|(_, job)| job.at);
    for (id, job) in jobs {
        let log = job.log.lock().unwrap();
        let frame = Response::Command {
            id: &id,
            command: &job.command,
            background: job.background,
            at: job.at,
            first: log.first(),
            next: log.next,
            exit_code: log.exit_code,
            timed_out: log.timed_out,
        };
        drop(log);
        socket.send(frame)?;
    }
    socket.send(Response::Done)
}

pub fn activity(socket: &mut Channel) -> io::Result<()> {
    socket.send(Response::Active {
        commands: ACTIVE.load(Ordering::Relaxed),
        connections: crate::tunnel::CONNECTIONS.load(Ordering::Relaxed),
    })
}

fn find(id: &str) -> io::Result<Arc<Job>> {
    JOBS.lock()
        .unwrap()
        .get(id)
        .cloned()
        .ok_or_else(|| io::Error::other("unknown command"))
}

pub fn stop(id: &str) -> io::Result<()> {
    if let Some(mut stop) = find(id)?.stop.lock().unwrap().take() {
        stop.write_all(&[1])?;
    }
    Ok(())
}

pub fn input(id: &str, data: &[u8]) -> io::Result<()> {
    let job = find(id)?;
    let mut input = job.input.lock().unwrap();
    let pipe = input
        .as_mut()
        .ok_or_else(|| io::Error::other("command input closed"))?;
    let mut pending = data;
    while !pending.is_empty() {
        match pipe.write(pending) {
            Ok(0) => return Err(io::ErrorKind::WriteZero.into()),
            Ok(n) => pending = &pending[n..],
            Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
            Err(e) if e.kind() == io::ErrorKind::WouldBlock => {
                let mut fd = libc::pollfd {
                    fd: pipe.as_raw_fd(),
                    events: libc::POLLOUT,
                    revents: 0,
                };
                // SAFETY: the input lock keeps the pipe open. The job still
                // handles output, stop and timeout while this writer waits.
                match unsafe { libc::poll(&mut fd, 1, 5000) } {
                    -1 => return Err(io::Error::last_os_error()),
                    0 => return Err(io::ErrorKind::TimedOut.into()),
                    _ => (),
                }
            }
            Err(e) => return Err(e),
        }
    }
    Ok(())
}

fn disconnected(socket: &Channel) -> bool {
    let mut fd = libc::pollfd {
        fd: socket.0.as_raw_fd(),
        events: libc::POLLRDHUP,
        revents: 0,
    };
    // SAFETY: fd is borrowed during the nonblocking poll.
    unsafe { libc::poll(&mut fd, 1, 0) > 0 }
}

pub fn output(
    socket: &mut Channel,
    id: &str,
    from: Option<u64>,
    follow: bool,
    tail: Option<u64>,
) -> io::Result<()> {
    let job = find(id)?;
    let log = job.log.lock().unwrap();
    let mut pos = match tail {
        Some(n) => log.tail(n)?,
        None => from.unwrap_or(0),
    };
    if pos > log.next {
        return Err(io::Error::other("offset beyond command output"));
    }
    let snapshot = (!follow).then_some((log.next, log.exit_code, log.timed_out));
    drop(log);
    loop {
        let log = job.log.lock().unwrap();
        if log.failed {
            return Err(io::Error::other("command capture failed"));
        }
        let (next, exit_code, timed_out) =
            snapshot.unwrap_or((log.next, log.exit_code, log.timed_out));
        pos = pos.max(log.first());
        if pos > next {
            return Err(io::Error::other("output expired during read"));
        }
        if pos < next {
            let (stderr, at, bytes) = log.chunk(pos, next)?;
            drop(log);
            socket.send(Response::Chunk {
                stream: if stderr { "stderr" } else { "stdout" },
                data: STANDARD.encode(&bytes),
                offset: pos,
                at,
            })?;
            pos += bytes.len() as u64;
        } else if follow && exit_code.is_none() {
            let (_guard, wait) = job
                .changed
                .wait_timeout(log, Duration::from_secs(1))
                .unwrap();
            if wait.timed_out() && disconnected(socket) {
                return Ok(());
            }
        } else {
            let size = if exit_code.is_some() {
                log.result_size
            } else {
                0
            };
            drop(log);
            let mut cursor = 0;
            while cursor < size {
                let bytes = job.log.lock().unwrap().result_chunk(cursor)?;
                socket.send(Response::Result {
                    data: STANDARD.encode(&bytes),
                })?;
                cursor += bytes.len();
            }
            return socket.send(Response::End {
                next,
                exit_code,
                timed_out,
            });
        }
    }
}
