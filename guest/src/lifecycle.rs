//! Guest-only operations. The host never mounts or parses a guest filesystem.
use crate::protocol::{Channel, Response};
use std::fs::{self, File};
use std::io::{self, Write};
use std::os::fd::AsRawFd;
use std::os::unix::fs::DirBuilderExt;
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

pub fn reseed(entropy: &str) -> io::Result<()> {
    // VMGenID supplies the kernel's fork notification. Also mix independent
    // host entropy and force a reseed before making keys or a machine ID.
    let bytes = crate::protocol::decode(entropy)?;
    if bytes.len() != 32 {
        return Err(io::Error::other("expected fresh entropy"));
    }
    let mut random = File::options().write(true).open("/dev/urandom")?;
    random.write_all(&bytes)?;
    const RNDRESEEDCRNG: libc::Ioctl = 0x5207;
    // SAFETY: RNDRESEEDCRNG takes no data pointer.
    if unsafe { libc::ioctl(random.as_raw_fd(), RNDRESEEDCRNG) } < 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(())
}

pub fn renew_keys() -> io::Result<()> {
    // ssh-keygen resolves its effective UID. sshd also needs its unprivileged
    // account. A minimal image can omit either account or the whole file.
    let passwd = match fs::read("/etc/passwd") {
        Ok(bytes) => bytes,
        Err(e) if e.kind() == io::ErrorKind::NotFound => Vec::new(),
        Err(e) => return Err(e),
    };
    let mut add = String::new();
    let has = |user: &[u8]| {
        passwd
            .split(|b| *b == b'\n')
            .any(|line| line.starts_with(user))
    };
    if !has(b"root:") {
        add.push_str("root:x:0:0:root:/root:/.nca/bin/sh\n");
    }
    if !has(b"nobody:") {
        add.push_str("nobody:x:65534:65534:nobody:/:/bin/false\n");
    }
    if !add.is_empty() {
        let mut file = File::options()
            .create(true)
            .append(true)
            .open("/etc/passwd")?;
        if !passwd.is_empty() && !passwd.ends_with(b"\n") {
            writeln!(file)?;
        }
        file.write_all(add.as_bytes())?;
    }
    fs::DirBuilder::new()
        .recursive(true)
        .mode(0o700)
        .create("/run/nca")?;
    let key = "/run/nca/ssh_host_ed25519_key";
    for path in [key.to_owned(), format!("{key}.pub")] {
        if let Err(e) = fs::remove_file(path)
            && e.kind() != io::ErrorKind::NotFound
        {
            return Err(e);
        }
    }
    if !Command::new("/.nca/bin/ssh-keygen")
        .args(["-q", "-t", "ed25519", "-N", "", "-C", "", "-f", key])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status()?
        .success()
    {
        return Err(io::Error::other("could not create guest host key"));
    }
    Ok(())
}

pub fn setup(socket: &mut Channel) -> io::Result<()> {
    let script = socket.text()?;
    let shell = if std::path::Path::new("/bin/sh").is_file() {
        "/bin/sh"
    } else {
        "/.nca/bin/sh"
    };
    let mut child = Command::new(shell)
        .arg("-e")
        .envs(crate::configure::environment()?)
        .current_dir("/")
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()?;
    let input = child.stdin.take().unwrap().write_all(script.as_bytes());
    let status = child.wait()?;
    input?;
    socket.send(Response::Exit {
        code: status.code().unwrap_or(1),
    })
}

pub fn freeze(socket: &mut Channel) -> io::Result<()> {
    const FIFREEZE: libc::Ioctl = 0xc0045877u32 as _;
    const FITHAW: libc::Ioctl = 0xc0045878u32 as _;
    let root = File::open("/")?;
    let operation = |op| {
        // SAFETY: both ioctls ignore their third argument and use a live fd.
        if unsafe { libc::ioctl(root.as_raw_fd(), op, 0) } < 0 {
            Err(io::Error::last_os_error())
        } else {
            Ok(())
        }
    };
    operation(FIFREEZE)?;
    // No early returns while frozen. EOF or the receive deadline thaws
    // the filesystem even if the machine agent dies during the reflink.
    let result = socket.send(Response::Ready).and_then(|_| socket.read());
    operation(FITHAW)?;
    match result? {
        crate::protocol::Request::Done { v: 1 } => socket.send(Response::Done),
        _ => Err(io::Error::other("expected thaw")),
    }
}

pub fn resize(cpu: Option<u32>, memory: Option<u64>, disk: Option<u64>) -> io::Result<()> {
    let deadline = Instant::now() + Duration::from_secs(25);
    loop {
        crate::init::resize()?;
        // SAFETY: sysconf has no pointer arguments.
        let cores = unsafe { libc::sysconf(libc::_SC_NPROCESSORS_ONLN) };
        let sectors: u64 = fs::read_to_string("/sys/class/block/vda/size")?
            .trim()
            .parse()
            .map_err(io::Error::other)?;
        let kib = fs::read_to_string("/proc/meminfo")?
            .lines()
            .find_map(|line| {
                line.strip_prefix("MemTotal:")?
                    .split_whitespace()
                    .next()?
                    .parse::<u64>()
                    .ok()
            })
            .ok_or_else(|| io::Error::other("guest memory unavailable"))?;
        // Linux reserves some RAM for the kernel and page descriptors.
        if cores >= i64::from(cpu.unwrap_or_default())
            && sectors >= disk.unwrap_or_default() / 512
            && kib >= memory.unwrap_or_default() / 8192 * 7
        {
            return Ok(());
        }
        if Instant::now() >= deadline {
            return Err(io::Error::other("waiting for hotplug"));
        }
        std::thread::sleep(Duration::from_millis(50));
    }
}
