//! Owner: D. Plan: Protocol rules ("Machine reconciler order", "Start failure", "Boot
//! fencing"), Architecture ("Containers carry labels nca.alloc, nca.generation and nca.op").
//!
//! I/O-free planner [`plan`] (view + observed containers + local memory + clock -> actions)
//! and the executor [`run`] that performs the actions through the runtime. Each pass removes
//! every `nca` container the view does not list first, then starts what is missing; before
//! each start it re-reads the view and starts only the listed generation. Each container's
//! stop runs in its own task, so a container that waits out its grace holds up nothing else.
//!
//! An allocation is named by its [`AllocKey`]: instance, generation and `allocated_at`, the
//! log index of the `Allocate` entry that created the row (design bug A16). During a rolling
//! update two generations of one instance may be listed on this machine at once; each runs,
//! is probed, reported and removed on its own. A container carries all three on its labels
//! and is adopted only by the row whose key matches them exactly; a container of an older
//! allocation or with an incomplete key is unlisted.
//!
//! Properties carried from `archive/design-review-2026-12-07:specs/allocation` (names as in the spec):
//! - `NoStopWithoutCommit`: only the view (including a committed execution budget) removes
//!   a container. A cached deadline still applies while voters are unreachable.
//! - `G08_NoDuplicateContainer`: a container is adopted only for the allocation on its
//!   labels, and at most one container per allocation survives a pass.
//! - `ViewNeverRunsReleasedAllocation`: a start re-reads the view (`view::merge` never moves
//!   it backwards) and starts only the listed active allocation.
//! - `StatusOnlyForCurrentAllocation`: every report names the allocation's key.
//! - `G07_NoConcurrentStatefulWriter`: after a daemon start, a stateful instance starts only
//!   once a voter confirmed the view (boot fencing).

use crate::types::*;
use crate::{Error, ErrorCode};
use std::collections::{BTreeMap, BTreeSet};
use std::time::Duration;
use tokio::task::{AbortHandle, Id, JoinError, JoinSet};

const MAX_ACTIVE_PULLS: usize = 4;
const MAX_CACHED_STARTS: usize = 4;

/// Names one allocation: instance, generation, `allocated_at` (A16).
#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub struct AllocKey {
    pub instance: InstanceId,
    pub generation: u64,
    pub allocated_at: LogIndex,
}

impl AllocKey {
    pub fn of(alloc: &ViewAllocation) -> AllocKey {
        AllocKey {
            instance: alloc.record.instance.clone(),
            generation: alloc.record.generation,
            allocated_at: alloc.record.allocated_at,
        }
    }
    /// The key on a container's labels; `None` if any of the three is missing.
    pub fn of_container(c: &ContainerStatus) -> Option<AllocKey> {
        Some(AllocKey {
            instance: c.alloc()?,
            generation: c.generation()?,
            allocated_at: c.labels.get(labels::ALLOCATED_AT)?.parse().ok()?,
        })
    }
}

/// The view row with this key, if listed.
pub fn row<'a>(view: &'a View, key: &AllocKey) -> Option<&'a ViewAllocation> {
    view.allocations.iter().find(|a| AllocKey::of(a) == *key)
}

/// What the machine remembers between passes (not replicated).
#[derive(Debug, Default)]
pub struct LocalMemory {
    /// Start failures: allocation -> (attempts, next attempt at).
    pub backoff: BTreeMap<AllocKey, (u32, Millis)>,
    /// Last status reported per allocation.
    pub reported: BTreeMap<AllocKey, InstanceStatus>,
    /// Just-prepared images, consumed at the next start of their exact allocation.
    prepared: BTreeMap<AllocKey, ImageRef>,
    observed_starts: BTreeSet<AllocKey>,
    /// Job attempts that `local.db` knew to have exited 0 when the daemon started. After a
    /// power loss Docker may not know it: they are neither run again nor reported failed.
    succeeded: BTreeSet<AllocKey>,
    /// (1.1.0, P3) Container exits reported per allocation: (count, start time of the
    /// container run whose exit was reported last).
    exits: BTreeMap<AllocKey, (u32, Millis)>,
    /// (1.1.0, P7) The message of the last `Scheduled` report per allocation (why it waits
    /// for a volume), so a changed reason is reported once.
    waits: BTreeMap<AllocKey, Option<String>>,
    /// Stopping allocations whose container is gone but whose disk could not be unmounted:
    /// their removal is not confirmed (the leader detaches a disk only once the allocation
    /// left this machine) and the unmount is tried again every pass.
    unreleased: BTreeMap<AllocKey, super::volumes::UnmountFailure>,
    /// Containers whose stop runs in its own task ([`Stops`]): no pass acts on them again.
    stopping: BTreeSet<ContainerId>,
    /// Containers this daemon stops itself, also to start them again after a failed health check:
    /// that they exited is no news, and who stopped them starts them.
    restarting: BTreeSet<ContainerId>,
    /// Stopping allocations whose stop gate holds their container (decision 55): no pass
    /// stops it yet.
    held: BTreeSet<AllocKey>,
    /// When this machine first saw each stop gate (it holds a container at most
    /// [`crate::state::STOP_GATE_MS`] from then, also while no leader passes the gate), and
    /// whether the gate let the container go.
    gate_seen: BTreeMap<AllocKey, (Millis, bool)>,
    /// Earliest local start until the replicated first start reaches this machine.
    first_starts: BTreeMap<String, (LogIndex, Millis)>,
    expired: BTreeSet<AllocKey>,
    /// Containers whose CPU limit is being set ([`limit_cpus`]).
    limiting: BTreeSet<ContainerId>,
}

/// Keep the usual traffic-withdrawal gate when connected. A worker missing that
/// commit still starts graceful removal after at most one extra reconciliation interval.
/// Only a real stop intent can release the allocation, its reservations and its disk.
fn reconcile_deadlines(
    view: &View,
    observed: &[ContainerStatus],
    memory: &mut LocalMemory,
    now: Millis,
    interval: Duration,
) -> Option<Millis> {
    memory.first_starts.retain(|app, (id, _)| {
        super::view::app_runtime(view, app)
            .is_some_and(|r| r.activation == *id && r.expires_at.is_none())
    });
    for container in observed {
        if let Some(at) = container.started_at
            && let Some(key) = AllocKey::of_container(container)
            && !key.instance.pod.contains('.')
            && let Some(run) = super::view::app_runtime(view, &key.instance.app)
            && run.expires_at.is_none()
            && key.allocated_at >= run.activation
        {
            memory
                .first_starts
                .entry(key.instance.app)
                .and_modify(|(_, first)| *first = (*first).min(at))
                .or_insert((run.activation, at));
        }
    }
    memory.expired.clear();
    let mut next = None;
    for a in &view.allocations {
        let app = &a.record.instance.app;
        if a.job.is_some() || a.record.state != AllocationState::Active {
            continue;
        }
        let Some(run) = super::view::app_runtime(view, app) else {
            continue;
        };
        let Some(end) = run.expires_at.or_else(|| {
            memory
                .first_starts
                .get(app)
                .map(|(_, start)| start.saturating_add(run.max_runtime))
        }) else {
            continue;
        };
        let fallback = end.saturating_add(interval.as_millis() as i64);
        if now >= end {
            let key = AllocKey::of(a);
            memory.expired.insert(key.clone());
            if now < fallback && a.record.status == CommittedStatus::Ready {
                memory.held.insert(key);
            }
        }
        let wake = if now < end { end } else { fallback };
        if wake > now {
            next = Some(next.map_or(wake, |t: Millis| t.min(wake)));
        }
    }
    next
}

/// Decision 55: holds the containers of stopping allocations whose stop gate has not passed,
/// or whose withdrawal this machine's own resolver and proxy have not loaded yet
/// (`loaded`), for at most [`crate::state::STOP_GATE_MS`] after this machine saw the gate.
/// Returns when the earliest hold ends by time.
fn hold_for_gates(
    view: &View,
    memory: &mut LocalMemory,
    loaded: LogIndex,
    now: Millis,
) -> Option<Millis> {
    let stopping: BTreeSet<AllocKey> = view
        .allocations
        .iter()
        .filter(|a| a.record.state == AllocationState::Stopping)
        .map(AllocKey::of)
        .collect();
    let mut seen = BTreeMap::new();
    let mut held = BTreeSet::new();
    let mut until: Option<Millis> = None;
    for gate in super::view::stop_gates(view) {
        let key = AllocKey {
            instance: gate.instance,
            generation: gate.generation,
            allocated_at: gate.allocated_at,
        };
        if !stopping.contains(&key) {
            continue;
        }
        let (first, released) = memory.gate_seen.get(&key).copied().unwrap_or((now, false));
        let end = first.saturating_add(crate::state::STOP_GATE_MS);
        if (!gate.passed || loaded < gate.withdrawn_at) && now < end {
            seen.insert(key.clone(), (first, released));
            held.insert(key);
            until = Some(until.map_or(end, |u| u.min(end)));
            continue;
        }
        if !released {
            let waited = now.saturating_sub(gate.withdrawn_ms);
            let how = if !gate.passed {
                "timed out here"
            } else if loaded < gate.withdrawn_at {
                "timed out on this machine's resolver"
            } else {
                "passed"
            };
            tracing::debug!(instance = %key.instance, waited_ms = waited, "stop gate {how}");
            if crate::probe::loud() {
                eprintln!(
                    "STOP_GATE instance={} waited_ms={waited} {how}",
                    key.instance
                );
            }
        }
        seen.insert(key, (first, true));
    }
    memory.gate_seen = seen;
    memory.held = held;
    until
}

