//! Sandbox lifecycle and metadata. Scope labels constrain lookups, including
//! retries after a wake. Only the original immutable ID may complete a request.
use super::{ApiContext, Req, deploy, events::cluster_pagination, voter};
use crate::api::http::{self, ApiResult, Caller};
use crate::contract::{validate, wire};
use crate::raft::RaftHandle;
use crate::state::{StateReader, tokens::sandbox_grant};
use crate::types::*;
use crate::{Error, Result};
use aws_lc_rs::{constant_time, hmac};
use axum::extract::Path;
use axum::http::{StatusCode, Uri};
use serde::Deserialize;
use serde_json::{Value, json};
use tokio::time::{Duration, Instant, timeout_at};

/// No paths, commands, environment, grant requirements or network addresses
/// from the internal record belong in a client response.
fn view(s: &SandboxRecord) -> Value {
    json!({
        "id":s.id,"name":s.name,"labels":s.spec.labels,"machine":s.machine,
        "state":s.state,"reason":s.reason,"cpu":s.spec.cpu,"memory":s.spec.memory,
        "disk":s.spec.disk,"created_at":s.created_at,"used_at":s.used_at,
        "copied_at":s.copied_at,"restarted_at":s.restarted_at,
        "sleep_after":s.spec.sleep_after,"remove_after":s.spec.remove_after
    })
}

fn snapshot_view(s: &SandboxSnapshot) -> Value {
    json!({"id":s.id,"name":s.name,"labels":s.labels,"size":s.size,
           "created_at":s.created_at,"stored":s.stored})
}

fn missing() -> Error {
    Error::not_found("sandbox")
}

struct Access<'a> {
    raft: &'a RaftHandle,
    state: &'a StateReader,
    actor: TokenId,
    grant: Option<SandboxGrant>,
    labels: Labels,
    deadline: Instant,
}

impl<'a> Access<'a> {
    async fn new(ctx: &'a ApiContext, caller: &Caller) -> Result<Self> {
        // Leave time in the 60 second budget to deliver the final reason.
        let deadline = Instant::now() + Duration::from_millis(59_500);
        let (cluster, state) = voter(ctx)?;
        let raft = cluster
            .raft
            .as_ref()
            .ok_or_else(|| Error::unavailable("this machine is not a voter"))?;
        timeout_at(deadline, raft.read_barrier())
            .await
            .map_err(|_| Error::unavailable("timed out reading sandbox state"))??;
        state.ensure_sandbox_support()?;
        let actor = caller.token_id();
        let grant = state.read(|c| sandbox_grant(c, &actor, now_ms()))?;
        let labels = grant.as_ref().map(|g| g.labels.clone()).unwrap_or_default();
        Ok(Self {
            raft,
            state,
            actor,
            grant,
            labels,
            deadline,
        })
    }

    fn recheck(&self) -> Result<()> {
        if self
            .state
            .read(|c| sandbox_grant(c, &self.actor, now_ms()))?
            != self.grant
        {
            return Err(Error::forbidden("sandbox access changed"));
        }
        Ok(())
    }

    fn get(&self, name: &str) -> Result<SandboxRecord> {
        // Check a pinned name@id in the lookup authorizing the wake or
        // write. Older voters fail closed since '@' isn't a DNS character.
        let (name, id) = match name.split_once('@') {
            Some((name, id)) => (name, Some(id)),
            None => (name, None),
        };
        self.state
            .sandbox(name, &self.labels)?
            .filter(|s| id.is_none_or(|id| s.id == id))
            .ok_or_else(missing)
    }

    fn snapshot(&self, name: &str) -> Result<SandboxSnapshot> {
        self.state
            .sandbox_snapshot(name, &self.labels)?
            .ok_or_else(|| Error::not_found("sandbox snapshot"))
    }

