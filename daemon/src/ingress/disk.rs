//! (1.2.6) The last table and its certificates, for a start without the daemon.
//!
//! `table.json`, and `certificates/<hash of the ID>.json` for each certificate, all `0600`. The
//! keys lie there in the clear, as Caddy kept them: what could seal them would lie beside them.
//!
//! A thread of its own writes, after the table is in use: a slow or full disk holds up no deploy
//! and no visitor. Two processes share the directory during a handover, so the right to write is a
//! lock on a file. The older one has it until it finishes or dies.

use super::protocol::{Certificate, CertificateId, STATE_DIR, Table};
use super::table::Keep;
use std::collections::HashMap;
use std::fs::{self, File};
use std::io::{self, Write};
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use std::sync::mpsc::{self, RecvTimeoutError, Sender};
use std::sync::{Arc, Condvar, Mutex};
use std::time::Duration;

/// After a failure.
const AGAIN: Duration = Duration::from_secs(30);

enum Job {
    Certificates(Vec<Certificate>),
    Table(Arc<Table>, Keep, Certain),
}

/// Whether the certificates that came before a table and that it doesn't name are of no use.
#[derive(Clone, Copy, PartialEq, Eq)]
pub enum Certain {
    /// It is a new table: what it needs was sent before it.
    Yes,
    /// It is the one in use, written again: they may belong to the next.
    No,
}

pub struct Disk {
    jobs: Mutex<Option<Sender<Job>>>,
    stopped: Arc<(Mutex<bool>, Condvar)>,
}

/// What the last process left. A file that can't be read is left out: the daemon sends it again,
/// because the first message doesn't name it.
pub fn read() -> (Option<Table>, Vec<Certificate>) {
    let dir = Path::new(STATE_DIR);
    let table = file(&dir.join("table.json"));
    let mut certificates = Vec::new();
    if table.is_some() {
        for entry in fs::read_dir(dir.join("certificates")).into_iter().flatten() {
            let Ok(entry) = entry else { continue };
            if entry.path().extension().is_some_and(|e| e == "json") {
                certificates.extend(file(&entry.path()));
            }
        }
    }
    (table, certificates)
}

fn file<T: serde::de::DeserializeOwned>(path: &Path) -> Option<T> {
    let read = fs::read(path).and_then(|bytes| {
        // Without the error's text: it can quote a value, and a value can be a key.
        serde_json::from_slice(&bytes).map_err(|_| io::ErrorKind::InvalidData.into())
    });
    match read {
        Ok(value) => Some(value),
        Err(e) if e.kind() == io::ErrorKind::NotFound => None,
        Err(e) => {
            tracing::warn!(path = %path.display(), error = %e, "left out a file of the last table");
            None
        }
    }
}

impl Disk {
    /// Starts the thread. It writes once no other process does.
    pub fn new(number: u64) -> Self {
        let (jobs, waiting) = mpsc::channel();
        let stopped = Arc::new((Mutex::new(false), Condvar::new()));
        let end = stopped.clone();
        let started = std::thread::Builder::new()
            .name("ingress-disk".into())
            .spawn(move || {
                write(number, waiting);
                *end.0.lock().unwrap_or_else(|e| e.into_inner()) = true;
                end.1.notify_all();
            });
        if let Err(e) = started {
            tracing::error!(error = %e, "the table is not kept on disk");
            *stopped.0.lock().unwrap_or_else(|e| e.into_inner()) = true;
        }
        Disk {
            jobs: Mutex::new(Some(jobs)),
            stopped,
        }
    }

    fn send(&self, job: Job) {
        if let Some(jobs) = &*self.jobs.lock().unwrap_or_else(|e| e.into_inner()) {
            // The thread is gone only when it could not start, which has been said.
            let _ = jobs.send(job);
        }
    }

    pub fn certificates(&self, certificates: Vec<Certificate>) {
        self.send(Job::Certificates(certificates));
    }

    /// Of several that come while one is written, only the last is.
    pub fn table(&self, table: Arc<Table>, keep: Keep, certain: Certain) {
        self.send(Job::Table(table, keep, certain));
    }

    /// Lets the next process write. Waits for a file that is being written, but not for a disk
    /// that hangs.
    pub fn stop(&self) {
        drop(self.jobs.lock().unwrap_or_else(|e| e.into_inner()).take());
        let (stopped, changed) = &*self.stopped;
        let stopped = stopped.lock().unwrap_or_else(|e| e.into_inner());
        let _ = changed.wait_timeout_while(stopped, Duration::from_secs(1), |stopped| !*stopped);
    }
}

