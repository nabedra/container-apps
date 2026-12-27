//! Fail closed until the authenticated promotion exchange is available.
use crate::{Error, Result, leader::LeaderContext, state::StateReader, types::MachineId};
use std::collections::BTreeSet;

pub(crate) fn pending_promotions(_state: &StateReader) -> Result<BTreeSet<MachineId>> {
    Ok(BTreeSet::new())
}

pub(crate) fn check_promotion(_state: &StateReader, _id: MachineId) -> Result<()> {
    Err(Error::unavailable("controller activation is not available"))
}

pub(crate) async fn promote(_ctx: &LeaderContext, _id: MachineId) -> Result<()> {
    Err(Error::unavailable("controller activation is not available"))
}
