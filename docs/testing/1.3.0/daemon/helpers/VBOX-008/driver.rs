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
    let worker = !home.ends_with("ready");
    let peer = std::env::args().nth(2).unwrap().parse().unwrap();
    let listen = if worker {
        std::env::args().nth(3).unwrap().parse().unwrap()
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
        idle_after: Duration::from_secs(15),
        ..NodeConfig::default()
    };
    if home.join("driver.pid").exists() {
        let stale = start(&cfg, worker).await;
        println!("restarted");
        line();
        stale.shutdown().await;
        return;
    }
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
    std::fs::write(home.join("driver.pid"), std::process::id().to_string()).unwrap();
    println!("started");
    line();
    node.shutdown().await;
}
