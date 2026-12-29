//! A sparse, ordered map from disk position to (plaintext digest, capability).
//! The entire map, including the logical disk size, is authenticated together.
use super::{BATCH, Capability, Error, Result, failed};
use aws_lc_rs::digest;
use std::fs::File;
use std::io;
use std::os::fd::AsRawFd;
use std::os::unix::fs::FileExt;
use std::sync::Arc;

const BLOCK: u64 = 4 << 20;
const HEADER: usize = 8;
const ENTRY: usize = 72;

pub(super) fn limit(bytes: u64) -> usize {
    HEADER + bytes.div_ceil(BLOCK) as usize * ENTRY
}

#[derive(Clone, Copy)]
pub(super) struct Block {
    index: u64,
    hash: [u8; 32],
    pub capability: Capability,
}

fn sha(bytes: &[u8]) -> [u8; 32] {
    digest::digest(&digest::SHA256, bytes)
        .as_ref()
        .try_into()
        .unwrap()
}

impl Block {
    fn offset(&self) -> u64 {
        self.index * BLOCK
    }
    pub fn len(&self, size: u64) -> usize {
        (size - self.offset()).min(BLOCK) as usize
    }
    pub fn read(&self, file: &File, size: u64) -> Result<Vec<u8>> {
        let mut bytes = vec![0; self.len(size)];
        file.read_exact_at(&mut bytes, self.offset())?;
        if sha(&bytes) != self.hash {
            return Err(failed());
        }
        Ok(bytes)
    }
    pub fn restore(&self, file: &File, size: u64, bytes: &[u8]) -> Result<()> {
        if bytes.len() != self.len(size) || sha(bytes) != self.hash {
            return Err(failed());
        }
        file.write_all_at(bytes, self.offset())?;
        Ok(())
    }
}

pub(super) struct Manifest {
    pub size: u64,
    pub blocks: Vec<Block>,
}

impl Manifest {
    pub fn encode(&self) -> Vec<u8> {
        let mut out = Vec::with_capacity(HEADER + ENTRY * self.blocks.len());
        out.extend(self.size.to_le_bytes());
        for b in &self.blocks {
            out.extend(b.index.to_le_bytes());
            out.extend(b.hash);
            out.extend(b.capability);
        }
        out
    }

    pub fn decode(bytes: &[u8], max: u64) -> Result<Self> {
        let (header, bytes) = bytes.split_at_checked(HEADER).ok_or_else(failed)?;
        let size = u64::from_le_bytes(header.try_into().unwrap());
        if size == 0
            || size > max
            || !size.is_multiple_of(4096)
            || !bytes.len().is_multiple_of(ENTRY)
        {
            return Err(failed());
        }
        let mut blocks = Vec::<Block>::with_capacity(bytes.len() / ENTRY);
        for row in bytes.chunks_exact(ENTRY) {
            let index = u64::from_le_bytes(row[..8].try_into().unwrap());
            if index >= size.div_ceil(BLOCK) || blocks.last().is_some_and(|b| b.index >= index) {
                return Err(failed());
            }
            blocks.push(Block {
                index,
                hash: row[8..40].try_into().unwrap(),
                capability: row[40..].try_into().unwrap(),
            });
        }
        Ok(Self { size, blocks })
    }
}

// Read only allocated extents. A hole or an all-zero block replacing data
// clears its manifest entry, so the restored disk has zeros there as well.
pub(super) struct Scan {
    pub file: Arc<File>,
    pub manifest: Manifest,
    previous: std::iter::Peekable<std::vec::IntoIter<Block>>,
    next: u64,
}

impl Scan {
    pub fn new(file: Arc<File>, size: u64, previous: Option<Manifest>) -> Self {
        Self {
            file,
            manifest: Manifest {
                size,
                blocks: vec![],
            },
            previous: previous
                .map(|m| m.blocks)
                .unwrap_or_default()
                .into_iter()
                .peekable(),
            next: 0,
        }
    }

    /// Return the positions in the new manifest needing uploads. Yield
    /// after a batch even on unchanged disks so an abandoned job can stop.
    pub fn batch(mut self) -> Result<(Self, Vec<usize>)> {
        let size = self.manifest.size;
        let mut changed = Vec::new();
        let mut bytes = vec![0; BLOCK as usize];
        for _ in 0..BATCH {
            if self.done() {
                break;
            }
            // SAFETY: this scan owns a live, fixed-length XFS file. All
            // concurrent reads use pread, independently of this cursor.
            let data =
                unsafe { libc::lseek(self.file.as_raw_fd(), self.next as i64, libc::SEEK_DATA) };
            if data < 0 {
                let e = io::Error::last_os_error();
                if e.raw_os_error() != Some(libc::ENXIO) {
                    return Err(Error::from(e));
                }
                self.next = size;
                break;
            }
            let index = data as u64 / BLOCK;
            let offset = index * BLOCK;
            let bytes = &mut bytes[..(size - offset).min(BLOCK) as usize];
            self.file.read_exact_at(bytes, offset)?;
            self.next = offset + bytes.len() as u64;
            if bytes.iter().all(|&b| b == 0) {
                continue;
            }
            let hash = sha(bytes);
            while self.previous.next_if(|b| b.index < index).is_some() {}
            let capability = match self
                .previous
                .next_if(|b| b.index == index && b.hash == hash)
            {
                Some(b) => b.capability,
                None => {
                    changed.push(self.manifest.blocks.len());
                    [0; 32]
                }
            };
            self.manifest.blocks.push(Block {
                index,
                hash,
                capability,
            });
        }
        Ok((self, changed))
    }
    pub fn done(&self) -> bool {
        self.next >= self.manifest.size
    }
}
