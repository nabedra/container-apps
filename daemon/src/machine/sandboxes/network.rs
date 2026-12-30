//! One egress listener on the gateway. A source must match both the
//! installed grant and a live, freshly authorized proxy. Dropping the
//! permit cancels every in-flight relay, including half-closed sockets.
use super::{Assignment, MachineContext, Permit, Target};
use crate::machine::private::original_destination;
use crate::net::{egress::Proxy, gateway, sandboxes, service::Policy};
use crate::types::*;
use crate::{Error, Result, sandbox};
use std::collections::BTreeMap;
use std::net::{Ipv4Addr, SocketAddr};
use std::sync::{Arc, Mutex};
use std::time::Duration;
use tokio::net::TcpListener;
use tokio::sync::{OnceCell, watch};

struct Active {
    id: String,
    incarnation: u64,
    proxy: Arc<Proxy>,
    end: watch::Sender<()>,
}

impl Active {
    fn matches(&self, t: &Target) -> bool {
        self.id == t.id && self.incarnation == t.incarnation
    }
}

type Routes = Arc<Mutex<BTreeMap<Ipv4Addr, Active>>>;

pub(in crate::machine) struct Network {
    installed: watch::Sender<Arc<Policy>>,
    port: OnceCell<u16>,
    routes: Routes,
}

impl Default for Network {
    fn default() -> Self {
        Self {
            installed: watch::channel(Arc::default()).0,
            port: OnceCell::new(),
            routes: Arc::default(),
        }
    }
}

impl Network {
    pub(in crate::machine) async fn listen(
        &self,
        block: Ipv4Net,
        policy: &mut Policy,
    ) -> std::io::Result<()> {
        if policy.boxes.local.values().any(|p| p.proxy()) {
            let port = self
                .port
                .get_or_try_init(|| async {
                    let listener = TcpListener::bind((gateway(block), 0)).await?;
                    let port = listener.local_addr()?.port();
                    tokio::spawn(serve(
                        listener,
                        self.routes.clone(),
                        self.installed.subscribe(),
                    ));
                    Ok::<_, std::io::Error>(port)
                })
                .await?;
            policy.boxes.listener = Some(*port);
        }
        Ok(())
    }

    pub(in crate::machine) fn installed(&self, policy: Arc<Policy>) {
        self.installed.send_replace(policy);
    }

    pub(super) fn ready(&self, a: &Assignment) -> bool {
        a.ip.is_some_and(|ip| {
            self.routes
                .lock()
                .unwrap_or_else(|e| e.into_inner())
                .get(&ip)
                .is_some_and(|r| r.matches(&a.target))
        })
    }

    pub(super) async fn prepare(
        &self,
        ctx: &MachineContext,
        permit: &Permit,
    ) -> Result<(sandbox::Network, Arc<Proxy>)> {
        let s = &permit.record;
        let unavailable = || Error::unavailable("waiting for sandbox network policy");
        let ip = s.ip.ok_or_else(unavailable)?;
        let mut installed = self.installed.subscribe();
        let _ = tokio::time::timeout(
            Duration::from_secs(30),
            installed.wait_for(|p| {
                p.boxes.local.contains_key(&ip)
                    && p.boxes
                        .grants
                        .get(&ip)
                        .is_some_and(|g| g.id == s.id && g.incarnation == s.incarnation)
            }),
        )
        .await
        .map_err(|_| unavailable())?
        .map_err(|_| unavailable())?;
        let (view, _) = ctx
            .view
            .current_confirmed()
            .filter(|(v, confirmed)| *confirmed && v.machine == ctx.me)
            .ok_or_else(unavailable)?;
        let proxy = Arc::new(Proxy::new(permit, &view)?);
        let link = sandboxes::prepare(
            &s.id,
            s.incarnation,
            ip,
            view.record.block,
            &ctx.cfg.bridge_device,
        )
        .await?;
        self.routes
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .insert(
                ip,
                Active {
                    id: s.id.clone(),
                    incarnation: s.incarnation,
                    proxy: proxy.clone(),
                    end: watch::channel(()).0,
                },
            );
        Ok((link, proxy))
    }

    pub(super) async fn close(&self, target: &Target) -> Result<()> {
        self.routes
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .retain(|_, route| !route.matches(target));
        sandboxes::remove(&target.id, target.incarnation).await
    }

    pub(super) async fn sweep(&self, live: &BTreeMap<&str, u64>) -> Result<()> {
        self.routes
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .retain(|_, route| live.get(route.id.as_str()) == Some(&route.incarnation));
        sandboxes::sweep(live).await
    }
}

async fn serve(listener: TcpListener, routes: Routes, mut installed: watch::Receiver<Arc<Policy>>) {
    loop {
        let incoming = tokio::select! {
            result = listener.accept() => result,
            result = installed.changed() => {
                if result.is_err() { return; }
                continue;
            }
        };
        let (stream, ip) = match incoming {
            Ok((stream, SocketAddr::V4(addr))) => (stream, *addr.ip()),
            Ok(_) => continue,
            Err(_) => {
                tokio::time::sleep(Duration::from_millis(100)).await;
                continue;
            }
        };
        let Some(destination) = original_destination(&stream) else {
            continue;
        };
        let (proxy, mut ended) = {
            let policy = installed.borrow();
            let Some(grant) = policy.boxes.grants.get(&ip) else {
                continue;
            };
            let routes = routes.lock().unwrap_or_else(|e| e.into_inner());
            let Some(active) = routes
                .get(&ip)
                .filter(|r| r.id == grant.id && r.incarnation == grant.incarnation)
            else {
                continue;
            };
            (active.proxy.clone(), active.end.subscribe())
        };
        tokio::spawn(async move {
            tokio::select! {
                _ = ended.changed() => {}
                _ = proxy.serve(stream, destination) => {}
            }
        });
    }
}
