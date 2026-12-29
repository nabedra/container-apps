#[allow(dead_code)]
#[path = "../../../../../../daemon/tests/support/fakes.rs"]
mod fakes;
#[path = "../VBOX-013/network.rs"]
mod network;
use nabedra_container_apps::{HostNet, Node, NodeConfig, api::client::Client, cluster};
use serde_json::{Value, json};
use std::path::PathBuf;

async fn start(cfg: &NodeConfig, world: &std::sync::Arc<fakes::FakeWorld>) -> Node {
    Node::start(
        cfg.clone(),
        world.runtime(0),
        if cfg.data_dir.parent().unwrap().ends_with("ready") {
            network::new(cfg) as std::sync::Arc<dyn HostNet>
        } else {
            fakes::FakeNet::new()
        },
        fakes::FakeProxy::new(),
    )
    .await
    .unwrap()
}

#[tokio::main(worker_threads = 3)]
async fn main() {
    let home = PathBuf::from(std::env::args_os().nth(1).unwrap());
    let joining = !home.ends_with("ready");
    let peer = "10.90.23.1:7400".parse().unwrap();
    let listen = if joining {
        if home.ends_with("second") {
            "10.90.23.2:7400".parse().unwrap()
        } else {
            "10.90.23.3:7400".parse().unwrap()
        }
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
        extra_webhook_roots: vec![home.parent().unwrap().join("ca.crt")],
        ..NodeConfig::default()
    };
    let world = fakes::FakeWorld::new();
    let first = start(&cfg, &world).await;
    if joining {
        let api = Client::local(home.parent().unwrap().join("ready/nca.sock"));
        let invite: Value = api
            .request(
                "POST",
                "/v3/machines:invite",
                Some(&json!({"role":"controller"})),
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
    } else {
        cluster::init(
            &first,
            cluster::InitOptions {
                name: "links".into(),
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
    for _ in 0..if joining { 1 } else { 2 } {
        let node = start(&cfg, &world).await;
        println!("started");
        loop {
            let mut line = String::new();
            std::io::stdin().read_line(&mut line).unwrap();
            if line.trim() != "transfer" {
                break;
            }
            let raft = node.cluster.as_ref().unwrap().raft.as_ref().unwrap();
            let target = raft
                .membership()
                .voters
                .into_iter()
                .find(|id| *id != raft.me())
                .unwrap();
            let ok = raft.transfer_leader(target).await.is_ok();
            println!("handoff {target} {ok}");
        }
        node.shutdown().await;
    }
}
