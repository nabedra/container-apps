//! One watch per local execution, keyed by immutable id. A slow image pull
//! cannot block another box. Calls use the same authenticated transport as
//! the pod reconciler. Never print peer errors, guest replies or boot data.
mod activity;

use super::MachineContext;
use crate::api::peer::{SANDBOX_ASSIGNMENT, SANDBOX_REPORT};
use crate::sandbox::{self, Vm};
use crate::state::sandboxes::worker::{Assignment, Permit, Report, Target, assignments};
use crate::types::*;
use crate::{Error, ErrorCode, Result};
pub(super) use activity::counters;
pub use activity::{Session, session};
use serde::de::DeserializeOwned;
use std::collections::BTreeMap;
use std::sync::{Arc, Mutex};
use std::time::Duration;
use tokio::sync::{RwLock, watch};
use tokio::time::{sleep, timeout};

#[derive(Default)]
pub(crate) struct Worker {
    // Writers wait for every in-flight operation before fencing local units.
    fenced: RwLock<bool>,
    active: Mutex<BTreeMap<String, Arc<activity::Activity>>>,
}

pub(super) async fn fence(ctx: &MachineContext) {
    *ctx.sandboxes.fenced.write().await = true;
    while reap(ctx, &[]).await.is_err() {
        tracing::warn!("could not stop all local sandbox units, retrying");
        sleep(Duration::from_secs(1)).await;
    }
}

/// A boot-confirmed view accounts for units left alive across an update.
/// Keep the disk of a stale writer until explicitly authorized to erase it.
async fn reap(ctx: &MachineContext, wanted: &[Assignment]) -> Result<()> {
    let dir = &ctx.cfg.data_dir;
    let live: BTreeMap<_, _> = wanted
        .iter()
        .filter(|a| a.cpu_milli != 0)
        .map(|a| (a.target.id.as_str(), a.target.incarnation))
        .collect();
    let mut failed = false;
    for (id, incarnation) in sandbox::local_units(dir).await? {
        if live.get(id.as_str()) != Some(&incarnation)
            && sandbox::retire(dir, &id, incarnation, false).await.is_err()
        {
            failed = true;
        }
    }
    if failed {
        return Err(Error::unavailable("sandbox retirement incomplete"));
    }
    Ok(())
}

pub(super) async fn run(ctx: MachineContext, mut stop: watch::Receiver<bool>) {
    let mut views = ctx.view.subscribe();
    let mut actors: BTreeMap<String, watch::Sender<Assignment>> = BTreeMap::new();
    let mut first = true;
    loop {
        if *stop.borrow() || *ctx.sandboxes.fenced.read().await {
            return;
        }
        views.borrow_and_update();
        let wanted = ctx
            .view
            .current_confirmed()
            .filter(|(v, confirmed)| *confirmed && v.machine == ctx.me)
            .and_then(|(v, _)| assignments(&v).ok());
        if let Some(rows) = wanted {
            if first {
                if reap(&ctx, &rows).await.is_err() {
                    tokio::select! {
                        _ = stop.changed() => return,
                        _ = sleep(Duration::from_secs(1)) => continue,
                    }
                }
                first = false;
            }
            let mut next = BTreeMap::new();
            let mut active = ctx
                .sandboxes
                .active
                .lock()
                .unwrap_or_else(|e| e.into_inner());
            for row in rows.into_iter().filter(|a| {
                matches!(
                    a.state,
                    SandboxState::Starting | SandboxState::Running | SandboxState::Removing
                )
            }) {
                let id = row.target.id.clone();
                let tx = if let Some(tx) = actors.remove(&id)
                    && !tx.is_closed()
                    && tx.borrow().target.incarnation == row.target.incarnation
                {
                    if tx.borrow().target != row.target {
                        tx.send_replace(row);
                    }
                    tx
                } else {
                    let usage = Arc::new(activity::Activity::new(row.target.incarnation));
                    active.insert(id.clone(), usage.clone());
                    let (tx, rx) = watch::channel(row);
                    tokio::spawn(worker(ctx.clone(), rx, usage));
                    tx
                };
                next.insert(id, tx);
            }
            active.retain(|id, _| next.contains_key(id));
            actors = next;
        }
        tokio::select! {
            _ = stop.changed() => return,
            r = views.changed() => if r.is_err() {return},
            _ = sleep(Duration::from_secs(15)), if !actors.is_empty() => {}
        }
    }
}

