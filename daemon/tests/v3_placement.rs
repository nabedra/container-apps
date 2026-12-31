//! VPOD-001 placement through the v3 API and three real Raft voters.

#[path = "support/machines.rs"]
mod mach;
mod support;

use mach::{Fleet, MIB, Spec};
use nabedra_container_apps::{
    cluster::{InitOptions, init, keys},
    raft::TypeConfig,
    state::{RaftApplyEntry, StateReader, StateStore},
    types::{
        AllocationRecord, AllocationState, Command, Entry, FactsReport, ImageDigest, InstanceId,
        MachineId, Outcome, ReserveRequest, now_ms,
    },
};
use openraft::{EntryPayload, type_config::alias::EntryOf};
use serde_json::{Value, json};
use std::{collections::BTreeMap, time::Duration};
use support::{Admin, LONG, Op, Rng, db, wait_until};

const WORKERS: [usize; 4] = [3, 4, 5, 6];
const DISK: u64 = 128 * MIB;
const IMAGE: &str = "docker.io/fixture/placement:1";
const AMD64_IMAGE: &str = "docker.io/fixture/placement-amd64:1";
const DIGEST: &str = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";

fn trace(stage: &str, data: Value) {
    println!("{}", json!({"stage":stage,"at_ms":now_ms(),"data":data}));
}

fn spec(id: &str, cpu: f64, memory_mib: u64, labels: Value) -> Value {
    json!({"id":id,"image":IMAGE,"port":null,"scale":1,"requires":labels,
        "reserved_cpu":cpu,"reserved_memory":memory_mib*MIB,"max_cpu":2,"max_memory":1024*MIB,
        "stop_timeout":5_000})
}

struct Fixture(Fleet);

impl Fixture {
    async fn start() -> Self {
        mach::set_first_id(164);
        let mut f = Fleet::empty(0, 7, true).await;
        #[cfg(feature = "integration-faults")]
        let fake_disks = f.c.tmp.path().join("fake-disks");
        for n in &mut f.c.nodes {
            n.cfg.snapshot_logs_since_last = 20_000;
            n.cfg.capacity_grace = Duration::from_secs(2);
            n.cfg.capacity_repeat = Duration::from_secs(120);
            #[cfg(feature = "integration-faults")]
            {
                n.cfg.fake_block_devices = Some(fake_disks.clone());
            }
        }
        f.c.start(0).await;
        let initialized = init(
            f.c.nodes[0].node.as_ref().unwrap(),
            InitOptions {
                name: "placement".into(),
                advertise: f.c.nodes[0].advertise(),
                pod_cidr: "100.64.0.0/10".parse().unwrap(),
                machine_prefix: 24,
                restore: None,
                restore_authority: None,
                admin_sans: Vec::new(),
                reserve: ReserveRequest::default(),
            },
        )
        .await
        .unwrap();
        f.c.nodes[0].machine = Some(initialized.machine);
        let mut f = Self(f);
        f.restart(0).await;
        for n in 1..7 {
            let role = if n < 3 { "controller" } else { "worker" };
            let api = f.api().await;
            let token = api
                .post("/v3/machines:invite", json!({"role":role}))
                .await
                .unwrap();
            api.post(
                &format!("/v3/tokens/{}:confirm", token["id"].as_str().unwrap()),
                json!({}),
            )
            .await
            .unwrap();
            let peer = f.leader().await;
            f.0.c
                .try_join(n, peer, token["value"].as_str().unwrap())
                .await
                .unwrap();
            f.restart(n).await;
            wait_until(LONG, "joined worker reachable on the leader", || async {
                let record = f.state(f.current_leader()?).machine(f.id(n)).ok()??;
                (record.joined && record.reachable).then_some(())
            })
            .await;
        }
        wait_until(LONG, "three voting controllers", || async {
            let leader = f.current_leader()?;
            let raft = f.0.c.nodes[leader].cluster().raft.as_ref()?;
            (raft.membership().voters.len() == 3).then_some(())
        })
        .await;
        let mut profiles = vec![Spec::exact(0., 0, 0); 3];
        profiles.extend([
            Spec {
                disk: DISK,
                ..Spec::exact(0.5, 512, 0).zone("west")
            },
            Spec {
                disk: DISK,
                ..Spec::exact(0.499, 512, 0).zone("east")
            },
            Spec {
                disk: DISK,
                ..Spec::exact(0.5, 511, 0)
            },
            Spec {
                disk: DISK - 1,
                ..Spec::exact(0.5, 512, 0).arch("arm64").zone("west")
            },
        ]);
        for (n, profile) in profiles.iter().enumerate() {
            f.0.inject(n, profile).await;
        }
        for (n, profile) in profiles.iter().enumerate() {
            let path = format!("/v3/machines/{}", f.id(n));
            let expected = (
                profile.cpu_milli as i64,
                profile.memory as i64,
                profile.disk as i64,
            );
            wait_until(LONG, "machine shows its injected profile", || async {
                let node = f.current_leader()?;
                let machine = f.0.c.admin_of(node).get(&path).await.ok()?;
                let resources = mach::four(&machine["resources"]);
                (resources[0] == expected
                    && resources[1] == expected
                    && machine["architecture"] == json!(profile.arch)
                    && machine["zone"] == json!(profile.zone))
                .then_some(())
            })
            .await;
        }
        f.0.c.world.set_tag(IMAGE, DIGEST);
        f.0.c.world.set_tag(AMD64_IMAGE, DIGEST);
        f.0.c.world.set_platforms(AMD64_IMAGE, &["amd64"]);
        for n in WORKERS {
            f.label(n, json!({"fleet":"place","second":"yes"})).await;
        }
        let leader = f.leader().await;
        let state = f.state(leader);
        trace(
            "topology",
            json!({"leader":leader,"term":f.term(leader),"capacity_grace_ms":2000,
            "nodes":f.0.c.nodes.iter().map(|n| json!({"index":n.idx,"role":if n.idx<3{"controller"}else{"worker"},
                "record":state.machine(n.id()).unwrap()})).collect::<Vec<_>>()}),
        );
        f
    }

