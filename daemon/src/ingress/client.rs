//! (1.2.6) The daemon's end of the control socket: one [`Client`] for each ingress process.

use super::frame;
use super::protocol::*;
use crate::types::WakeResult;
use crate::{Error, Result};
use async_trait::async_trait;
use std::collections::{BTreeMap, BTreeSet, HashMap};
use std::io;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex, MutexGuard};
use std::time::Duration;
use tokio::io::AsyncWriteExt;
use tokio::net::UnixStream;
use tokio::sync::{mpsc, oneshot, watch};

/// For the first message. An ingress that serves gives it at once.
const HELLO: Duration = Duration::from_secs(5);

/// Starts a pod for a request that waits.
#[async_trait]
pub trait Waker: Send + Sync {
    /// What a controller decided, or `None` if none answered. Not whether the pod is ready: that
    /// comes with a table.
    async fn wake(&self, app: &str) -> Option<WakeResult>;

    /// Connect back to the waiting ingress on a dedicated local socket.
    async fn sandbox(&self, _id: uuid::Uuid) {}

    /// All that the process counted in the trials of new versions.
    fn counted(&self, _trials: Vec<TrialCount>) {}
}

/// A connection to one ingress process. It ends when this is dropped. Every method may be dropped
/// half way, for a time limit: what was asked is then done all the same.
pub struct Client {
    hello: Hello,
    /// Of the process.
    pid: Option<i32>,
    send: mpsc::UnboundedSender<Vec<u8>>,
    waiting: Arc<Mutex<HashMap<u64, oneshot::Sender<Answer>>>>,
    next: AtomicU64,
    /// The certificates it holds, as far as this end knows. Held during a load: one at a time.
    holds: tokio::sync::Mutex<BTreeSet<CertificateId>>,
    closed: watch::Receiver<bool>,
    reader: tokio::task::JoinHandle<()>,
}

impl Drop for Client {
    fn drop(&mut self) {
        self.reader.abort();
    }
}

/// The number of every process that has a socket, the oldest first. One that was killed may still
/// have its socket: a connection to it is refused.
pub fn processes() -> io::Result<BTreeSet<u64>> {
    let entries = match std::fs::read_dir(RUN_DIR) {
        Ok(entries) => entries,
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(BTreeSet::new()),
        Err(e) => return Err(e),
    };
    let mut numbers = BTreeSet::new();
    for entry in entries {
        let name = entry?.file_name();
        numbers.extend(name.to_str().and_then(|n| {
            let number = n.strip_suffix(".sock")?;
            number.parse::<u64>().ok()
        }));
    }
    Ok(numbers)
}

/// What a process says of itself now, without becoming the daemon it calls.
pub async fn hello(number: u64) -> Result<Hello> {
    Ok(Client::open(number, None).await?.hello().clone())
}

/// Tells a process to finish, without becoming the daemon it calls. Returns when it accepts
/// nothing more.
pub async fn finish(number: u64) -> Result<()> {
    let client = Client::open(number, None).await?;
    if client.hello().state == State::Finishing {
        return Ok(());
    }
    client.finish().await
}

impl Client {
    /// Connects as the daemon. Send the table after this, whatever [`Hello::table`] says: the
    /// process may have it from disk, and there it may name an older certificate.
    pub async fn connect(number: u64, waker: Arc<dyn Waker>) -> Result<Client> {
        let client = Self::open(number, Some(waker)).await?;
        match client.ask(Request::Attach).await? {
            Answer::Done => Ok(client),
            other => Err(unexpected("Attach", &other)),
        }
    }

    /// The next process asks the one before it. The keys in the answer go to nobody else.
    pub(super) async fn take_over(number: u64) -> Result<(Self, TakenOver)> {
        let client = Self::open(number, None).await?;
        match client.ask(Request::TakeOver).await? {
            Answer::TakenOver(taken) => Ok((client, taken)),
            other => Err(unexpected("TakeOver", &other)),
        }
    }

