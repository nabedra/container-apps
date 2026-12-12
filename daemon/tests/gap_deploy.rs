//! Gap tests of the deploy and status records COR-201 to COR-218 and CON-201 (launch blockers
//! of the 1.1.0 public beta). Where an earlier test already shows a pass criterion, nothing is
//! repeated here; the map `notes/coverage/u1-deploy.md` says, per criterion, which test shows it.
//! Every test goes through the public `/v2` API of in-process clusters (real Raft, SQLite and
//! API over loopback, fake Docker, DNS table read through `net::dns::table_from_view`).
//!
//! One test function per behaviour, named after the record (`cor205_...`). Each says what its
//! negative control is: the cheapest assertion that would fail on a build with the defect the
//! record names. Seeded loops sit inside one test, with the count that fits in a few minutes (the
//! doc of each test says which).
//!
//! Real time: nothing shortens the production probe cadence, the 10 s healthy hold of a rollout,
//! or the cron pass, so a test that waits for them waits real seconds. Dates are read with the
//! simulated leader clock of `review_job_clock.rs` (`simulated_occurrences`).
//!
//! Run: `~/nca110/bin/cg test --locked --features integration-faults,legacy-v1 --test gap_deploy`.

#[path = "support/v2_crons.rs"]
mod crons;
#[path = "support/v2_connections_webhooks.rs"]
mod cw;
#[path = "support/gap_deploy.rs"]
mod gd;
#[path = "support/v2_runtime.rs"]
mod rt;
mod support;

use gd::Do;
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};
use support::Rng;
use support::v2::*;
use support::v2_auth::{
    credential_needles, find_needles, key_with_flipped_secret, parse_key, scan_tree, sha256,
};
use support::v2_deploy::*;
use support::{wait_for, wait_until};

fn ms(n: u64) -> Duration {
    Duration::from_millis(n)
}

fn secs(n: u64) -> Duration {
    Duration::from_secs(n)
}

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

// ═════════════════════════════════ COR-201 ═════════════════════════════════

/// COR-201 (2), (3), (4) on three controllers: 30 keys (10 admin, 10 read, 10 infrastructure)
/// are issued through the three controllers in turn; all 30 secrets are distinct and at least 16
/// bytes long, each key connects with its own scope through another controller than the one that
/// issued it, and each key with the last bit of its secret flipped is refused as unauthenticated
/// in 30 of 30 attempts (the negative control: the unaltered key is accepted on the same call).
/// `tokens.list` through every controller shows no value, secret or SHA-256 of any secret, also
/// after the leader was restarted; with the daemons stopped, the SHA-256 of each of the 30
/// secrets is in the store of a majority of the controllers and no secret is (positive control of
/// the scan). Not shown here: the live `nca init` run (1) and `nca token list --json`.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor201_thirty_keys_are_listed_without_secrets_on_every_controller_after_a_leader_restart()
{
    let _g = gd::gate().await;
    let slot = gd::slot();
    let (mut c, vs) = three(slot.id()).await;
    let init_key = admin_credential(&c);
    let cluster_id = parse_key(&init_key).meta["cluster_id"].clone();
    let mut issued = Vec::new();
    for round in 0..10usize {
        for (k, scope) in ["admin", "read", "infrastructure"].iter().enumerate() {
            let via = (round * 3 + k) % 3;
            issued.push((via, vs[via].create_token(scope, None, None).await));
        }
    }
    assert_eq!(issued.len(), 30);
    let mut secrets = BTreeSet::new();
    secrets.insert(parse_key(&init_key).secret);
    let mut refused = 0;
    for (via, t) in &issued {
        let p = parse_key(&t.value);
        assert!(p.secret.len() >= 16, "at least 128 random bits");
        assert!(
            secrets.insert(p.secret.clone()),
            "a secret was issued twice"
        );
        assert_eq!(p.meta["token_id"], json!(t.id));
        assert_eq!(p.meta["cluster_id"], cluster_id);
        let other = (via + 1) % 3;
        let client = V2::node_tls(&c, other, Some(&t.value));
        let scope = wait_until(
            secs(10),
            "the key is accepted by another controller",
            || {
                let client = client.clone();
                async move {
                    let r = client.get("/v2/info").await;
                    (r.status == 200).then(|| r.json["scope"].clone())
                }
            },
        )
        .await;
        assert_eq!(
            scope,
            json!(t.scope),
            "each key connects with its own scope"
        );
        let altered = V2::node_tls(&c, (via + 2) % 3, Some(&key_with_flipped_secret(&t.value)));
        altered
            .get("/v2/info")
            .await
            .expect_error(401, "unauthenticated");
        refused += 1;
    }
    assert_eq!(refused, 30, "30 of 30 altered keys refused");
    assert_eq!(secrets.len(), 31);

    let mut needles = Vec::new();
    let mut hash_needles = Vec::new();
    for key in issued
        .iter()
        .map(|(_, t)| t.value.clone())
        .chain([init_key.clone()])
    {
        needles.extend(credential_needles(&key));
        let digest = sha256(&parse_key(&key).secret);
        hash_needles.push(("sha256 hex".to_string(), hex(&digest).into_bytes()));
        hash_needles.push(("sha256 raw".to_string(), digest));
    }
    let listed = |round: &'static str, c: &support::Cluster, vs: &[V2]| {
        let needles = needles.clone();
        let hash_needles = hash_needles.clone();
        let ids: Vec<String> = issued.iter().map(|(_, t)| t.id.clone()).collect();
        let vs = vs.to_vec();
        let n = c.nodes.len();
        async move {
            for (i, v) in vs.iter().enumerate().take(n) {
                let rows = wait_until(secs(10), "every issued token is listed", || {
                    let v = v.clone();
                    let ids = ids.clone();
                    async move {
                        let rows = v.list_all("/v2/tokens", &[]).await;
                        ids.iter()
                            .all(|id| rows.iter().any(|r| r["id"] == json!(id)))
                            .then_some(rows)
                    }
                })
                .await;
                let bytes = serde_json::to_vec(&rows).unwrap();
                assert!(
                    find_needles(&bytes, &needles).is_empty(),
                    "{round}: controller {i}: a secret in the listing"
                );
                assert!(
                    find_needles(&bytes, &hash_needles).is_empty(),
                    "{round}: controller {i}: a hash of a secret in the listing"
                );
                for row in &rows {
                    assert!(
                        row["value"].is_null() && row["secret"].is_null() && row["hash"].is_null(),
                        "{round}: controller {i}: {row}"
                    );
                }
            }
        }
    };
    listed("before the restart", &c, &vs).await;
    let leader = c.leader().await;
    c.restart(leader).await;
    let vs: Vec<V2> = (0..3)
        .map(|i| V2::node_tls(&c, i, Some(&init_key)))
        .collect();
    listed("after the leader restarted", &c, &vs).await;
    for (_, t) in issued.iter().step_by(7) {
        for i in 0..3 {
            let client = V2::node_tls(&c, i, Some(&t.value));
            let scope = wait_until(secs(20), "the key works on the restarted cluster", || {
                let client = client.clone();
                async move {
                    let r = client.get("/v2/info").await;
                    (r.status == 200).then(|| r.json["scope"].clone())
                }
            })
            .await;
            assert_eq!(scope, json!(t.scope));
        }
    }
    c.shutdown_all().await;
    let mut in_stores = 0;
    for (_, t) in &issued {
        let secret = parse_key(&t.value).secret;
        let digest = sha256(&secret);
        let wanted = [
            ("sha256 raw".to_string(), digest.clone()),
            ("sha256 hex".to_string(), hex(&digest).into_bytes()),
        ];
        let holding = (0..3)
            .filter(|i| !scan_tree(&c.nodes[*i].dir, &wanted).is_empty())
            .count();
        assert!(
            holding >= 2,
            "the SHA-256 of {} is in {holding} of 3 stores",
            t.id
        );
        in_stores += 1;
        let plain = credential_needles(&t.value);
        for i in 0..3 {
            let hits = scan_tree(&c.nodes[i].dir, &plain);
            assert!(
                hits.is_empty(),
                "{}: the secret itself at rest: {hits:?}",
                t.id
            );
        }
    }
    assert_eq!(in_stores, 30);
}

// ═════════════════════════════════ COR-202 ═════════════════════════════════

/// The error class (status, code) of an answer.
fn class(r: &Resp) -> (u16, String) {
    (r.status, r.error().map(|e| e.code).unwrap_or_default())
}

/// COR-202, 10 rounds on one 3-controller cluster (the in-process cluster has no seed of its
/// own; the rounds differ in the ids, the entry order and the ten repetitions): for each
/// controller as the ONLY endpoint, deploy one distinct app, set one secret and trigger one
/// cron run; read each back through that controller and through the other two within 5 s with
/// the written content; `cluster.status().leader_id` is the same through all three; the cluster
/// revision advances by exactly the one declarative write of the round (a write committed twice
/// would move it by 2; secrets and a trigger move no revision, v2.md 10.3); the app has one
/// history entry, the secret version 1 and the cron one more run (no write committed twice or
/// lost); three invalid writes (invalid app id, a missing secret reference, a stale `If-Match`)
/// give the same error class through each controller as through the leader; a `read` key is
/// refused every write with `forbidden` through all three. Negative control: the deploy answer
/// is `created` with revision R+1 through each controller (a lost write fails the read-back), and
/// the same read key reads through all three.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor202_each_controller_alone_reads_and_writes_and_all_agree() {
    let _g = gd::gate().await;
    let f = crons::Fleet::new(3, 3).await;
    let vs: Vec<V2> = (0..3).map(|i| f.v2(i)).collect();
    let w = f.world();
    crons::exit_when(&w, "job", 0, ms(200));
    let leader = f.leader().await;
    vs[leader].cron_deploy(crons::cron_json("job")).await;
    let read_key = support::v2::scoped_credential(&f.c, 0, "read").await;
    let reads: Vec<V2> = (0..3)
        .map(|i| V2::node_tls(&f.c, i, Some(&read_key)))
        .collect();
    let mut runs_before = 0usize;
    for round in 0..10usize {
        for i in 0..3usize {
            let v = &vs[i];
            let rev0 = vs[leader].revision().await;
            let app = format!("a{round}x{i}");
            let secret = format!("s{round}x{i}");
            let deployed = small(&app).scale(0).label("round", &round.to_string());
            let d = v.deploy(deployed.clone()).await.ok();
            assert_eq!((action(&d), rev(&d)), ("created", rev0 + 1), "{d}");
            let info = v.secret_put(&secret, "value-1").await.ok();
            assert_eq!(info["version"], json!(1), "{info}");
            let run = v.trigger_ok("job").await;
            let run_id = run["id"].as_str().unwrap().to_string();
            // Read back through every controller (the one written to and the two others).
            for (j, r) in vs.iter().enumerate() {
                let got = wait_until(secs(5), "the app is readable", || async {
                    let a = r.get_app(&app).await;
                    (a.status == 200).then_some(a.json)
                })
                .await;
                assert_eq!(got["id"], json!(app), "controller {j}");
                assert_eq!(
                    got["labels"]["round"],
                    json!(round.to_string()),
                    "controller {j}"
                );
                let s = wait_until(secs(5), "the secret is readable", || async {
                    let s = r.secret_get(&secret).await;
                    (s.status == 200).then_some(s.json)
                })
                .await;
                assert_eq!(s["version"], json!(1), "controller {j}: written once");
                let rr = wait_until(secs(5), "the run is readable", || async {
                    let x = r.run_get(&run_id).await;
                    (x.status == 200).then_some(x.json)
                })
                .await;
                assert_eq!(rr["cron_id"], json!("job"), "controller {j}");
            }
            // One leader, the same through all three.
            let mut leaders = BTreeSet::new();
            for r in &vs {
                leaders.insert(r.cluster_status().await.ok()["leader_id"].to_string());
            }
            assert_eq!(
                leaders.len(),
                1,
                "leader_id differs between controllers: {leaders:?}"
            );
            // The revision moved by exactly the one declarative write; nothing twice or lost.
            assert_eq!(
                vs[leader].revision().await,
                rev0 + 1,
                "round {round} via {i}"
            );
            assert_eq!(history(&vs[leader], &app).await.len(), 1);
            let runs = vs[leader].runs_of("job").await.len();
            assert_eq!(runs, runs_before + 1, "the trigger committed once");
            runs_before = runs;
            // Three invalid writes: the leader's error class through each controller.
            let invalid = |v: V2, rev: u64| {
                let app = app.clone();
                async move {
                    [
                        class(&v.deploy(small("Bad Id!")).await),
                        class(
                            &v.deploy(small(&format!("{app}-m")).env_secret("X", "no-such-secret"))
                                .await,
                        ),
                        class(
                            &deploy_if_match(&v, small(&format!("{app}-s")).scale(0), rev - 1)
                                .await,
                        ),
                    ]
                }
            };
            let want = invalid(vs[leader].clone(), rev0 + 1).await;
            let got = invalid(v.clone(), rev0 + 1).await;
            assert_eq!(
                got, want,
                "round {round}: the error classes through controller {i}"
            );
            assert_eq!(want[0].0, 400, "{want:?}");
            assert_eq!(want[2].1, "conflict", "{want:?}");
            assert_eq!(
                vs[leader].revision().await,
                rev0 + 1,
                "an invalid write committed"
            );
        }
    }
    // A read key reads and is refused every write with `forbidden` through all three.
    for (i, r) in reads.iter().enumerate() {
        assert_eq!(
            r.get_app("a0x0").await.status,
            200,
            "the read key reads through {i}"
        );
        for resp in [
            r.deploy(small("rk").scale(0)).await,
            r.secret_put("rk", "v").await,
            r.trigger("job").await,
        ] {
            resp.expect_error(403, "forbidden");
        }
    }
    f.shutdown().await;
}

// ═════════════════════════════════ COR-217 ═════════════════════════════════

fn command_of(c: &support::fakes::FakeContainer) -> Vec<String> {
    c.spec
        .command
        .iter()
        .chain(c.spec.args.iter())
        .cloned()
        .collect()
}

/// COR-217 (command, env, digest): a manual run with `retries=2` whose attempts all fail. After
/// its first attempt the cron is redeployed (still `retries=2`) with another command and env,
/// the tag is moved to digest B and `refresh_images` re-resolves it. Attempts 2 and 3 still run
/// the first command with the first env on digest A (read from the fake runtime's containers),
/// there is no fourth, and `runs.get(run).revision` is the revision at the trigger. A run
/// triggered after the redeploy runs the new command with digest B and reports the newer
/// revision. Negative control: that second run proves the redeploy took effect (a build that
/// reads the current cron at each attempt fails the first half, one that never picks the
/// redeploy up fails the second).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor217_retries_of_a_run_keep_the_revisions_command_env_and_digest() {
    let _g = gd::gate().await;
    let f = crons::Fleet::single().await;
    let api = f.api();
    let w = f.world();
    let a = digest(0xa1);
    let b = digest(0xb2);
    w.set_tag("docker.io/fixture/rp:1", &a);
    crons::exit_when(&w, "rp", 1, ms(2_500));
    let declared = |cmd: &str, x: &str| {
        crons::cron_json("rp")
            .retries(2)
            .timeout_ms(60_000)
            .command(&[cmd])
            .env("X", x)
    };
    let rev1 = rev(&api.cron_deploy(declared("c1", "1")).await);
    let run = api.trigger_ok("rp").await;
    let run_id = run["id"].as_str().unwrap().to_string();
    assert_eq!(run["revision"], json!(rev1));
    crons::wait_containers(&w, &run_id, 1, 30).await;
    w.set_tag("docker.io/fixture/rp:1", &b);
    let up = api.cron_refresh(declared("c2", "2")).await.ok();
    let rev2 = rev(&up);
    assert!(rev2 > rev1, "{up}");
    assert!(
        up["changes"][0]["diff"]
            .to_string()
            .contains("resolved_images"),
        "the refresh took digest B: {up}"
    );
    let done = api.wait_terminal(&run_id, 120).await;
    let cs = crons::run_containers(&w, &run_id);
    let mut bad: Vec<String> = Vec::new();
    if done["revision"] != json!(rev1) {
        bad.push(format!("the run reports revision {}", done["revision"]));
    }
    if cs.len() != 3 {
        bad.push(format!("{} attempts, not three: {done}", cs.len()));
    }
    for c in &cs {
        let at = crons::attempt_of(c);
        if !c.spec.image.0.contains(&a) || c.spec.image.0.contains(&b) {
            bad.push(format!("attempt {at} ran image {}", c.spec.image.0));
        }
        if command_of(c) != vec!["c1".to_string()] {
            bad.push(format!("attempt {at} ran command {:?}", command_of(c)));
        }
        if c.spec.env.get("X").map(String::as_str) != Some("1") {
            bad.push(format!("attempt {at} had env X={:?}", c.spec.env.get("X")));
        }
    }
    assert!(
        bad.is_empty(),
        "attempts left the revision and digest the run was created with: {bad:#?}"
    );
    // A run created after the redeploy takes the new declaration.
    let run2 = api.trigger_ok("rp").await;
    let run2_id = run2["id"].as_str().unwrap().to_string();
    assert_eq!(run2["revision"], json!(rev2));
    api.wait_terminal(&run2_id, 120).await;
    let cs2 = crons::run_containers(&w, &run2_id);
    assert_eq!(cs2.len(), 3, "retries=2 of the new revision");
    for c in &cs2 {
        assert!(c.spec.image.0.contains(&b), "{}", c.spec.image.0);
        assert_eq!(command_of(c), vec!["c2".to_string()]);
        assert_eq!(c.spec.env.get("X").map(String::as_str), Some("2"));
    }
    assert_eq!(api.run_get(&run2_id).await.json["revision"], json!(rev2));
    f.shutdown().await;
}

