//! (1.2.6) The ingress's end of the control socket. The daemon's end is `client`.

use super::protocol::*;
use super::{Ingress, Stage, frame};
use std::collections::{BTreeSet, HashMap};
use std::io;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex, MutexGuard};
use std::time::Duration;
use tokio::io::AsyncWriteExt;
use tokio::net::{UnixListener, UnixStream};
use tokio::sync::{mpsc, watch};

/// How long a request waits for a daemon that is not connected. A restart takes about a second.
const NO_DAEMON: Duration = Duration::from_secs(5);

/// How often the daemon hears of a trial without news, and how long news wait for more.
const EACH: Duration = Duration::from_secs(1);
const TOGETHER: Duration = Duration::from_millis(30);

/// What came of asking the daemon to wake an app.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Woken {
    /// `None`: no controller answered.
    Asked(Option<crate::types::WakeResult>),
    NoDaemon,
}

/// The daemons that are connected, and what they are asked.
#[derive(Default)]
pub struct Daemons {
    /// The one that attached last is asked.
    attached: Mutex<Vec<(u64, mpsc::UnboundedSender<FromIngress>)>>,
    changed: watch::Sender<()>,
    /// By app: the call that every waiting request shares.
    waking: Mutex<HashMap<Arc<str>, watch::Receiver<Option<Woken>>>>,
    /// By `id`: who waits for the answer to a call.
    calls: Mutex<HashMap<u64, Pending>>,
    next: AtomicU64,
}

/// To the daemon of one connection, and where its answer goes.
type Pending = (u64, watch::Sender<Option<Woken>>);

fn lock<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    mutex.lock().unwrap_or_else(|e| e.into_inner())
}

impl Daemons {
    pub(super) async fn sandbox(&self, id: uuid::Uuid) {
        let mut changed = self.changed.subscribe();
        loop {
            changed.borrow_and_update();
            if lock(&self.attached)
                .last()
                .is_some_and(|(_, to)| to.send(FromIngress::Sandbox(id)).is_ok())
            {
                return;
            }
            // The caller's timeout covers the brief gap during a daemon switch.
            if changed.changed().await.is_err() {
                return;
            }
        }
    }

    /// Asks for a pod of the app, or joins whoever has asked already. The answer is the
    /// controller's decision; the pod comes with a later table.
    pub async fn wake(self: &Arc<Self>, app: &Arc<str>) -> Woken {
        let mut answer = {
            let mut waking = lock(&self.waking);
            match waking.get(app) {
                Some(answer) => answer.clone(),
                None => {
                    let (tell, answer) = watch::channel(None);
                    waking.insert(app.clone(), answer.clone());
                    let (me, app) = (self.clone(), app.clone());
                    // Goes on when the request that asked goes away: others may have joined.
                    tokio::spawn(async move {
                        let woken = me.ask(&app).await;
                        lock(&me.waking).remove(&app);
                        tell.send_replace(Some(woken));
                    });
                    answer
                }
            }
        };
        let woken = answer.wait_for(Option::is_some).await;
        woken.ok().and_then(|w| *w).unwrap_or(Woken::NoDaemon)
    }

    async fn ask(&self, app: &Arc<str>) -> Woken {
        let mut changed = self.changed.subscribe();
        loop {
            changed.borrow_and_update();
            let id = self.next.fetch_add(1, Ordering::Relaxed);
            let (tell, mut answer) = watch::channel(None);
            let sent = {
                let attached = lock(&self.attached);
                attached.last().is_some_and(|(connection, to)| {
                    lock(&self.calls).insert(id, (*connection, tell));
                    let app = app.to_string();
                    let call = Call::Wake { app };
                    to.send(FromIngress::Call { id, call }).is_ok()
                })
            };
            if sent {
                // An error when the daemon went away first: then the next one is asked.
                if let Ok(woken) = answer.wait_for(Option::is_some).await {
                    return woken.unwrap_or(Woken::Asked(None));
                }
            }
            lock(&self.calls).remove(&id);
            let next = tokio::time::timeout(NO_DAEMON, changed.changed());
            if next.await.is_err() {
                return Woken::NoDaemon;
            }
        }
    }