    fn id(&self, n: usize) -> MachineId {
        self.0.c.nodes[n].id()
    }

    async fn leader(&self) -> usize {
        wait_until(LONG, "a leader is elected", || async {
            self.current_leader()
        })
        .await
    }

    fn current_leader(&self) -> Option<usize> {
        self.0.c.nodes.iter().find_map(|node| {
            let raft = node.node.as_ref()?.cluster.as_ref()?.raft.as_ref()?;
            raft.leader()?.is_self.then_some(node.idx)
        })
    }

    async fn restart(&mut self, n: usize) {
        self.0.c.kill(n).await;
        self.0.c.start(n).await;
        self.wait_local(n).await;
        // A start measures the machine and writes its own size over the one that a test gave it,
        // so a test that gives one again has to come after that.
        wait_until(LONG, "this start has measured the machine", || async {
            let node = &self.0.c.nodes[n];
            let raw = node.node.as_ref()?.local.get(keys::FACTS).ok()??;
            let report: FactsReport = serde_json::from_slice(&raw).ok()?;
            (report.reserve == node.cfg.reserve).then_some(())
        })
        .await;
    }

    async fn wait_local(&self, n: usize) {
        let api = self.0.c.admin_of(n);
        wait_until(LONG, "node serves /v3/local/status", || async {
            let status = api.get("/v3/local/status").await.ok()?;
            (status["initialised"] == true
                && (status["voter"] != true || !status["leader"].is_null()))
            .then_some(())
        })
        .await;
    }

    fn state(&self, n: usize) -> StateReader {
        self.0.c.nodes[n].cluster().group_state().unwrap().clone()
    }

    fn term(&self, n: usize) -> u64 {
        self.0.c.nodes[n]
            .cluster()
            .raft
            .as_ref()
            .unwrap()
            .leader()
            .unwrap()
            .term
    }

    async fn api(&self) -> Admin {
        self.0.c.admin_of(self.leader().await)
    }

    async fn label(&self, n: usize, patch: Value) {
        self.api()
            .await
            .post(
                &format!("/v3/machines/{}:label", self.id(n)),
                json!({"labels":patch}),
            )
            .await
            .unwrap();
    }

    async fn deploy(&self, app: Value) {
        let response = self
            .api()
            .await
            .post(
                "/v3/deploy",
                json!({"resources":[{"kind":"app","spec":app}]}),
            )
            .await;
        trace(
            "deploy",
            json!({"spec":app,"response":response.as_ref().ok(),"error":response.as_ref().err().map(ToString::to_string)}),
        );
        response.unwrap();
    }

    async fn post(&self, app: &str, action: &str) {
        self.api()
            .await
            .post(&format!("/v3/apps/{app}:{action}"), json!({}))
            .await
            .unwrap();
    }

