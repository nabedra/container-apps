//! VVOL-003 integration coverage. Run using helpers/storage/VVOL-003/run-clock.sh.

#![cfg(all(target_os = "linux", feature = "integration-faults"))]

#[path = "support/connections_webhooks.rs"]
mod cw;
#[path = "support/machines.rs"]
mod mach;
mod support;

use nabedra_container_apps::{
    cluster::keys,
    raft::{LeaderInfo, RaftHandle},
    state::StateReader,
    types::{Event, Millis, now_ms},
};
use rusqlite::{Connection, OptionalExtension};
use serde_json::{Value, json};
use std::{collections::BTreeSet, path::PathBuf, time::Duration};
use support::http_client::{ApiClient, Resp, fresh_key};
use support::{Cluster, LONG, NodeOpts, Op, Rng, db, wait_until};
use tokio::io::AsyncWriteExt;

const VOTERS: [usize; 3] = [0, 1, 2];
const WORKER: usize = 3;
const MIB: u64 = 1 << 20;
const INTERVAL: Millis = 600_000;
const TYPES: &[&str] = &[
    "volume.create",
    "volume.attach",
    "volume.detach",
    "volume.resize",
    "volume.delete",
];
const JOB: &str = "volume-runner";
const HOOK: &str = "volume-receiver";
const APP: &str = "volume-block";
const EXTERNAL: &str = "provider-block-1";

fn set_clock(at: Millis) {
    // The test runner adds this symbol only to the fixture process.
    unsafe {
        let address = libc::dlsym(libc::RTLD_DEFAULT, c"nca_fixture_set_time_ms".as_ptr());
        assert!(!address.is_null(), "run with the controlled clock shim");
        let set: unsafe extern "C" fn(Millis) = std::mem::transmute(address);
        set(at);
    }
    assert_eq!(now_ms(), at);
}

fn trace(case: &str, data: Value) {
    println!(
        "{}",
        json!({"case": case, "clock_ms": now_ms(), "data": data})
    );
}

fn field<'a>(data: &'a Value, key: &str) -> &'a str {
    data[key]
        .as_str()
        .unwrap_or_else(|| panic!("missing {key} in {data}"))
}

fn app(id: &str, kind: &str, size: u64, generation: u64) -> Value {
    json!({"kind": "app", "spec": {
        "id": id, "image": "fixture/volume-workload:1", "reserved_cpu": 0.1,
        "reserved_memory": 32 * MIB, "stop_timeout": 1_000,
        "env": {"FIXTURE_GENERATION": generation.to_string()},
        "volumes": {"/data": {"name": "disk", "type": kind, "size": size * MIB,
                              "retain": kind == "persistent"}},
    }})
}

#[derive(Debug, PartialEq)]
struct Snapshot {
    inventory: Option<Value>,
    receipts: Vec<(String, bool, Option<String>)>,
    notices: Vec<u64>,
    mounts: Vec<usize>,
    journal: Vec<String>,
    provider_steps: Vec<&'static str>,
    starts: usize,
}

struct Fixture {
    cluster: Cluster,
    fake: PathBuf,
    infra: String,
    reader: String,
    provider_steps: Vec<&'static str>,
}

impl Fixture {
    async fn start() -> Self {
        let mut cluster = Cluster::new(233).await;
        let fake = cluster.tmp.path().join("fake-volume-provider");
        cluster.tweak = Some(|cfg| {
            cw::hooks(cfg);
            cfg.metadata_url = Some("http://127.0.0.1:9".into());
            cfg.reserve = mach::hidden();
            cfg.snapshot_logs_since_last = 20_000;
            cfg.event_retention = Duration::from_secs(30 * 24 * 3_600);
            cfg.volume_repeat = Duration::from_millis(INTERVAL as u64);
            cfg.volume_force_detach = Duration::from_secs(86_400);
        });
        for _ in 0..4 {
            let idx = cluster.add_node(NodeOpts::default()).await;
            cluster.nodes[idx].cfg.fake_block_devices = Some(fake.clone());
        }
        cluster.start(0).await;
        let initialised = nabedra_container_apps::cluster::init(
            cluster.nodes[0].node.as_ref().unwrap(),
            nabedra_container_apps::cluster::InitOptions {
                name: "volume-callbacks".into(),
                advertise: cluster.nodes[0].advertise(),
                pod_cidr: "100.64.0.0/10".parse().unwrap(),
                machine_prefix: 24,
                restore: None,
                restore_authority: None,
                admin_sans: Vec::new(),
                reserve: Default::default(),
            },
        )
        .await
        .unwrap();
        cluster.nodes[0].machine = Some(initialised.machine);
        cluster.admin_token = Some(initialised.api_key.clone());
        cluster.init_result = Some(initialised);

        let mut f = Self {
            cluster,
            fake,
            infra: String::new(),
            reader: String::new(),
            provider_steps: Vec::new(),
        };
        f.cluster.kill(0).await;
        f.cluster.start(0).await;
        f.wait_local(0).await;
        for idx in 1..=WORKER {
            let role = if idx == WORKER {
                "worker"
            } else {
                "controller"
            };
            let invite = f
                .write(0, "POST", "/v3/machines:invite", json!({"role": role}))
                .await;
            f.confirm(0, &invite).await;
            f.cluster
                .try_join(idx, 0, field(&invite, "value"))
                .await
                .unwrap();
            f.cluster.kill(idx).await;
            f.cluster.start(idx).await;
            f.wait_local(idx).await;
        }
        let (leader, _) = f.quorum().await;
        for idx in VOTERS {
            let spec = mach::Spec::exact(0.05, 256, 10);
            f.set_facts(idx, spec, None).await;
        }
        f.worker_identity("fixture-instance").await;
        f.infra = f.credential(leader, "infrastructure").await;
        f.reader = f.credential(leader, "read").await;
        trace(
            "cluster",
            json!({"voters": VOTERS.len(), "worker": f.cluster.nodes[WORKER].id(),
                                "publication_interval_ms": INTERVAL}),
        );
        f
    }

    fn raft(&self, idx: usize) -> &RaftHandle {
        self.cluster.nodes[idx].cluster().raft.as_ref().unwrap()
    }

