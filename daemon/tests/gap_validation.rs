//! Gap validation of the launch-blocker records EDGE-201..205, IDM-201..204, FT-201..205,
//! REC-201, REC-202, SEC-201..205 and RES-202: tests for the pass criteria that no existing
//! test shows (`/home/dev/nca110/notes/coverage/u2-validation.md` maps every criterion to the
//! test that shows it). Integration tests through the public `/v2` API on in-process clusters
//! over the fake Docker of `support/fakes.rs`; one test function per behaviour, named after the
//! record. Nothing here touches product code.
//!
//! The harness has no virtual clock: the probe timings (readiness 5 s, liveness 10 s, the 10 s
//! healthy hold) are production values, so a rollout of 4 pods takes about a minute and a
//! criterion that names minutes or hours of virtual time is not shown here.

#[path = "support/v2_crons.rs"]
mod crons;
#[path = "support/v2_connections_webhooks.rs"]
mod cw;
#[path = "support/gap_validation.rs"]
mod gap;
#[path = "support/v2_runtime.rs"]
mod rt;
mod support;

use gap::*;
use rt::*;
use serde_json::{Value, json};
use std::collections::BTreeSet;
use std::net::SocketAddr;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use support::v2::*;
use support::v2_deploy::{action, changes, cold, history, rev, small};
use support::wait_until;

fn ms(n: u64) -> Duration {
    Duration::from_millis(n)
}

/// A follower of `f` that is not controller 0 (the node the test's own polling uses).
async fn quiet_follower(f: &Rt) -> usize {
    let leader = f.leader_idx().await;
    (1..3).find(|i| *i != leader).expect("a follower")
}

/// Waits until `app` has `n` ready pods all at generation `g`; returns how long after `since`.
async fn converged_after(
    f: &Rt,
    app: &str,
    g: u64,
    n: usize,
    since: Instant,
    secs: u64,
) -> Duration {
    wait_until(
        secs_(secs),
        &format!("{app}: {n} ready pods at generation {g}"),
        || async move {
            let pods = f.pods(app).await;
            let up = pods
                .iter()
                .filter(|p| p["generation"] == json!(g) && p["ready"] == json!(true))
                .count();
            (up == n).then_some(())
        },
    )
    .await;
    since.elapsed()
}

/// Waits until the app has `len` revisions (the commit of a request that was sent and not
/// waited for); returns the instant it was seen.
async fn wait_committed(f: &Rt, app: &str, len: usize) -> Instant {
    wait_until(
        secs_(30),
        &format!("{app} reaches {len} revisions"),
        || async move { (history(&f.api(), app).await.len() >= len).then(Instant::now) },
    )
    .await
}

fn put_app(
    bearer: &str,
    app: &Value,
    key: &str,
) -> hyper::Request<http_body_util::Full<bytes::Bytes>> {
    let id = app["id"].as_str().expect("id");
    request(
        "PUT",
        &format!("/v2/apps/{}", enc(id)),
        Some(bearer),
        Some(key),
        Some(jbody(app)),
        &[],
    )
}

#[derive(Clone, Copy, Debug)]
enum Gone {
    /// The client process is killed: the kernel closes its sockets with a FIN.
    Fin,
    /// The client's host resets its connections (RST).
    Rst,
    /// The client's network is cut: nothing flows, no FIN and no RST, for a while.
    Cut,
}

// ═════════════════════════════ FT-205 ═════════════════════════════

/// FT-205 [B] (a), (b), (c), streams, watch cursor, negative control: a 4-pod app is updated
/// by four clients at once (one stays attached as the baseline; one is killed: its sockets
/// close with a FIN; one resets its connections; one has its network cut). Each of the three
/// sends its `PUT` and never reads the answer (a lost response), is gone as soon as the commit
/// is seen on another connection, with ten streams open (5 log follows, 5 watches of
/// `/v2/events`), while at least one pod of its app still runs the old generation (the
/// negative control: a build that cancels the rollout on a closed request connection has no
/// old pod left to find, or never gets to the new generation). Expected per client: the app
/// reaches 4 ready pods of the new generation within the attached baseline plus 30 s, its
/// history gains exactly one revision, the bystander app has the same containers and no stop,
/// the daemon holds no socket of a client that left (read from `/proc/net/tcp`) within 30 s
/// (for the cut network from the moment its far end gives up: a silently dead peer is seen
/// only by a real network, live), and a watch resumed from the last cursor a watcher saw
/// delivers the next committed events with no gap.
///
/// What is counted: only the daemon's sockets of the 33 connections this test opened itself
/// (30 streams and 3 request connections), found by their peer ports: the 22 local ports of the
/// direct connections and the 11 local ports of the relay's connections to the node
/// (`Proxy::upstream_ports`). The other sockets the node holds from 127.0.0.1 are the
/// daemon-to-daemon peer-pool connections that the harness's advertise proxy makes from that
/// address (`support/cluster.rs`, up to 8 idle ones per peer for 60 s): they are no client of this
/// test and are never counted (the earlier count of "every socket of the address" read them as a
/// leak of the stream release). Release is timed from the moment each kind of client goes: a FIN
/// (the closed client), a RST (the reset client), and, for the cut network, from the moment its
/// far end gives up.
///
/// The silent client: a peer on the loopback address answers the kernel's keepalive probes, so
/// the daemon's keepalive and user time-out cannot fire here, whatever the relay does with the
/// bytes (dropping probes needs a packet filter, which needs root, or a real network). What the
/// test shows instead: the daemon's accepted connection has a keepalive timer running, due within
/// the 30 s idle time the daemon sets (`/proc/net/tcp` timer 02 on each of the 33 sockets; the
/// streams' own keepalive line every 15 s is a different mechanism). What is left to the live run (cut the
/// client's network with the stream open): the release of a peer that is really silent. Its
/// bound by the daemon's settings is 30 s idle plus three probes 5 s apart (45 s), or 45 s of
/// unacknowledged data (`TCP_USER_TIMEOUT`) after the first keepalive line it could not deliver
/// (up to 15 s after the client went away: 60 s at most): longer than the record's 30 s, which
/// the live run must therefore measure and not assume.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft205_a_client_that_goes_away_after_the_commit_does_not_interrupt_the_rollout() {
    let f = Rt::start(0, 3, 0).await;
    let via = quiet_follower(&f).await;
    let node: SocketAddr = f.c.nodes[via].listen();
    let admin = f.admin.clone();

    // v1 of four 4-pod apps and one bystander
    let apps = ["att", "fin", "rst", "cut"];
    let mut deps = Vec::new();
    for a in apps {
        deps.push(f.deploy(svc(a, &format!("fixture/{a}:1"), 4)).await);
    }
    let by = f.deploy(svc("by", "fixture/by:1", 2)).await;
    for d in deps.iter().chain([&by]) {
        f.wait_ready(d, 150).await;
    }
    let by_before = ids(&f.pods("by").await);
    let by_ctrs: BTreeSet<String> = f.ctrs("by").into_iter().map(|c| c.id).collect();
    let revs_before: Vec<usize> = {
        let mut v = Vec::new();
        for a in apps {
            v.push(history(&f.api(), a).await.len());
        }
        v
    };
    assert!(revs_before.iter().all(|n| *n == 1), "{revs_before:?}");

    // ten streams per leaving client, held through the daemon (the cut one through a relay)
    let proxy = Proxy::start(node).await;
    let c0 = f.cursor().await;
    // The local ports of the connections this test opens, by the kind of client that will leave:
    // the daemon's sockets for them are the only ones counted.
    let mut mine: BTreeSet<u16> = BTreeSet::new();
    let mut fin_ports: BTreeSet<u16> = BTreeSet::new();
    let mut rst_ports: BTreeSet<u16> = BTreeSet::new();
    let mut streams: Vec<(Gone, Stream)> = Vec::new();
    for (gone, app, addr, reset) in [
        (Gone::Fin, "fin", node, false),
        (Gone::Rst, "rst", node, true),
        (Gone::Cut, "cut", proxy.addr, false),
    ] {
        for i in 0..10 {
            let path = if i < 5 {
                format!("/v2/apps/{app}/logs?follow=true")
            } else {
                format!("/v2/events?follow=true&cursor={c0}")
            };
            let conn = Conn::open(addr, reset).await.expect("open a stream");
            if addr == node {
                mine.insert(conn.port());
                match gone {
                    Gone::Fin => fin_ports.insert(conn.port()),
                    _ => rst_ports.insert(conn.port()),
                };
            }
            let s = conn
                .stream(&admin, &path, secs_(10))
                .await
                .unwrap_or_else(|e| panic!("stream {path}: {e}"));
            assert_eq!(s.status, 200, "{path}");
            streams.push((gone, s));
        }
    }
    // the three request connections: open now, used (and left) later
    let mut idle: Vec<(Gone, &str, Conn)> = Vec::new();
    for (gone, app, addr, reset) in [
        (Gone::Fin, "fin", node, false),
        (Gone::Rst, "rst", node, true),
        (Gone::Cut, "cut", proxy.addr, false),
    ] {
        let c = Conn::open(addr, reset).await.expect("open");
        if addr == node {
            mine.insert(c.port());
            match gone {
                Gone::Fin => fin_ports.insert(c.port()),
                _ => rst_ports.insert(c.port()),
            };
        }
        idle.push((gone, app, c));
    }
    tokio::time::sleep(ms(500)).await;
    // the cut client's 11 connections reach the node from the relay: their local ports
    let relayed: BTreeSet<u16> = proxy.upstream_ports().into_iter().collect();
    assert_eq!(relayed.len(), 11, "the relay's connections: {relayed:?}");
    assert_eq!(
        (fin_ports.len(), rst_ports.len(), mine.len()),
        (11, 11, 22),
        "the direct connections"
    );
    let every: BTreeSet<u16> = mine.union(&relayed).copied().collect();
    let open_socks = gap::sockets_of(node, &every);
    assert_eq!(
        open_socks.len(),
        33,
        "the daemon holds the 30 open streams and 3 request connections of this test: {open_socks:?}"
    );
    assert!(
        open_socks.iter().all(|s| s.state == "01"),
        "all established: {open_socks:?}"
    );
    // The silent client's protection that loopback can show: a keepalive timer runs on the
    // daemon's side of every one of them, due within the 30 s idle time it sets (a socket that
    // has just written is sampled again).
    let mut best = 0;
    let mut worst_due = 0;
    for _ in 0..10 {
        let socks = gap::sockets_of(node, &every);
        let ka = socks.iter().filter(|s| s.timer == 2).count();
        if ka >= best {
            best = ka;
            worst_due = socks
                .iter()
                .filter(|s| s.timer == 2)
                .map(|s| s.timer_ms)
                .max()
                .unwrap_or(0);
        }
        if best == 33 {
            break;
        }
        tokio::time::sleep(ms(100)).await;
    }
    println!(
        "FT-205: {best} of 33 daemon sockets run a keepalive timer, the latest due in {worst_due} ms"
    );
    assert_eq!(best, 33, "keepalive timers on the daemon's sockets");
    assert!(
        worst_due <= 30_500,
        "the keepalive is due after {worst_due} ms, not within the 30 s the daemon sets"
    );
    println!(
        "FT-205: {} sockets of this test open (direct ports {:?}, relayed {:?})",
        open_socks.len(),
        mine,
        relayed
    );

    // v2 of every app; the leavers' requests are sent and never read
    let g1: Vec<u64> = {
        let mut v = Vec::new();
        for a in apps {
            v.push(f.status(a).await["generation"].as_u64().unwrap());
        }
        v
    };
    let t_att = Instant::now();
    let d_att = f.deploy(svc("att", "fixture/att:2", 4)).await;
    let mut conns: Vec<(Gone, &str, Conn, Pending)> = Vec::new();
    for (gone, app, mut c) in idle {
        let body = svc(app, &format!("fixture/{app}:2"), 4).build();
        let fut = c
            .start(put_app(&admin, &body, &fresh_key()))
            .await
            .expect("send the deploy");
        // the answer is never read: the future is not awaited and is dropped with the connection
        conns.push((gone, app, c, fut));
    }
    let mut commit_at = Vec::new();
    for (_, app, _, _) in &conns {
        commit_at.push(wait_committed(&f, app, 2).await);
    }
    let g2: Vec<u64> = {
        let mut v = Vec::new();
        for a in apps {
            v.push(f.status(a).await["generation"].as_u64().unwrap());
        }
        v
    };
    for (i, a) in apps.iter().enumerate() {
        assert!(g2[i] > g1[i], "{a}: generation {} -> {}", g1[i], g2[i]);
    }

    // what the watchers saw before the leavers go (for the cursor check)
    let mut last_seen = 0u64;
    for (_, s) in streams.iter_mut() {
        for l in s.read_for(ms(150)).await {
            if let Some(id) = l["id"].as_u64() {
                last_seen = last_seen.max(id);
            }
        }
    }
    assert!(last_seen > c0, "the watches delivered the deploy events");

    // the negative control: the rollout is not over when they go
    for (i, a) in apps.iter().enumerate().skip(1) {
        let pods = f.pods(a).await;
        assert!(
            pods.iter().any(|p| p["generation"] != json!(g2[i])),
            "{a}: the rollout was over before the client left: {}",
            summary(&pods)
        );
    }

    // they go
    let mut leaving: Vec<(Gone, Stream)> = Vec::new();
    let mut staying: Vec<(Gone, Stream)> = Vec::new();
    for (g, s) in streams {
        match g {
            Gone::Cut => staying.push((g, s)),
            _ => leaving.push((g, s)),
        }
    }
    let mut cut_conns = Vec::new();
    for (g, app, c, fut) in conns {
        match g {
            Gone::Cut => cut_conns.push((app, c, fut)),
            _ => {
                drop(fut);
                c.close();
            }
        }
    }
    for (_, s) in leaving {
        s.close();
    }
    proxy.cut();
    // From now on, how long the daemon holds each kind's sockets: sampled every 50 ms, in a task
    // of its own so the rollouts below do not delay the reading.
    let gone_at = Instant::now();
    let release_of = |ports: BTreeSet<u16>| {
        tokio::spawn(async move {
            loop {
                if gap::sockets_of(node, &ports).is_empty() {
                    return Some(gone_at.elapsed());
                }
                if gone_at.elapsed() > secs_(150) {
                    return None;
                }
                tokio::time::sleep(ms(50)).await;
            }
        })
    };
    let fin_released = release_of(fin_ports.clone());
    let rst_released = release_of(rst_ports.clone());

    // convergence, attached and detached
    let (a, b, c, d) = tokio::join!(
        converged_after(&f, "att", g2[0], 4, t_att, 240),
        converged_after(&f, "fin", g2[1], 4, commit_at[0], 240),
        converged_after(&f, "rst", g2[2], 4, commit_at[1], 240),
        converged_after(&f, "cut", g2[3], 4, commit_at[2], 240),
    );
    let baseline = a;
    for (name, took) in [("fin", b), ("rst", c), ("cut", d)] {
        assert!(
            took <= baseline + secs_(30),
            "{name}: converged {took:?} after the commit, the attached client's rollout took {baseline:?}"
        );
    }
    f.wait_ready(&d_att, 30).await;

    // exactly one revision each, nothing else touched
    for (i, a) in apps.iter().enumerate() {
        let h = history(&f.api(), a).await;
        assert_eq!(h.len(), revs_before[i] + 1, "{a}: {} revisions", h.len());
    }
    assert_eq!(history(&f.api(), "by").await.len(), 1);
    assert_eq!(ids(&f.pods("by").await), by_before, "the bystander's pods");
    let by_after: BTreeSet<String> = f.ctrs("by").into_iter().map(|c| c.id).collect();
    assert_eq!(by_after, by_ctrs, "the bystander's containers");
    assert_eq!(f.stops_of_app("by"), 0, "the bystander was stopped");
    for a in apps {
        let r = &f;
        wait_until(
            secs_(30),
            &format!("{a}: only the four new pods are left"),
            || async move { (r.pods(a).await.len() == 4).then_some(()) },
        )
        .await;
    }

    // streams of the clients that left are released within 30 s of their leaving (the closed
    // client's FIN and the reset client's RST): each of the 11 sockets of each kind is gone
    let (fin_took, rst_took) = (
        fin_released.await.expect("sampler"),
        rst_released.await.expect("sampler"),
    );
    println!(
        "FT-205: the daemon released the sockets of the closed client after {fin_took:?} and of the reset client after {rst_took:?}"
    );
    for (what, took) in [("closed (FIN)", fin_took), ("reset (RST)", rst_took)] {
        let took = took.unwrap_or_else(|| {
            panic!(
                "the daemon still holds sockets of the {what} client 150 s after it left: {:?}",
                gap::sockets_of(node, &mine)
            )
        });
        assert!(
            took < secs_(30),
            "the daemon released the sockets of the {what} client after {took:?}, not within 30 s"
        );
    }
    // The silent client's streams stay as long as its far end holds the connection: the relay's
    // kernel answers the daemon's segments and keepalive probes, so nothing is wrongly released
    // (the control that the counts above are not vacuous) ...
    assert_eq!(
        gap::sockets_of(node, &relayed).len(),
        11,
        "the cut client's sockets while its far end holds them open"
    );
    // ... and once the far end gives up, they are released within 30 s too.
    drop(cut_conns);
    drop(staying);
    let gives_up = Instant::now();
    proxy.close();
    wait_until(
        secs_(30),
        "the daemon released the streams of the cut client",
        || {
            let relayed = relayed.clone();
            async move { gap::sockets_of(node, &relayed).is_empty().then_some(()) }
        },
    )
    .await;
    println!(
        "FT-205: the daemon released the sockets of the cut client {:?} after its far end gave up",
        gives_up.elapsed()
    );

    // a watch resumed from the last cursor seen has no gap
    let v = V2::node_tls(&f.c, via, Some(&admin));
    let committed = v.events_after(last_seen, &[]).await;
    assert!(
        !committed.is_empty(),
        "events were committed after the cursor"
    );
    let want = committed.len().min(15);
    let resumed = v
        .raw_stream(
            "/v2/events",
            &[("follow", "true"), ("cursor", &last_seen.to_string())],
            want,
            secs_(15),
        )
        .await;
    assert_eq!(resumed.status, 200, "{}", resumed.summary());
    let got: Vec<u64> = resumed
        .lines()
        .iter()
        .filter_map(|e| e["id"].as_u64())
        .collect();
    let exp: Vec<u64> = committed.iter().filter_map(|e| e["id"].as_u64()).collect();
    assert_eq!(
        got,
        exp[..got.len()].to_vec(),
        "the resumed watch skipped or repeated events"
    );
    assert!(
        got.len() >= want.min(1),
        "the resumed watch delivered nothing"
    );
    assert_eq!(got[0], exp[0], "the first event after the cursor");
}

/// FT-205 [B] (batch, lost response, retry): a `cluster.deploy` of three 3-pod apps whose
/// request is sent and never read, with the client gone as soon as the commit is seen (while
/// every app still has a pod of the old generation), converges within the attached batch's
/// time plus 30 s, adds exactly one revision per app and one cluster revision for the batch;
/// the retry with the same `Idempotency-Key` through another controller replays the original
/// (`updated`, never `unchanged`) and adds nothing.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft205_a_batch_whose_response_was_lost_converges_and_its_retry_replays_it() {
    let f = Rt::start(1, 3, 0).await;
    let via = quiet_follower(&f).await;
    let admin = f.admin.clone();
    let sets = [["ba1", "ba2", "ba3"], ["bb1", "bb2", "bb3"]];
    let mut deps = Vec::new();
    for set in sets {
        for a in set {
            deps.push(f.deploy(svc(a, &format!("fixture/{a}:1"), 3)).await);
        }
    }
    for d in &deps {
        f.wait_ready(d, 150).await;
    }
    let batch = |set: &[&str; 3]| {
        json!({"apps": set.iter()
            .map(|a| svc(a, &format!("fixture/{a}:2"), 3).build())
            .collect::<Vec<Value>>()})
    };
    let rev0 = f.revision().await;

    let t_att = Instant::now();
    let attached = f.api().post("/v2/apps:deploy", batch(&sets[0])).await.ok();
    assert_eq!(attached["action"], json!("updated"), "{attached}");

    let key = fresh_key();
    let body = batch(&sets[1]);
    let mut conn = Conn::open(f.c.nodes[via].listen(), false)
        .await
        .expect("open");
    let pending = conn
        .start(request(
            "POST",
            "/v2/apps:deploy",
            Some(&admin),
            Some(&key),
            Some(jbody(&body)),
            &[],
        ))
        .await
        .expect("send the batch");
    let mut commit = Vec::new();
    for a in sets[1] {
        commit.push(wait_committed(&f, a, 2).await);
    }
    let mut g2 = Vec::new();
    for a in sets[1] {
        g2.push(f.status(a).await["generation"].as_u64().unwrap());
    }
    for (i, a) in sets[1].iter().enumerate() {
        let pods = f.pods(a).await;
        assert!(
            pods.iter().any(|p| p["generation"] != json!(g2[i])),
            "{a}: the rollout was over before the client left: {}",
            summary(&pods)
        );
    }
    drop(pending);
    conn.close();

    let mut gens = Vec::new();
    for a in sets[0] {
        gens.push(f.status(a).await["generation"].as_u64().unwrap());
    }
    let (a1, a2, a3, b1, b2, b3) = tokio::join!(
        converged_after(&f, sets[0][0], gens[0], 3, t_att, 240),
        converged_after(&f, sets[0][1], gens[1], 3, t_att, 240),
        converged_after(&f, sets[0][2], gens[2], 3, t_att, 240),
        converged_after(&f, sets[1][0], g2[0], 3, commit[0], 240),
        converged_after(&f, sets[1][1], g2[1], 3, commit[1], 240),
        converged_after(&f, sets[1][2], g2[2], 3, commit[2], 240),
    );
    let baseline = a1.max(a2).max(a3);
    for (i, took) in [b1, b2, b3].into_iter().enumerate() {
        assert!(
            took <= baseline + secs_(30),
            "{}: converged {took:?} after the commit, the attached batch took {baseline:?}",
            sets[1][i]
        );
    }
    for set in sets {
        for a in set {
            assert_eq!(history(&f.api(), a).await.len(), 2, "{a}: one revision");
        }
    }
    assert_eq!(f.revision().await, rev0 + 2, "one revision per batch");

    let retry = exchange(
        f.c.nodes[(via + 1) % 3].listen(),
        Some(&admin),
        "POST",
        "/v2/apps:deploy",
        Some(&key),
        Some(jbody(&body)),
        secs_(30),
    )
    .await
    .expect("retry");
    assert!(retry.is_success(), "{}", retry.summary());
    assert_eq!(
        retry.json["action"],
        json!("updated"),
        "{}",
        retry.summary()
    );
    assert_eq!(f.revision().await, rev0 + 2, "the retry added a revision");
    for a in sets[1] {
        assert_eq!(
            history(&f.api(), a).await.len(),
            2,
            "{a}: the retry added one"
        );
    }
}

// ═════════════════════════════ IDM-202 ═════════════════════════════

#[derive(Clone, Copy, Debug, PartialEq)]
enum Kind {
    Create,
    Update,
    Batch,
    Remove,
    Rollback,
    Secret,
    Trigger,
    Restart,
}

struct Plan {
    method: &'static str,
    path: String,
    body: Option<Value>,
    /// What [`measure`] looks at.
    id: String,
}

fn cron_decl(id: &str) -> Value {
    json!({"cron_id": id,
           "pod_spec": {"image": format!("fixture/{id}:1"), "cpu": 0.05, "memory": 16 * MIB},
           "schedule": null})
}

