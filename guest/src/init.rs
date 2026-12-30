//! The kernel mounts the read-only tools volume as its first root. No files
//! need to be injected into, or executed from, the owner's image on the host.
use std::ffi::CStr;
use std::fs::{self, File};
use std::io;
use std::os::fd::AsRawFd;
use std::os::unix::fs::{FileExt, PermissionsExt, symlink};
use std::path::Path;
use std::process::Command;

fn checked(result: libc::c_long) -> io::Result<()> {
    if result == -1 {
        Err(io::Error::last_os_error())
    } else {
        Ok(())
    }
}

fn dir(path: &str) -> io::Result<()> {
    match fs::create_dir(path) {
        Ok(()) => Ok(()),
        Err(e)
            if e.kind() == io::ErrorKind::AlreadyExists && fs::symlink_metadata(path)?.is_dir() =>
        {
            Ok(())
        }
        Err(e) => Err(e),
    }
}

fn mount(
    source: &CStr,
    target: &CStr,
    kind: &CStr,
    flags: libc::c_ulong,
    options: &CStr,
) -> io::Result<()> {
    // SAFETY: all arguments are NUL-terminated and live through mount.
    checked(unsafe {
        libc::mount(
            source.as_ptr(),
            target.as_ptr(),
            kind.as_ptr(),
            flags,
            options.as_ptr().cast(),
        )
    } as _)
}

pub fn boot() -> io::Result<()> {
    // devtmpfs is mounted automatically on /dev by the pinned kernel.
    mount(c"/dev/vda", c"/image", c"ext4", libc::MS_NOATIME, c"")?;
    dir("/image/.nca")?;
    dir("/image/dev")?;
    mount(c"/dev", c"/image/dev", c"", libc::MS_MOVE, c"")?;
    std::env::set_current_dir("/image")?;
    // SAFETY: pivot_root uses two static paths below the current directory.
    checked(unsafe { libc::syscall(libc::SYS_pivot_root, c".".as_ptr(), c".nca".as_ptr()) })?;
    std::env::set_current_dir("/")?;
    for path in [
        "/proc", "/sys", "/run", "/dev/pts", "/dev/shm", "/etc", "/root",
    ] {
        dir(path)?;
    }
    let protected = libc::MS_NOSUID | libc::MS_NODEV;
    mount(c"proc", c"/proc", c"proc", protected | libc::MS_NOEXEC, c"")?;
    mount(
        c"sysfs",
        c"/sys",
        c"sysfs",
        protected | libc::MS_NOEXEC,
        c"",
    )?;
    mount(c"tmpfs", c"/run", c"tmpfs", protected, c"mode=755")?;
    mount(c"tmpfs", c"/dev/shm", c"tmpfs", protected, c"mode=1777")?;
    mount(
        c"devpts",
        c"/dev/pts",
        c"devpts",
        libc::MS_NOSUID | libc::MS_NOEXEC,
        c"mode=620,gid=5,ptmxmode=666",
    )?;
    if !Path::new("/tmp").exists() {
        dir("/tmp")?;
        fs::set_permissions("/tmp", fs::Permissions::from_mode(0o1777))?;
    }
    for (name, target) in [
        ("/dev/fd", "/proc/self/fd"),
        ("/dev/stdin", "/proc/self/fd/0"),
        ("/dev/stdout", "/proc/self/fd/1"),
        ("/dev/stderr", "/proc/self/fd/2"),
    ] {
        if fs::symlink_metadata(name).is_err() {
            symlink(target, name)?;
        }
    }
    grow_root()?;
    ip(&["link", "set", "lo", "up"])?;
    Ok(())
}

pub fn resize() -> io::Result<()> {
    // virtio-mem pages are onlined automatically by the kernel. Some
    // images have no udev rules to activate hotplugged CPU cores.
    for entry in fs::read_dir("/sys/devices/system/cpu")? {
        let entry = entry?;
        if entry
            .file_name()
            .to_str()
            .and_then(|n| n.strip_prefix("cpu"))
            .and_then(|n| n.parse::<u32>().ok())
            .is_some()
        {
            let online = entry.path().join("online");
            if online.exists() && fs::read_to_string(&online)?.trim() == "0" {
                fs::write(online, "1")?;
            }
        }
    }
    grow_root()
}

// The disk is a private reflink of a raw ext4 filesystem. Grow it on the
// guest side, never by mounting an untrusted filesystem on the machine.
fn grow_root() -> io::Result<()> {
    const EXT4_IOC_RESIZE_FS: libc::Ioctl = 0x40086610;
    let mut sb = [0; 1024];
    File::open("/dev/vda")?.read_exact_at(&mut sb, 1024)?;
    let field = |i| u32::from_le_bytes(sb[i..i + 4].try_into().unwrap()) as u64;
    let current = field(4) | (field(0x150) << 32);
    let sectors: u64 = fs::read_to_string("/sys/class/block/vda/size")?
        .trim()
        .parse()
        .map_err(io::Error::other)?;
    let blocks = sectors >> (1 + field(24));
    if blocks > current {
        let root = File::open("/")?;
        // SAFETY: the ioctl takes a pointer to a u64, read synchronously.
        checked(unsafe { libc::ioctl(root.as_raw_fd(), EXT4_IOC_RESIZE_FS, &blocks) } as _)?;
    }
    Ok(())
}

pub fn ip(args: &[&str]) -> io::Result<()> {
    let status = Command::new("/.nca/bin/busybox")
        .arg("ip")
        .args(args)
        .status()?;
    if status.success() {
        Ok(())
    } else {
        Err(io::Error::other("guest IP configuration failed"))
    }
}

pub fn set_hostname(name: &str) -> io::Result<()> {
    // SAFETY: sethostname reads exactly the supplied byte count.
    checked(unsafe { libc::sethostname(name.as_ptr().cast(), name.len()) } as _)
}
