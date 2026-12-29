//! A manifest is selected by committed identity, never by a worker-supplied path.
//! Each entry contains a random 256-bit capability for one immutable block.
//! Only a reader of the encrypted manifest can present it for a fresh GET.
//! The bucket sees neither the capabilities nor the plaintext block digests.
use super::super::{config, snapshot_by_id};
use super::{Target, current, derive};
use crate::{Error, Result, auth::DataKey, ecr, state::StateReader, types::*};
use serde::{Deserialize, Serialize};

pub(crate) const BATCH: usize = 16;
pub(crate) type Capability = [u8; 32];

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Request {
    pub target: Target,
    pub action: Action,
}

#[derive(Serialize, Deserialize)]
#[serde(tag = "action", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum Action {
    ReadManifest,
    WriteManifest,
    ReadBlocks { blocks: Vec<Capability> },
    WriteBlocks { count: usize },
}

#[derive(Serialize, Deserialize)]
pub(crate) struct Reply {
    pub bucket: String,
    pub at: Millis,
    pub generation: Option<String>,
    pub objects: Vec<Object>,
}

// No Debug or disk cache. Even a failed S3 request must never log its URL.
#[derive(Serialize, Deserialize)]
pub(crate) struct Object {
    pub url: String,
    pub key: [u8; 32],
    pub capability: Option<Capability>,
}

pub(crate) struct Signer<'a> {
    pub cluster: uuid::Uuid,
    pub vault: &'a DataKey,
    pub region: &'a str,
    pub keys: &'a ecr::AwsKeys,
}

impl Signer<'_> {
    fn object(
        &self,
        bucket: &str,
        suffix: &str,
        put: bool,
        capability: Option<Capability>,
    ) -> Result<Object> {
        let path = format!("/{bucket}/nca-sandboxes/v1/{}/{suffix}", self.cluster);
        Ok(Object {
            url: ecr::s3_url(self.keys, self.region, &path, put)?,
            key: derive(self.vault, b"nca/sandbox-object/v1", path.as_bytes()),
            capability,
        })
    }

    fn block(&self, bucket: &str, cap: Capability, put: bool) -> Result<Object> {
        let name = derive(self.vault, b"nca/sandbox-block/v1", &cap);
        self.object(
            bucket,
            &format!("blocks/{}", hex::encode(name)),
            put,
            Some(cap),
        )
    }
}

impl StateReader {
    pub(crate) fn storage_grants(
        &self,
        machine: MachineId,
        key_id: &str,
        request: Request,
        signer: &Signer<'_>,
    ) -> Result<Reply> {
        let denied = || Error::invalid("no current sandbox disk transfer");
        self.read(|c| {
            let s = current(c, machine, key_id, &request.target)?.ok_or_else(denied)?;
            let bucket = config(c)?.store.ok_or_else(denied)?.bucket;
            let source = if s.state == SandboxState::Starting {
                if let Some(id) = &s.snapshot_id {
                    let saved = snapshot_by_id(c, id)?
                        .filter(|r| r.stored)
                        .ok_or_else(denied)?;
                    (saved.id, saved.generation)
                } else if s.restore {
                    (s.id.clone(), s.generation.clone())
                } else {
                    return Err(denied());
                }
            } else {
                (s.id.clone(), s.generation.clone())
            };
            let saving = match &s.task {
                Some(SandboxTask::Save { id, .. }) => Some(id),
                _ => None,
            };
            let write = s.state == SandboxState::Asleep && s.copied_at.is_none()
                || s.state == SandboxState::Running && (s.task.is_none() || saving.is_some());
            let mut reply = Reply {
                bucket,
                at: now_ms(),
                generation: None,
                objects: Vec::new(),
            };
            let bucket = &reply.bucket;
            match request.action {
                Action::ReadManifest if write || s.state == SandboxState::Starting => {
                    let (id, generation) = source;
                    if let Some(generation) = generation {
                        let suffix = format!("manifests/{id}/{generation}");
                        reply
                            .objects
                            .push(signer.object(bucket, &suffix, false, None)?);
                        reply.generation = Some(generation);
                    } else if !write {
                        return Err(denied());
                    }
                }
                Action::WriteManifest if write => {
                    let generation = uuid::Uuid::new_v4().simple().to_string();
                    let id = saving.unwrap_or(&s.id);
                    let suffix = format!("manifests/{id}/{generation}");
                    reply
                        .objects
                        .push(signer.object(bucket, &suffix, true, None)?);
                    // A role that can write but cannot recover a disk must
                    // never let the worker release the only usable copy.
                    reply
                        .objects
                        .push(signer.object(bucket, &suffix, false, None)?);
                    reply.generation = Some(generation);
                }
                Action::WriteBlocks { count } if write && (1..=BATCH).contains(&count) => {
                    for _ in 0..count {
                        reply.objects.push(signer.block(
                            bucket,
                            crate::auth::random_bytes(),
                            true,
                        )?);
                    }
                }
                Action::ReadBlocks { blocks }
                    if s.state == SandboxState::Starting
                        && source.1.is_some()
                        && (1..=BATCH).contains(&blocks.len()) =>
                {
                    for cap in blocks {
                        reply.objects.push(signer.block(bucket, cap, false)?);
                    }
                }
                _ => return Err(denied()),
            }
            Ok(reply)
        })
    }
}
