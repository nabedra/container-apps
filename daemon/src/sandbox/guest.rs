//! Host end of the guest protocol. No message is trusted, including error text.
use super::{BootOptions, Vm, invalid};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use serde::Deserialize;
use serde_json::{Value, json};
use std::io::{self, Result};
use std::time::Duration;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::UnixStream;
use tokio::time::{sleep, timeout};

pub(crate) const FRAME: usize = 65536;
pub(crate) const CHUNK: usize = 32768;
const OUTPUT: usize = 16 << 20;
const CONTROL: Duration = Duration::from_secs(30);

#[derive(Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
enum Reply {
    Ready {
        v: u8,
    },
    Active {
        v: u8,
        commands: u64,
        connections: u64,
    },
    Done {
        v: u8,
    },
    Synced {
        v: u8,
    },
    Resized {
        v: u8,
    },
    Stdout {
        v: u8,
        data: String,
    },
    Stderr {
        v: u8,
        data: String,
    },
    Exit {
        v: u8,
        code: i32,
    },
    Error {
        v: u8,
        #[serde(rename = "message")]
        _message: String,
    },
}

/// Bytes are in wire order and need not be UTF-8.
pub struct Output {
    pub chunks: Vec<(bool, Vec<u8>)>, // true for stderr
    pub code: i32,
}

pub(crate) async fn connect(vm: &Vm) -> Result<UnixStream> {
    let mut stream = vm.socket("guest.sock").await?;
    stream.write_all(b"CONNECT 7401\n").await?;
    let mut line = [0; 14];
    for i in 0..line.len() {
        line[i] = stream.read_u8().await?;
        if line[i] == b'\n' {
            let port = std::str::from_utf8(&line[..i])
                .ok()
                .and_then(|s| s.strip_prefix("OK "))
                .and_then(|s| s.parse::<u32>().ok());
            if port.is_some_and(|p| p != 0) {
                return Ok(stream);
            }
            break;
        }
    }
    Err(invalid("invalid vsock greeting"))
}

pub(crate) async fn send(stream: &mut UnixStream, message: Value) -> Result<()> {
    let body = serde_json::to_vec(&message)?;
    if body.len() > FRAME {
        return Err(invalid("guest request exceeds frame limit"));
    }
    stream.write_u32(body.len() as u32).await?;
    stream.write_all(&body).await
}

pub(crate) async fn data(stream: &mut UnixStream, bytes: &[u8]) -> Result<()> {
    for chunk in bytes.chunks(CHUNK) {
        send(
            stream,
            json!({"v":1,"op":"data","data":STANDARD.encode(chunk)}),
        )
        .await?;
    }
    Ok(())
}

pub(crate) async fn frame<T: serde::de::DeserializeOwned>(stream: &mut UnixStream) -> Result<T> {
    // A followed command can be silent indefinitely. A partial reply
    // must finish in bounded time once its first byte has arrived.
    let mut header = [0; 4];
    header[0] = stream.read_u8().await?;
    timeout(CONTROL, async {
        stream.read_exact(&mut header[1..]).await?;
        let len = u32::from_be_bytes(header) as usize;
        if !(1..=FRAME).contains(&len) {
            return Err(invalid("invalid guest frame length"));
        }
        let mut bytes = vec![0; len];
        stream.read_exact(&mut bytes).await?;
        serde_json::from_slice(&bytes).map_err(|_| invalid("invalid guest reply"))
    })
    .await?
}

async fn receive(stream: &mut UnixStream) -> Result<Reply> {
    let reply: Reply = frame(stream).await?;
    if let Reply::Error { v: 1, .. } = &reply {
        // Never reflect guest-controlled content in daemon logs or client errors.
        return Err(io::Error::other("guest refused request"));
    }
    Ok(reply)
}

