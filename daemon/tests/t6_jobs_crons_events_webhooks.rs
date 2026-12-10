//! T6 `jobs_crons_events_webhooks` (plan, Tests): job retries and timeout with distinct
//! attempts; each cron occurrence runs once across a leader failover for `allow`, `forbid`,
//! `replace`; event cursor resumes; webhooks are signed, retried with backoff and delivered
//! at least once across a leader kill.
//! Guarantees: G16 G17. Spec properties: Cron C02–C07 (`G17_OneRunPerOccurrence`,
//! `ForbidNeverOverlaps`, `ReplaceStopsBeforeStart`, `AttemptIdsDistinct`, `AttemptsBounded`),
//! Webhook W02, W03, W06 (`G16_EveryEventDelivered`, `StableEventId`, `WatchNoGap`).

mod support;

use nabedra_container_apps::types::*;
use std::collections::{BTreeMap, BTreeSet};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use support::*;
use tokio::io::{AsyncReadExt, AsyncWriteExt};

/// One request the webhook receiver got.
#[derive(Clone, Debug)]
struct Delivery {
    at: Instant,
    signature: Option<String>,
    body: Vec<u8>,
    answered: u16,
}

/// The PEM file of the CA that signed the receiver's certificate; the daemons trust it as an
/// extra webhook root (`NodeConfig.extra_webhook_roots`, DECISIONS 7).
static WEBHOOK_ROOT: std::sync::OnceLock<std::path::PathBuf> = std::sync::OnceLock::new();

/// An HTTPS/1.1 receiver (cluster webhooks are HTTPS only in 1.1.0): the first `fail_first`
/// requests get 500, the rest 200. Its certificate is for 127.0.0.1 and signed by a CA that
/// is written to [`WEBHOOK_ROOT`], so call this before starting the cluster.
async fn receiver(fail_first: usize) -> (std::net::SocketAddr, Arc<Mutex<Vec<Delivery>>>) {
    let ca_key = rcgen::KeyPair::generate().unwrap();
    let mut ca_params = rcgen::CertificateParams::new(Vec::<String>::new()).unwrap();
    ca_params.is_ca = rcgen::IsCa::Ca(rcgen::BasicConstraints::Constrained(0));
    ca_params
        .distinguished_name
        .push(rcgen::DnType::CommonName, "t6 webhook CA");
    let ca_cert = ca_params.clone().self_signed(&ca_key).unwrap();
    let issuer = rcgen::Issuer::new(ca_params, ca_key);
    let leaf_key = rcgen::KeyPair::generate().unwrap();
    let leaf = rcgen::CertificateParams::new(vec!["127.0.0.1".to_string()])
        .unwrap()
        .signed_by(&leaf_key, &issuer)
        .unwrap();
    let root = std::env::temp_dir().join(format!("t6-webhook-root-{}.pem", std::process::id()));
    std::fs::write(&root, ca_cert.pem()).unwrap();
    WEBHOOK_ROOT.set(root).unwrap();
    let server = rustls::ServerConfig::builder_with_provider(Arc::new(
        rustls::crypto::ring::default_provider(),
    ))
    .with_safe_default_protocol_versions()
    .unwrap()
    .with_no_client_auth()
    .with_single_cert(
        vec![leaf.der().clone(), ca_cert.der().clone()],
        rustls::pki_types::PrivateKeyDer::Pkcs8(rustls::pki_types::PrivatePkcs8KeyDer::from(
            leaf_key.serialize_der(),
        )),
    )
    .unwrap();
    let acceptor = tokio_rustls::TlsAcceptor::from(Arc::new(server));

    let l = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = l.local_addr().unwrap();
    let got: Arc<Mutex<Vec<Delivery>>> = Default::default();
    let g = got.clone();
    tokio::spawn(async move {
        loop {
            let Ok((tcp, _)) = l.accept().await else {
                continue;
            };
            let g = g.clone();
            let acceptor = acceptor.clone();
            tokio::spawn(async move {
                let Ok(mut s) = acceptor.accept(tcp).await else {
                    return;
                };
                let mut buf = Vec::new();
                let mut tmp = [0u8; 8192];
                let head_end = loop {
                    let Ok(n) = s.read(&mut tmp).await else {
                        return;
                    };
                    if n == 0 {
                        return;
                    }
                    buf.extend_from_slice(&tmp[..n]);
                    if let Some(p) = buf.windows(4).position(|w| w == b"\r\n\r\n") {
                        break p + 4;
                    }
                };
                let head = String::from_utf8_lossy(&buf[..head_end]).to_string();
                let header = |name: &str| {
                    head.lines().find_map(|l| {
                        let (k, v) = l.split_once(':')?;
                        k.trim()
                            .eq_ignore_ascii_case(name)
                            .then(|| v.trim().to_string())
                    })
                };
                let len: usize = header("content-length")
                    .and_then(|v| v.parse().ok())
                    .unwrap_or(0);
                while buf.len() < head_end + len {
                    let Ok(n) = s.read(&mut tmp).await else {
                        return;
                    };
                    if n == 0 {
                        break;
                    }
                    buf.extend_from_slice(&tmp[..n]);
                }
                let body = buf[head_end..(head_end + len).min(buf.len())].to_vec();
                let status = {
                    let mut g = g.lock().unwrap();
                    let status = if g.len() < fail_first { 500 } else { 200 };
                    g.push(Delivery {
                        at: Instant::now(),
                        signature: header("x-nca-signature"),
                        body,
                        answered: status,
                    });
                    status
                };
                let resp = format!(
                    "HTTP/1.1 {status} X\r\ncontent-length: 0\r\nconnection: close\r\n\r\n"
                );
                let _ = s.write_all(resp.as_bytes()).await;
                let _ = s.shutdown().await;
            });
        }
    });
    (addr, got)
}

