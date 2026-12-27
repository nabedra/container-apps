//! Owner: P6 (P9: cluster_metrics, metrics). Machines, resources and drains.
//! `invite` is P1's; `cluster_metrics` and `metrics` are P9's stubs.

use super::{Req, voter};
use crate::api::http::{self, ApiResult};
use crate::api::pagination::Pagination;
#[allow(unused_imports)]
use crate::cluster::activation::AutomaticMachines;
use crate::contract::wire;
use crate::error::Error;
use crate::state::drain::{
    COMPLETED, DrainEpisode, REASON_CANCELLED, REASON_TIMEOUT, REASON_UNSAFE, RUNNING,
};
use crate::state::machines::MachineResources;
use crate::types::{
    Command, IdempotencyKey, Labels, MachineId, MachineRecord, Millis, OperationalState, Outcome,
    now_ms,
};
use axum::http::StatusCode;

// ───────────────────────────── helpers ─────────────────────────────

/// The `{id}` of `/v3/machines/{id}[...]`: the item of an item route, else the path segment
/// after `machines` (sub-routes such as `/pods` name no item).
fn machine_id(r: &Req) -> crate::Result<MachineId> {
    let raw = match r.target.id.as_deref() {
        Some(id) => id,
        None => {
            let mut segments = r.path.split('/');
            segments
                .by_ref()
                .find(|s| *s == "machines")
                .and_then(|_| segments.next())
                .ok_or_else(|| Error::invalid("this route names no machine"))?
        }
    };
    raw.parse()
        .map_err(|_| Error::not_found(format!("machine {raw:?} not found")))
}

fn not_found(id: MachineId) -> Error {
    Error::not_found(format!("machine {id} not found"))
}

/// `Idempotency-Key` over method, path with its sorted query, and body.
fn key(r: &Req) -> crate::Result<Option<IdempotencyKey>> {
    let mut q: Vec<(&String, &String)> = r.query.iter().collect();
    q.sort();
    let path = if q.is_empty() {
        r.path.clone()
    } else {
        let q: Vec<String> = q.iter().map(|(k, v)| format!("{k}={v}")).collect();
        format!("{}?{}", r.path, q.join("&"))
    };
    http::idempotency_key(&r.headers, &r.caller.token_id(), &r.method, &path, &r.body)
}

/// Proposes one command; a rejection (or the replayed rejection of an earlier attempt with
/// the same key) is its error.
async fn propose(
    cluster: &crate::NodeCluster,
    command: Command,
    key: Option<IdempotencyKey>,
) -> crate::Result<Outcome> {
    let raft = cluster
        .raft
        .as_ref()
        .ok_or_else(|| Error::unavailable("this machine is not a voter"))?;
    let outcome = raft.propose(command, key).await??;
    if let Outcome::Replayed { response } = &outcome
        && let Some(e) = response.get("Err")
    {
        return Err(serde_json::from_value(e.clone())
            .unwrap_or_else(|_| Error::conflict("replayed request failed")));
    }
    Ok(outcome)
}

/// Runs a blocking state read off the async threads.
async fn blocking<T: Send + 'static>(
    f: impl FnOnce() -> crate::Result<T> + Send + 'static,
) -> crate::Result<T> {
    crate::probe::blocking(f).await.map_err(Error::internal)?
}

fn cores(milli: i128) -> f64 {
    milli as f64 / 1000.0
}

fn bytes(b: i128) -> i64 {
    i64::try_from(b).unwrap_or(if b < 0 { i64::MIN } else { i64::MAX })
}

fn quantity(q: &crate::types::Quantity) -> wire::Quantity {
    wire::Quantity {
        cpu: cores(i128::from(q.cpu_milli)),
        memory: bytes(i128::from(q.memory_bytes)),
        disk: bytes(i128::from(q.disk_bytes)),
    }
}

fn resources_dto(r: &MachineResources) -> wire::ClusterResources {
    let (cpu, memory, disk) = r.available();
    wire::ClusterResources {
        capacity: quantity(&r.capacity),
        allocatable: quantity(&r.allocatable),
        allocated: quantity(&r.allocated),
        responder_reserved: quantity(&r.responder_reserved),
        responder_allocated: quantity(&r.responder_allocated),
        available: wire::Quantity {
            cpu: cores(cpu),
            memory: bytes(memory),
            disk: bytes(disk),
        },
    }
}

