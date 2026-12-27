//! Quorum-backed worker authorization, shared by peer RPC, the WireGuard feed and SWIM.

use super::MachineContext;
use crate::auth::{Ca, signed};
use crate::types::{Ipv4Net, LogIndex, MachineId, PeerRoute, now_ms};
use crate::{Error, Result};
use base64::Engine;
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::net::{SocketAddr, SocketAddrV4};
use std::sync::{Arc, RwLock};
use std::time::Duration;
use tokio::sync::{Mutex, watch};

pub(crate) const PATH: &str = "/peer/v1/authorization";
const DOMAIN: &[u8] = b"nca worker authorization v1";
const VALID_MS: u64 = 900_000;
const TERM_REFRESH: Duration = Duration::from_secs(1);
const BARRIER_COALESCE: Duration = Duration::from_millis(250);
const SAVE_INTERVAL_MS: u64 = 15_000;
const PROOF_KEY: &str = "worker_authorization_lease";
const ROSTER_KEY: &str = "worker_authorization_roster";

pub(crate) type Roster = BTreeMap<MachineId, MemberGrant>;

#[derive(Clone, Debug, Serialize, Deserialize)]
pub(crate) struct MemberGrant {
    pub key_id: String,
    pub control: bool,
    pub address: SocketAddr,
    pub wireguard_key: Option<String>,
    /// The UDP port of the member's WireGuard endpoint (at `address`'s IP).
    pub wireguard_port: Option<u16>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
pub(crate) struct Request {
    pub boot_id: String,
    pub started_ms: u64,
    pub challenge: uuid::Uuid,
    pub roster_digest: Option<String>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
struct Proof {
    receiver: MachineId,
    receiver_key: String,
    request: Request,
    issued_at: i64,
    valid_ms: u64,
    epoch: u64,
    roster_digest: String,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
struct Receipt {
    proof: Proof,
    signature: String,
    issuer_pem: String,
}

#[derive(Serialize, Deserialize)]
pub(crate) struct Response {
    receipt: Receipt,
    roster: Option<Roster>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) promotion: Option<(LogIndex, u64)>,
}

/// A fresh read barrier is shared by requests arriving in the same short interval, unless a
/// machine joined since. The roster and its digest are computed again only when a committed
/// grant changes.
#[derive(Default)]
pub(crate) struct Issuer {
    cache: Mutex<Option<Snapshot>>,
}

struct Snapshot {
    checked: tokio::time::Instant,
    epoch: u64,
    digest: String,
    roster: Arc<Roster>,
}

fn digest(roster: &Roster) -> Result<String> {
    Ok(crate::auth::fingerprint_der(&serde_json::to_vec(roster)?))
}

impl Issuer {
    pub(crate) async fn issue(
        &self,
        cluster: &crate::NodeCluster,
        state: &crate::state::StateReader,
        receiver: MachineId,
        receiver_key: String,
        request: Request,
    ) -> Result<Response> {
        let raft = cluster
            .raft
            .as_ref()
            .filter(|raft| raft.membership().voters.contains(&raft.me()))
            .ok_or_else(|| Error::unavailable("authorization requires a current voter"))?;
        let (epoch, roster_digest, roster) = {
            let mut slot = self.cache.lock().await;
            let joined = *state.joined_epoch.borrow();
            if slot.as_ref().is_none_or(|snapshot| {
                snapshot.checked.elapsed() >= BARRIER_COALESCE || snapshot.epoch < joined
            }) {
                raft.read_barrier().await?;
                let current = slot.as_ref().map(|snapshot| snapshot.epoch);
                if let Some((epoch, roster)) = state.authorization_roster(current)? {
                    *slot = Some(Snapshot {
                        checked: tokio::time::Instant::now(),
                        epoch,
                        digest: digest(&roster)?,
                        roster: Arc::new(roster),
                    });
                } else if let Some(snapshot) = slot.as_mut() {
                    snapshot.checked = tokio::time::Instant::now();
                }
            }
            let snapshot = slot
                .as_ref()
                .ok_or_else(|| Error::unavailable("no committed authorization roster"))?;
            (
                snapshot.epoch,
                snapshot.digest.clone(),
                snapshot.roster.clone(),
            )
        };
        if !state
            .machine_identity(receiver)?
            .is_some_and(|(key, _)| key == receiver_key)
        {
            return Err(Error::gone("this machine's recipient identity was removed"));
        }
        let changed = request.roster_digest.as_deref() != Some(roster_digest.as_str());
        let proof = Proof {
            receiver,
            receiver_key,
            request,
            issued_at: now_ms(),
            valid_ms: VALID_MS,
            epoch,
            roster_digest,
        };
        let signature = cluster.signer.sign(DOMAIN, &serde_json::to_vec(&proof)?)?;
        Ok(Response {
            receipt: Receipt {
                proof,
                signature: crate::auth::b64(signature.as_ref()),
                issuer_pem: cluster.identity.cert.cert_pem.clone(),
            },
            roster: changed.then(|| (*roster).clone()),
            promotion: None,
        })
    }
}

pub(crate) struct Authorizer {
    me: MachineId,
    key_id: String,
    boot_id: String,
    ca: Ca,
    lease: RwLock<Option<Lease>>,
    changed: watch::Sender<u64>,
}

struct Lease {
    receipt: Receipt,
    roster: Arc<Roster>,
    saved_ms: u64,
}

impl Receipt {
    fn deadline(&self) -> u64 {
        self.proof.request.started_ms.saturating_add(VALID_MS)
    }
}

fn clock_ms() -> Result<u64> {
    let mut time = libc::timespec {
        tv_sec: 0,
        tv_nsec: 0,
    };
    if unsafe { libc::clock_gettime(libc::CLOCK_BOOTTIME, &mut time) } != 0 {
        return Err(std::io::Error::last_os_error().into());
    }
    Ok((time.tv_sec as u64)
        .saturating_mul(1000)
        .saturating_add(time.tv_nsec as u64 / 1_000_000))
}

impl Authorizer {
    pub(crate) fn load(
        identity: &crate::auth::Identity,
        local: &crate::local::LocalHandle,
    ) -> Result<Self> {
        let boot_id = std::fs::read_to_string("/proc/sys/kernel/random/boot_id")?
            .trim()
            .to_owned();
        let mut auth = Self {
            me: identity.machine,
            key_id: identity.cert.key_id()?,
            boot_id,
            ca: identity.keys.ca.clone(),
            lease: RwLock::new(None),
            changed: watch::channel(0).0,
        };
        if let (Some(proof), Some(roster)) = (local.get(PROOF_KEY)?, local.get(ROSTER_KEY)?) {
            let load = || -> Result<Lease> {
                let receipt: Receipt = serde_json::from_slice(&proof)?;
                let roster: Arc<Roster> = Arc::new(serde_json::from_slice(&roster)?);
                auth.verify(&receipt, None)?;
                if digest(&roster)? != receipt.proof.roster_digest {
                    return Err(Error::unauthenticated(
                        "cached authorization roster differs from its receipt",
                    ));
                }
                Ok(Lease {
                    receipt,
                    roster,
                    saved_ms: 0,
                })
            };
            match load() {
                Ok(lease) => auth.lease = RwLock::new(Some(lease)),
                Err(e) => tracing::debug!(error = %e, "worker authorization cache discarded"),
            }
        }
        Ok(auth)
    }