    async fn propose(
        &self,
        action: SandboxRequest,
        expected_id: Option<String>,
        key: Option<IdempotencyKey>,
    ) -> Result<Outcome> {
        let cmd = Command::Sandbox {
            op: Box::new(SandboxOp::Request {
                actor: self.actor.clone(),
                action,
                expected_id,
            }),
        };
        let proposed = timeout_at(self.deadline, self.raft.propose(cmd, key))
            .await
            .map_err(|_| {
                Error::unknown_outcome(
                    "sandbox request timed out. Check its state or retry with the same Idempotency-Key",
                )
            })?;
        let outcome = proposed??;
        self.recheck()?;
        match outcome {
            Outcome::Replayed { response } => Ok(serde_json::from_value(response)?),
            other => Ok(other),
        }
    }

    /// The caller's key belongs to the final write only. Waking first is
    /// independently idempotent and can never consume its receipt.
    async fn write(&self, r: &Req, uri: &Uri, mut action: SandboxRequest) -> Result<Outcome> {
        let key = http::idempotency_key(
            &r.headers,
            &self.actor,
            &r.method,
            &deploy::path_and_query(r, uri),
            &r.body,
        )?;
        if let Some(saved) = deploy::receipt_of(r, key.as_ref())? {
            let response: Response = serde_json::from_value(saved)?;
            return response;
        }
        use SandboxRequest::*;
        let id = match &mut action {
            Create { .. } => None,
            RemoveSnapshot { name } => Some(self.snapshot(name)?.id),
            Remove { name } | Sleep { name } => {
                let record = self.get(name)?;
                *name = record.name;
                Some(record.id)
            }
            Fork { name, .. }
            | Resize { name, .. }
            | Save { name, .. }
            | Wake { name }
            | Url { name, .. } => {
                let record = self.ready(name).await?;
                *name = record.name;
                Some(record.id)
            }
        };
        self.propose(action, id, key).await
    }

    async fn ready(&self, name: &str) -> Result<SandboxRecord> {
        let s = self.get(name)?;
        if self.grant.as_ref().is_some_and(|g| !s.requires.allowed(g)) {
            return Err(Error::forbidden(
                "this key lacks the sandbox's secret, image or app grants",
            ));
        }
        if s.state == SandboxState::Running
            && s.task.is_none()
            && now_ms().saturating_sub(s.used_at) < 60_000
        {
            return Ok(s);
        }
        self.wait(&s, Goal::Use).await?.ok_or_else(missing)
    }

