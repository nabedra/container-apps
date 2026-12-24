//! What an ingress machine gives the cluster when it moves from Caddy to our own ingress: the
//! certificates that Caddy got for it, so that nothing is ordered again, and the root behind
//! `https="internal"`, so that the clients that trust it go on working.

use crate::Result;
use crate::machine::MachineContext;

/// Who signed a certificate that NCA renews by itself.
#[derive(Clone, Copy, Debug, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Issuer {
    /// A certificate authority that is asked over ACME.
    Acme,
    /// The cluster's own root: `https="internal"`.
    Internal,
}

/// A certificate this machine has, with its key in the clear. No `Debug`: it holds the key.
#[derive(Clone, serde::Serialize, serde::Deserialize)]
pub struct Found {
    /// The one name it is for.
    pub domain: String,
    pub issuer: Issuer,
    /// PEM, leaf first, then its issuers.
    pub chain_pem: String,
    /// Unencrypted PEM: PKCS#8, or SEC 1 as Caddy writes it.
    pub key_pem: String,
}

/// The machine's own root for `https="internal"`. No `Debug`: it holds the key.
#[derive(Clone, serde::Serialize, serde::Deserialize)]
pub struct FoundRoot {
    pub certificate_pem: String,
    /// As [`Found::key_pem`].
    pub key_pem: String,
}

/// What became of what was handed over.
#[derive(Clone, Debug, Default, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct HandedOver {
    /// Now the cluster's certificate for its domain, or already was.
    pub kept: usize,
    /// The cluster has one for the domain that lasts at least as long.
    pub older: usize,
    /// Not usable: the domain and the reason, without anything secret.
    pub refused: Vec<(String, String)>,
}

/// Gives the cluster `found` and `root`, and records that this machine has handed over (the
/// `handed_over` column of `ingress_machine`): the leader orders nothing before every reachable
/// ingress machine has. A machine without Caddy calls it with nothing. It can be repeated: for
/// each domain the certificate that lasts longest stays. An error means that the cluster may
/// have a part of it and that the machine does not count as having handed over.
///
/// Only once every daemon knows it (`state::SINCE_126`); before that it is `unavailable`.
pub async fn hand_over(
    _ctx: &MachineContext,
    _caddy: bool,
    _found: Vec<Found>,
    _root: Option<FoundRoot>,
) -> Result<HandedOver> {
    Err(crate::Error::unavailable(
        "certificates can't be handed over yet",
    ))
}