    fn verify(&self, receipt: &Receipt, request: Option<&Request>) -> Result<()> {
        let proof = &receipt.proof;
        let now = clock_ms()?;
        if proof.receiver != self.me
            || proof.receiver_key != self.key_id
            || proof.request.boot_id != self.boot_id
            || proof.valid_ms != VALID_MS
            || proof.request.started_ms > now
            || now >= receipt.deadline()
            || request.is_some_and(|r| {
                r.challenge != proof.request.challenge || r.started_ms != proof.request.started_ms
            })
        {
            return Err(Error::unauthenticated(
                "authorization receipt is expired or does not bind this request",
            ));
        }
        let signature = base64::engine::general_purpose::STANDARD
            .decode(&receipt.signature)
            .map_err(|_| Error::unauthenticated("invalid authorization signature"))?;
        let public = signed::control_key(&self.ca, &receipt.issuer_pem)?;
        signed::verify(&public, DOMAIN, &serde_json::to_vec(proof)?, &signature)
    }

    fn save(
        &self,
        local: &crate::local::LocalHandle,
        response: Response,
        request: &Request,
    ) -> Result<()> {
        self.verify(&response.receipt, Some(request))?;
        let now = clock_ms()?;
        let mut lease = self
            .lease
            .write()
            .map_err(|_| Error::internal("authorization lock poisoned"))?;
        let previous = lease.as_ref();
        let roster = match response.roster {
            Some(roster) => {
                if digest(&roster)? != response.receipt.proof.roster_digest {
                    return Err(Error::unauthenticated(
                        "authorization roster differs from its receipt",
                    ));
                }
                Arc::new(roster)
            }
            None => previous
                .filter(|current| {
                    current.receipt.proof.roster_digest == response.receipt.proof.roster_digest
                })
                .map(|current| current.roster.clone())
                .ok_or_else(|| {
                    Error::unauthenticated("authorization response omitted a changed roster")
                })?,
        };
        if previous.is_some_and(|held| held.receipt.proof.epoch > response.receipt.proof.epoch) {
            return Err(Error::unavailable(
                "authorization issuer is behind the held roster",
            ));
        }
        let changed = previous.is_none_or(|held| {
            held.receipt.proof.roster_digest != response.receipt.proof.roster_digest
                || held.receipt.deadline() <= now
        });
        let mut saved_ms = previous.map_or(0, |held| held.saved_ms);
        if changed || now.saturating_sub(saved_ms) >= SAVE_INTERVAL_MS {
            let mut conn = local
                .conn
                .lock()
                .map_err(|_| Error::internal("local.db lock poisoned"))?;
            let tx = conn.transaction()?;
            let put = |key: &str, value: Vec<u8>| -> Result<()> {
                tx.execute("INSERT INTO identity (key, value) VALUES (?1, ?2) ON CONFLICT(key) DO UPDATE SET value = excluded.value", rusqlite::params![key, value])?;
                Ok(())
            };
            if changed {
                put(ROSTER_KEY, serde_json::to_vec(roster.as_ref())?)?;
            }
            put(PROOF_KEY, serde_json::to_vec(&response.receipt)?)?;
            tx.commit()?;
            saved_ms = now;
        }
        *lease = Some(Lease {
            receipt: response.receipt,
            roster,
            saved_ms,
        });
        if let Some(accepted) = lease.as_ref() {
            tracing::debug!(
                issued_at = accepted.receipt.proof.issued_at,
                started_ms = accepted.receipt.proof.request.started_ms,
                deadline_ms = accepted.receipt.deadline(),
                boot_id = %self.boot_id,
                "worker authorization accepted"
            );
        }
        if changed {
            self.changed.send_modify(|n| *n = n.wrapping_add(1));
        }
        Ok(())
    }

