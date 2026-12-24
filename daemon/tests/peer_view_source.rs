use nabedra_container_apps::machine::view::build_view;
use nabedra_container_apps::state::StateStore;
use nabedra_container_apps::types::{
    App, ClusterSettings, MachineId, MachineInfo, Pod, Route, View,
};
use rusqlite::{Connection, params};
use std::collections::BTreeMap;

const APP: &str = "private";
const POD: &str = "consumer";
const SECRET: &str = "private-secret";
const FIRST: MachineId = MachineId(1);
const SECOND: MachineId = MachineId(2);

fn seed(conn: &Connection) {
    let settings = ClusterSettings {
        id: uuid::Uuid::new_v4(),
        name: "view-source".into(),
        pod_cidr: "10.44.0.0/16".parse().unwrap(),
        machine_prefix: 24,
    };
    conn.execute(
        "INSERT INTO resource VALUES ('cluster', '', 'cluster', ?1, 0, 1)",
        [serde_json::to_string(&settings).unwrap()],
    )
    .unwrap();
    conn.execute("INSERT INTO applied VALUES (1, 1)", [])
        .unwrap();
    for machine in [FIRST, SECOND] {
        let info = MachineInfo {
            hostname: format!("peer-{}", machine.0),
            addresses: vec![],
            advertise: format!("127.0.0.{}:7400", machine.0).parse().unwrap(),
            architecture: "x86_64".into(),
            operating_system: "linux".into(),
            daemon_version: "test".into(),
            capacity: Default::default(),
            allocatable: Default::default(),
            facts: Default::default(),
            reserve: Default::default(),
            labels: BTreeMap::new(),
            cell: None,
            ingress: false,
        };
        conn.execute(
            "INSERT INTO machine (id, install_id, info, state, joined, block, changed_at)
             VALUES (?1, ?2, ?3, 'active', 1, ?4, 1)",
            params![
                machine.to_string(),
                uuid::Uuid::new_v4().to_string(),
                serde_json::to_string(&info).unwrap(),
                format!("10.44.{}.0/24", machine.0),
            ],
        )
        .unwrap();
    }
}

fn assign(conn: &mut Connection, machine: Option<MachineId>, revision: i64) {
    let tx = conn.transaction().unwrap();
    let instance = format!("{APP}/{POD}/0");
    if let Some(machine) = machine {
        let tag = format!("fixture-{revision}");
        let app = App {
            name: APP.into(),
            env: BTreeMap::from([("MARKER".into(), tag.clone())]),
            secrets: BTreeMap::from([("PRIVATE".into(), SECRET.into())]),
            ..App::default()
        };
        let pod = Pod {
            name: POD.into(),
            image: tag,
            replicas: 1,
            ..Pod::default()
        };
        tx.execute(
            "INSERT OR REPLACE INTO resource VALUES ('app', '', ?1, ?2, 1, 1)",
            params![APP, serde_json::to_string(&app).unwrap()],
        )
        .unwrap();
        tx.execute(
            "INSERT OR REPLACE INTO resource VALUES ('pod', ?1, ?2, ?3, 1, 1)",
            params![APP, POD, serde_json::to_string(&pod).unwrap()],
        )
        .unwrap();
        tx.execute(
            "INSERT OR REPLACE INTO allocation VALUES
             (?1, ?2, 1, 'active', 'ready', 0, 0, 'sha256:abc', 1, ?3, 1)",
            params![
                instance,
                machine.to_string(),
                format!("10.44.{}.2", machine.0)
            ],
        )
        .unwrap();
    } else {
        tx.execute(
            "DELETE FROM resource WHERE app=?1 OR (kind='app' AND name=?1)",
            [APP],
        )
        .unwrap();
        tx.execute("DELETE FROM allocation WHERE instance=?1", [instance])
            .unwrap();
    }
    tx.commit().unwrap();
}