/// `Machine.status`: joining, left (leave or removal in progress), unreachable,
/// draining (cordoned machines too: neither takes pods), suspect, active.
///
/// `unreachable` is the committed reachability flag only (the one `machine.lost` reports and
/// the one [`remove`], the reconciler and the scheduler act on), so a machine shown
/// `unreachable` is always removable without `force`. SWIM's view is a hint: a machine SWIM
/// suspects or already declared dead, but whose loss is not committed yet, is `suspect`.
///
/// A leaving machine is `left` whether or not it had finished joining: leaving is the newer
/// fact (a machine of a restored backup is leaving and not joined until the restored leader
/// removes it; [`list`] does not show those at all).
fn status_of(cluster: &crate::NodeCluster, m: &MachineRecord) -> wire::MachineStatus {
    match m.state {
        OperationalState::Leaving => return wire::MachineStatus::Left,
        _ if !m.joined => return wire::MachineStatus::Joining,
        _ if !m.reachable => return wire::MachineStatus::Unreachable,
        OperationalState::Draining | OperationalState::Cordoned => {
            return wire::MachineStatus::Draining;
        }
        OperationalState::Active => {}
    }
    match cluster.swim.liveness(m.id) {
        Some(crate::swim::Liveness::Suspect | crate::swim::Liveness::Dead) => {
            wire::MachineStatus::Suspect
        }
        _ => wire::MachineStatus::Active,
    }
}

fn machine_dto(
    r: &Req,
    cluster: &crate::NodeCluster,
    m: &MachineRecord,
    controller: bool,
    automatic: bool,
    res: &MachineResources,
    idle_since: Option<Millis>,
) -> wire::Machine {
    let raft_role = cluster.raft.as_ref().and_then(|raft| {
        let members = raft.committed_membership();
        if members.voters.contains(&m.id) {
            Some(match raft.leader() {
                Some(l) if l.id == m.id => wire::RaftRole::Leader,
                _ => wire::RaftRole::Follower,
            })
        } else if members.learners.contains(&m.id) {
            Some(wire::RaftRole::Learner)
        } else {
            None
        }
    });
    let facts = &m.info.facts;
    let me = cluster.raft.as_ref().map(|raft| raft.me());
    // What this controller itself knows, so every controller answers it, not only the leader:
    // its own SWIM view (which every controller runs), and the peer calls it received. Only
    // read here; the leader's reachability timers are its own.
    let last_seen = if me == Some(m.id) {
        Some(now_ms())
    } else {
        cluster.swim.last_seen(m.id).max(r.ctx.contact.last(m.id))
    };
    wire::Machine {
        id: m.id.to_string(),
        // the advertise `host:port` (an IPv6 host in brackets).
        address: m.info.advertise.to_string(),
        constraint: if automatic {
            "auto"
        } else if controller {
            "controller"
        } else {
            "worker"
        }
        .into(),
        voter: matches!(
            raft_role,
            Some(wire::RaftRole::Leader | wire::RaftRole::Follower)
        ),
        role: if controller {
            wire::MachineRole::Controller
        } else {
            wire::MachineRole::Worker
        },
        raft_role,
        ingress: m.info.ingress,
        ingress_note: cluster
            .state
            .as_ref()
            .filter(|_| crate::proxy::is_ingress(m))
            .and_then(|state| state.ingress_problem(m.id).ok().flatten()),
        zone: facts.zone.clone(),
        cloud: facts.cloud.clone(),
        instance_id: facts.instance_id.clone(),
        instance_type: facts.instance_type.clone(),
        labels: m.info.labels.clone(),
        architecture: crate::scheduler::model::machine_architecture(&m.info),
        daemon_version: m.info.daemon_version.clone(),
        status: status_of(cluster, m),
        // P6b: the open idle episode's start (`state::shortage`), `None` outside one.
        idle_since,
        last_seen,
        resources: resources_dto(res),
    }
}

