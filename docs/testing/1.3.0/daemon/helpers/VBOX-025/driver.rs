#[allow(dead_code)]
#[path = "../../../../../../daemon/tests/support/fakes.rs"]
mod fakes;
#[path = "../VBOX-013/network.rs"]
mod network;
use nabedra_container_apps::{HostNet, Node, NodeConfig, cluster};
use std::{path::PathBuf, sync::Arc, time::Duration};

async fn start(cfg: &NodeConfig, worker: bool) -> Node {
    let net: Arc<dyn HostNet> = if worker {
        network::new(cfg)
    } else {
        fakes::FakeNet::new()
    };
    Node::start(
        cfg.clone(),
        fakes::FakeWorld::new().runtime(0),
        net,
        fakes::FakeProxy::new(),
    )
    .await
    .unwrap()
}

fn line() -> String {
    let mut input = String::new();
    std::io::stdin().read_line(&mut input).unwrap();
    input.trim().to_owned()
}

#[tokio::main(worker_threads = 3)]
async fn main() {
    let home = PathBuf::from(std::env::args_os().nth(1).unwrap());
    let worker = home.ends_with("worker");
    let peer = "10.90.23.1:7400".parse().unwrap();
    let listen = if worker {
        "10.90.23.2:7400".parse().unwrap()
    } else {
        peer
    };
    let cfg = NodeConfig {
        data_dir: home.join("data"),
        config_path: home.join("config.json"),
        socket_path: home.join("nca.sock"),
        listen,
        advertise: Some(listen),
        dns_port: 0,
        capacity_grace: Duration::from_secs(2),
        ..NodeConfig::default()
    };
    let first = start(&cfg, worker).await;
    if worker {
        cluster::join(
            &first,
            cluster::JoinOptions {
                peer,
                token: line(),
                cell: cfg.cell.clone(),
                advertise: cfg.advertise,
                ingress: false,
                admin_sans: vec![],
                reserve: Default::default(),
            },
        )
        .await
        .unwrap();
    } else {
        cluster::init(
            &first,
            cluster::InitOptions {
                name: "storage".into(),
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
    }
    first.shutdown().await;
    let node = start(&cfg, worker).await;
    println!("started");
    line();
    node.shutdown().await;
}
