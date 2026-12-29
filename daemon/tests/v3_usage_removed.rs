//! 1.2.3 removed surfaces: prices, costs and usage queries are gone (record VDEL-002 of
//! docs/testing/1.2.3/daemon/rubrics/removal.csv).
//!
//! Each test observes one or more sentences of the record and says which one in its assertion
//! messages (`[Sn]`). The sentences, in the order of the record's specification and pass
//! criteria:
//!
//! - S1  `cargo check --locked --all-targets` passes with no features and with
//!       `integration-faults` (not a test: recorded as commands in the evidence note)
//! - S2  a search of `daemon/src` and `sdk/python/src` for `PriceSheet`, `PriceRule`,
//!       `PriceBasis`, `CostRow`, `usage_retention_days`, `decl_prices` and `decimal::` finds no
//!       definition and no use; the decimal money code is gone
//! - S3  `GET`, `PUT` and `DELETE` on `/v3/prices`, `GET /v3/usage` and `POST /v3/usage:costs`
//!       answer 404
//! - S4  a deploy batch that holds a resource of kind `prices` is refused as `invalid` and
//!       changes nothing; the cluster setting `usage_retention_days` does not exist
//! - S5  `nca prices get` and `nca costs` exit nonzero as unknown commands; `nca usage` has no
//!       row listing
//! - S6  `import nabedra_container_apps` exposes none of `PriceSheet`, `Price` and `CostRow`,
//!       `Cluster` has no `prices`, `cluster.usage` has neither `query` nor `costs`, the six new
//!       names are exported, `Cluster` has `usage` and `quotas`
//! - S7  a new cluster's `state.db` has the tables `usage_webhook`, `usage_key`, `usage_outbox`
//!       and `quota`
//! - S8  control: `JobRun.usage` of a finished run still reports its totals, and `apps.metrics`
//!       still answers
//! - S9  (specification) a 1.2.3 cluster reads no state of an earlier version
//!
//! The negative control (see docs/testing/1.2.3/daemon/helpers/VDEL-002/) is a three-line mutant
//! of the product that must fail `source_tree_has_no_removed_name_or_file`,
//! `removed_routes_answer_404` and `finished_job_run_usage_and_app_metrics_still_answer`.

#![cfg(feature = "integration-faults")]

mod support;

use nabedra_container_apps::ErrorCode;
use nabedra_container_apps::state::StateStore;
use serde_json::{Value, json};
use std::path::{Path, PathBuf};
use std::time::Duration;
use support::http_client::*;
use support::v3::start_cluster_v3;
use support::{Admin, Cluster, LONG, db, wait_until};

/// One cluster at a time: these tests are about answers, not about load.
static FIXTURE: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());

const MIB: u64 = 1 << 20;

fn v3<'a>(api: &'a ApiClient, method: &str, path: &str) -> Call<'a> {
    api.call(method, path).version("3")
}

async fn send(
    api: &ApiClient,
    method: &str,
    path: &str,
    body: Option<Value>,
    query: &[(&str, &str)],
) -> Resp {
    let mut call = v3(api, method, path).queries(query);
    if let Some(body) = body {
        call = call.json(body);
    }
    call.send().await
}

/// Asserts a 404 whose envelope code is `not_found`; returns its message.
#[track_caller]
fn expect_404(resp: &Resp) -> String {
    assert_eq!(resp.status, 404, "[S3] {}", resp.summary());
    assert_eq!(
        resp.json["error"]["code"],
        "not_found",
        "[S3] the 404 has no `not_found` envelope: {}",
        resp.summary()
    );
    resp.json["error"]["message"]
        .as_str()
        .unwrap_or_default()
        .to_string()
}

fn repo_root() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .expect("the repository root is the parent of daemon/")
        .to_path_buf()
}

fn tables_of(path: &Path) -> Vec<String> {
    db::rows(
        path,
        "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name",
    )
    .expect("list tables")
    .iter()
    .map(|r| r[0].trim_matches('\'').to_string())
    .collect()
}

/// The tables whose rows a refused command must leave as they were.
const CONTENT_TABLES: [&str; 6] = [
    "resource",
    "decl",
    "declaration_revision",
    "token",
    "app_decl",
    "deployment",
];

fn content(path: &Path) -> Vec<(String, Vec<String>)> {
    let dump = db::dump(path).expect("dump state.db");
    CONTENT_TABLES
        .iter()
        .map(|t| (t.to_string(), dump[*t].clone()))
        .collect()
}

fn leader_of(cluster: &Cluster) -> usize {
    cluster
        .nodes
        .iter()
        .find_map(|node| {
            let raft = node.node.as_ref()?.cluster.as_ref()?.raft.as_ref()?;
            raft.leader()?.is_self.then_some(node.idx)
        })
        .expect("a leader")
}

fn app_declaration(id: &str) -> Value {
    json!({"kind": "app", "spec": {
        "id": id, "image": "fixture/plain:1", "port": null, "scale": 1,
        "reserved_cpu": 0.1, "reserved_memory": 64 * MIB,
    }})
}

/// The deployment kind `prices` as 1.2.2 accepted it (`PriceSheet`).
fn prices_declaration() -> Value {
    json!({"kind": "prices", "spec": {
        "currency": "USD", "basis": "reserved",
        "rules": [{"cpu_core_hour": "0.04", "memory_gib_hour": "0.005", "disk_gib_month": "0"}],
    }})
}

