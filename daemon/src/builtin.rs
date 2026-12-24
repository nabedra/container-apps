//! (1.2.6) The images `nca` names by a word: `"image": {"builtin": "aws"}` of an infrastructure
//! job is the image of the AWS helpers that was built with this `nca`.
//!
//! A declaration stores the word as [`stored`] and the digest as its pin, like the digest of any
//! other image. `apply` only ever reads that pin: two versions of `nca` know two digests, and
//! a log entry must do the same on both.
//!
//! After an update the leader ([`BuiltinImageTask`]) moves the pin to the image of the new
//! version. The controllers pull that image first (`StateReader::handler_images`), so a job never
//! waits for a pull, and never gets an image that cannot be had.

use crate::leader::{LeaderContext, LeaderTask};
use crate::types::{Command, ImageRef, MachineRecord, StoredPin};
use crate::{Error, Result};
use std::time::Duration;

/// What a stored `pod_spec.image` starts with when it is a word. No reference to a registry
/// can: a scheme is not part of one.
const SCHEME: &str = "builtin://";

/// `ghcr.io/nabedra/nca-aws@sha256:...`, given to the build by the release workflow.
const AWS: Option<&str> = option_env!("NCA_AWS_IMAGE");

// A tag could name another image tomorrow, on some machines only.
const _: () = assert!(
    match AWS {
        Some(image) => image.is_empty() || pinned(image.as_bytes()),
        None => true,
    },
    "NCA_AWS_IMAGE must be an image with its digest: repository@sha256:<64 hex>"
);

const NAMES: [&str; 1] = ["aws"];

const fn pinned(image: &[u8]) -> bool {
    const MARK: &[u8] = b"@sha256:";
    if image.len() <= MARK.len() + 64 {
        return false;
    }
    let start = image.len() - 64 - MARK.len();
    let mut i = 0;
    while i < MARK.len() {
        if image[start + i] != MARK[i] {
            return false;
        }
        i += 1;
    }
    let mut i = image.len() - 64;
    while i < image.len() {
        if !matches!(image[i], b'0'..=b'9' | b'a'..=b'f') {
            return false;
        }
        i += 1;
    }
    true
}

/// The stored form of the word `name`; `None` for a word no `nca` knows.
pub(crate) fn stored(name: &str) -> Option<String> {
    NAMES.contains(&name).then(|| format!("{SCHEME}{name}"))
}

/// The word of a stored `pod_spec.image`; `None` for a reference to a registry.
pub(crate) fn word(image: &str) -> Option<&str> {
    image.strip_prefix(SCHEME)
}

/// The image this build has for `name`.
pub(crate) fn image(name: &str) -> Option<&'static str> {
    match name {
        "aws" => AWS.filter(|image| !image.is_empty()),
        _ => None,
    }
}

/// The pin of `name` in a deployment made now, on a build that has the image.
pub(crate) fn pin(name: &str) -> Result<StoredPin> {
    let image = image(name).ok_or_else(|| {
        Error::invalid_at(
            "image",
            format!(
                "this build of nca has no {} image; pass image=",
                label(name)
            ),
        )
    })?;
    Ok(StoredPin {
        reference: image.to_string(),
        platforms: None,
    })
}

/// Every built-in image of this build: its stored form, and the image.
pub(crate) fn images() -> impl Iterator<Item = (String, &'static str)> {
    NAMES
        .into_iter()
        .filter_map(|name| Some((stored(name)?, image(name)?)))
}

/// Whether a controller has `image`: `POST /peer/v1/image-present`.
#[derive(serde::Serialize, serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ImagePresent {
    pub image: ImageRef,
}

/// Moves the jobs with a built-in image to the image of this version.
pub struct BuiltinImageTask;

#[async_trait::async_trait]
impl LeaderTask for BuiltinImageTask {
    fn name(&self) -> &'static str {
        "built-in images"
    }

    fn interval(&self, _cfg: &crate::NodeConfig) -> Duration {
        Duration::from_secs(5)
    }

    async fn tick(&mut self, ctx: &LeaderContext) -> Result<()> {
        for (image, reference) in images() {
            let behind = ctx
                .state
                .read(|c| crate::state::decl_cron::has_builtin(c, &image, Some(reference)))?;
            // While two versions run, each has its own image and either may lead.
            if !behind || !ctx.state.settled()? || !pulled(ctx, reference).await? {
                continue;
            }
            ctx.propose(Command::MoveBuiltinImage {
                image: image.clone(),
                reference: reference.to_string(),
            })
            .await??;
            tracing::info!(%image, reference, "the built-in image of this version is in use");
        }
        Ok(())
    }
}

/// Whether every reachable controller has `reference`. One that doesn't has logged why, and
/// tries again (`machine::reconciler::prepull`).
async fn pulled(ctx: &LeaderContext, reference: &str) -> Result<bool> {
    let (machines, controllers) = ctx.state.update_machines()?;
    let asked: Vec<MachineRecord> = machines
        .into_iter()
        .filter(|m| m.id == ctx.me || (m.reachable && controllers.contains(&m.id)))
        .collect();
    // A failed leader may stay offline. Learners also pull, but cannot count toward quorum.
    let voters = ctx.raft.membership().voters;
    let voting = asked.iter().filter(|m| voters.contains(&m.id)).count();
    if voting <= voters.len() / 2 || !asked.iter().any(|m| m.id == ctx.me) {
        return Ok(false);
    }
    let body = bytes::Bytes::from(serde_json::to_vec(&ImagePresent {
        image: ImageRef(reference.to_string()),
    })?);
    let answers = futures_util::future::join_all(asked.iter().map(|m| {
        crate::acme::machines::ask::<bool>(
            ctx,
            m,
            crate::api::peer::IMAGE_PRESENT_PATH,
            body.clone(),
        )
    }))
    .await;
    Ok(answers.into_iter().all(|a| a.unwrap_or(false)))
}

fn label(name: &str) -> String {
    name.to_uppercase()
}
