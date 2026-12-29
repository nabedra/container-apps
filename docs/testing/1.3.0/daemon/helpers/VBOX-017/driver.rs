//! Use the same adapters as VBOX-024. Only unrelated app, network and ingress
//! operations use doubles. The controller and worker are separate processes.
#[allow(dead_code)]
#[path = "../../../../../../daemon/tests/support/fakes.rs"]
mod fakes;
use nabedra_container_apps::{
    Node, NodeConfig, api::client::Client, cluster, machine::facts, sandbox,
};
use serde_json::{Value, json};
use std::{path::PathBuf, time::Duration};

#[unsafe(no_mangle)]
pub static VBOX017_ARM: [u8; 7] = *b"aarch64";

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

async fn burn(data: &std::path::Path, id: &str) {
    let vm = sandbox::inspect(data, id, 1).await.unwrap().unwrap();
    let script = r#"set -eu
n=$(grep -c '^processor' /proc/cpuinfo)
echo "vcpus=$n"
test "$n" = 4
pids=""
for i in 1 2 3 4; do
    (while :; do :; done) &
    pids="$pids $!"
done
sleep 15
kill $pids
wait"#;
    let output = vm
        .exec(
            &["/bin/sh".into(), "-c".into(), script.into()],
            "/",
            Duration::from_secs(30),
        )
        .await
        .unwrap();
    for (_, chunk) in output.chunks {
        print!("{}", String::from_utf8_lossy(&chunk));
    }
    assert_eq!(output.code, 0);
}

#[tokio::main(worker_threads = 3)]
async fn main() {
    std::hint::black_box(&VBOX017_ARM);
    let args: Vec<_> = std::env::args().collect();
    let home = PathBuf::from(&args[1]);
    let data = home.join("data");
    if args[2] == "burn" {
        return burn(&data, &args[3]).await;
    }
    let peer = "10.90.17.1:7400".parse().unwrap();
    let worker = args[2] != "controller";
    let listen = if worker {
        "10.90.17.2:7400".parse().unwrap()
    } else {
        peer
    };
    let mut cfg = NodeConfig {
        data_dir: data,
        config_path: home.join("config.json"),
        socket_path: home.join("nca.sock"),
        listen,
        advertise: Some(listen),
        dns_port: 0,
        ..NodeConfig::default()
    };
    let cap = facts::measure(&cfg.data_dir, None).await;
    match args[2].as_str() {
        "memory" => cfg.reserve.memory_bytes = Some(cap.memory_bytes.unwrap() - (3 << 30)),
        "cpu" => cfg.reserve.cpu_milli = Some(cap.cpu_milli.unwrap() - 750),
        "disk" => cfg.reserve.disk_bytes = Some(cap.disk_bytes.unwrap() - (3 << 30)),
        "controller" | "join" => {
            let node = start(&cfg).await;
            if worker {
                let api = Client::local(home.parent().unwrap().join("xfs/nca.sock"));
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
                    &node,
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
                    &node,
                    cluster::InitOptions {
                        name: "placement".into(),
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
            node.shutdown().await;
        }
        _ => panic!("unknown mode"),
    }
    let daemon = start(&cfg).await;
    std::io::stdin().read_line(&mut String::new()).unwrap();
    daemon.shutdown().await;
}