fn check_view(view: &View) -> Option<&str> {
    let alloc = view.allocations.first();
    // Secret values no longer travel in the view (`secrets` stays empty since "Encrypt the
    // overlay and isolate worker trust"): a worker gets them on its authenticated session,
    // per allocation. What the view carries is the app's secret references, which belong to
    // the same app row as the environment and must follow the same allocation snapshot.
    assert!(view.secrets.is_empty());
    if let Some(alloc) = alloc {
        assert_eq!(
            alloc.app_secrets.get("PRIVATE").map(String::as_str),
            Some(SECRET)
        );
    }
    alloc.map(|alloc| {
        assert_eq!(alloc.record.machine, view.machine);
        assert_eq!(alloc.app_env.get("MARKER"), Some(&alloc.pod.image));
        alloc.pod.image.as_str()
    })
}

#[test]
fn private_view_sections_follow_one_allocation_snapshot() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("state.db");
    let store = StateStore::open(&path).unwrap();
    let mut writer = Connection::open(&path).unwrap();
    seed(&writer);
    writer
        .execute(
            "INSERT INTO secret VALUES (?1, X'1729', 7, zeroblob(32), 1)",
            [SECRET],
        )
        .unwrap();
    assign(&mut writer, Some(FIRST), 1);
    let old = dir.path().join("old.db");
    store.vacuum_into(&old).unwrap();
    let state = store.reader();
    assert_eq!(
        check_view(&build_view(&state, FIRST).unwrap()),
        Some("fixture-1")
    );

    let start = std::sync::Barrier::new(2);
    std::thread::scope(|scope| {
        let start = &start;
        let writer = &mut writer;
        scope.spawn(move || {
            start.wait();
            for revision in 2..80 {
                let machine = [Some(FIRST), Some(SECOND), None][(revision % 3) as usize];
                assign(writer, machine, revision);
            }
        });
        start.wait();
        for _ in 0..250 {
            check_view(&build_view(&state, FIRST).unwrap());
            check_view(&build_view(&state, SECOND).unwrap());
        }
    });

    assign(&mut writer, Some(SECOND), 80);
    let other = dir.path().join("other.db");
    store.vacuum_into(&other).unwrap();
    // Both images deliberately have the same applied index and resource versions.
    // Installing an image must replace the source of the private section.
    store.install(&other).unwrap();
    assert_eq!(check_view(&build_view(&state, FIRST).unwrap()), None);
    assert_eq!(
        check_view(&build_view(&state, SECOND).unwrap()),
        Some("fixture-80")
    );
    store.install(&old).unwrap();
    assert_eq!(
        check_view(&build_view(&state, FIRST).unwrap()),
        Some("fixture-1")
    );
    assert_eq!(check_view(&build_view(&state, SECOND).unwrap()), None);
}

/// A machine that is not ingress receives the routes of its own apps (its policy admits the
/// ingress proxies to their pods) and no other route.
#[test]
fn a_member_view_carries_the_routes_of_its_own_apps() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("state.db");
    let store = StateStore::open(&path).unwrap();
    let mut writer = Connection::open(&path).unwrap();
    seed(&writer);
    assign(&mut writer, Some(FIRST), 1);
    let route = Route {
        name: "web".into(),
        domain: "web.example.com".into(),
        target: format!("{POD}:8080"),
        ..Route::default()
    };
    writer
        .execute(
            "INSERT INTO resource VALUES ('route', ?1, 'web', ?2, 1, 1)",
            params![APP, serde_json::to_string(&route).unwrap()],
        )
        .unwrap();
    let state = store.reader();
    let first = build_view(&state, FIRST).unwrap();
    assert_eq!(
        first.routes,
        vec![Route {
            app: Some(APP.into()),
            ..route
        }]
    );
    // Negative control: the other machine runs no pod of the app.
    assert!(build_view(&state, SECOND).unwrap().routes.is_empty());
}
