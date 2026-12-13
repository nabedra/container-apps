//! Usage metering, costs and the price sheet through `/v2` (v2.md §9 `UsageRow`/`CostRow`/`CronRun.usage`,
//! §10.3, §11.12; plan `cluster/usage.md`), on in-process clusters over the fake Docker.
//! Rubric records are named in each test's doc comment; `[B]` marks a record
//! `docs/testing/BETA-BLOCKERS.md` lists as a launch blocker.
//!
//! Two kinds of data are driven (see `support/v2_usage.rs` for the details):
//!
//! - real metering: pods, cron runs and handler runs placed and stopped through the API, with the
//!   placement history of the event log as the oracle;
//! - synthetic rows committed through Raft as worker reports of fabricated machines, with an
//!   independent implementation of grouping, idle capacity and exact money (`Big`, `oracle`) as
//!   the oracle.
//!
//! Workers settle every second here (5 minutes in production, `NodeConfig.usage_settle`), so a
//! report reaches the leader and is committed within about two seconds. The day clock of a
//! node can be moved (`usage_clock_offset_ms`) to cross 00:00 UTC in a few seconds.
//!
//! Tests share six address lanes (test ids 126-131): at most six clusters run at a time (four
//! by the harness's own limit); the leader's report inbox is per node, so clusters of one
//! process no longer take each other's reports and the tests run side by side. Each test ends
//! with its negative control or says where it is.

#![cfg(feature = "integration-faults")]

#[path = "support/v2_machines.rs"]
mod mach;
mod support;
#[path = "support/v2_usage.rs"]
mod uh;
/// The fake cloud and the volume handler's answers (`Cloud`, `handler_app`) of the volumes tests.
#[path = "support/v2_volumes.rs"]
mod vol;

use mach::{Fleet, Spec};
use nabedra_container_apps::types::{Command, now_ms};
use serde_json::{Value, json};
use std::collections::BTreeMap;
use std::time::{Duration, Instant};
use support::cluster::{LONG, SHORT};
use support::fakes::FakeHealth;
use support::v2::*;
use support::{wait_for, wait_until};
use uh::*;

/// The tests of this file run side by side (the harness lets four clusters run at a time, one
/// per lane). They used to take one static lock each: the leader's report inbox was a
/// process-wide map keyed by the voter's machine ID, and every cluster numbers its machines 1,
/// 2, 3, so two clusters in one process took each other's reports. The inbox is per node now
/// (keyed by the node's own state handle, `usage::with_inbox`), so `test!` takes the lock
/// only shared. The one test that has a wall-clock deadline of its own (`edge307`: midnight is
/// 100 s after it starts, whatever the cluster's start-up costs) takes it exclusively with
/// `test_alone!`, so that no other cluster slows its start-up down.
static QUIET: tokio::sync::RwLock<()> = tokio::sync::RwLock::const_new(());

