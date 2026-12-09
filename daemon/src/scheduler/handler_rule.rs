//! Owner: P8 (handlers). Placement of handler-run attempts: controllers only, against the
//! controller's handler reservation (change-map 2.6).

use super::model::PodModel;
use crate::types::*;

/// Whether instance `i` of `p` may go on machine `m` under the handler rule (P8 stub: yes).
pub(crate) fn check(m: &MachineRecord, i: &InstanceId, p: &PodModel<'_>) -> bool {
    true
}