/// labels: keys 1-63 chars `[a-z0-9]([a-z0-9._-]*[a-z0-9])?`; values 0-255 chars
/// without control characters.
fn check_label(key: &str, value: Option<&str>) -> crate::Result<()> {
    let b = key.as_bytes();
    let inner = |c: &u8| c.is_ascii_lowercase() || c.is_ascii_digit();
    let ok_key = (1..=63).contains(&b.len())
        && b.first().is_some_and(inner)
        && b.last().is_some_and(inner)
        && b.iter()
            .all(|c| inner(c) || matches!(c, b'.' | b'_' | b'-'));
    if !ok_key {
        return Err(Error::invalid(format!(
            "labels: bad key {key:?} (1-63 chars of a-z, 0-9, '.', '_', '-', starting and ending \
             with a letter or digit)"
        )));
    }
    if let Some(v) = value
        && (v.chars().count() > 255 || v.chars().any(char::is_control))
    {
        return Err(Error::invalid(format!(
            "labels.{key}: a value is at most 255 characters without control characters"
        )));
    }
    Ok(())
}

/// `label=<key>=<value>` filters (repeatable, all must match).
fn label_filter(r: &Req) -> crate::Result<Vec<(String, String)>> {
    let mut out = Vec::new();
    for part in r.query_all("label") {
        let (k, v) = part
            .split_once('=')
            .ok_or_else(|| Error::invalid(format!("label filter {part:?} is not key=value")))?;
        check_label(k, Some(v))?;
        out.push((k.to_string(), v.to_string()));
    }
    out.sort();
    out.dedup();
    Ok(out)
}

fn status_filter(r: &Req) -> crate::Result<Option<wire::MachineStatus>> {
    r.query
        .get("state")
        .map(|s| {
            serde_json::from_value(serde_json::Value::String(s.clone())).map_err(|_| {
                Error::invalid(format!(
                    "state must be one of joining, active, suspect, unreachable, draining, \
                     left; got {s:?}"
                ))
            })
        })
        .transpose()
}

/// The drain answer for a machine's episode.
fn drain_dto(id: MachineId, e: Option<&DrainEpisode>) -> wire::DrainStatus {
    let Some(e) = e else {
        return wire::DrainStatus {
            machine_id: id.to_string(),
            state: wire::DrainState::None,
            deadline: None,
            message: None,
            reason: None,
        };
    };
    let state = match e.state.as_str() {
        RUNNING => wire::DrainState::Running,
        COMPLETED => wire::DrainState::Completed,
        _ => wire::DrainState::Failed,
    };
    wire::DrainStatus {
        machine_id: id.to_string(),
        state,
        deadline: e.deadline,
        message: e.message.clone(),
        reason: match e.reason.as_deref() {
            Some(REASON_TIMEOUT) => Some(wire::DrainReason::Timeout),
            Some(REASON_UNSAFE) => Some(wire::DrainReason::Unsafe),
            Some(REASON_CANCELLED) => Some(wire::DrainReason::Cancelled),
            _ => None,
        },
    }
}

/// An `infrastructure` key may drain and remove workers only.
fn infrastructure_worker_only(r: &Req, id: MachineId, controller: bool) -> crate::Result<()> {
    if r.scope == wire::Scope::Infrastructure && controller {
        return Err(Error::forbidden(format!(
            "machine {id} is a controller; an infrastructure key acts on workers only"
        )));
    }
    Ok(())
}

