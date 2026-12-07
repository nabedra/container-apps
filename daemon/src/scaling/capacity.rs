//! Owner: C. Plan: Protocol rules ("Capacity requests"), Scope (should-ship: machine
//! autoscaling requests), SDK reference (`MachineAutoscaling`). Spec: `archive/design-review-2026-12-07:specs/capacity`
//! (K01-K05, G18).
//!
//! [`capacity_pass`] is I/O-free: committed state, the request rows, the voter set and the
//! leader's idle timers in; [`CapacityAction`]s out. [`CapacityTask`] turns them into
//! `Command::Capacity` proposals, one subject (shortage or machine) at a time, waits for
//! each outcome before deciding about that subject again, and delivers the `on_expand` /
//! `on_shrink` webhooks only after the request committed. `apply`
//! (`state::capacity::apply`) re-checks every rule and emits the `capacity.*` events, so a
//! stale or deposed leader's proposal is a no-op, never a duplicate.
//!
//! Interpretations (the plan is silent): a request's deadline is [`REQUEST_TTL_MS`] after
//! the leader's clock; a machine is idle when it holds no allocation, measured from when
//! its last committed busy or ineligible transition once the idle protocol is active.
//! `on_shrink` is sent only for machines this
//! leader drained (an operator's drain is never answered with a terminate request).

use crate::leader::{LeaderContext, LeaderTask};
use crate::state::idle_episodes::IdleInputs;
use crate::state::{CapacityCommand, CapacityRequestRow, ClusterSnapshot};
use crate::types::*;
use crate::{Error, Result};
use async_trait::async_trait;
use std::collections::{BTreeMap, BTreeSet};
use std::time::Duration;

/// How long a request stays in flight before the expiry timer commits `expired`.
pub const REQUEST_TTL_MS: Millis = 10 * 60 * 1000;
/// A subject whose proposal `apply` ignored or rejected waits this long before the next one.
const BACKOFF_MS: Millis = 60_000;

/// One decision of the capacity pass.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum CapacityAction {
    /// Ask `autoscaling`'s provisioner for one machine covering the shortage `instance`.
    Expand {
        autoscaling: String,
        instance: InstanceId,
    },
    /// The expiry timer: an in-flight request past its deadline.
    Expire { id: String },
    /// Scale-down step one: an idle, `Active`, non-voter machine goes `Draining`.
    Shrink {
        autoscaling: String,
        machine: MachineId,
    },
    /// Scale-down step two: the `on_shrink` request for a drained machine.
    Terminate {
        autoscaling: String,
        machine: MachineId,
    },
}

/// Leader memory the pass reads.
#[derive(Debug, Default)]
pub struct CapacityMemory {
    /// When this leader first saw each machine hold no allocation (reset every term).
    pub idle_since: BTreeMap<MachineId, Millis>,
    /// Machines this leader committed `Draining` for, with their group.
    pub shrunk: BTreeMap<MachineId, String>,
    /// Subject (`instance` string or machine id) -> not before.
    pub backoff: BTreeMap<String, Millis>,
}

fn in_flight(r: &CapacityRequestRow) -> bool {
    matches!(r.state.as_str(), "requested" | "acknowledged")
}

fn placement_of(snap: &ClusterSnapshot, app: &str, pod: &Pod) -> Placement {
    pod.placement.clone().unwrap_or_else(|| {
        snap.apps
            .iter()
            .find(|a| a.name == app)
            .map(|a| a.placement.clone())
            .unwrap_or_default()
    })
}

/// Desired instances (app and pod not stopped, ordinal below replicas) with no allocation.
fn pending(snap: &ClusterSnapshot) -> Vec<(InstanceId, &Pod, Placement)> {
    let allocated: BTreeSet<&InstanceId> = snap.allocations.iter().map(|a| &a.instance).collect();
    let mut out = Vec::new();
    for (app, pod, _) in &snap.pods {
        if pod.stopped || snap.apps.iter().any(|a| &a.name == app && a.stopped) {
            continue;
        }
        for ordinal in 0..pod.replicas {
            let id = InstanceId::new(app.clone(), pod.name.clone(), ordinal);
            if !allocated.contains(&id) {
                out.push((id, pod, placement_of(snap, app, pod)));
            }
        }
    }
    out
}