// ─────────────────────────────────── S2: the source tree ───────────────────────────────────

fn walk(dir: &Path, out: &mut Vec<PathBuf>) {
    let Ok(entries) = std::fs::read_dir(dir) else {
        return;
    };
    for entry in entries.flatten() {
        let path = entry.path();
        if path.is_dir() {
            if path.file_name().is_some_and(|n| n == "__pycache__") {
                continue;
            }
            walk(&path, out);
        } else if matches!(
            path.extension().and_then(|e| e.to_str()),
            Some("rs" | "py" | "pyi")
        ) {
            out.push(path);
        }
    }
}

/// Every `(file, line number, line)` of the source files under `roots` that contains `needle`.
fn search(roots: &[PathBuf], needle: &str, case_insensitive: bool) -> (usize, Vec<String>) {
    let mut files = Vec::new();
    for root in roots {
        walk(root, &mut files);
    }
    files.sort();
    let mut hits = Vec::new();
    let want = if case_insensitive {
        needle.to_lowercase()
    } else {
        needle.to_string()
    };
    for file in &files {
        let Ok(text) = std::fs::read_to_string(file) else {
            continue;
        };
        for (n, line) in text.lines().enumerate() {
            let hay = if case_insensitive {
                line.to_lowercase()
            } else {
                line.to_string()
            };
            if hay.contains(&want) {
                hits.push(format!("{}:{}: {}", file.display(), n + 1, line.trim()));
            }
        }
    }
    (files.len(), hits)
}

/// The seven names of the pass criteria.
const REMOVED_NAMES: [&str; 7] = [
    "PriceSheet",
    "PriceRule",
    "PriceBasis",
    "CostRow",
    "usage_retention_days",
    "decl_prices",
    "decimal::",
];

/// The files the plan deletes (`plans/1.2.3/README.md`, "Deleted"): the declaration of prices
/// and the decimal money code, in the daemon and in the SDK.
const REMOVED_FILES: [&str; 5] = [
    "daemon/src/api/admin/prices.rs",
    "daemon/src/state/decl_prices.rs",
    "daemon/src/contract/validate/prices.rs",
    "daemon/src/contract/decimal.rs",
    "sdk/python/src/nabedra_container_apps/_prices.py",
];

#[test]
fn source_tree_has_no_removed_name_or_file() {
    let root = repo_root();
    let roots = [root.join("daemon/src"), root.join("sdk/python/src")];

    // The search itself is shown to find what it looks for: a directory seeded with every name
    // yields one hit per name, and the real tree yields hits for names that are there.
    let seeded = tempfile::tempdir().expect("tempdir");
    let seed: String = REMOVED_NAMES.iter().map(|n| format!("// {n}\n")).collect();
    std::fs::write(seeded.path().join("seed.rs"), seed).unwrap();
    for name in REMOVED_NAMES {
        let (_, hits) = search(&[seeded.path().to_path_buf()], name, false);
        assert_eq!(
            hits.len(),
            1,
            "[S2] control: the search did not find {name:?} in a file that holds it"
        );
    }
    let (scanned, present) = search(&roots, "UsageWebhook", false);
    assert!(
        scanned > 100 && !present.is_empty(),
        "[S2] control: the search saw {scanned} files and {} hits for UsageWebhook",
        present.len()
    );
    println!("[S2] files searched under daemon/src and sdk/python/src: {scanned}");

    // The search of the record.
    for name in REMOVED_NAMES {
        let (_, hits) = search(&roots, name, false);
        println!("[S2] {name}: {} hit(s)", hits.len());
        assert!(
            hits.is_empty(),
            "[S2] {name:?} is defined or used in the source tree:\n{}",
            hits.join("\n")
        );
    }

    // The removed files are not there, and no file or module is named for them.
    for file in REMOVED_FILES {
        assert!(
            !root.join(file).exists(),
            "[S2] {file} exists: the declaration of prices or the decimal money code is still there"
        );
    }
    let mut all = Vec::new();
    for r in &roots {
        walk(r, &mut all);
    }
    let named: Vec<_> = all
        .iter()
        .filter(|p| {
            let n = p.file_name().and_then(|n| n.to_str()).unwrap_or("");
            n.contains("price") || n.contains("decimal") || n.contains("cost")
        })
        .collect();
    assert!(
        named.is_empty(),
        "[S2] source files named for prices, costs or decimals: {named:?}"
    );

    // No decimal-arithmetic crate is a dependency of the daemon.
    let manifest = std::fs::read_to_string(root.join("daemon/Cargo.toml")).unwrap();
    let decimal_lines: Vec<_> = manifest
        .lines()
        .filter(|l| !l.trim_start().starts_with('#') && l.to_lowercase().contains("decimal"))
        .collect();
    assert!(
        decimal_lines.is_empty(),
        "[S2] daemon/Cargo.toml names a decimal crate: {decimal_lines:?}"
    );

    // Not asserted: every other mention of a price, printed so the evidence note can list them.
    for needle in ["price", "usage_retention", "usage.query", "usage.costs"] {
        let (_, hits) = search(&roots, needle, true);
        println!(
            "[S2] (printed, not asserted) {needle}: {} hit(s)",
            hits.len()
        );
        for h in hits {
            println!("[S2]   {h}");
        }
    }
}

