//! COR-125, simulated half: `GET /v3/cluster/status` against committed state, 20 seeds, five
//! real nodes in one process (real Raft, SQLite and API; Docker, network and proxy are the
//! fakes of `daemon/tests/support`).
//!
//! This file is NOT part of the repository's test suite. `run-sim.sh` copies it to
//! `daemon/tests/cor125_status.rs` for one run and removes it afterwards.
//!
//! # The 10 steps of every seed
//!
//! 1. `init` of node 0 (a cluster of one machine)
//! 2. 3. 4. 5. the joins of nodes 1 to 4. The seed picks which of the four joins is a worker
//!    (the other three are controllers), who issues the invite and which controller is the peer.
//! 6. `deploy` of app `a` (2..=4 ready pods) and app `p` (1..=2 pods that cannot be placed, they
//!    require a label no machine has) in one batch
//! 7. scale `a` up by 2..=3
//! 8. scale `a` down to 1..=2
//! 9. remove an app (`a` on even seeds, `p` on odd seeds)
//! 10. the leave of a non-voter (the standby controller or the worker, by seed)
//!
//! # What "no write is in flight" means (fixed before the run)
//!
//! The daemons write to their own log all the time (about 4 entries a second per cluster: the
//! first trial run showed the applied index moving by about 490 in 120 s on a cluster doing
//! nothing, while the revision stayed 0), so the index cannot be required to stand still. A
//! write is in flight when anything the API can show changes: the signature, taken every 250 ms,
//! is identical for 3 s. It holds every controller's whole status answer, the machines (id,
//! state), the pods (id, state, machine) and the head of the event log, and every pod must be
//! `ready` or `pending` and every machine `active`. The signature is taken again after the
//! reads of a step; if it changed, the step is read again (at most 3 times). The kinds of the
//! log entries committed during the reads, and from the start of the quiet window to the end of
//! the reads, are counted from the leader's own log and reported with every step.
//!
//! # What is compared at every step, on every controller (voter or standby)
//!
//! - `revision` equals the revision the newest committing call returned (0 before the first,
//!   decision of v2.md 10.3: only declarative changes count; joins and the leave are not)
//! - `voter_ids` equals the set of machines whose own `GET /v3/local/status` says `role: voter`
//! - `machine_count`, `app_count`, `pod_count` equal the lengths of `GET /v3/machines`, `GET
//!   /v3/apps` and the sum of `GET /v3/apps/{id}/pods` (pending pods included), read through
//!   the same controller with page size 2 and every `next_page_token` followed to the end
//! - `leader_id` equals the machine whose own local status names itself leader (exactly one)
//! - `quorum_available` is true
//! - all controllers give the same whole answer, on the Unix socket and on the TLS listener
//! - a worker's TLS listener answers `403 forbidden`
//!
//! Extra, reported apart: the counts equal what the test deployed, and the voter set has the
//! size the design gives (3 once three controllers are enrolled, else 1).

mod support;

use nabedra_container_apps::cluster::{InitOptions, init};
use nabedra_container_apps::types::ReserveRequest;
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};
use std::time::{Duration, Instant};
use support::v3::{invite_v3, wait_serving_v3};
use support::{Admin, Cluster, LONG, NodeOpts, Rng};

const IMAGE: &str = "docker.io/fixture/cor125:1";
const DIGEST: &str = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
const TEST_ID: u8 = 214;
const QUIET: Duration = Duration::from_secs(3);
const SAMPLE: Duration = Duration::from_millis(250);
const PAGE: u32 = 2;

fn seeds() -> Vec<u64> {
    match std::env::var("COR125_SEEDS") {
        Ok(v) => v.split(',').map(|s| s.trim().parse().unwrap()).collect(),
        Err(_) => (1..=20).collect(),
    }
}

fn idstr(v: &Value) -> String {
    match v.as_str() {
        Some(s) => s.to_string(),
        None => v.to_string(),
    }
}