/// The shortages: pending instances that no eligible machine has room for.
fn shortages(snap: &ClusterSnapshot) -> Vec<(InstanceId, Placement)> {
    // Machine usage is read once per pass, and the answer is the same for every pending
    // instance of one pod (same app, placement and request): asked once per pod.
    let usage = crate::jobs::MachineUsage::of(snap);
    let mut short_pods: BTreeMap<(String, String), bool> = BTreeMap::new();
    pending(snap)
        .into_iter()
        .filter(|(id, pod, placement)| {
            *short_pods
                .entry((id.app.clone(), id.pod.clone()))
                .or_insert_with(|| {
                    let (cpu, mem) = crate::jobs::resources_request(pod.resources.as_ref());
                    crate::jobs::best_machine_in(snap, &usage, &id.app, placement, cpu, mem)
                        .is_none()
                })
        })
        .map(|(id, _, p)| (id, p))
        .collect()
}

/// The group that provisions for `placement`: not paused, has `on_expand`, and its cell (if
/// any) is one the placement allows.
fn group_for<'a>(
    snap: &'a ClusterSnapshot,
    placement: &Placement,
) -> Option<&'a MachineAutoscaling> {
    snap.machine_autoscaling.iter().find(|g| {
        !g.paused
            && g.on_expand.is_some()
            && match (&g.cell, &placement.cells) {
                (Some(c), Some(cells)) => cells.contains(c),
                _ => true,
            }
    })
}

fn in_group(g: &MachineAutoscaling, m: &MachineRecord) -> bool {
    g.cell.is_none() || m.info.cell == g.cell
}

/// The capacity pass.
pub fn capacity_pass(
    snap: &ClusterSnapshot,
    requests: &[CapacityRequestRow],
    voters: &[MachineId],
    memory: &CapacityMemory,
    now: Millis,
) -> Vec<CapacityAction> {
    capacity_pass_with_idle(snap, requests, voters, memory, now, None)
}

