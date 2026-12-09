//! Owner: C. Tag-to-digest resolution on the leader (G22: one digest per generation).
//!
//! The scheduler fixes a generation's digest the first time it places an instance of that
//! generation and reuses it for every later instance (from the committed allocations).
//! [`RuntimeResolver`] resolves a tag by pulling the image through the leader's own
//! container runtime, with the credentials of the matching `Registry` resource; a
//! reference already pinned with `@sha256:` is used as is.

use crate::Result;
use crate::types::*;
use async_trait::async_trait;
use std::sync::Arc;

/// Resolves an image reference to its content digest.
#[async_trait]
pub trait DigestResolver: Send + Sync {
    /// `app` is the pod's app (for logs); `image` as written in the pod spec.
    async fn resolve(&self, app: &str, image: &str) -> Result<ImageDigest>;
}

/// The digest of a reference pinned as `repo@sha256:<64 hex>`.
pub fn pinned_digest(image: &str) -> Option<ImageDigest> {
    let (_, d) = image.rsplit_once('@')?;
    let hex = d.strip_prefix("sha256:")?;
    (hex.len() == 64 && hex.bytes().all(|b| b.is_ascii_hexdigit()))
        .then(|| ImageDigest(d.to_ascii_lowercase()))
}

/// (1.1.0) The digest-pinned form of `image`: `repo@sha256:..` (tag dropped). The scheduler
/// sees `@sha256:` in a materialized pod's image and uses it as is (pin passthrough: no pull
/// on the leader, no second resolution).
pub fn pinned_reference(image: &str, digest: &ImageDigest) -> String {
    format!("{}@{}", crate::docker::repository(image), digest.0)
}

/// (1.1.0, v2.md §8) Pins one image on the API node: the reference that runs and the
/// architectures the image supports. A reference that already carries `@sha256:` keeps its
/// digest; its platforms are looked up when the registry answers and left unknown (empty)
/// when it does not, so a digest-pinned deploy never needs the registry.
pub async fn pin_image(
    rt: &dyn crate::ContainerRuntime,
    auth: Option<&RegistryAuth>,
    image: &str,
) -> Result<StoredPin> {
    let reference = ImageRef(image.to_string());
    if let Some(digest) = pinned_digest(image) {
        let platforms = match rt.inspect_image(&reference, auth).await {
            Ok(found) if found.digest.0.eq_ignore_ascii_case(&digest.0) => found.platforms,
            _ => Vec::new(),
        };
        return Ok(StoredPin {
            reference: pinned_reference(image, &digest),
            platforms,
        });
    }
    let found = rt.inspect_image(&reference, auth).await?;
    if pinned_digest(&format!("x@{}", found.digest.0)).is_none() {
        return Err(crate::Error::unavailable(
            "the registry answered without a sha256 manifest digest",
        ));
    }
    Ok(StoredPin {
        reference: pinned_reference(image, &found.digest),
        platforms: found.platforms,
    })
}

/// The registry host of an image reference (`docker.io` when none is named).
pub(crate) fn image_host(image: &str) -> &str {
    match image.split_once('/') {
        Some((first, _)) if first.contains('.') || first.contains(':') || first == "localhost" => {
            first
        }
        _ => "docker.io",
    }
}

/// The host of a `Registry.url` (`https://reg.io/path` -> `reg.io`).
fn url_host(url: &str) -> &str {
    let rest = url
        .strip_prefix("https://")
        .or_else(|| url.strip_prefix("http://"))
        .unwrap_or(url);
    rest.split('/').next().unwrap_or(rest)
}

fn same_registry(a: &str, b: &str) -> bool {
    const HUB: [&str; 3] = ["docker.io", "index.docker.io", "registry-1.docker.io"];
    a.eq_ignore_ascii_case(b) || (HUB.contains(&a) && HUB.contains(&b))
}

/// Whether pulling `image` uses the registry at `registry_url` (as [`RuntimeResolver`] picks it).
pub(crate) fn image_uses_registry(image: &str, registry_url: &str) -> bool {
    same_registry(url_host(registry_url), image_host(image))
}

/// Pulls through the leader's runtime (Docker in the product, the fake in tests).
pub struct RuntimeResolver {
    pub rt: Arc<dyn crate::ContainerRuntime>,
    pub state: crate::state::StateReader,
    /// Opens registry passwords (`Secret` values are sealed with the data key).
    pub data_key: crate::auth::DataKey,
}

impl RuntimeResolver {
    pub(crate) fn auth_for(&self, image: &str) -> Result<Option<RegistryAuth>> {
        let host = image_host(image);
        let mut page = PageRequest {
            limit: Some(1_000),
            page_token: None,
        };
        loop {
            let rows = self.state.resources(Kind::Registry, None, &page)?;
            for row in &rows.items {
                let Ok(reg) = serde_json::from_value::<Registry>(row.spec.clone()) else {
                    continue;
                };
                if !same_registry(url_host(&reg.url), host) {
                    continue;
                }
                let Some(creds) = reg.auth else {
                    return Ok(None);
                };
                let secret = self.state.secret(&creds.password.secret)?.ok_or_else(|| {
                    crate::Error::not_found(format!(
                        "secret {:?} of registry {:?}",
                        creds.password.secret, reg.name
                    ))
                })?;
                let password = String::from_utf8(self.data_key.open(&secret.ciphertext)?)
                    .map_err(|_| crate::Error::invalid("registry password is not UTF-8"))?;
                return Ok(Some(RegistryAuth {
                    server: host.to_string(),
                    username: creds.username,
                    password,
                }));
            }
            match rows.next_page_token {
                Some(t) => page.page_token = Some(t),
                None => return Ok(None),
            }
        }
    }
}

#[async_trait]
impl DigestResolver for RuntimeResolver {
    async fn resolve(&self, _app: &str, image: &str) -> Result<ImageDigest> {
        if let Some(d) = pinned_digest(image) {
            return Ok(d);
        }
        let auth = self.auth_for(image)?;
        self.rt
            .pull(&ImageRef(image.to_string()), auth.as_ref())
            .await
    }
}