// ─────────────────────────────────── S3: the routes ───────────────────────────────────

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn removed_routes_answer_404() {
    let _fixture = FIXTURE.lock().await;
    let mut cluster = start_cluster_v3(160, &[false]).await;
    let admin_key = admin_credential(&cluster);
    let read_key = support::v3::scoped_credential_v3(&cluster, 0, "read").await;
    let api = ApiClient::node_tls(&cluster, 0, Some(&admin_key));

    let sheet = json!({"currency": "USD", "basis": "reserved", "rules": [
        {"cpu_core_hour": "0.04", "memory_gib_hour": "0.005", "disk_gib_month": "0"}]});
    let costs = json!({"start": "2026-12-01", "end": "2026-12-01", "group_by": ["app_id"]});
    let calls: Vec<(&str, &str, Option<Value>)> = vec![
        ("GET", "/v3/prices", None),
        ("PUT", "/v3/prices", Some(sheet)),
        ("DELETE", "/v3/prices", None),
        ("GET", "/v3/usage", None),
        ("POST", "/v3/usage:costs", Some(costs)),
    ];

    // The record: the admin key.
    let mut route_message = String::new();
    for (method, path, body) in &calls {
        let resp = send(&api, method, path, body.clone(), &[]).await;
        println!("[S3] admin key: {}", resp.summary());
        route_message = expect_404(&resp);
    }
    // The old usage query, with its parameters.
    let query = [
        ("start", "2026-12-01"),
        ("end", "2026-12-01"),
        ("group_by", "app_id"),
    ];
    let resp = send(&api, "GET", "/v3/usage", None, &query).await;
    println!("[S3] admin key: {}", resp.summary());
    expect_404(&resp);

    // Printed, not asserted: the same calls with a read key and with no key.
    for (who, key) in [
        ("read key", Some(read_key.as_str())),
        ("no key", None::<&str>),
    ] {
        let other = api.with_bearer(key);
        let mut seen = Vec::new();
        for (method, path, body) in &calls {
            let resp = send(&other, method, path, body.clone(), &[]).await;
            seen.push(format!("{method} {path} -> {}", resp.status));
        }
        println!("[S3] (printed, not asserted) {who}: {seen:?}");
    }

    // Controls: the routes that exist answer, and the router tells a missing route from a
    // missing resource.
    let quotas = v3(&api, "GET", "/v3/quotas").send().await;
    assert!(quotas.is_success(), "[S3] control: {}", quotas.summary());
    assert!(
        quotas.json["items"].is_array(),
        "[S3] control: {}",
        quotas.summary()
    );
    let secrets = v3(&api, "GET", "/v3/secrets").send().await;
    assert!(secrets.is_success(), "[S3] control: {}", secrets.summary());
    let webhook = v3(&api, "GET", "/v3/usage-webhook").send().await;
    println!("[S3] control: {}", webhook.summary());
    let message = expect_404(&webhook);
    assert_ne!(
        message, route_message,
        "[S3] control: a missing usage webhook answers like a missing route ({route_message:?})"
    );
    println!("[S3] missing-route message: {route_message:?}; missing-webhook message: {message:?}");

    cluster.shutdown_all().await;
}

