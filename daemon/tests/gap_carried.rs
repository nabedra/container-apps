//! Gap tests of the carried-over 1.0.0 launch-blocker records (tester U6, 1.1.0): the pass
//! criteria no existing test shows, through the public `/v2` API on in-process clusters (real
//! Raft, SWIM, SQLite and API per node; Docker, the host network and Caddy are the behavioural
//! fakes of `support/fakes.rs`). One test per behaviour, named after the record id. Each test
//! says which criteria it shows and names its negative control. Coverage map:
//! `notes/coverage/u6-carried.md`.
//!
//! Run: `cargo test --locked --features integration-faults,legacy-v1 --test gap_carried`
//! (`legacy-v1` only so the harness compiles the same as the other files; nothing here calls
//! a `/v1` path).
//!
//! Address lanes: the lanes of `support/v2_connections_webhooks.rs` (test ids 90..=97), at
//! most four clusters at a time (DECISIONS 23).

#[path = "support/v2_autoscaling.rs"]
mod asc;
#[path = "support/v2_capacity.rs"]
mod cap;
#[path = "support/v2_crons.rs"]
mod crons;
#[path = "support/v2_connections_webhooks.rs"]
mod cw;
#[path = "support/gap_carried.rs"]
mod gc;
#[path = "support/v2_handlers.rs"]
mod hh;
#[path = "support/v2_machines.rs"]
mod mach;
mod support;
#[path = "support/v2_volumes.rs"]
mod vol;

use cw::*;
use gc::*;
use nabedra_container_apps::types::{
    Command, ImageDigest, InstanceId, InstanceStatus, MachineId, Outcome, ResolvedRoute,
};
use serde_json::{Value, json};
use std::collections::BTreeSet;
use std::time::{Duration, Instant};
use support::cluster::{LONG, NodeOpts};
use support::v2::*;
use support::{Cluster, Rng, db, wait_until};

// ═════════════════════════════════════════ COR-079 ═════════════════════════════════════════

/// COR-079 (in-process part): a `Route(domain, path)` with `https=False` of two apps on one
/// domain (`/` and `/api`) is loaded into the proxy of every ingress machine (the init machine
/// and one joined `--ingress`) and into no other; the rendered `:80` configuration sends `/`,
/// `/about`, `/apix` to `web` and `/api`, `/api/v1/items` to `api`, to a ready pod of the app
/// on its `PodSpec.port`, with no rewrite of the path (200 requests per ingress machine, 20 for
/// each of the five paths). Not shown here (live only, `scripts/live/run.sh` has no routed
/// request step): that Caddy itself, which reads this configuration, answers on port 80.
/// Negative controls: the same 200 requests against a configuration without the `/api` route
/// miss 40; against the third machine, which loaded nothing, all 200 are answered by nobody; and
/// the record's own, "a variant that configures the ingress proxy on the init machine only must
/// fail 100 requests": the same check over the two ingress machines, given a cluster view in
/// which only the init machine's proxy holds the route, fails the 100 requests sent to the
/// other ingress machine (and none of the init machine's), while on the real view it fails none.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor079_route_is_loaded_on_every_ingress_machine_and_only_there() {
    let mut env = Env::new(0, 1, None).await;
    let ingress = env
        .c
        .add_node(NodeOpts {
            ingress: true,
            ..Default::default()
        })
        .await;
    env.c.join(ingress).await;
    let plain = env.c.add_node(NodeOpts::default()).await;
    env.c.join(plain).await;
    env.c.wait_voters(3).await;
    assert!(env.c.nodes[ingress].cfg.ingress);
    assert!(!env.c.nodes[plain].cfg.ingress);

    let api = env.api();
    let route = |path: &str| json!([{"domain": "shop.test", "path": path, "https": false}]);
    let web = net_app("web", 8080, None, 2)
        .set("routes", route("/"))
        .build();
    let apid = net_app("api", 8081, None, 2)
        .set("routes", route("/api"))
        .build();
    api.deploy_batch(vec![web, apid]).await.ok();
    let pods = wait_pods(&env, &[("web", 2), ("api", 2)], true).await;
    let upstreams = |app: &str, port: u16| -> BTreeSet<String> {
        pods.iter()
            .filter(|p| p.app == app && p.ready)
            .map(|p| format!("{}:{port}", p.ip))
            .collect()
    };
    let (web_up, api_up) = (upstreams("web", 8080), upstreams("api", 8081));
    assert_eq!((web_up.len(), api_up.len()), (2, 2));

    // Every ingress machine loads both routes with the two ready pods of each app.
    for node in [0, ingress] {
        let proxy = env.c.nodes[node].proxy.clone();
        wait_until(LONG, &format!("node {node} loads both routes"), || {
            let proxy = proxy.clone();
            let (web_up, api_up) = (web_up.clone(), api_up.clone());
            async move {
                let routes = proxy.last_routes();
                let got = |app: &str| -> BTreeSet<String> {
                    routes
                        .iter()
                        .filter(|r| r.app == app)
                        .flat_map(|r| r.upstreams.iter().map(|u| u.to_string()))
                        .collect()
                };
                (got("web") == web_up && got("api") == api_up).then_some(())
            }
        })
        .await;
    }
    // Give a machine that wrongly serves routes time to show it.
    tokio::time::sleep(Duration::from_millis(1500)).await;
    assert!(
        env.c.nodes[plain].proxy.loads.lock().unwrap().is_empty(),
        "the machine without --ingress loaded a route set: {:?}",
        env.c.nodes[plain].proxy.loads.lock().unwrap().last()
    );

    let cases: [(&str, &str); 5] = [
        ("/", "web"),
        ("/about", "web"),
        ("/api", "api"),
        ("/api/v1/items", "api"),
        ("/apix", "web"),
    ];
    // Requests sent to a configuration: how many reached the expected app.
    let run = |cfg: &Value, hosts: &Hosts| -> usize {
        let mut right = 0;
        for (path, want) in cases {
            for i in 0..20 {
                if let Served::Upstream(ups) = serve(cfg, hosts, "shop.test", path) {
                    if ups.is_empty() {
                        continue;
                    }
                    let dial = &ups[i % ups.len()];
                    let set = if want == "web" { &web_up } else { &api_up };
                    if set.contains(dial) {
                        right += 1;
                    }
                }
            }
        }
        right
    };
    for node in [0, ingress] {
        let routes = env.c.nodes[node].proxy.last_routes();
        let cfg = nabedra_container_apps::proxy::render(&routes);
        // The pods are in the resolver's hosts file (what the daemon wrote for this proxy), the
        // rendered configuration holds each route's upstream name and port only.
        let hosts = hosts_of(&routes);
        assert_eq!(
            run(&cfg, &hosts),
            100,
            "node {node}: 100 requests per ingress machine"
        );
        // Port 80 server, plain HTTP only, no rewrite of the path.
        assert_eq!(
            cfg["apps"]["http"]["servers"]["nca_http"]["listen"],
            json!([":80"])
        );
        assert!(
            !cfg.to_string().contains("rewrite") && !cfg.to_string().contains("strip_path"),
            "the path must be forwarded unchanged: {cfg}"
        );
        // A route for another host is not served (the 404 of the catch-all).
        assert_eq!(serve(&cfg, &hosts, "other.test", "/"), Served::Status(404));

        // Negative control 1: without the `/api` route 40 of the 100 requests go elsewhere.
        let without_api: Vec<ResolvedRoute> =
            routes.iter().filter(|r| r.app != "api").cloned().collect();
        let broken = nabedra_container_apps::proxy::render(&without_api);
        assert_eq!(
            run(&broken, &hosts_of(&without_api)),
            60,
            "the check can fail: /api and /api/v1/items miss"
        );
    }
    // Negative control 2: the machine without ingress serves nothing (no configuration).
    assert_eq!(run(&Value::Null, &Hosts::new()), 0);
    assert_eq!(
        serve(&Value::Null, &Hosts::new(), "shop.test", "/"),
        Served::Nothing
    );

    // Negative control 3 (the record's: "a variant that configures the ingress proxy on the init
    // machine only must fail 100 requests", decision 73). The same check, over the cluster's two
    // ingress machines, 100 requests each, 200 in all: `failed` counts the requests that did not
    // reach the expected app on the machine's own proxy, as that proxy stands in the view given.
    // A proxy that loaded nothing has no configuration, so nothing listens on its port 80.
    let failed = |only_init: bool| -> usize {
        [0, ingress]
            .into_iter()
            .map(|node| {
                let proxy = &env.c.nodes[node].proxy;
                let loaded = !proxy.loads.lock().unwrap().is_empty();
                if (only_init && node != 0) || !loaded {
                    100 - run(&Value::Null, &Hosts::new())
                } else {
                    let routes = proxy.last_routes();
                    100 - run(
                        &nabedra_container_apps::proxy::render(&routes),
                        &hosts_of(&routes),
                    )
                }
            })
            .sum()
    };
    // The cluster as it is: every one of the 200 requests reaches its app.
    assert_eq!(failed(false), 0, "the real cluster fails requests");
    // The variant: only the init machine's proxy holds the route; the other ingress machine's 100
    // requests fail, and the init machine's 100 do not.
    assert_eq!(
        failed(true),
        100,
        "a cluster whose ingress proxy is configured on the init machine only must fail 100 requests"
    );
    env.shutdown().await;
}

// ═════════════════════════════════════════ EDGE-003 ═════════════════════════════════════════

fn init_body(name: &str, advertise: std::net::SocketAddr) -> Value {
    json!({"name": name, "advertise": advertise, "pod_cidr": "100.64.0.0/10",
           "machine_prefix": 24, "restore": null, "restore_authority": null,
           "admin_sans": []})
}

fn join_body(
    peer: std::net::SocketAddr,
    token: &str,
    ingress: bool,
    advertise: Option<std::net::SocketAddr>,
) -> Value {
    json!({"peer": peer, "token": token, "ingress": ingress, "advertise": advertise,
           "reserve": {"cpu": null, "memory": null, "disk": null}, "admin_sans": []})
}

/// Everything EDGE-003 says must stay as it was.
#[derive(Debug, PartialEq)]
struct Held {
    files: std::collections::BTreeMap<String, String>,
    config: Option<String>,
    status: Value,
    tokens: Vec<Value>,
    containers: BTreeSet<String>,
    revision: u64,
}

async fn held(env: &Env, node: usize) -> Held {
    let api = env.v2(node);
    let local = V2::node_local(&env.c, node)
        .get("/v2/local/status")
        .await
        .ok();
    let mut tokens = api.list_all("/v2/tokens", &[]).await;
    tokens.sort_by_key(|t| t["id"].to_string());
    Held {
        files: file_digests(&env.c.nodes[node].cfg.tls_dir()),
        config: file_digest(&env.c.nodes[node].cfg.config_path),
        status: json!({"machine": local["machine"], "cluster_id": local["cluster_id"],
                       "initialised": local["initialised"], "voter": local["voter"]}),
        tokens,
        containers: env.c.world.running().into_iter().map(|c| c.id).collect(),
        revision: api.revision().await,
    }
}

/// EDGE-003 (in-process part): `nca init` and `nca join` on a machine that already belongs to
/// a cluster are refused with a message that names its cluster, whichever token is offered (a
/// fresh single-use token of its own cluster, a token of another cluster) and whichever flags
/// are passed (`--ingress`, `--advertise`, a restore path): through the local socket and
/// through the real `nca` binary (exit non-zero). Nothing changes: the digest of every file
/// under `tls/` and of `config.json`, the cluster and machine id, the voter flag, every token
/// row (`uses_left` included), the running container ids and the cluster revision are equal
/// before and after. Not shown here (live only, no step in `scripts/live/run.sh`): the three-VM
/// run with a real second cluster and `/etc/nca` files.
/// Negative control: the very same init body sent to an enrolled-nowhere node is accepted and
/// names a different cluster, so the refusal is the enrolment check and not the body, and the
/// cluster-id comparison can differ.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge003_init_and_join_on_an_enrolled_machine_are_refused() {
    let env = Env::new(1, 3, None).await;
    let other = Env::new(2, 1, None).await;
    let api = env.api();
    api.deploy(net_app("web", 8080, None, 2)).await.ok();
    wait_pods(&env, &[("web", 2)], true).await;

    let cluster_id = V2::node_local(&env.c, 0).get("/v2/local/status").await.ok()["cluster_id"]
        .as_str()
        .unwrap()
        .to_string();
    let other_id = V2::node_local(&other.c, 0)
        .get("/v2/local/status")
        .await
        .ok()["cluster_id"]
        .as_str()
        .unwrap()
        .to_string();
    assert_ne!(cluster_id, other_id);

    // Fresh single-use tokens: one of the machine's own cluster, one of the other cluster.
    let own = api
        .create_token("join-as-controller", Some(600_000), Some(1))
        .await;
    let foreign = other
        .api()
        .create_token("join-as-controller", Some(600_000), Some(1))
        .await;
    assert_eq!(own.json["uses_left"], json!(1));

    let home = tempfile::tempdir().unwrap();
    let before = (
        held(&env, 0).await,
        held(&env, 1).await,
        held(&other, 0).await,
    );
    let peer_own = env.c.nodes[2].advertise();
    let peer_other = other.c.nodes[0].advertise();

    // The initialised machine (node 0) and a machine enrolled by join (node 1).
    for node in [0usize, 1] {
        let local = V2::node_local(&env.c, node);
        let sock = env.c.nodes[node].cfg.socket_path.clone();
        let adv = env.c.nodes[node].advertise();
        // init: with a plain body, with a restore path (a "restored" machine is not a blank one)
        let mut restore = init_body("other", adv);
        restore["restore"] = json!("/nonexistent/backup.db");
        for (what, body) in [
            ("init", init_body("other", adv)),
            ("init --restore", restore),
        ] {
            let r = local.post("/v2/local/init", body).await;
            let e = r
                .error()
                .unwrap_or_else(|| panic!("{what} on node {node}: {}", r.summary()));
            assert_eq!(e.code, "conflict", "{what} on node {node}: {}", r.summary());
            assert!(
                e.message.contains(&cluster_id),
                "{what} on node {node} names its cluster: {}",
                e.message
            );
        }
        // join: own token and the other cluster's token, with and without flags.
        for (what, peer, token, ingress, advertise) in [
            ("join own token", peer_own, &own.value, false, None),
            (
                "join own token --ingress",
                peer_own,
                &own.value,
                true,
                Some(adv),
            ),
            (
                "join foreign token",
                peer_other,
                &foreign.value,
                false,
                None,
            ),
            (
                "join foreign token --ingress",
                peer_other,
                &foreign.value,
                true,
                Some(adv),
            ),
        ] {
            let r = local
                .post("/v2/local/join", join_body(peer, token, ingress, advertise))
                .await;
            let e = r
                .error()
                .unwrap_or_else(|| panic!("{what} on node {node}: {}", r.summary()));
            assert_eq!(e.code, "conflict", "{what} on node {node}: {}", r.summary());
            assert!(
                e.message.contains(&cluster_id),
                "{what} on node {node} names its cluster: {}",
                e.message
            );
            assert!(!e.message.contains(&other_id));
        }
        // The same through the real binary: non-zero exit, the cluster named, nothing printed
        // as success.
        let init = nca(
            &sock,
            home.path(),
            &["init", "--name", "other", "--advertise", &adv.to_string()],
            None,
        )
        .await;
        assert_ne!(init.code, 0, "nca init on node {node}: {init:?}");
        assert!(
            init.err.contains(&cluster_id),
            "nca init names the cluster: {init:?}"
        );
        assert!(!init.out.contains("initialised cluster"), "{init:?}");
        for (what, peer, token, extra) in [
            ("own", peer_own, &own.value, None),
            ("own --ingress", peer_own, &own.value, Some("--ingress")),
            ("foreign", peer_other, &foreign.value, None),
            (
                "foreign --ingress",
                peer_other,
                &foreign.value,
                Some("--ingress"),
            ),
        ] {
            let peer = peer.to_string();
            let mut args = vec!["join", "--peer", peer.as_str(), "--token-stdin"];
            args.extend(extra);
            let r = nca(&sock, home.path(), &args, Some(&format!("{token}\n"))).await;
            assert_ne!(r.code, 0, "nca join {what} on node {node}: {r:?}");
            assert!(
                r.err.contains(&cluster_id),
                "nca join {what} names the cluster: {r:?}"
            );
            assert!(!r.out.contains("joined as machine"), "{r:?}");
        }
    }
    // Let a wrongly started second group, or a token charge, show itself.
    tokio::time::sleep(Duration::from_millis(1500)).await;
    let after = (
        held(&env, 0).await,
        held(&env, 1).await,
        held(&other, 0).await,
    );
    assert_eq!(
        before.0.files, after.0.files,
        "tls files of the initialised machine"
    );
    assert_eq!(
        before.1.files, after.1.files,
        "tls files of the joined machine"
    );
    assert_eq!(before.0.config, after.0.config);
    assert_eq!(before.1.config, after.1.config);
    assert_eq!(before.0.status, after.0.status);
    assert_eq!(before.1.status, after.1.status);
    assert_eq!(before.2.status, after.2.status);
    assert_eq!(
        before.2.tokens, after.2.tokens,
        "no use of the foreign token was charged"
    );
    assert_eq!(
        before.0.containers, after.0.containers,
        "running containers keep running"
    );
    assert!(
        !before.0.containers.is_empty(),
        "the precondition: containers run"
    );
    assert_eq!(before.0.revision, after.0.revision);
    // The own token's use is still there (only its uses_left matters, not other rows).
    let tok_after = after
        .0
        .tokens
        .iter()
        .find(|t| t["id"] == json!(own.id))
        .unwrap();
    assert_eq!(
        tok_after["uses_left"],
        json!(1),
        "own token not charged: {tok_after}"
    );
    let tok_foreign = after
        .2
        .tokens
        .iter()
        .find(|t| t["id"] == json!(foreign.id))
        .unwrap();
    assert_eq!(tok_foreign["uses_left"], json!(1));

    // Negative control: a node that belongs to no cluster accepts the same init body.
    let mut env = env;
    let blank = env.c.add_node(NodeOpts::default()).await;
    env.c.start(blank).await;
    let r = V2::node_local(&env.c, blank)
        .post(
            "/v2/local/init",
            init_body("other", env.c.nodes[blank].advertise()),
        )
        .await;
    let fresh = r.ok();
    assert_ne!(
        fresh["cluster_id"].as_str().unwrap(),
        cluster_id,
        "an init that is accepted names another cluster, which the comparison would catch"
    );
    other.shutdown().await;
    env.shutdown().await;
}

