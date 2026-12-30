//! A separate pipe for each visitor. An ingress can present a host and
//! proof, never an arbitrary peer method, target, header or port.
use crate::api::peer::SANDBOX_WEB;
use crate::ingress::protocol::{WebRequest, sandbox_socket};
use crate::machine::{MachineContext, peer_client, voters};
use crate::{Error, Result};
use hyper::StatusCode;
use hyper_util::rt::TokioIo;
use std::time::Duration;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::UnixStream;
use tokio::time::timeout;

pub(crate) async fn relay(ctx: &MachineContext, id: uuid::Uuid) -> Result<()> {
    let (mut socket, request) = timeout(Duration::from_secs(5), async {
        let mut socket = UnixStream::connect(sandbox_socket(id)).await?;
        let length = usize::from(socket.read_u16().await?);
        if length > 512 {
            return Err(Error::invalid("invalid web request length"));
        }
        let mut raw = vec![0; length];
        socket.read_exact(&mut raw).await?;
        let request: WebRequest =
            serde_json::from_slice(&raw).map_err(|_| Error::invalid("invalid web request"))?;
        Ok((socket, request))
    })
    .await
    .map_err(|_| Error::unavailable("ingress disconnected"))??;

    let mut headers = vec![
        ("x-nca-host", request.host.as_str()),
        ("x-nca-proof", request.proof.as_str()),
    ];
    if request.exchange {
        headers.push(("x-nca-exchange", "1"));
    } else {
        headers.extend([("connection", "Upgrade"), ("upgrade", "tcp")]);
    }
    let ask = async {
        for addr in voters(ctx) {
            let client = peer_client(ctx, addr);
            if let Ok(response) = client.send("GET", SANDBOX_WEB, None, &headers).await
                && response.status() != StatusCode::SERVICE_UNAVAILABLE
            {
                return Some(response);
            }
        }
        None
    };
    let mut response = timeout(Duration::from_secs(60), ask)
        .await
        .ok()
        .flatten()
        .ok_or_else(|| Error::unavailable("no sandbox controller answered"))?;
    match response.status() {
        StatusCode::NO_CONTENT if request.exchange => {
            let cookie = response
                .headers()
                .get("x-nca-proof")
                .filter(|v| v.as_bytes().len() == 64)
                .ok_or_else(|| Error::unavailable("no sandbox cookie"))?;
            socket.write_u16(204).await?;
            socket.write_all(cookie.as_bytes()).await?;
        }
        StatusCode::SWITCHING_PROTOCOLS if !request.exchange => {
            let mut remote = TokioIo::new(hyper::upgrade::on(&mut response).await?);
            socket.write_u16(101).await?;
            tokio::io::copy_bidirectional(&mut socket, &mut remote).await?;
        }
        StatusCode::NOT_FOUND | StatusCode::FORBIDDEN => socket.write_u16(404).await?,
        _ => socket.write_u16(502).await?,
    }
    Ok(())
}
