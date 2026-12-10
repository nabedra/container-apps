//! App autoscaling on metrics scraped from the app's `metrics_port` (`Metric.custom(source="app")`;
//! plan `cluster/app/scaling.md` and `pod_spec.md`; v2.md §7.1, §9, §11.2; rubric COR-302, COR-303,
//! COR-301, COR-127; `machine/scrape.rs`, `scaling/mod.rs`). The fake runtime serves a pod's
//! `/metrics` text through `world.set_metrics(pattern, text)` (`pattern` is a substring of the
//! container's image or `nca.alloc` label: `<app>/main/<slot>`; default: no endpoint). The harness
//! scrapes and evaluates every 250 ms. Helpers: `support/v2_autoscaling.rs` (`Lab`, six lanes, test
//! ids 104-109). `[B]` marks a record `docs/testing/BETA-BLOCKERS.md` lists as a launch blocker
//! of the 1.1.0 public beta: COR-301, COR-302, COR-303, COR-127.
//!
//! What the plan says and what these tests pin:
//! - `total`: `desired = ceil(observed_total / target)`, the total being the sum of the latest
//!   fresh sample of each pod, a pod counted once however often it is scraped.
//! - `mean`: `desired = ceil(current_pods * observed_mean / target)`, the mean over the pods that
//!   have a fresh sample.
//! - A rule without fresh data (no endpoint, a body that holds no sample of its name, malformed
//!   text, older than `max_age`) or with data for only some of the pods cannot shrink the app;
//!   scale-up goes on. Missing data is never zero demand.
//! - `apps.metrics` shows the latest scraped value per name under `custom` (v2.md §11.2: "`custom`
//!   = latest per name"); only the names an `app` rule asks for are scraped.
//! - Counters against gauges: the plan and v2.md say nothing about Prometheus metric types. The
//!   scraper reads the text format's value as it is (a `# TYPE x counter` metric is its raw value,
//!   not a rate; all series of a name, any labels, are summed into the pod's value), so these
//!   tests pin that and nothing more.
//!
//! Every test names its negative control (a differential in the same test: the same input with
//! the one property switched, which must give the other outcome).

#[path = "support/v2_autoscaling.rs"]
mod asc;
mod support;

use asc::*;
use serde_json::{Value, json};
use std::time::Duration;
use support::v2::AppJson;

const Q: &str = "queue_depth";

fn secs(n: u64) -> Duration {
    Duration::from_secs(n)
}

/// An app whose pods serve `/metrics` on 9100.
fn scraped(id: &str, scale: Value) -> AppJson {
    let mut a = asvc(id, 0.1, 32);
    a.0["pod_spec"]["metrics_port"] = json!(9100);
    with_scale(a, scale)
}

/// Slots `slots` of `app` serve `text` from now on (`None`: no endpoint).
fn serve(lab: &Lab, app: &str, slots: std::ops::Range<u32>, text: Option<&str>) {
    for s in slots {
        lab.c.world.set_metrics(&format!("{app}/main/{s}"), text);
    }
}

fn gauge(v: f64) -> String {
    format!("# TYPE {Q} gauge\n{Q} {v}\n")
}

