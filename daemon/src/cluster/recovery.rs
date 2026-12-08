//! Independently pinned recovery authorization, issued by an active control plane.

use crate::auth::{Ca, fingerprint_der, signed};
use crate::{Error, NodeCluster, Result};
use base64::Engine;
use serde::{Deserialize, Serialize};
use std::io::Read;
use std::path::PathBuf;
use uuid::Uuid;

const DOMAIN: &[u8] = b"nca restore authority v1";
const MAX_RECORD: u64 = 8 * 1024 * 1024;

#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct RestoreAuthorityInput {
    pub file: PathBuf,
    pub sha256: String,
}

#[derive(Serialize, Deserialize)]
pub(super) struct Claim {
    pub cluster: Uuid,
    pub authorization_epoch: u64,
    pub machine_high_water: u64,
    pub overlay_keys: Vec<String>,
    pub recipient_keys: Vec<String>,
    control_ca_fingerprint: String,
    issued_at: i64,
    record_id: Uuid,
}

#[derive(Serialize, Deserialize)]
struct SignedAuthority {
    claim: Claim,
    control_ca_pem: String,
    issuer_pem: String,
    signature: String,
}

/// A separate deployer artifact. The operator provisions its current digest independently
/// on the recovery host; a valid signature alone cannot establish that an old file is current.
pub async fn export_restore_authority(cluster: &NodeCluster) -> Result<serde_json::Value> {
    let state = cluster
        .group_state()
        .ok_or_else(|| Error::unavailable("restore authority requires a control-plane voter"))?;
    let raft = cluster
        .raft
        .as_ref()
        .filter(|raft| raft.membership().voters.contains(&raft.me()))
        .ok_or_else(|| Error::unavailable("restore authority requires a control-plane voter"))?;
    raft.read_barrier().await?;
    let (authorization_epoch, machine_high_water, overlay_keys, recipient_keys) =
        state.recovery_head()?;
    let claim = Claim {
        cluster: cluster.identity.cluster,
        authorization_epoch,
        machine_high_water,
        overlay_keys,
        recipient_keys,
        control_ca_fingerprint: cluster.identity.keys.ca.fingerprint(),
        issued_at: crate::types::now_ms(),
        record_id: Uuid::new_v4(),
    };
    let signature = cluster.signer.sign(DOMAIN, &serde_json::to_vec(&claim)?)?;
    Ok(serde_json::to_value(SignedAuthority {
        claim,
        control_ca_pem: cluster.identity.keys.ca.cert_pem.clone(),
        issuer_pem: cluster.identity.cert.cert_pem.clone(),
        signature: crate::auth::b64(signature.as_ref()),
    })?)
}

pub(super) fn verify(input: &RestoreAuthorityInput) -> Result<Claim> {
    let mut options = std::fs::OpenOptions::new();
    options.read(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK);
    }
    let file = options
        .open(&input.file)
        .map_err(|e| Error::forbidden(format!("cannot read the current restore authority: {e}")))?;
    let meta = file.metadata()?;
    if !meta.is_file() || meta.len() > MAX_RECORD {
        return Err(Error::invalid(
            "restore authority must be a regular file of at most 8 MiB",
        ));
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        if meta.mode() & 0o022 != 0 {
            return Err(Error::forbidden(
                "restore authority is writable by other users",
            ));
        }
    }
    let mut bytes = Vec::new();
    file.take(MAX_RECORD + 1).read_to_end(&mut bytes)?;
    if bytes.len() as u64 > MAX_RECORD
        || !crate::auth::ct_eq(
            fingerprint_der(&bytes).as_bytes(),
            input.sha256.to_ascii_lowercase().as_bytes(),
        )
    {
        return Err(Error::forbidden(
            "restore authority does not match the independently supplied current SHA-256",
        ));
    }
    let authority: SignedAuthority = serde_json::from_slice(&bytes)?;
    let ca = Ca {
        cert_pem: authority.control_ca_pem,
        key_pem: String::new(),
    };
    if ca.fingerprint() != authority.claim.control_ca_fingerprint {
        return Err(Error::forbidden(
            "restore authority names a different control-plane CA",
        ));
    }
    let public = signed::control_key(&ca, &authority.issuer_pem)?;
    let signature = base64::engine::general_purpose::STANDARD
        .decode(authority.signature)
        .map_err(|_| Error::forbidden("invalid restore authority signature"))?;
    signed::verify(
        &public,
        DOMAIN,
        &serde_json::to_vec(&authority.claim)?,
        &signature,
    )?;
    Ok(authority.claim)
}
