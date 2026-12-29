//! DNS-01 for the sandbox wildcard. These sockets never use the private
//! resolver. The only name served is the apex of the delegated challenge.
use super::{CLASS_IN, Header, MAX_TCP_CONNS, Question, TCP_IDLE};
use crate::state::automatic::ViewAutomatic;
use crate::types::MachineInfo;
use aws_lc_rs::digest::{SHA256, digest};
use base64::{Engine, engine::general_purpose::URL_SAFE_NO_PAD};
use std::collections::BTreeMap;
use std::net::{IpAddr, SocketAddr};
use std::sync::Arc;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream, UdpSocket};
use tokio::sync::watch;
use tokio::task::JoinSet;

#[derive(PartialEq, Eq)]
struct Zone {
    name: String,
    txt: Option<String>,
}

impl Zone {
    fn of(view: &ViewAutomatic) -> Option<Self> {
        let w = view.wildcard.as_ref().filter(|w| w.uploaded.is_none())?;
        let suffix = w.name.strip_prefix("*.")?;
        let token = view.domains.get(&w.name)?.token.as_ref();
        let txt = token.filter(|_| !view.fingerprint.is_empty()).map(|token| {
            let proof = format!("{token}.{}", view.fingerprint);
            URL_SAFE_NO_PAD.encode(digest(&SHA256, proof.as_bytes()))
        });
        Some(Self {
            name: format!("_acme-challenge.{suffix}"),
            txt,
        })
    }

    fn reply(&self, query: &[u8]) -> Option<Vec<u8>> {
        let h = Header::parse(query)?;
        if h.qr || h.opcode != 0 {
            return None;
        }
        let q = Question::parse(query).ok()?;
        let ours = q.qclass == CLASS_IN && q.name == self.name;
        let txt = self.txt.as_ref().filter(|_| ours && q.qtype == 16);
        // Echo the question including its case. No recursion. REFUSED outside
        // the delegation and authoritative NOERROR within, even with no data.
        let mut out = query[..q.end].to_vec();
        out[2] = 0x80 | if ours { 4 } else { 0 } | u8::from(h.rd);
        out[3] = if ours { 0 } else { 5 };
        out[6..12].fill(0);
        if let Some(txt) = txt {
            out[7] = 1;
            // Name pointer to the question, TXT IN, TTL zero so a second
            // validation can never reuse the previous order's answer.
            out.extend_from_slice(&[0xc0, 12, 0, 16, 0, 1, 0, 0, 0, 0]);
            out.extend_from_slice(&[0, 1 + txt.len() as u8, txt.len() as u8]);
            out.extend_from_slice(txt.as_bytes());
        }
        Some(out)
    }
}

/// Each advertised ingress address owns its TCP and UDP sockets. Binding
/// 0.0.0.0 would conflict with the bridge DNS and systemd-resolved.
#[derive(Default)]
pub(crate) struct Listeners(BTreeMap<IpAddr, watch::Sender<Arc<Zone>>>);

impl Listeners {
    pub(crate) async fn update(&mut self, info: &MachineInfo, view: &ViewAutomatic) -> bool {
        let Some(zone) = Zone::of(view).map(Arc::new) else {
            self.0.clear();
            return false;
        };
        let addresses = &info.addresses;
        self.0
            .retain(|ip, tx| addresses.contains(ip) && !tx.is_closed());
        for &ip in addresses.iter().filter(|ip| !ip.is_unspecified()) {
            if let Some(tx) = self.0.get(&ip) {
                tx.send_if_modified(|old| {
                    if *old == zone {
                        return false;
                    }
                    *old = zone.clone();
                    true
                });
                continue;
            }
            let addr = SocketAddr::new(ip, 53);
            match tokio::try_join!(UdpSocket::bind(addr), TcpListener::bind(addr)) {
                Ok((udp, tcp)) => {
                    let (tx, rx) = watch::channel(zone.clone());
                    tokio::spawn(serve(udp, tcp, rx));
                    self.0.insert(ip, tx);
                }
                Err(e) => {
                    tracing::warn!(error = %e, "sandbox DNS validation requires UDP and TCP port 53 on ingress, or supply a wildcard with nca cert add")
                }
            }
        }
        !self.0.is_empty()
    }
}

async fn serve(udp: UdpSocket, tcp: TcpListener, mut zone: watch::Receiver<Arc<Zone>>) {
    let mut connections = JoinSet::new();
    let mut packet = [0; 4096];
    loop {
        tokio::select! {
            changed = zone.changed() => if changed.is_err() { return },
            received = udp.recv_from(&mut packet) => {
                if let Ok((size, from)) = received {
                    let answer = zone.borrow().reply(&packet[..size]);
                    if let Some(answer) = answer {
                        let _ = udp.send_to(&answer, from).await;
                    }
                }
            }
            accepted = tcp.accept(), if connections.len() < MAX_TCP_CONNS => {
                match accepted {
                    Ok((stream, _)) => {
                        connections.spawn(connection(stream, zone.clone()));
                    }
                    Err(_) => return,
                }
            }
            _ = connections.join_next(), if !connections.is_empty() => {}
        }
    }
}

async fn connection(mut stream: TcpStream, zone: watch::Receiver<Arc<Zone>>) {
    loop {
        let exchange = async {
            let n = usize::from(stream.read_u16().await.ok()?);
            let mut query = vec![0; n];
            stream.read_exact(&mut query).await.ok()?;
            let answer = zone.borrow().reply(&query)?;
            stream.write_u16(answer.len() as u16).await.ok()?;
            stream.write_all(&answer).await.ok()
        };
        if !matches!(tokio::time::timeout(TCP_IDLE, exchange).await, Ok(Some(()))) {
            return;
        }
    }
}
