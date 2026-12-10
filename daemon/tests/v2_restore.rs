//! Backup and restore, through the public `/v2` API and the local endpoints, on in-process
//! clusters (DECISIONS 19: test ids 132-137; 18: helpers in `support/v2_restore.rs`).
//!
//! One test function per behaviour; each says which rubric records it covers. The records of
//! the launch-blocker list (BETA-BLOCKERS.md "1.1.0 public beta") are marked [B]:
//!
//! - REC-028 [B]  joiners of a restored cluster stay up; old remnants are fenced
//! - COR-124 [B]  a backup taken under write load is one consistent state
//! - EDGE-030 [B] restore onto existing state is refused
//! - EDGE-031 [B] a damaged backup is refused whole
//! - REC-026, REC-027, REC-301, SEC-041, SEC-048 and DECISIONS 22, 27, 28.
//!
//! Most tests restore the same rich "zoo" backup (see the helper module); what the backup
//! holds is compared with what the live source said and with the backup file itself.

#[path = "support/v2_restore.rs"]
mod rh;
mod support;

use nabedra_container_apps::Lifecycle;
use nabedra_container_apps::auth::JoinToken;
use nabedra_container_apps::cluster::keys;
use nabedra_container_apps::swim::Liveness;
use nabedra_container_apps::types::{event_type, now_ms};
use rh::*;
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};
use std::path::Path;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Instant;
use support::backup_file as bf;
use support::cluster::{Cluster, LONG, NodeOpts};
use support::v2::*;

// ───────────────────────────── helpers of this file ─────────────────────────────

fn refused(status: u16) -> bool {
    status == 401 || status == 403
}

fn by_key(items: &[Value], key: &str) -> BTreeMap<String, Value> {
    items
        .iter()
        .map(|v| (v[key].as_str().unwrap_or("?").to_string(), v.clone()))
        .collect()
}

/// Whether node `i` still runs (its daemon asked for no stop, restart or enrolment).
async fn lifecycle(c: &mut Cluster, i: usize) -> Lifecycle {
    let node = c.nodes[i].node.as_mut().expect("node is up");
    match tokio::time::timeout(ms(5), node.wait_lifecycle()).await {
        Ok(l) => l,
        Err(_) => Lifecycle::Running,
    }
}

/// Edits a SQLite file in place (a read-write open, unlike `support::db`).
fn edit(path: &Path, sql: &str) {
    let c =
        rusqlite::Connection::open(path).unwrap_or_else(|e| panic!("open {}: {e}", path.display()));
    c.execute_batch(&format!("PRAGMA journal_mode = DELETE; {sql}"))
        .unwrap_or_else(|e| panic!("{sql} on {}: {e}", path.display()));
}

/// What a refused start or init must not change: the file names under the data directory and
/// the logical contents of its databases.
#[derive(PartialEq, Debug)]
struct Snap {
    names: BTreeSet<String>,
    /// The identity rows of `local.db` (the daemon's own event rows may move).
    identity: Vec<Vec<String>>,
    state: Option<BTreeMap<String, Vec<String>>>,
}

fn snap(c: &Cluster, i: usize) -> Snap {
    let cfg = &c.nodes[i].cfg;
    Snap {
        names: names(&cfg.data_dir),
        identity: rows(
            &cfg.local_db(),
            "SELECT key, hex(value) FROM identity ORDER BY key",
        ),
        state: cfg.state_db().exists().then(|| contents(&cfg.state_db())),
    }
}

/// `Node::start` on node `i`'s data directory, without the harness's panic: the refusal text,
/// or `Ok` (the node is stopped again).
async fn try_start(c: &Cluster, i: usize) -> Result<(), String> {
    let n = &c.nodes[i];
    match nabedra_container_apps::Node::start(
        n.cfg.clone(),
        n.rt.clone(),
        n.net.clone(),
        n.proxy.clone(),
    )
    .await
    {
        Ok(node) => {
            node.shutdown().await;
            Ok(())
        }
        Err(e) => Err(e.to_string()),
    }
}

/// The messages of 1.0.0 refusals (DECISIONS 22): what was found, what is read, no migration.
fn assert_format_refusal(what: &str, msg: &str, found: u32) {
    assert!(
        msg.contains(&format!("state format {found}")),
        "{what}: the message does not name the format found ({found}): {msg}"
    );
    assert!(
        msg.contains("state format 2"),
        "{what}: the message does not name the format expected (2): {msg}"
    );
    assert!(
        msg.contains("does not migrate 1.0.0 state"),
        "{what}: the message does not say that 1.1.0 does not migrate 1.0.0 state: {msg}"
    );
}

/// The comparable reads of a controller (what every controller must answer alike).
async fn reads(api: &V2, skip: &[&str]) -> Value {
    let mut apps: Vec<Value> = api.list_apps().await;
    apps.retain(|a| !skip.contains(&a["id"].as_str().unwrap_or("")));
    let history: Vec<Value> = list_soft(api, "/v2/apps/web/history").await;
    json!({
        "apps": apps,
        "web_history": history,
        "secrets": list_soft(api, "/v2/secrets").await,
        "crons": list_soft(api, "/v2/crons").await,
        "registries": list_soft(api, "/v2/registries").await,
        "prices": api.get("/v2/prices").await.json,
    })
}

async fn same_reads(r: &Restored, nodes: &[usize], skip: &[&str]) {
    let want = reads(&r.api(nodes[0]), skip).await;
    for n in &nodes[1..] {
        let api = r.api(*n);
        let got = try_until(secs(30), || async {
            (reads(&api, skip).await == want).then_some(())
        })
        .await;
        assert!(
            got.is_some(),
            "controller {n} does not answer the same reads as controller {}: {}",
            nodes[0],
            reads(&api, skip).await
        );
    }
}

// ═════════════════════════════ joiners of a restored cluster ═════════════════════════════

/// REC-028 [B] (the crash this fix is for: joiners of a restored cluster crash-looped with
/// "worker receipts are inactive"), REC-027 (the restored cluster runs workloads on the new
/// machines).
///
/// Restore the zoo on one machine, join a second and a third controller and a worker. All four
/// reach `active` and stay so for 60 s with their daemons running; pods run on the new
/// machines; every controller answers the same reads; a leader change works; and the monitor
/// is shown to see a loss (negative control: a worker's daemon is stopped and its machine
/// leaves `active`).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn joiners_of_a_restored_cluster_stay_up() {
    let z = zoo().await;
    let _p = permit().await;
    let mut r = restore(z, 133, 4).await;
    let key = r.key.clone();
    r.c.join(1).await;
    r.c.join(2).await;
    r.c.wait_voters(3).await;
    r.c.join_as(3, "join").await;
    let ids: Vec<String> = (0..4).map(|i| mid(&r.c, i)).collect();
    let api0 = client(&r.c, 0, &key);
    for id in &ids {
        wait_status(&api0, id, "active", secs(60)).await;
    }

    // Pods run on the new machines: eight small pods spread over four machines.
    let d = api0.deploy(tiny("spread").scale(8)).await.ok();
    api0.wait_ready(d["id"].as_str().unwrap(), secs(120)).await;
    let on: BTreeSet<String> = api0
        .pods("spread")
        .await
        .iter()
        .filter_map(|p| p["machine_id"].as_str().map(str::to_string))
        .collect();
    assert!(
        on.iter().any(|m| *m != ids[0]),
        "no pod of `spread` runs on a machine that joined the restored cluster: {on:?}"
    );
    let running_on_joiners: usize = (1..4).map(|i| r.c.world.running_on(i).len()).sum();
    assert!(
        running_on_joiners > 0,
        "the joiners' runtimes run no container at all"
    );

    // Every controller answers the same reads, and the same as the backup said.
    same_reads(&r, &[0, 1, 2], &["spread"]).await;
    let got = by_key(&api0.list_apps().await, "id");
    for a in &z.e.apps {
        assert_eq!(
            got.get(a["id"].as_str().unwrap()),
            Some(a),
            "app {} differs from the backup",
            a["id"]
        );
    }

    // The joiners stay up for 60 s: active, daemons running, initialised.
    let start = Instant::now();
    let mut problems: Vec<String> = Vec::new();
    while start.elapsed() < secs(60) {
        let st = machine_statuses(&api0).await;
        for (i, id) in ids.iter().enumerate() {
            let s = st.get(id).map(String::as_str);
            if s != Some("active") {
                problems.push(format!(
                    "t+{:?}: machine {i} ({id}) is {s:?}",
                    start.elapsed()
                ));
            }
            let l = lifecycle(&mut r.c, i).await;
            if l != Lifecycle::Running {
                problems.push(format!(
                    "t+{:?}: node {i} daemon asked for {l:?}",
                    start.elapsed()
                ));
            }
            let local = V2::node_local(&r.c, i).get("/v2/local/status").await;
            if local.json["initialised"] != true {
                problems.push(format!(
                    "t+{:?}: node {i} is not initialised: {}",
                    start.elapsed(),
                    local.summary()
                ));
            }
        }
        tokio::time::sleep(secs(1)).await;
    }
    assert!(
        problems.is_empty(),
        "the joiners did not stay up: {problems:#?}"
    );

    // A later leader change works: stop the leader, a new one is elected, a write commits and
    // the third controller reads it; the old leader comes back as `active`.
    let lead = leader(&r.c, &api0).await;
    let old_leader_id = ids[lead].clone();
    r.c.kill(lead).await;
    let other = (0..3).find(|i| *i != lead).unwrap();
    let api_o = client(&r.c, other, &key);
    let new_lead = try_until(secs(60), || async {
        let s = api_o.cluster_status().await;
        let id = s.json["leader_id"].as_str()?.to_string();
        (s.status == 200 && id != old_leader_id)
            .then(|| (0..3).find(|i| *i != lead && ids[*i] == id))
            .flatten()
    })
    .await
    .expect("a new leader is elected after the old one stopped");
    let api_l = client(&r.c, new_lead, &key);
    let d = api_l.deploy(tiny("after-failover").scale(1)).await.ok();
    api_l.wait_ready(d["id"].as_str().unwrap(), secs(90)).await;
    let third = (0..3).find(|i| *i != lead && *i != new_lead).unwrap();
    let api_t = client(&r.c, third, &key);
    try_until(secs(30), || async {
        (api_t.get_app("after-failover").await.status == 200).then_some(())
    })
    .await
    .expect("the third controller reads the write made through the new leader");
    r.c.restart(lead).await;
    wait_status(&api_o, &old_leader_id, "active", secs(90)).await;
    same_reads(&r, &[0, 1, 2], &["spread", "after-failover"]).await;

    // Negative control: the monitor above does see a loss.
    let worker = ids[3].clone();
    r.c.kill(3).await;
    let seen = try_until(secs(60), || async {
        (machine_status(&api_o, &worker).await.as_deref() != Some("active")).then_some(())
    })
    .await;
    assert!(
        seen.is_some(),
        "negative control: a stopped worker still shows `active`, the 60 s monitor proves nothing"
    );
    r.c.shutdown_all().await;
}

// ═════════════════════════════ what a restore keeps ═════════════════════════════