    fn request(&self) -> Result<Request> {
        let roster_digest = self
            .lease
            .read()
            .map_err(|_| Error::internal("authorization lock poisoned"))?
            .as_ref()
            .map(|lease| lease.receipt.proof.roster_digest.clone());
        Ok(Request {
            boot_id: self.boot_id.clone(),
            started_ms: clock_ms()?,
            challenge: uuid::Uuid::new_v4(),
            roster_digest,
        })
    }

    pub(crate) fn changed(&self) -> watch::Receiver<u64> {
        self.changed.subscribe()
    }

    /// Whether this run holds a lease: one loaded from `local.db` at start (still valid) or
    /// received since. Expired leases held at run time count (their control grants stay).
    pub(crate) fn held(&self) -> bool {
        self.lease
            .read()
            .map(|lease| lease.is_some())
            .unwrap_or(false)
    }

    /// The epoch of the held roster; 0 without one.
    fn epoch(&self) -> u64 {
        self.lease
            .read()
            .ok()
            .and_then(|lease| lease.as_ref().map(|lease| lease.receipt.proof.epoch))
            .unwrap_or(0)
    }

    pub(crate) fn remaining_ms(&self) -> u64 {
        let Ok(now) = clock_ms() else {
            return 0;
        };
        self.lease
            .read()
            .ok()
            .and_then(|lease| {
                lease
                    .as_ref()
                    .map(|lease| lease.receipt.deadline().saturating_sub(now))
            })
            .unwrap_or(0)
    }

