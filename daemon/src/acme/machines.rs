//! What the leader asks the ingress machines: whether they can answer the authority yet, and
//! which of their ports another program holds.

use super::explain::Taken;
use crate::leader::LeaderContext;
use crate::types::*;
use bytes::Bytes;
use std::net::IpAddr;
use std::time::Duration;
use tokio::time::Instant;

const ASK: Duration = Duration::from_secs(3);
const AGAIN: Duration = Duration::from_millis(200);

/// The body of `POST /peer/v1/automatic-certificates/answers`: whether the ingress of this machine
/// answers a check of `domain`, on port 443 with `token`.
#[derive(serde::Serialize, serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub struct AnswersRequest {
    pub domain: String,
    pub token: Option<String>,
}

#[derive(serde::Serialize, serde::Deserialize)]
pub struct Answers {
    pub answers: bool,
}

/// The reachable ingress machines on which our ingress serves.
fn serving(ctx: &LeaderContext) -> Vec<MachineRecord> {
    let moved = ctx.state.ingress_machines().unwrap_or_default();
    ctx.state
        .ingress_records()
        .unwrap_or_default()
        .into_iter()
        .filter(|m| m.reachable)
        .filter(|m| {
            moved
                .iter()
                .any(|row| row.machine == m.id && row.state == IngressState::Ours)
        })
        .collect()
}

pub fn addresses(ctx: &LeaderContext) -> Vec<(MachineId, Vec<IpAddr>)> {
    ctx.state
        .ingress_records()
        .unwrap_or_default()
        .into_iter()
        .map(|m| (m.id, m.info.addresses))
        .collect()
}

/// Waits until every ingress machine that can be asked says that it answers for `domain`, or for
/// `patience`: the authority visits whichever the domain's records name.
pub async fn ready(ctx: &LeaderContext, domain: &str, token: Option<&str>, patience: Duration) {
    let Ok(body) = serde_json::to_vec(&AnswersRequest {
        domain: domain.to_string(),
        token: token.map(str::to_string),
    }) else {
        return;
    };
    let body = Bytes::from(body);
    let end = Instant::now() + patience;
    let mut waiting = serving(ctx);
    while !waiting.is_empty() {
        let asked = waiting.iter().map(|machine| {
            ask::<Answers>(
                ctx,
                machine,
                crate::api::peer::AUTOMATIC_ANSWERS_PATH,
                body.clone(),
            )
        });
        let answers = futures_util::future::join_all(asked).await;
        let mut answers = answers.into_iter();
        waiting.retain(|_| !answers.next().flatten().is_some_and(|a| a.answers));
        if waiting.is_empty() {
            return;
        }
        if Instant::now() >= end {
            tracing::warn!(%domain, machines = waiting.len(), "ingress machines don't answer checks of a domain yet; the authority is asked all the same");
            return;
        }
        tokio::time::sleep(AGAIN).await;
        // One that went away meanwhile isn't waited for.
        let now = serving(ctx);
        waiting.retain(|m| now.iter().any(|n| n.id == m.id));
    }
}

/// The ports 80 and 443 that other programs hold on ingress machines.
pub async fn taken(ctx: &LeaderContext) -> Vec<Taken> {
    let machines = serving(ctx);
    let asked = machines.iter().map(|machine| async {
        let ports: Option<Vec<u16>> = ask(
            ctx,
            machine,
            crate::api::peer::TAKEN_PORTS_PATH,
            Bytes::from_static(b"{}"),
        )
        .await;
        ports
            .unwrap_or_default()
            .into_iter()
            .map(|port| Taken {
                machine: machine.id,
                port,
            })
            .collect::<Vec<_>>()
    });
    let mut taken: Vec<Taken> = futures_util::future::join_all(asked)
        .await
        .into_iter()
        .flatten()
        .collect();
    taken.sort_by_key(|t| (t.machine, t.port));
    taken
}

async fn ask<T: serde::de::DeserializeOwned>(
    ctx: &LeaderContext,
    machine: &MachineRecord,
    path: &str,
    body: Bytes,
) -> Option<T> {
    let pool = ctx.raft.peer_pool();
    let headers = [("content-type", "application/json")];
    let call = pool.exchange(
        machine.info.advertise,
        hyper::Method::POST,
        path,
        &headers,
        body,
    );
    match tokio::time::timeout(ASK, call).await {
        Ok(Ok((status, _, body))) if status.is_success() => serde_json::from_slice(&body).ok(),
        _ => None,
    }
}