/// COR-302 [B] (source `app`, total), COR-301 [B] (scale up and down on a scraped value), COR-303
/// [B] (a pod without an endpoint, or data for only some pods, never shrinks the app). Rule
/// `queue_depth` total, target 10, 2..9 pods, cooldowns 1 s up and 1.5 s down. Slot 0 alone serves
/// 40: 2 -> 4 (the pods without an endpoint are no demand and no failure; the count holds at 4
/// for 3 s). Slot 0 serving 5 alone would recommend 1 (clamped to 2) but 3 of the 4 pods report
/// nothing: the count stays 4 for 4 s, longer than the down cooldown. All four serving 5: total 20,
/// the count falls to 2 and stays (10 / 10 = 1, clamped to min). Two pods serving 30: 60 / 10 = 6.
/// Negative control: the partial-data window and the full-data step differ only in which slots
/// serve; a build that reads missing data as zero, or that shrinks on partial data, fails the
/// first, and one that ignores scraped values never grows.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor302_a_scraped_total_rule_scales_up_and_down_and_partial_data_never_shrinks() {
    let lab = Lab::one(0).await;
    let pol = policy(
        2,
        9,
        vec![r_custom(Q, 10.0, "total", "app", 60_000)],
        1_000,
        1_500,
    );
    serve(&lab, "scr-up", 0..1, Some(&gauge(40.0)));
    lab.put(scraped("scr-up", pol)).await;
    let up = lab.watch("scr-up", secs(20), |t| t.last() == Some(4)).await;
    assert_eq!(
        up.counts(),
        vec![2, 4],
        "40 / 10 from one scraped pod: {up:?}"
    );
    lab.wait_running("scr-up", 4, 40).await;
    lab.stays_at("scr-up", 4, secs(3)).await;

    // Partial data: only one of four pods reports, and it reports a low value.
    serve(&lab, "scr-up", 0..1, Some(&gauge(5.0)));
    lab.stays_at("scr-up", 4, secs(4)).await;

    // The same low value from every pod shrinks the app (the control of the window above).
    serve(&lab, "scr-up", 0..4, Some(&gauge(5.0)));
    let down = lab.watch("scr-up", secs(20), |t| t.last() == Some(2)).await;
    assert_eq!(down.counts(), vec![4, 2], "4 x 5 = 20 / 10: {down:?}");
    lab.wait_running("scr-up", 2, 40).await;
    lab.stays_at("scr-up", 2, secs(3)).await;

    // And up again on a scraped value: two pods at 30 (the slots that come back serve nothing).
    serve(&lab, "scr-up", 2..9, None);
    serve(&lab, "scr-up", 0..2, Some(&gauge(30.0)));
    let up = lab.watch("scr-up", secs(20), |t| t.last() == Some(6)).await;
    assert_eq!(up.counts(), vec![2, 6], "2 x 30 = 60 / 10: {up:?}");
    lab.shutdown().await;
}

/// COR-303 [B], COR-302 [B]: scraped data that is missing, malformed or stale never lets the app
/// shrink, and is never read as zero demand. Rule `queue_depth` total, target 10, `max_age` 2 s,
/// 2..9 pods, cooldowns 0.5 s. The app rises to 4 on a fresh 40 from slot 0; then, each time after
/// a fresh sample, every pod (a) answers nothing, (b) answers text that is not the exposition format
/// (an unclosed label set, a value that is no number), (c) answers only other metric names, (d)
/// answers non-finite values (`NaN`, `+Inf`, `-Inf`): the count stays 4 for 4.5 s (longer than
/// `max_age` plus both cooldowns). Negative control: the same four pods answering a fresh 5 each
/// shrink the app to 2, so the holds above are the rule's missing data and not a rule that
/// cannot shrink.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor303_missing_malformed_or_stale_scraped_data_never_shrinks_the_app() {
    let lab = Lab::one(1).await;
    let pol = policy(
        2,
        9,
        vec![r_custom(Q, 10.0, "total", "app", 2_000)],
        500,
        500,
    );
    serve(&lab, "scr-stale", 0..1, Some(&gauge(40.0)));
    lab.put(scraped("scr-stale", pol)).await;
    lab.wait_desired("scr-stale", 4, 20).await;
    lab.wait_running("scr-stale", 4, 40).await;
    let modes: [(&str, Option<&str>); 4] = [
        ("no endpoint", None),
        (
            "malformed text",
            Some(
                "not the exposition format {{{\nqueue_depth{queue=\"a\" 5\nqueue_depth five\nqueue_depth\n",
            ),
        ),
        (
            "other names only",
            Some("other_gauge 1\nqueue_depth_total_other 2\n"),
        ),
        (
            "non-finite values",
            Some("queue_depth NaN\nqueue_depth +Inf\nqueue_depth -Inf\n"),
        ),
    ];
    for (what, text) in modes {
        // A fresh sample from slot 0 (the one that asks for 4) before each mode.
        serve(&lab, "scr-stale", 0..4, None);
        serve(&lab, "scr-stale", 0..1, Some(&gauge(40.0)));
        tokio::time::sleep(secs(1)).await;
        serve(&lab, "scr-stale", 0..4, text);
        lab.stays_at("scr-stale", 4, Duration::from_millis(4_500))
            .await;
        let st = lab.status("scr-stale").await;
        assert_eq!(st["desired_pods"], json!(4), "{what}: {st}");
    }
    // Control: fresh low values from every pod shrink the app.
    serve(&lab, "scr-stale", 0..4, Some(&gauge(5.0)));
    lab.wait_desired("scr-stale", 2, 20).await;
    lab.shutdown().await;
}

