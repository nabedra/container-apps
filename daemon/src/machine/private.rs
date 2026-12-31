//! The caller's bridge holds one TCP stream while a sleeping private
//! service starts. No application bytes are read until a ready backend is
//! connected. Once forwarding starts, neither half is retried or replayed.

use super::{MachineContext, route_activity, wake::WAKE_WAIT};
use crate::net::{
    gateway,
    service::{self, Flow, Policy},
};
use crate::types::*;
use std::collections::BTreeMap;
use std::io;
use std::net::{Ipv4Addr, SocketAddr, SocketAddrV4};
use std::sync::{Arc, Mutex};
use std::time::Duration;
use tokio::net::{TcpListener, TcpSocket, TcpStream};
use tokio::sync::{Notify, watch};

type Routes = watch::Receiver<Arc<Policy>>;

#[derive(Default)]
pub(super) struct Relay {
    listener: Option<u16>,
    routes: Option<watch::Sender<Arc<Policy>>>,
}

impl Relay {
    /// Bind an unused port on the bridge only. The policy redirects to
    /// that port in the same transaction that installs its access rules.
    pub(super) async fn publish(
        &mut self,
        ctx: &MachineContext,
        block: Ipv4Net,
        mut policy: Policy,
    ) -> io::Result<Arc<Policy>> {
        ctx.sandboxes.network.listen(block, &mut policy).await?;
        if self.routes.is_none() && !policy.grants.is_empty() {
            let (tx, rx) = watch::channel(Arc::default());
            let activity = Arc::<Activity>::default();
            if ctx.cfg.dns_port != 0 {
                let listener = TcpListener::bind((gateway(block), 0)).await?;
                self.listener = Some(listener.local_addr()?.port());
                tokio::spawn(serve(ctx.clone(), rx.clone(), listener, activity.clone()));
            }
            tokio::spawn(report(ctx.clone(), rx, activity));
            self.routes = Some(tx);
        }
        policy.listener = self.listener;
        let policy = Arc::new(policy);
        if let Some(tx) = &self.routes {
            tx.send_replace(policy.clone());
        }
        Ok(policy)
    }
}

#[derive(Default)]
struct Activity {
    // app -> (open streams, last close)
    calls: Mutex<BTreeMap<String, (usize, Millis)>>,
    changed: Notify,
}

struct Active(Arc<Activity>, String);

impl Active {
    fn new(activity: Arc<Activity>, app: &str) -> Self {
        {
            let mut calls = activity.calls.lock().unwrap_or_else(|e| e.into_inner());
            let (open, _) = calls.entry(app.to_owned()).or_default();
            *open += 1;
            if *open == 1 {
                activity.changed.notify_one();
            }
        }
        Self(activity, app.to_owned())
    }
}

impl Drop for Active {
    fn drop(&mut self) {
        let mut calls = self.0.calls.lock().unwrap_or_else(|e| e.into_inner());
        if let Some((open, at)) = calls.get_mut(&self.1) {
            *open -= 1;
            *at = now_ms();
            if *open == 0 {
                self.0.changed.notify_one();
            }
        }
    }
}

async fn report(ctx: MachineContext, mut routes: Routes, activity: Arc<Activity>) {
    let mut timer = tokio::time::interval(ctx.cfg.autoscale_interval.min(Duration::from_secs(5)));
    timer.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
    loop {
        tokio::select! {
            _ = timer.tick() => {}
            _ = activity.changed.notified() => {}
            changed = routes.changed() => {
                if changed.is_err() { return; }
                continue;
            }
        }
        let mut samples: BTreeMap<_, _> = routes
            .borrow()
            .grants
            .values()
            .map(|grant| (grant.app.clone(), 0))
            .collect();
        let now = now_ms();
        let mut private_open = Vec::new();
        {
            let mut calls = activity.calls.lock().unwrap_or_else(|e| e.into_inner());
            calls.retain(|app, (open, at)| {
                // A revocation or a move can remove the last grant while
                // the stream closes. Report its actual close time for a
                // full freshness window even after it leaves the view.
                if *open == 0 && !samples.contains_key(app) && now.saturating_sub(*at) > 15_000 {
                    return false;
                }
                let sample = samples.entry(app.clone()).or_default();
                if *open != 0 {
                    private_open.push(app.clone());
                }
                *sample = if *open != 0 { now } else { *at };
                true
            });
        }
        if !samples.is_empty() {
            route_activity::tell_voters(
                &ctx,
                &StatusReport {
                    private_activity: samples.into_iter().collect(),
                    private_open,
                    ..StatusReport::of(ctx.me)
                },
            )
            .await;
        }
    }
}