    fn state(&self, idx: usize) -> &StateReader {
        self.cluster.nodes[idx].cluster().group_state().unwrap()
    }

    fn sql(&self, idx: usize) -> Connection {
        db::open(&self.cluster.nodes[idx].cfg.state_db()).unwrap()
    }

    fn client(&self, idx: usize, token: Option<&str>) -> ApiClient {
        ApiClient::node_tls(
            &self.cluster,
            idx,
            token.or(self.cluster.admin_token.as_deref()),
        )
    }

    async fn write(&self, idx: usize, method: &str, path: &str, body: Value) -> Value {
        self.client(idx, None)
            .call(method, path)
            .version("3")
            .json(body)
            .send()
            .await
            .ok()
    }

    async fn confirm(&self, idx: usize, token: &Value) {
        self.write(
            idx,
            "POST",
            &format!("/v3/tokens/{}:confirm", field(token, "id")),
            json!({}),
        )
        .await;
    }

    async fn credential(&self, idx: usize, scope: &str) -> String {
        let token = self
            .write(idx, "POST", "/v3/tokens", json!({"scope": scope}))
            .await;
        self.confirm(idx, &token).await;
        field(&token, "value").to_owned()
    }

    async fn wait_local(&self, idx: usize) {
        wait_until(LONG, "node ready on its Unix socket", || async {
            let status = self.cluster.nodes[idx]
                .admin()
                .get("/v3/local/status")
                .await
                .ok()?;
            (status["initialised"] == true && (idx == WORKER || !status["leader"].is_null()))
                .then_some(())
        })
        .await;
    }

    async fn set_facts(&self, idx: usize, spec: mach::Spec, identity: Option<&str>) {
        let local = &self.cluster.nodes[idx].node.as_ref().unwrap().local;
        wait_until(LONG, "worker local facts initialized", || async {
            local.get(keys::FACTS).unwrap().map(|_| ())
        })
        .await;
        let mut report = spec.report();
        report.facts.instance_id = identity.map(str::to_owned);
        local
            .put(keys::FACTS, &serde_json::to_vec(&report).unwrap())
            .unwrap();
    }

    async fn worker_identity(&self, identity: &str) {
        let worker = self.cluster.nodes[WORKER].id();
        self.set_facts(
            WORKER,
            mach::Spec::roomy().zone("fixture-zone"),
            Some(identity),
        )
        .await;
        wait_until(
            LONG,
            "worker's provider identity applied by every voter",
            || async {
                VOTERS
                    .into_iter()
                    .all(|idx| {
                        self.state(idx)
                            .machine(worker)
                            .unwrap()
                            .is_some_and(|machine| {
                                machine.info.facts.instance_id.as_deref() == Some(identity)
                            })
                    })
                    .then_some(())
            },
        )
        .await;
    }

    async fn quorum(&self) -> (usize, LeaderInfo) {
        wait_until(LONG, "three voters agree on leader and term", || async {
            let lead = self.raft(0).leader()?;
            let idx = self.cluster.idx_of(lead.id)?;
            VOTERS
                .into_iter()
                .all(|i| {
                    self.raft(i).membership().voters.len() == 3
                        && self
                            .raft(i)
                            .leader()
                            .is_some_and(|v| v.id == lead.id && v.term == lead.term)
                })
                .then(|| (idx, self.raft(idx).leader().unwrap()))
        })
        .await
    }

    async fn rotate(&mut self, old: usize, term: u64) -> (usize, usize, LeaderInfo) {
        self.cluster.kill(old).await;
        let (leader, view) = wait_until(LONG, "surviving voters elect a successor", || async {
            VOTERS
                .into_iter()
                .filter(|&idx| idx != old)
                .find_map(|idx| {
                    let view = self.raft(idx).leader()?;
                    (view.is_self
                        && view.term > term
                        && self.raft(idx).membership().voters.len() == 3)
                        .then_some((idx, view))
                })
        })
        .await;
        let follower = VOTERS
            .into_iter()
            .find(|&i| i != old && i != leader)
            .unwrap();
        wait_until(LONG, "surviving follower knows the successor", || async {
            self.raft(follower)
                .leader()
                .filter(|v| v.id == view.id && v.term == view.term)
        })
        .await;
        (leader, follower, view)
    }

    async fn rejoin(&mut self, old: usize, leader: usize) {
        let index = self.state(leader).applied();
        self.cluster.start(old).await;
        self.wait_local(old).await;
        self.quorum().await;
        wait_until(LONG, "returning voter applies the tested log", || async {
            (self.state(old).applied() >= index).then_some(())
        })
        .await;
    }

    fn notices(&self, idx: usize, app: &str) -> Vec<Event> {
        self.state(idx)
            .events(
                0,
                &TYPES.iter().map(|ty| (*ty).into()).collect::<Vec<_>>(),
                10_000,
            )
            .unwrap()
            .into_iter()
            .filter(|event| event.data["app_id"] == app)
            .collect()
    }

    fn pending_clock(&self, idx: usize, volume: &str) -> Millis {
        self.sql(idx)
            .query_row(
                "SELECT pending_since FROM provisioned_volume WHERE volume_id=?1",
                [volume],
                |r| r.get(0),
            )
            .unwrap()
    }

    fn receipt(&self, idx: usize, request: &str) -> Option<String> {
        self.sql(idx)
            .query_row(
                "SELECT receipt FROM volume_operation WHERE request_id=?1",
                [request],
                |r| r.get::<_, Option<String>>(0),
            )
            .optional()
            .unwrap()
            .flatten()
    }

    async fn next(&self, idx: usize, app: &str, op: &str, after: u64) -> Event {
        wait_until(
            LONG,
            &format!("{app} {op} publication after {after}"),
            || async {
                self.notices(idx, app)
                    .into_iter()
                    .find(|e| e.seq > after && e.event_type == op)
            },
        )
        .await
    }

    async fn inventory(&self, idx: usize, volume: &str) -> Option<Value> {
        let resp = self
            .client(idx, None)
            .call("GET", &format!("/v3/volumes/{volume}"))
            .version("3")
            .send()
            .await;
        match resp.status {
            200 => Some(resp.ok()),
            404 => None,
            _ => panic!("inventory failed: {}", resp.summary()),
        }
    }