fn capacity_pass_with_idle(
    snap: &ClusterSnapshot,
    requests: &[CapacityRequestRow],
    voters: &[MachineId],
    memory: &CapacityMemory,
    now: Millis,
    idle: Option<&IdleInputs>,
) -> Vec<CapacityAction> {
    let mut out = Vec::new();
    let backed_off = |subject: &str| memory.backoff.get(subject).is_some_and(|&t| now < t);
    let flying: Vec<&CapacityRequestRow> = requests.iter().filter(|r| in_flight(r)).collect();

    // Expiry timer: the leader stamped each deadline; `apply` re-checks it against `Entry.at`.
    // A failed or expired request no longer counts as cover, so its shortage is requested
    // again below (ShortageEventuallyReissued; the bug avoided is
    // `failed_request_still_covers`).
    let mut expiring = BTreeSet::new();
    for r in &flying {
        if now >= r.deadline {
            expiring.insert(r.id.as_str());
            out.push(CapacityAction::Expire { id: r.id.clone() });
        }
    }
    let flying: Vec<&CapacityRequestRow> = flying
        .into_iter()
        .filter(|r| !expiring.contains(r.id.as_str()))
        .collect();
    let expand_flying: Vec<&&CapacityRequestRow> =
        flying.iter().filter(|r| r.kind == "expand").collect();

    // Expansion. G18_NoDuplicateRequest: no request in flight names the shortage.
    // RequestOnlyForUncoveredDemand: only while shortages outnumber requests in flight.
    let short = shortages(snap);
    let covered: BTreeSet<&str> = expand_flying
        .iter()
        .filter_map(|r| r.instance.as_deref())
        .collect();
    let mut budget = short.len().saturating_sub(expand_flying.len());
    for (id, placement) in &short {
        if budget == 0 {
            break;
        }
        let subject = id.to_string();
        if covered.contains(subject.as_str()) || backed_off(&subject) {
            continue;
        }
        if let Some(g) = group_for(snap, placement) {
            out.push(CapacityAction::Expand {
                autoscaling: g.name.clone(),
                instance: id.clone(),
            });
            budget -= 1;
        }
    }

    // Scale-down only while nothing is pending and no expansion is in flight.
    // NoTerminateBeforeDrain: Draining is committed first, and the terminate request only
    // once the machine holds no allocation; never a voter, never below min_machines.
    let has_allocs = |m: MachineId| snap.allocations.iter().any(|a| a.machine == m);
    if pending(snap).is_empty() && expand_flying.is_empty() {
        for g in snap
            .machine_autoscaling
            .iter()
            .filter(|g| !g.paused && g.on_shrink.is_some())
        {
            let busy = flying
                .iter()
                .any(|r| r.kind == "shrink" && r.autoscaling == g.name)
                || memory.shrunk.values().any(|n| n == &g.name);
            if busy {
                continue; // one scale-down at a time per group
            }
            let active: Vec<&MachineRecord> = snap
                .machines
                .iter()
                .filter(|m| m.state == OperationalState::Active && in_group(g, m))
                .collect();
            if active.len() as u64 <= u64::from(g.min_machines) {
                continue;
            }
            let idle_ms = parse_duration(&g.idle_timeout)
                .map(|d| i64::try_from(d.as_millis()).unwrap_or(i64::MAX))
                .unwrap_or(600_000);
            let candidate = active.iter().find(|m| {
                m.joined
                    && !voters.contains(&m.id)
                    && !has_allocs(m.id)
                    && !backed_off(&m.id.to_string())
                    && match idle {
                        Some(idle) => idle.qualified(g, m.id, now).is_some(),
                        None => memory
                            .idle_since
                            .get(&m.id)
                            .is_some_and(|&t| now.saturating_sub(t) >= idle_ms),
                    }
            });
            if let Some(m) = candidate {
                out.push(CapacityAction::Shrink {
                    autoscaling: g.name.clone(),
                    machine: m.id,
                });
            }
        }
    }
    for (machine, group) in &memory.shrunk {
        let drained = snap.machines.iter().any(|m| {
            m.id == *machine && m.state == OperationalState::Draining && !has_allocs(m.id)
        });
        let requested = flying.iter().any(|r| {
            r.kind == "shrink" && r.machine.as_deref() == Some(machine.to_string().as_str())
        });
        if drained && !requested && !backed_off(&machine.to_string()) {
            out.push(CapacityAction::Terminate {
                autoscaling: group.clone(),
                machine: *machine,
            });
        }
    }
    out
}

/// A webhook still to deliver for a committed request. Holds a join token secret: no
/// `Debug`, never logged.
struct Delivery {
    request: String,
    webhook: Webhook,
    body: Event,
    deadline: Millis,
    next_at: Millis,
    backoff: Duration,
}

/// Leader task running [`capacity_pass`] every `capacity_interval`.
#[derive(Default)]
pub struct CapacityTask {
    memory: CapacityMemory,
    deliveries: Vec<Delivery>,
}

async fn all_requests(ctx: &LeaderContext) -> Result<Vec<CapacityRequestRow>> {
    let reader = ctx.state.clone();
    tokio::task::spawn_blocking(move || {
        let mut out = Vec::new();
        let mut page = PageRequest {
            limit: Some(500),
            page_token: None,
        };
        loop {
            let p = reader.capacity_requests(&page)?;
            out.extend(p.items);
            match p.next_page_token {
                Some(t) => page.page_token = Some(t),
                None => return Ok(out),
            }
        }
    })
    .await
    .map_err(Error::internal)?
}

