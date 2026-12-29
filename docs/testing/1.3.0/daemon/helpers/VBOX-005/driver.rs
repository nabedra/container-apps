#[allow(dead_code)]
#[path = "../../../../../../daemon/tests/support/fakes.rs"]
mod fakes;
#[path = "../VBOX-013/network.rs"]
mod network;
use nabedra_container_apps::{Node, NodeConfig, api::client::Client, cluster, machine::facts};
use serde_json::{Value, json};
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
    let worker = home.ends_with("worker");
    let peer = "10.90.23.1:7400".parse().unwrap();
    let listen = if worker {
        "10.90.23.2:7400".parse().unwrap()
    } else {
        peer
    };
    let mut cfg = NodeConfig {
        data_dir: home.join("data"),
        config_path: home.join("config.json"),
        socket_path: home.join("nca.sock"),
        listen,
        advertise: Some(listen),
        ..NodeConfig::default()
    };
    let world = fakes::FakeWorld::new();
    let first = start(&cfg, &world).await;
    if worker {
        let api = Client::local(home.parent().unwrap().join("ready/nca.sock"));
        let invite: Value = api
            .request(
                "POST",
                "/v3/machines:invite",
                Some(&json!({"role":"worker"})),
                &[],
            )
            .await
            .unwrap();
        let path = format!("/v3/tokens/{}:confirm", invite["id"].as_str().unwrap());
        let _: Value = api
            .request("POST", &path, Some(&json!({})), &[])
            .await
            .unwrap();
        cluster::join(
            &first,
            cluster::JoinOptions {
                peer,
                token: invite["value"].as_str().unwrap().into(),
                cell: None,
                advertise: Some(listen),
                ingress: false,
                admin_sans: vec![],
                reserve: Default::default(),
            },
        )
        .await
        .unwrap();
        // Keep one memory slot for the remote listener. All clients run on the controller.
        let cap = facts::measure(&cfg.data_dir, None).await;
        cfg.reserve.cpu_milli = Some(cap.cpu_milli.unwrap() - 1500);
        cfg.reserve.memory_bytes = Some(cap.memory_bytes.unwrap() - (1536 << 20));
    } else {
        cluster::init(
            &first,
            cluster::InitOptions {
                name: "destinations".into(),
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
    for _ in 0..if worker { 1 } else { 2 } {
        let node = start(&cfg, &world).await;
        // The check launches containers at these allocated addresses on nca0.
        let pods = world.clone();
        let task = tokio::spawn(async move {
            loop {
                for pod in pods.running() {
                    if let Some(ip) = pod.spec.ip {
                        for name in ["db", "other"] {
                            if pod.spec.env.get("FIXTURE_ROLE").map(String::as_str) == Some(name) {
                                let path = format!("pod-{name}");
                                if !std::path::Path::new(&path).exists() {
                                    std::fs::write(&path, ip.to_string()).unwrap();
                                }
                            }
                        }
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
