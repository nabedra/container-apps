use nabedra_container_apps::{net, types::*};
use std::hint::black_box;
use std::net::Ipv4Addr;
use std::time::Instant;

fn fixture() -> View {
    let machine = MachineId(1);
    let endpoints: Vec<_> = (0..5_000)
        .map(|index| Endpoint {
            instance: InstanceId {
                app: format!("app{}", index / 500),
                pod: format!("pod{}", index / 100 % 5),
                ordinal: index % 100,
            },
            machine: MachineId(u64::from(index % 200 + 1)),
            ip: Ipv4Addr::new(10, 4, (index % 200) as u8, (index / 200 + 2) as u8),
            ready: index % 3 == 0,
            ports: vec![80],
        })
        .collect();
    let allocations = endpoints
        .iter()
        .filter(|endpoint| endpoint.machine == machine)
        .map(|endpoint| ViewAllocation {
            record: AllocationRecord {
                instance: endpoint.instance.clone(),
                machine,
                generation: 1,
                state: AllocationState::Active,
                status: CommittedStatus::Ready,
                cpu_milli: 10,
                memory_bytes: 4096,
                digest: ImageDigest("sha256:fixture".into()),
                ip: endpoint.ip,
                changed_at: 4,
                allocated_at: 3,
            },
            app_env: Default::default(),
            app_secrets: Default::default(),
            pod: Pod::default(),
            volumes: Vec::new(),
            secret_versions: Default::default(),
            image_auth: None,
            job: None,
        })
        .collect();
    View {
        machine,
        cursor: 9,
        settings: ClusterSettings {
            id: uuid::Uuid::nil(),
            name: "policy-fixture".into(),
            pod_cidr: "10.4.0.0/16".parse().unwrap(),
            machine_prefix: 24,
        },
        record: MachineRecord {
            id: machine,
            install_id: uuid::Uuid::nil(),
            info: MachineInfo {
                hostname: "worker".into(),
                addresses: Vec::new(),
                advertise: "127.0.0.1:7400".parse().unwrap(),
                architecture: "amd64".into(),
                operating_system: "linux".into(),
                daemon_version: "fixture".into(),
                capacity: Quantity::default(),
                allocatable: Quantity::default(),
                facts: Default::default(),
                reserve: Default::default(),
                labels: Default::default(),
                cell: None,
                ingress: false,
            },
            state: OperationalState::Active,
            reachable: true,
            joined: true,
            token: None,
            block: "10.4.0.0/24".parse().unwrap(),
            changed_at: 8,
        },
        allocations,
        secrets: Vec::new(),
        endpoints,
        connections: Vec::new(),
        routes: Vec::new(),
        peers: Vec::new(),
        prepull: Vec::new(),
        volumes_v2: Vec::new(),
        certificates: Vec::new(),
        extra: Default::default(),
        endpoints_at: 9,
        endpoints_digest: 0,
        sections_hash: 0,
        reach_hash: 0,
    }
}

fn connection(source: &str, target: &str, bidirectional: bool) -> Connection {
    Connection {
        source: source.into(),
        target: target.into(),
        ports: vec![443, 0, 80, 443],
        protocol: Protocol::Tcp,
        bidirectional,
        ..Connection::default()
    }
}

/// The bytes the golden fingerprint covers: `pod_cidr`, `block` and `allow`, in the order the
/// pre-index helper serialized them. 1.1.0 added the `imds` list (handler-run addresses) to
/// `PolicySet`; this fixture has no handler run, so it must be empty and is left out of the
/// bytes, which keeps the guard (the indexed helper yields the old helper's rules byte for byte).
fn digest_bytes(policy: &PolicySet) -> Vec<u8> {
    #[derive(serde::Serialize)]
    struct WithoutImds<'a, C, A> {
        pod_cidr: &'a C,
        block: &'a C,
        allow: &'a A,
    }
    assert!(
        policy.imds.is_empty(),
        "no handler run in the fixture, so no metadata-service address"
    );
    serde_json::to_vec(&WithoutImds {
        pod_cidr: &policy.pod_cidr,
        block: &policy.block,
        allow: &policy.allow,
    })
    .unwrap()
}