fn verify_signature(secret: &[u8], header: &str, body: &[u8]) -> bool {
    let mut ts = None;
    let mut v1 = None;
    for part in header.split(',') {
        match part.split_once('=') {
            Some(("t", t)) => ts = Some(t.to_string()),
            Some(("v1", v)) => v1 = Some(v.to_string()),
            _ => {}
        }
    }
    let (Some(ts), Some(v1)) = (ts, v1) else {
        return false;
    };
    let key = ring::hmac::Key::new(ring::hmac::HMAC_SHA256, secret);
    let mut msg = ts.into_bytes();
    msg.push(b'.');
    msg.extend_from_slice(body);
    let Ok(tag) = hex::decode(v1) else {
        return false;
    };
    ring::hmac::verify(&key, &msg, &tag).is_ok()
}

fn job(name: &str, image: &str, retries: u32, timeout: Option<&str>) -> Job {
    Job {
        name: name.into(),
        image: image.into(),
        retries,
        timeout: timeout.map(str::to_string),
        resources: Some(Resources {
            cpu: Some(0.01),
            memory: Some("8Mi".into()),
            ..Default::default()
        }),
        ..Default::default()
    }
}

fn cron(name: &str, job: &str, concurrency: Concurrency) -> Cron {
    Cron {
        name: name.into(),
        schedule: "* * * * * *".into(), // every second (seconds field)
        job: job.into(),
        concurrency,
        ..Default::default()
    }
}

/// `job_run` rows (id, attempt, state) from a voter's state.db.
fn job_runs(path: &std::path::Path) -> Vec<(String, u32, String)> {
    db::rows(path, "SELECT id, attempt, state FROM job_run")
        .unwrap_or_default()
        .into_iter()
        .map(|r| {
            (
                r[0].trim_matches('\'').to_string(),
                r[1].parse().unwrap_or(0),
                r[2].trim_matches('\'').to_string(),
            )
        })
        .collect()
}

