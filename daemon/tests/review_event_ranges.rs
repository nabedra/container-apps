//! COR-106 and EDGE-009 through the public admin API on three real Raft voters.

mod support;

use nabedra_container_apps::{
    ErrorCode,
    types::{Command, Entry, MAX_BATCH, Outcome, WebhookCommand, now_ms},
};
use serde_json::{Value, json};
use support::*;

fn append(kind: &str, ordinal: usize) -> Command {
    Command::AppendEvent {
        event_type: kind.into(),
        data: json!({"ordinal": ordinal}),
    }
}

fn event_id(outcome: Outcome) -> u64 {
    match outcome {
        Outcome::Event { seq } => seq,
        other => panic!("missing committed event id: {other:?}"),
    }
}

fn sequence(page: &Value) -> Vec<u64> {
    page["items"]
        .as_array()
        .unwrap()
        .iter()
        .map(|event| event["data"]["ordinal"].as_u64().unwrap())
        .collect()
}

async fn trim(raft: &nabedra_container_apps::raft::RaftHandle, cutoff: i64) {
    raft.propose(
        Command::WebhookProtocol {
            action: WebhookCommand::Trim { cutoff },
        },
        None,
    )
    .await
    .unwrap()
    .unwrap();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn event_ranges_continue_only_as_far_as_they_read() {
    let mut cluster = Cluster::new(45).await;
    for _ in 0..3 {
        cluster.add_node(NodeOpts::default()).await;
    }
    cluster.init(0).await;
    for index in 1..3 {
        cluster.join(index).await;
    }
    cluster.wait_voters(3).await;
    let leader = cluster.leader().await;
    let raft = cluster.nodes[leader].cluster().raft.as_ref().unwrap();
    let prefix = "review.dense";
    let mut ids = Vec::new();
    let clock = now_ms() + 120_000;
    for (time, range) in [
        (clock, 0..100),
        (clock + 1, 100..300),
        (clock + 2, 300..500),
    ] {
        let dense: Vec<Command> = range.map(|n| append(prefix, n)).collect();
        for chunk in dense.chunks(MAX_BATCH) {
            let response = raft
                .propose_as_leader(
                    raft.leader().unwrap().term,
                    Entry {
                        at: time,
                        idempotency: None,
                        command: Command::Batch {
                            commands: chunk.to_vec(),
                        },
                    },
                )
                .await
                .unwrap()
                .unwrap();
            let Outcome::Batch { results } = response else {
                panic!("expected committed event batch");
            };
            ids.extend(results.into_iter().map(|result| event_id(result.unwrap())));
        }
    }
    let legacy = raft
        .propose(Command::TrimEvents { before: ids[100] }, None)
        .await;
    assert!(
        matches!(legacy, Ok(Err(ref error)) | Err(ref error) if error.code == ErrorCode::Conflict),
        "legacy trim unexpectedly accepted: {legacy:?}"
    );
    trim(raft, clock + 1).await;
    for index in 0..3 {
        cluster.nodes[index]
            .cluster()
            .raft
            .as_ref()
            .unwrap()
            .read_barrier()
            .await
            .unwrap();
    }

    let base = format!("/v1/events?types={prefix}&limit=50");
    let first_page = cluster
        .admin_of(0)
        .get(&format!("{base}&cursor={}", ids[199]))
        .await
        .unwrap();
    assert_eq!(sequence(&first_page), (200..250).collect::<Vec<_>>());
    let token = first_page["next_page_token"].as_str().unwrap();
    let continuation = format!("{base}&page_token={token}");
    let second_page = cluster.admin_of(1).get(&continuation).await.unwrap();
    assert_eq!(sequence(&second_page), (250..300).collect::<Vec<_>>());
    for (index, cursor) in [0, ids[400], ids[50]].into_iter().enumerate() {
        let response = cluster
            .admin_of(index)
            .get(&format!("{continuation}&cursor={cursor}"))
            .await
            .unwrap();
        assert_eq!(response, second_page, "EDGE-009 cursor overrode page token");
    }
    let stale = cluster
        .admin_of(2)
        .get(&format!("{base}&cursor={}", ids[50]))
        .await;
    assert_eq!(code(&stale), Some(ErrorCode::NotFound));

    let mut found = sequence(&first_page);
    let mut page = first_page;
    for index in 1..6 {
        let token = page["next_page_token"].as_str().expect("next dense page");
        page = cluster
            .admin_of(index % 3)
            .get(&format!("{base}&page_token={token}"))
            .await
            .unwrap();
        found.extend(sequence(&page));
    }
    assert_eq!(found, (200..500).collect::<Vec<_>>());
    assert!(
        page["next_page_token"].is_null(),
        "COR-106 full terminal page advertised another page"
    );
    trim(raft, clock + 2).await;
    let trimmed = cluster.admin_of(leader).get(&continuation).await;
    assert_eq!(code(&trimmed), Some(ErrorCode::NotFound));

    let noise = vec![append("review.noise", 0); MAX_BATCH];
    for _ in 0..126 {
        raft.propose(
            Command::Batch {
                commands: noise.clone(),
            },
            None,
        )
        .await
        .unwrap()
        .unwrap();
    }
    for n in 0..3 {
        raft.propose(append("review.match", n), None)
            .await
            .unwrap()
            .unwrap();
    }
    let writer = cluster.admin_of(leader);
    let sparse = "/v1/events?types=review.match&limit=1";
    let mut page = writer
        .get(&format!("{sparse}&cursor={}", ids[499]))
        .await
        .unwrap();
    assert!(sequence(&page).is_empty());
    assert!(
        page["next_page_token"].is_string(),
        "COR-106 sparse page lost continuation"
    );
    for expected in 0..3 {
        let token = page["next_page_token"].as_str().expect("next sparse page");
        page = writer
            .get(&format!("{sparse}&page_token={token}"))
            .await
            .unwrap();
        assert_eq!(sequence(&page), vec![expected]);
    }
    assert!(page["next_page_token"].is_null());
    let future = writer
        .get(&format!("{sparse}&cursor={}", u64::MAX))
        .await
        .unwrap();
    assert!(sequence(&future).is_empty());
    assert!(future["next_page_token"].is_null());
    eprintln!(
        "COR-106 and EDGE-009 dense walk, scanned frontier, trimmed cursor and page-end checks passed"
    );
    cluster.shutdown_all().await;
}
