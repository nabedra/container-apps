//! Unix socket commands and cluster backup and restore authority routes.

use super::Req;
use crate::api::http::{ApiResult, ok};
use crate::error::Error;
use serde_json::json;

/// `GET /v3/local/status`: answered from this daemon's memory only.
/// (DECISIONS 36) A daemon whose machine left its cluster answers `initialised: false` plus
/// `left` (the old cluster and machine ids, when) and a `message` with the way back.
pub async fn status(r: Req) -> ApiResult {
    let body = match &r.ctx.cluster {
        None => {
            let mut body = json!({
                "initialised": false,
                "version": crate::VERSION,
                "api_version": crate::contract::API_VERSION,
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
            // FT-036: answered from this daemon's memory only, with or
            // without a quorum. The leader is this machine's own Raft's now, else the last
            // one it knew of: recorded here on every call, or named by the views it polled
            // (a worker has no Raft); `view_age_ms` says how old that knowledge is.
            use crate::machine::view::KnownLeader;
            if let Some(l) = &leader {
                c.view.note_leader(
                    &r.ctx.local,
                    KnownLeader {
                        id: Some(l.id),
                        addr: json!(l.addr),
                    },
                );
            }
            let known = c.view.last_leader();
            let known_id = known.as_ref().and_then(|k| {
                k.id.or_else(|| {
                    let addr: std::net::SocketAddr = k.addr.as_str()?.parse().ok()?;
                    leader_at(c, addr)
                })
            });
            json!({
                "initialised": true,
                "version": crate::VERSION,
                "api_version": crate::contract::API_VERSION,
                "machine": c.identity.machine,
                "cluster_id": c.identity.cluster,
                "cluster_name": cluster_name(c),
                "voter": c.group_state().is_some(),
                "role": role,
                "leader": leader.as_ref().map(|l| l.id).or(known_id),
                "leader_addr": leader
                    .as_ref()
                    .map(|l| json!(l.addr))
                    .or_else(|| known.map(|k| k.addr)),
                "view_cursor": c.view.current().map(|v| v.cursor),
                "view_age_ms": c.view.age_ms(),
            })
        }
    };
    ok(&body)
}

/// The machine advertising `addr`, for a last known leader recorded without its id: a Raft
/// member's address or this machine's own. (A peer route carries a host IP only, which
/// several machines may share, so it names no leader.)
fn leader_at(
    c: &crate::NodeCluster,
    addr: std::net::SocketAddr,
) -> Option<crate::types::MachineId> {
    if let Some(raft) = &c.raft {
        let m = raft.membership();
        if let Some(id) = m
            .voters
            .iter()
            .chain(m.learners.iter())
            .find(|id| raft.node_addr(**id) == Some(addr))
        {
            return Some(*id);
        }
    }
    let view = c.view.current()?;
    (view.record.info.advertise == addr).then_some(view.record.id)
}

/// The name of the cluster this daemon is enrolled in, when known: from the machine's view
/// (cached in `local.db`), else from the replicated settings a voter holds.
fn cluster_name(c: &crate::NodeCluster) -> Option<String> {
    c.view
        .current()
        .map(|v| v.settings.name.clone())
        .or_else(|| Some(c.group_state()?.settings().ok()??.name))
}

/// EDGE-003: the cluster this daemon is enrolled in, by name when known, always by id.
pub(crate) fn enrolled_cluster(c: &crate::NodeCluster) -> String {
    cluster_label(cluster_name(c).as_deref(), c.identity.cluster)
}

/// EDGE-003: a cluster as the refusals below name it.
pub(crate) fn cluster_label(name: Option<&str>, id: uuid::Uuid) -> String {
    match name {
        Some(n) => format!("cluster {n:?} (id {id})"),
        None => format!("cluster {id}"),
    }
}

/// EDGE-003, EDGE-030: the refusal of `nca setup` with options (also `--restore`) on a machine
/// enrolled in `cluster` (a [`cluster_label`]), from this daemon or, with the daemon
/// stopped, from the CLI.
pub(crate) fn init_refused(cluster: &str) -> Error {
    Error::conflict(format!(
        "this machine already belongs to {cluster}; nca setup does not start another cluster here"
    ))
}

/// EDGE-003, EDGE-030: the refusal of `nca join` on a machine enrolled in `cluster`.
pub(crate) fn join_refused(cluster: &str) -> Error {
    Error::conflict(format!("this machine is already enrolled in {cluster}"))
}

/// `POST /v3/local/init`.
pub async fn init(r: Req) -> ApiResult {
    if let Some(c) = &r.ctx.cluster {
        return Err(init_refused(&enrolled_cluster(c)).into());
    }
    let enrol = r
        .ctx
        .enrol
        .as_ref()
        .ok_or_else(|| Error::unavailable("enrolment is not available on this daemon"))?;
    let opts: crate::cluster::InitOptions = crate::api::http::parse_body(&r.body)?;
    let action = if opts.restore.is_some() {
        "cluster.restored"
    } else {
        "cluster.initialised"
    };
    let result = enrol.init(opts).await?;
    r.audit(action, &format!("cluster/{}", result.cluster_id));
    ok(&result)
}

/// `POST /v3/local/join`.
pub async fn join(r: Req) -> ApiResult {
    if let Some(c) = &r.ctx.cluster {
        return Err(join_refused(&enrolled_cluster(c)).into());
    }
    let enrol = r
        .ctx
        .enrol
        .as_ref()
        .ok_or_else(|| Error::unavailable("enrolment is not available on this daemon"))?;
    #[derive(serde::Deserialize)]
    struct LocalJoin {
        #[serde(flatten)]
        opts: crate::cluster::JoinOptions,
        ingress_ready: Option<std::net::SocketAddr>,
        expected_role: Option<crate::contract::wire::MachineRole>,
    }
    let request: LocalJoin = crate::api::http::parse_body(&r.body)?;
    let id = enrol
        .join_local(request.opts, request.ingress_ready, request.expected_role)
        .await?;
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

/// `POST /v3/local/leave` (`nca machine leave`): this machine asks to leave the cluster, the
/// graceful `leave` action on its own ID. The machine moves to `Leaving`; its pods are
/// moved off, a voter gives up its Raft seat (a leader hands leadership over first, the
/// leader's voter task), and the machine is removed once it holds nothing and no seat
/// (`machine.left`); its daemon then removes what it ran for the cluster, forgets its
/// identity and answers only its Unix socket (DECISIONS 36, `cluster::forget_left_cluster`).
/// A voter proposes through its own Raft instance; the leader that takes a voter's leave
/// refuses it when the voters left that answer it would not be a quorum. Every other machine
/// (a worker, whose Raft instance is idle, or a standby controller) forwards the command to
/// the voters it knows (the peer `propose` route, mutual TLS with its machine certificate),
/// trying each until the leader takes it; a worker identity may forward this one command
/// only. A machine holding a local persistent volume is refused as its drain is, with the one
/// message of `state::drain` that names each app and volume (decision 46): checked from
/// committed state by a voter for its own leave, and by the voter that takes a forwarded leave
/// (`api::peer::propose`), where the leave of a worker or a standby is decided. Body `{}`;
/// answer `{"machine_id", "state": "leaving"}`, and `{"machine_id", "state": "left"}` again on
/// a machine that has already left.
///
/// IDM-003: a repeat on a machine whose leave is under way starts nothing (no proposal, no
/// audit line) and asks nothing of the cluster, as this machine may already be out of the
/// voter set: it answers `{"machine_id", "state": "leaving", "already_leaving": true}` from
/// this machine's own knowledge ([`leave_under_way`]), and the CLI waits for that leave as
/// the first call does. Leaves of this machine are taken one at a time, so a repeat that
/// arrives while the first is being decided waits for its outcome: accepted, the repeat
/// answers as above; refused, the repeat is decided again as the first was. A voter that answers
/// `gone` says the leave has ended and this daemon has yet to learn it: the same answer.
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
    let _one_at_a_time = cluster.leave.lock().await;
    let already_leaving = json!({
        "machine_id": me.to_string(),
        "state": "leaving",
        "already_leaving": true,
    });
    if leave_under_way(cluster, me).await? {
        return ok(&already_leaving);
    }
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
    // A voter checks the committed state that check reads (the volume rows and the local
    // volume homes) after a read barrier. Any other machine forwards its leave and the voter
    // that takes it decides: a worker holds no such state (its view lists no local volume
    // home), and a standby's copy may still be catching up with the log after its join, so
    // its own barrier could refuse the leave of a cluster that has a leader and a quorum.
    if let (Some(raft), Some(state)) = (voter, cluster.group_state()) {
        raft.read_barrier().await?;
        let reader = state.clone();
        let vacate = crate::state::drain::Vacate::Leave;
        let refusal = crate::probe::blocking(move || reader.local_volume_refusal(me, vacate))
            .await
            .map_err(Error::internal)??;
        if let Some(refusal) = refusal {
            return Err(refusal.into());
        }
    }
    match voter {
        Some(raft) => {
            leave_keeps_quorum(raft, me)?;
            raft.propose(command, None).await??;
            // A voter decides its own leave. The leave of any other machine is decided, and
            // written, by the voter that takes it (`api::peer::propose`).
            r.audit("machine.left", &format!("machine/{me}"));
        }
        None => match forward_to_voters(&r, cluster, command).await {
            Err(e) if e.code == crate::ErrorCode::Gone => return ok(&already_leaving),
            forwarded => forwarded?,
        },
    }
    ok(&json!({"machine_id": me.to_string(), "state": "leaving"}))
}

/// Whether the leave of this machine `me` is under way, from what this machine holds itself
/// (no leader, no read barrier): its record is `Leaving` in its copy of the replicated state
/// (a controller; the copy keeps what it applied after the machine left the Raft group) or
/// in its last view (any machine). The state is committed in both, and a machine never
/// moves out of `Leaving` (`state::machines::set_state`), so either answer is final.
async fn leave_under_way(
    cluster: &crate::NodeCluster,
    me: crate::types::MachineId,
) -> crate::Result<bool> {
    let in_view = cluster.view.current().map(|v| v.record.state);
    let copy = cluster
        .state
        .clone()
        .filter(|_| cluster.identity.control_plane());
    let in_state = match copy {
        Some(reader) => crate::probe::blocking(move || reader.machine(me))
            .await
            .map_err(Error::internal)??
            .map(|m| m.state),
        None => None,
    };
    Ok(is_leaving(in_state) || is_leaving(in_view))
}

fn is_leaving(state: Option<crate::types::OperationalState>) -> bool {
    state == Some(crate::types::OperationalState::Leaving)
}

/// Refuses the leave of the only voter `me` unless a standby controller can take its seat.
/// Whether the voters left keep a quorum is decided by the leader when it takes the leave,
/// from its Raft replication acknowledgements (`RaftHandle::voter_leave_keeps_quorum`): this
/// node's gossip may not have noticed a voter that just stopped.
fn leave_keeps_quorum(
    raft: &crate::raft::RaftHandle,
    me: crate::types::MachineId,
) -> crate::Result<()> {
    let membership = raft.membership();
    if membership.voters.iter().all(|v| *v == me) && membership.learners.is_empty() {
        return Err(Error::conflict(format!(
            "machine {me} is the cluster's only voter and no standby controller can take its \
             seat: leaving would leave the cluster without a voter. Join another controller \
             first (nca machine invite --role controller)"
        )));
    }
    Ok(())
}

/// How long a leave that every voter refuses is tried again, and how often.
const LEAVE_REFUSED_FOR: std::time::Duration = std::time::Duration::from_secs(5);
const LEAVE_RETRY: std::time::Duration = std::time::Duration::from_millis(100);

/// A member without Raft hands `command` to the voters it knows (`POST /peer/v1/propose`),
/// one at a time: a voter that is not the leader answers `unavailable` and the next is tried.
/// A voter that has not fetched the roster with a machine that just joined refuses it
/// (`forbidden`), so a refusal is final only after [`LEAVE_REFUSED_FOR`].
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
    let give_up = tokio::time::Instant::now() + LEAVE_REFUSED_FOR;
    loop {
        let mut last = Error::unavailable("no voter answered");
        let mut refused = None;
        for addr in voters.iter().copied() {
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
            let answer =
                match crate::api::http::send_from(bind, addr, Some(tls), req, timeout).await {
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
                Err(e) if e.code == crate::ErrorCode::Forbidden => refused = Some(e),
                Err(e) => return Err(e),
            }
        }
        match refused {
            None => return Err(last),
            Some(e) if tokio::time::Instant::now() >= give_up => return Err(e),
            Some(_) => tokio::time::sleep(LEAVE_RETRY).await,
        }
    }
}

#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields)]
struct BackupBody {
    path: std::path::PathBuf,
}

/// `POST /v3/local/backup` (`nca cluster backup` on the machine): the backup file (the state database and a trailer with its format and SHA-256, mode 0600).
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
    r.audit(
        "backup.taken",
        &format!("cluster/{}", cluster.identity.cluster),
    );
    ok(&json!({"path": b.path}))
}

/// `GET /v3/backup` (`nca cluster backup` through a context): `cluster::backup` into a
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
    r.audit(
        "backup.taken",
        &format!("cluster/{}", cluster.identity.cluster),
    );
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

/// `GET /v3/restore-authority` (`nca cluster restore-authority`): the export of the
/// current signed restore authority. Admin only (router gate); a voter.
pub async fn restore_authority(r: Req) -> ApiResult {
    let (cluster, _) = super::voter(&r.ctx)?;
    let authority = crate::cluster::export_restore_authority(cluster).await?;
    r.audit(
        "restore-authority.issued",
        &format!("cluster/{}", cluster.identity.cluster),
    );
    ok(&authority)
}
