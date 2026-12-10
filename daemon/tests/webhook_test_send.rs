mod support;

use axum::{
    Json, Router,
    extract::{Path, State},
    http::{HeaderMap, StatusCode},
    routing::post,
};
use futures_util::{StreamExt, stream};
use nabedra_container_apps::types::{Outcome, event_type};
use nabedra_container_apps::{NodeConfig, events};
use serde_json::{Value, json};
use std::collections::{BTreeMap, HashMap};
use std::sync::{Arc, Mutex};
use std::time::Duration;
use support::{Admin, Cluster, LONG, NodeOpts, wait_for};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpListener;

type Receipts = Arc<Mutex<HashMap<String, Vec<u64>>>>;

/// Consume the actual request and send a final status followed by a truncated
/// body. A separate case closes without sending a response head.
async fn reply_then_close(receiver: TcpListener, status: Option<u16>, expected_hook: String) {
    let (mut stream, _) = receiver.accept().await.unwrap();
    let mut request = Vec::new();
    let mut block = [0; 1024];
    let (body_start, length) = loop {
        let n = stream.read(&mut block).await.unwrap();
        assert!(n != 0, "webhook request closed before its headers");
        request.extend_from_slice(&block[..n]);
        assert!(request.len() < 8192, "oversized fixture request");
        if let Some(end) = request.windows(4).position(|w| w == b"\r\n\r\n") {
            let head = std::str::from_utf8(&request[..end]).unwrap();
            let length = head
                .lines()
                .filter_map(|line| line.split_once(':'))
                .find_map(|(name, value)| {
                    name.eq_ignore_ascii_case("content-length")
                        .then(|| value.trim().parse::<usize>().unwrap())
                })
                .expect("synthetic webhook has a content length");
            break (end + 4, length);
        }
    };
    while request.len() < body_start + length {
        let n = stream.read(&mut block).await.unwrap();
        assert!(n != 0, "webhook request closed before its body");
        request.extend_from_slice(&block[..n]);
    }
    let events: Vec<Value> = serde_json::from_slice(&request[body_start..body_start + length])
        .expect("synthetic webhook body");
    assert_eq!(events.len(), 1);
    assert_eq!(events[0]["id"], 0);
    assert_eq!(events[0]["type"], "webhook.test");
    assert_eq!(events[0]["data"]["webhook"], expected_hook);
    if let Some(status) = status {
        let reason = if status == 200 { "OK" } else { "Unavailable" };
        let header = format!(
            "HTTP/1.1 {status} {reason}\r\nContent-Length: 42\r\nConnection: close\r\n\r\nx"
        );
        stream.write_all(header.as_bytes()).await.unwrap();
    }
    stream.shutdown().await.unwrap();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cor112_final_response_head_is_the_test_result() {
    let mut cluster = Cluster::new(98).await;
    cluster.tweak = Some(fast);
    for _ in 0..3 {
        cluster.add_node(NodeOpts::default()).await;
    }
    cluster.init(0).await;
    for i in 1..3 {
        cluster.join(i).await;
    }
    cluster.wait_voters(3).await;
    let leader = cluster.leader().await;
    let admin = cluster.admin_of(leader);
    for (name, status) in [
        ("truncated-success", Some(200)),
        ("truncated-failure", Some(503)),
        ("no-response-head", None),
    ] {
        let receiver = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://{}/{name}", receiver.local_addr().unwrap());
        put(&admin, name, &url, true).await;
        let before = watermark(&admin).await;
        let receiver = tokio::spawn(reply_then_close(receiver, status, name.to_string()));
        let reply = admin
            .post(&format!("/v1/webhooks/{name}:test"), Value::Null)
            .await
            .unwrap();
        tokio::time::timeout(LONG, receiver).await.unwrap().unwrap();
        assert_eq!(
            reply["status"],
            json!(status),
            "COR-112 lost final status after response-body failure for {name}"
        );
        assert_eq!(reply["ok"], status == Some(200));
        assert_eq!(watermark(&admin).await, before);
        let rows = records(&admin, name).await;
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0]["attempt"], 1);
        assert_eq!(rows[0]["status"], json!(status));
        if status.is_none() {
            assert!(reply["error"].as_str().is_some_and(|e| !e.is_empty()));
            assert_eq!(rows[0]["error"], reply["error"]);
        } else {
            assert!(rows[0]["error"].is_null());
        }
    }
    cluster.shutdown_all().await;
}