/// `cron_occurrence` rows (cron, scheduled_at, job_run or None if skipped).
fn occurrences(path: &std::path::Path) -> Vec<(String, i64, Option<String>)> {
    db::rows(
        path,
        "SELECT cron, scheduled_at, job_run FROM cron_occurrence",
    )
    .unwrap_or_default()
    .into_iter()
    .map(|r| {
        (
            r[0].trim_matches('\'').to_string(),
            r[1].parse().unwrap_or(0),
            (r[2] != "NULL").then(|| r[2].trim_matches('\'').to_string()),
        )
    })
    .collect()
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn app_delete_fences_delayed_job_placement() {
    let mut cluster = Cluster::new(75).await;
    cluster.add_node(NodeOpts::default()).await;
    cluster.init(0).await;
    let app = App {
        name: "cascade".into(),
        jobs: vec![job("batch", "job/cascade:1", 0, None)],
        ..Default::default()
    };
    cluster
        .admin()
        .await
        .apply(
            &Blueprint {
                apps: vec![app.clone()],
                ..Default::default()
            },
            None,
            None,
        )
        .await
        .unwrap();
    let machine = cluster.nodes[0].id();
    let node = cluster.nodes[0].cluster();
    let raft = node.raft.as_ref().unwrap();
    let attempt = |id: &str, machine| Command::RecordJobAttempt {
        app: app.name.clone(),
        job: "batch".into(),
        run: JobRunId(id.into()),
        attempt: 1,
        state: JobRunState::Pending,
        machine,
        cron: None,
    };
    // Applying the race in one entry controls its order without a background job pass
    // cancelling the unplaced attempt before its held placement reaches apply.
    let result = raft
        .propose(
            Command::Batch {
                commands: vec![
                    attempt("unplaced", None),
                    attempt("placed", Some(machine)),
                    Command::DeleteResource {
                        kind: Kind::App,
                        app: None,
                        name: app.name.clone(),
                    },
                    Command::PutResource {
                        kind: Kind::App,
                        app: None,
                        name: app.name.clone(),
                        spec: serde_json::to_value(&app).unwrap(),
                        expected_version: Some(0),
                        observed_at: None,
                    },
                    attempt("unplaced", Some(machine)),
                ],
            },
            None,
        )
        .await
        .unwrap()
        .unwrap();
    let Outcome::Batch { results } = result else {
        panic!("expected batch response, got {result:?}");
    };
    assert!(
        results[..4].iter().all(Result::is_ok),
        "setup did not commit: {results:?}"
    );
    let rejected = results[4].as_ref().expect_err("held placement took effect");
    assert_eq!(rejected.code, nabedra_container_apps::ErrorCode::Conflict);
    assert!(
        rejected.message.contains("is being stopped"),
        "{rejected:?}"
    );
    let state = node.group_state().unwrap();
    wait_for(
        Duration::from_secs(10),
        "both retired runs cancelled",
        || async {
            ["unplaced", "placed"].into_iter().all(|id| {
                state
                    .job_run(&app.name, id)
                    .unwrap()
                    .is_some_and(|(_, row)| row.state == JobRunState::Cancelled)
            }) && state.allocations_of_app(&app.name).unwrap().is_empty()
        },
    )
    .await;
    cluster.shutdown_all().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn jobs_crons_events_webhooks() {
    // ── webhook receiver (HTTPS): fails three times, then accepts ──
    let (hook_addr, deliveries) = receiver(3).await;
    let mut c = Cluster::new(6).await;
    c.tweak = Some(|cfg: &mut nabedra_container_apps::NodeConfig| {
        cfg.extra_webhook_roots = vec![WEBHOOK_ROOT.get().unwrap().clone()];
        // The receiver is on loopback (DECISIONS 29).
        cfg.allow_loopback_webhooks = true;
    });
    for _ in 0..4 {
        c.add_node(NodeOpts::default()).await;
    }
    c.init(0).await;
    for i in 1..4 {
        c.join(i).await;
    }
    c.wait_voters(3).await;
    let world = c.world.clone();
    let admin = c.admin().await;
    let hook_secret = "t6-webhook-signing-secret";
    admin
        .set_secret("hook-secret", hook_secret)
        .await
        .expect("secret");

    world.exit_after("job/fail", 1, Duration::from_millis(100));
    world.exit_after("job/tick", 0, Duration::from_millis(1_500));
    let mut batch = App {
        name: "batch".into(),
        jobs: vec![
            job("fail", "job/fail:1", 2, None),
            job("slow", "job/slow:1", 1, Some("300ms")),
            job("tick", "job/tick:1", 0, None),
            job("tick-forbid", "job/tick-forbid:1", 0, None),
            job("tick-replace", "job/tick-replace:1", 0, None),
        ],
        ..Default::default()
    };
    let bp = Blueprint {
        apps: vec![batch.clone()],
        webhooks: vec![Webhook {
            name: "hook".into(),
            url: format!("https://{hook_addr}/events"),
            events: vec![
                event_type::JOB_STARTED.into(),
                event_type::JOB_COMPLETED.into(),
                event_type::JOB_FAILED.into(),
            ],
            secret: Some(SecretRef {
                secret: "hook-secret".into(),
            }),
            scope: WebhookScope::Cluster,
        }],
        ..Default::default()
    };
    admin.apply(&bp, None, None).await.expect("apply jobs");

    // ── job retries and timeout: distinct attempts, bounded ──
    let run_fail = admin
        .post(
            "/v1/apps/batch/jobs",
            serde_json::to_value(&batch.jobs[0]).unwrap(),
        )
        .await
        .expect("run job fail");
    let run_slow = admin
        .post(
            "/v1/apps/batch/jobs",
            serde_json::to_value(&batch.jobs[1]).unwrap(),
        )
        .await
        .expect("run job slow");
    let id_of = |v: &serde_json::Value| {
        v.get("id")
            .or_else(|| v.get("run"))
            .and_then(|x| x.as_str())
            .map(str::to_string)
            .unwrap_or_else(|| panic!("job run without an id: {v}"))
    };
    let (fail_id, slow_id) = (id_of(&run_fail), id_of(&run_slow));
    let state_db = c.nodes[0].cfg.state_db();
    for (id, retries) in [(&fail_id, 2u32), (&slow_id, 1u32)] {
        let rows = wait_until(LONG, &format!("run {id} exhausts its retries"), || {
            let p = state_db.clone();
            let id = id.clone();
            async move {
                let rows: Vec<_> = job_runs(&p).into_iter().filter(|r| r.0 == id).collect();
                (rows.len() as u32 == retries + 1 && rows.iter().all(|r| r.2 == "failed"))
                    .then_some(rows)
            }
        })
        .await;
        let attempts: BTreeSet<u32> = rows.iter().map(|r| r.1).collect();
        assert_eq!(attempts.len(), rows.len(), "AttemptIdsDistinct: {rows:?}");
        assert!(
            rows.len() as u32 <= retries + 1,
            "AttemptsBounded: {rows:?}"
        );
    }
    // Hold the run for a moment more: no further attempt appears.
    tokio::time::sleep(Duration::from_millis(800)).await;
    let n = job_runs(&state_db)
        .iter()
        .filter(|r| r.0 == fail_id)
        .count();
    assert_eq!(n, 3, "AttemptsBounded: a run went past its retries");

    // ── events: a cursor resumes exactly after itself (WatchNoGap) ──
    let all = admin.events(0, &[]).await.unwrap();
    assert!(
        all.windows(2).all(|w| w[0].seq < w[1].seq),
        "events out of order"
    );
    let mid = all[all.len() / 2].seq;
    let resumed = admin.events(mid, &[]).await.unwrap();
    let expect: Vec<u64> = all.iter().filter(|e| e.seq > mid).map(|e| e.seq).collect();
    let got: Vec<u64> = resumed.iter().map(|e| e.seq).take(expect.len()).collect();
    assert_eq!(
        got, expect,
        "WatchNoGap: the cursor skipped or repeated events"
    );

    // ── crons, across a leader failover ──
    batch.crons = vec![
        cron("every-allow", "tick", Concurrency::Allow),
        cron("every-forbid", "tick-forbid", Concurrency::Forbid),
        cron("every-replace", "tick-replace", Concurrency::Replace),
    ];
    let mut bp2 = bp.clone();
    bp2.apps = vec![batch.clone()];
    admin.apply(&bp2, None, None).await.expect("apply crons");
    wait_for(LONG, "every cron recorded occurrences", || {
        let p = state_db.clone();
        async move {
            let o = occurrences(&p);
            ["every-allow", "every-forbid", "every-replace"]
                .iter()
                .all(|n| o.iter().filter(|x| x.0.ends_with(n)).count() >= 3)
        }
    })
    .await;
    let leader = c.leader().await;
    let before_kill = occurrences(&c.nodes[(leader + 1) % 4].cfg.state_db()).len();
    c.kill(leader).await;
    let survivor = (leader + 1) % 4;
    let survivor_db = c.nodes[survivor].cfg.state_db();
    wait_for(LONG, "a new leader keeps recording occurrences", || {
        let p = survivor_db.clone();
        async move { occurrences(&p).len() >= before_kill + 6 }
    })
    .await;
    c.start(leader).await;
    c.wait_serving(leader).await;

    let occ = occurrences(&survivor_db);
    // G17_OneRunPerOccurrence: one run record per occurrence, never shared.
    let mut run_owner: BTreeMap<String, (String, i64)> = BTreeMap::new();
    for (cron, at, run) in &occ {
        if let Some(r) = run {
            if let Some(prev) = run_owner.insert(r.clone(), (cron.clone(), *at)) {
                panic!("G17_OneRunPerOccurrence: run {r} for {prev:?} and {cron}@{at}");
            }
        }
    }
    // Each run started once: one attempt row per cron run (retries 0).
    let runs = job_runs(&survivor_db);
    for r in run_owner.keys() {
        let n = runs.iter().filter(|x| &x.0 == r && x.1 > 1).count();
        assert_eq!(n, 0, "G17: cron run {r} started more than once");
    }
    // forbid: runs last 1.5 s, the schedule is 1 s: some occurrences are skipped, and no two
    // runs of it ever overlapped.
    assert!(
        occ.iter()
            .any(|o| o.0.ends_with("every-forbid") && o.2.is_none()),
        "ForbidNeverOverlaps: forbid never skipped an occurrence"
    );
    assert!(
        world.max_running_image("job/tick-forbid") <= 1,
        "ForbidNeverOverlaps: two forbid runs at once"
    );
    // replace: the previous run is stopped before the next starts.
    assert!(
        world.max_running_image("job/tick-replace") <= 1,
        "ReplaceStopsBeforeStart"
    );
    assert!(
        world.max_running_image("job/tick:") >= 2,
        "allow lets runs overlap (sanity of the workload)"
    );

    // ── webhooks: signed, retried with backoff, delivered at least once (G16) ──
    let admin = c.admin().await;
    let want: BTreeSet<u64> = admin
        .events(
            0,
            &[
                event_type::JOB_STARTED,
                event_type::JOB_COMPLETED,
                event_type::JOB_FAILED,
            ],
        )
        .await
        .unwrap()
        .iter()
        .map(|e| e.seq)
        .collect();
    assert!(!want.is_empty());
    let got_all = wait_until(LONG, "every subscribed event delivered", || {
        let d = deliveries.clone();
        let want = want.clone();
        async move {
            let d = d.lock().unwrap().clone();
            let mut seen = BTreeSet::new();
            for x in d.iter().filter(|x| x.answered == 200) {
                // 1.1.0 (v2.md §14): one event envelope per request, its sequence number
                // is `id`.
                if let Ok(e) = serde_json::from_slice::<serde_json::Value>(&x.body) {
                    if let Some(s) = e.get("id").and_then(|s| s.as_u64()) {
                        seen.insert(s);
                    }
                }
            }
            want.is_subset(&seen).then_some(d)
        }
    })
    .await;
    for d in &got_all {
        let sig = d
            .signature
            .as_deref()
            .expect("X-NCA-Signature on every delivery");
        assert!(
            verify_signature(hook_secret.as_bytes(), sig, &d.body),
            "bad webhook signature {sig}"
        );
    }
    // Retried with backoff: the gaps between the failed attempts do not shrink.
    let failed: Vec<Instant> = got_all
        .iter()
        .filter(|d| d.answered == 500)
        .map(|d| d.at)
        .collect();
    assert_eq!(failed.len(), 3);
    let gaps: Vec<Duration> = failed.windows(2).map(|w| w[1] - w[0]).collect();
    assert!(
        gaps.iter().all(|g| *g >= Duration::from_millis(80)),
        "retries without backoff: {gaps:?}"
    );
    assert!(
        gaps.windows(2).all(|w| w[1] >= w[0] / 2),
        "backoff shrank: {gaps:?}"
    );
    // StableEventId: a redelivered event keeps its id and content.
    let mut by_seq: BTreeMap<u64, serde_json::Value> = BTreeMap::new();
    for d in &got_all {
        if let Ok(e) = serde_json::from_slice::<serde_json::Value>(&d.body) {
            let Some(s) = e.get("id").and_then(|s| s.as_u64()) else {
                continue;
            };
            if let Some(prev) = by_seq.insert(s, e.clone()) {
                assert_eq!(prev, e, "StableEventId: event {s} changed on redelivery");
            }
        }
    }

    c.shutdown_all().await;
}