fn write(number: u64, jobs: mpsc::Receiver<Job>) {
    let mut state = State {
        dir: STATE_DIR.into(),
        number,
        unwritten: HashMap::new(),
        table: None,
    };
    let mut lock = None;
    let mut wait = None;
    loop {
        let job = match wait {
            None => jobs.recv().map_err(|_| RecvTimeoutError::Disconnected),
            Some(wait) => jobs.recv_timeout(wait),
        };
        match job {
            Ok(job) => state.take(job),
            Err(RecvTimeoutError::Timeout) => {}
            // What is not written by now is the next process's to write.
            Err(RecvTimeoutError::Disconnected) => return,
        }
        while let Ok(job) = jobs.try_recv() {
            state.take(job);
        }
        let written = match &lock {
            Some(_) => state.write(&jobs),
            None => own(&state.dir).and_then(|file| {
                lock = file;
                match lock {
                    Some(_) => state.write(&jobs),
                    None => Ok(false),
                }
            }),
        };
        wait = match written {
            Ok(true) => None,
            // The process before this one still writes, or something new has come.
            Ok(false) => Some(Duration::from_millis(200)),
            Err(e) => {
                tracing::warn!(error = %e, "the table is in use but not kept on disk; trying again");
                Some(AGAIN)
            }
        };
    }
}

/// The right to write, or `None` while another process has it.
fn own(dir: &Path) -> io::Result<Option<File>> {
    // systemd makes it, if there is one.
    fs::DirBuilder::new()
        .recursive(true)
        .mode(0o700)
        .create(dir)?;
    let file = private(&dir.join("lock"), false)?;
    match file.try_lock() {
        Ok(()) => Ok(Some(file)),
        Err(fs::TryLockError::WouldBlock) => Ok(None),
        Err(fs::TryLockError::Error(e)) => Err(e),
    }
}

fn private(path: &Path, new: bool) -> io::Result<File> {
    File::options()
        .write(true)
        .create(true)
        .truncate(new)
        .mode(0o600)
        .open(path)
}

struct State {
    dir: PathBuf,
    number: u64,
    unwritten: HashMap<CertificateId, Certificate>,
    table: Option<(Arc<Table>, Keep)>,
}

impl State {
    fn take(&mut self, job: Job) {
        match job {
            Job::Certificates(new) => {
                self.unwritten
                    .extend(new.into_iter().map(|c| (c.id.clone(), c)));
            }
            Job::Table(table, keep, certain) => {
                if certain == Certain::Yes {
                    self.unwritten.retain(|id, _| keep.names(id));
                }
                self.table = Some((table, keep));
            }
        }
    }

    /// The certificates, then the table that names them, then what no table names is removed. False
    /// if it stopped half way because there is something newer.
    fn write(&mut self, jobs: &mpsc::Receiver<Job>) -> io::Result<bool> {
        let Some((_, keep)) = &self.table else {
            return Ok(true);
        };
        let certificates = self.dir.join("certificates");
        fs::DirBuilder::new()
            .recursive(true)
            .mode(0o700)
            .create(&certificates)?;
        let named = self.unwritten.keys().filter(|id| keep.names(id));
        let ids: Vec<_> = named.cloned().collect();
        for id in ids {
            match jobs.try_recv() {
                Ok(job) => {
                    self.take(job);
                    return Ok(false);
                }
                Err(mpsc::TryRecvError::Disconnected) => return Ok(true),
                Err(mpsc::TryRecvError::Empty) => {}
            }
            let bytes = serde_json::to_vec(&self.unwritten[&id])?;
            self.replace(&certificates.join(file_name(&id)), &bytes)?;
            self.unwritten.remove(&id);
        }
        File::open(&certificates)?.sync_all()?;
        let Some((table, keep)) = self.table.take() else {
            return Ok(true);
        };
        let written = self.write_table(&table, &keep, &certificates);
        if written.is_err() {
            self.table = Some((table, keep));
        }
        written.map(|()| true)
    }

    fn write_table(&self, table: &Table, keep: &Keep, certificates: &Path) -> io::Result<()> {
        let path = self.dir.join("table.json");
        if keep.instead.is_empty() {
            self.replace(&path, &serde_json::to_vec(table)?)?;
        } else {
            // The next start has to find what is served, not what is missing.
            let mut table = table.clone();
            for (domain, want) in &mut table.domains {
                if let Some(before) = keep.instead.get(&super::table::name(domain)) {
                    want.certificate = Some(before.clone());
                }
            }
            self.replace(&path, &serde_json::to_vec(&table)?)?;
        }
        File::open(&self.dir)?.sync_all()?;
        let kept: std::collections::HashSet<String> = keep.ids().map(file_name).collect();
        for entry in fs::read_dir(certificates)? {
            let entry = entry?;
            if entry.file_name().to_str().is_none_or(|n| !kept.contains(n)) {
                fs::remove_file(entry.path())?;
            }
        }
        Ok(())
    }

    /// Whoever reads the file finds the old one or the new one. The caller syncs the directory.
    fn replace(&self, path: &Path, bytes: &[u8]) -> io::Result<()> {
        let new = path.with_extension(format!("{}.new", self.number));
        let mut file = private(&new, true)?;
        file.write_all(bytes)?;
        file.sync_all()?;
        fs::rename(&new, path)
    }
}

/// An ID can hold anything; a file name can't.
fn file_name(id: &CertificateId) -> String {
    let hash = aws_lc_rs::digest::digest(&aws_lc_rs::digest::SHA256, id.as_bytes());
    format!("{}.json", hex::encode(hash.as_ref()))
}
