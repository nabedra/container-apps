//! Owner: P0 (leave, backup, restore-authority: P11). `/v2/local/...` (Unix socket only,
//! v2.md §11.13), and the cluster backup and restore-authority routes. Status, init and join
//! are the 1.0.0 behaviour through `ApiContext::enrol`; leave, backup and the restore
//! authority are the 1.0.0 actions moved under `/v2`.

use super::Req;
use crate::api::http::{ApiResult, ok};
use crate::error::Error;
use serde_json::json;

/// `GET /v2/local/status`: answered from this daemon's memory only.
/// (DECISIONS 36) A daemon whose machine left its cluster answers `initialised: false` plus
/// `left` (the old cluster and machine ids, when) and a `message` with the way back.
pub async fn status(r: Req) -> ApiResult {
    let body = match &r.ctx.cluster {
        None => {
            let mut body = json!({
                "initialised": false,
                "version": crate::VERSION,
                "api_version": crate::v2::API_VERSION,
            });
            if let Some(left) = crate::cluster::left_record(&r.ctx.local)? {
                body["left"] = json!({
                    "cluster_id": left.cluster_id,
                    "machine": left.machine,
                    "left_at": left.at,
                });
                body["message"] = json!(left_message(&left));
            }
            body
        }
        Some(c) => {
            let leader = c.raft.as_ref().and_then(|raft| raft.leader());
            let role = match &c.raft {
                Some(raft) => {
                    let m = raft.membership();
                    if m.voters.contains(&raft.me()) {
                        "voter"
                    } else if m.learners.contains(&raft.me()) {
                        "standby"
                    } else {
                        "member"
                    }
                }
                None => "member",
            };
            json!({
                "initialised": true,
                "version": crate::VERSION,
                "api_version": crate::v2::API_VERSION,
                "machine": c.identity.machine,
                "cluster_id": c.identity.cluster,
                "voter": c.group_state().is_some(),
                "role": role,
                "leader": leader.as_ref().map(|l| l.id),
                "view_cursor": c.view.current().map(|v| v.cursor),
                "view_age_ms": c.view.age_ms(),
            })
        }
    };
    ok(&body)
}

/// `POST /v2/local/init`.
pub async fn init(r: Req) -> ApiResult {
    if let Some(c) = &r.ctx.cluster {
        return Err(Error::conflict(format!(
            "this machine already belongs to cluster {}; nca init does not start another cluster here",
            c.identity.cluster
        ))
        .into());
    }
    let enrol = r
        .ctx
        .enrol
        .as_ref()
        .ok_or_else(|| Error::unavailable("enrolment is not available on this daemon"))?;
    let opts: crate::cluster::InitOptions = crate::api::http::parse_body(&r.body)?;
    ok(&enrol.init(opts).await?)
}

/// `POST /v2/local/join`.
pub async fn join(r: Req) -> ApiResult {
    if let Some(c) = &r.ctx.cluster {
        return Err(Error::conflict(format!(
            "this machine is already enrolled in cluster {}",
            c.identity.cluster
        ))
        .into());
    }
    let enrol = r
        .ctx
        .enrol
        .as_ref()
        .ok_or_else(|| Error::unavailable("enrolment is not available on this daemon"))?;
    let opts: crate::cluster::JoinOptions = crate::api::http::parse_body(&r.body)?;
    let id = enrol.join(opts).await?;
    ok(&json!({"machine": id}))
}

/// What `nca status` says on a machine that left (DECISIONS 36).
pub(crate) fn left_message(left: &crate::cluster::LeftRecord) -> String {
    format!(
        "machine {} left cluster {}: its containers and cluster network are removed and this \
         daemon no longer acts for the cluster. To join a cluster again, run nca join --peer \
         ADDRESS --token-stdin with a token from nca machine invite; to remove nca from this \
         host, run nca uninstall --purge",
        left.machine, left.cluster_id
    )
}

/// The refusal of a leave of a machine whose local persistent volume cannot move, when the
/// caller knows only that one is stored there (a voter's check of a forwarded leave). The
/// machine's own check names each app and volume first ([`leave`], decision 46).
pub(crate) fn local_volume_refusal(id: crate::types::MachineId) -> Error {
    Error::conflict(format!(
        "machine {id} cannot leave the cluster: it stores a local persistent volume, whose \
         data cannot move to another machine. Remove that volume or its app first"
    ))
}

/// The local persistent volumes stored on machine `me` as its own view lists them (the
/// `volume_v2` rows placed on it: the rows `state::drain::local_volumes_on` reads), as
/// (app, volume).
fn local_volumes_in_view(
    view: &crate::types::View,
    me: crate::types::MachineId,
) -> std::collections::BTreeSet<(String, String)> {
    view.volumes_v2
        .iter()
        .filter(|v| {
            v.machine == Some(me)
                && v.backing == "local"
                && v.kind == "persistent"
                && v.state != "deleting"
        })
        .map(|v| (v.app.clone(), v.name.clone()))
        .collect()
}