/// Refuses taking voter `id` out (drain, leave, removal) when the voters left reachable and
/// active would not be a majority of the voters left: the cluster would lose its quorum.
/// The last voter may go only when a successor can be promoted.
fn quorum_guard(
    cluster: &crate::NodeCluster,
    machines: &[(MachineRecord, bool, MachineResources)],
    id: MachineId,
    action: &str,
) -> crate::Result<()> {
    let Some(raft) = cluster.raft.as_ref() else {
        return Ok(());
    };
    let voters = raft.committed_membership().voters;
    if !voters.contains(&id) {
        return Ok(());
    }
    let record = |v: &MachineId| machines.iter().find(|(m, ..)| m.id == *v).map(|(m, ..)| m);
    let rest: Vec<&MachineId> = voters.iter().filter(|v| **v != id).collect();
    if rest.is_empty() {
        for (m, controller, _) in machines {
            if m.id != id
                && *controller
                && m.joined
                && m.reachable
                && m.state == OperationalState::Active
                && !raft.voter_excluded(m.id)?
            {
                return Ok(());
            }
        }
        return Err(Error::conflict(format!(
            "cannot {action} machine {id}: it is the only voter and no controller can take over"
        )));
    }
    let alive = rest
        .iter()
        .filter(|v| {
            record(v).is_some_and(|m| m.reachable && m.state == OperationalState::Active)
                && !matches!(
                    cluster.swim.liveness(***v),
                    Some(crate::swim::Liveness::Dead | crate::swim::Liveness::Left)
                )
        })
        .count();
    if alive * 2 <= rest.len() {
        return Err(Error::conflict(format!(
            "cannot {action} machine {id}: {alive} of the other {} voters are active and \
             reachable, so the cluster would lose its quorum",
            rest.len()
        )));
    }
    Ok(())
}

// ───────────────────────────── routes ─────────────────────────────

/// `GET /v3/cluster/resources`: the four quantities summed over the machines that run
/// workloads (joined, not leaving; controllers included).
pub async fn cluster_resources(r: Req) -> ApiResult {
    let (_, state) = voter(&r.ctx)?;
    super::deploy::read_barrier(&r).await?;
    let state = state.clone();
    let machines = blocking(move || state.machines_with_resources()).await?;
    let (mut cap, mut alloc, mut used) = (
        crate::types::Quantity::default(),
        crate::types::Quantity::default(),
        crate::types::Quantity::default(),
    );
    let mut avail = (0i128, 0i128, 0i128);
    let mut reserved = crate::types::Quantity::default();
    let mut responders = crate::types::Quantity::default();
    let add = |a: &mut crate::types::Quantity, b: &crate::types::Quantity| {
        a.cpu_milli = a.cpu_milli.saturating_add(b.cpu_milli);
        a.memory_bytes = a.memory_bytes.saturating_add(b.memory_bytes);
        a.disk_bytes = a.disk_bytes.saturating_add(b.disk_bytes);
    };
    for (m, _, res) in &machines {
        if !m.joined || m.state == OperationalState::Leaving {
            continue;
        }
        add(&mut cap, &res.capacity);
        add(&mut alloc, &res.allocatable);
        add(&mut used, &res.allocated);
        add(&mut reserved, &res.responder_reserved);
        add(&mut responders, &res.responder_allocated);
        let (c, mem, d) = res.available();
        avail = (avail.0 + c, avail.1 + mem, avail.2 + d);
    }
    http::ok(&wire::ClusterResources {
        capacity: quantity(&cap),
        allocatable: quantity(&alloc),
        allocated: quantity(&used),
        responder_reserved: quantity(&reserved),
        responder_allocated: quantity(&responders),
        available: wire::Quantity {
            cpu: cores(avail.0),
            memory: bytes(avail.1),
            disk: bytes(avail.2),
        },
    })
}

/// `GET /v3/cluster/metrics` (P9: `scaling::api`).
pub async fn cluster_metrics(r: Req) -> ApiResult {
    // Decision 64: the running pods as committed (the samples themselves are memory).
    super::deploy::read_barrier(&r).await?;
    crate::scaling::api::cluster_metrics(r).await
}

