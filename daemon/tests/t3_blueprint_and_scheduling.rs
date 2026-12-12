//! T3 `blueprint_and_scheduling` (plan, Tests): idempotent apply, `expected_revision`
//! conflict, prune only when asked, rollback; pack, spread, app and pod isolation, selectors,
//! distinct machines, cells; capacity never exceeded after any commit; unschedulable stays
//! pending with exactly one `capacity.needed` (1.1.0; `capacity.required` is gone) and one
//! capacity request.
//! Guarantees: G05 G06 G18 G20. Spec properties: Blueprint B01–B08 (the three design bugs:
//! rollback `If-Match`, scale merged in apply, idempotency on every write), Allocation A12.

mod support;

use nabedra_container_apps::ErrorCode;
use nabedra_container_apps::types::*;
use std::collections::BTreeSet;
use std::time::Duration;
use support::*;

fn machines_of(c: &Committed, app: &str, pod: &str) -> Vec<MachineId> {
    c.instances
        .get(&(app.to_string(), pod.to_string()))
        .map(|l| l.iter().filter_map(|i| i.machine).collect())
        .unwrap_or_default()
}

async fn all_placed(admin: &Admin, want: usize) -> Committed {
    wait_until(LONG, &format!("{want} instances placed"), || {
        let admin = admin.clone();
        async move {
            let c = read_committed(&admin).await.ok()?;
            let placed: usize = c
                .instances
                .values()
                .map(|l| l.iter().filter(|i| i.machine.is_some()).count())
                .sum();
            (placed >= want).then_some(c)
        }
    })
    .await
}

fn check_capacity_and_isolation(c: &Committed) {
    hold("G05_NoOverCapacity", G05_NoOverCapacity(c));
    hold("G06_IsolationHeld", G06_IsolationHeld(c));
    hold("G04_SingleOwner", G04_SingleOwner(c));
}