    async fn status(&self, app: &str) -> Value {
        self.api()
            .await
            .get(&format!("/v3/apps/{app}/status"))
            .await
            .unwrap()
    }

    async fn allocations(&self, app: &str) -> Vec<AllocationRecord> {
        self.state(self.leader().await)
            .allocations_of_app(app)
            .unwrap()
    }

    async fn ready(&self, app: &str, n: usize) -> AllocationRecord {
        let status = wait_until(LONG, "one ready pod", || async {
            let status = self.status(app).await;
            (status["ready_pods"] == 1).then_some(status)
        })
        .await;
        let allocations = self.allocations(app).await;
        let pod = self
            .api()
            .await
            .list_all(&format!("/v3/apps/{app}/pods"))
            .await
            .unwrap();
        trace(
            "ready",
            json!({"status":status,"pods":pod,"allocations":allocations}),
        );
        assert_eq!(allocations.len(), 1);
        assert_eq!(allocations[0].machine, self.id(n));
        allocations.into_iter().next().unwrap()
    }

    async fn remove(&self, app: &str) {
        self.api()
            .await
            .delete(&format!("/v3/apps/{app}"))
            .await
            .unwrap();
        self.empty(app).await;
    }

    async fn empty(&self, app: &str) {
        wait_until(LONG, "allocation released", || async {
            self.allocations(app).await.is_empty().then_some(())
        })
        .await;
    }

    async fn reject(&self, app: &str, n: usize, expected: &str) {
        // The scheduler can have calculated this proposed target before the latest commit.
        // Submit its actual command to the elected leader so Raft apply must recheck it.
        let command = Command::Allocate {
            instance: format!("{app}/main/0").parse().unwrap(),
            machine: self.id(n),
            generation: 1,
            digest: ImageDigest(DIGEST.to_owned()),
        };
        let response = self.propose(command.clone()).await;
        trace(
            "stale candidate",
            json!({"expected":expected,"command":command,"response":response.as_ref().ok(),
            "error":response.as_ref().err().map(ToString::to_string)}),
        );
        let error = response.expect_err("an independently ineligible candidate was allocated");
        assert!(
            error.to_string().contains(expected),
            "expected {expected:?}, got {error}"
        );
    }

    async fn propose(&self, command: Command) -> nabedra_container_apps::Result<Outcome> {
        let n = self.leader().await;
        let raft = self.0.c.nodes[n].cluster().raft.as_ref().unwrap();
        let entry = Entry {
            at: now_ms(),
            command,
            idempotency: None,
        };
        raft.propose_as_leader(self.term(n), entry).await.unwrap()
    }

    async fn failover(&mut self, seed: u64) {
        let before = self.leader().await;
        let old_term = self.term(before);
        self.0.c.kill(before).await;
        let after = self.leader().await;
        let term = self.term(after);
        assert_ne!(before, after);
        assert!(term > old_term);
        trace(
            "leader changed",
            json!({"seed":seed,"old_leader":before,"old_term":old_term,
            "new_leader":after,"new_term":term,"applied":self.state(after).applied()}),
        );
        self.0.c.start(before).await;
        self.wait_local(before).await;
    }
}