/// `GET /v3/machines`: filters `label=<key>=<value>` (all must match) and `status`.
///
/// A machine record whose ID is already tombstoned (`removed_machine`) is not listed: that is a
/// machine of the cluster a restore came from (DECISIONS 27 and 40), fenced by
/// the restore and kept only until the restored leader removes it. An ordinary removal deletes
/// the record in the entry that writes the tombstone, so no member of this cluster is hidden.
pub async fn list(r: Req) -> ApiResult {
    let (cluster, state) = voter(&r.ctx)?;
    super::deploy::read_barrier(&r).await?;
    let labels = label_filter(&r)?;
    let status = status_filter(&r)?;
    let raft = cluster
        .raft
        .as_ref()
        .ok_or_else(|| Error::unavailable("this machine is not a voter"))?;
    let paging = Pagination::new(
        cluster.identity.keys.vault_key()?,
        "cluster",
        cluster.identity.cluster,
        raft.pagination_epoch(),
        ("machines", &labels, status),
        http::page_request(&r.ctx.cfg, &r.query)?,
    )?;
    let limit = paging.request.limit.unwrap_or(100).max(1) as usize;
    let after: Option<MachineId> = paging
        .request
        .page_token
        .as_deref()
        .map(|t| {
            t.parse()
                .map_err(|_| Error::invalid("invalid page_token for this list"))
        })
        .transpose()?;
    let reader = state.clone();
    let (mut machines, idle, automatic) = blocking(move || {
        let mut machines = Vec::new();
        for row in reader.machines_with_resources()? {
            if !reader.machine_removed(row.0.id)? {
                machines.push(row);
            }
        }
        Ok::<_, Error>((
            machines,
            reader.idle_episodes()?,
            reader.automatic_machines()?,
        ))
    })
    .await?;
    machines.sort_by_key(|(m, ..)| m.id);
    let mut items = Vec::new();
    let mut next = None;
    for (m, controller, res) in &machines {
        if after.is_some_and(|a| m.id <= a) {
            continue;
        }
        if !labels
            .iter()
            .all(|(k, v)| m.info.labels.get(k).is_some_and(|x| x == v))
        {
            continue;
        }
        let idle_since = idle.get(&m.id).map(|e| e.since);
        let dto = machine_dto(
            &r,
            cluster,
            m,
            *controller,
            automatic.contains(&m.id),
            res,
            idle_since,
        );
        if status.is_some_and(|s| s != dto.status) {
            continue;
        }
        if items.len() == limit {
            next = items.last().map(|d: &wire::Machine| d.id.clone());
            break;
        }
        items.push(dto);
    }
    let next_page_token = paging.next_token(next)?;
    http::ok(&wire::Page {
        items,
        next_page_token,
    })
}

/// `POST /v3/machines:invite` (owner of this function: P1). `201` Token (inactive, `value` +
/// `bootstrap`), confirmed by the SDK through `POST /v3/tokens/{id}:confirm`.
pub async fn invite(r: Req) -> ApiResult {
    let req: crate::contract::wire::InviteRequest = r.json()?;
    super::tokens::invite(&r, req).await
}

/// `GET /v3/machines/{id}`.
pub async fn get(r: Req) -> ApiResult {
    let (cluster, state) = voter(&r.ctx)?;
    super::deploy::read_barrier(&r).await?;
    let id = machine_id(&r)?;
    let (m, controller, res, idle_since) = machine_with_idle(state, id).await?;
    http::ok(&machine_dto(
        &r,
        cluster,
        &m,
        controller,
        state.automatic_machines()?.contains(&id),
        &res,
        idle_since,
    ))
}

/// One machine, its resources and `idle_since`, from one read.
async fn machine_with_idle(
    state: &crate::state::StateReader,
    id: MachineId,
) -> crate::Result<(MachineRecord, bool, MachineResources, Option<Millis>)> {
    let reader = state.clone();
    let (found, idle_since) =
        blocking(move || Ok::<_, Error>((reader.machine_resources(id)?, reader.idle_since(id)?)))
            .await?;
    let (m, controller, res) = found.ok_or_else(|| not_found(id))?;
    Ok((m, controller, res, idle_since))
}

/// `POST /v3/machines/{id}:label|drain`.
pub async fn action(r: Req) -> ApiResult {
    match r.verb() {
        Some("label") => label(r).await,
        Some("drain") => drain(r).await,
        other => Err(Error::not_found(format!("no machine action {other:?}")).into()),
    }
}

