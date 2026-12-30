//! One watch per local execution, keyed by immutable id. A slow image pull
//! cannot block another box. Calls use the same authenticated transport as
//! the pod reconciler. Never print peer errors, guest replies or boot data.
mod activity;
mod network;
mod storage;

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
    pub(super) network: network::Network,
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
    ctx.sandboxes.network.sweep(&live).await
}

pub(super) async fn run(ctx: MachineContext, mut stop: watch::Receiver<bool>) {
    let mut views = ctx.view.subscribe();
    let mut actors: BTreeMap<String, watch::Sender<Assignment>> = BTreeMap::new();
    let mut first = true;
    let mut last_disks = None;
    loop {
        if *stop.borrow() || *ctx.sandboxes.fenced.read().await {
            return;
        }
        views.borrow_and_update();
        let wanted = ctx
            .view
            .current_confirmed()
            .filter(|(v, confirmed)| *confirmed && v.machine == ctx.me)
            .and_then(|(v, _)| assignments(&v).ok().map(|rows| (rows, v)));
        if let Some((rows, view)) = wanted {
            if first {
                if reap(&ctx, &rows).await.is_err() {
                    tokio::select! {
                        _ = stop.changed() => return,
                        _ = sleep(Duration::from_secs(1)) => continue,
                    }
                }
                first = false;
            }
            if let Some(snapshots) = view.extra.get("sandbox_disks")
                && last_disks.as_ref() != Some(snapshots)
            {
                if sandbox::sweep(&ctx.cfg.data_dir, snapshots).await.is_err() {
                    tracing::warn!("could not reclaim unused sandbox snapshots");
                } else {
                    last_disks = Some(snapshots.clone());
                }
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
                ) || (a.state == SandboxState::Asleep
                    && (a.evicting || (a.store && a.copied_at.is_none())))
            }) {
                let id = row.target.id.clone();
                let tx = if let Some(tx) = actors.remove(&id)
                    && !tx.is_closed()
                    && tx.borrow().target.incarnation == row.target.incarnation
                {
                    if tx.borrow().target != row.target || tx.borrow().store != row.store {
                        tx.send_replace(row);
                    }
                    tx
                } else {
                    let usage = Arc::new(activity::Activity::new(row.target.incarnation));
                    active.insert(id.clone(), usage.clone());
                    let (tx, rx) = watch::channel(row);
                    tokio::spawn(storage::periodic(ctx.clone(), rx.clone()));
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
    let mut last = None;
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
        // The operation runs again. Say why it does not finish, once per cause.
        let error = result.as_ref().err().map(|e| plain(&e.message));
        if error != last {
            if let Some(cause) = &error {
                tracing::warn!(sandbox = %row.target.id, %cause, "sandbox waits, will retry");
            }
            last = error;
        }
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
                        || !matches!(
                            message.report,
                            SandboxReport::Used { .. } | SandboxReport::Idle
                        )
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
    if a.state == SandboxState::Asleep && !a.evicting {
        return Ok(None);
    }
    let dir = &ctx.cfg.data_dir;
    // Neither an unconfirmed view nor a failed probe causes a running
    // sandbox to be booted again.
    let network = &ctx.sandboxes.network;
    if a.state == SandboxState::Running && a.task.is_none() {
        match sandbox::inspect(dir, &t.id, t.incarnation).await? {
            None => return failed(ctx, a, STOPPED).await,
            Some(vm) if network.ready(a) => return Ok(usage.observe(a, &vm).await),
            Some(_) => {}
        }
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
                a,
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
        SandboxState::Starting => match start(ctx, permit, view.clone()).await {
            Ok(report) => Ok(Some(report)),
            Err(why) => failed(ctx, a, why).await,
        },
        SandboxState::Removing | SandboxState::Asleep
            if s.state == SandboxState::Removing || s.evicting =>
        {
            sandbox::retire(dir, &t.id, t.incarnation, true).await?;
            network.close(t).await?;
            Ok(Some(SandboxReport::Removed))
        }
        SandboxState::Running => {
            if a.task.is_none() {
                let Some(vm) = sandbox::inspect(dir, &t.id, t.incarnation).await? else {
                    return failed(ctx, a, STOPPED).await;
                };
                // Reattach a surviving VM after a daemon restart. Its
                // namespace and trusted root survive the daemon too.
                network.prepare(ctx, &permit).await?;
                crate::net::sandboxes::enable(&t.id, t.incarnation).await?;
                return Ok(usage.observe(a, &vm).await);
            }
            match sandbox::run_task(dir, s).await? {
                Some(SandboxReport::Saved { size, .. }) if a.store => {
                    let report = storage::save(ctx, view, size).await;
                    Ok(Some(report))
                }
                Some(report) => {
                    if matches!(report, SandboxReport::Asleep) {
                        network.close(t).await?;
                    }
                    Ok(Some(report))
                }
                None => failed(ctx, a, STOPPED).await,
            }
        }
        _ => Ok(None),
    }
}

const STOPPED: &str = "the sandbox engine stopped";

async fn failed(
    ctx: &MachineContext,
    a: &Assignment,
    why: impl Into<String>,
) -> Result<Option<SandboxReport>> {
    let t = &a.target;
    let reason = why.into();
    tracing::warn!(sandbox = %t.id, %reason, "sandbox failed");
    let disk = sandbox::park(&ctx.cfg.data_dir, &t.id, t.incarnation).await?;
    ctx.sandboxes.network.close(t).await?;
    Ok(Some(SandboxReport::Failed { reason, disk }))
}

/// One line that fits the committed reason. A registry or a host command can
/// send any text.
fn plain(text: &str) -> String {
    let line: String = text
        .chars()
        .map(|c| if c.is_control() { ' ' } else { c })
        .take(500)
        .collect();
    line.trim().to_owned()
}

async fn start(
    ctx: &MachineContext,
    permit: Permit,
    view: watch::Receiver<Assignment>,
) -> std::result::Result<SandboxReport, String> {
    let recovered = if permit.remote {
        Some(storage::restore(ctx,&view,permit.record.spec.disk).await
            .map_err(|_| "sandbox disk recovery failed, check the bucket, controller role and disk space")?)
    } else {
        None
    };
    if view.has_changed().unwrap_or(true) || !ctx.sandboxes.fenced.try_read().is_ok_and(|f| !*f) {
        return Err("sandbox assignment ended during disk recovery".into());
    }
    let (link, proxy) = ctx
        .sandboxes
        .network
        .prepare(ctx, &permit)
        .await
        .map_err(|e| {
            let cause = plain(&e.message);
            format!("sandbox network unavailable: {cause}. Check bridge, nftables and TAP support")
        })?;
    let Permit {
        record: s,
        values,
        image_auth,
        ..
    } = permit;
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
        id: s.id.clone(),
        incarnation: s.incarnation,
        hostname: s.name.clone(),
        cpu: s.spec.cpu,
        memory_bytes: s.spec.memory,
        disk_bytes: s.spec.disk,
        image: s.spec.image.clone(),
    };
    let worker = ctx.sandboxes.clone();
    let options = sandbox::BootOptions {
        recovered,
        env: values.environment,
        network: Some(link),
        proxy: Some(proxy),
        setup_key: Some(ctx.secret_cache_key.clone()),
        setup_current: Some(Box::new(move || {
            matches!(view.has_changed(), Ok(false))
                && worker.fenced.try_read().is_ok_and(|fenced| !*fenced)
        })),
    };
    let ip = options.network.as_ref().map(|n| n.ip);
    let restarted = sandbox::launch(&ctx.cfg, spec, login, options, s, values.files)
        .await
        .map_err(|e| match e.kind() {
            std::io::ErrorKind::InvalidInput => {
                "sandbox setup failed, check the script and its inputs".to_owned()
            }
            _ => format!("sandbox did not start: {}", plain(&e.to_string())),
        })?;
    Ok(SandboxReport::Running { ip, restarted })
}