    async fn open(number: u64, waker: Option<Arc<dyn Waker>>) -> Result<Client> {
        let stream = UnixStream::connect(control_socket(number))
            .await
            .map_err(|e| Error::unavailable(format!("ingress process {number}: {e}")))?;
        let pid = stream.peer_cred().ok().and_then(|peer| peer.pid());
        let (mut from, mut to) = stream.into_split();
        let hello = tokio::time::timeout(HELLO, frame::read::<FromIngress>(&mut from))
            .await
            .map_err(|_| Error::unavailable(format!("ingress process {number} does not answer")))?;
        let hello = match hello {
            Ok(Some(FromIngress::Hello(hello))) => hello,
            Ok(_) => return Err(lost("it said something else than hello")),
            Err(e) => return Err(lost(&e.to_string())),
        };
        let (send, mut frames) = mpsc::unbounded_channel::<Vec<u8>>();
        let waiting: Arc<Mutex<HashMap<u64, oneshot::Sender<Answer>>>> = Arc::default();
        let (ended, closed) = watch::channel(false);
        let reader = tokio::spawn({
            let (send, waiting) = (send.clone(), waiting.clone());
            async move {
                let write = async {
                    while let Some(frame) = frames.recv().await {
                        to.write_all(&frame).await?;
                    }
                    Ok(())
                };
                let read = async {
                    while let Some(message) = frame::read::<FromIngress>(&mut from).await? {
                        received(message, &waiting, &waker, &send);
                    }
                    Ok(())
                };
                // Either end is the end of both.
                let result: io::Result<()> = tokio::select! { r = write => r, r = read => r };
                if let Err(e) = result {
                    tracing::warn!(number, error = %e, "lost the connection to an ingress process");
                }
                // In this order: `ask` looks at `closed` after it has put itself among the waiting.
                ended.send_replace(true);
                lock(&waiting).clear();
            }
        });
        Ok(Client {
            holds: tokio::sync::Mutex::new(hello.certificates.clone()),
            hello,
            pid,
            send,
            waiting,
            next: AtomicU64::new(1),
            closed,
            reader,
        })
    }

    pub fn hello(&self) -> &Hello {
        &self.hello
    }

    /// The CPU time that the process has used, in hundredths of a second.
    pub fn cpu_time(&self) -> Option<u64> {
        let stat = std::fs::read_to_string(format!("/proc/{}/stat", self.pid?)).ok()?;
        // After the name, which may hold anything: the state is the third field of proc(5), and
        // the time in the program and in the kernel are fields 14 and 15.
        let mut fields = stat.rsplit_once(')')?.1.split_whitespace().skip(11);
        let mut next = || fields.next()?.parse::<u64>().ok();
        Some(next()? + next()?)
    }

    /// Sends the certificates that the table names and the process lacks, then the table. Returns
    /// when every new request uses it. `certificates` may hold more than the table names; one that
    /// it lacks is in [`Loaded::missing`].
    pub async fn load(&self, table: &Table, certificates: &[Certificate]) -> Result<Loaded> {
        let mut holds = self.holds.lock().await;
        let named: BTreeSet<&CertificateId> = table
            .domains
            .values()
            .filter_map(|d| d.certificate.as_ref())
            .collect();
        let of = |ids: &dyn Fn(&CertificateId) -> bool| -> Vec<Certificate> {
            certificates
                .iter()
                .filter(|c| ids(&c.id))
                .cloned()
                .collect()
        };
        let lacks = of(&|id| named.contains(id) && !holds.contains(id));
        self.certificates(lacks).await?;
        let mut loaded = match self.ask(Request::Load(table.clone())).await? {
            Answer::Loaded(loaded) => loaded,
            other => return Err(unexpected("Load", &other)),
        };
        // It has forgotten one that a table in between did not name.
        let forgotten = of(&|id| loaded.missing.contains(id));
        if let Some(again) = self.certificates(forgotten).await? {
            loaded = again;
        }
        *holds = named
            .into_iter()
            .filter(|id| !loaded.missing.contains(*id))
            .cloned()
            .collect();
        Ok(loaded)
    }