    pub(crate) fn allowed(&self, id: MachineId, key: &str, addr: Option<SocketAddr>) -> bool {
        let Ok(now) = clock_ms() else {
            return false;
        };
        self.lease
            .read()
            .ok()
            .and_then(|lease| {
                let lease = lease.as_ref()?;
                let member = lease.roster.get(&id)?;
                Some(
                    (member.control || lease.receipt.deadline() > now)
                        && member.key_id == key
                        && addr.is_none_or(|addr| member.address == addr),
                )
            })
            .unwrap_or(false)
    }

    pub(crate) fn permits_hint(&self, member: &crate::swim::Member) -> bool {
        let Ok(now) = clock_ms() else {
            return false;
        };
        self.lease
            .read()
            .ok()
            .and_then(|lease| {
                let lease = lease.as_ref()?;
                let grant = lease.roster.get(&member.id)?;
                Some(
                    (grant.control || lease.receipt.deadline() > now)
                        && grant.address == member.addr,
                )
            })
            .unwrap_or(false)
    }

    /// The gossip and WireGuard endpoints (IPv4) of every machine of the held roster, the
    /// enrolled machines: what this machine's pods may not send to. Sorted.
    pub(crate) fn listeners(&self) -> Vec<SocketAddrV4> {
        let Ok(lease) = self.lease.read() else {
            return Vec::new();
        };
        let mut out: Vec<SocketAddrV4> = lease
            .iter()
            .flat_map(|lease| lease.roster.values())
            .filter_map(|member| match member.address {
                SocketAddr::V4(gossip) => Some((gossip, member.wireguard_port)),
                SocketAddr::V6(_) => None,
            })
            .flat_map(|(gossip, wireguard)| {
                std::iter::once(gossip)
                    .chain(wireguard.map(|port| SocketAddrV4::new(*gossip.ip(), port)))
            })
            .collect();
        out.sort_unstable();
        out.dedup();
        out
    }