async fn peer_call<T: DeserializeOwned>(
    ctx: &MachineContext,
    path: &str,
    data: &impl serde::Serialize,
) -> Result<T> {
    let body = serde_json::to_value(data)?;
    let mut voters = super::voters(ctx);
    let sender = ctx.view.answered_by();
    voters.sort_by_key(|addr| Some(*addr) != sender);
    for addr in voters {
        let client = super::peer_client(ctx, addr);
        let call = client.request("POST", path, Some(&body), &[]);
        match timeout(ctx.cfg.propose_timeout, call).await {
            Ok(Ok(reply)) => return Ok(reply),
            Ok(Err(e)) if matches!(e.code, ErrorCode::Invalid | ErrorCode::Gone) => return Err(e),
            _ => {}
        }
    }
    Err(Error::unavailable("waiting for a sandbox controller"))
}

async fn worker(
    ctx: MachineContext,
    mut view: watch::Receiver<Assignment>,
    usage: Arc<activity::Activity>,
) {
    'next: loop {
        let row = view.borrow_and_update().clone();
        if view.has_changed().is_err() {
            return;
        }
        let guard = ctx.sandboxes.fenced.read().await;
        if *guard {
            return;
        }
        let result = reconcile(&ctx, &row, &usage, &view).await;
        drop(guard);
        // Keep the result of a completed operation through a lost response.
        // Never repeat a save or resize merely because its acknowledgement failed.
        if let Ok(Some(report)) = result {
            let message = Report {
                target: row.target.clone(),
                report,
            };
            loop {
                if view.has_changed().unwrap_or(true) {
                    break;
                }
                if let Ok(applied) = peer_call::<bool>(&ctx, SANDBOX_REPORT, &message).await {
                    if applied
                        || !matches!(message.report, SandboxReport::Used | SandboxReport::Idle)
                    {
                        if view.changed().await.is_err() {
                            return;
                        }
                        continue 'next;
                    }
                    break;
                }
                tokio::select! {
                    r = view.changed() => if r.is_err(){return} else {continue 'next},
                    _ = sleep(Duration::from_secs(1)) => {}
                }
            }
        }
        if view.has_changed().unwrap_or(true) {
            continue;
        }
        tokio::select! {
            r = view.changed() => if r.is_err() {return},
            _ = sleep(Duration::from_secs(1)) => {}
        }
    }
}

async fn reconcile(
    ctx: &MachineContext,
    a: &Assignment,
    usage: &activity::Activity,
    view: &watch::Receiver<Assignment>,
) -> Result<Option<SandboxReport>> {
    let t = &a.target;
    let dir = &ctx.cfg.data_dir;
    // Inspect is read-only. Neither an unconfirmed view nor a failed probe
    // causes a running sandbox to be booted again.
    if a.state == SandboxState::Running && a.task.is_none() {
        return match sandbox::inspect(dir, &t.id, t.incarnation).await? {
            Some(vm) => Ok(usage.observe(a, &vm).await),
            None => failed(ctx, t, "the sandbox engine stopped").await,
        };
    }
    if a.state == SandboxState::Starting && crate::update::sandbox::ready(dir).is_err() {
        return Ok(None);
    }
    let permit = match peer_call::<Option<Permit>>(ctx, SANDBOX_ASSIGNMENT, t).await {
        Ok(Some(permit)) => permit,
        Ok(None) => return Ok(None),
        Err(e) if e.code == ErrorCode::Invalid && a.state == SandboxState::Starting => {
            return failed(
                ctx,
                t,
                "check sandbox secret permissions, destination restrictions and registry login",
            )
            .await;
        }
        Err(e) => return Err(e),
    };
    let s = &permit.record;
    if view.has_changed().unwrap_or(true)
        || s.machine != Some(ctx.me)
        || s.id != t.id
        || s.incarnation != t.incarnation
        || s.version != t.version
        || s.state != a.state
    {
        return Ok(None);
    }
    match s.state {
        SandboxState::Starting => match start(ctx, permit).await {
            Ok(report) => Ok(Some(report)),
            Err(why) => failed(ctx, t, why).await,
        },
        SandboxState::Removing => {
            sandbox::retire(dir, &t.id, t.incarnation, true).await?;
            Ok(Some(SandboxReport::Removed))
        }
        SandboxState::Running => match sandbox::inspect(dir, &t.id, t.incarnation).await? {
            Some(vm) => Ok(Some(task(ctx, &vm, s).await)),
            None => failed(ctx, t, "the sandbox engine stopped").await,
        },
        _ => Ok(None),
    }
}