/// The command kind of a Raft log entry (the first key of its command), or `Blank` or `Membership`.
fn kind_of(v: &Value) -> String {
    fn first_key(v: &Value) -> String {
        match v {
            Value::String(s) => s.clone(),
            Value::Object(o) => match o.get("type").or_else(|| o.get("kind")) {
                Some(Value::String(t)) => t.clone(),
                _ => o.keys().next().cloned().unwrap_or_default(),
            },
            other => other.to_string(),
        }
    }
    match &v["payload"] {
        Value::Object(o) => match o.iter().next() {
            Some((k, inner)) if k == "Normal" => first_key(&inner["command"]),
            Some((k, _)) => k.clone(),
            None => "?".into(),
        },
        other => first_key(other),
    }
}

fn out(kind: &str, data: Value) {
    println!("COR125 {}", json!({"kind": kind, "data": data}));
}

fn app_spec(id: &str, scale: u64, requires: Value) -> Value {
    json!({"id": id, "image": IMAGE, "port": null, "scale": scale, "requires": requires,
        "reserved_cpu": 0.05, "reserved_memory": 16 * 1024 * 1024u64, "max_cpu": 1,
        "max_memory": 256 * 1024 * 1024u64, "stop_timeout": 2_000})
}

fn deploy_body(specs: &[Value]) -> Value {
    json!({"resources": specs.iter().map(|s| json!({"kind": "app", "spec": s})).collect::<Vec<_>>()})
}

/// Every item of a list, `PAGE` items per call, every `next_page_token` followed.
async fn paged(admin: &Admin, path: &str) -> (Vec<Value>, u32) {
    let mut items = Vec::new();
    let mut token: Option<String> = None;
    let mut calls = 0;
    loop {
        let p = match &token {
            Some(t) => format!("{path}?limit={PAGE}&page_token={t}"),
            None => format!("{path}?limit={PAGE}"),
        };
        calls += 1;
        let v = admin
            .get(&p)
            .await
            .unwrap_or_else(|e| panic!("GET {p}: {e}"));
        items.extend(v["items"].as_array().cloned().unwrap_or_default());
        match v["next_page_token"].as_str() {
            Some(t) if !t.is_empty() => token = Some(t.to_string()),
            _ => return (items, calls),
        }
        assert!(calls < 10_000, "paging of {path} does not end");
    }
}

struct Run {
    seed: u64,
    c: Cluster,
    rng: Rng,
    /// The revision the newest committing call returned.
    revision: u64,
    /// Nodes that are in the cluster (not left yet), in join order.
    enrolled: Vec<usize>,
    worker: BTreeSet<usize>,
    /// What the test deployed: app -> (ready pods wanted, pending pods wanted).
    apps: BTreeMap<String, (u64, u64)>,
    failures: Vec<String>,
    checks: u64,
    reads: u32,
    max_wait_ms: u128,
    /// Kinds of log entries committed from the start of the quiet window to the end of the reads,
    /// summed over the run.
    wrote: BTreeMap<String, u64>,
}

impl Run {
    fn controllers(&self) -> Vec<usize> {
        self.enrolled
            .iter()
            .copied()
            .filter(|i| !self.worker.contains(i))
            .collect()
    }

    fn pick_controller(&mut self) -> usize {
        let c = self.controllers();
        c[self.rng.below(c.len() as u64) as usize]
    }

    fn fail(&mut self, step: &str, what: String) {
        out("FAIL", json!({"seed": self.seed, "step": step, "what": what}));
        self.failures
            .push(format!("seed {} step {step}: {what}", self.seed));
    }

    fn check(&mut self, step: &str, ok: bool, what: impl FnOnce() -> String) {
        self.checks += 1;
        if !ok {
            let w = what();
            self.fail(step, w);
        }
    }

