//! WP1 has no create route. Use the same library as nca and its existing
//! integration adapters for unrelated app scheduling, networking and ingress.
//! The sandbox path uses Docker directly via cfg.docker_socket.
#[allow(dead_code)]
#[path = "../../../../../../daemon/tests/support/fakes.rs"]
mod fakes;
use nabedra_container_apps::{Node, NodeConfig, api::client::Client, cluster, sandbox, update};
use serde_json::{Value, json};
use std::{
    path::{Path, PathBuf},
    process::Command,
    time::Duration,
};
use tokio::time::{sleep, timeout};

fn hash(path: &Path) -> String {
    let output = Command::new("sha256sum").arg(path).output().unwrap();
    assert!(output.status.success());
    String::from_utf8(output.stdout).unwrap()[..64].to_owned()
}

async fn node(cfg: &NodeConfig) -> Node {
    Node::start(
        cfg.clone(),
        fakes::FakeWorld::new().runtime(0),
        fakes::FakeNet::new(),
        fakes::FakeProxy::new(),
    )
    .await
    .unwrap()
}

async fn state(api: &Client, machine: &str, expected: &str) {
    let mut previous = String::new();
    timeout(Duration::from_secs(180), async {
        loop {
            let got: Result<Value, _> = api
                .request("GET", &format!("/v3/machines/{machine}"), None, &[])
                .await;
            if let Ok(value) = got {
                let fact = value["sandboxes"].as_str().unwrap_or("");
                if fact != previous {
                    println!("sandbox fact {fact}");
                    previous = fact.to_owned();
                }
                if fact == expected {
                    return;
                }
                assert!(
                    !(fact == "ready" && expected != "ready"),
                    "unexpected ready"
                );
                if fact.starts_with("check the signed") {
                    panic!("provision failed");
                }
            }
            sleep(Duration::from_millis(150)).await;
        }
    })
    .await
    .expect("machine fact deadline");
}

#[tokio::main(worker_threads = 3)]
async fn main() {
    tracing_subscriber::fmt()
        .without_time()
        .with_ansi(false)
        .with_max_level(tracing_subscriber::filter::LevelFilter::WARN)
        .init();
    let mut args = std::env::args().skip(1);
    let home = PathBuf::from(args.next().unwrap());
    let case = args.next().unwrap();
    let id = args.next().unwrap();
    let source = args.next().unwrap();
    let listen = "127.0.0.1:7400".parse().unwrap();
    let cfg = NodeConfig {
        data_dir: home.join("data"),
        config_path: home.join("config.json"),
        socket_path: home.join("nca.sock"),
        listen,
        advertise: Some(listen),
        dns_port: 0,
        ..NodeConfig::default()
    };
    let first = node(&cfg).await;
    let machine = cluster::init(
        &first,
        cluster::InitOptions {
            name: "runtime".into(),
            advertise: listen,
            pod_cidr: "100.64.0.0/10".parse().unwrap(),
            machine_prefix: 24,
            restore: None,
            restore_authority: None,
            admin_sans: Vec::new(),
            reserve: Default::default(),
        },
    )
    .await
    .unwrap()
    .machine
    .to_string();
    first.shutdown().await;
    let api = Client::local(cfg.socket_path.clone());
    let setup = node(&cfg).await;
    // Keep the machine incapable until the local source has been declared.
    state(&api, &machine, "install xfsprogs for mkfs.xfs").await;
    let body = json!({"resources":[{"kind":"updates","spec":{"automatic":false,"source":source}}]});
    let _: Value = api
        .request("POST", "/v3/deploy", Some(&body), &[])
        .await
        .unwrap();
    setup.shutdown().await;
    std::os::unix::fs::symlink(home.join("formatter"), home.join("bin/mkfs.xfs")).unwrap();
    let daemon = node(&cfg).await;
    let data = &cfg.data_dir;
    if case == "corrupt" || case == "untrusted" {
        state(
            &api,
            &machine,
            "check the signed release, image and machine log",
        )
        .await;
        assert!(update::sandbox::ready(data).is_err());
        assert!(
            !data
                .join("sandbox-runtime")
                .join(nabedra_container_apps::VERSION)
                .exists()
        );
        assert!(!data.join("sandboxes").exists());
        println!("rejected before installation, no engine or disk");
        daemon.shutdown().await;
        return;
    }
    state(&api, &machine, "ready").await;
    let rt = update::sandbox::ready(data).unwrap();
    println!("signed image {}", rt.default_image);
    let digest = rt.default_image.split_once("@sha256:").unwrap().1;
    let base = data.join(format!("sandboxes/images/{digest}.ext4"));
    let before = hash(&base);
    println!("source before {before}");
    let vm = sandbox::start(
        &cfg,
        sandbox::Spec {
            id: id.clone(),
            incarnation: 1,
            hostname: "sample".into(),
            cpu: 2,
            memory_bytes: 2 << 30,
            disk_bytes: 4 << 30,
            image: None,
        },
        None,
    )
    .await
    .unwrap();
    let unit = format!("nca-sandbox@{id}.service");
    let output = Command::new("systemctl")
        .args(["show", "-p", "MainPID", "--value", &unit])
        .output()
        .unwrap();
    let pid = String::from_utf8(output.stdout)
        .unwrap()
        .trim()
        .parse::<u32>()
        .unwrap();
    assert!(pid > 1);
    let proc = PathBuf::from(format!("/proc/{pid}"));
    for (name, file) in [
        ("exe", rt.engine),
        ("root/kernel", rt.kernel),
        ("root/tools.ext4", rt.tools),
    ] {
        let got = hash(&proc.join(name));
        println!("running {name} {got}");
        assert_eq!(got, hash(&file));
    }
    let script = r#"set -eu
for i in $(seq 1 100); do [ "$(cat /proc/1/comm)" != systemd ] || break; sleep .1; done
echo pid1=$(cat /proc/1/comm) kernel=$(uname -r) marker=$(cat /vbox024)
test "$(cat /proc/1/comm)" = systemd
test "$(cat /vbox024)" = original
awk '$2=="/.nca"{print $1,$2,$3,$4; if ($4 ~ /^ro,/) f=1} END{exit !f}' /proc/mounts
test -x /.nca/nca-guest
sha256sum /.nca/nca-guest
if touch /.nca/vbox-write; then exit 31; fi
echo changed >/vbox024
sync
echo writable=$(cat /vbox024)
test "$(cat /vbox024)" = changed"#;
    let result = vm
        .exec(
            &["/bin/sh".into(), "-c".into(), script.into()],
            "/",
            Duration::from_secs(30),
        )
        .await
        .unwrap();
    for (_, chunk) in result.chunks {
        print!("{}", String::from_utf8_lossy(&chunk));
    }
    sandbox::stop(data, &id, 1, false).await.unwrap();
    let after = hash(&base);
    println!("source after {after}");
    assert_eq!(after, before);
    assert_eq!(result.code, 0);
    daemon.shutdown().await;
}