/// `POST /v2/local/leave` (`nca machine leave`): this machine asks to leave the cluster, the
/// 1.0.0 graceful `leave` action on its own ID. The machine moves to `Leaving`; its pods are
/// moved off, a voter gives up its Raft seat (a leader hands leadership over first, the
/// leader's voter task), and the machine is removed once it holds nothing and no seat
/// (`machine.left`); its daemon then removes what it ran for the cluster, forgets its
/// identity and answers only its Unix socket (DECISIONS 36, `cluster::forget_left_cluster`).
/// A voter proposes through its own Raft instance, after checking that the voters left keep a
/// quorum. Every other machine (a worker, whose Raft instance is idle, or a standby
/// controller) forwards the command to the voters it knows (the peer `propose` route, mutual
/// TLS with its machine certificate), trying each until the leader takes it; a worker
/// identity may forward this one command only. A machine holding a local persistent volume
/// is refused as its drain is. Body `{}`; answer `{"machine_id", "state": "leaving"}`, and
/// `{"machine_id", "state": "left"}` again on a machine that has already left.
pub async fn leave(r: Req) -> ApiResult {
    if !r.body.iter().all(u8::is_ascii_whitespace) {
        let _: serde_json::Map<String, serde_json::Value> = r.json()?;
    }
    let Some(cluster) = r.ctx.cluster.as_ref() else {
        // A second leave of a machine that left: the same outcome, nothing to do.
        if let Some(left) = crate::cluster::left_record(&r.ctx.local)? {
            return ok(&json!({
                "machine_id": left.machine.to_string(),
                "state": "left",
                "cluster_id": left.cluster_id,
            }));
        }
        return Err(Error::unavailable("this daemon is not initialised: nothing to leave").into());
    };
    let me = cluster.identity.machine;
    let command = crate::types::Command::SetMachineState {
        id: me,
        state: Some(crate::types::OperationalState::Leaving),
        reachable: None,
        joined: None,
        labels: None,
    };
    let voter = cluster
        .raft
        .as_ref()
        .filter(|raft| raft.membership().voters.contains(&me));
    // Decision 46, EDGE-302: a machine that stores a local persistent volume cannot leave, as
    // it cannot be drained; the refusal names each app and volume (`state::drain`'s check).
    let vacate = crate::state::drain::Vacate::Leave;
    match voter {
        Some(raft) => {
            if let Some(state) = cluster.group_state() {
                let reader = state.clone();
                let refusal =
                    crate::probe::blocking(move || reader.local_volume_refusal(me, vacate))
                        .await
                        .map_err(Error::internal)??;
                if let Some(refusal) = refusal {
                    return Err(refusal.into());
                }
            }
            leave_keeps_quorum(cluster, raft, me)?;
            raft.propose(command, None).await??;
        }
        None => {
            // A member without replicated state checks the same rows in its own view (they
            // are its view's `volumes_v2` rows); the voter that takes the leave checks again.
            if let Some(view) = cluster.view.current() {
                let volumes = local_volumes_in_view(&view, me);
                if let Some(refusal) = crate::state::drain::local_volume_refusal(
                    me,
                    vacate,
                    volumes.iter().map(|(a, v)| (a.as_str(), v.as_str())),
                ) {
                    return Err(refusal.into());
                }
            }
            forward_to_voters(&r, cluster, command).await?
        }
    }
    ok(&json!({"machine_id": me.to_string(), "state": "leaving"}))
}

/// Refuses the leave of voter `me` when the cluster would lose its quorum: the voters left
/// that are joined, active, committed reachable and not suspected by SWIM must be a majority
/// of the voters left. The only voter may leave only when a standby controller can take its
/// seat.
fn leave_keeps_quorum(
    cluster: &crate::NodeCluster,
    raft: &crate::raft::RaftHandle,
    me: crate::types::MachineId,
) -> crate::Result<()> {
    use crate::types::OperationalState;
    let membership = raft.membership();
    let rest: Vec<_> = membership
        .voters
        .iter()
        .copied()
        .filter(|v| *v != me)
        .collect();
    if rest.is_empty() {
        if membership.learners.is_empty() {
            return Err(Error::conflict(format!(
                "machine {me} is the cluster's only voter and no standby controller can take its \
                 seat: leaving would leave the cluster without a voter. Join another controller \
                 first (nca machine invite --role controller)"
            )));
        }
        return Ok(());
    }
    let Some(state) = cluster.group_state() else {
        return Err(Error::unavailable(
            "this voter has no replicated state yet; try the leave again in a moment",
        ));
    };
    let mut alive = 0;
    for v in &rest {
        let up = state
            .machine(*v)?
            .is_some_and(|m| m.joined && m.reachable && m.state == OperationalState::Active)
            && !matches!(
                cluster.swim.liveness(*v),
                Some(
                    crate::swim::Liveness::Suspect
                        | crate::swim::Liveness::Dead
                        | crate::swim::Liveness::Left
                )
            );
        alive += usize::from(up);
    }
    if alive * 2 <= rest.len() {
        return Err(Error::conflict(format!(
            "machine {me} cannot leave: only {alive} of the other {} voters are active and \
             reachable, so the cluster would lose its quorum. Bring the other controllers back \
             first",
            rest.len()
        )));
    }
    Ok(())
}

