//! One transparent proxy per sandbox. The firewall sends web traffic and
//! explicit TCP grants here. A fresh socket is pinned to a checked IPv4
//! answer, never to an address from a forwarded HTTP request.
mod headers;
mod http;
mod tls;

use super::sandboxes::Projection;
use crate::state::sandboxes::worker::{Binding, Permit};
use crate::types::{Ipv4Net, SandboxInternet, View};
use crate::{Error, Result, sandbox};
use std::collections::{BTreeMap, BTreeSet};
use std::net::{Ipv4Addr, SocketAddr, SocketAddrV4};
use std::os::fd::AsRawFd;
use std::sync::Arc;
use std::time::Duration;
use tokio::io::{AsyncWriteExt, copy_bidirectional};
use tokio::net::{TcpSocket, TcpStream, lookup_host};
use tokio::time::timeout;

const CONNECT: Duration = Duration::from_secs(10);

pub(crate) struct Proxy {
    policy: SandboxInternet,
    machines: BTreeSet<Ipv4Addr>,
    pods: Ipv4Net,
    bindings: BTreeMap<String, Binding>,
    ca: Option<tls::Authority>,
    upstream: Option<Arc<rustls::ClientConfig>>,
}

fn denied() -> Error {
    Error::forbidden("sandbox destination denied")
}

fn unavailable() -> Error {
    Error::unavailable("sandbox destination unavailable")
}

fn matches_host(pattern: &str, host: &str) -> bool {
    match pattern.strip_prefix('*') {
        Some(suffix) => host.len() > suffix.len() && host.ends_with(suffix),
        None => host == pattern,
    }
}

fn host_name(host: &str) -> Result<String> {
    let name = host.strip_suffix('.').unwrap_or(host).to_ascii_lowercase();
    if name.len() > 253 || !name.split('.').all(crate::contract::validate::is_dns_label) {
        return Err(denied());
    }
    Ok(name)
}

fn grant(raw: &str, port: u16) -> Option<&str> {
    match raw.rsplit_once(':') {
        Some((host, p)) => (p.parse::<u16>().ok()? == port).then_some(host),
        None => matches!(port, 80 | 443).then_some(raw),
    }
}

impl Proxy {
    pub(crate) fn new(permit: &Permit, view: &View) -> Result<Self> {
        let policy = permit.record.spec.internet.clone();
        let ca = permit
            .proxy
            .root_seed
            .as_ref()
            .map(|seed| tls::Authority::new(seed, &permit.record.id))
            .transpose()?;
        let upstream = ca
            .as_ref()
            .map(|_| crate::api::client::native_tls())
            .transpose()?;
        Ok(Self {
            policy,
            machines: Projection::of(view).machines,
            pods: view.settings.pod_cidr,
            bindings: permit.proxy.bindings.clone(),
            ca,
            upstream,
        })
    }

    pub(crate) async fn trust(&self, vm: &sandbox::Vm) -> Result<()> {
        vm.trust_root(self.ca.as_ref().map_or("", |ca| &ca.pem))
            .await?;
        Ok(())
    }

    fn web(&self, name: &str, port: u16) -> bool {
        match &self.policy {
            SandboxInternet::Enabled(enabled) => *enabled,
            SandboxInternet::Allow(list) => list
                .iter()
                .filter_map(|s| grant(s, port))
                .any(|host| matches_host(host, name)),
        }
    }

    fn private_grant(&self, name: &str, port: u16) -> bool {
        matches!(&self.policy, SandboxInternet::Allow(list) if list.iter()
            .any(|s| s.contains(':') && grant(s, port) == Some(name)))
    }

    fn allowed_ip(&self, ip: Ipv4Addr, private: bool) -> bool {
        let [a, b, c, _] = ip.octets();
        if self.pods.contains(&ip) || self.machines.contains(&ip) ||
            ip.is_loopback() || ip.is_link_local() || a == 0 || a >= 224 ||
            // Provider infrastructure and special-use ranges.
            ip == Ipv4Addr::new(168,63,129,16) || ip == Ipv4Addr::new(100,100,100,200) ||
            matches!((a,b,c), (192,0,0 | 2) | (192,88,99) | (198,51,100) | (203,0,113))
        {
            return false;
        }
        private || !(ip.is_private() || matches!((a, b), (100, 64..=127) | (198, 18 | 19)))
    }

