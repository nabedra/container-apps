//! A private tmpfs directory per Docker create. Bind individual files so the image's
//! other files stay visible and no secret bytes enter Docker metadata or image layers.
use super::*;
use std::collections::BTreeSet;
use std::fs::{self, DirBuilder, OpenOptions, Permissions};
use std::io::{ErrorKind, Write};
use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt, PermissionsExt};
use std::path::Path;
use std::sync::Mutex;
use tokio::sync::{RwLock, RwLockReadGuard};

const ROOT: &str = "/dev/shm/nca-workload-files";
const PROBE: &str = "nca.file-probe";
const SNAPSHOT: &str = "nca.files";

#[derive(Default)]
pub(super) struct Snapshots {
    // A list used for garbage collection must not race a Docker create.
    pub(super) gate: RwLock<()>,
    owners: Mutex<BTreeMap<String, String>>,
}

fn root(create: bool) -> Result<Option<&'static Path>> {
    let path = Path::new(ROOT);
    if create
        && let Err(e) = DirBuilder::new().mode(0o700).create(path)
        && e.kind() != ErrorKind::AlreadyExists
    {
        return Err(e.into());
    }
    let meta = match path.symlink_metadata() {
        Err(e) if e.kind() == ErrorKind::NotFound && !create => return Ok(None),
        result => result?,
    };
    // /dev/shm is sticky and world writable. Reject an existing symlink or a
    // directory created by anyone else, including during crash recovery.
    if !meta.is_dir() || meta.uid() != unsafe { libc::geteuid() } || meta.mode() & 0o777 != 0o700 {
        return Err(Error::unavailable("unsafe workload file directory"));
    }
    let mut stat = std::mem::MaybeUninit::<libc::statfs>::uninit();
    let name = std::ffi::CString::new(ROOT).unwrap();
    // SAFETY: the C string outlives statfs, which initializes stat on success.
    if unsafe { libc::statfs(name.as_ptr(), stat.as_mut_ptr()) } != 0
        || unsafe { stat.assume_init() }.f_type != libc::TMPFS_MAGIC
    {
        return Err(Error::unavailable("workload files require tmpfs"));
    }
    Ok(Some(path))
}

fn token(s: &str) -> bool {
    s.len() == 32 && s.bytes().all(|b| b.is_ascii_hexdigit())
}

pub(super) fn is_probe(c: &Value) -> bool {
    c["Labels"][PROBE].as_str().is_some_and(|id| {
        token(id) && c["Names"][0].as_str() == Some(&format!("/nca-file-probe-{id}"))
    })
}

pub(super) struct Pending<'a> {
    _guard: RwLockReadGuard<'a, ()>,
    store: &'a Snapshots,
    token: String,
    dir: Option<PathBuf>,
}

impl Pending<'_> {
    pub(super) fn commit(mut self, id: &ContainerId) {
        self.store
            .owners
            .lock()
            .unwrap()
            .insert(id.0.clone(), self.token.clone());
        self.dir = None;
    }
}

impl Drop for Pending<'_> {
    fn drop(&mut self) {
        if let Some(dir) = self.dir.take() {
            // Failed create or cancellation. The next sweep retries failed cleanup.
            let _ = fs::remove_dir_all(dir);
        }
    }
}

impl Snapshots {
    pub(super) fn release(&self, id: &str) -> Result<()> {
        if let Some(key) = self.owners.lock().unwrap().remove(id)
            && let Some(base) = root(false)?
            && let Err(e) = fs::remove_dir_all(base.join(key))
            && e.kind() != ErrorKind::NotFound
        {
            return Err(e.into());
        }
        Ok(())
    }
}