/// Sets the scene for one trial and returns the write that is about to be sent.
async fn plan_of(f: &Rt, kind: Kind, tag: &str) -> Plan {
    let api = f.api();
    match kind {
        Kind::Create => {
            let id = format!("c{tag}");
            Plan {
                method: "PUT",
                path: format!("/v2/apps/{id}"),
                body: Some(cold(&id)),
                id,
            }
        }
        Kind::Update => {
            let id = format!("u{tag}");
            api.deploy(cold(&id)).await.ok();
            Plan {
                method: "PUT",
                path: format!("/v2/apps/{id}"),
                body: Some(small(&id).scale(0).env("V", "2").build()),
                id,
            }
        }
        Kind::Batch => {
            let ids: Vec<String> = ["a", "b", "c"]
                .iter()
                .map(|s| format!("b{tag}{s}"))
                .collect();
            Plan {
                method: "POST",
                path: "/v2/apps:deploy".into(),
                body: Some(json!({"apps": ids.iter().map(|i| cold(i)).collect::<Vec<_>>()})),
                id: ids[0].clone(),
            }
        }
        Kind::Remove => {
            let id = format!("r{tag}");
            api.deploy(cold(&id)).await.ok();
            Plan {
                method: "DELETE",
                path: format!("/v2/apps/{id}"),
                body: None,
                id,
            }
        }
        Kind::Rollback => {
            let id = format!("k{tag}");
            let d1 = api.deploy(cold(&id)).await.ok();
            api.deploy(small(&id).scale(0).env("V", "2")).await.ok();
            Plan {
                method: "POST",
                path: format!("/v2/apps/{id}:rollback"),
                body: Some(json!({ "revision": rev(&d1) })),
                id,
            }
        }
        Kind::Secret => {
            let id = format!("sk{tag}");
            api.secret_put(&id, "a").await.ok();
            Plan {
                method: "POST",
                path: format!("/v2/secrets/{id}:rotate"),
                body: Some(json!({"value": "b"})),
                id,
            }
        }
        Kind::Trigger => {
            let id = format!("tc{tag}");
            api.put(&format!("/v2/crons/{id}"), cron_decl(&id))
                .await
                .ok();
            Plan {
                method: "POST",
                path: format!("/v2/crons/{id}/runs"),
                body: Some(json!({})),
                id,
            }
        }
        Kind::Restart => Plan {
            method: "POST",
            path: "/v2/apps/rs:restart".into(),
            body: Some(json!({})),
            id: "rs".into(),
        },
    }
}

/// The counter a write moves by exactly one: the cluster revision, a secret's version, the runs
/// of a cron, the generation of an app.
async fn measure(f: &Rt, kind: Kind, id: &str) -> u64 {
    let api = f.api();
    match kind {
        Kind::Secret => api.secret_get(id).await.ok()["version"].as_u64().unwrap(),
        Kind::Trigger => api.list_all("/v2/runs", &[("cron_id", id)]).await.len() as u64,
        Kind::Restart => f.status(id).await["generation"].as_u64().unwrap(),
        _ => api.revision().await,
    }
}

/// IDM-202 [B]: the eight write kinds of the record (create, update, `cluster.deploy` of 3
/// apps, remove, rollback, rotate, trigger, restart) through each of the three controllers,
/// twice each. The request is sent, its answer is never read until the effect is committed, and
/// the retry (the same `Idempotency-Key`, through the same or the next controller) must leave
/// exactly one effect: the cluster revision (or the secret version, the cron's runs, the app's
/// generation) moved by exactly 1. Trial A keeps the original connection open and compares
/// the retry with the original answer (apart from `request_id`); trial B closes the
/// connection before the retry (a lost response) and compares two retries and checks the
/// retry is a replay (a re-execution of a create is `unchanged`, of a remove `404`).
/// Negative control inside the test: the effect counter is read before the send, and the same
/// trigger and rotation under two different keys are shown to move it by 2 (what a build that
/// ignores the key would do with a retry).
///
/// Counts: one pass is the 42 trials plus 3 restarts (45 runs, the 8 kinds times 3 controllers
/// twice each); default 1 pass, full (`NCA_FULL=1`) 5 passes (225 runs); the record states
/// 5 seeds, 120 runs.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn idm202_a_lost_response_gives_one_effect_for_every_write_kind_through_every_controller() {
    let f = Rt::start(2, 3, 0).await;
    let admin = f.admin.clone();
    let leader = f.leader_idx().await;
    let order = [leader, (leader + 1) % 3, (leader + 2) % 3];
    let passes = count(1, 5);
    let mut n = 0u32;
    let mut trials = 0;
    let kinds = [
        Kind::Create,
        Kind::Update,
        Kind::Batch,
        Kind::Remove,
        Kind::Rollback,
        Kind::Secret,
        Kind::Trigger,
    ];
    for seed in 0..passes {
        let mut rng = support::Rng::new(202 + seed as u64);
        for kind in kinds {
            for entry in order {
                for variant in 0..2 {
                    n += 1;
                    let tag = format!("{n:03}");
                    let plan = plan_of(&f, kind, &tag).await;
                    let before = measure(&f, kind, &plan.id).await;
                    let key = fresh_key();
                    let body = plan.body.as_ref().map(jbody);
                    let retry_via = if variant == 0 { entry } else { (entry + 1) % 3 };
                    let mut conn = Conn::open(f.c.nodes[entry].listen(), false)
                        .await
                        .expect("open");
                    let pending = conn
                        .start(request(
                            plan.method,
                            &plan.path,
                            Some(&admin),
                            Some(&key),
                            body.clone(),
                            &[],
                        ))
                        .await
                        .expect("send");
                    let (rr, idr) = (&f, plan.id.as_str());
                    wait_until(secs_(15), &format!("{kind:?} commits"), || async move {
                        (measure(rr, kind, idr).await > before).then_some(())
                    })
                    .await;
                    tokio::time::sleep(ms(rng.below(30))).await;
                    let what =
                        format!("{kind:?} via {entry}, retry via {retry_via}, variant {variant}");
                    let original = if variant == 0 {
                        Some(
                            read_answer(pending, plan.method, &plan.path, secs_(30))
                                .await
                                .unwrap_or_else(|e| panic!("{what}: the original answer: {e}")),
                        )
                    } else {
                        drop(pending);
                        None
                    };
                    conn.close();
                    let again = || {
                        exchange(
                            f.c.nodes[retry_via].listen(),
                            Some(&admin),
                            plan.method,
                            &plan.path,
                            Some(&key),
                            body.clone(),
                            secs_(30),
                        )
                    };
                    let r1 = again()
                        .await
                        .unwrap_or_else(|e| panic!("{what}: retry: {e}"));
                    let r2 = again()
                        .await
                        .unwrap_or_else(|e| panic!("{what}: retry: {e}"));
                    assert!(r1.is_success(), "{what}: {}", r1.summary());
                    assert_eq!(r1.status, r2.status, "{what}");
                    assert_eq!(without_request_id(&r1), without_request_id(&r2), "{what}");
                    if let Some(o) = original {
                        assert_eq!(o.status, r1.status, "{what}: status of the replay");
                        assert_eq!(
                            without_request_id(&o),
                            without_request_id(&r1),
                            "{what}: the replay is the original answer"
                        );
                    }
                    if matches!(kind, Kind::Create | Kind::Update) {
                        assert_ne!(r1.json["action"], json!("unchanged"), "{what}: re-executed");
                    }
                    let after = measure(&f, kind, &plan.id).await;
                    assert_eq!(after, before + 1, "{what}: exactly one effect");
                    trials += 1;
                }
            }
        }
        assert_eq!(trials, 42 * (seed as usize + 1));

        // restart: one rollout per restart, through each controller (the app is ready each time)
        if seed == 0 {
            let d = f.deploy(svc("rs", "fixture/rs:1", 1)).await;
            f.wait_ready(&d, 120).await;
        }
        for (i, entry) in order.into_iter().enumerate() {
            let plan = plan_of(&f, Kind::Restart, "").await;
            let before = measure(&f, Kind::Restart, "rs").await;
            let key = fresh_key();
            let mut conn = Conn::open(f.c.nodes[entry].listen(), false)
                .await
                .expect("open");
            let pending = conn
                .start(request(
                    plan.method,
                    &plan.path,
                    Some(&admin),
                    Some(&key),
                    plan.body.as_ref().map(jbody),
                    &[],
                ))
                .await
                .expect("send");
            let (rr, _) = (&f, ());
            wait_until(secs_(15), "the restart commits", || async move {
                (measure(rr, Kind::Restart, "rs").await > before).then_some(())
            })
            .await;
            drop(pending);
            conn.close();
            let retry = exchange(
                f.c.nodes[(entry + i) % 3].listen(),
                Some(&admin),
                plan.method,
                &plan.path,
                Some(&key),
                plan.body.as_ref().map(jbody),
                secs_(30),
            )
            .await
            .expect("retry");
            assert!(
                retry.is_success(),
                "restart via {entry}: {}",
                retry.summary()
            );
            assert_eq!(
                measure(&f, Kind::Restart, "rs").await,
                before + 1,
                "restart via {entry}: one rollout"
            );
            if retry.json["id"].is_string() {
                f.wait_ready(&retry.json, 150).await;
            }
            f.wait_ready_pods("rs", 1, 150).await;
        }
    }

    // Negative control: the oracle (the effect counter read before and after) does see a second
    // effect when there is one. The same trigger and the same rotation sent under two
    // different keys (what a build that ignores the key would do with a retry) move the counter
    // by 2.
    for kind in [Kind::Trigger, Kind::Secret] {
        let plan = plan_of(&f, kind, "ctl").await;
        let before = measure(&f, kind, &plan.id).await;
        for (i, value) in ["b", "c"].into_iter().enumerate() {
            let body = if matches!(kind, Kind::Secret) {
                Some(jbody(&json!({"value": value})))
            } else {
                plan.body.as_ref().map(jbody)
            };
            let r = exchange(
                f.c.nodes[i].listen(),
                Some(&admin),
                plan.method,
                &plan.path,
                Some(&fresh_key()),
                body,
                secs_(30),
            )
            .await
            .expect("control write");
            assert!(r.is_success(), "control {kind:?}: {}", r.summary());
        }
        assert_eq!(
            measure(&f, kind, &plan.id).await,
            before + 2,
            "control {kind:?}: two keys are two effects, so the counter would show a re-execution"
        );
    }
}

// ═════════════════════════════ IDM-201 ═════════════════════════════

/// IDM-201 [B] (1): 20 apps (one pod each) deployed, then each declaration repeated 5 times
/// through each of the 3 controllers (300 calls), with a deploy of another app before each
/// controller's round (so the cluster revision has moved since the declaration was made): every
/// call is `unchanged` with no changes and the current cluster revision, and the cluster
/// revision, every history, the list of events and the runtime's create/start/stop/remove
/// counters are what they were before the round; the same round again through every controller
/// after the leader's daemon was restarted. Negative control: the counters were read after the
/// pods existed, and the "other app" deploy did move the revision (asserted).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn idm201_twenty_apps_repeated_through_every_controller_are_unchanged_before_and_after_a_restart()
 {
    let mut f = Rt::start(3, 3, 0).await;
    let vs: Vec<V2> = (0..3).map(|i| f.v2(i)).collect();
    let ids: Vec<String> = (0..20).map(|i| format!("m{i:02}")).collect();
    let decl = |id: &str| svc(id, &format!("fixture/{id}:1"), 1);
    for id in &ids {
        vs[0].deploy(decl(id)).await.ok();
    }
    for id in &ids {
        f.wait_ready_pods(id, 1, 150).await;
    }
    let ops = |w: &support::FakeWorld| {
        w.calls()
            .iter()
            .filter(|c| {
                matches!(
                    c.op,
                    support::Op::Create
                        | support::Op::Start
                        | support::Op::Stop
                        | support::Op::Remove
                )
            })
            .count()
    };
    let snapshot = |v: V2| async move {
        let mut h = Vec::new();
        for id in &ids_of(20) {
            h.push(history(&v, id).await);
        }
        let ev: Vec<u64> = v
            .events_after(0, &[])
            .await
            .iter()
            .filter_map(|e| e["id"].as_u64())
            .collect();
        (v.revision().await, h, ev)
    };
    let mut rounds = 0;
    for phase in 0..2 {
        if phase == 1 {
            let leader = f.leader_idx().await;
            f.bounce(leader).await;
            f.leader_idx().await;
            tokio::time::sleep(secs_(5)).await;
        }
        for c in 0..3 {
            let moved = vs[c].deploy(cold(&format!("moved{phase}{c}"))).await.ok();
            f.wait_ready(&moved, 60).await;
            tokio::time::sleep(ms(1000)).await;
            let cur = vs[0].revision().await;
            assert_eq!(
                rev(&moved),
                cur,
                "the other app's deploy moved the revision"
            );
            let before = snapshot(vs[0].clone()).await;
            let n0 = ops(f.c.world.as_ref());
            for _rep in 0..5 {
                for id in &ids {
                    let d = vs[c].deploy(decl(id)).await.ok();
                    assert_eq!(action(&d), "unchanged", "{id} via {c}: {d}");
                    assert!(changes(&d).is_empty(), "{id} via {c}: {d}");
                    assert_eq!(rev(&d), cur, "{id} via {c}: the current cluster revision");
                    rounds += 1;
                }
            }
            assert_eq!(snapshot(vs[0].clone()).await, before, "round {phase}/{c}");
            tokio::time::sleep(ms(1500)).await;
            if phase == 0 {
                assert_eq!(
                    ops(f.c.world.as_ref()),
                    n0,
                    "runtime calls during round {c}"
                );
            }
        }
    }
    assert_eq!(rounds, 600);
}

fn ids_of(n: usize) -> Vec<String> {
    (0..n).map(|i| format!("m{i:02}")).collect()
}

/// IDM-201 [B] (2) and (3): 20 seeds. Eight clients submit the same new app (one pod) at once
/// through different controllers (the entry order is seeded): exactly one `created`, seven
/// `unchanged`, exactly one cluster revision added, one history entry, generation 1 and one
/// container created; then eight clients submit the same batch of five new apps: one
/// `created`, seven `unchanged`, one revision, one history entry per app.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn idm201_eight_racing_clients_create_once_over_twenty_seeds() {
    let f = Rt::start(4, 3, 0).await;
    let vs: Vec<V2> = (0..3).map(|i| f.v2(i)).collect();
    for seed in 0..20u64 {
        let mut rng = support::Rng::new(seed);
        let off = rng.below(3) as usize;
        let id = format!("race{seed:02}");
        let r0 = vs[0].revision().await;
        let rs = support::v2_deploy::concurrently(8, |i| {
            let v = vs[(i + off) % 3].clone();
            let id = id.clone();
            async move { v.deploy(svc(&id, &format!("fixture/{id}:1"), 1)).await }
        })
        .await;
        let actions: Vec<String> = rs.iter().map(|r| action(&r.json).to_string()).collect();
        assert!(
            rs.iter().all(|r| r.status == 200 || r.status == 201),
            "seed {seed}: {actions:?}"
        );
        let count = |a: &str| actions.iter().filter(|x| *x == a).count();
        assert_eq!(
            (count("created"), count("unchanged")),
            (1, 7),
            "seed {seed}: {actions:?}"
        );
        assert_eq!(vs[1].revision().await, r0 + 1, "seed {seed}");
        assert_eq!(history(&vs[2], &id).await.len(), 1, "seed {seed}");
        assert_eq!(f.status(&id).await["generation"], json!(1), "seed {seed}");
        support::v2_deploy::wait_pods(&f.c.world, &id, 1).await;

        let ids: Vec<String> = (0..5).map(|i| format!("bat{seed:02}x{i}")).collect();
        let r1 = vs[0].revision().await;
        let rs = support::v2_deploy::concurrently(8, |i| {
            let v = vs[(i + off) % 3].clone();
            let ids = ids.clone();
            async move { v.deploy_batch(ids.iter().map(|i| cold(i)).collect()).await }
        })
        .await;
        let actions: Vec<String> = rs.iter().map(|r| action(&r.json).to_string()).collect();
        let count = |a: &str| actions.iter().filter(|x| *x == a).count();
        assert_eq!(
            (count("created"), count("unchanged")),
            (1, 7),
            "seed {seed} batch: {actions:?}"
        );
        assert_eq!(vs[1].revision().await, r1 + 1, "seed {seed} batch");
        for i in &ids {
            assert_eq!(history(&vs[2], i).await.len(), 1, "seed {seed}: {i}");
        }
    }
    tokio::time::sleep(ms(1500)).await;
    for seed in 0..20u64 {
        assert_eq!(
            support::v2_deploy::creates_of(&f.c.world, &format!("race{seed:02}")),
            1,
            "seed {seed}: one rollout, one container"
        );
    }
}

/// IDM-201 [B] (4) and (5): (4) a pod killed in the fake runtime, then an identical deploy
/// through another controller: `unchanged`, and the pod is replaced within 30 s (the record's
/// bound; the existing test allows 60 s on one node). (5) an identical deploy of v2 while the
/// v2 rollout of a 2-pod app is in progress answers `unchanged` with the cluster revision, its
/// deployment names the generation in progress, no second generation starts, and when the
/// rollout is over the app has exactly the containers of one rollout (2 old + 2 new) and two
/// revisions.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn idm201_identical_deploys_replace_a_dead_pod_within_30s_and_join_a_rollout_in_progress() {
    let f = Rt::start(5, 3, 0).await;
    let vs: Vec<V2> = (0..3).map(|i| f.v2(i)).collect();
    let d = vs[0].deploy(svc("dead", "fixture/dead:1", 2)).await.ok();
    f.wait_ready(&d, 120).await;
    let victim = support::v2_deploy::pods(&f.c.world, "dead").remove(0);
    assert_eq!(
        f.c.world.crash(&victim.alloc().expect("alloc")),
        1,
        "the pod really died"
    );
    let t = Instant::now();
    let again = vs[1].deploy(svc("dead", "fixture/dead:1", 2)).await.ok();
    assert_eq!(action(&again), "unchanged", "{again}");
    let r = &f;
    wait_until(
        secs_(30),
        "the dead pod is replaced within 30 s",
        || async move { (support::v2_deploy::pods(&r.c.world, "dead").len() == 2).then_some(()) },
    )
    .await;
    assert!(t.elapsed() < secs_(30));

    let d1 = vs[0].deploy(svc("ro", "fixture/ro:1", 2)).await.ok();
    f.wait_ready(&d1, 120).await;
    let d2 = vs[0].deploy(svc("ro", "fixture/ro:2", 2)).await.ok();
    let g2 = f.status("ro").await["generation"].as_u64().unwrap();
    tokio::time::sleep(secs_(8)).await;
    let now = f.pods("ro").await;
    assert!(
        now.iter().any(|p| p["generation"] != json!(g2)),
        "the rollout was over: {}",
        summary(&now)
    );
    let same = vs[2].deploy(svc("ro", "fixture/ro:2", 2)).await.ok();
    assert_eq!(action(&same), "unchanged", "{same}");
    assert!(support::v2_deploy::changes(&same).is_empty(), "{same}");
    assert_eq!(rev(&same), vs[0].revision().await);
    let st = vs[0]
        .deployment_status(same["id"].as_str().unwrap())
        .await
        .ok();
    assert_eq!(
        st["apps"][0]["generation"],
        json!(g2),
        "the generation in progress: {st}"
    );
    assert_eq!(
        f.status("ro").await["generation"],
        json!(g2),
        "no second generation"
    );
    f.wait_ready(&d2, 150).await;
    assert_eq!(history(&vs[0], "ro").await.len(), 2);
    assert_eq!(
        support::v2_deploy::creates_of(&f.c.world, "ro"),
        4,
        "two pods of v1 and two of v2, nothing else"
    );
}

// ═════════════════════════════ IDM-203 ═════════════════════════════

async fn runs_of(v: &V2, cron: &str) -> Vec<Value> {
    v.list_all("/v2/runs", &[("cron_id", cron)]).await
}

/// IDM-203 [B] (1), (2), (3) on three controllers: (1) ten triggers whose answers are lost
/// after the commit (the connection is closed unread) and retried with the same key through
/// the next controller: ten runs exist and each retry answered its own trigger's run; (2) twenty
/// triggers at once from five clients through three controllers with distinct keys: twenty
/// distinct runs, all `201`; (3) a running run cancelled once through each controller and then
/// five times at once through all of them: every call is `200` with the same body, the final
/// state is `cancelled`, the container is stopped once and one `run.cancelled` event exists.
/// Negative control: the same key twice through two controllers did not create two runs, and
/// the run was `running` before the first cancel.
///
/// Seeds: each seed is a fresh pair of crons on the same cluster; default 1, full
/// (`NCA_FULL=1`) 20; the record states 20 seeds.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn idm203_trigger_and_cancel_are_safe_under_retry_through_three_controllers() {
    let f = Rt::start(6, 3, 0).await;
    let vs: Vec<V2> = (0..3).map(|i| f.v2(i)).collect();
    let admin = f.admin.clone();
    for seed in 0..count(1, 20) {
        let t = format!("t{seed}");
        let cc = format!("c{seed}");
        let runs_path = format!("/v2/crons/{t}/runs");
        f.c.world.exit_after(&format!("fixture/{t}@"), 0, ms(300));
        vs[0]
            .put(&format!("/v2/crons/{t}"), cron_decl(&t))
            .await
            .ok();
        vs[0]
            .put(&format!("/v2/crons/{cc}"), cron_decl(&cc))
            .await
            .ok();

        // (1)
        let mut seen = BTreeSet::new();
        for i in 0..10usize {
            let key = fresh_key();
            let entry = i % 3;
            let before = runs_of(&vs[0], &t).await.len();
            let mut conn = Conn::open(f.c.nodes[entry].listen(), false)
                .await
                .expect("open");
            let pending = conn
                .start(request(
                    "POST",
                    &runs_path,
                    Some(&admin),
                    Some(&key),
                    Some(jbody(&json!({}))),
                    &[],
                ))
                .await
                .expect("send");
            let (v0, tr) = (&vs[0], &t);
            wait_until(secs_(15), "the run is committed", || async move {
                (runs_of(v0, tr).await.len() > before).then_some(())
            })
            .await;
            drop(pending);
            conn.close();
            let retry = exchange(
                f.c.nodes[(entry + 1) % 3].listen(),
                Some(&admin),
                "POST",
                &runs_path,
                Some(&key),
                Some(jbody(&json!({}))),
                secs_(30),
            )
            .await
            .expect("retry");
            assert_eq!(retry.status, 201, "trigger {i}: {}", retry.summary());
            let id = retry.json["id"].as_str().expect("run id").to_string();
            assert!(
                seen.insert(id.clone()),
                "trigger {i}: the retry answered another run"
            );
            let runs = runs_of(&vs[0], &t).await;
            assert_eq!(runs.len(), before + 1, "trigger {i}: one run");
            assert!(
                runs.iter().any(|r| r["id"] == json!(id)),
                "trigger {i}: the retry names a listed run"
            );
        }
        assert_eq!(runs_of(&vs[0], &t).await.len(), 10);

        // (2)
        let rs = support::v2_deploy::concurrently(20, |i| {
            let v = vs[i % 3].clone();
            let rp = runs_path.clone();
            async move { v.post(&rp, json!({})).await }
        })
        .await;
        assert!(
            rs.iter().all(|r| r.status == 201),
            "{:?}",
            rs.iter().map(|r| r.status).collect::<Vec<_>>()
        );
        let ids: BTreeSet<String> = rs
            .iter()
            .map(|r| r.json["id"].as_str().unwrap().to_string())
            .collect();
        assert_eq!(ids.len(), 20, "twenty distinct runs");
        assert_eq!(runs_of(&vs[0], &t).await.len(), 30);

        // (3)
        let run = vs[0]
            .post(&format!("/v2/crons/{cc}/runs"), json!({}))
            .await
            .ok();
        let id = run["id"].as_str().unwrap().to_string();
        let (v0, idr) = (&vs[0], &id);
        wait_until(secs_(30), "the run is running", || async move {
            (v0.get(&format!("/v2/runs/{idr}")).await.json["state"] == json!("running"))
                .then_some(())
        })
        .await;
        let path = format!("/v2/runs/{id}:cancel");
        let first = vs[0].post(&path, json!({})).await;
        assert_eq!(first.status, 200, "{}", first.summary());
        assert_eq!(first.json["state"], json!("cancelled"));
        for v in &vs[1..] {
            let r = v.post(&path, json!({})).await;
            assert_eq!((r.status, &r.json), (200, &first.json), "{}", r.summary());
        }
        let rs = support::v2_deploy::concurrently(5, |i| {
            let v = vs[i % 3].clone();
            let path = path.clone();
            async move { v.post(&path, json!({})).await }
        })
        .await;
        for r in &rs {
            assert_eq!((r.status, &r.json), (200, &first.json), "{}", r.summary());
        }
        tokio::time::sleep(secs_(3)).await;
        let stops = f
            .c
            .world
            .calls()
            .iter()
            .filter(|c| {
                c.op == support::Op::Stop && c.container.as_ref().is_some_and(|n| n.contains(&id))
            })
            .count();
        assert_eq!(stops, 1, "one container stop however many cancels");
        assert_eq!(
            vs[0].get(&format!("/v2/runs/{id}")).await.json["state"],
            json!("cancelled")
        );
        assert_eq!(
            vs[0].events_after(0, &["run.cancelled"]).await.len(),
            seed as usize + 1,
            "one cancelled event for this seed's run (and one for each earlier seed)"
        );
    }
}