async fn failed(
    ctx: &MachineContext,
    t: &Target,
    why: &'static str,
) -> Result<Option<SandboxReport>> {
    sandbox::retire(&ctx.cfg.data_dir, &t.id, t.incarnation, false).await?;
    Ok(Some(SandboxReport::Failed { reason: why.into() }))
}

async fn start(
    ctx: &MachineContext,
    permit: Permit,
) -> std::result::Result<SandboxReport, &'static str> {
    let Permit {
        record: s,
        values,
        image_auth,
    } = permit;
    // WP5 replaces these branches with a disk or memory restore. A failed
    // restore must never silently turn into a fresh image.
    if s.fork_of.is_some() {
        return Err("sandbox fork is unavailable on this machine");
    }
    if s.snapshot_id.is_some() {
        return Err("sandbox snapshot restore is unavailable on this machine");
    }
    if s.incarnation > 1 {
        return Err("sandbox wake is unavailable on this machine");
    }
    if s.spec.setup.is_some() {
        return Err("sandbox setup is unavailable on this machine");
    }
    let login = match image_auth {
        None => None,
        Some(ImageAuth::AwsRole { region }) => {
            let host = crate::scheduler::digest::image_host(
                s.spec.image.as_deref().ok_or("missing registry image")?,
            );
            Some(
                ctx.ecr
                    .with_role(host, region.as_deref())
                    .await
                    .map_err(|_| "check the machine's ECR permissions")?,
            )
        }
        Some(ImageAuth::Login | ImageAuth::AwsKeys) => {
            let auth = values
                .registry
                .ok_or("check the sandbox image credentials")?;
            Some(RegistryAuth {
                server: auth.server,
                username: auth.username,
                password: auth.password,
            })
        }
    };
    let spec = sandbox::Spec {
        id: s.id,
        incarnation: s.incarnation,
        hostname: s.name,
        cpu: s.spec.cpu,
        memory_bytes: s.spec.memory,
        disk_bytes: s.spec.disk,
        image: s.spec.image,
    };
    // WP6 must install policy before handing a NIC to the engine.
    let options = sandbox::BootOptions {
        env: values.environment,
        network: None,
    };
    let vm = sandbox::start_with(&ctx.cfg, spec, login, options)
        .await
        .map_err(
            |_| "sandbox did not start, check the image, credentials, disk size and runtime",
        )?;
    seed(&vm, values.files).await?;
    Ok(SandboxReport::Running {
        ip: None,
        restarted: false,
    })
}

async fn seed(vm: &Vm, files: BTreeMap<String, String>) -> std::result::Result<(), &'static str> {
    for (path, value) in files {
        vm.put_file(&path, value.as_bytes())
            .await
            .map_err(|_| "sandbox file delivery failed, check the guest paths and disk space")?;
    }
    Ok(())
}

async fn task(_ctx: &MachineContext, _vm: &Vm, s: &SandboxRecord) -> SandboxReport {
    // WP5: acknowledge only after the operation is durable. TaskFailed is
    // valid here because we have inspected the original VM and changed nothing.
    let why = match s.task {
        Some(SandboxTask::Sleep) => "sandbox sleep is unavailable on this machine",
        Some(SandboxTask::Resize { .. }) => "sandbox resize is unavailable on this machine",
        Some(SandboxTask::Save { .. }) => "sandbox save is unavailable on this machine",
        None => "no sandbox task assigned",
    };
    SandboxReport::TaskFailed { reason: why.into() }
}