/// One step for the executor.
#[derive(Clone, Debug, PartialEq)]
pub enum Action {
    /// Stop (run `on_drain` / `on_stop` hooks first when `graceful`) and remove. `key` is
    /// the allocation on the container's labels, when they parse.
    Remove {
        id: ContainerId,
        key: Option<AllocKey>,
        graceful: bool,
    },
    /// Create and start this allocation; the executor re-checks the view first.
    Start { key: AllocKey },
    /// Report a status change.
    Report(InstanceReport),
}

pub fn report(key: &AllocKey, status: InstanceStatus) -> InstanceReport {
    InstanceReport {
        instance: key.instance.clone(),
        generation: key.generation,
        allocated_at: key.allocated_at,
        status,
        message: None,
        removed: false,
        usage: None,
    }
}

/// The image a generation runs: the pod's image pinned to the allocation's digest. The tag
/// stays in the reference (`repo:tag@sha256:..`): Docker resolves it by the digest alone,
/// and `docker ps` and the container's `Config.Image` still show which tag the generation
/// runs (with `repo@sha256:..` both show only `repo`, so two generations look the same).
pub fn pinned_image(alloc: &ViewAllocation) -> ImageRef {
    let digest = &alloc.record.digest.0;
    if digest.starts_with("sha256:") {
        let named = alloc
            .pod
            .image
            .split_once('@')
            .map_or(alloc.pod.image.as_str(), |(named, _)| named);
        ImageRef(format!("{named}@{digest}"))
    } else {
        ImageRef(alloc.pod.image.clone())
    }
}

fn is_stateful(alloc: &ViewAllocation) -> bool {
    alloc.volumes.iter().any(Volume::is_persistent)
}

/// `boot_confirmed`: a voter confirmed this `view` since boot; stateful instances start only then.
pub fn plan(
    view: &View,
    observed: &[ContainerStatus],
    memory: &LocalMemory,
    boot_confirmed: bool,
    now: Millis,
) -> Vec<Action> {
    let active: BTreeMap<AllocKey, &ViewAllocation> = view
        .allocations
        .iter()
        .filter(|a| a.record.state == AllocationState::Active)
        .map(|a| (AllocKey::of(a), a))
        .filter(|(k, a)| !memory.expired.contains(k) && !super::view::expired(view, a, now))
        .collect();
    let stopping: BTreeSet<AllocKey> = view
        .allocations
        .iter()
        .filter(|a| a.record.state == AllocationState::Stopping)
        .map(AllocKey::of)
        .collect();

    // 1. Remove every container the view does not list as active (NoStopWithoutCommit:
    //    the view is committed state), and duplicates of a listed allocation (G08).
    //    Only workload containers have an allocation label.
    //    A container whose stop already runs ([`Stops`]) is left to it: one stop per container.
    //    A container its stop gate holds (decision 55) waits for the gate.
    //    Until a voter confirmed the view in this run, a container of an allocation newer
    //    than the view is left alone: it was started from a view `local.db` could not store
    //    (a full disk), and the first answer of a voter says whether it stays.
    let mut ordered: Vec<&ContainerStatus> = observed
        .iter()
        .filter(|c| c.labels.contains_key(labels::ALLOC))
        .filter(|c| !memory.stopping.contains(&c.id))
        .filter(|c| {
            c.state != ContainerState::Running
                || !AllocKey::of_container(c).is_some_and(|k| memory.held.contains(&k))
        })
        .collect();
    ordered.sort_by_key(|c| (c.state != ContainerState::Running, c.id.0.clone()));
    let mut kept: BTreeMap<AllocKey, &ContainerStatus> = BTreeMap::new();
    let mut actions = Vec::new();
    for c in ordered {
        let key = AllocKey::of_container(c);
        match key {
            Some(k) if active.contains_key(&k) && !kept.contains_key(&k) => {
                kept.insert(k, c);
            }
            Some(k) if !boot_confirmed && k.allocated_at > view.cursor => {}
            k => {
                let graceful = c.state == ContainerState::Running
                    && k.as_ref().is_some_and(|k| {
                        stopping.contains(k)
                            || memory.expired.contains(k)
                            || row(view, k).is_some_and(|a| super::view::expired(view, a, now))
                    });
                actions.push(Action::Remove {
                    id: c.id.clone(),
                    key: k,
                    graceful,
                });
            }
        }
    }
    if !actions.is_empty() {
        return actions;
    }

    // 2. A stopping allocation with no container left is reported removed (resent until a
    //    voter acknowledges it committed), unless its disk is still mounted here.
    for k in &stopping {
        if observed
            .iter()
            .any(|c| AllocKey::of_container(c).as_ref() == Some(k))
            || memory.unreleased.contains_key(k)
        {
            continue;
        }
        if memory.reported.get(k) != Some(&InstanceStatus::Stopped) {
            let mut r = report(k, InstanceStatus::Stopped);
            r.removed = true;
            actions.push(Action::Report(r));
        }
    }

    // 3. Start what is missing: each listed active allocation, independently. Those that mount
    //    a volume come last: a disk or a file server may take its time.
    let mut mounting = Vec::new();
    for (k, a) in &active {
        if memory.succeeded.contains(k) {
            continue;
        }
        if let Some(c) = kept.get(k) {
            // Docker pause leaves the process alive. Starting it again returns
            // 409 and can strand a restart receipt waiting for a new start.
            if matches!(c.state, ContainerState::Running | ContainerState::Paused)
                || memory.restarting.contains(&c.id)
            {
                continue;
            }
            if a.job.is_some() && c.state == ContainerState::Exited {
                // A finished job attempt is not restarted; its outcome is reported.
                let status = if c.exit_code == Some(0) {
                    InstanceStatus::Stopped
                } else {
                    InstanceStatus::Failed
                };
                if memory.reported.get(k) != Some(&status) {
                    let mut r = report(k, status);
                    r.message = Some(exit_report(c, 1));
                    actions.push(Action::Report(r));
                }
                continue;
            }
        }
        if a.pod.image.is_empty() {
            continue;
        }
        if memory.backoff.get(k).is_some_and(|(_, at)| *at > now) {
            continue;
        }
        // G07_NoConcurrentStatefulWriter: unconditional at every daemon start, not only after a
        // host boot. A running container is adopted above; a stopped stateful one is started
        // only once a voter confirmed its allocation in this run of the daemon.
        if is_stateful(a) && !boot_confirmed {
            continue;
        }
        // P7: a provisioned volume it mounts is not ready here yet; the pod says why.
        if let Some(why) = super::volumes::waiting_for(view, a) {
            let said = memory.reported.get(k) == Some(&InstanceStatus::Scheduled)
                && memory
                    .waits
                    .get(k)
                    .is_some_and(|m| m.as_deref() == Some(why.as_str()));
            if !said {
                let mut r = report(k, InstanceStatus::Scheduled);
                r.message = Some(why);
                actions.push(Action::Report(r));
            }
            continue;
        }
        let starts = match super::volumes::mounts_any(a) {
            true => &mut mounting,
            false => &mut actions,
        };
        starts.push(Action::Start { key: k.clone() });
    }
    actions.append(&mut mounting);
    actions
}

fn check_path(p: &str) -> crate::Result<()> {
    if !p.starts_with('/') || p.contains(':') || p.split('/').any(|c| c == "..") {
        return Err(Error::invalid(format!("invalid mount path {p:?}")));
    }
    Ok(())
}

/// Docker's longest container name ([`crate::docker::valid_name`]).
const CONTAINER_NAME_MAX: usize = 128;
/// A container's host name: Linux takes at most 64 bytes; keep it to one DNS label's 63.
const HOSTNAME_MAX: usize = 63;

/// `name` when it fits in `max` bytes; else its start and a hash of all of it,
/// `<start>-<16 hex of SHA-256(name)>`, so every valid app, cron and run id gets a short,
/// deterministic and distinct container name and host name (`nca-<app>-<cron>.<run>-<n>-g<g>`
/// of a 63-character app and cron id is 180 bytes; `<cron>.<run>-<n>` is 83). The
/// container's `nca.*` labels, not its name, identify its allocation.
fn fit_name(name: &str, max: usize) -> String {
    if name.len() <= max {
        return name.to_string();
    }
    let digest = aws_lc_rs::digest::digest(&aws_lc_rs::digest::SHA256, name.as_bytes());
    let hash = hex::encode(&digest.as_ref()[..8]);
    let mut keep = max.saturating_sub(hash.len() + 1);
    while !name.is_char_boundary(keep) {
        keep -= 1;
    }
    let start = name[..keep].trim_end_matches(['-', '.', '_']);
    format!("{start}-{hash}")
}

