//! Owner: P8 (handlers). Placement of handler-run attempts: controllers only, against the
//! controller's handler reservation (change-map 2.6).
//!
//! Every controller holds back the handler reservation (`state::machines::allocatable`
//! subtracts it from what app pods may use), so a handler attempt fits in that reservation
//! whatever app pods run there: a run can start on a full cluster, on any controller that is
//! up. Handler attempts are placed by the job pass ([`crate::jobs::job_pass`] calls [`place`]);
//! the scheduler never places them.

use super::model::PodModel;
use crate::state::ClusterSnapshot;
use crate::types::*;

/// Whether instance `i` of `p` may go on machine `m` under the handler rule. The scheduler
/// places app pods only, which the handler rule never restricts (their room on controllers
/// is already reduced by the reservation).
pub(crate) fn check(_m: &MachineRecord, i: &InstanceId, _p: &PodModel<'_>) -> bool {
    !crate::state::handlers::is_handler_run(i)
}

/// The controller with the most free handler reservation that has room for `(cpu, memory)`
/// and runs one of `archs` (`[]`: any): eligible and known alive (decision 56), a
/// controller, a free pod address, and the
/// handler attempts already placed there plus this one within the reservation. `apply`
/// re-checks (`state::handlers::check_run_fit`).
pub(crate) fn place(
    snap: &ClusterSnapshot,
    (cpu, memory): (u64, u64),
    archs: &[String],
) -> Option<MachineId> {
    let room = snap.handler_reserve;
    let mut best: Option<(u64, MachineId)> = None;
    for m in snap
        .machines
        .iter()
        // Decision 56: only a controller the leader knows alive.
        .filter(|m| snap.placeable(m) && snap.controllers.contains(&m.id))
    {
        if !archs.is_empty() && !archs.contains(&super::model::machine_architecture(&m.info)) {
            continue;
        }
        let (mut used_cpu, mut used_memory, mut pods) = (0u64, 0u64, 0u64);
        for a in snap.allocations.iter().filter(|a| a.machine == m.id) {
            pods += 1;
            if crate::state::handlers::is_handler_run(&a.instance) {
                used_cpu = used_cpu.saturating_add(a.cpu_milli);
                used_memory = used_memory.saturating_add(a.memory_bytes);
            }
        }
        let hosts = 1u64 << (32 - u32::from(m.block.prefix_len()).min(32));
        if pods >= hosts.saturating_sub(3) {
            continue;
        }
        let free_cpu = room.cpu_milli.saturating_sub(used_cpu);
        let free_memory = room.memory_bytes.saturating_sub(used_memory);
        if free_cpu < cpu || free_memory < memory {
            continue;
        }
        if best.is_none_or(|(c, _)| free_cpu > c) {
            best = Some((free_cpu, m.id));
        }
    }
    best.map(|(_, id)| id)
}
