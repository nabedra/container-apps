//! How a machine moves from Caddy to our ingress while it serves, and how it goes back.
//!
//! | # | Step | The daemon stops here | The machine stops here |
//! |---|---|---|---|
//! | 1 | The cluster gets what Caddy keeps, once more: Caddy may have renewed since | Caddy serves; it starts again | Caddy starts |
//! | 2 | File: `taking`. Units written, not enabled | the same | the same |
//! | 3 | Every new connection of both ports is given to Caddy | the same | the same |
//! | 4 | Ports and process of ours open beside Caddy's and get nothing | ours idles; starts again | Caddy starts: the units are not enabled |
//! | 5 | Certificates and table; ours must have and be able to use all of them | as 4 | as 4 |
//! | 6 | **The check**: a handshake for every domain with both. One that Caddy can serve and ours can't ends the move | as 4 | as 4 |
//! | 7 | Every new connection is given to ours | ours serves; starts again at 3, which costs nothing | Caddy, from its own files |
//! | 8 | Units enabled, file: `ours` | goes on at 9 | ours, from its table on disk |
//! | 9 | Caddy keeps the connections it has and follows changes of pods | the same | ours; only the daemon starts Caddy, and it doesn't any more |
//! | 10 | No connection left, a route or a certificate changed, or `ingress_caddy_stay` (a day) over: Caddy is stopped. It still finishes the requests it has, until the day is over | stopped again | ours |
//! | 11 | A day after step 8 nothing of Caddy is left | removed again | the same |
//!
//! Proven step by step in `docs/testing/1.2.6/daemon/helpers/VTAKE-001/`.

use super::place::{CaddyIs, Phase, Place};
use super::{Edge, Wanted, handshake, kept, lock, ports, units};
use crate::acme::handover::HandedOver;
use crate::machine::MachineContext;
use crate::types::*;
use crate::{Error, Result};
use futures_util::StreamExt;
use std::collections::{BTreeMap, BTreeSet};
use std::net::Ipv4Addr;
use std::time::Duration;

/// How long the certificates that were handed over may take to come back with the view.
const CERTIFICATES: Duration = Duration::from_secs(60);
/// The domains checked at once.
const AT_ONCE: usize = 32;
/// The sum of this many looks without a serving process of ours, and Caddy comes back.
const DOWN: u64 = 30;
/// A look is a second: Caddy's connections are counted every so many.
const COUNT: u64 = 5;
/// What Caddy gets to finish when its time is over.
const LAST: Duration = Duration::from_secs(10);
/// How long a caller waits for Caddy to stop. It mostly takes a fraction of a second; with a long
/// request it goes on in the background.
const STOPS: Duration = Duration::from_secs(1);
/// Domains named in a reason; there may be thousands.
const NAMED: usize = 3;

/// Handed over, and why each of the rest was not.
#[derive(Default)]
pub(super) struct Handed {
    domains: BTreeSet<String>,
    refused: BTreeMap<String, String>,
}

/// A pause point of the fault-injection build: while `<data_dir>/ingress-pause-<step>` exists the
/// move waits after that step, and `ingress-paused-<step>` says that it does.
#[cfg(feature = "integration-faults")]
async fn pause(cfg: &crate::NodeConfig, step: u32) {
    let hold = cfg.data_dir.join(format!("ingress-pause-{step}"));
    let held = cfg.data_dir.join(format!("ingress-paused-{step}"));
    if hold.exists() {
        tracing::warn!(
            step,
            "the move of the ingress is paused by a fault-injection point"
        );
        let _ = std::fs::write(&held, b"");
        while hold.exists() {
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
        let _ = std::fs::remove_file(&held);
    }
}

#[cfg(not(feature = "integration-faults"))]
async fn pause(_: &crate::NodeConfig, _: u32) {}

async fn blocking<T: Send + 'static>(f: impl FnOnce() -> T + Send + 'static) -> Result<T> {
    tokio::task::spawn_blocking(f)
        .await
        .map_err(Error::internal)
}