fn container_spec_with(
    view: &View,
    alloc: &ViewAllocation,
    secrets: &crate::state::secrets::WorkerSecrets,
    role: Env,
    cfg: &crate::NodeConfig,
    on_mount_failure: impl Fn(&VolumeBindingReceipt),
) -> crate::Result<ContainerSpec> {
    let rec = &alloc.record;
    let pod = &alloc.pod;
    let mut env = role;
    env.extend(alloc.app_env.clone());
    env.extend(pod.env.clone());
    if let Some(job) = &alloc.job {
        env.extend(job.job.env.clone());
    }
    env.extend(secrets.environment.clone());
    crate::contract::declarations::check_files(
        &pod.files,
        &pod.mounts
            .iter()
            .map(|m| m.path.as_str())
            .collect::<Vec<_>>(),
    )?;
    let mut files = BTreeMap::new();
    for (path, value) in &pod.files {
        let contents = match value {
            crate::contract::wire::EnvValue::Plain(text) => text,
            crate::contract::wire::EnvValue::Secret(binding) => secrets
                .files
                .get(&binding.secret)
                .ok_or_else(|| Error::unavailable("missing pinned file secret"))?,
        };
        files.insert(path.clone(), WorkloadFile(contents.clone()));
    }
    if alloc.job.is_none() {
        env.insert("NCA_SLOT".into(), rec.instance.ordinal.to_string());
    }

    let mut labels = Labels::new();
    labels.insert(labels::ALLOC.into(), rec.instance.to_string());
    labels.insert(labels::GENERATION.into(), rec.generation.to_string());
    labels.insert(labels::ALLOCATED_AT.into(), rec.allocated_at.to_string());
    labels.insert(
        labels::OP.into(),
        if alloc.job.is_some() {
            "job"
        } else {
            "instance"
        }
        .into(),
    );
    labels.insert(
        labels::LIFECYCLE.into(),
        serde_json::to_string(
            &pod.lifecycle
                .clone()
                .unwrap_or_else(|| default_lifecycle(cfg.stop_grace)),
        )?,
    );
    let bindings = super::volume_observer::bindings(view, alloc);
    if !bindings.is_empty() {
        labels.insert(
            super::volume_observer::LABEL.into(),
            serde_json::to_string(&bindings.values().collect::<Vec<_>>())?,
        );
    }

    let mut binds = Vec::new();
    let mut tmpfs = BTreeMap::new();
    for m in &pod.mounts {
        check_path(&m.path)?;
        let vol = alloc
            .volumes
            .iter()
            .find(|v| v.name == m.volume)
            .ok_or_else(|| Error::invalid(format!("volume {} is not defined", m.volume)))?;
        if vol.kind == VolumeType::Memory {
            let size = match &vol.size {
                Some(s) => parse_bytes(s)?,
                None => 64 << 20,
            };
            tmpfs.insert(m.path.clone(), size);
            continue;
        }
        // P7: a provisioned volume binds its mount (`volumes::prepare`), others a host path.
        let source = super::volumes::bind_source(cfg, view, alloc, vol).inspect_err(|_| {
            if let Some(binding) = bindings.get(&m.volume) {
                on_mount_failure(binding);
            }
        })?;
        binds.push(BindMount {
            source: source.to_string_lossy().into_owned(),
            target: m.path.clone(),
            read_only: m.read_only,
        });
    }

    let limits = pod.resources.as_ref();
    let cpu = cpu_limit(alloc);
    // A job's run, which is never ready, and a pod without a reservation, whose weight is
    // Docker's default, have their limit from the start.
    if alloc.job.is_none() && cpu > 0 && rec.cpu_milli > 0 {
        labels.insert(labels::CPU_LIMIT.into(), cpu.to_string());
    }
    let memory = match limits.and_then(|r| {
        r.limits
            .as_ref()
            .and_then(|l| l.memory.clone())
            .or_else(|| r.memory.clone())
    }) {
        Some(m) => parse_bytes(&m)?,
        None => rec.memory_bytes,
    };
    let gateway = view
        .record
        .block
        .trunc()
        .hosts()
        .next()
        .map(std::net::IpAddr::V4);

    Ok(ContainerSpec {
        name: fit_name(
            &rec.instance.container_name(rec.generation),
            CONTAINER_NAME_MAX,
        ),
        image: pinned_image(alloc),
        command: pod.command.clone(),
        args: pod.args.clone(),
        env,
        labels,
        hostname: fit_name(&rec.instance.name(), HOSTNAME_MAX),
        network: cfg.bridge_network.clone(),
        ip: Some(rec.ip),
        block: Some(view.record.block.trunc()),
        dns: gateway.into_iter().collect(),
        cpu_milli: cpu,
        memory_bytes: memory,
        // What the scheduler reserved for the allocation (`cpu`, `memory`).
        cpu_reserved_milli: rec.cpu_milli,
        memory_reserved_bytes: rec.memory_bytes,
        binds,
        files,
        tmpfs,
    })
}

/// Identity of a pull login, without the password: the registry and the user name
/// (`AWS` for every ECR login; a role login is its own scope).
#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord)]
struct RegistryScope {
    server: String,
    username: String,
    role: bool,
}

/// Where one pull's login comes from.
enum PullAuth {
    Anonymous,
    /// Handed over by a voter with the allocation's secrets.
    Delivered(RegistryAuth),
    /// Signed here with the instance role's keys.
    Role {
        server: String,
        region: Option<String>,
    },
}

/// Pulls `image`, which was missing, and records it as this machine's (image collection,
/// `super::images`).
async fn pull_with(
    ctx: super::MachineContext,
    record: AllocationRecord,
    image: ImageRef,
    auth: PullAuth,
) -> crate::Result<ImageDigest> {
    let pulled = pull_again_if_refused(ctx.clone(), record, image.clone(), auth).await;
    if pulled.is_ok() {
        super::images::record_pull(&ctx.local, &image);
    }
    pulled
}

/// Pulls `image`; when the registry refuses the login, drops the cached one and asks once
/// more (a voter for a delivered login, ECR for a role login).
async fn pull_again_if_refused(
    ctx: super::MachineContext,
    record: AllocationRecord,
    image: ImageRef,
    auth: PullAuth,
) -> crate::Result<ImageDigest> {
    let refused = |e: &Error| {
        matches!(
            e.code,
            crate::error::ErrorCode::Forbidden | crate::error::ErrorCode::Unauthenticated
        )
    };
    let first = match &auth {
        PullAuth::Anonymous => return ctx.runtime.pull(&image, None).await,
        PullAuth::Delivered(login) => ctx.runtime.pull(&image, Some(login)).await,
        PullAuth::Role { server, region } => {
            let login = ctx.ecr.with_role(server, region.as_deref()).await?;
            ctx.runtime.pull(&image, Some(&login)).await
        }
    };
    match first {
        Err(e) if refused(&e) => {}
        other => return other,
    }
    let login = match auth {
        PullAuth::Anonymous => None,
        PullAuth::Delivered(_) => {
            super::secrets::forget(&ctx, &record).await?;
            super::secrets::for_assignment(&ctx, &record)
                .await?
                .registry
                .map(|creds| RegistryAuth {
                    server: creds.server,
                    username: creds.username,
                    password: creds.password,
                })
        }
        PullAuth::Role { server, region } => {
            ctx.ecr.forget(&server);
            Some(ctx.ecr.with_role(&server, region.as_deref()).await?)
        }
    };
    ctx.runtime.pull(&image, login.as_ref()).await
}

#[derive(PartialEq, Eq, PartialOrd, Ord)]
struct PullKey {
    app: String,
    image: ImageRef,
    scope: Option<RegistryScope>,
}

impl PullKey {
    fn wanted(&self, view: &View, key: &AllocKey) -> bool {
        row(view, key).is_some_and(|alloc| {
            alloc.record.state == AllocationState::Active && pinned_image(alloc) == self.image
        })
    }
}

struct PendingPull {
    task: AbortHandle,
    requests: BTreeMap<AllocKey, ImageDigest>,
}

type PullOutcome = std::result::Result<(Id, crate::Result<ImageDigest>), JoinError>;

#[derive(Default)]
struct Pulls {
    workers: JoinSet<crate::Result<ImageDigest>>,
    pending: BTreeMap<PullKey, PendingPull>,
    last_admitted: Option<AllocKey>,
}

impl Pulls {
    fn retain_current(&mut self, view: &View) {
        self.pending.retain(|image, pending| {
            pending.requests.retain(|key, _| image.wanted(view, key));
            if pending.requests.is_empty() {
                pending.task.abort();
                return false;
            }
            true
        });
    }

    fn contains(&self, key: &AllocKey) -> bool {
        self.pending
            .values()
            .any(|pull| pull.requests.contains_key(key))
    }

    async fn request(
        &mut self,
        ctx: &super::MachineContext,
        memory: &mut LocalMemory,
        alloc: &ViewAllocation,
        key: &AllocKey,
        image: ImageRef,
    ) -> crate::Result<()> {
        let auth = match &alloc.image_auth {
            Some(ImageAuth::Login | ImageAuth::AwsKeys) => {
                match super::secrets::for_assignment(ctx, &alloc.record)
                    .await?
                    .registry
                {
                    Some(creds) => PullAuth::Delivered(RegistryAuth {
                        server: creds.server,
                        username: creds.username,
                        password: creds.password,
                    }),
                    None => PullAuth::Anonymous,
                }
            }
            Some(ImageAuth::AwsRole { region }) => PullAuth::Role {
                server: crate::scheduler::digest::image_host(&image.0).to_string(),
                region: region.clone(),
            },
            None => PullAuth::Anonymous,
        };
        let scope = match &auth {
            PullAuth::Anonymous => None,
            PullAuth::Delivered(login) => Some(RegistryScope {
                server: login.server.clone(),
                username: login.username.clone(),
                role: false,
            }),
            PullAuth::Role { server, .. } => Some(RegistryScope {
                server: server.clone(),
                username: "AWS".to_string(),
                role: true,
            }),
        };
        let pull = PullKey {
            app: key.instance.app.clone(),
            image,
            scope,
        };
        let digest = alloc.record.digest.clone();
        if let Some(pending) = self.pending.get_mut(&pull) {
            pending.requests.insert(key.clone(), digest);
        } else {
            if self.workers.len() >= MAX_ACTIVE_PULLS {
                // The next view, completion or periodic pass reconsiders this allocation.
                return Ok(());
            }
            let task = self.workers.spawn(pull_with(
                ctx.clone(),
                alloc.record.clone(),
                pull.image.clone(),
                auth,
            ));
            self.pending.insert(
                pull,
                PendingPull {
                    task,
                    requests: BTreeMap::from([(key.clone(), digest)]),
                },
            );
            self.last_admitted = Some(key.clone());
        }
        attempt_status(ctx, memory, alloc, key, InstanceStatus::PullingImage);
        Ok(())
    }