    pub(crate) fn peer_flags(&self, peer: &PeerRoute) -> Option<bool> {
        let now = clock_ms().ok()?;
        let lease = self.lease.read().ok()?;
        let lease = lease.as_ref()?;
        let member = lease.roster.get(&peer.machine)?;
        let overlay = peer.overlay.as_ref()?;
        (member.wireguard_key.as_deref() == Some(overlay.public_key.as_str())
            && (member.control || lease.receipt.deadline() > now))
            .then_some(member.control)
    }
}

/// Renews the lease and its roster every second, and on a controller also as soon as it applied
/// a join (`joined_epoch`): until its roster lists the new machine it refuses its calls and its
/// gossip. Joins applied together are one renewal; one applied during a renewal starts another.
pub(crate) async fn refresh(
    ctx: MachineContext,
    mut joined_epoch: watch::Receiver<u64>,
    mut shutdown: watch::Receiver<bool>,
) {
    let mut next = 0usize;
    let mut had_grant = ctx.authorization.remaining_ms() != 0;
    let jitter = Duration::from_millis(ctx.me.0 % 251);
    loop {
        let joined = *joined_epoch.borrow_and_update();
        let voters = super::voters(&ctx);
        if let Some(addr) = voters.get(next % voters.len().max(1)) {
            if let Ok(request) = ctx.authorization.request()
                && let Ok(body) = serde_json::to_value(&request)
            {
                let client = super::peer_client(&ctx, *addr);
                let answer = client.request::<Response>("POST", PATH, Some(&body), &[]);
                let response = tokio::select! {
                    _ = shutdown.changed() => return,
                    answer = tokio::time::timeout(TERM_REFRESH, answer) => answer,
                };
                match response {
                    Ok(Ok(response)) => {
                        let promotion = response.promotion;
                        if let Err(e) = ctx.authorization.save(&ctx.local, response, &request) {
                            tracing::debug!(error = %e, "authorization renewal rejected");
                            next = next.wrapping_add(1);
                        } else if let Some(notice) = promotion {
                            let exchange =
                                crate::cluster::activation::activate(&ctx, &client, notice);
                            let result = tokio::select! {
                                _ = shutdown.changed() => return,
                                result = tokio::time::timeout(Duration::from_secs(5), exchange) => result,
                            };
                            if matches!(result, Ok(Ok(()))) {
                                return;
                            }
                            // Never log a failure body from a key exchange.
                            tracing::debug!("controller activation pending");
                            next = next.wrapping_add(1);
                        }
                    }
                    _ => next = next.wrapping_add(1),
                }
            }
        }
        let active = ctx.authorization.remaining_ms() != 0;
        if had_grant && !active {
            ctx.authorization
                .changed
                .send_modify(|n| *n = n.wrapping_add(1));
        }
        had_grant = active;
        // The voter had read its roster just before the join, or did not answer.
        let period = if ctx.authorization.epoch() < joined {
            BARRIER_COALESCE
        } else {
            TERM_REFRESH + jitter
        };
        tokio::select! {
            _ = shutdown.changed() => return,
            Ok(()) = joined_epoch.changed() => {}
            _ = tokio::time::sleep(period) => {}
        }
    }
}

/// The authorized overlay prefixes and the machines' UDP listeners, as last installed.
type Installed = (Vec<(Ipv4Net, bool)>, Vec<SocketAddrV4>);

/// Keep the filter independent of the full host reconciliation. Only sparse prefixes
/// known through the current view are installed, and a slow ingress reload cannot delay
/// a revocation. Periodic renewal updates only the small kernel authorization table.
pub(crate) async fn enforce_overlay(ctx: MachineContext, mut shutdown: watch::Receiver<bool>) {
    let mut views = ctx.view.subscribe();
    let mut changes = ctx.authorization.changed();
    let mut tick = tokio::time::interval(Duration::from_secs(15));
    tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
    // `None`: this run has not written the table yet; what an earlier run left keeps serving.
    // The first write (once a lease is held) is skipped by the host when the kernel already
    // holds the same set (DECISIONS 50), and replaces it otherwise, also with an empty set.
    let mut installed: Option<Installed> = None;
    let mut renew = false;
    let mut retry = false;
    loop {
        let view = views.borrow_and_update().clone();
        let desired: Vec<_> = view
            .iter()
            .flat_map(|v| &v.peers)
            .filter_map(|peer| {
                ctx.authorization
                    .peer_flags(peer)
                    .map(|control| (peer.block, control))
            })
            .collect();
        // Without a lease or a view, `desired` says nothing about the peers: closing the
        // overlay to them would cut the sessions an earlier run authorized.
        let known = ctx.authorization.held() && view.is_some();
        // The roster changes when a machine joins, leaves or changes its address.
        let listeners = ctx.authorization.listeners();
        let wanted = (desired, listeners);
        if known
            && (installed.as_ref() != Some(&wanted)
                || renew && wanted.0.iter().any(|(_, control)| !control))
        {
            // The kernel timeout is relative. Reserve the command timeout so submission
            // cannot push that deadline beyond the original signed worker authorization.
            let timeout = ctx.authorization.remaining_ms().saturating_sub(16_000);
            match ctx
                .net
                .apply_overlay_authorization(&wanted.0, timeout, &wanted.1)
                .await
            {
                Ok(()) => {
                    installed = Some(wanted);
                    retry = false;
                }
                Err(e) => {
                    tracing::warn!(error = %e, "worker overlay authorization update failed");
                    retry = true;
                }
            }
        }
        renew = false;
        tokio::select! {
            _ = shutdown.changed() => return,
            _ = views.changed() => {},
            _ = changes.changed() => {},
            _ = tick.tick() => renew = true,
            _ = tokio::time::sleep(Duration::from_millis(200)), if retry => renew = true,
        }
    }
}