// ─────────────────────────────────── S4: kind `prices`, the setting ───────────────────────────────────

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn prices_resource_is_invalid_and_changes_nothing() {
    let _fixture = FIXTURE.lock().await;
    let mut cluster = start_cluster_v3(161, &[false, false, false]).await;
    let key = admin_credential(&cluster);
    let api = ApiClient::node_tls(&cluster, 0, Some(&key));
    let leader = leader_of(&cluster);
    let leader_db = cluster.nodes[leader].cfg.state_db();

    let revision = |api: ApiClient| async move {
        v3(&api, "GET", "/v3/cluster/status").send().await.ok()["revision"].clone()
    };
    let apps = |api: ApiClient| async move { v3(&api, "GET", "/v3/apps").send().await.items() };

    let before_rows = content(&leader_db);
    let before_revision = revision(api.clone()).await;
    let before_apps = apps(api.clone()).await;

    // The batches: the prices resource alone, and with a valid app before and after it.
    let batches = [
        ("prices alone", vec![prices_declaration()]),
        (
            "app, then prices",
            vec![app_declaration("prices-ctl"), prices_declaration()],
        ),
        (
            "prices, then app",
            vec![prices_declaration(), app_declaration("prices-ctl")],
        ),
    ];
    for (what, resources) in &batches {
        let resp = v3(&api, "POST", "/v3/deploy")
            .json(json!({ "resources": resources }))
            .send()
            .await;
        println!("[S4] {what}: {}", resp.summary());
        let e = resp.expect_error(400, "invalid");
        println!("[S4] {what}: message {:?}, path {:?}", e.message, e.path);
    }
    let absent = v3(&api, "GET", "/v3/apps/prices-ctl").send().await;
    absent.expect_error(404, "not_found");
    assert_eq!(
        apps(api.clone()).await,
        before_apps,
        "[S4] a refused batch changed the list of apps"
    );
    assert_eq!(
        revision(api.clone()).await,
        before_revision,
        "[S4] a refused batch changed the cluster revision"
    );
    assert_eq!(
        content(&leader_db),
        before_rows,
        "[S4] a refused batch changed the rows of the state"
    );
    // Control: the same app alone is accepted, so the refusals above are about the prices
    // resource and nothing else in the batch.
    let ok = v3(&api, "POST", "/v3/deploy")
        .json(json!({"resources": [app_declaration("prices-ctl")]}))
        .send()
        .await;
    assert!(
        ok.is_success(),
        "[S4] control: the app of the refused batches was refused alone: {}",
        ok.summary()
    );
    assert!(
        v3(&api, "GET", "/v3/apps/prices-ctl")
            .send()
            .await
            .is_success(),
        "[S4] control: the app deployed alone is not there"
    );

    // The peer path: a control-plane peer cannot propose the removed declaration kind or the
    // removed cluster setting either. The refusals change no row.
    let follower = (0..3).find(|i| *i != leader).unwrap();
    let ident = &cluster.nodes[follower].cluster().identity;
    let peer = Admin::tls_with_cert(
        cluster.nodes[leader].advertise(),
        &ident.cert.cert_pem,
        &ident.cert.key_pem,
    );
    let proposals = [
        (
            "deploy_decl of kind prices",
            json!({"type": "deploy_decl", "kind": "prices", "id": "prices",
                   "declared": prices_declaration()["spec"].clone(),
                   "normalized_hash": "00", "resolved_images": {}, "expected_revision": null}),
        ),
        (
            "set_cluster_config usage_retention_days = 30",
            json!({"type": "set_cluster_config", "key": "usage_retention_days", "value": 30}),
        ),
        (
            "set_cluster_config usage_retention_days = null",
            json!({"type": "set_cluster_config", "key": "usage_retention_days", "value": null}),
        ),
    ];
    let before_rows = content(&leader_db);
    for (what, command) in &proposals {
        let got = peer
            .post(
                "/peer/v1/propose",
                json!({"command": command, "idempotency": null}),
            )
            .await;
        match got {
            Err(e) => {
                println!("[S4] {what}: refused: {} ({})", e.message, e.code.as_str());
                assert_eq!(
                    e.code,
                    ErrorCode::Invalid,
                    "[S4] {what} was refused with another code: {e}"
                );
            }
            // The command parsed and was committed; its application answered an error.
            Ok(v) => {
                println!("[S4] {what}: committed, applied as: {}", v["response"]);
                assert_eq!(
                    v["response"]["Err"]["code"], "invalid",
                    "[S4] {what} was accepted: {v}"
                );
            }
        }
    }
    assert_eq!(
        content(&leader_db),
        before_rows,
        "[S4] a refused peer proposal changed the rows of the state"
    );
    let setting = db::rows(
        &leader_db,
        "SELECT key FROM cluster_config WHERE key LIKE '%retention%'",
    )
    .unwrap();
    assert!(
        setting.is_empty(),
        "[S4] cluster_config holds a retention setting: {setting:?}"
    );
    // Control: the same peer, the same framing, a setting that exists is accepted, so the
    // refusals above are about the payload.
    let accepted = peer
        .post(
            "/peer/v1/propose",
            json!({"command": {"type": "set_cluster_config", "key": "capacity_grace",
                               "value": 2_000}, "idempotency": null}),
        )
        .await;
    match &accepted {
        Ok(v) => assert!(
            v["response"]["Err"].is_null(),
            "[S4] control: a setting that exists was refused: {v}"
        ),
        Err(e) => panic!("[S4] control: a setting that exists was refused: {e}"),
    }

    cluster.shutdown_all().await;
}

// ─────────────────────────────────── S7: the tables ───────────────────────────────────

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn new_cluster_state_has_the_usage_and_quota_tables() {
    let _fixture = FIXTURE.lock().await;
    let mut cluster = start_cluster_v3(162, &[false, false, false]).await;
    for node in &cluster.nodes {
        let tables = tables_of(&node.cfg.state_db());
        println!("[S7] node {} tables: {tables:?}", node.idx);
        for want in ["usage_webhook", "usage_key", "usage_outbox", "quota"] {
            assert!(
                tables.iter().any(|t| t == want),
                "[S7] node {} state.db lacks the table {want}: {tables:?}",
                node.idx
            );
        }
        // Not asserted by the record, asserted here because the sentence is about what is
        // gone: no table of the price sheet.
        let priced: Vec<_> = tables
            .iter()
            .filter(|t| t.contains("price") || t.contains("cost"))
            .collect();
        assert!(
            priced.is_empty(),
            "[S7] node {} state.db has tables for prices or costs: {priced:?}",
            node.idx
        );
    }
    cluster.shutdown_all().await;
}

// ─────────────────────────────────── S9: earlier state ───────────────────────────────────

/// The usage tables of a 1.2.2 `state.db`, as `schema.rs` of `c405ce67` wrote them, plus its
/// price sheet and its state format.
const ARRIVED_AS_1_2_2: &str = "
UPDATE state_meta SET value = 3 WHERE key = 'state_format';
DROP TABLE IF EXISTS usage_webhook;
DROP TABLE IF EXISTS usage_key;
DROP TABLE IF EXISTS usage_outbox;
DROP TABLE IF EXISTS usage_series;
DROP TABLE IF EXISTS quota;
DROP TABLE usage_days;
DROP TABLE usage_report;
CREATE TABLE usage_days (day TEXT NOT NULL, kind TEXT NOT NULL, resource_id TEXT NOT NULL,
    machine_id TEXT NOT NULL, labels TEXT NOT NULL, machine_labels TEXT NOT NULL,
    pod_ms INTEGER NOT NULL DEFAULT 0, cpu_reserved_core_ms INTEGER NOT NULL DEFAULT 0,
    cpu_used_core_ms INTEGER NOT NULL DEFAULT 0, cpu_burst_core_ms INTEGER NOT NULL DEFAULT 0,
    memory_reserved_mib_ms INTEGER NOT NULL DEFAULT 0, memory_used_mib_ms INTEGER NOT NULL DEFAULT 0,
    memory_burst_mib_ms INTEGER NOT NULL DEFAULT 0, disk_mib_ms INTEGER NOT NULL DEFAULT 0,
    updated_at_ms INTEGER NOT NULL,
    PRIMARY KEY (day, kind, resource_id, machine_id, labels, machine_labels));