// ═════════════════════════════════════════ RES-007 ═════════════════════════════════════════

fn names_any(set: &nabedra_container_apps::types::PolicySet, ips: &[std::net::Ipv4Addr]) -> bool {
    set.allow
        .iter()
        .any(|r| r.from.iter().chain(&r.to).any(|a| ips.contains(a)))
}

/// RES-007 (in-process part): after the `Connection` that names an app is removed and then the
/// app is removed, on every machine within 5 s of the removal that concerns it: `web.internal`
/// is gone from the resolver table, the ingress machine's loaded route set holds no route of
/// the app, and no rule of any machine's firewall rule set names an address of its pods (the
/// connection's flow web -> db is dropped within 5 s of the connection's removal); within the
/// 60 s bound no overlay peer remains on any machine (the apps left, `db` on one machine, hold
/// nothing that needs a route). Precondition (non-vacuous): `web` has 3 pods on 3 machines, a
/// connection to `db` on one machine, a route; every item is present on the machines that host
/// or reach it before. Not shown here (live only; `scripts/live/run.sh` has no RES-007 step):
/// real nftables rules, real kernel routes and neighbours, the pods exiting on SIGTERM, and Caddy's
/// own config. Negative control: the same snapshot function before the removals finds every
/// item, so a build that skips a reload would still show it afterwards.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn res007_app_delete_leaves_no_network_orphans() {
    let env = Env::new(3, 3, None).await;
    let api = env.api();
    let web = net_app("web", 8080, None, 3)
        .set(
            "routes",
            json!([{"domain": "web.test", "path": "/", "https": false}]),
        )
        .build();
    api.deploy_batch(vec![web, net_app("db", 5432, None, 1).build()])
        .await
        .ok();
    let pods = wait_pods(&env, &[("web", 3), ("db", 1)], true).await;
    let web_nodes: BTreeSet<usize> = pods
        .iter()
        .filter(|p| p.app == "web")
        .map(|p| p.node)
        .collect();
    assert_eq!(web_nodes.len(), 3, "one web pod per machine: {pods:?}");
    let web_ips: Vec<_> = pods
        .iter()
        .filter(|p| p.app == "web")
        .map(|p| p.ip)
        .collect();
    let db = pods.iter().find(|p| p.app == "db").unwrap().clone();
    let conn = conn_json("web", "db", "tcp", false);
    api.conn_put(conn.clone()).await.ok();
    let conn_id = derived_connection_id(&conn);
    let c = &env.c;

    // The snapshot of one machine: (dns names of web, route of web loaded, a rule names web,
    // overlay peers).
    let snap = |node: usize| {
        let dns = dns_table(c, node).contains_key("web.internal");
        let route = c.nodes[node]
            .proxy
            .last_routes()
            .iter()
            .any(|r| r.app == "web");
        let rule = policy_of(c, node).is_some_and(|p| names_any(&p, &web_ips));
        let peers = c.nodes[node]
            .net
            .last_peers()
            .map(|(_, p)| p.len())
            .unwrap_or(0);
        (dns, route, rule, peers)
    };
    // Every item present before (and the flow web -> db admitted on the web pod's machine).
    wait_until(LONG, "every network item of web is present", || {
        let snap = &snap;
        let (web_nodes, web_ips, db) = (web_nodes.clone(), web_ips.clone(), db.clone());
        async move {
            let ok = web_nodes.iter().all(|n| {
                let s = snap(*n);
                s.0 && s.2 && s.3 > 0
            }) && snap(0).1
                && web_ips
                    .iter()
                    .all(|ip| pods_ip_flow(c, &web_nodes, *ip, db.ip));
            ok.then_some(())
        }
    })
    .await;
    assert!(
        c.nodes[0]
            .proxy
            .last_routes()
            .iter()
            .any(|r| r.app == "web" && r.upstreams.len() == 3),
        "the route answers with 3 ready upstreams before"
    );

    // 1. Remove the connection: the flow web -> db is dropped within 5 s.
    api.conn_remove(&conn_id).await.ok();
    let t = Instant::now();
    wait_until(
        Duration::from_secs(5),
        "the flow web -> db is dropped",
        || async {
            web_ips
                .iter()
                .all(|ip| !pods_ip_flow(c, &web_nodes, *ip, db.ip))
                .then_some(())
        },
    )
    .await;
    eprintln!("RES-007 connection rule gone after {:?}", t.elapsed());

    // 2. Remove the app: DNS, route and rules within 5 s; overlay entries within the bound.
    api.remove_app("web").await.ok();
    let t = Instant::now();
    wait_until(
        Duration::from_secs(5),
        "dns, route and rules of web are gone",
        || async {
            (0..3)
                .all(|n| {
                    let s = snap(n);
                    !s.0 && !s.1 && !s.2
                })
                .then_some(())
        },
    )
    .await;
    eprintln!("RES-007 dns/route/rules gone after {:?}", t.elapsed());
    wait_until(
        Duration::from_secs(60),
        "no overlay peer is left",
        || async { (0..3).all(|n| snap(n).3 == 0).then_some(()) },
    )
    .await;
    eprintln!("RES-007 overlay entries gone after {:?}", t.elapsed());
    // Nothing of web remains in the cluster or the fake Docker.
    assert!(api.get_app("web").await.status == 404);
    wait_until(LONG, "no web container is left", || async {
        c.world.running_of("web/").is_empty().then_some(())
    })
    .await;
    // db is untouched.
    assert!(dns_table(c, db.node).contains_key("db.internal"));
    env.shutdown().await;
}

/// Whether the newest rule set of the machine hosting `src` admits `src -> dst:5432` (tcp).
fn pods_ip_flow(
    c: &support::cluster::Cluster,
    nodes: &BTreeSet<usize>,
    src: std::net::Ipv4Addr,
    dst: std::net::Ipv4Addr,
) -> bool {
    nodes.iter().any(|n| {
        policy_of(c, *n).is_some_and(|p| {
            admits(
                &p,
                src,
                dst,
                5432,
                nabedra_container_apps::types::Protocol::Tcp,
            )
        })
    })
}

// ═════════════════════════════════════════ seeded trials ═════════════════════════════════════════

/// One seed: its number, the violations it found, and a line for the run log.
type Trial = (u64, Vec<String>, String);

macro_rules! chk {
    ($v:expr, $c:expr, $($a:tt)*) => {
        if !$c {
            $v.push(format!($($a)*));
        }
    };
}

/// A booted cluster of `n` nodes on loopback range `127.<id>`: node 0 inits, the rest join
/// (the first three are the voters, then standbys, then workers).
async fn boot(id: u8, n: usize) -> Cluster {
    let mut cluster = Cluster::new(id).await;
    for _ in 0..n {
        cluster.add_node(NodeOpts::default()).await;
    }
    cluster.init(0).await;
    for i in 1..n {
        cluster.join(i).await;
    }
    cluster.wait_voters(3).await;
    cluster
}

/// Runs `trial(seed)` for seeds `0..seeds` in batches of `par` clusters; prints each result and
/// returns the violations. A panicking trial is a violation. The seeds are chosen by the caller
/// (`count(..)` or `part_range(..)`: the record's count under `NCA_FULL=1`).
async fn run_seeds<F, Fut>(
    name: &str,
    par: u64,
    seeds: std::ops::Range<u64>,
    trial: F,
) -> Vec<String>
where
    F: Fn(u64) -> Fut,
    Fut: std::future::Future<Output = Trial> + Send + 'static,
{
    let mut bad = Vec::new();
    let mut ok = 0;
    let t0 = Instant::now();
    let mut s = seeds.start;
    let (first, seeds) = (seeds.start, seeds.end);
    let _ = first;
    while s < seeds {
        let end = (s + par).min(seeds);
        let tasks: Vec<_> = (s..end).map(|x| (x, tokio::spawn(trial(x)))).collect();
        for (x, t) in tasks {
            match t.await {
                Ok((seed, v, info)) => {
                    eprintln!("{name} seed={seed} violations={} {info}", v.len());
                    if v.is_empty() {
                        ok += 1;
                    }
                    for m in v {
                        eprintln!("{name} VIOLATION seed={seed}: {m}");
                        bad.push(format!("seed {seed}: {m}"));
                    }
                }
                Err(e) => {
                    eprintln!("{name} PANIC seed={x}: {e}");
                    bad.push(format!("seed {x}: trial panicked: {e}"));
                }
            }
        }
        s = end;
    }
    eprintln!(
        "{name} TOTAL seeds={} (from {first}) clean_seeds={ok} violations={} wall_s={:.0}",
        seeds - first,
        bad.len(),
        t0.elapsed().as_secs_f32()
    );
    bad
}

fn q(path: &std::path::Path, sql: &str) -> Vec<Vec<String>> {
    db::rows(path, sql).unwrap_or_default()
}

fn q1(path: &std::path::Path, sql: &str) -> Option<String> {
    q(path, sql)
        .into_iter()
        .next()
        .and_then(|r| r.into_iter().next())
        .map(|s| s.trim_matches('\'').to_string())
}

fn qn(path: &std::path::Path, sql: &str) -> i64 {
    q1(path, sql).and_then(|s| s.parse().ok()).unwrap_or(-1)
}

/// Proposes `cmd` through node `node`'s Raft handle. Returns (description, effective):
/// effective means the state machine committed a change (an `Ignored` or any error is not).
async fn deliver(c: &Cluster, node: usize, cmd: Command) -> (String, bool) {
    let Some(raft) = c.nodes[node].cluster().raft.as_ref() else {
        return ("no-raft".into(), false);
    };
    match tokio::time::timeout(Duration::from_secs(10), raft.propose(cmd, None)).await {
        Err(_) => ("timeout".into(), false),
        Ok(Err(e)) => (format!("rejected({:?})", e.code), false),
        Ok(Ok(Err(e))) => (
            format!(
                "rejected({:?}: {})",
                e.code,
                e.message.chars().take(70).collect::<String>()
            ),
            false,
        ),
        Ok(Ok(Ok(Outcome::Ignored))) => ("ignored".into(), false),
        Ok(Ok(Ok(o))) => (format!("EFFECTIVE({o:?})"), true),
    }
}

fn live_of(c: &Cluster, prefix: &str) -> Vec<support::FakeContainer> {
    c.world
        .live_containers()
        .into_iter()
        .filter(|k| k.alloc().is_some_and(|a| a.starts_with(prefix)))
        .collect()
}

// ═════════════════════════════════════════ CON-009 ═════════════════════════════════════════

/// A pod of app `d`: `image`, 6 slots, HTTP health on `/h` (the fake answers per digest).
fn con009_app(image: &str, scale: u32) -> Value {
    app_json("d")
        .image(image)
        .scale(scale)
        .cpu(0.01)
        .memory(16 << 20)
        .health("/h")
        .build()
}

