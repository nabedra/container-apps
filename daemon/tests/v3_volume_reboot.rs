//! A machine that was off has its containers and none of their mounts. An app with a volume
//! starts again only with its volume mounted, and one without a volume does not wait.

#![cfg(feature = "integration-faults")]

mod support;

use nabedra_container_apps::types::ContainerState;
use serde_json::{Value, json};
use std::path::Path;
use support::v3::{start_cluster_v3, wait_serving_v3};
use support::{Cluster, LONG, Op, wait_until};

const IMAGE: &str = "docker.io/fixture/reboot:1";
const DISK: &str = "vol-reboot";
const PODS: [&str; 2] = ["plain/main/0", "stored/main/0"];

/// The machine stops, its containers with it, and the mounts are gone.
async fn power_off(cluster: &mut Cluster) {
    cluster.kill(0).await;
    for pod in PODS {
        assert_eq!(cluster.world.exit_with(pod, 137), 1, "{pod} ran");
    }
    let mounts = cluster.nodes[0].cfg.volumes_dir().join("_mounts");
    let mut gone = 0;
    for entry in std::fs::read_dir(mounts).unwrap().flatten() {
        if entry.file_name().to_string_lossy().ends_with(".mounted") {
            std::fs::remove_file(entry.path()).unwrap();
            gone += 1;
        }
    }
    assert_eq!(gone, 1, "one volume was mounted");
}

async fn pod(cluster: &Cluster, app: &str) -> Option<Value> {
    let path = format!("/v3/apps/{app}/pods");
    let pods = cluster.admin_of(0).list_all(&path).await.ok()?;
    pods.into_iter().next()
}

async fn ready(cluster: &Cluster, app: &str) {
    wait_until(LONG, &format!("{app} is ready"), || async {
        (pod(cluster, app).await?["state"] == "ready").then_some(())
    })
    .await;
}

/// The ids of the running containers of `alloc`.
fn running(cluster: &Cluster, alloc: &str) -> Vec<String> {
    let containers = cluster.world.containers().into_iter();
    containers
        .filter(|c| c.state == ContainerState::Running && !c.removed)
        .filter(|c| c.alloc().as_deref() == Some(alloc))
        .map(|c| c.id)
        .collect()
}

fn starts_since(cluster: &Cluster, seq: u64, alloc: &str) -> usize {
    let calls = cluster.world.calls_since(seq).into_iter();
    calls
        .filter(|c| c.op == Op::Start && c.alloc.as_deref() == Some(alloc))
        .count()
}

fn mounts(fake: &Path) -> usize {
    let journal = std::fs::read_to_string(fake.join("journal")).unwrap();
    journal.lines().filter(|l| l.starts_with("mount ")).count()
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_container_starts_again_only_with_its_volume() {
    let mut cluster = start_cluster_v3(236, &[false]).await;
    let fake = cluster.tmp.path().join("fake-disks");
    cluster.kill(0).await;
    cluster.nodes[0].cfg.fake_block_devices = Some(fake.clone());
    cluster.start(0).await;
    wait_serving_v3(&cluster, 0, true).await;

    let app = |id: &str, volumes: Value| {
        json!({"kind": "app", "spec": {"id": id, "image": IMAGE, "port": null, "scale": 1,
            "reserved_cpu": 0.05, "reserved_memory": 32 << 20, "volumes": volumes}})
    };
    let disk = json!({"/data": {"name": "data", "type": "persistent", "size": 32 << 20}});
    let batch = json!({"resources": [
        {"kind": "job", "spec": {"id": "provider", "image": IMAGE, "infrastructure": true,
            "on": ["volume.*"], "reserved_cpu": 0.05, "reserved_memory": 32 << 20, "timeout": 1_000}},
        app("plain", json!({})),
        app("stored", disk),
    ]});
    let api = cluster.admin_of(0);
    api.post("/v3/deploy", batch).await.unwrap();
    let request = wait_until(LONG, "the disk is asked for", || async {
        let events = cluster.nodes[0].cluster().group_state()?.clone();
        let asked = events.events(0, &["volume.create".into()], 10).ok()?;
        Some(asked.first()?.data["request_id"].as_str()?.to_owned())
    })
    .await;
    let done = format!("/v3/volumes/{request}:done");
    api.post(&done, json!({"external_id": DISK})).await.unwrap();
    ready(&cluster, "plain").await;
    ready(&cluster, "stored").await;
    let before = running(&cluster, "stored/main/0");
    assert_eq!((before.len(), mounts(&fake)), (1, 1));

    // The machine is back before its disk is.
    power_off(&mut cluster).await;
    let (device, away) = (fake.join(DISK), fake.join("away"));
    std::fs::rename(&device, &away).unwrap();
    std::fs::write(&device, "no disk").unwrap();
    let seq = cluster.world.last_seq();
    cluster.start(0).await;
    wait_serving_v3(&cluster, 0, true).await;
    wait_until(LONG, "plain starts again", || async {
        (running(&cluster, "plain/main/0").len() == 1).then_some(())
    })
    .await;
    let waiting = wait_until(LONG, "stored starts or says why not", || async {
        if starts_since(&cluster, seq, "stored/main/0") > 0 {
            return Some("it started without its volume".to_owned());
        }
        let pod = pod(&cluster, "stored").await?;
        let why = pod["message"].as_str()?;
        (why.contains("volume") && pod["state"] == "pending").then(|| why.to_owned())
    })
    .await;
    assert!(
        waiting.starts_with("cannot mount volume data-0: "),
        "{waiting}"
    );

    // The disk appears: the same container starts, after the mount.
    std::fs::remove_file(&device).unwrap();
    std::fs::rename(&away, &device).unwrap();
    ready(&cluster, "stored").await;
    assert_eq!(running(&cluster, "stored/main/0"), before);
    assert_eq!(starts_since(&cluster, seq, "stored/main/0"), 1);
    assert_eq!(mounts(&fake), 2);
    cluster.shutdown_all().await;
}