/// COR-217 (retry settings): a manual run of a cron with `retries=2` whose attempts all fail;
/// after the first attempt the cron is redeployed with `retries=0`. The run keeps the retry
/// settings of the revision it was created with: three attempts, no more and no fewer, and it
/// reports the revision of its creation. Negative control: a run triggered after the redeploy
/// makes one attempt (`retries=0` of the new revision), so the redeploy was in force.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor217_retries_of_a_run_keep_the_revisions_retry_count() {
    let _g = gd::gate().await;
    let f = crons::Fleet::single().await;
    let api = f.api();
    let w = f.world();
    crons::exit_when(&w, "rr", 1, ms(2_500));
    let original = || crons::cron_json("rr").retries(2).timeout_ms(60_000);
    let rev1 = rev(&api.cron_deploy(original()).await);
    let run = api.trigger_ok("rr").await;
    let run_id = run["id"].as_str().unwrap().to_string();
    crons::wait_containers(&w, &run_id, 1, 30).await;
    let rev2 = rev(&api.cron_deploy(original().retries(0)).await);
    assert!(rev2 > rev1);
    let done = api.wait_terminal(&run_id, 120).await;
    assert_eq!(done["revision"], json!(rev1), "{done}");
    assert_eq!(
        done["attempt"],
        json!(3),
        "retries of the revision at the trigger: {done}"
    );
    assert_eq!(crons::run_containers(&w, &run_id).len(), 3, "{done}");
    let run2 = api.trigger_ok("rr").await;
    let run2_id = run2["id"].as_str().unwrap().to_string();
    assert_eq!(run2["revision"], json!(rev2));
    api.wait_terminal(&run2_id, 60).await;
    assert_eq!(
        crons::run_containers(&w, &run2_id).len(),
        1,
        "retries=0 of the new revision"
    );
    f.shutdown().await;
}

/// COR-217 (timeout): a manual run whose attempt takes 6 s of a cron with a 30 s timeout; while
/// it runs the cron is redeployed with a 2 s timeout. The run keeps the timeout of its revision
/// and `succeeds` at revision of its creation. Negative control: a run triggered after the
/// redeploy does not succeed (it is cut off at 2 s), so the redeploy was in force.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor217_a_run_keeps_the_timeout_of_the_revision_it_was_created_with() {
    let _g = gd::gate().await;
    let f = crons::Fleet::single().await;
    let api = f.api();
    let w = f.world();
    crons::exit_when(&w, "rt", 0, ms(6_000));
    let original = || crons::cron_json("rt").retries(0).timeout_ms(30_000);
    let rev1 = rev(&api.cron_deploy(original()).await);
    let run = api.trigger_ok("rt").await;
    let run_id = run["id"].as_str().unwrap().to_string();
    crons::wait_containers(&w, &run_id, 1, 30).await;
    let rev2 = rev(&api.cron_deploy(original().timeout_ms(2_000)).await);
    assert!(rev2 > rev1);
    let done = api.wait_terminal(&run_id, 60).await;
    assert_eq!(done["revision"], json!(rev1), "{done}");
    assert_eq!(done["state"], json!("succeeded"), "{done}");
    let run2 = api.trigger_ok("rt").await;
    let run2_id = run2["id"].as_str().unwrap().to_string();
    let done2 = api.wait_terminal(&run2_id, 60).await;
    assert_ne!(
        done2["state"],
        json!("succeeded"),
        "negative control: the new 2 s timeout is in force: {done2}"
    );
    f.shutdown().await;
}

/// COR-217, the scheduled run that waits for room: an every-minute cron needs 4 cores on a
/// machine with 1, so the run of its first occurrence stays `pending`. While it waits, the cron
/// is redeployed with another command and env and the tag is moved and refreshed; then a machine
/// with room joins. The delayed run starts with the first command, the first env and digest A
/// and reports the revision of its creation; a run triggered afterwards uses the new command and
/// digest B and the newer revision. Takes about 70 s (the wait for the minute boundary).
/// Negative control: the later run proves the redeploy is in force.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor217_a_scheduled_run_delayed_for_room_keeps_its_revision_and_digest() {
    let _g = gd::gate().await;
    let mut f = crons::Fleet::exact(vec![crons::Spec::exact(1.0, 2048, 50)], 1).await;
    let api = f.api();
    let w = f.world();
    let a = digest(0xc3);
    let b = digest(0xd4);
    w.set_tag("docker.io/fixture/late:1", &a);
    crons::exit_when(&w, "late", 0, ms(300));
    let declared = |cmd: &str, x: &str| {
        crons::cron_json("late")
            .cpu(4.0)
            .schedule("* * * * *")
            .command(&[cmd])
            .env("X", x)
    };
    let rev1 = rev(&api.cron_deploy(declared("c1", "1")).await);
    let first = wait_until(
        secs(130),
        "the run of the first occurrence exists",
        || async { api.runs_of("late").await.into_iter().next() },
    )
    .await;
    let run_id = first["id"].as_str().unwrap().to_string();
    assert_eq!(
        first["state"],
        json!("pending"),
        "no room for 4 cores: {first}"
    );
    assert_eq!(first["revision"], json!(rev1));
    assert!(crons::run_containers(&w, &run_id).is_empty());
    w.set_tag("docker.io/fixture/late:1", &b);
    let up = api.cron_refresh(declared("c2", "2")).await.ok();
    let rev2 = rev(&up);
    assert!(rev2 > rev1, "{up}");
    f.add_worker(crons::Spec::exact(8.0, 8192, 50)).await;
    api.wait_run(&run_id, "succeeded", 60).await;
    let cs = crons::run_containers(&w, &run_id);
    let mut bad: Vec<String> = Vec::new();
    if cs.len() != 1 {
        bad.push(format!("{} attempts, not one", cs.len()));
    }
    for c in &cs {
        if !c.spec.image.0.contains(&a) {
            bad.push(format!("ran image {}", c.spec.image.0));
        }
        if command_of(c) != vec!["c1".to_string()] {
            bad.push(format!("ran command {:?}", command_of(c)));
        }
        if c.spec.env.get("X").map(String::as_str) != Some("1") {
            bad.push(format!("had env X={:?}", c.spec.env.get("X")));
        }
    }
    let reported = api.run_get(&run_id).await.json["revision"].clone();
    if reported != json!(rev1) {
        bad.push(format!("reports revision {reported}, created at {rev1}"));
    }
    assert!(
        bad.is_empty(),
        "the delayed run left the revision and digest it was created with: {bad:#?}"
    );
    let later = api.trigger_ok("late").await;
    let later_id = later["id"].as_str().unwrap().to_string();
    assert_eq!(later["revision"], json!(rev2));
    api.wait_terminal(&later_id, 60).await;
    let cl = crons::run_containers(&w, &later_id);
    assert!(cl[0].spec.image.0.contains(&b), "{}", cl[0].spec.image.0);
    assert_eq!(command_of(&cl[0]), vec!["c2".to_string()]);
    f.shutdown().await;
}

// ═════════════════════════════════ COR-218 ═════════════════════════════════

const HOOK_KEY: &str = "gap-hook-key";
const HOOK_SECRET: &str = "whsec-gap-218-signing-secret";

/// COR-218 on a 3-controller cluster with a scripted receiver and a leader kill in the middle:
/// three webhooks (`volume.*`, `machine.idle`, `run.started`) on one receiver; 50 events of eight
/// types (two `volume.*` types, `machine.idle`, `run.started`, `capacity.needed`, `route.ready`,
/// `app.created`, `pod.ready`) are committed, the leader is killed after the 25th and the rest
/// goes through the new leader. The receiver answers the first attempt of about four events in
/// five with a 500, a dropped connection, a 503 or silence past the daemon's 3 s timeout (the
/// second attempt of some is a dropped connection), then 200. Expected per webhook: the set of
/// `Event.id`s received equals the committed events that match its patterns (0 missing, 0
/// extra: `volumes.x`-style neighbours and the other types never arrive), the id in the header
/// is the id in the body, every attempt of an id carries byte-identical bytes, the first
/// deliveries follow commit order, no signing secret is in a body, and the delivery log ends
/// `delivered` for all; over the three webhooks at least ten events needed two or more attempts.
/// Negative control: the same check counts the attempts, so a build that gives each attempt a new
/// id fails the identical-id check, and a webhook that got an event of another type fails the set
/// equality. Not shown here: the leader dying between a successful send and the cursor commit
/// (50 seeds), which needs a hook inside the daemon.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor218_patterns_ids_and_bytes_hold_through_failures_dropped_connections_and_a_leader_kill()
{
    let _g = gd::gate().await;
    let mut env = cw::Env::new(3, 3, Some(cw::hooks)).await;
    let hook = gd::Hook::start(|_path, id, attempt| match (id % 5, attempt) {
        (0, 1) => Do::Status(500),
        (0, 2) => Do::Drop,
        (1, 1) => Do::Drop,
        (2, 1) if id % 2 == 0 => Do::Stall,
        (2, 1) => Do::Status(503),
        (3, 1) => Do::Status(502),
        _ => Do::Status(200),
    })
    .await;
    let api = env.api();
    api.secret_put(HOOK_KEY, HOOK_SECRET).await.ok();
    let hooks: [(&str, Vec<&str>); 3] = [
        ("wv", vec!["volume.*"]),
        ("wm", vec!["machine.idle"]),
        ("wx", vec!["run.started"]),
    ];
    for (name, pats) in &hooks {
        api.wh_put(cw::wh_json(
            name,
            &hook.url_at(&format!("/{name}")),
            pats,
            HOOK_KEY,
        ))
        .await
        .ok();
    }
    let head = api.event_head().await;
    let kinds = [
        "volume.create",
        "volume.attach",
        "route.ready",
        "run.started",
        "machine.idle",
        "capacity.needed",
        "app.created",
        "pod.ready",
    ];
    for n in 0..50usize {
        if n == 25 {
            let leader = env.c.leader().await;
            env.c.kill(leader).await;
        }
        support::v2_secrets_events::inject(&env.c, kinds[n % kinds.len()], json!({"n": n})).await;
    }
    let api = env.api();
    let mut multi = 0;
    for (name, pats) in &hooks {
        // The daemon may commit matching events of its own (a machine going idle): ask again
        // until the set of matching events no longer grows while the delivery is being waited for.
        let want = loop {
            let events = api.events_all(&[]).await;
            let want = cw::matching_ids(&events, pats, head);
            assert!(
                !want.is_empty(),
                "{name}: the test committed matching events"
            );
            cw::wait_delivered(&api, name, &want, secs(180)).await;
            tokio::time::sleep(secs(1)).await;
            if cw::matching_ids(&api.events_all(&[]).await, pats, head) == want {
                break want;
            }
        };
        let path = format!("/{name}");
        let got: Vec<gd::Got> = hook.got().into_iter().filter(|g| g.path == path).collect();
        let delivered: BTreeSet<u64> = got.iter().filter_map(|g| g.event_id).collect();
        assert_eq!(
            delivered,
            want.iter().copied().collect::<BTreeSet<_>>(),
            "{name}: the ids received are the committed matching events"
        );
        let mut first_seen = Vec::new();
        for id in &delivered {
            let attempts: Vec<&gd::Got> = got.iter().filter(|g| g.event_id == Some(*id)).collect();
            let body0: Value = serde_json::from_slice(&attempts[0].body).expect("JSON body");
            assert_eq!(body0["id"], json!(id), "{name}: header id and body id");
            let ty = body0["type"].as_str().unwrap_or("");
            assert!(
                pats.iter().any(|p| cw::pattern_matches(p, ty)),
                "{name}: an event of type {ty}"
            );
            for a in &attempts {
                assert_eq!(
                    a.body, attempts[0].body,
                    "{name}: event {id}: attempt {} differs",
                    a.attempt
                );
                assert!(
                    !String::from_utf8_lossy(&a.body).contains(HOOK_SECRET),
                    "the signing secret is in a body"
                );
            }
            if attempts.len() >= 2 {
                multi += 1;
            }
        }
        for g in &got {
            if let Some(id) = g.event_id {
                if !first_seen.contains(&id) {
                    first_seen.push(id);
                }
            }
        }
        assert!(
            first_seen.windows(2).all(|w| w[0] < w[1]),
            "{name}: first deliveries out of commit order: {first_seen:?}"
        );
        let log = api.wh_deliveries(name).await;
        for id in &want {
            assert_eq!(
                cw::delivery_of(&log, *id).map(|d| d["state"].clone()),
                Some(json!("delivered")),
                "{name}: event {id}"
            );
        }
    }
    assert!(
        multi >= 10,
        "only {multi} events needed two or more attempts"
    );
    let outcomes: BTreeSet<String> = hook.got().iter().map(|g| format!("{:?}", g.did)).collect();
    assert!(
        outcomes.iter().any(|o| o == "Drop")
            && outcomes.iter().any(|o| o.starts_with("Status(500")),
        "the script's failures happened: {outcomes:?}"
    );
    env.shutdown().await;
}

// ═════════════════════════════════ CON-201 ═════════════════════════════════

/// The comparable state of the apps: revision, every app, the ids of the `app.*` events.
async fn snap(v: &V2) -> (u64, Vec<Value>, Vec<u64>) {
    snap_from(v, 0).await
}

/// [`snap`] with the events after `cursor` only (a long run keeps its cost per round constant).
async fn snap_from(v: &V2, cursor: u64) -> (u64, Vec<Value>, Vec<u64>) {
    let events: Vec<u64> = v
        .events_after(cursor, &["app.*"])
        .await
        .iter()
        .map(|e| e["id"].as_u64().unwrap())
        .collect();
    (v.revision().await, v.list_apps().await, events)
}

fn con201_ids(apps: Vec<Value>) -> BTreeSet<String> {
    apps.iter()
        .map(|a| a["id"].as_str().unwrap().to_string())
        .collect()
}

/// A declaration with `scale` 0 that differs from every earlier one of the same name (the label
/// `round`), so a commit of it always advances the revision. The names of a seed are a bounded
/// pool; the labels keep every commit a change.
fn con201_app(name: &str, round: &str) -> Value {
    small(name).scale(0).label("round", round).build()
}

/// One race round of CON-201 (1): 8 clients, each through another of the five controllers after a
/// seeded delay of 0 to 14 ms, a mix of three 3-app batches, three single deploys, a remove of
/// `vic` and a deploy that changes `vic`'s label, all with `If-Match: R`. Exactly one succeeds,
/// the other seven are `conflict`, the revision is R+1, the apps are those before plus the
/// winner's change alone and no `app.*` event names a loser's app.
async fn con201_race(vs: &[V2], seed: u64, round: usize) {
    let lead = &vs[0];
    let vic = format!("vic{seed}");
    let tag = format!("{seed}-{round}");
    lead.deploy(cold(&vic)).await.ok();
    let r = lead.revision().await;
    let apps0 = con201_ids(lead.list_apps().await);
    let last_event = lead.event_head().await;
    let mut rng = Rng::new(seed * 1_000_003 + round as u64);
    let plan: Vec<(usize, u64)> = (0..8)
        .map(|k| (((seed as usize) + round + k) % 5, rng.below(15)))
        .collect();
    let names: Vec<Vec<String>> = (0..8)
        .map(|k| match k {
            0 | 1 | 7 => (0..3).map(|j| format!("w{seed}k{k}n{j}")).collect(),
            2..=4 => vec![format!("w{seed}k{k}")],
            _ => vec![vic.clone()],
        })
        .collect();
    let resps = concurrently(8, |k| {
        let v = vs[plan[k].0].clone();
        let delay = plan[k].1;
        let names = names[k].clone();
        let vic = vic.clone();
        let tag = tag.clone();
        async move {
            tokio::time::sleep(ms(delay)).await;
            match k {
                0 | 1 | 7 => {
                    let apps: Vec<Value> = names.iter().map(|n| con201_app(n, &tag)).collect();
                    v.call("POST", "/v2/apps:deploy")
                        .if_match(r)
                        .json(json!({ "apps": apps }))
                        .send()
                        .await
                }
                2..=4 => {
                    v.call("PUT", &format!("/v2/apps/{}", enc(&names[0])))
                        .if_match(r)
                        .json(con201_app(&names[0], &tag))
                        .send()
                        .await
                }
                5 => {
                    v.call("DELETE", &format!("/v2/apps/{}", enc(&vic)))
                        .if_match(r)
                        .send()
                        .await
                }
                _ => {
                    v.call("PUT", &format!("/v2/apps/{}", enc(&vic)))
                        .if_match(r)
                        .json(
                            small(&vic)
                                .scale(0)
                                .label("k", "6")
                                .label("round", &tag)
                                .build(),
                        )
                        .send()
                        .await
                }
            }
        }
    })
    .await;
    let winners: Vec<usize> = (0..8).filter(|k| resps[*k].status == 200).collect();
    assert_eq!(
        winners.len(),
        1,
        "seed {seed} round {round}: one success: {:?}",
        resps.iter().map(class).collect::<Vec<_>>()
    );
    for (k, r) in resps.iter().enumerate() {
        if k != winners[0] {
            r.expect_error(409, "conflict");
        }
    }
    assert_eq!(lead.revision().await, r + 1, "seed {seed} round {round}");
    let w = winners[0];
    let mut want = apps0.clone();
    if w == 5 {
        want.remove(&vic);
    } else {
        want.extend(names[w].iter().cloned());
    }
    assert_eq!(
        con201_ids(lead.list_apps().await),
        want,
        "seed {seed} round {round}: the winner's change alone"
    );
    let winner_names: BTreeSet<&String> = names[w].iter().collect();
    let new_events = lead.events_after(last_event, &["app.*"]).await;
    for (k, ns) in names.iter().enumerate() {
        if k == w {
            continue;
        }
        for n in ns.iter().filter(|n| !winner_names.contains(n)) {
            assert!(
                !new_events
                    .iter()
                    .any(|e| e.to_string().contains(&format!("\"{n}\""))),
                "seed {seed} round {round}: an event names {n} of the losing client {k}"
            );
        }
    }
    assert!(
        !new_events.is_empty(),
        "seed {seed} round {round}: the winner's commit emitted events"
    );
}

