//! Focused CON-009 witness: a member can reach a responsive, isolated old voter.
mod support;

use nabedra_container_apps::types::*;
use serde_json::{Value, json};
use std::time::{Duration, Instant};
use support::*;

#[tokio::test(flavor = "multi_thread", worker_threads = 8)]
#[ignore = "CON-009 stale voter witness"]
async fn stale_responsive_voter() {
    let mut c = Cluster::new(197).await;
    for _ in 0..4 {
        c.add_node(NodeOpts::default()).await;
    }
    c.init(0).await;
    for i in 1..4 {
        c.join(i).await;
    }
    c.wait_voters(3).await;
    let voters = c.voters().await;
    let member = (0..4)
        .find(|&i| !voters.contains(&c.nodes[i].id()))
        .unwrap();
    let old = c.leader().await;
    let others: Vec<_> = (0..4)
        .filter(|&i| voters.contains(&c.nodes[i].id()) && i != old)
        .collect();
    let admin = c.admin_of(old);
    for &i in std::iter::once(&old).chain(others.iter()) {
        admin
            .post(
                &format!("/v1/machines/{}:cordon", c.nodes[i].id()),
                Value::Null,
            )
            .await
            .unwrap();
    }
    let blueprint: Blueprint = serde_json::from_value(json!({"apps":[{"name":"stale","pods":[{"name":"p","image":"fixture/p:1","replicas":1,"resources":{"cpu":0.01,"memory":"8Mi"},"lifecycle":{"grace_period":"1s"}}]}]})).unwrap();
    admin.apply(&blueprint, None, None).await.unwrap();
    wait_for(
        Duration::from_secs(60),
        "member container running",
        || async {
            c.world
                .running_of("stale/p/")
                .iter()
                .any(|x| x.machine == member)
        },
    )
    .await;
    for &i in &others {
        c.partition_pair(old, i);
    }
    let fresh = c.admin_of(others[0]);
    let leader = wait_until(Duration::from_secs(20), "new leader", || async {
        let s = fresh.status().await.ok()?;
        let idx = c.idx_of(s.leader?)?;
        (idx != old).then_some(idx)
    })
    .await;
    let mut addresses = vec![c.nodes[old].advertise()];
    addresses.extend(others.iter().map(|&i| c.nodes[i].advertise()));
    nabedra_container_apps::cluster::store_voters(
        &c.nodes[member].node.as_ref().unwrap().local,
        &addresses,
    )
    .unwrap();
    let identity = &c.nodes[member].cluster().identity;
    let peer = Admin::tls_with_cert(
        c.nodes[old].advertise(),
        &identity.cert.cert_pem,
        &identity.cert.key_pem,
    );
    let path = format!(
        "/peer/v1/view?machine={}&cursor=0&base=0&sections=0&reach=0",
        c.nodes[member].id()
    );
    let stale: ViewDelta = peer
        .client
        .request("GET", &path, None, &[])
        .await
        .expect("isolated voter remains responsive");
    let t = Instant::now();
    c.admin_of(leader).delete("/v1/apps/stale").await.unwrap();
    let ack = Instant::now();
    let stale_after: ViewDelta = peer
        .client
        .request("GET", &path, None, &[])
        .await
        .expect("isolated voter remains responsive after delete");
    let old_allocation = stale_after
        .full
        .as_ref()
        .expect("full view from cursor zero")
        .allocations
        .iter()
        .find(|row| row.record.instance == InstanceId::new("stale", "p", 0))
        .expect("isolated old voter still serves the old allocation");
    assert_eq!(old_allocation.record.state, AllocationState::Active);
    wait_for(
        Duration::from_secs(31).saturating_sub(ack.elapsed()),
        "old member allocation removed while old voter remains responsive",
        || async {
            c.world
                .live_containers()
                .iter()
                .all(|x| !x.alloc().is_some_and(|id| id.starts_with("stale/p/")))
        },
    )
    .await;
    eprintln!(
        "CON-009 stale_view old={old} new={leader} member={member} old_cursor_before={} old_cursor_after={} old_allocation={:?} delete_ack_ms={} removed_after_ack_ms={} old_voter_reachable=true",
        stale.to,
        stale_after.to,
        old_allocation.record,
        ack.duration_since(t).as_millis(),
        ack.elapsed().as_millis()
    );
    for &i in &others {
        c.heal_pair(old, i);
    }
    c.shutdown_all().await;
}
