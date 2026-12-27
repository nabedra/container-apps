//! Fail closed until the authenticated promotion exchange is available.
use crate::{Error, Result, leader::LeaderContext, state::StateReader, types::MachineId};
use std::collections::BTreeSet;

#[allow(dead_code)]
pub(crate) trait AutomaticMachines {
    fn automatic_machines(&self) -> Result<BTreeSet<MachineId>>;
}

impl AutomaticMachines for StateReader {
    fn automatic_machines(&self) -> Result<BTreeSet<MachineId>> {
        Ok(BTreeSet::new())
    }
}

pub(crate) async fn promote(_ctx: &LeaderContext, _id: MachineId) -> Result<()> {
    Err(Error::unavailable("controller activation is not available"))
}