    /// Last applied index of every machine that holds replicated state.
    fn applied(&self) -> BTreeMap<usize, u64> {
        self.enrolled
            .iter()
            .filter_map(|&i| {
                let n = &self.c.nodes[i];
                let state = n.node.as_ref()?.cluster.as_ref()?.group_state()?;
                Some((i, state.applied()))
            })
            .collect()
    }

    /// The index of the node that leads now.
    fn leader_node(&self) -> Option<usize> {
        self.enrolled.iter().copied().find(|&i| {
            self.c.nodes[i]
                .node
                .as_ref()
                .and_then(|n| n.cluster.as_ref())
                .and_then(|c| c.raft.as_ref())
                .and_then(|r| r.leader())
                .is_some_and(|l| l.is_self)
        })
    }

    /// The command kinds of the log entries `from < idx <= to`, read from the leader's own log.
    fn log_kinds(&self, from: u64, to: u64) -> BTreeMap<String, u64> {
        let mut kinds = BTreeMap::new();
        let Some(leader) = self.leader_node() else {
            return kinds;
        };
        let conn = support::db::open(&self.c.nodes[leader].cfg.raft_db()).unwrap();
        let mut st = conn
            .prepare("SELECT entry FROM log WHERE idx>?1 AND idx<=?2")
            .unwrap();
        let rows = st
            .query_map([from as i64, to as i64], |r| r.get::<_, Vec<u8>>(0))
            .unwrap();
        for bytes in rows {
            let v: Value = serde_json::from_slice(&bytes.unwrap()).unwrap();
            *kinds.entry(kind_of(&v)).or_insert(0) += 1;
        }
        kinds
    }

    /// What changes when anything declarative commits: every controller's whole status answer,
    /// the machines (id, state), the pods (id, state, machine) and the head of the event log.
    async fn signature(&self, head: &mut u64) -> Value {
        let mut statuses = BTreeMap::new();
        for &i in &self.controllers() {
            let a = self.c.admin_of(i);
            statuses.insert(i.to_string(), a.get("/v3/cluster/status").await.ok());
        }
        let a = self.c.admin_of(self.controllers()[0]);
        let machines: Vec<Value> = a
            .list_all("/v3/machines")
            .await
            .unwrap_or_default()
            .iter()
            .map(|m| json!([m["id"], m["state"]]))
            .collect();
        let mut pods: Vec<Value> = Vec::new();
        for app in a.list_all("/v3/apps").await.unwrap_or_default() {
            let id = app["id"].as_str().unwrap().to_string();
            for p in a.list_all(&format!("/v3/apps/{id}/pods")).await.unwrap_or_default() {
                pods.push(json!([p["id"], p["state"], p["machine_id"]]));
            }
        }
        pods.sort_by_key(|v| v.to_string());
        loop {
            let page = a
                .get(&format!("/v3/events?cursor={head}&limit=500"))
                .await
                .unwrap_or(json!({"items": []}));
            let items = page["items"].as_array().cloned().unwrap_or_default();
            if let Some(last) = items.last() {
                *head = last["id"].as_u64().unwrap_or(*head);
            }
            if items.len() < 500 {
                break;
            }
        }
        json!({"statuses": statuses, "machines": machines, "pods": pods, "event_head": *head})
    }