/// The round count of CON-201 on one controller set: `races` race rounds, then `inter` rounds
/// (half with another writer's change of another app, half with a stop and a start).
async fn con201_seeds(part: usize) {
    let seeds = gd::seeds(part, 4, 20, 20);
    let races = gd::count(1, 1000);
    let inter = gd::count(10, 200);
    let _g = gd::gate().await;
    let f = crons::Fleet::new(5, 5).await;
    let vs: Vec<V2> = (0..5).map(|i| f.v2(i)).collect();
    let leader = f.leader().await;
    let lead = vs[leader].clone();
    // The leader is the first entry node (vs[0]); the plan of a round uses all five.
    let mut vs = vs;
    vs.rotate_left(leader);
    for &seed in &seeds {
        for round in 0..races {
            con201_race(&vs, seed, round).await;
        }
        // (3) Writers in between: the other writer commits a change of another app (labels or
        // cpu) between the read of R and the write at R: the write is `conflict`, nothing changes.
        let oth = format!("oth{seed}");
        lead.deploy(cold(&oth)).await.ok();
        for n in 0..inter / 2 {
            let (e1, e2) = ((n + seed as usize) % 5, (n + seed as usize + 2) % 5);
            let r = lead.revision().await;
            let mut other = small(&oth).scale(0).label("n", &n.to_string());
            if n % 2 == 1 {
                other = other.cpu(0.06);
            }
            let d = vs[e2].deploy(other).await.ok();
            assert_eq!(
                rev(&d),
                r + 1,
                "seed {seed} round {n}: the other writer changed another app: {d}"
            );
            let head = lead.event_head().await;
            let before = snap_from(&lead, head).await;
            deploy_if_match(&vs[e1], con201_app(&format!("m{seed}x{}", n % 8), "c"), r)
                .await
                .expect_error(409, "conflict");
            assert_eq!(
                snap_from(&lead, head).await,
                before,
                "seed {seed} round {n}: a stale write changed the state"
            );
        }
        // A stop and a start of another app between read and write leave the revision at R and
        // the write commits.
        for n in inter / 2..inter {
            let (e1, e2) = ((n + seed as usize) % 5, (n + seed as usize + 2) % 5);
            let r = lead.revision().await;
            vs[e2].app_action(&oth, "stop").await.ok();
            vs[e2].app_action(&oth, "start").await.ok();
            assert_eq!(
                lead.revision().await,
                r,
                "seed {seed} round {n}: a stop and a start moved the revision"
            );
            let d = deploy_if_match(
                &vs[e1],
                con201_app(&format!("n{seed}x{}", n % 8), &n.to_string()),
                r,
            )
            .await
            .ok();
            assert_eq!(
                rev(&d),
                r + 1,
                "seed {seed} round {n}: the write at R still commits: {d}"
            );
        }
    }
    // Negative control: with no If-Match all eight commit (a build that checked the revision in
    // the client would show 2 successes in a seed; here the unchecked call commits every write, so
    // the assertions above can fail).
    let r = lead.revision().await;
    let resps = concurrently(8, |k| {
        let v = vs[k % 5].clone();
        async move { v.deploy(cold(&format!("free{part}x{k}"))).await }
    })
    .await;
    assert!(
        resps.iter().all(|r| r.status == 200),
        "{:?}",
        resps.iter().map(class).collect::<Vec<_>>()
    );
    assert_eq!(lead.revision().await, r + 8);

    // (2) Sequential: R-1 and R-5 conflict and change nothing; the current revision commits.
    let r = lead.revision().await;
    let before = snap(&lead).await;
    for stale in [r - 1, r - 5] {
        deploy_if_match(&vs[3], cold(&format!("seq{part}")), stale)
            .await
            .expect_error(409, "conflict");
        assert_eq!(
            snap(&lead).await,
            before,
            "a stale revision {stale} changed the state"
        );
    }
    let d = deploy_if_match(&vs[4], cold(&format!("seq{part}")), r)
        .await
        .ok();
    assert_eq!((action(&d), rev(&d)), ("created", r + 1), "{d}");
    f.shutdown().await;
}

/// CON-201 on 3 voters plus 2 standby controllers as entry nodes. The record's counts are 20
/// seeds, 8 clients per seed, 1,000 rounds per seed and 200 interleaved rounds per seed; the
/// default is 20 seeds with 1 race round and 10 interleaved rounds each, `NCA_FULL=1` runs 1,000
/// race rounds and 200 interleaved rounds per seed. The seeds are dealt over four parts
/// (`..._part_a` to `_d`, five seeds each, about 15 min each at full counts; estimate 175 s per
/// seed at the full count).
///
/// (1) Per race round: 8 clients, each through another controller (all five are used), each after
/// a seeded delay of 0 to 14 ms, a mix of three 3-app batches, three single deploys, a remove of
/// an app and a deploy that changes that app's label, all with `If-Match: R`: exactly 1 success
/// and 7 `conflict`, the cluster revision is R+1, the apps are those before plus the winner's
/// change alone (no app of a losing batch exists) and no `app.*` event names a loser's app.
/// Negative control: one more round with no `If-Match` commits all 8 writes. (2) A deploy with
/// `If-Match` R-1 and R-5 is `conflict` and leaves the state as it is; the current revision
/// commits. (3) Per seed, `inter/2` rounds in which another controller commits a deploy that
/// changes the labels or the cpu of another app between the read of R and the write: the write
/// gets `conflict` and nothing changes; `inter/2` rounds in which a stop and a start of that app
/// come between: the revision stays R and the write commits. The autoscaler decision between read
/// and write is IDM-301's test, the live 200 rounds of 4 clients are not run here, and "no
/// handler writes back a whole declaration it read earlier" has no test of its own.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn con201_seeds_part_a() {
    con201_seeds(0).await;
}

/// CON-201, seeds 1, 5, 9, 13, 17 (see `con201_seeds_part_a`).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn con201_seeds_part_b() {
    con201_seeds(1).await;
}

/// CON-201, seeds 2, 6, 10, 14, 18 (see `con201_seeds_part_a`).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn con201_seeds_part_c() {
    con201_seeds(2).await;
}

/// CON-201, seeds 3, 7, 11, 15, 19 (see `con201_seeds_part_a`).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn con201_seeds_part_d() {
    con201_seeds(3).await;
}

// ═════════════════════════════════ COR-216 and COR-205 (crons, simulated clock) ═════════════════════════════════

const DAY: i64 = 86_400_000;

/// The scheduled times of `cron` in a set from `simulated_occurrences`, ascending.
fn times_of(got: &BTreeSet<(String, i64)>, cron: &str) -> Vec<i64> {
    let key = format!("_crons/{cron}");
    got.iter()
        .filter(|(k, _)| *k == key)
        .map(|(_, t)| *t)
        .collect()
}

/// COR-216 (1), (2), (3), (6) on the daemon's own cron pass at a simulated leader clock over the
/// committed declarations of a real cluster (the method of `review_job_clock.rs`; the committed
/// state, including the resume cursor a change sets, is the real one): a `5m` cron deployed at
/// an arbitrary millisecond, redeployed identically and again with a changed timeout, fires at 288
/// consecutive multiples of 300 s over the next 24 hours; `1d` fires at 00:00 UTC; a `5m` cron
/// changed to `7m` fires only at multiples of 420 s, the first after the change, none of the
/// 5-minute grid; a cron with `schedule=None` fires never. Negative control: the `5m` and `7m`
/// crons differ in count (288 against 205 or 206) and the `5m` times are not multiples of 420 s,
/// so a build that anchors an interval at its deploy time (not a multiple of its length) or that
/// keeps the old grid after a change fails. Not shown here: the real-time first attempt within the
/// pass interval plus 5 s (v2_crons.rs `scheduled_runs_start_at_each_occurrence_on_the_epoch_grid`).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor216_interval_occurrences_stay_on_the_epoch_grid_through_redeploys_and_a_change() {
    let _g = gd::gate().await;
    let f = crons::Fleet::single().await;
    let api = f.api();
    let first = api
        .cron_deploy(crons::cron_json("five").schedule("5m"))
        .await;
    assert_eq!(action(&first), "created");
    let same = api
        .cron_deploy(crons::cron_json("five").schedule("5m"))
        .await;
    assert_eq!(action(&same), "unchanged", "{same}");
    tokio::time::sleep(ms(37)).await;
    let timeout = api
        .cron_deploy(crons::cron_json("five").schedule("5m").timeout_ms(30_000))
        .await;
    assert_eq!(action(&timeout), "updated", "{timeout}");
    api.cron_deploy(crons::cron_json("day").schedule("1d"))
        .await;
    api.cron_deploy(crons::cron_json("none")).await;
    api.cron_deploy(crons::cron_json("six").schedule("5m"))
        .await;
    let seven = api
        .cron_deploy(crons::cron_json("six").schedule("7m"))
        .await;
    assert_eq!(action(&seven), "updated", "{seven}");
    let from = crons::now();
    let to = from + DAY;
    let got = crons::simulated_occurrences(&f.c, 0, from, to, crons::MINUTE);
    let five = times_of(&got, "five");
    assert_eq!(five.len(), 288, "24 hours of 5 minutes");
    assert!(
        five.iter().all(|t| t % 300_000 == 0),
        "a time off the grid: {five:?}"
    );
    assert!(
        five.windows(2).all(|w| w[1] - w[0] == 300_000),
        "a gap or a double: {five:?}"
    );
    assert!(five[0] > from && five[0] - from <= 300_000);
    let day = times_of(&got, "day");
    assert_eq!(day.len(), 1, "one 00:00 UTC in 24 hours: {day:?}");
    assert!(day.iter().all(|t| t % DAY == 0), "{day:?}");
    assert!(
        times_of(&got, "none").is_empty(),
        "a cron with no schedule fired"
    );
    let six = times_of(&got, "six");
    assert!(
        (205..=206).contains(&six.len()),
        "24 hours of 7 minutes: {}",
        six.len()
    );
    assert!(
        six.iter().all(|t| t % 420_000 == 0),
        "a time off the 7-minute grid: {six:?}"
    );
    assert!(six.windows(2).all(|w| w[1] - w[0] == 420_000), "{six:?}");
    assert!(
        six[0] > from && six[0] - from <= 420_000,
        "the first run after the change"
    );
    assert!(
        five.iter().any(|t| t % 420_000 != 0),
        "negative control: the 5-minute times are not 7-minute times"
    );
    assert_ne!(five.len(), six.len());
    f.shutdown().await;
}

/// COR-205 (2) with three scheduled occurrences, an identical and a changed-timeout redeploy, and
/// a `resume`, on the simulated leader clock: a `5m` cron is paused; an identical deploy is
/// `unchanged` (no revision) and a deploy with another timeout is `updated` (one revision); over
/// the next 16 minutes (three or four 5-minute marks) the cron pass proposes no occurrence for
/// it, while the unpaused twin gets every mark (negative control); after `resume` the next 16
/// minutes hold exactly the marks after the resume, the first of them the next mark and none from
/// the paused interval. The stop flag of an app (1) is `v2_deploy.rs` `stop_keeps_the_declaration...`.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor205_a_paused_cron_stays_paused_through_redeploys_and_resume_fires_only_what_follows() {
    let _g = gd::gate().await;
    let f = crons::Fleet::single().await;
    let api = f.api();
    api.cron_deploy(crons::cron_json("pz").schedule("5m")).await;
    api.cron_deploy(crons::cron_json("pu").schedule("5m")).await;
    assert_eq!(api.cron_action("pz", "pause").await.ok(), json!({}));
    let r0 = api.revision().await;
    let same = api.cron_deploy(crons::cron_json("pz").schedule("5m")).await;
    assert_eq!((action(&same), rev(&same)), ("unchanged", r0), "{same}");
    let changed = api
        .cron_deploy(crons::cron_json("pz").schedule("5m").timeout_ms(45_000))
        .await;
    assert_eq!(
        (action(&changed), rev(&changed)),
        ("updated", r0 + 1),
        "{changed}"
    );
    let from = crons::now();
    let to = from + 16 * crons::MINUTE;
    let got = crons::simulated_occurrences(&f.c, 0, from, to, crons::MINUTE);
    assert!(
        times_of(&got, "pz").is_empty(),
        "a paused cron fired: {:?}",
        times_of(&got, "pz")
    );
    let marks = times_of(&got, "pu");
    assert!(
        (3..=4).contains(&marks.len()),
        "the unpaused twin fired at every mark: {marks:?}"
    );
    assert_eq!(api.cron_action("pz", "resume").await.ok(), json!({}));
    let from2 = crons::now();
    let to2 = from2 + 16 * crons::MINUTE;
    let got2 = crons::simulated_occurrences(&f.c, 0, from2, to2, crons::MINUTE);
    let after = times_of(&got2, "pz");
    let want: Vec<i64> = ((from2 / 300_000 + 1)..=(to2 / 300_000))
        .map(|n| n * 300_000)
        .collect();
    assert_eq!(
        after, want,
        "after resume: the marks after the resume and no earlier one"
    );
    f.shutdown().await;
}

// ═════════════════════════════════ COR-204 ═════════════════════════════════

/// COR-204 (an autoscaled app): a rollback is a deploy of an old declaration, so the autoscaled
/// count ends inside the restored bounds, read right after the answer. r1 `1..3` (count 1), r2
/// `4..6` (count 4), r3 `1..8` (count 4, kept): rollback to r1 gives 3 (above the restored max:
/// clamped to it, neither `min` nor `max` of the newer declaration), rollback to r3 keeps 3
/// (inside `1..8`), rollback to r2 gives 4 (below the restored min: raised to it). Negative
/// control: the four counts differ, so a build that resets the count to `min` (1, 1, 4) or keeps
/// it unclamped (4, 3, 3) fails one of them.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor204_a_rollback_keeps_an_autoscaled_count_inside_the_restored_bounds() {
    let _g = gd::gate().await;
    let slot = gd::slot();
    let (mut c, v2) = one(slot.id()).await;
    let a = |min: u32, max: u32| small("au").autoscale(min, max);
    let desired = |v2: V2| async move {
        v2.app_status("au").await.ok()["desired_pods"]
            .as_u64()
            .unwrap()
    };
    let r1 = rev(&v2.deploy(a(1, 3)).await.ok());
    assert_eq!(
        desired(v2.clone()).await,
        1,
        "an autoscaled app starts at its min"
    );
    let r2 = rev(&v2.deploy(a(4, 6)).await.ok());
    assert_eq!(
        desired(v2.clone()).await,
        4,
        "below the new min: raised to it"
    );
    let r3 = rev(&v2.deploy(a(1, 8)).await.ok());
    assert_eq!(desired(v2.clone()).await, 4, "inside the new bounds: kept");
    let back1 = rollback(&v2, "au", r1).await.ok();
    assert_eq!(
        desired(v2.clone()).await,
        3,
        "rollback to r1 (1..3): clamped to 3"
    );
    let back3 = rollback(&v2, "au", r3).await.ok();
    assert!(rev(&back3) > rev(&back1), "{back3}");
    assert_eq!(desired(v2.clone()).await, 3, "rollback to r3 (1..8): kept");
    rollback(&v2, "au", r2).await.ok();
    assert_eq!(
        desired(v2.clone()).await,
        4,
        "rollback to r2 (4..6): raised to 4"
    );
    c.shutdown_all().await;
}