/// REC-026 (the control state of the source, but for the credentials), REC-301 (usage rows),
/// DECISIONS 27 keeps everything but credentials and machines.
///
/// Kept: app, cron and handler declarations, revisions and history, deployments, secrets (a pod
/// started after the restore gets the secret's current version), registry logins, cluster
/// config, the price sheet, usage rows, the event log and its cursor, run and delivery history
/// and volume records (no `volume.create` for a disk that exists).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn restore_keeps_declarations_history_secrets_and_records() {
    let z = zoo().await;
    let e = &z.e;
    let _p = permit().await;
    let r = restore(z, 134, 1).await;
    let api = r.api(0);

    assert_eq!(
        r.init.cluster_id.to_string(),
        e.cluster_id,
        "a restore keeps the cluster id"
    );
    assert!(
        api.revision().await >= e.revision,
        "the restored revision is older than the backup's ({})",
        e.revision
    );

    // Declarations (apps with their handlers), history, crons.
    let apps = api.list_apps().await;
    assert_eq!(
        by_key(&apps, "id"),
        by_key(&e.apps, "id"),
        "the app declarations (handlers included) differ from the source's"
    );
    for (id, want) in &e.histories {
        let got = api
            .list_all(&format!("/v2/apps/{}/history", enc(id)), &[])
            .await;
        assert_eq!(&got, want, "the revision history of app {id} differs");
    }
    assert!(
        e.histories["web"].len() >= 3,
        "fixture: `web` should have three revisions"
    );
    assert_eq!(
        by_key(&list_soft(&api, "/v2/crons").await, "cron_id"),
        by_key(&e.crons, "cron_id"),
        "the cron declarations differ"
    );

    // Deployments.
    let mut missing = Vec::new();
    for (id, rev) in &e.deployments {
        let d = api.deployment_status(id).await;
        if d.status != 200 {
            missing.push(format!("{id} (revision {rev}): {}", d.summary()));
        }
    }
    assert!(
        missing.is_empty(),
        "deployments lost in the restore: {missing:#?}"
    );

    // Secrets, with versions; registry logins; price sheet; cluster config.
    assert_eq!(
        list_soft(&api, "/v2/secrets").await,
        e.secrets,
        "the secrets (names, versions) differ"
    );
    assert_eq!(
        list_soft(&api, "/v2/registries").await,
        e.registries,
        "the registry logins differ"
    );
    assert_eq!(
        api.get("/v2/prices").await.json,
        e.prices,
        "the price sheet differs"
    );
    let costs = api
        .post(
            "/v2/usage:costs",
            json!({"start": usage_range().0, "end": usage_range().1,
                   "group_by": ["app_id"], "labels": {}, "daily": false, "prices": null}),
        )
        .await;
    assert_eq!(
        costs.status,
        200,
        "costs need the kept sheet: {}",
        costs.summary()
    );
    assert_eq!(
        rows(
            &r.state_db(0),
            "SELECT key, value FROM cluster_config ORDER BY key"
        ),
        e.config_rows,
        "the cluster config differs"
    );

    // A pod started after the restore gets the secret's CURRENT version (v2), and the one
    // after a rotation gets v3; a registry login still authenticates a pull.
    let d = api
        .deploy(tiny("probe").env_secret("DB_PASSWORD", SECRET).scale(1))
        .await
        .ok();
    api.wait_ready(d["id"].as_str().unwrap(), secs(90)).await;
    let env = r.c.world.running_of("probe/");
    assert_eq!(
        env.first()
            .and_then(|c| c.spec.env.get("DB_PASSWORD"))
            .map(String::as_str),
        Some(SECRET_V2),
        "a pod started after the restore does not get the secret's current value"
    );
    let rotated = api
        .post(
            &format!("/v2/secrets/{SECRET}:rotate"),
            json!({"value": "rotated-after-restore-0b6d"}),
        )
        .await
        .ok();
    assert_eq!(
        rotated["version"],
        json!(
            e.secret_rows
                .iter()
                .find(|r| r[0] == SECRET)
                .map(|r| r[1].parse::<u64>().unwrap() + 1)
        )
    );
    let d = api
        .deploy(tiny("probe3").env_secret("DB_PASSWORD", SECRET).scale(1))
        .await
        .ok();
    api.wait_ready(d["id"].as_str().unwrap(), secs(90)).await;
    assert_eq!(
        r.c.world
            .running_of("probe3/")
            .first()
            .and_then(|c| c.spec.env.get("DB_PASSWORD"))
            .map(String::as_str),
        Some("rotated-after-restore-0b6d"),
        "a pod started after a rotation does not get the new value"
    );
    let d = api
        .deploy(tiny("priv2").image(&format!("{HOST}/team/priv:2")).scale(1))
        .await
        .ok();
    api.wait_ready(d["id"].as_str().unwrap(), secs(90)).await;
    let uses = r.c.world.registry_uses_of("priv:2");
    assert!(
        uses.iter().any(|u| u.accepted && u.auth.is_some()),
        "the restored registry login did not authenticate a pull: {uses:?}"
    );

    // Usage rows: at least what the source had (REC-301).
    assert!(
        !e.usage.is_empty(),
        "fixture: the zoo recorded no usage rows"
    );
    let got = pod_ms_by_app(&usage_rows(&api).await);
    for (app, ms_) in &e.usage {
        assert!(
            got.get(app).copied().unwrap_or(-1) >= *ms_,
            "usage of app {app} fell from {ms_} ms to {:?}",
            got.get(app)
        );
    }

    // The event log and its cursor: every event of the backup, then newer ids only.
    let events = api.events_after(0, &[]).await;
    let last = e
        .events
        .last()
        .map(|x| x.0)
        .expect("the backup holds events");
    let got: Vec<(u64, String)> = events
        .iter()
        .filter_map(|ev| Some((ev["id"].as_u64()?, ev["type"].as_str()?.to_string())))
        .filter(|(id, _)| *id <= last)
        .collect();
    // The events API never serves the event types v2.md section 12 removed, although the backup
    // still holds the rows the 1.0.0 engine paths wrote.
    let want: Vec<(u64, String)> = e
        .events
        .iter()
        .filter(|(_, t)| !event_type::LEGACY.contains(&t.as_str()))
        .cloned()
        .collect();
    assert_eq!(
        got, want,
        "the events of the backup differ after the restore"
    );
    let ids: Vec<u64> = events.iter().filter_map(|ev| ev["id"].as_u64()).collect();
    assert!(
        ids.windows(2).all(|w| w[0] < w[1]),
        "event ids are not strictly increasing after the restore: {ids:?}"
    );

    // Run and delivery history.
    for run in &e.runs {
        let (id, state) = (&run[0], &run[2]);
        if state == "succeeded" || state == "failed" || state == "cancelled" {
            let got = api.get(&format!("/v2/runs/{}", enc(id))).await;
            assert_eq!(got.status, 200, "run {id} lost: {}", got.summary());
            assert_eq!(got.json["state"], json!(state), "run {id} changed state");
        }
    }
    for d in e.deliveries.iter().filter(|d| d[3] == "delivered") {
        let list = list_soft(&api, &format!("/v2/apps/{}/deliveries", enc(&d[1]))).await;
        assert!(
            list.iter()
                .any(|x| x["id"] == json!(d[0]) && x["state"] == "delivered"),
            "delivery {} of app {} is lost or changed: {list:?}",
            d[0],
            d[1]
        );
    }

    // Volume records: kept, and nothing is created for a disk that exists.
    let vol = e
        .volume
        .as_ref()
        .expect("fixture: the zoo provisioned no external volume");
    assert_eq!(
        rows(
            &r.state_db(0),
            "SELECT volume_id, app, name, external_id, retained, state FROM volume_v2 ORDER BY volume_id"
        )
        .iter()
        .map(|v| v[..4].to_vec())
        .collect::<Vec<_>>(),
        e.volumes.iter().map(|v| v[..4].to_vec()).collect::<Vec<_>>(),
        "the volume records differ"
    );
    let listed = list_soft(&api, "/v2/volumes").await;
    assert!(
        listed.iter().any(|v| v["app_id"] == "ledger"),
        "the volume is not listed after the restore: {listed:?}"
    );
    tokio::time::sleep(secs(10)).await;
    let created: Vec<Value> = api
        .events_after(last, &["volume.create", "volume.delete"])
        .await
        .into_iter()
        .filter(|ev| {
            ev["data"]["volume_id"] == json!(vol.volume_id) || ev["data"]["app_id"] == "ledger"
        })
        .collect();
    assert!(
        created.is_empty(),
        "a volume request was made for a disk that exists ({}): {created:?}",
        vol.external_id
    );
}

// ═════════════════════════════ what a restore resets ═════════════════════════════

/// Decision 27 and SEC-048 (a restore cannot reactivate retired trust), REC-026 reworded:
/// every key and token issued before the backup is refused (admin, read, infrastructure, join
/// tokens, a per-run key, a revoked key) and the restore returns a new admin key that works.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn restore_refuses_every_old_credential() {
    let z = zoo().await;
    let e = &z.e;
    let _p = permit().await;
    let mut r = restore(z, 135, 4).await;
    let api = r.api(0);

    // The new admin key works; the anonymous call is refused (control).
    assert_ne!(r.key, e.admin_key, "the restore returned the old admin key");
    assert_eq!(
        api.cluster_status().await.status,
        200,
        "the new admin key does not work"
    );
    let anon = api.with_bearer(None).cluster_status().await.status;
    assert!(refused(anon), "an anonymous call was not refused: {anon}");

    let mut old: Vec<(&str, String)> = vec![
        ("the old admin key", e.admin_key.clone()),
        ("an old read key", e.read_key.clone()),
        ("an old infrastructure key", e.infra_key.clone()),
        ("a key revoked before the backup", e.revoked_key.clone()),
    ];
    if let Some(k) = &e.held_key {
        old.push(("an old per-run handler key", k.clone()));
    }
    let mut accepted = Vec::new();
    for (what, k) in &old {
        let c = api.with_bearer(Some(k.as_str()));
        for path in ["/v2/cluster/status", "/v2/apps", "/v2/info"] {
            let s = c.get(path).await.status;
            if !refused(s) {
                accepted.push(format!("{what} on GET {path} -> {s}"));
            }
        }
        let w = c.put("/v2/apps/sneak", tiny("sneak").build()).await.status;
        if !refused(w) {
            accepted.push(format!("{what} on PUT /v2/apps/sneak -> {w}"));
        }
    }
    assert!(
        accepted.is_empty(),
        "credentials issued before the backup still work: {accepted:#?}"
    );
    assert_eq!(
        api.get_app("sneak").await.status,
        404,
        "an old key wrote an app"
    );

    // Tokens: none of the old ones is listed.
    let listed: BTreeSet<String> = list_soft(&api, "/v2/tokens")
        .await
        .iter()
        .filter_map(|t| t["id"].as_str().map(str::to_string))
        .collect();
    let survivors: Vec<&String> = e
        .old_token_ids
        .iter()
        .filter(|t| listed.contains(*t))
        .collect();
    assert!(
        survivors.is_empty(),
        "tokens of the old cluster are still listed: {survivors:?}"
    );

    // Join tokens of the old cluster enrol nothing; a new one does (control).
    for (idx, what, token) in [
        (1usize, "an old join-as-worker token", e.worker_join.clone()),
        (
            2,
            "an old join-as-controller token",
            e.controller_join.clone(),
        ),
    ] {
        // The old token names the old cluster's machines; point it at the restored one, so the
        // answer is the cluster's and not a dial to peers that are gone.
        let t = JoinToken::decode(&token).expect("the old join token decodes");
        let token = JoinToken {
            bearer: t.bearer,
            ca_fingerprint: r.init.ca_fingerprint.clone(),
            peers: vec![r.c.nodes[0].advertise()],
        }
        .encode();
        let out = tokio::time::timeout(secs(40), r.c.try_join(idx, 0, &token)).await;
        match out {
            Ok(Err(_)) => {}
            Ok(Ok(id)) => panic!("{what} enrolled node {idx} as machine {id}"),
            Err(_) => panic!("{what}: the join neither succeeded nor failed within 40 s"),
        }
        assert!(
            r.c.nodes[idx].machine.is_none(),
            "{what}: node {idx} holds an identity"
        );
    }
    let fresh = api
        .create_token("join-as-worker", Some(600_000), Some(1))
        .await;
    let id =
        r.c.try_join(3, 0, &fresh.value)
            .await
            .expect("a new join token enrols a machine");
    r.c.restart(3).await;
    wait_status(&api, &id.to_string(), "active", secs(60)).await;
}

/// Decisions 27 and 40 and REC-027 (reworded): the machines of the old cluster are retired by
/// the restore. None is listed as a machine of the restored cluster, whatever it held (v2.md
/// 11.14: "none is listed by `GET /v2/machines`"), also the one that holds the data of a
/// persistent slot (the external volume of `ledger`): that slot stays pending instead (see
/// `a_retired_machine_that_holds_a_slot_is_not_listed`). The restored machine and a machine enrolled
/// afterwards are `active` (control).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn restore_lists_no_machine_of_the_old_cluster() {
    let z = zoo().await;
    let e = &z.e;
    let _p = permit().await;
    let mut r = restore(z, 135, 2).await;
    let api = r.api(0);
    let fresh = api
        .create_token("join-as-worker", Some(600_000), Some(1))
        .await;
    let id =
        r.c.try_join(1, 0, &fresh.value)
            .await
            .expect("a new join token enrols a machine");
    r.c.restart(1).await;
    wait_status(&api, &id.to_string(), "active", secs(60)).await;
    let st = machine_statuses(&api).await;
    assert_eq!(
        st.get(&r.init.machine.to_string()).map(String::as_str),
        Some("active"),
        "control: the restored machine is not active: {st:?}"
    );

    // The machine that held the persistent disk of `ledger` is one of the old machines: it is
    // not listed either (decision 40).
    let holder = e.ledger_machine.clone();
    let ok = try_until(secs(60), || async {
        let st = machine_statuses(&api).await;
        e.old_machines
            .iter()
            .all(|m| !st.contains_key(m))
            .then_some(())
    })
    .await;
    let held = rows(
        &r.state_db(0),
        "SELECT machine, instance, state FROM allocation ORDER BY machine, instance",
    );
    assert!(
        ok.is_some(),
        "machines of the old cluster are still listed: {:?}; the machine that held the \
         persistent volume was {holder:?}; allocations still recorded: {held:?}",
        machine_statuses(&api).await
    );
    // Not listed also means not readable by id: `GET /v2/machines/{id}` is `404`.
    for m in &e.old_machines {
        let got = api.get(&format!("/v2/machines/{}", enc(m))).await;
        assert_eq!(
            got.status,
            404,
            "old machine {m} (holder of the persistent volume: {}) is readable after the \
             restore: {}",
            holder.as_deref() == Some(m.as_str()),
            got.summary()
        );
    }
}