async fn receive(
    State(receipts): State<Receipts>,
    Path(name): Path<String>,
    headers: HeaderMap,
    Json(events): Json<Vec<Value>>,
) -> StatusCode {
    assert_eq!(events.len(), 1);
    let event = &events[0];
    let seq = event["seq"].as_u64().unwrap();
    assert_eq!(headers["x-nca-event-id"].to_str().unwrap(), seq.to_string());
    if seq == 0 {
        assert_eq!(event["type"], "webhook.test");
        assert_eq!(event["data"]["webhook"], name);
    }
    let failed = seq == 0 && name.ends_with("-bad");
    receipts.lock().unwrap().entry(name).or_default().push(seq);
    if failed {
        StatusCode::SERVICE_UNAVAILABLE
    } else {
        StatusCode::OK
    }
}

fn fast(cfg: &mut NodeConfig) {
    // The receivers are on loopback (DECISIONS 29).
    cfg.allow_loopback_webhooks = true;
    cfg.webhook_backoff_min = Duration::from_millis(50);
    cfg.webhook_backoff_max = Duration::from_millis(150);
    cfg.webhook_timeout = Duration::from_secs(5);
}

async fn put(admin: &Admin, name: &str, url: &str, created: bool) {
    let body =
        json!({"name": name, "url": url, "events": [event_type::POD_READY], "scope": "cluster"});
    if created {
        admin.post("/v1/webhooks", body).await.unwrap();
    } else {
        admin
            .put(&format!("/v1/webhooks/{name}"), body)
            .await
            .unwrap();
    }
}

async fn records(admin: &Admin, name: &str) -> Vec<Value> {
    admin
        .get(&format!("/v1/webhooks/{name}/deliveries"))
        .await
        .unwrap()["items"]
        .as_array()
        .unwrap()
        .iter()
        .filter(|row| row["event"] == 0)
        .cloned()
        .collect()
}

fn check_record(row: &Value, status: Option<u16>) {
    assert_eq!(row["scope"], "cluster");
    assert_eq!(row["attempt"], 1);
    assert_eq!(row["status"], json!(status));
    if status.is_some() {
        assert!(row["error"].is_null());
    } else {
        assert!(
            row["error"]
                .as_str()
                .is_some_and(|error| error.contains("refused"))
        );
    }
}

async fn watermark(admin: &Admin) -> u64 {
    admin
        .events(0, &[])
        .await
        .unwrap()
        .last()
        .map_or(0, |event| event.seq)
}