    fn complete(
        &mut self,
        ctx: &super::MachineContext,
        memory: &mut LocalMemory,
        outcome: PullOutcome,
    ) {
        let (id, result) = match outcome {
            Ok((id, result)) => (id, result),
            Err(error) => (
                error.id(),
                Err(Error::unavailable(format!(
                    "image pull worker stopped: {error}"
                ))),
            ),
        };
        // Only a few workers can be active. A cancelled request has already been removed.
        let Some(pull) = self
            .pending
            .extract_if(.., |_, pending| pending.task.id() == id)
            .next()
        else {
            return;
        };
        let Some(view) = ctx.view.current() else {
            return;
        };
        let (image, pending) = pull;
        for (key, digest) in pending.requests {
            if !image.wanted(&view, &key) {
                continue;
            }
            match &result {
                Ok(d) if !digest.0.starts_with("sha256:") || *d == digest => {
                    memory.prepared.insert(key, image.image.clone());
                }
                Ok(d) => start_failed(
                    ctx,
                    memory,
                    &key,
                    format!("pulled digest {d} differs from {digest}"),
                ),
                Err(e) => start_failed(ctx, memory, &key, format!("pull failed: {}", e.message)),
            }
        }
    }
}

/// Runs a lifecycle hook inside the container, bounded by `limit`. A failed hook is logged
/// and does not block the stop or the start.
async fn hook(
    ctx: &super::MachineContext,
    id: &ContainerId,
    name: &str,
    cmd: &Option<Vec<String>>,
    limit: Duration,
) {
    let Some(cmd) = cmd.as_ref().filter(|c| !c.is_empty()) else {
        return;
    };
    match tokio::time::timeout(limit, ctx.runtime.exec(id, cmd)).await {
        Ok(Ok(out)) if out.exit_code == 0 => {}
        Ok(Ok(out)) => tracing::warn!(hook = name, exit = out.exit_code, "hook failed"),
        Ok(Err(e)) => tracing::warn!(hook = name, "hook failed: {e}"),
        Err(_) => tracing::warn!(hook = name, "hook timed out"),
    }
}

/// The lifecycle of a pod whose spec sets none (a cron run attempt, a handler pod): no hooks,
/// and `grace` (`NodeConfig.stop_grace`, 30 s: SIGTERM, 30 s, SIGKILL) between SIGTERM and
/// SIGKILL.
fn default_lifecycle(grace: Duration) -> Lifecycle {
    Lifecycle {
        grace_period: format!("{}ms", grace.as_millis()),
        ..Lifecycle::default()
    }
}

/// The container's lifecycle label stays authoritative through redeploys. The
/// current allocation supplies the lifecycle before a container exists.
fn lifecycle_of(
    alloc: Option<&ViewAllocation>,
    container: Option<&ContainerStatus>,
    grace: Duration,
) -> (Lifecycle, Duration, Duration) {
    let spec = alloc.filter(|a| !a.pod.image.is_empty() || a.job.is_some());
    let lc = match container {
        Some(c) => c
            .labels
            .get(labels::LIFECYCLE)
            .and_then(|raw| serde_json::from_str(raw).ok()),
        None => spec.and_then(|a| a.pod.lifecycle.clone()),
    }
    .unwrap_or_else(|| default_lifecycle(grace));
    let grace = parse_duration(&lc.grace_period).unwrap_or(grace);
    let drain = parse_duration(&lc.drain_timeout).unwrap_or(Duration::from_secs(600));
    (lc, grace, drain)
}

fn set_backoff(ctx: &super::MachineContext, memory: &mut LocalMemory, k: &AllocKey) {
    let now = now_ms();
    let attempts = memory.backoff.get(k).map(|(n, _)| n + 1).unwrap_or(1);
    let min = ctx.cfg.start_backoff_min.as_millis() as i64;
    let max = ctx.cfg.start_backoff_max.as_millis() as i64;
    let delay = min
        .saturating_mul(1i64 << attempts.min(20).saturating_sub(1))
        .min(max);
    memory.backoff.insert(k.clone(), (attempts, now + delay));
}

fn send(ctx: &super::MachineContext, memory: &mut LocalMemory, r: InstanceReport) {
    let k = AllocKey {
        instance: r.instance.clone(),
        generation: r.generation,
        allocated_at: r.allocated_at,
    };
    if r.status == InstanceStatus::Scheduled {
        memory.waits.insert(k.clone(), r.message.clone());
    }
    memory.reported.insert(k, r.status);
    ctx.status.report(r);
}

fn start_failed(
    ctx: &super::MachineContext,
    memory: &mut LocalMemory,
    key: &AllocKey,
    message: String,
) {
    set_backoff(ctx, memory, key);
    let mut r = report(key, InstanceStatus::Failed);
    r.message = Some(message);
    send(ctx, memory, r);
}

/// Reports one exit of a pod's container (`Failed`, its exit code and how often it exited
/// since its allocation was listed here). Each exit is a distinct report, so a crash loop is
/// visible to the rollout ([`crate::state::rollout::exit_message`]). `by_itself`: it did not end
/// with the machine, with Docker, or while nobody looked.
fn report_exit(
    ctx: &super::MachineContext,
    memory: &mut LocalMemory,
    key: &AllocKey,
    c: &ContainerStatus,
    by_itself: bool,
) {
    let entry = memory.exits.entry(key.clone()).or_insert((0, 0));
    *entry = (
        entry.0.saturating_add(u32::from(by_itself)),
        c.started_at.unwrap_or(0),
    );
    let mut r = report(key, InstanceStatus::Failed);
    r.message = Some(match by_itself {
        true => exit_report(c, entry.0),
        false => crate::state::rollout::unwatched_message(&exit_report(c, 1)),
    });
    send(ctx, memory, r);
}

/// The message of a container's exit (`Pod.message`, a run's message): its exit code (read
/// back by [`crate::state::rollout::exit_code`]), whether the kernel's OOM killer ended it,
/// and how often it exited when more than once.
fn exit_report(c: &ContainerStatus, times: u32) -> String {
    let mut m = crate::state::rollout::exit_message(c.exit_code, 1);
    if c.oom_killed {
        m.push_str(" (OOM-killed: out of memory)");
    }
    if times > 1 {
        m.push_str(&format!(" ({times} exits)"));
    }
    m
}

fn attempt_status(
    ctx: &super::MachineContext,
    memory: &mut LocalMemory,
    alloc: &ViewAllocation,
    key: &AllocKey,
    status: InstanceStatus,
) {
    // PullingImage and Starting commit as Scheduled. Keep a failed allocation Failed while
    // retrying so a continued failure does not create another pod.failed event, and a pod
    // waiting for a volume to mount, or refused for its image's platform, pending with its
    // reason. Health or the job runner reports a successful start independently.
    if alloc.record.status != CommittedStatus::Failed
        && ctx
            .status
            .last(&key.instance, key.generation, key.allocated_at)
            .is_none_or(|last| {
                last.status != InstanceStatus::Failed
                    && !(last.status == InstanceStatus::Scheduled
                        && last.message.as_deref().is_some_and(|m| {
                            super::volumes::mount_failed(m)
                                || super::facts::PlatformMismatch::parse(m).is_some()
                        }))
            })
    {
        send(ctx, memory, report(key, status));
    }
}

fn current_start<'a>(
    view: &'a View,
    key: &AllocKey,
    image: &ImageRef,
) -> Option<&'a ViewAllocation> {
    row(view, key).filter(|alloc| {
        alloc.record.state == AllocationState::Active
            && !super::view::expired(view, alloc, now_ms())
            && pinned_image(alloc) == *image
    })
}

fn independent_start(view: &View, alloc: &ViewAllocation) -> bool {
    alloc.job.is_none()
        && !is_stateful(alloc)
        && alloc.pod.lifecycle.as_ref().is_none_or(|lc| {
            [&lc.on_start, &lc.on_drain, &lc.on_stop]
                .into_iter()
                .all(|hook| hook.as_ref().is_none_or(Vec::is_empty))
        })
        && !view.allocations.iter().any(|other| {
            other.record.instance == alloc.record.instance
                && (other.record.generation != alloc.record.generation
                    || other.record.allocated_at != alloc.record.allocated_at)
        })
}