/// Decision 27 (the restore starts clean) and the machine-bound state of the backup: an
/// idempotency receipt does not replay an answer from before the backup, an open shortage is
/// closed, a cron does not replay occurrences missed between backup and restore, a paused cron
/// stays paused.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn restore_drops_receipts_and_shortages_and_does_not_replay_crons() {
    let z = zoo().await;
    let e = &z.e;
    // Occurrences must have been missed between the backup and the restore.
    let wait = e.t_backup_ms + 130_000 - now_ms();
    if wait > 0 {
        tokio::time::sleep(ms(wait as u64)).await;
    }
    let _p = permit().await;
    let r = restore(z, 136, 1).await;
    let api = r.api(0);
    let st = r.state_db(0);

    // Idempotency: the backup held receipts, the restored cluster holds none from before.
    assert!(
        e.idempotency_rows > 0,
        "fixture: the backup holds no idempotency receipt"
    );
    assert_eq!(
        count(
            &st,
            &format!(
                "SELECT COUNT(*) FROM idempotency WHERE created_at < {}",
                r.t_start
            )
        ),
        0,
        "idempotency receipts from before the backup survived the restore"
    );
    // The same key with another body commits (a replayed receipt would answer the old call).
    let again = api
        .call("PUT", "/v2/apps/idem")
        .json(tiny("idem").scale(2).build())
        .key(&e.idem_key)
        .send()
        .await;
    assert_eq!(
        again.status,
        200,
        "the old idempotency key is still bound: {}",
        again.summary()
    );
    assert_eq!(
        api.get_app("idem").await.json["scale"],
        json!(2),
        "the write under the old key did not apply"
    );

    // Shortages open at the backup are closed.
    assert!(
        !e.open_shortages.is_empty(),
        "fixture: no open shortage at the backup"
    );
    assert_eq!(
        count(
            &st,
            &format!(
                "SELECT COUNT(*) FROM shortage WHERE closed_at IS NULL AND id IN {}",
                in_list(&e.open_shortages)
            )
        ),
        0,
        "shortages open at the backup are still open"
    );

    // Crons: no replay, paused stays paused.
    assert!(
        e.runs.iter().any(|run| run[1] == "ticker"),
        "fixture: the interval cron never ran before the backup"
    );
    let state = rows(&st, "SELECT cron, paused, cursor FROM cron_state");
    let paused = state.iter().find(|s| s[0].ends_with("paused-cron"));
    assert_eq!(
        paused.map(|s| s[1].as_str()),
        Some("1"),
        "the paused cron is not paused after the restore: {state:?}"
    );
    for cron in ["ticker", "nightly"] {
        let row = state.iter().find(|s| s[0].ends_with(cron));
        let cursor: i64 = row.map(|s| s[2].parse().unwrap()).unwrap_or(0);
        assert!(
            cursor >= r.t_start - 2_000,
            "the cursor of cron {cron} is behind the restore ({cursor} < {}): occurrences between backup and restore would replay",
            r.t_start
        );
    }
    tokio::time::sleep(secs(25)).await;
    let fresh = count(
        &st,
        &format!(
            "SELECT COUNT(*) FROM cron_run WHERE cron_id = 'ticker' AND created_at >= {}",
            r.t_start
        ),
    );
    assert!(
        fresh <= 1,
        "the interval cron ran {fresh} times right after the restore: missed occurrences were replayed"
    );
    assert_eq!(
        count(
            &st,
            &format!(
                "SELECT COUNT(*) FROM cron_run WHERE cron_id = 'paused-cron' AND created_at >= {}",
                r.t_start
            )
        ),
        0,
        "the paused cron ran after the restore"
    );
}

/// Decision 27: a drain that was running at the backup does not survive as live state.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn restore_does_not_keep_a_running_drain() {
    let z = zoo().await;
    let e = &z.e;
    let _p = permit().await;
    let r = restore(z, 137, 1).await;
    let api = r.api(0);
    assert!(
        !e.running_drains.is_empty(),
        "fixture: no drain was running at the backup (the volume's detach should hold it open)"
    );
    tokio::time::sleep(secs(5)).await;
    assert_eq!(
        count(
            &r.state_db(0),
            &format!(
                "SELECT COUNT(*) FROM drain_episode WHERE state = 'running' AND machine IN {}",
                in_list(&e.running_drains)
            )
        ),
        0,
        "a drain running at the backup is still running"
    );
    for m in &e.running_drains {
        let d = api.get(&format!("/v2/machines/{}/drain", enc(m))).await;
        assert!(
            d.status == 404 || d.json["state"] != "running",
            "the drain of {m} is reported running: {}",
            d.summary()
        );
        let s = machine_status(&api, m).await;
        assert!(
            !matches!(s.as_deref(), Some("draining" | "active")),
            "the drained machine {m} is listed as {s:?}"
        );
    }
}

/// Decision 27: an idle period of the backup does not survive as live state, and a machine that
/// no longer exists is not announced idle.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn restore_does_not_keep_idle_periods() {
    let z = zoo().await;
    let e = &z.e;
    let _p = permit().await;
    let r = restore(z, 133, 1).await;
    let api = r.api(0);
    assert!(
        !e.idle_machines.is_empty(),
        "fixture: no machine was idle at the backup"
    );
    let last = e.events.last().map(|x| x.0).unwrap_or(0);
    tokio::time::sleep(secs(15)).await;
    assert_eq!(
        count(
            &r.state_db(0),
            &format!(
                "SELECT COUNT(*) FROM machine_idle_episode WHERE machine IN {}",
                in_list(&e.idle_machines)
            )
        ),
        0,
        "an idle episode of the backup is still live"
    );
    let idle: Vec<Value> = api
        .events_after(last, &["machine.idle"])
        .await
        .into_iter()
        .filter(|ev| {
            e.idle_machines
                .contains(&ev["data"]["machine_id"].as_str().unwrap_or("").to_string())
        })
        .collect();
    assert!(
        idle.is_empty(),
        "a machine of the old cluster was announced idle after the restore: {idle:?}"
    );
}

/// Decision 28: a cron run attempt in flight at the backup ends `failed` with a message that
/// says it was lost in the restore; it is not retried (the cron has `retries: 2`) and no
/// container is started for it.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn restore_ends_an_in_flight_cron_run_as_failed() {
    let z = zoo().await;
    let e = &z.e;
    let _p = permit().await;
    let r = restore(z, 134, 1).await;
    let api = r.api(0);
    let run = e
        .held_run
        .clone()
        .expect("fixture: no cron run was in flight at the backup");
    let before = e
        .runs
        .iter()
        .find(|x| x[0] == run)
        .expect("the run is in the backup");
    assert_eq!(
        before[2], "running",
        "fixture: the run was not running in the backup"
    );
    let ended = try_until(secs(40), || async {
        let got = api.get(&format!("/v2/runs/{}", enc(&run))).await;
        (got.status == 200 && got.json["state"] != "running" && got.json["state"] != "pending")
            .then_some(got.json)
    })
    .await;
    let got =
        ended.unwrap_or_else(|| panic!("the in-flight run is still `running` after the restore"));
    assert_eq!(
        got["state"], "failed",
        "the in-flight run did not end failed: {got}"
    );
    let msg = got["message"].as_str().unwrap_or("").to_lowercase();
    assert!(
        msg.contains("lost in the restore"),
        "the run's message does not say it was lost in the restore: {got}"
    );
    tokio::time::sleep(secs(15)).await;
    let after = api.get(&format!("/v2/runs/{}", enc(&run))).await.json;
    assert_eq!(
        after["state"], "failed",
        "the run changed state again: {after}"
    );
    assert_eq!(
        after["attempt"], got["attempt"],
        "the run was retried: {after}"
    );
    assert!(
        !r.c.world
            .containers()
            .iter()
            .any(|c| c.spec.image.0.contains("cron-held")),
        "a container was started for the lost run"
    );
    let started: Vec<Value> = api
        .events_after(e.events.last().map(|x| x.0).unwrap_or(0), &["run.started"])
        .await
        .into_iter()
        .filter(|ev| ev["data"]["run_id"] == json!(run))
        .collect();
    assert!(
        started.is_empty(),
        "the lost run was started again: {started:?}"
    );
}

/// A handler event in flight at the backup is delivered again (at least once), and the
/// per-run key of the lost attempt is refused.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn restore_delivers_an_in_flight_handler_event_again() {
    let z = zoo().await;
    let e = &z.e;
    let _p = permit().await;
    let r = restore_with(z, 135, 1, |w| {
        // The new attempt ends at once.
        w.exit_after("fixture/hnd-held", 0, ms(150));
    })
    .await;
    let api = r.api(0);
    let event = e
        .held_event
        .expect("fixture: no handler event was in flight at the backup");
    assert!(
        e.deliveries
            .iter()
            .any(|d| d[1] == "hh" && d[2] == event.to_string() && d[3] == "pending"),
        "fixture: the backup holds no pending delivery of event {event}: {:?}",
        e.deliveries
    );
    let started = try_until(secs(60), || async {
        container_envs(&r.c.world, "fixture/hnd-held")
            .into_iter()
            .any(|(_, _, env)| {
                env.get("NCA_EVENT")
                    .and_then(|t| serde_json::from_str::<Value>(t).ok())
                    .and_then(|v| v["id"].as_u64())
                    == Some(event)
            })
            .then_some(())
    })
    .await;
    assert!(
        started.is_some(),
        "event {event} was not delivered again after the restore"
    );
    let done = try_until(secs(60), || async {
        list_soft(&api, "/v2/apps/hh/deliveries")
            .await
            .iter()
            .any(|d| d["event_id"] == json!(event) && d["state"] == "delivered")
            .then_some(())
    })
    .await;
    assert!(
        done.is_some(),
        "the delivery of event {event} never reached `delivered`: {:?}",
        list_soft(&api, "/v2/apps/hh/deliveries").await
    );
    if let Some(k) = &e.held_key {
        let s = api
            .with_bearer(Some(k.as_str()))
            .cluster_status()
            .await
            .status;
        assert!(
            refused(s),
            "the per-run key of the lost attempt still works: {s}"
        );
    }
}

// ═════════════════════════════ old remnants are fenced ═════════════════════════════

