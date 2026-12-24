//! (1.2.6) The preshared key of each two machines, derived from one secret of the cluster
//! (`state::pairs`). A machine only ever gets the keys of its own pairs.

use super::DataKey;
use crate::net::wireguard::Secret;
use crate::types::MachineId;
use crate::{Error, Result};
use aws_lc_rs::hkdf;
use pkcs8::der::zeroize::Zeroizing;

/// A new secret: its id, and the secret sealed with the data key.
pub(crate) fn generate(data_key: &DataKey) -> Result<(String, Vec<u8>)> {
    let secret = Zeroizing::new(super::random_bytes::<32>());
    Ok((
        hex::encode(super::random_bytes::<16>()),
        data_key.seal(secret.as_ref())?,
    ))
}

pub(crate) struct Keys<'a> {
    id: &'a str,
    prk: hkdf::Prk,
}

struct Len32;

impl hkdf::KeyType for Len32 {
    fn len(&self) -> usize {
        32
    }
}

impl<'a> Keys<'a> {
    pub fn open(data_key: &DataKey, id: &'a str, sealed: &[u8]) -> Result<Keys<'a>> {
        let secret = Zeroizing::new(data_key.open(sealed)?);
        let prk = hkdf::Salt::new(hkdf::HKDF_SHA256, &[]).extract(&secret);
        Ok(Keys { id, prk })
    }

    /// The same for both machines. WireGuard's public keys are no part of it: a machine may make
    /// itself a new one, and the two ends would differ until both know it.
    pub fn of(&self, one: MachineId, other: MachineId) -> Result<Secret> {
        let (low, high) = (one.0.min(other.0), one.0.max(other.0));
        let info = [
            b"nca wireguard pair 1".as_slice(),
            self.id.as_bytes(),
            &low.to_be_bytes(),
            &high.to_be_bytes(),
        ];
        let mut key = Zeroizing::new([0; 32]);
        self.prk
            .expand(&info, Len32)
            .and_then(|okm| okm.fill(key.as_mut()))
            .map_err(|_| Error::internal("cannot derive the key of two machines"))?;
        Ok(Secret::new(*key))
    }
}