/// One seed of CON-009 through `/v2`: 3 voters, 1 standby and 2 workers; app `d` of 6 pods
/// rolled to an image whose pods never become ready (the rollout stays in flight with a surge
/// pod placed); the removal races a redeploy with another `scale` and a restart; two
/// new-generation placements and a late status report a scheduler pass computed are delivered
/// after the removal; the app is deployed again and a stale scale and the second held placement
/// arrive after that.
async fn trial_con009(seed: u64) -> Trial {
    let mut v = Vec::new();
    let mut rng = Rng::new(seed);
    let mut c = boot(120 + (seed % 50) as u8, 6).await;
    let world = c.world.clone();
    let voters: Vec<usize> = {
        let ids = c.voters().await;
        ids.iter().filter_map(|id| c.idx_of(*id)).collect()
    };
    assert_eq!(voters.len(), 3);
    let admin = admin_credential(&c);
    let api = |i: usize| V2::node_tls(&c, i, Some(&admin));
    let a0 = api(voters[0]);
    let d1 = a0.deploy(con009_app("fixture/p:1", 6)).await.ok();
    a0.wait_ready(&cw::dep_id(&d1), Duration::from_secs(120))
        .await;
    // The rollout: the new generation's pods are never ready, so it stays mid-way.
    let digest2 = world.resolve("docker.io/fixture/p:2");
    world.set_healthy(&digest2, false);
    a0.deploy(con009_app("fixture/p:2", 6)).await.ok();
    wait_until(Duration::from_secs(60), "the surge pod is placed", || {
        let w = world.clone();
        async move { (w.running_of("d/main/").len() >= 7).then_some(()) }
    })
    .await;
    tokio::time::sleep(Duration::from_millis(rng.below(200))).await;
    let leader = c.leader().await;
    let dbp = c.nodes[leader].cfg.state_db();
    let gen2 = qn(
        &dbp,
        "SELECT generation FROM resource WHERE kind='pod' AND app='d' AND name='main'",
    ) as u64;
    let digest2_row = q1(
        &dbp,
        "SELECT digest FROM allocation WHERE instance LIKE 'd/main/%' ORDER BY generation DESC LIMIT 1",
    )
    .unwrap_or_default();
    let observed_before_delete = db::applied(&dbp).unwrap_or(0) as u64;
    let old = q(
        &dbp,
        "SELECT instance, generation, machine, allocated_at FROM allocation WHERE instance = 'd/main/0' ORDER BY generation LIMIT 1",
    );
    assert!(!old.is_empty(), "slot 0 has an allocation row");
    let (old_gen, old_machine, old_at) = (
        old[0][1].parse::<u64>().unwrap(),
        old[0][2].trim_matches('\'').parse::<MachineId>().unwrap(),
        old[0][3].parse::<u64>().unwrap(),
    );
    let m = |i: usize| c.nodes[i].id();
    // Two new-generation placements held back (delivered only after the removal): slot 6 (the
    // scale in flight) and slot 0.
    let held1 = Command::Allocate {
        instance: InstanceId::new("d", "main", 6),
        machine: m(voters[1]),
        generation: gen2,
        digest: ImageDigest(digest2_row.clone()),
    };
    let held2 = Command::Allocate {
        instance: InstanceId::new("d", "main", 0),
        machine: m(voters[2]),
        generation: gen2,
        digest: ImageDigest(digest2_row.clone()),
    };
    let late_status = Command::RecordStatus {
        instance: InstanceId::new("d", "main", 0),
        generation: old_gen,
        machine: old_machine,
        allocated_at: old_at,
        status: InstanceStatus::Failed,
    };
    // The removal races a redeploy with another `scale` (refused when the removal commits first:
    // it carries the revision it saw) and a restart.
    let rev = a0.revision().await;
    let (ds, dr, dd) = (rng.below(25), rng.below(25), rng.below(70));
    let (a1, a2, ad) = (api(voters[1]), api(voters[2]), api(voters[0]));
    let t_del = Instant::now();
    let (r_scale, r_restart, (r_del, ack, at_ack, delete_index, running_at_ack)) = tokio::join!(
        async {
            tokio::time::sleep(Duration::from_millis(ds)).await;
            a1.call("PUT", "/v2/apps/d")
                .json(con009_app("fixture/p:2", 8))
                .if_match(rev)
                .send()
                .await
        },
        async {
            tokio::time::sleep(Duration::from_millis(dr)).await;
            a2.app_action("d", "restart").await
        },
        async {
            tokio::time::sleep(Duration::from_millis(dd)).await;
            let result = ad.remove_app("d").await;
            let ack = Instant::now();
            let rows = db::rows(&dbp, "SELECT instance, generation, allocated_at, state, changed_at FROM allocation WHERE instance LIKE 'd/main/%' ORDER BY instance, generation").unwrap();
            let index = db::rows(
                &dbp,
                "SELECT value FROM state_meta WHERE key='workload_deleted/pod/d/main'",
            )
            .unwrap();
            let running = live_of(&c, "d/main/")
                .into_iter()
                .filter(|k| k.running())
                .count();
            (result, ack, rows, index, running)
        }
    );
    let _ = (t_del, running_at_ack);
    chk!(v, r_del.is_success(), "removal failed: {}", r_del.summary());
    chk!(
        v,
        r_scale.is_success()
            || matches!(
                r_scale.error().map(|e| e.code).as_deref(),
                Some("conflict" | "unavailable" | "unknown_outcome")
            ),
        "racing redeploy: {}",
        r_scale.summary()
    );
    // A race call may meet an election of the loaded harness (`unavailable`, `unknown_outcome`);
    // the removal itself may not.
    chk!(
        v,
        r_restart.is_success()
            || matches!(
                r_restart.error().map(|e| e.code).as_deref(),
                Some("not_found" | "conflict" | "unavailable" | "unknown_outcome")
            ),
        "racing restart: {}",
        r_restart.summary()
    );
    chk!(
        v,
        !at_ack.is_empty() && at_ack.iter().all(|r| r[3] == "'stopping'"),
        "every allocation has a stop intent at the removal's acknowledgement: {at_ack:?}"
    );
    let deleted_at = delete_index
        .first()
        .and_then(|r| r[0].parse::<i64>().ok())
        .unwrap_or(-1);
    chk!(
        v,
        deleted_at > 0
            && at_ack.iter().any(|r| r[4].parse::<i64>() == Ok(deleted_at))
            && at_ack
                .iter()
                .all(|r| r[4].parse::<i64>().is_ok_and(|idx| idx <= deleted_at)),
        "stop intents are committed at the removal's index {deleted_at}: {at_ack:?}"
    );
    // Late entries after the removal.
    let (o1, e1) = deliver(&c, voters[1], held1).await;
    let (os1, es1) = deliver(&c, voters[2], late_status.clone()).await;
    chk!(
        v,
        !e1 && o1.starts_with("rejected("),
        "held placement 1 took effect or was not rejected after the removal: {o1}"
    );
    chk!(v, !es1, "late status report took effect: {os1}");
    // Requests for the app afterwards are `not_found` through every controller.
    for (i, node) in voters.iter().enumerate() {
        let a = api(*node);
        for (what, r) in [
            ("apps.get", a.get_app("d").await),
            ("apps.status", a.app_status("d").await),
            ("apps.stop", a.app_action("d", "stop").await),
        ] {
            chk!(
                v,
                r.status == 404 && r.error().is_some_and(|e| e.code == "not_found"),
                "{what} after the removal through voter {i}: {}",
                r.summary()
            );
        }
    }
    chk!(
        v,
        qn(
            &dbp,
            &format!(
                "SELECT count(*) FROM allocation WHERE instance LIKE 'd/main/%' AND allocated_at > {deleted_at}"
            )
        ) == 0,
        "an entry for the old incarnation took effect after the removal"
    );
    // Every container is gone within the stop grace plus 30 s.
    let bound = Duration::from_secs(31);
    let mut gone = None;
    while ack.elapsed() < bound {
        if live_of(&c, "d/main/").is_empty()
            && qn(
                &dbp,
                "SELECT count(*) FROM allocation WHERE instance LIKE 'd/main/%'",
            ) == 0
        {
            gone = Some(ack.elapsed());
            break;
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
    chk!(
        v,
        gone.is_some(),
        "containers or rows left {bound:?} after the acknowledgement: {:?}",
        live_of(&c, "d/main/")
            .iter()
            .map(|k| (k.alloc(), k.machine, k.running()))
            .collect::<Vec<_>>()
    );
    let (os1b, es1b) = deliver(&c, voters[2], late_status.clone()).await;
    chk!(
        v,
        !es1b,
        "late status took effect after the rows were gone: {os1b}"
    );

    // Deploy it again (a new incarnation); the second held placement and a late report arrive.
    world.set_healthy(&digest2, true);
    let t_re = Instant::now();
    let again = a0.deploy(con009_app("fixture/p:3", 1)).await;
    chk!(
        v,
        again.is_success(),
        "redeploy after the removal: {}",
        again.summary()
    );
    let (o2, e2) = deliver(&c, voters[1], held2).await;
    let (os2, es2) = deliver(&c, voters[2], late_status).await;
    let (stale_scale, stale_scale_effect) = deliver(
        &c,
        voters[1],
        Command::ScalePod {
            app: "d".into(),
            pod: "main".into(),
            replicas: 8,
            observed_at: Some(observed_before_delete),
        },
    )
    .await;
    chk!(
        v,
        !e2 && o2.starts_with("rejected("),
        "held placement 2 not rejected: {o2}"
    );
    chk!(v, !es2, "late old report took effect on the new app: {os2}");
    chk!(
        v,
        !stale_scale_effect,
        "stale scale took effect: {stale_scale}"
    );
    if again.is_success() {
        let dep = cw::dep_id(&again.json);
        let t = Instant::now();
        let mut last = Value::Null;
        let mut ready = false;
        while t.elapsed() < Duration::from_secs(90) {
            last = a0.get(&format!("/v2/deployments/{dep}")).await.json;
            if last["state"] == json!("ready") {
                ready = true;
                break;
            }
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
        chk!(
            v,
            ready,
            "the new incarnation's deployment {dep} is not ready within 90 s (the racing redeploy answered {}): {last}",
            r_scale.summary()
        );
    }
    let cur = qn(
        &dbp,
        "SELECT generation FROM resource WHERE kind='pod' AND app='d' AND name='main'",
    );
    chk!(
        v,
        qn(
            &dbp,
            &format!(
                "SELECT count(*) FROM allocation WHERE instance LIKE 'd/main/%' AND (generation != {cur} OR allocated_at <= {deleted_at})"
            )
        ) == 0,
        "a row of the old incarnation or an old generation exists on the new app"
    );
    chk!(
        v,
        qn(
            &dbp,
            "SELECT count(*) FROM allocation WHERE instance LIKE 'd/main/%' AND state='active'"
        ) == 1,
        "the new app does not hold exactly one active row"
    );
    let st = a0.app_status("d").await;
    chk!(
        v,
        st.is_success() && st.json["desired_pods"] == json!(1),
        "the new app keeps its own scale: {}",
        st.summary()
    );
    let live = live_of(&c, "d/main/");
    chk!(
        v,
        live.len() == 1 && live[0].spec.image.0.contains("fixture/p@"),
        "live containers after the redeploy: {:?}",
        live.iter()
            .map(|k| k.spec.image.0.clone())
            .collect::<Vec<_>>()
    );
    let info = format!(
        "delete_index={deleted_at} stopping_at_ack={} gone_ms={} redeploy_ready_s={:.1} held1={o1} held2={o2} late_status_stopping_rows={os1} late_status_after_gone={os1b} late_status_new_app={os2} stale_scale={stale_scale} racing_redeploy={} racing_restart={}",
        at_ack.len(),
        gone.map(|g| g.as_millis() as i64).unwrap_or(-1),
        t_re.elapsed().as_secs_f32(),
        r_scale.status,
        r_restart.status,
    );
    c.shutdown_all().await;
    (seed, v, info)
}

/// CON-009 [B]: nothing of a removed app survives racing changes, 50 seeds, each a fresh
/// cluster of 3 voters, 1 standby and 2 workers (the record's "3 voters, 3 members"): the removal
/// of a 6-pod app mid-rollout races a redeploy with `scale` 8 and a restart; two new-generation
/// placements and a late status report are delivered after it, the app is deployed again and a
/// stale scale and the second held placement follow. Expected in every seed: 0 effective entries
/// for the old incarnation after the removal, both held placements rejected, every allocation
/// has a stop intent at the removal's index, `apps.get`, `apps.status` and `apps.stop` answer
/// `not_found` through all three voters, the containers and rows are gone within 31 s of the
/// acknowledgement, no late report or stale scale is applied to the new app. Negative control: the
/// seeds assert the state before the removal (a surge pod placed, 7 or more containers, every
/// allocation row `stopping` only after it), and the late entries are delivered while the rollout
/// pods exist, so a state machine that accepted them would show an effective outcome.
/// Seeds: 50 by default and with `NCA_FULL=1` (the record's 50).
#[tokio::test(flavor = "multi_thread", worker_threads = 8)]
async fn con009_removed_app_survives_nothing_in_50_seeds() {
    let n = count(50, 50) as u64;
    let bad = run_seeds("CON-009", 5, 0..n, trial_con009).await;
    assert!(bad.is_empty(), "{bad:#?}");
}

// ═════════════════════════════════════════ COR-101 ═════════════════════════════════════════

/// One seed of COR-101 through `/v2` on a cluster of 3 voters: a cron `0 0 1 1 *` and a cron
/// with no schedule are triggered (the answer within 1 s, the run `succeeded` at attempt 1, the
/// list holds exactly that run), and an every-minute cron is triggered at second 30: the
/// manual run starts at once, its occurrence ledger and cursor are those of before, and the
/// occurrence at the next minute still starts within the cron pass interval plus 5 s, so the
/// list shows two runs started in that minute.
async fn trial_cor101(seed: u64) -> Trial {
    let mut v = Vec::new();
    let mut c = boot(170 + (seed % 20) as u8, 3).await;
    let leader = c.leader().await;
    let api = V2::node_tls(&c, leader, Some(&admin_credential(&c)));
    for cron in ["annual", "none", "minute"] {
        crons::exit_when(&c.world, cron, 0, Duration::from_millis(100));
    }
    // Install between boundaries so no earlier scheduled run can exist.
    crons::wait_second(8, 12).await;
    tokio::time::sleep(Duration::from_millis(seed * 13 % 200)).await;
    api.cron_deploy(crons::cron_json("annual").schedule("0 0 1 1 *"))
        .await;
    api.cron_deploy(crons::cron_json("none")).await;
    api.cron_deploy(crons::cron_json("minute").schedule("* * * * *"))
        .await;
    let mut ms = Vec::new();
    for id in ["annual", "none"] {
        let t = Instant::now();
        let r = api.trigger(id).await;
        let took = t.elapsed().as_millis();
        ms.push(took);
        chk!(
            v,
            r.status == 201 && took < 1000,
            "{id}: trigger {} in {took} ms",
            r.summary()
        );
        if let Some(run) = r.json["id"].as_str() {
            let done =
                tokio::time::timeout(Duration::from_secs(40), api.wait_run(run, "succeeded", 35))
                    .await;
            chk!(v, done.is_ok(), "{id}: the manual run does not succeed");
            if let Ok(done) = done {
                chk!(
                    v,
                    done["attempt"] == json!(1),
                    "{id}: attempt {}",
                    done["attempt"]
                );
            }
        }
        let runs = api.runs_of(id).await;
        chk!(
            v,
            runs.len() == 1,
            "{id}: the list holds {} runs",
            runs.len()
        );
    }
    // The every-minute cron, triggered at second 30.
    crons::wait_second(30, 30).await;
    tokio::time::sleep(Duration::from_millis(seed * 11 % 200)).await;
    let minute_start = crons::minute_of(crons::now());
    let dbp = c.nodes[leader].cfg.state_db();
    let ledger = || {
        q(
            &dbp,
            "SELECT cron, scheduled_at, job_run FROM cron_occurrence WHERE cron LIKE '%minute' ORDER BY scheduled_at",
        )
    };
    let cursor = || {
        q(
            &dbp,
            "SELECT cron, paused, cursor FROM cron_state WHERE cron LIKE '%minute'",
        )
    };
    let (before_ledger, before_cursor) = (ledger(), cursor());
    chk!(
        v,
        before_ledger.is_empty(),
        "an earlier scheduled occurrence: {before_ledger:?}"
    );
    let manual_at = crons::now();
    let t = Instant::now();
    let r = api.trigger("minute").await;
    let run_ms = t.elapsed().as_millis();
    let (after_ledger, after_cursor) = (ledger(), cursor());
    chk!(
        v,
        (manual_at / 1000) % 60 == 30,
        "the manual run started outside second 30: {manual_at}"
    );
    chk!(
        v,
        before_ledger == after_ledger && before_cursor == after_cursor,
        "the manual run changed the occurrence ledger or the cursor: {before_ledger:?} -> {after_ledger:?}; {before_cursor:?} -> {after_cursor:?}"
    );
    chk!(
        v,
        r.status == 201 && run_ms < 1000,
        "minute trigger: {} in {run_ms} ms",
        r.summary()
    );
    let mid = r.json["id"].as_str().unwrap_or("").to_string();
    let next = minute_start + crons::MINUTE;
    let deadline = next + 5_100;
    while crons::now() <= deadline {
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
    let runs = api.runs_of("minute").await;
    chk!(
        v,
        runs.len() == 2,
        "runs of the minute: {} ({runs:?})",
        runs.len()
    );
    let scheduled: Vec<&Value> = runs.iter().filter(|x| x["id"] != json!(mid)).collect();
    chk!(
        v,
        scheduled.len() == 1,
        "scheduled runs: {}",
        scheduled.len()
    );
    if let Some(s) = scheduled.first() {
        let created = s["created_at"].as_i64().unwrap_or(0);
        chk!(
            v,
            created >= next && created <= next + 5_000,
            "the scheduled run was created {} ms after the boundary",
            created - next
        );
    }
    if let Some(m) = runs.iter().find(|x| x["id"] == json!(mid)) {
        let created = m["created_at"].as_i64().unwrap_or(0);
        chk!(
            v,
            created >= manual_at - 500 && created < manual_at + 3_000,
            "the manual run was created {} ms after the trigger",
            created - manual_at
        );
    }
    // Negative control: the scheduled occurrence did enter the ledger (the cursor row stays), so the
    // equality above could have failed.
    let (end_ledger, end_cursor) = (ledger(), cursor());
    chk!(
        v,
        end_ledger.len() == 1 && end_ledger[0][1] == next.to_string() && end_cursor.len() == 1,
        "the boundary occurrence is not the one row of the ledger: {end_ledger:?} {end_cursor:?}"
    );
    let info = format!(
        "trigger_ms={ms:?} minute_trigger_ms={run_ms} boundary={next} ledger_before={before_ledger:?} cursor_before={before_cursor:?} ledger_end={end_ledger:?} cursor_end={end_cursor:?}"
    );
    c.shutdown_all().await;
    (seed, v, info)
}

/// COR-101 [B], 20 seeds (two batches of ten clusters of three voters). In every seed: `trigger`
/// of a cron `0 0 1 1 *` and of a cron with no schedule answers `201` within 1 s, the run reaches
/// `succeeded` at attempt 1, `runs.list(cron_id)` lists exactly 1 run; `trigger` of a
/// `* * * * *` cron at second 30 leaves the occurrence ledger (`cron_occurrence`) and the cursor
/// (`cron_state`) as they were and the occurrence at the next minute still starts within the cron
/// pass interval plus 5 s, so the list shows 2 runs for that minute. Negative control: after the
/// boundary the ledger holds the one occurrence of the boundary (the cursor row of a cron that
/// has not yet fired stays as it was), so a trigger that was an occurrence at the current time
/// would have put a row in the ledger and changed the first comparison.
/// Seeds: 20 by default and with `NCA_FULL=1` (the record's 20).
#[tokio::test(flavor = "multi_thread", worker_threads = 8)]
async fn cor101_manual_run_starts_one_run_now_in_20_seeds() {
    let n = count(20, 20) as u64;
    let bad = run_seeds("COR-101", 10, 0..n, trial_cor101).await;
    assert!(bad.is_empty(), "{bad:#?}");
}

// ═════════════════════════════════════════ COR-127 ═════════════════════════════════════════

fn near_rel(a: f64, b: f64, rel: f64) -> bool {
    (a - b).abs() <= rel * a.abs().max(b.abs()).max(1e-9)
}

/// What one controller says about the usage of the three apps of the COR-127 test.
struct Views {
    pod_cpu: std::collections::BTreeMap<String, f64>,
    pod_mem: std::collections::BTreeMap<String, i64>,
    app: std::collections::BTreeMap<String, (Option<f64>, Option<i64>, i64)>,
    machine_cpu: f64,
    machine_mem: i64,
    cluster_cpu: Option<f64>,
    cluster_mem: Option<i64>,
}

async fn views(api: &V2, apps: &[&str], machines: &[String]) -> Views {
    let mut v = Views {
        pod_cpu: Default::default(),
        pod_mem: Default::default(),
        app: Default::default(),
        machine_cpu: 0.0,
        machine_mem: 0,
        cluster_cpu: None,
        cluster_mem: None,
    };
    for app in apps {
        for p in api.pods(app).await {
            let id = p["id"].as_str().unwrap().to_string();
            if let Some(c) = p["cpu_usage"].as_f64() {
                v.pod_cpu.insert(id.clone(), c);
            }
            if let Some(m) = p["memory_usage"].as_i64() {
                v.pod_mem.insert(id, m);
            }
        }
        let m = api.get(&format!("/v2/apps/{app}/metrics")).await.ok();
        v.app.insert(
            app.to_string(),
            (
                m["cpu_usage"].as_f64(),
                m["memory_usage"].as_i64(),
                m["timestamp"].as_i64().unwrap_or(0),
            ),
        );
    }
    for id in machines {
        let m = api.get(&format!("/v2/machines/{id}/metrics")).await.ok();
        v.machine_cpu += m["cpu_usage"].as_f64().unwrap_or(0.0);
        v.machine_mem += m["memory_usage"].as_i64().unwrap_or(0);
    }
    let c = api.get("/v2/cluster/metrics").await.ok();
    v.cluster_cpu = c["cpu_usage"].as_f64();
    v.cluster_mem = c["memory_usage"].as_i64();
    v
}

/// COR-127 [B]: usage per pod, as the runtime measures it, on a cluster of three controllers.
/// Two burner pods of 0.5 core and 256 MiB and one idle pod: within the wait every burner shows
/// 0.4 to 0.6 core and 240 to 280 MiB and the idle pod under 0.05 core; the pod, app, machine
/// and cluster views agree within 10 % AND every one of the three controllers gives the same
/// figures (each read through that controller); every view's `timestamp` is within 60 s (here, as
/// the pods are autoscaled, within 5 s: one autoscale interval of 250 ms plus the read) over 12
/// reads; a change of the load (burners to 0.3 core) shows in every view within 5 s, while
/// the figures of a pod whose runtime stops answering do not move (negative control: they stay
/// at the old value until it answers again); a custom metric pushed with value 42 through one
/// controller reads 42 through another within 30 s; after the burner is redeployed with `scale=0`
/// its pods leave `apps.pods`, the app view, the machine views and the cluster sum within 60 s.
/// Not shown here: the wire has no per-name push time in `custom` (v2.md §9 `Metrics`; the
/// `timestamp` is the sample's), see the map.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor127_every_controller_reports_fresh_agreeing_usage_and_a_stopped_pod_leaves() {
    use asc::{Lab, MIB, asvc, policy, r_cpu, with_scale};
    let lab = Lab::new(1, 3, 3).await;
    let rule = || policy(2, 2, vec![r_cpu(50.0)], 500, 500);
    lab.put(with_scale(asvc("burn", 0.5, 512), rule())).await;
    lab.put(with_scale(
        asvc("idle", 0.1, 64),
        policy(1, 1, vec![r_cpu(50.0)], 500, 500),
    ))
    .await;
    lab.cpu("burn", 500);
    lab.mem("burn", 256 * MIB);
    lab.wait_running("burn", 2, 60).await;
    lab.wait_running("idle", 1, 60).await;
    let machines: Vec<String> = (0..3).map(|i| lab.id(i)).collect();
    let apps = ["burn", "idle"];

    wait_until(Duration::from_secs(90), "every pod reports", || async {
        let p = lab.pods("burn").await;
        let i = lab.pods("idle").await;
        (p.len() == 2
            && i.len() == 1
            && p.iter()
                .chain(&i)
                .all(|x| x["cpu_usage"].is_number() && x["memory_usage"].is_number()))
        .then_some(())
    })
    .await;
    let mib = MIB as f64;
    let mut reads = 0;
    let mut oldest = i64::MAX;
    for round in 0..12 {
        let mut per_controller = Vec::new();
        for i in 0..3 {
            let a = lab.v2(i);
            let v = views(&a, &apps, &machines).await;
            let burners: Vec<f64> = v
                .pod_cpu
                .iter()
                .filter(|(k, _)| k.starts_with("burn"))
                .map(|(_, c)| *c)
                .collect();
            assert_eq!(
                burners.len(),
                2,
                "round {round} controller {i}: burners report {:?}",
                v.pod_cpu
            );
            assert!(
                burners.iter().all(|c| (0.4..=0.6).contains(c)),
                "round {round} controller {i}: burner cpu {burners:?}"
            );
            for (k, m) in v.pod_mem.iter().filter(|(k, _)| k.starts_with("burn")) {
                assert!(
                    (240.0..=280.0).contains(&(*m as f64 / mib)),
                    "round {round} controller {i}: {k} memory {} MiB",
                    *m as f64 / mib
                );
            }
            let idle: Vec<f64> = v
                .pod_cpu
                .iter()
                .filter(|(k, _)| k.starts_with("idle"))
                .map(|(_, c)| *c)
                .collect();
            assert!(idle.len() == 1 && idle[0] < 0.05, "idle pod {idle:?}");
            // pod, app, machine and cluster views agree within 10 %
            let sum_pods: f64 = v.pod_cpu.values().sum();
            let burn_pods: f64 = burners.iter().sum();
            assert!(
                near_rel(v.app["burn"].0.unwrap(), burn_pods, 0.10),
                "app burn {:?} vs pods {burn_pods}",
                v.app["burn"]
            );
            assert!(
                near_rel(v.machine_cpu, sum_pods, 0.10),
                "machines {} vs pods {sum_pods}",
                v.machine_cpu
            );
            assert!(
                near_rel(v.cluster_cpu.unwrap(), sum_pods, 0.10),
                "cluster {:?} vs pods {sum_pods}",
                v.cluster_cpu
            );
            let mem_pods: i64 = v.pod_mem.values().sum();
            assert!(near_rel(v.machine_mem as f64, mem_pods as f64, 0.10));
            assert!(near_rel(
                v.cluster_mem.unwrap() as f64,
                mem_pods as f64,
                0.10
            ));
            let now = crons::now();
            for (name, (_, _, ts)) in &v.app {
                assert!(
                    now - ts <= 5_000,
                    "round {round} controller {i}: app {name} timestamp is {} ms old",
                    now - ts
                );
                oldest = oldest.min(*ts);
            }
            per_controller.push((burn_pods, v.cluster_cpu.unwrap()));
            reads += 1;
        }
        // every controller gives the same figures (within 10 %)
        let (b0, c0) = per_controller[0];
        for (b, c) in &per_controller[1..] {
            assert!(
                near_rel(b0, *b, 0.10) && near_rel(c0, *c, 0.10),
                "controllers disagree: {per_controller:?}"
            );
        }
        tokio::time::sleep(Duration::from_millis(500)).await;
    }
    assert_eq!(reads, 36);

    // A change of the load shows in every view within 5 s; a pod whose runtime stops answering
    // keeps its old figure (the detector can tell new from old).
    lab.silence("burn", true);
    lab.cpu("burn", 300);
    tokio::time::sleep(Duration::from_secs(2)).await;
    for i in 0..3 {
        let v = views(&lab.v2(i), &apps, &machines).await;
        let b: f64 = v
            .pod_cpu
            .iter()
            .filter(|(k, _)| k.starts_with("burn"))
            .map(|(_, c)| *c)
            .sum();
        assert!(
            !near_rel(b, 0.6, 0.10),
            "controller {i}: the new load shows although the runtime did not answer: {b}"
        );
    }
    lab.silence("burn", false);
    for i in 0..3 {
        wait_until(
            Duration::from_secs(5),
            &format!("controller {i} shows 0.3 core per burner"),
            || async {
                let v = views(&lab.v2(i), &apps, &machines).await;
                let b: f64 = v
                    .pod_cpu
                    .iter()
                    .filter(|(k, _)| k.starts_with("burn"))
                    .map(|(_, c)| *c)
                    .sum();
                (near_rel(b, 0.6, 0.10)
                    && near_rel(v.app["burn"].0.unwrap_or(0.0), 0.6, 0.10)
                    && near_rel(v.cluster_cpu.unwrap_or(0.0), 0.6, 0.15))
                .then_some(())
            },
        )
        .await;
    }

    // A custom metric pushed through one controller is read through another within 30 s.
    lab.push_via(2, "burn", "queue", 42.0, None, None)
        .await
        .ok();
    wait_until(
        Duration::from_secs(30),
        "queue=42 through controller 0",
        || async {
            let m = lab.v2(0).get("/v2/apps/burn/metrics").await.ok();
            (m["custom"]["queue"].as_f64() == Some(42.0)).then_some(())
        },
    )
    .await;

    // Redeployed with scale=0 the burner leaves every view within 60 s.
    lab.put(asvc("burn", 0.5, 512).scale(0)).await;
    for i in 0..3 {
        wait_until(
            Duration::from_secs(60),
            &format!("burn leaves the views of controller {i}"),
            || async {
                let a = lab.v2(i);
                let v = views(&a, &apps, &machines).await;
                let gone = !v.pod_cpu.keys().any(|k| k.starts_with("burn"))
                    && v.app["burn"].0.is_none_or(|c| c < 0.01)
                    && v.cluster_cpu.is_none_or(|c| c < 0.06)
                    && v.machine_cpu < 0.06;
                gone.then_some(())
            },
        )
        .await;
    }
    assert!(lab.pods("idle").await.len() == 1, "the idle pod stays");
    lab.shutdown().await;
}

// ═════════════════════════════════════════ FT-036 ═════════════════════════════════════════

/// One `GET /v2/local/status` through the node's socket: (status JSON, took).
async fn local_status(c: &Cluster, idx: usize) -> Result<(Value, Duration), String> {
    let t = Instant::now();
    let r = tokio::time::timeout(
        Duration::from_secs(5),
        V2::node_local(c, idx).get("/v2/local/status"),
    )
    .await
    .map_err(|_| format!("node {idx}: no answer within 5 s"))?;
    if r.status != 200 {
        return Err(format!("node {idx}: {}", r.summary()));
    }
    Ok((r.json, t.elapsed()))
}

/// FT-036 [B] (in-process part, answers and age): with the quorum lost (2 of 3 voters stopped)
/// every running machine's `GET /v2/local/status` and the real `nca status --json` answer within
/// 2 s with status 0 and the machine's role and a numeric `view_age_ms`; with one standby cut
/// off from every other machine its `view_age_ms` grows with the wall time between calls (1 s
/// calls, +-0.3 s); the role of each machine is one of voter, standby, member. Negative control:
/// a call that needs the replicated log (a write through the surviving voter) does not answer 200
/// within 2 s while the quorum is lost (`GET /v2/cluster/status` does answer: it is read from the
/// local state and does not need the quorum). Shortened: 6 s samples every 500 ms instead of
/// 5 minutes every 10 s (the age arithmetic is the same); the 5-minute live run is
/// `scripts/live` stepF (no `nca status` sampling step exists there). The last known leader is
/// the next test.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft036_local_status_answers_and_ages_without_a_quorum() {
    let mut env = Env::new(4, 5, None).await;
    let voters: Vec<usize> = {
        let ids = env.c.voters().await;
        ids.iter().filter_map(|id| env.c.idx_of(*id)).collect()
    };
    let others: Vec<usize> = (0..5).filter(|i| !voters.contains(i)).collect();
    assert_eq!((voters.len(), others.len()), (3, 2));
    let home = tempfile::tempdir().unwrap();
    // Baseline: every machine answers with a role and an age.
    for i in 0..5 {
        let (s, took) = local_status(&env.c, i).await.unwrap();
        assert!(took < Duration::from_secs(2));
        assert!(
            matches!(s["role"].as_str(), Some("voter" | "standby" | "member")),
            "node {i}: {s}"
        );
        assert_eq!(
            s["role"] == "voter",
            voters.contains(&i),
            "node {i} role {s}"
        );
        assert!(s["view_age_ms"].is_number(), "node {i}: {s}");
    }
    // Phase 1: 2 voters stopped, the quorum is lost.
    let survivor = voters[0];
    env.c.kill(voters[1]).await;
    env.c.kill(voters[2]).await;
    tokio::time::sleep(Duration::from_secs(3)).await;
    let running: Vec<usize> = (0..5)
        .filter(|i| *i != voters[1] && *i != voters[2])
        .collect();
    let mut answered = 0;
    for round in 0..12 {
        for i in &running {
            let (s, took) = local_status(&env.c, *i)
                .await
                .unwrap_or_else(|e| panic!("phase 1 round {round}: {e}"));
            assert!(took < Duration::from_secs(2), "node {i} took {took:?}");
            assert!(
                matches!(s["role"].as_str(), Some("voter" | "standby" | "member")),
                "node {i}: {s}"
            );
            assert!(
                s["view_age_ms"].as_i64().is_some_and(|a| a >= 0),
                "node {i}: {s}"
            );
            answered += 1;
        }
        tokio::time::sleep(Duration::from_millis(500)).await;
    }
    assert_eq!(answered, 36);
    // The CLI: exit 0 within 2 s on a standby, role and age in its JSON.
    let standby = others[0];
    let run = nca(
        &env.c.nodes[standby].cfg.socket_path,
        home.path(),
        &["status", "--json"],
        None,
    )
    .await;
    assert_eq!(run.code, 0, "nca status: {run:?}");
    assert!(
        run.took < Duration::from_secs(2),
        "nca status took {:?}",
        run.took
    );
    let j: Value = serde_json::from_str(&run.out).unwrap_or_else(|e| panic!("{e}: {}", run.out));
    assert!(
        matches!(
            j["local"]["role"].as_str(),
            Some("voter" | "standby" | "member")
        ) && j["local"]["view_age_ms"].is_number(),
        "{j}"
    );
    // Negative control: what needs the replicated log (a write through the surviving voter)
    // does not answer 200 within 2 s while the quorum is lost, so a status read through the log
    // would have timed out here.
    let through_log = tokio::time::timeout(
        Duration::from_secs(2),
        V2::node_tls(&env.c, survivor, Some(&env.admin))
            .put("/v2/secrets/ft036-control", json!({"value": "x"})),
    )
    .await;
    assert!(
        through_log.as_ref().map_or(true, |r| r.status != 200),
        "a write committed without a quorum: {through_log:?}"
    );

    // Phase 2: the voters come back; one standby is cut off from every other machine.
    for i in [voters[1], voters[2]] {
        env.c.start(i).await;
        env.c.wait_serving(i).await;
    }
    env.c.wait_voters(3).await;
    env.c.leader().await;
    let cut = others[1];
    env.c.partition(cut);
    tokio::time::sleep(Duration::from_secs(2)).await;
    let mut last: Option<(Instant, i64)> = None;
    let mut grown = 0;
    for _ in 0..8 {
        let (s, took) = local_status(&env.c, cut).await.unwrap();
        let at = Instant::now();
        assert!(took < Duration::from_secs(2));
        let age = s["view_age_ms"]
            .as_i64()
            .expect("view_age_ms on the cut-off machine");
        assert!(
            matches!(s["role"].as_str(), Some("voter" | "standby" | "member")),
            "{s}"
        );
        if let Some((t0, a0)) = last {
            let wall = at.duration_since(t0).as_millis() as i64;
            assert!(
                (age - a0 - wall).abs() <= 300,
                "the cut-off machine's view age grew by {} ms in {wall} ms",
                age - a0
            );
            grown += 1;
        }
        last = Some((at, age));
        tokio::time::sleep(Duration::from_secs(1)).await;
    }
    assert_eq!(grown, 7);
    // Negative control: a connected machine's age does not keep growing like that.
    let (s, _) = local_status(&env.c, others[0]).await.unwrap();
    assert!(
        s["view_age_ms"].as_i64().unwrap() < last.unwrap().1,
        "a connected standby's view is fresher than the cut-off one's: {s}"
    );
    env.c.heal(cut);
    env.shutdown().await;
}

/// FT-036 [B] (last known leader): `nca status` shows "the last known leader" while the quorum
/// is lost or no voter is reachable. Healthy (every machine has polled a view): the local
/// status of all six machines (3 voters, 2 standbys, a worker) names a leader. Then two voters
/// are stopped and a standby and the worker are cut off: the survivor, the cut-off standby and
/// the cut-off worker must still show the last leader they knew (`leader` or `leader_addr`), as
/// 1.0.0's `/v1/local/status` did (`leader_addr`, BETA-BLOCKERS.md FT-036: "a lone voter keeps
/// reporting the last known leader"). Negative control: the healthy samples before show one.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft036_local_status_shows_the_last_known_leader_without_a_quorum() {
    // Six machines: 3 voters, 2 standbys and one worker (the rubric's "member").
    let env = Env::new(5, 6, None).await;
    let voters: Vec<usize> = {
        let ids = env.c.voters().await;
        ids.iter().filter_map(|id| env.c.idx_of(*id)).collect()
    };
    let standby = (0..6).find(|i| !voters.contains(i)).unwrap();
    let worker = 5;
    let known = |s: &Value| !s["leader"].is_null() || !s["leader_addr"].is_null();
    for i in 0..6 {
        // The machine has polled a view (`view_age_ms` is a number), so a null leader is not the
        // first seconds after the join.
        let c = &env.c;
        let s = wait_until(
            Duration::from_secs(60),
            "the machine has a view",
            || async move {
                let (s, _) = local_status(c, i).await.ok()?;
                s["view_age_ms"].is_number().then_some(s)
            },
        )
        .await;
        assert!(known(&s), "healthy: node {i} names no leader: {s}");
    }
    for i in 0..6 {
        let (s, _) = local_status(&env.c, i).await.unwrap();
        assert!(known(&s), "healthy: node {i} names no leader: {s}");
    }
    let mut env = env;
    env.c.kill(voters[1]).await;
    env.c.kill(voters[2]).await;
    env.c.partition(standby);
    env.c.partition(worker);
    tokio::time::sleep(Duration::from_secs(4)).await;
    let mut missing = Vec::new();
    for i in [voters[0], standby, worker] {
        let (s, _) = local_status(&env.c, i).await.unwrap();
        if !known(&s) {
            missing.push(format!("node {i}: {s}"));
        }
    }
    assert!(missing.is_empty(), "no last known leader: {missing:#?}");
    env.c.heal(standby);
    env.c.heal(worker);
    env.shutdown().await;
}

// ═════════════════════════════════════════ EDGE-005 ═════════════════════════════════════════

async fn solo_snapshot(api: &V2, c: &Cluster, id: &str) -> (Value, Value, Vec<String>, usize) {
    let mut m = api.get(&format!("/v2/machines/{id}")).await.ok();
    m.as_object_mut().unwrap().remove("last_seen");
    let st = api.cluster_status().await.ok();
    let mut ids: Vec<String> = c.world.running().iter().map(|k| k.id.clone()).collect();
    ids.sort();
    (
        m,
        st["voter_ids"].clone(),
        ids,
        api.events_after(0, &[]).await.len(),
    )
}

/// One seed of EDGE-005 through `/v2` on a cluster of one machine running one pod: the leave of
/// the only voter (`POST /v2/local/leave`, `nca machine leave`) and its removal (`DELETE
/// /v2/machines/{id}` with and without `force`, through the socket and through TLS,
/// `nca machine remove ID [--force]`) are refused with `conflict` (the CLI exits non-zero) and
/// nothing changes; a write right after succeeds.
async fn trial_edge005(seed: u64) -> Trial {
    let mut v = Vec::new();
    let mut c = Cluster::new(190 + (seed % 20) as u8).await;
    c.add_node(NodeOpts::default()).await;
    c.init(0).await;
    let admin = admin_credential(&c);
    let tls = V2::node_tls(&c, 0, Some(&admin));
    let local = V2::node_local(&c, 0);
    let id = c.nodes[0].id().to_string();
    tls.deploy(net_app("solo", 8080, None, 1)).await.ok();
    wait_until(LONG, "the pod of solo is ready", || async {
        let p = tls.pods("solo").await;
        (p.len() == 1 && p[0]["ready"] == json!(true)).then_some(())
    })
    .await;
    let home = tempfile::tempdir().unwrap();
    let sock = c.nodes[0].cfg.socket_path.clone();
    let before = solo_snapshot(&tls, &c, &id).await;
    chk!(
        v,
        before.1 == json!([id.clone()]),
        "one voter before: {}",
        before.1
    );
    chk!(
        v,
        before.2.len() == 1,
        "one running container before: {:?}",
        before.2
    );
    let mut refusals = Vec::new();
    for (what, r) in [
        (
            "socket leave",
            local.post("/v2/local/leave", json!({})).await,
        ),
        (
            "socket remove",
            local
                .call("DELETE", &format!("/v2/machines/{id}"))
                .send()
                .await,
        ),
        (
            "socket remove force",
            local
                .call("DELETE", &format!("/v2/machines/{id}"))
                .query("force", "true")
                .send()
                .await,
        ),
        (
            "remote remove",
            tls.call("DELETE", &format!("/v2/machines/{id}"))
                .send()
                .await,
        ),
        (
            "remote remove force",
            tls.call("DELETE", &format!("/v2/machines/{id}"))
                .query("force", "true")
                .send()
                .await,
        ),
    ] {
        let e = r.error();
        let ok = r.status == 409 && e.as_ref().is_some_and(|e| e.code == "conflict");
        chk!(v, ok, "{what}: {}", r.summary());
        if what == "socket leave" {
            chk!(
                v,
                e.as_ref()
                    .is_some_and(|e| e.message.to_lowercase().contains("voter")),
                "the leave's message names the voter: {}",
                r.summary()
            );
        }
        refusals.push(format!("{what}={}", r.status));
    }
    let leave = nca(&sock, home.path(), &["machine", "leave"], None).await;
    chk!(
        v,
        leave.code != 0 && leave.err.to_lowercase().contains("voter"),
        "nca machine leave: {leave:?}"
    );
    for extra in [None, Some("--force")] {
        let mut args = vec!["machine", "remove", id.as_str()];
        args.extend(extra);
        let r = nca(&sock, home.path(), &args, None).await;
        chk!(v, r.code != 0, "nca {args:?}: {r:?}");
    }
    let after = solo_snapshot(&tls, &c, &id).await;
    chk!(v, before == after, "state changed: {before:?} -> {after:?}");
    let w = tls.put("/v2/secrets/after", json!({"value": "x"})).await;
    chk!(
        v,
        w.status == 200,
        "a write right after the refusals: {}",
        w.summary()
    );
    c.shutdown_all().await;
    (seed, v, refusals.join(" "))
}

/// EDGE-005 [B], 20 seeds (clusters of one machine): in every seed the leave and the removal
/// (with and without `force`) of the only voter, through the Unix socket, through TLS and through
/// the real CLI, are refused (`409 conflict`, a message naming the voter for the leave, non-zero
/// exit), the machine record (status `active`), the voter list, the running container id and
/// the event count are equal before and after, and the next write succeeds. Negative control:
/// the voter list and the container list were non-empty before (one voter, one container), so a
/// removal that happened would change them. The criterion's `--force` and "remote endpoint" for
/// a leave do not exist in 1.1.0 (`nca machine leave` takes no id and no flag, the leave is
/// socket-only; the forced and remote forms are `DELETE /v2/machines/{id}[?force=true]`): see
/// the map. Seeds: 20 by default and with `NCA_FULL=1` (the record's 20).
#[tokio::test(flavor = "multi_thread", worker_threads = 8)]
async fn edge005_the_only_voter_stays_in_20_seeds() {
    let n = count(20, 20) as u64;
    let bad = run_seeds("EDGE-005", 5, 0..n, trial_edge005).await;
    assert!(bad.is_empty(), "{bad:#?}");
}

// ═════════════════════════════════════════ COR-013 ═════════════════════════════════════════

/// One seed of COR-013 through the real CLI on a cluster of 3 voters running a 3-pod app: on
/// machine 2, `nca machine label ID zone=a`, `tier=db`, `zone=b`, `tier-` (each through the
/// socket of another machine); after EVERY step `nca machine get ID --json` through each of the 3
/// machines shows exactly the expected label set, the rest of the record (status, role, ingress)
/// is as before, the containers of the app have the same ids, and the label filter answers as
/// the labels say.
async fn trial_cor013(seed: u64) -> Trial {
    let mut v = Vec::new();
    let mut c = boot(210 + (seed % 20) as u8, 3).await;
    let admin = admin_credential(&c);
    let api = V2::node_tls(&c, 0, Some(&admin));
    api.deploy(net_app("lab", 8080, None, 3)).await.ok();
    wait_until(LONG, "3 ready pods", || async {
        let p = api.pods("lab").await;
        (p.len() == 3 && p.iter().all(|x| x["ready"] == json!(true))).then_some(())
    })
    .await;
    let home = tempfile::tempdir().unwrap();
    let m2 = c.nodes[2].id().to_string();
    let socks: Vec<_> = (0..3).map(|i| c.nodes[i].cfg.socket_path.clone()).collect();
    let ids = |c: &Cluster| {
        let mut x: Vec<String> = c
            .world
            .running_of("lab/main/")
            .iter()
            .map(|k| k.id.clone())
            .collect();
        x.sort();
        x
    };
    let containers = ids(&c);
    chk!(
        v,
        containers.len() == 3,
        "3 containers before: {containers:?}"
    );
    let get = |i: usize| {
        let (sock, home, m2) = (socks[i].clone(), home.path().to_path_buf(), m2.clone());
        async move {
            let r = nca(&sock, &home, &["machine", "get", &m2, "--json"], None).await;
            let j: Value = serde_json::from_str(&r.out).unwrap_or(Value::Null);
            if r.code != 0 || j.is_null() {
                // what the call said when it failed (the assertions below only see `null`)
                eprintln!("COR-013 machine get through machine {i} failed: {r:?}");
            }
            (r.code, j)
        }
    };
    let (code, base) = get(0).await;
    chk!(
        v,
        code == 0 && base["id"] == json!(m2),
        "machine get: {base}"
    );
    let initial = base["labels"].as_object().cloned().unwrap_or_default();
    let strip = |m: &Value| {
        let mut m = m.clone();
        if let Some(o) = m.as_object_mut() {
            o.remove("labels");
            o.remove("last_seen");
        }
        m
    };
    let base_rest = strip(&base);
    let steps: [(&str, &[(&str, Option<&str>)]); 4] = [
        ("zone=a", &[("zone", Some("a"))]),
        ("tier=db", &[("zone", Some("a")), ("tier", Some("db"))]),
        ("zone=b", &[("zone", Some("b")), ("tier", Some("db"))]),
        ("tier-", &[("zone", Some("b"))]),
    ];
    for (n, (arg, want)) in steps.iter().enumerate() {
        let mut expected = initial.clone();
        for (k, val) in *want {
            if let Some(val) = val {
                expected.insert(k.to_string(), json!(val));
            }
        }
        let via = (seed as usize + n) % 3;
        let r = nca(
            &socks[via],
            home.path(),
            &["machine", "label", &m2, arg],
            None,
        )
        .await;
        chk!(
            v,
            r.code == 0,
            "step {n} `nca machine label {arg}` through machine {via}: {r:?}"
        );
        for i in 0..3 {
            let (code, m) = get(i).await;
            chk!(
                v,
                code == 0 && m["labels"] == json!(expected),
                "step {n}: machine {i} shows {} instead of {expected:?}",
                m["labels"]
            );
            chk!(
                v,
                strip(&m) == base_rest,
                "step {n}: machine {i} shows another record: {m}"
            );
        }
        chk!(
            v,
            ids(&c) == containers,
            "step {n}: a pod moved or restarted"
        );
        let filter = |q: &str| {
            let api = api.clone();
            let q = q.to_string();
            async move {
                let r = api
                    .call("GET", "/v2/machines")
                    .query("label", &q)
                    .send()
                    .await
                    .ok();
                r["items"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .map(|m| m["id"].as_str().unwrap().to_string())
                    .collect::<Vec<_>>()
            }
        };
        if n == 0 {
            chk!(
                v,
                filter("zone=a").await == vec![m2.clone()],
                "zone=a after step 1"
            );
        }
        if n == 2 {
            chk!(v, filter("zone=a").await.is_empty(), "zone=a after step 3");
            chk!(
                v,
                filter("zone=b").await == vec![m2.clone()],
                "zone=b after step 3"
            );
        }
    }
    let info = format!("initial_labels={initial:?}");
    c.shutdown_all().await;
    (seed, v, info)
}

/// COR-013 [B], 20 seeds on clusters of 3 machines: the four steps of the record (`zone=a`,
/// `tier=db`, `zone=b`, `tier-`) set through `nca machine label`, each through another machine's
/// socket; after each step `nca machine get ID --json` through each of the three machines shows
/// exactly the expected set, the status, role, `ingress` and every other field of the record are
/// unchanged, the 3 pod containers keep their ids, and the label filter `zone=a` returns only
/// machine 2 after the first step and none after the third. Negative control: the expected set
/// differs at every step (a build that ignored one would compare unequal) and the filter is
/// asserted non-empty after step 1.
#[tokio::test(flavor = "multi_thread", worker_threads = 8)]
async fn cor013_label_steps_in_20_seeds() {
    let n = count(20, 20) as u64;
    let bad = run_seeds("COR-013", 5, 0..n, trial_cor013).await;
    assert!(bad.is_empty(), "{bad:#?}");
}

// ═════════════════════════════════════════ CON-019 ═════════════════════════════════════════

/// One seed of CON-019 through `/v2` on 3 voters, a standby and a worker: 4 clients, each through
/// another machine, rotate one secret 100 times at the same time. In the first three seeds an
/// app that references the secret runs throughout, and when the rotations stop every one of its
/// pods holds the value of the highest version.
async fn trial_con019(seed: u64) -> Trial {
    use support::v2_secrets_events::{admin_of, running_of};
    let mut v = Vec::new();
    let mut c = boot(230 + (seed % 25) as u8, 5).await;
    let first = admin_of(&c, 0);
    chk!(
        v,
        first.secret_put("race", "race-init").await.ok()["version"] == json!(1),
        "the first version is 1"
    );
    // The pod half runs in the first `count(3, 50)` seeds: 3 by default, every seed under NCA_FULL=1.
    let with_app = seed < count(3, 50) as u64;
    if with_app {
        first
            .deploy(app_json("racer").env_secret("R", "race").scale(2))
            .await
            .ok();
        wait_until(Duration::from_secs(90), "racer runs", || async {
            (running_of(&c, "racer").len() >= 2).then_some(())
        })
        .await;
    }
    let mut tasks = Vec::new();
    for n in 0..4 {
        let client = admin_of(&c, n);
        tasks.push(tokio::spawn(async move {
            let mut got = Vec::new();
            let mut failed = Vec::new();
            for i in 0..100 {
                let value = format!("race-{n}-{i}");
                let r = client.secret_rotate("race", &value).await;
                match (r.is_success(), r.json["version"].as_u64()) {
                    (true, Some(version)) => got.push((version, value)),
                    _ => failed.push(r.summary()),
                }
            }
            (got, failed)
        }));
    }
    let mut all: Vec<(u64, String)> = Vec::new();
    let mut failed = Vec::new();
    for t in tasks {
        let (g, f) = t.await.unwrap();
        all.extend(g);
        failed.extend(f);
    }
    all.sort();
    let versions: Vec<u64> = all.iter().map(|(v, _)| *v).collect();
    chk!(
        v,
        failed.is_empty(),
        "{} rotations failed, first: {:?}",
        failed.len(),
        failed.first()
    );
    chk!(
        v,
        versions == (2..=(1 + all.len() as u64)).collect::<Vec<u64>>() && all.len() == 400,
        "versions are not 2..=401 exactly once each ({} succeeded)",
        all.len()
    );
    let top = all.last().cloned();
    for i in 0..5 {
        let vi = admin_of(&c, i);
        let ok = tokio::time::timeout(Duration::from_secs(60), async {
            loop {
                let r = vi.secret_get("race").await;
                if r.json["version"] == json!(401) {
                    break;
                }
                tokio::time::sleep(Duration::from_millis(100)).await;
            }
        })
        .await;
        chk!(v, ok.is_ok(), "node {i} does not report version 401");
    }
    if with_app {
        if let Some((_, top_value)) = &top {
            let ok = tokio::time::timeout(Duration::from_secs(150), async {
                loop {
                    let pods = running_of(&c, "racer");
                    if pods.len() >= 2
                        && pods.iter().all(|k| k.spec.env.get("R") == Some(top_value))
                    {
                        break;
                    }
                    tokio::time::sleep(Duration::from_millis(250)).await;
                }
            })
            .await;
            chk!(
                v,
                ok.is_ok(),
                "the pods of racer do not all hold the highest version's value"
            );
        }
    }
    let info = format!("rotations={} app={with_app}", all.len());
    c.shutdown_all().await;
    (seed, v, info)
}

/// CON-019 [B], 50 seeds on clusters of 3 voters, a standby and a worker: 4 clients through four
/// different machines rotate one secret 100 times each at the same time. In every seed the 400
/// rotations answer versions 2 to 401 exactly once each, every machine reports version 401
/// within 60 s, and (the first three seeds, which run a referencing app of 2 pods throughout)
/// every pod of the app ends holding the value of the highest version within 150 s. Negative
/// control: a lost update would repeat a version and the sorted sequence would not be the
/// contiguous range. Counts: by default 50 seeds of which the first 3 run the referencing app;
/// with `NCA_FULL=1` (the record's 50) every seed runs it, split into two parts (seeds 0..25 and
/// 25..50) so the campaign can run them in parallel. The pod roll is paced by the rollout's 10 s
/// healthy hold per pod (a constant, not a `NodeConfig` timer), so a seed with the app is about
/// a minute longer than one without.
async fn con019_part(name: &str, part: u64) {
    let r = part_range(50, 50, 2, part);
    if r.is_empty() {
        not_run(name);
        return;
    }
    let bad = run_seeds("CON-019", 5, r, trial_con019).await;
    assert!(bad.is_empty(), "{bad:#?}");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 8)]
async fn con019_concurrent_rotations_get_contiguous_versions_in_50_seeds() {
    con019_part("con019 part a", 0).await;
}

/// CON-019, seeds 25..50 (only under `NCA_FULL=1`; see the first part).
#[tokio::test(flavor = "multi_thread", worker_threads = 8)]
async fn con019_concurrent_rotations_part_b() {
    con019_part("con019 part b", 1).await;
}

// ═════════════════════════════════════════ FT-029 ═════════════════════════════════════════

/// One seed of FT-029 through `/v2` on 3 voters and 2 members: two manual runs of crons with
/// `retries(1)` (one with a 25 s `timeout`) run on the members; both members are cut off, are
/// committed `unreachable`, and the runs are watched until 7 s after the timeout expired: state
/// `running`, attempt 1, one attempt row, one container; the processes end, the members heal and
/// each run takes the outcome its machine observed.
async fn trial_ft029(seed: u64) -> Trial {
    use crons::{Spec, cron_json, exit_when, run_containers};
    let mut v = Vec::new();
    let mut rng = Rng::new(seed);
    let f = crons::Fleet::exact(
        vec![
            Spec::exact(2.0, 4096, 50),
            Spec::exact(2.0, 4096, 50),
            Spec::exact(2.0, 4096, 50),
            Spec::exact(8.0, 8192, 50),
            Spec::exact(8.0, 8192, 50),
        ],
        3,
    )
    .await;
    let api = f.api();
    let w = f.world();
    api.cron_deploy(cron_json("lost").retries(1)).await;
    api.cron_deploy(cron_json("lostt").retries(1).timeout_ms(25_000))
        .await;
    let a = api.trigger_ok("lost").await["id"]
        .as_str()
        .unwrap()
        .to_string();
    let b = api.trigger_ok("lostt").await["id"]
        .as_str()
        .unwrap()
        .to_string();
    api.wait_run(&a, "running", 30).await;
    api.wait_run(&b, "running", 30).await;
    let (ma, mb) = (
        run_containers(&w, &a)[0].machine,
        run_containers(&w, &b)[0].machine,
    );
    chk!(
        v,
        ma >= 3 && mb >= 3,
        "both attempts run on members before the cut: {ma} {mb}"
    );
    tokio::time::sleep(Duration::from_millis(rng.below(500))).await;
    let cut: std::collections::BTreeSet<usize> = [ma, mb].into_iter().collect();
    for m in &cut {
        f.c.partition(*m);
    }
    for m in &cut {
        let wid = f.id(*m);
        crons_wait_unreachable(&api, &wid).await;
    }
    let started_b = api.run_get(&b).await.ok()["started_at"]
        .as_i64()
        .expect("started");
    chk!(
        v,
        crons::now() < started_b + 25_000,
        "the machines were committed unreachable only after the timeout"
    );
    let leader = f.leader().await;
    let dbp = f.c.nodes[leader].cfg.state_db();
    let mut checks = 0;
    while crons::now() < started_b + 32_000 {
        tokio::time::sleep(Duration::from_millis(500)).await;
        for id in [&a, &b] {
            let r = api.run_get(id).await.ok();
            chk!(
                v,
                r["state"] == "running" && r["attempt"] == 1,
                "during the outage: {r}"
            );
            let rows = qn(
                &dbp,
                &format!("SELECT count(*) FROM job_attempt WHERE id='{id}'"),
            );
            chk!(v, rows == 1, "attempt rows of {id}: {rows}");
            chk!(v, run_containers(&w, id).len() == 1, "containers of {id}");
            checks += 1;
        }
    }
    exit_when(&w, "lost", 0, Duration::ZERO);
    for m in &cut {
        f.c.heal(*m);
    }
    let done = api.wait_terminal(&a, 60).await;
    chk!(
        v,
        done["state"] == "succeeded" && done["attempt"] == 1,
        "run a after the heal: {done}"
    );
    let late = api.wait_terminal(&b, 90).await;
    chk!(v, late["state"] == "failed", "run b after the heal: {late}");
    let info = format!("machines={ma},{mb} outage_checks={checks}");
    f.shutdown().await;
    (seed, v, info)
}

async fn crons_wait_unreachable(api: &V2, machine: &str) {
    wait_until(
        Duration::from_secs(40),
        "the worker is reported unreachable",
        || async {
            let m = api.get(&format!("/v2/machines/{machine}")).await.json;
            (m["status"] == json!("unreachable")).then_some(())
        },
    )
    .await;
}

/// FT-029 [B]: a run whose machine is committed unreachable is neither failed nor retried.
/// Seeds: 30 by default, the record's 50 with `NCA_FULL=1` (each seed holds the cut for the
/// run's 25 s timeout plus 7 s, six clusters at a time: about 13 minutes for 50, so one test).
/// In every seed two runs on members that
/// are cut off stay `running` at attempt 1 with one attempt row and one container from the
/// `unreachable` commit until 7 s after the 25 s timeout expired; after the heal the run whose
/// process ended `succeeded` at attempt 1 and the run whose timeout passed `failed`. Negative
/// control: both machines were reported `unreachable` first and the timeout had not yet passed
/// at that point.
#[tokio::test(flavor = "multi_thread", worker_threads = 8)]
async fn ft029_unreachable_machine_leaves_the_run_running_in_seeds() {
    let n = count(30, 50) as u64;
    let bad = run_seeds("FT-029", 6, 0..n, trial_ft029).await;
    assert!(bad.is_empty(), "{bad:#?}");
}

// ═════════════════════════════════════ EDGE-010 / EDGE-012 (CLI) ═════════════════════════════════════

enum Setup {
    Nothing,
    Secret(&'static str),
    Apps(&'static [&'static str]),
    /// An app whose handler subscribes to `volume.*` (what a `shared` volume needs).
    VolumeHandler(&'static str),
}

struct CliCase {
    label: &'static str,
    /// `app`, `cron` or `connection`.
    kind: &'static str,
    /// `doc(true)` carries the defect, `doc(false)` is its valid twin.
    doc: Box<dyn Fn(bool) -> Value>,
    /// What must exist before the twin is valid again (the reference of the EDGE-012 cases).
    setup: Setup,
    /// A name the message must contain (the missing reference), empty for none.
    names: &'static str,
}

fn cli_cases() -> Vec<CliCase> {
    fn app(
        label: &'static str,
        id: &'static str,
        f: impl Fn(&mut Value) + 'static,
        setup: Setup,
        names: &'static str,
    ) -> CliCase {
        CliCase {
            label,
            kind: "app",
            doc: Box::new(move |bad| {
                let mut v = app_json(id).scale(0).build();
                if bad {
                    f(&mut v);
                }
                v
            }),
            setup,
            names,
        }
    }
    fn cron(
        label: &'static str,
        id: &'static str,
        f: impl Fn(&mut Value) + 'static,
        setup: Setup,
        names: &'static str,
    ) -> CliCase {
        CliCase {
            label,
            kind: "cron",
            doc: Box::new(move |bad| {
                let mut v = crons::cron_json(id).build();
                if bad {
                    f(&mut v);
                }
                v
            }),
            setup,
            names,
        }
    }
    let n = || Setup::Nothing;
    vec![
        app("unknown field", "ca1", |v| v["foo"] = json!(1), n(), ""),
        app(
            "port as a string",
            "ca2",
            |v| v["pod_spec"]["port"] = json!("80"),
            n(),
            "",
        ),
        app(
            "negative cpu",
            "ca3",
            |v| v["pod_spec"]["cpu"] = json!(-1),
            n(),
            "",
        ),
        app(
            "memory 8GB2",
            "ca4",
            |v| v["pod_spec"]["memory"] = json!("8GB2"),
            n(),
            "",
        ),
        app(
            "memory -1Mi",
            "ca5",
            |v| v["pod_spec"]["memory"] = json!("-1Mi"),
            n(),
            "",
        ),
        app(
            "max_cpu below cpu",
            "ca6",
            |v| v["pod_spec"]["max_cpu"] = json!(0.01),
            n(),
            "",
        ),
        app(
            "env name with a digit first",
            "ca7",
            |v| v["pod_spec"]["env"] = json!({"1BAD": "x"}),
            n(),
            "",
        ),
        app(
            "scale as a string",
            "ca8",
            |v| v["scale"] = json!("many"),
            n(),
            "",
        ),
        app(
            "env names a secret that is not set",
            "ca9",
            |v| v["pod_spec"]["env"] = json!({"S": {"secret": "no-such-secret"}}),
            Setup::Secret("no-such-secret"),
            "no-such-secret",
        ),
        cron(
            "schedule that is not an expression",
            "cc1",
            |v| v["schedule"] = json!("not a cron"),
            n(),
            "",
        ),
        cron(
            "unknown timezone",
            "cc3",
            |v| {
                v["schedule"] = json!("* * * * *");
                v["timezone"] = json!("Mars/Base");
            },
            n(),
            "",
        ),
        cron(
            "negative retries",
            "cc4",
            |v| v["retries"] = json!(-1),
            n(),
            "",
        ),
        cron(
            "interval of 0s",
            "cc5",
            |v| v["schedule"] = json!("0s"),
            n(),
            "",
        ),
        cron(
            "interval 10x",
            "cc6",
            |v| v["schedule"] = json!("10x"),
            n(),
            "",
        ),
        cron(
            "cron of an app that does not exist",
            "cc7",
            |v| v["app_id"] = json!("ghost-app"),
            Setup::Apps(&["ghost-app"]),
            "ghost-app",
        ),
        cron(
            "cron env names a secret that is not set",
            "cc8",
            |v| v["pod_spec"]["env"] = json!({"S": {"secret": "no-cron-secret"}}),
            Setup::Secret("no-cron-secret"),
            "no-cron-secret",
        ),
        CliCase {
            label: "connection between apps that do not exist",
            kind: "connection",
            doc: Box::new(|_| conn_json("ghost-src", "ghost-dst", "tcp", false)),
            setup: Setup::Apps(&["ghost-src", "ghost-dst"]),
            names: "ghost-src",
        },
        // EDGE-012, the two references the first run left to the API tests: the same document is
        // the defect and (once the setup made the reference resolve) its own valid twin.
        CliCase {
            label: "shared volume with no volume handler",
            kind: "app",
            doc: Box::new(|_| {
                app_json("ca10")
                    .scale(0)
                    .set(
                        "volumes",
                        json!({"/data": {"name": "files", "type": "shared", "size": null, "retain": true}}),
                    )
                    .build()
            }),
            setup: Setup::VolumeHandler("ca10-vh"),
            names: "",
        },
        CliCase {
            label: "handler env names a secret that is not set",
            kind: "app",
            doc: Box::new(|_| {
                let mut v = app_json("ca11").scale(0).build();
                v["handlers"] = json!([{"event": "app.updated", "pod_spec": {
                    "image": "fixture/ca11-h:1", "port": 8080, "cpu": 0.05, "memory": 16u64 << 20,
                    "env": {"S": {"secret": "no-handler-secret"}}}}]);
                v
            }),
            setup: Setup::Secret("no-handler-secret"),
            names: "no-handler-secret",
        },
    ]
}

async fn cli_snapshot(api: &V2, c: &Cluster) -> (u64, usize, usize) {
    (
        api.revision().await,
        api.events_after(0, &[]).await.len(),
        c.world.running().len(),
    )
}

/// EDGE-010 [B]: a cron schedule that never occurs (`0 0 30 2 *`, the record's own example) is
/// refused with `invalid` at `schedule` and commits nothing; its twin `0 0 28 2 *` is accepted
/// (so the refusal is about the schedule). 1.0.0's `/v1` admission refused it
/// (`api/admission.rs`, `jobs::next_after` returning `None`); `/v2` only parses the expression.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge010_a_cron_schedule_that_never_occurs_is_refused() {
    let mut c = boot(233, 3).await;
    let tls = V2::node_tls(&c, 0, Some(&admin_credential(&c)));
    let before = cli_snapshot(&tls, &c).await;
    let r = tls
        .put(
            "/v2/crons/never",
            crons::cron_json("never").schedule("0 0 30 2 *").build(),
        )
        .await;
    let e = r.error();
    assert!(
        r.status == 400 && e.as_ref().is_some_and(|e| e.code == "invalid"),
        "a schedule that never occurs was not refused: {}",
        r.summary()
    );
    assert_eq!(e.and_then(|e| e.path).as_deref(), Some("schedule"));
    assert_eq!(
        cli_snapshot(&tls, &c).await,
        before,
        "the refusal committed"
    );
    let twin = tls
        .put(
            "/v2/crons/never",
            crons::cron_json("never").schedule("0 0 28 2 *").build(),
        )
        .await;
    assert_eq!(twin.status, 200, "the twin: {}", twin.summary());
    c.shutdown_all().await;
}

/// EDGE-010 and EDGE-012, the `nca app|cron|connection deploy -f` half (the API half is
/// `v2_deploy_validation.rs`, `v2_connections.rs`, `v2_error_paths.rs`: no existing test drives
/// the CLI): 19 declarations of three kinds (two added by the full pass: a `shared` volume with no
/// volume handler, and a handler whose `env` names a secret that is not set), each with one defect (a schema or value error, or a
/// reference that does not resolve), are posted to the admin API (answer `400 invalid`, a
/// path) and then written to a file and deployed with the real CLI against the same node: the
/// CLI exits non-zero and its message carries the same path and, for the references, the
/// missing name; the revision, the event count and the running containers are equal before and
/// after both. Each case's valid twin then deploys with exit 0 and moves the revision, so no
/// case was refused for another reason (and the equality above could have failed). Not a corpus
/// of 40 inside 3-app batches: the batch form is `batch_that_cannot_be_admitted_commits_nothing`.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge010_edge012_the_cli_refuses_each_defective_declaration_whole() {
    let mut c = boot(232, 3).await;
    let admin = admin_credential(&c);
    let tls = V2::node_tls(&c, 0, Some(&admin));
    let sock = c.nodes[0].cfg.socket_path.clone();
    let home = tempfile::tempdir().unwrap();
    let file = home.path().join("decl.json");
    let file_s = file.to_string_lossy().to_string();
    let mut failures = Vec::new();
    let cases = cli_cases();
    let total = cases.len();
    for case in cases {
        let bad = (case.doc)(true);
        let twin = (case.doc)(false);
        let before = cli_snapshot(&tls, &c).await;
        let (url, body_id) = match case.kind {
            "app" => (
                format!("/v2/apps/{}", bad["id"].as_str().unwrap()),
                String::new(),
            ),
            "cron" => (
                format!("/v2/crons/{}", bad["cron_id"].as_str().unwrap()),
                String::new(),
            ),
            _ => (String::new(), String::new()),
        };
        let _ = body_id;
        let api = if case.kind == "connection" {
            tls.conn_put(bad.clone()).await
        } else {
            tls.put(&url, bad.clone()).await
        };
        let Some(e) = api.error() else {
            failures.push(format!(
                "{}: the API accepted the defect: {}",
                case.label,
                api.summary()
            ));
            continue;
        };
        if api.status != 400 || e.code != "invalid" {
            failures.push(format!(
                "{}: the API answered {}",
                case.label,
                api.summary()
            ));
        }
        if !case.names.is_empty() && !e.message.contains(case.names) {
            failures.push(format!(
                "{}: the API message misses `{}`: {}",
                case.label, case.names, e.message
            ));
        }
        std::fs::write(&file, serde_json::to_vec(&bad).unwrap()).unwrap();
        let run = nca(
            &sock,
            home.path(),
            &[case.kind, "deploy", "-f", &file_s],
            None,
        )
        .await;
        if run.code == 0 {
            failures.push(format!(
                "{}: the CLI accepted the defect: {run:?}",
                case.label
            ));
        }
        let text = format!("{}{}", run.out, run.err);
        if let Some(p) = &e.path {
            if !text.contains(p.as_str()) {
                failures.push(format!(
                    "{}: the CLI message misses the path `{p}`: {text}",
                    case.label
                ));
            }
        }
        if !case.names.is_empty() && !text.contains(case.names) {
            failures.push(format!(
                "{}: the CLI message misses `{}`: {text}",
                case.label, case.names
            ));
        }
        let after = cli_snapshot(&tls, &c).await;
        if before != after {
            failures.push(format!(
                "{}: state changed {before:?} -> {after:?}",
                case.label
            ));
        }
        match case.setup {
            Setup::Nothing => {}
            Setup::Secret(name) => {
                tls.secret_put(name, "v").await.ok();
            }
            Setup::Apps(ids) => {
                for id in ids {
                    tls.deploy(app_json(id).scale(0)).await.ok();
                }
            }
            Setup::VolumeHandler(id) => {
                tls.deploy(vol::handler_app(id)).await.ok();
            }
        }
        let mid = cli_snapshot(&tls, &c).await;
        std::fs::write(&file, serde_json::to_vec(&twin).unwrap()).unwrap();
        let ok = nca(
            &sock,
            home.path(),
            &[case.kind, "deploy", "-f", &file_s],
            None,
        )
        .await;
        if ok.code != 0 {
            failures.push(format!(
                "{}: the valid twin was refused: {ok:?}",
                case.label
            ));
        }
        let end = cli_snapshot(&tls, &c).await;
        if end.0 <= mid.0 {
            failures.push(format!(
                "{}: the twin committed nothing: {mid:?} -> {end:?}",
                case.label
            ));
        }
    }
    c.shutdown_all().await;
    assert!(
        failures.is_empty(),
        "{} of {total}: {failures:#?}",
        failures.len()
    );
}