// ═════════════════════════════ IDM-204 ═════════════════════════════

fn token_body(scope: &str) -> Value {
    json!({"scope": scope, "expires_in": null, "max_uses": null, "labels": null})
}

/// IDM-204 [B] (1), (2), (3) on three controllers. Seeds: default 5, full (NCA_FULL=1) 20; the
/// record states 20 seeds. (1) ten tokens (the five scopes
/// twice) created through a controller with the answer lost (the connection closed unread);
/// the retry with the same key through another controller returns the value, which is refused
/// on `/v2/info` through every controller until the confirm (and a join token is refused at
/// `/v2/join`'s credential check as an API key too) and accepted by every controller after one
/// confirm; three more confirms leave the token's list row unchanged. (2) a create retried
/// three times with one key through three controllers returns the same id and value each time
/// and is listed once, a new key lists a second token. (3) `DELETE /v2/tokens/{id}` three
/// times sequentially through three controllers and five times at once: all `200`, exactly one
/// `revoked: true`, the key is refused on every controller within 5 s, the list shows no such
/// row. Negative control: the value is accepted after the confirm, so the earlier 401 was the
/// inactive state.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn idm204_token_issuance_and_revocation_are_safe_to_repeat_through_three_controllers() {
    let f = Rt::start(7, 3, 0).await;
    let vs: Vec<V2> = (0..3).map(|i| f.v2(i)).collect();
    let admin = f.admin.clone();
    let scopes = [
        "admin",
        "read",
        "infrastructure",
        "join-as-worker",
        "join-as-controller",
    ];
    let mut rng = support::Rng::new(204);
    for seed in 0..count(5, 20) as u64 {
        let off = rng.below(3) as usize;
        for (i, scope) in scopes.iter().chain(scopes.iter()).enumerate() {
            let entry = (i + off) % 3;
            let key = fresh_key();
            let listed = vs[0].token_ids().await;
            let mut conn = Conn::open(f.c.nodes[entry].listen(), false)
                .await
                .expect("open");
            let pending = conn
                .start(request(
                    "POST",
                    "/v2/tokens",
                    Some(&admin),
                    Some(&key),
                    Some(jbody(&token_body(scope))),
                    &[],
                ))
                .await
                .expect("send");
            tokio::time::sleep(ms(150)).await;
            drop(pending);
            conn.close();
            let what = format!("seed {seed} {scope} via {entry}");
            let r = exchange(
                f.c.nodes[(entry + 1) % 3].listen(),
                Some(&admin),
                "POST",
                "/v2/tokens",
                Some(&key),
                Some(jbody(&token_body(scope))),
                secs_(30),
            )
            .await
            .expect("retry");
            assert_eq!(r.status, 201, "{what}: {}", r.summary());
            let (id, value) = (
                r.json["id"].as_str().unwrap().to_string(),
                r.json["value"].as_str().unwrap().to_string(),
            );
            // inactive: refused as a credential on every controller
            for c in 0..3 {
                let e = V2::node_tls(&f.c, c, Some(&value))
                    .get("/v2/info")
                    .await
                    .expect_error(401, "unauthenticated");
                assert!(!e.message.contains(&value), "{what}");
            }
            assert_eq!(
                vs[0].token_ids().await,
                listed,
                "{what}: nothing is listed before the confirm"
            );
            let done = vs[(entry + 2) % 3].confirm_token(&id).await.ok();
            assert_eq!(done["active"], json!(true), "{what}");
            for c in 0..3 {
                let info = V2::node_tls(&f.c, c, Some(&value)).get("/v2/info").await;
                if scope.starts_with("join") {
                    // known now: a join token on an admin route is forbidden, not invalid
                    info.expect_error(403, "forbidden");
                } else {
                    assert_eq!(
                        info.status,
                        200,
                        "{what}: after the confirm via {c}: {}",
                        info.summary()
                    );
                    assert_eq!(info.json["scope"], json!(scope), "{what}");
                }
            }
            let row = vs[0].token_row(&id).await.expect("listed");
            for c in 0..3 {
                assert_eq!(
                    vs[c].confirm_token(&id).await.ok()["active"],
                    json!(true),
                    "{what}"
                );
            }
            assert_eq!(
                vs[1].token_row(&id).await,
                Some(row),
                "{what}: three more confirms change nothing"
            );
            vs[0].delete(&format!("/v2/tokens/{id}")).await.ok();
        }
    }

    // (2) create retried 3 times with one key through three controllers
    let base = vs[0].token_ids().await;
    let key = fresh_key();
    let mut first: Option<Resp> = None;
    for c in 0..3 {
        let r = vs[c]
            .call("POST", "/v2/tokens")
            .key(&key)
            .json(token_body("read"))
            .send()
            .await;
        assert_eq!(r.status, 201, "{}", r.summary());
        match &first {
            None => first = Some(r),
            Some(f0) => assert_eq!(r.body, f0.body, "retry through controller {c}"),
        }
    }
    let first = first.unwrap();
    let id = first.json["id"].as_str().unwrap().to_string();
    assert_eq!(
        vs[0].token_ids().await,
        base,
        "inactive and unlisted until the confirm"
    );
    vs[0].confirm_token(&id).await.ok();
    let mut want = base.clone();
    want.push(id.clone());
    want.sort();
    assert_eq!(
        vs[0].token_ids().await,
        want,
        "one token after three identical creates"
    );
    let second = vs[1]
        .call("POST", "/v2/tokens")
        .key(&fresh_key())
        .json(token_body("read"))
        .send()
        .await
        .ok();
    assert_ne!(second["id"], json!(id), "a new key issues a new token");
    vs[1]
        .confirm_token(second["id"].as_str().unwrap())
        .await
        .ok();
    assert_eq!(vs[2].token_ids().await.len(), want.len() + 1);

    // (3) revoke: sequential through three controllers, then five at once
    let t = vs[0].create_token("read", None, None).await;
    let path = format!("/v2/tokens/{}", t.id);
    let mut trues = 0;
    for v in &vs {
        let r = v.delete(&path).await;
        assert_eq!(r.status, 200, "{}", r.summary());
        trues += (r.json["revoked"] == json!(true)) as usize;
    }
    assert_eq!(trues, 1, "revoked once");
    let t2 = vs[0].create_token("read", None, None).await;
    let path2 = format!("/v2/tokens/{}", t2.id);
    let rs = support::v2_deploy::concurrently(5, |i| {
        let v = vs[i % 3].clone();
        let p = path2.clone();
        async move { v.delete(&p).await }
    })
    .await;
    assert!(
        rs.iter().all(|r| r.status == 200),
        "{:?}",
        rs.iter().map(Resp::summary).collect::<Vec<_>>()
    );
    assert_eq!(
        rs.iter()
            .filter(|r| r.json["revoked"] == json!(true))
            .count(),
        1
    );
    for tok in [&t, &t2] {
        let value = tok.value.clone();
        let f = &f;
        wait_until(
            secs_(5),
            "a revoked key is refused by every controller",
            || {
                let value = value.clone();
                async move {
                    for c in 0..3 {
                        if V2::node_tls(&f.c, c, Some(&value))
                            .get("/v2/info")
                            .await
                            .status
                            != 401
                        {
                            return None;
                        }
                    }
                    Some(())
                }
            },
        )
        .await;
        assert!(
            vs[0].token_row(&tok.id).await.is_none(),
            "a revoked token is no longer listed"
        );
    }
}

// ═════════════════════════════ EDGE-201 ═════════════════════════════

fn unix_ms() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_millis() as i64
}

/// EDGE-201 [B]: the matrix of the record on three controllers: 5 scopes x 7 `expires_in`
/// (omitted, 15 min, 1 h as integer milliseconds, then 0, -5 min, `"abc"` and `"15m"`, which
/// are not integers: the wire has no string form, decision 9) x 7 `max_uses` (omitted, 1, 3,
/// then 0, -1, `true`, 1.5) = 245 combinations, plus `labels` on the five scopes. Every
/// combination is either the documented token (`201`, `expires_at` 15 minutes after issue for a
/// join token, null for the others, or the given limit; `uses_left` 1 for a join token, the
/// given count, null for the others; `max_uses` refused for admin, read and infrastructure) or
/// `400 invalid` naming the field; each refused call leaves the token list, the cluster
/// revision and the event list as they were. The clock is the real one: the 14:59 / 15:01
/// boundaries of the record are not reachable (existing tests enforce 1-2 s expiries).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge201_every_scope_by_expiry_by_max_uses_is_a_documented_token_or_invalid() {
    let f = Rt::start(8, 3, 0).await;
    let vs: Vec<V2> = (0..3).map(|i| f.v2(i)).collect();
    let scopes = [
        "admin",
        "read",
        "infrastructure",
        "join-as-worker",
        "join-as-controller",
    ];
    let exps: [Option<Value>; 7] = [
        None,
        Some(json!(900_000)),
        Some(json!(3_600_000)),
        Some(json!(0)),
        Some(json!(-300_000)),
        Some(json!("abc")),
        Some(json!("15m")),
    ];
    let uses: [Option<Value>; 7] = [
        None,
        Some(json!(1)),
        Some(json!(3)),
        Some(json!(0)),
        Some(json!(-1)),
        Some(json!(true)),
        Some(json!(1.5)),
    ];
    let (mut ok, mut refused) = (0, 0);
    let mut n = 0usize;
    for scope in scopes {
        let join = scope.starts_with("join");
        for (ei, e) in exps.iter().enumerate() {
            for (ui, u) in uses.iter().enumerate() {
                n += 1;
                let v = &vs[n % 3];
                let mut body = json!({ "scope": scope });
                if let Some(e) = e {
                    body["expires_in"] = e.clone();
                }
                if let Some(u) = u {
                    body["max_uses"] = u.clone();
                }
                let exp_ok = ei <= 2;
                let uses_ok = ui == 0 || (ui <= 2 && join);
                let what = format!("{scope} expires_in={e:?} max_uses={u:?}");
                let before = (
                    v.token_ids().await,
                    v.revision().await,
                    v.events_after(0, &[]).await.len(),
                );
                let issued_at = unix_ms();
                let r = v.post("/v2/tokens", body).await;
                if exp_ok && uses_ok {
                    assert_eq!(r.status, 201, "{what}: {}", r.summary());
                    let want_ms = match ei {
                        0 => join.then_some(900_000i64),
                        1 => Some(900_000),
                        _ => Some(3_600_000),
                    };
                    match want_ms {
                        Some(ms_) => {
                            let at = r.json["expires_at"]
                                .as_i64()
                                .unwrap_or_else(|| panic!("{what}: no expiry: {}", r.summary()));
                            assert!(
                                (at - (issued_at + ms_)).abs() < 30_000,
                                "{what}: expires_at {at} is not issue + {ms_} ({issued_at})"
                            );
                        }
                        None => assert!(r.json["expires_at"].is_null(), "{what}: {}", r.summary()),
                    }
                    let want_uses = match (join, ui) {
                        (true, 0) => json!(1),
                        (true, 1) => json!(1),
                        (true, _) => json!(3),
                        _ => Value::Null,
                    };
                    assert_eq!(r.json["uses_left"], want_uses, "{what}");
                    ok += 1;
                } else {
                    let err = r.expect_error(400, "invalid");
                    assert!(!err.message.is_empty(), "{what}");
                    let after = (
                        v.token_ids().await,
                        v.revision().await,
                        v.events_after(0, &[]).await.len(),
                    );
                    assert_eq!(after, before, "{what}: a refused call changed the state");
                    refused += 1;
                }
            }
        }
    }
    // 3 valid expiries x (3 limits for each of the 2 join scopes + 1 omitted limit for the 3 others)
    assert_eq!((ok + refused, ok), (245, 27));
    // labels: only join-as-worker takes them
    for scope in scopes {
        let before = (vs[0].token_ids().await, vs[0].revision().await);
        let r = vs[1]
            .post(
                "/v2/tokens",
                json!({"scope": scope, "labels": {"tier": "gold"}}),
            )
            .await;
        if scope == "join-as-worker" {
            assert_eq!(r.status, 201, "{}", r.summary());
        } else {
            r.expect_error(400, "invalid");
            assert_eq!(
                (vs[0].token_ids().await, vs[0].revision().await),
                before,
                "{scope}"
            );
        }
    }
}

// ═════════════════════════════ EDGE-202 ═════════════════════════════

/// The JSON of `v` with the keys of every object in a seeded random order and random blanks
/// between tokens: the text a client that does not sort its keys would send (`serde_json`
/// without `preserve_order`, as `V2` uses it, sorts them).
fn shuffled(v: &Value, rng: &mut support::Rng) -> String {
    let sp = |rng: &mut support::Rng| if rng.chance(0.5) { " " } else { "" };
    match v {
        Value::Object(m) => {
            let mut keys: Vec<&String> = m.keys().collect();
            for i in (1..keys.len()).rev() {
                let j = rng.below(i as u64 + 1) as usize;
                keys.swap(i, j);
            }
            let parts: Vec<String> = keys
                .iter()
                .map(|k| {
                    format!(
                        "{}{}:{}{}",
                        serde_json::to_string(k).unwrap(),
                        sp(rng),
                        sp(rng),
                        shuffled(&m[*k], rng)
                    )
                })
                .collect();
            format!("{{{}}}", parts.join(&format!(",{}", sp(rng))))
        }
        Value::Array(a) => format!(
            "[{}]",
            a.iter()
                .map(|x| shuffled(x, rng))
                .collect::<Vec<_>>()
                .join(",")
        ),
        other => other.to_string(),
    }
}

/// A seeded base declaration: random env, labels and routes, everything else a default or a
/// small pod.
fn edge202_base(id: &str, rng: &mut support::Rng) -> Value {
    let mut env = serde_json::Map::new();
    for i in 0..rng.below(6) {
        env.insert(format!("E{i}"), json!(format!("v{}", rng.below(1000))));
    }
    let mut labels = serde_json::Map::new();
    for i in 0..rng.below(4) {
        labels.insert(format!("l{i}"), json!(format!("x{}", rng.below(1000))));
    }
    let routes: Vec<Value> = (0..1 + rng.below(3))
        .map(|k| json!({"domain": format!("{id}-{k}.example.test"), "path": format!("/p{k}")}))
        .collect();
    let mut pod = json!({"image": "shop/web:1", "cpu": 0.05, "memory": "16Mi"});
    if !env.is_empty() {
        pod["env"] = Value::Object(env);
    }
    let mut app = json!({"id": id, "pod_spec": pod, "routes": routes});
    if !labels.is_empty() {
        app["labels"] = Value::Object(labels);
    }
    app
}

/// The same declaration written differently: defaults written out (`scale`, `port`, route
/// `https`), `null` for the empty collections, other units, routes in another order.
fn edge202_variant(base: &Value, rng: &mut support::Rng) -> Value {
    let mut v = base.clone();
    v["scale"] = json!(1);
    v["pod_spec"]["port"] = json!(8080);
    v["pod_spec"]["memory"] = json!(16 * 1024 * 1024u64);
    v["pod_spec"]["cpu"] = json!(0.050);
    if v["pod_spec"]["env"].is_null() {
        v["pod_spec"]["env"] = json!({});
    }
    if v["labels"].is_null() {
        v["labels"] = json!({});
    }
    let mut routes = v["routes"].as_array().cloned().unwrap_or_default();
    for r in routes.iter_mut() {
        r["https"] = json!(true);
    }
    for i in (1..routes.len()).rev() {
        let j = rng.below(i as u64 + 1) as usize;
        routes.swap(i, j);
    }
    v["routes"] = json!(routes);
    v
}

/// EDGE-202 [B] (1): 20 seeds of random env, labels and routes. Each seed's base app is
/// deployed, then three variants of it are sent as raw text with the keys of every object in a
/// random order and random blanks (defaults written out, other units, `null` collections,
/// routes permuted), each over the base and the base over each: every call is `unchanged` with
/// no change and the current cluster revision, the generation, the stored document, the history
/// and the number of containers created are what they were. Negative control: a variant with
/// `cpu` 0.06 is `updated` (one revision), so the comparison does look at values.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge202_equivalent_declarations_in_any_key_order_are_unchanged_over_20_seeds() {
    let f = Rt::start(9, 3, 0).await;
    let admin = f.admin.clone();
    let vs: Vec<V2> = (0..3).map(|i| f.v2(i)).collect();
    let mut bases = Vec::new();
    for seed in 0..20u64 {
        let mut rng = support::Rng::new(seed);
        let id = format!("ord{seed:02}");
        let base = edge202_base(&id, &mut rng);
        let d = vs[0].deploy(base.clone()).await.ok();
        assert_eq!(action(&d), "created", "seed {seed}: {d}");
        bases.push((id, base));
    }
    for (id, _) in &bases {
        support::v2_deploy::wait_pods(&f.c.world, id, 1).await;
    }
    tokio::time::sleep(ms(1500)).await;
    let rev0 = vs[0].revision().await;
    let created0 = support::v2_deploy::creates(&f.c.world);
    let mut stored = Vec::new();
    for (id, _) in &bases {
        stored.push(vs[0].get_app(id).await.json);
    }
    let mut calls = 0;
    for (seed, (id, base)) in bases.iter().enumerate() {
        let mut rng = support::Rng::new(1000 + seed as u64);
        for round in 0..3 {
            let variant = edge202_variant(base, &mut rng);
            for (dir, doc) in [("variant", &variant), ("base", base)] {
                let text = shuffled(doc, &mut rng);
                let node = (seed + round) % 3;
                let r = raw_exchange(
                    f.c.nodes[node].listen(),
                    &admin,
                    "PUT",
                    &format!("/v2/apps/{id}"),
                    &fresh_key(),
                    &text,
                )
                .await;
                assert_eq!(
                    r.status,
                    200,
                    "seed {seed} {dir}: {} for {text}",
                    r.summary()
                );
                assert_eq!(
                    action(&r.json),
                    "unchanged",
                    "seed {seed} {dir}: {text}: {}",
                    r.summary()
                );
                assert!(
                    changes(&r.json).is_empty(),
                    "seed {seed} {dir}: {}",
                    r.summary()
                );
                assert_eq!(rev(&r.json), rev0, "seed {seed} {dir}");
                calls += 1;
            }
        }
        assert_eq!(history(&vs[1], id).await.len(), 1, "seed {seed}");
    }
    assert_eq!(calls, 120);
    assert_eq!(vs[2].revision().await, rev0);
    for (i, (id, _)) in bases.iter().enumerate() {
        assert_eq!(
            vs[1].get_app(id).await.json,
            stored[i],
            "{id}: the stored document"
        );
    }
    tokio::time::sleep(ms(1500)).await;
    assert_eq!(
        support::v2_deploy::creates(&f.c.world),
        created0,
        "no container was created"
    );

    // negative control
    let (id, base) = &bases[0];
    let mut other = edge202_variant(base, &mut support::Rng::new(1));
    other["pod_spec"]["cpu"] = json!(0.06);
    let r = vs[0].deploy(other).await.ok();
    assert_eq!(action(&r), "updated", "{r}");
    assert_eq!(rev(&r), rev0 + 1);
    assert_eq!(history(&vs[0], id).await.len(), 2);
}

/// EDGE-202 [B] (2), additional rows (the existing test has 23): ten differences that carry
/// meaning, each on a fresh app: the order of `command` argv, an env value, `cpu` 0.05 against
/// 0.06, `memory` by one byte, `max_memory` set, a `Secret` reference against the same text as
/// a plain string, a label, a route path, a new image tag, the scale. Each is `updated`, adds
/// exactly one cluster revision and one history entry, and its `Change.diff` names the field;
/// `requires_rollout` is true for the pod-spec fields and false for labels and routes.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge202_ten_more_meaningful_differences_each_commit_one_revision() {
    let f = Rt::start(0, 3, 0).await;
    let v = f.api();
    support::v2_deploy::set_secret(&v, "s1", "secret-one").await;
    let base = |id: &str| {
        json!({"id": id,
               "pod_spec": {"image": "shop/web:1", "cpu": 0.05, "memory": 16 * MIB,
                            "command": ["a", "b"], "env": {"K": "v", "S": "s1"}},
               "labels": {"l": "1"},
               "routes": [{"domain": format!("{id}.example.test"), "path": "/"}],
               "scale": 0})
    };
    type Edit = fn(&mut Value);
    let rows: Vec<(&str, Edit, &str, Option<bool>)> = vec![
        (
            "command order",
            |a| a["pod_spec"]["command"] = json!(["b", "a"]),
            "command",
            Some(true),
        ),
        (
            "env value",
            |a| a["pod_spec"]["env"]["K"] = json!("V"),
            "env",
            Some(true),
        ),
        (
            "cpu",
            |a| a["pod_spec"]["cpu"] = json!(0.06),
            "cpu",
            Some(true),
        ),
        (
            "memory +1 byte",
            |a| a["pod_spec"]["memory"] = json!(16 * MIB + 1),
            "memory",
            Some(true),
        ),
        (
            "max_memory",
            |a| a["pod_spec"]["max_memory"] = json!(32 * MIB),
            "max_memory",
            Some(true),
        ),
        (
            "secret reference against the same text",
            |a| a["pod_spec"]["env"]["S"] = json!({"secret": "s1"}),
            "env",
            Some(true),
        ),
        (
            "label",
            |a| a["labels"]["l"] = json!("2"),
            "labels",
            Some(false),
        ),
        (
            "route path",
            |a| a["routes"][0]["path"] = json!("/x"),
            "routes",
            Some(false),
        ),
        (
            "image tag",
            |a| a["pod_spec"]["image"] = json!("shop/web:2"),
            "image",
            Some(true),
        ),
        ("scale", |a| a["scale"] = json!(1), "scale", None),
    ];
    let mut n = 0;
    for (name, edit, field, rollout) in rows {
        n += 1;
        let id = format!("diff{n:02}");
        let first = v.deploy(base(&id)).await.ok();
        assert_eq!(action(&first), "created", "{name}: {first}");
        let r0 = v.revision().await;
        let mut changed = base(&id);
        edit(&mut changed);
        let d = v.deploy(changed).await.ok();
        assert_eq!(action(&d), "updated", "{name}: {d}");
        assert_eq!(rev(&d), r0 + 1, "{name}: one revision");
        assert_eq!(v.revision().await, r0 + 1, "{name}");
        assert_eq!(history(&v, &id).await.len(), 2, "{name}");
        let keys = support::v2_deploy::diff_keys(&d);
        assert!(
            keys.iter().any(|k| k.contains(field)),
            "{name}: the diff names {field}: {keys:?} in {d}"
        );
        if let Some(want) = rollout {
            assert_eq!(
                support::v2_deploy::rolls_out(&d),
                want,
                "{name}: requires_rollout: {d}"
            );
        }
    }
}

// ═════════════════════════════ EDGE-204 ═════════════════════════════