// ═════════════════════════════════ COR-207 ═════════════════════════════════

/// COR-207 (1): 20 batches of 10 new apps (each through another controller) while three readers,
/// one per controller, list the apps every 10 ms: every observation holds 0 or all 10 apps of
/// each batch, each batch is one revision (the revision after it is the one before plus one, the
/// Deployment is `kind: "batch"` with a `create` change for each of the ten apps), and the last
/// observation of each reader holds all 200 apps (control: the readers saw the batches at all).
/// The leader's committed entry count for the deploy is read from the harness
/// (`RaftHandle::fixture_committed_deploy_entries`, feature `integration-faults`) before and
/// after each batch call and rises by exactly 1; a leader change between the two reads fails the
/// test loudly (the count is per node, in memory), it is never compared across two nodes.
/// In-test control (decision 73, the record's "a build that commits the apps one by one"): after
/// the batches, ten more apps deployed one call each raise the same counter by 10 and the
/// revision by 10, so the counter and the assertion tell a batch from ten single deploys.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor207_twenty_batches_of_ten_are_each_one_revision_and_never_seen_half_applied() {
    let _g = gd::gate().await;
    let slot = gd::slot();
    let (mut c, vs) = three(slot.id()).await;
    let stop = Arc::new(AtomicBool::new(false));
    let readers: Vec<_> = (0..3)
        .map(|i| {
            let v = vs[i].clone();
            let stop = stop.clone();
            tokio::spawn(async move {
                let mut samples = 0usize;
                let mut bad = Vec::new();
                loop {
                    let done = stop.load(Ordering::SeqCst);
                    let ids: Vec<String> = v
                        .list_apps()
                        .await
                        .iter()
                        .map(|a| a["id"].as_str().unwrap_or("").to_string())
                        .collect();
                    let mut per: BTreeMap<String, usize> = BTreeMap::new();
                    for id in &ids {
                        if let Some((p, _)) = id.split_once('-') {
                            *per.entry(p.to_string()).or_default() += 1;
                        }
                    }
                    for (p, n) in &per {
                        if *n != 10 {
                            bad.push(format!("{p}: {n} apps"));
                        }
                    }
                    let last = ids.len();
                    samples += 1;
                    if done {
                        return (samples, bad, last);
                    }
                    tokio::time::sleep(ms(10)).await;
                }
            })
        })
        .collect();
    let mut r = vs[0].revision().await;
    for b in 0..20usize {
        let apps: Vec<Value> = (0..10).map(|i| cold(&format!("b{b}-{i}"))).collect();
        let leader = c.leader().await;
        let entries_before = c.nodes[leader]
            .cluster()
            .raft
            .as_ref()
            .expect("the leader runs raft")
            .fixture_committed_deploy_entries();
        let d = vs[b % 3].deploy_batch(apps).await.ok();
        let leader_after = c.leader().await;
        assert_eq!(
            leader_after, leader,
            "batch {b}: the leader changed from node {leader} to node {leader_after} during the \
             call; the committed entry count is per node and cannot be compared across two"
        );
        let entries = c.nodes[leader]
            .cluster()
            .raft
            .as_ref()
            .expect("the leader runs raft")
            .fixture_committed_deploy_entries()
            - entries_before;
        assert_eq!(
            entries, 1,
            "batch {b}: the leader (node {leader}) committed {entries} deploy entries for the batch"
        );
        assert_eq!(d["kind"], json!("batch"), "{d}");
        assert_eq!(rev(&d), r + 1, "batch {b} is one revision");
        r += 1;
        assert_eq!(
            changes(&d)
                .iter()
                .filter(|c| c["action"] == "create" && c["kind"] == "app")
                .count(),
            10,
            "{d}"
        );
    }
    stop.store(true, Ordering::SeqCst);
    for h in readers {
        let (samples, bad, last) = h.await.expect("reader");
        assert!(samples >= 10, "the reader hardly ran: {samples}");
        assert!(bad.is_empty(), "half a batch observed: {bad:?}");
        assert_eq!(last, 200, "the last observation holds every batch");
    }
    // control: the same ten apps, one call each, are ten committed deploy entries and ten
    // revisions (the readers are done: ten single deploys are not a batch for them to check)
    let leader = c.leader().await;
    let raft = c.nodes[leader].cluster().raft.as_ref().unwrap();
    let (entries_before, revision_before) = (
        raft.fixture_committed_deploy_entries(),
        vs[0].revision().await,
    );
    for i in 0..10usize {
        let d = vs[i % 3].deploy(cold(&format!("one-{i}"))).await.ok();
        assert_eq!(d["kind"], json!("app"), "{d}");
    }
    assert_eq!(
        c.leader().await,
        leader,
        "the leader changed during the control; its count cannot be compared across two nodes"
    );
    assert_eq!(
        raft.fixture_committed_deploy_entries() - entries_before,
        10,
        "control: ten apps deployed one by one are ten committed deploy entries"
    );
    assert_eq!(
        vs[0].revision().await - revision_before,
        10,
        "control: ten apps deployed one by one are ten revisions"
    );
    c.shutdown_all().await;
}

/// COR-207 (4): an unrelated app crash-loops (its process exits with code 3 after 300 ms, so it
/// has been started again at least twice) and a batch of ten healthy apps (the record's 11th app
/// is the crash-looping one) is deployed; the deployment of the batch reads `ready` within 60 s
/// and its entries name the ten passed apps only,
/// while the crash-looping app keeps being started again (negative control: the runtime was
/// asked to start its container at least three times, so the loop was real; between two restarts
/// the app reads ready for a moment, so its readiness is not part of the control).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor207_an_unrelated_crash_looping_app_does_not_delay_a_healthy_batch() {
    let _g = gd::gate().await;
    let f = rt::Rt::start(2, 3, 0).await;
    f.c.world.exit_after("fixture/crashy", 3, ms(300));
    f.deploy(rt::svc("crashy", "fixture/crashy:1", 1)).await;
    let w = f.c.world.clone();
    let starts = move || {
        w.calls()
            .iter()
            .filter(|c| {
                c.op == support::fakes::Op::Start
                    && c.alloc
                        .as_deref()
                        .is_some_and(|a| a.starts_with("crashy/main/"))
            })
            .count()
    };
    let s = &starts;
    wait_for(
        secs(90),
        "the crash-looping app has been started again",
        || async move { s() >= 3 },
    )
    .await;
    let t0 = Instant::now();
    let d = f
        .api()
        .deploy_batch(
            (0..10)
                .map(|i| rt::svc(&format!("h{i}"), &format!("fixture/h{i}:1"), 2).build())
                .collect(),
        )
        .await
        .ok();
    let st = f.wait_ready(&d, 60).await;
    assert!(gd::since(t0) < 60.0);
    assert_eq!(st["state"], json!("ready"), "{}", gd::short(&st));
    let names: BTreeSet<String> = st["apps"]
        .as_array()
        .unwrap()
        .iter()
        .map(|a| a["app_id"].as_str().unwrap_or("").to_string())
        .collect();
    let want: BTreeSet<String> = (0..10).map(|i| format!("h{i}")).collect();
    assert_eq!(names, want, "{}", gd::short(&st));
    assert!(
        starts() > 2,
        "control: the unrelated app was started again and again"
    );
}

// ═════════════════════════════════ COR-206 ═════════════════════════════════

/// The comparable text of every resource except the named apps: each other app (`get`), the app
/// list without the named ones, connections, crons (list and `get`), secrets, registries,
/// webhooks and the volume declarations.
async fn others(api: &V2, skip: &[&str]) -> Vec<(String, String)> {
    let mut out = Vec::new();
    let apps = api.list_apps().await;
    let kept: Vec<Value> = apps
        .into_iter()
        .filter(|a| !skip.contains(&a["id"].as_str().unwrap_or("")))
        .collect();
    for a in &kept {
        let id = a["id"].as_str().unwrap().to_string();
        out.push((format!("app {id}"), api.get_app(&id).await.text()));
    }
    out.push(("apps".into(), serde_json::to_string(&kept).unwrap()));
    out.push((
        "connections".into(),
        serde_json::to_string(&api.conn_list(None).await).unwrap(),
    ));
    out.push((
        "crons".into(),
        serde_json::to_string(&api.crons_list().await).unwrap(),
    ));
    out.push(("cron cr".into(), api.cron_get("cr").await.text()));
    out.push((
        "secrets".into(),
        serde_json::to_string(&api.secrets_list().await).unwrap(),
    ));
    out.push((
        "registries".into(),
        serde_json::to_string(&api.registries_list().await).unwrap(),
    ));
    out.push((
        "webhooks".into(),
        serde_json::to_string(&api.wh_list().await).unwrap(),
    ));
    out
}

/// COR-206 (1), (2): the cluster has five apps (one with a retained persistent volume), one
/// connection, one cron, two secrets, one registry login and one webhook. Deploying two apps with a
/// changed env leaves the list and the `get` of every other resource byte-identical, and no event
/// names a resource that was not passed; removing app `a3` leaves every other resource
/// byte-identical, keeps its retained volume declared and listed, and releases nothing else.
/// Negative control: the named apps do change (their `get` differs and the revision moves), so
/// the byte comparison can fail. Not shown here: the files of the retained volume (COR-311's
/// test), the route no longer answering (no ingress in process), the 50 simulated seeds (the
/// seeded loop of 20 deploys is not repeated; part (1) is one deploy).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor206_a_deploy_of_two_apps_and_the_remove_of_a_third_leave_every_other_resource_identical()
 {
    let _g = gd::gate().await;
    let env = cw::Env::new(4, 1, Some(cw::hooks)).await;
    let api = env.api();
    let rcv = cw::Receiver::start().await;
    let net = |id: &str| cw::net_app(id, 8080, None, 1);
    let mut a3 = net("a3");
    a3.0["volumes"] =
        json!({"/data": {"name": "data", "type": "persistent", "size": 64 << 20, "retain": true}});
    let batch = vec![
        net("a1").build(),
        net("a2").build(),
        a3.build(),
        net("a4").build(),
        net("a5").build(),
    ];
    api.deploy_batch(batch).await.ok();
    for id in ["a1", "a2", "a3", "a4", "a5"] {
        let api = &api;
        wait_until(secs(120), "the app is ready", || async move {
            let r = api.app_status(id).await;
            (r.status == 200 && r.json["state"] == json!("ready")).then_some(())
        })
        .await;
    }
    api.conn_put(cw::conn_json("a1", "a2", "tcp", false))
        .await
        .ok();
    api.cron_deploy(crons::cron_json("cr").schedule("0 0 1 1 *"))
        .await;
    set_secret(&api, "k1", "one").await;
    set_secret(&api, "k2", "two").await;
    api.registry_put("reg.example.com", "u", "p").await.ok();
    api.wh_put(cw::wh_json("wh", &rcv.url, &["run.started"], "k1"))
        .await
        .ok();
    settle().await;

    // (1) Deploy a1 and a2 with a changed env.
    let before = others(&api, &["a1", "a2"]).await;
    let head = api.event_head().await;
    let rev0 = api.revision().await;
    let a1_before = api.get_app("a1").await.text();
    let d = api
        .deploy_batch(vec![
            net("a1").env("V", "2").build(),
            net("a2").env("V", "2").build(),
        ])
        .await
        .ok();
    assert_eq!(rev(&d), rev0 + 1, "{d}");
    assert_eq!(
        others(&api, &["a1", "a2"]).await,
        before,
        "a resource that was not passed changed"
    );
    let named: Vec<String> = api
        .events_after(head, &[])
        .await
        .iter()
        .map(|e| e.to_string())
        .collect();
    for e in &named {
        for other in [
            "\"a3\"",
            "\"a4\"",
            "\"a5\"",
            "\"cr\"",
            "\"k1\"",
            "\"k2\"",
            "reg.example.com",
            "\"wh\"",
        ] {
            assert!(!e.contains(other), "an event names {other}: {e}");
        }
    }
    assert_ne!(
        api.get_app("a1").await.text(),
        a1_before,
        "negative control: a1 did change"
    );

    // (2) Remove a3.
    settle().await;
    let before = others(&api, &["a3"]).await;
    let rev1 = api.revision().await;
    let rm = api.remove_app("a3").await.ok();
    assert_eq!(rm["removed"], json!(true), "{rm}");
    assert_eq!(api.revision().await, rev1 + 1);
    assert_eq!(
        others(&api, &["a3"]).await,
        before,
        "removing a3 changed another resource"
    );
    let vols = api.list_all("/v2/volumes", &[("app_id", "a3")]).await;
    assert!(
        vols.iter()
            .any(|v| v["path"] == json!("/data") && v["volume"]["name"] == json!("data")),
        "the retained volume of a3 is no longer listed: {vols:?}"
    );
    api.get_app("a3").await.expect_error(404, "not_found");
    env.shutdown().await;
}

/// One seed of COR-206 (13) on a fresh 3-node cluster: six apps `a1` to `a6` (`a3` owns a retained
/// persistent volume), a connection, a cron, two secrets, a registry login and a webhook, then 20
/// deploys of random subsets of one to three apps (a batch when more than one), each with an
/// unchanged declaration or a changed image (chosen per app by the seed). After each deploy:
/// every resource that was not passed (other apps by `get`, the app list without the passed ones,
/// connections, crons, secrets, registries, webhooks) reads byte-identical to before the deploy,
/// and every app that was not passed and was settled (ready, one container) before the deploy has
/// the same container. Control: an app whose image was changed has a generation above the first
/// at the end (the check could see a change), and at least one deploy of the seed changed an
/// image.
async fn cor206_seed(lane: usize, hook_url: &str, seed: u64) {
    let env = cw::Env::new(lane, 3, Some(cw::hooks)).await;
    let api = env.api();
    let ids = ["a1", "a2", "a3", "a4", "a5", "a6"];
    let mut tag: BTreeMap<&str, u32> = ids.iter().map(|i| (*i, 1)).collect();
    let decl = |id: &str, tag: u32| {
        let mut a = cw::net_app(id, 8080, None, 1).image(&format!("shop/web:{tag}"));
        if id == "a3" {
            a.0["volumes"] = json!({"/data": {"name": "data", "type": "persistent",
                                               "size": 64 << 20, "retain": true}});
        }
        a.build()
    };
    api.deploy_batch(ids.iter().map(|i| decl(i, tag[i])).collect())
        .await
        .ok();
    for id in ids {
        let api = &api;
        wait_until(secs(120), "the app is ready", || async move {
            let r = api.app_status(id).await;
            (r.status == 200 && r.json["state"] == json!("ready")).then_some(())
        })
        .await;
    }
    api.conn_put(cw::conn_json("a1", "a2", "tcp", false))
        .await
        .ok();
    api.cron_deploy(crons::cron_json("cr").schedule("0 0 1 1 *"))
        .await;
    set_secret(&api, "k1", "one").await;
    set_secret(&api, "k2", "two").await;
    api.registry_put("reg.example.com", "u", "p").await.ok();
    api.wh_put(cw::wh_json("wh", hook_url, &["run.started"], "k1"))
        .await
        .ok();
    settle().await;
    let mut gen0 = BTreeMap::new();
    for id in ids {
        gen0.insert(id, gen_status(&api, id).await);
    }
    let mut rng = Rng::new(seed ^ 0x206);
    let mut changed_any = BTreeSet::new();
    for step in 0..20usize {
        let mut pool: Vec<&str> = ids.to_vec();
        let mut passed: Vec<&str> = Vec::new();
        for _ in 0..1 + rng.below(3) as usize {
            passed.push(pool.remove(rng.below(pool.len() as u64) as usize));
        }
        let mut settled: BTreeSet<&str> = BTreeSet::new();
        for id in ids {
            let s = api.app_status(id).await;
            if s.json["state"] == json!("ready") && cw::live_containers(&env.c, &[id]).len() == 1 {
                settled.insert(id);
            }
        }
        let before = others(&api, &passed).await;
        let before_ctrs = cw::live_containers(&env.c, &ids);
        let mut apps = Vec::new();
        for id in &passed {
            if rng.below(2) == 0 {
                *tag.get_mut(id).unwrap() += 1;
                changed_any.insert(*id);
            }
            apps.push(decl(id, tag[id]));
        }
        if apps.len() == 1 {
            api.deploy(apps.remove(0)).await.ok();
        } else {
            api.deploy_batch(apps).await.ok();
        }
        assert_eq!(
            others(&api, &passed).await,
            before,
            "seed {seed} deploy {step} of {passed:?}: a resource that was not passed changed"
        );
        let after_ctrs = cw::live_containers(&env.c, &ids);
        for id in &settled {
            if passed.contains(id) {
                continue;
            }
            let was: BTreeSet<&String> = before_ctrs
                .iter()
                .filter(|(_, (a, _))| a == id)
                .map(|(c, _)| c)
                .collect();
            let now: BTreeSet<&String> = after_ctrs
                .iter()
                .filter(|(_, (a, _))| a == id)
                .map(|(c, _)| c)
                .collect();
            assert_eq!(
                now, was,
                "seed {seed} deploy {step} of {passed:?}: the container of {id} changed"
            );
        }
    }
    assert!(
        !changed_any.is_empty(),
        "seed {seed}: no deploy changed an image"
    );
    for id in &changed_any {
        assert!(
            gen_status(&api, id).await > gen0[id],
            "seed {seed}: control: {id} changed an image and its generation rose"
        );
    }
    let vols = api.list_all("/v2/volumes", &[("app_id", "a3")]).await;
    assert!(
        vols.iter().any(|v| v["path"] == json!("/data")),
        "seed {seed}: the retained volume of a3 is listed: {vols:?}"
    );
    env.shutdown().await;
}

