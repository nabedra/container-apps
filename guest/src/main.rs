mod commands;
mod configure;
mod files;
mod history;
mod init;
mod lifecycle;
mod process;
mod protocol;
mod ssh;
mod tunnel;

use protocol::{Channel, Listener, Request, Response};
use std::io;
use std::os::unix::process::CommandExt;
use std::path::Path;
use std::process::Command;
use std::sync::Mutex;
use std::time::Duration;

static CONFIG: Mutex<()> = Mutex::new(());

fn handle(socket: &mut Channel) -> io::Result<()> {
    match socket.read()? {
        Request::Exec { v: 1, argv, cwd } => socket.exec(&argv, &cwd),
        request @ Request::Start { v: 1, .. } => commands::start(socket, request),
        Request::Commands { v: 1 } => commands::list(socket),
        Request::Activity { v: 1 } => commands::activity(socket),
        Request::Output {
            v: 1,
            id,
            from,
            follow,
            tail,
        } => commands::output(socket, &id, from, follow, tail),
        Request::Input { v: 1, id, data } => {
            commands::input(&id, &protocol::decode(&data)?)?;
            socket.send(Response::Done)
        }
        Request::Stop { v: 1, id } => {
            commands::stop(&id)?;
            socket.send(Response::Done)
        }
        Request::Put { v: 1, path, tar } => files::put(socket, &path, tar),
        Request::Get { v: 1, path, tar } => files::get(socket, &path, tar),
        Request::Files { v: 1, path } => files::list(socket, &path),
        Request::Edit {
            v: 1,
            path,
            old,
            new,
        } => files::edit(socket, &path, old, new),
        Request::Connect { v: 1, port } => tunnel::connect(socket, port),
        Request::Ssh { v: 1 } => ssh::connect(socket),
        Request::Freeze { v: 1 } => lifecycle::freeze(socket),
        Request::Trust { v: 1, pem } => {
            let _guard = CONFIG
                .lock()
                .map_err(|_| io::Error::other("configuration failed"))?;
            configure::trust(&pem)?;
            socket.send(Response::Done)
        }
        Request::Setup { v: 1 } => lifecycle::setup(socket),
        Request::Resize {
            v: 1,
            cpu,
            memory,
            disk,
        } => {
            let _guard = CONFIG
                .lock()
                .map_err(|_| io::Error::other("configuration failed"))?;
            lifecycle::resize(cpu, memory, disk)?;
            socket.send(Response::Resized)
        }
        Request::Sync { v: 1 } => {
            // SAFETY: sync has no arguments.
            unsafe { libc::sync() };
            socket.send(Response::Synced)
        }
        request @ Request::Configure { v: 1, .. } => {
            let _guard = CONFIG
                .lock()
                .map_err(|_| io::Error::other("configuration failed"))?;
            configure::apply(request)?;
            socket.send(Response::Ready)
        }
        _ => Err(io::Error::other("unsupported guest protocol version")),
    }
}

fn accept(listener: &Listener) -> Channel {
    loop {
        match listener.accept() {
            Ok(channel) => return channel,
            Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
            Err(_) => std::thread::sleep(Duration::from_millis(50)),
        }
    }
}

fn serve(listener: Listener) -> ! {
    loop {
        let mut channel = accept(&listener);
        if std::thread::Builder::new()
            .spawn(move || {
                if let Err(e) = handle(&mut channel) {
                    channel.error(e);
                }
            })
            .is_err()
        {
            std::thread::sleep(Duration::from_millis(50));
        }
    }
}

fn start() -> io::Result<()> {
    if std::process::id() != 1 {
        return Err(io::Error::other("nca-guest must start as PID 1"));
    }
    // SAFETY: single-threaded startup, before spawning any workers.
    unsafe {
        std::env::set_var(
            "PATH",
            "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/.nca/bin",
        );
        std::env::set_var("HOME", "/root");
        std::env::set_var("USER", "root");
    }
    init::boot()?;
    let listener = Listener::bind()?;
    let mut first = loop {
        let mut channel = accept(&listener);
        match channel.read().and_then(configure::apply) {
            Ok(()) => break Some(channel),
            Err(e) => channel.error(e),
        }
    };
    let systemd = ["/usr/lib/systemd/systemd", "/lib/systemd/systemd"]
        .into_iter()
        .find(|p| Path::new(p).is_file());

    // Start the worker before handing PID 1 to systemd. The listener is
    // inherited across fork, not exec. Docker, cron and all other units can
    // finish starting while the first command runs. On a minimal image PID 1
    // remains here to reap orphans, independently of command wait handles.
    loop {
        // SAFETY: no threads exist in PID 1. Only the child creates threads.
        let worker = unsafe { libc::fork() };
        match worker {
            -1 => return Err(io::Error::last_os_error()),
            0 => {
                if let Some(mut channel) = first.take() {
                    let _ = channel.send(Response::Ready);
                }
                serve(listener);
            }
            _ => {}
        }
        drop(first.take());
        if let Some(path) = systemd {
            return Err(Command::new(path).exec());
        }
        loop {
            // SAFETY: waitpid accepts a null pointer for the ignored status.
            let pid = unsafe { libc::waitpid(-1, std::ptr::null_mut(), 0) };
            if pid == worker {
                break;
            }
            if pid < 0 && io::Error::last_os_error().kind() != io::ErrorKind::Interrupted {
                return Err(io::Error::last_os_error());
            }
        }
        std::thread::sleep(Duration::from_millis(50));
    }
}

fn main() -> io::Result<()> {
    start()
}