    /// Subscribe before reading. Each loop runs on a committed change, with
    /// one absolute time budget even when the leader or the guest changes.
    async fn wait(&self, initial: &SandboxRecord, goal: Goal) -> Result<Option<SandboxRecord>> {
        use SandboxState::*;
        let mut changes = self.state.changes();
        let mut touched = false;
        let mut waking = false;
        loop {
            changes.borrow_and_update();
            self.recheck()?;
            let current = self
                .state
                .sandbox(&initial.name, &self.labels)?
                .filter(|s| s.id == initial.id);
            let Some(s) = current else {
                return if goal == Goal::Removed {
                    Ok(None)
                } else {
                    Err(missing())
                };
            };
            let timed_out = || {
                Error::unavailable(format!(
                    "{} waits: {}",
                    s.name,
                    s.reason
                        .as_deref()
                        .unwrap_or("the machine did not finish in 60 seconds")
                ))
                .with_details(view(&s))
            };
            if goal != Goal::Removed {
                if s.state == Removing {
                    return Err(missing());
                }
                if s.state == Failed {
                    return Err(Error::conflict(
                        s.reason.as_deref().unwrap_or("sandbox startup failed"),
                    )
                    .with_details(view(&s)));
                }
                waking |= matches!(s.state, Pending | Starting);
                match goal {
                    // This call's wake failed. The next use tries again.
                    Goal::Use if waking && s.state == Asleep && s.reason.is_some() => {
                        return Err(Error::conflict(s.reason.as_deref().unwrap_or_default())
                            .with_details(view(&s)));
                    }
                    Goal::Use
                        if (s.state == Asleep && !s.evicting)
                            || (s.state == Running
                                && s.task.is_none()
                                && !touched
                                && now_ms().saturating_sub(s.used_at) >= 60_000) =>
                    {
                        let wake = SandboxRequest::Wake {
                            name: s.name.clone(),
                        };
                        // It may be over before the next read.
                        waking = matches!(self.propose(wake, Some(s.id), None).await?,
                            Outcome::Sandbox { sandbox } if sandbox.state == Pending);
                        touched = true;
                        continue;
                    }
                    Goal::Use if s.state == Running && s.task.is_none() => return Ok(Some(s)),
                    // A queued request must give its caller a handle even if
                    // capacity is withheld. A guest operation still waits.
                    Goal::Created
                        if s.state == Running
                            || s.state == Asleep
                            || (s.state == Pending && s.reason.is_some()) =>
                    {
                        return Ok(Some(s));
                    }
                    Goal::Task if initial.task.is_none() || s.task != initial.task => {
                        if let Some(reason) = &s.reason {
                            return Err(Error::conflict(reason).with_details(view(&s)));
                        }
                        return Ok(Some(s));
                    }
                    _ => {}
                }
            }
            if Instant::now() >= self.deadline {
                return Err(timed_out());
            }
            match timeout_at(self.deadline, changes.changed()).await {
                Err(_) => {
                    self.recheck()?;
                    return Err(timed_out());
                }
                Ok(Err(_)) => return Err(Error::unavailable("the controller stopped")),
                Ok(Ok(())) => {}
            }
        }
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Goal {
    Use,
    Created,
    Task,
    Removed,
}

/// For command, file and connection handlers. Route only to the returned
/// machine, ID and incarnation. Never resolve a name a second time on a worker.
pub async fn wake(ctx: &ApiContext, caller: &Caller, name: &str) -> Result<SandboxRecord> {
    Access::new(ctx, caller).await?.ready(name).await
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Address {
    port: std::num::NonZeroU16,
    #[serde(default)]
    public: bool,
}

/// Neither the receipt nor the saved sandbox holds a usable link. A retry of
/// the same write can reconstruct it, even through a different controller.
fn proof(
    ctx: &ApiContext,
    host: &str,
    id: &str,
    revision: LogIndex,
    cookie: bool,
) -> Result<String> {
    let (cluster, _) = voter(ctx)?;
    let epoch = cluster
        .raft
        .as_ref()
        .ok_or_else(|| Error::unavailable("not a voter"))?
        .pagination_epoch();
    let key = cluster.identity.keys.vault_key()?;
    let master = hmac::Key::new(hmac::HMAC_SHA256, &key.0);
    let derived = hmac::sign(&master, b"nca/sandbox-url/v1");
    let key = hmac::Key::new(hmac::HMAC_SHA256, derived.as_ref());
    let scope = serde_json::to_vec(&(cluster.identity.cluster, epoch, host, id, revision, cookie))?;
    Ok(hex::encode(hmac::sign(&key, &scope).as_ref()))
}

pub async fn url(Path(name): Path<String>, uri: Uri, r: Req) -> ApiResult {
    let Address { port, public } = r.json()?;
    let port = port.get();
    let access = Access::new(&r.ctx, &r.caller).await?;
    access.get(&name)?;
    let domain = access.state.sandbox_config()?.domain.ok_or_else(|| {
        Error::invalid(format!(
            "this cluster has no domain for sandboxes. Deploy Sandboxes(domain=...), or use nca box forward {name} {port}"
        ))
    })?;
    let action = SandboxRequest::Url {
        name,
        port,
        public,
        domain,
    };
    let Outcome::Sandbox { sandbox: s } = access.write(&r, &uri, action).await? else {
        return Err(Error::internal("unexpected sandbox URL result").into());
    };
    let shared = s.urls.get(&port.to_string()).ok_or_else(missing)?;
    let host = format!("{}-{port}.{}", s.name, shared.domain);
    let mut url = format!("https://{host}/");
    if !shared.public {
        url.push_str("?nca=");
        url.push_str(&proof(&r.ctx, &host, &s.id, shared.revision, false)?);
    }
    let mut answer = http::ok(&json!({"url":url}))?;
    answer.headers_mut().insert(
        axum::http::header::CACHE_CONTROL,
        axum::http::HeaderValue::from_static("no-store"),
    );
    Ok(answer)
}

/// Only an admitted ingress can use this path. Check before any wake and
/// again after waiting. A deleted name may already belong to another team.
pub(in crate::api) async fn visit(
    ctx: &ApiContext,
    machine: MachineId,
    key_id: &str,
    host: &str,
    token: &str,
    exchange: bool,
) -> Result<(SandboxRecord, u16, Option<String>)> {
    let (name, port, domain) = sandbox_address(host).ok_or_else(missing)?;
    let access = Access::new(ctx, &Caller(crate::auth::Principal::Local)).await?;
    let current = || -> Result<_> {
        access.state.read(|c| {
            crate::state::certificates::admitted_ingress(c, machine, key_id)?;
            if crate::state::sandboxes::config(c)?.domain.as_deref() != Some(domain) {
                return Err(missing());
            }
            Ok(())
        })?;
        access.get(name)
    };
    let initial = current()?;
    let key = port.to_string();
    let share = initial
        .urls
        .get(&key)
        .filter(|url| url.domain == domain)
        .ok_or_else(missing)?;
    if exchange || !share.public {
        let expected = proof(ctx, host, &initial.id, share.revision, !exchange)?;
        constant_time::verify_slices_are_equal(token.as_bytes(), expected.as_bytes())
            .map_err(|_| missing())?;
    }
    if exchange {
        let cookie = proof(ctx, host, &initial.id, share.revision, true)?;
        return Ok((initial, port, Some(cookie)));
    }
    if initial.state == SandboxState::Running
        && initial.task.is_none()
        && now_ms().saturating_sub(initial.used_at) < 60_000
    {
        return Ok((initial, port, None));
    }
    access
        .wait(&initial, Goal::Use)
        .await?
        .ok_or_else(missing)?;
    let record = current()?;
    if record.id != initial.id
        || record.urls.get(&key) != Some(share)
        || record.state != SandboxState::Running
        || record.task.is_some()
    {
        return Err(missing());
    }
    Ok((record, port, None))
}

pub async fn get(r: Req) -> ApiResult {
    let access = Access::new(&r.ctx, &r.caller).await?;
    http::ok(&view(&access.get(r.id()?)?))
}

pub async fn list(r: Req) -> ApiResult {
    list_page(r, false).await
}
pub async fn snapshots(r: Req) -> ApiResult {
    list_page(r, true).await
}

async fn list_page(r: Req, snapshots: bool) -> ApiResult {
    let access = Access::new(&r.ctx, &r.caller).await?;
    let mut labels = access.labels.clone();
    let mut impossible = false;
    for raw in r.query_all("label") {
        let (k, v) = raw
            .split_once('=')
            .ok_or_else(|| Error::invalid_at("label", "expected key=value"))?;
        if labels
            .insert(k.into(), v.into())
            .is_some_and(|old| old != v)
        {
            impossible = true;
        }
    }
    validate::labels("label", &labels)?;
    let page = cluster_pagination(&r, (&r.path, &access.actor, &labels, impossible))?;
    let rows = if impossible {
        Page {
            items: Vec::new(),
            next_page_token: None,
        }
    } else if snapshots {
        access
            .state
            .sandbox_snapshot_page(&page.request, &labels, snapshot_view)?
    } else {
        access.state.sandbox_page(&page.request, &labels, view)?
    };
    http::ok(&wire::Page {
        items: rows.items,
        next_page_token: page.next_token(rows.next_page_token)?,
    })
}

pub async fn create(uri: Uri, r: Req) -> ApiResult {
    // Omission means one day for anonymous boxes. An explicit JSON null
    // disables removal for either kind, independently of sleep_after.
    let mut body: Value = r.json()?;
    let fields = body
        .as_object_mut()
        .ok_or_else(|| Error::invalid("expected a sandbox object"))?;
    let name: Option<String> = fields
        .remove("name")
        .map(|v| wire::from_value(&v))
        .transpose()
        .map_err(|e| wire::prefix_path("name", e))?
        .flatten();
    if name.is_none() {
        fields.entry("remove_after").or_insert(json!(86_400_000));
    }
    let spec = Box::new(wire::from_value(&body)?);
    let access = Access::new(&r.ctx, &r.caller).await?;
    let result = access
        .write(&r, &uri, SandboxRequest::Create { name, spec })
        .await?;
    finish(&access, result, Goal::Created).await
}

#[derive(Default, Deserialize)]
#[serde(deny_unknown_fields)]
struct CopyTarget {
    name: Option<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Resize {
    cpu: Option<u32>,
    memory: Option<u64>,
    disk: Option<u64>,
}

pub async fn action(uri: Uri, r: Req) -> ApiResult {
    let name = r.id()?.to_owned();
    let (action, goal) = match r.verb() {
        Some("sleep") => {
            r.json_or_default::<wire::Empty>()?;
            (SandboxRequest::Sleep { name }, Goal::Task)
        }
        Some("resize") => {
            let Resize { cpu, memory, disk } = r.json()?;
            if cpu.is_none() && memory.is_none() && disk.is_none() {
                return Err(Error::invalid("supply cpu, memory or disk").into());
            }
            (
                SandboxRequest::Resize {
                    name,
                    cpu,
                    memory,
                    disk,
                },
                Goal::Task,
            )
        }
        Some("fork") => {
            let target = r.json_or_default::<CopyTarget>()?.name;
            (SandboxRequest::Fork { name, target }, Goal::Created)
        }
        Some("save") => {
            let target = r
                .json::<CopyTarget>()?
                .name
                .ok_or_else(|| Error::invalid_at("name", "supply a snapshot name"))?;
            (SandboxRequest::Save { name, target }, Goal::Task)
        }
        _ => return Err(Error::not_found("sandbox action").into()),
    };
    let access = Access::new(&r.ctx, &r.caller).await?;
    let result = access.write(&r, &uri, action).await?;
    finish(&access, result, goal).await
}

pub async fn remove(uri: Uri, r: Req) -> ApiResult {
    let access = Access::new(&r.ctx, &r.caller).await?;
    let result = access
        .write(
            &r,
            &uri,
            SandboxRequest::Remove {
                name: r.id()?.to_owned(),
            },
        )
        .await?;
    finish(&access, result, Goal::Removed).await
}

pub async fn remove_snapshot(uri: Uri, r: Req) -> ApiResult {
    let access = Access::new(&r.ctx, &r.caller).await?;
    let result = access
        .write(
            &r,
            &uri,
            SandboxRequest::RemoveSnapshot {
                name: r.id()?.to_owned(),
            },
        )
        .await?;
    finish(&access, result, Goal::Removed).await
}

async fn finish(access: &Access<'_>, result: Outcome, goal: Goal) -> ApiResult {
    let initial = match result {
        Outcome::Done if goal == Goal::Removed => return http::ok(&json!({"removed":true})),
        Outcome::Sandbox { sandbox } => sandbox,
        _ => return Err(Error::internal("unexpected sandbox write response").into()),
    };
    let Some(s) = access.wait(&initial, goal).await? else {
        return http::ok(&json!({"removed":true}));
    };
    if let Some(SandboxTask::Save { name, id }) = &initial.task {
        let saved = access.snapshot(name)?;
        if saved.id != *id {
            return Err(Error::not_found("sandbox snapshot").into());
        }
        return http::ok(&snapshot_view(&saved));
    }
    let status = match (goal, s.state) {
        (Goal::Created, SandboxState::Pending) => StatusCode::ACCEPTED,
        (Goal::Created, _) => StatusCode::CREATED,
        _ => StatusCode::OK,
    };
    Ok(http::json_response(status, &view(&s)))
}