async fn gen_status(api: &V2, app: &str) -> u64 {
    api.app_status(app).await.ok()["generation"]
        .as_u64()
        .unwrap_or(0)
}

async fn cor206_seeds(part: usize) {
    let seeds = gd::seeds(part, 4, 4, 50);
    let _g = gd::gate().await;
    let rcv = cw::Receiver::start().await;
    for seed in seeds {
        cor206_seed([1, 2, 5, 6][part], &rcv.url, seed).await;
    }
}

/// COR-206 (13): 50 seeds on a simulated 3-node cluster, each seed starting from 6 apps, a cron,
/// a connection, a webhook, two secrets and a registry login and running 20 deploys of random
/// subsets of one to three apps with an unchanged declaration or a changed image; after each
/// deploy every resource that was not passed is byte-identical and every settled app that was not
/// passed has its container (negative control inside: a changed image does move an app's
/// generation, and each seed changes at least one). Counts: record 50 seeds, default 4, `NCA_FULL=1`
/// 50 over four parts of 13 and 12 seeds, measured about 7 s per seed (part d: 12 seeds in about 90 s).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor206_seeds_part_a() {
    cor206_seeds(0).await;
}

/// COR-206 (13), seeds 1, 5, 9, ... (see `cor206_seeds_part_a`).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor206_seeds_part_b() {
    cor206_seeds(1).await;
}

/// COR-206 (13), seeds 2, 6, 10, ... (see `cor206_seeds_part_a`).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor206_seeds_part_c() {
    cor206_seeds(2).await;
}

/// COR-206 (13), seeds 3, 7, 11, ... (see `cor206_seeds_part_a`).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor206_seeds_part_d() {
    cor206_seeds(3).await;
}

// ═════════════════════════════════ COR-213 ═════════════════════════════════

/// The scenario of COR-213: five apps whose containers take 2 s to stop, one per stop cause,
/// watched by a [`gd::StopSampler`] every 40 ms. Returns what was seen per app.
async fn cor213_scenario(lane: usize) -> BTreeMap<String, gd::Stops> {
    let _g = gd::gate().await;
    let f = rt::Rt::start(lane, 3, 0).await;
    let world = f.c.world.clone();
    let img = |a: &str, v: u32| format!("fixture/{a}:{v}");
    let apps = [
        ("down1", 3u32),
        ("rest1", 2),
        ("roll1", 1),
        ("rem1", 2),
        ("stop1", 2),
    ];
    for (a, n) in apps {
        f.deploy(rt::svc(a, &img(a, 1), n)).await;
    }
    for (a, n) in apps {
        f.wait_ready_pods(a, n as u64, 90).await;
    }
    for (a, _) in apps {
        world.set_stop_delay(&format!("{a}/main/"), secs(2));
    }
    let old_rest: BTreeSet<String> = f.ctrs("rest1").into_iter().map(|c| c.id).collect();
    let mut sampler = gd::StopSampler::new(&world, &["down1", "rest1", "roll1", "rem1", "stop1"]);
    let done = AtomicBool::new(false);
    let driver = async {
        f.deploy(rt::svc("down1", &img("down1", 1), 2)).await;
        f.api().app_action("rest1", "restart").await.ok();
        f.deploy(rt::svc("roll1", &img("roll1", 2), 1)).await;
        f.api().remove_app("rem1").await.ok();
        f.api().app_action("stop1", "stop").await.ok();
        let (r, old, w) = (&f, &old_rest, &world);
        wait_for(secs(150), "every stop ended", || async move {
            r.ctrs("down1").len() == 2
                && r.ctrs("rest1").len() == 2
                && r.ctrs("rest1").iter().all(|c| !old.contains(&c.id))
                && r.ctrs("roll1").len() == 1
                && r.ctrs("roll1").iter().all(|c| c.generation >= 2)
                && live_of(w, "rem1").is_empty()
                && r.ctrs("stop1").is_empty()
        })
        .await;
        tokio::time::sleep(ms(600)).await;
        done.store(true, Ordering::SeqCst);
    };
    let watcher = async {
        while !done.load(Ordering::SeqCst) {
            sampler.sample(&f).await;
            tokio::time::sleep(ms(40)).await;
        }
        sampler.sample(&f).await;
    };
    tokio::join!(driver, watcher);
    sampler.out.clone()
}

/// COR-213 (traffic first), what the daemon can show in process: for each stop cause (a
/// scale-down, `apps.restart`, the retirement of a rollout, `apps.remove`, `apps.stop`), on apps
/// whose containers take 2 s to stop (the fake's `stop` returns only then, as a process that
/// traps SIGTERM) and with the runtime's `stop` calls watched every 40 ms: when a stop call is
/// seen, neither the machine that makes it nor any other controller still answers
/// `<app>.internal` with the stopped container's address. Negative control: every cause is
/// non-vacuous (at least one stop seen and at least 50 samples for each app but the removed
/// one).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor213_a_stopped_pod_is_out_of_dns_before_its_container_is_stopped() {
    let out = cor213_scenario(5).await;
    for (app, s) in &out {
        assert!(!s.stopped.is_empty(), "{app}: no stop call was seen");
        assert!(
            s.samples >= 50 || app == "rem1",
            "{app}: only {} samples",
            s.samples
        );
        assert!(
            s.held_on_stopping_machine.is_empty(),
            "{app}: the machine that stops a container still answered with it: {:?}",
            s.held_on_stopping_machine
        );
        for (ip, held) in &s.stopped {
            assert!(
                !held,
                "{app}: {ip} was still in <app>.internal when its stop was seen: {:?}",
                s.held_detail
            );
        }
    }
}

/// COR-213 (draining and counts), what the daemon can show in process: the same five stop
/// causes and the same watched apps; while a container still runs after its stop call,
/// `apps.pods` reads the pod `draining` for a scale-down, a restart and a rollout and `stopped`
/// (never `draining`) for `apps.stop` (v2.md 557-558). The number of stops is the number of pods
/// that had to go (1 for the scale-down of 3 to 2, 2 for the remove and the stop, at least 2 for
/// the restart). Negative control: every cause is non-vacuous (at least one stop was seen and at
/// least 50 samples were taken for each app but the removed one). Not shown here, live only:
/// SIGTERM then SIGKILL 30 s later (the fake ignores the grace period), requests accepted before
/// the stop finishing, no request routed after SIGTERM.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor213_a_stopping_pod_reads_draining_or_stopped_and_the_stop_counts_hold() {
    let out = cor213_scenario(3).await;
    let out = &out;
    for (app, s) in out {
        assert!(!s.stopped.is_empty(), "{app}: no stop call was seen");
        assert!(
            s.samples >= 50 || app == "rem1",
            "{app}: only {} samples",
            s.samples
        );
    }
    let seen = |app: &str, status: &str| out[app].while_stopping.iter().any(|(_, s)| s == status);
    assert_eq!(
        out["down1"].stopped.len(),
        1,
        "a scale-down of 3 to 2 stops one pod"
    );
    assert!(
        seen("down1", "draining"),
        "{:?}",
        out["down1"].while_stopping
    );
    assert!(
        out["rest1"].stopped.len() >= 2,
        "{:?}",
        out["rest1"].stopped
    );
    assert!(
        seen("rest1", "draining"),
        "{:?}",
        out["rest1"].while_stopping
    );
    assert!(!out["roll1"].stopped.is_empty());
    assert!(
        seen("roll1", "draining"),
        "{:?}",
        out["roll1"].while_stopping
    );
    assert_eq!(out["rem1"].stopped.len(), 2);
    assert_eq!(out["stop1"].stopped.len(), 2);
    assert!(
        seen("stop1", "stopped"),
        "{:?}",
        out["stop1"].while_stopping
    );
    assert!(
        !seen("stop1", "draining"),
        "apps.stop reads stopped, not draining: {:?}",
        out["stop1"].while_stopping
    );
}

// ═════════════════════════════════ COR-215 ═════════════════════════════════

fn env_s(world: &support::fakes::FakeWorld, app: &str) -> Vec<String> {
    world
        .running_of(&format!("{app}/"))
        .iter()
        .map(|c| c.spec.env.get("S").cloned().unwrap_or_default())
        .collect()
}

async fn gen_of(f: &rt::Rt, app: &str) -> u64 {
    f.status(app).await["generation"].as_u64().unwrap()
}

/// COR-215 (1) to (5) on three controllers, in the form the record asks for: apps `ra` and `rb`
/// reference secret `s`, `rc` references `t`, `rd` none. Version 1; three identical `set`s keep
/// version 1, the answer byte for byte and every container; `rotate` with the same value is
/// version 2 and rolls `ra` and `rb` (generation +1) while `rc` and `rd` keep ids and generation;
/// `set` of a new value is version 3 and every pod of `ra` and `rb` ends with it; then five
/// rotations back to back give versions 4 to 8 without a gap and every pod of `ra` and `rb` ends
/// with the last value, one version per container (no container ever holds a mix: each has the
/// value of one of the versions), and `get`/`list` return metadata only. Negative control: the
/// referencing apps' containers do change at the rotation, so "no new container" for `rc`, `rd`
/// and for the identical `set`s can fail. The cron that references `s` is COR-217's env test in
/// v2_crons.rs; the persistent-volume app is the next test.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor215_versions_rotate_without_gaps_and_only_referencing_apps_roll() {
    let _g = gd::gate().await;
    let f = rt::Rt::start(6, 3, 0).await;
    let api = f.api();
    let world = f.c.world.clone();
    let first = api.secret_put("s", "v-one").await.ok();
    assert_eq!(first["version"], json!(1));
    api.secret_put("t", "t-one").await.ok();
    for (id, secret) in [
        ("ra", Some("s")),
        ("rb", Some("s")),
        ("rc", Some("t")),
        ("rd", None),
    ] {
        let mut a = rt::svc(id, &format!("fixture/{id}:1"), 2);
        if let Some(s) = secret {
            a = a.env_secret("S", s);
        }
        f.deploy(a).await;
    }
    for id in ["ra", "rb", "rc", "rd"] {
        f.wait_ready_pods(id, 2, 90).await;
    }
    settle().await;
    let ids0: BTreeMap<&str, BTreeSet<String>> = ["ra", "rb", "rc", "rd"]
        .iter()
        .map(|a| (*a, f.ctrs(a).into_iter().map(|c| c.id).collect()))
        .collect();
    let g0: BTreeMap<&str, u64> = {
        let mut m = BTreeMap::new();
        for a in ["ra", "rb", "rc", "rd"] {
            m.insert(a, gen_of(&f, a).await);
        }
        m
    };
    let unchanged =
        |a: &str| f.ctrs(a).into_iter().map(|c| c.id).collect::<BTreeSet<_>>() == ids0[a];
    assert_eq!(env_s(&world, "ra"), vec!["v-one".to_string(); 2]);

    // (1) The same value three times.
    for _ in 0..3 {
        assert_eq!(api.secret_put("s", "v-one").await.ok(), first);
    }
    settle().await;
    assert!(
        ["ra", "rb", "rc", "rd"].iter().all(|a| unchanged(a)),
        "an identical set restarted a container"
    );

    // (2) rotate with the same value.
    let v2 = api.secret_rotate("s", "v-one").await.ok();
    assert_eq!(v2["version"], json!(2), "{v2}");
    let (r, g) = (&f, &g0);
    wait_for(
        secs(150),
        "ra and rb rolled to generation +1",
        || async move {
            let mut ok = true;
            for a in ["ra", "rb"] {
                let s = r.status(a).await;
                ok &= s["generation"] == json!(g[a] + 1)
                    && s["state"] == json!("ready")
                    && r.ctrs(a).len() == 2;
            }
            ok
        },
    )
    .await;
    for a in ["rc", "rd"] {
        assert!(
            unchanged(a),
            "{a} was restarted by a secret it does not reference"
        );
        assert_eq!(gen_of(&f, a).await, g0[a]);
    }
    for a in ["ra", "rb"] {
        assert!(!unchanged(a), "negative control: {a} rolled");
    }

    // (3) a new value.
    let v3 = api.secret_put("s", "v-three").await.ok();
    assert_eq!(v3["version"], json!(3), "{v3}");
    wait_for(
        secs(150),
        "every pod of ra and rb holds v-three",
        || async {
            ["ra", "rb"].iter().all(|a| {
                let e = env_s(&world, a);
                e.len() == 2 && e.iter().all(|v| v == "v-three")
            })
        },
    )
    .await;

    // (4) five rotations back to back: versions 4 to 8.
    let mut versions = vec![1, 1, 1, 2, 3];
    for k in 4..=8u64 {
        let r = api.secret_rotate("s", &format!("r-{k}")).await.ok();
        versions.push(r["version"].as_u64().unwrap());
        assert_eq!(r["version"], json!(k), "{r}");
    }
    assert_eq!(versions, vec![1, 1, 1, 2, 3, 4, 5, 6, 7, 8]);
    wait_for(
        secs(240),
        "every pod of ra and rb holds the last value",
        || async {
            ["ra", "rb"].iter().all(|a| {
                let e = env_s(&world, a);
                e.len() == 2 && e.iter().all(|v| v == "r-8")
            })
        },
    )
    .await;
    let (r, g) = (&f, &g0);
    wait_for(secs(60), "ra and rb settle", || async move {
        let mut ok = true;
        for a in ["ra", "rb"] {
            let s = r.status(a).await;
            ok &= s["state"] == json!("ready") && s["generation"].as_u64().unwrap() > g[a] + 1;
        }
        ok
    })
    .await;
    for a in ["rc", "rd"] {
        assert!(
            unchanged(a),
            "{a} was restarted by a secret it does not reference"
        );
    }
    // Every container that ever existed holds one version of the secret.
    let seen: BTreeSet<String> = world
        .containers()
        .iter()
        .filter(|c| {
            c.alloc()
                .is_some_and(|a| a.starts_with("ra/") || a.starts_with("rb/"))
        })
        .map(|c| c.spec.env.get("S").cloned().unwrap_or_default())
        .collect();
    let known: BTreeSet<String> = ["v-one", "v-three", "r-4", "r-5", "r-6", "r-7", "r-8"]
        .iter()
        .map(|s| s.to_string())
        .collect();
    assert!(
        seen.is_subset(&known),
        "an unknown value in a container: {seen:?}"
    );
    // (5) metadata only.
    let info = api.secret_get("s").await.ok();
    assert_eq!(info["version"], json!(8));
    assert!(info.get("value").is_none(), "{info}");
    for row in api.secrets_list().await {
        assert!(row.get("value").is_none(), "{row}");
    }
}