    /// Waits until no write is in flight (see the module docs); returns the signature and how
    /// long the wait took.
    async fn settle(&mut self, step: &str) -> (Value, u128, u64, u64) {
        let start = Instant::now();
        let mut head = 0u64;
        let mut stable: Option<(Instant, Value)> = None;
        let mut stable_applied = 0u64;
        loop {
            let sig = self.signature(&mut head).await;
            let settled = sig["pods"]
                .as_array()
                .unwrap()
                .iter()
                .all(|p| p[1] == "ready" || p[1] == "pending")
                && sig["machines"].as_array().unwrap().iter().all(|m| m[1] == "active" || m[1] == "left")
                && sig["statuses"].as_object().unwrap().values().all(|s| !s.is_null());
            match (&stable, settled) {
                (Some((t, was)), true) if *was == sig => {
                    if t.elapsed() >= QUIET {
                        let took = start.elapsed().as_millis();
                        self.max_wait_ms = self.max_wait_ms.max(took);
                        return (sig, took, head, stable_applied);
                    }
                }
                (_, true) => {
                    stable = Some((Instant::now(), sig.clone()));
                    stable_applied = self.applied().values().copied().max().unwrap_or(0);
                }
                (_, false) => stable = None,
            }
            if start.elapsed() > Duration::from_secs(120) {
                self.fail(
                    step,
                    format!("a write is still in flight after 120 s: signature {sig}"),
                );
                return (sig, start.elapsed().as_millis(), head, stable_applied);
            }
            tokio::time::sleep(SAMPLE).await;
        }
    }

    async fn wait_pods(&mut self, step: &str) {
        let want: BTreeMap<String, u64> = self
            .apps
            .iter()
            .map(|(a, (r, p))| (a.clone(), r + p))
            .collect();
        let admin = self.c.admin_of(self.controllers()[0]);
        let start = Instant::now();
        loop {
            let mut ok = true;
            for (app, n) in &want {
                let (pods, _) = paged(&admin, &format!("/v3/apps/{app}/pods")).await;
                let (ready, pending) = self.apps[app];
                let r = pods.iter().filter(|p| p["state"] == "ready").count() as u64;
                let q = pods.iter().filter(|p| p["state"] == "pending").count() as u64;
                ok &= pods.len() as u64 == *n && r == ready && q == pending;
            }
            if ok {
                return;
            }
            if start.elapsed() > Duration::from_secs(90) {
                let mut seen = BTreeMap::new();
                for app in want.keys() {
                    let (pods, _) = paged(&admin, &format!("/v3/apps/{app}/pods")).await;
                    seen.insert(app.clone(), pods);
                }
                self.fail(step, format!("pods not as deployed after 90 s: {seen:?}"));
                return;
            }
            tokio::time::sleep(SAMPLE).await;
        }
    }

    // ───────────────────────────── the reads of one step ─────────────────────────────

    async fn observe(&mut self, step: &str, expect_machines: u64) {
        let (mut sig, waited, mut head, quiet_from) = self.settle(step).await;
        let mut attempt = 0;
        loop {
            attempt += 1;
            self.reads += 1;
            let before = self.applied();
            let sample = self.read_all(step).await;
            let after = self.applied();
            let sig2 = self.signature(&mut head).await;
            if sig == sig2 || attempt >= 3 {
                if sig != sig2 {
                    self.fail(step, format!("the signature moved during the reads: {sig} -> {sig2}"));
                }
                self.judge(step, &sample, expect_machines);
                let from = before.values().copied().max().unwrap_or(0);
                let to = after.values().copied().max().unwrap_or(0);
                let wrote = self.log_kinds(from, to);
                let wrote_window = self.log_kinds(quiet_from, to);
                for (k, n) in &wrote_window {
                    *self.wrote.entry(k.clone()).or_insert(0) += n;
                }
                out(
                    "step",
                    json!({"seed": self.seed, "step": step, "waited_ms": waited,
                        "read_attempts": attempt, "expected_revision": self.revision,
                        "applied_before_reads": before, "applied_after_reads": after,
                        "log_entries_during_reads": wrote,
                        "log_entries_from_quiet_start_to_reads_end": wrote_window,
                        "quiet_started_at_index": quiet_from,
                        "answers": sample.answers}),
                );
                return;
            }
            sig = sig2;
        }
    }

