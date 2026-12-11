//! Pod addresses (decision 57; `state/alloc.rs` `pick_address`): next-fit after the last address
//! handed out on the machine, a released address not given out again for 60 s (counted by the
//! releasing entry's time), the same table on every voter.
//!
//! - `dec57_a_released_address_is_not_reissued_within_60_s`: a machine with a /28 block (13 pod
//!   addresses, a small block, real time: the harness has no clock to move). One pod's address is
//!   released; eleven pods then take every other address of the block and none gets the
//!   released one although the block is otherwise full; after 61 s of real time (counted from the
//!   `released_ms` the voter holds) the next pod gets it.
//! - `dec57_every_voter_holds_the_same_addresses_after_a_seeded_sequence`: three voters, three
//!   apps scaled up and down by a seeded sequence of at least 200 placements and releases, the
//!   leader stopped in the middle and started again; at the end the cursor, quarantine and
//!   allocation tables of the three `state.db` are identical, and at every step the addresses of
//!   the live pods are all different.
//!
//! Not covered here (cut by the project owner's scope decision of 2026-12-11): the exhaustion
//! rule (when the block has no other free address the one released longest ago is used).
//!
//! Ids 220-227 (loopback `127.<id>.x.y`) are this file's lanes. Run:
//! `cg test --locked --features integration-faults,legacy-v1 --test v2_pod_addresses`.

#[path = "support/v2_machines.rs"]
mod mach;
mod support;

use mach::{Fleet, Spec};
use nabedra_container_apps::cluster::InitOptions;
use nabedra_container_apps::types::{ReserveRequest, now_ms};
use std::collections::{BTreeMap, BTreeSet};
use std::time::Duration;
use support::fakes::Op;
use support::rng::Rng;
use support::v2::*;
use support::wait_until;

const FIRST_ID: u8 = 220;

fn secs(n: u64) -> Duration {
    Duration::from_secs(n)
}

/// One machine (controller, 4 cores) whose pod block has prefix `prefix`.
async fn solo(lane: usize, prefix: u8) -> Fleet {
    mach::set_first_id(FIRST_ID);
    let mut f = Fleet::empty(lane, 1, true).await;
    let opts = InitOptions {
        name: format!("t{}", f.c.test_id),
        advertise: f.c.nodes[0].advertise(),
        pod_cidr: "100.64.0.0/10".parse().unwrap(),
        machine_prefix: prefix,
        restore: None,
        restore_authority: None,
        admin_sans: Vec::new(),
        reserve: ReserveRequest::default(),
    };
    f.c.init_with(0, opts).await;
    f.admin = admin_credential(&f.c);
    f.controllers = 1;
    f.inject_all(&[Spec::exact(4.0, 8192, 100)], 0).await;
    f
}

/// The addresses of the pods of `app` once `n` of them have one.
async fn addresses(api: &V2, app: &str, n: usize, within: Duration) -> Vec<String> {
    wait_until(within, &format!("{app}: {n} pods with an address"), || {
        let api = api.clone();
        async move {
            let r = api
                .get(&format!("/v2/apps/{}/pods?limit=1000", enc(app)))
                .await;
            let pods = r.items();
            let addrs: Vec<String> = pods
                .iter()
                .filter_map(|p| p["addresses"][0].as_str().map(str::to_string))
                .collect();
            (pods.len() == n && addrs.len() == n).then_some(addrs)
        }
    })
    .await
}

/// Decision 57, quarantine: an address released at T is not given out again before T + 60 s
/// (T is the `released_ms` the voter's `state.db` holds: the releasing entry's time), however
/// full the block is otherwise; and it is given out again after.
///
/// A /28 block holds 13 pod addresses (`.2` to `.14`; `.1` is the gateway). One pod runs; a second
/// one is added and removed, so its address R is released at T. Twelve pods are then wanted:
/// they take the 12 addresses that are not R (the block is full but for R, so a build that
/// reissued R at once would hand it out to one of them, as it would to the very next pod); the
/// thirteenth is wanted after T + 61 s and gets R. The check that R is not given out is made
/// at most 50 s after T. Small block and real time: the harness has no clock to move.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn dec57_a_released_address_is_not_reissued_within_60_s() {
    let f = solo(0, 28).await;
    let api = f.api();
    let pod = |n: u32| mach::svc("q", 0.05, 32).scale(n);
    api.deploy(pod(2)).await.ok();
    let two = addresses(&api, "q", 2, secs(90)).await;
    api.deploy(pod(1)).await.ok();
    let one = addresses(&api, "q", 1, secs(60)).await;
    let released: Vec<&String> = two.iter().filter(|a| !one.contains(a)).collect();
    assert_eq!(released.len(), 1, "two {two:?} one {one:?}");
    let r = released[0].clone();
    let state = f.c.nodes[0].cfg.state_db();
    let t_ms: i64 = wait_until(secs(30), "the released address is on record", || {
        let (state, r) = (state.clone(), r.clone());
        async move {
            let rows = support::db::rows(
                &state,
                &format!("SELECT released_ms FROM released_address WHERE ip = '{r}'"),
            )
            .ok()?;
            rows.first()?.first()?.parse().ok()
        }
    })
    .await;
    eprintln!("ADDR released={r} released_ms={t_ms} block=/28 real_clock");
    api.deploy(pod(12)).await.ok();
    let twelve = addresses(&api, "q", 12, secs(120)).await;
    let checked_at = now_ms() - t_ms;
    eprintln!("ADDR twelve pods hold {twelve:?}, {checked_at} ms after the release");
    assert!(
        checked_at < 55_000,
        "the check came {checked_at} ms after the release: inconclusive"
    );
    assert!(
        !twelve.contains(&r),
        "{r}, released {checked_at} ms ago, was given out again: {twelve:?}"
    );
    assert_eq!(
        twelve.iter().collect::<BTreeSet<_>>().len(),
        12,
        "two live pods hold one address: {twelve:?}"
    );
    // The thirteenth pod: after T + 61 s the address is free again.
    let wait = (t_ms + 61_000 - now_ms()).max(0) as u64;
    tokio::time::sleep(Duration::from_millis(wait)).await;
    api.deploy(pod(13)).await.ok();
    let thirteen = addresses(&api, "q", 13, secs(60)).await;
    let late = now_ms() - t_ms;
    eprintln!("ADDR thirteenth pod wanted {late} ms after the release; addresses {thirteen:?}");
    assert!(
        thirteen.contains(&r),
        "{r} was not given out after {late} ms: {thirteen:?}"
    );
    f.shutdown().await;
}