/// COR-215 (persistent volume): an app `pv` with two slots of a persistent volume references
/// secret `ps`. A rotation replaces its slots one at a time and stop-then-start: in the runtime
/// calls after the rotation, no replacement of a slot is created or started while the old
/// container of that slot is not stopped, never more than one slot is down at any time, every slot
/// is back on the machine it had, and every container ends with the new value. Negative control:
/// a stateless app of the same cluster (`sl`, two pods, the same secret) is replaced by
/// surge, which the same detector flags (a replacement starts while the old container runs), so
/// the detector can see what it looks for.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor215_a_rotation_replaces_the_slots_of_a_persistent_app_one_at_a_time_stop_then_start() {
    let _g = gd::gate().await;
    let f = rt::Rt::start(7, 3, 0).await;
    let api = f.api();
    let world = f.c.world.clone();
    for i in 0..3 {
        gd::set_size(&f.c, &api, i, 4_000, 8 << 30, 100 << 30).await;
    }
    api.secret_put("ps", "one").await.ok();
    let pv = rt::svc("pv", "fixture/pv:1", 2)
        .volume("/data", "d", "persistent", Some(1 << 30))
        .env_secret("S", "ps");
    f.deploy(pv).await;
    f.deploy(rt::svc("sl", "fixture/sl:1", 2).env_secret("S", "ps"))
        .await;
    f.wait_ready_pods("pv", 2, 120).await;
    f.wait_ready_pods("sl", 2, 120).await;
    settle().await;
    let machines: BTreeMap<String, usize> = f
        .ctrs("pv")
        .into_iter()
        .map(|c| (c.alloc, c.machine))
        .collect();
    assert_eq!(machines.len(), 2);
    let mark = world.last_seq();
    api.secret_rotate("ps", "two").await.ok();
    wait_for(
        secs(240),
        "pv and sl hold the new value on two pods each",
        || async {
            ["pv", "sl"].iter().all(|a| {
                let e = env_s(&world, a);
                e.len() == 2 && e.iter().all(|v| v == "two")
            })
        },
    )
    .await;
    settle().await;
    let order = |app: &str| -> (Vec<String>, usize) {
        let prefix = format!("{app}/main/");
        let mut live: BTreeMap<String, BTreeSet<String>> = BTreeMap::new();
        let mut down: BTreeSet<String> = BTreeSet::new();
        let (mut breaches, mut max_down) = (Vec::new(), 0usize);
        for c in world.calls() {
            let (Some(alloc), Some(name)) = (c.alloc.clone(), c.container.clone()) else {
                continue;
            };
            if !alloc.starts_with(&prefix) {
                continue;
            }
            let set = live.entry(alloc.clone()).or_default();
            match c.op {
                support::fakes::Op::Create | support::fakes::Op::Start => {
                    if c.seq > mark && !set.contains(&name) && !set.is_empty() {
                        breaches.push(format!(
                            "{alloc}: {name} {:?} while {set:?} is not stopped",
                            c.op
                        ));
                    }
                    set.insert(name);
                    if c.op == support::fakes::Op::Start {
                        down.remove(&alloc);
                    }
                }
                support::fakes::Op::Stop | support::fakes::Op::Remove => {
                    set.remove(&name);
                    if c.seq > mark && set.is_empty() {
                        down.insert(alloc.clone());
                        max_down = max_down.max(down.len());
                    }
                }
                _ => {}
            }
        }
        (breaches, max_down)
    };
    let (breaches, max_down) = order("pv");
    assert!(breaches.is_empty(), "stop-then-start broken: {breaches:?}");
    assert_eq!(max_down, 1, "slots are replaced one at a time");
    let after: BTreeMap<String, usize> = f
        .ctrs("pv")
        .into_iter()
        .map(|c| (c.alloc, c.machine))
        .collect();
    assert_eq!(after, machines, "every slot is back on its machine");
    let (sl_breaches, _) = order("sl");
    assert!(
        !sl_breaches.is_empty(),
        "negative control: the stateless app surges, the detector sees it"
    );
}

// ═════════════════════════════════ COR-210 ═════════════════════════════════

/// The replay of the runtime calls of `app` after `mark`: stop-then-start breaches (a replacement
/// created or started in a slot while that slot's old container is not stopped), the most slots
/// down at the same time, and the most containers of the app alive at one instant (created or
/// started and not yet stopped or removed), taken over every call after `mark`.
fn slot_replay(
    world: &support::fakes::FakeWorld,
    app: &str,
    mark: u64,
) -> (Vec<String>, usize, usize) {
    use support::fakes::Op;
    let prefix = format!("{app}/main/");
    let mut live: BTreeMap<String, BTreeSet<String>> = BTreeMap::new();
    let mut down: BTreeSet<String> = BTreeSet::new();
    let (mut breaches, mut max_down, mut max_live) = (Vec::new(), 0usize, 0usize);
    for c in world.calls() {
        let (Some(alloc), Some(name)) = (c.alloc.clone(), c.container.clone()) else {
            continue;
        };
        if !alloc.starts_with(&prefix) {
            continue;
        }
        let set = live.entry(alloc.clone()).or_default();
        match c.op {
            Op::Create | Op::Start => {
                if c.seq > mark && !set.contains(&name) && !set.is_empty() {
                    breaches.push(format!(
                        "{alloc}: {name} {:?} while {set:?} is not stopped",
                        c.op
                    ));
                }
                set.insert(name);
                if c.op == Op::Start {
                    down.remove(&alloc);
                }
            }
            Op::Stop | Op::Remove => {
                set.remove(&name);
                if c.seq > mark && set.is_empty() {
                    down.insert(alloc.clone());
                    max_down = max_down.max(down.len());
                }
            }
            _ => {}
        }
        if c.seq > mark {
            max_live = max_live.max(live.values().map(|s| s.len()).sum());
        }
    }
    (breaches, max_down, max_live)
}

/// How seed `seed` of COR-210 changes its app: the image tag, an env value or the health path
/// (the record's list: image, command, env, health, volumes).
fn cor210_decl(
    id: &str,
    scale: u32,
    v: u32,
    seed: u64,
    volume: Option<(&str, &str, Option<u64>)>,
) -> AppJson {
    let image_v = if seed % 3 == 0 { v } else { 1 };
    let mut a = rt::svc(id, &format!("fixture/{id}:{image_v}"), scale);
    if seed % 3 == 1 {
        a = a.env("V", &v.to_string());
    }
    if seed % 3 == 2 {
        a = a.health(&format!("/h{v}"));
    }
    if let Some((kind, name, size)) = volume {
        a = a.volume(&format!("/{name}"), name, kind, size);
    }
    a
}

/// The stateless seeds of COR-210 on part `part` of two: seed `s` is an app `s{s}` of
/// `1 + s % 6` pods (an ephemeral-volume app of 3 pods when `s % 7 == 6`) updated by a change of
/// its image, an env value or its health path. Chunks of at most ten apps share a cluster of
/// three machines (a chunk takes about a minute; 25 seeds per part at full count).
async fn cor210_seeds(part: usize) {
    let seeds = gd::seeds(part, 2, 7, 50);
    let _g = gd::gate().await;
    let f = rt::Rt::start(9, 3, 0).await;
    let api = f.api();
    let world = f.c.world.clone();
    for chunk in seeds.chunks(10) {
        let apps: Vec<(u64, String, u32, bool)> = chunk
            .iter()
            .map(|&s| {
                let eph = s % 7 == 6;
                let n = if eph { 3 } else { 1 + (s % 6) as u32 };
                (s, format!("s{s}"), n, eph)
            })
            .collect();
        let decl = |s: u64, id: &str, n: u32, eph: bool, v: u32| {
            cor210_decl(
                id,
                n,
                v,
                s,
                eph.then_some(("ephemeral", "scratch", None::<u64>)),
            )
        };
        for (s, id, n, eph) in &apps {
            f.deploy(decl(*s, id, *n, *eph, 1)).await;
        }
        for (_, id, n, _) in &apps {
            f.wait_ready_pods(id, *n as u64, 120).await;
        }
        settle().await;
        let mut g1 = BTreeMap::new();
        for (_, id, _, _) in &apps {
            g1.insert(id.clone(), gen_of(&f, id).await);
        }
        let mark = world.last_seq();
        let mut deps = BTreeMap::new();
        for (s, id, n, eph) in &apps {
            deps.insert(id.clone(), f.deploy(decl(*s, id, *n, *eph, 2)).await);
        }
        let t0 = Instant::now();
        let mut samples = 0usize;
        loop {
            let mut all_ready = true;
            for (_, id, n, _) in &apps {
                let s = f.snap(id, &deps[id]).await;
                let n = *n as usize;
                assert!(
                    s.ready() >= n,
                    "{id}: {} ready pods of {n}: {}",
                    s.ready(),
                    rt::summary(&s.pods)
                );
                assert!(
                    s.pods.len() <= n + 1 && s.containers.len() <= n + 1,
                    "{id}: {} pods, {} containers of {n}: {}",
                    s.pods.len(),
                    s.containers.len(),
                    rt::summary(&s.pods)
                );
                all_ready &= s.dep_state == "ready";
                samples += 1;
            }
            if all_ready {
                break;
            }
            assert!(
                t0.elapsed() < gd::ROLLOUT,
                "the rollouts did not end in {:?}",
                gd::ROLLOUT
            );
            tokio::time::sleep(ms(200)).await;
        }
        assert!(samples >= 5 * apps.len(), "{samples} samples");
        for (s, id, n, _) in &apps {
            // Every runtime call, not only the samples: at no instant more than count + 1
            // containers, and at some instant exactly count + 1 (control: the surge happened, so
            // the bound is count + 1, not looser; a tighter bound of count would have failed).
            let (_, _, peak) = slot_replay(&world, id, mark);
            assert_eq!(
                peak,
                *n as usize + 1,
                "seed {s} ({id}): the surge reached count + 1 and no more"
            );
            assert_eq!(gen_of(&f, id).await, g1[id] + 1, "seed {s}");
            assert_eq!(
                history(&api, id).await.len(),
                2,
                "seed {s}: one revision for the update"
            );
            let running = f.ctrs(id);
            assert_eq!(running.len(), *n as usize, "seed {s}");
            assert!(
                running.iter().all(|c| c.generation == g1[id] + 1),
                "seed {s}"
            );
            let want = *n as usize;
            let w = &world;
            wait_for(secs(30), "no old container is left", || async move {
                live_of(w, id).len() == want
            })
            .await;
        }
    }
}

/// COR-210 (1), (2), (5) and the simulated demand (9): 50 seeds of `scale` 1 to 6 (`1 + seed % 6`)
/// on three machines, an ephemeral-volume app of 3 pods for each seed with `seed % 7 == 6`, the
/// update an image, env or health change by `seed % 3`. Sampled every 200 ms from the call until
/// each deployment is `ready` (ready pods at least the count, pods and containers at most count
/// + 1), and in addition over every runtime call of the update (the most containers alive at one
/// instant is count + 1, never more: the check of "at every commit"); at the end the app has
/// `count` containers of the generation above the old one, the history gained one revision and no
/// old container is listed. Negative control: the peak is exactly count + 1 (the surge happened,
/// a bound of count would fail). Counts: default 7 seeds, `NCA_FULL=1` 50 seeds (the record's),
/// split over `_part_a` (even seeds) and `_part_b` (odd seeds); full count measured 3.3 min for part b (25 seeds).
/// The clock is the real one (the 10 s healthy hold of a rollout is real); the shared-volume app
/// needs a volume handler and is not run, the live runs are not run here.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor210_seeds_part_a() {
    cor210_seeds(0).await;
}

/// COR-210 stateless seeds, odd seeds (see `cor210_seeds_part_a`).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor210_seeds_part_b() {
    cor210_seeds(1).await;
}

/// COR-210 (4), (12): the persistent-volume app. Per seed an app `pp{seed}` of three slots with a
/// persistent volume each is updated (image, env or health by `seed % 3`) on three machines. Over
/// every runtime call of the update: no slot ever has two containers alive (a replacement is
/// created only once the old container of the slot is stopped), at most one slot is down at a
/// time, at most three containers of the app are alive; sampled every 200 ms at least two pods are
/// ready; every slot is on the machine it was on, all three run the new generation within 180 s,
/// the history gains one revision and no old container is left. Negative control in the same
/// cluster: a stateless app `sl` of three pods is updated at the same time and the same replay
/// sees a replacement created while the old container runs and four containers alive. Counts:
/// default 6 seeds, `NCA_FULL=1` 50 seeds (the record's), over `_part_a` and `_part_b`.
async fn cor210_persistent(part: usize) {
    let seeds = gd::seeds(part, 2, 6, 50);
    let _g = gd::gate().await;
    let f = rt::Rt::start(10, 3, 0).await;
    let api = f.api();
    let world = f.c.world.clone();
    for i in 0..3 {
        gd::set_size(&f.c, &api, i, 16_000, 32 << 30, 400 << 30).await;
    }
    for chunk in seeds.chunks(8) {
        let decl = |s: u64, v: u32| {
            cor210_decl(
                &format!("pp{s}"),
                3,
                v,
                s,
                Some(("persistent", "d", Some(256 << 20))),
            )
        };
        let sl = |v: u32| {
            rt::svc(
                &format!("sl{}", chunk[0]),
                &format!("fixture/sl{}:{v}", chunk[0]),
                3,
            )
        };
        for &s in chunk {
            f.deploy(decl(s, 1)).await;
        }
        f.deploy(sl(1)).await;
        for &s in chunk {
            f.wait_ready_pods(&format!("pp{s}"), 3, 150).await;
        }
        f.wait_ready_pods(&format!("sl{}", chunk[0]), 3, 90).await;
        settle().await;
        let machines: BTreeMap<u64, BTreeMap<String, usize>> = chunk
            .iter()
            .map(|&s| {
                (
                    s,
                    f.ctrs(&format!("pp{s}"))
                        .into_iter()
                        .map(|c| (c.alloc, c.machine))
                        .collect(),
                )
            })
            .collect();
        let mut g1 = BTreeMap::new();
        for &s in chunk {
            assert_eq!(machines[&s].len(), 3, "seed {s}: three slots");
            g1.insert(s, gen_of(&f, &format!("pp{s}")).await);
        }
        let mark = world.last_seq();
        let mut deps = BTreeMap::new();
        for &s in chunk {
            deps.insert(s, f.deploy(decl(s, 2)).await);
        }
        let sl_dep = f.deploy(sl(2)).await;
        let t0 = Instant::now();
        let mut samples = 0usize;
        loop {
            let mut all_ready = true;
            for &s in chunk {
                let snap = f.snap(&format!("pp{s}"), &deps[&s]).await;
                assert!(
                    snap.ready() >= 2,
                    "seed {s}: {} ready pods of 3: {}",
                    snap.ready(),
                    rt::summary(&snap.pods)
                );
                assert!(snap.containers.len() <= 3, "seed {s}: containers");
                all_ready &= snap.dep_state == "ready";
                samples += 1;
            }
            all_ready &= f.snap(&format!("sl{}", chunk[0]), &sl_dep).await.dep_state == "ready";
            if all_ready {
                break;
            }
            assert!(
                t0.elapsed() < gd::ROLLOUT,
                "the rollouts did not end in {:?}",
                gd::ROLLOUT
            );
            tokio::time::sleep(ms(200)).await;
        }
        assert!(samples >= 5 * chunk.len(), "{samples} samples");
        for &s in chunk {
            let app = format!("pp{s}");
            let (breaches, max_down, max_live) = slot_replay(&world, &app, mark);
            assert!(
                breaches.is_empty(),
                "seed {s}: stop-then-start broken: {breaches:?}"
            );
            assert_eq!(max_down, 1, "seed {s}: slots are replaced one at a time");
            assert!(max_live <= 3, "seed {s}: {max_live} containers alive");
            let after: BTreeMap<String, usize> = f
                .ctrs(&app)
                .into_iter()
                .map(|c| (c.alloc, c.machine))
                .collect();
            assert_eq!(after, machines[&s], "seed {s}: every slot on its machine");
            assert_eq!(gen_of(&f, &app).await, g1[&s] + 1, "seed {s}");
            assert_eq!(history(&api, &app).await.len(), 2, "seed {s}: one revision");
            let w = &world;
            let app2 = app.clone();
            wait_for(secs(30), "no old container is left", || {
                let app2 = app2.clone();
                async move { live_of(w, &app2).len() == 3 }
            })
            .await;
        }
        let (control, _, control_live) = slot_replay(&world, &format!("sl{}", chunk[0]), mark);
        assert!(
            !control.is_empty() && control_live == 4,
            "negative control: the stateless app surges ({control_live} alive), the detector sees it"
        );
    }
}

/// COR-210 (4), (12), even seeds: default 6 seeds over both parts, `NCA_FULL=1` 50 (the record's
/// count), a full part is 25 seeds in chunks of eight. What is checked and the negative control
/// are in the comment of `cor210_persistent`.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor210_persistent_seeds_part_a() {
    cor210_persistent(0).await;
}

/// COR-210 (4), (12), odd seeds (see `cor210_persistent_seeds_part_a`).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor210_persistent_seeds_part_b() {
    cor210_persistent(1).await;
}

// ═════════════════════════════════ COR-211 ═════════════════════════════════

struct Seed211 {
    app: String,
    ops: Vec<(u64, u8)>,
    next: usize,
    version: u32,
    dep: Option<String>,
    last_kill: Option<Instant>,
}

