//! A setup is reusable only with a fresh controller permit and registry
//! authorization. The cached disk is never attached to a guest for writing.
use super::{BootOptions, Spec, disk, image, invalid, step};
use crate::{
    NodeConfig,
    types::{RegistryAuth, SandboxRecord, SandboxValue},
};
use aws_lc_rs::hmac;
use std::collections::BTreeMap;
use std::fs::File;
use std::io::{self, Result};
use std::path::{Path, PathBuf};

pub(super) struct Preparation {
    pub(super) base: PathBuf,
    pub(super) script: Option<String>,
    pub(super) publish: Option<PathBuf>,
    // Keep concurrent creators behind the first one until its successful,
    // frozen disk has been atomically published or it has failed.
    _lock: Option<File>,
}

pub(super) async fn prepare(
    cfg: &NodeConfig,
    spec: &Spec,
    auth: Option<&RegistryAuth>,
    options: &BootOptions,
    record: &SandboxRecord,
    files: &BTreeMap<String, String>,
    image: &str,
) -> Result<Preparation> {
    let request = &record.spec;
    let script = request
        .setup
        .as_ref()
        .ok_or_else(|| invalid("missing sandbox setup"))?;
    let failed = || step(format!("could not prepare image {image}"));
    let source = image::resolve(cfg, image, auth, spec.image.is_none())
        .await
        .map_err(failed())?;
    // A proxy stand-in does not identify a secret version. Without that
    // binding, keep the setup private to this sandbox.
    let restricted = request.env.values().chain(request.files.values()).any(|v| {
        matches!(
            v,
            SandboxValue::Secret {
                only_for: Some(_),
                ..
            }
        )
    });
    let (publish, lock) = if restricted {
        (None, None)
    } else {
        let id = cache_id(&source, auth, options, record, files)?;
        let root = disk::root(&cfg.data_dir);
        let dir = root.join("setups");
        disk::private(&dir)?;
        let path = dir.join(format!("{id}.ext4"));
        if let Some(hit) = cached(&path, spec.disk_bytes)? {
            return Ok(hit);
        }
        let lock = disk::lock(&root, &format!("setup-{id}")).await?;
        if let Some(hit) = cached(&path, spec.disk_bytes)? {
            drop(lock);
            // A setup may take a long time. Check access again after
            // waiting, against the same immutable digest.
            if spec.image.is_some() {
                image::resolve(cfg, &source.pinned.0, auth, false).await?;
            }
            return Ok(hit);
        }
        (Some(path), Some(lock))
    };
    Ok(Preparation {
        base: image::materialize(cfg, &source, auth)
            .await
            .map_err(failed())?,
        script: Some(script.clone()),
        publish,
        _lock: lock,
    })
}

fn cache_id(
    source: &image::Source,
    auth: Option<&RegistryAuth>,
    options: &BootOptions,
    record: &SandboxRecord,
    files: &BTreeMap<String, String>,
) -> Result<String> {
    let request = &record.spec;
    let seed = options
        .setup_key
        .as_ref()
        .ok_or_else(|| invalid("missing sandbox setup cache key"))?;
    let master = hmac::Key::new(hmac::HMAC_SHA256, &seed.0);
    let derived = hmac::sign(&master, b"nca/sandbox-setup/v1");
    let key = hmac::Key::new(hmac::HMAC_SHA256, derived.as_ref());
    // Bind both references and delivered values, so neither literal values
    // nor a previous version of a secret can stand in for the current grant.
    // HMAC keeps low-entropy inputs out of filenames and offline dictionaries.
    let inputs = serde_json::to_vec(&(
        &source.pinned.0,
        &request.setup,
        &request.labels,
        &record.requires,
        &request.internet,
        &request.env,
        &request.files,
        &options.env,
        files,
        auth.map(|login| &login.username),
    ))?;
    Ok(hex::encode(hmac::sign(&key, &inputs).as_ref()))
}

fn cached(path: &Path, bytes: u64) -> Result<Option<Preparation>> {
    // A larger disk can grow from this copy. Never truncate a guest
    // filesystem to satisfy a smaller request. A successful smaller setup
    // can replace the entry while we hold its lock.
    match path.metadata() {
        Ok(meta) if !meta.is_file() || meta.len() == 0 => {
            Err(invalid("invalid sandbox setup disk"))
        }
        Ok(meta) if meta.len() <= bytes => Ok(Some(Preparation {
            base: path.to_owned(),
            script: None,
            publish: None,
            _lock: None,
        })),
        Ok(_) => Ok(None),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(e) => Err(e),
    }
}
