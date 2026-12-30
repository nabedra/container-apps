//! The sandbox runtime belongs to the running daemon version. It is installed
//! separately so an unavailable runtime can never hold up a deploy or restart.
//! Only the signed manifest supplies the archive, its members and the image.

use super::release::{Asset, Release};
use super::source::{MAX_MANIFEST, MAX_SIGNATURE, Source};
use crate::local::LocalHandle;
use crate::machine::{facts, status::StatusSender, view::ViewCache};
use crate::types::FactsReport;
use crate::{NodeConfig, VERSION, cluster};
use serde::Deserialize;
use std::collections::{BTreeMap, BTreeSet};
use std::fs::{self, File, Permissions};
use std::io::{self, Read, Write};
use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::Duration;

pub(crate) const SOURCE_KEY: &str = "sandbox_release_source";
const ARCHIVE: &str = "nca-sandbox-x86_64.tar.zst";
const FILES: [&str; 5] = [
    "cloud-hypervisor",
    "ch-remote",
    "vmlinux",
    "tools.ext4",
    "NOTICE",
];

#[derive(Clone, Debug, PartialEq, Eq, Deserialize)]
pub struct Bundle {
    archive: Asset,
    image: String,
    /// SHA-256 per file lets a reboot verify the install offline.
    files: BTreeMap<String, String>,
}

impl Bundle {
    fn verified(manifest: &[u8], signature: &[u8]) -> Result<Self, String> {
        let release = Release::verified(manifest, signature)?;
        if release.version != VERSION {
            return Err(format!(
                "expected sandbox release {VERSION}, got {}",
                release.version
            ));
        }
        let bundle = release
            .sandbox
            .ok_or("release.json lacks the sandbox runtime")?;
        let archive = &bundle.archive;
        let digest = |s: &str| {
            s.len() == 64
                && s.bytes()
                    .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
        };
        if archive.name != ARCHIVE
            || !digest(&archive.sha256)
            || !(1..=super::MAX_BINARY).contains(&archive.size)
            || bundle.files.len() != FILES.len()
            || !FILES
                .iter()
                .all(|name| bundle.files.get(*name).is_some_and(|s| digest(s)))
        {
            return Err("invalid signed sandbox archive or member hashes".into());
        }
        let image = &bundle.image;
        let valid = image.split_once("@sha256:").is_some_and(|(repo, hash)| {
            digest(hash)
                && !repo.is_empty()
                && repo == crate::docker::repository(image)
                && repo
                    .bytes()
                    .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b"./_:-".contains(&b))
        });
        if !valid {
            return Err("the signed sandbox image needs a repository and SHA-256 digest".into());
        }
        Ok(bundle)
    }
}

/// The VM launcher only gets paths from a completed installation.
#[derive(Clone, Debug)]
pub struct Runtime {
    pub engine: PathBuf,
    pub remote: PathBuf,
    pub kernel: PathBuf,
    pub tools: PathBuf,
    pub default_image: String,
}

// The daemon can also run several machines in one process. Keep the verified
// file identities per data directory. Do not hash the tools disk on each boot
// of a guest, or trust a marker on disk after a daemon restart.
static READY: Mutex<BTreeMap<PathBuf, Installed>> = Mutex::new(BTreeMap::new());

struct Installed {
    runtime: Runtime,
    stamps: Vec<Stamp>,
}

#[derive(PartialEq)]
struct Stamp(u64, u64, i64, i64);

impl Runtime {
    fn stamps(&self) -> io::Result<Vec<Stamp>> {
        [&self.engine, &self.remote, &self.kernel, &self.tools]
            .into_iter()
            .map(|path| {
                let m = path.symlink_metadata()?;
                Ok(Stamp(m.dev(), m.ino(), m.ctime(), m.ctime_nsec()))
            })
            .collect()
    }
}

pub fn ready(data_dir: &Path) -> Result<Runtime, String> {
    let map = READY.lock().map_err(|_| "sandbox runtime unavailable")?;
    let installed = map.get(data_dir).ok_or("sandbox runtime is not ready")?;
    if installed.runtime.stamps().ok().as_ref() != Some(&installed.stamps) {
        return Err("sandbox runtime files changed since verification".into());
    }
    Ok(installed.runtime.clone())
}

fn invalid(reason: impl Into<String>) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, reason.into())
}

fn mode(name: &str) -> u32 {
    if matches!(name, "cloud-hypervisor" | "ch-remote") {
        0o555
    } else {
        0o444
    }
}

fn read_small(path: &Path, limit: usize) -> io::Result<Vec<u8>> {
    let mut bytes = vec![];
    File::open(path)?
        .take(limit as u64 + 1)
        .read_to_end(&mut bytes)?;
    if bytes.len() > limit {
        return Err(invalid("oversized cached release metadata"));
    }
    Ok(bytes)
}

