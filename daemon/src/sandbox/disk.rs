//! Only the host-owned XFS is mounted here. A guest disk is always
//! treated as opaque bytes, even after the guest stops.
use super::{invalid, run};
use std::fs::{self, File, OpenOptions};
use std::io::{self, Result};
use std::os::fd::AsRawFd;
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use std::process::Command;

pub(super) fn private(dir: &Path) -> Result<()> {
    fs::DirBuilder::new()
        .mode(0o700)
        .recursive(true)
        .create(dir)
}

pub(super) fn create(path: &Path) -> Result<File> {
    OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(path)
}

pub(super) fn replace(from: &Path, to: &Path) -> Result<()> {
    File::open(from)?.sync_all()?;
    fs::rename(from, to)?;
    File::open(to.parent().unwrap())?.sync_all()
}

pub(super) fn open(path: &Path) -> Result<File> {
    OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NONBLOCK | libc::O_NOFOLLOW)
        .open(path)
}

pub(super) fn clone_disk(base: &Path, path: &Path, bytes: u64) -> Result<()> {
    clone_from(&open(base)?, path, bytes)
}

pub(super) fn clone_from(source: &File, path: &Path, bytes: u64) -> Result<()> {
    reflink(source, path, bytes)?;
    publish(path)
}

/// Takes the copy without waiting for the disk. Its name stays `.partial`,
/// which nothing reads, until `publish` has made it durable.
pub(super) fn reflink(source: &File, path: &Path, bytes: u64) -> Result<()> {
    if source.metadata()?.len() > bytes {
        return Err(invalid("image is larger than the requested disk"));
    }
    let tmp = path.with_extension("partial");
    if tmp.try_exists()? {
        fs::remove_file(&tmp)?;
    }
    let dest = create(&tmp)?;
    // SAFETY: both descriptors remain open until after the ioctl.
    if unsafe { libc::ioctl(dest.as_raw_fd(), libc::FICLONE, source.as_raw_fd()) } < 0 {
        return Err(io::Error::last_os_error());
    }
    dest.set_len(bytes)
}

pub(super) fn publish(path: &Path) -> Result<()> {
    replace(&path.with_extension("partial"), path)
}

/// For a new sandbox, whose disk is made again if its start is cut short. The
/// copy is in use before `settle` makes it durable. After a power loss it may be
/// gone, but never half there: XFS recovers the shared blocks, the size and the
/// name in the order in which they were made.
pub(super) fn place(base: &Path, path: &Path, bytes: u64) -> Result<()> {
    reflink(&open(base)?, path, bytes)?;
    fs::rename(path.with_extension("partial"), path)
}

pub(super) fn settle(path: &Path) -> Result<()> {
    File::open(path)?.sync_all()?;
    File::open(path.parent().unwrap())?.sync_all()
}

pub(super) fn root(data: &Path) -> PathBuf {
    data.join("sandboxes")
}

fn xfs(path: &Path) -> Result<bool> {
    let f = File::open(path)?;
    let mut info = std::mem::MaybeUninit::<libc::statfs>::uninit();
    // SAFETY: fstatfs initializes the supplied struct on success.
    if unsafe { libc::fstatfs(f.as_raw_fd(), info.as_mut_ptr()) } != 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(unsafe { info.assume_init() }.f_type == libc::XFS_SUPER_MAGIC)
}

fn probe(dir: &Path) -> Result<()> {
    let source = dir.join("probe.source");
    let copy = dir.join("probe.copy");
    for p in [&source, &copy] {
        if p.try_exists()? {
            fs::remove_file(p)?;
        }
    }
    create(&source)?.set_len(4096)?;
    let result = clone_disk(&source, &copy, 4096);
    fs::remove_file(&source)?;
    for path in [copy.clone(), copy.with_extension("partial")] {
        if path.try_exists()? {
            fs::remove_file(path)?;
        }
    }
    result
}

pub(super) fn provision(data: &Path) -> Result<()> {
    let guard = OpenOptions::new()
        .write(true)
        .create(true)
        .truncate(false)
        .mode(0o600)
        .open(data.join("sandbox-storage.lock"))?;
    guard.lock()?;
    let dir = root(data);
    private(&dir)?;
    if !xfs(&dir)? || probe(&dir).is_err() {
        if fs::read_dir(&dir)?.next().is_some() {
            return Err(invalid("cannot mount over existing sandbox data"));
        }
        let backing = data.join("sandboxes.xfs");
        if !backing.try_exists()? {
            let tmp = data.join("sandboxes.xfs.partial");
            if tmp.try_exists()? {
                fs::remove_file(&tmp)?;
            }
            let mut stat = std::mem::MaybeUninit::<libc::statvfs>::uninit();
            // SAFETY: the lock file is on the backing filesystem.
            if unsafe { libc::fstatvfs(guard.as_raw_fd(), stat.as_mut_ptr()) } != 0 {
                return Err(io::Error::last_os_error());
            }
            let stat = unsafe { stat.assume_init() };
            let capacity = stat.f_blocks.saturating_mul(stat.f_frsize);
            create(&tmp)?.set_len(capacity)?;
            run(Command::new("mkfs.xfs")
                .args(["-q", "-m", "reflink=1"])
                .arg(&tmp))?;
            replace(&tmp, &backing)?;
        }
        run(Command::new("mount")
            .args(["-t", "xfs", "-o", "loop,nosuid,nodev,noexec,discard"])
            .arg(&backing)
            .arg(&dir))?;
        if !xfs(&dir)? {
            return Err(invalid("sandbox mount is not XFS"));
        }
        probe(&dir)?;
    }
    for child in ["images", "boxes", "locks", "saved"] {
        private(&dir.join(child))?;
    }
    Ok(())
}

pub(super) async fn lock(root: &Path, key: &str) -> Result<File> {
    let file = OpenOptions::new()
        .create(true)
        .truncate(false)
        .write(true)
        .mode(0o600)
        .open(root.join("locks").join(key))?;
    // Never consume a blocking worker waiting for another start. The
    // holder may itself need the pool to finish converting the image.
    loop {
        match file.try_lock() {
            Ok(()) => return Ok(file),
            Err(fs::TryLockError::WouldBlock) => {
                tokio::time::sleep(std::time::Duration::from_millis(5)).await
            }
            Err(fs::TryLockError::Error(e)) => return Err(e),
        }
    }
}
