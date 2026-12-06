mod support;

use nabedra_container_apps::ErrorCode;
use support::{Cluster, NodeOpts, SHORT, wait_until};

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn unavailable_candidate_does_not_block_capable_learners() {
    let mut cluster = Cluster::new(21).await;
    for _ in 0..3 {
        cluster.add_node(NodeOpts::default()).await;
    }
    cluster.init(0).await;
    cluster.block_inbound_tcp(1);
    let first = cluster.join(1).await;
    let raft = cluster.nodes[0].cluster().raft.as_ref().unwrap().clone();
    let error = raft
        .add_learner(first, cluster.nodes[1].advertise())
        .await
        .unwrap_err();
    assert_eq!(error.code, ErrorCode::Unavailable);
    assert!(error.message.contains("has not verified"), "{error}");

    let second = cluster.join(2).await;
    assert!(first < second);
    wait_until(
        SHORT,
        "later candidate is admitted despite the first candidate's TCP failure",
        || async {
            let membership = raft.membership();
            (!membership.learners.contains(&first)
                && !membership.voters.contains(&first)
                && (membership.learners.contains(&second) || membership.voters.contains(&second)))
            .then_some(())
        },
    )
    .await;
    assert!(cluster.admin_of(0).machine(first).await.unwrap().eligible());

    cluster.heal_inbound_tcp(1);
    let voters = cluster.wait_voters(3).await;
    assert!(voters.contains(&first));
    assert!(voters.contains(&second));
    cluster.shutdown_all().await;
}
