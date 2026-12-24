//! Owner: C. Image references and their digests (G22: one digest per generation).
//!
//! The API node pins the tags of a deploy before it commits it ([`pin_image`]), so a
//! generation's image names its digest and the leader never asks a registry.
//! [`RuntimeResolver`] opens the credentials an image declares (`image.credentials`).

use crate::Result;
use crate::types::*;
use std::sync::Arc;

/// The digest of a reference pinned as `repo@sha256:<64 hex>`.
pub fn pinned_digest(image: &str) -> Option<ImageDigest> {
    let (_, d) = image.rsplit_once('@')?;
    let hex = d.strip_prefix("sha256:")?;
    (hex.len() == 64 && hex.bytes().all(|b| b.is_ascii_hexdigit()))
        .then(|| ImageDigest(d.to_ascii_lowercase()))
}

/// (1.1.0) The digest-pinned form of `image`: `repo@sha256:..` (tag dropped). The scheduler
/// takes the digest from a materialized pod's image.
pub fn pinned_reference(image: &str, digest: &ImageDigest) -> String {
    format!("{}@{}", crate::docker::repository(image), digest.0)
}

/// (1.1.0) Pins one image on the API node: the reference that runs and the
/// architectures the image supports. A reference that already carries `@sha256:` keeps its
/// digest; its platforms are looked up when the registry answers and left unknown when it
/// does not, so a digest-pinned deploy never needs the registry. The platform of an image whose
/// registry answer names no Linux platform is looked for by [`unnamed_platforms`].
pub async fn pin_image(
    rt: &dyn crate::ContainerRuntime,
    state: &crate::state::StateReader,
    auth: Option<&RegistryAuth>,
    image: &str,
) -> Result<StoredPin> {
    let reference = ImageRef(image.to_string());
    let (digest, named) = match pinned_digest(image) {
        Some(digest) => match rt.inspect_image(&reference, auth).await {
            Ok(found) if found.digest.0.eq_ignore_ascii_case(&digest.0) => {
                (digest, Some(found.platforms))
            }
            _ => (digest, None),
        },
        None => {
            let found = rt.inspect_image(&reference, auth).await?;
            if pinned_digest(&format!("x@{}", found.digest.0)).is_none() {
                return Err(crate::Error::unavailable(
                    "the registry answered without a sha256 manifest digest",
                ));
            }
            (found.digest, Some(found.platforms))
        }
    };
    let pinned = pinned_reference(image, &digest);
    let platforms = match named {
        Some(named) if named.is_empty() => {
            unnamed_platforms(rt, state, auth, &pinned, &digest).await?
        }
        named => named,
    };
    Ok(StoredPin {
        reference: pinned,
        platforms,
    })
}

/// The architectures of the image `pinned`, of which Docker named none (a single OCI image
/// manifest). What the cluster or this machine's image store knows of the digest comes first,
/// and only for an image new to both does the deploy wait for its registry.
async fn unnamed_platforms(
    rt: &dyn crate::ContainerRuntime,
    state: &crate::state::StateReader,
    auth: Option<&RegistryAuth>,
    pinned: &str,
    digest: &ImageDigest,
) -> Result<Option<Vec<String>>> {
    // What a machine read from the image counts wherever a pin names no platform.
    if state
        .read(|c| crate::state::read::learned_architectures(c, pinned))?
        .is_some()
    {
        return Ok(None);
    }
    if let Some(known) = state.read(|c| crate::state::read::pinned_platforms(c, digest))? {
        return Ok(Some(known));
    }
    let image = ImageRef(pinned.to_string());
    if let Ok(Some(platform)) = rt.image_platform(&image).await {
        return Ok(platform
            .strip_prefix("linux/")
            .map(|architecture| vec![architecture.to_string()]));
    }
    Ok(rt
        .manifest_architecture(&image, digest, auth)
        .await
        .map(|architecture| vec![architecture]))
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

/// A machine's runtime with the logins to pull through it.
pub struct RuntimeResolver {
    pub rt: Arc<dyn crate::ContainerRuntime>,
    pub state: crate::state::StateReader,
    /// Opens credential secrets (`Secret` values are sealed with the data key).
    pub data_key: crate::auth::DataKey,
    /// Amazon ECR tokens for `aws_iam` credentials.
    pub ecr: Arc<crate::ecr::EcrTokens>,
}

impl RuntimeResolver {
    /// The pull login for `image` from its declared credentials: none pulls anonymously,
    /// `login` opens the password secret's current value, `aws_iam` asks ECR (with the keys
    /// from secrets, else with this machine's instance role).
    pub(crate) async fn auth_for(
        &self,
        image: &str,
        credentials: Option<&crate::contract::wire::ImageCredentials>,
    ) -> Result<Option<RegistryAuth>> {
        use crate::contract::wire::ImageCredentials;
        let host = image_host(image);
        match credentials {
            None => Ok(None),
            Some(ImageCredentials::Login { username, password }) => Ok(Some(RegistryAuth {
                server: host.to_string(),
                username: username.clone(),
                password: self.open(&password.secret)?,
            })),
            Some(ImageCredentials::AwsIam {
                access_key: Some(id),
                secret_key: Some(secret),
                region,
            }) => {
                let keys = crate::ecr::AwsKeys {
                    id: id.clone(),
                    secret: self.open(&secret.secret)?,
                    token: None,
                };
                Ok(Some(
                    self.ecr.with_keys(host, &keys, region.as_deref()).await?,
                ))
            }
            Some(ImageCredentials::AwsIam { region, .. }) => {
                Ok(Some(self.ecr.with_role(host, region.as_deref()).await?))
            }
        }
    }

    /// The current value of secret `name`.
    fn open(&self, name: &str) -> Result<String> {
        let secret = self.state.secret(name)?.ok_or_else(|| {
            crate::Error::unavailable(format!(
                "secret {name:?} of the image credentials is missing"
            ))
        })?;
        String::from_utf8(self.data_key.open(&secret.ciphertext)?).map_err(|_| {
            crate::Error::invalid(format!(
                "secret {name:?} of the image credentials is not UTF-8"
            ))
        })
    }
}
