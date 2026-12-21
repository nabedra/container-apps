//! The admin SAN input check of `nca init` (`auth::admin_cert::normalize_sans`), moved from the
//! `/v2` auth suite when that suite was removed: it needs no `/v2` route and no cluster start, only
//! the product's `cluster::init` on one started node (test id 49, `docs/api/v2.md` §3.4).
//!
//! Run: `cg test --locked --features integration-faults,legacy-v1 --test admin_cert_sans`.

mod support;

use support::Cluster;
use support::v2_auth::lock;

/// `nca init` options of node `idx` with these cluster-wide admin SANs.
fn init_options(
    c: &Cluster,
    idx: usize,
    admin_sans: &[&str],
) -> nabedra_container_apps::cluster::InitOptions {
    nabedra_container_apps::cluster::InitOptions {
        name: format!("t{}", c.test_id),
        advertise: c.nodes[idx].advertise(),
        pod_cidr: "100.64.0.0/10".parse().expect("cidr"),
        machine_prefix: 24,
        restore: None,
        restore_authority: None,
        admin_sans: admin_sans.iter().map(|s| s.to_string()).collect(),
        reserve: Default::default(),
    }
}

/// EDGE-011-style input check for `--admin-san` (v2.md §3.4): `nca init` refuses a name that
/// is not an IP address or a lowercase RFC 1123 name, a wildcard that is not the whole
/// left-most label of a name with two more labels, an unspecified address and an empty name,
/// and enrols nothing (the same node then initialises with a valid one). Control: the valid
/// list (including an upper-case name and a bracketed IPv6 address) is accepted.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn admin_cert_invalid_admin_sans_are_refused_at_init() {
    let _g = lock(&[49]).await;
    let mut c = Cluster::new(49).await;
    c.add_node(Default::default()).await;
    c.start(0).await;
    let bad = [
        "bad_name!",
        "*.com",
        "a.*.example.com",
        "*a.example.com",
        "0.0.0.0",
        "::",
        "",
        "-a.example.com",
        "a..example.com",
        "has space.example.com",
    ];
    for san in bad {
        let opts = init_options(&c, 0, &["ok.example.com", san]);
        let node = c.nodes[0].node.as_ref().expect("up");
        let e = nabedra_container_apps::cluster::init(node, opts)
            .await
            .expect_err(&format!("{san:?} must be refused"));
        assert!(
            e.to_string().to_lowercase().contains("san"),
            "{san:?}: the message names the admin SAN: {e}"
        );
    }
    // Nothing was initialised by the refusals.
    let node = c.nodes[0].node.as_ref().expect("up");
    let ok = init_options(
        &c,
        0,
        &[
            "NCA.Example.COM",
            "10.1.2.3",
            "[2001:db8::1]",
            "*.apps.example.com",
        ],
    );
    let res = nabedra_container_apps::cluster::init(node, ok)
        .await
        .expect("a valid list is accepted after the refusals");
    c.nodes[0].machine = Some(res.machine);
    c.shutdown_all().await;
}