/// COR-211 (e): 20 seeds of random interleavings of deploys, stops, starts and kills, one app of
/// three pods per seed, all in one cluster (a seed is an app with its own seeded list of five
/// operations at random moments in the first 25 s). Every 250 ms the latest deployment of each app
/// is read; whenever it reads `ready`, the pods of `apps.pods` of that generation are read at once
/// and the deployment is read again: if it still reads `ready` for the same generation as the
/// app's, every placed pod of that generation is ready and their number is the app's desired
/// count (zero violations). Samples taken within 3 s of a kill of that app are skipped (the
/// daemon needs a moment to see a dead container). Negative control: the run must have made at
/// least 200 such checks (so the condition was met often) and seen a deployment that was NOT
/// ready while some pod of its generation was not (a build that derives readiness from the app's
/// ready pod count would read `ready` there, and the check would fail).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor211_a_ready_deployment_has_every_pod_of_its_generation_ready_over_20_seeds() {
    let _g = gd::gate().await;
    let f = rt::Rt::start(8, 3, 0).await;
    let api = f.api();
    let world = f.c.world.clone();
    let mut seeds: Vec<Seed211> = Vec::new();
    for n in 0..20u64 {
        let mut rng = Rng::new(n + 1);
        let mut ops: Vec<(u64, u8)> = (0..5)
            .map(|_| (500 + rng.below(24_500), rng.below(5) as u8))
            .collect();
        ops.sort();
        seeds.push(Seed211 {
            app: format!("sd{n}"),
            ops,
            next: 0,
            version: 0,
            dep: None,
            last_kill: None,
        });
    }
    let decl = |s: &Seed211| {
        rt::svc(&s.app, &format!("fixture/{}:1", s.app), 3).env("V", &s.version.to_string())
    };
    for s in seeds.iter_mut() {
        let d = api.deploy(decl(s)).await.ok();
        s.dep = Some(dep_id(&d));
    }
    let start = Instant::now();
    let (mut checks, mut violations, mut not_ready_with_unready_pods) =
        (0usize, Vec::new(), 0usize);
    loop {
        let t = start.elapsed().as_millis() as u64;
        for s in seeds.iter_mut() {
            while s.next < s.ops.len() && s.ops[s.next].0 <= t {
                match s.ops[s.next].1 {
                    0 | 1 => {
                        s.version += 1;
                        let d = api.deploy(decl(s)).await.ok();
                        s.dep = Some(dep_id(&d));
                    }
                    2 => {
                        api.app_action(&s.app, "stop").await.ok();
                    }
                    3 => {
                        api.app_action(&s.app, "start").await.ok();
                    }
                    _ => {
                        let alloc = world
                            .running_of(&format!("{}/main/", s.app))
                            .first()
                            .and_then(|c| c.alloc());
                        if let Some(a) = alloc {
                            world.crash(&a);
                            s.last_kill = Some(Instant::now());
                        }
                    }
                }
                s.next += 1;
            }
            let Some(dep) = s.dep.clone() else { continue };
            if s.last_kill.is_some_and(|k| k.elapsed() < secs(3)) {
                continue;
            }
            let d = api.deployment_status(&dep).await;
            if d.status != 200 {
                continue;
            }
            let g = d.json["apps"][0]["generation"].as_u64();
            let pods = api.pods(&s.app).await;
            let st = api.app_status(&s.app).await.json;
            let at_g: Vec<&Value> = pods
                .iter()
                .filter(|p| p["generation"].as_u64() == g)
                .filter(|p| !p["machine_id"].is_null())
                .filter(|p| !matches!(p["status"].as_str(), Some("draining" | "stopped")))
                .collect();
            let all_ready = at_g.iter().all(|p| p["ready"] == json!(true));
            let desired = st["desired_pods"].as_u64();
            if d.json["state"] != json!("ready") {
                if !at_g.is_empty() && !all_ready {
                    not_ready_with_unready_pods += 1;
                }
                continue;
            }
            let d2 = api.deployment_status(&dep).await;
            if d2.json["state"] != json!("ready")
                || st["generation"].as_u64() != g
                || s.last_kill.is_some_and(|k| k.elapsed() < secs(3))
            {
                continue;
            }
            checks += 1;
            if !all_ready || Some(at_g.len() as u64) != desired {
                violations.push(format!(
                    "{} generation {g:?}: deployment ready, desired {desired:?}, pods {}",
                    s.app,
                    rt::summary(&pods)
                ));
            }
        }
        let over = t > 26_000;
        if over && seeds.iter().all(|s| s.next >= s.ops.len()) {
            break;
        }
        assert!(start.elapsed() < secs(150), "the seeds did not finish");
        tokio::time::sleep(ms(250)).await;
    }
    assert!(
        violations.is_empty(),
        "{} violations: {:?}",
        violations.len(),
        &violations[..violations.len().min(5)]
    );
    assert!(checks >= 200, "only {checks} checks of a ready deployment");
    assert!(
        not_ready_with_unready_pods > 0,
        "negative control: no sample saw a deployment not ready while a pod of its generation was not"
    );
}

// ═════════════════════════════════ COR-203 ═════════════════════════════════

struct Seed203 {
    app: String,
    image: String,
    rng: Rng,
    scale: u32,
    cpu_k: u32,
    label_k: u32,
    steps: u32,
    pins: BTreeSet<String>,
    moved: BTreeSet<String>,
    tags: u64,
    next_at: Instant,
    unchanged_ok: u32,
    last_pin: String,
}

fn decl203(s: &Seed203) -> AppJson {
    small(&s.app)
        .image(&s.image)
        .cpu(0.02 + s.cpu_k as f64 * 0.001)
        .memory(8 * MIB)
        .scale(s.scale)
        .label("l", &s.label_k.to_string())
}

/// COR-203 on three machines, 50 seeds in one run (50 apps with up to three pods and 10
/// operations each; the seeds run interleaved in one cluster): each seed is an app whose tag a
/// fake registry moves at random steps, between identical redeploys (`unchanged`, no revision),
/// label changes (no rollout), `cpu` changes (a rollout), scale-ups, a crash of one of its
/// containers and `refresh_images`. Over the whole run, for every container ever created on
/// any machine: its image is `repo@sha256:<pin>` where the pin is the digest the tag had at the
/// first deploy or at a refresh, never a digest the tag only moved to (zero generations with a
/// digest that was never pinned), and no generation holds two digests; the newest revision's
/// `resolved_images` names the last pin; an identical redeploy after a tag move is `unchanged`.
/// Negative control: each seed moved its tag at least once, so a build that resolves the tag at
/// each container start would show a moved digest in some container (the set of moved-only
/// digests is non-empty and none of them is ever seen).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor203_fifty_seeds_of_moving_tags_never_run_a_digest_that_was_not_pinned() {
    let _g = gd::gate().await;
    let f = rt::Rt::start(4, 3, 0).await;
    let api = f.api();
    let world = f.c.world.clone();
    for i in 0..3 {
        gd::set_size(&f.c, &api, i, 16_000, 32 << 30, 100 << 30).await;
    }
    let mut seeds: Vec<Seed203> = (0..50u64)
        .map(|n| Seed203 {
            app: format!("tg{n}"),
            image: format!("fx/tg{n}:1"),
            rng: Rng::new(1000 + n),
            scale: 1 + (n % 2) as u32,
            cpu_k: 0,
            label_k: 0,
            steps: 0,
            pins: BTreeSet::new(),
            moved: BTreeSet::new(),
            tags: n << 32,
            next_at: Instant::now(),
            unchanged_ok: 0,
            last_pin: String::new(),
        })
        .collect();
    for s in seeds.iter_mut() {
        let pin = world.resolve(&format!("docker.io/{}", s.image));
        s.last_pin = pin.clone();
        s.pins.insert(pin);
        api.deploy(decl203(s)).await.ok();
    }
    let start = Instant::now();
    loop {
        let mut busy = false;
        for s in seeds.iter_mut() {
            if s.steps >= 10 || Instant::now() < s.next_at {
                busy |= s.steps < 10;
                continue;
            }
            busy = true;
            s.steps += 1;
            s.next_at = Instant::now() + ms(50 + s.rng.below(300));
            let tag = format!("docker.io/{}", s.image);
            match s.rng.below(7) {
                0 | 4 => {
                    s.tags += 1;
                    let d = format!("sha256:{:064x}", (s.tags as u128) | (1u128 << 100));
                    world.set_tag(&tag, &d);
                    if !s.pins.contains(&d) {
                        s.moved.insert(d);
                    }
                }
                1 => {
                    let d = api.deploy(decl203(s)).await.ok();
                    assert_eq!(
                        action(&d),
                        "unchanged",
                        "{}: an identical redeploy after a tag move: {d}",
                        s.app
                    );
                    s.unchanged_ok += 1;
                }
                2 => {
                    s.label_k += 1;
                    let d = api.deploy(decl203(s)).await.ok();
                    assert!(!rolls_out(&d), "{}: a label change rolled out: {d}", s.app);
                }
                3 => {
                    s.cpu_k += 1;
                    api.deploy(decl203(s)).await.ok();
                }
                5 => {
                    let alloc = world
                        .running_of(&format!("{}/main/", s.app))
                        .first()
                        .and_then(|c| c.alloc());
                    if let Some(a) = alloc {
                        world.crash(&a);
                    }
                    if s.scale < 3 {
                        s.scale += 1;
                        api.deploy(decl203(s)).await.ok();
                    }
                }
                _ => {
                    let want = world.resolve(&tag);
                    deploy_refresh(&api, decl203(s)).await.ok();
                    s.moved.remove(&want);
                    s.last_pin = want.clone();
                    s.pins.insert(want);
                }
            }
        }
        if !busy {
            break;
        }
        assert!(start.elapsed() < secs(120), "the seeds' steps did not end");
        tokio::time::sleep(ms(80)).await;
    }
    // Convergence: each app has `scale` running containers, all at its newest generation.
    let w = &world;
    let sd = &seeds;
    wait_for(secs(240), "every app converged", || async move {
        sd.iter().all(|s| {
            let v = pods(w, &s.app);
            let top = max_gen(w, &s.app);
            v.len() == s.scale as usize && v.iter().all(|c| c.generation() == Some(top))
        })
    })
    .await;
    let mut moved_all = 0;
    for s in &seeds {
        let all: Vec<_> = world
            .containers()
            .into_iter()
            .filter(|c| {
                c.alloc()
                    .is_some_and(|a| a.starts_with(&format!("{}/main/", s.app)))
            })
            .collect();
        assert!(!all.is_empty());
        let mut per_gen: BTreeMap<u64, BTreeSet<String>> = BTreeMap::new();
        for c in &all {
            let digest = c.spec.image.0.rsplit('@').next().unwrap().to_string();
            assert!(
                s.pins.contains(&digest),
                "{}: a container ran {} which was never pinned (pins {:?}, only moved {:?})",
                s.app,
                c.spec.image.0,
                s.pins,
                s.moved
            );
            assert!(!s.moved.contains(&digest), "{}: ran a moved digest", s.app);
            per_gen
                .entry(c.generation().unwrap_or(0))
                .or_default()
                .insert(digest);
        }
        for (g, d) in &per_gen {
            assert_eq!(d.len(), 1, "{}: generation {g} holds {d:?}", s.app);
        }
        let newest = history(&api, &s.app).await;
        assert!(
            newest[0]["resolved_images"]
                .to_string()
                .contains(&s.last_pin),
            "{}: the newest revision pins {} not {}",
            s.app,
            newest[0]["resolved_images"],
            s.last_pin
        );
        moved_all += s.moved.len() + s.pins.len().saturating_sub(1);
    }
    assert!(
        moved_all >= 30,
        "the registry moved tags in too few steps: {moved_all}"
    );
}

// ═════════════════════════════════ COR-207 (2): argument orders ═════════════════════════════════

/// The ten apps of the COR-207 (2) batch: a label on each, and per app an env value, a cpu value
/// or a route; `tweak` changes the env of the first app (the control batch).
fn cor207_decl(i: usize, tweak: bool) -> Value {
    let n = format!("o{i}");
    let mut a = small(&n).scale(0).label("n", &i.to_string());
    if i % 3 == 0 {
        a = a.env("A", if tweak { "c" } else { "b" });
    }
    if i % 3 == 1 {
        a = a.cpu(0.05 + 0.01 * i as f64);
    }
    if i % 3 == 2 {
        a = a.route(&format!("{n}.example.com"), "/");
    }
    a.build()
}

/// What one fresh cluster ends with after a batch in a given order: the answer's `action`, the
/// revision it advanced by, its changes as a set, and `get` of every app.
async fn cor207_outcome(
    slot: u8,
    order: &[usize],
    tweak: bool,
) -> (String, u64, BTreeSet<String>, Vec<Value>) {
    let (mut c, vs) = three(slot).await;
    let r0 = vs[0].revision().await;
    let d = vs[order[0] % 3]
        .deploy_batch(order.iter().map(|i| cor207_decl(*i, tweak)).collect())
        .await
        .ok();
    assert_eq!(d["kind"], json!("batch"), "{d}");
    let set: BTreeSet<String> = changes(&d)
        .iter()
        .map(|c| {
            format!(
                "{} {} {} {}",
                c["action"], c["kind"], c["resource_id"], c["requires_rollout"]
            )
        })
        .collect();
    let mut apps = Vec::new();
    for i in 0..10 {
        apps.push(vs[(i + 1) % 3].get_app(&format!("o{i}")).await.ok());
    }
    let out = (action(&d).to_string(), rev(&d) - r0, set, apps);
    c.shutdown_all().await;
    out
}

/// COR-207 (2): the same batch of ten apps in five seeded argument orders (all different, the
/// first the natural one) on five fresh 3-controller clusters, each sent through another
/// controller: the answer's action and revision step, the set of changes (action, kind, resource,
/// `requires_rollout`) and the `get` of every app read through another controller are identical.
/// Each cluster advances the revision by one and lists ten `create` changes. Negative control: a
/// sixth cluster gets the same batch with one declaration changed (the env of `o0`) and its
/// `get` of `o0` differs, so the comparison can fail. 5 orders is the record's count (no
/// smaller default); about a minute.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor207_five_argument_orders_on_five_clusters_give_one_outcome() {
    let _g = gd::gate().await;
    let slot = gd::slot();
    let mut orders: Vec<Vec<usize>> = vec![(0..10).collect()];
    for seed in 1..5u64 {
        let mut rng = Rng::new(seed ^ 0x207);
        let mut o: Vec<usize> = (0..10).collect();
        for i in (1..o.len()).rev() {
            o.swap(i, rng.below(i as u64 + 1) as usize);
        }
        orders.push(o);
    }
    let distinct: BTreeSet<&Vec<usize>> = orders.iter().collect();
    assert_eq!(distinct.len(), 5, "five different orders: {orders:?}");
    let mut outcomes = Vec::new();
    for o in &orders {
        outcomes.push(cor207_outcome(slot.id(), o, false).await);
    }
    for (k, out) in outcomes.iter().enumerate() {
        assert_eq!(
            out, &outcomes[0],
            "order {k} {:?} differs from the first",
            orders[k]
        );
    }
    assert_eq!(outcomes[0].1, 1, "one revision for the batch");
    assert_eq!(
        outcomes[0]
            .2
            .iter()
            .filter(|c| c.contains("\"create\" \"app\""))
            .count(),
        10,
        "{:?}",
        outcomes[0].2
    );
    let control = cor207_outcome(slot.id(), &orders[0], true).await;
    assert_ne!(
        control.3[0], outcomes[0].3[0],
        "negative control: a changed declaration reads differently"
    );
}

// ═════════════════════════════════ COR-208 (4): sampled readiness ═════════════════════════════════

/// A sampler of one app every 100 ms: the ready and running pod counts of `apps.status`, the
/// generation, the set of running containers and the number of runtime `create` or `start` calls
/// for the app after `mark`. Whatever differs from `base` is a problem (one line each).
fn cor208_sampler(
    api: V2,
    world: Arc<support::fakes::FakeWorld>,
    app: &'static str,
    base_ids: BTreeSet<String>,
    base_gen: u64,
    mark: u64,
    stop: Arc<AtomicBool>,
) -> tokio::task::JoinHandle<(usize, Vec<String>)> {
    tokio::spawn(async move {
        let (mut samples, mut problems) = (0usize, Vec::new());
        let prefix = format!("{app}/main/");
        while !stop.load(Ordering::SeqCst) {
            let s = api.app_status(app).await;
            if s.status == 200 {
                let (ready, running, generation) = (
                    s.json["ready_pods"].as_u64(),
                    s.json["running_pods"].as_u64(),
                    s.json["generation"].as_u64(),
                );
                let ids: BTreeSet<String> = world
                    .running_of(&prefix)
                    .iter()
                    .map(|c| c.id.clone())
                    .collect();
                let started = world
                    .calls()
                    .iter()
                    .filter(|c| {
                        c.seq > mark
                            && matches!(
                                c.op,
                                support::fakes::Op::Create | support::fakes::Op::Start
                            )
                            && c.alloc.as_deref().is_some_and(|a| a.starts_with(&prefix))
                    })
                    .count();
                if ready != Some(3) || running != Some(3) {
                    problems.push(format!("ready {ready:?} running {running:?}"));
                }
                if generation != Some(base_gen) {
                    problems.push(format!("generation {generation:?}"));
                }
                if ids != base_ids {
                    problems.push(format!("containers {ids:?}"));
                }
                if started > 0 {
                    problems.push(format!("{started} container starts"));
                }
                samples += 1;
            }
            tokio::time::sleep(ms(100)).await;
        }
        (samples, problems)
    })
}