/// Recheck the committed allocation before create and again before start. If the view
/// changes after create, a later pass removes a stale container or adopts a still-current
/// one by its exact labels. A name conflict never authorizes adopting a different key.
async fn create_and_start(
    ctx: &super::MachineContext,
    key: &AllocKey,
    image: &ImageRef,
    existing: Option<ContainerId>,
    require_independent: bool,
) -> crate::Result<Option<ContainerId>> {
    let Some(view) = ctx.view.current() else {
        return Ok(None);
    };
    let Some(alloc) = current_start(&view, key, image)
        .filter(|alloc| !require_independent || independent_start(&view, alloc))
    else {
        return Ok(None);
    };
    let is_pod = alloc.job.is_none();
    if is_pod && !ctx.status.has_start_room() {
        return Ok(None);
    }
    let (id, created) = match existing {
        Some(id) => (id, None),
        None => {
            // Never a container from an image of another platform than this machine's,
            // whatever the cluster believes (its registry may not have named one).
            if let Some(platform) = ctx.runtime.image_platform(image).await? {
                let machine = format!(
                    "linux/{}",
                    crate::scheduler::model::machine_architecture(&view.record.info)
                );
                if platform != machine {
                    let mismatch = super::facts::PlatformMismatch {
                        image: platform,
                        machine,
                    };
                    return Err(Error::conflict(mismatch.message()));
                }
            }
            // P8: a handler attempt always asks a voter, for its NCA_* variables; its secret
            // env is the handler's own, not the app's.
            let handler_run = alloc
                .job
                .as_ref()
                .is_some_and(|j| crate::state::handlers::is_handler_run_id(&j.run.0));
            let secrets = if handler_run || super::secrets::needs_delivery(alloc) {
                super::secrets::for_assignment(ctx, &alloc.record).await?
            } else {
                Default::default()
            };
            if !handler_run
                && alloc
                    .app_secrets
                    .keys()
                    .any(|variable| !secrets.environment.contains_key(variable))
            {
                return Err(Error::unavailable(
                    "the allocation has an application secret without a committed version",
                ));
            }
            // P7: mount (and format a blank) provisioned disk or export first, off the workers.
            super::volumes::prepare(ctx, &view, alloc).await?;
            // (1.2.6) Last of all that takes time: AWS's keys are only as good as their age.
            let role = match &alloc.job {
                Some(j) if handler_run && j.job.aws_role => {
                    let mut own = j.job.env.clone();
                    own.extend(secrets.environment.clone());
                    super::aws_role::environment(ctx.cfg.metadata_url.as_deref(), &j.job, &own)
                        .await
                }
                _ => Env::new(),
            };
            let spec = container_spec_with(&view, alloc, &secrets, role, &ctx.cfg, |binding| {
                super::volume_observer::failed(ctx, key, binding);
            })?;
            match ctx.runtime.create(&spec).await {
                Ok(id) => (id, Some(spec)),
                Err(e) if e.code == ErrorCode::Conflict => ctx
                    .runtime
                    .list()
                    .await?
                    .into_iter()
                    .find(|c| {
                        c.name == spec.name && AllocKey::of_container(c).as_ref() == Some(key)
                    })
                    .map(|c| (c.id, None))
                    .ok_or(e)?,
                Err(e) => return Err(e),
            }
        }
    };
    if !ctx.view.current().is_some_and(|view| {
        current_start(&view, key, image)
            .is_some_and(|alloc| !require_independent || independent_start(&view, alloc))
    }) {
        return Ok(None);
    }
    let id = match created {
        Some(spec) => ctx.runtime.start_new(&spec, id).await?,
        None => {
            if !super::start_occurrences::start_existing(ctx, key, &id, async {}).await? {
                return Ok(None);
            }
            id
        }
    };
    // Before anything else: a pod on Docker's network runs unguarded until its interface is
    // bound.
    ctx.net
        .guard_pods(&[(id.clone(), alloc.record.ip)], true)
        .await;
    if is_pod {
        let observed_at = now_ms();
        let started_at = ctx
            .runtime
            .last_start_identity(&id)
            .await
            .ok()
            .flatten()
            .map(|ns| ns / 1_000_000)
            .unwrap_or(observed_at);
        queue_start(ctx, key, started_at);
    }
    // After the start receipt is queued: a pod's `Ready` never reaches a voter before it.
    ctx.started.send_modify(|n| *n = n.wrapping_add(1));
    Ok(Some(id))
}

fn queue_start(ctx: &super::MachineContext, key: &AllocKey, started_at: Millis) -> bool {
    ctx.status.pod_started(
        PodStartReceipt {
            instance: key.instance.clone(),
            generation: key.generation,
            allocated_at: key.allocated_at,
        },
        started_at,
    )
}

/// Recover a start that succeeded before its receipt reached the local outbox. Only
/// containers with the exact current labels and their own runtime evidence qualify.
async fn recover_starts(
    ctx: &super::MachineContext,
    memory: &mut LocalMemory,
    observed: &[ContainerStatus],
    listed: &BTreeMap<AllocKey, &ViewAllocation>,
) {
    memory
        .observed_starts
        .retain(|key| listed.contains_key(key));
    let mut complete = true;
    for container in observed {
        let Some(key) = AllocKey::of_container(container) else {
            continue;
        };
        if memory.observed_starts.contains(&key) || container.state == ContainerState::Created {
            continue;
        }
        let Some(alloc) = listed.get(&key) else {
            continue;
        };
        if alloc.job.is_some() || alloc.record.status == CommittedStatus::Ready {
            memory.observed_starts.insert(key);
            continue;
        }
        match ctx.runtime.container_started(container).await {
            Ok(true) if queue_start(ctx, &key, container.started_at.unwrap_or_else(now_ms)) => {
                memory.observed_starts.insert(key);
            }
            Ok(false) => {}
            Ok(true) | Err(_) => complete = false,
        }
    }
    if complete {
        ctx.status.inspected_starts();
    }
}

fn record_start_error(
    ctx: &super::MachineContext,
    memory: &mut LocalMemory,
    key: &AllocKey,
    e: Error,
) {
    tracing::warn!(instance = %key.instance, generation = key.generation,
        "start failed: {}", e.message);
    // A volume of an app's pod that cannot be mounted here (yet) leaves the pod pending with
    // the reason, tried again under backoff, so it starts once the disk appears or mounts.
    // A rollout that never mounts still fails at its 10-minute deadline with this message
    // (`crate::reconciler::rollout::plan`). A run's attempt fails as before.
    // An image of another platform than this machine's waits the same way, with the platform
    // in its reason: the voters record it, and the pod leaves this machine.
    if (super::volumes::mount_failed(&e.message)
        || super::facts::PlatformMismatch::parse(&e.message).is_some())
        && !super::joblogs::is_job(&key.instance)
    {
        set_backoff(ctx, memory, key);
        let said = memory.reported.get(key) == Some(&InstanceStatus::Scheduled)
            && memory
                .waits
                .get(key)
                .is_some_and(|m| m.as_deref() == Some(e.message.as_str()));
        if !said {
            let mut r = report(key, InstanceStatus::Scheduled);
            r.message = Some(e.message);
            send(ctx, memory, r);
        }
        return;
    }
    start_failed(ctx, memory, key, format!("start failed: {}", e.message));
}

/// The pass owns these futures and drains at most four before listing or making any
/// further serial mutations. Distinct ordinals can run together. An ordinal with more
/// than one allocation row uses the serial path throughout a rolling replacement.
async fn start_cached_wave(
    ctx: &super::MachineContext,
    memory: &mut LocalMemory,
    pending: &mut Vec<(AllocKey, ImageRef)>,
) {
    if pending.is_empty() {
        return;
    }
    let Some(view) = ctx.view.current() else {
        pending.clear();
        return;
    };
    let mut starts = Vec::with_capacity(pending.len());
    for (key, image) in pending.drain(..) {
        if let Some(alloc) =
            current_start(&view, &key, &image).filter(|alloc| independent_start(&view, alloc))
        {
            attempt_status(ctx, memory, alloc, &key, InstanceStatus::Starting);
            starts.push(async move {
                let result = create_and_start(ctx, &key, &image, None, true).await;
                (key, result)
            });
        }
    }
    for (key, result) in futures_util::future::join_all(starts).await {
        if let Err(e) = result {
            record_start_error(ctx, memory, &key, e);
        }
    }
}

/// What the end of one container's stop needs: the allocation it reports on, its address, and
/// the guard that keeps a restart from racing the removal.
struct Stopping {
    task: Id,
    listed_stopping: Option<AllocKey>,
    /// The pod address, for dropping its neighbour entry once the container is gone.
    ip: Option<std::net::Ipv4Addr>,
    _guard: super::status::RestartLock,
}

/// What a stop task ends with: the container removed, and a disk of its slot that could not be
/// unmounted, if any.
type StopResult = crate::Result<Option<super::volumes::UnmountFailure>>;

/// The stops of this machine, one task per container: a container that waits out its grace
/// delays no other stop and no start on the machine, and a later pass never stops a container
/// whose stop already runs (`LocalMemory::stopping`).
#[derive(Default)]
struct Stops {
    tasks: JoinSet<(ContainerId, StopResult)>,
    running: BTreeMap<ContainerId, Stopping>,
}

/// When this machine began the stop grace of container `id` (`local.db` `stop_began`), if it
/// did before (a daemon restart in the middle of the stop).
fn stop_began(
    local: &crate::local::LocalHandle,
    id: &ContainerId,
) -> Option<(Millis, Option<Millis>)> {
    use rusqlite::OptionalExtension;
    let conn = local.conn.lock().ok()?;
    conn.query_row(
        "SELECT at, duration_ms FROM stop_began LEFT JOIN stop_grace USING(container) WHERE container = ?1",
        [&id.0],
        |r| Ok((r.get(0)?, r.get(1)?)),
    )
    .optional()
    .ok()
    .flatten()
}

fn record_stop_began(
    local: &crate::local::LocalHandle,
    id: &ContainerId,
    at: Millis,
    grace: Duration,
) {
    let Ok(mut conn) = local.conn.lock() else {
        return;
    };
    let mut record = || -> rusqlite::Result<()> {
        let tx = conn.transaction()?;
        tx.execute(
            "INSERT OR IGNORE INTO stop_began (container, at) VALUES (?1, ?2)",
            rusqlite::params![id.0, at],
        )?;
        tx.execute(
            "INSERT OR IGNORE INTO stop_grace(container,duration_ms) VALUES (?,?)",
            rusqlite::params![id.0, i64::try_from(grace.as_millis()).unwrap_or(i64::MAX)],
        )?;
        tx.commit()
    };
    if let Err(e) = record() {
        tracing::warn!(container = %id, "could not record stop deadline: {e}");
    }
}

/// Forgets the stop starts of containers that are gone (`keep` lists the ones still there).
fn forget_stop_began(local: &crate::local::LocalHandle, keep: &dyn Fn(&str) -> bool) {
    let Ok(conn) = local.conn.lock() else {
        return;
    };
    let ids: Vec<String> = conn
        .prepare_cached("SELECT container FROM stop_began")
        .and_then(|mut s| {
            s.query_map([], |r| r.get::<_, String>(0))
                .and_then(|rows| rows.collect())
        })
        .unwrap_or_default();
    for id in ids.iter().filter(|id| !keep(id)) {
        let _ = conn.execute("DELETE FROM stop_began WHERE container = ?1", [id]);
    }
}