// ═════════════════════════════════════════ EDGE-013 ═════════════════════════════════════════

fn route_json(domain: &str, path: &str) -> Value {
    json!({"domain": domain, "path": path, "https": false})
}

/// A pod-sized app with `port` 8080 and these routes.
fn routed(id: &str, routes: Vec<Value>) -> Value {
    net_app(id, 8080, None, 1)
        .set("routes", json!(routes))
        .build()
}

/// The `:80` configuration each machine's proxy loaded last, and the number of loads so far.
fn proxy_state(env: &Env) -> Vec<(String, usize)> {
    (0..env.c.nodes.len())
        .map(|i| {
            let p = &env.c.nodes[i].proxy;
            (
                nabedra_container_apps::proxy::render(&p.last_routes()).to_string(),
                p.loads.lock().unwrap().len(),
            )
        })
        .collect()
}

/// Every route set any machine's proxy loaded after `base` equals the configuration of `base`.
fn proxy_unchanged(env: &Env, base: &[(String, usize)], what: &str) {
    for (i, (cfg, loads)) in base.iter().enumerate() {
        let p = &env.c.nodes[i].proxy;
        let all = p.loads.lock().unwrap().clone();
        for (k, set) in all.iter().enumerate().skip(*loads) {
            let got = nabedra_container_apps::proxy::render(set).to_string();
            assert_eq!(
                &got, cfg,
                "{what}: node {i} loaded another route set (load {k})"
            );
        }
    }
}