async fn run_seed(f: &mut Fixture, seed: u64) {
    let mut random = Rng::new(seed);
    let mut boundaries = [4, 5, 6];
    boundaries.sort_by_cached_key(|_| random.next_u64());
    let held_ms = 80 + random.below(150);
    let stop_ms = 1_500 + random.below(500);
    let requirements = json!({"fleet":"place","second":"yes"});
    let app = format!("place-{seed}");
    let waiting = format!("wait-{seed}");
    let label_probe = format!("label-{seed}");
    let architecture_probe = format!("arch-{seed}");
    trace(
        "seed",
        json!({"seed":seed,"capacity_check_order":boundaries,"held_start_ms":held_ms,"delayed_stop_ms":stop_ms}),
    );

    // Both labels are required. On the first two targets only the specified label differs.
    f.label(3, json!({"fleet":"away"})).await;
    f.label(4, json!({"fleet":"away"})).await;
    f.label(5, json!({"second":"no"})).await;
    f.label(6, json!({"second":"no"})).await;
    f.deploy(spec(&label_probe, 0.1, 64, requirements.clone()))
        .await;
    f.reject(&label_probe, 4, "selector").await;
    f.reject(&label_probe, 5, "selector").await;
    assert!(f.allocations(&label_probe).await.is_empty());
    f.remove(&label_probe).await;
    // A compatible resource request with the right labels still cannot run this image on arm64.
    f.label(6, json!({"second":"yes"})).await;
    let mut arch = spec(
        &architecture_probe,
        0.1,
        64,
        json!({"fleet":"place","second":"yes"}),
    );
    arch["image"] = json!(AMD64_IMAGE);
    f.deploy(arch).await;
    f.reject(&architecture_probe, 6, "arm64").await;
    assert!(f.allocations(&architecture_probe).await.is_empty());
    f.remove(&architecture_probe).await;
    f.label(4, json!({"fleet":"place"})).await;
    f.label(5, json!({"second":"yes"})).await;

    let mut body = spec(&app, 0.5, 512, requirements);
    body["volumes"] = json!({"/data":{"name":"data","type":"ephemeral","size":DISK}});
    f.deploy(body.clone()).await;
    for candidate in boundaries {
        f.reject(&app, candidate, "no room").await;
    }
    assert!(f.allocations(&app).await.is_empty());
    let gate = f.0.c.world.hold_create(&format!("nca-{app}-main-0-"));
    f.label(3, json!({"fleet":"place"})).await;
    tokio::time::timeout(LONG, gate.reached.notified())
        .await
        .unwrap();
    let before = f.allocations(&app).await;
    assert_eq!(before.len(), 1);
    assert_eq!(before[0].machine, f.id(3));
    assert_eq!(f.status(&app).await["ready_pods"], 0);
    if seed == 1 {
        f.failover(seed).await;
        assert_eq!(
            f.allocations(&app).await[0].allocated_at,
            before[0].allocated_at
        );
    }
    tokio::time::sleep(Duration::from_millis(held_ms)).await;
    gate.release.notify_one();
    let original = f.ready(&app, 3).await;
    let mut next = body;
    next["id"] = json!(waiting);
    f.deploy(next).await;
    f.label(3, json!({"fleet":"away"})).await;
    assert_eq!(f.ready(&app, 3).await.allocated_at, original.allocated_at);
    assert!(f.allocations(&waiting).await.is_empty());
    f.0.c
        .world
        .set_stop_delay(&format!("{app}/main/0"), Duration::from_millis(stop_ms));
    f.post(&app, "stop").await;
    let stop = wait_until(LONG, "delayed stop reached worker", || async {
        f.0.c.world.calls().into_iter().find(|call| {
            call.op == Op::Stop && call.alloc.as_deref() == Some(&format!("{app}/main/0"))
        })
    })
    .await;
    f.label(3, json!({"fleet":"place"})).await;
    assert_eq!(
        f.allocations(&app).await[0].state,
        AllocationState::Stopping
    );
    f.reject(&waiting, 3, "no room").await;
    assert!(f.allocations(&waiting).await.is_empty());
    trace(
        "stop still holding",
        json!({"seed":seed,"allocation":f.allocations(&app).await,"stop_call":stop.seq,
        "waiting_status":f.status(&waiting).await}),
    );
    f.empty(&app).await;
    f.ready(&waiting, 3).await;
    f.remove(&app).await;
    f.remove(&waiting).await;
    trace("seed complete", json!({"seed":seed}));
}

#[tokio::test(flavor = "multi_thread", worker_threads = 8)]
async fn placement_campaign() {
    let mut f = Fixture::start().await;
    let mut replay = Replay::start(&f).await;
    let limit = std::env::var("VPOD001_SEEDS").map_or(20, |n| n.parse::<u64>().unwrap());
    assert!((1..=20).contains(&limit));
    for seed in 1..=limit {
        run_seed(&mut f, seed).await;
        replay.catch_up(&f, seed).await;
    }
    f.0.c.shutdown_all().await;
}

#[cfg(feature = "integration-faults")]
async fn assert_pending(f: &Fixture, app: &str, message: &str) {
    let path = format!("/v3/apps/{app}/pods");
    let pods = f.api().await.list_all(&path).await.unwrap();
    trace("pending placement", json!({"app":app,"pods":pods}));
    assert_eq!(pods.len(), 1);
    assert_eq!(pods[0]["state"], "pending");
    assert!(pods[0]["machine_id"].is_null());
    assert!(pods[0]["message"].as_str().unwrap().contains(message));
    assert!(f.allocations(app).await.is_empty());
}