/// One container's stop, in its own task: hooks, SIGTERM, SIGKILL once the grace is over,
/// removal, then the unmount of its slot's disk. The grace starts at SIGTERM; a stop that a
/// daemon restart interrupted goes on with what is left of its grace (no hook runs again).
async fn stop_container(
    ctx: &super::MachineContext,
    id: &ContainerId,
    key: Option<&AllocKey>,
    graceful: bool,
    running: bool,
    lifecycle: &(Lifecycle, Duration, Duration),
) -> StopResult {
    let (lc, grace, drain) = lifecycle;
    if running {
        let stop_grace = match stop_began(&ctx.local, id) {
            Some((at, original)) => {
                let spent = Duration::from_millis(u64::try_from(now_ms() - at).unwrap_or(0));
                // After a restart the allocation can have left the machine view. Use
                // the grace captured with the first signal, even for an orphan.
                original
                    .and_then(|ms| u64::try_from(ms).ok())
                    .map(Duration::from_millis)
                    .unwrap_or(*grace)
                    .saturating_sub(spent)
            }
            None => {
                if graceful {
                    hook(ctx, id, "on_drain", &lc.on_drain, *drain).await;
                    // Both hooks run before the signal. Preserve the full shutdown budget.
                    hook(ctx, id, "on_stop", &lc.on_stop, *grace).await;
                }
                record_stop_began(&ctx.local, id, now_ms(), *grace);
                *grace
            }
        };
        if let Err(e) = ctx.runtime.stop(id, stop_grace).await {
            if e.code != ErrorCode::NotFound {
                // Removal is forced. A transport failure does not prove that
                // the process exited or that Docker finished its grace period.
                return Err(e);
            }
        }
    }
    // A job attempt's log outlives its container (bounded; best effort, and its status
    // was reported before the allocation was released).
    if let Some(k) = key.filter(|k| super::joblogs::is_job(&k.instance)) {
        super::joblogs::capture(ctx.runtime.as_ref(), &ctx.cfg, id, &k.instance).await;
    }
    ctx.runtime.remove(id).await?;
    // P7: the slot's disk is unmounted before its stop is reported (the leader detaches
    // it only once the allocation left this machine).
    Ok(match key {
        Some(k) => super::volumes::release(&ctx.cfg, ctx.view.current().as_deref(), k)
            .await
            .err(),
        None => None,
    })
}

/// Starts the stop of each container `actions` removes, each in its own task ([`Stops`]).
/// Journals, guards and the `Draining` report stay serial, before the task starts. Returns
/// whether a stop started.
async fn begin_removals(
    ctx: &super::MachineContext,
    memory: &mut LocalMemory,
    volumes: &mut super::volume_observer::Observer,
    stops: &mut Stops,
    observed: &[ContainerStatus],
    actions: Vec<Action>,
) -> bool {
    let mut started = false;
    for action in actions {
        let Action::Remove { id, key, graceful } = action else {
            continue;
        };
        if stops.running.contains_key(&id) {
            continue;
        }
        // A newer view can clear or extend the budget or carry a new stop gate.
        // Re-plan against that view before acting on a local fallback.
        if let Some(key) = key.as_ref().filter(|k| memory.expired.contains(*k))
            && let Some(view) = ctx.view.current()
            && let Some(a) = row(&view, key)
            && (a.record.state == AllocationState::Stopping
                || !super::view::app_runtime(&view, &key.instance.app).is_some_and(|run| {
                    run.expires_at
                        .or_else(|| {
                            memory
                                .first_starts
                                .get(&key.instance.app)
                                .filter(|(id, _)| *id == run.activation)
                                .map(|(_, start)| start.saturating_add(run.max_runtime))
                        })
                        .is_some_and(|end| now_ms() >= end)
                }))
        {
            continue;
        }
        let guard = match super::start_occurrences::before_removal(ctx, &id).await {
            Ok(Some(guard)) => guard,
            Ok(None) => continue,
            Err(error) => {
                tracing::warn!(%error, "could not inspect restart before container removal");
                continue;
            }
        };
        let container = observed.iter().find(|c| c.id == id);
        if let Some(container) = container {
            if let Err(e) = volumes.before_removal(ctx, container).await {
                tracing::warn!(error = %e, "could not start volume removal journal");
                continue;
            }
        }
        let view = ctx.view.current();
        // The row on the container's own labels: hooks and grace come from it (or from the
        // container's label once the pod spec is gone), and a removal report names exactly
        // that allocation.
        let alloc = key
            .as_ref()
            .and_then(|k| view.as_ref().and_then(|v| row(v, k)).cloned());
        let running = container.is_some_and(|c| c.state == ContainerState::Running);
        let lifecycle = lifecycle_of(alloc.as_ref(), container, ctx.cfg.stop_grace);
        let listed_stopping = alloc
            .as_ref()
            .filter(|a| a.record.state == AllocationState::Stopping)
            .map(AllocKey::of);
        if graceful && running {
            if let Some(k) = &listed_stopping {
                send(ctx, memory, report(k, InstanceStatus::Draining));
            }
        }
        let ip = container
            .and_then(|c| c.ip)
            .or(alloc.as_ref().map(|a| a.record.ip));
        let task = {
            let (ctx, id) = (ctx.clone(), id.clone());
            stops.tasks.spawn(async move {
                let result =
                    stop_container(&ctx, &id, key.as_ref(), graceful, running, &lifecycle).await;
                (id, result)
            })
        };
        memory.stopping.insert(id.clone());
        stops.running.insert(
            id,
            Stopping {
                task: task.id(),
                listed_stopping,
                ip,
                _guard: guard,
            },
        );
        started = true;
    }
    started
}

/// The end of one container's stop: its removal is reported (or, with its disk still mounted,
/// held) and its address leaves the pod bridge's neighbour table (RES-007).
async fn finish_stop(
    ctx: &super::MachineContext,
    memory: &mut LocalMemory,
    volumes: &mut super::volume_observer::Observer,
    stops: &mut Stops,
    outcome: std::result::Result<(Id, (ContainerId, StopResult)), JoinError>,
) {
    let (id, result) = match outcome {
        Ok((_, done)) => done,
        Err(error) => {
            let task = error.id();
            let Some(id) = stops
                .running
                .iter()
                .find(|(_, s)| s.task == task)
                .map(|(id, _)| id.clone())
            else {
                return;
            };
            (
                id,
                Err(Error::unavailable(format!("the stop task ended: {error}"))),
            )
        }
    };
    memory.stopping.remove(&id);
    let Some(stop) = stops.running.remove(&id) else {
        return;
    };
    match result {
        Ok(unreleased) => {
            volumes.removed(ctx, &id.0);
            if let Some(k) = &stop.listed_stopping {
                match unreleased {
                    // Not confirmed while its disk is mounted: the allocation stays
                    // stopping, so the leader does not ask for the disk's detach.
                    Some(failure) => still_mounted(ctx, memory, k, failure),
                    None => {
                        let mut stopped = report(k, InstanceStatus::Stopped);
                        stopped.removed = true;
                        send(ctx, memory, stopped);
                    }
                }
            }
            // A removed pod leaves no neighbour entry for its address on the pod bridge.
            if let Some(ip) = stop.ip {
                if let Err(e) = ctx.net.forget_pod_addresses(&[ip]).await {
                    tracing::warn!("could not drop neighbour entries of removed pods: {e}");
                }
            }
        }
        Err(e) => tracing::warn!(container = %id, "remove failed: {e}"),
    }
}

/// The container of stopping allocation `k` is gone but a disk of its slot is still mounted:
/// remembered (its removal waits, [`plan`] step 2) and reported once per reason as a
/// `Stopping` report whose message the voters turn into the volume's status message.
fn still_mounted(
    ctx: &super::MachineContext,
    memory: &mut LocalMemory,
    k: &AllocKey,
    failure: super::volumes::UnmountFailure,
) {
    if memory.unreleased.get(k) == Some(&failure) {
        return;
    }
    let mut r = report(k, InstanceStatus::Stopping);
    r.message = Some(failure.message());
    memory.unreleased.insert(k.clone(), failure);
    send(ctx, memory, r);
}

/// Tries again to unmount the disks of the stopping allocations whose unmount failed; once
/// it succeeds [`plan`] reports the removal. An allocation no longer listed as stopping (a
/// forced detach fenced it, or its machine's rows were removed) is forgotten.
async fn retry_unmounts(ctx: &super::MachineContext, view: &View, memory: &mut LocalMemory) {
    let keys: Vec<AllocKey> = memory.unreleased.keys().cloned().collect();
    for k in keys {
        if row(view, &k).is_none_or(|a| a.record.state != AllocationState::Stopping) {
            memory.unreleased.remove(&k);
            continue;
        }
        match super::volumes::release(&ctx.cfg, Some(view), &k).await {
            Ok(()) => {
                memory.unreleased.remove(&k);
            }
            Err(failure) => still_mounted(ctx, memory, &k, failure),
        }
    }
}