fn cached(dir: &Path) -> io::Result<Installed> {
    let bundle = Bundle::verified(
        &read_small(&dir.join("release.json"), MAX_MANIFEST)?,
        &read_small(&dir.join("release.json.sig"), MAX_SIGNATURE)?,
    )
    .map_err(invalid)?;
    let runtime = Runtime {
        engine: dir.join(FILES[0]),
        remote: dir.join(FILES[1]),
        kernel: dir.join(FILES[2]),
        tools: dir.join(FILES[3]),
        default_image: bundle.image,
    };
    let stamps = runtime.stamps()?;
    let mut buffer = vec![0u8; 128 * 1024];
    for name in FILES {
        let path = dir.join(name);
        let m = path.symlink_metadata()?;
        if !m.is_file() || m.mode() & 0o7777 != mode(name) || m.len() > super::MAX_BINARY {
            return Err(invalid(format!("bad runtime file {name}")));
        }
        let mut file = File::open(path)?;
        let mut hash = aws_lc_rs::digest::Context::new(&aws_lc_rs::digest::SHA256);
        loop {
            let n = file.read(&mut buffer)?;
            if n == 0 {
                break;
            }
            hash.update(&buffer[..n]);
        }
        if hex::encode(hash.finish().as_ref()) != bundle.files[name] {
            return Err(invalid(format!("wrong hash for {name}")));
        }
    }
    Ok(Installed { runtime, stamps })
}

/// Consume only the five named, regular files. Never apply tar paths, modes,
/// links, ownership, or other metadata supplied by the archive.
fn extract(dir: &Path, manifest: &[u8], signature: &[u8]) -> io::Result<()> {
    let archive = dir.join(ARCHIVE);
    let stream = ruzstd::decoding::StreamingDecoder::new(File::open(&archive)?)
        .map_err(|_| invalid("invalid zstd stream in sandbox runtime"))?;
    let mut tar = tar::Archive::new(stream.take(super::MAX_BINARY + (1 << 20)));
    let mut missing = BTreeSet::from(FILES);
    let mut left = super::MAX_BINARY;
    for entry in tar.entries()? {
        let mut entry = entry?;
        let path = entry.path_bytes();
        let name = std::str::from_utf8(&path).map_err(|_| invalid("invalid archive path"))?;
        let name = missing
            .take(name)
            .ok_or_else(|| invalid("unexpected runtime file"))?;
        if !entry.header().entry_type().is_file() || entry.size() == 0 || entry.size() > left {
            return Err(invalid(format!("invalid runtime member {name}")));
        }
        left -= entry.size();
        let mut out = File::options()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(dir.join(name))?;
        let size = entry.size();
        if io::copy(&mut entry, &mut out)? != size {
            return Err(invalid(format!("truncated runtime member {name}")));
        }
        out.set_permissions(Permissions::from_mode(mode(name)))?;
        out.sync_all()?;
    }
    if !missing.is_empty() {
        return Err(invalid("incomplete sandbox runtime"));
    }
    fs::remove_file(archive)?;
    for (name, bytes) in [("release.json", manifest), ("release.json.sig", signature)] {
        let mut file = File::create_new(dir.join(name))?;
        file.write_all(bytes)?;
        file.sync_all()?;
    }
    File::open(dir)?.sync_all()
}

struct Stage(PathBuf);