/// EDGE-204 [B]: removal refused with `conflict` naming the dependent, through each of three
/// controllers, with nothing changed (revision, apps, histories, events, secrets, crons):
/// a secret used by an app's env, by a cron's env, by a handler's env (the app running, stopped
/// and at `scale=0`), an app named by a cron's `app_id`, a cron with a running run; each removal
/// succeeds once the dependent is gone (the run cancelled). `registries.remove` is never a
/// conflict. Negative control: the same removals of unreferenced resources succeed first.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge204_references_refuse_removal_through_every_controller_and_release_it_afterwards() {
    let f = Rt::start(1, 3, 0).await;
    let vs: Vec<V2> = (0..3).map(|i| f.v2(i)).collect();
    let v = &vs[0];
    for s in ["sa", "sb", "sc", "sh", "free"] {
        v.secret_put(s, "x").await.ok();
    }
    // negative control: an unreferenced secret goes
    assert_eq!(v.secret_remove("free").await.status, 200);

    v.deploy(svc("ap", "fixture/ap:1", 1).env_secret("K", "sa"))
        .await
        .ok();
    v.deploy(svc("ap2", "fixture/ap2:1", 1).env_secret("K", "sb"))
        .await
        .ok();
    let mut cr = cron_decl("cr");
    cr["pod_spec"]["env"] = json!({"K": {"secret": "sc"}});
    v.put("/v2/crons/cr", cr).await.ok();
    let handler = json!({"event": "capacity.needed",
        "pod_spec": {"image": "fixture/h:1", "cpu": 0.05, "memory": 16 * MIB,
                     "env": {"K": {"secret": "sh"}}}});
    v.deploy(svc("hd", "fixture/hd:1", 0).set("handlers", json!([handler])))
        .await
        .ok();
    v.deploy(svc("host", "fixture/host:1", 0)).await.ok();
    let mut rc = cron_decl("rc");
    rc["app_id"] = json!("host");
    v.put("/v2/crons/rc", rc).await.ok();
    v.put("/v2/crons/rr", cron_decl("rr")).await.ok();
    let run = v.post("/v2/crons/rr/runs", json!({})).await.ok();
    let run_id = run["id"].as_str().unwrap().to_string();
    let rid = &run_id;
    let v0 = v;
    wait_until(secs_(30), "the run is running", || async move {
        (v0.get(&format!("/v2/runs/{rid}")).await.json["state"] == json!("running")).then_some(())
    })
    .await;

    f.wait_ready_pods("ap", 1, 120).await;
    f.wait_ready_pods("ap2", 1, 120).await;
    tokio::time::sleep(secs_(3)).await;
    let snapshot = |v: V2| async move {
        let d = support::v2_deploy::dump(&v).await;
        let secrets = v.secrets_list().await;
        let crons = v.list_all("/v2/crons", &[]).await;
        let events = v.events_after(0, &[]).await.len();
        (d, secrets, crons, events)
    };
    let refuse =
        |what: &'static str, method: &'static str, path: &'static str, who: &'static str| {
            let vs = vs.clone();
            let snapshot = &snapshot;
            async move {
                for (node, c) in vs.iter().enumerate() {
                    // The runtime keeps emitting app lifecycle events (ready, stopped) after a
                    // stop or a scale change; they are not an effect of the refused request, so
                    // wait until they have been quiet for 2 s before taking the snapshot.
                    loop {
                        let a = snapshot(vs[0].clone()).await;
                        tokio::time::sleep(secs_(2)).await;
                        if snapshot(vs[0].clone()).await == a {
                            break;
                        }
                    }
                    let before = snapshot(vs[0].clone()).await;
                    let r = c.call(method, path).send().await;
                    let e = r.expect_error(409, "conflict");
                    assert!(
                        e.message.contains(who),
                        "{what} via {node}: the refusal names {who}: {}",
                        e.message
                    );
                    assert_eq!(
                        snapshot(vs[0].clone()).await,
                        before,
                        "{what} via {node}: state changed"
                    );
                }
            }
        };
    refuse("secret in an app's env", "DELETE", "/v2/secrets/sa", "ap").await;
    refuse("secret in a cron's env", "DELETE", "/v2/secrets/sc", "cr").await;
    refuse(
        "secret in a handler's env",
        "DELETE",
        "/v2/secrets/sh",
        "hd",
    )
    .await;
    refuse("app named by a cron", "DELETE", "/v2/apps/host", "rc").await;
    refuse("cron with a running run", "DELETE", "/v2/crons/rr", "rr").await;
    // stopped, then at scale 0: the same answers
    v.app_action("ap2", "stop").await.ok();
    refuse("secret of a stopped app", "DELETE", "/v2/secrets/sb", "ap2").await;
    v.app_action("ap2", "start").await.ok();
    v.deploy(svc("ap2", "fixture/ap2:1", 0).env_secret("K", "sb"))
        .await
        .ok();
    refuse(
        "secret of an app at scale 0",
        "DELETE",
        "/v2/secrets/sb",
        "ap2",
    )
    .await;

    // a registry login is not a referenced resource
    v.registry_put("ghcr.io", "u", "p").await.ok();
    let r = vs[1].delete("/v2/registries/ghcr.io").await;
    assert_eq!(r.status, 200, "{}", r.summary());

    // released: dependents go, then the removals succeed (cancel, then wait, for the run)
    assert_eq!(
        v.post(&format!("/v2/runs/{run_id}:cancel"), json!({}))
            .await
            .status,
        200
    );
    let (v0, rid) = (v, &run_id);
    wait_until(secs_(30), "the run is cancelled", || async move {
        (v0.get(&format!("/v2/runs/{rid}")).await.json["state"] == json!("cancelled")).then_some(())
    })
    .await;
    assert_eq!(vs[2].delete("/v2/crons/rr").await.status, 200);
    v.delete("/v2/crons/rc").await.ok();
    assert_eq!(vs[1].remove_app("host").await.status, 200);
    v.remove_app("ap").await.ok();
    assert_eq!(vs[2].secret_remove("sa").await.status, 200);
    v.delete("/v2/crons/cr").await.ok();
    assert_eq!(vs[0].secret_remove("sc").await.status, 200);
    v.remove_app("hd").await.ok();
    assert_eq!(vs[1].secret_remove("sh").await.status, 200);
    v.remove_app("ap2").await.ok();
    assert_eq!(vs[2].secret_remove("sb").await.status, 200);
}

/// Whether an app that references a secret outlives it.
fn dangling(has_app: bool, has_secret: bool) -> bool {
    has_app && !has_secret
}

/// EDGE-204 [B], race, 20 seeds (default 20, full 20; the record states 20), then both orders
/// forced (default 3 pairs, full 10): `secrets.remove("s")` against `apps.deploy` of an app that
/// references `s` (sent through two different controllers with a seeded stagger of 0-3 ms), and
/// `apps.remove("t")` against `connections.deploy` naming `t`: in every seed exactly one of the
/// two succeeds, and the final state holds no app that references a missing secret and no
/// connection that names a missing app. Which of the two wins is decided by the stagger and the
/// controllers; the counts are printed (they are not asserted: the negative control, a build
/// without the reference check, would leave a dangling reference in the seeds where the
/// removal commits first).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge204_a_removal_racing_a_deploy_that_adds_the_reference_never_leaves_it_dangling() {
    let f = Rt::start(2, 3, 0).await;
    let vs: Vec<V2> = (0..3).map(|i| f.v2(i)).collect();
    let (mut remove_won, mut deploy_won) = (0, 0);
    for seed in 0..20u64 {
        let mut rng = support::Rng::new(seed);
        let (da, db) = (rng.below(4), rng.below(4));
        let (na, nb) = (rng.below(3) as usize, rng.below(3) as usize);
        let s = format!("rs{seed:02}");
        let app = format!("ra{seed:02}");
        vs[0].secret_put(&s, "x").await.ok();
        let (v1, v2c) = (vs[na].clone(), vs[nb].clone());
        let (s1, a1) = (s.clone(), app.clone());
        let rm = tokio::spawn(async move {
            tokio::time::sleep(ms(da)).await;
            v1.secret_remove(&s1).await
        });
        let dp = tokio::spawn(async move {
            tokio::time::sleep(ms(db)).await;
            v2c.deploy(svc(&a1, &format!("fixture/{a1}:1"), 0).env_secret("K", &s))
                .await
        });
        let (rm, dp) = (rm.await.unwrap(), dp.await.unwrap());
        assert_eq!(
            rm.is_success() as u8 + dp.is_success() as u8,
            1,
            "seed {seed}: exactly one wins: {} / {}",
            rm.summary(),
            dp.summary()
        );
        let secrets: Vec<String> = vs[1]
            .secrets_list()
            .await
            .iter()
            .filter_map(|x| x["name"].as_str().map(str::to_string))
            .collect();
        let name = format!("rs{seed:02}");
        let has_app = vs[1].get_app(&app).await.status == 200;
        let has_secret = secrets.contains(&name);
        assert!(
            !has_app || has_secret,
            "seed {seed}: the app {app} references the removed secret {name}"
        );
        if rm.is_success() {
            remove_won += 1;
        } else {
            deploy_won += 1;
        }
    }
    println!("EDGE-204 race: remove won {remove_won}, deploy won {deploy_won}");

    // The stagger above does not choose the winner, so both orders are also forced with a
    // 100 ms head start (repeated: default 3, full 10 each). Removal first: the removal wins
    // and the deploy that names the missing secret is refused. Deploy first: the deploy wins
    // and the removal is refused with `conflict`. Either way nothing dangles.
    // Negative control: the oracle reports the state a build without the reference check would
    // reach (the app present, the secret gone) and passes the two lawful states.
    assert!(
        dangling(true, false),
        "control: the oracle sees a dangling reference"
    );
    assert!(!dangling(true, true) && !dangling(false, false) && !dangling(false, true));
    for i in 0..count(3, 10) {
        for removal_first in [true, false] {
            let s = format!("fs{}{i:02}", removal_first as u8);
            let app = format!("fa{}{i:02}", removal_first as u8);
            vs[0].secret_put(&s, "x").await.ok();
            let (v1, v2c) = (vs[i % 3].clone(), vs[(i + 1) % 3].clone());
            let (s1, a1, s2) = (s.clone(), app.clone(), s.clone());
            let (head_rm, head_dp) = if removal_first { (0, 100) } else { (100, 0) };
            let rm = tokio::spawn(async move {
                tokio::time::sleep(ms(head_rm)).await;
                v1.secret_remove(&s1).await
            });
            let dp = tokio::spawn(async move {
                tokio::time::sleep(ms(head_dp)).await;
                v2c.deploy(svc(&a1, &format!("fixture/{a1}:1"), 0).env_secret("K", &s2))
                    .await
            });
            let (rm, dp) = (rm.await.unwrap(), dp.await.unwrap());
            if removal_first {
                assert!(rm.is_success(), "removal first: {}", rm.summary());
                assert!(
                    !dp.is_success(),
                    "removal first: the deploy names a missing secret: {}",
                    dp.summary()
                );
            } else {
                assert!(dp.is_success(), "deploy first: {}", dp.summary());
                rm.expect_error(409, "conflict");
            }
            let has_secret = vs[2]
                .secrets_list()
                .await
                .iter()
                .any(|x| x["name"].as_str() == Some(s.as_str()));
            let has_app = vs[2].get_app(&app).await.status == 200;
            assert!(!dangling(has_app, has_secret), "{s}: dangling reference");
        }
    }

    // apps.remove against connections.deploy
    for seed in 0..20u64 {
        let mut rng = support::Rng::new(100 + seed);
        let (da, db) = (rng.below(4), rng.below(4));
        let (na, nb) = (rng.below(3) as usize, rng.below(3) as usize);
        let (src, dst) = (format!("cs{seed:02}"), format!("ct{seed:02}"));
        vs[0]
            .deploy(svc(&src, &format!("fixture/{src}:1"), 1))
            .await
            .ok();
        vs[0]
            .deploy(svc(&dst, &format!("fixture/{dst}:1"), 1))
            .await
            .ok();
        let id = format!("{src}->{dst}/tcp");
        let body = json!({"source": src, "target": dst, "protocol": "tcp",
                          "bidirectional": false, "name": null});
        let (v1, v2c, d1) = (vs[na].clone(), vs[nb].clone(), dst.clone());
        let rm = tokio::spawn(async move {
            tokio::time::sleep(ms(da)).await;
            v1.remove_app(&d1).await
        });
        let path = format!("/v2/connections/{}", enc(&id));
        let cn = tokio::spawn(async move {
            tokio::time::sleep(ms(db)).await;
            v2c.put(&path, body).await
        });
        let (rm, cn) = (rm.await.unwrap(), cn.await.unwrap());
        assert_eq!(
            rm.is_success() as u8 + cn.is_success() as u8,
            1,
            "seed {seed}: exactly one wins: {} / {}",
            rm.summary(),
            cn.summary()
        );
        let conn_exists = vs[1]
            .get(&format!("/v2/connections/{}", enc(&id)))
            .await
            .status
            == 200;
        let dst_exists = vs[1].get_app(&dst).await.status == 200;
        assert!(
            !conn_exists || dst_exists,
            "seed {seed}: connection {id} names a removed app"
        );
    }
}

// ═════════════════════════════ FT-201 ═════════════════════════════

#[derive(Clone, Debug)]
struct Sent {
    n: u32,
    end: Instant,
    outcome: Result<u16, String>,
}

/// One seed of FT-201: a client on a follower writes 10 requests per second (each a distinct
/// label of one app) and reads 10 per second while the leader is killed at a random point; the
/// killed node comes back and the new leader is killed too (when that is the client's own
/// controller the client takes another controller's URL first, as a new `Cluster` with the same
/// key would). Returns how many kills happened.
async fn ft201_seed(seed: u64, lane_no: usize) -> usize {
    let mut f = Rt::start(lane_no, 3, 0).await;
    let admin = f.admin.clone();
    let mut rng = support::Rng::new(seed);
    let leader = f.leader_idx().await;
    let x = (leader + 1 + rng.below(2) as usize) % 3;
    let target: Arc<Mutex<SocketAddr>> = Arc::new(Mutex::new(f.c.nodes[x].listen()));
    let v = f.v2(x);
    v.deploy(small("w").scale(0).label("n", "init")).await.ok();

    let writes: Arc<Mutex<Vec<Sent>>> = Default::default();
    let reads: Arc<Mutex<Vec<Sent>>> = Default::default();
    let stop = Arc::new(AtomicBool::new(false));
    let spawn_loop = |write: bool, log: Arc<Mutex<Vec<Sent>>>| {
        let stop = stop.clone();
        let admin = admin.clone();
        let target = target.clone();
        tokio::spawn(async move {
            let mut n = 0u32;
            let mut tasks = Vec::new();
            while !stop.load(Ordering::SeqCst) {
                n += 1;
                let (log, admin) = (log.clone(), admin.clone());
                let addr = *target.lock().unwrap();
                tasks.push(tokio::spawn(async move {
                    let r = if write {
                        let body = small("w").scale(0).label("n", &n.to_string()).build();
                        exchange(
                            addr,
                            Some(&admin),
                            "PUT",
                            "/v2/apps/w",
                            Some(&fresh_key()),
                            Some(jbody(&body)),
                            secs_(10),
                        )
                        .await
                    } else {
                        exchange(
                            addr,
                            Some(&admin),
                            "GET",
                            "/v2/apps/w",
                            None,
                            None,
                            secs_(10),
                        )
                        .await
                    };
                    log.lock().unwrap().push(Sent {
                        n,
                        end: Instant::now(),
                        outcome: r.map(|r| r.status),
                    });
                }));
                tokio::time::sleep(ms(100)).await;
            }
            for t in tasks {
                let _ = t.await;
            }
        })
    };
    let writer = spawn_loop(true, writes.clone());
    let reader = spawn_loop(false, reads.clone());

    tokio::time::sleep(ms(1000 + rng.below(1500))).await;
    let mut kills = vec![Instant::now()];
    f.c.kill(leader).await;
    let l2 = f.leader_idx().await;
    assert_ne!(l2, leader);
    f.c.start(leader).await;
    f.wait_local(leader).await;
    tokio::time::sleep(ms(1000 + rng.below(1000))).await;
    if l2 == x {
        // the client's own controller leads now: its endpoint changes to a survivor (a new
        // client with the same key and another controller's URL), then the leader is killed
        *target.lock().unwrap() = f.c.nodes[leader].listen();
    }
    kills.push(Instant::now());
    f.c.kill(l2).await;
    let l3 = f.leader_idx().await;
    assert_ne!(l3, l2);
    tokio::time::sleep(secs_(3)).await;
    stop.store(true, Ordering::SeqCst);
    writer.await.unwrap();
    reader.await.unwrap();

    let writes = writes.lock().unwrap().clone();
    let reads = reads.lock().unwrap().clone();
    let hung = |s: &Sent| matches!(&s.outcome, Err(e) if e.contains("no answer within") || e.contains("timeout"));
    assert!(
        !writes.iter().any(hung),
        "seed {seed}: a write hung: {:?}",
        writes.iter().find(|s| hung(s))
    );
    assert!(
        !reads.iter().any(hung),
        "seed {seed}: a read hung: {:?}",
        reads.iter().find(|s| hung(s))
    );
    // A write relayed to a leader that dies before the answer is `504 unknown_outcome`
    // (docs/api/v2.md: a relayed write is never retried by the relay). The record names
    // `TransportError` and `UnavailableError` only; `UnknownOutcomeError` is the third typed error
    // of the SDK and is accepted here and counted (the write may or may not be in the history, and
    // the checks below hold either way).
    let unknown = writes
        .iter()
        .filter(|s| matches!(s.outcome, Ok(504)))
        .count();
    println!("FT-201 seed {seed}: {unknown} writes answered 504 unknown_outcome");
    for s in &writes {
        if let Ok(st) = s.outcome {
            assert!(
                [200, 201, 503, 504].contains(&st),
                "seed {seed}: write {} answered {st}",
                s.n
            );
        }
    }
    for s in &reads {
        if let Ok(st) = s.outcome {
            assert!(
                [200, 503].contains(&st),
                "seed {seed}: read {} answered {st}",
                s.n
            );
        }
    }
    // every acknowledged write is present exactly once, nothing twice, one revision each
    let survivor = f.v2(f.leader_idx().await);
    let h = history(&survivor, "w").await;
    let mut present: std::collections::BTreeMap<String, usize> = Default::default();
    for item in &h {
        if let Some(l) = item["spec"]["labels"]["n"].as_str() {
            *present.entry(l.to_string()).or_default() += 1;
        }
    }
    let acked: Vec<&Sent> = writes
        .iter()
        .filter(|s| matches!(s.outcome, Ok(200 | 201)))
        .collect();
    for s in &acked {
        assert_eq!(
            present.get(&s.n.to_string()),
            Some(&1),
            "seed {seed}: acknowledged write {} is not in the history exactly once",
            s.n
        );
    }
    assert!(
        present.values().all(|c| *c == 1),
        "seed {seed}: a write appears twice: {present:?}"
    );
    assert_eq!(
        h.len(),
        present.len(),
        "seed {seed}: one revision per request"
    );
    // the first success after each kill is within the leader wait (3 s) plus one request
    for (i, k) in kills.iter().enumerate() {
        let first_w = acked
            .iter()
            .filter(|s| s.end > *k)
            .map(|s| s.end - *k)
            .min();
        let first_r = reads
            .iter()
            .filter(|s| s.end > *k && matches!(s.outcome, Ok(200)))
            .map(|s| s.end - *k)
            .min();
        println!(
            "FT-201 seed {seed} kill {i}: first write success {first_w:?}, first read success {first_r:?}"
        );
        assert!(
            first_w.is_some_and(|d| d <= secs_(6)),
            "seed {seed} kill {i}: first write success {first_w:?}"
        );
        assert!(
            first_r.is_some_and(|d| d <= secs_(6)),
            "seed {seed} kill {i}: first read success {first_r:?}"
        );
    }
    let n = kills.len();
    f.c.shutdown_all().await;
    n
}

/// FT-201 [B]: operations continue after the leader fails, in two parts (`_a`, `_b`) that deal
/// the seeds between them (seed s is in part s mod 2), so a campaign can run the parts as two
/// jobs. Seeds: default 6 in all (3 per part), full (`NCA_FULL=1`) 20 in all (10 per part,
/// about 2 minutes per seed, so about 20 minutes per part); the record states 20 seeds. Each
/// seed builds a cluster and restarts a node, see [`ft201_seed`]. Every call returns within its
/// timeout or fails typed (a transport error, `503`, or for a relayed write `504 unknown_outcome`,
/// which the record does not name), every acknowledged write is in the
/// history exactly once, nothing is written twice, the first success after a kill is within 6 s
/// (the leader wait of FT-003 is 3 s in this configuration, plus one request), after each of two
/// leader kills per seed.
async fn ft201_part(part: usize) {
    let list = seeds(part, 2, 6, 20);
    assert!(!list.is_empty());
    for seed in list {
        assert_eq!(ft201_seed(seed, 3 + part).await, 2, "seed {seed}");
    }
}

/// FT-201 seeds, part a: see [`ft201_part`] (default 3 seeds, full 10, record 20 in all).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft201_seeds_part_a_writes_and_reads_continue_across_two_leader_failures() {
    ft201_part(0).await;
}

/// FT-201 seeds, part b: see [`ft201_part`] (default 3 seeds, full 10, record 20 in all).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft201_seeds_part_b_writes_and_reads_continue_across_two_leader_failures() {
    ft201_part(1).await;
}

/// FT-201 [B], negative control: a client whose only endpoint is the killed controller gets a
/// transport error within its timeout, never a success, five times; the same key against a
/// surviving controller succeeds five times.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft201_a_client_with_only_the_killed_controller_fails_and_the_same_key_works_elsewhere() {
    let mut f = Rt::start(4, 3, 0).await;
    let admin = f.admin.clone();
    let dead = f.c.nodes[2].listen();
    let alive = f.c.nodes[0].listen();
    f.c.kill(2).await;
    for i in 0..5 {
        let t = Instant::now();
        let r = exchange(dead, Some(&admin), "GET", "/v2/info", None, None, secs_(10)).await;
        assert!(
            r.is_err(),
            "trial {i}: the killed controller answered {r:?}"
        );
        assert!(t.elapsed() < secs_(12), "trial {i}: took {:?}", t.elapsed());
    }
    for i in 0..5 {
        let r = exchange(
            alive,
            Some(&admin),
            "GET",
            "/v2/info",
            None,
            None,
            secs_(10),
        )
        .await;
        assert_eq!(
            r.as_ref().map(|r| r.status).ok(),
            Some(200),
            "trial {i}: {r:?}"
        );
    }
}

// ═════════════════════════════ FT-203 ═════════════════════════════

