//! File transfers have bounded queues in both directions. The blocking side
//! owns filesystem and tar operations. EOF requires a successful producer.
use super::{Client, path};
use crate::api::client::encode;
use crate::{Error, Result};
use bytes::Bytes;
use futures_util::{StreamExt, stream};
use std::collections::HashSet;
use std::fs::{self, File};
use std::io::{self, BufRead, BufReader, Read, Write};
use std::path::{Component, Path, PathBuf};
use std::process::{Command, Stdio};
use tokio::sync::mpsc;
use uuid::Uuid;

fn remote(arg: &str) -> Result<Option<String>> {
    let Some((name, file)) = arg.split_once(':') else {
        return Ok(None);
    };
    if !file.starts_with('/')
        || cfg!(windows) && name.len() == 1 && name.as_bytes()[0].is_ascii_alphabetic()
    {
        return Ok(None);
    }
    Ok(Some(format!("{}/files?path={}", path(name)?, encode(file))))
}

pub(super) async fn transfer(c: &Client, source: &str, destination: &str) -> Result<()> {
    match (remote(source)?, remote(destination)?) {
        (None, Some(target)) => upload(c, source.into(), target).await,
        (Some(target), None) => download(c, target, destination.into()).await,
        _ => Err(Error::invalid(
            "copy between one local path and one NAME:/absolute/path",
        )),
    }
}