/// REC-028 [B] (second half): a daemon of the old cluster started again on its old data
/// directory is not listed, cannot vote, its pods are not counted and its requests are
/// refused, until it is wiped and enrolled again; the slot of a local volume is never started
/// elsewhere.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn restored_cluster_fences_the_remnants_of_the_old_one() {
    let _p = permit().await;
    let mut c = Cluster::new(136).await;
    c.tweak = Some(tweak);
    for _ in 0..4 {
        c.add_node(NodeOpts::default()).await;
    }
    scripts(&c.world);
    c.init(0).await;
    c.join(1).await;
    c.join(2).await;
    c.wait_voters(3).await;
    c.join_as(3, "join").await;
    let old_key = admin_credential(&c);
    let old_ids: Vec<String> = (0..4).map(|i| mid(&c, i)).collect();
    let api = client(&c, 0, &old_key);
    let d = api.deploy(tiny("web").scale(3)).await.ok();
    api.wait_ready(d["id"].as_str().unwrap(), secs(90)).await;
    let d = api
        .deploy(
            tiny("db")
                .scale(1)
                .volume("/data", "db", "persistent", Some(GIB)),
        )
        .await
        .ok();
    api.wait_ready(d["id"].as_str().unwrap(), secs(90)).await;
    let db_machine = api.pods("db").await[0]["machine_id"]
        .as_str()
        .unwrap()
        .to_string();
    let db_node = (0..4).find(|i| old_ids[*i] == db_machine).unwrap();
    assert!(
        !c.world.running_of("db/").is_empty(),
        "fixture: the db pod does not run"
    );

    // The machine that is restored on (a voter other than the volume's), the machine wiped
    // and joined later, and the remnants that simply start again.
    let host = (0..3).find(|i| *i != db_node).unwrap();
    let reborn = if db_node != 3 {
        3
    } else {
        (0..3).find(|i| *i != host && *i != db_node).unwrap()
    };
    let remnants: Vec<usize> = (0..4).filter(|i| *i != host && *i != reborn).collect();

    let lead = leader(&c, &api).await;
    let path = c.tmp.path().join("old.backup");
    V2::node_local(&c, lead)
        .post("/v2/local/backup", json!({ "path": path }))
        .await
        .ok();
    let authority = support::cluster::restore_authority(
        c.nodes[lead].cluster(),
        c.tmp.path().join("old-authority.json"),
    )
    .await;
    let backup = std::fs::read(&path).unwrap();
    let authority = std::fs::read(&authority.file).unwrap();
    for i in 0..4 {
        c.kill(i).await;
    }
    // The host of the restore is a fresh machine: wiped, and its old containers gone.
    c.world.power_off(host);
    let dir = c.nodes[host].cfg.data_dir.clone();
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    c.nodes[host].machine = None;
    let opts = restore_options(&c, host, &backup, &authority);
    let init = c.init_with(host, opts).await;
    let key = init.api_key.clone();
    let host_id = mid(&c, host);
    let host_api = client(&c, host, &key);
    for &i in &remnants {
        c.start(i).await;
    }

    // For a while: the remnants are never alive in the restored cluster, never listed as
    // machines of it, never voters, and none of their pods is counted.
    let start = Instant::now();
    let mut problems: Vec<String> = Vec::new();
    while start.elapsed() < secs(20) {
        let st = machine_statuses(&host_api).await;
        // The machine that stores the local volume is judged by its own test
        // (`a_retired_machine_that_holds_a_slot_is_left`): its status is a separate question.
        for m in old_ids
            .iter()
            .filter(|m| **m != old_ids[host] && **m != db_machine)
        {
            if matches!(
                st.get(m).map(String::as_str),
                Some("active" | "joining" | "suspect")
            ) {
                problems.push(format!(
                    "t+{:?}: old machine {m} is {:?}",
                    start.elapsed(),
                    st.get(m)
                ));
            }
        }
        let status = host_api.cluster_status().await.json;
        if status["voter_ids"] != json!([host_id]) || status["leader_id"] != json!(host_id) {
            problems.push(format!(
                "t+{:?}: voters/leader of the restored cluster: {status}",
                start.elapsed()
            ));
        }
        for &i in &remnants {
            let alive = c.nodes[host].cluster().swim.liveness(c.nodes[i].id());
            if alive == Some(Liveness::Alive) {
                problems.push(format!(
                    "t+{:?}: remnant {i} is alive in the restored cluster's membership",
                    start.elapsed()
                ));
            }
        }
        for p in host_api.pods("web").await {
            let m = p["machine_id"].as_str().unwrap_or("");
            if old_ids.iter().any(|o| o == m) && m != host_id {
                problems.push(format!(
                    "t+{:?}: a pod on old machine {m} is counted: {p}",
                    start.elapsed()
                ));
            }
        }
        let started: Vec<String> = c
            .world
            .running_on(host)
            .into_iter()
            .filter(|k| k.alloc().is_some_and(|a| a.starts_with("db/")))
            .map(|k| k.id)
            .collect();
        if !started.is_empty() {
            problems.push(format!(
                "t+{:?}: the db slot was started on the restored machine: {started:?}",
                start.elapsed()
            ));
        }
        tokio::time::sleep(secs(1)).await;
    }
    assert!(
        problems.is_empty(),
        "the old cluster's remnants are not fenced: {problems:#?}"
    );

    // Their requests are refused: a remnant's certificate is not accepted on the peer API of
    // the restored cluster, a freshly enrolled machine's is (control), the old admin key is not.
    wipe_and_start(&mut c, reborn).await;
    // A controller: the peer API of the cluster is for its controllers.
    let token = host_api
        .create_token("join-as-controller", Some(600_000), Some(1))
        .await;
    let new_id = c
        .try_join(reborn, host, &token.value)
        .await
        .expect("the wiped machine joins the restored cluster");
    c.restart(reborn).await;
    wait_status(&host_api, &new_id.to_string(), "active", secs(60)).await;
    let view = |id: &str| format!("/peer/v1/view?machine={id}&cursor=0&base=0&sections=0&reach=0");
    let peer = |i: usize| {
        let ident = &c.nodes[i].cluster().identity;
        support::Admin::tls_with_cert(
            c.nodes[host].advertise(),
            &ident.cert.cert_pem,
            &ident.cert.key_pem,
        )
    };
    let control = peer(reborn)
        .call("GET", &view(&new_id.to_string()), None, &[])
        .await;
    assert!(
        control.is_ok(),
        "control: a machine enrolled in the restored cluster is refused its peer API: {control:?}"
    );
    for &i in &remnants {
        let got = peer(i).call("GET", &view(&old_ids[i]), None, &[]).await;
        assert!(
            got.is_err(),
            "the peer API of the restored cluster answered remnant {i}: {got:?}"
        );
    }
    let s = host_api
        .with_bearer(Some(old_key.as_str()))
        .cluster_status()
        .await
        .status;
    assert!(
        refused(s),
        "the old admin key is accepted by the restored cluster: {s}"
    );

    // The two clusters do not see each other's writes.
    host_api.deploy(tiny("restored-only").scale(1)).await.ok();
    for &i in &remnants {
        let r = client(&c, i, &old_key)
            .deploy(tiny("remnant-only").scale(1))
            .await;
        let _ = r; // a remnant without quorum answers an error: nothing to assert on it
    }
    tokio::time::sleep(secs(10)).await;
    assert_eq!(
        host_api.get_app("remnant-only").await.status,
        404,
        "a write of the old cluster reached the restored one"
    );
    for &i in &remnants {
        let seen = client(&c, i, &old_key)
            .get_app("restored-only")
            .await
            .status;
        assert_ne!(
            seen, 200,
            "a write of the restored cluster reached remnant {i}"
        );
    }
    let voters = host_api.cluster_status().await.json["voter_ids"].clone();
    for &i in &remnants {
        assert!(
            !voters
                .as_array()
                .is_some_and(|v| v.contains(&json!(old_ids[i]))),
            "remnant {i} joined the voters of the restored cluster: {voters}"
        );
    }

    // The slot of the local volume was never started elsewhere (not on the restored machine,
    // not on the machine that joined).
    let started: Vec<String> = c
        .world
        .containers()
        .into_iter()
        .filter(|k| {
            (k.machine == host || k.machine == reborn)
                && k.live()
                && k.alloc().is_some_and(|a| a.starts_with("db/"))
        })
        .map(|k| k.id)
        .collect();
    assert!(
        started.is_empty(),
        "the db slot was started on a machine of the restored cluster: {started:?}"
    );
    c.shutdown_all().await;
}

/// REC-027 / decisions 27 and 40 (the machines of the old cluster are retired by the restore,
/// no old machine is listed, whatever it held): a retired machine that stores a local persistent
/// volume is not listed either, neither as `left` nor as `joining`, and `GET` of it is `404`;
/// what it held stays visible on the slot: the pod of `db` is not started anywhere (v2.md
/// 11.5 and 11.14: it stays pending, its message says the data was on a machine that is gone).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_retired_machine_that_holds_a_slot_is_not_listed() {
    let _p = permit().await;
    let mut c = Cluster::new(137).await;
    c.tweak = Some(tweak);
    for _ in 0..2 {
        c.add_node(NodeOpts::default()).await;
    }
    scripts(&c.world);
    c.init(0).await;
    c.join(1).await;
    let old_key = admin_credential(&c);
    let ids: Vec<String> = (0..2).map(|i| mid(&c, i)).collect();
    let api = client(&c, 0, &old_key);
    let d = api
        .deploy(
            tiny("db")
                .scale(1)
                .volume("/data", "db", "persistent", Some(GIB)),
        )
        .await
        .ok();
    api.wait_ready(d["id"].as_str().unwrap(), secs(90)).await;
    let db_machine = api.pods("db").await[0]["machine_id"]
        .as_str()
        .unwrap()
        .to_string();
    let db_node = (0..2).find(|i| ids[*i] == db_machine).unwrap();
    let host = 1 - db_node;

    // Node 0 is the only voter: it takes the backup, then both machines stop.
    let path = c.tmp.path().join("old.backup");
    V2::node_local(&c, 0)
        .post("/v2/local/backup", json!({ "path": path }))
        .await
        .ok();
    let authority = support::cluster::restore_authority(
        c.nodes[0].cluster(),
        c.tmp.path().join("old-authority.json"),
    )
    .await;
    let backup = std::fs::read(&path).unwrap();
    let authority = std::fs::read(&authority.file).unwrap();
    for i in 0..2 {
        c.kill(i).await;
    }
    c.world.power_off(host);
    let dir = c.nodes[host].cfg.data_dir.clone();
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    c.nodes[host].machine = None;
    let opts = restore_options(&c, host, &backup, &authority);
    let init = c.init_with(host, opts).await;
    let host_api = client(&c, host, &init.api_key);

    tokio::time::sleep(secs(10)).await;
    let st = machine_statuses(&host_api).await;
    assert!(
        !st.contains_key(&db_machine),
        "the retired machine {db_machine} that stores the local volume is listed as {:?}: {st:?}",
        st.get(&db_machine)
    );
    let got = host_api
        .get(&format!("/v2/machines/{}", enc(&db_machine)))
        .await;
    assert_eq!(
        got.status,
        404,
        "the retired machine {db_machine} is readable: {}",
        got.summary()
    );
    // What it held is visible on the slot: pending with a reason, never started elsewhere; and
    // the volume's status says (v2.md 11.5) that its data was on a machine that is gone.
    let pods = host_api.pods("db").await;
    assert!(!pods.is_empty(), "the pending slot is not listed at all");
    assert!(
        pods.iter().all(|p| p["machine_id"].is_null()
            && p["status"] == json!("pending")
            && p["message"].as_str().is_some_and(|m| !m.is_empty())),
        "the slot of the volume on the retired machine is not pending with a reason: {pods:?}"
    );
    let vs = host_api.get("/v2/apps/db/volumes/db/status").await;
    assert!(
        vs.items().iter().any(|v| v["state"] == json!("pending")
            && v["message"].as_str().is_some_and(
                |m| m.contains(&db_machine) && (m.contains("removed") || m.contains("gone"))
            )),
        "the volume status does not say its data was on the machine that is gone: {}",
        vs.summary()
    );
    let started: Vec<String> = c
        .world
        .containers()
        .into_iter()
        .filter(|k| k.live() && k.alloc().is_some_and(|a| a.starts_with("db/")))
        .filter(|k| k.machine == host)
        .map(|k| k.id)
        .collect();
    assert!(
        started.is_empty(),
        "the db slot was started on the restored machine: {started:?}"
    );
    c.shutdown_all().await;
}

// ═════════════════════════════ 1.0.0 state is refused ═════════════════════════════

/// Decision 22: a data directory without the format mark is refused at daemon start, whether
/// it is a controller's or a worker's; a later format is refused too; the messages name the
/// format found and the one expected and say that 1.1.0 does not migrate 1.0.0 state; a
/// refusal writes nothing. Positive control: the same directory with the mark starts.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_data_directory_without_the_format_mark_is_refused_at_start() {
    let _p = permit().await;
    let mut c = Cluster::new(137).await;
    c.tweak = Some(tweak);
    c.add_node(NodeOpts::default()).await;
    c.add_node(NodeOpts::default()).await;
    scripts(&c.world);
    c.init(0).await;
    c.join_as(1, "join").await;
    c.kill(0).await;
    c.kill(1).await;
    let (ctl_local, ctl_state, wrk_local) = (
        c.nodes[0].cfg.local_db(),
        c.nodes[0].cfg.state_db(),
        c.nodes[1].cfg.local_db(),
    );
    assert!(
        ctl_state.exists(),
        "fixture: the controller has no state.db"
    );
    let mark = |v: &str| {
        format!(
            "INSERT OR REPLACE INTO identity (key, value) VALUES ('{}', X'{}');",
            keys::DATA_FORMAT,
            hex::encode(v)
        )
    };

    // A controller's local.db without the mark: a 1.0.0 directory.
    edit(
        &ctl_local,
        &format!("DELETE FROM identity WHERE key = '{}';", keys::DATA_FORMAT),
    );
    let before = snap(&c, 0);
    let msg = try_start(&c, 0)
        .await
        .expect_err("a controller directory without the mark started");
    assert_format_refusal("controller without the mark", &msg, 1);
    assert_eq!(
        snap(&c, 0),
        before,
        "the refused start wrote to the controller's directory"
    );

    // A later format.
    edit(&ctl_local, &mark("3"));
    let before = snap(&c, 0);
    let msg = try_start(&c, 0)
        .await
        .expect_err("a directory of format 3 started");
    assert_format_refusal("controller of a later format", &msg, 3);
    assert_eq!(
        snap(&c, 0),
        before,
        "the refused start wrote to the directory of format 3"
    );

    // A controller's state.db without its mark, the local mark present.
    edit(&ctl_local, &mark("2"));
    edit(
        &ctl_state,
        "DELETE FROM state_meta WHERE key = 'state_format';",
    );
    let before = snap(&c, 0);
    let msg = try_start(&c, 0)
        .await
        .expect_err("a state.db without the mark opened");
    assert_format_refusal("state.db without the mark", &msg, 1);
    assert_eq!(snap(&c, 0), before, "the refused start wrote to state.db");
    edit(
        &ctl_state,
        "INSERT OR REPLACE INTO state_meta (key, value) VALUES ('state_format', 2);",
    );

    // A worker's local.db without the mark.
    edit(
        &wrk_local,
        &format!("DELETE FROM identity WHERE key = '{}';", keys::DATA_FORMAT),
    );
    let before = snap(&c, 1);
    let msg = try_start(&c, 1)
        .await
        .expect_err("a worker directory without the mark started");
    assert_format_refusal("worker without the mark", &msg, 1);
    assert_eq!(
        snap(&c, 1),
        before,
        "the refused start wrote to the worker's directory"
    );
    edit(&wrk_local, &mark("2"));

    // Control: with the marks the same directories start and serve.
    c.start(0).await;
    c.wait_serving(0).await;
    c.start(1).await;
    c.wait_serving(1).await;
    c.shutdown_all().await;
}