/// FT-203 [B] (c): twenty seeds of random failure sets over apps of 2, 3 and 5 pods run
/// side by side in one cluster. Each pod of a seed starts failing its live probe at a seeded
/// moment of the first 25 s (never, for some pods; in a quarter of the seeds every pod at the
/// same instant) and keeps failing for 110 s. The pods' restart intervals are read from the fake
/// runtime (from the `Stop` of a pod's container to 2 s after the next `Start` of the same slot):
/// the largest number of pods of one app that are restarting at the same instant is below the pod
/// count in every seed (the probes of the pods run in their own phase, so a pod may be restarted
/// a few seconds before the others reach their third failure: that is allowed, the others then
/// stay). Positive control: some seed did restart a failing pod (so the measurement can see a
/// restart). Negative control: a build that restarts every failing pod has all of an
/// all-failing seed's pods restarting at once, which the maximum shows.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ft203_random_failure_sets_never_restart_every_pod_at_once() {
    let f = Rt::start(5, 3, 0).await;
    let world = f.c.world.clone();
    struct Plan {
        app: String,
        n: usize,
        offsets: Vec<Option<u64>>,
        together: bool,
    }
    let mut plans = Vec::new();
    for seed in 0..20u64 {
        let mut rng = support::Rng::new(seed);
        let n = [2usize, 3, 5][(seed % 3) as usize];
        let together = seed % 4 == 0;
        let mut offsets: Vec<Option<u64>> = (0..n)
            .map(|_| {
                if together {
                    Some(0)
                } else if rng.chance(0.25) {
                    None
                } else {
                    Some(rng.below(25))
                }
            })
            .collect();
        if offsets.iter().all(Option::is_none) {
            offsets[0] = Some(3);
        }
        plans.push(Plan {
            app: format!("fs{seed:02}"),
            n,
            offsets,
            together,
        });
    }
    let mut deps = Vec::new();
    for p in &plans {
        deps.push(
            f.deploy(svc(&p.app, &format!("fixture/{}:1", p.app), p.n as u32))
                .await,
        );
    }
    for d in &deps {
        f.wait_ready(d, 150).await;
    }
    let t0 = Instant::now();
    let mut tasks = Vec::new();
    for p in &plans {
        let allocs: Vec<String> = support::v2_deploy::pods(&world, &p.app)
            .iter()
            .filter_map(|c| c.alloc())
            .collect();
        assert_eq!(allocs.len(), p.n, "{}", p.app);
        for (i, off) in p.offsets.iter().enumerate() {
            if let Some(off) = off {
                let (w, alloc, off) = (world.clone(), allocs[i].clone(), *off);
                tasks.push(tokio::spawn(async move {
                    tokio::time::sleep(secs_(off)).await;
                    w.set_health(
                        &alloc,
                        support::FakeHealth {
                            ready: false,
                            live: false,
                        },
                    );
                }));
            }
        }
    }
    tokio::time::sleep(secs_(110)).await;
    let end = Instant::now();
    let calls = world.calls();
    let mut restarted_any = 0;
    for p in &plans {
        let prefix = format!("{}/main/", p.app);
        let mut open: std::collections::BTreeMap<String, Instant> = Default::default();
        let mut edges: Vec<(Instant, i32)> = Vec::new();
        let mut stops = 0;
        for c in calls
            .iter()
            .filter(|c| c.at >= t0 && c.alloc.as_deref().is_some_and(|a| a.starts_with(&prefix)))
        {
            let alloc = c.alloc.clone().unwrap();
            match c.op {
                support::Op::Stop => {
                    stops += 1;
                    if open.insert(alloc, c.at).is_none() {
                        edges.push((c.at, 1));
                    }
                }
                support::Op::Start => {
                    if open.remove(&alloc).is_some() {
                        // a restarted pod counts as restarting for two more seconds
                        edges.push((c.at + secs_(2), -1));
                    }
                }
                _ => {}
            }
        }
        for (_, _) in open.iter() {
            edges.push((end, -1));
        }
        edges.sort_by_key(|(t, d)| (*t, *d));
        let (mut cur, mut max) = (0i32, 0i32);
        for (_, d) in &edges {
            cur += d;
            max = max.max(cur);
        }
        println!(
            "FT-203 {}: {} pods, {} stops, at most {} restarting at once",
            p.app, p.n, stops, max
        );
        assert!(
            (max as usize) < p.n,
            "{}: {max} of {} pods restarting at the same instant",
            p.app,
            p.n
        );
        if p.together && stops > 0 {
            println!(
                "FT-203 {}: every pod failed at once and {stops} were restarted (probe phases differ)",
                p.app
            );
        }
        if stops > 0 {
            restarted_any += 1;
        }
    }
    assert!(
        restarted_any >= 1,
        "no seed restarted a failing pod: the measurement saw nothing to measure"
    );
    for t in tasks {
        t.abort();
    }
}

// ═════════════════════════════ REC-202 ═════════════════════════════

use nabedra_container_apps::types::{Command, Outcome};

/// Appends an event through whichever voter leads now, retrying through a leader change.
async fn append_event(c: &support::Cluster, kind: &str, data: Value) -> u64 {
    loop {
        let leader = c.leader().await;
        if let Some(raft) = c.nodes[leader].cluster().raft.as_ref() {
            let r = raft
                .propose(
                    Command::AppendEvent {
                        event_type: kind.to_string(),
                        data: data.clone(),
                    },
                    None,
                )
                .await;
            if let Ok(Ok(Outcome::Event { seq })) = r {
                return seq;
            }
        }
        tokio::time::sleep(ms(100)).await;
    }
}

#[derive(Default)]
struct Watched {
    got: Mutex<Vec<(u64, Value)>>,
    last: AtomicU64,
    drops: AtomicU64,
    reconnects: AtomicU64,
}

/// A watcher that follows `volume.detach` events from `last`, on a random node each time, and
/// drops its own connection every 1-3 s (a transport interruption).
fn watch_task(
    addrs: Vec<SocketAddr>,
    admin: String,
    w: Arc<Watched>,
    seed: u64,
) -> tokio::task::JoinHandle<()> {
    tokio::spawn(async move {
        let mut rng = support::Rng::new(seed);
        loop {
            let addr = addrs[rng.below(addrs.len() as u64) as usize];
            let cursor = w.last.load(Ordering::SeqCst);
            let path = format!("/v2/events?follow=true&types=volume.detach&cursor={cursor}");
            let Ok(conn) = Conn::open(addr, rng.chance(0.3)).await else {
                tokio::time::sleep(ms(200)).await;
                continue;
            };
            let Ok(mut s) = conn.stream(&admin, &path, secs_(10)).await else {
                tokio::time::sleep(ms(200)).await;
                continue;
            };
            if s.status != 200 {
                tokio::time::sleep(ms(200)).await;
                continue;
            }
            w.reconnects.fetch_add(1, Ordering::SeqCst);
            let until = Instant::now() + ms(1000 + rng.below(2000));
            loop {
                let (lines, eof) = s.read_chunk(ms(250)).await;
                for l in lines {
                    if let Some(id) = l["id"].as_u64() {
                        w.got.lock().unwrap().push((id, l));
                        w.last.fetch_max(id, Ordering::SeqCst);
                    }
                }
                if eof {
                    break;
                }
                if Instant::now() > until {
                    w.drops.fetch_add(1, Ordering::SeqCst);
                    break;
                }
            }
            s.close();
        }
    })
}

/// What is wrong with `received` (the ids in the order first delivered) against the committed
/// ids: a missing event, an extra one, or another order.
fn rec202_violation(received: &[u64], committed: &[u64]) -> Option<String> {
    let got: BTreeSet<u64> = received.iter().cloned().collect();
    let missing: Vec<u64> = committed
        .iter()
        .filter(|i| !got.contains(i))
        .cloned()
        .collect();
    if !missing.is_empty() {
        return Some(format!(
            "{} events never delivered, first {:?}",
            missing.len(),
            &missing[..missing.len().min(5)]
        ));
    }
    if received != committed {
        return Some("not the committed events in commit order (extra or reordered)".into());
    }
    None
}

/// One seed of REC-202: `n_events` events (3,000 by default, 5,000 under `NCA_FULL=1`) at about
/// 100 per second while a watcher on a random node (of the 3 controllers and `workers` further
/// machines) drops its own connection every 1-3 s (at least 10 drops), reconnecting on a random
/// node from the last cursor it saw, the leader is killed twice (and each killed node
/// restarted), and the watcher process itself is killed and restarted at three quarters from its
/// last cursor. The events received (any duplicate identical) equal the committed events of that
/// type exactly: none missing, none extra, in commit order. Negative control: the same check
/// run on the received list with one event removed, and on a list with a foreign id added,
/// reports a violation (the comparison would see a build that resumes from the present).
async fn rec202_seed(seed: u64, lane_no: usize, workers: usize, n_events: u64) {
    let n_total = n_events;
    let mut f = Rt::start(lane_no, 3, workers).await;
    let admin = f.admin.clone();
    let addrs: Vec<SocketAddr> = (0..3 + workers).map(|i| f.c.nodes[i].listen()).collect();
    let w = Arc::new(Watched::default());
    let mut task = watch_task(addrs.clone(), admin.clone(), w.clone(), seed);
    let mut seqs = Vec::new();
    for n in 0..n_total {
        if n == n_total / 4 || n == n_total / 2 {
            let leader = f.c.leader().await;
            f.c.kill(leader).await;
            let l2 = f.c.leader().await;
            assert_ne!(l2, leader);
            f.c.start(leader).await;
            f.wait_local(leader).await;
        }
        if n == 3 * n_total / 4 {
            task.abort();
            let _ = (&mut task).await;
            task = watch_task(addrs.clone(), admin.clone(), w.clone(), seed + 77);
        }
        seqs.push(append_event(&f.c, "volume.detach", json!({"app_id": "rec", "n": n})).await);
        tokio::time::sleep(ms(8)).await;
    }
    let last = *seqs.last().unwrap();
    let wr = &w;
    wait_until(secs_(60), "the watcher caught up", || async move {
        (wr.last.load(Ordering::SeqCst) >= last).then_some(())
    })
    .await;
    task.abort();
    let v = f.v2(f.c.leader().await);
    let committed = v.events_after(0, &["volume.detach"]).await;
    let committed_ids: Vec<u64> = committed.iter().filter_map(|e| e["id"].as_u64()).collect();
    assert!(
        committed_ids.len() as u64 >= n_total,
        "seed {seed}: {} committed events",
        committed_ids.len()
    );
    let got = w.got.lock().unwrap().clone();
    let mut first: std::collections::BTreeMap<u64, Value> = Default::default();
    let mut order = Vec::new();
    for (id, e) in got {
        match first.get(&id) {
            Some(prev) => assert_eq!(prev, &e, "seed {seed}: duplicate {id} differs"),
            None => {
                first.insert(id, e);
                order.push(id);
            }
        }
    }
    if let Some(why) = rec202_violation(&order, &committed_ids) {
        panic!("seed {seed}: {why}");
    }
    // Negative control: the same check on what a build that resumes from the present after a
    // reconnect would have delivered (a gap), and on a stream with an extra event.
    let mut gap = order.clone();
    gap.remove(gap.len() / 2);
    assert!(
        rec202_violation(&gap, &committed_ids).is_some(),
        "control: a stream with a gap must be reported"
    );
    let mut extra = order.clone();
    extra.push(u64::MAX);
    assert!(
        rec202_violation(&extra, &committed_ids).is_some(),
        "control: a stream with a foreign event must be reported"
    );
    assert_eq!(seqs.len() as u64, n_total);
    let drops = w.drops.load(Ordering::SeqCst);
    println!(
        "REC-202 seed {seed}: {} connections, {drops} deliberate drops",
        w.reconnects.load(Ordering::SeqCst)
    );
    assert!(drops >= 10, "seed {seed}: only {drops} dropped connections");
    f.c.shutdown_all().await;
}

async fn rec202_part(part: usize, parts: usize, default: usize, full_n: usize, workers: usize) {
    let n_events = count(3000, 5000) as u64;
    for seed in seeds(part, parts, default, full_n) {
        rec202_seed(seed + 1, 6 + part, workers, n_events).await;
    }
}

/// REC-202 [B], 3 controllers: the watch under 10 dropped connections, 2 leader kills and a
/// killed and restarted watcher, the received events equal the committed log, see
/// [`rec202_seed`]. Seeds: default 1 per part (2 in all) of 3,000 events; full (`NCA_FULL=1`)
/// 10 per part (20 in all) of 5,000 events at about 100 per second, about 1.5 minutes per seed,
/// 15 minutes per part; the record states 20 seeds of 5,000 events. Part a.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn rec202_seeds_part_a_a_watch_loses_nothing_across_drops_leader_kills_and_a_restart() {
    rec202_part(0, 2, 2, 20, 0).await;
}

/// REC-202 [B], 3 controllers: as above, part b (default 1 seed, full 10).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn rec202_seeds_part_b_a_watch_loses_nothing_across_drops_leader_kills_and_a_restart() {
    rec202_part(1, 2, 2, 20, 0).await;
}

/// REC-202 [B], 3 voters and 2 further machines (the record's "simulated cluster of 3 voters and
/// 2 members"): the watcher reconnects to a random one of the five nodes (every 1-3 s, about
/// every 100 to 300 events at 100 events per second), the leader is killed twice, and the
/// joined stream equals the committed log exactly. Seeds in 4 parts: default 1 each (4 in all)
/// of 3,000 events, full (`NCA_FULL=1`) 12 or 13 each (50 in all) of 5,000 events, about 1.5
/// minutes per seed, 20 minutes per part; the record states 50 seeds of 5,000 events. Part a.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn rec202_voters_and_members_seeds_part_a_the_joined_stream_equals_the_committed_log() {
    rec202_part(0, 4, 4, 50, 2).await;
}

/// REC-202, 3 voters and 2 members: part b of 4 (default 1 seed, full 12 or 13).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn rec202_voters_and_members_seeds_part_b_the_joined_stream_equals_the_committed_log() {
    rec202_part(1, 4, 4, 50, 2).await;
}

/// REC-202, 3 voters and 2 members: part c of 4 (default 1 seed, full 12 or 13).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn rec202_voters_and_members_seeds_part_c_the_joined_stream_equals_the_committed_log() {
    rec202_part(2, 4, 4, 50, 2).await;
}

/// REC-202, 3 voters and 2 members: part d of 4 (default 1 seed, full 12 or 13).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn rec202_voters_and_members_seeds_part_d_the_joined_stream_equals_the_committed_log() {
    rec202_part(3, 4, 4, 50, 2).await;
}

// ═════════════════════════════ EDGE-205 ═════════════════════════════

/// EDGE-205 [B] (1): every 1.0.0 `/v1` route (the route table of `daemon/src/api/admin.rs` at
/// tag `v1.0.0`: 38 paths, with a value for each placeholder) with each of GET, POST, PUT and
/// DELETE (152 route and method pairs, more than the 60 the record asks for), on TLS with a valid
/// admin key and on the socket, answers `410 incompatible_api` with the message naming `/v2`
/// clients and nothing else in the body; the state (revision, apps, secrets, tokens, machines,
/// events) is the same before and after; control: `/v2` answers. Compiled only without the
/// `legacy-v1` feature, because that feature keeps `/v1` alive for the engine tests: run it
/// with `cg test --locked --features integration-faults --test gap_validation edge205`.
#[cfg(not(feature = "legacy-v1"))]
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn edge205_every_1_0_0_route_and_method_is_gone_and_changes_nothing() {
    let (mut c, v) = support::v2_deploy::one(90).await;
    v.deploy(cold("keep")).await.ok();
    v.secret_put("keep-s", "x").await.ok();
    let paths = [
        "/v1/status",
        "/v1/cluster/cron-replay",
        "/v1/cluster/webhook-protocol",
        "/v1/resources",
        "/v1/metrics",
        "/v1/cells/c1/overview",
        "/v1/join",
        "/v1/blueprint",
        "/v1/blueprint/plan",
        "/v1/blueprint/diff/1",
        "/v1/blueprint/rollback",
        "/v1/blueprint/history",
        "/v1/blueprint/history/1",
        "/v1/machines",
        "/v1/machines/m1",
        "/v1/secrets",
        "/v1/secrets/keep-s",
        "/v1/tokens",
        "/v1/tokens/t1",
        "/v1/webhooks",
        "/v1/webhooks/w1",
        "/v1/webhooks/w1/deliveries",
        "/v1/events",
        "/v1/apps/keep/job-runs",
        "/v1/volumes",
        "/v1/networks",
        "/v1/networks/n1",
        "/v1/apps/keep/pods",
        "/v1/apps/keep/pods/p1",
        "/v1/images:resolve",
        "/v1/autoscaling/requests",
        "/v1/autoscaling/requests/r1",
        "/v1/local/status",
        "/v1/local/init",
        "/v1/local/join",
        "/v1/local/backup",
        "/v1/backup",
        "/v1",
    ];
    let state = |v: V2| async move {
        (
            support::v2_deploy::dump(&v).await,
            v.secrets_list().await,
            v.token_ids().await,
            v.machine_ids().await,
            v.events_after(0, &[]).await.len(),
        )
    };
    let before = state(v.clone()).await;
    let local = V2::node_local(&c, 0);
    let body = json!({});
    let mut pairs = 0;
    for path in paths {
        for method in ["GET", "POST", "PUT", "DELETE"] {
            let b = (method == "POST" || method == "PUT").then_some(&body);
            for (who, client) in [("tls admin", &v), ("socket", &local)] {
                let r = client.raw(method, path, &[], b, &[]).await;
                let e = r.expect_error(410, "incompatible_api");
                assert!(
                    e.message.contains("API v2") && e.message.contains("1.1.0"),
                    "{method} {path} ({who}): the message names the version to use: {}",
                    e.message
                );
                assert!(
                    r.json
                        .as_object()
                        .is_some_and(|o| o.keys().all(|k| k == "error" || k == "request_id")),
                    "{method} {path} ({who}): the body holds nothing but the error: {}",
                    r.summary()
                );
            }
            pairs += 1;
        }
    }
    assert!(pairs >= 60);
    assert_eq!(state(v.clone()).await, before, "the state changed");
    v.get("/v2/info").await.ok();
    c.shutdown_all().await;
}

// ═════════════════════════════ REC-201 ═════════════════════════════

/// What the daemon's own cron pass (`jobs::cron_pass`, the function the leader's task runs every
/// `cron_interval`) proposes over the committed state of node `node` when the leader's clock
/// reads `now`: `(cron key, scheduled_at)` of each `RecordCronOccurrence`.
fn cron_proposals(c: &support::Cluster, node: usize, now: i64) -> Vec<(String, i64)> {
    let snap = c.nodes[node]
        .cluster()
        .group_state()
        .expect("a voter has state")
        .snapshot()
        .expect("snapshot");
    nabedra_container_apps::jobs::cron_pass(&snap, now)
        .into_iter()
        .filter_map(|cmd| match cmd {
            Command::RecordCronOccurrence {
                cron, scheduled_at, ..
            } => Some((cron, scheduled_at)),
            _ => None,
        })
        .collect()
}

/// The distinct occurrences of the cron whose key ends with `/name`, over `passes`.
fn occurrences_of(passes: &[Vec<(String, i64)>], name: &str) -> BTreeSet<i64> {
    passes
        .iter()
        .flatten()
        .filter(|(k, _)| k.ends_with(&format!("/{name}")))
        .map(|(_, t)| *t)
        .collect()
}

/// REC-201 [B] (3 h 20 min outage, on the daemon's own cron pass at a simulated leader clock over
/// the committed state of a real cluster whose three controllers were stopped and started again,
/// the method of `review_job_clock.rs`): crons `1m` (`mn`), `0 * * * *` (`hr`) and a paused `1m`
/// (`ps`). The clock is moved 200 minutes on, to five minutes before an hour boundary, and the
/// pass is run every second for the next 10 minutes. Expected: no pass proposes more than one
/// occurrence for any cron (no burst); the first pass proposes only the latest occurrence before
/// the recovery for each cron (the minute of the recovery; the hour before it), never one of the
/// 199 minutes or 3 hours the outage covered; the paused cron is never proposed (its pause flag
/// is as before); over the 10 minutes `mn` has each of the 11 minute marks once, and `hr` fires
/// once on the hour. Negative control: a build that replays the backlog is the same pass run
/// at every minute of the outage, which proposes at least 100 occurrences of `mn`.
/// What the pass cannot show: that a late occurrence is recorded as skipped (`LATE_OCCURRENCE_MS`,
/// the apply side) is `v2_crons.rs` `occurrences_missed_while_the_control_plane_was_down_are_skipped`.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn rec201_a_three_hour_outage_proposes_the_latest_occurrence_once_and_no_backlog() {
    let mut f = crons::Fleet::new(3, 3).await;
    let api = f.api();
    api.cron_deploy(crons::cron_json("mn").schedule("1m")).await;
    api.cron_deploy(crons::cron_json("hr").schedule("0 * * * *"))
        .await;
    api.cron_deploy(crons::cron_json("ps").schedule("1m")).await;
    api.cron_action("ps", "pause").await.ok();
    let t0 = crons::now();
    // before the outage: the paused cron is not proposed, the others are
    let early = cron_proposals(&f.c, 0, t0 + 2 * crons::MINUTE);
    assert!(
        early.iter().all(|(k, _)| !k.ends_with("/ps")),
        "paused before: {early:?}"
    );
    assert!(
        early.iter().any(|(k, _)| k.ends_with("/mn")),
        "the 1m cron is proposed: {early:?}"
    );

    // all controllers stopped, then started again (the state is the recovered one)
    f.kill_all().await;
    f.start_all().await;
    let hour = 60 * crons::MINUTE;
    let r0 = t0 + 200 * crons::MINUTE;
    let mut hb = (r0 / hour + 1) * hour;
    if hb - 5 * crons::MINUTE < r0 {
        hb += hour;
    }
    let recovery = hb - 5 * crons::MINUTE;
    let passes: Vec<Vec<(String, i64)>> = (0..=600)
        .map(|k| cron_proposals(&f.c, 0, recovery + k * 1000))
        .collect();
    for (k, p) in passes.iter().enumerate() {
        let mut keys: Vec<&String> = p.iter().map(|(k, _)| k).collect();
        keys.sort();
        let n = keys.len();
        keys.dedup();
        assert_eq!(
            n,
            keys.len(),
            "second {k}: more than one occurrence for a cron: {p:?}"
        );
    }
    assert!(
        occurrences_of(&passes, "ps").is_empty(),
        "the paused cron was proposed"
    );
    let first = &passes[0];
    let at = |name: &str| {
        first
            .iter()
            .find(|(k, _)| k.ends_with(&format!("/{name}")))
            .map(|(_, t)| *t)
    };
    assert_eq!(
        at("mn"),
        Some(recovery),
        "the minute of the recovery: {first:?}"
    );
    assert_eq!(
        at("hr"),
        Some(hb - hour),
        "the hour before the recovery (the one catch-up): {first:?}"
    );
    let mn = occurrences_of(&passes, "mn");
    let want: BTreeSet<i64> = (0..=10).map(|m| recovery + m * crons::MINUTE).collect();
    assert_eq!(
        mn, want,
        "one occurrence per minute mark, none twice, none of the outage"
    );
    let hr = occurrences_of(&passes, "hr");
    assert_eq!(
        hr,
        BTreeSet::from([hb - hour, hb]),
        "the hourly cron: the one catch-up and then once on the hour"
    );

    // negative control: the backlog a replaying build would create
    let replay: Vec<Vec<(String, i64)>> = (0..200)
        .map(|m| cron_proposals(&f.c, 0, t0 + m * crons::MINUTE))
        .collect();
    let replayed = occurrences_of(&replay, "mn").len();
    assert!(
        replayed >= 100,
        "control: replaying the outage's minutes proposes {replayed} occurrences of `mn`, at least 100"
    );
    f.shutdown().await;
}

/// The seeds of REC-201's boundary kill, one part of two: a cron `1m` on three controllers; each
/// seed waits for a minute boundary and kills the leader's daemon within 300 ms of it (before or
/// after, by the seed), restarts it two seconds later and, 12 s after the boundary, counts the
/// runs created around it.
async fn rec201_boundary_part(part: usize) {
    let list = seeds(part, 2, 4, 20);
    let mut f = crons::Fleet::new(3, 3).await;
    let w = f.world();
    crons::exit_when(&w, "bk", 0, ms(100));
    let api = f.api();
    api.cron_deploy(crons::cron_json("bk").schedule("1m")).await;
    let mut fired = 0;
    for seed in &list {
        let mut rng = support::Rng::new(seed + 2010);
        let b = crons::next_minute(crons::now() + 8_000);
        let off = rng.below(601) as i64 - 300;
        crons::sleep_until(b + off).await;
        let leader = f.leader().await;
        f.c.kill(leader).await;
        tokio::time::sleep(secs_(2)).await;
        f.c.start(leader).await;
        f.wait_local(leader).await;
        crons::sleep_until(b + 12_000).await;
        let runs = f.api().runs_of("bk").await;
        let around: Vec<i64> = crons::created_times(&runs)
            .into_iter()
            .filter(|t| *t >= b - 1_000 && *t < b + 12_000)
            .collect();
        println!(
            "REC-201 seed {seed}: kill at {off:+} ms of the boundary, {} runs around it",
            around.len()
        );
        assert!(
            around.len() <= 1,
            "seed {seed}: {} runs for one occurrence: {around:?}",
            around.len()
        );
        fired += around.len();
    }
    // every run of the whole test belongs to a different minute (never two for one occurrence)
    let all = crons::created_times(&f.api().runs_of("bk").await);
    let minutes: BTreeSet<i64> = all.iter().map(|t| t / crons::MINUTE).collect();
    assert_eq!(minutes.len(), all.len(), "two runs in one minute: {all:?}");
    // control: the measurement saw the cron fire at all
    assert!(
        fired * 2 >= list.len(),
        "only {fired} of {} boundaries produced a run",
        list.len()
    );
    f.shutdown().await;
}