/// COR-208 (4): a 3-pod app with two routes, ready, on 3 controllers, and a second app `peer`.
/// Steps in turn: a labels change, a handler added, the handler changed, a route added on a new
/// path, the route's path changed, the route removed, a connection deployed, the connection
/// removed. A sampler reads the app every 100 ms through the whole sequence (about 25 s): ready
/// and running pods are 3 at every sample, the generation and the three container ids are the
/// first ones, and the runtime made no `create` or `start` call for the app. Each step's answer is
/// an `updated` revision without `requires_rollout` (the connection steps are other resources).
/// Positive control with a second sampler: an image change in the same sequence replaces all 3
/// pods (new generation, new container ids) and that sampler reports it, so a sampler that
/// cannot fail is ruled out; the control also stands for the build that treats a labels change as
/// a rollout field (its first step would change the container ids). The live 20 req/s run is
/// the live step's.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor208_readiness_stays_three_through_label_handler_route_and_connection_steps() {
    let _g = gd::gate().await;
    let f = rt::Rt::start(3, 3, 0).await;
    let api = f.api();
    let world = f.c.world.clone();
    let mut doc = rt::svc("web", "fixture/web:1", 3)
        .route("web.example.com", "/a")
        .route("web.example.com", "/b")
        .label("tier", "a")
        .build();
    let first = f.deploy(doc.clone()).await;
    f.deploy(rt::svc("peer", "fixture/peer:1", 1)).await;
    f.wait_ready_pods("web", 3, 120).await;
    f.wait_ready_pods("peer", 1, 120).await;
    settle().await;
    let base_ids: BTreeSet<String> = f.ctrs("web").into_iter().map(|c| c.id).collect();
    assert_eq!(base_ids.len(), 3);
    let base_gen = gen_of(&f, "web").await;
    let mark = world.last_seq();
    let stop = Arc::new(AtomicBool::new(false));
    let sampler = cor208_sampler(
        api.clone(),
        world.clone(),
        "web",
        base_ids.clone(),
        base_gen,
        mark,
        stop.clone(),
    );
    type Step = (&'static str, fn(&mut Value));
    let steps: [Step; 6] = [
        ("labels", |d| d["labels"]["extra"] = json!("x")),
        ("handler added", |d| {
            d["handlers"] = json!([hdl("shop/h:1")])
        }),
        ("handler changed", |d| {
            d["handlers"][0]["timeout"] = json!(60_000)
        }),
        ("route added", |d| {
            d["routes"]
                .as_array_mut()
                .expect("routes")
                .push(json!({"domain": "web.example.com", "path": "/new", "https": true}))
        }),
        ("route path changed", |d| {
            d["routes"][2]["path"] = json!("/newer")
        }),
        ("route removed", |d| {
            d["routes"].as_array_mut().expect("routes").pop();
        }),
    ];
    let mut revision = rev(&first);
    for (label, edit) in steps {
        edit(&mut doc);
        let r = api.deploy(doc.clone()).await.ok();
        assert_eq!(action(&r), "updated", "{label}: {r}");
        assert!(rev(&r) > revision, "{label}: {r}");
        revision = rev(&r);
        assert!(!rolls_out(&r), "{label}: requires_rollout: {r}");
        tokio::time::sleep(secs(2)).await;
    }
    let conn = cw::conn_json("web", "peer", "tcp", false);
    api.conn_put(conn.clone()).await.ok();
    tokio::time::sleep(secs(2)).await;
    api.conn_remove(&cw::derived_connection_id(&conn))
        .await
        .ok();
    tokio::time::sleep(secs(2)).await;
    stop.store(true, Ordering::SeqCst);
    let (samples, problems) = sampler.await.expect("sampler");
    assert!(samples >= 100, "the sampler hardly ran: {samples} samples");
    assert!(
        problems.is_empty(),
        "pods changed during the steps: {problems:?}"
    );
    assert_eq!(gen_of(&f, "web").await, base_gen);

    // Positive control: an image change replaces all three pods and the sampler says so.
    let stop2 = Arc::new(AtomicBool::new(false));
    let control = cor208_sampler(
        api.clone(),
        world.clone(),
        "web",
        base_ids.clone(),
        base_gen,
        mark,
        stop2.clone(),
    );
    doc["pod_spec"]["image"] = json!("fixture/web:2");
    let d = api.deploy(doc).await.ok();
    assert!(rolls_out(&d), "{d}");
    f.wait_ready(&d, 150).await;
    wait_for(secs(60), "the old pods are gone", || async {
        f.ctrs("web").len() == 3
    })
    .await;
    stop2.store(true, Ordering::SeqCst);
    let (_, flagged) = control.await.expect("sampler");
    assert!(
        flagged.iter().any(|p| p.starts_with("containers"))
            && flagged.iter().any(|p| p.starts_with("generation"))
            && flagged.iter().any(|p| p.contains("container starts")),
        "negative control: the sampler sees the replacement: {flagged:?}"
    );
    let after: BTreeSet<String> = f.ctrs("web").into_iter().map(|c| c.id).collect();
    assert!(after.is_disjoint(&base_ids), "all three pods were replaced");
    assert_eq!(gen_of(&f, "web").await, base_gen + 1);
}

// ═════════════════════════════════ COR-218 (9): redelivery after a leader kill ═════════════════════════════════

/// What COR-218 demands of the attempts of one event: the header id is the body's id, every
/// attempt carries the bytes of the first, and the signing secret is in none.
fn cor218_identical(attempts: &[&gd::Got]) -> Result<(), String> {
    let first = attempts.first().ok_or("no attempt")?;
    let body0: Value = serde_json::from_slice(&first.body).map_err(|e| e.to_string())?;
    for a in attempts {
        let body: Value = serde_json::from_slice(&a.body).map_err(|e| e.to_string())?;
        if a.event_id != body["id"].as_u64() {
            return Err(format!(
                "header id {:?} but body id {}",
                a.event_id, body["id"]
            ));
        }
        if body["id"] != body0["id"] || a.body != first.body {
            return Err(format!("attempt {} differs from the first", a.attempt));
        }
        if String::from_utf8_lossy(&a.body).contains(HOOK_SECRET) {
            return Err("the signing secret is in a body".into());
        }
    }
    Ok(())
}

/// One seed of COR-218 (9) on the shared 3-voter cluster: webhook `w{seed}` on `volume.*` and
/// `machine.idle`; the receiver holds its first request for longer than the daemon's timeout (the
/// event is sent, the answer never reaches the sender), the leader is killed while it holds it, and
/// later requests alternate between 500 and 200 (every second request fails). Six events of four
/// matching and two other types are committed (the first before the kill, the rest after it).
/// Expected: every committed matching event id is received at least once and nothing else, every
/// repeat is byte-identical to the first attempt with the same id, at least one event was received
/// before the kill and again after it (the precondition), the log ends `delivered` for all.
/// Negative control: the same check run over a copy in which one repeat carries another id (the
/// send-time id of a build that mints one per attempt) fails.
async fn cor218_seed(env: &mut cw::Env, hook: &gd::Hook, seed: u64) {
    let name = format!("w{seed}");
    let path = format!("/{name}");
    let pats = vec!["volume.*", "machine.idle"];
    let api = env.v2(env.c.leader().await);
    let head = api.event_head().await;
    api.wh_put(cw::wh_json(&name, &hook.url_at(&path), &pats, HOOK_KEY))
        .await
        .ok();
    let kinds = [
        "volume.create",
        "route.ready",
        "volume.attach",
        "machine.idle",
        "run.started",
        "volume.detach",
    ];
    let mut rng = Rng::new(seed ^ 0x218);
    support::v2_secrets_events::inject(&env.c, kinds[0], json!({"seed": seed, "n": 0})).await;
    let arrived = |hook: &gd::Hook| hook.got().iter().filter(|g| g.path == path).count();
    wait_for(
        secs(60),
        "the first request reached the receiver",
        || async { arrived(hook) >= 1 },
    )
    .await;
    tokio::time::sleep(ms(rng.below(200))).await;
    let kill_at = arrived(hook);
    let leader = env.c.leader().await;
    env.c.kill(leader).await;
    for (n, kind) in kinds.iter().enumerate().skip(1) {
        support::v2_secrets_events::inject(&env.c, kind, json!({"seed": seed, "n": n})).await;
    }
    env.c.start(leader).await;
    env.c.wait_serving(leader).await;
    let api = env.v2(env.c.leader().await);
    let want = loop {
        let events = api.events_all(&[]).await;
        let want = cw::matching_ids(&events, &pats, head);
        assert!(want.len() >= 4, "seed {seed}: matching events: {want:?}");
        cw::wait_delivered(&api, &name, &want, secs(180)).await;
        tokio::time::sleep(secs(1)).await;
        if cw::matching_ids(&api.events_all(&[]).await, &pats, head) == want {
            break want;
        }
    };
    let got: Vec<gd::Got> = hook.got().into_iter().filter(|g| g.path == path).collect();
    let delivered: BTreeSet<u64> = got.iter().filter_map(|g| g.event_id).collect();
    assert_eq!(
        delivered,
        want.iter().copied().collect::<BTreeSet<_>>(),
        "seed {seed}: the ids received are the committed matching events"
    );
    let mut redelivered = 0;
    for id in &delivered {
        let attempts: Vec<&gd::Got> = got.iter().filter(|g| g.event_id == Some(*id)).collect();
        cor218_identical(&attempts).unwrap_or_else(|e| panic!("seed {seed}: event {id}: {e}"));
        let before = got[..kill_at].iter().any(|g| g.event_id == Some(*id));
        let after = got[kill_at..].iter().any(|g| g.event_id == Some(*id));
        if before && after {
            redelivered += 1;
        }
        if attempts.len() >= 2 {
            let mut tampered: Vec<gd::Got> = attempts.iter().map(|g| (*g).clone()).collect();
            let mut body: Value = serde_json::from_slice(&tampered[1].body).unwrap();
            body["id"] = json!(id + 1_000_000);
            tampered[1].body = serde_json::to_vec(&body).unwrap();
            tampered[1].event_id = Some(id + 1_000_000);
            let refs: Vec<&gd::Got> = tampered.iter().collect();
            assert!(
                cor218_identical(&refs).is_err(),
                "seed {seed}: negative control: a repeat with another id is caught"
            );
        }
    }
    assert!(
        redelivered >= 1,
        "seed {seed}: precondition: an event sent before the kill was redelivered after it"
    );
    let log = api.wh_deliveries(&name).await;
    for id in &want {
        assert_eq!(
            cw::delivery_of(&log, *id).map(|d| d["state"].clone()),
            Some(json!("delivered")),
            "seed {seed}: event {id}"
        );
    }
}

async fn cor218_seeds(part: usize) {
    let seeds = gd::seeds(part, 3, 3, 50);
    let _g = gd::gate().await;
    let mut env = cw::Env::new([3, 4, 7][part], 3, Some(cw::hooks)).await;
    let counts = Arc::new(std::sync::Mutex::new(BTreeMap::<String, usize>::new()));
    let hook = gd::Hook::start(move |path, _id, _attempt| {
        let mut m = counts.lock().unwrap();
        let n = m.entry(path.to_string()).or_default();
        let k = *n;
        *n += 1;
        match k {
            0 => Do::Stall,
            k if k % 2 == 1 => Do::Status(500),
            _ => Do::Status(200),
        }
    })
    .await;
    env.api().secret_put(HOOK_KEY, HOOK_SECRET).await.ok();
    for seed in seeds {
        cor218_seed(&mut env, &hook, seed).await;
    }
    env.shutdown().await;
}

/// COR-218 (9): the leader dies between a successful send and the cursor commit. Per seed: a
/// webhook on `volume.*` and `machine.idle` and a receiver that holds the first request past the
/// daemon's timeout while the leader is killed and answers every second later request with a 500;
/// six events (four matching) on 3 voters. Every matching event id arrives at least once and no
/// other; every repeat (a retry, or a redelivery by the new leader after the kill: the precondition
/// asserts at least one per seed) has the same id and byte-identical data; the log ends
/// `delivered`. Negative control inside: the same check fails on a repeat that carries another id.
/// The kill happens while the receiver still holds the request, so what the old leader sent is
/// known to the receiver and never acknowledged to it: that is the window "sent, cursor not
/// committed" without a hook in the daemon. Counts: record 50 seeds, default 3 (one per part),
/// `NCA_FULL=1` 50 over three parts (17, 17 and 16 seeds, measured about 3.5 s per seed: part c, 16 seeds, in about a minute).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor218_seeds_part_a() {
    cor218_seeds(0).await;
}

/// COR-218 (9), seeds 1, 4, 7, ... (see `cor218_seeds_part_a`).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor218_seeds_part_b() {
    cor218_seeds(1).await;
}

/// COR-218 (9), seeds 2, 5, 8, ... (see `cor218_seeds_part_a`).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor218_seeds_part_c() {
    cor218_seeds(2).await;
}

// ═════════════════════════════════ COR-211 (i) and COR-213 (6) ═════════════════════════════════

/// COR-211 (i): an identical deploy of an app whose rollout is in progress commits nothing
/// (`unchanged`, same revision) and its deployment follows the generation that is rolling out:
/// the same generation as the deploy that started the rollout, `rolling_out` (not `ready`) for 6 s
/// while the new pods are held not ready although the app still has three ready pods of the old
/// generation (negative control: a status derived from the app's current ready count would read
/// `ready` at once, and the sampled ready count shows that count is 3), then `ready` for both
/// deployments once the held pods pass, with every pod of the new generation.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor211_an_identical_deploy_during_a_rollout_follows_that_generation() {
    let _g = gd::gate().await;
    let f = rt::Rt::start(5, 3, 0).await;
    let api = f.api();
    let d1 = f.deploy(rt::svc("w", "fixture/w:1", 3)).await;
    f.wait_ready(&d1, 90).await;
    let v2 = f.digest("fixture/w:2");
    f.health(&v2, false, true);
    let d2 = f.deploy(rt::svc("w", "fixture/w:2", 3)).await;
    let g2 = generation(&api, &d2).await;
    wait_for(secs(60), "the rollout is under way", || async {
        f.dep(&d2).await["state"] == json!("rolling_out")
    })
    .await;
    let revision = api.revision().await;
    let d3 = f.deploy(rt::svc("w", "fixture/w:2", 3)).await;
    assert_eq!(action(&d3), "unchanged", "{d3}");
    assert_eq!(
        api.revision().await,
        revision,
        "an unchanged deploy moved the revision"
    );
    assert_eq!(
        generation(&api, &d3).await,
        g2,
        "the deployment follows the rolling generation"
    );
    let t0 = Instant::now();
    while t0.elapsed() < secs(6) {
        let s = f.snap("w", &d3).await;
        assert_eq!(
            s.dep_state,
            "rolling_out",
            "{:?} {}",
            s.dep_message,
            rt::summary(&s.pods)
        );
        assert_eq!(
            s.ready(),
            3,
            "control: the app has three ready pods the whole time: {}",
            rt::summary(&s.pods)
        );
        tokio::time::sleep(ms(200)).await;
    }
    f.health(&v2, true, true);
    let st = f.wait_ready(&d3, 150).await;
    assert_eq!(st["state"], json!("ready"));
    assert_eq!(
        f.dep(&d2).await["state"],
        json!("ready"),
        "the first deployment of g2 too"
    );
    let pods = f.pods("w").await;
    assert_eq!(pods.len(), 3, "{}", rt::summary(&pods));
    assert!(
        pods.iter()
            .all(|p| p["generation"] == json!(g2) && p["ready"] == json!(true)),
        "{}",
        rt::summary(&pods)
    );
}

/// COR-213 (6): there are no lifecycle hooks. A pod spec with `lifecycle`, `pre_stop`,
/// `post_start` or `stop_signal` is refused as `invalid` with its path and commits nothing (the
/// revision and the app list stay); the same declaration without the field is accepted (control:
/// the refusal is about the field).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor213_lifecycle_hooks_are_not_a_field_of_the_pod_spec() {
    let _g = gd::gate().await;
    let slot = gd::slot();
    let (mut c, v) = one(slot.id()).await;
    let r0 = v.revision().await;
    for (field, value) in [
        (
            "lifecycle",
            json!({"pre_stop": {"command": ["sh", "-c", "sleep 5"]}}),
        ),
        ("pre_stop", json!({"command": ["sh", "-c", "sleep 5"]})),
        ("post_start", json!({"command": ["true"]})),
        ("stop_signal", json!("SIGINT")),
    ] {
        let mut a = small("lc").scale(0).build();
        a["pod_spec"][field] = value;
        let r = v.deploy(a).await;
        assert_eq!(
            class(&r).0,
            400,
            "{field}: expected 400 invalid, got {} {}",
            r.status,
            r.summary()
        );
        assert_eq!(class(&r).1, "invalid", "{field}: {}", r.summary());
        assert!(
            r.text().contains(field),
            "{field}: the error names the field: {}",
            r.summary()
        );
        assert_eq!(
            v.revision().await,
            r0,
            "{field}: a refused deploy committed"
        );
        v.get_app("lc").await.expect_error(404, "not_found");
    }
    let ok = v.deploy(small("lc").scale(0).build()).await;
    assert!(ok.status == 200 || ok.status == 201, "{}", ok.summary());
    assert_eq!(v.revision().await, r0 + 1);
    c.shutdown_all().await;
}
