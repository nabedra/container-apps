#[allow(dead_code)]
#[path = "../../../../../../daemon/tests/support/fakes.rs"]
mod fakes;
#[path = "../VBOX-013/network.rs"]
mod network;
mod log;
use nabedra_container_apps::{Node, NodeConfig, cluster};
use std::path::PathBuf;

async fn start(cfg: &NodeConfig) -> Node {
    Node::start(
        cfg.clone(),
        fakes::FakeWorld::new().runtime(0),
        network::new(cfg),
        std::sync::Arc::new(nabedra_container_apps::proxy::Edge::new(
            std::sync::Arc::new(cfg.clone()),
        )),
    )
    .await
    .unwrap()
}

#[tokio::main(worker_threads = 3)]
async fn main() {
    log::start();
    std::fs::write("host.pid", std::process::id().to_string()).unwrap();
    let home = PathBuf::from(std::env::args_os().nth(1).unwrap());
    let listen = "10.90.23.1:7400".parse().unwrap();
    let mut cfg = NodeConfig {
        data_dir: home.join("data"),
        config_path: home.join("config.json"),
        socket_path: home.join("nca.sock"),
        listen,
        advertise: Some(listen),
        dns_port: 0,
        ..NodeConfig::default()
    };
    // Keep 9 GiB allocatable, so the capacity control needs only one more guest.
    let facts = nabedra_container_apps::machine::facts::measure(&cfg.data_dir, None).await;
    cfg.reserve.memory_bytes = Some(facts.memory_bytes.unwrap().saturating_sub(9 << 30));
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