/// Executes one pass. Returns true when the stop of a container started (the caller runs the
/// start half on a fresh listing right away; the stop goes on in its own task).
async fn execute(
    ctx: &super::MachineContext,
    memory: &mut LocalMemory,
    pulls: &mut Pulls,
    volumes: &mut super::volume_observer::Observer,
    stops: &mut Stops,
    observed: &[ContainerStatus],
    mut actions: Vec<Action>,
) -> bool {
    let mut removed_any = false;
    let mut cached_starts = Vec::with_capacity(MAX_CACHED_STARTS);
    // (1.2.2) Each start's image, held from its check until the end of the pass, after its
    // container was created: image collection does not remove it meanwhile.
    let mut images = Vec::new();
    // Preserve removal and report order and give saturated pull slots to the next eligible
    // keys after the last admission. The unchanged order within each group is deterministic.
    actions.sort_by_key(|action| match action {
        Action::Remove { .. } | Action::Report(_) => 0,
        Action::Start { key } if pulls.last_admitted.as_ref().is_some_and(|last| key <= last) => 2,
        Action::Start { .. } => 1,
    });
    let (removals, actions): (Vec<_>, Vec<_>) = actions
        .into_iter()
        .partition(|action| matches!(action, Action::Remove { .. }));
    if !removals.is_empty() {
        removed_any = begin_removals(ctx, memory, volumes, stops, observed, removals).await;
    }
    for action in actions {
        match action {
            // Removals ran above, before any report or start of this pass.
            Action::Remove { .. } => {}
            Action::Report(r) => send(ctx, memory, r),
            Action::Start { key } => {
                // Adopt the container on exactly these labels if one exists (G08, A16).
                let existing = observed
                    .iter()
                    .find(|c| AllocKey::of_container(c).as_ref() == Some(&key))
                    .map(|c| c.id.clone());
                let Some(view) = ctx.view.current() else {
                    continue;
                };
                let Some(alloc) =
                    row(&view, &key).filter(|a| a.record.state == AllocationState::Active)
                else {
                    continue;
                };
                let image = pinned_image(alloc);
                // Being removed right now: the next pass starts it (and pulls it again).
                let Some(hold) = ctx.images.hold(&image) else {
                    continue;
                };
                images.push(hold);
                if existing.is_none() && memory.prepared.remove(&key).as_ref() != Some(&image) {
                    if pulls.contains(&key) {
                        continue;
                    }
                    match ctx.runtime.image_present(&image).await {
                        Ok(true) => {}
                        Ok(false) => {
                            // Credentials and allocation identity may have changed during inspect.
                            if let Some(view) = ctx.view.current() {
                                if let Some(alloc) = row(&view, &key).filter(|a| {
                                    a.record.state == AllocationState::Active
                                        && pinned_image(a) == image
                                }) {
                                    if let Err(e) =
                                        pulls.request(ctx, memory, alloc, &key, image).await
                                    {
                                        start_failed(
                                            ctx,
                                            memory,
                                            &key,
                                            format!("pull failed: {}", e.message),
                                        );
                                    }
                                }
                            }
                            continue;
                        }
                        Err(e) => {
                            start_failed(
                                ctx,
                                memory,
                                &key,
                                format!("image inspect failed: {}", e.message),
                            );
                            continue;
                        }
                    }
                }
                // Only fresh, fully prepared instances with independent mutation go in a wave.
                if existing.is_none()
                    && ctx.view.current().is_some_and(|view| {
                        current_start(&view, &key, &image)
                            .is_some_and(|alloc| independent_start(&view, alloc))
                    })
                {
                    cached_starts.push((key, image));
                    if cached_starts.len() == MAX_CACHED_STARTS {
                        start_cached_wave(ctx, memory, &mut cached_starts).await;
                    }
                    continue;
                }
                start_cached_wave(ctx, memory, &mut cached_starts).await;
                // Re-read after image preparation and prior mutations by this pass.
                let Some(view) = ctx.view.current() else {
                    continue;
                };
                let Some(alloc) = current_start(&view, &key, &image) else {
                    continue;
                };
                attempt_status(ctx, memory, alloc, &key, InstanceStatus::Starting);
                let restarting = existing.is_some();
                match create_and_start(ctx, &key, &image, existing, false).await {
                    Ok(Some(id)) => {
                        // An adopted container that exits again is restarted under backoff.
                        if restarting {
                            set_backoff(ctx, memory, &key);
                        }
                        let (lc, _, _) = lifecycle_of(Some(alloc), None, ctx.cfg.stop_grace);
                        hook(ctx, &id, "on_start", &lc.on_start, Duration::from_secs(60)).await;
                        if alloc.job.is_some() {
                            send(ctx, memory, report(&key, InstanceStatus::Running));
                        }
                    }
                    Ok(None) => {}
                    Err(e) => record_start_error(ctx, memory, &key, e),
                }
            }
        }
    }
    start_cached_wave(ctx, memory, &mut cached_starts).await;
    drop(images);
    removed_any
}

/// Warm only images pinned to this controller by committed responder declarations.
/// The resolver is held by this controller task, never by a worker or in its view.
/// Re-read the declared image credentials on retry and keep response bodies out of the log.
pub(crate) async fn prepull(
    me: MachineId,
    view: super::view::ViewCache,
    local: crate::local::LocalHandle,
    resolver: std::sync::Arc<crate::scheduler::RuntimeResolver>,
    mut shutdown: tokio::sync::watch::Receiver<bool>,
) {
    use tokio::time::Instant;
    let mut changes = view.subscribe();
    let mut cached = BTreeSet::new();
    let mut retry = BTreeMap::new();
    loop {
        if *shutdown.borrow() {
            return;
        }
        let images = changes
            .borrow_and_update()
            .as_ref()
            .map(|v| v.prepull.clone())
            .unwrap_or_default();
        cached.retain(|i| images.contains(i));
        retry.retain(|i, _| images.contains(i));
        for image in images {
            if cached.contains(&image) || retry.get(&image).is_some_and(|t| *t > Instant::now()) {
                continue;
            }
            let warm = async {
                if resolver.rt.image_present(&image).await? {
                    return Ok::<_, Error>(true);
                }
                if !resolver.state.handler_images(me)?.contains(&image) {
                    return Ok(false);
                }
                let credentials = resolver.state.handler_image_credentials(&image)?;
                let auth = resolver.auth_for(&image.0, credentials.as_ref()).await?;
                resolver.rt.pull(&image, auth.as_ref()).await?;
                super::images::record_pull(&local, &image);
                Ok(true)
            };
            let result = tokio::select! {
                _ = shutdown.changed() => return,
                result = warm => result,
            };
            match result {
                Ok(true) => {
                    retry.remove(&image);
                    cached.insert(image);
                }
                Ok(false) => {}
                Err(error) => {
                    tracing::warn!(%image, code=?error.code, "responder image pre-pull failed; retrying in 30s");
                    retry.insert(image, Instant::now() + Duration::from_secs(30));
                }
            }
        }
        tokio::select! {
            _ = shutdown.changed() => return,
            r = changes.changed() => if r.is_err() { return; },
            _ = tokio::time::sleep(Duration::from_secs(5)) => {}
        }
    }
}

/// The most CPU the pod may use (`max_cpu`, else what it reserves); 0 = no limit.
pub(super) fn cpu_limit(alloc: &ViewAllocation) -> u64 {
    let resources = alloc.pod.resources.as_ref();
    resources
        .and_then(|r| r.limits.as_ref().and_then(|l| l.cpu).or(r.cpu))
        .map(cpu_milli)
        .unwrap_or(alloc.record.cpu_milli)
}

/// The CPU limit `c` was created without, once it is due: when its pod is ready, at the end of
/// its start-up tolerance, or when it exited, so that it starts without it once. The container
/// and the view say all of it: a daemon that was down in between sets it on its first pass.
fn due_cpu_limit(view: &View, c: &ContainerStatus, now: Millis) -> Option<u64> {
    let limit = c.missing_cpu_limit?;
    let starting = match c.state {
        ContainerState::Created => true,
        ContainerState::Running => AllocKey::of_container(c)
            .and_then(|k| row(view, &k))
            .filter(|a| a.record.status != CommittedStatus::Ready)
            .and_then(|a| a.pod.startup.as_ref())
            .zip(c.started_at)
            .is_some_and(|(check, started)| {
                (0..super::health::tolerance(check).as_millis() as Millis)
                    .contains(&(now - started))
            }),
        _ => false,
    };
    (!starting).then_some(limit)
}

/// Sets each CPU limit that is due, each in its own task: Docker takes as long for it as for a
/// small start. One that fails is tried again by the next pass.
fn limit_cpus(
    ctx: &super::MachineContext,
    limits: &mut JoinSet<ContainerId>,
    memory: &mut LocalMemory,
    view: &View,
    observed: &[ContainerStatus],
    now: Millis,
) {
    while let Some(done) = limits.try_join_next() {
        if let Ok(id) = done {
            memory.limiting.remove(&id);
        }
    }
    for c in observed {
        let Some(limit) = due_cpu_limit(view, c, now) else {
            continue;
        };
        if !memory.limiting.insert(c.id.clone()) {
            continue;
        }
        let (runtime, id) = (ctx.runtime.clone(), c.id.clone());
        limits.spawn(async move {
            if let Err(e) = runtime.limit_cpu(&id, limit).await
                && e.code != ErrorCode::NotFound
            {
                tracing::warn!(container = %id, "could not set the CPU limit: {e}");
            }
            id
        });
    }
}

