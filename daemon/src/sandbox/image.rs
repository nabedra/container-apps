//! Resolve before looking in the cache. Only the signed default can use
//! the cache without proving registry access on every new allocation.
use super::{disk, invalid, property_path};
use crate::{
    ContainerRuntime, NodeConfig,
    api::client::Client,
    docker::{self, Docker},
    scheduler::pinned_digest,
    types::{ImageRef, RegistryAuth},
};
use aws_lc_rs::digest;
use futures_util::StreamExt;
use serde_json::{Value, json};
use std::io::{self, Result};
use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::time::Duration;
use tokio::{fs, io::AsyncWriteExt, process::Command, time::timeout};

pub(super) async fn cache(
    cfg: &NodeConfig,
    image: &str,
    auth: Option<&RegistryAuth>,
    builtin: bool,
) -> Result<PathBuf> {
    let source = resolve(cfg, image, auth, builtin).await?;
    materialize(cfg, &source, auth).await
}

pub(super) struct Source {
    pub(super) pinned: ImageRef,
    key: String,
}

pub(super) async fn resolve(
    cfg: &NodeConfig,
    image: &str,
    auth: Option<&RegistryAuth>,
    builtin: bool,
) -> Result<Source> {
    let docker = Docker::new(cfg.docker_socket.clone());
    let normalized =
        crate::contract::validate::normalize_image(image).map_err(|why| invalid(&why))?;
    let image = normalized.as_str();
    if auth.is_some_and(|a| a.server != crate::scheduler::digest::image_host(image)) {
        return Err(invalid("registry credentials belong to a different host"));
    }
    let digest = if builtin {
        pinned_digest(image).ok_or_else(|| invalid("the default image must be pinned"))?
    } else {
        let found = docker
            .inspect_image(&ImageRef(image.to_owned()), auth)
            .await
            .map_err(|e| io::Error::other(e.message))?;
        let pin = pinned_digest(&format!("x@{}", found.digest.0))
            .ok_or_else(|| invalid("registry returned an invalid image digest"))?;
        if image.contains('@') && pinned_digest(image).as_ref() != Some(&pin) {
            return Err(invalid("registry returned a different image"));
        }
        pin
    };
    let pinned = ImageRef(format!("{}@{}", docker::repository(image), digest.0));
    // An untrusted registry can claim another repository's digest. Never
    // use that claim to select a private image or the signed default.
    let key = if builtin {
        digest.0["sha256:".len()..].to_owned()
    } else {
        // A manifest lookup alone need not grant pull access. Check even
        // when Docker or either of our disk caches already has the image.
        pull(&docker, &pinned, auth).await?;
        format!(
            "repo-{}",
            hex::encode(digest::digest(&digest::SHA256, pinned.0.as_bytes()))
        )
    };
    Ok(Source { pinned, key })
}

async fn pull(docker: &Docker, pinned: &ImageRef, auth: Option<&RegistryAuth>) -> Result<()> {
    docker
        .pull(pinned, auth)
        .await
        .map_err(|_| io::Error::other("could not pull the sandbox image"))?;
    Ok(())
}

pub(super) async fn materialize(
    cfg: &NodeConfig,
    source: &Source,
    auth: Option<&RegistryAuth>,
) -> Result<PathBuf> {
    let docker = Docker::new(cfg.docker_socket.clone());
    let pinned = &source.pinned;
    let root = disk::root(&cfg.data_dir);
    let key = &source.key;
    let path = root.join("images").join(format!("{key}.ext4"));
    if path.is_file() {
        return Ok(path);
    }
    let _hold = disk::lock(&root, key).await?;
    if path.is_file() {
        return Ok(path);
    }
    if !docker
        .image_present(pinned)
        .await
        .map_err(|e| io::Error::other(e.message))?
    {
        pull(&docker, pinned, auth).await?;
    }
    if docker
        .image_platform(pinned)
        .await
        .map_err(|e| io::Error::other(e.message))?
        .as_deref()
        != Some("linux/amd64")
    {
        return Err(invalid("sandbox image must be Linux x86_64"));
    }
    let client = Client::local(cfg.docker_socket.clone());
    let dir = path.with_extension("build");
    if dir.try_exists()? {
        fs::remove_dir_all(&dir).await?;
    }
    disk::private(&dir)?;
    // A daemon restart can leave an export unfinished. Only reclaim a
    // container identified by our persisted ID; never by a user-chosen name.
    let record = path.with_extension("export");
    if record.try_exists()? {
        let id = fs::read_to_string(&record).await?;
        remove(&client, &id).await?;
        fs::remove_file(&record).await?;
    }
    let params = json!({"Image":pinned.0,"Entrypoint":["/bin/false"],"NetworkDisabled":true,
        "HostConfig":{"NetworkMode":"none"}});
    let created: Value = client
        .request("POST", "/containers/create", Some(&params), &[])
        .await
        .map_err(|_| io::Error::other("Docker could not create the sandbox image export"))?;
    let id = created["Id"]
        .as_str()
        .filter(|s| valid_id(s))
        .ok_or_else(|| invalid("invalid Docker export ID"))?;
    let result = async {
        fs::write(&record, id).await?;
        convert(&client, id, &dir).await?;
        let output = dir.join("image.ext4");
        let target = path.clone();
        tokio::task::spawn_blocking(move || disk::replace(&output, &target)).await?
    }
    .await;
    let removed = remove(&client, id).await;
    if removed.is_ok() {
        fs::remove_file(&record).await?;
    }
    fs::remove_dir_all(&dir).await?;
    result?;
    removed?;
    Ok(path)
}