    async fn read_all(&self, step: &str) -> Sample {
        let token = self.c.admin_token.clone().expect("admin token");
        let mut s = Sample::default();
        for &i in &self.enrolled.clone() {
            let local = self.c.admin_of(i);
            let st = local
                .get("/v3/local/status")
                .await
                .unwrap_or_else(|e| panic!("node {i} local status: {e}"));
            s.local.insert(i, st);
        }
        for &i in &self.enrolled.clone() {
            let role = s.local[&i]["role"].as_str().unwrap_or("?").to_string();
            let tls = Admin::tls(self.c.nodes[i].listen(), Some(&token));
            let via_tls = tls.get("/v3/cluster/status").await;
            if role == "member" {
                // A worker: nothing to compare, the TLS listener refuses.
                s.worker_tls.insert(i, via_tls.map(|_| "answered".to_string()).unwrap_or_else(|e| {
                    format!("{}:{}", e.code.as_str(), e.message)
                }));
                continue;
            }
            let local = self.c.admin_of(i);
            let status = local.get("/v3/cluster/status").await;
            let machines = paged(&local, "/v3/machines").await;
            let apps = paged(&local, "/v3/apps").await;
            let mut pods = 0u64;
            let mut calls = machines.1 + apps.1;
            let mut per_app = BTreeMap::new();
            for a in &apps.0 {
                let id = a["id"].as_str().unwrap().to_string();
                let (p, c) = paged(&local, &format!("/v3/apps/{id}/pods")).await;
                calls += c;
                pods += p.len() as u64;
                per_app.insert(id, p.len());
            }
            s.answers.push(json!({
                "node": i, "role": role, "machine": s.local[&i]["machine"],
                "status": status.as_ref().ok(), "status_error": status.as_ref().err().map(|e| e.to_string()),
                "tls": via_tls.as_ref().ok(), "tls_error": via_tls.as_ref().err().map(|e| e.to_string()),
                "listed": {"machines": machines.0.len(), "apps": apps.0.len(), "pods": pods, "per_app": per_app,
                           "page_calls": calls},
            }));
        }
        let _ = step;
        s
    }

