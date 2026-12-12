#![cfg(feature = "integration-faults")]

mod support;

use nabedra_container_apps::state::{RaftApplyEntry, StateStore};
use nabedra_container_apps::types::*;
use std::time::Duration;
use support::{Cluster, NodeOpts, wait_until};

const TYPES: &[&str] = &[
    event_type::ROUTE_CREATED,
    event_type::ROUTE_READY,
    event_type::ROUTE_FAILED,
    event_type::ROUTE_DELETED,
];

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn committed_route_events_follow_proxy_load_and_ready_loss() {
    let mut cluster = Cluster::new(67).await;
    cluster
        .add_node(NodeOpts {
            ingress: true,
            ..Default::default()
        })
        .await;
    for _ in 0..2 {
        cluster.add_node(NodeOpts::default()).await;
    }
    cluster.init(0).await;
    cluster.join(1).await;
    cluster.join(2).await;
    cluster.wait_voters(3).await;
    wait_until(
        Duration::from_secs(20),
        "ingress received route receipt capability",
        || async {
            cluster.nodes[0]
                .cluster()
                .view
                .current()?
                .extra
                .get("route_receipts_v1")?
                .as_bool()?
                .then_some(())
        },
    )
    .await;
    let admin = cluster.admin().await;
    let mut app = support::app("route-receipt", &[("pod", "fixture:image", 0, 0.1, "1Mi")]);
    app.pods[0].ports = vec![80];
    app.routes.push(Route {
        name: "www".into(),
        target: "pod:80".into(),
        domain: "receipt.test".into(),
        https: Https::Bool(false),
        ..Default::default()
    });
    let blueprint = Blueprint {
        apps: vec![app],
        ..Default::default()
    };
    admin.apply(&blueprint, None, None).await.unwrap();
    wait_until(
        Duration::from_secs(15),
        "empty route loaded into the proxy",
        || async {
            cluster.nodes[0]
                .proxy
                .route("www")?
                .upstreams
                .is_empty()
                .then_some(())
        },
    )
    .await;
    let read = || async {
        admin.events(0, TYPES).await.ok().map(|events| {
            events
                .into_iter()
                .filter(|event| {
                    // `route.ready` and `route.failed` follow v2.md §12.2 (`app_id`,
                    // `route_id`); `route.created` and `route.deleted` are 1.0.0 types
                    // outside the catalog and keep `app` and `route`.
                    if matches!(
                        event.event_type.as_str(),
                        event_type::ROUTE_CREATED | event_type::ROUTE_DELETED
                    ) {
                        event.data["app"] == "route-receipt" && event.data["route"] == "www"
                    } else {
                        event.data["app_id"] == "route-receipt" && event.data["route_id"] == "www"
                    }
                })
                .map(|event| event.event_type)
                .collect::<Vec<_>>()
        })
    };
    assert_eq!(read().await.unwrap(), [event_type::ROUTE_CREATED]);
    admin.scale("route-receipt", "pod", 1).await.unwrap();
    wait_until(
        Duration::from_secs(20),
        "missing route.ready after proxy loaded the serving route",
        || async {
            let current = read().await?;
            (current == [event_type::ROUTE_CREATED, event_type::ROUTE_READY]).then_some(())
        },
    )
    .await;
    assert!(
        !cluster.nodes[0]
            .proxy
            .route("www")
            .unwrap()
            .upstreams
            .is_empty()
    );
    let previous_version = cluster.nodes[0].cluster().view.current().unwrap()
        .extra["route_receipt_versions"]["route-receipt/www"].as_u64().unwrap();

    admin.scale("route-receipt", "pod", 0).await.unwrap();
    wait_until(
        Duration::from_secs(20),
        "missing route.failed after the last Ready upstream left",
        || async {
            let current = read().await?;
            (current
                == [
                    event_type::ROUTE_CREATED,
                    event_type::ROUTE_READY,
                    event_type::ROUTE_FAILED,
                ])
            .then_some(())
        },
    )
    .await;
    admin
        .delete("/v1/apps/route-receipt/routes/www")
        .await
        .unwrap();
    admin.apply(&blueprint, None, None).await.unwrap();
    admin.scale("route-receipt", "pod", 1).await.unwrap();
    let expected = [
        event_type::ROUTE_CREATED,
        event_type::ROUTE_READY,
        event_type::ROUTE_FAILED,
        event_type::ROUTE_DELETED,
        event_type::ROUTE_CREATED,
        event_type::ROUTE_READY,
    ];
    wait_until(
        Duration::from_secs(20),
        "recreated route did not get its own ready edge",
        || async { (read().await? == expected).then_some(()) },
    )
    .await;

    let ingress = cluster.nodes[0].id();
    let leader = cluster.leader().await;
    let temp = tempfile::tempdir().unwrap();
    let snapshot = temp.path().join("routes.db");
    let reader = rusqlite::Connection::open(cluster.nodes[leader].cfg.state_db()).unwrap();
    reader.busy_timeout(Duration::from_secs(5)).unwrap();
    reader
        .execute("VACUUM INTO ?1", [snapshot.to_str().unwrap()])
        .unwrap();
    drop(reader);
    cluster.shutdown_all().await;

    let store = StateStore::open(&snapshot).unwrap();
    let current_version = store
        .reader()
        .resource(Kind::Route, Some("route-receipt"), "www")
        .unwrap()
        .unwrap()
        .version;
    assert_ne!(previous_version, current_version);
    let idx = store.reader().applied() + 1;
    let old = Command::RecordRouteReady {
        machine: ingress,
        route: RouteReadyReceipt {
            app: "route-receipt".into(),
            route: "www".into(),
            version: previous_version,
        },
    };
    let replay = store
        .apply_raft_entries(&[RaftApplyEntry {
            idx,
            term: 99,
            membership_idx: None,
            entry: Entry {
                at: now_ms(),
                idempotency: None,
                command: old,
            },
        }])
        .unwrap();
    assert!(matches!(replay.as_slice(), [Ok(Outcome::Ignored)]));
}
