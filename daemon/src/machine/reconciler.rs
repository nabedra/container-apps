//! Owner: D. Plan: Protocol rules ("Machine reconciler order", "Start failure", "Boot
//! fencing"), Architecture ("Containers carry labels nca.alloc, nca.generation and nca.op").
//!
//! I/O-free planner [`plan`] (view + observed containers + local memory + clock -> actions)
//! and the executor [`run`] that performs the actions through the runtime. Each pass removes
//! every `nca` container the view does not list first, then starts what is missing; before
//! each start it re-reads the view and starts only the listed generation.

use crate::types::*;
use std::collections::BTreeMap;

/// What the machine remembers between passes (not replicated).
#[derive(Debug, Default)]
pub struct LocalMemory {
    /// Start failures: instance -> (attempts, next attempt at).
    pub backoff: BTreeMap<InstanceId, (u32, Millis)>,
    /// Last status reported per instance.
    pub reported: BTreeMap<InstanceId, (u64, InstanceStatus)>,
    /// Pulled digests.
    pub pulled: BTreeMap<ImageDigest, Millis>,
}

/// One step for the executor.
#[derive(Clone, Debug, PartialEq)]
pub enum Action {
    /// Stop (run `on_stop` / drain hooks first when `graceful`) and remove.
    Remove {
        id: ContainerId,
        instance: Option<InstanceId>,
        graceful: bool,
    },
    Pull {
        instance: InstanceId,
        image: ImageRef,
        digest: ImageDigest,
    },
    /// Create and start this generation; the executor re-checks the view first.
    Start {
        instance: InstanceId,
        generation: u64,
    },
    /// Report a status change.
    Report(InstanceReport),
}

/// `boot_confirmed`: a voter confirmed the view since boot; stateful instances start only then.
pub fn plan(
    view: &View,
    observed: &[ContainerStatus],
    memory: &LocalMemory,
    boot_confirmed: bool,
    now: Millis,
) -> Vec<Action> {
    todo!("D")
}

/// The container spec for an allocation (labels, address, env with opened secrets, binds).
pub fn container_spec(
    view: &View,
    alloc: &ViewAllocation,
    data_key: &crate::auth::DataKey,
    cfg: &crate::NodeConfig,
) -> crate::Result<ContainerSpec> {
    todo!("D")
}

/// The reconciler loop: on every view change and every `machine_reconcile_interval`.
pub async fn run(ctx: super::MachineContext, shutdown: tokio::sync::watch::Receiver<bool>) {
    todo!("D")
}