    /// The last [`Loaded`] that came for them.
    async fn certificates(&self, certificates: Vec<Certificate>) -> Result<Option<Loaded>> {
        let mut last = None;
        for some in certificates.chunks(CERTIFICATES_A_FRAME) {
            match self.ask(Request::Certificates(some.to_vec())).await? {
                Answer::Loaded(loaded) => last = Some(loaded),
                Answer::Done => {}
                other => return Err(unexpected("Certificates", &other)),
            }
        }
        Ok(last)
    }

    /// This process's count for every domain of its table.
    pub async fn activity(&self) -> Result<BTreeMap<String, Activity>> {
        match self.ask(Request::Activity).await? {
            Answer::Activity(activity) => Ok(activity),
            other => Err(unexpected("Activity", &other)),
        }
    }

    /// Older processes can report domains only.
    pub async fn app_activity(&self) -> Result<Option<BTreeMap<String, Activity>>> {
        match self.ask(Request::AppActivity).await? {
            Answer::AppActivity(activity) => Ok(Some(activity)),
            Answer::Unknown(_) => Ok(None),
            other => Err(unexpected("AppActivity", &other)),
        }
    }

    /// Returns when the process accepts nothing more. Then it finishes what is open, still takes
    /// tables and ends by itself.
    pub async fn finish(&self) -> Result<()> {
        match self.ask(Request::Finish).await? {
            Answer::Done => Ok(()),
            other => Err(unexpected("Finish", &other)),
        }
    }

    /// Returns when the process or the connection has ended.
    pub async fn closed(&self) {
        let mut closed = self.closed.clone();
        let _ = closed.wait_for(|closed| *closed).await;
    }

    pub fn has_closed(&self) -> bool {
        *self.closed.borrow()
    }

    async fn ask(&self, request: Request) -> Result<Answer> {
        let id = self.next.fetch_add(1, Ordering::Relaxed);
        let ask = ToIngress::Ask { id, request };
        let frame = frame::write(&ask).map_err(|e| Error::internal(e.to_string()))?;
        drop(ask);
        let (tell, answer) = oneshot::channel();
        lock(&self.waiting).insert(id, tell);
        if self.send.send(frame).is_err() || *self.closed.borrow() {
            lock(&self.waiting).remove(&id);
        }
        answer.await.map_err(|_| lost("the connection has ended"))
    }
}

fn received(
    message: FromIngress,
    waiting: &Mutex<HashMap<u64, oneshot::Sender<Answer>>>,
    waker: &Option<Arc<dyn Waker>>,
    send: &mpsc::UnboundedSender<Vec<u8>>,
) {
    match message {
        FromIngress::Answer { id, answer } => {
            if let Some(tell) = lock(waiting).remove(&id) {
                let _ = tell.send(answer);
            }
        }
        FromIngress::Call { id, call } => {
            let (waker, send) = (waker.clone(), send.clone());
            tokio::spawn(async move {
                let answer = match (call, waker) {
                    (Call::Wake { app }, Some(waker)) => CallAnswer::Wake(waker.wake(&app).await),
                    _ => CallAnswer::Unknown(Other),
                };
                if let Ok(frame) = frame::write(&ToIngress::Answer { id, answer }) {
                    let _ = send.send(frame);
                }
            });
        }
        FromIngress::Trials(trials) => {
            if let Some(waker) = waker {
                waker.counted(trials);
            }
        }
        FromIngress::Sandbox(id) => {
            if let Some(waker) = waker.clone() {
                tokio::spawn(async move { waker.sandbox(id).await });
            }
        }
        FromIngress::Hello(_) | FromIngress::Unknown(_) => {}
    }
}

fn lock<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    mutex.lock().unwrap_or_else(|e| e.into_inner())
}

fn lost(why: &str) -> Error {
    Error::unavailable(format!("the ingress process: {why}"))
}

/// The answer's text never holds a key ([`Answer::Failed`]).
fn unexpected(to: &str, answer: &Answer) -> Error {
    match answer {
        Answer::Failed(why) => Error::internal(format!("the ingress: {why}")),
        Answer::Unknown(_) => Error::unavailable(format!(
            "the ingress process has another version and does not know `{to}`"
        )),
        _ => Error::internal(format!("the ingress answered `{to}` with something else")),
    }
}
