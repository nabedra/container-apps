//! A sparse, anonymous ext4 spool keeps retained bytes off the guest heap.
//! Share one descriptor across many histories, even for long lived guests.
use crate::protocol::{CHUNK, MAX_BODY};
use std::collections::VecDeque;
use std::fs::File;
use std::io;
use std::os::unix::fs::{FileExt, OpenOptionsExt};
use std::sync::{Arc, Mutex};
use std::time::{SystemTime, UNIX_EPOCH};

const CAPACITY: u64 = 16 << 20;
const SLOT: u64 = CAPACITY + MAX_BODY as u64;
static SPOOL: Mutex<Option<(Arc<File>, u64)>> = Mutex::new(None);

pub fn now() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis() as u64
}

pub struct History {
    file: Arc<File>,
    base: u64,
    runs: VecDeque<Run>,
    pub next: u64,
    pub exit_code: Option<i32>,
    pub timed_out: bool,
    pub result_size: usize,
    pub failed: bool,
}

struct Run {
    end: u64,
    at: u64,
    stderr: bool,
}

impl History {
    pub fn new() -> io::Result<Self> {
        let mut spool = SPOOL.lock().unwrap();
        if spool.is_none() {
            let file = File::options()
                .read(true)
                .write(true)
                .mode(0o600)
                .custom_flags(libc::O_TMPFILE)
                .open("/")?;
            *spool = Some((Arc::new(file), 0));
        }
        let (file, base) = spool.as_mut().unwrap();
        let log = Self {
            file: file.clone(),
            base: *base,
            runs: VecDeque::new(),
            next: 0,
            exit_code: None,
            timed_out: false,
            result_size: 0,
            failed: false,
        };
        *base += SLOT;
        if *base >= SLOT * 4096 {
            *spool = None;
        }
        Ok(log)
    }

    pub fn first(&self) -> u64 {
        self.next.saturating_sub(CAPACITY)
    }

    pub fn append(&mut self, stderr: bool, bytes: &[u8]) -> io::Result<()> {
        let offset = self.next % CAPACITY;
        let n = bytes.len().min((CAPACITY - offset) as usize);
        self.file.write_all_at(&bytes[..n], self.base + offset)?;
        self.file.write_all_at(&bytes[n..], self.base)?;
        self.next += bytes.len() as u64;
        while self.runs.front().is_some_and(|r| r.end <= self.first()) {
            self.runs.pop_front();
        }
        let at = now();
        if let Some(last) = self.runs.back_mut()
            && last.stderr == stderr
            && last.at == at
        {
            last.end = self.next;
        } else {
            self.runs.push_back(Run {
                end: self.next,
                at,
                stderr,
            });
        }
        Ok(())
    }

    fn read(&self, pos: u64, buf: &mut [u8]) -> io::Result<()> {
        let offset = pos % CAPACITY;
        let n = buf.len().min((CAPACITY - offset) as usize);
        self.file.read_exact_at(&mut buf[..n], self.base + offset)?;
        self.file.read_exact_at(&mut buf[n..], self.base)
    }

    pub fn chunk(&self, pos: u64, limit: u64) -> io::Result<(bool, u64, Vec<u8>)> {
        let run = &self.runs[self.runs.partition_point(|r| r.end <= pos)];
        let mut data = vec![0; CHUNK.min((run.end.min(limit) - pos) as usize)];
        self.read(pos, &mut data)?;
        Ok((run.stderr, run.at, data))
    }

    pub fn tail(&self, mut lines: u64) -> io::Result<u64> {
        if lines == 0 {
            return Ok(self.next);
        }
        let mut end = self.next;
        let mut buf = [0; CHUNK];
        while end > self.first() {
            let start = end.saturating_sub(CHUNK as u64).max(self.first());
            let bytes = &mut buf[..(end - start) as usize];
            self.read(start, bytes)?;
            for i in memchr::memrchr_iter(b'\n', bytes) {
                let after = start + i as u64 + 1;
                if after < self.next {
                    lines -= 1;
                    if lines == 0 {
                        return Ok(after);
                    }
                }
            }
            end = start;
        }
        Ok(end)
    }

    pub fn result(&mut self, bytes: &[u8]) -> io::Result<()> {
        if bytes.len() > MAX_BODY {
            return Err(io::Error::other("Python result exceeds 16 MiB"));
        }
        self.file.write_all_at(bytes, self.base + CAPACITY)?;
        self.result_size = bytes.len();
        Ok(())
    }

    pub fn result_chunk(&self, pos: usize) -> io::Result<Vec<u8>> {
        let mut bytes = vec![0; CHUNK.min(self.result_size - pos)];
        self.file
            .read_exact_at(&mut bytes, self.base + CAPACITY + pos as u64)?;
        Ok(bytes)
    }
}