#[cfg(feature = "integration-faults")]
async fn placement_events(
    f: &Fixture,
    cursor: u64,
    kind: &str,
) -> Vec<nabedra_container_apps::types::Event> {
    f.state(f.leader().await)
        .events(cursor, &[kind.to_owned()], 1000)
        .unwrap()
}

#[cfg(feature = "integration-faults")]
async fn check_external_zone(f: &Fixture) {
    const APP: &str = "zoned-placement";
    const JOB: &str = "placement-provider";
    for n in 0..3 {
        f.0.inject(n, &Spec::exact(0.05, 32, 0)).await;
    }
    wait_until(LONG, "controllers report responder capacity", || async {
        let reader = f.state(f.current_leader()?);
        (0..3)
            .all(|n| {
                let machine = reader.machine(f.id(n)).unwrap().unwrap();
                machine.info.allocatable.cpu_milli == 50
                    && machine.info.allocatable.memory_bytes == 32 * MIB
            })
            .then_some(())
    })
    .await;
    f.label(3, json!({"zoned":"yes"})).await;
    let mut external = spec(APP, 0.1, 64, json!({"zoned":"yes"}));
    external["volumes"] = json!({"/data":{"name":"data","type":"persistent","size":32*MIB}});
    let batch = json!({"resources":[
        {"kind":"job","spec":{"id":JOB,"image":IMAGE,"infrastructure":true,
            "on":["volume.*"],"reserved_cpu":0.05,"reserved_memory":32*MIB,"timeout":1_000}},
        {"kind":"app","spec":external}
    ]});
    let reply = f.api().await.post("/v3/deploy", batch.clone()).await;
    trace(
        "external volume batch",
        json!({"request":batch,"reply":reply.as_ref().ok(),"error":reply.as_ref().err().map(ToString::to_string)}),
    );
    reply.unwrap();
    let created = wait_until(LONG, "west disk requested", || async {
        placement_events(f, 0, "volume.create")
            .await
            .into_iter()
            .find(|event| event.data["app_id"] == APP)
    })
    .await;
    trace("volume request", json!(created));
    assert_eq!(created.data["zone"], "west");
    assert_eq!(created.data["machine_id"], f.id(3).to_string());
    let request = created.data["request_id"].as_str().unwrap();
    let volume = created.data["volume_id"].as_str().unwrap();
    f.api()
        .await
        .post(
            &format!("/v3/volumes/{request}:done"),
            json!({"external_id":"vol-placement-west"}),
        )
        .await
        .unwrap();
    let before = f.ready(APP, 3).await;
    let disk = f
        .api()
        .await
        .get(&format!("/v3/volumes/{volume}"))
        .await
        .unwrap();
    assert_eq!(disk["state"], "available");
    assert_eq!(disk["zone"], "west");
    trace("external disk", disk);

    f.post(APP, "stop").await;
    f.empty(APP).await;
    f.label(3, json!({"zoned":null})).await;
    f.label(4, json!({"zoned":"yes"})).await;
    f.post(APP, "start").await;
    f.reject(APP, 4, "requires zone \"west\"").await;
    assert_pending(f, APP, "waiting for a machine in zone west").await;
    let demand = wait_until(LONG, "capacity demand names the disk's zone", || async {
        placement_events(f, 0, "capacity.needed")
            .await
            .into_iter()
            .find(|event| event.data["required_zone"] == "west")
    })
    .await;
    assert_eq!(demand.data["requires"], json!({"zoned":"yes"}));
    assert_eq!(demand.data["pending_pods"], 1);
    trace("zoned capacity demand", json!(demand));
    assert!(f.allocations(APP).await.is_empty());
    f.label(3, json!({"zoned":"yes"})).await;
    let after = f.ready(APP, 3).await;
    assert!(after.allocated_at > before.allocated_at);
    f.remove(APP).await;
}