struct Upload(mpsc::Sender<Result<Bytes>>);
impl Write for Upload {
    fn write(&mut self, data: &[u8]) -> io::Result<usize> {
        let n = data.len().min(64 << 10);
        if n > 0 {
            self.0
                .blocking_send(Ok(Bytes::copy_from_slice(&data[..n])))
                .map_err(|_| io::ErrorKind::BrokenPipe)?;
        }
        Ok(n)
    }
    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

async fn upload(c: &Client, source: PathBuf, target: String) -> Result<()> {
    let info = fs::symlink_metadata(&source)?;
    if linked(&info) || (!info.is_dir() && !info.is_file()) {
        return Err(Error::invalid("copy a regular file or directory"));
    }
    let (tx, rx) = mpsc::channel(4);
    let is_dir = info.is_dir();
    let producer = tokio::task::spawn_blocking(move || -> Result<()> {
        let mut writer = io::BufWriter::with_capacity(64 << 10, Upload(tx.clone()));
        let result = if is_dir {
            pack(&source, &mut writer)
        } else {
            File::open(source)
                .and_then(|mut file| io::copy(&mut file, &mut writer))
                .map(|_| ())
                .map_err(Error::from)
        }
        .and_then(|_| writer.flush().map_err(Error::from));
        if let Err(e) = &result {
            let _ = tx.blocking_send(Err(e.clone()));
        }
        result
    });
    let stream = stream::unfold(rx, |mut rx| async move {
        rx.recv().await.map(|item| (item, rx))
    });
    let sent = c
        .upload("PUT", &format!("{target}&tar={is_dir}"), Box::pin(stream))
        .await;
    let produced = producer.await.map_err(Error::internal)?;
    match sent {
        Err(e) if e.code != crate::ErrorCode::UnknownOutcome => Err(e),
        outcome => produced.and(outcome),
    }
}

/// A temporary bare repository lets Git apply nested .gitignore files to
/// a directory that isn't a checkout. Never put a .git in the user's tree.
struct Bare(PathBuf);
impl Drop for Bare {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn copy_git(dir: &Path) -> Command {
    let mut git = Command::new("git");
    git.current_dir(dir)
        .env_remove("GIT_DIR")
        .env_remove("GIT_COMMON_DIR")
        .env_remove("GIT_WORK_TREE")
        .env_remove("GIT_INDEX_FILE")
        .env_remove("GIT_LITERAL_PATHSPECS")
        .env_remove("GIT_GLOB_PATHSPECS")
        .env_remove("GIT_NOGLOB_PATHSPECS")
        .env_remove("GIT_ICASE_PATHSPECS")
        .args([
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.untrackedCache=false",
        ])
        .stderr(Stdio::null());
    git
}

#[derive(Default)]
struct Tracked {
    files: HashSet<Vec<u8>>,
    directories: HashSet<Vec<u8>>,
}

// Keep only exceptions to the ignore rules, including the directories we
// must descend into to reach them. Never open a path supplied by the index.
fn tracked_exceptions(dir: &Path) -> Result<Tracked> {
    let paths = copy_git(dir)
        .args([
            "ls-files",
            "-z",
            "--cached",
            "--ignored",
            "--exclude-standard",
        ])
        .output()?;
    if !paths.status.success() {
        return Err(Error::invalid("Git could not list tracked files"));
    }
    let mut keep = Tracked::default();
    for mut path in paths.stdout.split(|&b| b == 0).filter(|p| !p.is_empty()) {
        keep.files.insert(path.to_vec());
        while let Some(slash) = path.iter().rposition(|&b| b == b'/') {
            path = &path[..slash];
            if !keep.directories.insert(path.to_vec()) {
                break;
            }
        }
    }
    Ok(keep)
}

fn pack(dir: &Path, writer: impl Write) -> Result<()> {
    let dir = std::path::absolute(dir)?;
    let mut git = copy_git(&dir);
    let inside = copy_git(&dir)
        .args(["rev-parse", "--is-inside-work-tree"])
        .output()
        .map_err(|_| {
            Error::invalid("directory copy needs Git for .gitignore. Install Git and retry")
        })?;
    let (bare, keep) = if inside.status.success() && inside.stdout.trim_ascii() == b"true" {
        (None, tracked_exceptions(&dir)?)
    } else {
        let tmp =
            std::path::absolute(std::env::temp_dir())?.join(format!("nca-copy-{}", Uuid::new_v4()));
        fs::create_dir(&tmp)?;
        let bare = Bare(tmp);
        if !copy_git(&dir)
            .args(["init", "--quiet", "--bare", "--template="])
            .arg(&bare.0)
            .status()?
            .success()
        {
            return Err(Error::invalid("Git could not prepare directory copy"));
        }
        git.arg("--git-dir")
            .arg(&bare.0)
            .arg("--work-tree")
            .arg(&dir);
        (Some(bare), Tracked::default())
    };
    // check-ignore rejects literal pathspec mode. Skip its index lookup so
    // a filename containing wildcards cannot match unrelated tracked files.
    let mut child = git
        .env("GIT_FLUSH", "1")
        .args([
            "check-ignore",
            "--no-index",
            "--stdin",
            "-z",
            "--verbose",
            "--non-matching",
        ])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()?;
    let mut input = child.stdin.take().unwrap();
    let mut replies = BufReader::new(child.stdout.take().unwrap()).split(0);
    let mut archive = tar::Builder::new(writer);
    archive.follow_symlinks(false);
    let result = (|| -> Result<()> {
        let mut pending = vec![PathBuf::new()];
        while let Some(folder) = pending.pop() {
            for item in fs::read_dir(dir.join(&folder))? {
                let item = item?;
                let name = folder.join(item.file_name());
                let info = item.metadata()?;
                let kind = info.file_type();
                if item.file_name().eq_ignore_ascii_case(".git")
                    || bare.as_ref().is_some_and(|tmp| tmp.0 == item.path())
                    || linked(&info)
                    || !kind.is_file() && !kind.is_dir()
                {
                    continue;
                }
                let raw = name
                    .to_str()
                    .ok_or_else(|| Error::invalid("Git copy requires UTF-8 paths"))?;
                #[cfg(windows)]
                let raw = raw.replace('\\', "/");
                // A leading colon introduces Git pathspec syntax.
                input.write_all(format!("./{raw}\0").as_bytes())?;
                input.flush()?;
                let mut field = || {
                    replies
                        .next()
                        .ok_or_else(|| Error::invalid("Git could not check .gitignore"))?
                        .map_err(Error::from)
                };
                let _source = field()?;
                let _line = field()?;
                let pattern = field()?;
                let _name = field()?;
                let tracked = if kind.is_dir() {
                    &keep.directories
                } else {
                    &keep.files
                };
                if !pattern.is_empty()
                    && !pattern.starts_with(b"!")
                    && !tracked.contains(raw.as_bytes())
                {
                    continue;
                }
                if kind.is_dir() {
                    archive.append_dir(&name, item.path())?;
                    pending.push(name);
                } else {
                    archive.append_file(&name, &mut File::open(item.path())?)?;
                }
            }
        }
        Ok(())
    })();
    drop(input);
    let status = child.wait()?;
    result?;
    if !matches!(status.code(), Some(0 | 1)) {
        return Err(Error::invalid("Git could not check .gitignore"));
    }
    archive.finish()?;
    Ok(())
}

struct Download {
    rx: mpsc::Receiver<Bytes>,
    current: Bytes,
}
impl Read for Download {
    fn read(&mut self, out: &mut [u8]) -> io::Result<usize> {
        if out.is_empty() {
            return Ok(0);
        }
        if self.current.is_empty() {
            self.current = self
                .rx
                .blocking_recv()
                .ok_or(io::ErrorKind::UnexpectedEof)?;
        }
        let n = out.len().min(self.current.len());
        out[..n].copy_from_slice(&self.current.split_to(n));
        Ok(n)
    }
}

async fn download(c: &Client, target: String, destination: PathBuf) -> Result<()> {
    let (headers, mut source) = c.stream_with_headers(&target).await?;
    let tar = match headers.get("content-type").map(|v| v.as_bytes()) {
        Some(b"application/x-tar") => true,
        Some(b"application/octet-stream") => false,
        _ => return Err(Error::unavailable("invalid sandbox download type")),
    };
    let (tx, rx) = mpsc::channel(4);
    let consumer = tokio::task::spawn_blocking(move || {
        let mut data = Download {
            rx,
            current: Bytes::new(),
        };
        if tar {
            extract(&destination, &mut data)?;
            io::copy(&mut data, &mut io::sink())?;
        } else {
            save(&destination, &mut data, None)?;
        }
        Ok::<_, Error>(())
    });
    while let Some(chunk) = source.next().await {
        if tx.send(chunk?).await.is_err() {
            break;
        }
    }
    let _ = tx.send(Bytes::new()).await;
    consumer.await.map_err(Error::internal)?
}

/// Staging beside the destination avoids following existing hard links or
/// truncating a good file when the connection breaks.
fn save(path: &Path, mut data: impl Read, entry: Option<(u32, u64)>) -> Result<()> {
    if path
        .symlink_metadata()
        .is_ok_and(|m| linked(&m) || !m.is_file())
    {
        return Err(Error::invalid("destination must be a regular file"));
    }
    let tmp = path.with_file_name(format!(".nca-{}", Uuid::new_v4()));
    let mut options = File::options();
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    let mut file = options.create_new(true).write(true).open(&tmp)?;
    let result = (|| -> Result<()> {
        let written = io::copy(&mut data, &mut file)?;
        if entry.is_some_and(|(_, size)| written != size) {
            return Err(unsafe_entry());
        }
        #[cfg(unix)]
        if let Some((mode, _)) = entry {
            use std::os::unix::fs::PermissionsExt;
            file.set_permissions(fs::Permissions::from_mode(0o600 | (mode & 0o100)))?;
        }
        drop(file);
        fs::rename(&tmp, path)?;
        Ok(())
    })();
    if result.is_err() {
        let _ = fs::remove_file(tmp);
    }
    result
}

fn unsafe_entry() -> Error {
    Error::invalid("unsafe sandbox archive entry")
}

fn linked(meta: &fs::Metadata) -> bool {
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        // A junction is a reparse point too, but may report itself as a directory.
        meta.file_attributes() & 0x400 != 0
    }
    #[cfg(not(windows))]
    meta.is_symlink()
}

#[cfg(windows)]
fn windows_alias(name: &str) -> bool {
    let stem = name
        .split('.')
        .next()
        .unwrap_or("")
        .trim_end()
        .to_ascii_uppercase();
    // Device names are aliases even with an extension, and NTFS may give
    // .git a short directory name.
    matches!(
        stem.as_str(),
        "CON" | "PRN" | "AUX" | "NUL" | "CONIN$" | "CONOUT$" | "CLOCK$"
    ) || stem.starts_with("GIT~")
        || stem
            .strip_prefix("COM")
            .or_else(|| stem.strip_prefix("LPT"))
            .is_some_and(|n| {
                matches!(
                    n,
                    "0" | "1" | "2" | "3" | "4" | "5" | "6" | "7" | "8" | "9" | "¹" | "²" | "³"
                )
            })
}

fn directory(path: &Path) -> Result<()> {
    match fs::create_dir(path) {
        Ok(()) => Ok(()),
        Err(e) if e.kind() == io::ErrorKind::AlreadyExists => {
            let info = fs::symlink_metadata(path)?;
            if linked(&info) || !info.is_dir() {
                return Err(unsafe_entry());
            }
            Ok(())
        }
        Err(e) => Err(e.into()),
    }
}

fn extract(root: &Path, data: impl Read) -> Result<()> {
    directory(root)?;
    let mut archive = tar::Archive::new(data);
    let mut long = None;
    // Inspect extension sizes before allocating a name from a hostile guest.
    for entry in archive.entries()?.raw(true) {
        let mut entry = entry?;
        let kind = entry.header().entry_type();
        if kind.is_gnu_longname() && entry.size() <= 65536 && long.is_none() {
            let mut s = String::new();
            entry.read_to_string(&mut s)?;
            long = Some(PathBuf::from(s.trim_end_matches('\0')));
            continue;
        }
        let name = long.take().unwrap_or(entry.path()?.into_owned());
        let mut destination = root.to_path_buf();
        let mut parts = name.components().peekable();
        if parts.peek().is_none() {
            return Err(unsafe_entry());
        }
        while let Some(part) = parts.next() {
            let Component::Normal(component) = part else {
                return Err(unsafe_entry());
            };
            let text = component.to_str().ok_or_else(unsafe_entry)?;
            if text.contains([':', '\\', '\0'])
                || text.eq_ignore_ascii_case(".git")
                || text.ends_with(['.', ' '])
            {
                return Err(unsafe_entry());
            }
            #[cfg(windows)]
            if windows_alias(text) {
                return Err(unsafe_entry());
            }
            destination.push(component);
            if parts.peek().is_some() || kind.is_dir() {
                directory(&destination)?;
            }
        }
        if kind.is_file() {
            let size = entry.size();
            let mode = entry.header().mode()?;
            save(&destination, &mut entry, Some((mode, size)))?;
        } else if !kind.is_dir() {
            return Err(unsafe_entry());
        }
    }
    if long.is_some() {
        return Err(unsafe_entry());
    }
    Ok(())
}