/// EDGE-013 [B] (the proxy half and the corpus): on 3 voters with `owner-a` owning `a.test/`, six
/// conflicting declarations are refused with the stated code and a message that names the
/// conflicting entries: two equal routes in one app (`invalid`, `x.test`), the same route in two apps
/// of one deploy (`conflict`, `y.test`), a route another app has committed (`conflict`, names
/// `owner-a`), the same domain written in capitals (`invalid` at `routes[0].domain`: domains are
/// lowercase, v2.md 7.1, so it cannot collide with `a.test`), `max_cpu`
/// below `cpu` and `max_memory` below `memory` (`invalid`, naming the field). After the refusals
/// the cluster revision, the app list, `owner-a`'s declaration and the route set loaded by the
/// proxy of every machine (the fake ingress proxy: no load that differs from the one before,
/// 700 ms of reconcile passes later) are unchanged. The three legal neighbours (`a.test/api`,
/// `b.test/`, `max_cpu` equal to `cpu`) are accepted, and the first two change the loaded route
/// set (the control that this check can see a change). A build where the later route wins would
/// answer 200 for the duplicates and fail the status checks; that is the record's negative
/// control, here the same assertions against the refusals. Counts: one run (the record's corpus
/// has six refusals and three neighbours; nothing is seeded).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge013_a_refused_deploy_leaves_the_ingress_configuration_as_it_was() {
    let env = Env::new(6, 3, None).await;
    let api = env.api();
    api.deploy(routed("owner-a", vec![route_json("a.test", "/")]))
        .await
        .ok();
    wait_pods(&env, &[("owner-a", 1)], true).await;
    wait_until(LONG, "the ingress machine loads a.test", || async {
        env.c.nodes[0]
            .proxy
            .last_routes()
            .iter()
            .any(|r| r.app == "owner-a" && !r.upstreams.is_empty())
            .then_some(())
    })
    .await;
    tokio::time::sleep(Duration::from_millis(700)).await;
    let mut base = proxy_state(&env);
    assert!(
        base[0].0.contains("a.test"),
        "the ingress machine serves a.test: {}",
        base[0].0
    );
    let snap = |api: &V2| {
        let api = api.clone();
        async move {
            (
                api.revision().await,
                api.list_apps().await,
                api.get_app("owner-a").await.json,
            )
        }
    };
    let before = snap(&api).await;

    let sized = |id: &str, f: &dyn Fn(&mut Value)| {
        let mut v = net_app(id, 8080, None, 1).memory(64 << 20).cpu(0.2).build();
        f(&mut v);
        v
    };
    let refusals: Vec<(&str, Resp, u16, &str, Vec<&str>)> = vec![
        (
            "two equal routes in one app",
            api.deploy(routed(
                "d1",
                vec![route_json("x.test", "/"), route_json("x.test", "/")],
            ))
            .await,
            400,
            "invalid",
            vec!["x.test"],
        ),
        (
            "one route in two apps of one deploy",
            api.deploy_batch(vec![
                routed("d2", vec![route_json("y.test", "/")]),
                routed("d3", vec![route_json("y.test", "/")]),
            ])
            .await,
            409,
            "conflict",
            vec!["y.test"],
        ),
        (
            "a route another app has committed",
            api.deploy(routed("d4", vec![route_json("a.test", "/")]))
                .await,
            409,
            "conflict",
            vec!["owner-a"],
        ),
        // v2.md 7.1: a domain is lowercase, so a route that differs from `a.test` only in case is
        // refused `invalid` at its domain (it cannot collide) rather than `conflict`: the record's
        // wording is proposed for a reword in the map.
        (
            "the same domain in capitals",
            api.deploy(routed("d5", vec![route_json("A.TEST", "/")]))
                .await,
            400,
            "invalid",
            vec!["routes[0].domain", "lowercase"],
        ),
        (
            "max_cpu below cpu",
            api.deploy(sized("d6", &|v| v["pod_spec"]["max_cpu"] = json!(0.1)))
                .await,
            400,
            "invalid",
            vec!["max_cpu"],
        ),
        (
            "max_memory below memory",
            api.deploy(sized("d7", &|v| {
                v["pod_spec"]["max_memory"] = json!(32 << 20)
            }))
            .await,
            400,
            "invalid",
            vec!["max_memory"],
        ),
    ];
    for (what, r, status, code, names) in &refusals {
        let e = r.error().unwrap_or_else(|| {
            panic!(
                "{what}: a later route or a smaller maximum was accepted: {}",
                r.summary()
            )
        });
        assert_eq!(
            (r.status, e.code.as_str()),
            (*status, *code),
            "{what}: {}",
            r.summary()
        );
        for n in names {
            assert!(
                e.message.contains(n) || e.path.as_deref().is_some_and(|p| p.contains(n)),
                "{what}: the message does not name {n}: {}",
                r.summary()
            );
        }
    }
    tokio::time::sleep(Duration::from_millis(700)).await;
    assert_eq!(
        snap(&api).await,
        before,
        "a refused deploy changed the cluster"
    );
    proxy_unchanged(&env, &base, "after six refusals");

    // The legal neighbours are accepted; the first two change what the proxy serves.
    for (id, routes) in [
        ("n1", vec![route_json("a.test", "/api")]),
        ("n2", vec![route_json("b.test", "/")]),
    ] {
        let r = api.deploy(routed(id, routes)).await;
        assert!(r.is_success(), "{id}: {}", r.summary());
        wait_until(LONG, "the proxy loads the neighbour", || async {
            env.c.nodes[0]
                .proxy
                .last_routes()
                .iter()
                .any(|r| r.app == id && !r.upstreams.is_empty())
                .then_some(())
        })
        .await;
    }
    let n3 = api
        .deploy(sized("n3", &|v| v["pod_spec"]["max_cpu"] = json!(0.2)))
        .await;
    assert!(n3.is_success(), "max_cpu equal to cpu: {}", n3.summary());
    tokio::time::sleep(Duration::from_millis(500)).await;
    base = proxy_state(&env);
    let routes = env.c.nodes[0].proxy.last_routes();
    let cfg: Value = nabedra_container_apps::proxy::render(&routes);
    let hosts = hosts_of(&routes);
    for host_path in [("a.test", "/"), ("a.test", "/api"), ("b.test", "/")] {
        assert!(
            matches!(
                serve(&cfg, &hosts, host_path.0, host_path.1),
                Served::Upstream(_)
            ),
            "{host_path:?} is served after the neighbours were accepted"
        );
    }
    proxy_unchanged(&env, &base, "after the neighbours");
    env.shutdown().await;
}

