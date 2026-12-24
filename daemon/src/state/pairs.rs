//! (1.2.6) The secret behind the preshared keys of WireGuard: each two machines have a key of
//! their own ([`crate::auth::pairs`]), so traffic recorded today stays closed to a future quantum
//! computer.
//!
//! Setup and restore commit a fresh sealed secret before registering the first machine.
//! A controller derives only the keys belonging to the recipient of each view.

use super::StateReader;
use super::apply::Ctx;
use crate::types::*;
use crate::{Error, Result};
use rusqlite::{OptionalExtension, params};

#[derive(Clone)]
pub(crate) struct PairSecret {
    pub id: String,
    pub sealed: Vec<u8>,
}

impl PairSecret {
    /// Gives the peers of `machine`'s view their keys.
    pub fn fill(
        &self,
        machine: MachineId,
        view: &mut View,
        data_key: &crate::auth::DataKey,
    ) -> Result<()> {
        let keys = crate::auth::pairs::Keys::open(data_key, &self.id, &self.sealed)?;
        for peer in &mut view.peers {
            peer.pair = Some(PairKey {
                key: keys.of(machine, peer.machine)?,
            });
        }
        Ok(())
    }
}

/// `CreatePairSecret`: `applied: false` when there is one.
pub(crate) fn create(ctx: &Ctx<'_>, id: &str, sealed: &[u8]) -> Response {
    if id.is_empty() || sealed.is_empty() {
        return Err(Error::invalid("bad pair secret"));
    }
    let n = ctx.c.execute(
        "INSERT INTO pair_secret (id, sealed, created_at)
         SELECT ?1, ?2, ?3 WHERE NOT EXISTS (SELECT 1 FROM pair_secret)",
        params![id, sealed, ctx.at],
    )?;
    Ok(Outcome::Applied { applied: n > 0 })
}

/// A backup holds no secret of the cluster it was taken from, and a restored cluster makes
/// itself a new one.
pub(crate) const FORGET: &str = "DELETE FROM pair_secret;";

impl StateReader {
    pub(crate) fn pair_secret(&self) -> Result<Option<PairSecret>> {
        self.read(|c| {
            let row = c
                .prepare_cached("SELECT id, sealed FROM pair_secret")?
                .query_row([], |r| Ok((r.get(0)?, r.get(1)?)))
                .optional()?;
            let Some((id, sealed)) = row else {
                return Ok(None);
            };
            Ok(Some(PairSecret { id, sealed }))
        })
    }
}
