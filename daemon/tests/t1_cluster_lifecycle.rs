//! T1 `cluster_lifecycle` (plan, Tests): init, two joins (expired and reused tokens
//! rejected, repeated join keeps one identity), three voters, kill the init machine, new
//! leader keeps committed state and serves the API, restart rejoins, leave replaces a voter,
//! backup then restore into a fresh cluster. Folded in from the independent read: the voters'
//! state databases are compared at the end (`apply` is deterministic).
//! Guarantees: G02 G03 G09 G21.

mod support;

use nabedra_container_apps::ErrorCode;
use nabedra_container_apps::cluster::InitOptions;
use nabedra_container_apps::types::*;
use std::time::Duration;
use support::*;

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cluster_lifecycle() {
    let mut c = Cluster::new(1).await;
    for _ in 0..5 {
        c.add_node(NodeOpts::default()).await;
    }

    // ── init ──
    let init = c.init(0).await;
    assert_eq!(init.machine, c.nodes[0].id());
    let st = c.admin_of(0).status().await.expect("status after init");
    assert_eq!(st.voters, vec![init.machine], "one voter after init");

    // ── an expired join token is rejected (M04 NoJoinWithoutValidToken) ──
    let expired = c.join_token(Some("1s"), Some(5)).await;
    tokio::time::sleep(Duration::from_millis(1_500)).await; // let the token's TTL pass
    let r = tokio::time::timeout(SHORT, c.try_join(1, 0, &expired))
        .await
        .expect("a join with an expired token must be answered, not retried forever");
    assert!(
        matches!(
            code(&r),
            Some(ErrorCode::Unauthenticated | ErrorCode::Forbidden)
        ),
        "expired join token accepted: {r:?}"
    );
    assert_eq!(
        c.admin_of(0).machines().await.unwrap().len(),
        1,
        "a rejected join leaves no machine record"
    );

    // ── a single-use token: first join, retry with the same install_id, reuse elsewhere ──
    let once = c
        .admin_of(0)
        .create_token("join-control-plane", Some("10m"), Some(1))
        .await
        .expect("issue a control-plane join token for node 1")
        .1;
    // Older enrolled machines used rcgen's P-384 default. Exercise that key through
    // the normal CSR and restart path, then require gossip in both directions.
    let previous_key = rcgen::KeyPair::generate_for(&rcgen::PKCS_ECDSA_P384_SHA384).unwrap();
    c.nodes[1]
        .node
        .as_ref()
        .unwrap()
        .local
        .put("key.pem", previous_key.serialize_pem().as_bytes())
        .unwrap();
    let id1 = c.try_join(1, 0, &once).await.expect("join node 1");
    // G21_OneIdentityPerInstall: a retry of the same install_id with the now spent token
    // returns the same identity (rule "Join").
    let again = c.try_join(1, 0, &once).await.expect("retry join node 1");
    assert_eq!(
        id1, again,
        "G21_OneIdentityPerInstall: retry changed the identity"
    );
    // TokenUsesBounded: another machine cannot spend it again.
    let reuse = tokio::time::timeout(SHORT, c.try_join(2, 0, &once))
        .await
        .expect("a join with a spent token must be answered");
    assert!(
        matches!(
            code(&reuse),
            Some(ErrorCode::Unauthenticated | ErrorCode::Forbidden)
        ),
        "reused single-use token accepted: {reuse:?}"
    );
    c.restart(1).await;
    c.wait_joined(id1).await;
    wait_for(
        LONG,
        "P-256 and P-384 machines accept each other's signed gossip",
        || async {
            use nabedra_container_apps::swim::Liveness;
            c.nodes[0].cluster().swim.liveness(id1) == Some(Liveness::Alive)
                && c.nodes[1].cluster().swim.liveness(init.machine) == Some(Liveness::Alive)
        },
    )
    .await;
    let id2 = c.join(2).await;
    assert_ne!(id1, id2);

    // Blocks are disjoint (M02 BlocksDisjoint).
    let ms = c.admin_of(0).machines().await.unwrap();
    let blocks: std::collections::BTreeSet<_> = ms.iter().map(|m| m.block).collect();
    assert_eq!(blocks.len(), ms.len(), "BlocksDisjoint: {ms:?}");
    for m in &ms {
        assert_eq!(
            ms.iter().filter(|o| o.install_id == m.install_id).count(),
            1,
            "G21_OneIdentityPerInstall: install {} registered twice",
            m.install_id
        );
    }

    // ── three voters (G09) ──
    let voters = c.wait_voters(3).await;
    assert!(voters.contains(&init.machine) && voters.contains(&id1) && voters.contains(&id2));

    // Some committed state to keep: a blueprint and a secret.
    let admin = c.admin().await;
    admin
        .set_secret("db-password", "t1-secret-value")
        .await
        .expect("set secret");
    let mut web = app("web", &[("front", "nginx:1", 2, 0.1, "64Mi")]);
    web.secrets
        .insert("DB_PASSWORD".into(), "db-password".into());
    let bp = Blueprint {
        apps: vec![web],
        ..Default::default()
    };
    let rev = admin.apply(&bp, None, None).await.expect("apply");
    let committed_bp = admin.blueprint().await.expect("blueprint");

    // A standby for the voter replacement below.
    let id3 = c.join(3).await;
    wait_for(LONG, "node 3 is a standby or voter", || {
        let a = c.admin_of(0);
        async move { a.status().await.map(|s| s.machines >= 4).unwrap_or(false) }
    })
    .await;

    // ── kill the init machine: a new leader keeps committed state and serves (G02, G03) ──
    c.kill(0).await;
    let leader = c.leader().await;
    assert_ne!(leader, 0, "the dead init machine cannot lead");
    let a1 = c.admin_of(1);
    let st = wait_until(LONG, "node 1 answers with a leader", || {
        let a = a1.clone();
        async move { a.status().await.ok().filter(|s| s.leader.is_some()) }
    })
    .await;
    assert_eq!(
        st.revision, rev,
        "G03: the new leader lost the committed revision"
    );
    assert_eq!(
        a1.blueprint().await.expect("blueprint from survivor"),
        committed_bp,
        "G03: committed blueprint changed across the leader change"
    );
    // G02: no machine is privileged; the cluster still accepts writes without it.
    let mut bp2 = bp.clone();
    bp2.apps[0].pods[0].replicas = 3;
    let rev2 = wait_until(LONG, "a write commits without the init machine", || {
        let a = a1.clone();
        let bp2 = bp2.clone();
        async move { a.apply(&bp2, Some(rev), Some("t1-after-kill")).await.ok() }
    })
    .await;
    assert!(rev2 > rev);
    assert_eq!(
        c.voters().await.len(),
        3,
        "G09: voters changed because one is down"
    );

    // ── restart rejoins ──
    c.start(0).await;
    c.wait_serving(0).await;
    wait_for(LONG, "the init machine caught up after restart", || {
        let a = c.admin_of(0);
        async move {
            a.status()
                .await
                .map(|s| s.revision == rev2)
                .unwrap_or(false)
        }
    })
    .await;
    c.wait_joined(init.machine).await;

    // ── leave replaces a voter (rule "Voters": the standby is promoted first) ──
    let before = c.voters().await;
    let leaving = id1;
    assert!(before.contains(&leaving));
    c.admin_of(0)
        .machine_action(leaving, "leave", serde_json::json!({ "force": false }))
        .await
        .expect("leave");
    let admin0 = c.admin_of(0);
    let after = wait_until(LONG, "the leaving voter is replaced", || {
        let a = admin0.clone();
        async move {
            let s = a.status().await.ok()?;
            // G09_QuorumPreserved at every observed step: never fewer than three voters.
            assert!(
                s.voters.len() >= 3,
                "G09_QuorumPreserved: voters {:?}",
                s.voters
            );
            (!s.voters.contains(&leaving) && s.voters.len() == 3).then_some(s.voters)
        }
    })
    .await;
    assert!(
        after.contains(&id3),
        "the standby was not promoted: {after:?}"
    );
    wait_for(LONG, "the left machine is removed", || {
        let a = admin0.clone();
        async move {
            a.machines()
                .await
                .map(|ms| ms.iter().all(|m| m.id != leaving))
                .unwrap_or(false)
        }
    })
    .await;
    c.kill(1).await;

    // ── the voters' state databases are identical (apply is deterministic) ──
    let voter_nodes: Vec<usize> = after.iter().filter_map(|v| c.idx_of(*v)).collect();
    assert_eq!(voter_nodes.len(), 3);
    let paths: Vec<_> = voter_nodes
        .iter()
        .map(|i| c.nodes[*i].cfg.state_db())
        .collect();
    wait_for(LONG, "the three voters' state.db are identical", || {
        let paths = paths.clone();
        async move {
            let applied: Vec<_> = paths.iter().map(|p| db::applied(p)).collect();
            if applied.iter().any(|a| a.is_none() || *a != applied[0]) {
                return false;
            }
            let dumps: Vec<_> = paths.iter().map(|p| db::dump(p).ok()).collect();
            dumps.iter().all(|d| d.is_some() && *d == dumps[0])
        }
    })
    .await;

    // ── backup, then restore into a fresh cluster (G03) ──
    let backup = c.tmp.path().join("backup.nca");
    let leader = c.leader().await;
    nabedra_container_apps::cluster::backup(c.nodes[leader].cluster(), &backup)
        .await
        .expect("backup");
    let restore_authority = support::cluster::restore_authority(
        c.nodes[leader].cluster(),
        c.tmp.path().join("current-authority.json"),
    )
    .await;
    let final_bp = c.admin_of(leader).blueprint().await.unwrap();
    let final_rev = c.admin_of(leader).revision().await.unwrap();
    // The source cluster is stopped first: the restored one has the same identity.
    c.shutdown_all().await;

    let mut r = Cluster::new(11).await;
    r.add_node(NodeOpts::default()).await;
    let restored = r
        .init_with(
            0,
            InitOptions {
                name: "t1-restored".into(),
                advertise: r.nodes[0].advertise(),
                pod_cidr: "100.64.0.0/10".parse().unwrap(),
                machine_prefix: 24,
                restore: Some(backup.clone()),
                restore_authority: Some(restore_authority),
                admin_sans: Vec::new(),
                reserve: Default::default(),
            },
        )
        .await;
    assert_eq!(
        restored.cluster_id, init.cluster_id,
        "a restore keeps the cluster id"
    );
    assert_ne!(
        restored.ca_fingerprint, init.ca_fingerprint,
        "a restore creates fresh signing trust"
    );
    let ra = r.admin_of(0);
    assert_eq!(ra.blueprint().await.expect("restored blueprint"), final_bp);
    assert_eq!(ra.revision().await.unwrap(), final_rev);
    assert_eq!(
        r.voters().await.len(),
        1,
        "a restore starts a fresh one-voter group"
    );
    let secrets = ra.list_all("/v1/secrets").await.expect("secrets");
    assert!(
        secrets
            .iter()
            .any(|s| s.to_string().contains("db-password")),
        "the restored cluster lost its secret: {secrets:?}"
    );
    r.shutdown_all().await;
}