CREATE TABLE usage_report (machine TEXT PRIMARY KEY, seq INTEGER NOT NULL);
CREATE TABLE price_sheet (id INTEGER PRIMARY KEY CHECK (id = 1), spec TEXT NOT NULL);
INSERT INTO price_sheet VALUES (1, '{\"currency\":\"USD\",\"basis\":\"reserved\",\"rules\":[{\"cpu_core_hour\":\"0.04\",\"memory_gib_hour\":\"0.005\",\"disk_gib_month\":\"0\"}]}');
INSERT INTO usage_days (day, kind, resource_id, machine_id, labels, machine_labels, pod_ms,
    cpu_reserved_core_ms, updated_at_ms)
    VALUES ('2026-12-19', 'app', 'api', 'm1', '{}', '{}', 60000, 30000, 1797760800000);
";

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn earlier_state_is_not_read() {
    let _fixture = FIXTURE.lock().await;
    let mut cluster = start_cluster_v3(163, &[false]).await;
    cluster.kill(0).await;
    let original = cluster.nodes[0].cfg.state_db();
    let dir = tempfile::tempdir().expect("tempdir");
    let control = dir.path().join("control.db");
    let earlier = dir.path().join("earlier.db");
    {
        let c = db::open(&original).expect("open the stopped node's state.db");
        for target in [&control, &earlier] {
            c.execute_batch(&format!("VACUUM INTO '{}'", target.display()))
                .expect("copy state.db");
        }
    }
    {
        let c = rusqlite::Connection::open(&earlier).expect("open the copy");
        c.execute_batch(ARRIVED_AS_1_2_2)
            .expect("rewrite the usage tables as 1.2.2 wrote them");
    }
    let format = db::rows(
        &earlier,
        "SELECT value FROM state_meta WHERE key = 'state_format'",
    )
    .unwrap();
    let machines = db::rows(&earlier, "SELECT COUNT(*) FROM machine").unwrap();
    println!("[S9] earlier copy: state_format {format:?}, machines {machines:?}");

    // Control: an unmodified copy of the same database opens, so a refusal below is about the
    // rewritten tables and not about the copy.
    let opened = StateStore::open(&control);
    if let Err(e) = &opened {
        panic!("[S9] control: the unmodified copy does not open: {e}");
    }
    drop(opened);

    let got = StateStore::open(&earlier);
    match &got {
        Ok(_) => {
            let tables = tables_of(&earlier);
            let held = db::rows(&earlier, "SELECT day, resource_id, pod_ms FROM usage_days")
                .map_err(|e| e.to_string());
            println!("[S9] the 1.2.3 daemon opened the earlier state: tables {tables:?}");
            println!("[S9] usage_days rows after opening: {held:?}");
        }
        Err(e) => println!("[S9] refused: {} ({})", e.message, e.code.as_str()),
    }
    assert!(
        got.is_err(),
        "[S9] a state.db holding the 1.2.2 usage tables and a price sheet was opened by a 1.2.3 daemon"
    );
}

// ─────────────────────────────────── S5: the CLI ───────────────────────────────────

struct CliRun {
    code: i32,
    out: String,
    err: String,
}

async fn nca(args: &[&str], socket: &Path, home: &Path) -> CliRun {
    use std::process::Stdio;
    let mut cmd = tokio::process::Command::new(env!("CARGO_BIN_EXE_nca"));
    cmd.args(args)
        .env("NCA_SOCKET", socket)
        .env("HOME", home)
        .env_remove("XDG_CONFIG_HOME")
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .kill_on_drop(true);
    let out = tokio::time::timeout(Duration::from_secs(60), cmd.output())
        .await
        .expect("nca did not finish within 60 s")
        .expect("spawn nca");
    let run = CliRun {
        code: out.status.code().unwrap_or(-1),
        out: String::from_utf8_lossy(&out.stdout).into_owned(),
        err: String::from_utf8_lossy(&out.stderr).into_owned(),
    };
    println!(
        "[S5] nca {}: exit {}, stderr {:?}",
        args.join(" "),
        run.code,
        run.err.lines().next().unwrap_or("")
    );
    run
}