/// COR-301 [B], COR-302 [B]: `total` against `mean` on scraped values, as the plan states them
/// (`total`: ceil(observed_total / target); `mean`: ceil(current_pods x observed_mean / target)).
/// Two apps of 4 pods, target 100, cooldowns 0.5 s (each watch stops at its first 8); slots 0 and 1 serve
/// 200 once both apps run, slots 2 and 3 nothing. `total` sees 400 -> 4 (holds for 4 s); `mean` sees a mean of 200 ->
/// ceil(4 x 200 / 100) = 8. Then the `total` app's four pods serve 200 each: 800 / 100 = 8.
/// Negative control: the two apps differ only in `aggregation`; each result fails the other's
/// rule (a build that reads `total` as `mean` gives 8 first, one that reads `mean` as `total`
/// gives 4).
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor301_total_and_mean_aggregation_of_scraped_values() {
    let lab = Lab::one(2).await;
    let rule = |agg: &str| vec![r_custom(Q, 100.0, agg, "app", 60_000)];
    for (id, agg) in [("scr-tot", "total"), ("scr-avg", "mean")] {
        lab.put(scraped(id, policy(4, 9, rule(agg), 500, 500)))
            .await;
    }
    for id in ["scr-tot", "scr-avg"] {
        lab.wait_running(id, 4, 40).await;
    }
    // Both apps stand at 4 without data; now slots 0 and 1 of each start to report.
    for id in ["scr-tot", "scr-avg"] {
        serve(&lab, id, 0..2, Some(&gauge(200.0)));
    }
    let avg = lab
        .watch("scr-avg", secs(20), |t| t.last() == Some(8))
        .await;
    assert_eq!(
        avg.counts(),
        vec![4, 8],
        "mean: ceil(4 x 200 / 100): {avg:?}"
    );
    lab.stays_at("scr-tot", 4, secs(4)).await;

    serve(&lab, "scr-tot", 0..4, Some(&gauge(200.0)));
    let tot = lab
        .watch("scr-tot", secs(20), |t| t.last() == Some(8))
        .await;
    assert_eq!(tot.counts(), vec![4, 8], "total: 4 x 200 / 100: {tot:?}");
    lab.shutdown().await;
}

/// COR-302 [B] (a): a pod counts once however often it is scraped. Rule total, target 100, 3..9
/// pods, up cooldown 0.5 s, every pod serving 100: the harness scrapes every 250 ms, so five
/// seconds hold twenty scrapes of each pod, and the count stays 3 (300 / 100), not 60. Then each
/// pod serves 150: 450 / 100 = 5 and no more over the next 3 s (a pod that is scraped again
/// replaces its sample, it does not add to it). Negative control: the step to 5 proves the values
/// are read, and a build that sums every scrape would have left 3 within the first second.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor302_a_pod_scraped_many_times_counts_once() {
    let lab = Lab::one(3).await;
    let pol = policy(
        3,
        9,
        vec![r_custom(Q, 100.0, "total", "app", 60_000)],
        500,
        60_000,
    );
    serve(&lab, "scr-once", 0..3, Some(&gauge(100.0)));
    lab.put(scraped("scr-once", pol)).await;
    lab.wait_running("scr-once", 3, 40).await;
    lab.stays_at("scr-once", 3, secs(5)).await;
    serve(&lab, "scr-once", 0..3, Some(&gauge(150.0)));
    let t = lab
        .watch("scr-once", secs(20), |t| t.last() == Some(5))
        .await;
    assert_eq!(t.counts(), vec![3, 5], "3 x 150 / 100: {t:?}");
    lab.stays_at("scr-once", 5, secs(3)).await;
    lab.shutdown().await;
}