/// Everything the voter at `path` holds about pod addresses.
fn tables(path: &std::path::Path) -> BTreeMap<&'static str, Vec<Vec<String>>> {
    let q = |sql: &str| support::db::rows(path, sql).expect(sql);
    BTreeMap::from([
        (
            "pod_address_cursor",
            q("SELECT machine, ip FROM pod_address_cursor ORDER BY machine"),
        ),
        (
            "released_address",
            q("SELECT machine, ip, released_ms FROM released_address ORDER BY machine, ip"),
        ),
        (
            "allocation",
            q(
                "SELECT instance, machine, generation, ip, allocated_at, state FROM allocation \
               ORDER BY instance, allocated_at",
            ),
        ),
    ])
}

/// Decision 57, determinism: three voters all place pods; a seeded sequence (seed 57) scales
/// three apps between 0 and 8 pods until 200 placements and releases (fake Docker `Start` and
/// `Stop` calls) were seen; when half of them are done the leader is stopped, a new leader takes
/// over, and the old one is started again later. At every step the addresses of the pods the API
/// lists are all different. At the end the three voters have applied the same log and their
/// `pod_address_cursor`, `released_address` and `allocation` tables are identical row for row.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn dec57_every_voter_holds_the_same_addresses_after_a_seeded_sequence() {
    mach::set_first_id(FIRST_ID);
    let f = Fleet::exact(1, vec![Spec::exact(4.0, 8192, 100); 3], 3).await;
    let mut f = f;
    let apps = ["p0", "p1", "p2"];
    let mut rng = Rng::new(57);
    let mut scale = [0u32; 3];
    let events = |f: &Fleet| {
        f.c.world
            .calls()
            .iter()
            .filter(|c| matches!(c.op, Op::Start | Op::Stop))
            .count()
    };
    let mut steps = 0;
    let mut changed_leader: Option<(usize, usize)> = None;
    let mut restarted = false;
    while events(&f) < 200 {
        steps += 1;
        assert!(steps < 120, "{steps} steps and only {} events", events(&f));
        let a = rng.below(3) as usize;
        let n = rng.below(9) as u32;
        if n == scale[a] {
            continue;
        }
        scale[a] = n;
        f.api()
            .deploy(mach::svc(apps[a], 0.05, 32).scale(n))
            .await
            .ok();
        let mut live: Vec<String> = Vec::new();
        for (i, app) in apps.iter().enumerate() {
            let got = addresses(&f.api(), app, scale[i] as usize, secs(90)).await;
            live.extend(got);
        }
        let uniq: BTreeSet<&String> = live.iter().collect();
        assert_eq!(
            uniq.len(),
            live.len(),
            "step {steps}: two live pods hold one address: {live:?}"
        );
        if changed_leader.is_none() && events(&f) >= 100 {
            let old = f.c.leader().await;
            eprintln!(
                "ADDR step {steps}: stopping leader {old} after {} events",
                events(&f)
            );
            f.c.kill(old).await;
            let new = f.c.leader().await;
            assert_ne!(old, new);
            changed_leader = Some((old, new));
        } else if let (Some((old, _)), false) = (changed_leader, restarted) {
            if steps % 4 == 0 {
                f.c.start(old).await;
                f.wait_local(old).await;
                restarted = true;
            }
        }
    }
    let (old, new) = changed_leader.expect("the leader was changed");
    if !restarted {
        f.c.start(old).await;
        f.wait_local(old).await;
    }
    eprintln!(
        "ADDR {steps} steps, {} placements and releases, leader {old} -> {new}",
        events(&f)
    );
    let paths: Vec<_> = (0..3).map(|i| f.c.nodes[i].cfg.state_db()).collect();
    let applied = wait_until(secs(60), "the three voters applied the same log", || {
        let paths = paths.clone();
        async move {
            let a: Vec<_> = paths.iter().map(|p| support::db::applied(p)).collect();
            (a[0].is_some() && a.iter().all(|x| *x == a[0])).then_some(a[0])
        }
    })
    .await;
    tokio::time::sleep(secs(2)).await;
    let t: Vec<_> = paths.iter().map(|p| tables(p)).collect();
    for (i, other) in t.iter().enumerate().skip(1) {
        for (name, rows) in &t[0] {
            assert_eq!(
                rows, &other[name],
                "voter 0 and voter {i} differ in {name} at log index {applied:?}"
            );
        }
    }
    let allocations = t[0]["allocation"].len();
    let cursor = &t[0]["pod_address_cursor"];
    eprintln!(
        "ADDR identical on three voters at log index {applied:?}: {} cursor rows, {} released, {allocations} allocations",
        cursor.len(),
        t[0]["released_address"].len()
    );
    assert!(!cursor.is_empty(), "no address was ever handed out");
    f.shutdown().await;
}