#[test]
fn materializes_stable_default_deny_policy_at_fleet_size() {
    let mut view = fixture();
    let mut output = ring::digest::Context::new(&ring::digest::SHA256);
    let isolated = net::policy_from_view(&view);
    // Each app with a local address gets one rule per protocol and no cross-app rule.
    assert_eq!(isolated.allow.len(), 20);
    assert!(isolated.allow.iter().all(|rule| rule.ports.is_empty()));
    output.update(&digest_bytes(&isolated));

    view.connections = vec![
        connection(" app0/pod0 ", "app2/pod0", true),
        connection("app0/pod0", "app2/pod0", true),
        connection("app2", "app3", false),
        connection("app0/", "app1", true),
        connection("", "app1", true),
        connection("app0", "app1/missing", true),
    ];
    let policy = net::policy_from_view(&view);
    assert_eq!(policy.allow.len(), 23);
    assert_eq!(policy.allow[20].ports, [80, 443]);
    assert!(policy.allow[20].from.contains(&Ipv4Addr::new(10, 4, 0, 2)));
    assert!(policy.allow[20].to.contains(&Ipv4Addr::new(10, 4, 1, 7)));
    output.update(&digest_bytes(&policy));

    let removed = Ipv4Addr::new(10, 4, 1, 7);
    view.endpoints.retain(|endpoint| endpoint.ip != removed);
    let policy = net::policy_from_view(&view);
    assert!(policy.allow.iter().all(|rule| !rule.to.contains(&removed)));
    output.update(&digest_bytes(&policy));

    // A surge may list both generations with the same instance key. The locally hosted
    // address remains eligible as a source, and the final address wins as a destination.
    let original = view.endpoints[0].clone();
    let remote = Ipv4Addr::new(10, 4, 201, 50);
    view.endpoints.push(Endpoint {
        machine: MachineId(202),
        ip: remote,
        ..original.clone()
    });
    let policy = net::policy_from_view(&view);
    assert!(policy.allow[0].from.contains(&original.ip));
    assert!(!policy.allow[0].to.contains(&original.ip));
    assert!(policy.allow[0].to.contains(&remote));
    output.update(&digest_bytes(&policy));

    view.endpoints.rotate_right(1);
    view.record
        .info
        .labels
        .insert("ingress".into(), "true".into());
    let policy = net::policy_from_view(&view);
    assert!(policy.allow[0].to.contains(&original.ip));
    assert!(!policy.allow[0].to.contains(&remote));
    output.update(&digest_bytes(&policy));
    let fingerprint = hex::encode(output.finish());
    println!("policy fixture SHA-256={fingerprint}");
    // Recorded using the pre-index production helper with the same fixture.
    assert_eq!(
        fingerprint,
        "a85028b0f6522a7e545c53170f968f08feb52427e16fd8ed2dd47e99cfc5fa80"
    );
}

/// Whether `rules` hold a rule for `from` to `to` on `port` (0: a rule for every port).
fn admits(rules: &[PolicyRule], from: Ipv4Addr, to: Ipv4Addr, port: u16) -> bool {
    rules.iter().any(|rule| {
        rule.from.contains(&from)
            && rule.to.contains(&to)
            && (rule.ports.is_empty() || rule.ports.contains(&port))
    })
}