/// The join token string a new machine uses: bearer, CA fingerprint, voters to dial.
fn join_token(
    ctx: &LeaderContext,
    snap: &ClusterSnapshot,
    voters: &[MachineId],
    bearer: &str,
) -> Result<String> {
    let ca_pem = ctx
        .local
        .get("ca.pem")?
        .ok_or_else(|| Error::unavailable("cluster CA not in local.db"))?;
    let ca = crate::auth::Ca {
        cert_pem: String::from_utf8(ca_pem).map_err(Error::internal)?,
        key_pem: String::new(),
    };
    let peers = snap
        .machines
        .iter()
        .filter(|m| voters.contains(&m.id))
        .map(|m| m.info.advertise)
        .collect();
    Ok(crate::auth::JoinToken {
        bearer: bearer.to_string(),
        ca_fingerprint: ca.fingerprint(),
        peers,
    }
    .encode())
}

/// The webhook's signing secret, opened with the data key.
fn signing_secret(ctx: &LeaderContext, webhook: &Webhook) -> Result<Option<Vec<u8>>> {
    let Some(r) = &webhook.secret else {
        return Ok(None);
    };
    let row = ctx
        .state
        .secret(&r.secret)?
        .ok_or_else(|| Error::not_found(format!("secret {:?}", r.secret)))?;
    // `cluster::store_identity` writes the key base64-encoded; this reader accepts both.
    let key = crate::webhooks::local_data_key(&ctx.local)?;
    Ok(Some(key.open(&row.ciphertext)?))
}

impl CapacityTask {
    fn back_off(&mut self, subject: String, now: Millis) {
        self.memory.backoff.insert(subject, now + BACKOFF_MS);
    }

    fn queue(
        &mut self,
        ctx: &LeaderContext,
        request: String,
        webhook: Webhook,
        data: serde_json::Value,
        deadline: Millis,
        now: Millis,
    ) {
        self.deliveries.push(Delivery {
            request,
            webhook,
            body: Event {
                seq: 0,
                event_type: event_type::CAPACITY_REQUESTED.to_string(),
                ts: now,
                data,
            },
            deadline,
            next_at: now,
            backoff: ctx.cfg.webhook_backoff_min,
        });
    }

    /// Delivers due webhooks of requests still in flight; retries with backoff until the
    /// request's deadline. A duplicate delivery is harmless: the token has one use.
    async fn deliver(&mut self, ctx: &LeaderContext, flying: &BTreeSet<String>, now: Millis) {
        let max = ctx.cfg.webhook_backoff_max;
        let mut keep = Vec::new();
        for mut d in std::mem::take(&mut self.deliveries) {
            if now >= d.deadline || !flying.contains(&d.request) {
                continue;
            }
            if now < d.next_at {
                keep.push(d);
                continue;
            }
            let secret = match signing_secret(ctx, &d.webhook) {
                Ok(s) => s,
                Err(e) => {
                    tracing::warn!(request = %d.request, webhook = %d.webhook.name, error = %e, "capacity webhook secret unavailable; not sent unsigned");
                    d.next_at = now + i64::try_from(d.backoff.as_millis()).unwrap_or(i64::MAX);
                    d.backoff = (d.backoff * 2).min(max);
                    keep.push(d);
                    continue;
                }
            };
            let sent = crate::webhooks::deliver(
                &d.webhook.url,
                secret.as_deref(),
                std::slice::from_ref(&d.body),
                ctx.cfg.webhook_timeout,
            )
            .await;
            match sent {
                Ok(status) if (200..300).contains(&status) => {
                    tracing::info!(request = %d.request, webhook = %d.webhook.name, "capacity webhook delivered");
                }
                other => {
                    let reason = match other {
                        Ok(status) => format!("HTTP {status}"),
                        Err(e) => e.to_string(),
                    };
                    tracing::warn!(request = %d.request, webhook = %d.webhook.name, reason = %reason, "capacity webhook failed; will retry");
                    d.next_at = now + i64::try_from(d.backoff.as_millis()).unwrap_or(i64::MAX);
                    d.backoff = (d.backoff * 2).min(max);
                    keep.push(d);
                }
            }
        }
        self.deliveries = keep;
    }
}