    /// To the daemon that attached last.
    fn tell(&self, message: FromIngress) {
        if let Some((_, to)) = lock(&self.attached).last() {
            let _ = to.send(message);
        }
    }

    fn attach(&self, connection: u64, to: &mpsc::UnboundedSender<FromIngress>) {
        lock(&self.attached).push((connection, to.clone()));
        self.changed.send_replace(());
    }

    fn detach(&self, connection: u64) {
        lock(&self.attached).retain(|(c, _)| *c != connection);
        lock(&self.calls).retain(|_, (c, _)| *c != connection);
        self.changed.send_replace(());
    }

    fn answered(&self, id: u64, answer: CallAnswer) {
        if let Some((_, tell)) = lock(&self.calls).remove(&id) {
            tell.send_replace(Some(Woken::Asked(match answer {
                CallAnswer::Wake(result) => result,
                CallAnswer::Unknown(_) => None,
            })));
        }
    }
}

/// Tells the daemon what was counted in the trials of new versions, for as long as there are any.
pub async fn tell_trials(ingress: Arc<Ingress>) {
    let news = ingress.tables.trials.news.clone();
    let mut said = false;
    let mut kept = BTreeSet::new();
    loop {
        if tokio::time::timeout(EACH, news.notified()).await.is_ok() {
            // Requests that break come together. The verdict itself waits for nobody.
            tokio::time::sleep(TOGETHER).await;
        }
        let counts = ingress.tables.trials.counts();
        let failed: BTreeSet<String> = (counts.iter().filter(|c| c.failed))
            .map(|c| c.id.clone())
            .collect();
        if failed.difference(&kept).next().is_some() {
            away(&ingress, |i| i.tables.keep_verdicts()).await;
        }
        kept = failed;
        if said || !counts.is_empty() {
            said = !counts.is_empty();
            ingress.daemons.tell(FromIngress::Trials(counts));
        }
    }
}

/// Answers daemons, and the next process, until this one ends.
pub async fn serve(ingress: Arc<Ingress>, socket: UnixListener) {
    // Only for a socket whose directory lets others in.
    let mine = unsafe { libc::geteuid() };
    loop {
        match socket.accept().await {
            Ok((stream, _)) => match stream.peer_cred() {
                Ok(peer) if peer.uid() == 0 || peer.uid() == mine => {
                    let ingress = ingress.clone();
                    tokio::spawn(async move {
                        if let Err(e) = connection(ingress, stream).await {
                            tracing::warn!(error = %e, "lost a connection of the control socket");
                        }
                    });
                }
                _ => tracing::warn!("refused a stranger on the control socket"),
            },
            Err(e) => {
                tracing::warn!(error = %e, "the control socket");
                tokio::time::sleep(Duration::from_millis(100)).await;
            }
        }
    }
}

