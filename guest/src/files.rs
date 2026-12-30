//! Open each directory component relative to a pinned directory. No path
//! from an archive can follow a link, create a device, or name a parent.
use crate::protocol::{CHUNK, Channel, Response};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use serde::Deserialize;
use std::fs::{self, File, OpenOptions, Permissions};
use std::io::{self, Read, Write};
use std::os::fd::AsRawFd;
use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
use std::path::{Component, Path, PathBuf};

fn absolute(path: &str) -> io::Result<&Path> {
    let path = Path::new(path);
    if !path.is_absolute() {
        return Err(io::Error::other("expected an absolute guest path"));
    }
    Ok(path)
}

fn pinned(dir: &File) -> PathBuf {
    format!("/proc/self/fd/{}", dir.as_raw_fd()).into()
}

fn directory(root: &File, path: &Path, create: bool) -> io::Result<File> {
    let mut dir = root.try_clone()?;
    for component in path.components() {
        let name = match component {
            Component::Normal(name) => name,
            Component::CurDir => continue,
            _ => return Err(io::Error::other("unsafe file path")),
        };
        let next = pinned(&dir).join(name);
        if create
            && let Err(e) = fs::create_dir(&next)
            && e.kind() != io::ErrorKind::AlreadyExists
        {
            return Err(e);
        }
        dir = File::options()
            .read(true)
            .custom_flags(libc::O_DIRECTORY | libc::O_NOFOLLOW)
            .open(next)?;
    }
    Ok(dir)
}

fn target(root: &File, path: &Path, create: bool) -> io::Result<(File, PathBuf)> {
    let name = path
        .file_name()
        .ok_or_else(|| io::Error::other("expected a file name"))?;
    let dir = directory(root, path.parent().unwrap(), create)?;
    let dest = pinned(&dir).join(name);
    Ok((dir, dest))
}

fn relative(path: &str) -> io::Result<&Path> {
    Ok(absolute(path)?.strip_prefix("/").unwrap())
}

fn open(path: &Path) -> io::Result<File> {
    let kind = fs::symlink_metadata(path)?.file_type();
    if !kind.is_file() && !kind.is_dir() {
        return Err(io::Error::other("expected regular file or directory"));
    }
    let file = File::options()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)?;
    if file.metadata()?.file_type() != kind {
        return Err(io::Error::other("file type changed"));
    }
    Ok(file)
}

// A new file receives the first bytes immediately. Replace existing files by
// rename so a failed upload or edit cannot truncate them or follow hard links.
fn write_file(
    path: &Path,
    mode: Option<u32>,
    write: impl FnOnce(&mut File) -> io::Result<()>,
) -> io::Result<()> {
    let mut options = OpenOptions::new();
    options.write(true).create_new(true).mode(0o600);
    let (mut file, temp, mode) = match options.open(path) {
        Ok(file) => (file, path.to_owned(), mode.unwrap_or(0o644)),
        Err(e) if e.kind() == io::ErrorKind::AlreadyExists => {
            let previous = fs::symlink_metadata(path)?;
            if !previous.is_file() {
                return Err(io::Error::other("expected regular file"));
            }
            let uuid = fs::read_to_string("/proc/sys/kernel/random/uuid")?;
            let temp = path.with_file_name(format!(".nca-{}", uuid.trim()));
            (
                options.open(&temp)?,
                temp,
                mode.unwrap_or_else(|| previous.permissions().mode()),
            )
        }
        Err(e) => return Err(e),
    };
    let result = write(&mut file).and_then(|_| {
        file.set_permissions(Permissions::from_mode(mode & 0o777))?;
        if temp != path {
            fs::rename(&temp, path)?;
        }
        Ok(())
    });
    if result.is_err() {
        let _ = fs::remove_file(temp);
    }
    result
}

pub fn put(socket: &mut Channel, path: &str, tar: bool) -> io::Result<()> {
    let root = File::open("/")?;
    let mut body = socket.body();
    if tar {
        let dir = directory(&root, relative(path)?, true)?;
        extract(&dir, &mut body)?;
        io::copy(&mut body, &mut io::sink())?;
    } else {
        let (_dir, dest) = target(&root, relative(path)?, true)?;
        write_file(&dest, None, |file| io::copy(&mut body, file).map(|_| ()))?;
    }
    socket.send(Response::Done)
}