/// `:label`: `null` deletes a label. Labels never affect scheduling.
async fn label(r: Req) -> ApiResult {
    let (cluster, state) = voter(&r.ctx)?;
    super::deploy::read_barrier(&r).await?;
    let id = machine_id(&r)?;
    let body: wire::LabelRequest = r.json()?;
    for (k, v) in &body.labels {
        check_label(k, v.as_deref())?;
    }
    // A repeat answers the first answer, kept with its key, also once the machine is gone.
    let key = key(&r)?;
    if let Some(saved) = super::deploy::receipt_of(&r, key.as_ref())? {
        let outcome =
            serde_json::from_value::<crate::types::Response>(saved).map_err(Error::internal)??;
        return labelled(outcome);
    }
    // The answer is the machine as this controller sees it now; apply puts in the labels as
    // this write commits them and keeps it as the answer of the key.
    let (m, controller, res, idle_since) = machine_with_idle(state, id).await?;
    let answer = serde_json::to_value(machine_dto(
        &r,
        cluster,
        &m,
        controller,
        state.automatic_machines()?.contains(&id),
        &res,
        idle_since,
    ))
    .map_err(Error::internal)?;
    // COR-013: the change only (set these keys, remove those), merged into the labels the
    // state machine holds when it applies it, so two concurrent label calls on different keys
    // both take effect (a whole set read here would undo the other call's keys).
    let labels: Labels = body
        .labels
        .into_iter()
        .map(|(k, v)| {
            let v = v.unwrap_or_else(|| crate::state::machines::LABEL_REMOVED.to_string());
            (k, v)
        })
        .collect();
    let command = Command::LabelMachine { id, labels, answer };
    labelled(propose(cluster, command, key).await?)
}

/// Return exactly the machine recorded at commit, including on retries.
fn labelled(outcome: Outcome) -> ApiResult {
    let Outcome::Replayed { response } = outcome else {
        return Err(Error::internal("missing label response").into());
    };
    http::ok(&serde_json::from_value::<wire::Machine>(response).map_err(Error::internal)?)
}

/// `:drain`: starts (or joins) the drain episode and answers `202` with it. The SDK polls
/// `GET .../drain` until `completed` or `failed`.
async fn drain(r: Req) -> ApiResult {
    let (cluster, state) = voter(&r.ctx)?;
    super::deploy::read_barrier(&r).await?;
    let id = machine_id(&r)?;
    let body: wire::DrainRequest = if r.body.iter().all(u8::is_ascii_whitespace) {
        wire::DrainRequest::default()
    } else {
        r.json()?
    };
    let reader = state.clone();
    let (machines, episode, snap) = blocking(move || {
        Ok((
            reader.machines_with_resources()?,
            reader.drain_episode(id)?,
            reader.snapshot()?,
        ))
    })
    .await?;
    let Some((m, controller, _)) = machines.iter().find(|(m, ..)| m.id == id) else {
        return Err(not_found(id).into());
    };
    infrastructure_worker_only(&r, id, *controller)?;
    if r.scope == wire::Scope::Infrastructure {
        if snap.zones.enabled() && crate::proxy::is_ingress(m) {
            return Err(
                Error::forbidden("only an admin may drain a baseline ingress worker").into(),
            );
        }
        // MachineScale floor: an admin drain is still allowed.
        let reader = state.clone();
        blocking(move || reader.read(|c| crate::state::shortage::check_floor_drain(c, id))).await?;
    }
    if m.state == OperationalState::Leaving {
        return Err(Error::conflict(format!("machine {id} is leaving")).into());
    }
    // Idempotent while running; a drained machine (still draining) stays drained.
    if let Some(e) = &episode
        && (e.state == RUNNING || (e.state == COMPLETED && m.state == OperationalState::Draining))
    {
        return Ok(http::json_response(
            StatusCode::ACCEPTED,
            &drain_dto(id, Some(e)),
        ));
    }
    // Decision 46: the refusal names each app and volume that keeps the machine.
    let reader = state.clone();
    if let Some(refusal) =
        blocking(move || reader.local_volume_refusal(id, crate::state::drain::Vacate::Drain))
            .await?
    {
        return Err(refusal.into());
    }
    quorum_guard(cluster, &machines, id, "drain")?;
    let unsafe_why =
        crate::scheduler::placement_work(move || crate::state::drain::evacuation_unsafe(&snap, id))
            .await?;
    if let Some(why) = unsafe_why {
        return Err(Error::conflict(format!("evacuation is unsafe: {why}")).into());
    }
    let deadline = body
        .timeout
        .map(|t| now_ms().saturating_add(i64::try_from(t).unwrap_or(i64::MAX)));
    propose(
        cluster,
        super::tokens::guard_infrastructure(
            &r,
            Command::StartDrain {
                machine: id,
                deadline,
            },
        ),
        key(&r)?,
    )
    .await?;
    let reader = state.clone();
    let episode = blocking(move || reader.drain_episode(id)).await?;
    Ok(http::json_response(
        StatusCode::ACCEPTED,
        &drain_dto(id, episode.as_ref()),
    ))
}