/// The reconciler loop: on every view change, when a container ended or a network went, and every
/// `machine_reconcile_interval`.
pub async fn run(ctx: super::MachineContext, mut shutdown: tokio::sync::watch::Receiver<bool>) {
    let mut memory = LocalMemory {
        succeeded: ctx.status.succeeded_jobs(),
        ..LocalMemory::default()
    };
    let mut pulls = Pulls::default();
    let mut stops = Stops::default();
    let mut limits = JoinSet::new();
    let mut volumes = loop {
        match super::volume_observer::Observer::open(&ctx.local) {
            Ok(observer) => break observer,
            Err(e) => tracing::error!(error = %e, "could not read volume retirement journal"),
        }
        tokio::select! {
            _ = shutdown.changed() => return,
            _ = tokio::time::sleep(ctx.cfg.machine_reconcile_interval) => {}
        }
    };
    let mut views = ctx.view.subscribe();
    let mut loaded = ctx.status.subscribe_loaded();
    let mut ended = ctx.ended.subscribe();
    // Committed volume names of the views seen so far (persistent data collection).
    let mut seen_volumes = std::collections::BTreeSet::new();
    // `ctx.ended` at the last listing, `None` after one that failed: what exited since then did so
    // while Docker ran if that is the same now.
    let mut last_look: Option<u64> = None;
    loop {
        if *shutdown.borrow() || *ctx.gone.borrow() {
            return;
        }
        views.borrow_and_update();
        loaded.borrow_and_update();
        ended.borrow_and_update();
        let mut gate_until: Option<Millis> = None;
        while let Some(outcome) = stops.tasks.try_join_next_with_id() {
            finish_stop(&ctx, &mut memory, &mut volumes, &mut stops, outcome).await;
        }
        let mut again = false;
        // NoStopWithoutCommit: without a view nothing is removed or started. Whether a voter
        // confirmed the view belongs to the view of this pass: a voter's answer that arrives
        // during the pass says nothing about the older view the pass plans from.
        if let Some((view, confirmed)) = ctx.view.current_confirmed() {
            pulls.retain_current(&view);
            while let Some(outcome) = pulls.workers.try_join_next_with_id() {
                pulls.complete(&ctx, &mut memory, outcome);
            }
            // Before the listing: one that is started again meanwhile is listed as it was.
            memory.restarting = ctx.status.restarting();
            match ctx.runtime.list().await {
                Ok(observed) => {
                    let away = *ctx.ended.borrow();
                    let docker_ran = last_look.replace(away) == Some(away);
                    let mut machine_stops = None;
                    // (1.2.2) Guards for running pods that lack one (a daemon restart, an
                    // upgrade, a flushed table), and none for interfaces that are gone.
                    let block = view.record.block.trunc();
                    let running: Vec<_> = observed
                        .iter()
                        .filter(|c| c.state == ContainerState::Running)
                        .filter_map(|c| Some((c.id.clone(), c.ip?)))
                        .filter(|(_, ip)| block.contains(ip))
                        .collect();
                    ctx.net.guard_pods(&running, false).await;
                    let now = now_ms();
                    if let Err(error) = super::start_occurrences::recover(&ctx, &observed).await {
                        tracing::warn!(%error, "could not recover observed pod restarts");
                    }
                    limit_cpus(&ctx, &mut limits, &mut memory, &view, &observed, now);
                    volumes.reconcile(&ctx, &observed).await;
                    // A container that has run for a minute ends its start backoff.
                    for c in &observed {
                        if c.state == ContainerState::Running
                            && c.started_at.is_some_and(|t| now - t > 60_000)
                        {
                            if let Some(k) = AllocKey::of_container(c) {
                                memory.backoff.remove(&k);
                            }
                        }
                    }
                    let listed = view
                        .allocations
                        .iter()
                        .map(|a| (AllocKey::of(a), a))
                        .collect();
                    recover_starts(&ctx, &mut memory, &observed, &listed).await;
                    // (1.1.0, P3) A pod's container that exited is reported failed with its
                    // exit code at once, before its restart waits out any backoff: out of
                    // traffic, the reason on the pod, and a crash loop the rollout can see.
                    for c in observed
                        .iter()
                        .filter(|c| c.state == ContainerState::Exited)
                    {
                        if memory.restarting.contains(&c.id) {
                            continue;
                        }
                        let Some(k) = AllocKey::of_container(c) else {
                            continue;
                        };
                        let reported = memory.exits.get(&k).map(|&(_, started_at)| started_at);
                        if listed.get(&k).is_some_and(|a| {
                            a.job.is_none() && a.record.state == AllocationState::Active
                        }) && c.started_at.is_some()
                            && c.started_at != reported
                        {
                            // A machine that shuts down in order ends its containers first, and
                            // this daemon may see that for seconds.
                            if docker_ran && machine_stops.is_none() {
                                machine_stops = Some(crate::install::machine_stops().await);
                            }
                            let by_itself = docker_ran && machine_stops == Some(false);
                            report_exit(&ctx, &mut memory, &k, c, by_itself);
                        }
                    }
                    memory.backoff.retain(|k, _| listed.contains_key(k));
                    memory.reported.retain(|k, _| listed.contains_key(k));
                    memory.prepared.retain(|k, _| listed.contains_key(k));
                    memory.exits.retain(|k, _| listed.contains_key(k));
                    memory.waits.retain(|k, _| listed.contains_key(k));
                    retry_unmounts(&ctx, &view, &mut memory).await;
                    forget_stop_began(&ctx.local, &|id| observed.iter().any(|c| c.id.0 == id));
                    gate_until =
                        hold_for_gates(&view, &mut memory, ctx.status.loaded_view(), now_ms());
                    gate_until = gate_until
                        .into_iter()
                        .chain(reconcile_deadlines(
                            &view,
                            &observed,
                            &mut memory,
                            now,
                            ctx.cfg.machine_reconcile_interval,
                        ))
                        .min();
                    let actions = plan(&view, &observed, &memory, confirmed, now);
                    again = execute(
                        &ctx,
                        &mut memory,
                        &mut pulls,
                        &mut volumes,
                        &mut stops,
                        &observed,
                        actions,
                    )
                    .await;
                    if !again {
                        // The newest view: a start in this pass may have used a newer one
                        // than the pass began with, and its directories must not be taken
                        // for leftovers. Deleting data runs off the async workers.
                        let latest = ctx.view.current().unwrap_or(view);
                        let cfg = ctx.cfg.clone();
                        let mut names = std::mem::take(&mut seen_volumes);
                        match tokio::task::spawn_blocking(move || {
                            let result =
                                super::volumes::collect(&cfg, &latest, &observed, &mut names)
                                    .and_then(|()| {
                                        super::volumes::clean_local(&cfg, &latest, &observed)
                                    });
                            (result, names)
                        })
                        .await
                        {
                            Ok((result, names)) => {
                                seen_volumes = names;
                                match result {
                                    Ok(ids) => ctx.status.deleted_disks(ids),
                                    Err(e) => tracing::warn!("volume collection failed: {e}"),
                                }
                            }
                            Err(e) => tracing::warn!("volume collection stopped: {e}"),
                        }
                    }
                }
                Err(e) => {
                    // Docker may be restarting, and its containers with it.
                    last_look = None;
                    tracing::warn!("listing containers failed: {e}");
                }
            }
        }
        if again {
            continue;
        }
        let now = now_ms();
        let wait = memory
            .backoff
            .values()
            .map(|(_, at)| *at)
            .chain(gate_until)
            .filter_map(|at| (at > now).then(|| Duration::from_millis((at - now) as u64)))
            .min()
            .unwrap_or(ctx.cfg.machine_reconcile_interval)
            .min(ctx.cfg.machine_reconcile_interval);
        let gated = !memory.held.is_empty();
        tokio::select! {
            r = views.changed() => if r.is_err() { return },
            r = ended.changed() => if r.is_err() { return },
            // A held container is stopped as soon as this machine loads its withdrawal.
            r = loaded.changed(), if gated => if r.is_err() { return },
            _ = tokio::time::sleep(wait) => {}
            _ = shutdown.changed() => {}
            Some(outcome) = pulls.workers.join_next_with_id() => pulls.complete(&ctx, &mut memory, outcome),
            Some(outcome) = stops.tasks.join_next_with_id() => {
                finish_stop(&ctx, &mut memory, &mut volumes, &mut stops, outcome).await;
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn pod_with_files(app: &str, driver: Option<&str>) -> ViewAllocation {
        ViewAllocation {
            record: AllocationRecord {
                instance: InstanceId::new(app, "main", 0),
                machine: MachineId(1),
                generation: 1,
                state: AllocationState::Active,
                status: CommittedStatus::Ready,
                cpu_milli: 0,
                memory_bytes: 0,
                digest: ImageDigest("sha256:0".into()),
                ip: [10, 44, 1, 2].into(),
                changed_at: 1,
                allocated_at: 1,
            },
            app_env: Env::new(),
            app_secrets: BTreeMap::new(),
            pod: Pod {
                name: "main".into(),
                image: "web:1".into(),
                mounts: driver
                    .map(|_| Mount {
                        volume: "files".into(),
                        path: "/files".into(),
                        read_only: false,
                    })
                    .into_iter()
                    .collect(),
                ..Pod::default()
            },
            volumes: driver
                .map(|name| Volume {
                    name: "files".into(),
                    kind: VolumeType::Shared,
                    driver: StorageDriver {
                        name: name.into(),
                        config: BTreeMap::new(),
                    },
                    ..Volume::default()
                })
                .into_iter()
                .collect(),
            secret_versions: BTreeMap::new(),
            job: None,
            image_auth: None,
        }
    }

    #[test]
    fn a_pod_that_mounts_starts_last_and_only_when_its_volume_is_ready() {
        let mut view = super::super::view::tests::view(1, vec![]);
        view.allocations = vec![pod_with_files("a", Some("nfs")), pod_with_files("b", None)];
        let files = |state: &str| ViewVolume {
            volume_id: "v-1".into(),
            app: "a".into(),
            name: "files".into(),
            slot: None,
            kind: "shared".into(),
            backing: "external".into(),
            size_bytes: None,
            external_id: None,
            nfs: Some("files.internal:/a".into()),
            device: None,
            state: state.into(),
            machine: None,
            message: None,
            ebs_create: None,
            measure: false,
        };
        let starts = |view: &View| -> Vec<String> {
            plan(view, &[], &LocalMemory::default(), true, 0)
                .into_iter()
                .filter_map(|action| match action {
                    Action::Start { key } => Some(key.instance.app),
                    _ => None,
                })
                .collect()
        };
        view.provisioned_volumes = vec![files("available")];
        assert_eq!(starts(&view), ["b", "a"]);
        view.provisioned_volumes = vec![files("creating")];
        assert_eq!(starts(&view), ["b"]);
    }
}