/// Decision 22, EDGE-031: `init --restore` of a backup that is not format 2 (an older backup,
/// 1.0.0: the database without a trailer; a later format: a trailer that names it, once with a
/// matching checksum and once without) is refused with the formats named, and writes nothing; a
/// good backup then restores on the same machine. The cases are built from the file layout of
/// v2.md 11.14 (`support/backup_file.rs`), not by editing the database, which the checksum would
/// refuse as damage. Negative control: the unedited backup is not refused (last step).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn restore_of_a_backup_that_is_not_format_2_is_refused_and_writes_nothing() {
    let _p = permit().await;
    let t = tiny_source(133).await;
    let mut c = Cluster::new(134).await;
    c.tweak = Some(tweak);
    c.add_node(NodeOpts::default()).await;
    scripts(&c.world);
    c.start(0).await;
    let base = snap(&c, 0);
    for (what, bytes, found) in [
        (
            "a 1.0.0 backup (the database without a trailer)",
            bf::strip(&t.backup),
            1,
        ),
        (
            "a backup of a later format (intact trailer)",
            bf::as_format(&t.backup, 3),
            3,
        ),
        (
            "a backup of a later format (its checksum no longer matches)",
            bf::with_format(&t.backup, 3),
            3,
        ),
    ] {
        let msg = try_restore(&c, 0, &bytes, &t.authority)
            .await
            .map(|_| ())
            .expect_err(&format!("{what} was restored"));
        assert_format_refusal(what, &msg, found);
        assert_eq!(
            snap(&c, 0),
            base,
            "{what}: the refused restore wrote to the data directory"
        );
        assert!(
            !c.nodes[0].cfg.state_db().exists(),
            "{what}: a state.db exists after the refusal"
        );
    }
    // Control: the unedited backup restores on the same machine.
    let ok = try_restore(&c, 0, &t.backup, &t.authority).await;
    let init = ok.unwrap_or_else(|e| panic!("the good backup was refused after the refusals: {e}"));
    assert_eq!(init.cluster_id.to_string(), t.cluster_id);
    c.shutdown_all().await;
}

// ═════════════════════════════ backup: damaged files, authority, load, scopes ═════════════════════════════

/// Tries every variant on node 0 (started, not enrolled): returns the labels of the ones that
/// were accepted and of the ones that left something behind or gave no reason. An accepted
/// variant wipes the node so the next attempt is not refused for another reason.
async fn try_all(
    c: &mut Cluster,
    authority: &[u8],
    variants: Vec<(String, Vec<u8>)>,
) -> (Vec<String>, Vec<String>) {
    let mut base = snap(c, 0);
    let (mut accepted, mut dirty) = (Vec::new(), Vec::new());
    for (label, bytes) in variants {
        match try_restore(c, 0, &bytes, authority).await {
            Ok(_) => {
                accepted.push(label);
                wipe_and_start(c, 0).await;
                base = snap(c, 0);
            }
            Err(msg) => {
                if msg.trim().is_empty() {
                    dirty.push(format!("{label}: refused without a reason"));
                }
                if msg.contains("already enrolled") {
                    dirty.push(format!("{label}: refused as already enrolled ({msg})"));
                }
                let now = snap(c, 0);
                if now != base || c.nodes[0].cfg.state_db().exists() {
                    dirty.push(format!("{label}: the refused restore left files behind"));
                }
            }
        }
    }
    (accepted, dirty)
}

/// EDGE-031 [B]: an empty file, a file of another type and a backup truncated at any of 20
/// seeded offsets are refused whole, with a reason, leaving nothing behind; then the good
/// backup restores on the same machine and lists the app.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn truncated_and_foreign_files_are_refused_whole() {
    let _p = permit().await;
    let t = tiny_source(135).await;
    let mut c = Cluster::new(136).await;
    c.tweak = Some(tweak);
    c.add_node(NodeOpts::default()).await;
    scripts(&c.world);
    c.start(0).await;
    let mut variants: Vec<(String, Vec<u8>)> = vec![
        ("an empty file".into(), Vec::new()),
        ("a PNG image".into(), {
            let mut png = b"\x89PNG\r\n\x1a\n".to_vec();
            png.extend(vec![0x5au8; 4096]);
            png
        }),
    ];
    for off in offsets(0x5eed_0031, t.backup.len()) {
        variants.push((
            format!("truncated at byte {off} of {}", t.backup.len()),
            t.backup[..off].to_vec(),
        ));
    }
    let (accepted, dirty) = try_all(&mut c, &t.authority, variants).await;
    assert!(
        accepted.is_empty(),
        "damaged backups were restored: {accepted:#?}"
    );
    assert!(dirty.is_empty(), "refusals that were not clean: {dirty:#?}");
    // Control: the intact backup restores.
    let init = try_restore(&c, 0, &t.backup, &t.authority)
        .await
        .unwrap_or_else(|e| panic!("the intact backup was refused after the refusals: {e}"));
    c.nodes[0].machine = Some(init.machine);
    c.restart(0).await;
    let api = client(&c, 0, &init.api_key);
    assert_eq!(
        api.get_app("tiny").await.status,
        200,
        "the restored cluster does not list the app"
    );
    c.shutdown_all().await;
}

/// EDGE-031 [B]: a backup with ANY byte changed is refused, at 20 seeded offsets (the 1.0.0
/// pass criterion: "a backup with any byte changed"). A copy-on-the-fly corruption of row
/// data keeps SQLite's own structure checks green, so this needs a content check of the file.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_backup_with_a_changed_byte_is_refused() {
    let _p = permit().await;
    let t = tiny_source(137).await;
    let mut c = Cluster::new(133).await;
    c.tweak = Some(tweak);
    c.add_node(NodeOpts::default()).await;
    scripts(&c.world);
    c.start(0).await;
    let mut variants: Vec<(String, Vec<u8>)> = Vec::new();
    for off in offsets(0xc0de_0031, t.backup.len()) {
        let mut b = t.backup.clone();
        b[off] ^= 0xff;
        variants.push((format!("byte {off} of {} changed", t.backup.len()), b));
    }
    let (accepted, dirty) = try_all(&mut c, &t.authority, variants).await;
    assert!(
        accepted.is_empty(),
        "backups with a changed byte were restored: {accepted:#?}"
    );
    assert!(dirty.is_empty(), "refusals that were not clean: {dirty:#?}");
    c.shutdown_all().await;
}

/// `n` distinct values of `lo..hi`, from a seed.
fn seeded_in(seed: u64, lo: usize, hi: usize, n: usize) -> Vec<usize> {
    let mut rng = Seeded(seed);
    let mut out = BTreeSet::new();
    while out.len() < n.min(hi - lo) {
        out.insert(lo + (rng.next() as usize) % (hi - lo));
    }
    out.into_iter().collect()
}

/// A file offered to `init --restore`, and the words of which a refusal must use at least one
/// (an empty list: no refusal is expected).
struct Variant {
    label: String,
    bytes: Vec<u8>,
    reasons: &'static [&'static str],
}

fn variant(label: impl Into<String>, bytes: Vec<u8>, reasons: &'static [&'static str]) -> Variant {
    Variant {
        label: label.into(),
        bytes,
        reasons,
    }
}

/// What one restore attempt did.
struct Attempt {
    label: String,
    /// `Ok`: the restore went through; `Err`: the refusal's message.
    outcome: Result<(), String>,
    /// What a refusal left behind under the data directory.
    left_behind: Vec<String>,
    reasons: &'static [&'static str],
}

/// Offers each variant to node 0 (started, not enrolled) in turn. An accepted one wipes the
/// node so the next attempt is not refused for another reason.
async fn attempt_each(c: &mut Cluster, authority: &[u8], variants: Vec<Variant>) -> Vec<Attempt> {
    let mut base = snap(c, 0);
    let mut out = Vec::new();
    for v in variants {
        let outcome = try_restore(c, 0, &v.bytes, authority).await.map(|_| ());
        let mut left_behind = Vec::new();
        if outcome.is_ok() {
            wipe_and_start(c, 0).await;
            base = snap(c, 0);
        } else {
            let now = snap(c, 0);
            left_behind.extend(now.names.difference(&base.names).cloned());
            if now.state.is_some() || c.nodes[0].cfg.state_db().exists() {
                left_behind.push("a state database".into());
            }
            if c.nodes[0].cfg.raft_db().exists() {
                left_behind.push("a replicated log".into());
            }
            if left_behind.is_empty() && now != base {
                left_behind.push("the contents of a database under the data directory".into());
            }
        }
        out.push(Attempt {
            label: v.label,
            outcome,
            left_behind,
            reasons: v.reasons,
        });
    }
    out
}

const WHOLLY_EMPTY: &[&str] = &["empty"];
const NOT_A_BACKUP: &[&str] = &["not an nca backup"];
const CUT_SHORT: &[&str] = &["cut short", "damaged", "missing", "not an nca backup"];
const NO_TRAILER: &[&str] = &["without the trailer", "state format 1", "1.0.0"];
const DAMAGED: &[&str] = &["damaged", "checksum", "cut short"];
const BYTES_ADDED: &[&str] = &["bytes follow", "added", "damaged"];
const OTHER_FORMAT: &[&str] = &["state format"];

