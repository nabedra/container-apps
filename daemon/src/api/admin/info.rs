//! Owner: P1. Cluster identity and status.
//!
//! `GET /v3/info` is the SDK's first call (the handshake): it names the API version, the
//! cluster and the caller's scope from this voter's memory and one settings read, without
//! listing machines. `GET /v3/cluster/status` adds the Raft view and counts read in one
//! transaction.

use super::{Req, voter};
use crate::api::http::{ApiResult, ok};
use crate::contract::wire::{ClusterStatus, Info};
use crate::error::Error;

/// `GET /v3/info` (scopes `admin`, `read`, `infrastructure`).
pub async fn info(r: Req) -> ApiResult {
    let (cluster, state) = voter(&r.ctx)?;
    let settings = state
        .settings()?
        .ok_or_else(|| Error::unavailable("the cluster settings are not committed yet"))?;
    ok(&Info {
        api_version: crate::contract::API_VERSION,
        cluster_id: cluster.identity.cluster.hyphenated().to_string(),
        cluster_name: settings.name,
        daemon_version: crate::VERSION.to_string(),
        machine_id: cluster.identity.machine.to_string(),
        scope: r.scope,
    })
}

/// How long the status waits to catch up with the leader before it answers with this voter's
/// own view: the call must also answer while there is no leader.
const CATCH_UP: std::time::Duration = std::time::Duration::from_secs(1);

/// `GET /v3/cluster/status`: what the leader has committed when it can be asked within
/// [`CATCH_UP`] (a deploy answered by another controller is counted), else this voter's view.
pub async fn cluster_status(r: Req) -> ApiResult {
    let (cluster, state) = voter(&r.ctx)?;
    let raft = cluster
        .raft
        .as_ref()
        .ok_or_else(|| Error::unavailable("this machine is not a voter"))?;
    if raft.status_view().2 {
        let _ = tokio::time::timeout(CATCH_UP, raft.read_barrier()).await;
    }
    let (settings, counts) = state.cluster_overview()?;
    let (leader, membership, quorum_available) = raft.status_view();
    let mut health = crate::cluster::voters::status(state, raft, &membership, quorum_available)?;
    if quorum_available && let Some(waits) = super::update::waits(&r).await? {
        health.blocker = Some(waits);
    }
    let mut voters: Vec<String> = membership.voters.iter().map(|v| v.to_string()).collect();
    voters.sort();
    ok(&ClusterStatus {
        id: settings.id.hyphenated().to_string(),
        name: settings.name,
        revision: counts.revision,
        leader_id: leader.as_ref().map(|l| l.id.to_string()),
        voter_ids: voters,
        voters_ready: health.ready,
        voters_current: membership.voters.len(),
        voters_target: health.target,
        voter_zones: health.zones,
        voter_action: health.action,
        voter_blocker: health.blocker,
        // From the membership, not the machine records: it is there without a quorum too.
        voter_addresses: membership
            .voters
            .iter()
            .filter_map(|id| Some((id.to_string(), raft.node_addr(*id)?.to_string())))
            .collect(),
        // Not merely a known leader: a leader stuck without its quorum stays leader.
        quorum_available,
        machine_count: counts.machines,
        app_count: counts.apps,
        pod_count: counts.pods,
    })
}
