//! Owner: E. Plan: Networking ("DNS listens on the bridge gateway").
//!
//! Our own resolver (no DNS crate: A/AAAA questions are parsed in-house, everything else is
//! forwarded as raw packets to the host resolver). `<pod>.<app>.internal` answers ready
//! instances, `<pod>-<n>.<app>.internal` one instance whether ready or not.

use crate::Result;
use crate::types::*;
use std::collections::BTreeMap;
use std::net::{Ipv4Addr, SocketAddr};
use std::sync::Arc;
use tokio::sync::watch;

/// Name (lower case, without trailing dot) -> addresses.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct DnsTable {
    pub records: BTreeMap<String, Vec<Ipv4Addr>>,
}

/// Builds the table from the view's endpoints.
pub fn table_from_view(view: &View) -> DnsTable {
    todo!("E")
}

/// Feeds the resolver; cheap to clone.
#[derive(Clone)]
pub struct DnsHandle {
    tx: Arc<watch::Sender<Arc<DnsTable>>>,
}

impl DnsHandle {
    pub fn update(&self, table: DnsTable) {
        let _ = self.tx.send(Arc::new(table));
    }
}

/// Binds UDP (and TCP) on `listen` and serves until shutdown.
pub async fn serve(
    listen: SocketAddr,
    upstream: Vec<SocketAddr>,
    shutdown: watch::Receiver<bool>,
) -> Result<(DnsHandle, tokio::task::JoinHandle<()>)> {
    todo!("E")
}