pub(super) async fn configure(vm: &Vm, hostname: &str, options: &BootOptions) -> Result<()> {
    timeout(CONTROL, async {
        // The socket exists before the guest listener does. Only retry the
        // connection, never a request whose result is unknown.
        let mut stream = loop {
            match connect(vm).await {
                Ok(s) => break s,
                Err(e)
                    if matches!(
                        e.kind(),
                        io::ErrorKind::NotFound
                            | io::ErrorKind::ConnectionRefused
                            | io::ErrorKind::UnexpectedEof
                            | io::ErrorKind::ConnectionReset
                            | io::ErrorKind::BrokenPipe
                    ) =>
                {
                    sleep(Duration::from_millis(2)).await;
                }
                Err(e) => return Err(e),
            }
        };
        let mut config = json!({"v":1,"op":"configure","id":vm.id,"hostname":hostname});
        let mut entropy = [0u8; 32];
        aws_lc_rs::rand::fill(&mut entropy).map_err(|_| invalid("guest entropy unavailable"))?;
        config["entropy"] = json!(STANDARD.encode(entropy));
        if vm.incarnation() == 1 {
            config["renew"] = json!(true);
        }
        if !options.env.is_empty() {
            config["env"] = json!(options.env);
        }
        if let Some(net) = &options.network {
            config["mac"] = json!(net.mac.map(|b| format!("{b:02x}")).join(":"));
            config["ip"] = json!(net.ip);
            config["prefix"] = json!(net.prefix);
            config["gateway"] = json!(net.gateway);
            config["dns"] = json!(net.dns);
            config["mtu"] = json!(net.mtu);
        }
        send(&mut stream, config).await?;
        match receive(&mut stream).await? {
            Reply::Ready { v: 1 } => Ok(()),
            _ => Err(invalid("guest did not confirm configuration")),
        }
    })
    .await?
}

impl Vm {
    pub(crate) async fn trust_root(&self, pem: &str) -> Result<()> {
        timeout(CONTROL, async {
            let mut s = connect(self).await?;
            send(&mut s, json!({"v":1,"op":"trust","pem":pem})).await?;
            match receive(&mut s).await? {
                Reply::Done { v: 1 } => Ok(()),
                _ => Err(invalid("guest did not confirm proxy trust")),
            }
        })
        .await?
    }

    pub async fn activity(&self) -> Result<(u64, u64)> {
        timeout(Duration::from_secs(1), async {
            let mut s = connect(self).await?;
            send(&mut s, json!({"v":1,"op":"activity"})).await?;
            match receive(&mut s).await? {
                Reply::Active {
                    v: 1,
                    commands,
                    connections,
                } => Ok((commands, connections)),
                _ => Err(invalid("invalid guest activity")),
            }
        })
        .await?
    }

    pub async fn put_file(&self, path: &str, bytes: &[u8]) -> Result<()> {
        timeout(CONTROL, async {
            let mut s = connect(self).await?;
            send(&mut s, json!({"v":1,"op":"put","path":path})).await?;
            data(&mut s, bytes).await?;
            send(&mut s, json!({"v":1,"op":"done"})).await?;
            match receive(&mut s).await? {
                Reply::Done { v: 1 } => Ok(()),
                _ => Err(invalid("guest did not confirm file delivery")),
            }
        })
        .await?
    }

    /// Ask the kernel to online the devices just grown by the hypervisor.
    pub async fn online_resources(&self) -> Result<()> {
        timeout(CONTROL, async {
            let mut s = connect(self).await?;
            send(&mut s, json!({"v":1,"op":"resize"})).await?;
            match receive(&mut s).await? {
                Reply::Resized { v: 1 } => Ok(()),
                _ => Err(invalid("guest did not confirm device growth")),
            }
        })
        .await?
    }

    pub async fn sync(&self) -> Result<()> {
        timeout(CONTROL, async {
            let mut s = connect(self).await?;
            send(&mut s, json!({"v":1,"op":"sync"})).await?;
            match receive(&mut s).await? {
                Reply::Synced { v: 1 } => Ok(()),
                _ => Err(invalid("guest did not confirm disk sync")),
            }
        })
        .await?
    }

    /// Synchronous bootstrap commands. A timeout ends this wait and does
    /// not imply the guest stopped the command.
    pub async fn exec(&self, argv: &[String], cwd: &str, limit: Duration) -> Result<Output> {
        timeout(limit, async {
            let mut s = connect(self).await?;
            send(&mut s, json!({"v":1,"op":"exec","argv":argv,"cwd":cwd})).await?;
            let mut chunks = Vec::new();
            let mut remaining = OUTPUT;
            loop {
                let (stderr, data) = match receive(&mut s).await? {
                    Reply::Stdout { v: 1, data } => (false, data),
                    Reply::Stderr { v: 1, data } => (true, data),
                    Reply::Exit { v: 1, code } => return Ok(Output { chunks, code }),
                    _ => return Err(invalid("invalid guest command reply")),
                };
                let bytes = STANDARD
                    .decode(data)
                    .map_err(|_| invalid("invalid command bytes"))?;
                if bytes.is_empty() || bytes.len() > remaining {
                    return Err(invalid("invalid or excessive guest output"));
                }
                remaining -= bytes.len();
                if let Some((_, last)) = chunks.last_mut().filter(|(err, _)| *err == stderr) {
                    last.extend_from_slice(&bytes);
                } else {
                    if chunks.len() >= FRAME {
                        return Err(invalid("too many stream changes"));
                    }
                    chunks.push((stderr, bytes));
                }
            }
        })
        .await?
    }
}
