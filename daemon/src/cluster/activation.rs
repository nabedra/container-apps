//! Automatic promotion is pulled over the worker's existing mutually
//! authenticated voter channel. A notice contains no credential and is never
//! authority. Each delivery consumes a committed generation before signing.
use super::{ControlPlaneJoinKeys, keys};
use crate::auth;
use crate::leader::LeaderContext;
use crate::machine::MachineContext;
use crate::state::StateReader;
use crate::types::*;
use crate::{Error, Result};
use rusqlite::params;
use serde::{Deserialize, Serialize};
use std::collections::BTreeSet;
use uuid::Uuid;

pub(crate) const PATH: &str = "/peer/v1/controller-activation";

pub(crate) fn pending_promotions(state: &StateReader) -> Result<BTreeSet<MachineId>> {
    state.pending_promotions()
}

pub(crate) fn check_promotion(state: &StateReader, id: MachineId) -> Result<()> {
    state.check_promotion(id, 1)
}

pub(crate) async fn promote(ctx: &LeaderContext, id: MachineId) -> Result<()> {
    // Reserve room for the incoming snapshot alongside the live state, and
    // the leader's current log. The worker also measures actual free space.
    let bytes = |path| std::fs::metadata(path).map(|m| m.len());
    let disk_bytes = bytes(ctx.cfg.state_db())?
        .saturating_mul(2)
        .saturating_add(bytes(ctx.cfg.raft_db())?)
        .max(1);
    ctx.state.check_promotion(id, disk_bytes)?;
    let m = ctx.state.machine(id)?.ok_or_else(denied)?;
    let (recipient_key, false) = ctx.state.machine_identity(id)?.ok_or_else(denied)? else {
        return Err(denied());
    };
    ctx.propose(Command::ReserveController {
        id,
        install_id: m.install_id,
        recipient_key,
        membership_idx: ctx.raft.membership_index(),
        disk_bytes,
    })
    .await??;
    tracing::info!(machine = %id, "reserved automatic controller");
    Ok(())
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Request {
    installation: Uuid,
    generation: LogIndex,
    csr: String,
}

#[derive(Serialize, Deserialize)]
pub(crate) struct Delivery {
    installation: Uuid,
    generation: LogIndex,
    certificate: String,
    keys: ControlPlaneJoinKeys,
}

fn denied() -> Error {
    Error::forbidden("controller activation does not match the authorized machine")
}

pub(crate) async fn deliver(
    cluster: &crate::NodeCluster,
    state: &StateReader,
    id: MachineId,
    recipient_key: String,
    req: Request,
) -> Result<Delivery> {
    let raft = cluster
        .raft
        .as_ref()
        .filter(|r| r.membership().voters.contains(&r.me()))
        .ok_or_else(denied)?;
    // Refuse unknown or stale claims without filling the log. The committed
    // transaction rechecks the same binding and role against concurrent changes.
    if state
        .promotion_notice(id)?
        .is_none_or(|(g, _)| g != req.generation)
        || state
            .machine(id)?
            .is_none_or(|m| m.install_id != req.installation)
        || auth::csr_key_id(&req.csr)? != recipient_key
    {
        return Err(denied());
    }
    state.read(crate::state::tokens::require_automatic)?;
    raft.propose(
        Command::ClaimController {
            id,
            install_id: req.installation,
            recipient_key: recipient_key.clone(),
            generation: req.generation,
        },
        None,
    )
    .await??;
    raft.read_barrier().await?;
    let m = state.verify_delivery(id, req.installation, &recipient_key, req.generation)?;
    let mut sans = m.info.addresses;
    let ip = m.info.advertise.ip();
    if !sans.contains(&ip) {
        sans.push(ip);
    }
    let keys = &cluster.identity.keys;
    Ok(Delivery {
        installation: req.installation,
        generation: req.generation,
        certificate: keys.ca.issue_csr(id, &sans, true, &req.csr)?,
        keys: ControlPlaneJoinKeys {
            ca_key_pem: keys.ca.key_pem.clone(),
            worker_ca_key_pem: keys.worker_ca.key_pem.clone(),
            data_key: auth::b64(&keys.vault_key()?.0),
            admin_sans: state.admin_sans()?,
        },
    })
}

pub(crate) async fn activate(
    ctx: &MachineContext,
    client: &crate::api::client::Client,
    (generation, disk_bytes): (LogIndex, u64),
) -> Result<()> {
    let mut identity = super::load_identity(&ctx.local)?.ok_or_else(denied)?;
    if identity.control_plane() || identity.machine != ctx.me || *ctx.gone.borrow() {
        return Err(denied());
    }
    if super::filesystem_free(&ctx.cfg.data_dir)? < disk_bytes {
        return Err(Error::conflict(
            "insufficient free disk for controller state",
        ));
    }
    let request = Request {
        installation: identity.install_id,
        generation,
        csr: auth::machine_csr(&identity.cert.key_pem)?,
    };
    let body = serde_json::to_value(&request)?;
    let reply: Delivery = client.request("POST", PATH, Some(&body), &[]).await?;
    if reply.installation != identity.install_id || reply.generation != generation {
        return Err(denied());
    }
    let original = identity.cert.cert_pem;
    identity.cert.cert_pem = reply.certificate;
    identity.keys.ca.key_pem = reply.keys.ca_key_pem;
    identity.keys.worker_ca.key_pem = reply.keys.worker_ca_key_pem;
    identity.keys.data_key = Some(auth::DataKey(auth::key32_from_b64(&reply.keys.data_key)?));
    identity.admin_sans =
        super::machine_admin_sans(&ctx.cfg, &reply.keys.admin_sans, &identity.admin_sans)?;
    // Reject malformed certificates before committing anything. The private
    // machine key and every local address are retained throughout activation.
    auth::signed::control_key(&identity.keys.ca, &identity.cert.cert_pem)?;
    auth::signed::Signer::new(&identity.cert)?;
    auth::PeerTls::new(&identity)?;
    if *ctx.gone.borrow() {
        return Err(denied());
    }
    let mut conn = ctx
        .local
        .conn
        .lock()
        .map_err(|_| Error::internal("local.db lock poisoned"))?;
    let tx = conn.transaction()?;
    // The certificate and all three keys become visible in one durable step.
    // A crash before it keeps the worker able to retry, one after it starts
    // the controller with the same machine key and cached view.
    if tx.execute(
        "UPDATE identity SET value=?1 WHERE key=?2 AND value=?3
          AND NOT EXISTS(SELECT 1 FROM identity WHERE key IN (?4,?5))",
        params![
            identity.cert.cert_pem.as_bytes(),
            keys::CERT,
            original.as_bytes(),
            keys::LEFT,
            keys::DATA_KEY
        ],
    )? != 1
    {
        return Err(denied());
    }
    let admin = serde_json::to_vec(&identity.admin_sans)?;
    for (name, value) in [
        (keys::CA_KEY, identity.keys.ca.key_pem.as_bytes()),
        (
            keys::WORKER_CA_KEY,
            identity.keys.worker_ca.key_pem.as_bytes(),
        ),
        (keys::DATA_KEY, reply.keys.data_key.as_bytes()),
        (keys::ADMIN_SANS, admin.as_slice()),
    ] {
        tx.execute(
            "INSERT OR REPLACE INTO identity(key,value) VALUES(?1,?2)",
            params![name, value],
        )?;
    }
    tx.commit()?;
    ctx.lifecycle.send_if_modified(|phase| {
        if *phase == crate::Lifecycle::Running {
            *phase = crate::Lifecycle::Enrolled;
            true
        } else {
            false
        }
    });
    Ok(())
}