impl Edge {
    /// Gives the cluster what Caddy keeps here. `caddy`: whether Caddy serves.
    pub(super) async fn hand_over(&self, ctx: &MachineContext, caddy: bool) -> Result<Handed> {
        let kept = if caddy {
            let dir = self.cfg.caddy_dir();
            blocking(move || kept::read(&dir)).await?
        } else {
            kept::Kept::default()
        };
        let mut handed = Handed {
            domains: kept.found.iter().map(|f| f.domain.clone()).collect(),
            refused: kept.unusable.into_iter().collect(),
        };
        let HandedOver {
            kept,
            older,
            refused,
        } = crate::acme::handover::hand_over(ctx, caddy, kept.found, kept.root).await?;
        tracing::info!(
            caddy,
            kept,
            older,
            refused = refused.len(),
            "gave the cluster the certificates of this machine"
        );
        for (domain, why) in refused {
            handed.domains.remove(&domain);
            handed.refused.insert(domain, why);
        }
        Ok(handed)
    }

    /// Steps 1 to 8. A move that can't be made leaves the machine with Caddy and says why in the
    /// machine's file; an error means that not even that could be written.
    pub(super) async fn take(&self, ctx: &MachineContext, attempt: u64) -> Result<()> {
        self.fresh
            .store(false, std::sync::atomic::Ordering::Relaxed);
        tracing::info!(attempt, "moving from Caddy to the ingress of nca");
        let began = std::time::Instant::now();
        match self.try_take(ctx, attempt).await {
            Ok(()) => {
                tracing::info!(took = ?began.elapsed(), "the ingress of nca serves; Caddy finishes what it has");
                Ok(())
            }
            Err(e) => {
                tracing::warn!(reason = %e.message, "this machine stays with Caddy");
                self.stay_with_caddy(attempt, e.message).await
            }
        }
    }

    async fn try_take(&self, ctx: &MachineContext, attempt: u64) -> Result<()> {
        if !units::available() {
            return Err(Error::unavailable(
                "this host does not run systemd, which holds the ports of the new ingress",
            ));
        }
        let handed = self.hand_over(ctx, true).await?;
        pause(&self.cfg, 1).await;

        let mut place = Place::caddy();
        place.phase = Phase::Taking;
        place.attempt = attempt;
        self.set_place(place.clone())?;
        blocking(units::write).await??;
        pause(&self.cfg, 2).await;

        // A process of ours may be there from a try that was stopped, and may even serve.
        let name = self.common_name().await;
        for port in units::PORTS {
            ports::direct(port, true, name.as_deref()).await?;
        }
        pause(&self.cfg, 3).await;

        let (closed, _) = blocking(units::open).await?;
        if let Some(why) = closed.into_values().next() {
            return Err(Error::unavailable(why));
        }
        blocking(units::restart).await??;
        let serving = self.ours.await_serving().await?;
        pause(&self.cfg, 4).await;

        let wanted = self.await_certificates(&handed).await?;
        let loaded = self.load_ours(&wanted).await?;
        pause(&self.cfg, 5).await;

        let socket = crate::ingress::protocol::https_socket(serving.hello().number);
        let faults = self
            .check(&wanted, &socket, &handed, &loaded.unusable)
            .await;
        if !faults.is_empty() {
            return Err(Error::conflict(told(&faults)));
        }
        pause(&self.cfg, 6).await;

        let name = self.common_name().await;
        for port in units::PORTS {
            ports::direct(port, false, name.as_deref()).await?;
        }
        pause(&self.cfg, 7).await;

        blocking(units::enable).await??;
        let mut place = Place::ours(CaddyIs::Running);
        place.attempt = attempt;
        place.config = Some(wanted.config());
        self.set_place(place)?;
        pause(&self.cfg, 8).await;
        Ok(())
    }

    /// Every connection to Caddy, ours ends, and the reason is kept.
    pub(super) async fn stay_with_caddy(&self, attempt: u64, reason: String) -> Result<()> {
        let name = self.common_name().await;
        for port in units::PORTS {
            if let Err(e) = ports::direct(port, true, name.as_deref()).await {
                tracing::error!(error = %e, "giving the port back to Caddy");
            }
        }
        {
            // What waits in our socket goes to Caddy's when ours closes.
            let _migrate = ports::Migrate::on();
            units::close().await;
        }
        self.ours.forget().await;
        let mut place = Place::caddy();
        place.attempt = attempt;
        place.note = Some(reason);
        self.set_place(place)
    }