#[cfg(feature = "integration-faults")]
async fn check_pinned_local_disk(f: &mut Fixture) {
    const APP: &str = "pinned-placement";
    f.label(3, json!({"pinned":"yes"})).await;
    let mut local = spec(APP, 0.1, 64, json!({"pinned":"yes"}));
    local["volumes"] = json!({"/data":{"name":"data","type":"local","size":32*MIB}});
    f.deploy(local).await;
    let before = f.ready(APP, 3).await;
    f.post(APP, "stop").await;
    f.empty(APP).await;
    f.label(4, json!({"pinned":"yes"})).await;
    f.0.c.kill(3).await;
    wait_until(LONG, "pinned worker is unavailable", || async {
        let home = f.state(f.current_leader()?).machine(f.id(3)).ok()??;
        (!home.reachable).then_some(())
    })
    .await;

    let cursor = placement_events(f, 0, "capacity.needed")
        .await
        .last()
        .map_or(0, |event| event.seq);
    f.post(APP, "start").await;
    f.reject(APP, 4, "holds its data on machine").await;
    assert_pending(f, APP, "holds its local volume").await;
    for (app, label) in [("needs-blue", "blue"), ("needs-red", "red")] {
        f.deploy(spec(app, 0.1, 64, json!({"pool":label}))).await;
        assert_pending(f, app, &format!("pool={label}")).await;
    }
    wait_until(LONG, "two incompatible label demands", || async {
        (placement_events(f, cursor, "capacity.needed").await.len() >= 2).then_some(())
    })
    .await;
    // Sample one further grace interval while all three pods are still pending.
    tokio::time::sleep(Duration::from_secs(2)).await;
    let demands = placement_events(f, cursor, "capacity.needed").await;
    trace("label capacity demands", json!(demands));
    assert_eq!(demands.len(), 2);
    assert!(
        demands.iter().all(|event| {
            event.data["required_zone"].is_null() && event.data["pending_pods"] == 1
        })
    );
    assert_ne!(
        demands[0].data["shortage_id"],
        demands[1].data["shortage_id"]
    );
    for label in ["blue", "red"] {
        assert!(
            demands
                .iter()
                .any(|e| e.data["requires"] == json!({"pool":label}))
        );
    }
    assert_pending(f, APP, "holds its local volume").await;
    f.remove("needs-blue").await;
    f.remove("needs-red").await;

    f.restart(3).await;
    f.0.inject(
        3,
        &Spec {
            disk: DISK,
            ..Spec::exact(0.5, 512, 0).zone("west")
        },
    )
    .await;
    let after = f.ready(APP, 3).await;
    assert!(after.allocated_at > before.allocated_at);
    f.remove(APP).await;
}

#[cfg(feature = "integration-faults")]
#[tokio::test(flavor = "multi_thread", worker_threads = 8)]
async fn placement_volume_locality() {
    let mut f = Fixture::start().await;
    check_external_zone(&f).await;
    check_pinned_local_disk(&mut f).await;
    f.0.c.shutdown_all().await;
}

/// The last applied entry of a state database and all of its allocations, read as of one moment.
fn ledger(path: &std::path::Path) -> (u64, Vec<String>) {
    let mut connection = db::open(path).unwrap();
    let read = connection.transaction().unwrap();
    let number = |n: i64| u64::try_from(n).expect("negative accounting or log value");
    let at = read
        .query_row("SELECT log_idx FROM applied WHERE id=1", [], |r| r.get(0))
        .map(number)
        .unwrap();
    let mut rows = read
        .prepare("SELECT instance,machine,generation,state,status,cpu_milli,memory_bytes,allocated_at FROM allocation ORDER BY instance,generation,allocated_at")
        .unwrap();
    let allocations = rows
        .query_map([], |r| {
            Ok(format!(
                "{}:{}:{}:{}:{}:{}:{}:{}",
                r.get::<_, String>(0)?,
                r.get::<_, String>(1)?,
                number(r.get(2)?),
                r.get::<_, String>(3)?,
                r.get::<_, String>(4)?,
                number(r.get(5)?),
                number(r.get(6)?),
                number(r.get(7)?)
            ))
        })
        .unwrap()
        .map(Result::unwrap)
        .collect();
    (at, allocations)
}

/// A separate SQLite replica fed the authoritative committed log one entry at a time.
/// The checks read the reservation ledger directly, including rows in stopping state.
struct Replay {
    db: std::path::PathBuf,
    store: StateStore,
    last: u64,
    membership: Option<u64>,
}

impl Replay {
    async fn start(f: &Fixture) -> Self {
        let leader = f.leader().await;
        let n = &f.0.c.nodes[leader];
        let snapshot = f.0.c.tmp.path().join("placement-replay.db");
        db::open(&n.cfg.state_db())
            .unwrap()
            .execute("VACUUM INTO ?1", [snapshot.to_str().unwrap()])
            .unwrap();
        let store = StateStore::open(&snapshot).unwrap();
        let last = store.reader().applied();
        let membership = n.cluster().raft.as_ref().unwrap().membership_index();
        trace(
            "replay baseline",
            json!({"index":last,"membership":membership,"leader":leader}),
        );
        Self {
            db: snapshot,
            store,
            last,
            membership,
        }
    }