async fn serve(
    ctx: MachineContext,
    mut routes: Routes,
    listener: TcpListener,
    activity: Arc<Activity>,
) {
    let mut order = 0usize;
    loop {
        let incoming = tokio::select! {
            r = listener.accept() => r,
            changed = routes.changed() => {
                if changed.is_err() { return; }
                continue;
            }
        };
        let (client, remote) = match incoming {
            Ok((client, SocketAddr::V4(addr))) => (client, *addr.ip()),
            Ok(_) => continue,
            Err(e) => {
                tracing::warn!(error = %e, "private listener accept failed");
                tokio::time::sleep(Duration::from_millis(100)).await;
                continue;
            }
        };
        let Some(destination) = original_destination(&client) else {
            continue;
        };
        let key = (remote, destination);
        let policy = routes.borrow().clone();
        let Some(grant) = policy.grants.get(&key) else {
            continue;
        };
        if grant.expires_at.is_some_and(|end| end <= now_ms()) {
            continue;
        }
        let source = grant.source.clone();
        let active = Active::new(activity.clone(), &grant.app);
        order = order.wrapping_add(1);
        tokio::spawn(forward(
            ctx.clone(),
            routes.clone(),
            key,
            source,
            client,
            order,
            active,
        ));
    }
}

async fn forward(
    ctx: MachineContext,
    routes: Routes,
    key: Flow,
    source: PrivateWake,
    mut client: TcpStream,
    order: usize,
    active: Active,
) {
    let relay = async {
        let connect = upstream(&ctx, routes.clone(), key, &source, order);
        if let Ok(Some(mut backend)) = tokio::time::timeout(WAKE_WAIT, connect).await {
            let _ = backend.set_nodelay(true);
            let _ = client.set_nodelay(true);
            let _ = tokio::io::copy_bidirectional(&mut client, &mut backend).await;
        }
    };
    tokio::select! {
        biased;
        _ = revoked(routes.clone(), key, &source) => {}
        _ = relay => {}
    }
    drop(active);
}

/// Recheck established and pending streams, including source address
/// reuse. Closing the feed on machine shutdown also ends its streams.
async fn revoked(mut routes: Routes, key: Flow, source: &PrivateWake) {
    loop {
        let expiry = {
            let policy = routes.borrow_and_update();
            let Some(grant) = policy.grants.get(&key).filter(|g| g.source == *source) else {
                return;
            };
            grant.expires_at
        };
        if let Some(end) = expiry {
            let Ok(ms) = u64::try_from(end.saturating_sub(now_ms())) else {
                return;
            };
            if !matches!(
                tokio::time::timeout(Duration::from_millis(ms), routes.changed()).await,
                Ok(Ok(()))
            ) {
                return;
            }
        } else if routes.changed().await.is_err() {
            return;
        }
    }
}

async fn upstream(
    ctx: &MachineContext,
    mut routes: Routes,
    key: Flow,
    source: &PrivateWake,
    mut order: usize,
) -> Option<TcpStream> {
    let mut asked = false;
    loop {
        let policy = routes.borrow_and_update().clone();
        let grant = policy.grants.get(&key).filter(|g| g.source == *source)?;
        let ready = &grant.ready;
        if ready.is_empty() {
            if !asked {
                let result = ctx
                    .wake
                    .request(ctx, &grant.app, Some(source.clone()))
                    .await?;
                if !matches!(
                    result,
                    WakeResult::Started | WakeResult::Running | WakeResult::Updating
                ) {
                    return None;
                }
                asked = true;
            }
            routes.changed().await.ok()?;
            continue;
        }
        let destination = ready[order % ready.len()];
        order = order.wrapping_add(1);
        let socket = TcpSocket::new_v4().ok()?;
        socket.set_tos_v4(service::DSCP << 2).ok()?;
        // The receiving host can still be applying the newly woken
        // service's overlay and grant. Only retry an unopened socket.
        if let Ok(Ok(stream)) =
            tokio::time::timeout(Duration::from_secs(2), socket.connect(destination.into())).await
        {
            let policy = routes.borrow();
            let current = policy.grants.get(&key).filter(|g| g.source == *source)?;
            if current.ready.contains(&destination) {
                return Some(stream);
            }
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
}

#[cfg(target_os = "linux")]
pub(super) fn original_destination(stream: &TcpStream) -> Option<SocketAddrV4> {
    use std::os::fd::AsRawFd;
    let mut addr = std::mem::MaybeUninit::<libc::sockaddr_in>::uninit();
    let mut size = size_of::<libc::sockaddr_in>() as libc::socklen_t;
    // SAFETY: stream owns the descriptor. getsockopt receives the size of
    // the writable sockaddr, checked again before reading its fields.
    let result = unsafe {
        libc::getsockopt(
            stream.as_raw_fd(),
            libc::SOL_IP,
            libc::SO_ORIGINAL_DST,
            addr.as_mut_ptr().cast(),
            &mut size,
        )
    };
    if result != 0 || size as usize != size_of::<libc::sockaddr_in>() {
        return None;
    }
    // SAFETY: a successful full-size SO_ORIGINAL_DST populated the address.
    let addr = unsafe { addr.assume_init() };
    (addr.sin_family as i32 == libc::AF_INET).then(|| {
        SocketAddrV4::new(
            Ipv4Addr::from(addr.sin_addr.s_addr.to_ne_bytes()),
            u16::from_be(addr.sin_port),
        )
    })
}

#[cfg(not(target_os = "linux"))]
pub(super) fn original_destination(_: &TcpStream) -> Option<SocketAddrV4> {
    None
}