    async fn resolve(&self, host: &str, port: u16) -> Result<TcpStream> {
        if !self.web(host, port) {
            return Err(denied());
        }
        let private = self.private_grant(host, port);
        timeout(CONNECT, async {
            for addr in lookup_host((host, port)).await.map_err(|_| unavailable())? {
                if let SocketAddr::V4(addr) = addr
                    && self.allowed_ip(*addr.ip(), private)
                    && let Ok(stream) = dial(addr).await
                {
                    return Ok(stream);
                }
            }
            Err(unavailable())
        })
        .await
        .map_err(|_| unavailable())?
    }

    // With no HTTP Host or TLS name, an explicit TCP grant is an endpoint.
    // Re-resolve the exact name before accepting its current address. A
    // wildcard alone cannot authorize an arbitrary binary protocol.
    async fn endpoint(&self, original: SocketAddrV4) -> Result<TcpStream> {
        let ip = *original.ip();
        if !self.allowed_ip(ip, true) {
            return Err(denied());
        }
        match &self.policy {
            SandboxInternet::Enabled(true) if self.allowed_ip(ip, false) => dial(original).await,
            SandboxInternet::Allow(list) => {
                let port = original.port();
                for host in list
                    .iter()
                    .filter_map(|s| grant(s, port))
                    .filter(|h| !h.starts_with('*'))
                {
                    if let Ok(mut addrs) = lookup_host((host, port)).await
                        && addrs.any(|addr| addr == SocketAddr::V4(original))
                    {
                        return dial(original).await;
                    }
                }
                Err(denied())
            }
            _ => Err(denied()),
        }
    }

    pub(crate) async fn serve(&self, mut stream: TcpStream, original: SocketAddrV4) -> Result<()> {
        let mut prefix = Vec::new();
        match original.port() {
            80 => return self.http(stream, None).await,
            443 => {
                let hello = timeout(CONNECT, tls::hello(&mut stream, &mut prefix))
                    .await
                    .map_err(|_| denied())?;
                if let Ok(hello) = hello
                    && let Some(sni) = hello.client_hello().server_name()
                {
                    let host = host_name(sni)?;
                    if !self.web(&host, 443) {
                        return Err(denied());
                    }
                    // Restricted lists check Host as well as SNI, including
                    // every subsequent request on a reused connection.
                    if matches!(self.policy, SandboxInternet::Allow(_))
                        || self
                            .bindings
                            .values()
                            .any(|b| b.hosts.iter().any(|h| matches_host(h, &host)))
                    {
                        let ca = self.ca.as_ref().ok_or_else(denied)?;
                        let tls = timeout(CONNECT, ca.accept(stream, hello, &host))
                            .await
                            .map_err(|_| denied())??;
                        return self.http(tls, Some(host)).await;
                    }
                } else if matches!(self.policy, SandboxInternet::Allow(_)) {
                    return Err(denied());
                }
            }
            _ => {}
        }
        // Public internet without a list keeps end-to-end TLS for all
        // unrelated origins. Replay the exact bytes consumed by the parser.
        let mut remote = timeout(CONNECT, self.endpoint(original))
            .await
            .map_err(|_| unavailable())??;
        remote.write_all(&prefix).await?;
        copy_bidirectional(&mut stream, &mut remote).await?;
        Ok(())
    }
}

async fn dial(addr: SocketAddrV4) -> Result<TcpStream> {
    let socket = TcpSocket::new_v4()?;
    // The host's output filter also enforces the current machine and
    // metadata exclusions, including while a worker is changing views.
    let mark: u32 = 0x4e434150;
    // SAFETY: socket owns a valid fd and the pointer names a u32 of the stated size.
    let rc = unsafe {
        libc::setsockopt(
            socket.as_raw_fd(),
            libc::SOL_SOCKET,
            libc::SO_MARK,
            (&mark as *const u32).cast(),
            size_of::<u32>() as libc::socklen_t,
        )
    };
    if rc != 0 {
        return Err(unavailable());
    }
    socket
        .connect(SocketAddr::V4(addr))
        .await
        .map_err(|_| unavailable())
}