    fn starts(&self, app: &str) -> usize {
        let prefix = format!("{app}/");
        self.cluster
            .world
            .calls()
            .iter()
            .filter(|call| {
                call.op == Op::Start
                    && call
                        .alloc
                        .as_ref()
                        .is_some_and(|alloc| alloc.starts_with(&prefix))
            })
            .count()
    }

    fn mounted(&self, volume: &str) -> Vec<usize> {
        (0..=WORKER)
            .filter(|&idx| {
                self.cluster.nodes[idx]
                    .cfg
                    .volumes_dir()
                    .join("_mounts")
                    .join(format!("{volume}.mounted"))
                    .exists()
            })
            .collect()
    }

    fn journal(&self) -> Vec<String> {
        std::fs::read_to_string(self.fake.join("journal"))
            .unwrap_or_default()
            .lines()
            .map(str::to_owned)
            .collect()
    }

    async fn snapshot(&self, idx: usize, event: &Event) -> Snapshot {
        let volume = field(&event.data, "volume_id");
        let app = field(&event.data, "app_id");
        let inventory = self.inventory(idx, volume).await;
        let sql = self.sql(idx);
        let mut rows = sql
            .prepare(
                "SELECT request_id,current,receipt FROM volume_operation
                                    WHERE volume_id=?1 ORDER BY request_id",
            )
            .unwrap();
        Snapshot {
            inventory,
            receipts: rows
                .query_map([volume], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)))
                .unwrap()
                .collect::<rusqlite::Result<_>>()
                .unwrap(),
            notices: self
                .notices(idx, app)
                .iter()
                .map(|event| event.seq)
                .collect(),
            mounts: self.mounted(volume),
            journal: self.journal(),
            provider_steps: self.provider_steps.clone(),
            starts: self.starts(app),
        }
    }

    async fn submit(&self, idx: usize, token: &str, id: &str, verb: &str, body: Value) -> Resp {
        self.client(idx, Some(token))
            .call("POST", &format!("/v3/volumes/{id}:{verb}"))
            .version("3")
            .json(body)
            .send()
            .await
    }

    async fn refuse(
        &self,
        idx: usize,
        protected: &Event,
        label: &str,
        action: &Answer,
        status: u16,
    ) {
        let before = self.snapshot(idx, protected).await;
        let token = if action.reader {
            &self.reader
        } else {
            &self.infra
        };
        let reply = self
            .submit(
                idx,
                token,
                &action.request,
                action.verb,
                action.body.clone(),
            )
            .await;
        trace(
            "checked refusal",
            json!({"label": label, "request": action.request, "status": reply.status,
            "code": reply.json["error"]["code"], "state_unchanged": self.snapshot(idx, protected).await == before}),
        );
        assert_eq!(reply.status, status, "{label}: {}", reply.summary());
        assert_eq!(self.snapshot(idx, protected).await, before, "{label}");
    }
}

struct Answer {
    request: String,
    verb: &'static str,
    body: Value,
    reader: bool,
}

impl Answer {
    fn new(request: &str, verb: &'static str, body: Value) -> Self {
        Self {
            request: request.into(),
            verb,
            body,
            reader: false,
        }
    }

    fn done(event: &Event, body: Value) -> Self {
        Self::new(field(&event.data, "request_id"), "done", body)
    }

    fn failed(event: &Event, message: &str) -> Self {
        Self::new(
            field(&event.data, "request_id"),
            "failed",
            json!({"message": message}),
        )
    }
}

fn accepted(reply: &Resp, context: &str) {
    assert_eq!(reply.status, 200, "{context}: {}", reply.summary());
    assert_eq!(reply.json, json!({"applied": true}), "{context}");
}

async fn signed(receiver: &cw::Receiver, secret: &str, event: &Event) -> String {
    let delivery = wait_until(LONG, "webhook receives the committed operation", || async {
        receiver.for_event(event.seq).into_iter().next()
    })
    .await;
    assert!(
        delivery.verifies(secret),
        "invalid signature for event {}",
        event.seq
    );
    assert!(delivery.header("authorization").is_none());
    assert_eq!(
        delivery.json()["data"]["request_id"],
        event.data["request_id"]
    );
    assert_eq!(delivery.json()["type"], event.event_type);
    delivery.header("x-nca-delivery-id").unwrap().to_owned()
}