    async fn catch_up(&mut self, f: &Fixture, seed: u64) {
        let fence = f.state(f.leader().await).applied();
        self.apply_until(f, seed, fence).await;

        // Confirm that both the traffic and storage facts land identically on every voter. A voter
        // may already have applied more by now, so the replay goes on to the entry that the voter
        // is at, and both are compared there.
        for n in 0..3 {
            wait_until(LONG, "follower replay fence", || async {
                (f.state(n).applied() >= self.last).then_some(())
            })
            .await;
            let (at, current) = ledger(&f.0.c.nodes[n].cfg.state_db());
            self.apply_until(f, seed, at).await;
            let (_, replayed) = ledger(&self.db);
            assert_eq!(
                current, replayed,
                "voter {n} ledger differs from one-entry replay at entry {at}"
            );
        }
    }

    /// Applies the entries up to `fence` one at a time and checks the replica after each.
    async fn apply_until(&mut self, f: &Fixture, seed: u64, fence: u64) {
        // An entry that a voter has applied is in the leader's log once the leader has applied it.
        let leader = wait_until(LONG, "the leader has applied the fence", || async {
            f.current_leader()
                .filter(|&leader| f.state(leader).applied() >= fence)
        })
        .await;
        let n = &f.0.c.nodes[leader];
        let mut expected = self.last + 1;
        let raft = db::open(&n.cfg.raft_db()).unwrap();
        let mut query = raft
            .prepare("SELECT idx,term,entry FROM log WHERE idx>?1 AND idx<=?2 ORDER BY idx")
            .unwrap();
        let commits = query
            .query_map(
                [
                    i64::try_from(self.last).unwrap(),
                    i64::try_from(fence).unwrap(),
                ],
                |row| {
                    Ok((
                        u64::try_from(row.get::<_, i64>(0)?)
                            .expect("negative accounting or log value"),
                        u64::try_from(row.get::<_, i64>(1)?)
                            .expect("negative accounting or log value"),
                        row.get::<_, Vec<u8>>(2)?,
                    ))
                },
            )
            .unwrap();
        let check = db::open(&self.db).unwrap();
        for item in commits {
            let (idx, term, bytes) = item.unwrap();
            assert_eq!(idx, expected, "committed index absent from source log");
            expected += 1;
            let envelope: EntryOf<TypeConfig> = serde_json::from_slice(&bytes).unwrap();
            let mut action = Value::Null;
            match envelope.payload {
                EntryPayload::Membership(_) => self.membership = Some(idx),
                EntryPayload::Blank => {}
                EntryPayload::Normal(entry) => {
                    let result = self
                        .store
                        .apply_raft_entries(&[RaftApplyEntry {
                            idx,
                            term,
                            membership_idx: self.membership,
                            entry: entry.clone(),
                        }])
                        .unwrap()
                        .pop()
                        .unwrap();
                    if matches!(
                        entry.command,
                        Command::Allocate { .. }
                            | Command::Release { .. }
                            | Command::SetMachineState { .. }
                    ) {
                        action = json!({"command":entry.command,"result":result.as_ref().ok(),"error":result.as_ref().err().map(ToString::to_string)});
                    }
                }
            }
            self.audit(seed, idx, term, action, &check);
        }
        assert_eq!(expected, fence + 1);
        self.last = fence;
    }