/// `DELETE /v3/machines/{id}`: without `force`, a machine holding no allocation, or an
/// unreachable one; voters leave through a membership change (admin only) and never below
/// quorum. Missing: `{"removed": false}`.
pub async fn remove(r: Req) -> ApiResult {
    let (cluster, state) = voter(&r.ctx)?;
    super::deploy::read_barrier(&r).await?;
    let id = machine_id(&r)?;
    let force = match r.query.get("force").map(String::as_str) {
        None | Some("false") | Some("0") => false,
        Some("" | "true" | "1") => true,
        Some(other) => {
            return Err(
                Error::invalid(format!("force must be true or false, not {other:?}")).into(),
            );
        }
    };
    // A repeat answers what the first request did (the machine it removed is gone by then).
    let key = key(&r)?;
    if let Some(saved) = super::deploy::receipt_of(&r, key.as_ref())? {
        serde_json::from_value::<crate::types::Response>(saved).map_err(Error::internal)??;
        return http::ok(&serde_json::json!({"removed": true}));
    }
    let reader = state.clone();
    let (machines, allocations) = blocking(move || {
        Ok((
            reader.machines_with_resources()?,
            reader.allocations_of_machine(id)?,
        ))
    })
    .await?;
    let Some((m, controller, _)) = machines.iter().find(|(m, ..)| m.id == id) else {
        // The first request may have removed it since the look above.
        let removed = super::deploy::receipt_of(&r, key.as_ref())?
            .is_some_and(|saved| saved.get("Ok").is_some());
        return http::ok(&serde_json::json!({"removed": removed}));
    };
    infrastructure_worker_only(&r, id, *controller)?;
    if r.scope == wire::Scope::Infrastructure
        && state.snapshot()?.zones.enabled()
        && (crate::proxy::is_ingress(m) || force && !allocations.is_empty())
    {
        return Err(Error::forbidden("only an admin may remove baseline ingress or force removal of a worker holding allocations").into());
    }
    let group = cluster.raft.as_ref().is_some_and(|raft| {
        let members = raft.membership();
        members.voters.contains(&id) || members.learners.contains(&id)
    });
    if group && r.scope != wire::Scope::Admin {
        return Err(Error::forbidden(format!(
            "machine {id} is a voter; only an admin key may remove it"
        ))
        .into());
    }
    quorum_guard(cluster, &machines, id, "remove")?;
    let set_state = |state| Command::SetMachineState {
        id,
        state: Some(state),
        reachable: None,
        joined: None,
        labels: None,
    };
    let command = if force {
        // Fences the machine: its rows go without confirmation (never bypassing quorum:
        // this is a committed command like any other).
        Command::RemoveMachine { id, force: true }
    } else if group {
        // A membership change first (the voter task), then removal once out and empty.
        set_state(OperationalState::Leaving)
    } else if allocations.is_empty() {
        Command::RemoveMachine { id, force: false }
    } else if !m.reachable {
        // Unreachable: leaving; the reconciler moves its pods and removes it once empty.
        set_state(OperationalState::Leaving)
    } else {
        return Err(Error::conflict(format!(
            "machine {id} still runs {} pod(s); drain it first, or remove it with force=true \
             once it is stopped",
            allocations.len()
        ))
        .into());
    };
    let outcome = propose(
        cluster,
        super::tokens::guard_infrastructure(&r, command),
        key,
    )
    .await?;
    if !matches!(outcome, Outcome::Replayed { .. }) {
        r.audit("machine.removed", &format!("machine/{id}"));
    }
    http::ok(&serde_json::json!({"removed": true}))
}