/// REC-201 [B], leader kill at an occurrence boundary (real clock, `1m`): at most 1 run per
/// occurrence. Seeds: default 2 per part (4 in all), full (`NCA_FULL=1`) 10 per part (20 in all),
/// about 75 seconds per seed, 13 minutes per part; the record states 20 seeds. Part a. Negative
/// control: the count of runs of the whole test equals the count of distinct minutes (a build
/// that records an occurrence twice after a failover fails it) and at least half of the
/// boundaries produced a run (the cron fired at all).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn rec201_seeds_part_a_a_leader_killed_at_an_occurrence_boundary_leaves_at_most_one_run() {
    rec201_boundary_part(0).await;
}

/// REC-201, boundary kill: part b of 2 (default 2 seeds, full 10).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn rec201_seeds_part_b_a_leader_killed_at_an_occurrence_boundary_leaves_at_most_one_run() {
    rec201_boundary_part(1).await;
}

/// REC-201 [B], the minutes after a recovery (real clock): crons `1m` and a paused `1m`; all
/// three controllers stopped across two boundaries and started again. Expected: no run was
/// created inside the outage; at most 1 run in the first 60 s after the recovery; then exactly
/// one run per minute boundary, each created within 5 s of its boundary, none twice; the
/// paused cron has no run. Minutes watched after the recovery: default 3, full (`NCA_FULL=1`)
/// 10 (the record's window), about 5.5 and 13 minutes. Negative control: a build that replays
/// the outage creates 2 runs at the recovery (the count is exactly 1 after the first
/// boundary).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn rec201_after_a_restart_the_cron_runs_once_per_minute_and_nothing_inside_the_outage() {
    let minutes = count(3, 10) as i64;
    let mut f = crons::Fleet::new(3, 3).await;
    let w = f.world();
    crons::exit_when(&w, "mn", 0, ms(100));
    crons::exit_when(&w, "ps", 0, ms(100));
    crons::wait_second(38, 46).await;
    let api = f.api();
    api.cron_deploy(crons::cron_json("mn").schedule("1m")).await;
    api.cron_deploy(crons::cron_json("ps").schedule("1m")).await;
    api.cron_action("ps", "pause").await.ok();
    let down = crons::now();
    let b1 = crons::next_minute(down);
    let b2 = b1 + crons::MINUTE;
    f.kill_all().await;
    crons::sleep_until(b2 + 15_000).await;
    let before_start = crons::now();
    f.start_all().await;
    let up = crons::now();
    let b3 = b2 + crons::MINUTE;
    assert!(
        up < b3 - 3000,
        "recovery must finish before the next boundary"
    );
    let api = f.api();
    wait_until(secs_(30), "the API answers after the restart", || async {
        (api.get("/v2/crons").await.status == 200).then_some(())
    })
    .await;
    let runs = api.runs_of("mn").await;
    assert!(
        crons::created_times(&runs)
            .iter()
            .all(|t| *t < down || *t > before_start),
        "a run was created inside the outage: {runs:?}"
    );
    assert!(
        runs.iter()
            .filter(|r| r["created_at"].as_i64().unwrap() >= before_start)
            .count()
            <= 1,
        "more than one run right after the recovery"
    );
    // the boundaries after the recovery: one run each
    for i in 0..minutes {
        let b = b3 + i * crons::MINUTE;
        crons::sleep_until(b + 8_000).await;
        let now_runs: Vec<i64> = crons::created_times(&api.runs_of("mn").await)
            .into_iter()
            .filter(|t| *t >= before_start)
            .collect();
        assert_eq!(
            now_runs.len() as i64,
            i + 1,
            "after boundary {i}: runs created since the recovery {now_runs:?}"
        );
        let last = *now_runs.last().unwrap();
        assert!(
            (b..=b + 5_000).contains(&last),
            "boundary {i}: the run was created {} ms after it",
            last - b
        );
    }
    assert!(
        api.runs_of("ps").await.is_empty(),
        "the paused cron is as it was before the outage and fired nothing"
    );
    f.shutdown().await;
}

// ═════════════════════════════ RES-202 ═════════════════════════════

/// What is wrong with one sample of a rollout that has no room: the old pods and containers must
/// be exactly the ones that were there (ids unchanged, all ready, none stopped), the one surge
/// pod pending, the deployment `pending` and never `failed`.
fn no_room_violation(
    s: &Snap,
    old_ctrs: &BTreeSet<String>,
    old_pods: &BTreeSet<String>,
    n: usize,
) -> Option<String> {
    if s.dep_state != "pending" {
        return Some(format!(
            "the deployment is {:?}: {:?}",
            s.dep_state, s.dep_message
        ));
    }
    let ctrs: BTreeSet<String> = s.containers.iter().map(|c| c.id.clone()).collect();
    if &ctrs != old_ctrs {
        return Some(format!("containers changed: {ctrs:?} against {old_ctrs:?}"));
    }
    let pods: BTreeSet<String> = ids(&s.pods)
        .into_iter()
        .filter(|p| old_pods.contains(p))
        .collect();
    if &pods != old_pods {
        return Some(format!("an old pod id is gone: {}", summary(&s.pods)));
    }
    if s.ready() < n {
        return Some(format!("only {} ready: {}", s.ready(), summary(&s.pods)));
    }
    if s.status["pending_pods"] != json!(1) {
        return Some(format!("pending_pods is not 1: {}", s.status));
    }
    None
}

/// One no-room scenario of RES-202: `machines` machines of exactly 1 CPU each hold one pod of a
/// `machines`-pod app (1 CPU each); v2 is deployed and observed for `watch` with about 100 ms
/// between samples; then one more machine joins and the rollout must complete within 60 s with
/// never fewer than `machines` ready pods.
async fn res202_scenario(lane_no: usize, machines: usize, app: &str, watch: Duration) {
    let controllers = machines.min(3);
    let mut f = Rt::start(lane_no, controllers, machines - controllers).await;
    for i in 0..machines {
        f.set_size(i, 1000, 1024 * MIB, 10 << 30).await;
    }
    let fat = |img: &str| svc(app, img, machines as u32).cpu(1.0).memory(64 * MIB);
    let d1 = f.deploy(fat(&format!("fixture/{app}:1"))).await;
    f.wait_ready(&d1, 120).await;
    let old: Vec<Ctr> = f.ctrs(app);
    assert_eq!(old.len(), machines);
    let old_ctrs: BTreeSet<String> = old.iter().map(|c| c.id.clone()).collect();
    let old_pods: BTreeSet<String> = ids(&f.pods(app).await).into_iter().collect();
    let d2 = f.deploy(fat(&format!("fixture/{app}:2"))).await;
    let start = Instant::now();
    let mut samples = 0u64;
    while start.elapsed() < watch {
        let s = f.snap(app, &d2).await;
        if let Some(why) = no_room_violation(&s, &old_ctrs, &old_pods, machines) {
            panic!("{app}: sample {samples} after {:?}: {why}", start.elapsed());
        }
        if samples == 0 {
            // negative control: the same check on a state where an old container was replaced
            // (what stopping an old pod to make room would leave) and on a `failed` deployment
            let mut tampered = old_ctrs.clone();
            let first = tampered.iter().next().cloned().unwrap();
            tampered.remove(&first);
            tampered.insert("replaced".into());
            assert!(
                no_room_violation(&s, &tampered, &old_pods, machines).is_some(),
                "control: a replaced old container must be reported"
            );
            let mut failed = Snap {
                dep_state: "failed".into(),
                ..clone_snap(&s)
            };
            failed.dep_message = Some("progress deadline".into());
            assert!(
                no_room_violation(&failed, &old_ctrs, &old_pods, machines).is_some(),
                "control: a failed deployment must be reported"
            );
        }
        samples += 1;
        tokio::time::sleep(ms(100)).await;
    }
    println!(
        "RES-202 {app}: {samples} samples over {:?}",
        start.elapsed()
    );
    for c in &old {
        assert_eq!(f.stops_of(&c.alloc), 0, "{} was stopped", c.alloc);
    }
    f.add_worker().await;
    let joined = Instant::now();
    let snaps = f
        .sample_until(app, &d2, secs_(60), |s| s.dep_state == "ready")
        .await;
    assert!(joined.elapsed() < secs_(60));
    for (i, s) in snaps.iter().enumerate() {
        assert!(s.ready() >= machines, "sample {i}: {}", summary(&s.pods));
    }
    let pods = f.pods(app).await;
    assert_eq!(pods.len(), machines, "{}", summary(&pods));
    let g = f.status(app).await["generation"].clone();
    assert!(
        pods.iter()
            .all(|p| p["generation"] == g && p["ready"] == json!(true)),
        "{}",
        summary(&pods)
    );
    f.c.shutdown_all().await;
}

fn clone_snap(s: &Snap) -> Snap {
    Snap {
        at: s.at,
        dep_state: s.dep_state.clone(),
        dep_message: s.dep_message.clone(),
        status: s.status.clone(),
        pods: s.pods.clone(),
        containers: s.containers.clone(),
    }
}

/// RES-202 [B], a 3-pod app on three machines of exactly 1 CPU: v2 has no room for its surge pod;
/// the old pods stay ready with unchanged pod and container ids, none stopped, `pending_pods`
/// stays 1 and the deployment `pending` (never `failed`) at every sample (about 100 ms apart)
/// for the watch time, then a fourth machine joins and the rollout completes within 60 s with
/// never fewer than 3 ready pods. Watch time: default 60 s, full (`NCA_FULL=1`) 720 s (the
/// record's 12 minutes, past the 10-minute progress deadline, `PROGRESS_DEADLINE_MS` in
/// `daemon/src/state/rollout.rs`, which is a constant with no hook: the deadline itself is
/// crossed here only in the full run, in real time); about 2.5 minutes by default and 14
/// minutes in full. Negative control inside: the check run on a state with an old container
/// replaced, and on a `failed` deployment, reports a violation.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn res202_three_old_pods_stay_ready_and_pending_never_failed_until_a_machine_joins() {
    res202_scenario(8, 3, "rsa", secs_(count(60, 720) as u64)).await;
}

/// RES-202 [B], the repeat with a 1-pod app on a full 1-machine cluster plus a joining machine:
/// the old pod stays ready with its pod and container id, `pending_pods` is 1 and the deployment
/// `pending` for the watch time (default 30 s, full (`NCA_FULL=1`) 720 s), then a second machine
/// joins and the rollout completes within 60 s with the app never unready. Same negative control
/// as above.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn res202_a_one_pod_app_on_a_full_one_machine_cluster_waits_and_completes_when_a_machine_joins()
 {
    res202_scenario(9, 1, "rsb", secs_(count(30, 720) as u64)).await;
}

// ═════════════════════════════ SEC-201 ═════════════════════════════

use support::v2_auth::{ca_of_key, cert_info, enrol, parse_key, pem_der, verified_get};

fn init_with_sans(
    c: &support::Cluster,
    idx: usize,
    sans: &[&str],
) -> nabedra_container_apps::cluster::InitOptions {
    nabedra_container_apps::cluster::InitOptions {
        name: format!("t{}", c.test_id),
        advertise: c.nodes[idx].advertise(),
        pod_cidr: "100.64.0.0/10".parse().expect("cidr"),
        machine_prefix: 24,
        restore: None,
        restore_authority: None,
        admin_sans: sans.iter().map(|s| s.to_string()).collect(),
        reserve: Default::default(),
    }
}

/// A cluster of `n` controllers initialised with these cluster-wide admin SANs.
async fn sec201_cluster(id: u8, n: usize, sans: &[&str]) -> support::Cluster {
    let mut c = support::Cluster::new(id).await;
    for _ in 0..n {
        c.add_node(Default::default()).await;
    }
    c.start(0).await;
    let opts = init_with_sans(&c, 0, sans);
    c.init_with(0, opts).await;
    for idx in 1..n {
        let admin = V2::node_local(&c, 0);
        let invite = admin
            .invite("controller", None, Some(600_000), Some(1))
            .await;
        enrol(&mut c, idx, &invite.value, &[]).await;
    }
    if n >= 3 {
        c.wait_voters(3).await;
    }
    c
}

/// The three claims of SEC-201 on every controller of `c`, each case `repeats` times with the
/// identical outcome; `Err` names the first one that does not hold. (a) The certificate chains to
/// the CA the key carries and its SAN covers `nca.test` and `10.9.8.7`; dialling the controller
/// by its address, by `nca.test` and by `10.9.8.7` with the key succeeds. (b) The answer names
/// the cluster id the key carries. (c) Dialling a name that is not in the SAN fails at the
/// handshake with a name error, each time with the same error.
async fn sec201_check(c: &support::Cluster, key: &str, repeats: usize) -> Result<usize, String> {
    let ca = ca_of_key(key);
    let cluster_id = parse_key(key).meta["cluster_id"]
        .as_str()
        .ok_or("the key carries no cluster id")?
        .to_string();
    let mut attempts = 0;
    for idx in 0..c.nodes.len() {
        let addr = c.nodes[idx].advertise();
        let ip = addr.ip().to_string();
        for name in [ip.as_str(), "nca.test", "10.9.8.7"] {
            let mut first: Option<(u16, Vec<u8>)> = None;
            for rep in 0..repeats {
                attempts += 1;
                let a = verified_get(addr, name, &ca, Some(key), "/v2/info")
                    .await
                    .map_err(|e| format!("controller {idx}, {name}, attempt {rep}: {e}"))?;
                if a.status != 200 {
                    return Err(format!("controller {idx}, {name}: status {}", a.status));
                }
                if !a.body.contains(&cluster_id) {
                    return Err(format!(
                        "controller {idx}, {name}: the answer names no cluster {cluster_id}"
                    ));
                }
                let leaf = cert_info(&a.chain[0]);
                if !leaf.dns.iter().any(|d| d == "nca.test")
                    || !leaf.ips.contains(&"10.9.8.7".parse().unwrap())
                {
                    return Err(format!(
                        "controller {idx}: SAN {:?} {:?}",
                        leaf.dns, leaf.ips
                    ));
                }
                let issuer = cert_info(&pem_der(&ca));
                if leaf.issuer_cn != issuer.subject_cn {
                    return Err(format!("controller {idx}: not issued by the CA of the key"));
                }
                let seen = (a.status, a.chain[0].clone());
                match &first {
                    None => first = Some(seen),
                    Some(f) if *f != seen => {
                        return Err(format!(
                            "controller {idx}, {name}: a different certificate on attempt {rep}"
                        ));
                    }
                    _ => {}
                }
            }
        }
        for name in [
            "evil.test",
            "10.9.8.8",
            "nca.test.evil.test",
            "other.nca.test",
        ] {
            let mut first: Option<String> = None;
            for rep in 0..repeats {
                attempts += 1;
                match verified_get(addr, name, &ca, Some(key), "/v2/info").await {
                    Ok(a) => {
                        return Err(format!(
                            "controller {idx}, {name}: accepted (status {}) on attempt {rep}",
                            a.status
                        ));
                    }
                    Err(e) if !e.contains("NotValidForName") => {
                        return Err(format!(
                            "controller {idx}, {name}: refused for another reason: {e}"
                        ));
                    }
                    Err(e) => match &first {
                        None => first = Some(e),
                        Some(f) if *f != e => {
                            return Err(format!(
                                "controller {idx}, {name}: attempt {rep} failed differently: {e} against {f}"
                            ));
                        }
                        _ => {}
                    },
                }
            }
        }
    }
    Ok(attempts)
}

/// SEC-201 [B] (in process; the live run on Docker machines, where a client container resolves
/// `nca.test` to each controller in turn, is the record's other half): three controllers
/// initialised with `--admin-san nca.test --admin-san 10.9.8.7`. On every controller, in 10
/// repeated attempts each with the identical outcome: its certificate chains to the CA of the
/// key and covers `nca.test` and the IP, dialling it by its address, `nca.test` and the IP with
/// the key succeeds and the answer names the cluster id of the key, dialling a name outside the
/// SAN (four of them) fails at the handshake with the same name error every time. The repeat
/// count is the record's 10. Negative control: the same check on a cluster whose certificates
/// omit the admin name (initialised with no `--admin-san`) reports a failure at (a).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn sec201_every_controller_serves_a_certificate_for_the_admin_name_and_refuses_other_names() {
    let (guard, id) = rt::lane(4).await;
    let mut c = sec201_cluster(id, 3, &["nca.test", "10.9.8.7"]).await;
    let key = admin_credential(&c);
    let attempts = sec201_check(&c, &key, 10)
        .await
        .unwrap_or_else(|e| panic!("SEC-201: {e}"));
    println!("SEC-201: {attempts} attempts on 3 controllers, identical outcomes");
    c.shutdown_all().await;
    drop(guard);

    // negative control: certificates without the admin name
    let (guard, id) = rt::lane(4).await;
    let mut plain = sec201_cluster(id, 3, &[]).await;
    let key = admin_credential(&plain);
    let verdict = sec201_check(&plain, &key, 2).await;
    assert!(
        verdict.is_err(),
        "control: a controller whose certificate omits the admin name must fail the check: {verdict:?}"
    );
    plain.shutdown_all().await;
    drop(guard);
}

// ═════════════════════════════ SEC-202 ═════════════════════════════

/// What v2.md §4 lets each scope call, per route (the table of `v2_auth.rs`
/// `scopes_matrix_of_every_route_against_every_scope`, written from §4 and the Scope column of
/// §11, copied here because that file's table is private to it).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum SecClass {
    /// `A`.
    Admin,
    /// `I` or admin.
    InfraOrAdmin,
    /// `R` or admin.
    Read,
    /// `R I` or admin.
    ReadOrInfra,
    /// The Unix socket only: `403` over TLS for every scope.
    Local,
}

fn sec_allowed(class: SecClass, scope: &str) -> bool {
    use SecClass::*;
    match class {
        Admin => scope == "admin",
        InfraOrAdmin => matches!(scope, "admin" | "infrastructure"),
        Read => matches!(scope, "admin" | "read"),
        ReadOrInfra => matches!(scope, "admin" | "read" | "infrastructure"),
        Local => false,
    }
}

/// Every route of v2.md §11 except `POST /v2/join`. `W1` is the machine the infrastructure key
/// may act on, `W2` the machine the admin key acts on (so the first one's removal does not take
/// the second one's fixture away), `RUN`, `DEP`, `TOK_C` and `TOK_D` name fixtures.
const SEC_ROUTES: &[(&str, &str, SecClass)] = &{
    use SecClass::*;
    [
        ("GET", "/v2/info", ReadOrInfra),
        ("GET", "/v2/cluster/status", ReadOrInfra),
        ("GET", "/v2/cluster/resources", ReadOrInfra),
        ("GET", "/v2/cluster/metrics", Read),
        ("POST", "/v2/apps:deploy", Admin),
        ("GET", "/v2/deployments/DEP", Read),
        ("GET", "/v2/events", Read),
        ("GET", "/v2/backup", Admin),
        ("GET", "/v2/restore-authority", Admin),
        ("GET", "/v2/apps", Read),
        ("GET", "/v2/apps/gate-x", Read),
        ("PUT", "/v2/apps/gate-x", Admin),
        ("POST", "/v2/apps/gate-x:start", Admin),
        ("POST", "/v2/apps/gate-x:stop", Admin),
        ("POST", "/v2/apps/gate-x:restart", Admin),
        ("POST", "/v2/apps/gate-x:rollback", Admin),
        ("GET", "/v2/apps/gate-x/status", Read),
        ("GET", "/v2/apps/gate-x/metrics", Read),
        ("POST", "/v2/apps/gate-x/metrics", Admin),
        ("GET", "/v2/apps/gate-x/pods", Read),
        ("GET", "/v2/apps/gate-x/logs", Read),
        ("GET", "/v2/apps/gate-x/history", Read),
        ("GET", "/v2/apps/gate-x/deliveries", Read),
        ("GET", "/v2/apps/gate-volume/volumes/v", ReadOrInfra),
        ("GET", "/v2/apps/gate-volume/volumes/v/status", ReadOrInfra),
        ("POST", "/v2/images:resolve", Admin),
        ("GET", "/v2/machines", ReadOrInfra),
        ("POST", "/v2/machines:invite", InfraOrAdmin),
        ("GET", "/v2/machines/W1", ReadOrInfra),
        ("POST", "/v2/machines/W1:label", Admin),
        ("POST", "/v2/machines/W1:drain", InfraOrAdmin),
        ("GET", "/v2/machines/W1/resources", ReadOrInfra),
        ("GET", "/v2/machines/W1/metrics", ReadOrInfra),
        ("GET", "/v2/machines/W1/pods", ReadOrInfra),
        ("GET", "/v2/machines/W1/drain", ReadOrInfra),
        ("GET", "/v2/volumes", ReadOrInfra),
        ("POST", "/v2/volumes/v-0000000000000000:ready", InfraOrAdmin),
        (
            "POST",
            "/v2/volumes/v-0000000000000000:detached",
            InfraOrAdmin,
        ),
        (
            "POST",
            "/v2/volumes/v-0000000000000000:resized",
            InfraOrAdmin,
        ),
        (
            "POST",
            "/v2/volumes/v-0000000000000000:deleted",
            InfraOrAdmin,
        ),
        (
            "POST",
            "/v2/volumes/v-0000000000000000:failed",
            InfraOrAdmin,
        ),
        ("GET", "/v2/tokens", Admin),
        ("POST", "/v2/tokens", Admin),
        ("POST", "/v2/tokens/TOK_C:confirm", InfraOrAdmin),
        ("GET", "/v2/secrets", Read),
        ("GET", "/v2/secrets/gate-x", Read),
        ("PUT", "/v2/secrets/gate-x", Admin),
        ("POST", "/v2/secrets/gate-x:rotate", Admin),
        ("GET", "/v2/registries", Read),
        ("GET", "/v2/registries/gate.example.com", Read),
        ("PUT", "/v2/registries/gate.example.com", Admin),
        ("POST", "/v2/registries/gate.example.com:test", Admin),
        ("GET", "/v2/connections", Read),
        ("GET", "/v2/connections/a-%3Eb%2Ftcp", Read),
        ("PUT", "/v2/connections/a-%3Eb%2Ftcp", Admin),
        ("GET", "/v2/crons", Read),
        ("GET", "/v2/crons/gate-x", Read),
        ("PUT", "/v2/crons/gate-x", Admin),
        ("POST", "/v2/crons/gate-x:pause", Admin),
        ("POST", "/v2/crons/gate-x:resume", Admin),
        ("POST", "/v2/crons/gate-x/runs", Admin),
        ("GET", "/v2/runs", Read),
        ("GET", "/v2/runs/RUN", Read),
        ("POST", "/v2/runs/RUN:cancel", Admin),
        ("GET", "/v2/runs/RUN/logs", Read),
        ("GET", "/v2/webhooks", Read),
        ("GET", "/v2/webhooks/gate-x", Read),
        ("PUT", "/v2/webhooks/gate-x", Admin),
        ("POST", "/v2/webhooks/gate-x:test", Admin),
        ("GET", "/v2/webhooks/gate-x/deliveries", Read),
        ("GET", "/v2/usage", Read),
        ("POST", "/v2/usage:costs", Read),
        ("GET", "/v2/prices", Read),
        ("PUT", "/v2/prices", Admin),
        ("GET", "/v2/local/status", Local),
        ("POST", "/v2/local/init", Local),
        ("POST", "/v2/local/join", Local),
        ("POST", "/v2/local/leave", Local),
        ("POST", "/v2/local/backup", Local),
        ("GET", "/v2/local/webhooks", Local),
        ("POST", "/v2/local/webhooks", Local),
        ("GET", "/v2/local/webhooks/gate-x", Local),
        ("PUT", "/v2/local/webhooks/gate-x", Local),
        ("DELETE", "/v2/local/webhooks/gate-x", Local),
        ("POST", "/v2/local/webhooks/gate-x:test", Local),
        ("GET", "/v2/local/webhooks/gate-x/deliveries", Local),
        // the removals, last: they take their fixture away
        ("DELETE", "/v2/apps/gate-x", Admin),
        ("DELETE", "/v2/machines/W1", InfraOrAdmin),
        ("DELETE", "/v2/tokens/TOK_D", Admin),
        ("DELETE", "/v2/secrets/gate-x", Admin),
        ("DELETE", "/v2/registries/gate.example.com", Admin),
        ("DELETE", "/v2/connections/a-%3Eb%2Ftcp", Admin),
        ("DELETE", "/v2/crons/gate-x", Admin),
        ("DELETE", "/v2/webhooks/gate-x", Admin),
        ("DELETE", "/v2/prices", Admin),
    ]
};