#[async_trait]
impl LeaderTask for CapacityTask {
    fn name(&self) -> &'static str {
        "capacity"
    }
    fn interval(&self, cfg: &crate::NodeConfig) -> Duration {
        cfg.capacity_interval
    }
    async fn start_term(&mut self, _ctx: &LeaderContext) -> Result<()> {
        // Every timer starts from zero in a new term.
        self.memory.idle_since.clear();
        self.memory.backoff.clear();
        Ok(())
    }
    async fn tick(&mut self, ctx: &LeaderContext) -> Result<()> {
        let reader = ctx.state.clone();
        let idle_enabled = ctx.raft.machine_idle_active();
        let (snap, idle) = tokio::task::spawn_blocking(move || {
            Ok::<_, Error>((
                reader.snapshot()?,
                idle_enabled.then(|| reader.idle_inputs()).transpose()?,
            ))
        })
        .await
        .map_err(Error::internal)??;
        let requests = all_requests(ctx).await?;
        let voters = ctx.raft.membership().voters;
        let now = now_ms();

        // Legacy peers use the old sampling path until the episode protocol activates.
        let busy: BTreeSet<MachineId> = snap.allocations.iter().map(|a| a.machine).collect();
        if let Some(idle) = &idle {
            let commands: Vec<_> = snap
                .machines
                .iter()
                .filter(|m| m.eligible() && !voters.contains(&m.id) && !busy.contains(&m.id))
                .filter_map(|m| {
                    snap.machine_autoscaling
                        .iter()
                        .filter(|group| in_group(group, m))
                        .find_map(|group| {
                            let (observation, emitted) = idle.qualified(group, m.id, now)?;
                            (!emitted).then_some(Command::Capacity {
                                op: CapacityCommand::ObserveIdle { observation },
                            })
                        })
                })
                .take(128)
                .collect();
            if !commands.is_empty() {
                ctx.propose(Command::Batch { commands }).await??;
            }
        } else {
            self.memory
                .idle_since
                .retain(|m, _| !busy.contains(m) && snap.machines.iter().any(|x| x.id == *m));
            for m in snap.machines.iter().filter(|m| !busy.contains(&m.id)) {
                self.memory.idle_since.entry(m.id).or_insert(now);
            }
        }
        self.memory.shrunk.retain(|m, _| {
            snap.machines
                .iter()
                .any(|x| x.id == *m && x.state == OperationalState::Draining)
        });
        let mut flying: BTreeSet<String> = requests
            .iter()
            .filter(|r| in_flight(r))
            .map(|r| r.id.clone())
            .collect();

        let actions =
            capacity_pass_with_idle(&snap, &requests, &voters, &self.memory, now, idle.as_ref());
        for action in actions {
            match action {
                CapacityAction::Expire { id } => {
                    let cmd = Command::Capacity {
                        op: CapacityCommand::Expire { id: id.clone() },
                    };
                    if let Ok(Outcome::Done) = ctx.propose(cmd).await? {
                        flying.remove(&id);
                    }
                }
                CapacityAction::Expand {
                    autoscaling,
                    instance,
                } => {
                    let Some(hook) = snap
                        .machine_autoscaling
                        .iter()
                        .find(|g| g.name == autoscaling)
                        .and_then(|g| g.on_expand.clone())
                    else {
                        continue;
                    };
                    // A single-use join token, minted with the request and carried only in
                    // the `on_expand` payload; the join that spends it fulfils the request
                    // (AckIdempotent: a duplicate delivery yields one machine).
                    let token = crate::auth::generate_token();
                    let encoded = match join_token(ctx, &snap, &voters, &token.bearer) {
                        Ok(t) => t,
                        Err(e) => {
                            tracing::warn!(error = %e, "cannot mint a capacity join token");
                            self.back_off(instance.to_string(), now);
                            continue;
                        }
                    };
                    let id = uuid::Uuid::new_v4().to_string();
                    let deadline = now + REQUEST_TTL_MS;
                    let cmd = Command::Capacity {
                        op: CapacityCommand::Request {
                            id: id.clone(),
                            autoscaling: autoscaling.clone(),
                            instance: instance.clone(),
                            token: token.id.clone(),
                            token_hash: token.hash.clone(),
                            deadline,
                        },
                    };
                    match ctx.propose(cmd).await? {
                        Ok(Outcome::Done) => {
                            flying.insert(id.clone());
                            let cell = snap
                                .machine_autoscaling
                                .iter()
                                .find(|g| g.name == autoscaling)
                                .and_then(|g| g.cell.clone());
                            let data = serde_json::json!({
                                "kind": "expand",
                                "request": id,
                                "autoscaling": autoscaling,
                                "cell": cell,
                                "instance": instance.to_string(),
                                "deadline": deadline,
                                "join_token": encoded,
                            });
                            self.queue(ctx, id, hook, data, deadline, now);
                        }
                        Ok(_) | Err(_) => self.back_off(instance.to_string(), now),
                    }
                }
                CapacityAction::Shrink {
                    autoscaling,
                    machine,
                } => {
                    let op = if let Some(idle) = &idle {
                        let observation = snap
                            .machine_autoscaling
                            .iter()
                            .find(|group| group.name == autoscaling)
                            .and_then(|group| idle.qualified(group, machine, now));
                        let Some((observation, _)) = observation else {
                            continue;
                        };
                        CapacityCommand::ShrinkObserved { observation }
                    } else {
                        CapacityCommand::Shrink {
                            autoscaling: autoscaling.clone(),
                            machine,
                        }
                    };
                    match ctx.propose(Command::Capacity { op }).await? {
                        Ok(Outcome::Done) => {
                            tracing::info!(machine = %machine, autoscaling = %autoscaling, "scale-down: draining idle machine");
                            self.memory.shrunk.insert(machine, autoscaling);
                        }
                        Ok(_) | Err(_) => self.back_off(machine.to_string(), now),
                    }
                }
                CapacityAction::Terminate {
                    autoscaling,
                    machine,
                } => {
                    let Some(hook) = snap
                        .machine_autoscaling
                        .iter()
                        .find(|g| g.name == autoscaling)
                        .and_then(|g| g.on_shrink.clone())
                    else {
                        continue;
                    };
                    let id = uuid::Uuid::new_v4().to_string();
                    let deadline = now + REQUEST_TTL_MS;
                    let cmd = Command::Capacity {
                        op: CapacityCommand::Terminate {
                            id: id.clone(),
                            autoscaling: autoscaling.clone(),
                            machine,
                            deadline,
                        },
                    };
                    match ctx.propose(cmd).await? {
                        Ok(Outcome::Done) => {
                            flying.insert(id.clone());
                            self.memory.shrunk.remove(&machine);
                            let record = snap.machines.iter().find(|m| m.id == machine);
                            let data = serde_json::json!({
                                "kind": "shrink",
                                "request": id,
                                "autoscaling": autoscaling,
                                "machine": machine.to_string(),
                                "hostname": record.map(|m| m.info.hostname.clone()),
                                "addresses": record.map(|m| m.info.addresses.clone()),
                                "deadline": deadline,
                            });
                            self.queue(ctx, id, hook, data, deadline, now);
                        }
                        Ok(_) | Err(_) => self.back_off(machine.to_string(), now),
                    }
                }
            }
        }
        self.deliver(ctx, &flying, now).await;
        Ok(())
    }
}
