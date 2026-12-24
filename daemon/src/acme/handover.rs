//! What an ingress machine gives to the cluster when it leaves Caddy: the certificates that Caddy
//! got for it, and the root it signs internal certificates with (`plans/1.2.6/README.md`,
//! section 6). Nothing new is ordered then, and clients that trust the root go on working.
//!
//! The move itself (reading Caddy's files, when to switch) is not here; it calls [`hand_over`].

use super::certificate;
use crate::machine::MachineContext;
use crate::state::automatic::{Adopted, NewRoot, Sealed};
use crate::types::*;
use crate::{Error, Result};
use rustls::client::WebPkiServerVerifier;
use rustls::pki_types::CertificateDer;
use rustls::pki_types::pem::PemObject;
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::sync::Arc;

/// Certificates in one request, and so in one entry of the log.
const BATCH: usize = 50;

/// Who signed a certificate.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Issuer {
    /// The certificate authority (`https=true`).
    Acme,
    /// The cluster's or the machine's own root (`https="internal"`).
    Internal,
}

impl Issuer {
    pub fn kind(self) -> crate::v2::wire::CertificateKind {
        match self {
            Issuer::Acme => crate::v2::wire::CertificateKind::Automatic,
            Issuer::Internal => crate::v2::wire::CertificateKind::Internal,
        }
    }
}

/// A certificate Caddy kept. No `Debug`: it holds the private key.
#[derive(Clone, Serialize, Deserialize)]
pub struct Found {
    pub domain: String,
    pub issuer: Issuer,
    /// PEM, the leaf first.
    pub chain_pem: String,
    /// PEM: PKCS#8, or the `EC PRIVATE KEY` that Caddy writes.
    pub key_pem: String,
}

/// The root Caddy signs `https="internal"` certificates with. No `Debug`: it holds the private key.
#[derive(Clone, Serialize, Deserialize)]
pub struct FoundRoot {
    pub certificate_pem: String,
    pub key_pem: String,
}

/// What came of [`hand_over`].
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct HandedOver {
    /// The cluster has these now, from this machine or already from another.
    pub kept: usize,
    /// The cluster has one that ends later, or has no use for them.
    pub older: usize,
    /// Domain and reason: the certificate can't be used.
    pub refused: Vec<(String, String)>,
}

/// The body of `POST /peer/v1/automatic-certificates/hand-over`. No `Debug`.
#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct HandOverRequest {
    pub certificates: Vec<Found>,
    pub root: Option<FoundRoot>,
    /// Set in the last request of a machine: it has given everything. The value is whether Caddy
    /// serves there.
    pub done: Option<bool>,
}

/// Stores what Caddy kept on this machine in the cluster. It can be repeated: what is there
/// already is not stored again, and of two certificates for one domain the one that ends last stays.
///
/// With the last part it records that this machine has handed over (`Command::IngressHandedOver`,
/// where `caddy` is whether Caddy serves here): the leader orders nothing before every reachable
/// ingress machine has. A machine without Caddy calls it with nothing. After an error the cluster
/// may have a part, and the machine doesn't count.
///
/// Only once every daemon knows it (`state::SINCE_126`); before that it is `unavailable`.
pub async fn hand_over(
    ctx: &MachineContext,
    caddy: bool,
    found: Vec<Found>,
    root: Option<FoundRoot>,
) -> Result<HandedOver> {
    let now = now_ms();
    let mut out = HandedOver::default();
    let root = root
        .map(|root| {
            Ok::<_, Error>(FoundRoot {
                key_pem: crate::certificates::parse::pkcs8_pem(&root.key_pem)?,
                certificate_pem: root.certificate_pem,
            })
        })
        .transpose()?;
    let mut good = Vec::with_capacity(found.len());
    for mut one in found {
        one.domain = crate::state::automatic::normal(&one.domain);
        let checked = crate::certificates::parse::pkcs8_pem(&one.key_pem)
            .map_err(|_| "its key can't be read".to_string())
            .and_then(|key| {
                certificate::check(&one.chain_pem, &one.domain, &key, now)?;
                Ok(key)
            });
        match checked {
            Ok(key) => {
                one.key_pem = key;
                good.push(one);
            }
            Err(why) => out.refused.push((one.domain, why)),
        }
    }
    let mut chunks = good.chunks(BATCH).peekable();
    // The root goes first, and alone if there is nothing else: it decides whether what it signed
    // is taken.
    let mut request = HandOverRequest {
        certificates: chunks.next().unwrap_or_default().to_vec(),
        root,
        done: None,
    };
    loop {
        request.done = chunks.peek().is_none().then_some(caddy);
        let answer = ask_voters(ctx, &request).await?;
        out.kept += answer.kept;
        out.older += answer.older;
        out.refused.extend(answer.refused);
        match chunks.next() {
            Some(chunk) => request.certificates = chunk.to_vec(),
            None => return Ok(out),
        }
    }
}

async fn ask_voters(ctx: &MachineContext, request: &HandOverRequest) -> Result<HandedOver> {
    let body = serde_json::to_value(request)?;
    let mut last = Error::unavailable("no controller can take this machine's certificates");
    for addr in crate::machine::voters(ctx) {
        let client = crate::machine::peer_client(ctx, addr);
        let call = client.request::<HandedOver>(
            "POST",
            crate::api::peer::HAND_OVER_PATH,
            Some(&body),
            &[],
        );
        match tokio::time::timeout(ctx.cfg.propose_timeout * 2, call).await {
            Ok(Ok(answer)) => return Ok(answer),
            Ok(Err(e)) => last = e,
            Err(_) => last = Error::unavailable("handing over certificates took too long"),
        }
    }
    Err(last)
}