async fn repeats(f: &mut Fixture, receiver: &cw::Receiver, secret: &str, original: &Event) {
    let (old, view) = f.quorum().await;
    let request = field(&original.data, "request_id");
    let volume = field(&original.data, "volume_id");
    let app = field(&original.data, "app_id");
    assert_ne!(request, volume);
    assert_ne!(request, original.seq.to_string());
    let baseline = f.snapshot(old, original).await;
    assert_eq!(baseline.inventory.as_ref().unwrap()["request_id"], request);
    let before_time = f.pending_clock(old, volume);
    assert_eq!(before_time, original.ts);
    let initial_delivery = signed(receiver, secret, original).await;
    set_clock(before_time + INTERVAL - 1);
    tokio::time::sleep(Duration::from_millis(330)).await;
    assert_eq!(f.snapshot(old, original).await, baseline);
    set_clock(before_time + INTERVAL);
    let first = f.next(old, app, &original.event_type, original.seq).await;
    assert_eq!(first.ts, before_time + INTERVAL);
    assert_eq!(first.data, original.data);
    let first_delivery = signed(receiver, secret, &first).await;
    let (leader, _, successor) = f.rotate(old, view.term).await;
    assert_eq!(f.pending_clock(leader, volume), first.ts);
    assert!(f.receipt(leader, request).is_none());
    set_clock(first.ts + INTERVAL);
    let second = f.next(leader, app, &original.event_type, first.seq).await;
    assert_eq!(second.ts, first.ts + INTERVAL);
    assert_eq!(second.data, original.data);
    let second_delivery = signed(receiver, secret, &second).await;
    let deliveries = [initial_delivery, first_delivery, second_delivery];
    assert_eq!(deliveries.iter().collect::<BTreeSet<_>>().len(), 3);
    let mut expected = baseline;
    expected.notices.extend([first.seq, second.seq]);
    assert_eq!(f.snapshot(leader, original).await, expected);
    f.rejoin(old, leader).await;
    for node in VOTERS {
        assert_eq!(f.snapshot(node, original).await, expected);
    }
    trace(
        "natural publications across failover",
        json!({
            "type": original.event_type, "target": original.data, "original_and_repeats":
                [original.seq, first.seq, second.seq], "delivery_ids": deliveries,
            "timestamps_ms": [original.ts, first.ts, second.ts], "old_term": view.term,
            "new_term": successor.term, "voters_agree": 3, "state_unchanged": true,
            "starts_before": expected.starts, "mounts": expected.mounts,
        }),
    );
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Control {
    None,
    MatchVolume,
    DropReceipt,
}

async fn discard_reply(
    f: &Fixture,
    idx: usize,
    token: &str,
    answer: &Answer,
    leader: usize,
) -> String {
    let tcp = tokio::net::TcpStream::connect(f.cluster.nodes[idx].listen())
        .await
        .unwrap();
    let connector = tokio_rustls::TlsConnector::from(support::tls::client_config(None));
    let mut stream = connector
        .connect("localhost".try_into().unwrap(), tcp)
        .await
        .unwrap();
    let body = answer.body.to_string();
    let request = format!(
        "POST /v3/volumes/{}:{} HTTP/1.1\r\nHost: localhost\r\n\
        X-NCA-API-Version: 3\r\nIdempotency-Key: {}\r\nAuthorization: Bearer {}\r\n\
        Content-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
        answer.request,
        answer.verb,
        fresh_key(),
        token,
        body.len(),
        body
    );
    stream.write_all(request.as_bytes()).await.unwrap();
    stream.flush().await.unwrap();
    let receipt = wait_until(
        LONG,
        "a committed reply exists before the client closes",
        || async { f.receipt(leader, &answer.request) },
    )
    .await;
    drop(stream);
    receipt
}

async fn terminal(f: &mut Fixture, event: &Event, answer: &Answer, control: Control) {
    let (old, view) = f.quorum().await;
    let original = discard_reply(f, (old + 1) % 3, &f.infra, answer, old).await;
    let (leader, follower, successor) = f.rotate(old, view.term).await;
    let app = field(&event.data, "app_id");
    if answer.verb == "done" && app == APP {
        match event.event_type.as_str() {
            "volume.create" | "volume.attach" => mounted_workload(f, app, event).await,
            "volume.resize" => {
                wait_until(LONG, "resized mount applied on worker", || async {
                    f.journal()
                        .iter()
                        .any(|line| line.starts_with("grow "))
                        .then_some(())
                })
                .await
            }
            _ => (),
        }
    }
    let before = f.snapshot(leader, event).await;
    if control == Control::DropReceipt {
        let db = Connection::open(f.cluster.nodes[leader].cfg.state_db()).unwrap();
        db.busy_timeout(Duration::from_secs(2)).unwrap();
        assert_eq!(
            db.execute(
                "UPDATE volume_operation SET receipt=NULL WHERE request_id=?1",
                [&answer.request]
            )
            .unwrap(),
            1
        );
        trace(
            "negative control injected",
            json!({"control": "drop terminal receipt on promotion",
              "request": answer.request, "term": successor.term}),
        );
    }
    let replay = |idx| {
        f.submit(
            idx,
            &f.infra,
            &answer.request,
            answer.verb,
            answer.body.clone(),
        )
    };
    let (a, b, c, d, e) = tokio::join!(
        replay(leader),
        replay(follower),
        replay(leader),
        replay(follower),
        replay(leader)
    );
    let replies = [a, b, c, d, e];
    trace(
        "terminal replay after discarded HTTP reply",
        json!({
            "type": event.event_type, "request": answer.request, "answer_action": answer.verb,
            "leader_term": view.term, "successor_term": successor.term, "controllers": [leader, follower],
            "http_statuses": replies.each_ref().map(|reply| reply.status),
            "receipt_persisted": f.receipt(leader, &answer.request).as_ref() == Some(&original),
        }),
    );
    for reply in &replies {
        accepted(
            reply,
            "terminal callback replay must return original outcome",
        );
    }
    assert_eq!(f.receipt(leader, &answer.request), Some(original));
    assert_eq!(
        f.snapshot(leader, event).await,
        before,
        "replay changed committed or physical state"
    );
    f.rejoin(old, leader).await;
    trace(
        "identical replays leave state unchanged",
        json!({"request": answer.request,
        "checked_replies": replies.len(), "state_changes": 0, "new_notices": 0,
        "mount_journal_changes": 0, "provider_changes": 0, "new_starts": 0}),
    );
}

async fn current(f: &Fixture, event: &Event, answer: &Answer) {
    let (leader, _) = f.quorum().await;
    assert_eq!(event.data["request_id"], answer.request);
    let response = f
        .submit(
            leader,
            &f.infra,
            &answer.request,
            answer.verb,
            answer.body.clone(),
        )
        .await;
    accepted(&response, "current callback");
    assert!(f.receipt(leader, &answer.request).is_some());
}

async fn mounted_workload(f: &Fixture, app: &str, event: &Event) {
    let volume = field(&event.data, "volume_id");
    wait_until(LONG, "new mount is used by the target workload", || async {
        (f.mounted(volume) == [WORKER] && f.cluster.world.running_of(&format!("{app}/")).len() == 1)
            .then_some(())
    })
    .await;
}

async fn adopt(f: &Fixture, leader: usize, volume: &str, declaration: &Value) {
    let mut body = json!({"resources": [declaration], "adopt": [volume], "dry_run": true});
    let review = f.write(leader, "POST", "/v3/deploy", body.clone()).await;
    body["dry_run"] = json!(false);
    body["review_token"] = review["review_token"].clone();
    f.write(leader, "POST", "/v3/deploy", body).await;
}

async fn detach_for_removal(f: &Fixture, leader: usize, volume: &str, after: u64) -> Event {
    f.write(leader, "DELETE", &format!("/v3/apps/{APP}"), json!({}))
        .await;
    let event = f.next(leader, APP, "volume.detach", after).await;
    wait_until(
        LONG,
        "writer releases the mount before provider detach",
        || async {
            (f.mounted(volume).is_empty()
                && f.cluster.world.running_of(&format!("{APP}/")).is_empty())
            .then_some(())
        },
    )
    .await;
    event
}

async fn lifecycle(f: &mut Fixture, receiver: &cw::Receiver, secret: &str, control: Control) {
    let (mut leader, _) = f.quorum().await;
    f.write(
        leader,
        "POST",
        "/v3/deploy",
        json!({"resources": [app(APP, "persistent", 128, 1)]}),
    )
    .await;
    let create = f.next(leader, APP, "volume.create", 0).await;
    let volume = field(&create.data, "volume_id");
    let ids = field(&create.data, "request_id");
    repeats(f, receiver, secret, &create).await;
    (leader, _) = f.quorum().await;
    assert_eq!(f.starts(APP), 0);
    assert!(f.mounted(volume).is_empty());
    let good = json!({"external_id": EXTERNAL, "device": "/dev/simulated-volume-1"});
    for (label, body) in [
        ("missing external identity", json!({})),
        (
            "NFS address on block",
            json!({"external_id": EXTERNAL, "nfs": "fixture:/valid"}),
        ),
        (
            "relative component in device",
            json!({"external_id": EXTERNAL, "device": "/dev/../bad"}),
        ),
        (
            "unsolicited completion field",
            json!({"external_id": EXTERNAL, "target": "other"}),
        ),
    ] {
        f.refuse(leader, &create, label, &Answer::done(&create, body), 400)
            .await;
    }
    for (label, request) in [
        ("volume identity", volume),
        ("unknown request", "vr-unknown"),
    ] {
        f.refuse(
            leader,
            &create,
            label,
            &Answer::new(request, "done", good.clone()),
            404,
        )
        .await;
    }
    let read = Answer {
        reader: true,
        ..Answer::done(&create, good.clone())
    };
    f.refuse(leader, &create, "read principal", &read, 403)
        .await;
    f.worker_identity("fixture-different-instance").await;
    f.refuse(
        leader,
        &create,
        "committed target machine instance changed",
        &Answer::done(&create, good.clone()),
        409,
    )
    .await;
    f.worker_identity("fixture-instance").await;

    let disk = f.fake.join(EXTERNAL);
    std::fs::create_dir_all(&disk).unwrap();
    std::fs::write(disk.join(".nca-filesystem"), b"ext4\n").unwrap();
    std::fs::write(disk.join("fixture-sentinel"), b"same volume bytes").unwrap();
    f.provider_steps.push("create and attach");
    terminal(f, &create, &Answer::done(&create, good.clone()), control).await;
    mounted_workload(f, APP, &create).await;

    (leader, _) = f.quorum().await;
    let bigger = app(APP, "persistent", 192, 1);
    f.write(
        leader,
        "POST",
        "/v3/deploy",
        json!({"resources": [bigger.clone()]}),
    )
    .await;
    let resize = f.next(leader, APP, "volume.resize", 0).await;
    repeats(f, receiver, secret, &resize).await;
    (leader, _) = f.quorum().await;
    f.refuse(
        leader,
        &resize,
        "provisioning field on resize",
        &Answer::done(&resize, good.clone()),
        400,
    )
    .await;
    f.provider_steps.push("resize");
    terminal(f, &resize, &Answer::done(&resize, json!({})), Control::None).await;
    (leader, _) = f.quorum().await;
    assert_eq!(
        f.inventory(leader, volume).await.unwrap()["size_bytes"],
        192 * MIB
    );

    let detach = detach_for_removal(f, leader, volume, 0).await;
    repeats(f, receiver, secret, &detach).await;
    (leader, _) = f.quorum().await;
    f.refuse(
        leader,
        &detach,
        "provisioning field on detach",
        &Answer::done(&detach, good.clone()),
        400,
    )
    .await;
    f.provider_steps.push("detach");
    terminal(f, &detach, &Answer::done(&detach, json!({})), Control::None).await;
    (leader, _) = f.quorum().await;
    adopt(f, leader, volume, &bigger).await;
    let attach = f.next(leader, APP, "volume.attach", 0).await;
    let starts = f.starts(APP);
    repeats(f, receiver, secret, &attach).await;
    (leader, _) = f.quorum().await;
    assert_eq!(f.starts(APP), starts);
    assert!(f.cluster.world.running_of(&format!("{APP}/")).is_empty());
    assert!(f.mounted(volume).is_empty());
    f.refuse(
        leader,
        &attach,
        "wrong external identity",
        &Answer::done(&attach, json!({"external_id": "different-backing"})),
        409,
    )
    .await;
    f.refuse(
        leader,
        &attach,
        "crossed request on same physical volume",
        &Answer::new(ids, "done", json!({"external_id": EXTERNAL})),
        409,
    )
    .await;
    f.provider_steps.push("reattach");
    terminal(
        f,
        &attach,
        &Answer::done(&attach, good.clone()),
        Control::None,
    )
    .await;
    mounted_workload(f, APP, &attach).await;
    assert_eq!(
        std::fs::read(disk.join("fixture-sentinel")).unwrap(),
        b"same volume bytes"
    );

    (leader, _) = f.quorum().await;
    let second_detach = detach_for_removal(f, leader, volume, attach.seq).await;
    signed(receiver, secret, &second_detach).await;
    f.provider_steps.push("detach again");
    current(f, &second_detach, &Answer::done(&second_detach, json!({}))).await;
    adopt(f, leader, volume, &bigger).await;
    let fresh_attach = f
        .next(leader, APP, "volume.attach", second_detach.seq)
        .await;
    signed(receiver, secret, &fresh_attach).await;
    f.refuse(
        leader,
        &fresh_attach,
        "stale attach after superseding attachment",
        &Answer::done(&attach, json!({"external_id": EXTERNAL})),
        409,
    )
    .await;
    let before = f.snapshot(leader, &fresh_attach).await;
    let stale = Answer::done(&attach, good.clone());
    let reply = f
        .submit(leader, &f.infra, &stale.request, stale.verb, stale.body)
        .await;
    accepted(&reply, "identical stale attach returns original outcome");
    assert_eq!(f.snapshot(leader, &fresh_attach).await, before);
    trace(
        "superseding attachment remained pending",
        json!({"original_request": stale.request,
        "current_request": fresh_attach.data["request_id"], "original_outcome": reply.json,
        "physical_state_unchanged": true}),
    );
    f.provider_steps.push("third attachment");
    current(f, &fresh_attach, &Answer::done(&fresh_attach, good.clone())).await;
    mounted_workload(f, APP, &fresh_attach).await;
    let final_detach = detach_for_removal(f, leader, volume, fresh_attach.seq).await;
    signed(receiver, secret, &final_detach).await;
    f.provider_steps.push("final detach");
    current(f, &final_detach, &Answer::done(&final_detach, json!({}))).await;
    f.write(
        leader,
        "DELETE",
        &format!("/v3/volumes/{volume}"),
        json!({}),
    )
    .await;
    let delete = f.next(leader, APP, "volume.delete", 0).await;
    repeats(f, receiver, secret, &delete).await;
    (leader, _) = f.quorum().await;
    f.refuse(
        leader,
        &delete,
        "late conflicting detach during delete",
        &Answer::failed(&final_detach, "late detach"),
        409,
    )
    .await;
    f.refuse(
        leader,
        &delete,
        "provisioning field on delete",
        &Answer::done(&delete, good),
        400,
    )
    .await;
    let before = f.snapshot(leader, &delete).await;
    let mut late = Answer::done(&final_detach, json!({}));
    if control == Control::MatchVolume {
        let sql = f.sql(leader);
        late.request = sql
            .query_row(
                "SELECT request_id FROM volume_operation WHERE volume_id=?1 AND current=1",
                [volume],
                |r| r.get(0),
            )
            .unwrap();
        trace(
            "negative control injected",
            json!({"control": "match callback by volume ID only",
            "old_request": final_detach.data["request_id"], "forwarded_request": late.request}),
        );
    }
    let reply = f
        .submit(leader, &f.infra, &late.request, late.verb, late.body)
        .await;
    accepted(&reply, "identical late detach receipt");
    assert_eq!(
        f.snapshot(leader, &delete).await,
        before,
        "late detach must leave current delete untouched"
    );
    std::fs::remove_dir_all(&disk).unwrap();
    f.provider_steps.push("delete");
    terminal(f, &delete, &Answer::done(&delete, json!({})), Control::None).await;
    (leader, _) = f.quorum().await;
    assert!(f.inventory(leader, volume).await.is_none());
    let events = [
        &create,
        &resize,
        &detach,
        &attach,
        &second_detach,
        &fresh_attach,
        &final_detach,
        &delete,
    ];
    let requests = events
        .iter()
        .map(|event| field(&event.data, "request_id"))
        .collect::<BTreeSet<_>>();
    assert_eq!(requests.len(), events.len());
    assert_eq!(
        f.journal()
            .iter()
            .filter(|line| line.starts_with("mount "))
            .count(),
        3
    );
    assert_eq!(
        f.journal()
            .iter()
            .filter(|line| line.starts_with("unmount "))
            .count(),
        3
    );
    assert_eq!(
        f.journal()
            .iter()
            .filter(|line| line.starts_with("grow "))
            .count(),
        1
    );
    trace(
        "volume lifecycle settled",
        json!({"volume": volume, "requests": requests,
        "provider_actions": f.provider_steps, "worker_journal": f.journal(), "workload_starts": f.starts(APP)}),
    );
}

async fn permanent_failure(f: &mut Fixture, receiver: &cw::Receiver, secret: &str) {
    let (mut leader, _) = f.quorum().await;
    let app_id = "volume-permanent-failure";
    let probe_id = "volume-publication-probe";
    f.write(
        leader,
        "POST",
        "/v3/deploy",
        json!({"resources": [
            app(app_id, "shared", 32, 1), app(probe_id, "shared", 32, 1),
        ]}),
    )
    .await;
    let failed = f.next(leader, app_id, "volume.create", 0).await;
    let mut probe = f.next(leader, probe_id, "volume.create", 0).await;
    signed(receiver, secret, &failed).await;
    signed(receiver, secret, &probe).await;
    let external = "provider-shared-1";
    for (label, body) in [
        (
            "missing shared NFS address",
            json!({"external_id": external}),
        ),
        (
            "malformed shared NFS address",
            json!({"external_id": external, "nfs": "fixture:/../bad"}),
        ),
        (
            "block device on shared backing",
            json!({"external_id": external, "nfs": "fixture:/valid", "device": "/dev/shared"}),
        ),
    ] {
        f.refuse(leader, &failed, label, &Answer::done(&failed, body), 400)
            .await;
    }
    let canary = uuid::Uuid::new_v4().simple().to_string();
    let failure = Answer::failed(&failed, &canary);
    terminal(f, &failed, &failure, Control::None).await;
    (leader, _) = f.quorum().await;
    let baseline = f.snapshot(leader, &failed).await;
    let row = baseline.inventory.as_ref().unwrap();
    let digest = hex::encode(aws_lc_rs::digest::digest(
        &aws_lc_rs::digest::SHA256,
        canary.as_bytes(),
    ));
    let reason = format!(
        "provider reported a permanent create failure (reference {})",
        &digest[..12]
    );
    assert_eq!(row["state"], "failed");
    assert_eq!(row["message"], reason);
    assert!(!row.to_string().contains(&canary));
    assert_eq!(baseline.starts, 0);
    let good = json!({"external_id": external, "nfs": "fixture:/valid"});
    f.refuse(
        leader,
        &failed,
        "conflicting permanent failure",
        &Answer::failed(&failed, "separate failure"),
        409,
    )
    .await;
    f.refuse(
        leader,
        &failed,
        "conflicting success after permanent failure",
        &Answer::done(&failed, good.clone()),
        409,
    )
    .await;

    for interval in 1..=3 {
        set_clock(probe.ts + INTERVAL);
        let next = f.next(leader, probe_id, "volume.create", probe.seq).await;
        assert_eq!(next.data, probe.data);
        let delivered = signed(receiver, secret, &next).await;
        assert_eq!(f.snapshot(leader, &failed).await, baseline);
        let failed_webhooks = receiver
            .requests()
            .into_iter()
            .filter(|delivery| delivery.json()["data"]["request_id"] == failure.request)
            .count();
        assert_eq!(failed_webhooks, 1);
        trace(
            "failure did not republish",
            json!({"interval": interval, "request": failure.request,
            "failed_event_ids": baseline.notices, "failed_webhook_deliveries": failed_webhooks,
            "sanitized_reason": reason, "control_probe_event": next.seq,
            "control_probe_delivery": delivered, "mount_changes": 0, "starts": baseline.starts}),
        );
        probe = next;
    }

    current(
        f,
        &probe,
        &Answer::failed(&probe, "finish the independent publication probe"),
    )
    .await;
    f.write(leader, "DELETE", &format!("/v3/apps/{probe_id}"), json!({}))
        .await;
    f.write(
        leader,
        "POST",
        "/v3/deploy",
        json!({"resources": [app(app_id, "shared", 32, 2)]}),
    )
    .await;
    let fresh = f.next(leader, app_id, "volume.create", failed.seq).await;
    assert_ne!(fresh.data["request_id"], failed.data["request_id"]);
    assert_ne!(fresh.data["volume_id"], failed.data["volume_id"]);
    signed(receiver, secret, &fresh).await;
    let pending = f.snapshot(leader, &fresh).await;
    let replay = f
        .submit(
            leader,
            &f.infra,
            &failure.request,
            failure.verb,
            failure.body,
        )
        .await;
    accepted(
        &replay,
        "identical stale permanent failure returns original outcome",
    );
    assert_eq!(f.snapshot(leader, &fresh).await, pending);
    f.refuse(
        leader,
        &fresh,
        "conflicting stale permanent failure",
        &Answer::failed(&failed, "stale and different"),
        409,
    )
    .await;
    current(f, &fresh, &Answer::done(&fresh, good)).await;
    mounted_workload(f, app_id, &fresh).await;
    f.write(leader, "DELETE", &format!("/v3/apps/{app_id}"), json!({}))
        .await;
    let delete = f.next(leader, app_id, "volume.delete", fresh.seq).await;
    signed(receiver, secret, &delete).await;
    current(f, &delete, &Answer::done(&delete, json!({}))).await;
    trace(
        "fresh request resumed provisioning",
        json!({"stale_request": failed.data["request_id"],
        "fresh_request": fresh.data["request_id"], "identical_stale_status": replay.status,
        "fresh_volume": fresh.data["volume_id"], "fresh_started": true, "cleanup_request": delete.data["request_id"]}),
    );
}

async fn seeded_callbacks(f: &mut Fixture, receiver: &cw::Receiver, secret: &str) {
    let mut orderings = BTreeSet::new();
    for seed in 1..=20 {
        let mut rng = Rng::new(seed);
        let mut order = [0, 1, 2, 3, 4, 5];
        for i in (1..order.len()).rev() {
            order.swap(i, rng.below((i + 1) as u64) as usize);
        }
        let split = 1 + rng.below((order.len() - 1) as u64) as usize;
        assert!(orderings.insert((order, split)));
        let app_id = format!("volume-order-{seed:02}");
        let (old, view) = f.quorum().await;
        f.write(
            old,
            "POST",
            "/v3/deploy",
            json!({"resources": [app(&app_id, "shared", 32, 1)]}),
        )
        .await;
        let notice = f.next(old, &app_id, "volume.create", 0).await;
        let delivery = signed(receiver, secret, &notice).await;
        let request = field(&notice.data, "request_id");
        let mut replies = Vec::new();
        let mut winner = None;
        let mut leader = old;
        let mut successor_term = None;
        let mut endpoints = [old, (old + 1) % 3];
        let mut transition_count = 0;
        for (offset, action) in order.into_iter().enumerate() {
            if offset == split {
                let (next, follower, promoted) = f.rotate(old, view.term).await;
                leader = next;
                endpoints = [next, follower];
                successor_term = Some(promoted.term);
            }
            let (label, answer, expected, chooses_winner) = match action {
                0 | 1 | 2 => {
                    let group = action / 2;
                    let (label, message) = if group == 0 {
                        ("failure A", "seeded A")
                    } else {
                        ("failure B", "seeded B")
                    };
                    let status = if winner.is_none_or(|winner| winner == group) {
                        200
                    } else {
                        409
                    };
                    (label, Answer::failed(&notice, message), status, Some(group))
                }
                3 => (
                    "unknown request",
                    Answer::new("vr-unknown", "failed", json!({"message": "seeded unknown"})),
                    404,
                    None,
                ),
                4 => (
                    "physical volume ID",
                    Answer::new(
                        field(&notice.data, "volume_id"),
                        "failed",
                        json!({"message": "seeded unknown"}),
                    ),
                    404,
                    None,
                ),
                5 => (
                    "read principal",
                    Answer {
                        reader: true,
                        ..Answer::failed(&notice, "seeded forbidden")
                    },
                    403,
                    None,
                ),
                _ => unreachable!(),
            };
            let before = f.snapshot(leader, &notice).await;
            let node = endpoints[rng.below(2) as usize];
            let token = if answer.reader { &f.reader } else { &f.infra };
            let reply = f
                .submit(node, token, &answer.request, answer.verb, answer.body)
                .await;
            assert_eq!(
                reply.status,
                expected,
                "seed {seed}, {label}: {}",
                reply.summary()
            );
            let after = f.snapshot(leader, &notice).await;
            if winner.is_none() && chooses_winner.is_some() {
                assert!(before.receipts[0].2.is_none());
                assert!(after.receipts[0].2.is_some());
                assert_eq!(after.inventory.unwrap()["state"], "failed");
                assert_eq!(before.mounts, after.mounts);
                assert_eq!(before.journal, after.journal);
                assert_eq!(before.starts, after.starts);
                transition_count += 1;
                winner = chooses_winner;
            } else {
                assert_eq!(after, before, "seed {seed}, {label} changed state");
            }
            replies.push(
                json!({"action": action, "label": label, "controller": node, "request": answer.request, "status": reply.status,
                "code": reply.json["error"]["code"], "after_leader_loss": offset >= split}),
            );
        }
        assert_eq!(transition_count, 1);
        f.rejoin(old, leader).await;
        let expected = f.snapshot(leader, &notice).await;
        for voter in VOTERS {
            assert_eq!(f.snapshot(voter, &notice).await, expected);
        }
        f.write(leader, "DELETE", &format!("/v3/apps/{app_id}"), json!({}))
            .await;
        assert!(
            f.inventory(leader, field(&notice.data, "volume_id"))
                .await
                .is_none()
        );
        trace(
            "seeded order across leader loss",
            json!({"seed": seed, "split": split, "ordered_replies": replies,
            "old_term": view.term, "new_term": successor_term, "request": request, "event": notice.seq,
            "delivery_id": delivery, "terminal_transitions": transition_count, "mount_changes": 0, "voters_agree": 3}),
        );
    }
    assert_eq!(orderings.len(), 20);
}

async fn job_responder(f: &Fixture) {
    let (lead, _) = f.quorum().await;
    // Infrastructure attempts need capacity on the controllers. The block flow kept
    // the voters below the app's reservation so its disk stayed on the worker.
    for idx in VOTERS {
        f.set_facts(idx, mach::Spec::roomy(), None).await;
    }
    wait_until(
        LONG,
        "infrastructure capacity reported by the voters",
        || async {
            VOTERS
                .into_iter()
                .all(|idx| {
                    let id = f.cluster.nodes[idx].id();
                    f.state(lead).machine(id).unwrap().is_some_and(|machine| {
                        machine.info.facts.cpu_milli == Some(8_000)
                            && machine.info.reserve.cpu_milli == Some(0)
                    })
                })
                .then_some(())
        },
    )
    .await;
    f.write(lead, "DELETE", &format!("/v3/webhooks/{HOOK}"), json!({}))
        .await;
    let apps = ["volume-job-a", "volume-job-b"];
    let job = json!({"kind": "job", "spec": {
        "id": JOB, "image": "fixture/volume-responder:1", "on": ["volume.*"],
        "reserved_cpu": 0.1, "reserved_memory": 32 * MIB, "timeout": 45_000,
        "infrastructure": true,
    }});
    f.write(
        lead,
        "POST",
        "/v3/deploy",
        json!({"resources": [job,
        app(apps[0], "shared", 32, 1), app(apps[1], "shared", 32, 1)]}),
    )
    .await;
    let first = f.next(lead, apps[0], "volume.create", 0).await;
    let second = f.next(lead, apps[1], "volume.create", 0).await;
    let prefix = format!("_crons/{JOB}.");
    let attempt = wait_until(LONG, "designated job attempts provision", || async {
        f.cluster.world.running_of(&prefix).into_iter().next()
    })
    .await;
    let input: Value = serde_json::from_str(&attempt.spec.env["NCA_EVENT"]).unwrap();
    let (own, other) = if input["data"]["request_id"] == first.data["request_id"] {
        (&first, &second)
    } else {
        (&second, &first)
    };
    assert_eq!(input["data"]["request_id"], own.data["request_id"]);
    assert_eq!(input["id"], own.seq);
    let key = &attempt.spec.env["NCA_API_KEY"];
    let approved = Answer::failed(own, "designated job fixture");
    let crossed = Answer::failed(other, "different request fixture");
    let before = f.snapshot(lead, other).await;
    let wrong = f
        .submit(lead, key, &crossed.request, crossed.verb, crossed.body)
        .await;
    assert_eq!(wrong.status, 403, "{}", wrong.summary());
    assert_eq!(f.snapshot(lead, other).await, before);
    let own_reply = f
        .submit(lead, key, &approved.request, approved.verb, approved.body)
        .await;
    accepted(&own_reply, "job attempt completes its scoped request");
    assert_eq!(f.snapshot(lead, other).await, before);
    assert!(f.receipt(lead, &approved.request).is_some());
    trace(
        "designated job responder scope",
        json!({"event": own.seq, "request": approved.request,
        "crossed_request": crossed.request, "crossed_status": wrong.status,
        "own_status": own_reply.status, "unrelated_request_unchanged": true}),
    );
    current(
        f,
        other,
        &Answer::failed(other, "complete second job fixture"),
    )
    .await;
    for app in apps {
        f.write(lead, "DELETE", &format!("/v3/apps/{app}"), json!({}))
            .await;
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
#[ignore = "requires the Linux controlled-clock runner"]
async fn vvol003_current_request_survives_republication_and_failover() {
    set_clock(
        chrono::DateTime::parse_from_rfc3339("2026-12-12T16:30:00Z")
            .unwrap()
            .timestamp_millis(),
    );
    let control = match std::env::var("VVOL003_CONTROL").as_deref() {
        Ok("match-volume") => Control::MatchVolume,
        Ok("drop-receipt") => Control::DropReceipt,
        Err(std::env::VarError::NotPresent) => Control::None,
        other => panic!("unknown VVOL003_CONTROL: {other:?}"),
    };
    let receiver = cw::Receiver::start().await;
    let mut f = Fixture::start().await;
    let (leader, _) = f.quorum().await;
    let secret = uuid::Uuid::new_v4().simple().to_string();
    f.write(
        leader,
        "PUT",
        &format!("/v3/secrets/{HOOK}"),
        json!({"value": secret}),
    )
    .await;
    f.write(
        leader,
        "POST",
        "/v3/deploy",
        json!({"resources": [{"kind": "webhook", "spec": {
            "id": HOOK, "url": receiver.url, "events": ["volume.*"],
            "secret": {"secret": HOOK}, "infrastructure": true,
        }}]}),
    )
    .await;
    lifecycle(&mut f, &receiver, &secret, control).await;
    assert!(
        control == Control::None,
        "negative control escaped the lifecycle oracle"
    );
    permanent_failure(&mut f, &receiver, &secret).await;
    seeded_callbacks(&mut f, &receiver, &secret).await;
    job_responder(&f).await;
    f.cluster.shutdown_all().await;
    trace(
        "fixture complete",
        json!({"operation_types": 5, "seeded_orderings": 20, "failure_intervals": 3}),
    );
}