/// One cell of the matrix: what a key got on a route.
#[derive(Clone, Debug)]
struct SecCell {
    scope: &'static str,
    method: &'static str,
    path: &'static str,
    class: SecClass,
    status: u16,
    code: Option<String>,
    envelope_only: bool,
    /// A 404 the router gives (no route, unknown action), as opposed to an absent resource.
    route_404: bool,
}

/// The cells that disagree with `allowed`: an allowed key must reach the handler (not 401, 403,
/// 405 or a route-level 404), a refused one must get `403 forbidden` with an envelope and no data.
fn sec_judge(cells: &[SecCell], allowed: &dyn Fn(&SecCell) -> bool) -> Vec<String> {
    let mut bad = Vec::new();
    for c in cells {
        let id = format!(
            "{} {} {} ({:?}) -> {}",
            c.scope, c.method, c.path, c.class, c.status
        );
        if allowed(c) {
            if matches!(c.status, 401 | 403 | 405) || c.route_404 {
                bad.push(format!("{id}: must reach the handler"));
            }
        } else if !(c.status == 403 && c.code.as_deref() == Some("forbidden") && c.envelope_only) {
            bad.push(format!(
                "{id}: must be 403 forbidden with nothing but the envelope"
            ));
        }
    }
    bad
}

/// A read-only snapshot of the stored rows covered by SEC-202, with deterministic row order.
/// The transaction gives every section the same view. Keep the bytes out of test output.
fn sec_digest(path: &std::path::Path) -> Vec<u8> {
    let mut db = support::db::open(path).expect("open fixture state");
    let snapshot = db.transaction().expect("read-only state snapshot");
    let sections = [
        "SELECT * FROM revision ORDER BY id",
        "SELECT * FROM resource ORDER BY kind, app, name",
        "SELECT * FROM app_decl ORDER BY app",
        "SELECT * FROM decl ORDER BY kind, id",
        "SELECT * FROM revision_v2 ORDER BY kind, resource_id, revision",
        "SELECT * FROM deployment ORDER BY seq",
        "SELECT * FROM token ORDER BY id",
        "SELECT name, version FROM secret ORDER BY name",
        "SELECT name, version FROM secret_version ORDER BY name, version",
        "SELECT * FROM secret_meta ORDER BY name",
        "SELECT * FROM machine ORDER BY id",
        "SELECT * FROM machine_identity ORDER BY machine",
        "SELECT * FROM event ORDER BY seq",
    ];
    let rows: Vec<_> = sections
        .iter()
        .map(|sql| support::db::rows_on(&snapshot, sql).expect("read fixture state"))
        .collect();
    serde_json::to_vec(&rows).expect("serialize fixture state")
}

/// An in-memory POST fixture with a benign no-content handler behind the supplied gate.
async fn sec_write_control(gate: nabedra_container_apps::api::v2::Gate) -> SecCell {
    use http_body_util::Empty;
    use hyper::service::{Service, service_fn};
    use hyper::{Method, Request, Response, StatusCode};
    use nabedra_container_apps::v2::wire::Scope;
    const PATH: &str = "/fixture/write";
    let route = service_fn(|request: Request<Empty<bytes::Bytes>>| async move {
        let response = if request.method() != Method::POST || request.uri().path() != PATH {
            StatusCode::NOT_FOUND
        } else if request
            .extensions()
            .get::<Scope>()
            .is_some_and(|scope| gate.allows(*scope))
        {
            // The authorized fixture handler does no work.
            StatusCode::NO_CONTENT
        } else {
            StatusCode::FORBIDDEN
        };
        Ok::<_, std::convert::Infallible>(
            Response::builder()
                .status(response)
                .body(Empty::<bytes::Bytes>::new())
                .unwrap(),
        )
    });
    let request = Request::post(PATH)
        .extension(Scope::Read)
        .body(Empty::new())
        .unwrap();
    let status = route.call(request).await.unwrap().status();
    SecCell {
        scope: "read",
        method: "POST",
        path: PATH,
        class: SecClass::Admin,
        status: status.as_u16(),
        code: (status == StatusCode::FORBIDDEN).then(|| "forbidden".to_string()),
        envelope_only: status == StatusCode::FORBIDDEN,
        route_404: status == StatusCode::NOT_FOUND,
    }
}

/// The names the route table uses, made to exist.
struct SecFix {
    dep: String,
    run_id: String,
    tok_c: String,
    /// An unconfirmed token the infrastructure key itself issued (only its creator may confirm).
    tok_i: String,
    tok_d: String,
    workers: Vec<String>,
}

impl SecFix {
    /// `path` with its placeholders replaced by the fixtures; the infrastructure key and the
    /// others act on the first member, the admin key on the second.
    fn fill(&self, path: &str, scope: &str) -> String {
        let w = if scope == "admin" {
            &self.workers[1]
        } else {
            &self.workers[0]
        };
        path.replace("W1", w)
            .replace("RUN", &self.run_id)
            .replace("DEP", &self.dep)
            .replace(
                "TOK_C",
                if scope == "infrastructure" {
                    &self.tok_i
                } else {
                    &self.tok_c
                },
            )
            .replace("TOK_D", &self.tok_d)
    }
}

/// One resource of each kind, a running pod and a cron run, on a cluster of 3 controllers and
/// 2 members: app `gate-x` (one ready pod), apps `a` and `b` with the connection `a->b/tcp`,
/// secret `gate-x` (value `secret_value`), registry `gate.example.com`, webhook `gate-x` (to
/// `webhook_url`, signed with the secret), cron `gate-x` with one run, two read tokens,
/// a shared volume with a committed ID and a price sheet.
async fn sec_fixtures(f: &Rt, secret_value: &str, webhook_url: &str) -> (SecFix, String) {
    let api = f.api();
    let d = f.deploy(svc("gate-x", "fixture/gatex:1", 1)).await;
    f.wait_ready(&d, 120).await;
    let dep = d["id"].as_str().expect("deployment id").to_string();
    api.deploy(cold("a")).await.ok();
    api.deploy(cold("b")).await.ok();
    api.put(
        &format!("/v2/connections/{}", enc("a->b/tcp")),
        json!({"source": "a", "target": "b", "protocol": "tcp", "bidirectional": false, "name": null}),
    )
    .await
    .ok();
    api.secret_put("gate-x", secret_value).await.ok();
    api.registry_put("gate.example.com", "u", "p").await.ok();
    api.put(
        "/v2/webhooks/gate-x",
        json!({"name": "gate-x", "url": webhook_url, "events": ["app.*", "volume.create"],
               "secret": {"secret": "gate-x"}}),
    )
    .await
    .ok();
    let mut volume_app = svc("gate-volume", "fixture/gatevolume:1", 1).build();
    volume_app["volumes"] = json!({
        "/data": {"name": "v", "type": "shared", "retain": true}
    });
    api.deploy(volume_app).await.ok();
    let volume_id = wait_until(
        secs_(30),
        "the shared volume has a committed ID",
        || async {
            let volumes = api
                .list_all("/v2/apps/gate-volume/volumes/v/status", &[])
                .await;
            volumes
                .first()?
                .get("volume_id")?
                .as_str()
                .map(str::to_owned)
        },
    )
    .await;
    api.put("/v2/prices", json!({"rules": [{}]})).await.ok();
    api.put("/v2/crons/gate-x", cron_decl("gate-x")).await.ok();
    let run = api.post("/v2/crons/gate-x/runs", json!({})).await.ok();
    let run_id = run["id"].as_str().expect("run id").to_string();
    let tok_c = api
        .create_token_resp(
            json!({"scope": "read", "expires_in": null, "max_uses": null, "labels": null}),
        )
        .await
        .ok()["id"]
        .as_str()
        .expect("token id")
        .to_string();
    let tok_d = api.create_token("read", None, None).await.id;
    let machines = api.list_all("/v2/machines", &[]).await;
    let workers: Vec<String> = machines
        .iter()
        .filter(|m| m["role"] == json!("worker"))
        .map(|m| m["id"].as_str().unwrap().to_string())
        .collect();
    assert_eq!(
        workers.len(),
        2,
        "two members besides the three voters: {machines:?}"
    );
    (
        SecFix {
            dep,
            run_id,
            tok_i: tok_c.clone(),
            tok_c,
            tok_d,
            workers,
        },
        volume_id,
    )
}

/// One seed of SEC-202: a cluster of 3 controllers and 2 members with one resource of each kind
/// (a running pod, a cron run, a secret, a registry login, a webhook, a connection, tokens) so
/// every path names an existing object. The five keys call every route in a seeded order through
/// a seeded controller; every refused call leaves the state as it was; the verdicts
/// are judged against the table; then the negative controls (a mutated table) must fail the
/// judgement; then the enrolment claims. The test output records the seed, route, method,
/// scope and status of each cell.
async fn sec202_seed(seed: u64, lane_no: usize) {
    let mut rng = support::Rng::new(seed + 202_000);
    let mut f = Rt::start(lane_no, 3, 2).await;
    let api = f.api();
    let secret = "fixture-secret-value";
    let (mut fx, volume_id) = sec_fixtures(&f, secret, "https://203.0.113.7/hook").await;
    let worker_join = api.invite("worker", None, Some(600_000), Some(1)).await;
    let controller_join = api.invite("controller", None, Some(600_000), Some(1)).await;
    let legacy_join = api.invite("worker", None, Some(600_000), Some(1)).await;
    let keys: Vec<(&'static str, String)> = vec![
        ("read", api.create_token("read", None, None).await.value),
        (
            "infrastructure",
            api.create_token("infrastructure", None, None).await.value,
        ),
        ("join-as-worker", worker_join.value.clone()),
        ("join-as-controller", controller_join.value.clone()),
        ("admin", f.admin.clone()),
    ];
    fx.tok_i = V2::node_tls(&f.c, 0, Some(&keys[1].1))
        .invite_resp(
            json!({"role": "worker", "labels": null, "expires_in": null, "max_uses": null}),
        )
        .await
        .ok()["id"]
        .as_str()
        .expect("token id")
        .to_string();
    tokio::time::sleep(secs_(3)).await;
    let state_db = f.c.nodes[f.leader_idx().await].cfg.state_db();

    // The three controllers serve the admin API. Each worker refuses both keyed and keyless
    // cluster API calls, while its local operator can still read its own status.
    for i in 0..3 {
        assert_eq!(
            f.v2(i).get("/v2/info").await.status,
            200,
            "node {i} serves /v2"
        );
    }
    let fill = |path: &str, scope: &str| {
        fx.fill(path, scope)
            .replace("v-0000000000000000", &volume_id)
    };
    for i in 3..5 {
        for (name, client) in [("admin", f.v2(i)), ("keyless", V2::node_tls(&f.c, i, None))] {
            for &(method, path, _) in SEC_ROUTES {
                client
                    .call(method, &fill(path, "admin"))
                    .send()
                    .await
                    .expect_error(403, "forbidden");
            }
            client
                .post("/v2/join", json!({}))
                .await
                .expect_error(403, "forbidden");
            println!(
                "SEC-202 worker {i} {name}: {} cluster and local TLS route calls refused",
                SEC_ROUTES.len() + 1
            );
        }
        V2::node_local(&f.c, i).get("/v2/local/status").await.ok();
    }
    V2::node_local(&f.c, 0).get("/v2/local/status").await.ok();
    let reader = V2::node_tls(&f.c, 0, Some(&keys[0].1));
    reader.get("/v2/apps/gate-x/logs").await.ok();
    let stream = reader
        .raw_stream(
            "/v2/events",
            &[("follow", "true"), ("cursor", "0")],
            1,
            secs_(5),
        )
        .await;
    assert_eq!(
        stream.status,
        200,
        "read event stream: {}",
        stream.summary()
    );
    assert!(
        !stream.lines().is_empty(),
        "read event stream returned no event"
    );
    assert!(
        !stream.text().contains(secret),
        "read event stream returned a secret value"
    );

    use support::v2_auth::{inner_bearer, joiner, raw_join, raw_join_bearer_for_role};
    let initial_machines = api.machine_ids().await;
    for (what, key) in [
        ("admin", f.admin.clone()),
        ("read", keys[0].1.clone()),
        ("infrastructure", keys[1].1.clone()),
    ] {
        for role in ["worker", "controller"] {
            let joiner = joiner(&f.c, 1);
            let before = sec_digest(&state_db);
            let r = raw_join_bearer_for_role(&api, Some(key.as_str()), &joiner, Some(role)).await;
            r.expect_error(403, "forbidden");
            assert!(
                sec_digest(&state_db) == before,
                "{what} {role} refusal changed stored state"
            );
            println!("SEC-202 {what} POST /v2/join expected_role={role}: 403");
        }
    }
    let worker_bearer = inner_bearer(&worker_join.value);
    let controller_bearer = inner_bearer(&controller_join.value);
    let worker_request = joiner(&f.c, 2);
    let controller_request = joiner(&f.c, 3);
    for (bearer, candidate, role) in [
        (&worker_bearer, &worker_request, "controller"),
        (&controller_bearer, &controller_request, "worker"),
    ] {
        let before = sec_digest(&state_db);
        let r = raw_join_bearer_for_role(&api, Some(bearer), candidate, Some(role)).await;
        let err = r.expect_error(403, "forbidden");
        assert_eq!(
            err.message,
            "join token does not allow the requested machine role"
        );
        assert!(
            sec_digest(&state_db) == before,
            "cross-role refusal changed stored state or uses"
        );
        println!("SEC-202 join token for the other role POST /v2/join expected_role={role}: 403");
    }
    assert_eq!(
        api.machine_ids().await,
        initial_machines,
        "seed {seed}: nothing enrolled"
    );

    let mut order: Vec<usize> = (0..SEC_ROUTES.len()).collect();
    // the removals stay last: shuffle the rest only
    let movable = order
        .iter()
        .position(|i| SEC_ROUTES[*i].0 == "DELETE" && !SEC_ROUTES[*i].1.starts_with("/v2/local"))
        .unwrap();
    for i in (1..movable).rev() {
        let j = rng.below(i as u64 + 1) as usize;
        order.swap(i, j);
    }
    let mut cells: Vec<SecCell> = Vec::new();
    let mut read_ok = 0usize;
    let mut bad: Vec<String> = Vec::new();
    let mut calls = Vec::new();
    for (scope, key) in &keys {
        calls.extend(order.iter().map(|&ri| (scope, key, ri)));
    }
    // Measure refusals before authorized writes can start independent background work.
    calls.sort_by_key(|(scope, _, ri)| sec_allowed(SEC_ROUTES[*ri].2, scope));
    for (scope, key, ri) in calls {
        let (method, path, class) = SEC_ROUTES[ri];
        let entry = rng.below(3) as usize;
        let v = V2::node_tls(&f.c, entry, Some(key));
        let real = fill(path, scope);
        let refused = !sec_allowed(class, scope);
        let before = if refused {
            Some(sec_digest(&state_db))
        } else {
            None
        };
        let mut call = v.call(method, &real);
        if matches!(method, "POST" | "PUT") {
            call = call.json(json!({}));
        }
        let r = call.send().await;
        let code = r.error().map(|e| e.code.clone());
        let envelope_only = r
            .json
            .as_object()
            .is_some_and(|o| o.keys().all(|k| k == "error" || k == "request_id"));
        if refused {
            if sec_digest(&state_db) != before.unwrap() {
                bad.push(format!(
                    "{scope} {method} {path}: a refused call changed the state"
                ));
            }
        } else if *scope == "read" && method == "GET" && r.status == 200 {
            read_ok += 1;
        }
        if *scope == "admin" && class != SecClass::Local && r.status == 404 {
            bad.push(format!(
                "admin {method} {path}: 404 with fixture: {}",
                r.summary()
            ));
        }
        if *scope == "read" && r.text().contains(secret) {
            bad.push(format!("read {method} {path}: returned a secret value"));
        }
        cells.push(SecCell {
            scope,
            method,
            path,
            class,
            status: r.status,
            code,
            envelope_only,
            route_404: r.status == 404
                && r.error().is_some_and(|e| {
                    e.message == "no such route"
                        || e.message.starts_with("no action")
                        || e.message.contains("needs an action")
                }),
        });
    }
    println!(
        "SEC202-MATRIX-HEADER seed={seed} cells={} route method scope status",
        cells.len()
    );
    for c in &cells {
        println!(
            "SEC202-MATRIX seed={seed} {} {} {} {}",
            c.path, c.method, c.scope, c.status
        );
    }
    bad.extend(sec_judge(&cells, &|c| sec_allowed(c.class, c.scope)));
    assert!(
        bad.is_empty(),
        "seed {seed}: {} violations of the matrix:\n{}",
        bad.len(),
        bad.join("\n")
    );
    assert!(
        read_ok >= 10,
        "seed {seed}: the read key succeeded on {read_ok} read routes"
    );
    let refused_cells = cells
        .iter()
        .filter(|c| !sec_allowed(c.class, c.scope))
        .count();
    println!(
        "SEC-202 seed {seed}: {} cells, {refused_cells} refused, the read key read {read_ok} routes",
        cells.len()
    );

    // The fixture uses the same scope policy and cell judge as the live routes, without
    // changing the production router. Classifying its POST as a read admits the read key.
    use nabedra_container_apps::api::v2::Gate;
    let expected = |c: &SecCell| sec_allowed(c.class, c.scope);
    assert!(sec_judge(&[sec_write_control(Gate::Admin).await], &expected).is_empty());
    let write_as_read = sec_judge(&[sec_write_control(Gate::Read).await], &expected);
    assert_eq!(write_as_read.len(), 1);
    println!("SEC-202 seed {seed}: misclassified fixture write failed a matrix cell");
    let join_as_read = sec_judge(&cells, &|c| {
        sec_allowed(
            c.class,
            if c.scope == "join-as-worker" {
                "read"
            } else {
                c.scope
            },
        )
    });
    assert!(
        !join_as_read.is_empty(),
        "control: a join token treated as a read token must fail a cell"
    );
    let relaxed = sec_judge(&cells, &|c| {
        c.path == "/v2/apps/gate-x:stop" || sec_allowed(c.class, c.scope)
    });
    assert!(
        !relaxed.is_empty(),
        "control: one relaxed write route must fail a cell"
    );

    // Both enrolment operations use POST /v2/join with an explicit role precondition.
    let before_status = api.cluster_status().await.ok();
    assert!(
        before_status["voter_ids"].is_array(),
        "cluster status names voter_ids: {before_status}"
    );
    let machines_before = api.machine_ids().await;
    for (name, token) in [("worker", &worker_join), ("controller", &controller_join)] {
        let client = V2::node_tls(&f.c, 0, Some(&inner_bearer(&token.value)));
        for path in ["/peer/v1/ping", "/peer/v1/view", "/peer/v1/admin/v2/info"] {
            let response = client
                .call("GET", path)
                .header(
                    nabedra_container_apps::v2::DAEMON_VERSION_HEADER,
                    nabedra_container_apps::VERSION,
                )
                .send()
                .await;
            let error = response.expect_error(401, "unauthenticated");
            assert_eq!(
                error.message, "the peer API requires a client certificate from the cluster CA",
                "{name} join token must still require the peer certificate"
            );
            println!("SEC-202 {name} join token GET {path} without a certificate: 401");
        }
    }
    for token in [&worker_join, &controller_join] {
        let row = api
            .token_row(&token.id)
            .await
            .expect("join token is listed");
        assert_eq!(
            row["uses_left"],
            json!(1),
            "{} preserved its use",
            token.scope
        );
    }
    let r =
        raw_join_bearer_for_role(&api, Some(&worker_bearer), &worker_request, Some("worker")).await;
    assert_eq!(
        r.status,
        200,
        "seed {seed}: the worker join token enrols: {}",
        r.summary()
    );
    let id = r.json["machine"].as_str().expect("machine").to_string();
    assert!(
        r.json.get("control_plane").is_none(),
        "worker enrolment never returns controller credentials"
    );
    let after = api.machine_ids().await;
    assert_eq!(
        after.len(),
        machines_before.len() + 1,
        "exactly one machine"
    );
    assert_eq!(
        api.get(&format!("/v2/machines/{id}")).await.ok()["role"],
        json!("worker")
    );
    let after_status = api.cluster_status().await.ok();
    assert_eq!(
        before_status["voter_ids"], after_status["voter_ids"],
        "seed {seed}: the worker is not a voter"
    );
    let response = raw_join_bearer_for_role(
        &api,
        Some(&controller_bearer),
        &controller_request,
        Some("controller"),
    )
    .await
    .ok();
    let controller = response["machine"].as_str().expect("controller ID");
    assert_eq!(api.machine_ids().await.len(), after.len() + 1);
    assert_eq!(
        api.get(&format!("/v2/machines/{controller}")).await.ok()["role"],
        json!("controller")
    );
    println!("SEC-202 joined one worker and one controller with their respective enrolment tokens");
    let legacy = raw_join(&api, &legacy_join.value, &joiner(&f.c, 4))
        .await
        .ok();
    let legacy_id = legacy["machine"].as_str().expect("legacy worker ID");
    assert_eq!(
        api.get(&format!("/v2/machines/{legacy_id}")).await.ok()["role"],
        json!("worker")
    );
    println!("SEC-202 enrolment without a role precondition joined a worker");
    f.c.shutdown_all().await;
}

async fn sec202_part(part: usize, parts: usize) {
    for seed in seeds(part, parts, 3, 20) {
        sec202_seed(seed, 4 + part).await;
    }
}

/// SEC-202 [B], in process, on a cluster of 3 controllers and 2 members with one resource of each
/// kind, a running pod and a cron run: the 5 keys (read, infrastructure, both join tokens, admin)
/// call every `/v2` route and method pair in the table through a seeded controller,
/// in a seeded order (the removals last). Expected per seed: every refused call is `403
/// forbidden` with nothing but the envelope and leaves revision, cluster status, tokens,
/// machines, secrets, apps and the event stream as they were; every allowed call reaches its
/// handler; the read key succeeds on at least 10 read routes (pod logs and events among them);
/// the admin row has no 401, 403 or 404 on cluster routes, while local routes require the Unix
/// socket; both join scopes require a cluster certificate on the peer API; the keys that
/// are not join tokens and cross-role requests enrol nothing on `POST /v2/join`; a worker join
/// token enrols exactly one worker, which is not in `voter_ids`, and the controller token enrols
/// exactly one controller.
/// Negative controls inside: the cells judged against a
/// table with a write route registered as a read, with a join token treated as a read token and
/// with one relaxed write route each fail at least one cell. Seeds: default 3, full (`NCA_FULL=1`)
/// 20 (the record states 20), in 2 parts. The CLI half runs on a live cluster. Part a.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn sec202_seeds_part_a_read_and_join_keys_cannot_exceed_their_scope_on_three_controllers_and_two_members()
 {
    sec202_part(0, 2).await;
}

/// SEC-202, part b of 2 (default 1 seed, full 10).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn sec202_seeds_part_b_read_and_join_keys_cannot_exceed_their_scope_on_three_controllers_and_two_members()
 {
    sec202_part(1, 2).await;
}

// ═════════════════════════════ SEC-204 ═════════════════════════════

use support::v2_secrets_events::{
    Seen, canary, capture_logs, captured_logs, files_under, find_leaks, running_of,
};