    /// Waits until each certificate that the cluster took is one this machine can load.
    async fn await_certificates(&self, handed: &Handed) -> Result<Wanted> {
        let end = tokio::time::Instant::now() + CERTIFICATES;
        loop {
            let wanted = lock(&self.wanted).clone().unwrap_or_default();
            let have: BTreeSet<&str> = wanted.certificates.iter().map(|c| c.id.as_str()).collect();
            let missing: Vec<&str> = wanted
                .routes
                .iter()
                .filter(|r| r.https != Https::Bool(false))
                .filter(|r| match r.certificate.as_deref() {
                    Some(id) => !have.contains(id),
                    None => handed.domains.contains(&r.domain),
                })
                .map(|r| r.domain.as_str())
                .collect();
            // The check finds what is really missing; this only gives the view its time.
            if missing.is_empty() || tokio::time::Instant::now() >= end {
                return Ok(wanted);
            }
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
    }

    /// Each HTTPS domain that Caddy serves with a good certificate and ours does not, with the
    /// reason. No app sees a request.
    async fn check(
        &self,
        wanted: &Wanted,
        socket: &std::path::Path,
        handed: &Handed,
        unusable: &BTreeMap<String, String>,
    ) -> BTreeMap<String, String> {
        let why = |domain: &str, seen: String| {
            let id = wanted
                .routes
                .iter()
                .find(|r| r.domain == domain)
                .and_then(|r| r.certificate.as_ref());
            id.and_then(|id| unusable.get(id))
                .or_else(|| handed.refused.get(domain))
                .cloned()
                .unwrap_or(seen)
        };
        let checks = wanted.https_domains().into_iter().map(|domain| async move {
            let ours = match tokio::net::UnixStream::connect(socket).await {
                Ok(stream) => match handshake::connect(stream, &domain).await {
                    Ok((_, fault)) => fault,
                    Err(e) => Some(e.message),
                },
                Err(e) => Some(format!("it does not answer: {e}")),
            };
            let fault = ours?;
            caddy_is_good(&domain).await.then_some((domain, fault))
        });
        futures_util::stream::iter(checks)
            .buffer_unordered(AT_ONCE)
            .filter_map(std::future::ready)
            .map(|(domain, seen)| {
                let reason = why(&domain, seen);
                (domain, reason)
            })
            .collect()
            .await
    }

    /// A domain that Caddy has a certificate for: with it port 443 can tell who answers.
    async fn common_name(&self) -> Option<String> {
        let wanted = lock(&self.wanted).clone().unwrap_or_default();
        for domain in wanted.https_domains().into_iter().take(AT_ONCE) {
            if caddy_is_good(&domain).await {
                return Some(domain);
            }
        }
        None
    }

    // ───────────────────────────── after the switch ─────────────────────────────

    /// Step 9: a load while Caddy still has connections. Only the pods may change for it.
    pub(super) async fn follow(&self, wanted: &Wanted, place: &Place) {
        if place.config.as_ref() != Some(&wanted.config()) {
            // One that stops already is looked after once a second.
            if lock(&self.stopping).is_none() {
                tracing::info!(
                    "a route or a certificate changed: Caddy, which has the old ones, is stopped"
                );
                self.retire_caddy().await;
            }
            return;
        }
        let _turn = self.caddy_turn.lock().await;
        if let Err(e) = self.caddy.pods_only(&wanted.routes).await {
            tracing::warn!(error = %e, "Caddy's last connections did not get the new pods");
        }
    }

    /// What is left of the time that Caddy may stay.
    fn left(&self, place: &Place) -> Duration {
        let gone = u64::try_from(now_ms() - place.since).unwrap_or(0);
        self.cfg
            .ingress_caddy_stay
            .saturating_sub(Duration::from_millis(gone))
    }

    /// Step 10. Ours gets the connections that wait in Caddy's socket, and stays the only one.
    pub(super) async fn retire_caddy(&self) {
        let _turn = self.caddy_turn.lock().await;
        let Some(mut place) = self
            .place()
            .filter(|p| p.phase == Phase::Ours && p.caddy == CaddyIs::Running)
        else {
            return;
        };
        let left = self.left(&place);
        let running = lock(&self.stopping).take();
        let mut stopping = match running {
            // Its time is over: the next stop says so.
            Some(stopping) if !left.is_zero() || stopping.is_finished() => stopping,
            _ => {
                let caddy = self.caddy.clone();
                tokio::spawn(async move {
                    let migrate = ports::Migrate::on();
                    let mut stop = std::pin::pin!(caddy.stop(left.max(LAST)));
                    // Its ports are closed by then.
                    if tokio::time::timeout(LAST, stop.as_mut()).await.is_err() {
                        drop(migrate);
                        stop.await;
                    }
                })
            }
        };
        if tokio::time::timeout(STOPS, &mut stopping).await.is_err() {
            *lock(&self.stopping) = Some(stopping);
            return;
        }
        pause(&self.cfg, 10).await;
        // Ours is alone now and so the first. Without this, Caddy would be the one named when it
        // is ever started again.
        for port in units::PORTS {
            let steered = blocking(move || ports::steer(port, 0)).await;
            if let Ok(Err(e)) | Err(e) = steered {
                tracing::warn!(error = %e, "the port stays with whoever listens");
            }
        }
        place.caddy = CaddyIs::Stopped;
        if let Err(e) = self.set_place(place) {
            tracing::warn!(error = %e, "cannot record that Caddy is stopped");
        }
    }

    /// Steps 10 and 11, and the way back while there is one.
    pub(super) async fn tend_caddy(&self, looks: u64) -> Result<()> {
        let Some(place) = self.place().filter(|p| p.caddy != CaddyIs::Gone) else {
            return Ok(());
        };
        if self.ours.serving().is_some() {
            self.down.store(0, std::sync::atomic::Ordering::Relaxed);
        } else if self.down.fetch_add(1, std::sync::atomic::Ordering::Relaxed) >= DOWN {
            return self.go_back(&place, "the new ingress does not run").await;
        }
        let over = self.left(&place).is_zero();
        if place.caddy == CaddyIs::Running {
            let stopping = lock(&self.stopping).as_ref().map(|s| s.is_finished());
            let idle = looks.is_multiple_of(COUNT)
                && stopping.is_none()
                && blocking(|| ports::connections(&units::PORTS, "caddy")).await? == 0;
            if over || idle || stopping == Some(true) {
                self.retire_caddy().await;
            }
            return Ok(());
        }
        if over {
            let _turn = self.caddy_turn.lock().await;
            self.caddy.remove().await?;
            let mut place = place;
            place.caddy = CaddyIs::Gone;
            place.config = None;
            // Only now: a removal that failed is tried again.
            self.set_place(place)?;
            tracing::info!("nothing of Caddy is left on this machine");
        }
        Ok(())
    }

    /// Caddy serves again: it is started beside ours, gets the routes and then the connections.
    async fn go_back(&self, place: &Place, why: &str) -> Result<()> {
        let Some(wanted) = lock(&self.wanted).clone() else {
            return Err(Error::unavailable("no route is loaded yet"));
        };
        tracing::error!(why, "going back to Caddy");
        {
            let _turn = self.caddy_turn.lock().await;
            // One that still stops would not take the routes.
            if lock(&self.stopping).take().is_some() {
                self.caddy.stop(LAST).await;
            }
            self.load_caddy(&wanted).await?;
        }
        self.down.store(0, std::sync::atomic::Ordering::Relaxed);
        self.stay_with_caddy(place.attempt, format!("{why}; Caddy was put back"))
            .await
    }
}

async fn caddy_is_good(domain: &str) -> bool {
    match tokio::net::TcpStream::connect((Ipv4Addr::LOCALHOST, 443)).await {
        Ok(stream) => matches!(handshake::connect(stream, domain).await, Ok((_, None))),
        Err(_) => false,
    }
}

/// `example.com has a certificate in Caddy that the new ingress can't use: …`
fn told(faults: &BTreeMap<String, String>) -> String {
    let mut out: Vec<String> = faults
        .iter()
        .take(NAMED)
        .map(|(domain, why)| {
            format!("{domain} has a certificate in Caddy that the new ingress can't use: {why}")
        })
        .collect();
    if faults.len() > NAMED {
        out.push(format!("and {} more domains", faults.len() - NAMED));
    }
    out.join("; ")
}
