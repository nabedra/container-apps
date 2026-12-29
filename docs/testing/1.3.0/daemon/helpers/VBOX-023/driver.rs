//! A single real controller and VM host. Only the unrelated app, bridge
//! and ingress adapters use the existing integration doubles.
#[allow(dead_code)]
#[path = "../../../../../../daemon/tests/support/fakes.rs"]
mod fakes;
use nabedra_container_apps::{Node, NodeConfig, cluster};
use std::path::PathBuf;

async fn start(cfg: &NodeConfig) -> Node {
    Node::start(
        cfg.clone(),
        fakes::FakeWorld::new().runtime(0),
        fakes::FakeNet::new(),
        fakes::FakeProxy::new(),
    )
    .await
    .unwrap()
}

#[tokio::main(worker_threads = 3)]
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
        ..NodeConfig::default()
    };
    let first = start(&cfg).await;
    cluster::init(
        &first,
        cluster::InitOptions {
            name: "commands".into(),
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
