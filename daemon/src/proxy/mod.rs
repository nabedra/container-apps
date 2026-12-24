//! The ingress of a machine labelled `ingress=true`: what serves its ports 80 and 443.
//!
//! [`Caddy`] served them up to 1.2.5, and still does until the machine has moved
//! (`plans/1.2.6/README.md`).

mod caddy;

pub use caddy::*;

use crate::types::MachineRecord;

/// (1.2.1) A stored certificate selected by a loaded route, with its opened key. `Debug`
/// leaves the key out.
#[derive(Clone, PartialEq, Eq)]
pub struct LoadedCertificate {
    pub id: String,
    /// PEM, leaf first, then intermediates.
    pub chain_pem: String,
    /// Unencrypted PKCS#8 PEM.
    pub key_pem: String,
}

impl std::fmt::Debug for LoadedCertificate {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("LoadedCertificate")
            .field("id", &self.id)
            .finish_non_exhaustive()
    }
}

/// Whether a machine runs the ingress proxy: label `ingress=true` (set by `nca setup` and
/// `nca join --ingress`).
pub fn is_ingress(record: &MachineRecord) -> bool {
    record.info.ingress || record.info.labels.get("ingress").map(String::as_str) == Some("true")
}
