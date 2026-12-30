#[allow(dead_code)]
#[path = "../../../../../../daemon/tests/support/fakes.rs"]
mod fakes;

mod network;
use nabedra_container_apps::{Node, NodeConfig, cluster};
use std::path::PathBuf;

async fn start(cfg: &NodeConfig, world: &std::sync::Arc<fakes::FakeWorld>) -> Node {
    Node::start(
        cfg.clone(),
        world.runtime(0),
        network::new(cfg),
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
        extra_webhook_roots: vec![PathBuf::from("ca.crt")],
        ..NodeConfig::default()
    };
    let world = fakes::FakeWorld::new();
    let first = start(&cfg, &world).await;
    cluster::init(
        &first,
        cluster::InitOptions {
            name: "accounting".into(),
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
    for _ in 0..2 {
        let node = start(&cfg, &world).await;
        // Attach the app listener to the address assigned by the scheduler.
        let pods = world.clone();
        let task = tokio::spawn(async move {
            loop {
                for pod in pods.running() {
                    if let Some(ip) = pod.spec.ip
                        && pod.spec.env.get("FIXTURE_ROLE").map(String::as_str) == Some("db")
                    {
                        std::fs::write("pod-db", ip.to_string()).unwrap();
                        return;
                    }
                }
                tokio::time::sleep(std::time::Duration::from_millis(100)).await;
            }
        });
        println!("started");
        std::io::stdin().read_line(&mut String::new()).unwrap();
        task.abort();
        node.shutdown().await;
    }
}