/// A member without Raft hands `command` to the voters it knows (`POST /peer/v1/propose`),
/// one at a time: a voter that is not the leader answers `unavailable` and the next is tried.
async fn forward_to_voters(
    r: &Req,
    cluster: &crate::NodeCluster,
    command: crate::types::Command,
) -> crate::Result<()> {
    let voters = crate::api::relay::voter_addrs(&r.ctx);
    if voters.is_empty() {
        return Err(Error::unavailable(
            "this machine knows no voter to send its leave to; try again once it has synced",
        ));
    }
    let body = serde_json::to_vec(&crate::api::ForwardRequest {
        command,
        idempotency: None,
    })?;
    let bind = crate::api::client::listen_bind(r.ctx.cfg.listen);
    let timeout = r.ctx.cfg.propose_timeout + std::time::Duration::from_secs(5);
    let mut last = Error::unavailable("no voter answered");
    for addr in voters {
        let tls = crate::api::http::peer_tls(cluster, addr)?;
        let req = axum::http::Request::builder()
            .method(axum::http::Method::POST)
            .uri("/peer/v1/propose")
            .header(axum::http::header::HOST, addr.to_string())
            .header(axum::http::header::CONTENT_TYPE, "application/json")
            .body(http_body_util::Full::new(axum::body::Bytes::from(
                body.clone(),
            )))
            .map_err(|e| Error::internal(format!("request: {e}")))?;
        let answer = match crate::api::http::send_from(bind, addr, Some(tls), req, timeout).await {
            Ok(resp) => crate::api::http::collect(resp, timeout).await,
            Err(e) => Err(e),
        };
        let (status, bytes) = match answer {
            Ok(a) => a,
            Err(e) => {
                last = e;
                continue;
            }
        };
        match crate::api::http::decode_peer::<crate::raft::ForwardAnswer>(status, &bytes) {
            Ok(a) => return a.response.map(|_| ()),
            Err(e) if e.code == crate::ErrorCode::Unavailable => last = e,
            Err(e) => return Err(e),
        }
    }
    Err(last)
}

#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields)]
struct BackupBody {
    path: std::path::PathBuf,
}

/// `POST /v2/local/backup` (`nca cluster backup` on the machine): the backup file of v2.md
/// §11.14 (the state database and a trailer with its format and SHA-256, mode 0600).
/// Body `{"path"}`, an absolute path the daemon writes; runs on a voter.
pub async fn backup(r: Req) -> ApiResult {
    let b: BackupBody = crate::api::http::parse_body(&r.body)?;
    if !b.path.is_absolute() {
        return Err(Error::invalid("path: the backup path must be absolute").into());
    }
    let cluster = r
        .ctx
        .cluster
        .as_ref()
        .ok_or_else(|| Error::unavailable("this daemon is not initialised"))?;
    if cluster.group_state().is_none() {
        return Err(Error::unavailable(
            "this machine is not a voter: run the backup on a voter, or through a context",
        )
        .into());
    }
    crate::cluster::backup(cluster, &b.path).await?;
    ok(&json!({"path": b.path}))
}

/// `GET /v2/backup` (`nca cluster backup` through a context): `cluster::backup` into a
/// private temporary file, streamed back as `application/octet-stream`. The file is unlinked
/// as soon as it is open. Admin only (router gate); a voter (the router relays otherwise).
pub async fn backup_download(r: Req) -> ApiResult {
    use axum::body::{Body, Bytes};
    use axum::http::{HeaderValue, Response, header};
    let (cluster, _) = super::voter(&r.ctx)?;
    let path = r
        .ctx
        .cfg
        .data_dir
        .join(format!("backup-{}.tmp", uuid::Uuid::new_v4().simple()));
    let file = match crate::cluster::backup(cluster, &path).await {
        Ok(()) => tokio::fs::File::open(&path).await,
        Err(e) => {
            let _ = tokio::fs::remove_file(&path).await;
            return Err(e.into());
        }
    };
    let _ = tokio::fs::remove_file(&path).await;
    let file = file.map_err(|e| Error::internal(format!("backup file: {e}")))?;
    let stream = futures_util::stream::unfold(file, |mut f| async move {
        use tokio::io::AsyncReadExt;
        let mut buf = vec![0u8; 64 * 1024];
        match f.read(&mut buf).await {
            Ok(0) => None,
            Ok(n) => {
                buf.truncate(n);
                Some((Ok::<_, std::io::Error>(Bytes::from(buf)), f))
            }
            Err(e) => Some((Err(e), f)),
        }
    });
    let mut resp = Response::new(Body::from_stream(stream));
    resp.headers_mut().insert(
        header::CONTENT_TYPE,
        HeaderValue::from_static("application/octet-stream"),
    );
    Ok(resp)
}

/// `GET /v2/restore-authority` (`nca cluster restore-authority`): the 1.0.0 export of the
/// current signed restore authority. Admin only (router gate); a voter.
pub async fn restore_authority(r: Req) -> ApiResult {
    let (cluster, _) = super::voter(&r.ctx)?;
    ok(&crate::cluster::export_restore_authority(cluster).await?)
}