fn valid_id(id: &str) -> bool {
    id.len() == 64 && id.bytes().all(|b| b.is_ascii_hexdigit())
}

async fn remove(client: &Client, id: &str) -> Result<()> {
    if !valid_id(id) {
        return Err(invalid("invalid Docker export ID"));
    }
    match client
        .request::<Value>("DELETE", &format!("/containers/{id}?v=1"), None, &[])
        .await
    {
        Ok(_) => Ok(()),
        Err(e) if e.code == crate::ErrorCode::NotFound => Ok(()),
        Err(_) => Err(io::Error::other("could not clean up Docker sandbox export")),
    }
}

// Neither the image's entrypoint nor anything in its filesystem is ever
// executed. Preserve numeric ids and file capabilities. mkfs copies a
// directory into a fresh filesystem, never opening a guest-written one.
// Report the failed stage by exit code. tar's diagnostics can contain
// arbitrary image data and must never reach the machine log.
const CONVERT: &str = r#"set -eu
export PATH=/usr/sbin:/usr/bin:/sbin:/bin LC_ALL=C
tar -C /tree --numeric-owner --same-owner --same-permissions --xattrs --xattrs-include=security.capability --exclude=./.dockerenv --exclude=.dockerenv -xf - || exit 41
# GNU tar can stop at the end marker before Docker finishes sending padding.
cat >/dev/null || exit 41
bytes=$(du -sB1 /tree) || exit 42
bytes=${bytes%%[[:space:]]*}
count=$(du --inodes -s /tree) || exit 42
inodes=$(( ${count%%[[:space:]]*} * 2 + 4096 ))
mib=$(( (bytes + bytes / 4 + inodes * 1024) / 1048576 + 64 ))
truncate -s "$mib"M /image.ext4 || exit 43
mkfs.ext4 -q -F -b 4096 -m 0 -N "$inodes" -d /tree /image.ext4 || exit 44
"#;

async fn convert(client: &Client, id: &str, dir: &Path) -> Result<()> {
    let jail = dir.join("jail");
    let tree = dir.join("tree");
    let image = dir.join("image.ext4");
    disk::private(&jail)?;
    disk::private(&tree)?;
    disk::create(&image)?;
    fs::write(jail.join("convert"), CONVERT).await?;
    let mut stream = client
        .stream(&format!("/containers/{id}/export"))
        .await
        .map_err(|_| io::Error::other("Docker could not export the image"))?;
    let mut child = Command::new("systemd-run")
        .args([
            "--quiet",
            "--collect",
            "--wait",
            "--pipe",
            "-p",
            "PrivateNetwork=yes",
            "-p",
            "PrivateDevices=yes",
            "-p",
            "MountAPIVFS=yes",
            "-p",
            "NoNewPrivileges=yes",
            "-p",
            "CapabilityBoundingSet=CAP_CHOWN CAP_DAC_OVERRIDE CAP_FOWNER CAP_FSETID CAP_SETFCAP",
            "-p",
            "ProtectProc=invisible",
            "-p",
            "ProtectKernelTunables=yes",
            "-p",
            "ProtectControlGroups=yes",
            "-p",
            "RestrictNamespaces=yes",
            "-p",
            "SystemCallArchitectures=native",
            "-p",
            // systemd-run sends the unit-file keyword "none" as an
            // unknown address family. Deny socket creation at the syscall.
            "SystemCallFilter=~@mount @reboot @swap @module @raw-io socket:EAFNOSUPPORT socketpair:EAFNOSUPPORT",
            "-p",
            "NoExecPaths=+/tree +/image.ext4",
            "-p",
            "BindReadOnlyPaths=/usr /bin /sbin /lib -/lib64 -/etc/mke2fs.conf",
        ])
        .arg("-p")
        .arg(format!("RootDirectory={}", property_path(&jail)?))
        .arg("-p")
        .arg(format!(
            "BindPaths={}:/tree {}:/image.ext4",
            property_path(&tree)?,
            property_path(&image)?
        ))
        .args(["/bin/sh", "/convert"])
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .kill_on_drop(true)
        .spawn()?;
    let mut input = child.stdin.take().unwrap();
    let result = async {
        while let Some(part) = timeout(Duration::from_secs(300), stream.next()).await? {
            let bytes = part.map_err(|_| io::Error::other("Docker export interrupted"))?;
            input.write_all(&bytes).await?;
        }
        Ok::<(), io::Error>(())
    }
    .await;
    drop(input);
    let status = child.wait().await?;
    // If the converter exited first, the broken pipe is a consequence.
    // A failed Docker stream still takes precedence over a truncated tar.
    if status.success()
        || result
            .as_ref()
            .is_err_and(|e| e.kind() != io::ErrorKind::BrokenPipe)
    {
        return result;
    }
    let stage = match status.code() {
        Some(41) => "extract Docker export",
        Some(42) => "measure extracted image",
        Some(43) => "size sandbox image",
        Some(44) => "populate ext4 image",
        _ => "run sandbox image converter",
    };
    Err(io::Error::other(format!("could not {stage} ({status})")))
}