impl Docker {
    pub(super) async fn prepare_files<'a>(
        &'a self,
        spec: &ContainerSpec,
        body: &mut Value,
    ) -> Result<Option<Pending<'a>>> {
        if spec.files.is_empty() {
            return Ok(None);
        }
        let guard = self.files.gate.read().await;
        let key = uuid::Uuid::new_v4().simple().to_string();
        let base = root(true)?.ok_or_else(|| Error::unavailable("missing tmpfs"))?;
        // Check an unstarted, mount-free copy of the exact image before staging
        // anything. Checking the workload itself would see the mounts over the links.
        let probe = self
            .call_json(
                "POST",
                &format!("/containers/create?name=nca-file-probe-{key}"),
                Some(json!({
                    "Image": spec.image.0,
                    "Entrypoint": ["/"],
                    "Labels": { (PROBE): key },
                    // Never started, so it logs nothing and runs nothing; the same settings as
                    // every other container keep its create independent of the host's defaults.
                    "HostConfig": {
                        "NetworkMode": "none",
                        "LogConfig": log_config(),
                        "PidsLimit": PIDS_LIMIT
                    }
                })),
            )
            .await?;
        let id = check_name(probe["Id"].as_str().unwrap_or_default())?;
        let checked = self.check_destinations(id, spec).await;
        self.remove(&ContainerId(id.into())).await?;
        checked?;

        let dir = base.join(&key);
        DirBuilder::new().mode(0o700).create(&dir)?;
        let pending = Pending {
            _guard: guard,
            store: &self.files,
            token: key.clone(),
            dir: Some(dir.clone()),
        };
        let mut mounts = Vec::new();
        for (i, (path, file)) in spec.files.iter().enumerate() {
            let source = dir.join(i.to_string());
            let mut out = OpenOptions::new()
                .write(true)
                .create_new(true)
                .mode(0o600)
                .open(&source)?;
            out.write_all(file.0.as_bytes())?;
            // The private parent blocks host users. Inside the container the image's
            // configured user can read its bind without an entrypoint or UID changes.
            out.set_permissions(Permissions::from_mode(0o444))?;
            mounts.push(json!({"Type":"bind","Source":source,"Target":path,"ReadOnly":true}));
        }
        body["HostConfig"]["Mounts"] = Value::Array(mounts);
        body["Labels"][SNAPSHOT] = json!(key);
        Ok(Some(pending))
    }

    async fn check_destinations(&self, id: &str, spec: &ContainerSpec) -> Result<()> {
        let info = self
            .call_json("GET", &format!("/containers/{id}/json"), None)
            .await?;
        let mut checked = BTreeSet::new();
        for target in spec.files.keys() {
            let bad = || Error::invalid(format!("unsafe workload file destination {target:?}"));
            let path = Path::new(target);
            if info["Config"]["Volumes"]
                .as_object()
                .is_some_and(|volumes| {
                    volumes
                        .keys()
                        .any(|v| path.starts_with(v) || Path::new(v).starts_with(path))
                })
            {
                return Err(bad());
            }
            // Docker's archive HEAD performs lstat on the final component only.
            // Walk from the root to prevent an ancestor from being resolved first.
            for part in path
                .ancestors()
                .collect::<Vec<_>>()
                .into_iter()
                .rev()
                .skip(1)
            {
                if !checked.insert(part) {
                    continue;
                }
                let url = format!(
                    "/containers/{id}/archive?path={}",
                    encode(&part.to_string_lossy())
                );
                let response =
                    tokio::time::timeout(CALL_TIMEOUT, self.send("HEAD", &url, None, &[]))
                        .await
                        .map_err(|_| Error::unavailable("file destination check timed out"))??;
                if response.status() == StatusCode::NOT_FOUND {
                    break;
                }
                if !response.status().is_success() {
                    return Err(bad());
                }
                let stat: Value = response
                    .headers()
                    .get("X-Docker-Container-Path-Stat")
                    .and_then(|v| {
                        base64::engine::general_purpose::STANDARD
                            .decode(v.as_bytes())
                            .ok()
                    })
                    .and_then(|bytes| serde_json::from_slice(&bytes).ok())
                    .ok_or_else(bad)?;
                let mode = stat["mode"].as_u64().ok_or_else(bad)?;
                // Go os.FileMode: ModeDir, ModeSymlink, device, pipe, socket,
                // char device and irregular. Ordinary files have no type bits.
                const DIR: u64 = 1 << 31;
                const TYPE: u64 = DIR | (0xf << 24) | (1 << 21) | (1 << 19);
                let expected = if part == path { 0 } else { DIR };
                if mode & TYPE != expected
                    || stat["linkTarget"].as_str().is_some_and(|s| !s.is_empty())
                {
                    return Err(bad());
                }
            }
        }
        Ok(())
    }

    /// Rediscover owners after daemon restart and reap interrupted creates, including
    /// probes. Only generated names beneath our verified private directory are removed.
    pub(super) async fn sweep_files(&self, containers: &[Value]) -> Result<()> {
        let mut owners = BTreeMap::new();
        for c in containers {
            let Some(id) = c["Id"].as_str() else { continue };
            if is_probe(c) {
                self.remove(&ContainerId(id.into())).await?;
            } else if let Some(key) = c["Labels"][SNAPSHOT].as_str().filter(|s| token(s))
                && c["Mounts"].as_array().is_some_and(|mounts| {
                    mounts
                        .iter()
                        .any(|m| m["Source"].as_str() == Some(&format!("{ROOT}/{key}/0")))
                })
            {
                owners.insert(id.to_owned(), key.to_owned());
            }
        }
        let live: BTreeSet<_> = owners.values().cloned().collect();
        *self.files.owners.lock().unwrap() = owners;
        if let Some(base) = root(false)? {
            for item in fs::read_dir(base)? {
                let item = item?;
                let key = item.file_name().to_string_lossy().into_owned();
                if token(&key) && !live.contains(&key) && item.file_type()?.is_dir() {
                    fs::remove_dir_all(item.path())?;
                }
            }
        }
        Ok(())
    }
}