// ═════════════════════════════════════════ EDGE-019 ═════════════════════════════════════════

/// EDGE-019 [B] (the three criteria the first run did not show; the removal of a run's key and
/// reservation is `v2_handlers.rs::edge019_removing_an_app_stops_its_run_and_releases_the_reservation`):
/// on 3 controllers with an ordinary app `plain`, the app `infra` declares `Handler("machine.joined")`
/// whose container never ends. A worker joins: `apps.pods("infra")` lists a pod with `kind ==
/// "handler"` in state `running` (the non-vacuous precondition, the container runs). A second worker
/// joins while that run goes: its `machine.joined` is committed before the removal and its delivery
/// has not started (one container exists). `apps.remove("infra")` is accepted; the run's container
/// is stopped within 30 s and none of the app is running 120 s after the removal (checked until
/// the run is gone, then held 6 s); no run starts for the event committed before the removal, nor
/// for a third worker that joins after it (the container count stays 1); `apps.pods("infra")` and
/// `apps.deliveries("infra")` answer `404`. The app deployed again with the same id lists no pod and
/// no delivery, and still starts nothing for the old events. `plain` keeps its pod. Negative
/// control: before the removal the handler container exists and runs and the second delivery is
/// open, so "no container" and "no run" are checks that can fail. Counts: one run (the record's
/// live steps, 3 minutes of watching and a fifth VM, are `scripts/live`).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge019_removing_an_app_with_a_handler_run_leaves_nothing_and_starts_nothing() {
    use nabedra_container_apps::types::ReserveRequest;
    let mut f = hh::fleet_with_spare(0, hh::big(), vec![], 3, hh::QUIET).await;
    let api = f.api();
    let s = hh::script(&f, "inf");
    s.hold();
    api.deploy(mach::svc("plain", 0.05, 32)).await.ok();
    let handler = || {
        hh::handler_app(
            "infra",
            vec![hh::h("machine.joined", &hh::image("inf")).cpu(0.1)],
        )
    };
    api.deploy(handler()).await.ok();
    f.join_worker(3, ReserveRequest::default()).await;
    let r1 = s.nth(1, 60).await;
    let pods = wait_until(
        Duration::from_secs(30),
        "a pod of kind handler is listed running",
        || {
            let api = api.clone();
            async move {
                let pods = api.pods("infra").await;
                pods.iter()
                    .any(|p| {
                        p["kind"] == json!("handler")
                            && matches!(p["status"].as_str(), Some("running" | "ready"))
                    })
                    .then_some(pods)
            }
        },
    )
    .await;
    assert!(
        pods.iter().all(|p| p["kind"] == json!("handler")),
        "{pods:?}"
    );
    // The second event is committed and waits behind the run that goes (runs go one at a time).
    let first_joined = api.events_after(0, &["machine.joined"]).await.len();
    f.join_worker(4, ReserveRequest::default()).await;
    wait_until(
        Duration::from_secs(30),
        "the second machine.joined is committed",
        || {
            let api = api.clone();
            async move {
                (api.events_after(0, &["machine.joined"]).await.len() > first_joined).then_some(())
            }
        },
    )
    .await;
    tokio::time::sleep(Duration::from_secs(2)).await;
    let queued = hh::deliveries(&api, "infra").await;
    eprintln!("EDGE-019 deliveries before the removal: {queued:?}");
    assert!(
        queued
            .iter()
            .all(|d| !matches!(d["state"].as_str(), Some("delivered" | "failed"))),
        "a delivery ended before the removal: {queued:?}"
    );
    assert_eq!(s.count(), 1, "the second event started a run too early");
    assert_eq!(
        s.running().len(),
        1,
        "the handler container runs before the removal"
    );

    let removed = api.remove_app("infra").await;
    assert!(removed.is_success(), "{}", removed.summary());
    let ended = s.ended(&r1.id, 30).await;
    assert!(!ended.running());
    wait_until(
        Duration::from_secs(120),
        "no container of infra runs",
        || async { s.running().is_empty().then_some(()) },
    )
    .await;
    // A third worker joins after the removal: its event reaches nobody.
    f.join_worker(5, ReserveRequest::default()).await;
    tokio::time::sleep(Duration::from_secs(6)).await;
    assert_eq!(s.count(), 1, "a run started for the removed app");
    api.get("/v2/apps/infra/pods")
        .await
        .expect_error(404, "not_found");
    api.get("/v2/apps/infra/deliveries")
        .await
        .expect_error(404, "not_found");
    assert_eq!(
        api.pods("plain").await.len(),
        1,
        "the other app keeps its pod"
    );

    // The id is free: the app deployed again shows no pod and no delivery of the old one.
    let again = api.deploy(handler()).await;
    assert!(again.is_success(), "{}", again.summary());
    tokio::time::sleep(Duration::from_secs(6)).await;
    assert!(api.pods("infra").await.is_empty(), "pods of the old app");
    assert!(
        hh::deliveries(&api, "infra").await.is_empty(),
        "deliveries of the old app"
    );
    assert_eq!(s.count(), 1, "the re-created app ran an old event");
    f.shutdown().await;
}