/// The names under `Commands:` of a clap help text.
fn command_names(help: &str) -> Vec<String> {
    let mut names = Vec::new();
    let mut in_list = false;
    for line in help.lines() {
        if line.starts_with("Commands:") {
            in_list = true;
            continue;
        }
        if in_list {
            if line.trim().is_empty() || !line.starts_with("  ") {
                break;
            }
            if let Some(name) = line.split_whitespace().next() {
                if !line.starts_with("   ") {
                    names.push(name.to_string());
                }
            }
        }
    }
    names
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn removed_cli_commands_are_unknown() {
    let _fixture = FIXTURE.lock().await;
    let mut cluster = start_cluster_v3(164, &[false]).await;
    let socket = cluster.nodes[0].cfg.socket_path.clone();
    let home = tempfile::tempdir().expect("tempdir");
    let nowhere = home.path().join("no-such.sock");

    // What clap says about a command that never existed: the baseline.
    let baseline = nca(&["no-such-command"], &nowhere, home.path()).await;
    assert_eq!(baseline.code, 2, "[S5] baseline: {}", baseline.err);
    assert!(
        baseline
            .err
            .contains("unrecognized subcommand 'no-such-command'"),
        "[S5] baseline: {}",
        baseline.err
    );

    for args in [
        vec!["prices", "get"],
        vec!["prices"],
        vec!["costs"],
        vec!["costs", "--start", "2026-12-01", "--end", "2026-12-01"],
    ] {
        let run = nca(&args, &nowhere, home.path()).await;
        assert_ne!(run.code, 0, "[S5] nca {} exited 0", args.join(" "));
        assert_eq!(
            run.code,
            baseline.code,
            "[S5] nca {} exits like an unknown command only when it is one: {}",
            args.join(" "),
            run.err
        );
        assert!(
            run.err
                .contains(&format!("unrecognized subcommand '{}'", args[0])),
            "[S5] nca {} did not fail as an unknown command: {}",
            args.join(" "),
            run.err
        );
    }

    // `nca usage` has no row listing: no flags of the old listing, and a subcommand is required.
    let bare = nca(&["usage"], &nowhere, home.path()).await;
    assert_eq!(bare.code, 2, "[S5] nca usage: {}", bare.out);
    assert!(
        bare.err.contains("Usage: nca usage [OPTIONS] <COMMAND>"),
        "[S5] nca usage did not ask for a subcommand: {}",
        bare.err
    );
    let listing = nca(
        &[
            "usage",
            "--start",
            "2026-12-01",
            "--end",
            "2026-12-01",
            "--group-by",
            "app_id",
        ],
        &nowhere,
        home.path(),
    )
    .await;
    assert_ne!(listing.code, 0, "[S5] the old row listing exited 0");
    assert!(
        listing.err.contains("unexpected argument '--start'"),
        "[S5] the old row listing did not fail on its flags: {}",
        listing.err
    );
    let usage_help = nca(&["usage", "--help"], &nowhere, home.path()).await;
    assert_eq!(usage_help.code, 0, "[S5] {}", usage_help.err);
    let mut subs = command_names(&usage_help.out);
    subs.sort();
    println!("[S5] nca usage --help commands: {subs:?}");
    assert_eq!(
        subs,
        ["help", "status", "test"],
        "[S5] the commands of `nca usage`"
    );
    for flag in ["--start", "--end", "--group-by", "--daily", "--label"] {
        assert!(
            !usage_help.out.contains(flag),
            "[S5] `nca usage --help` lists {flag}: {}",
            usage_help.out
        );
    }

    // The command list of `nca --help`.
    let help = nca(&["--help"], &nowhere, home.path()).await;
    assert_eq!(help.code, 0, "[S5] {}", help.err);
    let names = command_names(&help.out);
    println!("[S5] nca --help commands: {names:?}");
    for gone in ["prices", "costs"] {
        assert!(
            !names.iter().any(|n| n == gone),
            "[S5] `nca --help` lists {gone}: {names:?}"
        );
    }
    for present in ["usage", "quota", "quotas"] {
        assert!(
            names.iter().any(|n| n == present),
            "[S5] control: `nca --help` lacks {present}: {names:?}"
        );
    }

    // Control: the real CLI talks to the node over its socket, so the exits above are not the
    // exits of a CLI that cannot reach anything.
    let quotas = nca(&["quotas"], &socket, home.path()).await;
    assert_eq!(quotas.code, 0, "[S5] control: nca quotas: {}", quotas.err);
    let status = nca(&["usage", "status"], &socket, home.path()).await;
    assert_ne!(
        status.code, 0,
        "[S5] control: no usage webhook is deployed, `nca usage status` must say so"
    );
    assert!(
        !status.err.contains("unrecognized") && !status.err.contains("unexpected argument"),
        "[S5] control: `nca usage status` failed as a command: {}",
        status.err
    );

    cluster.shutdown_all().await;
}

// ─────────────────────────────────── S6: the Python package ───────────────────────────────────

const PYTHON: &str = r#"
import sys, os, json, importlib, pkgutil
sys.path.insert(0, sys.argv[1])
import nabedra_container_apps as nca

out = {}
NEW = ["UsageWebhook", "UsageBatch", "UsageRecord", "UsageStatus", "Quota", "Held"]
OLD = ["PriceSheet", "Price", "CostRow", "PriceRule", "PriceBasis", "Prices"]
out["new_present"] = {n: hasattr(nca, n) for n in NEW}
out["new_in_all"] = {n: n in nca.__all__ for n in NEW}
out["old_present"] = {n: hasattr(nca, n) for n in OLD}
out["old_in_all"] = {n: n in nca.__all__ for n in OLD}
out["verify_usage"] = hasattr(nca.webhook, "verify_usage")

errors = {}
for n in ("PriceSheet", "Price", "CostRow"):
    try:
        exec("from nabedra_container_apps import " + n)
        errors[n] = None
    except ImportError as e:
        errors[n] = type(e).__name__
out["import_from"] = errors
try:
    importlib.import_module("nabedra_container_apps._prices")
    out["prices_module"] = "importable"
except ModuleNotFoundError:
    out["prices_module"] = "ModuleNotFoundError"

# Every module of the package: no attribute named for a price, a cost row or a price sheet.
leaks = []
modules = []
for m in pkgutil.walk_packages(nca.__path__, "nabedra_container_apps."):
    modules.append(m.name)
    mod = importlib.import_module(m.name)
    for attr in dir(mod):
        low = attr.lower()
        if attr in OLD or "price" in low or "costrow" in low or low in ("costs", "cost_rows"):
            leaks.append(m.name + "." + attr)
out["modules"] = modules
out["leaks"] = leaks

c = nca.Cluster(sys.argv[2], api_key=os.environ["NCA_TEST_KEY"])
public = lambda o: sorted(n for n in dir(o) if not n.startswith("_"))
out["cluster_attrs"] = public(c)
out["has_prices"] = hasattr(c, "prices") or hasattr(nca.Cluster, "prices")
out["has_usage"] = hasattr(c, "usage")
out["has_quotas"] = hasattr(c, "quotas")
out["usage_attrs"] = public(c.usage)
out["usage_class_attrs"] = public(type(c.usage))
out["usage_query"] = hasattr(c.usage, "query")
out["usage_costs"] = hasattr(c.usage, "costs")
out["quotas_attrs"] = public(c.quotas)

# The same objects against the running cluster.
try:
    c.usage.get()
    out["usage_get"] = "answered"
except nca.NotFoundError as e:
    out["usage_get"] = "NotFoundError"
out["quotas_list"] = [q.selector for q in c.quotas.list()]
c.close()
print(json.dumps(out))
"#;

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn python_package_exposes_the_new_names_and_none_of_the_old() {
    let _fixture = FIXTURE.lock().await;
    let mut cluster = start_cluster_v3(165, &[false]).await;
    let key = admin_credential(&cluster);
    let endpoint = format!("https://{}", cluster.nodes[0].listen());
    let src = repo_root().join("sdk/python/src");

    let out = tokio::time::timeout(
        Duration::from_secs(120),
        tokio::process::Command::new("python3")
            .arg("-I")
            .arg("-c")
            .arg(PYTHON)
            .arg(&src)
            .arg(&endpoint)
            .env("NCA_TEST_KEY", &key)
            .output(),
    )
    .await
    .expect("python3 did not finish within 120 s")
    .expect("spawn python3");
    assert!(
        out.status.success(),
        "[S6] the Python probe failed: {}{}",
        String::from_utf8_lossy(&out.stderr),
        String::from_utf8_lossy(&out.stdout)
    );
    let seen: Value = serde_json::from_slice(&out.stdout).expect("the probe prints JSON");
    println!("[S6] {}", serde_json::to_string_pretty(&seen).unwrap());

    for name in [
        "UsageWebhook",
        "UsageBatch",
        "UsageRecord",
        "UsageStatus",
        "Quota",
        "Held",
    ] {
        assert_eq!(
            seen["new_present"][name], true,
            "[S6] {name} is not exported"
        );
        assert_eq!(
            seen["new_in_all"][name], true,
            "[S6] {name} is not in __all__"
        );
    }
    for name in [
        "PriceSheet",
        "Price",
        "CostRow",
        "PriceRule",
        "PriceBasis",
        "Prices",
    ] {
        assert_eq!(seen["old_present"][name], false, "[S6] {name} is exported");
        assert_eq!(seen["old_in_all"][name], false, "[S6] {name} is in __all__");
    }
    for name in ["PriceSheet", "Price", "CostRow"] {
        assert_eq!(
            seen["import_from"][name], "ImportError",
            "[S6] `from nabedra_container_apps import {name}` did not fail with ImportError"
        );
    }
    assert_eq!(
        seen["prices_module"], "ModuleNotFoundError",
        "[S6] the _prices module"
    );
    assert_eq!(
        seen["leaks"],
        json!([]),
        "[S6] a module of the package has a name for prices or cost rows"
    );
    assert_eq!(seen["has_prices"], false, "[S6] Cluster has `prices`");
    assert_eq!(seen["has_usage"], true, "[S6] Cluster has no `usage`");
    assert_eq!(seen["has_quotas"], true, "[S6] Cluster has no `quotas`");
    assert_eq!(seen["usage_query"], false, "[S6] cluster.usage has `query`");
    assert_eq!(seen["usage_costs"], false, "[S6] cluster.usage has `costs`");
    assert_eq!(
        seen["usage_attrs"],
        json!(["get", "remove", "test"]),
        "[S6] the public attributes of cluster.usage"
    );
    assert_eq!(
        seen["verify_usage"], true,
        "[S6] webhook.verify_usage is missing"
    );
    // The two collections work against a running daemon.
    assert_eq!(
        seen["usage_get"], "NotFoundError",
        "[S6] cluster.usage.get()"
    );
    assert_eq!(seen["quotas_list"], json!([]), "[S6] cluster.quotas.list()");

    cluster.shutdown_all().await;
}

// ─────────────────────────────────── S8: the control ───────────────────────────────────

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn finished_job_run_usage_and_app_metrics_still_answer() {
    let _fixture = FIXTURE.lock().await;
    let mut cluster = start_cluster_v3(166, &[false]).await;
    let key = admin_credential(&cluster);
    let api = ApiClient::node_tls(&cluster, 0, Some(&key));
    let world = cluster.world.clone();
    // The leader gathers the machine's reports every `usage_settle` (5 minutes by default): a
    // second, as `v3_scale_meter` does, so a finished run's totals reach the state in the test.
    cluster.kill(0).await;
    cluster.nodes[0].cfg.usage_settle = Duration::from_secs(1);
    cluster.start(0).await;
    support::v3::wait_serving_v3(&cluster, 0, true).await;

    // A job that runs for 3 seconds and exits 0, with 0.5 cores and 256 MiB reserved.
    world.exit_after("fixture/usage-job", 0, Duration::from_secs(3));
    // An app whose pod uses 300 millicores and 64 MiB.
    world.set_cpu("usage-app/main/0", 300);
    world.set_memory("usage-app/main/0", 64 * MIB);
    let resources = vec![
        json!({"kind": "app", "spec": {
            "id": "usage-app", "image": "fixture/usage-app:1", "port": null, "scale": 1,
            "reserved_cpu": 0.1, "reserved_memory": 64 * MIB, "max_memory": 128 * MIB}}),
        json!({"kind": "job", "spec": {
            "id": "usage-job", "image": "fixture/usage-job:1", "command": ["fixture"],
            "reserved_cpu": 0.5, "reserved_memory": 256 * MIB,
            "max_cpu": 1.0, "max_memory": 512 * MIB}}),
    ];
    let deployed = v3(&api, "POST", "/v3/deploy")
        .json(json!({ "resources": resources }))
        .send()
        .await;
    assert!(deployed.is_success(), "[S8] {}", deployed.summary());

    // apps.metrics answers, with the usage the pod reports.
    let metrics = wait_until(
        LONG,
        "[S8] apps.metrics reports the pod's usage",
        || async {
            let resp = v3(&api, "GET", "/v3/apps/usage-app/metrics").send().await;
            if !resp.is_success() {
                return None;
            }
            let m = resp.json;
            (m["cpu_usage"].as_f64()? > 0.2 && m["memory_usage"].as_u64()? >= 32 * MIB).then_some(m)
        },
    )
    .await;
    println!("[S8] apps.metrics: {metrics}");
    assert!(
        metrics["timestamp"].as_i64().unwrap_or(0) > 0,
        "[S8] apps.metrics has no timestamp: {metrics}"
    );

    // The run, finished: its usage reports its totals.
    let created = v3(&api, "POST", "/v3/jobs/usage-job/runs")
        .json(json!({}))
        .send()
        .await
        .ok();
    let run_id = created["id"].as_str().expect("run id").to_string();
    let path = format!("/v3/runs/{run_id}");
    let started = std::time::Instant::now();
    let mut last = Value::Null;
    let run = loop {
        let resp = v3(&api, "GET", &path).send().await;
        if resp.is_success() {
            let run = resp.json;
            let state = run["state"].as_str().unwrap_or("");
            let terminal = matches!(state, "succeeded" | "failed" | "cancelled");
            if terminal && run["usage"]["complete"] == true {
                break run;
            }
            if terminal && !run["usage"].is_null() && run["usage"] != last["usage"] {
                println!(
                    "[S8] usage of the finished run, not yet complete: {}",
                    run["usage"]
                );
            }
            last = run;
        }
        assert!(
            started.elapsed() < Duration::from_secs(90),
            "[S8] after 90 s the finished run has no complete usage: {last}"
        );
        tokio::time::sleep(Duration::from_millis(500)).await;
    };
    println!("[S8] the finished run: {run}");
    assert_eq!(run["state"], "succeeded", "[S8] the run: {run}");
    let usage = &run["usage"];
    let amount = |k: &str| {
        usage[k]
            .as_u64()
            .unwrap_or_else(|| panic!("[S8] usage.{k}: {usage}"))
    };
    assert!(
        amount("pod_ms") >= 2_000,
        "[S8] usage.pod_ms is {}: the pod ran for 3 s",
        amount("pod_ms")
    );
    assert!(
        amount("cpu_reserved_core_ms") > 0 && amount("memory_reserved_mib_ms") > 0,
        "[S8] reserved totals: {usage}"
    );
    assert_eq!(usage["complete"], true, "[S8] usage.complete: {usage}");
    // The reservation is 0.5 core and 256 MiB: the totals are those times the pod's time.
    let pod_ms = amount("pod_ms");
    let near = |got: u64, want: u64| got.abs_diff(want) <= (want / 100).max(2);
    assert!(
        near(amount("cpu_reserved_core_ms"), pod_ms / 2),
        "[S8] cpu_reserved_core_ms is not 0.5 core times pod_ms ({pod_ms}): {usage}"
    );
    assert!(
        near(amount("memory_reserved_mib_ms"), pod_ms * 256),
        "[S8] memory_reserved_mib_ms is not 256 MiB times pod_ms ({pod_ms}): {usage}"
    );
    // The usage is a ledger of the run, not a history query: the app has none of its own on
    // the wire.
    let again = v3(&api, "GET", &path).send().await.ok();
    assert_eq!(
        again["usage"], run["usage"],
        "[S8] the totals changed on a second read"
    );

    cluster.shutdown_all().await;
}