macro_rules! test {
    ($(#[$m:meta])* async fn $name:ident() $body:block) => {
        $(#[$m])*
        #[tokio::test(flavor = "multi_thread", worker_threads = 4)]
        async fn $name() {
            let _shared = QUIET.read().await;
            $body
        }
    };
}

macro_rules! test_alone {
    ($(#[$m:meta])* async fn $name:ident() $body:block) => {
        $(#[$m])*
        #[tokio::test(flavor = "multi_thread", worker_threads = 4)]
        async fn $name() {
            let _alone = QUIET.write().await;
            $body
        }
    };
}

async fn sleep(ms: u64) {
    tokio::time::sleep(Duration::from_millis(ms)).await;
}

// ───────────────────────────── synthetic fixture ─────────────────────────────

const DAYU: u64 = 86_400_000;
const SPOT: [(&str, &str); 2] = [("capacity_type", "spot"), ("tier", "a")];
const OND: [(&str, &str); 1] = [("capacity_type", "on-demand")];
const NONE: [(&str, &str); 0] = [];

struct Lcg(u64);

impl Lcg {
    fn between(&mut self, lo: u64, hi: u64) -> u64 {
        self.0 = self
            .0
            .wrapping_mul(6_364_136_223_846_793_005)
            .wrapping_add(1_442_695_040_888_963_407);
        lo + (self.0 >> 33) % (hi - lo + 1)
    }
}

/// Quantities of an app on a machine for a day: `milli` millicores and `mib` MiB per pod.
fn app_q(r: &mut Lcg, milli: u64, mib: u64) -> [u64; 8] {
    let pod_ms = r.between(1_000_000, 80_000_000);
    let cpu = pod_ms * milli / 1000;
    let mem = pod_ms * mib;
    [
        pod_ms,
        cpu,
        cpu * r.between(10, 90) / 100,
        cpu * r.between(0, 30) / 100,
        mem,
        mem * r.between(10, 90) / 100,
        mem * r.between(0, 30) / 100,
        0,
    ]
}

struct Fx {
    rows: Vec<Syn>,
    d1: String,
    d2: String,
    d3: String,
}

/// Three past days of usage over four fabricated machines (machine 4 is relabelled in the
/// middle of day 2, an app changes its label in the middle of day 3): apps, a cron,
/// machine capacity rows, and one machine whose apps reserve more than its capacity.
fn fixture() -> Fx {
    let (d1, d2, d3) = (days_ago(3), days_ago(2), days_ago(1));
    let mut r = Lcg(0x2545_F491_4F6C_DD1D);
    let m = fake_machine;
    let mut rows: Vec<Syn> = Vec::new();
    for d in [&d1, &d2, &d3] {
        for (k, ml, milli, mib) in [
            (1u64, &SPOT[..], 8000u64, 16_384u64),
            (2, &OND[..], 4000, 8192),
            (3, &NONE[..], 2000, 4096),
        ] {
            rows.push(syn(
                d,
                "machine",
                "",
                m(k),
                &[],
                ml,
                [0, milli * DAYU / 1000, 0, 0, mib * DAYU, 0, 0, 0],
            ));
        }
        rows.push(syn(
            d,
            "app",
            "web",
            m(1),
            &[("team", "a")],
            &SPOT,
            app_q(&mut r, 500, 256),
        ));
        rows.push(syn(
            d,
            "app",
            "web",
            m(2),
            &[("team", "a")],
            &OND,
            app_q(&mut r, 500, 256),
        ));
        rows.push(syn(
            d,
            "app",
            "api",
            m(2),
            &[("team", "b")],
            &OND,
            app_q(&mut r, 250, 128),
        ));
        let mut db = app_q(&mut r, 1000, 1024);
        if d == &d1 {
            // More than the machine's capacity (2 cores x a day): its idle CPU is zero.
            db[0] = 200_000_000;
            db[1] = 200_000_000;
        }
        rows.push(syn(
            d,
            "app",
            "db",
            m(3),
            &[("team", "a"), ("tier", "data")],
            &NONE,
            db,
        ));
        rows.push(syn(
            d,
            "cron",
            "nightly",
            m(1),
            &[("team", "b")],
            &SPOT,
            app_q(&mut r, 1000, 512),
        ));
    }
    // Machine 4 changes its labels in the middle of day 2: two rows per kind.
    for (ml, half) in [(&SPOT[..1], "spot"), (&OND[..], "od")] {
        let _ = half;
        rows.push(syn(
            &d2,
            "machine",
            "",
            m(4),
            &[],
            ml,
            [0, 4000 * DAYU / 2 / 1000, 0, 0, 8192 * DAYU / 2, 0, 0, 0],
        ));
        rows.push(syn(
            &d2,
            "app",
            "web",
            m(4),
            &[("team", "a")],
            ml,
            app_q(&mut r, 500, 256),
        ));
    }
    // An app changes its label in the middle of day 3.
    rows.push(syn(
        &d3,
        "app",
        "api",
        m(2),
        &[("team", "c")],
        &OND,
        app_q(&mut r, 250, 128),
    ));
    Fx { rows, d1, d2, d3 }
}

/// A price sheet with a spot rule and a default rule and prices of many digits.
fn digits_sheet(currency: &str, basis: Option<&str>) -> Sheet {
    Sheet::new(
        currency,
        basis,
        vec![
            rule(
                &[("capacity_type", "spot")],
                "0.04123456789012345",
                "0.0053719",
                "0.101345678901234567",
            ),
            rule(&[], "0.0987654321", "0.01234567890123456", "0.2"),
        ],
    )
}

fn cost_body(
    start: &str,
    end: &str,
    shape: &[&str],
    labels: &[(&str, &str)],
    daily: bool,
    sheet: Option<&Sheet>,
) -> Value {
    json!({
        "start": start,
        "end": end,
        "group_by": shape,
        "labels": lbl(labels),
        "daily": daily,
        "prices": sheet.map(Sheet::json),
    })
}

/// The costs of one usage row under `sheet`, as the four strings a `CostRow` carries.
fn row_costs(sheet: &Sheet, s: &Syn) -> [String; 4] {
    let d = minor_digits(&sheet.currency);
    let c = row_cost(sheet, s);
    [
        round_half_up(&c[0], d),
        round_half_up(&c[1], d),
        round_half_up(&c[2], d),
        round_half_up(&c[0].add(&c[1]).add(&c[2]), d),
    ]
}

fn cost_strings(item: &Value) -> [String; 4] {
    ["cpu", "memory", "disk", "total"].map(|k| {
        item[k]
            .as_str()
            .unwrap_or_else(|| panic!("{k} of a cost row is not a string: {item}"))
            .to_string()
    })
}

fn tiny_ctl() -> Spec {
    Spec::exact(0.25, 512, 20)
}

fn worker(cores: f64) -> Spec {
    Spec::exact(cores, 4096, 50)
}

fn mq(group_by: &str) -> Vec<(String, String)> {
    let (s, e) = around_today();
    vec![
        ("start".into(), s),
        ("end".into(), e),
        ("group_by".into(), group_by.into()),
    ]
}

// ───────────────────────────── usage queries ─────────────────────────────

test! {
/// Every `group_by` key and combination, with and without day buckets: the grouped sums equal
/// an independent implementation over the same rows (v2.md §11.12; usage.md "How it is stored").
/// `instance_type` of fabricated machines is `null`; its real value is checked in
/// `query_group_by_instance_type_reads_the_machine_facts`.
async fn query_every_group_by_key_and_combination_matches_the_oracle() {
    let f = solo(0, Cfg::default()).await;
    let fx = fixture();
    feed(&f, &fx.rows, 1).await;
    let api = f.api();
    let shapes: Vec<Vec<&str>> = vec![
        vec!["kind"],
        vec!["app_id"],
        vec!["cron"],
        vec!["volume"],
        vec!["machine_id"],
        vec!["instance_type"],
        vec!["label:team"],
        vec!["label:tier"],
        vec!["machine_label:capacity_type"],
        vec!["machine_label:tier"],
        vec!["app_id", "machine_id"],
        vec!["kind", "label:team", "machine_label:capacity_type"],
        vec!["cron", "volume", "app_id"],
        vec!["machine_label:capacity_type", "label:team"],
    ];
    let mut groups = 0;
    for shape in &shapes {
        for daily in [false, true] {
            let items = usage_in(
                &api,
                &fx.d1,
                &fx.d3,
                &shape.join(","),
                &[("daily", if daily { "true" } else { "false" })],
            )
            .await;
            let want = oracle(&fx.rows, shape, &[], daily, (&fx.d1, &fx.d3), None);
            assert_usage(&items, &want, shape, &format!("group_by {shape:?} daily={daily}"));
            groups += want.len();
        }
    }
    assert!(groups > 150, "the fixture must exercise many groups, got {groups}");
    // `group_by` repeated instead of comma separated is the same query.
    let r = api
        .call("GET", "/v2/usage")
        .queries(&[
            ("start", fx.d1.as_str()),
            ("end", fx.d3.as_str()),
            ("group_by", "app_id"),
            ("group_by", "kind"),
            ("limit", "1000"),
        ])
        .send()
        .await
        .ok();
    let want = oracle(&fx.rows, &["app_id", "kind"], &[], false, (&fx.d1, &fx.d3), None);
    assert_usage(
        r["items"].as_array().expect("items"),
        &want,
        &["app_id", "kind"],
        "repeated group_by",
    );
    // The default grouping is app_id.
    let r = api
        .call("GET", "/v2/usage")
        .queries(&[("start", fx.d1.as_str()), ("end", fx.d3.as_str())])
        .send()
        .await
        .ok();
    let want = oracle(&fx.rows, &["app_id"], &[], false, (&fx.d1, &fx.d3), None);
    assert_usage(r["items"].as_array().expect("items"), &want, &["app_id"], "default group_by");
    f.shutdown().await;
}
}

test! {
/// Label filters (one, two, none matching, a key no row has), range edges (inclusive on both
/// ends, one day, wider than the data, empty) and the shape of an empty answer.
async fn query_label_filters_and_range_edges_match_the_oracle() {
    let f = solo(0, Cfg::default()).await;
    let fx = fixture();
    feed(&f, &fx.rows, 1).await;
    let api = f.api();
    let (d1, d2, d3) = (&fx.d1, &fx.d2, &fx.d3);
    // Filters.
    let cases: Vec<(Vec<&str>, Vec<(&str, &str)>)> = vec![
        (vec!["app_id"], vec![("team", "a")]),
        (vec!["kind"], vec![("team", "a")]),
        (vec!["machine_id", "label:tier"], vec![("team", "a")]),
        (vec!["app_id"], vec![("team", "a"), ("tier", "data")]),
        (vec!["app_id", "label:team"], vec![("team", "c")]),
        (vec!["app_id"], vec![("team", "zzz")]),
        (vec!["app_id"], vec![("nokey", "x")]),
    ];
    for (shape, labels) in &cases {
        let extra: Vec<(&str, String)> = labels.iter().map(|(k, v)| ("label", format!("{k}={v}"))).collect();
        let extra_ref: Vec<(&str, &str)> = extra.iter().map(|(k, v)| (*k, v.as_str())).collect();
        let items = usage_in(&api, d1, d3, &shape.join(","), &extra_ref).await;
        let want = oracle(&fx.rows, shape, labels, false, (d1, d3), None);
        assert_usage(&items, &want, shape, &format!("{shape:?} filtered by {labels:?}"));
    }
    // A filter excludes machine rows: they carry no workload labels.
    let kinds = usage_in(&api, d1, d3, "kind", &[("label", "team=a")]).await;
    assert!(by(&kinds, "kind", "machine").is_none(), "machine rows have no workload labels: {kinds:?}");
    // Range edges.
    let past = days_ago(40);
    let ranges: Vec<(String, String)> = vec![
        (d2.clone(), d2.clone()),
        (d1.clone(), d1.clone()),
        (d3.clone(), d3.clone()),
        (d1.clone(), d2.clone()),
        (d2.clone(), d3.clone()),
        (past.clone(), d3.clone()),
        (past.clone(), d1.clone()),
    ];
    for (s, e) in &ranges {
        for daily in [false, true] {
            let items = usage_in(&api, s, e, "kind", &[("daily", if daily { "true" } else { "false" })]).await;
            let want = oracle(&fx.rows, &["kind"], &[], daily, (s, e), None);
            assert_usage(&items, &want, &["kind"], &format!("range {s}..{e} daily={daily}"));
        }
    }
    // Days that hold nothing: an empty list, no cursor.
    let empty = api
        .call("GET", "/v2/usage")
        .queries(&[("start", days_ago(10).as_str()), ("end", days_ago(8).as_str()), ("group_by", "app_id")])
        .send()
        .await
        .ok();
    assert_eq!(empty["items"], json!([]), "{empty}");
    assert!(empty["next_page_token"].is_null(), "{empty}");
    f.shutdown().await;
}
}

test! {
/// Day buckets and `complete` (v2.md §9 `UsageRow`): `daily=true` returns one row per day in
/// ascending order with the `day`, `null` otherwise; rows of days that ended are `complete`, the
/// row of today is not; a total over a range that ends before today is `complete`, one that
/// includes today is not.
async fn query_daily_buckets_and_the_complete_flag() {
    clear_of_midnight().await;
    let f = solo(0, Cfg::default()).await;
    let fx = fixture();
    feed(&f, &fx.rows, 1).await;
    let api = f.api();
    let today = day_of(now_ms());
    // The node's own machine meter fills today's row.
    wait_until(SHORT, "today's machine row", || async {
        let rows = usage_in(&api, &today, &today, "kind", &[]).await;
        by(&rows, "kind", "machine").map(|_| ())
    })
    .await;
    let daily = usage_in(&api, &fx.d1, &today, "kind", &[("daily", "true")]).await;
    let days: Vec<&str> = daily.iter().filter_map(|r| r["day"].as_str()).collect();
    assert_eq!(days.len(), daily.len(), "every daily row names its day: {daily:?}");
    let mut sorted = days.clone();
    sorted.sort();
    assert_eq!(days, sorted, "daily rows come in ascending day order");
    for r in &daily {
        let day = r["day"].as_str().expect("day");
        assert_eq!(
            r["complete"],
            json!(day < today.as_str()),
            "complete is true exactly for days that ended: {r}"
        );
    }
    assert!(daily.iter().any(|r| r["day"] == json!(today)), "today has a row: {daily:?}");
    for d in [&fx.d1, &fx.d2, &fx.d3] {
        assert!(daily.iter().any(|r| r["day"] == json!(d)), "{d} has a row");
    }
    // Totals: no day, `complete` by the end of the range.
    let ended = usage_in(&api, &fx.d1, &fx.d3, "kind", &[]).await;
    assert!(!ended.is_empty() && ended.iter().all(|r| r["day"].is_null() && r["complete"] == json!(true)), "{ended:?}");
    let open = usage_in(&api, &fx.d1, &today, "kind", &[]).await;
    assert!(!open.is_empty() && open.iter().all(|r| r["day"].is_null() && r["complete"] == json!(false)), "{open:?}");
    f.shutdown().await;
}
}

test! {
/// Pagination of `GET /v2/usage` (v2.md §1): pages of 4 follow the sealed `page_token` and
/// together hold exactly the unpaginated list in the same order; a token that was altered, that
/// belongs to another query, that is not sealed, and a bad `limit` are `invalid`.
async fn query_pagination_follows_the_sealed_token_and_refuses_foreign_ones() {
    let f = solo(0, Cfg::default()).await;
    let fx = fixture();
    feed(&f, &fx.rows, 1).await;
    let api = f.api();
    let (d1, d3) = (fx.d1.as_str(), fx.d3.as_str());
    let all = usage_in(&api, d1, d3, "app_id,machine_id", &[("daily", "true")]).await;
    assert!(all.len() >= 12, "enough groups to page: {}", all.len());
    let page = |limit: &str, token: Option<&str>, gb: &str| {
        let mut call = api.call("GET", "/v2/usage").queries(&[
            ("start", d1),
            ("end", d3),
            ("group_by", gb),
            ("daily", "true"),
            ("limit", limit),
        ]);
        if let Some(t) = token {
            call = call.query("page_token", t);
        }
        call
    };
    let mut got: Vec<Value> = Vec::new();
    let mut token: Option<String> = None;
    let mut first_token: Option<String> = None;
    let mut pages = 0;
    loop {
        let r = page("4", token.as_deref(), "app_id,machine_id").send().await.ok();
        let items = r["items"].as_array().expect("items").clone();
        assert!(!items.is_empty() && items.len() <= 4, "page {pages}: {r}");
        got.extend(items);
        pages += 1;
        match r["next_page_token"].as_str() {
            Some(t) => {
                assert!(t.starts_with("pc1."), "sealed token: {t}");
                first_token.get_or_insert(t.to_string());
                token = Some(t.to_string());
            }
            None => break,
        }
        assert!(pages < 100, "the traversal does not end");
    }
    assert!(pages >= 3, "the data needs several pages, got {pages}");
    assert_eq!(got, all, "the pages concatenate to the whole list, in order, without repeats");
    let t1 = first_token.expect("a first token");
    // Altered token.
    let mut bad = t1.clone();
    let last = bad.pop().expect("char");
    bad.push(if last == 'A' { 'B' } else { 'A' });
    page("4", Some(&bad), "app_id,machine_id").send().await.expect_error(400, "invalid");
    // Another query.
    page("4", Some(&t1), "app_id").send().await.expect_error(400, "invalid");
    let other_range = api
        .call("GET", "/v2/usage")
        .queries(&[("start", d1), ("end", fx.d2.as_str()), ("group_by", "app_id,machine_id"), ("daily", "true"), ("limit", "4"), ("page_token", t1.as_str())])
        .send()
        .await;
    other_range.expect_error(400, "invalid");
    // Not sealed at all, and the bad limits.
    page("4", Some("o4"), "app_id,machine_id").send().await.expect_error(400, "invalid");
    page("0", None, "app_id,machine_id").send().await.expect_error(400, "invalid");
    page("many", None, "app_id,machine_id").send().await.expect_error(400, "invalid");
    // Control: the genuine token still works (the refusals were about the tokens).
    let again = page("4", Some(&t1), "app_id,machine_id").send().await.ok();
    assert_eq!(again["items"].as_array().expect("items").len(), 4, "{again}");
    f.shutdown().await;
}
}

test! {
/// Validation of the usage query: each bad input is `invalid` (400) with the path of the
/// offending parameter (v2.md §5, §11.12).
async fn query_validation_errors_carry_the_path() {
    let f = solo(0, Cfg::default()).await;
    let api = f.api();
    let q = |params: &[(&str, &str)]| {
        let params: Vec<(String, String)> = params.iter().map(|(k, v)| (k.to_string(), v.to_string())).collect();
        let api = api.clone();
        async move {
            let r: Vec<(&str, &str)> = params.iter().map(|(k, v)| (k.as_str(), v.as_str())).collect();
            api.call("GET", "/v2/usage").queries(&r).send().await
        }
    };
    let cases: Vec<(Vec<(&str, &str)>, &str)> = vec![
        (vec![], "start"),
        (vec![("start", "2026-01-01")], "end"),
        (vec![("start", "2026-13-01"), ("end", "2026-12-01")], "start"),
        (vec![("start", "26-1-1"), ("end", "2026-12-01")], "start"),
        (vec![("start", "2026-01-01"), ("end", "tomorrow")], "end"),
        (vec![("start", "2026-12-05"), ("end", "2026-12-04")], "end"),
        (vec![("start", "2026-12-01"), ("end", "2026-12-04"), ("group_by", "bogus")], "group_by[0]"),
        (vec![("start", "2026-12-01"), ("end", "2026-12-04"), ("group_by", "app_id,bogus")], "group_by[1]"),
        (vec![("start", "2026-12-01"), ("end", "2026-12-04"), ("group_by", "")], "group_by"),
        (vec![("start", "2026-12-01"), ("end", "2026-12-04"), ("label", "novalue")], "label"),
        (vec![("start", "2026-12-01"), ("end", "2026-12-04"), ("daily", "maybe")], "daily"),
    ];
    for (params, path) in &cases {
        let r = q(params).await;
        let e = r.expect_error(400, "invalid");
        assert_eq!(e.path.as_deref(), Some(*path), "path for {params:?}: {}", r.summary());
    }
    // The same checks on `usage:costs`, with an inline sheet where the sheet is the subject.
    let ok_sheet = Sheet::new("USD", None, vec![rule(&[], "1", "1", "1")]);
    let costs = |body: Value| {
        let api = api.clone();
        async move { api.post("/v2/usage:costs", body).await }
    };
    let base = |gb: Value| json!({"start": "2026-12-01", "end": "2026-12-04", "group_by": gb, "prices": ok_sheet.json()});
    let r = costs(base(json!([]))).await;
    assert_eq!(r.expect_error(400, "invalid").path.as_deref(), Some("group_by"), "{}", r.summary());
    let r = costs(base(json!(["app_id", "nope"]))).await;
    assert_eq!(r.expect_error(400, "invalid").path.as_deref(), Some("group_by[1]"), "{}", r.summary());
    let mut b = base(json!(["app_id"]));
    b["start"] = json!("2026-12-09");
    let r = costs(b).await;
    assert_eq!(r.expect_error(400, "invalid").path.as_deref(), Some("end"), "{}", r.summary());
    let mut b = base(json!(["app_id"]));
    b["end"] = json!("2026-02-30");
    let r = costs(b).await;
    assert_eq!(r.expect_error(400, "invalid").path.as_deref(), Some("end"), "{}", r.summary());
    let mut b = base(json!(["app_id"]));
    b["prices"]["currency"] = json!("usd");
    let r = costs(b).await;
    assert_eq!(r.expect_error(400, "invalid").path.as_deref(), Some("prices.currency"), "{}", r.summary());
    f.shutdown().await;
}
}

test! {
/// A `read` credential may query usage and costs (v2.md §11.12: scope R, kind read) but not
/// write prices; no credential is `unauthenticated`.
async fn read_scope_may_query_usage_and_costs_but_not_write_prices() {
    let f = solo(1, Cfg::default()).await;
    let fx = fixture();
    feed(&f, &fx.rows, 1).await;
    let read = scoped_credential(&f.c, 0, "read").await;
    let ro = V2::node_tls(&f.c, 0, Some(&read));
    let r = ro
        .call("GET", "/v2/usage")
        .queries(&[("start", fx.d1.as_str()), ("end", fx.d3.as_str()), ("group_by", "app_id")])
        .send()
        .await;
    assert_eq!(r.status, 200, "{}", r.summary());
    assert!(!r.items().is_empty());
    let sheet = digits_sheet("USD", None);
    let r = ro.post("/v2/usage:costs", cost_body(&fx.d1, &fx.d3, &["app_id"], &[], false, Some(&sheet))).await;
    assert_eq!(r.status, 200, "{}", r.summary());
    assert!(!r.items().is_empty());
    // Reading prices is a read; there is none yet.
    ro.get("/v2/prices").await.expect_error(404, "not_found");
    // Writing is not.
    ro.put("/v2/prices", sheet.json()).await.expect_error(403, "forbidden");
    ro.delete("/v2/prices").await.expect_error(403, "forbidden");
    // Control: the admin may.
    assert_eq!(f.api().put("/v2/prices", sheet.json()).await.status, 200);
    // No credential at all.
    let anon = f.api().with_bearer(None);
    anon.get("/v2/usage?start=2026-01-01&end=2026-01-02").await.expect_error(401, "unauthenticated");
    f.shutdown().await;
}
}

test! {
/// `instance_type` groups by the machine's facts (the value is read from the machine record, not
/// stored in rows): a machine that reports an instance type shows its idle capacity under it,
/// the others under `null`.
async fn query_group_by_instance_type_reads_the_machine_facts() {
    clear_of_midnight().await;
    let specs = vec![Spec::roomy(), Spec::roomy(), Spec::roomy()];
    let f = fleet(0, specs.clone(), 1, Cfg::default()).await;
    f.wait_measured(1).await;
    let mut rep = specs[1].report();
    rep.facts.instance_type = Some("c5.large".into());
    f.c.nodes[1]
        .node
        .as_ref()
        .expect("node")
        .local
        .put(nabedra_container_apps::cluster::keys::FACTS, &serde_json::to_vec(&rep).expect("facts"))
        .expect("write facts");
    let id1 = f.id(1);
    let api = f.api();
    wait_until(LONG, "the machine record shows its instance type", || {
        let api = api.clone();
        let id1 = id1.clone();
        async move {
            let m = api.get(&format!("/v2/machines/{id1}")).await;
            (m.status == 200 && m.json["instance_type"] == json!("c5.large")).then_some(())
        }
    })
    .await;
    // The usage inbox is per node now, so every machine's first report arrives on its own
    // schedule: wait until each of the three machines has its row (the typed one under its
    // type, both others under `null`), not for any one untyped row.
    let (id0, id2) = (f.id(0), f.id(2));
    wait_until(LONG, "usage rows of all three machines", || {
        let (api, id0, id1, id2) = (api.clone(), id0.clone(), id1.clone(), id2.clone());
        async move {
            let rows = usage(&api, "instance_type,machine_id", &[]).await;
            let typed = |m: &str, ty: Value| {
                rows.iter()
                    .any(|r| r["group"]["machine_id"] == json!(m) && r["group"]["instance_type"] == ty)
            };
            let id1_idle = rows
                .iter()
                .any(|r| r["group"]["machine_id"] == json!(id1) && qty(r)[1] > 0);
            (typed(&id1, json!("c5.large"))
                && id1_idle
                && typed(&id0, Value::Null)
                && typed(&id2, Value::Null))
            .then_some(())
        }
    })
    .await;
    let rows = usage(&api, "instance_type", &[]).await;
    let typed = by(&rows, "instance_type", "c5.large").expect("typed group");
    assert!(qty(typed)[1] > 0, "the machine's idle CPU is under its type: {typed}");
    // Control: the typed group holds that machine and no other; the two others are untyped.
    let by_machine = usage(&api, "instance_type,machine_id", &[]).await;
    let machines_of = |ty: Option<&str>| -> Vec<String> {
        let mut v: Vec<String> = by_machine
            .iter()
            .filter(|r| match ty {
                Some(t) => r["group"]["instance_type"] == json!(t),
                None => r["group"]["instance_type"].is_null(),
            })
            .filter_map(|r| r["group"]["machine_id"].as_str().map(str::to_string))
            .collect();
        v.sort();
        v
    };
    assert_eq!(machines_of(Some("c5.large")), vec![id1.clone()]);
    let mut others = vec![f.id(0), f.id(2)];
    others.sort();
    assert_eq!(machines_of(None), others);
    f.shutdown().await;
}
}

// ───────────────────────────── synthetic: idle, labels, duplicates ─────────────────────────────

test! {
/// COR-325 [B] (rows): a `machine` row is returned as its idle capacity: capacity minus what app
/// and cron rows reserved on the same machine, day and machine labels, never below zero; only
/// the reserved columns carry a value; rows under other machine labels do not count against
/// it (workers report no volume rows: the leader writes those, see `cor321`). Idle is priced on capacity minus reservations under every basis.
async fn cor325_machine_rows_report_idle_capacity_never_below_zero() {
    let f = solo(1, Cfg::default()).await;
    let d = days_ago(2);
    let (m, n) = (fake_machine(10), fake_machine(11));
    let spot = [("capacity_type", "spot")];
    let od = [("capacity_type", "on-demand")];
    let core = DAYU; // one core for the day, in core-ms
    let gib = 1024 * DAYU; // one GiB for the day, in MiB-ms
    let rows = vec![
        // M, labels spot: 8 cores and 16 GiB; reserved 3 + 1 cores (app, app) and 0.5 (cron).
        syn(&d, "machine", "", m, &[], &spot, [0, 8 * core, 0, 0, 16 * gib, 0, 0, 0]),
        syn(&d, "app", "x1", m, &[("u", "1")], &spot, [DAYU, 3 * core, core, 0, 4 * gib, gib, 0, 0]),
        syn(&d, "app", "x2", m, &[("u", "1")], &spot, [DAYU, core, core / 2, 0, gib, gib / 2, 0, 0]),
        syn(&d, "cron", "c1", m, &[("u", "1")], &spot, [DAYU, core / 2, 0, 0, gib / 2, 0, 0, 0]),
        // M after a relabel: 2 cores, 4 GiB under on-demand; the app reserved under spot above
        // does not count against this row.
        syn(&d, "machine", "", m, &[], &od, [0, 2 * core, 0, 0, 4 * gib, 0, 0, 0]),
        // N: 2 cores, 4 GiB; its app reserves 3 cores (more than capacity) and 1 GiB.
        syn(&d, "machine", "", n, &[], &[], [0, 2 * core, 0, 0, 4 * gib, 0, 0, 0]),
        syn(&d, "app", "y1", n, &[("u", "1")], &[], [DAYU, 3 * core, 0, 0, gib, 0, 0, 0]),
    ];
    feed(&f, &rows, 1).await;
    let api = f.api();
    let machines = usage_in(&api, &d, &d, "machine_id,kind", &[]).await;
    let idle = |id: u64| {
        let r = machines
            .iter()
            .find(|r| r["group"]["machine_id"] == json!(machine_str(id)) && r["group"]["kind"] == json!("machine"))
            .unwrap_or_else(|| panic!("no machine row for {id}: {machines:?}"));
        qty(r)
    };
    // M: spot row 8-4.5 cores and 16-5.5 GiB, on-demand row untouched: 2 cores and 4 GiB.
    let want_m = [0, (8 * core - 4 * core - core / 2) + 2 * core, 0, 0, (16 * gib - 4 * gib - gib - gib / 2) + 4 * gib, 0, 0, 0];
    assert_eq!(idle(m), want_m, "idle of the machine whose rows were relabelled");
    // N: reserved CPU above capacity: zero idle CPU (not negative, not wrapped); memory 3 GiB.
    assert_eq!(idle(n), [0, 0, 0, 0, 3 * gib, 0, 0, 0], "idle of the over-reserved machine");
    // Grouping by the label separates the two rows of M.
    let by_label = usage_in(&api, &d, &d, "machine_id,machine_label:capacity_type", &[]).await;
    let _ = by_label;
    let by_label = usage_in(&api, &d, &d, "machine_id,kind,machine_label:capacity_type", &[]).await;
    let spot_row = by_label
        .iter()
        .find(|r| {
            r["group"]["machine_id"] == json!(machine_str(m))
                && r["group"]["kind"] == json!("machine")
                && r["group"]["machine_label:capacity_type"] == json!("spot")
        })
        .expect("spot row of M");
    assert_eq!(qty(spot_row)[1], 8 * core - 4 * core - core / 2, "{spot_row}");
    assert_eq!(qty(spot_row)[4], 16 * gib - 4 * gib - gib - gib / 2, "{spot_row}");
    // The oracle agrees on every shape of this fixture (and on the apps' own rows).
    for shape in [vec!["kind"], vec!["machine_id", "kind"], vec!["app_id"], vec!["machine_label:capacity_type", "kind"]] {
        let items = usage_in(&api, &d, &d, &shape.join(","), &[]).await;
        let want = oracle(&rows, &shape, &[], false, (&d, &d), None);
        assert_usage(&items, &want, &shape, &format!("{shape:?}"));
    }
    // Costs: the idle row is priced on capacity minus reservations, identically under every basis;
    // the apps' cost changes with the basis. Prices are per core-hour and GiB-hour.
    let mut idle_cost: Option<Value> = None;
    for basis in ["reserved", "used", "reserved+burst"] {
        let sheet = Sheet::new("USD", Some(basis), vec![rule(&[], "0.04", "0.005", "0.1")]);
        let items = costs_all(&api, cost_body(&d, &d, &["kind"], &[], false, Some(&sheet))).await;
        let want = oracle(&rows, &["kind"], &[], false, (&d, &d), Some(&sheet));
        assert_costs(&items, &want, &["kind"], "USD", &format!("basis {basis}"));
        let machine = items.iter().find(|r| r["group"]["kind"] == json!("machine")).expect("machine cost").clone();
        match &idle_cost {
            None => idle_cost = Some(machine),
            Some(first) => assert_eq!(first, &machine, "idle cost must not depend on the basis ({basis})"),
        }
    }
    // Control: with the idle rows computed from the raw capacity (not minus reservations) the
    // figures would differ: the raw machine rows reserve 8+2+2 cores, idle holds 8+... fewer.
    let raw_cpu = 8 * core + 2 * core + 2 * core;
    let got_cpu = qty(&usage_in(&api, &d, &d, "kind", &[]).await.into_iter().find(|r| r["group"]["kind"] == json!("machine")).expect("machine"))[1];
    assert!(got_cpu < raw_cpu, "idle {got_cpu} must be below raw capacity {raw_cpu}");
    f.shutdown().await;
}
}

test! {
/// COR-320 [B] (rows): a row stores the labels that applied while it accumulated. An app that
/// changes its label in the middle of a day has one row under each label, a machine that changes
/// its labels one row under each set; grouping and the `label` filter see the labels of the time.
async fn cor320_rows_keep_the_labels_in_force_when_they_accrued() {
    let f = solo(1, Cfg::default()).await;
    let fx = fixture();
    feed(&f, &fx.rows, 1).await;
    let api = f.api();
    let api_b = fx.rows.iter().find(|r| r.day == fx.d3 && r.resource == "api" && r.labels.get("team").map(String::as_str) == Some("b")).expect("api b").q;
    let api_c = fx.rows.iter().find(|r| r.day == fx.d3 && r.resource == "api" && r.labels.get("team").map(String::as_str) == Some("c")).expect("api c").q;
    let rows = usage_in(&api, &fx.d3, &fx.d3, "app_id,label:team", &[]).await;
    let get = |team: &str| {
        let r = rows
            .iter()
            .find(|r| r["group"]["app_id"] == json!("api") && r["group"]["label:team"] == json!(team))
            .unwrap_or_else(|| panic!("api under team {team}: {rows:?}"));
        qty(r)
    };
    assert_eq!(get("b"), api_b, "the part before the change keeps its label");
    assert_eq!(get("c"), api_c, "the part after the change is under the new label");
    // The filter sees the labels of each time.
    let c_only = usage_in(&api, &fx.d3, &fx.d3, "app_id", &[("label", "team=c")]).await;
    assert_eq!(c_only.len(), 1, "{c_only:?}");
    assert_eq!(qty(&c_only[0]), api_c);
    // Machine 4 changes its labels in the middle of day 2.
    let m4 = machine_str(fake_machine(4));
    let rows = usage_in(&api, &fx.d2, &fx.d2, "machine_id,app_id,machine_label:capacity_type", &[]).await;
    let parts: Vec<&Value> = rows.iter().filter(|r| r["group"]["machine_id"] == json!(m4) && r["group"]["app_id"] == json!("web")).collect();
    assert_eq!(parts.len(), 2, "two machine label sets, two rows: {parts:?}");
    let spot = parts.iter().find(|r| r["group"]["machine_label:capacity_type"] == json!("spot")).expect("spot part");
    let od = parts.iter().find(|r| r["group"]["machine_label:capacity_type"] == json!("on-demand")).expect("on-demand part");
    let want_spot = fx.rows.iter().find(|r| r.day == fx.d2 && r.machine == fake_machine(4) && r.kind == "app" && r.mlabels.contains_key("capacity_type") && !r.mlabels.contains_key("zzz") && r.mlabels["capacity_type"] == "spot").expect("web on m4 spot").q;
    let want_od = fx.rows.iter().find(|r| r.day == fx.d2 && r.machine == fake_machine(4) && r.kind == "app" && r.mlabels.get("capacity_type").map(String::as_str) == Some("on-demand")).expect("web on m4 od").q;
    assert_eq!(qty(spot), want_spot);
    assert_eq!(qty(od), want_od);
    f.shutdown().await;
}
}

test! {
/// IDM-303 [B]: workers report cumulative day totals with increasing sequence numbers. A
/// duplicate report, a resent one, an older one arriving late and a report that is behind in some
/// columns never add to a committed total and never lower it: each column holds the largest
/// total received, and a report whose sequence is not above the committed one is skipped. The
/// sequence is per machine.
async fn idm303_duplicate_resent_and_out_of_order_reports_never_double_count_or_lower() {
    let f = solo(1, Cfg::default()).await;
    let d = days_ago(2);
    let (m, n) = (fake_machine(20), fake_machine(21));
    let row = |machine: u64, q: [u64; 8]| syn(&d, "app", "dup", machine, &[("idm", "1")], &[], q);
    let a = [1000, 500, 400, 30, 2_000, 1_500, 90, 0];
    let b = [2500, 1250, 900, 60, 5_000, 3_000, 180, 0];
    let api = f.api();
    let read = || async {
        let rows = usage_in(&api, &d, &d, "machine_id,app_id", &[("label", "idm=1")]).await;
        rows.iter().map(|r| (r["group"]["machine_id"].as_str().expect("machine").to_string(), qty(r))).collect::<std::collections::BTreeMap<_, _>>()
    };
    let mut seen_max = [0u64; 8];
    let mut check = |got: [u64; 8]| {
        for i in 0..8 {
            assert!(got[i] >= seen_max[i], "column {} fell from {} to {}", FIELDS[i], seen_max[i], got[i]);
            seen_max[i] = got[i];
        }
    };
    feed(&f, &[row(m, a)], 1).await;
    let got = read().await;
    assert_eq!(got[&machine_str(m)], a, "first report");
    check(a);
    // The same report again: nothing is added.
    feed(&f, &[row(m, a)], 1).await;
    assert_eq!(read().await[&machine_str(m)], a, "duplicate report");
    // A newer cumulative total replaces; it is not added.
    feed(&f, &[row(m, b)], 2).await;
    let got = read().await[&machine_str(m)];
    assert_eq!(got, b, "newer cumulative total");
    check(got);
    // Resent, and an older report arriving after the newer one: no change.
    feed(&f, &[row(m, b)], 2).await;
    feed(&f, &[row(m, a)], 1).await;
    assert_eq!(read().await[&machine_str(m)], b, "resent and out-of-order reports");
    // A report ahead in some columns and behind in others: each column keeps its largest.
    let mixed = [b[0] - 100, b[1] + 7, b[2] - 5, b[3] + 1, b[4], b[5] + 11, b[6] - 9, 4];
    feed(&f, &[row(m, mixed)], 3).await;
    let want: Vec<u64> = (0..8).map(|i| b[i].max(mixed[i])).collect();
    let got = read().await[&machine_str(m)];
    assert_eq!(got.to_vec(), want, "per-column maximum");
    check(got);
    // A sequence not above the committed one is skipped as a whole, even with larger values.
    let huge = [9_999_999; 8];
    feed(&f, &[row(m, huge)], 3).await;
    feed(&f, &[row(m, huge)], 2).await;
    assert_eq!(read().await[&machine_str(m)].to_vec(), want, "stale sequences are skipped whole");
    // The sequence is per machine: another machine's first report applies although this
    // machine's committed sequence is 3, and totals of different machines add up.
    feed(&f, &[row(n, a)], 1).await;
    let both = read().await;
    assert_eq!(both[&machine_str(n)], a);
    assert_eq!(both[&machine_str(m)].to_vec(), want);
    let total = usage_in(&api, &d, &d, "app_id", &[("label", "idm=1")]).await;
    let sum: Vec<u64> = (0..8).map(|i| want[i] + a[i]).collect();
    assert_eq!(qty(&total[0]).to_vec(), sum, "one app, two machines: the machines' totals add");
    // Control: the add-every-report model after the six reports of machine M would have reached
    // far above the committed total.
    assert!(a[0] + a[0] + b[0] + b[0] + a[0] + mixed[0] > want[0] * 2, "the control is not vacuous");
    f.shutdown().await;
}
}

// ───────────────────────────── retention ─────────────────────────────

test! {
/// RES-304: rows older than the retention are trimmed on every controller and the boundary
/// day stays (a row of day D is removed once D < today - retention); newer rows are untouched.
async fn res304_rows_older_than_the_retention_are_trimmed_and_the_boundary_day_stays() {
    clear_of_midnight().await;
    let f = solo(1, Cfg { retention: Some(30), ..Cfg::default() }).await;
    let ages = [0i64, 1, 29, 30, 31, 32, 45];
    let m = fake_machine(40);
    let rows: Vec<Syn> = ages
        .iter()
        .map(|a| syn(&days_ago(*a), "app", "ret", m, &[("ret", "1")], &[], [1000 + *a as u64, 10, 5, 1, 20, 10, 2, 0]))
        .collect();
    feed(&f, &rows, 1).await;
    let api = f.api();
    let wide = (days_ago(60), days_ago(0));
    let read = || async {
        usage_in(&api, &wide.0, &wide.1, "app_id", &[("label", "ret=1"), ("daily", "true")]).await
    };
    wait_until(LONG, "rows older than 30 days are trimmed", || async {
        let days: Vec<String> = read().await.iter().filter_map(|r| r["day"].as_str().map(str::to_string)).collect();
        (!days.contains(&days_ago(31)) && !days.contains(&days_ago(32)) && !days.contains(&days_ago(45))).then_some(())
    })
    .await;
    // Give the trimming a few more ticks: what stays, stays.
    sleep(4_000).await;
    let left = read().await;
    let days: Vec<String> = left.iter().filter_map(|r| r["day"].as_str().map(str::to_string)).collect();
    let want: Vec<String> = [30i64, 29, 1, 0].iter().map(|a| days_ago(*a)).collect();
    assert_eq!(days, want, "exactly the rows inside the retention remain, boundary day included: {left:?}");
    for r in &left {
        let age = ages.iter().find(|a| days_ago(**a) == r["day"].as_str().expect("day")).expect("age");
        assert_eq!(qty(r)[0], 1000 + *age as u64, "retained rows are untouched: {r}");
    }
    f.shutdown().await;
}
}

test! {
/// RES-304: the cluster setting `usage_retention_days` overrides the node default (30 here), in
/// both directions, and removing the setting returns to the default.
async fn res304_the_cluster_setting_overrides_the_node_default_retention() {
    clear_of_midnight().await;
    let f = solo(1, Cfg { retention: Some(30), settle_ms: Some(700), ..Cfg::default() }).await;
    let fr = &f;
    let set = move |v: Value| async move {
        propose(fr, Command::SetClusterConfig { key: "usage_retention_days".into(), value: v }).await;
    };
    set(json!(400)).await;
    let ages = [0i64, 5, 10, 11, 35, 100, 399, 401];
    let m = fake_machine(41);
    let rows: Vec<Syn> = ages
        .iter()
        .map(|a| syn(&days_ago(*a), "app", "ovr", m, &[("ovr", "1")], &[], [7 + *a as u64, 0, 0, 0, 0, 0, 0, 0]))
        .collect();
    feed(&f, &rows, 1).await;
    let api = f.api();
    let wide = (days_ago(500), days_ago(0));
    let days = || async {
        usage_in(&api, &wide.0, &wide.1, "app_id", &[("label", "ovr=1"), ("daily", "true")])
            .await
            .iter()
            .filter_map(|r| r["day"].as_str().map(str::to_string))
            .collect::<Vec<String>>()
    };
    let has = |ds: &[String], a: i64| ds.contains(&days_ago(a));
    // 400 days: the oldest row (401) goes, those the node default (30) would drop stay.
    wait_until(LONG, "the 401-day-old row is trimmed", || async { (!has(&days().await, 401)).then_some(()) }).await;
    sleep(3_000).await;
    let ds = days().await;
    for a in [0, 5, 10, 11, 35, 100, 399] {
        assert!(has(&ds, a), "age {a} stays under a 400 day setting: {ds:?}");
    }
    // 10 days: everything older goes.
    set(json!(10)).await;
    wait_until(LONG, "rows older than 10 days are trimmed", || async {
        let ds = days().await;
        (!has(&ds, 11) && !has(&ds, 35) && !has(&ds, 100) && !has(&ds, 399)).then_some(())
    })
    .await;
    sleep(3_000).await;
    let ds = days().await;
    assert_eq!(ds.len(), 3, "ages 0, 5 and 10 remain: {ds:?}");
    for a in [0, 5, 10] {
        assert!(has(&ds, a), "age {a} stays (boundary day included): {ds:?}");
    }
    // Without the setting the node default applies again (nothing newer than 30 days is lost).
    set(Value::Null).await;
    sleep(3_000).await;
    let ds = days().await;
    assert_eq!(ds.len(), 3, "the remaining rows are inside both limits: {ds:?}");
    f.shutdown().await;
}
}

// ───────────────────────────── replication: late joiner, restart, restore ─────────────────────────────

test! {
/// REC-301 [B]: every controller holds the same usage rows and answers `usage` and `costs`
/// identically: the two voters of a running cluster, a third controller that joins after the log
/// compacted (small `snapshot_logs_since_last`), and a controller that was down while usage was
/// committed and catches up when it starts again.
async fn rec301_late_joiner_and_restarted_controller_hold_the_same_usage_rows() {
    let specs = vec![Spec::roomy(); 3];
    let cfg = Cfg { snapshot: Some(30), late: vec![2], ..Cfg::default() };
    let mut f = fleet(2, specs.clone(), 3, cfg).await;
    let fx = fixture();
    let mut all = fx.rows.clone();
    feed(&f, &fx.rows, 1).await;
    // Many small entries, so the log compacts long before the third controller joins.
    for i in 0..90u64 {
        let r = syn(&fx.d3, "app", "tiny", fake_machine(100 + i), &[("tiny", "1")], &[], [i + 1, i, 0, 0, 2 * i, 0, 0, 0]);
        feed(&f, std::slice::from_ref(&r), 1).await;
        all.push(r);
    }
    f.join_controller(2, nabedra_container_apps::types::ReserveRequest::default()).await;
    f.inject(2, &specs[2]).await;
    f.wait_applied(2, &specs[2]).await;
    f.c.wait_voters(3).await;
    let sheet = digits_sheet("USD", None);
    let shapes: Vec<Vec<&str>> = vec![vec!["app_id"], vec!["machine_id", "kind"], vec!["label:team", "machine_label:capacity_type"]];
    let same = |f: &Fleet, nodes: Vec<usize>, all: Vec<Syn>| {
        let fx_days = (fx.d1.clone(), fx.d3.clone());
        let sheet = sheet.clone();
        let shapes = shapes.clone();
        let api_of: Vec<V2> = nodes.iter().map(|i| f.v2(*i)).collect();
        async move {
            for (k, api) in api_of.iter().enumerate() {
                for shape in &shapes {
                    let items = usage_in(api, &fx_days.0, &fx_days.1, &shape.join(","), &[("daily", "true")]).await;
                    let want = oracle(&all, shape, &[], true, (&fx_days.0, &fx_days.1), None);
                    assert_usage(&items, &want, shape, &format!("node #{k} {shape:?}"));
                    let items = costs_all(api, cost_body(&fx_days.0, &fx_days.1, shape, &[], true, Some(&sheet))).await;
                    let want = oracle(&all, shape, &[], true, (&fx_days.0, &fx_days.1), Some(&sheet));
                    assert_costs(&items, &want, shape, "USD", &format!("node #{k} costs {shape:?}"));
                }
            }
        }
    };
    same(&f, vec![0, 1, 2], all.clone()).await;
    // A controller that is down while usage keeps committing.
    f.c.kill(1).await;
    let late = syn(&fx.d3, "app", "late", fake_machine(300), &[("late", "1")], &[], [5, 6, 7, 8, 9, 10, 11, 0]);
    let bumped = {
        let mut r = fx.rows[0].clone();
        r.q[1] += 123_456;
        r
    };
    feed(&f, &[late.clone(), bumped.clone()], 2).await;
    all.push(late);
    // The bumped row replaces the original in the oracle (cumulative totals: larger value wins).
    let at = all.iter().position(|r| r.day == bumped.day && r.kind == bumped.kind && r.resource == bumped.resource && r.machine == bumped.machine && r.labels == bumped.labels && r.mlabels == bumped.mlabels).expect("row");
    all[at] = bumped;
    f.c.start(1).await;
    f.wait_local(1).await;
    same(&f, vec![0, 1, 2], all).await;
    f.shutdown().await;
}
}

test! {
/// REC-301 [B]: a cluster restored from a backup holds the usage rows as of the backup: the same
/// rows, the same `usage` and `costs` answers.
async fn rec301_a_restored_cluster_holds_the_usage_rows_of_the_backup() {
    let f = solo(1, Cfg::default()).await;
    let fx = fixture();
    feed(&f, &fx.rows, 1).await;
    let api = f.api();
    let sheet = digits_sheet("JPY", None);
    let shapes: Vec<Vec<&str>> = vec![vec!["app_id"], vec!["machine_id", "kind"], vec!["label:team", "machine_label:capacity_type"]];
    let mut before: Vec<(Vec<Value>, Vec<Value>)> = Vec::new();
    for shape in &shapes {
        let u = usage_in(&api, &fx.d1, &fx.d3, &shape.join(","), &[("daily", "true")]).await;
        let c = costs_all(&api, cost_body(&fx.d1, &fx.d3, shape, &[], true, Some(&sheet))).await;
        assert!(!u.is_empty() && !c.is_empty());
        before.push((u, c));
    }
    let keep = tempfile::tempdir().expect("tempdir");
    let backup = keep.path().join("backup.nca");
    let leader = f.c.leader().await;
    nabedra_container_apps::cluster::backup(f.c.nodes[leader].cluster(), &backup).await.expect("backup");
    let authority = support::cluster::restore_authority(f.c.nodes[leader].cluster(), keep.path().join("authority.json")).await;
    f.shutdown().await;

    let (guard, id) = mach::lane(1).await;
    let mut r = support::cluster::Cluster::new(id).await;
    r.add_node(support::cluster::NodeOpts::default()).await;
    r.init_with(
        0,
        nabedra_container_apps::cluster::InitOptions {
            name: "usage-restored".into(),
            advertise: r.nodes[0].advertise(),
            pod_cidr: "100.64.0.0/10".parse().expect("cidr"),
            machine_prefix: 24,
            restore: Some(backup),
            restore_authority: Some(authority),
            admin_sans: Vec::new(),
            reserve: Default::default(),
        },
    )
    .await;
    let cred = admin_credential(&r);
    let api = V2::node_tls(&r, 0, Some(&cred));
    wait_until(LONG, "the restored node answers usage", || {
        let api = api.clone();
        let (s, e) = (fx.d1.clone(), fx.d3.clone());
        async move {
            let r = api.call("GET", "/v2/usage").queries(&[("start", s.as_str()), ("end", e.as_str()), ("group_by", "app_id")]).send().await;
            (r.status == 200).then_some(())
        }
    })
    .await;
    for (shape, (u, c)) in shapes.iter().zip(before.iter()) {
        let u2 = usage_in(&api, &fx.d1, &fx.d3, &shape.join(","), &[("daily", "true")]).await;
        assert_eq!(&u2, u, "usage {shape:?} after the restore");
        let c2 = costs_all(&api, cost_body(&fx.d1, &fx.d3, shape, &[], true, Some(&sheet))).await;
        assert_eq!(&c2, c, "costs {shape:?} after the restore");
    }
    r.shutdown_all().await;
    drop(guard);
}
}

// ───────────────────────────── costs ─────────────────────────────

test! {
/// EDGE-309: costs are the exact rational value of the usage quantities and prices, rounded
/// half up once per returned row to the currency's minor unit: 2 digits (USD), 0 (JPY), 3 (KWD),
/// for several groupings, with and without day buckets, against an independent big-integer oracle.
async fn edge309_costs_equal_the_exact_oracle_for_0_2_and_3_digit_currencies() {
    let f = solo(2, Cfg::default()).await;
    let fx = fixture();
    feed(&f, &fx.rows, 1).await;
    let api = f.api();
    let shapes: Vec<Vec<&str>> = vec![
        vec!["app_id"],
        vec!["kind", "machine_id"],
        vec!["label:team"],
        vec!["machine_label:capacity_type", "app_id"],
    ];
    let mut compared = 0;
    for (currency, basis) in [("USD", None), ("JPY", Some("reserved")), ("KWD", Some("used")), ("USD", Some("reserved+burst"))] {
        let sheet = digits_sheet(currency, basis);
        for shape in &shapes {
            for daily in [false, true] {
                let items = costs_all(&api, cost_body(&fx.d1, &fx.d3, shape, &[], daily, Some(&sheet))).await;
                let want = oracle(&fx.rows, shape, &[], daily, (&fx.d1, &fx.d3), Some(&sheet));
                assert_costs(&items, &want, shape, currency, &format!("{currency} {basis:?} {shape:?} daily={daily}"));
                compared += items.len();
            }
        }
    }
    assert!(compared > 300, "compared {compared} cost rows");
    // The total of a group is the rounding of the exact sum, not the sum of the rounded parts:
    // find a group where the two differ (non-vacuous for this fixture).
    let sheet = digits_sheet("USD", None);
    let total = costs_all(&api, cost_body(&fx.d1, &fx.d3, &["app_id"], &[], false, Some(&sheet))).await;
    let daily = costs_all(&api, cost_body(&fx.d1, &fx.d3, &["app_id"], &[], true, Some(&sheet))).await;
    let cents = |s: &str| s.replace('.', "").parse::<i64>().expect("amount");
    let differs = total.iter().any(|t| {
        let app = &t["group"]["app_id"];
        let rounded_sum: i64 = daily.iter().filter(|d| &d["group"]["app_id"] == app).map(|d| cents(d["total"].as_str().expect("total"))).sum();
        rounded_sum != cents(t["total"].as_str().expect("total"))
    });
    assert!(differs, "the fixture shows a total that is not the sum of its rounded days");
    f.shutdown().await;
}
}

test! {
/// EDGE-309 (crafted): half-up on exact halves, rounded once from the exact sum: 0.005, 0.015 and
/// 0.025 USD become 0.01, 0.02 and 0.03 per day and the three days 0.045 become 0.05, not the 0.06
/// the rounded days add up to; the same for JPY (whole units) and KWD (3 digits); and 36 rows of
/// 0.04/36 USD each show "0.00" per machine and "0.04" together (exact value, one rounding).
async fn edge309_half_up_once_per_returned_row_from_the_exact_sum() {
    let f = solo(2, Cfg::default()).await;
    let (d1, d2, d3) = (days_ago(3), days_ago(2), days_ago(1));
    let unit = 3_600_000u64; // one core-hour in core-ms
    let m = fake_machine(50);
    let mut rows = vec![
        syn(&d1, "app", "half", m, &[("h", "1")], &[], [1, unit, 0, 0, 0, 0, 0, 0]),
        syn(&d2, "app", "half", m, &[("h", "1")], &[], [1, 3 * unit, 0, 0, 0, 0, 0, 0]),
        syn(&d3, "app", "half", m, &[("h", "1")], &[], [1, 5 * unit, 0, 0, 0, 0, 0, 0]),
    ];
    feed(&f, &rows, 1).await;
    let api = f.api();
    let run = |currency: &'static str, price: &'static str| {
        let api = api.clone();
        let (d1, d3) = (d1.clone(), d3.clone());
        async move {
            let sheet = Sheet::new(currency, Some("reserved"), vec![rule(&[], price, "0", "0")]);
            let daily = costs_all(&api, cost_body(&d1, &d3, &["app_id"], &[("h", "1")], true, Some(&sheet))).await;
            let total = costs_all(&api, cost_body(&d1, &d3, &["app_id"], &[("h", "1")], false, Some(&sheet))).await;
            (daily.iter().map(|r| r["total"].as_str().expect("total").to_string()).collect::<Vec<_>>(), total)
        }
    };
    let (days, total) = run("USD", "0.005").await;
    assert_eq!(days, ["0.01", "0.02", "0.03"], "half up per day");
    assert_eq!(total.len(), 1);
    assert_eq!(cost_strings(&total[0]), ["0.05", "0.00", "0.00", "0.05"], "0.045 rounds once");
    let (days, total) = run("JPY", "0.5").await;
    assert_eq!(days, ["1", "2", "3"], "JPY has no minor unit");
    assert_eq!(cost_strings(&total[0]), ["5", "0", "0", "5"], "4.5 yen rounds half up to 5");
    let (days, total) = run("KWD", "0.0005").await;
    assert_eq!(days, ["0.001", "0.002", "0.003"], "KWD has three digits");
    assert_eq!(cost_strings(&total[0]), ["0.005", "0.000", "0.000", "0.005"]);
    // 36 machines, 100,000 core-ms each at 0.04 per core-hour: each is 0.001111... (0.00), all
    // together exactly 0.04 (3.6 million core-ms). Rounded rows added would give 0.00.
    rows.clear();
    for k in 0..36u64 {
        rows.push(syn(&d2, "app", "spread", fake_machine(60 + k), &[("b", "1")], &[], [1, 100_000, 0, 0, 0, 0, 0, 0]));
    }
    feed(&f, &rows, 1).await;
    let sheet = Sheet::new("USD", Some("reserved"), vec![rule(&[], "0.04", "0", "0")]);
    let per = costs_all(&api, cost_body(&d2, &d2, &["machine_id"], &[("b", "1")], false, Some(&sheet))).await;
    assert_eq!(per.len(), 36);
    assert!(per.iter().all(|r| r["cpu"] == json!("0.00")), "each machine rounds to 0.00: {per:?}");
    let all = costs_all(&api, cost_body(&d2, &d2, &["kind"], &[("b", "1")], false, Some(&sheet))).await;
    assert_eq!(all.len(), 1);
    assert_eq!(cost_strings(&all[0]), ["0.04", "0.00", "0.00", "0.04"], "the exact sum is 0.04");
    f.shutdown().await;
}
}

test! {
/// EDGE-309 (no binary floating point): values that binary floats get wrong: 1.005 (stored as
/// 1.00499999999999989...), 2.675, 1.255 round half up to 1.01, 2.68, 1.26; 0.1 + 0.2 is 0.30
/// exactly; every money field of the wire is a string with exactly the currency's digits.
async fn edge309_money_has_no_float_artefacts_and_is_a_string_on_the_wire() {
    let f = solo(2, Cfg::default()).await;
    let unit = 3_600_000u64;
    let gib_hour = 1024 * unit;
    let d = days_ago(2);
    let m = fake_machine(70);
    // One row per price: cpu core-hours = 1 and memory GiB-hours = 1 per row.
    let rows: Vec<Syn> = (0..4u64)
        .map(|k| syn(&d, "app", &format!("fl{k}"), m, &[("fl", "1")], &[], [1, unit, 0, 0, gib_hour, 0, 0, 0]))
        .collect();
    feed(&f, &rows, 1).await;
    let api = f.api();
    // (cpu price, memory price) per app and the strings expected.
    let cases = [
        ("fl0", "1.005", "0", ["1.01", "0.00", "0.00", "1.01"]),
        ("fl1", "2.675", "1.255", ["2.68", "1.26", "0.00", "3.93"]),
        ("fl2", "0.1", "0.2", ["0.10", "0.20", "0.00", "0.30"]),
        ("fl3", "1.1", "2.2", ["1.10", "2.20", "0.00", "3.30"]),
    ];
    for (app, cpu, mem, want) in cases {
        let sheet = Sheet::new("USD", Some("reserved"), vec![rule(&[], cpu, mem, "0")]);
        let items = costs_all(&api, cost_body(&d, &d, &["app_id"], &[("fl", "1")], false, Some(&sheet))).await;
        let item = items.iter().find(|r| r["group"]["app_id"] == json!(app)).unwrap_or_else(|| panic!("{app}: {items:?}"));
        assert_eq!(cost_strings(item), want, "{app} at {cpu}/{mem}");
        // Every money field is a string of digits with exactly two fractional digits.
        for k in ["cpu", "memory", "disk", "total"] {
            let s = item[k].as_str().unwrap_or_else(|| panic!("{k} is not a string: {item}"));
            let (i, fr) = s.split_once('.').expect("a decimal point");
            assert!(!i.is_empty() && i.bytes().all(|b| b.is_ascii_digit()) && fr.len() == 2 && fr.bytes().all(|b| b.is_ascii_digit()), "{k}: {s}");
        }
        assert_eq!(item["currency"], json!("USD"));
    }
    f.shutdown().await;
}
}

test! {
/// COR-323 [B]: a row is priced by the first rule, in sheet order, whose `match` labels are all
/// present with equal values on the row's machine labels: extra machine labels do not prevent a
/// match, an empty `match` matches everything, workload labels are never matched, reordering
/// changes the winner, and a machine relabelled in the day is priced per row under the labels the
/// row carries. Compared with the oracle for each ordering, and by hand for machine 1.
async fn cor323_the_first_matching_rule_prices_the_row_by_machine_labels() {
    let f = solo(2, Cfg::default()).await;
    let fx = fixture();
    feed(&f, &fx.rows, 1).await;
    let api = f.api();
    let r1 = rule(&[("capacity_type", "spot"), ("tier", "b")], "1", "0", "0");
    let r2 = rule(&[("capacity_type", "spot")], "2", "0", "0");
    let r3 = rule(&[("tier", "a")], "3", "0", "0");
    let team = rule(&[("team", "a")], "9", "0", "0");
    let dflt = rule(&[], "4", "0", "0");
    let orders: Vec<(&str, Vec<Rule>)> = vec![
        ("spot+tier-b, spot, tier-a, default", vec![r1.clone(), r2.clone(), r3.clone(), dflt.clone()]),
        ("spot+tier-b, tier-a, spot, default", vec![r1.clone(), r3.clone(), r2.clone(), dflt.clone()]),
        ("workload label first", vec![team.clone(), r2.clone(), dflt.clone()]),
        ("empty match first", vec![rule(&[], "5", "0", "0"), r2.clone(), dflt.clone()]),
    ];
    let mut by_order: Vec<[String; 4]> = Vec::new();
    for (name, rules) in orders {
        let sheet = Sheet::new("USD", Some("reserved"), rules);
        for shape in [vec!["machine_id"], vec!["machine_label:capacity_type"], vec!["machine_id", "app_id"]] {
            let items = costs_all(&api, cost_body(&fx.d1, &fx.d3, &shape, &[], true, Some(&sheet))).await;
            let want = oracle(&fx.rows, &shape, &[], true, (&fx.d1, &fx.d3), Some(&sheet));
            assert_costs(&items, &want, &shape, "USD", &format!("{name}: {shape:?}"));
        }
        // Machine 1's CPU cost over the three days by hand: all of its app, cron and idle rows.
        let items = costs_all(&api, cost_body(&fx.d1, &fx.d3, &["machine_id"], &[], false, Some(&sheet))).await;
        let m1 = items.iter().find(|r| r["group"]["machine_id"] == json!(machine_str(fake_machine(1)))).expect("machine 1");
        by_order.push(cost_strings(m1));
    }
    // Machine 1 {spot, tier a}: rule 2 in the first order (rule 1 needs tier b), rule 3 in the
    // second; the workload-label rule never matches (same as without it); the empty match wins.
    assert_ne!(by_order[0], by_order[1], "reordering changes the winner");
    let price_of = |cpu: &str| {
        let sheet = Sheet::new("USD", Some("reserved"), vec![rule(&[], cpu, "0", "0")]);
        let rows1: Vec<Syn> = fx.rows.iter().filter(|r| r.machine == fake_machine(1)).cloned().collect();
        let want = oracle(&rows1, &["machine_id"], &[], false, (&fx.d1, &fx.d3), Some(&sheet));
        let g = want.values().next().expect("group");
        round_half_up(&g.cost[0], 2)
    };
    assert_eq!(by_order[0][0], price_of("2"), "first order: machine 1 under the spot rule");
    assert_eq!(by_order[1][0], price_of("3"), "second order: machine 1 under the tier rule");
    assert_eq!(by_order[2][0], price_of("2"), "a workload label is never matched");
    assert_eq!(by_order[3][0], price_of("5"), "an empty match matches everything");
    // Control (last match wins would price machine 1 under the default rule 4).
    assert_ne!(by_order[0][0], price_of("4"));
    f.shutdown().await;
}
}

test! {
/// COR-324 [B]: each basis charges what the plan says. One app on one machine: 10 core-hours
/// reserved, 4 used, 1 burst; 20 GiB-hours reserved, 8 used, 2 burst; 7300 GiB-hours of disk;
/// prices 0.04 / 0.005 / 0.10. Expected (from the rubric): CPU 0.40, 0.16, 0.44; memory 0.10,
/// 0.04, 0.11; disk 7300/730 x 0.10 = 1.00 under all three; a sheet without a basis is
/// `reserved+burst`; the idle row is the same under every basis. With `prices=` and deployed.
async fn cor324_each_basis_charges_the_quantities_the_plan_says() {
    let f = solo(2, Cfg::default()).await;
    let d = days_ago(2);
    let m = fake_machine(80);
    let h = 3_600_000u64;
    let gibh = 1024 * h;
    let rows = vec![
        syn(&d, "app", "bas", m, &[("bas", "1")], &[], [h, 10 * h, 4 * h, h, 20 * gibh, 8 * gibh, 2 * gibh, 7300 * gibh]),
        // Capacity 40 core-hours and 64 GiB-hours; the app reserved 10 and 20: idle 30 and 44.
        syn(&d, "machine", "", m, &[], &[], [0, 40 * h, 0, 0, 64 * gibh, 0, 0, 0]),
    ];
    feed(&f, &rows, 1).await;
    let api = f.api();
    let sheet = |basis: Option<&str>| Sheet::new("USD", basis, vec![rule(&[], "0.04", "0.005", "0.10")]);
    let want_app = [
        ("reserved", ["0.40", "0.10", "1.00", "1.50"]),
        ("used", ["0.16", "0.04", "1.00", "1.20"]),
        ("reserved+burst", ["0.44", "0.11", "1.00", "1.55"]),
    ];
    // Idle: 30 core-hours x 0.04 = 1.20, 44 GiB-hours x 0.005 = 0.22, no disk.
    let want_idle = ["1.20", "0.22", "0.00", "1.42"];
    let read = |s: Sheet| {
        let api = api.clone();
        let d = d.clone();
        async move { costs_all(&api, cost_body(&d, &d, &["kind"], &[], false, Some(&s))).await }
    };
    let pick = |items: &[Value], kind: &str| cost_strings(items.iter().find(|r| r["group"]["kind"] == json!(kind)).unwrap_or_else(|| panic!("{kind}: {items:?}")));
    for (basis, want) in want_app {
        let items = read(sheet(Some(basis))).await;
        assert_eq!(pick(&items, "app"), want, "app under {basis}");
        assert_eq!(pick(&items, "machine"), want_idle, "idle under {basis}");
    }
    let items = read(sheet(None)).await;
    assert_eq!(pick(&items, "app"), want_app[2].1, "no basis means reserved+burst");
    // The same through a deployed sheet, for each basis in turn.
    for (basis, want) in want_app {
        let s = sheet(Some(basis));
        assert_eq!(api.put("/v2/prices", s.json()).await.status, 200);
        let body = json!({"start": d, "end": d, "group_by": ["kind"]});
        let r = api.post("/v2/usage:costs", body).await.ok();
        let items = r["items"].as_array().expect("items").clone();
        assert_eq!(pick(&items, "app"), want, "deployed sheet, {basis}");
        assert_eq!(pick(&items, "machine"), want_idle, "deployed sheet idle, {basis}");
    }
    // Control: pricing the used quantities under `reserved` (the rubric's wrong build) gives 0.16
    // and not 0.40.
    assert_ne!(want_app[0].1[0], want_app[1].1[0]);
    f.shutdown().await;
}
}

test! {
/// COR-322 [B]: costs are computed on read from the current sheet; deploying another sheet
/// re-prices the same past days, the usage rows are unchanged; `prices=` prices one call and is
/// never stored (the deployed sheet, its revision and the later results are untouched); the answer
/// does not depend on which controller is asked or on a daemon restart.
async fn cor322_costs_are_computed_on_read_and_inline_prices_are_never_stored() {
    let mut f = fleet(2, vec![Spec::roomy(); 3], 3, Cfg::default()).await;
    let fx = fixture();
    feed(&f, &fx.rows, 1).await;
    let api = f.api();
    let shape = ["app_id"];
    let body = |p: Option<&Sheet>| cost_body(&fx.d1, &fx.d3, &shape, &[], true, p);
    // No sheet yet: costs are not found, usage works.
    api.post("/v2/usage:costs", body(None)).await.expect_error(404, "not_found");
    let usage_before = usage_in(&api, &fx.d1, &fx.d3, "app_id", &[("daily", "true")]).await;
    assert!(!usage_before.is_empty());
    let sheet = |cpu: &str| Sheet::new("USD", None, vec![rule(&[], cpu, "0.005", "0.1")]);
    let (a, b, c) = (sheet("0.04"), sheet("0.08"), sheet("0.123456789"));
    assert_eq!(api.put("/v2/prices", a.json()).await.status, 200);
    let items_a = costs_all(&api, body(None)).await;
    assert_costs(&items_a, &oracle(&fx.rows, &shape, &[], true, (&fx.d1, &fx.d3), Some(&a)), &shape, "USD", "sheet A");
    // Sheet B doubles the CPU price: the same past days are re-priced.
    assert_eq!(api.put("/v2/prices", b.json()).await.status, 200);
    let items_b = costs_all(&api, body(None)).await;
    assert_costs(&items_b, &oracle(&fx.rows, &shape, &[], true, (&fx.d1, &fx.d3), Some(&b)), &shape, "USD", "sheet B");
    assert_ne!(items_a, items_b, "the new sheet re-prices history");
    let cents = |items: &[Value]| -> Vec<i64> {
        items.iter().map(|r| r["cpu"].as_str().expect("cpu").replace('.', "").parse().expect("cents")).collect()
    };
    // Rounded to cents, B's CPU is double A's within one rounding (exactly double before it).
    for (x, y) in cents(&items_a).iter().zip(cents(&items_b).iter()) {
        assert!((2 * x - y).abs() <= 1, "B's CPU is double A's within one rounding: {x} {y}");
    }
    assert_eq!(usage_in(&api, &fx.d1, &fx.d3, "app_id", &[("daily", "true")]).await, usage_before, "usage rows unchanged by prices");
    // A third sheet inline: priced for this call only.
    let rev = api.revision().await;
    let items_c = costs_all(&api, body(Some(&c))).await;
    assert_costs(&items_c, &oracle(&fx.rows, &shape, &[], true, (&fx.d1, &fx.d3), Some(&c)), &shape, "USD", "inline sheet C");
    assert_eq!(
        api.get("/v2/prices").await.ok(),
        json!({"currency": "USD", "basis": "reserved+burst", "rules": [
            {"match": {}, "cpu_core_hour": "0.08", "memory_gib_hour": "0.005", "disk_gib_month": "0.1"}]}),
        "the deployed sheet is still B"
    );
    assert_eq!(api.revision().await, rev, "an inline sheet creates no revision");
    assert_eq!(costs_all(&api, body(None)).await, items_b, "without prices= the answer is B's again");
    // Any controller, and after a restart.
    for i in 0..3 {
        assert_eq!(costs_all(&f.v2(i), body(None)).await, items_b, "controller #{i}");
    }
    f.bounce(1).await;
    for i in 0..3 {
        assert_eq!(costs_all(&f.v2(i), body(None)).await, items_b, "controller #{i} after a restart");
    }
    f.shutdown().await;
}
}

test! {
/// EDGE-308 [B]: price sheet validation: a sheet that is accepted by `PUT /v2/prices` is accepted
/// as `prices=` and the other way round; a rejected one is `invalid` with the path (prefixed
/// `prices.` for the inline form), commits nothing, and leaves the deployed sheet and the cluster
/// revision as they were. `costs` without any sheet is `not_found` in the default and daily
/// forms, also after `DELETE /v2/prices`; usage works without a sheet.
async fn edge308_price_sheet_validation_and_costs_without_a_sheet() {
    let f = solo(3, Cfg::default()).await;
    let api = f.api();
    let d = days_ago(2);
    feed(&f, &[syn(&d, "app", "v", fake_machine(90), &[], &[], [1, 2, 3, 4, 5, 6, 7, 8])], 1).await;
    // Without any sheet.
    api.get("/v2/prices").await.expect_error(404, "not_found");
    for daily in [false, true] {
        api.post("/v2/usage:costs", json!({"start": d, "end": d, "group_by": ["app_id"], "daily": daily})).await.expect_error(404, "not_found");
    }
    assert_eq!(usage_in(&api, &d, &d, "app_id", &[]).await.len(), 1, "usage needs no sheet");
    let good = |m: Value, cpu: &str| json!({"match": m, "cpu_core_hour": cpu, "memory_gib_hour": "0", "disk_gib_month": "0"});
    let bad: Vec<(&str, Value, Option<&str>)> = vec![
        ("no rules", json!({"currency": "USD", "rules": []}), Some("rules")),
        ("last rule has a match", json!({"rules": [good(json!({}), "1"), good(json!({"tier": "a"}), "2")]}), Some("rules[1].match")),
        ("only match rules", json!({"rules": [good(json!({"tier": "a"}), "1")]}), Some("rules[0].match")),
        ("price is not a decimal", json!({"rules": [good(json!({}), "abc")]}), Some("rules[0].cpu_core_hour")),
        ("negative price", json!({"rules": [good(json!({}), "-0.01")]}), Some("rules[0].cpu_core_hour")),
        ("exponent", json!({"rules": [good(json!({}), "1e3")]}), Some("rules[0].cpu_core_hour")),
        ("empty price", json!({"rules": [good(json!({}), "")]}), Some("rules[0].cpu_core_hour")),
        ("too many digits", json!({"rules": [good(json!({}), "0.1234567890123456789")]}), Some("rules[0].cpu_core_hour")),
        ("currency too short", json!({"currency": "US", "rules": [good(json!({}), "1")]}), Some("currency")),
        ("currency lowercase", json!({"currency": "usd", "rules": [good(json!({}), "1")]}), Some("currency")),
        ("currency with a digit", json!({"currency": "usd1", "rules": [good(json!({}), "1")]}), Some("currency")),
        ("unknown basis", json!({"basis": "peak", "rules": [good(json!({}), "1")]}), None),
    ];
    let rev = api.revision().await;
    for (name, sheet, path) in &bad {
        let r = api.put("/v2/prices", sheet.clone()).await;
        let e = r.expect_error(400, "invalid");
        if let Some(p) = path {
            assert_eq!(e.path.as_deref(), Some(*p), "{name}: {}", r.summary());
        }
        let r = api.post("/v2/usage:costs", json!({"start": d, "end": d, "group_by": ["app_id"], "prices": sheet})).await;
        let e = r.expect_error(400, "invalid");
        if let Some(p) = path {
            assert_eq!(e.path.as_deref(), Some(format!("prices.{p}").as_str()), "{name} inline: {}", r.summary());
        }
    }
    api.get("/v2/prices").await.expect_error(404, "not_found");
    assert_eq!(api.revision().await, rev, "nothing was committed");
    // Accepted: a single default rule, two rules ending with a default, each basis, a default `match: null`.
    let ok: Vec<Value> = vec![
        json!({"rules": [good(json!({}), "1")]}),
        json!({"currency": "EUR", "rules": [good(json!({"capacity_type": "spot"}), "1"), good(json!({}), "2")]}),
        json!({"basis": "reserved", "rules": [good(json!({}), "1")]}),
        json!({"basis": "used", "rules": [good(json!({}), "1")]}),
        json!({"basis": "reserved+burst", "rules": [good(json!({}), "1")]}),
        json!({"rules": [{"match": null, "cpu_core_hour": "1"}]}),
        json!({"rules": [{}]}),
    ];
    for sheet in &ok {
        let r = api.post("/v2/usage:costs", json!({"start": d, "end": d, "group_by": ["app_id"], "prices": sheet})).await;
        assert_eq!(r.status, 200, "inline {sheet}: {}", r.summary());
        let r = api.put("/v2/prices", sheet.clone()).await;
        assert_eq!(r.status, 200, "deploy {sheet}: {}", r.summary());
    }
    // Defaults filled in by the daemon.
    api.put("/v2/prices", json!({"rules": [{}]})).await.ok();
    assert_eq!(
        api.get("/v2/prices").await.ok(),
        json!({"currency": "USD", "basis": "reserved+burst", "rules": [{"match": {}, "cpu_core_hour": "0", "memory_gib_hour": "0", "disk_gib_month": "0"}]})
    );
    // After a remove the costs are not found again.
    assert_eq!(api.delete("/v2/prices").await.status, 200);
    for daily in [false, true] {
        api.post("/v2/usage:costs", json!({"start": d, "end": d, "group_by": ["app_id"], "daily": daily})).await.expect_error(404, "not_found");
    }
    f.shutdown().await;
}
}

test! {
/// Prices as a declared resource (v2.md §7.5, §10.1, §11.12): create, an unchanged redeploy
/// (also with other spelling of the same decimals), an update, each with its deployment record
/// (`kind prices`, `resource_id prices`, `app_id` null, `action`, `revision`); `GET` returns the
/// normalized sheet; a stale `If-Match` is `conflict` and changes nothing; `DELETE` is
/// idempotent (`removed` false and the revision unchanged the second time).
async fn prices_deploy_get_update_conflict_and_idempotent_remove() {
    let f = solo(3, Cfg::default()).await;
    let api = f.api();
    api.get("/v2/prices").await.expect_error(404, "not_found");
    let r0 = api.revision().await;
    let sheet = json!({"currency": "EUR", "basis": "used", "rules": [
        {"match": {"capacity_type": "spot"}, "cpu_core_hour": "0.012", "memory_gib_hour": "0.0016", "disk_gib_month": "0"},
        {"match": {}, "cpu_core_hour": "0.040", "memory_gib_hour": "0.0050", "disk_gib_month": "0.10"}]});
    let normalized = json!({"currency": "EUR", "basis": "used", "rules": [
        {"match": {"capacity_type": "spot"}, "cpu_core_hour": "0.012", "memory_gib_hour": "0.0016", "disk_gib_month": "0"},
        {"match": {}, "cpu_core_hour": "0.04", "memory_gib_hour": "0.005", "disk_gib_month": "0.1"}]});
    // Create.
    let created = api.put("/v2/prices", sheet.clone()).await.ok();
    assert_eq!(created["kind"], json!("prices"), "{created}");
    assert_eq!(created["resource_id"], json!("prices"));
    assert!(created["app_id"].is_null());
    assert_eq!(created["action"], json!("created"));
    assert_eq!(created["revision"], json!(r0 + 1));
    assert!(created["changes"].as_array().is_some_and(|c| !c.is_empty()), "a create lists its change: {created}");
    assert!(created["id"].as_str().is_some_and(|i| i.starts_with("d-")));
    assert_eq!(api.get("/v2/prices").await.ok(), normalized, "GET returns the normalized sheet");
    let status = api.deployment_status(created["id"].as_str().expect("id")).await.ok();
    assert_eq!(status["state"], json!("ready"), "{status}");
    assert_eq!(status["apps"], json!([]));
    assert_eq!(api.revision().await, r0 + 1);
    // Unchanged: the same sheet, then the same decimals written differently.
    let same = api.put("/v2/prices", sheet.clone()).await.ok();
    assert_eq!(same["action"], json!("unchanged"), "{same}");
    assert_eq!(same["revision"], json!(r0 + 1));
    assert_eq!(same["changes"], json!([]));
    let respelled = json!({"currency": "EUR", "basis": "used", "rules": [
        {"match": {"capacity_type": "spot"}, "cpu_core_hour": "0.0120", "memory_gib_hour": "00.0016", "disk_gib_month": "0.0"},
        {"match": null, "cpu_core_hour": "0.04", "memory_gib_hour": "0.0050", "disk_gib_month": "0.100"}]});
    let same = api.put("/v2/prices", respelled).await.ok();
    assert_eq!(same["action"], json!("unchanged"), "normalized decimals compare equal: {same}");
    assert_eq!(api.revision().await, r0 + 1, "a no-op creates no revision");
    // Update.
    let mut changed = sheet.clone();
    changed["rules"][1]["cpu_core_hour"] = json!("0.05");
    let updated = api.call("PUT", "/v2/prices").json(changed.clone()).if_match(r0 + 1).send().await.ok();
    assert_eq!(updated["action"], json!("updated"), "{updated}");
    assert_eq!(updated["revision"], json!(r0 + 2));
    assert!(updated["changes"].as_array().is_some_and(|c| !c.is_empty()));
    let mut norm2 = normalized.clone();
    norm2["rules"][1]["cpu_core_hour"] = json!("0.05");
    assert_eq!(api.get("/v2/prices").await.ok(), norm2);
    // A stale If-Match is a conflict and changes nothing.
    let r = api.call("PUT", "/v2/prices").json(sheet.clone()).if_match(r0 + 1).send().await;
    r.expect_error(409, "conflict");
    assert_eq!(api.get("/v2/prices").await.ok(), norm2, "the conflicting write changed nothing");
    assert_eq!(api.revision().await, r0 + 2);
    api.call("DELETE", "/v2/prices").if_match(r0 + 1).send().await.expect_error(409, "conflict");
    assert_eq!(api.get("/v2/prices").await.status, 200, "the conflicting remove changed nothing");
    // Remove, twice.
    let removed = api.call("DELETE", "/v2/prices").if_match(r0 + 2).send().await.ok();
    assert_eq!(removed, json!({"revision": r0 + 3, "removed": true}));
    api.get("/v2/prices").await.expect_error(404, "not_found");
    let again = api.delete("/v2/prices").await.ok();
    assert_eq!(again, json!({"revision": r0 + 3, "removed": false}), "removing a missing sheet is not an error");
    assert_eq!(api.revision().await, r0 + 3);
    f.shutdown().await;
}
}

test! {
/// Pagination of `POST /v2/usage:costs`: the token is bound to the body (a changed body is
/// `invalid`); pages of 4 hold exactly the unpaginated answer; the exact answer of every page
/// is the oracle's.
async fn costs_pagination_is_bound_to_the_request_body() {
    let f = solo(3, Cfg::default()).await;
    let fx = fixture();
    feed(&f, &fx.rows, 1).await;
    let api = f.api();
    let sheet = digits_sheet("USD", None);
    let shape = ["app_id", "machine_id"];
    let body = cost_body(&fx.d1, &fx.d3, &shape, &[], true, Some(&sheet));
    let all = costs_all(&api, body.clone()).await;
    assert!(all.len() >= 12);
    let mut got: Vec<Value> = Vec::new();
    let mut token: Option<String> = None;
    let mut first: Option<String> = None;
    loop {
        let mut call = api.call("POST", "/v2/usage:costs").json(body.clone()).query("limit", "4");
        if let Some(t) = &token {
            call = call.query("page_token", t);
        }
        let r = call.send().await.ok();
        let items = r["items"].as_array().expect("items").clone();
        assert!(!items.is_empty() && items.len() <= 4);
        got.extend(items);
        match r["next_page_token"].as_str() {
            Some(t) => {
                first.get_or_insert(t.to_string());
                token = Some(t.to_string());
            }
            None => break,
        }
    }
    assert_eq!(got, all, "pages concatenate to the whole answer");
    let want = oracle(&fx.rows, &shape, &[], true, (&fx.d1, &fx.d3), Some(&sheet));
    assert_costs(&got, &want, &shape, "USD", "paged costs");
    let t1 = first.expect("token");
    let mut other = body.clone();
    other["daily"] = json!(false);
    api.call("POST", "/v2/usage:costs").json(other).query("limit", "4").query("page_token", &t1).send().await.expect_error(400, "invalid");
    let mut other = body.clone();
    other["prices"]["rules"][1]["cpu_core_hour"] = json!("0.0987654322");
    api.call("POST", "/v2/usage:costs").json(other).query("limit", "4").query("page_token", &t1).send().await.expect_error(400, "invalid");
    // Control: the token with the same body continues.
    let r = api.call("POST", "/v2/usage:costs").json(body).query("limit", "4").query("page_token", &t1).send().await.ok();
    assert_eq!(r["items"].as_array().expect("items").len(), 4);
    f.shutdown().await;
}
}

// ───────────────────────────── real metering ─────────────────────────────

/// Checks one usage row against pod lives: `pod_ms` equals the summed placement-to-stop time
/// within the tolerance of each interval, and the reserved quantities are the pod's CPU and
/// memory times the metered milliseconds.
#[track_caller]
fn check_history(
    row: Option<&Value>,
    ls: &[&Life],
    cpu: f64,
    mib: u64,
    slack_ms: i64,
    what: &str,
) -> [u64; 8] {
    let row = row.unwrap_or_else(|| panic!("{what}: no usage row (lives: {ls:?})"));
    let q = qty(row);
    let span: i64 = ls
        .iter()
        .map(|l| l.stopped.expect("stopped") - l.placed)
        .sum();
    let n = ls.len() as i64;
    let tol = n * (TOL_MS + slack_ms);
    let got = q[0] as i64;
    assert!(
        (got - span).abs() <= tol,
        "{what}: pod_ms {got} against {span} ms of placement history (tolerance {tol}); lives {ls:?}; row {row}"
    );
    let cpu_exact = (got as f64 * cpu).round() as i64;
    assert!(
        (q[1] as i64 - cpu_exact).abs() <= 2 * n + 2,
        "{what}: reserved CPU {} is not {cpu} x {got} ms = {cpu_exact} core-ms; row {row}",
        q[1]
    );
    let mem_exact = got * mib as i64;
    assert!(
        (q[4] as i64 - mem_exact).abs() <= 3 * n + 3,
        "{what}: reserved memory {} is not {mib} MiB x {got} ms = {mem_exact} MiB-ms; row {row}",
        q[4]
    );
    q
}

async fn open_lives(api: &V2, app: &str) -> usize {
    lives(api)
        .await
        .iter()
        .filter(|l| l.app == app && l.stopped.is_none())
        .count()
}

async fn wait_open(api: &V2, app: &str, n: usize) {
    wait_for(LONG, &format!("{n} open pods of {app}"), || async move {
        open_lives(api, app).await == n
    })
    .await;
}

fn last_value(rows: &[Value], app: &str) -> Option<Value> {
    by(rows, "app_id", app).cloned()
}

/// The app rows once every app in `apps` has one (a report may still be on its way after the
/// pods stopped), then once they stop changing.
async fn app_usage(api: &V2, apps: &[&str]) -> Vec<Value> {
    let start = Instant::now();
    loop {
        let rows = usage(api, "kind,app_id", &[]).await;
        if apps.iter().all(|a| by(&rows, "app_id", a).is_some()) {
            break;
        }
        if start.elapsed() > LONG {
            let per_machine = usage(api, "kind,app_id,machine_id", &[]).await;
            panic!(
                "no usage row for all of {apps:?} after {LONG:?}: {rows:?}; by machine {per_machine:?}; lives {:?}",
                lives(api).await
            );
        }
        sleep(300).await;
    }
    quiet_rows(api, "kind,app_id", &[], app_rows, Duration::from_secs(3)).await
}

test! {
/// COR-319 [B]: for each pod of an app the reserved core-ms and MiB-ms are its CPU and memory
/// times the time from placement to stop, `pod_ms` the same interval, per app and per machine,
/// for apps of different sizes and replica counts; a pod that never becomes ready is charged
/// its whole life (the control against a meter that starts at readiness), a pod that is never
/// placed costs nothing, and the rows of removed apps stay. Totals only ever grow (monitored on
/// the way). The oracle is the event log's `pod.scheduled`..`pod.stopped`.
async fn cor319_reserved_usage_equals_placement_to_stop_time_for_apps_of_different_sizes() {
    clear_of_midnight().await;
    let f = fleet(3, vec![Spec::roomy(); 3], 1, Cfg::default()).await;
    let api = f.api();
    f.c.world.set_health("deaf", FakeHealth { ready: false, live: true });
    let mon = Monitor::start(vec![f.v2(0)], mq("kind,app_id,machine_id"), app_rows);
    let apps = [
        ("small", 0.25, 128u64, 1u32),
        ("mid", 0.5, 256, 2),
        ("big", 1.0, 512, 3),
        ("deaf", 0.5, 256, 1),
    ];
    let dep = f.deploy_batch(apps.iter().map(|(id, c, m, s)| uapp(id, *c, *m, *s).build()).collect()).await;
    let _ = dep;
    // An app that fits no machine stays pending: its pods cost nothing.
    f.deploy(uapp("huge", 100.0, 128, 1)).await;
    for (id, _, _, s) in apps {
        placed(&api, id, s as usize, 60).await;
    }
    sleep(7_000).await;
    for (id, _, _, _) in apps {
        api.remove_app(id).await.ok();
    }
    api.remove_app("huge").await.ok();
    let ls = all_stopped(&api, None, 7, 60).await;
    let rows = app_usage(&api, &["small", "mid", "big", "deaf"]).await;
    eprintln!("ROWS {rows:#?}\nLIVES {ls:#?}");
    let mut total_ms = 0i64;
    for (id, cpu, mib, s) in apps {
        let mine = of_app(&ls, id);
        assert_eq!(mine.len(), s as usize, "{id}: one life per pod (no rescheduling): {mine:?}");
        let q = check_history(by(&rows, "app_id", id), &mine, cpu, mib, 0, id);
        total_ms += q[0] as i64;
    }
    assert!(total_ms > 7 * 6_000, "the pods ran for seconds: {total_ms}");
    // Never placed: no pod, no usage.
    assert!(of_app(&ls, "huge").is_empty(), "the unschedulable pod was placed: {ls:?}");
    assert!(last_value(&rows, "huge").is_none(), "a pending pod costs nothing: {rows:?}");
    // Never ready, charged in full: the meter does not wait for readiness.
    let deaf = of_app(&ls, "deaf");
    assert!(deaf[0].ready.is_none(), "premise: the pod never became ready: {deaf:?}");
    let q = qty(by(&rows, "app_id", "deaf").expect("deaf row"));
    assert!(q[0] > 6_000, "the never-ready pod is charged from placement ({} ms)", q[0]);
    // By machine: each (machine, app) row holds the pods placed on that machine.
    let by_machine = quiet_rows(&api, "machine_id,app_id", &[], |r| r["group"]["app_id"].is_string(), Duration::from_secs(2)).await;
    for l in &ls {
        let rows_here: Vec<&Value> = by_machine.iter().filter(|r| r["group"]["machine_id"] == json!(l.machine) && r["group"]["app_id"] == json!(l.app)).collect();
        assert_eq!(rows_here.len(), 1, "one row per app and machine: {l:?}");
        let here: Vec<&Life> = ls.iter().filter(|x| x.machine == l.machine && x.app == l.app).collect();
        let (cpu, mib) = apps.iter().find(|a| a.0 == l.app).map(|a| (a.1, a.2)).expect("app");
        check_history(Some(rows_here[0]), &here, cpu, mib, 0, &format!("{} on {}", l.app, l.machine));
    }
    // The removed apps' rows stay and do not change any more.
    sleep(3_000).await;
    assert_eq!(app_usage(&api, &["small", "mid", "big", "deaf"]).await, rows, "rows of removed apps are unchanged");
    let rep = mon.finish().await;
    assert!(rep.polls > 10, "the monitor polled {} times", rep.polls);
    assert!(rep.regressions.is_empty(), "committed totals fell: {:?}", rep.regressions);
    f.shutdown().await;
}
}

test! {
/// COR-319 [B], lifecycle: scaled up and down, stopped, started, restarted and removed: every pod
/// life in the event log is charged exactly from its placement to its stop, nothing for the
/// stopped time in between. Negative control: the stopped period (several seconds) is not in
/// the total.
async fn cor319_scale_stop_start_restart_and_remove_are_charged_from_the_event_log() {
    clear_of_midnight().await;
    let f = fleet(3, vec![Spec::roomy(); 3], 1, Cfg::default()).await;
    let api = f.api();
    let mon = Monitor::start(vec![f.v2(0)], mq("kind,app_id"), app_rows);
    f.deploy(uapp("life", 0.5, 256, 2)).await;
    wait_open(&api, "life", 2).await;
    sleep(3_000).await;
    f.deploy(uapp("life", 0.5, 256, 3)).await; // scale up
    wait_open(&api, "life", 3).await;
    sleep(3_000).await;
    f.deploy(uapp("life", 0.5, 256, 1)).await; // scale down
    wait_open(&api, "life", 1).await;
    sleep(3_000).await;
    api.app_action("life", "stop").await.ok();
    wait_open(&api, "life", 0).await;
    // Control: while the app is stopped its rows do not grow (the last settle needs a moment).
    sleep(2_500).await;
    wait_for(LONG, "the usage row of life", || async {
        by(&usage(&api, "kind,app_id", &[]).await, "app_id", "life").is_some()
    })
    .await;
    let pod_ms = || async {
        let rows = usage(&api, "kind,app_id", &[]).await;
        by(&rows, "app_id", "life").map(|r| qty(r)[0]).unwrap_or_else(|| panic!("life row; rows {rows:#?}"))
    };
    let v0 = pod_ms().await;
    sleep(4_000).await;
    let v1 = pod_ms().await;
    assert!(v1 - v0 <= 400, "a stopped app accrues nothing, but pod_ms grew from {v0} to {v1}");
    api.app_action("life", "start").await.ok();
    wait_open(&api, "life", 1).await;
    sleep(3_000).await;
    api.app_action("life", "restart").await.ok();
    sleep(6_000).await;
    api.remove_app("life").await.ok();
    let ls = all_stopped(&api, Some("life"), 4, 60).await;
    let mine = of_app(&ls, "life");
    assert!(mine.len() >= 4, "premise: pods were placed again after each step: {mine:?}");
    let rows = app_usage(&api, &["life"]).await;
    check_history(by(&rows, "app_id", "life"), &mine, 0.5, 256, 0, "life");
    let rep = mon.finish().await;
    assert!(rep.regressions.is_empty(), "committed totals fell: {:?}", rep.regressions);
    f.shutdown().await;
}
}

test! {
/// COR-319 [B], crons: a finished cron run reports its usage in `CronRun.usage` (group
/// `{"cron": id}`, `day` null, `complete`); the reserved figures are the run pod's CPU and memory
/// times the metered milliseconds, the run lasted as long as the container ran; `usage` of the
/// cron's rows is the sum of its runs; before it finished a run has none. A label change between
/// two runs moves the second run to the new label's row (COR-320, crons).
async fn cor319_a_finished_cron_run_reports_its_usage_and_the_rows_add_up() {
    clear_of_midnight().await;
    let f = fleet(4, vec![Spec::roomy(); 3], 1, Cfg::default()).await;
    let api = f.api();
    let v = f.c.world.resolve("docker.io/use/cr1:1");
    f.c.world.exit_after(&v, 0, Duration::from_secs(3));
    let cron = |label: &str| json!({
        "cron_id": "cr1",
        "pod_spec": {"image": "use/cr1:1", "port": 8080, "cpu": 0.5, "memory": 256 * MIB},
        "schedule": null, "timezone": "UTC", "app_id": null, "retries": 0, "timeout": null,
        "labels": {"team": label}
    });
    assert_eq!(api.put("/v2/crons/cr1", cron("a")).await.status, 200);
    let run = |api: &V2| {
        let api = api.clone();
        async move {
            let r = api.post("/v2/crons/cr1/runs", json!({})).await;
            assert_eq!(r.status, 201, "{}", r.summary());
            assert!(r.json["usage"].is_null(), "a run that did not run has no usage: {}", r.json);
            let id = r.json["id"].as_str().expect("run id").to_string();
            wait_until(LONG, "the run finished with its usage", || {
                let api = api.clone();
                let id = id.clone();
                async move {
                    let r = api.get(&format!("/v2/runs/{id}")).await;
                    (r.status == 200 && r.json["state"] == json!("succeeded") && r.json["usage"]["complete"] == json!(true)).then_some(r.json)
                }
            })
            .await
        }
    };
    let r1 = run(&api).await;
    assert_eq!(api.put("/v2/crons/cr1", cron("b")).await.status, 200);
    let r2 = run(&api).await;
    let mut sum = [0u64; 8];
    for (r, label) in [(&r1, "a"), (&r2, "b")] {
        let u = &r["usage"];
        assert_eq!(u["group"], json!({"cron": "cr1"}), "{u}");
        assert!(u["day"].is_null(), "{u}");
        assert_eq!(u["complete"], json!(true), "{u}");
        let q = qty(u);
        assert!(
            (3_000 - TOL_MS..=3_000 + 3_000).contains(&(q[0] as i64)),
            "run {label}: pod_ms {} for a container that ran 3 s",
            q[0]
        );
        assert!((q[1] as i64 - (q[0] as f64 * 0.5).round() as i64).abs() <= 2, "reserved CPU {q:?}");
        assert!((q[4] as i64 - (q[0] * 256) as i64).abs() <= 3, "reserved memory {q:?}");
        for i in 0..8 {
            sum[i] += q[i];
        }
    }
    // The cron's rows are the two runs.
    let rows = quiet_rows(&api, "cron", &[], |r| r["group"]["cron"] == json!("cr1"), Duration::from_secs(3)).await;
    assert_eq!(rows.len(), 1, "{rows:?}");
    assert_eq!(qty(&rows[0]), sum, "the cron's usage is the sum of its runs");
    let by_label = usage(&api, "cron,label:team", &[]).await;
    let part = |team: &str| by_label.iter().find(|r| r["group"]["label:team"] == json!(team) && r["group"]["cron"] == json!("cr1")).map(qty);
    assert_eq!(part("a"), Some(qty(&r1["usage"])), "the first run is under the label it ran with");
    assert_eq!(part("b"), Some(qty(&r2["usage"])), "the second run is under the new label");
    // The finished run is the same when read again, and listed with its usage.
    let listed = api.get("/v2/runs?cron_id=cr1").await.items();
    assert_eq!(listed.len(), 2);
    assert!(listed.iter().all(|r| r["usage"].is_object()));
    f.shutdown().await;
}
}

test! {
/// COR-319 [B], handlers: a handler run is charged to its app (kind `app`): the reserved figures
/// are the handler pod's CPU and memory times the metered milliseconds, one run per delivery.
async fn cor319_a_handler_run_is_charged_to_its_app() {
    clear_of_midnight().await;
    let f = fleet(4, vec![Spec::roomy(); 3], 1, Cfg::default()).await;
    let api = f.api();
    let v = f.c.world.resolve("docker.io/use/hnd:1");
    f.c.world.exit_after(&v, 0, Duration::from_secs(3));
    let hnd = json!({"id": "hnd", "pod_spec": null, "scale": null, "handlers": [
        {"event": "app.created", "pod_spec": {"image": "use/hnd:1", "cpu": 0.5, "memory": 256 * MIB}, "timeout": 60_000}]});
    api.deploy(hnd).await.ok();
    // Any app created afterwards is an `app.created` event.
    api.deploy(uapp("trig", 0.1, 64, 1)).await.ok();
    wait_until(LONG, "the handler ran and its usage arrived", || async {
        let rows = usage(&api, "app_id", &[]).await;
        by(&rows, "app_id", "hnd").filter(|r| qty(r)[0] >= 2_500).cloned()
    })
    .await;
    let rows = quiet_rows(&api, "app_id", &[], |r| r["group"]["app_id"] == json!("hnd"), Duration::from_secs(4)).await;
    let runs = api.get("/v2/apps/hnd/deliveries").await.items().len() as i64;
    assert!(runs >= 1, "the handler was delivered at least once");
    let q = qty(&rows[0]);
    assert!(
        (runs * (3_000 - TOL_MS)..=runs * 6_000).contains(&(q[0] as i64)),
        "{runs} runs of a pod that ran 3 s: {} ms",
        q[0]
    );
    assert!((q[1] as i64 - (q[0] as f64 * 0.5).round() as i64).abs() <= 2 * runs + 2, "reserved CPU {q:?}");
    assert!((q[4] as i64 - (q[0] * 256) as i64).abs() <= 3 * runs + 3, "reserved memory {q:?}");
    let kinds = usage(&api, "kind,app_id", &[]).await;
    assert!(kinds.iter().any(|r| r["group"]["kind"] == json!("app") && r["group"]["app_id"] == json!("hnd")), "charged as kind app: {kinds:?}");
    f.shutdown().await;
}
}

test! {
/// COR-319 [B], COR-016 [B], decision 24: a drain moves a pod surge-then-retire, so for the time
/// of the move the slot has two copies on two machines, each with its own pod id. Reserved usage
/// of the app is the sum of what each copy held: every copy is metered from its own placement to
/// its own stop (both while both exist), nothing is missing between the copies (the move copy is
/// placed before the draining copy stops) and nothing beyond the overlap is counted twice; the
/// per-machine rows are each copy's own. The oracle is the event log's `pod.scheduled` to
/// `pod.stopped` of each pod id. Negative control: the overlap is several seconds (the 10 s hold
/// of the rule), so a meter that counts a slot once, or one that misses the move copy, is off by
/// it.
async fn cor319_a_drain_move_meters_both_copies_while_both_exist() {
    clear_of_midnight().await;
    // Three controllers too small for the pod; two workers, so a drain has somewhere to go.
    let specs = vec![tiny_ctl(), tiny_ctl(), tiny_ctl(), worker(4.0), worker(4.0)];
    let f = fleet(1, specs, 3, Cfg::default()).await;
    let api = f.api();
    let mon = Monitor::start(vec![f.v2(0)], mq("kind,app_id,machine_id"), app_rows);
    f.deploy(uapp("mv", 0.5, 256, 1)).await;
    let pods = placed(&api, "mv", 1, 60).await;
    let host = pods[0]["machine_id"].as_str().expect("machine").to_string();
    wait_open(&api, "mv", 1).await;
    sleep(3_000).await;

    let r = api.drain(&host, Some(120_000)).await;
    assert_eq!(r.status, 202, "{}", r.summary());
    wait_for(LONG, "the move copy is placed and the draining copy retired", || async {
        let ls = lives(&api).await;
        let mine = of_app(&ls, "mv");
        mine.len() == 2 && mine[0].stopped.is_some()
    })
    .await;
    let done = mach::wait_drain_over(&api, &host, 60).await;
    assert_eq!(done["state"], json!("completed"), "{done}");
    sleep(3_000).await;
    api.remove_app("mv").await.ok();
    let ls = all_stopped(&api, Some("mv"), 2, 60).await;
    let rows = app_usage(&api, &["mv"]).await;
    let mine = of_app(&ls, "mv");
    assert_eq!(mine.len(), 2, "the move is one copy more, not a restart loop: {mine:?}");
    let (old, new) = (mine[0], mine[1]);
    assert_eq!(old.machine, host, "the first copy was on the drained machine");
    assert_ne!(new.machine, host, "the move copy is elsewhere");
    let old_stop = old.stopped.expect("the draining copy stopped");
    assert!(
        new.placed <= old_stop,
        "no gap: the move copy was placed ({}) before the draining copy stopped ({old_stop})",
        new.placed
    );
    let overlap = old_stop - new.placed;
    assert!(overlap >= 5_000, "premise: the two copies coexisted for the hold ({overlap} ms): {mine:?}");

    // The app's row is the sum of both copies' own time.
    let q = check_history(by(&rows, "app_id", "mv"), &mine, 0.5, 256, 0, "mv");
    let union = new.stopped.expect("the move copy stopped") - old.placed;
    assert!(
        q[0] as i64 > union + overlap / 2,
        "both copies are metered while both exist: pod_ms {} against {union} ms from the first placement to the last stop and {overlap} ms of overlap",
        q[0]
    );
    // Each machine's row is its own copy: no copy is metered on the other machine.
    let by_machine = quiet_rows(&api, "machine_id,app_id", &[], |r| r["group"]["app_id"] == json!("mv"), Duration::from_secs(2)).await;
    assert_eq!(by_machine.len(), 2, "one row per machine of the move: {by_machine:?}");
    for l in &mine {
        let here: Vec<&Value> = by_machine.iter().filter(|r| r["group"]["machine_id"] == json!(l.machine)).collect();
        assert_eq!(here.len(), 1, "one row for {}: {by_machine:?}", l.machine);
        check_history(Some(here[0]), &[*l], 0.5, 256, 0, &format!("mv on {}", l.machine));
    }
    let rep = mon.finish().await;
    assert!(rep.regressions.is_empty(), "committed totals fell: {:?}", rep.regressions);
    f.shutdown().await;
}
}

test! {
/// COR-320 [B] (workload labels): a label-only deploy restarts no pod (same pod ids, one
/// container, `requires_rollout` false, a new revision) and starts a new row for the rest of the
/// day: the part before the change stays under the old label and does not change afterwards
/// (identical after the later settles and after the app is gone); the part after is under the new
/// label; the `label` filter selects the period.
async fn cor320_a_label_change_starts_a_new_row_without_restarting_pods() {
    clear_of_midnight().await;
    let f = fleet(4, vec![Spec::roomy(); 3], 1, Cfg::default()).await;
    let api = f.api();
    f.deploy(uapp("lab", 0.5, 128, 1).label("team", "a")).await;
    placed(&api, "lab", 1, 60).await;
    let ids = |pods: &[Value]| pods.iter().map(|p| p["id"].as_str().unwrap_or("?").to_string()).collect::<Vec<_>>();
    let pods_before = ids(&api.pods("lab").await);
    sleep(5_000).await;
    let t_change = now_ms();
    let dep = api.deploy(uapp("lab", 0.5, 128, 1).label("team", "b")).await.ok();
    assert_eq!(dep["action"], json!("updated"), "{dep}");
    assert_eq!(dep["changes"][0]["requires_rollout"], json!(false), "{dep}");
    sleep(5_000).await;
    let team_a = |rows: &[Value]| rows.iter().find(|r| r["group"]["label:team"] == json!("a")).map(qty);
    let rows = usage(&api, "app_id,label:team", &[]).await;
    let a_early = team_a(&rows).expect("the team=a row exists");
    sleep(5_000).await;
    assert_eq!(ids(&api.pods("lab").await), pods_before, "the pod was not restarted");
    api.remove_app("lab").await.ok();
    let ls = all_stopped(&api, Some("lab"), 1, 60).await;
    assert_eq!(of_app(&ls, "lab").len(), 1, "a single pod life");
    let rows = quiet_rows(&api, "app_id,label:team", &[], |r| r["group"]["app_id"] == json!("lab"), Duration::from_secs(3)).await;
    let a = rows.iter().find(|r| r["group"]["label:team"] == json!("a")).expect("a part");
    let b = rows.iter().find(|r| r["group"]["label:team"] == json!("b")).expect("b part");
    let life = &ls[0];
    let (qa, qb) = (qty(a), qty(b));
    // The label change reaches the machine through the view and the next settle: a few seconds.
    let slack = 3_000i64;
    assert!((qa[0] as i64 - (t_change - life.placed)).abs() <= slack, "team=a ran {} ms, expected about {}", qa[0], t_change - life.placed);
    let stop = life.stopped.expect("stopped");
    assert!((qb[0] as i64 - (stop - t_change)).abs() <= slack, "team=b ran {} ms, expected about {}", qb[0], stop - t_change);
    assert!(((qa[0] + qb[0]) as i64 - (stop - life.placed)).abs() <= TOL_MS + 50, "the two parts add up to the whole life");
    // The past does not change: the team=a row after the later settles and the removal is the
    // one read right after the change (control: a build that rewrites the day's rows with the
    // new label would have moved all of it under team=b).
    assert_eq!(qa, a_early, "the team=a row stayed as it was");
    assert!(qb[0] > qa[0] / 2, "premise: the later period is not tiny, so a rewrite would be seen");
    let only_b = usage(&api, "app_id", &[("label", "team=b")]).await;
    assert_eq!(qty(by(&only_b, "app_id", "lab").expect("row under team=b")), qb, "the filter selects the period");
    f.shutdown().await;
}
}

test! {
/// COR-320 [B] (machine labels): `machines.label` starts a new row for the pod on that machine
/// under the new `machine_labels`; rows already accumulated are unchanged. The pod's life is
/// split into no label, `spot`, `on-demand` periods at the instants of the two label calls.
async fn cor320_a_machine_label_change_splits_the_rows_of_the_pods_on_it() {
    clear_of_midnight().await;
    let f = fleet(4, vec![worker(0.25), worker(0.25), worker(4.0)], 1, Cfg::default()).await;
    let api = f.api();
    f.deploy(uapp("ml", 0.5, 128, 1)).await;
    placed(&api, "ml", 1, 60).await;
    let machine = api.pods("ml").await[0]["machine_id"].as_str().expect("machine").to_string();
    sleep(4_000).await;
    let t1 = now_ms();
    api.label(&machine, json!({"capacity_type": "spot"})).await.ok();
    sleep(4_500).await;
    let part_of = |rows: &[Value], v: Option<&str>| {
        rows.iter()
            .find(|r| {
                r["group"]["app_id"] == json!("ml")
                    && match v {
                        Some(s) => r["group"]["machine_label:capacity_type"] == json!(s),
                        None => r["group"]["machine_label:capacity_type"].is_null(),
                    }
            })
            .map(qty)
    };
    let none_early = part_of(&usage(&api, "app_id,machine_label:capacity_type", &[]).await, None).expect("unlabelled part");
    sleep(2_500).await;
    let t2 = now_ms();
    api.label(&machine, json!({"capacity_type": "on-demand"})).await.ok();
    sleep(4_500).await;
    let spot_early = part_of(&usage(&api, "app_id,machine_label:capacity_type", &[]).await, Some("spot")).expect("spot part");
    api.remove_app("ml").await.ok();
    let ls = all_stopped(&api, Some("ml"), 1, 60).await;
    let life = &ls[0];
    let stop = life.stopped.expect("stopped");
    let rows = quiet_rows(&api, "app_id,machine_label:capacity_type", &[], |r| r["group"]["app_id"] == json!("ml"), Duration::from_secs(3)).await;
    let part = |v: Option<&str>| {
        rows.iter()
            .find(|r| match v {
                Some(s) => r["group"]["machine_label:capacity_type"] == json!(s),
                None => r["group"]["machine_label:capacity_type"].is_null(),
            })
            .map(qty)
            .unwrap_or_else(|| panic!("no part {v:?}: {rows:?}"))
    };
    let (none, spot, od) = (part(None), part(Some("spot")), part(Some("on-demand")));
    let slack = 3_000i64;
    assert!((none[0] as i64 - (t1 - life.placed)).abs() <= slack, "unlabelled {} vs {}", none[0], t1 - life.placed);
    assert!((spot[0] as i64 - (t2 - t1)).abs() <= slack, "spot {} vs {}", spot[0], t2 - t1);
    assert!((od[0] as i64 - (stop - t2)).abs() <= slack, "on-demand {} vs {}", od[0], stop - t2);
    assert!(((none[0] + spot[0] + od[0]) as i64 - (stop - life.placed)).abs() <= TOL_MS + 50, "the parts add up to the life");
    assert_eq!(none, none_early, "the unlabelled row did not change after the first relabel");
    assert_eq!(spot, spot_early, "the spot row did not change after the next relabel and the removal");
    // The filter by machine label (grouping) and the machine's own rows see the same split.
    let machine_rows = usage(&api, "machine_id,machine_label:capacity_type", &[]).await;
    assert!(machine_rows.iter().any(|r| r["group"]["machine_id"] == json!(machine) && r["group"]["machine_label:capacity_type"] == json!("spot")), "{machine_rows:?}");
    f.shutdown().await;
}
}

test! {
/// COR-325 [B] (live): machine rows are the machine's capacity from enrolment; idle capacity is
/// capacity minus the reservations placed on it. For three machines of 2, 4 and 0.5 cores (the
/// last holds no pod) over a 15 s window: reserved + idle accrues at capacity, the reserved part
/// at the placed pods' CPU, an empty machine is entirely idle. Negative control: idle computed
/// as the capacity (reserved ignored) would be off by the whole reservation.
async fn cor325_idle_capacity_of_live_machines_reconciles_to_capacity_minus_reservations() {
    clear_of_midnight().await;
    let specs = vec![worker(2.0), worker(4.0), Spec::exact(0.5, 1024, 50)];
    let f = fleet(4, specs, 1, Cfg::default()).await;
    let api = f.api();
    f.deploy(uapp("res", 1.0, 256, 3)).await;
    placed(&api, "res", 3, 60).await;
    sleep(3_000).await;
    let snap = || async {
        let rows = usage(&api, "machine_id,kind", &[]).await;
        let get = |m: &str, kind: &str| {
            rows.iter()
                .find(|r| r["group"]["machine_id"] == json!(m) && r["group"]["kind"] == json!(kind))
                .map(qty)
                .unwrap_or([0; 8])
        };
        let ids: Vec<String> = (0..3).map(|i| f.id(i)).collect();
        (now_ms(), ids.iter().map(|m| (get(m, "machine"), get(m, "app"))).collect::<Vec<_>>())
    };
    let (t0, s0) = snap().await;
    sleep(15_000).await;
    let (t1, s1) = snap().await;
    let dt = t1 - t0;
    let pods = lives(&api).await;
    assert!(pods.iter().all(|l| l.stopped.is_none()), "premise: no pod moved during the window: {pods:?}");
    let caps = [2.0, 4.0, 0.5];
    let tol = 2_500.0; // ms of settle granularity
    let mut loaded = 0;
    for i in 0..3 {
        let id = f.id(i);
        let rate = pods.iter().filter(|l| l.machine == id).count() as f64; // 1 core per pod
        let d_idle = (s1[i].0[1] - s0[i].0[1]) as f64;
        let d_app = (s1[i].1[1] - s0[i].1[1]) as f64;
        let cap = caps[i];
        assert!((d_app - rate * dt as f64).abs() <= (rate.max(1.0)) * tol, "machine {i}: reserved by pods {d_app} vs {rate} cores x {dt} ms");
        assert!((d_idle - (cap - rate) * dt as f64).abs() <= cap * tol, "machine {i}: idle {d_idle} vs ({cap} - {rate}) cores x {dt} ms");
        if rate == 0.0 {
            assert!(d_app == 0.0, "an empty machine reserves nothing");
            assert!((d_idle - cap * dt as f64).abs() <= cap * tol, "an empty machine is entirely idle");
        } else {
            loaded += 1;
            // Control: idle computed without the reservation would be the full capacity.
            assert!((cap * dt as f64 - d_idle).abs() > cap * tol, "machine {i}: the wrong model must be distinguishable");
        }
    }
    assert!(loaded >= 1 && pods.len() == 3);
    f.shutdown().await;
}
}

test! {
/// COR-324 [B] (live), `used` and `burst`: a pod with `max_cpu` and `max_memory` whose container
/// is sampled above its reservation shows used CPU and memory and burst above zero only for it;
/// a pod using less than it reserved has burst exactly zero. Used and burst are sampled (15 s)
/// quantities: checked within 35 % over a 60 s run. Costs under each basis equal the exact oracle
/// over the rows the cluster returned.
async fn cor324_used_and_burst_are_metered_from_samples_and_priced_by_basis() {
    clear_of_midnight().await;
    let f = fleet(5, vec![Spec::roomy(); 3], 1, Cfg::default()).await;
    let api = f.api();
    let burst = |id: &str| {
        let mut a = uapp(id, 0.5, 256, 1).build();
        a["pod_spec"]["max_cpu"] = json!(1.0);
        a["pod_spec"]["max_memory"] = json!(512 * MIB);
        a
    };
    f.c.world.set_cpu("ub/main/0", 750);
    f.c.world.set_memory("ub/main/0", 400 * MIB);
    f.c.world.set_cpu("quiet/main/0", 300);
    f.c.world.set_memory("quiet/main/0", 100 * MIB);
    f.deploy_batch(vec![burst("ub"), burst("quiet")]).await;
    placed(&api, "ub", 1, 60).await;
    placed(&api, "quiet", 1, 60).await;
    sleep(60_000).await;
    api.remove_app("ub").await.ok();
    api.remove_app("quiet").await.ok();
    let ls = all_stopped(&api, None, 2, 60).await;
    let rows = app_usage(&api, &["ub", "quiet"]).await;
    let ub = qty(by(&rows, "app_id", "ub").expect("ub"));
    let qt = qty(by(&rows, "app_id", "quiet").expect("quiet"));
    let near = |got: u64, want: f64, what: &str| {
        assert!((got as f64 - want).abs() <= 0.35 * want, "{what}: {got} vs about {want}");
    };
    near(ub[2], 0.75 * ub[0] as f64, "ub used CPU");
    near(ub[3], 0.25 * ub[0] as f64, "ub burst CPU");
    near(ub[5], 400.0 * ub[0] as f64, "ub used memory");
    near(ub[6], 144.0 * ub[0] as f64, "ub burst memory");
    near(qt[2], 0.3 * qt[0] as f64, "quiet used CPU");
    assert_eq!((qt[3], qt[6]), (0, 0), "a pod below its reservation has no burst: {qt:?}");
    let _ = ls;
    // Costs under each basis equal the exact oracle over these rows.
    for basis in ["reserved", "used", "reserved+burst"] {
        let sheet = Sheet::new("USD", Some(basis), vec![rule(&[], "0.0411", "0.00537", "0.1013")]);
        let (s, e) = around_today();
        let items = costs_all(&api, cost_body(&s, &e, &["app_id"], &[("nolabel", "x")], false, Some(&sheet))).await;
        assert!(items.is_empty(), "premise: no app carries this label");
        let items = costs_all(&api, cost_body(&s, &e, &["app_id"], &[], false, Some(&sheet))).await;
        for (id, q) in [("ub", ub), ("quiet", qt)] {
            let item = items.iter().find(|r| r["group"]["app_id"] == json!(id)).expect("cost row");
            let syn = syn(&day_of(now_ms()), "app", id, 1, &[], &[], q);
            assert_eq!(cost_strings(item), row_costs(&sheet, &syn), "{id} under {basis}");
        }
    }
    let r = Sheet::new("USD", Some("reserved"), vec![rule(&[], "1000", "0", "0")]);
    let rb = Sheet::new("USD", Some("reserved+burst"), vec![rule(&[], "1000", "0", "0")]);
    let (s, e) = around_today();
    let cost = |sh: Sheet| {
        let api = api.clone();
        let (s, e) = (s.clone(), e.clone());
        async move {
            let items = costs_all(&api, cost_body(&s, &e, &["app_id"], &[], false, Some(&sh))).await;
            ["ub", "quiet"].map(|id| items.iter().find(|r| r["group"]["app_id"] == json!(id)).map(|r| r["cpu"].as_str().expect("cpu").to_string()).expect("row"))
        }
    };
    let (a, b) = (cost(r).await, cost(rb).await);
    assert_ne!(a[0], b[0], "burst raises the cost of the pod that burst");
    assert_eq!(a[1], b[1], "and not the cost of the pod that did not");
    f.shutdown().await;
}
}

test! {
/// COR-321 [B]: a persistent volume is charged in a `volume` row (resource `<app>/<name>`): the
/// declared size in MiB times the time, from creation, also while the app is stopped, and not at
/// all after the volume is deleted. The row of a 2 GiB volume grows by 2048 MiB per millisecond
/// during a stopped window; it stops growing once the app (and with it the volume, `retain`
/// false) is removed.
async fn cor321_a_persistent_volume_is_charged_while_the_app_is_stopped_and_until_deleted() {
    clear_of_midnight().await;
    let f = fleet(4, vec![Spec::roomy(); 3], 1, Cfg::default()).await;
    let api = f.api();
    let volumes = json!({"/data": {"name": "data", "type": "persistent", "size": 2 * GIB, "retain": false}});
    f.deploy(uapp("vol", 0.1, 64, 1).set("volumes", volumes)).await;
    placed(&api, "vol", 1, 60).await;
    sleep(3_000).await;
    let vol = || async {
        let rows = usage(&api, "volume", &[]).await;
        (now_ms(), by(&rows, "volume", "vol/data").map(|r| qty(r)[7]))
    };
    let begun = Instant::now();
    let first = loop {
        let (_, v) = vol().await;
        if v.is_some_and(|v| v > 0) || begun.elapsed() > Duration::from_secs(30) {
            break v;
        }
        sleep(500).await;
    };
    assert!(
        first.is_some_and(|v| v > 0),
        "the volume has a row once it exists: {first:?}; volumes {:?}; usage {:?}",
        api.get("/v2/volumes").await.json,
        usage(&api, "kind,volume,app_id", &[]).await
    );
    api.app_action("vol", "stop").await.ok();
    wait_open(&api, "vol", 0).await;
    sleep(2_000).await;
    let (t0, v0) = vol().await;
    sleep(8_000).await;
    let (t1, v1) = vol().await;
    let (v0, v1) = (v0.expect("row"), v1.expect("row"));
    let want = 2048.0 * (t1 - t0) as f64;
    let got = (v1 - v0) as f64;
    assert!(
        (got - want).abs() <= 2048.0 * 2_500.0,
        "while the app is stopped the volume keeps accruing 2048 MiB-ms per ms: got {got}, expected about {want}"
    );
    // Control: a meter that only runs while a pod runs would show no growth in the window.
    assert!(got > 0.5 * want, "growth during the stopped window");
    // Removing the app deletes the volume (retain false): the row stops growing.
    api.remove_app("vol").await.ok();
    sleep(5_000).await;
    let (_, a) = vol().await;
    sleep(4_000).await;
    let (_, b) = vol().await;
    assert_eq!(a, b, "a deleted volume accrues nothing");
    f.shutdown().await;
}
}

// ───────────────────────────── volumes in full (COR-321) ─────────────────────────────

/// `disk_mib_ms` of every volume now (group `volume`, so every machine and label set of one
/// volume is summed) with the wall time of the read.
async fn volume_totals(api: &V2) -> (i64, BTreeMap<String, u64>) {
    let rows = usage(api, "volume", &[]).await;
    let totals = rows
        .iter()
        .filter_map(|r| {
            r["group"]["volume"]
                .as_str()
                .map(|v| (v.to_string(), qty(r)[7]))
        })
        .collect();
    (now_ms(), totals)
}

/// Two reads of the volume totals `window_ms` apart.
struct Window {
    t0: i64,
    m0: BTreeMap<String, u64>,
    t1: i64,
    m1: BTreeMap<String, u64>,
}

async fn volume_window(api: &V2, window_ms: u64) -> Window {
    let (t0, m0) = volume_totals(api).await;
    sleep(window_ms).await;
    let (t1, m1) = volume_totals(api).await;
    Window { t0, m0, t1, m1 }
}

impl Window {
    fn delta(&self, name: &str) -> u64 {
        let a = self.m0.get(name).copied().unwrap_or(0);
        let b = self.m1.get(name).copied().unwrap_or(0);
        b.saturating_sub(a)
    }

    /// `name` accrued `mib` MiB per millisecond over the window, within what the settle
    /// interval and the commit delay of each read (2.5 s of that rate) can explain. A volume
    /// charged per volume instead of per slot, or not charged in this state, is far outside it.
    #[track_caller]
    fn accrues(&self, name: &str, mib: u64, what: &str) {
        let got = self.delta(name) as f64;
        let ms = (self.t1 - self.t0) as f64;
        let want = mib as f64 * ms;
        let tol = mib as f64 * 2_500.0;
        assert!(
            (got - want).abs() <= tol,
            "{what}: {name} accrued {got} MiB-ms in {ms} ms; {mib} MiB per ms gives {want} (+-{tol})"
        );
    }

    /// `name` did not accrue anything (its row stays: history is kept).
    #[track_caller]
    fn flat(&self, name: &str, what: &str) {
        assert!(
            self.m1.get(name).is_some_and(|v| *v > 0),
            "{what}: {name} has no row: {:?}",
            self.m1
        );
        assert_eq!(
            self.m0.get(name),
            self.m1.get(name),
            "{what}: {name} still accrues"
        );
    }
}

/// Disk cost of `mib_ms` at `price` per GiB-month (a month is 730 hours), as a float.
fn disk_cost(mib_ms: u64, price: f64) -> f64 {
    mib_ms as f64 / 1024.0 / 3_600_000.0 / 730.0 * price
}

const DISK_PRICE: &str = "100000000";

/// The costs of group `volume` under a sheet that charges disk only.
async fn volume_costs(api: &V2) -> Vec<Value> {
    let (s, e) = around_today();
    let sheet = Sheet::new("USD", None, vec![rule(&[], "0", "0", DISK_PRICE)]);
    costs_all(
        api,
        cost_body(&s, &e, &["volume"], &[], false, Some(&sheet)),
    )
    .await
}

fn cost_of<'a>(items: &'a [Value], volume: &str) -> &'a Value {
    items
        .iter()
        .find(|r| r["group"]["volume"] == json!(volume))
        .unwrap_or_else(|| panic!("no cost row for volume {volume}: {items:?}"))
}

/// A volume whose charging stopped is priced exactly from its final row, and one that is still
/// charged is priced between the rows read just before and just after the costs call.
async fn assert_volume_costs(api: &V2, flat: &[&str], accruing: &[&str]) {
    let (_, before) = volume_totals(api).await;
    let items = volume_costs(api).await;
    let (_, after) = volume_totals(api).await;
    for name in flat {
        assert_eq!(before.get(*name), after.get(*name), "{name} is not flat");
        let q = before[*name];
        let want = round_half_up(&cost_n(q, DISK_PRICE, Unit::GibMonth), 2);
        let it = cost_of(&items, name);
        assert_eq!(
            it["disk"],
            json!(want),
            "cost of {name} from {q} MiB-ms: {it}"
        );
        assert_eq!(it["total"], json!(want), "{it}");
        assert_eq!(it["cpu"], json!("0.00"), "{it}");
        assert_eq!(it["memory"], json!("0.00"), "{it}");
    }
    for name in accruing {
        let it = cost_of(&items, name);
        let got: f64 = it["disk"]
            .as_str()
            .expect("disk")
            .parse()
            .expect("a decimal");
        let (lo, hi) = (
            disk_cost(before[*name], 1e8) - 0.01,
            disk_cost(after[*name], 1e8) + 0.01,
        );
        assert!(
            lo <= got && got <= hi,
            "cost of {name}: {got} is not between {lo} and {hi}: {it}"
        );
        assert!(got > 0.0, "{it}");
    }
}

test! {
/// COR-321 [B], local backing, in full (plan `cluster/usage.md` Disk; v2.md §11.5 last bullet):
/// `lo` has two slots, a persistent local volume `keep` (2 GiB, retained), `drop` (1 GiB,
/// `retain=false`) and an ephemeral one. Each persistent volume is metered per slot, kind `volume`,
/// resource `<app>/<name>`: 4096 and 2048 MiB per ms (2 slots) while the app runs, the same while
/// it is stopped, a growth of `keep` to 3 GiB is charged from the change (6144 MiB per ms from then
/// on, nothing back-dated), after the app is removed `keep` (retained) goes on and `drop` (deleted)
/// stops, its row kept. The ephemeral volume is never charged. `group_by=volume` and `app_id`
/// read the rows, and the costs are priced from them (exact for the finished row, bracketed for
/// the running one). Negative controls: the rate of `keep` is twice that of one slot, and
/// `drop` really stops.
async fn cor321_local_volumes_are_metered_per_slot_in_every_state_until_deleted() {
    clear_of_midnight().await;
    let f = fleet(4, vec![Spec::roomy(); 3], 1, Cfg::default()).await;
    let api = f.api();
    let decl = |keep: u64| {
        uapp("lo", 0.1, 64, 2).set(
            "volumes",
            json!({
                "/keep": {"name": "keep", "type": "persistent", "size": keep, "retain": true},
                "/drop": {"name": "drop", "type": "persistent", "size": GIB, "retain": false},
                "/tmp": {"name": "scratch", "type": "ephemeral", "size": GIB, "retain": true},
            }),
        )
    };
    f.deploy(decl(2 * GIB)).await;
    placed(&api, "lo", 2, 60).await;
    wait_until(LONG, "both persistent volumes have a row", || {
        let api = api.clone();
        async move {
            let (_, m) = volume_totals(&api).await;
            (m.get("lo/keep").is_some_and(|v| *v > 0) && m.get("lo/drop").is_some_and(|v| *v > 0))
                .then_some(())
        }
    })
    .await;

    // Running.
    let w = volume_window(&api, 8_000).await;
    w.accrues("lo/keep", 2 * 2048, "while the app runs");
    w.accrues("lo/drop", 2 * 1024, "while the app runs");
    assert!(
        !w.m1.contains_key("lo/scratch"),
        "an ephemeral volume is not charged: {:?}",
        w.m1
    );
    let by_app = usage(&api, "kind,app_id,volume", &[]).await;
    let vol_rows: Vec<&Value> = by_app.iter().filter(|r| r["group"]["kind"] == json!("volume")).collect();
    assert!(
        vol_rows.len() >= 2
            && vol_rows.iter().all(|r| r["group"]["app_id"] == json!("lo")
                && r["group"]["volume"].as_str().is_some_and(|v| v.starts_with("lo/"))),
        "volume rows carry kind, the mounting app and their resource: {vol_rows:?}"
    );

    // Stopped: the slots keep their volumes and the charge goes on.
    api.app_action("lo", "stop").await.ok();
    wait_open(&api, "lo", 0).await;
    sleep(2_000).await;
    let w = volume_window(&api, 8_000).await;
    w.accrues("lo/keep", 2 * 2048, "while the app is stopped");
    w.accrues("lo/drop", 2 * 1024, "while the app is stopped");

    // A size change is charged from the change.
    api.app_action("lo", "start").await.ok();
    placed(&api, "lo", 2, 60).await;
    sleep(2_000).await;
    let (t_pre, pre) = volume_totals(&api).await;
    f.deploy(decl(3 * GIB)).await;
    sleep(3_000).await;
    let w = volume_window(&api, 8_000).await;
    w.accrues("lo/keep", 2 * 3072, "after growing keep to 3 GiB");
    w.accrues("lo/drop", 2 * 1024, "after growing keep to 3 GiB (untouched volume)");
    let total = w.m1["lo/keep"] - pre["lo/keep"];
    let want = 2.0 * 3072.0 * (w.t1 - t_pre) as f64;
    assert!(
        (total as f64 - want).abs() <= 2.0 * 3072.0 * 2_500.0,
        "since the growth keep accrued {total} MiB-ms, the new size from the change gives {want}"
    );

    // Removed: keep is retained and goes on, drop is deleted and stops.
    api.remove_app("lo").await.ok();
    wait_open(&api, "lo", 0).await;
    sleep(4_000).await;
    let st = api
        .get("/v2/apps/lo/volumes/keep/status")
        .await
        .ok();
    assert!(
        st["items"].as_array().is_some_and(|a| a.len() == 2 && a.iter().all(|s| s["state"] == json!("retained"))),
        "premise: keep is retained, one entry per slot: {st}"
    );
    let w = volume_window(&api, 8_000).await;
    w.accrues("lo/keep", 2 * 3072, "retained after the app was removed");
    w.flat("lo/drop", "after drop was deleted");
    let (_, again) = volume_totals(&api).await;
    assert_eq!(again.get("lo/drop"), w.m1.get("lo/drop"), "drop stays flat");
    assert_volume_costs(&api, &["lo/drop"], &["lo/keep"]).await;
    f.shutdown().await;
}
}

test! {
/// COR-321 [B], external and shared backing, in full: `ex` has two slots, persistent external
/// disks `d1` (2 GiB, retained) and `d2` (1 GiB, `retain=false`) and a shared volume `sh` (3 GiB,
/// `retain=false`), all answered by a handler against a fake cloud. Metered per slot (4096, 2048
/// and, for the one shared volume, 3072 MiB per ms) while the app runs and while it is stopped
/// with the disks detached; `d1`'s growth to 3 GiB (a `volume.resize`) is charged from the change;
/// after the app is removed `d1` (detached, kept, `retained`) goes on and `d2` and `sh` stop once
/// deleted, their rows kept; the costs of the finished rows are exact.
async fn cor321_external_and_shared_volumes_are_metered_per_slot_in_every_state_until_deleted() {
    clear_of_midnight().await;
    let specs = vec![Spec::roomy(); 3];
    let f = fleet(
        5,
        specs.clone(),
        1,
        Cfg {
            fake_disks: true,
            idle_detach_s: Some(2),
            ..Cfg::default()
        },
    )
    .await;
    let api = f.api();
    for (i, s) in specs.iter().enumerate() {
        vol::inject_instance(&f, i, s, &format!("i-{i}")).await;
        let (id, want) = (f.id(i), format!("i-{i}"));
        wait_until(LONG, "the machine shows its instance id", || {
            let (api, id, want) = (api.clone(), id.clone(), want.clone());
            async move {
                let r = api.get(&format!("/v2/machines/{id}")).await;
                (r.status == 200 && r.json["instance_id"] == json!(want)).then_some(())
            }
        })
        .await;
    }
    f.c.world.exit_after("fixture/vh", 0, Duration::from_millis(300));
    api.deploy(vol::handler_app("vh")).await.ok();
    let infra_key = api.create_token("infrastructure", None, None).await.value;
    let cloud = vol::Cloud::start(
        vec![f.v2(0)],
        vec![V2::node_tls(&f.c, 0, Some(&infra_key))],
    );
    let decl = |d1: u64| {
        uapp("ex", 0.1, 64, 2).set(
            "volumes",
            json!({
                "/d1": {"name": "d1", "type": "persistent", "size": d1, "retain": true},
                "/d2": {"name": "d2", "type": "persistent", "size": GIB, "retain": false},
                "/sh": {"name": "sh", "type": "shared", "size": 3 * GIB, "retain": false},
            }),
        )
    };
    f.deploy(decl(2 * GIB)).await;
    placed(&api, "ex", 2, 60).await;
    for slot in 0..2 {
        vol::wait_state(&api, "ex", "d1", Some(slot), "available", 60).await;
        vol::wait_state(&api, "ex", "d2", Some(slot), "available", 60).await;
    }
    vol::wait_state(&api, "ex", "sh", None, "available", 60).await;
    wait_until(LONG, "the three volumes have a row", || {
        let api = api.clone();
        async move {
            let (_, m) = volume_totals(&api).await;
            ["ex/d1", "ex/d2", "ex/sh"]
                .iter()
                .all(|n| m.get(*n).is_some_and(|v| *v > 0))
                .then_some(())
        }
    })
    .await;

    // Running.
    let w = volume_window(&api, 8_000).await;
    w.accrues("ex/d1", 2 * 2048, "while the app runs");
    w.accrues("ex/d2", 2 * 1024, "while the app runs");
    w.accrues("ex/sh", 3072, "while the app runs (one volume for the app)");

    // Stopped: the persistent disks are detached after 2 s, the charge goes on.
    api.app_action("ex", "stop").await.ok();
    wait_open(&api, "ex", 0).await;
    for slot in 0..2 {
        vol::wait_state(&api, "ex", "d1", Some(slot), "detached", 60).await;
        vol::wait_state(&api, "ex", "d2", Some(slot), "detached", 60).await;
    }
    sleep(2_000).await;
    let w = volume_window(&api, 8_000).await;
    w.accrues("ex/d1", 2 * 2048, "while the app is stopped and its disks are detached");
    w.accrues("ex/d2", 2 * 1024, "while the app is stopped and its disks are detached");
    w.accrues("ex/sh", 3072, "while the app is stopped");

    // Started again and grown: charged from the change.
    api.app_action("ex", "start").await.ok();
    placed(&api, "ex", 2, 60).await;
    for slot in 0..2 {
        vol::wait_state(&api, "ex", "d1", Some(slot), "available", 60).await;
    }
    f.deploy(decl(3 * GIB)).await;
    for slot in 0..2 {
        vol::wait_state(&api, "ex", "d1", Some(slot), "available", 60).await;
    }
    wait_until(LONG, "the resize was sent and answered", || {
        let n = cloud
            .answers()
            .iter()
            .filter(|(verb, _, applied)| verb == "resized" && *applied)
            .count();
        async move { (n == 2).then_some(()) }
    })
    .await;
    sleep(3_000).await;
    let w = volume_window(&api, 8_000).await;
    w.accrues("ex/d1", 2 * 3072, "after growing d1 to 3 GiB");
    w.accrues("ex/d2", 2 * 1024, "after growing d1 (untouched volume)");

    // Removed: d1 is retained and goes on; d2 and sh are deleted and stop.
    api.remove_app("ex").await.ok();
    wait_open(&api, "ex", 0).await;
    for slot in 0..2 {
        vol::wait_state(&api, "ex", "d1", Some(slot), "retained", 60).await;
    }
    for gone in ["d2", "sh"] {
        wait_until(LONG, &format!("{gone} is deleted"), || {
            let api = api.clone();
            async move {
                (api.get(&format!("/v2/apps/ex/volumes/{gone}/status")).await.status == 404)
                    .then_some(())
            }
        })
        .await;
    }
    sleep(3_000).await;
    let w = volume_window(&api, 8_000).await;
    w.accrues("ex/d1", 2 * 3072, "retained after the app was removed");
    w.flat("ex/d2", "after d2 was deleted");
    w.flat("ex/sh", "after sh was deleted");
    assert_volume_costs(&api, &["ex/d2", "ex/sh"], &["ex/d1"]).await;
    assert!(cloud.violations().is_empty(), "{:?}", cloud.violations());
    cloud.stop().await;
    f.shutdown().await;
}
}

test_alone! {
/// EDGE-307 [B]: a settle that crosses 00:00 UTC is split at the boundary: with every node's day
/// clock moved so that midnight falls 100 s after the test starts, a pod placed before and stopped
/// after has one row on each day whose `pod_ms` are the time before and after the boundary
/// (sums to the interval), the memory and CPU the same, `daily=true` returns both days; a pod
/// stopped before the boundary has no row on the new day. (A stop at exactly 00:00:00.000 and the
/// monotonic/wall clock difference are not testable in process.)
async fn edge307_a_pod_running_across_midnight_is_split_at_the_boundary() {
    let t0 = now_ms();
    let boundary = t0 + 100_000;
    // The nodes' clock is `real + offset`: it reads 00:00:00.000 at `boundary`.
    let offset = (-boundary).rem_euclid(DAY);
    let f = fleet(5, vec![Spec::roomy(); 3], 1, Cfg { offset_ms: Some(offset), ..Cfg::default() }).await;
    let api = f.api();
    let node_day = |real: i64| day_of(real + offset);
    f.deploy(uapp("early", 0.5, 128, 1)).await;
    f.deploy(uapp("cross", 1.0, 256, 1)).await;
    placed(&api, "cross", 1, 60).await;
    placed(&api, "early", 1, 60).await;
    sleep(3_000).await;
    api.remove_app("early").await.ok();
    let ls0 = all_stopped(&api, Some("early"), 1, 60).await;
    assert!(now_ms() < boundary - 5_000, "premise: the boundary was still ahead when the early pod stopped ({} ms left)", boundary - now_ms());
    let _ = ls0;
    // Wait past the boundary and a few settles.
    while now_ms() < boundary + 6_000 {
        sleep(500).await;
    }
    api.remove_app("cross").await.ok();
    let ls = all_stopped(&api, Some("cross"), 1, 60).await;
    let life = ls.iter().find(|l| l.app == "cross").expect("cross").clone();
    let stop = life.stopped.expect("stopped");
    assert!(life.placed < boundary && boundary < stop, "premise: the pod ran across the boundary: placed {} boundary {boundary} stopped {stop}", life.placed);
    let d0 = node_day(boundary - 1);
    let d1 = node_day(boundary + 1);
    assert_ne!(d0, d1, "the node clock crossed a day");
    let (s, e) = (node_day(t0 - DAY), node_day(boundary + DAY));
    let daily = quiet_rows_range(&api, &s, &e).await;
    let part = |app: &str, day: &str| daily.iter().find(|r| r["group"]["app_id"] == json!(app) && r["day"] == json!(day)).map(qty);
    let before = part("cross", &d0).expect("the day before the boundary has a row");
    let after = part("cross", &d1).expect("the day after the boundary has a row");
    let tol = TOL_MS + 400;
    assert!((before[0] as i64 - (boundary - life.placed)).abs() <= tol, "before: {} vs {}", before[0], boundary - life.placed);
    assert!((after[0] as i64 - (stop - boundary)).abs() <= tol, "after: {} vs {}", after[0], stop - boundary);
    assert!((before[0] as i64 + after[0] as i64 - (stop - life.placed)).abs() <= TOL_MS + 50, "the two parts sum to the interval");
    for (q, what) in [(before, "before"), (after, "after")] {
        assert!((q[1] as i64 - q[0] as i64).abs() <= 2, "{what}: 1 core: core-ms equal ms: {q:?}");
        assert!((q[4] as i64 - 256 * q[0] as i64).abs() <= 3, "{what}: 256 MiB: {q:?}");
    }
    // A pod that stopped before the boundary adds nothing to the new day.
    assert!(part("early", &d0).is_some(), "the early pod has its row on the first day");
    assert!(part("early", &d1).is_none(), "and none on the second: {daily:?}");
    // Control: attributing the whole settle to the day of the settle would leave the first day
    // with only the part up to the previous settle: it is the boundary that makes it long.
    assert!(before[0] > 1_000 && after[0] > 1_000, "premise: both parts are long enough to tell {before:?} {after:?}");
    f.shutdown().await;
}
}

async fn quiet_rows_range(api: &V2, start: &str, end: &str) -> Vec<Value> {
    let mut last: Option<Vec<Value>> = None;
    let mut since = Instant::now();
    let begun = Instant::now();
    loop {
        // App rows only: the machines' rows keep growing for as long as they run.
        let rows: Vec<Value> = usage_in(api, start, end, "app_id", &[("daily", "true")])
            .await
            .into_iter()
            .filter(|r| r["group"]["app_id"].is_string())
            .collect();
        if last.as_ref() == Some(&rows) {
            if since.elapsed() >= Duration::from_secs(3) {
                return rows;
            }
        } else {
            last = Some(rows);
            since = Instant::now();
        }
        assert!(
            begun.elapsed() < Duration::from_secs(90),
            "daily rows keep changing: {last:?}"
        );
        sleep(300).await;
    }
}

// ───────────────────────────── durability ─────────────────────────────

/// What a churn test asserts at the end: the app's rows equal the placement history on the one
/// machine, never fell on any controller, and are identical on every controller.
async fn finish_history(
    f: &Fleet,
    mon: Monitor,
    app: &str,
    cpu: f64,
    mib: u64,
    slack: i64,
    controllers: usize,
) {
    let api = f.api();
    api.remove_app(app).await.ok();
    let ls = all_stopped(&api, Some(app), 1, 60).await;
    let mine = of_app(&ls, app);
    let rows = quiet_rows(&api, "kind,app_id", &[], app_rows, Duration::from_secs(3)).await;
    check_history(by(&rows, "app_id", app), &mine, cpu, mib, slack, app);
    let rep = mon.finish().await;
    assert!(rep.polls > 20, "the monitor polled {} times", rep.polls);
    assert!(
        rep.regressions.is_empty(),
        "a committed total fell: {:?}",
        rep.regressions
    );
    for i in 0..controllers {
        let theirs = quiet_rows(
            &f.v2(i),
            "kind,app_id",
            &[],
            app_rows,
            Duration::from_secs(2),
        )
        .await;
        assert_eq!(theirs, rows, "controller #{i} holds the same rows");
    }
}

async fn churn_fleet(lane: usize) -> Fleet {
    clear_of_midnight().await;
    // Three controllers too small for the pods; one worker where all of them go.
    let specs = vec![tiny_ctl(), tiny_ctl(), tiny_ctl(), worker(4.0)];
    let f = fleet(lane, specs, 3, Cfg::default()).await;
    f.deploy(uapp("keep", 0.5, 128, 3)).await;
    placed(&f.api(), "keep", 3, 60).await;
    let ls = lives(&f.api()).await;
    assert!(
        ls.iter().all(|l| l.machine == f.id(3)),
        "premise: every pod is on the worker: {ls:?}"
    );
    f
}

test! {
/// FT-306 [B]: killing the leader loses nothing that was committed: no row of any controller
/// ever shows a smaller value (monitored on all three every 150 ms across the failover), the
/// worker's reports keep arriving at the new leader, the old leader catches up when it starts
/// again, and at the end every controller holds the same rows, equal to the placement history.
async fn ft306_a_leader_kill_loses_no_committed_usage() {
    let mut f = churn_fleet(5).await;
    let apis: Vec<V2> = (0..3).map(|i| f.v2(i)).collect();
    let mon = Monitor::start(apis, mq("kind,app_id,machine_id"), app_rows);
    sleep(4_000).await;
    let old = f.c.leader().await;
    mon.gate(old, false);
    f.c.kill(old).await;
    let new = f.c.leader().await;
    assert_ne!(new, old, "premise: another controller leads");
    sleep(5_000).await;
    f.c.start(old).await;
    f.wait_local(old).await;
    mon.gate(old, true);
    sleep(4_000).await;
    finish_history(&f, mon, "keep", 0.5, 128, 0, 3).await;
    f.shutdown().await;
}
}

test! {
/// FT-306 [B]: a leader that restarts at once (kill and start in one step) loses nothing
/// either; same monitoring and final comparison as the kill.
async fn ft306_a_leader_restart_loses_no_committed_usage() {
    let mut f = churn_fleet(5).await;
    let apis: Vec<V2> = (0..3).map(|i| f.v2(i)).collect();
    let mon = Monitor::start(apis, mq("kind,app_id,machine_id"), app_rows);
    sleep(4_000).await;
    let old = f.c.leader().await;
    mon.gate(old, false);
    f.bounce(old).await;
    mon.gate(old, true);
    sleep(6_000).await;
    finish_history(&f, mon, "keep", 0.5, 128, 0, 3).await;
    f.shutdown().await;
}
}

test! {
/// FT-306 / FT-307 [B]: a worker cut off from the leader for several report intervals (inbound
/// TCP to the controller blocked for 6 s, SWIM left alone so nothing is rescheduled) and then
/// reconnected loses no reserved time: the rows do not move while it is cut off (non-vacuous),
/// the resent cumulative report catches up the whole outage, and the total equals the placement
/// history. Negative control: the whole cut-off window is in the total.
async fn ft306_a_worker_cut_off_for_several_report_intervals_loses_nothing_after_it_reconnects() {
    clear_of_midnight().await;
    let f = fleet(5, vec![tiny_ctl(), worker(4.0)], 1, Cfg::default()).await;
    let api = f.api();
    f.deploy(uapp("cut", 0.5, 128, 2)).await;
    placed(&api, "cut", 2, 60).await;
    let mon = Monitor::start(vec![f.v2(0)], mq("kind,app_id"), app_rows);
    sleep(4_000).await;
    let read = || async { qty(by(&usage(&api, "kind,app_id", &[]).await, "app_id", "cut").expect("row")) };
    f.c.block_inbound_tcp(0);
    sleep(1_500).await;
    let frozen_at = read().await;
    let t_block = now_ms();
    sleep(6_000).await;
    let frozen_later = read().await;
    let t_unblock = now_ms();
    f.c.heal_inbound_tcp(0);
    let grew = frozen_later[0] as i64 - frozen_at[0] as i64;
    assert!(grew < 2_000 * 2, "while the worker is cut off the leader receives nothing: pod_ms grew by {grew} in {} ms", t_unblock - t_block);
    // Reconnected: the rows catch up.
    sleep(6_000).await;
    let after = read().await;
    let caught = after[0] as i64 - frozen_later[0] as i64;
    assert!(caught > 2 * 6_000, "the cumulative report catches up the outage: grew by {caught}");
    assert_eq!(of_app(&lives(&api).await, "cut").len(), 2, "premise: the pods stayed where they were");
    finish_history(&f, mon, "cut", 0.5, 128, 0, 1).await;
    f.shutdown().await;
}
}

test! {
/// FT-307 [B] / REC: the daemon of the machine that hosts the pods restarts: the containers keep
/// running, the machine settles across the outage and its reports continue; the total equals
/// the placement history of the pods (the outage included) and never fell. Negative control: a
/// meter that stops while the daemon is down would miss the outage.
async fn ft307_a_daemon_restart_of_the_pod_hosting_machine_loses_no_reserved_time() {
    clear_of_midnight().await;
    let mut f = fleet(5, vec![tiny_ctl(), worker(4.0)], 1, Cfg::default()).await;
    let api = f.api();
    f.deploy(uapp("host", 0.5, 128, 2)).await;
    placed(&api, "host", 2, 60).await;
    let mon = Monitor::start(vec![f.v2(0)], mq("kind,app_id"), app_rows);
    sleep(5_000).await;
    let down = now_ms();
    f.c.kill(1).await;
    sleep(1_200).await;
    f.c.start(1).await;
    f.wait_local(1).await;
    let outage = now_ms() - down;
    assert!(outage > 1_000, "premise: the daemon was down for {outage} ms");
    sleep(5_000).await;
    let ls = lives(&api).await;
    assert_eq!(of_app(&ls, "host").len(), 2, "premise: the restart adopted the containers, no pod was replaced: {ls:?}");
    finish_history(&f, mon, "host", 0.5, 128, 0, 1).await;
    f.shutdown().await;
}
}

test! {
/// FT-307 [B]: a machine removed for good: its pods' reserved time is filled from placement
/// state up to the time they are marked stopped, although the machine reported nothing after it
/// was killed: the pod's rows keep what the worker reported, plus the gap up to the stop, and
/// stop growing. Negative control: the metered time is longer than what the worker alone could
/// have reported before it died.
async fn ft307_a_machine_removed_for_good_is_filled_up_to_the_pod_stop() {
    clear_of_midnight().await;
    let mut f = fleet(5, vec![tiny_ctl(), worker(2.0)], 1, Cfg::default()).await;
    let api = f.api();
    f.deploy(uapp("gone", 1.0, 256, 1)).await;
    placed(&api, "gone", 1, 60).await;
    sleep(5_000).await;
    let worker_id = f.id(1);
    let t_kill = now_ms();
    f.c.kill(1).await;
    wait_until(LONG, "the machine is unreachable", || async {
        let m = api.get(&format!("/v2/machines/{worker_id}")).await;
        (m.status == 200 && m.json["status"] == json!("unreachable")).then_some(())
    })
    .await;
    sleep(3_000).await;
    let r = api.remove_machine(&worker_id, true).await.ok();
    assert_eq!(r["removed"], json!(true), "{r}");
    let ls = all_stopped(&api, Some("gone"), 1, 60).await;
    let mine = of_app(&ls, "gone");
    assert_eq!(mine.len(), 1, "{mine:?}");
    let rows = quiet_rows(&api, "machine_id,app_id", &[], |r| r["group"]["app_id"] == json!("gone"), Duration::from_secs(4)).await;
    assert_eq!(rows.len(), 1, "{rows:?}");
    let q = check_history(rows.first(), &mine, 1.0, 256, 1_500, "gone");
    assert!(
        q[0] as i64 >= (t_kill - mine[0].placed) + 500,
        "the fill covers the time after the worker's last report: metered {} ms, the worker was alive for about {}",
        q[0],
        t_kill - mine[0].placed
    );
    assert_eq!(rows[0]["group"]["machine_id"], json!(worker_id));
    f.shutdown().await;
}
}