/// The receiving machine's half: a new flow from another machine to a local pod passes only
/// along a pair this machine's own view allows, whatever the sender's rules say.
#[test]
fn inbound_admits_only_what_this_view_allows() {
    let mut view = fixture();
    // app0: 10.4.0.2 is local, 10.4.1.2 (machine 2) remote. app1: 10.4.0.5 local, 10.4.1.5
    // remote. app2 to app3 over a connection.
    let (local0, remote0) = (Ipv4Addr::new(10, 4, 0, 2), Ipv4Addr::new(10, 4, 1, 2));
    let remote1 = Ipv4Addr::new(10, 4, 1, 5);
    let (local3, remote2) = (Ipv4Addr::new(10, 4, 0, 10), Ipv4Addr::new(10, 4, 1, 7));
    let policy = net::policy_from_view(&view);
    assert!(admits(&policy.inbound, remote0, local0, 9));
    assert!(!admits(&policy.inbound, remote1, local0, 9));
    assert!(!admits(&policy.inbound, remote2, local3, 80));
    assert!(
        policy
            .inbound
            .iter()
            .all(|rule| rule.to.iter().all(|ip| policy.block.contains(ip)))
    );

    view.connections = vec![connection("app2", "app3", false)];
    let policy = net::policy_from_view(&view);
    assert!(admits(&policy.inbound, remote2, local3, 80));
    assert!(!admits(&policy.inbound, remote2, local3, 81));
    assert!(!admits(
        &policy.inbound,
        Ipv4Addr::new(10, 4, 1, 10),
        local0,
        80
    ));
    let text = net::policy::render(&policy);
    let inbound = &text[text.find("chain inbound").unwrap()..text.find("chain forward").unwrap()];
    assert!(inbound.contains("10.4.1.7"));
    assert!(inbound.trim_end().ends_with("drop\n\t}"));
    assert!(text.contains("ip saddr != 10.4.0.0/24 ip daddr 10.4.0.0/24 jump inbound"));

    // The source's address is released and reused by another app: this machine's view no
    // longer lists it, so no inbound rule names it, whatever a stale sender still holds.
    view.endpoints.retain(|endpoint| endpoint.ip != remote2);
    let policy = net::policy_from_view(&view);
    assert!(!admits(&policy.inbound, remote2, local3, 80));
    assert!(admits(
        &policy.inbound,
        Ipv4Addr::new(10, 4, 2, 7),
        local3,
        80
    ));

    // An ingress proxy reaches a local pod of a route from its machine's bridge gateway.
    view.peers.push(PeerRoute {
        machine: MachineId(8),
        block: "10.4.7.0/24".parse().unwrap(),
        underlay: "192.0.2.8".parse().unwrap(),
        overlay: None,
    });
    view.routes.push(Route {
        name: "web".into(),
        app: Some("app0".into()),
        domain: "web.example.com".into(),
        target: "pod0:8080".into(),
        ..Route::default()
    });
    let policy = net::policy_from_view(&view);
    let proxy = Ipv4Addr::new(10, 4, 7, 1);
    assert!(admits(&policy.inbound, proxy, local0, 8080));
    assert!(!admits(&policy.inbound, proxy, local0, 8081));
    assert!(!admits(
        &policy.inbound,
        proxy,
        Ipv4Addr::new(10, 4, 0, 5),
        8080
    ));

    // A withdrawn local pod still running keeps its inbound grants until it is gone; it
    // opens nothing.
    let mut withdrawn = view.allocations[0].clone();
    withdrawn.record.state = AllocationState::Stopping;
    withdrawn.record.ip = Ipv4Addr::new(10, 4, 0, 250);
    view.allocations.push(withdrawn);
    let policy = net::policy_from_view(&view);
    let draining = Ipv4Addr::new(10, 4, 0, 250);
    assert!(admits(&policy.inbound, remote0, draining, 9));
    assert!(admits(&policy.inbound, proxy, draining, 8080));
    assert!(
        policy
            .allow
            .iter()
            .all(|rule| !rule.from.contains(&draining))
    );
}

#[test]
#[ignore = "isolated production-helper timing"]
fn fleet_policy_materialization_timing() {
    let mut view = fixture();
    for app in 0..10 {
        view.connections.push(connection(
            &format!("app{app}/pod0"),
            &format!("app{}/pod0", (app + 1) % 10),
            true,
        ));
    }
    for _ in 0..10 {
        black_box(net::policy_from_view(black_box(&view)));
    }
    let mut micros = Vec::new();
    for _ in 0..100 {
        let started = Instant::now();
        black_box(net::policy_from_view(black_box(&view)));
        micros.push(started.elapsed().as_micros());
    }
    micros.sort_unstable();
    println!(
        "policy fixture endpoints={} iterations={} p50_us={} p99_us={}",
        view.endpoints.len(),
        micros.len(),
        micros[49],
        micros[98]
    );
}