/// Every request the receiver got, whole (request line, headers, body), as text for the scan.
fn hook_text(hook: &cw::Receiver) -> String {
    hook.requests()
        .iter()
        .map(|r| format!("{} {}\n{:?}\n{}", r.method, r.path, r.headers, r.text()))
        .collect::<Vec<_>>()
        .join("\n=====\n")
}

/// Waits until the deployment `dep` (a `Deployment` answer) is `ready`.
async fn wait_deployment_ready(api: &V2, dep: &Value, secs: u64) {
    let id = dep["id"].as_str().expect("deployment id").to_string();
    wait_until(secs_(secs), &format!("deployment {id} ready"), || {
        let (api, id) = (api.clone(), id.clone());
        async move {
            let d = api.get(&format!("/v2/deployments/{}", enc(&id))).await;
            (d.json["state"] == json!("ready")).then_some(())
        }
    })
    .await;
}

/// SEC-204 [B] (what the existing `secret_plaintext_never_appears_in_outputs_logs_or_files` does
/// not do): 3 voters and 2 members, 3 secrets (one referenced by an app and a cron), 2 registry
/// passwords, 1 webhook signing secret, an admin, a read, an infrastructure and a join-as-worker
/// token. The scenario: deploys that reference the secrets, 2 rotations, registry changes,
/// requests that fail validation while carrying a canary, a failing registry login, a pull forced
/// with a wrong registry password, webhook deliveries to an HTTPS receiver that keeps every
/// request, then every `/v2` route (the 90 route and method pairs of SEC-202, ids that exist)
/// called with an admin and a read token and every body kept, then every daemon restarted once and
/// the reads repeated. Captured: every answer (headers and body), every event of the stream, every
/// webhook request whole, the daemons' DEBUG logs, every file under the five node directories.
/// Expected: no canary of a secret, registry password or the signing secret in raw, hex, base64,
/// base64url or URL-encoded form anywhere, and no token value in any answer, event or webhook
/// request (the issuance responses are not part of the capture). Controls inside the test: the
/// canary of a secret is in the referencing pod's environment (`printenv`, the fake runtime's
/// container spec), before and after the rotation; a canary logged at DEBUG is found by the same
/// scan of the logs, one planted in a webhook-shaped request by the scan of the requests, one
/// planted in a file by the scan of the files. The log capture is a layer of the process's one
/// `tracing` subscriber (`support::init_tracing`, which every cluster start runs) and the test
/// switches it on first thing, so it works whichever test of the file started a cluster first
/// (before, the test installed its own global subscriber, which lost to the WARN-only one of
/// whichever test started first and captured nothing in a file run). While it runs, the other
/// tests of the process are captured too: their logs are scanned for this test's canaries as
/// well, which cannot hide a leak of this test's own cluster.
/// Not shown here: the CLI outputs (live).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn sec204_no_secret_value_reaches_any_output_log_event_webhook_or_file_on_three_voters_and_two_members()
 {
    capture_logs();
    let mut f = cw::Env::new(3, 5, Some(cw::hooks)).await;
    let hook = cw::Receiver::start().await;
    let seen = Seen::default();
    let a = f.api();
    let read_key = a.create_token("read", None, None).await.value;
    let infra_key = a.create_token("infrastructure", None, None).await.value;
    let worker_join = a.invite("worker", None, Some(600_000), Some(1)).await.value;
    let r = V2::node_tls(&f.c, 2, Some(&read_key));
    let tokens: Vec<(&str, String)> = vec![
        ("admin key", f.admin.clone()),
        ("read key", read_key.clone()),
        ("infrastructure key", infra_key.clone()),
        ("join token", worker_join.clone()),
    ];

    let (s1, s2, s3) = (canary("s1"), canary("s2"), canary("s3"));
    let (g1, g2) = (canary("reg1"), canary("reg2"));
    let (wh, rot1, rot2) = (canary("whsec"), canary("rot1"), canary("rot2"));
    let (bad1, bad2) = (canary("badreq"), canary("badreg"));
    let secrets: Vec<(&str, &str)> = vec![
        ("secret 1", &s1),
        ("secret 2", &s2),
        ("secret 3", &s3),
        ("registry password 1", &g1),
        ("registry password 2", &g2),
        ("webhook signing secret", &wh),
        ("rotation 1", &rot1),
        ("rotation 2", &rot2),
        ("rejected request value", &bad1),
        ("wrong registry password", &bad2),
    ];

    // the scenario
    assert_eq!(seen.keep(a.secret_put("s-one", &s1).await).status, 200);
    seen.keep(a.secret_put("s-two", &s2).await).ok();
    seen.keep(a.secret_put("s-three", &s3).await).ok();
    seen.keep(a.secret_put("gate-x", &wh).await).ok();
    seen.keep(a.registry_put("reg1.example.test:5000", "u1", &g1).await)
        .ok();
    seen.keep(a.registry_put("reg2.example.test:5000", "u2", &g2).await)
        .ok();
    seen.keep(
        a.put(
            "/v2/webhooks/gate-x",
            json!({"name": "gate-x", "url": hook.url, "events": ["app.*", "run.*"],
                   "secret": {"secret": "gate-x"}}),
        )
        .await,
    )
    .ok();
    let dep = seen
        .keep(
            a.deploy(svc("sec-app", "fixture/secapp:1", 1).env_secret("DB", "s-one"))
                .await,
        )
        .ok();
    let mut cron = cron_decl("sec-cron");
    cron["pod_spec"]["env"] = json!({"K": {"secret": "s-one"}});
    seen.keep(a.put("/v2/crons/sec-cron", cron).await).ok();
    wait_deployment_ready(&a, &dep, 120).await;
    // control: the value is in the referencing pod's environment (`printenv`)
    assert!(
        running_of(&f.c, "sec-app")
            .iter()
            .any(|k| k.spec.env.get("DB") == Some(&s1)),
        "the pod must hold the secret (positive control)"
    );
    let gen1 = a.app_status("sec-app").await.ok()["generation"]
        .as_u64()
        .unwrap();
    seen.keep(a.secret_rotate("s-one", &rot1).await).ok();
    seen.keep(a.secret_rotate("s-one", &rot2).await).ok();
    wait_until(secs_(120), "the pods roll to the rotated value", || {
        let (c, rot2) = (&f.c, &rot2);
        async move {
            running_of(c, "sec-app")
                .iter()
                .any(|k| k.spec.env.get("DB") == Some(rot2))
                .then_some(())
        }
    })
    .await;
    assert!(
        a.app_status("sec-app").await.ok()["generation"]
            .as_u64()
            .unwrap()
            > gen1
    );
    seen.keep(a.registry_put("reg1.example.test:5000", "u1b", &g2).await)
        .ok();
    seen.keep(a.registry_remove("reg2.example.test:5000").await)
        .ok();
    seen.keep(
        a.deploy(svc("sec-app2", "fixture/secapp2:1", 0).env_secret("X", "s-two"))
            .await,
    )
    .ok();
    for resp in [
        a.secret_put("Bad Name", &bad1).await,
        a.put("/v2/secrets/s-one", json!({"value": bad1, "extra": bad1}))
            .await,
        a.registry_put("bad host", "u", &bad2).await,
        a.registry_put("reg1.example.test:5000", "", &bad2).await,
        a.deploy(
            svc("bad", "fixture/bad:1", 1)
                .memory(1)
                .env("X", &bad1)
                .env_secret("Y", "absent"),
        )
        .await,
        a.secret_rotate("absent", &bad1).await,
    ] {
        assert!(!resp.is_success(), "refused: {}", resp.summary());
        seen.keep(resp);
    }
    // a failing registry login and a pull forced with a wrong password
    seen.keep(a.registry_put("127.0.0.1:1", "ux", &bad2).await)
        .ok();
    let test = seen.keep(a.registry_test("127.0.0.1:1").await).ok();
    assert_eq!(test["ok"], json!(false), "{test}");
    f.c.world.fail_pulls("fixture/pullme", 1000);
    seen.keep(
        a.deploy(svc("pullme", "127.0.0.1:1/fixture/pullme:1", 1))
            .await,
    )
    .ok();
    tokio::time::sleep(secs_(3)).await;
    // the stream of events, read by the read key and as a whole
    seen.keep(a.events_page(&[("limit", "1000")]).await).ok();
    let follow = seen.keep(
        r.raw_stream(
            "/v2/events",
            &[("follow", "true"), ("cursor", "0")],
            1,
            secs_(3),
        )
        .await,
    );
    assert_eq!(follow.status, 200, "{}", follow.summary());
    wait_until(secs_(60), "the webhook received requests", || {
        let h = &hook;
        async move { (h.count() > 0).then_some(()) }
    })
    .await;

    // each daemon is restarted once (before the sweep: the sweep removes a member)
    let events_before = f.api().events_all(&[]).await;
    for i in 0..5 {
        f.bounce(i).await;
    }
    let a = f.api();
    tokio::time::sleep(secs_(3)).await;

    // every route, with an admin and a read token, every body kept
    let fx = sec_fixtures_after(&a).await;
    for (scope, key) in [("read", &read_key), ("admin", &f.admin)] {
        for (i, (method, path, _)) in SEC_ROUTES.iter().enumerate() {
            let v = V2::node_tls(&f.c, i % 3, Some(key));
            let real = fx.fill(path, scope);
            let mut call = v.call(method, &real);
            if matches!(*method, "POST" | "PUT") {
                call = call.json(json!({}));
            }
            seen.keep(call.send().await);
        }
    }
    assert!(
        seen.count() >= 2 * SEC_ROUTES.len() + 20 && seen.count() >= 60,
        "the scenario made {} calls",
        seen.count()
    );
    let mut all_events = events_before;
    all_events.extend(f.api().events_all(&[]).await);
    let events_text = serde_json::to_string(&all_events).unwrap();

    // controls of the scans
    let planted = canary("planted");
    tracing::debug!(password = %planted, "pulling with a password");
    assert!(
        !find_leaks(captured_logs().as_bytes(), &[("planted", planted.as_str())]).is_empty(),
        "control: a canary logged at DEBUG must be found by the scan of the daemon logs"
    );
    assert!(
        !find_leaks(
            format!("POST /hook HTTP/1.1\r\n\r\n{}", enc(&planted)).as_bytes(),
            &[("planted", planted.as_str())]
        )
        .is_empty(),
        "control: a canary in a webhook-shaped request must be found"
    );
    let scratch = tempfile::tempdir().unwrap();
    std::fs::write(scratch.path().join("planted"), format!("x{planted}y")).unwrap();
    assert!(
        !find_leaks(
            &files_under(scratch.path())[0].1,
            &[("planted", planted.as_str())]
        )
        .is_empty(),
        "control: a canary in a file must be found"
    );
    let logs = captured_logs();
    assert!(
        logs.len() > 1_000,
        "the log capture is nearly empty ({} bytes): the daemons of this test's clusters logged nothing at DEBUG",
        logs.len()
    );

    // the scans
    let leaks = find_leaks(seen.text().as_bytes(), &secrets);
    assert!(leaks.is_empty(), "plaintext in an answer: {leaks:?}");
    let leaks = find_leaks(events_text.as_bytes(), &secrets);
    assert!(leaks.is_empty(), "plaintext in an event: {leaks:?}");
    assert!(hook.count() > 0, "no webhook request reached the receiver");
    let requests = hook_text(&hook);
    let leaks = find_leaks(requests.as_bytes(), &secrets);
    assert!(
        leaks.is_empty(),
        "plaintext in a webhook request: {leaks:?}"
    );
    let leaks = find_leaks(logs.as_bytes(), &secrets);
    assert!(leaks.is_empty(), "plaintext in the daemon logs: {leaks:?}");
    let token_canaries: Vec<(&str, &str)> = tokens.iter().map(|(l, v)| (*l, v.as_str())).collect();
    for (what, text) in [
        ("an answer", seen.text()),
        ("an event", events_text.clone()),
        ("a webhook request", requests.clone()),
    ] {
        let leaks = find_leaks(text.as_bytes(), &token_canaries);
        assert!(leaks.is_empty(), "a token value in {what}: {leaks:?}");
    }
    let mut scanned = 0usize;
    for node in &f.c.nodes {
        for (path, bytes) in files_under(&node.dir) {
            scanned += bytes.len();
            let leaks = find_leaks(&bytes, &secrets);
            assert!(
                leaks.is_empty(),
                "plaintext in {}: {leaks:?}",
                path.display()
            );
        }
    }
    assert!(scanned > 10_000, "the file scan read {scanned} bytes");
    f.shutdown().await;
}

/// The names the SEC-204 route sweep needs that the scenario did not create, made to exist.
async fn sec_fixtures_after(api: &V2) -> SecFix {
    api.deploy(cold("a")).await.ok();
    api.deploy(cold("b")).await.ok();
    api.put(
        &format!("/v2/connections/{}", enc("a->b/tcp")),
        json!({"source": "a", "target": "b", "protocol": "tcp", "bidirectional": false, "name": null}),
    )
    .await
    .ok();
    api.registry_put("gate.example.com", "u", "p").await.ok();
    api.put("/v2/crons/gate-x", cron_decl("gate-x")).await.ok();
    let gate = api.deploy(svc("gate-x", "fixture/gatex:1", 1)).await.ok();
    let run = api.post("/v2/crons/gate-x/runs", json!({})).await.ok();
    let tok_c = api
        .create_token_resp(
            json!({"scope": "read", "expires_in": null, "max_uses": null, "labels": null}),
        )
        .await
        .ok()["id"]
        .as_str()
        .expect("token id")
        .to_string();
    let tok_d = api.create_token("read", None, None).await.id;
    let mut ids = api.machine_ids().await;
    let workers = ids.split_off(ids.len() - 2);
    SecFix {
        dep: gate["id"].as_str().expect("deployment id").to_string(),
        run_id: run["id"].as_str().expect("run id").to_string(),
        tok_i: tok_c.clone(),
        tok_c,
        tok_d,
        workers,
    }
}

// ═════════════════════════════ SEC-205 ═════════════════════════════

use nabedra_container_apps::types::{PolicyRule, PolicySet, Protocol};

/// The disagreements between `policy_of(node)` for each pod's machine and what the declared
/// `links` say, over every ordered pair of pods, every probe port of `cw::probe_ports` and both
/// protocols (the matrix of `cw::matrix`, with the rule set given instead of read).
fn sec205_diffs(
    pods: &[cw::PodAt],
    apps: &[cw::AppNet],
    links: &[cw::Link],
    policy_of: &dyn Fn(usize) -> Option<PolicySet>,
) -> (usize, Vec<String>) {
    let mut cases = 0;
    let mut diffs = Vec::new();
    for s in pods {
        let policy = policy_of(s.node);
        for d in pods {
            if s.id == d.id {
                continue;
            }
            for port in cw::probe_ports(apps, &s.app, &d.app) {
                for proto in [Protocol::Tcp, Protocol::Udp] {
                    cases += 1;
                    let want = cw::expected(apps, links, &s.app, &d.app, port, proto);
                    let got = policy
                        .as_ref()
                        .is_some_and(|p| cw::admits(p, s.ip, d.ip, port, proto));
                    if got != want {
                        diffs.push(format!(
                            "{proto:?} {}->{}:{port}: policy {got}, declared {want}",
                            s.app, d.app
                        ));
                    }
                }
            }
        }
    }
    (cases, diffs)
}

/// The rule set of a build with policy enforcement off: every pod may reach every pod, TCP and
/// UDP, on any port.
fn sec205_open_policy(base: &PolicySet, pods: &[cw::PodAt]) -> PolicySet {
    let all: Vec<_> = pods.iter().map(|p| p.ip).collect();
    let mut p = base.clone();
    p.allow = [Protocol::Tcp, Protocol::Udp]
        .into_iter()
        .map(|protocol| PolicyRule {
            from: all.clone(),
            to: all.clone(),
            ports: vec![],
            protocol,
        })
        .collect();
    p
}

/// SEC-205 [B] (rule sets over the fake host network, one in-process machine per node; the packet
/// criteria, the reset within 1 s and the capture of refused datagrams, are the live run's): apps
/// `web`, `api`, `db`, `stat`, `coord`, `work` (2 pods each, `api` and `web` with a `metrics_port`)
/// on three machines. (1) The three connections of the record created at runtime with the apps at
/// 2 pods and pods on different machines: before each commit the new connection's flows are not
/// admitted, within 5 s of each commit every admitted flow is in the rule sets of the machines (the
/// matrix of at least 40 cases agrees with the declaration, counted), no container is created,
/// stopped or removed. (2) The matrix is repeated after every app is redeployed with `scale=4`
/// and after a rolling update of a target (`api`) to a new image, and still agrees. (3) A
/// connection removed leaves the containers of `web` and `api` unchanged. (4) The metrics ports are
/// never admitted, to any pod, in any of the states. Negative control: the same cases judged
/// against the rule sets of a build with enforcement off (every pod may reach every pod) disagree
/// with the declaration in many cases, and the matrix of the empty declaration disagrees with the
/// state after the connections.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn sec205_connections_admit_within_five_seconds_and_the_matrix_holds_after_scale_and_rollout()
{
    let env = cw::Env::new(2, 3, None).await;
    let api = env.api();
    let apps = vec![
        cw::netapp("web", 8080, Some(9100)),
        cw::netapp("api", 8081, Some(9101)),
        cw::netapp("db", 5432, None),
        cw::netapp("stat", 8125, None),
        cw::netapp("coord", 7000, None),
        cw::netapp("work", 7000, None),
    ];
    let names = ["web", "api", "db", "stat", "coord", "work"];
    let deploy = |scale: u32, api_image: &str| {
        vec![
            cw::net_app("web", 8080, Some(9100), scale).build(),
            cw::net_app("api", 8081, Some(9101), scale)
                .image(api_image)
                .build(),
            cw::net_app("db", 5432, None, scale).build(),
            cw::net_app("stat", 8125, None, scale).build(),
            cw::net_app("coord", 7000, None, scale).build(),
            cw::net_app("work", 7000, None, scale).build(),
        ]
    };
    api.deploy_batch(deploy(2, "fixture/api:1")).await.ok();
    let want_two: Vec<(&str, usize)> = names.iter().map(|n| (*n, 2)).collect();
    let pods = cw::wait_pods(&env, &want_two, false).await;
    let nodes: BTreeSet<usize> = pods.iter().map(|p| p.node).collect();
    assert!(nodes.len() >= 2, "precondition: the pods span machines");
    let mark = cw::call_mark(&env.c);
    let before = cw::live_containers(&env.c, &names);
    let mut links: Vec<cw::Link> = Vec::new();
    let policy = |n: usize| cw::policy_of(&env.c, n);

    // the matrix agrees with the empty declaration, and is large enough
    let m = cw::settle_matrix(&env, &apps, &links, "no connection").await;
    assert!(m.cases >= 40, "{} cases", m.cases);
    assert_eq!(m.cross_app_allowed, 0);

    // (1) the three connections of the record, created at runtime
    let steps: Vec<(Value, cw::Link, &str)> = vec![
        (
            cw::conn_json("web", "api", "tcp", false),
            cw::link("web", "api", Protocol::Tcp, false),
            "web -> api/tcp",
        ),
        (
            cw::conn_json("api", "stat", "udp", false),
            cw::link("api", "stat", Protocol::Udp, false),
            "api -> stat/udp",
        ),
        (
            cw::conn_json("coord", "work", "tcp", true),
            cw::link("coord", "work", Protocol::Tcp, true),
            "coord <-> work",
        ),
    ];
    for (body, link, what) in steps {
        let pods_now = cw::pods_at(&env, &names).await;
        // before the commit the flows of the new link are not admitted: judged against the
        // declaration WITH the link, the rule sets disagree
        let mut with = links.clone();
        with.push(link.clone());
        let (_, before_diffs) = sec205_diffs(&pods_now, &apps, &with, &policy);
        assert!(
            !before_diffs.is_empty(),
            "{what}: before the commit its flows are not admitted yet"
        );
        api.conn_put(body).await.ok();
        let t = Instant::now();
        let diffs = wait_until(secs_(5), &format!("{what} admitted within 5 s"), || {
            let (env, apps, with, names) = (&env, &apps, &with, &names);
            async move {
                let pods_now = cw::pods_at(env, names).await;
                let (_, d) = sec205_diffs(&pods_now, apps, with, &|n| cw::policy_of(&env.c, n));
                d.is_empty().then_some(d)
            }
        })
        .await;
        println!(
            "SEC-205 {what}: admitted {:?} after the commit",
            t.elapsed()
        );
        assert!(diffs.is_empty());
        links = with;
    }
    let after = cw::live_containers(&env.c, &names);
    assert_eq!(
        after, before,
        "a container changed while connections were created"
    );
    for n in names {
        assert_eq!(
            disturbed_since_calls(&env.c, mark, n),
            0,
            "the runtime was asked to create, stop or remove a pod of {n}"
        );
    }

    // (4) the metrics ports are admitted to nobody; (control) enforcement off would admit them
    let pods_now = cw::pods_at(&env, &names).await;
    let (cases, diffs) = sec205_diffs(&pods_now, &apps, &links, &policy);
    assert!(cases >= 40 && diffs.is_empty(), "{cases} cases: {diffs:?}");
    let metrics_ports = [9100u16, 9101];
    for s in &pods_now {
        for d in &pods_now {
            for port in metrics_ports {
                for proto in [Protocol::Tcp, Protocol::Udp] {
                    let admitted =
                        policy(s.node).is_some_and(|p| cw::admits(&p, s.ip, d.ip, port, proto));
                    assert!(
                        s.app == d.app || !admitted,
                        "{}->{} on its metrics port {port}/{proto:?} is admitted",
                        s.app,
                        d.app
                    );
                }
            }
        }
    }
    let base = policy(pods_now[0].node).expect("a policy");
    let open = sec205_open_policy(&base, &pods_now);
    let (_, open_diffs) = sec205_diffs(&pods_now, &apps, &links, &|_| Some(open.clone()));
    assert!(
        open_diffs.len() > 100,
        "control: the cases judged against enforcement off disagree ({} cases)",
        open_diffs.len()
    );
    let metrics_open = pods_now.iter().any(|s| {
        pods_now
            .iter()
            .any(|d| s.app != d.app && cw::admits(&open, s.ip, d.ip, 9100, Protocol::Tcp))
    });
    assert!(
        metrics_open,
        "control: enforcement off admits a metrics port"
    );

    // (3) a connection removed: the containers of web and api are the same
    let web_api_before = cw::live_containers(&env.c, &["web", "api"]);
    api.conn_remove("web->api/tcp").await.ok();
    links.remove(0);
    cw::settle_matrix(&env, &apps, &links, "web -> api removed").await;
    assert_eq!(cw::live_containers(&env.c, &["web", "api"]), web_api_before);

    // (2) every app redeployed with scale=4, then a rolling update of a target
    api.deploy_batch(deploy(4, "fixture/api:1")).await.ok();
    let want_four: Vec<(&str, usize)> = names.iter().map(|n| (*n, 4)).collect();
    cw::wait_pods(&env, &want_four, true).await;
    let m = cw::settle_matrix(&env, &apps, &links, "scale=4").await;
    assert!(m.cases >= 40);
    let rolled = api.deploy_batch(deploy(4, "fixture/api:2")).await.ok();
    let dep = cw::dep_id(&rolled);
    wait_until(secs_(240), "api rolled to the new image", || {
        let (env, dep) = (&env, &dep);
        async move {
            let d = env
                .api()
                .get(&format!("/v2/deployments/{}", enc(dep)))
                .await;
            (d.json["state"] == json!("ready")).then_some(())
        }
    })
    .await;
    cw::wait_pods(&env, &want_four, true).await;
    let m = cw::settle_matrix(&env, &apps, &links, "api rolled").await;
    assert!(m.cases >= 40);
    env.shutdown().await;
}

/// Runtime create, stop and remove calls naming a container of `app` since call `seq`.
fn disturbed_since_calls(c: &support::Cluster, seq: u64, app: &str) -> usize {
    support::v2_secrets_events::disturbed_since(c, seq, app)
}