    fn judge(&mut self, step: &str, s: &Sample, expect_machines: u64) {
        let rev = self.revision;
        let voters: BTreeSet<String> = s
            .local
            .values()
            .filter(|l| l["role"] == "voter")
            .map(|l| idstr(&l["machine"]))
            .collect();
        let selfleaders: Vec<String> = s
            .local
            .values()
            .filter(|l| l["role"] == "voter" && l["leader"] == l["machine"])
            .map(|l| idstr(&l["machine"]))
            .collect();
        self.check(step, selfleaders.len() == 1, || {
            format!("machines naming themselves leader: {selfleaders:?}")
        });
        for l in s.local.values().filter(|l| l["role"] == "voter") {
            let named = idstr(&l["leader"]);
            self.check(step, selfleaders.first() == Some(&named), || {
                format!("a voter's own status names leader {named}, not {selfleaders:?}")
            });
        }
        let by_design = if self.controllers().len() >= 3 { 3 } else { 1 };
        self.check(step, voters.len() == by_design, || {
            format!("EXTRA voters by design {by_design}, own status says {voters:?}")
        });
        let mut first: Option<Value> = None;
        for a in &s.answers {
            let node = a["node"].as_u64().unwrap();
            let who = format!("node {node} ({})", a["role"]);
            let Some(st) = a["status"].as_object().map(|_| a["status"].clone()) else {
                self.fail(step, format!("{who}: no cluster status: {}", a["status_error"]));
                continue;
            };
            self.check(step, st["revision"] == json!(rev), || {
                format!("{who}: revision {} but the newest committing call returned {rev}", st["revision"])
            });
            let reported: BTreeSet<String> = st["voter_ids"]
                .as_array()
                .unwrap()
                .iter()
                .map(|v| v.as_str().unwrap().to_string())
                .collect();
            self.check(step, reported == voters, || {
                format!("{who}: voter_ids {reported:?}, voters' own status {voters:?}")
            });
            let sorted: Vec<&str> = st["voter_ids"].as_array().unwrap().iter().map(|v| v.as_str().unwrap()).collect();
            self.check(step, sorted.windows(2).all(|w| w[0] < w[1]), || format!("{who}: voter_ids not sorted {sorted:?}"));
            let l = &a["listed"];
            self.check(step, st["machine_count"] == l["machines"], || {
                format!("{who}: machine_count {} but {} machines listed", st["machine_count"], l["machines"])
            });
            self.check(step, st["app_count"] == l["apps"], || {
                format!("{who}: app_count {} but {} apps listed", st["app_count"], l["apps"])
            });
            self.check(step, st["pod_count"] == l["pods"], || {
                format!("{who}: pod_count {} but {} pods listed ({})", st["pod_count"], l["pods"], l["per_app"])
            });
            self.check(step, st["leader_id"].as_str() == selfleaders.first().map(String::as_str), || {
                format!("{who}: leader_id {} but the machine naming itself leader is {selfleaders:?}", st["leader_id"])
            });
            self.check(step, st["quorum_available"] == json!(true), || {
                format!("{who}: quorum_available {}", st["quorum_available"])
            });
            self.check(step, a["tls"] == a["status"], || {
                format!("{who}: TLS answer {} differs from the socket answer {}", a["tls"], a["status"])
            });
            match &first {
                None => first = Some(st.clone()),
                Some(f) => {
                    let same = *f == st;
                    self.check(step, same, || format!("{who}: answer {st} differs from {f}"));
                }
            }
            // Extra: the numbers the test deployed.
            let want_apps = self.apps.len() as u64;
            let want_pods: u64 = self.apps.values().map(|(r, p)| r + p).sum();
            self.check(step, st["machine_count"] == json!(expect_machines), || {
                format!("EXTRA {who}: machine_count {} but {expect_machines} machines are enrolled", st["machine_count"])
            });
            self.check(step, st["app_count"] == json!(want_apps), || {
                format!("EXTRA {who}: app_count {} but {want_apps} apps are deployed", st["app_count"])
            });
            self.check(step, st["pod_count"] == json!(want_pods), || {
                format!("EXTRA {who}: pod_count {} but {want_pods} pods are wanted", st["pod_count"])
            });
        }
        let workers: Vec<usize> = s.worker_tls.keys().copied().collect();
        for w in workers {
            let r = s.worker_tls[&w].clone();
            self.check(step, r.starts_with("forbidden:"), || format!("worker node {w}: TLS cluster status answered {r}"));
        }
        // Every controller must have been read.
        let read: BTreeSet<usize> = s.answers.iter().map(|a| a["node"].as_u64().unwrap() as usize).collect();
        let want: BTreeSet<usize> = self.controllers().into_iter().collect();
        self.check(step, read == want, || format!("controllers read {read:?}, enrolled controllers {want:?}"));
    }

    // ───────────────────────────── the steps ─────────────────────────────

    async fn join(&mut self, node: usize, role: &str) {
        let issuer = self.pick_controller();
        let peer = self.pick_controller();
        let token = invite_v3(&self.c, issuer, role).await;
        self.c
            .try_join(node, peer, &token)
            .await
            .unwrap_or_else(|e| panic!("join node {node} as {role} through {peer}: {e}"));
        self.c.kill(node).await;
        self.c.start(node).await;
        wait_serving_v3(&self.c, node, role == "controller").await;
        self.enrolled.push(node);
        if role == "worker" {
            self.worker.insert(node);
        }
        out("join", json!({"seed": self.seed, "node": node, "role": role, "invite_on": issuer, "peer": peer}));
    }