/// EDGE-031 [B], in full (v2.md 11.14; DECISIONS 37): an empty file, files of other types, a
/// backup truncated at many offsets (the content and the trailer), a backup with one byte
/// changed at 30 seeded offsets of the content and at every one of the 64 trailer bytes, a
/// backup with one byte or a whole trailer appended, and trailers that name another format are
/// each refused with a message naming the reason; nothing is left under the data directory (no
/// state database, no log, no new file, no changed row); then the intact backup restores on the
/// same machine and lists the app.
///
/// Negative controls: (1) the intact backup is accepted by the same harness (it sees a restore
/// that goes through); (2) the same changed bytes with the trailer's checksum recomputed test
/// side are accepted for at least one offset, so the refusal of the changed bytes above comes
/// from the checksum of the whole content and not from another check the changed bytes would
/// trip anyway (and the harness would see a daemon that stopped verifying it).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge031_every_kind_of_damage_is_refused_with_a_reason_and_nothing_is_written() {
    let _p = permit().await;
    let t = tiny_source(133).await;
    let mut c = Cluster::new(135).await;
    c.tweak = Some(tweak);
    c.add_node(NodeOpts::default()).await;
    scripts(&c.world);
    c.start(0).await;
    let len = t.backup.len();
    let body = len - bf::TRAILER_LEN;
    assert!(
        body > 4096,
        "fixture: the backup is too small ({len} bytes)"
    );
    assert!(
        bf::trailer(&t.backup).starts_with(bf::MAGIC),
        "fixture: the backup does not end with the trailer of v2.md 11.14"
    );

    // Negative control (1): the harness sees an accepted file.
    let control = attempt_each(
        &mut c,
        &t.authority,
        vec![variant("the intact backup", t.backup.clone(), &[])],
    )
    .await;
    assert!(
        control[0].outcome.is_ok(),
        "negative control: the intact backup was refused ({:?}), the cases below prove nothing",
        control[0].outcome
    );

    let mut v: Vec<Variant> = vec![
        variant("an empty file", Vec::new(), WHOLLY_EMPTY),
        variant(
            "a PNG image",
            [b"\x89PNG\r\n\x1a\n".to_vec(), vec![0x5au8; 4096]].concat(),
            NOT_A_BACKUP,
        ),
        variant(
            "a text file",
            b"this is not a backup\n".to_vec(),
            NOT_A_BACKUP,
        ),
        variant("64 zero bytes", vec![0u8; 64], NOT_A_BACKUP),
        variant(
            "the database without its trailer (a 1.0.0 backup)",
            bf::strip(&t.backup),
            NO_TRAILER,
        ),
    ];
    // Truncated: seeded offsets of the content, every region of the trailer, the last byte.
    let mut cuts: BTreeSet<usize> = seeded_in(0x5eed_0031, 1, body, 25).into_iter().collect();
    cuts.extend(seeded_in(0x5eed_0064, body + 1, len, 12));
    cuts.extend([
        1,
        16,
        100,
        body - 1,
        body + 1,
        body + 15,
        body + 16,
        body + 17,
        body + 31,
        body + 32,
        body + 33,
        len - 1,
    ]);
    for off in cuts {
        v.push(variant(
            format!("truncated at byte {off} of {len}"),
            t.backup[..off].to_vec(),
            CUT_SHORT,
        ));
    }
    // One byte changed: seeded offsets of the content and every byte of the trailer.
    let mut flips: BTreeSet<usize> = seeded_in(0xc0de_0031, 0, body, 30).into_iter().collect();
    flips.extend([0, 15, 16, 100, body - 1]);
    flips.extend(body..len);
    for off in flips {
        let mut b = t.backup.clone();
        b[off] ^= 0xff;
        let region = if off < body {
            "content"
        } else {
            "trailer byte"
        };
        v.push(variant(
            format!("byte {off} of {len} changed ({region})"),
            b,
            DAMAGED,
        ));
    }
    for off in seeded_in(0xb17_0031, 0, body, 8) {
        let mut b = t.backup.clone();
        b[off] ^= 0x01;
        v.push(variant(format!("bit 0 of byte {off} changed"), b, DAMAGED));
    }
    // One byte added at the end, a second trailer, the whole file twice.
    for (what, extra) in [
        ("a zero byte", vec![0u8]),
        ("a 0xff byte", vec![0xffu8]),
        ("64 zero bytes", vec![0u8; 64]),
        (
            "a second copy of the trailer",
            bf::trailer(&t.backup).to_vec(),
        ),
        ("the whole backup again", t.backup.clone()),
    ] {
        v.push(variant(
            format!("{what} appended"),
            [t.backup.clone(), extra].concat(),
            BYTES_ADDED,
        ));
    }
    // A byte added in front.
    v.push(variant(
        "a byte added in front",
        [vec![0u8], t.backup.clone()].concat(),
        BYTES_ADDED,
    ));
    // A trailer naming another format: intact (the checksum matches) and not.
    for f in [0u32, 1, 3, 255, u32::MAX] {
        v.push(variant(
            format!("a trailer naming format {f} (checksum recomputed)"),
            bf::as_format(&t.backup, f),
            OTHER_FORMAT,
        ));
    }
    v.push(variant(
        "a trailer naming format 3 (checksum of format 2)",
        bf::with_format(&t.backup, 3),
        OTHER_FORMAT,
    ));
    let total = v.len();

    let attempts = attempt_each(&mut c, &t.authority, v).await;
    let accepted: Vec<&str> = attempts
        .iter()
        .filter(|a| a.outcome.is_ok())
        .map(|a| a.label.as_str())
        .collect();
    assert!(
        accepted.is_empty(),
        "{} of {total} damaged files were restored: {accepted:#?}",
        accepted.len()
    );
    let mut problems = Vec::new();
    for a in &attempts {
        let msg = a.outcome.as_ref().err().cloned().unwrap_or_default();
        let lower = msg.to_lowercase();
        if msg.trim().is_empty() {
            problems.push(format!("{}: refused without a reason", a.label));
        } else if !a.reasons.iter().any(|r| lower.contains(r)) {
            problems.push(format!(
                "{}: the message names none of {:?}: {msg}",
                a.label, a.reasons
            ));
        }
        if lower.contains("already enrolled") {
            problems.push(format!("{}: refused as already enrolled: {msg}", a.label));
        }
        if !a.left_behind.is_empty() {
            problems.push(format!("{}: left behind {:?}", a.label, a.left_behind));
        }
    }
    assert!(
        problems.is_empty(),
        "{} of {total} refusals were not clean: {problems:#?}",
        problems.len()
    );
    assert!(
        !c.nodes[0].cfg.state_db().exists() && !c.nodes[0].cfg.raft_db().exists(),
        "a state database or a log exists under the data directory after {total} refusals"
    );

    // Negative control (2): the changed bytes get past a recomputed checksum.
    let mut forged = Vec::new();
    for off in seeded_in(0xc0de_0031, 0, body, 8) {
        let mut content = bf::content(&t.backup).to_vec();
        content[off] ^= 0xff;
        forged.push(variant(
            format!("byte {off} changed, checksum recomputed"),
            bf::reseal(&content),
            &[],
        ));
    }
    let forged = attempt_each(&mut c, &t.authority, forged).await;
    assert!(
        forged.iter().any(|a| a.outcome.is_ok()),
        "negative control: no changed byte got past a recomputed checksum ({:?}); the refusals \
         above may come from another check, not from the checksum of the whole content",
        forged
            .iter()
            .map(|a| (a.label.as_str(), a.outcome.as_ref().err().cloned()))
            .collect::<Vec<_>>()
    );

    // The intact backup restores on the same machine and lists its app.
    let init = try_restore(&c, 0, &t.backup, &t.authority)
        .await
        .unwrap_or_else(|e| panic!("the intact backup was refused after {total} refusals: {e}"));
    assert_eq!(init.cluster_id.to_string(), t.cluster_id);
    c.nodes[0].machine = Some(init.machine);
    c.restart(0).await;
    let api = client(&c, 0, &init.api_key);
    assert_eq!(
        api.get_app("tiny").await.status,
        200,
        "the restored cluster does not list the app"
    );
    c.shutdown_all().await;
}

/// Decision 28, REC-026, REC-027, v2.md 11.14: a cron run whose attempt was in flight at the
/// backup ends `failed` exactly once after the restore (one `run.failed` event for it, the
/// message says it was lost in the restore, the attempt number does not move, no allocation
/// and no container is left for it), a run that had finished before the backup is untouched
/// (no `run.failed` for it), and the cron's later occurrences run: a manual trigger right after
/// the restore and the next scheduled occurrence both end `succeeded`.
///
/// Controls: the backup file itself shows the run `running` (the case is not vacuous), and the
/// run that finished before the backup is the control for "exactly once".
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_cron_run_in_flight_at_the_backup_ends_failed_once_and_the_cron_runs_on() {
    let _p = permit().await;
    // The source: a cron whose run never ends, scheduled every minute, and one that ends.
    let mut s = Cluster::new(136).await;
    s.tweak = Some(tweak);
    s.add_node(NodeOpts::default()).await;
    scripts(&s.world);
    s.world.exit_after("fixture/quick", 0, ms(150));
    s.init(0).await;
    let key = admin_credential(&s);
    let api = client(&s, 0, &key);
    for (id, image, schedule) in [
        ("inflight", "fixture/inflight:1", Some("1m")),
        ("quick", "fixture/quick:1", None),
    ] {
        api.put(&format!("/v2/crons/{id}"), cron(id, image, schedule, 2))
            .await
            .ok();
    }
    let quick = api.post("/v2/crons/quick/runs", json!({})).await.ok()["id"]
        .as_str()
        .unwrap()
        .to_string();
    let held = api.post("/v2/crons/inflight/runs", json!({})).await.ok()["id"]
        .as_str()
        .unwrap()
        .to_string();
    for (run, want) in [(&quick, "succeeded"), (&held, "running")] {
        let got = try_until(secs(60), || async {
            let r = api.get(&format!("/v2/runs/{}", enc(run))).await;
            (r.status == 200 && r.json["state"] == want).then_some(())
        })
        .await;
        assert!(
            got.is_some(),
            "fixture: run {run} never became {want}: {}",
            api.get(&format!("/v2/runs/{}", enc(run))).await.summary()
        );
    }
    let path = s.tmp.path().join("inflight.backup");
    V2::node_local(&s, 0)
        .post("/v2/local/backup", json!({ "path": path }))
        .await
        .ok();
    let authority = support::cluster::restore_authority(
        s.nodes[0].cluster(),
        s.tmp.path().join("inflight-authority.json"),
    )
    .await;
    let backup = std::fs::read(&path).unwrap();
    let authority = std::fs::read(&authority.file).unwrap();
    // What the backup says (the file is the truth): the runs in flight, with their attempts.
    let lost: Vec<(String, String)> = rows(
        &path,
        "SELECT c.id, (SELECT MAX(attempt) FROM job_run WHERE id = c.id) FROM cron_run c \
         WHERE c.cron_id = 'inflight' AND c.state IN ('pending', 'running') ORDER BY c.id",
    )
    .into_iter()
    .map(|r| (r[0].clone(), r[1].clone()))
    .collect();
    assert!(
        lost.iter().any(|(id, _)| *id == held),
        "control: the backup does not show run {held} in flight: {lost:?}"
    );
    assert_eq!(
        rows(
            &path,
            &format!("SELECT state FROM cron_run WHERE id = {}", lit(&quick))
        ),
        vec![vec!["succeeded".to_string()]],
        "control: the finished run is not finished in the backup"
    );
    s.shutdown_all().await;

    // The restore, on a fresh machine whose fake Docker ends the cron's containers quickly.
    let mut c = Cluster::new(137).await;
    c.tweak = Some(tweak);
    c.add_node(NodeOpts::default()).await;
    scripts(&c.world);
    c.world.exit_after("fixture/inflight", 0, ms(300));
    c.world.exit_after("fixture/quick", 0, ms(150));
    let opts = restore_options(&c, 0, &backup, &authority);
    let t_start = now_ms();
    let init = c.init_with(0, opts).await;
    let api = client(&c, 0, &init.api_key);
    let db = c.nodes[0].cfg.state_db();

    // Every run in flight ends failed, with the reason, without a new attempt.
    for (run, attempt) in &lost {
        let ended = try_until(secs(60), || async {
            let r = api.get(&format!("/v2/runs/{}", enc(run))).await;
            (r.status == 200 && r.json["state"] != "running" && r.json["state"] != "pending")
                .then_some(r.json)
        })
        .await
        .unwrap_or_else(|| panic!("run {run} is still in flight after the restore"));
        assert_eq!(ended["state"], "failed", "run {run}: {ended}");
        assert!(
            ended["message"]
                .as_str()
                .is_some_and(|m| m.to_lowercase().contains("lost in the restore")),
            "run {run}: its message does not say it was lost in the restore: {ended}"
        );
        assert_eq!(
            ended["attempt"].to_string(),
            *attempt,
            "run {run} got another attempt: {ended}"
        );
    }
    // Exactly one `run.failed` for each, none for the run that had finished.
    let failed_events = |api: &V2| {
        let api = api.clone();
        async move { api.events_after(0, &["run.failed"]).await }
    };
    let events = failed_events(&api).await;
    for (run, _) in &lost {
        let n = events
            .iter()
            .filter(|e| e["data"]["run_id"] == json!(run))
            .count();
        assert_eq!(n, 1, "run {run}: {n} run.failed events: {events:?}");
    }
    assert!(
        events.iter().all(|e| e["data"]["run_id"] != json!(quick)),
        "control: the run that had finished before the backup got a run.failed: {events:?}"
    );
    // No allocation, no container, no new attempt for a lost run, now and 10 s later.
    for round in 0..2 {
        for (run, attempt) in &lost {
            assert_eq!(
                count(
                    &db,
                    &format!(
                        "SELECT COUNT(*) FROM allocation WHERE instance LIKE {}",
                        lit(&format!("%{run}%"))
                    )
                ),
                0,
                "run {run}: an allocation is left (round {round})"
            );
            assert!(
                !c.world
                    .containers()
                    .iter()
                    .any(|k| k.spec.name.contains(run.as_str())),
                "run {run}: a container was started for it (round {round})"
            );
            assert_eq!(
                col(
                    &db,
                    &format!("SELECT MAX(attempt) FROM job_run WHERE id = {}", lit(run))
                ),
                vec![attempt.clone()],
                "run {run}: another attempt was recorded (round {round})"
            );
            let r = api.get(&format!("/v2/runs/{}", enc(run))).await.json;
            assert_eq!(r["state"], "failed", "run {run} changed state: {r}");
        }
        if round == 0 {
            tokio::time::sleep(secs(10)).await;
        }
    }
    let again = failed_events(&api).await;
    assert_eq!(
        again.len(),
        events.len(),
        "more run.failed events arrived later: {again:?}"
    );

    // The cron runs on: a trigger right away, then the next scheduled occurrence.
    let manual = api.post("/v2/crons/inflight/runs", json!({})).await.ok()["id"]
        .as_str()
        .unwrap()
        .to_string();
    let done = try_until(secs(60), || async {
        let r = api.get(&format!("/v2/runs/{}", enc(&manual))).await;
        (r.status == 200 && r.json["state"] == "succeeded").then_some(())
    })
    .await;
    assert!(
        done.is_some(),
        "a manual run after the restore does not succeed: {}",
        api.get(&format!("/v2/runs/{}", enc(&manual)))
            .await
            .summary()
    );
    let scheduled = try_until(secs(150), || async {
        let ids = col(
            &db,
            &format!(
                "SELECT id FROM cron_run WHERE cron_id = 'inflight' AND created_at >= {t_start} \
                 AND state = 'succeeded' AND id <> {}",
                lit(&manual)
            ),
        );
        ids.into_iter().next()
    })
    .await;
    assert!(
        scheduled.is_some(),
        "no scheduled occurrence of the cron ran in the 150 s after the restore: {:?}",
        rows(
            &db,
            "SELECT id, state, created_at FROM cron_run WHERE cron_id = 'inflight' ORDER BY created_at"
        )
    );
    c.shutdown_all().await;
}