// ═════════════════════════════════════════ RES-018 ═════════════════════════════════════════

/// RES-018 [B]: two apps with a persistent volume `retain=True`, each pod writing a 1 MiB file, and
/// a third with `retain=False`; all three are removed. `volumes.status` is polled every 5 s for 2
/// minutes (24 polls): both retained volumes read `retained` with their home machine and a single
/// row at every poll, their 1 MiB files are intact, while at the 10th second the leader is killed,
/// at 40 s it is started again and at 70 s the daemon of the first volume's home machine is
/// restarted. Negative control: the same predicate, applied to the volume of the app with
/// `retain=False`, is false (that volume is not reported `retained`), so a build that dropped a
/// record would be seen. Counts: the record's 24 polls over 2 minutes with `NCA_FULL=1`; by
/// default 6 polls (30 s) with the events at polls 1, 3 and 4.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn res018_retained_volumes_stay_reported_for_two_minutes_through_leader_kill_and_restart() {
    use vol::Vol;
    let mut v = vol::vfleet(
        0,
        3,
        vec![vol::w_plain(50), vol::w_plain(50)],
        vol::Tune::quiet(),
    )
    .await;
    let api = v.api();
    let mib = vol::blob(100, 1 << 20);
    for (id, retain) in [("a1", true), ("a2", true), ("gone", false)] {
        api.deploy(vol::vapp(id).vol_retain(
            "/data",
            "data",
            "persistent",
            Some(vol::gib(1)),
            retain,
        ))
        .await
        .ok();
    }
    let mut homes = Vec::new();
    for id in ["a1", "a2", "gone"] {
        let c = vol::wait_slot_running(&v.f, id, 0, 60).await;
        let dir = vol::bind_of(&c, "/data");
        vol::put_file(&dir, "bytes", &mib);
        homes.push((id, dir, v.f.id(c.machine), c.machine));
    }
    for id in ["a1", "a2", "gone"] {
        api.remove_app(id).await.ok();
    }
    for id in ["a1", "a2", "gone"] {
        vol::wait_running(&v.f, id, 0, 60).await;
    }
    let reported = |st: &[Value], home: &str| {
        st.len() == 1 && st[0]["state"] == json!("retained") && st[0]["machine_id"] == json!(home)
    };
    // The control: the volume of the app that did not retain is not reported `retained`.
    let r = vol::up_api(&v.f)
        .get("/v2/apps/gone/volumes/data/status")
        .await;
    let st = r.json["items"].as_array().cloned().unwrap_or_default();
    assert!(
        !reported(&st, &homes[2].2),
        "a volume with retain=false is reported retained: {st:?}"
    );
    assert!(
        r.status == 404 || st.is_empty(),
        "the volume of the app that did not retain still has a record: {}",
        r.summary()
    );

    let polls = count(6, 24);
    let (t_kill, t_start, t_bounce) = if full() { (2, 8, 14) } else { (1, 3, 4) };
    let leader = v.f.c.leader().await;
    for tick in 0..polls {
        if tick == t_kill {
            v.f.c.kill(leader).await;
            wait_until(LONG, "two controllers are up", || {
                let up = (0..3)
                    .filter(|i| *i != leader && v.f.c.nodes[*i].up())
                    .count();
                async move { (up == 2).then_some(()) }
            })
            .await;
            tokio::time::sleep(Duration::from_millis(2500)).await;
        }
        if tick == t_start {
            v.f.c.start(leader).await;
            v.f.wait_local(leader).await;
        }
        if tick == t_bounce {
            v.f.bounce(homes[0].3).await;
        }
        let a = vol::up_api(&v.f);
        for (id, dir, home, _) in homes.iter().take(2) {
            let st = vol::status(&a, id, "data").await;
            assert!(
                reported(&st, home),
                "poll {tick}: {id} is not reported retained on {home}: {st:?}"
            );
            assert_eq!(
                vol::read_file(dir, "bytes").as_deref(),
                Some(mib.as_slice()),
                "poll {tick}: the 1 MiB file of {id}"
            );
        }
        if tick + 1 < polls {
            tokio::time::sleep(Duration::from_secs(5)).await;
        }
    }
    v.shutdown().await;
}

// ═════════════════════════════════════════ CON-014 ═════════════════════════════════════════

/// The CON-014 bound on one sample: (committed pod count, distinct active slots, active rows,
/// slots with two active rows, highest active slot). A violation: more slots than pods, more than
/// one doubled slot, more rows than pods plus one, or a slot at or above the pod count.
fn con014_violation(replicas: i64, ordinals: i64, rows: i64, doubled: i64, top: i64) -> bool {
    ordinals > replicas || doubled > 1 || rows > replicas + 1 || top >= replicas
}

#[derive(Default, Debug)]
struct Sampled {
    samples: u64,
    max_rows: i64,
    max_doubled: i64,
    /// First and last violating sample, in ms since the sampler started.
    window_ms: Option<(u128, u128)>,
    violations: Vec<String>,
}

