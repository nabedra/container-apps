#![cfg(feature = "integration-faults")]

//! COO-005 address pinning across member instances, reordered membership views and
//! an actual voter process failure. The longer delayed-apply matrix is independent.

mod support;

use nabedra_container_apps::{api::admin::fixture_voter_relay_target, cluster::store_voters};
use serde_json::json;
use std::net::SocketAddr;
use support::*;

fn known_voters(node: &TestNode) -> Vec<SocketAddr> {
    let node = node.node.as_ref().unwrap();
    serde_json::from_slice(&node.local.get("voters").unwrap().unwrap()).unwrap()
}

fn target(node: &TestNode, voters: &[SocketAddr]) -> SocketAddr {
    fixture_voter_relay_target(node.cluster().raft.as_ref().unwrap(), voters)
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn coo_005_each_member_pins_a_relay_address() {
    let mut cluster = Cluster::new(44).await;
    for _ in 0..7 {
        cluster.add_node(NodeOpts::default()).await;
    }
    cluster.init(0).await;
    for index in 1..7 {
        // 1.1.0: only controllers serve the admin API. Nodes 5 and 6 enrol as controllers
        // beyond the three voters and two standbys: members outside the Raft group, which
        // relay admin calls to a voter (a worker would serve no admin API).
        cluster.join_as(index, "join-control-plane").await;
    }
    cluster.wait_voters(3).await;
    let members = wait_until(LONG, "two plain members", || async {
        let members: Vec<usize> = cluster
            .nodes
            .iter()
            .filter(|node| node.cluster().group_state().is_none())
            .map(|node| node.idx)
            .collect();
        (members.len() == 2).then_some(members)
    })
    .await;
    for &member in &members {
        wait_for(LONG, "member knows three voters", || async {
            known_voters(&cluster.nodes[member]).len() == 3
        })
        .await;
    }
    let first = members[0];
    let second = members[1];
    let mut voters = known_voters(&cluster.nodes[first]);
    let original = target(&cluster.nodes[first], &voters);
    let second_original = target(&cluster.nodes[second], &voters);
    // Still needed in 1.1.0 (checked: without it the call answers `unauthenticated`, "a
    // bearer token is required"). The keyless local-socket relay through a non-voter is
    // served on `/v2` only (see v2_local_socket.rs); this test drives the legacy `/v1`
    // admin API, which `api/admin.rs` still gates on a bearer for a controller outside
    // the Raft group.
    let (_, bearer) = cluster
        .admin()
        .await
        .create_token("admin", None, None)
        .await
        .unwrap();
    let admin = Admin::tls(cluster.nodes[first].listen(), Some(&bearer));
    admin
        .put("/v1/apps/relay-review", json!({"name": "relay-review"}))
        .await
        .unwrap();
    assert_eq!(
        admin.get("/v1/apps/relay-review").await.unwrap()["name"],
        "relay-review"
    );
    for _ in 0..3 {
        voters.rotate_left(1);
        store_voters(&cluster.nodes[first].node.as_ref().unwrap().local, &voters).unwrap();
        assert_eq!(
            target(&cluster.nodes[first], &voters),
            original,
            "COO-005 healthy voter selection changed when only address order changed"
        );
        assert!(admin.get("/v1/apps/relay-review").await.is_ok());
    }

    let failed = cluster
        .nodes
        .iter()
        .position(|node| node.advertise() == original)
        .unwrap();
    cluster.kill(failed).await;
    wait_for(LONG, "member reads through a replacement voter", || async {
        admin.get("/v1/apps/relay-review").await.is_ok()
    })
    .await;
    assert_ne!(target(&cluster.nodes[first], &voters), original);
    assert_eq!(target(&cluster.nodes[second], &voters), second_original);
    eprintln!("COO-005 same-member reads survived reordering and actual relay voter failure");
    cluster.shutdown_all().await;
}