/// SEC-048 (a restore needs an independently current trust record): without the restore
/// authority, with a wrong pin, with another cluster's authority, and with a group-writable
/// authority file, the restore is refused and writes nothing; with the right one it works.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn restore_requires_the_current_restore_authority() {
    let _p = permit().await;
    let a = tiny_source(134).await;
    let b = tiny_source(135).await;
    let mut c = Cluster::new(136).await;
    c.tweak = Some(tweak);
    c.add_node(NodeOpts::default()).await;
    scripts(&c.world);
    c.start(0).await;
    let base = snap(&c, 0);

    for what in [
        "no restore authority",
        "a wrong pin",
        "another cluster's authority",
        "a group-writable authority file",
    ] {
        // The input files are rewritten for every case, so no case reads another's.
        let opts = match what {
            "no restore authority" => {
                let mut o = restore_options(&c, 0, &a.backup, &a.authority);
                o.restore_authority = None;
                o
            }
            "a wrong pin" => {
                let mut o = restore_options(&c, 0, &a.backup, &a.authority);
                if let Some(auth) = o.restore_authority.as_mut() {
                    auth.sha256 = "0".repeat(64);
                }
                o
            }
            "another cluster's authority" => restore_options(&c, 0, &a.backup, &b.authority),
            _ => {
                let o = restore_options(&c, 0, &a.backup, &a.authority);
                #[cfg(unix)]
                {
                    use std::os::unix::fs::PermissionsExt;
                    let file = &o.restore_authority.as_ref().unwrap().file;
                    std::fs::set_permissions(file, std::fs::Permissions::from_mode(0o664)).unwrap();
                }
                o
            }
        };
        let got = try_init(&c, 0, opts).await;
        let msg = got
            .map(|_| ())
            .expect_err(&format!("restore with {what} succeeded"));
        assert!(!msg.trim().is_empty(), "{what}: refused without a reason");
        assert_eq!(
            snap(&c, 0),
            base,
            "{what}: the refusal wrote to the data directory"
        );
        assert!(
            !c.nodes[0].cfg.state_db().exists(),
            "{what}: a state.db exists after the refusal"
        );
    }
    // Control: the right authority restores.
    let init = try_restore(&c, 0, &a.backup, &a.authority)
        .await
        .unwrap_or_else(|e| panic!("the right authority was refused: {e}"));
    assert_eq!(init.cluster_id.to_string(), a.cluster_id);
    c.shutdown_all().await;
}

/// COR-124 [B]: a backup taken through a follower voter while a client sends
/// `deploy(a, b)` every 100 ms (each call changes the scale of both apps and a route of one)
/// is one state that existed: every revision acknowledged before the command started is in the
/// restored histories, and for the restored revision both apps' declarations equal the
/// history entry of that revision, so they agree on one deploy. Every concurrent deploy
/// succeeds. (Not testable in process: the 20 simulated seeds and "no pod changed container".)
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_backup_under_write_load_is_one_consistent_state() {
    let _p = permit().await;
    let mut c = Cluster::new(137).await;
    c.tweak = Some(tweak);
    for _ in 0..3 {
        c.add_node(NodeOpts::default()).await;
    }
    scripts(&c.world);
    c.init(0).await;
    c.join(1).await;
    c.join(2).await;
    c.wait_voters(3).await;
    let key = admin_credential(&c);
    let api = client(&c, 0, &key);
    let pair = |n: u32| -> Vec<Value> {
        vec![
            tiny("a")
                .scale(1 + n % 3)
                .label("n", &n.to_string())
                .route("a.load.example.com", if n % 2 == 0 { "/" } else { "/odd" })
                .build(),
            tiny("b")
                .scale(1 + n % 3)
                .label("n", &n.to_string())
                .build(),
        ]
    };
    for n in 0..3 {
        api.deploy_batch(pair(n)).await.ok();
    }

    // The writer: every 100 ms until told to stop.
    let stop = Arc::new(AtomicBool::new(false));
    let w_api = api.clone();
    let w_stop = stop.clone();
    let writer = tokio::spawn(async move {
        let mut acked: Vec<(u32, u16, u64, i64)> = Vec::new();
        let mut n = 3u32;
        while !w_stop.load(Ordering::Relaxed) {
            let r = w_api.deploy_batch(pair(n)).await;
            acked.push((
                n,
                r.status,
                r.json["revision"].as_u64().unwrap_or(0),
                now_ms(),
            ));
            n += 1;
            tokio::time::sleep(ms(100)).await;
        }
        acked
    });
    tokio::time::sleep(secs(2)).await;

    let lead = leader(&c, &api).await;
    let follower = (0..3).find(|i| *i != lead).unwrap();
    let path = c.tmp.path().join("load.backup");
    let began = now_ms();
    let r = V2::node_local(&c, follower)
        .post("/v2/local/backup", json!({ "path": path }))
        .await;
    assert_eq!(
        r.status,
        200,
        "the backup through a follower voter failed: {}",
        r.summary()
    );
    tokio::time::sleep(secs(1)).await;
    stop.store(true, Ordering::Relaxed);
    let acked = writer.await.unwrap();
    assert!(
        acked.iter().all(|(_, status, _, _)| *status == 200),
        "a deploy during the backup failed: {:?}",
        acked.iter().filter(|a| a.1 != 200).collect::<Vec<_>>()
    );
    let before: Vec<u64> = acked.iter().filter(|a| a.3 < began).map(|a| a.2).collect();
    assert!(
        before.len() >= 5,
        "fixture: too few deploys acknowledged before the backup ({})",
        before.len()
    );
    let authority = support::cluster::restore_authority(
        c.nodes[follower].cluster(),
        c.tmp.path().join("load-authority.json"),
    )
    .await;
    let backup = std::fs::read(&path).unwrap();
    let authority = std::fs::read(&authority.file).unwrap();
    c.shutdown_all().await;

    // Restore as the inspection tool.
    let mut r = Cluster::new(133).await;
    r.tweak = Some(tweak);
    r.add_node(NodeOpts::default()).await;
    scripts(&r.world);
    let opts = restore_options(&r, 0, &backup, &authority);
    let init = r.init_with(0, opts).await;
    let api = client(&r, 0, &init.api_key);
    let hist = |app: &'static str| {
        let api = api.clone();
        async move { api.list_all(&format!("/v2/apps/{app}/history"), &[]).await }
    };
    let (ha, hb) = (hist("a").await, hist("b").await);
    let ids = |h: &[Value]| {
        h.iter()
            .filter_map(|e| e["id"].as_u64())
            .collect::<BTreeSet<u64>>()
    };
    let (ia, ib) = (ids(&ha), ids(&hb));
    for rev in &before {
        assert!(
            ia.contains(rev) && ib.contains(rev),
            "revision {rev} acknowledged before the backup is missing from a restored history"
        );
    }
    let top_a = ha[0].clone();
    let top_b = hb[0].clone();
    assert_eq!(
        top_a["id"], top_b["id"],
        "the two apps' newest revisions are not the same deploy"
    );
    assert_eq!(
        api.revision().await,
        top_a["id"].as_u64().unwrap(),
        "the restored revision is not the newest history entry"
    );
    let (app_a, app_b) = (api.get_app("a").await.ok(), api.get_app("b").await.ok());
    assert_eq!(
        app_a, top_a["spec"],
        "app a's declaration is not its newest history entry"
    );
    assert_eq!(
        app_b, top_b["spec"],
        "app b's declaration is not its newest history entry"
    );
    assert_eq!(
        app_a["labels"]["n"], app_b["labels"]["n"],
        "the apps carry different deploys"
    );
    assert_eq!(
        app_a["scale"], app_b["scale"],
        "the apps carry different scales (a torn write)"
    );
    let n: u32 = app_a["labels"]["n"].as_str().unwrap().parse().unwrap();
    assert_eq!(
        app_a["routes"][0]["path"],
        json!(if n % 2 == 0 { "/" } else { "/odd" }),
        "app a's route belongs to another deploy than its label"
    );
    r.shutdown_all().await;
}

/// Whether a file is created with exactly the owner's read and write (SEC-041).
fn mode_600(path: &Path) -> bool {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::metadata(path)
            .map(|m| m.permissions().mode() & 0o777 == 0o600)
            .unwrap_or(false)
    }
    #[cfg(not(unix))]
    {
        let _ = path;
        true
    }
}

/// SEC-041: a backup is admin-only and created 0600; a backup from a non-leader controller (a
/// follower voter, and a standby controller through the router) works as documented; a worker
/// answers `unavailable`; read, infrastructure, join and anonymous credentials get no bytes;
/// the file holds only the vault key and the cluster id besides replicated state and no CA
/// signing key, no token and no secret in clear. (Not testable in process: the staging file's
/// mode at creation.)
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_backup_is_admin_only_0600_and_holds_no_key_material_or_token() {
    let _p = permit().await;
    let mut c = Cluster::new(135).await;
    c.tweak = Some(tweak);
    for _ in 0..5 {
        c.add_node(NodeOpts::default()).await;
    }
    scripts(&c.world);
    c.init(0).await;
    c.join(1).await;
    c.join(2).await;
    c.wait_voters(3).await;
    c.join(3).await;
    c.join_as(4, "join").await;
    let admin = admin_credential(&c);
    let api = client(&c, 0, &admin);
    let lead = leader(&c, &api).await;
    let follower = (0..3).find(|i| *i != lead).unwrap();

    // State with something to leak: a secret, a registry login, tokens of every scope.
    let infra = api.create_token("infrastructure", None, None).await;
    let read = api.create_token("read", None, None).await;
    let wj = api
        .create_token("join-as-worker", Some(600_000), Some(3))
        .await;
    let cj = api
        .create_token("join-as-controller", Some(600_000), Some(3))
        .await;
    api.put(
        &format!("/v2/secrets/{SECRET}"),
        json!({"value": SECRET_V1}),
    )
    .await
    .ok();
    api.put(
        &format!("/v2/registries/{HOST}"),
        json!({"username": REG_USER, "password": REG_PASS}),
    )
    .await
    .ok();
    api.deploy(tiny("sec").env_secret("S", SECRET).scale(1))
        .await
        .ok();

    // Local backups: leader, follower voter, standby controller work; a worker is `unavailable`.
    let mut captured: Vec<(String, std::path::PathBuf)> = Vec::new();
    for (what, i) in [
        ("leader", lead),
        ("follower voter", follower),
        ("standby controller", 3),
    ] {
        let p = c
            .tmp
            .path()
            .join(format!("local-{what}.backup").replace(' ', "-"));
        let r = V2::node_local(&c, i)
            .post("/v2/local/backup", json!({ "path": p }))
            .await;
        assert_eq!(r.status, 200, "local backup on the {what}: {}", r.summary());
        assert!(mode_600(&p), "the local backup of the {what} is not 0600");
        captured.push((format!("local backup on the {what}"), p));
    }
    let wp = c.tmp.path().join("local-worker.backup");
    let w = V2::node_local(&c, 4)
        .post("/v2/local/backup", json!({ "path": wp }))
        .await;
    assert_eq!(
        w.status,
        503,
        "a worker's local backup is not `unavailable`: {}",
        w.summary()
    );
    assert!(!wp.exists(), "a worker's refused backup left a file");
    // Control: the mode check does see a world-readable file.
    let loose = c.tmp.path().join("loose.backup");
    std::fs::write(&loose, b"x").unwrap();
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(&loose, std::fs::Permissions::from_mode(0o644)).unwrap();
        assert!(
            !mode_600(&loose),
            "control: the mode check accepted a 0644 file"
        );
    }

    // Remote backups with the admin key: leader, follower, standby (relayed).
    for (what, i) in [
        ("leader", lead),
        ("follower voter", follower),
        ("standby controller", 3),
    ] {
        let r = client(&c, i, &admin).get("/v2/backup").await;
        assert_eq!(
            r.status,
            200,
            "GET /v2/backup on the {what}: {}",
            r.summary()
        );
        assert!(
            r.body.starts_with(b"SQLite format 3\0"),
            "GET /v2/backup on the {what} is not a database"
        );
        let p = c
            .tmp
            .path()
            .join(format!("remote-{what}.backup").replace(' ', "-"));
        std::fs::write(&p, &r.body).unwrap();
        captured.push((format!("remote backup on the {what}"), p));
    }
    // Everything else gets no bytes.
    let others = [
        ("a read key", Some(read.value.clone())),
        ("an infrastructure key", Some(infra.value.clone())),
        ("a join-as-worker token", Some(wj.value.clone())),
        ("a join-as-controller token", Some(cj.value.clone())),
        (
            "a made-up key",
            Some("nca_v1.0000000000000000.not-a-key".to_string()),
        ),
        ("no credential", None),
    ];
    for (what, bearer) in others {
        let r = client(&c, lead, "x")
            .with_bearer(bearer.as_deref())
            .get("/v2/backup")
            .await;
        assert!(
            refused(r.status),
            "GET /v2/backup with {what} -> {}",
            r.status
        );
        assert!(
            !r.body.starts_with(b"SQLite format 3"),
            "{what} received backup bytes"
        );
    }
    let over_tls = client(&c, lead, &admin)
        .post(
            "/v2/local/backup",
            json!({"path": c.tmp.path().join("tls.backup")}),
        )
        .await;
    assert_eq!(
        over_tls.status,
        403,
        "the local backup endpoint answered over TLS: {}",
        over_tls.summary()
    );

    // What is inside.
    let local = &c.nodes[0].node.as_ref().unwrap().local;
    let mut needles: Vec<(String, Vec<u8>)> = vec![
        (
            "the control CA signing key".into(),
            pem_needle(&local.get(keys::CA_KEY).ok().flatten().unwrap_or_default()),
        ),
        (
            "the worker CA signing key".into(),
            pem_needle(
                &local
                    .get(keys::WORKER_CA_KEY)
                    .ok()
                    .flatten()
                    .unwrap_or_default(),
            ),
        ),
        ("a PEM private key".into(), b"PRIVATE KEY".to_vec()),
        ("the registry password".into(), REG_PASS.as_bytes().to_vec()),
        ("a secret value".into(), SECRET_V1.as_bytes().to_vec()),
    ];
    for (what, k) in [
        ("the admin key", &admin),
        ("a read key", &read.value),
        ("an infrastructure key", &infra.value),
        ("a join-as-worker token", &wj.value),
        ("a join-as-controller token", &cj.value),
    ] {
        needles.push((what.into(), k.as_bytes().to_vec()));
        let tail = key_secret(k);
        if tail.len() >= 16 && tail != *k {
            needles.push((format!("the secret part of {what}"), tail.into_bytes()));
        }
    }
    assert!(
        needles
            .iter()
            .all(|(_, n)| n.len() >= 16 || n == b"PRIVATE KEY"),
        "fixture: a needle is too short to mean anything"
    );
    // Control: the scan finds a planted needle.
    let planted = [
        std::fs::read(&captured[0].1).unwrap(),
        b"planted: ".to_vec(),
        REG_PASS.as_bytes().to_vec(),
    ]
    .concat();
    assert!(
        holds(&planted, REG_PASS.as_bytes()),
        "control: the scan does not find a planted secret"
    );
    let mut leaks = Vec::new();
    for (label, p) in &captured {
        let bytes = std::fs::read(p).unwrap();
        for (what, n) in &needles {
            if holds(&bytes, n) {
                leaks.push(format!("{label}: holds {what}"));
            }
        }
        let tables = col(
            p,
            "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name",
        );
        assert!(
            tables.contains(&"nca_backup_keys".to_string()),
            "{label}: no nca_backup_keys table"
        );
        assert!(
            !tables
                .iter()
                .any(|t| t == "identity" || t.contains("ca_key") || t.contains("signing")),
            "{label}: holds a table of key material: {tables:?}"
        );
        assert_eq!(
            col(p, "SELECT key FROM nca_backup_keys ORDER BY key"),
            vec!["cluster_id".to_string(), "data_key".to_string()],
            "{label}: the backup's own keys are not exactly the cluster id and the vault key"
        );
        assert_eq!(
            count(
                p,
                "SELECT COUNT(*) FROM token WHERE hash IS NULL OR length(hash) = 0"
            ),
            0,
            "{label}: a token row without a hash"
        );
    }
    assert!(
        leaks.is_empty(),
        "key material or tokens in clear in a backup: {leaks:#?}"
    );
    c.shutdown_all().await;
}

