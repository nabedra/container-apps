//! Owner: P7 (volumes). Placement under provisioned volumes: never two pods on one slot,
//! detach before move, local volumes pin their machine (change-map 2.7).
//!
//! Rule 3, "Data" (plan `cluster/app.md`): a pod whose local persistent volume lives on a
//! machine runs there (G14, `Model::home`); a pod whose external disk exists runs in the
//! disk's zone (a disk attaches only to machines of its zone). "Never two pods on one slot"
//! is the stateful update (stop before start, `reconciler::rollout::plan_stateful_update`)
//! and "detach before move" is the volume task: the new pod waits on its machine until the
//! disk is attached there (`ViewVolume::waiting_reason`).

use super::model::PodModel;
use crate::types::*;

/// The zone instance `i` of `p` must run in: its external disk's zone, once it has one.
pub(crate) fn required_zone<'a>(i: &InstanceId, p: &PodModel<'a>) -> Option<&'a str> {
    p.volume_zones.get(&i.ordinal).copied()
}

/// Why instance `i` of `p` could run on no machine now, a new one included: a volume of it
/// waits for its handler's answer or failed.
pub(crate) fn waits_for<'a>(i: &InstanceId, p: &PodModel<'a>) -> Option<&'a str> {
    p.volume_waits
        .iter()
        .find(|(slot, _)| slot.is_none_or(|s| s == i.ordinal))
        .map(|(_, why)| *why)
}

/// Whether instance `i` of `p` may go on machine `m` under the volume rule.
pub(crate) fn check(m: &MachineRecord, i: &InstanceId, p: &PodModel<'_>) -> bool {
    match required_zone(i, p) {
        Some(zone) => m.info.facts.zone.as_deref() == Some(zone),
        None => true,
    }
}
