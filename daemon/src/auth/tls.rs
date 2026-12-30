use crate::{Error, Result};
use std::sync::Arc;

/// The cryptography of every TLS connection, both ways. It offers X25519MLKEM768 first, the key
/// exchange that a future quantum computer can't open either, and the usual ones after it.
pub(crate) fn provider() -> Arc<rustls::crypto::CryptoProvider> {
    Arc::new(rustls::crypto::aws_lc_rs::default_provider())
}

/// The key exchange that machines require of each other from the first handshake.
pub(super) const QUANTUM_SAFE: rustls::NamedGroup = rustls::NamedGroup::X25519MLKEM768;

/// Refuses a finished handshake with another machine whose keys a quantum computer could compute
/// from what was sent. Asked before the first byte of a request.
pub(crate) fn check_exchange(connection: &rustls::CommonState) -> Result<()> {
    let safe = connection
        .negotiated_key_exchange_group()
        .is_some_and(|group| group.name() == QUANTUM_SAFE);
    if safe {
        return Ok(());
    }
    Err(Error::unavailable(
        "machine connections require X25519MLKEM768",
    ))
}