fn pod_spec<'a>(bp: &'a Blueprint, app: &str, pod: &str) -> &'a Pod {
    bp.apps
        .iter()
        .find(|a| a.name == app)
        .and_then(|a| a.pods.iter().find(|p| p.name == pod))
        .unwrap_or_else(|| panic!("{app}/{pod} missing from the committed blueprint"))
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn blueprint_and_scheduling() {
    let mut c = Cluster::new(3).await;
    // 1.1.0 announces a shortage with `capacity.needed` after a grace period (30 s by default).
    c.tweak = Some(|cfg: &mut nabedra_container_apps::NodeConfig| {
        cfg.capacity_grace = Duration::from_secs(2);
    });
    let zones = ["a", "b", "c"];
    for z in zones {
        let mut labels = Labels::new();
        labels.insert("zone".into(), z.into());
        c.add_node(NodeOpts {
            labels,
            ..Default::default()
        })
        .await;
    }
    for _ in 0..2 {
        c.add_node(NodeOpts {
            cell: Some("east".into()),
            ..Default::default()
        })
        .await;
    }
    c.init(0).await;
    for i in 1..5 {
        c.join(i).await;
    }
    let admin = c.admin().await;
    // Pod sizes relative to the smallest machine: four `unit` instances fill one.
    let machines = admin.machines().await.unwrap();
    let min_cpu = machines
        .iter()
        .map(|m| m.info.allocatable.cpu_milli)
        .min()
        .unwrap();
    let unit = (min_cpu / 4) as f64 / 1000.0;
    assert!(unit > 0.0, "machines report no allocatable cpu");

    // ── B01: plan changes nothing ──
    let mut bp = Blueprint {
        apps: vec![app("shop", &[("api", "shop/api:1", 2, unit, "16Mi")])],
        ..Default::default()
    };
    let rev0 = admin.revision().await.unwrap();
    let plan = admin.plan(&bp).await.expect("plan");
    assert!(
        plan.to_string().contains("shop"),
        "plan lists the change: {plan}"
    );
    assert_eq!(
        admin.revision().await.unwrap(),
        rev0,
        "RevisionAdvanced: plan committed"
    );

    // ── B04 RetryAppliesOnce: same key, same request -> same revision, nothing new ──
    let rev1 = admin
        .apply(&bp, None, Some("t3-key-1"))
        .await
        .expect("apply");
    assert!(rev1 > rev0);
    let replay = admin
        .apply(&bp, None, Some("t3-key-1"))
        .await
        .expect("replay");
    assert_eq!(
        replay, rev1,
        "RetryAppliesOnce: a retried key returned another revision"
    );
    assert_eq!(admin.revision().await.unwrap(), rev1);
    let mut other = bp.clone();
    other.apps[0].pods[0].replicas = 5;
    let r = admin.apply(&other, None, Some("t3-key-1")).await;
    assert_eq!(
        code(&r),
        Some(ErrorCode::Conflict),
        "same key, other body: {r:?}"
    );

    // ── B05 IdenticalApplyAddsNoRevision ──
    let same = admin.apply(&bp, None, None).await.expect("identical apply");
    assert_eq!(same, rev1, "IdenticalApplyAddsNoRevision");
    assert_eq!(admin.revision().await.unwrap(), rev1);

    // ── B02 G20_NoLostUpdate: two applies on one expected revision, exactly one wins ──
    let mut a = bp.clone();
    a.apps[0].pods[0].image = "shop/api:2".into();
    let mut b = bp.clone();
    b.apps[0].pods[0].image = "shop/api:3".into();
    let (ra, rb) = tokio::join!(
        admin.apply(&a, Some(rev1), None),
        admin.apply(&b, Some(rev1), None)
    );
    let oks = [ra.is_ok(), rb.is_ok()].iter().filter(|x| **x).count();
    assert_eq!(oks, 1, "G20_NoLostUpdate: {ra:?} {rb:?}");
    let loser = if ra.is_ok() { &rb } else { &ra };
    assert_eq!(code(loser), Some(ErrorCode::Conflict));
    let rev2 = admin.revision().await.unwrap();
    bp = if ra.is_ok() { a } else { b };
    // A rollback carries If-Match too (design bug 1): a stale one is rejected.
    let r = admin.rollback(rev1, Some(rev1)).await;
    assert_eq!(
        code(&r),
        Some(ErrorCode::Conflict),
        "stale rollback accepted: {r:?}"
    );
    assert_eq!(admin.revision().await.unwrap(), rev2);

    // ── B03 AppliedAtomically: a scale racing an apply never undoes the apply ──
    let mut img4 = bp.clone();
    img4.apps[0].pods[0].image = "shop/api:4".into();
    let (r_apply, r_scale) = tokio::join!(
        admin.apply(&img4, None, None),
        admin.scale("shop", "api", 3)
    );
    r_apply.expect("apply during scale");
    r_scale.expect("scale during apply");
    let now = admin.blueprint().await.unwrap();
    let api = pod_spec(&now, "shop", "api");
    assert_eq!(
        api.image, "shop/api:4",
        "AppliedAtomically: the scale reverted the image"
    );
    assert!(
        api.replicas == 3 || api.replicas == 2,
        "replicas {}",
        api.replicas
    );
    bp = now.clone();

    // ── B06 NoPruneWithoutFlag / NoVolumeDeleteWithoutFlag ──
    let mut with_extra = bp.clone();
    let mut extra = app("extra", &[("w", "extra/w:1", 1, unit, "16Mi")]);
    extra.volumes.push(Volume {
        name: "data".into(),
        kind: VolumeType::Persistent,
        retain: true,
        ..Default::default()
    });
    with_extra.apps.push(extra);
    admin
        .apply(&with_extra, None, None)
        .await
        .expect("apply extra");
    let r = admin
        .apply(&bp, None, None)
        .await
        .expect("apply without extra, no prune");
    let got = admin.blueprint().await.unwrap();
    assert!(
        got.apps.iter().any(|a| a.name == "extra"),
        "NoPruneWithoutFlag: an omitted app was deleted without prune (rev {r})"
    );
    admin
        .apply_prune(&bp, None, None, true)
        .await
        .expect("apply with prune");
    let got = admin.blueprint().await.unwrap();
    let extra_left = got.apps.iter().find(|a| a.name == "extra");
    let volume_left = extra_left.is_some_and(|a| a.volumes.iter().any(|v| v.name == "data"))
        || got.volumes.iter().any(|v| v.name == "data");
    assert!(
        volume_left,
        "NoVolumeDeleteWithoutFlag: prune deleted a retained volume"
    );
    assert!(
        extra_left.map_or(true, |a| a.pods.is_empty()),
        "prune kept an omitted pod"
    );

    // ── B07 HistoryAppendOnly: rollback commits a new revision with the old content ──
    let hist_before = admin.history().await.expect("history");
    let cur = admin.revision().await.unwrap();
    let rb_rev = admin.rollback(rev1, Some(cur)).await.expect("rollback");
    assert!(
        rb_rev > cur,
        "HistoryAppendOnly: rollback moved the pointer back"
    );
    let hist_after = admin.history().await.unwrap();
    assert_eq!(hist_after.len(), hist_before.len() + 1);
    for old in &hist_before {
        assert!(hist_after.contains(old), "HistoryAppendOnly: {old} changed");
    }
    let rolled = admin.blueprint().await.unwrap();
    assert_eq!(pod_spec(&rolled, "shop", "api").image, "shop/api:1");

    // ── scheduling strategies (G05 after each commit) ──
    let mut packed = app("packed", &[("p", "img/p:1", 3, unit, "16Mi")]);
    packed.placement.strategy = Strategy::Pack;
    let mut spread = app("spread", &[("s", "img/s:1", 3, unit, "16Mi")]);
    spread.placement.strategy = Strategy::Spread;
    let mut distinct = app("distinct", &[("d", "img/d:1", 3, unit / 2.0, "16Mi")]);
    distinct.placement.strategy = Strategy::Pack;
    distinct.placement.distinct_machines = true;
    let mut selected = app("selected", &[("z", "img/z:1", 2, unit / 4.0, "16Mi")]);
    let mut zone_b = Labels::new();
    zone_b.insert("zone".into(), "b".into());
    selected.placement.selector = Some(MachineSelector {
        labels: zone_b,
        architecture: None,
    });
    let mut celled = app("celled", &[("e", "img/e:1", 2, unit / 4.0, "16Mi")]);
    celled.placement.cells = Some(vec!["east".into()]);
    let sched = Blueprint {
        cells: vec![Cell {
            name: "east".into(),
            labels: Labels::new(),
        }],
        apps: vec![packed, spread, distinct, selected, celled],
        ..Default::default()
    };
    let cur = admin.revision().await.unwrap();
    admin
        .apply_prune(&sched, Some(cur), None, true)
        .await
        .expect("apply scheduling blueprint");
    let placed = all_placed(&admin, 13).await;
    check_capacity_and_isolation(&placed);
    let set = |v: Vec<MachineId>| v.into_iter().collect::<BTreeSet<_>>();
    // 1.1.0 always spreads (DECISIONS 17): `Strategy::Pack` no longer packs the pods of one app
    // onto one machine; three pods of one app land on three machines, like a spread app.
    assert_eq!(
        set(machines_of(&placed, "packed", "p")).len(),
        3,
        "1.1.0 spreads an app's pods over machines even when 1.0.0 asked for pack"
    );
    assert_eq!(
        set(machines_of(&placed, "spread", "s")).len(),
        3,
        "spread doubled up"
    );
    assert_eq!(
        set(machines_of(&placed, "distinct", "d")).len(),
        3,
        "distinct_machines doubled up"
    );
    let zone_b_machine = c.nodes[1].id();
    assert!(
        machines_of(&placed, "selected", "z")
            .iter()
            .all(|m| *m == zone_b_machine),
        "selector ignored"
    );
    let east: BTreeSet<_> = [c.nodes[3].id(), c.nodes[4].id()].into();
    assert!(
        machines_of(&placed, "celled", "e")
            .iter()
            .all(|m| east.contains(m)),
        "cells ignored"
    );

    // ── isolation (G06) ──
    let filler = app("filler", &[("f", "img/f:1", 2, unit / 4.0, "16Mi")]);
    let mut isoapp = app("isoapp", &[("a", "img/a:1", 2, unit / 4.0, "16Mi")]);
    isoapp.placement.isolation = Isolation::App;
    let mut isopod = app(
        "isopod",
        &[
            ("solo", "img/solo:1", 1, unit / 4.0, "16Mi"),
            ("peer", "img/peer:1", 1, unit / 4.0, "16Mi"),
        ],
    );
    isopod.pods[0].placement = Some(nabedra_container_apps::types::Placement {
        isolation: Isolation::Pod,
        ..Default::default()
    });
    let iso = Blueprint {
        apps: vec![filler, isoapp, isopod],
        ..Default::default()
    };
    let cur = admin.revision().await.unwrap();
    admin
        .apply_prune(&iso, Some(cur), None, true)
        .await
        .expect("apply isolation blueprint");
    let placed = wait_until(LONG, "old apps released, isolation apps placed", || {
        let admin = admin.clone();
        async move {
            let c = read_committed(&admin).await.ok()?;
            let placed: usize = c
                .instances
                .values()
                .map(|l| l.iter().filter(|i| i.machine.is_some()).count())
                .sum();
            let total: usize = c.instances.values().map(|l| l.len()).sum();
            (placed == 6 && total == 6).then_some(c)
        }
    })
    .await;
    check_capacity_and_isolation(&placed);

    // ── unschedulable: stays pending, one capacity.needed, one capacity request ──
    let cursor = admin
        .events(0, &[])
        .await
        .unwrap()
        .last()
        .map(|e| e.seq)
        .unwrap_or(0);
    let mut big = iso.clone();
    big.apps.push(app(
        "huge",
        &[("h", "img/h:1", 1, unit * 4.0 * 100.0, "16Mi")],
    ));
    big.autoscaling.push(MachineAutoscaling {
        name: "pool".into(),
        min_machines: 0,
        max_machines: 10,
        on_expand: Some(Webhook {
            name: "expand".into(),
            url: "http://127.0.0.1:9/expand".into(),
            ..Default::default()
        }),
        ..Default::default()
    });
    let cur = admin.revision().await.unwrap();
    admin
        .apply(&big, Some(cur), None)
        .await
        .expect("apply huge");
    wait_for(LONG, "capacity.needed for the pending huge/h/0", || {
        let admin = admin.clone();
        async move {
            admin
                .events(cursor, &[event_type::CAPACITY_NEEDED])
                .await
                .map(|e| !e.is_empty())
                .unwrap_or(false)
        }
    })
    .await;
    // Many scheduler and capacity passes later, still one of each.
    tokio::time::sleep(Duration::from_secs(3)).await;
    let ev = admin.events(cursor, &[]).await.unwrap();
    hold(
        "OneCapacityEventPerShortage",
        OneCapacityEventPerShortage(&ev, 1),
    );
    let requested = ev
        .iter()
        .filter(|e| e.event_type == event_type::CAPACITY_REQUESTED)
        .count();
    assert_eq!(
        requested, 1,
        "G18_NoDuplicateRequest: {requested} capacity requests"
    );
    let huge = admin.instances("huge", "h").await.unwrap();
    assert!(
        huge.iter().all(|i| i.machine.is_none()),
        "an instance no machine has room for was placed: {huge:?}"
    );
    let placed = read_committed(&admin).await.unwrap();
    check_capacity_and_isolation(&placed);

    c.shutdown_all().await;
}
