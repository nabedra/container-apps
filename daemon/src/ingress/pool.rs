//! (1.2.6) A pod and the connections kept open to it.

use super::clock;
use std::net::SocketAddr;
use std::sync::Mutex;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};

pub struct Pod {
    pub address: SocketAddr,
    /// When it last failed; zero for never.
    failed: AtomicU64,
    /// In no table any more.
    gone: AtomicBool,
}

impl Pod {
    pub fn new(address: SocketAddr) -> Self {
        Pod {
            address,
            failed: AtomicU64::new(0),
            gone: AtomicBool::new(false),
        }
    }

    pub fn retire(&self) {
        self.gone.store(true, Ordering::Release);
    }

    pub fn failed(&self) {
        self.failed.store(clock::now(), Ordering::Relaxed);
    }
}