    async fn write(&mut self, via: usize, method: &str, path: &str, body: Option<Value>) -> Value {
        let admin = self.c.admin_of(via);
        let r = admin.call(method, path, body.clone(), &[]).await;
        out(
            "write",
            json!({"seed": self.seed, "via": via, "method": method, "path": path,
                "response": r.as_ref().ok(), "error": r.as_ref().err().map(|e| e.to_string())}),
        );
        let v = r.unwrap_or_else(|e| panic!("{method} {path} via node {via}: {e}"));
        let rev = v["revision"]
            .as_u64()
            .unwrap_or_else(|| panic!("{method} {path} returned no revision: {v}"));
        assert!(rev > self.revision, "the revision did not advance: {rev} after {}", self.revision);
        assert_eq!(rev, self.revision + 1, "one commit is one revision");
        self.revision = rev;
        v
    }
}

#[derive(Default)]
struct Sample {
    local: BTreeMap<usize, Value>,
    answers: Vec<Value>,
    worker_tls: BTreeMap<usize, String>,
}

async fn run_seed(seed: u64) -> (Vec<String>, u64, u32, u128) {
    let mut c = Cluster::new(TEST_ID).await;
    for _ in 0..5 {
        c.add_node(NodeOpts::default()).await;
    }
    c.world.set_tag(IMAGE, DIGEST);
    let mut rng = Rng::new(seed);
    let worker_join = 1 + rng.below(4) as usize; // which of nodes 1..=4 is the worker
    let mut r = Run {
        seed,
        c,
        rng,
        revision: 0,
        enrolled: vec![0],
        worker: BTreeSet::new(),
        apps: BTreeMap::new(),
        failures: Vec::new(),
        checks: 0,
        reads: 0,
        max_wait_ms: 0,
        wrote: BTreeMap::new(),
    };
    out("seed", json!({"seed": seed, "worker_node": worker_join}));

    // 1. init
    r.c.start(0).await;
    let initialised = init(
        r.c.nodes[0].node.as_ref().unwrap(),
        InitOptions {
            name: format!("cor125-{seed}"),
            advertise: r.c.nodes[0].advertise(),
            pod_cidr: "100.64.0.0/10".parse().unwrap(),
            machine_prefix: 24,
            restore: None,
            restore_authority: None,
            admin_sans: Vec::new(),
            reserve: ReserveRequest::default(),
        },
    )
    .await
    .expect("init node 0");
    r.c.nodes[0].machine = Some(initialised.machine);
    r.c.admin_token = Some(initialised.api_key.clone());
    r.c.init_result = Some(initialised);
    r.c.kill(0).await;
    r.c.start(0).await;
    wait_serving_v3(&r.c, 0, true).await;
    r.observe("1 init", 1).await;

    // 2..5. joins
    for node in 1..=4usize {
        let role = if node == worker_join { "worker" } else { "controller" };
        r.join(node, role).await;
        let n = r.enrolled.len() as u64;
        r.observe(&format!("{} join of node {node} as {role}", node + 1), n).await;
    }

    // 6. deploy: `a` runs, `p` cannot be placed
    let a0 = 2 + r.rng.below(3);
    let p0 = 1 + r.rng.below(2);
    let via = r.pick_controller();
    let body = deploy_body(&[
        app_spec("a", a0, json!({})),
        app_spec("p", p0, json!({"gpu": "yes"})),
    ]);
    r.write(via, "POST", "/v3/deploy", Some(body)).await;
    r.apps.insert("a".into(), (a0, 0));
    r.apps.insert("p".into(), (0, p0));
    r.wait_pods("6 deploy").await;
    r.observe("6 deploy", 5).await;

    // 7. scale up
    let a1 = a0 + 2 + r.rng.below(2);
    let via = r.pick_controller();
    r.write(via, "POST", "/v3/deploy", Some(deploy_body(&[app_spec("a", a1, json!({}))]))).await;
    r.apps.insert("a".into(), (a1, 0));
    r.wait_pods("7 scale up").await;
    r.observe("7 scale up", 5).await;

    // 8. scale down
    let a2 = 1 + r.rng.below(2);
    let via = r.pick_controller();
    r.write(via, "POST", "/v3/deploy", Some(deploy_body(&[app_spec("a", a2, json!({}))]))).await;
    r.apps.insert("a".into(), (a2, 0));
    r.wait_pods("8 scale down").await;
    r.observe("8 scale down", 5).await;

    // 9. remove an app
    let gone = if seed % 2 == 0 { "a" } else { "p" };
    let via = r.pick_controller();
    r.write(via, "DELETE", &format!("/v3/apps/{gone}"), None).await;
    r.apps.remove(gone);
    r.wait_pods("9 remove").await;
    r.observe(&format!("9 remove app {gone}"), 5).await;

    // 10. leave of a non-voter
    let st = {
        let mut m = BTreeMap::new();
        for &i in &r.enrolled {
            m.insert(i, r.c.admin_of(i).get("/v3/local/status").await.expect("local status"));
        }
        m
    };
    let non_voters: Vec<usize> = st.iter().filter(|(_, v)| v["role"] != "voter").map(|(i, _)| *i).collect();
    out("non_voters", json!({"seed": seed, "nodes": non_voters, "roles": st.iter().map(|(i, v)| (i.to_string(), v["role"].clone())).collect::<BTreeMap<_, _>>()}));
    let leaver = non_voters[r.rng.below(non_voters.len() as u64) as usize];
    let leaver_role = st[&leaver]["role"].as_str().unwrap().to_string();
    let rev_before = r.revision;
    let res = r.c.admin_of(leaver).post("/v3/local/leave", json!({})).await;
    out("leave", json!({"seed": seed, "node": leaver, "role": leaver_role, "response": res.as_ref().ok(), "error": res.as_ref().err().map(|e| e.to_string())}));
    res.unwrap_or_else(|e| panic!("leave of node {leaver}: {e}"));
    assert_eq!(r.revision, rev_before);
    // The machine is gone from the cluster when its record no longer reads `active` or
    // `leaving`: it is absent from the list or says so itself. Every state seen is reported.
    let leaver_id = idstr(&st[&leaver]["machine"]);
    let watcher = r.c.admin_of(r.controllers().into_iter().find(|&i| i != leaver).unwrap());
    let mut seen: Vec<String> = Vec::new();
    let polled = Instant::now();
    loop {
        let list = watcher.list_all("/v3/machines").await.unwrap_or_default();
        let state = list
            .iter()
            .find(|m| idstr(&m["id"]) == leaver_id)
            .map(|m| idstr(&m["state"]))
            .unwrap_or_else(|| "absent".to_string());
        if seen.last() != Some(&state) {
            seen.push(state.clone());
        }
        if state != "active" && state != "leaving" {
            break;
        }
        if polled.elapsed() > LONG {
            break;
        }
        tokio::time::sleep(Duration::from_millis(250)).await;
    }
    out("leave_states", json!({"seed": seed, "node": leaver, "states_seen": seen, "after_ms": polled.elapsed().as_millis()}));
    r.enrolled.retain(|&i| i != leaver);
    r.worker.remove(&leaver);
    let n = r.enrolled.len() as u64;
    r.observe(&format!("10 leave of node {leaver} ({leaver_role})"), n).await;

    out("background_writes_during_reads", json!({"seed": seed, "kinds": r.wrote}));
    r.c.shutdown_all().await;
    (r.failures, r.checks, r.reads, r.max_wait_ms)
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cluster_status_equals_committed_state_for_every_seed() {
    let mut failures = Vec::new();
    let mut checks = 0;
    for seed in seeds() {
        let started = Instant::now();
        let (f, c, reads, wait) = run_seed(seed).await;
        out(
            "seed_done",
            json!({"seed": seed, "failures": f.len(), "checks": c, "reads": reads,
                "longest_settle_ms": wait, "seconds": started.elapsed().as_secs()}),
        );
        failures.extend(f);
        checks += c;
    }
    out("total", json!({"checks": checks, "failures": failures.len()}));
    assert!(failures.is_empty(), "{} of {checks} checks failed:\n{}", failures.len(), failures.join("\n"));
}