    fn audit(&self, seed: u64, idx: u64, term: u64, action: Value, db: &rusqlite::Connection) {
        let rs = self.store.reader();
        let mut statement = db.prepare("SELECT a.instance,a.machine,a.allocated_at,a.generation,a.state,a.status,a.cpu_milli,a.memory_bytes,COALESCE(e.disk_bytes,0)
            FROM allocation a LEFT JOIN allocation_extra e ON e.instance=a.instance AND e.generation=a.generation ORDER BY a.allocated_at").unwrap();
        let rows = statement
            .query_map([], |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, String>(1)?,
                    u64::try_from(r.get::<_, i64>(2)?).expect("negative accounting or log value"),
                    u64::try_from(r.get::<_, i64>(3)?).expect("negative accounting or log value"),
                    r.get::<_, String>(4)?,
                    r.get::<_, String>(5)?,
                    [
                        u64::try_from(r.get::<_, i64>(6)?)
                            .expect("negative accounting or log value"),
                        u64::try_from(r.get::<_, i64>(7)?)
                            .expect("negative accounting or log value"),
                        u64::try_from(r.get::<_, i64>(8)?)
                            .expect("negative accounting or log value"),
                    ],
                ))
            })
            .unwrap();
        let mut totals: BTreeMap<MachineId, [u64; 3]> = BTreeMap::new();
        let mut allocations = Vec::new();
        for row in rows {
            let (name, machine, at, generation, state, status, qty) = row.unwrap();
            let id: MachineId = machine.parse().unwrap();
            let instance: InstanceId = name.parse().unwrap();
            let used = totals.entry(id).or_default();
            for (to, from) in used.iter_mut().zip(qty) {
                *to += from;
            }
            let host = rs.machine(id).unwrap().unwrap();
            let app = &instance.app;
            if app.starts_with("place-") || app.starts_with("wait-") {
                assert_eq!(
                    qty,
                    [500, 512 * MIB, DISK],
                    "commit {idx} effective reservation of {name}"
                );
            }
            if at == idx {
                assert!(
                    host.eligible(),
                    "commit {idx} allocated {name} to inactive {machine}"
                );
                if app.starts_with("place-")
                    || app.starts_with("wait-")
                    || app.starts_with("label-")
                    || app.starts_with("arch-")
                {
                    assert_eq!(
                        host.info.labels.get("fleet").map(String::as_str),
                        Some("place"),
                        "commit {idx} allocated {name} without fleet=place"
                    );
                    assert_eq!(
                        host.info.labels.get("second").map(String::as_str),
                        Some("yes"),
                        "commit {idx} allocated {name} without second=yes"
                    );
                }
                if app.starts_with("arch-") {
                    assert_eq!(
                        host.info.facts.arch.as_deref(),
                        Some("amd64"),
                        "commit {idx} placed {name} on wrong architecture"
                    );
                }
                let mut zones = db.prepare("SELECT zone FROM provisioned_volume WHERE app=?1 AND slot=?2 AND removed=0 AND zone IS NOT NULL AND zone!=''").unwrap();
                for zone in zones
                    .query_map(rusqlite::params![app, instance.ordinal], |r| {
                        r.get::<_, String>(0)
                    })
                    .unwrap()
                {
                    assert_eq!(
                        host.info.facts.zone.as_deref(),
                        Some(zone.unwrap().as_str()),
                        "commit {idx} placed a volume outside its zone ({name})"
                    );
                }
                let homes: i64 = db
                    .query_row(
                        "SELECT COUNT(*) FROM volume_home WHERE instance=?1 AND machine!=?2",
                        [&name, &machine],
                        |r| r.get(0),
                    )
                    .unwrap();
                assert_eq!(homes, 0, "commit {idx} placed {name} on a non-home worker");
            }
            allocations.push(json!({"instance":name,"machine":machine,"allocation":at,"generation":generation,"state":state,"status":status,"reserved":qty}));
        }
        let mut retained = db.prepare("SELECT v.machine,v.size_bytes FROM provisioned_volume v WHERE v.backing='local' AND v.machine IS NOT NULL
            AND v.size_bytes IS NOT NULL AND v.slot IS NOT NULL AND NOT EXISTS
            (SELECT 1 FROM allocation a WHERE a.machine=v.machine AND a.instance=v.app || '/main/' || v.slot)").unwrap();
        for row in retained
            .query_map([], |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    u64::try_from(r.get::<_, i64>(1)?).expect("negative accounting or log value"),
                ))
            })
            .unwrap()
        {
            let (machine, bytes) = row.unwrap();
            totals.entry(machine.parse().unwrap()).or_default()[2] += bytes;
        }
        let mut sums = Vec::new();
        for machine in rs.machines(&Default::default()).unwrap().items {
            let cap = machine.info.allocatable;
            let cap = [cap.cpu_milli, cap.memory_bytes, cap.disk_bytes];
            let used = totals.remove(&machine.id).unwrap_or_default();
            assert!(
                used.iter().zip(cap).all(|(used, cap)| *used <= cap),
                "commit {idx} machine {} exceeds allocatable: {used:?} > {cap:?}",
                machine.id
            );
            sums.push(json!({"machine":machine.id,"reserved":used,"allocatable":cap}));
        }
        assert!(
            totals.is_empty(),
            "commit {idx} unknown machine held resources: {totals:?}"
        );
        trace(
            "commit",
            json!({"seed":seed,"index":idx,"term":term,"sums":sums,"allocations":allocations,"action":action}),
        );
    }
}