impl Drop for Stage {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

async fn install(cfg: &NodeConfig, url: &str) -> Result<Installed, String> {
    let root = cfg.data_dir.join("sandbox-runtime");
    let dir = root.join(VERSION);
    let local = dir.clone();
    if let Ok(verified) = crate::probe::blocking(move || cached(&local))
        .await
        .map_err(|e| e.to_string())?
    {
        return Ok(verified);
    }
    let source = Source::new(cfg, url).installed_version();
    let (manifest, signature) = source.manifest().await.map_err(|p| p.message())?;
    let bundle = Bundle::verified(&manifest, &signature)?;
    fs::create_dir_all(&root).map_err(|e| e.to_string())?;
    let path = root.join(format!(".stage-{}", uuid::Uuid::new_v4()));
    fs::DirBuilder::new()
        .mode(0o700)
        .create(&path)
        .map_err(|e| e.to_string())?;
    let stage = Stage(path);
    source
        .download_file(VERSION, &bundle.archive, &stage.0.join(ARCHIVE), false)
        .await?;
    crate::probe::blocking(move || -> io::Result<Installed> {
        extract(&stage.0, &manifest, &signature)?;
        let mut verified = cached(&stage.0)?;
        fs::set_permissions(&stage.0, Permissions::from_mode(0o755))?;
        // Never replace another version: an older VM may still be using it.
        if dir.try_exists()? {
            let bad = Stage(root.join(format!(".bad-{}", uuid::Uuid::new_v4())));
            fs::rename(&dir, &bad.0)?;
        }
        fs::rename(&stage.0, &dir)?;
        File::open(&root)?.sync_all()?;
        verified.runtime.engine = dir.join(FILES[0]);
        verified.runtime.remote = dir.join(FILES[1]);
        verified.runtime.kernel = dir.join(FILES[2]);
        verified.runtime.tools = dir.join(FILES[3]);
        Ok(verified)
    })
    .await
    .map_err(|e| e.to_string())?
    .map_err(|e| e.to_string())
}

/// What the log says, and what the machine's status says about it.
struct Refusal {
    reason: String,
    status: String,
}

impl From<String> for Refusal {
    fn from(reason: String) -> Self {
        Self {
            reason,
            status: "check the signed release, image and machine log".into(),
        }
    }
}

async fn provision(cfg: &NodeConfig, url: &str) -> Result<(), Refusal> {
    let installed = install(cfg, url).await?;
    crate::sandbox::prepare(cfg, &installed.runtime.default_image).await?;
    crate::sandbox::trial(cfg, &installed.runtime)
        .await
        .map_err(|e| {
            let reason = format!("this machine cannot start sandboxes: {e}");
            Refusal {
                status: reason.clone(),
                reason,
            }
        })?;
    READY
        .lock()
        .map_err(|_| "sandbox runtime unavailable".to_owned())?
        .insert(cfg.data_dir.clone(), installed);
    ready(&cfg.data_dir)?;
    Ok(())
}

/// Patch the current report in one statement so a concurrent capacity or
/// reserve update cannot be lost. Use the startup measurement only if the
/// first write failed and there is still no report. Identity stores bytes.
fn store_sandbox_status(local: &LocalHandle, initial: &str, message: &str) -> crate::Result<bool> {
    let conn = local
        .conn
        .lock()
        .map_err(|_| crate::Error::internal("local.db lock poisoned"))?;
    let changed = conn.execute(
        "INSERT INTO identity (key, value)
         VALUES (?1, CAST(json_set(?3, '$.facts.sandboxes', ?2) AS BLOB))
         ON CONFLICT(key) DO UPDATE
         SET value = CAST(json_set(CAST(value AS TEXT), '$.facts.sandboxes', ?2) AS BLOB)
         WHERE json_extract(CAST(value AS TEXT), '$.facts.sandboxes') IS NOT ?2",
        [cluster::keys::FACTS, message, initial],
    )?;
    Ok(changed != 0)
}

/// Measure and report ordinary capacity immediately, then refresh just the
/// sandbox fact as the runtime and default disk become available.
pub(crate) async fn run(
    cfg: Arc<NodeConfig>,
    local: LocalHandle,
    status: StatusSender,
    view: ViewCache,
    mut stop: tokio::sync::watch::Receiver<bool>,
) {
    let facts = facts::measure(&cfg.data_dir, cfg.metadata_url.as_deref()).await;
    let reserve = cluster::effective_reserve(&cfg, &local);
    let initial = match serde_json::to_string(&FactsReport { facts, reserve }) {
        Ok(raw) => raw,
        Err(e) => {
            tracing::warn!("cannot encode this machine's facts: {e}");
            return;
        }
    };
    if let Err(e) = local.put(cluster::keys::FACTS, initial.as_bytes()) {
        tracing::warn!("cannot store this machine's facts: {e}");
    } else {
        status.facts_measured();
    }
    let advertise = |message: &str| match store_sandbox_status(&local, &initial, message) {
        Ok(true) => status.facts_measured(),
        Ok(false) => {}
        Err(e) => tracing::warn!("cannot store this machine's sandbox status: {e}"),
    };
    let update = async {
        let mut last = None;
        loop {
            let Some(url) = view
                .current_confirmed()
                .filter(|(_, confirmed)| *confirmed)
                .and_then(|(v, _)| v.extra.get(SOURCE_KEY)?.as_str().map(str::to_owned))
            else {
                tokio::time::sleep(Duration::from_secs(1)).await;
                continue;
            };
            // Host group lookups can block on a directory service.
            let host = crate::probe::blocking(facts::sandbox_host)
                .await
                .unwrap_or(Err("check the machine log for a failed sandbox host probe"));
            let result = match host {
                Err(why) => {
                    if let Ok(mut map) = READY.lock() {
                        map.remove(&cfg.data_dir);
                    }
                    advertise(why);
                    tokio::time::sleep(Duration::from_secs(15)).await;
                    continue;
                }
                Ok(()) if ready(&cfg.data_dir).is_ok() => Ok(()),
                Ok(()) => {
                    if last.is_none() {
                        advertise("preparing the sandbox runtime and default image");
                    }
                    provision(&cfg, &url).await
                }
            };
            match result {
                Ok(()) => {
                    last = None;
                    advertise("ready");
                }
                Err(Refusal { reason, status }) => {
                    if last.as_ref() != Some(&reason) {
                        tracing::warn!(%reason, "sandbox installation failed, will retry");
                        last = Some(reason);
                    }
                    advertise(&status);
                }
            }
            tokio::time::sleep(Duration::from_secs(15)).await;
        }
    };
    tokio::select! {
        _ = stop.changed() => {}
        _ = update => {}
    }
    if let Ok(mut map) = READY.lock() {
        map.remove(&cfg.data_dir);
    }
}