// ═════════════════════════════ restore onto existing state ═════════════════════════════

/// EDGE-030 [B]: `init --restore` on a machine that holds cluster state (initialised, joined,
/// or restored) is refused naming its cluster and writes nothing, for the cluster's own backup
/// and another cluster's; identity, files, certificates and containers stay and a write still
/// commits through each machine.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn restore_onto_a_machine_that_holds_state_is_refused() {
    let _p = permit().await;
    let foreign = tiny_source(133).await;
    let mut c = Cluster::new(134).await;
    c.tweak = Some(tweak);
    for _ in 0..3 {
        c.add_node(NodeOpts::default()).await;
    }
    scripts(&c.world);
    let init = c.init(0).await;
    c.join(1).await;
    c.join(2).await;
    c.wait_voters(3).await;
    let key = admin_credential(&c);
    let api = client(&c, 0, &key);
    let d = api.deploy(tiny("own").scale(2)).await.ok();
    api.wait_ready(d["id"].as_str().unwrap(), secs(90)).await;
    let lead = leader(&c, &api).await;
    let path = c.tmp.path().join("own.backup");
    V2::node_local(&c, lead)
        .post("/v2/local/backup", json!({ "path": path }))
        .await
        .ok();
    let own_auth = support::cluster::restore_authority(
        c.nodes[lead].cluster(),
        c.tmp.path().join("own-authority.json"),
    )
    .await;
    let own = (
        std::fs::read(&path).unwrap(),
        std::fs::read(&own_auth.file).unwrap(),
    );
    let cluster_id = init.cluster_id.to_string();

    // A machine restored from the foreign backup (the "previously restored" case).
    let mut z = Cluster::new(135).await;
    z.tweak = Some(tweak);
    z.add_node(NodeOpts::default()).await;
    scripts(&z.world);
    let zi = z
        .init_with(
            0,
            restore_options(&z, 0, &foreign.backup, &foreign.authority),
        )
        .await;

    let tls_hashes = |c: &Cluster, i: usize| -> BTreeMap<String, String> {
        let dir = c.nodes[i].cfg.data_dir.clone();
        tree(&dir)
            .into_keys()
            .filter(|f| !f.ends_with(".db"))
            .map(|f| {
                let h = sha(&dir.join(&f));
                (f, h)
            })
            .collect()
    };
    let foreign_pair = (foreign.backup.clone(), foreign.authority.clone());
    let mut checks: Vec<(String, &Cluster, usize, String, &(Vec<u8>, Vec<u8>))> = Vec::new();
    for i in [0usize, 1] {
        checks.push((
            format!("the cluster's own node {i}"),
            &c,
            i,
            cluster_id.clone(),
            &own,
        ));
        checks.push((
            format!("the cluster's own node {i} with a foreign backup"),
            &c,
            i,
            cluster_id.clone(),
            &foreign_pair,
        ));
    }
    checks.push((
        "a restored machine, own backup".into(),
        &z,
        0,
        zi.cluster_id.to_string(),
        &foreign_pair,
    ));
    checks.push((
        "a restored machine, another cluster's backup".into(),
        &z,
        0,
        zi.cluster_id.to_string(),
        &own,
    ));
    for (what, cl, i, id, (b, a)) in checks {
        let before = (
            snap(cl, i),
            tls_hashes(cl, i),
            cl.nodes[i].id(),
            cl.world
                .running_on(i)
                .iter()
                .map(|k| k.id.clone())
                .collect::<Vec<_>>(),
        );
        let msg = try_restore(cl, i, b, a)
            .await
            .map(|_| ())
            .expect_err(&format!("restore onto {what} was accepted"));
        assert!(
            msg.contains(&id) || msg.contains(&format!("t{}", cl.test_id)),
            "{what}: the refusal does not name the cluster ({id}): {msg}"
        );
        let after = (
            snap(cl, i),
            tls_hashes(cl, i),
            cl.nodes[i].id(),
            cl.world
                .running_on(i)
                .iter()
                .map(|k| k.id.clone())
                .collect::<Vec<_>>(),
        );
        assert_eq!(
            before, after,
            "{what}: the refused restore changed the machine"
        );
    }
    // Still in the cluster, still writing through every machine.
    for i in 0..3 {
        let a = client(&c, i, &key);
        assert_eq!(
            a.cluster_status().await.json["id"],
            json!(cluster_id),
            "node {i} left its cluster"
        );
        let w = a.deploy(tiny(&format!("after-{i}")).scale(1)).await;
        assert_eq!(
            w.status,
            200,
            "a write through node {i} no longer commits: {}",
            w.summary()
        );
    }
    let za = client(&z, 0, &zi.api_key);
    assert_eq!(
        za.cluster_status().await.json["id"],
        json!(zi.cluster_id.to_string())
    );
    assert_eq!(
        za.deploy(tiny("after-z").scale(1)).await.status,
        200,
        "the restored machine no longer commits writes"
    );
    z.shutdown_all().await;
    c.shutdown_all().await;
}

// ═════════════════════════════ keep the helpers honest ═════════════════════════════

/// The unused-helper lint stays quiet: these are used by the tests above or kept for the
/// reader (`LONG` for waits of the harness).
#[allow(dead_code)]
fn _kept() -> std::time::Duration {
    LONG
}

/// REC-027 / FT-304 / v2.md 11.14 (the pending message after a restore): the pod of a slot
/// whose local volume was on a machine of the old cluster says that the data was on that
/// machine, which is gone from the cluster, and the volume's status says the same; neither
/// still says it waits for the machine to accept pods again (the wording for a machine that is
/// still a member). Negative control: the sentence names the old machine, never the restored
/// one, and the wording for a member that is merely away is absent.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_slot_whose_volume_was_on_an_old_machine_says_the_data_is_gone_with_it() {
    let _p = permit().await;
    let mut c = Cluster::new(137).await;
    c.tweak = Some(tweak);
    for _ in 0..2 {
        c.add_node(NodeOpts::default()).await;
    }
    scripts(&c.world);
    c.init(0).await;
    c.join(1).await;
    let old_key = admin_credential(&c);
    let ids: Vec<String> = (0..2).map(|i| mid(&c, i)).collect();
    let api = client(&c, 0, &old_key);
    let d = api
        .deploy(
            tiny("db")
                .scale(1)
                .volume("/data", "db", "persistent", Some(GIB)),
        )
        .await
        .ok();
    api.wait_ready(d["id"].as_str().unwrap(), secs(90)).await;
    let db_machine = api.pods("db").await[0]["machine_id"]
        .as_str()
        .unwrap()
        .to_string();
    let db_node = (0..2).find(|i| ids[*i] == db_machine).unwrap();
    let host = 1 - db_node;

    let path = c.tmp.path().join("old.backup");
    V2::node_local(&c, 0)
        .post("/v2/local/backup", json!({ "path": path }))
        .await
        .ok();
    let authority = support::cluster::restore_authority(
        c.nodes[0].cluster(),
        c.tmp.path().join("old-authority.json"),
    )
    .await;
    let backup = std::fs::read(&path).unwrap();
    let authority = std::fs::read(&authority.file).unwrap();
    for i in 0..2 {
        c.kill(i).await;
    }
    c.world.power_off(host);
    let dir = c.nodes[host].cfg.data_dir.clone();
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    c.nodes[host].machine = None;
    let opts = restore_options(&c, host, &backup, &authority);
    let init = c.init_with(host, opts).await;
    let host_api = client(&c, host, &init.api_key);
    let new_host = mid(&c, host);

    let said = format!(
        "the data of its local volume was on machine {db_machine}, which is gone from the cluster"
    );
    support::wait_for(
        secs(60),
        "the pending pod says its data is gone with the old machine",
        || async {
            host_api
                .pods("db")
                .await
                .iter()
                .any(|p| p["message"].as_str().is_some_and(|m| m.contains(&said)))
        },
    )
    .await;
    let pods = host_api.pods("db").await;
    for p in &pods {
        let m = p["message"].as_str().unwrap_or("");
        assert_eq!(
            p["status"],
            json!("pending"),
            "the slot is not pending: {p}"
        );
        assert!(p["machine_id"].is_null(), "the slot got a machine: {p}");
        assert!(
            m.contains(&said),
            "the pod message is not the sentence: {m:?}"
        );
        assert!(
            (new_host == db_machine || !m.contains(&new_host))
                && !m.contains("to accept pods again"),
            "the pod message still talks of a machine that is a member: {m:?}"
        );
    }
    let vs = host_api.get("/v2/apps/db/volumes/db/status").await;
    let vols = vs.items();
    assert!(!vols.is_empty(), "no volume status: {}", vs.summary());
    for v in &vols {
        let m = v["message"].as_str().unwrap_or("");
        // The volume's own words (`volumes_v2.rs`) differ from the pod's ("was removed from the
        // cluster"); both say whose machine it was and that the data is gone with it.
        assert!(
            m.contains(&format!("on machine {db_machine},"))
                && (m.contains("gone from the cluster") || m.contains("removed from the cluster"))
                && m.contains("empty volume"),
            "the volume status disagrees with the pod: {m:?} (pod says {said:?})"
        );
        assert!(
            !m.contains(&new_host),
            "the volume status names the restored machine: {m:?}"
        );
        assert!(
            !m.contains("to accept pods again"),
            "the volume status still waits for the machine: {m:?}"
        );
    }
    c.shutdown_all().await;
}