async fn connection(ingress: Arc<Ingress>, stream: UnixStream) -> io::Result<()> {
    let (mut from, mut to) = stream.into_split();
    let (send, mut waiting) = mpsc::unbounded_channel::<FromIngress>();
    let id = ingress.daemons.next.fetch_add(1, Ordering::Relaxed);
    let _ = send.send(FromIngress::Hello(hello(&ingress).await));
    // One task writes, so that a call goes out while a request is worked on.
    let writer = tokio::spawn(async move {
        while let Some(message) = waiting.recv().await {
            to.write_all(&frame::write(&message)?).await?;
        }
        Ok::<_, io::Error>(())
    });
    // One task works, in the order of what came: a table comes after its certificates.
    let (work, mut requests) = mpsc::unbounded_channel();
    let worker = tokio::spawn({
        let (ingress, send) = (ingress.clone(), send.clone());
        async move {
            // The socket lives as long as the successor. A cancelled
            // startup drops this guard and the old process resumes judging.
            let mut handover = None;
            while let Some((ask, request)) = requests.recv().await {
                if matches!(request, Request::TakeOver) && handover.is_none() {
                    handover = ingress.tables.trials.handover().await;
                    if handover.is_none() {
                        let answer = Answer::Failed("another ingress is taking over".into());
                        let _ = send.send(FromIngress::Answer { id: ask, answer });
                        continue;
                    }
                }
                let answer = match request {
                    Request::Attach => {
                        ingress.daemons.attach(id, &send);
                        ingress.tables.trials.news.notify_one();
                        Answer::Done
                    }
                    request => answer(&ingress, request).await,
                };
                let _ = send.send(FromIngress::Answer { id: ask, answer });
            }
        }
    });
    let read = loop {
        match frame::read::<ToIngress>(&mut from).await {
            Ok(Some(ToIngress::Ask { id, request })) => {
                let _ = work.send((id, request));
            }
            Ok(Some(ToIngress::Answer { id, answer })) => ingress.daemons.answered(id, answer),
            // Without its `id` there is nothing to answer.
            Ok(Some(ToIngress::Unknown(_))) => {}
            Ok(None) => break Ok(()),
            Err(e) => break Err(e),
        }
    };
    worker.abort();
    writer.abort();
    // It may be about to attach.
    let _ = worker.await;
    ingress.daemons.detach(id);
    read
}

async fn hello(ingress: &Arc<Ingress>) -> Hello {
    let certificates = away(ingress, |i| i.tables.certificates()).await;
    Hello {
        version: crate::VERSION.into(),
        pid: std::process::id(),
        number: ingress.number,
        state: match ingress.life.stage() {
            Stage::Serving => State::Serving,
            Stage::Finishing | Stage::Ending => State::Finishing,
        },
        ports: ingress.ports.clone(),
        table: *ingress.tables.number().borrow(),
        certificates: certificates.unwrap_or_default(),
        steps: true,
    }
}

async fn answer(ingress: &Arc<Ingress>, request: Request) -> Answer {
    let answer = match request {
        Request::Attach => Some(Answer::Done),
        Request::Certificates(certificates) => {
            away(ingress, |i| match i.tables.hold(certificates) {
                Some(loaded) => Answer::Loaded(loaded),
                None => Answer::Done,
            })
            .await
        }
        Request::Load(table) => {
            let loaded = away(ingress, |i| i.tables.load(table)).await;
            if let Some(loaded) = &loaded {
                tracing::info!(
                    table = loaded.number,
                    missing = loaded.missing.len(),
                    unusable = loaded.unusable.len(),
                    "table in use"
                );
            }
            loaded.map(Answer::Loaded)
        }
        Request::Activity => away(ingress, |i| i.tables.activity(false))
            .await
            .map(Answer::Activity),
        Request::AppActivity => away(ingress, |i| i.tables.activity(true))
            .await
            .map(Answer::AppActivity),
        Request::Finish => {
            ingress.finish().await;
            Some(Answer::Done)
        }
        Request::TakeOver => {
            away(ingress, |i| {
                Answer::TakenOver(TakenOver {
                    activity: i.tables.activity(false),
                    apps: i.tables.activity(true),
                    ticket_keys: i.tickets.hand_over(),
                    trials: i.tables.trials.hand_over(),
                    history: i.tables.trials.history(),
                })
            })
            .await
        }
        Request::Unknown(_) => Some(Answer::Unknown(Other)),
    };
    answer.unwrap_or_else(|| Answer::Failed("the ingress failed at this; see its log".into()))
}

/// Not on a thread that serves. `None` if it panicked.
async fn away<R: Send + 'static>(
    ingress: &Arc<Ingress>,
    work: impl FnOnce(&Ingress) -> R + Send + 'static,
) -> Option<R> {
    let ingress = ingress.clone();
    tokio::task::spawn_blocking(move || work(&ingress))
        .await
        .ok()
}