fn extract(dir: &File, body: impl Read) -> io::Result<()> {
    let mut archive = tar::Archive::new(body);
    // Inspect extension sizes before tar allocates any long names or PAX data.
    let mut long_name = None;
    for entry in archive.entries()?.raw(true) {
        let mut entry = entry?;
        let kind = entry.header().entry_type();
        let size = entry.size();
        if kind.is_gnu_longname() || kind.is_pax_local_extensions() {
            if size > 65536 || long_name.is_some() {
                return Err(io::Error::other("invalid tar extension"));
            }
            if kind.is_gnu_longname() {
                let mut name = String::new();
                entry.read_to_string(&mut name)?;
                long_name = Some(PathBuf::from(name.trim_end_matches('\0')));
            } else if let Some(fields) = entry.pax_extensions()? {
                for field in fields {
                    let field = field?;
                    if field.key_bytes() == b"path" {
                        long_name = Some(PathBuf::from(field.value().map_err(io::Error::other)?));
                    }
                }
            }
            continue;
        }
        let name = long_name.take().unwrap_or(entry.path()?.into_owned());
        if kind.is_dir() {
            directory(dir, &name, true)?;
        } else if kind.is_file() {
            let (_parent, dest) = target(dir, &name, true)?;
            write_file(&dest, Some(entry.header().mode()?), |file| {
                if io::copy(&mut entry, file)? != size {
                    return Err(io::Error::other("truncated tar entry"));
                }
                Ok(())
            })?;
        } else {
            return Err(io::Error::other("unsupported tar entry"));
        }
    }
    if long_name.is_some() {
        return Err(io::Error::other("missing tar entry"));
    }
    Ok(())
}

struct Download<'a>(&'a mut Channel);

impl Write for Download<'_> {
    fn write(&mut self, data: &[u8]) -> io::Result<usize> {
        let n = data.len().min(CHUNK);
        if n != 0 {
            self.0.send(Response::Data {
                data: STANDARD.encode(&data[..n]),
            })?;
        }
        Ok(n)
    }

    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

fn pack<W: Write>(archive: &mut tar::Builder<W>, dir: &File, prefix: &Path) -> io::Result<()> {
    for entry in fs::read_dir(pinned(dir))? {
        let entry = entry?;
        let mut file = open(&entry.path())?;
        let meta = file.metadata()?;
        let name = prefix.join(entry.file_name());
        if meta.is_dir() {
            let mut header = tar::Header::new_gnu();
            header.set_metadata(&meta);
            header.set_size(0);
            archive.append_data(&mut header, &name, io::empty())?;
            pack(archive, &file, &name)?;
        } else {
            archive.append_file(&name, &mut file)?;
        }
    }
    Ok(())
}

pub fn get(socket: &mut Channel, path: &str, tar: Option<bool>) -> io::Result<()> {
    let root = File::open("/")?;
    let path = relative(path)?;
    let mut file = if path.as_os_str().is_empty() {
        root
    } else {
        let (_dir, dest) = target(&root, path, false)?;
        open(&dest)?
    };
    let directory = file.metadata()?.is_dir();
    if tar.is_some_and(|expected| expected != directory) {
        return Err(io::Error::other("incorrect file type"));
    }
    socket.send(Response::File { tar: directory })?;
    let mut out = Download(socket);
    if directory {
        let mut archive = tar::Builder::new(out);
        pack(&mut archive, &file, Path::new(""))?;
        archive.finish()?;
    } else {
        io::copy(&mut file, &mut out)?;
    }
    socket.send(Response::Done)
}

pub fn list(socket: &mut Channel, path: &str) -> io::Result<()> {
    let dir = directory(&File::open("/")?, relative(path)?, false)?;
    for item in fs::read_dir(pinned(&dir))? {
        let item = item?;
        let meta = item.metadata()?;
        socket.send(Response::Entry {
            name: item
                .file_name()
                .to_str()
                .ok_or_else(|| io::Error::other("invalid UTF-8 file name"))?,
            directory: meta.is_dir(),
            size: meta.len(),
        })?;
    }
    socket.send(Response::Done)
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Edit {
    old: String,
    new: String,
}

pub fn edit(
    socket: &mut Channel,
    path: &str,
    old: Option<String>,
    new: Option<String>,
) -> io::Result<()> {
    let Edit { old, new } = match (old, new) {
        (Some(old), Some(new)) => Edit { old, new },
        (None, None) => serde_json::from_str(&socket.text()?)?,
        _ => return Err(io::Error::other("expected old and new")),
    };
    if old.is_empty() {
        return Err(io::Error::other("empty edit pattern"));
    }
    let (_dir, dest) = target(&File::open("/")?, relative(path)?, false)?;
    let mut file = open(&dest)?;
    write_file(&dest, None, |out| {
        let finder = memchr::memmem::Finder::new(old.as_bytes());
        let mut data = vec![0; CHUNK.max(old.len()) + old.len()];
        let mut held = 0;
        let mut changed = false;
        loop {
            let n = file.read(&mut data[held..])?;
            let end = held + n;
            if n == 0 {
                break;
            }
            let mut start = 0;
            if let Some(pos) = finder.find(&data[..end]) {
                if changed || finder.find(&data[pos + 1..end]).is_some() {
                    return Err(io::Error::other("ambiguous edit"));
                }
                out.write_all(&data[..pos])?;
                out.write_all(new.as_bytes())?;
                start = pos + old.len();
                changed = true;
            }
            held = (end - start).min(old.len() - 1);
            out.write_all(&data[start..end - held])?;
            data.copy_within(end - held..end, 0);
        }
        if !changed {
            return Err(io::Error::other("edit text missing"));
        }
        out.write_all(&data[..held])
    })?;
    socket.send(Response::Done)
}
