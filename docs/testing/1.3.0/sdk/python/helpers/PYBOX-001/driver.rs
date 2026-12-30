//! One controller with the app runtime double, the bridge and firewall of VBOX-013, real KVM guests and the
//! production ingress. The double starts no container, so the AWS helper never runs here.
#[allow(dead_code)]
#[path = "../../../../../../../daemon/tests/support/fakes.rs"]
mod fakes;
#[path = "../../../../daemon/helpers/VBOX-013/network.rs"]
mod network;
use nabedra_container_apps::{Node, NodeConfig, cluster, proxy::Edge};
use std::{path::PathBuf, sync::Arc};

async fn start(cfg: &NodeConfig) -> Node {
    Node::start(
        cfg.clone(),
        fakes::FakeWorld::new().runtime(0),
        network::new(cfg),
        Arc::new(Edge::new(Arc::new(cfg.clone()))),
    )
    .await
    .unwrap()
}

#[tokio::main(worker_threads = 16)]
async fn main() {
    let home = PathBuf::from(std::env::args_os().nth(1).unwrap());
    let listen = "10.90.23.1:7400".parse().unwrap();
    let cfg = NodeConfig {
        data_dir: home.join("data"),
        config_path: home.join("config.json"),
        socket_path: home.join("nca.sock"),
        listen,
        advertise: Some(listen),
        dns_port: 0,
        // Nothing listens there: the check supplies its own wildcard and no order leaves the machine.
        acme_directory: "https://10.90.24.1:9443/directory".into(),
        ..NodeConfig::default()
    };
    let first = start(&cfg).await;
    cluster::init(
        &first,
        cluster::InitOptions {
            name: "examples".into(),
            advertise: listen,
            pod_cidr: "100.64.0.0/10".parse().unwrap(),
            machine_prefix: 24,
            restore: None,
            restore_authority: None,
            admin_sans: vec![],
            reserve: Default::default(),
        },
    )
    .await
    .unwrap();
    first.shutdown().await;
    // The check declares its private release before exposing mkfs.xfs.
    for _ in 0..2 {
        let node = start(&cfg).await;
        println!("started");
        std::io::stdin().read_line(&mut String::new()).unwrap();
        node.shutdown().await;
    }
}