/// What a machine gives is served by every ingress machine, so it may give only what is no harm in
/// the hands of one that lies: while it moves from Caddy, for the domains that HTTPS routes name,
/// and signed by a root that clients trust or by the machine's own when it brings that.
struct Allowed {
    domains: BTreeMap<String, Issuer>,
    public: Arc<WebPkiServerVerifier>,
    internal: Option<Arc<WebPkiServerVerifier>>,
}

impl Allowed {
    fn read(
        cfg: &crate::NodeConfig,
        state: &crate::state::StateReader,
        root: Option<&FoundRoot>,
    ) -> Result<Allowed> {
        let internal = match root {
            Some(root) => {
                let mut store = rustls::RootCertStore::empty();
                CertificateDer::from_pem_slice(root.certificate_pem.as_bytes())
                    .ok()
                    .and_then(|der| store.add(der).ok())
                    .ok_or_else(|| Error::invalid("the internal root can't be read"))?;
                Some(certificate::verifier(store)?)
            }
            None => None,
        };
        let roots = crate::webhooks::root_store(&cfg.extra_acme_roots)?;
        Ok(Allowed {
            domains: state.read(crate::state::automatic::https_domains)?,
            public: certificate::verifier(roots)?,
            internal,
        })
    }

    /// `Ok(false)`: nobody asks for it.
    fn take(&self, one: &Found, now: Millis) -> std::result::Result<bool, String> {
        if self.domains.get(&one.domain) != Some(&one.issuer) {
            return Ok(false);
        }
        let verifier = match one.issuer {
            Issuer::Acme => &self.public,
            Issuer::Internal => self.internal.as_ref().ok_or("its root is missing")?,
        };
        certificate::trusted(&one.chain_pem, &one.domain, verifier, now).map(|()| true)
    }
}

/// The controller's side: checks everything again, seals the keys and stores it for `machine`,
/// which the caller has authenticated as an ingress machine.
pub(crate) async fn take(
    cfg: &crate::NodeConfig,
    raft: &crate::raft::RaftHandle,
    state: &crate::state::StateReader,
    data_key: &crate::auth::DataKey,
    machine: MachineId,
    mut request: HandOverRequest,
) -> Result<HandedOver> {
    if request.certificates.len() > BATCH {
        return Err(Error::invalid("too many certificates in one request"));
    }
    if !state.knows_126() {
        return Err(Error::unavailable(
            "certificates are handed over when every machine is updated",
        ));
    }
    let now = now_ms();
    let mut out = HandedOver::default();
    // One that has moved says so again when its next try to leave Caddy begins. That is recorded,
    // but the cluster orders and renews what it serves now.
    if !state.read(|c| crate::state::ingress::still_moves(c, machine))? {
        out.older = std::mem::take(&mut request.certificates).len();
        request.root = None;
    }
    let mut certificates = Vec::with_capacity(request.certificates.len());
    let allowed = match request.certificates.is_empty() {
        true => None,
        false => Some(Allowed::read(cfg, state, request.root.as_ref())?),
    };
    for (one, allowed) in request.certificates.iter().zip(allowed.iter().cycle()) {
        let checked = certificate::check(&one.chain_pem, &one.domain, &one.key_pem, now)
            .and_then(|checked| Ok(allowed.take(one, now)?.then_some(checked)));
        match checked {
            Ok(None) => out.older += 1,
            Ok(Some(checked)) => {
                let renewal = certificate::by_lifetime(checked.not_before, checked.not_after);
                certificates.push(Adopted {
                    domain: one.domain.clone(),
                    issuer: one.issuer,
                    certificate: checked.seal(&one.key_pem, data_key)?,
                    renewal,
                });
            }
            Err(why) => out.refused.push((one.domain.clone(), why)),
        }
    }
    let root = match &request.root {
        Some(root) => {
            let new = NewRoot {
                certificate: root.certificate_pem.clone(),
                key: Sealed(data_key.seal(root.key_pem.as_bytes())?),
            };
            // A root that can't sign would leave the internal domains without a certificate.
            super::internal::Signer::open(
                &crate::state::automatic::RootRow {
                    certificate: new.certificate.clone(),
                    key: new.key.clone(),
                },
                data_key,
            )?
            .sign("check.internal", now, data_key)?;
            Some(new)
        }
        None => None,
    };
    let nothing = certificates.is_empty() && root.is_none();
    let handed: BTreeMap<String, String> = certificates
        .iter()
        .map(|a| (a.domain.clone(), a.certificate.id.clone()))
        .collect();
    if !nothing {
        let adopt = Command::AdoptCertificates {
            machine: Some(machine),
            certificates,
            root,
        };
        raft.propose(adopt, None).await??;
    }
    for (domain, id) in handed {
        let kept = state
            .automatic_certificate(&domain)?
            .is_some_and(|row| row.id.as_deref() == Some(id.as_str()));
        if kept {
            out.kept += 1;
        } else {
            out.older += 1;
        }
    }
    if let Some(caddy) = request.done {
        raft.propose(Command::IngressHandedOver { machine, caddy }, None)
            .await??;
    }
    Ok(out)
}