/// COR-127 [B], COR-302 [B]: what is read from the text, and where a scraped value shows. One pod's
/// body has comment lines, a `gauge` with two labelled series (3 and 4, the second with a
/// timestamp), a `counter` and a metric no rule names. A rule on `queue_depth` (target 1) sees 7
/// (the series of a name are summed, the comments, the timestamp and the other names are ignored):
/// the app rises to 7. A rule on the counter `jobs_total` (target 40) sees its raw value 120: 3 pods.
/// `GET /v2/apps/{id}/metrics` shows `custom` as the latest value per name, and only the names a
/// rule asks for (`queue_depth` for the first app, `jobs_total` for the second; never
/// `other_metric`), and follows the pod when it serves another value (9). Negative control: the
/// absent names, and the two apps reading different names from the same text.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor127_scraped_text_is_summed_by_name_and_shows_in_the_app_metrics() {
    let lab = Lab::one(4).await;
    let body = "# HELP queue_depth Jobs waiting.\n\
                # TYPE queue_depth gauge\n\
                queue_depth{queue=\"a\"} 3\n\
                queue_depth{queue=\"b\"} 4 1700000000000\n\
                # TYPE jobs_total counter\n\
                jobs_total 120\n\
                other_metric 999\n";
    serve(&lab, "scr-gauge", 0..1, Some(body));
    serve(&lab, "scr-cnt", 0..1, Some(body));
    lab.put(scraped(
        "scr-gauge",
        policy(
            1,
            9,
            vec![r_custom(Q, 1.0, "total", "app", 60_000)],
            500,
            60_000,
        ),
    ))
    .await;
    lab.put(scraped(
        "scr-cnt",
        policy(
            1,
            9,
            vec![r_custom("jobs_total", 40.0, "total", "app", 60_000)],
            500,
            60_000,
        ),
    ))
    .await;
    lab.wait_desired("scr-gauge", 7, 30).await;
    lab.wait_desired("scr-cnt", 3, 30).await;
    lab.stays_at("scr-gauge", 7, secs(2)).await;
    lab.stays_at("scr-cnt", 3, secs(2)).await;

    let custom = |m: &Value| m["custom"].as_object().cloned().unwrap_or_default();
    let m = lab.app_metrics("scr-gauge").await;
    let c = custom(&m);
    assert_eq!(c.get(Q).and_then(Value::as_f64), Some(7.0), "{m}");
    assert!(
        !c.contains_key("jobs_total") && !c.contains_key("other_metric"),
        "only the names a rule asks for are scraped: {m}"
    );
    let m = lab.app_metrics("scr-cnt").await;
    let c = custom(&m);
    assert_eq!(
        c.get("jobs_total").and_then(Value::as_f64),
        Some(120.0),
        "{m}"
    );
    assert!(
        !c.contains_key(Q) && !c.contains_key("other_metric"),
        "the counter's app does not scrape the gauge: {m}"
    );

    // The latest value follows the pod.
    serve(&lab, "scr-gauge", 0..1, Some(&gauge(9.0)));
    support::wait_until(secs(20), "apps.metrics shows 9", || {
        let lab = &lab;
        async move {
            let m = lab.app_metrics("scr-gauge").await;
            (m["custom"][Q].as_f64() == Some(9.0)).then_some(())
        }
    })
    .await;
    lab.wait_desired("scr-gauge", 9, 30).await;
    lab.shutdown().await;
}