/// Samples the allocation table of every voter every 2 ms until `stop`. The count the bound is held
/// against is the committed pod count, or, when `hi` is above it, the highest count committed so far
/// (the surplus slots of a scale-down are then allowed until the next reconciler pass).
fn con014_sampler(
    paths: Vec<std::path::PathBuf>,
    stop: std::sync::Arc<std::sync::atomic::AtomicBool>,
    hi: std::sync::Arc<std::sync::atomic::AtomicI64>,
) -> Sampled {
    let t0 = Instant::now();
    let sql = "WITH a AS (SELECT instance FROM allocation WHERE state = 'active' AND instance LIKE 'roll/main/%')
        SELECT (SELECT CAST(json_extract(spec, '$.replicas') AS INTEGER) FROM resource
                  WHERE kind = 'pod' AND app = 'roll' AND name = 'main'),
               (SELECT count(DISTINCT instance) FROM a),
               (SELECT count(*) FROM a),
               (SELECT count(*) FROM (SELECT instance FROM a GROUP BY instance HAVING count(*) > 1)),
               (SELECT max(CAST(substr(instance, 11) AS INTEGER)) FROM a)";
    let mut out = Sampled::default();
    let conns: Vec<_> = paths.iter().filter_map(|p| db::open(p).ok()).collect();
    while !stop.load(std::sync::atomic::Ordering::Relaxed) {
        for (node, c) in conns.iter().enumerate() {
            let Ok(rows) = db::rows_on(c, sql) else {
                continue;
            };
            let r = &rows[0];
            let n = |i: usize| r[i].parse::<i64>().unwrap_or(-1);
            let (replicas, ordinals, count, doubled, top) = (n(0), n(1), n(2), n(3), n(4));
            if replicas < 0 {
                continue;
            }
            out.samples += 1;
            out.max_rows = out.max_rows.max(count);
            out.max_doubled = out.max_doubled.max(doubled);
            let bound = replicas.max(hi.load(std::sync::atomic::Ordering::Relaxed));
            if con014_violation(bound, ordinals, count, doubled, top) {
                let at = t0.elapsed().as_millis();
                let w = out.window_ms.get_or_insert((at, at));
                w.1 = at;
            }
            if con014_violation(bound, ordinals, count, doubled, top) && out.violations.len() < 20 {
                out.violations.push(format!(
                    "node {node}: pods {replicas} slots {ordinals} active_rows {count} doubled {doubled} top_slot {top}"
                ));
            }
        }
        std::thread::sleep(Duration::from_millis(2));
    }
    out
}

/// One seed of CON-014 through `/v2`: 3 voters, a standby and a worker; a 5-pod app is updated to an
/// image whose pods never become ready (the surge copy stays), redeployed with `scale` 2 through a
/// follower, the leader is cut off, `scale` 6 is committed through the other voter, the leader is
/// healed; between those steps a placement of the second generation for a slot beyond the count and
/// one for a second surge, as the deposed leader's scheduler pass computed them, reach the state
/// machine through a voter. The allocation table of every voter is sampled every 2 ms.
async fn trial_con014(seed: u64, strict: bool) -> Trial {
    use std::sync::{
        Arc,
        atomic::{AtomicBool, AtomicI64, Ordering},
    };
    let hi = Arc::new(AtomicI64::new(0));
    let mut v = Vec::new();
    let mut rng = Rng::new(seed);
    let mut c = boot(98 + (seed % 12) as u8, 5).await;
    let world = c.world.clone();
    let admin = admin_credential(&c);
    let voters: Vec<usize> = {
        let ids = c.voters().await;
        ids.iter().filter_map(|id| c.idx_of(*id)).collect()
    };
    assert_eq!(voters.len(), 3);
    let app = |image: &str, scale: u32| {
        app_json("roll")
            .image(image)
            .scale(scale)
            .cpu(0.01)
            .memory(16 << 20)
            .health("/h")
            .build()
    };
    let api = |i: usize| V2::node_tls(&c, i, Some(&admin));
    let a0 = api(voters[0]);
    let d1 = a0.deploy(app("fixture/p:1", 5)).await.ok();
    a0.wait_ready(&cw::dep_id(&d1), Duration::from_secs(120))
        .await;
    let digest2 = world.resolve("docker.io/fixture/p:2");
    world.set_healthy(&digest2, false);
    let stop = Arc::new(AtomicBool::new(false));
    let paths: Vec<_> = voters.iter().map(|i| c.nodes[*i].cfg.state_db()).collect();
    let sampler = {
        let (stop, hi) = (stop.clone(), hi.clone());
        if !strict {
            hi.store(5, Ordering::Relaxed);
        }
        std::thread::spawn(move || con014_sampler(paths, stop, hi))
    };
    a0.deploy(app("fixture/p:2", 5)).await.ok();
    wait_until(Duration::from_secs(60), "the surge copy is placed", || {
        let w = world.clone();
        async move { (w.running_of("roll/main/").len() >= 6).then_some(()) }
    })
    .await;
    tokio::time::sleep(Duration::from_millis(rng.below(300))).await;
    let leader = c.leader().await;
    let others: Vec<usize> = voters.iter().copied().filter(|i| *i != leader).collect();
    let (via, other) = (others[0], others[1]);
    let mut ok2 = false;
    for _ in 0..100 {
        if api(via).deploy(app("fixture/p:2", 2)).await.is_success() {
            ok2 = true;
            break;
        }
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
    chk!(v, ok2, "scale 2 never accepted");
    // Late placements of a deposed leader's pass: a slot beyond the committed count, a second surge.
    let dbp = c.nodes[leader].cfg.state_db();
    let gen2 = qn(
        &dbp,
        "SELECT generation FROM resource WHERE kind='pod' AND app='roll' AND name='main'",
    ) as u64;
    let digest_row = q1(
        &dbp,
        "SELECT digest FROM allocation WHERE instance LIKE 'roll/main/%' ORDER BY generation DESC LIMIT 1",
    )
    .unwrap_or_default();
    let m = |i: usize| c.nodes[i].id();
    let mut late = Vec::new();
    for (slot, node) in [(4u32, other), (1u32, via)] {
        let cmd = Command::Allocate {
            instance: InstanceId::new("roll", "main", slot),
            machine: m(node),
            generation: gen2,
            digest: ImageDigest(digest_row.clone()),
        };
        let (o, effective) = deliver(&c, node, cmd).await;
        chk!(
            v,
            !effective,
            "a late placement of slot {slot} took effect: {o}"
        );
        late.push(o);
    }
    tokio::time::sleep(Duration::from_millis(rng.below(200))).await;
    c.partition(leader);
    if !strict {
        hi.store(6, Ordering::Relaxed);
    }
    let mut scaled = false;
    for _ in 0..200 {
        if api(other).deploy(app("fixture/p:2", 6)).await.is_success() {
            scaled = true;
            break;
        }
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
    chk!(
        v,
        scaled,
        "scale 6 never accepted after the leader was cut off"
    );
    tokio::time::sleep(Duration::from_millis(rng.below(400))).await;
    c.heal(leader);
    tokio::time::sleep(Duration::from_millis(500)).await;
    world.set_healthy(&digest2, true);
    let converge = Instant::now();
    loop {
        let pods = api(other).pods("roll").await;
        let running = world.running_of("roll/main/");
        if pods.len() == 6
            && pods.iter().all(|p| p["ready"] == json!(true))
            && running.len() == 6
            && running
                .iter()
                .all(|k| k.spec.image.0.contains("fixture/p@"))
        {
            break;
        }
        if converge.elapsed() > Duration::from_secs(300) {
            v.push(format!(
                "no convergence in 300 s: pods={} running={}",
                pods.len(),
                running.len()
            ));
            break;
        }
        tokio::time::sleep(Duration::from_millis(250)).await;
    }
    stop.store(true, Ordering::Relaxed);
    let sampled = sampler.join().unwrap();
    // Non-vacuous: the sampler saw the surge (a doubled slot, 6 active rows of 5) and enough samples.
    chk!(v, sampled.samples >= 50, "only {} samples", sampled.samples);
    chk!(v, sampled.max_doubled >= 1, "the sampler never saw a surge");
    for x in &sampled.violations {
        v.push(format!("bound violated: {x}"));
    }
    let info = format!(
        "samples={} max_active_rows={} max_doubled={} violation_window_ms={:?} late={late:?} converge_s={:.0}",
        sampled.samples,
        sampled.max_rows,
        sampled.max_doubled,
        sampled.window_ms,
        converge.elapsed().as_secs_f32()
    );
    c.shutdown_all().await;
    (seed, v, info)
}

fn con014_oracle() {
    assert!(con014_violation(2, 3, 3, 1, 2), "more slots than pods");
    assert!(con014_violation(5, 5, 7, 2, 4), "two doubled slots");
    assert!(con014_violation(5, 5, 7, 1, 4), "two surplus rows");
    assert!(con014_violation(2, 2, 2, 0, 2), "a slot at the count");
    assert!(!con014_violation(5, 5, 6, 1, 4), "one surge is the bound");
}

async fn trial_con014_relaxed(seed: u64) -> Trial {
    trial_con014(seed, false).await
}

async fn trial_con014_strict(seed: u64) -> Trial {
    trial_con014(seed, true).await
}

/// CON-014 (a), (c), (d) through `/v2`, in each seed a fresh cluster of 3 voters, a standby and a
/// worker: a 5-pod app updated to a new image whose pods never become ready is redeployed with
/// `scale` 2 through a follower, then the leader is cut off, `scale` 6 is committed through the other
/// voter and the leader healed, with two late placements of the deposed leader's pass delivered after
/// the scale-down (one for a slot beyond the committed count, one for a second surge): both are
/// rejected, and in the allocation table of every voter, sampled every 2 ms, at most one slot has
/// two active rows and the slots and active rows never exceed the highest count committed so far
/// (plus one surge row); the app converges to 6 ready pods of the new digest, so no extra copy is
/// left. The sampler must see a surge (non-vacuous), and `con014_violation` is checked on a state
/// that breaks each bound (the negative control inside the test). Counts: 5 seeds by default, the
/// record's 50 with `NCA_FULL=1`, five clusters at a time. The `docker ps` half is the live run;
/// criterion (b) at the committed count is `con014_slots_never_exceed_the_committed_count...`.
#[tokio::test(flavor = "multi_thread", worker_threads = 8)]
async fn con014_the_surge_bound_holds_with_a_deposed_leader_in_50_seeds() {
    con014_oracle();
    let n = count(5, 50) as u64;
    let bad = run_seeds("CON-014", 5, 0..n, trial_con014_relaxed).await;
    assert!(bad.is_empty(), "{bad:#?}");
}

/// CON-014 (b) at the committed count: the same scenario, the bound held at every sample against
/// the pod count the last commit set (the record: "the number of slots never exceeds the committed
/// pod count", "a scale-down ... leaves no extra copy behind"). Counts: 5 seeds by default, 50 with
/// `NCA_FULL=1`.
#[ignore = "PRODUCT: a /v2 redeploy that lowers `scale` commits the count without the stop intent of the dropped slots (state/deploy.rs deploy_apps; blueprint::scale does give it), so slots 2..4 stay active above a committed count of 2"]
#[tokio::test(flavor = "multi_thread", worker_threads = 8)]
async fn con014_slots_never_exceed_the_committed_count_after_a_scale_down_in_50_seeds() {
    con014_oracle();
    let n = count(5, 50) as u64;
    let bad = run_seeds("CON-014 strict", 5, 0..n, trial_con014_strict).await;
    assert!(bad.is_empty(), "{bad:#?}");
}

// ═════════════════════════════════════════ COR-016 ═════════════════════════════════════════

/// One seed of COR-016 through `/v2`: 3 controllers, apps `da` and `db` of 6 pods (4 of the 12 on each
/// machine), machine `seed % 3` drained with a 90 s timeout through another machine.
async fn trial_cor016(seed: u64) -> Trial {
    let mut v = Vec::new();
    let mut c = boot(126 + (seed % 20) as u8, 3).await;
    let admin = admin_credential(&c);
    let k = (seed % 3) as usize;
    let drained = c.nodes[k].id().to_string();
    let api = V2::node_tls(&c, (k + 1) % 3, Some(&admin));
    let app = |id: &str, scale: u32| {
        app_json(id)
            .image(&format!("fixture/{id}:1"))
            .scale(scale)
            .cpu(0.01)
            .memory(16 << 20)
            .build()
    };
    let voters_before = c.voters().await;
    let dep = api
        .deploy_batch(vec![app("da", 6), app("db", 6)])
        .await
        .ok();
    api.wait_ready(&cw::dep_id(&dep), Duration::from_secs(120))
        .await;
    let dc_deployed = std::sync::atomic::AtomicBool::new(false);
    let pods_on = |api: V2, machine: String| {
        let with_dc = dc_deployed.load(std::sync::atomic::Ordering::Relaxed);
        async move {
            let mut out = Vec::new();
            let apps: &[&str] = if with_dc {
                &["da", "db", "dc"]
            } else {
                &["da", "db"]
            };
            for &a in apps {
                for p in api.pods(a).await {
                    if p["machine_id"] == json!(machine) {
                        out.push((a, p));
                    }
                }
            }
            out
        }
    };
    let before = pods_on(api.clone(), drained.clone()).await;
    chk!(
        v,
        before.len() >= 3
            && before.iter().all(|(_, p)| p["ready"] == json!(true))
            && before.iter().any(|(a, _)| *a == "da")
            && before.iter().any(|(a, _)| *a == "db"),
        "the precondition: the machine holds at least 3 ready pods of both apps: {} pod(s)",
        before.len()
    );
    let t0 = Instant::now();
    let r = api.drain(&drained, Some(90_000)).await;
    chk!(v, r.status == 202, "drain: {}", r.summary());
    let m = api.get(&format!("/v2/machines/{drained}")).await.json;
    chk!(
        v,
        m["status"] == json!("draining"),
        "the machine is not draining after the call: {}",
        m["status"]
    );
    let done = mach::wait_drain_over(&api, &drained, 90).await;
    let took = t0.elapsed();
    chk!(
        v,
        done["state"] == json!("completed") && took < Duration::from_secs(90),
        "drain ended {} after {took:?}",
        done["state"]
    );
    let after = pods_on(api.clone(), drained.clone()).await;
    chk!(
        v,
        after.is_empty(),
        "the drained machine still holds {} pod(s)",
        after.len()
    );
    let mut gone = false;
    for _ in 0..300 {
        if c.world.running_on(k).is_empty() {
            gone = true;
            break;
        }
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
    chk!(v, gone, "containers are left on the drained machine");
    for a in ["da", "db"] {
        let pods = api.pods(a).await;
        chk!(
            v,
            pods.len() == 6
                && pods
                    .iter()
                    .all(|p| p["ready"] == json!(true) && p["machine_id"] != json!(drained)),
            "{a}: {} pods, not all ready elsewhere",
            pods.len()
        );
    }
    let m = api.get(&format!("/v2/machines/{drained}")).await.json;
    chk!(
        v,
        m["status"] == json!("draining"),
        "status after the drain: {}",
        m["status"]
    );
    chk!(
        v,
        c.voters().await == voters_before,
        "the voter set changed"
    );
    // No pod lands on it any more.
    api.deploy(app("dc", 4)).await.ok();
    dc_deployed.store(true, std::sync::atomic::Ordering::Relaxed);
    let dc = tokio::time::timeout(Duration::from_secs(60), async {
        loop {
            let p = api.pods("dc").await;
            if p.len() == 4 && p.iter().all(|x| x["ready"] == json!(true)) {
                return p;
            }
            tokio::time::sleep(Duration::from_millis(200)).await;
        }
    })
    .await;
    chk!(
        v,
        dc.is_ok(),
        "the app deployed after the drain did not come up"
    );
    chk!(
        v,
        pods_on(api.clone(), drained.clone()).await.is_empty(),
        "a pod landed on the drained machine"
    );
    let info = format!(
        "drained_node={k} pods_before={} drain_s={:.1}",
        before.len(),
        took.as_secs_f32()
    );
    c.shutdown_all().await;
    (seed, v, info)
}

/// COR-016 [B] on a simulated cluster of 3 nodes: in each seed `da` and `db` (6 pods each) run, the
/// machine of the seed (`seed % 3`) holds at least 3 ready pods of both apps (the precondition,
/// which is also the check's negative control: the zero-pod check reads non-zero before the call), and
/// `machines.drain` is called through another machine. Pass in every seed: the call is accepted and
/// the machine reads `draining`, the drain completes within 90 s, no pod and no container is left on
/// the machine, both apps have 6 ready pods on the others, the machine stays `draining`, the voter
/// set is unchanged, and an app deployed afterwards puts no pod on it. Seeds: 10 by default, the
/// record's 50 with `NCA_FULL=1`, five clusters at a time. The `docker ps` half is the live run.
#[tokio::test(flavor = "multi_thread", worker_threads = 8)]
async fn cor016_drain_moves_every_pod_off_in_50_seeds() {
    let n = count(10, 50) as u64;
    let bad = run_seeds("COR-016", 5, 0..n, trial_cor016).await;
    assert!(bad.is_empty(), "{bad:#?}");
}
