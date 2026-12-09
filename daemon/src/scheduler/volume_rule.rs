//! Owner: P7 (volumes). Placement under provisioned volumes: never two pods on one slot,
//! detach before move, local volumes pin their machine (change-map 2.7).

use super::model::PodModel;
use crate::types::*;

/// Whether instance `i` of `p` may go on machine `m` under the volume rule (P7 stub: yes).
pub(crate) fn check(m: &MachineRecord, i: &InstanceId, p: &PodModel<'_>) -> bool {
    true
}