async fn scenario(seed: u8, base_url: String, refused_url: String, receipts: Receipts) {
    let mut cluster = Cluster::new(100 + seed).await;
    cluster.tweak = Some(fast);
    for _ in 0..3 {
        cluster.add_node(NodeOpts::default()).await;
    }
    cluster.init(0).await;
    for i in 1..3 {
        cluster.join(i).await;
    }
    cluster.wait_voters(3).await;
    let leader = cluster.leader().await;
    let admin = cluster.admin_of(leader);
    let voter = cluster.nodes[leader].cluster();
    let raft = voter.raft.as_ref().unwrap();
    let state = voter.group_state().unwrap();
    let good = format!("case-{seed}-good");
    let bad = format!("case-{seed}-bad");
    let good_url = format!("{base_url}/{good}");
    let bad_url = format!("{base_url}/{bad}");
    put(&admin, &good, &good_url, true).await;
    put(&admin, &bad, &bad_url, true).await;
    let append_ready = || async {
        match raft
            .propose(
                events::event(event_type::POD_READY, json!({"fixture": seed})),
                None,
            )
            .await
            .unwrap()
            .unwrap()
        {
            Outcome::Event { seq } => seq,
            other => panic!("unexpected event answer: {other:?}"),
        }
    };
    let initial = append_ready().await;
    let committed_cursor = || -> BTreeMap<String, u64> {
        let all = state.webhook_cursors().unwrap();
        BTreeMap::from([(good.clone(), all[&good]), (bad.clone(), all[&bad])])
    };
    wait_for(
        LONG,
        "both webhooks resolved their initial event",
        || async {
            let cursors = committed_cursor();
            cursors[&good] == initial && cursors[&bad] == initial
        },
    )
    .await;
    let cursor = committed_cursor();
    let latest = watermark(&admin).await;

    let good_path = format!("/v1/webhooks/{good}:test");
    let answer = admin.post(&good_path, Value::Null).await.unwrap();
    assert_eq!(answer, json!({"status":200,"ok":true}));
    assert_eq!(
        watermark(&admin).await,
        latest,
        "test send changed event log watermark"
    );
    assert_eq!(committed_cursor(), cursor);
    let good_rows = records(&admin, &good).await;
    assert_eq!(good_rows.len(), 1, "test send missing its history row");
    check_record(&good_rows[0], Some(200));

    let answer = admin
        .post(&format!("/v1/webhooks/{bad}:test"), Value::Null)
        .await
        .unwrap();
    assert_eq!(answer, json!({"status":503,"ok":false}));
    assert_eq!(
        watermark(&admin).await,
        latest,
        "test send changed event log watermark"
    );
    assert_eq!(committed_cursor(), cursor);
    let failure = records(&admin, &bad).await;
    assert_eq!(failure.len(), 1);
    check_record(&failure[0], Some(503));
    let since_failure = tokio::time::Instant::now();

    put(&admin, &good, &refused_url, false).await;
    let before_refused = watermark(&admin).await;
    let cursor_before_refused = committed_cursor();
    let answer = admin.post(&good_path, Value::Null).await.unwrap();
    assert!(answer["status"].is_null());
    assert_eq!(answer["ok"], false);
    assert!(
        answer["error"]
            .as_str()
            .is_some_and(|error| error.contains("refused"))
    );
    assert_eq!(
        watermark(&admin).await,
        before_refused,
        "test send changed event log watermark"
    );
    assert_eq!(committed_cursor(), cursor_before_refused);
    let attempts = records(&admin, &good).await;
    assert_eq!(attempts.len(), 2);
    check_record(&attempts[0], None);
    check_record(&attempts[1], Some(200));

    put(&admin, &good, &good_url, false).await;
    let next = append_ready().await;
    wait_for(
        LONG,
        "the next committed event reaches both receivers",
        || async {
            let data = receipts.lock().unwrap();
            data.get(&good).is_some_and(|events| events.contains(&next))
                && data.get(&bad).is_some_and(|events| events.contains(&next))
        },
    )
    .await;
    tokio::time::sleep_until(since_failure + Duration::from_secs(30)).await;
    {
        let data = receipts.lock().unwrap();
        assert_eq!(data[&good], [initial, 0, next]);
        assert_eq!(
            data[&bad],
            [initial, 0, next],
            "test send retried after HTTP 503"
        );
    }
    assert_eq!(records(&admin, &bad).await.len(), 1);
    println!(
        "COR-112 seed={seed} statuses=200,503,refused unchanged_watermarks=true next_event={next} synthetic_retries=0"
    );
    cluster.shutdown_all().await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 6)]
#[ignore = "20-seed hosted acceptance with a real 30-second quiet window per seed"]
async fn cor112_one_test_delivery() {
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let url = format!("http://{}", listener.local_addr().unwrap());
    // Reserve a TCP port without listening. Holding the socket keeps other workers
    // from taking the port, and connecting to it produces a real connection refusal.
    let closed = tokio::net::TcpSocket::new_v4().unwrap();
    closed.bind("127.0.0.1:0".parse().unwrap()).unwrap();
    let refused = format!("http://{}", closed.local_addr().unwrap());
    let receipts: Receipts = Default::default();
    let server = Router::new()
        .route("/{name}", post(receive))
        .with_state(receipts.clone());
    let serving = tokio::spawn(async move { axum::serve(listener, server).await.unwrap() });
    let seeds = match std::env::var("NCA_COR112_NEGATIVE") {
        Ok(_) => 1,
        Err(_) => 20,
    };
    stream::iter(0..seeds)
        .map(|seed| scenario(seed, url.clone(), refused.clone(), receipts.clone()))
        .buffer_unordered(4)
        .collect::<Vec<_>>()
        .await;
    serving.abort();
}