/// `GET /v3/machines/{id}/metrics` (P9: `scaling::api`).
pub async fn metrics(r: Req) -> ApiResult {
    // Decision 64: the machine and its pods as committed (the samples themselves are memory).
    super::deploy::read_barrier(&r).await?;
    crate::scaling::api::machine_metrics(r).await
}

/// `GET /v3/machines/{id}/pods` (P3: the one `Pod` DTO, `apps_read::pod_dto`).
pub async fn pods(r: Req) -> ApiResult {
    let (_, state) = voter(&r.ctx)?;
    super::deploy::read_barrier(&r).await?;
    let id = machine_id(&r)?;
    let reader = state.clone();
    let (m, pods) =
        blocking(move || Ok((reader.machine(id)?, reader.pods_of_machine(id)?))).await?;
    if m.is_none() {
        return Err(not_found(id).into());
    }
    let stopped = super::apps_read::stopped_apps_of(&r, &pods).await?;
    // Decision 43: a pod of a machine committed unreachable reads `unknown`; decision 87: one
    // whose slot's local persistent volume lives there reads `pending`. The same rule as
    // `apps.pods`, read the same way.
    let unreachable = super::apps_read::machine_reach(&r, &pods).await?;
    let items: Vec<wire::Pod> = pods
        .iter()
        .map(|p| {
            super::apps_read::pod_dto(
                p,
                super::apps_read::usage_of(&r, &p.alloc).as_ref(),
                stopped.contains(&p.alloc.instance.app),
                super::apps_read::Reach::of(&unreachable, &p.alloc),
            )
        })
        .collect();
    http::ok(&super::apps_read::page_by(&r, items, |p| p.id.clone())?)
}

/// `GET /v3/machines/{id}/drain`.
pub async fn drain_status(r: Req) -> ApiResult {
    let (_, state) = voter(&r.ctx)?;
    super::deploy::read_barrier(&r).await?;
    let id = machine_id(&r)?;
    let reader = state.clone();
    let (m, episode, workers) = blocking(move || {
        Ok((
            reader.machine(id)?,
            reader.drain_episode(id)?,
            reader.current_worker_count()?,
        ))
    })
    .await?;
    let m = m.ok_or_else(|| not_found(id))?;
    let mut dto = serde_json::to_value(drain_dto(id, episode.as_ref())).map_err(Error::internal)?;
    let remaining = if episode.as_ref().is_some_and(|e| e.state == RUNNING) {
        termination_remaining(&r, &m).await
    } else {
        Some(0)
    };
    dto["worker_count"] = serde_json::json!(workers);
    dto["termination_remaining_ms"] = serde_json::json!(remaining);
    http::ok(&dto)
}

/// Incomplete diagnostics must not hide a definitive drain outcome.
async fn termination_remaining(r: &Req, m: &MachineRecord) -> Option<Millis> {
    use axum::{
        body::Bytes,
        http::{Request, header},
    };
    use http_body_util::BodyExt;
    let cluster = r.ctx.cluster.as_ref()?;
    if m.id == cluster.identity.machine {
        return crate::api::peer::local_termination(&r.ctx).ok();
    }
    if !m.joined || !m.reachable {
        return None;
    }
    let addr = m.info.advertise;
    let req = Request::builder()
        .uri("/peer/v1/termination")
        .header(header::HOST, addr.to_string())
        .body(http_body_util::Full::new(Bytes::new()))
        .ok()?;
    let tls = http::member_tls(cluster, m.id).ok()?;
    let resp = http::send_from(
        crate::api::client::listen_bind(r.ctx.cfg.listen),
        addr,
        Some(tls),
        req,
        std::time::Duration::from_secs(1),
    )
    .await
    .ok()?;
    if !resp.status().is_success() {
        return None;
    }
    let bytes = http_body_util::Limited::new(resp.into_body(), 128)
        .collect()
        .await
        .ok()?
        .to_bytes();
    serde_json::from_slice(&bytes).ok()
}
